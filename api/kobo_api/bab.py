"""Access through bab: the room's permission service (the 2026-10-27
bab permissions design; the contract is bab's `docs/design-leases.md`).

bab decides; kobo is the console. An agent's owner picks permissions per
connected integration, a reviewer approves them in bulk, and the agent
borrows a one-hour credential from bab when a task needs one. kobo never
holds a vendor credential for an agent and never sees a lease's credential.

The room calls bab with one shared console token (`KOBO_BAB_TOKEN`) and
names the signed-in person in `X-Bab-Actor`; bab records both. The room also
tells bab which agents exist (`PUT /topology`), with the pod identity that is
each one, so a lease asked for by the pod `ledger/agent-ledger` lands under
the agent the room calls `ledger`.

Absent = off: no `bab_url` in the org config, or no token in the environment,
and nothing here is wired (`build_bab` returns None, every route answers 404
"access is off for this room").
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx

from .clients import VERSION_TIMEOUT_S, ClientError, read_version
from .gateway_lane import Lanes
from .kinds import KIND_CONNECTED
from .models import AgentStatus
from .timefmt import rfc3339, stamp_strings

log = logging.getLogger(__name__)

TOKEN_ENV = "KOBO_BAB_TOKEN"
ROOM_ACTOR = "room@kobo"
"""The actor the room names when no person is behind a call (boot, destroy)."""

AGENTS_VENDOR = "agents"
"""bab's vendor for agent-to-agent talk (kobo#310, gate 1): one integration per
built agent, id = the agent's name, offering the one permission below."""
A2A_ASK = "a2a_ask"
"""The permission an asker holds on a target agent's `agents` integration. An
active grant is what the switchboard's dispatch pair follows; bab never leases
it (a lease on an `agents` integration is 409)."""


TOOL_CALLED = "tool.called"
"""The ledger event the service writes for each tool call it serves or carries
(bab 0.4.45): who called, which tool, on which connection, how it ended and how
long it took. Never the call's arguments or its answer."""


class ServiceRefused(ClientError):
    """The permission service answered with an error status; `status` is that status,
    and `said` its own sentence with nothing of the room's in front of it (None when a
    caller raised one without it)."""

    def __init__(self, message: str, *, status: int, said: str | None = None):
        super().__init__(message)
        self.status = status
        self.said = said


class _Keep:
    """Nothing was said: what the service already holds stands."""

    def __repr__(self) -> str:
        return "KEEP"


KEEP = _Keep()
"""`decide(days=KEEP)`: the reviewer said nothing of the term, so the request's own
stands. None is not that: it clears the end a request asked for."""


def _external_id(token: str, subject: str) -> str:
    import hmac
    from hashlib import sha256

    return hmac.new(token.encode(), subject.encode(), sha256).hexdigest()[:32]


class BabClient(Protocol):
    def health(self) -> bool: ...
    def version(self) -> str | None: ...
    def vendors(self, actor: str) -> list[dict]: ...
    def integrations(self, actor: str) -> list[dict]: ...
    def catalogue(self, vendor: str, actor: str) -> dict: ...
    def put_topology(self, agents: list[dict], actor: str) -> dict: ...
    def request(self, agent: str, integration: str, permissions: list[str], note: str | None, actor: str) -> dict: ...
    def requests(self, status: str, agent: str | None, actor: str) -> list[dict]: ...
    def decide(self, ids: list[int], verdict: str, reason: str | None, actor: str, *, scope: dict | None = None,
               days: object = KEEP) -> list[dict]: ...
    def withdraw(self, request_id: int, reason: str | None, actor: str) -> dict: ...
    def takes_back(self) -> bool: ...
    def shapes(self, integration: str, actor: str, agent: str | None = None) -> dict: ...
    def scope_values(self, integration: str, agent: str, shape: str, dimension: str, actor: str, *,
                     within: str | None = None, search: str | None = None) -> dict: ...
    def check_request(self, agent: str, integration: str, shape: str, scope: object, reason: str | None, actor: str, *,
                      days: int | None = None, widened_because: str | None = None) -> dict: ...
    def request_scoped(self, agent: str, integration: str, shape: str, scope: object, reason: str | None, actor: str, *,
                       days: int | None = None, widened_because: str | None = None) -> dict: ...
    def grants(self, agent: str, actor: str) -> list[dict]: ...
    def revoke(self, grant_id: int, actor: str, on_behalf_of: str | None = None) -> dict: ...
    def leases(self, agent: str, since: datetime | None, actor: str) -> list[dict]: ...
    def all_leases(self, since: datetime | None, actor: str) -> list[dict]: ...
    def events(self, since: datetime | None, until: datetime | None, kinds: list[str], agent: str | None,
               limit: int, actor: str) -> list[dict]: ...
    def identity(self, vendor: str, actor: str) -> dict: ...
    def probe(self, vendor: str, actor: str, **body) -> dict: ...
    def aws_identity(self, actor: str) -> dict: ...
    def probe_aws(self, role_arn: str, audience: str, actor: str, hub_role_arn: str | None = None,
                  external_id: str | None = None) -> dict: ...
    def probe_datadog(self, service_account_id: str, actor: str) -> dict: ...
    def probe_github(self, installation_id: str, actor: str) -> dict: ...
    def probe_amplitude(self, client_id: str, client_secret: str, region: str, actor: str) -> dict: ...
    def probe_wiz(self, client_id: str, client_secret: str, data_center: str, toolset: str, actor: str) -> dict: ...
    def mcp_identity(self, actor: str) -> dict: ...
    def probe_mcp(self, token_url: str, resource: str, sign_in: str, actor: str, client_id: str | None = None,
                  client_secret: str | None = None) -> dict: ...
    def put_integration(self, integration: str, vendor: str, spec: dict, ceiling: list[str], actor: str,
                        parent: str | None = None, credential: dict[str, str] | None = None) -> dict: ...
    def put_rules(self, integration: str, tool_rules: dict | None, sign: dict | None, actor: str, *,
                  tools: object = KEEP, write: object = KEEP) -> dict: ...
    def tool_cards(self, actor: str) -> list[dict]: ...
    def last_call(self, agent: str, actor: str) -> dict | None: ...
    def delete_integration(self, integration: str, actor: str) -> dict: ...
    def delete_agent(self, agent: str, actor: str) -> dict: ...
    def talks_to(self, agent: str, actor: str) -> list[str]: ...
    def org_accounts(self, integration: str, actor: str) -> list[dict]: ...
    def org_hub_role_arn(self, integration: str, actor: str) -> str: ...
    def external_id_for(self, parent: str, account_id: str) -> str: ...
    def external_id_for_org(self, parent: str) -> str: ...
    def discover_accounts(self, integration: str, actor: str, role_name: str | None = None) -> dict: ...
    def models(self, integration: str, actor: str, *, location: str | None = None, region: str | None = None) -> dict: ...


# An MCP server whose app issues a token of its own for each agent's lease (kobo#616,
# tenishai/bab#119 and #120). Everything the room says to the service about one is in this
# file: the ways a server signs the room in, what rides `PUT /integrations/{id}`
# (`mcp_connection`), and the client's `mcp_identity` and `probe_mcp`.
#   token          one fixed token for the whole room, kept by the service (the default)
#   identity       the app trusts the service's signed identity: no secret anywhere
#   client_secret  the app gave the room a client id and a secret, which the service keeps
MCP_SIGN_IN_TOKEN = "token"
MCP_SIGN_IN_IDENTITY = "identity"
MCP_SIGN_IN_CLIENT_SECRET = "client_secret"
MCP_SIGN_INS = (MCP_SIGN_IN_IDENTITY, MCP_SIGN_IN_CLIENT_SECRET, MCP_SIGN_IN_TOKEN)
MCP_APP_SIGN_INS = frozenset({MCP_SIGN_IN_IDENTITY, MCP_SIGN_IN_CLIENT_SECRET})
# The longest an app's token may live; the service refuses a longer one, or one with no end.
MCP_TOKEN_SECONDS = 900


def mcp_connection(*, name: str, address: str, owner: str, sign_in: str = MCP_SIGN_IN_TOKEN, token: str = "",
                   token_url: str = "", resource: str = "", client_id: str = "",
                   client_secret: str = "") -> tuple[dict, dict[str, str] | None]:
    """The `spec` and the `credential` of an MCP server's `PUT /integrations/{id}`.
    A fixed token goes as it always has (`credential: {"token"}`, no `sign_in`, so a
    service that predates the other two reads it the same). An app that issues its own
    tokens adds `sign_in`, `token_url` (where the service asks for a token) and
    `resource` (the server a token is for: the address the gateway calls, exactly
    as the admin gave it); `identity` carries no credential at all, which the service requires,
    and `client_secret` carries `{"client_id", "client_secret"}`."""
    # `url` is the address as it is called, whole. `address` stays for a service
    # that predates it, which read it as the address without its last `/mcp`.
    spec = {"name": name, "address": address, "owner": owner, "url": address}
    if sign_in not in MCP_APP_SIGN_INS:
        return spec, {"token": token}
    spec.update(sign_in=sign_in, token_url=token_url, resource=resource)
    if sign_in == MCP_SIGN_IN_CLIENT_SECRET:
        return spec, {"client_id": client_id, "client_secret": client_secret}
    return spec, None


DISCOVER_TIMEOUT_S = 120.0  # an organization of a few dozen accounts, probed eight at a time
SCOPE_TIMEOUT_S = 45.0  # a scoped check reads each named value at the vendor before it answers
# The route a waiting request is taken back by, as the service's API description lists it,
# and how long one read of that description serves: a route that is there stays there, one
# that is not may arrive with the service's next release.
WITHDRAW_ROUTE = re.compile(r"^/requests/\{[^/}]+\}/withdraw$")
ROUTE_KEPT_S, ROUTE_ASKED_AGAIN_S = 600.0, 60.0


