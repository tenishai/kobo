<script lang="ts">
  // Permissions of one connection that are asked for one by one, each by a
  // tick: the write permissions a vendor still offers (`write` on the
  // account; a vendor whose write is asked for one change at a time has
  // none), or the read-tier permissions the Read switch does not stand for
  // (`other`). The room sends the rows, each with where it stands.
  //
  // Ticking sends nothing. One button requests what is ticked, by the route
  // every permission request takes, for the room's reviewers. A granted row
  // stays ticked and is taken back with Revoke now in the table above.
  import { createMutation, useQueryClient } from "@tanstack/svelte-query";
  import { blocked, listed, requestable, rowName } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount, type AccessRow } from "../lib/api";
  import { requestAgentAccessMutation } from "../lib/queries";
  import { serverDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";

  let {
    agentName,
    account,
    rows,
    frozen = false,
  }: {
    agentName: string;
    account: AccessAccount;
    /** The rows to tick: the account's `write`, or its `other`. */
    rows: AccessRow[];
    frozen?: boolean;
  } = $props();

  const uid = $props.id();
  const queryClient = useQueryClient();
  const ask = createMutation(() => requestAgentAccessMutation(queryClient, agentName));

  let picked = $state<string[]>([]);
  let note = $state("");
  const asking = $derived(rows.filter((r) => picked.includes(r.name) && requestable(r)));
  const locked = $derived(frozen || ask.isPending);
  /** How many names the button spells out before it counts instead. */
  const NAMED = 3;
  const button = $derived(
    asking.length === 0
      ? "Nothing selected"
      : `Request ${asking.length <= NAMED ? listed(asking.map(rowName)) : `${asking.length} permissions`}`,
  );

  function expiry(expiresAt: string | null): string {
    if (!expiresAt) return "";
    const days = Math.ceil((serverDate(expiresAt).getTime() - Date.now()) / 86_400_000);
    return days <= 1 ? ", expires today" : `, expires in ${days} days`;
  }
  function stateText(r: AccessRow): string {
    if (r.status === "granted") return `Granted${expiry(r.expires_at)}`;
    if (r.status === "pending") return "Waiting for review";
    if (r.status === "no_tool") return "No tool uses this permission yet";
    if (r.status === "repositories_required") return "Requires selected repositories";
    if (r.status === "not_permitted") return "Not permitted on this connection";
    return "";
  }
  function toggle(name: string): void {
    picked = picked.includes(name) ? picked.filter((n) => n !== name) : [...picked, name];
  }
  function send(): void {
    if (asking.length === 0) return;
    const names = asking.map(rowName);
    ask.mutate(
      { integration: account.id, permissions: asking.map((r) => r.name), note: note.trim() || null },
      {
        onSuccess: () => {
          toast.success("Request sent", `${listed(names)} on ${account.name} ${names.length === 1 ? "is" : "are"} waiting for review.`);
          picked = [];
          note = "";
        },
        onError: (err: unknown) => toast.error("Could not request", errorMessage(err, "Try again.")),
      },
    );
  }
</script>

<div class="asked">
  <div class="checks">
    {#each rows as r (r.name)}
      {@const id = `${uid}-${r.name}`}
      <label class="chk" class:chk--blocked={blocked(r)}>
        <input
          type="checkbox"
          checked={r.status === "granted" || r.status === "pending" || picked.includes(r.name)}
          disabled={locked || !requestable(r)}
          onchange={() => toggle(r.name)}
          aria-labelledby="{id}-name"
          aria-describedby={[r.description ? `${id}-desc` : "", r.status !== "available" ? `${id}-state` : ""].filter(Boolean).join(" ") || undefined}
        />
        <span class="chk__text">
          <span class="chk__name" id="{id}-name">{rowName(r)}</span>
          {#if r.description}<span class="chk__desc" id="{id}-desc">{r.description}</span>{/if}
        </span>
        {#if stateText(r)}
          <span class="state state--{r.status}" id="{id}-state">
            {#if r.status === "granted" || r.status === "pending"}<span class="state__dot" aria-hidden="true"></span>{/if}
            {stateText(r)}
          </span>
        {/if}
      </label>
    {/each}
  </div>
  <div class="apply" class:apply--live={asking.length > 0}>
    <input class="field__input" type="text" placeholder="Why (optional), for the reviewer" aria-label="Reason for the reviewer" bind:value={note} disabled={locked || asking.length === 0} />
    <button type="button" class="btn btn--primary apply__button" disabled={locked || asking.length === 0} onclick={send}>{button}</button>
  </div>
</div>

<style>
  .asked { display: flex; flex-direction: column; gap: var(--space-sm); }
  .checks { display: flex; flex-direction: column; }
  .chk { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-sm); padding: var(--space-xs) 0; border-bottom: 1px solid var(--border); cursor: pointer; }
  .chk:last-child { border-bottom: 0; }
  .chk input { margin: 0.2rem 0 0; }
  .chk--blocked { cursor: default; }
  .chk--blocked .chk__name, .chk--blocked .chk__desc { color: var(--muted); }
  .chk__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .chk__name { color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .chk__desc { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .state { display: inline-flex; align-items: center; gap: 0.4rem; color: var(--ink); font-size: 0.8rem; white-space: nowrap; }
  .state__dot { flex-shrink: 0; width: 0.5rem; height: 0.5rem; border-radius: 50%; background: var(--muted); }
  .state--granted .state__dot { background: var(--ok); }
  .state--pending .state__dot { background: var(--warn); }
  .apply { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-sm); margin: 0; }
  .apply .field__input { flex: 1 1 14rem; min-width: 0; }
  .apply__button { max-width: 100%; white-space: normal; text-align: center; }

  @media (max-width: 48rem) {
    .chk { grid-template-columns: auto minmax(0, 1fr); }
    .state { grid-column: 2; white-space: normal; }
  }
</style>
