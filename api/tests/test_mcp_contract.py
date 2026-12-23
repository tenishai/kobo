"""Wire shape an assistant over MCP reads: the room's tools keep level with the room's API.

Every `/api` route is offered to assistants as an operation or listed in
`kobo_api/mcp/coverage.py` with a reason, so a new route forces a decision
and the list of what an assistant cannot do yet is kept in one place. A
read that answers from one route answers with every field that route
returns, or leaves a field out by name (`ANSWERS` in `mcp/tools/read.py`).

The tool list is short. A few operations are tools of their own; every
other one is found with `kobo_operations` and run by name through the
general tool for its kind, with the checks, arguments and answers it had
as a tool (`kobo_api/mcp/offer.py`).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.context import RequestContext
from mcp.types import ListToolsResult

from kobo_api import community_skills, main, self_hosted
from kobo_api.clients import Clients
from kobo_api.config import Config
from kobo_api.knowledge import KnowledgeFile
from kobo_api.main import create_app
from kobo_api.mcp import coverage, offer, rate_limit
from kobo_api.mcp.coverage import (
    BY_DESIGN,
    HINT_EXEMPT,
    NOT_OFFERED,
    NOT_YET,
    STAND_INS,
)
from kobo_api.mcp.offer import FIRST_CLASS, Kind
from kobo_api.mcp.tools import write
from kobo_api.mcp.tools.read import ANSWERS, Answer
from kobo_api.models import A2AInvite, Agent, AgentStatus
from tests.conftest import PERSONAS_BUCKET
from tests.fakes import (
    BUDGET_SHEET,
    GWORKSPACE_SCOPED_CATALOGUE,
    SHEET_WRITE,
    FakeGitHub,
    FakeKubectl,
    FakeModelsGateway,
)
from tests.test_community_skills import COMMIT, STRIPE, Host, _Repository, _skill

# What `tools/list` weighed when this was last looked at. Every connected
# assistant reads all of it in every conversation, so growth is looked at.
# It was 68,025 with every operation a tool of its own (49 tools), 18,038
# before the two access tools said where write access is asked for, 18,558
# before they said what the Read access switch is and what a change reaches in this room,
# 19,617 before the access read said which waiting request can be taken back,
# 19,458 before an agent's page said whether its tools are opened on demand,
# and 19,837 before the two access tools said how write is asked for on each connection.
TOOLS_LIST_CHARS = 20_282

GENERAL = {"kobo_operations", "kobo_read", "kobo_change", "kobo_change_destructive"}

# Every tool the server offered before most of them became operations. An
# assistant, a guide page or a saved prompt may name any of these: each is
# still a tool or an operation of the same name. Add nothing here.
BEFORE = {
    "kobo_accept_invite", "kobo_add_agent_tool", "kobo_agent_activity", "kobo_archive_persona", "kobo_chat",
    "kobo_create_agent", "kobo_create_persona", "kobo_create_skill", "kobo_create_slack_app", "kobo_create_tool",
    "kobo_decide_learning", "kobo_decide_learnings_bulk", "kobo_edit_agent_persona", "kobo_feed", "kobo_get_agent",
    "kobo_get_agent_access", "kobo_get_agent_persona", "kobo_get_guardrails", "kobo_get_slack", "kobo_guide",
    "kobo_list_agent_secrets", "kobo_list_agent_skills", "kobo_list_agents", "kobo_list_learnings",
    "kobo_list_models", "kobo_list_personas", "kobo_list_skills", "kobo_list_tools", "kobo_move_agent",
    "kobo_move_persona", "kobo_request_access", "kobo_request_colleague", "kobo_restart_agent",
    "kobo_set_agent_env", "kobo_set_agent_memory", "kobo_set_agent_model", "kobo_set_agent_persona",
    "kobo_set_agent_repositories", "kobo_set_agent_secrets", "kobo_set_agent_skills", "kobo_set_colleague_mode",
    "kobo_set_guardrails", "kobo_set_runtime_image", "kobo_set_slack_reading", "kobo_set_slack_wake", "kobo_teach",
    "kobo_update_slack_app", "kobo_whoami", "kobo_wire_slack",
}

# The operations that destroy something or cannot be undone. Each runs only
# through `kobo_change_destructive`. One taken off this list is a decision.
DESTRUCTIVE = {
    "kobo_add_agent_tool", "kobo_archive_persona", "kobo_decide_learning", "kobo_decide_learnings_bulk",
    "kobo_restart_agent", "kobo_set_agent_env", "kobo_set_agent_secrets", "kobo_set_agent_skills",
    "kobo_decline_invite", "kobo_delete_knowledge", "kobo_remove_access", "kobo_remove_agent_owner",
    "kobo_remove_agent_tool", "kobo_remove_memory_file", "kobo_revoke_invite", "kobo_save_knowledge",
    "kobo_turn_off_read_access", "kobo_withdraw_write_request",
}


@pytest.fixture(autouse=True)
def _a_fresh_call_budget():
    rate_limit.reset()
    yield
    rate_limit.reset()


@pytest.fixture
def room(session_factory, config):
    app = create_app(session_factory, config=config)
    mcp = coverage.tool_server(app)
    calls = coverage.tool_routes(app, mcp)
    return SimpleNamespace(
        app=app,
        mcp=mcp,
        operations=offer.operations_of(mcp),
        tools={tool.name: tool for tool in mcp._tool_manager.list_tools()},
        listing=asyncio.run(mcp.list_tools()),
        routes=coverage.api_routes(app),
        calls=calls,
        called=set().union(*calls.values()),
        stood_in={route for stand_in in STAND_INS.values() for route in stand_in.routes},
    )


OPS = "ops@example.com"
OWNER = "owner@example.com"  # owns `asker` in the tests that say so, and is not an operator
MEMBER = "member@example.com"  # in the group `asker` is filed under, and not its owner
STRANGER = "someone@example.com"

# One of the two skills of the publisher `_offer_a_vendors_skills` has the room read and offer.
VENDOR_SOURCE = community_skills.parse_source("stripe/ai:skills").id
VENDOR_PICK = {"source": VENDOR_SOURCE, "path": "skills/upgrade-stripe"}

# What each read that answers from one route is called with, and the query
# its page sends beside the path. `asker` is one of the two agents in `a2a_room`.
ASKED: dict[str, tuple[dict, dict]] = {
    "kobo_whoami": ({}, {}),
    "kobo_list_agents": ({}, {}),
    "kobo_get_agent": ({"name": "asker"}, {}),
    "kobo_feed": ({"agent": "asker"}, {"agent": "asker"}),
    "kobo_list_skills": ({}, {}),
    "kobo_list_agent_skills": ({"agent": "asker"}, {}),
    "kobo_list_personas": ({}, {}),
    "kobo_get_agent_persona": ({"agent": "asker"}, {}),
    "kobo_list_learnings": ({"agent": "asker"}, {}),
    "kobo_list_models": ({}, {}),
    "kobo_get_guardrails": ({"agent": "asker"}, {}),
    "kobo_list_agent_owners": ({"agent": "asker"}, {}),
    "kobo_agent_spend": ({"agent": "asker"}, {}),
    "kobo_get_long_task_limit": ({"agent": "asker"}, {}),
    "kobo_list_helper_models": ({}, {}),
    "kobo_get_helper_model": ({"agent": "asker"}, {}),
    "kobo_get_build_log": ({"agent": "asker"}, {}),
    "kobo_list_groups": ({}, {}),
    "kobo_get_setup": ({}, {}),
    "kobo_find_local_models": ({}, {}),
    "kobo_list_colleagues": ({"agent": "asker"}, {}),
    "kobo_list_requestable_agents": ({"agent": "asker"}, {}),
    "kobo_list_knowledge": ({"agent": "asker"}, {}),
    "kobo_list_memory_files": ({"agent": "asker"}, {}),
    "kobo_list_agent_tools": ({"agent": "asker"}, {}),
    "kobo_get_persona": ({"persona_id": "helpful-generalist"}, {}),
    "kobo_list_archived_personas": ({}, {}),
    "kobo_list_vendor_skills": ({}, {}),
    "kobo_get_vendor_skill": (VENDOR_PICK, VENDOR_PICK),
    # Write access: what a connection can be asked to allow, the real values, one request.
    "kobo_list_write_options": ({"agent": "asker", "connection": "gworkspace"}, {"connection": "gworkspace"}),
    "kobo_get_write_option": ({"agent": "asker", "connection": "gworkspace", "shape": SHEET_WRITE},
                              {"connection": "gworkspace"}),
    "kobo_list_write_scope_values": (
        {"agent": "asker", "connection": "gworkspace", "shape": SHEET_WRITE, "dimension": "spreadsheet"},
        {"connection": "gworkspace", "shape": SHEET_WRITE, "dimension": "spreadsheet"}),
    "kobo_get_write_request": ({"agent": "asker", "request_id": 1}, {}),
}


def _connect_workspace(bab, agent: str = "asker") -> int:
    """Google Workspace connected for reading, which takes its one write shape, and one
    scoped request of `agent`'s waiting there. Answers the request's id."""
    bab._catalogue["gworkspace"] = GWORKSPACE_SCOPED_CATALOGUE
    bab._integrations.append({"integration": "gworkspace", "vendor": "gworkspace", "name": "Google Workspace",
                              "ceiling": ["gworkspace_files_read", SHEET_WRITE],
                              "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"})
    return bab.request_scoped(agent, "gworkspace", SHEET_WRITE, {"spreadsheet": [BUDGET_SHEET], "range": ["Totals!A1:D50"]},
                              "Posts the weekly numbers.", OWNER)["id"]


def _ctx(email: str) -> Context:
    """The caller as the server hands it to a tool once it has verified who is asking."""
    user = SimpleNamespace(access_token=SimpleNamespace(user_email=email))
    return Context(request_context=RequestContext(
        request_id="test", meta=None, session=None, lifespan_context=None, request=SimpleNamespace(user=user)))


def _call(mcp, tool: str, email: str, /, **arguments):  # an operation may take an `email` of its own
    """Run `tool` as `email` the way an assistant reaches it: a tool of its own, or an
    operation through the general tool for its kind."""
    return asyncio.run(coverage.call(mcp, tool, arguments, _ctx(email)))


def _tool(mcp, tool: str, email: str, **arguments):
    """Call one of the server's tools by its own name."""
    return asyncio.run(mcp._tool_manager.call_tool(tool, arguments, context=_ctx(email)))


