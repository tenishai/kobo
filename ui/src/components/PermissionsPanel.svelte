<script lang="ts">
  // What this agent can reach (the Access tab, issue #365; opened on the
  // vendors by issue #368; compacted by issue #382). One row per vendor the
  // room is connected to (VendorRow), closed by default: the logo, the name,
  // one line that says where things stand ("2 granted, 1 pending review",
  // "Nothing granted yet", or the last failed attempt with its reason) and the
  // one action. A row opens on click, one at a time, to show what the agent
  // holds there (each grant with its tier, expiry, who granted it and
  // Revoke), what is waiting for review, and the picker to ask for more.
  // The picker walks the way access is granted: for a cloud the account,
  // project or subscription, then a searchable list of permissions. One
  // Confirm sends the request to the room's reviewers (Admin > Review).
  // Approved permissions are grants the agent borrows an hour of access
  // against; the decisions are the reviewers', never this page's.
  //
  // Rows with something held, waiting or failed sort first; Slack (its own
  // component, the one vendor connected per agent) is always last. The row
  // last opened stays open for the session, and `?vendor=<id>` on the hash
  // opens a row from a link (the Slack install lands with `?vendor=slack`).
  //
  // When the room sends a connection's `read` and `write` blocks (it does
  // when the permission service has levels), the permissions step for that
  // connection is AccessLevels: a Read access block (None, Full read access,
  // Selected areas) and a Write access block, with one button that says what
  // it will request and remove. A connection with no blocks, from a
  // permission service without levels, keeps the searchable list below,
  // unchanged.
  //
  // Write access that is held for exactly what it is for is not a row to
  // tick. Under each vendor, "Approved changes" lists what the agent holds
  // that way, one line each in the permission service's own words, with who
  // approved it, when, how long it lasts and Revoke; a request still with
  // the reviewers reads "Waiting for review". A write permission granted
  // whole before changes were asked for this way is listed there too. The
  // room sends both lists on each connection (`approved_changes`,
  // `pending_changes`); nothing is asked for from this page, and one
  // sentence says where it is.
  //
  // GitHub is the one vendor with a step of its own. An agent reaches
  // GitHub through its own repository set (one set per agent, written here
  // and replaced here), so opening GitHub lists repositories first; Save
  // writes the set, and only then does the level (Read, Review pull
  // requests, Open pull requests) get picked. The request targets the set,
  // never the room's connection. The list never draws every repository the
  // room can see: the ones already picked come first, then the best matches
  // for what was typed, the way the connect-a-repo field works.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { permissionName } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount, type AccessFailure, type AccessFlag, type AccessGrant, type AccessPermission, type AccessRequest, type AccessVendor, type ApprovedChange, type GithubRepository, type PendingChange } from "../lib/api";
  import { agentAccessQuery, githubRepositoriesQuery, putGithubRepositoriesMutation, requestAgentAccessMutation, revokeAgentAccessMutation, whoamiQuery } from "../lib/queries";
  import { clearHashQuery, formatHash, hashQuery } from "../lib/router.svelte";
  import { serverDate, whenDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";
  import AccessLevels from "./AccessLevels.svelte";
  import SlackVendor from "./SlackVendor.svelte";
  import VendorRow, { type Tone } from "./VendorRow.svelte";

  let { agentName, frozen = false }: { agentName: string; frozen?: boolean } = $props();

  const GITHUB = "github";
  /** Asking another agent is a permission too, but it is shown under the
   * Harness's Agent to agent section, where the pair it makes lives; the
   * tables here leave it out. */
  const ASK_PERMISSION = "a2a_ask";
  /** A request of this kind is an owner's pick on a repository set the agent
   * already holds a level on: it adds repositories, it asks for no level. */
  const REPOSITORIES = "repositories";
  /** A request of this kind is for write access, for exactly what it is for.
   * It is listed under Approved changes, never in the table of permissions. */
  const SCOPED = "scoped";
  /** The guide section that says how a person's assistant connects. */
  const ASSISTANT_SECTION = "from-your-own-assistant";
  /** How many repository matches the picker draws at once. */
  const REPO_SHOWN = 40;
  /** The two rows that are not permission vendors. */
  const SLACK = "slack";
  const ELSEWHERE = "elsewhere";
  /** How long a failure's reason may run on the row; the full text is on hover. */
  const REASON_MAX = 140;

  const queryClient = useQueryClient();
  // agentName is read once: AgentDetail remounts the tab's panels on a
  // route change (`{#key route.name}`), like every other panel here.
  const access = createQuery(() => (agentAccessQuery(agentName)));
  const ask = createMutation(() => (requestAgentAccessMutation(queryClient, agentName)));
  const revoke = createMutation(() => (revokeAgentAccessMutation(queryClient, agentName)));
  // Read only when the empty state is drawn, to know whether its word
  // Integrations may link into the admin panel; the normal view reads the
  // access route and nothing else.
  const whoami = createQuery(() => ({ ...whoamiQuery(), enabled: access.isSuccess && (access.data?.vendors ?? []).every((v) => !v.connected) }));
  const canOpenAdmin = $derived(Boolean(whoami.data?.operator && whoami.data?.admin_panel));

  // --- Which row is open ------------------------------------------------------
  // One at a time. A link's `?vendor=<id>` wins (read once, then dropped from
  // the hash so a reload does not replay it; the Slack install also carries
  // `slack=failed`, which is the Slack row's to show), then the row last
  // opened in this session, else none. The remembered row is a convenience
  // only: with no storage the tab opens closed.
  const arrival = typeof window !== "undefined" ? hashQuery(window.location.hash) : {};
  const installFailed = arrival.slack === "failed";
  const arrivedAt = arrival.vendor ?? (installFailed ? SLACK : null);
  const rememberKey = () => `kobo.access.open:${agentName}`;
  function remembered(): string | null {
    try {
      return sessionStorage.getItem(rememberKey());
    } catch {
      return null;
    }
  }
  function remember(id: string | null): void {
    try {
      if (id) sessionStorage.setItem(rememberKey(), id);
      else sessionStorage.removeItem(rememberKey());
    } catch {
      // nothing to remember into
    }
  }
  /** The row the tab should open once the vendors are known. */
  let wanted: string | null = arrivedAt ?? remembered();
  /** The row brought into view and lit for a moment, from a link. */
  let lit = $state<string | null>(arrivedAt);
  $effect(() => {
    if (!arrivedAt) return;
    clearHashQuery();
    const timer = setTimeout(() => (lit = null), 2500);
    return () => clearTimeout(timer);
  });

  // Where the picker is: nothing (every row shut), a vendor (its accounts,
  // or for GitHub its repositories), or an account (its permissions).
  // Explicit state, so ticking a box changes nothing here. `openId` is the
  // open row, a permission vendor's id, "slack" or "elsewhere".
  let openId = $state<string | null>(null);
  let accountId = $state<string | null>(null);
  let query = $state("");
  let picked = $state<string[]>([]);
  let note = $state("");
  // Google Workspace: the agent's own Google address, copied to share a file with.
  let addressCopied = $state(false);
  async function copyAddress(address: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(address);
      addressCopied = true;
      setTimeout(() => (addressCopied = false), 1500);
    } catch {
      addressCopied = false;
    }
  }

  const grants = $derived((access.data?.grants ?? []).filter((g) => g.permission !== ASK_PERMISSION));
  const pending = $derived(
    (access.data?.pending ?? []).filter((r) => (r.permissions ?? []).some((p) => p !== ASK_PERMISSION)),
  );
  // The vendors the ROOM is connected to, nothing else (issue #371): an owner
  // can do nothing with an unconnected vendor, so it is not listed. As admins
  // connect more under Integrations, more appear here.
  const vendors = $derived((access.data?.vendors ?? []).filter((v) => v.connected));
  const vendor = $derived(vendors.find((v) => v.id === openId) ?? null);
  // Who may remove a permission the agent holds: whoever may ask, on a
  // room that says so; a room admin on an older one.
  const canRevoke = $derived(Boolean(access.data?.can_revoke ?? access.data?.can_decide));
  const account = $derived(vendor?.accounts.find((a) => a.id === accountId) ?? null);
  const isGithub = $derived(vendor?.id === GITHUB);
  /** GitHub's one account: the agent's repository set, or the placeholder
   * before one is saved. */
  const githubAccount = $derived(isGithub ? (vendor?.accounts[0] ?? null) : null);

  const held = $derived(new Set(grants.filter((g) => g.state !== "expired").map((g) => `${g.integration}:${g.permission}`)));
  // A repository pick names the levels already held on the set; it asks for none.
  const waiting = $derived(
    new Set(pending.filter((r) => r.kind !== REPOSITORIES).flatMap((r) => (r.permissions ?? []).map((p) => `${r.integration}:${p}`))),
  );

  /** Every permission's label, across vendors, for the tables. */
  const labels = $derived.by(() => {
    const map = new Map<string, string>();
    for (const v of vendors) {
      for (const g of v.groups) {
        for (const p of g.permissions) {
          // The `all` level goes by the page's own words wherever it is named.
          if (p.label || p.level === "all") map.set(p.name, permissionName(p));
        }
      }
    }
    return map;
  });
  /** Every account by id, so a row can name it and, for a GitHub set, list
   * its repositories. */
  const accounts = $derived.by(() => {
    const map = new Map<string, AccessAccount>();
    for (const v of vendors) {
      for (const a of v.accounts) map.set(a.id, a);
    }
    return map;
  });
  /** Which vendor an account (a grant's or a request's `integration`)
   * belongs to. A vendor's own id counts too: a service vendor's one
   * connection is often named by it. */
  const vendorOf = $derived.by(() => {
    const map = new Map<string, string>();
    for (const v of vendors) {
      map.set(v.id, v.id);
      for (const a of v.accounts) map.set(a.id, v.id);
    }
    return map;
  });

  function grantsAt(v: AccessVendor): AccessGrant[] {
    return grants.filter((g) => vendorOf.get(g.integration) === v.id);
  }
  function pendingAt(v: AccessVendor): AccessRequest[] {
    return pending.filter((r) => vendorOf.get(r.integration) === v.id);
  }
  /** The waiting rows a vendor's table draws: every request but the ones for
   * write access, which Approved changes lists. */
  function tablePending(v: AccessVendor): AccessRequest[] {
    return pendingAt(v).filter((r) => r.kind !== SCOPED);
  }
  /** The grants the Read access block counts in one line for someone who can
   * ask: the read permissions no longer offered. */
  function foldedRead(v: AccessVendor, canAsk: boolean): Set<number> {
    return new Set(canAsk ? v.accounts.flatMap((a) => (a.read?.individual ?? []).map((i) => i.grant_id)) : []);
  }
  /** The held rows a vendor's table draws. For someone who can ask, the
   * permissions no longer offered are left to the Read access block, which
   * counts them in one line; a reader has no picker and sees every row.
   * What Approved changes lists is never a row here. */
  function tableGrants(v: AccessVendor, canAsk: boolean): AccessGrant[] {
    const elsewhere = new Set([...foldedRead(v, canAsk), ...changesAt(v).approved.map((c) => c.grant_id)]);
    const rows = grantsAt(v);
    return elsewhere.size > 0 ? rows.filter((g) => !elsewhere.has(g.id)) : rows;
  }

  // --- Approved changes -------------------------------------------------------
  type Approved = ApprovedChange & { where: string };
  type Waiting = PendingChange & { where: string };
  /** A vendor's changes, each with the connection it is on. */
  function changesAt(v: AccessVendor): { approved: Approved[]; pending: Waiting[] } {
    return {
      approved: v.accounts.flatMap((a) => (a.approved_changes ?? []).map((c) => ({ ...c, where: a.name }))),
      pending: v.accounts.flatMap((a) => (a.pending_changes ?? []).map((c) => ({ ...c, where: a.name }))),
    };
  }
  /** Whether write access is asked for at this vendor one change at a time:
   * its catalogue carries such a change, or the agent already holds one. */
  function takesChanges(v: AccessVendor): boolean {
    const held = changesAt(v);
    return held.approved.length > 0 || held.pending.length > 0 || v.groups.some((g) => g.permissions.some((p) => p.shape));
  }
  /** What is wider than suggested, in a few words: the part of each flag's
   * sentence in front of its colon. */
  function wider(flags: AccessFlag[]): string {
    const words = flags.map((f) => f.sentence.split(":")[0].trim()).filter(Boolean);
    return words.length > 0 ? ` Wider than suggested: ${words.join("; ")}.` : "";
  }
  function approvedLine(c: Approved): string {
    const by = c.approved_by ? `Approved by ${c.approved_by}` : "Approved";
    const on = c.approved_at ? `, ${whenDate(c.approved_at)}` : "";
    const ends = c.expires_at ? `Ends ${whenDate(c.expires_at)}` : "No end date";
    return `${by}${on}. ${ends}.${wider(c.flags)}`;
  }
  function waitingLine(c: Waiting): string {
    const by = c.requested_by ? ` Asked by ${c.requested_by}${c.requested_at ? `, ${whenDate(c.requested_at)}` : ""}.` : "";
    const term = c.days ? `${c.days} day${c.days === 1 ? "" : "s"}` : "No end date";
    return `Waiting for review.${by} ${term}.${wider(c.flags)}`;
  }
  function revokeChange(c: Approved): void {
    revoke.mutate(c.grant_id, {
      onSuccess: () => toast.success("Revoked", `${agentName} no longer holds this on ${c.where}; open sessions end within the hour.`),
      onError: (err: unknown) => toast.error("Could not revoke", errorMessage(err, "Try again.")),
    });
  }
  /** Grants and requests naming an account no vendor claims any more: shown
   * at the end rather than lost. */
  const strayGrants = $derived(grants.filter((g) => !vendorOf.has(g.integration)));
  const strayPending = $derived(pending.filter((r) => !vendorOf.has(r.integration)));

  function heldAt(accountIdOrVendor: string): number {
    return grants.filter((g) => g.state !== "expired" && g.integration === accountIdOrVendor).length;
  }
  function openVendor(v: AccessVendor): void {
    openId = v.id;
    query = "";
    picked = [];
    repoDraft = null;
    everyDraft = null;
    repoError = null;
    repoSaved = false;
    // A service vendor is one connection: go straight to its permissions.
    // GitHub stops at its repositories first.
    accountId = v.kind === "service" && v.accounts.length === 1 && v.id !== GITHUB ? v.accounts[0].id : null;
  }
  function toggleVendor(v: AccessVendor): void {
    if (openId === v.id) {
      closePicker();
    } else {
      openVendor(v);
    }
  }
  /** Open or shut one of the rows that are not permission vendors. */
  function setOpen(id: string, open: boolean): void {
    if (open) {
      closePicker();
      openId = id;
    } else if (openId === id) {
      openId = null;
    }
  }
  // The remembered row, once the vendors are known; a vendor the room no
  // longer lists is simply not opened.
  $effect(() => {
    if (!wanted || !access.data) return;
    const id = wanted;
    wanted = null;
    const v = vendors.find((x) => x.id === id);
    if (v) openVendor(v);
    else if (id === SLACK || id === ELSEWHERE) openId = id;
  });
  $effect(() => {
    remember(openId);
  });
  function openAccount(a: AccessAccount): void {
    if (!a.connected) return;
    accountId = a.id;
    query = "";
    picked = [];
  }
  function back(): void {
    if (accountId !== null && (vendor?.kind !== "service" || isGithub || (vendor?.accounts.length ?? 0) > 1)) {
      accountId = null;
    } else {
      accountId = null;
      openId = null;
    }
    query = "";
    picked = [];
  }
  function closePicker(): void {
    accountId = null;
    openId = null;
    picked = [];
    query = "";
    repoSaved = false;
  }

  type RowState = "held" | "waiting" | "notool" | "readonly" | "above" | "open";
  function rowState(a: AccessAccount, p: AccessPermission): RowState {
    const key = `${a.id}:${p.name}`;
    if (held.has(key)) return "held";
    if (waiting.has(key)) return "waiting";
    if (p.tool === false) return "notool";
    if (a.all_repositories && p.tier !== "read") return "readonly";
    if (!a.ceiling.includes(p.name)) return "above";
    return "open";
  }
  // One wording for a row's state on the whole tab: the same words the
  // Read access and Write access blocks use (AccessLevels).
  const NO_TOOL = "No tool uses this permission yet";
  const WHY: Record<RowState, string> = {
    held: "Granted",
    waiting: "Pending review",
    notool: NO_TOOL,
    readonly: "Requires selected repositories",
    above: "Not permitted on this connection",
    open: "",
  };
  /** A permission held or asked for before the room knew it opens nothing
   * still says so, beside its state. */
  function why(st: RowState, p: AccessPermission): string {
    return p.tool === false && (st === "held" || st === "waiting") ? `${WHY[st]}. ${NO_TOOL}` : WHY[st];
  }

  // Every row of the vendor's tree, read and write tiers alike: a row the
  // connection's ceiling does not carry, or one no tool uses yet (issue #474),
  // stays greyed with the reason.
  const matches = $derived.by(() => {
    if (!vendor) return [] as { name: string; permissions: AccessPermission[] }[];
    const q = query.trim().toLowerCase();
    return vendor.groups
      .map((g) => ({
        name: g.name,
        permissions: g.permissions.filter(
          (p) =>
            // A permission no longer offered is not a row to ask for, and neither
            // is a change that is requested for exactly what it is for.
            !p.hidden &&
            !p.shape &&
            (!q ||
              p.name.includes(q) ||
              (p.label ?? "").toLowerCase().includes(q) ||
              g.name.toLowerCase().includes(q) ||
              (p.description ?? "").toLowerCase().includes(q)),
        ),
      }))
      .filter((g) => g.permissions.length > 0);
  });
  const offeredCount = $derived(
    account && vendor ? vendor.groups.reduce((n, g) => n + g.permissions.filter((p) => p.tool !== false && account.ceiling.includes(p.name)).length, 0) : 0,
  );

  function toggle(name: string): void {
    picked = picked.includes(name) ? picked.filter((n) => n !== name) : [...picked, name];
  }

  function confirm(): void {
    if (!account || picked.length === 0) return;
    const target = account;
    const permissions = [...picked];
    ask.mutate(
      { integration: target.id, permissions, note: note.trim() || null },
      {
        onSuccess: () => {
          toast.success("Requested", `${permissions.length} permission${permissions.length === 1 ? "" : "s"} on ${target.name} wait for a reviewer.`);
          picked = [];
          note = "";
        },
        onError: (err: unknown) => toast.error("Could not request", errorMessage(err, "Try again.")),
      },
    );
  }

  function handleRevoke(g: AccessGrant): void {
    revoke.mutate(g.id, {
      onSuccess: () => toast.success("Revoked", `${agentName} no longer holds ${label(g.permission)} on ${where(g.integration)}; open sessions end within the hour.`),
      onError: (err: unknown) => toast.error("Could not revoke", errorMessage(err, "Try again.")),
    });
  }

  // --- GitHub: the repository step ------------------------------------------
  // The list is read only while the picker is on GitHub. `repoDraft` is what
  // the person has ticked; null means "whatever the room says is selected",
  // so a refetch after Save shows the saved set and an untouched list follows
  // the server.
  const repos = createQuery(() => ({ ...githubRepositoriesQuery(agentName), enabled: isGithub }));
  const saveRepos = createMutation(() => (putGithubRepositoriesMutation(queryClient, agentName)));
  let repoDraft = $state<string[] | null>(null);
  let repoError = $state<string | null>(null);
  let repoQuery = $state("");
  /** True right after a save landed, until the picker moves on or shuts:
   * the level step says the set is saved. */
  let repoSaved = $state(false);

  /** A pick on a set the agent already holds a level on, waiting for a
   * reviewer. The ticks show what was asked for: the set in force with the
   * pick applied, so unticking a waiting repository and saving takes it back. */
  const repoWaiting = $derived(repos.data?.waiting ?? null);
  /** Every repository the room's GitHub app can see, for Read alone: one box
   * instead of a list. Ticked when the set is that or a reviewer is asked for
   * it; `everyDraft` is the box as the person left it, null following the room. */
  const everyAsked = $derived(Boolean(repos.data?.all || repoWaiting?.all));
  let everyDraft = $state<boolean | null>(null);
  const repoEvery = $derived(everyDraft ?? everyAsked);
  /** The agent holds or has asked for more than Read on GitHub. Every
   * repository is for Read alone, so the box waits until that is taken back. */
  const githubBeyondRead = $derived(
    grants.some((g) => vendorOf.get(g.integration) === GITHUB && g.state !== "expired" && g.tier !== "read") ||
      pending.some(
        (r) => vendorOf.get(r.integration) === GITHUB && r.kind !== REPOSITORIES && Object.keys(r.tiers ?? {}).some((t) => t !== "read"),
      ),
  );
  const repoSelected = $derived.by(() => {
    const now = repos.data?.selected ?? [];
    if (!repoWaiting) return now;
    return [...now.filter((r) => !repoWaiting.removed.includes(r)), ...repoWaiting.added.filter((r) => !now.includes(r))];
  });
  const repoChecked = $derived(repoDraft ?? repoSelected);
  const repoChanged = $derived(
    repoEvery !== everyAsked ||
      (!repoEvery && (repoChecked.length !== repoSelected.length || repoChecked.some((r) => !repoSelected.includes(r)))),
  );
  const repoTotal = $derived(repos.data?.total ?? repos.data?.repositories.length ?? 0);
  /** The rows the picker draws: what is picked first (every one of them,
   * so each can be unticked), then the best matches for the typed query,
   * capped. A name that starts with the query ranks above one that merely
   * contains it. */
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

  function toggleRepo(fullName: string): void {
    repoError = null;
    repoDraft = repoChecked.includes(fullName) ? repoChecked.filter((r) => r !== fullName) : [...repoChecked, fullName];
  }
  function toggleEvery(): void {
    repoError = null;
    everyDraft = !repoEvery;
  }
  function saveRepositories(): void {
    if (!repoChanged || (!repoEvery && repoChecked.length === 0)) return;
    repoError = null;
    saveRepos.mutate(repoEvery ? "every" : [...repoChecked], {
      onSuccess: (res) => {
        repoDraft = null;
        everyDraft = null;
        if (res.waiting?.all) {
          toast.success("Sent for review", `Every repository waits for a reviewer. ${agentName} keeps its picked repositories until then.`);
          return;
        }
        if (res.waiting) {
          // The agent holds a level on its set, so what was added is a
          // reviewer's to allow: stay on the list, where it shows as waiting.
          const n = res.waiting.added.length;
          toast.success(
            "Sent for review",
            `${count(n, "repository waits", "repositories wait")} for a reviewer.${res.changed ? " What you removed is gone now." : ""} ${agentName} keeps the rest until then.`,
          );
          return;
        }
        repoSaved = true;
        // The set is the account the request targets: step on to the level.
        accountId = res.integration;
        picked = [];
        query = "";
        toast.success(
          "Repositories saved",
          res.all
            ? `Every repository for ${agentName}, Read only. Pick the level next.`
            : `${res.repositories.length} repositor${res.repositories.length === 1 ? "y" : "ies"} for ${agentName}. Pick the level next.`,
        );
      },
      onError: (err: unknown) => {
        repoError = errorMessage(err, "The repositories could not be saved. Try again.");
      },
    });
  }
  function chooseLevel(): void {
    if (!githubAccount?.has_repo_set) return;
    accountId = githubAccount.id;
    picked = [];
    query = "";
  }

  function expires(g: AccessGrant): string {
    if (!g.expires_at) return "standing";
    const ms = serverDate(g.expires_at).getTime() - Date.now();
    if (ms <= 0) return "expired";
    const days = Math.ceil(ms / 86_400_000);
    return days <= 1 ? "today" : `in ${days} days`;
  }
  function service(name: string): string {
    // aws_s3_read -> "s3"; datadog_monitors_read -> "monitors"
    return name.replace(/^[a-z]+_/, "").replace(/_read$/, "").replace(/_/g, " ");
  }
  /** A permission as the page names it: its label when the catalogue has
   * one, else the service part of its id. */
  function label(name: string): string {
    return labels.get(name) ?? service(name);
  }
  function permLabel(p: AccessPermission): string {
    return p.label ?? service(p.name);
  }
  /** Where a grant or request points: the account's name when the view
   * knows it, else the id as given. */
  function where(integration: string): string {
    return accounts.get(integration)?.name ?? integration;
  }
  /** The repository set behind an integration, when it is a GitHub set. */
  function repoSet(integration: string): string[] | null {
    const a = accounts.get(integration);
    return a?.has_repo_set ? a.repositories : null;
  }
  /** Whether a GitHub set is every repository, for Read alone. */
  function everyAt(integration: string): boolean {
    return Boolean(accounts.get(integration)?.all_repositories);
  }
  function count(n: number, one: string, many: string): string {
    return `${n} ${n === 1 ? one : many}`;
  }
  function requestLabels(r: AccessRequest): string {
    return (r.permissions ?? []).filter((p) => p !== ASK_PERMISSION).map(label).join(", ");
  }
  /** The highest tier a request asks for, for its chip. */
  function requestTier(r: AccessRequest): string {
    const tiers = Object.keys(r.tiers ?? {});
    for (const t of ["destroy", "mutate", "read"]) if (tiers.includes(t)) return t;
    return tiers[0] ?? "read";
  }
  /** GitHub's one line under its name is about the AGENT, not the room: how
   * many repositories it may reach. An MCP server's says that it is one. Other
   * vendors' name and mark stand alone. */
  function connectionNote(v: AccessVendor): string | null {
    // A server a room admin connected goes by its own name; the note says what it is.
    if (v.server) return "MCP server";
    if (v.id !== GITHUB) return null;
    if (v.accounts[0]?.all_repositories) return "every repository, Read only";
    return v.accounts[0]?.has_repo_set
      ? count(v.accounts[0].repositories.length, "repository", "repositories")
      : "no repositories picked yet";
  }

  // --- The row's one line -------------------------------------------------------
  /** "12 min ago", "3 hours ago": a failure is within the last day. */
  function ago(iso: string): string {
    const minutes = Math.floor((Date.now() - serverDate(iso).getTime()) / 60_000);
    if (minutes < 1) return "just now";
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    return `${hours} ${hours === 1 ? "hour" : "hours"} ago`;
  }
  /** The permission service's sentence as it came, its first sentence only
   * and no longer than the row allows; the whole text sits on hover. */
  function oneSentence(reason: string): string {
    const first = reason.trim().split(/(?<=[.!?])\s+/)[0] ?? "";
    return first.length > REASON_MAX ? `${first.slice(0, REASON_MAX - 1).trimEnd()}…` : first;
  }
  function failureLine(f: AccessFailure): string {
    const reason = oneSentence(f.reason);
    return `Last attempt failed ${ago(f.at)}${reason ? `: ${reason}` : ""}`;
  }
  type Line = { text: string; tone: Tone; title: string | null };
  function heldLine(rows: AccessGrant[], asked: AccessRequest[]): Line {
    const held = rows.filter((g) => g.state !== "expired").length;
    const parts: string[] = [];
    if (held) parts.push(`${held} granted`);
    if (asked.length) parts.push(`${asked.length} pending review`);
    return { text: parts.length ? parts.join(", ") : "Nothing granted yet", tone: "ink", title: null };
  }
  /** What the row says while closed: the last failed attempt when there is
   * one, else what is held and waiting. */
  function lineOf(v: AccessVendor): Line {
    const f = v.last_failure;
    if (f) return { text: failureLine(f), tone: "warn", title: f.reason };
    return heldLine(grantsAt(v), pendingAt(v));
  }
  /** Something to look at: held, waiting, or a failed attempt. */
  function busy(v: AccessVendor): boolean {
    return Boolean(v.last_failure) || grantsAt(v).some((g) => g.state !== "expired") || pendingAt(v).length > 0;
  }
  /** The rows in order: vendors with something first, the rest after, each
   * part in the order the room lists them. */
  const ordered = $derived([...vendors].sort((a, b) => Number(busy(b)) - Number(busy(a))));
