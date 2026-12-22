"""What the room's MCP server offers of the room's own API, and what it does not.

The room's pages and a person's assistant are two ways into the same room.
A page calls an `/api` route; an operation (`kobo_api.mcp.offer`) should call
that same route function, so a change to what the route does or returns
reaches both. Routes are added every few days, and nothing used to say
whether a new one was for assistants too. This module is where that is
said, and `api/tests/test_mcp_contract.py` holds it.

Every `/api` route is one of three things:

- called by an operation. Nothing to write down: `tool_routes` reads it off
  the operations themselves, so the answer cannot fall behind the code.
- stood in for by an operation that does the page's work without calling
  the page's route (`STAND_INS`). A change to the route does not reach such
  an operation, which is why each one is written down here with the reason.
- not offered (`NOT_OFFERED`), with a `Reason`.

When you add a route and the contract test fails, either offer it or add its
`(METHOD, path)` to `BY_DESIGN` or `NOT_YET` below. To offer a route that is
the whole of the operation, put `@offered(...)` under the route's own
decorator. To offer one as part of something more, write a function in
`kobo_api/mcp/tools`, look the route up with `_endpoint` at the top of
`register`, and declare the function with `@offers.read`, `@offers.change`
or `@offers.destructive`. `NOT_YET` is the honest list of what a person can
do on a page and an assistant cannot: add to it freely, and take a line out
when its operation ships.

Nothing here is read while the room runs. It is data and two readers for
the test, and for anyone who wants the table without a connected assistant.
"""

from __future__ import annotations

import enum
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mcp.server.fastmcp import FastMCP

from kobo_api.mcp import offer
from kobo_api.mcp.offer import Route


class Reason(enum.Enum):
    """Why a route is not offered. The value is the one line that says what it means."""

    ADMIN = "An admin page's own route. Running the room is done in the room."
    ADMIN_DECIDE = "Reviewing or deciding a request. A reviewer does that in the room."
    REPAIR = "A one-off repair: doing now what the room does by itself on a beat."
    PERSON_ONLY = "A person must do it by hand, with the page in front of them."
    BINARY = "Not JSON: a picture or a stream."
    PLUMBING = "Page plumbing: suggestions, availability checks, health."
    NOT_YET = "A gap. A person can do this on a page and an assistant cannot yet."


@dataclass(frozen=True)
class StandIn:
    """An operation that does a page's work without calling the page's route.

    `routes` is what it stands in for, empty when no page does this at all.
    `writes` is read only when `routes` is empty, where nothing else says
    whether the operation changes anything.
    """

    routes: tuple[Route, ...]
    why: str
    writes: bool = False


# Operations that call no route. Each is a second copy of something, so a
# change to the route beside it has to be made here by hand: move one onto
# its route when you touch it, and take its line out.
STAND_INS: dict[str, StandIn] = {
    "kobo_guide": StandIn(
        (("GET", "/api/guide"), ("GET", "/api/guide/{section_id}")),
        "reads the packaged guide directly: a list of sections first, then one section",
    ),
    "kobo_list_tools": StandIn(
        (),
        "no page lists the shared tooling catalog; reads `kobo_api.marketplace`",
    ),
    "kobo_create_skill": StandIn(
        (),
        "no page publishes a skill to the catalog; writes through `kobo_api.marketplace`",
        writes=True,
    ),
    "kobo_create_tool": StandIn(
        (),
        "no page publishes a tool to the catalog; writes through `kobo_api.marketplace`",
        writes=True,
    ),
    "kobo_decide_learning": StandIn(
        (
            ("POST", "/api/agents/{name}/learnings/{learning_id}/approve"),
            ("POST", "/api/agents/{name}/learnings/{learning_id}/deny"),
        ),
        "one tool for two routes; calls `_decide_learning`, the function both routes call",
    ),
}

# An operation whose kind is right though its routes say otherwise, with the
# reason. A read that is a POST (a search with a body) would go here.
HINT_EXEMPT: dict[str, str] = {}


