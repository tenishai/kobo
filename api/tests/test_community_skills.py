"""Contract: a community skill comes from a public repository into the room's
own catalog at one exact commit, and from there is attached like any other
catalog skill (`kobo_api.community_skills`). The room keeps its own copy of
what each source holds, and the admin Skills page is served from that copy
on every instance: nothing a page asks for reaches a source."""

from __future__ import annotations

import io
import json
import tarfile
import threading
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from kobo_api import community_skills as cs
from kobo_api.clients import Clients, DirectoryStorageClient
from kobo_api.config import Config
from kobo_api.main import create_app
from kobo_api.models import SkillSourceListing, SkillSourcePreview
from kobo_api.search import ingest_indexes, search
from kobo_api.steps import _materialize_catalog_skill
from tests.fakes import FakeAgent, FakeCloud, FakeGitHub, FakeGojira, FakeKubectl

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

    def publish(self, spec: str, files: dict[str, str], commit: str = COMMIT) -> None:
        self.heads[spec] = self.commits[(spec, commit)] = _archive(files, commit)

    def download(self, url: str, etag: str = "") -> cs.Fetched:
        assert not self.closed, f"a page reached a source: {url}"
        self.asked.append((url, etag))
        if self.hold is not None:
            self.entered.set()
            assert self.hold.wait(10), "the test never let the host answer"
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


def _instance(session_factory, storage, config) -> TestClient:
    """One instance of the room, signed in as the person who runs it."""
    config = config.model_copy(update={"allow_unauthenticated": True, "home_person": "me@home.lan", "admin_panel": True})
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(),
                      kubectl=FakeKubectl(), storage=storage)
    return TestClient(create_app(session_factory, config=config, clients=clients))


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
        "files": 3, "bytes": skill["bytes"], "scripts": 1,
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
    # The files are the room's now, under the group everybody sees, with where they came from beside them.
    assert sorted(storage.list_keys("skills", "shared/release-notes/")) == [
        "shared/release-notes/SKILL.md", "shared/release-notes/SOURCE.json",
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
