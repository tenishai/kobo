"""agentgateway on Kubernetes as the room's tool gateway.

The same interface as `kobo_api.agentgateway_admin` (targets, grants), for an
agentgateway that is run by its controller and configured with resources in
the cluster instead of one file. `GatewayResources` stands where `GatewayFile`
does: it keeps what the room was told, and writes the gateway's settings from
that on every change. `AgentGatewayAdmin` drives either.

The gateway itself is not the room's. An install may run one for the room, or
the cluster may already have one that other teams use too, so the room is told
which Gateway to attach to (`Config.agentgateway_gateway`) and owns only what
it writes, all in one namespace (`Config.agentgateway_namespace`), all carrying
`OWNED`:

- one HTTPRoute, attached to that Gateway, for the path agents call;
- one AgentgatewayBackend holding a target per connected server;
- AgentgatewayPolicy objects: one that checks the agent's cluster token on the
  room's route (never on the Gateway, where it would reach other teams'
  traffic), one that says "nobody" (with no rule at all the gateway allows
  everything), and one per agent holding the rules its grant earns. Rules on
  one backend add up, so an agent's grant is one small object of its own.

It never edits or removes an object it did not make: a policy is pruned only
when it carries `OWNED` and belongs to an agent with no grant left.

Where the words map (read in agentgateway v1.8.1's resource definitions):

- **A target** becomes `spec.mcp.targets[]`: a host, a port and a path, called
  over streamable HTTP, with the agent's own token passed on to it. As in the
  standalone driver, a connected server, a vendor's own included, is reached
  through the permission service (`carrier`, at
  `agentgateway_admin.carried_address`), which leases the agent the
  connection's credential. A toolset the service serves itself is a target at
  the path its spec names (`agentgateway_admin.target_address`).
- **A grant** becomes `backend.mcp.authorization` rules, the same expressions
  the standalone driver writes (`agentgateway_admin.rules_for`).
- **Who the agent is**: its cluster token, checked against the cluster's own
  signing keys. The keys are written inline, read from the cluster when the
  room writes, so nothing has to be reachable from the gateway's controller.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any
from urllib.parse import urlsplit

from kobo_api.agentgateway_admin import (
    AUDIENCE,
    STATE_KEY,
    STATE_SECRET,
    _mcp_address,
    rules_for,
    target_address,
)
from kobo_api.clients import ClientError, KubectlClient

log = logging.getLogger(__name__)

GROUP = "agentgateway.dev"
VERSION = f"{GROUP}/v1alpha1"
ROUTE_VERSION = "gateway.networking.k8s.io/v1"
# What every object the room writes carries, and the only objects it prunes.
OWNED = {"app.kubernetes.io/managed-by": "kobo", "kobo.dev/gateway": "tools"}
OWNED_SELECTOR = ",".join(f"{key}={value}" for key, value in OWNED.items())
AGENT_LABEL = "kobo.dev/agent"
# The room's objects are named from this; an agent's policy is `<NAME>-agent-<agent>`.
NAME = "kobo-mcp"
# The resource's own limits (v1.8.1): targets on one backend, rules in one policy.
MAX_TARGETS = 128
MAX_RULES = 256
POLICIES = "agentgatewaypolicies.agentgateway.dev"
BACKENDS = "agentgatewaybackends.agentgateway.dev"


def _meta(name: str, namespace: str, **labels: str) -> dict[str, Any]:
    return {"name": name, "namespace": namespace, "labels": {**OWNED, **labels}}


def _target(name: str, spec: dict[str, Any], carrier: str) -> dict[str, Any]:
    """One `spec.mcp.targets[]` entry. The resource takes no URL: an address is
    split into its host, port and path. Through the permission service the
    agent's token is passed on, to a connection's address there or to a
    toolset the service serves itself (`agentgateway_admin.target_address`);
    a server's own address gets no credential."""
    address = (target_address(carrier, name, spec) if carrier
               else str(spec.get("url") or "") or _mcp_address(spec.get("address") or ""))
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ClientError(f"the {name} target has no address the gateway can call")
    secure = parts.scheme == "https"
    static: dict[str, Any] = {
        "host": parts.hostname, "port": parts.port or (443 if secure else 80),
        "path": parts.path or "/", "protocol": "StreamableHTTP",
    }
    policies: dict[str, Any] = {}
    if secure:
        policies["tls"] = {}
    if carrier:
        policies["auth"] = {"passthrough": {}}
    if policies:
        static["policies"] = policies
    return {"name": name, "static": static}


