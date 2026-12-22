"""An agent's helper model: a second, smaller model for its small side tasks.

An agent thinks with its own model. After each reply its runtime also does a
small job on the side, deciding what is worth remembering, and that job does
not need the agent's own model. The runtime lets a bundle name another model
for it (`memory.filter_model`), reached on the same endpoint with the same
key as the agent's own. The room calls that the helper model, because the
one setting is meant to feed every such side task the runtime grows.

Who decides what:

- **An admin** ticks which of the room's offered models may be helper models
  and may mark one of them the room's default (`SETTING_KEY`). The Models
  page marks the ones the room would recommend (`recommended`).
- **An owner** picks one of those for an agent, or none: the agent then uses
  its own model. A new agent takes the room's default when its maker says
  nothing.

A choice is written into the agent's bundle and the agent restarts once
with it (`set_agent`). In a room with the model gateway the helper is added
to what the agent's key may call first (`allow_on_key`), so the bundle never
names a model the key is refused on; where that cannot be done nothing is
written. Only an agent whose bundle the room writes, built on a runtime at
or past `MIN_RUNTIME`, has one.

An admin who takes a model off the helper list changes nothing for the
agents that use it: each keeps it until its owner picks another, and the
Models page says how many do. Hiding the model itself is another matter in
a room with the model gateway, and is refused while an agent uses it either
way (`room_models._refuse_in_use`).
"""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from kobo_api import admin_store, delivery, model_names, room_models
from kobo_api.agent_ask import writes_bundle
from kobo_api.agent_memory import known_at_least
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import update_agent_yaml_helper
from kobo_api.config import Config, vertex_location_for
from kobo_api.model_providers import catalogue, gateway_model_for, gateway_on, key_alias
from kobo_api.models import Agent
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
NO_KEY = "This agent has no key for the room's models yet. Change its model once, then choose a helper model."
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


def default_id(session: Session) -> str | None:
    """The room's default helper, while it is still on the helper list."""
    default = _setting(session).get("default")
    return default if default and default in allowed_ids(session) else None


def choices(session: Session, config: Config, clients: Any) -> list[dict[str, Any]]:
    """What an owner picks from: the offered models an admin allows as helpers."""
    allowed = set(allowed_ids(session))
    return [model for model in offered(session, config, clients) if model["id"] in allowed]


def _label(session: Session, config: Config, model_id: str) -> str:
    known = room_models.known_entries(session, config)
    return next((model_names.shown(entry) for entry in known if entry.id == model_id), model_names.readable(model_id))


def _in_use(session: Session) -> dict[str, int]:
    rows = session.query(Agent.helper_model, func.count(Agent.id)).filter(Agent.helper_model.isnot(None)).group_by(Agent.helper_model)
    return {model: count for model, count in rows}


# --- the admin's half ----------------------------------------------------------


def view(session: Session, config: Config, clients: Any) -> dict[str, Any]:
    """The Models page's helper table: every offered model with whether it
    is on the helper list, whether the room recommends it, and how many
    agents use it; then the room's default and the one line of advice. A
    model that is no longer offered and still in use keeps a row, so the
    count is never hidden."""
    allowed = set(allowed_ids(session))
    used = _in_use(session)
    models = [
        {
            "id": m["id"], "label": m["label"], "provider_tag": m.get("provider_tag"),
            "helper": m["id"] in allowed, "recommended": recommended(m["id"], m["label"], m.get("tier")),
            "agents": used.get(m["id"], 0), "offered": True,
        }
        for m in offered(session, config, clients)
    ]
    listed = {m["id"] for m in models}
    for model_id in sorted(set(used) - listed):
        models.append({
            "id": model_id, "label": _label(session, config, model_id), "provider_tag": None,
            "helper": False, "recommended": False, "agents": used[model_id], "offered": False,
        })
    default = default_id(session)
    return {
        "models": models, "default": default if default in listed else None,
        "recommendation": RECOMMENDATION, "min_runtime": MIN_RUNTIME_LABEL,
    }


