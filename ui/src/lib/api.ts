// Typed client over the kobo-api HTTP surface. Every function funnels its
// Response through `parse()`, which turns a non-2xx status into an ApiError
// (message taken from a JSON `{"error": "..."}` body when present, otherwise
// a readable fallback built from the status line) and turns a body that
// isn't valid JSON at all (an HTML proxy-error page, a plain-text 500 from
// some upstream that isn't kobo-api) into an ApiError too, instead of
// letting a raw SyntaxError leak out of `JSON.parse`.

import type { McpVendor } from "./admin/catalog";

/** Is the agent running right now, from the cluster (kobo_api.health):
 * `down` when its Deployment has fewer available pods than it wants, with
 * the count and the worst container's restarts and wait reason. `null`
 * until the room has asked, and never sent for an agent that is not
 * ready. Distinct from `status`, which is about setup, not today. */
export type AgentHealth = {
  state: "up" | "down";
  reason: string | null;
  checked_at: string;
  /** Mid-restart (2026-11-01): a change is being applied and the agent is
   * on its way back. Down and rolling is a restart, not an outage; up and
   * rolling is the moment before the old one goes. Older rooms omit it. */
  rolling?: boolean;
  /** When the agent last came back, null while it is not up. */
  ready_since?: string | null;
  /** The cluster could not be asked; `state` says up all the same. */
  unread?: boolean;
  /** The deployment's generation: every restart moves it on (2026-11-20). */
  generation?: number | null;
};

export type AgentSummary = {
  name: string;
  status: string;
  model: string;
  model_label: string;
  created_at: string;
  has_avatar: boolean;
  /** The picture's version (a short digest of its bytes), for a URL a browser
   * can keep (lib/portrait.ts). Null for a picture kept before versions,
   * which gets one the first time it is asked for. */
  avatar_version?: string | null;
  health?: AgentHealth | null;
  /** A change to this agent is still being built (2026-12-01): until it
   * lands the agent answers with what it had before, so the page says
   * Updating rather than Ready. True whoever made the change. Null while the
   * room is finding out for the first time; older rooms omit it. */
  building?: boolean | null;
  /** System tasks (the nightly learnings pass) that have failed several
   * runs in a row for this agent (issue #142). Older rooms omit it. */
  system_tasks_failing?: string[];
  /** The verified email that created this agent (access-control Task A2/
   * A3), `null` for a pre-A2 row or one created while IAP was off. Drives
   * the "Author: <email>" line on the card and detail Overview, and is the
   * OWNER half of the server's owner-or-operator mutation gate -- shown
   * here for information only, never itself a source of authority. */
  created_by: string | null;
  /** The agent's ACL namespace (access-control Task A2), distinct from
   * `team` (the skills-catalog capability axis) -- `null` until Task B2's
   * group picker starts sending one. Not yet rendered anywhere; carried
   * here so Task B2's visibility filter has it on the wire already. */
  group_name: string | null;
  /** Team-guide UI (team-guide spec 2026-09-14, Task 5): `"team_guide"` for
   * an archetype-deployed agent, `null` for an ordinary one. Alone this
   * says only "is a guide," never WHICH team's -- a guide's own
   * `group_name` above is forced to the commons, not the team it serves --
   * so `purpose_tags` (below) carries the actual tag pair callers match
   * against. */
  archetype: string | null;
  /** Free-form purpose chips, same shape/semantics as `AgentDetail`'s own
   * field -- present here too (as of the same task) so a client can run
   * the team-guide pre-check (does group X already have a guide?) off the
   * list it already holds, with no per-agent detail fetch. `[]` when none. */
  purpose_tags: string[];
  /** Connected agents (design 2026-09-21): `"composed"` for an agent the
   * room built and whose repo it owns, `"connected"` for a team's own repo
   * the room only deploys. Present on the list as well as the detail so a
   * card can carry the marker without a per-agent fetch. */
  kind: string;
  /** The agent's one-sentence capability line, same field `AgentDetail`
   * carries. OPTIONAL here, and absent from `GET /api/agents` as it
   * stands: the card asks for it first (`agentDescription`) and falls
   * through to the tags the list does send, so a server that starts
   * sending it upgrades every card with no change on this side. */
  capability?: string | null;
  /** The persona's name, same shape and the same story as `capability`
   * above: the card's second choice for its description line, absent from
   * the list route today. */
  persona?: string | null;
};

/** The two kinds of agent (`kobo_api/kinds.py`, connected-agents design
 * 2026-09-21), mirrored here verbatim: the server is authoritative for what
 * these strings mean, the UI only has to agree with it. Compared against
 * these constants, never truth-tested, so a later kind reads as `composed`
 * until it asks for its own treatment. */
export const KIND_COMPOSED = "composed";
export const KIND_CONNECTED = "connected";

/** How a connected agent runs, same mirroring as the kinds above.
 * `RUN_MODE_HEADLESS` is only accepted when the room has a class for it;
 * the scan says so (finding code `headless_unavailable`) rather than the
 * client guessing. */
export const RUN_MODE_HTTP = "http";
export const RUN_MODE_HEADLESS = "headless";

export type StepView = {
  name: string;
  label: string;
  status: string;
  error: string | null;
};

/** An agent's Slack channel list plus wiring state (two-lane Slack,
 * 2026-08-17) — always present on `AgentDetail`, unlike the old two-shape
 * `slack: {...} | null`. `app_id` stays `null` until an operator creates the
 * Slack app; `channels`/`state` reflect the saved channel list and wiring
 * status regardless of whether an app exists yet. `state` mirrors the
 * server's `derive_state`: `"idle"` (no channels, not wired), `"waiting"`
 * (channels saved but not yet wired, or wired with no channels left),
 * `"connected"` (channels saved AND wired). */
/** How Slack wakes the agent in a channel (2026-10-06): only an @-mention,
 * a mention and then the thread it started, or every message. */
export type SlackWake = "mention" | "thread" | "channel";

/** What another Slack app's @-mention may do (2026-11-17): answer from what
 * the agent knows, work with every tool a person's mention could, or get
 * no answer. Another app's message without a mention never reaches it. */
export type SlackBotMentions = "knowledge" | "full" | "off";

export type AgentSlack = {
  app_id: string | null;
  channels: string[];
  state: "idle" | "waiting" | "connected";
  wake: SlackWake;
  /** The emoji whose reaction also wakes the agent. Older rooms omit it. */
  wake_emoji?: string[];
  /** Whether its slash command is answered in public channels it is not in. */
  command_public?: boolean;
  /** What another app's mention may do. Older rooms omit it. */
  bot_mentions?: SlackBotMentions;
  /** Whether it may read the channels it is in. Older rooms omit it. */
  reads_channels?: boolean;
  /** False when the room has no Slack config-token store, so no app can
   * be created or reconnected from here (issue #262). */
  available: boolean;
  /** Whether this room makes Slack apps itself (issue #371): Slack then
   * lives on the Access tab and the Slack tab shows only for `legacy`. */
  relay: boolean;
  /** This agent has a Slack app from the Slack tab's paste flow (an
   * app-level token), so its Slack tab stays whatever `relay` says. */
  legacy: boolean;
};

/** The Access tab's Slack section (issue #371), `GET /api/agents/{name}/slack`:
 * `state` is `none` (no app yet), `created` (the app exists at Slack and
 * `install_url` is where the owner installs it) or `installed`. */
export type SlackAppView = {
  enabled: boolean;
  available: boolean;
  state: "none" | "created" | "installed";
  app_id: string | null;
  install_url: string | null;
  workspace: string | null;
  app_name: string | null;
  channels: string[];
  wake: SlackWake;
  /** The emoji whose reaction also wakes the agent, under Slack's own
   * names. Empty when no reaction wakes it. Older rooms omit it. */
  wake_emoji?: string[];
  /** Whether its slash command is answered in public channels it has not
   * been added to. Off until its owner turns it on. Older rooms omit it. */
  command_public?: boolean;
  /** What another app's mention may do: `knowledge` until its owner says
   * otherwise. Older rooms omit it. */
  bot_mentions?: SlackBotMentions;
  /** Whether it may read the messages and threads of the channels it is
   * in, beyond the conversation it was woken in. Older rooms omit it. */
  reads_channels?: boolean;
  legacy: boolean;
  /** A connected agent with no room-made app: it is on its team's own
   * Slack app (tokens under Secrets), or on none yet. */
  own_app?: boolean;
  /** Whether the room can make this agent a Slack app. False for a
   * connected agent that serves no port: the room hands Slack's messages
   * over HTTP, so it keeps its own app. Older rooms omit it. */
  room_app?: boolean;
  /** A connected agent's room-made app is wired by a pull request the room
   * opens and merges: `wired`, `waiting` (GitHub refused the merge; open,
   * with its link) or `owed` (closed, or never opened). Null for every other agent, and when the room could not
   * read the agent's files. */
  wiring?: { state: "wired" | "waiting" | "owed"; pull_request: string | null } | null;
  /** The build the Slack wiring started has not rolled yet: a mention cannot reach the agent. */
  rebuilding?: boolean;
  /** The app was installed before the room asked Slack for everything it
   * asks for today; its owner approves the rest once. Older rooms omit it. */
  update_due?: boolean;
};

export type AgentDetail = AgentSummary & {
  persona: string;
  /** The agent's directory team (persona-metadata plan, 2026-08-18) — the
   * create request no longer sends one (the create form asks only the
   * Group question; the server defaults "shared"), editable afterward
   * through Edit details/`patchAgentMetadata`. Always a slug
   * (`TEAM_SLUG_RE` server-side). */
  team: string;
  /** Free-form purpose chips (persona-metadata plan), persona-drafted at
   * create time with a deterministic fallback, editable afterward. Always
   * present, `[]` when none. */
  purpose_tags: string[];
  /** One plain sentence describing what this agent can actually do
   * (persona-metadata plan) — earned room-side once the agent first
   * reaches ready (after its hello step), `null` until then. Editable
   * afterward, plus Regenerate. */
  capability: string | null;
  /** Raw `agent.skills` DB entries, verbatim: a catalog pick carries
   * `team`/`sha`; a locally-authored guardrail skill carries neither (just
   * `source: "local"`) — see `AgentSkill` (the richer, server-normalized
   * shape `GET /api/agents/{name}/skills` serves) for the shape both are
   * mapped into elsewhere in this room. */
  skills: { name: string; sha?: string; team?: string; source?: string }[];
  repo_full_name: string | null;
  first_reply: string | null;
  error: string | null;
  steps: StepView[];
  slack: AgentSlack;
  /** Whether the Danger zone should render at all, false when an operator
   * config block hides destruction from this room entirely (see the
   * server's `_operator_block`). The route itself is the real enforcement
   * boundary, this is UX only. */
  destroy_visible: boolean;
  /** Count of pending learnings awaiting a verdict; the Learnings tab
   * badge reads this, never a client-side inference. */
  pending_learnings: number;
  /** Whether this caller may approve/deny learnings, computed server-side
   * by the decide gate (destroy_visible precedent): the panel hides its
   * verdict buttons off this; the route stays the real enforcement. */
  can_decide_learnings: boolean;
  /** The runtime this agent runs on (harness wave, 2026-09-23): what its
   * files say it is built on when the room has read them, else the room's
   * default resolved server-side. Absent on an older server. */
  runtime_image?: string;
  /** What the agent is built on right now, as the room read it from the
   * agent's files (2026-11-01). Null until the room has read them once
   * after boot; the Harness tab then says it is checking. The state line
   * compares THIS with `room_runtime_image`, never the resolved
   * `runtime_image`, which for an agent that follows the room is the
   * room's own pin and so always read "up to date". */
  built_runtime_image?: string | null;
  /** Whether the agent deliberately holds a runtime of its own instead of
   * following the room (2026-11-01). */
  runtime_pinned?: boolean;
  /** The runtime the room builds on today. Absent on an older server. */
  room_runtime_image?: string;
  /** Whether the agent may consult its colleagues (issue #131): `default`,
   * `roster-only` or `none`. Absent on an older server. */
  colleague_mode?: ColleagueMode;
  /** Memory in conversation (issue #615): whether the agent keeps what
   * people tell it in chat, whether its runtime can, and the first runtime
   * that does. Absent on an older server. */
  memory?: AgentMemory;
  /** Tools on demand: whether the agent is sent a service's tools only
   * when a task needs them. Absent on an older server. */
  tools_on_demand?: AgentToolsOnDemand;
  /** The identity the agent runs as: its Kubernetes service account and
   * the Google service account bound to it, plus the room's project. What
   * an access request to another project names. Absent on an older server. */
  identity?: AgentIdentity;
};

export type AgentMemory = {
  on: boolean;
  available: boolean;
  needs_runtime: string;
  /** Moving the agent to the room's runtime turns memory on by itself.
   * Absent on an older server. */
  with_update?: boolean;
};

/** The Harness tab's Tools on demand row. `on` is the switch. `off` says
 * why it is held whatever the switch says: the agent runs its own code, its
 * runtime is older than `min_runtime`, or its owner runs it on another
 * engine. `in_force` false means the agent has not restarted with what the
 * switch says yet (null while it is held). */
export type AgentToolsOnDemand = {
  on: boolean;
  off: "own_code" | "runtime" | "engine" | null;
  min_runtime: string;
  in_force: boolean | null;
};

export type AgentIdentity = {
  service_account: string;
  gsa_email: string;
  project: string;
  /** Nothing runs as `gsa_email`: it is the name Google Cloud's log records for the agent. */
  named_only?: boolean;
};

/** One catalog entry — a skill or a persona, both served by the same
 * shape (`GET /api/skills/catalog`, `GET /api/personas/search`). `sha`
 * is set for skills (their content's git blob sha); `builtin` is set for
 * personas (true for the shipped defaults, false/absent for user-created
 * ones). */
export type CatalogEntry = {
  id: string;
  name: string;
  description: string;
  team: string;
  tags: string[];
  sha?: string;
  builtin?: boolean;
  /** A skill the room copied from its publisher's own repository: the
   * vendor that publishes it, by id. Absent on every other skill. */
  publisher?: string;
  /** The vendors a skill is named for (a whole word of its id or name),
   * besides its publisher. Absent when there are none. */
  about?: string[];
};

/** The persona builder's form (Persona builder v2 addendum, then the
 * Persona v3 / teamless-create addendum) — posted verbatim as the body of
 * `POST /api/personas`. Four fields, matching the four fields the v3
 * preview actually shows: no `tags` (the server derives them from
 * name/who_they_are/what_they_do — `kobo_api.personas._derive_tags`), no
 * role/purpose/tone/tone_note (Rules absorbs what Boundaries used to), and
 * `team` (persona team scope): the group the persona is filed under,
 * picked on the builder's "Who is this persona for?" field. `"shared"` is
 * the commons; any other team takes membership (the server's team gate).
 * Optional on the type because the server still defaults an omitted key
 * to `"shared"` (`CreatePersonaRequest.team`). */
export type PersonaForm = {
  name: string;
  who_they_are: string;
  what_they_do: string;
  rules: string[];
  /** Create-flow polish (2026-08-28): tags persist from the draft or the
   * hand -- the server no longer derives any. */
  purpose_tags: string[];
  team?: string;
};

/** A drafted persona (`POST /api/personas/draft`): the four parts of the
 * builder's form, written in the house shape from whatever the person gave
 * as a starting point, a few sentences about the job or a whole document.
 * The server always answers: when the model is unavailable it falls back
 * to a stand-in made from the source
 * (`kobo_api.persona_draft.finalize_draft`) and says so with
 * `generated: false`, which the builder treats as no draft. `draftPersona`
 * below rejects only on a transport or route failure. */
export type PersonaDraft = {
  name: string;
  who_they_are: string;
  what_they_do: string;
  /** One line each, already cleaned of list markers. */
  rules: string[];
  /** Persona-drafted purpose chips (persona-metadata plan), ≤5, lowercased
   * and deduped server-side (`kobo_api.persona_draft.finalize_draft`) —
   * falls back to the persona's own derived tags when the model omits
   * them. The create station (CreateModal) pre-fills its chips editor from
   * this when the draft came from a persona actually built here; a
   * search-picked existing persona has no draft at all, so its chips start
   * empty instead. */
  purpose_tags: string[];
  /** False when the model had no say and the parts are the room's stand-in.
   * Absent on a room older than 2026-11-17, which reads as written. */
  generated?: boolean;
};

/** One name-suggestion card (create flow v2 "naming ceremony" addendum) —
 * the generator's best-effort candidate, or a pick from the deterministic
 * curated-pool fallback when the generator is down/unusable. `reason` is
 * already clamped to <=80 chars server-side (`kobo_api.namegen`'s
 * `_normalize_reason`) — nothing further to trim on this side. */
export type NameSuggestion = { name: string; reason: string };

export type OrgCheck = { id: string; label: string; ok: boolean; detail: string };

export type OrgStatus = { org: string | null; wired: boolean; checks: OrgCheck[] };

/** `GET /api/whoami`'s response (access-control Task A1, groups made real in
 * Task B2) — the verified identity this room already knows about the
 * caller. `email` is `null` whenever IAP isn't configured or verification
 * found no claim; `operator` is server-derived off `config.operators`,
 * never something the UI computes itself. `groups` is the caller's resolved
 * group membership when a directory resolver is wired, `[]` when the groups
 * feature isn't configured at all. `groups_unavailable` is true only when a
 * resolver IS wired but couldn't answer for this email right now (a
 * directory outage) — WATCH ITEM: no UI affordance keys off `operator`
 * either (a dev-parity room with no configured operators reads `false`
 * here while gates behave as if everyone were one) — every screen stays a
 * pure reflection of what the server's own routes actually do.
 *
 * `pending_group_requests` (shared-group + group-requests wave) is present
 * ONLY when the server has already decided the caller is an admin — absent
 * (not `0`) for everyone else. The group-requests admin card
 * (`GroupRequestsCard.svelte`) reads its PRESENCE and value directly,
 * deliberately never `operator` above, per the room's own watch item: no UI
 * surface may gate on `operator` for anything a dev room needs, but keying
 * a purely additive display off a field the server only ever populates for
 * admins is API-driven, not client-side gating. */
export type Whoami = {
  email: string | null;
  operator: boolean;
  groups: string[];
  groups_unavailable: boolean;
  pending_group_requests?: number;
  /** The account menu's two switches, both the server's call: the admin
   * panel is on for this room, and where Log out goes (null hides it). */
  admin_panel?: boolean;
  /** True when the permission service is on; the Harness then has no
   * Identity and access section (#292). */
  access_on?: boolean;
  /** True when the room holds a GitHub app for its own pull requests (skills,
   * tooling), from the room or the deployment config (#304). */
  github_available?: boolean;
  /** True when the room's runtime reads guardrails (issue #524): a persona's
   * rules then start each new agent's Guardrails list. */
  guardrails?: boolean;
  logout_url?: string | null;
};

/** A leak-safe reference to one side of an invite (access-control Task C1's
 * `_agent_ref`): a name plus that agent's group, nothing else -- the shape
 * every invite's `to_agent` renders through, since that side may sit
 * outside the caller's own visible set. */
export type InviteAgentRef = { name: string; group_name: string | null };

/** One cross-group colleagueship invite (`_invite_repr`, access-control
 * Task C1) -- `from_agent` is always a bare name (the caller of every route
 * that can see an invite at all already has full standing on that side);
 * `to_agent` is capped to `InviteAgentRef`. `status` moves pending ->
 * accepted/declined, or -> revoked from either pending or accepted. */
export type Invite = {
  id: number;
  from_agent: string;
  to_agent: InviteAgentRef;
  status: "pending" | "accepted" | "declined" | "revoked";
  requested_by: string | null;
  decided_by: string | null;
  created_at: string;
  decided_at: string | null;
};

/** One OTHER ready agent implicitly auto-paired with the viewed agent
 * through shared group membership (`kobo_api.main._team_pairs`, access-tab
 * refinement wave) -- read-only, never revocable (there's no invite behind
 * it to revoke). Note the field is `group`, not `group_name` like
 * `InviteAgentRef` -- a different route, a different (already-shipped)
 * server shape, not something this side gets to normalize away. */
export type TeamPair = { name: string; group: string | null };

/** One agent the viewed agent is paired with right now (`GET /api/agents/
 * {name}/pairs`, issue #289): ready, visible to the caller, and allowed to
 * share a thread with it. `via` says why: `group` is the automatic same-team
 * pair, `invite` an accepted request in either direction, `grant` an ask
 * permission approved in Review (issue #310). */
export type PairedAgent = { name: string; group: string | null; via: "group" | "invite" | "grant" };

/** `GET /api/agents/{name}/pairs`'s response. */
export type PairsResult = { pairs: PairedAgent[] };

/** One other READY agent the viewed agent could ask for colleague access
 * (`GET /api/agents/{name}/requestable`, access-tab refinement wave) --
 * capped to exactly these five fields, same card-metadata shape
 * `AgentSummary`/`AgentDetail` already expose, never status/owner/model.
 * `group` (not `group_name`) matches the route's own already-shipped
 * response shape. */
export type RequestableAgent = {
  name: string;
  group: string | null;
  team: string | null;
  capability: string | null;
  purpose_tags: string[];
};

/** One agent the viewed agent already has a pending or accepted invite
 * toward -- surfaced instead of a `RequestableAgent` row, with its group,
 * so the picker can show it in its team with its state rather than
 * silently omitting it. */
export type AlreadyRequested = { name: string; group: string | null; status: string };

/** `GET /api/agents/{name}/requestable`'s response. */
export type RequestableResult = {
  requestable: RequestableAgent[];
  already: AlreadyRequested[];
  /** Agents that exist but are not ready to be asked, with their state (#273). */
  not_ready?: { name: string; group: string | null; status: string }[];
  /** The group whose agents are already paired with this one and never
   * appear above: the team the picker leaves out. Null for an agent with no
   * group or one in the commons. */
  paired_group?: string | null;
};

/** One directory match (`GET /api/people/search`, access-tab refinement
 * wave) -- a name plus an email, nothing else. */
export type Person = { name: string; email: string };

/** `GET /api/people/search`'s response -- `unavailable` is present (and
 * true) only when the directory couldn't be searched at all (not
 * configured, or a live failure); a genuine zero-match search reads as a
 * plain `{people: []}`, no `unavailable` key, per the route's own fail-soft
 * contract. */
