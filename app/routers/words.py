from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csrf import validate_csrf
from app.core.rate_limit import AI_ROUTE_RATE_LIMIT, limiter, user_or_ip_key
from app.core.security import AuthContext, require_auth_context
from app.db.models import (
    Language,
    ProgressItemType,
    Tag,
    TranslationReport,
    UserAddedWord,
    UserWordLookup,
    UserPreference,
    UserProgress,
    Word,
    WordLexicalEntry,
    WordNativeTranslation,
    WordSense,
    WordTag,
)
from app.db.session import get_db
from app.schemas.spa import (
    AddWordOfflinePayload,
    AddWordPayload,
    DeleteUserWordPayload,
    ExpandWordPayload,
    OcrExtractResponse,
    ReportTranslationPayload,
    SelectWordSensePayload,
)
from app.services.gamification import ensure_user_preference
from app.services.onboarding import mark_feature_complete as mark_onboarding_feature
from app.services.ocr_service import (
    MAX_UPLOAD_BYTES,
    OCR_LANG_BY_CODE,
    OcrError,
    OcrUnavailableError,
    extract_text,
)
from app.services.word_ai_service import (
    DefinitionPresentation,
    WordAIError,
    expand_word,
    present_definitions,
    translate_selected_sense,
    translate_word,
)

router = APIRouter(prefix="/api/words", tags=["words"])


def _is_monolingual_pair(language_pair: str) -> bool:
    source, separator, target = language_pair.lower().partition("_")
    return bool(separator and source and source == target)


def _serialize_lexical(entry) -> dict:
    return {
        "id": entry.id,
        "word_id": entry.word_id,
        "definition": entry.definition,
        "synonyms": entry.synonyms or [],
        "examples": entry.examples or [],
        "extended_content": entry.extended_content,
    }


def _serialize_native(entry, lang_code: str) -> dict:
    return {
        "id": entry.id,
        "word_id": entry.word_id,
        "native_language_code": lang_code,
        "translation": entry.translation,
        "note": entry.note,
    }


def _serialize_translated_result(
    result,
    mother_code: str,
    definition: DefinitionPresentation,
    *,
    monolingual: bool = False,
) -> dict:
    assert result.word is not None and result.lexical is not None
    return {
        "lexical": _serialize_lexical(result.lexical),
        "definition_language_code": definition.language_code,
        "display_definition": {
            "text": definition.text,
            "language_code": definition.language_code,
        },
        "natives": [
            _serialize_native(native, mother_code)
            for native in (result.natives or [])
        ],
        "question_answer": result.question_answer,
        "part_of_speech": result.part_of_speech,
        "cefr_level": result.cefr_level,
        "selected_sense_id": result.selected_sense_id,
        "sense_candidates": [
            {
                "id": candidate.id,
                "sense_key": candidate.sense_key,
                "definition": definition.candidate_definitions.get(
                    candidate.id, candidate.definition
                ),
                "part_of_speech": candidate.part_of_speech,
            }
            for candidate in (result.sense_candidates or [])
        ],
        "ranking": {
            "method": result.ranking_method,
            "score": result.ranking_score,
            "margin": result.ranking_margin,
        },
        "reportable": result.reportable,
        "lookup_mode": "definition" if monolingual else "translation",
        "practice_eligible": not monolingual,
    }


async def _lang_by_code(db: AsyncSession, code: str) -> Language:
    lookup = await db.execute(select(Language).where(Language.code == code.upper()))
    lang = lookup.scalar_one_or_none()
    if lang is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown language: {code}",
        )
    return lang


async def _require_lang_prefs(
    db: AsyncSession, preference: UserPreference
) -> tuple[Language, Language]:
    if preference.learning_language_id is None or preference.mother_tongue_language_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Set mother tongue and learning language in settings before adding words.",
        )
    rows = await db.execute(
        select(Language).where(
            Language.id.in_(
                [preference.learning_language_id, preference.mother_tongue_language_id]
            )
        )
    )
    by_id = {lang.id: lang for lang in rows.scalars().all()}
    learning = by_id.get(preference.learning_language_id)
    mother = by_id.get(preference.mother_tongue_language_id)
    if learning is None or mother is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Configured languages are missing.",
        )
    if learning.id == mother.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mother tongue and learning language must differ.",
        )
    return learning, mother


