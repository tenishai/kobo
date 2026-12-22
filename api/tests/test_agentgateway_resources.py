"""agentgateway on Kubernetes as the room's tool gateway
(`kobo_api.agentgateway_resources`): the contract with the objects the room
writes beside a Gateway it does not own, and with a room that still names the
gateway it had (`kobo_api.gateway_pair`). Gate: which agent may call which
tool, and the room touching nothing that is not its own."""

import json

import pytest
import yaml

from kobo_api import admin_integrations as ai
from kobo_api import admin_store, gateway_lane
from kobo_api.agentgateway_admin import AgentGatewayAdmin, render, subject
from kobo_api.agentgateway_resources import (
    AGENT_LABEL,
    BACKENDS,
    NAME,
    OWNED,
    POLICIES,
    GatewayResources,
)
from kobo_api.clients import ClientError
from kobo_api.config import Config, MCPConfig
from kobo_api.gateway_pair import GatewayPair
from kobo_api.liminal_admin import GatewayGrant, TargetNotFound
from kobo_api.models import AdminIntegration
from tests.fakes import FakeBab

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
        self.handlers: list[dict] = []

    def cards(self):
        return list(self.handlers)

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


def _owed(row: AdminIntegration) -> dict[str, dict]:
    """The targets a connection puts on the gateway, by name, as the room builds them."""
    return {ai.gateway_target_name(row): ai.live_target_spec(row), **ai.extra_live_targets(row)}


ATLASSIAN = _row("atlassian", auth=ai.BASIC_AUTH, url="https://mcp.atlassian.com/v2/mcp", identity={"email": "bot@example.com"})
ATLASSIAN_BY_KEY = _row("atlassian", auth="token", url="https://mcp.atlassian.com/v2/mcp")
GITHUB = _row("github", auth=ai.GITHUB_AUTH)


def _rules(cluster: _Cluster, agent: str) -> list[str]:
    return cluster.objects[(POLICIES, f"{NAME}-agent-{agent}")]["spec"]["backend"]["mcp"]["authorization"]["policy"]["matchExpressions"]


def _opens(cluster: _Cluster, agent: str, target: str, tool: str) -> bool:
    """Whether the rules written for `agent` let it call `tool` of `target`, read off the rule's own words."""
    who = f'jwt.sub == "{subject(agent)}" && mcp.tool.target == "{target}"'
    only, all_but = f"{who} && mcp.tool.name in ", f"{who} && !(mcp.tool.name in "
    for rule in _rules(cluster, agent):
        if rule == who:
            return True
        if rule.startswith(only):
            return tool in json.loads(rule.removeprefix(only))
        if rule.startswith(all_but):
            return tool not in json.loads(rule.removeprefix(all_but).removesuffix(")"))
    return False


