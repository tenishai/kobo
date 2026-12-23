<script lang="ts">
  // One connection as one choice of three: No access, Read only, Read and
  // write. For a connection whose whole offer is one read and one write
  // permission (a connected MCP server: its read tools, or every tool), in
  // place of the Read switch and a one-row list of write permissions. The
  // room says where the agent stands (`read_write` on the account; api
  // `bab.py` `read_write`) and this component draws it and sends the pick.
  //
  // A pick files what the switch and a ticked write permission file. Read
  // only is the switch's own request. Read and write is one request for
  // both permissions. Each waits for a reviewer, and until then the option
  // asked for reads Waiting for review and whoever may ask can take it
  // back. Going down needs no review: Read only from Read and write revokes
  // the write permission, No access revokes both.
  //
  // The option marked is what the agent holds, never a guess: it moves when
  // the next read of the agent's access says so. Where what it holds is
  // none of the three (the write permission without read access), none is
  // marked and one line says what it holds.
  import { createMutation, useQueryClient } from "@tanstack/svelte-query";
  import { rowName } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount } from "../lib/api";
  import { setAccessChoiceMutation, withdrawAccessRequestMutation, type AccessChoiceSteps } from "../lib/queries";
  import { whenDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";

  type Level = "none" | "read" | "read_write";

  let {
    agentName,
    account,
    canAsk,
    canRevoke,
    frozen = false,
  }: {
    agentName: string;
    /** The connection, with its `read_write` and its `read_access`. */
    account: AccessAccount;
    /** Whether this person may ask on the agent's behalf, and may take back. */
    canAsk: boolean;
    canRevoke: boolean;
    frozen?: boolean;
  } = $props();

  const uid = $props.id();
  const queryClient = useQueryClient();
  const pick = createMutation(() => setAccessChoiceMutation(queryClient, agentName));
  const takeBack = createMutation(() => withdrawAccessRequestMutation(queryClient, agentName));

  const choice = $derived(account.read_write ?? null);
  const read = $derived(account.read_access ?? null);
  const held = $derived(choice?.held ?? "none");
  const waiting = $derived(choice?.waiting ?? null);
  const write = $derived(choice?.write ?? null);
  const reads = $derived(read?.state === "on" || read?.state === "part");
  const changes = $derived(write?.status === "granted");
  const busy = $derived(pick.isPending || takeBack.isPending);
  /** The requests that wait, when this person may take them back. */
  const waitingIds = $derived(choice?.can_take_back ? choice.requests.map((r) => r.id) : []);

  const OPTIONS: { value: Level; label: string }[] = [
    { value: "none", label: "No access" },
    { value: "read", label: "Read only" },
    { value: "read_write", label: "Read and write" },
  ];
  /** What an option gives, in the catalogue's own words. */
  function about(level: Level): string {
    if (level === "none") return "The agent reaches nothing here.";
    if (level === "read") return read?.covers ?? "";
    return write?.description ?? (write ? rowName(write) : "");
  }
  /** The calls a pick takes, or null when there is nothing to do. */
  function stepsFor(level: Level): AccessChoiceSteps | null {
    if (!choice || !write || level === held) return null;
    const steps: AccessChoiceSteps = { connection: account.id };
    if (level === "none") {
      if (reads) steps.readOff = true;
      if (changes) steps.revoke = write.grant_id;
    } else if (level === "read") {
      if (changes) steps.revoke = write.grant_id;
      if (!reads && choice.asks_read.length > 0) steps.readOn = true;
    } else {
      const asks = [...choice.asks_read, ...(write.status === "available" ? [write.name] : [])];
      if (asks.includes(write.name)) steps.request = asks;
      else if (asks.length > 0) steps.readOn = true;
    }
    return steps.readOff || steps.revoke != null || steps.readOn || steps.request ? steps : null;
  }
  /** Whether a pick asks a reviewer for something. */
  function asks(steps: AccessChoiceSteps): boolean {
    return Boolean(steps.readOn || steps.request);
  }
  function locked(level: Level): boolean {
    if (frozen || busy || !choice) return true;
    if (level === held) return false;
    const steps = stepsFor(level);
    if (!steps) return true;
    // One request at a time: while one waits, only going down is open.
    if (asks(steps) && (waiting !== null || !canAsk)) return true;
    return (steps.readOff || steps.revoke != null) ? !canRevoke : false;
  }

  /** The one line under the options, when there is something to say. */
  const status = $derived.by(() => {
    if (!choice || !write) return "";
    if (waiting) {
      if (choice.requested_by) return `Asked by ${choice.requested_by}${choice.requested_at ? `, ${whenDate(choice.requested_at)}` : ""}.`;
      return "A request is waiting.";
    }
    if (held === "other") {
      if (changes && !reads) return `Holds ${rowName(write)} without read access.`;
      return read?.part.length ? `Read access to part: ${read.part.join(", ")}.` : "";
    }
    if (held === "read_write" && write.expires_at) return `Write access ends ${whenDate(write.expires_at)}.`;
    return read?.why_not ?? "";
  });

  // A pressed radio marks itself in the page. The mark belongs to what the
  // room holds, so it is put back on every press and follows `held` alone.
  let group = $state<HTMLFieldSetElement | null>(null);
  function mark(): void {
    for (const input of group?.querySelectorAll<HTMLInputElement>('input[type="radio"]') ?? []) input.checked = input.value === held;
  }
  $effect(() => {
    void held;
    mark();
  });

  function choose(level: Level): void {
    mark();
    const steps = stepsFor(level);
    if (!steps) return;
    const where = account.name;
    const label = OPTIONS.find((o) => o.value === level)?.label ?? "";
    pick.mutate(steps, {
      onSuccess: (res) => {
        if (!res.asked) {
          toast.success(level === "none" ? "Access off" : label, level === "none"
            ? `${agentName} no longer reaches ${where}; open sessions end within the hour.`
            : `${agentName} keeps read access on ${where}; open sessions end within the hour.`);
        } else if (res.status && res.status !== "pending") {
          toast.success(label, `${agentName} holds it on ${where}.`);
        } else {
          toast.success("Request sent", `${label} on ${where} is waiting for review.`);
        }
      },
      onError: (err: unknown) => toast.error("Could not change access", errorMessage(err, "Try again.")),
    });
  }
  function withdraw(): void {
    const where = account.name;
    takeBack.mutate(waitingIds, {
      onSuccess: () => toast.success("Request taken back", `Nothing was granted on ${where}. Pick again to ask.`),
      onError: (err: unknown) => toast.error("Could not take the request back", errorMessage(err, "Try again.")),
    });
  }
</script>

{#if choice}
  <fieldset class="choice" bind:this={group}>
    <legend class="choice__title">Access</legend>
    <div class="choice__options">
      {#each OPTIONS as option (option.value)}
        {@const id = `${uid}-${option.value}`}
        {@const on = held === option.value}
        <label class="choice__option" class:choice__option--on={on} class:choice__option--locked={locked(option.value) && !on}>
          <input
            type="radio"
            name="{uid}-level"
            value={option.value}
            checked={on}
            disabled={locked(option.value)}
            aria-describedby={[about(option.value) ? `${id}-about` : "", waiting === option.value ? `${id}-waiting` : ""].filter(Boolean).join(" ") || undefined}
            onchange={() => choose(option.value)}
          />
          <span class="choice__text">
            <span class="choice__label">{option.label}</span>
            {#if about(option.value)}<span class="choice__about" id="{id}-about">{about(option.value)}</span>{/if}
          </span>
          {#if waiting === option.value}
            <span class="choice__waiting" id="{id}-waiting"><span class="choice__dot" aria-hidden="true"></span>Waiting for review</span>
          {/if}
        </label>
      {/each}
    </div>
    {#if busy}
      <p class="choice__line" role="status">Saving…</p>
    {:else if status}
      <p class="choice__line" role="status">
        {status}
        {#if waitingIds.length > 0}
          <button type="button" class="btn btn--quiet choice__back" disabled={frozen || busy} onclick={withdraw}>Take back</button>
        {/if}
      </p>
    {/if}
  </fieldset>
{/if}

<style>
  .choice { display: flex; min-width: 0; flex-direction: column; gap: var(--space-xs); margin: 0; padding: var(--space-sm) 0; border: 0; }
  .choice__title { padding: 0; color: var(--ink); font-size: 0.95rem; font-weight: 600; }
  .choice__options { display: flex; flex-direction: column; gap: var(--space-xs); margin-top: var(--space-xs); }
  .choice__option { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-sm); padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel); cursor: pointer; }
  .choice__option:hover { border-color: var(--ring); }
  .choice__option--on { border-color: var(--accent); background: var(--accent-soft); }
  .choice__option--locked { cursor: default; }
  .choice__option--locked:hover { border-color: var(--border); }
  .choice__option input { margin: 0.2rem 0 0; accent-color: var(--accent); }
  .choice__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .choice__label { color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .choice__about { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .choice__waiting { display: inline-flex; align-items: center; gap: 0.4rem; color: var(--ink); font-size: 0.8rem; font-weight: 600; white-space: nowrap; }
  .choice__dot { flex-shrink: 0; width: 0.5rem; height: 0.5rem; border-radius: 50%; background: var(--warn); }
  .choice__line { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-sm); margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.875rem; line-height: 1.45; }
  /* Quiet, and still in ink. */
  .choice__back { color: var(--ink); font-size: 0.8rem; text-decoration: underline; text-underline-offset: 0.2em; }

  @media (max-width: 48rem) {
    .choice__option { grid-template-columns: auto minmax(0, 1fr); }
    .choice__waiting { grid-column: 2; }
  }
</style>
