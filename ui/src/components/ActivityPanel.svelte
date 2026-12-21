<script lang="ts">
  // What the agent did that the room can see: every message it was sent or
  // sent a colleague through the switchboard, every call a lane admitted and
  // every refusal, newest first, read live. A summary
  // first, then the rows grouped by day (the newest day open, older ones
  // folded), an errors-only switch, and 25 rows at a time (#300). Rows are
  // newest first whatever the gateway returned, and a row opens on click to
  // show the whole call: its arguments wrapped, and what happened (#308).
  // A call says the connection it ran on where the record names one, and how
  // it ended in the server's words (`detail`): nothing here words an outcome.
  import { createQuery } from "@tanstack/svelte-query";
  import type { AgentActivityRow } from "../lib/api";
  import { activityQuery, agentLeasesQuery, whoamiQuery } from "../lib/queries";
  import { when as whenIso } from "../lib/time";

  let { agentName }: { agentName: string } = $props();

  let days = $state(7);
  let handler = $state("all");
  let problemsOnly = $state(false);
  const activity = createQuery(() => (activityQuery(agentName, days)));
  // Credentials the agent borrowed from the room's permission service, when
  // the room has one: one row per lease, with the task the agent named.
  const leases = createQuery(() => (agentLeasesQuery(agentName, days)));
  // The room's own audit log, filtered to this agent (issue #316): a link
  // for the people who can open the admin panel, same test the account
  // menu uses to show the panel at all.
  const whoami = createQuery(() => (whoamiQuery()));
  const canAudit = $derived(Boolean(whoami.data?.operator && whoami.data?.admin_panel));

  const all = $derived(activity.data?.rows ?? []);
  const handlers = $derived(Array.from(new Set(all.map((r) => r.handler).filter(Boolean))).sort());
  const rows = $derived(
    all
      .filter((r) => (handler === "all" || r.handler === handler) && (!problemsOnly || r.outcome !== "ok"))
      .sort((a, b) => (b.ts ?? -Infinity) - (a.ts ?? -Infinity)),
  );
  const denied = $derived(rows.filter((r) => r.outcome === "denied").length);
  const errors = $derived(rows.filter((r) => r.outcome === "error").length);
  const toolsUsed = $derived(new Set(rows.map((r) => r.tool || r.handler)).size);

  const PAGE = 25;
  type Day = { key: string; label: string; rows: AgentActivityRow[]; denied: number; errors: number };
  function dayKey(ts: number | null): string {
    if (!ts) return "unknown";
    const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
  }
  function dayLabel(ts: number | null): string {
    if (!ts) return "No time";
    const d = new Date(ts * 1000);
    const today = new Date();
    const yesterday = new Date(today.getTime() - 86_400_000);
    const same = (a: Date, b: Date) => a.toDateString() === b.toDateString();
    if (same(d, today)) return "Today";
    if (same(d, yesterday)) return "Yesterday";
    return d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
  }
  const daysGrouped = $derived.by((): Day[] => {
    const out: Day[] = [];
    for (const r of rows) {
      const key = dayKey(r.ts);
      let day = out[out.length - 1];
      if (!day || day.key !== key) {
        day = { key, label: dayLabel(r.ts), rows: [], denied: 0, errors: 0 };
        out.push(day);
      }
      day.rows.push(r);
      if (r.outcome === "denied") day.denied += 1;
      if (r.outcome === "error") day.errors += 1;
    }
    return out;
  });
  // Open days and how many rows each shows. The newest day starts open; a
  // day with a refusal or an error starts open too, since that is what a
  // reader came for.
  let open = $state<Record<string, boolean>>({});
  let shown = $state<Record<string, number>>({});
  function isOpen(day: Day, index: number): boolean {
    return open[day.key] ?? (index === 0 || day.denied + day.errors > 0);
  }
  function visible(day: Day): AgentActivityRow[] {
    return day.rows.slice(0, shown[day.key] ?? PAGE);
  }
  // Rows opened to read the whole call, keyed by day and position.
  let openRows = $state<Record<string, boolean>>({});
  function rowKey(day: Day, i: number): string {
    return `${day.key}/${i}`;
  }
  function toggleRow(key: string): void {
    openRows = { ...openRows, [key]: !openRows[key] };
  }

  function when(ts: number | null): string {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  }
  const TONE: Record<string, "on" | "warn" | "fail"> = { ok: "on", error: "warn", denied: "fail" };
  // Said in place of the arguments of a call whose record keeps none.
  const NOT_KEPT = "Arguments are not recorded for this call.";
</script>

