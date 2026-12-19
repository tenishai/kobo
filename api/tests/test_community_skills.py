"""Contract: a community skill comes from a public repository into the room's
own catalog at one exact commit, and from there is attached like any other
catalog skill (`kobo_api.community_skills`)."""

from __future__ import annotations

import io
import json
import tarfile

import pytest

from kobo_api import community_skills as cs
from kobo_api.clients import DirectoryStorageClient
from kobo_api.config import Config
from kobo_api.search import ingest_indexes, search
from kobo_api.steps import _materialize_catalog_skill

COMMIT = "0123456789abcdef0123456789abcdef01234567"
SKILL = "---\nname: Release notes\ndescription: Write release notes from a list of merged changes.\n---\n\nStart with what changed for the reader.\n"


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


@pytest.fixture
def room(tmp_path, session_factory, monkeypatch):
    sent = {"acme/skills": _archive(REPO), "other/skills": _archive(REPO, commit="f" * 40)}
    asked: list[str] = []

    def download(url: str) -> bytes:
        asked.append(url)
        for spec, data in sent.items():
            if spec in url:
                return data
        raise cs.CommunityRefused("there is no public repository there, or no such branch or tag")

    monkeypatch.setattr(cs, "download", download)
    cs._listings.clear()
    storage = DirectoryStorageClient(tmp_path / "buckets")
    config = Config(workdir=tmp_path / "work", skills_bucket="skills", skill_sources=["acme/skills"])
    return session_factory(), storage, config, asked, sent


def test_a_community_skill_is_listed_added_at_its_commit_and_attaches_like_any_catalog_skill(room, tmp_path):
    session, storage, config, asked, _ = room

    page = cs.view(session, storage, config)
    (source,) = page["sources"]
    assert asked == ["https://codeload.github.com/acme/skills/tar.gz/HEAD"]   # one public address, no key
    assert (source["spec"], source["commit"], source["error"], page["writable"]) == ("acme/skills", COMMIT, None, True)
    (skill,) = source["skills"]
    assert skill == {
        "id": "release-notes", "name": "Release notes", "description": "Write release notes from a list of merged changes.",
        "path": "writing/skills/release-notes", "group": "writing", "license": "MIT (the repository's)",
        "files": 3, "bytes": skill["bytes"], "scripts": 1, "added": False, "added_commit": "", "taken": False,
    }
    seen = cs.preview(session, config, source["id"], skill["path"])
    assert seen["text"] == SKILL and seen["files"] == ["SKILL.md", "examples/good.md", "scripts/collect.py"]

    entry = cs.add(session, storage, config, source_id=source["id"], path=skill["path"], actor="ops@example.com",
                   now="2026-12-19T00:00:00Z")
    session.commit()
    assert (entry["id"], entry["team"], entry["sha"], entry["tags"]) == ("release-notes", "shared", COMMIT, ["community"])
    # The files are the room's now, under the group everybody sees, with where they came from beside them.
    assert sorted(storage.list_keys("skills", "shared/release-notes/")) == [
        "shared/release-notes/SKILL.md", "shared/release-notes/SOURCE.json",
        "shared/release-notes/examples/good.md", "shared/release-notes/scripts/collect.py"]
    origin = json.loads(storage.read_bytes("skills", "shared/release-notes/SOURCE.json"))
    assert (origin["source"], origin["path"], origin["commit"], origin["added_by"]) == (
        "acme/skills", "writing/skills/release-notes", COMMIT, "ops@example.com")
    assert cs.view(session, storage, config)["sources"][0]["skills"][0]["added_commit"] == COMMIT
    assert len(asked) == 1   # the listing is kept for a while, not fetched per look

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
    other = cs.view(session, storage, config)["sources"][1]
    assert other["skills"][0]["taken"] is True
    with pytest.raises(cs.CommunityRefused, match="already has a skill called release-notes, from acme/skills"):
        cs.add(session, storage, config, source_id=other["id"], path=skill["path"], actor="ops@example.com", now="x")
    assert cs.remove(session, storage, config, skill_id="release-notes", actor="ops@example.com") == {"id": "release-notes", "removed": True}
    assert cs.added(storage, config) == {}


def test_sources_are_public_repositories_on_two_hosts_and_a_published_catalog_is_not_written_to(room):
    session, storage, config, _, _ = room
    assert cs.parse_source("https://github.com/acme/skills.git").archive_url == "https://codeload.github.com/acme/skills/tar.gz/HEAD"
    assert cs.parse_source("gitlab.com/group/sub/project@v2").archive_url == "https://gitlab.com/group/sub/project/-/archive/v2/project-v2.tar.gz"
    for not_a_repository in ("http://10.0.0.5/skills.tar.gz", "../etc", "owner", "internal.example/owner/repo"):
        with pytest.raises(cs.CommunityRefused, match="not a public repository the room can read"):
            cs.save_sources(session, config, [not_a_repository], actor="ops@example.com")
    # The room starts with its settings' sources and keeps its own list from the first change.
    assert [s.spec for s in cs.sources(session, config)] == ["acme/skills"]
    cs.save_sources(session, config, ["gitlab.com/group/project", "acme/skills", "acme/skills"], actor="ops@example.com")
    assert [s.spec for s in cs.sources(session, config)] == ["gitlab.com/group/project", "acme/skills"]

    # A catalog its own pipeline publishes is read, never written.
    storage.write_bytes("skills", "catalog/catalog.json", json.dumps({"skills": {}, "count": 0}).encode())
    source = cs.parse_source("acme/skills")
    page = cs.view(session, storage, config)
    assert page["writable"] is False
    # A source that cannot be read says so, and the others still show.
    unread, read = page["sources"]
    assert unread["error"].startswith("gitlab.com/group/project could not be read: there is no public repository there")
    assert read["error"] is None and len(read["skills"]) == 1
    with pytest.raises(cs.CommunityRefused, match="published from a repository"):
        cs.add(session, storage, config, source_id=source.id, path="writing/skills/release-notes", actor="ops@example.com", now="x")