export type PeopleSearchResult = { people: Person[]; unavailable?: boolean };

/** `GET /api/agents/{name}/invites`'s response: every invite naming this
 * agent, split by which side it's on, plus `team_pairs` -- the OTHER ready
 * agents already auto-paired with it through shared group membership
 * (access-tab refinement wave), rendered as non-revocable rows ahead of the
 * accepted-invite pairs. */
export type InvitesResult = {
  incoming: Invite[];
  outgoing: Invite[];
  team_pairs: TeamPair[];
};

/** How far a per-person grant reaches (issue #309): `view` sees and chats,
 * `manage` also edits the agent as its owner would, short of destroying it. */
export type GrantRole = "view" | "manage";

/** One per-person grant (`GET/POST /api/agents/{name}/grants`) --
 * `added_by` is the verified email that created the grant, `null` for one
 * added while IAP was off. */
export type Grant = { email: string; role: GrantRole; added_by: string | null };

export type ChatMessage = { role: "user" | "agent"; text: string };

/** One line of the terminal's flattened colleague feed (`GET /api/
 * colleagues/feed`, terminal redesign) — the operator's ruling replaced the
 * old per-conversation card grid ("truncated text") with "a command line
 * terminal... showed all the conversations... in order... and the text in
 * full." `role` is `"ask"` (the caller's message; `from` is the caller's
 * display name, `to` the target) or `"reply"` (the target's answer; `from`/
 * `to` reversed) — the direction reversal is what lets the terminal color a
 * line by outgoing vs incoming. `text` is always the FULL, untruncated
 * message (never a snippet). `conversation_id` groups an ask with its own
 * reply; `ts` is the ISO-8601 timestamp the terminal renders as `HH:MM:SS`. */
export type ColleagueFeedEntry = {
  ts: string;
  conversation_id: string;
  from: string;
  to: string;
  role: "ask" | "reply";
  text: string;
};

/** `GET /api/colleagues/feed`'s response: every entry across every
 * conversation `agent` participates in, sorted ascending by `ts` (so the
 * terminal renders it top-to-bottom, oldest first, same reading order as a
 * real shell scrollback) and capped to the most recent 200 -- `truncated`
 * is true whenever more existed than that. */
export type ColleagueFeed = {
  entries: ColleagueFeedEntry[];
  truncated: boolean;
};

export class ApiError extends Error {
  status: number;
  /** The parsed JSON error body, when the response had one (`undefined` for
   * a non-JSON body). `.message` above already extracts `.error` from it
   * for the common case; this is for a route that puts something ELSE
   * alongside `error` a caller needs (team-guide spec 2026-09-14: the
   * duplicate-guide 409's `existing` agent name, for "Open {name}"). */
  body?: unknown;

  constructor(message: string, status: number, body?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

/**
 * Human-readable message for a thrown error — `error.message` when there is
 * one, else `fallback`. Shared by every page/component that renders a failed
 * query or mutation (Dashboard, AgentDetail, CreateModal) so the copy and
 * the cleanup below are applied uniformly instead of each callsite rolling
 * its own.
 *
 * Quoted tokens in the message have their surrounding quote marks stripped
 * for display — a backend message quoting a name as `'foo-bar'` (or
 * `"foo-bar"`) reads as `foo-bar`. This is token-scoped (a matched pair of
 * quotes, not every quote character): the single-quote pass only opens a
 * token at an apostrophe that isn't preceded by a letter, so a contraction
 * like "isn't" can't be mistaken for the start of a token — without that
 * guard, a message containing both a contraction and a quoted token (e.g.
 * `"that name isn't available: 'foo'"`) would pair the contraction's
 * apostrophe with the token's opening quote, mangling the contraction and
 * leaving a stray quote behind.
 */
export function errorMessage(error: unknown, fallback: string): string {
  const message = error instanceof Error ? error.message : fallback;
  return message
    .replace(/(?<![A-Za-z])'([^']*)'/g, "$1")
    .replace(/"([^"]*)"/g, "$1");
}

/** Extract a `.error` string from a parsed JSON body, if it has one. */
function errorMessageFrom(data: unknown): string | null {
  if (data !== null && typeof data === "object" && "error" in data) {
    const message = (data as { error: unknown }).error;
    if (typeof message === "string") {
      return message;
    }
  }
  return null;
}

/**
 * Read a fetch Response's body as text, then attempt to parse it as JSON.
 * Throws ApiError (with the response's status) whenever:
 *  - the status is not ok and the body has a JSON `{"error": "..."}` message
 *    (that message is used), or
 *  - the status is not ok and the body isn't JSON at all (proxy error pages,
 *    plain-text 5xx bodies) — falls back to the status line, or
 *  - the status is ok but the body still isn't valid JSON (unexpected, but
 *    surfaced clearly rather than as a raw SyntaxError).
 */
async function parse<T>(res: Response): Promise<T> {
  const text = await res.text();

  let data: unknown = undefined;
  let parseFailed = false;
  if (text.length > 0) {
    try {
      data = JSON.parse(text);
    } catch {
      parseFailed = true;
    }
  }

  if (!res.ok) {
    const message = parseFailed
      ? `${res.status} ${res.statusText}`.trim()
      : (errorMessageFrom(data) ?? `${res.status} ${res.statusText}`.trim());
    throw new ApiError(message, res.status, parseFailed ? undefined : data);
  }

  if (parseFailed) {
    throw new ApiError(
      `expected a JSON response, got: ${text.slice(0, 200)}`,
      res.status,
    );
  }

  return data as T;
}

/** `GET /api/agents`'s response (access-control Task B2): the CALLER's
 * visible agents (server-filtered, never the full table — the UI only
 * ever reflects `_visible_agents`' own decision), plus whether group-
 * derived visibility is degraded right now for them. `groups_unavailable`
 * true means a directory outage narrowed this list down to only what the
 * caller owns — the dashboard's banner (Dashboard.svelte) reads this
 * verbatim, never derives it from anything else. */
export type AgentListResult = { agents: AgentSummary[]; groups_unavailable: boolean };

export async function listAgents(): Promise<AgentListResult> {
  const res = await fetch("/api/agents");
  return parse<AgentListResult>(res);
}

/** `live`: this page is watching a restart, so the room asks the cluster
 * again when its reading is more than a few seconds old. */
export async function getAgent(name: string, live = false): Promise<AgentDetail> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}${live ? "?live=true" : ""}`);
  return parse<AgentDetail>(res);
}

export async function createAgent(body: {
  name: string;
  persona: string;
  /** The creating team — a slug, server-validated against `TEAM_SLUG_RE`,
   * rejected with the plain copy "that doesn't look like a team name" on
   * mismatch. Optional: the "team vs group" ruling retired the create
   * modal's own team picker (team is a derived marketplace fact, edited
   * later through Edit details, not a create-time choice), so this key is
   * never sent from the UI any more; the server's own default ("shared")
   * covers its absence exactly as it did before the picker briefly
   * existed. */
  team?: string;
  skills: { id: string; team: string }[];
  model: string | null;
  /** The helper model, one of `GET /api/catalog/helper-models`, or null for
   * no helper: the agent's own value. Left out, the agent follows the
   * room's default helper. */
  helper_model?: string | null;
  /** Purpose chips (persona-metadata plan) — normalized/capped (8)
   * server-side; an over-cap list (after de-dupe) 422s with "Eight tags at
   * most." */
  purpose_tags?: string[];
  /** The ACL namespace this agent belongs to (access-control Task B2,
   * always includes the commons as of the shared-group + group-requests
   * wave) — omitted (or `null`) only in the defensive case where
   * `GET /api/catalog/groups` came back `[]`; required and checked against
   * that same list once it has anything at all (the commons entry alone is
   * enough), both server-side (the real gate) and by the create modal's own
   * required `<select>` (UX only). */
  group_name?: string | null;
  /** Archetype create lane (team-guide spec 2026-09-14): set to
   * `"team_guide"` to deploy a team's guide instead of an ordinary agent —
   * the server then forces persona/tools/tags/visibility/skills and
   * ignores this request's own values for them (`persona` above is still
   * required by the request model, but ignored on this path; the UI sends
   * `"helpful-generalist"`). Omitted for every ordinary create. */
  archetype?: string;
  /** Optional style overlay for a `"team_guide"` archetype (style-not-
   * identity — see `kobo_api/archetypes.py`): "name a famous person,
   * artist, or regional character your guide should sound like." Ignored
   * outside the archetype path. Server rejects over 120 chars. */
  voice?: string;
}): Promise<{ name: string; status: string }> {
  const res = await fetch("/api/agents", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<{ name: string; status: string }>(res);
}

/** One thing the scan found, as `kobo_api/connect_scan.py` serves it: a
 * `code` for this client to key on (the only one it does key on today is
 * `headless_unavailable`, which disables the second run-mode option) and a
 * `message` a person reads. The message is the server's own words, shown
 * verbatim -- the same sentence arrives in a scan report and in the connect
 * route's own refusal, so it is never reworded here. */
export type ScanFinding = { code: string; message: string };

/** `POST /api/connect/scan`'s response. `blockers` empty means Connect may
 * go ahead; `warnings` are true things about the repository its owner may
 * still choose. `adds` is everything the room will ever write into the
 * repository, and `adds_preamble` the sentence about the one thing the room
 * cannot check (who owns it). `repo` is GitHub's own spelling once it has
 * answered, so a repository named in one case cannot become two rows. */
export type ScanReport = {
  blockers: ScanFinding[];
  warnings: ScanFinding[];
  adds: string[];
  adds_preamble: string;
  repo: string;
  /** The name the repository already deploys under (its base Deployment's
   * own name), or null when it has none. A connected repository keeps its
   * own name: the form takes this as the Name and locks the field, and the
   * scan lists any other name among the blockers. */
  repo_name: string | null;
  repo_service_account: string | null;
  /** How the agent runs, decided by the scan from the repository: "http"
   * when it listens on a port, "headless" when it does not. */
  run_mode: string;
};

/** The three fields the scan reads: the repository, the name it checks
 * against the room, and how the agent runs. `group_name` rides along
 * because the scan reads private repositories with the room's own
 * credentials and is gated by the same group check the connect is. */
export type ScanRepoBody = {
  repo: string;
  name: string;
  group_name?: string | null;
};

/** The connect body: the scan's fields plus the names of Kubernetes
 * Secrets the owner will create in the agent's namespace (names only, at
 * most 8 -- the room holds no connected agent's secrets), plus the
 * caller's word that they may connect this repository. */
export type ConnectAgentBody = ScanRepoBody & {
  secret_names: string[];
  confirm_repo_owner: boolean;
};

/** One row in the Repository field's typeahead: a repository the room's
 * GitHub App can already reach. `private` is shown as a one-word marker so
 * a person knows which of two similarly named repositories they are
 * pointing at. The name and that marker are the whole row, and the whole
 * response: the connect route reads GitHub's own answer for everything
 * else rather than a browser's copy of it. */
export type ConnectRepoOption = {
  full_name: string;
  private: boolean;
};

/** `GET /api/connect/repos`'s answer: the rows to show, whether more
 * matched than came back, and how many repositories the room reaches in
 * all. `total` is on every answer and is what the field's footer says out
 * loud; it counts what could be connected, so nothing archived is in it. */
export type ConnectRepoMatches = {
  repos: ConnectRepoOption[];
  truncated: boolean;
  total: number;
};

/** `GET /api/connect/repos`: the repositories the room's GitHub App
 * installation can reach whose name starts with (or contains) `q`. An
 * empty `q` is answered too, with the few pushed to most recently: a
 * person who has not typed yet still needs to see that the room can
 * already reach their work. */
export async function searchConnectRepos(q: string): Promise<ConnectRepoMatches> {
  const res = await fetch(`/api/connect/repos?q=${encodeURIComponent(q)}`);
  return parse<ConnectRepoMatches>(res);
}

export async function scanRepo(body: ScanRepoBody): Promise<ScanReport> {
  const res = await fetch("/api/connect/scan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<ScanReport>(res);
}

/**
 * `POST /api/agents/connect`: takes on a repository a team already owns.
 * 201 `{name, status}` on success. The refusals a caller has to tell apart
 * all arrive as an `ApiError` through `parse`: 422 carries `blockers`
 * (a `ScanFinding[]`, on `ApiError.body`) when the server's own re-scan
 * found something the browser's report did not, 409 means the name was
 * taken between the scan and now, 429 means too many scans, 502 means
 * GitHub could not be read. Every one of them carries the server's `error`
 * sentence, which is what the form shows.
 */
export async function connectAgent(
  body: ConnectAgentBody,
): Promise<{ name: string; status: string }> {
  const res = await fetch("/api/agents/connect", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<{ name: string; status: string }>(res);
}

/**
 * `POST /api/agents/{name}/convert-to-connected`: says out loud that the
 * room no longer edits an agent it once composed. Operator-only (403
 * otherwise), and only for a ready or failed agent that is not already
 * connected (409 otherwise); 422 when the run mode is one the room does not
 * have. Every refusal arrives as an `ApiError` through `parse`, carrying
 * the server's own sentence, which is what the page shows.
 */
export async function convertToConnected(
  name: string,
  runMode: string,
): Promise<{ name: string; kind: string; run_mode: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/convert-to-connected`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run_mode: runMode }),
    },
  );
  return parse<{ name: string; kind: string; run_mode: string }>(res);
}

export async function retryAgent(name: string): Promise<void> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/retry`, {
    method: "POST",
  });
  await parse(res);
}

/**
 * `DELETE /api/agents/{name}`: starts (or resumes) the four-step destroy
 * ledger. 202 `{"status": "destroying"}` on success; safe to call again
 * while a prior destroy is still running or has failed a step ("Destroy
 * again" is the same call, resume is entirely server-side). The server
 * rejects with 403 (non-operator), 404 (unknown agent), or 409 (the agent
 * is still being created), all surfaced as an `ApiError` through `parse`,
 * same as every other mutation in this file.
 */
export async function destroyAgent(name: string): Promise<{ status: string }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}`, {
    method: "DELETE",
  });
  return parse<{ status: string }>(res);
}

/** One model the room offers. With the room's model gateway on (kobo#390)
 * each entry also says which cloud serves it (`provider_label`), what the
 * gateway calls it, and whether it can be picked right now; `reason` says
 * why not. Without the gateway only the first four fields are present. */
export type CatalogModel = {
  id: string;
  label: string;
  family?: string | null;
  tier?: string | null;
  provider?: string;
  provider_label?: string;
  /** The short word after the name (kobo#405): where the model comes from (GCP, AWS, Azure, Self-hosted). */
  provider_tag?: string;
  gateway_model?: string;
  available?: boolean;
  reason?: string | null;
};

export type ModelsCatalog = {
  models: CatalogModel[];
  /** The model a new agent gets when none is picked; null when the gateway
   * is on and no connected cloud serves one. */
  default: string | null;
  /** True when the list came from the connected clouds. */
  gateway?: boolean;
};

/** `GET /api/catalog/models` — the one catalog endpoint that survived the
 * move to search: skills and personas are now `searchSkills`/`searchPersonas`
 * below, but the model list is small and fixed, so it's still fetched
 * whole. */
export async function fetchModels(): Promise<ModelsCatalog> {
  const res = await fetch("/api/catalog/models");
  return parse<ModelsCatalog>(res);
}

/** The room's setup form (`GET /api/setup`): whether the room still has no
 * model, whether this person may give it one, and the places the form
 * offers. `key` says whether a place takes an API key. */
export type SetupPlace = {
  id: string;
  label: string;
  address: string;
  key: "none" | "needed" | "optional";
  /** Which of the form's two ways the place is behind: a key from a company,
   * a model server on this machine, or an address the person types. */
  kind: "key" | "local" | "address";
  /** How the company's keys begin, and where a person makes one. */
  key_prefix: string;
  key_url: string;
};
export type SetupState = { needed: boolean; admin: boolean; admin_panel: boolean; places: SetupPlace[]; held?: string[] };
export type SetupFound = { address: string; host: string; models: string[]; suggested: string | null };
export type SetupLocal = SetupFound & { id: string; label: string };
export type SetupDone = { connection: string; offered: string[]; failed: { name: string; reason: string }[] };

export async function fetchSetup(): Promise<SetupState> {
  const res = await fetch("/api/setup");
  return parse<SetupState>(res);
}