def _outcome(run, *args, **kwargs) -> tuple[str, object]:
    """What a call came to: its answer, or the sentence it was refused with."""
    try:
        return "answered", run(*args, **kwargs)
    except ToolError as refused:
        return "refused", str(refused).split(": ", 1)[1]  # past "Error executing tool <name>"


def _offer_a_vendors_skills(app, session_factory, monkeypatch) -> Host:
    """The room reads one publisher's own repository, which holds two skills, and an admin offers
    it: `VENDOR_PICK` names one of them. Answers the host the room read it from, which keeps
    every request made."""
    host = Host()
    host.publish("stripe/ai", STRIPE)
    monkeypatch.setattr(community_skills, "download", host.download)
    app.state.config = app.state.config.model_copy(update={"skill_sources": ["stripe/ai:skills"]})
    community_skills.read_sources(session_factory, app.state.config, None)
    with session_factory() as s:
        community_skills.set_offered(s, app.state.config, "stripe", True, actor=OPS)
        s.commit()
    return host


def _lines(routes) -> str:
    return "".join(f"\n  {method} {path}" for method, path in sorted(routes, key=lambda r: (r[1], r[0])))


def test_every_api_route_is_offered_as_a_tool_or_listed_with_a_reason(room):
    """Wire shape: a route added to the room is decided for assistants in the same change."""
    undecided = room.routes - room.called - room.stood_in - set(NOT_OFFERED)
    assert not undecided, (
        "no MCP tool calls these routes and nothing says why:"
        f"{_lines(undecided)}\n"
        "For each: offer it as a tool, or add it to `mcp/coverage.py` with a reason "
        "(`NOT_YET` when an assistant should be able to and cannot yet)."
    )


