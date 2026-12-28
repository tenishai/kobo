"""agentgateway (standalone) as the room's model gateway.

The room drives its model gateway through one interface
(`kobo_api.clients.ModelsGatewayClient`, written for a LiteLLM proxy): which
models it serves, one key per agent that may call some of them, a monthly
limit on what a key spends, and what was metered. This module answers that
interface for agentgateway, which is configured by a file: the models and
keys go into the same kept state and the same file as the tool side
(`kobo_api.agentgateway_admin.GatewayFile`), and what was metered is read
from the gateway's own request log.

How the room's words map onto the gateway's:

- **A model** arrives as LiteLLM settings (`litellm_params`). It becomes one
  `llm.models[]` entry: the name agents ask for, the provider, and the
  provider's own settings (`model_entry`). A provider this module cannot
  translate is refused, so the Models page says so.
- **A key** is made here and handed back once. The file holds only its
  SHA-256, the names of the models it may call, and its limit.
- **A limit** is dollars per calendar month. The gateway has no calendar
  month: its windows are fixed lengths on its own clock, and a count starts
  at zero when its limit is first written. So every key carries one count
  that never resets, and the room writes the limit on that count's scale:
  what the count read when the month began (`base`), plus the month's
  limit. `rebase` moves `base` when the month turns (`month_loop`).
- **What was metered** is the gateway's request log, summed by day, by key
  and by model (`daily_activity`), in the shape the room already reads.

The gateway has no call to change what a key has counted, and the room
needs none: `base` does that work (`set_key_spend` is a no-op).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx

from kobo_api.clients import ClientError

log = logging.getLogger(__name__)

LLM_PORT = 4000
ADMIN_PORT = 15000
DATABASE = "/data/agentgateway.db"
KEY_ATTRIBUTE = "agw.api_key.name"
BUDGET_NAME = "monthly"
# A key with no limit still carries the count, under a limit nothing reaches.
NO_LIMIT = 1_000_000_000.0
# The smallest limit the gateway takes: a key already over its month's limit is written this.
SPENT_OUT = 0.000001
MONTH_LOOP_INTERVAL_S = 120.0
# How long a new key is waited for: the gateway honours it once it has re-read its file.
KEY_WAIT_S = 45.0
# Hosted APIs that also answer in the OpenAI shape, by host, and the gateway's own name for each.
NATIVE_HOSTS = {"api.anthropic.com": "anthropic", "api.openai.com": "openAI"}
# LiteLLM's marker for "this endpoint takes no key" (`kobo_api.self_hosted.NO_AUTH_KEY`).
NO_AUTH_KEYS = {"", "none", "no-auth", "sk-no-auth", "EMPTY"}


def key_hash(key: str) -> str:
    return "sha256:" + hashlib.sha256(key.encode()).hexdigest()


def model_entry(model_name: str, params: dict[str, Any]) -> dict[str, Any]:
    """One `llm.models[]` entry for a model the room registered with LiteLLM
    settings. The part of `model` before the first `/` is LiteLLM's route and
    names the provider; the rest is what the provider calls the model."""
    route, _, upstream = str(params.get("model") or "").partition("/")
    if not upstream:
        raise ClientError(f"{model_name} names no provider (a model is `<provider>/<name>`)")
    api_key = str(params.get("api_key") or "")
    out: dict[str, Any] = {"name": model_name}
    settings: dict[str, Any] = {"model": upstream}
    if route == "openai":
        # An endpoint in the OpenAI shape. A provider the gateway knows natively is named
        # as itself, so its calls are priced from the gateway's own list.
        host = urlparse(str(params.get("api_base") or "")).hostname or ""
        if host in NATIVE_HOSTS:
            out["provider"] = NATIVE_HOSTS[host]
        else:
            out["provider"] = "openAI"
            if params.get("api_base"):
                settings["baseUrl"] = str(params["api_base"]).rstrip("/")
    elif route == "anthropic":
        out["provider"] = "anthropic"
    elif route in ("vertex_ai", "vertex_ai_beta"):
        out["provider"] = "vertex"
        settings["vertexProject"] = str(params.get("vertex_project") or "")
        settings["vertexRegion"] = str(params.get("vertex_location") or "")
    elif route == "bedrock":
        # The gateway signs with the AWS identity its own pod holds. A role per account
        # (`aws_role_name`), which a LiteLLM deployment can name, has no field here.
        out["provider"] = "bedrock"
        settings["awsRegion"] = str(params.get("aws_region_name") or "")
    elif route == "gemini":
        out["provider"] = "gemini"
    else:
        raise ClientError(f"this gateway has no provider for {route!r} models")
    if api_key and api_key not in NO_AUTH_KEYS:
        settings["apiKey"] = api_key
    out["params"] = settings
    # LiteLLM merges `extra_body` into every request; the gateway's word for that is `defaults`.
    if isinstance(params.get("extra_body"), dict) and params["extra_body"]:
        out["defaults"] = dict(params["extra_body"])
    return out


def key_entry(alias: str, key: dict[str, Any]) -> dict[str, Any]:
    return {
        "keyHash": key["hash"], "metadata": {"name": alias}, "allowedModels": list(key.get("models") or []),
        # No window: the count never resets, and `ceiling` is where on it this month's limit falls.
        "budgets": [{"name": BUDGET_NAME, "limit": {"unit": "USD", "amount": ceiling(key)}, "onBudgetExceeded": "Block"}],
    }


def ceiling(key: dict[str, Any]) -> float:
    """Where the key's never-reset count must stop: what it read when the
    month began, plus the month's limit."""
    if key.get("max_budget") is None:
        return NO_LIMIT
    return max(round(float(key.get("base") or 0.0) + float(key["max_budget"]), 6), SPENT_OUT)


