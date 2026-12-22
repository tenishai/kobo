"""An agent's helper model: a second, smaller model for its small side tasks.

An agent thinks with its own model. After each reply its runtime also does a
small job on the side, deciding what is worth remembering, and that job does
not need the agent's own model. The runtime lets a bundle name another model
for it (`memory.filter_model`), reached on the same endpoint with the same
key as the agent's own. The room calls that the helper model, because the
one setting is meant to feed every such side task the runtime grows.

Who decides what:

- **An admin** ticks which of the room's offered models may be helper models
  and marks one of them the room's default (`SETTING_KEY`). While any model
  is ticked the room has a default (`room_default`): the first tick is it,
  and unticking it moves it to another ticked model, a recommended one
  first. The Models page marks the ones the room would recommend
  (`recommended`).
- **An agent follows the room's default** until its owner picks for it
  (`Agent.helper_model_custom` False), the way it follows the room's auto
  compact. The room writes its default into the bundle of every agent that
  follows it (`sync`), and writes the new one when an admin changes it.
- **An owner** picks one of the ticked models for an agent, or no helper at
  all (the agent then uses its own model), and that is the agent's own
  value until its owner puts it back on the room's (`set_agent`).

A value is written into the agent's bundle and the agent restarts once with
it. Only an agent whose bundle the room writes, built on a runtime at or
past `MIN_RUNTIME`, has one. The helper is also the model that opens the
services of an agent whose tools are opened on demand: every commit that
writes `memory.filter_model` here names it as `model.helper` too
(`kobo_api.tools_on_demand.Rider`, a copy of the same value).

The runtime calls the helper the way it calls the agent's own model, so how
the room writes one goes by the agent and not by the room (`_calls_directly`,
which is `model_providers.calls_directly`):

- **An agent that calls through the room's model gateway** has the helper
  named as the gateway names it (`openai/<name>`), and the helper is added
  to what the agent's key may call first (`allow_on_key`), so the bundle
  never names a model the key is refused on; where that cannot be done
  nothing is written.
- **An agent that calls its model directly** (every agent of a room with no
  gateway, and in a room with one, an agent made before it that has not had
  its model changed since) has the helper named by its catalogue id, and
  there is no key to widen. The helper has to be served where the agent's
  own model is (`_same_place`); one that is not cannot be its helper, and
  the row and the pass say so. Change model moves such an agent onto the
  gateway, and the same commit names its helper again as the gateway does.

`sync` is the pass that keeps the agents that follow the room in step: one
commit and one restart for each agent whose bundle does not carry the
room's default, none for the rest. It runs after an admin's save, in the
nightly pass (which also runs when the room starts), and the room's default
rides the commit that moves an agent onto a runtime new enough
(`rides_a_move`). So an agent made before the room had a default, and one
whose runtime was too old when it was set, catch up by themselves. An agent
the room cannot write the default for just now (a model gateway that does
not answer, a default that is not available) is left as it is and tried
again on the next pass. One that calls its model directly, where the
default is not served, waits until its owner picks another helper or its
model is changed (`waiting`), and the pass says so each time.

An admin who takes a model off the helper list changes nothing for an agent
that has it as its own value: it keeps it until its owner picks another,
and the Models page says how many do. Hiding the model itself is another
matter in a room with the model gateway, and is refused while an agent uses
it either way (`room_models._refuse_in_use`).
"""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func
from sqlalchemy.orm import Session

from kobo_api import admin_store, audit, delivery, model_names, room_models
from kobo_api.agent_ask import writes_bundle
from kobo_api.agent_memory import known_at_least
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import update_agent_yaml_helper
from kobo_api.config import Config, vertex_location_for
from kobo_api.model_providers import (
    calls_directly,
    catalogue,
    gateway_model_for,
    gateway_on,
    key_alias,
    keyed_agents,
    provider_of,
)
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

SETTING_KEY = "models.helper"
# The first runtime release the room writes a helper model for.
MIN_RUNTIME = (0, 17, 0)
MIN_RUNTIME_LABEL = ".".join(str(part) for part in MIN_RUNTIME)

# Why an agent has no helper model to choose.
OFF_OWN_CODE = "own_code"  # the room does not write this agent's bundle
OFF_RUNTIME = "runtime"  # its runtime is older than MIN_RUNTIME, or not a version the room can read