class HttpxBabClient:
    def __init__(self, base_url: str, token: str, *, client: httpx.Client | None = None):
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._client = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))
        self._takes_back: tuple[bool, float] | None = None  # the last answer of `takes_back`, and when

    def _headers(self, actor: str) -> dict[str, str]:
        return {"X-Bab-Console-Token": self._token, "X-Bab-Actor": actor}

    def _call(self, method: str, path: str, actor: str, *, json=None, params=None, what: str,
              timeout: float | None = None) -> dict:
        try:
            resp = self._client.request(method, f"{self._base_url}{path}", headers=self._headers(actor),
                                        json=json, params=params,
                                        timeout=httpx.Timeout(timeout, connect=5.0) if timeout else httpx.USE_CLIENT_DEFAULT)
        except httpx.HTTPError as exc:
            raise ClientError(f"the permission service is unreachable: {exc.__class__.__name__}") from exc
        if resp.status_code >= 400:
            said = _detail(resp)
            raise ServiceRefused(f"the permission service refused {what}: {said}", status=resp.status_code, said=said)
        try:
            body = resp.json()
        except ValueError as exc:
            raise ClientError(f"the permission service returned no JSON for {what}") from exc
        # The service writes naive UTC; every `*_at` it hands back leaves here with its Z (#306).
        return stamp_strings(body)

    def health(self) -> bool:
        try:
            return self._client.get(f"{self._base_url}/healthz").status_code == 200
        except httpx.HTTPError:
            return False

    def version(self) -> str | None:
        """The release the service says it runs. Its health route names none, so this
        reads its API description (`info.version`); no token is sent. Never raises."""
        return read_version(self._client, f"{self._base_url}/openapi.json", "info", "version")

    def vendors(self, actor: str) -> list[dict]:
        """The catalogue's vendors with their kind. An older bab (before 0.3.1) has no
        such route; the caller derives vendors from the integrations instead."""
        try:
            return self._call("GET", "/catalogue", actor, what="the vendors").get("vendors", [])
        except ClientError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                return []
            raise

    def integrations(self, actor: str) -> list[dict]:
        return self._call("GET", "/integrations", actor, what="the integrations").get("integrations", [])

    def catalogue(self, vendor: str, actor: str) -> dict:
        return self._call("GET", f"/catalogue/{vendor}", actor, what=f"the {vendor} catalogue")

    def put_topology(self, agents: list[dict], actor: str) -> dict:
        return self._call("PUT", "/topology", actor, json={"agents": agents}, what="the topology")

    def put_reviewers(self, admins: list[str], security: list[str], actor: str) -> dict:
        return self._call("PUT", "/reviewers", actor, json={"admins": admins, "security": security},
                          what="who decides in this room")

    def request(self, agent: str, integration: str, permissions: list[str], note: str | None, actor: str) -> dict:
        body = {"agent": agent, "integration": integration, "permissions": permissions, "note": note}
        return self._call("POST", "/requests", actor, json=body, what=f"a request for {agent}")

    def requests(self, status: str, agent: str | None, actor: str) -> list[dict]:
        params = {"status": status}
        if agent:
            params["agent"] = agent
        return self._call("GET", "/requests", actor, params=params, what="the requests").get("requests", [])

    def decide(self, ids: list[int], verdict: str, reason: str | None, actor: str, *, scope: dict | None = None,
               days: object = KEEP) -> list[dict]:
        """Approve or deny. The approval of ONE scoped request may narrow it (permission
        service 0.4.54): `scope` is the request's own with values taken away, or with
        values for a dimension it left open, and `days` sets the grant's end (None
        clears the one asked for; `KEEP`, the default, sends nothing and the request's
        own stands). Neither key is sent unless it was given, so a service from before
        scoped requests is called exactly as it was."""
        body: dict = {"ids": ids, "verdict": verdict, "reason": reason}
        if scope is not None:
            body["scope"] = scope
        if days is not KEEP:
            body["days"] = days
        return self._call("POST", "/requests/decide", actor, json=body, what="the decision").get("results", [])

    def withdraw(self, request_id: int, reason: str | None, actor: str) -> dict:
        """`POST /requests/{id}/withdraw`: take a request back while it still waits. 200
        and the request, now `withdrawn`, with `decided_by` the actor, `decided_at` and
        `reason`. 409 when it is no longer waiting, 404 for one that is not there, and
        404 with FastAPI's own "Not Found" from a service that has no such route. The
        service takes this from any console caller: who may take a request back is the
        room's to check before it calls."""
        body = {"reason": reason} if (reason or "").strip() else {}
        return self._call("POST", f"/requests/{request_id}/withdraw", actor, json=body,
                          what=f"taking request {request_id} back")

    def takes_back(self) -> bool:
        """Whether the service can take a waiting request back: its API description lists
        the route (`WITHDRAW_ROUTE`). Read as `version` is, with no token, and never
        raises: a description that cannot be read is "no", so a page offers nothing the
        service might not do. A yes is kept `ROUTE_KEPT_S`, anything else is asked again
        after `ROUTE_ASKED_AGAIN_S`."""
        now = time.monotonic()
        if self._takes_back is not None and now - self._takes_back[1] < (
                ROUTE_KEPT_S if self._takes_back[0] else ROUTE_ASKED_AGAIN_S):
            return self._takes_back[0]
        found = False
        try:
            resp = self._client.get(f"{self._base_url}/openapi.json", timeout=VERSION_TIMEOUT_S)
            paths = resp.json().get("paths") if resp.status_code == 200 else None
            found = isinstance(paths, dict) and any(WITHDRAW_ROUTE.match(str(path)) for path in paths)
        except Exception:  # a line on a page, never a failure
            log.debug("the permission service's routes could not be read", exc_info=True)
        self._takes_back = (found, now)
        return found

    # ---- scoped changes (permission service 0.4.54): a change asked for one scope ----
    # A write shape is a permission above read that is never granted whole. A request
    # names the shape and, for each of its dimensions, the values the change is for;
    # a person approves it. The service checks nothing about who owns an agent: the
    # room's routes do, before any of these is called.

    def shapes(self, integration: str, actor: str, agent: str | None = None) -> dict:
        """`GET /integrations/{id}/shapes`: the changes a connection can take, as
        `{integration, vendor, shapes: [{shape, label, description, say, does_not_open,
        dimensions, days, offered, why_not}], why_not}`. With `agent` (`?agent=`) a
        newer service also says where that agent asks: a shape that is asked for on the
        agent's own set and not on this connection carries `ask_on` (that set's id, null
        when it has none yet) and names it in `why_not`, and the answer carries
        `ask_on` too. A service from before that ignores the parameter and answers as
        it did, with no `ask_on` anywhere."""
        return self._call("GET", f"/integrations/{integration}/shapes", actor,
                          params={"agent": agent} if agent else None, what=f"the changes {integration} takes")

    def scope_values(self, integration: str, agent: str, shape: str, dimension: str, actor: str, *,
                     within: str | None = None, search: str | None = None) -> dict:
        """`POST /integrations/{id}/scope-values`: up to 50 real values of one dimension,
        read with the connection's own access for `agent`: `{values: [{value, label}],
        truncated}`. 422 for a shape, a dimension or a search it does not take, 409 where
        the connection cannot be read for the agent, 502 when the vendor refused."""
        body = {"agent": agent, "shape": shape, "dimension": dimension, "within": within, "search": search}
        return self._call("POST", f"/integrations/{integration}/scope-values", actor, json=body,
                          what=f"the values of {dimension}", timeout=SCOPE_TIMEOUT_S)

    def check_request(self, agent: str, integration: str, shape: str, scope: object, reason: str | None, actor: str, *,
                      days: int | None = None, widened_because: str | None = None) -> dict:
        """`POST /requests/check`: what a scoped request would be, and nothing written:
        `{ok, shape, problems, suggestions, flags, said, opens, does_not_open, days,
        expires, term, scope}`."""
        body = {"agent": agent, "integration": integration, "shape": shape, "scope": scope, "reason": reason,
                "days": days, "widened_because": widened_because}
        return self._call("POST", "/requests/check", actor, json=body, what=f"the check of a change for {agent}",
                          timeout=SCOPE_TIMEOUT_S)

    def request_scoped(self, agent: str, integration: str, shape: str, scope: object, reason: str | None, actor: str, *,
                       days: int | None = None, widened_because: str | None = None) -> dict:
        """`POST /requests` with a scope: the request row (kind `scoped`) with `shape`,
        `scope`, `said`, `opens`, `does_not_open`, `flags`, `days` and `term`. What is
        not a real request is 422 with the first problem's sentence."""
        body = {"agent": agent, "integration": integration, "permissions": [shape], "scope": scope, "reason": reason,
                "days": days, "widened_because": widened_because}
        return self._call("POST", "/requests", actor, json=body, what=f"a change for {agent}", timeout=SCOPE_TIMEOUT_S)

    def grants(self, agent: str, actor: str) -> list[dict]:
        return self._call("GET", f"/agents/{agent}/grants", actor, what=f"{agent}'s grants").get("grants", [])

    def revoke(self, grant_id: int, actor: str, on_behalf_of: str | None = None) -> dict:
        """End a grant. `on_behalf_of` is the person the room acts for when it asks as
        itself (an owner giving a permission up): the service writes it on the event and
        decides nothing by it. A service that does not know the parameter ignores it."""
        params = {"on_behalf_of": on_behalf_of} if on_behalf_of else None
        return self._call("DELETE", f"/grants/{grant_id}", actor, params=params, what=f"revoking grant {grant_id}")

    def leases(self, agent: str, since: datetime | None, actor: str) -> list[dict]:
        params: dict[str, str] = {"agent": agent}
        if since is not None:
            params["since"] = since.isoformat()
        return self._call("GET", "/leases", actor, params=params, what=f"{agent}'s leases").get("leases", [])

    def all_leases(self, since: datetime | None, actor: str) -> list[dict]:
        params: dict[str, str] = {"limit": "500"}
        if since is not None:
            params["since"] = since.isoformat()
        return self._call("GET", "/leases", actor, params=params, what="the leases").get("leases", [])

    def events(self, since: datetime | None, until: datetime | None, kinds: list[str], agent: str | None,
               limit: int, actor: str) -> list[dict]:
        """`GET /events` (kobo#371): the service's ledger events, newest first. `kinds` rides
        as one comma list; `agent` matches the agent the row's detail names."""
        params: dict[str, str] = {"limit": str(max(1, min(int(limit), 1000)))}
        if since is not None:
            params["since"] = since.isoformat()
        if until is not None:
            params["until"] = until.isoformat()
        if kinds:
            params["kind"] = ",".join(kinds)
        if agent:
            params["agent"] = agent
        return self._call("GET", "/events", actor, params=params, what="the events").get("events", [])

    def identity(self, vendor: str, actor: str) -> dict:
        """`GET /identity/{vendor}`: who the service is at that cloud. AWS answers the
        Google subject and audience its web-identity token carries; Google Cloud (kobo#390)
        the service account `email` and its unique `subject`, the member a project owner
        grants the role pack to."""
        return self._call("GET", f"/identity/{vendor}", actor, what=f"its {vendor} identity")

    def probe(self, vendor: str, actor: str, *, what: str | None = None, **body) -> dict:
        """`POST /probe/{vendor}` with `body`: the service proves it can mint for the
        thing named before the room writes anything. Its refusal carries the vendor's
        sentence (AWS's AccessDenied, Google Cloud's "lacks access on that project")."""
        return self._call("POST", f"/probe/{vendor}", actor, json=body, what=what or f"the {vendor} probe")

    def aws_identity(self, actor: str) -> dict:
        return self.identity("aws", actor)

    def probe_aws(self, role_arn: str, audience: str, actor: str, hub_role_arn: str | None = None,
                  external_id: str | None = None) -> dict:
        return self.probe("aws", actor, what=f"the role {role_arn}", role_arn=role_arn, audience=audience,
                          hub_role_arn=hub_role_arn, external_id=external_id)

    def probe_datadog(self, service_account_id: str, actor: str) -> dict:
        """`POST /probe/datadog` (kobo#322): the service creates and deletes an application
        key named `bab-probe` on the service account, with the keys its own pod carries.
        The id rides under both names the service reads: its own `service_account_id`
        and the AWS probe's `role_arn`."""
        body = {"service_account_id": service_account_id, "role_arn": service_account_id}
        return self._call("POST", "/probe/datadog", actor, json=body,
                          what=f"the Datadog service account {service_account_id}")

    def probe_github(self, installation_id: str, actor: str) -> dict:
        """`POST /probe/github` (kobo#338): the service reads the installation with the
        app's JWT, mints a metadata-only token and counts the repositories it sees. The
        installation id rides as the generic probe's `role_arn`, which the service checks
        against the one it is configured for."""
        body = {"installation_id": installation_id, "role_arn": installation_id}
        return self._call("POST", "/probe/github", actor, json=body,
                          what=f"the GitHub App installation {installation_id}")

    def probe_amplitude(self, client_id: str, client_secret: str, region: str, actor: str) -> dict:
        """`POST /probe/amplitude` (bab 0.4.31): the service exchanges a service account's
        client id and secret for a token once, before anything is kept. The secret rides
        only in the body, and the service scrubs it from a refusal."""
        return self._call("POST", "/probe/amplitude", actor,
                          json={"client_id": client_id, "client_secret": client_secret, "region": region},
                          what=f"the Amplitude service account {client_id}")

    def probe_wiz(self, client_id: str, client_secret: str, data_center: str, toolset: str, actor: str) -> dict:
        """`POST /probe/wiz` (bab 0.4.52): the service tries a Wiz MCP integration's client
        ID and secret at Wiz's token address once, before anything is kept, then asks Wiz's
        MCP server to open for them; a server that does not open comes back as a sentence
        under `warnings`, not as a refusal. The secret rides only in the body, and the
        service scrubs it from a refusal."""
        return self._call("POST", "/probe/wiz", actor,
                          json={"client_id": client_id, "client_secret": client_secret,
                                "data_center": data_center, "toolset": toolset},
                          what=f"the Wiz client ID {client_id}")

    def mcp_identity(self, actor: str) -> dict:
        """`GET /identity/mcp` (tenishai/bab#120): the signed identity the service shows an
        app that issues its own tokens, as `issuer`, `subject`, `email` and `audience`
        (null when the service asks for a token per app, so each app's token address is
        the audience). The service refuses with a sentence when it has no signed identity."""
        return self.identity("mcp", actor)

    def probe_mcp(self, token_url: str, resource: str, sign_in: str, actor: str, client_id: str | None = None,
                  client_secret: str | None = None) -> dict:
        """`POST /probe/mcp` (tenishai/bab#120): the service asks the app at `token_url`
        for one read token for `resource`, signing in the way `sign_in` says, before the
        room keeps anything. It answers `ok`, `sign_in`, `signed_in_as`, `scope` and
        `expires_in`, never the token. A client secret rides only in the body."""
        body = {"token_url": token_url, "resource": resource, "sign_in": sign_in}
        if sign_in == MCP_SIGN_IN_CLIENT_SECRET:
            body.update(client_id=client_id, client_secret=client_secret)
        return self._call("POST", "/probe/mcp", actor, json=body, what=f"signing in at {token_url}")

    def put_integration(self, integration: str, vendor: str, spec: dict, ceiling: list[str], actor: str,
                        parent: str | None = None, credential: dict[str, str] | None = None) -> dict:
        """`credential` (bab 0.4.31) is what the service keeps for a vendor it leases from a
        credential of its own (an MCP server's token, Amplitude's service account): never
        in its ledger, never echoed. Left out, whatever it keeps stays as it is."""
        body: dict = {"vendor": vendor, "spec": spec, "ceiling": ceiling, "parent": parent}
        if credential is not None:
            body["credential"] = credential
        return self._call("PUT", f"/integrations/{integration}", actor, json=body, what=f"connecting {integration}")

    def put_rules(self, integration: str, tool_rules: dict | None, sign: dict | None, actor: str, *,
                  tools: object = KEEP, write: object = KEEP) -> dict:
        """Replace the two keys of a connection's spec the service decides and
        signs a carried call by: `tool_rules` (which permissions open which
        tools) and `sign` (what it puts in front of an agent's words); None
        takes a key away. Everything else the service holds for the
        connection stays, a kept credential included, and none is sent. The
        room may call it as itself (`ROOM_ACTOR`): it is how the reconcile
        pass keeps the two current (`admin_integrations.reconcile_targets`).

        `tools` is the list of tools the connection's server offers (`{read,
        write}`, by name), which a change that names its tools is picked from.
        Given, it replaces the list the service keeps; None removes it; left
        out (`KEEP`), the key is not sent and the list stays, which is also
        how a service from before it took the list here is called. The answer
        of a service that takes it carries `tools`, the list as kept.

        `write` is how write access is asked for on the connection: `choice`
        or `assistant` replaces what the connection says, None clears it back
        to its vendor's default, and left out (`KEEP`) the key is not sent
        and the connection stays as it is. The two rules are replaced by
        every call, so a caller that sets `write` alone sends the two as the
        listing answered them."""
        body: dict = {"tool_rules": tool_rules, "sign": sign}
        if tools is not KEEP:
            body["tools"] = tools
        if write is not KEEP:
            body["write"] = write
        return self._call("PUT", f"/integrations/{integration}/rules", actor, json=body,
                          what=f"the rules of {integration}")

    def tool_cards(self, actor: str) -> list[dict]:
        """`GET /tools/cards`: the toolsets the service serves itself as MCP servers, each
        `{"name", "path", "card"}`. `path` is where the toolset answers under the service's
        own address, and `card` has the shape of a gateway handler's card
        (`gateway_lane.parse_cards`), so a permission opens the same tools whichever side
        serves them. A service that serves no tools has no such route (404) or answers an
        empty list: both are `[]` here. Any other failure raises, so the caller keeps what
        it knew."""
        try:
            body = self._call("GET", "/tools/cards", actor, what="its tool cards")
        except ClientError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                return []
            raise
        cards = body.get("cards") if isinstance(body, dict) else None
        if not isinstance(cards, list):
            raise ClientError("the permission service answered its tool cards without a list")
        return [c for c in cards if isinstance(c, dict)]

    def last_call(self, agent: str, actor: str) -> dict | None:
        """`GET /agents/{agent}/last-call` (bab 0.4.45): the newest tool call the service
        recorded for `agent`, as `{"agent", "at", "via", "toolset", "integration", "tool",
        "outcome"}` with null where a key does not apply. None when it recorded none: the
        service answers 404 for that, and a service from before it recorded calls has no
        such route, which is a 404 too. Any other failure raises, so it is never read as
        "no call"."""
        try:
            return self._call("GET", f"/agents/{agent}/last-call", actor, what=f"{agent}'s last tool call")
        except ServiceRefused as exc:
            if exc.status == 404:
                return None
            raise

    def org_accounts(self, integration: str, actor: str) -> list[dict]:
        return self._call("GET", f"/integrations/{integration}/accounts", actor,
                          what=f"the accounts of {integration}").get("accounts", [])

    def org_hub_role_arn(self, integration: str, actor: str) -> str:
        for i in self.integrations(actor):
            if i["integration"] == integration:
                return str(i.get("hub_role_arn") or "")
        return ""

    def external_id_for(self, parent: str, account_id: str) -> str:
        """The per-account external id of the first hub-and-spoke shape, kept so an account
        connected under it keeps leasing. New accounts use the organization's (#275)."""
        return _external_id(self._token, f"{parent}:{account_id}")

    def external_id_for_org(self, parent: str) -> str:
        """One external id per organization (#275): every member account's spoke role
        trusts the hub with the same id, so one template deploys the role everywhere
        and the hub finds the accounts that have it. Derived from the room's console
        token, so the set-up page and the connect agree before anything is stored."""
        return _external_id(self._token, parent)

    def discover_accounts(self, integration: str, actor: str, role_name: str | None = None) -> dict:
        """`POST /integrations/{org}/discover`: which of an organization's accounts the
        service can reach. AWS names the spoke role to look for; a Google Cloud folder or
        organization (kobo#390) sends an empty body, since its identity is granted directly."""
        body = {"role_name": role_name} if role_name else {}
        # The service probes every account of the organization (two role hops each, eight at a
        # time); twenty accounts take longer than the client's fifteen seconds, and the first
        # Check accounts on dev timed out while the service was still working (2026-11-01).
        return self._call("POST", f"/integrations/{integration}/discover", actor, json=body,
                          what=f"the accounts of {integration}", timeout=DISCOVER_TIMEOUT_S)

    def models(self, integration: str, actor: str, *, location: str | None = None, region: str | None = None) -> dict:
        """`GET /integrations/{id}/models` (kobo#405): the chat models the service
        can list at that integration, within reason (generally available, latest
        versions). Vertex AI takes `location` (default global), Bedrock `region`
        (default us-east-1); the service answers `{integration, provider, models:
        [{id, label, publisher, family, stage, via}], fetched_at}` and a vendor
        refusal as 502 with the vendor's sentence, which `ClientError` carries."""
        params = {k: v for k, v in (("location", location), ("region", region)) if v}
        return self._call("GET", f"/integrations/{integration}/models", actor, params=params or None,
                          what=f"the models of {integration}", timeout=DISCOVER_TIMEOUT_S)

    def delete_integration(self, integration: str, actor: str) -> dict:
        return self._call("DELETE", f"/integrations/{integration}", actor, what=f"disconnecting {integration}")

    def delete_agent(self, agent: str, actor: str) -> dict:
        """bab 0.4.23: the agent is gone from the room, and what it held goes with it
        (`{grants_revoked, requests_withdrawn, integrations_removed, removed, kept, ...}`).
        Refused (409) while the topology still lists the agent."""
        return self._call("DELETE", f"/agents/{agent}", actor, what=f"removing {agent}")

    def talks_to(self, agent: str, actor: str) -> list[str]:
        """The agents `agent` holds an active `a2a_ask` grant on (bab's
        `GET /agents/{asker}/talks-to` -> {"agent", "talks_to": [names]})."""
        return list(self._call("GET", f"/agents/{agent}/talks-to", actor,
                               what=f"whom {agent} may ask").get("talks_to", []))


