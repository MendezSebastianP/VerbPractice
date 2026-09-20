<script lang="ts">
  export let variant: 'chips' | 'tray' = 'chips';
  const words = ['We', 'followed', 'the', 'narrow', 'path', 'along', 'the', 'river', 'bank'];
  const translations = ['Nous', 'avons suivi', 'le', 'étroit', 'chemin', 'le long de', 'la', 'rivière', 'rive'];
  let selected: number[] = [];
  let translated: number[] = [];
  let open = false;
  let message = '';

  function toggle(index: number): void {
    if (selected.includes(index)) selected = selected.filter((item) => item !== index);
    else if (selected.length < 3) selected = [...selected, index];
    else { message = 'Three words selected. Remove one to choose another.'; return; }
    translated = [];
    message = '';
  }
</script>

<article class="picker">
  <header>
    <span class="option">{variant === 'chips' ? 'A · Selection strip' : 'B · Foldaway tray'}</span>
    <h3>{variant === 'chips' ? 'Keep your words in view' : 'Keep the text in view'}</h3>
    <p>{variant === 'chips' ? 'A small row holds your selection as you read.' : 'One counter opens your selection when you need it.'}</p>
  </header>
  <div class="passage" aria-label="Sample text: select up to three words">
    {#each words as word, index}
      <button type="button" aria-pressed={selected.includes(index)} on:click={() => toggle(index)}>{word}</button>
    {/each}
    <span>.</span>
  </div>
  <div class="selection-bar">
    {#if variant === 'tray'}
      <button class="counter" type="button" aria-expanded={open} on:click={() => open = !open}>
        {selected.length}/3 selected <span aria-hidden="true">{open ? '−' : '+'}</span>
      </button>
    {:else}
      <span class="counter">{selected.length}/3</span>
    {/if}
    <button class="translate" type="button" disabled={!selected.length} on:click={() => { translated = [...selected]; open = false; message = ''; }}>
      Translate{selected.length ? ` ${selected.length}` : ''} →
    </button>
  </div>
  {#if variant === 'chips' || open}
    <div class="chips" aria-label="Selected words">
      {#each selected as index}
        <button type="button" aria-label={`Remove ${words[index]}`} on:click={() => toggle(index)}>{words[index]} <span aria-hidden="true">×</span></button>
      {:else}
        <span class="hint">Tap up to three words above.</span>
      {/each}
    </div>
  {/if}
  <div class="results" aria-live="polite">
    {#if message}<p>{message}</p>{/if}
    {#each translated as index}
      <div><strong>{words[index]}</strong><span>{translations[index]}</span></div>
    {/each}
  </div>
  <small>Interactive sample · English → French · Nothing added to your pool</small>
</article>

<style>
  .picker { min-width: 0; padding: clamp(1rem, 3vw, 1.7rem); border: 1px solid #c9d6d1; border-radius: 18px; background: #fff; color: #203e38; font-family: inherit; }
  .option { font-size: .75rem; font-weight: 750; color: #4e7167; }
  h3 { margin: .6rem 0; font-size: 1.35rem; }
  p { margin: 0; line-height: 1.5; font-size: .9rem; color: #53675f; }
  .passage { padding: 1.4rem 0; min-height: 8rem; font-size: 1.3rem; line-height: 1.9; }
  button { font: inherit; cursor: pointer; }
  .passage button { border: 0; border-radius: 5px; background: transparent; color: inherit; padding: 2px 5px; }
  .passage button:hover { background: #edf5f0; }
  .passage button[aria-pressed='true'] { background: #d5ebdf; box-shadow: inset 0 -2px #3c7e60; }
  .selection-bar { display: flex; align-items: center; justify-content: space-between; gap: .5rem; border-top: 1px solid #dce5df; padding-top: .8rem; }
  .counter { border: 0; background: transparent; color: #53675f; padding: .5rem 0; font-size: .85rem; }
  .counter span { margin-left: .7rem; }
  .translate { background: #285a46; color: white; border: 0; border-radius: 8px; padding: .65rem .9rem; font-size: .85rem; }
  .translate:disabled { opacity: .45; cursor: default; }
  .chips { display: flex; flex-wrap: wrap; gap: .4rem; min-height: 2.5rem; align-items: center; margin-top: .65rem; }
  .chips button { border: 1px solid #c9d6d1; border-radius: 18px; background: #f1f6f2; color: #203e38; padding: .4rem .65rem; font-size: .8rem; }
  .chips span { margin-left: .3rem; }
  .hint, small { color: #53675f; font-size: .75rem; }
  small { display: block; margin-top: 1rem; line-height: 1.5; }
  .results div { display: flex; justify-content: space-between; gap: 1rem; border-bottom: 1px solid #dce5df; padding: .65rem 0; }
  .results p { margin-top: .6rem; }
  button:focus-visible { outline: 3px solid #b36b23; outline-offset: 3px; }
</style>