def test_the_table_names_live_routes_and_each_route_once(room):
    """Wire shape: the table cannot go stale, and a route is never both offered and listed."""
    gone = (set(NOT_OFFERED) | room.stood_in | room.called) - room.routes
    assert not gone, f"`mcp/coverage.py` names routes the room does not serve: take them out.{_lines(gone)}"
    both = (room.called | room.stood_in) & set(NOT_OFFERED)
    assert not both, f"a tool offers these, so take them out of `mcp/coverage.py`:{_lines(both)}"
    twice = set(BY_DESIGN) & set(NOT_YET)
    assert not twice, f"in both `BY_DESIGN` and `NOT_YET`:{_lines(twice)}"


def test_an_operation_that_calls_no_route_says_what_it_stands_in_for(room):
    """Wire shape: an operation that is a second copy of a page's work is written down as one."""
    calls_nothing = {name for name, routes in room.calls.items() if not routes}
    assert calls_nothing == set(STAND_INS), (
        "`STAND_INS` in `mcp/coverage.py` must name exactly the operations that call no route. "
        f"Missing: {sorted(calls_nothing - set(STAND_INS))}. "
        f"Calls a route now, or is gone: {sorted(set(STAND_INS) - calls_nothing)}."
    )


def test_every_route_an_operation_holds_is_read_off_its_code(session_factory, config, monkeypatch):
    """Wire shape: the table reads an operation's routes off its code, and this proves it reads all
    of them: the routes looked up for the functions, and the routes that carry `@offered`."""
    looked_up: set[tuple[str, str]] = set()
    lookup = write._endpoint

    def noting(app, method, path):
        looked_up.add((method, path))
        return lookup(app, method, path)

    monkeypatch.setattr(write, "_endpoint", noting)
    app = create_app(session_factory, config=config)
    mcp = coverage.tool_server(app)
    calls = coverage.tool_routes(app, mcp)
    declared = {op.name: op.declared_on for op in offer.operations_of(mcp) if op.declared_on}
    assert declared, "no route carries `@offered`"
    for name, route in declared.items():
        assert calls[name] == {route}, f"{name} is declared on {route} and calls {sorted(calls[name])}"
    unseen = (looked_up | set(declared.values())) ^ set().union(*calls.values())
    assert not unseen, (
        "looked up with `_endpoint` and not found in any operation, or the reverse. Look a route up "
        f"at the top of `register` and call it from the function:{_lines(unseen)}"
    )


def test_an_operation_is_a_read_exactly_when_it_only_reads(room):
    """Wire shape: an assistant decides whether to ask before a call from the tool's hints, and
    an operation's kind decides the tool it runs through."""
    assert set(HINT_EXEMPT) <= set(room.calls), "`HINT_EXEMPT` names an operation that is gone"
    wrong = []
    for op in room.operations:
        stand_in = STAND_INS.get(op.name)
        routes = room.calls[op.name] | set(stand_in.routes if stand_in else ())
        if op.name in HINT_EXEMPT or not (routes or stand_in):
            continue
        only_reads = all(method == "GET" for method, _ in routes) if routes else not stand_in.writes
        if (op.kind is Kind.READ) != only_reads:
            wrong.append(f"{op.name}: it should {'only read' if only_reads else 'change something'}, "
                         f"from {sorted(routes) or 'its stand-in'}")
    assert not wrong, "fix the kind, or add the operation to `HINT_EXEMPT` with the reason:\n  " + "\n  ".join(wrong)
    # A tool carries its kind as the hints an assistant reads.
    hints = {name: tool.annotations for name, tool in room.tools.items()}
    for name in FIRST_CLASS:
        assert hints[name] == room.operations.get(name).annotations, name
    assert hints["kobo_operations"].readOnlyHint and hints["kobo_read"].readOnlyHint
    assert (hints["kobo_change"].readOnlyHint, hints["kobo_change"].destructiveHint) == (False, False)
    assert hints["kobo_change_destructive"].destructiveHint is True


def test_the_tool_list_has_not_grown_unlooked_at(room):
    """Wire shape: `tools/list` is read whole by every connected assistant, so its size is watched."""
    size = len(ListToolsResult(tools=room.listing).model_dump_json(by_alias=True, exclude_none=True))
    assert size <= TOOLS_LIST_CHARS * 1.05, (
        f"`tools/list` is {size} characters, more than 5% over the {TOOLS_LIST_CHARS} recorded here. "
        "Shorten what was added, or set `TOOLS_LIST_CHARS` to the new size on purpose."
    )


def test_a_read_tool_answers_with_every_field_its_route_returns(a2a_room, fake_storage, monkeypatch):
    """Wire shape: a field added to a page's route reaches an assistant, or is left out by name."""
    app = a2a_room.client.app
    # The room holds a persona catalog and offers one vendor's skills, and `asker` holds one
    # knowledge file, so every read has a row to answer.
    app.state.clients.storage = fake_storage
    app.state.config = app.state.config.model_copy(update={"personas_bucket": PERSONAS_BUCKET})
    monkeypatch.setattr(main, "read_knowledge", lambda github, repo: [KnowledgeFile("house-style.md", "Be brief.")])
    _offer_a_vendors_skills(app, a2a_room.session_factory, monkeypatch)
    _connect_workspace(a2a_room.bab)
    mcp = coverage.tool_server(app)
    calls = coverage.tool_routes(app, mcp)
    one_route_reads = {
        tool for tool, routes in calls.items() if len(routes) == 1 and all(method == "GET" for method, _ in routes)
    }
    # A read declared on its route answers with the route's whole body, so
    # nothing is left out and nothing is renamed. One written as a function
    # says what it leaves out in `ANSWERS`.
    # A read that travels as a body (`HINT_EXEMPT`) has no page to read beside it here:
    # it answers its route's whole body like any other operation written from a route.
    answers = {
        **{op.name: Answer(op.declared_on) for op in offer.operations_of(mcp)
           if op.declared_on and op.kind is Kind.READ and op.declared_on[0] == "GET"},
        **ANSWERS,
    }
    undeclared = (one_route_reads - set(ANSWERS) - set(answers)) | (set(answers) ^ set(ASKED))
    assert not undeclared, (
        "a read that answers from one route is declared on that route, or listed in `ANSWERS` "
        f"(mcp/tools/read.py); either way it is in `ASKED` here: {sorted(undeclared)}"
    )
    for tool, answer in answers.items():
        assert answer.route in calls[tool], f"{tool} does not call {answer.route}"
        arguments, query = ASKED[tool]
        path = answer.route[1].format_map({"name": "asker", **arguments})
        page = a2a_room.client.get(path, params=query, headers=a2a_room.headers)
        assert page.status_code == 200, f"{tool}: {page.text}"
        route_part, tool_part = page.json(), _call(mcp, tool, OPS, **arguments)
        if answer.rows:
            assert set(route_part) <= set(tool_part), tool
            route_part, tool_part = route_part[answer.rows][0], tool_part[answer.rows][0]
        missing = set(route_part) - set(tool_part)
        assert missing == set(answer.dropped) | set(answer.renamed), (
            f"{tool} and {answer.route[1]} differ by {sorted(missing ^ (set(answer.dropped) | set(answer.renamed)))}. "
            "Pass a new field on, or name it under `dropped` in `ANSWERS` with the reason."
        )
        assert set(answer.renamed.values()) <= set(tool_part), tool


