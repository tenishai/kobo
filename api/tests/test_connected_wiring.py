"""An agent that runs its team's own code gets what an agent the room builds
gets (2026-11-13): storage that outlives a restart at connect, a gateway
identity when the room has a gateway, and a room that follows its own merged
pull requests through instead of leaving a team's build red."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from kobo_api import agent_env, connected_wiring
from kobo_api.clients import Clients
from kobo_api.kinds import KIND_CONNECTED, RUN_MODE_HTTP
from kobo_api.models import Agent, AgentStatus
from kobo_api.provisioner import Ctx
from kobo_api.steps import (
    CONNECTED_WIRE_BRANCH,
    ConnectedWireStep,
    OnboardStep,
    StepWaiting,
)
from tests.fakes import (
    FakeBab,
    FakeCabal,
    FakeGitHub,
    FakeGojira,
    FakeKubectl,
    FakeModelsGateway,
)

NAME = "clio"
REPO = "example-org/team-chatbot"
PR_URL = "https://github.com/example-org/team-chatbot/pull/4"
GATEWAY = {
    "cabal_url": "http://switchboard.internal",
    "agent_endpoint_template": "http://agent-{name}.internal",
    "liminal_url": "http://gateway.internal/mcp",
    "models_gateway_url": "http://models.internal/",
}


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    import kobo_api.steps as steps_module

    monkeypatch.setattr(steps_module, "_sleep", lambda seconds: None)


@pytest.fixture
def gateway_config(config, monkeypatch):
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    return config.model_copy(update=GATEWAY)


def _room(session_factory, config, *, github=None, status=AgentStatus.PROVISIONING, bab=None):
    session = session_factory()
    agent = Agent(name=NAME, persona="connected", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                  kind=KIND_CONNECTED, run_mode=RUN_MODE_HTTP, secret_names=[], repo_full_name=REPO,
                  gojira_app_id=1, status=status, created_by="owner@example.com")
    session.add(agent)
    session.commit()
    gojira = FakeGojira(activate_after=1)
    gojira.create_app(name=NAME, repo_full_name=REPO, cluster=config.gojira_cluster, namespace=NAME)
    clients = Clients(github=github if github is not None else FakeGitHub(pr_url=PR_URL), gojira=gojira, cloud=None,
                      agent=None, kubectl=FakeKubectl(), cabal=FakeCabal(), models_gateway=FakeModelsGateway())
    clients.bab = bab
    workdir = config.workdir / NAME
    workdir.mkdir(parents=True, exist_ok=True)
    ctx = Ctx(agent=agent, session=session, config=config, clients=clients, workdir=workdir)
    app = SimpleNamespace(state=SimpleNamespace(clients=clients, config=config, session_factory=session_factory))
    return SimpleNamespace(session=session, agent=agent, clients=clients, github=clients.github, gojira=gojira, ctx=ctx, app=app)


def _proposed(github) -> dict:
    return yaml.safe_load(github.pushed_file("gojira.yaml"))


def test_connect_gives_a_connected_agent_storage_a_pass_and_a_models_key(session_factory, gateway_config):
    """Wire shape: the request a connect opens mounts a volume, names the two Secrets and the
    three addresses, and both Secrets exist before the request does."""
    room = _room(session_factory, gateway_config)

    ConnectedWireStep().run(room.ctx)

    data = _proposed(room.github)
    assert data["data_mount"] == {"pvc": f"agent-{NAME}-data", "path": "/data", "fs_group": 10001}
    assert data["secrets_from"] == [f"{NAME}-cabal", f"{NAME}-models"]
    assert {k: v for k, v in data["env"].items() if k.startswith("KOBO_")} == {
        "KOBO_DATA_DIR": "/data",
        "KOBO_SWITCHBOARD_URL": "http://switchboard.internal",
        "KOBO_GATEWAY_URL": "http://gateway.internal/mcp",
        "KOBO_MODELS_URL": "http://models.internal/v1",
    }
    claim = yaml.safe_load(room.github.pushed_file("k8s/base/kobo-storage.yaml"))
    assert (claim["kind"], claim["metadata"]) == ("PersistentVolumeClaim", {"name": f"agent-{NAME}-data", "namespace": NAME})
    assert "kobo-storage.yaml" in yaml.safe_load(room.github.pushed_file("k8s/base/kustomization.yaml"))["resources"]
    assert room.clients.cabal.mint_colleague_calls == [NAME]
    assert set(room.clients.kubectl.secrets) == {(NAME, f"{NAME}-cabal"), (NAME, f"{NAME}-models")}
    body = room.github.open_pr_calls[0]["body"]
    assert "KOBO_DATA_DIR" in body and "KOBO_GATEWAY_URL" in body and "KOBO_MODELS_URL" in body


def test_a_repository_with_no_deploy_files_is_asked_for_one_pull_request(session_factory, gateway_config):
    """Contract (2026-11-14): connecting a repository used to ask its team twice, once for the
    deploy service's setup request and once for the room's wiring. The room now hands the
    deploy service its wiring as a seed for that first request, and hands the repository
    over so the deploy service merges it (2026-11-16). When that merge is refused, both
    Secrets the request names are delivered while it waits, and a delivery that
    fails leaves the agent waiting, not failed; and once it is merged the wiring step finds
    the repository already reads the way it would write it, opens nothing, and takes back
    nothing the agent holds."""
    config = gateway_config.model_copy(update={"slack_relay": True})
    room = _room(session_factory, config)
    room.agent.gojira_app_id, room.agent.secret_names = None, ["team-keys"]
    room.session.commit()
    gojira = room.clients.gojira = FakeGojira(
        status_sequence=["awaiting_pr", "awaiting_pr", "active"], setup_pr_url=PR_URL)

    room.clients.kubectl._secret_read_error = "the cluster did not answer"
    with pytest.raises(StepWaiting):
        OnboardStep().run(room.ctx)
    assert room.clients.kubectl.secrets == {} and room.clients.cabal.mint_colleague_calls == []

    room.clients.kubectl._secret_read_error = None
    with pytest.raises(StepWaiting):
        OnboardStep().run(room.ctx)

    asked = gojira.create_app_calls[-1]
    seed = asked["seed"]
    assert (asked["auto_merge_setup_pr"], asked["handed_over"]) == (True, True)
    assert seed["needs"] == {
        "service_account": f"agent-{NAME}",
        "env": {
            "KOBO_DATA_DIR": "/data",
            "KOBO_SWITCHBOARD_URL": "http://switchboard.internal",
            "KOBO_GATEWAY_URL": "http://gateway.internal/mcp",
            "KOBO_MODELS_URL": "http://models.internal/v1",
        },
        "secrets_from": ["team-keys", f"{NAME}-cabal", f"{NAME}-models"],
        "data_mount": {"pvc": f"agent-{NAME}-data", "path": "/data", "fs_group": 10001},
        "secrets_from_optional": [f"{NAME}-slack"],
    }
    kinds = {name: yaml.safe_load(text)["kind"] for name, text in seed["base_files"].items()}
    assert kinds == {"serviceaccount.yaml": "ServiceAccount", "kobo-storage.yaml": "PersistentVolumeClaim"}
    assert "KOBO_GATEWAY_URL" in seed["note"] and "secrets_from_optional" in seed["note"] and len(seed["note"]) < 4000
    assert set(room.clients.kubectl.secrets) == {(NAME, f"{NAME}-cabal"), (NAME, f"{NAME}-models")}

    # The repository as the deploy service's setup request leaves it, merged.
    room.clients.github = merged = FakeGitHub(pr_url=PR_URL, extra_clone_files={
        "gojira.yaml": yaml.safe_dump({"name": NAME, "class": "agent", **seed["needs"]}, sort_keys=False),
        "k8s/base/kustomization.yaml": "resources:\n  - deployment.yaml\n  # kept\n  - serviceaccount.yaml\n  - kobo-storage.yaml\n",
        **{f"k8s/base/{name}": text for name, text in seed["base_files"].items()},
    })

    assert "active" in ConnectedWireStep().run(room.ctx)

    assert merged.open_pr_calls == [] and merged.pushes == []
    assert room.clients.cabal.mint_colleague_calls == [NAME]
    assert len(room.clients.models_gateway.keys[f"agent:{NAME}"]) == 1

    # A Secret that cannot be read is not taken for a missing one.
    room.clients.kubectl._secret_read_error = "the cluster did not answer"
    with pytest.raises(RuntimeError, match="the deploy service did not answer"):
        ConnectedWireStep().run(room.ctx)
    assert room.clients.cabal.mint_colleague_calls == [NAME]


def test_connect_lets_an_agent_read_a_slack_app_it_does_not_have_yet(session_factory, gateway_config):
    """Wire shape (2026-11-14): in a room that makes Slack apps, the one request a connect
    opens also names the app's Secret, as one the agent starts without. Making the app
    later is then a delivery and a restart, with no second request. The catch-up offer
    does not ask for it: an agent wired before is asked when its owner makes an app."""
    room = _room(session_factory, gateway_config.model_copy(update={"slack_relay": True}))

    ConnectedWireStep().run(room.ctx)

    data = _proposed(room.github)
    assert data["secrets_from_optional"] == [f"{NAME}-slack"]
    assert data["secrets_from"] == [f"{NAME}-cabal", f"{NAME}-models"]
    assert "secrets_from_optional" in room.github.open_pr_calls[0]["body"]
    assert (NAME, f"{NAME}-slack") not in room.clients.kubectl.secrets
    without = {key: value for key, value in data.items() if key != "secrets_from_optional"}
    connected_wiring.add_room_wiring(without, room.agent, room.ctx.config)
    assert "secrets_from_optional" not in without


def test_a_room_with_no_gateway_wires_storage_and_nothing_of_the_gateway(session_factory, config):
    """Gate: the gateway is an add-on. A room without one mints nothing and names no Secret
    that would never arrive (a pod waits forever on a Secret that does not exist)."""
    room = _room(session_factory, config)

    ConnectedWireStep().run(room.ctx)

    data = _proposed(room.github)
    assert data["data_mount"]["pvc"] == f"agent-{NAME}-data" and data["env"]["KOBO_DATA_DIR"] == "/data"
    assert "secrets_from" not in data
    assert not [k for k in data["env"] if k in ("KOBO_SWITCHBOARD_URL", "KOBO_GATEWAY_URL", "KOBO_MODELS_URL")]
    assert room.clients.cabal.mint_colleague_calls == [] and room.clients.kubectl.secrets == {}


def test_storage_a_team_already_declared_is_kept(session_factory, config):
    """Data integrity: a team's own mount is theirs. The room adds no second claim and does
    not point its variable at a path it did not make."""
    tree = {
        "gojira.yaml": f"app: {NAME}\nclass: agent\ndata_mount: {{pvc: ours, path: /var/ours}}\n",
        "k8s/base/kustomization.yaml": "resources:\n  - deployment.yaml\n",
    }
    room = _room(session_factory, config, github=FakeGitHub(pr_url=PR_URL, clone_tree=tree))

    ConnectedWireStep().run(room.ctx)

    data = _proposed(room.github)
    assert data["data_mount"] == {"pvc": "ours", "path": "/var/ours"}
    assert "KOBO_DATA_DIR" not in data.get("env", {})
    assert "kobo-storage.yaml" not in yaml.safe_load(room.github.pushed_file("k8s/base/kustomization.yaml"))["resources"]


def test_a_retry_that_finds_its_request_open_does_not_take_the_pass_back(session_factory, gateway_config):
    """Gate: minting revokes the pass before it. A Retry on a request a team has not merged
    yet must not do that to an agent that is already running on the first one."""
    room = _room(session_factory, gateway_config, github=FakeGitHub(pr_url=PR_URL, merge_pr_results=[False]))

    for _ in range(2):
        with pytest.raises(RuntimeError, match="Merge this pull request"):
            ConnectedWireStep().run(room.ctx)

    assert len(room.github.open_pr_calls) == 1
    assert room.clients.cabal.mint_colleague_calls == [NAME]
    assert len([c for c in room.clients.models_gateway.calls if c.startswith("mint_key:")]) == 1


SAMPLE = (
    "app: clio\nclass: agent\nenvironments:\n  - name: dev\n    cluster: example-cluster\n"
    "    namespace: clio\nservice_account: agent-clio\n"
)
# What the deploy platform's own build prints for SAMPLE (its one-liner, run 2026-11-13).
SAMPLE_FINGERPRINT = "c1461ef7ec5790de3060cac1fc7c16bf517dcbfce214dbe1f3cc77ba1ee48e51"


def _workflow(stamp: str) -> str:
    return f"name: ci\nenv:\n  IMAGE: example\n  GOJIRA_CONTRACT: {stamp}\njobs: {{}}\n"


def test_the_fingerprint_is_the_one_the_teams_build_computes():
    """Wire shape: the room and the build must agree on what "changed" means, or the room
    asks for a regeneration nobody needs, or never asks for one a red build is waiting on."""
    assert agent_env.contract_fingerprint(SAMPLE) == SAMPLE_FINGERPRINT
    reordered = "service_account: agent-clio   # ours\n" + SAMPLE.replace("service_account: agent-clio\n", "")
    assert agent_env.contract_fingerprint(reordered) == SAMPLE_FINGERPRINT


def test_a_merged_request_is_followed_through_once_per_version_of_the_file():
    """Gate (found 2026-11-13): a team merges the room's request and their build refuses to
    deploy until the platform regenerates. The room asks, once; it asks again only when the
    file changes again, and never when the two agree or one could not be read."""
    gojira = FakeGojira()
    gojira.create_app(name=NAME, repo_full_name=REPO, cluster="example-cluster", namespace=NAME)
    asked: dict[str, str] = {}
    follow = lambda files: connected_wiring.follow_through(
        FakeGitHub(repo_files=files), gojira, repo=REPO, gojira_app_id=1, asked=asked)
    workflow = ".github/workflows/gojira-ci.yaml"

    assert follow({"gojira.yaml": SAMPLE, workflow: _workflow(SAMPLE_FINGERPRINT)}) is False
    assert follow({"gojira.yaml": SAMPLE}) is False
    merged = SAMPLE + "secrets_from: [clio-env]\n"
    assert follow({"gojira.yaml": merged, workflow: _workflow(SAMPLE_FINGERPRINT)}) is True
    assert follow({"gojira.yaml": merged, workflow: _workflow(SAMPLE_FINGERPRINT)}) is False
    assert gojira.reprovision_calls == [1]
    assert follow({"gojira.yaml": merged + "env: {A: b}\n", workflow: _workflow(SAMPLE_FINGERPRINT)}) is True
    assert gojira.reprovision_calls == [1, 1]
    # Every ask is a hand-over: the platform merges what it regenerates.
    assert gojira.handed_over_calls == [1, 1]


def _holding(agent: str = NAME) -> FakeBab:
    bab = FakeBab(integrations=[])
    bab._integrations.append({"integration": "fleet-audit", "vendor": "aws", "ceiling": ["aws_cloudtrail_read"],
                              "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"})
    bab._grants[1] = {"id": 1, "agent": agent, "integration": "fleet-audit", "permission": "aws_cloudtrail_read",
                      "state": "active"}
    return bab


def test_an_agent_connected_earlier_is_offered_the_wiring_when_it_first_holds_a_permission(session_factory, gateway_config):
    """Gate: an agent connected before this holds a permission it cannot use. The pass adds
    the wiring once, as a request the room merges (connecting handed the repository's deploy
    files over, 2026-11-16), with the pass delivered first; an agent holding nothing is left
    alone. A merge GitHub refuses leaves the request open and is not asked for every pass."""
    idle = _room(session_factory, gateway_config, status=AgentStatus.READY, bab=FakeBab(integrations=[]))
    connected_wiring.keep(idle.app)
    assert idle.github.open_pr_calls == [] and idle.clients.cabal.mint_colleague_calls == []
    idle.session.delete(idle.agent)
    idle.session.commit()

    room = _room(session_factory, gateway_config, status=AgentStatus.READY, bab=_holding())
    connected_wiring.keep(room.app)
    connected_wiring.keep(room.app)

    assert [(c["repo"], c["branch"]) for c in room.github.open_pr_calls] == [(REPO, CONNECTED_WIRE_BRANCH)]
    assert room.github.merge_pr_calls == [(REPO, PR_URL)]
    assert room.github.find_pr(REPO, branch=CONNECTED_WIRE_BRANCH) is None
    assert f"{NAME}-cabal" in _proposed(room.github)["secrets_from"]
    assert room.clients.cabal.mint_colleague_calls == [NAME]
    with session_factory() as session:
        agent = session.query(Agent).filter_by(name=NAME).one()
        assert agent.pass_minted_at is not None
        session.delete(agent)
        session.commit()

    protected = FakeGitHub(pr_url=PR_URL, merge_pr_results=[False])
    held = _room(session_factory, gateway_config, github=protected, status=AgentStatus.READY, bab=_holding())
    connected_wiring.keep(held.app)
    connected_wiring.keep(held.app)

    assert len(protected.open_pr_calls) == 1 and protected.merge_pr_calls == [(REPO, PR_URL)]
    assert protected.find_pr(REPO, branch=CONNECTED_WIRE_BRANCH) == PR_URL


def test_a_request_somebody_else_added_to_is_never_merged_by_the_room():
    """Gate (2026-11-16): the room merges what it opened and only that. A request found open
    whose branch carries a person's commit, or a file the room does not write, is somebody's
    work: it is left open with its link. One still only the room's is merged."""
    from kobo_api.agent_env import COMMITTED, PULL_REQUEST, merge_ours
    from kobo_api.clients import BranchComparison

    branch = "kobo/env"
    theirs = FakeGitHub(
        open_prs={f"{REPO}#{branch}": PR_URL},
        comparisons={branch: BranchComparison(found=True, files=("gojira.yaml", "src/main.py"), authors=("someone@example.com",))},
    )
    left = merge_ours(theirs, REPO, PR_URL, branch=branch)
    assert (left.how, left.pull_request, theirs.merge_pr_calls) == (PULL_REQUEST, PR_URL, [])

    ours = FakeGitHub(open_prs={f"{REPO}#{branch}": PR_URL}, existing_branches={f"{REPO}#{branch}"})
    merged = merge_ours(ours, REPO, PR_URL, branch=branch)
    assert (merged.how, merged.pull_request, ours.merge_pr_calls) == (COMMITTED, None, [(REPO, PR_URL)])


