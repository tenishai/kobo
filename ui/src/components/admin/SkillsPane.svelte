<script lang="ts">
  // Community skills: skills other people publish in public repositories,
  // which an admin adds to the room's own catalog. From there an agent's
  // owner attaches one the way they attach any catalog skill. The page is
  // one searchable list across the room's sources; each row says what the
  // skill is for, where it comes from, its licence and whether it carries
  // scripts. Preview shows the instructions an agent would read, so nothing
  // is added unread. The sources are an open list: the room starts with a
  // few well-known collections and an admin adds any public repository.
  import { createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import {
    addCommunitySkill,
    errorMessage,
    fetchCommunitySkillPreview,
    fetchCommunitySkills,
    removeCommunitySkill,
    saveSkillSources,
    type CommunitySkill,
    type CommunitySkillPreview,
    type CommunitySource,
  } from "../../lib/api";
  import { communitySkillsQuery } from "../../lib/queries";
  import { toast } from "../../lib/toast.svelte";

  const queryClient = useQueryClient();
  const page = createQuery(() => communitySkillsQuery());

  const MOST = 60;
  let search = $state("");
  let from = $state("");
  let only = $state<"all" | "added">("all");
  let showAll = $state(false);
  let busy = $state("");
  let newSource = $state("");
  let sourceError = $state("");
  let sourcesOpen = $state(false);
  let preview = $state<{ source: CommunitySource; skill: CommunitySkill; body: CommunitySkillPreview | null; error: string } | null>(null);

  const sources = $derived(page.data?.sources ?? []);
  type Row = { source: CommunitySource; skill: CommunitySkill };
  const rows = $derived<Row[]>(sources.flatMap((source) => source.skills.map((skill) => ({ source, skill }))));
  const total = $derived(rows.length);
  const addedCount = $derived(rows.filter((r) => r.skill.added).length);
  const matches = $derived(rows.filter(({ source, skill }) => {
    if (from && source.id !== from) return false;
    if (only === "added" && !skill.added) return false;
    // Every word typed has to be somewhere in the skill's name, group or description.
    const words = search.toLowerCase().split(/\s+/).filter(Boolean);
    const text = `${skill.name} ${skill.group} ${skill.description}`.toLowerCase();
    return words.every((w) => text.includes(w));
  }).sort((a, b) => a.skill.name.localeCompare(b.skill.name, undefined, { sensitivity: "base" })));
  const shown = $derived(showAll ? matches : matches.slice(0, MOST));

  const short = (commit: string): string => commit.slice(0, 7);

  async function reload(fresh = false): Promise<void> {
    if (fresh) queryClient.setQueryData(["admin", "skills", "community"], await fetchCommunitySkills(true));
    else await queryClient.invalidateQueries({ queryKey: ["admin", "skills", "community"] });
  }

  async function add(row: Row): Promise<void> {
    busy = row.source.id + row.skill.path;
    try {
      const made = await addCommunitySkill(row.source.id, row.skill.path);
      await reload();
      toast.success(`${made.name} added`, "It is in the room's catalog. An agent's owner can attach it under Skills.");
      if (preview?.skill.path === row.skill.path) preview = null;
    } catch (err) {
      toast.error("Could not add that skill", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }

  async function remove(row: Row): Promise<void> {
    busy = row.source.id + row.skill.path;
    try {
      await removeCommunitySkill(row.skill.id);
      await reload();
      toast.success(`${row.skill.name} taken off the catalog`, "An agent that already carries it keeps its copy.");
    } catch (err) {
      toast.error("Could not remove that skill", errorMessage(err, "Try again."));
    } finally {
      busy = "";
    }
  }

  async function open(row: Row): Promise<void> {
    preview = { ...row, body: null, error: "" };
    try {
      const body = await fetchCommunitySkillPreview(row.source.id, row.skill.path);
      if (preview?.skill.path === row.skill.path) preview = { ...row, body, error: "" };
    } catch (err) {
      if (preview?.skill.path === row.skill.path) preview = { ...row, body: null, error: errorMessage(err, "Could not read that skill.") };
    }
  }

  async function saveSources(next: string[]): Promise<void> {
    sourceError = "";
    busy = "sources";
    try {
      await saveSkillSources(next);
      newSource = "";
      await reload();
    } catch (err) {
      sourceError = errorMessage(err, "Could not save the sources.");
    } finally {
      busy = "";
    }
  }

  async function refresh(): Promise<void> {
    busy = "refresh";
    try {
      await reload(true);
      toast.success("Sources read again", "The list shows what each holds now.");
    } catch (err) {
      toast.error("Could not read the sources", errorMessage(err, "Try again."));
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
    <p class="panel__note" role="status"><span class="spin" aria-hidden="true"></span> Reading the sources. The first look takes a few seconds.</p>
  {:else if page.isError}
    <p class="panel__note">{errorMessage(page.error, "Could not read the community skills just now.")}</p>
  {:else}
    {#if !page.data.writable}
      <p class="panel__note" role="note">
        This room's skills catalog is published from a repository, so the room does not write to it. You can look here; add a skill to that repository to offer it.
      </p>
    {/if}

    <div class="skills__bar">
      <input class="skills__search" type="search" bind:value={search} placeholder="Search {total} skills" aria-label="Search the skills" autocomplete="off" />
      <select bind:value={from} aria-label="Source">
        <option value="">Every source</option>
        {#each sources as s (s.id)}<option value={s.id}>{s.spec} ({s.skills.length})</option>{/each}
      </select>
      <select bind:value={only} aria-label="Show">
        <option value="all">All</option>
        <option value="added">In the room's catalog ({addedCount})</option>
      </select>
    </div>

    {#each sources.filter((s) => s.error) as s (s.id)}
      <p class="panel__note fail" role="alert">{s.error}</p>
    {/each}

    {#if matches.length === 0}
      <p class="panel__empty">{total === 0 ? "No skills yet. Add a source below." : "No skill matches that."}</p>
    {:else}
      <ul class="skills__list">
        {#each shown as row (row.source.id + row.skill.path)}
          {@const s = row.skill}
          <li class="skills__row">
            <div class="skills__text">
              <p class="skills__name">
                {s.name}
                {#if s.group}<span class="chip">{s.group}</span>{/if}
                {#if s.added}<span class="chip skills__have">In the catalog</span>{/if}
              </p>
              <p class="skills__desc">{s.description}</p>
              <p class="skills__meta">
                <a href={row.source.page} target="_blank" rel="noopener noreferrer">{row.source.spec}</a>
                · {s.license || "no licence stated"}
                · {s.files} file{s.files === 1 ? "" : "s"}{#if s.scripts > 0}, {s.scripts} of them script{s.scripts === 1 ? "" : "s"}{/if}
                {#if s.added && s.added_commit !== row.source.commit}· a newer version is out{/if}
              </p>
            </div>
            <div class="skills__actions">
              <button type="button" class="btn btn--quiet" onclick={() => open(row)}>Preview</button>
              {#if s.added}
                {#if s.added_commit !== row.source.commit}
                  <button type="button" class="btn" disabled={busy !== "" || !page.data.writable} onclick={() => add(row)}>Update</button>
                {/if}
                <button type="button" class="btn btn--quiet" disabled={busy !== "" || !page.data.writable} onclick={() => remove(row)}>Remove</button>
              {:else}
                <button type="button" class="btn" disabled={busy !== "" || s.taken || !page.data.writable}
                  title={s.taken ? "The room's catalog already has a skill of this name" : undefined} onclick={() => add(row)}>
                  {busy === row.source.id + row.skill.path ? "Adding…" : "Add"}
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
      Public repositories the room reads skills from, with no account and no key.
      <button type="button" class="btn--link" onclick={() => (sourcesOpen = !sourcesOpen)}>{sourcesOpen ? "Done" : "Change"}</button>
    </p>
    <ul class="skills__sources">
      {#each sources as s (s.id)}
        <li>
          <a href={s.page} target="_blank" rel="noopener noreferrer">{s.spec}</a>
          <span class="quiet">{s.error ? "could not be read" : `${s.skills.length} skills, at ${short(s.commit)}`}</span>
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
    <div><button type="button" class="btn btn--quiet" disabled={busy !== ""} onclick={refresh}>{busy === "refresh" ? "Reading…" : "Check the sources for new skills"}</button></div>
  {/if}
</section>

<Modal open={preview !== null} title={preview?.skill.name ?? ""} size="wide" onclose={() => (preview = null)}>
  {#if preview}
    <p class="page__foot">
      From <a href={preview.source.page} target="_blank" rel="noopener noreferrer">{preview.source.spec}</a>, in <code>{preview.skill.path}</code>.
      {preview.skill.license ? `Licence: ${preview.skill.license}.` : "No licence is stated."}
      {#if preview.skill.scripts > 0}It carries {preview.skill.scripts} script{preview.skill.scripts === 1 ? "" : "s"}; an agent runs one only if it has a tool that can.{/if}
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
    {#if preview && !preview.skill.added}
      <button type="button" class="btn btn--primary" disabled={busy !== "" || preview.skill.taken || !page.data?.writable}
        onclick={() => preview && add({ source: preview.source, skill: preview.skill })}>Add to the catalog</button>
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
