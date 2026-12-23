"""What the room's MCP server offers a person's assistant: one declaration for each thing it can do.

A connected assistant reads the whole tool list in every conversation, so
the list is kept short. The few things an assistant needs first or all the
time are tools of their own (`FIRST_CLASS`). Everything else is an
operation: a name, a one-line summary, an input schema and a kind. An
assistant finds one with `kobo_operations` and runs it by name through
`kobo_read`, `kobo_change` or `kobo_change_destructive`. A tool of its own
is an operation too, so `kobo_operations` lists everything.

An operation is declared in one of two places.

On its route, when the operation is that one route: `@offered(...)` under
the route's own decorator in `kobo_api.main`. The room writes the operation
from the route. Its arguments are the route's path and query parameters and
the fields of its body, it calls the route's own function as the person
asking, and it answers with the route's body. So the route's checks are the
operation's checks, and a field the route gains reaches an assistant with
nothing more to write.

Beside its code, when it does more than one route does (it reads two
routes, picks fields, or looks a name up first): `@offers.read(...)`,
`@offers.change(...)` or `@offers.destructive(...)` on a function in
`kobo_api.mcp.tools`.

Nothing here decides who may do what. An operation calls the room's routes
as the person asking, and the route's own gate answers. `Gate` names that
gate, so an assistant is told before it calls.
"""

from __future__ import annotations

import enum
import inspect
import logging
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import BackgroundTasks
from fastapi.responses import Response
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ValidationError, WithJsonSchema

from kobo_api.guide import find_section
from kobo_api.mcp import authz, identity
from kobo_api.mcp.audit import audited

# (METHOD, path), the path spelled as FastAPI spells it: `/api/agents/{name}`.
Route = tuple[str, str]
# A decorator that declares the function under it and hands it back as it was.
_Declares = Callable[[Callable[..., Any]], Callable[..., Any]]
# What a general tool takes as an operation's arguments. The schema says an
# object; the check is the room's own (`Registry.resolve`), because the
# SDK's refusal of a wrong one shows the value it was given, and an
# argument can be a secret.
_Arguments = Annotated[Any, WithJsonSchema({"type": "object", "additionalProperties": True})]


class Kind(enum.Enum):
    """What an operation does to the room, which decides the tool that runs it."""

    READ = "read"
    CHANGE = "change"
    DESTRUCTIVE = "destructive"

    @property
    def runs_with(self) -> str:
        return _RUNS_WITH[self]

    @property
    def does(self) -> str:
        return _DOES[self]


_RUNS_WITH = {
    Kind.READ: "kobo_read",
    Kind.CHANGE: "kobo_change",
    Kind.DESTRUCTIVE: "kobo_change_destructive",
}
_DOES = {
    Kind.READ: "only reads",
    Kind.CHANGE: "changes something",
    Kind.DESTRUCTIVE: "destroys something or cannot be undone",
}


class Gate(enum.Enum):
    """Who may run an operation. The value is the sentence an assistant is given.

    The check itself is the route's. This names it, so an assistant knows
    before it calls, and a reader sees who each operation is for.
    """

    ANYONE = "Anyone signed in to the room."
    SEES_AGENT = "Anyone who can see the agent."
    OWNER = "The agent's owner or a room operator."
    MANAGER = "The agent's owner, a person who manages it, or a room operator."
    DECIDER = "The agent's owner, a room operator, or a person given the say on its learnings."
    MEMBER = "A member of the group or team named, or a room operator."
    PERSONA_KEEPER = "The person who made the persona, a member of its team, or a room operator."
    OPERATOR = "A room operator."


class Refusal(enum.Enum):
    """How an operation written from a route words what the route refused."""

    # A 403 and a 404 both answer "agent not found", so an agent somebody
    # else owns cannot be told from one that does not exist. What an agent's
    # route gets unless it says otherwise.
    HIDES_AGENT = "hides_agent"
    # Only the visibility gate's own 404 answers "agent not found". For a
    # route that looks its agent up through that gate before it refuses
    # anything else: what it says after that is for a person who can already
    # see the agent, and is passed on.
    AFTER_VISIBILITY = "after_visibility"
    # No agent to hide: the route's own words. What every other route gets.
    PLAIN = "plain"


