<script lang="ts">
  // What the room runs on, one row each, read from the org keys that turn
  // each part on, with the release each service says it runs (asked of the
  // service, so a row that is off or silent says "Not reported").
  // One thing here is set: the runtime every agent is built on (Change
  // runtime), which the room keeps from then on in place of its settings
  // file's. Two more actions, each behind a confirmation that says what it
  // does: reloading the org config, and moving every agent that follows the
  // room onto the room's runtime (an admin picks the moment, because each
  // agent restarts once). Changing the runtime moves no agent by itself.
  // (Repairs and sweeps are not buttons: the room does its own housekeeping
  // nightly, and a migration is done by hand, once.)
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import { errorMessage, versionOf } from "../../lib/api";
  import { toast } from "../../lib/toast.svelte";
  import {
    adminAddonsQuery,
    adminRuntimeQuery,
    reloadAdminOrgMutation,
    setRoomRuntimeMutation,
    updateEveryAgentRuntimeMutation,
  } from "../../lib/queries";

  const queryClient = useQueryClient();
  const addons = createQuery(() => (adminAddonsQuery()));
  const reload = createMutation(() => (reloadAdminOrgMutation(queryClient)));
  let confirming = $state(false);

  // The press answers at once and the agents land one after another, so the
  // page keeps reading until none is left behind (or the room says it is no
  // longer working through them and a quiet spell has passed).
  let landing = $state(false);
  const runtime = createQuery(() => ({ ...adminRuntimeQuery(), refetchInterval: landing ? 4_000 : false as const }));
  const moveAll = createMutation(() => (updateEveryAgentRuntimeMutation(queryClient)));
  let confirmingMove = $state(false);
  const behind = $derived(runtime.data?.behind ?? []);
  const held = $derived(runtime.data?.held ?? []);
  const busy = $derived(moveAll.isPending || landing || (runtime.data?.running ?? false));

  // An agent that could not be moved stays behind, so the reading also stops
  // when the count has not changed for two minutes, and says who is left.
  const QUIET_MS = 120_000;
  let lastCount = -1;
  let quietSince = 0;

  $effect(() => {
    void runtime.dataUpdatedAt;
    if (!landing || !runtime.data) {
      return;
    }
    if (behind.length === 0) {
      landing = false;
      toast.success("Every agent is on the room's runtime");
    } else if (behind.length !== lastCount) {
      lastCount = behind.length;
      quietSince = Date.now();
    } else if (Date.now() - quietSince > QUIET_MS) {
      landing = false;
      toast.error("Some agents did not move", `${names(behind)}. Press again to retry.`);
    }
  });

  function names(list: string[]): string {
    return list.join(", ");
  }

  // Change runtime: one field, the whole reference. Saved, the room keeps it.
  const setRuntime = createMutation(() => (setRoomRuntimeMutation(queryClient)));
  let changing = $state(false);
  let runtimeDraft = $state("");
  let runtimeError = $state<string | null>(null);
  function openChange(): void {
    if (!runtime.data) return;
    runtimeDraft = runtime.data.room_runtime_image;
    runtimeError = null;
    changing = true;
  }
  function saveRuntime(value: string | null): void {
    runtimeError = null;
    setRuntime.mutate(value, {
      onSuccess: (r) => {
        changing = false;
        const n = r.behind.length;
        toast.success(
          `The room's runtime is ${versionOf(r.room_runtime_image)}`,
          n === 0 ? "Every agent that follows the room is already on it." : `${n === 1 ? "1 agent is" : `${n} agents are`} behind it. Update every agent moves them.`,
        );
      },
      onError: (err: unknown) => (runtimeError = errorMessage(err, "The runtime could not be saved. Try again.")),
    });
  }
  function submitRuntime(event: SubmitEvent): void {
    event.preventDefault();
    saveRuntime(runtimeDraft.trim());
  }

  function handleMoveAll(): void {
    confirmingMove = false;
    moveAll.mutate(undefined, {
      onSuccess: (r) => {
        if (!r.started) {
          toast.success("Nothing to update", "Every agent that follows the room is already on its runtime.");
          return;
        }
        lastCount = -1;
        landing = true;
        toast.success(
          r.agents.length === 1 ? "Updating 1 agent" : `Updating ${r.agents.length} agents`,
          "They move one after another. Each restarts once.",
        );
      },
      onError: (err: unknown) => toast.error("Could not start the update", errorMessage(err, "Try again.")),
    });
  }

  const STATE: Record<string, { tone: "on" | "off" | "fail"; label: string }> = {
    on: { tone: "on", label: "On" },
    off: { tone: "off", label: "Off" },
    error: { tone: "fail", label: "Not answering" },
  };

  // A Detail line can carry an address longer than its column. It may wrap
  // before a dot or a colon inside a word and after a slash, so it breaks
  // between its parts and not in the middle of one. The text is unchanged.
  function pieces(detail: string): string[] {
    return detail.split(/(?<=\w)(?=[.:]\w)|(?<=\/)(?=\w)/);
  }

  function handleReload(): void {
    confirming = false;
    reload.mutate(undefined, {
      onSuccess: (r) => toast.success(r.wired ? "Org config reloaded" : "Org config not wired", r.wired ? r.note : r.detail),
      onError: (err: unknown) => toast.error("Could not reload", errorMessage(err, "Try again.")),
    });
  }
