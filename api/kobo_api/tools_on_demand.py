"""Tools opened on demand: a service's tools are sent only when a task needs them.

An agent with access to several services is allowed dozens of tools through
the tool gateway, and its runtime used to send the model every definition on
every call, whether the task needed one or not. From daedalus 0.19.0 a
bundle can say otherwise. Past `tools.defer_over` gateway tools the model is
sent the agent's own tools and one built-in, `tools.open`, and a service's
definitions only once that service is opened. A service is the prefix of a
tool's name (`metrics-mcp` for `metrics-mcp.search`). Three keys do it, and
the room writes all three:

- `tools.defer_over`: the count, `DEFER_OVER` for every agent.
- `tools.services`: one line per service saying what it is for, which the
  model and the router read. The room writes a line for each service the
  bundle's own allow list reaches through the gateway, and none for a
  service the agent cannot reach (`lines`, `apply`).
- `model.helper`: the model that opens the services a message needs before
  the first model call, so the agent's own model does not spend a step on
  it. It is the agent's helper model, in the words its bundle already uses:
  the room copies the bundle's `memory.filter_model`, which
  `kobo_api.helper_model` wrote there, the key already widened for it. An
  agent with no helper has no `model.helper`, and opens services itself.

Who gets them: an agent whose bundle the room writes, built on a runtime at
or past `MIN_RUNTIME`, with the switch on its Harness tab on
(`Agent.tools_on_demand`, on for every agent until its owner turns it off).
The first runtime with the keys is 0.19.0; the room asks for 0.19.1, which
stops a model opening again a service the router had just opened. Only the
runtime's own engine reads the keys. The room builds every agent on it, so
the one way onto another is an owner's `DAEDALUS_ENGINE` variable, which the
room reads off the agent's files when it has them in hand: such an agent
gets none of the keys (`OFF_ENGINE`).

With the switch off, or on an older runtime, none of the three is in the
bundle. `model.helper` is taken out only where the room put it there:
`Agent.tools_on_demand_written` records the keys as the room last wrote
them, the helper among them, and a `model.helper` that is neither the one
on record nor the bundle's own `memory.filter_model` is somebody else's,
left alone both ways (`foreign`).

One commit, one restart. Every writer that already has the agent's files in
hand for a change that moves these keys carries them in its own commit, as
a `Rider` called inside that writer's lock (the lock is not re-entrant, so
nothing here takes it then):

- an access change, with the allow list (`gateway_lane.sync_allow`);
- a helper model change (`helper_model.commit_helper`);
- a runtime move, onto a runtime that reads the keys or off one
  (`runtime.commit_runtime_image`);
- a model change through the model gateway, which rewrites the model stanza
  (`model_providers.commit_gateway_model`);
- birth (`born`).

The switch is a commit of its own (`set_agent`), and so is the pass
(`sync`): it runs when the room's worker starts and every night with the
passes beside it, and brings in line an agent that got out of step some
other way, which on the day this ships is every agent already on a runtime
new enough. The record is what lets the pass clone only where something
moved. A record a caller never committed costs the next pass one clone and
no restart.
"""

from __future__ import annotations

import json
import logging
import tempfile
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from kobo_api import (
    admin_store,
    audit,
    delivery,
    gateway_lane,
    helper_model,
    mcp_vendors,
    room_models,
)
from kobo_api.agent_ask import writes_bundle
from kobo_api.agent_memory import known_at_least
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import (
    KEEP_HELPER,
    MEMORY_HELPER,
    MODEL_HELPER,
    update_agent_yaml_on_demand,
)
from kobo_api.config import Config
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

# Past this many gateway tools a service's definitions wait to be opened.
DEFER_OVER = 10
# The first runtime release the room writes the keys for.
MIN_RUNTIME = (0, 19, 1)
MIN_RUNTIME_LABEL = ".".join(str(part) for part in MIN_RUNTIME)

# Why an agent's tools are not opened on demand, whatever its switch says.
OFF_OWN_CODE = "own_code"  # the room does not write this agent's bundle
OFF_RUNTIME = "runtime"  # its runtime is older than MIN_RUNTIME, or not a version the room can read
OFF_ENGINE = "engine"  # its owner runs it on another engine, which lists its own tools

