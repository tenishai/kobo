"""The move onto the room's tool gateway waits for the agent's token.

An agent's bundle names the file its identity token is read from. The runtime
fails every turn when that file is not there, so the room asks the deploy
platform for the token first and writes the gateway into a bundle only once
the agent's Deployment mounts it."""

from __future__ import annotations

from kobo_api import delivery, gateway_block
from kobo_api.composer import AGENTGATEWAY_TOKEN_FILE, wire_gateway_token
from kobo_api.config import Config
from kobo_api.kinds import KIND_CONTRACT
from kobo_api.models import Agent, AgentStatus

URL = "http://tools.shared-gateway.svc:8080/mcp"


def _deployment(contract: dict) -> dict:
    """A Deployment as the deploy platform renders `token_mounts`."""
    volumes, mounts = [], []
    for i, m in enumerate(contract.get("token_mounts") or []):
        source = {"serviceAccountToken": {"audience": m["audience"], "expirationSeconds": 3600, "path": "token"}}
        volumes.append({"name": f"token-{i}", "projected": {"sources": [source]}})
        mounts.append({"name": f"token-{i}", "mountPath": m["path"], "readOnly": True})
    return {"spec": {"template": {"spec": {"volumes": volumes, "containers": [{"name": "app", "volumeMounts": mounts}]}}}}


def test_an_agent_is_pointed_at_the_gateway_only_once_its_pod_holds_the_token(session_factory, tmp_path, monkeypatch):
    contract: dict = {"bundle_image": "r.example/agents/fred-bundle:current"}
    assert wire_gateway_token(contract) is True
    assert wire_gateway_token(contract) is False  # asked once, not twice
    token_dir = contract["token_mounts"][0]["path"]
    assert AGENTGATEWAY_TOKEN_FILE == f"{token_dir}/token"
    assert delivery.holds_gateway_token(_deployment({})) is False
    assert delivery.holds_gateway_token(_deployment(contract)) is True

    held = {"fred": False}
    asked, written = [], []
    stopped = {"spec": {"replicas": 0, "template": {"spec": {"containers": [{"name": "app"}]}}}}
    monkeypatch.setattr(
        delivery, "agent_deployment",
        lambda name: stopped if held[name] is None else _deployment(contract if held[name] else {}),
    )
    monkeypatch.setattr(gateway_block, "ask_for_token", lambda github, repo: asked.append(repo))
    monkeypatch.setattr(gateway_block, "commit_gateway", lambda github, repo, config: written.append(repo) or True)
    config = Config(workdir=tmp_path / "work", agentgateway_url=URL)
    with session_factory() as session:
        session.add(Agent(name="fred", persona="p", model_id="m", status=AgentStatus.READY, repo_full_name="acme/agent-fred"))
        session.commit()

        # No token in the pod: the platform is asked for it, the bundle is left alone,
        # and the room's connected servers stay on the gateway it had.
        assert gateway_block.everyone_moved(session, config) is False
        assert gateway_block.adopt_gateway(session, config, object()) == {"moved": 0, "already": 0, "failed": 0, "waiting": 1, "stopped": 0}
        assert (asked, written) == (["acme/agent-fred"], [])
        # Still none (the platform has not deployed yet): looked at, not asked again.
        assert gateway_block.adopt_gateway(session, config, object())["waiting"] == 1
        assert (asked, written) == (["acme/agent-fred"], [])
        # The Deployment mounts it: now the bundle names the gateway, once.
        held["fred"] = True
        assert gateway_block.adopt_gateway(session, config, object())["moved"] == 1
        assert gateway_block.adopt_gateway(session, config, object()) == {"moved": 0, "already": 0, "failed": 0, "waiting": 0, "stopped": 0}
        assert (asked, written) == (["acme/agent-fred"], ["acme/agent-fred"])
        assert gateway_block.everyone_moved(session, config) is True

        # An agent the deploy platform runs from a contract keeps no gojira.yaml:
        # its token is asked for by sending the contract again, once.
        session.add(Agent(name="wilma", persona="p", model_id="m", status=AgentStatus.READY, kind=KIND_CONTRACT,
                          repo_full_name="room/wilma", gojira_app_id=7))
        session.commit()
        held["wilma"], resent = False, []
        for _ in range(2):
            out = gateway_block.adopt_gateway(session, config, object(), resend_contract=lambda a: resent.append(a.name))
            assert out["waiting"] == 1 and out["failed"] == 0
        assert resent == ["wilma"] and asked == ["acme/agent-fred"]
        assert gateway_block.everyone_moved(session, config) is False

        # An agent somebody stopped is left alone: not asked, and not waited for.
        held["wilma"] = None
        out = gateway_block.adopt_gateway(session, config, object(), resend_contract=lambda a: resent.append(a.name))
        assert (out["stopped"], out["waiting"], out["failed"]) == (1, 0, 0) and resent == ["wilma"]
        assert gateway_block.everyone_moved(session, config) is True

        # An agent on a runtime from before the gateway block holds its token and still waits:
        # that runtime reads past the block, so the agent is not on the gateway yet.
        session.add(Agent(name="barney", persona="p", model_id="m", status=AgentStatus.READY,
                          repo_full_name="acme/agent-barney", built_runtime_image="r.example/daedalus-runtime:v0.15.0"))
        session.commit()
        held["barney"] = True
        assert gateway_block.adopt_gateway(session, config, object())["waiting"] == 1
        assert "acme/agent-barney" not in written and gateway_block.everyone_moved(session, config) is False
        session.get(Agent, session.query(Agent).filter_by(name="barney").one().id).built_runtime_image = (
            "r.example/daedalus-runtime:v0.16.1")
        session.commit()
        assert gateway_block.adopt_gateway(session, config, object())["moved"] == 1
        assert written[-1] == "acme/agent-barney" and gateway_block.everyone_moved(session, config) is True


def test_the_block_of_the_gateway_before_is_taken_out_once_the_room_stops_naming_it(session_factory, tmp_path, monkeypatch):
    """An agent moved while the room named both gateways keeps the first one's block. When the
    room stops naming that gateway the agent is visited once more, its bundle is written without
    the block, and it never stops counting as moved in between."""
    contract: dict = {}
    wire_gateway_token(contract)
    written = []
    monkeypatch.setattr(delivery, "agent_deployment", lambda name: _deployment(contract))
    monkeypatch.setattr(
        gateway_block, "commit_gateway",
        lambda github, repo, config, message="": written.append((repo, bool(config.liminal_url), message)) or True)
    both = Config(workdir=tmp_path / "work", agentgateway_url=URL, liminal_url="http://first.gateway.svc:8080")
    alone = Config(workdir=tmp_path / "work", agentgateway_url=URL)
    with session_factory() as session:
        session.add(Agent(name="fred", persona="p", model_id="m", status=AgentStatus.READY, repo_full_name="acme/agent-fred"))
        session.commit()
        assert gateway_block.adopt_gateway(session, both, object())["moved"] == 1
        assert gateway_block.adopt_gateway(session, both, object())["moved"] == 0 and len(written) == 1

        assert gateway_block.everyone_moved(session, alone) is True
        assert gateway_block.adopt_gateway(session, alone, object())["moved"] == 1
        assert written[-1] == ("acme/agent-fred", False, "kobo: the room no longer names its first tool gateway")
        assert gateway_block.everyone_moved(session, alone) is True
        nothing = {"moved": 0, "already": 0, "failed": 0, "waiting": 0, "stopped": 0}
        assert gateway_block.adopt_gateway(session, alone, object()) == nothing and len(written) == 2
