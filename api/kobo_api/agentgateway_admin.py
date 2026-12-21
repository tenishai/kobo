"""agentgateway (standalone) as the room's tool gateway.

The room drives a tool gateway through one small interface
(`kobo_api.liminal_admin.LiminalAdminClient`): put a target for each connected
server, set each agent's grant, list what is there. This module answers that
interface for agentgateway running standalone, which has no admin calls of
its own: it is configured by one file, and it re-reads the file when it
changes. So the room keeps what it has been told (targets, grants, each
server's token) and writes the whole file again from that on every change.

Where things live, all in the gateway's namespace, all written by the room:

- Secret `agentgateway-room`, key `state.json`: the targets and grants as the
  room was given them. The gateway never reads it; it is what the file is
  written from, and it survives a restart of the room.
- Secret `agentgateway-config`, key `config.yaml`: the file the gateway runs.

The gateway holds no credential. A connected server, a vendor's own included,
is reached through the permission service: the target's address is the
service's own for that connection (`carried_address`), the gateway forwards
the agent's token to it, and the service leases the agent the connection's
credential, works out the server's address and sends the call on (bab's
`mcp_proxy`). So a credential is kept in one place, and a token that is
replaced there is in use on the next call.

The permission service also serves tools itself, as MCP servers of its own.
Such a toolset is a target whose spec names the path the service answers on
(`liminal_admin.SERVICE_PATH`, `admin_integrations.service_target_spec`): its
address is the service's own with that path (`target_address`), and the
agent's token is passed on the same way. The cards this gateway answers are
the service's cards for those toolsets (`AgentGatewayAdmin.cards`), so what a
permission opens there is read as it is for a handler of the first gateway.

How the room's words map onto the gateway's:

- **A target** is one MCP server: its address, and which of its tools sit
  behind which scope (`tool_scopes` for the tools it names, `required_scope`
  for every other tool, one the server adds later included). It becomes one
  `mcp.targets[]` entry carrying its own token.
- **A grant** names an agent, the scopes it holds and the targets it may
  reach. It becomes authorization rules (`rules_for`): the agent, known by
  its own service-account token, may call a tool of a target when it holds
  the scope that tool sits behind. An agent with no rule is offered no tools.
- **Who the agent is**: the `sub` of its cluster token,
  `system:serviceaccount:<agent>:agent-<agent>`. Nothing is exchanged at a
  switchboard.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import yaml

from kobo_api.admin_integrations import MCP_TARGET_SUFFIX, MCP_WRITE_TARGET_SUFFIX
from kobo_api.clients import ClientError, KubectlClient
from kobo_api.liminal_admin import SERVICE_PATH, GatewayGrant, TargetNotFound

log = logging.getLogger(__name__)

STATE_SECRET = "agentgateway-room"
# The gateway's pods, and the annotation the room stamps on them after it writes their file.
GATEWAY_PODS = "app=agentgateway"
WRITTEN_ANNOTATION = "kobo.dev/config-written"
CONFIG_SECRET = "agentgateway-config"
STATE_KEY = "state.json"
CONFIG_KEY = "config.yaml"
# Where the gateway's Deployment mounts the cluster's signing keys.
JWKS_FILE = "/jwks/jwks.json"
PORT = 3000
AUDIENCE = "agentgateway"
ISSUER = "https://kubernetes.default.svc.cluster.local"
MCP_SUFFIX = "/mcp"
# The permission service's second lane for a connection: the same server, asked to do more than read.
WRITE_LANE = "/write"


def subject(agent: str) -> str:
    """The `sub` of an agent's cluster token."""
    return f"system:serviceaccount:{agent}:agent-{agent}"


def _quoted(value: str) -> str:
    return json.dumps(value)


def _names(tools: list[str]) -> str:
    return f"[{', '.join(_quoted(tool) for tool in tools)}]"


def rules_for(grant: dict[str, Any], targets: dict[str, dict[str, Any]]) -> list[str]:
    """The authorization rules one agent's grant earns: at most one per target
    it may reach. They say what the room's first gateway says of a target. A
    tool named in the target's `tool_scopes` sits behind that scope; every
    other tool, one the server adds later included, behind `required_scope`.
    The agent may call a tool when its grant holds the scope the tool sits
    behind.

    So an agent holding `required_scope` gets the target less the named tools
    whose scope it does not hold, each refused by name; one that holds only
    scopes of named tools gets those tools and no other; one that holds
    neither gets no rule. Which scope is the stronger is the target's to say:
    a connected server names its read tools and keeps the rest behind its
    write scope, a vendor's writing target names its writing tools and keeps
    the rest behind its read scope, and the one rule serves both."""
    scopes = set(grant.get("scopes") or [])
    allowed = grant.get("allowed_handlers")
    rules: list[str] = []
    for name in sorted(targets):
        if allowed is not None and name not in allowed:
            continue
        spec = targets[name]
        who = f"jwt.sub == {_quoted(subject(grant['persona']))} && mcp.tool.target == {_quoted(name)}"
        behind: dict[str, str] = spec.get("tool_scopes") or {}
        held = sorted(tool for tool, scope in behind.items() if scope in scopes)
        if spec.get("required_scope") in scopes:
            closed = sorted(tool for tool, scope in behind.items() if scope not in scopes)
            rules.append(f"{who} && !(mcp.tool.name in {_names(closed)})" if closed else who)
        elif held:
            rules.append(f"{who} && mcp.tool.name in {_names(held)}")
    return rules