# The variable that picks the runtime's engine, and the engine that reads the keys.
ENGINE_ENV = "DAEDALUS_ENGINE"
ENGINE = "litellm"

OWN_CODE = "This agent runs its own code, so the room does not set how its tools are sent."
RUNTIME_TOO_OLD = f"Update this agent's runtime to {MIN_RUNTIME_LABEL} or later first."

ON_COMMIT = "kobo: tools are opened on demand"
OFF_COMMIT = "kobo: every tool is sent with every request"

# What each service is for, in one line the agent's model and its router
# read. One table for the kinds of connection the room knows by name, in the
# words the Integrations page uses for them. `SERVICE_LINES` goes by the
# service itself, for a vendor an agent may reach as two services that do
# different work; `VENDOR_LINES` by the vendor, for every other service of
# it. A listed MCP vendor's line is its own summary (`kobo_api.mcp_vendors`),
# a server connected by its address is described from its row, and a handler
# of a vendor not listed here, or one of several handlers of one vendor,
# says what its own card says (`lines`).
SERVICE_LINES: dict[str, str] = {
    "github-mcp": "GitHub, reading. Code, issues, pull requests and workflow runs.",
    "github-mcp-write": "GitHub, changes. Branches, commits, file edits, comments, reviews and new pull requests.",
    "github-write": "GitHub, signed writes. Comments, reviews and new pull requests under the agent's name.",
    "jira-write": "Jira, signed writes. New issues and comments under the agent's name.",
    "datadog": "Datadog, a short list. Search monitors, read one monitor, query a metric, list events.",
}
VENDOR_LINES: dict[str, str] = {
    "amplitude": "Amplitude. Product analytics: charts, dashboards and queries.",
    "atlassian": "Atlassian. Jira issues and Confluence pages.",
    "aws": "AWS. The accounts this agent may read: resources, settings and logs.",
    "azure": "Azure. The subscriptions this agent may read: resources and settings.",
    "datadog": "Datadog. Monitors, dashboards, logs, metrics and traces.",
    "fastly": "Fastly. Services, TLS, traffic and purges by surrogate key.",
    "gcp": "Google Cloud. The projects this agent may read: resources, settings and logs.",
    "github": "GitHub. Code, issues and pull requests.",
    "gworkspace": "Google Workspace. Drive, Docs, Sheets and Slides shared with this agent.",
    "okta": "Okta. People, groups and app assignments.",
    "wiz": "Wiz. Security issues, vulnerabilities, inventory and cost.",
}
# How many of a connected server's tools its line names.
SERVER_TOOLS_NAMED = 5
# The longest line the room writes: it is in every request the agent sends.
LINE_MAX = 200


class Refused(ValueError):
    """A change the room cannot carry out for this agent as things stand."""


# --- who gets the keys ---------------------------------------------------------


def off_for(agent: Agent, *, runtime_image: str | None = None) -> str | None:
    """Why the room writes none of the keys for `agent` whatever its switch
    says, or None. `runtime_image` stands in for the runtime it is built on
    where the caller is about to move it."""
    if not writes_bundle(agent):
        return OFF_OWN_CODE
    if not known_at_least(runtime_image or agent.built_runtime_image, MIN_RUNTIME):
        return OFF_RUNTIME
    return None


def wanted(agent: Agent, *, runtime_image: str | None = None) -> bool:
    """Whether `agent`'s bundle should carry the keys: nothing holds them
    off and its switch is on (a row from before the switch reads as on)."""
    return off_for(agent, runtime_image=runtime_image) is None and agent.tools_on_demand is not False


# --- the record ----------------------------------------------------------------


def written(agent: Agent) -> dict[str, Any] | None:
    """What the room last wrote into `agent`'s bundle, as the row keeps it:
    `{"over", "services", "helper"}` (and `foreign` true where the bundle's
    `model.helper` is not the room's), `{"off": "engine"}` for an agent the
    room found on another engine and wrote nothing for, None for nothing."""
    try:
        kept = json.loads(agent.tools_on_demand_written or "null")
    except ValueError:
        return None
    return kept if isinstance(kept, dict) else None


