<script lang="ts">
  // The room's groups, as the room keeps them once it reads them from the
  // directory: every group people see here, with the directory groups that
  // roll into it. A directory group is never renamed; it is only placed. A
  // room group can be renamed, moved between the two menu sections, or
  // kept out of the menus. New directory groups arrive on their own (the
  // room reads every ten minutes) and are placed by the rule, or wait in
  // their own list for a person.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import {
    errorMessage,
    putGroupEdit,
    putGroupPlacement,
    putGroupRule,
    readAdminGroups,
    type AdminGroups,
    type GroupEdit,
    type GroupRule,
    type RoomGroup,
  } from "../../lib/api";
  import { adminGroupsMutation, adminGroupsQuery } from "../../lib/queries";
  import { when } from "../../lib/time";
  import { toast } from "../../lib/toast.svelte";

  const queryClient = useQueryClient();
  const groups = createQuery(() => (adminGroupsQuery()));
  const read = createMutation(() => (adminGroupsMutation(queryClient, (_: void) => readAdminGroups())));
  const saveRule = createMutation(() => (adminGroupsMutation(queryClient, (rule: GroupRule | null) => putGroupRule(rule))));
  const saveGroup = createMutation(() => (adminGroupsMutation(queryClient, (edit: GroupEdit) => putGroupEdit(edit))));
  const place = createMutation(() =>
    (adminGroupsMutation(queryClient, (p: { directory: string; group: string | null }) => putGroupPlacement(p.directory, p.group))),
  );

  const view = $derived(groups.data);
  const names = $derived((view?.groups ?? []).map((g) => g.name));
  const directoryCount = $derived((view?.groups ?? []).reduce((n, g) => n + g.directory.filter((d) => !d.gone).length, 0) + (view?.unplaced.length ?? 0));
  const busy = $derived(read.isPending || saveRule.isPending || saveGroup.isPending || place.isPending);

  // The rule, as the two fields show it. Filled from the room's answer and
  // again after each save.
  let byName = $state(false);
  let separator = $state("_");
  let part = $state("1");
  let ruleSeen = $state<string | null>(null);
  $effect(() => {
    const seen = JSON.stringify(view?.rule ?? null);
    if (view && seen !== ruleSeen) {
      ruleSeen = seen;
      byName = view.rule !== null;
      separator = view.rule?.separator ?? "_";
      part = String(view.rule?.part ?? 1);
    }
  });
  const partNumber = $derived(Number(part));
  const ruleOk = $derived(!byName || (separator.trim().length >= 1 && separator.length <= 3 && Number.isInteger(partNumber) && partNumber >= 1 && partNumber <= 10));
  const sample = $derived(view?.unplaced[0]?.name ?? view?.groups.find((g) => g.directory.length > 0)?.directory[0].name ?? null);
  const sampleGroup = $derived(sample && byName && ruleOk ? (sample.split(separator)[partNumber - 1] ?? "") : "");

  // Where each waiting directory group is about to be put.
  let wanted = $state<Record<string, string>>({});

  // The group the dialog is editing, and its three fields.
  let editing = $state<string | null>(null);
  let name = $state("");
  let kind = $state<RoomGroup["kind"]>("engineering");
  let shown = $state(true);
  const current = $derived(view?.groups.find((g) => g.name === editing) ?? null);
  const folds = $derived(current !== null && name.trim() !== current.name && names.includes(name.trim()));

  function failed(title: string) {
    return (err: unknown) => toast.error(title, errorMessage(err, "Try again."));
  }

  function onRead(): void {
    read.mutate(undefined, {
      onSuccess: () => toast.success("Read the directory", "The list below is what is assigned to the room now."),
      onError: failed("Could not read the directory"),
    });
  }

  function onSaveRule(event: SubmitEvent): void {
    event.preventDefault();
    if (!ruleOk) return;
    saveRule.mutate(byName ? { separator, part: partNumber } : null, {
      onSuccess: () => toast.success("Rule saved", byName ? "New directory groups are placed by their name from now on." : "New directory groups wait here to be placed."),
      onError: failed("Could not save the rule"),
    });
  }

  function onPlace(directory: string, group: string | null): void {
    place.mutate({ directory, group }, {
      onSuccess: () => toast.success(group === null ? `${directory} is in no group now` : `${directory} is in ${group} now`),
      onError: failed("Could not move that directory group"),
    });
  }

  function edit(group: RoomGroup): void {
    name = group.name;
    kind = group.kind;
    shown = !group.hidden;
    editing = group.name;
  }

  function onSaveGroup(event: SubmitEvent): void {
    event.preventDefault();
    if (current === null) return;
    const change: GroupEdit = { name: current.name };
    if (name.trim() !== current.name) change.new_name = name.trim();
    if (kind !== current.kind) change.kind = kind;
    if (shown === current.hidden) change.hidden = !shown;
    if (Object.keys(change).length === 1) {
      editing = null;
      return;
    }
    saveGroup.mutate(change, {
      onSuccess: (out: AdminGroups) => {
        editing = null;
        if (out.note) toast.error("Saved, with something left behind", out.note);
        else toast.success("Group saved");
      },
      onError: failed("Could not save the group"),
    });
  }
