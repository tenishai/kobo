<script lang="ts">
  // What this agent can reach (the Access tab). One row per vendor the room
  // is connected to (VendorRow), closed by default: the logo, the name and
  // one line that says where things stand ("Read access on, 1 approved
  // change", "No access", or the last failed attempt with its reason). A row
  // opens on click, one at a time. Rows with something held, waiting or
  // failed sort first; Slack (its own component, the one vendor connected
  // per agent) is always last. The row last opened stays open for the
  // session, and `?vendor=<id>` on the hash opens a row from a link.
  //
  // Read is a choice of two; write is asked for. Open, a vendor shows:
  //
  // Read-only access. For each connected account, Off or Full read
  // (ReadChoice), with one short line that says a pick asks and a reviewer
  // approves, and what read only includes behind a click. The room works out
  // where the agent stands and what a pick would ask for (`read_access` on
  // the account). Nothing is ticked: a narrower read is asked for through an
  // assistant and shows on the row as part.
  //
  // Read means read: a read-tier permission the choice does not stand for
  // (using a project's models; `other` on the account) is not listed to
  // tick. It is asked for through an assistant, by name, and what the agent
  // holds or waits for of those is listed with the vendor's changes.
  //
  // Write permissions. How write is asked for is each connection's own
  // setting (`write_by` on the account; a room admin sets it under
  // Integrations). Where it is chosen here (`write` on the account is not
  // empty): what the agent holds and what waits, in one table, and the rows
  // to ask for more (PermissionRows). A cloud's rows are per account, picked
  // first. Where it is asked for through an assistant, nothing is listed.
  //
  // One choice of three. A connection whose whole offer is one read and one
  // write permission (a connected MCP server) is drawn as No access, Read
  // only, Read and write (AccessChoice, `read_write` on the account), in
  // place of the read choice and a one-row list.
  //
  // Write and other access, through an assistant. At a vendor that takes a
  // change asked for one scope at a time: how to ask, as three steps and one
  // sentence to copy (AskAssistant), then what the agent holds that way,
  // one line each in the permission service's own words, with who approved
  // it, when, how long it lasts and Revoke; a request still with the
  // reviewers reads "Waiting for review". Where no account lists write
  // permissions to tick, the section is the vendor's Write and other access;
  // where they are listed above, it is Approved changes and the steps are
  // the narrower way. A write permission granted whole on a connection that
  // no longer lists it is there too, until it ends. Each line opens to say
  // exactly what it opens (OpensList), and says so when this room opens
  // less than was approved (ReachLine): nothing, where the room cannot hold
  // a change to its scope yet, which the vendor says once; or all but the
  // tools the room keeps closed. Nothing is asked for from this page.
  //
  // GitHub is one choice of its own. An agent reaches GitHub through its own
  // repository set (one set per agent), so what it reads and where are asked
  // together: Off, Selected repositories or Every repository, the list of
  // repositories under the second, and one button (GithubAccess). Someone
  // who may not ask sees the plain choice, held, and what waits.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { listed, permissionName } from "../lib/accessLevels";
  import { errorMessage, type AccessAccount, type AccessFailure, type AccessFlag, type AccessGrant, type AccessOpens, type AccessRequest, type AccessScope, type AccessVendor, type ApprovedChange, type PendingChange } from "../lib/api";
  import { agentAccessQuery, revokeAgentAccessMutation, whoamiQuery, withdrawAccessRequestMutation } from "../lib/queries";
  import { clearHashQuery, formatHash, hashQuery } from "../lib/router.svelte";
  import { serverDate, whenDate } from "../lib/time";
  import { toast } from "../lib/toast.svelte";
  import AccessChoice from "./AccessChoice.svelte";
  import AskAssistant from "./AskAssistant.svelte";
  import GithubAccess from "./GithubAccess.svelte";
  import OpensList from "./OpensList.svelte";
  import PermissionRows from "./PermissionRows.svelte";
  import ReachLine from "./ReachLine.svelte";
  import ReadChoice from "./ReadChoice.svelte";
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
  /** The two rows that are not permission vendors. */
  const SLACK = "slack";
  const ELSEWHERE = "elsewhere";
  /** How long a failure's reason may run on the row; the full text is on hover. */
  const REASON_MAX = 140;
  /** The read tier: what the read choice stands for. Anything else is write. */
  const READ = "read";
  /** Up to this many accounts are radio buttons; more are a list to pick from. */
  const RADIO_MAX = 6;

  const queryClient = useQueryClient();
  // agentName is read once: AgentDetail remounts the tab's panels on a
  // route change (`{#key route.name}`), like every other panel here.
  const access = createQuery(() => (agentAccessQuery(agentName)));
  const revoke = createMutation(() => (revokeAgentAccessMutation(queryClient, agentName)));
  // A request that still waits can be taken back by whoever filed it or may ask
  // for the agent. The room says who that is on each waiting change
  // (`can_take_back`), and offers nothing where its permission service cannot.
  const takeBack = createMutation(() => (withdrawAccessRequestMutation(queryClient, agentName)));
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

  // `openId` is the open row: a permission vendor's id, "slack" or
  // "elsewhere". `accountId` is the account whose permissions to tick are
  // drawn, at a vendor with several.
  let openId = $state<string | null>(null);
  let accountId = $state<string | null>(null);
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
  /** A vendor's accounts an agent can be granted something on. */
  function connectedAt(v: AccessVendor): AccessAccount[] {
    return v.accounts.filter((a) => a.connected);
  }
  /** The waiting rows a vendor's table draws: requests that ask for a write
   * permission by name. A read request is the read choice's to show, a
   * scoped one is listed under Approved changes, and a repository pick sits
   * with the repositories. */
  function tablePending(v: AccessVendor): AccessRequest[] {
    const drawn = choiceIds(v);
    return pendingAt(v).filter((r) => r.kind !== SCOPED && r.kind !== REPOSITORIES && !drawn.has(r.integration) && Object.keys(r.tiers ?? {}).some((t) => t !== READ));
  }
  /** The accounts of a vendor drawn as one choice of three (AccessChoice):
   * their write permission is an option there, never a row of the table. */
  function choiceAccounts(v: AccessVendor): AccessAccount[] {
    return connectedAt(v).filter((a) => a.read_write);
  }
  function choiceIds(v: AccessVendor): Set<string> {
    return new Set(choiceAccounts(v).map((a) => a.id));
  }
  /** The held rows a vendor's table draws: write permissions held whole. Read
   * permissions are the read choice's, and what Approved changes lists is
   * never a row here. */
  function tableGrants(v: AccessVendor): AccessGrant[] {
    const elsewhere = new Set(changesAt(v).approved.map((c) => c.grant_id));
    const drawn = choiceIds(v);
    return grantsAt(v).filter((g) => g.tier !== READ && !elsewhere.has(g.id) && !drawn.has(g.integration));
  }
  /** The read-tier permissions of a vendor its read choice does not stand for, by name. */
  function otherNames(v: AccessVendor): Set<string> {
    return new Set(connectedAt(v).flatMap((a) => (a.other ?? []).map((r) => r.name)));
  }
  /** What the agent holds of those, and the requests for one that wait. */
  function otherGrants(v: AccessVendor): AccessGrant[] {
    const names = otherNames(v);
    return grantsAt(v).filter((g) => names.has(g.permission));
  }
  function otherPending(v: AccessVendor): AccessRequest[] {
    const names = otherNames(v);
    return pendingAt(v).filter((r) => r.kind !== SCOPED && r.kind !== REPOSITORIES && (r.permissions ?? []).some((p) => names.has(p)));
  }
  /** The account a block of rows is drawn for: the one picked, else the first. */
  function picked(offered: AccessAccount[]): AccessAccount | null {
    return offered.find((a) => a.id === accountId) ?? offered[0] ?? null;
  }
  /** The note a vendor says once when this room cannot hold a change to its
   * scope there yet, so a change approved there opens nothing. */
  function notHeld(v: AccessVendor): string | null {
    const reach = connectedAt(v).map((a) => a.change_reach).find((r) => r && !r.held);
    return reach ? (reach.notes[0] ?? "A change approved here opens no tool in this room yet.") : null;
  }
  /** Whether a vendor still offers write permissions to tick. */
  function ticksWrite(v: AccessVendor): boolean {
    return connectedAt(v).some((a) => (a.write ?? []).length > 0);
  }
  /** The accounts of a vendor that offer write permissions to tick. */
  function writeAccounts(v: AccessVendor): AccessAccount[] {
    // GitHub before a set is saved: the one account is the room's connection, never asked on.
    return connectedAt(v).filter((a) => (a.write ?? []).length > 0 && !a.read_write && (v.id !== GITHUB || a.has_repo_set));
  }
  /** How write is asked for through an assistant at a vendor, in one short
   * line, over the steps (AskAssistant). `only`: no account here lists write
   * permissions to tick, so an assistant is the way and the section is the
   * vendor's Write access. Otherwise a change is the narrower way, beside the
   * permissions listed above; a vendor with both names the accounts that go
   * through an assistant. */
  function howWrite(v: AccessVendor): { only: boolean; line: string } {
    const all = connectedAt(v);
    const without = all.filter((a) => (a.write ?? []).length === 0 && !a.read_write);
    const ticked = all.length - without.length;
    if (ticked === 0) return { only: true, line: "Requested through your assistant, one request at a time, so the agent gets exactly what it needs. Use it for write access, and for any read access the choice above does not cover." };
    if (without.length === 0) return { only: false, line: "Request one exact change through your assistant" };
    return { only: false, line: `On ${listed(without.map((a) => a.name))}, request write access through your assistant` };
  }
  /** A repository pick that waits for a reviewer, in words, for someone who
   * cannot see the repositories step. */
  function pickLine(r: AccessRequest): string {
    const pick = r.proposal ?? { added: [], removed: [] };
    const what = pick.all ? "every repository, Read only" : pick.removed.length > 0 ? "replace the repositories" : `add ${pick.added.join(", ")}`;
    return `Waiting for review: ${what}. Asked by ${r.requested_by}.`;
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
  /** What an approved or waiting change opens, with its scope: read off the
   * grant or the request it is, which carry the permission service's list. */
  function opensOf(c: Approved | Waiting): { opens: AccessOpens[]; scope: AccessScope | null } {
    const from = "grant_id" in c ? grants.find((g) => g.id === c.grant_id) : pending.find((r) => r.id === c.request_id);
    return { opens: from?.opens ?? [], scope: from?.scope ?? null };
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
  function takeBackChange(c: Waiting): void {
    takeBack.mutate([c.request_id], {
      onSuccess: () => toast.success("Request taken back", `Nothing was granted. Ask again when ${agentName} needs it.`),
      onError: (err: unknown) => toast.error("Could not take the request back", errorMessage(err, "Try again.")),
    });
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

  function openVendor(v: AccessVendor): void {
    openId = v.id;
    accountId = null;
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
  function closePicker(): void {
    accountId = null;
    openId = null;
  }

  function handleRevoke(g: AccessGrant): void {
    revoke.mutate(g.id, {
      onSuccess: () => toast.success("Revoked", `${agentName} no longer holds ${label(g.permission)} on ${where(g.integration)}; open sessions end within the hour.`),
      onError: (err: unknown) => toast.error("Could not revoke", errorMessage(err, "Try again.")),
    });
  }

  /** The agent holds or has asked for more than Read on GitHub. Every
   * repository is for Read alone, so that option waits until it is taken back. */
  const githubBeyondRead = $derived(
    grants.some((g) => vendorOf.get(g.integration) === GITHUB && g.state !== "expired" && g.tier !== "read") ||
      pending.some(
        (r) => vendorOf.get(r.integration) === GITHUB && r.kind !== REPOSITORIES && Object.keys(r.tiers ?? {}).some((t) => t !== "read"),
      ),
  );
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
  /** A vendor's read access in a few words, for its closed row. */
  function readWords(v: AccessVendor): string {
    const states = connectedAt(v).map((a) => a.read_access?.state ?? "off");
    const of = (state: string) => states.filter((s) => s === state).length;
    if (states.length > 1 && of("on") > 0) {
      return `Read access on in ${of("on")} of ${states.length} ${v.account_noun ?? "account"}s`;
    }
    if (of("on") > 0) return "Read access on";
    if (of("part") > 0) return "Read access to part";
    if (of("waiting") > 0) return "Read access waiting for review";
    return "";
  }
  /** A connection drawn as one choice of three, in a few words. */
  function choiceWords(v: AccessVendor, a: AccessAccount): string {
    const held = a.read_write?.held;
    if (held === "read_write") return "Read and write";
    if (held === "read") return "Read only";
    if (held === "other") return a.read_write?.write.status === "granted" ? "Write access on" : readWords(v);
    return "";
  }
  /** What is held and waiting at a vendor, in one line. */
  function standingLine(v: AccessVendor): Line {
    const changes = changesAt(v);
    const choices = choiceAccounts(v);
    const one = choices.length === 1 && connectedAt(v).length === 1 ? choices[0] : null;
    const writes = tableGrants(v).filter((g) => g.state !== "expired").length;
    const others = otherGrants(v).filter((g) => g.state !== "expired").length;
    const waiting = changes.pending.length + new Set([...tablePending(v), ...otherPending(v)]).size + (one?.read_write?.requests.length ?? 0);
    const parts = [
      one ? choiceWords(v, one) : readWords(v),
      changes.approved.length ? count(changes.approved.length, "approved change", "approved changes") : "",
      others ? count(others, "other permission", "other permissions") : "",
      writes ? count(writes, "write permission", "write permissions") : "",
      waiting ? `${waiting} waiting for review` : "",
    ].filter(Boolean);
    return { text: parts.length ? parts.join(", ") : "No access", tone: "ink", title: null };
  }
  /** The line of grants and requests on a connection the room no longer lists. */
  function heldLine(rows: AccessGrant[], asked: AccessRequest[]): Line {
    const held = rows.filter((g) => g.state !== "expired").length;
    const parts: string[] = [];
    if (held) parts.push(`${held} granted`);
    if (asked.length) parts.push(`${asked.length} waiting for review`);
    return { text: parts.length ? parts.join(", ") : "Nothing granted yet", tone: "ink", title: null };
  }
  /** What the row says while closed: the last failed attempt when there is
   * one, else what is held and waiting. */
  function lineOf(v: AccessVendor): Line {
    const f = v.last_failure;
    if (f) return { text: failureLine(f), tone: "warn", title: f.reason };
    return standingLine(v);
  }
  /** Something to look at: held, waiting, or a failed attempt. */
  function busy(v: AccessVendor): boolean {
    return (
      Boolean(v.last_failure) ||
      grantsAt(v).some((g) => g.state !== "expired") ||
      pendingAt(v).length > 0 ||
      connectedAt(v).some((a) => (a.read_access?.state ?? "off") !== "off")
    );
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

<!-- Grants and the requests that wait, as one table: a vendor's write
     permissions held whole, or everything on a connection the room no longer
     lists. -->
{#snippet heldTable(rows: AccessGrant[], asked: AccessRequest[], canDecide: boolean)}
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
          <td class="vendor__by">{g.granted_by}</td>
          <td class="panel__cell--right">
            {#if canDecide}
              <button type="button" class="btn btn--quiet btn--danger" disabled={frozen || revoke.isPending} onclick={() => handleRevoke(g)}>Revoke now</button>
            {/if}
          </td>
        </tr>
      {/each}
      {#each asked as r (r.id)}
        {@const set = r.repositories ?? repoSet(r.integration)}
        <tr class="vendor__waiting">
          <td><span class="perm" class:perm--named={r.permissions.some((p) => labels.has(p))}>{requestLabels(r)}</span></td>
          <td>
            {where(r.integration)}
            {#if everyAt(r.integration)}<span class="quiet repos__every">every repository</span>{:else if set}{@render repoList(set)}{/if}
          </td>
          <td><span class="tier tier--{requestTier(r)}">{requestTier(r)}</span></td>
          <td>Waiting for review</td>
          <td class="vendor__by">asked by {r.requested_by}{#if r.note}: “{r.note}”{/if}</td>
          <td></td>
        </tr>
      {/each}
    </tbody>
  </table>
{/snippet}

<!-- Which account's permissions to tick, at a vendor with several that offer them:
     radio buttons, or a list to pick from when there are many. -->
{#snippet accountPick(v: AccessVendor, offered: AccessAccount[], target: AccessAccount, block: string)}
  {#if offered.length > 1}
    {@const noun = v.account_noun ?? "account"}
    {#if offered.length <= RADIO_MAX}
      <fieldset class="accounts">
        <legend class="accounts__title">{noun.slice(0, 1).toUpperCase()}{noun.slice(1)}</legend>
        {#each offered as a (a.id)}
          <label class="accounts__one">
            <input type="radio" name="{block}-account-{v.id}" checked={target.id === a.id} disabled={frozen} onchange={() => (accountId = a.id)} />
            <span>{a.name}</span>
          </label>
        {/each}
      </fieldset>
    {:else}
      <label class="accounts accounts--many">
        <span class="accounts__title">{noun.slice(0, 1).toUpperCase()}{noun.slice(1)}</span>
        <select class="field__input" value={target.id} disabled={frozen} onchange={(e) => (accountId = e.currentTarget.value)}>
          {#each offered as a (a.id)}<option value={a.id}>{a.name}</option>{/each}
        </select>
      </label>
    {/if}
  {/if}
{/snippet}

<!-- What one change opens, behind a click: the exact list its reviewer read. -->
{#snippet opened(c: Approved | Waiting)}
  {@const what = opensOf(c)}
  {#if what.opens.length > 0}
    <details class="changes__opens">
      <summary>What it opens</summary>
      <OpensList opens={what.opens} scope={what.scope} />
    </details>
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
        Read-only access is chosen here. Write access is requested separately. A reviewer approves both.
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
        action={canAsk ? "Manage" : null}
        {open}
        lit={lit === v.id}
        onToggle={() => toggleVendor(v)}
      >
        {@const accounts = connectedAt(v)}
        {@const several = accounts.length > 1}
        {@const held = tableGrants(v)}
        {@const asked = tablePending(v)}
        {@const changes = changesAt(v)}
        {@const offered = writeAccounts(v)}
        {@const target = picked(offered)}
        {@const otherHeld = otherGrants(v)}
        {@const otherAsked = otherPending(v)}
        {@const unheld = notHeld(v)}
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

        <section class="block" aria-labelledby="read-{v.id}">
          {#if accounts.every((a) => a.read_write)}
            <h4 class="panel__sr" id="read-{v.id}">Access</h4>
          {:else}
            {@const covers = accounts.find((a) => a.read_access?.covers)?.read_access?.covers}
            <h4 class="block__title" id="read-{v.id}">Read-only access</h4>
            {#if canAsk}
              <p class="block__lead">
                {v.id === GITHUB
                  ? "Choose what the agent can read, then press the button. A reviewer approves it."
                  : "Choose Full read to request read-only access. A reviewer approves it."}
              </p>
            {/if}
            {#if covers}
              <details class="block__more">
                <summary>What read only includes</summary>
                <p class="block__lead">{covers}</p>
              </details>
            {/if}
          {/if}
          {#if v.id === GITHUB && canAsk && accounts[0]}
            <!-- GitHub: what the agent reads and in which repositories, as one choice with one button. -->
            <GithubAccess {agentName} account={accounts[0]} canRevoke={canRevoke && !frozen} beyondRead={githubBeyondRead} {frozen} />
          {:else}
            <div class="reads">
              {#each accounts as a (a.id)}
                {#if a.read_write}
                  <!-- One read and one write permission: no access, read only, or read and write. -->
                  <AccessChoice {agentName} account={a} {canAsk} canRevoke={canRevoke && !frozen} {frozen} />
                {:else}
                  <ReadChoice
                    {agentName}
                    account={a}
                    label={several ? a.name : null}
                    {canAsk}
                    canRevoke={canRevoke && !frozen}
                    {frozen}
                  />
                {/if}
              {/each}
            </div>
            {#if v.id === GITHUB}
              {#each pendingAt(v).filter((r) => r.kind === REPOSITORIES) as r (r.id)}
                <p class="vendor__copy" role="status">{pickLine(r)}</p>
              {/each}
            {/if}
          {/if}
        </section>

        {#if held.length > 0 || asked.length > 0 || (canAsk && target)}
          <section class="block" aria-labelledby="write-{v.id}">
            <h4 class="block__title" id="write-{v.id}">Write permissions</h4>
            <p class="block__lead">{v.id === GITHUB ? "On the selected repositories. " : ""}Tick what the agent needs and send the request. A reviewer approves it.</p>
            {#if held.length > 0 || asked.length > 0}
              {@render heldTable(held, asked, canRevoke)}
            {/if}
            {#if canAsk && target}
              {@render accountPick(v, offered, target, "write")}
              {#key target.id}
                <PermissionRows {agentName} account={target} rows={target.write ?? []} {frozen} />
              {/key}
            {/if}
          </section>
        {/if}

        {#if takesChanges(v) || otherNames(v).size > 0}
          {@const how = howWrite(v)}
          {@const nothing = changes.approved.length + changes.pending.length + otherHeld.length + otherAsked.length === 0}
          <section class="changes" aria-labelledby="changes-{v.id}">
            <h4 class="changes__title" id="changes-{v.id}">{how.only ? "Write and other access" : "Approved changes"}</h4>
            {#if canAsk && how.only}
              <p class="changes__how">{how.line}</p>
              <AskAssistant {agentName} vendor={v.label} />
            {:else if how.only}
              <p class="changes__how">Requested by the agent's owner, through an assistant connected to this room.</p>
            {/if}
            {#if how.only}<h5 class="changes__sub">Approved and waiting</h5>{/if}
            {#if unheld}<p class="changes__note" role="note">{unheld}</p>{/if}
            {#if nothing}
              <p class="changes__none">{how.only ? "None yet." : "None."}</p>
            {:else if changes.approved.length + changes.pending.length > 0}
              <ul class="changes__list">
                {#each changes.approved as c (c.grant_id)}
                  <li class="changes__row">
                    <span class="changes__text">
                      <span class="changes__head">
                        <span class="changes__said">{c.said}{#if v.accounts.length > 1}{" "}on {c.where}{/if}</span>
                        {#if c.custom}<span class="changes__custom">Custom change</span>{/if}
                      </span>
                      <span class="changes__meta">{approvedLine(c)}</span>
                      <ReachLine reach={c.reach} notes={false} />
                      {@render opened(c)}
                    </span>
                    {#if canRevoke}
                      <button type="button" class="btn btn--quiet btn--danger" disabled={frozen || revoke.isPending} onclick={() => revokeChange(c)}>Revoke now</button>
                    {/if}
                  </li>
                {/each}
                {#each changes.pending as c (c.request_id)}
                  <li class="changes__row">
                    <span class="changes__text">
                      <span class="changes__head">
                        <span class="changes__said">{c.said}{#if v.accounts.length > 1}{" "}on {c.where}{/if}</span>
                        {#if c.custom}<span class="changes__custom">Custom change</span>{/if}
                      </span>
                      <span class="changes__meta">{waitingLine(c)}</span>
                      <ReachLine reach={c.reach} notes={false} />
                      {@render opened(c)}
                    </span>
                    {#if c.can_take_back}
                      <button type="button" class="btn btn--quiet changes__back" disabled={frozen || takeBack.isPending} onclick={() => takeBackChange(c)}>Take back</button>
                    {/if}
                  </li>
                {/each}
              </ul>
            {/if}
            {#if otherHeld.length > 0 || otherAsked.length > 0}
              <!-- A read permission Full read does not include, held or waiting: asked for through an assistant, by name. -->
              {@render heldTable(otherHeld, otherAsked, canRevoke)}
            {/if}
            {#if canAsk && !how.only}
              <details class="changes__narrow">
                <summary>{how.line}</summary>
                <AskAssistant {agentName} vendor={v.label} />
              </details>
            {/if}
          </section>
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
        {@render heldTable(strayGrants, strayPending.filter((r) => r.kind !== REPOSITORIES), canRevoke)}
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
  .block { display: flex; min-width: 0; flex-direction: column; gap: var(--space-xs); padding: var(--space-sm) var(--space-md) var(--space-md); border-top: 1px solid var(--border); }
  .block:first-child { border-top: 0; }
  .block__title { margin: var(--space-2xs) 0 0; color: var(--ink); font-size: 0.95rem; font-weight: 600; }
  .block__lead { margin: 0; max-width: 60rem; color: var(--ink); font-size: 0.875rem; line-height: 1.45; }
  .block__more { color: var(--ink); font-size: 0.875rem; }
  .block__more > summary { width: fit-content; cursor: pointer; text-decoration: underline; text-underline-offset: 0.2em; }
  .block__more[open] > summary { margin-bottom: var(--space-2xs); }
  .reads { display: flex; flex-direction: column; }
  .accounts { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs) var(--space-md); min-width: 0; margin: 0; padding: 0; border: 0; color: var(--ink); font-size: 0.9rem; }
  .accounts__title { padding: 0; font-weight: 600; }
  .accounts__one { display: inline-flex; align-items: center; gap: var(--space-xs); cursor: pointer; }
  .accounts--many .field__input { width: auto; min-width: 14rem; }
  .vendor__table { margin: 0; border: 0; }
  .vendor__table th { padding-left: 0; padding-right: var(--space-md); }
  .vendor__table td { padding-left: 0; padding-right: var(--space-md); color: var(--ink); font-size: 0.9rem; }
  .vendor__table tbody tr:last-child td { border-bottom: none; }
  .vendor__waiting td { color: var(--ink); }
  .vendor__by { color: var(--ink); font-size: 0.85rem; }
  .changes { display: flex; flex-direction: column; gap: var(--space-xs); padding: var(--space-md); border-top: 1px solid var(--border); }
  .changes__title { margin: 0; color: var(--ink); font-size: 0.95rem; font-weight: 600; }
  .changes__none { margin: 0; color: var(--ink); font-size: 0.9rem; }
  .changes__note { margin: 0; max-width: 60rem; padding: var(--space-xs) var(--space-sm); border: 1px solid var(--warn); border-radius: var(--radius-sm); color: var(--ink); font-size: 0.875rem; line-height: 1.45; }
  .changes__list { display: flex; flex-direction: column; margin: 0; padding: 0; list-style: none; }
  .changes__row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-md); padding: var(--space-xs) 0; border-bottom: 1px solid var(--border); }
  .changes__row:last-child { border-bottom: 0; }
  .changes__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .changes__said { color: var(--ink); font-size: 0.9rem; font-weight: 600; overflow-wrap: anywhere; }
  .changes__meta { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  /* Quiet, and still in ink: it sits where Revoke now sits on an approved change. */
  .changes__back { color: var(--ink); }
  .changes__head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.2rem var(--space-sm); }
  .changes__custom { padding: 0.05rem 0.5rem; border: 1px solid var(--warn); border-radius: var(--radius-pill); color: var(--ink); font-size: 0.75rem; font-weight: 600; white-space: nowrap; }
  .changes__opens { color: var(--ink); font-size: 0.85rem; }
  .changes__opens > summary { width: fit-content; cursor: pointer; }
  .changes__opens[open] > summary { margin-bottom: var(--space-2xs); }
  .changes__how { margin: 0; max-width: 52rem; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .changes__narrow { color: var(--ink); font-size: 0.9rem; }
  .changes__narrow > summary { width: fit-content; cursor: pointer; text-decoration: underline; text-underline-offset: 0.2em; }
  .changes__narrow[open] > summary { margin-bottom: var(--space-xs); }
  .changes__sub { margin: var(--space-xs) 0 0; color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .vendor__copy { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .vendor__share { padding: var(--space-sm) var(--space-md); }
  .perm { font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600; }
  .perm--named { font-family: inherit; font-size: 0.9rem; }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  .tier { display: inline-block; padding: 0.05rem 0.45rem; border: 1px solid var(--border); border-radius: var(--radius-pill); font-size: 0.75rem; }
  .tier--mutate { border-color: var(--warn); }
  .tier--destroy { border-color: var(--danger, var(--warn)); }
  .repos { display: inline-block; margin-left: var(--space-xs); color: var(--muted); font-size: 0.8rem; }
  .repos__summary { cursor: pointer; }
  .repos__list { margin: var(--space-2xs) 0 0; padding-left: 1.1rem; }
  .repos__list code { font-size: 0.8rem; }
  .btn--danger { color: var(--danger, inherit); }
</style>