# The words a model family gives its small, quick member. The room holds no
# price list, so this and the grade an org list may carry are what
# `recommended` goes by.
SMALL_WORDS = frozenset({"haiku", "flash", "lite", "mini", "nano", "small"})
RECOMMENDATION = "Choose a fast, lower-cost model."

NO_GATEWAY = "The room cannot reach its model gateway just now, so the helper model was not changed."
NO_KEY = "The room could not find this agent's key for its models just now, so nothing was changed. Try again."
# A helper that is not served where an agent that calls its model directly
# calls it. `ELSEWHERE` is the owner's refusal, `ELSEWHERE_THEN` what follows
# it in a room with the model gateway (a change of model moves the agent onto
# it), `ELSEWHERE_ROW` the few words on the helper's row of the list, and
# `ROOM_ELSEWHERE` what an agent that follows the room is told, and the pass
# logs, while the room's default is such a helper.
ELSEWHERE = "{label} is not served where this agent's own model is, so it cannot be its helper model."
ELSEWHERE_THEN = "Once this agent's model is changed, it can take any helper model the room offers."
ELSEWHERE_ROW = "Not served where this agent's model is"
ROOM_ELSEWHERE = (
    "The room's helper model, {label}, is not served where this agent's own model is, so this agent has not "
    "taken it. Choose another helper model for it, or change its model."
)
# The agent's files and the model gateway disagree on how it calls its model.
UNSURE = (
    "The room could not tell how this agent calls its model, so its helper model was not changed. "
    "Change this agent's model to put that right."
)
KEY_REFUSED = "The model gateway did not add the helper model to this agent's key, so nothing was changed. Try again."
RUNTIME_TOO_OLD = f"Update this agent's runtime to {MIN_RUNTIME_LABEL} or later first."
OWN_CODE = "This agent runs its own code, so the room does not set its helper model."


class BadChoice(ValueError):
    """A choice that names no helper model the room offers."""


class Refused(ValueError):
    """A choice the room cannot carry out for this agent as things stand."""


def recommended(model_id: str, label: str = "", tier: str | None = None) -> bool:
    """Whether the room would recommend this model as a helper: the org
    list grades it `fast`, or its own id or label carries one of
    `SMALL_WORDS` as a word (Haiku, Flash, Flash Lite, Mini, Nano)."""
    if tier == "fast":
        return True
    words = set(re.split(r"[^a-z0-9]+", f"{room_models.split_id(model_id)[2]} {label}".lower()))
    return bool(words & SMALL_WORDS)


# --- what the room offers ------------------------------------------------------


def offered(session: Session, config: Config, clients: Any) -> list[dict[str, Any]]:
    """The models the room offers right now, as the pickers list them: with
    the model gateway, the catalogue (each with its cloud's tag and whether
    it can be picked); without, the org list, graded models only where any
    is graded, which is what New agent shows."""
    if gateway_on(config):
        rows = admin_store.list_integrations(session)
        gateway = getattr(clients, "models_gateway", None) if clients is not None else None
        return catalogue(room_models.enabled_entries(session, config, rows), rows, gateway)["models"]
    graded = any(m.family and m.tier for m in config.models)
    return [
        {"id": m.id, "label": model_names.shown(m), "family": m.family, "tier": m.tier}
        for m in config.models if not graded or (m.family and m.tier)
    ]


def _setting(session: Session) -> dict[str, Any]:
    return admin_store.get_setting(session, SETTING_KEY) or {}


def allowed_ids(session: Session) -> list[str]:
    return [str(model) for model in _setting(session).get("allowed") or []]


def choices(session: Session, config: Config, clients: Any) -> list[dict[str, Any]]:
    """What an owner picks from: the offered models an admin allows as helpers."""
    allowed = set(allowed_ids(session))
    return [model for model in offered(session, config, clients) if model["id"] in allowed]


def _first_pick(models: list[dict[str, Any]]) -> str | None:
    """The default the room picks by itself among `models`: the first one it
    would recommend, else the first."""
    picks = [m["id"] for m in models if recommended(m["id"], m.get("label") or "", m.get("tier"))]
    return (picks or [m["id"] for m in models] or [None])[0]


def room_default(session: Session, models: list[dict[str, Any]]) -> str | None:
    """The room's default helper among `models` (what `choices` answers): the
    one an admin marked while it is still there, else the one the room picks
    by itself (`_first_pick`). None only when no helper is offered."""
    marked = _setting(session).get("default")
    return marked if marked in {m["id"] for m in models} else _first_pick(models)


