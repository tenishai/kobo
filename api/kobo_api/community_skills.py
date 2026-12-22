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
`gitlab.com/group/project` (GitLab), each with an optional `@ref` and an
optional `:folder` that keeps the source to one folder of the repository.
The room downloads the repository's archive over HTTPS with no key and no
account, reads the commit it is from out of the archive itself, and lists
the folders that hold a `SKILL.md` (`_read` has the rules). The room starts
with the verified sources (`kobo_api.skill_publishers`: the publishers' own
repositories for the vendors the room lists, which is `Config.skill_sources`
unless an operator wrote another list); an admin adds or removes any, and
from the first change the room keeps its own list (`admin_store`, key
`skills.sources`). A room whose own list is still the three repositories
every room once started with has not chosen anything, and reads the
verified sources too. Only those two hosts are called, so a source is never
an address inside the room's own network.

**Verified** is said of a source, never typed by anyone: a source is
verified when it is exactly a repository and folder on the room's list of
publishers, and its skills carry the publisher's vendor. What a person may
do with a skill is its `terms`: `copy`, `notice` (the copy carries the
publisher's licence and notice files) or `link` (listed with a link to the
publisher, never copied, so `add` refuses it). A skill of an admin's own
source is always `copy`, as it was: the admin chose that repository.

