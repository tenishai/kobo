<script lang="ts">
  // What a change opens, one entry each: the sentence that says what it is
  // for, the exact rule or tool under it, then what holds it (an AWS
  // statement's actions, resources and conditions; a tool's arguments). The
  // words come from `lib/opens.ts`, which reads every form the permission
  // service sends. Drawn as plain text: nothing here is markup from outside.
  import type { AccessOpens, AccessScope } from "../lib/api";
  import { accountLine, opensView } from "../lib/opens";

  let { opens, scope = null }: { opens: AccessOpens[]; scope?: AccessScope | null } = $props();

  const account = $derived(accountLine(scope));
  const views = $derived(opens.map((o) => opensView(o, scope)));
</script>

{#if account}<p class="opens__account">In the account {account}</p>{/if}
<ul class="opens">
  {#each views as v, i (i)}
    <li class="opens__item">
      {#if v.line}<span class="opens__line">{v.line}</span>{/if}
      {#if v.code}<code class="opens__code">{v.code}</code>{/if}
      {#each v.details as d, j (j)}
        <span class="opens__detail">
          {#if d.label}<span class="opens__label">{d.label}</span>{/if}
          {#if d.exact}
            <span class="opens__values">{#each d.values as value (value)}<code class="opens__exact">{value}</code>{/each}</span>
          {:else if d.values.length > 1}
            <span class="opens__values">{#each d.values as value (value)}<span>{value}</span>{/each}</span>
          {:else}
            <span>{d.values[0] ?? ""}</span>
          {/if}
        </span>
      {/each}
    </li>
  {/each}
</ul>

<style>
  .opens__account { margin: 0; color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .opens { display: flex; flex-direction: column; gap: 0.5rem; margin: 0; padding-left: 1.1rem; color: var(--ink); font-size: 0.9rem; line-height: 1.45; }
  .opens__item { min-width: 0; }
  .opens__line { display: block; }
  .opens__code { display: block; font-family: var(--font-mono); font-size: 0.8rem; overflow-wrap: anywhere; }
  .opens__detail { display: grid; grid-template-columns: 6rem minmax(0, 1fr); column-gap: var(--space-sm); align-items: baseline; margin-top: 0.15rem; }
  .opens__detail > :only-child { grid-column: 1 / -1; }
  .opens__label { font-size: 0.85rem; font-weight: 600; }
  .opens__values { display: flex; min-width: 0; flex-direction: column; gap: 0.1rem; }
  .opens__exact { font-family: var(--font-mono); font-size: 0.8rem; overflow-wrap: anywhere; }

  @media (max-width: 48rem) {
    .opens__detail { grid-template-columns: minmax(0, 1fr); }
  }
</style>
