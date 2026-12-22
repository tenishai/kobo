"""Skills module: read, edit, and delete an agent's local, guardrail-authored
skills (`bundle/skills/<id>/SKILL.md` in the agent's repo — the same bundle
of record `kobo_api.knowledge` operates on for seed-memory files), plus
pulling a skill straight from the org's skills catalog (the GCS bucket
`kobo_api.steps._stage_skills` reads at provision time) into an agent's repo.

Every operation here clones the repo fresh into a `tempfile.TemporaryDirectory`
and discards it before returning — there is no local working copy kept around
between calls, mirroring `kobo_api.knowledge` (and, via `kobo_api.steps`, the
rest of kobo_api's treatment of a repo clone as a disposable means to an end,
never state of its own). Every write holds the agent's repo write lock
(`kobo_api.repo_lock`) from clone to push, so two writes to one agent queue
rather than race (issue #268); reads take no lock.

`add_catalog_skill` reuses `kobo_api.steps._materialize_catalog_skill` — the
exact same containment-checked bucket download `_stage_skills` runs at
provision time — so a skill added here after a provision, and one a fresh
provision stages from scratch, are always materialized identically. That
includes the marketplace dialect (persona-metadata plan Task 1b):
`add_catalog_skill` hoists `kobo_api.search.read_marketplace_catalog` once,
same as `_stage_skills` does, and passes it through, rather than defaulting
`_materialize_catalog_skill`'s `marketplace_catalog` argument to `None` and
always falling through to the legacy team-prefixed path.

Listing what an agent carries never clones: the Skills tab answers from the
room's ledger (`Agent.skills`), and `Reconciler` sets the ledger against the
agent's files in the background (`reconcile_once`, `merge_ledger`).

Every mutation re-derives the agent card (`kobo_api.composer.
refresh_agent_card`) in the same commit as the skill change, so the card's
`skills` list is always the bundle's (issue #147).
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.orm import Session

from kobo_api import delivery
from kobo_api.clients import ClientError, GitHubClient, StorageClient
from kobo_api.composer import refresh_agent_card, update_agent_yaml_skills_load
from kobo_api.config import Config
from kobo_api.kinds import is_connected
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock
from kobo_api.search import read_marketplace_catalog
from kobo_api.steps import _materialize_catalog_skill

log = logging.getLogger(__name__)

# 1-40 chars: a lowercase letter, then lowercase/digit/hyphen — no path
# separators, no leading digit/hyphen. Unlike KNOWLEDGE_FILENAME_RE
# (kobo_api.knowledge), a skill id names a whole directory
# (bundle/skills/<id>/), not one file, so there's no ".md" suffix to match.
SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")

SKILL_MAX_BYTES = 65536

# A leading `---`-fenced block, DOTALL so `.` spans the block's newlines.
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


class SkillsError(Exception):
    """A skill id failed validation, a save's content was empty, too large,
    or missing required frontmatter, a lookup/removal named a skill that
    isn't there locally, or a catalog add named a skill the catalog no
    longer serves."""


def _validate_skill_id(skill_id: str) -> None:
    if not SKILL_ID_RE.fullmatch(skill_id):
        raise SkillsError(f"invalid skill id: {skill_id!r}")


def _validate_content(content: str) -> None:
    size = len(content.encode("utf-8"))
    if size == 0:
        raise SkillsError("skill file content must not be empty")
    if size > SKILL_MAX_BYTES:
        raise SkillsError(
            f"skill file content is {size} bytes, exceeds the "
            f"{SKILL_MAX_BYTES}-byte limit"
        )


def _validate_frontmatter(content: str) -> None:
    match = _FRONTMATTER_RE.match(content)
    if not match:
        raise SkillsError("skill frontmatter is missing — start the file with a --- block")
    block = match.group(1)
    for field in ("name", "description"):
        if not re.search(rf"^{field}\s*:\s*\S", block, re.MULTILINE):
            raise SkillsError(f"skill frontmatter needs a {field}: line")


_DESCRIPTION_MAX = 160


def _first_line(body: str) -> str:
    """The first non-empty line of a body, without a leading heading mark,
    trimmed to what a description line may hold."""
    for line in body.splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            return text[:_DESCRIPTION_MAX]
    return ""


def ensure_frontmatter(content: str, skill_id: str) -> str:
    """Content with the frontmatter a skill file must carry (issue #265).

    An owner who types a plain sentence into the new-skill box has written
    the skill, not the file format. With no `---` block at the top, one is
    written for them: `name:` is the skill id, `description:` the first
    line of what they wrote. A block that is there but lacks one of the two
    lines gets that line the same way. What they wrote is never changed,
    only prefixed. The result still goes through `_validate_frontmatter`,
    so a block this cannot complete (nothing to describe) is refused as
    before.
    """
    match = _FRONTMATTER_RE.match(content)
    if not match:
        description = _first_line(content)
        if not description:
            return content
        return f"---\nname: {skill_id}\ndescription: {description}\n---\n\n{content}"
    block, body = match.group(1), content[match.end():]
    lines = block.splitlines()
    if not re.search(r"^name\s*:\s*\S", block, re.MULTILINE):
        lines.insert(0, f"name: {skill_id}")
    if not re.search(r"^description\s*:\s*\S", block, re.MULTILINE):
        description = _first_line(body)
        if description:
            lines.append(f"description: {description}")
    rebuilt = "\n".join(lines)
    if rebuilt == block:
        return content
    return f"---\n{rebuilt}\n---\n{body}"


def _admit_skills_load(workdir: Path, repo: str) -> None:
    """Add `skills.load` to the agent's allow list in the same commit as the
    skill (issue #137), so a skill added after birth is reachable on daedalus
    0.5.0 the way a skill composed at birth is. A bundle whose agent.yaml
    can't be edited still gets its skill; the warning names why the tool
    wasn't added."""
    try:
        update_agent_yaml_skills_load(workdir / "bundle")
    except ClientError as exc:
        log.warning("skills: %s: skills.load not added to tools.allow: %s", repo, exc)


def add_catalog_skill(
    github: GitHubClient,
    storage: StorageClient,
    config: Config,
    repo: str,
    skill_id: str,
    team: str,
    *,
    replace: bool = False,
) -> tuple[str, str]:
    """Materialize the catalog skill `<team>/<skill_id>/` into `repo`'s
    `bundle/skills/<skill_id>/` and push it. With `replace`, the directory
    is emptied first so the push is the catalog's current version exactly,
    in one commit (issue #182: a refresh used to be a remove and an add,
    two commits and two rolls).

    Reuses `kobo_api.steps._materialize_catalog_skill` — the exact same
    containment-checked bucket download a fresh provision runs
    (`_stage_skills`) — so a skill picked here later downloads identically
    to one picked at provision time. That includes the marketplace dialect
    (persona-metadata plan Task 1b): mirroring `_stage_skills`' own hoisted
    pattern, this reads the bucket's dialect probe
    (`kobo_api.search.read_marketplace_catalog`) once, up front, and passes
    it through, so a marketplace-dialect bucket resolves via the
    version-pinned path here exactly as it does at provision time — never
    silently falling through to the legacy team-prefixed listing (which
    would 404 for a skill the marketplace dialect never wrote under a
    team-prefixed key at all). Its `RuntimeError` (raised when the catalog
    no longer serves the skill) is re-raised as `SkillsError`, message
    preserved verbatim, so every caller-facing error out of this module is
    a `SkillsError`.

    Returns `(commit_sha, current_source_sha)`: the pushed commit's local
    sha (`github.local_head` — a fresh clone's own HEAD right after the
    push, not a GitHub API read that could lag behind it, same reasoning as
    `kobo_api.knowledge.save_knowledge_file`) alongside the catalog's
    current `source-sha` for this skill (`""` if the publisher set none) —
    the sha a caller would record on the agent row as this pick's pin.
    """
    _validate_skill_id(skill_id)
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        marketplace_catalog = read_marketplace_catalog(storage, config.skills_bucket)
        source_sha = _write_catalog_skill(
            workdir, storage, config, team, skill_id, marketplace_catalog, replace=replace
        )
        _admit_skills_load(workdir, repo)
        refresh_agent_card(workdir / "bundle")
        verb = "refresh" if replace else "add"
        delivery.push(github, workdir, f"kobo: {verb} skill {skill_id}")
        return github.local_head(workdir), source_sha


def _write_catalog_skill(
    workdir: Path,
    storage: StorageClient,
    config: Config,
    team: str,
    skill_id: str,
    marketplace_catalog: dict[str, dict] | None,
    *,
    replace: bool,
) -> str:
    """Materialize one catalog skill into the clone at `workdir` and return
    its current source-sha. The one download step `add_catalog_skill` and
    `add_catalog_skills` share. A skill the catalog no longer serves leaves
    no directory behind (so a batch commit never carries an empty
    `bundle/skills/<id>/`) and raises `SkillsError`, message preserved."""
    skill_dir = workdir / "bundle" / "skills" / skill_id
    if replace and skill_dir.exists():
        shutil.rmtree(skill_dir)
    skill_dir.mkdir(parents=True, exist_ok=True)
    try:
        return _materialize_catalog_skill(
            storage, config, team, skill_id, skill_dir, marketplace_catalog
        )
    except RuntimeError as exc:
        shutil.rmtree(skill_dir, ignore_errors=True)
        raise SkillsError(str(exc)) from exc


def _write_held_skill(workdir: Path, skill_id: str, files: list[tuple[str, bytes]]) -> None:
    """Write a skill whose files the caller already holds into the clone at
    `workdir`, in place of whatever is there under its name. Each file
    stays under the skill's own folder, the same rule a catalog skill's
    download keeps (`kobo_api.steps._materialize_catalog_skill`)."""
    _validate_skill_id(skill_id)
    skill_dir = workdir / "bundle" / "skills" / skill_id
    if skill_dir.exists():
        shutil.rmtree(skill_dir)
    skill_dir.mkdir(parents=True)
    root = skill_dir.resolve()
    try:
        for name, data in files:
            target = skill_dir / name
            if not target.resolve().is_relative_to(root):
                raise SkillsError(f"skill {skill_id!r} has a file that would be written outside its folder: {name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    except SkillsError:
        shutil.rmtree(skill_dir, ignore_errors=True)
        raise


def add_catalog_skills(
    github: GitHubClient,
    storage: StorageClient,
    config: Config,
    repo: str,
    picks: list[tuple[str, str]],
    *,
    held: dict[str, list[tuple[str, bytes]]] | None = None,
) -> tuple[str, dict[str, str], list[tuple[str, str]]]:
    """Materialize several catalog skills (`(skill_id, team)` pairs) into
    `repo` in ONE clone, one commit and one push (issue #266: one rebuild
    for the whole pick, not one per skill).

    `held` is skills whose files the caller already holds, by skill id: a
    publisher's skill at the commit the room read
    (`kobo_api.community_skills.take`). Each goes into the same commit, in
    place of whatever the agent has under that name, so the same call
    brings a skill the agent already carries to a newer commit.

    Each skill is validated and downloaded on its own; one that fails (a
    bad id, or a skill the catalog no longer serves) is refused with its
    `SkillsError` message and the rest still land. Returns
    `(commit_sha, landed, refused)`: `landed` maps each skill id that was
    written to its catalog source-sha (same pin `add_catalog_skill`
    returns; "" for a held skill, whose caller knows its commit),
    `refused` lists `(skill_id, reason)` pairs in request order.
    Raises `SkillsError` (the first refusal's message) when nothing could
    land, so nothing is cloned or pushed for an all-bad request.
    """
    held = held or {}
    refused: list[tuple[str, str]] = []
    valid: list[tuple[str, str]] = []
    for skill_id, team in picks:
        try:
            _validate_skill_id(skill_id)
        except SkillsError as exc:
            refused.append((skill_id, str(exc)))
            continue
        valid.append((skill_id, team))
    if not valid and not held:
        raise SkillsError(refused[0][1])
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        marketplace_catalog = read_marketplace_catalog(storage, config.skills_bucket) if valid else None
        landed: dict[str, str] = {}
        for skill_id, team in valid:
            try:
                landed[skill_id] = _write_catalog_skill(
                    workdir, storage, config, team, skill_id, marketplace_catalog, replace=False
                )
            except SkillsError as exc:
                refused.append((skill_id, str(exc)))
        for skill_id, files in held.items():
            try:
                _write_held_skill(workdir, skill_id, files)
                landed[skill_id] = ""
            except SkillsError as exc:
                refused.append((skill_id, str(exc)))
        if not landed:
            raise SkillsError(refused[0][1])
        _admit_skills_load(workdir, repo)
        refresh_agent_card(workdir / "bundle")
        delivery.push(github, workdir, f"kobo: add skills {', '.join(landed)}")
        return github.local_head(workdir), landed, refused


def remove_skill(github: GitHubClient, repo: str, skill_id: str) -> str:
    """Delete `bundle/skills/<skill_id>/` (the whole tree) from `repo` and
    push the removal.

    Raises `SkillsError` if the directory isn't there to delete — a stale
    UI state (someone else already removed it) is a real error here, same
    as `kobo_api.knowledge.delete_knowledge_file`'s missing-file case.
    """
    _validate_skill_id(skill_id)
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        skill_dir = workdir / "bundle" / "skills" / skill_id
        if not skill_dir.is_dir():
            raise SkillsError(f"skill not found: {skill_id}")
        shutil.rmtree(skill_dir)
        refresh_agent_card(workdir / "bundle")
        delivery.push(github, workdir, f"kobo: remove skill {skill_id}")
        return github.local_head(workdir)


def read_local_skill(github: GitHubClient, repo: str, skill_id: str) -> str:
    """The current content of `repo`'s `bundle/skills/<skill_id>/SKILL.md`.

    Raises `SkillsError` if the file isn't there — unlike
    `kobo_api.knowledge.read_knowledge`'s whole-directory listing (where an
    empty result is a valid state), a caller asking to read one specific
    skill id that doesn't exist is asking about something that isn't there.
    """
    _validate_skill_id(skill_id)
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        target = workdir / "bundle" / "skills" / skill_id / "SKILL.md"
        if not target.is_file():
            raise SkillsError(f"skill not found: {skill_id}")
        return target.read_text(encoding="utf-8")


def list_repo_skills(github: GitHubClient, repo: str) -> list[str]:
    """Every skill id present in `repo`'s bundle/skills/ -- the runtime
    truth-set a check of the agent's skills reads. A skill is a directory
    holding a SKILL.md; anything else under bundle/skills/ is ignored,
    matching what the bundle loader itself registers. Same clone-a-tempdir
    pattern as every other function in this module. Never called on a
    request: `reconcile_once` is its one caller, and that runs behind one.
    """
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        skills_dir = workdir / "bundle" / "skills"
        if not skills_dir.is_dir():
            return []
        return sorted(
            entry.name
            for entry in skills_dir.iterdir()
            if entry.is_dir() and (entry / "SKILL.md").is_file()
        )


# --- The ledger and the agent's own files ---------------------------------
#
# `Agent.skills` is the room's ledger of what an agent carries, and the
# Skills tab answers from it at once. The agent's repository is the truth
# the ledger follows: a person can merge a skill into it, or take one out,
# without the room being told. A check sets the ledger against the files,
# off the request path. It runs when somebody looks at an agent's skills
# and the last check is older than `RECONCILE_EVERY_S`, and after each
# change the room itself makes to that agent's skills.

# The least time between two checks of one agent that nothing forced.
RECONCILE_EVERY_S = 10 * 60
# A check started this long ago that has not finished is no longer waited
# for: it could not read the files, or its process went away. A clone of an
# agent's repository takes a few seconds.
RECONCILE_GIVE_UP_S = 45


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def check_due(agent: Agent, *, now: datetime | None = None) -> bool:
    """Whether an unforced check of this agent's skills may start: none was
    started, by any instance, in the last `RECONCILE_EVERY_S`."""
    tried = agent.skills_check_tried_at
    return tried is None or ((now or _utcnow()) - tried).total_seconds() >= RECONCILE_EVERY_S


def check_running(agent: Agent, *, now: datetime | None = None) -> bool:
    """Whether a check of this agent's skills is under way on some instance:
    one was started after the last one that finished, and recently enough to
    still be running."""
    tried, checked = agent.skills_check_tried_at, agent.skills_checked_at
    if tried is None or (checked is not None and checked >= tried):
        return False
    return ((now or _utcnow()) - tried).total_seconds() < RECONCILE_GIVE_UP_S


def merge_ledger(before: list[dict], ledger: list[dict], repo_ids: list[str]) -> list[dict]:
    """The ledger as a listing of the agent's files says it should be.

    `before` is the ledger as it stood when the check began, `ledger` as it
    stands now, `repo_ids` the listing taken in between. Entries keep what
    the room knows about them (a catalog pick's team and version). An id
    only the files have joins as a local skill; an entry the files lack is
    dropped. Both only for names the ledger held the same way before and
    after: a name that arrived or left while the listing was being taken is
    a change the room made meanwhile, which the listing may predate, so it
    is left as the room wrote it for the next check to look at. That is
    what keeps a check from removing a skill added a second ago, or from
    bringing back one just removed.
    """
    present = set(repo_ids)
    was = {entry["name"] for entry in before}
    kept = [entry for entry in ledger if entry["name"] in present or entry["name"] not in was]
    names = {entry["name"] for entry in kept}
    return kept + [
        {"name": skill_id, "source": "local"}
        for skill_id in repo_ids
        if skill_id not in names and skill_id not in was
    ]


def reconcile_once(
    session_factory: Callable[[], Session], github: GitHubClient, agent_name: str, *, force: bool = False
) -> str:
    """One check of one agent's skills against its files. Answers `checked`,
    `not due` (another check was started within `RECONCILE_EVERY_S`, here or
    on another instance, and this one was not forced), `skipped` (nothing to
    check: no such agent, not ready, or one that runs its team's own code)
    or `unreachable` (the files could not be read; the ledger is untouched).

    Claimed before the clone by moving `skills_check_tried_at` in one
    conditional UPDATE, so two instances asked at the same moment make one
    clone between them. No session is open while the repository is cloned.
    """
    started = _utcnow()
    with session_factory() as session:
        agent = session.query(Agent).filter_by(name=agent_name).first()
        if (
            agent is None
            or agent.status != AgentStatus.READY
            or not agent.repo_full_name
            or is_connected(agent)
        ):
            return "skipped"
        agent_id, repo, before = agent.id, agent.repo_full_name, list(agent.skills)
        claim = session.query(Agent).filter(Agent.id == agent_id)
        if not force:
            cutoff = started - timedelta(seconds=RECONCILE_EVERY_S)
            claim = claim.filter(
                or_(Agent.skills_check_tried_at.is_(None), Agent.skills_check_tried_at <= cutoff)
            )
        claimed = claim.update({Agent.skills_check_tried_at: started}, synchronize_session=False)
        session.commit()
        if not claimed:
            return "not due"

    try:
        repo_ids = list_repo_skills(github, repo)
    except ClientError as exc:
        # An unreachable repository is never evidence of absence.
        log.warning("skills: the files of %s could not be listed: %s", agent_name, exc)
        return "unreachable"

    with session_factory() as session:
        # Locked for the read-then-write, so a change the room commits at
        # this moment lands before or after it, never in between.
        agent = session.query(Agent).filter_by(id=agent_id).with_for_update().first()
        if agent is None:
            return "skipped"
        merged = merge_ledger(before, list(agent.skills), repo_ids)
        if merged != agent.skills:
            dropped = sorted({e["name"] for e in agent.skills} - {e["name"] for e in merged})
            if dropped:
                log.info("skills: %s no longer has %s in its files; taken off its list", agent_name, dropped)
            agent.skills = merged
        agent.skills_checked_at = _utcnow()
        session.commit()
    return "checked"


class Reconciler:
    """Starts checks of agents' skills in the background, one at a time per
    repository in this process. Asked again for a repository it is already
    checking, it does not start a second clone: an unforced ask is covered by
    the one running, and a forced one (the room just changed that agent's
    skills) makes it look once more when it is done, since the clone under
    way may predate the change."""

    def __init__(self, session_factory: Callable[[], Session], github: Callable[[], GitHubClient | None]) -> None:
        self._session_factory, self._github = session_factory, github
        self._lock = threading.Lock()
        # repository -> whether to look once more when the running check ends
        self._running: dict[str, bool] = {}
        self._threads: list[threading.Thread] = []
        self._armed = False

    def arm(self) -> None:
        """Let `soon` start checks. The room does this when it starts
        (`kobo_api.main._room_lifespan`); until then `soon` does nothing, so
        an app that was built and never started has no thread behind a
        request, the same as every other piece of the room's background
        work."""
        self._armed = True

    def soon(self, agent_name: str, repo: str | None, *, force: bool = False) -> bool:
        """Check `agent_name`'s skills against its files shortly. True when
        a check is running here afterwards."""
        if not self._armed or not repo or self._github() is None:
            return False
        with self._lock:
            if repo in self._running:
                if force:
                    self._running[repo] = True
                return True
            self._running[repo] = False
            thread = threading.Thread(
                target=self._run, args=(agent_name, repo, force), daemon=True, name=f"skills-check-{agent_name}"
            )
            self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()
        return True

    def _run(self, agent_name: str, repo: str, force: bool) -> None:
        try:
            while True:
                github = self._github()
                if github is not None:
                    reconcile_once(self._session_factory, github, agent_name, force=force)
                with self._lock:
                    if not self._running.get(repo):
                        return
                    self._running[repo] = False
                force = True
        except Exception:  # a background check never dies loudly; the next look starts another
            log.exception("skills: checking %s against its files failed", agent_name)
        finally:
            with self._lock:
                self._running.pop(repo, None)

    def settle(self, timeout: float = 10.0) -> None:
        """Wait for every check started here. For tests."""
        for thread in list(self._threads):
            thread.join(timeout)


def save_local_skill(github: GitHubClient, repo: str, skill_id: str, content: str) -> str:
    """Write (or overwrite) `bundle/skills/<skill_id>/SKILL.md` and push it.

    Validates, in order: the id (`SKILL_ID_RE`), the content's size (empty
    or over `SKILL_MAX_BYTES`), and the frontmatter (`_validate_frontmatter`
    — a leading `---` block with both a `name:` and `description:` line,
    the two fields a bundle loader needs to register the skill). Returns
    the pushed commit's local sha (`github.local_head`) even when `content`
    is byte-for-byte identical to what's already there — same truthful-no-op
    reasoning as `kobo_api.knowledge.save_knowledge_file`.
    """
    _validate_skill_id(skill_id)
    _validate_content(content)
    content = ensure_frontmatter(content, skill_id)
    _validate_frontmatter(content)
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        skill_dir = workdir / "bundle" / "skills" / skill_id
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
        _admit_skills_load(workdir, repo)
        refresh_agent_card(workdir / "bundle")
        delivery.push(github, workdir, f"kobo: update skill {skill_id}")
        return github.local_head(workdir)
