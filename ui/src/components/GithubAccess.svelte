<script lang="ts">
  // GitHub's read-only access, as one choice of three with one button: Off,
  // Selected repositories, or Every repository. An agent reaches GitHub
  // through its own repository set (one set per agent), so what it can read
  // and where are one question, asked once: pick an option, tick the
  // repositories where that is the option, press the button.
  //
  // The button does what the pick needs, and its words say which. With read
  // off it saves the set (where it changed) and then asks for read access on
  // it: "Request read-only access". With read on or waiting it saves the
  // set: "Save repositories"; what was removed is gone at once and what
  // widens the set waits for a reviewer, as the room says in its answer. On
  // Off it takes the read access back, or the request that still waits.
  // These are the same calls the repository picker and the read choice made
  // as two steps (`PUT .../github/repositories`, then `PUT .../access/read`
  // on the agent's own set, whose id the room gives once the set is saved).
  //
  // The options show the pick being made. Where things stand in the room is
  // said in words under them: what waits for a reviewer, who asked, and
  // Take back. The list never draws every repository the room can see: the
  // ones already picked come first, then the best matches for what was
  // typed.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { errorMessage, type AccessAccount, type GithubRepository } from "../lib/api";
  import { agentAccessQuery, githubRepositoriesQuery, putGithubRepositoriesMutation, setReadAccessMutation, withdrawAccessRequestMutation } from "../lib/queries";
  import { whenDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";

  type Mode = "off" | "picked" | "every";

  let {
    agentName,
    account,
    canRevoke,
    beyondRead,
    frozen = false,
  }: {
    agentName: string;
    /** The agent's GitHub account: its own set once one is saved, else the room's connection. */
    account: AccessAccount;
    canRevoke: boolean;
    /** The agent holds or has asked for more than Read on GitHub: every repository is then closed. */
    beyondRead: boolean;
    frozen?: boolean;
  } = $props();

  const GITHUB = "github";
  /** How many repository matches the picker draws at once. */
  const REPO_SHOWN = 40;

  const uid = $props.id();
  const queryClient = useQueryClient();
  const repos = createQuery(() => githubRepositoriesQuery(agentName));
  const saveRepos = createMutation(() => putGithubRepositoriesMutation(queryClient, agentName));
  const press = createMutation(() => setReadAccessMutation(queryClient, agentName));
  const takeBack = createMutation(() => withdrawAccessRequestMutation(queryClient, agentName));
  const busy = $derived(saveRepos.isPending || press.isPending || takeBack.isPending);

  // --- Where things stand in the room ----------------------------------------
  const read = $derived(account.read_access ?? null);
  const stands = $derived(read?.state ?? "off");
  const held = $derived(stands === "on" || stands === "part");
  /** The read requests that wait, when this person may take them back. */
  const waitingIds = $derived(read?.can_take_back ? (read.requests ?? []).map((r) => r.id) : []);
  /** A pick on a set the agent already holds something on, waiting for a reviewer. */
  const repoWaiting = $derived(repos.data?.waiting ?? null);
  /** The set is every repository, or a reviewer is asked for that. */
  const everyAsked = $derived(repos.data ? Boolean(repos.data.all || repoWaiting?.all) : Boolean(account.all_repositories));
  const roomMode = $derived<Mode>(stands === "off" ? "off" : everyAsked ? "every" : "picked");
  /** The set in force with a waiting pick applied: what was asked for. */
  const repoSelected = $derived.by(() => {
    const now = repos.data?.selected ?? [];
    if (!repoWaiting) return now;
    return [...now.filter((r) => !repoWaiting.removed.includes(r)), ...repoWaiting.added.filter((r) => !now.includes(r))];
  });
  const repoTotal = $derived(repos.data?.total ?? repos.data?.repositories.length ?? 0);
  const listable = $derived(Boolean(repos.data?.available));

  // --- The pick being made ----------------------------------------------------
  // Null follows the room, so a refetch after the button shows what landed.
  let modeDraft = $state<Mode | null>(null);
  let repoDraft = $state<string[] | null>(null);
  let repoQuery = $state("");
  let failed = $state<string | null>(null);
  const mode = $derived(modeDraft ?? roomMode);
  const repoChecked = $derived(repoDraft ?? repoSelected);
  const setChanged = $derived(
    mode === "every"
      ? !everyAsked
      : mode === "picked" && (everyAsked || repoChecked.length !== repoSelected.length || repoChecked.some((r) => !repoSelected.includes(r))),
  );
  const needsPick = $derived(mode === "picked" && repoChecked.length === 0);
  /** Read is off in the room and the pick is not Off: the button asks for it. */
  const asksRead = $derived(mode !== "off" && stands === "off");
  const canAskRead = $derived((read?.asks.length ?? 0) > 0);

  type Plan = { label: string; run: () => void; can: boolean };
  /** What the button does for the pick as it stands. `can` false: nothing to do, or not this person's. */
  const plan = $derived.by<Plan>(() => {
    if (mode === "off") {
      if (held) return { label: "Turn read-only access off", run: turnOff, can: canRevoke };
      if (stands === "waiting") return { label: "Take the request back", run: withdraw, can: waitingIds.length > 0 };
      // Off in the room and Off picked: nothing to do, and the button says what a pick would.
      return { label: "Request read-only access", run: save, can: false };
    }
    if (asksRead) {
      // A saved set and nothing changed: the room must have something to ask for.
      return { label: "Request read-only access", run: save, can: !needsPick && listable && (setChanged || canAskRead) };
    }
    return { label: "Save repositories", run: save, can: !needsPick && listable && setChanged };
  });
  const changed = $derived(mode !== roomMode || setChanged);
  /** The pick widens a set the agent already holds something on, or has asked for: that part waits for a reviewer. */
  const widens = $derived(
    stands !== "off" && setChanged && (mode === "every" || repoChecked.some((r) => !repoSelected.includes(r))),
  );

  /** The rows the picker draws: what is picked first (every one of them, so
   * each can be unticked), then the best matches for the typed query, capped.
   * A name that starts with the query ranks above one that merely contains it. */
  const repoRows = $derived.by(() => {
    const all = repos.data?.repositories ?? [];
    const byName = new Map(all.map((r) => [r.full_name, r]));
    const q = repoQuery.trim().toLowerCase();
    const pickedRows: GithubRepository[] = repoChecked.map(
      (name) => byName.get(name) ?? { full_name: name, private: true, default_branch: null },
    );
    const rest = all.filter((r) => !repoChecked.includes(r.full_name) && (!q || r.full_name.toLowerCase().includes(q)));
    if (q) {
      rest.sort((a, b) => {
        const ai = a.full_name.toLowerCase().indexOf(q);
        const bi = b.full_name.toLowerCase().indexOf(q);
        return ai - bi || a.full_name.localeCompare(b.full_name);
      });
    }
    return { picked: pickedRows, matches: rest.slice(0, REPO_SHOWN), more: Math.max(0, rest.length - REPO_SHOWN) };
  });

  function pick(next: Mode): void {
    failed = null;
    modeDraft = next;
  }
  function toggleRepo(fullName: string): void {
    failed = null;
    repoDraft = repoChecked.includes(fullName) ? repoChecked.filter((r) => r !== fullName) : [...repoChecked, fullName];
  }
  function count(n: number, one: string, many: string): string {
    return `${n} ${n === 1 ? one : many}`;
  }
  /** The set a toast names. */
  function setWords(every: boolean, n: number): string {
    return every ? "every repository" : count(n, "repository", "repositories");
  }

  /** Ask for read access on the agent's own set. The set's id is the room's
   * to give, and it is new when the set was saved a moment ago, so the
   * agent's access is read again first. Returns how the request stands, or
   * null when the room had nothing to ask for. */
  async function askRead(): Promise<string | null> {
    const fresh = await queryClient.fetchQuery({ ...agentAccessQuery(agentName), staleTime: 0 });
    const own = fresh.vendors.find((v) => v.id === GITHUB)?.accounts.find((a) => a.connected && a.has_repo_set);
    if (!own || (own.read_access?.asks.length ?? 0) === 0) return null;
    const res = await press.mutateAsync({ connection: own.id, on: true });
    return "status" in res ? (res.status ?? "pending") : "pending";
  }

  async function save(): Promise<void> {
    if (!plan.can || busy) return;
    failed = null;
    const every = mode === "every";
    const wantsRead = asksRead;
    let saved: Awaited<ReturnType<typeof saveRepos.mutateAsync>> | null = null;
    try {
      if (setChanged) {
        saved = await saveRepos.mutateAsync(every ? "every" : [...repoChecked]);
        repoDraft = null;
      }
    } catch (err: unknown) {
      failed = errorMessage(err, "The repositories could not be saved. Try again.");
      return;
    }
    if (wantsRead) {
      let status: string | null;
      try {
        status = await askRead();
      } catch (err: unknown) {
        // The set is saved and the pick stays, so the button asks again.
        failed = `${saved ? "The repositories are saved. " : ""}Read-only access could not be requested: ${errorMessage(err, "try again.")}`;
        return;
      }
      modeDraft = null;
      const what = setWords(every, repoChecked.length);
      if (status === null) toast.success("Repositories saved", `${agentName}: ${what}.`);
      else if (status !== "pending") toast.success("Read-only access on", `${agentName} can read ${what}.`);
      else toast.success("Request sent", `Read-only access on ${what} is waiting for review.`);
      return;
    }
    modeDraft = null;
    if (!saved) return;
    if (saved.waiting?.all) {
      toast.success("Sent for review", `Every repository waits for a reviewer. ${agentName} keeps its selected repositories until then.`);
    } else if (saved.waiting) {
      const n = saved.waiting.added.length;
      toast.success(
        "Sent for review",
        `${count(n, "repository waits", "repositories wait")} for a reviewer.${saved.changed ? " What you removed is gone now." : ""} ${agentName} keeps the rest until then.`,
      );
    } else {
      toast.success("Repositories saved", `${agentName}: ${setWords(Boolean(saved.all), saved.repositories.length)}.`);
    }
  }

  function turnOff(): void {
    if (!plan.can || busy) return;
    failed = null;
    press.mutate(
      { connection: account.id, on: false },
      {
        onSuccess: () => {
          modeDraft = null;
          toast.success("Read access off", `${agentName} no longer reads GitHub; open sessions end within the hour.`);
        },
        onError: (err: unknown) => (failed = errorMessage(err, "Read-only access could not be turned off. Try again.")),
      },
    );
  }

  function withdraw(): void {
    if (waitingIds.length === 0 || busy) return;
    failed = null;
    takeBack.mutate(waitingIds, {
      onSuccess: () => {
        modeDraft = null;
        toast.success("Request taken back", "Read-only access on GitHub was not granted.");
      },
      onError: (err: unknown) => (failed = errorMessage(err, "The request could not be taken back. Try again.")),
    });
  }

  /** Where read access stands in the room, in one line, when there is something to say. */
  const status = $derived.by(() => {
    if (!read) return "";
    if (stands === "waiting") {
      return `Waiting for review${read.requested_by ? `. Asked by ${read.requested_by}${read.requested_at ? `, ${whenDate(read.requested_at)}` : ""}` : ""}.`;
    }
    if (stands === "part") return `Read only for part${read.part.length ? `: ${read.part.join(", ")}` : ""}.`;
    if (stands === "on") return read.expires_at ? `Ends ${whenDate(read.expires_at)}.` : "";
    return account.has_repo_set ? (read.why_not ?? "") : "";
  });

  const OPTIONS: { value: Mode; label: string }[] = [
    { value: "off", label: "Off" },
    { value: "picked", label: "Selected repositories" },
    { value: "every", label: "Every repository" },
  ];
  /** Every repository is for Read alone: closed while the agent holds or has asked for more. */
  const everyClosed = $derived(beyondRead && roomMode !== "every");
  function about(value: Mode): string {
    if (value === "off") return "The agent reads nothing on GitHub.";
    if (value === "picked") return "Only the repositories ticked below.";
    if (everyClosed) return "Not while the agent holds or has asked for a pull request permission: those need selected repositories.";
    return `${repoTotal ? `All ${repoTotal}` : "All"} the room's GitHub app can see, and any added later. Pull request permissions need selected repositories.`;
  }
  /** The option a reviewer is asked for, which reads In review. */
  const inReview = $derived<Mode | null>(stands === "waiting" ? roomMode : repoWaiting?.all ? "every" : null);
</script>

<fieldset class="gh" disabled={frozen}>
  <legend class="panel__sr">Read-only access on GitHub</legend>
  <div class="gh__options">
    {#each OPTIONS as option (option.value)}
      {@const id = `${uid}-${option.value}`}
      {@const on = mode === option.value}
      {@const closed = busy || (option.value === "every" && everyClosed)}
      <label class="gh__option" class:gh__option--on={on} class:gh__option--locked={closed && !on}>
        <input type="radio" name="{uid}-mode" value={option.value} checked={on} disabled={closed} aria-describedby="{id}-about" onchange={() => pick(option.value)} />
        <span class="gh__text">
          <span class="gh__label">{option.label}</span>
          <span class="gh__about" id="{id}-about">{about(option.value)}</span>
        </span>
        {#if inReview === option.value}
          <span class="gh__tag"><span class="gh__dot" aria-hidden="true"></span>In review</span>
        {:else if option.value === "picked" && !everyAsked && repoSelected.length > 0}
          <span class="gh__tag">{count(repoSelected.length, "repository", "repositories")}</span>
        {/if}
      </label>
    {/each}
  </div>

  {#if status || repoWaiting}
    <div class="gh__status" role="status">
      {#if status}
        <p class="gh__line">
          {status}
          {#if waitingIds.length > 0}
            <button type="button" class="btn btn--quiet gh__back" disabled={frozen || busy} onclick={withdraw}>Take back</button>
          {/if}
        </p>
      {/if}
      {#if repoWaiting}
        <p class="gh__line">
          Waiting for review: {repoWaiting.all ? "every repository" : repoWaiting.added.join(", ")}. The agent keeps its
          current repositories until a reviewer allows the change.
        </p>
      {/if}
    </div>
  {/if}

  {#if mode === "picked"}
    {#if repos.isPending}
      <p class="panel__note">Reading the repositories…</p>
    {:else if repos.isError}
      <p class="panel__note panel__note--fail">{errorMessage(repos.error, "The repositories could not be read.")}</p>
    {:else if repos.data && !repos.data.available}
      <p class="panel__note">{repos.data.note ?? "The room cannot list repositories right now."}</p>
    {:else if repos.data}
      <div class="search">
        <input class="field__input" type="search" placeholder={`Find a repository (${repoTotal} the room can see)`} bind:value={repoQuery} aria-label="Find a repository" />
      </div>
      {#if repoRows.picked.length === 0 && repoRows.matches.length === 0}
        <p class="panel__empty">{repoQuery.trim() ? `Nothing matches “${repoQuery}”.` : "Type part of a repository's name to find it."}</p>
      {:else}
        <div class="services">
          {#if repoRows.picked.length > 0}
            <p class="group">Selected</p>
            {#each repoRows.picked as r (r.full_name)}
              <label class="svc">
                <input type="checkbox" checked={true} disabled={busy} onchange={() => toggleRepo(r.full_name)} />
                <span class="svc__name">{r.full_name}</span>
                <span class="svc__desc">{r.private ? "private" : "public"}{#if r.default_branch} · {r.default_branch}{/if}{#if repoWaiting?.added.includes(r.full_name)} · waiting for review{/if}</span>
              </label>
            {/each}
          {/if}
          {#if repoRows.matches.length > 0}
            {#if repoRows.picked.length > 0}<p class="group">{repoQuery.trim() ? "Matches" : "More"}</p>{/if}
            {#each repoRows.matches as r (r.full_name)}
              <label class="svc">
                <input type="checkbox" checked={false} disabled={busy} onchange={() => toggleRepo(r.full_name)} />
                <span class="svc__name">{r.full_name}</span>
                <span class="svc__desc">{r.private ? "private" : "public"}{#if r.default_branch} · {r.default_branch}{/if}</span>
              </label>
            {/each}
          {/if}
          {#if repoRows.more > 0}
            <p class="panel__note services__more">{repoRows.more} more match{repoRows.more === 1 ? "es" : ""}. Keep typing to narrow the list.</p>
          {/if}
        </div>
      {/if}
    {/if}
  {/if}

  <div class="confirm" class:confirm--live={changed}>
    <span class="confirm__count">
      {mode === "off" ? "Off" : mode === "every" ? "Every repository" : `${repoChecked.length} selected`}
    </span>
    {#if failed}
      <span class="panel__note panel__note--fail confirm__note" role="alert">{failed}</span>
    {:else if busy}
      <span class="panel__note confirm__note" role="status">Saving…</span>
    {:else if needsPick && listable}
      <span class="panel__note confirm__note">Select at least one repository.</span>
    {:else if changed && plan.label === "Request read-only access"}
      <span class="panel__note confirm__note">A reviewer approves it.</span>
    {:else if widens}
      <span class="panel__note confirm__note">What you add waits for a reviewer.</span>
    {:else}
      <span class="confirm__note"></span>
    {/if}
    <button type="button" class="btn btn--primary" disabled={frozen || busy || !plan.can} onclick={plan.run}>
      {busy ? "Saving…" : plan.label}
    </button>
  </div>
</fieldset>

<style>
  .gh { display: flex; min-width: 0; flex-direction: column; gap: var(--space-sm); margin: 0; padding: var(--space-xs) 0 0; border: 0; }
  .gh__options { display: flex; flex-direction: column; gap: var(--space-xs); }
  .gh__option { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-sm); padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel); cursor: pointer; }
  .gh__option:hover { border-color: var(--ring); }
  .gh__option--on { border-color: var(--accent); background: var(--accent-soft); }
  .gh__option--locked { cursor: default; }
  .gh__option--locked:hover { border-color: var(--border); }
  .gh__option input { margin: 0.2rem 0 0; accent-color: var(--accent); }
  .gh__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .gh__label { color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .gh__about { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .gh__tag { display: inline-flex; align-items: center; gap: 0.4rem; color: var(--ink); font-size: 0.8rem; font-weight: 600; white-space: nowrap; }
  .gh__dot { flex-shrink: 0; width: 0.5rem; height: 0.5rem; border-radius: 50%; background: var(--warn); }
  .gh__status { display: flex; flex-direction: column; gap: var(--space-2xs); }
  .gh__line { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-sm); margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.875rem; line-height: 1.45; }
  /* Quiet, and still in ink. */
  .gh__back { color: var(--ink); font-size: 0.8rem; text-decoration: underline; text-underline-offset: 0.2em; }
  .search { margin: 0; }
  .search .field__input { width: 100%; }
  .services { max-height: 22rem; overflow: auto; padding: 0 var(--space-sm); border: 1px solid var(--border); border-radius: var(--radius-sm); }
  .services__more { padding: var(--space-xs) 0; }
  .group { margin: var(--space-sm) 0 var(--space-2xs); color: var(--ink); font-size: 0.72rem; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; }
  .svc { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: var(--space-sm); align-items: baseline; padding: var(--space-2xs) 0; cursor: pointer; }
  .svc__name { font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600; }
  .svc__desc { overflow: hidden; color: var(--ink); font-size: 0.85rem; text-overflow: ellipsis; white-space: nowrap; }
  .confirm { position: sticky; bottom: 0; display: flex; align-items: center; gap: var(--space-sm); margin: 0; padding: var(--space-sm); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel, var(--bg)); }
  .confirm--live { border-color: var(--accent, var(--border)); }
  .confirm__count { min-width: 6rem; color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .confirm__note { flex: 1; font-size: 0.85rem; }

  @media (max-width: 48rem) {
    .gh__option { grid-template-columns: auto minmax(0, 1fr); }
    .gh__tag { grid-column: 2; }
    .svc { grid-template-columns: auto minmax(0, 1fr); }
    .svc__desc { grid-column: 2; }
  }
</style>