@router.post("/add")
@limiter.limit(AI_ROUTE_RATE_LIMIT, key_func=user_or_ip_key)
async def add_word(
    request: Request,
    payload: AddWordPayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)
    preference = await ensure_user_preference(db, auth.user.id)

    # An explicit pair in the payload stands on its own; settings prefs are only
    # a fallback when a code is missing.
    if payload.learning_lang_code and payload.mother_lang_code:
        learning = await _lang_by_code(db, payload.learning_lang_code)
        mother = await _lang_by_code(db, payload.mother_lang_code)
    else:
        learning, mother = await _require_lang_prefs(db, preference)
        if payload.learning_lang_code:
            learning = await _lang_by_code(db, payload.learning_lang_code)
        if payload.mother_lang_code:
            mother = await _lang_by_code(db, payload.mother_lang_code)
    monolingual = learning.id == mother.id
    # "You get" is the complete output language. Selecting the same language
    # twice therefore requests a monolingual definition; there is no separate
    # definition-language mode to keep in sync.
    definition_language = mother

    try:
        result = await translate_word(
            db,
            input_text=payload.input_text,
            learning_lang=learning,
            mother_tongue=mother,
            context=payload.context,
            question=payload.question,
            user_id=auth.user.id,
        )
        definition = (
            await present_definitions(
                db,
                result=result,
                learning_lang=learning,
                definition_language=definition_language,
                user_id=auth.user.id,
            )
            if result.status != "not_found"
            else None
        )
    except WordAIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    if result.status == "not_found":
        await db.commit()
        return {
            "status": "not_found",
            "suggestions": result.suggestions or [],
            "original_input": payload.input_text,
            "learning_language_code": learning.code,
            "mother_tongue_code": mother.code,
        }

    assert result.word is not None and result.lexical is not None and result.natives is not None
    assert definition is not None
    serialized_result = _serialize_translated_result(
        result, mother.code, definition, monolingual=monolingual
    )

    language_pair = f"{learning.code.lower()}_{mother.code.lower()}"
    cleaned_context = (payload.context or "").strip() or None
    cleaned_question = (payload.question or "").strip() or None

    added = None
    if payload.add_to_pool:
        existing_added = await db.execute(
            select(UserAddedWord).where(
                UserAddedWord.user_id == auth.user.id,
                UserAddedWord.word_id == result.word.id,
                UserAddedWord.language_pair == language_pair,
            )
        )
        added = existing_added.scalar_one_or_none()
        if added is None:
            added = UserAddedWord(
                user_id=auth.user.id,
                word_id=result.word.id,
                language_pair=language_pair,
                context_hint=cleaned_context,
                selected_sense_id=result.selected_sense_id,
            )
            db.add(added)
            await db.flush()
            await mark_onboarding_feature(db, user_id=auth.user.id, feature="add-word")
        else:
            added.context_hint = cleaned_context
            added.selected_sense_id = result.selected_sense_id
        # Bump even when the word was already in the pool, so it resurfaces at the
        # top of "Recent searches"; added_at stays untouched for the unlock queue.
        added.last_searched_at = datetime.now(timezone.utc)
        await db.flush()
    serialized_result["saved_to_pool"] = payload.add_to_pool

    private_lookup = UserWordLookup(
        user_id=auth.user.id,
        word_id=result.word.id,
        selected_sense_id=result.selected_sense_id,
        source_language_id=learning.id,
        target_language_id=mother.id,
        context=cleaned_context,
        question=cleaned_question,
        answer=result.question_answer,
        context_source=payload.context_source,
        result_data=serialized_result,
        ranking_method=result.ranking_method,
        ranking_score=result.ranking_score,
    )
    db.add(private_lookup)
    await db.flush()

    force_unlocked = False
    if payload.add_to_pool and preference.force_unlock_added_words and not monolingual:
        existing_progress = await db.execute(
            select(UserProgress).where(
                UserProgress.user_id == auth.user.id,
                UserProgress.item_type == ProgressItemType.WORD,
                UserProgress.item_id == result.word.id,
                UserProgress.language_pair == language_pair,
            )
        )
        progress = existing_progress.scalar_one_or_none()
        if progress is None:
            db.add(
                UserProgress(
                    user_id=auth.user.id,
                    item_type=ProgressItemType.WORD,
                    item_id=result.word.id,
                    language_pair=language_pair,
                    probability=1000.0,
                    unlocked=True,
                    extra_data={"source": "user_added"},
                )
            )
            force_unlocked = True

    await db.commit()

    return {
        "status": result.status,
        "original_input": result.original_input or payload.input_text,
        "detected_input_language": result.detected_input_language,
        "word_id": result.word.id,
        "text": result.word.text,
        "learning_language_code": learning.code,
        "mother_tongue_code": mother.code,
        **serialized_result,
        "general_note": result.general_note,
        "suggested_tags": result.suggested_tags or [],
        "priority_queue_id": None if monolingual or added is None else added.id,
        "lookup_id": private_lookup.id,
        "force_unlocked": force_unlocked,
    }


