"""agentgateway as the room's tool gateway (`kobo_api.agentgateway_admin`): the
contract with the file the gateway runs. Gate: which agent may call which tool."""

from datetime import UTC, datetime

import pytest
import yaml

from kobo_api.agentgateway_admin import AgentGatewayAdmin, GatewayFile, subject
from kobo_api.bab import ROOM_ACTOR, TOOL_CALLED
from kobo_api.clients import ClientError
from kobo_api.gateway_pair import GatewayPair
from kobo_api.liminal_admin import GatewayGrant, TargetNotFound
from tests.fakes import FakeBab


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


# ---- what an agent did, from the permission service's record -----------------


def _at(minute: int) -> str:
    """An instant as the permission service writes it: UTC, no offset."""
    return f"2026-12-20T10:{minute:02d}:00"


def _ts(minute: int) -> float:
    return datetime(2026, 12, 20, 10, minute, tzinfo=UTC).timestamp()


def _called(bab: FakeBab, minute: int, **detail) -> None:
    """One `tool.called` event, as the service lists it."""
    bab._events.append({"id": len(bab._events) + 1, "at": _at(minute), "kind": TOOL_CALLED, "actor": "agent:fred",
                        "detail": {"agent": "fred", **detail}})


def _recording(bab: FakeBab, kubectl: _Kubectl | None = None) -> AgentGatewayAdmin:
    """The gateway's admin client, asking `bab` for calls the way the room wires it."""
    return AgentGatewayAdmin(
        GatewayFile(kubectl or _Kubectl(), "agentgateway", carrier=CARRIER),
        calls=lambda agent, since, limit: bab.events(since, None, [TOOL_CALLED], agent, limit, ROOM_ACTOR),
        last_call=lambda agent: bab.last_call(agent, ROOM_ACTOR),
    )


class _Audited:
    """A gateway that keeps its own audit: the rows it answers, or a refusal."""

    def __init__(self, rows=(), *, fail: str = ""):
        self.rows, self.fail = list(rows), fail

    def audit(self, *, persona, since=None, limit=200):
        if self.fail:
            raise ClientError(self.fail)
        return [row for row in self.rows if since is None or row["ts"] >= since][:limit]


def test_a_call_the_permission_service_recorded_reads_as_a_row_of_the_first_gateways_audit():
    """Contract with the agent's page, which reads one row shape
    (`liminal_admin.HttpxLiminalAdminClient.audit`): seconds since the epoch,
    an action that says whether the call was let through, and a detail naming
    the tool as the agent calls it. A tool the permission service serves is
    `<toolset>.<tool>`. A call it carried to a vendor's server is named after
    the target the room put on the gateway for that connection: `<id>-mcp`, or
    the id where that is the target's name. The record does not say which of
    a connection's two lanes a call came through, so it is named after the
    first. A refusal, by the room's rules or by the service, reads as a call
    that was not let through; any other ending that is not `ok` reads as a
    call that failed; each carries its words. Arguments are never kept: the
    operation stands where they would be, when the record names one. An older
    permission service lists no such event, and that is no rows, as is no way
    to ask. A service that does not answer is raised, never read as no rows,
    for the calls and for the last call alike."""
    bab, kubectl = FakeBab(), _Kubectl()
    admin = _recording(bab, kubectl)
    for name in ("github-mcp", "github-mcp-write", "atlassian"):
        admin.put_target(name, {"url": f"https://{name}.example/mcp", "required_scope": "x:read"})
    assert admin.audit(persona="fred", since=_ts(0), limit=500) == [], "a service that records no calls"

    _called(bab, 1, via="tools", toolset="aws", integration="aws-prod", tool="call",
            operation="ec2:DescribeInstances", outcome="ok", ms=212)
    _called(bab, 2, via="proxy", integration="github", tool="create_issue", outcome="ok", ms=840)
    _called(bab, 3, via="proxy", integration="atlassian", tool="searchJiraIssuesUsingJql", outcome="error", ms=95)
    _called(bab, 4, via="proxy", integration="notes", tool="search", outcome="refused", ms=3)
    _called(bab, 5, via="tools", toolset="aws", integration="aws-prod", tool="call", operation=None, outcome="denied", ms=140)
    for minute, ending in enumerate(("invalid", "failed", "busy", "paused"), start=6):
        _called(bab, minute, via="tools", toolset="aws", integration=None, tool="call", operation=None, outcome=ending, ms=1)
    bab._events.append({"id": 99, "at": _at(30), "kind": "lease.minted", "actor": "agent:fred", "detail": {"agent": "fred"}})

    rows = admin.audit(persona="fred", since=_ts(0), limit=500)
    assert [r["ts"] for r in rows] == [_ts(m) for m in range(9, 0, -1)], "newest first, calls alone"
    by_minute = {r["ts"]: r for r in rows}
    assert by_minute[_ts(1)] == {
        "ts": _ts(1), "action": "access_allow", "persona": "fred", "agent": None,
        "detail": {"kind": "call", "handler": "aws", "tool": "aws.call", "args": "ec2:DescribeInstances", "args_kept": False,
                   "outcome": "ok", "ms": 212, "integration": "aws-prod"}}
    assert by_minute[_ts(2)]["detail"] == {
        "kind": "call", "handler": "github-mcp", "tool": "github-mcp.create_issue", "args": "", "args_kept": False,
        "outcome": "ok", "ms": 840, "integration": "github"}

    def ended(minute: int) -> tuple:
        row = by_minute[_ts(minute)]
        detail = row["detail"]
        return row["action"], detail["tool"], detail.get("outcome"), detail.get("error") or detail.get("reason")

    assert ended(3) == ("access_allow", "atlassian.searchJiraIssuesUsingJql", "error", "The tool returned an error")
    # A connection with no target on the gateway is named as its own lane would be.
    assert ended(4) == ("access_deny", "notes-mcp.search", None, "Refused by the room's rules")
    assert ended(5) == ("access_deny", "aws.call", None, "Refused by the service")
    assert [ended(m)[2:] for m in (6, 7, 8)] == [
        ("error", "The call was not valid"), ("error", "Could not be completed"), ("error", "The service was busy")]
    # An ending the room has no words for is still a call that did not go well, said in the service's word.
    assert ended(9) == ("access_allow", "aws.call", "error", "paused")
    assert "kind" not in by_minute[_ts(4)]["detail"] and by_minute[_ts(6)]["detail"]["integration"] is None

    # The window and the cut are the caller's.
    assert [r["ts"] for r in admin.audit(persona="fred", since=_ts(8) - 1, limit=500)] == [_ts(9), _ts(8)]
    assert [r["ts"] for r in admin.audit(persona="fred", since=_ts(0), limit=2)] == [_ts(9), _ts(8)]
    assert admin.audit(persona="sage", since=_ts(0), limit=500) == []

    assert AgentGatewayAdmin(GatewayFile(kubectl, "agentgateway")).audit(persona="fred") == []
    assert AgentGatewayAdmin(GatewayFile(kubectl, "agentgateway")).last_call(persona="fred", since=_ts(0)) is None
    assert admin.last_call(persona="fred", since=_ts(0)) == _ts(9)
    bab.error = "the permission service is unreachable: ConnectError"
    with pytest.raises(ClientError, match="permission service is unreachable"):
        admin.audit(persona="fred", since=_ts(0), limit=500)
    with pytest.raises(ClientError, match="permission service is unreachable"):
        admin.last_call(persona="fred", since=_ts(0))


