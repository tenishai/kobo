<script lang="ts">
  // Where this agent's long tasks are trimmed, on its own page: the share
  // of its model's limit, the room's unless the agent has one of its own.
  // The same setting an admin edits under Usage. An owner sets it here;
  // anyone else who can see the agent reads it. A save restarts the agent
  // once, because the room writes the setting into the agent's files.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "./Modal.svelte";
  import { errorMessage, formatCount, type ContextLine } from "../lib/api";
  import { agentContextUseQuery, putAgentContextUseMutation } from "../lib/queries";
  import { toast } from "../lib/toast.svelte";

  let { agentName, canEdit = false, frozen = false }: { agentName: string; canEdit?: boolean; frozen?: boolean } = $props();

  const queryClient = useQueryClient();
  const use = createQuery(() => (agentContextUseQuery(agentName)));
  // svelte-ignore state_referenced_locally
  const put = createMutation(() => (putAgentContextUseMutation(queryClient, agentName)));

  let editing = $state(false);
  let own = $state(false);
  let amount = $state("");

  const lowest = $derived(use.data?.lowest ?? 30);
  const highest = $derived(use.data?.highest ?? 80);
  const number = $derived(Number(amount));
  const amountOk = $derived(amount.trim() !== "" && Number.isInteger(number) && number >= lowest && number <= highest);

  // Why nothing is trimmed for this agent. An agent that runs its own code
  // never gets this row, so it has no sentence here.
  const OFF: Record<Exclude<NonNullable<ContextLine["off"]>, "own_code">, string> = {
    runtime: "Not trimmed. Its runtime is too old for this. Update the runtime first.",
    size: "Not trimmed. This model's limit is not known. An admin can set it under Usage.",
    unread: "Could not read this model's limit just now.",
  };

  function edit(): void {
    own = use.data?.custom ?? false;
    amount = String(use.data?.percent ?? "");
    editing = true;
  }

  function save(event: SubmitEvent): void {
    event.preventDefault();
    if (own && !amountOk) return;
    put.mutate({ custom: own, percent: own ? number : null }, {
      onSuccess: (out) => {
        editing = false;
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
  <span class="row">
    {#if line.off && line.off !== "own_code"}
      <span>{OFF[line.off]}</span>
    {:else}
      <span>
        Trimmed at {line.percent}% of the model's limit{typeof line.trim_at === "number" ? ` (${formatCount(line.trim_at)} tokens)` : ""}.
        {line.custom ? "Its own setting." : "The room's setting."}
      </span>
    {/if}
    {#if canEdit}
      <button type="button" class="btn" disabled={frozen} aria-label="Edit where long tasks are trimmed" onclick={edit}>Edit</button>
    {/if}
  </span>
  {#if !line.off && line.in_force === false}
    <p class="panel__note">Not in force yet. The agent restarts with it.</p>
  {/if}
  <p class="panel__note">
    On a long task the agent drops the detail of its oldest results once it reaches this point, and carries on.
    At {line.stop}% it stops and answers with what it has.
  </p>
{/if}

<Modal
  open={editing}
  title="Edit where long tasks are trimmed"
  description={`For ${agentName}. Its own setting takes the place of the room's. It restarts once.`}
  size="narrow"
  onclose={() => (editing = false)}
>
  <form id="long-task-form" class="form" onsubmit={save}>
    <fieldset class="field field--group">
      <legend class="field__label">Setting</legend>
      <label class="option"><input type="radio" name="long-task" checked={!own} onchange={() => (own = false)} /> The room's setting ({use.data?.room}%)</label>
      <label class="option"><input type="radio" name="long-task" checked={own} onchange={() => (own = true)} /> Its own</label>
    </fieldset>
    {#if own}
      <label class="field">
        <span class="field__label">Percent of the model's limit, {lowest} to {highest}</span>
        <input class="field__input" type="text" inputmode="numeric" placeholder="65" bind:value={amount} required />
      </label>
    {/if}
  </form>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (editing = false)}>Cancel</button>
    <button type="submit" form="long-task-form" class="btn btn--primary" disabled={put.isPending || (own && !amountOk)}>Save</button>
  {/snippet}
</Modal>

<style>
  .row { display: inline-flex; flex-wrap: wrap; align-items: center; gap: var(--space-sm); }
  .quiet { color: var(--muted); }
  .option { display: flex; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; }
</style>