def default_id(session: Session, config: Config, clients: Any) -> str | None:
    """The room's default helper: what an agent that follows the room uses."""
    return room_default(session, choices(session, config, clients))


def _label(session: Session, config: Config, model_id: str) -> str:
    known = room_models.known_entries(session, config)
    return next((model_names.shown(entry) for entry in known if entry.id == model_id), model_names.readable(model_id))


def _in_use(session: Session) -> dict[str, int]:
    rows = session.query(Agent.helper_model, func.count(Agent.id)).filter(Agent.helper_model.isnot(None)).group_by(Agent.helper_model)
    return {model: count for model, count in rows}


def _following(session: Session) -> int:
    """How many agents use the room's default: every agent that has a helper
    to choose (`off_for`) and whose owner has not picked."""
    agents = session.query(Agent).filter(Agent.helper_model_custom.is_(False)).all()
    return sum(1 for agent in agents if off_for(agent) is None)


# --- the admin's half ----------------------------------------------------------


def view(session: Session, config: Config, clients: Any) -> dict[str, Any]:
    """The Models page's helper table: every offered model with whether it
    is on the helper list, whether the room recommends it, and how many
    agents use it; then the room's default, how many agents follow it
    (`following`), and the one line of advice. A model that is no longer
    offered and still in use keeps a row, so the count is never hidden."""
    allowed = set(allowed_ids(session))
    used = _in_use(session)
    rows = offered(session, config, clients)
    models = [
        {
            "id": m["id"], "label": m["label"], "provider_tag": m.get("provider_tag"),
            "helper": m["id"] in allowed, "recommended": recommended(m["id"], m["label"], m.get("tier")),
            "agents": used.get(m["id"], 0), "offered": True,
        }
        for m in rows
    ]
    listed = {m["id"] for m in models}
    for model_id in sorted(set(used) - listed):
        models.append({
            "id": model_id, "label": _label(session, config, model_id), "provider_tag": None,
            "helper": False, "recommended": False, "agents": used[model_id], "offered": False,
        })
    return {
        "models": models, "default": room_default(session, [m for m in rows if m["id"] in allowed]),
        "following": _following(session),
        "recommendation": RECOMMENDATION, "min_runtime": MIN_RUNTIME_LABEL,
    }


def set_room(
    session: Session, config: Config, clients: Any, *, allowed: list[str], default: str | None,
    actor: str, request: Any = None,
) -> bool:
    """Store the helper list and the default, uncommitted, with its audit
    event. Answers whether anything changed. The room has a default while
    any model is ticked: with none named (None) it stays the one it was
    while that is still ticked, else the room picks (`_first_pick`). Raises
    `BadChoice` for a model the room does not offer, or a default that is
    not on the list."""
    models = offered(session, config, clients)
    labels = {m["id"]: m["label"] for m in models}
    wanted = [model for model in dict.fromkeys(str(m).strip() for m in allowed) if model]
    for model in wanted:
        if model not in labels:
            raise BadChoice(f"{model!r} is not a model the room offers")
    default = (default or "").strip() or None
    if default is not None and default not in wanted:
        raise BadChoice("the default helper model is one of the models ticked as helpers")
    was = _setting(session).get("default") or None
    if default is None:
        default = was if was in wanted else _first_pick([m for m in models if m["id"] in wanted])
    before = {"allowed": allowed_ids(session), "default": was}
    after = {"allowed": wanted, "default": default}
    if before == after:
        return False
    admin_store.put_setting(session, SETTING_KEY, after, actor=actor, recorded=False)
    named = {model: labels.get(model) or _label(session, config, model) for model in {*before["allowed"], *wanted}}
    admin_store.record(
        session, actor=actor, action="helper_model.set", object_type="helper_model", object_id="room",
        before=before, after={**after, "labels": named}, request=request,
        landed=admin_store.LANDED_APPLIED, landed_detail="kept by the room",
    )
    session.flush()
    return True


# --- the owner's half ----------------------------------------------------------


def off_for(agent: Agent, *, runtime_image: str | None = None) -> str | None:
    """Why `agent` has no helper model to choose, or None when it has."""
    if not writes_bundle(agent):
        return OFF_OWN_CODE
    if not known_at_least(runtime_image or agent.built_runtime_image, MIN_RUNTIME):
        return OFF_RUNTIME
    return None


