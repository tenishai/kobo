<script lang="ts">
  // Read access on one connection, as one switch. The room works out where
  // the agent stands (`read_access` on the account; api `bab.py`
  // `read_switch`) and this component draws it and sends the press.
  //
  // On: the agent holds every read permission the connection allows. Off: it
  // holds none. A press is one call. Turning it on files one request for
  // everything it lacks, which a reviewer decides like any other request, so
  // the switch then reads Waiting for review and is held until it is decided.
  // While it waits, whoever filed the request or may ask for the agent can
  // take it back (Take back), which puts the switch back to off: the room
  // says whether this person may (`can_take_back`).
  // Turning it off revokes every read permission the agent holds there, at
  // once. Read held for one part of the vendor (asked for through an
  // assistant, by name) is said as that, in words: the switch turns it off,
  // and one button asks for the rest. Green is all of it and red is none, so
  // a switch that is part, or waiting, is neither colour.
  //
  // The words Read only sit beside every switch, where the eye lands: the
  // switch gives read-only access and nothing else. What that includes is
  // the vendor's to say once, above the switches (PermissionsPanel).
  //
  // The switch shows what the room holds, never a guess: it moves when the
  // next read of the agent's access says so.
  import { createMutation, useQueryClient } from "@tanstack/svelte-query";
  import { listed } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount } from "../lib/api";
  import { setReadAccessMutation, withdrawAccessRequestMutation } from "../lib/queries";
  import { whenDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";
  import OnOffSwitch from "./OnOffSwitch.svelte";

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
  const state = $derived(read?.state ?? "off");
  const held = $derived(state === "on" || state === "part");
  const canTurnOn = $derived(canAsk && (read?.asks.length ?? 0) > 0);
  /** What a press of the switch would do, and whether this person may. */
  const disabled = $derived(frozen || !read || state === "waiting" || (held ? !canRevoke : !canTurnOn));
  // Short words, one width, so a list of switches lines up; the line under says the rest.
  const word = $derived(state === "part" ? "Part" : state === "waiting" ? "In review" : null);
  /** The read requests that wait, when this person may take them back. */
  const waitingIds = $derived(read?.can_take_back ? (read.requests ?? []).map((r) => r.id) : []);

  /** How many names a line spells out before it counts the rest. */
  const NAMED = 4;
  const partWords = $derived.by(() => {
    const names = read?.part ?? [];
    return listed(names.length > NAMED ? [...names.slice(0, NAMED), `${names.length - NAMED} more`] : names);
  });
  /** The one line under the switch that says where it stands, when there is something to say. */
  const status = $derived.by(() => {
    if (!read) return "";
    if (state === "part") {
      return `Read only for part${partWords ? `: ${partWords}` : ""}.${read.waiting ? " The rest is waiting for review." : ""}`;
    }
    if (state === "waiting") {
      if (read.requested_by) return `Waiting for review. Asked by ${read.requested_by}${read.requested_at ? `, ${whenDate(read.requested_at)}` : ""}.`;
      return "Waiting for review.";
    }
    if (state === "on") return read.expires_at ? `Ends ${whenDate(read.expires_at)}.` : "";
    return read.why_not ?? "";
  });

  function set(on: boolean): void {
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
        onError: (err: unknown) => toast.error(on ? "Could not turn read access on" : "Could not turn read access off", errorMessage(err, "Try again.")),
      },
    );
  }

  function withdraw(): void {
    const where = account.name;
    takeBack.mutate(waitingIds, {
      onSuccess: () => toast.success("Request taken back", `Read access on ${where} was not granted. Turn it on to ask again.`),
      onError: (err: unknown) => toast.error("Could not take the request back", errorMessage(err, "Try again.")),
    });
  }
</script>

<div class="read">
  <div class="read__head">
    <span class="read__name" id="{uid}-name">{label ?? account.name}</span>
    <span class="read__set">
      <span class="read__kind" aria-hidden="true">Read only</span>
      <OnOffSwitch
        checked={held}
        label={label ? `Read access on ${label}` : `Read access on ${account.name}`}
        {disabled}
        pending={press.isPending || takeBack.isPending}
        {word}
        neutral={state === "waiting" || state === "part"}
        onchange={(on) => set(on)}
      />
    </span>
  </div>
  {#if status}
    <p class="read__line read__status" role="status">
      {status}
      {#if state === "part" && canTurnOn}
        <button type="button" class="btn read__all" disabled={frozen || press.isPending} onclick={() => set(true)}>Turn on fully</button>
      {/if}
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
  /* What the switch gives, right beside it. */
  .read__set { --onoff-word: 4.4rem; display: inline-flex; flex: none; align-items: center; gap: var(--space-sm); }
  .read__kind { color: var(--ink); font-size: 0.875rem; white-space: nowrap; }
  .read__line { margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.875rem; line-height: 1.45; }
  .read__status { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-sm); }
  .read__all { font-size: 0.8rem; }
  /* Quiet, and still in ink. */
  .read__back { color: var(--ink); text-decoration: underline; text-underline-offset: 0.2em; }
</style>
