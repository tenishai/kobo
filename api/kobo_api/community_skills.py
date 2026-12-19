"""Community skills: skills other people publish, brought into the room's own catalog.

A skill is a folder with a `SKILL.md` in it. Plenty are published in the
open: collections anyone may read, in public git repositories. This module
lets a room admin look through such collections and add a skill to the
room's catalog, where an agent's owner attaches it the way they attach any
catalog skill (`kobo_api.skills`). Nothing reaches an agent from outside
without an admin choosing it, and what was chosen does not change under an
agent: the room copies the skill's files at one exact commit and records
which (`SOURCE.json` beside them, `sha` on the index entry). A newer version
is a second deliberate Add.

**Sources** are public repositories, named `owner/repo` (GitHub) or
`gitlab.com/group/project` (GitLab), each with an optional `@ref`. The room
downloads the repository's archive over HTTPS with no key and no account,
reads the commit it is from out of the archive itself, and lists every
folder that holds a `SKILL.md`. The room starts with a few well-known
collections (`Config.skill_sources`); an admin adds or removes any, and from
the first change the room keeps its own list (`admin_store`, key
`skills.sources`). Only those two hosts are called, so a source is never an
address inside the room's own network.

**What is added** is the skill's own folder: at most `MAX_FILES` files and
`MAX_SKILL_BYTES` in all, regular files only, each kept under the folder it
came from. Its `SKILL.md` must pass the room's own rules for a skill. Files
that are scripts are copied like the rest; an agent reads a skill's
instructions (`skills.load`), and runs something from it only if it holds a
tool that can.

The room writes its catalog's `index.json` here, so this is for a room that
keeps its own catalog. A catalog published from a repository by its own
pipeline is not written to: its skills are added in that repository.
"""

from __future__ import annotations

import io
import json
import logging
import re
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import httpx
import yaml
from sqlalchemy.orm import Session

from kobo_api import admin_store, personas
from kobo_api.clients import ClientError, StorageClient
from kobo_api.config import SHARED_GROUP, Config
from kobo_api.search import read_marketplace_catalog
from kobo_api.skills import (
    SKILL_ID_RE,
    SKILL_MAX_BYTES,
    SkillsError,
    _validate_content,
    _validate_frontmatter,
)

log = logging.getLogger(__name__)

SETTING = "skills.sources"
TAG = "community"
# One repository's archive, one skill's folder, and how long a listing is good for.
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024
MAX_FILES = 300
MAX_SKILL_BYTES = 8 * 1024 * 1024
MAX_SOURCES = 30
LISTING_TTL_S = 30 * 60
FETCH_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
DESCRIPTION_MAX = 400
PREVIEW_MAX = 60_000

_GITHUB = re.compile(r"^(?:github\.com/)?([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})(?:@([A-Za-z0-9._/-]{1,100}))?$")
_GITLAB = re.compile(r"^gitlab\.com/((?:[A-Za-z0-9._-]{1,100}/){1,6}[A-Za-z0-9._-]{1,100})(?:@([A-Za-z0-9._/-]{1,100}))?$")
_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_SCRIPT_ENDINGS = (".py", ".sh", ".js", ".ts", ".mjs", ".rb", ".pl", ".ps1")
# Folder names that say where skills are kept, not what they belong to.
_PLUMBING = frozenset({"skills", "plugins", "external_plugins", ".claude", ".claude-plugin", "src"})
# How the common licence texts begin, and the short name each goes by.
_LICENCES = (("apache license", "Apache-2.0"), ("mit license", "MIT"), ("bsd 3-clause", "BSD-3-Clause"),
             ("bsd 2-clause", "BSD-2-Clause"), ("mozilla public license", "MPL-2.0"),
             ("gnu general public license", "GPL"), ("creative commons", "Creative Commons"))


class CommunityRefused(ValueError):
    """The sentence the admin reads."""