def agent_view(session: Session, config: Config, clients: Any, agent: Agent) -> dict[str, Any]:
    """The agent page's Helper model row: the helper it uses (`helper`, None
    is its own model), whether that is its owner's own choice (`custom`) or
    the room's, what its owner picks from (`options`, the pickers' own
    shape), the room's `default`, and why it has none to choose (`off`).
    `in_force` false is an agent that follows the room and does not carry
    the room's default yet: it restarts with it on the next pass, unless
    `waiting` says why it cannot take it and what to do. A helper an admin
    has since taken off the list stays among the options, marked
    `withdrawn`, for as long as the agent has it as its own value. A helper
    this agent cannot take (it calls its model directly, and the helper is
    not served there) stays among the options too, `available` false with
    the `reason`."""
    models = choices(session, config, clients)
    options = [dict(model) for model in models]
    default = room_default(session, models)
    current, custom = agent.helper_model, bool(agent.helper_model_custom)
    off = off_for(agent)
    waiting = None
    if off is None and options and _calls_directly(config, clients, agent):
        known = _room_entries(session, config)
        for option in options:
            if option.get("available") is not False and not _same_place(config, agent.model_id, option["id"], known):
                option["available"], option["reason"] = False, ELSEWHERE_ROW
                if not custom and option["id"] == default and current != default:
                    waiting = ROOM_ELSEWHERE.format(label=option["label"])
    if current and custom and current not in {model["id"] for model in options}:
        options.append({"id": current, "label": _label(session, config, current), "withdrawn": True})
    return {
        "helper": current, "helper_label": _label(session, config, current) if current else None,
        "custom": custom, "options": options, "default": default,
        "default_label": next((m["label"] for m in models if m["id"] == default), None),
        "in_force": None if off is not None else custom or current == default,
        "waiting": waiting, "off": off, "min_runtime": MIN_RUNTIME_LABEL,
    }


def _calls_directly(config: Config, clients: Any, agent: Agent) -> bool | None:
    """How `agent` calls its model, which is how the runtime calls its
    helper: True is straight to a provider, False is through the room's
    model gateway, None is a room with the gateway where it could not say
    (`model_providers.calls_directly`, one read of the gateway's keys). A
    pass over many agents reads the keys once itself (`_sorted`)."""
    return calls_directly(config, agent.name, keyed_agents(clients) if gateway_on(config) else None)


def _room_entries(session: Session, config: Config) -> list:
    """The models a room with the model gateway knows, for `_same_place`:
    none in a room with no gateway, where the org list says it all."""
    return room_models.all_entries(session) if gateway_on(config) else []


def bundle_id(config: Config, known: list, model_id: str, *, direct: bool = False) -> str:
    """`model_id` as the runtime calls it, in the form the agent's own model
    is written: through the model gateway, `openai/<the gateway's name for
    it>`; straight to a provider (`direct`, and every agent of a room with
    no gateway), the catalogue id itself."""
    if gateway_on(config) and not direct:
        return f"openai/{gateway_model_for(known, model_id)}"
    return model_id


def _same_place(config: Config, agent_model: str, helper: str, known: list | tuple = ()) -> bool:
    """Straight to a provider, a helper is called where the agent's own
    model is called, so the two must be served from the same place. `known`
    is the room's own models where it has the model gateway
    (`_room_entries`): there the list spans clouds, so the two must be the
    same provider's as well, and a location the room's table holds for a
    model counts before the org list's."""
    if known and provider_of(agent_model) != provider_of(helper):
        return False
    held = {entry.id: entry.location for entry in known if entry.location}

    def place(model: str) -> str:
        return held.get(model) or vertex_location_for(config, model)

    return place(agent_model) == place(helper)


def _elsewhere(config: Config, label: str) -> str:
    """The owner's sentence for a helper served somewhere else than the
    model of an agent that calls it directly."""
    said = ELSEWHERE.format(label=label)
    return f"{said} {ELSEWHERE_THEN}" if gateway_on(config) else said


