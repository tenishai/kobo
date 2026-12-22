"""Wire shape an assistant over MCP reads: the room's tools keep level with the room's API.

Every `/api` route is offered to assistants as a tool or listed in
`kobo_api/mcp/coverage.py` with a reason, so a new route forces a decision
and the list of what an assistant cannot do yet is kept in one place. A
read tool that answers from one route answers with every field that route
returns, or leaves a field out by name (`ANSWERS` in `mcp/tools/read.py`).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.context import RequestContext
from mcp.types import ListToolsResult

from kobo_api.main import create_app
from kobo_api.mcp import coverage
from kobo_api.mcp.coverage import (
    BY_DESIGN,
    HINT_EXEMPT,
    NOT_OFFERED,
    NOT_YET,
    STAND_INS,
)
from kobo_api.mcp.tools import write
from kobo_api.mcp.tools.read import ANSWERS
from kobo_api.models import A2AInvite

# What `tools/list` weighed when this was last looked at. Every connected
# assistant reads all of it in every conversation, so growth is looked at.
TOOLS_LIST_CHARS = 67_395


@pytest.fixture
def room(session_factory, config):
    app = create_app(session_factory, config=config)
    mcp = coverage.tool_server(app)
    calls = coverage.tool_routes(app, mcp)
    return SimpleNamespace(
        app=app,
        tools={tool.name: tool for tool in mcp._tool_manager.list_tools()},
        listing=asyncio.run(mcp.list_tools()),
        routes=coverage.api_routes(app),
        calls=calls,
        called=set().union(*calls.values()),
        stood_in={route for stand_in in STAND_INS.values() for route in stand_in.routes},
    )


OPS = "ops@example.com"

# What each tool in `ANSWERS` is called with, and the query its page sends
# beside the path. `asker` is one of the two agents in `a2a_room`.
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
}


def _call(mcp, tool: str, email: str, **arguments):
    """Call a tool as `email`, the way the server does once it has verified who is asking."""
    user = SimpleNamespace(access_token=SimpleNamespace(user_email=email))
    ctx = Context(request_context=RequestContext(
        request_id="test", meta=None, session=None, lifespan_context=None, request=SimpleNamespace(user=user)))
    return asyncio.run(mcp._tool_manager.call_tool(tool, arguments, context=ctx))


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


def test_a_tool_that_calls_no_route_says_what_it_stands_in_for(room):
    """Wire shape: a tool that is a second copy of a page's work is written down as one."""
    calls_nothing = {name for name, routes in room.calls.items() if not routes}
    assert calls_nothing == set(STAND_INS), (
        "`STAND_INS` in `mcp/coverage.py` must name exactly the tools that call no route. "
        f"Missing: {sorted(calls_nothing - set(STAND_INS))}. "
        f"Calls a route now, or is gone: {sorted(set(STAND_INS) - calls_nothing)}."
    )


def test_every_route_a_tool_module_looks_up_is_called_by_a_tool(session_factory, config, monkeypatch):
    """Wire shape: the table reads a tool's routes off its code, and this proves it reads all of them."""
    looked_up: set[tuple[str, str]] = set()
    lookup = write._endpoint

    def noting(app, method, path):
        looked_up.add((method, path))
        return lookup(app, method, path)

    monkeypatch.setattr(write, "_endpoint", noting)
    calls = coverage.tool_routes(create_app(session_factory, config=config))
    unseen = looked_up ^ set().union(*calls.values())
    assert not unseen, (
        "looked up with `_endpoint` and not found in any tool, or the reverse. Look a route up "
        f"at the top of `register` and call it from the tool:{_lines(unseen)}"
    )


def test_a_tool_is_marked_read_only_exactly_when_it_only_reads(room):
    """Wire shape: an assistant decides whether to ask before a call from `readOnlyHint`."""
    assert set(HINT_EXEMPT) <= set(room.tools), "`HINT_EXEMPT` names a tool that is gone"
    wrong = []
    for name, tool in room.tools.items():
        stand_in = STAND_INS.get(name)
        routes = room.calls[name] | set(stand_in.routes if stand_in else ())
        if name in HINT_EXEMPT or not (routes or stand_in):
            continue
        only_reads = all(method == "GET" for method, _ in routes) if routes else not stand_in.writes
        if bool(tool.annotations and tool.annotations.readOnlyHint) != only_reads:
            wrong.append(f"{name}: readOnlyHint should be {only_reads}, from {sorted(routes) or 'its stand-in'}")
    assert not wrong, "fix the hint, or add the tool to `HINT_EXEMPT` with the reason:\n  " + "\n  ".join(wrong)


def test_the_tool_list_has_not_grown_unlooked_at(room):
    """Wire shape: `tools/list` is read whole by every connected assistant, so its size is watched."""
    size = len(ListToolsResult(tools=room.listing).model_dump_json(by_alias=True, exclude_none=True))
    assert size <= TOOLS_LIST_CHARS * 1.05, (
        f"`tools/list` is {size} characters, more than 5% over the {TOOLS_LIST_CHARS} recorded here. "
        "Shorten what was added, or set `TOOLS_LIST_CHARS` to the new size on purpose."
    )


def test_a_read_tool_answers_with_every_field_its_route_returns(a2a_room):
    """Wire shape: a field added to a page's route reaches an assistant, or is left out by name."""
    app = a2a_room.client.app
    mcp = coverage.tool_server(app)
    calls = coverage.tool_routes(app, mcp)
    one_route_reads = {
        tool for tool, routes in calls.items() if len(routes) == 1 and all(method == "GET" for method, _ in routes)
    }
    undeclared = (one_route_reads - set(ANSWERS)) | (set(ANSWERS) ^ set(ASKED))
    assert not undeclared, (
        "a read tool that answers from one route is listed in `ANSWERS` (mcp/tools/read.py) "
        f"and in `ASKED` here: {sorted(undeclared)}"
    )
    for tool, answer in ANSWERS.items():
        assert answer.route in calls[tool], f"{tool} does not call {answer.route}"
        arguments, query = ASKED[tool]
        page = a2a_room.client.get(answer.route[1].format(name="asker"), params=query, headers=a2a_room.headers)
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
