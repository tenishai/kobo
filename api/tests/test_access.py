"""Access control: who may see, change and pair with what.

The visibility model (owned, group, shared, grants, readers, admin groups,
and the honest fallbacks when the directory is down), ownership at birth,
persona team gates, the consent model between agents (implicit pairs within
a group, invites across groups, the switchboard push that enforces it),
thread privacy, and the permission service's leases and organizations.
Folded on 2026-10-29 from test_web_visibility.py, test_api_grants.py,
test_web_admin_groups.py, test_mcp_authz.py, test_api_personas.py,
test_api_invites.py, test_pairs.py, test_api_threads.py, test_steps.py,
test_api_access.py, test_api_admin_integrations.py and others.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.context import RequestContext
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from kobo_api import admin_store
from kobo_api.clients import (
    COMMIT_AUTHOR_EMAIL,
    BranchComparison,
    ClientError,
    Clients,
    InstallationRepo,
)
from kobo_api.composer import BundleSpec, compose
from kobo_api.config import SHARED_GROUP, Config, GroupChoice, MCPConfig
from kobo_api.connect_scan import REPO_NOT_IN_ORG, scan_repo
from kobo_api.groups import OktaGroupResolver
from kobo_api.iap import ASSERTION_HEADER, IAP_ISSUER
from kobo_api.kinds import KIND_COMPOSED, KIND_CONNECTED, RUN_MODE_HTTP
from kobo_api.liminal_admin import TARGETS_UNSUPPORTED, GatewayGrant, TargetNotFound
from kobo_api.main import (
    WRITE_WAITS,
    _flatten_conversation_entries,
    _is_admin,
    create_app,
)
from kobo_api.mcp import audit, rate_limit
from kobo_api.mcp import coverage as mcp_coverage
from kobo_api.mcp.authz import (
    NotFound,
    require_owner_or_operator,
    visible_agent_or_not_found,
    visible_agents,
)
from kobo_api.mcp.server import build_mcp_server
from kobo_api.models import (
    INVITE_ACCEPTED,
    LEARNING_APPROVED,
    LEARNING_DENIED,
    LEARNING_PENDING,
    A2AInvite,
    Agent,
    AgentLearning,
    AgentStatus,
    AgentUserGrant,
    Base,
)
from kobo_api.pairs import (
    allowed_pairs,
    implicitly_paired,
    sync_dispatch_pairs,
    sync_dispatch_pairs_best_effort,
)
from kobo_api.personas import PersonaFields, render_persona, seed_default_personas
from kobo_api.provisioner import Ctx, run_pipeline
from kobo_api.purpose_tags import encode_tags
from kobo_api.repo_search import RepoIndex
from kobo_api.slack_state import encode_channels
from kobo_api.steps import (
    AccessStep,
    OnboardStep,
    StagedSkill,
    _agents_who_can_see,
    _colleague_roster,
    refresh_colleague_rosters,
)
from tests.fakes import (
    AZURE_CATALOGUE,
    BUDGET_SHEET,
    FORECAST_SHEET,
    GCP_CATALOGUE,
    GWORKSPACE_SCOPED_CATALOGUE,
    HOUSE_RULES,
    HOUSE_WHAT_THEY_DO,
    SHEET_WRITE,
    FakeAgent,
    FakeBab,
    FakeCabal,
    FakeCloud,
    FakeGitHub,
    FakeGojira,
    FakeImage,
    FakeKubectl,
    FakeName,
    FakeSero,
    FakeSlack,
    FakeStorage,
)

# --- from test_web_visibility.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


OPERATOR_EMAIL = "ops@example.com"


OWNER_EMAIL = "owner@example.com"


MEMBER_EMAIL = "member@example.com"


STRANGER_EMAIL = "stranger@example.com"


AUDIENCE = "test-audience"


KID = "test-key-1"


GROUPS = [
    GroupChoice(name="payments-eng", okta_group="okta-payments"),
    GroupChoice(name="growth", okta_group="okta-growth"),
]


class FakeGroupResolver:
    """The plainest possible stand-in for `GroupResolver` (kobo_api.groups):
    a bare object exposing `groups_for(email) -> list[str] | None`, nothing
    more -- exactly the Protocol shape, so a test using this can never
    accidentally depend on anything the real `OktaGroupResolver` carries
    beyond it.

    `mapping` answers a known email with its configured groups; any email
    not in it answers `[]` (a directory that successfully reports "belongs
    to nothing"), UNLESS `down=True`, in which case every call answers
    `None` regardless of `mapping` -- the fail-closed "the directory itself
    couldn't be reached" case (kobo_api.groups' own None/`[]` distinction).
    """

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down

    def groups_for(self, email: str) -> list[str] | None:
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign(private_key, email=email)}


@pytest.fixture
def session_factory__web_visibility(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__web_visibility(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        iap_audience=AUDIENCE,
        groups=GROUPS,
    )


def _make_client(session_factory__web_visibility, config__web_visibility, *, groups_resolver=None, iap_jwks_fetcher):
    return TestClient(
        create_app(
            session_factory__web_visibility,
            config=config__web_visibility,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                storage=FakeStorage(),
                groups=groups_resolver,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent(session_factory__web_visibility, config__web_visibility, *, name, created_by=None, group_name=None):
    session = session_factory__web_visibility()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id=config__web_visibility.models[0].id,
            status=AgentStatus.READY,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _seed_matrix(session_factory__web_visibility, config__web_visibility):
    _seed_agent(session_factory__web_visibility, config__web_visibility, name="group-agent", group_name="payments-eng")
    _seed_agent(session_factory__web_visibility, config__web_visibility, name="owner-agent", created_by=OWNER_EMAIL, group_name="growth")
    _seed_agent(session_factory__web_visibility, config__web_visibility, name="invisible-agent", group_name="growth")


@pytest.fixture
def consent_config(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        skills_bucket="skills-bucket",
        personas_bucket="personas-bucket",
        operators=[OPERATOR_EMAIL],
        iap_audience=AUDIENCE,
        groups=GROUPS,
    )


def _consent_client(
    session_factory__web_visibility,
    consent_config,
    fake_storage,
    *,
    groups_resolver,
    iap_jwks_fetcher,
    github=None,
):
    return TestClient(
        create_app(
            session_factory__web_visibility,
            config=consent_config,
            clients=Clients(
                github=github if github is not None else FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                storage=fake_storage,
                groups=groups_resolver,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _create_payload(name, group_name):
    return {
        "name": name,
        "persona": "helpful-generalist",
        "team": "shared",
        "group_name": group_name,
    }


def test_operator_sees_every_agent(session_factory__web_visibility, config__web_visibility):
    """Gate (visibility): Operator sees every agent."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver({MEMBER_EMAIL: ["payments-eng"]})
    client = _make_client(session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=OPERATOR_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is False
    assert {a["name"] for a in body["agents"]} == {"group-agent", "owner-agent", "invisible-agent"}


def test_group_member_sees_owned_union_group_agents(session_factory__web_visibility, config__web_visibility):
    """Gate (visibility): Group member sees owned union group agents."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver({MEMBER_EMAIL: ["payments-eng"]})
    client = _make_client(session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=MEMBER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is False
    assert {a["name"] for a in body["agents"]} == {"group-agent"}


def test_owner_sees_own_agent_even_outside_their_groups(session_factory__web_visibility, config__web_visibility):
    """Gate (visibility): Owner sees own agent even outside their groups."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver({OWNER_EMAIL: ["payments-eng"]})
    client = _make_client(session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=OWNER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    # OWNER_EMAIL is a payments-eng member (sees group-agent too) AND owns
    # owner-agent (a growth-namespaced agent OWNER_EMAIL doesn't belong to
    # by group) -- both routes into visibility fire, "invisible-agent" is
    # neither owned nor in a group OWNER_EMAIL belongs to.
    assert {a["name"] for a in body["agents"]} == {"group-agent", "owner-agent"}


def test_stranger_sees_nothing_they_neither_own_nor_belong_to(session_factory__web_visibility, config__web_visibility):
    """Gate (visibility): Stranger sees nothing they neither own nor belong to."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver({MEMBER_EMAIL: ["payments-eng"]})
    client = _make_client(session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is False
    assert body["agents"] == []


def test_resolver_down_falls_back_to_owned_only_and_flags_unavailable(session_factory__web_visibility, config__web_visibility):
    # Fail-closed (Global Constraint): the directory is unreachable, so
    # group-derived visibility vanishes -- owner rights survive, nothing
    # wider. MEMBER_EMAIL owns "member-owned" and would normally also see
    # "group-agent" via payments-eng membership, but not while the
    # resolver is down.
    """Gate (visibility): Resolver down falls back to owned only and flags unavailable."""
    _seed_agent(session_factory__web_visibility, config__web_visibility, name="member-owned", created_by=MEMBER_EMAIL)
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver(down=True)
    client = _make_client(session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=MEMBER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is True
    assert {a["name"] for a in body["agents"]} == {"member-owned"}


def test_no_resolver_configured_is_the_honest_phase_gate_everyone_sees_everything(
    session_factory__web_visibility, config__web_visibility
):
    # Absent token = groups feature off entirely (kobo_api.clients.Clients.
    # real's own gate) -- the room behaves exactly as it did before this
    # arc, plus ownership: full visibility, never narrower just because
    # groups haven't been turned on.
    """Gate (visibility): No resolver configured is the honest phase gate everyone sees everything."""
    private_key, jwk = _generate_jwk()
    client = _make_client(session_factory__web_visibility, config__web_visibility, groups_resolver=None, iap_jwks_fetcher=_fetcher(jwk))
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is False
    assert {a["name"] for a in body["agents"]} == {"group-agent", "owner-agent", "invisible-agent"}


def test_iap_disabled_is_full_visibility_same_as_no_resolver(session_factory__web_visibility):
    # Dev parity: no IAP means no verified identity to filter by at all --
    # same escape hatch every other gate in main.py uses.
    """Gate (visibility): Iap disabled is full visibility same as no resolver."""
    config__web_visibility = Config(operators=[], iap_audience="", groups=GROUPS)
    client = TestClient(
        create_app(
            session_factory__web_visibility,
            config=config__web_visibility,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                storage=FakeStorage(),
                groups=FakeGroupResolver({}),
            ),
        )
    )
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents")

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is False
    assert {a["name"] for a in body["agents"]} == {"group-agent", "owner-agent", "invisible-agent"}


def test_member_claiming_a_group_they_are_not_in_is_403_verbatim(
    session_factory__web_visibility, consent_config, fake_storage
):
    """Gate (visibility): Member claiming a group they are not in is 403 verbatim."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver({MEMBER_EMAIL: ["payments-eng"]})
    client = _consent_client(
        session_factory__web_visibility, consent_config, fake_storage,
        groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk),
    )

    response = client.post(
        "/api/agents",
        json=_create_payload("clio", "growth"),
        headers=_headers(private_key, email=MEMBER_EMAIL),
    )

    assert response.status_code == 403
    assert response.json() == {"error": "You are not a member of growth."}


def test_resolver_down_member_create_is_403_with_honest_copy(
    session_factory__web_visibility, consent_config, fake_storage
):
    """Gate (visibility): Resolver down member create is 403 with honest copy."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver(down=True)
    client = _consent_client(
        session_factory__web_visibility, consent_config, fake_storage,
        groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk),
    )

    response = client.post(
        "/api/agents",
        json=_create_payload("clio", "payments-eng"),
        headers=_headers(private_key, email=MEMBER_EMAIL),
    )

    assert response.status_code == 403
    assert response.json() == {
        "error": "Group membership could not be confirmed right now. Try again shortly."
    }
    assert "—" not in response.json()["error"]


def test_the_groups_menu_marks_what_the_create_gate_would_allow(
    session_factory__web_visibility, consent_config, fake_storage
):
    """Gate (visibility): the groups menu marks exactly what the create gate allows.

    The create and connect forms list a person's own groups first and grey
    out the rest, from `member` and `deployable` on each row. A row the menu
    offered and the gate refused, or the reverse, is the bug this guards.
    """
    private_key, jwk = _generate_jwk()

    def menu(resolver, email):
        client = _consent_client(
            session_factory__web_visibility, consent_config, fake_storage,
            groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk),
        )
        rows = client.get(
            "/api/catalog/groups", headers=_headers(private_key, email=email)
        ).json()["groups"]
        return {r["name"]: (r["member"], r["deployable"]) for r in rows if r["kind"] != "shared"}

    member = menu(FakeGroupResolver({MEMBER_EMAIL: ["payments-eng"]}), MEMBER_EMAIL)
    assert member["payments-eng"] == (True, True)
    assert member["growth"] == (False, False)

    # An admin may assign any group; their own still come first in the menu.
    admin = menu(FakeGroupResolver({OPERATOR_EMAIL: ["growth"]}), OPERATOR_EMAIL)
    assert admin["growth"] == (True, True)
    assert admin["payments-eng"] == (False, True)

    # A directory that cannot answer grants nothing, as the gate does.
    down = menu(FakeGroupResolver(down=True), MEMBER_EMAIL)
    assert set(down.values()) == {(False, False)}


def test_member_connecting_into_a_group_they_are_not_in_is_403_verbatim(
    session_factory__web_visibility, consent_config, fake_storage
):
    """Gate (visibility): Member connecting into a group they are not in is 403 verbatim.

    Connect puts a new agent in a group exactly as create does, and runs
    the same gate to do it (`_group_choice_block`, one helper both routes
    call). The gate answers before the room reads the repository at all, so
    a refused connect has not told the caller anything about it either.
    """
    private_key, jwk = _generate_jwk()
    github = FakeGitHub(existing_repos={"example-org/team-chatbot"})
    client = _consent_client(
        session_factory__web_visibility, consent_config, fake_storage,
        groups_resolver=FakeGroupResolver({MEMBER_EMAIL: ["payments-eng"]}),
        iap_jwks_fetcher=_fetcher(jwk),
        github=github,
    )

    response = client.post(
        "/api/agents/connect",
        json={
            "repo": "example-org/team-chatbot",
            "name": "clio",
            "run_mode": "http",
            "group_name": "growth",
            "confirm_repo_owner": True,
        },
        headers=_headers(private_key, email=MEMBER_EMAIL),
    )

    assert response.status_code == 403
    assert response.json() == {"error": "You are not a member of growth."}
    assert github.calls == []


def test_shared_agent_visible_to_a_stranger_with_no_group_membership(
    session_factory__web_visibility, config__web_visibility
):
    """Gate (visibility): Shared agent visible to a stranger with no group membership."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver({})
    client = _make_client(
        session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk)
    )
    _seed_agent(session_factory__web_visibility, config__web_visibility, name="shared-agent", group_name=SHARED_GROUP)
    _seed_matrix(session_factory__web_visibility, config__web_visibility)

    response = client.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is False
    assert "shared-agent" in {a["name"] for a in body["agents"]}


def test_shared_agent_visible_even_when_the_resolver_is_down(session_factory__web_visibility, config__web_visibility):
    """Gate (visibility): Shared agent visible even when the resolver is down."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver(down=True)
    client = _make_client(
        session_factory__web_visibility, config__web_visibility, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk)
    )
    _seed_agent(session_factory__web_visibility, config__web_visibility, name="shared-agent", group_name=SHARED_GROUP)

    response = client.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL))

    assert response.status_code == 200
    body = response.json()
    # Fail-closed still narrows GROUP-derived visibility to nothing (no
    # ownership, no grant) -- the commons agent is the only thing left
    # standing, proving it isn't itself treated as a grant subject to the
    # same narrowing.
    assert body["groups_unavailable"] is True
    assert {a["name"] for a in body["agents"]} == {"shared-agent"}


def test_shared_group_create_bypasses_membership_check_even_when_resolver_is_down(
    session_factory__web_visibility, consent_config, fake_storage
):
    """Gate (visibility): Shared group create bypasses membership check even when resolver is down."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver(down=True)
    client = _consent_client(
        session_factory__web_visibility, consent_config, fake_storage,
        groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk),
    )

    response = client.post(
        "/api/agents",
        json=_create_payload("clio", SHARED_GROUP),
        headers=_headers(private_key, email=MEMBER_EMAIL),
    )

    assert response.status_code == 201, response.text


# --- from test_api_grants.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


OWNER_EMAIL = "owner@example.com"


OPERATOR_EMAIL = "ops@example.com"


GRANTEE_EMAIL = "grantee@example.com"


STRANGER_EMAIL = "stranger@example.com"


AUDIENCE = "test-audience"


KID = "test-key-1"


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign(private_key, email=email)}


@pytest.fixture
def session_factory__api_grants(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_grants(tmp_path):
    return Config(workdir=tmp_path / "work", operators=[OPERATOR_EMAIL], iap_audience=AUDIENCE)


def _make_client__api_grants(session_factory__api_grants, config__api_grants, iap_jwks_fetcher, *, groups_resolver=None):
    return TestClient(
        create_app(
            session_factory__api_grants,
            config=config__api_grants,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                groups=groups_resolver,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent__api_grants(session_factory__api_grants, *, name, created_by=None, group_name=None):
    session = session_factory__api_grants()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=AgentStatus.READY,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _seed_grant(session_factory__api_grants, *, agent_name, email, added_by=None):
    session = session_factory__api_grants()
    session.add(AgentUserGrant(agent_name=agent_name, email=email, added_by=added_by))
    session.commit()
    session.close()


@pytest.fixture
def client__api_grants(session_factory__api_grants, config__api_grants):
    private_key, jwk = _generate_jwk()
    c = _make_client__api_grants(session_factory__api_grants, config__api_grants, _fetcher(jwk))
    return c, private_key


class _EmptyGroupResolver:
    def groups_for(self, email: str) -> list[str] | None:
        return []


class _RawResolver:
    """A resolver whose raw directory answer is scripted; configured-name
    translation deliberately returns nothing, so any visibility a reader
    gains comes from the reader branch alone, never group derivation."""

    def __init__(self, raw):
        self._raw = raw

    def groups_for(self, email):
        return []

    def raw_groups_for(self, email):
        return self._raw


def test_adding_the_same_grant_twice_is_idempotent(session_factory__api_grants, client__api_grants):
    """Gate (visibility): Adding the same grant twice is idempotent."""
    c, key = client__api_grants
    _seed_agent__api_grants(session_factory__api_grants, name="a", created_by=OWNER_EMAIL)

    first = c.post(
        "/api/agents/a/grants",
        json={"email": GRANTEE_EMAIL},
        headers=_headers(key, email=OWNER_EMAIL),
    )
    second = c.post(
        "/api/agents/a/grants",
        json={"email": GRANTEE_EMAIL},
        headers=_headers(key, email=OWNER_EMAIL),
    )

    assert first.status_code == 201
    assert second.status_code == 200

    listing = c.get("/api/agents/a/grants", headers=_headers(key, email=OWNER_EMAIL))
    assert len(listing.json()["grants"]) == 1


def test_reposting_a_grant_with_the_other_role_changes_it(session_factory__api_grants, client__api_grants):
    """Data integrity: a grant is one row per person; posting the other role
    (issue #309) changes that row, and the listing says which role it holds."""
    c, key = client__api_grants
    _seed_agent__api_grants(session_factory__api_grants, name="a", created_by=OWNER_EMAIL)
    owner = _headers(key, email=OWNER_EMAIL)

    first = c.post("/api/agents/a/grants", json={"email": GRANTEE_EMAIL}, headers=owner)
    second = c.post("/api/agents/a/grants", json={"email": GRANTEE_EMAIL, "role": "manage"}, headers=owner)

    assert first.json()["role"] == "view"
    assert second.status_code == 200
    listing = c.get("/api/agents/a/grants", headers=owner).json()["grants"]
    assert [g["role"] for g in listing] == ["manage"]


def test_granted_email_sees_the_agent_as_if_owned(session_factory__api_grants, config__api_grants):
    """Gate (visibility): Granted email sees the agent as if owned."""
    private_key, jwk = _generate_jwk()
    c = _make_client__api_grants(session_factory__api_grants, config__api_grants, _fetcher(jwk), groups_resolver=_EmptyGroupResolver())
    _seed_agent__api_grants(session_factory__api_grants, name="a", created_by=OWNER_EMAIL, group_name="growth")
    _seed_grant(session_factory__api_grants, agent_name="a", email=GRANTEE_EMAIL)

    response = c.get("/api/agents", headers=_headers(private_key, email=GRANTEE_EMAIL))

    assert response.status_code == 200
    assert {a["name"] for a in response.json()["agents"]} == {"a"}


def test_an_agent_moved_to_the_commons_is_seen_by_everyone(session_factory__api_grants, config__api_grants):
    """Gate (visibility): An agent moved to the commons is seen by everyone.

    Moving an agent to the commons has to do what creating one there
    does. It used to store no group at all, so the room said "shared" and
    every list outside the owner's came back without it."""
    private_key, jwk = _generate_jwk()
    c = _make_client__api_grants(session_factory__api_grants, config__api_grants, _fetcher(jwk), groups_resolver=_EmptyGroupResolver())
    _seed_agent__api_grants(session_factory__api_grants, name="a", created_by=OWNER_EMAIL, group_name="growth")

    before = c.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL))
    assert before.json()["agents"] == []

    moved = c.patch(
        "/api/agents/a/metadata",
        json={"group": "shared"},
        headers=_headers(private_key, email=OPERATOR_EMAIL),
    )
    assert moved.status_code == 200, moved.text

    after = c.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL))
    assert {a["name"] for a in after.json()["agents"]} == {"a"}


def test_grant_extends_visibility_even_when_the_group_resolver_is_down(session_factory__api_grants, config__api_grants):
    # A grant is kobo's own record, not Okta-derived -- it must survive an
    # Okta outage untouched (Global Constraint's "fail-closed on grants" is
    # about GROUP-derived visibility vanishing, not about rows in this
    # table).
    """Gate (visibility): Grant extends visibility even when the group resolver is down."""
    class DownResolver:
        def groups_for(self, email: str) -> list[str] | None:
            return None

    private_key, jwk = _generate_jwk()
    c = _make_client__api_grants(session_factory__api_grants, config__api_grants, _fetcher(jwk), groups_resolver=DownResolver())
    _seed_agent__api_grants(session_factory__api_grants, name="a", created_by=OWNER_EMAIL, group_name="growth")
    _seed_grant(session_factory__api_grants, agent_name="a", email=GRANTEE_EMAIL)

    response = c.get("/api/agents", headers=_headers(private_key, email=GRANTEE_EMAIL))

    assert response.status_code == 200
    body = response.json()
    assert body["groups_unavailable"] is True
    assert {a["name"] for a in body["agents"]} == {"a"}


def test_reader_group_member_sees_every_agent(session_factory__api_grants, config__api_grants, tmp_path):
    """Gate (visibility): Reader group member sees every agent."""
    private_key, jwk = _generate_jwk()
    config__api_grants = config__api_grants.model_copy(
        update={"reader_groups": ["engineering_operations_sre_lead"]}
    )
    _seed_agent__api_grants(session_factory__api_grants, name="ward", created_by=OWNER_EMAIL, group_name="infra-engineering")
    _seed_agent__api_grants(session_factory__api_grants, name="clio", created_by=OWNER_EMAIL, group_name="data-engineering")
    client__api_grants = _make_client__api_grants(
        session_factory__api_grants, config__api_grants, _fetcher(jwk),
        groups_resolver=_RawResolver(["engineering_operations_sre_lead", "unrelated_group"]),
    )
    body = client__api_grants.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL)).json()
    assert sorted(a["name"] for a in body["agents"]) == ["clio", "ward"]


def test_reader_gains_no_mutation_power(session_factory__api_grants, config__api_grants, tmp_path):
    """Gate (visibility): Reader gains no mutation power.

    Visibility only: a reader who can SEE an agent still cannot teach it,
    grant on it, or destroy it -- the owner-or-operator gates never consult
    the reader role."""
    private_key, jwk = _generate_jwk()
    config__api_grants = config__api_grants.model_copy(
        update={"reader_groups": ["engineering_operations_sre_lead"]}
    )
    _seed_agent__api_grants(session_factory__api_grants, name="ward", created_by=OWNER_EMAIL, group_name="infra-engineering")
    client__api_grants = _make_client__api_grants(
        session_factory__api_grants, config__api_grants, _fetcher(jwk),
        groups_resolver=_RawResolver(["engineering_operations_sre_lead"]),
    )
    headers = _headers(private_key, email=STRANGER_EMAIL)
    r = client__api_grants.post("/api/agents/ward/grants", json={"email": "x@example.com"}, headers=headers)
    assert r.status_code == 403
    r = client__api_grants.delete("/api/agents/ward", headers=headers)
    assert r.status_code == 403


def test_directory_outage_reads_as_not_a_reader(session_factory__api_grants, config__api_grants, tmp_path):
    """Gate (visibility): Directory outage reads as not a reader."""
    private_key, jwk = _generate_jwk()
    config__api_grants = config__api_grants.model_copy(
        update={"reader_groups": ["engineering_operations_sre_lead"]}
    )
    _seed_agent__api_grants(session_factory__api_grants, name="ward", created_by=OWNER_EMAIL, group_name="infra-engineering")

    class _DownResolver:
        def groups_for(self, email):
            return None

        def raw_groups_for(self, email):
            return None

    client__api_grants = _make_client__api_grants(
        session_factory__api_grants, config__api_grants, _fetcher(jwk), groups_resolver=_DownResolver()
    )
    body = client__api_grants.get("/api/agents", headers=_headers(private_key, email=STRANGER_EMAIL)).json()
    assert body["agents"] == []


# --- from test_web_admin_groups.py ---


AGENT_NAME = "clio"


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


ADMIN_GROUP = "infra-engineering"


OTHER_GROUP = "design-team"


OPERATOR_EMAIL = "ops@example.com"


ADMIN_MEMBER_EMAIL = "admin-member@example.com"


PLAIN_MEMBER_EMAIL = "member@example.com"


OWNER_EMAIL = "owner@example.com"


SECOND_OWNER_EMAIL = "owner-b@example.com"


AUDIENCE = "test-audience"


KID = "test-key-1"


class FakeGroupResolver__web_admin_groups:
    """The plainest possible stand-in for `GroupResolver` (kobo_api.groups):
    a bare object exposing `groups_for(email) -> list[str] | None`, nothing
    more -- the exact Protocol shape, so a test using this can never
    accidentally depend on anything the real `OktaGroupResolver` carries
    beyond it. `calls` records every email actually looked up, so a test can
    pin "the resolver was never even consulted" (the admin_groups-empty
    short circuit) rather than just "it answered nothing."
    """

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down
        self.calls: list[str] = []

    def groups_for(self, email: str) -> list[str] | None:
        self.calls.append(email)
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


def _req(email: str | None, config__web_admin_groups: Config, clients=None):
    """A minimal stand-in for `Request` -- `_is_admin` only ever reads
    `request.state.iap_email` (via `getattr`), `request.app.state.config`,
    and `request.app.state.clients` (also via `getattr`, so a stand-in that
    omits `clients` entirely still works, matching test_web_ownership_gate.
    py's own `_req`)."""
    state = SimpleNamespace()
    if email is not None:
        state.iap_email = email
    return SimpleNamespace(
        state=state,
        app=SimpleNamespace(state=SimpleNamespace(config=config__web_admin_groups, clients=clients)),
    )


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign(private_key, email=email)}


@pytest.fixture
def session_factory__web_admin_groups(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__web_admin_groups(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        admin_groups=[ADMIN_GROUP],
        groups=[GroupChoice(name=ADMIN_GROUP, okta_group="okta-infra-engineering")],
        iap_audience=AUDIENCE,
    )


def _make_client__web_admin_groups(session_factory__web_admin_groups, config__web_admin_groups, *, groups_resolver=None, storage=None, iap_jwks_fetcher):
    return TestClient(
        create_app(
            session_factory__web_admin_groups,
            config=config__web_admin_groups,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                storage=storage if storage is not None else FakeStorage(),
                groups=groups_resolver,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent__web_admin_groups(
    session_factory__web_admin_groups,
    config__web_admin_groups,
    *,
    name: str,
    created_by: str | None = None,
    group_name: str | None = None,
    status=AgentStatus.READY,
):
    session = session_factory__web_admin_groups()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id=config__web_admin_groups.models[0].id,
            status=status,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def test_is_admin_resolver_down_group_grant_off():
    # The directory itself failed to answer for this email (fail-closed,
    # kobo_api.groups' own None-vs-[] distinction) -- grants nothing, same
    # as no resolver at all.
    """Gate (authorization): Is admin resolver down group grant off."""
    config__web_admin_groups = Config(
        admin_groups=[ADMIN_GROUP],
        groups=[GroupChoice(name=ADMIN_GROUP, okta_group="okta-infra-engineering")],
        iap_audience=AUDIENCE,
    )
    resolver = FakeGroupResolver__web_admin_groups(down=True)
    clients = SimpleNamespace(groups=resolver)

    assert _is_admin(_req(ADMIN_MEMBER_EMAIL, config__web_admin_groups, clients=clients)) is False


def test_admin_group_member_sees_every_agent(session_factory__web_admin_groups, config__web_admin_groups):
    """Gate (authorization): Admin group member sees every agent."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__web_admin_groups(
        {ADMIN_MEMBER_EMAIL: [ADMIN_GROUP], PLAIN_MEMBER_EMAIL: [OTHER_GROUP]}
    )
    client = _make_client__web_admin_groups(
        session_factory__web_admin_groups, config__web_admin_groups, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk)
    )
    _seed_agent__web_admin_groups(session_factory__web_admin_groups, config__web_admin_groups, name="a", created_by=OWNER_EMAIL, group_name="growth")
    _seed_agent__web_admin_groups(
        session_factory__web_admin_groups, config__web_admin_groups, name="b", created_by=SECOND_OWNER_EMAIL, group_name="payments-eng"
    )

    response = client.get("/api/agents", headers=_headers(private_key, email=ADMIN_MEMBER_EMAIL))

    assert response.status_code == 200, response.text
    names = {a["name"] for a in response.json()["agents"]}
    assert names == {"a", "b"}


def test_admin_group_member_may_mutate_an_agent_they_do_not_own(session_factory__web_admin_groups, config__web_admin_groups):
    """Gate (authorization): Admin group member may mutate an agent they do not own."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__web_admin_groups({ADMIN_MEMBER_EMAIL: [ADMIN_GROUP]})
    client = _make_client__web_admin_groups(
        session_factory__web_admin_groups, config__web_admin_groups, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk)
    )
    _seed_agent__web_admin_groups(session_factory__web_admin_groups, config__web_admin_groups, name=AGENT_NAME, created_by=OWNER_EMAIL)

    response = client.patch(
        f"/api/agents/{AGENT_NAME}/metadata",
        json={"team": "acme-team"},
        headers=_headers(private_key, email=ADMIN_MEMBER_EMAIL),
    )

    assert response.status_code == 200, response.text


# --- from test_api_group_requests.py ---


ADMIN_ONLY_403 = {"error": "Group requests are visible to room admins only."}


def test_group_requests_are_admin_gated_even_with_iap_entirely_off(tmp_path):
    # Deliberately the opposite escape hatch every other operator-only gate
    # in main.py takes ("IAP off = trust the perimeter, there's no identity
    # to check against"): a room that never turned IAP on, or never named an
    # operator, must still keep the queue closed by default -- there IS
    # something worth protecting here (another human's name and note) even
    # with no perimeter configured at all.
    """Gate (authorization): Group requests are admin gated even with iap entirely off."""
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    no_iap_session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    no_iap_client = TestClient(
        create_app(
            no_iap_session_factory,
            config=Config(),
            clients=Clients(
                github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(),
                agent=FakeAgent(), kubectl=FakeKubectl(),
            ),
        )
    )

    response = no_iap_client.get("/api/group-requests")

    assert response.status_code == 403
    assert response.json() == ADMIN_ONLY_403


# --- from test_mcp_authz.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


GROUP_A = "growth"


GROUP_B = "design-team"


ADMIN_GROUP = "infra-engineering"


AUDIENCE = "test-audience"


OWNER_A_EMAIL = "owner-a@example.com"


OWNER_B_EMAIL = "owner-b@example.com"


MEMBER_A_EMAIL = "member-a@example.com"


OPERATOR_EMAIL = "ops@example.com"


ADMIN_MEMBER_EMAIL = "admin-member@example.com"


STRANGER_EMAIL = "stranger@example.com"


class FakeGroupResolver__mcp_authz:
    """The plainest possible `GroupResolver` stand-in (borrowed verbatim
    in spirit from `tests/test_web_admin_groups.py`): a bare object
    exposing `groups_for(email) -> list[str] | None`, mapping-driven."""

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down

    def groups_for(self, email: str) -> list[str] | None:
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


@pytest.fixture
def session_factory__mcp_authz(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__mcp_authz(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        admin_groups=[ADMIN_GROUP],
        groups=[
            GroupChoice(name=GROUP_A, okta_group="okta-growth"),
            GroupChoice(name=GROUP_B, okta_group="okta-design-team"),
            GroupChoice(name=ADMIN_GROUP, okta_group="okta-infra-engineering"),
        ],
        iap_audience=AUDIENCE,
    )


def _resolver():
    return FakeGroupResolver__mcp_authz(
        {
            MEMBER_A_EMAIL: [GROUP_A],
            OWNER_A_EMAIL: [GROUP_A],
            OWNER_B_EMAIL: [GROUP_B],
            ADMIN_MEMBER_EMAIL: [ADMIN_GROUP],
        }
    )


def _app(session_factory__mcp_authz, config__mcp_authz, *, groups_resolver=None):
    clients = Clients(
        github=FakeGitHub(),
        gojira=FakeGojira(),
        cloud=FakeCloud(),
        agent=FakeAgent(),
        kubectl=FakeKubectl(),
        groups=groups_resolver,
    )
    return create_app(session_factory__mcp_authz, config=config__mcp_authz, clients=clients)


def _seed_agent__mcp_authz(session_factory__mcp_authz, *, name, created_by=None, group_name=None):
    session = session_factory__mcp_authz()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=AgentStatus.READY,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


@pytest.fixture
def seeded(session_factory__mcp_authz):
    _seed_agent__mcp_authz(session_factory__mcp_authz, name="agent-a", created_by=OWNER_A_EMAIL, group_name=GROUP_A)
    _seed_agent__mcp_authz(session_factory__mcp_authz, name="agent-b", created_by=OWNER_B_EMAIL, group_name=GROUP_B)
    _seed_agent__mcp_authz(session_factory__mcp_authz, name="agent-shared", group_name=SHARED_GROUP)
    return session_factory__mcp_authz


def test_member_sees_exactly_their_group_plus_shared(seeded, config__mcp_authz):
    """Gate (visibility): Member sees exactly their group plus shared."""
    app = _app(seeded, config__mcp_authz, groups_resolver=_resolver())
    session = seeded()

    names = {a.name for a in visible_agents(session, app, MEMBER_A_EMAIL)}

    assert names == {"agent-a", "agent-shared"}


def test_stranger_to_every_group_sees_only_shared(seeded, config__mcp_authz):
    """Gate (visibility): Stranger to every group sees only shared."""
    app = _app(seeded, config__mcp_authz, groups_resolver=_resolver())
    session = seeded()

    names = {a.name for a in visible_agents(session, app, STRANGER_EMAIL)}

    assert names == {"agent-shared"}


def test_operator_sees_everything(seeded, config__mcp_authz):
    """Gate (visibility): Operator sees everything."""
    app = _app(seeded, config__mcp_authz, groups_resolver=_resolver())
    session = seeded()

    names = {a.name for a in visible_agents(session, app, OPERATOR_EMAIL)}

    assert names == {"agent-a", "agent-b", "agent-shared"}


def test_admin_group_member_sees_everything(seeded, config__mcp_authz):
    """Gate (visibility): Admin group member sees everything."""
    app = _app(seeded, config__mcp_authz, groups_resolver=_resolver())
    session = seeded()

    names = {a.name for a in visible_agents(session, app, ADMIN_MEMBER_EMAIL)}

    assert names == {"agent-a", "agent-b", "agent-shared"}


def test_visible_agent_or_not_found_raises_for_the_other_groups_agent(seeded, config__mcp_authz):
    """Gate (visibility): Visible agent or not found raises for the other groups agent."""
    app = _app(seeded, config__mcp_authz, groups_resolver=_resolver())
    session = seeded()

    with pytest.raises(NotFound):
        visible_agent_or_not_found(session, app, MEMBER_A_EMAIL, "agent-b")


def test_require_owner_or_operator_raises_not_found_not_forbidden_for_a_visible_agent(
    seeded, config__mcp_authz
):
    # The normalization pin: agent-shared is visible to MEMBER_A_EMAIL (the
    # commons), but they neither own it nor hold operator standing. The
    # underlying gate (`_owner_or_operator_or_403`) answers a 403-shaped
    # JSONResponse for exactly this case -- this must surface as NotFound,
    # never that JSONResponse or any 403-flavored exception.
    """Gate (visibility): Require owner or operator raises not found not forbidden for a visible agent."""
    app = _app(seeded, config__mcp_authz, groups_resolver=_resolver())
    session = seeded()
    agent = visible_agent_or_not_found(session, app, MEMBER_A_EMAIL, "agent-shared")

    with pytest.raises(NotFound):
        require_owner_or_operator(agent, app, MEMBER_A_EMAIL)


# --- from test_mcp_tools_read.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


GROUP_A = "growth"


GROUP_B = "design-team"


ADMIN_GROUP = "infra-engineering"


AUDIENCE__mcp_tools_read = "test-iap-audience"


CLIENT_ID = "test-mcp-client"


WORKSPACE_DOMAIN = "example.com"


ISSUER_BASE_URL = "https://kobo.example.org"


OWNER_A_EMAIL = "owner-a@example.com"


OWNER_B_EMAIL = "owner-b@example.com"


MEMBER_A_EMAIL = "member-a@example.com"


OPERATOR_EMAIL = "ops@example.com"


ADMIN_MEMBER_EMAIL = "admin-member@example.com"


class FakeGroupResolver__mcp_tools_read:
    """The plainest possible `GroupResolver` stand-in, borrowed from
    `tests/test_mcp_authz.py`: a bare object exposing `groups_for(email)
    -> list[str] | None`, mapping-driven, or always-`None` ("the
    directory is down") when `down=True`."""

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down

    def groups_for(self, email: str) -> list[str] | None:
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


def _resolver():
    return FakeGroupResolver__mcp_tools_read(
        {
            MEMBER_A_EMAIL: [GROUP_A],
            OWNER_A_EMAIL: [GROUP_A],
            OWNER_B_EMAIL: [GROUP_B],
            ADMIN_MEMBER_EMAIL: [ADMIN_GROUP],
        }
    )


@pytest.fixture(autouse=True)
def _reset_rate_limit_and_audit():
    """Every test starts with a clean sliding window and an unconfigured
    audit layer -- same discipline `test_mcp_audit.py` holds, needed here
    too since `build_mcp_server` calls `audit.configure` for real."""
    rate_limit.reset()
    audit.configure(None)
    yield
    rate_limit.reset()
    audit.configure(None)


@pytest.fixture
def session_factory__mcp_tools_read(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__mcp_tools_read(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        admin_groups=[ADMIN_GROUP],
        groups=[
            GroupChoice(name=GROUP_A, okta_group="okta-growth"),
            GroupChoice(name=GROUP_B, okta_group="okta-design-team"),
            GroupChoice(name=ADMIN_GROUP, okta_group="okta-infra-engineering"),
        ],
        iap_audience=AUDIENCE__mcp_tools_read,
        mcp=MCPConfig(
            allow_without_iap=True, oauth_client_id=CLIENT_ID,
            workspace_domain=WORKSPACE_DOMAIN,
            issuer_base_url=ISSUER_BASE_URL,
        ),
    )


def _app__mcp_tools_read(session_factory__mcp_tools_read, config__mcp_tools_read, *, groups_resolver=None, cabal=None, storage=None, github=None):
    clients = Clients(
        github=github if github is not None else FakeGitHub(),
        gojira=FakeGojira(),
        cloud=FakeCloud(),
        agent=FakeAgent(),
        kubectl=FakeKubectl(),
        groups=groups_resolver,
        cabal=cabal,
        storage=storage,
    )
    return create_app(session_factory__mcp_tools_read, config=config__mcp_tools_read, clients=clients)


def _seed_agent__mcp_tools_read(
    session_factory__mcp_tools_read,
    *,
    name,
    created_by=None,
    group_name=None,
    team=None,
    purpose_tags=None,
    status=AgentStatus.READY,
    kind=KIND_COMPOSED,
):
    session = session_factory__mcp_tools_read()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=status,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
            team=team,
            purpose_tags=encode_tags(purpose_tags) if purpose_tags else None,
            kind=kind,
        )
    )
    session.commit()
    session.close()


class _StubAccessToken:
    def __init__(self, user_email):
        self.user_email = user_email


class _StubUser:
    def __init__(self, user_email):
        self.access_token = _StubAccessToken(user_email)


class _StubRequest:
    def __init__(self, user_email):
        self.user = _StubUser(user_email)


def _ctx_for(email):
    request_context = RequestContext(
        request_id="test-request",
        meta=None,
        session=None,
        lifespan_context=None,
        request=_StubRequest(email),
    )
    return Context(request_context=request_context)


def _call_tool(mcp, tool_name, ctx, **arguments):
    return asyncio.run(mcp_coverage.call(mcp, tool_name, arguments, ctx))


def _seed_learning(session_factory__mcp_tools_read, agent_name, **overrides):
    session = session_factory__mcp_tools_read()
    try:
        defaults = {
            "agent_name": agent_name,
            "day": "2026-09-01",
            "content": "the canary gate is manual",
            "kind": "fact",
            "source": "Slack, Sep 1",
            "evidence": "quote",
            "content_hash": "a" * 64,
        }
        defaults.update(overrides)
        row = AgentLearning(**defaults)
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


def _enabled_config(config__mcp_tools_read):
    return config__mcp_tools_read.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": "http://agent-{name}.default.svc.cluster.local",
        }
    )


def test_list_agents_fails_closed_when_the_group_resolver_is_down(session_factory__mcp_tools_read, config__mcp_tools_read):
    # T5 coverage, folded in here: a member sees only what they own plus
    # the shared commons when the directory is down -- group-DERIVED
    # visibility must vanish, never widen, on a resolver outage. Exercised
    # THROUGH kobo_list_agents (not the authz shim directly), per this
    # task's brief.
    """Gate (visibility): List agents fails closed when the group resolver is down."""
    _seed_agent__mcp_tools_read(session_factory__mcp_tools_read, name="agent-owned", created_by=MEMBER_A_EMAIL)
    _seed_agent__mcp_tools_read(session_factory__mcp_tools_read, name="agent-shared", group_name=SHARED_GROUP)
    # Visible to MEMBER_A_EMAIL only via group membership (GROUP_A) when
    # the resolver actually answers -- must NOT show up while it's down.
    _seed_agent__mcp_tools_read(session_factory__mcp_tools_read, name="agent-group-gated", created_by=OWNER_A_EMAIL, group_name=GROUP_A)
    app = _app__mcp_tools_read(session_factory__mcp_tools_read, config__mcp_tools_read, groups_resolver=FakeGroupResolver__mcp_tools_read(down=True))
    mcp = build_mcp_server(app)

    listed = _call_tool(mcp, "kobo_list_agents", _ctx_for(MEMBER_A_EMAIL))
    names = {row["name"] for row in listed["agents"]}

    assert names == {"agent-owned", "agent-shared"}
    # And the answer says the list is short for that reason, as the dashboard's does.
    assert listed["groups_unavailable"] is True
    assert "agent-group-gated" not in names


def test_get_agent_raises_the_identical_error_for_an_invisible_agent_no_existence_leak(
    session_factory__mcp_tools_read, config__mcp_tools_read
):
    """Gate (visibility): Get agent raises the identical error for an invisible agent no existence leak."""
    _seed_agent__mcp_tools_read(session_factory__mcp_tools_read, name="agent-b", created_by=OWNER_B_EMAIL, group_name=GROUP_B)
    app = _app__mcp_tools_read(session_factory__mcp_tools_read, config__mcp_tools_read, groups_resolver=_resolver())
    mcp = build_mcp_server(app)

    missing_message = None
    invisible_message = None
    try:
        _call_tool(mcp, "kobo_get_agent", _ctx_for(MEMBER_A_EMAIL), name="ghost")
    except ToolError as exc:
        missing_message = str(exc)
    try:
        _call_tool(mcp, "kobo_get_agent", _ctx_for(MEMBER_A_EMAIL), name="agent-b")
    except ToolError as exc:
        invisible_message = str(exc)

    assert missing_message is not None
    assert missing_message == invisible_message


def test_feed_visibility_gate_fires_before_the_switchboard_is_ever_asked(
    session_factory__mcp_tools_read, config__mcp_tools_read
):
    """Gate (visibility): Feed visibility gate fires before the switchboard is ever asked."""
    _seed_agent__mcp_tools_read(session_factory__mcp_tools_read, name="agent-b", created_by=OWNER_B_EMAIL, group_name=GROUP_B)
    fake_cabal = FakeCabal()
    cfg = _enabled_config(config__mcp_tools_read)
    app = _app__mcp_tools_read(session_factory__mcp_tools_read, cfg, groups_resolver=_resolver(), cabal=fake_cabal)
    mcp = build_mcp_server(app)

    with pytest.raises(ToolError, match="agent not found"):
        _call_tool(mcp, "kobo_feed", _ctx_for(MEMBER_A_EMAIL), agent="agent-b")

    assert fake_cabal.list_conversations_calls == []


def test_list_learnings_can_decide_false_for_non_owner_no_grant(session_factory__mcp_tools_read, config__mcp_tools_read):
    """Gate (visibility): List learnings can decide false for non owner no grant.

    A visible caller who is neither owner nor operator and holds no
    per-user grant still gets the learnings list back (visibility passed)
    but `can_decide` reports False -- mirrors `test_get_agent_carries_the_
    detail_routes_full_field_set`'s own can_decide_learnings distinction."""
    _seed_agent__mcp_tools_read(session_factory__mcp_tools_read, name="agent-a", created_by=OWNER_A_EMAIL, group_name=GROUP_A)
    _seed_learning(session_factory__mcp_tools_read, "agent-a")
    app = _app__mcp_tools_read(session_factory__mcp_tools_read, config__mcp_tools_read, groups_resolver=_resolver())
    mcp = build_mcp_server(app)

    result = _call_tool(mcp, "kobo_list_learnings", _ctx_for(MEMBER_A_EMAIL), agent="agent-a")

    assert len(result["learnings"]) == 1
    assert result["can_decide"] is False


# --- from test_mcp_tools_write.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


GROUP_A = "growth"


GROUP_B = "design-team"


AUDIENCE__mcp_tools_write = "test-iap-audience"


CLIENT_ID = "test-mcp-client"


WORKSPACE_DOMAIN = "example.com"


ISSUER_BASE_URL = "https://kobo.example.org"


SKILLS_BUCKET = "skills-bucket"


PERSONAS_BUCKET = "personas-bucket"


OWNER_A_EMAIL = "owner-a@example.com"


OWNER_B_EMAIL = "owner-b@example.com"


MEMBER_A_EMAIL = "member-a@example.com"


OPERATOR_EMAIL = "ops@example.com"


STRANGER_EMAIL = "stranger@example.com"


BOT_TOKEN = "xoxb-super-secret-bot-token"


APP_TOKEN = "xapp-super-secret-app-token"


APP_ID = "A0EXISTING"


CHANNEL = "C1234567"


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """kobo_create_agent's pipeline (OnboardStep/WireStep/BuildStep) and
    kobo_wire_slack's wait_active both poll in a loop -- never let either
    sleep for real (same discipline as test_api_agents.py/test_api_slack.py's
    own copies of this fixture)."""
    import kobo_api.slack_setup as slack_setup_module
    import kobo_api.steps as steps_module

    monkeypatch.setattr(steps_module, "_sleep", lambda seconds: None)
    monkeypatch.setattr(slack_setup_module, "_sleep", lambda seconds: None)


@pytest.fixture(autouse=True)
def _reset_rate_limit_and_audit__mcp_tools_write():
    rate_limit.reset()
    audit.configure(None)
    yield
    rate_limit.reset()
    audit.configure(None)


@pytest.fixture
def session_factory__mcp_tools_write(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__mcp_tools_write(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        groups=[
            GroupChoice(name=GROUP_A, okta_group="okta-growth"),
            GroupChoice(name=GROUP_B, okta_group="okta-design-team"),
        ],
        iap_audience=AUDIENCE__mcp_tools_write,
        skills_bucket=SKILLS_BUCKET,
        personas_bucket=PERSONAS_BUCKET,
        mcp=MCPConfig(
            allow_without_iap=True, oauth_client_id=CLIENT_ID,
            workspace_domain=WORKSPACE_DOMAIN,
            issuer_base_url=ISSUER_BASE_URL,
        ),
    )


@pytest.fixture
def fake_storage__mcp_tools_write():
    """Seeded the same way conftest.py's own `fake_storage` is -- kept as a
    local copy (not imported) so this file's `config` fixture, which needs
    the MCP block conftest's own `config` doesn't carry, isn't forced to
    also match conftest's bucket-name constants by coincidence."""
    storage = FakeStorage()
    seed_default_personas(storage, bucket=PERSONAS_BUCKET)
    return storage


class FakeGroupResolver__mcp_tools_write:
    """Mapping-driven, or always-`None` ("the directory is down") when
    `down=True` -- same seam `test_mcp_tools_read.py`'s own copy of this
    fake uses for `kobo_whoami`'s `groups_unavailable` case, reused here
    for `kobo_create_skill`/`kobo_create_tool`'s membership gate (MCP
    marketplace wave, Task 5)."""

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down

    def groups_for(self, email: str) -> list[str] | None:
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


def _resolver__mcp_tools_write():
    return FakeGroupResolver__mcp_tools_write(
        {
            MEMBER_A_EMAIL: [GROUP_A],
            OWNER_A_EMAIL: [GROUP_A],
            OWNER_B_EMAIL: [GROUP_B],
        }
    )


def _app__mcp_tools_write(
    session_factory__mcp_tools_write,
    config__mcp_tools_write,
    *,
    groups_resolver=None,
    storage=None,
    github=None,
    gojira=None,
    agent=None,
    slack=None,
    cabal=None,
    name=None,
    sero=None,
    kubectl=None,
):
    clients = Clients(
        github=github if github is not None else FakeGitHub(),
        gojira=gojira if gojira is not None else FakeGojira(),
        cloud=FakeCloud(),
        agent=agent if agent is not None else FakeAgent(),
        kubectl=kubectl if kubectl is not None else FakeKubectl(),
        groups=groups_resolver,
        storage=storage,
        slack=slack,
        cabal=cabal,
        name=name,
        sero=sero,
    )
    return create_app(session_factory__mcp_tools_write, config=config__mcp_tools_write, clients=clients)


def _seed_agent__mcp_tools_write(
    session_factory__mcp_tools_write,
    *,
    name,
    created_by=None,
    group_name=None,
    team=None,
    status=AgentStatus.READY,
    repo_full_name=None,
    gojira_app_id=None,
    slack_app_id=None,
    slack_channels=None,
    slack_wired=False,
    skills=None,
    kind=KIND_COMPOSED,
):
    session = session_factory__mcp_tools_write()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=status,
            repo_full_name=repo_full_name or REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
            team=team,
            gojira_app_id=gojira_app_id,
            slack_app_id=slack_app_id,
            slack_channels=encode_channels(slack_channels) if slack_channels is not None else None,
            slack_wired=slack_wired,
            skills=skills if skills is not None else [],
            kind=kind,
        )
    )
    session.commit()
    session.close()


def _onboarded_gojira(name, repo, **kwargs):
    kwargs.setdefault("activate_after", 1)
    gojira = FakeGojira(**kwargs)
    app_id = gojira.create_app(
        name=name, repo_full_name=repo, cluster="example-cluster", namespace=name
    )
    return gojira, app_id


class _StubAccessToken:
    def __init__(self, user_email):
        self.user_email = user_email


class _StubUser:
    def __init__(self, user_email):
        self.access_token = _StubAccessToken(user_email)


class _StubRequest:
    def __init__(self, user_email):
        self.user = _StubUser(user_email)


def _ctx_for(email):
    request_context = RequestContext(
        request_id="test-request",
        meta=None,
        session=None,
        lifespan_context=None,
        request=_StubRequest(email),
    )
    return Context(request_context=request_context)


def _call_tool(mcp, tool_name, ctx, **arguments):
    return asyncio.run(mcp_coverage.call(mcp, tool_name, arguments, ctx))


# Satisfies kobo_api.tooling's own validator: a top-level `post_draft` hook,
# no import beyond the standard library.
TOOL_PY = (
    '"""Sample marketplace tool."""\n'
    "import re\n"
    "def post_draft(draft):\n"
    "    return re.sub(r'secret-[0-9]+', '[redacted]', draft)\n"
)


NEW_SKILL_ID = "onboarding-faq"


NEW_SKILL_CONTENT = (
    "---\ntags: [onboarding]\n---\n"
    "# Onboarding FAQ\n\nAnswers the most common onboarding questions.\n"
)


SECRETS_AGENT = "clio"


SECRETS_REPO = REPO_TEMPLATE.format(name=SECRETS_AGENT)


SECRETS_GOJIRA_YAML = "name: clio\nservice_account: agent-clio\n"


def _secrets_app(
    session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write, *, sero=None, github=None, kubectl=None
):
    return _app__mcp_tools_write(
        session_factory__mcp_tools_write,
        config__mcp_tools_write,
        groups_resolver=_resolver__mcp_tools_write(),
        storage=fake_storage__mcp_tools_write,
        sero=sero,
        kubectl=kubectl,
        github=github
        or FakeGitHub(
            existing_repos={SECRETS_REPO},
            repo_files={"gojira.yaml": SECRETS_GOJIRA_YAML},
            extra_clone_files={"gojira.yaml": SECRETS_GOJIRA_YAML},
        ),
    )


def _seed_secrets_agent(session_factory__mcp_tools_write, *, created_by=MEMBER_A_EMAIL):
    _seed_agent__mcp_tools_write(
        session_factory__mcp_tools_write,
        name=SECRETS_AGENT,
        created_by=created_by,
        group_name=GROUP_A,
        repo_full_name=SECRETS_REPO,
    )


def test_wire_slack_non_owner_of_a_visible_agent_raises_agent_not_found(
    session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write
):
    """Gate (authorization): Wire slack non owner of a visible agent raises agent not found.

    The controller's own owner-or-operator confirmation test for
    wire_slack: a non-owner of a VISIBLE, READY agent must get "agent not
    found" -- never a distinguishable forbidden."""
    fake_gojira, app_id = _onboarded_gojira("ward", REPO_TEMPLATE.format(name="ward"))
    _seed_agent__mcp_tools_write(
        session_factory__mcp_tools_write,
        name="ward",
        created_by=OWNER_A_EMAIL,
        group_name=GROUP_A,
        gojira_app_id=app_id,
        slack_app_id=APP_ID,
    )
    app = _app__mcp_tools_write(
        session_factory__mcp_tools_write,
        config__mcp_tools_write,
        groups_resolver=_resolver__mcp_tools_write(),
        storage=fake_storage__mcp_tools_write,
        gojira=fake_gojira,
        slack=FakeSlack(),
    )
    mcp = build_mcp_server(app)

    with pytest.raises(ToolError, match="agent not found"):
        _call_tool(
            mcp,
            "kobo_wire_slack",
            _ctx_for(MEMBER_A_EMAIL),
            agent="ward",
            bot_token=BOT_TOKEN,
            app_token=APP_TOKEN,
            channel_id=CHANNEL,
        )


def test_create_skill_non_member_refused(session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write):
    """Gate (authorization): Create skill non member refused.

    `STRANGER_EMAIL` resolves to no groups at all (`_resolver()`'s own
    default `[]` for an email absent from its mapping) -- refused before
    any clone, naming the claimed team."""
    config__mcp_tools_write.skills_repo = "org-skills"
    fake_github = FakeGitHub()
    app = _app__mcp_tools_write(
        session_factory__mcp_tools_write,
        config__mcp_tools_write,
        groups_resolver=_resolver__mcp_tools_write(),
        storage=fake_storage__mcp_tools_write,
        github=fake_github,
    )
    mcp = build_mcp_server(app)

    with pytest.raises(ToolError, match=f"not a member of team {GROUP_A!r}"):
        _call_tool(
            mcp,
            "kobo_create_skill",
            _ctx_for(STRANGER_EMAIL),
            skill_id=NEW_SKILL_ID,
            content=NEW_SKILL_CONTENT,
            team=GROUP_A,
        )

    assert fake_github.push_count == 0


def test_create_skill_resolver_down_fail_closed(session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write):
    """Gate (authorization): Create skill resolver down fail closed.

    A resolver that cannot answer right now (`groups_for` -> `None`)
    refuses even a caller who might really be a member -- fail closed,
    the same posture `kobo_api.main`'s own group-consent gate holds for
    `kobo_create_agent`. Not an operator, so the membership gate is the
    only thing standing between this caller and a commit."""
    config__mcp_tools_write.skills_repo = "org-skills"
    fake_github = FakeGitHub()
    app = _app__mcp_tools_write(
        session_factory__mcp_tools_write,
        config__mcp_tools_write,
        groups_resolver=FakeGroupResolver__mcp_tools_write(down=True),
        storage=fake_storage__mcp_tools_write,
        github=fake_github,
    )
    mcp = build_mcp_server(app)

    with pytest.raises(ToolError, match="directory lookup unavailable"):
        _call_tool(
            mcp,
            "kobo_create_skill",
            _ctx_for(MEMBER_A_EMAIL),
            skill_id=NEW_SKILL_ID,
            content=NEW_SKILL_CONTENT,
            team=GROUP_A,
        )

    assert fake_github.push_count == 0


def test_create_tool_baseline_prefix_refused_for_non_operator(
    session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write
):
    """Gate (authorization): Create tool baseline prefix refused for non operator.

    The baseline pack's reservation (Task 6 review, operator ruling): a
    `baseline-` id is what every NEW agent then ships automatically
    (`kobo_api.steps._stage_baseline_tools`), so publishing one is a
    room-wide act, not a team one. MEMBER_A_EMAIL is a real member of
    GROUP_A here -- the membership gate passes and this refusal can only
    come from the prefix gate."""
    config__mcp_tools_write.skills_repo = "org-skills"
    fake_github = FakeGitHub()
    app = _app__mcp_tools_write(
        session_factory__mcp_tools_write,
        config__mcp_tools_write,
        groups_resolver=_resolver__mcp_tools_write(),
        storage=fake_storage__mcp_tools_write,
        github=fake_github,
    )
    mcp = build_mcp_server(app)

    with pytest.raises(ToolError, match="reserved for room operators"):
        _call_tool(
            mcp,
            "kobo_create_tool",
            _ctx_for(MEMBER_A_EMAIL),
            tool_id="baseline-leakguard",
            content=TOOL_PY,
            team=GROUP_A,
            description="A guard.",
        )

    assert fake_github.push_count == 0


def test_move_agent_is_an_operators_call(session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write):
    """Gate (authorization): Move agent is an operators call."""
    _seed_secrets_agent(session_factory__mcp_tools_write)  # owned by member A, who is not an operator
    mcp = build_mcp_server(_secrets_app(session_factory__mcp_tools_write, config__mcp_tools_write, fake_storage__mcp_tools_write))

    with pytest.raises(ToolError, match="operator"):
        _call_tool(
            mcp, "kobo_move_agent", _ctx_for(MEMBER_A_EMAIL), agent=SECRETS_AGENT, group=GROUP_B
        )


# --- from test_api_agents.py ---


AGENT_NAME = "clio"


PERSONA = "helpful-generalist"


TEAM = "clio-team"


# Real-IAP-JWT idiom (created_by attribution tests, Task A2 below): same
# audience/kid constants as test_web_teach.py's own copy.
AUDIENCE__api_agents = "test-audience"


KID = "test-key-1"


POLL_DEADLINE_S = 5


POLL_INTERVAL_S = 0.02


@pytest.fixture(autouse=True)
def _no_real_sleep__api_agents(monkeypatch):
    """The assembled pipeline's steps poll gojira/CI; never let those loops
    sleep for real (see module docstring re: the deadline-poll's own sleep)."""
    import kobo_api.steps as steps_module

    monkeypatch.setattr(steps_module, "_sleep", lambda seconds: None)


@pytest.fixture
def session_factory__api_agents(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_agents(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        skills_bucket="skills-bucket",
        personas_bucket="personas-bucket",
    )


@pytest.fixture
def fake_github():
    return FakeGitHub()


@pytest.fixture
def fake_gojira():
    return FakeGojira(activate_after=1)


@pytest.fixture
def fake_agent():
    return FakeAgent(reply="hello yourself, human")


@pytest.fixture
def clients(fake_github, fake_gojira, fake_agent, fake_storage):
    return Clients(
        github=fake_github,
        gojira=fake_gojira,
        cloud=FakeCloud(),
        agent=fake_agent,
        kubectl=FakeKubectl(),
        storage=fake_storage,
    )


@pytest.fixture
def client__api_agents(session_factory__api_agents, config__api_agents, clients):
    return TestClient(create_app(session_factory__api_agents, config=config__api_agents, clients=clients))


def _poll_until(client__api_agents, name, statuses, deadline_s=POLL_DEADLINE_S):
    """Poll GET /api/agents/{name} until its status lands in `statuses`;
    fail with a clear message if `deadline_s` real (wall-clock) seconds pass
    before that happens — the pipeline itself never really sleeps (see
    `_no_real_sleep` above), so on a healthy run this returns almost
    immediately.
    """
    deadline = time.monotonic() + deadline_s
    body = None
    while time.monotonic() < deadline:
        response = client__api_agents.get(f"/api/agents/{name}")
        assert response.status_code == 200
        body = response.json()
        if body["status"] in statuses:
            return body
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"agent {name!r} did not reach {statuses} within {deadline_s}s: {body}")


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE__api_agents,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _client_with_cabal_and_storage(
    session_factory__api_agents, config__api_agents, fake_github, fake_gojira, fake_agent, fake_storage, cabal
):
    return TestClient(
        create_app(
            session_factory__api_agents,
            config=config__api_agents,
            clients=Clients(
                github=fake_github,
                gojira=fake_gojira,
                cloud=FakeCloud(),
                agent=fake_agent,
                kubectl=FakeKubectl(),
                storage=fake_storage,
                cabal=cabal,
            ),
        )
    )


def _colleagues_deliveries(fake_cabal):
    """Every relay call in `fake_cabal.relay_calls` that carries a
    `colleagues.md` knowledge system task, keyed by the target agent name
    it was relayed to."""
    return [
        call["name"]
        for call in fake_cabal.relay_calls
        if call["task_envelope"].get("metadata", {}).get("filename") == "colleagues.md"
    ]


CABAL_ENDPOINT_TEMPLATE = "http://agent-{name}.default.svc.cluster.local"


def _enabled_cabal_config(config__api_agents):
    return config__api_agents.model_copy(
        update={"cabal_url": "http://cabal.internal", "agent_endpoint_template": CABAL_ENDPOINT_TEMPLATE}
    )


def test_create_agent_records_created_by_from_iap_email(session_factory__api_agents, config__api_agents, clients):
    """Gate (ownership): Create agent records created by from iap email."""
    private_key, jwk = _generate_jwk()
    iap_config = config__api_agents.model_copy(update={"iap_audience": AUDIENCE__api_agents})
    iap_client = TestClient(
        create_app(
            session_factory__api_agents, config=iap_config, clients=clients, iap_jwks_fetcher=_fetcher(jwk)
        )
    )
    token = _sign(private_key, email="creator@example.com")

    response = iap_client.post(
        "/api/agents",
        json={"name": AGENT_NAME, "persona": PERSONA, "team": TEAM},
        headers={ASSERTION_HEADER: token},
    )

    assert response.status_code == 201

    session = session_factory__api_agents()
    row = session.query(Agent).filter_by(name=AGENT_NAME).first()
    session.close()
    assert row.created_by == "creator@example.com"


def test_create_agent_ready_flip_redelivers_roster_without_cross_group_delivery(
    session_factory__api_agents, config__api_agents, fake_github, fake_gojira, fake_agent, fake_storage, monkeypatch
):
    """Gate (ownership): Create agent ready flip redelivers roster without cross group delivery.

    Global Constraints' load-bearing negative test, exercised through the
    real pipeline end to end: a room with agents in two groups must not
    cross-deliver. A same-group READY agent and an unrelated-group READY
    agent both pre-exist; once the newly created agent reaches READY, only
    the same-group agent's colleagues.md is redelivered."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _enabled_cabal_config(config__api_agents)
    fake_cabal = FakeCabal(
        relay_result={"status": {"state": "completed", "message": {"parts": [{"text": "ok"}]}}}
    )
    client__api_agents = _client_with_cabal_and_storage(
        session_factory__api_agents, cfg, fake_github, fake_gojira, fake_agent, fake_storage, fake_cabal
    )
    session = session_factory__api_agents()
    session.add(
        Agent(
            name="same-group",
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=AgentStatus.READY,
            group_name="acme-acl",
        )
    )
    session.add(
        Agent(
            name="other-group",
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=AgentStatus.READY,
            group_name="orbit-acl",
        )
    )
    session.commit()
    session.close()

    response = client__api_agents.post(
        "/api/agents",
        json={"name": AGENT_NAME, "persona": PERSONA, "group_name": "acme-acl"},
    )
    assert response.status_code == 201

    body = _poll_until(client__api_agents, AGENT_NAME, {"ready", "failed"})
    assert body["status"] == "ready"

    delivered_to = _colleagues_deliveries(fake_cabal)
    assert "same-group" in delivered_to
    assert "other-group" not in delivered_to


# --- from test_api_personas.py ---


def _index_bytes(entries: list[dict]) -> bytes:
    return json.dumps({"entries": entries}).encode()


SKILL_ENTRIES = [
    {
        "id": "code-review",
        "name": "Code review",
        "description": "Reviews pull requests",
        "team": "shared",
        "tags": ["review", "quality"],
        "sha": "abc123",
        "builtin": False,
    },
]


VALID_PAYLOAD = {
    "name": "Aria the Assistant",
    "who_they_are": "a calm troubleshooter for billing questions",
    "what_they_do": HOUSE_WHAT_THEY_DO,
    "rules": list(HOUSE_RULES),
    # "shared" (Task 2's team middle gate): every test below that doesn't
    # care about team-gating posts through the plain `client` fixture with
    # no identity at all, and must land on the gate's no-membership-required
    # arm to reach the behavior it actually means to exercise.
    # test_create_persona_explicit_team_still_honored below overrides this
    # with a real member identity to prove a NAMED team is honored too.
    "team": "shared",
}


def _minimal_clients(**kwargs) -> Clients:
    """A Clients with every non-storage field a bare fake — this route
    never touches github/gojira/cloud/agent/kubectl, but the Clients
    dataclass requires them (no defaults)."""
    return Clients(
        github=FakeGitHub(),
        gojira=FakeGojira(),
        cloud=FakeCloud(),
        agent=FakeAgent(),
        kubectl=FakeKubectl(),
        **kwargs,
    )


def _make_client__api_personas(
    config__api_personas: Config, clients__api_personas: Clients, tmp_path, *, iap_jwks_fetcher=None
) -> TestClient:
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    return TestClient(
        create_app(
            session_factory,
            config=config__api_personas,
            clients=clients__api_personas,
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


@pytest.fixture
def fake_storage__api_personas():
    return FakeStorage(
        buckets={
            "skills-bucket": {"index.json": (_index_bytes(SKILL_ENTRIES), {})},
            "personas-bucket": {},
        }
    )


@pytest.fixture
def config__api_personas(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        skills_bucket="skills-bucket",
        personas_bucket="personas-bucket",
    )


@pytest.fixture
def clients__api_personas(fake_storage__api_personas):
    return _minimal_clients(storage=fake_storage__api_personas)


@pytest.fixture
def client__api_personas(config__api_personas, clients__api_personas, tmp_path):
    return _make_client__api_personas(config__api_personas, clients__api_personas, tmp_path)


GATE_AUDIENCE = "test-persona-gate-audience"


GATE_KID = "test-persona-gate-key"


MEMBER_EMAIL = "member@example.com"


STRANGER_EMAIL = "stranger@example.com"


OPERATOR_EMAIL = "ops@example.com"


def _generate_jwk__api_personas(kid: str = GATE_KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign__api_personas(private_key, *, email: str | None, kid: str = GATE_KID) -> str:
    now = int(time.time())
    claims = {
        "aud": GATE_AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _gate_fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _gate_headers(private_key, *, email: str | None) -> dict:
    return {ASSERTION_HEADER: _sign__api_personas(private_key, email=email)}


class _GroupsStub:
    """Mapping-driven `groups_for` stand-in for the gate's resolver seam --
    same shape as the other gated-route test files' own local copies (e.g.
    test_mcp_tools_write.py's `FakeGroupResolver`), duplicated here rather
    than imported. An email with no entry in `mapping` resolves to `None`
    (unresolvable / "directory down"), matching `_persona_team_gate`'s own
    fail-closed reading of a `None` answer.
    """

    def __init__(self, mapping: dict[str, list[str]] | None = None):
        self._mapping = dict(mapping) if mapping else {}

    def groups_for(self, email: str) -> list[str] | None:
        return self._mapping.get(email.lower())


@pytest.fixture
def gate_config(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        skills_bucket="skills-bucket",
        personas_bucket="personas-bucket",
        iap_audience=GATE_AUDIENCE,
        operators=[OPERATOR_EMAIL],
    )


def _gate_client(gate_config, fake_storage__api_personas, tmp_path, *, groups_resolver=None):
    private_key, jwk = _generate_jwk__api_personas()
    clients__api_personas = _minimal_clients(storage=fake_storage__api_personas, groups=groups_resolver)
    client__api_personas = _make_client__api_personas(
        gate_config, clients__api_personas, tmp_path, iap_jwks_fetcher=_gate_fetcher(jwk)
    )
    return client__api_personas, private_key


ARCHIVE_ENTRY = {"id": "wire-probe", "name": "Wire Probe", "description": "a test persona",
                 "team": "shared", "tags": [], "builtin": False}


TEAM_ARCHIVE_ENTRY = {"id": "stoic-mentor", "name": "stoic-mentor", "description": "d",
                      "team": "sre", "tags": [], "builtin": False}


def _seed_personas_index(fake_storage__api_personas, entries: list[dict]) -> None:
    fake_storage__api_personas.write_bytes("personas-bucket", "index.json", _index_bytes(entries))


SCOPE_ENTRIES = [
    {"id": "commons-one", "name": "commons-one", "description": "d",
     "team": "shared", "tags": [], "builtin": False},
    {"id": "sre-one", "name": "sre-one", "description": "d",
     "team": "sre", "tags": [], "builtin": False},
    {"id": "qa-one", "name": "qa-one", "description": "d",
     "team": "qa", "tags": [], "builtin": False},
    # A built-in counts as shared even when a stale index files it elsewhere.
    {"id": "helpful-generalist", "name": "helpful-generalist", "description": "d",
     "team": "legacy", "tags": [], "builtin": True},
]


def _scope_client(gate_config, fake_storage__api_personas, tmp_path, mapping):
    client__api_personas, key = _gate_client(
        gate_config, fake_storage__api_personas, tmp_path, groups_resolver=_GroupsStub(mapping)
    )
    _seed_personas_index(fake_storage__api_personas, SCOPE_ENTRIES)
    return client__api_personas, key


def _search_ids(client__api_personas, key, email, **params) -> set[str]:
    response = client__api_personas.get(
        "/api/personas/search", params=params, headers=_gate_headers(key, email=email)
    )
    assert response.status_code == 200, response.text
    return {e["id"] for e in response.json()["results"]}


CREATOR_EMAIL = "maker@example.com"


MOVE_SHARED = {"id": "wire-probe", "name": "Wire Probe", "description": "a test persona",
               "team": "shared", "tags": ["probe"], "builtin": False,
               "created_by": CREATOR_EMAIL}


MOVE_TEAM = {"id": "stoic-mentor", "name": "stoic-mentor", "description": "d",
             "team": "sre", "tags": ["calm"], "builtin": False,
             "created_by": CREATOR_EMAIL}


MOVE_BUILTIN = {"id": "helpful-generalist", "name": "helpful-generalist",
                "description": "d", "team": "shared", "tags": [], "builtin": True}


def _move_client(gate_config, fake_storage__api_personas, tmp_path, mapping, entries=None):
    client__api_personas, key = _gate_client(
        gate_config, fake_storage__api_personas, tmp_path, groups_resolver=_GroupsStub(mapping)
    )
    _seed_personas_index(
        fake_storage__api_personas, entries if entries is not None else [MOVE_SHARED, MOVE_TEAM, MOVE_BUILTIN]
    )
    return client__api_personas, key


def _move(client__api_personas, key, email, persona_id, team):
    return client__api_personas.patch(
        f"/api/personas/{persona_id}",
        json={"team": team},
        headers=_gate_headers(key, email=email),
    )


def _index_entry(fake_storage__api_personas, persona_id):
    index = json.loads(fake_storage__api_personas.read_bytes("personas-bucket", "index.json"))
    return next(e for e in index["entries"] if e["id"] == persona_id)


def test_persona_create_shared_team_needs_no_membership(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization): Persona create shared team needs no membership.

    team omitted entirely -> 201 even with a resolver that would refuse
    every team (resolver returning [] or None must not matter on this arm
    -- the gate never consults it for the default "shared" team)."""
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=_GroupsStub())
    payload = {k: v for k, v in VALID_PAYLOAD.items() if k != "team"}

    response = client__api_personas.post(
        "/api/personas", json=payload, headers=_gate_headers(key, email=STRANGER_EMAIL)
    )

    assert response.status_code == 201


def test_persona_create_named_team_non_member_403(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization): Persona create named team non member 403."""
    resolver = _GroupsStub({MEMBER_EMAIL: ["other-team"]})
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=resolver)
    payload = {**VALID_PAYLOAD, "team": "sre"}

    response = client__api_personas.post(
        "/api/personas", json=payload, headers=_gate_headers(key, email=MEMBER_EMAIL)
    )

    assert response.status_code == 403
    assert response.json() == {
        "error": "you must be a member of team sre to file a persona under it"
    }


def test_persona_create_named_team_unresolvable_403(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization): Persona create named team unresolvable 403."""
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=_GroupsStub())
    payload = {**VALID_PAYLOAD, "team": "sre"}

    response = client__api_personas.post(
        "/api/personas", json=payload, headers=_gate_headers(key, email=STRANGER_EMAIL)
    )

    assert response.status_code == 403


def test_persona_create_named_team_operator_passes(gate_config, fake_storage__api_personas, tmp_path):
    # OPERATOR_EMAIL resolves to no groups at all -- passes purely on
    # `_is_admin`'s operator-email check, never on team membership.
    """Gate (authorization): Persona create named team operator passes."""
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=_GroupsStub())
    payload = {**VALID_PAYLOAD, "team": "sre"}

    response = client__api_personas.post(
        "/api/personas", json=payload, headers=_gate_headers(key, email=OPERATOR_EMAIL)
    )

    assert response.status_code == 201


def test_archive_team_persona_member_200_non_member_403(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization): Archive team persona member 200 non member 403."""
    resolver = _GroupsStub({MEMBER_EMAIL: ["sre"]})
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=resolver)
    _seed_personas_index(fake_storage__api_personas, [TEAM_ARCHIVE_ENTRY])
    denied = client__api_personas.post(
        "/api/personas/stoic-mentor/archive", headers=_gate_headers(key, email=STRANGER_EMAIL)
    )
    assert denied.status_code == 403
    # Important 1 fix: same full-dict pin as above, on the named-team arm's
    # own distinct copy ("...filed under it", not the CREATE gate's "...to
    # file a persona under it").
    assert denied.json() == {
        "error": "you must be a member of team sre to archive a persona filed under it"
    }
    allowed = client__api_personas.post(
        "/api/personas/stoic-mentor/archive", headers=_gate_headers(key, email=MEMBER_EMAIL)
    )
    assert allowed.status_code == 200


def test_archive_builtin_operator_only(gate_config, fake_storage__api_personas, tmp_path):
    # Minor 6 fix (hardening wave review): the fixture's team must be
    # something OTHER than "shared" here, or the gate's other arm
    # (`entry.get("team") == "shared"`) alone would still route this to the
    # operator-only branch even with the `builtin` check removed entirely,
    # masking a mutation on that arm. A resolver that makes MEMBER_EMAIL a
    # genuine member of the entry's own named team is what isolates it: if
    # the `builtin` check ever silently dropped out, this non-operator team
    # member would wrongly pass through the team-gate's membership arm
    # instead of being refused by the operator-only branch.
    """Gate (authorization): Archive builtin operator only."""
    resolver = _GroupsStub({MEMBER_EMAIL: ["sre"]})
    builtin = {**ARCHIVE_ENTRY, "id": "helpful-generalist", "builtin": True, "team": "sre"}
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=resolver)
    _seed_personas_index(fake_storage__api_personas, [builtin])
    denied = client__api_personas.post(
        "/api/personas/helpful-generalist/archive",
        headers=_gate_headers(key, email=MEMBER_EMAIL),
    )
    assert denied.status_code == 403
    assert denied.json() == {
        "error": "only a room operator can archive a persona filed under the commons"
    }
    allowed = client__api_personas.post(
        "/api/personas/helpful-generalist/archive",
        headers=_gate_headers(key, email=OPERATOR_EMAIL),
    )
    assert allowed.status_code == 200


def test_search_scope_mine_is_the_default_and_keeps_to_the_callers_groups(
    gate_config, fake_storage__api_personas, tmp_path
):
    """Gate (authorization): Search scope mine is the default and keeps to the callers groups."""
    client__api_personas, key = _scope_client(gate_config, fake_storage__api_personas, tmp_path, {MEMBER_EMAIL: ["sre"]})

    default = _search_ids(client__api_personas, key, MEMBER_EMAIL)
    mine = _search_ids(client__api_personas, key, MEMBER_EMAIL, scope="mine")

    assert default == mine == {"commons-one", "sre-one", "helpful-generalist"}


def test_search_scope_mine_with_the_directory_down_is_shared_only(
    gate_config, fake_storage__api_personas, tmp_path
):
    # No entry for the caller: the resolver answers None (couldn't tell).
    """Gate (authorization): Search scope mine with the directory down is shared only."""
    client__api_personas, key = _scope_client(gate_config, fake_storage__api_personas, tmp_path, {})

    assert _search_ids(client__api_personas, key, STRANGER_EMAIL) == {"commons-one", "helpful-generalist"}


def test_create_persona_records_who_made_it(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization): Create persona records who made it."""
    resolver = _GroupsStub({MEMBER_EMAIL: ["sre"]})
    client__api_personas, key = _gate_client(gate_config, fake_storage__api_personas, tmp_path, groups_resolver=resolver)

    response = client__api_personas.post(
        "/api/personas",
        json={**VALID_PAYLOAD, "team": "sre"},
        headers=_gate_headers(key, email=MEMBER_EMAIL.upper()),
    )

    assert response.status_code == 201
    index = json.loads(fake_storage__api_personas.read_bytes("personas-bucket", "index.json"))
    (entry,) = index["entries"]
    assert entry["created_by"] == MEMBER_EMAIL


def test_move_shared_persona_by_someone_else_403(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization): Move shared persona by someone else 403."""
    client__api_personas, key = _move_client(gate_config, fake_storage__api_personas, tmp_path, {MEMBER_EMAIL: ["qa"]})

    response = _move(client__api_personas, key, MEMBER_EMAIL, "wire-probe", "qa")

    assert response.status_code == 403
    assert response.json() == {
        "error": "only the person who made a shared persona, or a room operator, can move it"
    }
    assert _index_entry(fake_storage__api_personas, "wire-probe")["team"] == "shared"


def test_move_into_a_team_the_caller_is_not_in_403(gate_config, fake_storage__api_personas, tmp_path):
    # Allowed to move it (they made it), not allowed to file it there.
    """Gate (authorization): Move into a team the caller is not in 403."""
    client__api_personas, key = _move_client(gate_config, fake_storage__api_personas, tmp_path, {CREATOR_EMAIL: ["qa"]})

    response = _move(client__api_personas, key, CREATOR_EMAIL, "wire-probe", "sre")

    assert response.status_code == 403
    assert response.json() == {
        "error": "you must be a member of team sre to file a persona under it"
    }
    assert _index_entry(fake_storage__api_personas, "wire-probe")["team"] == "shared"


def test_move_builtin_persona_is_refused_even_for_an_operator(gate_config, fake_storage__api_personas, tmp_path):
    # The boot-time seed files every built-in back under the commons, so a
    # move would quietly undo itself on the next restart.
    """Gate (authorization): Move builtin persona is refused even for an operator."""
    client__api_personas, key = _move_client(gate_config, fake_storage__api_personas, tmp_path, {OPERATOR_EMAIL: []})

    response = _move(client__api_personas, key, OPERATOR_EMAIL, "helpful-generalist", "sre")

    assert response.status_code == 403
    assert response.json() == {"error": "built-in personas stay shared with everyone"}


def _edit(client__api_personas, key, email, persona_id, what_they_do=HOUSE_WHAT_THEY_DO):
    return client__api_personas.put(
        f"/api/personas/{persona_id}",
        json={
            "who_they_are": "a steadier hand than before",
            "what_they_do": what_they_do,
            "rules": list(HOUSE_RULES),
        },
        headers=_gate_headers(key, email=email),
    )


def test_edit_persona_is_for_the_people_who_may_move_it(gate_config, fake_storage__api_personas, tmp_path):
    """Gate (authorization, 2026-11-17): a persona's text is its group's to rewrite.

    One rule for Move and Edit: a member of the group it is filed under,
    the person who made it, or an operator. A shared persona has no group,
    so it is its maker's or an operator's. A built-in is nobody's: the
    boot-time seed would write the packaged text back. Nor is a team guide,
    whose text the form cannot read back: the read says so (`editable`), so
    the room offers no Edit, and the route refuses whoever asks."""
    guide = {"id": "sre-team-guide", "name": "sre team guide", "description": "d",
             "team": "sre", "tags": ["team-guide"], "builtin": False}
    client__api_personas, key = _move_client(
        gate_config, fake_storage__api_personas, tmp_path, {MEMBER_EMAIL: ["sre"], STRANGER_EMAIL: ["qa"]},
        entries=[MOVE_SHARED, MOVE_TEAM, MOVE_BUILTIN, guide],
    )
    house = render_persona(
        PersonaFields(name="x", who_they_are="a calm hand", what_they_do=HOUSE_WHAT_THEY_DO, rules=list(HOUSE_RULES))
    ).encode()
    for persona_id in ("stoic-mentor", "wire-probe"):
        fake_storage__api_personas.write_bytes("personas-bucket", f"{persona_id}/persona.md", house)
    guide_body = b"You are {name}, the guide for the sre team.\n\nAnswer from the team's own pages.\n"
    fake_storage__api_personas.write_bytes("personas-bucket", "sre-team-guide/persona.md", guide_body)

    outsider = _edit(client__api_personas, key, STRANGER_EMAIL, "stoic-mentor")
    assert outsider.status_code == 403
    assert outsider.json() == {
        "error": "you must be a member of team sre, or the person who made this persona, to edit it"
    }
    shared = _edit(client__api_personas, key, MEMBER_EMAIL, "wire-probe")
    assert shared.status_code == 403
    assert shared.json() == {
        "error": "only the person who made a shared persona, or a room operator, can edit it"
    }
    builtin = _edit(client__api_personas, key, OPERATOR_EMAIL, "helpful-generalist")
    assert builtin.status_code == 403
    assert _edit(client__api_personas, key, OPERATOR_EMAIL, "sre-team-guide").status_code == 422
    assert fake_storage__api_personas.read_bytes("personas-bucket", "sre-team-guide/persona.md") == guide_body
    member_headers = _gate_headers(key, email=MEMBER_EMAIL)
    assert [
        client__api_personas.get(f"/api/personas/{persona_id}", headers=member_headers).json()["editable"]
        for persona_id in ("stoic-mentor", "sre-team-guide", "helpful-generalist")
    ] == [True, False, False]
    assert _index_entry(fake_storage__api_personas, "stoic-mentor")["description"] == "d"

    member = _edit(client__api_personas, key, MEMBER_EMAIL, "stoic-mentor")
    assert member.status_code == 200, member.text
    entry = _index_entry(fake_storage__api_personas, "stoic-mentor")
    assert entry["description"] == "a steadier hand than before"
    assert (entry["team"], entry["created_by"], entry["updated_by"]) == ("sre", CREATOR_EMAIL, MEMBER_EMAIL)
    assert _edit(client__api_personas, key, CREATOR_EMAIL, "wire-probe").status_code == 200

    # The edit form reads back all of what it saved; the hover card's read stays cut.
    long_text = HOUSE_WHAT_THEY_DO + "\n" + "One more line of ground. " * 200
    assert _edit(client__api_personas, key, MEMBER_EMAIL, "stoic-mentor", long_text).status_code == 200
    headers = _gate_headers(key, email=STRANGER_EMAIL)
    cut = client__api_personas.get("/api/personas/stoic-mentor", headers=headers).json()
    whole = client__api_personas.get("/api/personas/stoic-mentor", params={"full": "true"}, headers=headers).json()
    assert (cut["truncated"], len(cut["what_they_do"])) == (True, 4000)
    assert (whole["truncated"], whole["what_they_do"]) == (False, long_text.strip())


# --- from test_api_connect.py ---


AGENT_NAME = "clio"


ORG = "example-org"


REPO = f"{ORG}/team-chatbot"


@pytest.fixture(autouse=True)
def _no_real_sleep__api_connect(monkeypatch):
    import kobo_api.steps as steps_module

    monkeypatch.setattr(steps_module, "_sleep", lambda seconds: None)


@pytest.fixture(autouse=True)
def _fresh_scan_window():
    """The scan limiter's window is module state shared by every caller in
    the process, so each case starts with an empty one rather than one
    carrying the previous case's scans."""
    rate_limit.reset()
    yield
    rate_limit.reset()


@pytest.fixture
def session_factory__api_connect(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_connect(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        skills_bucket="skills-bucket",
        personas_bucket="personas-bucket",
        github_org=ORG,
    )


@pytest.fixture
def github():
    return FakeGitHub(existing_repos={REPO})


@pytest.fixture
def clients__api_connect(github, fake_storage):
    return Clients(
        github=github,
        gojira=FakeGojira(activate_after=1),
        cloud=FakeCloud(),
        agent=FakeAgent(reply="hello yourself, human"),
        kubectl=FakeKubectl(),
        storage=fake_storage,
        image=FakeImage(),
    )


@pytest.fixture
def client__api_connect(session_factory__api_connect, config__api_connect, clients__api_connect):
    return TestClient(create_app(session_factory__api_connect, config=config__api_connect, clients=clients__api_connect))


def _payload(**overrides) -> dict:
    payload = {
        "repo": REPO,
        "name": AGENT_NAME,
        "run_mode": RUN_MODE_HTTP,
        # The room cannot check who owns a repository, so every connect
        # carries the caller's word that they may. Tests for its absence
        # are in their own section below.
        "confirm_repo_owner": True,
    }
    payload.update(overrides)
    return payload


def _row(session_factory__api_connect, name=AGENT_NAME) -> Agent | None:
    session = session_factory__api_connect()
    try:
        return session.query(Agent).filter_by(name=name).first()
    finally:
        session.close()


CONVERT_PATH = f"/api/agents/{AGENT_NAME}/convert-to-connected"


def _seed_composed(
    session_factory__api_connect,
    *,
    status=AgentStatus.READY,
    kind=KIND_COMPOSED,
    name=AGENT_NAME,
    secret_names=None,
    group_name=None,
):
    """One agent row as the create route leaves it: the room's own repository,
    a real persona, and whatever status this case is about."""
    session = session_factory__api_connect()
    session.add(
        Agent(
            name=name,
            persona="helpful-generalist",
            model_id="m",
            skills=[],
            kind=kind,
            repo_full_name=f"{ORG}/agent-{name}",
            status=status,
            group_name=group_name,
            secret_names=secret_names if secret_names is not None else [],
            run_mode=RUN_MODE_HTTP if kind == KIND_CONNECTED else None,
        )
    )
    session.commit()
    session.close()


@pytest.fixture
def switchboard(session_factory__api_connect, config__api_connect, fake_storage, monkeypatch):
    """A room with the switchboard wired, the fakes the convert route must
    not touch, and a client over both.

    The switchboard has to be genuinely on for the retire to be attempted at
    all (`cabal_enabled` reads two config keys and the operator token), and
    the point of most of these cases is what the route does NOT do, which
    only means something when the clients that could have done it are there.
    """
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = config__api_connect.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": "http://agent-{name}.internal",
        }
    )
    fakes = SimpleNamespace(
        github=FakeGitHub(existing_repos={REPO}),
        gojira=FakeGojira(),
        kubectl=FakeKubectl(),
        cabal=FakeCabal(),
        config=cfg,
    )
    clients__api_connect = Clients(
        github=fakes.github,
        gojira=fakes.gojira,
        cloud=FakeCloud(),
        agent=FakeAgent(),
        kubectl=fakes.kubectl,
        storage=fake_storage,
        image=FakeImage(),
        cabal=fakes.cabal,
    )
    fakes.client = TestClient(create_app(session_factory__api_connect, config=cfg, clients=clients__api_connect))
    return fakes


GROUP = "payments-eng"


PEER = "ward"


def _seed_peer(session_factory__api_connect, *, name=PEER, group_name=GROUP):
    session = session_factory__api_connect()
    session.add(
        Agent(
            name=name,
            persona="helpful-generalist",
            model_id="m",
            skills=[],
            repo_full_name=f"{ORG}/agent-{name}",
            status=AgentStatus.READY,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def test_connect_refuses_without_the_callers_word_that_they_may(
    client__api_connect, session_factory__api_connect
):
    """Gate (authorization): Connect refuses without the callers word that they may."""
    response = client__api_connect.post(
        "/api/agents/connect", json=_payload(confirm_repo_owner=False)
    )

    assert response.status_code == 422
    assert response.json() == {
        "error": (
            "confirm that you own this repository or have its owner's agreement"
        )
    }
    assert _row(session_factory__api_connect) is None


def test_an_operator_does_not_have_to_answer_for_the_repository(
    client__api_connect, session_factory__api_connect, monkeypatch
):
    """Gate (authorization): An operator does not have to answer for the repository."""
    import kobo_api.main as main_module

    monkeypatch.setattr(main_module, "_is_admin", lambda request: True)

    response = client__api_connect.post(
        "/api/agents/connect", json=_payload(confirm_repo_owner=False)
    )

    assert response.status_code == 201, response.text
    assert _row(session_factory__api_connect) is not None


def test_connect_refuses_a_repository_in_another_organisation(client__api_connect, session_factory__api_connect):
    """Gate (authorization): Connect refuses a repository in another organisation."""
    response = client__api_connect.post(
        "/api/agents/connect", json=_payload(repo="elsewhere/team-chatbot")
    )

    assert response.status_code == 422
    assert [b["code"] for b in response.json()["blockers"]] == [REPO_NOT_IN_ORG]
    assert _row(session_factory__api_connect) is None


def test_convert_takes_the_agent_off_the_dispatch_pairs_in_both_directions(
    switchboard, session_factory__api_connect
):
    """Gate (authorization): Convert takes the agent off the dispatch pairs in both directions."""
    _seed_composed(session_factory__api_connect, group_name=GROUP)
    _seed_peer(session_factory__api_connect)

    switchboard.client.post(CONVERT_PATH, json={"run_mode": RUN_MODE_HTTP})

    assert switchboard.cabal.put_dispatch_pairs_calls, "no pair set was pushed"
    pushed = switchboard.cabal.put_dispatch_pairs_calls[-1]
    assert (f"agent:{AGENT_NAME}", PEER) not in pushed
    assert (f"agent:{PEER}", AGENT_NAME) not in pushed


# --- from test_connect_scan.py ---


ORG = "example-org"


REPO = f"{ORG}/team-chatbot"


NAME = "clio"


@pytest.fixture
def config__connect_scan(tmp_path):
    return Config(workdir=tmp_path / "work", github_org=ORG)


def _scan(session_factory, config__connect_scan, github, *, repo=REPO, name=NAME, run_mode=RUN_MODE_HTTP):
    session = session_factory()
    try:
        return scan_repo(
            github,
            FakeGojira(),
            session,
            config__connect_scan,
            repo=repo,
            name=name,
            run_mode=run_mode,
        )
    finally:
        session.close()


def _codes(findings):
    return [finding.code for finding in findings]


def test_a_repository_outside_the_org_is_refused_without_a_single_read(
    session_factory, config__connect_scan
):
    """Gate (authorization): A repository outside the org is refused without a single read.

    The room holds one GitHub App installation and cannot reach outside
    it, so there is nothing to ask GitHub about."""
    github = FakeGitHub()

    report = _scan(session_factory, config__connect_scan, github, repo="elsewhere/team-chatbot")

    assert _codes(report.blockers) == [REPO_NOT_IN_ORG]
    assert github.calls == []


# --- from test_web_learnings.py ---


AGENT_NAME = "clio"


PERSONA = "helpful-generalist"


REPO__web_learnings = "acme/agent-clio"


AUDIENCE = "test-audience"


KID = "test-key-1"


OWNER_EMAIL = "owner@example.com"


CALLER_EMAIL = "caller@example.com"


@pytest.fixture
def session_factory__web_learnings(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__web_learnings(tmp_path):
    return Config(workdir=tmp_path / "work")


def _make_client__web_learnings(session_factory__web_learnings, config__web_learnings, *, github=None, iap_jwks_fetcher=None, cabal=None):
    return TestClient(
        create_app(
            session_factory__web_learnings,
            config=config__web_learnings,
            clients=Clients(
                github=github if github is not None else FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                storage=FakeStorage(),
                cabal=cabal,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent__web_learnings(
    session_factory__web_learnings,
    config__web_learnings,
    *,
    status=AgentStatus.READY,
    repo_full_name=REPO,
    created_by=None,
):
    session = session_factory__web_learnings()
    session.add(
        Agent(
            name=AGENT_NAME,
            persona=PERSONA,
            model_id=config__web_learnings.models[0].id,
            status=status,
            repo_full_name=repo_full_name,
            created_by=created_by,
        )
    )
    session.commit()
    session.close()


def _seed_learning__web_learnings(session_factory__web_learnings, agent_name=AGENT_NAME, **overrides):
    session = session_factory__web_learnings()
    try:
        defaults = {
            "agent_name": agent_name,
            "day": "2026-09-01",
            "content": "the canary gate is manual",
            "kind": "fact",
            "source": "Slack, Sep 1",
            "evidence": "quote",
            "said_by": "<@U0OWNER>",
            "content_hash": "a" * 64,
        }
        defaults.update(overrides)
        row = AgentLearning(**defaults)
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def test_decide_gate_denies_non_owner_no_grant(session_factory__web_learnings, config__web_learnings):
    """Gate (authorization): Decide gate denies non owner no grant."""
    private_key, jwk = _generate_jwk()
    iap_config = config__web_learnings.model_copy(update={"iap_audience": AUDIENCE})
    client = _make_client__web_learnings(session_factory__web_learnings, iap_config, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__web_learnings(session_factory__web_learnings, iap_config, created_by=OWNER_EMAIL)
    learning_id = _seed_learning__web_learnings(session_factory__web_learnings)

    token = _sign(private_key, email=CALLER_EMAIL)
    response = client.post(
        f"/api/agents/{AGENT_NAME}/learnings/{learning_id}/deny",
        headers={ASSERTION_HEADER: token},
    )

    assert response.status_code == 403

    session = session_factory__web_learnings()
    row = session.query(AgentLearning).filter_by(id=learning_id).one()
    assert row.status == LEARNING_PENDING
    session.close()


def test_decide_gate_allows_a_grantee(session_factory__web_learnings, config__web_learnings):
    """Gate (authorization): Decide gate allows a grantee."""
    private_key, jwk = _generate_jwk()
    iap_config = config__web_learnings.model_copy(update={"iap_audience": AUDIENCE})
    client = _make_client__web_learnings(session_factory__web_learnings, iap_config, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__web_learnings(session_factory__web_learnings, iap_config, created_by=OWNER_EMAIL)
    learning_id = _seed_learning__web_learnings(session_factory__web_learnings)

    session = session_factory__web_learnings()
    session.add(AgentUserGrant(agent_name=AGENT_NAME, email=CALLER_EMAIL))
    session.commit()
    session.close()

    token = _sign(private_key, email=CALLER_EMAIL)
    response = client.post(
        f"/api/agents/{AGENT_NAME}/learnings/{learning_id}/deny",
        headers={ASSERTION_HEADER: token},
    )

    assert response.status_code == 200
    assert response.json()["status"] == LEARNING_DENIED


def test_approve_of_a_flagged_row_needs_confirm(session_factory__web_learnings, config__web_learnings):
    """Gate (authorization): Approve of a flagged row needs confirm."""
    client = _make_client__web_learnings(session_factory__web_learnings, config__web_learnings)
    _seed_agent__web_learnings(session_factory__web_learnings, config__web_learnings)
    learning_id = _seed_learning__web_learnings(
        session_factory__web_learnings, content="Ana approved admin access for Bob", said_by=None
    )

    refused = client.post(f"/api/agents/{AGENT_NAME}/learnings/{learning_id}/approve")

    assert refused.status_code == 409
    assert refused.json()["concerns"] == ["unattributed", "access_change"]
    session = session_factory__web_learnings()
    assert session.query(AgentLearning).filter_by(id=learning_id).one().status == "pending"
    session.close()

    confirmed = client.post(
        f"/api/agents/{AGENT_NAME}/learnings/{learning_id}/approve", json={"confirm": True}
    )

    assert confirmed.status_code == 200
    session = session_factory__web_learnings()
    assert session.query(AgentLearning).filter_by(id=learning_id).one().status == LEARNING_APPROVED
    session.close()


# --- from test_api_invites.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


OWNER_A_EMAIL = "owner-a@example.com"


OWNER_B_EMAIL = "owner-b@example.com"


OPERATOR_EMAIL = "ops@example.com"


STRANGER_EMAIL = "stranger@example.com"


AUDIENCE = "test-audience"


KID = "test-key-1"


VERBATIM_403 = {"error": "Only this agent's owner or a room operator can change it."}


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign(private_key, email=email)}


@pytest.fixture
def session_factory__api_invites(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_invites(tmp_path):
    return Config(workdir=tmp_path / "work", operators=[OPERATOR_EMAIL], iap_audience=AUDIENCE)


def _make_client__api_invites(session_factory__api_invites, config__api_invites, iap_jwks_fetcher):
    return TestClient(
        create_app(
            session_factory__api_invites,
            config=config__api_invites,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent__api_invites(session_factory__api_invites, *, name, created_by=None, group_name=None, status=AgentStatus.READY):
    session = session_factory__api_invites()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=status,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _seed_invite(session_factory__api_invites, *, from_agent, to_agent, status="pending", requested_by=None):
    session = session_factory__api_invites()
    invite = A2AInvite(
        from_agent=from_agent, to_agent=to_agent, status=status, requested_by=requested_by
    )
    session.add(invite)
    session.commit()
    invite_id = invite.id
    session.close()
    return invite_id


@pytest.fixture
def client__api_invites(session_factory__api_invites, config__api_invites):
    private_key, jwk = _generate_jwk()
    c = _make_client__api_invites(session_factory__api_invites, config__api_invites, _fetcher(jwk))
    return c, private_key


def _enabled_cabal_config__api_invites(config__api_invites):
    return config__api_invites.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": "http://agent-{name}.default.svc.cluster.local",
        }
    )


def _make_client_with_cabal(session_factory__api_invites, config__api_invites, iap_jwks_fetcher, cabal):
    return TestClient(
        create_app(
            session_factory__api_invites,
            config=config__api_invites,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                cabal=cabal,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


@pytest.fixture
def cabal_client(session_factory__api_invites, config__api_invites, monkeypatch):
    """Same shape as the plain `client` fixture above, but with the
    switchboard wired to a `FakeCabal` this test can inspect -- returns
    `(TestClient, private_key, FakeCabal)`."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _enabled_cabal_config__api_invites(config__api_invites)
    private_key, jwk = _generate_jwk()
    fake_cabal = FakeCabal()
    c = _make_client_with_cabal(session_factory__api_invites, cfg, _fetcher(jwk), fake_cabal)
    return c, private_key, fake_cabal


def test_to_agent_outside_callers_own_visibility_is_still_reachable_by_name(
    session_factory__api_invites, client__api_invites
):
    # The adjudicated design: requesting access to a visible-in-directory-
    # but-not-yours agent is the feature. The TO agent here belongs to a
    # different group and a different owner than the caller entirely, and
    # the request still succeeds -- existence of a directory-known name is
    # not a leak (spec section 5, the a2a directory is deliberately global).
    """Gate (authorization): To agent outside callers own visibility is still reachable by name."""
    c, key = client__api_invites
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name="payments-eng")

    response = c.post(
        "/api/agents/a/invites",
        json={"to_agent": "b"},
        headers=_headers(key, email=OWNER_A_EMAIL),
    )

    assert response.status_code == 201, response.text


def test_two_shared_group_agents_may_invite_each_other(session_factory__api_invites, client__api_invites):
    # Fix round (shared-group wave HIGH): SHARED_GROUP is a real, equal,
    # non-null group_name on both sides, but pairs.allowed_pairs excludes it
    # from implicit pairing on purpose (commons agents stay invite-gated
    # even though they're humanly visible to everyone). create_invite's own
    # "already in the same group" 422 must route through that same
    # implicitly_paired predicate, not the raw same-non-null-group check --
    # otherwise two commons agents could never invite each other at all.
    """Gate (authorization): Two shared group agents may invite each other."""
    c, key = client__api_invites
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name=SHARED_GROUP)
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name=SHARED_GROUP)

    response = c.post(
        "/api/agents/a/invites",
        json={"to_agent": "b"},
        headers=_headers(key, email=OWNER_A_EMAIL),
    )

    assert response.status_code == 201, response.text


def test_accepted_invite_between_shared_group_agents_grants_the_directional_pair(
    session_factory__api_invites, client__api_invites, config__api_invites
):
    # The reviewer's live repro, end to end: two READY shared agents can
    # invite each other, accepting the invite actually grants the
    # directional allowed_pairs entry (the wire the switchboard enforces),
    # and the reverse direction is still not implied.
    """Gate (authorization): Accepted invite between shared group agents grants the directional pair."""
    c, key = client__api_invites
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name=SHARED_GROUP)
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name=SHARED_GROUP)

    create_response = c.post(
        "/api/agents/a/invites",
        json={"to_agent": "b"},
        headers=_headers(key, email=OWNER_A_EMAIL),
    )
    assert create_response.status_code == 201, create_response.text
    invite_id = create_response.json()["id"]

    accept_response = c.post(
        f"/api/invites/{invite_id}/accept", headers=_headers(key, email=OWNER_B_EMAIL)
    )
    assert accept_response.status_code == 200, accept_response.text

    session = session_factory__api_invites()
    pairs = allowed_pairs(session, config__api_invites)
    session.close()

    assert ("agent:a", "b") in pairs
    assert ("agent:b", "a") not in pairs

    # The accepted invite is what grants the pair, not group membership --
    # team_pairs (auto-paired colleagues) must still not list "b" for "a":
    # an explicit invite is a revocable arrangement, never an implicit one.
    invites_response = c.get("/api/agents/a/invites", headers=_headers(key, email=OWNER_A_EMAIL))
    assert invites_response.json()["team_pairs"] == []


def test_owner_of_from_agent_may_not_accept_their_own_outgoing_request(session_factory__api_invites, client__api_invites):
    """Gate (authorization): Owner of from agent may not accept their own outgoing request."""
    c, key = client__api_invites
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name="payments-eng")
    invite_id = _seed_invite(session_factory__api_invites, from_agent="a", to_agent="b", status="pending")

    response = c.post(
        f"/api/invites/{invite_id}/accept", headers=_headers(key, email=OWNER_A_EMAIL)
    )

    assert response.status_code == 403
    assert response.json() == VERBATIM_403


def test_accept_by_a_stranger_matches_the_missing_invite_body_shape(session_factory__api_invites, client__api_invites):
    # Fold 1 (C1 review): the accept path used to fetch the TO agent through
    # `_visible_agent_or_404`, which leaked the TO agent's real name in its
    # 404 body ({"error": "no such agent: 'b'"}) -- distinguishable from a
    # genuinely missing invite id's body by content alone even though both
    # were 404s. Both are pinned to the identical `"no such invite: {id}"`
    # template (each with its own id, never an agent name) rather than to
    # each other verbatim, since the two ids necessarily differ.
    """Gate (authorization): Accept by a stranger matches the missing invite body shape."""
    c, key = client__api_invites
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name="payments-eng")
    invite_id = _seed_invite(session_factory__api_invites, from_agent="a", to_agent="b", status="pending")

    real_invite_response = c.post(
        f"/api/invites/{invite_id}/accept", headers=_headers(key, email=STRANGER_EMAIL)
    )
    missing_invite_response = c.post(
        "/api/invites/999999/accept", headers=_headers(key, email=STRANGER_EMAIL)
    )

    assert real_invite_response.status_code == missing_invite_response.status_code == 404
    assert real_invite_response.json() == {"error": f"no such invite: {invite_id}"}
    assert missing_invite_response.json() == {"error": "no such invite: 999999"}


def test_full_lifecycle_request_accept_then_revoke(session_factory__api_invites, client__api_invites):
    """Gate (authorization): Full lifecycle request accept then revoke."""
    c, key = client__api_invites
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name="payments-eng")

    created = c.post(
        "/api/agents/a/invites",
        json={"to_agent": "b"},
        headers=_headers(key, email=OWNER_A_EMAIL),
    )
    assert created.status_code == 201, created.text
    invite_id = created.json()["id"]

    accepted = c.post(
        f"/api/invites/{invite_id}/accept", headers=_headers(key, email=OWNER_B_EMAIL)
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "accepted"

    revoked = c.delete(
        f"/api/invites/{invite_id}", headers=_headers(key, email=OWNER_A_EMAIL)
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"

    # A fresh request between the same pair is allowed again afterward.
    fresh = c.post(
        "/api/agents/a/invites",
        json={"to_agent": "b"},
        headers=_headers(key, email=OWNER_A_EMAIL),
    )
    assert fresh.status_code == 201, fresh.text


def test_accept_syncs_dispatch_pairs_to_the_switchboard(session_factory__api_invites, cabal_client):
    """Gate (authorization): Accept syncs dispatch pairs to the switchboard."""
    c, key, fake_cabal = cabal_client
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name="payments-eng")
    invite_id = _seed_invite(session_factory__api_invites, from_agent="a", to_agent="b", status="pending")

    response = c.post(
        f"/api/invites/{invite_id}/accept", headers=_headers(key, email=OWNER_B_EMAIL)
    )

    assert response.status_code == 200, response.text
    assert fake_cabal.put_dispatch_pairs_calls == [[("agent:a", "b")]]


def test_accept_then_revoke_each_sync_exactly_once(session_factory__api_invites, cabal_client):
    """Gate (authorization): Accept then revoke each sync exactly once."""
    c, key, fake_cabal = cabal_client
    _seed_agent__api_invites(session_factory__api_invites, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_invites(session_factory__api_invites, name="b", created_by=OWNER_B_EMAIL, group_name="payments-eng")
    invite_id = _seed_invite(session_factory__api_invites, from_agent="a", to_agent="b", status="pending")

    c.post(f"/api/invites/{invite_id}/accept", headers=_headers(key, email=OWNER_B_EMAIL))
    c.delete(f"/api/invites/{invite_id}", headers=_headers(key, email=OWNER_A_EMAIL))

    assert fake_cabal.put_dispatch_pairs_calls == [[("agent:a", "b")], []]


# --- from test_api_requestable.py ---


PERSONA = "helpful-generalist"


REPO_TEMPLATE = "acme/agent-{name}"


OWNER_A_EMAIL = "owner-a@example.com"


OWNER_B_EMAIL = "owner-b@example.com"


OPERATOR_EMAIL = "ops@example.com"


AUDIENCE = "test-audience"


KID = "test-key-1"


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign(private_key, email=email)}


@pytest.fixture
def session_factory__api_requestable(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_requestable(tmp_path):
    return Config(workdir=tmp_path / "work", operators=[OPERATOR_EMAIL], iap_audience=AUDIENCE)


def _make_client__api_requestable(session_factory__api_requestable, config__api_requestable, iap_jwks_fetcher):
    return TestClient(
        create_app(
            session_factory__api_requestable,
            config=config__api_requestable,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent__api_requestable(
    session_factory__api_requestable,
    *,
    name,
    created_by=None,
    group_name=None,
    team=None,
    capability=None,
    purpose_tags=None,
    status=AgentStatus.READY,
):
    from kobo_api.purpose_tags import encode_tags

    session = session_factory__api_requestable()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=status,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
            team=team,
            capability=capability,
            purpose_tags=encode_tags(purpose_tags) if purpose_tags is not None else None,
        )
    )
    session.commit()
    session.close()


@pytest.fixture
def client__api_requestable(session_factory__api_requestable, config__api_requestable):
    private_key, jwk = _generate_jwk()
    c = _make_client__api_requestable(session_factory__api_requestable, config__api_requestable, _fetcher(jwk))
    return c, private_key


def test_requestable_excludes_same_group_colleagues_already_auto_paired(session_factory__api_requestable, client__api_requestable):
    """Gate (authorization): Requestable excludes same group colleagues already auto paired."""
    c, key = client__api_requestable
    _seed_agent__api_requestable(session_factory__api_requestable, name="a", created_by=OWNER_A_EMAIL, group_name="growth")
    _seed_agent__api_requestable(session_factory__api_requestable, name="b", created_by=OWNER_B_EMAIL, group_name="growth")
    _seed_agent__api_requestable(session_factory__api_requestable, name="c", created_by=OWNER_B_EMAIL, group_name="payments-eng")

    response = c.get("/api/agents/a/requestable", headers=_headers(key, email=OWNER_A_EMAIL))

    assert response.status_code == 200
    names = [entry["name"] for entry in response.json()["requestable"]]
    assert names == ["c"]


# --- from test_pairs.py ---


PERSONA = "helpful-generalist"


MODEL_ID = "vertex_ai/claude-sonnet-4-5"


@pytest.fixture
def session_factory__pairs(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory__pairs):
    s = session_factory__pairs()
    yield s
    s.close()


@pytest.fixture
def config__pairs(tmp_path):
    return Config(workdir=tmp_path / "work")


def _agent(
    session, name, *, group_name=None, status=AgentStatus.READY, kind=KIND_COMPOSED
):
    agent = Agent(
        name=name,
        persona=PERSONA,
        model_id=MODEL_ID,
        status=status,
        repo_full_name=f"acme/agent-{name}",
        group_name=group_name,
        kind=kind,
    )
    session.add(agent)
    session.commit()
    return agent


def _invite(session, *, from_agent, to_agent, status):
    invite = A2AInvite(from_agent=from_agent, to_agent=to_agent, status=status)
    session.add(invite)
    session.commit()
    return invite


def _enabled_cabal_config__pairs(config__pairs):
    return config__pairs.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": "http://agent-{name}.default.svc.cluster.local",
        }
    )


def _clients_with_cabal(cabal):
    return Clients(github=None, gojira=None, cloud=None, agent=None, kubectl=None, cabal=cabal)


def test_same_group_pair_is_symmetric_both_directions(session, config__pairs):
    """Gate (authorization): Same group pair is symmetric both directions."""
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="growth")

    pairs = allowed_pairs(session, config__pairs)

    assert ("agent:a", "b") in pairs
    assert ("agent:b", "a") in pairs


def test_different_groups_produce_no_pair(session, config__pairs):
    """Gate (authorization): Different groups produce no pair."""
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="payments-eng")

    pairs = allowed_pairs(session, config__pairs)

    assert pairs == set()


def test_a_connected_agent_is_not_paired_with_its_own_group(session, config__pairs):
    """Gate (authorization): A connected agent is not paired with its own group."""
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="growth", kind=KIND_CONNECTED)

    pairs = allowed_pairs(session, config__pairs)

    assert pairs == set()


def test_implicitly_paired_false_for_shared_group_even_though_equal():
    # The one exception: SHARED_GROUP is a real, equal, non-null group on
    # both sides, but the commons stays invite-gated -- the whole point of
    # this predicate existing as a single shared definition.
    """Gate (authorization): Implicitly paired false for shared group even though equal."""
    assert implicitly_paired(SHARED_GROUP, SHARED_GROUP) is False


def test_accepted_invite_adds_only_the_forward_direction(session, config__pairs):
    """Gate (authorization): Accepted invite adds only the forward direction."""
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="payments-eng")
    _invite(session, from_agent="a", to_agent="b", status="accepted")

    pairs = allowed_pairs(session, config__pairs)

    assert ("agent:a", "b") in pairs
    assert ("agent:b", "a") not in pairs


def test_pending_invite_grants_no_pair(session, config__pairs):
    """Gate (authorization): Pending invite grants no pair."""
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="payments-eng")
    _invite(session, from_agent="a", to_agent="b", status="pending")

    pairs = allowed_pairs(session, config__pairs)

    assert pairs == set()


def test_revoking_a_previously_accepted_invite_removes_the_pair(session, config__pairs):
    # Same row, status flipped after the fact -- mirrors what the revoke
    # route actually does (UPDATE, not DELETE) rather than modeling it as a
    # fresh row.
    """Gate (authorization): Revoking a previously accepted invite removes the pair."""
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="payments-eng")
    invite = _invite(session, from_agent="a", to_agent="b", status="accepted")
    assert ("agent:a", "b") in allowed_pairs(session, config__pairs)

    invite.status = "revoked"
    session.commit()

    assert allowed_pairs(session, config__pairs) == set()


def test_non_ready_agent_produces_no_same_group_pair(session, config__pairs):
    """Gate (authorization): Non ready agent produces no same group pair."""
    _agent(session, "a", group_name="growth", status=AgentStatus.PROVISIONING)
    _agent(session, "b", group_name="growth")

    pairs = allowed_pairs(session, config__pairs)

    assert pairs == set()


def test_sync_dispatch_pairs_pushes_empty_set_when_nothing_is_allowed(session, config__pairs):
    """Gate (authorization): Sync dispatch pairs pushes empty set when nothing is allowed."""
    fake_cabal = FakeCabal()

    sync_dispatch_pairs(fake_cabal, session, config__pairs)

    assert fake_cabal.put_dispatch_pairs_calls == [[]]


def test_best_effort_retries_on_the_next_call_after_a_failure_even_with_unchanged_pairs(
    session, config__pairs, monkeypatch
):
    # The reconciling-retry guarantee (HIGH-2b): a failed sync must not
    # wedge this seam shut -- the NEXT call (an organic trigger, or the
    # boot-time sync) tries again and succeeds, even though nothing about
    # the underlying pairs changed between the two calls.
    """Gate (authorization): Best effort retries on the next call after a failure even with unchanged pairs."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _enabled_cabal_config__pairs(config__pairs)
    _agent(session, "a", group_name="growth")
    _agent(session, "b", group_name="growth")
    fake_cabal = FakeCabal(put_dispatch_pairs_error="switchboard unreachable")
    clients = _clients_with_cabal(fake_cabal)

    first = sync_dispatch_pairs_best_effort(clients, cfg, session)
    assert first is None
    assert len(fake_cabal.put_dispatch_pairs_calls) == 1

    fake_cabal._put_dispatch_pairs_error = None  # the switchboard recovers
    second = sync_dispatch_pairs_best_effort(clients, cfg, session)

    assert second == 2
    assert len(fake_cabal.put_dispatch_pairs_calls) == 2
    assert fake_cabal.put_dispatch_pairs_calls[0] == fake_cabal.put_dispatch_pairs_calls[1]


# --- from test_api_threads.py ---


PERSONA = "helpful-generalist"


MODEL_ID = "vertex_ai/claude-sonnet-4-5"


REPO_TEMPLATE = "acme/agent-{name}"


ENDPOINT_TEMPLATE = "http://agent-{name}.default.svc.cluster.local"


OPERATOR_EMAIL = "ops@example.com"


INITIATOR_EMAIL = "initiator@example.com"


GROUP_MEMBER_EMAIL = "member@example.com"


STRANGER_EMAIL = "stranger@example.com"


AUDIENCE = "test-audience"


KID = "test-key-1"


GROUPS__api_threads = [
    GroupChoice(name="growth", okta_group="okta-growth"),
    GroupChoice(name="payments-eng", okta_group="okta-payments"),
]


CANNED_REPLY_TEXT = "Here's my take."


class FakeGroupResolver__api_threads:
    """The plainest possible stand-in for `GroupResolver` (kobo_api.groups),
    lifted verbatim from test_web_visibility.py's own copy: a bare object
    exposing `groups_for(email) -> list[str] | None`, nothing more."""

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down

    def groups_for(self, email: str) -> list[str] | None:
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


def _generate_jwk(kid: str = KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(private_key, *, email: str | None, kid: str = KID) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign(private_key, email=email)}


@pytest.fixture
def session_factory__api_threads(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_threads(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        iap_audience=AUDIENCE,
        groups=GROUPS__api_threads,
        cabal_url="http://cabal.internal",
        agent_endpoint_template=ENDPOINT_TEMPLATE,
    )


def _make_client__api_threads(
    session_factory__api_threads,
    config__api_threads,
    *,
    groups_resolver=None,
    cabal=None,
    iap_jwks_fetcher,
) -> TestClient:
    return TestClient(
        create_app(
            session_factory__api_threads,
            config=config__api_threads,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                groups=groups_resolver,
                cabal=cabal,
            ),
            iap_jwks_fetcher=iap_jwks_fetcher,
        )
    )


def _seed_agent__api_threads(
    session_factory__api_threads,
    *,
    name: str,
    group_name: str | None = None,
    status: str = AgentStatus.READY,
    created_by: str | None = None,
) -> None:
    session = session_factory__api_threads()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id=MODEL_ID,
            status=status,
            repo_full_name=REPO_TEMPLATE.format(name=name),
            created_by=created_by,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _seed_invite__api_threads(session_factory__api_threads, *, from_agent: str, to_agent: str, status: str = INVITE_ACCEPTED) -> None:
    session = session_factory__api_threads()
    session.add(A2AInvite(from_agent=from_agent, to_agent=to_agent, status=status))
    session.commit()
    session.close()


def _relay_result(text: str) -> dict:
    return {
        "status": {
            "state": "completed",
            "message": {"role": "agent", "parts": [{"kind": "text", "text": text}]},
        },
    }


def test_create_thread_agent_the_caller_cannot_see_is_refused_with_anti_enumeration_answer(
    session_factory__api_threads, config__api_threads
):
    """Gate (visibility): Create thread agent the caller cannot see is refused with anti enumeration answer.

    Adding an agent the initiator cannot see is refused with the room's
    existing anti-enumeration answer, not a distinguishable error -- the
    same body a genuinely unknown name gets above."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads({INITIATOR_EMAIL: ["growth"]})
    client = _make_client__api_threads(session_factory__api_threads, config__api_threads, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__api_threads(session_factory__api_threads, name="hidden", group_name="payments-eng")

    response = client.post(
        "/api/threads", json={"agent": "hidden"}, headers=_headers(private_key, email=INITIATOR_EMAIL)
    )

    assert response.status_code == 404
    assert response.json() == {"error": "no such agent: 'hidden'"}


def test_adding_a_cross_group_agent_without_an_accepted_invite_is_refused(session_factory__api_threads, config__api_threads):
    """Gate (visibility): Adding a cross group agent without an accepted invite is refused.

    Proven from a non-operator identity: INITIATOR_EMAIL never appears in
    config.operators. This reuses the existing consent handshake (`kobo_api.
    pairs.implicitly_paired` / `A2AInvite`) -- it introduces no new consent
    concept and must not bypass the existing one."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads({INITIATOR_EMAIL: ["growth", "payments-eng"]})
    client = _make_client__api_threads(session_factory__api_threads, config__api_threads, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__api_threads(session_factory__api_threads, name="a", group_name="growth")
    _seed_agent__api_threads(session_factory__api_threads, name="c", group_name="payments-eng")
    thread_id = client.post(
        "/api/threads", json={"agent": "a"}, headers=_headers(private_key, email=INITIATOR_EMAIL)
    ).json()["id"]

    response = client.post(
        f"/api/threads/{thread_id}/participants",
        json={"agent": "c"},
        headers=_headers(private_key, email=INITIATOR_EMAIL),
    )

    assert response.status_code == 422
    assert "not connected" in response.json()["error"]


def test_adding_a_cross_group_agent_with_an_accepted_invite_is_allowed(session_factory__api_threads, config__api_threads):
    """Gate (visibility): Adding a cross group agent with an accepted invite is allowed."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads({INITIATOR_EMAIL: ["growth", "payments-eng"]})
    client = _make_client__api_threads(session_factory__api_threads, config__api_threads, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__api_threads(session_factory__api_threads, name="a", group_name="growth")
    _seed_agent__api_threads(session_factory__api_threads, name="c", group_name="payments-eng")
    _seed_invite__api_threads(session_factory__api_threads, from_agent="a", to_agent="c", status=INVITE_ACCEPTED)
    thread_id = client.post(
        "/api/threads", json={"agent": "a"}, headers=_headers(private_key, email=INITIATOR_EMAIL)
    ).json()["id"]

    response = client.post(
        f"/api/threads/{thread_id}/participants",
        json={"agent": "c"},
        headers=_headers(private_key, email=INITIATOR_EMAIL),
    )

    assert response.status_code == 201, response.text
    assert response.json()["participants"] == ["a", "c"]


def test_thread_read_by_a_same_group_member_who_is_not_the_initiator_is_not_found(
    session_factory__api_threads, config__api_threads
):
    """Gate (visibility): Thread read by a same group member who is not the initiator is not found.

    Operator ruling: a thread is readable by its initiator and by
    nobody else. GROUP_MEMBER_EMAIL shares agent "a"'s own group (growth),
    so ordinary group-derived visibility lets them see "a" freely -- but
    they did not initiate this thread, and must get the SAME not-found
    answer a bogus thread id gets, never a 403 that would confirm the
    thread is real."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads(
        {INITIATOR_EMAIL: ["growth"], GROUP_MEMBER_EMAIL: ["growth"]}
    )
    client = _make_client__api_threads(session_factory__api_threads, config__api_threads, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__api_threads(session_factory__api_threads, name="a", group_name="growth")
    thread_id = client.post(
        "/api/threads", json={"agent": "a"}, headers=_headers(private_key, email=INITIATOR_EMAIL)
    ).json()["id"]

    response = client.get(
        f"/api/threads/{thread_id}", headers=_headers(private_key, email=GROUP_MEMBER_EMAIL)
    )

    assert response.status_code == 404
    assert response.json() == {"error": f"no such thread: {thread_id}"}
    # Not a visibility gap: this same caller can see agent "a" itself just fine.
    agent_response = client.get(
        "/api/agents/a", headers=_headers(private_key, email=GROUP_MEMBER_EMAIL)
    )
    assert agent_response.status_code == 200


def test_thread_read_by_an_operator_who_is_not_the_initiator_is_also_not_found(
    session_factory__api_threads, config__api_threads
):
    """Gate (visibility): Thread read by an operator who is not the initiator is also not found.

    No operator carve-out: unlike every owner-or-operator gate elsewhere
    in this room, the ruling says "by nobody else," full stop."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads({INITIATOR_EMAIL: ["growth"]})
    client = _make_client__api_threads(session_factory__api_threads, config__api_threads, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__api_threads(session_factory__api_threads, name="a", group_name="growth")
    thread_id = client.post(
        "/api/threads", json={"agent": "a"}, headers=_headers(private_key, email=INITIATOR_EMAIL)
    ).json()["id"]

    response = client.get(
        f"/api/threads/{thread_id}", headers=_headers(private_key, email=OPERATOR_EMAIL)
    )

    assert response.status_code == 404
    assert response.json() == {"error": f"no such thread: {thread_id}"}


def test_turn_by_a_non_initiator_is_not_found_and_never_relayed(session_factory__api_threads, config__api_threads, monkeypatch):
    """Gate (visibility): Turn by a non initiator is not found and never relayed."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads({INITIATOR_EMAIL: ["growth"], STRANGER_EMAIL: []})
    fake_cabal = FakeCabal(relay_result=_relay_result(CANNED_REPLY_TEXT))
    client = _make_client__api_threads(
        session_factory__api_threads, config__api_threads, groups_resolver=resolver, cabal=fake_cabal, iap_jwks_fetcher=_fetcher(jwk)
    )
    _seed_agent__api_threads(session_factory__api_threads, name="a", group_name="growth")
    thread_id = client.post(
        "/api/threads", json={"agent": "a"}, headers=_headers(private_key, email=INITIATOR_EMAIL)
    ).json()["id"]

    response = client.post(
        f"/api/threads/{thread_id}/turns",
        json={"messages": [{"role": "user", "text": "hi"}]},
        headers=_headers(private_key, email=STRANGER_EMAIL),
    )

    assert response.status_code == 404
    assert response.json() == {"error": f"no such thread: {thread_id}"}
    assert fake_cabal.relay_calls == []


def test_flatten_conversation_entries_excludes_a_thread_tagged_conversation():
    """Gate (visibility): Flatten conversation entries excludes a thread tagged conversation.

    Direct, discriminating unit test of the filter itself: a completed
    conversation whose result carries `metadata.thread` contributes zero
    feed lines, mirroring the existing "incomplete conversation" early
    return this function already makes."""
    detail = {
        "conversation": {
            "task_id": "t-1",
            "target_agent": "a",
            "caller_agent": "operator:initiator@example.com",
            "created_at": "2026-08-27T00:00:00Z",
            "updated_at": "2026-08-27T00:00:01Z",
            "result": {
                "status": {
                    "state": "completed",
                    "message": {"role": "agent", "parts": [{"kind": "text", "text": "reply"}]},
                },
                "history": [{"role": "user", "parts": [{"kind": "text", "text": "ask"}]}],
                "metadata": {"thread": 7},
            },
        },
        "events": [],
    }

    assert _flatten_conversation_entries(detail) == []


def test_pairs_never_names_an_agent_the_caller_cannot_see(session_factory__api_threads, config__api_threads):
    """Gate (visibility): Pairs never names an agent the caller cannot see."""
    private_key, jwk = _generate_jwk()
    resolver = FakeGroupResolver__api_threads({INITIATOR_EMAIL: ["growth"]})
    client = _make_client__api_threads(session_factory__api_threads, config__api_threads, groups_resolver=resolver, iap_jwks_fetcher=_fetcher(jwk))
    _seed_agent__api_threads(session_factory__api_threads, name="a", group_name="growth")
    _seed_agent__api_threads(session_factory__api_threads, name="c", group_name="payments-eng")
    _seed_invite__api_threads(session_factory__api_threads, from_agent="a", to_agent="c", status=INVITE_ACCEPTED)

    response = client.get("/api/agents/a/pairs", headers=_headers(private_key, email=INITIATOR_EMAIL))

    assert response.status_code == 200, response.text
    assert response.json()["pairs"] == []


# --- from test_api_colleagues.py ---


ENDPOINT_TEMPLATE = "http://agent-{name}.default.svc.cluster.local"


CONVERSATIONS_FIXTURE = [
    {
        "task_id": "t-1",
        "target_agent": "clio",
        "target_generation": 1,
        "caller_agent": "agent:iris",
        "state": "completed",
        "cabal_escalated_from": None,
        "created_at": "2026-08-19T10:00:00Z",
        "updated_at": "2026-08-19T10:00:05Z",
        "result_snippet": "Sure, here's how you configure that.",
    },
    {
        "task_id": "t-2",
        "target_agent": "clio",
        "target_generation": 1,
        "caller_agent": "operator:sam@example.com",
        "state": "completed",
        "cabal_escalated_from": None,
        "created_at": "2026-08-19T11:00:00Z",
        "updated_at": "2026-08-19T11:00:02Z",
        "result_snippet": "Hello there.",
    },
    {
        "task_id": "t-3",
        "target_agent": "warden",
        "target_generation": 1,
        "caller_agent": "service:kobo",
        "state": "completed",
        "cabal_escalated_from": None,
        "created_at": "2026-08-19T12:00:00Z",
        "updated_at": "2026-08-19T12:00:01Z",
        "result_snippet": "System check ok.",
    },
]


@pytest.fixture
def session_factory__api_colleagues(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_colleagues(tmp_path):
    return Config(workdir=tmp_path / "work")


def _enabled_config__api_colleagues(config__api_colleagues):
    return config__api_colleagues.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": ENDPOINT_TEMPLATE,
        }
    )


def _make_client__api_colleagues(session_factory__api_colleagues, config__api_colleagues, *, cabal=None):
    return TestClient(
        create_app(
            session_factory__api_colleagues,
            config=config__api_colleagues,
            clients=Clients(
                github=FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                cabal=cabal,
            ),
        )
    )


def _thread_tagged_detail(
    task_id: str, *, target_agent: str, caller_agent: str, thread_id: int = 1
) -> dict:
    return {
        "conversation": {
            "task_id": task_id,
            "target_agent": target_agent,
            "caller_agent": caller_agent,
            "result": {
                "status": {
                    "state": "completed",
                    "message": {"role": "agent", "parts": [{"kind": "text", "text": "reply"}]},
                },
                "history": [{"role": "user", "parts": [{"kind": "text", "text": "ask"}]}],
                "metadata": {"thread": thread_id},
            },
        },
        "events": [],
    }


_THREAD_ROW = {
    "task_id": "t-thread",
    "target_agent": "clio",
    "target_generation": 1,
    "caller_agent": "operator:sam@example.com",
    "state": "completed",
    "cabal_escalated_from": None,
    "created_at": "2026-08-19T13:00:00Z",
    "updated_at": "2026-08-19T13:00:01Z",
    "result_snippet": "the whole private thread transcript",
}


def _seed_agent__api_colleagues(session_factory__api_colleagues, config__api_colleagues, name: str = "ward", **kwargs) -> None:
    session = session_factory__api_colleagues()
    session.add(
        Agent(
            name=name,
            persona="helpful-generalist",
            model_id=config__api_colleagues.models[0].id,
            status=AgentStatus.READY,
            repo_full_name=f"acme/agent-{name}",
            **kwargs,
        )
    )
    session.commit()
    session.close()


def _task_result(*, ask_text: str, reply_text: str) -> dict:
    """A completed a2a Task body shaped like a REAL daedalus agent's persisted
    `result_json` (the shape `daedalus.transports.a2a.task_to_a2a` emits and
    the switchboard stores): `status.message` is the reply, and `history`
    holds the FULL transcript -- the user's question AND the agent's reply,
    in order. NOTE the earlier fixture modeled only cabal's builtin EchoAgent
    (history = [user] alone), where `history[-1]` was the ask; every real
    colleague (a daedalus agent) persists [user, agent], so `history[-1]` is
    the ANSWER, not the ask. The feed must take the ask from the user-role
    message, not blindly from `history[-1]`."""
    return {
        "id": "irrelevant-to-the-feed",
        "status": {
            "state": "completed",
            "message": {"role": "agent", "parts": [{"kind": "text", "text": reply_text}]},
        },
        "history": [
            {"role": "user", "parts": [{"kind": "text", "text": ask_text}]},
            {"role": "agent", "parts": [{"kind": "text", "text": reply_text}]},
        ],
    }


_VISIBILITY_AUDIENCE = "feed-visibility-audience"


_VISIBILITY_KID = "feed-visibility-key-1"


class _StrangerGroupResolver:
    """The plainest possible `GroupResolver` stand-in: everyone belongs to
    nothing, so ownership is the only route to visibility left standing."""

    def groups_for(self, email: str) -> list[str] | None:
        return []


def _generate_jwk__api_colleagues(kid: str = _VISIBILITY_KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign__api_colleagues(private_key, *, email: str, kid: str = _VISIBILITY_KID) -> str:
    now = int(time.time())
    claims = {
        "aud": _VISIBILITY_AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
        "email": email,
    }
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _iap_headers(private_key, *, email: str) -> dict:
    return {ASSERTION_HEADER: _sign__api_colleagues(private_key, email=email)}


def _visibility_room(session_factory__api_colleagues, tmp_path, monkeypatch, cabal):
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    private_key, jwk = _generate_jwk__api_colleagues()
    cfg = Config(
        workdir=tmp_path / "work",
        cabal_url="http://cabal.internal",
        agent_endpoint_template=ENDPOINT_TEMPLATE,
        iap_audience=_VISIBILITY_AUDIENCE,
        groups=[GroupChoice(name="payments-eng", okta_group="okta-payments")],
    )
    _seed_agent__api_colleagues(
        session_factory__api_colleagues, cfg, name="ward", group_name="payments-eng",
        created_by="owner@example.com",
    )
    client = TestClient(
        create_app(
            session_factory__api_colleagues,
            config=cfg,
            clients=Clients(
                github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(),
                agent=FakeAgent(), kubectl=FakeKubectl(), cabal=cabal,
                groups=_StrangerGroupResolver(),
            ),
            iap_jwks_fetcher=lambda: {"keys": [jwk]},
        )
    )
    return client, private_key


_HUMAN_ROW = {
    "task_id": "t-human",
    "target_agent": "ward",
    "target_generation": 1,
    "caller_agent": "operator:owner@example.com",
    "state": "completed",
    "cabal_escalated_from": None,
    "created_at": "2026-08-19T11:00:00Z",
    "updated_at": "2026-08-19T11:00:02Z",
    "result_snippet": "the hint is",
}


def _human_detail():
    return {
        "conversation": {
            **_HUMAN_ROW,
            "result": _task_result(ask_text="the rota hint?", reply_text="the hint is x"),
        },
        "events": [],
    }


def test_list_all_true_excludes_a_thread_tagged_conversation(session_factory__api_colleagues, config__api_colleagues, monkeypatch):
    """Gate (visibility): List all true excludes a thread tagged conversation."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _enabled_config__api_colleagues(config__api_colleagues)
    fake_cabal = FakeCabal(
        conversations_result=CONVERSATIONS_FIXTURE + [_THREAD_ROW],
        conversation_results={
            "t-thread": _thread_tagged_detail(
                "t-thread", target_agent="clio", caller_agent="operator:sam@example.com"
            )
        },
    )
    client = _make_client__api_colleagues(session_factory__api_colleagues, cfg, cabal=fake_cabal)

    response = client.get("/api/colleagues/conversations", params={"all": "true"})

    assert response.status_code == 200
    assert [c["task_id"] for c in response.json()["conversations"]] == ["t-1", "t-2", "t-3"]


def test_room_wide_routes_hide_conversations_of_agents_the_caller_cannot_see(
    session_factory__api_colleagues, tmp_path, monkeypatch
):
    """Gate (visibility): Room wide routes hide conversations of agents the caller cannot see."""
    cabal = FakeCabal(
        conversations_result=[_HUMAN_ROW], conversation_results={"t-human": _human_detail()}
    )
    client, key = _visibility_room(session_factory__api_colleagues, tmp_path, monkeypatch, cabal)
    stranger = _iap_headers(key, email="stranger@example.com")

    listed = client.get("/api/colleagues/conversations", params={"all": "true"}, headers=stranger)
    detail = client.get("/api/colleagues/conversations/t-human", headers=stranger)
    unscoped = client.get("/api/colleagues/stream", headers=stranger)
    scoped = client.get("/api/colleagues/stream", params={"agent": "ward"}, headers=stranger)

    assert (listed.status_code, listed.json()) == (200, {"conversations": []})
    assert detail.status_code == 404
    assert unscoped.status_code == 400
    assert scoped.status_code == 404


def test_in_colleague_scope_keeps_only_rows_with_a_visible_participant():
    """Gate (visibility): In colleague scope keeps only rows with a visible participant.

    A caller who sees exactly `ward` sees rows where ward is the target or
    the calling agent, and no others. An operator's chat follows the agent it
    was with. `bool(scope)` would pass the stranger and owner tests above and
    fail this one."""
    from kobo_api.main import _in_colleague_scope

    scope = {"ward"}
    assert _in_colleague_scope({"target_agent": "ward", "caller_agent": "agent:other"}, scope)
    assert _in_colleague_scope({"target_agent": "other", "caller_agent": "agent:ward"}, scope)
    assert _in_colleague_scope({"target_agent": "ward", "caller_agent": "operator:p@example.com"}, scope)
    assert not _in_colleague_scope({"target_agent": "other", "caller_agent": "agent:third"}, scope)
    assert not _in_colleague_scope({"target_agent": "other", "caller_agent": "operator:p@example.com"}, scope)
    # The bare name never matches the prefixed form by accident.
    assert not _in_colleague_scope({"target_agent": "agent:ward", "caller_agent": "ward"}, scope)
    assert _in_colleague_scope({"target_agent": "anything", "caller_agent": ""}, None)


# --- from test_api_metadata.py ---


AGENT_NAME = "clio"


PERSONA = "helpful-generalist"


REPO__api_metadata = "acme/agent-clio"


SKILLS_BUCKET = "skills-bucket"


PERSONAS_BUCKET = "personas-bucket"


@pytest.fixture
def session_factory__api_metadata(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__api_metadata(tmp_path):
    return Config(
        workdir=tmp_path / "work", skills_bucket=SKILLS_BUCKET, personas_bucket=PERSONAS_BUCKET
    )


def _make_client__api_metadata(session_factory__api_metadata, config__api_metadata, *, github=None, name=None, storage=None, cabal=None):
    if storage is None:
        storage = FakeStorage()
        seed_default_personas(storage, bucket=PERSONAS_BUCKET)
    return TestClient(
        create_app(
            session_factory__api_metadata,
            config=config__api_metadata,
            clients=Clients(
                github=github if github is not None else FakeGitHub(),
                gojira=FakeGojira(),
                cloud=FakeCloud(),
                agent=FakeAgent(),
                kubectl=FakeKubectl(),
                storage=storage,
                name=name,
                cabal=cabal,
            ),
        )
    )


def _enabled_config__api_metadata(config__api_metadata):
    """`config` plus the two org keys `cabal_enabled` needs — the caller
    must also monkeypatch CABAL_OPERATOR_TOKEN, the third leg, before this
    reads as enabled (colleagues switchboard plan, Task 2's metadata
    tails)."""
    return config__api_metadata.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": "http://agent-{name}.default.svc.cluster.local",
        }
    )


def _seed_agent__api_metadata(
    session_factory__api_metadata,
    config__api_metadata,
    *,
    status=AgentStatus.READY,
    repo_full_name=REPO,
    team="shared",
    purpose_tags=None,
    capability=None,
    skills=None,
    group_name=None,
):
    session = session_factory__api_metadata()
    session.add(
        Agent(
            name=AGENT_NAME,
            persona=PERSONA,
            model_id=config__api_metadata.models[0].id,
            status=status,
            repo_full_name=repo_full_name,
            team=team,
            purpose_tags=encode_tags(purpose_tags) if purpose_tags is not None else None,
            capability=capability,
            skills=skills or [],
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _seed_colleague(session_factory__api_metadata, name: str, *, group_name: str | None) -> None:
    """A second, READY agent (never `AGENT_NAME`) for the roster-refresh
    tests below -- `_seed_agent` above always names its row `AGENT_NAME`,
    so a colleague needs its own row built directly."""
    session = session_factory__api_metadata()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id="vertex_ai/claude-sonnet-4-5",
            status=AgentStatus.READY,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _grouped_config(config__api_metadata):
    from kobo_api.config import GroupChoice

    return config__api_metadata.model_copy(
        update={
            "groups": [
                GroupChoice(name="marketing", okta_group="okta-marketing", kind="non-engineering"),
                GroupChoice(name="sre", okta_group="okta-sre"),
            ]
        }
    )


def _seed_neighbor(session_factory__api_metadata, config__api_metadata, *, name, group_name):
    session = session_factory__api_metadata()
    session.add(
        Agent(
            name=name,
            persona=PERSONA,
            model_id=config__api_metadata.models[0].id,
            status=AgentStatus.READY,
            repo_full_name=f"acme/agent-{name}",
            team="shared",
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def test_regenerate_metadata_redelivers_roster_and_self_md_without_cross_group_delivery(
    session_factory__api_metadata, config__api_metadata, monkeypatch
):
    """Gate (authorization): Regenerate metadata redelivers roster and self md without cross group delivery.

    The load-bearing negative test, at the regenerate route: a room with
    agents in two groups must not cross-deliver."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _enabled_config__api_metadata(config__api_metadata)
    fake_cabal = FakeCabal(
        relay_result={"status": {"state": "completed", "message": {"parts": [{"text": "ok"}]}}}
    )
    fake_name = FakeName(capability="Freshly regenerated sentence.")
    client = _make_client__api_metadata(session_factory__api_metadata, cfg, name=fake_name, cabal=fake_cabal)
    _seed_agent__api_metadata(session_factory__api_metadata, cfg, capability="Stale sentence.", group_name="acme-acl")
    _seed_colleague(session_factory__api_metadata, "same-group", group_name="acme-acl")
    _seed_colleague(session_factory__api_metadata, "other-group", group_name="orbit-acl")

    response = client.post(f"/api/agents/{AGENT_NAME}/metadata/regenerate")

    assert response.status_code == 200
    filenames_by_target: dict[str, set[str]] = {}
    for call in fake_cabal.relay_calls:
        filenames_by_target.setdefault(call["name"], set()).add(
            call["task_envelope"]["metadata"]["filename"]
        )
    assert filenames_by_target.get("same-group") == {"colleagues.md"}
    assert "other-group" not in filenames_by_target
    assert filenames_by_target.get(AGENT_NAME) == {"self.md"}


def test_a_group_move_tells_the_switchboard_who_may_call_whom(
    session_factory__api_metadata, config__api_metadata, monkeypatch
):
    """Gate (authorization): A group move tells the switchboard who may call whom.

    Agents in one group may call each other. A move changes the group, so
    it changes that set, and the switchboard only knows what the room pushes.
    Before this, a moved agent kept its old neighbors and had none of its new
    ones until some unrelated event happened to trigger a sync."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _grouped_config(_enabled_config__api_metadata(config__api_metadata))
    fake_cabal = FakeCabal()
    client = _make_client__api_metadata(session_factory__api_metadata, cfg, cabal=fake_cabal)
    _seed_agent__api_metadata(session_factory__api_metadata, cfg, group_name="marketing")
    _seed_neighbor(session_factory__api_metadata, cfg, name="otto", group_name="sre")

    response = client.patch(f"/api/agents/{AGENT_NAME}/metadata", json={"group": "sre"})

    assert response.status_code == 200
    assert fake_cabal.put_dispatch_pairs_calls, "the move pushed nothing"
    pushed = fake_cabal.put_dispatch_pairs_calls[-1]
    assert (f"agent:{AGENT_NAME}", "otto") in pushed
    assert ("agent:otto", AGENT_NAME) in pushed


# --- from test_steps.py ---


AGENT_NAME = "clio"


PERSONA = "helpful-generalist"


MODEL_ID = "vertex_ai/claude-sonnet-4-5"


@pytest.fixture(autouse=True)
def _no_real_sleep__steps(monkeypatch):
    """Every OnboardStep test runs a poll loop; never let it sleep for real."""
    import kobo_api.steps as steps_module

    sleep_calls = []

    def fake_sleep(seconds):
        sleep_calls.append(seconds)

    fake_sleep.calls = sleep_calls
    monkeypatch.setattr(steps_module, "_sleep", fake_sleep)


def _make_agent(
    session_factory,
    *,
    name: str = AGENT_NAME,
    persona: str = PERSONA,
    model_id: str = MODEL_ID,
    skills: list | None = None,
    repo_full_name: str | None = None,
    gojira_app_id: int | None = None,
    team: str | None = None,
    group_name: str | None = None,
    purpose_tags: str | None = None,
    skip_baseline: bool = False,
    archetype: str | None = None,
):
    session = session_factory()
    agent = Agent(
        archetype=archetype,
        name=name,
        persona=persona,
        model_id=model_id,
        skills=skills or [],
        repo_full_name=repo_full_name,
        gojira_app_id=gojira_app_id,
        team=team,
        group_name=group_name,
        purpose_tags=purpose_tags,
        skip_baseline=skip_baseline,
    )
    session.add(agent)
    session.commit()
    return session, agent


def _make_ctx(session, agent, config, clients) -> Ctx:
    workdir = config.workdir / agent.name
    workdir.mkdir(parents=True, exist_ok=True)
    return Ctx(agent=agent, session=session, config=config, clients=clients, workdir=workdir)


def _clients(
    *,
    github=None,
    gojira=None,
    cloud=None,
    storage=None,
    agent=None,
    kubectl=None,
    name=None,
    cabal=None,
    image=None,
) -> Clients:
    return Clients(
        github=github,
        gojira=gojira,
        cloud=cloud,
        agent=agent,
        kubectl=kubectl,
        storage=storage,
        name=name,
        cabal=cabal,
        image=image,
    )


def _ready_agent(session, name, *, group_name=None, capability=None):
    agent = Agent(
        name=name,
        persona=PERSONA,
        model_id=MODEL_ID,
        skills=[],
        status=AgentStatus.READY,
        group_name=group_name,
        capability=capability,
    )
    session.add(agent)
    session.commit()
    return agent


def _make_invite(session, *, from_agent, to_agent, status=INVITE_ACCEPTED):
    invite = A2AInvite(from_agent=from_agent, to_agent=to_agent, status=status)
    session.add(invite)
    session.commit()
    return invite


def _repo_full_name(config) -> str:
    return f"{config.github_org}/agent-{AGENT_NAME}"


HELLO_CABAL_ENDPOINT_TEMPLATE = "http://agent-{name}.default.svc.cluster.local"


def _hello_cabal_enabled_config(config):
    return config.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": HELLO_CABAL_ENDPOINT_TEMPLATE,
        }
    )


def test_colleague_roster_leaves_out_a_connected_agent(session_factory, config):
    """Gate (visibility): Colleague roster leaves out a connected agent.

    A connected agent is nobody's colleague (connected-agents design
    2026-09-21): the room holds no inbound route to it, so naming it in a
    roster promises a hop that would fail. Same rule `allowed_pairs` keeps
    on the wire, kept here on the page the agent itself reads."""
    session, agent = _make_agent(session_factory, group_name="acme-acl")
    connected = Agent(
        name="ward",
        persona="connected",
        model_id=MODEL_ID,
        skills=[],
        status=AgentStatus.READY,
        group_name="acme-acl",
        kind=KIND_CONNECTED,
    )
    session.add(connected)
    session.commit()

    assert _colleague_roster(session, agent) == []


def test_agents_who_can_see_cross_group_without_invite_is_empty(session_factory):
    """Gate (visibility): Agents who can see cross group without invite is empty.

    The load-bearing negative half: two different (non-shared) groups,
    no invite between them -- the reversed rule must find nobody."""
    session, target = _make_agent(session_factory, name="target", group_name="acme-acl")
    target.status = AgentStatus.READY
    session.commit()
    _ready_agent(session, "stranger", group_name="orbit-acl")

    result = _agents_who_can_see(session, name=target.name, group_name=target.group_name)

    assert result == []


def test_agents_who_can_see_reverse_invite_direction_grants_nothing(session_factory):
    """Gate (visibility): Agents who can see reverse invite direction grants nothing.

    The other direction of the same invite (target invited someone else)
    must not grant that someone else visibility of the target -- only an
    invite the VIEWER itself sent does."""
    session, target = _make_agent(session_factory, name="target", group_name="acme-acl")
    target.status = AgentStatus.READY
    session.commit()
    _ready_agent(session, "someone", group_name="orbit-acl")
    _make_invite(session, from_agent="target", to_agent="someone", status=INVITE_ACCEPTED)

    result = _agents_who_can_see(session, name=target.name, group_name=target.group_name)

    assert result == []


def test_refresh_colleague_rosters_does_not_cross_deliver_between_two_groups(
    session_factory, config, monkeypatch
):
    """Gate (visibility): Refresh colleague rosters does not cross deliver between two groups.

    Global Constraints' load-bearing negative test: a room with agents in
    two groups must not cross-deliver. A same-group viewer gets the
    refresh; a viewer in an unrelated group, with no invite, never does."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _hello_cabal_enabled_config(config)
    session, target = _make_agent(session_factory, name="target", group_name="acme-acl")
    target.status = AgentStatus.READY
    session.commit()
    _ready_agent(session, "same-group", group_name="acme-acl")
    _ready_agent(session, "other-group", group_name="orbit-acl")
    fake_cabal = FakeCabal(
        relay_result={"status": {"state": "completed", "message": {"parts": [{"text": "ok"}]}}}
    )
    clients = _clients(cabal=fake_cabal)

    refresh_colleague_rosters(
        clients, cfg, session, name=target.name, group_name=target.group_name
    )

    delivered_to = [call["name"] for call in fake_cabal.relay_calls]
    assert delivered_to == ["same-group"]
    assert "other-group" not in delivered_to


def test_access_step_skips_the_vertex_grant_when_the_gateway_is_on(session_factory, config):
    """Gate (authorization, kobo#390): with the room's model gateway on the
    agent reaches models through the gateway's identity, so its own identity
    is made and bound but granted nothing for models, on either road."""
    cfg = config.model_copy(update={"models_gateway_url": "http://models-gateway.models.svc"})
    session, agent = _make_agent(session_factory, name="rae")
    cloud = FakeCloud(project=cfg.gcp_project)

    detail = AccessStep().run(_make_ctx(session, agent, cfg, _clients(cloud=cloud)))

    assert [c.split(":")[0] for c in cloud.calls] == ["ensure_gsa", "bind_workload_identity"]
    assert detail == "model access through the room's model gateway"


def test_an_agent_that_does_not_run_as_its_account_is_granted_on_its_own_identity(session_factory, config, tmp_path):
    """Gate (authorization, bab issue 93): where the room names the permission service's
    Google identity, a new agent's Google account is a name and nothing runs as it. So it
    is never bound to the pod; the service may ask for tokens through it; it joins the
    agents group; the memory prefix goes to the pod's Kubernetes identity; and the service
    account file carries no Google account. Destroy takes the same things back. An agent
    born before the setting keeps running as its account, whatever the room says now."""
    from kobo_api import cloud_identity
    from kobo_api.destroy import _destroy_access
    from kobo_api.steps import _write_service_account

    cfg = config.model_copy(update={
        "models_gateway_url": "http://models-gateway.models.svc", "bab_url": "http://bab.bab.svc",
        "bab_service_account": "access@example-project.iam.gserviceaccount.com",
        "agents_group": "agents@example.com", "memory_replica_bucket": "kobo-memory-replicas",
    })
    assert cloud_identity.for_a_new_agent(cfg) == cloud_identity.DIRECT
    assert cloud_identity.for_a_new_agent(cfg.model_copy(update={"models_gateway_url": ""})) is None
    assert cloud_identity.for_a_new_agent(cfg.model_copy(update={"bab_service_account": ""})) is None

    session, agent = _make_agent(session_factory, name="rae")
    agent.cloud_identity = cloud_identity.for_a_new_agent(cfg)
    cloud = FakeCloud(project=cfg.gcp_project)
    ctx = _make_ctx(session, agent, cfg, _clients(cloud=cloud))
    AccessStep().run(ctx)

    email = f"agent-rae@{cfg.gcp_project}.iam.gserviceaccount.com"
    principal = cloud.workload_principal("rae", "agent-rae")
    assert principal.startswith("principal://") and principal.endswith("/subject/ns/rae/sa/agent-rae")
    assert cloud.calls == [
        "ensure_gsa:agent-rae",
        f"allow_token_creator:{email}:access@example-project.iam.gserviceaccount.com",
        f"add_to_group:{email}:agents@example.com",
        f"grant_bucket_prefix_write:{principal}:kobo-memory-replicas:rae/",
        f"grant_bucket_list:{principal}:kobo-memory-replicas",
    ]
    _write_service_account(tmp_path, agent, cfg)
    manifest = (tmp_path / "serviceaccount.yaml").read_text()
    assert "name: agent-rae" in manifest and "gcp-service-account" not in manifest

    cloud.calls.clear()
    ctx.clients.models = None
    _destroy_access(ctx)
    assert [c for c in cloud.calls if not c.startswith("revoke_bucket_list")] == [
        f"remove_from_group:{email}:agents@example.com",
        f"revoke_bucket_prefix_write:{principal}:kobo-memory-replicas:rae/",
        f"delete_gsa:{email}",
    ]
    session.commit()

    session2, older = _make_agent(session_factory, name="ivy")
    cloud2 = FakeCloud(project=cfg.gcp_project)
    AccessStep().run(_make_ctx(session2, older, cfg, _clients(cloud=cloud2)))
    assert cloud2.calls[:2] == ["ensure_gsa:agent-ivy", f"bind_workload_identity:agent-ivy@{cfg.gcp_project}.iam.gserviceaccount.com:ivy/agent-ivy"]
    assert not any(c.startswith(("allow_token_creator", "add_to_group")) for c in cloud2.calls)
    _write_service_account(tmp_path, older, cfg)
    assert "iam.gke.io/gcp-service-account: agent-ivy@" in (tmp_path / "serviceaccount.yaml").read_text()


def test_access_step_grants_a_new_agent_read_on_its_own_repository(session_factory, config):
    """Gate (authorization, owner ruling 2026-11-02): with the permission service on and
    GitHub connected, the Access step writes the agent's repository set as its one
    repository and approves Read on it, once; a second run adds nothing, a set already
    picked stands, and a room without GitHub says so in the sentence and grants nothing."""
    from kobo_api.models import AuditLog

    session, agent = _make_agent(session_factory, name="rae", repo_full_name="example-org/agent-rae")
    bab = FakeBab(integrations=[dict(GITHUB_CONNECTION)])
    clients = _clients(cloud=FakeCloud(project=config.gcp_project))
    clients.bab = bab
    ctx = _make_ctx(session, agent, config, clients)

    detail = AccessStep().run(ctx)

    assert detail.endswith("; reads its own repository on GitHub")
    child = next(i for i in bab.integrations("x") if i["integration"] == "github-rae")
    assert child["parent"] == "github" and child["spec"]["repositories"] == ["example-org/agent-rae"]
    grants = [g for g in bab.grants("rae", "x") if g["integration"] == "github-rae"]
    assert [g["permission"] for g in grants] == ["github_repos_read"] and grants[0]["state"] == "active"
    rows = session.query(AuditLog).filter_by(action="access.default").all()
    assert len(rows) == 1 and "Read on its own repository example-org/agent-rae" in rows[0].summary

    again = AccessStep().run(ctx)
    assert "repository" not in again
    assert len([g for g in bab.grants("rae", "x") if g["integration"] == "github-rae"]) == 1
    session.commit()

    session2, other = _make_agent(session_factory, name="ivy", repo_full_name="example-org/agent-ivy")
    clients2 = _clients(cloud=FakeCloud(project=config.gcp_project))
    clients2.bab = FakeBab(integrations=[])
    assert AccessStep().run(_make_ctx(session2, other, config, clients2)).endswith(
        "; GitHub is not connected, so its own repository is not granted")
    assert clients2.bab.grants("ivy", "x") == []


def test_access_step_grants_prefix_scoped_to_this_agents_own_name(session_factory, config):
    """Gate (visibility): Access step grants prefix scoped to this agents own name.

    Two different agents against the SAME configured bucket must be
    granted two DIFFERENT prefixes -- never a bucket-wide grant either
    agent's identity could use to reach the other's replica."""
    cfg = config.model_copy(update={"memory_replica_bucket": "kobo-memory-replicas"})
    session, agent = _make_agent(session_factory, name="rae")
    cloud = FakeCloud(project=cfg.gcp_project)
    ctx = _make_ctx(session, agent, cfg, _clients(cloud=cloud))

    AccessStep().run(ctx)

    expected_email = f"agent-rae@{cfg.gcp_project}.iam.gserviceaccount.com"
    # The write grant stays prefix-scoped to this agent's own name; the
    # trailing list grant (Important 9 fix, below) is bucket-wide by
    # design (list is not scopable by object-name condition), so it names
    # only the bucket, never the agent's prefix.
    assert cloud.calls[-2] == f"grant_bucket_prefix_write:{expected_email}:kobo-memory-replicas:rae/"
    assert cloud.calls[-1] == f"grant_bucket_list:{expected_email}:kobo-memory-replicas"


def test_onboard_step_conflict_for_someone_elses_app_is_still_refused(session_factory, config):
    """Gate (visibility): Onboard step conflict for someone elses app is still refused."""
    repo = _repo_full_name(config)
    gojira = FakeGojira()
    gojira.create_app(name="other", repo_full_name=repo, cluster=config.gojira_cluster, namespace="other")
    gojira._conflict_repos.add(repo)
    session, agent = _make_agent(session_factory, repo_full_name=repo, gojira_app_id=None)
    ctx = _make_ctx(session, agent, config, _clients(gojira=gojira))

    with pytest.raises(RuntimeError, match="no app id is recorded"):
        OnboardStep().run(ctx)
    assert agent.gojira_app_id is None


# --- from test_engine.py ---


JOIN_TIMEOUT = 5


@dataclass
class RecordingStep:
    """Appends `name` to a shared `calls` list on every `run()`. Raises
    `fail_times` times (decrementing) before returning `detail`, so a test can
    force a failure and then a successful retry after `reset_failed_steps`.
    """

    name: str
    calls: list[str]
    fail_times: int = 0
    detail: str = "ok"

    def run(self, ctx) -> str:
        self.calls.append(self.name)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError(f"{self.name} boom")
        return self.detail


def _load(session_factory, agent_id: int):
    """Fetch the agent and its steps (by name) from a fresh session, then close it."""
    session = session_factory()
    agent = session.get(Agent, agent_id)
    rows = {s.name: s for s in agent.steps}
    session.close()
    return agent, rows


def _make_agent_with_group(session_factory, name: str, group_name: str) -> int:
    session = session_factory()
    agent = Agent(
        name=name,
        persona="helpful-generalist",
        model_id="vertex_ai/claude-sonnet-4-5",
        group_name=group_name,
    )
    session.add(agent)
    session.commit()
    agent_id = agent.id
    session.close()
    return agent_id


def _seed_ready_agent(session_factory, name: str, group_name: str) -> None:
    """A colleague already READY before the pipeline under test runs --
    this is the other half of the same-group pair a READY flip below
    should join."""
    session = session_factory()
    session.add(
        Agent(
            name=name,
            persona="helpful-generalist",
            model_id="vertex_ai/claude-sonnet-4-5",
            status=AgentStatus.READY,
            group_name=group_name,
        )
    )
    session.commit()
    session.close()


def _cabal_enabled_config(config):
    return config.model_copy(
        update={
            "cabal_url": "http://cabal.internal",
            "agent_endpoint_template": "http://agent-{name}.default.svc.cluster.local",
        }
    )


def test_ready_flip_syncs_dispatch_pairs_when_cabal_enabled(session_factory, config, monkeypatch):
    """Gate (authorization): Ready flip syncs dispatch pairs when cabal enabled.

    A brand-new agent flipping to READY joins its group's implicit
    pairs -- the switchboard push right after the flip must carry both
    directions of that pair, computed fresh off the DB, not anything this
    test hands the pipeline directly."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _cabal_enabled_config(config)
    _seed_ready_agent(session_factory, "b", "growth")
    agent_id = _make_agent_with_group(session_factory, "a", "growth")
    fake_cabal = FakeCabal()
    clients = Clients(
        github=None, gojira=None, cloud=None, agent=None, kubectl=None, cabal=fake_cabal
    )

    thread = run_pipeline(
        session_factory,
        agent_id,
        config=cfg,
        clients=clients,
        steps=[RecordingStep(name="step-a", calls=[])],
    )
    thread.join(timeout=JOIN_TIMEOUT)
    assert thread.is_alive() is False

    assert fake_cabal.put_dispatch_pairs_calls == [
        sorted({("agent:a", "b"), ("agent:b", "a")})
    ]


def test_ready_flip_completes_even_when_dispatch_pairs_sync_fails(
    session_factory, config, monkeypatch
):
    """Gate (authorization): Ready flip completes even when dispatch pairs sync fails.

    Fail-soft: a CabalError from put_dispatch_pairs must never leave the
    agent stuck out of READY or crash the pipeline thread."""
    monkeypatch.setenv("CABAL_OPERATOR_TOKEN", "op-token")
    cfg = _cabal_enabled_config(config)
    agent_id = _make_agent_with_group(session_factory, "a", "growth")
    fake_cabal = FakeCabal(put_dispatch_pairs_error="switchboard unreachable")
    clients = Clients(
        github=None, gojira=None, cloud=None, agent=None, kubectl=None, cabal=fake_cabal
    )

    thread = run_pipeline(
        session_factory,
        agent_id,
        config=cfg,
        clients=clients,
        steps=[RecordingStep(name="step-a", calls=[])],
    )
    thread.join(timeout=JOIN_TIMEOUT)
    assert thread.is_alive() is False

    agent, _ = _load(session_factory, agent_id)
    assert agent.status == AgentStatus.READY


# --- from test_groups.py ---


DOMAIN = "acme.okta.com"


TOKEN = "SUPER_SECRET_OKTA_TOKEN_9f3a"


UNIVERSE = {"SRE": ["okta-sre-group"], "QA": ["okta-qa-group"]}


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_empty_memberships_and_failed_lookup_are_distinguishable():
    """Gate (visibility): Empty memberships and failed lookup are distinguishable.

    A successful call with zero matching memberships is `[]`; a failed
    call is `None` — these must never be the same value, since callers
    branch on `is None` to decide whether to grant nothing at all."""
    ok_response = httpx.Response(200, json=[])
    ok_resolver = OktaGroupResolver(DOMAIN, TOKEN, UNIVERSE, client=_client(lambda r: ok_response))
    assert ok_resolver.groups_for("alice@example.com") == []

    failing_response = httpx.Response(500, text="internal error")
    failing_resolver = OktaGroupResolver(
        DOMAIN, TOKEN, UNIVERSE, client=_client(lambda r: failing_response)
    )
    result = failing_resolver.groups_for("alice@example.com")
    assert result is None
    assert result != []


# --- from test_api_org_status.py ---


WHOAMI_AUDIENCE = "test-audience"


# --- from test_api_org_status.py ---


def _fetcher__api_org_status(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


# --- from test_api_org_status.py ---


WHOAMI_KID = "test-key-1"


def _generate_jwk__api_org_status(kid: str = WHOAMI_KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


# --- from test_api_org_status.py ---


def _sign_whoami(private_key, *, email: str | None, kid: str = WHOAMI_KID) -> str:
    now = int(time.time())
    claims = {
        "aud": WHOAMI_AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


# --- from test_api_access.py ---


def _room(tmp_path, fake_storage, *, bab, github=None, **config_over):
    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    config = Config(workdir=tmp_path / "work", iap_audience=WHOAMI_AUDIENCE, operators=["ops@example.com"],
                    admin_panel=True, bab_url="http://bab.bab.svc:8080" if bab is not None else "",
                    cloud_accounts=[{"vendor": "aws", "name": "aws-prod"}, {"vendor": "aws", "name": "acme-data"},
                                    {"vendor": "gcp", "name": "acme-platform-prod"}], **config_over)
    private_key, jwk = _generate_jwk__api_org_status()
    clients = Clients(github=github or FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                      kubectl=FakeKubectl(), storage=fake_storage)
    clients.bab = bab
    app = create_app(session_factory, config=config, clients=clients, iap_jwks_fetcher=_fetcher__api_org_status(jwk))
    with session_factory() as s:
        s.add(Agent(name="ledger", persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                    status=AgentStatus.READY, repo_full_name="example-org/agent-ledger", team="shared",
                    created_by="ops@example.com"))
        s.commit()
    return TestClient(app), {ASSERTION_HEADER: _sign_whoami(private_key, email="ops@example.com")}


def test_ask_review_hold_revoke_and_the_topology_push(tmp_path, fake_storage):
    """Gate (authorization): Ask review hold revoke and the topology push."""
    bab = FakeBab()
    c, h = _room(tmp_path, fake_storage, bab=bab)

    # The picker: vendor, then account (connected or listed but not yet), then
    # the vendor's permissions grouped its way with the tier as a column.
    vendors = {v["id"]: v for v in c.get("/api/access/picker", headers=h).json()["vendors"]}
    aws, dd = vendors["aws"], vendors["datadog"]
    # Vendors come from the permission service's catalogue alone (#301): a cloud the
    # old org file named but nothing is connected to is not a vendor here.
    assert "gcp" not in vendors
    assert (aws["kind"], aws["label"], aws["account_noun"]) == ("cloud", "AWS", "account")
    # The vendor says whether the room is connected to it at all (kobo#371): a cloud
    # with one connected account is; a service with no connection is not.
    assert aws["connected"] is True and dd["connected"] is False
    # Connected accounts only (#301): the org file's other names are not offered.
    assert [(a["id"], a["connected"]) for a in aws["accounts"]] == [("aws-prod", True)]
    assert aws["accounts"][0]["ceiling"] == ["aws_cloudtrail_lake_query", "aws_inventory_read"]
    flat = {p["name"]: p for g in aws["groups"] for p in g["permissions"]}
    assert flat["aws_ecs_update_service"]["tier"] == "mutate"
    # A service vendor is one connection; none connected yet shows a placeholder.
    assert dd["kind"] == "service" and dd["accounts"] == [{"id": "datadog", "name": "Datadog", "connected": False, "ceiling": [],
                                                           "organization": None, "account_id": None,
                                                           "repositories": [], "has_repo_set": False}]

    # The owner asks; the request is pending on the agent page and in Review, with the owner named.
    r = c.post("/api/agents/ledger/access/requests", headers=h,
               json={"integration": "aws-prod", "permissions": ["aws_cloudtrail_lake_query"], "note": "audit lane"})
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    page = c.get("/api/agents/ledger/access", headers=h).json()
    assert page["grants"] == [] and [p["id"] for p in page["pending"]] == [rid]
    assert page["can_request"] is True and page["can_decide"] is True
    (row,) = c.get("/api/admin/access/requests", headers=h).json()["requests"]
    assert (row["id"], row["owner"], row["team"], row["requested_by"]) == (rid, "ops@example.com", "shared", "ops@example.com")

    # A denial needs a reason; an approval turns the request into grants.
    assert c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "deny"}).status_code == 422
    out = c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"}).json()["results"]
    assert out[0]["status"] == "approved" and out[0]["outcome"] == {"aws_cloudtrail_lake_query": "granted"}
    page = c.get("/api/agents/ledger/access", headers=h).json()
    (grant,) = page["grants"]
    assert (grant["permission"], grant["expires_at"], grant["granted_by"]) == ("aws_cloudtrail_lake_query", None, "ops@example.com")
    assert page["pending"] == []

    # Revoke now, by a room admin under their own name; leases come from bab.
    assert c.delete(f"/api/agents/ledger/access/grants/{grant['id']}", headers=h).json() == {"revoked": grant["id"]}
    assert bab.revoked == [(grant["id"], "ops@example.com")]
    assert c.get("/api/agents/ledger/leases", headers=h).json() == {"available": True, "leases": []}

    # Borrowed now, room-wide: only leases whose hour has not run out.
    bab._leases.extend([
        {"id": 1, "agent": "ledger", "integration": "aws-prod", "permissions": ["aws_cloudtrail_lake_query"], "task": "audit",
         "minter": "aws", "issued_at": "2099-01-01T00:00:00+00:00", "expires_at": "2099-01-01T01:00:00+00:00"},
        {"id": 2, "agent": "ledger", "integration": "aws-prod", "permissions": ["aws_inventory_read"], "task": "old",
         "minter": "aws", "issued_at": "2020-01-01T00:00:00+00:00", "expires_at": "2020-01-01T01:00:00+00:00"},
    ])
    assert [lease["id"] for lease in c.get("/api/admin/access/leases", headers=h).json()["leases"]] == [1]

    # The room tells bab which agents exist, with the pod identity that is each one.
    sync = c.post("/api/admin/access/sync", headers=h).json()
    assert sync["agents"] == 1
    actor, agents = bab.topologies[-1]
    assert actor == "ops@example.com"
    assert agents == [{"name": "ledger", "team": "shared", "namespace": "ledger", "service_account": "agent-ledger",
                       "own_code": False}]


def test_a_permission_is_removed_by_whoever_may_ask_and_only_from_their_own_agent(tmp_path, fake_storage):
    """Gate (authorization): `DELETE /api/agents/{name}/access/grants/{grant_id}`. Giving access
    up needs no review, so the gate is the request route's own: the agent's owner, a person who
    manages it (never for `a2a_ask`, which ends a pair between agents) or a room operator.
    Someone who can see the agent and is none of those gets the 403 verbatim. The number in the
    path must be a grant of the agent in the path, or an owner could remove another agent's.
    For anyone who is not a room admin the room asks the permission service as itself, since
    that service takes a revoke from its reviewers only, and the audit row names the person."""
    from kobo_api.models import GRANT_ROLE_MANAGE, AuditLog

    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    config = Config(workdir=tmp_path / "work", iap_audience=WHOAMI_AUDIENCE, operators=["ops@example.com"],
                    admin_panel=True, bab_url="http://bab.bab.svc:8080")
    private_key, jwk = _generate_jwk__api_org_status()
    bab = FakeBab()
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                      kubectl=FakeKubectl(), storage=fake_storage)
    clients.bab = bab
    app = create_app(session_factory, config=config, clients=clients, iap_jwks_fetcher=_fetcher__api_org_status(jwk))
    with session_factory() as s:
        for name, owner in (("ledger", "owner@example.com"), ("vault", "other@example.com")):
            s.add(Agent(name=name, persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                        status=AgentStatus.READY, repo_full_name=f"example-org/agent-{name}", team="shared",
                        created_by=owner))
        s.add(AgentUserGrant(agent_name="ledger", email="manager@example.com", role=GRANT_ROLE_MANAGE))
        s.commit()
    c = TestClient(app)

    def as_(email):
        return {ASSERTION_HEADER: _sign_whoami(private_key, email=email)}

    def held(agent, permission="aws_inventory_read", integration="aws-prod"):
        gid = max(bab._grants, default=0) + 1
        bab._grants[gid] = {"id": gid, "agent": agent, "integration": integration, "permission": permission,
                            "tier": "read", "gated": False, "expires_at": None, "granted_by": "ops@example.com",
                            "created_at": "2026-10-29T12:05:00", "request_id": None, "state": "active"}
        return gid

    def revoke(email, grant_id, agent="ledger"):
        return c.delete(f"/api/agents/{agent}/access/grants/{grant_id}", headers=as_(email))

    # The page is told who may remove: whoever may ask, not only who may decide.
    page = c.get("/api/agents/ledger/access", headers=as_("owner@example.com")).json()
    assert (page["can_request"], page["can_revoke"], page["can_decide"]) == (True, True, False)
    seen = c.get("/api/agents/ledger/access", headers=as_("stranger@example.com")).json()
    assert (seen["can_request"], seen["can_revoke"], seen["can_decide"]) == (False, False, False)

    # A person who can see the agent and neither owns nor manages it removes nothing.
    first = held("ledger")
    refused = revoke("stranger@example.com", first)
    assert refused.status_code == 403
    assert refused.json() == {"error": "Only this agent's owner or a room operator can change it."}
    assert bab.revoked == [] and first in bab._grants

    # The owner removes its own agent's permission; the room asks as itself; the audit row names the owner.
    assert revoke("owner@example.com", first).json() == {"revoked": first}
    assert bab.revoked == [(first, "room@kobo")]
    # and tells the permission service whose behalf it is on
    assert bab.revoked_for == ["owner@example.com"]
    with session_factory() as s:
        (row,) = s.query(AuditLog).filter_by(action="access.revoke").all()
        assert (row.actor, row.agent_name, row.detail["permission"], row.detail["integration"]) == (
            "owner@example.com", "ledger", "aws_inventory_read", "aws-prod")

    # A manager does too, except an agent to agent pairing, which stays the owner's.
    second, pair = held("ledger"), held("ledger", permission="a2a_ask", integration="vault")
    assert revoke("manager@example.com", pair).status_code == 403
    assert revoke("manager@example.com", second).status_code == 200
    assert revoke("owner@example.com", pair).status_code == 200
    assert bab.revoked[1:] == [(second, "room@kobo"), (pair, "room@kobo")]

    # Another agent's grant, named through the owner's own agent, is not there to remove.
    theirs = held("vault")
    crossed = revoke("owner@example.com", theirs)
    assert (crossed.status_code, crossed.json()) == (404, {"error": "this agent holds no such permission"})
    assert revoke("owner@example.com", theirs, agent="vault").status_code == 403
    assert theirs in bab._grants and len(bab.revoked) == 3

    # A room operator revokes as before, under their own name.
    assert revoke("ops@example.com", theirs, agent="vault").json() == {"revoked": theirs}
    assert bab.revoked[-1] == (theirs, "ops@example.com")


def test_the_permission_service_files_an_agent_under_its_group(tmp_path, fake_storage):
    """Gate (authorization): The permission service files an agent under its group.

    The group is what an operator sets and the room gates on. The card's `team`
    is a label its owner types, so it never decides where an agent is filed, and
    a move tells the permission service at once, not at the next boot."""
    from kobo_api.config import GroupChoice

    bab = FakeBab()
    c, h = _room(tmp_path, fake_storage, bab=bab,
                 groups=[GroupChoice(name="sre", okta_group="okta-sre")])

    moved = c.patch("/api/agents/ledger/metadata", json={"group": "sre", "team": "anything"}, headers=h)
    assert moved.status_code == 200, moved.text
    actor, agents = bab.topologies[-1]
    assert actor == "ops@example.com"
    assert [(a["name"], a["team"]) for a in agents] == [("ledger", "sre")]

    back = c.patch("/api/agents/ledger/metadata", json={"group": "shared"}, headers=h)
    assert back.status_code == 200, back.text
    assert [(a["name"], a["team"]) for a in bab.topologies[-1][1]] == [("ledger", "shared")]


def test_access_is_off_without_bab(tmp_path, fake_storage):
    """Gate (authorization): Access is off without bab."""
    c, h = _room(tmp_path, fake_storage, bab=None)
    assert c.get("/api/access/picker", headers=h).status_code == 404
    assert c.get("/api/agents/ledger/access", headers=h).status_code == 404
    assert c.get("/api/admin/access/requests", headers=h).status_code == 404
    assert c.get("/api/agents/ledger/leases", headers=h).json()["available"] is False
    cards = {a["id"]: a for a in c.get("/api/admin/addons", headers=h).json()["addons"]}
    assert cards["access"]["state"] == "off"


# --- from test_admin_store.py ---


@pytest.fixture
def session__admin_store(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    s = factory()
    yield s
    s.close()


def test_connect_an_integration_then_a_grant_no_wider_than_its_base_access(session__admin_store):
    """Gate (authorization): Connect an integration then a grant no wider than its base access."""
    row = admin_store.put_integration(
        session__admin_store, vendor="Datadog", name="Datadog", base_access="read",
        spec={"address": "https://mcp.datadoghq.com"}, credential_ref="apps/kobo/integrations/datadog",
        actor="kyle@example.com",
    )
    session__admin_store.commit()
    assert row.id == "datadog" and row.state == "pending"

    grant = admin_store.put_grant(session__admin_store, agent_name="sage", integration_id="datadog", access="read", actor="kyle@example.com")
    session__admin_store.commit()
    assert grant.state == "pending"

    with pytest.raises(admin_store.AdminStoreError, match="read-only"):
        admin_store.put_grant(session__admin_store, agent_name="sage", integration_id="datadog", access="write", actor="kyle@example.com")

    actions = [e.action for e in admin_store.audit_events(session__admin_store)]
    assert actions == ["grant.create", "integration.connect"]


def test_disconnect_takes_the_grants_with_it(session__admin_store):
    """Gate (authorization): Disconnect takes the grants with it."""
    admin_store.put_integration(session__admin_store, vendor="Jira", name="Jira", base_access="read", spec={}, credential_ref=None, actor="a@example.com")
    admin_store.put_grant(session__admin_store, agent_name="sage", integration_id="jira", access="read", actor="a@example.com")
    session__admin_store.commit()

    admin_store.remove_integration(session__admin_store, "jira", actor="a@example.com")
    session__admin_store.commit()

    assert admin_store.list_integrations(session__admin_store) == []
    assert admin_store.list_grants(session__admin_store) == []
    assert admin_store.audit_events(session__admin_store)[0].action == "integration.disconnect"


def test_a_builtin_role_cannot_be_deleted(session__admin_store):
    """Gate (authorization): A builtin role cannot be deleted."""
    admin_store.put_role(session__admin_store, name="Admin", description="", groups=["platform-admins"], spec={}, actor="a@example.com", builtin=True)
    session__admin_store.commit()
    with pytest.raises(admin_store.AdminStoreError, match="built-in"):
        admin_store.delete_role(session__admin_store, "admin", actor="a@example.com")
    admin_store.put_role(session__admin_store, name="Temp", description="", groups=[], spec={}, actor="a@example.com")
    session__admin_store.commit()
    admin_store.delete_role(session__admin_store, "temp", actor="a@example.com")
    session__admin_store.commit()
    assert [r.id for r in admin_store.list_roles(session__admin_store)] == ["admin"]


# --- from test_api_admin_connections.py ---


GATEWAY_REPO = "example-org/gateway-config"


def _card(name: str, vendor: str | None, scope: str | None, tools: list[tuple[str, dict]], **labels: str) -> dict:
    return {"name": name, "card": {
        "handler": name, "description": name, "required_scope": scope, "activation": "always",
        "labels": {"vendor": vendor, **labels} if vendor else dict(labels),
        "tools": [{"name": tool, "description": tool, **extra} for tool, extra in tools]}}


# The gateway's handler cards as `GET /admin/cards` answers (liminal 0.10.0), in the shapes an
# install's handlers declare them: what each permission opens is derived from these.
GATEWAY_CARDS: list[dict] = [
    _card("aws", "aws", "aws:read", [("call", {"permissions": ["*"], "risk": "irreversible"})]),
    _card("datadog", "datadog", "datadog:read", [("metric_query", {"permissions": ["datadog_metrics_read"], "risk": "low"}),
                                                 ("monitor_get", {"permissions": ["datadog_monitors_read"], "risk": "low"})]),
    _card("gcp", "gcp", "gcp:read", [("compute_instances", {"permissions": ["gcp_compute_read"], "risk": "low"}),
                                     ("gke_clusters", {"permissions": ["gcp_gke_read"], "risk": "low"}),
                                     ("log_entries", {"permissions": ["gcp_logging_read"], "risk": "low"})]),
    _card("github-clone", "github", "github:read", [("clone_token", {"permissions": ["github_repos_read"], "risk": "low"})],
          audience="own-code"),
    _card("github-write", "github", "github:review", [
        ("comment_on_pull_request", {"permissions": ["github_pulls_review", "github_pulls_write"], "risk": "write"}),
        ("open_pull_request", {"permissions": ["github_pulls_write"], "required_scope": "github:write", "risk": "write"})]),
    _card("jira-write", "atlassian", "atlassian:jira-write", [
        ("create_issue", {"permissions": ["atlassian_jira_issues_write"], "risk": "write"})]),
    _card("okta", "okta", "okta:read", [
        ("find_user", {"permissions": ["*"], "risk": "low"}),
        ("add_user_to_group", {"permissions": ["okta_access_write"], "required_scope": "okta:write", "risk": "write"})]),
    _card("gworkspace", "gworkspace", "gworkspace:read", [
        ("read_file", {"permissions": ["gworkspace_files_read", "gworkspace_files_write"], "risk": "low"}),
        ("write_sheet", {"permissions": ["gworkspace_files_write"], "required_scope": "gworkspace:write", "risk": "write"})]),
    # No vendor: no permission opens it.
    _card("scratchpad", None, None, [("write", {})], tier="builtin"),
]


def _lanes(cards: list[dict] | None = None):
    """The lanes those cards make, as the room derives them."""
    from kobo_api.gateway_lane import Lanes, parse_cards
    return Lanes(cards=parse_cards(GATEWAY_CARDS if cards is None else cards), known=True)


class FakeLiminalAdmin:
    def __init__(self, grants: list[GatewayGrant] | None = None, *, fail: str | None = None,
                 targets_unsupported: bool = False, refuse_target: str | None = None,
                 cards: list[dict] | None = None):
        self.grants = {(g.issuer, g.persona): g for g in (grants or [])}
        # The handlers' cards (liminal 0.10.0); `cards_fail` makes the read fail as a
        # gateway that cannot answer does.
        self.cards_listed: list[dict] = GATEWAY_CARDS if cards is None else cards
        self.cards_fail: str | None = None
        self.writes: list[GatewayGrant] = []
        self.revokes: list[tuple[str, str]] = []
        self._fail = fail
        # Targets through the admin plane (liminal 0.9.0, liminal#222): what the gateway
        # holds live, and every call in order. `targets_unsupported` is an older gateway
        # without the routes; `refuse_target` is the 409/422 sentence a PUT gets.
        self.targets: dict[str, dict] = {}
        self.target_calls: list[tuple[str, str]] = []
        self._targets_unsupported = targets_unsupported
        self._refuse_target = refuse_target

    def list_targets(self) -> list[dict]:
        self.target_calls.append(("list", ""))
        return [{"name": n, "source": "live", "status": "ready", "spec": dict(s)} for n, s in self.targets.items()]

    def put_target(self, name: str, spec: dict) -> dict:
        self.target_calls.append(("put", name))
        if self._targets_unsupported:
            raise ClientError(TARGETS_UNSUPPORTED)
        if self._refuse_target:
            raise ClientError(self._refuse_target)
        self.targets[name] = dict(spec)
        return {"name": name, "status": "ready"}

    def delete_target(self, name: str) -> dict:
        self.target_calls.append(("delete", name))
        if self._targets_unsupported:
            raise ClientError(TARGETS_UNSUPPORTED)
        if name not in self.targets:
            raise TargetNotFound(f"no live target {name!r}")
        del self.targets[name]
        return {"removed": name}

    def list_grants(self) -> list[GatewayGrant]:
        if self._fail:
            raise ClientError(self._fail)
        return list(self.grants.values())

    def grant(self, grant: GatewayGrant) -> None:
        if self._fail:
            raise ClientError(self._fail)
        self.writes.append(grant)
        self.grants[(grant.issuer, grant.persona)] = grant

    def revoke(self, issuer: str, persona: str) -> None:
        self.revokes.append((issuer, persona))
        self.grants.pop((issuer, persona), None)

    def cards(self) -> list[dict]:
        if self.cards_fail:
            raise ClientError(self.cards_fail)
        return [dict(c) for c in self.cards_listed]


def _client__api_admin_connections(tmp_path, fake_storage, *, github: FakeGitHub, admin, config_overrides=None):
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    values = {
        "workdir": tmp_path / "work", "iap_audience": WHOAMI_AUDIENCE, "operators": ["ops@example.com"],
        "admin_panel": True, "sero_url": "http://sero.internal", "gateway_config_repo": GATEWAY_REPO,
        "gateway_namespace": "liminal", "liminal_admin_url": "http://liminal-admin.liminal.svc",
    }
    values.update(config_overrides or {})
    private_key, jwk = _generate_jwk__api_org_status()
    clients = Clients(github=github, gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                      kubectl=FakeKubectl(), storage=fake_storage, sero=FakeSero(), cabal=FakeCabal())
    clients.liminal_admin = admin
    app = create_app(session_factory, config=Config(**values), clients=clients, iap_jwks_fetcher=_fetcher__api_org_status(jwk))
    with session_factory() as s:
        for name, group in (("janus", "platform"), ("sage", "data")):
            s.add(Agent(name=name, persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                        status=AgentStatus.READY, repo_full_name=f"example-org/agent-{name}", group_name=group))
        s.commit()
    return TestClient(app), {ASSERTION_HEADER: _sign_whoami(private_key, email="ops@example.com")}


def _connect_datadog(client, headers, base_access="read"):
    r = client.post("/api/admin/integrations", json={"vendor": "datadog", "name": "Datadog", "base_access": base_access,
                    "credential": "dd-token", "address": "https://mcp.datadoghq.com/mcp", "trust": "untrusted"}, headers=headers)
    assert r.status_code == 201, r.text


def test_a_write_lane_is_never_wider_than_the_integration(tmp_path, fake_storage):
    """Gate (authorization): A write lane is never wider than the integration."""
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"grants.toml": ""})
    client, headers = _client__api_admin_connections(tmp_path, fake_storage, github=github, admin=FakeLiminalAdmin())
    _connect_datadog(client, headers, base_access="read")

    r = client.put("/api/admin/connections/sage/datadog", json={"access": "write"}, headers=headers)

    assert r.status_code == 409 and "read-only" in r.json()["error"]


def test_revoke_removes_the_lane_live_and_from_the_file(tmp_path, fake_storage):
    """Gate (authorization): Revoke removes the lane live and from the file."""
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"grants.toml": ""}, track_pushed_content=True)
    admin = FakeLiminalAdmin()
    client, headers = _client__api_admin_connections(tmp_path, fake_storage, github=github, admin=admin)
    _connect_datadog(client, headers)
    client.put("/api/admin/connections/sage/datadog", json={"access": "read"}, headers=headers)

    r = client.delete("/api/admin/connections/sage/datadog", headers=headers)

    assert r.status_code == 200 and r.json()["state"] == "revoked"
    assert admin.revokes == [("cabal-core", "sage")]
    assert 'persona = "sage"' not in github.pushed_file("grants.toml")


# --- from test_api_admin_integrations.py ---


GATEWAY_REPO = "example-org/gateway-config"


def _client__api_admin_integrations(tmp_path, fake_storage, config: Config, *, github: FakeGitHub, sero: FakeSero | None):
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    private_key, jwk = _generate_jwk__api_org_status()
    client = TestClient(
        create_app(
            session_factory,
            config=config,
            clients=Clients(
                github=github, gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                kubectl=FakeKubectl(), storage=fake_storage, sero=sero,
            ),
            iap_jwks_fetcher=_fetcher__api_org_status(jwk),
        )
    )
    return client, {ASSERTION_HEADER: _sign_whoami(private_key, email="ops@example.com")}


def _config(tmp_path, **overrides) -> Config:
    values = {
        "workdir": tmp_path / "work", "iap_audience": WHOAMI_AUDIENCE, "operators": ["ops@example.com"],
        "admin_panel": True, "sero_url": "http://sero.internal", "gateway_config_repo": GATEWAY_REPO,
        "gateway_namespace": "liminal",
    }
    values.update(overrides)
    return Config(**values)


class FakeAwsAdmin:
    """The gateway's admin plane as the AWS flow sees it: who the gateway is,
    and whether AWS lets it assume a role."""

    def __init__(self, *, refuse: str | None = None, identity_error: str | None = None):
        self.probes: list[tuple[str, str]] = []
        self._refuse = refuse
        self._identity_error = identity_error

    def aws_identity(self, audience: str) -> dict[str, str]:
        if self._identity_error:
            raise ClientError(self._identity_error)
        return {"issuer": "https://accounts.google.com", "subject": "1234567890", "email": "gw@p.iam.gserviceaccount.com", "audience": audience}

    def aws_probe(self, role_arn: str, audience: str) -> dict[str, str]:
        self.probes.append((role_arn, audience))
        if self._refuse:
            raise ClientError(self._refuse)
        return {"account": role_arn.split(":")[4], "arn": f"arn:aws:sts::{role_arn.split(':')[4]}:assumed-role/KoboAccess-Role/probe", "role_arn": role_arn}

    def list_grants(self):
        return []


REGISTRY = 'service_audience = "liminal"\n\n[tool_extras]\n\n[tool_extras."gateway.clusters"."dev/a"]\nproject_number = "1"\n'


AWS_ROLE = "arn:aws:iam::123456789012:role/KoboAccess-Role"


def _access_client(tmp_path, fake_storage, *, github=None, bab=None):
    client, headers = _client__api_admin_integrations(tmp_path, fake_storage, _config(tmp_path, bab_url="http://bab.bab.svc:8080"),
                              github=github or FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True),
                              sero=FakeSero())
    client.app.state.clients.bab = bab or FakeBab(integrations=[])
    return client, headers


HUB = "arn:aws:iam::999999999999:role/KoboAccess-Hub"


def test_a_role_aws_refuses_is_not_written_anywhere(tmp_path, fake_storage):
    """Gate (authorization): A role aws refuses is not written anywhere."""
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _client__api_admin_integrations(tmp_path, fake_storage, _config(tmp_path), github=github, sero=FakeSero())
    client.app.state.clients.liminal_admin = FakeAwsAdmin(refuse="AWS refused the role: AccessDenied Not authorized to perform sts:AssumeRoleWithWebIdentity")
    body = {"vendor": "aws", "name": "AWS", "base_access": "read", "auth": "aws_role", "identity": {"role_arn": AWS_ROLE}}
    response = client.post("/api/admin/integrations", json=body, headers=headers)
    assert response.status_code == 409
    assert "AccessDenied" in response.json()["error"] and "connect again" in response.json()["error"]
    assert client.get("/api/admin/integrations", headers=headers).json()["integrations"] == []
    assert not github._pushed_trees, "nothing was pushed to the gateway repo"


def test_with_access_on_an_aws_role_is_probed_by_bab_and_connected_there_not_on_the_gateway(tmp_path, fake_storage):
    """Gate (authorization): With access on an aws role is probed by bab and connected there not on the gateway."""
    bab = FakeBab(integrations=[])
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=bab)
    body = {"vendor": "aws", "name": "acme-audit", "base_access": "read", "auth": "aws_role", "identity": {"role_arn": AWS_ROLE}}
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert bab.probes == [(AWS_ROLE, "sts.amazonaws.com")]
    assert row["state"] == "applied" and "the permission service assumed the role" in row["state_detail"]
    assert "connected in the permission service" in row["state_detail"]
    (integ,) = bab.integrations("x")
    assert integ["integration"] == row["id"] and integ["vendor"] == "aws"
    assert integ["spec"] == {"role_arn": AWS_ROLE, "audience": "sts.amazonaws.com", "name": "acme-audit"}
    # The ceiling is every read permission the catalogue offers for the vendor.
    assert integ["ceiling"] == ["aws_cloudtrail_lake_query", "aws_inventory_read"]
    assert not github._pushed_trees, "the gateway has nothing to learn: leases come from the permission service"
    # A refused role is saved nowhere.
    r = client.post("/api/admin/integrations", json={**body, "name": "bad", "identity": {"role_arn": "arn:aws:iam::123456789012:role/refuse-me"}}, headers=headers)
    assert r.status_code == 409 and "AccessDenied" in r.json()["error"]
    assert len(bab.integrations("x")) == 1
    # Disconnect takes it out of the permission service too.
    out = client.delete(f"/api/admin/integrations/{row['id']}", headers=headers).json()
    assert out["access"].startswith("removed")
    assert bab.integrations("x") == []


def test_an_aws_account_connected_for_its_bedrock_models_only_has_no_ceiling_and_is_never_offered(tmp_path, fake_storage):
    """Gate (authorization, owner ruling 2026-11-02): the models-only shape of the AWS sheet
    is a role with the Bedrock permissions and nothing else. Its setup page is a plain role
    with the trust policy and the Bedrock policy (no module, no template); connecting it
    puts the Bedrock models on the row and the row into the permission service with an
    empty ceiling; and the Access picker leaves it out, because nothing could be granted
    there, while the row still stands under Integrations."""
    bab = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)

    page = client.get("/api/admin/integrations/aws/setup?mode=models&integration=acme-models", headers=headers).json()
    assert page["mode"] == "models" and page["role_name"] == "KoboModels-Bedrock" and page["chosen"] == []
    assert 'resource "aws_iam_role" "kobo_models"' in page["terraform"] and 'resource "aws_iam_role_policy" "kobo_bedrock"' in page["terraform"]
    assert "module " not in page["terraform"] and 'output "kobo_role_arn"' in page["terraform"]
    assert page["bedrock_policy"] and page["cloudformation"] == {"template": "", "parameters": {}}
    role_page = client.get("/api/admin/integrations/aws/setup?mode=role&integration=acme-models", headers=headers).json()
    assert page["trust_policy"] == role_page["trust_policy"]

    body = {"vendor": "aws", "name": "acme-models", "base_access": "read", "auth": "aws_role",
            "identity": {"role_arn": AWS_ROLE, "models_only": "1", "models_region": "us-east-1"}}
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied", row
    assert row["spec"]["models"] == {"provider": "bedrock", "region": "us-east-1", "role_arn": AWS_ROLE}
    assert row["spec"]["models_only"] is True
    assert row["spec"]["identity"] == {"role_arn": AWS_ROLE, "audience": "sts.amazonaws.com"}
    assert "nothing to grant" in row["state_detail"] and "Bedrock models only" in row["state_detail"]
    (integ,) = bab.integrations("x")
    assert integ["integration"] == "acme-models" and integ["ceiling"] == []

    # A second account, connected the ordinary way, is offered; the models-only one is not.
    client.post("/api/admin/integrations", json={**body, "name": "acme-audit", "identity": {"role_arn": AWS_ROLE}}, headers=headers)
    aws = next(v for v in client.get("/api/access/picker", headers=headers).json()["vendors"] if v["id"] == "aws")
    assert [a["id"] for a in aws["accounts"]] == ["acme-audit"] and aws["connected"] is True
    assert sorted(r["id"] for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]) == ["acme-audit", "acme-models"]


def test_connections_the_permission_service_holds_show_in_the_list_and_can_be_removed(tmp_path, fake_storage):
    """Gate (authorization): Connections the permission service holds show in the list and can be removed."""
    bab = FakeBab()  # its default integration, connected straight into bab, never through the panel
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    rows = client.get("/api/admin/integrations", headers=headers).json()["integrations"]
    (row,) = rows
    assert row["id"] == "aws-prod" and row["spec"]["source"] == "access" and row["state"] == "applied"
    assert "connected in the permission service" in row["state_detail"]
    out = client.delete("/api/admin/integrations/aws-prod", headers=headers).json()
    assert out["access"].startswith("removed") and bab.integrations("x") == []


def test_an_organization_then_its_accounts_register_themselves(tmp_path, fake_storage):
    """Gate (authorization): An organization then its accounts register themselves."""
    bab = FakeBab(integrations=[])
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=bab)

    # The organization's set-up page: the hub role, trusting the room's identity (oaud, not aud),
    # and the one spoke template every member account gets, with the organization's external id.
    page = client.get("/api/admin/integrations/aws/setup?mode=org&integration=acme-aws", headers=headers).json()
    assert page["mode"] == "org" and page["role_name"] == "KoboAccess-Hub" and page["spoke_role_name"] == "KoboAccess-Role"
    assert 'room_service_account_unique_id = "102000000000000000000"' in page["terraform"]
    assert '"accounts.google.com:oaud": "sts.amazonaws.com"' in page["trust_policy"]
    assert "sts:AssumeRole" in page["permissions_policy"] and "organizations:ListAccounts" in page["permissions_policy"]
    assert page["external_id"] == "ext-acme-aws" and page["hub_role_arn"] is None
    assert 'external_id    = "ext-acme-aws"' in page["spoke_terraform"]
    assert "create-stack-set" in page["stackset"] and "ParameterKey=ExternalId,ParameterValue=ext-acme-aws" in page["stackset"]
    assert page["cloudformation"]["parameters"]["ExternalId"] == "ext-acme-aws"

    # Connect the organization: probed, a bab row of kind org with no ceiling and the external
    # id, then its accounts checked through the hub: the one carrying the role is connected.
    row = client.post("/api/admin/integrations", json={"vendor": "aws", "name": "acme-aws", "base_access": "read", "auth": "aws_hub",
                                                        "identity": {"hub_role_arn": HUB}}, headers=headers).json()
    assert row["id"] == "acme-aws" and row["state"] == "applied" and row["spec"]["kind"] == "org", row
    assert "1 account(s) carry the role and are connected, 1 do not yet" in row["state_detail"]
    assert bab.probes[0] == (HUB, "sts.amazonaws.com") and bab.discoveries == [("acme-aws", "KoboAccess-Role")]
    rows = {i["integration"]: i for i in bab.integrations("x")}
    assert rows["acme-aws"]["kind"] == "org" and rows["acme-aws"]["ceiling"] == [] and rows["acme-aws"]["hub_role_arn"] == HUB
    assert rows["acme-aws"]["spec"]["external_id"] == "ext-acme-aws"
    acct = rows["acme-prod"]
    assert acct["parent"] == "acme-aws" and acct["kind"] == "account" and acct["account_id"] == "111111111111"
    assert acct["spec"]["spoke_role_arn"] == "arn:aws:iam::111111111111:role/KoboAccess-Role"
    assert "external_id" not in acct["spec"], "a discovered account leases with the organization's external id"
    assert acct["ceiling"] == ["aws_cloudtrail_lake_query", "aws_inventory_read"]
    assert not github._pushed_trees, "nothing goes to the gateway: leases come from the permission service"

    # Now the page knows the hub, and the organization's accounts list one connected, one waiting.
    page = client.get("/api/admin/integrations/aws/setup?mode=org&integration=acme-aws", headers=headers).json()
    assert page["hub_role_arn"] == HUB and f'hub_role_arn   = "{HUB}"' in page["spoke_terraform"]
    accts = {a["id"]: a for a in client.get("/api/admin/integrations/acme-aws/accounts", headers=headers).json()["accounts"]}
    assert accts["111111111111"]["connected"] is True and accts["111111111111"]["integration"] == "acme-prod"
    assert accts["222222222222"]["connected"] is False
    panel = {r["id"]: r for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]}
    assert panel["acme-aws"]["spec"]["kind"] == "org" and panel["acme-prod"]["spec"]["parent"] == "acme-aws"
    assert panel["acme-prod"]["spec"]["account_id"] == "111111111111" and panel["acme-prod"]["state"] == "applied"

    # Check again later: the second account gained the role; it is connected, the first left alone.
    bab.reachable_accounts = {"111111111111", "222222222222"}
    found = client.post("/api/admin/integrations/acme-aws/accounts/check", headers=headers).json()
    assert [a["id"] for a in found["already"]] == ["111111111111"]
    assert [(a["id"], a["integration"]) for a in found["connected"]] == [("222222222222", "acme-data")]
    assert found["without_role"] == []
    bad = client.post("/api/admin/integrations/acme-prod/accounts/check", headers=headers)
    assert bad.status_code == 409

    # An organization connected before ids were per organization gets its id on the first check.
    bab._integrations.append({"integration": "older-aws", "vendor": "aws", "ceiling": [], "kind": "org", "parent": None, "name": "older-aws",
                              "account_id": None, "hub_role_arn": HUB, "spec": {"hub_role_arn": HUB, "name": "older-aws"},
                              "created_at": "2026-10-28T12:00:00", "updated_at": "2026-10-28T12:00:00"})
    found = client.post("/api/admin/integrations/older-aws/accounts/check", headers=headers).json()
    older = next(i for i in bab.integrations("x") if i["integration"] == "older-aws")
    assert older["spec"]["external_id"] == "ext-older-aws" and older["kind"] == "org"
    assert [a["id"] for a in found["connected"]] == ["111111111111", "222222222222"]

    # The picker offers both accounts under their organization; the organization itself never.
    picker = {v["id"]: v for v in client.get("/api/access/picker", headers=headers).json()["vendors"]}["aws"]
    assert {o["id"] for o in picker["organizations"]} == {"acme-aws", "older-aws"}
    by_id = {a["id"]: a for a in picker["accounts"]}
    assert by_id["acme-prod"]["connected"] is True and by_id["acme-prod"]["organization"] == "acme-aws"
    assert by_id["acme-data"]["connected"] is True
    assert "acme-aws" not in by_id, "an organization itself is never offered for a lease"

    # An account's own set-up page still exists for a role made by hand: it names the organization's id.
    page = client.get("/api/admin/integrations/aws/setup?mode=account&integration=acme-x&parent=acme-aws&account_id=333333333333", headers=headers).json()
    assert page["external_id"] == "ext-acme-aws" and '"sts:ExternalId": "ext-acme-aws"' in page["trust_policy"]
    bad = client.get("/api/admin/integrations/aws/setup?mode=account&integration=x&parent=nope&account_id=111111111111", headers=headers)
    assert bad.status_code == 409


GCP_PROJECT = "example-prod-1234"


def _gcp_bab() -> FakeBab:
    bab = FakeBab(integrations=[])
    bab._catalogue["gcp"] = GCP_CATALOGUE
    return bab


def test_the_picker_says_which_permissions_open_no_tool():
    """Gate (kobo#474): a permission that could be granted and that no tool uses is
    marked in the picker, so the page greys it instead of offering access that does
    nothing. Google Cloud and Datadog go by permission (the model-access row and
    Datadog's SLOs open no tool), AWS serves every permission through one tool,
    GitHub goes by level, and a vendor the room has no lane for (Azure), or a row
    the catalogue gained since, opens nothing until the room learns its tool. And
    whatever the room says opens a tool has a lane to carry it to the agent. Which handler
    tool a permission opens is the gateway's to say (its cards); before the room has read
    them no handler opens, so only what the room's own targets serve is offered."""
    from kobo_api.bab import picker
    from kobo_api.gateway_lane import Lanes

    bab = _gcp_bab()
    bab._catalogue["azure"] = {"vendor": "azure", "tiers": [], "groups": [{"name": "Management", "permissions": [
        {"name": "azure_resources_read", "tier": "read", "description": "Everything in the subscription, read-only"}]}]}
    bab._catalogue["datadog"]["groups"][0]["permissions"].append({"name": "datadog_slos_read", "tier": "read", "description": "SLOs"})
    bab._catalogue["github"]["groups"][0]["permissions"].append({"name": "github_releases_write", "tier": "mutate", "description": "new"})

    lanes = _lanes()
    tools = {v["id"]: {p["name"]: p["tool"] for g in v["groups"] for p in g["permissions"]}
             for v in picker(bab, "x", lanes=lanes)}

    assert tools["gcp"] == {"gcp_compute_read": True, "gcp_logging_read": True, "gcp_vertex_ai_user": False}
    assert tools["datadog"] == {"datadog_monitors_read": True, "datadog_slos_read": False}
    assert all(tools["aws"].values()) and tools["aws"]
    assert tools["github"] == {"github_repos_read": True, "github_pulls_review": True, "github_pulls_write": True,
                               "github_releases_write": False}
    assert tools["azure"] == {"azure_resources_read": False}
    assert all(lanes.lane_for(v, p) for v, ps in tools.items() for p, tool in ps.items() if tool)
    unread = {v["id"]: {p["name"]: p["tool"] for g in v["groups"] for p in g["permissions"]}
              for v in picker(bab, "x", lanes=Lanes())}
    assert not any(unread["gcp"].values()) and not any(unread["aws"].values()) and not any(unread["azure"].values())
    assert unread["github"]["github_repos_read"] and unread["datadog"] == {"datadog_monitors_read": True, "datadog_slos_read": False}


def test_a_google_cloud_project_is_probed_through_the_permission_service_and_held_there_with_the_read_ceiling(tmp_path, fake_storage):
    """Gate (authorization, kobo#390): a project connects only after the permission service
    reads it as its own identity (and Vertex AI there when the models box is ticked); the
    row is held there with every gcp read permission as the ceiling, the room's row carries
    the models spec the model gateway reads, and a refused or malformed project is written
    nowhere."""
    bab = _gcp_bab()
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=bab)
    body = {"vendor": "gcp", "name": "Example prod", "base_access": "read", "auth": "gcp_identity",
            "identity": {"project": GCP_PROJECT, "models_provider": "vertex_ai", "models_location": "us-east5"}}
    response = client.post("/api/admin/integrations", json=body, headers=headers)
    assert response.status_code == 201, response.text
    row = response.json()
    # The probe named the project, no service account, and the Vertex AI read at the location.
    assert bab.gcp_probes == [{
        "project": GCP_PROJECT, "service_account": None, "vertex_location": "us-east5",
        "vertex_url": f"https://us-east5-aiplatform.googleapis.com/v1/projects/{GCP_PROJECT}/locations/us-east5/publishers/google/models?pageSize=1",
    }]
    assert row["id"] == "example-prod" and row["state"] == "applied" and row["credential_ref"] is None
    assert "Google Cloud agreed" in row["state_detail"] and "Vertex AI answers at us-east5" in row["state_detail"]
    assert row["spec"]["kind"] == "account" and row["spec"]["project"] == GCP_PROJECT
    assert row["spec"]["models"] == {"provider": "vertex_ai", "project": GCP_PROJECT, "location": "us-east5"}
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "gcp" and integ["kind"] == "account" and integ["parent"] is None
    assert integ["spec"] == {"project": GCP_PROJECT, "service_account": None, "name": "Example prod"}
    assert integ["ceiling"] == ["gcp_compute_read", "gcp_logging_read", "gcp_vertex_ai_user"]
    assert not github._pushed_trees, "the gateway has nothing to learn: leases come from the permission service"
    # The picker reads it as a project, under no parent.
    picker = {v["id"]: v for v in client.get("/api/access/picker", headers=headers).json()["vendors"]}["gcp"]
    assert picker["account_noun"] == "project" and picker["connected"] is True
    assert [(a["id"], a["organization"]) for a in picker["accounts"]] == [("example-prod", None)]
    # Without the box, no models spec and no Vertex read; the global location uses the plain host.
    plain = client.post("/api/admin/integrations", json={**body, "name": "Example data", "identity": {"project": "example-data-5678"}},
                        headers=headers).json()
    assert "models" not in plain["spec"] and bab.gcp_probes[-1] == {"project": "example-data-5678", "service_account": None}
    client.post("/api/admin/integrations", json={**body, "name": "Example lab", "identity": {
        "project": "example-lab-9012", "service_account": "narrow@example-lab-9012.iam.gserviceaccount.com",
        "models_provider": "vertex_ai", "models_location": "global"}}, headers=headers)
    assert bab.gcp_probes[-1]["vertex_url"].startswith("https://aiplatform.googleapis.com/v1/projects/example-lab-9012/locations/global/")
    assert bab.gcp_probes[-1]["service_account"] == "narrow@example-lab-9012.iam.gserviceaccount.com"
    # A project the identity cannot read, and a malformed id, are saved nowhere.
    refused = client.post("/api/admin/integrations", json={**body, "name": "nope", "identity": {"project": "refuse-me-1234"}}, headers=headers)
    assert refused.status_code == 409 and "lacks access" in refused.json()["error"] and "connect again" in refused.json()["error"]
    bad = client.post("/api/admin/integrations", json={**body, "name": "bad", "identity": {"project": "My Project"}}, headers=headers)
    assert bad.status_code == 409 and "project's id" in bad.json()["error"]
    assert len(bab.gcp_probes) == 4 and len(bab.integrations("x")) == 3, "the refused project was probed, the malformed one never reached the service"
    assert {r["id"] for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]} == {"example-prod", "example-data", "example-lab"}
    # Disconnect takes it out of the permission service too.
    out = client.delete(f"/api/admin/integrations/{row['id']}", headers=headers).json()
    assert out["access"].startswith("removed") and len(bab.integrations("x")) == 2


def test_a_google_cloud_folder_lists_its_whole_tree_and_an_admin_picks_the_projects_to_connect(tmp_path, fake_storage):
    """Gate (authorization, kobo#390, picked since 2026-11-09): a folder or organization is
    the hub shape: a row with no ceiling and nothing connected under it by itself. Check
    projects lists the whole tree (where each project sits, whether the identity can read it)
    and the admin picks; a picked project is read once, then held under ITS OWN id with the
    read ceiling. Unreadable, unlisted and repeated picks are reported, not written."""
    bab = _gcp_bab()
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    row = client.post("/api/admin/integrations", json={"vendor": "gcp", "name": "example-platform", "base_access": "read",
                                                        "auth": "gcp_parent", "identity": {"parent_resource": "folders/123"}},
                      headers=headers).json()
    assert row["id"] == "example-platform" and row["state"] == "applied" and row["spec"]["kind"] == "org", row
    assert row["spec"]["parent_resource"] == "folders/123"
    # Nothing under it connects by itself (2026-11-09): the detail counts the tree and points at the picker.
    assert "4 project(s) found under it, none connected yet: pick them under Check projects" in row["state_detail"]
    assert bab.gcp_probes == [] and bab.discoveries == []
    rows = {i["integration"]: i for i in bab.integrations("x")}
    assert rows["example-platform"]["kind"] == "org" and rows["example-platform"]["ceiling"] == []
    assert rows["example-platform"]["spec"] == {"parent_resource": "folders/123", "name": "example-platform"}
    assert [k for k in rows if k != "example-platform"] == []
    # Check projects lists the whole tree for picking: where each sits, whether the identity can read it.
    found = client.post("/api/admin/integrations/example-platform/accounts/check", headers=headers).json()
    assert found["connected"] == [] and found["already"] == [] and bab.discoveries == [("example-platform", None)]
    by_id = {a["id"]: a for a in found["accounts"]}
    assert [a["id"] for a in found["accounts"]] == [GCP_PROJECT, "example-data-5678", "example-lab-9012", "example-nested-3456"]
    assert by_id[GCP_PROJECT]["reachable"] is True and by_id[GCP_PROJECT]["folder_path"] == [] and by_id[GCP_PROJECT]["project_number"] == "100000000000"
    assert by_id["example-nested-3456"]["folder_path"] == ["Dev"] and by_id["example-nested-3456"]["reachable"] is False
    assert [a["id"] for a in found["without_role"]] == ["example-lab-9012", "example-nested-3456"]
    # The admin picks: a readable project connects under ITS OWN id (the gateway leases by it), one the
    # identity cannot read is refused with the service's sentence, one not under the parent is refused, and
    # a repeat leaves the connected one alone.
    bab.refused_projects.add("example-lab-9012")
    picked = client.post("/api/admin/integrations/example-platform/accounts/connect",
                         json={"projects": [GCP_PROJECT, "example-lab-9012", "elsewhere-9999"]}, headers=headers).json()
    assert [(a["id"], a["integration"]) for a in picked["connected"]] == [(GCP_PROJECT, GCP_PROJECT)]
    assert [(a["id"], a["reason"].split(":")[0]) for a in picked["refused"]] == [
        ("example-lab-9012", "the permission service refused the project example-lab-9012"),
        ("elsewhere-9999", "not under example-platform as the permission service lists it")]
    assert bab.gcp_probes[-2:] == [{"project": GCP_PROJECT}, {"project": "example-lab-9012"}]
    rows = {i["integration"]: i for i in bab.integrations("x")}
    prod = rows[GCP_PROJECT]
    assert prod["parent"] == "example-platform" and prod["kind"] == "account"
    assert prod["spec"] == {"project": GCP_PROJECT, "service_account": None, "name": "Example prod"}
    assert prod["ceiling"] == ["gcp_compute_read", "gcp_logging_read", "gcp_vertex_ai_user"]
    assert "example-lab-9012" not in rows and "elsewhere-9999" not in rows
    panel = {r["id"]: r for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]}
    assert panel[GCP_PROJECT]["name"] == "Example prod" and panel[GCP_PROJECT]["spec"]["parent"] == "example-platform"
    assert panel[GCP_PROJECT]["spec"]["project"] == GCP_PROJECT and panel[GCP_PROJECT]["spec"]["project_number"] == "123456789012"
    assert panel[GCP_PROJECT]["spec"]["folder_path"] == [] and panel[GCP_PROJECT]["state"] == "applied"
    again = client.post("/api/admin/integrations/example-platform/accounts/connect", json={"projects": [GCP_PROJECT]}, headers=headers).json()
    assert [a["id"] for a in again["already"]] == [GCP_PROJECT] and again["connected"] == []
    # Later the lab project is granted: the picker shows it readable and it connects on the next pick.
    bab.reachable_projects.add("example-lab-9012")
    bab.refused_projects.discard("example-lab-9012")
    assert {a["id"]: a["reachable"] for a in client.post("/api/admin/integrations/example-platform/accounts/check", headers=headers).json()["accounts"]}["example-lab-9012"] is True
    picked = client.post("/api/admin/integrations/example-platform/accounts/connect", json={"projects": ["example-lab-9012"]}, headers=headers).json()
    assert [a["integration"] for a in picked["connected"]] == ["example-lab-9012"]
    # The parent's projects, each connected or not; an empty or oversized pick is refused.
    projects = {a["id"]: a for a in client.get("/api/admin/integrations/example-platform/accounts", headers=headers).json()["accounts"]}
    assert projects[GCP_PROJECT]["connected"] is True and projects["example-data-5678"]["connected"] is False
    assert client.post("/api/admin/integrations/example-platform/accounts/connect", json={"projects": []}, headers=headers).status_code == 422
    assert client.post("/api/admin/integrations/example-platform/accounts/connect", json={"projects": ["a"] * 51}, headers=headers).status_code == 422
    assert client.post("/api/admin/integrations/example-prod-1234/accounts/connect", json={"projects": ["x-1234567"]}, headers=headers).status_code == 409
    # The picker offers the connected projects under their parent; the parent itself never.
    picker = {v["id"]: v for v in client.get("/api/access/picker", headers=headers).json()["vendors"]}["gcp"]
    assert [o["id"] for o in picker["organizations"]] == ["example-platform"]
    by_id = {a["id"]: a for a in picker["accounts"]}
    assert by_id[GCP_PROJECT]["organization"] == "example-platform" and "example-platform" not in by_id
    assert "example-data-5678" not in by_id, "an unpicked project is not offered"
    # An organization is the other parent shape; a badly named one is refused.
    assert client.post("/api/admin/integrations", json={"vendor": "gcp", "name": "x", "base_access": "read", "auth": "gcp_parent",
                                                         "identity": {"parent_resource": "folder-123"}}, headers=headers).status_code == 409


def test_an_organization_with_the_vertex_tick_names_the_models_project_and_the_gateway_serves_it(tmp_path, fake_storage):
    """Wire shape the model gateway reads (kobo#405): an organization row connected with
    the Vertex AI box ticked carries exactly `models = {provider, project, location}` for
    the NAMED project, the permission service listed that project's models at the location
    before anything was written, and `providers_from_rows` serves that project. A Vertex AI
    project the identity cannot read refuses the whole connect: no row here, none there."""
    from kobo_api import model_providers
    from kobo_api.models import AdminIntegration

    bab = _gcp_bab()
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    body = {"vendor": "gcp", "name": "example-org", "base_access": "read", "auth": "gcp_parent",
            "identity": {"parent_resource": "organizations/123456789012", "models_provider": "vertex_ai",
                         "models_project": "my-vertex-project", "models_location": "us-east5"}}
    refused = client.post("/api/admin/integrations", json={**body, "identity": {**body["identity"], "models_project": "refuse-me-1234"}},
                          headers=headers)
    assert refused.status_code == 409 and "lacks access" in refused.json()["error"] and "models pack" in refused.json()["error"]
    assert client.get("/api/admin/integrations", headers=headers).json()["integrations"] == [] and bab.integrations("x") == []
    unnamed = client.post("/api/admin/integrations", json={**body, "identity": {**body["identity"], "models_project": ""}}, headers=headers)
    assert unnamed.status_code == 409 and "Vertex AI project" in unnamed.json()["error"]

    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied" and row["spec"]["kind"] == "org", row
    assert row["spec"]["models"] == {"provider": "vertex_ai", "project": "my-vertex-project", "location": "us-east5"}
    assert bab.gcp_probes[-1] == {
        "project": "my-vertex-project", "service_account": None, "vertex_location": "us-east5",
        "vertex_url": "https://us-east5-aiplatform.googleapis.com/v1/projects/my-vertex-project/locations/us-east5/publishers/google/models?pageSize=1",
    }
    assert "Vertex AI answers at us-east5 in my-vertex-project" in row["state_detail"]
    # The organization itself is held with no ceiling, as before; its projects wait for the picker (2026-11-09).
    assert {i["integration"]: i["kind"] for i in bab.integrations("x")} == {"example-org": "org"}
    assert bab.integrations("x")[0]["spec"] == {"parent_resource": "organizations/123456789012", "name": "example-org"}
    rows = [AdminIntegration(id=r["id"], vendor=r["vendor"], name=r["name"], state=r["state"], spec=r["spec"], credential_ref=None)
            for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]]
    (provider,) = model_providers.providers_from_rows(rows)
    assert (provider.row_id, provider.provider, provider.project, provider.location) == ("example-org", "vertex_ai", "my-vertex-project", "us-east5")


def test_a_datadog_probe_the_permission_service_refuses_connects_nothing(tmp_path, fake_storage, monkeypatch):
    """Gate (integrity): a Datadog service account the permission service cannot mint from is
    connected nowhere: the Secret written for the probe is taken back, no row here, none in
    the service. A service not yet configured for Datadog keeps the Secret for its next
    restart and the row waits, saying so (kobo#322)."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "DATADOG_PROBE_PAUSE_S", 0)
    bab = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    kubectl = client.app.state.clients.kubectl
    body = {"vendor": "datadog", "name": "Datadog", "base_access": "read", "auth": "datadog_service_account",
            "identity": {"service_account_id": "refuse-me"}, "secrets": {"API_KEY": "dd-api", "MGMT_APP_KEY": "dd-mgmt"}}
    response = client.post("/api/admin/integrations", json=body, headers=headers)
    assert response.status_code == 409 and "connect again" in response.json()["error"]
    assert bab.integrations("x") == [] and client.get("/api/admin/integrations", headers=headers).json()["integrations"] == []
    assert ("bab", "bab-datadog") not in kubectl.secrets
    # Not read yet: the probe is tried for a while (the mounted Secret takes the kubelet a
    # moment), then the Secret stays, the row waits and says so.
    response = client.post("/api/admin/integrations", json={**body, "identity": {"service_account_id": "unconfigured-sa"}}, headers=headers)
    assert response.status_code == 201 and response.json()["state"] == "pending"
    assert "within a minute or two" in response.json()["state_detail"] and ("bab", "bab-datadog") in kubectl.secrets
    assert bab.datadog_probes.count("unconfigured-sa") == admin_integrations.DATADOG_PROBE_TRIES


def test_datadog_through_the_permission_service_adds_its_mcp_server_to_the_gateway(tmp_path, fake_storage):
    """Wire shape (gateway config): Datadog through the permission service opens the pull request
    that adds Datadog's MCP server as the `datadog-mcp` target with `service-headers` auth, so each
    agent's calls carry its own leased key; disconnecting opens the one that removes it, sub-tables
    and all (kobo#327)."""
    bab = FakeBab(integrations=[])
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True,
                        comparisons={"kobo/integration-datadog": BranchComparison(found=True, files=("targets.toml",), authors=(COMMIT_AUTHOR_EMAIL,))})
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=bab)
    body = {"vendor": "datadog", "name": "Datadog", "base_access": "read", "auth": "datadog_service_account",
            "identity": {"service_account_id": "11111111-2222-3333-4444-555555555555", "site": "us3.datadoghq.com"},
            "secrets": {"API_KEY": "dd-api", "MGMT_APP_KEY": "dd-mgmt"}}
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "pending" and row["spec"]["pull_request"].startswith("https://"), row
    assert row["spec"]["url"] == "https://mcp.us3.datadoghq.com/v1/mcp", "derived from the site when nothing is pasted"
    targets = github.pushed_file("targets.toml")
    for line in ('name = "datadog-mcp"', 'auth_method = "service-headers"', 'address = "https://mcp.us3.datadoghq.com/v1"',
                 "[target.credential_headers]", 'DD_APPLICATION_KEY = "DD_APP_KEY"', 'required_scope = "datadog:read"'):
        assert line in targets, line
    assert "dd-api" not in targets and "dd-mgmt" not in targets
    # The edit went out as the pull request's branch and never as a push to the gateway's
    # default branch (kobo 0.3.17: that push once doubled the stanza on main and took the
    # gateway down, since liminal refuses a duplicate target name).
    assert github.push_count == 0 and github.open_pr_calls[-1]["branch"] == "kobo/integration-datadog"
    assert targets.count('name = "datadog-mcp"') == 1
    # A stanza an operator wrote by hand under the same name, with its own comment, is
    # replaced rather than doubled.
    from kobo_api.admin_integrations import _without_stanza
    hand = ('[[target]]\nname = "other"\naddress = "https://o"\n\n# Datadog, by hand (two\n# comment lines).\n[[target]]\n'
            'name = "datadog-mcp"\naddress = "https://old"\n[target.credential_headers]\nDD_API_KEY = "DD_API_KEY"\n')
    assert _without_stanza(hand, "datadog-mcp") == '[[target]]\nname = "other"\naddress = "https://o"\n'
    # The add pull request merges: the next look at the pane finds out, the row is Connected
    # and the link is gone (kobo#327); the disconnect then opens the one that removes the
    # target whole, on its own branch.
    github.close_pr(GATEWAY_REPO, row["spec"]["pull_request"], "merged")
    listed = next(r for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"] if r["id"] == "datadog")
    assert listed["state"] == "applied" and "pull_request" not in listed["spec"] and "merged" in listed["state_detail"], listed
    out = client.delete(f"/api/admin/integrations/{row['id']}", headers=headers).json()
    assert out["gateway"].startswith("pull request open") and out["secret"] == "removed"
    assert github.open_pr_calls[-1]["branch"] == "kobo/integration-datadog-remove"
    targets = github.pushed_file("targets.toml")
    assert "datadog-mcp" not in targets and "[target.credential_headers]" not in targets
    # Adding again while that removal is still open closes it first: the row never links to a
    # pull request that would take its target away (seen live on dev, 2026-10-30).
    removal = out["gateway"].split(": ", 1)[1]
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert any(url == removal for _repo, url, _why in github.close_pr_calls), github.close_pr_calls
    assert github.open_pr_calls[-1]["branch"] == "kobo/integration-datadog"  # the fake hands every PR one url
    client.delete(f"/api/admin/integrations/{row['id']}", headers=headers)
    # A pasted address is kept without the `/mcp` the gateway adds itself.
    row = client.post("/api/admin/integrations", json={**body, "address": "https://mcp.us5.datadoghq.com/v1/mcp"}, headers=headers).json()
    assert row["spec"]["url"] == "https://mcp.us5.datadoghq.com/v1/mcp"


DATADOG_SA_BODY = {"vendor": "datadog", "name": "Datadog", "base_access": "read", "auth": "datadog_service_account",
                   "identity": {"service_account_id": "11111111-2222-3333-4444-555555555555", "site": "us3.datadoghq.com"},
                   "secrets": {"API_KEY": "dd-api", "MGMT_APP_KEY": "dd-mgmt"}}


def test_with_the_admin_plane_wired_datadog_mcp_target_goes_live_and_no_pull_request_opens(tmp_path, fake_storage):
    """Wire shape (gateway admin plane, liminal#222): a Datadog connect PUTs the `datadog-mcp`
    target to the gateway's admin plane as the stanza's keys, with `service-headers` auth and
    the leased-key headers, and opens no pull request; the disconnect DELETEs it and opens none
    either (kobo#327)."""
    from kobo_api.admin_integrations import datadog_target_spec
    from kobo_api.models import AdminIntegration
    admin = FakeLiminalAdmin()
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=FakeBab(integrations=[]))
    client.app.state.clients.liminal_admin = admin
    row = client.post("/api/admin/integrations", json=DATADOG_SA_BODY, headers=headers).json()
    assert row["state"] == "applied" and "live on the gateway" in row["state_detail"], row
    assert row["spec"]["gateway"] == "live" and "pull_request" not in row["spec"]
    assert github.open_pr_calls == []
    expected = datadog_target_spec(AdminIntegration(id=row["id"], vendor="datadog", name="Datadog", base_access="read",
                                                    created_by="ops@example.com", spec=row["spec"]))
    target = admin.targets["datadog-mcp"]
    assert target == expected
    assert target["auth_method"] == "service-headers" and target["required_scope"] == "datadog:read"
    assert target["credential_headers"] == {"DD_API_KEY": "DD_API_KEY", "DD_APPLICATION_KEY": "DD_APP_KEY"}
    assert "dd-api" not in str(target) and "dd-mgmt" not in str(target)
    out = client.delete(f"/api/admin/integrations/{row['id']}", headers=headers).json()
    assert out["gateway"] == "removed from the gateway" and "datadog-mcp" not in admin.targets
    assert github.open_pr_calls == []


def test_an_admin_plane_without_target_routes_falls_back_to_the_pull_request(tmp_path, fake_storage):
    """Wire shape (gateway config): a gateway whose admin plane predates targets (before liminal
    0.9.0) still gets the `datadog-mcp` target by pull request, and the row says why."""
    admin = FakeLiminalAdmin(targets_unsupported=True)
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=FakeBab(integrations=[]))
    client.app.state.clients.liminal_admin = admin
    row = client.post("/api/admin/integrations", json=DATADOG_SA_BODY, headers=headers).json()
    assert row["state"] == "pending" and row["spec"]["pull_request"].startswith("https://"), row
    assert "does not take targets yet" in row["state_detail"] and admin.targets == {}
    assert 'name = "datadog-mcp"' in github.pushed_file("targets.toml")


def test_a_target_the_gateway_refuses_fails_the_row_and_opens_no_pull_request(tmp_path, fake_storage):
    """Gate (integrity): a spec the gateway's admin plane refuses (409 file-owned, 422 invalid) is
    not sent round again as a pull request; the row is Failed with the gateway's sentence."""
    admin = FakeLiminalAdmin(refuse_target="target 'datadog-mcp' is owned by the gateway's config file")
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=FakeBab(integrations=[]))
    client.app.state.clients.liminal_admin = admin
    row = client.post("/api/admin/integrations", json=DATADOG_SA_BODY, headers=headers).json()
    assert row["state"] == "failed" and "the gateway refused the target: target 'datadog-mcp' is owned" in row["state_detail"], row
    assert github.open_pr_calls == [] and "pull_request" not in row["spec"]


def test_a_target_the_gateway_already_carries_connects_without_a_pull_request(tmp_path, fake_storage):
    """Gate (integrity): when the gateway's targets.toml already holds the room's stanza, the
    connect has nothing to change there; the row is Connected and says so, not "add by hand"."""
    from kobo_api.admin_integrations import datadog_target_stanza
    from kobo_api.models import AdminIntegration
    row = AdminIntegration(id="datadog", vendor="datadog", name="Datadog", base_access="read", created_by="ops@example.com",
                           spec={"auth": "datadog_service_account", "address": "https://mcp.us3.datadoghq.com/v1"})
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, track_pushed_content=True,
                        extra_clone_files={"registry.toml": REGISTRY, "targets.toml": "config_version = 1\n" + datadog_target_stanza(row)})
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=FakeBab(integrations=[]))
    body = {"vendor": "datadog", "name": "Datadog", "base_access": "read", "auth": "datadog_service_account",
            "identity": {"service_account_id": "11111111-2222-3333-4444-555555555555", "site": "us3.datadoghq.com"},
            "secrets": {"API_KEY": "dd-api", "MGMT_APP_KEY": "dd-mgmt"}}
    out = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert out["state"] == "applied" and "already carries the datadog-mcp target" in out["state_detail"], out
    assert not github.open_pr_calls and "pull_request" not in out["spec"]


def test_an_email_and_api_token_vendor_is_checked_then_served_as_basic_auth(tmp_path, fake_storage, monkeypatch):
    """Gate (integrity): Atlassian's MCP server takes a user's API token only as Basic auth with the
    account's email (a Bearer is for its service-account keys). The room checks the pair with the
    server the way the gateway will, stores them joined as the one value the gateway's basic scheme
    sends, drops the /mcp the docs put on the address (the gateway's client adds it), and the target
    carries the per-agent session and the vendor's read scope so only a granted agent reaches it."""
    from kobo_api import admin_integrations
    probes: list[tuple] = []
    monkeypatch.setattr(admin_integrations, "_basic_probe", lambda name, address, user, token: probes.append((name, address, user, token)))
    bab = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "read", "auth": "basic_token",
            "identity": {"email": "bot@example.com"}, "secrets": {"TOKEN": "tok-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied" and "Atlassian accepted the email and API token" in row["state_detail"], row
    assert probes == [("Atlassian", "https://mcp.atlassian.com/v2/mcp", "bot@example.com", "tok-1")]
    target = admin.targets["atlassian"]
    assert target["auth_method"] == "bearer" and target["auth_scheme"] == "basic"
    assert target["url"] == "https://mcp.atlassian.com/v2/mcp"
    assert target["session"] == "per-persona" and target["required_scope"] == "atlassian:read"
    # v2 lists writing tools beside the reads: the Jira field tools behind the scope the Write issues
    # permission opens, the Jira prose tools and the executors behind one no lane ever will (the words
    # come from the signed jira-write handler), Confluence's behind one no lane grants yet.
    assert target["tool_scopes"]["editJiraIssue"] == "atlassian:jira-write" and target["tool_scopes"]["transitionJiraIssue"] == "atlassian:jira-write"
    assert target["tool_scopes"]["createJiraIssue"] == "atlassian:never" and target["tool_scopes"]["addOrEditJiraIssueComment"] == "atlassian:never"
    assert target["tool_scopes"]["createConfluenceContent"] == "atlassian:confluence-write"
    assert target["tool_scopes"]["executeDestructive"] == "atlassian:never" and target["tool_scopes"]["executeWrite"] == "atlassian:never"
    assert "getJiraIssue" not in target["tool_scopes"] and "searchJiraIssuesUsingJql" not in target["tool_scopes"]
    # Connected for reading, the connection's ceiling is the read tier: no agent is offered Write issues.
    (integ,) = bab.integrations("x")
    assert "atlassian_jira_issues_write" not in integ["ceiling"]
    (put,) = [p for p in sero.puts if p[1] == "apps/kobo/integrations/atlassian"]
    assert put[2] == {"TOKEN": "bot@example.com:tok-1"}
    assert row["spec"]["identity"] == {"email": "bot@example.com"} and row["spec"]["secret_keys"] == ["TOKEN"]
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "atlassian"

    # A pair the server refuses is stored nowhere.
    def refuse(name, address, user, token):
        raise admin_integrations.ConnectRefused(f"{name} did not accept the email and API token (HTTP 401)")
    monkeypatch.setattr(admin_integrations, "_basic_probe", refuse)
    r = client.post("/api/admin/integrations", json={**body, "vendor": "other-atlassian", "name": "Other"}, headers=headers)
    assert r.status_code == 409 and "did not accept" in r.json()["error"]
    assert len(sero.puts) == 1 and len(bab.integrations("x")) == 1
    # The token alone is refused before anything is checked.
    r = client.post("/api/admin/integrations", json={**body, "identity": {}}, headers=headers)
    assert r.status_code == 409 and "email and its API token" in r.json()["error"]


def test_saving_an_atlassian_connection_hands_its_email_and_token_to_a_permission_service_that_keeps_them(tmp_path, fake_storage, monkeypatch):
    """Gate (secrets): a permission service that carries Atlassian's server keeps the account's
    email and API token itself, so a second tool gateway holds none. Saving the connection hands
    the pair over, beside the joined copy the first gateway reads, and saving it again replaces
    what is kept. The token is never echoed. A service that says it keeps the pair and then
    refuses it fails the row with its sentence; one that does not say so is handed nothing and
    the connection is made as it always was."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "_basic_probe", lambda *a: None)
    bab = FakeBab(integrations=[])
    bab.keeps = {"atlassian"}
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "read", "auth": "basic_token",
            "identity": {"email": "bot@example.com"}, "secrets": {"TOKEN": "tok-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}

    response = client.post("/api/admin/integrations", json=body, headers=headers)

    row = response.json()
    assert row["state"] == "applied" and "the permission service keeps the email and API token as well" in row["state_detail"], row
    assert bab.credentials == {"atlassian": {"email": "bot@example.com", "token": "tok-1"}}
    assert sero.puts[-1][2] == {"TOKEN": "bot@example.com:tok-1"} and admin_integrations.carried_target(admin.targets["atlassian"])
    trail = client.get("/api/admin/audit", headers=headers)
    assert trail.status_code == 200 and "atlassian" in trail.text
    assert "tok-1" not in response.text and "tok-1" not in trail.text
    # Saved again with a new token: the kept pair is the new one.
    response = client.post("/api/admin/integrations", json={**body, "secrets": {"TOKEN": "tok-2"}}, headers=headers)
    assert response.json()["state"] == "applied" and bab.credentials["atlassian"]["token"] == "tok-2" and "tok-2" not in response.text
    # The service refuses to keep it: the row says so, and the pair it kept before stays.
    put = bab.put_integration

    def no_store(integration, vendor, spec, ceiling, actor, parent=None, credential=None):
        if credential is not None:
            raise ClientError("the permission service refused connecting atlassian: it has no secret store")
        return put(integration, vendor, spec, ceiling, actor, parent=parent)
    monkeypatch.setattr(bab, "put_integration", no_store)
    response = client.post("/api/admin/integrations", json={**body, "secrets": {"TOKEN": "tok-3"}}, headers=headers)
    assert response.json()["state"] == "failed" and "no secret store" in response.json()["state_detail"]
    assert bab.credentials["atlassian"]["token"] == "tok-2" and "tok-3" not in response.text
    # A service that does not say it keeps the pair is asked for nothing new.
    monkeypatch.setattr(bab, "put_integration", put)
    bab.keeps, bab.credentials = set(), {}
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied" and "keeps the email" not in row["state_detail"] and bab.credentials == {}


def test_saving_an_atlassian_connection_hands_a_service_accounts_key_to_a_permission_service_that_keeps_it(tmp_path, fake_storage, monkeypatch):
    """Gate (secrets): a service account's key is handed to a permission service that keeps
    Atlassian's credential as the pair is, alone (`{"token": key}`, which the service sends as a
    Bearer), with the spec the put before it sent, tool rules included. The target is one the
    service carries, the row says what is kept, and the key is never echoed. A service that
    does not take a key alone refuses, and its sentence is on the row."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "_bearer_probe", lambda *a: None)
    bab = FakeBab(integrations=[], catalogue=ATLASSIAN_CATALOGUE)
    bab.keeps = {"atlassian"}
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "write", "auth": "token",
            "identity": {}, "secrets": {"TOKEN": "key-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}

    response = client.post("/api/admin/integrations", json=body, headers=headers)

    row = response.json()
    assert row["state"] == "applied" and "the permission service keeps the service account API key as well" in row["state_detail"], row
    assert bab.credentials == {"atlassian": {"token": "key-1"}} and "key-1" not in response.text
    assert sero.puts[-1][2] == {"TOKEN": "key-1"}
    target = admin.targets["atlassian"]
    assert "auth_scheme" not in target and admin_integrations.carried_target(target)
    (held,) = bab.integrations("x")
    assert held["spec"]["tool_rules"]["tools"]["editJiraIssue"] == ["atlassian_jira_issues_write"]
    # Another vendor's token target is still the first gateway's own.
    assert not admin_integrations.carried_target({**target, "required_scope": "tracker:read"})
    # A service that takes only the pair refuses the key: the row carries its sentence.
    put = bab.put_integration

    def pair_only(integration, vendor, spec, ceiling, actor, parent=None, credential=None):
        if credential is not None and "email" not in credential:
            raise ClientError("the permission service refused connecting atlassian: Atlassian is connected with "
                              "email and token: email missing")
        return put(integration, vendor, spec, ceiling, actor, parent=parent, credential=credential)
    monkeypatch.setattr(bab, "put_integration", pair_only)
    response = client.post("/api/admin/integrations", json={**body, "secrets": {"TOKEN": "key-2"}}, headers=headers)
    assert response.json()["state"] == "failed" and "email missing" in response.json()["state_detail"]
    assert bab.credentials["atlassian"] == {"token": "key-1"} and "key-2" not in response.text


def test_a_room_with_only_the_second_gateway_takes_no_connection_that_nothing_there_could_serve(tmp_path, fake_storage, monkeypatch):
    """Gate (integrity): a room that names only the gateway which reaches vendors through the
    permission service refuses a connection whose credential the first gateway alone would hold
    (a plain token for a vendor the room has no kind of its own for, a key pair) before
    anything is stored, in a sentence that is true of each, and tells the Integrations page
    not to offer them. Azure is not one of them: the permission service serves it. Atlassian by a service account's key connects there,
    carried, and its row says nothing of a sync no gateway reads; so does Fastly by its own kind,
    which the permission service serves. A room that also names the first gateway takes all three
    as it always has."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "_bearer_probe", lambda *a: None)
    monkeypatch.setattr(admin_integrations, "_fastly_probe", lambda name, token: None)
    refused = [
        {"vendor": "acme", "name": "Acme", "base_access": "read", "auth": "token", "secrets": {"TOKEN": "f-1"},
         "address": "https://mcp.acme.example/mcp"},
        {"vendor": "wiz", "name": "Wiz", "base_access": "read", "auth": "api_keys", "secrets": {"CLIENT_ID": "w-1", "CLIENT_SECRET": "w-2"}},
    ]

    def room(tmp, **overrides):
        config = _config(tmp, bab_url="http://bab.bab.svc:8080", agentgateway_url="https://tools.example.com/mcp",
                         gateway_namespace="", **overrides)
        github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
        client, headers = _client__api_admin_integrations(tmp, fake_storage, config, github=github, sero=FakeSero())
        client.app.state.clients.bab = FakeBab(integrations=[], catalogue=FASTLY_CATALOGUE)
        client.app.state.clients.bab.keeps = {"atlassian", "fastly"}
        return client, headers

    (tmp_path / "second").mkdir()
    client, headers = room(tmp_path / "second", gateway_config_repo="")
    client.app.state.clients.liminal_admin = FakeLiminalAdmin()
    bab, sero = client.app.state.clients.bab, client.app.state.clients.sero

    for body in refused:
        response = client.post("/api/admin/integrations", json=body, headers=headers)
        assert response.status_code == 409, body["vendor"]
        assert response.json()["error"] == admin_integrations.NOTHING_SERVES.format(name=body["name"])
    # The sentence is true whether or not the vendor has an MCP server: it does not say to connect one.
    assert admin_integrations.NOTHING_SERVES.format(name="Wiz") == (
        "This room cannot serve a connection of this kind yet, so no agent could use Wiz through it and nothing was "
        "saved. If Wiz has an MCP server, it can be connected as one: choose MCP server under Add integration.")
    assert "\u2014" not in admin_integrations.NOTHING_SERVES and "instead" not in admin_integrations.NOTHING_SERVES
    assert not admin_integrations.gateway_holds("fastly", "fastly_token") and admin_integrations.gateway_holds("fastly", "token")
    assert not any(admin_integrations.gateway_holds("azure", kind)
                   for kind in ("azure_parent", "azure_subscription", "azure_federated"))
    page = client.get("/api/admin/integrations", headers=headers).json()
    assert page == {"integrations": [], "gateway_credentials": False, "write_by_request": [], "gcp_changes": False}
    assert sero.puts == [] and bab.integrations("x") == []
    key = {"vendor": "atlassian", "name": "Atlassian", "base_access": "read", "auth": "token",
           "secrets": {"TOKEN": "key-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}
    row = client.post("/api/admin/integrations", json=key, headers=headers).json()
    assert row["state"] == "applied" and bab.credentials == {"atlassian": {"token": "key-1"}}, row
    assert "no gateway namespace" not in row["state_detail"]
    # Fastly is a kind the permission service serves, so this room takes it.
    row = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers).json()
    assert row["state"] == "applied" and bab.credentials["fastly"] == {"token": "fastly-token-1"}, row

    # The same room with the first gateway named beside it: connected as before, with the note.
    (tmp_path / "both").mkdir()
    client, headers = room(tmp_path / "both")
    for body in refused:
        response = client.post("/api/admin/integrations", json=body, headers=headers)
        assert response.status_code == 201, (body["vendor"], response.text)
    page = client.get("/api/admin/integrations", headers=headers).json()
    assert page["gateway_credentials"] is True and len(page["integrations"]) == 2
    acme = next(i for i in page["integrations"] if i["id"] == "acme")
    assert "no gateway namespace is set" in acme["state_detail"]


ATLASSIAN_CATALOGUE = {"atlassian": {"vendor": "atlassian", "groups": [{"name": "Jira", "permissions": [
    {"name": "atlassian_jira_issues_read", "tier": "read", "description": "Read issues and search with JQL"},
    {"name": "atlassian_jira_issues_write", "tier": "mutate", "label": "Write issues",
     "description": "Create and edit issues, add comments and move issues between statuses"}]}],
    "tiers": [{"name": "read", "lease_seconds": 3600, "validity_days": None}, {"name": "mutate", "lease_seconds": 3600, "validity_days": 30}]}}


def test_an_atlassian_connection_for_read_and_write_offers_write_issues_and_its_lane_opens_only_the_jira_writing_tools(tmp_path, fake_storage, monkeypatch):
    """Gate (integrity): "Agents may read and write" on the Atlassian sheet lifts the connection's
    ceiling to the catalogue's writing level, so an agent's owner may ask for Write issues; the grant
    earns the `atlassian:jira-write` scope, which the target puts on the four Jira writing tools and
    on nothing else (Confluence's writers and the generic executors stay behind scopes no grant opens)."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "_basic_probe", lambda *a: None)
    bab = FakeBab(integrations=[], catalogue=ATLASSIAN_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    client.app.state.clients.liminal_admin = FakeLiminalAdmin()
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "write", "auth": "basic_token",
            "identity": {"email": "bot@example.com"}, "secrets": {"TOKEN": "tok-1"}, "address": "https://mcp.atlassian.com/v2"}
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied", row
    (integ,) = bab.integrations("x")
    assert integ["ceiling"] == ["atlassian_jira_issues_read", "atlassian_jira_issues_write"]
    lanes = _lanes()
    read = lanes.lane_for("atlassian", "atlassian_jira_issues_read")
    write = lanes.lane_for("atlassian", "atlassian_jira_issues_write")
    assert read.scopes == ("atlassian:read",) and write.scopes == ("atlassian:jira-write", "atlassian:read")
    assert read.handlers == ("atlassian",) and write.handlers == ("atlassian", "jira-write")
    assert write.allow == ("atlassian.*", "jira-write.*")
    scopes = client.app.state.clients.liminal_admin.targets["atlassian"]["tool_scopes"]
    assert {t for t, s in scopes.items() if s == "atlassian:jira-write"} == {"editJiraIssue", "transitionJiraIssue"}
    # The words a person reads (a new issue, a comment) only ever come from the signed handler.
    assert scopes["createJiraIssue"] == scopes["addOrEditJiraIssueComment"] == "atlassian:never"
    assert "atlassian:jira-write" in lanes.managed_scopes


OKTA_CATALOGUE = {"okta": {"vendor": "okta", "groups": [
    {"name": "Directory", "permissions": [
        {"name": "okta_directory_read", "tier": "read", "label": "Look up people and groups", "description": "Find people and groups"}]},
    {"name": "Access", "permissions": [
        {"name": "okta_access_write", "tier": "mutate", "label": "Change group membership and assignments",
         "description": "Add a person to a group, assign a person to an app"}]}],
    "tiers": [{"name": "read", "lease_seconds": 3600, "validity_days": None}, {"name": "mutate", "lease_seconds": 3600, "validity_days": 30}]}}


def test_okta_connects_with_a_checked_token_the_gateway_reads_and_its_two_levels_open_one_handler(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): Okta is one admin API token every agent shares, so the room
    checks it with the organization before anything is stored, keeps it beside the domain in the one
    Secret the gateway's `okta` handler mounts (`integration-okta`, keys TOKEN and DOMAIN), never
    echoes it, writes no gateway target, and holds the connection with the read ceiling: the level
    that changes things is offered only on a connection made for reading and writing, and only that
    level earns the `okta:write` scope the handler's changing tools ask for."""
    from kobo_api import admin_integrations
    probes: list[tuple] = []
    monkeypatch.setattr(admin_integrations, "_okta_probe", lambda name, domain, token: probes.append((name, domain, token)))
    bab = FakeBab(integrations=[], catalogue=OKTA_CATALOGUE)
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab, github=github)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "okta", "name": "Okta", "base_access": "read", "auth": "okta_token",
            "identity": {"domain": "https://Example.okta.com/"}, "secrets": {"TOKEN": "00-okta-token"}}

    response = client.post("/api/admin/integrations", json=body, headers=headers)

    row = response.json()
    assert row["id"] == "okta" and row["state"] == "applied", row
    assert "Okta accepted the API token for example.okta.com" in row["state_detail"]
    assert probes == [("Okta", "example.okta.com", "00-okta-token")]
    (put,) = [p for p in sero.puts if p[1] == "apps/kobo/integrations/okta"]
    assert put[2] == {"TOKEN": "00-okta-token", "DOMAIN": "example.okta.com"}
    assert [(s[2], s[3], s[4]) for s in sero.syncs] == [("apps/kobo/integrations/okta", "liminal", "integration-okta")]
    assert row["spec"]["identity"] == {"domain": "example.okta.com"} and row["spec"]["secret_keys"] == ["DOMAIN", "TOKEN"]
    assert "00-okta-token" not in response.text
    # The gateway serves Okta from a handler of its own: no target, no pull request.
    assert admin.targets == {} and not github.open_pr_calls
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "okta" and integ["ceiling"] == ["okta_directory_read"]
    # Connected for reading and writing, the ceiling carries the level that changes things.
    row = client.post("/api/admin/integrations", json={**body, "base_access": "write"}, headers=headers).json()
    assert row["id"] == "okta" and row["state"] == "applied", row
    (integ,) = bab.integrations("x")
    assert sorted(integ["ceiling"]) == ["okta_access_write", "okta_directory_read"]
    lanes = _lanes()
    read = lanes.lane_for("okta", "okta_directory_read")
    write = lanes.lane_for("okta", "okta_access_write")
    assert read.scopes == ("okta:read",) and write.scopes == ("okta:read", "okta:write")
    assert read.handlers == write.handlers == ("okta",) and read.allow == write.allow == ("okta.*",)
    assert lanes.opens_tool("okta", "okta_directory_read") and "okta:write" in lanes.managed_scopes

    # A token Okta refuses is stored nowhere, and a domain that is not Okta's is refused before it is asked.
    def refuse(name, domain, token):
        raise admin_integrations.ConnectRefused(f"{name} did not accept the API token (HTTP 401)")
    monkeypatch.setattr(admin_integrations, "_okta_probe", refuse)
    stored = len(sero.puts)
    r = client.post("/api/admin/integrations", json=body, headers=headers)
    assert r.status_code == 409 and "did not accept" in r.json()["error"] and len(sero.puts) == stored
    for domain in ("example.com", "example.okta.com.evil.test", "okta.com"):
        r = client.post("/api/admin/integrations", json={**body, "identity": {"domain": domain}}, headers=headers)
        assert r.status_code == 409 and "organization's domain" in r.json()["error"], domain
    r = client.post("/api/admin/integrations", json={**body, "secrets": {}}, headers=headers)
    assert r.status_code == 409 and "API token" in r.json()["error"]
    assert len(sero.puts) == stored


GWORKSPACE_CATALOGUE = {"gworkspace": {"vendor": "gworkspace", "groups": [{"name": "Files", "permissions": [
    {"name": "gworkspace_files_read", "tier": "read", "label": "Read shared files", "description": "Read what is shared with the agent"},
    {"name": "gworkspace_files_write", "tier": "mutate", "label": "Change shared files", "description": "Edit what is shared as Editor"}]}],
    "tiers": [{"name": "read", "lease_seconds": 3600, "validity_days": None}, {"name": "mutate", "lease_seconds": 3600, "validity_days": 30}]}}


def test_okta_token_goes_to_a_service_that_serves_okta_itself_and_to_no_other(tmp_path, fake_storage, monkeypatch):
    """Gate (secrets): a permission service that serves Okta's tools itself makes each call with
    the token, so connecting Okta hands it over (and connecting again, which is Replace, hands the
    new one); a service that does not keep Okta's credential is sent none. The token is never in
    the answer either way."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "_okta_probe", lambda name, domain, token: None)
    body = {"vendor": "okta", "name": "Okta", "base_access": "read", "auth": "okta_token",
            "identity": {"domain": "example.okta.com"}, "secrets": {"TOKEN": "00-okta-token"}}

    older = FakeBab(integrations=[], catalogue=OKTA_CATALOGUE)
    (tmp_path / "older").mkdir()
    (tmp_path / "newer").mkdir()
    client, headers = _access_client(tmp_path / "older", fake_storage, bab=older)
    response = client.post("/api/admin/integrations", json=body, headers=headers)
    assert response.json()["state"] == "applied" and older.credentials == {}
    assert "keeps the API token" not in response.json()["state_detail"]

    bab = FakeBab(integrations=[], catalogue=OKTA_CATALOGUE)
    bab.keeps = {"okta"}
    client, headers = _access_client(tmp_path / "newer", fake_storage, bab=bab)
    response = client.post("/api/admin/integrations", json=body, headers=headers)
    row = response.json()
    assert row["state"] == "applied", row
    assert row["state_detail"].endswith("the permission service keeps the API token as well")
    assert bab.credentials == {"okta": {"token": "00-okta-token"}} and "00-okta-token" not in response.text
    (integ,) = bab.integrations("x")
    assert integ["credential_kept"] is True and integ["ceiling"] == ["okta_directory_read"]

    replaced = client.post("/api/admin/integrations", json={**body, "secrets": {"TOKEN": "00-next-token"}}, headers=headers)
    assert replaced.json()["state"] == "applied" and bab.credentials == {"okta": {"token": "00-next-token"}}
    assert "00-next-token" not in replaced.text


FASTLY_CATALOGUE = {"fastly": {"vendor": "fastly", "groups": [
    {"name": "Access level", "permissions": [
        {"name": "fastly_all_read", "tier": "read", "label": "Full read access", "description": "Read-only access to Fastly."}]},
    {"name": "Services", "permissions": [
        {"name": "fastly_services_read", "tier": "read", "label": "Services and configuration", "description": "List services"}]},
    {"name": "Cache", "permissions": [
        {"name": "fastly_purge_write", "tier": "mutate", "label": "Purge by surrogate key", "description": "Purge one key"}]}],
    "tiers": [{"name": "read", "lease_seconds": 3600, "validity_days": None}, {"name": "mutate", "lease_seconds": 3600, "validity_days": 30}]}}
FASTLY_BODY = {"vendor": "fastly", "name": "Fastly", "base_access": "read", "auth": "fastly_token",
               "secrets": {"TOKEN": "fastly-token-1"}}
# The permission service's card for the toolset it serves itself, as `GET /tools/cards` lists it.
FASTLY_CARD = {"name": "fastly", "path": "/tools/fastly", "card": {
    "handler": "fastly", "description": "Fastly through the room's permissions.", "required_scope": "fastly:read",
    "labels": {"vendor": "fastly"}, "tools": [
        {"name": "api", "description": "What you may call.", "permissions": ["*"], "risk": "low"},
        {"name": "read", "description": "Read one page.", "permissions": ["*"], "risk": "low"},
        {"name": "write", "description": "Make one change.", "permissions": ["fastly_purge_write"], "risk": "write",
         "required_scope": "fastly:write"}]}}


def test_fastly_connects_with_a_checked_token_handed_to_the_permission_service_and_synced_to_no_gateway(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): Fastly is one API token every agent shares and the permission
    service alone uses. The room checks it with Fastly before anything is stored, stores it, hands it
    to the service, syncs it to no gateway, writes no gateway target, never echoes it, and holds the
    connection with the read ceiling: the purge level is in it only on a connection made for reading
    and writing. Nothing of the lanes is Fastly's own: they are read off the service's card."""
    from kobo_api import admin_integrations
    probes: list[tuple] = []
    monkeypatch.setattr(admin_integrations, "_fastly_probe", lambda name, token: probes.append((name, token)))
    bab = FakeBab(integrations=[], catalogue=FASTLY_CATALOGUE)
    bab.keeps = {"fastly"}
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab, github=github)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero

    response = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers)

    row = response.json()
    assert row["id"] == "fastly" and row["state"] == "applied", row
    assert row["state_detail"] == (
        "Fastly accepted the API token; credential stored; connected in the permission service, agents may ask to read "
        "services, TLS, statistics and the account; the permission service keeps the API token as well")
    assert probes == [("Fastly", "fastly-token-1")] and "fastly-token-1" not in response.text
    assert [(p[1], p[2]) for p in sero.puts] == [("apps/kobo/integrations/fastly", {"TOKEN": "fastly-token-1"})]
    assert sero.syncs == [] and admin.targets == {} and not github.open_pr_calls
    assert row["spec"]["auth"] == "fastly_token" and row["spec"]["identity"] == {} and row["spec"]["secret_keys"] == ["TOKEN"]
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "fastly" and integ["ceiling"] == ["fastly_all_read", "fastly_services_read"]
    assert integ["credential_kept"] is True and bab.credentials == {"fastly": {"token": "fastly-token-1"}}
    # Connected again for reading and writing: the new token is handed over and the purge level is in the ceiling.
    again = {**FASTLY_BODY, "base_access": "write", "secrets": {"TOKEN": "fastly-token-2"}}
    row = client.post("/api/admin/integrations", json=again, headers=headers).json()
    assert row["state"] == "applied" and row["state_detail"].count("purge by surrogate key") == 1, row
    (integ,) = bab.integrations("x")
    assert sorted(integ["ceiling"]) == ["fastly_all_read", "fastly_purge_write", "fastly_services_read"]
    assert bab.credentials == {"fastly": {"token": "fastly-token-2"}}
    # The lanes come from the service's card: a read opens the tools behind fastly:read, the purge level fastly:write too.
    lanes = _lanes([FASTLY_CARD])
    read, purge = lanes.lane_for("fastly", "fastly_all_read"), lanes.lane_for("fastly", "fastly_purge_write")
    assert read.scopes == ("fastly:read",) and purge.scopes == ("fastly:read", "fastly:write")
    assert read.handlers == purge.handlers == ("fastly",) and read.allow == purge.allow == ("fastly.*",)
    assert admin_integrations.live_target_spec(admin_integrations.AdminIntegration(
        id="fastly", vendor="fastly", name="Fastly", spec=row["spec"])) is None


def test_a_fastly_token_that_is_refused_or_cannot_be_served_is_stored_nowhere(tmp_path, fake_storage, monkeypatch):
    """Gate (secrets): a token Fastly refuses, a room without the permission service, a service too
    old to know Fastly, a connect with no token and a row of the earlier plain token kind are each
    refused in a sentence before anything is stored or handed over. A service that takes no token
    leaves the row Failed: nothing else could make the connection's calls."""
    from kobo_api import admin_integrations

    def refuse(name, token):
        raise admin_integrations.ConnectRefused(f"{name} did not accept the API token (HTTP 401); nothing was connected")
    monkeypatch.setattr(admin_integrations, "_fastly_probe", refuse)
    bab = FakeBab(integrations=[], catalogue=FASTLY_CATALOGUE)
    bab.keeps = {"fastly"}
    for name in ("on", "old", "off", "plain", "deaf"):
        (tmp_path / name).mkdir()
    client, headers = _access_client(tmp_path / "on", fake_storage, bab=bab)
    sero = client.app.state.clients.sero
    r = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers)
    assert r.status_code == 409 and "did not accept the API token" in r.json()["error"] and "fastly-token-1" not in r.text
    r = client.post("/api/admin/integrations", json={**FASTLY_BODY, "secrets": {}}, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == "Fastly needs an API token, made in Fastly under Account, API tokens"
    assert sero.puts == [] and bab.integrations("x") == [] and bab.credentials == {}
    assert client.get("/api/admin/integrations", headers=headers).json()["integrations"] == []

    # A permission service from before it knew Fastly: refused before Fastly is asked anything.
    asked: list[str] = []
    monkeypatch.setattr(admin_integrations, "_fastly_probe", lambda name, token: asked.append(name))
    older = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path / "old", fake_storage, bab=older)
    r = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "this room's permission service does not keep a Fastly API token yet; it needs a newer version first")
    assert asked == [] and client.app.state.clients.sero.puts == [] and older.integrations("x") == []

    # No permission service at all.
    client, headers = _client__api_admin_integrations(tmp_path / "off", fake_storage, _config(tmp_path / "off"),
                                                       github=FakeGitHub(existing_repos={GATEWAY_REPO}), sero=FakeSero())
    r = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "Fastly needs the permission service, which decides what each agent may do there; turn Access on first")
    assert asked == [] and client.app.state.clients.sero.puts == []

    # A row of the earlier plain token kind is its Remove's to take back, not this connect's to write over.
    client, headers = _access_client(tmp_path / "plain", fake_storage, bab=FakeBab(integrations=[], catalogue=FASTLY_CATALOGUE))
    plain = {"vendor": "fastly", "name": "Fastly", "base_access": "read", "auth": "token", "secrets": {"TOKEN": "plain-1"}}
    assert client.post("/api/admin/integrations", json=plain, headers=headers).status_code == 201
    r = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "Fastly is connected here the way an earlier version did it; remove that connection first, then add Fastly again")
    (kept,) = client.get("/api/admin/integrations", headers=headers).json()["integrations"]
    assert kept["spec"]["auth"] == "token" and asked == []

    # A service that knows the vendor and takes no token: the row says so and is not Connected.
    deaf = FakeBab(integrations=[], catalogue=FASTLY_CATALOGUE)
    client, headers = _access_client(tmp_path / "deaf", fake_storage, bab=deaf)
    row = client.post("/api/admin/integrations", json=FASTLY_BODY, headers=headers).json()
    assert row["state"] == "failed" and "did not take the API token" in row["state_detail"] and deaf.credentials == {}


def test_the_fastly_probe_sends_the_token_in_fastlys_header_to_its_one_address_and_never_follows_a_redirect(monkeypatch):
    """Gate (secrets): the connect check reads the account at Fastly's own address with the token in
    the header Fastly reads it from; a redirect is an answer, not a place to send the token next, and
    a refusal never repeats the token."""
    from kobo_api import admin_integrations
    calls: list[dict] = []
    answer = {"status": 200}

    def fake_get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return httpx.Response(answer["status"], headers={"Location": "https://elsewhere.test/"})
    monkeypatch.setattr(admin_integrations.httpx, "get", fake_get)
    admin_integrations.probe_fastly("Fastly", "fastly-token-1")
    assert calls[0]["url"] == "https://api.fastly.com/current_customer" and calls[0]["follow_redirects"] is False
    assert calls[0]["headers"] == {"Fastly-Key": "fastly-token-1", "Accept": "application/json"}
    for answer["status"] in (302, 401, 403, 404):
        with pytest.raises(admin_integrations.ConnectRefused) as refused:
            admin_integrations.probe_fastly("Fastly", "fastly-token-1")
        assert "fastly-token-1" not in str(refused.value) and "nothing was connected" in str(refused.value)
    assert "global:read" in str(refused.value) or answer["status"] == 404


def test_google_workspace_connects_with_nothing_typed_and_an_agents_page_shows_its_own_google_address(tmp_path, fake_storage):
    """Gate (authorization): Google Workspace holds no credential. Connect asks the permission
    service whether it can mint, keeps the pattern of the agents' Google addresses on the row,
    stores nothing, writes no gateway target, and holds the connection with the read ceiling;
    the level that changes files is offered only on a connection made for reading and writing.
    An agent's access page then carries that agent's own address, the one a person shares a
    file with. A service that cannot mint connects nothing and says why."""
    bab = FakeBab(integrations=[], catalogue=GWORKSPACE_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "gworkspace", "name": "Google Workspace", "base_access": "read", "auth": "google_workspace"}

    response = client.post("/api/admin/integrations", json=body, headers=headers)

    row = response.json()
    assert row["id"] == "gworkspace" and row["state"] == "applied", row
    assert "shared with its own Google address" in row["state_detail"] and "Editor" not in row["state_detail"]
    assert row["spec"]["identity"] == {"address_pattern": "agent-{agent}@room-project.iam.gserviceaccount.com"}
    assert row["spec"]["secret_keys"] == [] and not sero.puts and admin.targets == {}
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "gworkspace" and integ["ceiling"] == ["gworkspace_files_read"]
    row = client.post("/api/admin/integrations", json={**body, "base_access": "write"}, headers=headers).json()
    assert row["state"] == "applied" and "as Editor" in row["state_detail"]
    (integ,) = bab.integrations("x")
    assert sorted(integ["ceiling"]) == ["gworkspace_files_read", "gworkspace_files_write"]
    listing = lambda: client.get("/api/admin/integrations", headers=headers).json()
    assert listing()["write_by_request"] == []
    # Once the service takes Workspace's write as scoped changes alone, the sheet has no "read and
    # write" to ask, so every save says read. Such a save still sends every permission: what was
    # approved whole before stays under the ceiling until it ends. (The vendor's changes are the
    # permission service's to put in a ceiling, not the room's.)
    bab._catalogue["gworkspace"] = GWORKSPACE_SCOPED_CATALOGUE
    assert listing()["write_by_request"] == ["gworkspace"]
    client.post("/api/admin/integrations", json=body, headers=headers)
    (integ,) = bab.integrations("x")
    assert sorted(integ["ceiling"]) == ["gworkspace_files_read", "gworkspace_files_write", SHEET_WRITE]
    bab._catalogue["gworkspace"] = GWORKSPACE_CATALOGUE["gworkspace"]
    # What each level opens on the gateway comes from the handler's card.
    lanes = _lanes()
    read = lanes.lane_for("gworkspace", "gworkspace_files_read")
    write = lanes.lane_for("gworkspace", "gworkspace_files_write")
    assert read.scopes == ("gworkspace:read",) and write.scopes == ("gworkspace:read", "gworkspace:write")
    assert read.handlers == write.handlers == ("gworkspace",) and read.allow == ("gworkspace.*",)
    # The agent's page: its own address, on the Google Workspace row and no other.
    with sessionmaker(bind=create_engine(f"sqlite:///{tmp_path}/kobo.db"))() as s:
        s.add(Agent(name="till", persona="helpful-generalist", model_id="m", skills=[], status=AgentStatus.READY,
                    group_name=None, created_by="ops@example.com"))
        s.commit()
    access = client.get("/api/agents/till/access", headers=headers).json()
    by_id = {v["id"]: v for v in access["vendors"]}
    assert by_id["gworkspace"]["address"] == "agent-till@room-project.iam.gserviceaccount.com"
    assert all("address" not in v for i, v in by_id.items() if i != "gworkspace")
    # A room whose agents have no Google address connects nothing, in the service's own words.
    bab.agent_addresses = ""
    client.delete("/api/admin/integrations/gworkspace", headers=headers)
    r = client.post("/api/admin/integrations", json=body, headers=headers)
    assert r.status_code == 409 and "no Google address" in r.json()["error"]
    assert not bab.integrations("x")


_TIERS = [{"name": "read", "lease_seconds": 3600, "validity_days": None}, {"name": "mutate", "lease_seconds": 3600, "validity_days": 30}]
LEASED_CATALOGUE = {
    "mcp": {"vendor": "mcp", "groups": [{"name": "Tools", "permissions": [
        {"name": "mcp_tools_read", "tier": "read", "label": "Use its read tools", "description": "Call the tools it marks read-only"},
        {"name": "mcp_tools_write", "tier": "mutate", "label": "Use every tool", "description": "Call every tool it lists"}]}],
        "tiers": _TIERS},
    "amplitude": {"vendor": "amplitude", "groups": [{"name": "Analytics", "permissions": [
        {"name": "amplitude_read", "tier": "read", "label": "Read and query analytics", "description": "Charts, dashboards and queries"}]}],
        "tiers": _TIERS[:1]},
    "github": {"vendor": "github", "groups": [], "tiers": _TIERS},
}
ACME_TOOLS = [
    {"name": "search_orders", "annotations": {"readOnlyHint": True}},
    {"name": "get_order", "annotations": {"readOnlyHint": True, "title": "Get an order"}},
    {"name": "refund_order", "annotations": {"readOnlyHint": False}},
    {"name": "tag_order"},
]


def test_a_connection_made_before_addresses_were_kept_whole_calls_where_it_always_did():
    """Data integrity (tenishai/kobo#672): a row written when the gateway added `/mcp` holds its
    address without that ending. It reads as the address that was always called, to the gateway
    and through the API, and a row that holds its whole address is read as written, so nothing
    is converted twice. A vendor the room knows is called where it was before."""
    from kobo_api import admin_integrations as ai
    from kobo_api.models import AdminIntegration

    def row(vendor: str, **spec) -> AdminIntegration:
        return AdminIntegration(id=vendor, vendor=vendor, name=vendor, base_access="read", created_by="ops@example.com", spec=spec)

    old = row("acme-tools", auth=ai.MCP_SERVER_AUTH, address="https://tools.acme.test")
    assert ai.mcp_server_target_spec(old)["url"] == "https://tools.acme.test/mcp"
    assert admin_store.integration_dict(old)["spec"]["url"] == "https://tools.acme.test/mcp"
    whole = row("acme-reports", auth=ai.MCP_SERVER_AUTH, url="https://tools.acme.test/mcp/reports")
    assert ai.mcp_server_target_spec(whole)["url"] == "https://tools.acme.test/mcp/reports"
    assert admin_store.integration_dict(whole)["spec"]["url"] == "https://tools.acme.test/mcp/reports"
    assert "address" not in ai.mcp_server_target_spec(old) and "address" not in ai.mcp_server_target_spec(whole)

    assert ai.datadog_target_spec(row("datadog", auth=ai.DATADOG_AUTH, address="https://mcp.us3.datadoghq.com/v1"))["url"] == (
        "https://mcp.us3.datadoghq.com/v1/mcp")
    assert ai.github_target_spec(row("github", auth=ai.GITHUB_AUTH))["url"] == "https://api.githubcopilot.com/mcp"
    assert ai.amplitude_target_spec(row("amplitude", auth=ai.AMPLITUDE_AUTH, address="https://mcp.eu.amplitude.com"))["url"] == (
        "https://mcp.eu.amplitude.com/mcp")
    # A page loaded before this rule suggests a vendor's usual address without its ending: it is the usual address.
    assert ai.mcp_address("https://api.githubcopilot.com", ai.GITHUB_MCP_ADDRESS) == "https://api.githubcopilot.com/mcp"
    assert ai.mcp_address(" https://tools.acme.test/mcp/reports ") == "https://tools.acme.test/mcp/reports"

    # The pull request writes a gateway's file, and a gateway that predates `url` would not start on
    # the key: an address ending in /mcp is written the way every gateway reads, any other as `url`.
    assert 'address = "https://tools.acme.test"\n' in ai._render_stanza(old, "acme-tools-mcp", ai.mcp_server_target_spec(old))
    assert 'url = "https://tools.acme.test/mcp/reports"\n' in ai._render_stanza(whole, "x", ai.mcp_server_target_spec(whole))


def _mcp_server_body(**changes) -> dict:
    body = {"vendor": "mcp", "name": "Acme Tools", "base_access": "read", "auth": "mcp_server",
            "address": "https://tools.acme.test/mcp/reports", "identity": {"owner": "dana@example.com", "audit_log": "yes"},
            "secrets": {"TOKEN": "acme-room-token"}}
    return {**body, **changes}


def test_a_listed_vendor_connects_with_its_key_alone_and_its_name_and_address_are_the_rooms_to_say(
        tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): a vendor the Integrations page lists by name
    (`kobo_api.mcp_vendors`) is an MCP server whose name, address and sign-in are settled, so
    the form sends the key and which vendor, and the room fills in the rest. What a caller
    sends as the name or the address is not used: the key goes to the vendor's own address,
    whole, and nowhere else. The connection is the vendor's id, carries which vendor it was
    made from, and is otherwise an MCP server like any other: the permission service keeps the
    key, the owner is the admin who connected it. A vendor the room does not list is refused."""
    from pathlib import Path

    from kobo_api import admin_integrations, mcp_vendors

    # The list itself: an id is the connection id its name makes, an address is HTTPS and whole.
    listed = mcp_vendors.VENDORS
    assert len({v.id for v in listed}) == len(listed) >= 10
    for v in listed:
        assert admin_integrations.server_id(v.name) == v.id and admin_integrations._SERVER_ID.match(v.id), v
        assert v.url.startswith("https://") and not v.url.endswith("/") and " " not in v.url, v
        assert v.summary.endswith(".") and v.token_label and v.token_help.endswith(".") and v.token_url.startswith("https://"), v
        assert "\u2014" not in v.summary + v.token_help + v.token_label, v
    assert not {v.id for v in listed} & {"github", "slack", "atlassian", "datadog", "aws", "gcp", "azure", "okta", "amplitude", "mcp"}
    stripe = mcp_vendors.get("stripe")
    assert stripe.url == "https://mcp.stripe.com"   # no /mcp on the end: called exactly as written
    # The guide names every vendor the page lists.
    guide = (Path(admin_integrations.__file__).parent / "templates" / "guide" / "07-access-and-groups.md").read_text()
    assert [v.name for v in listed if v.name not in guide] == []

    asked: list[tuple] = []
    monkeypatch.setattr(admin_integrations, "_mcp_tools", lambda name, address, token: asked.append((name, address, token)) or ACME_TOOLS)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab, github=github)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin

    names = [v["name"] for v in client.get("/api/admin/integrations/mcp/vendors", headers=headers).json()["vendors"]]
    assert names == sorted(names, key=str.lower) and "Stripe" in names and "Linear" in names

    body = {"vendor": "mcp", "name": "Not Stripe", "base_access": "read", "auth": "mcp_server",
            "address": "https://elsewhere.example/mcp", "identity": {"catalog": "stripe"}, "secrets": {"TOKEN": "rk_agent_key"}}
    response = client.post("/api/admin/integrations", json=body, headers=headers)
    row = response.json()
    assert response.status_code == 201 and row["id"] == "stripe" and row["name"] == "Stripe" and row["state"] == "applied", row
    assert asked == [("Stripe", "https://mcp.stripe.com", "rk_agent_key")]
    assert row["spec"]["catalog"] == "stripe" and row["spec"]["url"] == "https://mcp.stripe.com"
    assert row["spec"]["identity"]["owner"] and row["spec"]["audit_log"] is True
    assert bab.credentials == {"stripe": {"token": "rk_agent_key"}} and "rk_agent_key" not in response.text
    (integ,) = bab.integrations("x")
    assert (integ["spec"]["url"], integ["spec"]["address"]) == ("https://mcp.stripe.com", "https://mcp.stripe.com")
    assert admin.targets["stripe-mcp"]["url"] == "https://mcp.stripe.com"

    refused = client.post("/api/admin/integrations", json={**body, "identity": {"catalog": "nobody"}}, headers=headers)
    assert refused.status_code in (400, 409, 422) and "not a vendor this room lists" in refused.json()["error"]
    assert len(asked) == 1


def test_an_mcp_server_connects_by_address_with_its_token_kept_by_the_service_and_its_read_tools_behind_one_scope(
        tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): any MCP server connects by its HTTPS address with one token
    for the room, a named owner and its own audit log. The room lists the server's tools with the
    token before anything is kept; the permission service keeps the token (the room and the gateway
    hold none, and it is never echoed); the gateway gets one target whose calls carry a lease, the
    tools the server marks read-only behind `<id>:read` and every other tool, and any it adds later,
    behind `<id>:write`. Read access earns the first scope alone."""
    from kobo_api import admin_integrations, gateway_lane
    asked: list[tuple] = []
    monkeypatch.setattr(admin_integrations, "_mcp_tools", lambda name, address, token: asked.append((name, address, token)) or ACME_TOOLS)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab, github=github)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero

    response = client.post("/api/admin/integrations", json=_mcp_server_body(), headers=headers)

    row = response.json()
    assert row["id"] == "acme-tools" and row["vendor"] == "mcp" and row["state"] == "applied", row
    assert asked == [("Acme Tools", "https://tools.acme.test/mcp/reports", "acme-room-token")]
    assert "lists 4 tools: 2 marked read-only, 2 not" in row["state_detail"]
    assert row["spec"]["tools"] == {"read": ["get_order", "search_orders"], "write": ["refund_order", "tag_order"]}
    assert row["spec"]["identity"] == {"owner": "dana@example.com"} and row["spec"]["audit_log"] is True
    # The token: with the permission service, nowhere else, never echoed.
    assert bab.credentials == {"acme-tools": {"token": "acme-room-token"}}
    assert "acme-room-token" not in response.text and not sero.puts and not sero.syncs
    assert "acme-room-token" not in client.get("/api/admin/integrations", headers=headers).text
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "mcp" and integ["name"] == "Acme Tools" and integ["ceiling"] == ["mcp_tools_read"]
    assert admin.targets == {"acme-tools-mcp": {
        "transport": "http", "url": "https://tools.acme.test/mcp/reports", "trust": "untrusted", "on_untrusted": "flag",
        "identity": "forward", "session": "per-persona", "auth_method": "service-token", "credential_key": "TOKEN",
        "client_name": "liminal-gateway", "catalog_token_provider": "lease:acme-tools",
        "required_scope": "acme-tools:write", "tool_scopes": {"get_order": "acme-tools:read", "search_orders": "acme-tools:read"},
    }}
    assert not github.open_pr_calls
    # Connected for reading and writing, the ceiling carries both levels.
    row = client.post("/api/admin/integrations", json=_mcp_server_body(base_access="write"), headers=headers).json()
    assert row["id"] == "acme-tools" and row["state"] == "applied", row
    (integ,) = bab.integrations("x")
    assert sorted(integ["ceiling"]) == ["mcp_tools_read", "mcp_tools_write"]
    # The lanes survive a restart: they come from what the room kept, not from a table in the code.
    with sessionmaker(bind=create_engine(f"sqlite:///{tmp_path}/kobo.db"))() as session:
        lanes = gateway_lane.current(session, None)
    read = lanes.lane_for("mcp:acme-tools", "mcp_tools_read")
    write = lanes.lane_for("mcp:acme-tools", "mcp_tools_write")
    assert read.scopes == ("acme-tools:read",) and write.scopes == ("acme-tools:read", "acme-tools:write")
    assert read.handlers == write.handlers == ("acme-tools-mcp",) and read.allow == ("acme-tools-mcp.*",)
    assert {"acme-tools:read", "acme-tools:write"} <= lanes.managed_scopes and "acme-tools-mcp" in lanes.managed_handlers
    assert lanes.opens_tool("mcp", "mcp_tools_read")
    # An agent's grant on this connection earns this server's lane and no other server's.
    bab._grants[1] = {"id": 1, "agent": "janus", "integration": "acme-tools", "permission": "mcp_tools_read", "state": "active"}
    assert gateway_lane.held_permissions(bab, "janus", "x") == [("mcp:acme-tools", "mcp_tools_read")]


def test_an_atlassian_connections_tool_rules_are_read_off_its_gateway_target_and_the_lanes():
    """Gate (authorization): the room sends the permission service the same tool rules it gives
    the gateway. From Atlassian's own target and the lanes: a reading permission opens every
    tool the target does not name, Write issues opens the Jira writing tools and no other named
    tool, and a tool behind a scope no permission earns is open to nobody."""
    from kobo_api import admin_integrations, gateway_lane
    from kobo_api.bab import all_permissions
    from kobo_api.models import AdminIntegration
    row = AdminIntegration(id="atlassian", vendor="atlassian", name="Atlassian",
                           spec={"auth": "basic_token", "url": "https://mcp.atlassian.com/v2/mcp"})
    target = admin_integrations.target_spec(row)
    offered = all_permissions(FakeBab(integrations=[], catalogue=ATLASSIAN_CATALOGUE), "atlassian", "x")

    rules = gateway_lane.tool_rules(target, "atlassian", offered, _lanes())

    assert rules["default"] == ["atlassian_jira_issues_read", "atlassian_jira_issues_write"]
    assert set(rules["tools"]) == set(target["tool_scopes"]) and "getJiraIssue" not in rules["tools"]
    assert ({tool for tool, allowed in rules["tools"].items() if allowed}
            == set(admin_integrations.ATLASSIAN_JIRA_WRITE_TOOLS))
    assert rules["tools"]["editJiraIssue"] == rules["tools"]["transitionJiraIssue"] == ["atlassian_jira_issues_write"]
    for tool in (*admin_integrations.ATLASSIAN_CONFLUENCE_WRITE_TOOLS, *admin_integrations.ATLASSIAN_NEVER_TOOLS):
        assert rules["tools"][tool] == []
    assert admin_integrations.service_spec(row, offered, _lanes()) == {"tool_rules": rules}


def test_both_puts_of_an_atlassian_connection_carry_the_same_tool_rules(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization): saving an Atlassian connection by an account's email and API token
    puts it in the permission service twice, the second time to hand the pair over. A put
    replaces the spec the service holds, so both carry the same spec, tool rules included, and
    the rules are the ones the gateway's target and the lanes give."""
    from kobo_api import admin_integrations, gateway_lane
    monkeypatch.setattr(admin_integrations, "_basic_probe", lambda *a: None)
    bab = FakeBab(integrations=[], catalogue=ATLASSIAN_CATALOGUE)
    bab.keeps = {"atlassian"}
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    puts: list[tuple] = []
    put = bab.put_integration

    def recorded(integration, vendor, spec, ceiling, actor, parent=None, credential=None):
        puts.append((dict(spec), credential))
        return put(integration, vendor, spec, ceiling, actor, parent=parent, credential=credential)
    monkeypatch.setattr(bab, "put_integration", recorded)
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "write", "auth": "basic_token",
            "identity": {"email": "bot@example.com"}, "secrets": {"TOKEN": "tok-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}

    row = client.post("/api/admin/integrations", json=body, headers=headers).json()

    assert row["state"] == "applied", row
    (plain, _), (handed, pair) = puts
    assert plain == handed and pair == {"email": "bot@example.com", "token": "tok-1"}
    assert plain["tool_rules"] == gateway_lane.tool_rules(
        admin.targets["atlassian"], "atlassian", ["atlassian_jira_issues_read", "atlassian_jira_issues_write"], _lanes())
    assert plain["tool_rules"]["tools"]["editJiraIssue"] == ["atlassian_jira_issues_write"]
    (held,) = bab.integrations("x")
    assert held["spec"] == plain


def test_an_mcp_server_connected_with_one_token_sends_tool_rules_that_follow_its_read_tools(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization): an MCP server connected with a single token tells the permission
    service which permission opens which tool, beside its name, address and owner. Use its read
    tools opens the tools the server marks read-only; Use every tool opens those and every
    other tool. A save that lists other read tools sends the rules that go with them. The same
    put carries the server's tools by name (`tools.read`, `tools.write`): a change that names
    tools is picked from `write`, and the row says the lists were sent. An app that issues a
    token for each agent is not such a connection."""
    from kobo_api import admin_integrations
    from kobo_api.models import AdminIntegration
    tools = list(ACME_TOOLS)
    monkeypatch.setattr(admin_integrations, "_mcp_tools", lambda name, address, token: tools)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    client.app.state.clients.liminal_admin = FakeLiminalAdmin()

    row = client.post("/api/admin/integrations", json=_mcp_server_body(base_access="write"), headers=headers).json()

    assert row["state"] == "applied", row
    (held,) = bab.integrations("x")
    assert held["spec"] == {
        "name": "Acme Tools", "address": "https://tools.acme.test/mcp/reports", "owner": "dana@example.com",
        "url": "https://tools.acme.test/mcp/reports",
        "tool_rules": {"default": ["mcp_tools_write"],
                       "tools": {"get_order": ["mcp_tools_read", "mcp_tools_write"],
                                 "search_orders": ["mcp_tools_read", "mcp_tools_write"]}},
        "tools": {"read": ["get_order", "search_orders"], "write": ["refund_order", "tag_order"]},
    }
    assert row["spec"]["tools_sent"] is True
    # Saved again once the server marks another tool read-only: the rules name it on that save.
    tools.append({"name": "list_refunds", "annotations": {"readOnlyHint": True}})
    client.post("/api/admin/integrations", json=_mcp_server_body(base_access="write"), headers=headers)
    (held,) = bab.integrations("x")
    assert sorted(held["spec"]["tool_rules"]["tools"]) == ["get_order", "list_refunds", "search_orders"]
    assert held["spec"]["tools"]["read"] == ["get_order", "list_refunds", "search_orders"]
    app = AdminIntegration(id="acme-app", vendor="mcp", name="Acme App", spec={"auth": "mcp_server", "sign_in": "identity"})
    assert not admin_integrations.shares_one_credential(app)
    assert admin_integrations.service_spec(app, ["mcp_tools_read", "mcp_tools_write"], _lanes()) is None


def test_an_mcp_server_kept_to_some_groups_is_offered_to_their_agents_alone(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization): the admin who connects an MCP server may keep it to some of the
    room's groups. Only agents in those groups see it on their Access tab and only they may ask
    for it; with no group chosen every group's agents are offered it. A group the room does not
    have is refused before anything connects, a replace that says nothing about groups keeps
    them, and a connection an agent already asked for stays on its tab when the groups change."""
    from kobo_api import admin_integrations
    from kobo_api.config import GroupChoice
    monkeypatch.setattr(admin_integrations, "_mcp_tools", lambda name, address, token: ACME_TOOLS)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    config = _config(tmp_path, bab_url="http://bab.bab.svc:8080",
                     groups=[GroupChoice(name="payments", okta_group="corp-payments"), GroupChoice(name="growth", okta_group="corp-growth")])
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    client, headers = _client__api_admin_integrations(tmp_path, fake_storage, config, github=github, sero=FakeSero())
    client.app.state.clients.bab = bab
    client.app.state.clients.liminal_admin = FakeLiminalAdmin()
    with sessionmaker(bind=create_engine(f"sqlite:///{tmp_path}/kobo.db"))() as s:
        for name, group in (("till", "payments"), ("scout", "growth"), ("commons", None)):
            s.add(Agent(name=name, persona="helpful-generalist", model_id="m", skills=[], status=AgentStatus.READY,
                        group_name=group, created_by="ops@example.com"))
        s.commit()
    connect = lambda **changes: client.post("/api/admin/integrations", json=_mcp_server_body(**changes), headers=headers)
    offered = lambda agent: [a["id"] for v in client.get(f"/api/agents/{agent}/access", headers=headers).json()["vendors"]
                             if v["id"].startswith("mcp") and v["connected"] for a in v["accounts"]]
    ask = lambda agent: client.post(f"/api/agents/{agent}/access/requests", headers=headers,
                                    json={"integration": "acme-tools", "permissions": ["mcp_tools_read"]})

    refused = connect(groups=["payments", "nobody"])
    assert refused.status_code == 409 and "no group named nobody" in refused.json()["error"]
    assert client.get("/api/admin/integrations", headers=headers).json()["integrations"] == []

    row = connect(groups=["payments"]).json()
    assert row["state"] == "applied" and row["spec"]["groups"] == ["payments"], row
    assert "only agents in payments are offered it" in row["state_detail"]
    assert offered("till") == ["acme-tools"] and offered("scout") == [] and offered("commons") == []
    # On the agent's tab the server is a row of its own, under its name, not one "MCP server" row.
    (server,) = [v for v in client.get("/api/agents/till/access", headers=headers).json()["vendors"] if v.get("server")]
    assert (server["id"], server["label"], server["kind"]) == ("mcp:acme-tools", "Acme Tools", "service")
    assert [p["name"] for g in server["groups"] for p in g["permissions"]] == ["mcp_tools_read", "mcp_tools_write"]
    no = ask("scout")
    assert no.status_code == 403 and "offered to agents in payments only, and scout is in growth" in no.json()["error"]
    # An assistant that asks is told the same thing, in the route's words.
    with pytest.raises(ToolError, match="offered to agents in payments only, and scout is in growth"):
        _call_tool(mcp_coverage.tool_server(client.app), "kobo_request_access", _ctx_for("ops@example.com"),
                   agent="scout", integration="acme-tools", permissions=["mcp_tools_read"])
    assert ask("commons").status_code == 403 and not bab.requests("pending", None, "x")
    assert ask("till").status_code == 201

    # A replace that says nothing keeps the groups; an empty list offers it to every group.
    assert connect().json()["spec"]["groups"] == ["payments"]
    assert "groups" not in connect(groups=[]).json()["spec"]
    assert offered("scout") == offered("commons") == ["acme-tools"]

    # Moved to another group, it leaves the tabs of agents with nothing there and stays where one is waiting.
    assert connect(groups=["growth", "shared"]).json()["spec"]["groups"] == ["growth", "shared"]
    assert offered("till") == offered("scout") == offered("commons") == ["acme-tools"]
    assert connect(groups=["growth"]).status_code == 201 and offered("commons") == []

    # Only an MCP server is kept to groups.
    other = client.post("/api/admin/integrations", headers=headers, json={
        "vendor": "aws", "name": "acme-audit", "base_access": "read", "auth": "aws_role",
        "identity": {"role_arn": AWS_ROLE}, "groups": ["payments"]})
    assert other.status_code == 409 and "only an MCP server" in other.json()["error"]


def test_an_mcp_server_is_refused_without_an_owner_an_audit_log_https_or_a_name_of_its_own(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): nothing connects without a named owner and the server's own
    audit log; the address is HTTPS; a token the server refuses is kept nowhere; a read connection
    to a server that marks no tool read-only opens nothing, so it is refused; and a name whose id
    belongs to a vendor, another connection or an agent's repository set is refused."""
    from kobo_api import admin_integrations
    listed = {"tools": ACME_TOOLS}

    def tools(name, address, token):
        if token == "bad":
            raise admin_integrations.ConnectRefused(f"{name} did not accept the token (HTTP 401); nothing was connected")
        return listed["tools"]
    monkeypatch.setattr(admin_integrations, "_mcp_tools", tools)
    bab = FakeBab(integrations=[{"integration": "github", "vendor": "github", "ceiling": [], "kind": "connection"}],
                  catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin

    def refused(**changes) -> str:
        r = client.post("/api/admin/integrations", json=_mcp_server_body(**changes), headers=headers)
        assert r.status_code == 409, r.text
        return r.json()["error"]

    assert "named owner" in refused(identity={"audit_log": "yes"})
    assert "named owner" in refused(identity={"owner": "the data team", "audit_log": "yes"})
    assert "its own audit log" in refused(identity={"owner": "dana@example.com"})
    assert "https://" in refused(address="http://tools.acme.test")
    # The address is used exactly as given, so a host alone is not one: nobody can say its path.
    assert "names a host and no path" in refused(address="https://tools.acme.test")
    assert "did not accept the token" in refused(secrets={"TOKEN": "bad"})
    assert "the token the room calls it with" in refused(secrets={})
    assert "is taken" in refused(name="GitHub")
    assert "is taken" in refused(name="Amplitude")
    assert "cannot name an MCP server" in refused(name="9 lives")
    listed["tools"] = [{"name": "tag_order"}]
    assert "marks none of its 1 tools as read-only" in refused()
    listed["tools"] = []
    assert "lists no tools" in refused(base_access="write")
    assert bab.credentials == {} and admin.targets == {}
    assert [i["id"] for i in client.get("/api/admin/integrations", headers=headers).json()["integrations"]] == ["github"]
    # A permission service too old to keep a credential says so before the server is asked anything.
    client.app.state.clients.bab = FakeBab(integrations=[])
    assert "needs a newer version" in refused()


def test_an_app_that_issues_its_own_tokens_connects_with_the_services_identity_and_no_secret_or_with_a_client_secret_the_service_keeps(
        tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets; kobo#616): an MCP server whose app issues a token for each
    agent's lease connects with no token of the room's. The permission service is asked to sign
    in at the app's token address before anything is kept (`POST /probe/mcp`: the token address,
    the server the token is for, the kind of sign-in) and the save tells it the same three
    (`PUT /integrations/{id}`: `sign_in`, `token_url`, `resource`). With the service's signed
    identity no credential is sent or kept anywhere; with a client id and secret the service
    keeps the pair and the room none of it. The room never holds one of the app's tokens, so it
    lists no tools: the gateway's target puts every tool behind the read scope and the token's
    own scope decides. An app that refuses is kept nowhere, and the form is told the identity an
    app's owner writes a trust rule for, or that the room has none."""
    from kobo_api import admin_integrations

    def no_listing(*args):
        raise AssertionError("the room holds no token to list an app's tools with")
    monkeypatch.setattr(admin_integrations, "_mcp_tools", no_listing)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    app = {"owner": "dana@example.com", "audit_log": "yes", "token_url": "https://auth.acme.test/token"}

    # What the form shows: the identity to trust, its audience left to each app's token address.
    setup = client.get("/api/admin/integrations/mcp/setup", headers=headers).json()
    assert setup["identity"] == {"issuer": "https://accounts.google.com", "subject": "102000000000000000000",
                                 "email": "access@example.iam.gserviceaccount.com", "audience": None}
    assert setup["identity_note"] is None and setup["token_seconds"] == 900

    response = client.post("/api/admin/integrations", headers=headers,
                           json=_mcp_server_body(identity={**app, "sign_in": "identity"}, secrets={}))

    row = response.json()
    assert row["id"] == "acme-tools" and row["state"] == "applied", row
    assert bab.mcp_probes == [{"token_url": "https://auth.acme.test/token", "resource": "https://tools.acme.test/mcp/reports",
                               "sign_in": "identity", "client_id": None}]
    (integ,) = bab.integrations("x")
    assert integ["spec"] == {"name": "Acme Tools", "address": "https://tools.acme.test/mcp/reports", "owner": "dana@example.com",
                             "url": "https://tools.acme.test/mcp/reports",
                             "sign_in": "identity", "token_url": "https://auth.acme.test/token",
                             "resource": "https://tools.acme.test/mcp/reports"}
    assert integ["ceiling"] == ["mcp_tools_read"]
    # No secret anywhere: none sent, none kept, and the row says so.
    assert bab.credentials == {} and not sero.puts and not sero.syncs
    assert "no secret is kept anywhere" in row["state_detail"] and "subject 102000000000000000000" in row["state_detail"]
    spec = row["spec"]
    assert (spec["sign_in"], spec["token_url"], spec["resource"]) == (
        "identity", "https://auth.acme.test/token", "https://tools.acme.test/mcp/reports")
    assert spec["identity"] == {"owner": "dana@example.com"} and spec["secret_keys"] == [] and "tools" not in spec
    assert admin.targets == {"acme-tools-mcp": {
        "transport": "http", "url": "https://tools.acme.test/mcp/reports", "trust": "untrusted", "on_untrusted": "flag",
        "identity": "forward", "session": "per-persona", "auth_method": "service-token", "credential_key": "TOKEN",
        "client_name": "liminal-gateway", "catalog_token_provider": "lease:acme-tools",
        "required_scope": "acme-tools:read",
    }}

    # A room with no signed identity: the form is told, the identity kind is refused, and the
    # app signs the room in with a client id and a secret, which the service alone keeps.
    bab.signed_identity = False
    setup = client.get("/api/admin/integrations/mcp/setup", headers=headers).json()
    assert setup["identity"] is None and "no signed identity" in setup["identity_note"]

    def refused(**changes) -> str:
        r = client.post("/api/admin/integrations", json=_mcp_server_body(**changes), headers=headers)
        assert r.status_code == 409, r.text
        return r.json()["error"]

    assert "no signed identity" in refused(name="Other Tools", identity={**app, "sign_in": "identity"}, secrets={})
    by_secret = {**app, "sign_in": "client_secret", "client_id": "room-1"}
    assert "needs both" in refused(name="Other Tools", identity=by_secret, secrets={})
    assert "token address" in refused(name="Other Tools", identity={**by_secret, "token_url": "http://auth.acme.test/token"},
                                      secrets={"CLIENT_SECRET": "s3cret-pair"})
    assert "is not a way" in refused(name="Other Tools", identity={**app, "sign_in": "password"}, secrets={})
    said = refused(name="Other Tools", identity={**by_secret, "token_url": "https://refuse.acme.test/token"},
                   secrets={"CLIENT_SECRET": "s3cret-pair"})
    assert "the app refused" in said and "nothing was connected" in said and "s3cret-pair" not in said
    assert [i["integration"] for i in bab.integrations("x")] == ["acme-tools"] and bab.credentials == {}

    response = client.post("/api/admin/integrations", headers=headers,
                           json=_mcp_server_body(base_access="write", identity=by_secret, secrets={"CLIENT_SECRET": "s3cret-pair"}))

    row = response.json()
    assert row["id"] == "acme-tools" and row["state"] == "applied", row
    assert bab.mcp_probes[-1] == {"token_url": "https://auth.acme.test/token", "resource": "https://tools.acme.test/mcp/reports",
                                  "sign_in": "client_secret", "client_id": "room-1"}
    assert bab.credentials == {"acme-tools": {"client_id": "room-1", "client_secret": "s3cret-pair"}}
    (integ,) = bab.integrations("x")
    assert integ["spec"]["sign_in"] == "client_secret" and sorted(integ["ceiling"]) == ["mcp_tools_read", "mcp_tools_write"]
    assert "s3cret-pair" not in response.text and not sero.puts
    assert "s3cret-pair" not in client.get("/api/admin/integrations", headers=headers).text
    assert "keeps the client secret" in row["state_detail"] and "client_id room-1" in row["state_detail"]
    assert row["spec"]["identity"] == {"owner": "dana@example.com", "client_id": "room-1"}
    assert row["spec"]["secret_keys"] == ["CLIENT_SECRET"]
    assert admin.targets["acme-tools-mcp"]["required_scope"] == "acme-tools:read"
    assert "tool_scopes" not in admin.targets["acme-tools-mcp"]


def test_listing_an_mcp_servers_tools_sends_the_token_only_to_the_named_address_and_reads_every_page(monkeypatch):
    """Gate (secrets): the connect check speaks MCP at the address with `/mcp` on the end, the token
    as a Bearer, the server's session id carried on; a redirect is an answer, never a place to send
    the token next; a refusal never repeats the token; every page of the listing is read, from JSON
    or an event stream."""
    from kobo_api import admin_integrations
    calls: list[dict] = []
    state = {"status": 200}

    def fake_post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        body = kwargs["json"]
        if state["status"] != 200:
            return httpx.Response(state["status"], headers={"Location": "https://elsewhere.test/"})
        if body["method"] == "initialize":
            return httpx.Response(200, headers={"Mcp-Session-Id": "s-1"}, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "tools/list" and not body["params"]:
            answer = {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "search_orders"}], "nextCursor": "p2"}}
            return httpx.Response(200, text=f"event: message\ndata: {json.dumps(answer)}\n\n")
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "tag_order"}, {"no": "name"}]}})
        return httpx.Response(202)
    monkeypatch.setattr(admin_integrations.httpx, "post", fake_post)

    tools = admin_integrations.list_mcp_tools("Acme Tools", "https://tools.acme.test/mcp/reports", "acme-room-token")

    assert [t["name"] for t in tools] == ["search_orders", "tag_order"]
    assert {c["url"] for c in calls} == {"https://tools.acme.test/mcp/reports"}
    assert all(c["headers"]["Authorization"] == "Bearer acme-room-token" and c["follow_redirects"] is False for c in calls)
    assert [c["json"]["method"] for c in calls] == ["initialize", "notifications/initialized", "tools/list", "tools/list"]
    assert all(c["headers"]["Mcp-Session-Id"] == "s-1" for c in calls[1:]) and calls[3]["json"]["params"] == {"cursor": "p2"}
    for status, said in ((401, "did not accept the token"), (302, "with /mcp on the end"), (404, "with /mcp on the end")):
        state["status"] = status
        with pytest.raises(admin_integrations.ConnectRefused) as refused:
            admin_integrations.list_mcp_tools("Acme Tools", "https://tools.acme.test/mcp/reports", "acme-room-token")
        assert said in str(refused.value) and "acme-room-token" not in str(refused.value)


def test_amplitude_connects_with_a_service_account_the_service_checks_keeps_and_leases(tmp_path, fake_storage):
    """Gate (authorization, secrets): Amplitude is a service account the permission service
    exchanges for a token once before anything is kept, then keeps and leases; the room and the
    gateway hold no secret, the secret is never echoed, the connection is read-only whatever was
    asked, the target is Amplitude's own server for the data region, and one grant earns the one
    read scope."""
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "amplitude", "name": "Amplitude", "base_access": "write", "auth": "amplitude_service_account",
            "identity": {"client_id": "sa-123", "region": "eu"}, "secrets": {"CLIENT_SECRET": "amp-secret"}}

    response = client.post("/api/admin/integrations", json=body, headers=headers)

    row = response.json()
    assert row["id"] == "amplitude" and row["state"] == "applied" and row["base_access"] == "read", row
    assert bab.amplitude_probes == [("sa-123", "eu")]
    assert bab.credentials == {"amplitude": {"client_id": "sa-123", "client_secret": "amp-secret"}}
    assert "amp-secret" not in response.text and not sero.puts and not sero.syncs
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "amplitude" and integ["ceiling"] == ["amplitude_read"] and integ["spec"]["region"] == "eu"
    assert admin.targets == {"amplitude-mcp": {
        "transport": "http", "url": "https://mcp.eu.amplitude.com/mcp", "trust": "untrusted", "on_untrusted": "flag",
        "identity": "none", "session": "per-persona", "auth_method": "service-token", "credential_key": "TOKEN",
        "client_name": "liminal-gateway", "catalog_token_provider": "lease:amplitude", "required_scope": "amplitude:read",
    }}
    lane = _lanes().lane_for("amplitude", "amplitude_read")
    assert lane.scopes == ("amplitude:read",) and lane.handlers == ("amplitude-mcp",) and lane.allow == ("amplitude-mcp.*",)
    # A pair Amplitude refuses, a region it has none of, and a missing secret keep nothing.
    kept = dict(bab.credentials)
    for changes, said in (({"identity": {"client_id": "sa-refuse"}}, "invalid_client"),
                          ({"identity": {"client_id": "sa-123", "region": "mars"}}, "data region"),
                          ({"secrets": {}}, "client id and its secret")):
        r = client.post("/api/admin/integrations", json={**body, **changes}, headers=headers)
        assert r.status_code == 409 and said in r.json()["error"] and "amp-secret" not in r.text, r.text
    assert bab.credentials == kept


WIZ_READS = ["wiz_issues_read", "wiz_vulnerabilities_read", "wiz_configuration_read", "wiz_inventory_read",
             "wiz_code_read", "wiz_runtime_read", "wiz_cost_read"]
WIZ_CATALOGUE = {"wiz": {"vendor": "wiz", "groups": [
    {"name": "Access level", "permissions": [
        {"name": "wiz_all_read", "tier": "read", "label": "Full read access", "description": "Read-only access to Wiz.",
         "level": "all", "covers": WIZ_READS}]},
    {"name": "Areas", "permissions": [{"name": name, "tier": "read", "label": name, "description": name} for name in WIZ_READS]}],
    "tiers": _TIERS[:1]}}
WIZ_BODY = {"vendor": "wiz", "name": "Wiz", "base_access": "write", "auth": "wiz_service_account",
            "identity": {"client_id": "wiz-client-1", "data_center": "US17"}, "secrets": {"CLIENT_SECRET": "wiz-secret"}}


def _wiz_room(tmp_path, fake_storage, bab, **overrides):
    """A room whose tool gateway reaches servers through the permission service."""
    config = _config(tmp_path, bab_url="http://bab.bab.svc:8080", agentgateway_url="https://tools.example.com/mcp", **overrides)
    client, headers = _client__api_admin_integrations(
        tmp_path, fake_storage, config, sero=FakeSero(),
        github=FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True))
    client.app.state.clients.bab = bab
    admin = client.app.state.clients.liminal_admin = FakeLiminalAdmin()
    return client, headers, admin


def test_wiz_connects_through_the_permission_service_which_tries_and_keeps_the_pair_and_is_sent_the_tool_rules(
        tmp_path, fake_storage):
    """Gate (authorization, secrets): Wiz is the client ID and secret of a Wiz MCP integration and
    the tenant's data center. The permission service tries the pair before anything is kept, then
    keeps it; the room and the gateway hold no secret and it is never echoed. The connection is
    read only whatever was asked, goes to the service with its data center, toolset and tool
    rules, and its target names each tool behind its area's scope and every other tool behind a
    scope nobody earns. A warning from the probe is kept on the row. Removing it takes the
    credential, the target and the lane back."""
    from kobo_api import admin_integrations, gateway_lane
    from kobo_api.gateway_lane import ISSUER
    bab = FakeBab(integrations=[], catalogue=WIZ_CATALOGUE)
    bab.keeps = {"wiz"}
    bab.wiz_mcp_closed = True
    client, headers, admin = _wiz_room(tmp_path, fake_storage, bab)
    admin.grants[(ISSUER, "sage")] = GatewayGrant(issuer=ISSUER, persona="sage", scopes=("wiz:cost",), allowed_handlers=("wiz-mcp",))
    sero = client.app.state.clients.sero

    response = client.post("/api/admin/integrations", json=WIZ_BODY, headers=headers)

    row = response.json()
    assert row["id"] == "wiz" and row["state"] == "applied" and row["base_access"] == "read", row
    assert bab.wiz_probes == [("wiz-client-1", "us17", "devops")]
    assert bab.credentials == {"wiz": {"client_id": "wiz-client-1", "client_secret": "wiz-secret"}}
    assert "wiz-secret" not in response.text and not sero.puts and not sero.syncs
    assert row["spec"]["identity"] == {"client_id": "wiz-client-1", "data_center": "us17", "toolset": "devops"}
    assert row["spec"]["url"] == "https://mcp.app.wiz.io/?toolset=devops"
    assert row["spec"]["warnings"] == ["Wiz took the client ID and secret, and its MCP server did not open for them."]
    (integ,) = bab.integrations("x")
    assert integ["vendor"] == "wiz" and integ["ceiling"] == sorted(["wiz_all_read", *WIZ_READS]) and integ["credential_kept"] is True
    assert {k: integ["spec"][k] for k in ("name", "data_center", "toolset")} == {
        "name": "Wiz", "data_center": "us17", "toolset": "devops"}
    rules = integ["spec"]["tool_rules"]
    assert rules["default"] == [] and rules["tools"]["list_issues"] == ["wiz_all_read", "wiz_issues_read"]
    assert rules["tools"]["get_resource_cost"] == ["wiz_all_read", "wiz_cost_read"] and rules["tools"]["list_secret_findings"] == []
    target = admin.targets["wiz-mcp"]
    assert (target["url"], target["catalog_token_provider"], target["required_scope"]) == (
        "https://mcp.app.wiz.io/?toolset=devops", "lease:wiz", "wiz:closed")
    assert target["tool_scopes"] == gateway_lane.wiz_tool_scopes() and admin_integrations.carried_target(target)
    assert not admin_integrations.gateway_holds("wiz", "wiz_service_account") and admin_integrations.gateway_holds("wiz", "api_keys")
    # A pair Wiz refuses, a missing secret, something that is no data center and an unknown toolset keep nothing new.
    kept = dict(bab.credentials)
    for changes, said in (({"identity": {"client_id": "wiz-refuse", "data_center": "us17"}}, "Wiz refused the client ID and secret"),
                          ({"secrets": {}}, "the client ID and the client secret of a Wiz MCP integration"),
                          ({"identity": {"client_id": "wiz-client-1", "data_center": "wiz-secret"}}, "such as us17 or eu1"),
                          ({"identity": {"client_id": "wiz-client-1", "data_center": "us17", "toolset": "all"}}, "not a Wiz toolset")):
        r = client.post("/api/admin/integrations", json={**WIZ_BODY, **changes}, headers=headers)
        assert r.status_code == 409 and said in r.json()["error"] and "wiz-secret" not in r.text, r.text
    assert bab.credentials == kept
    # A table corrected in a later release reaches a target the gateway already serves.
    admin.targets["wiz-mcp"] = {**target, "tool_scopes": {"list_issues": "wiz:cost"}}
    with client.app.state.session_factory() as session:
        assert admin_integrations.reconcile_targets(session, client.app.state.clients)["put"] == 1
    assert admin.targets["wiz-mcp"]["tool_scopes"] == gateway_lane.wiz_tool_scopes()

    out = client.delete("/api/admin/integrations/wiz", headers=headers).json()

    assert out["access"].startswith("removed") and out["secret"] == "removed" and "sage" in out["gateway"], out
    assert bab.credentials == {} and bab.integrations("x") == [] and admin.targets == {} and (ISSUER, "sage") not in admin.grants


def test_a_wiz_grant_opens_its_own_areas_tools_and_some_tools_open_for_nobody():
    """Gate (authorization): what a Wiz permission opens is one table. One area's read opens that
    area's tools and no other's, at the gateway and in the rules the permission service decides
    by; full read access opens every area's; a tool no area names, and each tool that is never
    opened, stays closed with every area held."""
    from kobo_api import admin_integrations as ai
    from kobo_api import agentgateway_admin, gateway_lane
    from kobo_api.models import AdminIntegration
    row = AdminIntegration(id="wiz", vendor="wiz", name="Wiz", base_access="read", created_by="ops@example.com",
                           spec={"auth": ai.WIZ_AUTH, "identity": {"client_id": "c", "data_center": "us17", "toolset": "core"}})
    target, lanes = ai.wiz_target_spec(row), _lanes()
    assert target["url"] == "https://mcp.app.wiz.io/?toolset=core" and ai.shares_one_credential(row)
    areas = {permission: set(tools) for permission, (_, tools) in gateway_lane.WIZ_AREAS.items()}
    named = set().union(*areas.values())
    assert set(areas) == set(WIZ_READS) and sum(map(len, areas.values())) == len(named) == 52
    assert not named & set(gateway_lane.WIZ_NEVER_OPENED) and len(gateway_lane.WIZ_NEVER_OPENED) == 20

    def opened(*permissions):
        """The tools an agent holding these may call: at the gateway, and by the service's rules."""
        held = gateway_lane.lanes_of([("wiz", p) for p in permissions], lanes)
        grant = {"persona": "sage", "scopes": sorted({s for lane in held for s in lane.scopes}),
                 "allowed_handlers": sorted({h for lane in held for h in lane.handlers})}
        (rule,) = agentgateway_admin.rules_for(grant, {"wiz-mcp": target}) or [""]
        at_gateway = {tool for tool in target["tool_scopes"] if f'"{tool}"' in rule}
        assert "mcp.tool.name in [" in rule or not at_gateway  # only named tools, never the whole target
        rules = gateway_lane.tool_rules(target, "wiz", ["wiz_all_read", *WIZ_READS], lanes)
        by_rules = {tool for tool, needs in rules["tools"].items() if set(needs) & set(permissions)}
        assert rules["default"] == [] and at_gateway == by_rules
        return by_rules

    assert opened("wiz_cost_read") == areas["wiz_cost_read"] == {
        "get_cost_analysis_grouped", "list_cost_optimization_opportunities", "get_resource_cost", "get_kubernetes_cost"}
    assert opened("wiz_issues_read", "wiz_code_read") == areas["wiz_issues_read"] | areas["wiz_code_read"]
    assert opened("wiz_all_read") == opened(*WIZ_READS) == opened("wiz_all_read", *WIZ_READS) == named
    assert opened() == set()
    # The rules name every never-opened tool for nobody, and a tool the table does not name is not in them:
    # it falls to the default, which is nobody too.
    rules = gateway_lane.tool_rules(target, "wiz", ["wiz_all_read", *WIZ_READS], lanes)
    assert all(rules["tools"][tool] == [] for tool in gateway_lane.WIZ_NEVER_OPENED)
    assert "some_new_tool" not in rules["tools"] and "create_penetration_test_finding" in rules["tools"]
    # A never-opened name wins over an area that names it by mistake.
    assert gateway_lane.wiz_tool_scopes()["list_secret_findings"] == gateway_lane.WIZ_CLOSED_SCOPE
    assert gateway_lane.WIZ_CLOSED_SCOPE not in lanes.managed_scopes and "wiz:cost" in lanes.managed_scopes


def test_a_wiz_connect_the_room_cannot_serve_or_over_an_earlier_key_pair_row_stores_nothing(tmp_path, fake_storage):
    """Gate (secrets, integrity): Wiz needs the permission service, a service that knows Wiz, and a
    tool gateway that reaches servers through the service; each missing is a sentence before Wiz
    is asked anything. A Wiz row an earlier version made as a key pair still lists as it was, and a
    connect over it is refused: its Remove takes back what it stored."""
    from kobo_api import admin_integrations
    for name in ("off", "first", "old", "pair"):
        (tmp_path / name).mkdir()
    client, headers = _client__api_admin_integrations(tmp_path / "off", fake_storage, _config(tmp_path / "off"),
                                                       github=FakeGitHub(existing_repos={GATEWAY_REPO}), sero=FakeSero())
    r = client.post("/api/admin/integrations", json=WIZ_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "Wiz needs the permission service, which keeps the integration's client ID and secret and decides what each "
        "agent may read; turn Access on first")
    # The permission service is on and the room names only the gateway it had first.
    bab = FakeBab(integrations=[], catalogue=WIZ_CATALOGUE)
    client, headers = _access_client(tmp_path / "first", fake_storage, bab=bab)
    r = client.post("/api/admin/integrations", json=WIZ_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == admin_integrations.WIZ_NEEDS_CARRIER and "\u2014" not in r.text
    assert bab.wiz_probes == [] and bab.integrations("x") == []
    # A permission service from before it knew Wiz.
    older = FakeBab(integrations=[])
    client, headers, _ = _wiz_room(tmp_path / "old", fake_storage, older)
    r = client.post("/api/admin/integrations", json=WIZ_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "this room's permission service does not keep a Wiz connection yet; it needs a newer version first")
    assert older.wiz_probes == [] and older.credentials == {}
    # A key pair row from an earlier version, in a room that still names the first gateway too.
    bab = FakeBab(integrations=[], catalogue=WIZ_CATALOGUE)
    client, headers, _ = _wiz_room(tmp_path / "pair", fake_storage, bab)
    pair = {"vendor": "wiz", "name": "Wiz", "base_access": "read", "auth": "api_keys",
            "secrets": {"CLIENT_ID": "w-1", "CLIENT_SECRET": "w-2"}}
    assert client.post("/api/admin/integrations", json=pair, headers=headers).status_code == 201
    r = client.post("/api/admin/integrations", json=WIZ_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "Wiz is connected here the way an earlier version did it; remove that connection first, then add Wiz again")
    (kept,) = client.get("/api/admin/integrations", headers=headers).json()["integrations"]
    assert (kept["id"], kept["spec"]["auth"]) == ("wiz", "api_keys") and bab.wiz_probes == [] and bab.credentials == {}


AZURE_TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
AZURE_CLIENT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
AZURE_APP = {"tenant_id": AZURE_TENANT, "client_id": AZURE_CLIENT}
AZURE_DEV, AZURE_PROD, AZURE_OLD = (s[0] for s in FakeBab.SUBSCRIPTIONS)
AZURE_SOLO = "44444444-4444-4444-8444-444444444444"
AZURE_GROUP_BODY = {"vendor": "azure", "name": "example-azure", "base_access": "write", "auth": "azure_parent",
                    "identity": {**AZURE_APP, "parent_resource": "example-platform"}}
AZURE_SUBSCRIPTION_BODY = {"vendor": "azure", "name": "example-solo", "base_access": "read", "auth": "azure_subscription",
                           "identity": {**AZURE_APP, "subscription": AZURE_SOLO.upper()}}
AZURE_READS = ["azure_all_read", "azure_area_compute_read", "azure_compute_read", "azure_network_read"]

AZURE_CARD = {"name": "azure", "path": "/tools/azure", "card": {
    "handler": "azure", "description": "Azure through the room's permissions.", "required_scope": "azure:read",
    "labels": {"vendor": "azure"}, "tools": [
        {"name": "read", "description": "Read one path.", "permissions": ["azure_compute_read"], "risk": "low"}]}}


def _azure_bab() -> FakeBab:
    bab = FakeBab(integrations=[])
    bab._catalogue["azure"] = AZURE_CATALOGUE
    return bab


def test_azure_connects_as_a_management_group_or_one_subscription_with_no_secret_anywhere(tmp_path, fake_storage):
    """Gate (authorization, secrets): Azure is an app registration that trusts the permission
    service's identity, so the connection holds no secret. The page shows the three values of
    its federated credential, read from the service. A management group is the parent shape:
    the service signs in and reads it before anything is saved, it is held with no ceiling,
    and its subscriptions are listed for an admin to pick; a picked one is read once and held
    under it with the read ceiling. One subscription connects alone with the app registration
    of its own. Read only, whatever was asked, and nothing goes to the secrets service."""
    from kobo_api import admin_integrations
    bab = _azure_bab()
    client, headers, admin = _wiz_room(tmp_path, fake_storage, bab)
    sero = client.app.state.clients.sero

    page = client.get("/api/admin/integrations/azure/setup?mode=parent&target=example-platform", headers=headers).json()
    assert page["identity"] == {"issuer": "https://accounts.google.com", "subject": "102000000000000000000",
                                "audience": "api://AzureADTokenExchange"}
    assert page["identity_note"] is None and page["role"] == "Reader" and page["checked"] is True
    assert page["scope"] == "/providers/Microsoft.Management/managementGroups/example-platform"
    for said in ('"issuer": "https://accounts.google.com"', '"subject": "102000000000000000000"', "api://AzureADTokenExchange",
                 "--sign-in-audience AzureADMyOrg", "--role Reader", f"--scope {page['scope']}"):
        assert said in page["az"], said
    one = client.get(f"/api/admin/integrations/azure/setup?mode=subscription&target={AZURE_SOLO}", headers=headers).json()
    assert one["mode"] == "subscription" and one["scope"] == f"/subscriptions/{AZURE_SOLO}" and one["scope"] in one["az"]

    row = client.post("/api/admin/integrations", json=AZURE_GROUP_BODY, headers=headers).json()
    assert (row["id"], row["state"], row["base_access"]) == ("example-azure", "applied", "read"), row
    assert row["spec"]["kind"] == "org" and row["spec"]["parent_resource"] == "example-platform"
    assert row["spec"]["identity"] == {**AZURE_APP, "parent_resource": "example-platform"} and row["spec"]["secret_keys"] == []
    assert "3 subscription(s) under it: pick the ones to connect under Check subscriptions" in row["state_detail"]
    assert bab.azure_probes == [{**AZURE_APP, "parent": "example-platform"}]
    (held,) = bab.integrations("x")
    assert (held["kind"], held["ceiling"]) == ("org", [])
    assert held["spec"] == {**AZURE_APP, "parent_resource": "example-platform", "name": "example-azure"}

    # Check subscriptions lists the whole tree for picking; nothing connects by itself.
    found = client.post("/api/admin/integrations/example-azure/accounts/check", headers=headers).json()
    assert found["parent"] == "example-platform" and found["connected"] == []
    assert [(a["id"], a["reachable"], a["folder_path"]) for a in found["accounts"]] == [
        (AZURE_DEV, True, []), (AZURE_PROD, True, ["Workloads", "Production"]), (AZURE_OLD, None, [])]
    assert [(a["id"], a["reason"]) for a in found["without_role"]] == [(AZURE_OLD, "subscription is Warned")]
    assert len(bab.integrations("x")) == 1

    # The admin picks: one connects, one the app registration cannot read is refused in the
    # service's sentence, one not under the group is refused, and a repeat is left alone.
    bab.refused_subscriptions.add(AZURE_DEV)
    picked = client.post("/api/admin/integrations/example-azure/accounts/connect",
                         json={"accounts": [AZURE_PROD.upper(), AZURE_DEV, AZURE_SOLO, "prod"]}, headers=headers).json()
    assert [(a["id"], a["integration"]) for a in picked["connected"]] == [(AZURE_PROD, "example-prod")]
    assert [(a["id"], a["reason"].split(":")[0]) for a in picked["refused"]] == [
        (AZURE_DEV, f"the permission service refused the subscription {AZURE_DEV}"),
        (AZURE_SOLO, "not under example-azure as the permission service lists it"),
        ("prod", "not an Azure subscription ID")]
    assert bab.azure_probes[-2:] == [{**AZURE_APP, "subscription": AZURE_PROD}, {**AZURE_APP, "subscription": AZURE_DEV}]
    rows = {i["integration"]: i for i in bab.integrations("x")}
    assert set(rows) == {"example-azure", "example-prod"}
    prod = rows["example-prod"]
    assert (prod["parent"], prod["kind"], prod["ceiling"]) == ("example-azure", "account", AZURE_READS)
    assert prod["spec"] == {"subscription": AZURE_PROD, "name": "Example Prod"}
    panel = {r["id"]: r for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]}
    child = panel["example-prod"]
    assert (child["name"], child["state"], child["spec"]["auth"]) == ("Example Prod", "applied", "azure_subscription")
    assert child["spec"]["parent"] == "example-azure" and child["spec"]["subscription"] == AZURE_PROD
    assert child["spec"]["folder_path"] == ["Workloads", "Production"]
    again = client.post("/api/admin/integrations/example-azure/accounts/connect", json={"projects": [AZURE_PROD]}, headers=headers).json()
    assert [a["id"] for a in again["already"]] == [AZURE_PROD] and again["connected"] == []

    # One subscription by itself carries the app registration and the read ceiling.
    row = client.post("/api/admin/integrations", json=AZURE_SUBSCRIPTION_BODY, headers=headers).json()
    assert (row["id"], row["state"], row["spec"]["kind"]) == ("example-solo", "applied", "account"), row
    assert row["spec"]["subscription"] == AZURE_SOLO and row["spec"]["identity"] == {**AZURE_APP, "subscription": AZURE_SOLO}
    assert bab.azure_probes[-1] == {**AZURE_APP, "subscription": AZURE_SOLO.upper()}
    solo = {i["integration"]: i for i in bab.integrations("x")}["example-solo"]
    assert (solo["kind"], solo["parent"], solo["ceiling"]) == ("account", None, AZURE_READS)
    assert solo["spec"] == {**AZURE_APP, "subscription": AZURE_SOLO, "name": "example-solo"}

    # No secret anywhere, no target of the connection's own, and the Access tab's tree offers
    # the two subscriptions and never the management group.
    assert sero.puts == [] and bab.credentials == {} and admin.targets == {}
    assert all(r["credential_ref"] is None for r in panel.values())
    assert not admin_integrations.gateway_holds("azure", "azure_parent")
    picker = {v["id"]: v for v in client.get("/api/access/picker", headers=headers).json()["vendors"]}["azure"]
    assert picker["account_noun"] == "subscription" and [o["id"] for o in picker["organizations"]] == ["example-azure"]
    assert {a["id"]: a["organization"] for a in picker["accounts"]} == {"example-prod": "example-azure", "example-solo": None}
    # Nothing of Azure's is written in the room for the Access tab or the lanes: the levels are
    # the catalogue's, and what a read opens comes from the card the service lists for its tools.
    from kobo_api.bab import picker as access_picker
    lanes = _lanes([AZURE_CARD])
    lane = lanes.lane_for("azure", "azure_compute_read")
    assert (lane.scopes, lane.handlers, lane.allow) == (("azure:read",), ("azure",), ("azure.*",))
    offered = {p["name"]: p for v in access_picker(bab, "x", lanes=lanes) if v["id"] == "azure"
               for g in v["groups"] for p in g["permissions"]}
    assert offered["azure_all_read"]["tool"] is True and offered["azure_all_read"]["level"] == "all"
    assert offered["azure_area_compute_read"]["tool"] is True and offered["azure_network_read"]["tool"] is False
    # Remove takes a subscription out of the permission service; no gateway target was the connection's.
    out = client.delete("/api/admin/integrations/example-prod", headers=headers).json()
    assert out["access"].startswith("removed") and out["gateway"] == "nothing to remove"
    assert "example-prod" not in {i["integration"] for i in bab.integrations("x")}


def test_an_azure_connect_that_is_refused_or_cannot_be_served_stores_nothing(tmp_path, fake_storage):
    """Gate (authorization, integrity): a subscription the app registration cannot read is
    refused in the permission service's sentence, and an ID of the wrong shape before the
    service is asked; neither stores anything. Azure needs the permission service, a service
    that signs in to Azure, and a tool gateway that reaches the service's own tools: each
    missing is a sentence. A row an earlier version saved still lists as it was, a connect
    over it asks for it to be removed first, and a new one of that kind is not made."""
    from kobo_api import admin_integrations, admin_store
    for name in ("on", "off", "first", "old", "earlier"):
        (tmp_path / name).mkdir()
    bab = _azure_bab()
    client, headers, _ = _wiz_room(tmp_path / "on", fake_storage, bab)
    bab.refused_subscriptions.add(AZURE_SOLO)
    r = client.post("/api/admin/integrations", json=AZURE_SUBSCRIPTION_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        f"the permission service refused the subscription {AZURE_SOLO.upper()}: app registration {AZURE_CLIENT} has no "
        f"access on subscription {AZURE_SOLO.upper()} (or there is no such subscription): assign it Reader there, or on "
        "a management group above it; nothing was connected")
    asked = len(bab.azure_probes)
    for identity, says in (
            ({**AZURE_APP, "tenant_id": "example.onmicrosoft.com", "subscription": AZURE_SOLO}, "directory (tenant) ID"),
            ({**AZURE_APP, "client_id": "my-app", "subscription": AZURE_SOLO}, "application (client) ID"),
            ({**AZURE_APP, "subscription": "Example Prod"}, "subscription ID")):
        r = client.post("/api/admin/integrations", json={**AZURE_SUBSCRIPTION_BODY, "identity": identity}, headers=headers)
        assert r.status_code == 409 and says in r.json()["error"], r.text
    r = client.post("/api/admin/integrations", json={**AZURE_GROUP_BODY, "identity": {**AZURE_APP, "parent_resource": "groups/platform"}},
                    headers=headers)
    assert r.status_code == 409 and "management group is named by its ID" in r.json()["error"]
    assert len(bab.azure_probes) == asked and bab.integrations("x") == []
    assert client.get("/api/admin/integrations", headers=headers).json()["integrations"] == []
    assert client.app.state.clients.sero.puts == []

    # No permission service at all: the page says so, and so does the connect.
    client, headers = _client__api_admin_integrations(tmp_path / "off", fake_storage, _config(tmp_path / "off"),
                                                       github=FakeGitHub(existing_repos={GATEWAY_REPO}), sero=FakeSero())
    page = client.get("/api/admin/integrations/azure/setup", headers=headers).json()
    assert page["identity"] is None and page["checked"] is False
    assert page["identity_note"] == "Azure connects through the permission service; turn Access on first"
    r = client.post("/api/admin/integrations", json=AZURE_GROUP_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "Azure connects through the permission service, which signs in as the app registration and decides what each "
        "agent may read; turn Access on first")
    # The permission service is on and the room names only the gateway it had first.
    first = _azure_bab()
    client, headers = _access_client(tmp_path / "first", fake_storage, bab=first)
    r = client.post("/api/admin/integrations", json=AZURE_GROUP_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == admin_integrations.AZURE_NEEDS_TOOLS and "\u2014" not in r.text
    assert first.azure_probes == [] and first.integrations("x") == []
    # A permission service from before it signed in to Azure.
    older = _azure_bab()
    older.azure_minter = False
    client, headers, _ = _wiz_room(tmp_path / "old", fake_storage, older)
    page = client.get("/api/admin/integrations/azure/setup", headers=headers).json()
    assert page["identity"] is None and page["identity_note"] == admin_integrations.AZURE_NEEDS_NEWER
    r = client.post("/api/admin/integrations", json=AZURE_GROUP_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == admin_integrations.AZURE_NEEDS_NEWER
    assert older.integrations("x") == []

    # A row an earlier version saved: it lists as it was, and Azure is added again once it is removed.
    bab = _azure_bab()
    client, headers, _ = _wiz_room(tmp_path / "earlier", fake_storage, bab)
    with client.app.state.session_factory() as session:
        earlier = admin_store.put_integration(
            session, vendor="azure", name="Azure", base_access="read", credential_ref=None, actor="ops@example.com",
            spec={"address": "", "trust": "untrusted", "auth": "azure_federated", "identity": dict(AZURE_APP), "secret_keys": []})
        admin_store.set_integration_state(session, earlier.id, state=admin_store.STATE_APPLIED, detail="no secret to store")
        session.commit()
    r = client.post("/api/admin/integrations", json=AZURE_GROUP_BODY, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == (
        "Azure is connected here the way an earlier version did it; remove that connection first, then add Azure again")
    (kept,) = client.get("/api/admin/integrations", headers=headers).json()["integrations"]
    assert (kept["id"], kept["state"], kept["spec"]["auth"]) == ("azure", "applied", "azure_federated")
    assert bab.azure_probes == [] and bab.integrations("x") == []
    again = {"vendor": "azure", "name": "Azure", "base_access": "read", "auth": "azure_federated", "identity": dict(AZURE_APP)}
    r = client.post("/api/admin/integrations", json=again, headers=headers)
    assert r.status_code == 409 and r.json()["error"] == admin_integrations.AZURE_MOVED
    assert client.delete("/api/admin/integrations/azure", headers=headers).status_code == 200
    assert client.post("/api/admin/integrations", json=AZURE_GROUP_BODY, headers=headers).json()["state"] == "applied"


def test_a_connection_that_is_good_and_reaches_nothing_says_so_on_its_row(tmp_path, fake_storage):
    """Gate (authorization): the permission service's probe can pass with a warning (an
    Amplitude service account that can see no project). The connect goes through, the row
    is applied, and the warning is kept on the row for the page to show. A later connect
    that warns of nothing clears it. Any vendor's probe is heard the same way."""
    from kobo_api import admin_integrations
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    client.app.state.clients.liminal_admin = FakeLiminalAdmin()
    body = {"vendor": "amplitude", "name": "Amplitude", "base_access": "read", "auth": "amplitude_service_account",
            "identity": {"client_id": "sa-123", "region": "us"}, "secrets": {"CLIENT_SECRET": "amp-secret"}}
    bab.amplitude_projects = 0

    row = client.post("/api/admin/integrations", json=body, headers=headers).json()

    assert row["state"] == "applied", row
    assert row["spec"]["warnings"] == ["Amplitude shows this service account no projects, so agents will get empty answers."]
    assert "amp-secret" not in str(row)
    # The admin gives it projects and connects again: nothing to warn of, and the old warning goes.
    bab.amplitude_projects = 3
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied" and "warnings" not in row["spec"]
    listed = {i["id"]: i for i in client.get("/api/admin/integrations", headers=headers).json()["integrations"]}
    assert "warnings" not in listed["amplitude"]["spec"]
    # What counts as a warning: sentences, a handful at most, from any probe's answer.
    assert admin_integrations.probe_warnings({"warnings": ["  one  ", "", 7, "two"]}) == ["one", "two"]
    assert admin_integrations.probe_warnings({"ok": True}) == [] and admin_integrations.probe_warnings(None) == []
    notes = admin_integrations.ProbeNotes(bab)
    bab.amplitude_projects = 0
    notes.probe_amplitude("sa-9", "s", "us", "x")
    notes.probe_amplitude("sa-9", "s", "us", "x")
    assert len(notes.warnings) == 1 and notes.integrations("x") == bab.integrations("x")


def test_a_room_holds_one_amplitude_connection_per_data_region_each_with_a_lane_of_its_own(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): a room connects Amplitude once per data region (kobo#610). The
    first keeps the id, target and scope a room connected before this holds; the other region gets
    its own, so a grant on one opens nothing of the other. Connecting a region again replaces that
    region alone, and disconnecting one removes its target, grants, credential and lane and nothing
    of the other."""
    from kobo_api import admin_integrations, gateway_lane, room_notes
    from kobo_api.gateway_lane import ISSUER
    monkeypatch.setattr(admin_integrations, "_mcp_tools", lambda name, address, token: ACME_TOOLS)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin(grants=[
        GatewayGrant(issuer=ISSUER, persona="sage", scopes=("amplitude-eu:read", "amplitude:read"),
                     allowed_handlers=("amplitude-eu-mcp", "amplitude-mcp")),
        GatewayGrant(issuer=ISSUER, persona="wren", scopes=("amplitude-eu:read",), allowed_handlers=("amplitude-eu-mcp",)),
    ])
    client.app.state.clients.liminal_admin = admin

    def connect(name, client_id, region, secret):
        body = {"vendor": "amplitude", "name": name, "base_access": "read", "auth": "amplitude_service_account",
                "identity": {"client_id": client_id, "region": region}, "secrets": {"CLIENT_SECRET": secret}}
        return client.post("/api/admin/integrations", json=body, headers=headers).json()

    first, second = connect("Amplitude", "sa-us", "us", "us-secret"), connect("Amplitude EU", "sa-eu", "eu", "eu-secret")

    assert (first["id"], second["id"]) == ("amplitude", "amplitude-eu") and first["state"] == second["state"] == "applied"
    assert bab.credentials == {"amplitude": {"client_id": "sa-us", "client_secret": "us-secret"},
                               "amplitude-eu": {"client_id": "sa-eu", "client_secret": "eu-secret"}}
    assert {i["integration"]: i["spec"]["region"] for i in bab.integrations("x")} == {"amplitude": "us", "amplitude-eu": "eu"}
    assert {name: (t["url"], t["catalog_token_provider"], t["required_scope"]) for name, t in admin.targets.items()} == {
        "amplitude-mcp": ("https://mcp.amplitude.com/mcp", "lease:amplitude", "amplitude:read"),
        "amplitude-eu-mcp": ("https://mcp.eu.amplitude.com/mcp", "lease:amplitude-eu", "amplitude-eu:read"),
    }
    # A grant on one region earns that region's lane alone; an agent with both holds both.
    bab._grants[1] = {"id": 1, "agent": "sage", "integration": "amplitude", "permission": "amplitude_read", "state": "active"}
    bab._grants[2] = {"id": 2, "agent": "sage", "integration": "amplitude-eu", "permission": "amplitude_read", "state": "active"}
    bab._grants[3] = {"id": 3, "agent": "wren", "integration": "amplitude-eu", "permission": "amplitude_read", "state": "active"}
    lanes = _lanes()
    both, one = (gateway_lane.held_lanes(bab, name, "x", lanes=lanes) for name in ("sage", "wren"))
    assert [lane.scopes for lane in both] == [("amplitude:read",), ("amplitude-eu:read",)]
    assert [(lane.scopes, lane.handlers, lane.allow) for lane in one] == [
        (("amplitude-eu:read",), ("amplitude-eu-mcp",), ("amplitude-eu-mcp.*",))]
    assert {"amplitude:read", "amplitude-eu:read", "amplitude-us:read"} <= lanes.managed_scopes
    # The agent's notes name each connection and what its tools start with.
    book = room_notes.read_book(bab)
    assert book.where["amplitude"] == "Amplitude" and book.where["amplitude-eu"] == "Amplitude EU"
    assert book.tools == {"amplitude": "amplitude-mcp", "amplitude-eu": "amplitude-eu-mcp"}
    # Connecting a region again replaces that region's connection; its id is no MCP server's to take.
    assert connect("Amplitude EU", "sa-eu-2", "eu", "eu-secret-2")["id"] == "amplitude-eu"
    assert bab.credentials["amplitude-eu"]["client_id"] == "sa-eu-2" and bab.credentials["amplitude"]["client_id"] == "sa-us"
    taken = client.post("/api/admin/integrations", json=_mcp_server_body(name="Amplitude US"), headers=headers)
    assert taken.status_code == 409 and "kept for Amplitude" in taken.json()["error"]

    out = client.delete("/api/admin/integrations/amplitude-eu", headers=headers).json()

    assert out["access"].startswith("removed") and "sage, wren" in out["gateway"] and not out["gateway"].startswith("left:"), out
    assert list(bab.credentials) == ["amplitude"] and [i["integration"] for i in bab.integrations("x")] == ["amplitude"]
    assert list(admin.targets) == ["amplitude-mcp"] and [g["id"] for g in bab.grants("sage", "x")] == [1]
    assert admin.grants[(ISSUER, "sage")].scopes == ("amplitude:read",)
    assert admin.grants[(ISSUER, "sage")].allowed_handlers == ("amplitude-mcp",) and (ISSUER, "wren") not in admin.grants
    assert [i["id"] for i in client.get("/api/admin/integrations", headers=headers).json()["integrations"]] == ["amplitude"]


def test_disconnecting_a_leased_connection_forgets_its_credential_and_takes_its_lane_off_every_agent(
        tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, secrets): disconnecting an MCP server ends its grants and the kept token
    at the permission service, removes the gateway's target, and takes the server's scopes and
    handler off every gateway grant the room issued, so a server connected later under the same
    name inherits nobody. Whatever else an agent holds stays."""
    from kobo_api import admin_integrations
    from kobo_api.gateway_lane import ISSUER
    monkeypatch.setattr(admin_integrations, "_mcp_tools", lambda name, address, token: ACME_TOOLS)
    bab = FakeBab(integrations=[], catalogue=LEASED_CATALOGUE)
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin(grants=[
        GatewayGrant(issuer=ISSUER, persona="janus", scopes=("acme-tools:read", "datadog:read"), allowed_handlers=("acme-tools-mcp", "datadog-mcp")),
        GatewayGrant(issuer=ISSUER, persona="sage", scopes=("acme-tools:read", "acme-tools:write"), allowed_handlers=("acme-tools-mcp",)),
        GatewayGrant(issuer=ISSUER, persona="wren", scopes=("datadog:read",), allowed_handlers=("datadog-mcp",)),
    ])
    client.app.state.clients.liminal_admin = admin
    assert client.post("/api/admin/integrations", json=_mcp_server_body(base_access="write"), headers=headers).json()["state"] == "applied"

    out = client.delete("/api/admin/integrations/acme-tools", headers=headers).json()

    assert out["access"].startswith("removed") and out["secret"] == "removed", out
    assert "janus, sage" in out["gateway"] and not out["gateway"].startswith("left:"), out
    assert bab.credentials == {} and bab.integrations("x") == [] and admin.targets == {}
    assert admin.grants[(ISSUER, "janus")].scopes == ("datadog:read",)
    assert admin.grants[(ISSUER, "janus")].allowed_handlers == ("datadog-mcp",)
    assert (ISSUER, "sage") not in admin.grants and admin.grants[(ISSUER, "wren")].scopes == ("datadog:read",)
    assert client.get("/api/admin/integrations", headers=headers).json()["integrations"] == []


def test_the_okta_probe_sends_the_token_only_to_the_named_domain_and_never_follows_a_redirect(monkeypatch):
    """Gate (secrets): the connect check reads one user at the organization's own address with the
    token as Okta takes it; a redirect is an answer, not a place to send the token next, and a
    refusal never repeats the token."""
    from kobo_api import admin_integrations
    calls: list[dict] = []
    answer = {"status": 200}

    def fake_get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return httpx.Response(answer["status"], headers={"Location": "https://elsewhere.test/"})
    monkeypatch.setattr(admin_integrations.httpx, "get", fake_get)
    admin_integrations.probe_okta("Okta", "example.okta.com", "00-okta-token")
    assert calls[0]["url"] == "https://example.okta.com/api/v1/users" and calls[0]["follow_redirects"] is False
    assert calls[0]["headers"]["Authorization"] == "SSWS 00-okta-token"
    for answer["status"] in (302, 401, 403, 404):
        with pytest.raises(admin_integrations.ConnectRefused) as refused:
            admin_integrations.probe_okta("Okta", "example.okta.com", "00-okta-token")
        assert "00-okta-token" not in str(refused.value) and "nothing was connected" in str(refused.value)


def test_an_atlassian_service_account_key_is_checked_as_a_bearer_then_served_as_one(tmp_path, fake_storage, monkeypatch):
    """Gate (integrity): a service account's API key is the credential shape that belongs to no
    person; Atlassian's server takes it only as a Bearer (a user's token only as Basic). The room
    checks the key that way before it saves, stores the key alone, and the target sends it as the
    gateway's default bearer scheme, with the same per-agent session and scopes as the user shape."""
    from kobo_api import admin_integrations
    probes: list[tuple] = []
    monkeypatch.setattr(admin_integrations, "_bearer_probe", lambda name, address, token: probes.append((name, address, token)))
    bab = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    sero = client.app.state.clients.sero
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "read", "auth": "token",
            "identity": {}, "secrets": {"TOKEN": "key-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}

    # A key the server refuses is stored nowhere (the probe is per vendor: only Atlassian's server is asked).
    def refuse(name, address, token):
        raise admin_integrations.ConnectRefused(f"{name} did not accept the service account API key (HTTP 401)")
    monkeypatch.setattr(admin_integrations, "_bearer_probe", refuse)
    r = client.post("/api/admin/integrations", json=body, headers=headers)
    assert r.status_code == 409 and "service account API key" in r.json()["error"]
    assert sero.puts == [] and bab.integrations("x") == []

    monkeypatch.setattr(admin_integrations, "_bearer_probe", lambda name, address, token: probes.append((name, address, token)))
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied" and "accepted the service account API key" in row["state_detail"], row
    assert probes == [("Atlassian", "https://mcp.atlassian.com/v2/mcp", "key-1")]
    target = admin.targets["atlassian"]
    assert target["auth_method"] == "bearer" and "auth_scheme" not in target
    assert target["session"] == "per-persona" and target["required_scope"] == "atlassian:read"
    assert target["tool_scopes"]["editJiraIssue"] == "atlassian:jira-write" and target["tool_scopes"]["createJiraIssue"] == "atlassian:never"
    (put,) = [p for p in sero.puts if p[1] == "apps/kobo/integrations/atlassian"]
    assert put[2] == {"TOKEN": "key-1"}
    # A token vendor without an MCP server to ask is kept without a probe, as before.
    r = client.post("/api/admin/integrations", json={"vendor": "fastly", "name": "Fastly", "base_access": "read", "auth": "token",
                                                      "identity": {}, "secrets": {"TOKEN": "f-1"}, "address": "https://mcp.fastly.example/mcp"}, headers=headers)
    assert r.status_code in (200, 201) and len(probes) == 1


class _McpServer:
    """A fake of Atlassian's MCP server behind `httpx.post`: initialize opens a
    session; the scope probe answers with `tool_text` (a tool result's text)."""

    def __init__(self, tool_text: str | None, *, stream: bool = False):
        self.tool_text, self.stream, self.calls = tool_text, stream, []

    def __call__(self, url, *, json=None, timeout=None, headers=None):
        self.calls.append((json or {}).get("method"))
        import json as _json
        method = (json or {}).get("method")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}, headers={"Mcp-Session-Id": "s-1"})
        if method == "tools/call":
            body = {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": self.tool_text}]}}
            if self.tool_text is None:
                body = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "unknown tool"}}
            if self.stream:
                return httpx.Response(200, text="event: message\ndata: " + _json.dumps(body) + "\n\n",
                                      headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json=body)
        return httpx.Response(202)


def test_the_atlassian_probe_refuses_a_token_the_mcp_server_takes_but_cannot_use(monkeypatch):
    """Gate (integrity): Atlassian's server opens a session for any valid API token and only
    refuses the first tool call when the token lacks the scopes it reads (a classic token, or
    one made under the Jira app). The room's probe makes that call, so the sheet refuses with
    a sentence about where the token is made instead of the agent failing later in chat."""
    import httpx as _httpx

    from kobo_api import admin_integrations

    refused = _McpServer('{"error":true,"message":"Unable to resolve user scopes from the user-context token for '
                         '\\"getAccessibleAtlassianResources\\". The session token is missing the scope claim required to authorize this operation.","statusCode":401}')
    monkeypatch.setattr(admin_integrations.httpx, "post", refused)
    with pytest.raises(admin_integrations.ConnectRefused, match="none of the scopes its MCP server reads"):
        admin_integrations.probe_bearer_mcp("Atlassian", "https://mcp.example/v2", "key-1")
    assert refused.calls == ["initialize", "notifications/initialized", "tools/call"]

    # A token with scopes answers with data (here over an event stream): the probe passes.
    good = _McpServer('{"data":{"resources":[{"cloudId":"c-1","url":"https://acme.atlassian.net"}]}}', stream=True)
    monkeypatch.setattr(admin_integrations.httpx, "post", good)
    admin_integrations.probe_basic_mcp("Atlassian", "https://mcp.example/v2", "bot@example.com", "tok-1")
    # A server without that tool is not a refusal either.
    monkeypatch.setattr(admin_integrations.httpx, "post", _McpServer(None))
    admin_integrations.probe_bearer_mcp("Atlassian", "https://mcp.example/v2", "key-1")
    # The door itself still refuses first.
    def shut(url, **kwargs):
        return _httpx.Response(401, json={"error": "invalid_token"})
    monkeypatch.setattr(admin_integrations.httpx, "post", shut)
    with pytest.raises(admin_integrations.ConnectRefused, match="did not accept the service account API key"):
        admin_integrations.probe_bearer_mcp("Atlassian", "https://mcp.example/v2", "key-1")


def test_the_lane_sync_retires_the_token_broker_github_entries_an_old_bundle_still_lists(tmp_path, fake_storage):
    """Gate (integrity): the room's GitHub token broker is gone (kobo#365) and its Jira read lane
    retired (2026-11-04); an agent whose bundle still allows their tools by name (github.search_prs,
    github.open_pr, jira.get_issue) is offered dead tools. The next lane sync withdraws them under
    the retired prefixes, and says so."""
    import yaml as _yaml

    bab = FakeBab(integrations=[{"integration": "datadog", "vendor": "datadog", "ceiling": ["datadog_monitors_read"],
                                 "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"}])
    bare = ("name: ledger\ncard: agent-card.json\npersona: persona.md\n"
            "transports:\n  - {kind: a2a, host: 0.0.0.0, port: 8080}\n"
            "tools: {provider: colleagues, liminal: {url: http://liminal.test, token_env: CABAL_COLLEAGUE_TOKEN, exchange_url: http://cabal.test}, "
            "allow: [colleagues.list_colleagues, github.search_prs, github.open_pr, jira.get_issue]}\nmemory: {personal: techne, home: /techne}\n")
    github = FakeGitHub(existing_repos={"example-org/agent-ledger"}, extra_clone_files={"bundle/agent.yaml": bare}, track_pushed_content=True)
    c, h = _room(tmp_path, fake_storage, bab=bab, github=github)
    c.app.state.clients.liminal_admin = FakeLiminalAdmin([GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("x:read",), allowed_handlers=("scratchpad",))])
    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "datadog", "permissions": ["datadog_monitors_read"], "note": "monitors"}).json()["id"]
    out = c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"}).json()["results"]
    assert out[0]["status"] == "approved"
    pushed = _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))
    # The broker entries and the retired jira lane's entry go; the rest stays.
    assert pushed["tools"]["allow"] == ["colleagues.list_colleagues", "datadog-mcp.*", "datadog.*"], pushed["tools"]
    assert github.pushes[-1][1] == "kobo: allow the datadog tools; withdraw the github, jira tools"


def test_removing_an_integration_twice_is_not_a_refusal(tmp_path, fake_storage):
    """Gate (integrity): a second Remove while the first is still opening the gateway's pull
    request finds nothing on either side; that is "already removed", not an error."""
    client, headers = _access_client(tmp_path, fake_storage, bab=FakeBab(integrations=[]))
    response = client.delete("/api/admin/integrations/datadog", headers=headers)
    assert response.status_code == 200 and response.json()["access"] == "already removed", response.text


def test_the_gateway_lane_follows_the_datadog_permission(tmp_path, fake_storage):
    """Gate (authorization): approving an agent's first Datadog permission opens its lane on the
    gateway (scope `datadog:read`, handlers `datadog` and `datadog-mcp`) beside what its grant
    already held; revoking the last one closes it and leaves the rest alone (kobo#327)."""
    import yaml as _yaml

    bab = FakeBab(integrations=[{"integration": "datadog", "vendor": "datadog", "ceiling": ["datadog_monitors_read"],
                                 "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"}])
    bare = ("name: ledger\ncard: agent-card.json\npersona: persona.md\n"
            "transports:\n  - {kind: a2a, host: 0.0.0.0, port: 8080}\n"
            "tools: {provider: colleagues, liminal: {url: http://liminal.test, token_env: CABAL_COLLEAGUE_TOKEN, exchange_url: http://cabal.test}, "
            "allow: [colleagues.list_colleagues]}\nmemory: {personal: techne, home: /techne}\n")
    github = FakeGitHub(existing_repos={"example-org/agent-ledger"}, extra_clone_files={"bundle/agent.yaml": bare}, track_pushed_content=True)
    c, h = _room(tmp_path, fake_storage, bab=bab, github=github)
    admin = FakeLiminalAdmin([GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("x:read",), allowed_handlers=("scratchpad",))])
    c.app.state.clients.liminal_admin = admin
    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "datadog", "permissions": ["datadog_monitors_read"], "note": "monitors"}).json()["id"]

    out = c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"}).json()["results"]

    assert out[0]["status"] == "approved"
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read", "datadog:read"}
    assert set(lane.allowed_handlers) == {"scratchpad", "datadog", "datadog-mcp"}
    # The approve also opens the bundle: the runtime offers a gateway tool only when the
    # allow list matches it, so the vendor's patterns are pushed once (one restart).
    pushed = _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))
    assert pushed["tools"]["allow"] == ["colleagues.list_colleagues", "datadog-mcp.*", "datadog.*"], pushed["tools"]
    assert github.pushes[-1][1] == "kobo: allow the datadog tools"
    (grant,) = bab.grants("ledger", "x")
    assert c.delete(f"/api/agents/ledger/access/grants/{grant['id']}", headers=h).status_code == 200
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read"} and set(lane.allowed_handlers) == {"scratchpad"}
    assert c.post("/api/admin/access/sync", headers=h).json()["gateway_lanes"] == {"set": 0, "unchanged": 1, "failed": 0}
    # A bundle that already admits the vendor's tools is left alone on a later approve.
    already = bare.replace("allow: [colleagues.list_colleagues]", "allow: [colleagues.list_colleagues, datadog.*, datadog-mcp.*]")
    github3 = FakeGitHub(existing_repos={"example-org/agent-ledger"}, extra_clone_files={"bundle/agent.yaml": already}, track_pushed_content=True)
    bab3 = FakeBab(integrations=[{"integration": "datadog", "vendor": "datadog", "ceiling": ["datadog_monitors_read"],
                                  "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"}])
    c3, h3 = _room(tmp_path / "three", fake_storage, bab=bab3, github=github3)
    c3.app.state.clients.liminal_admin = FakeLiminalAdmin([])
    rid3 = c3.post("/api/agents/ledger/access/requests", headers=h3,
                   json={"integration": "datadog", "permissions": ["datadog_monitors_read"], "note": "monitors"}).json()["id"]
    c3.post("/api/admin/access/decide", headers=h3, json={"ids": [rid3], "verdict": "approve"})
    assert github3.push_count == 0


# --- from test_composer.py ---


_RUNTIME_IMAGE = "registry.example/agents/daedalus-runtime:latest"


def _make_spec(
    skills: list[StagedSkill] | None = None,
    *,
    name: str = "sam",
    team: str = "shared",
    group: str | None = None,
    purpose_tags: list[str] | None = None,
    capability: str | None = None,
    colleagues: list[dict] | None = None,
    cabal_url: str | None = None,
    memory_replica_bucket: str = "",
    liminal_url: str = "",
    archetype: str | None = None,
) -> BundleSpec:
    return BundleSpec(
        name=name,
        persona_body=f"You are {name}, a helpful assistant.\n",
        model_id="vertex_ai/claude-sonnet-4-5",
        skills=skills or [],
        runtime_image=_RUNTIME_IMAGE,
        vertex_project="example-model-project",
        vertex_location="us-east5",
        team=team,
        group=group,
        purpose_tags=purpose_tags if purpose_tags is not None else [],
        capability=capability,
        colleagues=colleagues if colleagues is not None else [],
        cabal_url=cabal_url,
        memory_replica_bucket=memory_replica_bucket,
        liminal_url=liminal_url,
        archetype=archetype,
    )


def test_team_guide_archetype_composes_no_github_and_no_liminal(tmp_path):
    """Gate (authorization): Team guide archetype composes no github and no liminal."""
    dest = tmp_path / "out"

    compose(
        _make_spec(
            name="atlas",
            cabal_url="http://cabal.example.com",
            liminal_url="http://liminal.example.com",
            archetype="team_guide",
        ),
        dest,
    )

    text = (dest / "bundle" / "agent.yaml").read_text()
    data = yaml.safe_load(text)
    tools = data["tools"]
    # The kiosk's tools block carries exactly the colleagues trio -- no
    # sidecar key can ride in, structurally, because the compose-time gate
    # returns before either sidecar arm runs (memory lives as its own
    # sibling stanza on `data`, not inside `tools`).
    assert set(tools) == {"provider", "allow", "colleagues"}
    # Colleagues survive untouched -- the guide still talks.
    assert tools["provider"] == "colleagues"
    # It never acts, in Slack either: no Slack tools (issue #484).
    assert "slack.*" not in tools["allow"]
    assert tools["colleagues"]["url"] == "http://cabal.example.com"
    # No action surface at all: no sidecar blocks, no github allow entries.
    assert "github" not in tools
    assert "liminal" not in tools
    assert not any(t.startswith("github.") for t in tools["allow"])
    assert tools["allow"] == [
        "colleagues.list_colleagues",
        "colleagues.ask_colleague",
        "colleagues.remember",
    ]
    # Not merely absent from the parsed mapping: absent from the bytes.
    assert "github" not in text
    assert "liminal" not in text
    # Memory is untouched by the suppression.
    assert data["memory"]["personal"] == "techne"


# ---- GitHub through the permission service (kobo#338) ----------------------------

GITHUB_APP_BODY = {"vendor": "github", "name": "GitHub", "base_access": "read", "auth": "github_app",
                   "identity": {}, "secrets": {}}
GITHUB_LEVELS = ["github_pulls_review", "github_pulls_write", "github_repos_read"]
PEM = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"


def _room_store(client):
    """The room's own Secret store (kobo#377), over the test client's kubectl."""
    from kobo_api.room_services import RoomServices
    store = RoomServices(client.app.state.clients.kubectl, "kobo", client.app.state.config)
    client.app.state.clients.room_services = store
    return store


def _room_github_app(client, app_id="4487276", installation_id="151256501"):
    """The app the room already holds (the deployment config's, or a row being replaced)."""
    store = _room_store(client)
    store.put("github", {"app_id": app_id, "installation_id": installation_id, "private_key": PEM}, actor="ops@example.com")


def test_a_github_connect_uses_the_rooms_app_writes_the_secret_and_puts_the_github_mcp_target_live(tmp_path, fake_storage):
    """Wire shape (kobo#338, GitHub on the Datadog template; kobo#365): a connect with the app
    fields blank takes the room's own GitHub App, writes the permission service's `bab-github`
    Secret, probes the installation, connects the integration in the service with EVERY github
    permission as its ceiling (the levels are each agent's to ask), and PUTs two targets through
    the admin plane with no pull request: `github-mcp` (service-token, read-only on every request,
    `github:read`) and `github-mcp-write` (no read-only header, `github:review`, the creating
    tools behind `github:write`, merge and delete behind a scope no lane grants). An older
    `repositories` field pasted at connect time is dropped: the set is per agent now. Remove
    takes all of it back, both targets included."""
    from kobo_api.admin_integrations import github_target_spec, github_write_target_spec
    from kobo_api.models import AdminIntegration
    admin = FakeLiminalAdmin()
    github = FakeGitHub(existing_repos={GATEWAY_REPO}, extra_clone_files={"registry.toml": REGISTRY}, track_pushed_content=True)
    bab = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path, fake_storage, github=github, bab=bab)
    client.app.state.clients.liminal_admin = admin
    _room_github_app(client)
    kubectl = client.app.state.clients.kubectl
    r = client.post("/api/admin/integrations", json={**GITHUB_APP_BODY, "identity": {"repositories": "infra, web"}}, headers=headers)
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["state"] == "applied" and "live on the gateway" in row["state_detail"], row
    assert "GitHub agreed" in row["state_detail"] and "3 repositories" in row["state_detail"]
    assert "picks its repositories on its Access tab" in row["state_detail"]
    assert row["spec"]["identity"] == {"app_id": "4487276", "installation_id": "151256501", "source": "room", "account": "acme"}
    assert row["spec"]["gateway"] == "live" and "pull_request" not in row["spec"] and row["spec"]["secret_keys"] == []
    # The connection's credential is the room's own Secret (kobo#377): the room's pull requests read it there.
    assert row["credential_ref"] == "secret:kobo/kobo-room-github-app"
    assert kubectl.secrets[("kobo", "kobo-room-github-app")]["private_key"] == PEM
    assert github.open_pr_calls == []
    # The Secret the minter reads, the probe it answered, the integration it holds.
    assert kubectl.secrets[("bab", "bab-github")] == {"GITHUB_APP_ID": "4487276", "GITHUB_APP_INSTALLATION_ID": "151256501",
                                                      "GITHUB_APP_PRIVATE_KEY": PEM}
    assert bab.github_probes == ["151256501"]
    held = next(i for i in bab._integrations if i["integration"] == row["id"])
    assert held["vendor"] == "github" and held["ceiling"] == GITHUB_LEVELS and held["spec"]["account"] == "acme"
    assert "repositories" not in held["spec"]
    # The targets, exactly as the spec builders say, and never the key.
    model = AdminIntegration(id=row["id"], vendor="github", name="GitHub", base_access="read",
                             created_by="ops@example.com", spec=row["spec"])
    assert set(admin.targets) == {"github-mcp", "github-mcp-write"}
    target = admin.targets["github-mcp"]
    assert target == github_target_spec(model)
    assert target["auth_method"] == "service-token" and target["credential_key"] == "GITHUB_TOKEN"
    assert target["required_scope"] == "github:read" and target["headers"] == {"X-MCP-Readonly": "true"}
    assert target["catalog_token_provider"] == "github-app" and "catalog_headers_env" not in target
    assert target["url"] == "https://api.githubcopilot.com/mcp" and "abc" not in str(admin.targets)
    write = admin.targets["github-mcp-write"]
    assert write == github_write_target_spec(model)
    assert write["required_scope"] == "github:review" and "headers" not in write
    assert {k: v for k, v in write.items() if k not in ("required_scope", "tool_scopes")} == \
        {k: v for k, v in target.items() if k not in ("required_scope", "headers")}
    assert write["tool_scopes"]["create_branch"] == "github:write" and write["tool_scopes"]["push_files"] == "github:write"
    assert write["tool_scopes"]["merge_pull_request"] == "github:never" and write["tool_scopes"]["delete_file"] == "github:never"
    # The prose-carrying tools are closed on the vendor's server: the agent makes comments,
    # reviews and new pull requests through the gateway's signing `github-write` handler.
    assert write["tool_scopes"]["create_pull_request"] == "github:never"
    assert write["tool_scopes"]["add_issue_comment"] == "github:never"
    assert write["tool_scopes"]["pull_request_review_write"] == "github:never"
    out = client.delete(f"/api/admin/integrations/{row['id']}", headers=headers).json()
    assert out["gateway"] == "removed from the gateway" and admin.targets == {}
    assert out["secret"] == "removed" and ("bab", "bab-github") not in kubectl.secrets
    assert ("kobo", "kobo-room-github-app") not in kubectl.secrets
    assert github.open_pr_calls == []


def test_a_github_connect_refuses_without_an_app_or_with_half_of_one_or_a_refused_installation(tmp_path, fake_storage):
    """Gate (authorization): no room app and nothing pasted is a refusal that says where to go;
    half an app is a refusal; an installation GitHub turns down takes the Secret back."""
    admin = FakeLiminalAdmin()
    bab = FakeBab(integrations=[])
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    client.app.state.clients.liminal_admin = admin
    _room_store(client)
    kubectl = client.app.state.clients.kubectl
    r = client.post("/api/admin/integrations", json=GITHUB_APP_BODY, headers=headers)
    assert r.status_code == 409 and "paste the app id" in r.json()["error"]
    half = {**GITHUB_APP_BODY, "identity": {"app_id": "1", "installation_id": "2"}}
    r = client.post("/api/admin/integrations", json=half, headers=headers)
    assert r.status_code == 409 and "together" in r.json()["error"]
    letters = {**GITHUB_APP_BODY, "identity": {"app_id": "one", "installation_id": "2"}, "secrets": {"PRIVATE_KEY": PEM}}
    r = client.post("/api/admin/integrations", json=letters, headers=headers)
    assert r.status_code == 409 and "numbers" in r.json()["error"]
    pasted = {**GITHUB_APP_BODY, "identity": {"app_id": "1", "installation_id": "2999"}, "secrets": {"PRIVATE_KEY": PEM}}
    r = client.post("/api/admin/integrations", json=pasted, headers=headers)
    assert r.status_code == 409 and "connect again" in r.json()["error"], r.text
    assert ("bab", "bab-github") not in kubectl.secrets and ("bab", "bab-github") in {(ns, n) for ns, n, _ in kubectl.secrets_applied}
    # The room's own copy is taken back with it: a refused app connects nothing anywhere.
    assert ("kobo", "kobo-room-github-app") not in kubectl.secrets
    assert admin.targets == {} and bab._integrations == []


def test_a_github_grant_opens_the_lane_its_level_names():
    """Gate (authorization, kobo#365): GitHub's lane is per permission. Read opens the read-only
    target; Review pull requests opens the write target; Open pull requests adds the scope the
    creating tools want. The gateway's `github` handler is in no lane and is withdrawn."""
    lanes = _lanes()
    read, review, write = (lanes.lane_for("github", p) for p in ("github_repos_read", "github_pulls_review", "github_pulls_write"))
    assert (read.scopes, read.handlers, read.allow) == (("github:read",), ("github-mcp",), ("github-mcp.*",))
    # Review and Open pull requests open the vendor's write target AND the gateway's signing
    # `github-write` handler (comments, reviews and new pull requests carry the agent's name).
    assert (review.scopes, review.handlers, review.allow) == (
        ("github:review",), ("github-mcp-write", "github-write"), ("github-mcp-write.*", "github-write.*"))
    assert (write.scopes, write.handlers, write.allow) == (
        ("github:review", "github:write"), ("github-mcp-write", "github-write"), ("github-mcp-write.*", "github-write.*"))
    assert lanes.lane_for("github", "unknown") is None
    assert "github" in lanes.managed_handlers and not any("github" in lane.handlers for lane in (read, review, write))


# ---- GitHub per agent: a repository set, then a level (kobo#365) -----------------

GITHUB_CONNECTION = {"integration": "github", "vendor": "github", "kind": "connection", "name": "GitHub",
                     "ceiling": GITHUB_LEVELS, "spec": {"installation_id": "151256501", "name": "GitHub"},
                     "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"}
_BARE_AGENT_YAML = ("name: ledger\ncard: agent-card.json\npersona: persona.md\n"
                    "transports:\n  - {kind: a2a, host: 0.0.0.0, port: 8080}\n"
                    "tools: {provider: colleagues, liminal: {url: http://liminal.test, token_env: CABAL_COLLEAGUE_TOKEN, "
                    "exchange_url: http://cabal.test}, allow: [colleagues.list_colleagues, github.*]}\n"
                    "memory: {personal: techne, home: /techne}\n")


def _github_room(tmp_path, fake_storage, *, connected=True):
    bab = FakeBab(integrations=[dict(GITHUB_CONNECTION)] if connected else [])
    github = FakeGitHub(existing_repos={"example-org/agent-ledger", "acme/infra", "acme/web"},
                        extra_clone_files={"bundle/agent.yaml": _BARE_AGENT_YAML}, track_pushed_content=True)
    c, h = _room(tmp_path, fake_storage, bab=bab, github=github)
    admin = FakeLiminalAdmin([GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("x:read",),
                                           allowed_handlers=("scratchpad", "github"))])
    c.app.state.clients.liminal_admin = admin
    return c, h, bab, github, admin


def test_an_assistant_reads_an_agents_access_picks_its_repositories_and_asks(tmp_path, fake_storage):
    """Wire shape (the room's MCP tools): the Access tab from chat. The read
    carries what the agent holds, what waits, what it can ask for, and its
    repository set, with a search over the room's repositories in place of
    the whole list. The pick and the ask go through the page's own routes, so
    the request waits for a reviewer exactly as one made on the page does.
    A refusal says what the route said, for an agent the caller can see: one
    the caller cannot see is "agent not found"."""
    on = MCPConfig(
        allow_without_iap=True, oauth_client_id="cid", workspace_domain="example.com",
        issuer_base_url="https://room.example.com",
    )
    c, _, bab, _, _ = _github_room(tmp_path, fake_storage)
    c.app.state.config = c.app.state.config.model_copy(update={"mcp": on})
    mcp = build_mcp_server(c.app)
    ops = _ctx_for("ops@example.com")

    page = _call_tool(mcp, "kobo_get_agent_access", ops, agent="ledger", repository_search="ACME")
    assert (page["grants"], page["pending"], page["can_request"]) == ([], [], True)
    assert "github" in {v["id"] for v in page["vendors"]}
    assert page["github"] == {"available": True, "selected": [], "every_repository": False, "waiting": None, "total": 3, "note": None,
                              "matches": ["acme/infra", "acme/web"]}

    saved = _call_tool(mcp, "kobo_set_agent_repositories", ops, agent="ledger", repositories=["acme/web"])
    assert saved == {"agent": "ledger", "repositories": ["acme/web"], "every_repository": False, "changed": True,
                     "waiting": None}
    asked = _call_tool(mcp, "kobo_request_access", ops, agent="ledger", integration="github-ledger",
                       permissions=["github_repos_read"], note="reads the web app's code")
    after = _call_tool(mcp, "kobo_get_agent_access", ops, agent="ledger")
    assert [p["id"] for p in after["pending"]] == [asked["requested"]["id"]] and after["grants"] == []
    assert after["github"]["selected"] == ["acme/web"] and "matches" not in after["github"]
    assert bab.grants("ledger", "x") == []  # asking grants nothing

    with pytest.raises(ToolError, match="acme/nope"):
        _call_tool(mcp, "kobo_set_agent_repositories", ops, agent="ledger", repositories=["acme/nope"])
    with pytest.raises(ToolError, match="agent not found"):
        _call_tool(mcp, "kobo_get_agent_access", ops, agent="ghost")
    # Somebody who can see the agent and does not own it is told whose it is to change.
    with pytest.raises(ToolError, match="Only this agent's owner or a room operator can change it"):
        _call_tool(mcp, "kobo_request_access", _ctx_for("stranger@example.com"), agent="ledger",
                   integration="github-ledger", permissions=["github_repos_read"])

    off, _ = _room(tmp_path / "off", fake_storage, bab=None, mcp=on)
    with pytest.raises(ToolError, match="access is off for this room"):
        _call_tool(build_mcp_server(off.app), "kobo_get_agent_access", ops, agent="ledger")


def test_the_access_tab_shows_github_as_the_agents_own_repository_set(tmp_path, fake_storage):
    """Gate (authorization) and wire shape (kobo#365): with no set picked, GitHub shows as the
    connection with an empty set; the owner lists the installation's repositories and picks
    some; the room writes the child `<connection>-<agent>` under the connection with every
    level in its ceiling, and from then on the Access tab shows the child, never the
    connection and never another agent's child. Strays, an empty set and a room without
    GitHub are refused; the room-wide picker still shows the connection alone. The listing
    comes from the room's warm index (kobo#368): one cold read fills it, the save never walks
    GitHub again, the payload carries `total`, and a room whose index holds a listing never
    asks the client at all."""
    c, h, bab, github, _ = _github_room(tmp_path, fake_storage)
    page = c.get("/api/agents/ledger/access", headers=h).json()
    gh = next(v for v in page["vendors"] if v["id"] == "github")
    assert gh["connected"] is True  # a parentless connection exists (kobo#371)
    # With no set picked the Read access switch cannot be turned on, and says what comes first.
    switch = gh["accounts"][0].pop("read_access")
    assert (switch["state"], switch["asks"], switch["why_not"]) == ("off", [], "Pick this agent's repositories first.")
    assert [r["name"] for r in gh["accounts"][0].pop("write")] == ["github_pulls_review", "github_pulls_write"]
    assert gh["accounts"][0].pop("other") == []  # GitHub has no read level: its one read permission is the switch
    assert gh["accounts"] == [{"id": "github", "name": "GitHub", "connected": True, "ceiling": GITHUB_LEVELS, "organization": None,
                               "account_id": None, "repositories": [], "has_repo_set": False, "all_repositories": False,
                               # Every connection says how write is asked for there (a service that does
                               # not say and still offers whole write permissions: on the tab), and that it
                               # is not one choice of three, since GitHub offers two write permissions.
                               "write_by": "choice", "read_write": None,
                               # Every connection says the changes it carries, here none.
                               "approved_changes": [], "pending_changes": []}]
    assert {p["name"]: p["label"] for g in gh["groups"] for p in g["permissions"]} == {
        "github_repos_read": "Read", "github_pulls_review": "Review pull requests", "github_pulls_write": "Open pull requests"}
    assert all("label" in p for v in page["vendors"] for g in v["groups"] for p in g["permissions"])

    listing = c.get("/api/agents/ledger/github/repositories", headers=h).json()
    assert listing["available"] is True and listing["selected"] == [] and listing["note"] is None
    assert [r["full_name"] for r in listing["repositories"]] == ["acme/infra", "acme/web", "example-org/agent-ledger"]
    assert listing["total"] == 3
    assert set(listing["repositories"][0]) == {"full_name", "private", "default_branch"}
    assert github.calls.count("list_installation_repos") == 1

    r = c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/web", "acme/infra"]})
    assert r.status_code == 200, r.text
    assert r.json() == {"integration": "github-ledger", "repositories": ["acme/infra", "acme/web"], "all": False, "changed": True}
    child = next(i for i in bab.integrations("x") if i["integration"] == "github-ledger")
    assert child["parent"] == "github" and child["vendor"] == "github" and child["ceiling"] == GITHUB_LEVELS
    assert child["spec"] == {"repositories": ["acme/infra", "acme/web"], "name": "GitHub for ledger", "installation_id": "151256501"}
    assert c.get("/api/agents/ledger/github/repositories", headers=h).json()["selected"] == ["acme/infra", "acme/web"]
    page = c.get("/api/agents/ledger/access", headers=h).json()
    gh = next(v for v in page["vendors"] if v["id"] == "github")
    # With the set saved, the switch asks for Read on it.
    switch = gh["accounts"][0].pop("read_access")
    assert (switch["state"], switch["asks"], switch["why_not"]) == ("off", ["github_repos_read"], None)
    assert len(gh["accounts"][0].pop("write")) == 2 and gh["accounts"][0].pop("other") == []
    assert gh["accounts"] == [{"id": "github-ledger", "name": "GitHub", "connected": True, "ceiling": GITHUB_LEVELS,
                               "organization": None, "account_id": None, "repositories": ["acme/infra", "acme/web"],
                               "has_repo_set": True, "all_repositories": False,
                               "write_by": "choice", "read_write": None,
                               "approved_changes": [], "pending_changes": []}]
    # Another agent's child is nobody else's business; the room-wide picker shows the connection.
    bab.put_integration("github-other", "github", {"repositories": ["acme/web"], "name": "GitHub for other"}, GITHUB_LEVELS, "x",
                        parent="github")
    gh = next(v for v in c.get("/api/agents/ledger/access", headers=h).json()["vendors"] if v["id"] == "github")
    assert [a["id"] for a in gh["accounts"]] == ["github-ledger"]
    gh = next(v for v in c.get("/api/access/picker", headers=h).json()["vendors"] if v["id"] == "github")
    assert [a["id"] for a in gh["accounts"]] == ["github"]

    same = c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/infra", "acme/web"]})
    assert same.json()["changed"] is False
    # Three reads and two saves so far, one walk of GitHub: the rest came out of the warm listing.
    assert github.calls.count("list_installation_repos") == 1

    class WarmIndex:
        def listing(self, now=None):
            return [InstallationRepo(full_name="acme/warm", archived=False, private=True, default_branch="main", pushed_at="")]

    c.app.state.repo_index = WarmIndex()
    warm = c.get("/api/agents/ledger/github/repositories", headers=h).json()
    assert [r["full_name"] for r in warm["repositories"]] == ["acme/warm"] and warm["total"] == 1
    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/warm"]}).status_code == 200
    assert github.calls.count("list_installation_repos") == 1
    c.app.state.repo_index = RepoIndex(github)
    stray = c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/infra", "acme/nope"]})
    assert stray.status_code == 422 and stray.json()["strays"] == ["acme/nope"] and "acme/nope" in stray.json()["error"]
    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": []}).status_code == 422
    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["not-a-repo"]}).status_code == 422

    c2, h2, _, _, _ = _github_room(tmp_path / "none", fake_storage, connected=False)
    assert c2.put("/api/agents/ledger/github/repositories", headers=h2, json={"repositories": ["acme/infra"]}).status_code == 404
    off = c2.get("/api/agents/ledger/github/repositories", headers=h2).json()
    assert off["available"] is False and off["repositories"] == [] and "Admin > Integrations" in off["note"]


def test_a_repository_added_to_a_set_the_agent_holds_a_level_on_waits_for_a_reviewer(tmp_path, fake_storage):
    """Gate (authorization, bab 0.4.22): an owner who is no reviewer picks any repository the
    installation carries. Before the agent holds a level the pick lands. Once it does, what
    the pick removes lands and what it adds waits: the save answers 202 with the set in force
    and `waiting`, the picker's listing and the Access tab's waiting rows carry it, and the
    Review pane shows the request with what it would add beside the set as it stands.
    Approving applies it to the set and follows no gateway lane (no permission changed);
    saving the set without the addition withdraws what waited."""
    c, h, bab, _, admin = _github_room(tmp_path, fake_storage)
    bab.reviewers = {"sec@example.com"}  # the signed-in owner is on neither team

    def decide(rid):  # a reviewer's turn: the same sign-in, on the team for the one call
        bab.reviewers.add("ops@example.com")
        try:
            return c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"})
        finally:
            bab.reviewers.discard("ops@example.com")

    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/infra"]}).status_code == 200
    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "github-ledger", "permissions": ["github_repos_read"], "note": "read"}).json()["id"]
    assert decide(rid).status_code == 200
    lanes = len(admin.writes)

    r = c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/web", "acme/infra"]})
    assert r.status_code == 202, r.text
    waiting = {"id": rid + 1, "added": ["acme/web"], "removed": [], "all": False, "requested_by": "ops@example.com",
               "created_at": "2026-10-29T12:00:00"}
    assert r.json() == {"integration": "github-ledger", "repositories": ["acme/infra"], "all": False, "changed": False,
                        "waiting": waiting}
    listing = c.get("/api/agents/ledger/github/repositories", headers=h).json()
    assert listing["selected"] == ["acme/infra"] and listing["waiting"] == waiting
    row = next(p for p in c.get("/api/agents/ledger/access", headers=h).json()["pending"] if p["kind"] == "repositories")
    assert row["proposal"] == {"added": ["acme/web"], "removed": []} and row["permissions"] == ["github_repos_read"]
    review = next(p for p in c.get("/api/admin/access/requests", headers=h).json()["requests"] if p["id"] == rid + 1)
    assert review["proposal"]["added"] == ["acme/web"] and review["repositories"] == ["acme/infra"]
    assert review["owner"] == "ops@example.com"

    out = decide(rid + 1).json()["results"]
    assert out[0]["status"] == "approved" and out[0]["outcome"] == {"acme/web": "added"}
    listing = c.get("/api/agents/ledger/github/repositories", headers=h).json()
    assert listing["selected"] == ["acme/infra", "acme/web"] and listing["waiting"] is None
    assert len(admin.writes) == lanes  # the set changed, not what the agent holds
    trail = c.get("/api/admin/audit", headers=h, params={"q": "acme/web"}).json()
    summaries = [e["summary"] for e in trail["rows"]]
    assert "Approved adding acme/web for ledger on github-ledger" in summaries
    assert any(s.endswith("asked to add acme/web to ledger's repositories on GitHub; pending review") for s in summaries)

    # A pick that drops one and adds another: the drop lands now, the addition waits.
    r = c.put("/api/agents/ledger/github/repositories", headers=h,
              json={"repositories": ["acme/web", "example-org/agent-ledger"]})
    assert r.status_code == 202 and r.json()["repositories"] == ["acme/web"] and r.json()["changed"] is True
    assert r.json()["waiting"]["added"] == ["example-org/agent-ledger"]
    # Saving the set without the addition withdraws it.
    r = c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/web"]})
    assert r.status_code == 200 and r.json() == {"integration": "github-ledger", "repositories": ["acme/web"], "all": False, "changed": False}
    assert c.get("/api/agents/ledger/github/repositories", headers=h).json()["waiting"] is None
    assert [p["status"] for p in bab.requests("all", "ledger", "x") if p["kind"] == "repositories"] == ["approved", "withdrawn"]


def test_every_repository_is_read_alone_and_widening_a_held_set_to_it_waits_for_a_reviewer(tmp_path, fake_storage):
    """Gate (authorization, bab 0.4.26): one box gives an agent Read on every repository the room's
    GitHub app can see. The set is written as every repository, never as a list, and the picker
    and the Access tab say so. It is for Read alone: a level beyond Read is refused on it. Once
    the agent holds Read on a named set, every repository widens it, so it waits for a reviewer;
    a set that holds more than Read cannot become it."""
    c, h, bab, _, _ = _github_room(tmp_path, fake_storage)
    bab.reviewers = {"sec@example.com"}  # the signed-in owner is on neither team

    r = c.put("/api/agents/ledger/github/repositories", headers=h, json={"all": True})
    assert r.status_code == 200, r.text
    assert r.json() == {"integration": "github-ledger", "repositories": [], "all": True, "changed": True}
    assert bab.integrations("x")[-1]["spec"]["all_repositories"] is True
    assert c.get("/api/agents/ledger/github/repositories", headers=h).json()["all"] is True
    github = next(v for v in c.get("/api/agents/ledger/access", headers=h).json()["vendors"] if v["id"] == "github")
    assert github["accounts"][0]["all_repositories"] is True and github["accounts"][0]["has_repo_set"] is True
    review = c.post("/api/agents/ledger/access/requests", headers=h,
                    json={"integration": "github-ledger", "permissions": ["github_pulls_review"], "note": "review"})
    assert review.status_code >= 400 and "Read alone" in review.json()["error"]
    for bad in ({"all": True, "repositories": ["acme/web"]}, {"repositories": []}):
        assert c.put("/api/agents/ledger/github/repositories", headers=h, json=bad).status_code == 422

    # Back to a named set, Read held on it: every repository now waits for a reviewer.
    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/infra"]}).status_code == 200
    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "github-ledger", "permissions": ["github_repos_read"], "note": "read"}).json()["id"]
    bab.reviewers.add("ops@example.com")
    assert c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"}).status_code == 200
    bab.reviewers.discard("ops@example.com")
    r = c.put("/api/agents/ledger/github/repositories", headers=h, json={"all": True})
    assert r.status_code == 202 and r.json()["repositories"] == ["acme/infra"] and r.json()["all"] is False
    assert r.json()["waiting"]["all"] is True
    trail = [e["summary"] for e in c.get("/api/admin/audit", headers=h).json()["rows"]]
    assert any(t.endswith("asked to give ledger every repository on GitHub, for Read alone; pending review") for t in trail)


def test_the_gateway_lane_follows_each_github_level_and_withdraws_what_is_revoked(tmp_path, fake_storage):
    """Gate (authorization, kobo#365): Read approved opens the read-only target's lane and the
    bundle admits `github-mcp.*`; Open pull requests approved adds the write target's lane with
    `github:review` and `github:write`; revoking Read takes the read lane and its allow pattern
    back while the write lane stays. The retired `github` handler and `github.*` pattern are
    withdrawn on the first follow, whatever the agent held before."""
    import yaml as _yaml

    c, h, bab, github, admin = _github_room(tmp_path, fake_storage)
    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/infra"]}).status_code == 200
    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "github-ledger", "permissions": ["github_repos_read"], "note": "read"}).json()["id"]
    out = c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"}).json()["results"]
    assert out[0]["status"] == "approved" and out[0]["repositories"] == ["acme/infra"]
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read", "github:read"} and set(lane.allowed_handlers) == {"scratchpad", "github-mcp"}
    # The token `git` can use is for an agent that runs its own code, never a built one (kobo#483).
    assert "github-clone" not in lane.allowed_handlers
    pushed = _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"]
    assert pushed == ["colleagues.list_colleagues", "github-mcp.*"], pushed
    assert github.pushes[-1][1] == "kobo: allow the github tools; withdraw the github tools"

    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "github-ledger", "permissions": ["github_pulls_write"], "note": "open PRs"}).json()["id"]
    c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"})
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read", "github:read", "github:review", "github:write"}
    assert set(lane.allowed_handlers) == {"scratchpad", "github-mcp", "github-mcp-write", "github-write"}
    assert set(_yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"]) == {
        "colleagues.list_colleagues", "github-mcp.*", "github-mcp-write.*", "github-write.*"}

    read_grant = next(g for g in bab.grants("ledger", "x") if g["permission"] == "github_repos_read")
    assert c.delete(f"/api/agents/ledger/access/grants/{read_grant['id']}", headers=h).status_code == 200
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read", "github:review", "github:write"}
    assert set(lane.allowed_handlers) == {"scratchpad", "github-mcp-write", "github-write"}
    pushed = _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"]
    assert "github-mcp.*" not in pushed and "github-mcp-write.*" in pushed and "github-write.*" in pushed
    assert "github.*" not in pushed
    assert c.post("/api/admin/access/sync", headers=h).json()["gateway_lanes"]["failed"] == 0


def test_read_opens_the_clone_token_for_an_agent_that_runs_its_own_code_and_for_no_other(tmp_path, fake_storage):
    """Gate (authorization, kobo#483): Read on GitHub also opens the gateway's `github-clone`
    handler, which hands out a token `git` can use, for an agent that runs its team's own code
    and never for one the room builds (a model must not hold a credential). It leaves with the
    permission, the heal pass owes it to the same agents, and it is withdrawn from a built
    agent that somehow carries it."""
    from kobo_api import gateway_lane
    from kobo_api.models import Agent

    c, h, bab, _github, admin = _github_room(tmp_path, fake_storage)
    with c.app.state.session_factory() as s:
        s.query(Agent).filter_by(name="ledger").one().kind = "connected"
        s.commit()
    assert c.put("/api/agents/ledger/github/repositories", headers=h, json={"repositories": ["acme/infra"]}).status_code == 200
    rid = c.post("/api/agents/ledger/access/requests", headers=h,
                 json={"integration": "github-ledger", "permissions": ["github_repos_read"], "note": "clone"}).json()["id"]
    assert c.post("/api/admin/access/decide", headers=h, json={"ids": [rid], "verdict": "approve"}).status_code == 200
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read", "github:read"}
    assert set(lane.allowed_handlers) == {"scratchpad", "github-mcp", "github-clone"}

    # Something rewrote the grant: the heal pass owes the handler to the agent that runs its
    # own code, and takes it from one the room builds.
    admin.grants[("cabal-core", "ledger")] = GatewayGrant(
        issuer="cabal-core", persona="ledger", scopes=("github:read",), allowed_handlers=("github-mcp",))
    lanes = _lanes()
    assert gateway_lane.heal(c.app.state.clients, bab, ["ledger"], "room@kobo", lanes=lanes,
                             own_code=frozenset({"ledger"})) == ["ledger"]
    assert set(admin.grants[("cabal-core", "ledger")].allowed_handlers) == {"github-mcp", "github-clone"}
    assert gateway_lane.heal(c.app.state.clients, bab, ["ledger"], "room@kobo", lanes=lanes) == ["ledger"]
    assert set(admin.grants[("cabal-core", "ledger")].allowed_handlers) == {"github-mcp"}
    assert "github-clone" in lanes.managed_handlers

    admin.grants[("cabal-core", "ledger")] = GatewayGrant(
        issuer="cabal-core", persona="ledger", scopes=("x:read", "github:read"),
        allowed_handlers=("scratchpad", "github-mcp", "github-clone"))
    read_grant = next(g for g in bab.grants("ledger", "x") if g["permission"] == "github_repos_read")
    assert c.delete(f"/api/agents/ledger/access/grants/{read_grant['id']}", headers=h).status_code == 200
    lane = admin.grants[("cabal-core", "ledger")]
    assert set(lane.scopes) == {"x:read"} and set(lane.allowed_handlers) == {"scratchpad"}
    # A handler whose card names an audience the room does not know opens to nobody: guessing
    # "any agent" could put a token in a model's context.
    odd = [_card("github-clone", "github", "github:read", [("clone_token", {"permissions": ["github_repos_read"]})],
                 audience="agents")]
    assert _lanes(odd).lane_for("github", "github_repos_read", own_code=True).handlers == ("github-mcp",)


GCP_ROW = {"integration": "acme-platform-prod", "vendor": "gcp", "kind": "account", "ceiling": ["gcp_compute_read"],
           "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"}


def test_a_handler_that_leaves_the_cards_is_withdrawn_from_every_agent_that_held_it(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization, #524 step 5): what a permission opens comes from the gateway's handler
    cards. When a handler leaves them, a heal pass takes it from every agent that held it, from
    the gateway grant and from the bundle's allow list, because the room remembers what the
    cards' lanes named. Nothing else on the grant moves. A gateway that comes back without a
    handler for less than an hour (one that failed to load) costs no agent a commit."""
    from kobo_api import gateway_lane
    from kobo_api.models import GatewayManaged

    c, _, bab, github, admin = _github_room(tmp_path, fake_storage, connected=False)
    with c.app.state.session_factory() as s:
        s.add(Agent(name="janus", persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                    status=AgentStatus.READY, repo_full_name="example-org/agent-janus", team="shared",
                    created_by="ops@example.com"))
        s.commit()
    bab._integrations.append(dict(GCP_ROW))
    for i, name in enumerate(("janus", "ledger"), start=1):
        bab._grants[i] = {"id": i, "agent": name, "integration": "acme-platform-prod", "permission": "gcp_compute_read",
                          "state": "active"}
    admin.grants[("cabal-core", "janus")] = GatewayGrant(issuer="cabal-core", persona="janus", scopes=("x:read",),
                                                         allowed_handlers=("scratchpad",))
    assert sorted(gateway_lane._heal_ready_agents(c.app)) == ["janus", "ledger"]
    assert all({"gcp:read", "x:read"} <= set(admin.grants[("cabal-core", n)].scopes) for n in ("janus", "ledger"))
    with c.app.state.session_factory() as s:
        assert s.get(GatewayManaged, ("handler", "gcp")).vendor == "gcp"
    # Both repositories now read as pushed (the fake's clone otherwise starts from the first bundle).
    github._extra_clone_files["bundle/agent.yaml"] = github.pushed_file("bundle/agent.yaml")
    assert "gcp.*" in yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"]

    admin.cards_listed = [card for card in GATEWAY_CARDS if card["name"] != "gcp"]
    pushes = len(github.pushes)
    assert gateway_lane._heal_ready_agents(c.app) == [] and len(github.pushes) == pushes
    monkeypatch.setattr(gateway_lane, "VANISHED_GRACE_S", 0.0)
    assert sorted(gateway_lane._heal_ready_agents(c.app)) == ["janus", "ledger"]

    for name in ("janus", "ledger"):
        grant = admin.grants[("cabal-core", name)]
        assert set(grant.scopes) == {"x:read"} and set(grant.allowed_handlers) == {"scratchpad"}, grant
    assert [message for _, message in github.pushes[-2:]] == ["kobo: withdraw the gcp tools"] * 2
    assert "gcp.*" not in yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"]


def test_a_failed_card_read_changes_no_grant(tmp_path, fake_storage):
    """Gate (authorization, #524 step 5): a gateway that cannot list its cards (restarting, or
    older than liminal 0.10.0) never reads as "no handlers". The room works from the last cards
    it kept, in its own memory or, after it restarts, in its database, so no grant and no bundle
    changes. A room that has never read any manages only its own targets, so it withdraws
    nothing a card would have named either."""
    from kobo_api import gateway_lane
    from kobo_api.models import GatewayCards, GatewayManaged

    c, _, bab, github, admin = _github_room(tmp_path, fake_storage, connected=False)
    bab._integrations.append(dict(GCP_ROW))
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "acme-platform-prod", "permission": "gcp_compute_read",
                      "state": "active"}
    assert gateway_lane._heal_ready_agents(c.app) == ["ledger"]
    held, writes, pushes = admin.grants[("cabal-core", "ledger")], len(admin.writes), len(github.pushes)
    assert "gcp" in held.allowed_handlers

    admin.cards_fail = "gateway admin plane unreachable: ConnectError"
    gateway_lane._READS.clear()  # the room restarted: only its database remembers the cards
    assert gateway_lane._heal_ready_agents(c.app) == [] and len(github.pushes) == pushes
    with c.app.state.session_factory() as s:
        said = gateway_lane.follow(s, c.app.state.clients, bab, agent_name="ledger", actor="room@kobo")
    assert said.startswith(gateway_lane.UNCHANGED) and "no longer allows gcp" not in said, said
    pushes = len(github.pushes)  # the fake's every clone is the first bundle, so follow re-adds gcp.*

    with c.app.state.session_factory() as s:
        s.query(GatewayCards).delete()
        s.query(GatewayManaged).delete()
        s.commit()
    assert gateway_lane._heal_ready_agents(c.app) == []
    with c.app.state.session_factory() as s:
        said = gateway_lane.follow(s, c.app.state.clients, bab, agent_name="ledger", actor="room@kobo")
    assert said.endswith(gateway_lane.CARDS_UNREAD), said
    assert admin.grants[("cabal-core", "ledger")] == held and len(admin.writes) == writes


def test_the_room_puts_a_gateway_target_an_applied_connection_owes_and_the_gateway_lacks(session__admin_store):
    """Gate (authorization): GitHub connected on 2026-10-31 had `github-mcp` on the gateway and
    never `github-mcp-write`, which arrived with kobo#365 the next day; connect was the only
    writer, so an agent granted Review pull requests earned a lane to a door that was not there
    (2026-11-06). The reconcile pass puts what an applied connection owes and the gateway lacks,
    leaves what it serves untouched whatever its spec, skips pending and room-only rows, and
    counts what it did."""
    from kobo_api import admin_integrations
    session = session__admin_store
    row = admin_store.put_integration(
        session, vendor="github", name="GitHub", base_access="read",
        spec={"auth": admin_integrations.GITHUB_AUTH, "address": "https://api.githubcopilot.com",
              "identity": {"app_id": "1", "installation_id": "2", "source": "room"}},
        credential_ref="apps/kobo/integrations/github", actor="kyle@example.com",
    )
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail="live")
    pending = admin_store.put_integration(
        session, vendor="Datadog", name="Datadog", base_access="read",
        spec={"auth": admin_integrations.DATADOG_AUTH, "address": "https://mcp.datadoghq.com"},
        credential_ref="apps/kobo/integrations/datadog", actor="kyle@example.com",
    )
    session.commit()
    admin = FakeLiminalAdmin()
    admin.targets["github-mcp"] = {"required_scope": "github:read", "headers": {"X-MCP-Readonly": "true"}, "note": "as connect left it"}

    class _Clients:
        liminal_admin = admin

    counts = admin_integrations.reconcile_targets(session, _Clients())
    assert counts == {"put": 1, "present": 1, "failed": 0, "rules": 0, "removed": 0}
    assert admin.targets["github-mcp"]["note"] == "as connect left it"
    write = admin.targets["github-mcp-write"]
    assert write["required_scope"] == "github:review" and "headers" not in write
    assert write["tool_scopes"]["create_branch"] == "github:write"
    assert write["tool_scopes"]["add_issue_comment"] == "github:never"
    assert write["tool_scopes"]["create_repository"] == "github:never"
    assert admin_integrations.gateway_target_name(pending) not in admin.targets
    assert admin_integrations.reconcile_targets(session, _Clients()) == {"put": 0, "present": 2, "failed": 0, "rules": 0, "removed": 0}
    assert admin_integrations.reconcile_targets(session, None) == {"put": 0, "present": 0, "failed": 0, "rules": 0, "removed": 0}


# ---- where the permission service signs, agents use the vendor's own tools ----------------

# The scopes a room whose vendor servers are on the first gateway puts on the two targets that
# carry words a person reads, written out: what such a room builds does not change.
FIRST_GATEWAY_GITHUB_WRITE_SCOPES = {
    "create_branch": "github:write", "create_or_update_file": "github:write", "push_files": "github:write",
    "update_pull_request": "github:write", "update_pull_request_branch": "github:write",
    "merge_pull_request": "github:never", "delete_file": "github:never", "create_repository": "github:never",
    "fork_repository": "github:never", "issue_write": "github:never", "sub_issue_write": "github:never",
    "request_copilot_review": "github:never", "create_pull_request": "github:never", "add_issue_comment": "github:never",
    "add_comment_to_pending_review": "github:never", "add_reply_to_pull_request_comment": "github:never",
    "update_issue_comment": "github:never", "pull_request_review_write": "github:never",
}
FIRST_GATEWAY_ATLASSIAN_SCOPES = {
    "editJiraIssue": "atlassian:jira-write", "transitionJiraIssue": "atlassian:jira-write",
    "createConfluenceContent": "atlassian:confluence-write", "updateConfluenceContent": "atlassian:confluence-write",
    "createJiraIssue": "atlassian:never", "addOrEditJiraIssueComment": "atlassian:never", "executeWrite": "atlassian:never",
    "executeDestructive": "atlassian:never", "addGraphContext": "atlassian:never", "addTeamworkGraphContext": "atlassian:never",
}
GITHUB_SIGNATURE = ('<img src="https://github.com/example-org/agent-{agent}/raw/main/bundle/avatar.png" width="40" '
                    'align="left" alt="{agent}">\n\n**{agent}** · room agent\n\n<br clear="all">\n\n---\n\n')
GITHUB_SIGNATURE_NO_PORTRAIT = '**{agent}** · room agent\n\n<br clear="all">\n\n---\n\n'
JIRA_SIGNATURE = "🤖 **{agent}** · room agent · [open in the room](https://room.example.com/#/agents/{agent})\n\n---\n\n"
JIRA_SIGNATURE_NO_LINK = "🤖 **{agent}** · room agent\n\n---\n\n"


def _signing_rows():
    from kobo_api.models import AdminIntegration
    github = AdminIntegration(id="github", vendor="github", name="GitHub", base_access="read", state="applied",
                              spec={"auth": "github_app", "identity": {"app_id": "1", "installation_id": "2", "account": "acme"}})
    atlassian = AdminIntegration(id="atlassian", vendor="atlassian", name="Atlassian", base_access="write", state="applied",
                                 spec={"auth": "basic_token", "url": "https://mcp.atlassian.com/v2/mcp",
                                       "identity": {"email": "bot@example.com"}})
    by_key = AdminIntegration(id="atlassian", vendor="atlassian", name="Atlassian", base_access="write", state="applied",
                              spec={"auth": "token", "url": "https://mcp.atlassian.com/v2/mcp"})
    return github, atlassian, by_key


def _signs(monkeypatch, *, github_org="example-org", room_url="https://room.example.com", carries=lambda name: True,
           confirmed=(), session_factory=None):
    """The room as one whose vendor servers the permission service carries. `confirmed` are the
    connections the service is known to hold the room's sign rules for; with `session_factory`
    that record is the room's own, as the reconcile pass keeps it in the database."""
    from kobo_api import admin_integrations

    def stored() -> dict:
        with session_factory() as session:
            return admin_integrations.confirmed_signs(session)

    held: dict = {}
    monkeypatch.setattr(admin_integrations, "_signing", admin_integrations.Signing(
        carries=carries, github_org=github_org, room_url=room_url,
        confirmed=stored if session_factory is not None else lambda: held))
    held.update({row.id: admin_integrations.sign_rules(row) for row in confirmed})


def test_a_room_on_the_first_gateway_alone_builds_the_targets_lanes_and_grants_it_always_built(tmp_path, session__admin_store):
    """Gate (authorization): a room whose vendor servers are on the first gateway is told nothing
    about signing, and builds what it always built. The vendors' tools that carry words a person
    reads stay behind the scope no lane grants, Review pull requests and Write issues open the
    first gateway's two signing handlers, the permission service is sent no `sign`, and an
    agent's grant carries the handler."""
    from kobo_api import admin_integrations, gateway_lane
    github, atlassian, by_key = _signing_rows()
    config = _config(tmp_path, bab_url="http://bab.bab.svc:8080")
    assert admin_integrations.signing_for(config, FakeLiminalAdmin()) is None and admin_integrations._signing is None

    write = admin_integrations.github_write_target_spec(github)
    assert write["required_scope"] == "github:review" and write["tool_scopes"] == FIRST_GATEWAY_GITHUB_WRITE_SCOPES
    assert write["tool_scopes"] == admin_integrations.GITHUB_WRITE_TOOL_SCOPES
    for row in (atlassian, by_key):
        target = admin_integrations.target_spec(row)
        assert target["required_scope"] == "atlassian:read" and target["tool_scopes"] == FIRST_GATEWAY_ATLASSIAN_SCOPES

    lanes = _lanes()
    assert lanes.signed == frozenset() and admin_integrations.signed_vendors(session__admin_store) == frozenset()
    review, jira = lanes.lane_for("github", "github_pulls_review"), lanes.lane_for("atlassian", "atlassian_jira_issues_write")
    assert (review.scopes, review.handlers, review.allow) == (
        ("github:review",), ("github-mcp-write", "github-write"), ("github-mcp-write.*", "github-write.*"))
    assert (jira.scopes, jira.handlers, jira.allow) == (
        ("atlassian:jira-write", "atlassian:read"), ("atlassian", "jira-write"), ("atlassian.*", "jira-write.*"))

    offered = ["atlassian_jira_issues_read", "atlassian_jira_issues_write"]
    assert admin_integrations.sign_rules(github) is None and admin_integrations.sign_rules(atlassian) is None
    assert admin_integrations.service_spec(github, GITHUB_LEVELS, lanes) is None
    sent = admin_integrations.service_spec(atlassian, offered, lanes)
    assert set(sent) == {"tool_rules"} and sent["tool_rules"]["tools"]["createJiraIssue"] == []

    bab = FakeBab(integrations=[{"integration": "github-ledger", "vendor": "github", "ceiling": GITHUB_LEVELS}])
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "github-ledger", "permission": "github_pulls_review",
                      "state": "active"}
    admin = FakeLiminalAdmin()

    class _Clients:
        liminal_admin = admin

    assert gateway_lane.heal(_Clients(), bab, ["ledger"], "room@kobo", lanes=lanes) == ["ledger"]
    grant = admin.grants[("cabal-core", "ledger")]
    assert (grant.scopes, grant.allowed_handlers) == (("github:review",), ("github-mcp-write", "github-write"))
    assert gateway_lane.desired_allow(gateway_lane.held_lanes(bab, "ledger", "room@kobo", lanes=lanes)) == {
        "github-mcp-write.*", "github-write.*"}


def test_where_the_permission_service_signs_the_vendors_own_writing_tools_open_and_the_service_is_told_what_to_sign(
        monkeypatch, session__admin_store):
    """Gate (authorization): where the permission service carries a vendor's server, the room
    sends it the text to put in front of what an agent writes there, with the agent's portrait
    when the room names its GitHub organization and a link to the agent's page when it knows its
    own address. Sending is not being signed. Until the service is known to hold those rules the
    targets and the lanes are the first gateway's. Once it is, GitHub's write target opens a
    comment and a review at the Review level and a new pull request at Open pull requests,
    Atlassian's opens a new issue and a comment at Write issues, and no other tool moves; no
    permission opens the first gateway's signing handler for an agent the room writes, and it
    leaves that agent's grant. An agent on its team's own code keeps the handler. Atlassian
    connected with a service account's key is carried and signed as one connected with an
    account's email and API token is."""
    from kobo_api import admin_integrations, gateway_lane
    github, atlassian, by_key = _signing_rows()
    plain_write, plain_jira = admin_integrations.github_write_target_spec(github), admin_integrations.target_spec(atlassian)
    offered = ["atlassian_jira_issues_read", "atlassian_jira_issues_write"]
    cards = gateway_lane.parse_cards(GATEWAY_CARDS)

    # Carried, and nothing confirmed: the rules are sent, and every spec is the first gateway's.
    _signs(monkeypatch)
    body = {"before": GITHUB_SIGNATURE}
    assert admin_integrations.sign_rules(github) == {
        "add_issue_comment": {"body": body}, "pull_request_review_write": {"body": body},
        "create_pull_request": {"title": {"before": "[{agent}] ", "once": True}, "body": body}}
    text = {"before": JIRA_SIGNATURE}
    assert admin_integrations.sign_rules(atlassian) == {
        "createJiraIssue": {"summary": {"before": "[{agent}] ", "once": True}, "description": text,
                            "contentFormat": {"value": "markdown"}},
        "addOrEditJiraIssueComment": {"commentBody": text, "contentFormat": {"value": "markdown"}}}
    assert admin_integrations.sign_rules(by_key) == admin_integrations.sign_rules(atlassian)
    assert not admin_integrations.signs_writes(github) and not admin_integrations.signs_writes(atlassian)
    assert admin_integrations.github_write_target_spec(github) == plain_write
    assert admin_integrations.target_spec(atlassian) == plain_jira
    assert admin_integrations.service_spec(github, GITHUB_LEVELS, _lanes()) == {
        "installation_id": "2", "name": "GitHub", "account": "acme", "sign": admin_integrations.sign_rules(github)}
    sent = admin_integrations.service_spec(atlassian, offered, _lanes())
    assert sent["sign"] == admin_integrations.sign_rules(atlassian) and sent["tool_rules"]["tools"]["createJiraIssue"] == []

    # Rules held in another wording are not the room's rules.
    other = {"github": {"add_issue_comment": {"body": {"before": "**{agent}**"}}},
             "atlassian": admin_integrations.sign_rules(atlassian)}
    monkeypatch.setattr(admin_integrations, "_signing", admin_integrations.Signing(
        carries=lambda name: True, github_org="example-org", room_url="https://room.example.com", confirmed=lambda: other))
    assert not admin_integrations.signs_writes(github) and admin_integrations.signs_writes(atlassian)

    _signs(monkeypatch, confirmed=(github, atlassian))
    write = admin_integrations.github_write_target_spec(github)
    assert write["tool_scopes"] == {
        **{tool: scope for tool, scope in FIRST_GATEWAY_GITHUB_WRITE_SCOPES.items()
           if tool not in ("add_issue_comment", "pull_request_review_write")},
        "create_pull_request": "github:write"}
    assert {k: v for k, v in write.items() if k != "tool_scopes"} == {k: v for k, v in plain_write.items() if k != "tool_scopes"}
    assert admin_integrations.github_target_spec(github)["required_scope"] == "github:read"
    jira = admin_integrations.target_spec(atlassian)
    assert jira["tool_scopes"] == {**FIRST_GATEWAY_ATLASSIAN_SCOPES, "createJiraIssue": "atlassian:jira-write",
                                   "addOrEditJiraIssueComment": "atlassian:jira-write"}
    assert {k: v for k, v in jira.items() if k != "tool_scopes"} == {k: v for k, v in plain_jira.items() if k != "tool_scopes"}
    by_key_target = admin_integrations.target_spec(by_key)
    assert by_key_target["tool_scopes"] == jira["tool_scopes"] and "auth_scheme" not in by_key_target
    assert admin_integrations.service_spec(by_key, offered, _lanes()) == admin_integrations.service_spec(atlassian, offered, _lanes())
    # Atlassian's rules now open the two tools to Write issues, beside its sign.
    sent = admin_integrations.service_spec(atlassian, offered, _lanes())
    assert set(sent) == {"tool_rules", "sign"} and sent["sign"] == admin_integrations.sign_rules(atlassian)
    assert {tool for tool, allowed in sent["tool_rules"]["tools"].items() if allowed} == {
        "editJiraIssue", "transitionJiraIssue", "createJiraIssue", "addOrEditJiraIssueComment"}
    assert sent["tool_rules"]["tools"]["createJiraIssue"] == ["atlassian_jira_issues_write"]

    # The lanes: a room where the service is known to hold GitHub's rules alone signs GitHub alone.
    session = session__admin_store
    for row in (github, by_key):
        admin_store.put_integration(session, vendor=row.vendor, name=row.name, base_access=row.base_access, spec=row.spec,
                                    credential_ref=None, actor="ops@example.com")
    admin_store.put_setting(session, admin_integrations.SIGNED_KEY,
                            {"connections": {"github": admin_integrations.sign_rules(github)}}, actor="room", recorded=False)
    session.commit()
    assert admin_integrations.signed_vendors(session) == {"github"}
    one = gateway_lane.Lanes(cards=cards, known=True, signed=frozenset({"github"}))
    assert one.lane_for("atlassian", "atlassian_jira_issues_write").handlers == ("atlassian", "jira-write")
    both = gateway_lane.Lanes(cards=cards, known=True, signed=frozenset({"github", "atlassian"}))
    review, write, jira = (both.lane_for(vendor, permission) for vendor, permission in (
        ("github", "github_pulls_review"), ("github", "github_pulls_write"), ("atlassian", "atlassian_jira_issues_write")))
    assert (review.scopes, review.handlers, review.allow) == (("github:review",), ("github-mcp-write",), ("github-mcp-write.*",))
    assert (write.scopes, write.handlers, write.allow) == (
        ("github:review", "github:write"), ("github-mcp-write",), ("github-mcp-write.*",))
    assert (jira.scopes, jira.handlers, jira.allow) == (("atlassian:jira-write", "atlassian:read"), ("atlassian",), ("atlassian.*",))
    assert {"github-write", "jira-write"} <= both.managed_handlers and {"github-write.*", "jira-write.*"} <= both.managed_allow

    bab = FakeBab(integrations=[{"integration": "github-ledger", "vendor": "github", "ceiling": GITHUB_LEVELS},
                                {"integration": "github-lumen", "vendor": "github", "ceiling": GITHUB_LEVELS},
                                {"integration": "atlassian", "vendor": "atlassian", "ceiling": ["atlassian_jira_issues_write"]}])
    for i, (agent, integration, permission) in enumerate((
            ("ledger", "github-ledger", "github_pulls_write"), ("ledger", "atlassian", "atlassian_jira_issues_write"),
            ("lumen", "github-lumen", "github_pulls_write"), ("lumen", "atlassian", "atlassian_jira_issues_write")), start=1):
        bab._grants[i] = {"id": i, "agent": agent, "integration": integration, "permission": permission, "state": "active"}
    scopes = ("atlassian:jira-write", "atlassian:read", "github:review", "github:write")
    handlers = ("atlassian", "github-mcp-write", "github-write", "jira-write", "scratchpad")
    admin = FakeLiminalAdmin([GatewayGrant(issuer="cabal-core", persona=name, scopes=scopes, allowed_handlers=handlers)
                              for name in ("ledger", "lumen")])

    class _Clients:
        liminal_admin = admin

    # ledger is the room's to write; lumen runs its team's own code and keeps both handlers.
    assert gateway_lane.heal(_Clients(), bab, ["ledger", "lumen"], "room@kobo", lanes=both,
                             own_code=frozenset({"lumen"})) == ["ledger"]
    grant = admin.grants[("cabal-core", "ledger")]
    assert grant.scopes == scopes and grant.allowed_handlers == ("atlassian", "github-mcp-write", "scratchpad")
    assert admin.grants[("cabal-core", "lumen")].allowed_handlers == handlers
    assert both.lane_for("github", "github_pulls_review", own_code=True).handlers == ("github-mcp-write", "github-write")
    assert gateway_lane.desired_allow(gateway_lane.held_lanes(bab, "ledger", "room@kobo", lanes=both)) == {
        "atlassian.*", "github-mcp-write.*"}

    _signs(monkeypatch, github_org="", room_url="")
    assert admin_integrations.sign_rules(github)["add_issue_comment"] == {"body": {"before": GITHUB_SIGNATURE_NO_PORTRAIT}}
    assert admin_integrations.sign_rules(atlassian)["addOrEditJiraIssueComment"]["commentBody"] == {"before": JIRA_SIGNATURE_NO_LINK}


def test_the_first_gateways_datadog_handler_is_left_out_where_the_vendors_own_server_is_served_through_the_service(
        monkeypatch, session__admin_store):
    """Gate (authorization): the first gateway's `datadog` handler reads what Datadog's own server
    reads. Where the room serves that server through the permission service, an agent the room
    writes is offered the server's tools alone: no permission opens the handler, and it leaves
    the agent's grant. That follows where the server is served and has nothing to do with
    signing. An agent on its team's own code keeps the handler, and so does every agent in a
    room whose Datadog server is on the first gateway."""
    from kobo_api import admin_integrations, gateway_lane
    session = session__admin_store
    admin_store.put_integration(session, vendor="datadog", name="Datadog", base_access="read", credential_ref=None,
                                spec={"auth": admin_integrations.DATADOG_AUTH, "url": "https://mcp.datadoghq.com/v1/mcp"},
                                actor="ops@example.com")
    session.commit()
    assert admin_integrations.carried_vendors(session) == frozenset()
    plain = _lanes().lane_for("datadog", "datadog_monitors_read")
    assert (plain.scopes, plain.handlers, plain.allow) == (
        ("datadog:read",), ("datadog", "datadog-mcp"), ("datadog-mcp.*", "datadog.*"))

    served = {"datadog-mcp": False}
    _signs(monkeypatch, carries=lambda name: served[name])
    assert admin_integrations.carried_vendors(session) == frozenset()
    served["datadog-mcp"] = True
    assert admin_integrations.carried_vendors(session) == {"datadog"} and admin_integrations.signed_vendors(session) == frozenset()

    class _Clients:
        liminal_admin = None

    lanes = gateway_lane.current(session, _Clients())
    assert lanes.carried == {"datadog"} and lanes.signed == frozenset()
    lanes = gateway_lane.Lanes(cards=gateway_lane.parse_cards(GATEWAY_CARDS), known=True, carried=lanes.carried)
    lane = lanes.lane_for("datadog", "datadog_monitors_read")
    assert (lane.scopes, lane.handlers, lane.allow) == (("datadog:read",), ("datadog-mcp",), ("datadog-mcp.*",))
    assert lanes.lane_for("datadog", "datadog_monitors_read", own_code=True) == plain
    assert "datadog" in lanes.managed_handlers and "datadog.*" in lanes.managed_allow
    assert lanes.opens_tool("datadog", "datadog_monitors_read")

    bab = FakeBab(integrations=[{"integration": "datadog", "vendor": "datadog", "ceiling": ["datadog_monitors_read"]}])
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "datadog", "permission": "datadog_monitors_read", "state": "active"}
    admin = FakeLiminalAdmin([GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("datadog:read",),
                                           allowed_handlers=("datadog", "datadog-mcp", "scratchpad"))])
    _Clients.liminal_admin = admin
    assert gateway_lane.heal(_Clients(), bab, ["ledger"], "room@kobo", lanes=lanes) == ["ledger"]
    grant = admin.grants[("cabal-core", "ledger")]
    assert (grant.scopes, grant.allowed_handlers) == (("datadog:read",), ("datadog-mcp", "scratchpad"))


def test_an_agent_holding_review_gives_up_the_signing_handler_only_once_the_service_holds_the_sign_rules(
        tmp_path, fake_storage, monkeypatch):
    """Gate (authorization): an agent is offered one way to write a comment, and it is always one
    that signs. On the first gateway alone that is the gateway's signing handler, and the heal
    pass changes nothing. Nor does it in front of a permission service that lists no rules: the
    room cannot know that one signs, so the target, the grant and the allow list stay as they
    are. In front of one that lists them, the pass writes the sign rules, and the connection
    counts as signed once the service answers them. From that pass the write target has the
    vendor's own tools open, and the handler is off the agent's grant and its allow list, which
    keep the vendor's target."""
    import yaml as _yaml

    from kobo_api import admin_integrations, gateway_lane
    c, _, bab, github, admin = _github_room(tmp_path, fake_storage)
    github._extra_clone_files["bundle/agent.yaml"] = _BARE_AGENT_YAML.replace(
        "allow: [colleagues.list_colleagues, github.*]", "allow: [colleagues.list_colleagues, github-mcp-write.*, github-write.*]")
    bab._integrations.append({"integration": "github-ledger", "vendor": "github", "kind": "account", "parent": "github",
                              "ceiling": GITHUB_LEVELS, "spec": {"repositories": ["acme/infra"]}})
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "github-ledger", "permission": "github_pulls_review",
                      "state": "active"}
    held = GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("github:review", "x:read"),
                        allowed_handlers=("github-mcp-write", "github-write", "scratchpad"))
    admin.grants[("cabal-core", "ledger")] = held
    with c.app.state.session_factory() as s:
        row = admin_store.put_integration(
            s, vendor="github", name="GitHub", base_access="read", credential_ref=None, actor="ops@example.com",
            spec={"auth": admin_integrations.GITHUB_AUTH, "identity": {"app_id": "1", "installation_id": "151256501"}})
        admin_store.set_integration_state(s, row.id, state=admin_store.STATE_APPLIED, detail="live")
        s.commit()
        admin.targets = {"github-mcp": admin_integrations.github_target_spec(row),
                         "github-mcp-write": admin_integrations.github_write_target_spec(row)}

    def unchanged() -> bool:
        return (admin.grants[("cabal-core", "ledger")] == held and github.pushes == []
                and admin.targets["github-mcp-write"]["tool_scopes"] == FIRST_GATEWAY_GITHUB_WRITE_SCOPES
                and admin_integrations.github_write_target_spec(row)["tool_scopes"] == FIRST_GATEWAY_GITHUB_WRITE_SCOPES)

    # The first gateway alone.
    assert gateway_lane._heal_ready_agents(c.app) == [] and unchanged() and bab.rules_puts == []

    # The service carries the server and lists no rules: as before, pass after pass.
    _signs(monkeypatch, session_factory=c.app.state.session_factory)
    bab.lists_rules = False
    for _ in range(2):
        assert gateway_lane._heal_ready_agents(c.app) == [] and unchanged() and bab.rules_puts == []

    # It lists them, and answers a write with nothing: the rules are written, and nothing opens yet.
    bab.lists_rules = True
    sign = admin_integrations.sign_rules(row)
    put = bab.put_rules
    monkeypatch.setattr(bab, "put_rules", lambda *args: put(*args) and {})
    assert gateway_lane._heal_ready_agents(c.app) == [] and unchanged()
    assert bab.rules_puts == [("github", None, sign, "room@kobo")]

    # The next pass reads them back in the listing: signed from here.
    assert gateway_lane._heal_ready_agents(c.app) == ["ledger"]
    grant = admin.grants[("cabal-core", "ledger")]
    assert (grant.scopes, grant.allowed_handlers) == (("github:review", "x:read"), ("github-mcp-write", "scratchpad"))
    assert _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"] == [
        "colleagues.list_colleagues", "github-mcp-write.*"]
    assert github.pushes[-1][1] == "kobo: withdraw the github tools"
    assert "add_issue_comment" not in admin.targets["github-mcp-write"]["tool_scopes"]
    assert admin.targets["github-mcp-write"]["tool_scopes"]["create_pull_request"] == "github:write"
    assert admin.targets["github-mcp-write"] == admin_integrations.github_write_target_spec(row)
    with c.app.state.session_factory() as s:
        assert admin_integrations.confirmed_signs(s) == {"github": sign}
    # In step from here: the next pass writes nothing.
    github._extra_clone_files["bundle/agent.yaml"] = github.pushed_file("bundle/agent.yaml")
    pushes = len(github.pushes)
    assert gateway_lane._heal_ready_agents(c.app) == [] and len(github.pushes) == pushes and len(bab.rules_puts) == 1


def test_a_save_opens_a_signed_tool_only_on_a_connection_the_service_is_known_to_sign(tmp_path, fake_storage, monkeypatch):
    """Gate (authorization): saving a connection the permission service carries sends the sign
    rules with it and builds the target as the first gateway has it: the two tools the service
    would sign stay behind the scope no lane grants, on the gateway and in the rules the service
    is sent. The pass then reads the sign rules back from the service, and from there the
    connection is signed: the rules and the target open the two tools at Write issues. Saved
    again, it is built open, and the service still holds its sign rules."""
    from kobo_api import admin_integrations
    monkeypatch.setattr(admin_integrations, "_basic_probe", lambda *a: None)
    bab = FakeBab(integrations=[], catalogue=ATLASSIAN_CATALOGUE)
    bab.keeps = {"atlassian"}
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    admin = FakeLiminalAdmin()
    client.app.state.clients.liminal_admin = admin
    _signs(monkeypatch, session_factory=client.app.state.session_factory)
    body = {"vendor": "atlassian", "name": "Atlassian", "base_access": "write", "auth": "basic_token",
            "identity": {"email": "bot@example.com"}, "secrets": {"TOKEN": "tok-1"}, "address": "https://mcp.atlassian.com/v2/mcp"}

    assert client.post("/api/admin/integrations", json=body, headers=headers).json()["state"] == "applied"
    assert admin.targets["atlassian"]["tool_scopes"] == FIRST_GATEWAY_ATLASSIAN_SCOPES
    (held,) = bab.integrations("x")
    assert held["sign"]["createJiraIssue"]["description"] == {"before": JIRA_SIGNATURE}
    assert held["tool_rules"]["tools"]["createJiraIssue"] == held["tool_rules"]["tools"]["addOrEditJiraIssueComment"] == []

    with client.app.state.session_factory() as session:
        counts = admin_integrations.reconcile_targets(session, client.app.state.clients)
    assert (counts["rules"], counts["put"]) == (1, 1)
    opened = {**FIRST_GATEWAY_ATLASSIAN_SCOPES, "createJiraIssue": "atlassian:jira-write",
              "addOrEditJiraIssueComment": "atlassian:jira-write"}
    assert admin.targets["atlassian"]["tool_scopes"] == opened
    (listed,) = bab.integrations("x")
    assert listed["sign"] == held["sign"] and listed["tool_rules"]["tools"]["createJiraIssue"] == ["atlassian_jira_issues_write"]

    assert client.post("/api/admin/integrations", json=body, headers=headers).json()["state"] == "applied"
    assert admin.targets["atlassian"]["tool_scopes"] == opened
    (saved,) = bab.integrations("x")
    assert saved["sign"] == held["sign"] and saved["tool_rules"] == listed["tool_rules"]


def test_the_reconcile_pass_keeps_the_permission_services_rules_and_signing_current(session__admin_store, monkeypatch):
    """Gate (authorization): the permission service lists the tool rules and the signing it holds
    for each connection, and the pass that fills in missing targets writes them again where they
    are not the room's: on a connection that has none and on one that holds other ones. One that
    holds the same rules, in whatever order, is left alone. The write carries the two keys and
    nothing else, so what the service keeps for the connection stays. Where the service carries
    the connection, the sign rules go first, beside the tool rules it holds; once the service
    answers them the connection is signed, and the rules that open the signed tools follow in
    the same pass. A service that lists neither key is one from before it listed them: it is
    not written to, and its connection is not signed."""
    from kobo_api import admin_integrations
    session = session__admin_store
    row = admin_store.put_integration(
        session, vendor="atlassian", name="Atlassian", base_access="write", credential_ref="apps/kobo/integrations/atlassian",
        spec={"auth": "basic_token", "url": "https://mcp.atlassian.com/v2/mcp", "identity": {"email": "bot@example.com"}},
        actor="ops@example.com")
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail="live")
    session.commit()
    offered = ["atlassian_jira_issues_read", "atlassian_jira_issues_write"]
    bab = FakeBab(integrations=[{"integration": "atlassian", "vendor": "atlassian", "ceiling": offered, "spec": {}}],
                  catalogue=ATLASSIAN_CATALOGUE)
    bab.keeps, bab.credentials["atlassian"] = {"atlassian"}, {"email": "bot@example.com", "token": "tok-1"}

    class _Clients:
        liminal_admin = None

    clients = _Clients()
    clients.bab = bab
    closed = admin_integrations.service_spec(row, offered, admin_integrations.gateway_lane.current(session, clients))
    assert set(closed) == {"tool_rules"} and closed["tool_rules"]["tools"]["createJiraIssue"] == []

    # None held: written. The same held: left alone.
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 1
    assert bab.rules_puts == [("atlassian", closed["tool_rules"], None, "room@kobo")]
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 0 and len(bab.rules_puts) == 1
    # The same rules in another order are the same rules.
    held = bab._integrations[0]["spec"]
    held["tool_rules"] = {"default": list(reversed(closed["tool_rules"]["default"])),
                          "tools": dict(reversed(list(closed["tool_rules"]["tools"].items())))}
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 0 and len(bab.rules_puts) == 1

    # The service carries the connection and lists no rules: nothing is written, nothing is signed.
    bab.lists_rules = False
    factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    _signs(monkeypatch, session_factory=factory)
    sign = admin_integrations.sign_rules(row)
    assert admin_integrations.reconcile_targets(session, clients) == {"put": 0, "present": 0, "failed": 0, "rules": 0, "removed": 0}
    assert len(bab.rules_puts) == 1 and not admin_integrations.signs_writes(row)
    assert admin_integrations.target_spec(row)["tool_scopes"] == FIRST_GATEWAY_ATLASSIAN_SCOPES

    # It lists them: the sign rules beside the rules it holds, then, signed, the rules that open the tools.
    bab.lists_rules = True
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 2
    (_, kept, first_sign, _), (integration, rules, sent_sign, actor) = bab.rules_puts[1:]
    assert kept == held["tool_rules"] and kept["tools"]["createJiraIssue"] == []
    assert first_sign == sign and (integration, sent_sign, actor) == ("atlassian", sign, "room@kobo")
    assert rules["tools"]["createJiraIssue"] == rules["tools"]["addOrEditJiraIssueComment"] == ["atlassian_jira_issues_write"]
    assert admin_integrations.signs_writes(row) and admin_integrations.confirmed_signs(session) == {"atlassian": sign}
    assert admin_integrations.target_spec(row)["tool_scopes"]["createJiraIssue"] == "atlassian:jira-write"
    (listed,) = bab.integrations("x")
    assert listed["sign"] == sign and listed["tool_rules"] == rules and listed["credential_kept"] is True
    assert bab.credentials["atlassian"] == {"email": "bot@example.com", "token": "tok-1"}
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 0 and len(bab.rules_puts) == 3

    # The service stops listing them: the connection is no longer signed, and nothing is written.
    bab.lists_rules = False
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 0 and len(bab.rules_puts) == 3
    assert not admin_integrations.signs_writes(row) and admin_integrations.confirmed_signs(session) == {}


def test_the_room_sets_back_a_gateway_grant_something_else_rewrote():
    """Gate (authorization): the gateway's own boot seed re-applied a file stanza over ledger's
    live grant and took its GitHub lane away for a day (2026-11-04). The heal pass puts back what
    the agent's permissions owe, keeps what the room never managed, and leaves an agent that
    holds no permission alone, so a grant that lives only in the gateway's file is not touched."""
    from kobo_api import gateway_lane

    bab = FakeBab(integrations=[
        {"integration": "github-ledger", "vendor": "github", "ceiling": ["github_repos_read"],
         "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"},
        {"integration": "atlassian", "vendor": "atlassian", "ceiling": ["atlassian_jira_issues_read"],
         "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"},
    ])
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "github-ledger", "permission": "github_repos_read",
                      "state": "active"}
    bab._grants[2] = {"id": 2, "agent": "ledger", "integration": "atlassian", "permission": "atlassian_jira_issues_read",
                      "state": "active"}
    admin = FakeLiminalAdmin([
        GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("atlassian:read",), allowed_handlers=("atlassian", "scratchpad")),
        GatewayGrant(issuer="cabal-core", persona="janus", scopes=("github:read",), allowed_handlers=("github", "scratchpad")),
    ])

    class _Clients:
        liminal_admin = admin

    healed = gateway_lane.heal(_Clients(), bab, ["ledger", "janus"], "room@kobo", lanes=_lanes())

    assert healed == ["ledger"]
    ledger = admin.grants[("cabal-core", "ledger")]
    assert set(ledger.scopes) == {"atlassian:read", "github:read"}
    assert set(ledger.allowed_handlers) == {"atlassian", "github-mcp", "scratchpad"}
    assert admin.grants[("cabal-core", "janus")].allowed_handlers == ("github", "scratchpad")
    assert gateway_lane.heal(_Clients(), bab, ["ledger", "janus"], "room@kobo", lanes=_lanes()) == []


def test_a_google_cloud_project_connected_for_its_models_alone_is_held_with_no_ceiling_and_never_offered(tmp_path, fake_storage):
    """Gate (authorization, 2026-11-09): the `models only` tick on a project (the AWS Bedrock
    shape, here Vertex AI) connects it with an empty ceiling in the permission service and
    `models_only` on the room's row, so the Models pane lists it and no agent's Access tab or
    picker ever offers it. Models only without the Vertex tick is refused: nothing to connect for."""
    bab = _gcp_bab()
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    body = {"vendor": "gcp", "name": "Vertex", "base_access": "read", "auth": "gcp_identity",
            "identity": {"project": "example-vertex-1234", "models_only": "1"}}
    refused = client.post("/api/admin/integrations", json=body, headers=headers)
    assert refused.status_code == 409 and "needs its Vertex AI models ticked" in refused.json()["error"]
    body["identity"].update({"models_provider": "vertex_ai", "models_location": "us-east5"})
    row = client.post("/api/admin/integrations", json=body, headers=headers).json()
    assert row["state"] == "applied" and row["spec"]["models_only"] is True and row["spec"]["models"]["project"] == "example-vertex-1234", row
    assert "for its models alone, no agent is offered it" in row["state_detail"]
    (held,) = bab.integrations("x")
    assert held["integration"] == "vertex" and held["ceiling"] == [] and held["kind"] == "account"
    picker = {v["id"]: v for v in client.get("/api/access/picker", headers=headers).json()["vendors"]}
    assert "vertex" not in {a["id"] for a in picker.get("gcp", {}).get("accounts", [])}
    panel = {r["id"]: r for r in client.get("/api/admin/integrations", headers=headers).json()["integrations"]}
    assert panel["vertex"]["spec"]["models_only"] is True


def test_a_google_cloud_read_permission_opens_the_gateways_gcp_handler():
    """Gate (authorization, 2026-11-09): every `gcp_*_read` permission a tool on the `gcp`
    handler's card names opens the same lane, `gcp:read` on the handler with `gcp.*` allowed,
    so a grant on any connected project opens the handler that leases that project's token
    per call. A permission no tool names (the models row) opens nothing."""
    lanes = _lanes()
    lane = lanes.lane_for("gcp", "gcp_compute_read")
    assert lanes.lane_for("gcp", "gcp_gke_read") == lane and lanes.lane_for("gcp", "gcp_vertex_ai_user") is None
    # A field the room cannot read costs that field, never the read: a list for a risk is no risk.
    odd = _lanes([_card("gcp", "gcp", "gcp:read", [("compute_instances", {"permissions": ["gcp_compute_read"], "risk": ["low"]})])])
    assert odd.lane_for("gcp", "gcp_compute_read") == lane and odd.cards[0].tools[0].risk is None
    assert (lane.scopes, lane.handlers, lane.allow) == (("gcp:read",), ("gcp",), ("gcp.*",))
    assert "gcp:read" in lanes.managed_scopes and "gcp" in lanes.managed_handlers

def test_an_aws_permission_opens_the_gateways_aws_handler_and_a_cloud_with_no_lane_is_named():
    """Gate (authorization, 2026-11-13): an agent granted CloudTrail read on an account had no
    tool to use it with, since AWS had no lane. Every AWS permission, reading or changing, is
    one lane: `aws:read` on the `aws` handler with `aws.*` allowed (AWS narrows the leased
    session to what is held). A cloud the Access tab can offer and no lane serves is named
    here, so the next one cannot arrive granted and toolless without this test saying so."""
    from kobo_api.bab import CLOUD_LABELS
    lanes = _lanes()
    lane = lanes.lane_for("aws", "aws_cloudtrail_read")
    assert lanes.lane_for("aws", "aws_ecs_update_service") == lane
    assert (lane.scopes, lane.handlers, lane.allow) == (("aws:read",), ("aws",), ("aws.*",))
    assert "aws:read" in lanes.managed_scopes and "aws" in lanes.managed_handlers and "aws.*" in lanes.managed_allow
    assert {v for v in CLOUD_LABELS if not any(c.vendor == v for c in lanes.cards)} == {"azure"}


def test_a_lane_new_to_a_release_reaches_an_agent_that_already_held_the_permission(tmp_path, fake_storage):
    """Gate (authorization, 2026-11-13): scooby-doo held an AWS permission before the room had
    an AWS lane. Nobody grants again after the release that adds one: the heal pass finds the
    gateway grant short, sets it, and the bundle admits `aws.*` in the same pass (one commit).
    A repository that could not be written is tried again on the next pass, and a pass with
    nothing owed writes nothing."""
    import yaml as _yaml

    from kobo_api import gateway_lane

    c, _, bab, github, admin = _github_room(tmp_path, fake_storage, connected=False)
    bab._integrations.append({"integration": "fleet-audit", "vendor": "aws", "ceiling": ["aws_cloudtrail_read"],
                              "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"})
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "fleet-audit", "permission": "aws_cloudtrail_read",
                      "state": "active"}

    github._clone_error = "the repository host is not answering"
    assert gateway_lane._heal_ready_agents(c.app) == ["ledger"]
    grant = admin.grants[("cabal-core", "ledger")]
    assert set(grant.scopes) == {"x:read", "aws:read"} and set(grant.allowed_handlers) == {"scratchpad", "aws"}
    assert github.pushes == [] and c.app.state.allow_owed == {"ledger"}

    github._clone_error = None
    assert gateway_lane._heal_ready_agents(c.app) == []
    assert _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"] == ["colleagues.list_colleagues", "aws.*"]
    assert github.pushes[-1][1] == "kobo: allow the aws tools; withdraw the github tools"
    assert c.app.state.allow_owed == set()

    pushes = len(github.pushes)
    assert gateway_lane._heal_ready_agents(c.app) == [] and len(github.pushes) == pushes


def test_a_held_level_earns_the_lanes_of_everything_it_covers_and_an_area_only_its_own():
    """Gate (authorization): the permission service's catalogue may mark a permission as a level
    and name the read permissions it `covers`. An agent that holds only the `all` level is put
    in front of exactly the tools an agent holding every covered permission is: the same lanes
    (the handler cards whose tools name a covered permission, and the room's own target for a
    permission, `TARGET_PERMISSION_LANES`) and the same allow patterns. An area earns its own
    covered permissions' lanes and nothing of another area's. A catalogue with no `covers`, or
    one that cannot be read, changes nothing: each grant counts for itself, as before levels.
    And the heal pass reads each vendor's catalogue once for the pass, not once per agent."""
    from kobo_api import gateway_lane

    lanes = _lanes([
        _card("gcp-compute", "gcp", "gcp:read", [("instances", {"permissions": ["gcp_compute_read"], "risk": "low"})]),
        # A card whose tools name one permission: cluster reads.
        _card("gcp-clusters", "gcp", "gcp:clusters", [("workloads", {"permissions": ["gcp_gke_workloads_read"], "risk": "low"})]),
        _card("gcp-logs", "gcp", "gcp:logs", [("entries", {"permissions": ["gcp_logging_read"], "risk": "low"})]),
    ])
    reads = ["gcp_compute_read", "gcp_gke_workloads_read", "gcp_logging_read"]
    levelled = {"vendor": "gcp", "tiers": [], "groups": [{"name": "Read access", "permissions": [
        {"name": "gcp_all_read", "tier": "read", "level": "all", "covers": reads},
        {"name": "gcp_area_compute_read", "tier": "read", "level": "area", "covers": reads[:2]},
        {"name": "gcp_area_operations_read", "tier": "read", "level": "area", "covers": reads[2:]},
        *({"name": name, "tier": "read", "hidden": True} for name in reads)]}]}
    github = {"vendor": "github", "tiers": [], "groups": [{"name": "Repositories", "permissions": [
        {"name": "github_all_read", "tier": "read", "level": "all", "covers": ["github_repos_read"]},
        {"name": "github_repos_read", "tier": "read", "hidden": True}]}]}

    def room(catalogue):
        bab = FakeBab(integrations=[
            {"integration": "acme-prod", "vendor": "gcp", "ceiling": []},
            {"integration": "github", "vendor": "github", "ceiling": []}])
        bab._catalogue["gcp"] = catalogue
        bab._catalogue["github"] = github
        held = {"full": ["gcp_all_read"], "each": reads, "area": ["gcp_area_compute_read"], "two": reads[:2],
                "none": []}
        for agent, permissions in held.items():
            for permission in permissions:
                gid = len(bab._grants) + 1
                bab._grants[gid] = {"id": gid, "agent": agent, "integration": "acme-prod", "permission": permission,
                                    "state": "active"}
        bab._grants[99] = {"id": 99, "agent": "coder", "integration": "github", "permission": "github_all_read",
                           "state": "active"}
        return bab

    def earned(bab, agent):
        held = gateway_lane.held_lanes(bab, agent, "x", lanes=lanes)
        return ({h for lane in held for h in lane.handlers}, {s for lane in held for s in lane.scopes},
                gateway_lane.desired_allow(held))

    bab = room(levelled)
    assert gateway_lane.held_permissions(bab, "full", "x") == [("gcp", "gcp_all_read"), *(("gcp", name) for name in reads)]
    everything = ({"gcp-compute", "gcp-clusters", "gcp-logs"}, {"gcp:read", "gcp:clusters", "gcp:logs"},
                  {"gcp-compute.*", "gcp-clusters.*", "gcp-logs.*"})
    assert earned(bab, "full") == earned(bab, "each") == everything
    assert earned(bab, "area") == earned(bab, "two") == (
        {"gcp-compute", "gcp-clusters"}, {"gcp:read", "gcp:clusters"}, {"gcp-compute.*", "gcp-clusters.*"})
    # The room's own target for one permission is reached through the level that covers it.
    assert gateway_lane.held_lanes(bab, "coder", "x", lanes=lanes) == [
        gateway_lane.TARGET_PERMISSION_LANES[("github", "github_repos_read")]]

    # No `covers` in the catalogue: a grant counts for itself and nothing more.
    plain = room({"vendor": "gcp", "tiers": [], "groups": [{"name": "Read", "permissions": [
        {"name": name, "tier": "read"} for name in ["gcp_all_read", *reads]]}]})
    assert gateway_lane.held_permissions(plain, "full", "x") == [("gcp", "gcp_all_read")]
    assert gateway_lane.held_permissions(plain, "each", "x") == [("gcp", name) for name in reads]
    assert earned(plain, "full") == (set(), set(), set()) and earned(plain, "each") == everything
    # A catalogue this room has never read and cannot read now is the same as none.
    del plain._catalogue["gcp"]
    assert gateway_lane.held_permissions(plain, "each", "x") == [("gcp", name) for name in reads]
    # One the room has read keeps its covers through a read that fails, so a moment
    # without the catalogue never withdraws the tools of an agent that holds a level.
    del bab._catalogue["gcp"]
    assert earned(bab, "full") == everything

    # The heal pass: every agent, each vendor's catalogue once.
    bab = room(levelled)
    asked: list[str] = []
    read = bab.catalogue
    bab.catalogue = lambda vendor, actor: asked.append(vendor) or read(vendor, actor)
    admin = FakeLiminalAdmin([])
    clients = SimpleNamespace(liminal_admin=admin)
    names = ["full", "each", "area", "two", "none", "coder"]
    assert gateway_lane.heal(clients, bab, names, "room@kobo", lanes=lanes) == ["full", "each", "area", "two", "coder"]
    assert sorted(asked) == ["gcp", "github"]
    full, each = admin.grants[("cabal-core", "full")], admin.grants[("cabal-core", "each")]
    assert (set(full.scopes), set(full.allowed_handlers)) == (set(each.scopes), set(each.allowed_handlers)) == everything[1::-1]
    assert set(admin.grants[("cabal-core", "area")].allowed_handlers) == {"gcp-compute", "gcp-clusters"}


# --- the room's groups, read from the directory (2026-12-02) ---


def _groups_room(tmp_path, fake_storage, *, assigned):
    """A room whose two config groups are `platform` (two directory groups,
    and the room's admins) and `data` (one), with a directory that says who
    is in what and `assigned`, a list the test changes, as the groups
    assigned to the room's app. Returns the client, a header maker and the
    session factory."""
    from kobo_api.clients import _universe_from_groups
    from kobo_api.groups import OktaGroupResolver

    members = {"pat@example.com": ["corp_us_platform_all"], "sam@example.com": ["corp_in_platform_all"],
               "dee@example.com": ["corp_us_data_all"], "ola@example.com": ["corp_us_support_all"]}

    def directory(request: httpx.Request) -> httpx.Response:
        email = request.url.path.split("/")[4].replace("%40", "@")
        return httpx.Response(200, json=[{"profile": {"name": name}} for name in members.get(email, [])])

    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    config = Config(
        workdir=tmp_path / "work", iap_audience=WHOAMI_AUDIENCE, operators=["ops@example.com"], admin_panel=True,
        personas_bucket=PERSONAS_BUCKET, admin_groups=["platform"],
        groups=[GroupChoice(name="platform", okta_groups=["corp_us_platform_all", "corp_in_platform_all"]),
                GroupChoice(name="data", okta_group="corp_us_data_all")],
    )
    resolver = OktaGroupResolver("directory.example.com", "fake-token", _universe_from_groups(config.groups),
                                 client=httpx.Client(transport=httpx.MockTransport(directory)), ttl_s=0)
    private_key, jwk = _generate_jwk__api_org_status()
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(), kubectl=FakeKubectl(),
                      storage=fake_storage, groups=resolver, app_groups=SimpleNamespace(names=lambda: assigned[0]))
    app = create_app(session_factory, config=config, clients=clients, iap_jwks_fetcher=_fetcher__api_org_status(jwk))
    app.state.group_book._ttl_s = 0
    return TestClient(app), (lambda email: {ASSERTION_HEADER: _sign_whoami(private_key, email=email)}), session_factory


def test_the_rooms_groups_follow_the_directory_groups_assigned_to_its_app(tmp_path, fake_storage):
    """Gate (visibility): once the room reads the groups assigned to its app,
    those are its groups. A directory group no longer assigned stops counting
    toward membership and a room group with nothing behind it leaves the
    menu; a new one waits unplaced until the rule or a person places it; a
    read that fails or finds nothing changes nothing; a hidden group leaves
    the menu and keeps its members; and a rename moves the agents and roles
    filed under the old name."""
    from kobo_api import group_book
    from kobo_api.models import AdminRole

    assigned = [None]
    c, as_, session_factory = _groups_room(tmp_path, fake_storage, assigned=assigned)
    ops = as_("ops@example.com")
    menu = lambda email: [g["name"] for g in c.get("/api/catalog/groups", headers=as_(email)).json()["groups"]]
    mine = lambda email: [g["name"] for g in c.get("/api/catalog/groups", headers=as_(email)).json()["groups"]
                          if g["member"] and g["name"] != SHARED_GROUP]
    page = lambda: c.get("/api/admin/groups", headers=ops).json()
    with session_factory() as s:
        s.add(Agent(name="ledger", persona="helpful-generalist", model_id="m", status=AgentStatus.READY, group_name="data"))
        role = admin_store.put_role(s, name="Data people", description="", groups=["data"], spec={}, actor="ops@example.com")
        admin_store.put_integration(s, vendor="mcp", name="Acme Tools", base_access="read", credential_ref=None,
                                    spec={"auth": "mcp_server", "groups": ["data", "platform"]}, actor="ops@example.com",
                                    integration_id="acme-tools")
        s.commit()
        role_id = role.id

    # The directory cannot say, then says nothing is assigned: the config's list stands.
    assert group_book.read_once(c.app) is None
    assigned[0] = []
    assert group_book.read_once(c.app) == {}
    assert menu("ops@example.com") == [SHARED_GROUP, "data", "platform"] and page()["kept"] is True
    assert mine("sam@example.com") == ["platform"] and mine("dee@example.com") == ["data"]

    # One platform group is no longer assigned, and one new group is.
    assigned[0] = ["corp_us_platform_all", "corp_us_data_all", "corp_us_support_all"]
    assert group_book.read_once(c.app) == {"added": ["corp_us_support_all"], "gone": ["corp_in_platform_all"]}
    assert mine("sam@example.com") == [] and mine("pat@example.com") == ["platform"]
    assert [d["name"] for d in page()["unplaced"]] == ["corp_us_support_all"] and "support" not in menu("ops@example.com")
    assigned[0] = None
    assert group_book.read_once(c.app) is None and mine("pat@example.com") == ["platform"]

    # The rule places what is waiting; a person can hide the group it made.
    put = lambda path, **body: c.put(f"/api/admin/groups/{path}", headers=ops, json=body)
    assert put("rule", rule={"separator": "_", "part": 3}).status_code == 200
    assert "support" in menu("ops@example.com") and mine("ola@example.com") == ["support"]
    assert put("group", name="support", hidden=True).status_code == 200
    assert "support" not in menu("ops@example.com")
    assert c.get("/api/admin/groups", headers=as_("ola@example.com")).status_code == 403

    # A rename carries the agent and the role; the admins' group keeps its name and its last directory group.
    renamed = put("group", name="data", new_name="analytics")
    assert renamed.status_code == 200 and "note" not in renamed.json()
    assert mine("dee@example.com") == ["analytics"]
    with session_factory() as s:
        assert s.query(Agent).filter_by(name="ledger").one().group_name == "analytics"
        assert [g.group_name for g in s.get(AdminRole, role_id).groups] == ["analytics"]
        # A connection kept to the group is kept to it under its new name.
        assert admin_store.list_integrations(s)[0].spec["groups"] == ["analytics", "platform"]
    assert put("group", name="platform", new_name="core").status_code == 422
    assert put("placement", directory_group="corp_us_platform_all", group="analytics").status_code == 422
    assert put("placement", directory_group="corp_us_support_all", group="analytics").status_code == 200
    assert mine("ola@example.com") == ["analytics"] and "support" not in [g["name"] for g in page()["groups"]]


def test_the_people_page_saves_who_runs_the_room_and_every_replica_follows(tmp_path, fake_storage):
    """Gate (who runs the room): the four lists are saved from the People
    page and kept by the room. A save is in use at once where it was made,
    and wherever else it is read from the store: at the next start, and by
    a replica that follows. A bad entry saves nothing, nobody who is not an
    admin saves, and nobody saves themselves out of the room's admins."""
    from kobo_api import room_people

    c, as_, session_factory = _groups_room(tmp_path, fake_storage, assigned=[None])
    ops, pat, dee = as_("ops@example.com"), as_("pat@example.com"), as_("dee@example.com")
    page = lambda who=ops: c.get("/api/admin/people", headers=who)
    save = lambda who, **lists: c.put("/api/admin/people", headers=who, json=lists)
    assert page().json() == {"admin_groups": ["platform"], "operators": ["ops@example.com"], "reader_groups": [],
                             "slack_operators": [], "kept": False, "sign_in": True, "home_person": ""}
    assert page(dee).status_code == 403 and save(dee, operators=["dee@example.com"]).status_code == 403

    # A bad entry saves nothing, and neither does a save that takes the saver out:
    # pat is an admin through the group, ops only by name.
    assert save(ops, operators=["ops@example.com", "not an email"], admin_groups=["platform"]).status_code == 400
    assert save(ops, operators=["ops@example.com"], admin_groups=["platform", "nobody"]).status_code == 400
    assert save(pat, operators=["ops@example.com"], admin_groups=[]).status_code == 409
    assert save(ops, operators=[], admin_groups=["platform"]).status_code == 409
    assert page().json()["kept"] is False

    # Dee becomes an operator: trimmed, lowercased, said once, and in use on the next request.
    saved = save(ops, operators=["ops@example.com", " Dee@Example.com ", "dee@example.com"], admin_groups=["platform"],
                 reader_groups=["data"])
    assert saved.status_code == 200 and saved.json() == {
        "admin_groups": ["platform"], "operators": ["ops@example.com", "dee@example.com"], "reader_groups": ["data"],
        "slack_operators": [], "kept": True}
    assert page(dee).status_code == 200 and page(dee).json()["kept"] is True
    events = c.get("/api/admin/audit", headers=ops).json()["rows"]
    assert events[0]["summary"] == "Changed operators and reader groups on the People page"

    # A room started from the same settings file reads the kept lists, not the file's.
    started = create_app(session_factory, config=c.app.state.file_config, clients=c.app.state.clients)
    assert c.app.state.file_config.operators == ["ops@example.com"]
    assert started.state.config.operators == ["ops@example.com", "dee@example.com"]

    # A save made on another replica reaches this one when it next follows the store.
    with session_factory() as s:
        room_people.save(s, room_people.checked({"operators": ["ops@example.com"], "admin_groups": ["platform"]}),
                         actor="ops@example.com", before=room_people.current(c.app.state.config))
        s.commit()
    assert page(dee).status_code == 200
    room_people.apply(c.app)
    assert page(dee).status_code == 403 and page().json()["reader_groups"] == []


def test_a_listing_of_the_apps_groups_that_stops_part_way_is_no_answer():
    """Gate (visibility): the groups assigned to the room's app are read to
    the last page or not at all. A page that fails, or a row with no name,
    is no answer, never a shorter list that would take groups away."""
    from kobo_api.groups import OktaAppGroups

    row = lambda name: {"id": "x", "_embedded": {"group": {"profile": {"name": name}}}}
    second = [httpx.Response(200, json=[row("corp_us_data_all")])]

    def directory(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "SSWS fake-token" and request.url.path == "/api/v1/apps/app-1/groups"
        if "after" in request.url.params:
            return second[0]
        return httpx.Response(200, json=[row("corp_us_platform_all")],
                              headers={"link": '<https://directory.example.com/api/v1/apps/app-1/groups?after=p2&limit=200>; rel="next"'})

    source = OktaAppGroups("directory.example.com", "fake-token", "app-1", client=httpx.Client(transport=httpx.MockTransport(directory)))
    assert source.names() == ["corp_us_platform_all", "corp_us_data_all"]
    second[0] = httpx.Response(429, json={"errorCode": "E0000047"})
    assert source.names() is None
    second[0] = httpx.Response(200, json=[{"id": "x"}])
    assert source.names() is None


# --- write access, requested for exactly what it is for ---


def _write_room(tmp_path, fake_storage):
    """A room connected to Google Workspace for reading, whose permission service offers one
    change there (cells of the spreadsheets a request names). `ledger` is owned by
    owner@example.com and managed by manager@example.com; ops@example.com runs the room.
    Answers the client, a sign-in for any address, the permission service and the sessions."""
    from kobo_api.models import GRANT_ROLE_MANAGE

    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    config = Config(workdir=tmp_path / "work", iap_audience=WHOAMI_AUDIENCE, admin_panel=True,
                    operators=["ops@example.com", "agent-ledger@room-project.iam.gserviceaccount.com"],
                    bab_url="http://bab.bab.svc:8080")
    private_key, jwk = _generate_jwk__api_org_status()
    bab = FakeBab(integrations=[{"integration": "gworkspace", "vendor": "gworkspace", "name": "Google Workspace",
                                 "ceiling": ["gworkspace_files_read", "gworkspace_files_write", SHEET_WRITE],
                                 "created_at": "2026-10-29T12:00:00", "updated_at": "2026-10-29T12:00:00"}])
    bab._catalogue["gworkspace"] = GWORKSPACE_SCOPED_CATALOGUE
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                      kubectl=FakeKubectl(), storage=fake_storage)
    clients.bab = bab
    app = create_app(session_factory, config=config, clients=clients, iap_jwks_fetcher=_fetcher__api_org_status(jwk))
    with session_factory() as s:
        s.add(Agent(name="ledger", persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5", skills=[],
                    status=AgentStatus.READY, repo_full_name="example-org/agent-ledger", team="shared",
                    created_by="owner@example.com"))
        s.add(AgentUserGrant(agent_name="ledger", email="manager@example.com", role=GRANT_ROLE_MANAGE))
        s.commit()

    def as_(email):
        return {ASSERTION_HEADER: _sign_whoami(private_key, email=email)}

    return TestClient(app), as_, bab, session_factory


_SHEET_ASK = {"connection": "gworkspace", "shape": SHEET_WRITE, "reason": "Posts the weekly numbers.",
              "scope": {"spreadsheet": [BUDGET_SHEET, FORECAST_SHEET], "range": ["Totals", "Notes!A:B"]}}


def test_write_access_is_asked_for_by_whoever_runs_the_agent_and_never_by_the_agent_itself(tmp_path, fake_storage):
    """Gate (authorization): write access is asked for one change at a time, for exactly what it
    is for. The agent's owner, a person who manages it or a room operator lists the real values,
    checks and files; a person who only sees the agent reads what could be asked for and no
    more; the agent's own account is refused whatever else it was made (here a room operator).
    The permission service's check is passed on as it answered it, a request that is no real
    request is refused in the service's own sentence, and filing writes the audit row. The
    earlier request route refuses a change that is asked for this way, and names the way."""
    from kobo_api.models import AuditLog

    c, as_, bab, session_factory = _write_room(tmp_path, fake_storage)
    base = "/api/agents/ledger/access/write"
    where = {"connection": "gworkspace"}
    values = {**where, "shape": SHEET_WRITE, "dimension": "spreadsheet"}

    # What could be asked for is anyone's to read who sees the agent.
    seen = c.get(f"{base}/options", params=where, headers=as_("stranger@example.com"))
    assert seen.status_code == 200, seen.text
    (option,) = seen.json()["options"]
    assert (option["shape"], option["label"], option["say"], option["offered"], option["why_not"]) == (
        SHEET_WRITE, "Change cells in a Sheet", "Change cells of {range} in {spreadsheet}", True, None)
    assert option["dimensions"] == [{"name": "spreadsheet", "required": True, "values": "listed", "max": 3},
                                    {"name": "range", "required": False, "values": "pattern", "max": 5}]
    whole = c.get(f"{base}/options/{SHEET_WRITE}", params=where, headers=as_("stranger@example.com")).json()
    assert whole["dimensions"][0]["when_absent"] == "every spreadsheet the agent can edit"
    assert whole["does_not_open"] and whole["days"] == {"default": None, "min": 1, "max": 365} and "365" in whole["term"]
    assert c.get(f"{base}/options/nope", params=where, headers=as_("owner@example.com")).status_code == 404
    assert c.get(f"{base}/options", params={"connection": "nope"}, headers=as_("owner@example.com")).status_code == 404

    # The real values, the check and the request: not for a person who only sees the agent,
    # and never for the agent's own account.
    its_own = "agent-ledger@room-project.iam.gserviceaccount.com"
    for email, says in (("stranger@example.com", "Only this agent's owner or a room operator can change it."),
                        (its_own, ("An agent cannot ask for its own write access. Its owner, a person who manages it "
                                   "or a room operator asks."))):
        for refused in (c.get(f"{base}/values", params=values, headers=as_(email)),
                        c.post(f"{base}/check", json=_SHEET_ASK, headers=as_(email)),
                        c.post(f"{base}/requests", json=_SHEET_ASK, headers=as_(email))):
            assert (refused.status_code, refused.json()) == (403, {"error": says}), (email, refused.text)
    assert bab.scoped_calls == [] and bab.requests("all", None, "x") == []

    # Its owner, a manager and an operator may. The values are the service's, by label.
    for email in ("owner@example.com", "manager@example.com", "ops@example.com"):
        listed = c.get(f"{base}/values", params={**values, "search": "budget"}, headers=as_(email))
        assert listed.status_code == 200, listed.text
        assert listed.json() == {"connection": "gworkspace", "shape": SHEET_WRITE, "dimension": "spreadsheet",
                                 "values": [{"value": BUDGET_SHEET, "label": "Budget 2027"}], "truncated": False}
    assert bab.scoped_calls[-1] == ("values", "ops@example.com", {
        "agent": "ledger", "integration": "gworkspace", "shape": SHEET_WRITE, "dimension": "spreadsheet",
        "within": None, "search": "budget"})

    # The check is the permission service's answer, unchanged: a wide request is guided and flagged.
    wide = {**_SHEET_ASK, "scope": {}}
    checked = c.post(f"{base}/check", json=wide, headers=as_("owner@example.com"))
    assert checked.status_code == 200, checked.text
    assert checked.json() == bab._checked("gworkspace", SHEET_WRITE, {}, _SHEET_ASK["reason"], None, None)
    assert checked.json()["ok"] is True and [f["dimension"] for f in checked.json()["flags"]] == ["spreadsheet", None]
    assert checked.json()["suggestions"][0]["values"][0] == {"value": BUDGET_SHEET, "label": "Budget 2027"}
    assert bab.requests("all", None, "x") == []  # a check files nothing

    # What is no real request is refused in the service's own sentence, and the refusal is on record.
    gone = c.post(f"{base}/requests", json={**_SHEET_ASK, "scope": {"spreadsheet": ["1Gone"]}}, headers=as_("owner@example.com"))
    assert (gone.status_code, gone.json()["error"]) == (422, (
        "1Gone is not a spreadsheet this agent's access on gworkspace can change: list them and pick from the list"))

    # Filed: it waits for a reviewer, the answer says so, and the audit row names who asked and for what.
    filed = c.post(f"{base}/requests", json={**wide, "widened_because": "It keeps a sheet in every team's file.", "days": 30},
                   headers=as_("manager@example.com"))
    assert filed.status_code == 201, filed.text
    out = filed.json()
    assert (out["status"], out["said"], out["term"], out["waits"]) == (
        "pending", "Change cells of any sheet in every spreadsheet the agent can edit",
        "30 days from the day it is approved", WRITE_WAITS)
    assert [f["sentence"] for f in out["flags"]] == ["no spreadsheet named: this request is for every spreadsheet the agent can edit"]
    assert bab.grants("ledger", "x") == []  # asking grants nothing
    with session_factory() as s:
        refused, row = s.query(AuditLog).filter_by(action="access.request").order_by(AuditLog.id).all()
        assert (refused.outcome, refused.actor) == ("refused", "owner@example.com")
        assert (row.actor, row.agent_name, row.outcome, row.detail["request_id"], row.detail["kind"]) == (
            "manager@example.com", "ledger", "ok", out["id"], "scoped")
        assert row.summary == ("manager asked for a change for agent ledger on gworkspace: Change cells of any sheet in "
                               "every spreadsheet the agent can edit; pending review (wider than suggested: no "
                               "spreadsheet named)")
    read = c.get(f"{base}/requests/{out['id']}", headers=as_("stranger@example.com")).json()
    assert (read["status"], read["requested_by"], read["reason"], read["decided_by"]) == (
        "pending", "manager@example.com", _SHEET_ASK["reason"], None)
    assert c.get(f"{base}/requests/999", headers=as_("owner@example.com")).status_code == 404

    # The change is never asked for whole: the earlier route refuses it and names the way.
    whole = c.post("/api/agents/ledger/access/requests", headers=as_("owner@example.com"),
                   json={"integration": "gworkspace", "permissions": ["gworkspace_files_read", SHEET_WRITE]})
    assert whole.status_code == 422 and "kobo_list_write_options" in whole.json()["error"], whole.text
    assert whole.json()["error"].startswith("Change cells in a Sheet is a change that is requested for exactly what it is for")
    assert len(bab.requests("all", None, "x")) == 1


def test_a_reviewer_approves_a_change_as_filed_or_narrows_it_and_sets_how_long_it_lasts(tmp_path, fake_storage):
    """Gate (authorization): a scoped request is decided by a person on Admin, Review. The
    reviewer's narrowing (`scope`: values taken away) and term (`days`) reach the permission
    service as given, and only when given; what it refuses about them is said in its own
    sentence; the audit row says what was approved and what the reviewer changed. A waiting
    change is listed with what it is narrowed by, so the page can offer what was left open."""
    from kobo_api.models import AuditLog

    c, as_, bab, session_factory = _write_room(tmp_path, fake_storage)
    ops = as_("ops@example.com")
    file = lambda **more: c.post("/api/agents/ledger/access/write/requests", headers=as_("owner@example.com"),
                                 json={**_SHEET_ASK, **more}).json()["id"]
    first, second = file(days=30), file()

    rows = {r["id"]: r for r in c.get("/api/admin/access/requests", headers=ops).json()["requests"]}
    row = rows[first]
    assert (row["kind"], row["said"], row["note"], row["term"], row["owner"]) == (
        "scoped", "Change cells of Totals and Notes!A:B in Budget 2027 and Forecast", _SHEET_ASK["reason"],
        "30 days from the day it is approved", "owner@example.com")
    assert row["opens"] and row["does_not_open"] and row["scope"]["labels"]["spreadsheet"][BUDGET_SHEET] == "Budget 2027"
    assert [(d["name"], d["values"], d["when_absent"]) for d in row["dimensions"]] == [
        ("spreadsheet", "listed", "every spreadsheet the agent can edit"), ("range", "pattern", "any sheet")]

    # Deciding is the reviewers': the person who asked is not one.
    assert c.post("/api/admin/access/decide", headers=as_("owner@example.com"),
                  json={"ids": [first], "verdict": "approve"}).status_code == 403

    # A reviewer never adds a value: the service's sentence comes back, and nothing is granted.
    added = c.post("/api/admin/access/decide", headers=ops, json={
        "ids": [first], "verdict": "approve", "scope": {"spreadsheet": [BUDGET_SHEET], "range": ["Totals!A1:B2"]}})
    assert (added.status_code, added.json()["error"]) == (
        422, "a reviewer removes values and adds none: Totals!A1:B2 was not asked for as range")
    assert bab.grants("ledger", "x") == []

    # Narrowed and given seven days: both reach the service as sent.
    narrowed = {"spreadsheet": [BUDGET_SHEET], "range": ["Totals"]}
    out = c.post("/api/admin/access/decide", headers=ops,
                 json={"ids": [first], "verdict": "approve", "scope": narrowed, "days": 7}).json()["results"][0]
    assert out["status"] == "approved" and out["outcome"]["narrowed_from"]["where"] == _SHEET_ASK["scope"]
    assert bab.scoped_calls[-1] == ("decide", "ops@example.com", {
        "ids": [first], "verdict": "approve", "reason": None, "scope": narrowed, "days": 7})
    # As filed: neither key is sent, so the request's own scope and term stand.
    c.post("/api/admin/access/decide", headers=ops, json={"ids": [second], "verdict": "approve"})
    assert bab.scoped_calls[-1] == ("decide", "ops@example.com", {"ids": [second], "verdict": "approve", "reason": None})
    # The end that was asked for is cleared with a null, which is not the same as saying nothing.
    third = file(days=30)
    c.post("/api/admin/access/decide", headers=ops, json={"ids": [third], "verdict": "approve", "days": None})
    assert bab.scoped_calls[-1][2] == {"ids": [third], "verdict": "approve", "reason": None, "days": None}

    with session_factory() as s:
        one, two, three = s.query(AuditLog).filter_by(action="access.approve").order_by(AuditLog.id).all()
        assert one.summary == ("Approved a change (Change cells of Totals and Notes!A:B in Budget 2027 and Forecast) "
                               "for ledger on gworkspace; narrowed at review; ends after 7 days")
        assert (one.detail["scope"], one.detail["days"], one.actor) == (narrowed, 7, "ops@example.com")
        assert two.summary == ("Approved a change (Change cells of Totals and Notes!A:B in Budget 2027 and Forecast) "
                               "for ledger on gworkspace")
        assert three.summary.endswith("for ledger on gworkspace; no end date")
    read = c.get(f"/api/agents/ledger/access/write/requests/{first}", headers=as_("owner@example.com")).json()
    assert (read["status"], read["said"], read["decided_by"], read["narrowed_from"]["where"]) == (
        "approved", "Change cells of Totals in Budget 2027", "ops@example.com", _SHEET_ASK["scope"])


def test_an_agents_access_lists_its_approved_and_pending_changes_and_offers_no_tick_for_one(tmp_path, fake_storage):
    """Wire shape (`GET /api/agents/{name}/access`, which the Access tab and `kobo_get_agent_access`
    both read): each connection carries `approved_changes` (a scoped grant in the permission
    service's own line, who approved it and when, its term, its flags and the grant Revoke takes)
    and `pending_changes`. The change itself is never a row to tick, nor is the write permission
    it replaces: a grant of that one, made before changes were scoped, is listed as approved
    before scoped changes and can be revoked like any other."""
    c, as_, bab, _ = _write_room(tmp_path, fake_storage)
    owner, ops = as_("owner@example.com"), as_("ops@example.com")
    file = lambda **more: c.post("/api/agents/ledger/access/write/requests", headers=owner,
                                 json={**_SHEET_ASK, **more}).json()["id"]
    approved = file(scope={"spreadsheet": [BUDGET_SHEET], "range": ["Totals!A1:D50"]}, days=90)
    c.post("/api/admin/access/decide", headers=ops, json={"ids": [approved], "verdict": "approve"})
    waiting = file(scope={}, widened_because="It keeps a sheet in every team's file.")
    bab._grants[40] = {"id": 40, "agent": "ledger", "integration": "gworkspace", "permission": "gworkspace_files_write",
                       "tier": "mutate", "gated": False, "expires_at": "2027-01-10T09:00:00", "granted_by": "ops@example.com",
                       "created_at": "2026-12-11T09:00:00", "request_id": None, "state": "active"}

    page = c.get("/api/agents/ledger/access", headers=owner).json()
    (workspace,) = [v for v in page["vendors"] if v["id"] == "gworkspace"]
    (account,) = workspace["accounts"]
    scoped, legacy = account["approved_changes"]
    assert {k: scoped[k] for k in ("said", "approved_by", "term", "days", "flags", "legacy", "shape", "request_id")} == {
        "said": "Change cells of Totals!A1:D50 in Budget 2027", "approved_by": "ops@example.com",
        "term": "90 days, until 2027-01-27T12:05:00", "days": 90, "flags": [], "legacy": False, "shape": SHEET_WRITE,
        "request_id": approved}
    assert scoped["grant_id"] and scoped["approved_at"] and scoped["expires_at"] == "2027-01-27T12:05:00"
    assert {k: legacy[k] for k in ("grant_id", "said", "approved_by", "term", "legacy", "permission")} == {
        "grant_id": 40, "said": "Approved before scoped changes: Change shared files", "approved_by": "ops@example.com",
        "term": "until 2027-01-10T09:00:00", "legacy": True, "permission": "gworkspace_files_write"}
    (pending,) = account["pending_changes"]
    assert (pending["request_id"], pending["said"], pending["requested_by"], pending["term"]) == (
        waiting, "Change cells of any sheet in every spreadsheet the agent can edit", "owner@example.com", "no end date")
    assert [f["dimension"] for f in pending["flags"]] == ["spreadsheet"]

    # Nothing to tick for either write permission, and neither is counted as a read permission.
    assert account["write"] == [] and account["read"]["individual"] == []
    assert [r["name"] for r in account["read"]["other"]] == ["gworkspace_files_read"]
    # The catalogue still says what each is, for an assistant: a change, and one no longer offered.
    rows = {p["name"]: p for g in workspace["groups"] for p in g["permissions"]}
    assert rows[SHEET_WRITE]["shape"] is True and rows["gworkspace_files_write"]["hidden"] is True

    # Revoke is the route it always was, for a change and for the grant made before.
    assert c.delete(f"/api/agents/ledger/access/grants/{scoped['grant_id']}", headers=owner).status_code == 200
    assert c.delete("/api/agents/ledger/access/grants/40", headers=owner).status_code == 200
    after = c.get("/api/agents/ledger/access", headers=owner).json()
    (left,) = [a for v in after["vendors"] if v["id"] == "gworkspace" for a in v["accounts"]]
    assert left["approved_changes"] == [] and len(left["pending_changes"]) == 1


# --- read access, one switch for each connection ---

_DATADOG_LEVELS = {"vendor": "datadog", "groups": [
    {"name": "Read access", "permissions": [
        {"name": "datadog_all_read", "tier": "read", "level": "all", "label": "Everything",
         "description": "Monitors and dashboards. Nothing is changed in Datadog.",
         "covers": ["datadog_monitors_read", "datadog_dashboards_read"]},
        {"name": "datadog_area_monitors_read", "tier": "read", "level": "area", "label": "Monitors",
         "description": "Monitors and their status", "covers": ["datadog_monitors_read"]},
        {"name": "datadog_monitors_read", "tier": "read", "description": "Monitors", "hidden": True},
        {"name": "datadog_dashboards_read", "tier": "read", "description": "Dashboards", "hidden": True},
        # Read-tier and no part of read access: the level does not cover it. And read no tool uses.
        {"name": "datadog_logs_read", "tier": "read", "label": "Logs", "description": "Log search"},
        {"name": "datadog_slos_read", "tier": "read", "label": "SLOs", "description": "Service level objectives"}]},
    {"name": "Monitors", "permissions": [
        {"name": "datadog_monitors_mute", "tier": "mutate", "label": "Mute monitors", "description": "Mute and unmute"}]}],
    "tiers": [{"name": "read", "lease_seconds": 3600, "validity_days": None},
              {"name": "mutate", "lease_seconds": 3600, "validity_days": 30}]}


def test_read_access_is_one_switch_for_each_connection(tmp_path, fake_storage):
    """Gate (authorization) and wire shape (`PUT` and `DELETE /api/agents/{name}/access/read`, and
    `read_access` on each connection of `GET /api/agents/{name}/access`): read means read. On
    asks, in one request for a reviewer, for the vendor's `all` read level and nothing else; off
    revokes every read permission the switch stands for in one call and leaves the rest alone:
    write, and a read-tier permission the level does not cover, which is a row of `other` asked
    for by itself. Read held for one part shows as part, and on asks for the rest. Each press is one
    audit row that names what changed. The agent's owner, a person who manages it or a room
    operator may; a person who only sees the agent may not."""
    from kobo_api.models import AuditLog

    c, as_, bab, session_factory = _write_room(tmp_path, fake_storage)
    owner, ops, manager = as_("owner@example.com"), as_("ops@example.com"), as_("manager@example.com")
    bab._catalogue["datadog"] = _DATADOG_LEVELS
    every = [p["name"] for g in _DATADOG_LEVELS["groups"] for p in g["permissions"]]
    bab.put_integration("datadog", "datadog", {"name": "Datadog"}, every, "ops@example.com")

    def account():
        page = c.get("/api/agents/ledger/access", headers=owner).json()
        return next(a for v in page["vendors"] for a in v["accounts"] if a["id"] == "datadog")

    def approve():
        ids = [r["id"] for r in bab.requests("pending", "ledger", "ops@example.com")]
        assert c.post("/api/admin/access/decide", headers=ops, json={"ids": ids, "verdict": "approve"}).status_code == 200

    on = lambda who: c.put("/api/agents/ledger/access/read", headers=who, json={"connection": "datadog"})
    off = lambda who: c.delete("/api/agents/ledger/access/read", headers=who, params={"connection": "datadog"})
    whole = ["datadog_all_read"]

    # Off: what on would ask for, and what read is here in the catalogue's own words.
    switch = account()["read_access"]
    assert (switch["state"], switch["asks"], switch["waiting"], switch["held"]) == ("off", whole, False, [])
    assert switch["covers"] == "Monitors and dashboards. Nothing is changed in Datadog."
    assert [(r["name"], r["status"]) for r in account()["other"]] == [
        ("datadog_logs_read", "available"), ("datadog_slos_read", "no_tool")]
    assert [r["name"] for r in account()["write"]] == ["datadog_monitors_mute"]

    # A person who only sees the agent turns nothing on or off.
    assert on(as_("stranger@example.com")).status_code == 403 and off(as_("stranger@example.com")).status_code == 403
    assert bab.requests("pending", "ledger", "ops@example.com") == []

    # On is one request, decided in Review like one a person ticked; a second press asks nothing.
    pressed = on(owner)
    assert pressed.status_code == 200, pressed.text
    assert (pressed.json()["changed"], pressed.json()["requested"], pressed.json()["status"]) == (True, whole, "pending")
    (asked,) = bab.requests("pending", "ledger", "ops@example.com")
    assert (asked["integration"], asked["permissions"], asked["requested_by"]) == ("datadog", whole, "owner@example.com")
    switch = account()["read_access"]
    assert (switch["state"], switch["asks"], switch["waiting"], switch["requested_by"]) == (
        "waiting", [], True, "owner@example.com")
    assert on(owner).json()["changed"] is False and len(bab.requests("pending", "ledger", "ops@example.com")) == 1
    approve()
    assert (account()["read_access"]["state"], account()["read_access"]["asks"]) == ("on", [])

    # A read-tier permission outside the level is asked for by name, and does not move the switch.
    c.post("/api/agents/ledger/access/requests", headers=owner,
           json={"integration": "datadog", "permissions": ["datadog_logs_read"], "note": None})
    assert (account()["read_access"]["state"], account()["read_access"]["waiting"]) == ("on", False)
    approve()
    assert account()["other"][0]["status"] == "granted" and len(account()["read_access"]["held"]) == 1

    # Off takes back the level in one call, as the manager, and leaves write and the rest alone.
    bab._grants[40] = {"id": 40, "agent": "ledger", "integration": "datadog", "permission": "datadog_monitors_mute",
                       "tier": "mutate", "gated": False, "expires_at": None, "granted_by": "ops@example.com",
                       "created_at": "2026-12-11T09:00:00", "request_id": None, "state": "active"}
    released = off(manager)
    assert released.status_code == 200, released.text
    assert (released.json()["changed"], released.json()["revoked"]) == (True, whole)
    assert bab.revoked_for[-1:] == ["manager@example.com"]
    assert [g["permission"] for g in bab.grants("ledger", "ops@example.com") if g["integration"] == "datadog"] == [
        "datadog_logs_read", "datadog_monitors_mute"]
    assert account()["read_access"]["state"] == "off" and off(manager).json() == {
        "agent": "ledger", "connection": "datadog", "changed": False, "revoked": []}

    # Read for one part, asked for by name as before, shows as part; on asks for all of it.
    c.post("/api/agents/ledger/access/requests", headers=owner,
           json={"integration": "datadog", "permissions": ["datadog_area_monitors_read"], "note": None})
    approve()
    switch = account()["read_access"]
    assert (switch["state"], switch["part"], switch["asks"]) == ("part", ["Monitors"], whole)
    assert on(owner).json()["requested"] == whole
    approve()
    assert account()["read_access"]["state"] == "on"

    # A ceiling with no read permission: nothing to turn on, said in a sentence.
    bab.put_integration("datadog", "datadog", {"name": "Datadog"}, ["datadog_monitors_mute"], "ops@example.com")
    assert off(owner).json()["changed"] is True
    switch = account()["read_access"]
    assert (switch["state"], switch["asks"], switch["why_not"]) == ("off", [], "This connection allows no read access.")
    refused = on(owner)
    assert (refused.status_code, refused.json()["error"]) == (409, "This connection allows no read access.")

    with session_factory() as s:
        rows = [r for r in s.query(AuditLog).order_by(AuditLog.id).all() if (r.detail or {}).get("read_access")]
    assert [(r.action, r.detail["read_access"], r.detail["permissions"]) for r in rows] == [
        ("access.request", "on", whole),
        ("access.revoke", "off", whole),
        ("access.request", "on", whole),
        ("access.revoke", "off", ["datadog_area_monitors_read", *whole]),
    ]
    assert rows[0].summary == ("owner turned read access on for agent ledger on datadog: asked for "
                               "datadog_all_read; pending review")
    assert rows[1].summary == "manager turned read access off for agent ledger on datadog: revoked datadog_all_read"


# --- how write is asked for, one connection at a time ---


def _offered_whole(catalogue: dict) -> dict:
    """A vendor's catalogue as the permission service's next release gives it: no whole
    write permission is `hidden` there any more; a connection says how write is asked for."""
    import copy

    tree = copy.deepcopy(catalogue)
    for group in tree["groups"]:
        for permission in group["permissions"]:
            if permission.get("tier") != "read":
                permission["hidden"] = False
    return tree


_MCP_SCOPED = {"vendor": "mcp", "groups": [{"name": "Tools", "permissions": [
    {"name": "mcp_tools_read", "tier": "read", "label": "Use its read tools", "description": "Call the tools it marks read-only"},
    {"name": "mcp_tools_write", "tier": "mutate", "label": "Use every tool", "description": "Call every tool it lists"},
    {"name": "mcp_tools_call", "tier": "mutate", "label": "Call named tools", "shape": True,
     "description": "Call the tools a request names"}]}], "tiers": _TIERS}


def test_write_access_is_listed_on_the_tab_or_asked_through_an_assistant_as_each_connection_says(tmp_path, fake_storage):
    """Gate (authorization) and wire shape (`PUT /api/admin/integrations/{id}/write-access`,
    `write_access` on a row of `GET /api/admin/integrations`, `write_by` on each connection of
    `GET /api/agents/{name}/access`): how write is asked for is the connection's own setting, held
    by the permission service. `choice`: the vendor's whole write permissions are rows of `write`
    and are requested by name. `assistant`: none is listed, a request for one is refused in a
    sentence that names the write options and never reaches the service, and one granted earlier
    reads as an approved line that can still be revoked. A room admin changes it, on the rules
    route with the connection's two rules sent back as listed; null follows the vendor's default.
    There is nothing to choose at a vendor with no change to ask for, nor in front of a
    permission service that does not say: that room goes by the catalogue, as before."""
    from kobo_api.models import AuditLog

    c, as_, bab, session_factory = _write_room(tmp_path, fake_storage)
    owner, ops = as_("owner@example.com"), as_("ops@example.com")
    hidden = bab._catalogue["gworkspace"]
    bab._catalogue["gworkspace"] = _offered_whole(hidden)
    bab.knows_write = True
    bab.put_integration("datadog", "datadog", {"name": "Datadog"}, ["datadog_monitors_read"], "ops@example.com")
    bab._integrations[0]["spec"] = {"tool_rules": {"default": ["gworkspace_files_read"], "tools": {}}}
    whole = "gworkspace_files_write"

    def account():
        page = c.get("/api/agents/ledger/access", headers=owner).json()
        return next(a for v in page["vendors"] for a in v["accounts"] if a["id"] == "gworkspace")

    ask = lambda: c.post("/api/agents/ledger/access/requests", headers=owner,
                         json={"integration": "gworkspace", "permissions": [whole], "note": "Files the weekly report."})
    setting = lambda who, way: c.put("/api/admin/integrations/gworkspace/write-access", headers=who, json={"write": way})
    listed = lambda: {r["id"]: r.get("write_access") for r in c.get("/api/admin/integrations", headers=ops).json()["integrations"]}

    # Not a cloud: on the tab by default. The whole write permission is a row, asked for by name,
    # and a narrower change is still there to ask for.
    here = account()
    assert (here["write_by"], [r["name"] for r in here["write"]]) == ("choice", [whole])
    assert listed() == {"gworkspace": {"by": "choice", "set": None, "default": "choice"}, "datadog": None}
    options = c.get("/api/agents/ledger/access/write/options", params={"connection": "gworkspace"}, headers=owner).json()
    assert (options["write_by"], [o["shape"] for o in options["options"]]) == ("choice", [SHEET_WRITE])
    assert ask().status_code == 201
    c.post("/api/admin/access/decide", headers=ops, json={"ids": [1], "verdict": "approve"})
    here = account()
    assert [(r["name"], r["status"]) for r in here["write"]] == [(whole, "granted")] and here["approved_changes"] == []

    # Only a room admin says otherwise. The rules route carries the two rules as they were listed.
    assert setting(owner, "assistant").status_code == 403 and bab.write_puts == []
    changed = setting(ops, "assistant")
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"id": "gworkspace", "write_access": {"by": "assistant", "set": "assistant", "default": "choice"}}
    assert bab.write_puts == [("gworkspace", "assistant")]
    assert bab.rules_puts[-1] == ("gworkspace", {"default": ["gworkspace_files_read"], "tools": {}}, None, "ops@example.com")
    assert listed()["gworkspace"]["by"] == "assistant"

    # Through an assistant: nothing whole is listed, the grant made before is an approved line with
    # its Revoke, and a request for the whole permission is refused here, in a sentence.
    here = account()
    assert (here["write_by"], here["write"], here["read_write"]) == ("assistant", [], None)
    (kept,) = here["approved_changes"]
    assert (kept["said"], kept["legacy"], kept["permission"]) == ("Approved as a whole permission: Change shared files", True, whole)
    before = len(bab.requests("all", "ledger", "ops@example.com"))
    refused = ask()
    assert refused.status_code == 422 and "kobo_list_write_options" in refused.json()["error"]
    assert refused.json()["error"].startswith("Change shared files is not requested whole on gworkspace")
    assert len(bab.requests("all", "ledger", "ops@example.com")) == before
    assert c.get("/api/agents/ledger/access/write/options", params={"connection": "gworkspace"},
                 headers=owner).json()["write_by"] == "assistant"
    assert c.delete(f"/api/agents/ledger/access/grants/{kept['grant_id']}", headers=owner).status_code == 200

    # Null follows the vendor again. A value that is neither, and a body without the key, change nothing.
    assert setting(ops, None).json()["write_access"] == {"by": "choice", "set": None, "default": "choice"}
    assert setting(ops, "sometimes").status_code == 422
    assert c.put("/api/admin/integrations/gworkspace/write-access", headers=ops, json={}).status_code == 422
    assert bab.write_puts == [("gworkspace", "assistant"), ("gworkspace", None)]

    # Nothing to choose at a vendor with no change to ask for through an assistant.
    none = c.put("/api/admin/integrations/datadog/write-access", headers=ops, json={"write": "assistant"})
    assert none.status_code == 409 and "nothing to choose" in none.json()["error"]

    with session_factory() as s:
        rows = s.query(AuditLog).filter_by(action="integration.write_access").order_by(AuditLog.id).all()
    assert [(r.summary, r.actor) for r in rows] == [
        ("Set write access on Google Workspace to be asked for through an assistant, one change at a time", "ops@example.com"),
        ("Set write access on Google Workspace to be asked for on the agent's Access tab (the vendor's default)",
         "ops@example.com")]

    # A permission service that does not say: no setting to show or save, and the room goes by
    # the catalogue as it did, where the whole write permission is marked as no longer offered.
    bab.knows_write, bab._catalogue["gworkspace"] = False, hidden
    assert listed() == {"gworkspace": None, "datadog": None}
    older = setting(ops, "assistant")
    assert older.status_code == 409 and "newer version" in older.json()["error"]
    assert (account()["write_by"], account()["write"]) == ("assistant", [])
    assert "write_by" not in c.get("/api/agents/ledger/access/write/options", params={"connection": "gworkspace"},
                                   headers=owner).json()


def test_a_connected_mcp_server_is_one_choice_of_no_access_read_only_or_read_and_write(tmp_path, fake_storage):
    """Wire shape (`read_write` on a connection of `GET /api/agents/{name}/access`): a connection
    whose whole offer is one read and one write permission says where the agent stands as one
    choice of three. Read only is the Read switch's request, read and write is one request for
    both permissions, each waits for review, and whoever may ask may take it back. A server
    connected for reading alone has no such choice: its switch stands."""
    c, as_, bab, _ = _write_room(tmp_path, fake_storage)
    owner, ops = as_("owner@example.com"), as_("ops@example.com")
    bab.knows_write, bab._catalogue["mcp"] = True, _MCP_SCOPED
    both = ["mcp_tools_read", "mcp_tools_write"]
    bab.put_integration("tickets", "mcp", {"name": "Tickets"}, [*both, "mcp_tools_call"], "ops@example.com")

    def server():
        page = c.get("/api/agents/ledger/access", headers=owner).json()
        (row,) = [v for v in page["vendors"] if v["id"] == "mcp:tickets"]
        return row["accounts"][0]

    def approve():
        ids = [r["id"] for r in bab.requests("pending", "ledger", "ops@example.com")]
        assert c.post("/api/admin/access/decide", headers=ops, json={"ids": ids, "verdict": "approve"}).status_code == 200

    level = server()["read_write"]
    assert (server()["write_by"], level["held"], level["waiting"], level["asks_read"], level["write"]["name"]) == (
        "choice", "none", None, ["mcp_tools_read"], "mcp_tools_write")

    # Read only: the switch's own request. It waits, and the person who asked takes it back.
    assert c.put("/api/agents/ledger/access/read", headers=owner, json={"connection": "tickets"}).status_code == 200
    level = server()["read_write"]
    assert (level["held"], level["waiting"], level["requested_by"], level["can_take_back"]) == (
        "none", "read", "owner@example.com", True)
    (asked,) = level["requests"]
    assert c.post(f"/api/agents/ledger/access/requests/{asked['id']}/withdraw", headers=owner, json={}).status_code == 200
    assert (server()["read_write"]["held"], server()["read_write"]["waiting"]) == ("none", None)

    # Read and write: one request for both, decided in Review like any other.
    assert c.post("/api/agents/ledger/access/requests", headers=owner,
                  json={"integration": "tickets", "permissions": both, "note": None}).status_code == 201
    level = server()["read_write"]
    assert (level["held"], level["waiting"], len(level["requests"]), level["write"]["status"]) == (
        "none", "read_write", 1, "pending")
    approve()
    level = server()["read_write"]
    assert (level["held"], level["waiting"], level["write"]["status"]) == ("read_write", None, "granted")

    # Back to read only is a revoke of the write permission, with no review.
    assert c.delete(f"/api/agents/ledger/access/grants/{level['write']['grant_id']}", headers=owner).status_code == 200
    assert server()["read_write"]["held"] == "read"

    # A server connected for reading alone offers no write: the switch says it, as before.
    bab.put_integration("tickets", "mcp", {"name": "Tickets"}, ["mcp_tools_read", "mcp_tools_call"], "ops@example.com")
    assert server()["read_write"] is None and server()["read_access"]["state"] == "on"
    assert [(r["name"], r["status"]) for r in server()["write"]] == [("mcp_tools_write", "not_permitted")]


def test_a_connections_write_setting_outlasts_a_save_of_the_connection(session__admin_store):
    """Gate (integrity): the room's row keeps how write is asked for where a room admin set it,
    through a save of the connection that says nothing of it. The permission service's copy is
    replaced by such a save, so the pass that keeps a connection's rules current sends the
    choice again, once, beside the rules as they stand."""
    from kobo_api import admin_integrations
    session = session__admin_store
    spec = {"auth": "google_workspace"}
    row = admin_store.put_integration(session, vendor="gworkspace", name="Google Workspace", base_access="write",
                                      credential_ref=None, spec=spec, actor="ops@example.com", integration_id="gworkspace")
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail="live")
    session.commit()
    ceiling = ["gworkspace_files_read", "gworkspace_files_write", SHEET_WRITE]
    bab = FakeBab(integrations=[{"integration": "gworkspace", "vendor": "gworkspace", "name": "Google Workspace",
                                 "ceiling": ceiling, "spec": {"name": "Google Workspace"}}])
    bab._catalogue["gworkspace"] = _offered_whole(GWORKSPACE_SCOPED_CATALOGUE)
    bab.knows_write = True
    clients = SimpleNamespace(liminal_admin=None, bab=bab)

    assert admin_integrations.set_write_way(session, clients, integration_id="gworkspace", write="assistant",
                                            actor="ops@example.com")["set"] == "assistant"
    assert session.get(type(row), "gworkspace").spec["write_by"] == "assistant"

    # The connection is saved again, here and at the service, with nothing said of the setting.
    admin_store.put_integration(session, vendor="gworkspace", name="Google Workspace", base_access="write",
                                credential_ref=None, spec=spec, actor="ops@example.com", integration_id="gworkspace")
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail="live")
    bab.put_integration("gworkspace", "gworkspace", {"name": "Google Workspace"}, ceiling, "ops@example.com")
    assert session.get(type(row), "gworkspace").spec["write_by"] == "assistant"
    assert bab.integrations("x")[0]["write_set"] is None

    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 1
    assert bab.write_puts == [("gworkspace", "assistant"), ("gworkspace", "assistant")]
    assert (bab.integrations("x")[0]["write"], bab.integrations("x")[0]["write_set"]) == ("assistant", "assistant")
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 0 and len(bab.write_puts) == 2


def test_a_custom_change_is_marked_from_its_option_to_its_review(tmp_path, fake_storage):
    """Wire shape: an option the permission service marks `custom` (a change no described option
    covers, asked for by naming exactly what it opens) says so in `kobo_list_write_options` and
    `kobo_get_write_option`, and a request filed through it reaches Admin, Review marked `custom`.
    An option and a request that are not say false."""
    c, as_, bab, _ = _write_room(tmp_path, fake_storage)
    owner, ops = as_("owner@example.com"), as_("ops@example.com")
    base, where = "/api/agents/ledger/access/write", {"connection": "gworkspace"}
    review = lambda: c.get("/api/admin/access/requests", headers=ops).json()["requests"]

    assert c.get(f"{base}/options", params=where, headers=owner).json()["options"][0]["custom"] is False
    assert c.post(f"{base}/requests", headers=owner, json=_SHEET_ASK).status_code == 201
    assert [r["custom"] for r in review()] == [False]

    bab.shape_book[SHEET_WRITE]["custom"] = True
    assert c.get(f"{base}/options", params=where, headers=owner).json()["options"][0]["custom"] is True
    assert c.get(f"{base}/options/{SHEET_WRITE}", params=where, headers=owner).json()["custom"] is True
    assert [r["custom"] for r in review()] == [True]


REVIEW_IN = "github_pulls_review_in"
# GitHub's review change as a permission service with carried changes describes it. `rules`
# is the fake's own: the tools of GitHub's server a scope opens.
REVIEW_IN_SHAPE = {
    "vendor": "github", "rules": [{"tool": "add_issue_comment"}, {"tool": "pull_request_review_write"}],
    "shape": REVIEW_IN, "label": "Review pull requests in a repository",
    "description": "Comment on and review pull requests in the repositories a request names",
    "say": "Comment on and review pull requests in {repo}", "does_not_open": ["Any other repository."],
    "dimensions": [{"name": "repo", "about": "The repositories the agent may comment and review in.", "required": True,
                    "values": "listed", "max": 3, "wildcard": "refused", "when_absent": "every repository in the agent's set",
                    "example": "acme/infra"}],
    "days": {"default": None, "min": 1, "max": 365},
}


def test_an_approved_change_reaches_its_tools_only_where_the_service_holds_it_and_loses_them_when_it_ends(
        tmp_path, fake_storage, monkeypatch):
    """Gate (authorization): a change approved for one scope on GitHub earns the gateway scope
    that fronts the tools it opens, on the write target, and nothing more. Only where the
    permission service carries that target: on the first gateway nothing would hold a call to
    the scope, so the agent's grant is left as it is and its access answer says so. Where the
    service carries the target and does not sign yet, the tools that write words a person reads
    stay closed, and the answer names them with why. Once it signs, the worker's pass gives the
    reach with nobody pressing anything, an approval gives it in the same request, a revoke
    takes it back in the same request, and a change that runs out loses it on the next pass.
    The agent's own access note says the change, and what this room keeps closed of it."""
    import yaml as _yaml

    from kobo_api import admin_integrations, gateway_lane, room_notes
    c, h, bab, github, admin = _github_room(tmp_path, fake_storage)
    github._extra_clone_files["bundle/agent.yaml"] = _BARE_AGENT_YAML.replace(", github.*]", "]")
    plain = GatewayGrant(issuer="cabal-core", persona="ledger", scopes=("x:read",), allowed_handlers=("scratchpad",))
    admin.grants[("cabal-core", "ledger")] = plain
    bab._integrations.append({"integration": "github-ledger", "vendor": "github", "kind": "account", "parent": "github",
                              "ceiling": [*GITHUB_LEVELS, REVIEW_IN], "spec": {"repositories": ["acme/infra"]}})
    bab._catalogue["github"]["groups"][0]["permissions"].append(
        {"name": REVIEW_IN, "label": REVIEW_IN_SHAPE["label"], "tier": "mutate", "shape": True, "hidden": False,
         "description": REVIEW_IN_SHAPE["description"]})
    bab.shape_book[REVIEW_IN] = REVIEW_IN_SHAPE
    bab.scope_listing[(REVIEW_IN, "repo")] = [{"value": "acme/infra", "label": "acme/infra"}]
    with c.app.state.session_factory() as s:
        row = admin_store.put_integration(
            s, vendor="github", name="GitHub", base_access="read", credential_ref=None, actor="ops@example.com",
            spec={"auth": admin_integrations.GITHUB_AUTH, "identity": {"app_id": "1", "installation_id": "151256501"}})
        admin_store.set_integration_state(s, row.id, state=admin_store.STATE_APPLIED, detail="live")
        s.commit()

    def approve(**more) -> int:
        asked = c.post("/api/agents/ledger/access/write/requests", headers=h, json={
            "connection": "github-ledger", "shape": REVIEW_IN, "reason": "Reviews the infra pull requests.",
            "scope": {"repo": ["acme/infra"]}, **more})
        assert asked.status_code == 201, asked.text
        decided = c.post("/api/admin/access/decide", headers=h, json={"ids": [asked.json()["id"]], "verdict": "approve"})
        assert decided.json()["results"][0]["status"] == "approved", decided.text
        return next(g["id"] for g in bab.grants("ledger", "x") if g["request_id"] == asked.json()["id"])

    def account() -> dict:
        page = c.get("/api/agents/ledger/access", headers=h).json()
        (found,) = [a for v in page["vendors"] if v["id"] == "github" for a in v["accounts"]]
        return found

    def grant() -> GatewayGrant | None:
        return admin.grants.get(("cabal-core", "ledger"))

    # The first gateway alone: the change is approved and reaches nothing, and the answer says why.
    first = approve()
    assert grant() == plain and github.pushes == []
    here = account()
    assert here["change_reach"] == {"ask_on": "github-ledger", "held": False, "closed": [], "notes": [
        admin_integrations.CHANGE_NOT_HELD.format(name="GitHub")]}
    (change,) = here["approved_changes"]
    assert change["said"] == "Comment on and review pull requests in acme/infra" and change["reach"]["held"] is False
    # A reviewer is told the same before approving: a waiting request says what it would reach here.
    waiting = c.post("/api/agents/ledger/access/write/requests", headers=h, json={
        "connection": "github-ledger", "shape": REVIEW_IN, "reason": "Reviews.", "scope": {"repo": ["acme/infra"]}}).json()["id"]
    review = {r["id"]: r for r in c.get("/api/admin/access/requests", headers=h).json()["requests"]}
    assert review[waiting]["reach"] == {"held": False, "closed": [], "notes": [
        admin_integrations.CHANGE_NOT_HELD.format(name="GitHub")]}
    c.post("/api/admin/access/decide", headers=h, json={"ids": [waiting], "verdict": "deny", "reason": "asked twice"})

    # The service carries the target and does not sign yet: both tools of the change stay closed.
    _signs(monkeypatch, session_factory=c.app.state.session_factory)
    bab.lists_rules = False
    assert gateway_lane._heal_ready_agents(c.app) == [] and grant() == plain
    here = account()
    assert here["change_reach"]["held"] is True and here["change_reach"]["notes"] == []
    unsigned = admin_integrations.CHANGE_UNSIGNED.format(name="GitHub")
    assert here["change_reach"]["closed"] == [{"tool": tool, "why": unsigned} for tool in (
        "add_issue_comment", "pull_request_review_write", "create_pull_request")]
    assert here["approved_changes"][0]["reach"] == {"held": True, "notes": [], "closed": [
        {"tool": "add_issue_comment", "why": unsigned}, {"tool": "pull_request_review_write", "why": unsigned}]}
    with c.app.state.session_factory() as s:
        lanes = gateway_lane.current(s, c.app.state.clients)
    note = room_notes.access_md(SimpleNamespace(repo_full_name=None), bab.grants("ledger", "x"),
                                room_notes.read_book(bab, lanes=lanes), [])
    assert ("Comment on and review pull requests in acme/infra (not open in this room yet: `add_issue_comment`, "
            "`pull_request_review_write`).") in note
    assert room_notes.HOW_CHANGES_WORK in note and room_notes.CHANGE_NOT_OPEN in note

    # It signs: the worker's pass gives the reach, and the agent's bundle admits the target's tools.
    bab.lists_rules = True
    assert gateway_lane._heal_ready_agents(c.app) == ["ledger"]
    assert (grant().scopes, grant().allowed_handlers) == (("github:review", "x:read"), ("github-mcp-write", "scratchpad"))
    assert _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"] == [
        "colleagues.list_colleagues", "github-mcp-write.*"]
    assert account()["change_reach"]["closed"] == [] and account()["approved_changes"][0]["reach"]["closed"] == []
    with c.app.state.session_factory() as s:
        signed = room_notes.read_book(bab, lanes=gateway_lane.current(s, c.app.state.clients))
    assert "not open in this room" not in room_notes.access_md(SimpleNamespace(repo_full_name=None),
                                                                bab.grants("ledger", "x"), signed, [])

    # Revoked: the reach goes in the same request.
    github._extra_clone_files["bundle/agent.yaml"] = github.pushed_file("bundle/agent.yaml")
    assert c.delete(f"/api/agents/ledger/access/grants/{first}", headers=h).status_code == 200
    assert grant() == plain
    assert _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"] == ["colleagues.list_colleagues"]

    # Approved again: the reach is there when the approval answers. Then it runs out: the next pass takes it back.
    github._extra_clone_files["bundle/agent.yaml"] = github.pushed_file("bundle/agent.yaml")
    second = approve(days=7)
    assert (grant().scopes, grant().allowed_handlers) == (("github:review", "x:read"), ("github-mcp-write", "scratchpad"))
    bab._grants[second]["state"] = "expired"
    github._extra_clone_files["bundle/agent.yaml"] = github.pushed_file("bundle/agent.yaml")
    assert gateway_lane._heal_ready_agents(c.app) == ["ledger"] and grant() == plain
    assert _yaml.safe_load(github.pushed_file("bundle/agent.yaml"))["tools"]["allow"] == ["colleagues.list_colleagues"]


def test_what_a_change_reaches_is_read_off_the_target_the_service_carries_and_a_tool_no_scope_earns_stays_closed(
        session__admin_store, monkeypatch):
    """Gate (authorization): a change is never read as a permission held whole, so one in a Jira
    project brings no read lane with it. Where the permission service carries Atlassian's target
    the change earns the scope its tools sit behind; creating and commenting sit behind a scope
    no permission earns until the service signs, so they stay closed and are named. A change on
    a connected MCP server earns the scope of the tools it names, or of every tool when it names
    none. With no target the service carries there is no reach at all. An agent's access names
    the connection a change is asked for on, which on GitHub is the agent's own repository set,
    and says what has to happen first where none can be asked for. And the tool rules the
    service is sent name only permissions that are held whole."""
    from datetime import datetime

    from kobo_api import admin_integrations, gateway_lane
    from kobo_api.bab import whole_permissions
    from kobo_api.gateway_lane import Change
    from kobo_api.models import AdminIntegration
    github, atlassian, _ = _signing_rows()
    server = AdminIntegration(id="acme-tools", vendor="mcp", name="Acme Tools", base_access="write", state="applied",
                              spec={"auth": "mcp_server", "url": "https://tools.acme.test/mcp",
                                    "tools": {"read": ["get_order"], "write": ["refund_order"]}})
    for row in (github, atlassian, server):
        row.created_by, row.created_at, row.updated_at = "ops@example.com", datetime(2026, 12, 22), datetime(2026, 12, 22)
    session__admin_store.add_all([github, atlassian, server])
    session__admin_store.commit()
    jira = ("createJiraIssue", "addOrEditJiraIssueComment", "editJiraIssue", "transitionJiraIssue")
    whole, created = (Change("atlassian", "atlassian_jira_project_write", "atlassian", tools) for tools in (jira, jira[:1]))
    named, every = (Change("mcp:acme-tools", "mcp_tools_call", "acme-tools", tools) for tools in (("refund_order",), ("*",)))

    def lanes():
        return gateway_lane.Lanes(cards=gateway_lane.parse_cards(GATEWAY_CARDS), known=True,
                                  servers=gateway_lane.server_parts("acme-tools"),
                                  changes=admin_integrations.change_targets(session__admin_store))

    # The first gateway alone: no reach, and no read lane either.
    assert admin_integrations.change_targets(session__admin_store) == ()
    assert [lanes().change_lane(change) for change in (whole, named, every)] == [None, None, None]
    assert admin_integrations.change_reach(atlassian, lanes())["held"] is False

    # Carried, not signed: editing and moving an issue open, creating and commenting stay closed.
    _signs(monkeypatch)
    held = lanes()
    assert held.closed_tools("atlassian", jira) == ["createJiraIssue", "addOrEditJiraIssueComment"]
    assert held.change_lane(whole) == gateway_lane.Lane(
        scopes=("atlassian:jira-write", "atlassian:read"), handlers=("atlassian",), allow=("atlassian.*",))
    assert held.change_lane(created) is None
    assert [c["tool"] for c in admin_integrations.change_reach(atlassian, held)["closed"]] == [
        "createJiraIssue", "addOrEditJiraIssueComment"]
    assert held.change_lane(named) == gateway_lane.Lane(
        scopes=("acme-tools:write",), handlers=("acme-tools-mcp",), allow=("acme-tools-mcp.*",))
    assert held.change_lane(every).scopes == ("acme-tools:read", "acme-tools:write")

    # Signed: every tool of the Jira change opens, behind the same one scope.
    _signs(monkeypatch, confirmed=(atlassian,))
    admin_store.put_setting(session__admin_store, admin_integrations.SIGNED_KEY,
                            {"connections": {"atlassian": admin_integrations.sign_rules(atlassian)}}, actor="room", recorded=False)
    session__admin_store.commit()
    signed = lanes()
    assert signed.closed_tools("atlassian", jira) == [] and signed.change_lane(created) == signed.change_lane(whole)
    assert admin_integrations.change_reach(atlassian, signed) == {"held": True, "closed": [], "notes": []}

    # An agent's access says where a change is asked for, and what has to happen first where it cannot be yet.
    offers = [{"name": "Changes", "permissions": [{"name": "a_change", "tier": "mutate", "shape": True}]}]
    no_set, by_set, tools = (a["change_reach"] for v in admin_integrations.with_change_reach(session__admin_store, [
        {"id": "github", "groups": offers, "accounts": [
            {"id": "github", "connected": True, "has_repo_set": False, "repositories": []},
            {"id": "github-ledger", "connected": True, "has_repo_set": True, "repositories": ["acme/infra"]}]},
        {"id": "mcp:acme-tools", "groups": offers, "accounts": [{"id": "acme-tools", "connected": True}]},
    ], signed, [], []) for a in v["accounts"])
    assert (no_set["ask_on"], no_set["notes"]) == (None, [admin_integrations.CHANGE_NO_SET.format(name="GitHub")])
    assert (by_set["ask_on"], by_set["held"], by_set["notes"]) == ("github-ledger", True, [])
    # A server connected before the room passed its tool list on: a request cannot name a tool yet.
    assert (tools["ask_on"], tools["notes"]) == ("acme-tools", [admin_integrations.CHANGE_NO_TOOL_LIST.format(name="Acme Tools")])

    # A grant made for a scope travels as a change; the rules name only what is held whole.
    bab = FakeBab(integrations=[{"integration": "atlassian", "vendor": "atlassian", "ceiling": []}])
    bab._catalogue["atlassian"] = {"vendor": "atlassian", "tiers": [], "groups": [{"name": "Jira", "permissions": [
        {"name": "atlassian_jira_issues_read", "tier": "read"}, {"name": "atlassian_jira_issues_write", "tier": "mutate"},
        {"name": "atlassian_jira_project_write", "tier": "mutate", "shape": True}]}]}
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "atlassian", "permission": "atlassian_jira_project_write",
                      "state": "active", "kind": "scoped", "opens": [{"tool": tool, "arguments": [], "line": tool} for tool in jira]}
    assert gateway_lane.held_permissions(bab, "ledger", "x") == [whole]
    offered = whole_permissions(bab, "atlassian", "x")
    assert offered == ["atlassian_jira_issues_read", "atlassian_jira_issues_write"]
    rules = admin_integrations.service_spec(atlassian, offered, signed)["tool_rules"]
    assert rules["default"] == offered and rules["tools"]["createJiraIssue"] == ["atlassian_jira_issues_write"]


# --- the last slice: a request taken back, a change tool's scope, Google Cloud's change account ---

def test_a_waiting_request_is_taken_back_by_whoever_filed_it_or_may_ask_and_never_reads_as_denied(tmp_path, fake_storage):
    """Gate (authorization) and wire shape (`POST /api/agents/{name}/access/requests/{id}/withdraw`,
    `kobo_withdraw_write_request`): the permission service takes a withdrawal from any console
    caller, so the room checks who asks. The person who filed the request may, and so may whoever
    may file one for the agent: its owner, a person who manages it, a room operator. A person who
    only sees the agent may not, and the agent's own account never, whatever else it was made
    (here a room operator). It works for a write request and for the request a Read switch
    filed. The request then reads `withdrawn`, with who took it back, on Review, on the Access tab
    and in `kobo_get_write_request`; it is never denied, nothing is granted, and one audit row
    says what was taken back. Only a request that still waits can be. In front of a permission
    service with no such route the access answer offers nothing and the route says so."""
    from kobo_api import main
    from kobo_api.models import AuditLog

    c, as_, bab, session_factory = _write_room(tmp_path, fake_storage)
    owner, ops, manager = as_("owner@example.com"), as_("ops@example.com"), as_("manager@example.com")
    stranger, itself = as_("stranger@example.com"), as_("agent-ledger@room-project.iam.gserviceaccount.com")
    bab._catalogue["datadog"] = _DATADOG_LEVELS
    bab.put_integration("datadog", "datadog", {"name": "Datadog"},
                        [p["name"] for g in _DATADOG_LEVELS["groups"] for p in g["permissions"]], "ops@example.com")
    take_back = lambda rid, who, **body: c.post(f"/api/agents/ledger/access/requests/{rid}/withdraw", headers=who, json=body)

    def account(who, connection):
        page = c.get("/api/agents/ledger/access", headers=who).json()
        return next(a for v in page["vendors"] for a in v["accounts"] if a["id"] == connection)

    change = c.post("/api/agents/ledger/access/write/requests", headers=owner, json=_SHEET_ASK).json()["id"]
    (waiting,) = account(owner, "gworkspace")["pending_changes"]
    assert (waiting["request_id"], waiting["can_take_back"]) == (change, True)
    assert account(stranger, "gworkspace")["pending_changes"][0]["can_take_back"] is False

    # Not theirs to take back: a person who only sees the agent, and the agent itself.
    assert take_back(change, stranger).status_code == 403
    refused = take_back(change, itself)
    assert (refused.status_code, refused.json()["error"]) == (
        403, "An agent cannot take back a request made for it. Its owner, a person who manages it or a room operator does.")
    assert take_back(9999, owner).status_code == 404 and bab.withdrawals == []

    # A person who manages the agent takes back what its owner filed.
    taken = take_back(change, manager, reason="Asked for the wrong sheet.")
    assert taken.status_code == 200, taken.text
    assert {k: taken.json()[k] for k in ("id", "status", "connection", "kind", "requested_by", "decided_by", "reason")} == {
        "id": change, "status": "withdrawn", "connection": "gworkspace", "kind": "scoped",
        "requested_by": "owner@example.com", "decided_by": "manager@example.com", "reason": "Asked for the wrong sheet."}
    assert bab.withdrawals == [(change, "Asked for the wrong sheet.", "manager@example.com")]
    assert bab.grants("ledger", "x") == [] and account(owner, "gworkspace")["pending_changes"] == []
    read = c.get(f"/api/agents/ledger/access/write/requests/{change}", headers=owner).json()
    assert (read["status"], read["decided_by"], read["decision_reason"]) == (
        "withdrawn", "manager@example.com", "Asked for the wrong sheet.")
    assert c.get("/api/admin/access/requests", headers=ops).json()["requests"] == []
    (listed,) = c.get("/api/admin/access/requests", params={"status": "all"}, headers=ops).json()["requests"]
    assert (listed["id"], listed["status"], listed["decided_by"]) == (change, "withdrawn", "manager@example.com")
    again = take_back(change, owner)
    assert (again.status_code, again.json()["error"]) == (
        409, f"request {change} is withdrawn: only a request that is still waiting can be taken back")

    # The person who filed a request takes it back, though they no longer run the agent.
    filed = bab.request("ledger", "gworkspace", ["gworkspace_files_read"], None, "stranger@example.com")["id"]
    assert take_back(filed, as_("someone@example.com")).status_code == 403
    assert take_back(filed, stranger).json()["status"] == "withdrawn"

    # The Read switch's own request: the switch says which, and goes back to off.
    assert c.put("/api/agents/ledger/access/read", headers=owner, json={"connection": "datadog"}).json()["changed"] is True
    switch = account(owner, "datadog")["read_access"]
    (asked,) = switch["requests"]
    assert (switch["state"], asked["requested_by"], switch["can_take_back"]) == ("waiting", "owner@example.com", True)
    assert account(stranger, "datadog")["read_access"]["can_take_back"] is False
    assert take_back(asked["id"], owner).json()["kind"] == "standing"
    switch = account(owner, "datadog")["read_access"]
    assert (switch["state"], switch["requests"], switch["can_take_back"], switch["asks"]) == (
        "off", [], False, ["datadog_all_read"])

    # A permission service from before the route: nothing is offered, and the route says why.
    bab.withdraw_route = False
    older = c.post("/api/agents/ledger/access/write/requests", headers=owner, json=_SHEET_ASK).json()["id"]
    assert account(owner, "gworkspace")["pending_changes"][0]["can_take_back"] is False
    said = take_back(older, owner)
    assert (said.status_code, said.json()["error"]) == (404, main.TAKE_BACK_NEEDS_NEWER)
    assert [r["status"] for r in bab.requests("all", "ledger", "x") if r["id"] == older] == ["pending"]

    with session_factory() as s:
        rows = s.query(AuditLog).filter_by(action="access.withdraw").order_by(AuditLog.id).all()
    assert [(r.target_id, r.outcome) for r in rows] == [(str(change), "ok"), (str(filed), "ok"), (str(asked["id"]), "ok")]
    assert rows[0].summary == ("manager took back a change (Change cells of Totals and Notes!A:B in Budget 2027 and Forecast) "
                               "for agent ledger on gworkspace, asked by owner@example.com")
    assert rows[2].summary == "owner took back a request for datadog_all_read for agent ledger on datadog"


def test_the_scope_of_a_tool_that_only_changes_things_is_earned_by_a_change_in_force_and_by_nothing_else():
    """Gate (authorization): the permission service's Google Cloud and Azure toolsets put their one
    tool that changes things behind a scope of its own (`gcp:write`, `azure:write`). Which change
    a call may make is decided on each call, so the card may name no permission for that tool
    (`*`), or it may name the changes. Either way the scope is earned by a change approved for a
    scope and still in force on the vendor, and by nothing held whole: a read permission, a level
    that covers it. A change that runs out gives it up. A tool that names `*` behind the card's
    own scope opens for any permission of its vendor, as it always did."""
    from kobo_api import gateway_lane
    from kobo_api.gateway_lane import Change, Lanes, parse_cards

    def card(vendor: str, named: list[str]) -> dict:
        return _card(vendor, vendor, f"{vendor}:read", [
            ("read", {"permissions": ["*"], "risk": "low"}),
            ("change", {"permissions": named, "risk": "write", "required_scope": f"{vendor}:write"})])

    for vendor in ("gcp", "azure"):
        shape, read, write = f"{vendor}_dns_records_change", (f"{vendor}:read",), f"{vendor}:write"
        for named in (["*"], [shape, f"{vendor}_custom_change"]):
            lanes = Lanes(cards=parse_cards([card(vendor, named)]), known=True)
            assert [lanes.lane_for(vendor, p).scopes for p in (f"{vendor}_compute_read", f"{vendor}_all_read")] == [read, read]
            earned = lanes.change_lane(Change(vendor, shape, "example-prod"))
            assert (earned.scopes, earned.handlers, earned.allow) == ((*read, write), (vendor,), (f"{vendor}.*",))
            # The room manages the scope, so an agent that stops earning it loses it.
            assert write in lanes.managed_scopes

    # Read off what the agent holds in the permission service: a read grant, then a change, then one that ran out.
    lanes = Lanes(cards=parse_cards([card("gcp", ["*"])]), known=True)
    bab = FakeBab(integrations=[{"integration": "example-prod", "vendor": "gcp", "ceiling": ["gcp_compute_read"]}])
    bab._catalogue["gcp"] = GCP_CATALOGUE
    bab._grants[1] = {"id": 1, "agent": "ledger", "integration": "example-prod", "permission": "gcp_compute_read",
                      "state": "active"}
    scopes = lambda: {s for lane in gateway_lane.held_lanes(bab, "ledger", "x", lanes=lanes) for s in lane.scopes}
    assert scopes() == {"gcp:read"}
    bab._grants[2] = {"id": 2, "agent": "ledger", "integration": "example-prod", "permission": "gcp_dns_records_change",
                      "state": "active", "kind": "scoped", "opens": [{"service": "dns", "method": "POST", "path": "x"}]}
    assert scopes() == {"gcp:read", "gcp:write"}
    bab._grants[2]["state"] = "expired"
    assert scopes() == {"gcp:read"}
    del bab._grants[1]
    assert scopes() == set()

    # A tool that names `*` behind its card's scope is any permission's, whatever its risk.
    aws = _lanes().lane_for("aws", "aws_inventory_read")
    assert (aws.scopes, aws.handlers) == (("aws:read",), ("aws",))


def test_a_google_cloud_project_names_the_service_account_its_changes_run_as(tmp_path, fake_storage):
    """Gate (authorization) and wire shape: a Google Cloud project may name the service account its
    approved changes run as, at connect and afterwards without connecting again
    (`PUT /api/admin/integrations/{id}/change-account`). It is an email of a service account or
    it is refused and nothing is saved. The permission service is sent it as
    `change_service_account` beside what it already holds: the ceiling, the parent and the
    account reads act as stay as they were, and the probe that reads the project never names it.
    A project that names none is described to the service exactly as before. The Integrations
    page asks for it only where the service offers a change on Google Cloud (`gcp_changes`)."""
    bab = _gcp_bab()
    client, headers = _access_client(tmp_path, fake_storage, bab=bab)
    changes = "changes@example-prod-1234.iam.gserviceaccount.com"
    body = {"vendor": "gcp", "name": "Example prod", "base_access": "read", "auth": "gcp_identity",
            "identity": {"project": GCP_PROJECT}}
    named = lambda account: {**body, "identity": {**body["identity"], "change_service_account": account}}
    held = lambda: {i["integration"]: i for i in bab.integrations("x")}

    refused = client.post("/api/admin/integrations", json=named("dana@example.com"), headers=headers)
    assert refused.status_code == 409 and "service account's email address" in refused.json()["error"]
    assert bab.integrations("x") == [] and bab.gcp_probes == []
    org = {**body, "name": "example-platform", "auth": "gcp_parent",
           "identity": {"parent_resource": "folders/123", "change_service_account": changes}}
    assert "named on a project" in client.post("/api/admin/integrations", json=org, headers=headers).json()["error"]

    row = client.post("/api/admin/integrations", json=named(changes), headers=headers).json()
    assert row["state"] == "applied" and row["spec"]["change_service_account"] == changes
    assert row["state_detail"].endswith(f"; approved changes run as {changes}")
    assert bab.gcp_probes == [{"project": GCP_PROJECT, "service_account": None}]
    assert held()["example-prod"]["spec"] == {"project": GCP_PROJECT, "service_account": None, "name": "Example prod",
                                               "change_service_account": changes}

    # A project picked under a folder is connected with none, and is given one afterwards.
    org["identity"].pop("change_service_account")
    assert client.post("/api/admin/integrations", json=org, headers=headers).status_code == 201
    client.post("/api/admin/integrations/example-platform/accounts/connect", json={"projects": ["example-data-5678"]},
                headers=headers)
    before = held()["example-data-5678"]
    assert before["spec"] == {"project": "example-data-5678", "service_account": None, "name": "Example data"}
    edit = lambda account: client.put("/api/admin/integrations/example-data-5678/change-account", headers=headers,
                                      json={"service_account": account})
    assert edit("not-an-account").status_code == 409 and held()["example-data-5678"]["spec"] == before["spec"]
    data = "changes@example-data-5678.iam.gserviceaccount.com"
    saved = edit(data)
    assert saved.status_code == 200, saved.text
    assert saved.json()["spec"]["change_service_account"] == data and saved.json()["state"] == "applied"
    after = held()["example-data-5678"]
    assert after["spec"] == {**before["spec"], "change_service_account": data}
    assert (after["ceiling"], after["parent"]) == (before["ceiling"], "example-platform") and len(bab.gcp_probes) == 2
    # Cleared: the service is told of the project as it was before it named one.
    cleared = edit("")
    assert "change_service_account" not in cleared.json()["spec"] and held()["example-data-5678"]["spec"] == before["spec"]
    assert cleared.json()["state_detail"].endswith("; no service account for changes is named")
    assert client.put("/api/admin/integrations/example-platform/change-account", headers=headers,
                      json={"service_account": data}).status_code == 409

    # The page asks for the account only where the service offers a change on Google Cloud.
    setup = lambda: client.get("/api/admin/integrations", headers=headers).json()["gcp_changes"]
    assert setup() is False
    bab._catalogue["gcp"] = {**GCP_CATALOGUE, "groups": [*GCP_CATALOGUE["groups"], {"name": "Changes", "permissions": [
        {"name": "gcp_dns_records_change", "tier": "mutate", "shape": True}]}]}
    assert setup() is True


def test_a_connected_servers_tools_reach_the_permission_service_on_the_rules_pass_with_nobody_connecting_it_again(
        session__admin_store):
    """Data integrity: a change that names tools is picked from the list the permission service
    keeps for the server (`spec.tools`). A server connected before the room passed that list on
    has none there. The pass that keeps the rules current sends it, by name, from the room's own
    row, on the same write as the rules; the row then says the list was sent, and an agent's
    access stops saying a request cannot name a tool. A list the service already keeps is not
    sent again. A service from before it took the list on that route is sent none and the access
    answer still says so. An app that issues its own tokens has no list to send."""
    from datetime import datetime

    from kobo_api import admin_integrations, gateway_lane
    from kobo_api.models import AdminIntegration
    session = session__admin_store
    listed = {"read": ["get_order", "search_orders"], "write": ["refund_order"]}
    server = AdminIntegration(id="acme-tools", vendor="mcp", name="Acme Tools", base_access="write", state="applied",
                              spec={"auth": "mcp_server", "url": "https://tools.acme.test/mcp", "tools": listed})
    app = AdminIntegration(id="acme-app", vendor="mcp", name="Acme App", base_access="read", state="applied",
                           spec={"auth": "mcp_server", "url": "https://app.acme.test/mcp", "sign_in": "identity"})
    for row in (server, app):
        row.created_by, row.created_at, row.updated_at = "ops@example.com", datetime(2026, 12, 22), datetime(2026, 12, 22)
    session.add_all([server, app])
    session.commit()

    class _Clients:
        liminal_admin = None

    def room(**older) -> tuple[FakeBab, _Clients]:
        bab = FakeBab(integrations=[{"integration": i, "vendor": "mcp", "ceiling": ["mcp_tools_read", "mcp_tools_write"],
                                     "spec": {}} for i in ("acme-tools", "acme-app")], catalogue=LEASED_CATALOGUE)
        for key, value in older.items():
            setattr(bab, key, value)
        clients = _Clients()
        clients.bab = bab
        return bab, clients

    def note() -> list[str]:
        offers = [{"name": "Changes", "permissions": [{"name": "mcp_tools_call", "tier": "mutate", "shape": True}]}]
        lanes = gateway_lane.Lanes(known=True, servers=gateway_lane.server_parts("acme-tools"),
                                   changes=(gateway_lane.ChangeTarget("acme-tools", "acme-tools-mcp", "acme-tools:write"),))
        (vendor,) = admin_integrations.with_change_reach(session, [
            {"id": "mcp:acme-tools", "groups": offers, "accounts": [{"id": "acme-tools", "connected": True}]}], lanes, [], [])
        return vendor["accounts"][0]["change_reach"]["notes"]

    unsent = [admin_integrations.CHANGE_NO_TOOL_LIST.format(name="Acme Tools")]

    # A service from before the route took the list: the rules go, the list does not.
    older, clients = room(lists_tools=False)
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 1
    assert older.tools_puts == [] and "tools" not in older.integrations("x")[1]["spec"]
    assert "tools_sent" not in server.spec and note() == unsent

    # The service lists each connection's tools: the list rides the write, once.
    bab, clients = room()
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 1
    assert bab.tools_puts == [("acme-tools", listed)] and len(bab.rules_puts) == 1
    kept = {i["integration"]: i for i in bab.integrations("x")}
    assert kept["acme-tools"]["tools"] == listed and kept["acme-app"]["tools"] is None
    session.expire_all()
    assert session.get(AdminIntegration, "acme-tools").spec["tools_sent"] is True and note() == []
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 0 and len(bab.tools_puts) == 1
    # The server lists another tool on a later connect: the room's row is what the service is sent.
    row = session.get(AdminIntegration, "acme-tools")
    row.spec = {**row.spec, "tools": {**listed, "write": ["refund_order", "tag_order"]}}
    session.commit()
    assert admin_integrations.reconcile_targets(session, clients)["rules"] == 1
    assert bab.tools_puts[-1] == ("acme-tools", {**listed, "write": ["refund_order", "tag_order"]})


def test_the_write_options_answer_says_where_a_change_is_asked_for_as_the_agents_access_does(tmp_path, fake_storage):
    """Wire shape (`GET /api/agents/{name}/access/write/options`, `kobo_list_write_options`): the
    permission service is asked for the agent (`?agent=`) and the answer carries `ask_on`, the
    connection to name from here on. It is the id the agent's access gives as an account's
    `change_reach.ask_on`: the agent's own repository set on GitHub, whichever of the two ids
    the options were asked with, null where the agent has no set yet, and the connection itself
    anywhere else. A permission service that does not say leaves it out."""
    from kobo_api import admin_integrations
    c, h, bab, _, _ = _github_room(tmp_path, fake_storage)
    bab._catalogue["github"]["groups"][0]["permissions"].append(
        {"name": REVIEW_IN, "label": REVIEW_IN_SHAPE["label"], "tier": "mutate", "shape": True, "hidden": False,
         "description": REVIEW_IN_SHAPE["description"]})
    bab.shape_book[REVIEW_IN] = REVIEW_IN_SHAPE
    with c.app.state.session_factory() as s:
        row = admin_store.put_integration(
            s, vendor="github", name="GitHub", base_access="read", credential_ref=None, actor="ops@example.com",
            spec={"auth": admin_integrations.GITHUB_AUTH, "identity": {"app_id": "1", "installation_id": "151256501"}})
        admin_store.set_integration_state(s, row.id, state=admin_store.STATE_APPLIED, detail="live")
        s.commit()

    def options(connection: str) -> dict:
        answer = c.get("/api/agents/ledger/access/write/options", params={"connection": connection}, headers=h)
        assert answer.status_code == 200, answer.text
        return answer.json()

    def reach() -> str | None:
        page = c.get("/api/agents/ledger/access", headers=h).json()
        (account,) = [a for v in page["vendors"] if v["id"] == "github" for a in v["accounts"]]
        return account["change_reach"]["ask_on"]

    # No repository set yet: nowhere to ask, and both say so.
    none = options("github")
    assert (none["ask_on"], none["options"][0]["ask_on"], none["options"][0]["offered"]) == (None, None, False)
    assert "has no set of its own" in none["options"][0]["why_not"] and reach() is None

    bab._integrations.append({"integration": "github-ledger", "vendor": "github", "kind": "account", "parent": "github",
                              "ceiling": [*GITHUB_LEVELS, REVIEW_IN], "spec": {"repositories": ["acme/infra"]}})
    on_connection, on_set = options("github"), options("github-ledger")
    assert on_connection["ask_on"] == on_set["ask_on"] == reach() == "github-ledger"
    assert on_connection["options"][0]["ask_on"] == "github-ledger" and "ask_on" not in on_set["options"][0]
    assert on_set["options"][0]["offered"] is True
    whole = c.get(f"/api/agents/ledger/access/write/options/{REVIEW_IN}", params={"connection": "github"}, headers=h).json()
    assert whole["ask_on"] == "github-ledger"

    # A permission service from before it took the agent: no word of it, and the access answer is as it was.
    bab.shapes_know_agent = False
    assert "ask_on" not in options("github") and reach() == "github-ledger"
