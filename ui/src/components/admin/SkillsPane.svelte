<script lang="ts">
  // Community skills: skills other people publish in public repositories,
  // which an admin adds to the room's own catalog. From there an agent's
  // owner attaches one the way they attach any catalog skill. The page is
  // one searchable list across the room's sources; each row says what the
  // skill is for, where it comes from, its licence and whether it carries
  // scripts. Preview shows the instructions an agent would read, so nothing
  // is added unread. The sources are an open list: the room starts with a
  // few well-known collections and an admin adds any public repository.
  //
  // The page opens from the room's own copy of its sources and never waits
  // on one. It reads two answers: the sources and where each stands (small,
  // from the room's database), then each source's skills by revision, which
  // the browser keeps for good because a revision never changes. Search and
  // the two filters run here over what was read. The room reads its sources
  // in the background every six hours; Refresh starts that read now and
  // answers at once, and the page watches the sources answer until each
  // source says its read has ended, then shows the new revision.
  import { createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { onDestroy } from "svelte";
  import Modal from "../Modal.svelte";
  import {
    addCommunitySkill,
    errorMessage,
    fetchCommunitySkillPreview,
    refreshSkillSources,
    removeCommunitySkill,
    saveSkillSources,
    type CommunitySkill,
    type CommunitySkillPreview,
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
  // for a few minutes at most after the page opens or Refresh is pressed.
  let watchOpen = $state(true);
  let watching = $state(false);
  // The room's clock when Refresh was last pressed, and whether that read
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
  const lists = createQuery(() => skillSourceEntriesQuery(page.data?.sources ?? []));

  $effect(() => {
    const settling = skillSourcesSettling(page.data, askedAt);
    watching = watchOpen && settling;
    if (refreshing && page.data !== undefined && (!settling || !watchOpen)) {
      refreshing = false;
      if (page.data.sources.some((s) => s.error)) {
        toast.error("A source could not be read", "The list shows the copy the room has of it.");
      } else {
        toast.success("Sources read again", "The list shows what each holds now.");
      }
    }
  });

  const MOST = 60;
  let search = $state("");
  let from = $state("");
  let only = $state<"all" | "added">("all");
  let showAll = $state(false);
  let busy = $state("");
  let newSource = $state("");
  let sourceError = $state("");
  let sourcesOpen = $state(false);

  /** One skill of one source, with where it stands in the room's catalog. */
  type Row = {
    source: SkillSource;
    skill: CommunitySkill;
    /** The commit this listing of the source was read at. */
    commit: string;
    /** In the room's catalog, from this source; `addedCommit` is the version the room holds. */
    added: boolean;
    addedCommit: string;
    /** The room's catalog has a skill of this name from somewhere else. */
    taken: boolean;
  };
  let preview = $state<{ row: Row; body: CommunitySkillPreview | null; error: string } | null>(null);

  const sources = $derived(page.data?.sources ?? []);
  const writable = $derived(page.data?.writable === true);
  const rows = $derived.by((): Row[] => {
    const added = page.data?.added ?? {};
    const held = new Map((lists.data ?? []).map((l) => [l.id, l]));
    return sources.flatMap((source) => {
      const list = held.get(source.id);
      return (list?.skills ?? []).map((skill) => {
        const mine = added[skill.id];
        const fromHere = mine !== undefined && mine.source === source.spec && mine.path === skill.path;
        return {
          source, skill, commit: list?.commit ?? source.commit,
          added: fromHere, addedCommit: fromHere ? mine.commit : "", taken: mine !== undefined && !fromHere,
        };
      });
    });
  });
  const total = $derived(rows.length);
  const addedCount = $derived(rows.filter((r) => r.added).length);
  const matches = $derived(rows.filter(({ source, skill, added }) => {
    if (from && source.id !== from) return false;
    if (only === "added" && !added) return false;
    // Every word typed has to be somewhere in the skill's name, group or description.
    const words = search.toLowerCase().split(/\s+/).filter(Boolean);
    const text = `${skill.name} ${skill.group} ${skill.description}`.toLowerCase();
    return words.every((w) => text.includes(w));
  }).sort((a, b) => a.skill.name.localeCompare(b.skill.name, undefined, { sensitivity: "base" })));
  const shown = $derived(showAll ? matches : matches.slice(0, MOST));
  // No source has been read yet and none has failed: a room in its first minute.
  const firstRead = $derived(sources.length > 0 && sources.every((s) => s.read_at === null && s.error === null));
  // Entries the sources answer names that have not arrived yet.
  const listsArriving = $derived(sources.some((s) => s.revision > 0) && lists.isPending);

  const short = (commit: string): string => commit.slice(0, 7);
  const key = (row: Row): string => row.source.id + row.skill.path;

  /** Where the room's copy of a source stands, in a few words. */
  function standing(s: SkillSource): string {
    const count = s.count === 1 ? "1 skill" : `${s.count} skills`;
    if (s.read_at === null) {
      if (s.error) return "could not be read";
      return s.reading || firstRead ? "reading for the first time" : "not read yet";
    }
    const held = `${count}, at ${short(s.commit)}`;
    if (s.error) return `${held}, read ${relativeTime(s.read_at)}; the last read failed`;
    return s.reading ? `${held}; reading now` : `${held}, read ${relativeTime(s.read_at)}`;
  }

  async function reload(): Promise<void> {
    await queryClient.invalidateQueries({ queryKey: ["admin", "skills", "sources"] });
  }

  /** The room's catalog changed: an agent's Skills section picks from it. */
  function catalogChanged(): void {
    void queryClient.invalidateQueries({ queryKey: ["catalog", "skills"] });
  }

  async function add(row: Row): Promise<void> {
    busy = key(row);
    try {
      const made = await addCommunitySkill(row.source.id, row.skill.path);
      catalogChanged();
      await reload();
      toast.success(`${made.name} added`, "It is in the room's catalog. An agent's owner can attach it under Skills.");
      if (preview !== null && key(preview.row) === key(row)) preview = null;
    } catch (err) {
      toast.error("Could not add that skill", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }

  async function remove(row: Row): Promise<void> {
    busy = key(row);
    try {
      await removeCommunitySkill(row.skill.id);
      catalogChanged();
      await reload();
      toast.success(`${row.skill.name} taken off the catalog`, "An agent that already carries it keeps its copy.");
    } catch (err) {
      toast.error("Could not remove that skill", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }

  async function open(row: Row): Promise<void> {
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
      sourceError = errorMessage(err, "Could not save the sources.");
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
      toast.error("Could not start reading the sources", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }
</script>

<section class="panel page" aria-labelledby="skills-heading">
  <div class="page__header">
    <h2 id="skills-heading" class="page__title">Skills</h2>
    <p class="page__lead">
      Skills other people publish. Add one and it joins the room's catalog, where an agent's owner can attach it.
      The room copies it at the version you add, so it does not change under an agent later.
    </p>
  </div>

  {#if page.isPending}
    <p class="panel__note" role="status">Opening the skills page…</p>
  {:else if page.isError}
    <p class="panel__note">{errorMessage(page.error, "Could not read the community skills just now.")}</p>
  {:else}
    {#if page.data.writable === false}
      <p class="panel__note" role="note">
        This room's skills catalog is published from a repository, so the room does not write to it. You can look here; add a skill to that repository to offer it.
      </p>
    {/if}

    <div class="skills__bar">
      <input class="skills__search" type="search" bind:value={search} placeholder="Search {total} skills" aria-label="Search the skills" autocomplete="off" />
      <select bind:value={from} aria-label="Source">
        <option value="">Every source</option>
        {#each sources as s (s.id)}<option value={s.id}>{s.spec} ({s.count})</option>{/each}
      </select>
      <select bind:value={only} aria-label="Show">
        <option value="all">All</option>
        <option value="added">In the room's catalog ({addedCount})</option>
      </select>
    </div>

    {#each sources.filter((s) => s.error) as s (s.id)}
      <p class="panel__note fail" role="alert">
        {s.error}.
        {#if s.read_at !== null}The list shows what the room read {relativeTime(s.read_at)}.{/if}
      </p>
    {/each}

    {#if lists.isError}
      <p class="panel__note fail" role="alert">
        Could not open the list of skills just now.
        <button type="button" class="btn--link" onclick={() => { void reload(); void lists.refetch(); }}>Try again</button>
      </p>
    {:else if matches.length === 0}
      {#if firstRead}
        <p class="panel__empty" role="status">Reading sources for the first time. The skills appear here when the first read lands.</p>
      {:else if listsArriving}
        <p class="panel__empty" role="status">Opening the list…</p>
      {:else}
        <p class="panel__empty">{total === 0 ? "No skills yet. Add a source below." : "No skill matches that."}</p>
      {/if}
    {:else}
      <ul class="skills__list">
        {#each shown as row (key(row))}
          {@const s = row.skill}
          <li class="skills__row">
            <div class="skills__text">
              <p class="skills__name">
                {s.name}
                {#if s.group}<span class="chip">{s.group}</span>{/if}
                {#if row.added}<span class="chip skills__have">In the catalog</span>{/if}
              </p>
              <p class="skills__desc">{s.description}</p>
              <p class="skills__meta">
                <a href={row.source.page} target="_blank" rel="noopener noreferrer">{row.source.spec}</a>
                · {s.license || "no licence stated"}
                · {s.files} file{s.files === 1 ? "" : "s"}{#if s.scripts > 0}, {s.scripts} of them script{s.scripts === 1 ? "" : "s"}{/if}
                {#if row.added && row.addedCommit !== row.commit}· a newer version is out{/if}
              </p>
            </div>
            <div class="skills__actions">
              <button type="button" class="btn btn--quiet" onclick={() => open(row)}>Preview</button>
              {#if row.added}
                {#if row.addedCommit !== row.commit}
                  <button type="button" class="btn" disabled={busy !== "" || !writable} onclick={() => add(row)}>Update</button>
                {/if}
                <button type="button" class="btn btn--quiet" disabled={busy !== "" || !writable} onclick={() => remove(row)}>Remove</button>
              {:else}
                <button type="button" class="btn" disabled={busy !== "" || row.taken || !writable}
                  title={row.taken ? "The room's catalog already has a skill of this name" : undefined} onclick={() => add(row)}>
                  {busy === key(row) ? "Adding…" : "Add"}
                </button>
              {/if}
            </div>
          </li>
        {/each}
      </ul>
      {#if matches.length > shown.length}
        <div><button type="button" class="btn btn--quiet" onclick={() => (showAll = true)}>Show all {matches.length}</button></div>
      {/if}
    {/if}

    <h3 class="panel__subheading">Sources</h3>
    <p class="page__foot">
      Public repositories the room reads skills from, with no account and no key. The room reads them every six hours and keeps its own copy, which is what this page shows.
      <button type="button" class="btn--link" onclick={() => (sourcesOpen = !sourcesOpen)}>{sourcesOpen ? "Done" : "Change"}</button>
    </p>
    <ul class="skills__sources">
      {#each sources as s (s.id)}
        <li>
          <a href={s.page} target="_blank" rel="noopener noreferrer">{s.spec}</a>
          <span class="quiet" class:fail={s.error !== null}>{standing(s)}</span>
          {#if sourcesOpen}
            <button type="button" class="btn btn--quiet" disabled={busy !== ""} onclick={() => saveSources(sources.filter((x) => x.id !== s.id).map((x) => x.spec))}>Remove</button>
          {/if}
        </li>
      {/each}
    </ul>
    {#if sourcesOpen}
      <form class="skills__add" onsubmit={(e) => { e.preventDefault(); if (newSource.trim()) void saveSources([...sources.map((x) => x.spec), newSource.trim()]); }}>
        <input type="text" bind:value={newSource} placeholder="owner/repo, or gitlab.com/group/project" aria-label="A public repository" autocomplete="off" spellcheck="false" />
        <button type="submit" class="btn" disabled={busy !== "" || newSource.trim() === ""}>Add source</button>
      </form>
      {#if sourceError}<p class="panel__note fail" role="alert">{sourceError}</p>{/if}
      <p class="page__foot">Any public repository on GitHub or GitLab whose folders hold a SKILL.md. Add <code>@tag</code> to keep to one version.</p>
    {/if}
    <div>
      <button type="button" class="btn btn--quiet" disabled={refreshing || busy !== ""} onclick={refresh}>
        {refreshing || busy === "refresh" ? "Refreshing in the background" : "Check the sources for new skills"}
      </button>
    </div>
  {/if}
</section>

<Modal open={preview !== null} title={preview?.row.skill.name ?? ""} size="wide" onclose={() => (preview = null)}>
  {#if preview}
    {@const seen = preview.row}
    <p class="page__foot">
      From <a href={seen.source.page} target="_blank" rel="noopener noreferrer">{seen.source.spec}</a>, in <code>{seen.skill.path}</code>.
      {seen.skill.license ? `Licence: ${seen.skill.license}.` : "No licence is stated."}
      {#if seen.skill.scripts > 0}It carries {seen.skill.scripts} script{seen.skill.scripts === 1 ? "" : "s"}; an agent runs one only if it has a tool that can.{/if}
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
    <button type="button" class="btn" onclick={() => (preview = null)}>Close</button>
    {#if preview && !preview.row.added}
      <button type="button" class="btn btn--primary" disabled={busy !== "" || preview.row.taken || !writable}
        onclick={() => preview && add(preview.row)}>Add to the catalog</button>
    {/if}
  {/snippet}
</Modal>

<style>
  .skills__bar {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-sm);
    margin-bottom: var(--space-md);
  }

  .skills__search {
    flex: 1 1 16rem;
  }

  .skills__list {
    display: flex;
    flex-direction: column;
    margin: 0;
    padding: 0;
    list-style: none;
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }

  .skills__row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-md);
    padding: var(--space-md);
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

  .skills__have {
    border-color: var(--ok);
    color: var(--ok);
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

  .skills__sources li {
    display: flex;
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
