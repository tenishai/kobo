<script lang="ts">
  // Read access on one connection, as one choice of two: Off or Full read.
  // The room works out where the agent stands (`read_access` on the account;
  // api `bab.py` `read_switch`) and this component draws it and sends the
  // pick.
  //
  // Full read: the agent holds every read permission the connection allows.
  // Off: it holds none. A pick is one call. Full read files one request for
  // everything it lacks, which a reviewer decides like any other request, so
  // the option then reads In review and both are held until it is decided.
  // While it waits, whoever filed the request or may ask for the agent can
  // take it back (Take back): the room says whether this person may
  // (`can_take_back`). Off revokes every read permission the agent holds
  // there, at once. Read held for one part of the vendor (asked for through
  // an assistant, by name) is said as that, in words, and neither option is
  // marked: Off takes it back and Full read asks for the rest.
  //
  // The option marked is what the room holds, never a guess: it moves when
  // the next read of the agent's access says so. What read only includes is
  // the vendor's to say once, above the rows (PermissionsPanel).
  import { createMutation, useQueryClient } from "@tanstack/svelte-query";
  import { listed } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount } from "../lib/api";
  import { setReadAccessMutation, withdrawAccessRequestMutation } from "../lib/queries";
  import { whenDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";

  let {
    agentName,
    account,
    label = null,
    canAsk,
    canRevoke,
    frozen = false,
  }: {
    agentName: string;
    /** The connection, with its `read_access`. */
    account: AccessAccount;
    /** The connection's name, where a vendor has several. Null: the account's own name. */
    label?: string | null;
    /** Whether this person may ask on the agent's behalf, and may take back. */
    canAsk: boolean;
    canRevoke: boolean;
    frozen?: boolean;
  } = $props();

  const uid = $props.id();
  const queryClient = useQueryClient();
  const press = createMutation(() => setReadAccessMutation(queryClient, agentName));
  const takeBack = createMutation(() => withdrawAccessRequestMutation(queryClient, agentName));

  const read = $derived(account.read_access ?? null);
  const stands = $derived(read?.state ?? "off");
  const held = $derived(stands === "on" || stands === "part");
  const canTurnOn = $derived(canAsk && (read?.asks.length ?? 0) > 0);
  const busy = $derived(press.isPending || takeBack.isPending);
  /** Nothing can be picked: no access to read, a change on its way, or a request that waits. */
  const stuck = $derived(frozen || !read || busy || stands === "waiting");
  const offLocked = $derived(stuck || (held ? !canRevoke : !canTurnOn));
  const fullLocked = $derived(stuck || (stands === "on" ? !canRevoke : !canTurnOn));
  /** The word beside the options when the agent is neither plainly off nor on. */
  const tag = $derived(stands === "part" ? "Part" : stands === "waiting" ? "In review" : null);
  /** The read requests that wait, when this person may take them back. */
  const waitingIds = $derived(read?.can_take_back ? (read.requests ?? []).map((r) => r.id) : []);

  /** How many names a line spells out before it counts the rest. */
  const NAMED = 4;
  const partWords = $derived.by(() => {
    const names = read?.part ?? [];
    return listed(names.length > NAMED ? [...names.slice(0, NAMED), `${names.length - NAMED} more`] : names);
  });
  /** The one line under the options that says where it stands, when there is something to say. */
  const status = $derived.by(() => {
    if (!read) return "";
    if (stands === "part") {
      return `Read only for part${partWords ? `: ${partWords}` : ""}.${read.waiting ? " The rest is waiting for review." : ""}`;
    }
    if (stands === "waiting") {
      if (read.requested_by) return `Waiting for review. Asked by ${read.requested_by}${read.requested_at ? `, ${whenDate(read.requested_at)}` : ""}.`;
      return "Waiting for review.";
    }
    if (stands === "on") return read.expires_at ? `Ends ${whenDate(read.expires_at)}.` : "";
    return read.why_not ?? "";
  });

  // A pressed radio marks itself in the page. The mark belongs to what the
  // room holds, so it is put back on every press and follows `stands` alone.
  let group = $state<HTMLFieldSetElement | null>(null);
  function mark(): void {
    const now = stands === "on" ? "on" : stands === "part" ? "" : "off";
    for (const input of group?.querySelectorAll<HTMLInputElement>('input[type="radio"]') ?? []) input.checked = input.value === now;
  }
  $effect(() => {
    void stands;
    mark();
  });

  function choose(on: boolean): void {
    mark();
    if (on ? stands === "on" : !held) return;
    const where = account.name;
    press.mutate(
      { connection: account.id, on },
      {
        onSuccess: (res) => {
          if (!res.changed) return;
          if (!on) {
            toast.success("Read access off", `${agentName} no longer reads ${where}; open sessions end within the hour.`);
          } else if ("status" in res && res.status && res.status !== "pending") {
            toast.success("Read access on", `${agentName} can read ${where}.`);
          } else {
            toast.success("Request sent", `Read access on ${where} is waiting for review.`);
          }
        },
        onError: (err: unknown) => toast.error(on ? "Could not request read access" : "Could not turn read access off", errorMessage(err, "Try again.")),
      },
    );
  }

  function withdraw(): void {
    const where = account.name;
    takeBack.mutate(waitingIds, {
      onSuccess: () => toast.success("Request taken back", `Read access on ${where} was not granted. Pick Full read to ask again.`),
      onError: (err: unknown) => toast.error("Could not take the request back", errorMessage(err, "Try again.")),
    });
  }
</script>

<div class="read">
  <div class="read__head">
    <span class="read__name" id="{uid}-name">{label ?? account.name}</span>
    <fieldset class="read__set" bind:this={group}>
      <legend class="panel__sr">Read-only access on {label ?? account.name}</legend>
      <label class="read__opt" class:read__opt--locked={offLocked}>
        <input type="radio" name="{uid}-read" value="off" checked={stands === "off" || stands === "waiting"} disabled={offLocked} onchange={() => choose(false)} />
        <span>Off</span>
      </label>
      <label class="read__opt" class:read__opt--locked={fullLocked}>
        <input type="radio" name="{uid}-read" value="on" checked={stands === "on"} disabled={fullLocked} onchange={() => choose(true)} />
        <span>Full read</span>
      </label>
      <span class="read__tag">
        {#if busy}Saving…{:else if tag}<span class="read__dot" aria-hidden="true"></span>{tag}{/if}
      </span>
    </fieldset>
  </div>
  {#if status}
    <p class="read__line read__status" role="status">
      {status}
      {#if waitingIds.length > 0}
        <button type="button" class="btn btn--quiet read__all read__back" disabled={frozen || takeBack.isPending} onclick={withdraw}>Take back</button>
      {/if}
    </p>
  {/if}
</div>

<style>
  .read { display: flex; min-width: 0; flex-direction: column; gap: 0.2rem; padding: var(--space-sm) 0; border-bottom: 1px solid var(--border); }
  .read:last-child { border-bottom: 0; }
  .read__head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-md); }
  .read__name { min-width: 0; flex: 1; color: var(--ink); font-size: 0.95rem; font-weight: 600; overflow-wrap: anywhere; }
  /* The two options, then one fixed place for the word, so a list of rows lines up. */
  .read__set { display: inline-flex; flex: none; align-items: center; gap: var(--space-md); margin: 0; padding: 0; border: 0; }
  .read__opt { display: inline-flex; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; white-space: nowrap; cursor: pointer; }
  .read__opt--locked { cursor: default; }
  .read__opt input { margin: 0; accent-color: var(--accent); }
  .read__tag { display: inline-flex; min-width: 5rem; align-items: center; gap: 0.4rem; color: var(--ink); font-size: 0.8rem; font-weight: 600; white-space: nowrap; }
  .read__dot { flex-shrink: 0; width: 0.5rem; height: 0.5rem; border-radius: 50%; background: var(--warn); }
  .read__line { margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.875rem; line-height: 1.45; }
  .read__status { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-sm); }
  .read__all { font-size: 0.8rem; }
  /* Quiet, and still in ink. */
  .read__back { color: var(--ink); text-decoration: underline; text-underline-offset: 0.2em; }

  @media (max-width: 40rem) {
    .read__head { flex-direction: column; align-items: flex-start; gap: var(--space-xs); }
  }
</style>
