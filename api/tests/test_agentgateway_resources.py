"""agentgateway on Kubernetes as the room's tool gateway
(`kobo_api.agentgateway_resources`): the contract with the objects the room
writes beside a Gateway it does not own, and with a room that still names the
gateway it had (`kobo_api.gateway_pair`). Gate: which agent may call which
tool, and the room touching nothing that is not its own."""

import json

import pytest

from kobo_api import admin_integrations as ai
from kobo_api.agentgateway_admin import AgentGatewayAdmin, subject
from kobo_api.agentgateway_resources import (
    AGENT_LABEL,
    BACKENDS,
    NAME,
    OWNED,
    POLICIES,
    GatewayResources,
)
from kobo_api.clients import ClientError
from kobo_api.gateway_pair import GatewayPair
from kobo_api.liminal_admin import GatewayGrant, TargetNotFound
from kobo_api.models import AdminIntegration

CARRIER = "http://bab.bab.svc.cluster.local:8080"
ISSUER = "https://cluster.example/issuer"
KEYS = {"keys": [{"kid": "one", "kty": "RSA"}]}
RESOURCE = {"AgentgatewayPolicy": POLICIES, "AgentgatewayBackend": BACKENDS, "HTTPRoute": "httproutes"}


class _Cluster:
    """The room's Secret and the objects in its namespace, kept by kind and name."""

    def __init__(self):
        self.secrets: dict[str, dict[str, str]] = {}
        self.objects: dict[tuple[str, str], dict] = {}
        self.deleted: list[tuple[str, str]] = []

    def secret_literals(self, namespace, name, *, missing_ok=False):
        return self.secrets.get(name, {})

    def apply_secret(self, namespace, name, literals, **_):
        self.secrets[name] = dict(literals)

    def raw(self, path):
        return json.dumps({"issuer": ISSUER} if path.endswith("openid-configuration") else KEYS)

    def apply_objects(self, objects):
        for obj in objects:
            assert obj["metadata"]["namespace"] == "room-gateway", obj["metadata"]
            self.objects[(RESOURCE[obj["kind"]], obj["metadata"]["name"])] = obj

    def names_labelled(self, namespace, resource, selector):
        wanted = [part.split("=") for part in selector.split(",")]
        return [
            name for (kind, name), obj in self.objects.items()
            if kind == resource and all(
                (obj["metadata"].get("labels") or {}).get(part[0]) == part[1] if len(part) == 2
                else part[0] in (obj["metadata"].get("labels") or {})
                for part in wanted
            )
        ]

    def delete_named(self, namespace, resource, names):
        for name in names:
            self.deleted.append((resource, name))
            self.objects.pop((resource, name), None)


def _admin(cluster: _Cluster, **more) -> AgentGatewayAdmin:
    return AgentGatewayAdmin(GatewayResources(
        cluster, "room-gateway", gateway="shared/main", path="/room/mcp", carrier=CARRIER, **more))


