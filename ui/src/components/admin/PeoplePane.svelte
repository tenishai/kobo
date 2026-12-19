<script lang="ts">
  // Who runs the room and who can see it, plus the real group-request queue.
  // The four lists are edited here and kept by the room: Edit turns each
  // list into a box that takes names, and Save sends all four together. The
  // room refuses a save that would take the person saving out of its admins,
  // and says so in the line under the table.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import TokenPicker from "../TokenPicker.svelte";
  import type { AdminPeopleLists } from "../../lib/api";
  import { when } from "../../lib/time";
  import { toast } from "../../lib/toast.svelte";
  import { adminPeopleQuery, decideGroupRequestMutation, groupRequestsQuery, groupsQuery, saveAdminPeopleMutation } from "../../lib/queries";

  const queryClient = useQueryClient();
  const people = createQuery(() => (adminPeopleQuery()));
  const requests = createQuery(() => (groupRequestsQuery(true)));
  const decide = createMutation(() => (decideGroupRequestMutation(queryClient)));
  const save = createMutation(() => (saveAdminPeopleMutation(queryClient)));
  // An admin group has to be one of the room's groups, so the box offers them.
  const roomGroups = createQuery(() => (groupsQuery()));
  const roomGroupNames = $derived((roomGroups.data ?? []).map((g) => g.name).filter((name) => name !== "shared"));

  type Key = keyof AdminPeopleLists;
  const ROWS: { key: Key; label: string; desc: string; email: boolean }[] = [
    { key: "admin_groups", label: "Admins", desc: "Groups whose members run the room: every agent, every setting, this panel.", email: false },
    { key: "operators", label: "Operators", desc: "Named people with the same standing, with or without a group. Keep one as break-glass.", email: true },
    { key: "reader_groups", label: "Readers", desc: "Groups that see every agent and change none.", email: false },
    { key: "slack_operators", label: "Slack operators", desc: "People who may finish an agent's Slack setup.", email: true },
  ];

  // The same two rules the room checks on save.
  function email(raw: string): string | null {
    const value = raw.trim().toLowerCase();
    return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value) ? value : null;
  }
  function group(raw: string): string | null {
    const value = raw.trim();
    return value && !/\s/.test(value) && value.length <= 254 ? value : null;
  }

  let draft = $state<AdminPeopleLists | null>(null);
  let waiting = $state<Record<string, boolean>>({});
  let refusal = $state("");
  const blocked = $derived(Object.values(waiting).some(Boolean));

  function edit(): void {
    const now = people.data;
    if (!now) return;
    draft = {
      admin_groups: [...now.admin_groups],
      operators: [...now.operators],
      reader_groups: [...now.reader_groups],
      slack_operators: [...now.slack_operators],
    };
    waiting = {};
    refusal = "";
  }

  function cancel(): void {
    draft = null;
    refusal = "";
  }

  function onSave(): void {
    if (!draft || blocked) return;
    refusal = "";
    save.mutate(draft, {
      onSuccess: () => {
        draft = null;
        toast.success("People saved", "The change is in use now.");
      },
      onError: (error: Error) => {
        refusal = error.message || "Could not save. Try again in a moment.";
      },
    });
  }

  const pending = $derived((requests.data ?? []).filter((r) => r.status === "pending"));

  function onDecide(id: number, action: "done" | "declined"): void {
    decide.mutate(
      { id, action },
      {
        onSuccess: () =>
          toast.success(action === "done" ? "Group added" : "Request declined", action === "done" ? "The requester can file their agent there now." : undefined),
        onError: () => toast.error("Could not decide that request", "Try again in a moment."),
      },
    );
  }
</script>

