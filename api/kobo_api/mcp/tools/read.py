"""kobo's read-only MCP tools: the original four from the MCP server arc
(Task 7) -- whoami, list, get, and feed -- plus two marketplace-catalog
listers added by the MCP marketplace wave's Task 2 -- `kobo_list_skills`
and `kobo_list_tools` -- plus the persona wave's Task 4 -- `kobo_list_personas`
-- plus the MCP learnings trio's own read half (Task 8) -- `kobo_list_learnings`,
the decide-gated view over one agent's learnings queue; its write half,
`kobo_decide_learning`/`kobo_decide_learnings_bulk`, lives in
`kobo_api.mcp.tools.write` since they mutate, the same read/write split
this pair of modules already holds for everything else.
Every one of these is a thin shim over the room's own choke points --
the route the page itself reads (who am I, the agents list, an agent's
page, the feed, the persona search route, the learnings list route,
the skills catalogue route (`GET /api/skills/catalog`, the list the Skills tab
searches) for `kobo_list_skills`), `kobo_api.marketplace` for the tooling
catalog -- never a second implementation of logic that already exists and is
already tested there. A tool that answers from one route passes on every
field of that route's body; `ANSWERS` below names the few it leaves out or
calls differently, and the contract test holds a tool to it.

Each function here is an operation (`kobo_api.mcp.offer`): it wears
`@offers.read(...)` on the outside, with its one-line summary, its area and
who may run it, and `@audited("kobo_x")` immediately under it --
`kobo_api.mcp.audit`'s own docstring explains why that order is
load-bearing (the SDK's schema/context introspection must see straight
through the audit wrapper to the real function). A few are tools of their
own (`offer.FIRST_CLASS`); the rest an assistant runs by name with
`kobo_read`. A read that answers the whole body of one route is not written
here at all: it is declared on its route with `@offered` (`kobo_list_models`,
`kobo_get_guardrails`, `kobo_list_agent_skills`, `kobo_get_agent_persona`).
One that answers less than its route does, so the answer stays small, is
written here (`kobo_get_build_log`, `kobo_list_knowledge`,
`kobo_list_vendor_skills`).
Each function's own docstring is what an assistant reads as that
operation's description (`functools.wraps` copies `__doc__` onto the audited
wrapper) -- written as plain, client-facing sentences, not internal
commentary.

`get_user_email` comes from `kobo_api.mcp.server` as a plain module-level
import -- safe here because that module defers ITS OWN import of this one
until `build_mcp_server` actually runs, well after `kobo_api.mcp.server`
has finished loading (see that function's docstring for the full reasoning
on why the deferral has to live on that side of the seam, not this one).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError

from kobo_api.clients import ClientError
from kobo_api.guide import (
    APP_ACCESS_SECTION,
    ASSISTANT_SECTION,
    find_section,
    load_guide,
    with_room_values,
)
from kobo_api.kinds import KIND_CONNECTED
from kobo_api.marketplace import MarketplaceError, list_tools
from kobo_api.mcp import authz, identity
from kobo_api.mcp.audit import audited
from kobo_api.mcp.offer import Gate, Registry
from kobo_api.mcp.server import get_user_email
from kobo_api.timefmt import rfc3339_str

# The one error message both agent-scoped tools raise for "doesn't exist"
# and "exists but you can't see it" alike -- see `kobo_api.mcp.authz.
# NotFound`'s own docstring for why those two cases must always answer
# identically. Named here once so `kobo_get_agent` and `kobo_feed` can
# never drift apart on the wording.
_AGENT_NOT_FOUND = "agent not found"

# `kobo_get_agent_access` answers a repository search with this many names
# at most; an installation can carry thousands.
_REPOSITORY_MATCHES = 50

# `kobo_agent_activity` cuts each of its two lists here whatever is asked.
_ACTIVITY_ROWS_MAX = 200

# `kobo_get_build_log` answers this many of the log's last lines unless asked
# for another number. The route itself keeps the last 400.
_BUILD_LOG_LINES = 100
_EARLIER_LINES = re.compile(r"\.\.\. \((\d+) earlier lines trimmed\)")

# `kobo_list_vendor_skills` answers this many skills unless asked for another
# number, and never more than the second: a room can offer several hundred.
_VENDOR_SKILLS = 50
_VENDOR_SKILLS_MAX = 200
# How much of a skill's description that list carries: its first line or so.
_VENDOR_SKILL_LINE = 160
_IN_THE_PUBLISHER = "said once for the skill's publisher, under `publishers`"
_IN_THE_SKILL = (
    "left out so a long list stays small; `kobo_get_vendor_skill` answers the repository, the commit and the "
    "file names of one skill"
)

_SWITCHBOARD_DID_NOT_ANSWER = "The switchboard did not answer. Try again shortly."

# Review fix round 1: a transport-level failure underneath the tooling
# catalog (a failed `gh repo clone` on an expired token or a renamed repo)
# surfaces from `kobo_api.clients` as a bare `ClientError` carrying internal
# detail -- a call signature, gh's own stderr -- never meant for an MCP
# client's eyes. `kobo_list_tools` below and the marketplace tools in
# `kobo_api.mcp.tools.write` catch it and answer with this one sanitized
# message instead, the same "never leak the module's own error string"
# discipline `_SWITCHBOARD_DID_NOT_ANSWER` above already holds for
# `kobo_feed`.
_MARKETPLACE_DID_NOT_ANSWER = "The marketplace did not answer. Try again shortly."


@dataclass(frozen=True)
class Answer:
    """How a read tool's answer is made from the body of the route it calls.

    Every key of the route's body is passed on, so a field added to the
    route reaches an assistant with no change here. The two exceptions are
    written down by name: `dropped` (the route's key, and why an assistant
    does not get it) and `renamed` (the route's key, and the name the tool
    has always answered with). `rows` names the list in the body whose rows
    the two are about; without it they are about the body itself.
    `api/tests/test_mcp_contract.py` calls the route and the tool and holds
    the difference to exactly what is declared here.
    """

    route: tuple[str, str]
    dropped: dict[str, str] = field(default_factory=dict)
    renamed: dict[str, str] = field(default_factory=dict)
    rows: str | None = None

    def of(self, body: dict) -> dict:
        if self.rows is None:
            return self._passed(body)
        return {**body, self.rows: [self._passed(row) for row in body[self.rows]]}

    def _passed(self, part: dict) -> dict:
        return {self.renamed.get(key, key): value for key, value in part.items() if key not in self.dropped}


# The names these tools answered with before they read the page's routes.
_AGENT_NAMES = {"group_name": "group", "created_by": "owner", "purpose_tags": "purpose"}
_NO_PICTURE = "the picture's version, part of its address on the page; no tool serves the picture"

# Each read written here that answers from one route, with what it leaves
# out and what it calls differently. `kobo_get_agent` is here for its page's
# route; what it adds from two more routes is in the tool. A read declared on
# its route (`@offered`) answers with the route's whole body and has no row.
ANSWERS: dict[str, Answer] = {
    "kobo_whoami": Answer(
        ("GET", "/api/whoami"),
        dropped={"logout_url": "where the browser goes to sign out of the room's pages"},
    ),
    "kobo_list_agents": Answer(
        ("GET", "/api/agents"),
        rows="agents",
        dropped={"avatar_version": _NO_PICTURE},
        renamed=_AGENT_NAMES,
    ),
    "kobo_get_agent": Answer(
        ("GET", "/api/agents/{name}"),
        dropped={"avatar_version": _NO_PICTURE},
        renamed=_AGENT_NAMES,
    ),
    "kobo_feed": Answer(("GET", "/api/colleagues/feed")),
    "kobo_list_skills": Answer(("GET", "/api/skills/catalog"), renamed={"skills": "result"}),
    "kobo_list_personas": Answer(("GET", "/api/personas/search"), renamed={"results": "result"}),
    "kobo_list_learnings": Answer(("GET", "/api/agents/{name}/learnings")),
    "kobo_get_build_log": Answer(("GET", "/api/agents/{name}/build-log")),
    "kobo_list_knowledge": Answer(
        ("GET", "/api/agents/{name}/knowledge"),
        rows="files",
        dropped={"content": "a file's whole text, given for the one file asked for by `filename`"},
    ),
    "kobo_list_vendor_skills": Answer(
        ("GET", "/api/skills/vendor"),
        rows="skills",
        dropped={
            "vendor": _IN_THE_PUBLISHER,
            "verified": _IN_THE_PUBLISHER,
            "repo": _IN_THE_SKILL,
            "commit": _IN_THE_SKILL,
            "files": _IN_THE_SKILL,
            "scripts": _IN_THE_SKILL,
            "license": "left out so a long list stays small; `terms` says whether the skill can be added",
            "page": "the skill's page at its publisher; the refusal for a skill listed with a link only gives it",
            "about": "the vendors a skill is named for, which the page sorts its suggestions by",
        },
    ),
}


def _one_line(text: str, most: int = _VENDOR_SKILL_LINE) -> str:
    """`text` on one line, cut at a word when it is longer than `most`."""
    line = " ".join(str(text).split())
    if len(line) <= most:
        return line
    return line[:most].rsplit(" ", 1)[0].rstrip(" ,;:.") + "..."


def register(offers: Registry, app: Any) -> None:
    """Declares this module's read operations on `offers`. Each closes over
    `app` -- the same FastAPI app `kobo_api.mcp.authz.room_request` builds
    its synthetic `Request` from, and the source of the session factory,
    switchboard client, storage client, and GitHub client every operation
    below reaches through `app.state`.
    """

    @offers.read(
        "Who the room thinks you are, your groups, and what this room has on.",
        area="room",
        gate=Gate.ANYONE,
        guide="from-your-own-assistant",
    )
    @audited("kobo_whoami")
    async def kobo_whoami(ctx: Context) -> dict:
        """Who the room thinks you are: your verified `email`, whether you
        are a room `operator`, and your directory `groups`
        (`groups_unavailable`: they could not be read). Also what this room
        has on: `access_on` (permissions are asked for and reviewed),
        `guardrails`, `admin_panel` and `github_available`. Open to every
        signed-in caller.
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            body = await _off_loop(whoami_endpoint, request=req, session=session)
        finally:
            session.close()
        return ANSWERS["kobo_whoami"].of(body)

    @offers.read(
        "The room's own guide: every section's title, or one section in full.",
        area="room",
        gate=Gate.ANYONE,
    )
    @audited("kobo_guide")
    async def kobo_guide(ctx: Context, section: str | None = None) -> dict:
        """Start here when someone asks what kobo is, what it can do for
        them, or which options it offers: `section="what-kobo-is"` is the
        overview, with where the room fits beside daedalus, cabal, techne,
        liminal, gojira and sero, and every choice a person makes with why
        they would make it. This is the room's own user guide -- the same
        text the Getting started page shows. With no `section`, returns
        every section's id, title and one-line summary in reading order;
        with a `section` id, returns that section's full markdown body. Read the relevant
        section BEFORE creating, wiring or changing an agent on someone's
        behalf: it says what each step does, what the room asks for, and
        which tool here matches which button in the room. Open to every
        signed-in caller.
        """
        if section is None:
            return {
                "sections": [entry.listing() for entry in load_guide()],
                "hint": "call again with section=<id> for the full text; what-kobo-is is the overview",
            }
        found = find_section(section)
        if found is None:
            known = ", ".join(entry.id for entry in load_guide())
            raise ToolError(f"no guide section {section!r}; sections are: {known}")
        if found.id == APP_ACCESS_SECTION:  # the room's own values, as the page shows them
            from kobo_api.admin_integrations import mcp_trust_values

            found = with_room_values(found, mcp_trust_values(app.state.clients))
        elif found.id == ASSISTANT_SECTION:  # the room's own address, as the page shows it
            found = with_room_values(
                found, None, assistant_url=identity.served_url(app, identity.request_of(ctx))
            )
        return found.full()

    @offers.read(
        "Every agent you may see, as the dashboard lists them.",
        area="agents",
        gate=Gate.ANYONE,
        guide="the-agent-page",
    )
    @audited("kobo_list_agents")
    async def kobo_list_agents(ctx: Context) -> dict:
        """List every agent you may see in this room, as the dashboard does:
        under `agents`, each one's name, `group`, skills `team`, `owner`,
        status, `purpose`, `kind`, persona, `capability`, model and `health`.
        A `composed` agent was built by the room and has a persona, skills
        and chat; a `connected` one is a team's own repo the room only
        deploys, and has none of those. `groups_unavailable` true: agents
        you see through a group may be missing.
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            body = await _off_loop(list_agents_endpoint, request=req, session=session)
        finally:
            session.close()
        return ANSWERS["kobo_list_agents"].of(body)

    @offers.read(
        "One agent's page: what it is, its build checklist, whether it is up, its Slack state, its invites.",
        area="agents",
        gate=Gate.SEES_AGENT,
        guide="the-agent-page",
    )
    @audited("kobo_get_agent")
    async def kobo_get_agent(ctx: Context, name: str) -> dict:
        """Get one agent's page: its kind, persona, team, purpose, model,
        status and checklist (`steps`), plus what the page's header and tabs
        show. `health` is the room's last look at the running agent (`null`
        before the first look); `building` true means a change is still
        being built and the agent answers with what it had. `identity` is
        the cloud identity it runs as, the one an access request to another
        project names. `runtime_image` is what it runs on,
        `room_runtime_image` what the room builds on today, `runtime_pinned`
        whether it deliberately holds its own. `memory` is memory in
        conversation: whether it is `on`, whether it can be turned on here
        (`available`), and the runtime it needs; `kobo_set_agent_memory`
        changes it. `tools_on_demand` is whether a service's tools are sent
        only when a task needs them (`on`; `off` says what holds it);
        `kobo_set_tools_on_demand` changes it. `asks_people` is whether the
        agent can stop and ask a person a question (see `kobo_chat`). `slack` carries the listened
        channels, `wake`, `wake_emoji`, `command_public`, `bot_mentions`,
        `reads_channels`, and whether this room makes Slack apps itself
        (`relay`); `kobo_get_slack` has the rest. `invites` is its colleague
        invites, `incoming` and `outgoing`, each with the `id`
        `kobo_accept_invite` takes: null unless the agent is yours to manage.

        A `connected` agent is a team's own repository the room deploys, so
        its persona and skills carry nothing to act on. For one that is
        ready, `checks` is what its page says is missing, in order: whether
        it is `running`, whether it is set up for the tool `gateway`, and
        whether it takes messages from `slack`. Each has a `state` (`ok`,
        `waiting`, `missing`, `idle`), one sentence in `line` to tell the
        person as written, `at` (when that was last seen, or null) and
        `pull_request` (one the room could not merge, when it waits on one).
        Empty for every other agent. A name that does not exist and one you
        may not see both answer "agent not found".
        """
        # The page's own route, passed on whole (`ANSWERS`): a field the
        # page gains reaches an assistant with no change here. The routes
        # are resolved further down `register`; a closure reads them at
        # call time.
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            response = await _off_loop(get_agent_endpoint, name=name, request=req, session=session)
            _refuse_agent_route(response)
            body = _parse(response)
            checks: list = []
            if body["kind"] == KIND_CONNECTED:
                checks = _parse(
                    await _off_loop(checks_endpoint, name=name, request=req, session=session)
                ).get("checks", [])
            # The Agent to agent section's rows. The route answers the
            # agent's owner, a person who manages it and a room operator;
            # anyone else who can see the agent gets null here. Its
            # `team_pairs` (the agents of its own group, paired with no
            # invite) is left out: nothing there is accepted or declined.
            invites = None
            asked = await _off_loop(invites_endpoint, name=name, request=req, session=session)
            if asked.status_code == 200:
                rows = _parse(asked)
                invites = {"incoming": rows["incoming"], "outgoing": rows["outgoing"]}
        finally:
            session.close()
        return {**ANSWERS["kobo_get_agent"].of(body), "checks": checks, "invites": invites}

    @offers.read(
        "An agent's conversations with other agents, oldest first.",
        area="colleagues",
        gate=Gate.SEES_AGENT,
        guide="agents-talking-to-agents",
    )
    @audited("kobo_feed")
    async def kobo_feed(ctx: Context, agent: str, limit: int = 50) -> dict:
        """Read one agent's own colleague feed: every conversation it has
        had with other agents, either direction, flattened into
        chronological lines, oldest first. `entries` is the newest `limit`
        (the room keeps 200); `truncated` true means there were more. An
        agent you cannot see answers "agent not found".
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            response = await _off_loop(feed_endpoint, agent=agent, request=req, session=session)
        finally:
            session.close()
        if response.status_code == 404:
            raise ToolError(_AGENT_NOT_FOUND)
        if response.status_code >= 500:
            raise ToolError(_SWITCHBOARD_DID_NOT_ANSWER)
        if response.status_code != 200:  # the room has no switchboard, in the route's own words
            raise ToolError(str(_parse(response).get("error", _SWITCHBOARD_DID_NOT_ANSWER)))
        body = ANSWERS["kobo_feed"].of(_parse(response))
        # The route answers with the room's whole scrollback, which is too
        # much for most questions: `limit` keeps the newest of it. A limit
        # of zero or less keeps nothing.
        entries = body["entries"]
        keep = max(0, limit)
        cut = len(entries) > keep
        if cut:
            entries = entries[-keep:] if keep else []
        return {**body, "entries": entries, "truncated": bool(body["truncated"]) or cut}

    @offers.read(
        "Every tool file in the shared tooling catalog.",
        area="tooling",
        gate=Gate.ANYONE,
    )
    @audited("kobo_list_tools")
    async def kobo_list_tools(ctx: Context) -> dict:
        """List every tool in the shared tooling catalog: id, name,
        description, owning team, tags. Before creating a new tool,
        ALWAYS list and check fit here first -- prefer an existing tool
        over a near-twin. A new agent should always carry tooling; when
        nothing fits, see kobo_add_agent_tool and kobo_create_tool.
        Any signed-in caller may list.
        """
        clients = app.state.clients
        cfg = app.state.config
        try:
            tools = list_tools(clients.github, cfg)
        except MarketplaceError as exc:
            raise ToolError(str(exc)) from exc
        except ClientError as exc:
            raise ToolError(_MARKETPLACE_DID_NOT_ANSWER) from exc

        return {"result": tools}

    # Deferred import: `_endpoint`/`_off_loop`/`_parse` are `kobo_api.mcp.
    # tools.write`'s own helpers (see that module's docstring for the full
    # mechanism) -- a real read->write->read cycle exists: write.py
    # module-level imports a constant FROM this module
    # (_MARKETPLACE_DID_NOT_ANSWER). A module-level import would fail
    # loudly at import time, so this module IS imported at `kobo_api.mcp.
    # server` load time (from `register`'s own module-level position in
    # that file), well before `kobo_api.mcp.tools.write` is guaranteed to
    # have finished importing everything it does. Deferring the import to
    # inside `register` (which only ever runs once `build_mcp_server` is
    # actually called) sidesteps that ordering entirely.
    from kobo_api.mcp.tools.write import (
        _endpoint,
        _off_loop,
        _parse,
        _room_route_result,
    )

    search_personas_endpoint = _endpoint(app, "GET", "/api/personas/search")
    list_learnings_endpoint = _endpoint(app, "GET", "/api/agents/{name}/learnings")
    list_secrets_endpoint = _endpoint(app, "GET", "/api/agents/{name}/secrets")
    list_env_endpoint = _endpoint(app, "GET", "/api/agents/{name}/env")
    whoami_endpoint = _endpoint(app, "GET", "/api/whoami")
    list_agents_endpoint = _endpoint(app, "GET", "/api/agents")
    get_agent_endpoint = _endpoint(app, "GET", "/api/agents/{name}")
    invites_endpoint = _endpoint(app, "GET", "/api/agents/{name}/invites")
    feed_endpoint = _endpoint(app, "GET", "/api/colleagues/feed")
    checks_endpoint = _endpoint(app, "GET", "/api/agents/{name}/checks")
    access_endpoint = _endpoint(app, "GET", "/api/agents/{name}/access")
    repositories_endpoint = _endpoint(app, "GET", "/api/agents/{name}/github/repositories")
    slack_endpoint = _endpoint(app, "GET", "/api/agents/{name}/slack")
    activity_endpoint = _endpoint(app, "GET", "/api/agents/{name}/activity")
    leases_endpoint = _endpoint(app, "GET", "/api/agents/{name}/leases")
    skills_catalog_endpoint = _endpoint(app, "GET", "/api/skills/catalog")
    build_log_endpoint = _endpoint(app, "GET", "/api/agents/{name}/build-log")
    knowledge_endpoint = _endpoint(app, "GET", "/api/agents/{name}/knowledge")
    vendor_skills_endpoint = _endpoint(app, "GET", "/api/skills/vendor")

    @offers.read(
        "Every skill in the room's skills catalog.",
        area="skills",
        gate=Gate.ANYONE,
        guide="the-harness",
    )
    @audited("kobo_list_skills")
    async def kobo_list_skills(ctx: Context) -> dict:
        """List every skill in the room's skills catalog, the list an
        agent's Skills tab picks from: `id`, `name`, `description`, `tags`,
        `team` and `sha` (its version), with `publisher` on one copied from
        its vendor's own repository and `about` on one named for a vendor.
        `connected` is the vendors this room has a connection to. Before
        creating a new skill, ALWAYS list and check fit here first -- prefer
        an existing skill over a near-twin. Any signed-in caller may list.
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            response = await _off_loop(skills_catalog_endpoint, request=req, session=session)
        finally:
            session.close()
        return ANSWERS["kobo_list_skills"].of(_parse(response))

    @offers.read(
        "The skills of the vendors a room admin offers, by vendor or by words.",
        area="skills",
        gate=Gate.ANYONE,
        guide="the-harness",
    )
    @audited("kobo_list_vendor_skills")
    async def kobo_list_vendor_skills(
        ctx: Context, vendor: str | None = None, query: str | None = None, limit: int = _VENDOR_SKILLS
    ) -> dict:
        """The Vendor skills an agent's Skills section picks from: skills
        from the vendors a room admin offers, each read from its
        publisher's own public repository. `publishers` is every offered
        publisher (`id`, `name`, `vendor`, whether it is `verified`, and
        its `count` of skills). `skills` is each match's `id`, `name`, a
        one-line `description`, its `publisher` (a publisher's `id`), its
        `terms` (`link` cannot be added to an agent), and the `source` and
        `path` that name it. A room can offer several hundred, so narrow
        the list: `vendor` keeps to one publisher, by its `id`, `vendor`
        or `name`, and `query` keeps to skills with every word of it in
        their id, name or description. `limit` is how many to answer, 50
        unless you ask for another number, 200 at most. `matched` is how
        many skills match and `more` how many of those were left out.
        `kobo_get_vendor_skill` reads one skill's instructions, and
        `kobo_set_agent_skills` adds one to an agent with its `source`
        and `path`. Any signed-in caller may list.
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            response = await _off_loop(vendor_skills_endpoint, request=req, session=session)
        finally:
            session.close()
        body = ANSWERS["kobo_list_vendor_skills"].of(_parse(response))
        found = body["skills"]
        note = None
        if not body["publishers"]:
            note = "No vendor's skills are offered in this room yet. A room admin offers them under Admin, Skills."
        if vendor is not None and body["publishers"]:
            wanted = vendor.strip().lower()
            of = {p["id"] for p in body["publishers"] if wanted in (p["id"].lower(), p["vendor"].lower(), p["name"].lower())}
            found = [skill for skill in found if skill["publisher"] in of]
            if not of:
                note = f"No offered publisher is called {vendor!r}. `publishers` lists the ones this room offers."
        words = (query or "").lower().split()
        if words:
            found = [
                skill for skill in found
                if all(word in f"{skill['id']} {skill['name']} {skill['description']}".lower() for word in words)
            ]
        shown = found[: min(max(1, limit), _VENDOR_SKILLS_MAX)]
        more = len(found) - len(shown)
        if more:
            note = f"{more} more match. Narrow the list with `vendor` or `query`, or ask for more with `limit`."
        return {
            **body,
            "skills": [{**skill, "description": _one_line(skill["description"])} for skill in shown],
            "matched": len(found),
            "more": more,
            **({"note": note} if note else {}),
        }

    @offers.read(
        "The personas in the room's catalog: yours, or all of them.",
        area="personas",
        gate=Gate.ANYONE,
        guide="personas",
    )
    @audited("kobo_list_personas")
    async def kobo_list_personas(
        ctx: Context, q: str = "", team: str | None = None, scope: str = "mine"
    ) -> dict:
        """List personas in the room's catalog: id, name, description,
        owning team, tags, and whether it is a room builtin. `scope`
        "mine" (the default) is the shared personas plus those filed
        under your own groups (a room operator sees all); "all" is the
        whole catalog. Optional q matches name/description; optional team
        filters to one team. Before creating a new persona, ALWAYS list
        and check fit here first (try scope="all" too) -- prefer an
        existing persona over a near-twin. Any signed-in caller may list.
        """
        if scope not in ("mine", "all"):
            raise ToolError("scope must be mine or all")
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            body = await _off_loop(
                search_personas_endpoint,
                request=req,
                q=q,
                team=team,
                scope=scope,
                session=session,
            )
        finally:
            session.close()
        return ANSWERS["kobo_list_personas"].of(body)

    @offers.read(
        "The learnings an agent has proposed, and whether you may decide them.",
        area="memory",
        gate=Gate.SEES_AGENT,
        guide="talk-to-it-and-teach-it",
    )
    @audited("kobo_list_learnings")
    async def kobo_list_learnings(ctx: Context, agent: str, status: str = "all") -> dict:
        """List the learnings queued for `agent`: candidate memories the
        nightly summarizer proposed, awaiting a human verdict -- the rows
        the Learnings tab shows. Optional status filters to one of
        pending/approved/denied/expired; the default "all" returns every
        row regardless of status. An agent you cannot see answers "agent
        not found". `system_tasks` is how its nightly tasks last went.
        `can_decide` reports whether YOU may approve or
        deny a learning for this agent right now -- the identical gate
        kobo_decide_learning/kobo_decide_learnings_bulk enforce (owner,
        room operator, or a per-user grant) -- check it before assuming a
        decide call on one of these rows will actually succeed.
        """
        from kobo_api.main import _decider_or_403

        email = get_user_email(ctx)
        req = authz.room_request(app, email)
        session = app.state.session_factory()
        try:
            response = await _off_loop(
                list_learnings_endpoint, name=agent, request=req, status=status, session=session
            )
            if response.status_code == 404:
                raise ToolError(_AGENT_NOT_FOUND)
            if response.status_code != 200:
                body = _parse(response)
                raise ToolError(
                    str(body.get("error", "that request could not be completed"))
                )
            body = _parse(response)

            try:
                agent_row = authz.visible_agent_or_not_found(session, app, email, agent)
            except authz.NotFound as exc:
                raise ToolError(_AGENT_NOT_FOUND) from exc

            return {
                **ANSWERS["kobo_list_learnings"].of(body),
                "can_decide": _decider_or_403(agent_row, req, session) is None,
            }
        finally:
            session.close()

    @offers.read(
        "The names of an agent's secrets, and its plain variables with their values.",
        area="secrets",
        gate=Gate.OWNER,
        guide="secrets-and-variables",
    )
    @audited("kobo_list_agent_secrets")
    async def kobo_list_agent_secrets(ctx: Context, agent: str) -> dict:
        """List what `agent` runs with: the NAMES of its secrets, and its
        plain environment variables with their values.

        A secret's value is never returned here or anywhere else in the
        room, not even masked -- it is written once and read only by the
        running agent. What you get back is `secrets` (a list of key
        names), `secrets_updated_at` (when that list last changed, one
        date for the whole list), `secrets_available` (false in a room
        with no secrets platform configured, where secrets cannot be kept
        at all), and `env` (a name-to-value mapping of the variables that
        are not sensitive).

        `env_readable` is false for an agent that runs from its team's own
        repository unless you are a room operator: its variables live in
        that repository, the room shows them to operators only, and `env`
        comes back empty. Its secrets are still listed.

        You must own `agent` or be a room operator; an agent you cannot
        see answers "agent not found", the same as kobo_get_agent.
        """
        email = get_user_email(ctx)
        req = authz.room_request(app, email)
        session = app.state.session_factory()
        try:
            secrets = await _off_loop(
                list_secrets_endpoint, name=agent, request=req, session=session
            )
            _refuse_agent_route(secrets)
            env = await _off_loop(
                list_env_endpoint, name=agent, request=req, session=session
            )
            # The secrets read above already settled that this caller may
            # see the agent, so a refusal here is not about who they are: it
            # is the operator-only variables of a connected repository, and
            # it must not take the secrets down with it as "agent not found".
            env_readable = env.status_code != 403
            if env_readable:
                _refuse_agent_route(env)
        finally:
            session.close()

        held = _parse(secrets)
        return {
            "secrets": held.get("keys", []),
            "secrets_updated_at": rfc3339_str(held["updated_at"]) if held.get("updated_at") else None,
            "secrets_available": bool(held.get("platform")),
            "delivered_as": held.get("secret_name"),
            "env": _parse(env).get("env", {}) if env_readable else {},
            "env_readable": env_readable,
        }

    @offers.read(
        "What an agent may reach outside the room: what it holds, what is waiting, what it can ask for.",
        area="access",
        gate=Gate.SEES_AGENT,
        guide="access-and-groups",
    )
    @audited("kobo_get_agent_access")
    async def kobo_get_agent_access(
        ctx: Context, agent: str, repository_search: str | None = None
    ) -> dict:
        """What `agent` may reach outside the room: the Access tab, from
        chat. `grants` is what it holds, `pending` what waits for a
        reviewer, and `vendors` what it can ask for, each with its
        `accounts` (a request names one account's `id`) and its tree of
        permissions (a request names permissions by `name`); both are what
        `kobo_request_access` takes. `can_request` says whether you may ask
        on its behalf. For an agent that runs its team's own code, `wiring`
        says whether its repository carries what it needs to use a grant.

        A permission that carries `level` stands for several read
        permissions at once: `all` is every read permission on the
        connection (full read access), `area` is one part of it, and
        `covers` names the read permissions it includes. Ask for a level by
        its `name`, like any other permission. An agent that holds a level
        holds what it covers, so prefer one level to the permissions under
        it, and do not ask for both. No level includes a write permission
        (`tier` `mutate` or `destroy`): each of those is asked for by
        itself. A permission marked `hidden` is no longer offered: do not
        ask for it. It is listed because an agent may still hold it under
        `grants`; the level that covers it is what to ask for in its place.
        A room whose permission service has no levels sends none of these
        three fields, and every permission is then asked for by itself.

        Where there are levels, each of a vendor's `accounts` also carries
        `read` and `write`: that connection as the Access tab shows it,
        worked out by the room, so you do not derive it from the tree.
        `read.state` is where the agent stands: `none`, `areas` (part) or
        `all` (full read access, held or asked for). `read.all` is the full
        read access row, null for a vendor without one. `read.areas` are
        the rows to pick in its place (`areas_kind` says whether they are
        `areas` or single `permissions`), `read.other` are read permissions
        no level includes, and `read.individual` are permissions no longer
        offered that the agent still holds. `write`, on every connected
        account, is one row per write permission still asked for by name,
        and `other` one per read-tier permission full read does not cover
        (using a project's models). The Access tab lists none of `other` to
        tick: `kobo_request_access` with the row's `name` is how one is
        asked for. Each row has the `name` to ask for, a `label`, a
        `description` and a `status`: `granted` (with `expires_at`),
        `pending` (waiting for a reviewer), `included` (reached through the
        held level named in `included_in`), `not_permitted` (the connection
        does not allow it), `no_tool` (no tool uses it yet),
        `repositories_required` (GitHub: needs picked repositories) or
        `available`. Ask only for rows that are `available` or `included`.

        Each connected account carries `read_access`, the Access tab's
        choice of Off or Full read: `state` (`on`, `off`, `part`: read held for one part,
        `waiting`: a request waits, listed under `requests`), `asks` (what
        turning it on would request) and `covers`.
        `kobo_turn_on_read_access` asks for all of it in one request;
        `kobo_turn_off_read_access` takes it all back.

        `write_by` on an account is how write is asked for there.
        `choice`: request a row of `write` with `kobo_request_access`, or
        a narrower change with `kobo_list_write_options`. `assistant`:
        `write` is empty, only a change. `read_write`, where present, is
        the account as one choice: `held` (`none`, `read`, `read_write`)
        and `waiting`.

        Each connected account also carries `approved_changes`, the write
        access it holds for exactly what it is for (`said`, `approved_by`,
        `approved_at`, `term`, `flags`, and the `grant_id` that
        `kobo_remove_access` takes), and `pending_changes`, the ones that
        wait for a reviewer. `custom` marks a change no described option
        covers. `can_take_back` on a waiting change, or on a `read_access`
        that waits, says you may take the request back
        (`kobo_withdraw_write_request`). A permission marked `shape` is such a change
        and is never asked for by name: start with
        `kobo_list_write_options`. Where an account carries `change_reach`,
        `ask_on` is the `connection` to ask on (null: `notes` say what to
        do first), `held` false means a change opens no tool in this room
        yet, and `closed` lists tools the room keeps closed, with `why`.
        Say so before filing. Each change carries the same as `reach`.

        `github` is its repository set, when you may read it: `selected` is
        the set in force, `waiting` a pick held for review, `total` how many
        repositories the room's GitHub connection can see. Pass
        `repository_search` (part of a name) to get up to 50 `matches` to
        choose from with `kobo_set_agent_repositories`; the whole list is
        never returned.
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            access = await _off_loop(access_endpoint, name=agent, request=req, session=session)
            body = _room_route_result(access, agent)
            repos = await _off_loop(repositories_endpoint, name=agent, request=req, session=session)
        finally:
            session.close()
        github = None
        if repos.status_code == 200:
            held = _parse(repos)
            github = {
                "available": held.get("available"),
                "selected": held.get("selected", []),
                # Every repository the room's GitHub app can see, for Read alone: `selected` is then empty.
                "every_repository": bool(held.get("all")),
                "waiting": held.get("waiting"),
                "total": held.get("total", 0),
                "note": held.get("note"),
            }
            if repository_search:
                needle = repository_search.strip().lower()
                github["matches"] = [
                    r["full_name"]
                    for r in held.get("repositories", [])
                    if needle in r["full_name"].lower()
                ][:_REPOSITORY_MATCHES]
        return {
            "agent": body.get("agent", agent),
            "grants": body.get("grants", []),
            "pending": body.get("pending", []),
            "vendors": body.get("vendors", []),
            "wiring": body.get("wiring"),
            "can_request": body.get("can_request", False),
            # Null when the set is not this caller's to read (the owner's,
            # a manager's or an operator's), or the read failed.
            "github": github,
        }

    @offers.read(
        "Where an agent stands with Slack, and whether its app needs an update.",
        area="slack",
        gate=Gate.SEES_AGENT,
        guide="slack",
    )
    @audited("kobo_get_slack")
    async def kobo_get_slack(ctx: Context, agent: str) -> dict:
        """Where `agent` stands with Slack. `room_makes_apps` says whether
        this room makes Slack apps itself. When it does, `state` is `none`
        (no app; `kobo_create_slack_app` makes one), `created` (made, and
        waiting for a person to open `install_url` and allow it in Slack) or
        `installed`, with the `workspace` it is in, the `channels` it
        listens to, its `wake`, the `wake_emoji` whose reaction also
        wakes it, `command_public` (whether its slash command is answered
        in public channels it is not in), `bot_mentions` (what another Slack
        app's mention of it may do: `knowledge`, `full` or `off`) and
        `reads_channels` (whether it may read the channels its app is in).
        `update_due` true means the room asks
        Slack for more today than this app was allowed when it was
        installed; `kobo_update_slack_app` starts that. `legacy` marks an
        older app a person made by hand, and `own_app` an agent that runs
        its team's own code on its team's own Slack app.

        When `room_makes_apps` is false, Slack is the older paste flow: a
        person makes the app from the agent's manifest and
        `kobo_wire_slack` saves its tokens.
        """
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            response = await _off_loop(slack_endpoint, name=agent, request=req, session=session)
            if response.status_code == 404 and _parse(response).get("error") != f"no such agent: {agent!r}":
                # The room does not make Slack apps. That is an answer, not
                # an error; say what the agent's page says instead.
                detail = await _off_loop(get_agent_endpoint, name=agent, request=req, session=session)
                _refuse_agent_route(detail)
                return {"agent": agent, "room_makes_apps": False, **_parse(detail)["slack"]}
        finally:
            session.close()
        view = _room_route_result(response, agent)
        view.pop("enabled", None)
        return {"agent": agent, "room_makes_apps": True, **view}

    @offers.read(
        "What an agent did outside the room: its tool calls and the credentials it borrowed.",
        area="access",
        gate=Gate.SEES_AGENT,
        guide="the-harness",
    )
    @audited("kobo_agent_activity")
    async def kobo_agent_activity(ctx: Context, agent: str, days: int = 7, limit: int = 50) -> dict:
        """What `agent` did outside the room over the last `days` (1 to
        90): the Activity tab, from chat. `calls` is every tool call the
        gateway let through or refused, newest first, with the tool, the
        `connection` it ran on where known, the `outcome` (`ok`, `error`,
        or `denied` for a refusal) and in `detail` why it ended that way.
        `args_kept` false marks a call whose arguments were not recorded:
        `args` is then the operation at most. `leases` is every credential
        it borrowed and the task it named. Each list is cut to `limit` (at
        most 200) and `*_total` says how many there were. A list the room
        cannot read comes back empty with `*_available` false and a note
        saying why, never as if nothing happened.
        """
        limit = max(1, min(limit, _ACTIVITY_ROWS_MAX))
        req = authz.room_request(app, get_user_email(ctx))
        session = app.state.session_factory()
        try:
            activity = await _off_loop(
                activity_endpoint, name=agent, request=req, days=days, session=session
            )
            _refuse_agent_route(activity)
            leases = await _off_loop(
                leases_endpoint, name=agent, request=req, days=days, session=session
            )
            _refuse_agent_route(leases)
        finally:
            session.close()
        calls, borrowed = _parse(activity), _parse(leases)
        return {
            "agent": agent,
            "days": days,
            "calls_available": calls.get("available", False),
            "calls_note": calls.get("note"),
            "calls_total": len(calls.get("rows", [])),
            "calls": calls.get("rows", [])[:limit],
            "leases_available": borrowed.get("available", False),
            "leases_note": borrowed.get("note"),
            "leases_total": len(borrowed.get("leases", [])),
            "leases": borrowed.get("leases", [])[:limit],
        }

    @offers.read(
        "An agent's latest build log.",
        area="agents",
        gate=Gate.MANAGER,
        guide="the-agent-page",
    )
    @audited("kobo_get_build_log")
    async def kobo_get_build_log(ctx: Context, agent: str, lines: int = _BUILD_LOG_LINES) -> dict:
        """Why `agent`'s build failed, or how its latest one went: the
        Build log button on its page. `run` is the latest build (`status`,
        `conclusion`, `head_sha`) and `log` is the end of its log, only the
        steps that failed when the build failed, so the reason is at the
        bottom. `lines` is how many of the last lines to answer, 100 unless
        you ask for more, 400 at most; a first line that starts with `...`
        says how many earlier lines were left out. Keys and tokens a step
        printed are cut out. You must own or manage `agent`, or be a room
        operator; the log of an agent that runs its team's own code is a
        room operator's to read. `kobo_retry_agent` runs a failed step
        again.
        """
        email = get_user_email(ctx)
        req = authz.room_request(app, email)
        session = app.state.session_factory()
        try:
            response = await _off_loop(build_log_endpoint, name=agent, request=req, session=session)
        finally:
            session.close()
        body = ANSWERS["kobo_get_build_log"].of(_room_route_result(response, agent))
        kept = body["log"].splitlines()
        # The route keeps the log's last 400 lines and says so on a first
        # line of its own. This keeps fewer, and counts both cuts as one.
        earlier = 0
        if kept and (cut := _EARLIER_LINES.fullmatch(kept[0])):
            earlier, kept = int(cut.group(1)), kept[1:]
        wanted = max(1, lines)
        if len(kept) > wanted:
            earlier, kept = earlier + len(kept) - wanted, kept[-wanted:]
        if earlier:
            kept = [f"... ({earlier} earlier lines trimmed)", *kept]
        return {"agent": agent, **body, "log": "\n".join(kept)}

    @offers.read(
        "An agent's knowledge files, or one in full.",
        area="memory",
        gate=Gate.SEES_AGENT,
        guide="the-harness",
    )
    @audited("kobo_list_knowledge")
    async def kobo_list_knowledge(ctx: Context, agent: str, filename: str | None = None) -> dict:
        """What `agent` knows from the start: its knowledge files, under
        Memory on its Harness tab. With no `filename` it answers each
        file's `name` and size (`content_bytes`). With a `filename` it
        answers that one file with its whole text as `content`, at most
        65,536 bytes: read a file this way before `kobo_save_knowledge`
        replaces it. `agent` must be READY.
        """
        email = get_user_email(ctx)
        req = authz.room_request(app, email)
        session = app.state.session_factory()
        try:
            response = await _off_loop(knowledge_endpoint, name=agent, request=req, session=session)
        finally:
            session.close()
        body = _room_route_result(response, agent)
        sizes = {file["name"]: len(file["content"].encode()) for file in body["files"]}
        if filename is None:
            body = ANSWERS["kobo_list_knowledge"].of(body)
        else:
            body = {**body, "files": [file for file in body["files"] if file["name"] == filename]}
            if not body["files"]:
                raise ToolError(f"no such knowledge file: {filename!r}")
        files = [{**file, "content_bytes": sizes[file["name"]]} for file in body["files"]]
        return {"agent": agent, **body, "files": files}

    def _refuse_agent_route(response) -> None:
        """Turn one agent-scoped route's non-2xx into the ToolError this
        module's own table calls for.

        403 and 404 collapse to one sentence on purpose (the
        anti-enumeration rule `kobo_api.mcp.authz.NotFound` documents): an
        agent somebody else owns must not be tellable from one that does
        not exist. Everything else says what the route said, because it is
        about the caller's own request, and a 5xx says nothing about the
        cause at all.
        """
        if response.status_code // 100 == 2:
            return
        if response.status_code in (403, 404):
            raise ToolError(_AGENT_NOT_FOUND)
        if response.status_code >= 500:
            raise ToolError("the room did not answer. Try again.")
        raise ToolError(
            str(_parse(response).get("error", "that request could not be completed"))
        )