/** Ask an address what models it serves. Nothing is kept. */
export async function findSetupModels(input: { place: string; address: string; key: string }): Promise<SetupFound> {
  const res = await fetch("/api/setup/models", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return parse<SetupFound>(res);
}

/** Look for a model server on the machine the room runs on. */
export async function lookForLocalModels(): Promise<SetupLocal[]> {
  const res = await fetch("/api/setup/local");
  return (await parse<{ found: SetupLocal[] }>(res)).found;
}

/** Connect the place and offer the chosen models. */
export async function finishSetup(input: { place: string; address: string; key: string; models: string[] }): Promise<SetupDone> {
  const res = await fetch("/api/setup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return parse<SetupDone>(res);
}

/** `GET /api/guide`: the room's own user guide, every section with its
 * markdown body, in reading order. One packaged source serves this page and
 * the `kobo_guide` MCP tool, so the two never drift. */
export type GuideSection = { id: string; title: string; summary: string; body: string };

export async function fetchGuide(): Promise<{ sections: GuideSection[] }> {
  const res = await fetch("/api/guide");
  return parse<{ sections: GuideSection[] }>(res);
}

/** `GET /api/mcp/connection`: where a person's own assistant connects to the
 * room. `mode` is how the room knows who the assistant acts for; `url` and
 * `command` are missing when the room does not serve assistants, or serves
 * them only on the computer it runs on and this page was opened elsewhere. */
export type McpConnection = {
  mode: "off" | "local" | "session" | "proxy" | "external";
  note: string;
  url?: string;
  command?: string;
};

export async function fetchMcpConnection(): Promise<McpConnection> {
  const res = await fetch("/api/mcp/connection");
  return parse<McpConnection>(res);
}

/** `GET /api/catalog/observability` (Task 4 of the observability-catalog
 * addendum) -- the org's dashboard base URL + project, both `null` unless
 * the room config carries both keys. A caller builds one agent's dashboard
 * link itself (`${url}/projects/${project}/dashboards/${agent.name}-agent-
 * health`, the fixed URL shape the addendum specifies) only when both come
 * back non-null; either alone isn't enough to construct a working link. */
export async function fetchObservability(): Promise<{
  url: string | null;
  project: string | null;
}> {
  const res = await fetch("/api/catalog/observability");
  return parse<{ url: string | null; project: string | null }>(res);
}

/** `GET /api/catalog/groups` (access-control Task B2, sectioned by the
 * shared-group + group-requests wave, extended by the create-modal
 * non-engineering-wing ruling) -- the room's named ACL namespaces, config
 * names only (never the Okta group names the server maps them to
 * internally). `kind` is `"shared"` for the one commons entry (always
 * first, always present, even when the room has named no groups at all --
 * usable by every signed-in caller regardless of directory config),
 * `"engineering"` for one of the room's own configured groups, or
 * `"non-engineering"` for a configured group that renders in the dropdown's
 * separate non-engineering wing instead (`GroupChoice.kind` on the server).
 * The create modal's group `<select>` sections on this field rather than
 * hardcoding the commons entry's name client-side. `[]` is still possible
 * in a malformed/stubbed response; the create modal treats that
 * defensively as "no picker at all," same as before this wave. */
export type GroupOption = {
  name: string;
  kind: "shared" | "engineering" | "non-engineering";
  /** Where the caller stands, the server's call: `member` when they are in
   * the group, `deployable` when the create gate would let them put a new
   * agent there (their own groups, or any group for a room admin). The
   * menus list `member` rows first and grey out a row that is not
   * `deployable`. */
  member?: boolean;
  deployable?: boolean;
};

export async function fetchGroups(): Promise<GroupOption[]> {
  const res = await fetch("/api/catalog/groups");
  const data = await parse<{ groups: GroupOption[] }>(res);
  return data.groups;
}

/** One row of the group-requests queue (shared-group + group-requests wave)
 * — the dropdown's escape hatch for "my team's group isn't listed," and the
 * admin card's (`GroupRequestsCard.svelte`) own list shape. `requested_by`/
 * `decided_by` are verified emails, `null` when IAP was off at the time.
 * `note` is `null` when the requester left it blank. Mirrors
 * `kobo_api.main._group_request_repr` verbatim. */
export type GroupRequest = {
  id: number;
  group_name: string;
  requested_by: string | null;
  note: string | null;
  status: "pending" | "done" | "declined";
  decided_by: string | null;
  created_at: string;
  decided_at: string | null;
};

/**
 * `POST /api/group-requests` — any signed-in caller may file one (no
 * owner/operator gate beyond the app-wide IAP middleware). `note` is only
 * sent when non-empty; the server's own field is optional and defaults to
 * `None`. 422 on an empty/over-100-char name, 409 when an equivalent
 * (case-insensitive, trimmed) request is already pending — the create
 * modal's mini-form (CreateModal.svelte) treats that status specifically as
 * "Already requested," not a generic error.
 */
export async function requestGroup(
  groupName: string,
  note?: string,
): Promise<GroupRequest> {
  const res = await fetch("/api/group-requests", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(
      note ? { group_name: groupName, note } : { group_name: groupName },
    ),
  });
  return parse<GroupRequest>(res);
}

/** `GET /api/group-requests` — admin only server-side (`_is_admin`,
 * no dev-parity "unconfigured room" escape hatch — see the API's own doc
 * comment on `_group_requests_admin_block`). Newest first, already sorted
 * server-side. */
export async function fetchGroupRequests(): Promise<GroupRequest[]> {
  const res = await fetch("/api/group-requests");
  const data = await parse<{ requests: GroupRequest[] }>(res);
  return data.requests;
}

/**
 * `POST /api/group-requests/{id}/done` or `/declined` — admin only,
 * same gate as `fetchGroupRequests`. "done" only closes kobo's own loop; the
 * admin is expected to have already added the group to org config out of
 * band (the route never touches org config itself). 404 for an unknown id,
 * 409 if the request isn't currently pending.
 */
export async function decideGroupRequest(
  id: number,
  action: "done" | "declined",
): Promise<GroupRequest> {
  const res = await fetch(`/api/group-requests/${encodeURIComponent(String(id))}/${action}`, {
    method: "POST",
  });
  return parse<GroupRequest>(res);
}

/** Builds a `?q=...&team=...` query string: `q` is always present (even
 * empty), `team` is omitted entirely when null. Shared by the two catalog
 * search endpoints below. */
function searchQueryString(q: string, team: string | null): string {
  const params = new URLSearchParams();
  params.set("q", q);
  if (team !== null) {
    params.set("team", team);
  }
  return params.toString();
}

/** Every skill an agent can be given (`GET /api/skills/catalog`), by name.
 * One answer for the whole catalogue: the Skills tab keeps it and searches
 * it in the page (`lib/skillSearch`), so typing asks the room nothing. The
 * room sends it with an ETag, so asking again for one that has not changed
 * costs a 304 and no body. */
export async function fetchSkillsCatalogue(): Promise<SkillsCatalogue> {
  const res = await fetch("/api/skills/catalog");
  const data = await parse<Partial<SkillsCatalogue>>(res);
  return { skills: data.skills ?? [], connected: data.connected ?? [], publishers: data.publishers ?? {} };
}

/** The room's own skills catalogue, the picker's Company skills, with the
 * vendors the room holds a connection to (`connected`, by id) and the name
 * of every vendor the answer mentions (`publishers`). */
export type SkillsCatalogue = {
  skills: CatalogEntry[];
  connected: string[];
  publishers: Record<string, string>;
};

/** One skill of a publisher the room offers (`GET /api/skills/vendor`): where
 * the room read it (`source`, the id of the source, and `path`, the skill's
 * folder there), who publishes it (`publisher`, the id of the offered row,
 * and `vendor`), whether that is its publisher's own repository (`verified`),
 * its licence and what a person may do with it (`terms`: `link` cannot be
 * added), and the commit the room read it at with the page that shows it. */
export type VendorSkill = {
  id: string;
  name: string;
  description: string;
  source: string;
  path: string;
  publisher: string;
  vendor: string;
  verified: boolean;
  repo: string;
  license: string;
  terms: SkillTerms;
  files: number;
  scripts: number;
  commit: string;
  page: string;
  about: string[];
};
/** A publisher an admin offers, as the picker's Vendor skills names it. */
export type OfferedPublisher = { id: string; name: string; vendor: string; verified: boolean; count: number };
/** The picker's Vendor skills: the publishers an admin offers and every
 * skill they hold. Both empty until an admin offers one. */
export type VendorSkills = { publishers: OfferedPublisher[]; skills: VendorSkill[] };

export async function fetchVendorSkills(): Promise<VendorSkills> {
  const res = await fetch("/api/skills/vendor");
  const data = await parse<Partial<VendorSkills>>(res);
  return { publishers: data.publishers ?? [], skills: data.skills ?? [] };
}

/** One offered skill's instructions and file names, from the room's own copy. */
export async function fetchVendorSkillPreview(source: string, path: string): Promise<CommunitySkillPreview> {
  const q = new URLSearchParams({ source, path });
  const res = await fetch(`/api/skills/vendor/preview?${q.toString()}`);
  return parse<CommunitySkillPreview>(res);
}

/** A skill suggested for an agent: the vendor it is suggested for and why,
 * `publisher` (that vendor publishes it) or `name` (it is named for that
 * vendor). `lane` says which of the picker's two lists it is from. */
export type SuggestedSkill = { for: string; by: "publisher" | "name" } & (
  | (CatalogEntry & { lane: "company" })
  | (VendorSkill & { lane: "vendor" })
);
/** `GET /api/agents/{name}/skills/suggested`: the vendors behind the
 * connections the agent holds something on, and the skills for them the
 * agent does not carry yet, the vendors' own first. */
export type SuggestedSkills = { connections: { id: string; name: string }[]; skills: SuggestedSkill[] };

export async function fetchSuggestedSkills(name: string): Promise<SuggestedSkills> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/skills/suggested`);
  const data = await parse<Partial<SuggestedSkills>>(res);
  return { connections: data.connections ?? [], skills: data.skills ?? [] };
}

/** Which personas a search covers (persona team scope): `"mine"` is the
 * shared ones plus those filed under the caller's own groups (an operator
 * sees all), `"all"` is the whole catalog. A filter, not access control. */
export type PersonaScope = "mine" | "all";

export async function searchPersonas(
  q: string,
  team: string | null,
  scope: PersonaScope = "mine",
): Promise<CatalogEntry[]> {
  const params = new URLSearchParams(searchQueryString(q, team));
  params.set("scope", scope);
  const res = await fetch(`/api/personas/search?${params.toString()}`);
  const data = await parse<{ results: CatalogEntry[] }>(res);
  return data.results;
}

/** One whole persona (`GET /api/personas/{id}`) — the catalog entry a
 * search result already carries, plus the stored persona.md read back
 * apart server-side (`kobo_api.personas.parse_persona_body`). What the
 * hover card in the create dialog's persona list shows.
 *
 * `what_they_do` is cut at 4000 characters, with `truncated` saying so —
 * the card fades after about a dozen lines anyway and links to the full
 * persona. A packaged built-in has no sections in its file, so both prose
 * fields come back as the catalog's one-line description instead, and
 * `rules` is empty. `created_by`/`created_at` are null when the stored
 * object carries no metadata to read them from. `full` asks for all of
 * `what_they_do`, which is what the edit form needs: saving a cut text
 * would cut the persona. */
export type PersonaDetail = {
  id: string;
  name: string;
  team: string;
  builtin: boolean;
  tags: string[];
  who_they_are: string;
  what_they_do: string;
  rules: string[];
  created_by: string | null;
  created_at: string | null;
  truncated: boolean;
  /** False when the room would refuse an edit whoever asked: a built-in,
   * or text that was not written with the persona form (a team guide), so
   * the form could not read it back. Absent on an older room. */
  editable?: boolean;
};

/** `GET /api/personas/{id}` — see `PersonaDetail`. Ungated, same as
 * `searchPersonas`; an archived or unknown id answers 404. */
export async function fetchPersona(id: string, full = false): Promise<PersonaDetail> {
  const res = await fetch(`/api/personas/${encodeURIComponent(id)}${full ? "?full=true" : ""}`);
  return parse<PersonaDetail>(res);
}

/** What an edit may change: the text. The name, the group and the tags
 * stay (a move is `movePersona`). */
export type PersonaUpdate = {
  who_they_are: string;
  what_they_do: string;
  rules: string[];
};

/** `PUT /api/personas/{id}` — rewrites one persona's text. The people who
 * may move a persona may edit it (its maker, a member of its group, an
 * operator); a built-in is never edited. A refusal is a 403 `{error}`, a
 * text too thin to work from a 422 `{error}`. Agents already made keep the
 * persona they were made with. */
export async function updatePersona(id: string, body: PersonaUpdate): Promise<CatalogEntry> {
  const res = await fetch(`/api/personas/${encodeURIComponent(id)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<CatalogEntry>(res);
}

/** `GET /api/agents/{name}/persona` (2026-11-20): the persona one agent runs,
 * read from its own `bundle/persona.md`. Exactly in the house shape
 * (`house_shape`) it comes in parts, with any rules the file still holds;
 * otherwise the whole `text`, so an edit never drops what a form would not
 * show. `sha` is the version a save names as `base_sha`. `rules_in_persona`
 * is false when the agent's rules live in its Guardrails, so the editor
 * offers no rules then. `can_edit_source` says the caller may also save an
 * edit to the catalog persona it was made from. */
export type AgentPersona = {
  persona: string;
  sha: string;
  house_shape: boolean;
  who_they_are: string | null;
  what_they_do: string | null;
  rules: string[];
  text: string | null;
  rules_in_persona: boolean;
  can_edit: boolean;
  can_edit_source: boolean;
};

export async function getAgentPersona(name: string): Promise<AgentPersona> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/persona`);
  return parse<AgentPersona>(res);
}

/** What Edit persona sends: the parts of a house-shape persona (`rules` only
 * while they live in it), or the whole `text` of one that is not, with the
 * `sha` it was read at. */
export type AgentPersonaEdit = (
  | { who_they_are: string; what_they_do: string; rules?: string[] }
  | { text: string }
) & { base_sha: string | null };

/** `PUT /api/agents/{name}/persona/text`: rewrites the agent's own persona;
 * the agent restarts with it. Answers the commit to watch, like other saves
 * that rebuild the agent. The catalog persona stays as it was. A 409 means
 * the file moved since `base_sha`: read it again and make the change again. */
export async function editAgentPersona(
  name: string,
  body: AgentPersonaEdit,
): Promise<{ persona: string; sha: string }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/persona/text`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<{ persona: string; sha: string }>(res);
}

/** One archived persona (`GET /api/personas/archived`, hardening wave archive
 * lane) — the same raw index-entry shape `searchPersonas` already projects
 * into `CatalogEntry`, plus `archived: true`. Archived is presence-based
 * server-side (`kobo_api.personas.set_persona_archived`): an active entry
 * never carries the key at all, so this listing only ever carries `true`. */
export type ArchivedPersona = CatalogEntry & { archived: true };

/**
 * `GET /api/personas/archived` — every archived persona, ungated (deliberate
 * parity with `searchPersonas` above, likewise readable by any signed-in
 * caller regardless of team membership — see `kobo_api.main.
 * archived_personas_route`'s own doc comment). The active `searchPersonas`
 * list already excludes anything archived at ingest time, so this is the
 * only place an archived persona is visible at all — the "Show archived"
 * toggle's own list.
 */
export async function archivedPersonas(): Promise<ArchivedPersona[]> {
  const res = await fetch("/api/personas/archived");
  const data = await parse<{ personas: ArchivedPersona[] }>(res);
  return data.personas;
}

/**
 * `POST /api/personas/{id}/archive` — archives one persona (hardening wave:
 * archive, not delete — the persona.md object is never touched, and
 * unarchive restores full standing). The gate is server-enforced
 * (`kobo_api.main._persona_archive_gate`): builtin or team "shared" is
 * operator-only; any other team takes a member of that team, or an
 * operator. A refusal surfaces as a 403 `{error}` naming the requirement,
 * through `parse` same as every other mutation here; 404 for an unknown id,
 * 502/503 on storage or an unwired catalog.
 */
export async function archivePersona(id: string): Promise<ArchivedPersona> {
  const res = await fetch(`/api/personas/${encodeURIComponent(id)}/archive`, {
    method: "POST",
  });
  return parse<ArchivedPersona>(res);
}

/** `POST /api/personas/{id}/unarchive` — the reverse of `archivePersona`,
 * same gate. The returned entry no longer carries `archived` at all
 * (presence-based flag, popped server-side on unarchive rather than set to
 * false). */
export async function unarchivePersona(id: string): Promise<CatalogEntry> {
  const res = await fetch(`/api/personas/${encodeURIComponent(id)}/unarchive`, {
    method: "POST",
  });
  return parse<CatalogEntry>(res);
}

/** `PATCH /api/personas/{id}` — re-files one persona under `team`. Two
 * server gates: the caller may move it (its maker, a member of its current
 * team, or an operator; built-ins never move), and may file it there (the
 * create route's own team gate). A refusal is a 403 `{error}` naming which,
 * through `parse`. Only the team changes. */