def record(kept: dict[str, Any] | None) -> str | None:
    """`kept` as `Agent.tools_on_demand_written` holds it."""
    return None if kept is None else json.dumps(kept, sort_keys=True)


def carries(kept: dict[str, Any] | None) -> bool:
    """Whether the record says the bundle carries the keys."""
    return kept is not None and "over" in kept


# --- the service lines ---------------------------------------------------------


def service_of(pattern: str) -> str | None:
    """The service an allow pattern opens tools of: the name before its
    first dot (`metrics-mcp` for `metrics-mcp.*`), as the runtime reads a
    tool's name. None for a pattern that names no one service."""
    service, dot, tool = str(pattern).partition(".")
    return service if dot and tool and service and not any(mark in service for mark in "*?[") else None


def _one_line(said: str) -> str:
    said = " ".join(said.split())
    return said if len(said) <= LINE_MAX else f"{said[:LINE_MAX - 3].rstrip()}..."


def _server_line(row: Any) -> str:
    """The line for an MCP server an admin connected: a listed vendor's own
    summary, else the name the admin gave it and the first tools it lists."""
    spec = row.spec if isinstance(row.spec, dict) else {}
    listed = spec.get(mcp_vendors.IDENTITY_KEY)
    if listed:
        try:
            vendor = mcp_vendors.get(str(listed))
            return f"{vendor.name}. {vendor.summary}"
        except mcp_vendors.UnknownVendor:
            pass
    tools = spec.get("tools") if isinstance(spec.get("tools"), dict) else {}
    names = [str(tool) for kind in ("read", "write") for tool in tools.get(kind) or []][:SERVER_TOOLS_NAMED]
    if names:
        return f"{row.name}. An MCP server this room connects to, with tools such as {', '.join(names)}."
    return f"{row.name}. An MCP server this room connects to."


def lines(session: Session | None, lanes: gateway_lane.Lanes) -> dict[str, str]:
    """One line for every service the room could put on an agent's allow
    list, by service: an agent's bundle gets the lines of the services its
    own allow list names and no others (`apply`). A connected MCP server
    says what its row says; a service or a vendor the room has a line for
    says that, except that one of several handlers of one vendor says what
    its own card says, so the lines tell them apart; any other handler says
    what its card says, or its vendor's name alone."""
    servers = {value: connection for kind, value, connection in lanes.servers if kind == "allow"}
    rows = {row.id: row for row in admin_store.list_integrations(session)} if servers and session is not None else {}
    cards = {card.name: card for card in lanes.cards}
    # A vendor served by several handlers: its one line would not tell them apart.
    handlers = Counter(card.vendor for card in lanes.cards if not card.own_code)
    out: dict[str, str] = {}
    for pattern, vendor in lanes.allow_vendor.items():
        service = service_of(pattern)
        if service is None or pattern in gateway_lane.RETIRED_ALLOW:
            continue
        if pattern in servers:
            row = rows.get(servers[pattern])
            said = _server_line(row) if row is not None else f"{servers[pattern]}. An MCP server this room connects to."
        else:
            # A second Amplitude region is a vendor of its own name (`amplitude-eu`).
            region = vendor[len(gateway_lane.AMPLITUDE_VENDOR) + 1:] if vendor.startswith(f"{gateway_lane.AMPLITUDE_VENDOR}-") else ""
            card = cards.get(service)
            own = card.description if card is not None and card.description and card.description != service else None
            said = (
                SERVICE_LINES.get(service)
                or (f"{VENDOR_LINES[gateway_lane.AMPLITUDE_VENDOR]} The {region.upper()} data region." if region else None)
                or (own if handlers[vendor] > 1 else None)
                or VENDOR_LINES.get(vendor)
                or own
                or f"{vendor or service} tools."
            )
        out[service] = _one_line(said)
    return out


# --- writing the keys ----------------------------------------------------------