def test_the_access_tab_is_told_where_the_wiring_stands(session_factory, gateway_config, config):
    """Wire shape: owed until a request is open, waiting while it is, wired once the default
    branch carries the pass and both addresses; and nothing at all in a room with no gateway."""
    room = _room(session_factory, gateway_config)
    wired = yaml.safe_dump({"app": NAME, "secrets_from": [f"{NAME}-cabal"], "env": {
        "KOBO_SWITCHBOARD_URL": "http://switchboard.internal", "KOBO_GATEWAY_URL": "http://gateway.internal/mcp"}})

    state = lambda github, cfg=gateway_config: connected_wiring.state(github, room.agent, cfg)
    assert state(FakeGitHub(repo_files={"gojira.yaml": SAMPLE})) == {"state": "owed", "pull_request": None}
    waiting = FakeGitHub(repo_files={"gojira.yaml": SAMPLE}, open_prs={f"{REPO}#{CONNECTED_WIRE_BRANCH}": PR_URL})
    assert state(waiting) == {"state": "waiting", "pull_request": PR_URL}
    assert state(FakeGitHub(repo_files={"gojira.yaml": wired})) == {"state": "wired", "pull_request": None}
    assert state(FakeGitHub(repo_files={"gojira.yaml": SAMPLE}), config) is None