**The room keeps its own copy of what each source holds**, and the admin
page is served from that copy. Nothing a page asks for reaches a source.
`Reader.read_now` reads every source: shortly after the room starts and every
six hours after (`read_loop`, in the instance that runs the room's background
work), when an admin presses Refresh, and when the list of sources changes.
One read at a time in a process, and one at a time across every instance
(`learnings.single_sweeper` with this module's own lock). A repository is
downloaded once however many sources name a folder in it, a few
repositories at a time (`READERS`), each within `SOURCE_DEADLINE_S`: a
source that is slow or gone takes its own time and nobody else's, and why
it failed is kept on its own row. A read sends back the ETag the host gave
last time, so a source that has not changed costs one small request and
nothing is written but when it was looked at. What a read finds goes to `SkillSourceListing` (the entries the page lists, the commit
they were read at, a revision that moves when they change) and
`SkillSourcePreview` (each skill's instructions and file names), and the
archive is let go: nothing of it stays in memory. A source that cannot be
read keeps the copy the room has, records why, and the others are still read.

**What is added** is the skill's own folder, fetched again for the add at
the commit the listing recorded, so what an admin previewed is what arrives:
at most `MAX_FILES` files and `MAX_SKILL_BYTES` in all, regular files only,
each kept under the folder it came from, with the repository's own licence
and notice files beside them when the skill carries none of its own. Its
`SKILL.md` must pass the room's own rules for a skill. Files
that are scripts are copied like the rest; an agent reads a skill's
instructions (`skills.load`), and runs something from it only if it holds a
tool that can.

The room writes its catalog's `index.json` here, so this is for a room that
keeps its own catalog. A catalog published from a repository by its own
pipeline is not written to: its skills are added in that repository. Which
community skills the catalog holds, and whether it is the room's to write, is
kept in the database too (`admin_store`, key `skills.added`), written by Add
and Remove and set again from the catalog on every read, so the page asks
storage for neither.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import tarfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import httpx
import yaml
from sqlalchemy.orm import Session

from kobo_api import admin_store, personas, skill_publishers
from kobo_api.clients import ClientError, StorageClient
from kobo_api.config import SHARED_GROUP, Config
from kobo_api.learnings import single_sweeper
from kobo_api.models import SkillSourceListing, SkillSourcePreview
from kobo_api.search import read_marketplace_catalog
from kobo_api.skill_publishers import COPY, LINK, NOTICE, Seed
from kobo_api.skills import (
    SKILL_ID_RE,
    SKILL_MAX_BYTES,
    SkillsError,
    _validate_content,
    _validate_frontmatter,
)
from kobo_api.timefmt import rfc3339

log = logging.getLogger(__name__)

SETTING = "skills.sources"
# Which community skills the room's catalog holds and whether the catalog is
# the room's to write: `{"writable": bool, "added": {id: {source, path, commit}}}`.
ADDED = "skills.added"
TAG = "community"
# What a skill from a verified source is tagged in the room's catalog, beside its publisher's id.
VERIFIED_TAG = "verified"
# One repository's archive and one skill's folder.
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024
MAX_FILES = 300
MAX_SKILL_BYTES = 8 * 1024 * 1024
MAX_SOURCES = 60
# What every room started with before the verified sources. A room whose own
# list is still exactly these, kept before a list said which shape it is
# (`SOURCES_SHAPE`), never chose a list, and reads what a new room does.
FIRST_SOURCES = frozenset({"anthropics/skills", "anthropics/knowledge-work-plugins", "anthropics/claude-plugins-official"})
# The shape of the list a room keeps now: `{"shape": 2, "sources": [spec, ...]}`,
# each spec a repository with an optional `@ref` and `:folder`.
SOURCES_SHAPE = 2
# How many repositories are downloaded side by side, and how long one may
# take from the first byte asked for to the last one read.
READERS = 4
SOURCE_DEADLINE_S = 120.0
# The room reads its sources this long after it starts and this often after.
READ_FIRST_S = 30.0
READ_INTERVAL_S = 6 * 60 * 60
# A read marked as under way for longer than this ended without saying so.
READING_STALE_S = 10 * 60
# The lock one instance holds while it reads the sources; ASCII "koboskl",
# distinct from the catalog ingest's, the nightly sweep's and the runtime
# move's so none of them ever waits on another.
SOURCES_LOCK_ID = 0x6B6F626F736B6C
# A skill folder's path and a source's id are keys in the room's tables.
MAX_PATH_CHARS = 1000
# What `_read` makes of an archive. Kept in front of the host's ETag on the
# source's row: raise it when the entries or previews a read produces change
# shape, or when what goes into them does (a verified source's `include`,
# `cap` or `terms`, a publisher's match words), and every source is read
# whole once more instead of being answered 304 and left with entries the
# old code made.
LISTING_VERSION = 2
FETCH_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
DESCRIPTION_MAX = 400
PREVIEW_MAX = 60_000

_GITHUB = re.compile(r"^(?:github\.com/)?([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})(?:@([A-Za-z0-9._/-]{1,100}))?$")
_GITLAB = re.compile(r"^gitlab\.com/((?:[A-Za-z0-9._-]{1,100}/){1,6}[A-Za-z0-9._-]{1,100})(?:@([A-Za-z0-9._/-]{1,100}))?$")
_FOLDER = re.compile(r"[A-Za-z0-9._-]{1,100}(?:/[A-Za-z0-9._-]{1,100}){0,11}")
_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_SCRIPT_ENDINGS = (".py", ".sh", ".js", ".ts", ".mjs", ".rb", ".pl", ".ps1")
# Folder names that say where skills are kept, not what they belong to.
_PLUMBING = frozenset({"skills", "plugins", "external_plugins", ".claude", ".claude-plugin", "src"})
# Folders that hold something other than the skills a publisher offers:
# an older version, a template to copy, test cases, somebody else's code, and
# the same skills laid out once more for one assistant or another.
_NOT_SKILLS = frozenset({"v1", "template", "templates", "evals", "internal", "skills-legacy", "vendor", "mcp-skills",
                         "providers", "agent-plugin"})
_NOT_SKILLS_IN = ((".claude", "skills"), (".cursor", "skills"), ("plugins", "antigravity"), ("plugins", "minimax"))
# How the common licence texts begin, and the short name each goes by.
_LICENCES = (("apache license", "Apache-2.0"), ("mit license", "MIT"), ("bsd 3-clause", "BSD-3-Clause"),
             ("bsd 2-clause", "BSD-2-Clause"), ("mozilla public license", "MPL-2.0"), ("isc license", "ISC"),
             ("permission is hereby granted, free of charge", "MIT"),
             ("gnu general public license", "GPL"), ("creative commons", "Creative Commons"))
# The licences that allow a copy which keeps the licence with it.
_COPYABLE = frozenset({"Apache-2.0", "MIT", "BSD-3-Clause", "BSD-2-Clause", "MPL-2.0", "ISC"})
# The files a copy keeps beside a skill: the licence and whatever notice goes with it.
_NOTICE_STARTS = ("LICEN", "NOTICE", "COPYING")


class CommunityRefused(ValueError):
    """The sentence the admin reads."""


@dataclass(frozen=True)
class Source:
    """One public repository, or one folder of it (`under`), as written
    (`spec`) and as it is fetched. `repo` is the repository alone, which is
    what a skill added from it is recorded under. `seed` is the verified
    source this is, when it is one."""

    spec: str
    host: str
    path: str
    ref: str
    under: str = ""
    seed: Seed | None = None

    @property
    def id(self) -> str:
        def slug(text: str) -> str:
            return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")

        whole = slug(f"{self.host}/{self.path}@{self.ref}")
        return f"{whole}--{slug(self.under)}" if self.under else whole

    @property
    def repo(self) -> str:
        return self.spec.partition(":")[0]

    @property
    def archive_url(self) -> str:
        return self.archive_at(self.ref)

    def archive_at(self, ref: str) -> str:
        """The archive of the repository at `ref`: the source's own branch
        or tag for a listing, one exact commit for an add."""
        if self.host == "github.com":
            return f"https://codeload.github.com/{self.path}/tar.gz/{ref}"
        name = self.path.rsplit("/", 1)[-1]
        return f"https://gitlab.com/{self.path}/-/archive/{ref}/{name}-{ref.replace('/', '-')}.tar.gz"

    @property
    def page(self) -> str:
        return f"https://{self.host}/{self.path}"

    def page_of(self, commit: str, folder: str) -> str:
        """Where a person reads one skill at its publisher, at the commit
        the room listed it at."""
        tree = "tree" if self.host == "github.com" else "-/tree"
        return f"{self.page}/{tree}/{commit or self.ref}/{folder}"

    @property
    def vendor(self) -> str:
        return self.seed.vendor if self.seed is not None else ""

    @property
    def verified(self) -> bool:
        return self.seed is not None

    @property
    def terms(self) -> str:
        return self.seed.terms if self.seed is not None else COPY


def parse_source(spec: str) -> Source:
    """A source as an admin writes it. `anthropics/skills`,
    `github.com/owner/repo@v2`, `gitlab.com/group/project`, and any of them
    with `:folder` after it for one folder of the repository."""
    text, _, under = (spec or "").strip().removeprefix("https://").partition(":")
    text, under = text.removesuffix("/").removesuffix(".git"), under.strip("/")
    refused = CommunityRefused(f"{spec!r} is not a public repository the room can read; write it as owner/repo for GitHub "
                               "or gitlab.com/group/project for GitLab, with :folder after it to read one folder")
    if under and (not _FOLDER.fullmatch(under) or any(part in (".", "..") for part in under.split("/"))):
        raise refused
    tail = f":{under}" if under else ""
    hit = _GITLAB.match(text)
    if hit:
        return Source(spec=f"gitlab.com/{hit.group(1)}" + (f"@{hit.group(2)}" if hit.group(2) else "") + tail,
                      host="gitlab.com", path=hit.group(1), ref=hit.group(2) or "HEAD", under=under)
    hit = _GITHUB.match(text)
    if hit and ".." not in text:
        path = f"{hit.group(1)}/{hit.group(2)}"
        return Source(spec=path + (f"@{hit.group(3)}" if hit.group(3) else "") + tail, host="github.com", path=path,
                      ref=hit.group(3) or "HEAD", under=under,
                      seed=skill_publishers.seed_at(path, under) if not hit.group(3) else None)
    raise refused


def sources(session: Session, config: Config) -> list[Source]:
    """The room's sources: its own list once an admin has changed it, else
    the ones it starts with. A list kept before the verified sources that
    is still what every room started with then was never chosen, so it
    counts as none; the same three saved since are an admin's choice."""
    kept = admin_store.get_setting(session, SETTING)
    specs = list(kept.get("sources") or []) if kept is not None else None
    if specs is None or (kept.get("shape") is None and set(specs) == FIRST_SOURCES):
        specs = list(config.skill_sources)
    out: dict[str, Source] = {}
    for spec in specs:
        try:
            source = parse_source(spec)
        except CommunityRefused:
            log.warning("skipping a skill source the room cannot read: %r", spec)
            continue
        out.setdefault(source.id, source)
    return list(out.values())


def save_sources(session: Session, config: Config, specs: list[str], *, actor: str) -> list[Source]:
    parsed: dict[str, Source] = {}
    for spec in specs:
        source = parse_source(spec)
        parsed.setdefault(source.id, source)
    if len(parsed) > MAX_SOURCES:
        raise CommunityRefused(f"a room reads at most {MAX_SOURCES} skill sources")
    admin_store.put_setting(session, SETTING, {"shape": SOURCES_SHAPE, "sources": [s.spec for s in parsed.values()]},
                            actor=actor)
    return list(parsed.values())


@dataclass(frozen=True)
class Fetched:
    """What a source's host answered: the archive and the ETag it came with,
    or no archive when the host says the copy named by the ETag sent is
    still what it holds."""

    archive: bytes | None
    etag: str = ""


@dataclass
class Listing:
    """What one source holds, at one commit: the entries the page lists and,
    by skill folder, what Preview shows. Nothing of the archive is in it."""

    commit: str
    skills: list[dict[str, Any]] = field(default_factory=list)
    previews: dict[str, dict[str, Any]] = field(default_factory=dict)


def download(url: str, etag: str = "") -> Fetched:
    """One repository archive, no key, capped. `etag` is what the host sent
    with the copy the room already holds: the host answers 304 and sends
    nothing when that copy is still current. A module function so a test
    hands back an archive of its own."""
    headers = {"If-None-Match": etag} if etag else {}
    until = time.monotonic() + SOURCE_DEADLINE_S
    with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=True) as client, \
            client.stream("GET", url, headers=headers) as resp:
        if resp.status_code == 304:
            return Fetched(None, etag)
        if resp.status_code == 404:
            raise CommunityRefused("there is no public repository there, or no such branch or tag")
        if resp.status_code >= 400:
            raise CommunityRefused(f"the host answered {resp.status_code}")
        chunks, size = [], 0
        for chunk in resp.iter_bytes():
            size += len(chunk)
            if size > MAX_ARCHIVE_BYTES:
                raise CommunityRefused(f"the repository is larger than {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB")
            if time.monotonic() > until:
                raise CommunityRefused(f"the host took longer than {int(SOURCE_DEADLINE_S)} seconds to send it")
            chunks.append(chunk)
        return Fetched(b"".join(chunks), resp.headers.get("etag", "")[:300])


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _clean(text: str) -> str:
    """Text as the database takes it: Postgres refuses a NUL in text and in JSON."""
    return text.replace("\x00", "")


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


def _not_listed(below: tuple[str, ...]) -> bool:
    """Whether a folder is one the room lists no skill from, by the folders
    it sits in below its source's own (`_NOT_SKILLS`)."""
    return any(part in _NOT_SKILLS for part in below) or any(
        below[i:i + 2] == pair for pair in _NOT_SKILLS_IN for i in range(len(below) - 1))


def _names_a_copyable_licence(stated: str) -> bool:
    return re.search(r"\b(apache|mit|bsd|mpl|isc)\b", stated.lower()) is not None


def _terms(source: Source, own: str | None, stated: str, repo_licence: str) -> str:
    """What a person may do with one skill: `copy`, `notice` or `link`.
    `own` is the short name of the licence in the skill's own licence file
    ("" for a text the room does not know, None when it has no such file),
    `stated` the licence its `SKILL.md` names, `repo_licence` the short name
    of the repository's own. An admin's own source is theirs to copy from.
    A verified one follows its publisher: a skill whose own licence is not
    one that allows copying is linked, and where the publisher states
    licences skill by skill, so is a skill with none."""
    if not source.verified:
        return COPY
    if source.terms == LINK:
        return LINK
    if own is not None:
        return source.terms if own in _COPYABLE else LINK
    if source.terms == NOTICE and repo_licence not in _COPYABLE and not _names_a_copyable_licence(stated):
        return LINK
    return source.terms


def _is_notice(name: str) -> bool:
    return name.upper().startswith(_NOTICE_STARTS)


def _read(archive: bytes, source: Source) -> Listing:
    """What one source holds, out of its repository's archive.

    A skill is a folder with a `SKILL.md`, under the source's own folder
    when it names one. A `SKILL.md` inside a skill's folder is part of that
    skill, not another one. Folders that hold something else are passed
    over (`_NOT_SKILLS`), a verified source keeps to the folder names its
    row includes, and a skill that is in the repository twice under one
    name with the same instructions (once per assistant it is packaged for)
    is listed once, at its shortest path."""
    try:
        commit, members, tar = _members(archive)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise CommunityRefused(f"what {source.spec} sent is not a repository archive ({type(exc).__name__})") from None
    base = PurePosixPath(source.under) if source.under else None
    seed = source.seed
    with tar:
        inside = [(inner, member) for member in members if (inner := _inner(member.name)) is not None]
        roots = []
        for inner, _ in inside:
            folder = inner.parent
            if inner.name != "SKILL.md" or len(inner.parts) < 2:
                continue
            if base is not None and base not in folder.parents:
                continue
            below = folder.relative_to(base).parts if base is not None else folder.parts
            if _not_listed(below) or (seed is not None and seed.include and not folder.name.startswith(seed.include)):
                continue
            roots.append(folder)
        # Outermost first, so a skill's folder is known before the folders inside it.
        roots.sort(key=lambda p: (len(p.parts), str(p)))
        held: set[PurePosixPath] = set()
        for folder in roots:
            if not any(parent in held for parent in folder.parents):
                held.add(folder)
        # Everything under a skill's folder: what an add copies and Preview names.
        by_folder: dict[PurePosixPath, list[tuple[PurePosixPath, tarfile.TarInfo]]] = {}
        for inner, member in inside:
            home = next((parent for parent in inner.parents if parent in held), None)
            if home is not None:
                by_folder.setdefault(home, []).append((inner, member))
        # The repository's own licence, for a skill that names none of its own.
        top = next((m for i, m in inside if len(i.parts) == 1 and i.name.upper().startswith("LICEN") and m.size < 200_000), None)
        repo_licence = _licence_name(tar.extractfile(top).read().decode("utf-8", "replace")) if top is not None else ""
        skills, previews, seen = [], {}, set()
        for folder in sorted(by_folder, key=lambda p: (len(p.parts), str(p))):
            files = by_folder[folder]
            skill_md = next((m for inner, m in files if inner == folder / "SKILL.md"), None)
            skill_id = _skill_id(folder.name)
            if skill_md is None or skill_id is None or skill_md.size > SKILL_MAX_BYTES or len(str(folder)) > MAX_PATH_CHARS:
                continue
            raw = tar.extractfile(skill_md).read()
            same = (skill_id, hashlib.sha256(raw).hexdigest())
            if same in seen:
                continue
            text = raw.decode("utf-8", "replace")
            front = _front(text)
            name, description = front.get("name"), front.get("description")
            if not isinstance(name, str) or not isinstance(description, str) or not name.strip() or not description.strip():
                continue
            seen.add(same)
            stated = front.get("license")
            stated = " ".join(stated.split()) if isinstance(stated, str) else ""
            licence, own_name = stated, None
            own = next((m for inner, m in files if inner.parent == folder and inner.name.upper().startswith("LICEN")), None)
            if own is not None and own.size < 200_000:
                # The skill's own licence file says more than a line pointing at it.
                own_name = _licence_name(tar.extractfile(own).read().decode("utf-8", "replace"))
                licence = own_name or "its own terms, in the skill's licence file"
            elif not licence:
                licence = f"{repo_licence} (the repository's)" if repo_licence else ""
            name = _clean(name.strip())
            skills.append({
                "id": skill_id, "name": name,
                "description": _clean(" ".join(description.split())[:DESCRIPTION_MAX]),
                # What it belongs to below the source's own folder, which says where the source is, not what this is.
                "path": str(folder), "group": _clean(_group(folder.relative_to(base) if base is not None else folder)),
                "license": _clean(licence[:160]),
                "files": len(files), "bytes": sum(m.size for _, m in files),
                "scripts": sum(1 for inner, _ in files if inner.suffix.lower() in _SCRIPT_ENDINGS),
                "terms": _terms(source, own_name, stated, repo_licence),
                # The vendors it is named for, besides the one that publishes it.
                "about": skill_publishers.about(skill_id, name, besides=source.vendor),
            })
            previews[str(folder)] = {
                "text": _clean(text[:PREVIEW_MAX]),
                "files": sorted(_clean(str(inner.relative_to(folder))) for inner, _ in files)[:MAX_FILES],
            }
        if seed is not None and seed.cap:
            skills.sort(key=lambda s: s["name"].lower())
            skills = skills[:seed.cap]
            previews = {s["path"]: previews[s["path"]] for s in skills}
    return Listing(commit=commit, skills=skills, previews=previews)


@dataclass(frozen=True)
class _Answer:
    """How asking one repository went, for every source that reads it: the
    host's ETag and each source's listing by id (None when the host said
    the copy the room has is current), or why it could not be read."""

    etag: str = ""
    listings: dict[str, Listing] | None = None
    error: str | None = None


def _ask(url: str, members: list[Source], etag: str) -> _Answer:
    """Download one repository and read every source in it. Touches no
    database, so several run side by side. Never raises: what went wrong is
    the answer."""
    first = members[0]
    try:
        fetched = download(url, etag)
        if fetched.archive is None:
            return _Answer(etag=fetched.etag)
        return _Answer(etag=fetched.etag, listings={source.id: _read(fetched.archive, source) for source in members})
    except CommunityRefused as exc:
        return _Answer(error=str(exc))
    except httpx.HTTPError as exc:
        return _Answer(error=f"{first.host} did not answer ({type(exc).__name__})")
    except Exception as exc:
        log.exception("reading the skill source %s failed", first.spec)
        return _Answer(error=f"the room could not read what {first.host} sent ({type(exc).__name__})")


def _keep(session_factory: Callable[[], Session], source: Source, answer: _Answer, confirmed: bool) -> str:
    """Keep what a read of one source found. Answers `changed` (new
    entries, a new revision), `unchanged` (the host said so, or sent the
    same commit and entries again) or `failed` (the copy the room has stays,
    with the reason beside it). `confirmed` is whether the copy the room
    had was read whole by this version of the reader."""
    with session_factory() as session:
        row = session.get(SkillSourceListing, source.id)
        if row is None:  # taken off the room's list while it was being read
            return "failed"
        moment = _now()
        row.tried_at, row.reading_since = moment, None
        if answer.error is not None:
            row.last_error = answer.error
            session.commit()
            return "failed"
        row.read_at, row.last_error = moment, None
        if answer.listings is None:
            session.commit()
            return "unchanged"
        got = answer.listings[source.id]
        row.etag = f"{LISTING_VERSION}:{answer.etag}"[:300]
        if confirmed and got.commit == row.commit and got.skills == row.entries:
            session.commit()
            return "unchanged"
        row.commit, row.entries, row.count = got.commit[:64], got.skills, len(got.skills)
        # Past any value it has had: a page keeps one revision for good.
        # The row outlives a source taken off the list (`read_sources`), so
        # one added again counts on from where it was, and the clock keeps
        # a database put back from an older copy from handing out a number
        # a browser has already seen.
        row.revision = max(row.revision + 1, int(time.time() * 1000))
        session.query(SkillSourcePreview).filter_by(source_id=source.id).delete(synchronize_session=False)
        session.add_all(
            SkillSourcePreview(source_id=source.id, path=path, text=kept["text"], files=kept["files"])
            for path, kept in got.previews.items()
        )
        session.commit()
        return "changed"


def read_sources(session_factory: Callable[[], Session], config: Config, storage: StorageClient | None) -> dict[str, str]:
    """Read every source the room has and say how each went, by its spec.

    A repository is asked for once, for every source that names a folder in
    it, and `READERS` repositories are asked side by side, so one that is
    slow or gone holds up nobody: each has its own deadline, and one that
    fails, for any reason, never stops the next. No session is open while a
    host is asked (a download takes seconds, and a transaction held across
    it pins a connection for all of them), and only this thread writes.
    What the room held of a source it no longer reads is let go (its row
    stays, empty, for its revision alone), and the room's record of its own
    catalog is set again from the catalog."""
    with session_factory() as session:
        wanted = sources(session, config)
        keep = {source.id for source in wanted}
        rows = {row.source_id: row for row in session.query(SkillSourceListing).all()}
        for row in rows.values():
            if row.source_id in keep or row.read_at is None:
                continue
            session.query(SkillSourcePreview).filter_by(source_id=row.source_id).delete(synchronize_session=False)
            row.entries, row.count, row.commit, row.etag = [], 0, "", ""
            row.read_at = row.tried_at = row.reading_since = row.last_error = None
        # Only a copy that was read whole, by this version of the reader,
        # is worth asking the host to confirm.
        etags: dict[str, str | None] = {}
        for source in wanted:
            row = rows.get(source.id)
            if row is None:
                row = SkillSourceListing(source_id=source.id, spec=source.spec, commit="", etag="", entries=[], count=0,
                                         revision=0)
                session.add(row)
            row.spec, row.reading_since = source.spec, _now()
            version, _, kept_etag = row.etag.partition(":")
            etags[source.id] = kept_etag if row.read_at is not None and version == str(LISTING_VERSION) else None
        session.commit()

    by_repository: dict[str, list[Source]] = {}
    for source in wanted:
        by_repository.setdefault(source.archive_url, []).append(source)
    out: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=READERS, thread_name_prefix="skill-source") as pool:
        asked = {}
        for url, members in by_repository.items():
            # One conditional request answers for every source in the
            # repository only when all of them hold the same copy of it.
            held = {etags[source.id] for source in members}
            etag = held.pop() if len(held) == 1 else None
            asked[pool.submit(_ask, url, members, etag or "")] = members
        for done in as_completed(asked):
            answer = done.result()
            for source in asked[done]:
                try:
                    out[source.spec] = _keep(session_factory, source, answer, etags[source.id] is not None)
                except Exception:
                    log.exception("keeping what the skill source %s holds failed", source.spec)
                    out[source.spec] = "failed"
                    _give_up(session_factory, source)
    try:
        sync_added(session_factory, storage, config)
    except Exception:
        log.exception("the room's record of its community skills could not be set from the catalog")
    return out