@dataclass(frozen=True)
class Want:
    """What one agent's bundle should carry: whether the keys are in it
    (`on`), the room's line for every service it could reach (`lines`), and
    the `model.helper` the room wrote before (`ours`), which is the only one
    it ever takes out."""

    on: bool
    lines: Mapping[str, str] = field(default_factory=dict)
    ours: str | None = None


@dataclass(frozen=True)
class Outcome:
    """What `apply` did: whether the file changed (after a commit, whether
    anything was pushed), and what the row keeps of it (`written`)."""

    changed: bool
    kept: dict[str, Any] | None


def want_for(
    session: Session, clients: Any, agent: Agent, *, lanes: gateway_lane.Lanes | None = None,
    runtime_image: str | None = None,
) -> Want:
    """What `agent`'s bundle should carry as things stand. `lanes` is the
    caller's when it has read them; `runtime_image` stands in for the
    runtime the agent is about to move onto. The gateway is asked for its
    handlers at most once a minute (`gateway_lane.current`), and only for an
    agent whose keys are on."""
    on = wanted(agent, runtime_image=runtime_image)
    table = lines(session, lanes if lanes is not None else gateway_lane.current(session, clients)) if on else {}
    return Want(on=on, lines=table, ours=(written(agent) or {}).get("helper"))