def test_a_room_with_two_gateways_moves_every_server_the_permission_service_carries():
    """Gate (authorization) across a move: a room that names both gateways
    serves from agentgateway every MCP server the permission service carries:
    one an admin connected by its address, and Datadog's, GitHub's two,
    Amplitude's and Atlassian's own. Each is reached at the service's address
    for its connection, GitHub's write target on a lane of its own. Nothing
    moves until every agent can reach agentgateway. From then a server the
    first gateway still holds reads as missing, so the pass that fills gaps
    moves it, and it then comes off the first gateway (served twice, every
    tool would be offered twice). A target only the first gateway holds the
    credential for stays. A target of an agent's grant counts as held when
    agentgateway holds it and a scope when both gateways do, so the heal pass
    writes the half that is missing, and what the room did not put on the
    first gateway's grant is kept."""
    carried = {
        **_owed(_row("notes", auth=ai.MCP_SERVER_AUTH, url="https://notes.example/mcp", tools={"read": ["search"]})),
        **_owed(_row("datadog", auth=ai.DATADOG_AUTH, url=ai.datadog_mcp_address())),
        **_owed(GITHUB), **_owed(_row("amplitude", auth=ai.AMPLITUDE_AUTH)), **_owed(ATLASSIAN),
    }
    stays = _owed(_row("tracker", auth="token", url="https://tracker.example/mcp"))
    assert sorted(carried) == ["amplitude-mcp", "atlassian", "datadog-mcp", "github-mcp", "github-mcp-write", "notes-mcp"]
    assert all(ai.carried_target(spec) for spec in carried.values()) and not ai.carried_target(stays["tracker"])
    # Atlassian by a service account's key is carried as the pair is: the service keeps either.
    assert ai.carried_target(ai.target_spec(ATLASSIAN_BY_KEY)) and "auth_scheme" not in ai.target_spec(ATLASSIAN_BY_KEY)

    first, cluster = _FirstGateway(), _Cluster()
    first.targets = {**carried, **stays}
    everything = sorted(first.targets)
    whole = GatewayGrant(issuer="room", persona="fred",
                         scopes=("atlassian:jira-write", "atlassian:read", "notes:read", "theirs:own"),
                         allowed_handlers=("atlassian", "jira-write", "notes-mcp"))
    first.grants["fred"] = whole
    agents = {"moved": False}
    pair = GatewayPair(first, _admin(cluster), is_server=ai.carried_target, ready=lambda: agents["moved"])

    # An agent is still on its way to agentgateway: every server stays where every agent reaches it.
    assert [t["name"] for t in pair.list_targets()] == everything
    pair.put_target("notes-mcp", carried["notes-mcp"])
    assert "notes-mcp" in first.targets and (BACKENDS, NAME) not in cluster.objects

    agents["moved"] = True
    assert [t["name"] for t in pair.list_targets()] == ["tracker"]
    for name, spec in {**carried, **stays}.items():
        pair.put_target(name, spec)
    assert sorted(first.targets) == ["tracker"]
    served = cluster.objects[(BACKENDS, NAME)]["spec"]["mcp"]["targets"]
    assert [(t["name"], t["static"]["path"]) for t in served] == [
        ("amplitude-mcp", "/mcp/amplitude"), ("atlassian", "/mcp/atlassian"), ("datadog-mcp", "/mcp/datadog"),
        ("github-mcp", "/mcp/github"), ("github-mcp-write", "/mcp/github/write"), ("notes-mcp", "/mcp/notes")]
    assert {t["static"]["host"] for t in served} == {"bab.bab.svc.cluster.local"}
    assert [t["name"] for t in pair.list_targets()] == everything

    # agentgateway holds nothing for fred yet: the grant reads short of everything that moved.
    assert pair.list_grants() == [GatewayGrant(issuer="room", persona="fred", scopes=("theirs:own",),
                                               allowed_handlers=("jira-write",))]
    pair.grant(whole)
    assert pair.list_grants() == [whole] and first.grants["fred"] == whole
    assert _opens(cluster, "fred", "notes-mcp", "search") and _opens(cluster, "fred", "atlassian", "editJiraIssue")
    assert not _opens(cluster, "fred", "github-mcp", "get_file_contents")

    # The scope that opens Atlassian's server also opens the first gateway's own Jira tools:
    # lost there, it reads as not held, and the heal pass writes both again.
    first.grants["fred"] = GatewayGrant(issuer="room", persona="fred", scopes=("atlassian:read", "notes:read", "theirs:own"),
                                        allowed_handlers=whole.allowed_handlers)
    assert "atlassian:jira-write" not in pair.list_grants()[0].scopes
    pair.grant(whole)
    assert pair.list_grants() == [whole]

    # Taken away while the first gateway cannot answer: agentgateway still lets go, and the room is told.
    first.refuse = "gateway admin plane unreachable: ConnectError"
    with pytest.raises(ClientError, match="unreachable"):
        pair.revoke("room", "fred")
    assert (POLICIES, f"{NAME}-agent-fred") not in cluster.objects