def _detail(resp: httpx.Response) -> str:
    """bab's `detail` as a sentence; a dict detail (a lease refusal) is summarised."""
    try:
        detail = resp.json().get("detail")
    except ValueError:
        return f"HTTP {resp.status_code}"
    if isinstance(detail, dict):
        return "; ".join(f"{k}: {v}" for k, v in detail.items() if v) or f"HTTP {resp.status_code}"
    return str(detail or f"HTTP {resp.status_code}")


def build_bab(config) -> BabClient | None:
    """The real client when the org names `bab_url` and the environment holds
    the console token; None otherwise, and Access is off for the room."""
    token = os.environ.get(TOKEN_ENV, "")
    if not config.bab_url or not token:
        return None
    return HttpxBabClient(config.bab_url, token)


def actor_for(email: str | None) -> str:
    """Whom to name in `X-Bab-Actor`: the signed-in person, or the room itself."""
    return (email or "").strip().lower() or ROOM_ACTOR


# ---- the topology the room pushes -------------------------------------------


def topology_agent(agent) -> dict:
    """One agent as bab's topology names it: the team it belongs to and the pod
    identity that is it. The team is the agent's group, the one an operator
    files it under and the room gates on. Until 2026-12-02 this sent the card's
    `team`, a label the owner types for the skills catalog, so bab filed nearly
    every agent under `shared` whatever its group was. Every agent runs as
    `agent-<name>` in namespace `<name>`, a connected one included: its wiring
    puts it on the room's account (ruling 2026-11-16). Until then this named a
    connected agent's identity as the bare name, an account no connected agent
    ran as."""
    return {
        "name": agent.name, "team": agent.group_name or "shared",
        "namespace": agent.name, "service_account": f"agent-{agent.name}",
        # Whether the agent runs its team's own code: the permission service
        # serves a toolset kept to such agents to no other.
        "own_code": getattr(agent, "kind", None) == KIND_CONNECTED,
    }


def push_reviewers(bab: BabClient, config, actor: str) -> dict | None:
    """Tell the permission service who runs this room: its operators, and the
    home person of a room with no sign-in, as the people who may connect a
    vendor and decide a request. For a room with no
    directory, where nothing else could tell it. Never raises: a service that
    reads those teams from a directory refuses this, and that is its answer,
    not a failure; one that does not know the call yet is an older one."""
    put = getattr(bab, "put_reviewers", None)
    if put is None:
        return None
    named = {o.strip().lower() for o in config.operators if o.strip()}
    # A room with no sign-in is run by its home person (`main._is_admin_under`).
    home = (getattr(config, "home_person", "") or "").strip().lower()
    if home and not config.perimeter:
        named.add(home)
    people = sorted(named)
    try:
        out = put(people, people, actor)
    except ClientError as exc:
        log.info("the permission service keeps its own admin list: %s", exc)
        return None
    log.info("bab reviewers pushed: %s", out)
    return out


