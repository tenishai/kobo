<script lang="ts">
  import { ArrowsClockwise, SealCheck } from "phosphor-svelte";
  // Permission requests waiting on a reviewer: who asked for what, for which
  // agent, by tier. Tick rows, Approve or Deny (a reason is required). bab
  // decides what the signed-in person may approve (the admin team, or the
  // security team for the destroy tier) and says so per permission.
  //
  // A level (lib/accessLevels.ts) is shown by what the Access tab calls it
  // and the connection it is asked on, "Full read access on acme-audit",
  // on the row itself: a reviewer should not have to open a row to learn
  // that it asks for every read permission. The names come from the room's
  // permission tree; when that cannot be read, a level shows by its id like
  // any other permission.
  //
  // A request for write access (kind `scoped`) is one change for exactly
  // what it is for. It is not a row of the table and is never part of a
  // tick-all: each is read and decided by itself (ScopedRequest), approved
  // as filed or narrowed first, or denied with a reason.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import ScopedRequest from "./ScopedRequest.svelte";
  import { listed, permissionName } from "../../lib/accessLevels";
  import { errorMessage, type AccessNarrowing, type AccessRequest } from "../../lib/api";
  import { serverDate, when } from "../../lib/time";
  import { toast } from "../../lib/toast.svelte";
  import { accessLeasesQuery, accessPickerQuery, accessRequestsQuery, decideAccessMutation, syncAccessMutation } from "../../lib/queries";

  const queryClient = useQueryClient();
  let scope = $state<"pending" | "all">("pending");
  const requests = createQuery(() => (accessRequestsQuery(scope)));
  // Credentials out in the room right now, refreshed often: an hour is short.
  const leases = createQuery(() => ({ ...accessLeasesQuery(), refetchInterval: 30_000 }));
  const picker = createQuery(() => (accessPickerQuery()));
  const decide = createMutation(() => (decideAccessMutation(queryClient)));
  const sync = createMutation(() => (syncAccessMutation(queryClient)));

  let ticked = $state<number[]>([]);
  /** The requests the reason dialog is open for: the ticked rows, or one change. */
  let denyIds = $state<number[] | null>(null);
  let reason = $state("");

  const SCOPED = "scoped";
  const every = $derived(requests.data ?? []);
  /** Requests for write access, each decided by itself. */
  const changes = $derived(every.filter((r) => r.kind === SCOPED));
  const rows = $derived(every.filter((r) => r.kind !== SCOPED));
  const pendingIds = $derived(rows.filter((r) => r.status === "pending").map((r) => r.id));
  const waiting = $derived(every.filter((r) => r.status === "pending").length);

  function toggle(id: number): void {
    ticked = ticked.includes(id) ? ticked.filter((x) => x !== id) : [...ticked, id];
  }
  function toggleAll(): void {
    ticked = ticked.length === pendingIds.length ? [] : [...pendingIds];
  }

  function approve(): void {
    const ids = [...ticked];
    decide.mutate(
      { ids, verdict: "approve" },
      {
        onSuccess: (results) => {
          const granted = results.filter((r) => r.status === "approved").length;
          const refused = results.flatMap((r) => Object.values(r.outcome ?? {})).filter((o) => o.startsWith("refused")).length;
          if (granted === 0 && refused > 0) {
            // Nothing landed: a success message here read as approved (kobo#658).
            toast.error("Nothing was granted", `The connection does not allow ${refused === 1 ? "that permission" : "those permissions"}. Open the row to see why.`);
          } else {
            toast.success(`${granted} approved`, refused ? `${refused} permission${refused === 1 ? " was" : "s were"} not granted; open a row to see why.` : "The agents may borrow credentials for these now.");
          }
          ticked = [];
        },
        onError: (err: unknown) => toast.error("Could not decide", errorMessage(err, "Try again.")),
      },
    );
  }

  function deny(event: SubmitEvent): void {
    event.preventDefault();
    const ids = [...(denyIds ?? [])];
    decide.mutate(
      { ids, verdict: "deny", reason: reason.trim() },
      {
        onSuccess: () => {
          toast.success(`${ids.length} denied`, "The owners see the reason on the agent's Permissions section.");
          ticked = ticked.filter((id) => !ids.includes(id));
          denyIds = null;
          reason = "";
        },
        onError: (err: unknown) => toast.error("Could not deny", errorMessage(err, "Try again.")),
      },
    );
  }

  /** One press for one change: as filed, or with what the reviewer changed. */
  function approveChange(r: AccessRequest, narrowing: AccessNarrowing | undefined): void {
    decide.mutate(
      { ids: [r.id], verdict: "approve", narrowing },
      {
        onSuccess: (results) => {
          if (results[0]?.status === "approved") toast.success("Approved", `${r.agent} may make this change on ${connection(r.integration)} now.`);
          else toast.error("Not approved", results[0]?.reason ?? "The request was no longer waiting.");
        },
        // The permission service's own sentence: a value that was not asked for, days out of range.
        onError: (err: unknown) => toast.error("Could not approve", errorMessage(err, "Try again.")),
      },
    );
  }

  function handleSync(): void {
    sync.mutate(undefined, {
      onSuccess: (r) => toast.success("Agents synced", `${r.agents} agent${r.agents === 1 ? "" : "s"} known to the permission service.`),
      onError: (err: unknown) => toast.error("Could not sync", errorMessage(err, "Try again.")),
    });
  }

  function tiers(r: AccessRequest): string {
    return Object.entries(r.tiers).map(([t, n]) => `${n} ${t}`).join(", ");
  }
  /** Every level the room's vendors carry, by id, as the Access tab names it. */
  const levels = $derived.by(() => {
    const map = new Map<string, string>();
    for (const v of picker.data ?? []) {
      for (const g of v.groups) {
        for (const p of g.permissions) if (p.level) map.set(p.name, permissionName(p));
      }
    }
    return map;
  });
  /** A connection's name by its id; the id itself when the tree does not carry it. */
  const connections = $derived(new Map((picker.data ?? []).flatMap((v) => v.accounts.map((a) => [a.id, a.name] as const))));
  function connection(integration: string): string {
    return connections.get(integration) ?? integration;
  }
  /** A request to ask another agent (issue #310) names the target agent as its
   * account and one permission, shown as the word it means. A level is shown
   * by its name. */
  function permLabel(p: string): string {
    return p === "a2a_ask" ? "ask" : (levels.get(p) ?? p);
  }
  /** The closed row: the levels asked for, by name and connection, then how
   * many other permissions; a request with no level reads as it always did. */
  function headline(r: AccessRequest): string {
    const named = r.permissions.filter((p) => levels.has(p)).map(permLabel);
    if (named.length === 0) return `${r.permissions.length} (${tiers(r)})`;
    const rest = r.permissions.length - named.length;
    return `${listed(named)} on ${connection(r.integration)}${rest > 0 ? `, and ${rest} more` : ""} (${tiers(r)})`;
  }
  function left(iso: string): string {
    const min = Math.max(0, Math.round((serverDate(iso).getTime() - Date.now()) / 60_000));
    return min >= 60 ? "about an hour" : `${min} min`;
  }