def this_month(today: date | None = None) -> str:
    return (today or datetime.now(UTC).date()).isoformat()[:7]


def sections(state: dict[str, Any]) -> dict[str, Any]:
    """The `config` and `llm` parts of the gateway's file."""
    models = state.get("models") or {}
    keys = state.get("keys") or {}
    return {
        # The request log and the budgets' counts live here. The admin address is opened
        # inside the cluster so the room can read them; the gateway's NetworkPolicy admits the room alone.
        "config": {"adminAddr": f"0.0.0.0:{ADMIN_PORT}", "database": {"url": DATABASE}},
        "llm": {
            "port": LLM_PORT,
            "policies": {"apiKey": {"mode": "strict", "keys": [key_entry(alias, keys[alias]) for alias in sorted(keys)]}},
            "models": [model_entry(m["model_name"], m["litellm_params"]) for _, m in sorted(models.items())],
        },
    }


def _day(stamp: str) -> str:
    return str(stamp)[:10]


def _metrics(bucket: dict[str, Any]) -> dict[str, Any]:
    return {
        "spend": float(bucket.get("cost") or 0.0),
        "api_requests": int(bucket.get("requests") or 0),
        "failed_requests": int(bucket.get("errors") or 0),
        "prompt_tokens": int(bucket.get("inputTokens") or 0),
        "completion_tokens": int(bucket.get("outputTokens") or 0),
        "cache_read_input_tokens": int(bucket.get("cacheReadTokens") or 0),
    }


def _plus(total: dict[str, Any], more: dict[str, Any]) -> dict[str, Any]:
    return {key: total.get(key, 0) + more.get(key, 0) for key in more}


def activity_rows(buckets: list[dict[str, Any]]) -> list[dict]:
    """The gateway's buckets (one per day, key and model) as the rows the room
    reads: one per day, with the calls under each key and, under each model,
    under each key again. A call made with no key the gateway knew has no
    line, as it has none at a LiteLLM gateway."""
    days: dict[str, dict] = {}
    for bucket in buckets:
        group = bucket.get("group") or {}
        alias = group.get(KEY_ATTRIBUTE)
        if not alias:
            continue
        got = _metrics(bucket)
        model = group.get("requestModel")
        if not model:
            # A request that named no model is not a model call (the room's own check of a
            # new key is one). It counts only when it was refused: a call stopped at the
            # key's limit never reaches a model either, and that one a person must see.
            got = {**got, "api_requests": got["failed_requests"]}
            if not got["failed_requests"]:
                continue
        row = days.setdefault(_day(bucket.get("start") or ""), {"metrics": {}, "breakdown": {"api_keys": {}, "models": {}}})
        row["metrics"] = _plus(row["metrics"], got) if row["metrics"] else dict(got)
        mine = row["breakdown"]["api_keys"].setdefault(alias, {"metadata": {"key_alias": alias}, "metrics": {}})
        mine["metrics"] = _plus(mine["metrics"], got) if mine["metrics"] else dict(got)
        if model:
            by_key = row["breakdown"]["models"].setdefault(model, {"api_key_breakdown": {}})["api_key_breakdown"]
            there = by_key.setdefault(alias, {"metadata": {"key_alias": alias}, "metrics": {}})
            there["metrics"] = _plus(there["metrics"], got) if there["metrics"] else dict(got)
    return [{"date": day, **days[day]} for day in sorted(days)]