def test_an_agent_is_offered_a_vendors_tool_only_when_it_holds_the_scope_the_tool_sits_behind():
    """Gate (authorization): the rules say of a target what the room's first
    gateway says. A tool the target names sits behind that scope; every other
    tool, one the vendor adds later included, behind the target's own.
    Atlassian's target and GitHub's write target, as the room builds them,
    name their writing tools. So an agent holding only the scope to read is
    refused each writing tool by name and keeps the rest; one holding a
    writing scope as well is let at the tools behind it and at no other
    writing tool; one holding a writing scope alone gets the tools behind it
    and nothing else; and a tool behind the scope no permission earns is open
    to nobody."""
    cluster = _Cluster()
    admin = _admin(cluster)
    for name, spec in {**_owed(ATLASSIAN), **_owed(GITHUB)}.items():
        admin.put_target(name, spec)
    for agent, scopes, target in (
        ("reader", ("atlassian:read",), "atlassian"),
        ("editor", ("atlassian:jira-write", "atlassian:read"), "atlassian"),
        ("fields", ("atlassian:jira-write",), "atlassian"),
        ("reviewer", ("github:review",), "github-mcp-write"),
        ("author", ("github:review", "github:write"), "github-mcp-write"),
    ):
        admin.grant(GatewayGrant(issuer="room", persona=agent, scopes=scopes, allowed_handlers=(target,)))

    def rule(agent: str, target: str, tools: str) -> list[str]:
        return [f'jwt.sub == "{subject(agent)}" && mcp.tool.target == "{target}" && {tools}']

    assert _rules(cluster, "reader") == rule("reader", "atlassian", (
        '!(mcp.tool.name in ["addGraphContext", "addOrEditJiraIssueComment", "addTeamworkGraphContext", '
        '"createConfluenceContent", "createJiraIssue", "editJiraIssue", "executeDestructive", "executeWrite", '
        '"transitionJiraIssue", "updateConfluenceContent"])'))
    assert _rules(cluster, "editor") == rule("editor", "atlassian", (
        '!(mcp.tool.name in ["addGraphContext", "addOrEditJiraIssueComment", "addTeamworkGraphContext", '
        '"createConfluenceContent", "createJiraIssue", "executeDestructive", "executeWrite", "updateConfluenceContent"])'))
    assert _rules(cluster, "fields") == rule("fields", "atlassian", 'mcp.tool.name in ["editJiraIssue", "transitionJiraIssue"]')
    assert _rules(cluster, "reviewer") == rule("reviewer", "github-mcp-write", (
        '!(mcp.tool.name in ["add_comment_to_pending_review", "add_issue_comment", "add_reply_to_pull_request_comment", '
        '"create_branch", "create_or_update_file", "create_pull_request", "create_repository", "delete_file", '
        '"fork_repository", "issue_write", "merge_pull_request", "pull_request_review_write", "push_files", '
        '"request_copilot_review", "sub_issue_write", "update_issue_comment", "update_pull_request", '
        '"update_pull_request_branch"])'))

    writing = {"atlassian": set(ai.ATLASSIAN_WRITE_TOOLS), "github-mcp-write": set(ai.GITHUB_WRITE_TOOL_SCOPES)}
    never = {t for t in ai.ATLASSIAN_NEVER_TOOLS} | {t for t, s in ai.GITHUB_WRITE_TOOL_SCOPES.items() if s == ai.GITHUB_NEVER_SCOPE}
    opened = {
        (agent, target): {tool for tool in [*writing[target], "search", "a_tool_added_later"] if _opens(cluster, agent, target, tool)}
        for agent, target in (("reader", "atlassian"), ("editor", "atlassian"), ("fields", "atlassian"),
                              ("reviewer", "github-mcp-write"), ("author", "github-mcp-write"))
    }
    rest = {"search", "a_tool_added_later"}
    assert opened[("reader", "atlassian")] == rest and opened[("reviewer", "github-mcp-write")] == rest
    assert opened[("editor", "atlassian")] == rest | set(ai.ATLASSIAN_JIRA_WRITE_TOOLS)
    assert opened[("fields", "atlassian")] == set(ai.ATLASSIAN_JIRA_WRITE_TOOLS)
    assert opened[("author", "github-mcp-write")] == rest | {
        "create_branch", "create_or_update_file", "push_files", "update_pull_request", "update_pull_request_branch"}
    assert not any(tools & never for tools in opened.values())
    # A grant opens nothing on a target it was not given, whatever scopes it holds.
    assert not _opens(cluster, "editor", "github-mcp-write", "search") and not _opens(cluster, "author", "atlassian", "search")