export async function movePersona(id: string, team: string): Promise<CatalogEntry> {
  const res = await fetch(`/api/personas/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ team }),
  });
  return parse<CatalogEntry>(res);
}

/** `GET /api/personas/movable` — the ids of the personas this caller may
 * re-file, worked out server-side so the persona sheet never copies the
 * rule. */
export async function movablePersonas(): Promise<string[]> {
  const res = await fetch("/api/personas/movable");
  const data = await parse<{ ids: string[] }>(res);
  return data.ids;
}

export async function fetchTeams(): Promise<string[]> {
  const res = await fetch("/api/catalog/teams");
  const data = await parse<{ teams: string[] }>(res);
  return data.teams;
}

/** The distinct skill-owner teams plus the server's own default
 * (`GET /api/teams`, persona-metadata plan Task 1) — a DIFFERENT endpoint
 * from `fetchTeams`/`/api/catalog/teams` above, which spans every catalog
 * kind (skills and personas) for filtering a catalog search. This one is
 * skill-owner-only, meant for "which team does this agent belong to": the
 * Edit details modal reads it (the create form stopped asking; team
 * defaults server-side and derives from the agent's skills). A
 * newly-published owner appears here without a room change, same
 * TTL-refresh hook every other catalog route shares. */
export type TeamOptions = { teams: string[]; default: string };

export async function fetchTeamOptions(): Promise<TeamOptions> {
  const res = await fetch("/api/teams");
  return parse<TeamOptions>(res);
}

/**
 * `POST /api/personas/draft` — drafts a persona from `job`: a few sentences
 * about the work, or notes or a document the person already has. `rules`
 * are any the person typed themselves, for the draft to keep. Nothing is
 * created here; `createPersona` below is the only call that writes.
 */
export async function draftPersona(
  job: string,
  rules: string[],
): Promise<PersonaDraft> {
  const res = await fetch("/api/personas/draft", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job, rules }),
  });
  return parse<PersonaDraft>(res);
}

/** `POST /api/personas`. A name already taken is a 409 whose body says
 * where the existing persona is (`team`) and whether it is `archived`, so
 * the form can point at it. */
export async function createPersona(body: PersonaForm): Promise<CatalogEntry> {
  const res = await fetch("/api/personas", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<CatalogEntry>(res);
}

/** `POST /api/agents/name-suggestions`'s body (create-identity, Task 3's
 * route contract). `personaId`, when it resolves against the persona
 * catalog, makes the SERVER pull that persona's own real body (truncated)
 * and purpose tags in place of `whatTheyDo` -- an unresolved/absent id
 * falls back to `whatTheyDo` as submitted, so that field is always sent and
 * always non-empty regardless of which lane supplied it. `exclude` is every
 * name already offered this session (capped at 20 client-side, see
 * CreateModal's `offeredNames`); `round` is a monotonically increasing
 * "offer me more" counter that salts the server's fallback ordering. */
export type NameSuggestionsRequest = {
  whoTheyAre: string;
  whatTheyDo: string;
  personaId?: string | null;
  exclude?: string[];
  round?: number;
};

/**
 * `POST /api/agents/name-suggestions` — three name+reason candidates for
 * the agent being created. The server never fails to return three (a
 * curated fallback pool stands in when its generator errors out), so this
 * only ever rejects on a genuine transport/route failure. Wired as a query
 * factory (queries.ts's `nameSuggestionsQuery`), not a mutation, even
 * though the transport is POST — nothing is created or changed by calling
 * it, the free-text fields just don't fit a query string.
 */
export async function fetchNameSuggestions(
  req: NameSuggestionsRequest,
): Promise<NameSuggestion[]> {
  const res = await fetch("/api/agents/name-suggestions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      who_they_are: req.whoTheyAre,
      what_they_do: req.whatTheyDo,
      persona_id: req.personaId ?? null,
      exclude: req.exclude ?? [],
      round: req.round ?? 0,
    }),
  });
  const data = await parse<{ suggestions: NameSuggestion[] }>(res);
  return data.suggestions;
}

export async function fetchOrgStatus(): Promise<OrgStatus> {
  const res = await fetch("/api/org/status");
  return parse<OrgStatus>(res);
}

/** `GET /api/whoami` — the signed-in identity this room's server has
 * already verified (or `{email: null, ...}` when IAP isn't configured). */
/** One Add-ons card (admin panel): what the room runs on and whether it is
 * on, derived server-side from the org keys that turn it on. */
export type AdminAddon = {
  id: string;
  name: string;
  summary: string;
  state: "on" | "off" | "error";
  detail: string;
  keys: string[];
  owner: string;
  /** The release the service says it runs; null when it is off, states
   * none or did not answer. */
  version: string | null;
  /** Where an admin opens the service's own UI; null or absent: no link. */
  url?: string | null;
};

/** One integration: a vendor the room holds a base credential for, with how
 * far its projections (the vault, the gateway) have caught up. */
export type AdminIntegration = {
  id: string;
  vendor: string;
  name: string;
  base_access: "read" | "write";
  state: "pending" | "applied" | "failed";
  state_detail: string | null;
  credential_ref: string | null;
  spec: {
    /** An MCP server's whole address, as the room and its gateway call it. */
    url?: string;
    address?: string; trust?: string; pull_request?: string; ceiling?: string[]; kind?: "org" | "account"; parent?: string; account_id?: string;
    auth?: string; identity?: Record<string, string>;
    /** What the permission service's probe warned of at connect: good, and reaching nothing. */
    warnings?: string[];
    /** An MCP server connected by its address: the tools it listed when it was connected,
     * the ones it marks read-only and the rest. */
    tools?: { read: string[]; write: string[] };
    /** An MCP server whose app issues its own tokens (kobo#616): how the room signs in
     * (`identity` or `client_secret`), where the app issues tokens and the server a token is for.
     * Such a row lists no tools: the room never holds one of the app's tokens. */
    sign_in?: string; token_url?: string; resource?: string;
    /** The vendor a listed connection was made from: its tile and its mark. */
    catalog?: string;
    /** An MCP server kept to some of the room's groups: only their agents are offered it.
     * Absent when every group's agents are. */
    groups?: string[];
    /** Google Cloud (kobo#390): a project row names its project; an organization (or folder)
     * row its `parent_resource`; a row that serves the room's models carries `models`. */
    project?: string; project_number?: string; parent_resource?: string;
    /** A Google Cloud project: the service account its approved changes run as. Reads never use it. */
    change_service_account?: string;
    /** Azure: a subscription row names its subscription ID; a management group row its ID as `parent_resource`. */
    subscription?: string;
    /** A cloud's provider and where (Google Cloud: the Vertex AI `project` and `location`,
     * kobo#405; an AWS account's `region` and the role the gateway assumes), or a Self-hosted
     * row's models as its probe left them (kobo#390). */
    models?: { provider: string; project?: string; location?: string; region?: string; role_arn?: string } | SelfHostedModel[];
    /** An AWS account connected for its Bedrock models only: no ceiling, never offered to an agent. */
    models_only?: boolean;
    /** Self-hosted models (kobo#390): the endpoint's root (with /v1) and the options sent with every request. */
    base_url?: string; options?: Record<string, unknown>;
    /** `access`: held by the permission service, never made here. `deployment`: an older
     * install's deployment config stands behind it (kobo#377); Replace moves it into the room. */
    source?: "access" | "deployment";
    /** The room's own (Slack, or GitHub without the permission service): nothing of it is leased. */
    room_only?: boolean;
  };
  created_by: string;
  created_at: string;
  updated_at: string;
  /** How write access is asked for on this connection, where there is something to
   * choose: the vendor offers both write permissions to list and a change to ask for
   * through an assistant, and the permission service says. Absent anywhere else. */
  write_access?: WriteAccessSetting;
};

/** How write access is asked for on a connection. `choice`: on the agent's Access tab,
 * where the vendor's write permissions are listed. `assistant`: through an assistant, one
 * change at a time. */
export type WriteWay = "choice" | "assistant";
/** One connection's setting: how write is asked for now (`by`), what the connection says
 * for itself (`set`, null when it follows) and what it follows (`default`: its
 * organization's, else its vendor's). */
export type WriteAccessSetting = { by: WriteWay; set: WriteWay | null; default: WriteWay };

/** One model of a Self-hosted models row (kobo#390): named by the person, with the probe's verdict. */
export type SelfHostedModel = { name: string; label: string; ok: boolean; reason: string | null };

export type AdminConnectIntegration = {
  vendor: string;
  name: string;
  auth?: "token" | "basic_token" | "api_keys" | "aws_role" | "aws_hub" | "aws_spoke" | "gcp_identity" | "gcp_parent" | "azure_parent" | "azure_subscription" | "azure_federated" | "datadog_service_account" | "github_app" | "slack_config_token" | "self_hosted_endpoint" | "okta_token" | "fastly_token" | "google_workspace" | "mcp_server" | "amplitude_service_account" | "wiz_service_account";
  identity?: Record<string, string>;
  secrets?: Record<string, string>;
  base_access: "read" | "write";
  credential?: string;
  address: string;
  trust: "trusted" | "untrusted";
  /** An MCP server alone: the room groups whose agents are offered it; empty for every group. */
  groups?: string[];
};

/** One model on the Models pane (kobo#405): as the cloud lists it, merged with the room's tick. */
export type AdminDiscoveredModel = {
  /** The catalogue id an agent's model field carries. */
  id: string;
  /** The provider's own id. */
  model: string;
  /** The room's name for it, the one New agent shows. */
  label: string;
  /** The cloud's own name for it; the label again on a row the cloud does not list. */
  name?: string;
  publisher: string | null;
  /** Bedrock: `on-demand` or `inference-profile`; null elsewhere. */
  via: string | null;
  stage: string | null;
  family: string | null;
  tier: string | null;
  source: string;
  /** Ticked: offered in New agent and Change model. */
  enabled: boolean;
  /** False for a row the room holds that the cloud does not list right now. */
  discovered: boolean;
};

export type AdminModelProvider = {
  provider: string;
  tag: string;
  source: string;
  name: string;
  region_or_location: string;
  discovered: AdminDiscoveredModel[];
  offered: string[];
  error: string | null;
  fetched_at: string | null;
  /** The listing here is not a fresh one and was not asked for: ask for this provider's by `source`. */
  pending?: boolean;
};

export type AdminModelsView = {
  gateway: boolean;
  providers: AdminModelProvider[];
  not_connected: { provider: string; tag: string }[];
  org_list: { id: string; label: string; tier: string | null; family: string | null }[];
  empty_state: string;
};

export type AdminModelChange = { id: string; enabled: boolean; label?: string };

/** `GET /api/admin/models`. A cloud's listing takes seconds, so the pane asks twice:
 * `{ listing: "held" }` answers at once with the room's ticks and whatever listing it
 * holds (a section owed one is `pending`), then `{ source }` lists that one provider. */
export async function fetchAdminModels(ask: { listing?: "live" | "held"; source?: string } = {}): Promise<AdminModelsView> {
  const params = new URLSearchParams();
  if (ask.listing) params.set("listing", ask.listing);
  if (ask.source) params.set("source", ask.source);
  const query = params.toString();
  const res = await fetch(query ? `/api/admin/models?${query}` : "/api/admin/models");
  return parse<AdminModelsView>(res);
}

export async function putAdminModels(changes: AdminModelChange[]): Promise<AdminModelsView & { changed: string[]; gateway_result: string | null }> {
  const res = await fetch("/api/admin/models", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ changes }),
  });
  return parse<AdminModelsView & { changed: string[]; gateway_result: string | null }>(res);
}

/** The Integrations page as the room answers it. */
export type AdminIntegrationsPage = {
  integrations: AdminIntegration[];
  /** A kind whose credential a tool gateway holds itself (a vendor's plain token, a key
   * pair) can be connected here. False in a room whose tool
   * gateway reaches every vendor through the permission service, which keeps none of
   * those: the page does not offer them and a connect is refused. A room that predates
   * the key leaves it out, which reads as true. */
  gateway_credentials?: boolean;
  /** The vendors whose write access is only asked for one change at a time,
   * through an assistant: their connect sheet has no "read and write" to
   * offer. Absent on an older room, which reads as none. */
  write_by_request?: string[];
  /** Whether the permission service offers a change on Google Cloud: a project is then
   * asked for the service account its changes run as. Absent on an older server. */
  gcp_changes?: boolean;
};

export async function fetchAdminIntegrations(): Promise<AdminIntegrationsPage> {
  const res = await fetch("/api/admin/integrations");
  return parse<AdminIntegrationsPage>(res);
}

export async function connectAdminIntegration(input: AdminConnectIntegration): Promise<AdminIntegration> {
  const res = await fetch("/api/admin/integrations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return parse<AdminIntegration>(res);
}

/** The Connect AWS page: who the gateway is, which packs exist, and the role
 * rendered three ways from the cloud-access release the room ships. */
export type AdminAwsSetup = {
  version: string;
  /** `role`: one flat role the room assumes; `org`: an organization's hub role in its
   * management account; `account`: a member account's role that the hub assumes. */
  mode: "role" | "org" | "account" | "models";
  role_name: string;
  audience: string;
  /** account mode: the organization and the hub the account's role must trust. */
  parent?: string;
  account_id?: string;
  hub_role_arn?: string;
  external_id?: string;
  /** org mode: what the hub may do, for an owner creating it by hand. */
  permissions_policy?: string;
  /** org mode (#275): the member accounts' half. One external id for the whole
   * organization, one spoke template, deployable everywhere at once. */
  spoke_role_name?: string;
  spoke_terraform?: string;
  spoke_trust_policy?: string;
  stackset?: string;
  /** Who the role must trust: the permission service (`access`) when it is on, else the gateway. */
  principal: "access" | "gateway";
  identity: { issuer: string; subject: string; email: string | null; audience: string } | null;
  identity_note: string | null;
  packs: { id: string; purpose: string; required: boolean; grants: string[] }[];
  chosen: string[];
  terraform: string;
  cloudformation: { template: string; parameters: Record<string, string> };
  trust_policy: string;
  /** The room can ask the gateway to try the role before saving it. */
  checked: boolean;
  /** Bedrock (kobo#390), role and account modes: the region the room calls unless the person
   * says otherwise, and, when the box is ticked, the permissions block as one policy (the
   * Terraform snippet carries it inline). Null when the box is not ticked. */
  bedrock_default_region?: string;
  bedrock_policy?: string | null;
  /** The policy for changes on the member role: whether the snippets make it, its name,
   * the service families a change may touch (and the standard list), and the policy as
   * one document for a role made by hand (null when changes are off). Null for a
   * models-only role, which carries none; a hub's page speaks for its member accounts. */
  changes?: {
    allowed: boolean;
    policy_name: string;
    services: string[];
    standard_services: string[];
    policy: string | null;
  } | null;
};

export type AwsSetupRequest = {
  packs: string[];
  mode?: "role" | "org" | "account" | "models";
  integration?: string;
  parent?: string;
  account_id?: string;
  /** Ask for the Bedrock permissions block too (kobo#390). */
  bedrock?: boolean;
  /** false leaves the role read only; the snippets make the policy for changes otherwise. */
  changes?: boolean;
  /** The service families a change may touch; none asks for the standard list. */
  services?: string[] | null;
};

export async function fetchAdminAwsSetup(input: AwsSetupRequest): Promise<AdminAwsSetup> {
  const q = new URLSearchParams({ packs: input.packs.join(","), mode: input.mode ?? "role" });
  if (input.integration) q.set("integration", input.integration);
  if (input.parent) q.set("parent", input.parent);
  if (input.account_id) q.set("account_id", input.account_id);
  if (input.bedrock) q.set("bedrock", "1");
  if (input.changes === false) q.set("changes", "0");
  if (input.services?.length) q.set("services", input.services.join(","));
  const res = await fetch(`/api/admin/integrations/aws/setup?${q.toString()}`);
  return parse<AdminAwsSetup>(res);
}

/** The Connect Google Cloud page (kobo#390): the identity to grant (the permission
 * service's own account, as it reports it), the packs, and the roles bound three ways. */
export type AdminGcpSetup = {
  version: string;
  /** `parent`: an organization (or folder) whose readable projects connect under it, the
   * default since kobo#405; `project`: one project. */
  mode: "project" | "parent";
  principal: "access";
  identity: { email: string; subject: string } | null;
  identity_note: string | null;
  packs: { id: string; purpose: string; required: boolean; roles: string[] }[];
  chosen: string[];
  roles: string[];
  target: string;
  gcloud: string;
  terraform: string;
  vertex_default_location: string;
  /** The room can ask the permission service to read the project before saving it. */
  checked: boolean;
  /** The room's own step, once whatever is connected: the group every agent's account
   * joins and the grant it needs on `account`, so Google Cloud's log names each agent.
   * `on`: the room has named the permission service's account; `group`: "" when unset. */
  agents: { on: boolean; account: string; group: string; gcloud: string };
};

/** What the MCP server form shows an admin to hand the app's owner (kobo#616): the identity
 * the permission service signs in with, or the sentence on why the room has none. A null
 * `audience` means the app's own token address is the audience. */
export type AdminMcpSetup = {
  identity: { issuer: string; subject: string; email: string; audience: string | null } | null;
  identity_note: string | null;
  token_seconds: number;
};

export async function fetchAdminMcpSetup(): Promise<AdminMcpSetup> {
  const res = await fetch("/api/admin/integrations/mcp/setup");
  return parse<AdminMcpSetup>(res);
}

/** What a person may do with a skill from a source: copy it, copy it with
 * the publisher's notice, or only follow a link to it. */
export type SkillTerms = "copy" | "notice" | "link";

/** Community skills: the public repositories the room reads and the skills each
 * holds. The page reads the room's own copy, in two answers: the sources and
 * where each stands (`GET /api/admin/skills/sources`), then one source's skills
 * by revision (`GET /api/admin/skills/sources/{id}/entries?rev=N`). */
export type CommunitySkill = {
  id: string;
  name: string;
  description: string;
  /** The skill's folder inside its repository. */
  path: string;
  /** What it belongs to there (a plugin, a department), or "". */
  group: string;
  license: string;
  files: number;
  bytes: number;
  scripts: number;
  terms: SkillTerms;
  /** The vendors it is named for, besides the one that publishes it. */
  about: string[];
};
/** One source and where the room's copy of it stands. `revision` moves when the
 * source's skills change; `read_at` is the last read that worked, `tried_at` the
 * last one tried, `reading` whether one is under way, and `error` why the last
 * one failed (the copy the room has is still listed). */
export type SkillSource = {
  id: string;
  spec: string;
  page: string;
  /** The repository alone, which is what an added skill is recorded under,
   * and the folder of it this source reads ("" for all of it). */
  repo: string;
  under: string;
  /** Read from its publisher's own repository, on the room's list. */
  verified: boolean;
  /** The publisher's vendor id, "" for a source an admin added. */
  vendor: string;
  terms: SkillTerms;
  /** A line a person reads beside the source, or "". */
  note: string;
  /** The id of the row it is offered under (`SkillOffer.id`). */
  offer: string;
  commit: string;
  count: number;
  revision: number;
  read_at: string | null;
  tried_at: string | null;
  reading: boolean;
  error: string | null;
};
/** Where a community skill in the room's catalog came from, and at which version. */
export type AddedSkill = { source: string; path: string; commit: string; vendor?: string };
/** One row of the admin Skills page: a publisher, with the one switch that
 * offers its skills to the room's agents. */
export type SkillOffer = {
  id: string;
  name: string;
  /** The publisher's vendor id, "" for a repository an admin added. */
  vendor: string;
  /** Read from its publisher's own repository, on the room's list. */
  verified: boolean;
  /** A large set kept apart from its publisher's other skills: only its own switch turns it on. */
  apart: boolean;
  /** The room holds a connection to this vendor. */
  connected: boolean;
  offered: boolean;
  /** How many skills it holds, and how many of them are listed with a link only. */
  count: number;
  link_only: number;
  /** The licence most of its skills state, in a word, or "". */
  licence: string;
  /** The ids of the sources it is read from. */
  sources: string[];
  read_at: string | null;
  reading: boolean;
  error: string | null;
  note: string;
};
export type SkillSources = {
  sources: SkillSource[];
  /** The page's rows, one per publisher, the vendors the room is connected to first. */
  offers: SkillOffer[];
  /** Every skill the rows hold: the one count the page shows. */
  total: number;
  /** The rows an admin offers, by id. */
  offered: string[];
  /** Whether the room's catalog is the room's to add to; null until the room has looked. */
  writable: boolean | null;
  /** The skills the room's own catalog holds from an earlier copy, by skill id. */
  added: Record<string, AddedSkill>;
  /** The vendors this room holds a connection to, by id. */
  connected: string[];
  /** The name of every vendor the room lists, by id. */
  publishers: Record<string, string>;
  /** The verified sources the room could read, as a source is written. */
  verified: string[];
};
export type SkillSourceEntries = { id: string; revision: number; commit: string; skills: CommunitySkill[] };
export type CommunitySkillPreview = { source: string; path: string; commit: string; text: string; files: string[] };

export async function fetchSkillSources(): Promise<SkillSources> {
  const res = await fetch("/api/admin/skills/sources");
  return parse<SkillSources>(res);
}

/** One revision of one source's skills. A revision never changes, so the
 * browser keeps the answer and a second ask costs nothing. */
export async function fetchSkillSourceEntries(id: string, revision: number): Promise<SkillSourceEntries> {
  const res = await fetch(`/api/admin/skills/sources/${encodeURIComponent(id)}/entries?rev=${revision}`);
  return parse<SkillSourceEntries>(res);
}

/** Ask the room to read every source again. It answers at once and reads in
 * the background; `asked_at` is the room's clock at the press, which each
 * source's `tried_at` passes when its read ends. */
export async function refreshSkillSources(): Promise<{ started: boolean; asked_at: string }> {
  const res = await fetch("/api/admin/skills/sources/refresh", { method: "POST" });
  return parse<{ started: boolean; asked_at: string }>(res);
}

export async function saveSkillSources(sources: string[]): Promise<{ sources: string[] }> {
  const res = await fetch("/api/admin/skills/community/sources", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sources }),
  });
  return parse<{ sources: string[] }>(res);
}

export async function fetchCommunitySkillPreview(source: string, path: string): Promise<CommunitySkillPreview> {
  const q = new URLSearchParams({ source, path });
  const res = await fetch(`/api/admin/skills/community/preview?${q.toString()}`);
  return parse<CommunitySkillPreview>(res);
}

/** One switch: offer a publisher's skills to the room's agents, or stop.
 * Answers every row that is on afterwards. */
export async function setSkillsOffered(id: string, offered: boolean): Promise<{ id: string; offered: string[] }> {
  const res = await fetch(`/api/admin/skills/offered/${encodeURIComponent(id)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ offered }),
  });
  return parse<{ id: string; offered: string[] }>(res);
}

/** Offer every verified publisher the room holds a connection to. */
export async function offerConnectedSkills(): Promise<{ turned_on: string[]; offered: string[] }> {
  const res = await fetch("/api/admin/skills/offered/connected", { method: "POST" });
  return parse<{ turned_on: string[]; offered: string[] }>(res);
}

/** The vendors the Add an integration list offers by name. */
export async function fetchAdminMcpVendors(): Promise<McpVendor[]> {
  const res = await fetch("/api/admin/integrations/mcp/vendors");
  return (await parse<{ vendors: McpVendor[] }>(res)).vendors;
}

/** The Connect Azure page: the three values an admin types into the app registration's
 * federated credential (the permission service's own, read live), the role to assign and
 * where, and the same steps as `az` commands. `identity` is null when the room has none to
 * show, and `identity_note` says why. */
export type AdminAzureSetup = {
  mode: "parent" | "subscription";
  identity: { issuer: string; subject: string; audience: string } | null;
  identity_note: string | null;
  role: string;
  target: string;
  scope: string;
  az: string;
  /** The room can ask the permission service to sign in and read before saving. */
  checked: boolean;
};

export type AzureSetupRequest = {
  mode?: "parent" | "subscription";
  /** The management group ID or the subscription ID typed so far. */
  target?: string;
};

export async function fetchAdminAzureSetup(input: AzureSetupRequest): Promise<AdminAzureSetup> {
  const q = new URLSearchParams({ mode: input.mode ?? "parent" });
  if (input.target) q.set("target", input.target);
  const res = await fetch(`/api/admin/integrations/azure/setup?${q.toString()}`);
  return parse<AdminAzureSetup>(res);
}

export type GcpSetupRequest = {
  packs: string[];
  mode?: "project" | "parent";
  integration?: string;
  /** The project id, or `organizations/<number>` / `folders/<number>`, typed so far. */
  target?: string;
};

export async function fetchAdminGcpSetup(input: GcpSetupRequest): Promise<AdminGcpSetup> {
  const q = new URLSearchParams({ packs: input.packs.join(","), mode: input.mode ?? "parent" });
  if (input.integration) q.set("integration", input.integration);
  if (input.target) q.set("target", input.target);
  const res = await fetch(`/api/admin/integrations/gcp/setup?${q.toString()}`);
  return parse<AdminGcpSetup>(res);
}

/** One account of an AWS organization as its hub sees it, and whether it is connected. */
export type OrgAccount = {
  id: string;
  name: string | null;
  email: string | null;
  status: string | null;
  integration: string | null;
  connected: boolean;
};

/** The outcome of checking an organization's accounts through its hub (#275):
 * the ones connected by this check, the ones already connected, and the ones
 * without the spoke role yet. */
export type OrgAccountsCheck = {
  organization: string;
  connected: { id: string; name: string; integration: string | null; reason: string | null }[];
  already: { id: string; name: string; integration: string | null; reason: string | null }[];
  without_role: { id: string; name: string; integration: string | null; reason: string | null }[];
};

/** A unit under a parent as the picker lists it (2026-11-09): a project under a Google Cloud
 * folder or organization, a subscription under an Azure management group. Where it sits
 * (`folder_path`, the folders or groups between the parent and it), whether it can be read,
 * and whether it is connected already. `project_number` is Google Cloud's alone. */
export type OrgUnit = {
  id: string;
  name: string;
  integration: string | null;
  reason: string | null;
  connected: boolean;
  reachable: boolean | null;
  project_number: string;
  folder_path: string[];
};

/** Check projects, or Check subscriptions, on a parent: the whole tree, nothing connected by it. */
export type OrgUnitsCheck = OrgAccountsCheck & { parent: string | null; accounts: OrgUnit[] };

/** The outcome of connecting what was picked: connected now, already there, refused with a reason. */
export type OrgUnitsConnect = {
  organization: string;
  connected: { id: string; name: string; integration: string | null; reason: string | null }[];
  already: { id: string; name: string; integration: string | null; reason: string | null }[];
  refused: { id: string; name: string; integration: string | null; reason: string | null }[];
};

export async function connectOrgUnits(integrationId: string, accounts: string[]): Promise<OrgUnitsConnect> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(integrationId)}/accounts/connect`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ accounts }),
  });
  return parse<OrgUnitsConnect>(res);
}

export async function checkOrgAccounts(integrationId: string): Promise<OrgAccountsCheck> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(integrationId)}/accounts/check`, { method: "POST" });
  return parse<OrgAccountsCheck>(res);
}

/** Check models on a Self-hosted models row (kobo#390): the connect probe again. */
export type ModelsCheck = {
  id: string;
  models: SelfHostedModel[];
  answering: number;
  total: number;
  state: "applied" | "failed";
  detail: string | null;
};

export async function checkSelfHostedModels(integrationId: string): Promise<ModelsCheck> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(integrationId)}/models/check`, { method: "POST" });
  return parse<ModelsCheck>(res);
}

export async function fetchOrgAccounts(integrationId: string): Promise<OrgAccount[]> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(integrationId)}/accounts`);
  const body = await parse<{ accounts: OrgAccount[] }>(res);
  return body.accounts;
}

/** Name, change or clear (empty) the service account a connected Google Cloud
 * project's approved changes run as. The row as it then stands. */
export async function setGcpChangeAccount(id: string, serviceAccount: string): Promise<AdminIntegration> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(id)}/change-account`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ service_account: serviceAccount }),
  });
  return parse<AdminIntegration>(res);
}

/** Say how write access is asked for on one connection; null follows the vendor's
 * default. The setting as the permission service then holds it. */
export async function setIntegrationWriteAccess(id: string, write: WriteWay | null): Promise<{ id: string; write_access: WriteAccessSetting }> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(id)}/write-access`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ write }),
  });
  return parse<{ id: string; write_access: WriteAccessSetting }>(res);
}

export async function disconnectAdminIntegration(id: string): Promise<{ id: string; secret: string; gateway: string }> {
  const res = await fetch(`/api/admin/integrations/${encodeURIComponent(id)}`, { method: "DELETE" });
  return parse<{ id: string; secret: string; gateway: string }>(res);
}

/** A role as the server stores it, plus the catalogue the editor offers. */
export type AdminRole = {
  id: string;
  name: string;
  description: string;
  builtin: boolean;
  groups: string[];
  capabilities: string[];
  admin: string[];
  connectors: { plugin: string; ceiling: "none" | "read" | "write" | "approve" }[];
  models: string[];
  updated_at: string;
};

export type AdminRoleCatalogue = {
  capabilities: { id: string; label: string; desc: string }[];
  admin: { id: string; label: string; desc: string }[];
  models: { id: string; label: string }[];
  groups: string[];
  connectors: { id: string; name: string; base_access: "read" | "write" }[];
};

export type AdminRoleBody = Omit<AdminRole, "id" | "builtin" | "updated_at">;

export async function fetchAdminRoles(): Promise<{ roles: AdminRole[]; catalogue: AdminRoleCatalogue }> {
  const res = await fetch("/api/admin/roles");
  return parse<{ roles: AdminRole[]; catalogue: AdminRoleCatalogue }>(res);
}

export async function putAdminRole(id: string, body: AdminRoleBody): Promise<AdminRole> {
  const res = await fetch(`/api/admin/roles/${encodeURIComponent(id)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<AdminRole>(res);
}

export async function deleteAdminRole(id: string): Promise<{ deleted: string }> {
  const res = await fetch(`/api/admin/roles/${encodeURIComponent(id)}`, { method: "DELETE" });
  return parse<{ deleted: string }>(res);
}

export async function reloadAdminOrg(): Promise<{ wired: boolean; detail: string; models: string[]; note: string }> {
  const res = await fetch("/api/admin/org/reload", { method: "POST" });
  return parse<{ wired: boolean; detail: string; models: string[]; note: string }>(res);
}

/** One agent's row on the Connections pane: its lanes to integrations. */
export type AdminLane = {
  id: number;
  agent: string;
  integration: string;
  access: "read" | "write";
  state: "pending" | "applied" | "failed" | "revoked";
  state_detail: string | null;
  spec: { pull_request?: string };
  requested_by: string;
  decided_by: string | null;
  created_at: string;
  updated_at: string;
};

export type AdminConnections = {
  agents: { agent: string; group: string | null; lanes: AdminLane[] }[];
  integrations: AdminIntegration[];
  /** The gateway's admin plane is wired: a lane applies at once. */
  live: boolean;
  gateway_repo: boolean;
};

export async function fetchAdminConnections(): Promise<AdminConnections> {
  const res = await fetch("/api/admin/connections");
  return parse<AdminConnections>(res);
}

export async function putAdminLane(agent: string, integration: string, access: "read" | "write"): Promise<AdminLane & { outcome: Record<string, string> }> {
  const res = await fetch(`/api/admin/connections/${encodeURIComponent(agent)}/${encodeURIComponent(integration)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ access }),
  });
  return parse<AdminLane & { outcome: Record<string, string> }>(res);
}

export async function revokeAdminLane(agent: string, integration: string): Promise<AdminLane & { outcome: Record<string, string> }> {
  const res = await fetch(`/api/admin/connections/${encodeURIComponent(agent)}/${encodeURIComponent(integration)}`, { method: "DELETE" });
  return parse<AdminLane & { outcome: Record<string, string> }>(res);
}

export type AdminPeopleLists = {
  admin_groups: string[];
  operators: string[];
  reader_groups: string[];
  slack_operators: string[];
};

/** `kept` is true once the People page has saved the lists: the room keeps
 * them from then on and no longer reads them from its settings file. */
export type AdminPeople = AdminPeopleLists & { kept?: boolean; sign_in?: boolean; home_person?: string };

export async function fetchAdminPeople(): Promise<AdminPeople> {
  const res = await fetch("/api/admin/people");
  return parse<AdminPeople>(res);
}

/** `PUT /api/admin/people`: the four lists, saved together. A 400 names a
 * bad entry; a 409 is a save that would take the saver out of the admins. */
export async function saveAdminPeople(lists: AdminPeopleLists): Promise<AdminPeople> {
  const res = await fetch("/api/admin/people", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(lists),
  });
  return parse<AdminPeople>(res);
}

/** One directory group as the Groups page shows it. `gone` is one that is
 * no longer assigned to the room's app: it keeps its place and counts for
 * nobody until it is assigned again. */
export type DirectoryGroup = { name: string; gone: boolean };

export type RoomGroup = {
  name: string;
  kind: "engineering" | "non-engineering";
  hidden: boolean;
  agents: number;
  // The org config names the room's admins by this group, so it keeps its name.
  admins: boolean;
  directory: DirectoryGroup[];
};

/** How a newly assigned directory group finds its group: its name split on
 * `separator`, part number `part`. */
export type GroupRule = { separator: string; part: number };

/** The admin Groups page. `kept` false is a room whose list is still the org
 * config's; `can_read` false is one with no app in the directory to read.
 * `note` rides on the answer to a rename that something did not follow. */