def push_topology(bab: BabClient, agents, actor: str) -> dict | None:
    """Tell bab which agents exist. Never raises: the push is a projection of
    the room's own state and a failure here must not fail a create or a
    destroy; the next push (boot, create, destroy, the Review pane's Sync
    button) carries the same facts. The same push makes every READY built
    agent askable (`ensure_agent_integrations`), so a room that upgrades
    into kobo#310 has its agents in bab's `agents` vendor after one boot."""
    try:
        out = bab.put_topology([topology_agent(a) for a in agents], actor)
    except ClientError as exc:
        log.warning("bab topology push failed: %s", exc)
        return None
    log.info("bab topology pushed: %s", out)
    ensure_agent_integrations(bab, agents, actor)
    return out


def _askable(agent) -> bool:
    """A READY built agent: the only kind the switchboard can carry a pair to
    (`kobo_api.pairs.allowed_pairs` names no other)."""
    return agent.status == AgentStatus.READY and getattr(agent, "kind", None) != KIND_CONNECTED


def ensure_agent_integrations(bab: BabClient, agents, actor: str) -> list[str]:
    """Every READY built agent is an `agents` integration in bab (kobo#310,
    gate 1): `PUT /integrations/{agent}` {vendor: "agents", spec: {name},
    ceiling: ["a2a_ask"]} for each one bab does not hold yet. Returns the
    names put. Never raises; a miss is logged and the next push tries again."""
    try:
        held = {i["integration"] for i in bab.integrations(actor) if i.get("vendor") == AGENTS_VENDOR}
    except ClientError as exc:
        log.warning("bab integrations unreadable; agents left as they are: %s", exc)
        return []
    put: list[str] = []
    for agent in agents:
        if not _askable(agent) or agent.name in held:
            continue
        try:
            bab.put_integration(agent.name, AGENTS_VENDOR, {"name": agent.name}, [A2A_ASK], actor)
        except ClientError as exc:
            log.warning("bab would not take %s as an agents integration: %s", agent.name, exc)
            continue
        put.append(agent.name)
    return put


def remove_agent_integration(bab: BabClient, name: str, actor: str) -> bool:
    """`DELETE /integrations/{agent}` on destroy; bab drops the grants on it.
    True when it is gone (deleted now, or already absent), False when bab
    refused or could not be reached."""
    try:
        bab.delete_integration(name, actor)
    except ClientError as exc:
        if "no integration" in str(exc):
            return True
        log.warning("bab kept the agents integration for %s: %s", name, exc)
        return False
    return True


def remove_agent(bab: BabClient, name: str, actor: str) -> bool:
    """`DELETE /agents/{agent}` on destroy, after the topology push that dropped
    the agent (bab 0.4.23, kobo#476): every grant it held anywhere is revoked,
    its waiting requests are withdrawn, and its repository set and its `agents`
    integration are removed, whoever pressed Destroy. Before this the room
    deleted the `agents` integration alone, and a destroyed agent's repository
    set, its grants on it and anything it had asked for stayed in the service.
    A service older than 0.4.23 has no such route (it answers Not Found); the
    room then does what it did before. True when the agent's access is gone,
    False when the service refused or could not be reached."""
    try:
        out = bab.delete_agent(name, actor)
    except ClientError as exc:
        if "Not Found" in str(exc) or "Method Not Allowed" in str(exc):
            return remove_agent_integration(bab, name, actor)
        log.warning("bab kept what %s held: %s", name, exc)
        return False
    if out.get("kept"):
        log.info("bab kept %s after %s was removed: another agent holds or awaits a level there",
                 ", ".join(out["kept"]), name)
    return True


# ---- the picker ------------------------------------------------------------

CLOUD_LABELS = {"aws": "AWS", "gcp": "Google Cloud", "azure": "Azure"}
# A service vendor a room may hold several connections of names them too (2026-12-02).
ACCOUNT_NOUN = {"aws": "account", "gcp": "project", "azure": "subscription", "mcp": "server", "amplitude": "region"}
# The service vendors a room may hold more than one connection to, each with a gateway target
# of its own named `<connection>-mcp`: MCP servers, and Amplitude's two data regions (kobo#610).
MANY_CONNECTIONS = frozenset({"mcp", "amplitude"})


def several_connections(integrations: list[dict]) -> set[str]:
    """The connections of a vendor in `MANY_CONNECTIONS` the room holds more than one of:
    the ones a person, and an agent, has to be told apart by name."""
    held: dict[str, list[str]] = {}
    for row in integrations:
        if row.get("vendor") in MANY_CONNECTIONS and not row.get("parent"):
            held.setdefault(row["vendor"], []).append(row["integration"])
    return {i for ids in held.values() if len(ids) > 1 for i in ids}


# ---- how write access is asked for, one connection at a time ----------------
# `choice`: the vendor's whole write permissions are listed on the agent's Access tab and
# asked for by name. `assistant`: write is asked for one change at a time, through an
# assistant, and a whole write permission is refused there. The permission service says
# which for each connection (`write` on a row of `GET /integrations`, and `write_set`: what
# the connection says for itself, null when it follows its vendor), and takes a change of
# it on the rules route (`put_rules`). A service from before that says nothing.
WRITE_CHOICE, WRITE_ASSISTANT = "choice", "assistant"
WRITE_WAYS = (WRITE_CHOICE, WRITE_ASSISTANT)
# The vendors whose write is asked for through an assistant unless a connection says
# otherwise: the permission service's own defaults, read here only to mark the default
# on a connection that says otherwise, in front of a service whose catalogue does not
# name its vendor's (`default_way`).
ASSISTANT_BY_DEFAULT = frozenset({"aws", "gcp", "azure"})


def said_way(row: dict | None, under: dict | None = None) -> str | None:
    """How write is asked for on a connection as the permission service says it (`write` on
    the listing's row, the value in force there: the row's own word, else that of the row
    it hangs under, else its vendor's default), or None from a service that does not say.
    `under` is the connection an agent's own repository set sits under, which answers
    only for a set whose own row says nothing."""
    for held in (row, under):
        way = (held or {}).get("write")
        if way in WRITE_WAYS:
            return way
    return None


def default_way(row: dict, parent: dict | None = None, vendor_default: str | None = None) -> str:
    """What a connection goes by when it says nothing of its own: what its row answers
    while it follows (`write_set` null); else what the row it hangs under answers (an
    account under its organization); else its vendor's default as the catalogue names it
    (`vendor_default`), or the service's stated defaults where the catalogue does not."""
    if row.get("write_set") is None and row.get("write") in WRITE_WAYS:
        return row["write"]
    if (parent or {}).get("write") in WRITE_WAYS:
        return parent["write"]
    if vendor_default in WRITE_WAYS:
        return vendor_default
    return WRITE_ASSISTANT if row.get("vendor") in ASSISTANT_BY_DEFAULT else WRITE_CHOICE


def _add_account(accounts: list[dict], iid: str, name: str, row: dict | None, org: str | None,
                 account_id: str | None = None, *, repositories: list[str] | None = None,
                 has_repo_set: bool = False, every: bool = False, under: dict | None = None) -> None:
    """`under` is the service connection an agent's own set sits under, which answers for
    how write is asked for on a set whose own row does not say (`said_way`)."""
    if any(a["id"] == iid for a in accounts):
        return
    accounts.append({"id": iid, "name": name, "connected": row is not None,
                     "ceiling": sorted(row.get("ceiling") or []) if row else [],
                     "organization": org, "account_id": account_id or (row or {}).get("account_id"),
                     "repositories": sorted(repositories or []), "has_repo_set": has_repo_set,
                     "all_repositories": every, "write_by": said_way(row, under)})


def child_id(connection: str, agent: str) -> str:
    """The id of an agent's child under a service connection (kobo#365):
    `<connection>-<agent>`, the one integration the agent's GitHub grants target."""
    return f"{connection}-{agent}"


def child_repositories(row: dict | None) -> list[str]:
    """The repository set a child carries: bab's listing names it as
    `repositories` on the row (0.4.12); a row that still carries its `spec`
    (the test fake, an older service) is read the same way. [] for none."""
    row = row or {}
    repos = row.get("repositories") or (row.get("spec") or {}).get("repositories") or []
    return sorted(str(r) for r in repos)


def child_every(row: dict | None) -> bool:
    """Whether a child is every repository the connection can see, for Read
    alone (bab 0.4.26: `all_repositories`), instead of a named set."""
    row = row or {}
    return bool(row.get("all_repositories") or (row.get("spec") or {}).get("all_repositories"))


def _labelled(tree: dict, vendor: str, lanes: Lanes) -> dict:
    """The catalogue tree with `label` on every permission: bab's when it sends one
    (0.4.12), null before that, so the UI reads one shape either way. And `tool`
    (kobo#474): whether holding the permission puts any tool in front of an agent
    (`gateway_lane.Lanes.opens_tool`); the picker greys a row that opens nothing, so a
    grant that would do nothing is never asked for.

    A level passes through as the service sent it: `level` (`all` or `area`), `covers` (the
    read permissions it includes) and `hidden` (true for a permission no longer offered that
    an agent may still hold) are the service's to say, and are absent from a service that has
    no levels. A level opens a tool when it
    does by its own name or when anything it covers does: it stands for those permissions,
    and greying it because no tool names the level itself would leave it unaskable. That is
    the picker's half of one rule; `gateway_lane.Covered` is the other, which gives an agent
    that holds the level the lanes of what it covers. `Lanes.opens_tool` answers for one
    name with no catalogue in hand, so the covered names are asked for here."""
    def opens(p: dict) -> bool:
        if lanes.opens_tool(vendor, p["name"]):
            return True
        return bool(p.get("level")) and any(lanes.opens_tool(vendor, str(c)) for c in p.get("covers") or [])

    groups = [{**g, "permissions": [{**p, "label": p.get("label"), "tool": opens(p)}
                                    for p in g.get("permissions", [])]}
              for g in tree.get("groups", [])]
    return {**tree, "groups": groups}


