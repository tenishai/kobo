"""Programs the room did not build that call its models with a key of their own.

A resident is something the install runs beside the room, such as a chat app
for people. It is not an agent: the room cannot build, restart, teach or
destroy it, so it has no row in the agents table, where any kind a reader does
not know is treated as an agent the room made. The install names it in the
room's config (`Config.residents`), and the room gives it two things an agent
has: a key at the model gateway, so its calls are counted, and a monthly spend
limit on that key.

The key is filed under `resident:<name>`, never `agent:<name>`, so nothing
that reads agents' keys finds it and an agent may have the same name. It is
delivered as the Secret `<name>-models` in the resident's namespace, beside the
gateway's address and the models it may call with the names people read. A
resident needs no other Secret of the room's, and no provider's key.

`sync` keeps all of it true, and runs with the model gateway's filler
(`model_providers.sync_from_session`): at boot and whenever the room's models
change. Only a room whose model gateway is agentgateway has residents; it can
say whether a key it is shown is the one it holds, which is how a Secret that
was lost, or written by a second replica at the same moment, is put right at
the next sync.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from kobo_api import admin_store, spend_limits
from kobo_api.agentgateway_models import AgentGatewayModels
from kobo_api.clients import ClientError
from kobo_api.composer import MODELS_GATEWAY_KEY_ENV
from kobo_api.config import Config, Resident

log = logging.getLogger(__name__)

PREFIX = "resident:"
SETTING_KEY = "spend.residents"
URL_KEY = "MODELS_GATEWAY_URL"
MODELS_KEY = "models.json"


def key_alias(name: str) -> str:
    return f"{PREFIX}{name}"


def secret_name(name: str) -> str:
    return f"{name}-models"


def labels(config: Config) -> dict[str, str]:
    return {r.name: r.label or r.name for r in config.residents}


def own_limits(session: Session) -> dict[str, float | None]:
    """The residents with a limit of their own; None is no limit at all. One
    that is not here follows the room's."""
    return {name: own.get("monthly") for name, own in (admin_store.get_setting(session, SETTING_KEY) or {}).items()}


def limits(session: Session, config: Config) -> dict[str, float | None]:
    """The monthly limit that applies to each resident."""
    own, room = own_limits(session), spend_limits.room_limit(session)
    return {r.name: own.get(r.name, room) for r in config.residents}


def set_limit(
    session: Session, resident: Resident, *, custom: bool, limit: float | None, actor: str, request: Any = None
) -> int:
    """Store one resident's own limit (`custom`), or put it back on the
    room's, uncommitted, with its audit event. Answers the event's id."""
    limit = spend_limits.checked(limit) if custom else None
    held = dict(admin_store.get_setting(session, SETTING_KEY) or {})
    before = {"custom": resident.name in held, "limit": (held.get(resident.name) or {}).get("monthly")}
    held.pop(resident.name, None)
    if custom:
        held[resident.name] = {"monthly": limit}
    admin_store.put_setting(session, SETTING_KEY, held, actor=actor, recorded=False)
    event = admin_store.record(
        session, actor=actor, action="spend_limit.set", object_type="resident", object_id=resident.name,
        before=before, after={"custom": custom, "limit": limit}, request=request,
    )
    session.flush()
    return event.id


def _deliver(gateway: AgentGatewayModels, kubectl, config: Config, resident: Resident, limit: float | None) -> None:
    alias, secret = key_alias(resident.name), secret_name(resident.name)
    offered = {m["model_name"]: (m.get("model_info") or {}).get("label") or m["model_name"] for m in gateway.list_models()}
    held = kubectl.secret_literals(resident.namespace, secret, missing_ok=True)
    key = held.get(MODELS_GATEWAY_KEY_ENV) or ""
    if not gateway.keep_key(alias, key, list(offered)):
        # The gateway counts a new key from zero, also under a name it knows. Revoked first, the
        # key has no month yet, so `rebase` puts what was already spent this month back on it.
        gateway.revoke_key(alias)
        key = gateway.mint_key(resident.name, list(offered), alias=alias, max_budget=limit)
        try:
            gateway.rebase(only=alias)
        except ClientError as exc:
            log.warning("residents: this month's spend is not on %s's new key yet: %s", resident.name, exc)
        log.info("residents: a new model key for %s", resident.name)
    wanted = {
        MODELS_GATEWAY_KEY_ENV: key, URL_KEY: config.models_gateway_url,
        MODELS_KEY: json.dumps([{"name": name, "label": label} for name, label in offered.items()]),
    }
    if held != wanted:
        kubectl.apply_secret(resident.namespace, secret, wanted)


def sync(session: Session, clients: Any, config: Config) -> None:
    """Give every resident its key, its limit and the room's models, and take
    back the key of one the config no longer names. Never raises: one that
    could not be served is logged, and the next run tries again."""
    gateway, kubectl = getattr(clients, "models_gateway", None), getattr(clients, "kubectl", None)
    if not isinstance(gateway, AgentGatewayModels) or kubectl is None:
        if config.residents:
            log.warning("residents: not served; this room's model gateway is not agentgateway")
        return
    wanted = limits(session, config)
    for resident in config.residents:
        try:
            _deliver(gateway, kubectl, config, resident, wanted[resident.name])
        except ClientError as exc:
            log.warning("residents: %s has no working model key yet: %s", resident.name, exc)
    try:
        named = {key_alias(r.name) for r in config.residents}
        for alias in sorted(a for a in gateway.key_aliases() if a.startswith(PREFIX) and a not in named):
            gateway.revoke_key(alias)
            log.info("residents: took back the model key of %s", alias.removeprefix(PREFIX))
    except ClientError as exc:
        log.warning("residents: could not check for keys to take back: %s", exc)