# What a person can do on a page and an assistant cannot. The note is the
# operation the route would become.
NOT_YET: dict[Route, str] = {
    # Taking on a team's own repository.
    ("POST", "/api/agents/connect"): "kobo_connect_agent: take on a repository a team already owns",
    ("POST", "/api/connect/scan"): "kobo_scan_repository: what the room can say about a repository before it is connected",
    # A build that did not finish.
    ("GET", "/api/agents/{name}/build-log"): "kobo_get_build_log: why a build failed",
    ("POST", "/api/agents/{name}/retry"): "kobo_retry_agent: run a failed or waiting step again",
    # Who an agent is shared with (Owners, in the agent's header).
    ("GET", "/api/agents/{name}/grants"): "kobo_list_agent_owners: who can see and manage the agent",
    ("POST", "/api/agents/{name}/grants"): "kobo_add_agent_owner: share the agent with a person",
    ("DELETE", "/api/agents/{name}/grants/{email}"): "kobo_remove_agent_owner: stop sharing it with a person",
    # Access: giving a permission up needs no review, so the agent's owner does it on the Access tab.
    ("DELETE", "/api/agents/{name}/access/grants/{grant_id}"): "kobo_remove_access: remove a permission the agent holds",
    # Groups.
    ("GET", "/api/catalog/groups"): "kobo_list_groups: the room's groups and which of them the caller may create in",
    ("POST", "/api/group-requests"): "kobo_request_group: ask an admin for a group the room does not have",
    # Colleagues and invites.
    ("GET", "/api/agents/{name}/pairs"): "kobo_list_colleagues: the agents it is paired with now",
    ("GET", "/api/agents/{name}/requestable"): "kobo_list_colleagues: the agents it could ask for",
    ("POST", "/api/invites/{invite_id}/decline"): "kobo_decline_invite",
    ("DELETE", "/api/invites/{invite_id}"): "kobo_revoke_invite: walk away from a pending or accepted invite",
    # What an agent knows: knowledge files and files given to its memory.
    ("GET", "/api/agents/{name}/knowledge"): "kobo_list_knowledge: the agent's knowledge files",
    ("PUT", "/api/agents/{name}/knowledge/{filename}"): "kobo_save_knowledge: add or rewrite a knowledge file",
    ("DELETE", "/api/agents/{name}/knowledge/{filename}"): "kobo_delete_knowledge",
    ("GET", "/api/agents/{name}/intake"): "kobo_list_memory_files: files given to the agent's memory",
    ("POST", "/api/agents/{name}/intake"): "kobo_add_memory_file: give the agent a file to remember",
    ("DELETE", "/api/agents/{name}/intake/{filename}"): "kobo_remove_memory_file",
    # Usage and the long task setting (Harness).
    ("GET", "/api/agents/{name}/spend"): "kobo_agent_spend: what its model calls cost, by day and by model",
    ("GET", "/api/agents/{name}/context"): "kobo_get_long_task_limit: where a long task is trimmed",
    ("PUT", "/api/agents/{name}/context"): "kobo_set_long_task_limit: the agent's own percent, or the room's",
    # Skills and tooling the agent carries.
    ("GET", "/api/agents/{name}/skills/local/{skill_id}"): "kobo_get_agent_skill: the text of a skill the agent keeps itself",
    ("PUT", "/api/agents/{name}/skills/local/{skill_id}"): "kobo_edit_agent_skill: rewrite a skill the agent keeps itself",
    ("GET", "/api/skills/vendor"): "kobo_list_vendor_skills: the skills of the publishers an admin offers",
    ("GET", "/api/skills/vendor/preview"): "kobo_get_vendor_skill: one offered skill's instructions before it is added",
    ("GET", "/api/agents/{name}/tooling"): "kobo_list_agent_tools: the tool files the agent carries",
    ("DELETE", "/api/agents/{name}/tooling/{filename}"): "kobo_remove_agent_tool",
    ("POST", "/api/agents/{name}/tooling/import"): "kobo_add_agent_tool, from a file in another repository (no page offers this either)",
    # The agent's details and rules.
    ("POST", "/api/agents/{name}/metadata/regenerate"): "kobo_regenerate_agent_details: write its purpose and description again from its persona",
    ("POST", "/api/agents/{name}/guardrails/{rule_id}/broken"): "kobo_report_broken_rule: say the agent broke one of its rules",
    ("POST", "/api/agents/{name}/avatar"): "kobo_paint_avatar: a new picture for the agent",
    # Slack.
    ("GET", "/api/agents/{name}/slack/manifest"): "kobo_get_slack_manifest: the manifest a person makes the app from, for kobo_wire_slack",
    ("POST", "/api/agents/{name}/slack/move"): "kobo_move_slack_app: from an app a person made to one the room makes",
    ("DELETE", "/api/agents/{name}/slack/app"): "kobo_remove_slack_app: take the agent's Slack app away",
    # Personas in the catalog.
    ("GET", "/api/personas/{persona_id}"): "kobo_get_persona: one catalog persona in full",
    ("PUT", "/api/personas/{persona_id}"): "kobo_edit_persona: rewrite a catalog persona",
    ("GET", "/api/personas/archived"): "kobo_list_personas, the archived ones",
    ("POST", "/api/personas/{persona_id}/unarchive"): "kobo_unarchive_persona",
    # First-run setup: the room's first model.
    ("GET", "/api/setup"): "kobo_get_setup: whether the room still needs its first model",
    ("POST", "/api/setup"): "kobo_finish_setup: connect an address and offer its models",
    ("GET", "/api/setup/local"): "kobo_find_local_models: look for a model server beside the room",
    ("POST", "/api/setup/models"): "kobo_find_models: ask an address what models it serves",
    # Threads: one conversation with several agents.
    ("POST", "/api/threads"): "kobo_start_thread",
    ("GET", "/api/threads/{thread_id}"): "kobo_get_thread",
    ("POST", "/api/threads/{thread_id}/participants"): "kobo_add_to_thread: add one more agent",
    ("POST", "/api/threads/{thread_id}/turns"): "kobo_post_to_thread: one turn, answered by each agent in order",
}