export type AdminGroups = {
  kept: boolean;
  can_read: boolean;
  read_at: string | null;
  rule: GroupRule | null;
  groups: RoomGroup[];
  unplaced: DirectoryGroup[];
  note?: string;
};

export type GroupEdit = { name: string; new_name?: string; kind?: RoomGroup["kind"]; hidden?: boolean };

async function sendGroups(path: string, method: "POST" | "PUT", body?: unknown): Promise<AdminGroups> {
  const res = await fetch(`/api/admin/groups${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return parse<AdminGroups>(res);
}

export async function fetchAdminGroups(): Promise<AdminGroups> {
  return parse<AdminGroups>(await fetch("/api/admin/groups"));
}

export const readAdminGroups = (): Promise<AdminGroups> => sendGroups("/read", "POST");
export const putGroupRule = (rule: GroupRule | null): Promise<AdminGroups> => sendGroups("/rule", "PUT", { rule });
export const putGroupEdit = (edit: GroupEdit): Promise<AdminGroups> => sendGroups("/group", "PUT", edit);
export const putGroupPlacement = (directory_group: string, group: string | null): Promise<AdminGroups> =>
  sendGroups("/placement", "PUT", { directory_group, group });

/** One row of the room's audit log (issue #316): who did what to which
 * target, in one sentence, with where the request came from and how far
 * the action has landed where it projects. */
export type AuditRow = {
  // A number from the room's own log; "lease:<id>" or "event:<id>" on the
  // Agents tab, whose rows come from the permission service.
  id: number | string;
  at: string;
  actor: string;
  actor_kind: "person" | "room" | "agent";
  action: string;
  target_kind: string;
  target_id: string;
  agent_name: string | null;
  summary: string;
  outcome: "ok" | "failed" | "refused";
  source: string;
  request_ip: string | null;
  user_agent: string | null;
  detail: Record<string, unknown> | null;
  landed: "pending" | "applied" | "failed" | null;
  landed_detail: string | null;
};

/** The Audit page's filters, as the query string carries them. */
export type AuditFilters = {
  q?: string;
  actor?: string;
  action?: string;
  agent?: string;
  outcome?: string;
  since?: string;
  until?: string;
};

/** One page of the log plus the facets the page's selects offer within the
 * same window. `next_cursor` is null on the last page. */
export type AuditPage = {
  rows: AuditRow[];
  next_cursor: string | null;
  total_in_window: number;
  actors: string[];
  agents: string[];
  families: string[];
};

export function auditQueryString(filters: AuditFilters, extra: Record<string, string> = {}): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries({ ...filters, ...extra })) {
    if (value) {
      params.set(key, value);
    }
  }
  const text = params.toString();
  return text ? `?${text}` : "";
}

export async function fetchAdminAudit(filters: AuditFilters, cursor: string | null = null): Promise<AuditPage> {
  const res = await fetch(`/api/admin/audit${auditQueryString(filters, cursor ? { cursor } : {})}`);
  return parse<AuditPage>(res);
}

/** The link the Export buttons open: the current filter as a file. */
export function auditExportUrl(filters: AuditFilters, format: "csv" | "json"): string {
  return `/api/admin/audit/export${auditQueryString(filters, { format })}`;
}

/** The Audit page's Agents tab (kobo#371): what agents did with their
 * connections, read live from the permission service in the same row shape,
 * with the facets its selects offer. One window, newest first, no cursor. */
export type AuditAgentsPage = {
  rows: AuditRow[];
  total_in_window: number;
  agents: string[];
  outcomes: string[];
};

/** The Agents tab's filters: the people filters without actor and action. */
export type AuditAgentsFilters = Pick<AuditFilters, "q" | "agent" | "outcome" | "since" | "until">;

export async function fetchAdminAuditAgents(filters: AuditAgentsFilters): Promise<AuditAgentsPage> {
  const res = await fetch(`/api/admin/audit/agents${auditQueryString(filters)}`);
  return parse<AuditAgentsPage>(res);
}

/** The Agents tab's Export: the same window as a file. */
export function auditAgentsExportUrl(filters: AuditAgentsFilters, format: "csv" | "json"): string {
  return `/api/admin/audit/agents${auditQueryString(filters, { format })}`;
}

/** The facts the panel's rail shows about this room. */
export type AdminRoom = {
  /** The release the room itself runs. */
  version: string | null;
  org_repo: string | null;
  runtime_image: string;
  /** The alias the room deploys through. */
  cluster: string;
  /** Where that alias really points, when the deploy platform can say. */
  cluster_detail: { name: string; gcp_project: string; location: string; gke_cluster: string } | null;
  delivery_backend: string;
};

export async function fetchAdminRoom(): Promise<AdminRoom> {
  const res = await fetch("/api/admin/room");
  return parse<AdminRoom>(res);
}

/** Which agents are off the room's runtime (the Services page). */
export type AdminRuntime = {
  room_runtime_image: string;
  /** The runtime the room's settings file names: what the room follows until one is set here. Absent on an older server. */
  file_runtime_image?: string;
  /** Whether the room keeps a runtime set on this page, in place of its settings file's. */
  kept?: boolean;
  /** Agents that follow the room and run an older runtime: the press moves these. */
  behind: string[];
  /** Agents that hold a runtime of their own: left where they are. */
  held: string[];
  /** Whether a press is being worked through right now. */
  running: boolean;
};

export async function fetchAdminRuntime(): Promise<AdminRuntime> {
  const res = await fetch("/api/admin/runtime");
  return parse<AdminRuntime>(res);
}

/** Set the runtime every agent is built on; null follows the room's settings
 * file again. It moves no agent: the answer lists who is now behind. */
export async function setRoomRuntime(runtimeImage: string | null): Promise<AdminRuntime> {
  const res = await fetch("/api/admin/runtime", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ runtime_image: runtimeImage }),
  });
  return parse<AdminRuntime>(res);
}

/** Move every agent behind the room onto its runtime. Answers at once with
 * the agents it will move; they land one after another. */
export async function updateEveryAgentRuntime(): Promise<{ started: boolean; agents: string[] }> {
  const res = await fetch("/api/admin/runtime/update-all", { method: "POST" });
  return parse<{ started: boolean; agents: string[] }>(res);
}

/** Model use over a window, as the model gateway metered it (issue #556).
 * `cost` is the gateway's estimate in US dollars, not the cloud bill. */
export type SpendTotals = {
  cost: number;
  calls: number;
  failed: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
};

/** `measured: false` when the room has no model gateway: nothing is
 * metered, and the page says so instead of showing zeros. `counted: false`
 * is one agent that still calls its model directly: its zero is not a zero. */
export type AgentSpend =
  | { measured: false; days: number }
  | {
      measured: true;
      counted: boolean;
      days: number;
      total: SpendTotals;
      daily: ({ date: string } & SpendTotals)[];
      models: ({ model: string } & SpendTotals)[];
      /** The agent's monthly spend limit in US dollars, null for none. With
       * a limit come the month's spend so far and the day the count starts over. */
      limit: number | null;
      month_spent?: number;
      resets?: string;
    };

/** The room's model use, one line per agent. `removed` marks an agent the
 * room no longer has; `other` is calls made with a key no agent holds. */
export type RoomSpend =
  | { measured: false; days: number }
  | {
      measured: true;
      days: number;
      total: SpendTotals;
      other: SpendTotals;
      agents: ({ agent: string; removed: boolean } & SpendTotals)[];
      /** Programs that run beside the room and are not agents, such as a chat app. */
      residents: ({ resident: string; label: string; removed: boolean } & SpendTotals)[];
      /** Agents that call their model directly, so nothing they do is counted. */
      uncounted: string[];
    };

export async function fetchAgentSpend(name: string, days: number): Promise<AgentSpend> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/spend?days=${days}`);
  return parse<AgentSpend>(res);
}

export async function fetchRoomSpend(days: number): Promise<RoomSpend> {
  const res = await fetch(`/api/admin/spend?days=${days}`);
  return parse<RoomSpend>(res);
}

/** One agent on the spend limits table. `custom` is a limit of its own
 * (`limit: null` with it means no limit at all); otherwise `limit` is the
 * room's. `keyed: false` is an agent that calls its model directly, so
 * nothing can stop it. `on_gateway: false` is a limit the model gateway
 * does not hold yet; saving again retries it. */
export type SpendLimitLine = { agent: string } & SpendLimitState;

export type SpendLimitState = {
  custom: boolean;
  limit: number | null;
  spent: number;
  keyed: boolean | null;
  on_gateway: boolean | null;
};

/** Monthly spend limits. `room` covers every agent without a limit of its
 * own; `resets` is the day every count starts over. */
export type SpendLimits =
  | { measured: false }
  | { measured: true; room: number | null; resets: string; agents: SpendLimitLine[]; residents: ({ resident: string; label: string } & SpendLimitState)[] };

export async function fetchSpendLimits(): Promise<SpendLimits> {
  const res = await fetch("/api/admin/spend/limits");
  return parse<SpendLimits>(res);
}

/** Neither an agent nor a resident sets the room's limit. For one of them, `custom: false` puts
 * it back on the room's limit and `custom: true` with `limit: null` takes
 * its limit off. `failed` names agents whose key did not take the limit. */
export type SpendLimitChange = { agent?: string | null; resident?: string; custom?: boolean; limit: number | null };

export async function putSpendLimit(change: SpendLimitChange): Promise<{ failed: string[] }> {
  const res = await fetch("/api/admin/spend/limits", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  return parse<{ failed: string[] }>(res);
}

/** One agent on the long tasks table. `percent` is the share of its model's
 * limit at which a long task is trimmed: its own when `custom`, else the
 * room's. `size` is the model's limit in tokens. `off` is why nothing is
 * trimmed for it; `in_force: false` is a setting the agent has not
 * restarted with yet. */
export type ContextLine = {
  agent: string;
  custom: boolean;
  percent: number;
  model: string | null;
  size: number | null;
  off: "own_code" | "runtime" | "size" | "unread" | null;
  in_force: boolean | null;
};

/** A model an agent runs, with its limit in tokens: reported by the model
 * gateway, typed in by an admin, or not known (`size: null`). */
export type ContextModel = { id: string; label: string; size: number | null; source: "gateway" | "typed" | null };

/** How long tasks are trimmed. `room` covers every agent without a
 * setting of its own; `lowest` and `highest` bound what can be saved;
 * `stop` is the share at which a task ends with what it has. */
export type ContextUse = {
  room: number;
  lowest: number;
  highest: number;
  stop: number;
  agents: ContextLine[];
  models: ContextModel[];
  gateway_answered: boolean;
};

export async function fetchContextUse(): Promise<ContextUse> {
  const res = await fetch("/api/admin/context");
  return parse<ContextUse>(res);
}

/** `percent` alone sets the room's. With `agent`, `custom: false` puts it
 * back on the room's. With `model`, `size` is its limit in tokens, and
 * `size: null` takes a typed-in limit off. `restarting` names the agents
 * that restart with the change. */
export type ContextUseChange =
  | { percent: number }
  | { agent: string; custom: boolean; percent: number | null }
  | { model: string; size: number | null };

export async function putContextUse(change: ContextUseChange): Promise<{ restarting: string[] }> {
  const res = await fetch("/api/admin/context", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  return parse<{ restarting: string[] }>(res);
}

/** One agent's long tasks setting, for its own page: its line, the room's
 * share beside it, and what the share comes to in tokens on its model
 * (`null` where nothing is trimmed). */
export type AgentContextUse = ContextLine & {
  room: number;
  lowest: number;
  highest: number;
  stop: number;
  trim_at: number | null;
  stop_at: number | null;
};

export async function fetchAgentContextUse(name: string): Promise<AgentContextUse> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/context`);
  return parse<AgentContextUse>(res);
}

/** `custom: false` puts the agent back on the room's share. `restarting`
 * is whether the agent restarts with the change. */
export async function putAgentContextUse(
  name: string,
  change: { custom: boolean; percent: number | null },
): Promise<AgentContextUse & { restarting: boolean }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/context`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  return parse<AgentContextUse & { restarting: boolean }>(res);
}

/** A helper model an owner can pick: the model list's own shape, and
 * `withdrawn` for one the agent still uses that the room no longer offers
 * as a helper. `available` false is one this agent cannot take as things
 * stand, with the `reason`. */
export type HelperOption = CatalogModel & { withdrawn?: boolean };

/** `GET /api/agents/{name}/helper-model`: the agent page's Helper model row.
 * `helper` null means the agent uses its own model for its small side tasks.
 * `custom` false is an agent that follows the room's `default`; true is its
 * owner's own choice. `in_force` false is an agent that follows the room and
 * has not restarted with the default yet; `waiting` is set when it cannot
 * take the default at all, and says why and what to do. `off` says why it
 * has none to choose. */
export type AgentHelperModel = {
  helper: string | null;
  helper_label: string | null;
  custom: boolean;
  options: HelperOption[];
  default: string | null;
  default_label: string | null;
  in_force: boolean | null;
  waiting?: string | null;
  off: "own_code" | "runtime" | null;
  min_runtime: string;
};

/** What `PUT /api/agents/{name}/helper-model` takes: a helper of the agent's
 * own (`model`, null is no helper), or the way back to the room's default. */
export type HelperModelChange = { model: string | null } | { custom: false };

export async function fetchAgentHelperModel(name: string): Promise<AgentHelperModel> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/helper-model`);
  return parse<AgentHelperModel>(res);
}

/** `restarting` is whether the agent restarts with the change. */
export async function putAgentHelperModel(
  name: string,
  change: HelperModelChange,
): Promise<AgentHelperModel & { restarting: boolean }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/helper-model`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  return parse<AgentHelperModel & { restarting: boolean }>(res);
}

/** `GET /api/catalog/helper-models`: what New agent offers under the model.
 * `default` is the room's, which a new agent follows unless its maker picks
 * another. `on` false means the room's runtime is older than `min_runtime`. */
export type HelperModelsCatalog = { models: CatalogModel[]; default: string | null; on: boolean; min_runtime: string };

export async function fetchHelperModels(): Promise<HelperModelsCatalog> {
  const res = await fetch("/api/catalog/helper-models");
  return parse<HelperModelsCatalog>(res);
}

/** One row of the admin Models page's helper table. `offered` false is a
 * model the room no longer offers that an agent still uses as its helper. */
export type AdminHelperModel = {
  id: string;
  label: string;
  provider_tag: string | null;
  helper: boolean;
  recommended: boolean;
  agents: number;
  offered: boolean;
};

/** `following` is how many agents have no choice of their own and use the
 * room's `default`. */
export type AdminHelperModels = {
  models: AdminHelperModel[];
  default: string | null;
  following: number;
  recommendation: string;
  min_runtime: string;
};

export async function fetchAdminHelperModels(): Promise<AdminHelperModels> {
  const res = await fetch("/api/admin/models/helper");
  return parse<AdminHelperModels>(res);
}

/** `default: null` leaves the default to the room. `restarting` names the
 * agents that follow the default and restart once with the change. */
