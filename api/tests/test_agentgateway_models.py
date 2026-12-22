"""agentgateway as the room's model gateway (`kobo_api.agentgateway_models`): the
contract with the gateway's file, its request log and its budget counts."""

import copy
import json
import threading
from datetime import date

import httpx

from kobo_api import agentgateway_models as mod
from kobo_api.agentgateway_admin import GATEWAY_PODS, GatewayFile
from kobo_api.agentgateway_models import (
    NO_LIMIT,
    AgentGatewayModels,
    activity_rows,
    ceiling,
    key_entry,
)


class _File:
    """The room's kept state for the gateway, in memory."""

    def __init__(self):
        self.lock = threading.Lock()
        self._state = {"models": {}, "keys": {}}

    def state(self):
        return copy.deepcopy(self._state)

    def write(self, state):
        self._state = copy.deepcopy(state)


class _Gateway:
    """The gateway's admin answers: what each key's count reads, and its request log by day."""

    def __init__(self):
        self.counted: dict[str, float] = {}
        self.log: list[tuple[str, str, float]] = []
        self.refuse_listing = 0   # how many times a new key is still refused
        self.listings = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            self.listings += 1
            if self.refuse_listing:
                self.refuse_listing -= 1
                return httpx.Response(401, text="authentication failed")
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/budgets/status":
            return httpx.Response(200, json={"budgets": [
                {"name": "monthly", "apiKeyName": alias, "usage": {"used": used}} for alias, used in self.counted.items()]})
        body = json.loads(request.content)
        start, end = body["timeRange"]["from"][:10], body["timeRange"]["to"][:10]
        return httpx.Response(200, json={"buckets": [
            {"start": f"{day}T00:00:00Z", "group": {"agw.api_key.name": alias, "requestModel": "m"}, "cost": cost, "requests": 1}
            for day, alias, cost in self.log if start <= day < end]})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))


def test_a_monthly_limit_means_the_calendar_month_on_a_count_that_never_resets():
    """The gateway has no calendar month and starts a count at zero when its
    limit is first written. The room keeps one count per key that never
    resets and writes the limit on its scale: what the count read when the
    month began, plus the limit. So a limit set mid-month counts what was
    already spent, a key from before the count was kept is based on the
    request log, a key already over is stopped, and the month's turn moves
    the limit without touching the count."""
    gateway, file = _Gateway(), _File()
    room = AgentGatewayModels(file, "http://gw", client=gateway.client())
    room.mint_key("sakura", ["m"], alias="agent:sakura")
    key = file.state()["keys"]["agent:sakura"]
    assert ceiling(key) == NO_LIMIT and "window" not in key_entry("agent:sakura", key)["budgets"][0]
    assert room.rebase(date(2026, 12, 19)) == []   # the gateway has not loaded the key yet
    gateway.counted["agent:sakura"] = 0.0
    assert room.rebase(date(2026, 12, 19)) == ["agent:sakura"]

    gateway.counted["agent:sakura"] = 0.02
    gateway.log.append(("2026-12-10", "agent:sakura", 0.02))
    room.set_key_budget("agent:sakura", 0.03)
    assert ceiling(file.state()["keys"]["agent:sakura"]) == 0.03
    assert room.key_budgets()["agent:sakura"]["spend"] == 0.02

    gateway.counted["agent:sakura"] = 0.03   # December ends at its limit; January starts there
    assert room.rebase(date(2027, 1, 1)) == ["agent:sakura"]
    january = file.state()["keys"]["agent:sakura"]
    assert january["base"] == 0.03 and ceiling(january) == 0.06
    assert room.rebase(date(2027, 1, 1)) == []

    room.mint_key("sakura", ["m"], alias="agent:sakura", max_budget=0.03)   # a new key mid-month keeps the base
    assert file.state()["keys"]["agent:sakura"]["base"] == 0.03


def test_a_model_is_added_to_a_key_without_a_new_key():
    """A helper model goes onto the key an agent already holds: the same key, one more model
    it may call, and nothing for a name the gateway holds no key under."""
    gateway, file = _Gateway(), _File()
    room = AgentGatewayModels(file, "http://gw", client=gateway.client())
    room.mint_key("sakura", ["m"], alias="agent:sakura")
    before = file.state()["keys"]["agent:sakura"]

    assert room.allow_key_model("agent:sakura", "helper") is True
    after = file.state()["keys"]["agent:sakura"]
    assert (after["models"], after["hash"]) == (["helper", "m"], before["hash"])
    assert key_entry("agent:sakura", after)["allowedModels"] == ["helper", "m"]
    assert room.allow_key_model("agent:nobody", "helper") is False


def test_a_new_key_is_handed_over_once_the_gateway_honours_it(monkeypatch):
    """The gateway learns a key by re-reading its file. The room asks for the
    model list with the new key until it is no longer refused, so an agent
    never starts on a key its first calls would be refused with."""
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    gateway, file = _Gateway(), _File()
    gateway.refuse_listing = 2
    room = AgentGatewayModels(file, "http://gw", llm_url="http://gw-llm", client=gateway.client())
    key = room.mint_key("ume", ["m"], alias="agent:ume")
    assert key.startswith("sk-") and gateway.listings == 3


def test_writing_the_gateways_file_nudges_its_pods_to_read_it_now():
    """A mounted file reaches a pod when the cluster next refreshes it; a
    changed annotation makes that at once. A room that may not touch the
    pods still writes the file."""
    from kobo_api.clients import ClientError

    class Kubectl:
        def __init__(self, refuse=False):
            self.secrets, self.stamped, self.refuse = {}, [], refuse

        def secret_literals(self, namespace, name, *, missing_ok=False):
            return self.secrets.get(name, {})

        def apply_secret(self, namespace, name, literals, **_):
            self.secrets[name] = dict(literals)

        def annotate_pods(self, namespace, selector, annotations):
            if self.refuse:
                raise ClientError("forbidden")
            self.stamped.append((namespace, selector, sorted(annotations)))

    kubectl = Kubectl()
    GatewayFile(kubectl, "agentgateway").write({"targets": {}, "grants": [], "models": {}, "keys": {}})
    assert kubectl.stamped == [("agentgateway", GATEWAY_PODS, ["kobo.dev/config-written"])]
    refused = Kubectl(refuse=True)
    GatewayFile(refused, "agentgateway").write({"targets": {}, "grants": [], "models": {}, "keys": {}})
    assert "agentgateway-config" in refused.secrets


def test_a_request_that_named_no_model_counts_only_when_it_was_refused():
    """The Usage pane reads the gateway's request log. A request with no model
    in it is not a model call (the room's own check of a new key is one);
    one that was refused, such as a call stopped at the key's limit, is a
    failed call a person must see."""
    day = "2026-12-19T00:00:00Z"
    rows = activity_rows([
        {"start": day, "group": {"agw.api_key.name": "agent:ume", "requestModel": "m"}, "requests": 2, "cost": 0.5, "inputTokens": 10},
        {"start": day, "group": {"agw.api_key.name": "agent:ume", "requestModel": None}, "requests": 3, "errors": 0},
        {"start": day, "group": {"agw.api_key.name": "agent:ume", "requestModel": None}, "requests": 4, "errors": 4},
        {"start": day, "group": {"agw.api_key.name": None, "requestModel": None}, "requests": 9, "errors": 9},
    ])
    mine = rows[0]["breakdown"]["api_keys"]["agent:ume"]["metrics"]
    assert (mine["api_requests"], mine["failed_requests"], mine["spend"]) == (6, 4, 0.5)
    assert list(rows[0]["breakdown"]["models"]) == ["m"]
