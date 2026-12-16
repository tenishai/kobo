<script lang="ts">
  // Long tasks, under the spend limits: the share of its model's limit at
  // which an agent's long task is trimmed. One setting for the room and an
  // agent's own where an admin set one. The room writes it into the agent's
  // files as a count of tokens, so it needs the model's limit: the model
  // gateway reports one for most models, and an admin types one in for a
  // model it does not know. A save restarts the agents it reaches, once.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import { errorMessage, formatCount, type ContextLine, type ContextModel, type ContextUseChange } from "../../lib/api";
  import { formatHash } from "../../lib/router.svelte";
  import { contextUseQuery, putContextUseMutation } from "../../lib/queries";
  import { toast } from "../../lib/toast.svelte";

  const queryClient = useQueryClient();
  const use = createQuery(() => (contextUseQuery()));
  const put = createMutation(() => (putContextUseMutation(queryClient)));

  // What the dialog is editing: the room's share, one agent's, or a model's limit.
  type Editing = { kind: "room" } | { kind: "agent"; agent: string } | { kind: "model"; model: ContextModel };
  let editing = $state<Editing | null>(null);
  let own = $state(true);
  let amount = $state("");

  const lowest = $derived(use.data?.lowest ?? 30);
  const highest = $derived(use.data?.highest ?? 80);
  const number = $derived(Number(amount));
  const amountOk = $derived(
    amount.trim() !== "" && Number.isInteger(number) &&
      (editing?.kind === "model" ? number >= 4_000 && number <= 20_000_000 : number >= lowest && number <= highest),
  );

  const OFF: Record<NonNullable<ContextLine["off"]>, string> = {
    own_code: "Runs its own code, so the room does not set this.",
    runtime: "Its runtime is too old to trim. Update the agent.",
    size: "Its model's limit is not known, so nothing is trimmed. Set it under Model limits.",
    unread: "The model gateway did not answer, so its model's limit could not be read.",
  };

  function tokens(size: number | null): string {
    return size === null ? "Not known" : `${formatCount(size)} tokens`;
  }

  function editRoom(): void {
    own = true;
    amount = String(use.data?.room ?? "");
    editing = { kind: "room" };
  }

  function editAgent(line: ContextLine): void {
    own = line.custom;
    amount = String(line.percent);
    editing = { kind: "agent", agent: line.agent };
  }

  function editModel(model: ContextModel): void {
    own = model.source !== "gateway";
    amount = model.size === null ? "" : String(model.size);
    editing = { kind: "model", model };
  }

  function save(event: SubmitEvent): void {
    event.preventDefault();
    if (editing === null || (own && !amountOk)) return;
    const change: ContextUseChange =
      editing.kind === "room" ? { percent: number }
      : editing.kind === "agent" ? { agent: editing.agent, custom: own, percent: own ? number : null }
      : { model: editing.model.id, size: own ? number : null };
    put.mutate(change, {
      onSuccess: (out) => {
        editing = null;
        if (out.restarting.length > 0) {
          toast.success("Saved", `${out.restarting.join(", ")} ${out.restarting.length === 1 ? "restarts" : "restart"} with it in the next few minutes.`);
        } else {
          toast.success("Saved", "No agent had to restart.");
        }
      },
      onError: (err: unknown) => toast.error("Could not save", errorMessage(err, "Try again.")),
    });
  }
</script>