# The areas an operation is filed under, in the order they are listed, each
# with the line `kobo_operations` gives for it.
AREAS: dict[str, str] = {
    "room": "The room itself: its guide, who you are in it, its groups, its models, its first setup.",
    "agents": "Agents: list, read, create, talk to, share, move, restart, retry a build, see model use.",
    "memory": "What an agent knows and remembers: teaching it, its knowledge files, its learnings.",
    "personas": "Personas: the catalog, and the persona an agent runs.",
    "guardrails": "The rules an agent follows on every task.",
    "skills": "Skills: the catalog, and the skills an agent carries.",
    "tooling": "Tool files: the shared catalog, and the files an agent carries.",
    "access": "What an agent may reach outside the room, and what it did there.",
    "secrets": "An agent's secrets and plain variables.",
    "slack": "An agent's Slack app and how Slack wakes it.",
    "colleagues": "Agents working with other agents.",
}

# The operations that are tools of their own, each with why. Every other
# operation is reached by name through the general tools.
FIRST_CLASS: dict[str, str] = {
    "kobo_guide": "where an assistant starts: what the room is and what each step does",
    "kobo_whoami": "the first call: who the room thinks the person is, their groups, what the room has on",
    "kobo_list_agents": "asked in almost every conversation: what is here",
    "kobo_get_agent": "asked before and after every change to an agent",
    "kobo_list_personas": "a new agent is made from a persona, so creating one starts here",
    "kobo_create_agent": "the thing the room is for",
    "kobo_chat": "talking to an agent",
    "kobo_teach": "telling an agent something to keep",
    "kobo_feed": "what an agent and its colleagues said to each other",
    "kobo_get_agent_access": "what an agent may reach, and what it can ask for",
    "kobo_request_access": "asking for a permission, which the answer above leads straight to",
}

# What the server tells an assistant when it connects.
INSTRUCTIONS = (
    "This is a kobo room, where a team creates and runs AI agents. Start with kobo_guide "
    "(section what-kobo-is) and kobo_whoami. A few things are tools of their own. Everything "
    "else is an operation whose name starts with kobo_: find it with kobo_operations, then run "
    "it by name with kobo_read, kobo_change or kobo_change_destructive, as its entry says. A "
    "kobo_ name in a description that is not in your tool list is an operation.\n\n"
    "To let an agent change something outside the room, read how write is asked for on the "
    "connection: write_by on the account in kobo_get_agent_access. Where it is assistant, write "
    "access is one change at a time: kobo_list_write_options, kobo_get_write_option, "
    "kobo_list_write_scope_values, kobo_check_write_request, then kobo_request_write_access. Where "
    "it is choice, the connection's whole write permissions (the account's write rows, also listed "
    "on the agent's Access tab) can be requested with kobo_request_access, and a change is still "
    "there as the narrower request: offer it first when the person names one exact thing. Ask the "
    "person which exact thing the agent must change and pick it from the listed values, never "
    "from memory. File the narrowest request that does the job; when the check suggests something "
    "narrower, ask the person before filing the wider one, and say why in widened_because if they "
    "need it wide. A reviewer in the room approves it. You cannot.\n\n"
    "Read access is apart from write. kobo_turn_on_read_access asks for a connection's full "
    "read-only access in one request, the same as Full read on the agent's Access tab. For read "
    "access narrower than that (one area), or a read permission full read does not include (the "
    "account's other rows, such as using a project's models), ask by name with "
    "kobo_request_access: the Access tab lists neither to tick, so you are how a person asks."
)

# More matches than this are answered in brief, so an answer stays small.
DETAIL_MAX = 8

_AGENT_PATH = "/api/agents/{name}"
_OFFER_MARK = "__kobo_offer__"

log = logging.getLogger(__name__)


class OfferError(Exception):
    """A declaration is wrong. Raised while the server is built, never on a call."""


class _Refused(Exception):
    """A general tool will not run this call, and the sentence says why."""


@dataclass(frozen=True)
class Offer:
    """What `@offered` writes on a route."""

    name: str
    summary: str
    area: str
    gate: Gate
    kind: Kind | None
    guide: str | None
    description: str | None
    refusal: Refusal | None
    idempotent: bool


