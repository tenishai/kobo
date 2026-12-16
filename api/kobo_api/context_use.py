"""How much of its model's limit an agent's long task may fill.

On a long task an agent sends its model everything it has gathered so far on
every step, and what its tools answered is most of that. Nothing bounded it:
a task that read enough grew until the model refused the call, and the
person saw the model's raw refusal. The runtime has two bounds for this, and
the room now writes both into every bundle it writes:

- **Trim** (`tools.compact.at_tokens`). A model call whose prompt reaches
  this many tokens has its oldest tool results cut to a line each before the
  next call, so the task carries on with less to send. This is the number an
  admin sets, as a percent of the model's limit: one for the room
  (`DEFAULT_PERCENT` until somebody saves another) and an agent's own where
  an admin set one, like the monthly spend limit beside it.
- **Stop** (`tools.context_tokens`). A call that still reaches
  `STOP_PERCENT` of the model's limit ends the task with the agent's best
  answer from what it has, in place of the model's refusal. Not a setting.

Both are counts of tokens, so the room has to know the model's limit. It
asks the model gateway, which reports one for the models its price list
knows, and an admin can type one in for a model it does not know (a
self-hosted one). A model with no known limit gets neither bound, and the
panel says so on every agent that runs it.

The numbers live in the agent's bundle, so a change is a commit and one
restart for each agent it reaches (`sync`). The room writes them at birth,
with a change of model, after a save in the panel, and in the nightly pass
for an agent that got out of step some other way. `Agent.context_written`
is what the room last wrote, so the pass clones only where something moved.
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from kobo_api import admin_store, audit, delivery, room_models
from kobo_api.agent_ask import writes_bundle
from kobo_api.agent_memory import known_at_least
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import update_agent_yaml_context
from kobo_api.config import Config, ModelChoice
from kobo_api.model_providers import gateway_model_for, gateway_on
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

SETTING_KEY = "context.use"
# Where trimming starts, as a percent of the model's limit: what every agent
# follows until an admin saves another, and the bounds the panel takes.
DEFAULT_PERCENT = 65
LOWEST, HIGHEST = 30, 80
# Where the task stops with a best answer. Above HIGHEST, and short of the
# whole limit: the stop is read off a call that already went out, and the
# step after it sends that call's tool results on top.
STOP_PERCENT = 90
# The first runtime release that trims.
MIN_RUNTIME = (0, 12, 0)
# The bounds on a model limit an admin types in, in tokens.
SMALLEST_SIZE, LARGEST_SIZE = 4_000, 20_000_000

# Why an agent has no bounds.
OFF_OWN_CODE = "own_code"  # the room does not write this agent's bundle
OFF_RUNTIME = "runtime"  # its runtime is older than MIN_RUNTIME, or not a version the room can read
OFF_SIZE = "size"  # nobody knows its model's limit
OFF_UNREAD = "unread"  # the model gateway did not answer, so the room cannot say; nothing is changed

SOURCE_GATEWAY = "gateway"
SOURCE_TYPED = "typed"


class BadSetting(ValueError):
    pass


def checked(percent: Any) -> int:
    if isinstance(percent, bool) or not isinstance(percent, int) or not LOWEST <= percent <= HIGHEST:
        raise BadSetting(f"long tasks are trimmed at between {LOWEST}% and {HIGHEST}% of the model's limit")
    return percent


def checked_size(size: Any) -> int:
    if isinstance(size, bool) or not isinstance(size, int) or not SMALLEST_SIZE <= size <= LARGEST_SIZE:
        raise BadSetting(f"a model's limit is between {SMALLEST_SIZE:,} and {LARGEST_SIZE:,} tokens")
    return size


def _setting(session: Session) -> dict[str, Any]:
    return admin_store.get_setting(session, SETTING_KEY) or {}


def room_percent(session: Session) -> int:
    value = _setting(session).get("percent")
    return value if isinstance(value, int) and LOWEST <= value <= HIGHEST else DEFAULT_PERCENT


def typed_sizes(session: Session) -> dict[str, int]:
    """The model limits an admin typed in, by catalogue id."""
    sizes = _setting(session).get("sizes") or {}
    return {str(model): int(size) for model, size in sizes.items() if isinstance(size, int) and size > 0}


def percent_for(agent: Agent, room: int) -> int:
    """The percent that applies to `agent`: its own when an admin set one,
    else the room's."""
    return agent.context_percent if agent.context_percent_custom and agent.context_percent else room


def reported_sizes(models: list[dict]) -> dict[str, int]:
    """Each model's limit as the model gateway reports it, by the name
    agents ask the gateway for. The smallest where two deployments share a
    name: a call may land on either."""
    out: dict[str, int] = {}
    for entry in models:
        name = str(entry.get("model_name") or "")
        size = (entry.get("model_info") or {}).get("max_input_tokens")
        if not name or isinstance(size, bool) or not isinstance(size, int | float) or size <= 0:
            continue
        out[name] = min(int(size), out.get(name, int(size)))
    return out


