"""A program that runs beside the room and calls its models with a key of its own
(`kobo_api.residents`): what it is handed, and what an admin can do about its spend."""

import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from kobo_api import model_providers, residents, spend_limits
from kobo_api.agentgateway_models import AgentGatewayModels, key_hash
from kobo_api.clients import ClientError, Clients
from kobo_api.config import Config, Resident
from kobo_api.main import create_app
from kobo_api.models import AuditLog, Base
from tests.test_agentgateway_models import _File, _Gateway

CHAT = Resident(name="chat", label="Chat", namespace="chat-app")


class _Kubectl:
    def __init__(self):
        self.secrets: dict[tuple[str, str], dict[str, str]] = {}
        self.writes = 0
        self.missing = False

    def secret_literals(self, namespace, name, *, missing_ok=False):
        return dict(self.secrets.get((namespace, name), {}))

    def apply_secret(self, namespace, name, literals, **_):
        if self.missing:
            raise ClientError("no such namespace")
        self.writes += 1
        self.secrets[(namespace, name)] = dict(literals)


@pytest.fixture
def room(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    class Room:
        file, metered, kubectl = _File(), _Gateway(), _Kubectl()
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        gateway = AgentGatewayModels(file, "http://gw", client=metered.client())
        clients = Clients(github=None, gojira=None, cloud=None, agent=None, kubectl=kubectl, models_gateway=gateway)
        config = Config(workdir=tmp_path / "work", allow_unauthenticated=True, home_person="me@example.com", admin_panel=True,
                        residents=[CHAT],
                        models_gateway_url="http://gw-llm", agentgateway_admin_url="http://gw")

        def sync(self, config=None):
            with self.sessions() as session:
                residents.sync(session, self.clients, config or self.config)

        def key(self):
            return self.file.state()["keys"].get("resident:chat")

        def secret(self):
            return self.kubectl.secrets[("chat-app", "chat-models")]

    room = Room()
    room.gateway.add_model(model_name="big", model_id="row:big", litellm_params={"model": "openai/big", "api_key": "provider-key"},
                           model_info={"label": "Big model"})
    return room


def test_a_resident_is_handed_a_key_and_the_models_and_both_are_kept_true(room):
    room.sync()
    first = room.secret()
    assert first["MODELS_GATEWAY_URL"] == "http://gw-llm"
    assert json.loads(first["models.json"]) == [{"name": "big", "label": "Big model"}]
    assert room.key()["hash"] == key_hash(first["MODELS_GATEWAY_KEY"]) and room.key()["models"] == ["big"]
    assert "provider-key" not in json.dumps(first)

    room.sync()
    assert room.kubectl.writes == 1   # nothing changed, so nothing is written

    # The room's models change: the same key, its models and the list beside it follow.
    room.gateway.add_model(model_name="small", model_id="row:small", litellm_params={"model": "openai/small"})
    room.gateway.delete_model("row:big")
    room.sync()
    assert room.secret()["MODELS_GATEWAY_KEY"] == first["MODELS_GATEWAY_KEY"]
    assert room.key()["models"] == ["small"] and json.loads(room.secret()["models.json"]) == [{"name": "small", "label": "small"}]

    # A Secret that holds another key than the gateway's (lost, or two replicas at once) is replaced.
    room.kubectl.secrets[("chat-app", "chat-models")]["MODELS_GATEWAY_KEY"] = "sk-stale"
    room.sync()
    assert room.key()["hash"] == key_hash(room.secret()["MODELS_GATEWAY_KEY"])

    # The gateway counts that new key from zero; what was spent this month still counts against the limit.
    room.metered.counted["resident:chat"] = 0.0
    room.metered.log.append((datetime.now(UTC).date().isoformat(), "resident:chat", 2.5))
    room.kubectl.secrets.clear()
    room.sync()
    assert room.gateway.key_budgets()["resident:chat"]["spend"] == 2.5

    # The config stops naming it: its key goes, and an agent's of the same name stays.
    room.gateway.mint_key("chat", ["small"], alias="agent:chat")
    room.sync(room.config.model_copy(update={"residents": []}))
    assert room.gateway.key_aliases() == {"agent:chat"}


def test_a_key_that_could_not_be_delivered_is_made_again_and_fails_nothing(room):
    room.kubectl.missing = True
    room.sync()
    assert room.kubectl.secrets == {}
    room.kubectl.missing = False
    room.sync()
    assert room.key()["hash"] == key_hash(room.secret()["MODELS_GATEWAY_KEY"])


def test_a_residents_spend_has_its_own_line_and_its_own_limit(room):
    """Wire shape: both admin spend routes list residents apart from the
    agents; one follows the room's limit until it has its own, and an agent
    with the same name is not touched by either."""
    room.sync()
    room.gateway.mint_key("chat", ["big"], alias="agent:chat")
    today = datetime.now(UTC).date().isoformat()
    room.metered.log += [(today, "resident:chat", 2.5), (today, "agent:chat", 1.0)]
    client = TestClient(create_app(room.sessions, config=room.config, clients=room.clients))
    put = lambda **body: client.put("/api/admin/spend/limits", json=body)
    line = lambda: client.get("/api/admin/spend/limits").json()["residents"]

    spend = client.get("/api/admin/spend").json()
    assert [(r["resident"], r["label"], r["cost"], r["removed"]) for r in spend["residents"]] == [("chat", "Chat", 2.5, False)]
    assert [(a["agent"], a["cost"]) for a in spend["agents"]] == [("chat", 1.0)] and spend["other"]["calls"] == 0

    assert put(limit=50).json() == {"failed": []}
    assert line() == [{"resident": "chat", "label": "Chat", "custom": False, "limit": 50.0, "spent": 2.5, "keyed": True, "on_gateway": True}]
    assert put(resident="chat", limit=5).json() == {"failed": []} and room.key()["max_budget"] == 5.0
    assert put(limit=75).json() == {"failed": []} and room.key()["max_budget"] == 5.0
    assert put(resident="chat", custom=True, limit=None).json() == {"failed": []} and room.key()["max_budget"] is None
    assert line()[0]["custom"] is True and line()[0]["limit"] is None
    assert put(resident="chat", custom=False).json() == {"failed": []} and room.key()["max_budget"] == 75.0
    assert room.file.state()["keys"]["agent:chat"]["max_budget"] is None

    assert put(resident="nobody", limit=5).status_code == 404
    assert put(resident="chat", agent="chat", limit=5).status_code == 422
    assert put(resident="chat", limit=0).status_code == 422

    with room.sessions() as session:
        rows = session.query(AuditLog).filter(AuditLog.action == "spend_limit.set").order_by(AuditLog.id).all()
        assert rows[1].summary == "Set chat's monthly spend limit to $5.00" and rows[1].agent_name is None


def test_a_failed_filler_does_not_keep_a_resident_from_its_key(room, monkeypatch):
    def broken(*_, **__):
        raise RuntimeError("filler broke")

    monkeypatch.setattr(model_providers, "sync_gateway", broken)
    with room.sessions() as session:
        result = model_providers.sync_from_session(session, room.clients, room.config)
    assert "filler broke" in result.failure
    assert room.key()["hash"] == key_hash(room.secret()["MODELS_GATEWAY_KEY"])


def test_a_resident_is_told_apart_from_an_agent_and_from_the_room(room, monkeypatch):
    """One may be named like an agent, or be named `room`: the answer and the audit line still say which."""
    room.config = room.config.model_copy(update={"residents": [Resident(name="room", namespace="chat-app")]})
    room.sync()
    client = TestClient(create_app(room.sessions, config=room.config, clients=room.clients))
    monkeypatch.setattr(spend_limits, "apply", lambda _gateway, wanted, *_: {name: "refused" for name in wanted})
    put = lambda **body: client.put("/api/admin/spend/limits", json=body).json()
    assert put(resident="room", limit=5) == {"failed": ["room (not an agent)"]}
    put(resident="room", custom=False)
    put(limit=9)
    with room.sessions() as session:
        rows = session.query(AuditLog).filter(AuditLog.action == "spend_limit.set").order_by(AuditLog.id).all()
    assert [r.summary for r in rows] == [
        "Set room's monthly spend limit to $5.00", "Put room back on the room's monthly spend limit",
        "Set the room's monthly spend limit to $9.00",
    ]


def test_two_residents_with_one_name_are_refused():
    with pytest.raises(ValidationError, match="same name"):
        Config(residents=[CHAT, CHAT])