def carried_address(carrier: str, name: str) -> str:
    """Where the permission service (`carrier`, its base URL) answers for the
    target `name`. The service knows a connection by its id and the room names
    a target after it (`admin_integrations.gateway_target_name`), so the path
    is read off the name: `<id>-mcp` is the connection's own lane, `/mcp/<id>`;
    `<id>-mcp-write` its second lane, `/mcp/<id>/write`, where the service
    does not ask the server to read only; any other name is the id itself.
    The service adds the credential and works out the server's address."""
    if name.endswith(MCP_WRITE_TARGET_SUFFIX):
        path = f"{name.removesuffix(MCP_WRITE_TARGET_SUFFIX)}{WRITE_LANE}"
    else:
        path = name.removesuffix(MCP_TARGET_SUFFIX)
    return f"{carrier.rstrip('/')}{MCP_SUFFIX}/{path}"


def service_path(spec: dict[str, Any]) -> str:
    """The path a target's spec names for a toolset the permission service
    serves itself, "" for any other target. Only a path that starts one: it is
    added to the service's address as written."""
    path = spec.get(SERVICE_PATH)
    return path if isinstance(path, str) and path.startswith("/") else ""


def target_address(carrier: str, name: str, spec: dict[str, Any]) -> str:
    """Where the permission service (`carrier`, its base URL) answers for the
    target `name`: at the path its spec names, for a toolset the service
    serves itself; else at its address for the connection the target is named
    after (`carried_address`)."""
    path = service_path(spec)
    return f"{carrier.rstrip('/')}{path}" if path else carried_address(carrier, name)


def _target(name: str, spec: dict[str, Any], carrier: str) -> dict[str, Any]:
    """One `mcp.targets[]` entry. With a permission service to carry the call
    (`carrier`, its base URL), the target is the service's own address for the
    connection, or for the toolset it serves itself (`target_address`), and
    the gateway passes the agent's token on to it; without one, the server's
    own address, with no credential (a server that needs none)."""
    if carrier:
        return {"name": name, "mcp": {"host": target_address(carrier, name, spec)},
                "policies": {"backendAuth": {"passthrough": {}}}}
    # A target's `url` is called as written; an older one's `address` gets its `/mcp` back.
    return {"name": name, "mcp": {"host": str(spec.get("url") or "") or _mcp_address(spec.get("address") or "")}}


def render(state: dict[str, Any], *, carrier: str = "", issuer: str = ISSUER, audience: str = AUDIENCE,
           models: bool = False) -> str:
    """The gateway's whole config file for `state`: the tool side always, and
    the model side (`kobo_api.agentgateway_models`) when the room uses this
    gateway for models too."""
    targets: dict[str, dict[str, Any]] = state.get("targets") or {}
    rules = [rule for grant in sorted(state.get("grants") or [], key=lambda g: g["persona"])
             for rule in rules_for(grant, targets)]
    doc = {
        "mcp": {
            "port": PORT,
            # A tool is named `<target>_<tool>`, always: the agent's allow list is written per target.
            "prefixMode": "always",
            # One server that is down takes only its own tools away.
            "failureMode": "failOpen",
            "policies": {
                "jwtAuth": {"mode": "strict", "issuer": issuer, "audiences": [audience], "jwks": {"file": JWKS_FILE}},
                # No rule at all would allow everything, so a room with no grants says "nobody".
                "mcpAuthorization": {"rules": rules or ["false"]},
            },
            "targets": [_target(name, targets[name], carrier) for name in sorted(targets)],
        }
    }
    if models:
        from kobo_api.agentgateway_models import sections

        doc = {**sections(state), **doc}
    return "# Written by the room (kobo_api.agentgateway_admin). Changes made here are overwritten.\n" + yaml.safe_dump(
        doc, sort_keys=False, default_flow_style=False, width=4096
    )


def _mcp_address(address: str) -> str:
    address = address.rstrip("/")
    return address if address.endswith(MCP_SUFFIX) else f"{address}{MCP_SUFFIX}"