@dataclass(frozen=True)
class Source:
    """One public repository, as written (`spec`) and as it is fetched."""

    spec: str
    host: str
    path: str
    ref: str

    @property
    def id(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", f"{self.host}/{self.path}@{self.ref}".lower()).strip("-")

    @property
    def archive_url(self) -> str:
        if self.host == "github.com":
            return f"https://codeload.github.com/{self.path}/tar.gz/{self.ref}"
        name = self.path.rsplit("/", 1)[-1]
        return f"https://gitlab.com/{self.path}/-/archive/{self.ref}/{name}-{self.ref.replace('/', '-')}.tar.gz"

    @property
    def page(self) -> str:
        return f"https://{self.host}/{self.path}"


def parse_source(spec: str) -> Source:
    """A source as an admin writes it. `anthropics/skills`,
    `github.com/owner/repo@v2`, `gitlab.com/group/project`."""
    text = (spec or "").strip().removeprefix("https://").removesuffix("/").removesuffix(".git")
    hit = _GITLAB.match(text)
    if hit:
        return Source(spec=f"gitlab.com/{hit.group(1)}" + (f"@{hit.group(2)}" if hit.group(2) else ""),
                      host="gitlab.com", path=hit.group(1), ref=hit.group(2) or "HEAD")
    hit = _GITHUB.match(text)
    if hit and ".." not in text:
        path = f"{hit.group(1)}/{hit.group(2)}"
        return Source(spec=path + (f"@{hit.group(3)}" if hit.group(3) else ""), host="github.com", path=path,
                      ref=hit.group(3) or "HEAD")
    raise CommunityRefused(f"{spec!r} is not a public repository the room can read; write it as owner/repo for GitHub "
                           "or gitlab.com/group/project for GitLab")


def sources(session: Session, config: Config) -> list[Source]:
    """The room's sources: its own list once an admin has changed it, else
    the ones it starts with."""
    kept = admin_store.get_setting(session, SETTING)
    specs = list(kept.get("sources") or []) if kept is not None else list(config.skill_sources)
    out = []
    for spec in specs:
        try:
            out.append(parse_source(spec))
        except CommunityRefused:
            log.warning("skipping a skill source the room cannot read: %r", spec)
    return out


def save_sources(session: Session, config: Config, specs: list[str], *, actor: str) -> list[Source]:
    parsed: dict[str, Source] = {}
    for spec in specs:
        source = parse_source(spec)
        parsed.setdefault(source.id, source)
    if len(parsed) > MAX_SOURCES:
        raise CommunityRefused(f"a room reads at most {MAX_SOURCES} skill sources")
    admin_store.put_setting(session, SETTING, {"sources": [s.spec for s in parsed.values()]}, actor=actor)
    return list(parsed.values())


@dataclass
class Listing:
    """What one source holds, at one commit."""

    source: Source
    commit: str
    fetched_at: float
    skills: list[dict[str, Any]] = field(default_factory=list)
    archive: bytes = b""


_listings: dict[str, Listing] = {}
_lock = threading.Lock()


def download(url: str) -> bytes:
    """One repository archive, no key, capped. A module function so a test
    hands back an archive of its own."""
    with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=True) as client, client.stream("GET", url) as resp:
        if resp.status_code == 404:
            raise CommunityRefused("there is no public repository there, or no such branch or tag")
        if resp.status_code >= 400:
            raise CommunityRefused(f"the host answered {resp.status_code}")
        chunks, size = [], 0
        for chunk in resp.iter_bytes():
            size += len(chunk)
            if size > MAX_ARCHIVE_BYTES:
                raise CommunityRefused(f"the repository is larger than {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB")
            chunks.append(chunk)
        return b"".join(chunks)


def _members(archive: bytes) -> tuple[str, list[tarfile.TarInfo], tarfile.TarFile]:
    # Read from memory and left for the caller, who reads members' bytes out of it.
    tar = tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz")  # noqa: SIM115
    commit = str(tar.pax_headers.get("comment") or "")
    return commit, [m for m in tar.getmembers() if m.isfile()], tar