def _engine(repo_dir: Path) -> str | None:
    """The engine an owner set for the agent whose files are at `repo_dir`,
    or None: no such variable, or no deploy file to read it from."""
    try:
        data = yaml.safe_load((repo_dir / "gojira.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return None
    env = data.get("env") if isinstance(data, dict) else None
    value = env.get(ENGINE_ENV) if isinstance(env, dict) else None
    return str(value).strip().lower() or None if value is not None else None


def apply(bundle_dir: Path, want: Want) -> Outcome:
    """Bring the bundle at `bundle_dir` in line with `want`, in place, with
    no lock and no push: the caller has the agent's files in hand and
    commits them. The service lines are read off the bundle's own allow
    list as it stands now, so a caller that changes the list calls this
    after. `model.helper` becomes the bundle's own `memory.filter_model`.
    Raises `ClientError` when keys are to be written and the file cannot
    take them; taking them out of a file that has none is no change."""
    try:
        data = yaml.safe_load((bundle_dir / "agent.yaml").read_text())
    except (OSError, yaml.YAMLError):
        data = None
    data = data if isinstance(data, dict) else {}
    tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    memory = data.get("memory") if isinstance(data.get("memory"), dict) else {}
    there = model.get(MODEL_HELPER)
    other_engine = want.on and _engine(bundle_dir.parent) not in (None, ENGINE)
    if not want.on or other_engine:
        changed = update_agent_yaml_on_demand(
            bundle_dir, defer_over=None, helper=None if there is not None and there == want.ours else KEEP_HELPER,
        )
        return Outcome(changed, {"off": OFF_ENGINE} if other_engine else None)
    services = {
        service: want.lines[service]
        for service in dict.fromkeys(service_of(pattern) for pattern in tools.get("allow") or [])
        if service is not None and service in want.lines
    }
    mirrored = memory.get(MEMORY_HELPER)
    mirrored = mirrored if isinstance(mirrored, str) and mirrored.strip() else None
    foreign = there is not None and there != want.ours and there != mirrored
    changed = update_agent_yaml_on_demand(
        bundle_dir, defer_over=DEFER_OVER, services=services, helper=KEEP_HELPER if foreign else mirrored,
    )
    kept: dict[str, Any] = {"over": DEFER_OVER, "services": dict(sorted(services.items())), "helper": None if foreign else mirrored}
    if foreign:
        kept["foreign"] = True
    return Outcome(changed, kept)


class Rider:
    """One agent's keys, for a writer that has the agent's files in hand
    for a change of its own: called with the bundle's folder inside that
    writer's lock, after the writer's own edits, it brings the keys in line
    in the same commit (`apply`) and answers whether the file changed.
    `keep` puts what was written on the agent's row once the commit has
    landed. What the bundle should carry is settled when the rider is made,
    so nothing slow happens inside the lock, and a rider never fails the
    change it rides."""

    def __init__(self, want: Want):
        self.want = want
        self.outcome: Outcome | None = None

    def __call__(self, bundle_dir: Path) -> bool:
        # A bundle the keys cannot be written into costs the writer's own
        # change nothing: the file is left as the writer made it (the editor
        # writes whole or not at all), and the pass comes back to it.
        try:
            self.outcome = apply(bundle_dir, self.want)
        except ClientError as exc:
            log.warning("tools on demand: keys not written with another change (%s)", exc)
            return False
        return self.outcome.changed

    def keep(self, agent: Agent) -> None:
        if self.outcome is not None:
            agent.tools_on_demand_written = record(self.outcome.kept)


def rider(
    session: Session, clients: Any, agent: Agent, *, lanes: gateway_lane.Lanes | None = None,
    runtime_image: str | None = None,
) -> Rider | None:
    """The `Rider` for `agent`, or None for an agent whose bundle the room
    does not write. Never raises: a rider that cannot be made costs the
    caller's own change nothing, and the pass writes the keys later."""
    if not writes_bundle(agent):
        return None
    try:
        return Rider(want_for(session, clients, agent, lanes=lanes, runtime_image=runtime_image))
    except Exception:
        log.exception("tools on demand: could not say what agent %s's bundle should carry", agent.name)
        return None


def born(bundle_dir: Path, agent: Agent, runtime_image: str | None) -> str | None:
    """Write the keys into a just-composed bundle, after its helper model
    (`kobo_api.helper_model.born_with`), and answer the record for its row.
    A new agent reaches no service yet, so it is born with the count and
    its helper and gets its service lines with its first access."""
    try:
        return record(apply(bundle_dir, Want(on=wanted(agent, runtime_image=runtime_image))).kept)
    except ClientError as exc:  # the birth goes on, and the pass writes the keys
        log.warning("tools on demand: not written into agent %s's first bundle (%s)", agent.name, exc)
        return None


def commit(github: GitHubClient, repo: str, want: Want) -> Outcome:
    """Clone `repo`, bring its bundle in line with `want`, commit and push.
    `changed` in the answer is whether anything was pushed (the agent
    restarts once with it). Raises `ClientError` on any GitHub, agent.yaml
    or delivery failure."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        outcome = apply(workdir / "bundle", want)
        return replace(outcome, changed=delivery.push(github, workdir, ON_COMMIT if carries(outcome.kept) else OFF_COMMIT))


# --- the switch ----------------------------------------------------------------


def agent_view(agent: Agent) -> dict[str, Any]:
    """The Harness tab's Tools on demand row: the switch (`on`), why it is
    held whatever it says (`off`: the agent runs its own code, its runtime
    is older than `min_runtime`, or its owner runs it on another engine),
    and whether the agent's files carry what the switch says (`in_force`,
    None while it is held: false means it restarts with it on the next
    pass)."""
    off = off_for(agent)
    kept = written(agent)
    on = agent.tools_on_demand is not False
    if off is None and on and kept is not None and kept.get("off") == OFF_ENGINE:
        off = OFF_ENGINE
    return {
        "on": on, "off": off, "min_runtime": MIN_RUNTIME_LABEL,
        "in_force": None if off is not None else carries(kept) == on,
    }


def set_agent(session: Session, clients: Any, agent: Agent, on: bool, *, request: Any = None) -> bool:
    """Turn `agent`'s tools on demand on or off: its files first, one commit
    and one restart, then the row and its audit event, uncommitted. Answers
    whether the agent restarts with it; asking for what the row and the
    files already say pushes nothing and records nothing. Raises `Refused`
    for an agent that runs its own code or whose runtime is too old, and
    `ClientError` when its files could not be written (the caller rolls
    back, and nothing is kept)."""
    off = off_for(agent)
    if off is not None:
        raise Refused(OWN_CODE if off == OFF_OWN_CODE else RUNTIME_TOO_OLD)
    before = agent.tools_on_demand is not False
    agent.tools_on_demand = on
    outcome = commit(clients.github, agent.repo_full_name, want_for(session, clients, agent))
    agent.tools_on_demand_written = record(outcome.kept)
    if before == on and not outcome.changed:
        return False
    audit.record(
        session, request=request, action="agent.tools_on_demand", target_kind="agent", target_id=agent.name,
        agent_name=agent.name, detail={"on": on, "previous": before, "services": sorted((outcome.kept or {}).get("services") or {})},
        summary=(
            f"{audit.who(request)} turned on tools on demand for agent {agent.name}"
            if on else f"{audit.who(request)} turned off tools on demand for agent {agent.name}"
        ),
    )
    session.flush()
    return outcome.changed


# --- the pass ------------------------------------------------------------------


def _helper_forms(session: Session, config: Config, agent: Agent) -> set[str | None]:
    """How `agent`'s bundle may name its helper model: not at all for an
    agent with none, else as the model gateway names it or by its catalogue
    id (`helper_model.bundle_id`, whichever way the agent calls its model)."""
    if not agent.helper_model:
        return {None}
    known = room_models.all_entries(session)
    return {helper_model.bundle_id(config, known, agent.helper_model, direct=direct) for direct in (False, True)}


def out_of_step(
    session: Session, config: Config, clients: Any, *, only: str | None = None,
) -> list[tuple[Agent, Want]]:
    """The ready agents whose record does not say what their bundle should
    carry, each with what it should: the keys missing or left behind, a
    service line the room now words differently, a helper that moved. An
    agent found on another engine is looked at again, which costs a clone
    and no restart while nothing changed. The gateway's handlers are read
    once for the pass, and only when some agent's keys are on."""
    query = session.query(Agent).filter(Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None))
    if only is not None:
        query = query.filter(Agent.name == only)
    table: dict[str, str] | None = None
    out: list[tuple[Agent, Want]] = []
    for agent in query.order_by(Agent.name).all():
        if not writes_bundle(agent):
            continue
        kept = written(agent)
        on = wanted(agent)
        if not on:
            if carries(kept):
                out.append((agent, Want(on=False, ours=kept.get("helper"))))
            continue
        if table is None:
            table = lines(session, gateway_lane.current(session, clients))
        in_step = (
            carries(kept)
            and kept.get("over") == DEFER_OVER
            # each line it carries is still the room's line for that service
            and all(table.get(service) == line for service, line in (kept.get("services") or {}).items())
            # and its helper is the agent's helper, unless somebody else wrote one
            and (kept.get("foreign") or kept.get("helper") in _helper_forms(session, config, agent))
        )
        if not in_step:
            out.append((agent, Want(on=True, lines=table, ours=(kept or {}).get("helper"))))
    return out


