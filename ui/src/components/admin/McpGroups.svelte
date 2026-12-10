<script lang="ts">
  // Which of the room's groups an MCP server is offered to. With none chosen every
  // group's agents see it on their Access tab; with some chosen, only theirs do, and only
  // they may ask for it. A room with no groups of its own has nothing to choose, so the
  // field is not shown there.
  import { createQuery } from "@tanstack/svelte-query";
  import { groupsQuery } from "../../lib/queries";

  let { groups = $bindable([]) }: { groups?: string[] } = $props();

  const room = createQuery(() => groupsQuery());
  // A group the server is already kept to stays listed, whether or not the menus show it.
  const names = $derived((room.data ?? []).map((g) => g.name));
  const open = $derived(names.filter((n) => !groups.includes(n)));
  let pick = $state("");

  function add(): void {
    if (pick && !groups.includes(pick)) groups = [...groups, pick].sort((a, b) => a.localeCompare(b));
    pick = "";
  }
</script>

{#if names.length > 1 || groups.length > 0}
  <div class="field">
    <label for="integration-groups">Offer it to</label>
    {#if groups.length > 0}
      <div class="chip-row">
        {#each groups as g (g)}
          <span class="chip">{g}
            <button type="button" class="chip__remove" aria-label="Remove {g}" onclick={() => (groups = groups.filter((x) => x !== g))}>×</button>
          </span>
        {/each}
      </div>
    {/if}
    <select id="integration-groups" bind:value={pick} onchange={add}>
      <option value="">{groups.length > 0 ? "Add another group" : "Every group"}</option>
      {#each open as n (n)}
        <option value={n}>{n}</option>
      {/each}
    </select>
    <p class="say">
      {#if groups.length > 0}Only agents in {groups.length === 1 ? "this group" : "these groups"} see this server on their Access tab and may ask for it. An agent that already holds it keeps it until an admin takes it back.
      {:else}Agents in every group see this server on their Access tab. Choose one or more groups to offer it to their agents alone.{/if}
    </p>
  </div>
{/if}

<style>
  .say { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
</style>