def picker(bab: BabClient, actor: str, agent: str | None = None, *, lanes: Lanes) -> list[dict]:
    """The tree the Permissions section walks: vendor, then (for a cloud) the account,
    project or subscription, then the vendor's permissions grouped its way with the tier
    as a column. A cloud's accounts are the rows connected in bab, with their ceiling and
    under their organization when there is one; nothing else (#301): an account the hub
    can see but nobody connected, or one an org file merely named, is not offered, since
    an agent cannot be granted anything there. An organization row itself is never
    offered: a lease is for an account. A service vendor has one "account": its
    connection, or a placeholder when none is connected yet, so the vendor stays
    discoverable. Nothing above a connection's ceiling is hidden; the UI greys it with
    the reason.

    A service connection may carry children, one per agent (kobo#365: GitHub, a repo set
    per agent as the child `<connection>-<agent>`). Given `agent`, that vendor shows ONE
    account: the agent's own child when it exists (`repositories`, `has_repo_set` true),
    else the connection as a placeholder for the set still to pick; other agents' children
    are never offered. Without an agent, children are hidden and the connection stands."""
    integrations = bab.integrations(actor)
    known = {v["vendor"]: v for v in bab.vendors(actor)}
    names: list[str] = list(known)
    for i in integrations:
        if i["vendor"] not in names:
            names.append(i["vendor"])
    out = []
    for vendor in names:
        if vendor == AGENTS_VENDOR:
            # Asking another agent is requested from the Access tab's Other agents
            # section (kobo#310), not from the Permissions picker.
            continue
        meta = known.get(vendor) or {"kind": "cloud" if vendor in CLOUD_LABELS else "service",
                                      "label": CLOUD_LABELS.get(vendor, vendor), "account": ACCOUNT_NOUN.get(vendor)}
        try:
            tree = bab.catalogue(vendor, actor)
        except ClientError as exc:
            log.warning("bab catalogue for %s unavailable: %s", vendor, exc)
            tree = {"groups": [], "tiers": []}
        rows = [i for i in integrations if i["vendor"] == vendor]
        orgs = [i for i in rows if i.get("kind") == "org"]
        connected = {i["integration"]: i for i in rows if i.get("kind") != "org"}
        accounts: list[dict] = []
        if meta["kind"] == "cloud":
            # An account with no ceiling has nothing an agent could be granted (an
            # AWS account connected for its Bedrock models only): the room lists
            # it under Integrations, the picker does not offer it.
            for org in orgs:
                for i in rows:
                    if i.get("parent") == org["integration"] and i.get("ceiling"):
                        _add_account(accounts, i["integration"], i.get("name") or i["integration"], i, org["integration"])
            for iid, row in connected.items():
                if not row.get("parent") and row.get("ceiling"):
                    _add_account(accounts, iid, row.get("name") or iid, row, None)
        else:
            for iid, row in connected.items():
                if row.get("parent"):
                    continue  # a child: offered only as the asking agent's own, below
                child = connected.get(child_id(iid, agent)) if agent else None
                if child is not None and child.get("parent") == iid:
                    _add_account(accounts, child["integration"], row.get("name") or iid, child, None,
                                 repositories=child_repositories(child), has_repo_set=True, every=child_every(child),
                                 under=row)
                else:
                    _add_account(accounts, iid, row.get("name") or iid, row, None)
            if not accounts:
                accounts.append({"id": vendor, "name": meta["label"], "connected": False, "ceiling": [],
                                 "organization": None, "account_id": None, "repositories": [], "has_repo_set": False})
        tree = _labelled(tree, vendor, lanes)
        # Whether the ROOM is connected to this vendor (kobo#371): a cloud when at
        # least one account row is connected; a service (GitHub included) when a
        # parentless row exists. An agent's child alone is not a connection. The
        # placeholder account for an unconnected service vendor stays for the
        # callers that read it; the Access tab lists connected vendors only.
        if meta["kind"] == "cloud":
            is_connected = any(a["connected"] for a in accounts)
        else:
            is_connected = any(not row.get("parent") for row in connected.values())
        out.append({"id": vendor, "kind": meta["kind"], "label": meta.get("label") or vendor,
                    "connected": is_connected,
                    # The service names the noun (bab 0.3.1+: account, project, subscription); an
                    # older one, or a vendor it has not labelled, falls back to the room's table.
                    "account_noun": meta.get("account") or ACCOUNT_NOUN.get(vendor) or ("account" if meta["kind"] == "cloud" else None),
                    "organizations": [{"id": o["integration"], "name": o.get("name") or o["integration"]} for o in orgs],
                    "accounts": accounts, "groups": tree.get("groups", []), "tiers": tree.get("tiers", [])})
    return out


# ---- one connection, as the Access tab's two blocks ------------------------

LEVEL_ALL = "all"
LEVEL_AREA = "area"
READ_TIER = "read"
# Where an agent stands on a connection's read access.
READ_NONE, READ_ALL, READ_AREAS = "none", "all", "areas"
# Where one row stands. `included` is a row the agent reaches through a level it holds;
# it can still be asked for by itself, which is what moving down from the level does.
STATUS_GRANTED = "granted"
STATUS_PENDING = "pending"
STATUS_NO_TOOL = "no_tool"
STATUS_REPOSITORIES_REQUIRED = "repositories_required"
STATUS_NOT_PERMITTED = "not_permitted"
STATUS_INCLUDED = "included"
STATUS_AVAILABLE = "available"


def levels_known(vendors: list[dict]) -> bool:
    """Whether the permission service says anything about levels: some permission in the
    picker's answer carries `level` or `hidden`. A service with no levels sends neither,
    and the room then adds no `read` block (`connection_access`); the Read switch and the
    write rows need no levels and are there either way."""
    return any(p.get("level") or "hidden" in p
               for v in vendors for g in v.get("groups", []) for p in g.get("permissions", []))


def _standing(account: dict, grants: list[dict], pending: list[dict]) -> tuple[dict[str, dict], set[str]]:
    """What the agent holds on one connection, by permission, and the permissions it has
    asked for there that wait for a reviewer."""
    here = account["id"]
    held = {g.get("permission"): g for g in grants
            if g.get("integration") == here and g.get("state", "active") != "expired"}
    waiting = {p for r in pending if r.get("integration") == here and r.get("kind") != "repositories"
               for p in r.get("permissions") or []}
    return held, waiting


def _row(account: dict, held: dict[str, dict], waiting: set[str], p: dict, through: str | None = None, **more) -> dict:
    """One permission on one connection as a row: where it stands (the first `STATUS_*` that
    applies), the grant behind it when it is held, and the held level it is reached through."""
    name, grant = p["name"], held.get(p["name"])
    if grant is not None:
        status, through = STATUS_GRANTED, None
    elif name in waiting:
        status, through = STATUS_PENDING, None
    elif p.get("tool") is False:
        status, through = STATUS_NO_TOOL, None
    elif account.get("all_repositories") and p.get("tier") != READ_TIER:
        status, through = STATUS_REPOSITORIES_REQUIRED, None
    elif name not in set(account.get("ceiling") or []):
        status, through = STATUS_NOT_PERMITTED, None
    elif through is not None:
        status = STATUS_INCLUDED
    else:
        status = STATUS_AVAILABLE
    return {"name": name, "label": p.get("label"), "description": p.get("description"), "tier": p.get("tier"),
            "status": status, "grant_id": grant.get("id") if grant else None,
            "expires_at": grant.get("expires_at") if grant else None, "included_in": through, **more}


def _whole_write(p: dict) -> bool:
    """A permission above the read tier that is held whole: not a write shape (asked for
    with a scope) and not a level."""
    return p.get("tier") != READ_TIER and not p.get("shape") and p.get("level") not in (LEVEL_ALL, LEVEL_AREA)


def write_way(vendor: dict, account: dict) -> str:
    """How write access is asked for on one connection: `WRITE_CHOICE` or `WRITE_ASSISTANT`.
    The permission service says it for each connection (`write_by` on the account, from the
    listing). One from before it did says nothing, and the answer is read off its catalogue
    as the room always read it: `assistant` where the vendor has a write shape and no whole
    write permission left on offer (each is `hidden`), `choice` anywhere else."""
    said = account.get("write_by")
    if said in WRITE_WAYS:
        return said
    every = [p for g in vendor.get("groups", []) for p in g.get("permissions", [])]
    shapes = any(p.get("shape") and not p.get("hidden") for p in every)
    ticked = any(_whole_write(p) and not p.get("hidden") for p in every)
    return WRITE_ASSISTANT if shapes and not ticked else WRITE_CHOICE


def _withheld(p: dict, way: str) -> bool:
    """Whether a whole write permission is not on offer on a connection: the catalogue marks
    it `hidden` (a service from before the setting), or write is asked for through an
    assistant there."""
    return bool(p.get("hidden")) or way == WRITE_ASSISTANT


def write_rows(vendor: dict, account: dict, grants: list[dict], pending: list[dict]) -> list[dict]:
    """One row per whole write permission offered on a connection: every permission above
    the read tier that is not a write shape (asked for with a scope), where write is chosen
    on the Access tab (`write_way`) and the catalogue does not mark it `hidden`. None on a
    connection whose write is asked for through an assistant. The same rows
    `connection_access` answers as `write`, for a vendor its two blocks do not fit too."""
    way = write_way(vendor, account)
    held, waiting = _standing(account, grants, pending)
    return [_row(account, held, waiting, p)
            for g in vendor.get("groups", []) for p in g.get("permissions", [])
            if _whole_write(p) and not _withheld(p, way)]


def _other_reads(vendor: dict) -> list[dict]:
    """The read-tier permissions of a vendor that its Read switch does not stand for: at a
    vendor with an `all` level, every offered read permission that is neither a level nor
    covered by that one. None at a vendor with no `all` level, where the read permissions
    are the read access."""
    offered = [p for g in vendor.get("groups", []) for p in g.get("permissions", [])
               if p.get("tier") == READ_TIER and not p.get("hidden") and not p.get("shape")]
    full = next((p for p in offered if p.get("level") == LEVEL_ALL), None)
    if full is None:
        return []
    covered = set(full.get("covers") or [])
    return [p for p in offered if p.get("level") not in (LEVEL_ALL, LEVEL_AREA) and p["name"] not in covered]


def other_rows(vendor: dict, account: dict, grants: list[dict], pending: list[dict]) -> list[dict]:
    """One row per read-tier permission the Read switch does not stand for (`_other_reads`),
    asked for one by one, by name. The Access tab lists none to tick (an assistant asks,
    `kobo_request_access`) and shows what the agent holds or waits for of them."""
    held, waiting = _standing(account, grants, pending)
    return [_row(account, held, waiting, p) for p in _other_reads(vendor)]


# ---- one connection's read access, as the Access tab's one switch ----------

SWITCH_ON, SWITCH_OFF, SWITCH_PART, SWITCH_WAITING = "on", "off", "part", "waiting"
GITHUB_VENDOR = "github"
NO_READ_HERE = "This connection allows no read access."
NO_READ_TOOL = "No tool uses read access on this connection yet."
REPOSITORIES_FIRST = "Pick this agent's repositories first."
# How many names a line spells out before it counts the rest.
NAMED_IN_A_LINE = 6


def permission_words(p: dict) -> str:
    """A permission as a page names it: its label, else the service part of its id
    (`aws_s3_read` is "s3")."""
    if p.get("label"):
        return str(p["label"])
    name = str(p.get("name") or p.get("permission") or "")
    name = name.split("_", 1)[1] if "_" in name else name
    return name.removesuffix("_read").replace("_", " ")


