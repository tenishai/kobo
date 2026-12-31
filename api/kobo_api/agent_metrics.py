"""What each agent's model calls cost, as series on the room's `/metrics`.

The room already reads this from the model gateway for its Usage page: every
agent calls its models with a key of its own (`agent:<name>`), and the gateway
meters each key by day. This module puts the same numbers where the
observability layer scrapes them, so an agent's dashboard there can show what
it spent, what its limit is, and how many of its model calls failed, beside
whether it is alive.

The series are gauges because they restart: the month's ones at the first of
the month, the day's ones at midnight UTC.

- `kobo_agent_model_spend_dollars{agent, window}`: `month` so far, and `today`.
- `kobo_agent_model_spend_limit_dollars{agent}`: the monthly limit that applies,
  the agent's own or the room's; absent for an agent with no limit.
- `kobo_agent_model_requests{agent, outcome}`: model calls this month, `ok` and
  `failed`.
- `kobo_agent_model_tokens{agent, kind}`: tokens this month: `input`, `output`,
  `cache_read`, `cache_write`.

The gateway is asked at most once every `TTL_SECONDS`, whoever scrapes and
however often, and a gateway that does not answer leaves the last numbers in
place rather than a gap. A room with no model gateway publishes none of them.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

from prometheus_client.core import GaugeMetricFamily

from kobo_api import spend_limits
from kobo_api.clients import ClientError
from kobo_api.models import Agent

log = logging.getLogger(__name__)

TTL_SECONDS = 300
_PREFIX = "agent:"
_TOKEN_KINDS = (
    ("input", "prompt_tokens"),
    ("output", "completion_tokens"),
    ("cache_read", "cache_read_input_tokens"),
    ("cache_write", "cache_creation_input_tokens"),
)


def _number(metrics: dict, key: str) -> float:
    try:
        return float(metrics.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def read(session, gateway, today) -> dict[str, dict[str, Any]]:
    """Each agent the room has, with its month so far from the gateway's days:
    spend, today's spend, calls by outcome, tokens by kind, and its limit."""
    room = spend_limits.room_limit(session)
    out: dict[str, dict[str, Any]] = {
        agent.name: {
            "month": 0.0, "today": 0.0, "ok": 0.0, "failed": 0.0,
            "tokens": dict.fromkeys((kind for kind, _ in _TOKEN_KINDS), 0.0),
            "limit": spend_limits.limit_for(agent, room),
        }
        for agent in session.query(Agent).all()
    }
    for row in gateway.daily_activity(spend_limits.month_start(today), today.isoformat()):
        is_today = str(row.get("date") or "")[:10] == today.isoformat()
        for entry in ((row.get("breakdown") or {}).get("api_keys") or {}).values():
            alias = str(((entry or {}).get("metadata") or {}).get("key_alias") or "")
            line = out.get(alias[len(_PREFIX):]) if alias.startswith(_PREFIX) else None
            if line is None:
                continue  # a key the room did not mint, or an agent it no longer has
            metrics = (entry or {}).get("metrics") or {}
            spend = _number(metrics, "spend")
            line["month"] += spend
            if is_today:
                line["today"] += spend
            line["ok"] += _number(metrics, "successful_requests")
            line["failed"] += _number(metrics, "failed_requests")
            for kind, key in _TOKEN_KINDS:
                line["tokens"][kind] += _number(metrics, key)
    return out


class AgentSpendCollector:
    """The collector `metrics.install` registers: reads through `app.state` at
    scrape time, since the app's clients are set after the metrics are."""

    def __init__(self, app, *, clock=time.monotonic):
        self._app, self._clock = app, clock
        self._lock = threading.Lock()
        self._at: float | None = None
        self._held: dict[str, dict[str, Any]] = {}

    def describe(self):
        return []

    def _fresh(self) -> dict[str, dict[str, Any]]:
        state = self._app.state
        gateway = getattr(getattr(state, "clients", None), "models_gateway", None)
        factory = getattr(state, "session_factory", None)
        if gateway is None or factory is None:
            return {}
        with self._lock:
            now = self._clock()
            if self._at is not None and now - self._at < TTL_SECONDS:
                return self._held
            self._at = now
            try:
                with factory() as session:
                    self._held = read(session, gateway, datetime.now(UTC).date())
            except ClientError as exc:
                log.warning("agent spend metrics: the model gateway did not answer, the last numbers stand: %s", exc)
            return self._held

    def collect(self):
        held = self._fresh()
        if not held:
            return
        spend = GaugeMetricFamily(
            "kobo_agent_model_spend_dollars", "What an agent's model calls cost, this month so far and today",
            labels=["agent", "window"])
        limit = GaugeMetricFamily(
            "kobo_agent_model_spend_limit_dollars", "The monthly spend limit that applies to an agent", labels=["agent"])
        requests = GaugeMetricFamily(
            "kobo_agent_model_requests", "An agent's model calls this month, by outcome", labels=["agent", "outcome"])
        tokens = GaugeMetricFamily(
            "kobo_agent_model_tokens", "An agent's tokens this month, by kind", labels=["agent", "kind"])
        for name, line in sorted(held.items()):
            spend.add_metric([name, "month"], round(line["month"], 6))
            spend.add_metric([name, "today"], round(line["today"], 6))
            if line["limit"] is not None:
                limit.add_metric([name], float(line["limit"]))
            requests.add_metric([name, "ok"], line["ok"])
            requests.add_metric([name, "failed"], line["failed"])
            for kind, value in line["tokens"].items():
                tokens.add_metric([name, kind], value)
        yield from (spend, limit, requests, tokens)