export async function putAdminHelperModels(
  change: { allowed: string[]; default: string | null },
): Promise<AdminHelperModels & { restarting: string[] }> {
  const res = await fetch("/api/admin/models/helper", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  return parse<AdminHelperModels & { restarting: string[] }>(res);
}

/** The version half of an image ref: the tag when the ref has one, also
 * for `repo:tag@sha256:...`; the digest's first 12 hex for a digest-only
 * ref; `latest` for a bare repository (the card's rule,
 * composer.runtime_version). For a line where the full ref would bury the
 * one word that matters. */
export function versionOf(ref: string): string {
  const at = ref.lastIndexOf("@");
  const name = at === -1 ? ref : ref.slice(0, at);
  const colon = name.lastIndexOf(":");
  if (colon > name.lastIndexOf("/")) {
    return name.slice(colon + 1);
  }
  if (at !== -1) {
    const digest = ref.slice(at + 1);
    const sep = digest.indexOf(":");
    return sep === -1 ? digest.slice(0, 12) : digest.slice(0, sep + 13);
  }
  return "latest";
}

/** "$1.23", or "under $0.01" for an amount that would print as zero. */
export function formatCost(cost: number): string {
  if (cost > 0 && cost < 0.01) return "under $0.01";
  return `$${cost.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

/** "950", "12.4K", "3.1M": a token or call count short enough for a cell. */
export function formatCount(n: number): string {
  return n.toLocaleString(undefined, { notation: "compact", maximumFractionDigits: 1 });
}

export async function fetchAdminAddons(): Promise<AdminAddon[]> {
  const res = await fetch("/api/admin/addons");
  const body = await parse<{ addons: AdminAddon[] }>(res);
  return body.addons;
}

/** The directory sweep (issue #274): the switchboard's directory against the
 * room's agents. `retired` is what the room registered for agents it no
 * longer has (would retire on a dry run, did retire otherwise); `kept` is
 * every entry with an agent behind it; `live` has no agent row but runs in
 * the cluster and is never touched; `unknown` was registered by hand or by
 * another room and is never touched; `failed` is what the switchboard
 * refused to retire. `note` says why nothing was retired when the cluster
/** Access through bab (design 2026-10-27). One permission in a vendor's tree;
 * the tier is a column. Whether an account's connection honours it is the
 * account's `ceiling`, so the same tree serves every account of the vendor. */
export type AccessPermission = {
  name: string;
  tier: "read" | "mutate" | "destroy" | string;
  description: string | null;
  /** What the row is called on the page (GitHub's "Read", "Review pull
   * requests", "Open pull requests"); null for a row named by its id. */
  label: string | null;
  /** Whether holding it puts any tool in front of an agent (issue #474).
   * False greys the row: a grant that would open nothing is not asked for.
   * Absent on an older server, which reads as true. */
  tool?: boolean;
  /** A level, from the permission service's catalogue: `all` is every read
   * permission on the connection in one (at most one per vendor), `area` is
   * one part of it. Absent for an ordinary permission, and on a permission
   * service that has no levels. */
  level?: "all" | "area" | string | null;
  /** The read permissions a level includes, by name. Holding the level
   * counts as holding these; the permission service decides that. */
  covers?: string[];
  /** True for a permission that is no longer offered but may still be held. */
  hidden?: boolean;
  /** True for a change that is requested for exactly what it is for, through
   * an assistant connected to the room. It is never a row to tick. */
  shape?: boolean;
};

/** What a scoped request or grant is for: for each thing its change is
 * narrowed by, the values named (`where`), with what a person calls a value
 * where the connection gave it a name (`labels`). */
export type AccessScope = {
  where: Record<string, string[]>;
  labels?: Record<string, Record<string, string>>;
  widened_because?: string | null;
  days?: number | null;
  /** The cloud account a change is for, where the connection is one. */
  account?: { name?: string | null; id?: string | null; partition?: string | null } | null;
};
/** One thing a reviewer is shown as wider than suggested. `dimension` is
 * null for a flag about the request as a whole. */
export type AccessFlag = { dimension: string | null; sentence: string; value?: string };
/** How one argument of a tool call is held: to listed values, to a pattern,
 * or not at all. `optional` is an argument a call may leave out. */
export type AccessOpensArgument = { argument: string; one_of?: string[]; like?: string; any?: boolean; optional?: boolean };
/** One exact thing a change opens, as the permission service says it, in one
 * of four forms: a REST rule (`method`, `path`), an AWS statement (`service`
 * `aws` with `actions`, `resources` and `conditions`, operator then key then
 * values), a call to a tool of a carried MCP server (`tool`, `arguments`,
 * and `line`, a ready sentence) or a custom change over REST (`custom` true
 * with `service`, `method`, `path`, `body` and the address it is sent to,
 * `base`). `lib/opens.ts` reads all four, and lists the keys of any other
 * form. */
export type AccessOpens = {
  service?: string;
  method?: string;
  path?: string;
  text?: string[];
  about?: string;
  /** A custom change over REST: `any` when the request named no key of the
   * body, else the keys a body may set. */
  body?: "any" | { keys?: string[] } | string;
  custom?: boolean;
  /** Where the service is, when the check knew it. */
  base?: string;
  actions?: string[];
  resources?: string[];
  conditions?: Record<string, Record<string, string[] | string>>;
  tool?: string;
  arguments?: AccessOpensArgument[];
  line?: string;
  [key: string]: unknown;
};
/** One thing a change is narrowed by, as the Review pane needs it. */
export type AccessDimension = { name: string; about?: string | null; values?: string; when_absent?: string | null; example?: string | null };

/** What a change approved for one scope reaches in this room. `held` false:
 * the room cannot hold a change to its scope on this target yet, so a
 * change there opens no tool. `closed`: tools the room keeps closed to every
 * agent, each with why. `notes`: sentences to read before asking. */
export type ChangeReachBody = { held: boolean; closed: { tool: string; why: string }[]; notes: string[] };
/** The same for a connection, with the id a change is asked for on (null:
 * none can be asked for yet, and a note says what comes first). */
export type ChangeReach = ChangeReachBody & { ask_on: string | null };

/** Write access an agent holds on one connection for exactly what it is for
 * (a scoped grant), or, with `legacy`, a write permission granted whole
 * before changes were scoped. `said` is the line to show. */
export type ApprovedChange = {
  grant_id: number;
  said: string;
  shape: string | null;
  approved_by: string | null;
  /** RFC 3339. */
  approved_at: string | null;
  term: string;
  days: number | null;
  /** RFC 3339, or null for a change with no end date. */
  expires_at: string | null;
  flags: AccessFlag[];
  legacy: boolean;
  /** A change no described option covers, as the permission service marks it. */
  custom?: boolean;
  /** What this change reaches in this room; null where that is not a question. */
  reach?: ChangeReachBody | null;
};
/** A scoped request that waits for a reviewer. */
export type PendingChange = {
  request_id: number;
  said: string;
  shape: string | null;
  requested_by: string | null;
  requested_at: string | null;
  term: string;
  days: number | null;
  flags: AccessFlag[];
  custom?: boolean;
  /** Whether this person may take the request back, in a room whose
   * permission service can. Absent on an older server. */
  can_take_back?: boolean;
  reach?: ChangeReachBody | null;
};

/** One account, project or subscription of a cloud vendor, or the single
 * connection of a service vendor. `connected` is whether the permission
 * service can mint for it yet; `ceiling` is the most any agent may hold there.
 *
 * GitHub (issue #365) has exactly one account per agent: the agent's own
 * repository set (`has_repo_set` true, `id` the child integration the
 * requests target, `repositories` filled) or, before one is saved, a
 * placeholder carrying the connection's id with no repositories. */
export type AccessAccount = {
  id: string;
  name: string;
  connected: boolean;
  ceiling: string[];
  /** The organization row this account sits under, when it does. */
  organization: string | null;
  account_id: string | null;
  repositories: string[];
  has_repo_set: boolean;
  /** A GitHub set that is every repository the room's GitHub app can see,
   * for Read alone, instead of `repositories`. */
  all_repositories?: boolean;
  /** This connection's read access as levels, for an assistant that asks for
   * one part of it by name (`bab.connection_access`). The Access tab draws
   * `read_access` instead. Present when the permission service has levels
   * and the block fits the vendor. */
  read?: AccessRead;
  /** How write access is asked for on this connection: `choice` (its whole
   * write permissions are rows of `write`) or `assistant` (one change at a
   * time, through an assistant). Absent on an older server. */
  write_by?: WriteWay;
  /** The whole write permissions asked for by name here, one row each. None
   * on a connection whose write is asked for through an assistant. */
  write?: AccessRow[];
  /** This connection as one choice of three, where its whole offer is one
   * read and one write permission (a connected MCP server). Null anywhere
   * else, where the Read switch and the write rows say it. */
  read_write?: ReadWriteChoice | null;
  /** The write access held here for exactly what it is for, and the requests
   * for more that wait for a reviewer. Absent on an older server. */
  approved_changes?: ApprovedChange[];
  pending_changes?: PendingChange[];
  /** This connection's read access as the one switch the Access tab draws
   * (api `bab.py` `read_switch`). */
  read_access?: ReadAccess;
  /** Read-tier permissions the switch does not stand for (using a project's
   * models is not reading), asked for one by one like a write permission. */
  other?: AccessRow[];
  /** What a change can reach on this connection in this room, at a vendor
   * that takes changes; null or absent anywhere else. */
  change_reach?: ChangeReach | null;
};

/** One connection as no access, read only, or read and write (api `bab.py`
 * `read_write`). `held` is where the agent stands; `other` is anything those
 * three do not say (the write permission without read access). `waiting` is
 * what a request that waits would bring it to. */
export type ReadWriteChoice = {
  held: "none" | "read" | "read_write" | "other" | string;
  waiting: "read" | "read_write" | null;
  /** The write permission's row: its name, its words, where it stands. */
  write: AccessRow;
  /** What read only would request now, by name. */
  asks_read: string[];
  /** Each request that waits for either: what Take back withdraws. */
  requests: { id: number; requested_by: string | null }[];
  requested_by: string | null;
  requested_at: string | null;
  /** Whether this person may take those back. */
  can_take_back?: boolean;
};

/** One connection's read access, on or off. `on`: the agent holds the
 * connection's read access, which at a vendor with a full read level is
 * exactly that level. `part`: it holds some of it (a narrower
 * read asked for through an assistant, or permissions no longer offered).
 * `waiting`: it holds none and a read request waits for a reviewer. */
export type ReadAccess = {
  state: "on" | "off" | "part" | "waiting" | string;
  /** What turning it on would request now, by name. Empty: nothing to ask. */
  asks: string[];
  /** What read access is on this connection, in the catalogue's words. */
  covers: string | null;
  /** What is held, in a few words, when `state` is `part`. */
  part: string[];
  /** Why it cannot be turned on, when it cannot. */
  why_not: string | null;
  /** Whether a read request waits for a reviewer, who asked and when. */
  waiting: boolean;
  requested_by: string | null;
  requested_at: string | null;
  /** Each read request that waits: what taking the switch's request back
   * withdraws. Absent on an older server. */
  requests?: { id: number; requested_by: string | null }[];
  /** Whether this person may take those back, in a room whose permission
   * service can. */
  can_take_back?: boolean;
  /** Every read grant on the connection: what turning it off revokes. */
  held: { grant_id: number; name: string; label: string; expires_at: string | null; granted_by: string | null }[];
  /** The earliest end among `held` (RFC 3339), or null when none ends. */
  expires_at: string | null;
};

/** Where one row of a connection stands, the first that applies:
 * `granted`, `pending` (waiting for a reviewer), `no_tool` (no tool uses it
 * yet), `repositories_required` (GitHub: needs picked repositories),
 * `not_permitted` (above the connection's ceiling), `included` (reached
 * through a level the agent holds, named in `included_in`; it can still be
 * requested by itself), or `available`. */
export type AccessRowStatus = "granted" | "pending" | "no_tool" | "repositories_required" | "not_permitted" | "included" | "available";
export type AccessRow = {
  name: string;
  label: string | null;
  description: string | null;
  tier: "read" | "mutate" | "destroy" | string;
  status: AccessRowStatus | string;
  /** The grant behind a `granted` row: what Revoke takes. */
  grant_id: number | null;
  /** RFC 3339, or null for a standing grant and for a row not granted. */
  expires_at: string | null;
  included_in: string | null;
  /** On a row of `areas`: whether the `all` level includes it. */
  covered_by_all?: boolean;
};
export type AccessRead = {
  /** `all` when the agent holds or has asked for the `all` level, `areas`
   * when it holds or has asked for part, else `none`. */
  state: "none" | "areas" | "all" | string;
  /** The level that is every read permission; null for a vendor without one. */
  all: AccessRow | null;
  /** The rows to choose in place of the level: the vendor's areas, or its
   * read permissions when it has no areas (`areas_kind`). */
  areas: AccessRow[];
  areas_kind: "areas" | "permissions" | string;
  /** Read rows outside that choice: a read permission no level covers, or
   * every read row of a vendor with no `all` level. */
  other: AccessRow[];
  /** Permissions no longer offered that the agent still holds. */
  individual: { name: string; label: string | null; tier: string; grant_id: number; expires_at: string | null }[];
};

/** One vendor in the picker: a cloud (accounts underneath) or a service (one
 * connection), with its permissions grouped the vendor's way. */
export type AccessVendor = {
  id: string;
  kind: "cloud" | "service" | string;
  label: string;
  /** Whether the ROOM is connected to this vendor (issue #371): a cloud with at
   * least one connected account, a service with a connection. The Access tab
   * lists connected vendors only. */
  connected: boolean;
  account_noun: string | null;
  organizations: { id: string; name: string }[];
  accounts: AccessAccount[];
  groups: { name: string; permissions: AccessPermission[] }[];
  tiers: { name: string; lease_seconds: number; validity_days: number | null }[];
  /** The newest failed or refused lease for this agent at this vendor in the
   * last day (issue #382), or null: none, or a lease landed since. The
   * reason is the permission service's own sentence; it names no secret.
   * Absent on an older server. */
  last_failure?: AccessFailure | null;
  /** True for one MCP server a room admin connected: a row of its own on the agent's
   * tab, `label` the name the admin gave it and `id` `mcp:<connection>`. */
  server?: boolean;
  /** Google Workspace alone: the agent's own Google address, the one a person shares a
   * file, a folder or a shared drive with. */
  address?: string;
};

export type AccessFailure = {
  /** RFC 3339. */
  at: string;
  kind: "lease.failed" | "lease.refused" | string;
  reason: string;
};

export type AccessGrant = {
  id: number;
  agent: string;
  integration: string;
  permission: string;
  tier: string | null;
  gated: boolean;
  /** RFC 3339, or null for a standing grant. */
  expires_at: string | null;
  granted_by: string;
  created_at: string;
  request_id: number | null;
  state: "active" | "expired" | string;
  /** `scoped` for write access held for exactly what it is for, with the
   * permission service's own account of it. Absent on any other grant. */
  kind?: "scoped" | string;
  shape?: string;
  said?: string;
  scope?: AccessScope | null;
  flags?: AccessFlag[];
  days?: number | null;
  term?: string;
  requested_by?: string | null;
  reason?: string | null;
  opens?: AccessOpens[];
  /** A change no described option covers, as the permission service marks it. */
  custom?: boolean;
};

export type AccessRequest = {
  id: number;
  agent: string;
  integration: string;
  permissions: string[];
  tiers: Record<string, number>;
  /** `repositories` is an owner's pick on a GitHub set the agent already
   * holds a level on: `proposal` is what it would change, `permissions` the
   * levels the new repositories would be reached with. */
  kind: "standing" | "lease" | "repositories" | "scoped" | string;
  status: "pending" | "approved" | "refused" | "denied" | "withdrawn" | string;
  requested_by: string;
  note: string | null;
  created_at: string;
  decided_at: string | null;
  decided_by: string | null;
  reason: string | null;
  outcome: Record<string, string>;
  /** Added by the room on the Review pane: the agent's owner and team. */
  owner?: string | null;
  team?: string | null;
  /** A GitHub request's repository set (issue #365), for the reviewer. */
  repositories?: string[];
  /** The request's set is every repository, for Read alone. */
  all_repositories?: boolean;
  proposal?: { added: string[]; removed: string[]; all?: boolean } | null;
  /** A scoped request (`kind` `scoped`) is one change for exactly what it is
   * for, in the permission service's own words: the line a reviewer reads
   * (`said`), the exact things it opens and what it never does, what is
   * flagged as wider than suggested, and how long it would last. `note` is
   * why it was asked, as the requester's assistant wrote it. */
  shape?: string;
  said?: string;
  scope?: AccessScope | null;
  opens?: AccessOpens[];
  does_not_open?: string[];
  flags?: AccessFlag[];
  days?: number | null;
  term?: string;
  /** On a waiting scoped request, from the room: what its change is narrowed by. */
  dimensions?: AccessDimension[];
  /** A change no described option covers, asked for by naming exactly what
   * it opens. The permission service marks its own row, so the mark stays
   * once the request is decided; for a waiting request the room adds the
   * mark of the option it was asked through, where an older service does
   * not. The Review pane and the Access tab label it. */
  custom?: boolean;
  /** What a waiting change would reach in this room, for its reviewer. */
  reach?: ChangeReachBody | null;
};

export type AgentAccess = {
  agent: string;
  team: string | null;
  grants: AccessGrant[];
  pending: AccessRequest[];
  vendors: AccessVendor[];
  can_request: boolean;
  can_decide: boolean;
  /** Whether this person may remove a permission the agent holds: the
   * owner, a manager or an operator. Absent on an older server, where
   * removing was a room admin's (`can_decide`). */
  can_revoke?: boolean;
  /** Only for an agent that runs its team's own code, in a room with a
   * gateway: whether its repository carries the room's wiring yet. Until
   * it does, the agent cannot use what it holds here. */
  wiring?: { state: "wired" | "waiting" | "owed"; pull_request: string | null } | null;
};

export type AccessLease = {
  id: number;
  agent: string;
  integration: string;
  permissions: string[];
  task: string | null;
  minter: string;
  issued_at: string;
  expires_at: string;
};

export type AgentLeases = { available: boolean; leases: AccessLease[]; note?: string };

/** One repository the room's GitHub installation can see (issue #365). */
export type GithubRepository = {
  full_name: string;
  private: boolean;
  default_branch: string | null;
};

/** What an owner's pick would change on a set that waits for a reviewer. */
export type RepositoryPick = {
  id: number;
  added: string[];
  removed: string[];
  /** The pick is every repository, for Read alone. */
  all?: boolean;
  requested_by: string | null;
  created_at: string | null;
};

/** `GET /api/agents/{name}/github/repositories`: the installation's
 * repositories with the agent's current set marked. `available` false means
 * the room cannot list them (no GitHub connection, or the vendor refused)
 * and `note` says so in a sentence. */
export type GithubRepositories = {
  available: boolean;
  repositories: GithubRepository[];
  selected: string[];
  /** The set is every repository the room's GitHub app can see, for Read
   * alone; `selected` is then empty. */
  all?: boolean;
  /** A pick on a set the agent already holds a level on, waiting for a
   * reviewer; `selected` stays the set in force until it is allowed. */
  waiting?: RepositoryPick | null;
  note: string | null;
  /** How many repositories the room can see in all (issue #368); the
   * picker's search placeholder says it. Absent on an older server, where
   * the list's own length is the answer. */
  total?: number;
};

export async function fetchGithubRepositories(name: string): Promise<GithubRepositories> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/github/repositories`);
  return parse<GithubRepositories>(res);
}

/** Writes or replaces the agent's repository set. `integration` is the child
 * the agent's GitHub permission requests then target. 422 with a sentence on
 * an empty set or a repository the installation cannot see. `every` asks for
 * every repository the installation can see instead, for Read alone. Once the
 * agent holds a level on the set, what widens it waits for a reviewer: the
 * answer is a 202 whose `repositories` (and `all`) are the set in force and
 * whose `waiting` is the pick. */
export async function putGithubRepositories(
  name: string,
  repositories: string[],
  every = false,
): Promise<{ integration: string; repositories: string[]; all?: boolean; changed: boolean; waiting?: RepositoryPick | null }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/github/repositories`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(every ? { all: true } : { repositories }),
  });
  return parse(res);
}

export async function fetchAgentAccess(name: string): Promise<AgentAccess> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/access`);
  return parse<AgentAccess>(res);
}

export async function requestAgentAccess(
  name: string,
  input: { integration: string; permissions: string[]; note?: string | null },
): Promise<AccessRequest> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/access/requests`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return parse<AccessRequest>(res);
}

export async function revokeAgentAccess(name: string, grantId: number): Promise<{ revoked: number }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/access/grants/${grantId}`, { method: "DELETE" });
  return parse<{ revoked: number }>(res);
}

/** One press of the Access tab's Read access switch. On files one request for
 * every read permission the connection allows that the agent does not hold
 * (`requested`), for a reviewer; `changed` false means there was nothing to
 * ask. 409 with a sentence where the connection allows no read access. */
export type ReadAccessOn = { agent: string; connection: string; changed: boolean; requested: string[]; request_id: number | null; status: string | null };
/** Off revokes every read permission the agent holds there (`revoked`). */
export type ReadAccessOff = { agent: string; connection: string; changed: boolean; revoked: string[] };

export async function turnOnReadAccess(name: string, connection: string): Promise<ReadAccessOn> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/access/read`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ connection }),
  });
  return parse<ReadAccessOn>(res);
}

export async function turnOffReadAccess(name: string, connection: string): Promise<ReadAccessOff> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/access/read?connection=${encodeURIComponent(connection)}`, { method: "DELETE" });
  return parse<ReadAccessOff>(res);
}

/** A request taken back while it still waited: it reads `withdrawn` from
 * then on, with who took it back, and is never a denial. */
export type AccessWithdrawn = {
  id: number;
  status: string;
  connection: string;
  kind: string;
  permissions: string[];
  said: string | null;
  requested_by: string | null;
  decided_by: string | null;
  decided_at: string | null;
  reason: string | null;
};

export async function withdrawAccessRequest(name: string, requestId: number, reason?: string): Promise<AccessWithdrawn> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/access/requests/${requestId}/withdraw`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(reason ? { reason } : {}),
  });
  return parse<AccessWithdrawn>(res);
}

export async function fetchAgentLeases(name: string, days: number): Promise<AgentLeases> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/leases?days=${days}`);
  return parse<AgentLeases>(res);
}

export async function fetchAccessRequests(status: "pending" | "all"): Promise<AccessRequest[]> {
  const res = await fetch(`/api/admin/access/requests?status=${status}`);
  const body = await parse<{ requests: AccessRequest[] }>(res);
  return body.requests;
}

/** Every vendor the room knows with its accounts and its permission tree,
 * for no agent in particular: the Review pane reads it to name a level. */
export async function fetchAccessPicker(): Promise<AccessVendor[]> {
  const res = await fetch("/api/access/picker");
  const body = await parse<{ vendors: AccessVendor[] }>(res);
  return body.vendors;
}

export type AccessDecision = { id: number; status: string; outcome?: Record<string, string>; reason?: string | null };

/** What a reviewer changes when approving one scoped request. `scope` is the
 * request's own with values taken away, or with values for a dimension it
 * left open. `days` is how long the grant lasts, null for no end date. A key
 * left out keeps what the request asked for. */
export type AccessNarrowing = { scope?: Record<string, string[]>; days?: number | null };

export async function decideAccessRequests(
  ids: number[],
  verdict: "approve" | "deny",
  reason?: string | null,
  narrowing?: AccessNarrowing,
): Promise<AccessDecision[]> {
  const res = await fetch("/api/admin/access/decide", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids, verdict, reason: reason ?? null, ...(narrowing ?? {}) }),
  });
  const body = await parse<{ results: AccessDecision[] }>(res);
  return body.results;
}

/** One agent's holdings at one vendor, for Admin > Agent connections (issue
 * #371): its own connections there (a GitHub repository set), what it holds
 * and what is leased right now. */
export type AgentVendorHoldings = {
  vendor: string;
  label: string;
  connections: { id: string; name: string; repositories: string[]; all_repositories?: boolean }[];
  grants: {
    id: number;
    integration: string;
    permission: string;
    tier: string | null;
    expires_at: string | null;
    granted_by: string;
    state: "active" | "expired" | string;
  }[];
  leases: {
    id: number;
    integration: string;
    permissions: string[];
    task: string | null;
    issued_at: string;
    expires_at: string;
    via: string | null;
  }[];
};

export type AgentConnectionsEntry = {
  name: string;
  team: string | null;
  status: string;
  /** Empty for an agent that holds nothing anywhere; it is still listed. */
  vendors: AgentVendorHoldings[];
};

export type AgentConnections = { agents: AgentConnectionsEntry[]; fetched_at: string };

export async function fetchAgentConnections(): Promise<AgentConnections> {
  const res = await fetch("/api/admin/access/agents");
  return parse<AgentConnections>(res);
}

/** The admin Overview's Agent connections figure: how many agents hold
 * access anywhere right now, from `GET /api/admin/access/summary`, the
 * room's cheap count (never the pane's full read). */
export type AccessSummary = { agents_with_access: number; agents: number; fetched_at: string };

export async function fetchAccessSummary(): Promise<AccessSummary> {
  const res = await fetch("/api/admin/access/summary");
  return parse<AccessSummary>(res);
}

export async function fetchAccessLeases(): Promise<AccessLease[]> {
  const res = await fetch("/api/admin/access/leases");
  const body = await parse<{ leases: AccessLease[] }>(res);
  return body.leases;
}

export async function syncAccessTopology(): Promise<{ agents: number; removed: number }> {
  const res = await fetch("/api/admin/access/sync", { method: "POST" });
  return parse<{ agents: number; removed: number }>(res);
}

export async function fetchWhoami(): Promise<Whoami> {
  const res = await fetch("/api/whoami");
  return parse<Whoami>(res);
}

/** One chat turn. `asks` is on a reply that is a question the agent stopped
 * to ask: it goes on when the person answers, and the next message carries
 * the answer like any other. */
export async function chatWithAgent(
  name: string,
  messages: ChatMessage[],
): Promise<{ reply: string; asks?: boolean }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ messages }),
  });
  return parse<{ reply: string; asks?: boolean }>(res);
}

/**
 * `POST /api/agents/{name}/teach` (Task 1's "a chat moment becomes a taught
 * memory" route, fronted by Task 2's per-bubble "Teach this" gesture): posts
 * the operator's distilled/edited note text verbatim as `{text}`. The route
 * formats and names it server-side before pushing it either straight to the
 * repo (Task 5's `mode: "instant"`, no `sha` yet since nothing pushed) or as
 * a one-shot `bundle/intake/*` upload (`mode: "archive"`, same as
 * `uploadIntake` below, `sha` is the pushed commit's). `mode` missing
 * entirely (an older server) reads as `"archive"` too. 422 on empty/oversized
 * text, 409 when the agent isn't ready, both surfaced as an `ApiError`
 * through `parse`, same as every other mutation in this file.
 */
/** What a teach lands as. `learning` (issue #269) is the approved,
 * `source: "taught"` row the room recorded behind the note, so the
 * Learnings table can show it at once; an older room omits it. */
export type TeachResult = {
  filename: string;
  mode?: "instant" | "archive";
  sha?: string;
  learning?: Learning;
};

export async function teachAgent(name: string, text: string): Promise<TeachResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/teach`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  return parse<TeachResult>(res);
}

/** The terminal's one flattened, chronological feed (`GET /api/colleagues/
 * feed`, terminal redesign) -- replaces the old card grid's `
 * listColleagueConversations`/`fetchColleagueConversation` pair (and their
 * "show everything" toggle) entirely: one call, full text, already sorted.
 * `agent` is always sent, never optional -- the caller is always mounted
 * under one specific agent's Chat tab, so a viewer only ever sees the
 * conversations THAT agent participates in, same "server decides, UI just
 * carries the filter" discipline as everywhere else in this room. A 409
 * (the switchboard isn't wired on this room) surfaces as an `ApiError`
 * carrying that status, same as any other route; the caller
 * (`ColleagueConversations.svelte`) treats that status specifically as
 * "render nothing" rather than a scary error banner. */
export async function fetchColleagueFeed(agent: string): Promise<ColleagueFeed> {
  const res = await fetch(`/api/colleagues/feed?agent=${encodeURIComponent(agent)}`);
  return parse<ColleagueFeed>(res);
}

export async function checkAvailability(
  name: string,
): Promise<{ available: boolean; reason: string | null }> {
  const res = await fetch(`/api/availability?name=${encodeURIComponent(name)}`);
  return parse<{ available: boolean; reason: string | null }>(res);
}

/** Where a guardrail rule came from (issue #524). `repository` is a line
 * written straight into the agent's repository, with no record in the room. */
export type GuardrailSourceKind = "person" | "persona" | "skill" | "correction" | "repository";

export type GuardrailRule = {
  id: number | null;
  /** The rule's words, without the people it names. */
  text: string;
  /** The people the rule is about ("Only answer these people"), from the
   * directory. The agent is told who sent each message and matches them by
   * email. */
  people: Person[];
  /** Emoji the rule is about, as Slack's reaction events name them (no
   * colons; thumbsup is "+1"). */
  emoji: string[];
  /** Slack channels the rule is about, by name without the #. */
  channels: string[];
  /** Repositories the rule is about, as owner/name. */
  repositories: string[];
  /** The rule as the agent reads it: its words, then what it names. */
  line: string;
  source: { kind: GuardrailSourceKind; ref: string | null };
  added_by: string | null;
  added_at: string | null;
  edited_by: string | null;
  edited_at: string | null;
  /** How often a person said the agent broke this rule, and when last. */
  breaks: number;
  last_broken_at: string | null;
};

export type GuardrailsResponse = {
  rules: GuardrailRule[];
  limit_chars: number;
  used_chars: number;
  /** The version the list was read at, sent back as `base_sha` on a save so a
   * change someone else made in the meantime is refused, not overwritten. */
  sha: string;
  /** Whether the room's runtime reads guardrails. Off, the list is shown and
   * cannot be saved; an agent's rules are in its persona. */
  enabled: boolean;
  /** Whether this caller may change the list (the owner, an operator or a
   * manager, on an agent the room composed). */
  can_edit: boolean;
  /** Whether this caller may say the agent broke a rule (anyone who may
   * decide its learnings). */
  can_report: boolean;
  /** Breaks of one rule before the panel says it wants a check. */
  breaks_before_a_check: number;
};

/** One line of a save: `id` keeps an existing rule's source through an edit;
 * `source_kind`/`source_ref` name where a proposed rule came from. */
export type GuardrailRuleIn = {
  text: string;
  people?: Person[];
  emoji?: string[];
  channels?: string[];
  repositories?: string[];
  id?: number | null;
  source_kind?: Exclude<GuardrailSourceKind, "repository">;
  source_ref?: string | null;
};

export async function getGuardrails(name: string): Promise<GuardrailsResponse> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/guardrails`);
  return parse<GuardrailsResponse>(res);
}