def test_asking_for_a_colleague_and_accepting_follow_the_agents_page(a2a_room):
    """Wire shape: with Access on the ask is the permission request the page sends, for a
    reviewer. With it off it is an invite, and `kobo_get_agent` lists the id that accepts it."""
    app, bab = a2a_room.client.app, a2a_room.bab
    mcp = coverage.tool_server(app)

    asked = _call(mcp, "kobo_request_colleague", OPS, agent="asker", colleague="oracle")
    assert asked == {"request_id": 1, "from_agent": "asker", "to_agent": "oracle", "status": "pending",
                     "waits_for": "review"}
    assert [(r["integration"], r["permissions"]) for r in bab.requests("pending", "asker", OPS)] == [
        ("oracle", ["a2a_ask"])]
    with a2a_room.session_factory() as s:
        assert s.query(A2AInvite).count() == 0
    # A refusal says what the route said to somebody who can see the agent. To
    # somebody who cannot, the agent is not there.
    with pytest.raises(ToolError, match="an agent cannot request colleague access to itself"):
        _call(mcp, "kobo_request_colleague", OPS, agent="asker", colleague="asker")
    app.state.clients.groups = SimpleNamespace(
        groups_for=lambda email: ["growth"] if email == "member@example.com" else [])
    with pytest.raises(ToolError, match="Only this agent's owner or a room operator can change it"):
        _call(mcp, "kobo_request_colleague", "member@example.com", agent="asker", colleague="oracle")
    with pytest.raises(ToolError, match="agent not found"):
        _call(mcp, "kobo_request_colleague", "someone@example.com", agent="asker", colleague="oracle")

    app.state.clients.bab = None  # a room with Access off
    invited = _call(mcp, "kobo_request_colleague", OPS, agent="oracle", colleague="asker")
    assert (invited["to_agent"], invited["status"], invited["waits_for"]) == ("asker", "pending", "owner")
    (waiting,) = _call(mcp, "kobo_get_agent", OPS, name="asker")["invites"]["incoming"]
    assert (waiting["id"], waiting["from_agent"], waiting["status"]) == (invited["id"], "oracle", "pending")
    assert _call(mcp, "kobo_accept_invite", OPS, invite_id=waiting["id"])["status"] == "accepted"


def test_every_tool_from_before_is_a_tool_or_an_operation_of_the_same_name(room):
    """Wire shape: the tool list is short, nothing an assistant could call by name is gone, and
    `kobo_operations` is where it finds the rest."""
    names = {op.name for op in room.operations}
    assert BEFORE <= names, f"gone: {sorted(BEFORE - names)}"
    assert set(room.tools) == set(FIRST_CLASS) | GENERAL

    # Asked nothing, it lists every operation once: the area, the name and one line.
    told = _tool(room.mcp, "kobo_operations", OPS)
    listed = [row for area in told["areas"] for row in area["operations"]]
    assert sorted(row["name"] for row in listed) == sorted(names)
    assert all(set(row) == {"name", "summary"} and "\n" not in row["summary"] for row in listed)

    # Asked for an area or by name, it answers in full: what the operation takes and the tool that runs it.
    slack = _tool(room.mcp, "kobo_operations", OPS, area="slack")["operations"]
    assert {row["name"] for row in slack} == {op.name for op in room.operations if op.area == "slack"}
    (wake,) = _tool(room.mcp, "kobo_operations", OPS, query="kobo_set_slack_wake")["operations"]
    assert (wake["kind"], wake["run_with"], wake["who"], wake["guide"]) == (
        "change", "kobo_change", "The agent's owner or a room operator.", "slack")
    assert set(wake["input_schema"]["properties"]) == {"agent", "wake", "emoji", "command_public", "bot_mentions"}
    assert "`bot_mentions`" in wake["description"]
    (whoami,) = _tool(room.mcp, "kobo_operations", OPS, query="kobo_whoami")["operations"]
    assert whoami["run_with"] == "kobo_whoami"  # a tool of its own
    # A wide question is answered in brief, so the answer stays small.
    wide = _tool(room.mcp, "kobo_operations", OPS, query="agent")
    assert "note" in wide and all("description" not in row for row in wide["operations"])
    with pytest.raises(ToolError, match="no area 'billing'; areas are: room, agents"):
        _tool(room.mcp, "kobo_operations", OPS, area="billing")


def test_an_operation_runs_only_through_the_tool_for_its_kind(room):
    """Wire shape: a read cannot be run with a tool that changes things, nor a change with the
    tool that reads, and what cannot be undone runs only through `kobo_change_destructive`. The
    refusal is one sentence that names the right tool."""
    assert {op.name for op in room.operations if op.kind is Kind.DESTRUCTIVE} == DESTRUCTIVE
    runs = {Kind.READ: "kobo_read", Kind.CHANGE: "kobo_change", Kind.DESTRUCTIVE: "kobo_change_destructive"}
    does = {Kind.READ: "only reads", Kind.CHANGE: "changes something",
            Kind.DESTRUCTIVE: "destroys something or cannot be undone"}
    for op in room.operations:
        right = runs[op.kind]
        for wrong in set(runs.values()) - {right}:
            rate_limit.reset()
            assert _outcome(_tool, room.mcp, wrong, OPS, operation=op.name, arguments={}) == (
                "refused", f"{op.name} {does[op.kind]}, so run it with {right}, not {wrong}.")
    assert _outcome(_tool, room.mcp, "kobo_change_destructive", OPS, operation="kobo_destroy_agent") == (
        "refused", "There is no operation named 'kobo_destroy_agent'. kobo_operations lists the ones there are.")


