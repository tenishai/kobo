"""The packaged user guide: its files follow the two loader rules, the house
copy rules hold, and the two read surfaces (HTTP, MCP) serve the same text."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from kobo_api.composer import BundleSpec, compose
from kobo_api.guide import _PACKAGE_GUIDE_DIR, GuideError, find_section, load_guide
from kobo_api.main import create_app
from kobo_api.namegen import _FALLBACK_NAMES
from kobo_api.steps import StagedSkill

EXPECTED_ORDER = [
    "quick-start",
    "before-you-start",
    "create-your-first-agent",
    "the-agent-page",
    "talk-to-it-and-teach-it",
    "secrets-and-variables",
    "slack",
    "access-and-groups",
    "the-harness",
    "agents-talking-to-agents",
    "personas",
    "from-your-own-assistant",
    "what-kobo-is",
    "running-your-own-code",
    "glossary",
    "custom-app-mcp-access",
]


def test_packaged_guide_reads_in_order_with_titles_and_summaries():
    sections = load_guide()
    assert [s.id for s in sections] == EXPECTED_ORDER
    for section in sections:
        assert section.title and section.title[0].isupper()
        assert section.summary and len(section.summary) < 200
        assert section.body.strip()
        assert not section.body.startswith("#"), section.id


def test_guide_copy_follows_the_house_rules():
    """No em dashes, and the words the room's own pages avoid (cluster,
    kubernetes, pod, container, kubectl) stay out of a user's guide except
    where 'cluster' is said once to say the user never touches it."""
    forbidden = re.compile(r"\b(kubernetes|kubectl|pods?|yaml|namespace)\b", re.IGNORECASE)
    for path in sorted(_PACKAGE_GUIDE_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert "—" not in text, f"em dash in {path.name}"
        hits = [m.group(0) for m in forbidden.finditer(text)]
        # The Secrets section says "pods go down and come back" on purpose:
        # that is what a restart is, and hiding the word would mislead.
        allowed = {"secrets-and-variables": {"pods"}}
        stem = path.stem[3:]
        assert {h.lower() for h in hits} <= allowed.get(stem, set()), (path.name, hits)


def test_every_section_the_guide_cross_references_exists():
    """Sections refer to each other by quoted title; each must resolve."""
    titles = {s.title for s in load_guide()}
    body = "\n".join(s.body for s in load_guide())
    for quoted in re.findall(r'See "([^"]+)"', body):
        assert quoted in titles, quoted


def test_the_room_note_agents_are_given_follows_the_guide_and_stays_small():
    """What every agent is told about the room (`kobo_api.room_notes`) is the
    guide in short: the same house rules, every section it sends an owner to
    exists, nothing sits above the first heading (the runtime keeps a note
    one `##` heading at a time and drops what comes before), and it stays
    small enough that it never crowds an agent's own skills out of recall."""
    from kobo_api.room_notes import ROOM_MD_PATH, room_md

    text = room_md()
    assert "—" not in text
    assert not re.search(r"\b(kubernetes|kubectl|pods?|yaml|namespace)\b", text, re.IGNORECASE)
    assert text.startswith("## ") and len(ROOM_MD_PATH.read_bytes()) < 8000
    titles = {s.title for s in load_guide()}
    cited = re.findall(r'The guide\'s section is "([^"]+)"', text)
    assert cited and set(cited) <= titles, set(cited) - titles


def test_loader_refuses_a_file_that_breaks_the_rules(tmp_path):
    (tmp_path / "01-good.md").write_text("# Good\n\nBody.\n", encoding="utf-8")
    (tmp_path / "02-bad.md").write_text("No heading first\n", encoding="utf-8")
    with pytest.raises(GuideError, match="02-bad.md"):
        load_guide(tmp_path)