TOOLS = "http://tools.internal/mcp"
TOKEN_FILE = "/var/run/secrets/tool-gateway/token"
TOKEN_MOUNT = {"audience": "agentgateway", "path": "/var/run/secrets/tool-gateway"}


def test_a_room_with_the_tool_gateway_gives_its_address_and_the_agents_own_token_file(session_factory, gateway_config):
    """Wire shape: in a room that names the tool gateway, the request a connect opens asks
    for the agent's own token as a file and names the gateway and the file. The address of
    the gateway the room had first is written only while the room names that one too; the
    pass and the switchboard stay either way. The permission service is told which agents
    run their own code."""
    from kobo_api.bab import topology_agent

    both = _room(session_factory, gateway_config.model_copy(update={"agentgateway_url": TOOLS}))
    ConnectedWireStep().run(both.ctx)
    data = _proposed(both.github)
    assert data["token_mounts"] == [TOKEN_MOUNT]
    assert {k: v for k, v in data["env"].items() if k.startswith("KOBO_") and "MODELS" not in k} == {
        "KOBO_DATA_DIR": "/data",
        "KOBO_TOOLS_URL": TOOLS,
        "KOBO_TOOLS_TOKEN_FILE": TOKEN_FILE,
        "KOBO_SWITCHBOARD_URL": "http://switchboard.internal",
        "KOBO_GATEWAY_URL": "http://gateway.internal/mcp",
    }
    body = both.github.open_pr_calls[0]["body"]
    assert "KOBO_TOOLS_URL" in body and "KOBO_TOOLS_TOKEN_FILE" in body and "KOBO_GATEWAY_URL" in body
    assert topology_agent(both.agent)["own_code"] is True
    assert topology_agent(SimpleNamespace(name="built", group_name=None, kind="agent"))["own_code"] is False
    both.session.delete(both.agent)
    both.session.commit()

    alone = _room(session_factory, gateway_config.model_copy(update={"agentgateway_url": TOOLS, "liminal_url": ""}))
    ConnectedWireStep().run(alone.ctx)
    data = _proposed(alone.github)
    assert data["token_mounts"] == [TOKEN_MOUNT] and f"{NAME}-cabal" in data["secrets_from"]
    assert "KOBO_GATEWAY_URL" not in data["env"] and data["env"]["KOBO_SWITCHBOARD_URL"] == "http://switchboard.internal"
    assert "KOBO_GATEWAY_URL" not in alone.github.open_pr_calls[0]["body"]


