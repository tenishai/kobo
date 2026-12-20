"""agentgateway as the room's tool gateway (`kobo_api.agentgateway_admin`): the
contract with the file the gateway runs. Gate: which agent may call which tool."""

import pytest
import yaml

from kobo_api.agentgateway_admin import AgentGatewayAdmin, GatewayFile, subject
from kobo_api.clients import ClientError
from kobo_api.liminal_admin import GatewayGrant, TargetNotFound


class _Kubectl:
    """The two Secrets the room writes in the gateway's namespace."""

    def __init__(self):
        self.secrets: dict[str, dict[str, str]] = {}

    def secret_literals(self, namespace, name, *, missing_ok=False):
        return self.secrets.get(name, {})

    def apply_secret(self, namespace, name, literals, **_):
        self.secrets[name] = dict(literals)

    def annotate_pods(self, namespace, selector, annotations):
        pass

    def file(self) -> dict:
        return yaml.safe_load(self.secrets["agentgateway-config"]["config.yaml"])


CARRIER = "http://bab.bab.svc.cluster.local:8080"


def test_an_agent_may_call_a_tool_only_when_it_holds_the_scope_the_tool_sits_behind():
    """Gate (authorization): the gateway's rules are written from the room's
    grants, so each line here is an agent being let at a tool. A room with no
    grant lets nobody in (the gateway reads "no rules" as "everybody"). An
    agent holding every scope of a target may call every tool of it; one
    holding only the scope some tools are named behind gets those tools; one
    holding neither gets no rule for the target at all, and no rule for a
    target it was not given. Taking a grant back takes its rules with it."""
    kubectl = _Kubectl()
    admin = AgentGatewayAdmin(GatewayFile(kubectl, "agentgateway", carrier=CARRIER))

    admin.put_target("orders-mcp", {"url": "https://orders.example/mcp", "required_scope": "orders:write",
                                    "tool_scopes": {"get_order": "orders:read", "search_orders": "orders:read"},
                                    "credential_key": "TOKEN"})
    admin.put_target("docs-mcp", {"url": "https://docs.example", "required_scope": "docs:read"})
    rules = kubectl.file()["mcp"]["policies"]["mcpAuthorization"]["rules"]
    assert rules == ["false"]

    admin.grant(GatewayGrant(issuer="room", persona="reader", scopes=("orders:read",), allowed_handlers=("orders-mcp",)))
    admin.grant(GatewayGrant(issuer="room", persona="writer", scopes=("orders:read", "orders:write", "docs:read"),
                             allowed_handlers=("orders-mcp",)))
    admin.grant(GatewayGrant(issuer="room", persona="bystander", scopes=("billing:read",), allowed_handlers=None))
    rules = kubectl.file()["mcp"]["policies"]["mcpAuthorization"]["rules"]
    reader, writer = subject("reader"), subject("writer")
    assert reader == "system:serviceaccount:reader:agent-reader"
    assert rules == [
        f'jwt.sub == "{reader}" && mcp.tool.target == "orders-mcp" && mcp.tool.name in ["get_order", "search_orders"]',
        f'jwt.sub == "{writer}" && mcp.tool.target == "orders-mcp"',
    ]
    assert not any("bystander" in rule or "docs-mcp" in rule for rule in rules)
    assert [(g.persona, g.scopes, g.allowed_handlers) for g in admin.list_grants()] == [
        ("reader", ("orders:read",), ("orders-mcp",)),
        ("writer", ("docs:read", "orders:read", "orders:write"), ("orders-mcp",)),
        ("bystander", ("billing:read",), None)]

    admin.revoke("room", "writer")
    admin.revoke("room", "reader")
    assert kubectl.file()["mcp"]["policies"]["mcpAuthorization"]["rules"] == ["false"]


def test_the_gateway_holds_no_credential_and_knows_callers_by_their_own_cluster_token():
    """Wire shape: the file agentgateway runs. A caller is known by its own
    service-account token for the gateway's audience, checked strictly. A
    connected server is reached through the permission service, which is
    handed the caller's token and adds the credential itself, so the file
    carries none and no server's own address. With no permission service to
    carry the call, a target is its own address, called as written. What the
    room was told survives in a Secret of its own, so the file can be written
    again after a restart."""
    kubectl = _Kubectl()
    admin = AgentGatewayAdmin(GatewayFile(kubectl, "agentgateway", carrier=CARRIER))
    assert admin.put_target("orders-mcp", {"url": "https://orders.example/mcp", "required_scope": "orders:write",
                                           "credential_key": "TOKEN", "headers": {"X-Secret": "s3cret"}}) == {
        "name": "orders-mcp", "status": "ready"}
    doc = kubectl.file()
    assert doc["mcp"]["policies"]["jwtAuth"] == {
        "mode": "strict", "issuer": "https://kubernetes.default.svc.cluster.local", "audiences": ["agentgateway"],
        "jwks": {"file": "/jwks/jwks.json"}}
    assert (doc["mcp"]["prefixMode"], doc["mcp"]["failureMode"]) == ("always", "failOpen")
    assert doc["mcp"]["targets"] == [{"name": "orders-mcp", "mcp": {"host": f"{CARRIER}/mcp/orders"},
                                      "policies": {"backendAuth": {"passthrough": {}}}}]
    written = kubectl.secrets["agentgateway-config"]["config.yaml"]
    assert "orders.example" not in written and "s3cret" not in written and "TOKEN" not in written
    # Only what the rules need is kept of a target: never a header or a credential's name.
    assert admin.list_targets() == [{"name": "orders-mcp", "status": "live",
                                     "spec": {"url": "https://orders.example/mcp", "required_scope": "orders:write"}}]
    assert "s3cret" not in kubectl.secrets["agentgateway-room"]["state.json"]

    # A second room process starts from what the first one was told.
    again = AgentGatewayAdmin(GatewayFile(kubectl, "agentgateway", carrier=CARRIER))
    assert [t["name"] for t in again.list_targets()] == ["orders-mcp"]

    # No permission service: the server's own address, exactly as written, or the older form with /mcp put back.
    bare = _Kubectl()
    direct = AgentGatewayAdmin(GatewayFile(bare, "agentgateway"))
    direct.put_target("root-mcp", {"url": "https://tools.example"})
    direct.put_target("old-mcp", {"address": "https://old.example"})
    assert [t["mcp"]["host"] for t in bare.file()["mcp"]["targets"]] == ["https://old.example/mcp", "https://tools.example"]

    # What the gateway cannot serve is refused before anything is written.
    with pytest.raises(ClientError, match="cannot hold an underscore"):
        admin.put_target("my_tools-mcp", {"url": "https://x.example/mcp"})
    with pytest.raises(ClientError, match="has no address the gateway can call"):
        admin.put_target("empty-mcp", {"required_scope": "x:read"})
    with pytest.raises(TargetNotFound):
        admin.delete_target("never-mcp")
    assert admin.delete_target("orders-mcp") == {"removed": "orders-mcp"}
    assert kubectl.file()["mcp"]["targets"] == []
