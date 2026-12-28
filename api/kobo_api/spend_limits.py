"""A monthly spend limit on each agent's model calls.

The room keeps one limit for every agent and, where an admin set one, an
agent's own: a dollar amount, or no limit for that agent. The room does not
count or stop anything itself. Each agent calls the model gateway with its
own key (`model_providers.key_alias`), the gateway counts what that key
spends by calendar month, and it refuses the key's calls once the count
reaches the key's limit. So a limit is real only once it is on the key:
saving one writes it there, a new key is minted with it, and the admin panel
shows the gateway's own answer beside what the room holds, so a limit that
did not reach the gateway is seen and not assumed.

Dollars here are the gateway's estimate from its price list, the same number
the Usage pane prints. It is not the cloud bill.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from kobo_api import admin_store
from kobo_api.clients import ClientError, ModelsGatewayClient
from kobo_api.config import Config
from kobo_api.models import Agent

log = logging.getLogger(__name__)

SETTING_KEY = "spend.limit"
_AGENT_PREFIX = "agent:"
# The smallest and largest limit the panel takes, in dollars.
LOWEST, HIGHEST = 0.01, 1_000_000.0


class BadLimit(ValueError):
    pass


def checked(limit: float | None) -> float | None:
    """A limit as the room stores it: None for no limit, else dollars and
    cents inside the bounds."""
    if limit is None:
        return None
    if not LOWEST <= limit <= HIGHEST:
        raise BadLimit(f"a spend limit is between ${LOWEST:.2f} and ${HIGHEST:,.0f} a month")
    return round(float(limit), 2)


def room_limit(session: Session) -> float | None:
    value = admin_store.get_setting(session, SETTING_KEY) or {}
    return value.get("monthly")


def limit_for(agent: Agent, room: float | None) -> float | None:
    """The limit that applies to `agent`: its own when an admin set one,
    else the room's."""
    return agent.spend_limit if agent.spend_limit_custom else room


def month_start(today: date) -> str:
    return today.replace(day=1).isoformat()


def next_reset(today: date) -> str:
    """The day the gateway starts every key's count over: the first of next
    month."""
    return (date(today.year + 1, 1, 1) if today.month == 12 else date(today.year, today.month + 1, 1)).isoformat()


def month_spend(rows: list[dict], prefix: str = _AGENT_PREFIX) -> dict[str, float]:
    """What each agent spent across `rows` (the gateway's days since the
    first of the month), by agent name. Another `prefix` answers for the keys
    filed under it (`kobo_api.residents`)."""
    spent: dict[str, float] = {}
    for row in rows:
        for entry in ((row.get("breakdown") or {}).get("api_keys") or {}).values():
            alias = str(((entry or {}).get("metadata") or {}).get("key_alias") or "")
            if alias.startswith(prefix):
                name = alias[len(prefix):]
                spent[name] = spent.get(name, 0.0) + float(((entry or {}).get("metrics") or {}).get("spend") or 0)
    return spent


def spent_this_month(gateway: ModelsGatewayClient, agent_name: str, today: date) -> float:
    """What `agent_name` has spent since the first of the month, for a key
    that replaces its last one mid-month. Zero when the gateway cannot say:
    a fresh count is the smaller harm next to a change of model failing."""
    try:
        rows = gateway.daily_activity(month_start(today), today.isoformat())
    except ClientError as exc:
        log.warning("could not read %s's spend this month for its new key: %s", agent_name, exc)
        return 0.0
    return round(month_spend(rows).get(agent_name, 0.0), 4)


def _same(a: float | None, b: float | None) -> bool:
    return a == b if a is None or b is None else abs(a - b) < 0.005