/** `POST /api/agents/{name}/guardrails/{id}/broken`: the agent broke this
 * rule. Answers the rule with its new count. */
export async function reportGuardrailBroken(name: string, ruleId: number): Promise<GuardrailRule> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/guardrails/${ruleId}/broken`,
    { method: "POST" },
  );
  return parse<GuardrailRule>(res);
}

/** `PUT /api/agents/{name}/guardrails`: the whole list, in order. `mode:
 * "instant"` means the running agent has it for its next task; `"archive"`
 * means it reaches the agent at its next restart. */
export async function saveGuardrails(
  name: string,
  rules: GuardrailRuleIn[],
  baseSha: string | null,
): Promise<GuardrailsResponse & { mode: "instant" | "archive" }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/guardrails`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ rules, base_sha: baseSha }),
  });
  return parse<GuardrailsResponse & { mode: "instant" | "archive" }>(res);
}

export type KnowledgeFile = { name: string; content: string };

export async function listKnowledge(name: string): Promise<KnowledgeFile[]> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/knowledge`);
  const data = await parse<{ files: KnowledgeFile[] }>(res);
  return data.files;
}

/**
 * `PUT /api/agents/{name}/knowledge/{filename}` (fast-memory-lane,
 * arc3c Task 3): relays through the switchboard first, same instant-lane/
 * archive-lane shape `teachAgent` above documents. `mode: "instant"` (the
 * relay landed live) carries NO `sha` at all -- there is nothing to poll
 * `fetchDeliveryState` for, since the write already happened, not through a
 * rebuild. `mode: "archive"` (or a pre-fast-lane server that never sends
 * `mode`) carries the pushed commit's `sha` as before.
 */
export async function saveKnowledgeFile(
  name: string,
  filename: string,
  content: string,
): Promise<{ sha?: string; mode?: "instant" | "archive" }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/knowledge/${encodeURIComponent(filename)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    },
  );
  return parse<{ sha?: string; mode?: "instant" | "archive" }>(res);
}

/** `DELETE /api/agents/{name}/knowledge/{filename}` -- same instant-lane/
 * archive-lane response shape as `saveKnowledgeFile` above. */
export async function deleteKnowledgeFile(
  name: string,
  filename: string,
): Promise<{ sha?: string; mode?: "instant" | "archive" }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/knowledge/${encodeURIComponent(filename)}`,
    { method: "DELETE" },
  );
  return parse<{ sha?: string; mode?: "instant" | "archive" }>(res);
}

export async function fetchDeliveryState(
  name: string,
  sha: string,
): Promise<{ state: string; detail: string | null }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/knowledge/delivery/${encodeURIComponent(sha)}`,
  );
  return parse<{ state: string; detail: string | null }>(res);
}

/** One candidate memory snippet awaiting a verdict (daily-learnings
 * spec): proposed nightly by the agent from its own conversation journal,
 * parked by the room, inert until a human approves it into memory. */
export type Learning = {
  id: number;
  day: string;
  content: string;
  kind: "fact" | "procedure";
  source: string;
  evidence: string;
  said_by: string | null;
  /** Why remembering this needs a second yes (issue #143): "unattributed"
   * (nobody it can be traced to) and/or "access_change" (it is about who
   * may access what). Older rooms omit it. */
  concerns?: string[];
  status: "pending" | "approved" | "denied" | "expired";
  decided_by: string | null;
  created_at: string | null;
};

/** How a system task the room sends this agent last went (issue #142). */
export type SystemTaskStatus = {
  task: string;
  last_run_at: string | null;
  last_success_at: string | null;
  last_error: string | null;
  consecutive_failures: number;
  failing: boolean;
};

export type LearningsList = { learnings: Learning[]; system_tasks?: SystemTaskStatus[] };

/** What the agent did: tool gateway calls and refusals, and (handler
 * `messages`) what it was asked or asked a colleague through the switchboard.
 * `detail` says in the server's words why a call ended as it did.
 * `connection` is the connection a call ran on, where the record names one.
 * `args_kept` is false for a call whose record keeps no arguments: `args` is
 * then the operation at most. */
export type AgentActivityRow = {
  ts: number | null;
  handler: string;
  tool: string;
  outcome: "ok" | "error" | "denied" | string;
  args: string;
  ms: number | null;
  detail: string;
  connection?: string | null;
  args_kept?: boolean;
};
export type AgentActivity = { available: boolean; note: string | null; rows: AgentActivityRow[] };

/** One thing a connected agent's page says about where it stands
 * (`kobo_api.connected_checks`): the sentence is the server's. */
export type AgentCheck = {
  id: "running" | "gateway" | "slack" | string;
  state: "ok" | "waiting" | "missing" | "idle" | string;
  line: string;
  at: string | null;
  pull_request: string | null;
};
export type AgentChecks = { checks: AgentCheck[] };

export async function fetchAgentChecks(name: string): Promise<AgentChecks> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/checks`);
  return parse<AgentChecks>(res);
}

export async function fetchActivity(name: string, days = 7): Promise<AgentActivity> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/activity?days=${days}`);
  return parse<AgentActivity>(res);
}

export async function listLearnings(name: string): Promise<LearningsList> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/learnings?status=all`,
  );
  return parse<LearningsList>(res);
}

export async function decideLearning(
  name: string,
  id: number,
  action: "approve" | "deny",
  content?: string,
  confirm = false,
): Promise<void> {
  const body: { content?: string; confirm?: boolean } = {};
  if (action === "approve" && content !== undefined) body.content = content;
  if (action === "approve" && confirm) body.confirm = true;
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/learnings/${id}/${action}`,
    Object.keys(body).length > 0
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : { method: "POST" },
  );
  await parse(res);
}

export async function decideLearningsBulk(
  name: string,
  ids: number[],
  action: "approve" | "deny",
): Promise<void> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/learnings/bulk`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids, action }),
    },
  );
  await parse(res);
}

/** One entry of `GET /api/agents/{name}/skills`: a catalog pick, a skill
 * from a publisher the room offers, or a locally-authored guardrail skill,
 * all served by the same shape. `team` and `sha` are set for a catalog pick
 * (the catalog team it came from, and the catalog's current pin for it);
 * both are `null` for a local skill, which carries no catalog provenance at
 * all. A `vendor` skill has no team: `sha` is the commit the room read it
 * at, and it says its `publisher` by name with the `repo` and `path` it
 * came from. `editable` is `true` exactly when `source === "local"`: any
 * other skill's content is not something this room edits in place. */
export type AgentSkill = {
  name: string;
  team: string | null;
  source: "catalog" | "local" | "vendor";
  sha: string | null;
  editable: boolean;
  publisher?: string | null;
  repo?: string | null;
  path?: string | null;
};

/** `GET /api/agents/{name}/skills`: what the room has on record for the
 * agent, answered at once. `checked_at` is when that record was last set
 * against the agent's own files (null: never), and `checking` says a check
 * is running now, after which the list may differ: a skill somebody added
 * to the agent's files by hand joins it, one somebody removed there leaves. */
export type AgentSkills = {
  skills: AgentSkill[];
  checked_at: string | null;
  checking: boolean;
};

export async function fetchAgentSkills(name: string): Promise<AgentSkills> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/skills`);
  return parse<AgentSkills>(res);
}

/** Whether a skill or runtime change re-registered the agent's card with
 * the switchboard (issue #147): `off` when the room has no switchboard. */
export type DirectorySync = "synced" | "failed" | "off";

/** What the three skill mutations answer with: the pushed commit's sha and
 * the card's re-registration (issue #147). */
export type SkillChange = { sha: string; directory: DirectorySync };

/**
 * Picks a skill from the org catalog for this agent (`team`/`skillName`
 * identify it there). Returns the pushed commit's sha and whether the
 * switchboard got the updated card.
 */
export async function addCatalogSkill(
  name: string,
  skillName: string,
  team: string,
): Promise<SkillChange> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/skills/catalog`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: skillName, team }),
    },
  );
  return parse<SkillChange>(res);
}

/** What a batch add answers with (issue #266): one pushed sha for every
 * skill that landed (`added`), and the picks the room turned away one by
 * one (`refused`, each with its reason) while the rest still landed. */
export type SkillBatchChange = SkillChange & {
  added: string[];
  refused: { name: string; reason: string }[];
};

/** Picks several skills for this agent in one change (one push, one
 * rebuild): from the room's own catalog (`picks`), from the publishers the
 * room offers (`vendor`, each the id of its source and its folder there),
 * or both. Up to 20 of each. A vendor pick the agent already carries from
 * the same place is brought to the commit the room read. */
export async function addCatalogSkills(
  name: string,
  picks: { name: string; team: string }[],
  vendor: { source: string; path: string }[] = [],
): Promise<SkillBatchChange> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/skills/catalog/batch`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(vendor.length > 0 ? { skills: picks, vendor } : { skills: picks }),
    },
  );
  return parse<SkillBatchChange>(res);
}

/** Removes a skill — catalog pick or local guardrail alike, the server's
 * single unified delete path for both classes. */
export async function deleteSkill(
  name: string,
  skillId: string,
): Promise<SkillChange> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/skills/${encodeURIComponent(skillId)}`,
    { method: "DELETE" },
  );
  return parse<SkillChange>(res);
}

/** The current content of one local (guardrail-authored) skill. Never
 * served for a catalog pick — the server 404s that case instead. */
export async function readLocalSkill(
  name: string,
  skillId: string,
): Promise<{ name: string; content: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/skills/local/${encodeURIComponent(skillId)}`,
  );
  return parse<{ name: string; content: string }>(res);
}

/** Saves (creates or overwrites) one local skill's content. */
export async function saveLocalSkill(
  name: string,
  skillId: string,
  content: string,
): Promise<SkillChange> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/skills/local/${encodeURIComponent(skillId)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    },
  );
  return parse<SkillChange>(res);
}

/** One `bundle/intake/*` file — a one-shot upload meant to be ingested into
 * the agent's memory exactly once by a runtime seeder. `status` is derived
 * fresh by the server from git ancestry vs. the live image on every list
 * call, never kobo-side state: `"pending"` until the live pod's commit
 * descends from (or is) the commit that last touched this file,
 * `"ingested"` once it does. */
export type IntakeFile = {
  name: string;
  content_bytes: number;
  status: "pending" | "ingested";
};

export async function listIntake(name: string): Promise<IntakeFile[]> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/intake`);
  const data = await parse<{ files: IntakeFile[] }>(res);
  return data.files;
}

/** Uploads (creates or overwrites) one intake file. Unlike knowledge/skill
 * saves, the filename travels in the request body, not the URL path — this
 * is a one-shot upload, not an edit of a named existing resource.
 *
 * Fast-memory-lane (arc3c Task 4): filenames must satisfy the runtime's own
 * teach-lane rule (lowercase letters/digits/hyphens, 40 chars max, `.md`
 * only) — the server checks this unconditionally, before ever touching the
 * repo, so a `.txt` upload the older, looser server-side rule used to admit
 * now 422s immediately. Same instant-lane/archive-lane response shape as
 * `saveKnowledgeFile`/`teachAgent`: `mode: "instant"` carries NO `sha` (the
 * write already landed live), `mode: "archive"` carries the pushed commit's
 * `sha`. */
export async function uploadIntake(
  name: string,
  filename: string,
  content: string,
): Promise<{ sha?: string; mode?: "instant" | "archive" }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/intake`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename, content }),
  });
  return parse<{ sha?: string; mode?: "instant" | "archive" }>(res);
}

/** Removes an intake file's source upload. `note` is the server's
 * plain-language reminder that this only removes the source file — whatever
 * the runtime seeder already ingested from it into the agent's actual
 * memory stays. */
export async function deleteIntake(
  name: string,
  filename: string,
): Promise<{ sha: string; note: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/intake/${encodeURIComponent(filename)}`,
    { method: "DELETE" },
  );
  return parse<{ sha: string; note: string }>(res);
}

/** One `bundle/tools/*` file — the staged door for an agent's LAW-to-be
 * (2026-08-13 addendum): stored and delivered the same way knowledge/skills
 * are. `delivered` is derived fresh by the server from the same git-ancestry
 * check `IntakeFile.status` uses, never kobo-side state — true once the live
 * pod's commit descends from (or is) the commit that last touched this
 * file. `status` (Task 4: card probe + banner graduation) is present, and
 * always exactly `"enforced"`, only when the server's card probe attests
 * the runtime executes tooling hooks AND isn't currently locked AND this
 * file is delivered — see `ToolingEnforcement`. A pending file, or any file
 * when the runtime isn't attested (or is locked), carries no `status` key
 * at all: delivery truth is never overwritten by enforcement status. */
export type ToolingFile = {
  name: string;
  content_bytes: number;
  delivered: boolean;
  status?: "enforced";
  /** One sentence on what the check does, for a person: the room's own words
   * for its baseline pack, else the file's docstring. Null when there is
   * nothing to say. */
  description?: string | null;
  /** One of the room's own checks, which only a room operator may remove. */
  baseline?: boolean;
  /** Whether this caller may take the check off: the agent's owners for its
   * own checks, a room operator for the room's. */
  can_remove?: boolean;
};

/** Whether the running pod actually enforces `bundle/tools/*` hooks around a
 * reply — probed fresh on every list fetch from the pod's own
 * `/.well-known/agent-card.json` (Task 4), never guessed or cached
 * kobo-side. `attested` is true iff that fetch succeeded AND the card's
 * `enforcement.version` is >= 1; false for a pre-enforcement runtime, an
 * unreachable/still-booting pod, or a card kobo couldn't parse — every one
 * of those reads identically, on purpose. `locked`/`locked_file` are
 * independent of `attested`: a runtime can attest to enforcement and still
 * be locked (a hook file failed to load, so it's serving refusals until
 * fixed or removed). */
export type ToolingEnforcement = {
  attested: boolean;
  locked: boolean;
  locked_file: string | null;
};

export type ToolingListResponse = {
  files: ToolingFile[];
  enforcement: ToolingEnforcement;
};

export async function listTooling(name: string): Promise<ToolingListResponse> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/tooling`);
  return parse<ToolingListResponse>(res);
}

/** Removes a tooling file. These are files, not memories — deleting removes
 * the file, full stop (no "already ingested elsewhere" caveat like
 * `deleteIntake`'s `note`). */
export async function deleteTooling(
  name: string,
  filename: string,
): Promise<{ sha: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/tooling/${encodeURIComponent(filename)}`,
    { method: "DELETE" },
  );
  return parse<{ sha: string }>(res);
}

/**
 * `GET /api/agents/{name}/slack/manifest`: the agent's rendered Slack app
 * manifest (Slack self-service, 2026-08-17) — any signed-in user, ready-
 * gated server-side, same as `connectSlack` below. Unwraps the response's
 * `{"manifest": {...}}` envelope into the plain dict; the caller
 * (`SlackPanel`'s "Show the manifest" control, via `slackManifestQuery` in
 * queries.ts) renders it verbatim, pretty-printed, in a copyable block.
 * Fetched lazily, never on mount: most agent-detail visits aren't setup
 * visits.
 */
export async function fetchSlackManifest(
  name: string,
): Promise<Record<string, unknown>> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/slack/manifest`,
  );
  const data = await parse<{ manifest: Record<string, unknown> }>(res);
  return data.manifest;
}

/**
 * Finishes Slack connect: hands the app id plus the two tokens (all copied
 * by the human from Slack's own app site, per the self-service ceremony) to
 * the server, which validates and stores them. Slack self-service
 * (2026-08-17) added `app_id` to this body — the app now already exists by
 * connect time (a human created it themselves from the manifest above), so
 * its id arrives here instead of getting minted by a retired create-app
 * route. Two-lane Slack (2026-08-17) had already moved the channel list off
 * this call entirely — the channels an agent listens on are whatever's
 * already saved via `saveSlackChannels` below, not something connect
 * carries. Every field passes straight through in the request body and is
 * never logged or otherwise inspected here.
 */
export async function connectSlack(
  name: string,
  body: { app_id: string; bot_token: string; app_token: string },
): Promise<{ sha: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/slack/connect`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return parse<{ sha: string }>(res);
}

/**
 * Saves the full replacement channel list (not a delta — the server's
 * `SlackChannelsRequest` doc is explicit about this). `sha` is present only
 * when the save fired a rewire (the agent was already wired and the list
 * changed) — see `kobo_api.main.save_slack_channels`. An empty list is the
 * deliberate disconnect path, not an error.
 */
export async function saveSlackChannels(
  name: string,
  channels: string[],
): Promise<{ channels: string[]; state: "idle" | "waiting" | "connected"; sha?: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/slack/channels`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ channels }),
    },
  );
  return parse<{
    channels: string[];
    state: "idle" | "waiting" | "connected";
    sha?: string;
  }>(res);
}

/**
 * `PUT /api/agents/{name}/slack/wake`: how Slack wakes the agent in a
 * channel. `manifest_changed` is true when the Slack app's own event list
 * changed with it (crossing between `mention` and the other two), which only
 * a re-applied manifest at Slack can carry out; the panel says so.
 * `applied_now` (2026-11-01) is whether the running agent was given the
 * choice at once and is restarting with it; false means it picks the
 * choice up when it next restarts. Older rooms omit it.
 */
export type SlackWakeResult = {
  wake: SlackWake;
  previous_wake: SlackWake;
  /** The emoji now in force, as the room cleaned them. */
  wake_emoji?: string[];
  /** Where its slash command is answered, as now in force. */
  command_public?: boolean;
  /** What another app's mention may do, as now in force. */
  bot_mentions?: SlackBotMentions;
  manifest_changed: boolean;
  applied_now?: boolean;
  /** The room's own clock at the save (when `applied_now`), so a later
   * health reading is told apart from an older one by `checked_at`. */
  applied_at?: string | null;
  wiring: string;
  /** A connected agent: the choice was delivered and the room restarts the
   * agent once it has landed, a minute or two later. */
  restart_pending?: boolean;
  /** A connected agent whose files do not read the app's values yet, and
   * a pull request the room could not merge for itself: its link. */
  pull_request?: string | null;
};

export async function setSlackWake(name: string, wake: SlackWake): Promise<SlackWakeResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/wake`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ wake }),
  });
  return parse<SlackWakeResult>(res);
}

/** The same route with `command_public` alone: whether the agent answers
 * its slash command in public channels it has not been added to. */
export async function setSlackCommandPublic(name: string, on: boolean): Promise<SlackWakeResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/wake`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ command_public: on }),
  });
  return parse<SlackWakeResult>(res);
}

/** The same route with `bot_mentions` alone: what another Slack app's
 * @-mention may do. The mode stays as it is. */
export async function setSlackBotMentions(name: string, mode: SlackBotMentions): Promise<SlackWakeResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/wake`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bot_mentions: mode }),
  });
  return parse<SlackWakeResult>(res);
}

/**
 * `PUT /api/agents/{name}/slack/reading`: whether the agent may read the
 * channels it is in. `applied_now` is whether the agent is restarting with
 * the change already; false, it has it a few minutes later (a room that
 * still builds each change) or nothing needed to change.
 */
export type SlackReadingResult = {
  reads_channels: boolean;
  previous_reads_channels: boolean;
  sha: string;
  applied_now: boolean;
  applied_at: string | null;
};

export async function setSlackReading(name: string, on: boolean): Promise<SlackReadingResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/reading`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ on }),
  });
  return parse<SlackReadingResult>(res);
}

/**
 * `PUT /api/agents/{name}/memory`: whether the agent keeps memory in
 * conversation. `applied_now` reads as it does for Slack reading above.
 */
export type AgentMemoryResult = {
  on: boolean;
  previous_on: boolean;
  sha: string;
  applied_now: boolean;
  applied_at: string | null;
};

export async function setAgentMemory(name: string, on: boolean): Promise<AgentMemoryResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/memory`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ on }),
  });
  return parse<AgentMemoryResult>(res);
}

/** `PUT /api/agents/{name}/tools-on-demand`: the row as it stands after
 * the change, and whether the agent restarts once to take it. */
export type ToolsOnDemandResult = AgentToolsOnDemand & { restarting: boolean };

export async function setAgentToolsOnDemand(name: string, on: boolean): Promise<ToolsOnDemandResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/tools-on-demand`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ on }),
  });
  return parse<ToolsOnDemandResult>(res);
}

/** The same route with `emoji` alone: the emoji whose reaction also wakes
 * the agent (an empty list for none). The mode stays as it is. */
export async function setSlackWakeEmoji(name: string, emoji: string[]): Promise<SlackWakeResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/wake`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ emoji }),
  });
  return parse<SlackWakeResult>(res);
}