def manifests(
    state: dict[str, Any], *, namespace: str, gateway: str, path: str, issuer: str, jwks: str,
    carrier: str = "", audience: str = AUDIENCE, listener: str = "", hostname: str = "",
) -> list[dict[str, Any]]:
    """Every object the room wants in `namespace` for `state`. `gateway` is
    `<namespace>/<name>` of the Gateway the route attaches to."""
    targets: dict[str, dict[str, Any]] = state.get("targets") or {}
    if len(targets) > MAX_TARGETS:
        raise ClientError(f"the gateway takes {MAX_TARGETS} servers on one backend and the room has {len(targets)}")
    gateway_namespace, _, gateway_name = gateway.rpartition("/")
    parent: dict[str, Any] = {"name": gateway_name}
    if gateway_namespace and gateway_namespace != namespace:
        parent["namespace"] = gateway_namespace
    if listener:
        parent["sectionName"] = listener
    backend_ref = {"group": GROUP, "kind": "AgentgatewayBackend", "name": NAME}
    route_spec: dict[str, Any] = {
        "parentRefs": [parent],
        "rules": [{"matches": [{"path": {"type": "PathPrefix", "value": path or "/"}}], "backendRefs": [backend_ref]}],
    }
    if hostname:
        route_spec["hostnames"] = [hostname]
    docs: list[dict[str, Any]] = [
        {"apiVersion": ROUTE_VERSION, "kind": "HTTPRoute", "metadata": _meta(NAME, namespace), "spec": route_spec},
        {"apiVersion": VERSION, "kind": "AgentgatewayPolicy", "metadata": _meta(f"{NAME}-token", namespace), "spec": {
            # On the room's route only: a policy on the Gateway would check every team's callers.
            "targetRefs": [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": NAME}],
            "traffic": {"jwtAuthentication": {"mode": "Strict", "providers": [
                {"issuer": issuer, "audiences": [audience], "jwks": {"inline": jwks}},
            ]}},
        }},
        # No rule at all would allow everything, so the room always says "nobody" first.
        _rules_policy(f"{NAME}-nobody", namespace, ["false"]),
    ]
    if targets:
        docs.append({"apiVersion": VERSION, "kind": "AgentgatewayBackend", "metadata": _meta(NAME, namespace), "spec": {"mcp": {
            # A tool is named `<target>_<tool>`, always: the agent's allow list is written per target.
            "prefixMode": "Always",
            # One server that is down, or that refuses this agent, takes only its own tools away.
            "failureMode": "FailOpen",
            "targets": [_target(name, targets[name], carrier) for name in sorted(targets)],
        }}})
    for grant in sorted(state.get("grants") or [], key=lambda g: g["persona"]):
        rules = rules_for(grant, targets)
        if not rules:
            continue
        if len(rules) > MAX_RULES:
            raise ClientError(f"{grant['persona']}'s grant needs {len(rules)} rules and one policy takes {MAX_RULES}")
        docs.append(_rules_policy(agent_policy(grant["persona"]), namespace, rules, **{AGENT_LABEL: grant["persona"]}))
    return docs


def agent_policy(agent: str) -> str:
    return f"{NAME}-agent-{agent}"


def _rules_policy(name: str, namespace: str, rules: list[str], **labels: str) -> dict[str, Any]:
    return {"apiVersion": VERSION, "kind": "AgentgatewayPolicy", "metadata": _meta(name, namespace, **labels), "spec": {
        "targetRefs": [{"group": GROUP, "kind": "AgentgatewayBackend", "name": NAME}],
        "backend": {"mcp": {"authorization": {"action": "Allow", "policy": {"matchExpressions": rules}}}},
    }}


class GatewayResources:
    """`agentgateway_admin.GatewayFile`, for a gateway configured in the cluster."""

    # The model side still writes a file; on Kubernetes it is not the room's yet.
    models = False

    def __init__(
        self, kubectl: KubectlClient, namespace: str, *, gateway: str, path: str = "/mcp",
        carrier: str = "", listener: str = "", hostname: str = "",
    ):
        self._kubectl = kubectl
        self._namespace = namespace
        self._gateway = gateway
        self._path = path
        self._carrier = carrier
        self._listener = listener
        self._hostname = hostname
        self.lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        raw = self._kubectl.secret_literals(self._namespace, STATE_SECRET, missing_ok=True).get(STATE_KEY)
        if not raw:
            state: dict[str, Any] = {}
        else:
            try:
                state = json.loads(raw)
            except ValueError as exc:
                raise ClientError("the gateway's kept state is not readable; nothing was changed") from exc
        state.setdefault("targets", {})
        state.setdefault("grants", [])
        return state

    def _signing_keys(self) -> tuple[str, str]:
        """The cluster's token issuer and its signing keys, as the cluster
        publishes them. Read at every write, so a rotated key is picked up
        the next time anything changes or the room re-writes on its beat."""
        try:
            issuer = json.loads(self._kubectl.raw("/.well-known/openid-configuration"))["issuer"]
            keys = json.loads(self._kubectl.raw("/openid/v1/jwks"))
        except (KeyError, ValueError) as exc:
            raise ClientError("the cluster's token signing keys could not be read; nothing was changed") from exc
        return issuer, json.dumps(keys, sort_keys=True, separators=(",", ":"))

    def write(self, state: dict[str, Any]) -> None:
        """Keep `state`, then make the cluster's objects match it. The state
        goes first, as in `GatewayFile.write`: a room that stops in between
        writes the objects again on its next change. An agent's policy goes
        when its grant has earned no rule; nothing else is ever removed."""
        issuer, jwks = self._signing_keys()
        docs = manifests(
            state, namespace=self._namespace, gateway=self._gateway, path=self._path, issuer=issuer, jwks=jwks,
            carrier=self._carrier, listener=self._listener, hostname=self._hostname,
        )
        self._kubectl.apply_secret(self._namespace, STATE_SECRET, {STATE_KEY: json.dumps(state, sort_keys=True)})
        self._kubectl.apply_objects(docs)
        wanted = {doc["metadata"]["name"] for doc in docs if doc["kind"] == "AgentgatewayPolicy"}
        stale = [name for name in self._kubectl.names_labelled(self._namespace, POLICIES, f"{OWNED_SELECTOR},{AGENT_LABEL}")
                 if name not in wanted]
        if stale:
            self._kubectl.delete_named(self._namespace, POLICIES, stale)
        if not (state.get("targets") or {}) and NAME in self._kubectl.names_labelled(
            self._namespace, BACKENDS, OWNED_SELECTOR
        ):
            # A backend needs at least one target: with none left the room's own is removed.
            self._kubectl.delete_named(self._namespace, BACKENDS, [NAME])