def test_the_permission_service_signs_a_server_only_where_the_second_gateway_serves_it(tmp_path, monkeypatch):
    """Gate (authorization) across a move: a call goes through the permission
    service only on its way through the second gateway, so that is the only
    place the service can sign it. A room with the first gateway alone, or
    with no permission service, is told nothing. While the agents are on
    their way the servers are on the first gateway, the room sends no sign
    rules, and every target is built as such a room builds it. Once they
    move the room sends the rules, and the targets stay as they were until
    the service is known to hold them. Then GitHub's write target and
    Atlassian's open the tools the service signs, at the level that earns
    each. A server that has moved stays moved while an agent made later is
    on its way; one connected in that time waits on the first gateway like
    any other. A room that names agentgateway alone serves every target
    there."""
    import dataclasses

    first, cluster = _FirstGateway(), _Cluster()
    agents = {"moved": False}
    pair = GatewayPair(first, _admin(cluster), is_server=ai.carried_target, ready=lambda: agents["moved"])
    config = Config(workdir=tmp_path / "work", bab_url=CARRIER, github_org="example-org",
                    mcp=MCPConfig(issuer_base_url="https://room.example.com/"))
    assert ai.signing_for(config, first) is None
    assert ai.signing_for(config.model_copy(update={"bab_url": ""}), pair) is None
    alone = ai.signing_for(config, _admin(_Cluster()))
    assert alone is not None and alone.carries("github-mcp-write") and alone.confirmed() == {}

    def owed() -> dict[str, dict]:
        return {**_owed(GITHUB), **_owed(ATLASSIAN)}

    plain = owed()
    held: dict[str, dict] = {}
    signing = dataclasses.replace(ai.signing_for(config, pair), confirmed=lambda: held)
    assert (signing.github_org, signing.room_url) == ("example-org", "https://room.example.com")
    monkeypatch.setattr(ai, "_signing", signing)

    for name, spec in owed().items():
        pair.put_target(name, spec)
    assert first.targets == plain and (BACKENDS, NAME) not in cluster.objects
    assert ai.sign_rules(GITHUB) is None and ai.sign_rules(ATLASSIAN) is None

    agents["moved"] = True
    for name, spec in owed().items():
        pair.put_target(name, spec)
    assert first.targets == {} and ai.sign_rules(GITHUB) and ai.sign_rules(ATLASSIAN)
    # A connection made with a service account's key is sent the same rules as one made with a pair.
    assert ai.sign_rules(ATLASSIAN_BY_KEY) == ai.sign_rules(ATLASSIAN)
    served = {t["name"]: t["spec"] for t in pair.list_targets()}
    assert sorted(served) == ["atlassian", "github-mcp", "github-mcp-write"]
    assert {name: spec["tool_scopes"] for name, spec in served.items() if "tool_scopes" in spec} == {
        name: spec["tool_scopes"] for name, spec in plain.items() if "tool_scopes" in spec}
    assert not ai.signs_writes(GITHUB) and not ai.signs_writes(ATLASSIAN)

    # The service is known to hold the rules: the same puts now open the signed tools.
    held.update({row.id: ai.sign_rules(row) for row in (GITHUB, ATLASSIAN)})
    for name, spec in owed().items():
        pair.put_target(name, spec)
    served = {t["name"]: t["spec"] for t in pair.list_targets()}
    assert served["github-mcp"]["required_scope"] == plain["github-mcp"]["required_scope"]
    assert ai.signs_writes(ATLASSIAN_BY_KEY)
    assert ai.target_spec(ATLASSIAN_BY_KEY)["tool_scopes"] == served["atlassian"]["tool_scopes"]
    for agent, scopes, target in (
        ("reader", ("atlassian:read",), "atlassian"),
        ("editor", ("atlassian:jira-write", "atlassian:read"), "atlassian"),
        ("reviewer", ("github:review",), "github-mcp-write"),
        ("author", ("github:review", "github:write"), "github-mcp-write"),
    ):
        pair.grant(GatewayGrant(issuer="room", persona=agent, scopes=scopes, allowed_handlers=(target,)))
    signed = {"atlassian": {"createJiraIssue", "addOrEditJiraIssueComment"},
              "github-mcp-write": {"add_issue_comment", "pull_request_review_write", "create_pull_request"}}
    opened = {
        (agent, target): {tool for tool in plain[target]["tool_scopes"] if _opens(cluster, agent, target, tool)}
        for agent, target in (("reader", "atlassian"), ("editor", "atlassian"),
                              ("reviewer", "github-mcp-write"), ("author", "github-mcp-write"))
    }
    assert opened[("reader", "atlassian")] == set()
    assert opened[("editor", "atlassian")] == set(ai.ATLASSIAN_JIRA_WRITE_TOOLS) | signed["atlassian"]
    assert opened[("reviewer", "github-mcp-write")] == {"add_issue_comment", "pull_request_review_write"}
    assert opened[("author", "github-mcp-write")] == signed["github-mcp-write"] | {
        "create_branch", "create_or_update_file", "push_files", "update_pull_request", "update_pull_request_branch"}

    agents["moved"] = False
    assert ai.signs_writes(GITHUB) and ai.signs_writes(ATLASSIAN)
    for name, spec in owed().items():
        pair.put_target(name, spec)
    assert first.targets == {} and {t["name"]: t["spec"] for t in pair.list_targets()} == served
    notes = _owed(_row("notes", auth=ai.MCP_SERVER_AUTH, url="https://notes.example/mcp", tools={"read": ["search"]}))
    pair.put_target("notes-mcp", notes["notes-mcp"])
    assert sorted(first.targets) == ["notes-mcp"]


