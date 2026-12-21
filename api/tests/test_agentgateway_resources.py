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
from kobo_api.config import Config, MCPConfig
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


def _owed(row: AdminIntegration) -> dict[str, dict]:
    """The targets a connection puts on the gateway, by name, as the room builds them."""
    return {ai.gateway_target_name(row): ai.live_target_spec(row), **ai.extra_live_targets(row)}


ATLASSIAN = _row("atlassian", auth=ai.BASIC_AUTH, url="https://mcp.atlassian.com/v2/mcp", identity={"email": "bot@example.com"})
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
    # Atlassian by a service account's key is a credential the permission service does not keep.
    assert not ai.carried_target(ai.target_spec(_row("atlassian", auth="token", url="https://mcp.atlassian.com/v2/mcp")))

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