def _give_up(session_factory: Callable[[], Session], source: Source) -> None:
    """Say on the source's row that a read ended, when it ended somewhere
    `read_source` does not answer for."""
    try:
        with session_factory() as session:
            row = session.get(SkillSourceListing, source.id)
            if row is not None:
                row.tried_at, row.reading_since = _now(), None
                row.last_error = "the room could not keep what it read"
                session.commit()
    except Exception:
        log.exception("the skill source %s could not be marked as not read", source.spec)


class Reader:
    """Reads the room's sources, one read at a time: in this process by a
    lock, and across every instance by the sources' own advisory lock, so two
    instances never download the same archives side by side. Whoever finds a
    read already under way leaves it to that one."""

    def __init__(self, session_factory: Callable[[], Session], config: Callable[[], Config],
                 storage: Callable[[], StorageClient | None]) -> None:
        self._session_factory, self._config, self._storage = session_factory, config, storage
        self._lock = threading.Lock()
        self._starting = threading.Lock()
        self._thread: threading.Thread | None = None

    def read_now(self) -> dict[str, str] | None:
        """Read every source now. None when a read is already under way,
        here or on another instance."""
        config, storage = self._config(), self._storage()
        if storage is None or not config.skills_bucket:
            return {}  # no catalog to add a skill to, so nothing to list
        if not self._lock.acquire(blocking=False):
            return None
        try:
            with self._session_factory() as session:
                engine = session.get_bind()
            with single_sweeper(engine, SOURCES_LOCK_ID) as mine:
                if not mine:
                    return None
                return read_sources(self._session_factory, config, storage)
        finally:
            self._lock.release()

    def start(self) -> bool:
        """Read every source in the background. False when this process is
        already reading, which is the same read."""
        with self._starting:
            if self._lock.locked() or (self._thread is not None and self._thread.is_alive()):
                return False
            thread = threading.Thread(target=self._quietly, daemon=True, name="skill-sources")
            self._thread = thread
            thread.start()
            return True

    def _quietly(self) -> None:
        try:
            self.read_now()
        except Exception:  # a background read never dies loudly; the next one tries again
            log.exception("reading the room's skill sources failed")

    def settle(self, timeout: float = 10.0) -> None:
        """Wait for a read `start` began. For tests."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)


async def read_loop(app: Any, *, first_s: float = READ_FIRST_S, interval_s: float = READ_INTERVAL_S) -> None:
    """Keep the room's copy of its skill sources: once shortly after start,
    then every `interval_s`. A room with no catalog to add to reads nothing."""
    import asyncio

    reader: Reader | None = getattr(app.state, "skill_sources", None)
    if reader is None:
        return
    delay = first_s
    while True:
        await asyncio.sleep(delay)
        delay = interval_s
        try:
            out = await asyncio.to_thread(reader.read_now)
            if out is None:
                log.info("the skill sources are being read elsewhere; left to that read")
            elif any(v != "unchanged" for v in out.values()):
                log.warning("skill sources read: %s", out)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reading the room's skill sources failed")


def room_keeps_its_catalog(storage: StorageClient, config: Config) -> bool:
    """Whether the catalog's index is the room's to write."""
    return bool(config.skills_bucket) and read_marketplace_catalog(storage, config.skills_bucket) is None


def kept_catalog(session: Session) -> dict[str, Any]:
    """What the room recorded about its own catalog: whether it is the
    room's to write (`writable`, None until the first read) and the community
    skills in it, by id (`added`)."""
    kept = admin_store.get_setting(session, ADDED) or {}
    added_ = kept.get("added")
    return {"writable": kept.get("writable"), "added": dict(added_) if isinstance(added_, dict) else {}}


def _record_catalog(session: Session, value: dict[str, Any]) -> None:
    if admin_store.get_setting(session, ADDED) != value:
        # Not an admin's change: the add or the remove beside it is the event.
        admin_store.put_setting(session, ADDED, value, actor="room", recorded=False)


def _added_in(index: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """The community skills in a catalog index, by id, as the room records
    them: where each came from, at which commit, and its publisher's vendor
    when that place is a verified source. A skill copied before the room
    knew its publishers says no vendor of its own, so the place it came
    from is asked: the repository and the folder its own folder sits in."""
    out: dict[str, dict[str, str]] = {}
    for e in index:
        origin = e.get("community")
        if not isinstance(origin, dict) or e.get("archived"):
            continue
        repo, path = str(origin.get("source", "")), str(origin.get("path", ""))
        vendor = str(origin.get("vendor") or "")
        if not vendor:
            folder = str(PurePosixPath(path).parent)
            seed = skill_publishers.seed_at(repo, "" if folder == "." else folder)
            vendor = seed.vendor if seed is not None else ""
        out[e["id"]] = {"source": repo, "path": path, "commit": str(origin.get("commit", "")),
                        **({"vendor": vendor} if vendor else {})}
    return out


def sync_added(session_factory: Callable[[], Session], storage: StorageClient | None, config: Config) -> None:
    """Set the room's record of its catalog from the catalog itself, so a
    catalog changed from somewhere else is caught up with on the next read."""
    if storage is None or not config.skills_bucket:
        return
    writable = room_keeps_its_catalog(storage, config)
    try:
        index = personas.read_index(storage, config.skills_bucket, "")
    except (ClientError, ValueError):
        index = []
    with session_factory() as session:
        _record_catalog(session, {"writable": writable, "added": _added_in(index)})
        session.commit()


def state(session: Session, config: Config) -> dict[str, Any]:
    """The admin page's first answer: each source and where the room's copy
    of it stands, plus which skills the room's catalog already has. Small,
    and read from the database alone. A source's entries are a second
    answer (`entries`), asked for by revision.

    A source says what it is: the repository (`repo`) and folder (`under`)
    it reads, whether it is verified and for which vendor, its `terms`, a
    `note` a person reads beside it, and `when_connected` for one whose
    skills are listed only when the page is kept to the room's connections.
    `connected` is the vendors this room holds a connection to, `publishers`
    the name of every vendor the answer mentions, and `verified` the
    verified sources the room could read, as its settings write them."""
    wanted = sources(session, config)
    rows = {row.source_id: row for row in session.query(SkillSourceListing).all()}
    now = _now()
    out = []
    for source in wanted:
        row = rows.get(source.id)
        reading = (row is not None and row.reading_since is not None
                   and (now - row.reading_since).total_seconds() < READING_STALE_S)
        # Entries exist to be asked for only once a read has worked.
        read = row is not None and row.read_at is not None
        seed = source.seed
        out.append({
            "id": source.id, "spec": source.spec, "page": source.page, "repo": source.repo, "under": source.under,
            "verified": source.verified, "vendor": source.vendor, "terms": source.terms,
            "note": seed.note if seed is not None else "",
            "when_connected": seed.when_connected if seed is not None else False,
            "commit": row.commit if read else "",
            "count": row.count if read else 0,
            "revision": row.revision if read else 0,
            "read_at": rfc3339(row.read_at) if read else None,
            "tried_at": rfc3339(row.tried_at) if row is not None else None,
            "reading": reading,
            "error": f"{source.spec} could not be read: {row.last_error}" if row is not None and row.last_error else None,
        })
    connected = skill_publishers.connected(session)
    return {"sources": out, **kept_catalog(session), "connected": connected,
            "publishers": skill_publishers.names([*connected, *(p.id for p in skill_publishers.PUBLISHERS)]),
            "verified": skill_publishers.seed_specs()}


def revision_of(session: Session, config: Config, source_id: str) -> int:
    """The revision of one source's entries the room holds now."""
    source = _source(session, config, source_id)
    row = session.get(SkillSourceListing, source.id)
    if row is None or row.read_at is None:
        raise CommunityRefused(f"the room has not read {source.spec} yet")
    return row.revision


