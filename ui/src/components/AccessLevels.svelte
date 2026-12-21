<script lang="ts">
  // The picker for one connection, as two blocks. The room works out where
  // the agent stands there and sends it on the account as `read` and
  // `write` (api `bab.py` `connection_access`); this component draws those
  // and holds the pick. It derives nothing about what a level includes.
  //
  // Read access. A vendor with an `all` level gets one radio group: None,
  // Full read access (the level, with the permission service's own
  // description of it), and Selected areas, which opens a short checklist of
  // the vendor's areas, or of its read permissions when it has no areas.
  // A read permission no level covers is a row of its own under the group.
  // A vendor with no levels and one read permission gets that one row.
  //
  // Write access. One row per mutate or destroy permission. A level never
  // includes one, and the block says so.
  //
  // Picking sends nothing. One button requests what the pick adds and
  // removes what it gives up, and its text is that action in words
  // (lib/accessLevels.ts). A request goes to the room's reviewers through
  // the route the earlier list used; a removal is the Revoke route, open to
  // whoever may ask, since giving access up needs no review. The request
  // is sent first: when it fails nothing is removed.
  //
  // Permissions the service no longer offers, still held here, are one
  // line with their number and a list that opens on request.
  import { createMutation, useQueryClient } from "@tanstack/svelte-query";
  import { FULL_READ, blocked, modeOf, planOf, planText, requestable, rowName, sentenceStart, ticksOf, type ReadMode } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount, type AccessRow } from "../lib/api";
  import { requestAgentAccessMutation, revokeAgentAccessMutation } from "../lib/queries";
  import { serverDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";

  let {
    agentName,
    account,
    frozen = false,
  }: {
    agentName: string;
    /** The connection the picker is on, with its `read` and `write` blocks:
     * an account, a project, a subscription, a service's one connection or
     * an agent's repository set. */
    account: AccessAccount;
    frozen?: boolean;
  } = $props();

  const uid = $props.id();
  const queryClient = useQueryClient();
  const ask = createMutation(() => (requestAgentAccessMutation(queryClient, agentName)));
  const revoke = createMutation(() => (revokeAgentAccessMutation(queryClient, agentName)));

  const read = $derived(account.read ?? null);
  const writes = $derived(account.write ?? []);
  const legacy = $derived(read?.individual ?? []);
  const fullHeld = $derived(read?.all?.status === "granted");

  // What the person has picked and not sent. Null follows where the room
  // says the agent stands, so the group shows that until it is touched,
  // and again after a press.
  let pickedMode = $state<ReadMode | null>(null);
  let pickedTicks = $state<string[] | null>(null);
  let others = $state<string[]>([]);
  let note = $state("");
  let busy = $state(false);
  let legacyOpen = $state(false);

  const mode = $derived(pickedMode ?? (read ? modeOf(read) : "none"));
  const ticks = $derived(pickedTicks ?? (read ? ticksOf(read) : []));
  const plan = $derived(planOf(account, { mode, ticks, others }));
  const text = $derived(planText(read, plan));
  const locked = $derived(frozen || busy);
  const someLabel = $derived(read?.areas_kind === "areas" ? "Selected areas" : "Selected permissions");
  const writeLead = $derived(
    `Each write permission is requested and reviewed separately and expires.${read?.all ? " Full read access does not include any of them." : ""}`,
  );

  function expiry(expiresAt: string | null): string {
    if (!expiresAt) return "";
    const days = Math.ceil((serverDate(expiresAt).getTime() - Date.now()) / 86_400_000);
    return days <= 1 ? ", expires today" : `, expires in ${days} days`;
  }
  function stateText(r: AccessRow): string {
    if (r.status === "granted") return `Granted${expiry(r.expires_at)}`;
    if (r.status === "pending") return "Pending review";
    if (r.status === "no_tool") return "No tool uses this permission yet";
    if (r.status === "repositories_required") return "Requires selected repositories";
    if (r.status === "not_permitted") return "Not permitted on this connection";
    if (r.status === "included") {
      const by = read?.areas.find((a) => a.name === r.included_in);
      return `Included in ${by ? rowName(read, by) : FULL_READ.toLowerCase()}`;
    }
    return "";
  }

  function setMode(next: ReadMode): void {
    pickedMode = next;
  }
  function toggleTick(name: string): void {
    pickedTicks = ticks.includes(name) ? ticks.filter((n) => n !== name) : [...ticks, name];
  }
  function toggleOther(name: string): void {
    others = others.includes(name) ? others.filter((n) => n !== name) : [...others, name];
  }

  async function apply(): Promise<void> {
    if (!text.live || busy) return;
    const { request, remove } = plan;
    const words = text;
    const where = account.name;
    busy = true;
    try {
      if (request.length > 0) {
        try {
          await ask.mutateAsync({ integration: account.id, permissions: request.map((r) => r.name), note: note.trim() || null });
        } catch (err: unknown) {
          toast.error("Could not request", errorMessage(err, "Try again."));
          return;
        }
      }
      for (const r of remove) {
        try {
          await revoke.mutateAsync(r.grantId);
        } catch (err: unknown) {
          toast.error("Could not remove", errorMessage(err, "Try again."));
          return;
        }
      }
      const gone = `${agentName} no longer holds ${words.remove} on ${where}; open sessions end within the hour.`;
      if (request.length > 0) {
        const sent = `${sentenceStart(words.request)} on ${where} ${request.length === 1 ? "is" : "are"} pending review.`;
        toast.success("Request sent", remove.length > 0 ? `${sent} ${gone}` : sent);
      } else {
        toast.success("Removed", gone);
      }
      // The group goes back to following the room once the room has the change.
      await queryClient.invalidateQueries({ queryKey: ["agents", agentName, "access"] });
      pickedMode = null;
      pickedTicks = null;
      others = [];
      note = "";
    } finally {
      busy = false;
    }
  }

  function revokeOne(grantId: number, name: string): void {
    revoke.mutate(grantId, {
      onSuccess: () => toast.success("Revoked", `${agentName} no longer holds ${name} on ${account.name}; open sessions end within the hour.`),
      onError: (err: unknown) => toast.error("Could not revoke", errorMessage(err, "Try again.")),
    });
  }
  function individual(n: number): string {
    return `${n} individual permission${n === 1 ? "" : "s"}`;
  }
</script>

{#snippet state(r: AccessRow, id: string)}
  {#if r.status !== "available"}
    <span class="state state--{r.status}" {id}>
      {#if r.status === "granted" || r.status === "pending"}<span class="state__dot" aria-hidden="true"></span>{/if}
      {stateText(r)}
    </span>
  {/if}
{/snippet}

<!-- One checkbox row: the name, the permission service's description under
     it as given, and where the row stands. -->
{#snippet check(r: AccessRow, checked: boolean, disabled: boolean, onchange: () => void)}
  {@const id = `${uid}-${r.name}`}
  <label class="chk" class:chk--blocked={blocked(r)}>
    <input
      type="checkbox"
      {checked}
      disabled={locked || disabled}
      {onchange}
      aria-labelledby="{id}-name"
      aria-describedby={[r.description ? `${id}-desc` : "", r.status !== "available" ? `${id}-state` : ""].filter(Boolean).join(" ") || undefined}
    />
    <span class="chk__text">
      <span class="chk__name" id="{id}-name">{rowName(read, r)}</span>
      {#if r.description}<span class="chk__desc" id="{id}-desc">{r.description}</span>{/if}
    </span>
    {@render state(r, `${id}-state`)}
  </label>
{/snippet}

<!-- A row requested by itself: a read permission outside the three options,
     or a write permission. Granted and pending rows stay ticked; a granted
     one is removed with Revoke now in the table above, as before. -->
{#snippet single(r: AccessRow)}
  {@render check(r, r.status === "granted" || r.status === "pending" || others.includes(r.name), !requestable(r), () => toggleOther(r.name))}
{/snippet}

<div class="levels">
  {#if read && (read.all || read.other.length > 0 || legacy.length > 0)}
    <fieldset class="block">
      <legend class="block__title">Read access</legend>
      {#if read.all}
        {@const all = read.all}
        <div class="opts">
          <label class="opt" class:opt--on={mode === "none"}>
            <input type="radio" name="{uid}-read" checked={mode === "none"} disabled={locked} onchange={() => setMode("none")} aria-labelledby="{uid}-none" />
            <span class="opt__text"><span class="opt__name" id="{uid}-none">None</span></span>
          </label>
          <label class="opt" class:opt--on={mode === "all"} class:opt--blocked={blocked(all)}>
            <input
              type="radio"
              name="{uid}-read"
              checked={mode === "all"}
              disabled={locked || blocked(all)}
              onchange={() => setMode("all")}
              aria-labelledby="{uid}-all"
              aria-describedby={[all.description ? `${uid}-all-desc` : "", all.status !== "available" ? `${uid}-all-state` : ""].filter(Boolean).join(" ") || undefined}
            />
            <span class="opt__text">
              <span class="opt__name" id="{uid}-all">{FULL_READ}</span>
              {#if all.description}<span class="opt__desc" id="{uid}-all-desc">{all.description}</span>{/if}
            </span>
            {@render state(all, `${uid}-all-state`)}
          </label>
          {#if read.areas.length > 0}
            <div class="opt opt--group" class:opt--on={mode === "some"}>
              <label class="opt__head">
                <input type="radio" name="{uid}-read" checked={mode === "some"} disabled={locked} onchange={() => setMode("some")} aria-labelledby="{uid}-some" />
                <span class="opt__text"><span class="opt__name" id="{uid}-some">{someLabel}</span></span>
              </label>
              {#if mode === "some"}
                <div class="checks" role="group" aria-labelledby="{uid}-some">
                  {#each read.areas as r (r.name)}
                    <!-- A pending row stays ticked: a request is not taken back here. -->
                    {@render check(r, r.status === "pending" || ticks.includes(r.name), r.status === "pending" || blocked(r), () => toggleTick(r.name))}
                  {/each}
                </div>
              {/if}
            </div>
          {/if}
        </div>
      {/if}
      {#if read.other.length > 0}
        <div class="checks" class:checks--apart={Boolean(read.all)}>
          {#each read.other as r (r.name)}{@render single(r)}{/each}
        </div>
      {/if}
      {#if legacy.length > 0}
        <div class="legacy">
          <p class="legacy__line">
            {#if read.all && !fullHeld}
              This agent holds {individual(legacy.length)} on this connection. Requesting full read access replaces {legacy.length === 1 ? "it" : "them"}.
            {:else if read.all}
              This agent also holds {individual(legacy.length)} on this connection. Full read access already includes {legacy.length === 1 ? "it" : "them"}.
            {:else}
              This agent holds {individual(legacy.length)} on this connection that {legacy.length === 1 ? "is" : "are"} no longer offered.
            {/if}
            <button type="button" class="btn--link legacy__toggle" aria-expanded={legacyOpen} aria-controls="{uid}-legacy" onclick={() => (legacyOpen = !legacyOpen)}>
              {legacyOpen ? "Hide permissions" : "Show permissions"}
            </button>
          </p>
          {#if legacyOpen}
            <ul class="legacy__list" id="{uid}-legacy">
              {#each legacy as g (g.grant_id)}
                {@const name = rowName(read, g)}
                <li class="legacy__row">
                  <span class="legacy__name" title={g.name}>{name}</span>
                  <span class="legacy__when">Granted{expiry(g.expires_at)}</span>
                  <button type="button" class="btn btn--quiet btn--danger" disabled={locked || revoke.isPending} onclick={() => revokeOne(g.grant_id, name)}>Revoke now</button>
                </li>
              {/each}
            </ul>
          {/if}
        </div>
      {/if}
    </fieldset>
  {/if}

  {#if writes.length > 0}
    <fieldset class="block">
      <legend class="block__title">Write access</legend>
      <p class="block__lead">{writeLead}</p>
      <div class="checks">
        {#each writes as r (r.name)}{@render single(r)}{/each}
      </div>
    </fieldset>
  {/if}

  <div class="apply" class:apply--live={text.live}>
    <input class="field__input" type="text" placeholder="Why (optional), for the reviewer" aria-label="Reason for the reviewer" bind:value={note} disabled={locked || plan.request.length === 0} />
    <button type="button" class="btn btn--primary apply__button" disabled={locked || !text.live} onclick={apply}>{text.button}</button>
  </div>
  {#if text.note}<p class="apply__note" role="status">{text.note}</p>{/if}
  <p class="panel__note">Requests go to the room's reviewers (Admin › Review).</p>
</div>

<style>
  .levels { display: flex; flex-direction: column; gap: var(--space-md); }
  .block { display: flex; flex-direction: column; gap: var(--space-xs); min-width: 0; margin: 0; padding: 0; border: 0; }
  .block__title { margin: 0 0 var(--space-xs); padding: 0; color: var(--ink); font-size: 0.95rem; font-weight: 600; }
  .block__lead { margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }

  .opts { display: flex; flex-direction: column; gap: var(--space-xs); }
  .opt { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-sm); padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); cursor: pointer; }
  .opt:hover { border-color: var(--ring); }
  .opt--on { border-color: var(--accent); background: var(--accent-soft); }
  .opt--blocked { cursor: default; }
  .opt--blocked .opt__name, .opt--blocked .opt__desc { color: var(--muted); }
  /* The third option holds its checklist, so the label is its first row and
     the option itself is a plain box. */
  .opt--group { display: flex; flex-direction: column; align-items: stretch; gap: var(--space-sm); cursor: default; }
  .opt__head { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: start; column-gap: var(--space-sm); cursor: pointer; }
  .opt input, .chk input { margin: 0.2rem 0 0; }
  .opt__text, .chk__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .opt__name { color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .opt__desc, .chk__desc { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }

  .checks { display: flex; flex-direction: column; }
  .opt--group .checks { margin-left: calc(var(--space-sm) + 1rem); border-top: 1px solid var(--border); }
  .checks--apart { margin-top: var(--space-xs); }
  .chk { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-sm); padding: var(--space-xs) 0; border-bottom: 1px solid var(--border); cursor: pointer; }
  .chk:last-child { border-bottom: 0; }
  .chk--blocked { cursor: default; }
  .chk--blocked .chk__name, .chk--blocked .chk__desc { color: var(--muted); }
  .chk__name { color: var(--ink); font-size: 0.9rem; font-weight: 600; }

  .state { display: inline-flex; align-items: center; gap: 0.4rem; color: var(--ink); font-size: 0.8rem; white-space: nowrap; }
  .state__dot { flex-shrink: 0; width: 0.5rem; height: 0.5rem; border-radius: 50%; background: var(--muted); }
  .state--granted .state__dot { background: var(--ok); }
  .state--pending .state__dot { background: var(--warn); }

  .legacy { display: flex; flex-direction: column; gap: var(--space-xs); margin-top: var(--space-xs); padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); }
  .legacy__line { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .legacy__toggle { margin-left: var(--space-2xs); font-size: 0.9rem; }
  .legacy__list { display: flex; flex-direction: column; max-height: 18rem; margin: 0; padding: 0; overflow: auto; list-style: none; }
  .legacy__row { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; align-items: center; column-gap: var(--space-sm); padding: var(--space-2xs) 0; border-top: 1px solid var(--border); font-size: 0.85rem; }
  .legacy__name { color: var(--ink); font-weight: 600; }
  .legacy__when { color: var(--ink); }

  .apply { position: sticky; bottom: 0; display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-sm); margin: 0; padding: var(--space-sm); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel, var(--bg)); }
  .apply--live { border-color: var(--accent, var(--border)); }
  .apply .field__input { flex: 1 1 14rem; min-width: 0; }
  .apply__button { max-width: 100%; white-space: normal; text-align: center; }
  .apply__note { margin: 0; color: var(--ink); font-size: 0.85rem; line-height: 1.5; }

  @media (max-width: 48rem) {
    .opt, .chk { grid-template-columns: auto minmax(0, 1fr); }
    .state { grid-column: 2; white-space: normal; }
  }
</style>
