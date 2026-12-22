<script lang="ts">
  // The Helper model row of an agent's Model and runtime section, directly
  // under Model: the smaller model the agent uses for its small side tasks,
  // picked from the ones an admin allows as helpers, or none, which leaves
  // those tasks on the agent's own model. The same list of radios as the
  // model above it, and one Save that is live only when the choice differs,
  // because a save restarts the agent (the room writes the choice into the
  // agent's files). Anyone else who can see the agent reads the name.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import ModelPicker from "./ModelPicker.svelte";
  import { errorMessage } from "../lib/api";
  import { agentHelperModelQuery, putAgentHelperModelMutation } from "../lib/queries";
  import { toast } from "../lib/toast.svelte";

  let { agentName, canEdit = false, frozen = false }: { agentName: string; canEdit?: boolean; frozen?: boolean } = $props();

  const NONE = "None. It uses its own model.";

  const queryClient = useQueryClient();
  // svelte-ignore state_referenced_locally
  const row = createQuery(() => (agentHelperModelQuery(agentName)));
  // svelte-ignore state_referenced_locally
  const put = createMutation(() => (putAgentHelperModelMutation(queryClient, agentName)));

  // What is picked and not saved yet; null shows what the room holds. "" is none.
  let picked = $state<string | null>(null);
  const held = $derived(row.data?.helper ?? "");
  const choice = $derived(picked ?? held);
  const changed = $derived(choice !== held);
  const choiceAvailable = $derived((row.data?.options ?? []).find((m) => m.id === choice)?.available !== false);

  function save(event: SubmitEvent): void {
    event.preventDefault();
    if (!changed || put.isPending) return;
    put.mutate(choice === "" ? null : choice, {
      onSuccess: (out) => {
        picked = null;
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
          disabled={frozen || put.isPending}
          onchange={(id) => (picked = id)}
        />
      </span>
      <button type="submit" class="btn" disabled={frozen || put.isPending || !changed || !choiceAvailable}>
        {put.isPending ? "Saving…" : "Save"}
      </button>
    </form>
    <p class="helper__help">Used for small side tasks such as deciding what to remember.</p>
  {:else}
    <span class="helper__value">{line.helper_label ?? "None"}</span>
    <p class="helper__help">
      {canEdit ? "No helper models are offered yet. An admin picks them under Models." : "Used for small side tasks such as deciding what to remember."}
    </p>
  {/if}
{/if}

<style>
  /* Laid out as the Model row above it: the list, then its one button under it. */
  .helper { display: inline-flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs); }
  .helper__picker { display: block; width: 100%; max-width: 28rem; }
  .helper__value { color: var(--ink); }
  .helper__help { margin: var(--space-2xs) 0 0; color: var(--ink); font-size: 0.85rem; }
  .quiet { color: var(--muted); }
</style>
