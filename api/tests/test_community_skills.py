"""Contract: the room keeps its own copy of what each public skill source
holds, and the admin Skills page is served from that copy on every
instance: nothing a page asks for reaches a source
(`kobo_api.community_skills`). An admin offers a publisher's skills to the
room's agents with one switch, which copies nothing; an agent's owner then
adds one, and it reaches the agent's repository from the publisher's at the
commit the room read. A skill is verified when it comes from its publisher's
own repository on the room's list (`kobo_api.skill_publishers`), and nothing
else earns the word. `add` and `remove`, which copy one skill into a room's
own catalog, are held here too."""

from __future__ import annotations

import io
import json
import tarfile
import threading
import time
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from kobo_api import admin_store, skill_publishers
from kobo_api import community_skills as cs
from kobo_api.clients import Clients, DirectoryStorageClient
from kobo_api.config import Config
from kobo_api.main import create_app
from kobo_api.models import (
    Agent,
    AgentStatus,
    AuditLog,
    SkillSourceListing,
    SkillSourcePreview,
)
from kobo_api.search import ingest_indexes, search
from kobo_api.steps import _materialize_catalog_skill
from tests.fakes import (
    FakeAgent,
    FakeBab,
    FakeCloud,
    FakeGitHub,
    FakeGojira,
    FakeKubectl,
)

COMMIT = "0123456789abcdef0123456789abcdef01234567"
LATER = "89abcdef0123456789abcdef0123456789abcdef"
SKILL = "---\nname: Release notes\ndescription: Write release notes from a list of merged changes.\n---\n\nStart with what changed for the reader.\n"
REWRITTEN = SKILL.replace("Start with what changed for the reader.", "Lead with the breaking changes.")
HEAD = "https://codeload.github.com/acme/skills/tar.gz/HEAD"
ACME = "github-com-acme-skills-head"