def _inner(name: str) -> PurePosixPath | None:
    """A member's path inside the repository (the archive's own top folder
    dropped), or None for one that tries to leave it."""
    parts = PurePosixPath(name).parts[1:]
    if not parts or any(p in ("..", "") or p.startswith("/") for p in parts):
        return None
    return PurePosixPath(*parts)


def _front(text: str) -> dict[str, Any]:
    hit = _FRONTMATTER.match(text)
    if not hit:
        return {}
    try:
        parsed = yaml.safe_load(hit.group(1))
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _licence_name(text: str) -> str:
    """The short name of a licence text, when its opening lines say which it is."""
    opening = " ".join(text[:600].lower().split())
    return next((name for start, name in _LICENCES if start in opening), "")


def _group(folder: PurePosixPath) -> str:
    """What a skill belongs to inside its repository: the nearest folder
    above it that is not plumbing (`engineering/skills/code-review` belongs
    to `engineering`)."""
    return next((part for part in reversed(folder.parts[:-1]) if part not in _PLUMBING), "")


def _skill_id(folder: str) -> str | None:
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]", "-", folder.lower())).strip("-")[:40].strip("-")
    return slug if SKILL_ID_RE.fullmatch(slug) else None


def _read(archive: bytes, source: Source) -> Listing:
    try:
        commit, members, tar = _members(archive)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise CommunityRefused(f"what {source.spec} sent is not a repository archive ({type(exc).__name__})") from None
    by_folder: dict[PurePosixPath, list[tuple[PurePosixPath, tarfile.TarInfo]]] = {}
    roots = []
    for member in members:
        inner = _inner(member.name)
        if inner is not None and inner.name == "SKILL.md" and len(inner.parts) >= 2:
            roots.append(inner.parent)
    roots.sort(key=lambda p: len(p.parts))
    for member in members:
        inner = _inner(member.name)
        if inner is None:
            continue
        home = next((r for r in reversed(roots) if r in inner.parents), None)
        if home is not None:
            by_folder.setdefault(home, []).append((inner, member))
    # The repository's own licence, for a skill that names none of its own.
    top = next((m for m in members if (i := _inner(m.name)) is not None and len(i.parts) == 1
                and i.name.upper().startswith("LICEN") and m.size < 200_000), None)
    repo_licence = _licence_name(tar.extractfile(top).read().decode("utf-8", "replace")) if top is not None else ""
    skills = []
    for folder in sorted(by_folder):
        files = by_folder[folder]
        skill_md = next((m for inner, m in files if inner == folder / "SKILL.md"), None)
        skill_id = _skill_id(folder.name)
        if skill_md is None or skill_id is None or skill_md.size > SKILL_MAX_BYTES:
            continue
        front = _front(tar.extractfile(skill_md).read().decode("utf-8", "replace"))
        name, description = front.get("name"), front.get("description")
        if not isinstance(name, str) or not isinstance(description, str) or not name.strip() or not description.strip():
            continue
        licence = front.get("license")
        own = next((m for inner, m in files if inner.parent == folder and inner.name.upper().startswith("LICEN")), None)
        if own is not None and own.size < 200_000:
            # The skill's own licence file says more than a line pointing at it.
            licence = _licence_name(tar.extractfile(own).read().decode("utf-8", "replace")) or "its own terms, in the skill's licence file"
        elif not isinstance(licence, str) or not licence.strip():
            licence = f"{repo_licence} (the repository's)" if repo_licence else ""
        skills.append({
            "id": skill_id, "name": name.strip(), "description": " ".join(description.split())[:DESCRIPTION_MAX],
            "path": str(folder), "group": _group(folder),
            "license": " ".join(licence.split())[:160],
            "files": len(files), "bytes": sum(m.size for _, m in files),
            "scripts": sum(1 for inner, _ in files if inner.suffix.lower() in _SCRIPT_ENDINGS),
        })
    return Listing(source=source, commit=commit, fetched_at=time.time(), skills=skills, archive=archive)