<section class="panel page" aria-labelledby="people-heading">
  <div class="page__header">
    <h2 id="people-heading" class="page__title">People</h2>
    <p class="page__lead">Who runs the room, who can see it, and who is asking for a group.</p>
  </div>

  {#if people.isPending}
    <p class="panel__note">Reading who is who…</p>
  {:else if people.isError}
    <p class="panel__note">Could not read the room's people just now.</p>
  {:else}
    {#if people.data?.sign_in === false}
      <p class="panel__note" role="note">
        This room has no sign-in, so everyone who can open it runs it{people.data.home_person ? `, as ${people.data.home_person}` : ""}.
        The lists below start to count once sign-in is turned on.
      </p>
    {/if}
    <div class="table-card"><table class="panel__table">
      <thead><tr><th>Who</th><th>Can</th><th>Set to</th></tr></thead>
      <tbody>
        {#each ROWS as r (r.key)}
          <tr>
            <td><span class="who">{r.label}</span></td>
            <td class="quiet">{r.desc}</td>
            <td>
              {#if draft}
                <TokenPicker
                  id={`people-${r.key}`}
                  label={r.label}
                  bind:values={draft[r.key]}
                  onpending={(invalid) => (waiting = { ...waiting, [r.key]: invalid })}
                  normalize={r.email ? email : group}
                  placeholder={r.email ? "name@example.com" : "Group name"}
                  invalid={r.email ? "Type a full email address." : "A group name has no spaces."}
                  suggestions={r.key === "admin_groups" ? roomGroupNames : []}
                  disabled={save.isPending}
                />
              {:else}
                {#each people.data?.[r.key] ?? [] as v (v)}<span class="chip">{v}</span>{:else}<span class="quiet">none</span>{/each}
              {/if}
            </td>
          </tr>
        {/each}
      </tbody>
    </table></div>
    {#if draft}
      {#if refusal}<p class="panel__note refusal" role="alert">{refusal}</p>{/if}
      <div class="actions">
        <button type="button" class="btn btn--primary" disabled={save.isPending || blocked} onclick={onSave}>Save</button>
        <button type="button" class="btn btn--quiet" disabled={save.isPending} onclick={cancel}>Cancel</button>
      </div>
      <p class="page__foot">Type a name and press Enter. Keep yourself as an operator, or keep an admin group you are in.</p>
    {:else}
      <div class="actions">
        <button type="button" class="btn" onclick={edit}>Edit</button>
      </div>
      <p class="page__foot">
        {people.data?.kept ? "The room keeps these lists. A change is in use as soon as it is saved." : "These lists come from the room's settings file. Once you save them here, the room keeps them."}
      </p>
    {/if}
  {/if}

  <h3 class="panel__subheading">Group requests</h3>
  {#if requests.isPending}
    <p class="panel__note">Reading the queue…</p>
  {:else if pending.length === 0}
    <p class="panel__empty">No requests waiting.</p>
  {:else}
    <div class="table-card"><table class="panel__table">
      <thead><tr><th>Group</th><th>Requested by</th><th>When</th><th class="panel__cell--right"></th></tr></thead>
      <tbody>
        {#each pending as g (g.id)}
          <tr>
            <td><span class="panel__name">{g.group_name}</span>{#if g.note} <span class="row__desc">{g.note}</span>{/if}</td>
            <td>{g.requested_by ?? "unknown"}</td>
            <td>{when(g.created_at)}</td>
            <td class="panel__cell--right">
              <button type="button" class="btn btn--quiet" disabled={decide.isPending} onclick={() => onDecide(g.id, "done")}>Added</button>
              <button type="button" class="btn btn--quiet" disabled={decide.isPending} onclick={() => onDecide(g.id, "declined")}>Decline</button>
            </td>
          </tr>
        {/each}
      </tbody>
    </table></div>
    <p class="panel__note">Press Added once the group is on the Groups page; the requester is told.</p>
  {/if}
</section>

<style>
  .who { font-weight: 600; }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  .actions { display: flex; gap: 0.5rem; margin-top: 0.75rem; }
  .refusal { color: var(--danger); }
</style>