def _archive(files: dict[str, str], commit: str = COMMIT) -> bytes:
    """A repository archive as a git host sends it: one top folder, the commit in the header."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": commit}) as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


REPO = {
    "skills-HEAD/LICENSE": "MIT License\n\nCopyright (c) someone\n",
    "skills-HEAD/writing/skills/release-notes/SKILL.md": SKILL,
    "skills-HEAD/writing/skills/release-notes/examples/good.md": "A good one.\n",
    "skills-HEAD/writing/skills/release-notes/scripts/collect.py": "print('changes')\n",
    # No description: not a skill the room can list.
    "skills-HEAD/writing/skills/half-done/SKILL.md": "---\nname: Half done\n---\nNothing yet.\n",
    # A member that tries to leave the repository is not read at all.
    "skills-HEAD/../../outside/SKILL.md": SKILL,
}
MOVED_ON = {**REPO, "skills-HEAD/writing/skills/release-notes/SKILL.md": REWRITTEN}


class Host:
    """The public git hosts as the room reaches them: a repository's archive
    at its head or at one commit, the ETag a host sends with it, and a 304
    for a caller that sends that ETag back. `asked` is every request made.
    `closed` fails the test on any request at all: a page reached a source."""

    def __init__(self) -> None:
        self.heads: dict[str, bytes] = {}
        self.commits: dict[tuple[str, str], bytes] = {}
        self.down: set[str] = set()
        self.untagged: set[str] = set()   # hosts that send no ETag
        self.asked: list[tuple[str, str]] = []
        self.closed = False
        self.hold: threading.Event | None = None
        self.entered = threading.Event()
        self.slow: dict[str, threading.Event] = {}   # a repository that answers only when its gate opens

    def publish(self, spec: str, files: dict[str, str], commit: str = COMMIT) -> None:
        self.heads[spec] = self.commits[(spec, commit)] = _archive(files, commit)

    def download(self, url: str, etag: str = "") -> cs.Fetched:
        assert not self.closed, f"a page reached a source: {url}"
        self.asked.append((url, etag))
        if self.hold is not None:
            self.entered.set()
            assert self.hold.wait(10), "the test never let the host answer"
        for spec, gate in self.slow.items():
            if spec in url:
                self.entered.set()
                assert gate.wait(10), "the test never let the slow host answer"
        for spec in self.down:
            if spec in url:
                raise httpx.ConnectError("no route to host")
        for (spec, commit), data in self.commits.items():
            if url.endswith(f"{spec}/tar.gz/{commit}"):
                return cs.Fetched(data, f'"{commit}"')
        for spec, data in self.heads.items():
            if spec in url:
                tag = "" if spec in self.untagged else f'"{hash(data)}"'
                return cs.Fetched(None, etag) if tag and etag == tag else cs.Fetched(data, tag)
        raise cs.CommunityRefused("there is no public repository there, or no such branch or tag")


@pytest.fixture
def host(monkeypatch):
    host = Host()
    host.publish("acme/skills", REPO)
    host.publish("other/skills", REPO, commit="f" * 40)
    monkeypatch.setattr(cs, "download", host.download)
    return host


@pytest.fixture
def room(tmp_path, session_factory, host):
    storage = DirectoryStorageClient(tmp_path / "buckets")
    config = Config(workdir=tmp_path / "work", skills_bucket="skills", skill_sources=["acme/skills"])
    return session_factory, storage, config, host


class _Repository(FakeGitHub):
    """An agent's repository as far as its skills go: `files` is what
    `bundle/skills/` held at the last push."""

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[str, bytes] = {}

    def commit_push(self, workdir, message: str) -> bool:
        skills = workdir / "bundle" / "skills"
        self.files = {str(f.relative_to(skills)): f.read_bytes() for f in skills.rglob("*") if f.is_file()}
        return super().commit_push(workdir, message)


def _instance(session_factory, storage, config, bab=None, github=None) -> TestClient:
    """One instance of the room, signed in as the person who runs it."""
    config = config.model_copy(update={"allow_unauthenticated": True, "home_person": "me@home.lan", "admin_panel": True})
    clients = Clients(github=github or FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                      kubectl=FakeKubectl(), storage=storage)
    clients.bab = bab
    return TestClient(create_app(session_factory, config=config, clients=clients))


def _skill(name: str, about: str = "what it is for") -> str:
    return f"---\nname: {name}\ndescription: Use it for {about}.\n---\n\nHow to do it.\n"


APACHE = "Apache License\nVersion 2.0, January 2004\n"
# Three publishers' repositories, laid out the way each one's own is.
STRIPE = {
    "ai-HEAD/LICENSE": "MIT License\n\nCopyright (c) the publisher\n",
    "ai-HEAD/NOTICE": "Notices that go with a copy.\n",
    "ai-HEAD/skills/upgrade-stripe/SKILL.md": _skill("upgrade-stripe"),
    # A SKILL.md inside a skill is part of that skill, not another one.
    "ai-HEAD/skills/upgrade-stripe/steps/check/SKILL.md": _skill("check"),
    "ai-HEAD/skills/jira-sync/SKILL.md": _skill("jira-sync", "keeping Datadog and Slack informed"),
    # An older version, test cases, and the same skill packaged once more for another assistant.
    "ai-HEAD/skills/v1/upgrade-stripe/SKILL.md": _skill("upgrade-stripe", "the old way"),
    "ai-HEAD/skills/evals/upgrade-stripe/SKILL.md": _skill("upgrade-stripe"),
    "ai-HEAD/providers/cursor/skills/upgrade-stripe/SKILL.md": _skill("upgrade-stripe"),
    # Outside the folder the source names.
    "ai-HEAD/docs/writing-docs/SKILL.md": _skill("writing-docs"),
}
ANTHROPIC = {
    "skills-HEAD/skills/pdf/SKILL.md": _skill("pdf"),
    "skills-HEAD/skills/pdf/LICENSE.txt": APACHE,
    "skills-HEAD/skills/unlicensed/SKILL.md": _skill("unlicensed"),
    "skills-HEAD/skills/its-own-terms/SKILL.md": _skill("its-own-terms"),
    "skills-HEAD/skills/its-own-terms/LICENSE.txt": "All rights reserved. No copies.\n",
}
TWG = {"twg-cli-HEAD/LICENSE": APACHE, "twg-cli-HEAD/skills/twg-plan/SKILL.md": _skill("twg-plan")}
# One publisher, two folders: a few skills for the vendor, and a large set with one skill for each product.
GOOGLE = {
    "skills-HEAD/LICENSE": APACHE,
    "skills-HEAD/plugins/cloud/google-cloud-developer/skills/deploy-a-service/SKILL.md": _skill("deploy-a-service"),
    "skills-HEAD/skills/cloud/bigquery-basics/SKILL.md": _skill("bigquery-basics"),
    "skills-HEAD/skills/cloud/gke-basics/SKILL.md": _skill("gke-basics"),
}
# Somebody's repository an admin added by hand: the same skill once per assistant, and one in a tool's own folder.
PACKED_TWICE = {
    "skills-HEAD/plugins/one/skills/release-notes/SKILL.md": SKILL,
    "skills-HEAD/plugins/two/skills/release-notes/SKILL.md": SKILL,
    "skills-HEAD/.claude/skills/house-rules/SKILL.md": _skill("house-rules"),
}


def test_a_community_skill_is_listed_added_at_its_commit_and_attaches_like_any_catalog_skill(room, tmp_path):
    factory, storage, config, host = room
    session = factory()

    assert cs.read_sources(factory, config, storage) == {"acme/skills": "changed"}
    assert host.asked == [(HEAD, "")]   # one public address, no key
    page = cs.state(session, config)
    (source,) = page["sources"]
    assert (source["spec"], source["commit"], source["count"], source["error"], page["writable"]) == (
        "acme/skills", COMMIT, 1, None, True)
    (skill,) = cs.entries(session, config, source["id"])["skills"]
    assert skill == {
        "id": "release-notes", "name": "Release notes", "description": "Write release notes from a list of merged changes.",
        "path": "writing/skills/release-notes", "group": "writing", "license": "MIT (the repository's)",
        "files": 3, "bytes": skill["bytes"], "scripts": 1, "terms": "copy", "about": [],
    }
    seen = cs.preview(session, config, source["id"], skill["path"])
    assert seen["text"] == SKILL and seen["files"] == ["SKILL.md", "examples/good.md", "scripts/collect.py"]
    assert len(host.asked) == 1   # reading a skill before adding it asks the source nothing

    # The source moves on. What the admin read is still what is added: the
    # skill is fetched at the commit the room's listing was read at.
    host.publish("acme/skills", MOVED_ON, commit=LATER)
    session.rollback()
    entry = cs.add(session, storage, config, source_id=source["id"], path=skill["path"], actor="ops@example.com",
                   now="2026-12-19T00:00:00Z")
    session.commit()
    assert host.asked[-1] == (f"https://codeload.github.com/acme/skills/tar.gz/{COMMIT}", "")
    assert (entry["id"], entry["team"], entry["sha"], entry["tags"]) == ("release-notes", "shared", COMMIT, ["community"])
    # The files are the room's now, under the group everybody sees, with where they came from
    # and the repository's licence beside them.
    assert sorted(storage.list_keys("skills", "shared/release-notes/")) == [
        "shared/release-notes/LICENSE", "shared/release-notes/SKILL.md", "shared/release-notes/SOURCE.json",
        "shared/release-notes/examples/good.md", "shared/release-notes/scripts/collect.py"]
    assert storage.read_bytes("skills", "shared/release-notes/SKILL.md").decode() == SKILL
    origin = json.loads(storage.read_bytes("skills", "shared/release-notes/SOURCE.json"))
    assert (origin["source"], origin["path"], origin["commit"], origin["added_by"]) == (
        "acme/skills", "writing/skills/release-notes", COMMIT, "ops@example.com")
    assert cs.state(session, config)["added"] == {
        "release-notes": {"source": "acme/skills", "path": "writing/skills/release-notes", "commit": COMMIT}}

    # Searchable in the catalog, and copied out of it exactly as an attach does.
    engine = session.get_bind()
    ingest_indexes(engine, storage, {"skill": "skills"})
    (found,) = search(engine, "skill", "release")
    assert (found.id, found.team, found.sha) == ("release-notes", "shared", COMMIT)
    dest = tmp_path / "bundle" / "skills" / "release-notes"
    dest.mkdir(parents=True)
    assert _materialize_catalog_skill(storage, config, "shared", "release-notes", dest) == COMMIT
    assert (dest / "SKILL.md").read_text() == SKILL and (dest / "scripts" / "collect.py").exists()

    # The same name from somewhere else is refused; taking it off the catalog frees the name.
    cs.save_sources(session, config, ["acme/skills", "other/skills"], actor="ops@example.com")
    session.commit()
    cs.read_sources(factory, config, storage)
    other = cs.state(session, config)["sources"][1]
    with pytest.raises(cs.CommunityRefused, match="already has a skill called release-notes, from acme/skills"):
        cs.add(session, storage, config, source_id=other["id"], path=skill["path"], actor="ops@example.com", now="x")
    session.rollback()
    assert cs.remove(session, storage, config, skill_id="release-notes", actor="ops@example.com") == {"id": "release-notes", "removed": True}
    session.commit()
    assert json.loads(storage.read_bytes("skills", "index.json"))["entries"] == []
    assert cs.state(session, config)["added"] == {}


def test_sources_are_public_repositories_on_two_hosts_and_a_published_catalog_is_not_written_to(room):
    factory, storage, config, _ = room
    session = factory()
    assert cs.parse_source("https://github.com/acme/skills.git").archive_url == HEAD
    assert cs.parse_source("gitlab.com/group/sub/project@v2").archive_url == "https://gitlab.com/group/sub/project/-/archive/v2/project-v2.tar.gz"
    for not_a_repository in ("http://10.0.0.5/skills.tar.gz", "../etc", "owner", "internal.example/owner/repo"):
        with pytest.raises(cs.CommunityRefused, match="not a public repository the room can read"):
            cs.save_sources(session, config, [not_a_repository], actor="ops@example.com")
    # The room starts with its settings' sources and keeps its own list from the first change.
    assert [s.spec for s in cs.sources(session, config)] == ["acme/skills"]
    cs.save_sources(session, config, ["gitlab.com/group/project", "acme/skills", "acme/skills"], actor="ops@example.com")
    session.commit()
    assert [s.spec for s in cs.sources(session, config)] == ["gitlab.com/group/project", "acme/skills"]

    # A catalog its own pipeline publishes is read, never written.
    storage.write_bytes("skills", "catalog/catalog.json", json.dumps({"skills": {}, "count": 0}).encode())
    source = cs.parse_source("acme/skills")
    cs.read_sources(factory, config, storage)
    page = cs.state(session, config)
    assert page["writable"] is False
    with pytest.raises(cs.CommunityRefused, match="published from a repository"):
        cs.add(session, storage, config, source_id=source.id, path="writing/skills/release-notes", actor="ops@example.com", now="x")


def test_one_source_that_cannot_be_read_leaves_the_others_read_and_says_why(room):
    """Data integrity: a source that fails, however it fails, never stops the
    next one, and a source that was read before keeps the copy the room has."""
    factory, storage, config, host = room
    session = factory()
    host.heads["junk/skills"] = b"not an archive at all"
    host.down.add("away/skills")
    cs.save_sources(session, config, ["gitlab.com/group/project", "junk/skills", "away/skills", "acme/skills"], actor="ops@example.com")
    session.commit()

    assert cs.read_sources(factory, config, storage) == {
        "gitlab.com/group/project": "failed", "junk/skills": "failed", "away/skills": "failed", "acme/skills": "changed"}
    missing, junk, away, read = cs.state(session, config)["sources"]
    assert missing["error"].startswith("gitlab.com/group/project could not be read: there is no public repository there")
    assert "is not a repository archive" in junk["error"] and "github.com did not answer" in away["error"]
    assert (missing["read_at"], missing["count"]) == (None, 0) and missing["tried_at"] is not None
    assert (read["error"], read["count"], read["commit"]) == (None, 1, COMMIT)
    assert not any(s["reading"] for s in (missing, junk, away, read))

    # The one that was read goes away. The page still lists what the room holds, and says why it is old.
    host.down.add("acme/skills")
    session.rollback()
    assert cs.read_sources(factory, config, storage)["acme/skills"] == "failed"
    after = cs.state(session, config)["sources"][3]
    assert "github.com did not answer" in after["error"]
    assert (after["count"], after["commit"], after["revision"], after["read_at"]) == (
        1, COMMIT, read["revision"], read["read_at"])
    assert len(cs.entries(session, config, after["id"])["skills"]) == 1


def test_an_unchanged_source_costs_one_conditional_request_and_a_changed_one_gets_a_new_revision(room):
    """Data integrity: the periodic read sends back the ETag the host gave.
    A 304 keeps the revision, so a page that holds it keeps what it has; new
    entries move the revision up, never to a value it had."""
    factory, storage, config, host = room
    session = factory()
    cs.read_sources(factory, config, storage)
    first = cs.state(session, config)["sources"][0]
    session.rollback()

    assert cs.read_sources(factory, config, storage) == {"acme/skills": "unchanged"}
    url, sent = host.asked[-1]
    assert url == HEAD and sent, "the second read did not send the host's ETag back"
    again = cs.state(session, config)["sources"][0]
    assert (again["revision"], again["commit"], again["count"]) == (first["revision"], COMMIT, 1)
    assert again["tried_at"] >= first["tried_at"] and again["read_at"] >= first["read_at"]
    assert cs.preview(session, config, first["id"], "writing/skills/release-notes")["text"] == SKILL
    session.rollback()

    host.publish("acme/skills", MOVED_ON, commit=LATER)
    assert cs.read_sources(factory, config, storage) == {"acme/skills": "changed"}
    moved = cs.state(session, config)["sources"][0]
    assert moved["revision"] > first["revision"] and moved["commit"] == LATER
    assert cs.preview(session, config, first["id"], "writing/skills/release-notes")["text"] == REWRITTEN
    with pytest.raises(cs.CommunityRefused, match="newer reading"):
        cs.entries(session, config, first["id"], first["revision"])
    session.rollback()

    # A host that sends no ETag is read whole each time, and the same commit and entries keep the revision.
    host.untagged.add("acme/skills")
    cs.read_sources(factory, config, storage)
    assert cs.read_sources(factory, config, storage) == {"acme/skills": "unchanged"}
    assert host.asked[-1] == (HEAD, "")
    assert cs.state(session, config)["sources"][0]["revision"] == moved["revision"]
    session.rollback()

    # A source taken off the list is forgotten, and one added again never reuses a revision.
    cs.save_sources(session, config, ["other/skills"], actor="ops@example.com")
    session.commit()
    cs.read_sources(factory, config, storage)
    left = session.get(SkillSourceListing, first["id"])
    assert (left.entries, left.count, left.read_at) == ([], 0, None)
    assert session.query(SkillSourcePreview).filter_by(source_id=first["id"]).count() == 0
    session.rollback()
    cs.save_sources(session, config, ["acme/skills"], actor="ops@example.com")
    session.commit()
    cs.read_sources(factory, config, storage)
    assert cs.state(session, config)["sources"][0]["revision"] > moved["revision"]


def test_the_skills_page_opens_from_the_rooms_own_copy_on_every_instance(room):
    """Wire shape: the admin page's reads never reach a source. One instance
    reads the sources; another, which never did, serves the page from the
    rows the first wrote, checked by ETag and kept by revision."""
    factory, storage, config, host = room
    reader, page = _instance(factory, storage, config), _instance(factory, storage, config)

    # A room that has never read a source says so, and asks nobody.
    host.closed = True
    fresh = page.get("/api/admin/skills/sources")
    assert fresh.status_code == 200
    (source,) = fresh.json()["sources"]
    assert (source["count"], source["revision"], source["read_at"], source["tried_at"], source["reading"], source["error"]) == (
        0, 0, None, None, False, None)
    assert fresh.json()["writable"] is None and fresh.json()["added"] == {}
    assert page.get(f"/api/admin/skills/sources/{ACME}/entries").status_code == 409

    # The read, on the other instance.
    host.closed = False
    assert reader.app.state.skill_sources.read_now() == {"acme/skills": "changed"}
    host.closed = True

    listed = page.get("/api/admin/skills/sources")
    (source,) = listed.json()["sources"]
    assert (source["id"], source["count"], source["commit"], source["error"]) == (ACME, 1, COMMIT, None)
    assert source["read_at"] is not None and listed.json()["writable"] is True
    assert listed.headers["cache-control"] == "private, no-cache"
    held = page.get("/api/admin/skills/sources", headers={"If-None-Match": listed.headers["etag"]})
    assert held.status_code == 304 and held.content == b""

    rev = source["revision"]
    entries = page.get(f"/api/admin/skills/sources/{ACME}/entries", params={"rev": rev})
    assert entries.status_code == 200 and [s["id"] for s in entries.json()["skills"]] == ["release-notes"]
    assert (entries.json()["revision"], entries.json()["commit"]) == (rev, COMMIT)
    # One revision's entries never change, so a browser keeps them and never asks again.
    assert "immutable" in entries.headers["cache-control"]
    assert page.get(f"/api/admin/skills/sources/{ACME}/entries", params={"rev": rev + 1}).status_code == 409
    assert page.get(f"/api/admin/skills/sources/{ACME}/entries").headers["cache-control"] == "private, no-cache"

    seen = page.get("/api/admin/skills/community/preview", params={"source": ACME, "path": "writing/skills/release-notes"})
    assert seen.status_code == 200 and seen.json()["text"] == SKILL and seen.json()["commit"] == COMMIT
    assert host.asked == [(HEAD, "")]   # the one read, and nothing since


def test_a_long_listing_is_sent_packed(room):
    """Wire shape: a source with hundreds of skills goes out gzipped, with
    a tag a browser sends back for a 304."""
    factory, storage, config, host = room
    many = {f"skills-HEAD/skills/skill-{i}/SKILL.md": SKILL for i in range(120)}
    host.publish("acme/skills", {**many, "skills-HEAD/LICENSE": "MIT License\n"})
    page = _instance(factory, storage, config)
    page.app.state.skill_sources.read_now()

    with page.stream("GET", f"/api/admin/skills/sources/{ACME}/entries", headers={"Accept-Encoding": "gzip"}) as sent:
        raw = b"".join(sent.iter_raw())
        assert sent.headers["content-encoding"] == "gzip" and "Accept-Encoding" in sent.headers["vary"]
        tag = sent.headers["etag"]
    whole = page.get(f"/api/admin/skills/sources/{ACME}/entries", headers={"Accept-Encoding": "identity"})
    assert len(whole.json()["skills"]) == 120 and len(raw) < len(whole.content) / 4
    assert page.get(f"/api/admin/skills/sources/{ACME}/entries", headers={"If-None-Match": tag}).status_code == 304


def test_refresh_answers_at_once_and_reads_once_however_often_it_is_pressed(room):
    """Data integrity: Refresh starts the read behind its answer and never
    waits for it. Pressed again while that read is under way, it starts
    nothing: one read, one download per source."""
    factory, storage, config, host = room
    page = _instance(factory, storage, config)
    host.hold = threading.Event()

    first = page.post("/api/admin/skills/sources/refresh")
    assert first.status_code == 202 and first.json()["started"] is True and first.json()["asked_at"]
    assert host.entered.wait(10), "the read never reached the host"
    second = page.post("/api/admin/skills/sources/refresh")
    assert second.status_code == 202 and second.json()["started"] is False
    # The page can say a read is under way, from the database, while the host is still answering.
    assert page.get("/api/admin/skills/sources").json()["sources"][0]["reading"] is True

    host.hold.set()
    page.app.state.skill_sources.settle()
    assert host.asked == [(HEAD, "")]
    (source,) = page.get("/api/admin/skills/sources").json()["sources"]
    assert (source["reading"], source["count"]) == (False, 1)
    assert datetime.fromisoformat(source["tried_at"]) >= datetime.fromisoformat(first.json()["asked_at"])

    # A source added to the list is read straight away, behind the save.
    host.hold = None
    saved = page.put("/api/admin/skills/community/sources", json={"sources": ["acme/skills", "other/skills"]})
    assert saved.status_code == 200
    page.app.state.skill_sources.settle()
    assert [(s["spec"], s["count"]) for s in page.get("/api/admin/skills/sources").json()["sources"]] == [
        ("acme/skills", 1), ("other/skills", 1)]


def test_a_verified_source_is_its_publishers_own_folder_and_a_skill_follows_its_publishers_terms(room):
    """Contract: verified is said of a source that is exactly a publisher's
    repository and folder on the room's list, never of one an admin typed.
    Its skills are the folders the publisher offers, each once. One that may
    be copied arrives with the publisher's licence and notice; one that may
    not is listed with a link and is never copied."""
    factory, storage, config, host = room
    session = factory()
    host.publish("stripe/ai", STRIPE)
    host.publish("anthropics/skills", ANTHROPIC, commit="a" * 40)
    host.publish("atlassian/twg-cli", TWG, commit="b" * 40)
    host.publish("packed/skills", PACKED_TWICE, commit="c" * 40)
    # The whole of a publisher's repository, typed by hand, is not the verified source: the folder is part of it.
    cs.save_sources(session, config, ["stripe/ai:skills", "anthropics/skills:skills", "atlassian/twg-cli:skills",
                                      "packed/skills", "stripe/ai"], actor="ops@example.com")
    session.commit()
    assert set(cs.read_sources(factory, config, storage).values()) == {"changed"}
    assert sum(1 for url, _ in host.asked if "stripe/ai" in url) == 1   # two sources, one repository, one download

    page = cs.state(session, config)
    stripe, anthropic, twg, packed, _whole = page["sources"]
    assert [(s["verified"], s["vendor"], s["terms"]) for s in page["sources"]] == [
        (True, "stripe", "copy"), (True, "anthropic", "notice"), (True, "atlassian", "link"), (False, "", "copy"),
        (False, "", "copy")]
    assert (stripe["repo"], stripe["under"], page["publishers"]["stripe"]) == ("stripe/ai", "skills", "Stripe")

    listed = {s["id"]: s for s in cs.entries(session, config, stripe["id"])["skills"]}
    assert sorted(listed) == ["jira-sync", "upgrade-stripe"]
    assert listed["upgrade-stripe"]["files"] == 2 and listed["upgrade-stripe"]["terms"] == "copy"
    # Named for a vendor by a whole word of its id or name. Its description names two more and is never matched.
    assert listed["jira-sync"]["about"] == ["atlassian"] and listed["upgrade-stripe"]["about"] == []
    assert {s["id"]: s["terms"] for s in cs.entries(session, config, anthropic["id"])["skills"]} == {
        "pdf": "notice", "unlicensed": "link", "its-own-terms": "link"}
    assert [s["id"] for s in cs.entries(session, config, packed["id"])["skills"]] == ["release-notes"]

    (plan,) = cs.entries(session, config, twg["id"])["skills"]
    assert plan["terms"] == "link"
    asked = len(host.asked)
    with pytest.raises(cs.CommunityRefused, match="listed with a link only.*github.com/atlassian/twg-cli/tree/b{40}/skills/twg-plan"):
        cs.add(session, storage, config, source_id=twg["id"], path=plan["path"], actor="ops@example.com", now="x")
    assert len(host.asked) == asked   # refused before anything was fetched
    session.rollback()

    entry = cs.add(session, storage, config, source_id=stripe["id"], path="skills/upgrade-stripe", actor="ops@example.com",
                   now="2026-12-21T00:00:00Z")
    session.commit()
    assert entry["tags"] == ["verified", "stripe"] and entry["community"]["vendor"] == "stripe"
    # The copy keeps the publisher's licence and notice beside the skill's own files.
    assert sorted(storage.list_keys("skills", "shared/upgrade-stripe/")) == [
        "shared/upgrade-stripe/LICENSE", "shared/upgrade-stripe/NOTICE", "shared/upgrade-stripe/SKILL.md",
        "shared/upgrade-stripe/SOURCE.json", "shared/upgrade-stripe/steps/check/SKILL.md"]
    assert cs.state(session, config)["added"]["upgrade-stripe"] == {
        "source": "stripe/ai", "path": "skills/upgrade-stripe", "commit": COMMIT, "vendor": "stripe"}


def test_a_room_starts_on_the_verified_sources_and_keeps_a_list_its_admin_chose(tmp_path, session_factory):
    """Contract: a room reads the publishers' own repositories for the
    vendors it lists. One that still holds the three repositories every room
    once started with never chose them and moves over; one whose admin
    changed the list keeps it."""
    session = session_factory()
    config = Config(workdir=tmp_path / "work", skills_bucket="skills")
    started = cs.sources(session, config)
    assert [s.spec for s in started] == skill_publishers.seed_specs() and all(s.verified for s in started)
    # Every vendor the room lists has a name here, and no source is for a vendor it does not list.
    listed = {p.id for p in skill_publishers.PUBLISHERS}
    assert {"github", "datadog", "atlassian", "okta", "gworkspace", "slack", "aws", "gcp", "azure", "amplitude",
            *(v.id for v in skill_publishers.mcp_vendors.VENDORS)} <= listed
    assert {s.vendor for s in started} <= listed and len(started) <= cs.MAX_SOURCES

    admin_store.put_setting(session, cs.SETTING, {"sources": sorted(cs.FIRST_SOURCES)}, actor="ops@example.com")
    session.commit()
    assert [s.spec for s in cs.sources(session, config)] == skill_publishers.seed_specs()

    cs.save_sources(session, config, ["anthropics/skills", "acme/skills"], actor="ops@example.com")
    session.commit()
    chosen = cs.sources(session, config)
    assert [(s.spec, s.verified) for s in chosen] == [("anthropics/skills", False), ("acme/skills", False)]
    # The same three, saved by an admin now, are that admin's choice.
    cs.save_sources(session, config, sorted(cs.FIRST_SOURCES), actor="ops@example.com")
    session.commit()
    assert {s.spec for s in cs.sources(session, config)} == cs.FIRST_SOURCES


def test_a_slow_source_holds_up_no_other_and_says_so_on_its_own_row(room):
    """Data integrity: with many sources, one that does not answer takes
    its own time. The others are read and kept while it is still out."""
    factory, storage, config, host = room
    session = factory()
    host.publish("slow/skills", REPO, commit="d" * 40)
    host.slow["slow/skills"] = threading.Event()
    cs.save_sources(session, config, ["slow/skills", "acme/skills", "other/skills"], actor="ops@example.com")
    session.commit()

    reading = threading.Thread(target=cs.read_sources, args=(factory, config, storage), daemon=True)
    reading.start()
    assert host.entered.wait(10), "the read never reached the slow host"
    until = time.monotonic() + 10
    while time.monotonic() < until:
        session.rollback()
        slow, acme, other = cs.state(session, config)["sources"]
        if acme["read_at"] and other["read_at"]:
            break
        time.sleep(0.02)
    assert (acme["count"], other["count"], acme["reading"]) == (1, 1, False), "the others waited for the slow one"
    assert (slow["reading"], slow["read_at"]) == (True, None)

    host.slow["slow/skills"].set()
    reading.join(10)
    session.rollback()
    assert cs.state(session, config)["sources"][0]["count"] == 1


def test_the_picker_knows_the_rooms_connections_and_an_agent_is_suggested_skills_for_its_own(room):
    """Wire shape: the catalogue says which vendors the room is connected to,
    who publishes a skill and which vendors a skill is named for, so the
    picker's "For this room's connections" asks nothing more. An agent is
    suggested skills for the connections it holds: its vendor's own first,
    then ones named for it, never one that only mentions it."""
    factory, storage, config, host = room
    config = config.model_copy(update={"skill_sources": ["stripe/ai:skills"]})
    host.publish("stripe/ai", STRIPE)
    bab = FakeBab(integrations=[
        {"integration": "atlassian", "vendor": "atlassian", "ceiling": []},
        {"integration": "pay", "vendor": "mcp", "ceiling": []},
        # An agent's own set of repositories under the GitHub connection: the room keeps no row for it.
        {"integration": "github-scout", "vendor": "github", "parent": "github", "ceiling": []},
    ])
    page = _instance(factory, storage, config, bab)
    with factory() as session:
        admin_store.put_integration(session, vendor="atlassian", name="Atlassian", base_access="read", spec={},
                                    credential_ref=None, actor="ops@example.com")
        admin_store.put_integration(session, vendor="mcp", name="Payments", base_access="read", spec={"catalog": "stripe"},
                                    credential_ref=None, actor="ops@example.com", integration_id="pay")
        session.add(Agent(name="scout", persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5",
                          status=AgentStatus.READY, repo_full_name="example-org/agent-scout", group_name="shared",
                          created_by="me@home.lan", skills=[{"name": "upgrade-stripe", "team": "shared"}]))
        session.commit()
    index = [
        {"id": "github-review", "name": "Review", "description": "Reviews a change.", "team": "sre", "tags": [], "sha": "1"},
        {"id": "standup", "name": "Standup", "description": "Posts to Jira and Stripe.", "team": "sre", "tags": [], "sha": "2"},
    ]
    storage.write_bytes("skills", "index.json", json.dumps({"entries": index}).encode())
    page.app.state.skill_sources.read_now()
    source = page.get("/api/admin/skills/sources").json()
    assert source["connected"] == ["atlassian", "stripe"]
    for path in ("skills/upgrade-stripe", "skills/jira-sync"):
        assert page.post("/api/admin/skills/community", json={"source": source["sources"][0]["id"], "path": path}).status_code == 201

    catalogue = page.get("/api/skills/catalog").json()
    assert catalogue["connected"] == ["atlassian", "stripe"]
    assert catalogue["publishers"] == {"atlassian": "Atlassian", "github": "GitHub", "stripe": "Stripe"}
    assert {s["id"]: (s.get("publisher"), s.get("about")) for s in catalogue["skills"]} == {
        "github-review": (None, ["github"]), "jira-sync": ("stripe", ["atlassian"]), "standup": (None, None),
        "upgrade-stripe": ("stripe", None)}

    # The agent holds nothing yet: nothing to go by.
    assert page.get("/api/agents/scout/skills/suggested").json() == {"connections": [], "skills": []}
    for n, integration in enumerate(("pay", "github-scout", "scout"), start=1):
        bab._grants[n] = {"id": n, "agent": "scout", "integration": integration, "permission": "read", "state": "active"}
    suggested = page.get("/api/agents/scout/skills/suggested").json()
    assert suggested["connections"] == [{"id": "github", "name": "GitHub"}, {"id": "stripe", "name": "Stripe"}]
    # Stripe's own first (the one the agent carries left out), then the one named for GitHub.
    assert [(s["id"], s["for"], s["by"]) for s in suggested["skills"]] == [
        ("jira-sync", "stripe", "publisher"), ("github-review", "github", "name")]
    assert page.get("/api/agents/nobody/skills/suggested").status_code == 404


def _agent(factory, name: str = "scout") -> None:
    with factory() as session:
        session.add(Agent(name=name, persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5",
                          status=AgentStatus.READY, repo_full_name=f"example-org/agent-{name}", group_name="shared",
                          created_by="me@home.lan", skills=[]))
        session.commit()


def test_an_offered_publishers_skill_reaches_an_agent_where_the_room_does_not_write_its_catalog(room):
    """Contract: an admin offers a publisher with one switch, which copies
    nothing. Its skills are then an agent's owner's to add, listed from the
    room's own copy, and one reaches the agent's repository from its
    publisher's at the commit the room read, with the licence and notice
    beside it and the publisher on the agent's record. The room's catalog
    is published from a repository here and is never written to. A skill
    listed with a link only is refused, and adding one again after the room
    has read a newer commit brings it to that commit."""
    factory, storage, config, host = room
    config = config.model_copy(update={"skill_sources": ["stripe/ai:skills", "atlassian/twg-cli:skills"]})
    host.publish("stripe/ai", STRIPE)
    host.publish("atlassian/twg-cli", TWG, commit="b" * 40)
    storage.write_bytes("skills", "catalog/catalog.json", json.dumps({"skills": {}, "count": 0}).encode())
    github = _Repository()
    page = _instance(factory, storage, config, github=github)
    _agent(factory)
    page.app.state.skill_sources.read_now()
    catalog = sorted(storage.list_keys("skills", ""))
    batch = "/api/agents/scout/skills/catalog/batch"

    admin = page.get("/api/admin/skills/sources").json()
    assert (admin["writable"], admin["offered"], admin["total"]) == (False, [], 3)
    assert [(o["id"], o["name"], o["verified"], o["offered"], o["count"], o["link_only"], o["licence"]) for o in admin["offers"]] == [
        ("atlassian", "Atlassian", True, False, 1, 1, "Apache-2.0"), ("stripe", "Stripe", True, False, 2, 0, "MIT")]
    (twg,), (stripe,) = (o["sources"] for o in admin["offers"])
    pick = {"source": stripe, "path": "skills/upgrade-stripe"}

    # Nothing is offered until an admin turns it on.
    assert page.get("/api/skills/vendor").json() == {"publishers": [], "skills": []}
    not_yet = page.post(batch, json={"vendor": [pick]})
    assert not_yet.status_code == 409 and "not offered in this room" in not_yet.json()["error"]

    for offer in ("stripe", "atlassian"):
        assert page.put(f"/api/admin/skills/offered/{offer}", json={"offered": True}).json()["offered"][-1] == offer
    assert page.put("/api/admin/skills/offered/nobody", json={"offered": True}).status_code == 404
    lane = page.get("/api/skills/vendor").json()
    assert lane["publishers"] == [
        {"id": "atlassian", "name": "Atlassian", "vendor": "atlassian", "verified": True, "count": 1},
        {"id": "stripe", "name": "Stripe", "vendor": "stripe", "verified": True, "count": 2}]
    listed = {skill["id"]: skill for skill in lane["skills"]}
    assert sorted(listed) == ["jira-sync", "twg-plan", "upgrade-stripe"]
    assert listed["upgrade-stripe"] == {
        "id": "upgrade-stripe", "name": "upgrade-stripe", "description": "Use it for what it is for.",
        "source": stripe, "path": "skills/upgrade-stripe", "publisher": "stripe", "vendor": "stripe", "verified": True,
        "repo": "stripe/ai", "license": "MIT (the repository's)", "terms": "copy", "files": 2, "scripts": 0,
        "commit": COMMIT, "page": f"https://github.com/stripe/ai/tree/{COMMIT}/skills/upgrade-stripe", "about": []}
    assert page.get("/api/skills/vendor/preview", params=pick).json()["files"] == ["SKILL.md", "steps/check/SKILL.md"]
    with factory() as session:
        assert [row.summary for row in session.query(AuditLog).filter_by(action="skills.offer").order_by(AuditLog.id)] == [
            "Offered skills from Stripe to this room's agents", "Offered skills from Atlassian to this room's agents"]

    # The publisher moves on. What the owner was shown is what arrives: the commit the room read.
    asked = len(host.asked)
    host.publish("stripe/ai", {**STRIPE, "ai-HEAD/skills/upgrade-stripe/SKILL.md": _skill("upgrade-stripe", "the new way")},
                 commit=LATER)
    added = page.post(batch, json={"vendor": [pick]})
    assert added.status_code == 200 and (added.json()["added"], added.json()["refused"]) == (["upgrade-stripe"], [])
    assert host.asked[asked:] == [(f"https://codeload.github.com/stripe/ai/tar.gz/{COMMIT}", "")]
    assert sorted(github.files) == [
        "upgrade-stripe/LICENSE", "upgrade-stripe/NOTICE", "upgrade-stripe/SKILL.md", "upgrade-stripe/SOURCE.json",
        "upgrade-stripe/steps/check/SKILL.md"]
    assert github.files["upgrade-stripe/SKILL.md"].decode() == _skill("upgrade-stripe")
    origin = json.loads(github.files["upgrade-stripe/SOURCE.json"])
    assert (origin["source"], origin["path"], origin["commit"], origin["vendor"], origin["verified"]) == (
        "stripe/ai", "skills/upgrade-stripe", COMMIT, "stripe", True)
    (carried,) = page.get("/api/agents/scout/skills").json()["skills"]
    assert carried == {"name": "upgrade-stripe", "team": None, "source": "vendor", "sha": COMMIT, "editable": False,
                       "publisher": "Stripe", "repo": "stripe/ai", "path": "skills/upgrade-stripe"}

    # Listed with a link only: refused with where to read it, and nothing is fetched.
    asked = len(host.asked)
    link_only = page.post(batch, json={"vendor": [{"source": twg, "path": "skills/twg-plan"}]})
    assert link_only.status_code == 409
    assert "listed with a link only" in link_only.json()["error"] and f"atlassian/twg-cli/tree/{'b' * 40}" in link_only.json()["error"]
    assert len(host.asked) == asked

    # The room reads the newer commit; adding the skill again brings the agent's copy to it.
    page.app.state.skill_sources.read_now()
    assert page.post(batch, json={"vendor": [pick]}).json()["added"] == ["upgrade-stripe"]
    assert github.files["upgrade-stripe/SKILL.md"].decode() == _skill("upgrade-stripe", "the new way")
    assert page.get("/api/agents/scout/skills").json()["skills"][0]["sha"] == LATER
    # No longer offered: off the list, and the agent keeps what it carries.
    assert page.put("/api/admin/skills/offered/stripe", json={"offered": False}).json()["offered"] == ["atlassian"]
    assert [p["id"] for p in page.get("/api/skills/vendor").json()["publishers"]] == ["atlassian"]
    assert len(page.get("/api/agents/scout/skills").json()["skills"]) == 1
    assert sorted(storage.list_keys("skills", "")) == catalog   # the room's catalog was never written to


def test_one_press_offers_every_connected_vendor_and_the_pages_count_never_depends_on_a_tick(room):
    """Wire shape: the admin page is one row per publisher with one count,
    the same whatever is switched on. The vendors the room is connected to
    come first, and one press offers them all. A large set its publisher's
    row keeps apart is a row of its own, turned on by its own switch only,
    and a repository an admin added is a row that is not verified. An agent
    is suggested the offered skills for the connections it holds."""
    factory, storage, config, host = room
    config = config.model_copy(update={"skill_sources": [
        "stripe/ai:skills", "anthropics/skills:skills", "google/skills:skills/cloud",
        "google/skills:plugins/cloud/google-cloud-developer/skills", "acme/skills"]})
    host.publish("stripe/ai", STRIPE)
    host.publish("anthropics/skills", ANTHROPIC, commit="a" * 40)
    host.publish("google/skills", GOOGLE, commit="c" * 40)
    bab = FakeBab(integrations=[{"integration": "pay", "vendor": "mcp", "ceiling": []}])
    bab._grants[1] = {"id": 1, "agent": "scout", "integration": "pay", "permission": "read", "state": "active"}
    page = _instance(factory, storage, config, bab)
    _agent(factory)
    with factory() as session:
        admin_store.put_integration(session, vendor="gcp", name="Google Cloud", base_access="read", spec={},
                                    credential_ref=None, actor="ops@example.com")
        admin_store.put_integration(session, vendor="mcp", name="Payments", base_access="read", spec={"catalog": "stripe"},
                                    credential_ref=None, actor="ops@example.com", integration_id="pay")
        session.commit()
    page.app.state.skill_sources.read_now()

    def rows() -> list[tuple]:
        answer = page.get("/api/admin/skills/sources").json()
        assert answer["total"] == sum(o["count"] for o in answer["offers"]) == 9
        assert all("when_connected" not in source for source in answer["sources"])
        return [(o["id"], o["name"], o["connected"], o["verified"], o["apart"], o["offered"], o["count"]) for o in answer["offers"]]

    acme = f"repo:{ACME}"
    assert rows() == [
        ("gcp", "Google Cloud", True, True, False, False, 1), ("gcp-products", "Google Cloud products", True, True, True, False, 2),
        ("stripe", "Stripe", True, True, False, False, 2), ("anthropic", "Anthropic", False, True, False, False, 3),
        (acme, "acme/skills", False, False, False, False, 1)]

    pressed = page.post("/api/admin/skills/offered/connected").json()
    assert (sorted(pressed["turned_on"]), sorted(pressed["offered"])) == (["gcp", "stripe"], ["gcp", "stripe"])
    assert page.post("/api/admin/skills/offered/connected").json()["turned_on"] == []   # nothing left to turn on
    assert [row[0] for row in rows() if row[5]] == ["gcp", "stripe"]
    for offer in ("gcp-products", acme):
        assert page.put(f"/api/admin/skills/offered/{offer}", json={"offered": True}).status_code == 200
    assert [row[0] for row in rows() if row[5]] == ["gcp", "gcp-products", "stripe", acme]
    lane = page.get("/api/skills/vendor").json()
    assert [(p["name"], p["verified"], p["count"]) for p in lane["publishers"]] == [
        ("acme/skills", False, 1), ("Google Cloud", True, 1), ("Google Cloud products", True, 2), ("Stripe", True, 2)]

    suggested = page.get("/api/agents/scout/skills/suggested").json()
    assert suggested["connections"] == [{"id": "stripe", "name": "Stripe"}]
    assert [(s["id"], s["lane"], s["for"], s["by"]) for s in suggested["skills"]] == [
        ("jira-sync", "vendor", "stripe", "publisher"), ("upgrade-stripe", "vendor", "stripe", "publisher")]