def checked(
    session: Session, config: Config, clients: Any, agent: Agent, model_id: str, *,
    direct: bool | None, agent_model: str | None = None,
) -> dict[str, Any]:
    """`model_id` as one of the helpers `agent` may take right now, in the
    pickers' own shape. `direct` is how the agent calls its model
    (`_calls_directly`). Raises `BadChoice` for a model that is not on the
    helper list and `Refused` for one that cannot serve this agent."""
    choice = next((m for m in choices(session, config, clients) if m["id"] == model_id), None)
    if choice is None:
        raise BadChoice(f"{model_id!r} is not a helper model this room offers")
    if choice.get("available") is False:
        raise Refused(f"{choice['label']} is not available right now: {choice.get('reason')}")
    if direct is None:
        raise Refused(NO_GATEWAY)
    known = _room_entries(session, config)
    if direct and not _same_place(config, agent_model or agent.model_id, model_id, known):
        raise Refused(_elsewhere(config, choice["label"]))
    return choice


def keeps_after_model_change(config: Config, agent: Agent, model_id: str) -> bool:
    """Whether `agent`'s helper still works once its own model is `model_id`.
    In a room with the model gateway it always does: a change of model puts
    the agent on the gateway, whichever way it called its model before, and
    the same commit names its helper as the gateway does. Straight to a
    provider, the helper has to be served where the new model is."""
    return not agent.helper_model or gateway_on(config) or _same_place(config, model_id, agent.helper_model)


def allow_on_key(clients: Any, agent: Agent, gateway_name: str) -> None:
    """Add the helper to what the agent's key for the model gateway may
    call. The key itself stays, so nothing restarts for this. Raises
    `Refused` with the sentence the owner reads when it cannot be done."""
    gateway = getattr(clients, "models_gateway", None) if clients is not None else None
    if gateway is None:
        raise Refused(NO_GATEWAY)
    try:
        held = gateway.allow_key_model(key_alias(agent.name), gateway_name)
    except ClientError as exc:
        log.warning("could not add a helper model to agent %s's key (%s)", agent.name, type(exc).__name__)
        raise Refused(KEY_REFUSED) from exc
    if not held:
        raise Refused(NO_KEY)