def _listed(names: list[str]) -> str:
    """"A", "A and B", "A, B and C", and past `NAMED_IN_A_LINE` the first of them and a count."""
    if len(names) > NAMED_IN_A_LINE:
        names = [*names[:NAMED_IN_A_LINE], f"{len(names) - NAMED_IN_A_LINE} more"]
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def read_switch(vendor: dict, account: dict, grants: list[dict], pending: list[dict]) -> dict:
    """One connection's read access as one switch, for the Access tab and an assistant:
    where the agent stands, what turning it on would ask for, and what read covers there.

    Read means read. At a vendor with an `all` level, read access is exactly that level:
    on asks for it and nothing else, and a read-tier permission the level does not cover
    (using a project's models, which spends money and reads nothing) is no part of the
    switch. It is asked for by itself (`other_rows`), is never revoked by turning read off,
    and does not move the switch. At a vendor with no `all` level, or whose ceiling does not
    carry it, `targets` are the `area` levels the ceiling carries with the read permissions
    none of them covers. A permission no tool uses, one above the ceiling and one no longer
    offered (`hidden`) are never asked for.

    `state` is `on` (every target held, or reached through a held level), `part` (some read
    permission held, not all of it: narrower read asked for through an assistant, or
    permissions no longer offered), `waiting` (nothing held, a read request waits for a
    reviewer) or `off`. `asks` is what turning it on would request now, by name: the targets
    not reached and not already waiting. `waiting` says whether a read request waits, with
    who asked and when, and `requests` each one that does (`id`, `requested_by`), which is
    what taking the switch's request back withdraws. `held` is every read grant on the connection that the switch stands
    for, which is what turning it off revokes. `part` says what is held in a few words, `covers` what read access is
    here, from the catalogue's own descriptions, and `why_not` why it cannot be turned on
    when `asks` is empty and it is not on or waiting: the ceiling carries no read permission,
    no tool uses the ones it carries, or (GitHub) no repository set is saved yet. Nothing
    here grants or asks."""
    every = [p for g in vendor.get("groups", []) for p in g.get("permissions", [])]
    by_name = {p["name"]: p for p in every}
    offered = [p for p in every if p.get("tier") == READ_TIER and not p.get("hidden") and not p.get("shape")]
    full = next((p for p in offered if p.get("level") == LEVEL_ALL), None)
    areas = [p for p in offered if p.get("level") == LEVEL_AREA]
    plain = [p for p in offered if p.get("level") not in (LEVEL_ALL, LEVEL_AREA)]
    ceiling = set(account.get("ceiling") or [])

    def allowed(p: dict) -> bool:
        return p["name"] in ceiling and p.get("tool") is not False

    outside = {p["name"] for p in _other_reads(vendor)}
    if full is not None and allowed(full):
        targets = [full]
    else:
        wide = [p for p in areas if allowed(p)]
        covered = {c for a in wide for c in a.get("covers") or []}
        targets = [*wide, *[p for p in plain if p["name"] not in covered and p["name"] not in outside and allowed(p)]]

    here = account["id"]
    held = [g for g in grants
            if g.get("integration") == here and g.get("state", "active") != "expired" and g.get("kind") != SCOPED_KIND
            and (by_name.get(g.get("permission")) or g).get("tier") == READ_TIER and g.get("permission") not in outside]
    have = {g.get("permission") for g in held}
    asked_rows = [r for r in pending if r.get("integration") == here and r.get("kind") not in ("repositories", SCOPED_KIND)
                  and any((by_name.get(p) or {}).get("tier") == READ_TIER and p not in outside
                          for p in r.get("permissions") or [])]
    asked = {p for r in asked_rows for p in r.get("permissions") or []} - outside

    def reached(p: dict) -> bool:
        if p["name"] in have:
            return True
        if full is not None and full["name"] in have and (
                p.get("level") == LEVEL_AREA or p["name"] in (full.get("covers") or [])):
            return True
        return any(a["name"] in have and p["name"] in (a.get("covers") or []) for a in areas)

    missing = [p for p in targets if not reached(p)]
    if targets and not missing:
        state = SWITCH_ON
    elif held:
        state = SWITCH_PART
    elif asked:
        state = SWITCH_WAITING
    else:
        state = SWITCH_OFF
    # GitHub before a repository set is saved: the one account is the room's connection, and
    # an agent is never granted anything on that.
    no_set = vendor.get("id") == GITHUB_VENDOR and not account.get("has_repo_set")
    asks = [] if no_set else [p["name"] for p in missing if p["name"] not in asked]
    why_not = None
    if state in (SWITCH_OFF, SWITCH_PART) and not asks and not asked:
        if no_set:
            why_not = REPOSITORIES_FIRST
        else:
            why_not = NO_READ_TOOL if any(p["name"] in ceiling for p in offered) else NO_READ_HERE

    part = [permission_words(by_name.get(g.get("permission")) or g) for g in held] if state == SWITCH_PART else []
    if len(targets) == 1:
        covers = str(targets[0].get("description") or permission_words(targets[0]))
    else:
        covers = _listed([permission_words(p) for p in targets]) or None
    first = min(asked_rows, key=lambda r: str(r.get("created_at") or ""), default=None)
    ends = sorted(str(g["expires_at"]) for g in held if g.get("expires_at"))
    return {
        "state": state, "asks": asks, "covers": covers, "part": part, "why_not": why_not,
        "waiting": bool(asked), "requested_by": first.get("requested_by") if first else None,
        "requested_at": first.get("created_at") if first else None,
        "requests": [{"id": r.get("id"), "requested_by": r.get("requested_by")} for r in asked_rows],
        "held": [{"grant_id": g.get("id"), "name": g.get("permission"),
                  "label": permission_words(by_name.get(g.get("permission")) or g),
                  "expires_at": g.get("expires_at"), "granted_by": g.get("granted_by")} for g in held],
        "expires_at": ends[0] if ends else None,
    }


def connection_access(vendor: dict, account: dict, grants: list[dict], pending: list[dict]) -> dict | None:
    """One connection as an assistant reads it, level by level: `{"read": ..., "write": [...]}`,
    worked out here once from the vendor's permission tree (`picker`), the connection's
    ceiling, and what the agent holds (`grants`) and has asked for (`pending`).

    `read.state` is where the agent stands: `all` when it holds or has asked for the vendor's
    `all` level, `areas` when it holds or has asked for part (an area, a read permission, or
    permissions no longer offered), else `none`. `read.all` is the `all` level's row, or None
    for a vendor without one. `read.areas` are the rows to choose from in place of it: the
    vendor's `area` levels when it has any (`areas_kind` `areas`), else the read permissions
    the `all` level covers (`areas_kind` `permissions`); each says `covered_by_all`.
    `read.other` are read rows outside that choice: a read permission no level covers, or
    every read row of a vendor with no `all` level. `read.individual` are the permissions no
    longer offered (`hidden`) that the agent still holds. `write` is one row per mutate or
    destroy permission offered on this connection (`write_rows`: none where write is asked
    for through an assistant); no level ever includes one. A write shape (`shape: true` in the
    catalogue) is in neither block: it is asked for with a scope and is never a row to tick.

    Every row carries `name`, `label`, `description`, `tier`, `status` (one of the `STATUS_*`
    values above, the first that applies in that order), `grant_id` and `expires_at` when
    granted, and `included_in` (the held level's name) when `status` is `included`.

    None for a vendor the two blocks do not fit: no level and more than one read permission.
    The Access tab draws neither block: it draws `read_switch` and `write_rows`, which fit
    every vendor. These are for an assistant that asks for one part of a vendor by name. What a level includes is the permission service's to
    say (`covers`); nothing here grants or widens anything."""
    every = [p for g in vendor.get("groups", []) for p in g.get("permissions", [])]
    # A permission no longer offered that changes things is not a read row: a grant of
    # one is listed with the connection's approved changes (`scoped_changes`).
    hidden = [p for p in every if p.get("hidden") and p.get("tier") == READ_TIER]
    # A write shape is asked for with a scope, through an assistant, and never ticked.
    shown = [p for p in every if not p.get("hidden") and not p.get("shape")]
    full = next((p for p in shown if p.get("level") == LEVEL_ALL), None)
    areas = [p for p in shown if p.get("level") == LEVEL_AREA]
    plain = [p for p in shown if p.get("level") not in (LEVEL_ALL, LEVEL_AREA)]
    reads = [p for p in plain if p.get("tier") == READ_TIER]
    covered = set((full or {}).get("covers") or [])
    if full is None:
        if len(areas) + len(reads) > 1:
            return None
        choices, other, kind = [], [*areas, *reads], "permissions"
    elif areas:
        choices, other, kind = areas, reads, "areas"
    else:
        choices, other, kind = ([p for p in reads if p["name"] in covered],
                                [p for p in reads if p["name"] not in covered], "permissions")

    held, waiting = _standing(account, grants, pending)

    def by_all(p: dict) -> bool:
        return full is not None and p is not full and (p.get("level") == LEVEL_AREA or p["name"] in covered)

    def included_in(p: dict) -> str | None:
        if p.get("tier") != READ_TIER:
            return None
        if full is not None and full["name"] in held and by_all(p):
            return full["name"]
        return next((a["name"] for a in areas if a["name"] in held and p["name"] in (a.get("covers") or [])), None)

    def row(p: dict, **more) -> dict:
        return _row(account, held, waiting, p, included_in(p), **more)

    def asked(p: dict) -> bool:
        return p["name"] in held or p["name"] in waiting

    individual = [{"name": p["name"], "label": p.get("label"), "tier": p.get("tier"),
                   "grant_id": held[p["name"]].get("id"), "expires_at": held[p["name"]].get("expires_at")}
                  for p in hidden if p["name"] in held]
    if full is not None and asked(full):
        state = READ_ALL
    elif any(asked(p) for p in choices) or individual or (full is None and any(asked(p) for p in other)):
        state = READ_AREAS
    else:
        state = READ_NONE
    return {
        "read": {"state": state, "all": row(full) if full is not None else None,
                 "areas": [row(p, covered_by_all=by_all(p)) for p in choices], "areas_kind": kind,
                 "other": [row(p) for p in other], "individual": individual},
        "write": write_rows(vendor, account, grants, pending),
    }


SCOPED_KIND = "scoped"
"""A request, and a grant, for a write shape with the scope it is for."""
NO_END = "no end date"
BEFORE_SCOPED = "Approved before scoped changes"
HELD_WHOLE = "Approved as a whole permission"


def scoped_changes(vendor: dict, account: dict, grants: list[dict], pending: list[dict]) -> dict:
    """The changes one connection carries for the agent, as the Access tab and an assistant
    read them: `{"approved_changes": [...], "pending_changes": [...]}`.

    An approved change is a scoped grant: `said` is the permission service's own line for
    what it opens, `approved_by` and `approved_at` who approved it and when, `term` how long
    it lasts in the service's words with `days` and `expires_at` beside it, `flags` what its
    reviewer was shown as wider than suggested, and `grant_id` what Revoke takes. A grant of a
    whole write permission that is not on offer on this connection (`_withheld`: the catalogue
    marks it `hidden`, or write is asked for through an assistant here) is listed too, as
    `legacy`: it was approved whole, it is never widened, and it runs to its own end. On a
    connection where write is chosen on the Access tab such a grant is a row of `write`
    instead. A pending change is a scoped request that
    waits for a reviewer. `custom` on either says the change is one no described option
    covers, as the service marks its own row (false from a service that does not).
    Nothing here grants anything."""
    here = account["id"]
    way = write_way(vendor, account)
    by_name = {p["name"]: p for g in vendor.get("groups", []) for p in g.get("permissions", [])}
    approved, waiting = [], []
    for g in grants:
        if g.get("integration") != here or g.get("state", "active") == "expired":
            continue
        row = by_name.get(g.get("permission")) or {}
        named = row.get("label") or g.get("permission")
        if g.get("kind") == SCOPED_KIND:
            approved.append({
                "grant_id": g.get("id"), "said": g.get("said") or named, "shape": g.get("shape") or g.get("permission"),
                "approved_by": g.get("granted_by"), "approved_at": g.get("created_at"), "term": g.get("term") or NO_END,
                "days": g.get("days"), "expires_at": g.get("expires_at"), "flags": list(g.get("flags") or []),
                "requested_by": g.get("requested_by"), "reason": g.get("reason"), "request_id": g.get("request_id"),
                "legacy": False, "custom": bool(g.get("custom"))})
        elif row and _whole_write(row) and _withheld(row, way):
            ends = g.get("expires_at")
            approved.append({
                "grant_id": g.get("id"), "said": f"{BEFORE_SCOPED if row.get('hidden') else HELD_WHOLE}: {named}",
                "shape": None,
                "permission": g.get("permission"), "approved_by": g.get("granted_by"),
                "approved_at": g.get("created_at"), "term": f"until {ends}" if ends else NO_END, "days": None,
                "expires_at": ends, "flags": [], "requested_by": None, "reason": None,
                "request_id": g.get("request_id"), "legacy": True, "custom": False})
    for r in pending:
        if r.get("integration") != here or r.get("kind") != SCOPED_KIND:
            continue
        shape = r.get("shape") or next(iter(r.get("permissions") or []), None)
        waiting.append({
            "request_id": r.get("id"), "said": r.get("said") or (by_name.get(shape) or {}).get("label") or shape,
            "shape": shape, "requested_by": r.get("requested_by"), "requested_at": r.get("created_at"),
            "term": r.get("term") or NO_END, "days": r.get("days"), "flags": list(r.get("flags") or []),
            "reason": r.get("note"), "custom": bool(r.get("custom"))})
    return {"approved_changes": approved, "pending_changes": waiting}