def set_room(
    session: Session, config: Config, clients: Any, *, allowed: list[str], default: str | None,
    actor: str, request: Any = None,
) -> bool:
    """Store the helper list and the default, uncommitted, with its audit
    event. Answers whether anything changed. Raises `BadChoice` for a model
    the room does not offer, or a default that is not on the list."""
    labels = {m["id"]: m["label"] for m in offered(session, config, clients)}
    wanted = [model for model in dict.fromkeys(str(m).strip() for m in allowed) if model]
    for model in wanted:
        if model not in labels:
            raise BadChoice(f"{model!r} is not a model the room offers")
    default = (default or "").strip() or None
    if default is not None and default not in wanted:
        raise BadChoice("the default helper model is one of the models ticked as helpers")
    before = {"allowed": allowed_ids(session), "default": _setting(session).get("default") or None}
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
    is its own model), what its owner picks from (`options`, the pickers'
    own shape), the room's `default`, and why it has none to choose (`off`).
    A helper an admin has since taken off the list stays among the options,
    marked `withdrawn`, for as long as the agent keeps it."""
    options = [dict(model) for model in choices(session, config, clients)]
    current = agent.helper_model
    if current and current not in {model["id"] for model in options}:
        options.append({"id": current, "label": _label(session, config, current), "withdrawn": True})
    default = default_id(session)
    return {
        "helper": current, "helper_label": _label(session, config, current) if current else None,
        "options": options, "default": default if default in {m["id"] for m in options} else None,
        "off": off_for(agent), "min_runtime": MIN_RUNTIME_LABEL,
    }


def bundle_id(config: Config, known: list, model_id: str) -> str:
    """`model_id` as the runtime calls it, in the form the agent's own model
    is written: through the model gateway, `openai/<the gateway's name for
    it>`; straight to a provider, the catalogue id itself."""
    if gateway_on(config):
        return f"openai/{gateway_model_for(known, model_id)}"
    return model_id


def _same_place(config: Config, agent_model: str, helper: str) -> bool:
    """Straight to a provider, a helper is called where the agent's own
    model is called, so the two must be served from the same place."""
    return vertex_location_for(config, agent_model) == vertex_location_for(config, helper)


def checked(
    session: Session, config: Config, clients: Any, agent: Agent, model_id: str, *, agent_model: str | None = None,
) -> dict[str, Any]:
    """`model_id` as one of the helpers `agent` may take right now, in the
    pickers' own shape. Raises `BadChoice` for a model that is not on the
    helper list and `Refused` for one that cannot serve this agent."""
    choice = next((m for m in choices(session, config, clients) if m["id"] == model_id), None)
    if choice is None:
        raise BadChoice(f"{model_id!r} is not a helper model this room offers")
    if choice.get("available") is False:
        raise Refused(f"{choice['label']} is not available right now: {choice.get('reason')}")
    if not gateway_on(config) and not _same_place(config, agent_model or agent.model_id, model_id):
        raise Refused(f"{choice['label']} is not served where this agent's own model is, so it cannot be its helper model.")
    return choice


def keeps_after_model_change(config: Config, agent: Agent, model_id: str) -> bool:
    """Whether `agent`'s helper still works once its own model is `model_id`."""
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


def commit_helper(github: GitHubClient, repo: str, model: str | None, *, label: str | None = None) -> bool:
    """Clone `repo`, name the helper model in its bundle or take it out,
    commit and push. Returns whether anything was pushed (the agent restarts
    with it); a bundle that already says so pushes nothing. Raises
    `ClientError` on any GitHub, agent.yaml or delivery failure."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        update_agent_yaml_helper(workdir / "bundle", model=model)
        return delivery.push(
            github, workdir,
            f"kobo: helper model is now {label or model}" if model else "kobo: no helper model, it uses its own model",
        )


def set_agent(
    session: Session, config: Config, clients: Any, agent: Agent, model_id: str | None, *,
    actor: str, request: Any = None,
) -> bool:
    """Give `agent` the helper `model_id`, or none (None): the key first
    where the room has a model gateway, then the bundle, then the row and
    its audit event, uncommitted. Answers whether the agent restarts with
    it; a choice the bundle already carries pushes nothing and records
    nothing. Raises `BadChoice`, `Refused`, or `ClientError` when the
    agent's files could not be written (nothing is kept then; a key that
    was already widened stays wider, which changes nothing by itself)."""
    model_id = (model_id or "").strip() or None
    off = off_for(agent)
    # Taking a helper out is always allowed for an agent whose files the room
    # writes: an agent moved back onto an older runtime can still let go of one.
    if off == OFF_OWN_CODE or (off is not None and model_id is not None):
        raise Refused(OWN_CODE if off == OFF_OWN_CODE else RUNTIME_TOO_OLD)
    before = agent.helper_model
    label = None
    written = None
    if model_id is not None:
        label = checked(session, config, clients, agent, model_id)["label"]
        known = room_models.all_entries(session)
        written = bundle_id(config, known, model_id)
        if gateway_on(config):
            allow_on_key(clients, agent, gateway_model_for(known, model_id))
    pushed = commit_helper(clients.github, agent.repo_full_name, written, label=label)
    if not pushed and before == model_id:
        return False
    agent.helper_model = model_id
    admin_store.record(
        session, actor=actor, action="helper_model.set", object_type="helper_model", object_id=agent.name,
        before={"helper": before}, after={"helper": model_id, "label": label, "written": written}, request=request,
        landed=admin_store.LANDED_APPLIED, landed_detail="written into the agent's files",
    )
    session.flush()
    return pushed


# --- at birth, and with a change of model --------------------------------------


def on_for_new_agents(config: Config) -> bool:
    """Whether a new agent can take a helper: the room builds on a runtime
    at or past `MIN_RUNTIME`."""
    return known_at_least(config.runtime_image, MIN_RUNTIME)


def for_a_new_agent(session: Session, config: Config, clients: Any, asked: str | None, *, said: bool) -> str | None:
    """The helper a new agent's row starts with: the one its maker asked for
    (`said` true, None is none), else the room's default while it can be
    picked. None in a room whose runtime is older than `MIN_RUNTIME`, where
    nothing would be written. Raises `BadChoice` for a helper the room does
    not offer and `Refused` for one asked for on an older runtime."""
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
    default = default_id(session)
    usable = {m["id"] for m in choices(session, config, clients) if m.get("available") is not False}
    return default if default in usable else None


def born_with(session: Session, config: Config, agent: Agent, runtime_image: str | None) -> str | None:
    """What a new agent's first bundle names as its helper, in the runtime's
    own form, or None: no helper on its row, a runtime that is too old, or
    (straight to a provider) a helper served somewhere else than its model."""
    if not agent.helper_model or off_for(agent, runtime_image=runtime_image) is not None:
        return None
    if not gateway_on(config) and not _same_place(config, agent.model_id, agent.helper_model):
        return None
    return bundle_id(config, room_models.all_entries(session), agent.helper_model)
