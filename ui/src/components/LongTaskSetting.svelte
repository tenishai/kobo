<script lang="ts">
  // The Auto compact row of an agent's Model and runtime section: the share
  // of its model's limit at which the agent trims old tool results, the
  // room's unless the agent has one of its own. The same setting an admin
  // edits under Usage. The percentage is the row; whoever may change it
  // types another in place and saves once, because a save restarts the
  // agent (the room writes the setting into the agent's files). Anyone else
  // who can see the agent reads it.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { errorMessage, formatCount, type ContextLine } from "../lib/api";
  import { agentContextUseQuery, putAgentContextUseMutation } from "../lib/queries";
  import { toast } from "../lib/toast.svelte";

  let { agentName, canEdit = false, frozen = false }: { agentName: string; canEdit?: boolean; frozen?: boolean } = $props();

  const queryClient = useQueryClient();
  // svelte-ignore state_referenced_locally
  const use = createQuery(() => (agentContextUseQuery(agentName)));
  // svelte-ignore state_referenced_locally
  const put = createMutation(() => (putAgentContextUseMutation(queryClient, agentName)));

  // What is typed and not saved yet: a percentage of its own (`typed`), or
  // the way back to the room's (`toRoom`). Both empty means the row shows
  // what the room holds.
  let typed = $state<string | null>(null);
  let toRoom = $state(false);

  const lowest = $derived(use.data?.lowest ?? 30);
  const highest = $derived(use.data?.highest ?? 80);
  const shown = $derived(toRoom ? String(use.data?.room ?? "") : (typed ?? String(use.data?.percent ?? "")));
  const number = $derived(Number(shown));
  const amountOk = $derived(shown.trim() !== "" && Number.isInteger(number) && number >= lowest && number <= highest);
  // A typed number that is the one in force changes nothing.
  const changed = $derived(toRoom ? use.data?.custom === true : typed !== null && number !== use.data?.percent);
  const own = $derived(toRoom ? false : changed || use.data?.custom === true);

  // Why nothing is trimmed for this agent. An agent that runs its own code
  // never gets this row, so it has no sentence here.
  const OFF: Record<Exclude<NonNullable<ContextLine["off"]>, "own_code">, string> = {
    runtime: "Off for now. Its runtime is too old. Update the runtime first.",
    size: "Off for now. This model's limit is not known. An admin can set it under Usage.",
    unread: "Could not read this model's limit just now.",
  };

  function reset(): void {
    typed = null;
    toRoom = false;
  }

  function save(event: SubmitEvent): void {
    event.preventDefault();
    if (!changed || put.isPending || (!toRoom && !amountOk)) return;
    put.mutate({ custom: !toRoom, percent: toRoom ? null : number }, {
      onSuccess: (out) => {
        reset();
        toast.success("Saved", out.restarting ? `${agentName} restarts with it in the next few minutes.` : `${agentName} did not have to restart.`);
      },
      onError: (err: unknown) => toast.error("Could not save", errorMessage(err, "Try again.")),
    });
  }
</script>

{#if use.isPending}
  <span class="quiet">Reading…</span>
{:else if use.isError || !use.data}
  <span class="quiet">Could not read this just now.</span>
{:else}
  {@const line = use.data}
  <form class="compact" onsubmit={save}>
    {#if canEdit}
      <span class="compact__field">
        <input
          class="field__input compact__input"
          type="text"
          inputmode="numeric"
          aria-label="Auto compact, percent of the model's limit"
          aria-invalid={!amountOk || undefined}
          value={shown}
          disabled={frozen || put.isPending}
          oninput={(event) => {
            typed = event.currentTarget.value;
            toRoom = false;
          }}
          onkeydown={(event) => {
            if (event.key === "Escape") reset();
          }}
        />
        <span class="compact__unit" aria-hidden="true">%</span>
      </span>
    {:else}
      <span class="compact__value">{line.percent}%</span>
    {/if}
    <span class="compact__whose">{own ? "Its own value" : "The room's value"}</span>
    {#if canEdit && own}
      <button type="button" class="btn--link" disabled={frozen || put.isPending} onclick={() => { typed = null; toRoom = true; }}>
        Use the room's {line.room}%
      </button>
    {/if}
    {#if canEdit}
      <button type="submit" class="btn" disabled={frozen || put.isPending || !changed || (!toRoom && !amountOk)}>
        {put.isPending ? "Saving…" : "Save"}
      </button>
    {/if}
  </form>
  <!-- One line under the row, the most pressing one. -->
  {#if canEdit && !amountOk}
    <p class="compact__help compact__help--fail" role="alert">A whole number from {lowest} to {highest}.</p>
  {:else if line.off && line.off !== "own_code"}
    <p class="compact__help">{OFF[line.off]}</p>
  {:else if line.in_force === false}
    <p class="compact__help">Not in force yet. The agent restarts with it.</p>
  {:else}
    <p class="compact__help">
      Trims old tool results at this share of the model's limit{typeof line.trim_at === "number" ? ` (${formatCount(line.trim_at)} tokens)` : ""}. Stops at {line.stop}%.
    </p>
  {/if}
{/if}

<style>
  .compact { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-sm); }
  .compact__field { display: inline-flex; align-items: center; gap: var(--space-2xs); }
  .compact__input { width: 4.25rem; font-size: 1rem; font-weight: 600; font-variant-numeric: tabular-nums; text-align: right; }
  .compact__unit, .compact__value { color: var(--ink); font-size: 1rem; font-weight: 600; }
  .compact__whose { color: var(--ink); }
  .compact__help { margin: 0; color: var(--ink); font-size: 0.85rem; }
  .compact__help--fail { color: var(--fail); }
  .quiet { color: var(--muted); }
</style>
