<script lang="ts">
  // Which vendors' skills this room offers to its agents. One row per
  // publisher, one switch each: on, the owner of any agent finds that
  // publisher's skills under Vendor skills in the agent's Skills section and
  // adds the ones they want; off, they are not listed there. Offering copies
  // nothing. A skill reaches an agent only when its owner adds it, from the
  // publisher's own public repository at the version the room read.
  //
  // The rows are the publishers whose own repositories the room reads, for
  // the vendors a room can connect to. Those wear Verified, and nothing else
  // earns that. The vendors this room is connected to are listed first and
  // marked Connected, and one button offers them all. A set its publisher's
  // row keeps apart (one skill for each of a vendor's products) is a row of
  // its own and is turned on by its own switch only. A repository an admin
  // added is a row too, marked Not verified.
  //
  // The page shows one count, every skill the rows hold, and nothing a
  // person ticks or types changes it. A box above the table finds a
  // publisher by name and Connected only keeps to the vendors the room is
  // connected to; both narrow the rows shown and nothing else. Opening a row
  // lists that publisher's skills, with a search and Preview, which shows the
  // instructions an agent would read. Nothing is added from here.
  //
  // The page opens from the room's own copy of its sources and never waits
  // on one. It reads the rows and where each stands (small, from the room's
  // database), then, for the row that is open, its sources' skills by
  // revision, which the browser keeps for good because a revision never
  // changes. The room reads its sources in the background every six hours;
  // the button at the foot starts that read now and answers at once, and the
  // page watches until each source says its read has ended.
  import { createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { onDestroy } from "svelte";
  import Modal from "../Modal.svelte";
  import {
    errorMessage,
    fetchCommunitySkillPreview,
    offerConnectedSkills,
    refreshSkillSources,
    saveSkillSources,
    setSkillsOffered,
    type CommunitySkill,
    type CommunitySkillPreview,
    type SkillOffer,
    type SkillSource,
  } from "../../lib/api";
  import {
    SKILL_SOURCES_WATCH_FOR_MS,
    skillSourceEntriesQuery,
    skillSourcesQuery,
    skillSourcesSettling,
  } from "../../lib/queries";
  import { relativeTime } from "../../lib/time";
  import { toast } from "../../lib/toast.svelte";

  const queryClient = useQueryClient();

  // Watching: asking the sources answer again every two seconds. On while a
  // read is under way (or one is owed: a source the room has never read),
  // for a few minutes at most after the page opens or a read is asked for.
  let watchOpen = $state(true);
  let watching = $state(false);
  // The room's clock when a read was last asked for, and whether that read
  // is still being waited for.
  let askedAt = $state<string | null>(null);
  let refreshing = $state(false);
  let watchTimer: ReturnType<typeof setTimeout> | undefined;

  function watchForAWhile(): void {
    watchOpen = true;
    clearTimeout(watchTimer);
    watchTimer = setTimeout(() => (watchOpen = false), SKILL_SOURCES_WATCH_FOR_MS);
  }
  watchForAWhile();
  onDestroy(() => clearTimeout(watchTimer));

  const page = createQuery(() => skillSourcesQuery(watching));

  $effect(() => {
    const settling = skillSourcesSettling(page.data, askedAt);
    watching = watchOpen && settling;
    if (refreshing && page.data !== undefined && (!settling || !watchOpen)) {
      refreshing = false;
      if (page.data.sources.some((s) => s.error)) {
        toast.error("A repository could not be read", "The page shows the copy the room has of it.");
      } else {
        toast.success("Repositories read again", "The page shows what each holds now.");
      }
    }
  });

  const MOST = 30;
  // The row that is open, by id; one at a time.
  let open = $state<string | null>(null);
  let search = $state("");
  let showAll = $state(false);
  // Which rows the table shows: the publishers whose name has every word
  // typed, and only the connected ones when that is pressed. The count at
  // the top is of every row and does not follow these.
  let find = $state("");
  let connectedOnly = $state(false);
  let busy = $state("");
  let newSource = $state("");
  let sourceError = $state("");
  let sourcesOpen = $state(false);
  let sourcesShown = $state(false);

  /** One skill of the open row, with the source and commit the room read it at. */
  type Row = { source: SkillSource; skill: CommunitySkill; commit: string };
  let preview = $state<{ row: Row; body: CommunitySkillPreview | null; error: string } | null>(null);

  const sources = $derived(page.data?.sources ?? []);
  const offers = $derived(page.data?.offers ?? []);
  const connected = $derived(page.data?.connected ?? []);
  const vendorName = (id: string): string => page.data?.publishers[id] ?? id;
  const shownOffers = $derived.by(() => {
    const words = find.toLowerCase().split(/\s+/).filter(Boolean);
    return offers.filter((o) => (!connectedOnly || o.connected) && words.every((w) => o.name.toLowerCase().includes(w)));
  });
  const openOffer = $derived(offers.find((o) => o.id === open) ?? null);
  const openSources = $derived(openOffer === null ? [] : sources.filter((s) => openOffer.sources.includes(s.id)));
  const lists = createQuery(() => skillSourceEntriesQuery(openSources));

  // What the one button would turn on: the connected vendors' own rows that are off.
  const toOffer = $derived(offers.filter((o) => o.connected && o.verified && !o.apart && !o.offered));
  const connectedRows = $derived(offers.filter((o) => o.connected && o.verified && !o.apart));

  /** The open row's skills, each once: a skill its publisher ships in two
   * repositories is the one that can be copied, then the one whose source
   * comes first. The room counts the row the same way. */
  const rows = $derived.by((): Row[] => {
    const held = new Map((lists.data ?? []).map((l) => [l.id, l]));
    const all = openSources.flatMap((source, at) => {
      const list = held.get(source.id);
      return (list?.skills ?? []).map((skill) => ({ at, row: { source, skill, commit: list?.commit ?? source.commit } }));
    });
    all.sort((a, b) => Number(a.row.skill.terms === "link") - Number(b.row.skill.terms === "link") || a.at - b.at);
    const seen = new Set<string>();
    const out: Row[] = [];
    for (const { row } of all) {
      if (seen.has(row.skill.id)) continue;
      seen.add(row.skill.id);
      out.push(row);
    }
    return out.sort((a, b) => a.skill.name.localeCompare(b.skill.name, undefined, { sensitivity: "base" }));
  });
  const matches = $derived(rows.filter(({ skill }) => {
    // Every word typed has to be somewhere in the skill's name, group or description.
    const words = search.toLowerCase().split(/\s+/).filter(Boolean);
    const text = `${skill.name} ${skill.id} ${skill.group} ${skill.description}`.toLowerCase();
    return words.every((w) => text.includes(w));
  }));
  const shown = $derived(showAll ? matches : matches.slice(0, MOST));
  // No source has been read yet and none has failed: a room in its first minute.
  const firstRead = $derived(sources.length > 0 && sources.every((s) => s.read_at === null && s.error === null));
  const failed = $derived(sources.filter((s) => s.error));
  const copiedEarlier = $derived(Object.keys(page.data?.added ?? {}).length);
  /** The verified sources this room does not read, for a room that keeps its own list. */
  const notRead = $derived.by(() => {
    const have = new Set(sources.map((s) => s.spec.toLowerCase()));
    return (page.data?.verified ?? []).filter((spec) => !have.has(spec.toLowerCase()));
  });

  /** Where a person reads one skill at its publisher, at the version the room listed. */
  function publisherPage(row: Row): string {
    const tree = row.source.page.startsWith("https://github.com/") ? "tree" : "-/tree";
    return `${row.source.page}/${tree}/${row.commit}/${row.skill.path}`;
  }

  const short = (commit: string): string => commit.slice(0, 7);
  const key = (row: Row): string => row.source.id + row.skill.path;
  const plural = (n: number, one: string): string => (n === 1 ? `1 ${one}` : `${n} ${one}s`);

  /** A row's licence in a word, and how many of its skills are listed with
   * a link only when some but not all are. */
  function licence(o: SkillOffer): { word: string; links: string } {
    if (o.count === 0) return { word: "", links: "" };
    if (o.link_only === o.count) return { word: "Link only", links: "" };
    return { word: o.licence || "Stated per skill", links: o.link_only > 0 ? `${o.link_only} link only` : "" };
  }

  /** When the room last read a row. */
  function readAt(o: SkillOffer): string {
    if (o.read_at !== null) return o.reading ? "Reading now" : `Read ${relativeTime(o.read_at)}`;
    if (o.error) return "Could not be read";
    return o.reading || firstRead ? "Reading for the first time" : "Not read yet";
  }

  /** Where the room's copy of a source stands, in a few words. */
  function standing(s: SkillSource): string {
    if (s.read_at === null) {
      if (s.error) return "could not be read";
      return s.reading || firstRead ? "reading for the first time" : "not read yet";
    }
    const held = `${plural(s.count, "skill")}, at ${short(s.commit)}`;
    if (s.error) return `${held}, read ${relativeTime(s.read_at)}; the last read failed`;
    return s.reading ? `${held}; reading now` : `${held}, read ${relativeTime(s.read_at)}`;
  }

  async function reload(): Promise<void> {
    await queryClient.invalidateQueries({ queryKey: ["admin", "skills", "sources"] });
  }

  /** What is offered changed: an agent's Skills section lists it. */
  function offeredChanged(): void {
    void queryClient.invalidateQueries({ queryKey: ["catalog", "skills", "vendor"] });
  }

  function toggleOpen(o: SkillOffer): void {
    open = open === o.id ? null : o.id;
    search = "";
    showAll = false;
  }

  async function setOffered(o: SkillOffer, on: boolean): Promise<void> {
    busy = o.id;
    try {
      await setSkillsOffered(o.id, on);
      offeredChanged();
      await reload();
      if (on) {
        toast.success(`${o.name} skills are offered`, "The owner of any agent can add them under Vendor skills.");
      } else {
        toast.success(`${o.name} skills are no longer offered`, "An agent that already carries one keeps it.");
      }
    } catch (err) {
      toast.error("Could not change that", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }

  async function offerConnected(): Promise<void> {
    busy = "connected";
    try {
      const done = await offerConnectedSkills();
      offeredChanged();
      await reload();
      toast.success(
        done.turned_on.length === 1 ? "1 connected vendor offered" : `${done.turned_on.length} connected vendors offered`,
        "The owner of any agent can add their skills under Vendor skills.",
      );
    } catch (err) {
      toast.error("Could not offer the connected vendors", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }

  async function show(row: Row): Promise<void> {
    preview = { row, body: null, error: "" };
    try {
      const body = await fetchCommunitySkillPreview(row.source.id, row.skill.path);
      if (preview !== null && key(preview.row) === key(row)) preview = { row, body, error: "" };
    } catch (err) {
      if (preview !== null && key(preview.row) === key(row)) {
        preview = { row, body: null, error: errorMessage(err, "Could not read that skill.") };
      }
    }
  }

  async function saveSources(next: string[]): Promise<void> {
    sourceError = "";
    busy = "sources";
    try {
      await saveSkillSources(next);
      newSource = "";
      // The room reads the new list in the background; watch it land.
      watchForAWhile();
      await reload();
    } catch (err) {
      sourceError = errorMessage(err, "Could not save the repositories.");
    } finally {
      busy = "";
    }
  }

  /** Start a read of every source and come straight back. The page keeps
   * asking where the sources stand until each one's read has ended. */
  async function refresh(): Promise<void> {
    busy = "refresh";
    try {
      askedAt = (await refreshSkillSources()).asked_at;
      refreshing = true;
      watchForAWhile();
      await reload();
    } catch (err) {
      toast.error("Could not start reading the repositories", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }
</script>

<section class="panel page" aria-labelledby="skills-heading">
  <div class="page__header">
    <h2 id="skills-heading" class="page__title">Skills</h2>
    <p class="page__lead">
      Choose which vendors' skills this room offers. When a vendor is offered, the owner of any agent can add its skills
      from <strong>Vendor skills</strong> in the agent's Skills section. Nothing reaches an agent until its owner adds it.
    </p>
    <p class="page__lead">
      Each vendor's skills come from the vendor's own public repository. The room copies a skill at the version it read,
      so it does not change under an agent later.
    </p>
  </div>

  {#if page.isPending}
    <p class="panel__note" role="status">Opening the skills page…</p>
  {:else if page.isError}
    <p class="panel__note">{errorMessage(page.error, "Could not read the skills just now.")}</p>
  {:else}
    <div class="page__toolbar">
      <p class="offers__count">
        <strong>{plural(page.data.total, "skill")}</strong> from {plural(offers.length, "publisher")}
      </p>
      <button type="button" class="btn btn--primary" disabled={busy !== "" || toOffer.length === 0} onclick={offerConnected}>
        {#if busy === "connected"}
          Offering…
        {:else if connectedRows.length > 0 && toOffer.length === 0}
          Every connected vendor is offered
        {:else}
          Offer every connected vendor
        {/if}
      </button>
    </div>
    <p class="offers__connected">
      {#if connected.length === 0}
        This room is not connected to a vendor yet. Connect one under Integrations, or offer any vendor below.
      {:else if connectedRows.length === 0}
        This room is connected to {connected.map(vendorName).join(", ")}. None of them publishes skills the room reads.
      {:else}
        This room is connected to {connectedRows.map((o) => o.name).join(", ")}. They are listed first.
      {/if}
    </p>

    {#if failed.length > 3}
      <p class="panel__note fail" role="alert">
        {failed.length} repositories could not be read. The page shows the copy the room has of each. Each one's reason is beside it under Repositories.
      </p>
    {:else}
      {#each failed as s (s.id)}
        <p class="panel__note fail" role="alert">
          {s.error}.
          {#if s.read_at !== null}The page shows what the room read {relativeTime(s.read_at)}.{/if}
        </p>
      {/each}
    {/if}

    {#if offers.length === 0}
      <p class="panel__empty">This room reads no repository. Add one under Repositories.</p>
    {:else}
      <div class="offers__narrow">
        <input class="field__input page__search" type="search" bind:value={find}
          placeholder="Find a publisher" aria-label="Find a publisher" autocomplete="off" />
        <button type="button" class="offers__only" aria-pressed={connectedOnly}
          disabled={!connectedOnly && !offers.some((o) => o.connected)} onclick={() => (connectedOnly = !connectedOnly)}>
          Connected only
        </button>
      </div>
    {/if}
    {#if offers.length > 0 && shownOffers.length === 0}
      <p class="panel__empty">No publisher matches that.</p>
    {:else if offers.length > 0}
      <div class="table-card offers-card">
        <table class="panel__table offers">
          <thead>
            <tr>
              <th scope="col" class="offers__col-switch">Offered</th>
              <th scope="col" class="offers__col-publisher">Publisher</th>
              <th scope="col"><span class="panel__sr">Its skills</span></th>
            </tr>
          </thead>
          <tbody>
            {#each shownOffers as o (o.id)}
              {@const isOpen = open === o.id}
              {@const terms = licence(o)}
              <tr class="offers__row" class:offers__row--open={isOpen}>
                <td class="offers__switch">
                  <button
                    type="button"
                    role="switch"
                    class="switch"
                    aria-checked={o.offered}
                    aria-label="Offer {o.name} skills to this room's agents"
                    disabled={busy !== ""}
                    onclick={() => setOffered(o, !o.offered)}
                  >
                    <span class="switch__thumb" aria-hidden="true"></span>
                  </button>
                  <span class="offers__state" class:offers__state--on={o.offered}>{o.offered ? "Offered" : "Not offered"}</span>
                </td>
                <td>
                  <div class="offers__who">
                    <span class="offers__name">{o.name}</span>
                    {#if o.verified}
                      <span class="chip offers__ok" title="Read from {vendorName(o.vendor)}'s own public repository">Verified</span>
                    {:else}
                      <span class="chip" title="A repository an admin of this room added">Not verified</span>
                    {/if}
                    {#if o.connected}<span class="chip" title="This room has a connection to {vendorName(o.vendor)}">Connected</span>{/if}
                  </div>
                  <p class="offers__facts">
                    <span class="offers__num">{o.count === 1 ? "1 skill" : `${o.count} skills`}</span>
                    {#if terms.word || terms.links}<span class="offers__licence">{[terms.word, terms.links].filter(Boolean).join(", ")}</span>{/if}
                    <span class="offers__read" class:fail={o.error !== null}>{readAt(o)}</span>
                  </p>
                  {#if o.note}<p class="offers__note">{o.note}</p>{/if}
                </td>
                <td class="panel__cell--right offers__show">
                  <button type="button" class="btn btn--quiet" aria-expanded={isOpen} disabled={o.count === 0} onclick={() => toggleOpen(o)}>
                    {isOpen ? "Hide skills" : "Show skills"}
                  </button>
                </td>
              </tr>
              {#if isOpen}
                <tr class="offers__open">
                  <td colspan="3">
                    <div class="offers__inside">
                      <input class="offers__search" type="search" bind:value={search}
                        placeholder="Search {o.name} skills" aria-label="Search {o.name} skills" autocomplete="off" />
                      {#if lists.isError}
                        <p class="panel__note fail" role="alert">
                          Could not open the list of skills just now.
                          <button type="button" class="btn--link" onclick={() => { void reload(); void lists.refetch(); }}>Try again</button>
                        </p>
                      {:else if lists.isPending}
                        <p class="panel__empty" role="status">Opening the list…</p>
                      {:else if matches.length === 0}
                        <p class="panel__empty">No skill matches that.</p>
                      {:else}
                        <ul class="skills__list">
                          {#each shown as row (key(row))}
                            {@const s = row.skill}
                            {@const linkOnly = s.terms === "link"}
                            <li class="skills__row">
                              <div class="skills__text">
                                <p class="skills__name">
                                  {s.name}
                                  {#if s.group}<span class="chip">{s.group}</span>{/if}
                                  {#if linkOnly}<span class="chip">Link only</span>{/if}
                                </p>
                                <p class="skills__desc">{s.description}</p>
                                <p class="skills__meta">
                                  <a href={row.source.page} target="_blank" rel="noopener noreferrer">{row.source.repo}</a>
                                  · {s.license || "no licence stated"}
                                  · {plural(s.files, "file")}{#if s.scripts > 0}, {s.scripts} of them script{s.scripts === 1 ? "" : "s"}{/if}
                                </p>
                                {#if linkOnly}
                                  <p class="skills__terms">Its publisher's terms do not allow a copy. It is listed with a link and cannot be added to an agent.</p>
                                {/if}
                              </div>
                              <div class="skills__actions">
                                <button type="button" class="btn btn--quiet" onclick={() => show(row)}>Preview</button>
                                {#if linkOnly}
                                  <a class="btn" href={publisherPage(row)} target="_blank" rel="noopener noreferrer">Open at {o.name}</a>
                                {/if}
                              </div>
                            </li>
                          {/each}
                        </ul>
                        {#if matches.length > shown.length}
                          <div><button type="button" class="btn btn--quiet" onclick={() => (showAll = true)}>Show all {matches.length}</button></div>
                        {/if}
                      {/if}
                    </div>
                  </td>
                </tr>
              {/if}
            {/each}
          </tbody>
        </table>
      </div>
    {/if}

    {#if copiedEarlier > 0}
      <p class="page__foot">
        {plural(copiedEarlier, "skill")} copied into this room's own catalog earlier {copiedEarlier === 1 ? "stays" : "stay"} there, under Company skills.
      </p>
    {/if}

    <h3 class="panel__subheading">Repositories</h3>
    <p class="offers__connected">
      The room reads {sources.length === 1 ? "1 public repository" : `${sources.length} public repositories`} every six hours, with no account and no key, and keeps its own copy, which is what this page shows.
      {#if failed.length > 0}{failed.length === 1 ? "1 could not be read." : `${failed.length} could not be read.`}{/if}
    </p>
    <div class="offers__links-row">
      {#if !sourcesOpen && failed.length === 0}
        <button type="button" class="btn btn--quiet" onclick={() => (sourcesShown = !sourcesShown)}>
          {sourcesShown ? "Hide the repositories" : "Show the repositories"}
        </button>
      {/if}
      <button type="button" class="btn btn--quiet" onclick={() => (sourcesOpen = !sourcesOpen)}>
        {sourcesOpen ? "Done changing" : "Add or remove a repository"}
      </button>
      <button type="button" class="btn btn--quiet" disabled={refreshing || busy !== ""} onclick={refresh}>
        {refreshing || busy === "refresh" ? "Checking in the background" : "Check for new skills now"}
      </button>
    </div>
    <ul class="skills__sources" hidden={!(sourcesShown || sourcesOpen || failed.length > 0)}>
      {#each sources as s (s.id)}
        <li>
          <a href={s.page} target="_blank" rel="noopener noreferrer">{s.repo}</a>
          {#if s.under}<code>{s.under}</code>{/if}
          {#if s.verified}<span class="chip offers__ok">Verified · {vendorName(s.vendor)}</span>{/if}
          <span class="quiet" class:fail={s.error !== null}>
            {standing(s)}{#if s.terms === "link"}; link only{/if}{#if s.error}: {s.error}{/if}
          </span>
          {#if sourcesOpen}
            <button type="button" class="btn btn--quiet" disabled={busy !== ""} onclick={() => saveSources(sources.filter((x) => x.id !== s.id).map((x) => x.spec))}>Remove</button>
          {/if}
        </li>
      {/each}
    </ul>
    {#if sourcesOpen}
      {#if notRead.length > 0}
        <p class="page__foot">
          This room does not read {notRead.length === 1 ? "1 verified repository" : `${notRead.length} verified repositories`}.
          <button type="button" class="btn btn--quiet" disabled={busy !== ""} onclick={() => saveSources([...sources.map((x) => x.spec), ...notRead])}>
            Add {notRead.length === 1 ? "it" : "them"}
          </button>
        </p>
      {/if}
      <form class="skills__add" onsubmit={(e) => { e.preventDefault(); if (newSource.trim()) void saveSources([...sources.map((x) => x.spec), newSource.trim()]); }}>
        <input type="text" bind:value={newSource} placeholder="owner/repo, or gitlab.com/group/project" aria-label="A public repository" autocomplete="off" spellcheck="false" />
        <button type="submit" class="btn" disabled={busy !== "" || newSource.trim() === ""}>Add repository</button>
      </form>
      {#if sourceError}<p class="panel__note fail" role="alert">{sourceError}</p>{/if}
      <p class="page__foot">
        Any public repository on GitHub or GitLab whose folders hold a SKILL.md. Add <code>@tag</code> to keep to one version, and <code>:folder</code> to read one folder of it.
        A repository you add is a row of its own above, marked Not verified, with its own switch.
      </p>
    {/if}
  {/if}
</section>

<Modal open={preview !== null} title={preview?.row.skill.name ?? ""} size="wide" onclose={() => (preview = null)}>
  {#if preview}
    {@const seen = preview.row}
    <p class="skills__about">
      From <a href={seen.source.page} target="_blank" rel="noopener noreferrer">{seen.source.repo}</a>, in <code>{seen.skill.path}</code>, at <code>{short(seen.commit)}</code>.
      {#if seen.source.verified}Verified: this is {vendorName(seen.source.vendor)}'s own repository.{/if}
      {seen.skill.license ? `Licence: ${seen.skill.license}.` : "No licence is stated."}
      {#if seen.skill.terms === "link"}
        Its publisher's terms do not allow a copy, so it cannot be added to an agent. Read it at the publisher.
      {:else if seen.source.verified}
        A copy keeps the publisher's licence and notice files beside the skill.
      {/if}
      {#if seen.skill.scripts > 0}It carries {plural(seen.skill.scripts, "script")}; an agent runs one only if it has a tool that can.{/if}
      {seen.source.note}
    </p>
    {#if preview.error}
      <p class="panel__note fail" role="alert">{preview.error}</p>
    {:else if preview.body === null}
      <p class="panel__note" role="status">Reading the skill…</p>
    {:else}
      <p class="skills__label">What an agent reads</p>
      <pre class="skills__body">{preview.body.text}</pre>
      {#if preview.body.files.length > 1}
        <p class="skills__label">Files ({preview.body.files.length})</p>
        <p class="skills__files">{preview.body.files.join("  ")}</p>
      {/if}
    {/if}
  {/if}
  {#snippet footer()}
    {#if preview && preview.row.skill.terms === "link"}
      <a class="btn" href={publisherPage(preview.row)} target="_blank" rel="noopener noreferrer">Open at the publisher</a>
    {/if}
    <button type="button" class="btn btn--primary" onclick={() => (preview = null)}>Done</button>
  {/snippet}
</Modal>

<style>
  .offers__count {
    margin: 0;
    color: var(--ink);
    font-size: 1rem;
  }

  .offers__connected {
    margin: 0;
    color: var(--ink);
    font-size: 0.9rem;
  }

  /* The box that finds a publisher and the one filter beside it. */
  .offers__narrow {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-sm);
  }

  .offers__only {
    padding: 0.5rem var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: none;
    color: var(--ink);
    font: inherit;
    font-size: 0.9rem;
    cursor: pointer;
  }

  .offers__only[aria-pressed="true"] {
    border-color: var(--ring);
    background: var(--accent-soft);
    font-weight: 600;
  }

  .offers__only:focus-visible {
    outline: 2px solid var(--ring);
    outline-offset: 2px;
  }

  .offers__only:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }

  .offers td {
    padding-top: 10px;
    padding-bottom: 10px;
    color: var(--ink);
    font-size: 0.9rem;
  }

  .offers__col-switch {
    width: 10.5rem;
  }

  /* The publisher takes the room the other columns leave, so the last
     column, which opens a row, is never pushed past the card's edge. On a
     window too narrow for every column the card scrolls sideways. */
  .offers__col-publisher {
    width: auto;
  }

  .offers-card {
    overflow-x: auto;
  }

  .offers__show {
    width: 1%;
    white-space: nowrap;
  }

  .offers__switch {
    white-space: nowrap;
  }

  .offers__switch .switch {
    vertical-align: middle;
  }

  /* The name and what is said of it, then one line of facts under it: how
     many skills, the licence in a word, when the room last read it. Three
     columns in all, so the table fits a window of any ordinary width. */
  .offers__who {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2xs);
  }

  .offers__facts {
    display: flex;
    flex-wrap: wrap;
    gap: 0 var(--space-sm);
    margin: 0.3rem 0 0;
    color: var(--ink);
    font-size: 0.85rem;
  }

  .offers__facts > span + span::before {
    content: "·";
    margin-right: var(--space-sm);
    color: var(--muted);
  }

  .offers__name {
    margin-right: var(--space-2xs);
    font-weight: 600;
  }

  .offers__note {
    max-width: 34rem;
    margin: 0.25rem 0 0;
    color: var(--ink);
    font-size: 0.8rem;
  }

  .offers__ok {
    border-color: var(--ok);
    color: var(--ok);
  }

  .offers__links-row {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-xs);
  }

  .offers__num {
    font-variant-numeric: tabular-nums;
  }

  .offers__licence,
  .offers__read {
    white-space: nowrap;
  }

  .offers__state {
    margin-left: var(--space-xs);
    color: var(--muted);
    font-size: 0.85rem;
    vertical-align: middle;
  }

  .offers__state--on {
    color: var(--ink);
    font-weight: 600;
  }

  /* The open row and its list read as one block. */
  .offers__row--open td {
    border-bottom-color: transparent;
    background: var(--accent-soft);
  }

  .offers .offers__open td {
    padding: 0 var(--space-md) var(--space-md);
    background: var(--accent-soft);
  }

  .offers .offers__open:hover td {
    background: var(--accent-soft);
  }

  .offers__inside {
    display: flex;
    flex-direction: column;
    gap: var(--space-sm);
  }

  .offers__search {
    max-width: 24rem;
  }

  /* One switch a row: a track and a thumb, on in the room's ok colour. */
  .switch {
    position: relative;
    width: 2.25rem;
    height: 1.25rem;
    padding: 0;
    border: 1px solid var(--ring);
    border-radius: 999px;
    background: var(--border);
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  }

  .switch__thumb {
    position: absolute;
    top: 1px;
    left: 1px;
    width: 1rem;
    height: 1rem;
    border-radius: 50%;
    background: var(--panel);
    box-shadow: 0 1px 2px rgb(0 0 0 / 25%);
    transition: transform 0.15s ease;
  }

  .switch[aria-checked="true"] {
    border-color: var(--ok);
    background: var(--ok);
  }

  .switch[aria-checked="true"] .switch__thumb {
    transform: translateX(1rem);
  }

  .switch:focus-visible {
    outline: 2px solid var(--ring);
    outline-offset: 2px;
  }

  .switch:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }

  .skills__about {
    margin: 0;
    color: var(--ink);
    font-size: 0.9rem;
  }

  .skills__terms {
    margin: 0.2rem 0 0;
    color: var(--ink);
    font-size: 0.8rem;
  }

  .skills__list {
    display: flex;
    flex-direction: column;
    margin: 0;
    padding: 0;
    list-style: none;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
  }

  .skills__row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-md);
    padding: var(--space-sm) var(--space-md);
    border-bottom: 1px solid var(--border);
  }

  .skills__row:last-child {
    border-bottom: none;
  }

  .skills__text {
    min-width: 0;
  }

  .skills__name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-xs);
    margin: 0;
    color: var(--ink);
    font-weight: 600;
  }

  /* Two lines say what a skill is for; Preview has the rest. */
  .skills__desc {
    display: -webkit-box;
    margin: 0.2rem 0;
    overflow: hidden;
    color: var(--ink);
    font-size: 0.9rem;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
    line-clamp: 2;
  }

  .skills__meta {
    margin: 0;
    color: var(--muted);
    font-size: 0.8rem;
  }

  .skills__actions {
    display: flex;
    flex-shrink: 0;
    gap: var(--space-xs);
  }

  .skills__sources {
    display: flex;
    flex-direction: column;
    gap: var(--space-xs);
    margin: 0 0 var(--space-sm);
    padding: 0;
    list-style: none;
    font-size: 0.9rem;
  }

  .skills__sources[hidden] {
    display: none;
  }

  .skills__sources li {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-sm);
  }

  .skills__add {
    display: flex;
    gap: var(--space-sm);
    max-width: 34rem;
    margin-bottom: var(--space-sm);
  }

  .skills__add input {
    flex: 1;
  }

  .skills__label {
    margin: var(--space-sm) 0 var(--space-xs);
    color: var(--ink);
    font-size: 0.85rem;
    font-weight: 600;
  }

  .skills__body {
    max-height: 26rem;
    margin: 0;
    padding: var(--space-md);
    overflow: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--bg);
    color: var(--ink);
    font-family: var(--font-display-mono);
    font-size: 0.8rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .skills__files {
    margin: 0;
    color: var(--ink);
    font-family: var(--font-display-mono);
    font-size: 0.8rem;
    overflow-wrap: anywhere;
  }

  .quiet {
    color: var(--muted);
    font-size: 0.85rem;
  }

  .fail {
    color: var(--fail);
  }
</style>