def listing(source: Source, *, fresh: bool = False) -> Listing:
    """What a source holds. Read again when asked for fresh, or when the
    last reading is older than `LISTING_TTL_S`."""
    with _lock:
        have = _listings.get(source.id)
    if have is not None and not fresh and time.time() - have.fetched_at < LISTING_TTL_S:
        return have
    try:
        got = _read(download(source.archive_url), source)
    except httpx.HTTPError as exc:
        raise CommunityRefused(f"{source.host} did not answer ({type(exc).__name__})") from None
    with _lock:
        _listings[source.id] = got
    return got


def room_keeps_its_catalog(storage: StorageClient, config: Config) -> bool:
    """Whether the catalog's index is the room's to write."""
    return bool(config.skills_bucket) and read_marketplace_catalog(storage, config.skills_bucket) is None


def added(storage: StorageClient, config: Config) -> dict[str, dict[str, Any]]:
    """The community skills in the room's catalog, by id: where each came from."""
    if not config.skills_bucket:
        return {}
    try:
        entries = personas.read_index(storage, config.skills_bucket, "")
    except (ClientError, ValueError):
        return {}
    return {e["id"]: e["community"] for e in entries if isinstance(e.get("community"), dict) and not e.get("archived")}


def view(session: Session, storage: StorageClient, config: Config, *, fresh: bool = False) -> dict[str, Any]:
    """The admin page: each source, what it holds and which of it the room
    already has. A source that cannot be read says why and the rest still show."""
    have = added(storage, config)
    out = []
    for source in sources(session, config):
        row: dict[str, Any] = {"id": source.id, "spec": source.spec, "page": source.page, "commit": "", "skills": [], "error": None}
        try:
            got = listing(source, fresh=fresh)
        except CommunityRefused as exc:
            row["error"] = f"{source.spec} could not be read: {exc}"
        else:
            row["commit"] = got.commit
            for skill in got.skills:
                mine = have.get(skill["id"])
                from_here = bool(mine) and mine.get("source") == source.spec and mine.get("path") == skill["path"]
                row["skills"].append({**skill, "added": from_here, "added_commit": mine.get("commit", "") if from_here else "",
                                      "taken": bool(mine) and not from_here})
        out.append(row)
    return {"sources": out, "writable": room_keeps_its_catalog(storage, config), "defaults": list(config.skill_sources)}


def _files(got: Listing, path: str) -> list[tuple[str, bytes]]:
    folder = PurePosixPath(path)
    if not any(s["path"] == path for s in got.skills):
        raise CommunityRefused(f"{got.source.spec} holds no skill at {path}")
    _, members, tar = _members(got.archive)
    out, total = [], 0
    for member in members:
        inner = _inner(member.name)
        if inner is None or folder not in inner.parents:
            continue
        relative = inner.relative_to(folder)
        total += member.size
        if len(out) >= MAX_FILES or total > MAX_SKILL_BYTES:
            raise CommunityRefused(f"that skill is larger than the room takes ({MAX_FILES} files, "
                                   f"{MAX_SKILL_BYTES // (1024 * 1024)} MB)")
        out.append((str(relative), tar.extractfile(member).read()))
    return out


def preview(session: Session, config: Config, source_id: str, path: str) -> dict[str, Any]:
    """A skill's instructions and the names of its files, before it is added."""
    source = _source(session, config, source_id)
    got = listing(source)
    files = _files(got, path)
    text = next(data for name, data in files if name == "SKILL.md").decode("utf-8", "replace")
    return {"source": source.spec, "path": path, "commit": got.commit, "text": text[:PREVIEW_MAX],
            "files": sorted(name for name, _ in files)}