def offered(
    name: str,
    summary: str,
    *,
    area: str,
    gate: Gate,
    kind: Kind | None = None,
    guide: str | None = None,
    description: str | None = None,
    refusal: Refusal | None = None,
    idempotent: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Offer a route to assistants as the operation `name`. Goes under the route's own decorator:

        @app.get("/api/agents/{name}/guardrails")
        @offered("kobo_get_guardrails", "The rules an agent follows.", area="guardrails", gate=Gate.SEES_AGENT)
        def get_guardrails(name: str, request: Request, session: Session = Depends(get_session)):

    `summary` is the one line `kobo_operations` lists. `description` is the
    longer text an assistant reads before it runs the operation; without it
    the summary is all there is. `kind` is read off the method (a GET only
    reads, anything else changes something) and is said only for an
    operation that destroys or cannot be undone. `guide` is the id of the
    guide section that explains it. `refusal` is `Refusal`.

    An agent's route (`/api/agents/{name}/...`) takes its agent as `agent`
    and answers with `agent` beside the route's body. The route function
    itself is returned as it was.
    """

    def mark(endpoint: Callable[..., Any]) -> Callable[..., Any]:
        setattr(endpoint, _OFFER_MARK, Offer(name, summary, area, gate, kind, guide, description, refusal, idempotent))
        return endpoint

    return mark


@dataclass(frozen=True)
class Operation:
    """One thing the room does for an assistant."""

    name: str
    summary: str
    kind: Kind
    gate: Gate
    area: str
    guide: str | None
    idempotent: bool
    # The SDK's own reading of the function that does it: the function, the
    # description, the input schema and the model its arguments are checked
    # against. The same object whether the operation is a tool of its own or not.
    tool: Tool
    # The route it is declared on, when it was written from one.
    declared_on: Route | None = None

    @property
    def first_class(self) -> bool:
        return self.name in FIRST_CLASS

    @property
    def run_with(self) -> str:
        """The tool an assistant calls to run it."""
        return self.name if self.first_class else self.kind.runs_with

    @property
    def annotations(self) -> ToolAnnotations:
        """What the operation's kind says, as a tool of its own carries it."""
        return _annotations(self.kind, self.idempotent)

    def brief(self) -> dict:
        return {
            "name": self.name,
            "summary": self.summary,
            "area": self.area,
            "kind": self.kind.value,
            "run_with": self.run_with,
        }

    def full(self) -> dict:
        return {
            **self.brief(),
            "who": self.gate.value,
            "guide": self.guide,
            "description": self.tool.description,
            "input_schema": self.tool.parameters,
        }

    def checked(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """`arguments` as the operation's function takes them, or a refusal that says what is wrong.

        The same check a tool of its own gets from the SDK: the same model,
        the same reading of a list or an object sent as text. Two things
        differ, both on purpose. A name the operation does not take is
        refused, where a tool lets it pass unread, because an assistant
        calling by name has the schema one step away and a misspelt argument
        would otherwise be dropped in silence. And the refusal is made from
        the names that failed and nothing else: an argument can be a secret,
        and the SDK's own message shows the value it was given.
        """
        meta = self.tool.fn_metadata
        names = {info.alias or name for name, info in meta.arg_model.model_fields.items()}
        problems = [f"there is no argument named `{name}`" for name in arguments if name not in names]
        known = {name: value for name, value in arguments.items() if name in names}
        try:
            parsed = meta.arg_model.model_validate(meta.pre_parse_json(known))
        except ValidationError as exc:
            properties = self.tool.parameters.get("properties", {})
            for error in exc.errors(include_url=False, include_context=False, include_input=False):
                name = str(error["loc"][0]) if error["loc"] else "arguments"
                problem = (
                    f"`{name}` is required"
                    if error["type"] == "missing"
                    else f"`{name}` should be {_wanted(properties.get(name, {}))}"
                )
                if problem not in problems:
                    problems.append(problem)
        if problems:
            raise _Refused(
                f"{self.name} was not run: {'; '.join(problems)}. "
                f'kobo_operations(query="{self.name}") shows what it takes.'
            )
        return parsed.model_dump_one_level()

    async def run(self, ctx: Any, arguments: dict[str, Any]) -> Any:
        """Run it as the caller on `ctx`, with arguments `checked` has passed."""
        return await self.tool.fn(**arguments, **{self.tool.context_kwarg or "ctx": ctx})


def _annotations(kind: Kind, idempotent: bool = False) -> ToolAnnotations:
    """The hints an assistant decides from whether to ask its person before a call."""
    if kind is Kind.READ:
        return ToolAnnotations(readOnlyHint=True)
    if kind is Kind.DESTRUCTIVE:
        return ToolAnnotations(readOnlyHint=False, destructiveHint=True)
    return ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=idempotent or None)


_WANTED = {
    "string": "text",
    "integer": "a whole number",
    "number": "a number",
    "boolean": "true or false",
    "array": "a list",
    "object": "an object of names and values",
}


def _wanted(schema: dict) -> str:
    """What an argument should be, from its part of the input schema, in plain words."""
    options = schema.get("anyOf") or [schema]
    kinds = [_WANTED[option["type"]] for option in options if option.get("type") in _WANTED]
    return " or ".join(dict.fromkeys(kinds)) or "what its input schema says"


class Registry:
    """Every operation one room's server offers. Built once, when the server is."""

    def __init__(self, app: Any):
        self.app = app
        self._operations: dict[str, Operation] = {}

    # -- declaring ---------------------------------------------------------

    def read(self, summary: str, *, area: str, gate: Gate, guide: str | None = None) -> _Declares:
        """Declare the function under it as an operation that only reads."""
        return self._declared(Kind.READ, summary, area, gate, guide, False)

    def change(
        self, summary: str, *, area: str, gate: Gate, guide: str | None = None, idempotent: bool = False
    ) -> _Declares:
        """Declare the function under it as an operation that changes something
        and can be put back, or is small. `idempotent`: a second call with the
        same arguments leaves things as the first did."""
        return self._declared(Kind.CHANGE, summary, area, gate, guide, idempotent)

    def destructive(self, summary: str, *, area: str, gate: Gate, guide: str | None = None) -> _Declares:
        """Declare the function under it as an operation that destroys something
        or cannot be undone."""
        return self._declared(Kind.DESTRUCTIVE, summary, area, gate, guide, False)

    def _declared(
        self, kind: Kind, summary: str, area: str, gate: Gate, guide: str | None, idempotent: bool
    ) -> _Declares:
        def declare(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._add(fn, fn.__name__, summary, kind, gate, area, guide, idempotent, fn.__doc__, None)
            return fn

        return declare

    def collect(self) -> None:
        """Add every route that carries `@offered`, each as the operation written from it."""
        for route in self.app.routes:
            offer: Offer | None = getattr(getattr(route, "endpoint", None), _OFFER_MARK, None)
            if offer is None:
                continue
            (method,) = route.methods
            kind = offer.kind or (Kind.READ if method == "GET" else Kind.CHANGE)
            self._add(
                _from_route(self.app, route, offer),
                offer.name,
                offer.summary,
                kind,
                offer.gate,
                offer.area,
                offer.guide,
                offer.idempotent,
                offer.description or offer.summary,
                (method, route.path),
            )

    def _add(
        self,
        fn: Callable[..., Any],
        name: str,
        summary: str,
        kind: Kind,
        gate: Gate,
        area: str,
        guide: str | None,
        idempotent: bool,
        description: str | None,
        declared_on: Route | None,
    ) -> None:
        if name in self._operations:
            raise OfferError(f"two operations are named {name!r}")
        if area not in AREAS:
            raise OfferError(f"{name}: no area {area!r}; add it to `AREAS` or use one of {', '.join(AREAS)}")
        if guide is not None and find_section(guide) is None:
            raise OfferError(f"{name}: the guide has no section {guide!r}")
        # A docstring carries its indentation under Python 3.12. An
        # assistant reads the description, so it is cleaned once, here.
        tool = Tool.from_function(fn, name=name, description=inspect.cleandoc(description or summary))
        self._operations[name] = Operation(name, summary, kind, gate, area, guide, idempotent, tool, declared_on)

    # -- reading -----------------------------------------------------------

    def __iter__(self) -> Iterator[Operation]:
        order = list(AREAS)
        return iter(sorted(self._operations.values(), key=lambda op: order.index(op.area)))

    def __len__(self) -> int:
        return len(self._operations)

    def get(self, name: str) -> Operation | None:
        return self._operations.get(name)

    def listing(self, area: str | None = None, query: str | None = None) -> dict:
        """What `kobo_operations` answers."""
        words = (query or "").lower().split()
        if area is None and not words:
            by_area = {name: [op for op in self if op.area == name] for name in AREAS}
            return {
                "areas": [
                    {
                        "area": name,
                        "about": AREAS[name],
                        "operations": [{"name": op.name, "summary": op.summary} for op in found],
                    }
                    for name, found in by_area.items()
                    if found
                ],
                "next": (
                    "Call again with an area, or a query of words or an operation's name, for each "
                    "match's kind, the tool to run it with, who may run it, its description and its "
                    "input schema."
                ),
            }
        if area is not None and area not in AREAS:
            raise ToolError(f"no area {area!r}; areas are: {', '.join(AREAS)}")
        found = self._matching(area, words)
        if not found:
            return {"operations": [], "note": "Nothing matches. Call with no arguments for every area and operation."}
        if len(found) > DETAIL_MAX:
            return {
                "operations": [op.brief() for op in found],
                "note": (
                    f"{len(found)} operations match, so each is given in brief. Add a word, or give one "
                    "operation's name as the query, for its description and input schema."
                ),
            }
        return {"operations": [op.full() for op in found]}

    def _matching(self, area: str | None, words: list[str]) -> list[Operation]:
        if len(words) == 1 and words[0] in self._operations:  # an operation's own name: that one
            named = self._operations[words[0]]
            return [named] if area in (None, named.area) else []

        def has(text: str) -> bool:
            return all(word in text.lower() for word in words)

        found = [
            op
            for op in self
            if area in (None, op.area) and has(f"{op.name} {op.area} {op.summary} {op.tool.description}")
        ]
        # A match on the name or the summary reads first.
        return sorted(found, key=lambda op: not has(f"{op.name} {op.summary}"))

    def resolve(self, through: str, operation: str, arguments: Any) -> tuple[Operation, dict]:
        """The operation a general tool was asked for and its checked arguments, or a refusal."""
        op = self._operations.get(operation)
        if op is None:
            raise _Refused(f"There is no operation named {operation!r}. kobo_operations lists the ones there are.")
        if op.kind.runs_with != through:
            raise _Refused(f"{op.name} {op.kind.does}, so run it with {op.kind.runs_with}, not {through}.")
        if arguments is not None and not isinstance(arguments, dict):
            raise _Refused(f"{op.name} was not run: `arguments` should be {_WANTED['object']}.")
        return op, op.checked(arguments or {})

    # -- serving -----------------------------------------------------------

    def publish(self, mcp: FastMCP) -> None:
        """Put the tools on `mcp`: each operation in `FIRST_CLASS`, then the four general ones."""
        missing = sorted(set(FIRST_CLASS) - set(self._operations))
        if missing:
            raise OfferError(f"`FIRST_CLASS` names operations nothing declares: {missing}")
        for name in FIRST_CLASS:
            op = self._operations[name]
            mcp.add_tool(op.tool.fn, name=op.name, description=op.tool.description, annotations=op.annotations)

        registry = self

        @audited("kobo_operations")
        async def kobo_operations(ctx: Context, area: str | None = None, query: str | None = None) -> dict:
            return registry.listing(area, query)

        mcp.add_tool(
            kobo_operations,
            description=_OPERATIONS_DESCRIPTION,
            annotations=ToolAnnotations(readOnlyHint=True),
        )
        for kind in Kind:
            mcp.add_tool(
                _general(self, kind),
                name=kind.runs_with,
                description=_GENERAL_DESCRIPTIONS[kind],
                annotations=_annotations(kind),
            )
        _PUBLISHED[mcp] = self


def _general(registry: Registry, kind: Kind) -> Callable[..., Any]:
    """The general tool for one kind: it runs an operation of that kind by name.

    The operation's own function is what runs, so the call is recorded
    under the operation's name with the operation's arguments, and counts
    once against the caller's limit, exactly as when it was a tool. A call
    this tool refuses is recorded under the tool's own name.
    """
    name = kind.runs_with

    @audited(name)
    async def refused(ctx: Any, *, operation: str, why: str) -> dict:
        raise ToolError(why)

    async def run(ctx: Context, operation: str, arguments: _Arguments = None) -> dict:
        try:
            op, checked = registry.resolve(name, operation, arguments)
        except _Refused as exc:
            return await refused(ctx, operation=operation, why=str(exc))
        return await op.run(ctx, checked)

    run.__name__ = name
    return run


_OPERATIONS_DESCRIPTION = inspect.cleandoc(
    """
    Find what this room can do. Most of it is not a tool of its own but an
    operation: a name such as `kobo_set_agent_secrets` or `kobo_get_slack`,
    run with `kobo_read`, `kobo_change` or `kobo_change_destructive`.

    With no arguments this answers every area and, under each, every
    operation's name and one-line summary. With an `area`, or a `query` of
    words or one operation's name, it answers each match in full: its
    `kind`, the tool to run it with (`run_with`), who may run it (`who`),
    the `guide` section that explains it, its `description` and its
    `input_schema`. More than eight matches are answered in brief. Read an
    operation's entry before the first time you run it. Open to every
    signed-in caller.
    """
)

_GENERAL_DESCRIPTIONS = {
    Kind.READ: inspect.cleandoc(
        """
        Run an operation that only reads, by name:
        `kobo_read(operation="kobo_list_skills", arguments={})`. `arguments`
        is what the operation's `input_schema` in `kobo_operations` asks
        for, and the answer is the operation's own. It runs as you, under
        the same checks as the room's pages. An operation that changes
        something is refused here, in a sentence that names the tool that
        runs it.
        """
    ),
    Kind.CHANGE: inspect.cleandoc(
        """
        Run an operation that changes something, by name:
        `kobo_change(operation="kobo_set_agent_model", arguments={"agent":
        "ledger", "model": "..."})`. `arguments` is what the operation's
        `input_schema` in `kobo_operations` asks for, and the answer is the
        operation's own. It runs as you, under the same checks as the
        room's pages. An operation that only reads, or one that cannot be
        undone, is refused here, in a sentence that names the tool that
        runs it.
        """
    ),
    Kind.DESTRUCTIVE: inspect.cleandoc(
        """
        Run an operation that destroys something or cannot be undone, by
        name: removing a secret, restarting a running agent, deciding a
        learning. Tell the person what will happen and get their yes
        first. `kobo_change_destructive(operation="kobo_restart_agent",
        arguments={"agent": "ledger"})`. `arguments` is what the
        operation's `input_schema` in `kobo_operations` asks for, and the
        answer is the operation's own. It runs as you, under the same
        checks as the room's pages. Any other kind of operation is refused
        here, in a sentence that names the tool that runs it.
        """
    ),
}


def _from_route(app: Any, route: Any, offer: Offer) -> Callable[..., Any]:
    """The function that does a route's work for an assistant, written from the route.

    FastAPI has already read the route's function: which parameters come
    from the path and the query, which is the body, which is the request.
    This reads that, so the operation takes what the route takes. The
    request is one made for the caller (`authz.room_request`), the session
    is one of the room's own, and the route function is called directly, off
    the event loop, the way every tool in `kobo_api.mcp.tools` calls its
    route. A route that leaves work for after its answer (`BackgroundTasks`)
    has that work run once it has answered, as FastAPI runs it for a page.
    A parameter the room cannot fill that way is refused here, when the
    server is built: such a route is offered as a function instead.
    """
    from kobo_api.main import get_session
    from kobo_api.mcp.tools.write import (
        _agent_route_result,
        _bad_request,
        _create_result,
        _off_loop,
        _room_route_result,
    )

    endpoint = route.endpoint
    reading = route.dependant
    of_an_agent = route.path.startswith(_AGENT_PATH)
    refusal = offer.refusal or (Refusal.HIDES_AGENT if of_an_agent else Refusal.PLAIN)
    if refusal is not Refusal.PLAIN and not of_an_agent:
        raise OfferError(f"{offer.name}: {refusal} is for a route under {_AGENT_PATH}")

    session_param = None
    for needed in reading.dependencies:
        if needed.call is not get_session:
            raise OfferError(f"{offer.name}: the route depends on `{needed.name}`, which only a request can fill")
        session_param = needed.name
    unfilled = [
        *reading.header_params,
        *reading.cookie_params,
        *reading.body_params[1:],
        *([reading.body_params[0]] if reading.body_params and not _is_model(reading.body_params[0]) else []),
    ]
    extras = [
        reading.response_param_name,
        reading.websocket_param_name,
        reading.http_connection_param_name,
        reading.security_scopes_param_name,
    ]
    cannot = [field.name for field in unfilled] + [name for name in extras if name]
    if cannot:
        raise OfferError(
            f"{offer.name}: an operation written from a route cannot fill `{'`, `'.join(cannot)}`. "
            "Write it as a function in `kobo_api/mcp/tools` instead."
        )

    # Each argument, with the name the route takes it under and what FastAPI
    # read about it. An argument that is not required may be left out or
    # sent as null: the route's own default then applies.
    plain = [
        ("agent" if of_an_agent and field.name == "name" else field.name, field.name, field.field_info)
        for field in (*reading.path_params, *reading.query_params)
    ]
    body_param = reading.body_params[0].name if reading.body_params else None
    body_model = reading.body_params[0].field_info.annotation if reading.body_params else None
    in_body = [(info.alias or name, info) for name, info in (body_model.model_fields.items() if body_model else ())]

    parameters = [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context)]
    for argument, info in [(argument, info) for argument, _, info in plain] + in_body:
        required = info.is_required()
        parameters.append(
            inspect.Parameter(
                argument,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=info.annotation if required else info.annotation | None,
                default=inspect.Parameter.empty if required else None,
            )
        )
    taken = [parameter.name for parameter in parameters]
    if len(set(taken)) != len(taken):
        raise OfferError(f"{offer.name}: the route and its body both take an argument of the same name")

    async def run(ctx: Any, **arguments: Any) -> Any:
        email = identity.caller(ctx)
        given = {name: value for name, value in arguments.items() if value is not None}
        call: dict[str, Any] = {theirs: given[ours] for ours, theirs, _ in plain if ours in given}
        if body_model is not None:
            try:
                call[body_param] = body_model(**{name: given[name] for name, _ in in_body if name in given})
            except (TypeError, ValidationError) as exc:
                raise ToolError(_bad_request(exc)) from exc
        if reading.request_param_name:
            call[reading.request_param_name] = authz.room_request(app, email)
        after = BackgroundTasks() if reading.background_tasks_param_name else None
        if after is not None:
            call[reading.background_tasks_param_name] = after
        session = app.state.session_factory()
        try:
            if session_param:
                call[session_param] = session
            answer = await _off_loop(endpoint, **call)
        finally:
            session.close()
        if after is not None:
            # The route has answered, its change is made and its session is
            # closed, which is when a page's request runs this work too: it
            # can be slow (a commit to an agent's repository), and a database
            # session is never held across that. What it left for afterwards
            # failing is logged, as it is for a page, and the answer stands.
            try:
                await after()
            except Exception:
                log.exception("%s: the work its route left for after the answer failed", offer.name)
        if not isinstance(answer, Response):
            body = answer
        elif refusal is Refusal.HIDES_AGENT:
            body = _agent_route_result(answer)
        elif refusal is Refusal.AFTER_VISIBILITY:
            body = _room_route_result(answer, arguments["agent"])
        else:
            body = _create_result(answer)
        return {"agent": arguments["agent"], **body} if of_an_agent else body

    run.__name__ = run.__qualname__ = offer.name
    annotations = {**{parameter.name: parameter.annotation for parameter in parameters}, "return": dict}
    run.__signature__ = inspect.Signature(parameters, return_annotation=dict)  # type: ignore[attr-defined]
    run.__annotations__ = annotations
    recorded = audited(offer.name)(run)
    # The SDK finds the `ctx` argument by the annotations of the function it
    # is handed, which is this one. `functools.wraps` passes annotations on
    # as `__annotations__` up to Python 3.13 and as `__annotate__` from 3.14,
    # and a function whose annotations were assigned has no `__annotate__`.
    # Written here too, they are the same on every Python.
    recorded.__annotations__ = dict(annotations)
    return recorded


def _is_model(field: Any) -> bool:
    annotation = field.field_info.annotation
    return inspect.isclass(annotation) and issubclass(annotation, BaseModel)


# The registry each server was built with, for `kobo_api.mcp.coverage` and
# the tests, which read the operations as well as the tools.
_PUBLISHED: weakref.WeakKeyDictionary[FastMCP, Registry] = weakref.WeakKeyDictionary()


def install(mcp: FastMCP, app: Any) -> Registry:
    """Declare every operation of `app`'s room and put its tools on `mcp`."""
    # Imported here: both modules import this one for `Gate`.
    from kobo_api.mcp.tools import read, write

    registry = Registry(app)
    read.register(registry, app)
    write.register(registry, app)
    registry.collect()
    registry.publish(mcp)
    return registry


def operations_of(mcp: FastMCP) -> Registry:
    """The operations `mcp` was built with."""
    return _PUBLISHED[mcp]