<section class="panel" aria-labelledby="activity-heading">
  <div class="activity__header">
    <h2 id="activity-heading" class="panel__heading">Activity</h2>
    {#if canAudit}
      <a class="activity__audit" href={`#/admin/audit?agent=${encodeURIComponent(agentName)}`}>Audit log for this agent</a>
    {/if}
  </div>
  <p class="panel__lead">
    Every message this agent was sent in the room or by another agent, every call it made
    through the tool gateway, and every one it was refused. Messages in Slack and the tools
    built into the agent are not listed yet. Cloud calls also appear in the account's own
    audit trail under the agent's name.
  </p>

  {#if activity.isPending}
    <p class="panel__note">Reading the gateway…</p>
  {:else if activity.isError}
    <p class="panel__note">Could not read the gateway just now.</p>
  {:else if !activity.data?.available}
    <p class="panel__note">{activity.data?.note}</p>
  {:else}
    {#if activity.data.note}<p class="panel__note">Part of this list is missing: {activity.data.note}.</p>{/if}
    <div class="toolbar">
      <label class="pick"><span>Last</span>
        <select bind:value={days}><option value={1}>day</option><option value={7}>7 days</option><option value={30}>30 days</option></select>
      </label>
      <label class="pick"><span>Tool</span>
        <select bind:value={handler}><option value="all">all</option>{#each handlers as h (h)}<option value={h}>{h}</option>{/each}</select>
      </label>
      <label class="pick pick--switch">
        <input type="checkbox" bind:checked={problemsOnly} />
        <span>Problems only</span>
      </label>
    </div>

    <dl class="summary">
      <div><dt>Entries</dt><dd>{rows.length}</dd></div>
      <div><dt>Refused</dt><dd class:bad={denied > 0}>{denied}</dd></div>
      <div><dt>Errors</dt><dd class:warn={errors > 0}>{errors}</dd></div>
      <div><dt>Tools used</dt><dd>{toolsUsed}</dd></div>
    </dl>

    {#if rows.length === 0}
      <p class="panel__empty">{problemsOnly ? "No refusals or errors in this window." : "Nothing in this window."}</p>
    {:else}
      {#each daysGrouped as day, index (day.key)}
        <section class="day">
          <button
            type="button"
            class="day__head"
            aria-expanded={isOpen(day, index)}
            onclick={() => (open = { ...open, [day.key]: !isOpen(day, index) })}
          >
            <span class="day__chev" aria-hidden="true">{isOpen(day, index) ? "▾" : "▸"}</span>
            <span class="day__label">{day.label}</span>
            <span class="day__counts">
              {day.rows.length} entr{day.rows.length === 1 ? "y" : "ies"}
              {#if day.denied}<span class="bad">, {day.denied} refused</span>{/if}
              {#if day.errors}<span class="warn">, {day.errors} error{day.errors === 1 ? "" : "s"}</span>{/if}
            </span>
          </button>
          {#if isOpen(day, index)}
            <div class="table-card"><table class="panel__table">
              <thead><tr><th>When</th><th>What</th><th>Outcome</th><th class="num">ms</th><th>Arguments</th></tr></thead>
              <tbody>
                {#each visible(day) as r, i (i)}
                  {@const key = rowKey(day, i)}
                  {@const isOpenRow = !!openRows[key]}
                  <!-- The first cell's button carries the keyboard and screen-reader
                       path; the click on the rest of the row is the same toggle. -->
                  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
                  <tr class="row" class:row--problem={r.outcome !== "ok"} class:row--open={isOpenRow} onclick={() => toggleRow(key)}>
                    <td class="quiet nowrap">
                      <button type="button" class="row__toggle" aria-expanded={isOpenRow} onclick={(e) => { e.stopPropagation(); toggleRow(key); }}>
                        <span class="row__chev" aria-hidden="true">{isOpenRow ? "▾" : "▸"}</span>{when(r.ts)}
                      </button>
                    </td>
                    <td>
                      <span class="tool">{r.tool || r.handler}</span>
                      {#if r.connection}<span class="quiet detail">on {r.connection}</span>{/if}
                    </td>
                    <td>
                      <span class="status status--{TONE[r.outcome] ?? "warn"}" title={r.detail}><span class="status__dot" aria-hidden="true"></span>{r.outcome}</span>
                      {#if r.detail && !isOpenRow}<span class="quiet detail">{r.detail}</span>{/if}
                    </td>
                    <td class="num quiet">{r.ms ?? ""}</td>
                    <td><code class="args" class:args--open={isOpenRow} title={isOpenRow ? "" : r.args}>{r.args}</code></td>
                  </tr>
                  {#if isOpenRow}
                    <tr class="row--details" class:row--problem={r.outcome !== "ok"}>
                      <td colspan="5">
                        {#if r.handler !== "messages"}
                          <pre class="args-full">{r.args || (r.args_kept === false ? NOT_KEPT : "(no arguments)")}</pre>
                        {/if}
                        {#if r.detail}<p class="detail-full">{r.detail}</p>{/if}
                      </td>
                    </tr>
                  {/if}
                {/each}
              </tbody>
            </table></div>
            {#if day.rows.length > visible(day).length}
              <button
                type="button"
                class="btn btn--quiet day__more"
                onclick={() => (shown = { ...shown, [day.key]: (shown[day.key] ?? PAGE) + PAGE })}
              >
                Show {Math.min(PAGE, day.rows.length - visible(day).length)} more of {day.rows.length}
              </button>
            {/if}
          {/if}
        </section>
      {/each}
    {/if}
  {/if}

  {#if leases.data?.available}
    <h3 class="panel__subheading">Borrowed credentials</h3>
    <p class="panel__note">
      Each row is one hour of access the agent borrowed for a task, scoped to the permissions it
      holds. The vendor's own audit trail names the agent in the session.
    </p>
    {#if (leases.data.leases ?? []).length === 0}
      <p class="panel__empty">No credentials borrowed in this window.</p>
    {:else}
      <div class="table-card"><table class="panel__table">
        <thead><tr><th>Issued</th><th>Account</th><th>Permissions</th><th>Task</th><th>Until</th></tr></thead>
        <tbody>
          {#each leases.data.leases as l (l.id)}
            <tr>
              <td class="quiet nowrap">{whenIso(l.issued_at)}</td>
              <td><span class="tool">{l.integration}</span></td>
              <td class="quiet">{l.permissions.join(", ")}</td>
              <td class="quiet">{l.task ?? ""}</td>
              <td class="quiet nowrap">{whenIso(l.expires_at)}</td>
            </tr>
          {/each}
        </tbody>
      </table></div>
    {/if}
  {/if}
</section>

<style>
  .toolbar { display: flex; align-items: center; gap: var(--space-md); margin: 0 0 var(--space-sm); flex-wrap: wrap; }
  .pick { display: inline-flex; align-items: center; gap: var(--space-xs); color: var(--muted); font-size: 0.9rem; }
  .pick select { font: inherit; }
  .pick--switch { margin-left: auto; cursor: pointer; }
  .summary {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: var(--space-sm);
    margin: 0 0 var(--space-md);
  }
  .summary div { padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); }
  .summary dt { margin: 0; color: var(--muted); font-size: 0.8rem; }
  .summary dd { margin: 0; color: var(--ink); font-size: 1.25rem; font-weight: 600; }
  .bad { color: var(--fail); }
  .warn { color: var(--warn, var(--ink)); }
  .day { margin: 0 0 var(--space-sm); }
  .day__head {
    display: flex;
    align-items: center;
    gap: var(--space-xs);
    width: 100%;
    padding: var(--space-xs) 0;
    border: 0;
    background: none;
    color: var(--ink);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .day__chev { width: 1rem; color: var(--muted); }
  .day__label { font-weight: 600; }
  .day__counts { margin-left: auto; color: var(--muted); font-size: 0.85rem; }
  .day__more { margin-top: var(--space-xs); }
  .table-card { overflow-x: auto; }
  .row { cursor: pointer; }
  .row--problem td { background: color-mix(in srgb, var(--fail) 6%, transparent); }
  .row__toggle {
    display: inline-flex;
    align-items: center;
    gap: var(--space-xs);
    padding: 0;
    border: 0;
    background: none;
    color: inherit;
    font: inherit;
    cursor: pointer;
  }
  .row__chev { width: 0.9rem; color: var(--muted); }
  .row--details td { padding-top: 0; }
  .tool { font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600; }
  .args { display: block; max-width: 28rem; overflow: hidden; color: var(--muted); font-size: 0.78rem; text-overflow: ellipsis; white-space: nowrap; }
  .args--open { max-width: none; white-space: normal; overflow-wrap: anywhere; }
  .args-full {
    margin: 0;
    padding: var(--space-sm) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--bg);
    color: var(--ink);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .detail-full { margin: var(--space-xs) 0 0; color: var(--ink); font-size: 0.9rem; }
  .detail { display: block; font-size: 0.78rem; }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  .nowrap { white-space: nowrap; }
  .num { text-align: right; }

  .activity__header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-sm);
    flex-wrap: wrap;
  }

  .activity__audit {
    font-size: 0.85rem;
    white-space: nowrap;
  }
</style>