def _source(session: Session, config: Config, source_id: str) -> Source:
    for source in sources(session, config):
        if source.id == source_id:
            return source
    raise CommunityRefused("that is not one of the room's skill sources")


def add(session: Session, storage: StorageClient, config: Config, *, source_id: str, path: str, actor: str,
        now: str) -> dict[str, Any]:
    """Copy one skill into the room's catalog at the commit the source is at
    now, and list it. Adding one the room already has from the same place
    brings it to that commit. Answers the catalog entry."""
    if not room_keeps_its_catalog(storage, config):
        raise CommunityRefused("this room's skills catalog is published from a repository, so the room does not write to "
                               "it; add the skill to that repository instead")
    source = _source(session, config, source_id)
    got = listing(source)
    skill = next((s for s in got.skills if s["path"] == path), None)
    if skill is None:
        raise CommunityRefused(f"{source.spec} holds no skill at {path}")
    files = _files(got, path)
    text = next(data for name, data in files if name == "SKILL.md").decode("utf-8", "replace")
    try:
        _validate_content(text)
        _validate_frontmatter(text)
    except SkillsError as exc:
        raise CommunityRefused(f"{skill['name']} does not meet the room's rules for a skill: {exc}") from None
    bucket = config.skills_bucket
    entries = personas.read_index(storage, bucket, "")
    there = next((e for e in entries if e["id"] == skill["id"]), None)
    origin = {"source": source.spec, "path": path, "commit": got.commit, "license": skill["license"], "page": source.page}
    if there is not None and not there.get("archived"):
        mine = there.get("community") if isinstance(there.get("community"), dict) else None
        if mine is None or (mine.get("source"), mine.get("path")) != (source.spec, path):
            raise CommunityRefused(f"the room's catalog already has a skill called {skill['id']}"
                                   + (f", from {mine.get('source')}" if mine else ""))
    prefix = f"{SHARED_GROUP}/{skill['id']}/"
    for name, data in files:
        storage.write_bytes(bucket, prefix + name, data, metadata={"source-sha": got.commit} if name == "SKILL.md" else None)
    storage.write_bytes(bucket, prefix + "SOURCE.json",
                        json.dumps({**origin, "added_by": actor, "added_at": now}, indent=2).encode(), content_type="application/json")
    entry = {"id": skill["id"], "name": skill["name"], "description": skill["description"], "team": SHARED_GROUP,
             "tags": [TAG], "sha": got.commit, "builtin": False, "community": origin}
    personas._write_index(storage, bucket, "", [e for e in entries if e["id"] != skill["id"]] + [entry])
    admin_store.record(session, actor=actor, action="skills.community.add", object_type="skill", object_id=skill["id"],
                       before=there.get("community") if there else None, after=origin,
                       landed=admin_store.LANDED_APPLIED, landed_detail="copied into the room's catalog")
    return entry


def remove(session: Session, storage: StorageClient, config: Config, *, skill_id: str, actor: str) -> dict[str, Any]:
    """Take a community skill off the room's catalog. An agent that already
    carries it keeps its copy until its owner removes it there."""
    if not room_keeps_its_catalog(storage, config):
        raise CommunityRefused("this room's skills catalog is published from a repository, so the room does not write to it")
    entries = personas.read_index(storage, config.skills_bucket, "")
    there = next((e for e in entries if e["id"] == skill_id and isinstance(e.get("community"), dict) and not e.get("archived")), None)
    if there is None:
        raise CommunityRefused(f"{skill_id} is not a community skill in the room's catalog")
    personas._write_index(storage, config.skills_bucket, "", [e for e in entries if e["id"] != skill_id])
    admin_store.record(session, actor=actor, action="skills.community.remove", object_type="skill", object_id=skill_id,
                       before=there["community"], after=None, landed=admin_store.LANDED_APPLIED,
                       landed_detail="taken off the room's catalog")
    return {"id": skill_id, "removed": True}