</script>

<section class="panel page" aria-labelledby="review-heading">
  <div class="review__head">
    <div class="page__header">
      <h2 id="review-heading" class="page__title">Review</h2>
      <p class="page__lead">Permissions, repositories and changes agents' owners asked for. Approve and the agent may borrow a credential for them; deny with a reason.</p>
    </div>
    <!-- A page-level action, so it sits with the title, not with the list. -->
    <button type="button" class="btn review__sync" disabled={sync.isPending} onclick={handleSync} title="Tell the permission service which agents exist now">
      <ArrowsClockwise size={14} aria-hidden="true" />
      Sync agents
    </button>
  </div>

  {#if leases.data && leases.data.length > 0}
    <h3 class="panel__subheading">Borrowed now</h3>
    <div class="table-card"><table class="panel__table">
      <thead><tr><th>Agent</th><th>Account</th><th>Permissions</th><th>Task</th><th>Issued</th><th>Ends in</th></tr></thead>
      <tbody>
        {#each leases.data as l (l.id)}
          <tr>
            <td><span class="panel__name">{l.agent}</span></td>
            <td>{l.integration}</td>
            <td class="quiet">{l.permissions.map(permLabel).join(", ")}</td>
            <td class="quiet">{l.task ?? ""}</td>
            <td class="quiet nowrap">{when(l.issued_at)}</td>
            <td class="nowrap">{left(l.expires_at)}</td>
          </tr>
        {/each}
      </tbody>
    </table></div>
    <h3 class="panel__subheading">Waiting for a decision</h3>
  {/if}

  {#if requests.isPending}
    <p class="panel__note">Reading the requests…</p>
  {:else if requests.isError}
    <p class="panel__note">{errorMessage(requests.error, "Access is off for this room.")}</p>
  {:else}
    <!-- Which requests to show, as two tabs; and the decision buttons only
         once something is ticked, so an empty queue is not a row of dead
         controls. -->
    <div class="review__bar">
      <div class="review__tabs" role="tablist" aria-label="Show">
        <button type="button" role="tab" class="review__tab" aria-selected={scope === "pending"} onclick={() => (scope = "pending")}>
          Waiting <span class="review__count">{waiting}</span>
        </button>
        <button type="button" role="tab" class="review__tab" aria-selected={scope === "all"} onclick={() => (scope = "all")}>
          Everything
        </button>
      </div>
      {#if ticked.length > 0}
        <div class="review__selection" role="group" aria-label="Decide the selected requests">
          <span class="review__selected">{ticked.length} selected</span>
          <button type="button" class="btn btn--danger" disabled={decide.isPending} onclick={() => (denyIds = [...ticked])}>Deny</button>
          <button type="button" class="btn btn--primary" disabled={decide.isPending} onclick={approve}>Approve</button>
        </div>
      {/if}
    </div>
    {#if changes.length > 0}
      <!-- Write access: one change a request, read and decided by itself. -->
      <section class="review__changes" aria-labelledby="review-changes">
        <h3 id="review-changes" class="panel__subheading">Write access</h3>
        {#each changes as r (r.id)}
          <ScopedRequest
            request={r}
            connection={connection(r.integration)}
            busy={decide.isPending}
            onapprove={(narrowing) => approveChange(r, narrowing)}
            ondeny={() => (denyIds = [r.id])}
          />
        {/each}
      </section>
    {/if}
    {#if every.length === 0}
      <div class="review__empty">
        <SealCheck size={28} aria-hidden="true" />
        <p class="review__empty-title">{scope === "pending" ? "Nothing waiting" : "No requests yet"}</p>
        <p class="review__empty-text">When an agent's owner asks for a permission, it shows up here for a decision.</p>
      </div>
    {:else if rows.length > 0}
      {#if changes.length > 0}<h3 class="panel__subheading">Permissions and repositories</h3>{/if}
      <div class="table-card"><table class="panel__table">
        <thead><tr>
          <th><input type="checkbox" aria-label="Select all waiting" checked={pendingIds.length > 0 && ticked.length === pendingIds.length} disabled={pendingIds.length === 0} onchange={toggleAll} /></th>
          <th>Agent</th><th>Owner</th><th>Account</th><th>Permissions</th><th>Asked</th><th>Status</th>
        </tr></thead>
        <tbody>
          {#each rows as r (r.id)}
            <tr>
              <td><input type="checkbox" aria-label={`Select request ${r.id}`} disabled={r.status !== "pending"} checked={ticked.includes(r.id)} onchange={() => toggle(r.id)} /></td>
              <td><span class="panel__name">{r.agent}</span>{#if r.team}<span class="quiet"> · {r.team}</span>{/if}</td>
              <td class="quiet">{r.owner ?? r.requested_by}</td>
              <td>{r.integration}</td>
              <td>
                {#if r.kind === "repositories"}
                  <!-- An owner's pick on a set the agent already holds a level on: what it
                       would add (and take away), and the levels the new ones would be reached with. -->
                  {@const adds = r.proposal?.added ?? []}
                  {@const drops = r.proposal?.removed ?? []}
                  <details open>
                    {#if r.proposal?.all}
                      <!-- Every repository the room's GitHub app can see, for Read alone. -->
                      <summary>Every repository, Read only{#if r.outcome?.["every repository"]}<span class="quiet"> · {r.outcome["every repository"]}</span>{/if}</summary>
                    {:else}
                    <summary>Add {adds.length} repositor{adds.length === 1 ? "y" : "ies"}{drops.length > 0 ? `, remove ${drops.length}` : ""}</summary>
                    {/if}
                    <ul class="perms">
                      {#each adds as repo (repo)}<li><code>{repo}</code>{#if r.outcome?.[repo]}<span class="quiet"> · {r.outcome[repo]}</span>{/if}</li>{/each}
                      {#each drops as repo (repo)}<li><code>{repo}</code><span class="quiet"> · {r.outcome?.[repo] ?? "to remove"}</span></li>{/each}
                    </ul>
                    <p class="reach">Would be reached with {r.permissions.map(permLabel).join(", ")} ({tiers(r)})</p>
                  </details>
                {:else}
                  <details>
                    <summary>{headline(r)}</summary>
                    <ul class="perms">
                      {#each r.permissions as p (p)}
                        <li><span class="perm" class:perm--named={levels.has(p)} title={p}>{permLabel(p)}</span>{#if r.outcome[p]}<span class="quiet"> · {r.outcome[p]}</span>{/if}</li>
                      {/each}
                    </ul>
                    {#if r.note}<p class="quiet">“{r.note}”</p>{/if}
                  </details>
                {/if}
                {#if r.all_repositories}
                  <p class="reach">On every repository the room's GitHub app can see, Read only</p>
                {:else if r.repositories && r.repositories.length > 0}
                  <!-- A GitHub request (issue #365) is for a repository set: the reviewer sees which. -->
                  <details class="repos">
                    <summary>{r.repositories.length} repositor{r.repositories.length === 1 ? "y" : "ies"}{r.kind === "repositories" ? " now" : ""}</summary>
                    <ul class="perms">
                      {#each r.repositories as repo (repo)}<li><code>{repo}</code></li>{/each}
                    </ul>
                  </details>
                {/if}
              </td>
              <td class="quiet nowrap">{when(r.created_at)}</td>
              <td>
                <span class="status status--{r.status === 'pending' ? 'warn' : r.status === 'approved' ? 'on' : r.status === 'withdrawn' ? 'off' : 'fail'}"><span class="status__dot" aria-hidden="true"></span>{r.status}</span>
                {#if r.status === "withdrawn" && r.decided_by}<span class="detail detail--who">by {r.decided_by}</span>{/if}
                {#if r.reason}<span class="quiet detail">{r.reason}</span>{/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table></div>
    {/if}
  {/if}
</section>

<Modal open={denyIds !== null} title={`Deny ${denyIds?.length ?? 0} request${denyIds?.length === 1 ? "" : "s"}`} onclose={() => (denyIds = null)}>
  <form id="deny-form" class="form" onsubmit={deny}>
    <label class="field">
      <span>Reason (the owner reads this)</span>
      <textarea class="field__input" rows="3" bind:value={reason} required></textarea>
    </label>
  </form>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (denyIds = null)}>Cancel</button>
    <button type="submit" form="deny-form" class="btn btn--primary" disabled={decide.isPending || reason.trim() === ""}>Deny</button>
  {/snippet}
</Modal>

<style>
  .review__head {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-md);
  }

  .review__head > :global(.page__header) {
    flex: 1 1 24rem;
    min-width: 0;
  }

  .review__sync {
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
  }

  .review__bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-sm);
    margin-top: var(--space-sm);
    padding-bottom: var(--space-sm);
    border-bottom: 1px solid var(--border);
  }

  .review__tabs {
    display: inline-flex;
    gap: 2px;
    padding: 3px;
    border-radius: calc(var(--radius-sm) + 3px);
    background: var(--accent-soft);
  }

  .review__tab {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    height: 2rem;
    padding: 0 var(--space-sm);
    border: none;
    border-radius: var(--radius-sm);
    background: none;
    color: var(--muted);
    font: inherit;
    font-size: 0.85rem;
    font-weight: 500;
    cursor: pointer;
  }

  .review__tab[aria-selected="true"] {
    background: var(--panel);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06), 0 0 0 1px var(--border);
    color: var(--ink);
  }

  .review__count {
    display: inline-flex;
    min-width: 1.15rem;
    height: 1.15rem;
    align-items: center;
    justify-content: center;
    padding: 0 0.3rem;
    border-radius: 999px;
    background: var(--border);
    color: var(--ink);
    font-family: var(--font-display-mono);
    font-size: 0.65rem;
  }

  .review__selection {
    display: inline-flex;
    align-items: center;
    gap: var(--space-xs);
  }

  .review__selected {
    margin-right: var(--space-xs);
    color: var(--muted);
    font-size: 0.85rem;
  }

  .review__changes {
    display: flex;
    flex-direction: column;
    gap: var(--space-xs);
    margin-top: var(--space-sm);
  }

  .review__empty {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-2xs);
    padding: var(--space-2xl) var(--space-lg);
    color: var(--muted);
    text-align: center;
  }

  .review__empty-title {
    margin: var(--space-xs) 0 0;
    color: var(--ink);
    font-size: 0.95rem;
    font-weight: 600;
  }

  .review__empty-text {
    max-width: 26rem;
    margin: 0;
    font-size: 0.85rem;
  }

  .perm { font-family: var(--font-mono); font-size: 0.85rem; }
  .perm--named { font-family: inherit; font-size: 0.9rem; }
  .perms { margin: var(--space-2xs) 0 0; padding-left: 1rem; }
  .reach { margin: var(--space-2xs) 0 0; color: var(--ink); font-size: 0.85rem; }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  .nowrap { white-space: nowrap; }
  /* Who and why, under the status: an address breaks rather than widen the table past its card. */
  .detail { display: block; font-size: 0.78rem; overflow-wrap: anywhere; }
  .detail--who { color: var(--ink); }
</style>