@dataclass(frozen=True)
class Sizes:
    """What the room knows of each model's limit, in tokens. `reported` is
    None when the room has a model gateway and it did not answer: a model
    with no typed-in limit is then unread, not unknown."""

    typed: dict[str, int]
    reported: dict[str, int] | None
    known: list[ModelChoice]

    def of(self, model_id: str | None) -> tuple[int | None, str | None]:
        """`model_id`'s limit and where it came from. A typed-in limit wins."""
        if not model_id:
            return None, None
        if model_id in self.typed:
            return self.typed[model_id], SOURCE_TYPED
        size = (self.reported or {}).get(gateway_model_for(self.known, model_id))
        return (size, SOURCE_GATEWAY) if size else (None, None)

    def label(self, model_id: str) -> str:
        return next((entry.label for entry in self.known if entry.id == model_id), model_id)


def read_sizes(session: Session, config: Config, clients: Any) -> Sizes:
    """The limits the room can know right now: what an admin typed in, and
    one question to the model gateway where the room has one."""
    reported: dict[str, int] | None = {}
    gateway = getattr(clients, "models_gateway", None) if clients is not None else None
    if gateway is not None and gateway_on(config):
        try:
            reported = reported_sizes(gateway.list_models())
        except ClientError as exc:
            log.warning("could not read model limits from the model gateway: %s", exc)
            reported = None
    return Sizes(typed=typed_sizes(session), reported=reported, known=room_models.all_entries(session))


def limits(size: int, percent: int) -> tuple[int, int]:
    """`(trim at, stop at)` in tokens for a model of `size`."""
    return size * percent // 100, size * STOP_PERCENT // 100


def record(pair: tuple[int, int] | None) -> str | None:
    """A pair as `Agent.context_written` holds it."""
    return None if pair is None else f"{pair[0]}:{pair[1]}"


def written(agent: Agent) -> tuple[int, int] | None:
    """What the room last wrote into `agent`'s bundle."""
    trim_at, _, stop_at = (agent.context_written or "").partition(":")
    return (int(trim_at), int(stop_at)) if trim_at.isdigit() and stop_at.isdigit() else None


@dataclass(frozen=True)
class Plan:
    """What `agent`'s bundle should carry: a pair, or none and why."""

    limits: tuple[int, int] | None
    off: str | None = None
    size: int | None = None
    source: str | None = None


def plan_for(
    agent: Agent, room: int, sizes: Sizes, *, model_id: str | None = None, runtime_image: str | None = None
) -> Plan:
    """The bounds `agent` should carry. `model_id` and `runtime_image` stand
    in for the row's own where the caller is about to change them."""
    if not writes_bundle(agent):
        return Plan(None, OFF_OWN_CODE)
    size, source = sizes.of(model_id or agent.model_id)
    if not known_at_least(runtime_image or agent.built_runtime_image, MIN_RUNTIME):
        return Plan(None, OFF_RUNTIME, size, source)
    if size is None:
        return Plan(None, OFF_UNREAD if sizes.reported is None else OFF_SIZE)
    return Plan(limits(size, percent_for(agent, room)), None, size, source)


def commit_context(github: GitHubClient, repo: str, pair: tuple[int, int] | None) -> bool:
    """Clone `repo`, write the pair into its bundle or take it out, commit
    and push. Returns whether anything was pushed (the agent restarts with
    it). Raises `ClientError` on any GitHub, agent.yaml or delivery failure."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        update_agent_yaml_context(workdir / "bundle", limits=pair)
        return delivery.push(
            github, workdir,
            f"kobo: a long task is trimmed at {pair[0]:,} tokens" if pair else "kobo: a long task is no longer trimmed",
        )


def out_of_step(session: Session, sizes: Sizes, *, only: str | None = None) -> list[tuple[Agent, Plan]]:
    """The ready agents whose bundle does not carry what it should, with
    what it should. An agent the room cannot read a limit for just now is
    left as it is."""
    room = room_percent(session)
    query = session.query(Agent).filter(Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None))
    if only is not None:
        query = query.filter(Agent.name == only)
    out = []
    for agent in query.order_by(Agent.name).all():
        plan = plan_for(agent, room, sizes)
        if plan.off != OFF_UNREAD and plan.limits != written(agent):
            out.append((agent, plan))
    return out


def sync(session: Session, github: GitHubClient, sizes: Sizes, *, only: str | None = None) -> dict:
    """Bring every ready agent's bundle in step with the room's setting, its
    own, and its model's limit: one commit and one restart for each agent
    that is out of step, none for the rest. Each agent is its own commit to
    the database, and nothing is raised past a single agent."""
    out = {"written": 0, "failed": 0}
    for agent, plan in out_of_step(session, sizes, only=only):
        name = agent.name
        try:
            commit_context(github, agent.repo_full_name, plan.limits)
            agent.context_written = record(plan.limits)
            audit.record(
                session, action="agent.context", target_kind="agent", target_id=name, agent_name=name,
                actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                summary=(
                    f"The room set agent {name}'s long tasks to be trimmed at {plan.limits[0]:,} tokens"
                    if plan.limits else f"The room stopped trimming agent {name}'s long tasks"
                ),
                detail={"trim_at": plan.limits[0], "stop_at": plan.limits[1]} if plan.limits else {"off": plan.off},
            )
            session.commit()
            out["written"] += 1
        except ClientError as exc:
            session.rollback()
            out["failed"] += 1
            log.warning("could not write agent %s's long task bounds (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"] += 1
            log.exception("could not write agent %s's long task bounds", name)
    return out


def set_room(session: Session, percent: int, *, actor: str, request: Any = None) -> int:
    """Store the room's percent, uncommitted, with its audit event. Answers
    the event's id."""
    percent = checked(percent)
    before = room_percent(session)
    admin_store.put_setting(session, SETTING_KEY, {**_setting(session), "percent": percent}, actor=actor, recorded=False)
    event = admin_store.record(
        session, actor=actor, action="context_use.set", object_type="context_use", object_id="room",
        before={"percent": before}, after={"percent": percent}, request=request,
    )
    session.flush()
    return event.id


