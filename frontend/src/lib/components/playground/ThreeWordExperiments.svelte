<script lang="ts">
  import ThreeWordPicker from './ThreeWordPicker.svelte';
</script>

<section class="experiments" aria-labelledby="three-word-heading">
  <p class="eyebrow">Add words · Two interaction options</p>
  <h2 id="three-word-heading">Three words, a little less clutter.</h2>
  <p>Try selecting words in each sample, then translate your selection.</p>
  <div class="options"><ThreeWordPicker variant="chips" /><ThreeWordPicker variant="tray" /></div>
</section>

<style>
  .experiments { margin: 0 auto 3rem; max-width: 1100px; padding: 1.5rem; color: #203e38; background: #f1f6f2; border-radius: 22px; }
  .eyebrow { font-size: .75rem; color: #53675f; }
  h2 { font-size: clamp(1.5rem, 4vw, 2rem); margin: .5rem 0; }
  p { line-height: 1.5; }
  .options { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; margin-top: 1.5rem; }
  @media (max-width: 700px) { .options { grid-template-columns: 1fr; } .experiments { padding: 1rem; } }
</style>
