<script lang="ts">
  // One request for write access, as a reviewer reads and decides it. The
  // request is for one change and exactly what it is for; every word about
  // it comes from the permission service (`said`, `opens`, `does_not_open`,
  // `flags`, `term`) or from the person's assistant (`note`, why; and
  // `scope.widened_because`, why it is wide), and is drawn as plain text.
  //
  // Closed: the change with the agent and the connection, then who asked,
  // when, how long it was asked for and what is wider than suggested. A
  // change no described option covers is marked Custom change, from the
  // request's own `custom` (the permission service marks its row, and the
  // room adds the mark of the option it was asked through where an older
  // service does not), never from the text of a flag. So a request keeps
  // the mark once it is decided or taken back.
  // Open: what it opens (OpensList, every form the service sends), with one
  // line first when this room would open nothing or only part of it
  // (ReachLine), what it never does, why, and the decision. A
  // reviewer approves it as filed, or narrows it first: unticks values the
  // request named, names values for a dimension it left open, sets or
  // clears how long it lasts. Narrowing never adds to what was asked for;
  // the permission service refuses that, and its sentence is shown.
  import type { AccessNarrowing, AccessRequest } from "../../lib/api";
  import { when } from "../../lib/time";
  import OpensList from "../OpensList.svelte";
  import ReachLine from "../ReachLine.svelte";

  let {
    request: r,
    connection,
    busy = false,
    open = $bindable(false),
    onapprove,
    ondeny,
  }: {
    request: AccessRequest;
    /** The connection's name, as the Access tab calls it. */
    connection: string;
    busy?: boolean;
    open?: boolean;
    /** Approve, with what the reviewer changed (nothing: as filed). */
    onapprove: (narrowing: AccessNarrowing | undefined) => void;
    ondeny: () => void;
  } = $props();

  const uid = $props.id();
  const where = $derived(r.scope?.where ?? {});
  const named = $derived(Object.keys(where));
  /** What the change is narrowed by that the request did not name. */
  const left = $derived((r.dimensions ?? []).filter((d) => !named.includes(d.name)));
  const pending = $derived(r.status === "pending");

  // What the reviewer has changed and not sent. Values unticked, by
  // dimension; values typed for a dimension left open; the days as typed.
  let dropped = $state<Record<string, string[]>>({});
  let typed = $state<Record<string, string>>({});
  let daysText = $state<string | null>(null);

  const asked = $derived(r.days ?? null);
  const daysShown = $derived(daysText ?? (asked === null ? "" : String(asked)));
  const days = $derived(daysShown.trim() === "" ? null : Number(daysShown));
  const daysOk = $derived(days === null || (Number.isInteger(days) && days >= 1 && days <= 365));

  function kept(dimension: string): string[] {
    return (where[dimension] ?? []).filter((v) => !(dropped[dimension] ?? []).includes(v));
  }
  function toggle(dimension: string, value: string): void {
    const gone = dropped[dimension] ?? [];
    dropped = { ...dropped, [dimension]: gone.includes(value) ? gone.filter((v) => v !== value) : [...gone, value] };
  }
  function added(dimension: string): string[] {
    return (typed[dimension] ?? "").split(/[,\n]/).map((v) => v.trim()).filter(Boolean);
  }
  /** A dimension the request named keeps at least one of its values. */
  const emptied = $derived(named.find((d) => kept(d).length === 0) ?? null);
  const scopeChanged = $derived(named.some((d) => kept(d).length !== where[d].length) || left.some((d) => added(d.name).length > 0));
  const daysChanged = $derived(days !== asked);
  const changed = $derived(scopeChanged || daysChanged);

  function approve(): void {
    if (emptied || !daysOk) return;
    const narrowing: AccessNarrowing = {};
    if (scopeChanged) {
      const scope: Record<string, string[]> = {};
      for (const d of named) scope[d] = kept(d);
      for (const d of left) if (added(d.name).length > 0) scope[d.name] = added(d.name);
      narrowing.scope = scope;
    }
    if (daysChanged) narrowing.days = days;
    onapprove(changed ? narrowing : undefined);
  }

  /** A word or a dimension's name as a label: "Body key" for `body_key`. */
  function title(text: string): string {
    const words = text.replace(/_/g, " ");
    return words ? `${words.slice(0, 1).toUpperCase()}${words.slice(1)}` : words;
  }
  /** What a person calls a value, when the connection gave it a name. */
  function label(dimension: string, value: string): string {
    return r.scope?.labels?.[dimension]?.[value] ?? value;
  }
  /** A flag in a few words: what is in front of its sentence's colon. */
  const wide = $derived((r.flags ?? []).map((f) => f.sentence.split(":")[0].trim()).filter(Boolean));
  const termAsked = $derived(asked === null ? "No end date" : `${asked} day${asked === 1 ? "" : "s"}`);
  const tone = $derived(r.status === "pending" ? "warn" : r.status === "approved" ? "on" : r.status === "withdrawn" ? "off" : "fail");