</script>

<section class="panel page" aria-labelledby="groups-heading">
  <div class="page__header">
    <h2 id="groups-heading" class="page__title">Groups</h2>
    <p class="page__lead">
      The groups people pick from and belong to in this room. Each one is made of directory groups, and a person in any of them is in the group.
    </p>
  </div>

  {#if groups.isPending}
    <p class="panel__note">Reading the room's groups…</p>
  {:else if groups.isError || !view}
    <p class="panel__note">Could not read the room's groups just now.</p>
  {:else}
    <div class="panel__toolbar">
      {#if !view.can_read}
        <p class="state">This room does not sign people in through its directory, so its groups are the ones set in the org config.</p>
      {:else if !view.kept}
        <p class="state">The room has not read its groups from the directory yet, so this is still the list in the org config. Read it now to start.</p>
      {:else}
        <p class="state">
          {view.groups.length} groups from {directoryCount} directory groups assigned to the room.
          <span class="meta">Last read {when(view.read_at)}. The room reads again every ten minutes.</span>
        </p>
      {/if}
      {#if view.can_read}
        <button type="button" class="btn" disabled={busy} onclick={onRead}>{read.isPending ? "Reading…" : "Read again"}</button>
      {/if}
    </div>

    {#if view.kept}
      <form class="rule" onsubmit={onSaveRule}>
        <h3 class="panel__subheading">New directory groups</h3>
        <p class="rule__lead">What happens when a directory group is newly assigned to the room.</p>
        <div class="rule__row">
          <label class="option"><input type="radio" name="group-rule" checked={!byName} onchange={() => (byName = false)} /> Wait here until someone places them</label>
          <label class="option"><input type="radio" name="group-rule" checked={byName} onchange={() => (byName = true)} /> Place them by their name</label>
        </div>
        {#if byName}
          <div class="rule__row">
            <label class="rule__field">Split the name on <input class="rule__input" type="text" maxlength="3" aria-label="Split the name on" bind:value={separator} /></label>
            <label class="rule__field">and use part <input class="rule__input" type="text" inputmode="numeric" maxlength="2" aria-label="Part of the name to use" bind:value={part} /></label>
            {#if sample}
              <span class="rule__sample">{sample} goes to {sampleGroup ? sampleGroup : "no group, and waits here"}</span>
            {/if}
          </div>
          <p class="rule__lead">Saving also places the groups that are waiting now. Groups a person placed stay where they are.</p>
        {/if}
        <div><button type="submit" class="btn" disabled={busy || !ruleOk}>Save rule</button></div>
      </form>

      {#if view.unplaced.length > 0}
        <h3 class="panel__subheading">Waiting for a group ({view.unplaced.length})</h3>
        <p class="rule__lead">Assigned to the room, and in no group yet. The people in them can sign in and belong to nothing here.</p>
        <datalist id="room-group-names">{#each names as n (n)}<option value={n}></option>{/each}</datalist>
        <div class="table-card"><table class="panel__table">
          <thead><tr><th>Directory group</th><th>Put it in</th><th class="panel__cell--right"></th></tr></thead>
          <tbody>
            {#each view.unplaced as d (d.name)}
              <tr>
                <td><span class="panel__name">{d.name}</span></td>
                <td><input type="text" list="room-group-names" placeholder="A group here, or a new name" aria-label={`Group for ${d.name}`} bind:value={wanted[d.name]} /></td>
                <td class="panel__cell--right">
                  <button type="button" class="btn" disabled={busy || !(wanted[d.name] ?? "").trim()} onclick={() => onPlace(d.name, wanted[d.name].trim())}>Place</button>
                </td>
              </tr>
            {/each}
          </tbody>
        </table></div>
      {/if}
    {/if}

    <h3 class="panel__subheading">Groups in this room</h3>
    {#if view.groups.length === 0}
      <p class="panel__empty">No groups yet.</p>
    {:else}
      <div class="table-card"><table class="panel__table">
        <thead><tr><th>Group</th><th>Directory groups</th><th class="num">Agents</th><th>Menu section</th><th class="panel__cell--right"></th></tr></thead>
        <tbody>
          {#each view.groups as g (g.name)}
            {@const live = g.directory.filter((d) => !d.gone).length}
            <tr>
              <td>
                <span class="panel__name">{g.name}</span>
                {#if g.admins}<span class="chip">Admins</span>{/if}
                {#if g.hidden}<span class="chip chip--muted">Not in menus</span>{/if}
                {#if live === 0}<span class="note note--warn">Nothing assigned to the room is behind it, so it has no members and is not in the menus.</span>{/if}
              </td>
              <td>
                {#each g.directory as d (d.name)}
                  <span class="chip" class:chip--gone={d.gone} title={d.gone ? "No longer assigned to the room in the directory" : undefined}>{d.name}{d.gone ? " (not assigned)" : ""}</span>
                {/each}
              </td>
              <td class="num">{g.agents}</td>
              <td>{g.kind === "engineering" ? "Engineering" : "Non-engineering"}</td>
              <td class="panel__cell--right">
                {#if view.kept}<button type="button" class="btn" aria-label={`Edit group ${g.name}`} onclick={() => edit(g)}>Edit</button>{/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table></div>
    {/if}
    {#if !view.kept}
      <p class="page__foot">This list is set in the org config until the room reads its groups from the directory.</p>
    {/if}
  {/if}
</section>

<Modal
  open={current !== null}
  title={current ? `Edit ${current.name}` : ""}
  description="A change here is in force as soon as it is saved, for everyone."
  onclose={() => (editing = null)}
>
  {#if current}
    <form id="group-form" class="form" onsubmit={onSaveGroup}>
      <label class="field">
        <span class="field__label">Name</span>
        <input class="field__input" type="text" maxlength="63" bind:value={name} disabled={current.admins} required />
        {#if current.admins}
          <span class="field__help">The org config names the room's admins by this group, so its name is changed there.</span>
        {:else if folds}
          <span class="field__help field__help--warn">{name.trim()} already exists. Saving folds {current.name} into it: its directory groups, its {current.agents} agents and its roles move there.</span>
        {:else}
          <span class="field__help">Its agents, personas and roles follow the new name.</span>
        {/if}
      </label>
      <label class="field">
        <span class="field__label">Menu section</span>
        <select bind:value={kind}>
          <option value="engineering">Engineering</option>
          <option value="non-engineering">Non-engineering</option>
        </select>
      </label>
      <label class="option">
        <input type="checkbox" bind:checked={shown} />
        <span>Show in the group menus</span>
      </label>
      <p class="field__help">Out of the menus, nobody can file a new agent here. Its members and its agents keep everything they have.</p>

      <div class="field">
        <span class="field__label">Directory groups</span>
        {#each current.directory as d (d.name)}
          <div class="placed">
            <span class="placed__name" class:placed__name--gone={d.gone}>{d.name}{d.gone ? " (not assigned)" : ""}</span>
            <select aria-label={`Move ${d.name} to`} disabled={busy} value={current.name}
              onchange={(e) => onPlace(d.name, e.currentTarget.value === "" ? null : e.currentTarget.value)}>
              {#each names as n (n)}<option value={n}>{n}</option>{/each}
              <option value="">No group</option>
            </select>
          </div>
        {:else}
          <p class="field__help">None. This group goes away once no agent is filed under it.</p>
        {/each}
        <span class="field__help">Moving one takes effect at once.</span>
      </div>
    </form>
  {/if}
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (editing = null)}>Cancel</button>
    <button type="submit" form="group-form" class="btn btn--primary" disabled={busy || !name.trim()}>Save</button>
  {/snippet}
</Modal>

<style>
  .state { margin: 0; color: var(--ink); font-size: 0.9rem; }
  .meta { display: block; color: var(--muted); font-size: 0.8rem; }
  .rule { display: grid; gap: var(--space-xs); margin-bottom: var(--space-lg); }
  .rule .panel__subheading { margin-bottom: 0; }
  .rule__lead { margin: 0; color: var(--ink); font-size: 0.9rem; }
  .rule__row { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-md); }
  .rule__field { display: inline-flex; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; }
  .rule__input { width: 3.5rem; text-align: center; }
  .rule__sample { color: var(--ink); font-size: 0.85rem; font-family: var(--font-mono, monospace); }
  .option { display: flex; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; }
  .note { display: block; color: var(--muted); font-size: 0.8rem; }
  .note--warn { color: var(--warn); }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .chip--gone { color: var(--muted); border-style: dashed; }
  .placed { display: flex; align-items: center; justify-content: space-between; gap: var(--space-sm); padding: 2px 0; }
  .placed__name { color: var(--ink); font-size: 0.85rem; overflow-wrap: anywhere; }
  .placed__name--gone { color: var(--muted); }
</style>