LEVEL_NONE, LEVEL_READ, LEVEL_READ_WRITE, LEVEL_OTHER = "none", "read", "read_write", "other"


def read_write(vendor: dict, account: dict, pending: list[dict], switch: dict, writes: list[dict],
               others: list[dict]) -> dict | None:
    """One connection as one choice of three (no access, read only, read and write), for a
    connection whose whole offer is exactly one read permission and one write permission: a
    connected MCP server (its read tools, or every tool). None anywhere else, where the
    Read switch and the list of write permissions say it: a vendor with more to offer, a
    connection whose write is asked for through an assistant, one whose ceiling carries no
    write permission or no read access, and a write permission no tool uses.

    `switch` is the connection's `read_switch`, `writes` its `write_rows` and `others` its
    `other_rows`. `held` is where the agent stands: `none`, `read`, `read_write`, or `other`
    for anything those three do not say (the write permission without read access). `waiting`
    is what a request that waits would bring it to (`read` or `read_write`), or None. `write`
    is the write permission's row, `asks_read` what read only would request now, and
    `requests` each request that waits for either (`id`, `requested_by`), which is what
    taking it back withdraws. Nothing here grants or asks: read only files what the switch
    files, and read and write that with the write permission beside it."""
    offered = [p for g in vendor.get("groups", []) for p in g.get("permissions", [])
               if p.get("tier") == READ_TIER and not p.get("hidden") and not p.get("shape")]
    if len(offered) != 1 or len(writes) != 1 or others or write_way(vendor, account) != WRITE_CHOICE:
        return None
    write = writes[0]
    if write["status"] not in (STATUS_GRANTED, STATUS_PENDING, STATUS_AVAILABLE):
        return None
    if switch["state"] == SWITCH_OFF and not switch["asks"]:
        return None
    reads, changes = switch["state"] == SWITCH_ON, write["status"] == STATUS_GRANTED
    if reads:
        held = LEVEL_READ_WRITE if changes else LEVEL_READ
    else:
        held = LEVEL_NONE if not changes and switch["state"] in (SWITCH_OFF, SWITCH_WAITING) else LEVEL_OTHER
    waiting = None
    if write["status"] == STATUS_PENDING or (switch["waiting"] and changes):
        waiting = LEVEL_READ_WRITE
    elif switch["waiting"]:
        waiting = LEVEL_READ
    here = account["id"]
    ids = {r.get("id") for r in switch.get("requests") or []} | {
        r.get("id") for r in pending
        if r.get("integration") == here and r.get("kind") not in ("repositories", SCOPED_KIND)
        and write["name"] in (r.get("permissions") or [])}
    asked = [r for r in pending if r.get("id") in ids]
    first = min(asked, key=lambda r: str(r.get("created_at") or ""), default=None)
    return {"held": held, "waiting": waiting, "write": write, "asks_read": list(switch["asks"]),
            "requests": [{"id": r.get("id"), "requested_by": r.get("requested_by")} for r in asked],
            "requested_by": first.get("requested_by") if first else None,
            "requested_at": first.get("created_at") if first else None}


def with_access_blocks(vendors: list[dict], grants: list[dict], pending: list[dict], *, known: bool) -> list[dict]:
    """`vendors` with, on every connected account: how write is asked for there (`write_way`:
    `write_by`, always), its read access as one switch (`read_switch`: `read_access`, always),
    the read-tier permissions the switch does not stand for (`other_rows`: `other`, always),
    the whole write permissions offered to tick (`write_rows`: `write`, always; none where
    write is asked for through an assistant), the connection as one choice of three where its
    whole offer is one read and one write permission (`read_write`, else null), the changes
    it carries (`scoped_changes`: `approved_changes` and `pending_changes`, always) and
    `read` (`connection_access`) for every vendor that block fits, when the permission
    service knows levels (`known`, from `levels_known` over the picker's whole answer)."""
    out = []
    for v in vendors:
        accounts = []
        for a in v.get("accounts", []):
            if not a.get("connected"):
                accounts.append(a)
                continue
            blocks = connection_access(v, a, grants, pending) if known else None
            switch, writes, others = (read_switch(v, a, grants, pending), write_rows(v, a, grants, pending),
                                      other_rows(v, a, grants, pending))
            accounts.append({**a, "write_by": write_way(v, a), "read_access": switch, "other": others,
                             "write": writes, **(blocks or {}),
                             "read_write": read_write(v, a, pending, switch, writes, others),
                             **scoped_changes(v, a, grants, pending)})
        out.append({**v, "accounts": accounts})
    return out


def write_asked(bab: BabClient, integration: str, actor: str) -> tuple[str | None, dict[str, dict]]:
    """For a request by name on `integration`: how the permission service says write is asked
    for there (`said_way`: None from a service that does not say; an agent's own repository
    set goes by its connection), and every permission of its vendor above the read tier,
    by name, each as its catalogue row. `(None, {})` when the connection is not there."""
    rows = {i.get("integration"): i for i in bab.integrations(actor)}
    row = rows.get(integration)
    if row is None or not row.get("vendor"):
        return None, {}
    tree = bab.catalogue(row["vendor"], actor)
    # A set under a service connection goes by its connection; an account under an
    # organization says it for itself.
    parent = rows.get(row.get("parent"))
    return said_way(row, parent if parent and parent.get("kind") != "org" else None), {
        p["name"]: p for g in tree.get("groups", []) for p in g.get("permissions", []) if p.get("tier") != READ_TIER}


def takes_changes(bab: BabClient, vendor: str, actor: str) -> bool:
    """Whether the permission service offers a change on a vendor that is asked for with a
    scope: its catalogue carries a write shape. A catalogue that cannot be read is no."""
    try:
        tree = bab.catalogue(vendor, actor)
    except ClientError:
        return False
    return any(p.get("shape") for g in tree.get("groups", []) for p in g.get("permissions", []))


def chooses_write(bab: BabClient, vendor: str, actor: str) -> tuple[bool, str | None]:
    """Whether there is anything to choose about how write is asked for at a vendor, and
    the vendor's default as its catalogue names it (`write`, None from a service that
    does not). There is something to choose where the catalogue carries both a change
    that is asked for with a scope and a whole write permission: with no such change
    write is always asked for on the Access tab, and with no whole write permission the
    tab would have none to list. A catalogue that cannot be read is no."""
    try:
        tree = bab.catalogue(vendor, actor)
    except ClientError:
        return False, None
    every = [p for g in tree.get("groups", []) for p in g.get("permissions", [])]
    said = tree.get("write")
    return (any(p.get("shape") for p in every) and any(_whole_write(p) for p in every),
            said if said in WRITE_WAYS else None)


def flag_words(flags: list[dict] | None) -> list[str]:
    """Each flag as the few words in front of its sentence's colon: "no spreadsheet
    named", "4 spreadsheets named". The whole sentence stays on the flag itself."""
    return [str(f.get("sentence") or "").split(":", 1)[0].strip() for f in flags or [] if f.get("sentence")]


def read_permissions(bab: BabClient, vendor: str, actor: str) -> list[str]:
    """Every read-tier permission the catalogue offers for a vendor: the ceiling a
    read-only connection gets (the connection's own policy is the outer wall)."""
    try:
        tree = bab.catalogue(vendor, actor)
    except ClientError:
        return []
    return sorted(p["name"] for g in tree.get("groups", []) for p in g.get("permissions", []) if p.get("tier") == "read")


def _write_stands(tree: dict) -> tuple[list[dict], list[dict]]:
    """A vendor's catalogue above the read tier, as `(ticked, shapes)`: the write
    permissions still offered to tick (neither `hidden` nor a shape) and its write shapes."""
    above = [p for g in tree.get("groups", []) for p in g.get("permissions", []) if p.get("tier") != READ_TIER]
    return ([p for p in above if not p.get("hidden") and not p.get("shape")],
            [p for p in above if p.get("shape") and not p.get("hidden")])


def write_by_request(bab: BabClient, vendors: tuple[str, ...], actor: str) -> list[str]:
    """The vendors, of those given, whose write access is only ever asked for one change at
    a time: the catalogue carries a write shape and no write permission is left to tick. A
    connect sheet then has no "read and write" to offer. A catalogue that cannot be read
    (the service has no such vendor) counts as no: a choice a person has today is never
    taken away on a guess."""
    found = []
    for vendor in vendors:
        try:
            ticked, shapes = _write_stands(bab.catalogue(vendor, actor))
        except ClientError:
            continue
        if shapes and not ticked:
            found.append(vendor)
    return found


def connect_ceiling(bab: BabClient, vendor: str, actor: str, *, writes: bool) -> list[str]:
    """The ceiling the room sends when it saves a connection. With `writes` ("read and
    write" on the sheet): every permission the catalogue has, as before. Without: the read
    tier, as before, with one exception. At a vendor whose write is only asked for one
    change at a time (a shape and nothing left to tick) the sheet no longer asks, so every
    save says read; such a save still sends every permission, so a write permission the
    service no longer offers stays under the ceiling and a grant made under it keeps
    working until it ends. The vendor's shapes are not the room's to add: the permission
    service puts them in every ceiling that grants anything, at save and at start."""
    try:
        tree = bab.catalogue(vendor, actor)
    except ClientError:
        return []
    every = [p for g in tree.get("groups", []) for p in g.get("permissions", [])]
    ticked, shapes = _write_stands(tree)
    if writes or (shapes and not ticked):
        return sorted(p["name"] for p in every)
    return sorted(p["name"] for p in every if p.get("tier") == READ_TIER)


def all_permissions(bab: BabClient, vendor: str, actor: str) -> list[str]:
    """Every permission the catalogue offers for a vendor, whatever its tier: the
    ceiling of a GitHub connection and of each agent's child under it (kobo#365), so
    Review may approve Review pull requests and Open pull requests where the owner
    asks; bab's tiers still decide how long each grant stands."""
    try:
        tree = bab.catalogue(vendor, actor)
    except ClientError:
        return []
    return sorted(p["name"] for g in tree.get("groups", []) for p in g.get("permissions", []))


def whole_permissions(bab: BabClient, vendor: str, actor: str) -> list[str]:
    """Every permission the catalogue offers for a vendor that is held whole: all of
    them but the write shapes, which are asked for with a scope. What a connection's
    tool rules are worked out from: a rule names the permissions that open a tool to
    whoever holds one, and a shape opens a tool by its scope, never by a rule."""
    try:
        tree = bab.catalogue(vendor, actor)
    except ClientError:
        return []
    return sorted(p["name"] for g in tree.get("groups", []) for p in g.get("permissions", []) if not p.get("shape"))


def active_leases(bab: BabClient, actor: str, now: datetime | None = None) -> list[dict]:
    """Leases whose hour has not run out, newest first."""
    now = now or datetime.now(UTC)
    out = []
    for lease in bab.all_leases(now - timedelta(hours=13), actor):
        try:
            exp = datetime.fromisoformat(str(lease.get("expires_at", "")))
        except ValueError:
            continue
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if exp > now:
            out.append(lease)
    return sorted(out, key=lambda x: str(x.get("issued_at")), reverse=True)