def sync(session: Session, config: Config, clients: Any, *, only: str | None = None) -> dict:
    """Bring every ready agent's bundle in line with its switch, its
    runtime, its access and its helper model: one commit and one restart
    for each agent whose files had to change, none for the rest. Each agent
    is its own commit to the database, and nothing is raised past a single
    agent."""
    out = {"written": 0, "failed": 0}
    for agent, want in out_of_step(session, config, clients, only=only):
        name, carried = agent.name, carries(written(agent))
        try:
            outcome = commit(clients.github, agent.repo_full_name, want)
            agent.tools_on_demand_written = record(outcome.kept)
            if outcome.changed:
                audit.record(
                    session, action="agent.tools_on_demand", target_kind="agent", target_id=name, agent_name=name,
                    actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                    summary=(
                        f"The room turned off tools on demand for agent {name}" if not carries(outcome.kept)
                        else f"The room wrote again what agent {name}'s services are for" if carried
                        else f"The room turned on tools on demand for agent {name}"
                    ),
                    detail={"on": carries(outcome.kept), "services": sorted((outcome.kept or {}).get("services") or {})},
                )
                out["written"] += 1
            session.commit()
        except ClientError as exc:
            session.rollback()
            out["failed"] += 1
            log.warning("could not write agent %s's tools on demand (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"] += 1
            log.exception("could not write agent %s's tools on demand", name)
    return out