</script>

<section class="panel page" aria-labelledby="services-heading">
  <div class="page__toolbar">
    <div>
      <h2 id="services-heading" class="page__title">Services</h2>
      <p class="page__lead">What this room runs on. Each service is turned on in the org config.</p>
    </div>
    <div class="page__actions">
      <button type="button" class="btn" onclick={() => (confirming = true)} disabled={reload.isPending}>
        Reload org config
      </button>
    </div>
  </div>

  {#if addons.isPending}
    <p class="page__foot">Reading what the room runs on…</p>
  {:else if addons.isError}
    <p class="page__foot">Could not read the services just now.</p>
  {:else}
    <div class="table-card">
      <table class="panel__table">
        <thead>
          <tr><th>Service</th><th class="col-what">What it does</th><th>Status</th><th>Version</th><th class="col-detail">Detail</th></tr>
        </thead>
        <tbody>
          {#each addons.data ?? [] as a (a.id)}
            <tr>
              <td><span class="name">{a.name}</span></td>
              <td class="quiet">{a.summary}</td>
              <td>
                <span class="status status--{STATE[a.state]?.tone ?? "off"}" title={a.state}>
                  <span class="status__dot" aria-hidden="true"></span>{STATE[a.state]?.label ?? a.state}
                </span>
              </td>
              <td class="version">
                {#if a.version}<span class="version__value">{a.version}</span>{:else}<span class="quiet">Not reported</span>{/if}
              </td>
              <td class="quiet detail" class:fail={a.state === "error"}>{#each pieces(a.detail) as piece, i (i)}{#if i > 0}<wbr />{/if}{piece}{/each}{#if a.url}{" "}<a class="open" href={a.url} target="_blank" rel="noopener noreferrer">Open</a>{/if}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}

  <div class="runtime" role="group" aria-labelledby="agent-runtime-heading">
    <div class="runtime__text">
      <h3 id="agent-runtime-heading" class="panel__subheading">Agent runtime</h3>
      {#if runtime.isPending}
        <p class="page__foot">Reading which runtime each agent runs…</p>
      {:else if runtime.isError}
        <p class="page__foot">Could not read the agents' runtimes just now.</p>
      {:else}
        <p class="page__lead">
          {#if behind.length === 0}
            Every agent that follows the room runs its runtime, {versionOf(runtime.data.room_runtime_image)}.
          {:else if behind.length === 1}
            1 agent runs an older runtime than the room's, {versionOf(runtime.data.room_runtime_image)}: {names(behind)}.
          {:else}
            {behind.length} agents run an older runtime than the room's, {versionOf(runtime.data.room_runtime_image)}: {names(behind)}.
          {/if}
        </p>
        {#if held.length > 0}
          <p class="page__lead">
            {held.length === 1 ? "1 agent holds a runtime of its own and is left alone" : `${held.length} agents hold a runtime of their own and are left alone`}: {names(held)}.
          </p>
        {/if}
        {#if busy && behind.length > 0}
          <p class="page__foot" role="status">Updating, one agent after another…</p>
        {/if}
      {/if}
    </div>
    <div class="runtime__actions">
      <button type="button" class="btn" onclick={openChange} disabled={busy || !runtime.data}>Change runtime</button>
      <button
        type="button"
        class="btn"
        onclick={() => (confirmingMove = true)}
        disabled={busy || behind.length === 0}
      >
        Update every agent
      </button>
    </div>
  </div>
</section>

<Modal open={changing} title="Change the room's runtime" size="narrow" onclose={() => (changing = false)}>
  <form id="room-runtime-form" class="form" onsubmit={submitRuntime}>
    <label class="field">
      <span>Runtime image</span>
      <input class="field__input" type="text" bind:value={runtimeDraft} autocomplete="off" spellcheck="false" required />
    </label>
    <p class="page__lead">
      New agents are built on it at once. Agents you already have move when you press Update every agent.
    </p>
    {#if runtime.data?.kept && runtime.data.file_runtime_image}
      <p class="page__lead">
        The room keeps this runtime itself. Its settings file names {versionOf(runtime.data.file_runtime_image)}.
        <button type="button" class="btn btn--quiet runtime__file" disabled={setRuntime.isPending} onclick={() => saveRuntime(null)}>Use the settings file's</button>
      </p>
    {/if}
    {#if runtimeError}<p class="page__foot fail" role="alert">{runtimeError}</p>{/if}
  </form>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (changing = false)}>Cancel</button>
    <button type="submit" form="room-runtime-form" class="btn btn--primary" disabled={setRuntime.isPending}>
      {setRuntime.isPending ? "Saving…" : "Save"}
    </button>
  {/snippet}
</Modal>

<Modal
  open={confirmingMove}
  title="Update every agent to the room's runtime?"
  size="narrow"
  onclose={() => (confirmingMove = false)}
>
  <p class="page__lead">
    {behind.length === 1 ? "1 agent moves" : `${behind.length} agents move`} to the room's runtime, one after
    another: {names(behind)}. Each one restarts once and is away for a moment while it does.
  </p>
  <p class="page__lead">
    Memory in conversation comes on with the move where the runtime keeps it, unless it was turned off
    for that agent. Agents that hold a runtime of their own are left where they are.
  </p>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (confirmingMove = false)}>Cancel</button>
    <button type="button" class="btn btn--primary" onclick={handleMoveAll}>Update every agent</button>
  {/snippet}
</Modal>

<Modal open={confirming} title="Reload the org config?" size="narrow" onclose={() => (confirming = false)}>
  <p class="page__lead">
    The room re-reads org.yaml from its config repository now: models, groups and the people lists
    change without a restart. Nothing restarts and no agent is touched. Service addresses need a
    restart to change and are left as they are.
  </p>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (confirming = false)}>Cancel</button>
    <button type="button" class="btn btn--primary" onclick={handleReload}>Reload</button>
  {/snippet}
</Modal>

<style>
  .name { font-weight: 600; }
  .page__actions { display: flex; gap: var(--space-xs); }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  /* The release a service runs: one short word, never wrapped. */
  .version { white-space: nowrap; }
  .open { color: var(--ink); font-weight: 600; text-decoration: underline; text-underline-offset: 2px; white-space: nowrap; }
  /* The two sentence columns share what the short ones leave, by a set
     share, so a long address in Detail cannot squeeze What it does. The
     address wraps inside its cell instead. */
  .col-what { width: 31%; }
  .col-detail { width: 29%; }
  .detail { overflow-wrap: anywhere; }
  .version__value { color: var(--ink); font-family: var(--font-mono); font-size: 0.8rem; }
  .fail { color: var(--fail); }
  .runtime {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-md);
    margin-top: var(--space-lg);
  }
  .runtime__text { min-width: 0; }
  .runtime__actions { display: flex; flex: none; flex-wrap: wrap; gap: var(--space-xs); }
  .runtime__file { color: var(--ink); text-decoration: underline; text-underline-offset: 0.2em; }
  .runtime .page__lead { margin-bottom: var(--space-xs); }
</style>