def _card(name: str, scope: str, tools: list[dict]) -> dict:
    return {"name": name, "card": {"handler": name, "required_scope": scope, "labels": {"vendor": name}, "tools": tools}}


AWS_TOOLS = [{"name": "whoami", "permissions": ["*"], "risk": "low"},
             {"name": "call", "permissions": ["aws_inventory_read"], "risk": "low"}]
# The first gateway's handlers, and the permission service's card for the tools it serves itself.
HANDLERS = [_card("aws", "aws:read", AWS_TOOLS), _card("gcp", "gcp:read", [{"name": "call", "permissions": ["*"], "risk": "low"}])]
SERVED_AWS = {**_card("aws", "aws:read", [{**tool, "description": "as the service words it"} for tool in AWS_TOOLS]),
              "path": "/tools/aws"}
AWS_LANE = gateway_lane.Lane(scopes=("aws:read",), handlers=("aws",), allow=("aws.*",))
NOTHING_DONE = {"put": 0, "present": 0, "failed": 0, "rules": 0, "removed": 0}


class _Room:
    """A room whose agent fred holds a read permission on an AWS connection:
    its gateway client, its permission service, and the passes the worker runs."""

    def __init__(self, session, admin, *, connected: bool = True):
        self.session, self.liminal_admin, self.bab = session, admin, FakeBab()
        self.bab._grants[1] = {"id": 1, "agent": "fred", "integration": "aws-prod", "permission": "aws_inventory_read",
                               "state": "active"}
        row = admin_store.put_integration(session, vendor="aws", name="Production", base_access="read",
                                          spec={"auth": "aws_role"}, credential_ref=None, actor="ops@example.com")
        if connected:
            admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail="live")
        session.commit()

    def lanes(self) -> gateway_lane.Lanes:
        return gateway_lane.current(self.session, self, refresh=True)

    def beat(self) -> tuple[dict[str, int], list[str]]:
        """One pass of the worker: the targets, then every grant."""
        counts = ai.reconcile_targets(self.session, self)
        return counts, gateway_lane.heal(self, self.bab, ["fred"], "room@kobo", lanes=self.lanes())