</script>

{#snippet repoList(repositories: string[])}
  <details class="repos">
    <summary class="repos__summary" title={repositories.join("\n")}>{count(repositories.length, "repository", "repositories")}</summary>
    <ul class="repos__list">
      {#each repositories as r (r)}<li><code>{r}</code></li>{/each}
    </ul>
  </details>
{/snippet}

<!-- What the agent holds at one vendor and what is waiting there: one table,
     held rows then waiting rows, or one quiet line when there is nothing. -->
{#snippet heldTable(rows: AccessGrant[], asked: AccessRequest[], canDecide: boolean, folded: number = 0)}
  {#if rows.length === 0 && asked.length === 0}
    {#if folded > 0}
      <p class="vendor__none">{count(folded, "individual permission", "individual permissions")} granted, listed under Read access.</p>
    {:else}
      <p class="vendor__none">Nothing granted yet.</p>
    {/if}
  {:else}
    <table class="panel__table vendor__table">
      <thead><tr><th scope="col">Permission</th><th scope="col">Where</th><th scope="col">Tier</th><th scope="col">Expires</th><th scope="col">Granted by</th><th scope="col" class="panel__cell--right"><span class="panel__sr">Revoke</span></th></tr></thead>
      <tbody>
        {#each rows as g (g.id)}
          {@const set = repoSet(g.integration)}
          <tr class:quiet={g.state === "expired"}>
            <td><span class="perm" class:perm--named={labels.has(g.permission)} title={g.permission}>{label(g.permission)}</span></td>
            <td>
              {where(g.integration)}
              {#if everyAt(g.integration)}<span class="quiet repos__every">every repository</span>{:else if set}{@render repoList(set)}{/if}
            </td>
            <td><span class="tier tier--{g.tier}">{g.tier}</span></td>
            <td>{expires(g)}</td>
            <td class="quiet">{g.granted_by}</td>
            <td class="panel__cell--right">
              {#if canDecide}
                <button type="button" class="btn btn--quiet btn--danger" disabled={frozen || revoke.isPending} onclick={() => handleRevoke(g)}>Revoke now</button>
              {/if}
            </td>
          </tr>
        {/each}
        {#each asked as r (r.id)}
          {@const pick = r.kind === REPOSITORIES ? (r.proposal ?? { added: [], removed: [] }) : null}
          {@const set = pick?.all ? null : pick ? pick.added : (r.repositories ?? repoSet(r.integration))}
          <tr class="vendor__waiting">
            {#if pick}
              <td><span class="perm perm--named">{pick.all ? "Every repository, Read only" : pick.removed.length > 0 ? "Replace the repositories" : `Add ${count(pick.added.length, "repository", "repositories")}`}</span></td>
            {:else}
              <td><span class="perm" class:perm--named={r.permissions.some((p) => labels.has(p))}>{requestLabels(r)}</span></td>
            {/if}
            <td>
              {where(r.integration)}
              {#if !pick && everyAt(r.integration)}<span class="quiet repos__every">every repository</span>{:else if set}{@render repoList(set)}{/if}
            </td>
            <td><span class="tier tier--{requestTier(r)}">{requestTier(r)}</span></td>
            <td>Pending review</td>
            <td class="quiet">asked by {r.requested_by}{#if r.note}: “{r.note}”{/if}</td>
            <td></td>
          </tr>
        {/each}
      </tbody>
    </table>
  {/if}
{/snippet}

{#if access.isPending}
  <p class="panel__note">Reading the permissions…</p>
{:else if access.isError}
  <p class="panel__note">{errorMessage(access.error, "Access is off for this room.")}</p>
{:else if access.data}
  <div class="vendors">
    <div class="vendors__head">
      <h3 class="panel__subheading">What this agent can reach</h3>
      <p class="vendors__lead">
        What this agent may do at each vendor: it holds no standing credential and borrows an
        hour of access scoped to exactly these permissions when a task needs one.
      </p>
      {#if access.data.wiring?.state === "waiting"}
        <p class="vendors__lead" role="status">
          The room could not merge its wiring pull request. Someone who can merge in this repository
          has to; the agent cannot use what it holds here until then.
          {#if access.data.wiring.pull_request}<a href={access.data.wiring.pull_request} target="_blank" rel="noreferrer">Open the pull request</a>{/if}
        </p>
      {:else if access.data.wiring?.state === "owed"}
        <p class="vendors__lead" role="status">
          This agent's repository does not carry the room's wiring yet, so it cannot use what it holds
          here. The room adds it within a few minutes of the first approved permission.
        </p>
      {/if}
    </div>

    {#if vendors.length === 0}
      <p class="panel__empty">
        No vendors are connected yet. A kobo admin adds them under
        {#if canOpenAdmin}<a href={formatHash({ page: "admin", pane: "integrations" })}>Integrations</a>{:else}Integrations{/if}.
      </p>
    {/if}

    <div class="rows">
    {#each ordered as v (v.id)}
      {@const open = openId === v.id}
      {@const canAsk = access.data.can_request && !frozen}
      {@const line = lineOf(v)}
      <VendorRow
        id={v.id}
        label={v.label}
        summary={line.text}
        tone={line.tone}
        title={line.title}
        meta={connectionNote(v)}
        action={canAsk ? "Ask for more" : null}
        {open}
        lit={lit === v.id}
        onToggle={() => toggleVendor(v)}
      >
        {#if v.address && grantsAt(v).length}
          <!-- Google Workspace: what the agent opens is what people share with its own address. -->
          <p class="vendor__copy vendor__share">
            Share a file, folder or shared drive with this address. Viewer to read, Editor to change.
            <code>{v.address}</code>
            <button type="button" class="btn" onclick={() => copyAddress(v.address ?? "")}>
              {addressCopied ? "Copied" : "Copy"}
            </button>
          </p>
        {/if}
        {@const held = tableGrants(v, canAsk)}
        {@const asked = tablePending(v)}
        {@const changes = changesAt(v)}
        {@const folded = foldedRead(v, canAsk).size}
        <!-- With nothing but changes held, the table has nothing to say. -->
        {#if held.length > 0 || asked.length > 0 || folded > 0 || changes.approved.length + changes.pending.length === 0}
          {@render heldTable(held, asked, canRevoke, folded)}
        {/if}

        {#if takesChanges(v)}
          <section class="changes" aria-labelledby="changes-{v.id}">
            <h4 class="changes__title" id="changes-{v.id}">Approved changes</h4>
            {#if changes.approved.length + changes.pending.length === 0}
              <p class="changes__none">None.</p>
            {:else}
              <ul class="changes__list">
                {#each changes.approved as c (c.grant_id)}
                  <li class="changes__row">
                    <span class="changes__text">
                      <span class="changes__said">{c.said}{#if v.accounts.length > 1}{" "}on {c.where}{/if}</span>
                      <span class="changes__meta">{approvedLine(c)}</span>
                    </span>
                    {#if canRevoke}
                      <button type="button" class="btn btn--quiet btn--danger" disabled={frozen || revoke.isPending} onclick={() => revokeChange(c)}>Revoke now</button>
                    {/if}
                  </li>
                {/each}
                {#each changes.pending as c (c.request_id)}
                  <li class="changes__row">
                    <span class="changes__text">
                      <span class="changes__said">{c.said}{#if v.accounts.length > 1}{" "}on {c.where}{/if}</span>
                      <span class="changes__meta">{waitingLine(c)}</span>
                    </span>
                  </li>
                {/each}
              </ul>
            {/if}
            <p class="changes__how">
              Changes are requested through an assistant connected to this room.
              <a href={formatHash({ page: "getting-started", section: ASSISTANT_SECTION })}>Connect your assistant</a>
            </p>
          </section>
        {/if}

        {#if open && vendor && canAsk}
          <div class="vendor__picker">
            {#if isGithub && !account}
              <!-- GitHub: the agent's repositories -->
              {#if repos.isPending}
                <p class="panel__note">Reading the repositories…</p>
              {:else if repos.isError}
                <p class="panel__note panel__note--fail">{errorMessage(repos.error, "The repositories could not be read.")}</p>
              {:else if repos.data && !repos.data.available}
                <p class="panel__note">{repos.data.note ?? "The room cannot list repositories right now."}</p>
              {:else if repos.data}
                <p class="vendor__copy">
                  Which repositories this agent may reach. One set per agent; the level you pick next
                  applies to every repository in it. Removing a repository takes effect when you save.
                  Once the agent holds a level, or has asked for one, a repository you add waits for a reviewer.
                </p>
                {#if repoWaiting}
                  <p class="vendor__copy" role="status">
                    Pending review: {repoWaiting.all ? "every repository" : repoWaiting.added.join(", ")}. The agent
                    keeps its current repositories until a reviewer allows the change.
                  </p>
                {/if}
                <label class="svc svc--repo">
                  <input type="checkbox" checked={repoEvery} disabled={frozen || saveRepos.isPending || (githubBeyondRead && !repoEvery)} onchange={toggleEvery} />
                  <span class="svc__name">Every repository, Read only</span>
                  <span class="svc__desc quiet">
                    {githubBeyondRead && !repoEvery
                      ? "Not while the agent holds or has asked for Review or Open pull requests: those need picked repositories."
                      : `All ${repoTotal} the room's GitHub app can see, and any added later. Review and Open pull requests need picked repositories.`}
                  </span>
                </label>
                {#if repoEvery}
                  <!-- No list: the set is every repository. -->
                {:else}
                <div class="search">
                  <input class="field__input" type="search" placeholder={`Find a repository (${repoTotal} the room can see)`} bind:value={repoQuery} aria-label="Find a repository" disabled={frozen} />
                </div>
                {#if repoRows.picked.length === 0 && repoRows.matches.length === 0}
                  <p class="panel__empty">{repoQuery.trim() ? `Nothing matches “${repoQuery}”.` : "Type part of a repository's name to find it."}</p>
                {:else}
                  <div class="services">
                    {#if repoRows.picked.length > 0}
                      <p class="group">Picked</p>
                      {#each repoRows.picked as r (r.full_name)}
                        <label class="svc svc--repo">
                          <input type="checkbox" checked={true} disabled={frozen || saveRepos.isPending} onchange={() => toggleRepo(r.full_name)} />
                          <span class="svc__name">{r.full_name}</span>
                          <span class="svc__desc quiet">{r.private ? "private" : "public"}{#if r.default_branch} · {r.default_branch}{/if}{#if repoWaiting?.added.includes(r.full_name)} · pending review{/if}</span>
                        </label>
                      {/each}
                    {/if}
                    {#if repoRows.matches.length > 0}
                      {#if repoRows.picked.length > 0}<p class="group">{repoQuery.trim() ? "Matches" : "More"}</p>{/if}
                      {#each repoRows.matches as r (r.full_name)}
                        <label class="svc svc--repo">
                          <input type="checkbox" checked={false} disabled={frozen || saveRepos.isPending} onchange={() => toggleRepo(r.full_name)} />
                          <span class="svc__name">{r.full_name}</span>
                          <span class="svc__desc quiet">{r.private ? "private" : "public"}{#if r.default_branch} · {r.default_branch}{/if}</span>
                        </label>
                      {/each}
                    {/if}
                    {#if repoRows.more > 0}
                      <p class="panel__note services__more">{repoRows.more} more match{repoRows.more === 1 ? "es" : ""}. Keep typing to narrow the list.</p>
                    {/if}
                  </div>
                {/if}
                {/if}
                <div class="confirm" class:confirm--live={repoChanged}>
                  <span class="confirm__count">{repoEvery ? "Every repository" : `${repoChecked.length} picked`}</span>
                  {#if repoError}
                    <span class="panel__note panel__note--fail confirm__error" role="alert">{repoError}</span>
                  {:else if saveRepos.isPending}
                    <span class="panel__note confirm__error" role="status">Saving the set…</span>
                  {:else if !repoEvery && repoChecked.length === 0}
                    <span class="panel__note confirm__error">Pick at least one repository.</span>
                  {:else}
                    <span class="confirm__spacer"></span>
                  {/if}
                  {#if githubAccount?.has_repo_set && !repoChanged}
                    <button type="button" class="btn btn--primary" disabled={frozen} onclick={chooseLevel}>Choose the level</button>
                  {:else}
                    <button type="button" class="btn btn--primary" disabled={frozen || !repoChanged || (!repoEvery && repoChecked.length === 0) || saveRepos.isPending} onclick={saveRepositories}>
                      {saveRepos.isPending ? "Saving…" : "Save repositories"}
                    </button>
                  {/if}
                </div>
              {/if}
            {:else if !account}
              <!-- A cloud's accounts -->
              <p class="vendor__copy">Pick the {vendor.account_noun ?? "account"} the agent needs something in.</p>
              <div class="table-card picker">
                {#each vendor.accounts as a (a.id)}
                  <button type="button" class="row-link" disabled={!a.connected || frozen} onclick={() => openAccount(a)} title={a.connected ? "" : "Not connected yet; a room admin connects it on Admin › Integrations"}>
                    <span class="row-link__name">{a.name}{#if a.organization}<span class="quiet org"> · {vendor.organizations.find((o) => o.id === a.organization)?.name ?? a.organization}</span>{/if}</span>
                    <span class="row-link__note">{a.connected ? `${heldAt(a.id)} granted` : "not connected yet"}</span>
                    <span class="row-link__chevron" aria-hidden="true">›</span>
                  </button>
                {/each}
              </div>
            {:else}
              <!-- The permissions -->
              <nav class="crumbs" aria-label="Where you are">
                {#if vendor.kind !== "service" || (vendor.accounts.length > 1 && !isGithub)}<button type="button" class="crumb" onclick={back}>‹ {vendor.account_noun ? `${vendor.account_noun.slice(0, 1).toUpperCase()}${vendor.account_noun.slice(1)}s` : "Accounts"}</button>{/if}
                {#if isGithub}
                  <span class="crumb crumb--here">{account.all_repositories ? "Every repository" : count(account.repositories.length, "repository", "repositories")}</span>
                {:else}
                  <span class="crumb crumb--here">{account.name}</span>
                {/if}
              </nav>
              {#if isGithub}
                {#if repoSaved}
                  <p class="vendor__saved" role="status">Repositories saved. Pick the level next.</p>
                {/if}
                <p class="panel__note repo-set">
                  <span class="repo-set__list" title={account.repositories.join("\n")}>{account.all_repositories ? "Every repository the room's GitHub app can see, Read only" : account.repositories.join(", ")}</span>
                  <button type="button" class="crumb" disabled={frozen} onclick={back}>Change repositories</button>
                </p>
                <p class="vendor__copy">
                  The levels add up: Review includes Read, Open pull requests includes Review. The
                  agent can never approve a pull request it opened.
                </p>
              {/if}
              {#if account.read}
                {#key account.id}
                  <AccessLevels {agentName} {account} {frozen} />
                {/key}
              {:else}
              <div class="search">
                <input class="field__input" type="search" placeholder={`Find a permission (${offeredCount} this connection allows)`} bind:value={query} aria-label="Find a permission" disabled={frozen} />
              </div>
              {#if matches.length === 0}
                <p class="panel__empty">Nothing matches “{query}”.</p>
              {:else}
                <div class="services">
                  {#each matches as g (g.name)}
                    {#if !isGithub || matches.length > 1}<p class="group">{g.name}</p>{/if}
                    {#each g.permissions as p (p.name)}
                      {@const st = rowState(account, p)}
                      <label class="svc svc--{st}">
                        <input type="checkbox" disabled={frozen || st !== "open"} checked={st === "held" || picked.includes(p.name)} onchange={() => toggle(p.name)} />
                        <span class="svc__name" class:svc__name--named={p.label}>{permLabel(p)}</span>
                        <span class="svc__desc quiet">{p.description ?? ""}</span>
                        <span class="svc__why quiet">{why(st, p)}</span>
                      </label>
                    {/each}
                  {/each}
                </div>
              {/if}
              <div class="confirm" class:confirm--live={picked.length > 0}>
                <span class="confirm__count">{picked.length} selected</span>
                <input class="field__input" type="text" placeholder="Why (optional), for the reviewer" bind:value={note} disabled={frozen} />
                <button type="button" class="btn btn--primary" disabled={frozen || ask.isPending || picked.length === 0} onclick={confirm}>Confirm request</button>
              </div>
              <p class="panel__note">Read access means configuration and listings, never the data a service holds. Requests go to the room's reviewers (Admin › Review).</p>
              {/if}
            {/if}
          </div>
        {/if}
      </VendorRow>
    {/each}

    {#if strayGrants.length > 0 || strayPending.length > 0}
      {@const line = heldLine(strayGrants, strayPending)}
      <VendorRow
        id={ELSEWHERE}
        label="Elsewhere"
        summary={line.text}
        meta="on a connection the room no longer lists"
        open={openId === ELSEWHERE}
        onToggle={() => setOpen(ELSEWHERE, openId !== ELSEWHERE)}
      >
        {@render heldTable(strayGrants, strayPending, canRevoke)}
      </VendorRow>
    {/if}

    <!-- Slack (issue #371): the one vendor whose connection is per agent,
         always the last row. Renders nothing unless the room makes Slack
         apps itself. -->
    <SlackVendor
      {agentName}
      {frozen}
      open={openId === SLACK}
      lit={lit === SLACK}
      {installFailed}
      onOpenChange={(o) => setOpen(SLACK, o)}
    />
    </div>
  </div>
{/if}

<style>
  .vendors { display: flex; flex-direction: column; gap: var(--space-md); }
  .vendors__head { display: flex; flex-direction: column; gap: var(--space-2xs); }
  .vendors__lead { margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .rows { display: flex; flex-direction: column; border-top: 1px solid var(--border); }
  .vendor__none { margin: 0; padding: var(--space-sm) var(--space-md); color: var(--ink); font-size: 0.85rem; }
  .vendor__table { border: 0; }
  .vendor__table th { padding-left: var(--space-md); padding-right: var(--space-md); }
  .vendor__table td { padding-left: var(--space-md); padding-right: var(--space-md); }
  .vendor__table tbody tr:last-child td { border-bottom: none; }
  .vendor__waiting td { color: var(--ink); }
  .vendor__picker { display: flex; flex-direction: column; gap: var(--space-sm); padding: var(--space-md); border-top: 1px solid var(--border); }
  .changes { display: flex; flex-direction: column; gap: var(--space-xs); padding: var(--space-md); border-top: 1px solid var(--border); }
  .changes__title { margin: 0; color: var(--ink); font-size: 0.95rem; font-weight: 600; }
  .changes__none { margin: 0; color: var(--ink); font-size: 0.9rem; }
  .changes__list { display: flex; flex-direction: column; margin: 0; padding: 0; list-style: none; }
  .changes__row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; column-gap: var(--space-md); padding: var(--space-xs) 0; border-bottom: 1px solid var(--border); }
  .changes__row:last-child { border-bottom: 0; }
  .changes__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .changes__said { color: var(--ink); font-size: 0.9rem; font-weight: 600; overflow-wrap: anywhere; }
  .changes__meta { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .changes__how { margin: 0; color: var(--ink); font-size: 0.85rem; line-height: 1.5; }
  .vendor__table { margin-bottom: 0; }
  .vendor__copy { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .vendor__saved { margin: 0; color: var(--ok); font-size: 0.85rem; font-weight: 500; }
  .perm { font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600; }
  .perm--named { font-family: inherit; font-size: 0.9rem; }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  .org { font-weight: 400; }
  .tier { display: inline-block; padding: 0.05rem 0.45rem; border: 1px solid var(--border); border-radius: var(--radius-pill); font-size: 0.75rem; }
  .tier--mutate { border-color: var(--warn); }
  .tier--destroy { border-color: var(--danger, var(--warn)); }
  .repos { display: inline-block; margin-left: var(--space-xs); color: var(--muted); font-size: 0.8rem; }
  .repos__summary { cursor: pointer; }
  .repos__list { margin: var(--space-2xs) 0 0; padding-left: 1.1rem; }
  .repos__list code { font-size: 0.8rem; }
  .picker .row-link { width: 100%; text-align: left; background: none; border: 0; border-bottom: 1px solid var(--border); cursor: pointer; font: inherit; color: inherit; }
  .picker .row-link:last-child { border-bottom: 0; }
  .picker .row-link:disabled { cursor: default; }
  .crumbs { display: flex; align-items: center; gap: var(--space-xs); margin: 0; }
  .crumb { background: none; border: 0; padding: 0; font: inherit; color: var(--accent, var(--ink)); cursor: pointer; }
  .crumb--here { color: var(--ink); font-weight: 600; cursor: default; }
  .crumb + .crumb::before { content: "›"; margin-right: var(--space-xs); color: var(--muted); }
  .repo-set { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--space-xs); }
  .repo-set__list { font-family: var(--font-mono); font-size: 0.8rem; overflow-wrap: anywhere; }
  .search { margin: 0; }
  .search .field__input { width: 100%; }
  .services { max-height: 26rem; overflow: auto; padding: 0 var(--space-xs); border: 1px solid var(--border); border-radius: var(--radius-sm); }
  .services__more { padding: var(--space-xs) 0; }
  .group { margin: var(--space-sm) 0 var(--space-2xs); color: var(--muted); font-size: 0.72rem; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; }
  .svc { display: grid; grid-template-columns: auto 10rem minmax(0, 1fr) auto; gap: var(--space-sm); align-items: baseline; padding: var(--space-2xs) 0; cursor: pointer; }
  .svc--repo { grid-template-columns: auto minmax(0, 1fr) auto; }
  .svc--above, .svc--notool, .svc--held, .svc--waiting { cursor: default; }
  .svc--above .svc__name, .svc--above .svc__desc, .svc--notool .svc__name, .svc--notool .svc__desc { color: var(--muted); }
  .svc__name { font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600; }
  .svc__name--named { font-family: inherit; font-size: 0.9rem; }
  .svc__desc { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .svc__why { white-space: nowrap; }
  .confirm { position: sticky; bottom: 0; display: flex; align-items: center; gap: var(--space-sm); margin: 0; padding: var(--space-sm); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel, var(--bg)); }
  .confirm--live { border-color: var(--accent, var(--border)); }
  .confirm__count { min-width: 6rem; color: var(--muted); font-size: 0.9rem; }
  .confirm__error, .confirm__spacer { flex: 1; font-size: 0.85rem; }
  .confirm .field__input { flex: 1; }
  .btn--danger { color: var(--danger, inherit); }
  @media (max-width: 48rem) {
    .svc { grid-template-columns: auto minmax(0, 1fr); }
    .svc__desc, .svc__why { grid-column: 2; }
  }
</style>