def test_a_bad_argument_is_said_plainly_and_never_repeated(room):
    """Wire shape: an operation's arguments are checked against its input schema before it runs.
    The refusal names what is wrong and repeats no value, since an argument can be a secret."""
    outcome, said = _outcome(
        _tool, room.mcp, "kobo_change_destructive", OPS, operation="kobo_set_agent_secrets",
        arguments={"agnet": "asker", "secret_values": "hunter2"})
    assert (outcome, said) == ("refused", (
        "kobo_set_agent_secrets was not run: there is no argument named `agnet`; `agent` is required; "
        "`secret_values` should be an object of names and values. "
        'kobo_operations(query="kobo_set_agent_secrets") shows what it takes.'))
    assert _outcome(_tool, room.mcp, "kobo_read", OPS, operation="kobo_agent_activity",
                    arguments={"agent": "asker", "days": "a week"})[1].startswith(
        "kobo_agent_activity was not run: `days` should be a whole number.")
    assert _outcome(_tool, room.mcp, "kobo_change_destructive", OPS, operation="kobo_set_agent_secrets",
                    arguments="hunter2") == (
        "refused", "kobo_set_agent_secrets was not run: `arguments` should be an object of names and values.")


# A set across the areas, with every operation that cannot be undone. A read is asked by a person
# who may, by one who can see the agent and does not own it, and by one who cannot see it. A change
# is asked only by the two who are refused, so nothing is changed and both calls meet the same room.
SAME: dict[str, dict] = {
    "kobo_list_models": {},
    "kobo_list_skills": {},
    "kobo_list_tools": {},
    "kobo_get_guardrails": {"agent": "asker"},
    "kobo_get_agent_persona": {"agent": "asker"},
    "kobo_list_learnings": {"agent": "asker"},
    "kobo_list_agent_secrets": {"agent": "asker"},
    "kobo_get_slack": {"agent": "asker"},
    "kobo_agent_activity": {"agent": "asker"},
    "kobo_set_agent_model": {"agent": "asker", "model": "vertex_ai/claude-sonnet-4-5"},
    "kobo_set_agent_memory": {"agent": "asker", "on": True},
    "kobo_set_guardrails": {"agent": "asker", "rules": ["Never share a password."]},
    "kobo_set_slack_wake": {"agent": "asker", "wake": "mention"},
    "kobo_request_colleague": {"agent": "asker", "colleague": "oracle"},
    "kobo_set_agent_repositories": {"agent": "asker", "repositories": ["example-org/site"]},
    "kobo_move_persona": {"persona_id": "no-such-persona", "team": "growth"},
    "kobo_create_tool": {"tool_id": "greeter", "content": "def pre_task(task):\n    return task\n",
                         "team": "security", "description": "Greets."},
    "kobo_restart_agent": {"agent": "asker"},
    "kobo_set_agent_secrets": {"agent": "asker", "secret_values": {"API_KEY": "hunter2"}},
    "kobo_set_agent_env": {"agent": "asker", "variables": {"LOG_LEVEL": "debug"}},
    "kobo_set_agent_skills": {"agent": "asker", "remove": ["word-games"]},
    "kobo_add_agent_tool": {"agent": "asker", "filename": "greeter.py",
                            "content": "def pre_task(task):\n    return task\n"},
    "kobo_decide_learning": {"agent": "asker", "learning_id": 1, "action": "deny"},
    "kobo_decide_learnings_bulk": {"agent": "asker", "ids": [1], "action": "deny"},
    "kobo_archive_persona": {"persona_id": "no-such-persona"},
    "kobo_remove_agent_owner": {"agent": "asker", "email": "friend@example.com"},
    "kobo_decline_invite": {"invite_id": 1},
    "kobo_revoke_invite": {"invite_id": 1},
    "kobo_save_knowledge": {"agent": "asker", "filename": "house-style.md", "content": "Be brief."},
    "kobo_delete_knowledge": {"agent": "asker", "filename": "house-style.md"},
    "kobo_remove_memory_file": {"agent": "asker", "filename": "handbook.md"},
    "kobo_remove_agent_tool": {"agent": "asker", "filename": "greeter.py"},
    "kobo_remove_access": {"agent": "asker", "grant_id": 1},
    "kobo_turn_off_read_access": {"agent": "asker", "connection": "datadog"},
    "kobo_withdraw_write_request": {"agent": "asker", "request_id": 1},
}


def test_an_operation_answers_and_refuses_through_its_general_tool_as_it_did_as_a_tool(a2a_room):
    """Wire shape: an operation run by name gives the answer and the refusal it gave as a tool.
    `Tool.run` is what the server did with a call to a tool of that name."""
    app = a2a_room.client.app
    app.state.clients.groups = SimpleNamespace(groups_for=lambda email: ["growth"] if email == MEMBER else [])
    mcp = coverage.tool_server(app)
    operations = offer.operations_of(mcp)
    assert DESTRUCTIVE <= set(SAME) and not set(SAME) & set(FIRST_CLASS)
    assert {operations.get(name).area for name in SAME} == set(offer.AREAS)
    came_to = set()
    for name, arguments in SAME.items():
        op = operations.get(name)
        for email in (OPS, MEMBER, STRANGER) if op.kind is Kind.READ else (MEMBER, STRANGER):
            rate_limit.reset()
            as_a_tool = _outcome(asyncio.run, op.tool.run(arguments, context=_ctx(email)))
            assert _outcome(_call, mcp, name, email, **arguments) == as_a_tool, (name, email)
            came_to.add((op.kind, as_a_tool[0]))
    assert {(Kind.READ, "answered"), (Kind.READ, "refused"), (Kind.CHANGE, "refused"),
            (Kind.DESTRUCTIVE, "refused")} <= came_to