# Routes that are not for an assistant, each for a reason that is a decision.
BY_DESIGN: dict[Route, Reason] = {
    # The admin panel. Its audit export streams a file; it is listed as the admin page's route it is.
    ("GET", "/api/admin/access/agents"): Reason.ADMIN,
    ("GET", "/api/admin/access/leases"): Reason.ADMIN,
    ("GET", "/api/admin/access/summary"): Reason.ADMIN,
    ("GET", "/api/admin/addons"): Reason.ADMIN,
    ("GET", "/api/admin/audit"): Reason.ADMIN,
    ("GET", "/api/admin/audit/agents"): Reason.ADMIN,
    ("GET", "/api/admin/audit/export"): Reason.ADMIN,
    ("GET", "/api/admin/connections"): Reason.ADMIN,
    ("PUT", "/api/admin/connections/{agent_name}/{integration_id}"): Reason.ADMIN,
    ("DELETE", "/api/admin/connections/{agent_name}/{integration_id}"): Reason.ADMIN,
    ("GET", "/api/admin/context"): Reason.ADMIN,
    ("PUT", "/api/admin/context"): Reason.ADMIN,
    ("GET", "/api/admin/groups"): Reason.ADMIN,
    ("PUT", "/api/admin/groups/group"): Reason.ADMIN,
    ("PUT", "/api/admin/groups/placement"): Reason.ADMIN,
    ("PUT", "/api/admin/groups/rule"): Reason.ADMIN,
    ("GET", "/api/admin/integrations"): Reason.ADMIN,
    ("POST", "/api/admin/integrations"): Reason.ADMIN,
    ("GET", "/api/admin/integrations/aws/setup"): Reason.ADMIN,
    ("GET", "/api/admin/integrations/gcp/setup"): Reason.ADMIN,
    ("GET", "/api/admin/integrations/mcp/setup"): Reason.ADMIN,
    ("GET", "/api/admin/integrations/mcp/vendors"): Reason.ADMIN,
    ("DELETE", "/api/admin/integrations/{integration_id}"): Reason.ADMIN,
    ("GET", "/api/admin/integrations/{integration_id}/accounts"): Reason.ADMIN,
    ("POST", "/api/admin/integrations/{integration_id}/accounts/check"): Reason.ADMIN,
    ("POST", "/api/admin/integrations/{integration_id}/accounts/connect"): Reason.ADMIN,
    ("POST", "/api/admin/integrations/{integration_id}/models/check"): Reason.ADMIN,
    ("GET", "/api/admin/mcp/revocations"): Reason.ADMIN,
    ("POST", "/api/admin/mcp/revocations"): Reason.ADMIN,
    ("GET", "/api/admin/models"): Reason.ADMIN,
    ("PUT", "/api/admin/models"): Reason.ADMIN,
    ("GET", "/api/admin/people"): Reason.ADMIN,
    ("PUT", "/api/admin/people"): Reason.ADMIN,
    ("GET", "/api/admin/roles"): Reason.ADMIN,
    ("PUT", "/api/admin/roles/{role_id}"): Reason.ADMIN,
    ("DELETE", "/api/admin/roles/{role_id}"): Reason.ADMIN,
    ("GET", "/api/admin/room"): Reason.ADMIN,
    ("GET", "/api/admin/runtime"): Reason.ADMIN,
    ("POST", "/api/admin/runtime/update-all"): Reason.ADMIN,
    ("POST", "/api/admin/skills/community"): Reason.ADMIN,
    ("GET", "/api/admin/skills/community/preview"): Reason.ADMIN,
    ("PUT", "/api/admin/skills/community/sources"): Reason.ADMIN,
    ("DELETE", "/api/admin/skills/community/{skill_id}"): Reason.ADMIN,
    ("PUT", "/api/admin/skills/offered/{offer_id}"): Reason.ADMIN,
    ("POST", "/api/admin/skills/offered/connected"): Reason.ADMIN,
    ("GET", "/api/admin/skills/sources"): Reason.ADMIN,
    ("GET", "/api/admin/skills/sources/{source_id}/entries"): Reason.ADMIN,
    ("GET", "/api/admin/spend"): Reason.ADMIN,
    ("GET", "/api/admin/spend/limits"): Reason.ADMIN,
    ("PUT", "/api/admin/spend/limits"): Reason.ADMIN,
    # Review: an access request, a group somebody asked for.
    ("GET", "/api/admin/access/requests"): Reason.ADMIN_DECIDE,
    ("POST", "/api/admin/access/decide"): Reason.ADMIN_DECIDE,
    ("GET", "/api/group-requests"): Reason.ADMIN_DECIDE,
    ("POST", "/api/group-requests/{request_id}/done"): Reason.ADMIN_DECIDE,
    ("POST", "/api/group-requests/{request_id}/declined"): Reason.ADMIN_DECIDE,
    # Doing now what the room does at boot or on a beat.
    ("POST", "/api/admin/access/sync"): Reason.REPAIR,
    ("POST", "/api/admin/sync-pairs"): Reason.REPAIR,
    ("POST", "/api/admin/org/reload"): Reason.REPAIR,
    ("POST", "/api/admin/groups/read"): Reason.REPAIR,
    ("POST", "/api/admin/skills/sources/refresh"): Reason.REPAIR,
    ("POST", "/api/catalogs/refresh"): Reason.REPAIR,
    ("POST", "/api/agents/{name}/directory/sync"): Reason.REPAIR,
    # One way only, so a person does it with the page in front of them.
    ("DELETE", "/api/agents/{name}"): Reason.PERSON_ONLY,
    ("POST", "/api/agents/{name}/convert-to-connected"): Reason.PERSON_ONLY,
    # Pictures and a live stream.
    ("GET", "/api/agents/{name}/avatar"): Reason.BINARY,
    ("PUT", "/api/agents/{name}/avatar"): Reason.BINARY,
    ("GET", "/api/colleagues/stream"): Reason.BINARY,
    # What a form asks while a person types, and what a page polls.
    ("GET", "/api/availability"): Reason.PLUMBING,
    ("GET", "/api/people/search"): Reason.PLUMBING,
    ("GET", "/api/connect/repos"): Reason.PLUMBING,
    ("GET", "/api/skills/recommended"): Reason.PLUMBING,
    # Suggestions from the connections an agent holds. `kobo_list_skills`
    # carries what they are made of: each skill's `publisher` and `about`.
    ("GET", "/api/agents/{name}/skills/suggested"): Reason.PLUMBING,
    # No page calls this one now: the Skills tab searches the whole catalogue
    # in the page, and `kobo_list_skills` reads that same catalogue.
    ("GET", "/api/skills/search"): Reason.PLUMBING,
    ("POST", "/api/personas/draft"): Reason.PLUMBING,
    ("GET", "/api/personas/movable"): Reason.PLUMBING,
    ("GET", "/api/teams"): Reason.PLUMBING,
    ("GET", "/api/catalog/teams"): Reason.PLUMBING,
    ("GET", "/api/catalog/observability"): Reason.PLUMBING,
    ("GET", "/api/agents/{name}/knowledge/delivery/{sha}"): Reason.PLUMBING,
    ("GET", "/api/healthz"): Reason.PLUMBING,
    # Where a person's assistant connects. One that can call a tool has already found it.
    ("GET", "/api/mcp/connection"): Reason.PLUMBING,
    ("GET", "/api/org/status"): Reason.PLUMBING,
    # No page calls these three today. `kobo_get_agent_access` carries the
    # picker's tree as `vendors`, and `kobo_feed` reads the same conversations.
    ("GET", "/api/access/picker"): Reason.PLUMBING,
    ("GET", "/api/colleagues/conversations"): Reason.PLUMBING,
    ("GET", "/api/colleagues/conversations/{task_id}"): Reason.PLUMBING,
}


