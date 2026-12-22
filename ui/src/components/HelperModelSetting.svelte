<script lang="ts">
  // The Helper model row of an agent's Model and runtime section, directly
  // under Model: the smaller model the agent uses for its small side tasks.
  // An agent follows the room's default until its owner picks another, the
  // way Auto compact below it follows the room's value. The list is the
  // helpers an admin allows, the room's default marked, and last a row for
  // no helper at all. A helper this agent cannot take stays in the list,
  // not to be picked, with the reason on its row; when that is the room's
  // default, the line under the list says what to do. Under the list the
  // row says whose value this is, with the
  // way back to the room's, and one Save that is live only when the choice
  // differs, because a save restarts the agent (the room writes the choice
  // into the agent's files). Anyone else who can see the agent reads the name.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import ModelPicker from "./ModelPicker.svelte";
  import { errorMessage } from "../lib/api";
  import { agentHelperModelQuery, putAgentHelperModelMutation } from "../lib/queries";
  import { toast } from "../lib/toast.svelte";

  let { agentName, canEdit = false, frozen = false }: { agentName: string; canEdit?: boolean; frozen?: boolean } = $props();

  const NONE = "No helper. Its own model does these tasks.";

  const queryClient = useQueryClient();
  // svelte-ignore state_referenced_locally
  const row = createQuery(() => (agentHelperModelQuery(agentName)));
  // svelte-ignore state_referenced_locally
  const put = createMutation(() => (putAgentHelperModelMutation(queryClient, agentName)));

  // What is chosen and not saved yet: a row of the list (`picked`, "" is no
  // helper), or the way back to the room's (`toRoom`). Both empty means the
  // row shows what the room holds.
  let picked = $state<string | null>(null);
  let toRoom = $state(false);

  const roomDefault = $derived(row.data?.default ?? null);
  // The row the list shows for what the room holds: the room's default for
  // an agent that follows it, else the agent's own ("" is no helper).
  const held = $derived(row.data?.custom ? (row.data.helper ?? "") : (roomDefault ?? ""));
  const choice = $derived(toRoom ? (roomDefault ?? "") : (picked ?? held));
  // Choosing the room's default is going back to the room's value.
  const follows = $derived(toRoom || (picked !== null ? roomDefault !== null && picked === roomDefault : row.data?.custom === false));
  const changed = $derived(follows ? row.data?.custom === true : row.data?.custom === false || choice !== held);
  const choiceAvailable = $derived((row.data?.options ?? []).find((m) => m.id === choice)?.available !== false);

  function reset(): void {
    picked = null;
    toRoom = false;
  }

  function save(event: SubmitEvent): void {
    event.preventDefault();
    if (!changed || put.isPending) return;
    put.mutate(follows ? { custom: false } : { model: choice === "" ? null : choice }, {
      onSuccess: (out) => {
        reset();
        toast.success("Saved", out.restarting ? `${agentName} restarts once with it.` : `${agentName} did not have to restart.`);
      },
      onError: (err: unknown) => toast.error("Could not save", errorMessage(err, "Try again.")),
    });
  }
</script>

{#if row.isPending}
  <span class="quiet">Reading…</span>
{:else if row.isError || !row.data}
  <span class="quiet">Could not read this just now.</span>
{:else}
  {@const line = row.data}
  {@const options = line.options ?? []}
  {#if line.off === "runtime"}
    <span class="helper__value">{line.helper_label ?? "None"}</span>
    <p class="helper__help">Update the runtime to {line.min_runtime} or later to choose one.</p>
  {:else if canEdit && options.length > 0}
    <form class="helper" onsubmit={save}>
      <span class="helper__picker">
        <ModelPicker
          models={options}
          value={choice}
          name="harness-helper-model"
          label="Helper model"
          none={NONE}
          marked={roomDefault}
          disabled={frozen || put.isPending}
          onchange={(id) => {
            // Back on the row the room holds is no choice at all.
            picked = id === held ? null : id;
            toRoom = false;
          }}
        />
      </span>
      <!-- Under the list, on one line: whose value it is, the way back, Save. -->
      <span class="helper__foot">
        <span class="helper__whose">{follows ? "The room's value" : "Its own value"}</span>
        {#if !follows && roomDefault}
          <button type="button" class="btn--link" disabled={frozen || put.isPending} onclick={() => { picked = null; toRoom = true; }}>
            Use the room's {line.default_label}
          </button>
        {/if}
        <button type="submit" class="btn" disabled={frozen || put.isPending || !changed || !choiceAvailable}>
          {put.isPending ? "Saving…" : "Save"}
        </button>
      </span>
    </form>
    <!-- One line under the row, the most pressing one. -->
    {#if line.waiting && !changed}
      <p class="helper__help">This agent cannot take the room's helper model. Pick another, or change its model.</p>
    {:else if line.in_force === false && !changed}
      <p class="helper__help">Not in force yet. The agent restarts with it.</p>
    {:else}
      <p class="helper__help">Used for small side tasks such as deciding what to remember.</p>
    {/if}
  {:else}
    <span class="helper__value">{line.helper_label ?? "None"}</span>
    {#if options.length > 0}
      <span class="helper__whose">{line.custom ? "Its own value" : "The room's value"}</span>
    {/if}
    <p class="helper__help">
      {canEdit ? "No helper models are offered yet. An admin picks them under Models." : "Used for small side tasks such as deciding what to remember."}
    </p>
  {/if}
{/if}

<style>
  /* The list, then one line under it. */
  .helper { display: flex; flex-direction: column; align-items: flex-start; gap: var(--space-xs); }
  .helper__picker { display: block; width: 100%; max-width: 28rem; }
  .helper__foot { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-sm); }
  .helper__value { color: var(--ink); }
  .helper__whose { color: var(--ink); }
  .helper__value + .helper__whose { margin-left: var(--space-sm); }
  .helper__help { margin: var(--space-2xs) 0 0; color: var(--ink); font-size: 0.85rem; }
  .quiet { color: var(--muted); }
</style>