def since_days(days: int, now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)) - timedelta(days=max(1, min(int(days), 90)))


# ---- the Access tab's failure line (kobo#382) ---------------------------------

FAILURE_KINDS = ("lease.failed", "lease.refused")
"""The ledger events that mean the agent asked for a credential and did not get one:
the service could not mint (`lease.failed`, e.g. the vendor answered 422 for a narrowed
token) or would not (`lease.refused`, nothing granted). The agent only tells the person
"my credential did not resolve"; the owner reads the reason on the vendor's row."""
FAILURE_WINDOW = timedelta(hours=24)
FAILURE_EVENTS = 50


def _instant(value) -> datetime | None:
    """An instant the service wrote (naive UTC) or the room did (RFC 3339), aware."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def last_failures(bab: BabClient, agent: str, vendors: list[dict], actor: str,
                  now: datetime | None = None) -> dict[str, dict]:
    """Vendor id -> the newest failed or refused lease for `agent` there within the last
    day, as `{at, kind, reason}`, from ONE read of the service's events (newest first,
    capped) grouped by the vendor the event's integration belongs to (the picker's
    vendors: a vendor's own id, or one of its accounts, an agent's GitHub set included).
    A failure is cleared by a lease at the same vendor issued after it: the agent got
    its credential since, so there is nothing to warn about. The service being away is
    not a reason to fail the Access tab: the answer is then no failures.
    One kind of event is no failure of the agent's: a refusal written for a carried call
    (`via: proxy`) that names no permission. A tool gateway asks every MCP server it
    fronts what it offers each time an agent lists its tools, and a permission service
    older than the one that stopped writing that down records each ask at a vendor the
    agent holds nothing on. The agent asked for nothing there, so the row says nothing."""
    now = now or datetime.now(UTC)
    since = now - FAILURE_WINDOW
    vendor_of: dict[str, str] = {}
    for v in vendors:
        vendor_of[v["id"]] = v["id"]
        for a in v.get("accounts", []):
            vendor_of[a["id"]] = v["id"]
    try:
        events = bab.events(since, None, list(FAILURE_KINDS), agent, FAILURE_EVENTS, actor)
    except ClientError as exc:
        log.warning("bab events for %s unavailable: %s", agent, exc)
        return {}
    out: dict[str, tuple[datetime, dict]] = {}
    for event in events:
        detail = dict(event.get("detail") or {})
        at = _instant(event.get("at"))
        vendor = vendor_of.get(str(detail.get("integration") or "")) or vendor_of.get(str(detail.get("vendor") or ""))
        if at is None or at < since or vendor is None:
            continue
        if event.get("kind") == "lease.refused" and detail.get("via") == "proxy" and not detail.get("permissions"):
            continue
        if vendor in out and out[vendor][0] >= at:
            continue
        reason = str(detail.get("reason") or detail.get("error") or "").strip()
        out[vendor] = (at, {"at": rfc3339(at), "kind": str(event.get("kind") or ""), "reason": reason})
    if not out:
        return {}
    try:
        leases = bab.leases(agent, since, actor)
    except ClientError as exc:
        log.warning("bab leases for %s unavailable: %s", agent, exc)
        leases = []
    for lease in leases:
        vendor = vendor_of.get(str(lease.get("integration") or ""))
        issued = _instant(lease.get("issued_at"))
        if vendor in out and issued is not None and issued > out[vendor][0]:
            del out[vendor]
    return {vendor: row for vendor, (_, row) in out.items()}


# ---- the Agent connections pane (kobo#371) ----------------------------------

AGENT_CONNECTIONS_WORKERS = 6
"""How many permission-service calls the pane's builder has in flight at once."""


@dataclass(frozen=True)
class _Holdings:
    """The three cheap reads behind Admin > Agent connections, grouped per agent:
    `children` (an agent's own connections, e.g. its GitHub repository set), `leased`
    (its unexpired leases), `asked` (every agent that ever asked) and `approved`
    (those with an approved request, which is where grants come from)."""
    by_id: dict[str, dict]
    children: dict[str, list[dict]]
    leased: dict[str, list[dict]]
    asked: set[str]
    approved: set[str]


def _holdings(bab: BabClient, names: list[str], actor: str, now: datetime) -> _Holdings:
    """One `integrations()` (children grouped by the agent suffix of their id and
    their `parent`), one `all_leases()` filtered to the unexpired, one
    `requests("all")`. Agent-to-agent asks (`agents` vendor) are left out."""
    integrations = [i for i in bab.integrations(actor) if i.get("vendor") != AGENTS_VENDOR]
    by_id = {i["integration"]: i for i in integrations}
    leases = [lease for lease in active_leases(bab, actor, now)
              if by_id.get(lease.get("integration"), {}).get("vendor") != AGENTS_VENDOR]
    requests = bab.requests("all", None, actor)
    asked = {r.get("agent") for r in requests}
    approved = {r.get("agent") for r in requests if r.get("status") == "approved"
                and by_id.get(r.get("integration"), {}).get("vendor") != AGENTS_VENDOR}

    children: dict[str, list[dict]] = {n: [] for n in names}
    for row in integrations:
        owner = _child_agent(row)
        if owner in children:
            children[owner].append(row)
    leased: dict[str, list[dict]] = {n: [] for n in names}
    for lease in leases:
        if lease.get("agent") in leased:
            leased[lease["agent"]].append(lease)
    return _Holdings(by_id, children, leased, asked, approved)


def agent_access_summary(bab: BabClient, agents: list[dict], actor: str, *, now: datetime | None = None) -> dict:
    """The admin Overview's Agent connections figure (2026-11-01): how many of the
    room's agents hold access anywhere right now, from the same three reads
    `agent_connections` starts with and WITHOUT its `grants(agent)` fan-out, which
    the Overview (one glance, every open) must not pay for. An agent counts when it
    has a connection of its own, an unexpired lease, or an approved request: a grant
    is what an approved request becomes, so this reads as the grant without asking
    for it. The one way it can run high: a grant revoked after approval still counts
    its agent until that agent holds nothing else, and the pane itself is exact."""
    now = now or datetime.now(UTC)
    names = [a["name"] for a in agents]
    held = _holdings(bab, names, actor, now)
    holding = [n for n in names if held.children[n] or held.leased[n] or n in held.approved]
    return {"agents_with_access": len(holding), "agents": len(names), "fetched_at": now.isoformat()}


def _child_agent(row: dict) -> str | None:
    """The agent a child row belongs to, from the id convention `<parent>-<agent>`
    (`child_id`); None for a row that is not a child or whose id does not follow it."""
    parent, iid = row.get("parent"), row.get("integration") or ""
    if not parent or not iid.startswith(f"{parent}-"):
        return None
    return iid[len(parent) + 1:] or None


def agent_connections(bab: BabClient, agents: list[dict], actor: str, *, now: datetime | None = None,
                      workers: int = AGENT_CONNECTIONS_WORKERS) -> dict:
    """What every agent holds at every vendor right now, for Admin > Agent connections
    (kobo#371): one entry per agent the room knows (`agents`: plain dicts with `name`,
    `team`, `status`, read from the room's table and detached before this is called,
    so no database session is open across the permission-service calls), newest
    activity first, each with its vendors and under each vendor the agent's own
    connections (its children, e.g. its GitHub repository set), its grants and its
    unexpired leases. An agent with nothing anywhere is listed with an empty
    `vendors`, so the pane is the whole truth.

    Reads: `_holdings` (one `integrations()`, one `all_leases()`, one
    `requests("all")`), one `vendors()` for the labels, then `grants(agent)` for each
    agent that has a child, a request or a lease, fanned out on a small thread pool.
    Agent-to-agent asks (`agents` vendor) are not vendors here."""
    from concurrent.futures import ThreadPoolExecutor

    now = now or datetime.now(UTC)
    names = [a["name"] for a in agents]
    held = _holdings(bab, names, actor, now)
    by_id, children, leased, asked = held.by_id, held.children, held.leased, held.asked
    labels = {v["vendor"]: v.get("label") or v["vendor"] for v in bab.vendors(actor)}

    busy = [n for n in names if children[n] or leased[n] or n in asked]
    grants: dict[str, list[dict]] = {n: [] for n in names}
    if busy:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(busy)))) as pool:
            for name, rows in zip(busy, pool.map(lambda n: bab.grants(n, actor), busy), strict=True):
                grants[name] = [g for g in rows if g.get("permission") != A2A_ASK
                                and by_id.get(g.get("integration"), {}).get("vendor") != AGENTS_VENDOR]

    def vendor_of(integration: str | None) -> str:
        row = by_id.get(integration or "")
        return row["vendor"] if row else (integration or "unknown")

    def label_of(vendor: str) -> str:
        return labels.get(vendor) or CLOUD_LABELS.get(vendor) or vendor

    out = []
    for a in agents:
        name = a["name"]
        vendors: dict[str, dict] = {}

        def at(vendor: str) -> dict:
            return vendors.setdefault(vendor, {"vendor": vendor, "label": label_of(vendor),
                                               "connections": [], "grants": [], "leases": []})

        stamps: list[str] = []
        for row in children[name]:
            parent = by_id.get(row.get("parent") or "", {})
            at(row["vendor"])["connections"].append({
                "id": row["integration"], "name": row.get("name") or parent.get("name") or row["integration"],
                "repositories": child_repositories(row), "all_repositories": child_every(row)})
            stamps.append(str(row.get("updated_at") or row.get("created_at") or ""))
        for g in grants[name]:
            at(vendor_of(g.get("integration")))["grants"].append({
                "id": g.get("id"), "integration": g.get("integration"), "permission": g.get("permission"),
                "tier": g.get("tier"), "expires_at": g.get("expires_at"), "granted_by": g.get("granted_by"),
                "state": g.get("state")})
            stamps.append(str(g.get("created_at") or ""))
        for lease in leased[name]:
            at(vendor_of(lease.get("integration")))["leases"].append({
                "id": lease.get("id"), "integration": lease.get("integration"),
                "permissions": list(lease.get("permissions") or []), "task": lease.get("task"),
                "issued_at": lease.get("issued_at"), "expires_at": lease.get("expires_at"),
                "via": lease.get("via") or lease.get("minter")})
            stamps.append(str(lease.get("issued_at") or ""))
        out.append({"name": name, "team": a.get("team"), "status": a.get("status"),
                    "vendors": sorted(vendors.values(), key=lambda v: v["label"].lower()),
                    "_latest": max((s for s in stamps if s), default="")})
    # Newest activity first; the quiet agents after, by name.
    active = sorted([e for e in out if e["_latest"]], key=lambda e: e["_latest"], reverse=True)
    quiet = sorted([e for e in out if not e["_latest"]], key=lambda e: e["name"])
    for e in out:
        del e["_latest"]
    return {"agents": active + quiet, "fetched_at": now.isoformat()}


__all__ = [
    "A2A_ASK",
    "AGENTS_VENDOR",
    "KEEP",
    "ROOM_ACTOR",
    "SCOPED_KIND",
    "TOKEN_ENV",
    "TOOL_CALLED",
    "BabClient",
    "HttpxBabClient",
    "ServiceRefused",
    "actor_for",
    "agent_access_summary",
    "agent_connections",
    "all_permissions",
    "build_bab",
    "child_every",
    "child_id",
    "child_repositories",
    "chooses_write",
    "ensure_agent_integrations",
    "last_failures",
    "picker",
    "push_topology",
    "read_permissions",
    "remove_agent",
    "remove_agent_integration",
    "said_way",
    "scoped_changes",
    "since_days",
    "takes_changes",
    "topology_agent",
    "write_asked",
    "write_way",
]