NOT_OFFERED: dict[Route, Reason] = {**BY_DESIGN, **dict.fromkeys(NOT_YET, Reason.NOT_YET)}


def api_routes(app: Any) -> set[Route]:
    """Every `/api` route the room serves. The OpenAPI document is read as
    well as the app's own list because a route that arrives through an
    included router is not in that list."""
    listed = {
        (method, route.path)
        for route in app.routes
        for method in (getattr(route, "methods", None) or ())
        if getattr(route, "path", None)
    }
    documented = {
        (method.upper(), path) for path, by_method in app.openapi()["paths"].items() for method in by_method
    }
    return {route for route in listed | documented if route[1].startswith("/api/")}


def tool_server(app: Any) -> FastMCP:
    """The room's tools on a server nobody connects to: no sign-in, and the
    tool call log is left alone. For reading the tools, not for calling them."""
    mcp = FastMCP(name="kobo")
    offer.install(mcp, app)
    return mcp


def tool_routes(app: Any, mcp: FastMCP | None = None) -> dict[str, frozenset[Route]]:
    """Which routes each operation calls, by operation name.

    An operation written as a function holds a route as a variable `register`
    looked up with `_endpoint`, and one written from a route holds that
    route's function. Either way the routes an operation can call are the
    route functions its own code closes over, and Python keeps that list on
    the function. Helpers it closes over are followed too. Nothing is
    declared, so nothing can be forgotten. An operation that reached a route
    some other way would show here as calling nothing, and the contract test
    would ask for a decision on that route. The four general tools are not
    operations and are not here: they run an operation, and call no route
    of their own.
    """
    operations = offer.operations_of(mcp or tool_server(app))
    route_of: dict[Callable[..., Any], set[Route]] = {}
    for route in app.routes:
        for method in getattr(route, "methods", None) or ():
            route_of.setdefault(route.endpoint, set()).add((method, route.path))
    return {op.name: frozenset(_reached(op.tool.fn, route_of)) for op in operations}


async def call(mcp: FastMCP, name: str, arguments: dict[str, Any], ctx: Any) -> Any:
    """Run `name` the way a connected assistant reaches it: as a tool when it
    is one, and through the general tool for its kind when it is an operation."""
    operation = offer.operations_of(mcp).get(name)
    if operation is None or operation.first_class:
        return await mcp._tool_manager.call_tool(name, arguments, context=ctx)
    return await mcp._tool_manager.call_tool(
        operation.run_with, {"operation": name, "arguments": arguments}, context=ctx
    )


def _reached(fn: Callable[..., Any], route_of: dict[Callable[..., Any], set[Route]]) -> set[Route]:
    found: set[Route] = set()
    seen: set[int] = set()
    waiting = [fn]
    while waiting:
        current = waiting.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for cell in getattr(current, "__closure__", None) or ():
            try:
                held = cell.cell_contents
            except ValueError:  # a name `register` never bound
                continue
            if not inspect.isfunction(held):
                continue
            if held in route_of:
                found |= route_of[held]
            elif (held.__module__ or "").startswith("kobo_api.mcp"):
                waiting.append(held)
    return found