def test_an_agent_wired_before_the_tool_gateway_is_offered_it_and_keeps_its_pass(session_factory, gateway_config):
    """Gate: an agent wired for the gateway the room had first is owed the tool gateway once
    the room names it. The offer adds the token file and the two names to what the file has,
    and the pass the agent already holds is not replaced: nothing a running agent uses is
    taken back by a request that only adds."""
    config = gateway_config.model_copy(update={"agentgateway_url": TOOLS})
    before = yaml.safe_dump({
        "app": NAME, "class": "agent", "service_account": f"agent-{NAME}",
        "data_mount": {"pvc": f"agent-{NAME}-data", "path": "/data", "fs_group": 10001},
        "secrets_from": [f"{NAME}-cabal", f"{NAME}-models"],
        "env": {"KOBO_DATA_DIR": "/data", "KOBO_SWITCHBOARD_URL": "http://switchboard.internal",
                "KOBO_GATEWAY_URL": "http://gateway.internal/mcp", "KOBO_MODELS_URL": "http://models.internal/v1",
                "TEAM_SETTING": "kept"},
    })
    github = FakeGitHub(pr_url=PR_URL, repo_files={"gojira.yaml": before}, clone_tree={
        "gojira.yaml": before, "k8s/base/kustomization.yaml": "resources: [kobo-storage.yaml]\n"})
    room = _room(session_factory, config, github=github, status=AgentStatus.READY, bab=_holding())
    room.clients.kubectl.secrets[(NAME, f"{NAME}-cabal")] = {"CABAL_COLLEAGUE_TOKEN": "held"}
    room.clients.kubectl.secrets[(NAME, f"{NAME}-models")] = {"MODELS_GATEWAY_KEY": "held"}
    assert connected_wiring.state(github, room.agent, config) == {"state": "owed", "pull_request": None}
    assert connected_wiring.state(github, room.agent, gateway_config) == {"state": "wired", "pull_request": None}

    connected_wiring.keep(room.app)

    data = _proposed(github)
    assert data["token_mounts"] == [TOKEN_MOUNT]
    assert (data["env"]["KOBO_TOOLS_URL"], data["env"]["KOBO_TOOLS_TOKEN_FILE"]) == (TOOLS, TOKEN_FILE)
    assert data["env"]["KOBO_GATEWAY_URL"] == "http://gateway.internal/mcp" and data["env"]["TEAM_SETTING"] == "kept"
    assert github.merge_pr_calls == [(REPO, PR_URL)]
    assert room.clients.cabal.mint_colleague_calls == []
    assert room.clients.kubectl.secrets[(NAME, f"{NAME}-cabal")] == {"CABAL_COLLEAGUE_TOKEN": "held"}
    assert connected_wiring.identity_wired(data, NAME, config)