def entries(session: Session, config: Config, source_id: str, revision: int | None = None) -> dict[str, Any]:
    """One source's entries as the room holds them. With `revision`, exactly
    that revision or a refusal, since the caller may keep the answer for good."""
    source = _source(session, config, source_id)
    row = session.get(SkillSourceListing, source.id)
    if row is None or row.read_at is None:
        raise CommunityRefused(f"the room has not read {source.spec} yet")
    if revision is not None and revision != row.revision:
        raise CommunityRefused(f"the room holds a newer reading of {source.spec}; ask for the sources again")
    return {"id": source.id, "revision": row.revision, "commit": row.commit, "skills": list(row.entries)}


def _files(archive: bytes, spec: str, path: str) -> list[tuple[str, bytes]]:
    """One skill's folder out of a repository archive, under the room's
    caps, with the repository's own licence and notice files beside the
    skill's when the skill has none of that kind: a copy keeps them."""
    folder = PurePosixPath(path)
    try:
        _, members, tar = _members(archive)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise CommunityRefused(f"what {spec} sent is not a repository archive ({type(exc).__name__})") from None
    with tar:
        out, total, notices = [], 0, []
        for member in members:
            inner = _inner(member.name)
            if inner is not None and len(inner.parts) == 1 and _is_notice(inner.name) and member.size < 200_000:
                notices.append((inner.name, tar.extractfile(member).read()))
            if inner is None or folder not in inner.parents:
                continue
            relative = inner.relative_to(folder)
            total += member.size
            if len(out) >= MAX_FILES or total > MAX_SKILL_BYTES:
                raise CommunityRefused(f"that skill is larger than the room takes ({MAX_FILES} files, "
                                       f"{MAX_SKILL_BYTES // (1024 * 1024)} MB)")
            out.append((str(relative), tar.extractfile(member).read()))
    if not any(name == "SKILL.md" for name, _ in out):
        raise CommunityRefused(f"{spec} holds no skill at {path}")
    has = {name.upper()[:5] for name, _ in out if "/" not in name and _is_notice(name)}
    return out + [(name, data) for name, data in notices if name.upper()[:5] not in has]