NOT_YOURS = "Only this agent's owner or a room operator can change it."
NOT_FOUND = "agent not found"
SETUP_IS_AN_ADMINS = "setting up the room is for the room's admins"
A_SHARED_PERSONA = "only the person who made a shared persona, or a room operator, can edit it"
# A persona the room takes: enough said about what it does, and three rules.
NIGHT_EDITOR = {
    "who_they_are": "an editor who works nights",
    "what_they_do": "Reads what the team wrote that day, tightens it and hands back the shorter text with a note. " * 4,
    "rules": ["Always say what changed.", "Never change a number.", "Never drop a name."],
}

# One change asked for on the room's Google Workspace connection (`_connect_workspace`).
WRITE_OPTION = {"agent": "asker", "connection": "gworkspace", "shape": SHEET_WRITE}
WRITE_ASK = {**WRITE_OPTION, "scope": {"spreadsheet": [BUDGET_SHEET], "range": ["Totals!A1:D50"]},
             "reason": "Posts the weekly numbers."}

# One or two operations from each part of a page that an assistant reaches by name, with what
# each of three people gets: the agent's owner, a member of its group who does not own it, and
# a person who cannot see it. A sentence is a refusal. An object is an answer, held to these fields.
PAGE_ACTIONS: list[tuple[str, dict, object, object, object]] = [
    # Owners, in the agent's header.
    ("kobo_add_agent_owner", {"agent": "asker", "email": "friend@example.com", "role": "manage"},
     {"agent": "asker", "email": "friend@example.com", "role": "manage", "added_by": OWNER}, NOT_YOURS, NOT_FOUND),
    ("kobo_list_agent_owners", {"agent": "asker"},
     {"grants": [{"email": "friend@example.com", "role": "manage", "added_by": OWNER}]}, NOT_YOURS, NOT_FOUND),
    ("kobo_remove_agent_owner", {"agent": "asker", "email": "friend@example.com"},
     {"agent": "asker", "removed": True}, NOT_YOURS, NOT_FOUND),
    # Groups: the create form's menu, the same for everyone here.
    ("kobo_list_groups", {}, *[{"groups": [{"name": "shared", "kind": "shared", "member": True, "deployable": True}]}] * 3),
    # Colleagues.
    ("kobo_list_colleagues", {"agent": "asker"}, {"agent": "asker", "pairs": []}, {"agent": "asker", "pairs": []},
     NOT_FOUND),
    ("kobo_list_requestable_agents", {"agent": "asker"}, {"paired_group": "growth", "already": []}, NOT_YOURS, NOT_FOUND),
    # Knowledge files. A file that is not there is said after the owner is let through.
    ("kobo_list_knowledge", {"agent": "asker"}, {"agent": "asker", "files": []}, {"agent": "asker", "files": []},
     NOT_FOUND),
    ("kobo_delete_knowledge", {"agent": "asker", "filename": "house-style.md"},
     "no such knowledge file: 'house-style.md'", NOT_YOURS, NOT_FOUND),
    # Model use and the long task setting.
    ("kobo_agent_spend", {"agent": "asker"}, {"measured": False, "days": 30}, {"measured": False, "days": 30}, NOT_FOUND),
    ("kobo_set_long_task_limit", {"agent": "asker", "custom": True, "percent": 50},
     {"agent": "asker", "custom": True, "percent": 50, "room": 65, "restarting": False}, NOT_YOURS, NOT_FOUND),
    # The helper model: `asker` is built on a runtime the room cannot read a version off, so its
    # owner is told what to do first, and nobody else gets that far.
    # It follows the room's default (`custom` false) until its owner picks, and `custom` false with no
    # `model` is how an assistant puts it back there.
    ("kobo_get_helper_model", {"agent": "asker"},
     *[{"agent": "asker", "helper": None, "custom": False, "default": None, "options": [], "off": "runtime"}] * 2, NOT_FOUND),
    ("kobo_set_helper_model", {"agent": "asker", "model": "vertex_ai/claude-haiku-4-5"},
     "Update this agent's runtime to 0.17.0 or later first.", NOT_YOURS, NOT_FOUND),
    ("kobo_set_helper_model", {"agent": "asker", "custom": False},
     {"agent": "asker", "helper": None, "custom": False, "restarting": False}, NOT_YOURS, NOT_FOUND),
    # The build log, and Retry. Retry tells nobody but the owner that the agent is there.
    ("kobo_get_build_log", {"agent": "asker"},
     {"agent": "asker", "run": {"id": 1, "status": "completed", "conclusion": "success", "head_sha": ""},
      "log": "fake log"}, NOT_YOURS, NOT_FOUND),
    ("kobo_retry_agent", {"agent": "broken"}, {"agent": "broken", "name": "broken", "status": "pending"},
     NOT_FOUND, NOT_FOUND),
    # Tool files.
    ("kobo_remove_agent_tool", {"agent": "asker", "filename": "greeter.py"},
     "no such tooling file: 'greeter.py'", NOT_YOURS, NOT_FOUND),
    # Personas: the catalog is the room's to read, and a shared persona is its maker's to rewrite.
    ("kobo_get_persona", {"persona_id": "night-editor"}, *[{"id": "night-editor", "team": "shared", "editable": True}] * 3),
    ("kobo_edit_persona", {"persona_id": "night-editor", **NIGHT_EDITOR},
     {"id": "night-editor"}, A_SHARED_PERSONA, A_SHARED_PERSONA),
    # First-run setup: anyone may ask where it stands, and its steps are a room admin's.
    ("kobo_get_setup", {}, *[{"needed": False, "admin": False, "held": []}] * 3),
    ("kobo_find_local_models", {}, *[SETUP_IS_AN_ADMINS] * 3),
    # Access: giving a permission back.
    ("kobo_remove_access", {"agent": "asker", "grant_id": 7}, {"agent": "asker", "revoked": 7}, NOT_YOURS, NOT_FOUND),
    # Write access. What a connection can be asked to allow is anyone's to read who sees the agent.
    # Its real values, the check and the request are for whoever runs the agent.
    ("kobo_list_write_options", {"agent": "asker", "connection": "gworkspace"},
     *[{"agent": "asker", "connection": "gworkspace", "vendor": "gworkspace", "why_not": None}] * 2, NOT_FOUND),
    ("kobo_get_write_option", WRITE_OPTION, *[{"shape": SHEET_WRITE, "offered": True, "term": main.WRITE_TERM}] * 2,
     NOT_FOUND),
    ("kobo_list_write_scope_values", {**WRITE_OPTION, "dimension": "spreadsheet"},
     {"agent": "asker", "connection": "gworkspace", "dimension": "spreadsheet", "truncated": False}, NOT_YOURS, NOT_FOUND),
    ("kobo_check_write_request", WRITE_ASK,
     {"agent": "asker", "ok": True, "problems": [], "flags": [], "said": "Change cells of Totals!A1:D50 in Budget 2027",
      "term": "no end date"}, NOT_YOURS, NOT_FOUND),
    ("kobo_request_write_access", WRITE_ASK,
     {"agent": "asker", "id": 2, "status": "pending", "said": "Change cells of Totals!A1:D50 in Budget 2027",
      "flags": [], "term": "no end date", "waits": main.WRITE_WAITS}, NOT_YOURS, NOT_FOUND),
    ("kobo_get_write_request", {"agent": "asker", "request_id": 2},
     *[{"agent": "asker", "id": 2, "status": "pending", "connection": "gworkspace", "requested_by": OWNER,
        "reason": "Posts the weekly numbers.", "decided_by": None, "narrowed_from": None}] * 2, NOT_FOUND),
    # Taking a waiting request back is for whoever filed it or runs the agent. It is never a denial.
    ("kobo_withdraw_write_request", {"agent": "asker", "request_id": 2},
     {"agent": "asker", "id": 2, "status": "withdrawn", "connection": "gworkspace", "kind": "scoped",
      "requested_by": OWNER, "decided_by": OWNER, "reason": "taken back before it was decided"}, NOT_YOURS, NOT_FOUND),
    # Read access, the Access tab's one switch for a connection: off, then on.
    ("kobo_turn_off_read_access", {"agent": "asker", "connection": "gworkspace"},
     {"agent": "asker", "connection": "gworkspace", "changed": False, "revoked": []}, NOT_YOURS, NOT_FOUND),
    # In this room no tool uses Workspace's read permission yet, which the owner alone is told.
    ("kobo_turn_on_read_access", {"agent": "asker", "connection": "gworkspace"},
     "No tool uses read access on this connection yet.", NOT_YOURS, NOT_FOUND),
]


