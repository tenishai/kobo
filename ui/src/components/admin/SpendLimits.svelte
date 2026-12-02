<script lang="ts">
  // Monthly spend limits, under the Usage table: one limit for the room,
  // and an agent's own where an admin set one. The limit lives on the
  // agent's model gateway key, and the gateway is what stops the calls, so
  // each row says when the gateway does not hold what the room does. An
  // agent that calls its model directly has no key, and the row says a
  // limit cannot stop it.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import { errorMessage, formatCost, type SpendLimitLine } from "../../lib/api";
  import { formatHash } from "../../lib/router.svelte";
  import { putSpendLimitMutation, spendLimitsQuery } from "../../lib/queries";
  import { toast } from "../../lib/toast.svelte";

  const queryClient = useQueryClient();
  const limits = createQuery(() => (spendLimitsQuery()));
  const put = createMutation(() => (putSpendLimitMutation(queryClient)));

  type Choice = "room" | "none" | "amount";
  // What the dialog is editing: the room's limit, or one agent's.
  let editing = $state<{ agent: string | null } | null>(null);
  let choice = $state<Choice>("none");
  let amount = $state("");

  const room = $derived(limits.data?.measured ? limits.data.room : null);
  const dollars = $derived(Number(amount));
  const amountOk = $derived(amount.trim() !== "" && Number.isFinite(dollars) && dollars >= 0.01 && dollars <= 1_000_000);

  function resetDay(iso: string): string {
    return new Date(`${iso}T00:00:00Z`).toLocaleDateString(undefined, { month: "long", day: "numeric", timeZone: "UTC" });
  }

  function limitText(limit: number | null): string {
    return limit === null ? "No limit" : formatCost(limit);
  }

  function editRoom(): void {
    choice = room === null ? "none" : "amount";
    amount = room === null ? "" : String(room);
    editing = { agent: null };
  }

  function editAgent(line: SpendLimitLine): void {
    choice = !line.custom ? "room" : line.limit === null ? "none" : "amount";
    amount = line.custom && line.limit !== null ? String(line.limit) : "";
    editing = { agent: line.agent };
  }

  function save(event: SubmitEvent): void {
    event.preventDefault();
    if (editing === null || (choice === "amount" && !amountOk)) return;
    const agent = editing.agent;
    const limit = choice === "amount" ? dollars : null;
    put.mutate(
      agent === null ? { agent: null, limit } : { agent, custom: choice !== "room", limit },
      {
        onSuccess: (out) => {
          editing = null;
          if (out.failed.length > 0) {
            toast.error("Saved, but not in force yet", `The model gateway did not take the limit for ${out.failed.join(", ")}. Save it again to retry.`);
          } else {
            toast.success("Spend limit saved", "It is in force now. An agent that reaches it gets no more model calls until the month starts over.");
          }
        },
        onError: (err: unknown) => toast.error("Could not save the limit", errorMessage(err, "Try again.")),
      },
    );
  }
</script>

{#if limits.data?.measured}
  {@const view = limits.data}
  <div class="limits__head">
    <div>
      <h3 class="limits__title">Monthly spend limits</h3>
      <p class="page__lead">
        An agent that reaches its limit gets no more model calls until the month starts over, on {resetDay(view.resets)}.
        The amount is measured against the estimated cost above.
      </p>
    </div>
    <div class="limits__room">
      <span>Room limit: <strong>{view.room === null ? "none" : `${formatCost(view.room)} a month for each agent`}</strong></span>
      <button type="button" class="btn" onclick={editRoom}>Edit</button>
    </div>
  </div>
  {#if view.agents.length === 0}
    <p class="page__foot">No agents yet.</p>
  {:else}
    <div class="table-card">
      <table class="panel__table">
        <thead>
          <tr><th>Agent</th><th class="num">Own limit</th><th class="num">Room limit</th><th class="num">Spent this month</th><th></th></tr>
        </thead>
        <tbody>
          {#each view.agents as line (line.agent)}
            <tr>
              <td>
                <a class="name" href={formatHash({ page: "agent", name: line.agent, tab: "harness" })}>{line.agent}</a>
                {#if line.keyed === false}
                  <span class="note">Calls its model directly, so a limit cannot stop it.</span>
                {:else if line.on_gateway === false}
                  <span class="note note--warn">Not in force yet. Save its limit again.</span>
                {:else if line.limit !== null && line.spent >= line.limit}
                  <span class="note note--warn">Limit reached. No model calls until {resetDay(view.resets)}.</span>
                {/if}
              </td>
              <td class="num">{#if line.custom}{limitText(line.limit)}{:else}<span class="quiet">Not set</span>{/if}</td>
              <td class="num" class:quiet={line.custom}>{limitText(view.room)}</td>
              <td class="num">{formatCost(line.spent)}</td>
              <td class="num"><button type="button" class="btn" aria-label={`Edit ${line.agent}'s monthly spend limit`} onclick={() => editAgent(line)}>Edit</button></td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
{/if}

<Modal
  open={editing !== null}
  title="Edit monthly spend limit"
  description={editing?.agent ? `For ${editing.agent}. Its own limit takes the place of the room's.` : "For every agent that has no limit of its own."}
  size="narrow"
  onclose={() => (editing = null)}
>
  <form id="spend-limit-form" class="form" onsubmit={save}>
    <fieldset class="field field--group">
      <legend class="field__label">Limit</legend>
      {#if editing?.agent}
        <label class="option"><input type="radio" name="spend-limit" value="room" bind:group={choice} /> The room's limit ({room === null ? "none" : formatCost(room)})</label>
      {/if}
      <label class="option"><input type="radio" name="spend-limit" value="none" bind:group={choice} /> No limit</label>
      <label class="option"><input type="radio" name="spend-limit" value="amount" bind:group={choice} /> Set amount</label>
    </fieldset>
    {#if choice === "amount"}
      <label class="field">
        <span class="field__label">US dollars a month</span>
        <input class="field__input" type="text" inputmode="decimal" placeholder="50.00" bind:value={amount} required />
      </label>
    {/if}
  </form>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (editing = null)}>Cancel</button>
    <button type="submit" form="spend-limit-form" class="btn btn--primary" disabled={put.isPending || (choice === "amount" && !amountOk)}>Save</button>
  {/snippet}
</Modal>

<style>
  .limits__head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: var(--space-md); margin-top: var(--space-lg); }
  .limits__head > div:first-child { flex: 1 1 24rem; min-width: 0; }
  .limits__title { margin: 0 0 var(--space-2xs); color: var(--ink); font-size: 1.05rem; font-weight: 600; }
  .limits__room { display: inline-flex; align-items: center; gap: var(--space-sm); color: var(--ink); font-size: 0.9rem; }
  .name { font-weight: 600; color: inherit; }
  .note { display: block; color: var(--muted); font-size: 0.8rem; }
  .note--warn { color: var(--warn); }
  .quiet { color: var(--muted); }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .option { display: flex; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; }
</style>