def _fred(scopes=("aws:read",), handlers=("aws",)) -> GatewayGrant:
    return GatewayGrant(issuer="cabal-core", persona="fred", scopes=scopes, allowed_handlers=handlers)


def _signing(tmp_path, monkeypatch, admin) -> None:
    monkeypatch.setattr(ai, "_signing", ai.signing_for(Config(workdir=tmp_path / "work", bab_url=CARRIER), admin))


def test_a_room_whose_permission_service_serves_no_tools_keeps_its_cards_lanes_targets_and_grants(
        session_factory, tmp_path, monkeypatch):
    """Gate (authorization): tools the permission service serves itself change
    nothing where there are none to serve. A room on the first gateway alone
    reads that gateway's cards, puts no target and writes its grant there,
    whatever the service lists. A room that names both gateways, in front of
    a service that lists no tool cards, answers the first gateway's cards
    without asking the service, puts and removes nothing, and writes each
    grant whole to both."""
    first = _FirstGateway()
    first.handlers = HANDLERS
    with session_factory() as session:
        room = _Room(session, first)
        room.bab.own_tools = [SERVED_AWS]
        _signing(tmp_path, monkeypatch, first)
        assert room.beat() == (NOTHING_DONE, ["fred"]) and room.beat() == (NOTHING_DONE, [])
        assert room.lanes().lane_for("aws", "aws_inventory_read") == AWS_LANE
        assert first.targets == {} and first.grants == {"fred": _fred()}

    first, cluster, asked = _FirstGateway(), _Cluster(), []
    first.handlers = HANDLERS
    servers = AgentGatewayAdmin(GatewayResources(cluster, "room-gateway", gateway="shared/main", carrier=CARRIER),
                                cards=lambda: asked.append("cards") or [])
    pair = GatewayPair(first, servers, is_server=ai.carried_target)
    with session_factory() as session:
        session.query(AdminIntegration).delete()
        room = _Room(session, pair)
        _signing(tmp_path, monkeypatch, pair)
        assert room.beat() == (NOTHING_DONE, ["fred"]) and room.beat() == (NOTHING_DONE, [])
        assert pair.cards() == HANDLERS and asked == []
        assert room.lanes().lane_for("aws", "aws_inventory_read") == AWS_LANE
        assert pair.list_targets() == [] and (BACKENDS, NAME) not in cluster.objects
        assert first.grants == {"fred": _fred()} and servers.list_grants() == pair.list_grants() == [_fred()]