def _through_gateway(bundle_dir: Path) -> bool | None:
    """Whether the bundle's own model is called at an address the bundle
    names, which is how the room writes an agent onto its model gateway.
    None for a bundle the room cannot read."""
    try:
        data = yaml.safe_load((bundle_dir / "agent.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return None
    block = data.get("model") if isinstance(data, dict) else None
    return bool(block.get("api_base")) if isinstance(block, dict) else None


def commit_helper(
    github: GitHubClient, repo: str, model: str | None, *, label: str | None = None, direct: bool | None = None,
    on_demand: Callable[[Path], Any] | None = None,
) -> bool:
    """Clone `repo`, name the helper model in its bundle or take it out,
    commit and push. Returns whether anything was pushed (the agent restarts
    with it); a bundle that already says so pushes nothing. `direct`, in a
    room with the model gateway, is how the room took the agent to call its
    model when it chose the form of `model` (`_calls_directly`): the bundle
    is in hand here, so a bundle that says otherwise raises `Refused` and
    nothing is written, where the helper would have been named in a form the
    agent cannot call. `on_demand` is called with the bundle after the
    helper is written, in the same commit: the helper is also the model that
    opens an agent's services (`kobo_api.tools_on_demand.Rider`). Raises
    `ClientError` on any GitHub, agent.yaml or delivery failure."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        if model is not None and direct is not None and _through_gateway(workdir / "bundle") is direct:
            raise Refused(UNSURE)
        update_agent_yaml_helper(workdir / "bundle", model=model)
        if on_demand is not None:
            on_demand(workdir / "bundle")
        return delivery.push(
            github, workdir,
            f"kobo: helper model is now {label or model}" if model else "kobo: no helper model, it uses its own model",
        )


def _write(
    session: Session, config: Config, clients: Any, agent: Agent, model_id: str | None, *,
    direct: bool | None, label: str | None,
) -> tuple[bool, str | None]:
    """Name `model_id` as `agent`'s helper in its bundle, or take the helper
    out (None), in the form this agent calls a model (`direct`,
    `_calls_directly`): through the room's model gateway the key first, then
    the bundle; straight to a provider the catalogue id, and no key.
    Answers whether anything was pushed and what was written. Raises
    `Refused` or `ClientError` with nothing written."""
    # The helper is also the model that opens the agent's services, so the
    # same commit names it there (imported here: that module imports this one).
    from kobo_api import tools_on_demand

    on_demand = tools_on_demand.rider(session, clients, agent)
    if model_id is None:
        pushed = commit_helper(clients.github, agent.repo_full_name, None, on_demand=on_demand)
        if on_demand is not None:
            on_demand.keep(agent)
        return pushed, None
    if direct is None:
        raise Refused(NO_GATEWAY)
    known = room_models.all_entries(session)
    written = bundle_id(config, known, model_id, direct=direct)
    if not direct:
        allow_on_key(clients, agent, gateway_model_for(known, model_id))
    pushed = commit_helper(
        clients.github, agent.repo_full_name, written, label=label, direct=direct if gateway_on(config) else None,
        on_demand=on_demand,
    )
    if on_demand is not None:
        on_demand.keep(agent)
    return pushed, written


def set_agent(
    session: Session, config: Config, clients: Any, agent: Agent, model_id: str | None, *,
    custom: bool = True, actor: str, request: Any = None,
) -> bool:
    """Give `agent` a helper of its own: `model_id`, or no helper at all
    (None). `custom` false puts it back on the room's default instead
    (`follow_room`). The key first for an agent that calls through the
    room's model gateway, then the bundle (`_write`), then the row and its
    audit event, uncommitted. Answers
    whether the agent restarts with it; a choice the row and the bundle
    already carry pushes nothing and records nothing. Raises `BadChoice`,
    `Refused`, or `ClientError` when the agent's files could not be written
    (nothing is kept then; a key that was already widened stays wider, which
    changes nothing by itself)."""
    if not custom:
        return follow_room(session, config, clients, agent, actor=actor, request=request)
    model_id = (model_id or "").strip() or None
    off = off_for(agent)
    # Taking a helper out is always allowed for an agent whose files the room
    # writes: an agent moved back onto an older runtime can still let go of one.
    if off == OFF_OWN_CODE or (off is not None and model_id is not None):
        raise Refused(OWN_CODE if off == OFF_OWN_CODE else RUNTIME_TOO_OLD)
    before = {"helper": agent.helper_model, "custom": bool(agent.helper_model_custom)}
    label = None
    direct = None
    if model_id is not None:
        direct = _calls_directly(config, clients, agent)
        label = checked(session, config, clients, agent, model_id, direct=direct)["label"]
    pushed, written = _write(session, config, clients, agent, model_id, direct=direct, label=label)
    if not pushed and before == {"helper": model_id, "custom": True}:
        return False
    agent.helper_model, agent.helper_model_custom = model_id, True
    admin_store.record(
        session, actor=actor, action="helper_model.set", object_type="helper_model", object_id=agent.name,
        before=before, after={"helper": model_id, "custom": True, "label": label, "written": written}, request=request,
        landed=admin_store.LANDED_APPLIED, landed_detail="written into the agent's files",
    )
    session.flush()
    return pushed


# --- following the room --------------------------------------------------------


def _room_value(session: Session, config: Config, clients: Any) -> tuple[str | None, dict[str, Any] | None]:
    """The room's default helper and its row among the choices."""
    models = choices(session, config, clients)
    default = room_default(session, models)
    return default, next((m for m in models if m["id"] == default), None)


def _can_take(
    config: Config, agent: Agent, choice: dict[str, Any] | None, *, direct: bool | None,
    known: list | tuple = (), agent_model: str | None = None,
) -> bool:
    """Whether the room can write its default for `agent` as things stand:
    no default is always writable (the helper comes out), a default that is
    not available just now is not, nor is any while the room cannot say how
    the agent calls its model (`direct` None), and for an agent that calls
    its model directly the default has to be served where its own model is
    (`known` is `_room_entries`)."""
    if choice is None:
        return True
    if choice.get("available") is False or direct is None:
        return False
    return not direct or _same_place(config, agent_model or agent.model_id, choice["id"], known)


def _write_room_value(
    session: Session, config: Config, clients: Any, agent: Agent, choice: dict[str, Any] | None, *,
    direct: bool | None,
) -> bool:
    """Write the room's default into `agent`'s bundle in the form this agent
    calls a model (`_write`), or take the helper out where the room has
    none, and keep it on the row. Answers whether anything was pushed.
    Raises `Refused` or `ClientError` with nothing kept."""
    model_id = choice["id"] if choice else None
    pushed, _ = _write(
        session, config, clients, agent, model_id, direct=direct, label=choice["label"] if choice else None,
    )
    agent.helper_model = model_id
    return pushed


def follow_room(
    session: Session, config: Config, clients: Any, agent: Agent, *, actor: str, request: Any = None,
) -> bool:
    """Put `agent` back on the room's default helper, uncommitted, with its
    audit event, and write the default into its bundle now where the room
    can. An agent that cannot take the default as things stand follows the
    room all the same and keeps what it has; the pass writes the default
    when it can. Answers whether the agent restarts with it. Raises
    `Refused` for an agent that runs its own code or whose key could not
    take the default, and `ClientError` when its files could not be written;
    nothing is kept then."""
    off = off_for(agent)
    if off == OFF_OWN_CODE:
        raise Refused(OWN_CODE)
    before = {"helper": agent.helper_model, "custom": bool(agent.helper_model_custom)}
    default, choice = _room_value(session, config, clients)
    pushed = False
    if off is None and agent.helper_model != default:
        direct = _calls_directly(config, clients, agent) if choice is not None else None
        if _can_take(config, agent, choice, direct=direct, known=_room_entries(session, config)):
            pushed = _write_room_value(session, config, clients, agent, choice, direct=direct)
    agent.helper_model_custom = False
    after = {"helper": agent.helper_model, "custom": False}
    if before == after:
        return False
    admin_store.record(
        session, actor=actor, action="helper_model.set", object_type="helper_model", object_id=agent.name,
        before=before, after={**after, "label": choice["label"] if choice and agent.helper_model == default else None},
        request=request, landed=admin_store.LANDED_APPLIED,
        landed_detail="written into the agent's files" if pushed else "kept by the room",
    )
    session.flush()
    return pushed


def _sorted(
    session: Session, config: Config, clients: Any, *, only: str | None = None,
) -> tuple[dict[str, Any] | None, list[tuple[Agent, bool | None]], list[tuple[Agent, str]]]:
    """The ready agents that follow the room and do not carry its default,
    sorted: the default's row (None where the room has none: the helper
    comes out); the agents the room can write it for as things stand
    (`_can_take`), each with how it calls its model; and the agents that
    wait, each with the sentence that says why and what to do: an agent
    that calls its model directly, where the default is not served. An agent
    that has no helper to choose (`off_for`), and one the room cannot write
    the default for just now for another reason, is in neither and left as
    it is. The gateway's keys are read once for the pass, and only when
    some agent is out of step with a default to write."""
    default, choice = _room_value(session, config, clients)
    query = session.query(Agent).filter(
        Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None), Agent.helper_model_custom.is_(False),
    )
    if only is not None:
        query = query.filter(Agent.name == only)
    agents = [a for a in query.order_by(Agent.name).all() if a.helper_model != default and off_for(a) is None]
    keyed = keyed_agents(clients) if agents and choice is not None and gateway_on(config) else None
    known = _room_entries(session, config)
    take: list[tuple[Agent, bool | None]] = []
    wait: list[tuple[Agent, str]] = []
    for agent in agents:
        direct = calls_directly(config, agent.name, keyed) if choice is not None else None
        if _can_take(config, agent, choice, direct=direct, known=known):
            take.append((agent, direct))
        elif direct and choice.get("available") is not False:
            wait.append((agent, ROOM_ELSEWHERE.format(label=choice["label"])))
    return choice, take, wait


def out_of_step(
    session: Session, config: Config, clients: Any, *, only: str | None = None,
) -> list[tuple[Agent, dict[str, Any] | None]]:
    """The ready agents that follow the room, do not carry its default and
    can take it as things stand, each with the default's row (None where the
    room has none: the helper comes out). These are the agents the next pass
    restarts (`_sorted`)."""
    choice, take, _ = _sorted(session, config, clients, only=only)
    return [(agent, choice) for agent, _ in take]


def sync(session: Session, config: Config, clients: Any, *, only: str | None = None) -> dict:
    """Bring every ready agent that follows the room in step with the room's
    default helper: one commit and one restart for each agent that is out
    of step, none for the rest. An agent that cannot take the default is
    left for the next pass (`waiting`) and the log says why: one that calls
    its model directly, where the default is not served, or one whose key
    could not take it just now. Each agent is its own commit to the
    database, and nothing is raised past a single agent."""
    out = {"written": 0, "waiting": 0, "failed": 0}
    choice, take, wait = _sorted(session, config, clients, only=only)
    for agent, why in wait:
        out["waiting"] += 1
        log.warning("agent %s does not take the room's helper model yet: %s", agent.name, why)
    for agent, direct in take:
        name, before = agent.name, agent.helper_model
        try:
            _write_room_value(session, config, clients, agent, choice, direct=direct)
            audit.record(
                session, action="agent.helper_model", target_kind="agent", target_id=name, agent_name=name,
                actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                summary=(
                    f"The room set agent {name}'s helper model to {choice['label']}, the room's default"
                    if choice else f"The room took agent {name}'s helper model off: the room has no default"
                ),
                detail={"helper": agent.helper_model, "previous": before},
            )
            session.commit()
            out["written"] += 1
        except Refused as exc:
            session.rollback()
            out["waiting"] += 1
            log.warning("agent %s does not take the room's helper model yet: %s", name, exc)
        except ClientError as exc:
            session.rollback()
            out["failed"] += 1
            log.warning("could not write agent %s's helper model (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"] += 1
            log.exception("could not write agent %s's helper model", name)
    return out


def rides_a_move(
    session: Session, config: Config, clients: Any, agent: Agent, runtime_image: str,
) -> tuple[str, str] | None:
    """The room's default for an agent that follows the room and is about to
    move onto `runtime_image`, as `(catalogue id, the form the bundle
    names)`, so the commit that moves the runtime carries it and the agent
    restarts once. None where there is nothing to write: its own value, a
    runtime still too old, the default already there, or one the room
    cannot write for it just now (the pass writes it later). For an agent
    that calls through the room's model gateway the key is widened here,
    before the commit names the helper."""
    if agent.helper_model_custom or off_for(agent, runtime_image=runtime_image) is not None:
        return None
    try:
        default, choice = _room_value(session, config, clients)
        if choice is None or agent.helper_model == default:
            return None
        direct = _calls_directly(config, clients, agent)
        if not _can_take(config, agent, choice, direct=direct, known=_room_entries(session, config)):
            return None
        known = room_models.all_entries(session)
        if not direct:
            allow_on_key(clients, agent, gateway_model_for(known, default))
        return default, bundle_id(config, known, default, direct=bool(direct))
    except (Refused, ClientError) as exc:
        log.warning("agent %s moves without the room's helper model for now: %s", agent.name, exc)
        return None


# --- at birth, and with a change of model --------------------------------------


def on_for_new_agents(config: Config) -> bool:
    """Whether a new agent can take a helper: the room builds on a runtime
    at or past `MIN_RUNTIME`."""
    return known_at_least(config.runtime_image, MIN_RUNTIME)


def for_a_new_agent(session: Session, config: Config, clients: Any, asked: str | None, *, said: bool) -> str | None:
    """The helper a new agent's row starts with: the one its maker asked for
    (`said` true, None is no helper), which is the agent's own value, else
    the room's default while it can be picked, which the agent then follows.
    None in a room whose runtime is older than `MIN_RUNTIME`, where nothing
    would be written. Raises `BadChoice` for a helper the room does not
    offer and `Refused` for one asked for on an older runtime."""
    asked = (asked or "").strip() or None
    current = on_for_new_agents(config)
    if said:
        if asked is None:
            return None
        if asked not in {m["id"] for m in choices(session, config, clients)}:
            raise BadChoice(f"unknown helper model: {asked!r}")
        if not current:
            raise Refused(f"This room's runtime is older than {MIN_RUNTIME_LABEL}, so a new agent cannot take a helper model yet.")
        return asked
    if not current:
        return None
    models = choices(session, config, clients)
    default = room_default(session, models)
    usable = {m["id"] for m in models if m.get("available") is not False}
    return default if default in usable else None


def born_with(session: Session, config: Config, agent: Agent, runtime_image: str | None) -> str | None:
    """What a new agent's first bundle names as its helper, in the runtime's
    own form, or None: no helper on its row, a runtime that is too old, or
    (straight to a provider) a helper served somewhere else than its model.
    A new agent calls its model the way the room does: in a room with the
    model gateway it is born on it, with its key, so there is no key list
    to ask."""
    if not agent.helper_model or off_for(agent, runtime_image=runtime_image) is not None:
        return None
    direct = not gateway_on(config)
    if direct and not _same_place(config, agent.model_id, agent.helper_model):
        return None
    return bundle_id(config, room_models.all_entries(session), agent.helper_model, direct=direct)