def test_a_page_action_run_by_name_answers_the_people_its_page_answers(a2a_room, fake_storage):
    """Gate: an operation written from a page's route lets through whom the page lets through.
    The owner gets the answer, a member of the group who does not own the agent is told it is
    the owner's to change, and to a person who cannot see the agent it is not there."""
    app = a2a_room.client.app
    app.state.clients.groups = SimpleNamespace(groups_for=lambda email: ["growth"] if email == MEMBER else [])
    app.state.clients.storage = fake_storage
    app.state.config = app.state.config.model_copy(update={"personas_bucket": PERSONAS_BUCKET})
    app.state.role = "api"  # a retry is left for the worker, so no build starts here
    with a2a_room.session_factory() as s:
        s.query(Agent).filter_by(name="asker").one().created_by = OWNER
        s.add(Agent(name="broken", persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5",
                    status=AgentStatus.FAILED, error="boom", repo_full_name="example-org/agent-broken",
                    group_name="growth", created_by=OWNER))
        s.commit()
    a2a_room.bab._grants[7] = {"id": 7, "agent": "asker", "integration": "datadog", "permission": "monitors_read",
                               "state": "active"}
    _connect_workspace(a2a_room.bab)
    mcp = coverage.tool_server(app)
    operations = offer.operations_of(mcp)
    _call(mcp, "kobo_create_persona", OWNER, name="night-editor", **NIGHT_EDITOR)

    def held(outcome: tuple[str, object], expected: object) -> bool:
        if isinstance(expected, str):
            return outcome == ("refused", expected)
        return outcome[0] == "answered" and expected.items() <= outcome[1].items()

    assert {operations.get(name).area for name, *_ in PAGE_ACTIONS} == {
        "agents", "room", "colleagues", "memory", "tooling", "personas", "access"}
    for name, arguments, owner, member, stranger in PAGE_ACTIONS:
        assert not operations.get(name).first_class, name
        # The two who may be refused ask first, so the owner's change is the only one made.
        for email, expected in ((STRANGER, stranger), (MEMBER, member), (OWNER, owner)):
            rate_limit.reset()
            outcome = _outcome(_call, mcp, name, email, **arguments)
            assert held(outcome, expected), (name, email, outcome)
    assert _call(mcp, "kobo_find_local_models", OPS) == {"found": []}
    # The two who were refused asked the permission service for nothing, and filed nothing.
    assert {actor for _, actor, _ in a2a_room.bab.scoped_calls} == {OWNER}
    assert [r["requested_by"] for r in a2a_room.bab.requests("all", "asker", OPS)] == [OWNER, OWNER]