@router.post("/lookups/{lookup_id}/sense")
@limiter.limit(AI_ROUTE_RATE_LIMIT, key_func=user_or_ip_key)
async def select_word_sense(
    request: Request,
    lookup_id: int,
    payload: SelectWordSensePayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)
    row = await db.execute(
        select(UserWordLookup).where(
            UserWordLookup.id == lookup_id,
            UserWordLookup.user_id == auth.user.id,
        )
    )
    private_lookup = row.scalar_one_or_none()
    if private_lookup is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Private word lookup not found",
        )

    word = await db.get(Word, private_lookup.word_id)
    learning = await db.get(Language, private_lookup.source_language_id)
    mother = await db.get(Language, private_lookup.target_language_id)
    if word is None or learning is None or mother is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Word or language no longer exists",
        )

    try:
        result = await translate_selected_sense(
            db,
            word=word,
            sense_id=payload.sense_id,
            learning_lang=learning,
            mother_tongue=mother,
            context=private_lookup.context,
            question=private_lookup.question,
            user_id=auth.user.id,
        )
        stored_definition_code = str(
            (private_lookup.result_data or {}).get("definition_language_code") or ""
        ).upper()
        definition_language = (
            mother if stored_definition_code == mother.code.upper() else learning
        )
        definition = await present_definitions(
            db,
            result=result,
            learning_lang=learning,
            definition_language=definition_language,
            user_id=auth.user.id,
        )
    except WordAIError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    serialized_result = _serialize_translated_result(
        result,
        mother.code,
        definition,
        monolingual=learning.id == mother.id,
    )
    serialized_result["saved_to_pool"] = (private_lookup.result_data or {}).get("saved_to_pool", True)
    private_lookup.selected_sense_id = result.selected_sense_id
    private_lookup.answer = result.question_answer
    private_lookup.result_data = serialized_result
    private_lookup.ranking_method = result.ranking_method
    private_lookup.ranking_score = result.ranking_score

    language_pair = f"{learning.code.lower()}_{mother.code.lower()}"
    added_row = await db.execute(
        select(UserAddedWord).where(
            UserAddedWord.user_id == auth.user.id,
            UserAddedWord.word_id == word.id,
            UserAddedWord.language_pair == language_pair,
        )
    )
    added = added_row.scalar_one_or_none()
    if added is not None and serialized_result["saved_to_pool"]:
        added.selected_sense_id = result.selected_sense_id
    await db.commit()
    return serialized_result


@router.post("/lookups/{lookup_id}/save")
async def save_word_lookup(
    request: Request,
    lookup_id: int,
    payload: ExpandWordPayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)
    lookup = await db.scalar(select(UserWordLookup).where(
        UserWordLookup.id == lookup_id, UserWordLookup.user_id == auth.user.id,
    ).with_for_update())
    if lookup is None:
        raise HTTPException(status_code=404, detail="Private word lookup not found")
    source = await db.get(Language, lookup.source_language_id)
    target = await db.get(Language, lookup.target_language_id)
    pair = f"{source.code.lower()}_{target.code.lower()}"
    added = await db.scalar(select(UserAddedWord).where(
        UserAddedWord.user_id == auth.user.id,
        UserAddedWord.word_id == lookup.word_id,
        UserAddedWord.language_pair == pair,
    ))
    if added is None:
        added = UserAddedWord(user_id=auth.user.id, word_id=lookup.word_id, language_pair=pair)
        db.add(added)
    added.context_hint = lookup.context
    added.selected_sense_id = lookup.selected_sense_id
    added.last_searched_at = datetime.now(timezone.utc)
    lookup.result_data = {**(lookup.result_data or {}), "saved_to_pool": True}
    preference = await ensure_user_preference(db, auth.user.id)
    force_unlocked = False
    if preference.force_unlock_added_words and source.id != target.id:
        progress = await db.scalar(select(UserProgress).where(
            UserProgress.user_id == auth.user.id,
            UserProgress.item_type == ProgressItemType.WORD,
            UserProgress.item_id == lookup.word_id,
            UserProgress.language_pair == pair,
        ))
        if progress is None:
            db.add(UserProgress(user_id=auth.user.id, item_type=ProgressItemType.WORD,
                item_id=lookup.word_id, language_pair=pair, probability=1000.0,
                unlocked=True, extra_data={"source": "user_added"}))
            force_unlocked = True
    await mark_onboarding_feature(db, user_id=auth.user.id, feature="add-word")
    await db.commit()
    return {"saved_to_pool": True, "force_unlocked": force_unlocked}