{#if use.data}
  {@const view = use.data}
  <div class="tasks__head">
    <div>
      <h3 class="tasks__title">Long tasks</h3>
      <p class="page__lead">
        On a long task an agent sends its model everything it has gathered so far, at every step. Once that fills the share of
        the model's limit set here, the agent drops the detail of its oldest results and carries on. At {view.stop}% it stops
        and answers with what it has.
      </p>
    </div>
    <div class="tasks__room">
      <span>Room setting: <strong>trim at {view.room}% of the model's limit</strong></span>
      <button type="button" class="btn" onclick={editRoom}>Edit</button>
    </div>
  </div>
  {#if view.agents.length === 0}
    <p class="page__foot">No agents yet.</p>
  {:else}
    <div class="table-card">
      <table class="panel__table">
        <thead>
          <tr><th>Agent</th><th class="num">Model limit</th><th class="num">Own setting</th><th class="num">Room setting</th><th></th></tr>
        </thead>
        <tbody>
          {#each view.agents as line (line.agent)}
            <tr>
              <td>
                <a class="name" href={formatHash({ page: "agent", name: line.agent, tab: "harness" })}>{line.agent}</a>
                {#if line.off}
                  <span class="note" class:note--warn={line.off !== "own_code"}>{OFF[line.off]}</span>
                {:else if line.in_force === false}
                  <span class="note note--warn">Not in force yet. The agent restarts with it.</span>
                {/if}
              </td>
              <td class="num">{tokens(line.size)}</td>
              <td class="num">{#if line.custom}{line.percent}%{:else}<span class="quiet">Not set</span>{/if}</td>
              <td class="num" class:quiet={line.custom}>{view.room}%</td>
              <td class="num">
                {#if line.off !== "own_code"}
                  <button type="button" class="btn" aria-label={`Edit where ${line.agent}'s long tasks are trimmed`} onclick={() => editAgent(line)}>Edit</button>
                {/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
  {#if view.models.length > 0}
    <h4 class="tasks__sub">Model limits</h4>
    <p class="page__foot">
      How much each model takes in one call. The model gateway reports it for the models it knows. Type one in for a model it does not.
    </p>
    <div class="table-card">
      <table class="panel__table">
        <thead>
          <tr><th>Model</th><th class="num">Limit</th><th></th></tr>
        </thead>
        <tbody>
          {#each view.models as model (model.id)}
            <tr>
              <td>
                <span class="name">{model.label}</span>
                {#if model.source === "typed"}<span class="note">Typed in.</span>{/if}
              </td>
              <td class="num" class:warn={model.size === null}>{tokens(model.size)}</td>
              <td class="num"><button type="button" class="btn" aria-label={`Edit ${model.label}'s limit`} onclick={() => editModel(model)}>Edit</button></td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
{/if}

<Modal
  open={editing !== null}
  title={editing?.kind === "model" ? "Edit model limit" : "Edit where long tasks are trimmed"}
  description={editing?.kind === "model"
    ? `For ${editing.model.label}. Every agent on it restarts once.`
    : editing?.kind === "agent"
      ? `For ${editing.agent}. Its own setting takes the place of the room's. It restarts once.`
      : "For every agent that has no setting of its own. Each one restarts once."}
  size="narrow"
  onclose={() => (editing = null)}
>
  <form id="long-tasks-form" class="form" onsubmit={save}>
    {#if editing?.kind === "agent"}
      <fieldset class="field field--group">
        <legend class="field__label">Setting</legend>
        <label class="option"><input type="radio" name="long-tasks" checked={!own} onchange={() => (own = false)} /> The room's setting ({use.data?.room}%)</label>
        <label class="option"><input type="radio" name="long-tasks" checked={own} onchange={() => (own = true)} /> Its own</label>
      </fieldset>
    {:else if editing?.kind === "model"}
      <fieldset class="field field--group">
        <legend class="field__label">Limit</legend>
        <label class="option"><input type="radio" name="long-tasks" checked={!own} onchange={() => (own = false)} /> What the model gateway reports</label>
        <label class="option"><input type="radio" name="long-tasks" checked={own} onchange={() => (own = true)} /> Type one in</label>
      </fieldset>
    {/if}
    {#if own}
      <label class="field">
        {#if editing?.kind === "model"}
          <span class="field__label">Tokens in one call</span>
          <input class="field__input" type="text" inputmode="numeric" placeholder="200000" bind:value={amount} required />
        {:else}
          <span class="field__label">Percent of the model's limit, {lowest} to {highest}</span>
          <input class="field__input" type="text" inputmode="numeric" placeholder="65" bind:value={amount} required />
        {/if}
      </label>
    {/if}
  </form>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (editing = null)}>Cancel</button>
    <button type="submit" form="long-tasks-form" class="btn btn--primary" disabled={put.isPending || (own && !amountOk)}>Save</button>
  {/snippet}
</Modal>

<style>
  .tasks__head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: var(--space-md); margin-top: var(--space-lg); }
  .tasks__head > div:first-child { flex: 1 1 24rem; min-width: 0; }
  .tasks__title { margin: 0 0 var(--space-2xs); color: var(--ink); font-size: 1.05rem; font-weight: 600; }
  .tasks__sub { margin: var(--space-md) 0 var(--space-2xs); color: var(--ink); font-size: 0.95rem; font-weight: 600; }
  .tasks__room { display: inline-flex; align-items: center; gap: var(--space-sm); color: var(--ink); font-size: 0.9rem; }
  .name { font-weight: 600; color: inherit; }
  .note { display: block; color: var(--muted); font-size: 0.8rem; }
  .note--warn, .warn { color: var(--warn); }
  .quiet { color: var(--muted); }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .option { display: flex; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; }
</style>