class GatewayFile:
    """What the room has told the gateway, kept, and the file written from it.
    One of these is shared by the tool side (`AgentGatewayAdmin`) and the model
    side (`kobo_api.agentgateway_models.AgentGatewayModels`), so the two write
    one file and never over each other."""

    def __init__(self, kubectl: KubectlClient, namespace: str, *, carrier: str = "", models: bool = False):
        self._kubectl = kubectl
        self._namespace = namespace
        # The permission service's base URL: what carries a call to a connected server.
        self._carrier = carrier
        # Whether the file carries the model side too.
        self.models = models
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
        state.setdefault("models", {})
        state.setdefault("keys", {})
        return state

    def write(self, state: dict[str, Any]) -> None:
        """Keep `state` and write the gateway's file from it. The state goes
        first: a room that stops between the two writes the file again on its
        next change, and nothing it was told is lost."""
        self._kubectl.apply_secret(self._namespace, STATE_SECRET, {STATE_KEY: json.dumps(state, sort_keys=True)})
        self._kubectl.apply_secret(
            self._namespace, CONFIG_SECRET, {CONFIG_KEY: render(state, carrier=self._carrier, models=self.models)}
        )
        self._nudge()

    def _nudge(self) -> None:
        """Have the gateway's pods see the new file now. The file reaches a pod
        when the cluster next refreshes what it mounts, up to a minute or so
        later; a changed annotation makes that happen at once. Best effort: a
        room that may not touch the gateway's pods simply waits the minute."""
        stamp = getattr(self._kubectl, "annotate_pods", None)
        if stamp is None:
            return
        try:
            stamp(self._namespace, GATEWAY_PODS, {WRITTEN_ANNOTATION: str(int(time.time() * 1000))})
        except ClientError as exc:
            log.info("could not nudge the gateway's pods to re-read their file: %s", exc)


class AgentGatewayAdmin:
    """`LiminalAdminClient`, answered for agentgateway: standalone (`GatewayFile`,
    one file) or run by its controller (`agentgateway_resources.GatewayResources`,
    objects in the cluster). Either keeps the state and writes from it.
    `cards` is how it asks the permission service for the toolsets that
    service serves itself (`bab.BabClient.tool_cards`); without it, it has no
    card to answer."""

    def __init__(self, file: GatewayFile, *, cards: Callable[[], list[dict]] | None = None):
        self._file = file
        self._cards = cards

    # ---- what the room asks ------------------------------------------------

    def list_grants(self) -> list[GatewayGrant]:
        return [
            GatewayGrant(
                issuer=g.get("issuer") or "", persona=g["persona"], scopes=tuple(g.get("scopes") or ()),
                allowed_handlers=None if g.get("allowed_handlers") is None else tuple(g["allowed_handlers"]),
            )
            for g in self._file.state()["grants"]
        ]

    def grant(self, grant: GatewayGrant) -> None:
        with self._file.lock:
            state = self._file.state()
            state["grants"] = [g for g in state["grants"] if g["persona"] != grant.persona] + [{
                "issuer": grant.issuer, "persona": grant.persona, "scopes": sorted(grant.scopes),
                "allowed_handlers": None if grant.allowed_handlers is None else sorted(grant.allowed_handlers),
            }]
            self._file.write(state)

    def revoke(self, issuer: str, persona: str) -> None:
        with self._file.lock:
            state = self._file.state()
            state["grants"] = [g for g in state["grants"] if g["persona"] != persona]
            self._file.write(state)

    def list_targets(self) -> list[dict]:
        return [{"name": name, "status": "live", "spec": spec} for name, spec in sorted(self._file.state()["targets"].items())]

    def put_target(self, name: str, spec: dict) -> dict:
        if "_" in name:
            raise ClientError(f"the gateway names a tool <target>_<tool>, so a target's name cannot hold an underscore: {name}")
        if not str(spec.get("url") or spec.get("address") or "").startswith(("https://", "http://")):
            raise ClientError(f"the {name} target has no address the gateway can call")
        if SERVICE_PATH in spec and not service_path(spec):
            raise ClientError(f"the {name} target names no path under the permission service's address")
        with self._file.lock:
            state = self._file.state()
            state["targets"][name] = {key: spec[key] for key in ("url", "address", "required_scope", "tool_scopes", SERVICE_PATH)
                                      if key in spec}
            self._file.write(state)
        return {"name": name, "status": "ready"}

    def serves(self, name: str) -> bool:
        """Whether this gateway is where the target `name` is served: always,
        for a room that names no other (`gateway_pair.GatewayPair.serves`
        answers for a room that names two)."""
        return True

    def delete_target(self, name: str) -> dict:
        with self._file.lock:
            state = self._file.state()
            if name not in state["targets"]:
                raise TargetNotFound(f"the gateway serves no {name} target")
            del state["targets"][name]
            self._file.write(state)
        return {"removed": name}

    def cards(self) -> list[dict]:
        """agentgateway has no handlers of its own: every tool comes from a
        target the room put there. The cards it answers are the permission
        service's, one for each toolset that service serves itself, in the
        shape of a handler's card with the path the toolset answers on. A
        service that serves none answers none. Any failure raises
        `ClientError`, never an empty list: the caller keeps what it knew."""
        return [] if self._cards is None else [card for card in self._cards() if isinstance(card, dict)]

    def audit(self, *, persona: str, since: float | None = None, limit: int = 200) -> list[dict]:
        return []

    def aws_identity(self, audience: str) -> dict[str, str]:
        raise ClientError("this gateway does not sign in to AWS; that lane is the permission service's")

    def aws_probe(self, role_arn: str, audience: str) -> dict[str, str]:
        raise ClientError("this gateway does not sign in to AWS; that lane is the permission service's")