@router.post("/ocr", response_model=OcrExtractResponse)
@limiter.limit("10/minute")
async def ocr_extract(
    request: Request,
    image: UploadFile = File(...),
    csrf_token: str = Form(...),
    lang_code: str = Form(...),
    auth: AuthContext = Depends(require_auth_context),
):
    validate_csrf(request, csrf_token)

    lang_code = lang_code.lower()
    if lang_code not in OCR_LANG_BY_CODE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported OCR language: {lang_code}",
        )
    if not (image.content_type or "").startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload must be an image.",
        )
    data = await image.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Image too large (max 8 MB).",
        )

    try:
        result = await extract_text(data, lang_code)
    except OcrUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OcrError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    return OcrExtractResponse(
        text=result.text,
        lines=result.lines,
        mean_confidence=result.mean_confidence,
        ocr_lang=lang_code,
        words=[
            {
                "text": word.text,
                "confidence": word.confidence,
                "box": {
                    "x": word.box.x,
                    "y": word.box.y,
                    "width": word.box.width,
                    "height": word.box.height,
                },
            }
            for word in result.words
        ],
    )


@router.get("/history")
async def word_history(
    limit: int = 20,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    limit = max(1, min(limit, 100))
    added_rows = await db.execute(
        select(UserAddedWord)
        .where(UserAddedWord.user_id == auth.user.id)
        .order_by(
            func.coalesce(UserAddedWord.last_searched_at, UserAddedWord.added_at).desc()
        )
        .limit(limit)
    )
    added_list = list(added_rows.scalars().all())
    if not added_list:
        return {"entries": []}

    word_ids = [a.word_id for a in added_list]
    words_lookup = await db.execute(select(Word).where(Word.id.in_(word_ids)))
    words_by_id = {w.id: w for w in words_lookup.scalars().all()}

    # All languages, not just the words' own: the mother tongue of a pair need
    # not be the learning language of any listed word.
    lang_lookup = await db.execute(select(Language))
    lang_by_id = {l.id: l for l in lang_lookup.scalars().all()}

    lex_lookup = await db.execute(
        select(WordLexicalEntry).where(WordLexicalEntry.word_id.in_(word_ids))
    )
    lex_by_word: dict[int, WordLexicalEntry] = {
        l.word_id: l for l in lex_lookup.scalars().all()
    }
    sense_lookup = await db.execute(
        select(WordSense)
        .where(
            WordSense.word_id.in_(word_ids),
            WordSense.is_trusted.is_(True),
        )
        .order_by(WordSense.is_primary.desc(), WordSense.id.asc())
    )
    senses_by_id: dict[int, WordSense] = {}
    primary_sense_by_word: dict[int, WordSense] = {}
    for sense in sense_lookup.scalars().all():
        senses_by_id[sense.id] = sense
        primary_sense_by_word.setdefault(sense.word_id, sense)

    private_lookup_rows = await db.execute(
        select(UserWordLookup)
        .where(
            UserWordLookup.user_id == auth.user.id,
            UserWordLookup.word_id.in_(word_ids),
        )
        .order_by(UserWordLookup.created_at.desc(), UserWordLookup.id.desc())
    )
    latest_private_by_pair: dict[tuple[int, int, int], UserWordLookup] = {}
    for lookup in private_lookup_rows.scalars().all():
        latest_private_by_pair.setdefault(
            (lookup.word_id, lookup.source_language_id, lookup.target_language_id),
            lookup,
        )

    native_lookup = await db.execute(
        select(WordNativeTranslation)
        .where(WordNativeTranslation.word_id.in_(word_ids))
        .order_by(WordNativeTranslation.priority.asc(), WordNativeTranslation.id.asc())
    )
    natives_by_pair: dict[tuple[int, int], list[WordNativeTranslation]] = {}
    native_texts_by_word: dict[int, set[str]] = {}
    for n in native_lookup.scalars().all():
        natives_by_pair.setdefault((n.word_id, n.native_language_id), []).append(n)
        native_texts_by_word.setdefault(n.word_id, set()).add(
            n.translation.strip().casefold()
        )

    tag_lookup = await db.execute(
        select(WordTag.word_id, Tag.slug)
        .join(Tag, Tag.id == WordTag.tag_id)
        .where(WordTag.word_id.in_(word_ids))
    )
    tags_by_word: dict[int, list[str]] = {}
    for word_id, slug in tag_lookup.all():
        tags_by_word.setdefault(word_id, []).append(slug)

    entries = []
    for added in added_list:
        word = words_by_id.get(added.word_id)
        if word is None:
            continue
        learning_code, _, mother_code = added.language_pair.partition("_")
        mother_lang = next(
            (l for l in lang_by_id.values() if l.code.lower() == mother_code.lower()),
            None,
        )
        private_lookup = (
            latest_private_by_pair.get((word.id, word.language_id, mother_lang.id))
            if mother_lang
            else None
        )
        natives = (
            natives_by_pair.get((word.id, mother_lang.id), []) if mother_lang else []
        )
        private_data = private_lookup.result_data if private_lookup else {}
        lex = lex_by_word.get(word.id)
        selected_sense_id = (
            private_lookup.selected_sense_id
            if private_lookup is not None
            else added.selected_sense_id
        )
        trusted_sense = (
            senses_by_id.get(selected_sense_id)
            if selected_sense_id is not None
            else None
        ) or primary_sense_by_word.get(word.id)
        serialized_lexical = private_data.get("lexical") if private_data else None
        lex_is_manual_translation = (
            lex is not None
            and lex.source == "manual"
            and lex.definition.strip().casefold()
            in native_texts_by_word.get(word.id, set())
        )
        if (
            serialized_lexical is None
            and lex is not None
            and not lex_is_manual_translation
        ):
            serialized_lexical = _serialize_lexical(lex)
        if serialized_lexical is None:
            if trusted_sense is not None:
                serialized_lexical = {
                    "id": None,
                    "word_id": word.id,
                    "definition": trusted_sense.definition,
                    "synonyms": trusted_sense.synonyms or [],
                    "examples": trusted_sense.examples or [],
                    "extended_content": None,
                }
        if serialized_lexical is None:
            serialized_lexical = {
                "id": None,
                "word_id": word.id,
                "definition": "",
                "synonyms": [],
                "examples": [],
                "extended_content": None,
            }
        serialized_natives = private_data.get("natives") if private_data else None
        if serialized_natives is None:
            serialized_natives = [
                _serialize_native(n, mother_code.upper()) for n in natives
            ]
        display_definition = (
            private_data.get("display_definition") if private_data else None
        )
        definition_language_code = str(
            (private_data.get("definition_language_code") if private_data else "")
            or learning_code
        ).upper()
        monolingual = _is_monolingual_pair(added.language_pair)
        if not isinstance(display_definition, dict):
            legacy_definition = str(
                serialized_lexical.get("definition") or ""
            ).strip()
            # Old manual additions copied the mother-tongue translation into
            # lexical.definition. Do not relabel that snapshot as a definition
            # in the word's language.
            is_legacy_pseudo_definition = any(
                legacy_definition.casefold()
                == str(native.get("translation") or "").strip().casefold()
                for native in serialized_natives
                if isinstance(native, dict)
            ) or legacy_definition.casefold() in native_texts_by_word.get(
                word.id, set()
            )
            if is_legacy_pseudo_definition:
                legacy_definition = (
                    trusted_sense.definition if trusted_sense is not None else ""
                )
                serialized_lexical = {
                    **serialized_lexical,
                    "definition": legacy_definition,
                }
            display_definition = {
                "text": legacy_definition,
                "language_code": definition_language_code,
            }
        entries.append(
            {
                "added_id": added.id,
                "word_id": word.id,
                "text": word.text,
                "language_pair": added.language_pair,
                "learning_language_code": learning_code.upper(),
                "mother_tongue_code": mother_code.upper(),
                "added_at": added.added_at.isoformat() if added.added_at else None,
                "lexical": serialized_lexical,
                "definition_language_code": definition_language_code,
                "display_definition": display_definition,
                "lookup_mode": (
                    private_data.get("lookup_mode")
                    if private_data
                    else None
                )
                or ("definition" if monolingual else "translation"),
                "practice_eligible": (
                    bool(private_data.get("practice_eligible"))
                    if private_data and "practice_eligible" in private_data
                    else not monolingual
                ),
                "natives": serialized_natives,
                "context": private_lookup.context if private_lookup else None,
                "question": private_lookup.question if private_lookup else None,
                "question_answer": private_lookup.answer if private_lookup else None,
                "selected_sense_id": (
                    private_lookup.selected_sense_id if private_lookup else None
                ),
                "tags": tags_by_word.get(word.id, []),
            }
        )
    return {"entries": entries}


async def _resolve_language_pair(
    db: AsyncSession,
    language_pair: str,
    *,
    allow_same: bool = False,
) -> tuple[Language, Language]:
    learning_code, _, mother_code = language_pair.lower().partition("_")
    if not learning_code or not mother_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid language_pair (expected e.g. 'en_es')",
        )
    rows = await db.execute(
        select(Language).where(Language.code.in_([learning_code.upper(), mother_code.upper()]))
    )
    by_code = {l.code.upper(): l for l in rows.scalars().all()}
    learning = by_code.get(learning_code.upper())
    mother = by_code.get(mother_code.upper())
    if learning is None or mother is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown language in pair: {language_pair}",
        )
    if learning.id == mother.id and not allow_same:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Learning and mother tongue must differ",
        )
    return learning, mother


