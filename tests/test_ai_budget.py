from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.rate_limit import limiter
from app.db.models import AIUsageLog, User
from app.db.session import AsyncSessionLocal
from app.services.ai_usage import AIBudgetExceeded, ensure_ai_budget, record_ai_usage


class _Usage:
    def __init__(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = prompt_tokens + completion_tokens


async def _user_id(username: str) -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(User.id).where(User.username == username))).scalar_one()


async def _clear_usage(user_id: int) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(delete(AIUsageLog).where(AIUsageLog.user_id == user_id))
        await db.commit()


async def _check(user_id: int | None) -> str | None:
    async with AsyncSessionLocal() as db:
        try:
            await ensure_ai_budget(db, user_id=user_id)
        except AIBudgetExceeded as exc:
            return exc.scope
    return None


def test_per_user_call_cap(monkeypatch, smoke_user, circle_user):
    user_id = asyncio.run(_user_id(circle_user["username"]))
    asyncio.run(_clear_usage(user_id))
    monkeypatch.setattr(settings, "ai_user_daily_calls", 2)
    monkeypatch.setattr(settings, "ai_user_daily_usd", 1000.0)
    monkeypatch.setattr(settings, "ai_global_daily_usd", 1_000_000.0)

    async def scenario() -> list[str | None]:
        scopes = [await _check(user_id)]
        for _ in range(2):
            async with AsyncSessionLocal() as db:
                await record_ai_usage(
                    db, user_id=user_id, feature="word_translate", model="gpt-4o-mini", usage=_Usage(10, 10)
                )
                # The request transaction rolls back (e.g. a later 502): the
                # usage row must survive anyway so the cap cannot be bypassed.
                await db.rollback()
            scopes.append(await _check(user_id))
        return scopes

    try:
        assert asyncio.run(scenario()) == [None, None, "user"]
    finally:
        asyncio.run(_clear_usage(user_id))


def test_per_user_cost_cap_and_global_cap(monkeypatch, smoke_user, circle_user):
    user_id = asyncio.run(_user_id(circle_user["username"]))
    asyncio.run(_clear_usage(user_id))
    monkeypatch.setattr(settings, "ai_user_daily_calls", 1000)
    monkeypatch.setattr(settings, "ai_user_daily_usd", 0.01)
    monkeypatch.setattr(settings, "ai_global_daily_usd", 1_000_000.0)

    async def spend() -> None:
        async with AsyncSessionLocal() as db:
            # gpt-4o: 10k prompt + 2k completion tokens = 0.045 USD
            await record_ai_usage(
                db, user_id=user_id, feature="chat_stream", model="gpt-4o", usage=_Usage(10_000, 2_000)
            )

    try:
        assert asyncio.run(_check(user_id)) is None
        asyncio.run(spend())
        assert asyncio.run(_check(user_id)) == "user"

        monkeypatch.setattr(settings, "ai_user_daily_usd", 1000.0)
        monkeypatch.setattr(settings, "ai_global_daily_usd", 0.0)
        assert asyncio.run(_check(None)) == "global"
        assert asyncio.run(_check(user_id)) == "global"
    finally:
        asyncio.run(_clear_usage(user_id))


def test_chat_refuses_cleanly_when_budget_is_exhausted(monkeypatch, client: TestClient, smoke_user, circle_user):
    monkeypatch.setattr(settings, "openai_api_key", "sk-test-not-used")
    monkeypatch.setattr(settings, "ai_global_daily_usd", 0.0)

    def _never_called(*args, **kwargs):  # pragma: no cover - would mean a paid call
        raise AssertionError("OpenAI must not be called when the budget is exhausted")

    monkeypatch.setattr("app.services.chat_service.AsyncOpenAI", _never_called)

    bootstrap = client.get("/api/bootstrap").json()
    login = client.post(
        "/api/auth/login",
        json={
            "username": circle_user["username"],
            "password": circle_user["password"],
            "csrf_token": bootstrap["csrf_token"],
        },
    )
    assert login.status_code == 200
    csrf_token = login.json()["csrf_token"]

    limiter.reset()
    try:
        responses = [
            client.post("/api/chat/stream", json={"message": "hola", "csrf_token": csrf_token})
            for _ in range(11)
        ]
    finally:
        limiter.reset()

    assert [r.status_code for r in responses[:10]] == [200] * 10
    assert "usage limit" in responses[0].text
    assert responses[10].status_code == 429
    assert "Too many requests" in responses[10].json()["detail"]


def test_ai_budget_exception_maps_to_429(monkeypatch, client: TestClient, smoke_user):
    from app.main import app

    @app.get("/__test_ai_budget")
    async def _raise_budget():
        raise AIBudgetExceeded("You have reached your daily limit for AI features.", scope="user")

    try:
        response = client.get("/__test_ai_budget")
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test_ai_budget"]
    assert response.status_code == 429
    assert response.json()["detail"].startswith("You have reached your daily limit")


def test_ai_word_routes_are_rate_limited_per_user(client: TestClient, smoke_user, circle_user):
    bootstrap = client.get("/api/bootstrap").json()
    login = client.post(
        "/api/auth/login",
        json={
            "username": circle_user["username"],
            "password": circle_user["password"],
            "csrf_token": bootstrap["csrf_token"],
        },
    )
    assert login.status_code == 200
    csrf_token = login.json()["csrf_token"]
    # Unknown language codes fail fast (400) without any AI call, but every
    # attempt still counts towards the per-user limit.
    payload = {
        "csrf_token": csrf_token,
        "input_text": "hola",
        "learning_lang_code": "XX",
        "mother_lang_code": "YY",
    }
    limiter.reset()
    try:
        statuses = [client.post("/api/words/add", json=payload).status_code for _ in range(21)]
    finally:
        limiter.reset()
    assert statuses[:20] == [400] * 20
    assert statuses[20] == 429