def test_tools_the_permission_service_serves_are_reached_on_agentgateway_under_the_names_they_had(
        session_factory, tmp_path, monkeypatch):
    """Gate (authorization) across a move: the permission service starts to
    serve the `aws` tools itself. With an AWS connection applied, the pass
    puts a target named `aws` on agentgateway, at the service's own address
    and the card's path, with the agent's token passed on. The agent's rule
    there names that target. The cards then answer one `aws` card, the
    service's, so the lane a permission earns keeps its scope, its handler
    name and its allow pattern, and what the room manages is the same: the
    agent's bundle is not written and the agent does not restart. The grant
    the first gateway holds lets go of the `aws` handler on that pass, so the
    tools are offered once, and the next pass finds nothing to do. A grant
    written later goes to the first gateway without the handler. When the
    service lists the card no more, the target goes and the first gateway's
    handler is granted again."""
    first, cluster = _FirstGateway(), _Cluster()
    first.handlers = HANDLERS
    with session_factory() as session:
        room = _Room(session, None)
        servers = AgentGatewayAdmin(GatewayResources(cluster, "room-gateway", gateway="shared/main", carrier=CARRIER),
                                    cards=lambda: room.bab.tool_cards("room@kobo"))
        room.liminal_admin = pair = GatewayPair(first, servers, is_server=ai.carried_target)
        _signing(tmp_path, monkeypatch, pair)
        assert room.beat() == (NOTHING_DONE, ["fred"])
        before = room.lanes()
        assert first.grants["fred"] == _fred() and (BACKENDS, NAME) not in cluster.objects

        room.bab.own_tools = [SERVED_AWS]
        assert room.beat() == ({**NOTHING_DONE, "put": 1}, [])
        assert cluster.objects[(BACKENDS, NAME)]["spec"]["mcp"]["targets"] == [{"name": "aws", "static": {
            "host": "bab.bab.svc.cluster.local", "port": 8080, "path": "/tools/aws", "protocol": "StreamableHTTP",
            "policies": {"auth": {"passthrough": {}}},
        }}]
        assert first.targets == {}
        assert _rules(cluster, "fred") == [f'jwt.sub == "{subject("fred")}" && mcp.tool.target == "aws"']

        after = room.lanes()
        assert [card["name"] for card in pair.cards()] == ["gcp", "aws"] and pair.cards()[1] == SERVED_AWS
        assert after.lane_for("aws", "aws_inventory_read") == before.lane_for("aws", "aws_inventory_read") == AWS_LANE
        # What a bundle's allow list is brought in step with: the patterns the agent earns and the
        # ones the room manages. Both are what they were, so there is nothing to write to the bundle.
        earned = [gateway_lane.desired_allow(gateway_lane.held_lanes(room.bab, "fred", "room@kobo", lanes=lanes))
                  for lanes in (before, after)]
        assert earned == [{"aws.*"}, {"aws.*"}]
        assert after.cards == before.cards and after.managed_allow == before.managed_allow
        assert (after.managed_scopes, after.managed_handlers) == (before.managed_scopes, before.managed_handlers)

        assert first.grants["fred"] == _fred(handlers=())
        assert servers.list_grants() == pair.list_grants() == [_fred()]
        assert room.beat() == ({**NOTHING_DONE, "present": 1}, [])
        # A grant written from here on goes to the first gateway without the handler, and one
        # that something else set back there is put right on the next pass.
        pair.grant(_fred(scopes=("aws:read", "theirs:own"), handlers=("aws", "scratchpad")))
        assert first.grants["fred"] == _fred(scopes=("aws:read", "theirs:own"), handlers=("scratchpad",))
        first.grants["fred"] = _fred(scopes=("aws:read", "theirs:own"), handlers=("aws", "scratchpad"))
        assert room.beat() == ({**NOTHING_DONE, "present": 1}, [])
        assert first.grants["fred"] == _fred(scopes=("aws:read", "theirs:own"), handlers=("scratchpad",))
        assert pair.list_grants() == [_fred(scopes=("aws:read", "theirs:own"), handlers=("aws", "scratchpad"))]

        room.bab.own_tools = []
        assert room.beat() == ({**NOTHING_DONE, "removed": 1}, ["fred"])
        assert pair.list_targets() == [] and pair.cards() == HANDLERS
        assert room.lanes().lane_for("aws", "aws_inventory_read") == AWS_LANE
        assert first.grants["fred"] == _fred(scopes=("aws:read", "theirs:own"), handlers=("aws", "scratchpad"))
        assert room.beat() == (NOTHING_DONE, [])