@router.get("/manage")
async def list_user_words(
    language_pair: str,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    learning, mother = await _resolve_language_pair(
        db, language_pair, allow_same=True
    )
    pair_key = f"{learning.code.lower()}_{mother.code.lower()}"

    added_rows = await db.execute(
        select(UserAddedWord)
        .where(
            UserAddedWord.user_id == auth.user.id,
            UserAddedWord.language_pair == pair_key,
        )
        .order_by(UserAddedWord.added_at.desc())
    )
    added_list = list(added_rows.scalars().all())

    progress_rows = await db.execute(
        select(UserProgress).where(
            UserProgress.user_id == auth.user.id,
            UserProgress.item_type == ProgressItemType.WORD,
            UserProgress.language_pair == pair_key,
        )
    )
    progress_by_word: dict[int, UserProgress] = {
        p.item_id: p for p in progress_rows.scalars().all()
    }

    word_ids = sorted({a.word_id for a in added_list} | set(progress_by_word.keys()))
    if not word_ids:
        return {"entries": []}

    words_lookup = await db.execute(
        select(Word).where(Word.id.in_(word_ids), Word.language_id == learning.id)
    )
    words_by_id = {w.id: w for w in words_lookup.scalars().all()}

    native_lookup = await db.execute(
        select(WordNativeTranslation)
        .where(
            WordNativeTranslation.word_id.in_(word_ids),
            WordNativeTranslation.native_language_id == mother.id,
        )
        .order_by(WordNativeTranslation.priority.asc(), WordNativeTranslation.id.asc())
    )
    natives_by_word: dict[int, list[WordNativeTranslation]] = {}
    for n in native_lookup.scalars().all():
        natives_by_word.setdefault(n.word_id, []).append(n)

    lexical_lookup = await db.execute(
        select(WordLexicalEntry).where(WordLexicalEntry.word_id.in_(word_ids))
    )
    lexical_by_word = {
        entry.word_id: entry for entry in lexical_lookup.scalars().all()
    }
    private_rows = await db.execute(
        select(UserWordLookup)
        .where(
            UserWordLookup.user_id == auth.user.id,
            UserWordLookup.word_id.in_(word_ids),
            UserWordLookup.source_language_id == learning.id,
            UserWordLookup.target_language_id == mother.id,
        )
        .order_by(UserWordLookup.id.desc())
    )
    definitions_by_word: dict[int, str] = {}
    for lookup in private_rows.scalars().all():
        if lookup.word_id in definitions_by_word:
            continue
        display = (lookup.result_data or {}).get("display_definition")
        if isinstance(display, dict):
            text = str(display.get("text") or "").strip()
            if text:
                definitions_by_word[lookup.word_id] = text

    added_by_word = {a.word_id: a for a in added_list}
    monolingual = learning.id == mother.id

    entries = []
    for word_id in word_ids:
        word = words_by_id.get(word_id)
        if word is None:
            continue
        added = added_by_word.get(word_id)
        progress = progress_by_word.get(word_id)
        natives = natives_by_word.get(word_id, [])
        lexical = lexical_by_word.get(word_id)
        entries.append(
            {
                "word_id": word.id,
                "text": word.text,
                "translation": natives[0].translation if natives else None,
                "definition": (
                    definitions_by_word.get(word.id)
                    or (lexical.definition if lexical is not None else None)
                ),
                "lookup_mode": "definition" if monolingual else "translation",
                "in_progress": progress is not None,
                "unlocked": bool(progress.unlocked) if progress else False,
                "probability": float(progress.probability) if progress else None,
                "added_at": added.added_at.isoformat() if added and added.added_at else None,
            }
        )
    entries.sort(key=lambda e: (not e["in_progress"], e["text"]))
    return {"entries": entries}


@router.post("/manage/{word_id}/delete")
async def delete_user_word(
    word_id: int,
    request: Request,
    payload: DeleteUserWordPayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)
    pair_key = payload.language_pair.lower()
    learning, mother = await _resolve_language_pair(
        db, pair_key, allow_same=True
    )

    await db.execute(
        delete(UserAddedWord).where(
            UserAddedWord.user_id == auth.user.id,
            UserAddedWord.word_id == word_id,
            UserAddedWord.language_pair == pair_key,
        )
    )
    await db.execute(
        delete(UserProgress).where(
            UserProgress.user_id == auth.user.id,
            UserProgress.item_type == ProgressItemType.WORD,
            UserProgress.item_id == word_id,
            UserProgress.language_pair == pair_key,
        )
    )
    await db.execute(
        delete(UserWordLookup).where(
            UserWordLookup.user_id == auth.user.id,
            UserWordLookup.word_id == word_id,
            UserWordLookup.source_language_id == learning.id,
            UserWordLookup.target_language_id == mother.id,
        )
    )
    await db.commit()
    return {"ok": True}


@router.post("/add-offline")
async def add_word_offline(
    request: Request,
    payload: AddWordOfflinePayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)
    pair_key = f"{payload.learning_lang_code.lower()}_{payload.mother_lang_code.lower()}"
    learning, mother = await _resolve_language_pair(db, pair_key)

    learning_text = payload.learning_text.strip().lower()
    native_text = payload.native_text.strip()
    if not learning_text or not native_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Both words are required",
        )

    word_lookup = await db.execute(
        select(Word).where(Word.text == learning_text, Word.language_id == learning.id)
    )
    word = word_lookup.scalar_one_or_none()
    if word is None:
        word = Word(text=learning_text, language_id=learning.id)
        db.add(word)
        await db.flush()

    native_lookup = await db.execute(
        select(WordNativeTranslation).where(
            WordNativeTranslation.word_id == word.id,
            WordNativeTranslation.native_language_id == mother.id,
            WordNativeTranslation.translation == native_text,
        )
    )
    if native_lookup.scalar_one_or_none() is None:
        db.add(
            WordNativeTranslation(
                word_id=word.id,
                native_language_id=mother.id,
                translation=native_text,
                note=payload.note,
                source="manual",
                priority=0,
            )
        )
        await db.flush()

    existing_added = await db.execute(
        select(UserAddedWord).where(
            UserAddedWord.user_id == auth.user.id,
            UserAddedWord.word_id == word.id,
            UserAddedWord.language_pair == pair_key,
        )
    )
    added = existing_added.scalar_one_or_none()
    if added is None:
        added = UserAddedWord(
            user_id=auth.user.id,
            word_id=word.id,
            language_pair=pair_key,
            context_hint=payload.note,
        )
        db.add(added)
        await db.flush()
        await mark_onboarding_feature(db, user_id=auth.user.id, feature="add-word")

    preference = await ensure_user_preference(db, auth.user.id)
    force_unlocked = False
    if preference.force_unlock_added_words:
        existing_progress = await db.execute(
            select(UserProgress).where(
                UserProgress.user_id == auth.user.id,
                UserProgress.item_type == ProgressItemType.WORD,
                UserProgress.item_id == word.id,
                UserProgress.language_pair == pair_key,
            )
        )
        if existing_progress.scalar_one_or_none() is None:
            db.add(
                UserProgress(
                    user_id=auth.user.id,
                    item_type=ProgressItemType.WORD,
                    item_id=word.id,
                    language_pair=pair_key,
                    probability=1000.0,
                    unlocked=True,
                    extra_data={"source": "user_added_manual"},
                )
            )
            force_unlocked = True

    await db.commit()
    return {
        "ok": True,
        "word_id": word.id,
        "text": word.text,
        "translation": native_text,
        "language_pair": pair_key,
        "force_unlocked": force_unlocked,
    }