def test_the_room_attaches_to_a_gateway_it_does_not_own_and_writes_only_its_own_objects():
    """Gate (authorization) and ownership: the room is told which Gateway to
    use and never writes one. Everything it writes is in its own namespace and
    carries its mark. Callers are checked on the room's route, not on the
    Gateway, where a rule would reach other teams' traffic. With no grant the
    one rule says nobody; an agent's grant is one policy of its own holding the
    same rules the standalone driver writes; the agent's token is passed on to
    the permission service, which holds the credential."""
    cluster = _Cluster()
    admin = _admin(cluster, listener="internal", hostname="tools.example")

    admin.put_target("notes-mcp", {"url": "https://notes.example/mcp", "required_scope": "notes:write",
                                   "tool_scopes": {"search": "notes:read"}})
    admin.grant(GatewayGrant(issuer="room", persona="fred", scopes=("notes:read",), allowed_handlers=("notes-mcp",)))

    kinds = sorted({kind for kind, _ in cluster.objects})
    assert kinds == [BACKENDS, POLICIES, "httproutes"]  # no Gateway, no class, nothing else
    assert all(obj["metadata"]["labels"].items() >= OWNED.items() for obj in cluster.objects.values())

    route = cluster.objects[("httproutes", NAME)]["spec"]
    assert route["parentRefs"] == [{"name": "main", "namespace": "shared", "sectionName": "internal"}]
    assert route["hostnames"] == ["tools.example"]
    assert route["rules"][0]["matches"] == [{"path": {"type": "PathPrefix", "value": "/room/mcp"}}]

    token = cluster.objects[(POLICIES, f"{NAME}-token")]["spec"]
    assert token["targetRefs"] == [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": NAME}]
    provider = token["traffic"]["jwtAuthentication"]["providers"][0]
    assert provider["issuer"] == ISSUER and json.loads(provider["jwks"]["inline"]) == KEYS

    target = cluster.objects[(BACKENDS, NAME)]["spec"]["mcp"]["targets"][0]
    assert target == {"name": "notes-mcp", "static": {
        "host": "bab.bab.svc.cluster.local", "port": 8080, "path": "/mcp/notes", "protocol": "StreamableHTTP",
        "policies": {"auth": {"passthrough": {}}},
    }}

    def rules(name):
        return cluster.objects[(POLICIES, name)]["spec"]["backend"]["mcp"]["authorization"]["policy"]["matchExpressions"]

    assert rules(f"{NAME}-nobody") == ["false"]
    fred = f"{NAME}-agent-fred"
    assert rules(fred) == [f'jwt.sub == "{subject("fred")}" && mcp.tool.target == "notes-mcp" && mcp.tool.name in ["search"]']
    assert cluster.objects[(POLICIES, fred)]["metadata"]["labels"][AGENT_LABEL] == "fred"


def test_the_room_removes_only_what_it_made():
    """Ownership: a revoked agent's policy goes, and so does the room's backend
    when its last server is disconnected. Another team's policy and backend in
    the same namespace, and the room's own token and nobody rules, stay."""
    cluster = _Cluster()
    theirs = {"apiVersion": "agentgateway.dev/v1alpha1", "kind": "AgentgatewayPolicy",
              "metadata": {"name": "someone-elses", "namespace": "room-gateway", "labels": {AGENT_LABEL: "fred"}}}
    cluster.objects[(POLICIES, "someone-elses")] = theirs
    cluster.objects[(BACKENDS, "their-backend")] = {"metadata": {"name": "their-backend", "namespace": "room-gateway"}}
    admin = _admin(cluster)
    admin.put_target("notes-mcp", {"url": "https://notes.example/mcp", "required_scope": "notes:read"})
    admin.grant(GatewayGrant(issuer="room", persona="fred", scopes=("notes:read",), allowed_handlers=None))
    assert (POLICIES, f"{NAME}-agent-fred") in cluster.objects

    admin.revoke("room", "fred")
    admin.delete_target("notes-mcp")

    assert cluster.deleted == [(POLICIES, f"{NAME}-agent-fred"), (BACKENDS, NAME)]
    assert cluster.objects[(POLICIES, "someone-elses")] is theirs and (BACKENDS, "their-backend") in cluster.objects
    assert {name for kind, name in cluster.objects if kind == POLICIES} == {"someone-elses", f"{NAME}-token", f"{NAME}-nobody"}


class _FirstGateway:
    """The gateway the room had: what it holds, and a write it can be made to refuse."""

    def __init__(self):
        self.targets: dict[str, dict] = {}
        self.grants: dict[str, GatewayGrant] = {}
        self.refuse = ""

    def list_targets(self):
        return [{"name": name, "source": "live", "status": "ready", "spec": dict(spec)} for name, spec in self.targets.items()]

    def put_target(self, name, spec):
        self.targets[name] = dict(spec)
        return {"name": name, "status": "ready"}

    def delete_target(self, name):
        if name not in self.targets:
            raise TargetNotFound(f"no live target {name!r}")
        del self.targets[name]
        return {"removed": name}

    def list_grants(self):
        return list(self.grants.values())

    def grant(self, grant):
        self.grants[grant.persona] = grant

    def revoke(self, issuer, persona):
        if self.refuse:
            raise ClientError(self.refuse)
        self.grants.pop(persona, None)


def _row(vendor: str, **spec) -> AdminIntegration:
    return AdminIntegration(id=vendor, vendor=vendor, name=vendor, base_access="read", created_by="ops@example.com", spec=spec)


def test_a_room_with_two_gateways_moves_every_connected_server_and_leaves_the_rest():
    """Gate (authorization) across a move: a room that names both gateways
    serves each connected MCP server from agentgateway and nothing else from
    it, once every agent can reach agentgateway and not before. From then a
    server the first gateway still holds reads as missing, so the pass
    that fills gaps moves it, and it then comes off the first gateway (served
    twice, every tool would be offered twice). A vendor's own server stays.
    An agent's grant counts as held only as far as the gateway serving each
    part holds it, so the heal pass writes the half that is missing, and what
    the room did not put on the first gateway's grant is kept."""
    server = ai.mcp_server_target_spec(_row("notes", auth=ai.MCP_SERVER_AUTH, url="https://notes.example/mcp",
                                            tools={"read": ["search"]}))
    vendors = {
        "datadog-mcp": ai.datadog_target_spec(_row("datadog", auth=ai.DATADOG_AUTH)),
        "github-mcp": ai.github_target_spec(_row("github", auth=ai.GITHUB_AUTH)),
        "amplitude-mcp": ai.amplitude_target_spec(_row("amplitude", auth=ai.AMPLITUDE_AUTH)),
    }
    assert ai.is_server_target(server) and not any(ai.is_server_target(spec) for spec in vendors.values())

    first, cluster = _FirstGateway(), _Cluster()
    first.targets = {"notes-mcp": server, **vendors}
    whole = GatewayGrant(issuer="room", persona="fred", scopes=("datadog:read", "notes:read", "theirs:own"),
                         allowed_handlers=("datadog-mcp", "notes-mcp"))
    first.grants["fred"] = whole
    agents = {"moved": False}
    pair = GatewayPair(first, _admin(cluster), is_server=ai.is_server_target, ready=lambda: agents["moved"])

    # An agent is still on its way to agentgateway: the server stays where every agent reaches it.
    assert [t["name"] for t in pair.list_targets()] == ["amplitude-mcp", "datadog-mcp", "github-mcp", "notes-mcp"]
    pair.put_target("notes-mcp", server)
    assert "notes-mcp" in first.targets and (BACKENDS, NAME) not in cluster.objects

    agents["moved"] = True
    assert [t["name"] for t in pair.list_targets()] == ["amplitude-mcp", "datadog-mcp", "github-mcp"]
    pair.put_target("notes-mcp", server)
    pair.put_target("datadog-mcp", vendors["datadog-mcp"])
    assert sorted(first.targets) == ["amplitude-mcp", "datadog-mcp", "github-mcp"]
    served = cluster.objects[(BACKENDS, NAME)]["spec"]["mcp"]["targets"]
    assert [(t["name"], t["static"]["path"]) for t in served] == [("notes-mcp", "/mcp/notes")]
    assert [t["name"] for t in pair.list_targets()] == ["amplitude-mcp", "datadog-mcp", "github-mcp", "notes-mcp"]

    # agentgateway holds nothing for fred yet: the grant reads short of the server's parts only.
    assert pair.list_grants() == [GatewayGrant(issuer="room", persona="fred", scopes=("datadog:read", "theirs:own"),
                                               allowed_handlers=("datadog-mcp",))]
    pair.grant(whole)
    assert pair.list_grants() == [whole] and first.grants["fred"] == whole
    rules = cluster.objects[(POLICIES, f"{NAME}-agent-fred")]["spec"]["backend"]["mcp"]["authorization"]["policy"]
    assert rules["matchExpressions"] == [
        f'jwt.sub == "{subject("fred")}" && mcp.tool.target == "notes-mcp" && mcp.tool.name in ["search"]']

    # Taken away while the first gateway cannot answer: agentgateway still lets go, and the room is told.
    first.refuse = "gateway admin plane unreachable: ConnectError"
    with pytest.raises(ClientError, match="unreachable"):
        pair.revoke("room", "fred")
    assert (POLICIES, f"{NAME}-agent-fred") not in cluster.objects
