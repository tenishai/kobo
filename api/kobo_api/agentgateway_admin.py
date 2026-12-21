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
- **What an agent did** is the permission service's to say, since every
  call through this gateway passes through it and it records each one
  (`bab.TOOL_CALLED`). `AgentGatewayAdmin.audit` answers those records as
  rows of the first gateway's audit (`call_row`), so the agent's page reads
  both the same way, and `last_call` asks the service for the newest alone.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime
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


# How a call the permission service recorded ended, as the first gateway's audit says it:
# whether the call was let through or refused (the row's `action`), its `outcome` when it was
# let through, and the words the agent's page shows beside it. The words are written here and
# nowhere else: the page and the room's MCP server both read them from the Activity route.
_ALLOWED, _REFUSED = "access_allow", "access_deny"
CALL_ENDINGS: dict[str, tuple[str, str, str]] = {
    "ok": (_ALLOWED, "ok", ""),
    "refused": (_REFUSED, "", "Refused by the room's rules"),
    "denied": (_REFUSED, "", "Refused by the service"),
    "invalid": (_ALLOWED, "error", "The call was not valid"),
    "failed": (_ALLOWED, "error", "Could not be completed"),
    "busy": (_ALLOWED, "error", "The service was busy"),
    "error": (_ALLOWED, "error", "The tool returned an error"),
}


def _epoch(value: Any) -> float | None:
    """An instant the permission service wrote (UTC, with or without its
    offset) as seconds since the epoch; None for anything else."""
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (at.replace(tzinfo=UTC) if at.tzinfo is None else at).timestamp()


def connection_target(integration: str, served: Collection[str]) -> str:
    """The target a call carried to the connection `integration` is named
    after, among the targets the gateway serves: `<id>-mcp`, the connection's
    own lane, or the id itself for a connection the room put there under its
    id alone (`admin_integrations.gateway_target_name`). The service's record
    names the connection and not the lane the call came through, so a call
    through a connection's second lane (`<id>-mcp-write`) is named after the
    first as well."""
    lane = f"{integration}{MCP_TARGET_SUFFIX}"
    return integration if integration in served and lane not in served else lane


def call_row(event: dict[str, Any], target_of: Callable[[str], str]) -> dict[str, Any] | None:
    """One `tool.called` event of the permission service as a row of the
    first gateway's audit (`HttpxLiminalAdminClient.audit`), which is what the
    agent's page reads: `ts` in seconds since the epoch, `action` saying
    whether the call was let through, and a `detail` with the tool under the
    name the agent calls it by, `<target>.<tool>`, where the target is the
    toolset for a tool the service serves itself and the connection's target
    (`target_of`) for a call it carried to a vendor's own server.

    How the call ended is `CALL_ENDINGS`: a word it does not list reads as a
    call that failed, with the word itself. The service keeps no arguments and
    no answer, so `args` is the operation when the record names one and empty
    otherwise, and `args_kept` says so. `integration` is the connection the
    call ran on. None for an event with no time to place it by."""
    detail = event.get("detail")
    ts = _epoch(event.get("at"))
    if ts is None or not isinstance(detail, dict):
        return None
    integration = str(detail.get("integration") or "")
    if detail.get("via") == "proxy":
        target = target_of(integration) if integration else ""
    else:
        target = str(detail.get("toolset") or integration)
    tool = ".".join(part for part in (target, str(detail.get("tool") or "")) if part)
    ended = str(detail.get("outcome") or "ok")
    action, outcome, words = CALL_ENDINGS.get(ended, (_ALLOWED, "error", ended))
    row: dict[str, Any] = {
        "handler": target, "tool": tool, "args": str(detail.get("operation") or ""), "args_kept": False,
        "ms": detail.get("ms"), "integration": integration or None,
    }
    if action == _ALLOWED:
        row.update({"kind": "call", "outcome": outcome})
        if words:
            row["error"] = words
    else:
        row["reason"] = words
    return {"ts": ts, "action": action, "persona": detail.get("agent"), "agent": None, "detail": row}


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
    card to answer. `calls(agent, since, limit)` is how it asks that service
    for the tool calls it recorded for an agent, newest first
    (`bab.BabClient.events`, kind `bab.TOOL_CALLED`), and `last_call(agent)`
    for the newest alone (`bab.BabClient.last_call`); without them it has no
    call to answer, and one that fails raises, so what could not be read is
    never taken for "no call"."""

    def __init__(
        self, file: GatewayFile, *, cards: Callable[[], list[dict]] | None = None,
        calls: Callable[[str, datetime | None, int], list[dict]] | None = None,
        last_call: Callable[[str], dict | None] | None = None,
    ):
        self._file = file
        self._cards = cards
        self._calls = calls
        self._last_call = last_call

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
        """The calls the permission service recorded for `persona`, newest
        first, as rows of the first gateway's audit (`call_row`). The gateway
        keeps no audit of its own, and every call through it passes through
        that service. A service from before it recorded calls lists none, and
        with no way to ask there are no rows. A service that does not answer
        raises `ClientError`, never an empty list: the agent's page then says
        what it could not read."""
        if self._calls is None:
            return []
        events = self._calls(persona, None if since is None else datetime.fromtimestamp(since, UTC), limit)
        served: set[str] | None = None

        def target_of(integration: str) -> str:
            # Read once, and only when a call was carried to a connection.
            nonlocal served
            if served is None:
                try:
                    served = set(self._file.state()["targets"])
                except ClientError as exc:
                    log.warning("could not read the gateway's targets to name %s's calls by: %s", persona, exc)
                    served = set()
            return connection_target(integration, served)

        rows = [row for row in (call_row(event, target_of) for event in events if isinstance(event, dict)) if row]
        return sorted(rows, key=lambda row: row["ts"], reverse=True)[:limit]

    def last_call(self, *, persona: str, since: float) -> float | None:
        """When the permission service last recorded a call from `persona`
        since `since`, in seconds since the epoch: one question to the
        service, not a read of its events. None when it recorded none, or has
        no way to say. A service that does not answer raises `ClientError`,
        so it is never read as "no call"."""
        if self._last_call is None:
            return None
        at = _epoch((self._last_call(persona) or {}).get("at"))
        return at if at is not None and at >= since else None

    def aws_identity(self, audience: str) -> dict[str, str]:
        raise ClientError("this gateway does not sign in to AWS; that lane is the permission service's")

    def aws_probe(self, role_arn: str, audience: str) -> dict[str, str]:
        raise ClientError("this gateway does not sign in to AWS; that lane is the permission service's")