def test_a_room_that_no_longer_names_its_first_gateway_takes_its_address_back(session_factory, gateway_config):
    """Gate: the address of the gateway the room had first is a line the room wrote into a
    connected agent's file. Once the room names only the tool gateway, that address leads
    nowhere, and the room takes the one line back as a pull request it merges: everything
    else in the file, a team's own settings included, stays. A room that still names the
    first gateway proposes nothing, and a second pass has nothing left to do."""
    wired = {
        "app": NAME, "class": "agent", "service_account": f"agent-{NAME}",
        "data_mount": {"pvc": f"agent-{NAME}-data", "path": "/data", "fs_group": 10001},
        "secrets_from": [f"{NAME}-cabal", f"{NAME}-models"],
        "token_mounts": [TOKEN_MOUNT],
        "env": {"KOBO_DATA_DIR": "/data", "KOBO_SWITCHBOARD_URL": "http://switchboard.internal",
                "KOBO_GATEWAY_URL": "http://gateway.internal/mcp", "KOBO_MODELS_URL": "http://models.internal/v1",
                "KOBO_TOOLS_URL": TOOLS, "KOBO_TOOLS_TOKEN_FILE": TOKEN_FILE, "TEAM_SETTING": "kept"},
    }
    before = yaml.safe_dump(wired)

    def room_with(config):
        github = FakeGitHub(pr_url=PR_URL, repo_files={"gojira.yaml": before}, clone_tree={"gojira.yaml": before})
        return _room(session_factory, config, github=github, status=AgentStatus.READY), github

    both = gateway_config.model_copy(update={"agentgateway_url": TOOLS})
    room, github = room_with(both)
    connected_wiring.keep(room.app)
    assert github.open_pr_calls == []
    room.session.delete(room.agent)
    room.session.commit()

    only_tools = both.model_copy(update={"liminal_url": ""})
    room, github = room_with(only_tools)
    connected_wiring.keep(room.app)

    data = _proposed(github)
    assert "KOBO_GATEWAY_URL" not in data["env"]
    assert {k: v for k, v in wired["env"].items() if k != "KOBO_GATEWAY_URL"} == data["env"]
    assert {k: v for k, v in data.items() if k != "env"} == {k: v for k, v in wired.items() if k != "env"}
    assert github.open_pr_calls[0]["branch"] == connected_wiring.LET_GO_BRANCH
    assert github.merge_pr_calls == [(REPO, PR_URL)]
    assert connected_wiring.identity_wired(data, NAME, only_tools)

    connected_wiring.keep(room.app)
    assert len(github.open_pr_calls) == 1