def set_agent(session: Session, agent: Agent, *, custom: bool, percent: int | None, actor: str, request: Any = None) -> int:
    """Store one agent's own percent (`custom`), or put it back on the
    room's, uncommitted, with its audit event. Answers the event's id."""
    percent = checked(percent) if custom else None
    before = {"custom": agent.context_percent_custom, "percent": agent.context_percent}
    agent.context_percent_custom, agent.context_percent = custom, percent
    event = admin_store.record(
        session, actor=actor, action="context_use.set", object_type="context_use", object_id=agent.name,
        before=before, after={"custom": custom, "percent": percent}, request=request,
    )
    session.flush()
    return event.id


def set_size(session: Session, model_id: str, size: int | None, *, actor: str, request: Any = None) -> int:
    """Store a typed-in limit for `model_id`, or take it off (None) so the
    model gateway's own answer applies again. Uncommitted, with its audit
    event. Answers the event's id."""
    size = None if size is None else checked_size(size)
    sizes = typed_sizes(session)
    before = sizes.get(model_id)
    if size is None:
        sizes.pop(model_id, None)
    else:
        sizes[model_id] = size
    admin_store.put_setting(session, SETTING_KEY, {**_setting(session), "sizes": sizes}, actor=actor, recorded=False)
    event = admin_store.record(
        session, actor=actor, action="context_use.set", object_type="model_limit", object_id=model_id,
        before={"size": before}, after={"size": size}, request=request,
    )
    session.flush()
    return event.id


def _line(agent: Agent, room: int, plan: Plan) -> dict[str, Any]:
    """One agent's line: its percent, its model's limit, why it carries
    nothing (`off`), and whether its bundle carries what it should."""
    return {
        "agent": agent.name, "custom": bool(agent.context_percent_custom), "percent": percent_for(agent, room),
        "model": agent.model_id, "size": plan.size, "off": plan.off,
        "in_force": None if plan.off == OFF_UNREAD or plan.off == OFF_OWN_CODE else plan.limits == written(agent),
    }


def agent_view(session: Session, agent: Agent, sizes: Sizes) -> dict[str, Any]:
    """What the agent's own page shows: its line, the room's percent beside
    it, the bounds a percent may take, and the two counts of tokens it comes
    to on this agent's model (None where it carries nothing)."""
    room = room_percent(session)
    plan = plan_for(agent, room, sizes)
    trim_at, stop_at = plan.limits or (None, None)
    return {
        **_line(agent, room, plan), "room": room, "lowest": LOWEST, "highest": HIGHEST, "stop": STOP_PERCENT,
        "trim_at": trim_at, "stop_at": stop_at,
    }


def view(session: Session, sizes: Sizes) -> dict[str, Any]:
    """What the admin panel's long tasks table shows: the room's percent,
    one line per agent, and the limit of each model an agent runs.
    `in_force` is whether the agent's bundle carries what it should; `off`
    is why it carries nothing."""
    room = room_percent(session)
    lines, models = [], {}
    for agent in session.query(Agent).order_by(Agent.name).all():
        plan = plan_for(agent, room, sizes)
        lines.append(_line(agent, room, plan))
        if agent.model_id and plan.off != OFF_OWN_CODE and agent.model_id not in models:
            size, source = sizes.of(agent.model_id)
            models[agent.model_id] = {
                "id": agent.model_id, "label": sizes.label(agent.model_id), "size": size, "source": source,
            }
    return {
        "room": room, "lowest": LOWEST, "highest": HIGHEST, "stop": STOP_PERCENT,
        "agents": lines, "models": sorted(models.values(), key=lambda m: m["label"].lower()),
        "gateway_answered": sizes.reported is not None,
    }
