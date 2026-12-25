"""An agent with no repository (issue #655): `delivery_backend: gojira`.

A room with no GitHub organization composes the bundle, publishes it to the
bundle registry and hands the deploy platform the agent's settings as a
contract; the platform copies the runtime image, makes the pod's identity and
applies the render. Destroy deletes the platform's app. The pieces here are
the steps, the contract, the client calls, the teardown, the create route
and the organization-settings check for a room on its own file.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from kobo_api import delivery
from kobo_api import steps as steps_module
from kobo_api.clients import ClientError, Clients, GojiraConflict, HttpxGojiraClient
from kobo_api.config import Config
from kobo_api.destroy import CONTRACT_DESTROY_STEPS, destroy_steps_for, run_destroy
from kobo_api.kinds import (
    KIND_COMPOSED,
    KIND_CONTRACT,
    KIND_DIRECTORY,
    kind_for_backend,
    writes_after_birth,
)
from kobo_api.main import (
    FILES_OF_A_CONTRACT_AGENT,
    OWN_SETTINGS_FILE,
    SETTINGS_OF_A_CONTRACT_AGENT,
    _org_config_check,
    create_app,
    keep_agent_files,
)
from kobo_api.models import Agent, AgentStatus
from kobo_api.org import load_org_config
from kobo_api.provisioner import CONTRACT_PIPELINE, STEP_LABELS, Ctx, pipeline_for
from kobo_api.roles import ROLE_API
from kobo_api.room_repos import RoomAwareGitHub, repo_name
from kobo_api.steps import (
    ComposeBundleStep,
    ContractStep,
    ContractWireStep,
    DirectoryStep,
    agent_contract,
    contract_base_files,
)
from tests.fakes import FakeCabal, FakeCloud, FakeGitHub, FakeGojira, FakeKubectl

REGISTRY = "us-central1-docker.pkg.dev/proj/apps"
RUNTIME = "ghcr.io/tenishai/daedalus-runtime:v0.15.0"
NAME = "clio"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(steps_module, "_sleep", lambda seconds: None)


@pytest.fixture
def cfg(config) -> Config:
    return config.model_copy(update={
        "delivery_backend": "gojira", "bundle_registry": REGISTRY, "runtime_image": RUNTIME, "gojira_cluster": "trial",
    })


class Publisher:
    def __init__(self):
        self.pushed: list[tuple[str, dict[str, str]]] = []
        self.tagged: list[tuple[str, str]] = []

    def push(self, directory: Path, reference: str) -> str:
        files = {p.relative_to(directory).as_posix(): p.read_text() for p in directory.rglob("*") if p.is_file()}
        self.pushed.append((reference, files))
        return "sha256:" + "b" * 64

    def tag(self, reference: str, tag: str) -> None:
        self.tagged.append((reference, tag))


@pytest.fixture
def publisher():
    pub = Publisher()
    delivery.configure(delivery.Delivery(
        kubectl=FakeKubectl(), publisher=pub, registry=REGISTRY, runtime_image=RUNTIME, replica_bucket="",
    ))
    yield pub
    delivery.configure(None)


def _agent(session_factory, **more):
    session = session_factory()
    agent = Agent(name=NAME, persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                  kind=KIND_CONTRACT, **more)
    session.add(agent)
    session.commit()
    return session, agent


def _ctx(session, agent, cfg, **clients) -> Ctx:
    workdir = cfg.workdir / agent.name
    workdir.mkdir(parents=True, exist_ok=True)
    defaults = {"github": FakeGitHub(), "gojira": FakeGojira(), "cloud": None, "agent": None, "kubectl": FakeKubectl()}
    return Ctx(agent=agent, session=session, config=cfg, clients=Clients(**{**defaults, **clients}), workdir=workdir)


# --- the shape --------------------------------------------------------------------


def test_the_backend_needs_a_registry(tmp_path):
    base = {"workdir": tmp_path, "skills_bucket": "s", "personas_bucket": "p"}
    with pytest.raises(ValueError, match="bundle_registry"):
        Config(**base, delivery_backend="gojira")
    assert Config(**base, delivery_backend="gojira", bundle_registry=REGISTRY).delivery_backend == "gojira"
    assert (kind_for_backend("gojira"), kind_for_backend("directory"), kind_for_backend("deployed")) == (
        KIND_CONTRACT, KIND_DIRECTORY, KIND_COMPOSED)


def test_a_contract_agent_runs_its_own_pipeline_and_teardown(session_factory):
    _, agent = _agent(session_factory)
    assert pipeline_for(agent) is CONTRACT_PIPELINE
    assert [s.name for s in CONTRACT_PIPELINE] == ["compose", "avatar", "onboard", "wire", "directory", "hello"]
    assert all(s.name in STEP_LABELS for s in CONTRACT_PIPELINE)
    assert destroy_steps_for(agent) == CONTRACT_DESTROY_STEPS
    assert not {"destroy-repo", "destroy-access", "destroy-files"} & set(CONTRACT_DESTROY_STEPS)
    assert "destroy-platform" in CONTRACT_DESTROY_STEPS
    assert writes_after_birth(agent)  # into the repository the room keeps (#685)


def test_the_contract_says_what_the_platform_needs(session_factory, cfg):
    _, agent = _agent(session_factory)
    data = yaml.safe_load(agent_contract(agent, cfg))
    assert data["app"] == NAME and data["class"] == "agent"
    assert data["image"] == RUNTIME
    assert data["bundle_image"] == f"{REGISTRY}/{NAME}-bundle:current"
    assert data["env"]["AGENT_NAME"] == NAME
    assert data["env"]["VERTEXAI_PROJECT"] == cfg.vertex_project and "VERTEXAI_LOCATION" in data["env"]
    assert data["identity"] == {"gcp_roles": ["roles/aiplatform.user"]}  # the platform makes the identity
    assert "service_account" not in data  # and names the pod's account itself
    assert data["data_mount"] == {"pvc": f"agent-{NAME}-techne", "path": "/techne", "fs_group": 10001}
    assert data["secrets_from_optional"] == [f"{NAME}-slack", f"{NAME}-env"]
    assert "secrets_from" not in data
    assert f"agent-{NAME}-techne" in contract_base_files(agent)["pvc.yaml"]

    wired = yaml.safe_load(agent_contract(agent, cfg, secrets_from=[f"{NAME}-cabal"]))
    assert wired["secrets_from"] == [f"{NAME}-cabal"]


def test_through_the_model_gateway_the_contract_asks_for_no_role(session_factory, cfg):
    _, agent = _agent(session_factory)
    data = yaml.safe_load(agent_contract(agent, cfg.model_copy(update={"models_gateway_url": "http://gateway"})))
    assert "identity" not in data
    assert not {"VERTEXAI_PROJECT", "VERTEXAI_LOCATION"} & set(data["env"])


# --- compose and publish -----------------------------------------------------------


def test_compose_publishes_the_bundle_under_the_agents_pointer(session_factory, cfg, fake_storage, publisher):
    session, agent = _agent(session_factory)
    ctx = _ctx(session, agent, cfg, storage=fake_storage)

    detail = ComposeBundleStep().run(ctx)

    assert detail == f"published {REGISTRY}/{NAME}-bundle:current"
    ((reference, files),) = publisher.pushed
    repo, tag = reference.rsplit(":", 1)
    assert repo == f"{REGISTRY}/{NAME}-bundle" and len(tag) == 12 and int(tag, 16) >= 0
    assert {"agent.yaml", "persona.md", "agent-card.json"} <= set(files)
    assert publisher.tagged == [(reference, "current")]
    assert agent.built_runtime_image == RUNTIME
    assert agent.repo_full_name is None
    assert (ctx.workdir / "compose" / "bundle" / "agent.yaml").exists()


def test_the_same_files_publish_to_the_same_tag(session_factory, cfg, fake_storage, publisher):
    session, agent = _agent(session_factory)
    ctx = _ctx(session, agent, cfg, storage=fake_storage)
    ComposeBundleStep().run(ctx)
    ComposeBundleStep().run(ctx)
    assert publisher.pushed[0][0] == publisher.pushed[1][0]


def test_without_a_registry_configured_the_compose_refuses(session_factory, cfg, fake_storage):
    delivery.configure(None)
    session, agent = _agent(session_factory)
    with pytest.raises(ClientError, match="no bundle registry"):
        ComposeBundleStep().run(_ctx(session, agent, cfg, storage=fake_storage))


# --- the platform gets the contract ---------------------------------------------------


def test_onboard_sends_the_contract_and_waits_for_the_agent_to_run(session_factory, cfg):
    session, agent = _agent(session_factory)
    gojira = FakeGojira(activate_after=2)

    detail = ContractStep().run(_ctx(session, agent, cfg, gojira=gojira))

    assert detail == "gojira app 1 active"
    (call,) = gojira.contract_calls
    assert (call["cluster"], call["namespace"]) == ("trial", NAME)
    assert list(call["base_files"]) == ["pvc.yaml"]
    assert yaml.safe_load(call["contract"])["app"] == NAME
    assert gojira.create_app_calls == []  # never the repository path
    assert agent.gojira_app_id == 1


def test_onboard_adopts_only_the_platforms_app_of_this_name_with_no_repository(session_factory, cfg):
    session, agent = _agent(session_factory)
    gojira = FakeGojira()
    held = gojira.create_contract_app(name=NAME, contract="app: clio\n", base_files={}, cluster="trial", namespace=NAME)
    gojira._conflict_repos.add(NAME)

    assert ContractStep().run(_ctx(session, agent, cfg, gojira=gojira)) == f"gojira app {held} active"
    assert agent.gojira_app_id == held


def test_onboard_refuses_an_app_of_this_name_that_has_a_repository(session_factory, cfg):
    session, agent = _agent(session_factory)
    taken = FakeGojira(conflict_repos={NAME})
    taken.create_app(name=NAME, repo_full_name="acme/agent-clio", cluster="trial", namespace=NAME)

    with pytest.raises(RuntimeError, match="not the room's to adopt"):
        ContractStep().run(_ctx(session, agent, cfg, gojira=taken))
    assert agent.gojira_app_id is None


def test_onboard_sends_the_settings_again_to_an_app_that_failed(session_factory, cfg):
    session, agent = _agent(session_factory, gojira_app_id=1)
    gojira = FakeGojira(conflict_repos={NAME}, status_sequence=["failed", "provisioning", "active"])
    gojira.seed_app(1)

    assert ContractStep().run(_ctx(session, agent, cfg, gojira=gojira)) == "gojira app 1 active"
    assert [c["app_id"] for c in gojira.set_contract_calls] == [1]


# --- wiring -------------------------------------------------------------------------


def _with_cabal(cfg, monkeypatch) -> Config:
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    return cfg.model_copy(update={
        "cabal_url": "http://cabal.internal", "agent_endpoint_template": "http://{name}.{name}.svc.cluster.local",
    })


def test_wire_delivers_the_colleague_pass_then_names_it_in_the_contract(session_factory, cfg, monkeypatch):
    cfg = _with_cabal(cfg, monkeypatch)
    gojira, kubectl, cabal = FakeGojira(), FakeKubectl(), FakeCabal()
    session, agent = _agent(session_factory)
    agent.gojira_app_id = gojira.create_contract_app(
        name=NAME, contract=agent_contract(agent, cfg), base_files={}, cluster="trial", namespace=NAME)

    detail = ContractWireStep().run(_ctx(session, agent, cfg, gojira=gojira, kubectl=kubectl, cabal=cabal))

    assert detail == f"gojira app {agent.gojira_app_id} active"
    assert [(ns, name) for ns, name, _ in kubectl.secrets_applied] == [(NAME, f"{NAME}-cabal")]
    (call,) = gojira.set_contract_calls
    assert yaml.safe_load(call["contract"])["secrets_from"] == [f"{NAME}-cabal"]
    assert call["base_files"] is None  # the platform keeps the files it has


def test_the_wait_after_a_new_contract_is_on_the_new_run(session_factory, cfg, monkeypatch):
    """The platform provisions in the background and its row can still read
    the last run's `active` for a poll or two; the step waits those out
    before trusting an `active`, so it never reports the old run as the new."""
    cfg = _with_cabal(cfg, monkeypatch)
    gojira = FakeGojira(status_sequence=["active", "active", "provisioning", "active"])
    session, agent = _agent(session_factory)
    agent.gojira_app_id = gojira.create_contract_app(name=NAME, contract="x", base_files={}, cluster="trial", namespace=NAME)

    detail = ContractWireStep().run(_ctx(session, agent, cfg, gojira=gojira, kubectl=FakeKubectl(), cabal=FakeCabal()))

    assert detail == f"gojira app {agent.gojira_app_id} active"
    assert gojira.calls.count(f"app_status:{agent.gojira_app_id}") == 4


def test_wire_with_nothing_to_deliver_only_confirms_the_app(session_factory, cfg):
    gojira = FakeGojira()
    session, agent = _agent(session_factory)
    agent.gojira_app_id = gojira.create_contract_app(name=NAME, contract="x", base_files={}, cluster="trial", namespace=NAME)

    assert ContractWireStep().run(_ctx(session, agent, cfg, gojira=gojira)) == "nothing to wire; app active"
    assert gojira.set_contract_calls == []


# --- the directory ------------------------------------------------------------------


def test_the_directory_takes_the_card_the_running_agent_serves(session_factory, cfg, monkeypatch):
    cfg = _with_cabal(cfg, monkeypatch)
    cabal = FakeCabal()
    session, agent = _agent(session_factory)
    monkeypatch.setattr(steps_module, "served_card", lambda config, name: {"name": name, "skills": []})

    DirectoryStep().run(_ctx(session, agent, cfg, cabal=cabal))

    (call,) = cabal.graduate_calls
    assert call["name"] == NAME and call["card"] == {"name": NAME, "skills": []}
    assert call["endpoint"] == f"http://{NAME}.{NAME}.svc.cluster.local"


def test_the_directory_falls_back_to_the_composed_card_and_says_when_that_is_gone(session_factory, cfg, monkeypatch):
    cfg = _with_cabal(cfg, monkeypatch)
    cabal = FakeCabal()
    session, agent = _agent(session_factory)
    monkeypatch.setattr(steps_module, "served_card", lambda config, name: None)
    ctx = _ctx(session, agent, cfg, cabal=cabal)

    with pytest.raises(RuntimeError, match="retry from the compose step"):
        DirectoryStep().run(ctx)

    bundle = ctx.workdir / "compose" / "bundle"
    bundle.mkdir(parents=True)
    (bundle / "agent-card.json").write_text(json.dumps({"name": NAME, "description": "composed"}))
    DirectoryStep().run(ctx)
    assert cabal.graduate_calls[0]["card"]["description"] == "composed"


# --- teardown -------------------------------------------------------------------------


def test_destroy_deletes_the_platforms_app_and_forgets_the_row_and_the_kept_files(session_factory, cfg):
    session, agent = _agent(session_factory, status=AgentStatus.READY, gojira_app_id=7, repo_full_name=repo_name(NAME))
    agent_id = agent.id
    session.close()
    gojira = FakeGojira()
    clients = Clients(github=FakeGitHub(), gojira=gojira, cloud=FakeCloud(), agent=None, kubectl=None)
    kept = keep_agent_files(clients, cfg, session_factory)
    kept.create_from_dir(repo_name(NAME), _tree(cfg.workdir / "tree"), delivered=True)

    thread = run_destroy(session_factory, agent_id, clients, cfg)
    thread.join(timeout=5)

    assert gojira.delete_calls == [(7, True)]
    with session_factory() as s:
        assert s.get(Agent, agent_id) is None
    assert not kept.exists(repo_name(NAME))


# --- the create route and the room's own file -------------------------------------------


def test_create_makes_a_contract_agent(session_factory, cfg, fake_storage):
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=None, kubectl=FakeKubectl(),
                      storage=fake_storage)
    client = TestClient(create_app(session_factory, config=cfg, clients=clients, role=ROLE_API))

    response = client.post("/api/agents", json={"name": NAME, "persona": "helpful-generalist"})

    assert response.status_code == 201, response.text
    with session_factory() as s:
        row = s.query(Agent).filter_by(name=NAME).one()
    assert row.kind == KIND_CONTRACT and row.repo_full_name is None


def test_a_room_with_no_settings_repository_runs_wired_on_its_own_file(tmp_path):
    base = {"workdir": tmp_path, "skills_bucket": "s", "personas_bucket": "p", "org_repo": None}
    _, own = load_org_config(Config(**base, github_org=""), FakeGitHub())
    assert (own.wired, own.repo, own.error) == (True, None, None)
    assert _org_config_check(own) == {
        "id": "org-config", "label": "Organization settings", "ok": True, "detail": OWN_SETTINGS_FILE}

    # With a GitHub organization too, once its own file names its catalogs: an install
    # whose settings live where its installer wrote them needs no repository for them.
    _, kept = load_org_config(Config(**base, github_org="acme"), FakeGitHub())
    assert (kept.wired, kept.repo, kept.error) == (True, None, None)

    # An organization with neither a repository nor its catalogs is half set up, as before.
    for missing in ({"skills_bucket": ""}, {"personas_bucket": ""}):
        _, half = load_org_config(Config(**{**base, **missing}, github_org="acme"), FakeGitHub())
        assert (half.wired, half.error) == (False, "no org configured")


# --- the client -------------------------------------------------------------------------


def _client(handler):
    return HttpxGojiraClient("http://gojira.local", token="t", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_the_client_posts_a_contract_with_its_files_and_one_environment():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(method=request.method, url=str(request.url), json=json.loads(request.content))
        return httpx.Response(201, json={"id": 5, "status": "pending"})

    app_id = _client(handler).create_contract_app(
        name=NAME, contract="app: clio\n", base_files={"pvc.yaml": "kind: PVC"}, cluster="trial", namespace=NAME)

    assert app_id == 5
    assert (seen["method"], seen["url"]) == ("POST", "http://gojira.local/api/v1/apps")
    assert seen["json"] == {
        "name": NAME, "contract": "app: clio\n", "base_files": {"pvc.yaml": "kind: PVC"},
        "environments": [{"name": "dev", "cluster": "trial", "namespace": NAME}],
    }


def test_the_client_reads_a_409_as_a_conflict_and_puts_a_new_contract():
    def conflict(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": "name taken"})

    with pytest.raises(GojiraConflict):
        _client(conflict).create_contract_app(name=NAME, contract="x", base_files={}, cluster="t", namespace=NAME)

    seen = {}

    def put(request: httpx.Request) -> httpx.Response:
        seen.update(method=request.method, url=str(request.url), json=json.loads(request.content))
        return httpx.Response(202, json={"id": 3, "status": "provisioning"})

    _client(put).set_contract(3, contract="app: clio\n")
    assert (seen["method"], seen["url"], seen["json"]) == (
        "PUT", "http://gojira.local/api/v1/apps/3/contract", {"contract": "app: clio\n"})


def test_the_client_finds_the_apps_contract_row_not_a_repositorys():
    def apps(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"apps": [
            {"id": 1, "name": NAME, "repo_full_name": "acme/agent-clio"},
            {"id": 2, "name": NAME, "repo_full_name": None},
        ]})

    assert _client(apps).find_contract_app(name=NAME) == 2


# --- the agent's page: the panels that read its files ------------------------------------


def _tree(path: Path, persona: str = "Kind and brief.\n") -> Path:
    """A composed tree as the room keeps it: enough for the routes to read."""
    (path / "bundle").mkdir(parents=True)
    (path / "Dockerfile").write_text(f"FROM {RUNTIME}\n")   # the runtime only, as the composer writes it
    (path / "bundle" / "agent.yaml").write_text(f"name: {NAME}\n")
    (path / "bundle" / "persona.md").write_text(persona)
    return path


def _room(session_factory, cfg, publisher, kubectl, **clients_more):
    """A room on the contract backend with its kept repositories, and the
    delivery its pushes go through: the fake publisher and kubectl given."""
    clients = Clients(**{"github": FakeGitHub(), "gojira": FakeGojira(), "cloud": FakeCloud(), "agent": None,
                         "kubectl": kubectl, **clients_more})
    kept = keep_agent_files(clients, cfg, session_factory)
    client = TestClient(create_app(session_factory, config=cfg, clients=clients, role=ROLE_API))
    delivery.configure(delivery.Delivery(
        kubectl=kubectl, publisher=publisher, registry=REGISTRY, runtime_image=RUNTIME, replica_bucket="",
    ))
    return client, kept


def test_compose_keeps_the_files_as_a_repository_the_room_keeps(session_factory, cfg, fake_storage, publisher):
    """#685 step two: the tree the compose published is kept, as a folder agent's
    is, already delivered (nothing publishes twice), and the row names it."""
    session, agent = _agent(session_factory)
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=None, agent=None, kubectl=FakeKubectl(),
                      storage=fake_storage)
    kept = keep_agent_files(clients, cfg, session_factory)
    ctx = Ctx(agent=agent, session=session, config=cfg, clients=clients, workdir=cfg.workdir / NAME)
    ctx.workdir.mkdir(parents=True)

    ComposeBundleStep().run(ctx)
    session.commit()

    repo = repo_name(NAME)
    assert agent.repo_full_name == repo and isinstance(clients.github, RoomAwareGitHub)
    ((_, published),) = publisher.pushed
    assert kept.read_file(repo, "bundle/persona.md") == published["persona.md"]
    assert kept.delivered_head(repo) == kept.head(repo)


def test_the_pages_file_panels_read_and_change_the_files_the_room_keeps(session_factory, cfg, publisher):
    """#685 step two: a contract agent's persona reads from the kept copy, and a
    guardrails save is pushed there, published to the registry under the agent's
    pointer and delivered by a roll of the agent, which fetches the pointer at start."""
    session, _ = _agent(session_factory, status=AgentStatus.READY, gojira_app_id=7, repo_full_name=repo_name(NAME))
    session.close()
    kubectl = FakeKubectl(deployments={(NAME, NAME)})
    client, kept = _room(session_factory, cfg.model_copy(update={"guardrails": True}), publisher, kubectl)
    kept.create_from_dir(repo_name(NAME), _tree(cfg.workdir / "tree"), delivered=True)

    r = client.get(f"/api/agents/{NAME}/persona")
    assert r.status_code == 200 and "Kind and brief." in r.text, r.text

    r = client.put(f"/api/agents/{NAME}/guardrails", json={"rules": [{"text": "Never shout."}], "base_sha": None})

    assert r.status_code == 200, r.text
    assert kept.read_file(repo_name(NAME), "bundle/guardrails.md").strip().endswith("Never shout.")
    reference, files = publisher.pushed[-1]
    assert reference.startswith(f"{REGISTRY}/{NAME}-bundle:") and "Never shout." in files["guardrails.md"]
    assert publisher.tagged[-1] == (reference, "current")
    assert kubectl.restarts == [(NAME, NAME)]
    assert kept.delivered_head(repo_name(NAME)) == kept.head(repo_name(NAME))
    assert [rule["text"] for rule in client.get(f"/api/agents/{NAME}/guardrails").json()["rules"]] == ["Never shout."]


def test_the_settings_in_the_contract_are_not_edited_as_files(session_factory, cfg, publisher):
    """The runtime image, model, Secrets and environment of a contract agent are
    in the contract the platform holds; the file panels for them say so instead
    of changing a file the platform never reads."""
    session, _ = _agent(session_factory, status=AgentStatus.READY, gojira_app_id=7, repo_full_name=repo_name(NAME))
    session.close()
    client, kept = _room(session_factory, cfg, publisher, FakeKubectl())
    kept.create_from_dir(repo_name(NAME), _tree(cfg.workdir / "tree"), delivered=True)

    answers = {
        "GET env": client.get(f"/api/agents/{NAME}/env"),
        "GET secrets": client.get(f"/api/agents/{NAME}/secrets"),
        "PATCH runtime": client.patch(f"/api/agents/{NAME}/runtime", json={"runtime_image": "ghcr.io/x/runtime:v1"}),
        "PATCH model": client.patch(f"/api/agents/{NAME}/model", json={"model": "vertex_ai/other"}),
    }
    for what, r in answers.items():
        assert r.status_code == 409 and r.json()["error"] == SETTINGS_OF_A_CONTRACT_AGENT, (what, r.text)
    assert publisher.pushed == []


class _NoReads(FakeGitHub):
    """A contract agent from before the room kept files has no repository: any
    read of one is the bug (kobo#685)."""

    def read_file(self, repo, path, ref=None):
        raise AssertionError(f"read {path} of {repo!r}")


def test_a_contract_agent_from_before_the_room_kept_files_says_so_instead_of_asking_github(session_factory, cfg):
    """kobo#685 step one: persona 502, guardrails 502, intake 500 on a healthy agent's
    page, each from asking GitHub about a repository named None. An agent with no
    kept copy (made before step two) answers the sentence instead."""
    session, _ = _agent(session_factory, status=AgentStatus.READY, gojira_app_id=7)
    session.close()
    clients = Clients(github=_NoReads(), gojira=FakeGojira(), cloud=FakeCloud(), agent=None, kubectl=FakeKubectl())
    keep_agent_files(clients, cfg, session_factory)
    client = TestClient(create_app(session_factory, config=cfg, clients=clients, role=ROLE_API))

    for path in ("persona", "guardrails", "intake"):
        r = client.get(f"/api/agents/{NAME}/{path}")
        assert r.status_code == 409 and r.json()["error"] == FILES_OF_A_CONTRACT_AGENT, (path, r.text)
    # and an edit is refused the same way, before any clone (the write gate)
    r = client.put(f"/api/agents/{NAME}/guardrails", json={"rules": [], "base_sha": None})
    assert r.status_code == 409 and r.json()["error"] == FILES_OF_A_CONTRACT_AGENT, r.text