def test_the_example_reads_the_tool_gateway_token_from_its_file_each_time(tmp_path, monkeypatch):
    """Wire shape: the file a team copies sends what the token file holds now, so a token the
    room's platform renewed is the one the next connection carries; an empty file is an error."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "docs" / "examples" / "gateway_token.py"
    spec = importlib.util.spec_from_file_location("tools_token_example", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    held = tmp_path / "token"
    held.write_text("first\n")
    monkeypatch.setenv("KOBO_TOOLS_TOKEN_FILE", str(held))

    token = module.ToolsToken()
    assert token.headers() == {"Authorization": "Bearer first"}
    held.write_text("renewed\n")
    assert token.headers() == {"Authorization": "Bearer renewed"}
    held.write_text("")
    with pytest.raises(RuntimeError):
        token.get()


def test_the_example_client_trades_the_pass_and_keeps_the_token_fresh(monkeypatch):
    """Wire shape: the file a team copies sends the pass to the switchboard only, as a bearer
    on a bodiless POST to /auth/liminal-token, reuses the token until a minute before it runs
    out, and trades again after `forget` (a 401) or when the expiry cannot be read."""
    import importlib.util
    import io
    import json
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "docs" / "examples" / "gateway_token.py"
    spec = importlib.util.spec_from_file_location("gateway_token_example", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    seen = []
    answers = [
        {"access_token": "short-1", "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat()},
        {"access_token": "short-2", "expires_at": "not a time"},
        {"access_token": "short-3", "expires_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat()},
        {"access_token": "short-4", "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat()},
    ]

    def urlopen(request, timeout):
        seen.append((request.full_url, request.get_method(), request.get_header("Authorization"), request.data))
        return io.BytesIO(json.dumps(answers[len(seen) - 1]).encode())

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("KOBO_SWITCHBOARD_URL", "http://switchboard.internal/")
    monkeypatch.setenv("CABAL_COLLEAGUE_TOKEN", "the-pass")

    token = module.GatewayToken()
    assert token.headers() == {"Authorization": "Bearer short-1"} and token.get() == "short-1"
    assert seen == [("http://switchboard.internal/auth/liminal-token", "POST", "Bearer the-pass", None)]
    token.forget()
    assert token.get() == "short-2"  # after a 401
    assert token.get() == "short-3"  # an unreadable expiry is already past
    assert token.get() == "short-4"  # thirty seconds left is inside the minute of slack
    assert token.get() == "short-4" and len(seen) == 4

    monkeypatch.delenv("CABAL_COLLEAGUE_TOKEN")
    token.forget()
    with pytest.raises(RuntimeError, match="wiring has not reached"):
        token.get()