def apply(
    gateway: ModelsGatewayClient, wanted: dict[str, float | None], today: date, prefix: str = _AGENT_PREFIX
) -> dict[str, str]:
    """Put each agent's limit on its key. `wanted` is the limit by agent
    name. Answers the agents whose key could not be set, each with why; an
    agent with no key is not among them (it calls its model directly, and
    the panel says so on its row).

    A key from before the room set monthly limits has counted every dollar
    since its mint. Its count is put at this month's spend before the limit
    lands, or a limit would stop an agent for what it spent in earlier months."""
    failed: dict[str, str] = {}
    if not wanted:
        return failed
    try:
        held = gateway.key_budgets()
    except ClientError as exc:
        log.warning("could not read the model gateway's key limits: %s", exc)
        return dict.fromkeys(wanted, "the model gateway did not answer")
    month: dict[str, float] | None = None
    for name, limit in wanted.items():
        key = held.get(f"{prefix}{name}")
        if key is None or (_same(key.get("max_budget"), limit) and key.get("monthly")):
            continue
        try:
            if not key.get("monthly"):
                if month is None:
                    month = month_spend(gateway.daily_activity(month_start(today), today.isoformat()), prefix)
                # Never above what the key has counted: the gateway only lowers a count.
                gateway.set_key_spend(key["id"], round(min(month.get(name, 0.0), float(key.get("spend") or 0)), 4))
            gateway.set_key_budget(key["id"], limit)
        except ClientError as exc:
            log.warning("could not set %s's spend limit on its key: %s", name, exc)
            failed[name] = "the model gateway refused the change"
    return failed


def set_room(session: Session, limit: float | None, *, actor: str, request: Any = None) -> tuple[int, dict[str, float | None]]:
    """Store the room's limit, uncommitted, with its audit event. Answers
    the event's id and the limit every agent that follows the room now
    has, for `apply`."""
    limit = checked(limit)
    before = room_limit(session)
    admin_store.put_setting(session, SETTING_KEY, {"monthly": limit}, actor=actor, recorded=False)
    event = admin_store.record(
        session, actor=actor, action="spend_limit.set", object_type="spend_limit", object_id="room",
        before={"limit": before}, after={"limit": limit}, request=request,
    )
    session.flush()
    following = session.query(Agent.name).filter(Agent.spend_limit_custom.is_(False)).all()
    return event.id, {name: limit for (name,) in following}


def set_agent(
    session: Session, agent: Agent, *, custom: bool, limit: float | None, actor: str, request: Any = None
) -> tuple[int, dict[str, float | None]]:
    """Store one agent's own limit (`custom`), or put it back on the room's,
    uncommitted, with its audit event. Answers what `set_room` answers."""
    limit = checked(limit) if custom else None
    before = {"custom": agent.spend_limit_custom, "limit": agent.spend_limit}
    agent.spend_limit_custom, agent.spend_limit = custom, limit
    event = admin_store.record(
        session, actor=actor, action="spend_limit.set", object_type="spend_limit", object_id=agent.name,
        before=before, after={"custom": custom, "limit": limit}, request=request,
    )
    session.flush()
    return event.id, {agent.name: limit_for(agent, room_limit(session))}


def view(session: Session, gateway: ModelsGatewayClient, today: date, config: Config) -> dict[str, Any]:
    """What the admin panel's spend limits table shows: the room's limit,
    one line per resident and one per agent, most spent first. `on_gateway` is whether the
    gateway holds the limit the room does: None when the agent has no key
    (nothing can hold a limit for it) or the gateway could not say."""
    room = room_limit(session)
    agents = [(a.name, a.spend_limit_custom, a.spend_limit) for a in session.query(Agent).order_by(Agent.name).all()]
    # Local import: residents reads this module's room limit.
    from kobo_api import residents

    own_limits, labels = residents.own_limits(session), residents.labels(config)
    rows = gateway.daily_activity(month_start(today), today.isoformat())
    try:
        held: dict[str, dict] | None = gateway.key_budgets()
    except ClientError as exc:
        log.warning("could not read the model gateway's key limits: %s", exc)
        held = None

    def lines(kind: str, prefix: str, callers: list[tuple[str, bool, float | None]]) -> list[dict[str, Any]]:
        spent, out = month_spend(rows, prefix), []
        for name, custom, own in callers:
            limit = own if custom else room
            key = held.get(f"{prefix}{name}") if held is not None else None
            out.append({
                kind: name, "custom": custom, "limit": limit, "spent": round(spent.get(name, 0.0), 4),
                "keyed": None if held is None else key is not None,
                "on_gateway": None if key is None else _same(key.get("max_budget"), limit),
            })
        return sorted(out, key=lambda line: (-line["spent"], line[kind]))

    return {
        "measured": True, "room": room, "resets": next_reset(today), "agents": lines("agent", _AGENT_PREFIX, agents),
        "residents": [
            {**line, "label": labels[line["resident"]]}
            for line in lines("resident", residents.PREFIX, [(n, n in own_limits, own_limits.get(n)) for n in labels])
        ],
    }