def fetch_skill(source: Source, commit: str, path: str) -> list[tuple[str, bytes]]:
    """One skill's files from its source at `commit`, the commit the room's
    listing was read at, so what was previewed is what is copied. The
    archive is read for this one folder and let go."""
    try:
        fetched = download(source.archive_at(commit) if commit else source.archive_url)
    except httpx.HTTPError as exc:
        raise CommunityRefused(f"{source.host} did not answer ({type(exc).__name__})") from None
    if fetched.archive is None:
        raise CommunityRefused(f"{source.host} sent nothing for {source.spec}")
    try:
        there = _members(fetched.archive)[0]
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise CommunityRefused(f"what {source.spec} sent is not a repository archive ({type(exc).__name__})") from None
    if commit and there and there != commit:
        raise CommunityRefused(f"{source.spec} sent a different version than the one the room listed; "
                               "refresh the sources and try again")
    return _files(fetched.archive, source.spec, path)


def preview(session: Session, config: Config, source_id: str, path: str) -> dict[str, Any]:
    """A skill's instructions and the names of its files, before it is
    added, from the room's own copy."""
    source = _source(session, config, source_id)
    row = session.get(SkillSourceListing, source.id)
    kept = session.get(SkillSourcePreview, (source.id, path))
    if row is None or kept is None:
        raise CommunityRefused(f"the room holds no skill at {path} from {source.spec}; refresh the sources and look again")
    return {"source": source.spec, "path": path, "commit": row.commit, "text": kept.text, "files": list(kept.files)}