/** `GET /api/agents/{name}/slack`: the Access tab's Slack section. */
export async function fetchSlackApp(name: string): Promise<SlackAppView> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack`);
  return parse<SlackAppView>(res);
}

/**
 * `POST /api/agents/{name}/slack/app` (issue #371): the room creates the
 * agent's Slack app with the Wakes on choice it is born with, and answers
 * with the install link; the owner opens it in the same tab.
 */
export async function createSlackApp(
  name: string,
  wake: SlackWake,
): Promise<{ app_id: string; install_url: string | null; pull_request?: string | null }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/app`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ wake }),
  });
  return parse<{ app_id: string; install_url: string | null; pull_request?: string | null }>(res);
}

/** `DELETE /api/agents/{name}/slack/app`: the app at Slack, its values and
 * the relay row go; the agent restarts. Channels stay saved. */
export async function removeSlackApp(name: string): Promise<{ removed: boolean }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/app`, { method: "DELETE" });
  return parse<{ removed: boolean }>(res);
}

/**
 * `POST /api/agents/{name}/slack/app/update` (issue #484): the room brings
 * an installed app's manifest up to today's and answers with a fresh install
 * link; the owner follows it and approves what is new, once.
 */
export async function updateSlackApp(name: string): Promise<{ install_url: string }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/app/update`, { method: "POST" });
  return parse<{ install_url: string }>(res);
}

/** What the move answers: the new app and its install link, like Create,
 * plus whether the room managed to remove the old app at Slack. */
export type SlackMoveResult = { app_id: string; install_url: string; old_app_removed: boolean };

/**
 * `POST /api/agents/{name}/slack/move` (issue #304, phase 3): a legacy agent
 * (an app from the Slack tab) gets a room-made app in its place. The old app
 * is removed, the new one is created with the agent's current Wakes on and
 * its saved channels, and the owner installs it as usual.
 */
export async function moveSlackApp(name: string): Promise<SlackMoveResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/slack/move`, { method: "POST" });
  return parse<SlackMoveResult>(res);
}

/** The three directory fields an Edit details save/Regenerate hands back,
 * always alongside the pushed commit's sha (persona-metadata plan Task 3) —
 * `PATCH .../metadata` and `POST .../metadata/regenerate` share this exact
 * response shape. */
export type AgentMetadata = {
  team: string;
  purpose_tags: string[];
  capability: string | null;
};

/**
 * Edit details' save: every field optional, the server leaves whatever's
 * omitted at its current stored value (`kobo_api.main.AgentMetadataPatch`).
 * `capability` is only ever sent non-empty here — the server has no way to
 * distinguish "clear this field" from "field omitted", so the caller
 * (`MetadataDetails`) simply never sends an empty string. 422 on a bad team
 * slug ("that doesn't look like a team name"), an over-cap tag list ("Eight
 * tags at most."), or an over-160/unusable capability string; 502 if the
 * card commit itself fails (delivery is the caller's to retry). `sha` is
 * null when nothing was delivered: a connected agent's line is kept by the
 * room and written to no repository.
 */
export async function patchAgentMetadata(
  name: string,
  body: { team?: string; purpose_tags?: string[]; capability?: string },
): Promise<AgentMetadata & { sha: string | null }> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/metadata`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<AgentMetadata & { sha: string | null }>(res);
}

/**
 * Regenerates the agent's capability line against its CURRENT skills and
 * tooling (persona-metadata plan Task 3) — `team`/`purpose_tags` are
 * untouched by this call and simply echoed back at their existing stored
 * value, same response shape as the PATCH above.
 */
export async function regenerateAgentMetadata(
  name: string,
): Promise<AgentMetadata & { sha: string }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/metadata/regenerate`,
    { method: "POST" },
  );
  return parse<AgentMetadata & { sha: string }>(res);
}

/** What `PATCH /api/agents/{name}/runtime` answers with: the image the
 * agent runs on now, the one it left, the commit that re-pinned its
 * Dockerfile, and whether the switchboard got the card naming the new
 * runtime (issue #147). The push IS the deploy -- the agent's own CI rebuilds and
 * rotates the pod on it -- so there is no second call after this one. */
export type AgentRuntimeChange = {
  runtime_image: string;
  previous_runtime_image: string | null;
  sha: string;
  directory: DirectorySync;
};

/**
 * Moves one agent onto a different runtime image (`PATCH
 * /api/agents/{name}/runtime`). The room only ever offers its OWN current
 * image here, from the Harness tab's Model and runtime section, so a
 * caller never types a ref; the server validates the registry root anyway
 * and answers 422 for anything outside it, 409 for an agent that is not
 * ready, 403 for a caller who may not change it.
 */
/** `PATCH /api/agents/{name}/model`: move a deployed agent onto another
 * catalog model. The room writes `AGENT_MODEL` and the model's region into
 * the agent's deploy contract, commits, and the platform regenerates and
 * rolls it. `wiring` says how the change landed. */
export type AgentModelChange = {
  model: string;
  model_label: string;
  previous_model: string;
  wiring: string;
};

export async function patchAgentModel(name: string, model: string): Promise<AgentModelChange> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/model`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
  });
  return parse<AgentModelChange>(res);
}

/** The owner's colleague mode (issue #131). `default` is every colleague
 * tool and the consult-first doctrine; `roster-only` keeps the roster but
 * not the ask tool; `none` drops both. */
export type ColleagueMode = "default" | "roster-only" | "none";

export type ColleagueModeChange = {
  colleague_mode: ColleagueMode;
  previous_colleague_mode: ColleagueMode;
  sha: string;
};

/** `PUT /api/agents/{name}/colleague-mode`: one commit to the agent's
 * bundle (its allow list and colleague document); the CI rebuild rolls it. */
export async function putColleagueMode(
  name: string,
  mode: ColleagueMode,
): Promise<ColleagueModeChange> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/colleague-mode`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
  return parse<ColleagueModeChange>(res);
}

export async function patchAgentRuntime(
  name: string,
  runtimeImage: string,
): Promise<AgentRuntimeChange> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/runtime`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ runtime_image: runtimeImage }),
  });
  return parse<AgentRuntimeChange>(res);
}

/** What a new picture came out as: `version` is the picture's own (for its
 * URL), and `how` says whether it was painted, painted without the agent's
 * name after a refusal, or is the room's placeholder. */
export type PortraitResult = {
  sha: string;
  version?: string;
  how?: "painted" | "painted-without-name" | "placeholder";
};

/**
 * Generates (or regenerates) an agent's picture: the server derives a
 * prompt from the agent's persona, generates a square image, commits it to
 * the agent's repo, and caches it on the agent row. It always answers with a
 * picture (2026-11-20): when the image model refuses or fails, the room's
 * placeholder, which is never committed. The caller shows the picture by the
 * returned `version` (lib/portrait.ts; `GET /api/agents/{name}/avatar` is a
 * plain URL an `<img>` tag fetches directly).
 */
export async function generateAvatar(name: string): Promise<PortraitResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/avatar`, {
    method: "POST",
  });
  return parse<PortraitResult>(res);
}

/**
 * Human-provided counterpart to `generateAvatar` above: PUTs the raw PNG
 * bytes as the entire request body (no JSON envelope, no multipart form) —
 * matching `PUT /api/agents/{name}/avatar`'s own contract. Same return shape
 * (`{sha, version}`) and same use (the caller shows the picture by the
 * returned version, same as after a generate).
 */
export async function uploadAvatar(name: string, png: ArrayBuffer): Promise<PortraitResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/avatar`, {
    method: "PUT",
    headers: { "Content-Type": "image/png" },
    body: png,
  });
  return parse<PortraitResult>(res);
}

// --- Cross-group colleagueship: invites + per-user grants (access-control
// arc, Task C1 API / Task C2 UI) ---------------------------------------------

/** `GET /api/agents/{name}/invites`: every invite naming this agent, split
 * into incoming (this agent is the TO side) and outgoing (this agent is the
 * FROM side). Owner-or-operator only server-side -- a 403/404 here is how
 * the Access tab (AgentDetail.svelte) decides it isn't allowed to show at
 * all for the current caller. */
export async function listInvites(name: string): Promise<InvitesResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/invites`);
  return parse<InvitesResult>(res);
}

/** `GET /api/agents/{name}/pairs`: the agents `name` may share a thread
 * with right now, capped to those the caller can also see. Open to anyone
 * who can see `name`, same as starting a thread from it. */
export async function listPairs(name: string): Promise<PairsResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/pairs`);
  return parse<PairsResult>(res);
}

/** `POST /api/agents/{name}/invites`: requests cross-group colleague access
 * from `name` (the FROM agent, must be owned/operated by the caller) to
 * `toAgent` (the TO agent, may sit outside the caller's own visible set --
 * that's the feature, not a hole in it). */
export async function createInvite(name: string, toAgent: string): Promise<Invite> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/invites`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ to_agent: toAgent }),
  });
  return parse<Invite>(res);
}

/** `POST /api/invites/{id}/accept`: owner-or-operator of the invite's TO
 * agent only. */
export async function acceptInvite(id: number): Promise<Invite> {
  const res = await fetch(`/api/invites/${encodeURIComponent(String(id))}/accept`, {
    method: "POST",
  });
  return parse<Invite>(res);
}

/** `POST /api/invites/{id}/decline`: owner-or-operator of the invite's TO
 * agent only. */
export async function declineInvite(id: number): Promise<Invite> {
  const res = await fetch(`/api/invites/${encodeURIComponent(String(id))}/decline`, {
    method: "POST",
  });
  return parse<Invite>(res);
}

/** `DELETE /api/invites/{id}`: owner-or-operator of EITHER side may walk
 * away from a pending or accepted invite. */
export async function revokeInvite(id: number): Promise<Invite> {
  const res = await fetch(`/api/invites/${encodeURIComponent(String(id))}`, {
    method: "DELETE",
  });
  return parse<Invite>(res);
}

/** `GET /api/agents/{name}/grants`: every per-user visibility grant on this
 * agent, owner-or-operator only. */
export async function listGrants(name: string): Promise<Grant[]> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/grants`);
  const data = await parse<{ grants: Grant[] }>(res);
  return data.grants;
}

/** `POST /api/agents/{name}/grants`: grants `email` access to this agent
 * with `role`. Idempotent server-side -- re-posting an already-granted
 * email returns the one row, its role set to the posted one. */
export async function addGrant(name: string, email: string, role: GrantRole): Promise<Grant> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/grants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, role }),
  });
  return parse<Grant>(res);
}

/** `DELETE /api/agents/{name}/grants/{email}`: removes a per-person grant. */
export async function removeGrant(name: string, email: string): Promise<{ removed: boolean }> {
  const res = await fetch(
    `/api/agents/${encodeURIComponent(name)}/grants/${encodeURIComponent(email)}`,
    { method: "DELETE" },
  );
  return parse<{ removed: boolean }>(res);
}

/** `GET /api/agents/{name}/requestable`: every other READY agent `name`
 * could ask for colleague access, bypassing the caller's own personal
 * visibility on purpose (the a2a directory of bare names is deliberately
 * global) -- owner-or-operator of `name` only, server-side. Backs the
 * Access tab's own browsable picker (AccessPanel.svelte), the primary way
 * to start a cross-group request now; `RequestAccessCard`'s from-agent
 * picker on other agents' detail pages still works for a visible-not-yours
 * agent. */
export async function fetchRequestable(name: string): Promise<RequestableResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/requestable`);
  return parse<RequestableResult>(res);
}

/** `GET /api/people/search`: a signed-in-only proxy of the room's directory
 * search (access-tab refinement wave) -- backs the "Add someone by email"
 * autocomplete in AccessPanel.svelte. Fail-soft server-side: a directory
 * outage or a room with no directory wired both answer `{people: [],
 * unavailable: true}`, never a non-2xx, so this never throws for that
 * reason -- the caller reads `unavailable` to show a quiet note rather than
 * treating it as an error. */
export async function searchPeople(q: string): Promise<PeopleSearchResult> {
  const res = await fetch(`/api/people/search?q=${encodeURIComponent(q)}`);
  return parse<PeopleSearchResult>(res);
}

// --- Threads (threads arc, Tasks 8-10): a shared multi-agent conversation --
// the initiator starts, seats further participants into, and drives one
// turn at a time. A thread carries no persisted message log of its own --
// `GET /api/threads/{id}` (unused here; nothing in this surface ever needs
// to re-fetch a thread's metadata after creating/seating it, since both of
// those routes already hand back the fresh `Thread`) returns only id/
// initiator_email/created_at/participants, never a transcript -- so, same
// as `chatWithAgent`'s own single-agent chat, the turn-by-turn exchange is
// local component state: each `postThreadTurn` call resends the FULL
// transcript so far, and the caller is the one place any of it is ever
// remembered.

/** A thread's own metadata (`kobo_api.main._thread_repr`) -- both
 * `createThread` and `addThreadParticipant` return this shape fresh on
 * success, `participants` already reflecting the just-seated agent. */
export type Thread = {
  id: number;
  initiator_email: string | null;
  created_at: string;
  participants: string[];
};

/** `POST /api/threads`: starts a new thread naming one agent the caller can
 * see -- open to any signed-in caller, never an ownership gate (a thread is
 * the initiator's own space, not a mutation of the named agent itself).
 * 409 when that agent isn't ready yet, the room's own anti-enumeration 404
 * when the caller can't see it at all -- both surfaced as an `ApiError`
 * through `parse`, same as every other mutation in this file. */
export async function createThread(agent: string): Promise<Thread> {
  const res = await fetch("/api/threads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ agent }),
  });
  return parse<Thread>(res);
}

/** `POST /api/threads/{id}/participants`: seats one more agent into an
 * already-created thread -- the thread's own initiator only. A caller who
 * didn't start `threadId` gets the identical not-found body a bogus id
 * gets (never a distinguishable 403); an agent the caller can't see gets
 * the room's own anti-enumeration 404; a cross-group agent with no accepted
 * invite already standing toward every current participant, an already-
 * seated agent, or a not-ready agent all 409/422 with a plain-language
 * reason. Every one of those surfaces as an `ApiError` through `parse` --
 * the caller (`ThreadPanel`) shows that message as a toast rather than an
 * inline error, since adding a participant is a quiet aside to the
 * conversation, not the main flow a form error would block. */
export async function addThreadParticipant(threadId: number, agent: string): Promise<Thread> {
  const res = await fetch(`/api/threads/${encodeURIComponent(String(threadId))}/participants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ agent }),
  });
  return parse<Thread>(res);
}

/** One participant's answer to a thread turn (`kobo_api.main.post_thread_
 * turn`'s own `replies` entries) -- `agent` is the bare name that answered,
 * always one of `Thread.participants`. */
/** One ask/reply line of a colleague conversation the addressee had while
 * answering a thread turn, in the colleague feed's own entry shape. */
export type ThreadConsult = {
  ts: string;
  conversation_id: string;
  from: string;
  to: string;
  role: "ask" | "reply";
  text: string;
};
/** One participant's answer to a turn. `error` set (and `text` null) means
 * that agent did not answer; the turn itself still completed. */
export type ThreadReply = {
  agent: string;
  text: string | null;
  error: string | null;
  consults: ThreadConsult[];
};
export type ThreadTurnOptions = { to?: string | null; broadcast?: boolean };

/**
 * `POST /api/threads/{id}/turns`: delivers one turn to every participant IN
 * SEQUENCE, each seeing every message in `messages` plus every reply
 * already given earlier in this same turn -- `messages` is the FULL
 * transcript so far (this caller's own messages, `role: "user"`, interleaved
 * with every participant's past replies, `role: "agent"`), the exact same
 * "resend everything every time" contract `chatWithAgent` above already
 * documents, since a thread turn is that same mechanic run once per
 * participant instead of once against a single agent. The last entry in
 * `messages` must be `role: "user"` (a fresh ask), or the server 422s.
 * Initiator-only, same not-found-not-403 gate `addThreadParticipant`
 * documents; 409 when the thread has no participants yet; 502 (copy: "The
 * switchboard did not answer. Try again shortly.") on a relay failure to
 * ANY participant, matching how far the sequence actually got being
 * unrecoverable mid-turn.
 */
export async function postThreadTurn(
  threadId: number,
  messages: ChatMessage[],
  options: ThreadTurnOptions = {},
): Promise<{ replies: ThreadReply[]; to: string[] }> {
  const res = await fetch(`/api/threads/${encodeURIComponent(String(threadId))}/turns`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      messages,
      to: options.to ?? null,
      broadcast: options.broadcast ?? false,
    }),
  });
  return parse<{ replies: ThreadReply[]; to: string[] }>(res);
}

/** One workflow run's identity, as the build-log route reports it. */
export interface BuildRun {
  id: number;
  status: string;
  conclusion: string | null;
  head_sha: string;
}

export interface BuildLog {
  run: BuildRun;
  log: string;
}

/** The tail of the agent repo's most recent build log (build-log viewer,
 * 2026-08-27 feedback). Owner-or-operator on the server. */
/** Top skills for a persona (create-flow polish, 2026-08-28): the server
 * keyword-matches the persona's own text against the skills catalog. */
export async function fetchRecommendedSkills(
  who: string,
  what: string,
): Promise<CatalogEntry[]> {
  const params = new URLSearchParams({ who, what });
  const res = await fetch(`/api/skills/recommended?${params}`);
  const data = await parse<{ results: CatalogEntry[] }>(res);
  return data.results;
}

export async function fetchBuildLog(name: string): Promise<BuildLog> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/build-log`);
  return parse<BuildLog>(res);
}

// --- Secrets and environment (design 2026-09-22) -----------------------------
//
// Two lists on one panel. A SECRET's value is write-only: it goes up in a
// `set` map and never comes back, so nothing below has a type that could
// hold one on the way down. An environment variable's value does come
// back, which is the difference between the two lists rather than an
// oversight: a list you cannot read is not one you can edit.

/** How a change reached the agent's repository. `committed` for an agent
 * the room composed, `pull_request` for one whose repository belongs to
 * its team, `unchanged` when the file already said this. */
export type EnvWiring = "committed" | "pull_request" | "unchanged";

/** Whether what a name promises is actually on the agent, read off the
 * platform's own delivery object. `live` is the only one that means the
 * running agent can see it; `unwired` means nothing is delivering it at
 * all, and `syncing` covers both "not settled yet" and "the room could
 * not ask the cluster just now" (the message says which). */
export type SecretSyncState = "live" | "syncing" | "error" | "unwired";

export type SecretSync = {
  state: SecretSyncState;
  /** One plain sentence the ROOM wrote. The platform's own condition
   * message is deliberately not here: it is a sentence about a request
   * the room made, and a provider that echoed what it was asked to store
   * would put a value on somebody's screen. */
  message: string | null;
};

/** One secret the ROOM set on this agent rather than its owner: the
 * colleague pass, the Slack values. Shown as a locked row so a list that
 * refuses these names does not also hide them. */
export type ManagedSecret = {
  name: string;
  purpose: string;
  secret_name: string;
  sync: SecretSync;
};

export type AgentSecrets = {
  /** Key names, sorted. Never a value, masked or otherwise. */
  keys: string[];
  /** When the whole list was last written, not per key: the platform
   * versions a path as a whole. Null for an agent with no secrets yet. */
  updated_at: string | null;
  /** False in a room with no secrets platform configured, where the panel
   * shows one sentence instead of the list. */
  platform: boolean;
  /** The Kubernetes Secret the platform delivers these into, for the line
   * that says where they end up. Null when `platform` is false. */
  secret_name: string | null;
  /** True when there IS a platform and the room could not ask it on
   * anybody's behalf. An empty list would say the same wrong thing for a
   * different reason, so the panel has its own line for this. */
  unreadable: boolean;
  /** Whether the stored list is actually on the agent. One state for the
   * whole list: the platform delivers the whole path as ONE Kubernetes
   * Secret, so there is no per-key answer to give. */
  sync: SecretSync;
  /** Whether the agent's own files name that Secret, on its default
   * branch. Null when the room could not read the repository -- which is
   * not the same as the line being absent, and must not be shown as it. */
  wired: boolean | null;
  /** The secrets the room set itself, if any. */
  managed: ManagedSecret[];
  /** Reserved names this agent's team may save all the same: Slack's, for
   * an agent that runs its team's own code on a Slack app of its own.
   * Older rooms omit it. */
  released?: string[];
};

export type AgentSecretsWrite = {
  keys: string[];
  platform: boolean;
  secret_name: string | null;
  wiring: EnvWiring;
  /** True when that save removed the last secret and the stored Secret is
   * actually gone. */
  emptied: boolean;
  /** True when that save removed the last secret and the stored Secret is
   * NOT gone: the agent's files still name it, and the room cannot merge
   * its own pull request. Saving again after that request merges is what
   * finishes the removal. */
  pending_unwire: boolean;
  pull_request?: string;
};

export type AgentEnv = {
  /** The owner's own variables, editable. */
  env: Record<string, string>;
  /** The variables the room set itself (the model, how Slack wakes the
   * agent), shown as locked rows and never sent back in a save. */
  room?: Record<string, string>;
  /** True when the room would not show this caller the variables at all:
   * a connected agent's live in its team's repository and only a room
   * operator reads them here (issue #200). Set by the query, not the
   * server, which answers that read with a 403. */
  restricted?: boolean;
};

export type AgentEnvWriteResult = {
  env: Record<string, string>;
  wiring: EnvWiring;
  pull_request?: string;
};

export async function listAgentSecrets(name: string): Promise<AgentSecrets> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/secrets`);
  return parse<AgentSecrets>(res);
}

/** Add, change or remove secrets in one call. The values in `set` leave
 * the browser once and are never read back by anything. */
export async function saveAgentSecrets(
  name: string,
  set: Record<string, string>,
  remove: string[],
): Promise<AgentSecretsWrite> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/secrets`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ set, remove }),
  });
  return parse<AgentSecretsWrite>(res);
}

export async function listAgentEnv(name: string): Promise<AgentEnv> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/env`);
  return parse<AgentEnv>(res);
}

export async function saveAgentEnv(
  name: string,
  set: Record<string, string>,
  remove: string[],
): Promise<AgentEnvWriteResult> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/env`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ set, remove }),
  });
  return parse<AgentEnvWriteResult>(res);
}

export type AgentRestart = { restarted: boolean; deployment: string };

/** Roll the agent's pods now. A saved secret reaches a running agent at
 * its next boot and not before, so this is what makes a save take
 * effect. */
export async function restartAgent(name: string): Promise<AgentRestart> {
  const res = await fetch(`/api/agents/${encodeURIComponent(name)}/restart`, {
    method: "POST",
  });
  return parse<AgentRestart>(res);
}