@router.get("/priority-queue")
async def priority_queue(
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    rows = await db.execute(
        select(UserAddedWord, Word)
        .join(Word, Word.id == UserAddedWord.word_id)
        .where(UserAddedWord.user_id == auth.user.id)
        .order_by(UserAddedWord.added_at.asc())
    )
    pending = []
    for added, word in rows.all():
        if _is_monolingual_pair(added.language_pair):
            continue
        progress_lookup = await db.execute(
            select(UserProgress.id).where(
                UserProgress.user_id == auth.user.id,
                UserProgress.item_type == ProgressItemType.WORD,
                UserProgress.item_id == word.id,
                UserProgress.language_pair == added.language_pair,
            )
        )
        if progress_lookup.scalar_one_or_none() is not None:
            continue
        pending.append(
            {
                "id": added.id,
                "word_id": word.id,
                "word_text": word.text,
                "language_pair": added.language_pair,
                "context_hint": added.context_hint,
                "added_at": added.added_at.isoformat() if added.added_at else None,
            }
        )
    return {"entries": pending}


@router.post("/{word_id}/expand")
@limiter.limit(AI_ROUTE_RATE_LIMIT, key_func=user_or_ip_key)
async def expand_word_endpoint(
    word_id: int,
    request: Request,
    payload: ExpandWordPayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)
    word_lookup = await db.execute(select(Word).where(Word.id == word_id))
    word = word_lookup.scalar_one_or_none()
    if word is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Word not found")
    lang_lookup = await db.execute(select(Language).where(Language.id == word.language_id))
    learning = lang_lookup.scalar_one_or_none()
    if learning is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Word language unknown")
    existing_lex = await db.execute(
        select(WordLexicalEntry).where(WordLexicalEntry.word_id == word.id)
    )
    existing = existing_lex.scalar_one_or_none()
    if existing is not None and existing.extended_content:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Extended content already exists for this word.",
        )
    try:
        lexical = await expand_word(db, word=word, learning_lang=learning, user_id=auth.user.id)
    except WordAIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    await db.commit()
    await db.refresh(lexical)
    return {"extended_content": lexical.extended_content or ""}


@router.post("/{word_id}/report")
async def report_translation(
    word_id: int,
    request: Request,
    payload: ReportTranslationPayload,
    auth: AuthContext = Depends(require_auth_context),
    db: AsyncSession = Depends(get_db),
):
    validate_csrf(request, payload.csrf_token)

    if payload.entry_type == "lexical":
        target_lookup = await db.execute(
            select(WordLexicalEntry).where(WordLexicalEntry.id == payload.entry_id)
        )
        target = target_lookup.scalar_one_or_none()
    else:
        target_lookup = await db.execute(
            select(WordNativeTranslation).where(WordNativeTranslation.id == payload.entry_id)
        )
        target = target_lookup.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Translation entry not found")

    target.flag_count = (target.flag_count or 0) + 1
    report = TranslationReport(
        user_id=auth.user.id,
        entry_type=payload.entry_type,
        entry_id=payload.entry_id,
        reason=payload.reason,
        status="pending",
    )
    db.add(report)
    await db.commit()
    return {"ok": True, "report_id": report.id}