</script>

<details class="change" bind:open>
  <summary class="change__summary">
    <span class="change__lines">
      <span class="change__head">
        <span class="change__said"><strong>{r.said || r.shape}</strong> for {r.agent} on {connection}</span>
        {#if r.custom}<span class="change__custom">Custom change</span>{/if}
      </span>
      <span class="change__meta">
        Asked by {r.requested_by}, {when(r.created_at)}. {termAsked}.{#if wide.length > 0}{" "}<span class="change__wide">Wider than suggested: {wide.join("; ")}.</span>{/if}
      </span>
    </span>
    <span class="status status--{tone}"><span class="status__dot" aria-hidden="true"></span>{r.status}</span>
  </summary>

  <div class="change__body">
    <section class="change__part" aria-labelledby="{uid}-opens">
      <h4 class="change__label" id="{uid}-opens">Opens</h4>
      {#if r.custom}
        <p class="change__note">Not one of the room's described changes. It opens exactly what is listed here.</p>
      {/if}
      <!-- Said before approving: what this room would open of it is less than what it names. -->
      <ReachLine reach={r.reach} review />
      <OpensList opens={r.opens ?? []} scope={r.scope} />
    </section>

    {#if (r.does_not_open ?? []).length > 0}
      <section class="change__part" aria-labelledby="{uid}-not">
        <h4 class="change__label" id="{uid}-not">Does not open</h4>
        <ul class="change__list">
          {#each r.does_not_open ?? [] as line (line)}<li>{line}</li>{/each}
        </ul>
      </section>
    {/if}

    <section class="change__part" aria-labelledby="{uid}-why">
      <h4 class="change__label" id="{uid}-why">Why, in the words of the requester's assistant</h4>
      <p class="change__words">{r.note ?? ""}</p>
      {#if r.scope?.widened_because}
        <h4 class="change__label" id="{uid}-wide">Why it is wider than suggested, in the assistant's words</h4>
        <p class="change__words">{r.scope.widened_because}</p>
      {/if}
    </section>

    {#if pending}
      <fieldset class="change__decide" disabled={busy}>
        <legend class="change__label">Approve for</legend>
        {#each named as d (d)}
          <div class="change__dim" role="group" aria-label={title(d)}>
            <span class="change__dim-name">{title(d)}</span>
            {#each where[d] as value (value)}
              <label class="change__value">
                <input type="checkbox" checked={kept(d).includes(value)} onchange={() => toggle(d, value)} />
                <span>{label(d, value)}</span>
              </label>
            {/each}
          </div>
        {/each}
        {#each left as d (d.name)}
          <label class="change__dim">
            <span class="change__dim-name">{title(d.name)}</span>
            <input
              class="field__input"
              type="text"
              placeholder={d.example ? `For example ${d.example}` : "Values, separated by commas"}
              value={typed[d.name] ?? ""}
              oninput={(e) => (typed = { ...typed, [d.name]: e.currentTarget.value })}
            />
            <span class="change__hint">Left open: {d.when_absent ?? "every value"}. Name values to hold it to them.</span>
          </label>
        {/each}
        <label class="change__dim">
          <span class="change__dim-name">Ends after</span>
          <span class="change__days">
            <input class="field__input" type="number" min="1" max="365" inputmode="numeric" aria-label="Days until it ends" value={daysShown} oninput={(e) => (daysText = e.currentTarget.value)} />
            <span>days</span>
          </span>
          <span class="change__hint">Empty for no end date.</span>
        </label>
        {#if emptied}
          <p class="change__problem" role="alert">Keep at least one {emptied}, or deny the request.</p>
        {:else if !daysOk}
          <p class="change__problem" role="alert">Days is a whole number from 1 to 365.</p>
        {/if}
        <div class="change__actions">
          <button type="button" class="btn btn--danger" onclick={ondeny}>Deny</button>
          <button type="button" class="btn btn--primary" disabled={Boolean(emptied) || !daysOk} onclick={approve}>
            {changed ? "Approve with these changes" : "Approve as filed"}
          </button>
        </div>
      </fieldset>
    {:else}
      <p class="change__decided">
        <!-- Withdrawn is the requester's own end for a request, never a reviewer's denial. -->
        {title(r.status)} by {r.decided_by ?? (r.status === "withdrawn" ? "the requester" : "a reviewer")}{#if r.decided_at}, {when(r.decided_at)}{/if}.
        {#if r.outcome?.narrowed_from}Narrowed at review.{/if}
        {#if r.term && r.status === "approved"}{title(r.term)}.{/if}
        {#if r.reason}Reason: {r.reason}{/if}
      </p>
    {/if}
  </div>
</details>

<style>
  .change { border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel); }
  .change + :global(.change) { margin-top: var(--space-xs); }
  .change__summary { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-md); padding: var(--space-sm) var(--space-md); cursor: pointer; list-style-position: outside; }
  .change__lines { display: flex; min-width: 0; flex-direction: column; gap: 0.2rem; }
  .change__said { color: var(--ink); font-size: 0.95rem; line-height: 1.4; overflow-wrap: anywhere; }
  .change__meta { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .change__wide { font-weight: 600; }
  .change__body { display: flex; flex-direction: column; gap: var(--space-md); padding: var(--space-sm) var(--space-md) var(--space-md); border-top: 1px solid var(--border); }
  .change__part { display: flex; min-width: 0; flex-direction: column; gap: var(--space-2xs); }
  .change__label { margin: 0; padding: 0; color: var(--ink); font-size: 0.85rem; font-weight: 600; }
  .change__list { display: flex; flex-direction: column; gap: 0.3rem; margin: 0; padding-left: 1.1rem; color: var(--ink); font-size: 0.9rem; line-height: 1.45; }
  .change__head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.2rem var(--space-sm); }
  .change__custom { padding: 0.05rem 0.5rem; border: 1px solid var(--warn); border-radius: var(--radius-pill); color: var(--ink); font-size: 0.75rem; font-weight: 600; white-space: nowrap; }
  .change__note { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.45; }
  /* A person's assistant wrote this: plain text, line breaks kept, nothing drawn from it. */
  .change__words { margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.9rem; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
  .change__decide { display: flex; min-width: 0; flex-direction: column; gap: var(--space-sm); margin: 0; padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); }
  .change__decide > legend { padding: 0 var(--space-2xs); }
  .change__dim { display: grid; grid-template-columns: 8rem minmax(0, 28rem); align-items: center; gap: 0.3rem var(--space-sm); color: var(--ink); font-size: 0.9rem; }
  .change__dim-name { font-weight: 600; }
  .change__value { display: flex; grid-column: 2; align-items: baseline; gap: var(--space-xs); overflow-wrap: anywhere; }
  .change__hint { grid-column: 2; color: var(--ink); font-size: 0.8rem; }
  .change__days { display: flex; align-items: center; gap: var(--space-xs); }
  .change__days .field__input { width: 6rem; }
  .change__problem { margin: 0; color: var(--fail); font-size: 0.85rem; }
  .change__actions { display: flex; justify-content: flex-end; gap: var(--space-xs); }
  .change__decided { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .btn--danger { color: var(--danger, inherit); }

  @media (max-width: 48rem) {
    .change__summary { grid-template-columns: minmax(0, 1fr); row-gap: var(--space-2xs); }
    .change__dim { grid-template-columns: minmax(0, 1fr); }
    .change__value, .change__hint { grid-column: 1; }
  }
</style>