def test_guide_routes_serve_the_packaged_text(session_factory, config):
    with TestClient(create_app(session_factory, config=config, clients=None)) as client:
        index = client.get("/api/guide")
        assert index.status_code == 200
        sections = index.json()["sections"]
        assert [s["id"] for s in sections] == EXPECTED_ORDER
        assert all({"id", "title", "summary", "body"} <= set(s) for s in sections)

        one = client.get("/api/guide/slack")
        assert one.status_code == 200
        assert one.json()["body"] == find_section("slack").body

        assert client.get("/api/guide/nope").status_code == 404
        # A renamed page is still found by the id it had (links people were sent).
        assert client.get("/api/guide/for-app-owners").json()["id"] == "custom-app-mcp-access"

def test_the_custom_app_section_shows_a_rooms_own_values_and_example_ones_anywhere_else(session_factory, config):
    """The text block an app's owner copies a trust rule from: example values as
    packaged (what the repository and a room with no permission service show),
    the room's own issuer and subject where its permission service has a signed
    identity, and example values again where it has none."""
    from types import SimpleNamespace

    from kobo_api.guide import (
        APP_ACCESS_SECTION,
        EXAMPLE_AUDIENCE,
        EXAMPLE_ISSUER,
        EXAMPLE_NOTE,
        EXAMPLE_SUBJECT,
        ROOM_NOTE,
    )
    from tests.fakes import FakeBab

    packaged = find_section(APP_ACCESS_SECTION).body
    block = f"```\nIssuer: {EXAMPLE_ISSUER}\nSubject: {EXAMPLE_SUBJECT}\nAudience: {EXAMPLE_AUDIENCE}\n"
    assert block in packaged and EXAMPLE_NOTE in packaged
    with TestClient(create_app(session_factory, config=config, clients=None)) as client:
        assert client.get(f"/api/guide/{APP_ACCESS_SECTION}").json()["body"] == packaged

        client.app.state.clients = SimpleNamespace(bab=FakeBab(integrations=[]))
        shown = client.get(f"/api/guide/{APP_ACCESS_SECTION}").json()["body"]
        assert "```\nIssuer: https://accounts.google.com\nSubject: 102000000000000000000\n" in shown
        assert ROOM_NOTE in shown and EXAMPLE_NOTE not in shown and EXAMPLE_ISSUER not in shown
        assert f"Audience: {EXAMPLE_AUDIENCE}" in shown  # no fixed audience: each app's token address is it
        listed = {s["id"]: s["body"] for s in client.get("/api/guide").json()["sections"]}
        assert listed[APP_ACCESS_SECTION] == shown and listed["slack"] == find_section("slack").body

        unsigned = FakeBab(integrations=[])
        unsigned.signed_identity = False
        client.app.state.clients = SimpleNamespace(bab=unsigned)
        assert client.get(f"/api/guide/{APP_ACCESS_SECTION}").json()["body"] == packaged