class AgentGatewayModels:
    """`ModelsGatewayClient`, answered for agentgateway standalone."""

    def __init__(self, file, admin_url: str, *, llm_url: str = "", client: httpx.Client | None = None,
                 key_wait_s: float = KEY_WAIT_S):
        self._file = file
        self._admin = admin_url.rstrip("/")
        # Where agents call their models: a new key is tried here until the gateway honours it.
        self._llm = llm_url.rstrip("/")
        self._key_wait_s = key_wait_s
        self._client = client or httpx.Client(timeout=15.0)

    # ---- the gateway's own answers -------------------------------------------

    def _ask(self, method: str, path: str, what: str, body: dict | None = None) -> dict:
        try:
            resp = self._client.request(method, f"{self._admin}{path}", json=body)
        except httpx.HTTPError as exc:
            raise ClientError(f"the model gateway did not answer ({what}): {exc.__class__.__name__}") from exc
        if resp.status_code != 200:
            raise ClientError(f"the model gateway answered HTTP {resp.status_code} ({what})")
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def ready(self) -> bool:
        try:
            self._ask("GET", "/api/budgets/status", "ready")
        except ClientError:
            return False
        return True

    def version(self) -> str | None:
        # The gateway's admin address states no release.
        return None

    # ---- models -------------------------------------------------------------

    def list_models(self) -> list[dict]:
        return [
            {"model_name": m["model_name"], "litellm_params": dict(m["litellm_params"]),
             "model_info": {**(m.get("model_info") or {}), "id": model_id}}
            for model_id, m in sorted(self._file.state()["models"].items())
        ]

    def add_model(self, *, model_name: str, model_id: str, litellm_params: dict, model_info: dict | None = None) -> None:
        model_entry(model_name, litellm_params)  # refused here, before anything is kept
        with self._file.lock:
            state = self._file.state()
            state["models"][model_id] = {"model_name": model_name, "litellm_params": dict(litellm_params),
                                         "model_info": dict(model_info or {})}
            self._file.write(state)

    def delete_model(self, model_id: str) -> bool:
        with self._file.lock:
            state = self._file.state()
            if model_id not in state["models"]:
                return False
            del state["models"][model_id]
            self._file.write(state)
        return True

    # ---- keys ---------------------------------------------------------------

    def mint_key(
        self, agent: str, models: list[str], *, alias: str, max_budget: float | None = None, spent: float = 0.0
    ) -> str:
        key = "sk-" + secrets.token_urlsafe(36)
        with self._file.lock:
            state = self._file.state()
            # A key that replaces one keeps its name, so the gateway's count for it goes on
            # and so does where this month began on it. A new name has no month yet: the
            # gateway may still hold a count from an agent that had the name before, so
            # `rebase` reads it once the gateway has loaded the key.
            before = state["keys"].get(alias) or {}
            state["keys"][alias] = {"agent": agent, "models": sorted(models), "hash": key_hash(key), "max_budget": max_budget,
                                    "base": before.get("base", 0.0), "month": before.get("month")}
            self._file.write(state)
        self._wait_for_key(alias, key)
        return key

    def _wait_for_key(self, alias: str, key: str) -> None:
        """Wait until the gateway honours `key`. It learns a key by re-reading
        its file, which takes a moment, and an agent handed its key before
        then has its first model calls refused. Asking for the model list is
        the test: it costs nothing and is not a model call. A gateway that
        never answers is logged and not waited on forever; the key is good
        once the file is read."""
        if not self._llm:
            return
        ends = time.monotonic() + self._key_wait_s
        while True:
            try:
                status = self._client.get(f"{self._llm}/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code
            except httpx.HTTPError:
                status = None
            if status is not None and status not in (401, 403):
                return
            if time.monotonic() >= ends:
                log.warning("the model gateway did not honour the new key for %s within %.0f s", alias, self._key_wait_s)
                return
            time.sleep(1.0)

    def revoke_key(self, alias: str) -> bool:
        with self._file.lock:
            state = self._file.state()
            if alias not in state["keys"]:
                return False
            del state["keys"][alias]
            self._file.write(state)
        return True

    def key_aliases(self) -> set[str]:
        return set(self._file.state()["keys"])

    def keep_key(self, alias: str, key: str, models: list[str]) -> bool:
        """Have the key filed under `alias` call exactly `models`. False, with
        nothing changed, when `key` is not the one filed there: whoever holds
        it needs a new one."""
        with self._file.lock:
            state = self._file.state()
            held = state["keys"].get(alias)
            if held is None or held.get("hash") != key_hash(key):
                return False
            if held.get("models") != sorted(models):
                held["models"] = sorted(models)
                self._file.write(state)
        return True

    def _counted(self) -> dict[str, float]:
        """What each key's never-reset count reads, by key name."""
        return {
            str(b.get("apiKeyName")): float((b.get("usage") or {}).get("used") or 0.0)
            for b in self._ask("GET", "/api/budgets/status", "budgets").get("budgets") or []
            if b.get("name") == BUDGET_NAME
        }

    def _spent_since(self, start: str, today: date) -> dict[str, float]:
        """Dollars by key name from `start` through today, from the request log."""
        spent: dict[str, float] = {}
        for row in self.daily_activity(start, today.isoformat()):
            for alias, got in row["breakdown"]["api_keys"].items():
                spent[alias] = spent.get(alias, 0.0) + float(got["metrics"].get("spend") or 0.0)
        return spent

    def rebase(self, today: date | None = None, *, only: str | None = None) -> list[str]:
        """Put each key's `base` at what its count read when this month began:
        the count now, less what the request log says it spent this month. A
        key already based this month is left alone, and so is one the gateway
        has not loaded yet (it has no count to read; the next round has).
        Answers the keys moved. Raises `ClientError` when the gateway cannot
        say; nothing is written."""
        today = today or datetime.now(UTC).date()
        month = this_month(today)
        with self._file.lock:
            state = self._file.state()
            due = [a for a, k in state["keys"].items() if k.get("month") != month and only in (None, a)]
            if not due:
                return []
            counted, spent = self._counted(), self._spent_since(f"{month}-01", today)
            due = [a for a in due if a in counted]
            if not due:
                return []
            for alias in due:
                state["keys"][alias]["base"] = round(counted.get(alias, 0.0) - spent.get(alias, 0.0), 6)
                state["keys"][alias]["month"] = month
            self._file.write(state)
        return due

    def key_budgets(self) -> dict[str, dict]:
        keys = self._file.state()["keys"]
        counted: dict[str, float] = {}
        try:
            counted = self._counted()
        except ClientError as exc:
            log.warning("could not read what each key has spent: %s", exc)
        return {
            alias: {"id": alias, "max_budget": key.get("max_budget"), "monthly": True,
                    "spend": round(max(counted.get(alias, 0.0) - float(key.get("base") or 0.0), 0.0), 6)}
            for alias, key in keys.items()
        }

    def set_key_spend(self, key_id: str, spend: float) -> None:
        """Nothing to do: the gateway keeps its own count, and `base` says where the month began on it."""

    def set_key_budget(self, key_id: str, max_budget: float | None) -> None:
        if key_id not in self._file.state()["keys"]:
            raise ClientError(f"the model gateway holds no key named {key_id}")
        # A key from before the count was kept, or one the month turned on: based first, so
        # the limit lands on this month's spend and not on the count's whole life.
        self.rebase(only=key_id)
        with self._file.lock:
            state = self._file.state()
            if key_id not in state["keys"]:
                raise ClientError(f"the model gateway holds no key named {key_id}")
            state["keys"][key_id]["max_budget"] = max_budget
            self._file.write(state)

    def allow_key_model(self, alias: str, model: str) -> bool:
        with self._file.lock:
            state = self._file.state()
            key = state["keys"].get(alias)
            if key is None:
                return False
            models = list(key.get("models") or [])
            if model not in models:
                key["models"] = sorted([*models, model])
                self._file.write(state)
        return True

    # ---- what was metered -----------------------------------------------------

    def daily_activity(self, start_date: str, end_date: str) -> list[dict]:
        after = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
        summary = self._ask("POST", "/api/logs/analytics/summary", "usage", {
            "timeRange": {"from": f"{start_date}T00:00:00Z", "to": f"{after}T00:00:00Z"},
            "bucketSeconds": 86400,
            "groupBy": [{"field": "attributes", "key": KEY_ATTRIBUTE}, {"field": "requestModel"}],
        })
        return activity_rows([b for b in summary.get("buckets") or [] if isinstance(b, dict)])


async def month_loop(app: Any, *, interval_s: float = MONTH_LOOP_INTERVAL_S) -> None:
    """Moves every key's limit onto the new month soon after it begins, and
    bases a new key once the gateway has loaded it. Until the month's move, a
    key that reached last month's limit stays stopped, never the other way
    round. A room on another model gateway has nothing to move."""
    while True:
        gateway = getattr(getattr(app.state, "clients", None), "models_gateway", None)
        if isinstance(gateway, AgentGatewayModels):
            try:
                moved = await asyncio.to_thread(gateway.rebase)
                if moved:
                    log.warning("spend limits moved onto the new month for %d key(s)", len(moved))
            except Exception as exc:  # noqa: BLE001 - the next round tries again
                log.warning("could not move spend limits onto the new month: %s", exc)
        await asyncio.sleep(interval_s)