def test_a_target_for_the_services_own_tools_waits_for_a_connection_and_for_the_agents(
        session_factory, tmp_path, monkeypatch):
    """Gate (authorization): the target is owed only while a connection of
    the card's vendor is applied, and only once the agents reach agentgateway.
    Until both, the first gateway's handler is the one granted, and a put of
    such a target is never sent to the first gateway."""
    first, cluster, agents = _FirstGateway(), _Cluster(), {"moved": True}
    first.handlers = HANDLERS
    with session_factory() as session:
        room = _Room(session, None, connected=False)
        room.bab.own_tools = [SERVED_AWS]
        servers = AgentGatewayAdmin(GatewayResources(cluster, "room-gateway", gateway="shared/main", carrier=CARRIER),
                                    cards=lambda: room.bab.tool_cards("room@kobo"))
        room.liminal_admin = pair = GatewayPair(first, servers, is_server=ai.carried_target, ready=lambda: agents["moved"])
        _signing(tmp_path, monkeypatch, pair)
        assert room.beat() == (NOTHING_DONE, ["fred"])
        assert pair.list_targets() == [] and first.grants["fred"] == _fred()

        admin_store.set_integration_state(session, "aws", state=admin_store.STATE_APPLIED, detail="live")
        session.commit()
        agents["moved"] = False
        assert room.beat() == (NOTHING_DONE, [])
        with pytest.raises(ClientError, match="wait until the agents reach"):
            pair.put_target("aws", ai.service_target_spec(SERVED_AWS))
        assert pair.list_targets() == [] and first.targets == {} and first.grants["fred"] == _fred()

        agents["moved"] = True
        assert room.beat() == ({**NOTHING_DONE, "put": 1}, [])
        assert [t["name"] for t in pair.list_targets()] == ["aws"] and first.grants["fred"] == _fred(handlers=())


def test_a_tool_with_a_scope_of_its_own_sits_behind_it_on_the_services_target(tmp_path, monkeypatch):
    """Gate (authorization): the target is built from the card alone. Every
    tool sits behind the card's scope, except one that names its own, which
    the target names too, so an agent holding only the card's scope is
    refused that tool by name. A card that names no path under the service's
    address makes no target."""
    cluster = _Cluster()
    admin = _admin(cluster)
    _signing(tmp_path, monkeypatch, admin)
    card = {**_card("aws", "aws:read", [*AWS_TOOLS, {"name": "run", "permissions": ["aws_run"], "risk": "write",
                                                     "required_scope": "aws:write"},
                                        {"name": "list", "permissions": ["*"], "risk": "low", "required_scope": "aws:read"}]),
            "path": "/tools/aws"}
    spec = ai.service_target_spec(card)
    assert spec == {"url": f"{CARRIER}/tools/aws", "service_path": "/tools/aws", "required_scope": "aws:read",
                    "tool_scopes": {"run": "aws:write"}}
    assert ai.carried_target(spec) and ai.service_carries("aws", spec)
    assert ai.service_target_spec({**card, "path": "tools/aws"}) is None and ai.service_target_spec({**card, "path": None}) is None

    admin.put_target("aws", spec)
    assert admin.list_targets() == [{"name": "aws", "status": "live", "spec": spec}]
    # The gateway that runs from one file is given the same address and the same passthrough.
    assert yaml.safe_load(render({"targets": {"aws": spec}}, carrier=CARRIER))["mcp"]["targets"] == [
        {"name": "aws", "mcp": {"host": f"{CARRIER}/tools/aws"}, "policies": {"backendAuth": {"passthrough": {}}}}]
    admin.grant(GatewayGrant(issuer="room", persona="reader", scopes=("aws:read",), allowed_handlers=("aws",)))
    admin.grant(GatewayGrant(issuer="room", persona="runner", scopes=("aws:read", "aws:write"), allowed_handlers=("aws",)))
    assert _opens(cluster, "reader", "aws", "whoami") and not _opens(cluster, "reader", "aws", "run")
    assert _opens(cluster, "runner", "aws", "run")
    with pytest.raises(ClientError, match="names no path"):
        admin.put_target("aws", {**spec, "service_path": "tools/aws"})