def test_two_gateways_answer_one_list_of_what_an_agent_did_and_one_last_call():
    """Contract with the agent's page for a room that names two gateways: the
    first gateway's audit rows and the calls the permission service recorded
    are one list, newest first, cut to what was asked for. One side that does
    not answer leaves the other's rows; with no row to show, its refusal is
    raised so the page can say what is missing. The last call is the newer of
    the two sides', asked of the permission service as one question and never
    by reading its events; a call older than the window is none; and a side
    that cannot say is not read as "no call" unless the other saw one."""
    older = [
        {"ts": _ts(4), "action": "access_allow", "persona": "fred", "detail": {"kind": "call", "tool": "scratchpad.put", "outcome": "ok"}},
        {"ts": _ts(2), "action": "access_deny", "persona": "fred", "detail": {"tool": "github.read_file", "required_scope": "github:read"}},
        {"ts": _ts(1), "action": "grant", "persona": "fred", "detail": {}},
    ]
    bab, first = FakeBab(), _Audited(older)
    pair = GatewayPair(first, _recording(bab), is_server=lambda spec: True)
    assert pair.audit(persona="fred", since=_ts(0), limit=500) == older, "an older permission service: the first gateway's rows"
    assert pair.last_call(persona="fred", since=_ts(0)) == _ts(4)

    _called(bab, 3, via="tools", toolset="aws", integration="aws-prod", tool="call", operation="s3:ListBuckets", outcome="ok", ms=8)
    _called(bab, 5, via="proxy", integration="github", tool="get_file_contents", outcome="ok", ms=30)
    merged = pair.audit(persona="fred", since=_ts(0), limit=500)
    assert [(r["ts"], r["detail"].get("tool")) for r in merged] == [
        (_ts(5), "github-mcp.get_file_contents"), (_ts(4), "scratchpad.put"), (_ts(3), "aws.call"),
        (_ts(2), "github.read_file"), (_ts(1), None)]
    assert [r["ts"] for r in pair.audit(persona="fred", since=_ts(0), limit=2)] == [_ts(5), _ts(4)]

    bab.events = lambda *a, **k: pytest.fail("the last call is asked for alone, not read from the events")
    assert pair.last_call(persona="fred", since=_ts(0)) == _ts(5) and bab.last_call_asks[-1] == "fred"
    first.rows = [*older, {"ts": _ts(9), "action": "access_deny", "persona": "fred", "detail": {}}]
    assert pair.last_call(persona="fred", since=_ts(0)) == _ts(9)
    assert pair.last_call(persona="fred", since=_ts(10)) is None
    del bab.events

    first.fail = "gateway admin plane unreachable: ConnectError"
    assert [r["ts"] for r in pair.audit(persona="fred", since=_ts(0), limit=500)] == [_ts(5), _ts(3)]
    assert pair.last_call(persona="fred", since=_ts(0)) == _ts(5)
    first.fail, bab.error = "", "the permission service is unreachable: ConnectError"
    assert pair.audit(persona="fred", since=_ts(0), limit=500) == first.rows[-1:] + older
    assert pair.last_call(persona="fred", since=_ts(0)) == _ts(9)
    first.rows = older[2:]
    assert pair.audit(persona="fred", since=_ts(0), limit=500) == older[2:], "any row from the other side stands"
    with pytest.raises(ClientError, match="permission service is unreachable"):
        pair.last_call(persona="fred", since=_ts(0))
    first.rows = []
    with pytest.raises(ClientError, match="permission service is unreachable"):
        pair.audit(persona="fred", since=_ts(0), limit=500)
    first.fail = "gateway admin plane unreachable: ConnectError"
    with pytest.raises(ClientError, match="gateway admin plane unreachable"):
        pair.audit(persona="fred", since=_ts(0), limit=500)