def _source(session: Session, config: Config, source_id: str) -> Source:
    for source in sources(session, config):
        if source.id == source_id:
            return source
    raise CommunityRefused("that is not one of the room's skill sources")


def add(session: Session, storage: StorageClient, config: Config, *, source_id: str, path: str, actor: str,
        now: str) -> dict[str, Any]:
    """Copy one skill into the room's catalog at the commit the room's
    listing of its source was read at, and list it. Adding one the room
    already has from the same place brings it to that commit. Answers the
    catalog entry."""
    if not room_keeps_its_catalog(storage, config):
        raise CommunityRefused("this room's skills catalog is published from a repository, so the room does not write to "
                               "it; add the skill to that repository instead")
    source = _source(session, config, source_id)
    row = session.get(SkillSourceListing, source.id)
    if row is None or row.read_at is None:
        raise CommunityRefused(f"the room has not read {source.spec} yet")
    skill = next((dict(s) for s in row.entries if s["path"] == path), None)
    if skill is None:
        raise CommunityRefused(f"{source.spec} holds no skill at {path}")
    commit = row.commit
    if skill.get("terms") == LINK:
        raise CommunityRefused(f"{skill['name']} is listed with a link only: its publisher's terms do not allow a copy. "
                               f"Read it at {source.page_of(commit, path)}")
    # Nothing is held open while the host is asked for the skill's files.
    session.rollback()
    files = fetch_skill(source, commit, path)
    text = next(data for name, data in files if name == "SKILL.md").decode("utf-8", "replace")
    try:
        _validate_content(text)
        _validate_frontmatter(text)
    except SkillsError as exc:
        raise CommunityRefused(f"{skill['name']} does not meet the room's rules for a skill: {exc}") from None
    bucket = config.skills_bucket
    entries_ = personas.read_index(storage, bucket, "")
    there = next((e for e in entries_ if e["id"] == skill["id"]), None)
    origin = {"source": source.repo, "path": path, "commit": commit, "license": skill["license"], "page": source.page,
              **({"vendor": source.vendor, "verified": True} if source.verified else {})}
    if there is not None and not there.get("archived"):
        mine = there.get("community") if isinstance(there.get("community"), dict) else None
        if mine is None or (mine.get("source"), mine.get("path")) != (source.repo, path):
            raise CommunityRefused(f"the room's catalog already has a skill called {skill['id']}"
                                   + (f", from {mine.get('source')}" if mine else ""))
    prefix = f"{SHARED_GROUP}/{skill['id']}/"
    for name, data in files:
        storage.write_bytes(bucket, prefix + name, data, metadata={"source-sha": commit} if name == "SKILL.md" else None)
    storage.write_bytes(bucket, prefix + "SOURCE.json",
                        json.dumps({**origin, "added_by": actor, "added_at": now}, indent=2).encode(), content_type="application/json")
    entry = {"id": skill["id"], "name": skill["name"], "description": skill["description"], "team": SHARED_GROUP,
             "tags": [VERIFIED_TAG, source.vendor] if source.verified else [TAG], "sha": commit, "builtin": False,
             "community": origin}
    index = [e for e in entries_ if e["id"] != skill["id"]] + [entry]
    personas._write_index(storage, bucket, "", index)
    # The room's record follows the index just written, whole, so it is
    # right from the first add, also in a room that has not read yet.
    _record_catalog(session, {"writable": True, "added": _added_in(index)})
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
    index = [e for e in entries if e["id"] != skill_id]
    personas._write_index(storage, config.skills_bucket, "", index)
    _record_catalog(session, {"writable": True, "added": _added_in(index)})
    admin_store.record(session, actor=actor, action="skills.community.remove", object_type="skill", object_id=skill_id,
                       before=there["community"], after=None, landed=admin_store.LANDED_APPLIED,
                       landed_detail="taken off the room's catalog")
    return {"id": skill_id, "removed": True}