def test_the_assistant_section_shows_the_rooms_own_address_on_the_page_and_through_the_tool(
    session_factory, config, tmp_path
):
    """The address a person adds to their assistant: an example as packaged
    (what the repository and a room that serves no assistant show), and the
    room's own where it serves one. The page and the `kobo_guide` tool show
    the same text, and the section covers the three ways a room knows a
    person."""
    import asyncio
    from types import SimpleNamespace

    from mcp.server.fastmcp import Context
    from mcp.shared.context import RequestContext

    from kobo_api.guide import (
        ASSISTANT_SECTION,
        EXAMPLE_ASSISTANT_NOTE,
        EXAMPLE_ASSISTANT_URL,
        ROOM_ASSISTANT_NOTE,
    )
    from kobo_api.mcp import coverage

    packaged = find_section(ASSISTANT_SECTION).body
    assert f"```\n{EXAMPLE_ASSISTANT_URL}\n```" in packaged and EXAMPLE_ASSISTANT_NOTE in packaged
    for case in ("The room has no sign-in and runs on your own computer.", "You sign in to the room.",
                 "Your organisation's sign-in."):
        assert f"- **{case}**" in packaged, case
    assert "`claude mcp add --transport http kobo`" in packaged
    assert "add a remote MCP server with this address" in packaged

    def through_the_tool(app, request) -> str:
        ctx = Context(request_context=RequestContext(
            request_id="r", meta=None, session=None, lifespan_context=None, request=request,
        ))
        tools = coverage.tool_server(app)._tool_manager
        return asyncio.run(tools.call_tool("kobo_guide", {"section": ASSISTANT_SECTION}, context=ctx))["body"]

    # A room that serves no assistant: the example, on both.
    with TestClient(create_app(session_factory, config=config, clients=None)) as client:
        assert client.get(f"/api/guide/{ASSISTANT_SECTION}").json()["body"] == packaged
        assert through_the_tool(client.app, None) == packaged

    # A room with no sign-in, opened on its own machine: its own address, on both.
    home = config.model_copy(update={"allow_unauthenticated": True})
    with TestClient(create_app(session_factory, config=home, clients=None), base_url="http://localhost:8080") as client:
        shown = client.get(f"/api/guide/{ASSISTANT_SECTION}").json()["body"]
        assert "```\nhttp://localhost:8080/mcp\n```" in shown
        assert ROOM_ASSISTANT_NOTE in shown and EXAMPLE_ASSISTANT_NOTE not in shown and EXAMPLE_ASSISTANT_URL not in shown
        listed = {s["id"]: s["body"] for s in client.get("/api/guide").json()["sections"]}
        assert listed[ASSISTANT_SECTION] == shown
        asked_on = SimpleNamespace(headers={"host": "localhost:8080"}, url=SimpleNamespace(scheme="http"))
        assert through_the_tool(client.app, asked_on) == shown
        # Opened from another machine, where the server does not answer: the example again.
        elsewhere = client.get(f"/api/guide/{ASSISTANT_SECTION}", headers={"host": "homeserver:8080"})
        assert elsewhere.json()["body"] == packaged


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


def test_compose_colleagues_md_instruction_copy_has_no_em_dashes(tmp_path):
    """House rule: Compose colleagues md instruction copy has no em dashes."""
    dest = tmp_path / "out"
    spec = _make_spec(colleagues=[
        {"name": "ward", "team": "infra-engineering", "purpose_tags": [], "capability": "x"},
    ])

    compose(spec, dest)

    text = (dest / "bundle" / "knowledge" / "colleagues.md").read_text()
    assert "—" not in text


# --- from test_persona_templates.py ---


TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "kobo_api" / "templates" / "personas"


# Product and vendor names a built-in persona must never carry. Names the
# room's operator does not want in templates either (their own company,
# their clients) come from PERSONA_BLOCKLIST_EXTRA, comma-separated, so this
# public file never has to name them.
BLOCKLIST = (
    *(w.strip().lower() for w in os.environ.get("PERSONA_BLOCKLIST_EXTRA", "").split(",") if w.strip()),
    "tenishai",
    "kobo",
    "gojira",
    "daedalus",
    "cabal",
    "liminal",
    "limenal",
    "techne",
    "sero",
    "noto",
    "kaminos",
    "okta",
    "google",
    "microsoft",
    "amazon",
    "anthropic",
    "claude",
)


MAX_LINES = 200


MAX_BYTES = 49152


ALL_FILES = sorted(TEMPLATES_DIR.glob("*.md"))


def _ids(paths):
    return [p.stem for p in paths]


@pytest.mark.parametrize("path", ALL_FILES, ids=_ids(ALL_FILES))
def test_no_company_client_or_product_names(path):
    """House rule: No company client or product names."""
    text = path.read_text().lower()
    hits = [w for w in BLOCKLIST if re.search(rf"\b{re.escape(w)}\b", text)]
    assert hits == []


@pytest.mark.parametrize("path", ALL_FILES, ids=_ids(ALL_FILES))
def test_inside_the_render_ceiling(path):
    """House rule: Inside the render ceiling."""
    text = path.read_text()
    assert len(text.splitlines()) < MAX_LINES
    assert len(text.encode("utf-8")) < MAX_BYTES


# --- from test_namegen.py ---


# The SDD vendor-name deny list itself (repo root, outside the api/
# subproject) — read dynamically rather than spelling out any vendor name
# literally in this file, so the pool-hygiene check below stays meaningful
# without itself becoming a vendor-scan false positive.
_VENDOR_NAMES_PATH = Path(__file__).resolve().parents[2] / ".superpowers" / "sdd" / "vendor-names.txt"