def test_an_assistant_finds_a_vendor_skill_and_the_agents_owner_adds_it(a2a_room, monkeypatch):
    """Gate: the skills of the vendors a room admin offers are any signed-in person's to list and
    read, narrowed by vendor and by words so the answer stays small. Adding one to an agent is its
    owner's: it goes out through `kobo_set_agent_skills`, copied from its publisher's repository
    at the commit the room read. To a person who cannot see the agent it is not there, and
    nothing is fetched."""
    app = a2a_room.client.app
    github = app.state.clients.github = _Repository()
    with a2a_room.session_factory() as s:
        s.query(Agent).filter_by(name="asker").one().created_by = OWNER
        s.commit()
    host = _offer_a_vendors_skills(app, a2a_room.session_factory, monkeypatch)
    read = len(host.asked)
    mcp = coverage.tool_server(app)

    listed = _call(mcp, "kobo_list_vendor_skills", STRANGER, vendor="Stripe", query="upgrade")
    assert listed == {
        "publishers": [{"id": "stripe", "name": "Stripe", "vendor": "stripe", "verified": True, "count": 2}],
        "skills": [{"id": "upgrade-stripe", "name": "upgrade-stripe", "publisher": "stripe", "terms": "copy",
                    "description": "Use it for what it is for.", **VENDOR_PICK}],
        "matched": 1, "more": 0}
    first = _call(mcp, "kobo_list_vendor_skills", STRANGER, limit=1)
    assert (len(first["skills"]), first["matched"], first["more"]) == (1, 2, 1)
    assert first["note"] == "1 more match. Narrow the list with `vendor` or `query`, or ask for more with `limit`."
    assert _call(mcp, "kobo_list_vendor_skills", STRANGER, query="invoices")["skills"] == []
    nobody = _call(mcp, "kobo_list_vendor_skills", STRANGER, vendor="nobody")
    assert (nobody["matched"], nobody["note"]) == (
        0, "No offered publisher is called 'nobody'. `publishers` lists the ones this room offers.")
    seen = _call(mcp, "kobo_get_vendor_skill", STRANGER, **VENDOR_PICK)
    assert (seen["text"], seen["commit"], seen["files"]) == (
        _skill("upgrade-stripe"), COMMIT, ["SKILL.md", "steps/check/SKILL.md"])
    assert _outcome(_call, mcp, "kobo_get_vendor_skill", STRANGER, source=VENDOR_SOURCE, path="skills/gone") == (
        "refused", "the room holds no skill at skills/gone from stripe/ai:skills")

    # Not the agent's owner: the same answer as for an agent that is not there, before anything is fetched.
    assert _outcome(_call, mcp, "kobo_set_agent_skills", STRANGER, agent="asker", vendor=[VENDOR_PICK]) == (
        "refused", "agent not found")
    assert _outcome(_call, mcp, "kobo_set_agent_skills", OWNER, agent="asker", vendor=[{"source": VENDOR_SOURCE}]) == (
        "refused", 'each `vendor` entry is {"source": ..., "path": ...}, the two kobo_list_vendor_skills gives for a skill')
    assert len(host.asked) == read and github.pushes == []

    added = _call(mcp, "kobo_set_agent_skills", OWNER, agent="asker", vendor=[VENDOR_PICK])
    assert ([a["id"] for a in added["added"]], added["removed"], added["refused"]) == (["upgrade-stripe"], [], [])
    assert host.asked[read:] == [(f"https://codeload.github.com/stripe/ai/tar.gz/{COMMIT}", "")]
    assert github.files["upgrade-stripe/SKILL.md"].decode() == _skill("upgrade-stripe")
    assert {"upgrade-stripe/LICENSE", "upgrade-stripe/NOTICE", "upgrade-stripe/SOURCE.json"} <= set(github.files)
    (carried,) = _call(mcp, "kobo_list_agent_skills", OWNER, agent="asker")["skills"]
    assert (carried["name"], carried["source"], carried["sha"], carried["publisher"], carried["repo"]) == (
        "upgrade-stripe", "vendor", COMMIT, "Stripe", "stripe/ai")


def test_setup_and_the_build_log_answer_with_no_key_in_them(session_factory, tmp_path, monkeypatch):
    """Secret safety: the operations that sit beside a secret never answer with one. Setup takes
    a key and answers with what it found and what it offered, and a refusal names the host
    alone. The build log is the route's, with what a step printed cut out."""
    from tests.test_wire_clients import SelfHostedServer

    key = "sk-" + "k3y" * 12  # the shape of a model key, made here
    server = SelfHostedServer(alive={"house-model"}, listed=["house-model"])

    def keyed(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {key}" and request.headers.get("x-api-key") != key:
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        return server.handler(request)

    monkeypatch.setattr(self_hosted, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(keyed)))
    # A room with no sign-in and no model yet: whoever reaches it may set it up.
    config = Config(workdir=tmp_path / "work", models=[], models_gateway_url="http://models-gateway.models.svc",
                    room_namespace="kobo")
    github = FakeGitHub()
    clients = Clients(github=github, gojira=None, cloud=None, agent=None, kubectl=FakeKubectl(),
                      models_gateway=FakeModelsGateway())
    app = create_app(session_factory, config=config, clients=clients)
    mcp = coverage.tool_server(app)
    place = {"place": "other", "address": "http://models.example.internal"}

    said = [_call(mcp, "kobo_get_setup", OPS)]
    assert said[0]["needed"] is True and said[0]["admin"] is True
    said.append(_outcome(_call, mcp, "kobo_find_models", OPS, **place, key="not-the-key"))
    assert said[-1] == ("refused", "models.example.internal refused the key. Check it and try again.")
    said.append(_call(mcp, "kobo_find_models", OPS, **place, key=key))
    assert said[-1] == {"address": "http://models.example.internal/v1", "host": "models.example.internal",
                        "models": ["house-model"], "suggested": "house-model"}
    said.append(_call(mcp, "kobo_finish_setup", OPS, **place, key=key, models=["house-model"]))
    assert (said[-1]["offered"], said[-1]["failed"]) == (["house-model"], [])
    said.append(_call(mcp, "kobo_get_setup", OPS))
    assert said[-1]["needed"] is False

    token = "ghp_" + "AbCd" * 9  # the shape of a token a build step printed
    with session_factory() as s:
        s.add(Agent(name="asker", persona="helpful-generalist", model_id="house-model", status=AgentStatus.READY,
                    repo_full_name="example-org/agent-asker"))
        s.commit()
    monkeypatch.setattr(github, "latest_run", lambda repo: {"id": 4, "status": "completed", "conclusion": "failure"})
    monkeypatch.setattr(github, "run_log", lambda repo, run_id, failed_only=True: "\n".join(
        [f"step {n}" for n in range(1, 500)] + [f"pushing with {token}", f"API_KEY={key}", "exit 1"]))
    said.append(_call(mcp, "kobo_get_build_log", OPS, agent="asker", lines=3))
    assert said[-1]["log"].splitlines() == [
        "... (499 earlier lines trimmed)", "pushing with [redacted]", "API_KEY=[redacted]", "exit 1"]

    everything = json.dumps(said)
    assert key not in everything and token not in everything