def test_fallback_pool_has_at_least_five_and_no_vendor_names():
    """House rule: Fallback pool has at least five and no vendor names."""
    assert len(_FALLBACK_NAMES) >= 5
    # No vendor/company names anywhere in the curated pool.
    lowered = {name.lower() for name in _FALLBACK_NAMES}
    if _VENDOR_NAMES_PATH.is_file():
        vendor_names = {
            line.strip().lower()
            for line in _VENDOR_NAMES_PATH.read_text().splitlines()
            if line.strip()
        }
        assert not (lowered & vendor_names)


# --- the CI workflows ---


ROOT = Path(__file__).resolve().parents[2]


def _workflows() -> dict[str, dict]:
    return {
        path.name: yaml.safe_load(path.read_text())
        for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    }


def test_every_job_runs_on_a_github_hosted_runner():
    """A public repository runs strangers' pull requests: every job names a
    GitHub-hosted image outright, never a variable that could point at our own runner."""
    seen = 0
    for name, doc in _workflows().items():
        for job, body in (doc.get("jobs") or {}).items():
            if str(body.get("uses", "")).startswith("./.github/workflows/"):
                continue  # runs another workflow of this repository, checked on its own
            runs_on = body.get("runs-on")
            assert isinstance(runs_on, str) and runs_on.startswith("ubuntu-"), (
                f"{name}:{job} runs on {runs_on!r}, not a GitHub-hosted image"
            )
            seen += 1
    assert seen, "no job found: the workflow layout changed, update this test"


def test_the_ci_check_needs_every_other_ci_job():
    """The branch rules require one check, `ci`: it must wait on every job in ci.yml,
    and run even when one of them failed, or a red job could merge."""
    jobs = _workflows()["ci.yml"]["jobs"]
    assert sorted(jobs["ci"]["needs"]) == sorted(set(jobs) - {"ci"})
    assert "always()" in str(jobs["ci"]["if"])


def test_pypi_publishes_only_a_tag_and_runs_nothing_beside_the_token():
    """The package goes to PyPI from a tag only, by Trusted Publishing, from a job that
    holds the upload token and runs no script: build and check dependencies come from
    PyPI unpinned, so they run in the release job, which can't mint that token."""
    doc = _workflows()["release.yml"]
    assert set(doc[True]) == {"push", "workflow_dispatch"} and doc[True]["push"] == {"tags": ["v*"]}
    jobs = doc["jobs"]
    oidc = [name for name, job in jobs.items() if (job.get("permissions") or {}).get("id-token")]
    assert oidc == ["pypi"], f"only the pypi job may mint an OIDC token, not {oidc}"
    pypi = jobs["pypi"]
    assert pypi["needs"] == ["release"]
    assert pypi["permissions"] == {"id-token": "write"}, "the token, and nothing beside it"
    assert pypi.get("if") == "github.ref_type == 'tag'"
    assert pypi["environment"]["name"] == "pypi", "the trusted publisher names this environment"
    assert [s for s in pypi["steps"] if "run" in s] == [], "no script beside the token"
    used = [s.get("uses", "").split("@")[0] for s in pypi["steps"]]
    assert used == ["actions/download-artifact", "pypa/gh-action-pypi-publish"], (
        f"the token job fetches the built files and publishes them, nothing else: {used}"
    )
    publish = pypi["steps"][-1]
    assert publish["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert publish.get("if") == "github.ref_type == 'tag'", "a dry run never uploads"
    assert not {"password", "user"} & set(publish.get("with", {})), "no token is passed"
    for name in ("arm64", "release"):
        checkout = jobs[name]["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"]["persist-credentials"] is False, (
            f"{name} runs code from PyPI; no write token left in .git/config"
        )
    release = [s.get("name", "") for s in jobs["release"]["steps"]]
    assert any(n.startswith("The wheel and sdist carry the tag's version") for n in release)
