"""Repositories the room keeps itself, for a room with no GitHub.

An agent's files are a small git repository: a Dockerfile and `bundle/`.
Every part of the room that reads or changes them does it the same way: clone
the repository, read or edit the working tree, commit and push
(`kobo_api.clients.GitHubClient`). That was the room's one hard need for
GitHub. Here the room is its own host for those repositories: a repository
named `room/<agent>` lives in the room's database, and `RoomAwareGitHub`
answers the client's calls for it, so nothing that reads or edits an agent's
files knows the difference.

Where a room-kept repository lives:

- **Home: one row** (`room_repos`), holding the whole repository as a git
  bundle and its head commit. A bundle is a few kilobytes for an agent. A
  push replaces the row only if the head is still the one the pusher cloned
  from, the same rule a git host holds a push to, so two replicas cannot
  overwrite each other.
- **Cache: a bare repository per process**, under `cache_root`, rebuilt from
  the row whenever its head differs. Losing it loses nothing.

After a push the room delivers the new tree (`on_push`): for a folder agent
that is the folder the running set loads from, and the reload call. The row
records the last head that was delivered, so a push whose delivery failed is
delivered by the next save, and "is this file live" has an answer without
asking the pod.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from kobo_api.clients import (
    COMMIT_AUTHOR_EMAIL,
    COMMIT_AUTHOR_NAME,
    ClientError,
    RepoAccessInfo,
)
from kobo_api.kinds import KIND_DIRECTORY
from kobo_api.models import Agent, RoomRepo

log = logging.getLogger(__name__)

OWNER = "room"
BRANCH = "main"
MAX_READ_BYTES = 1024 * 1024


def repo_name(agent_name: str) -> str:
    return f"{OWNER}/{agent_name}"


def is_room_repo(repo: str | None) -> bool:
    return bool(repo) and repo.startswith(f"{OWNER}/")


def agent_of(repo: str) -> str:
    return repo.split("/", 1)[1]


# What git says when an object it has just written is not there for its own next step. Seen on
# a folder shared from the host (a Mac's, through Docker): the file is on disk a moment later.
_NOT_YET_VISIBLE = ("nonexistent object", "unable to read", "is corrupt")
_GIT_TRIES = 3


def _git(args: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    for attempt in range(1, _GIT_TRIES + 1):
        proc = subprocess.run(
            ["git", "-c", f"user.name={COMMIT_AUTHOR_NAME}", "-c", f"user.email={COMMIT_AUTHOR_EMAIL}",
             "-c", "init.defaultBranch=" + BRANCH, "-c", "safe.directory=*", *args],
            cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True, check=False,
        )
        # Only the steps that are safe to say twice: a commit made again is the same commit.
        if proc.returncode == 0 or attempt == _GIT_TRIES or args[0] not in ("commit", "add") or not any(
            sign in proc.stderr for sign in _NOT_YET_VISIBLE
        ):
            break
        log.warning("git %s could not see what it had just written; trying again (%d)", args[0], attempt)
        time.sleep(0.3 * attempt)
    if check and proc.returncode != 0:
        raise ClientError(f"git {args[0]} failed (rc={proc.returncode}): {proc.stderr.strip()[:300]}")
    return proc


class RoomRepoStore:
    """The room-kept repositories: the rows and this process's cache of them."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        cache_root: Path,
        *,
        on_push: Callable[[str, Path], None] | None = None,
    ):
        self._session_factory = session_factory
        self._cache_root = Path(cache_root)
        self._on_push = on_push
        self._locks: dict[str, threading.Lock] = {}
        self._locks_lock = threading.Lock()

    # ---- helpers ---------------------------------------------------------

    def _lock(self, repo: str) -> threading.Lock:
        with self._locks_lock:
            return self._locks.setdefault(repo, threading.Lock())

    def _bare_path(self, repo: str) -> Path:
        return self._cache_root / f"{agent_of(repo)}.git"

    def cached_head(self, repo: str) -> str | None:
        """The head of this process's copy of `repo`, or None with no copy."""
        return self._cached_head(repo)

    def _cached_head(self, repo: str) -> str | None:
        bare = self._bare_path(repo)
        if not bare.is_dir():
            return None
        proc = _git(["rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"], cwd=bare, check=False)
        return proc.stdout.strip() or None

    def _row(self, session: Session, repo: str) -> RoomRepo | None:
        return session.get(RoomRepo, repo)

    def _bundle_of(self, bare: Path) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "repo.bundle"
            _git(["bundle", "create", str(out), "--all"], cwd=bare)
            return out.read_bytes()

    def _hydrate(self, repo: str) -> Path:
        """This process's bare copy of `repo`, at the row's head."""
        bare = self._bare_path(repo)
        with self._session_factory() as session:
            row = self._row(session, repo)
            if row is None:
                raise ClientError(f"repo not found: {repo}")
            head, blob = row.head, bytes(row.bundle)
        if self._cached_head(repo) == head:
            return bare
        self._cache_root.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(bare, ignore_errors=True)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "repo.bundle"
            src.write_bytes(blob)
            _git(["clone", "--quiet", "--bare", str(src), str(bare)])
        return bare

    # ---- what the client asks -------------------------------------------

    def exists(self, repo: str) -> bool:
        with self._session_factory() as session:
            return self._row(session, repo) is not None

    def head(self, repo: str) -> str:
        with self._session_factory() as session:
            row = self._row(session, repo)
            if row is None:
                raise ClientError(f"repo not found: {repo}")
            return row.head

    def delivered_head(self, repo: str) -> str | None:
        with self._session_factory() as session:
            row = self._row(session, repo)
            return None if row is None else row.delivered_head

    def create_from_dir(self, repo: str, src: Path, *, delivered: bool = False, session: Session | None = None) -> None:
        """Make `src` (a composed tree) the first commit of a new repository.
        `delivered` is for a caller that has already put this tree where the
        agent runs from. `session` is for a caller already inside a
        transaction (a pipeline step): the row joins it, so the repository
        exists exactly when the agent's row says it does, and a second
        connection never waits on the caller's own writes."""
        with self._lock(repo):
            if session is None and self.exists(repo):
                raise ClientError(f"{repo} already exists")
            if not (src / ".git").exists():
                _git(["init", "--quiet"], cwd=src)
            _git(["checkout", "--quiet", "-B", BRANCH], cwd=src)
            _git(["add", "-A"], cwd=src)
            _git(["commit", "--quiet", "--allow-empty", "-m", "Initial commit"], cwd=src)
            bare = self._bare_path(repo)
            self._cache_root.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(bare, ignore_errors=True)
            _git(["clone", "--quiet", "--bare", str(src), str(bare)])
            _git(["remote", "remove", "origin"], cwd=src, check=False)
            _git(["remote", "add", "origin", str(bare)], cwd=src)
            head = self._cached_head(repo) or ""
            row = RoomRepo(name=repo, head=head, bundle=self._bundle_of(bare),
                           delivered_head=head if delivered else None,
                           updated_at=datetime.now(UTC).replace(tzinfo=None))
            if session is not None:
                session.merge(row)
                session.flush()
            else:
                with self._session_factory() as own:
                    own.add(row)
                    own.commit()
        if not delivered:
            self.deliver(repo)

    def clone(self, repo: str, dest: Path) -> None:
        with self._lock(repo):
            bare = self._hydrate(repo)
            _git(["clone", "--quiet", str(bare), str(dest)])

    def origin_repo(self, workdir: Path) -> str | None:
        """The room-kept repository `workdir` was cloned from, or None."""
        proc = _git(["config", "--get", "remote.origin.url"], cwd=workdir, check=False)
        url = proc.stdout.strip()
        if not url:
            return None
        try:
            path = Path(url).resolve()
        except OSError:
            return None
        if path.parent != self._cache_root.resolve() or path.suffix != ".git":
            return None
        return repo_name(path.stem)

    def pushed(self, repo: str, before: str | None) -> None:
        """Keep what was just pushed into the cache: replace the row if its
        head is still `before`, the head this push was built on."""
        with self._lock(repo):
            bare = self._bare_path(repo)
            head = self._cached_head(repo)
            if head is None or head == before:
                return
            blob = self._bundle_of(bare)
            with self._session_factory() as session:
                done = session.execute(
                    update(RoomRepo).where(RoomRepo.name == repo, RoomRepo.head == (before or ""))
                    .values(head=head, bundle=blob, updated_at=datetime.now(UTC).replace(tzinfo=None))
                )
                session.commit()
            if done.rowcount != 1:
                shutil.rmtree(bare, ignore_errors=True)
                raise ClientError(
                    f"{repo} changed while this was being saved; nothing was lost, try again"
                )

    def deliver(self, repo: str) -> None:
        """Hand the head tree to whatever runs the agent, when it has not
        been handed over yet. A failure leaves the row undelivered, and the
        next save delivers it."""
        if self._on_push is None:
            return
        with self._lock(repo):
            with self._session_factory() as session:
                row = self._row(session, repo)
                if row is None or row.delivered_head == row.head:
                    return
                head = row.head
            bare = self._hydrate(repo)
            with tempfile.TemporaryDirectory() as tmp:
                tree = Path(tmp) / "tree"
                _git(["clone", "--quiet", "--depth", "1", f"file://{bare}", str(tree)])
                shutil.rmtree(tree / ".git", ignore_errors=True)
                self._on_push(repo, tree)
            with self._session_factory() as session:
                session.execute(update(RoomRepo).where(RoomRepo.name == repo, RoomRepo.head == head)
                                .values(delivered_head=head))
                session.commit()

    def read_file(self, repo: str, path: str, ref: str | None = None) -> str | None:
        with self._lock(repo):
            try:
                bare = self._hydrate(repo)
            except ClientError:
                return None
            proc = subprocess.run(
                ["git", "-C", str(bare), "show", f"{ref or BRANCH}:{path}"], capture_output=True, check=False
            )
        if proc.returncode != 0 or len(proc.stdout) > MAX_READ_BYTES:
            return None
        try:
            return proc.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def list_root(self, repo: str) -> list[str]:
        with self._lock(repo):
            bare = self._hydrate(repo)
            proc = _git(["ls-tree", "--name-only", BRANCH], cwd=bare, check=False)
        return [line for line in proc.stdout.splitlines() if line]

    def includes(self, repo: str, tip: str, commit: str) -> bool:
        with self._lock(repo):
            bare = self._hydrate(repo)
            proc = _git(["merge-base", "--is-ancestor", commit, tip], cwd=bare, check=False)
        return proc.returncode == 0

    def rename(self, repo: str, new_repo: str) -> None:
        with self._lock(repo):
            with self._session_factory() as session:
                row = self._row(session, repo)
                if row is None:
                    raise ClientError(f"repo not found: {repo}")
                session.execute(update(RoomRepo).where(RoomRepo.name == repo).values(name=new_repo))
                session.commit()
            shutil.rmtree(self._bare_path(repo), ignore_errors=True)

    def delete(self, repo: str) -> None:
        with self._lock(repo):
            with self._session_factory() as session:
                row = self._row(session, repo)
                if row is not None:
                    session.delete(row)
                    session.commit()
            shutil.rmtree(self._bare_path(repo), ignore_errors=True)


def adopt_folders(session_factory: sessionmaker[Session], store: RoomRepoStore, directory_root: str) -> int:
    """Give every folder agent born before the room kept repositories one of
    its own, made from the folder it runs from. Answers how many it adopted.
    Run at start; an agent it cannot adopt is logged and left as it was."""
    root = Path(directory_root)
    adopted = 0
    with session_factory() as session:
        rows = session.query(Agent).filter(Agent.kind == KIND_DIRECTORY, Agent.repo_full_name.is_(None)).all()
        for agent in rows:
            folder = root / agent.name
            if not (folder / "bundle").is_dir():
                continue
            repo = repo_name(agent.name)
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tree = Path(tmp) / "tree"
                    shutil.copytree(folder, tree, ignore=shutil.ignore_patterns(".git", ".ready"))
                    if not store.exists(repo):
                        store.create_from_dir(repo, tree, delivered=True)
                agent.repo_full_name = repo
                session.commit()
                adopted += 1
            except Exception:
                session.rollback()
                log.warning("could not keep a repository for folder agent %s", agent.name, exc_info=True)
    return adopted


class RoomAwareGitHub:
    """The room's GitHub client, answering for room-kept repositories itself.

    Every call about `room/<agent>`, and every call on a working tree cloned
    from one, is answered from `RoomRepoStore`. Everything else goes to the
    real client untouched. What only a git host with pull requests and build
    runs can answer says "none" for a room-kept repository: it has neither.
    """

    def __init__(self, inner: Any, store: RoomRepoStore):
        self._inner = inner
        self.room_repos = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    # ---- by repository name ---------------------------------------------

    def repo_exists(self, repo: str) -> bool:
        return self.room_repos.exists(repo) if is_room_repo(repo) else self._inner.repo_exists(repo)

    def repo_access(self, repo: str) -> RepoAccessInfo:
        if is_room_repo(repo):
            there = self.room_repos.exists(repo)
            return RepoAccessInfo(visible=there, can_write=there, default_branch=BRANCH if there else "",
                                  full_name=repo if there else "")
        return self._inner.repo_access(repo)

    def read_file(self, repo: str, path: str, ref: str | None = None) -> str | None:
        if is_room_repo(repo):
            return self.room_repos.read_file(repo, path, ref)
        return self._inner.read_file(repo, path, ref)

    def list_root(self, repo: str) -> list[str]:
        return self.room_repos.list_root(repo) if is_room_repo(repo) else self._inner.list_root(repo)

    def create_repo_from_dir(self, repo: str, src: Path) -> None:
        if is_room_repo(repo):
            self.room_repos.create_from_dir(repo, src)
        else:
            self._inner.create_repo_from_dir(repo, src)

    def clone(self, repo: str, dest: Path) -> None:
        if is_room_repo(repo):
            self.room_repos.clone(repo, dest)
        else:
            self._inner.clone(repo, dest)

    def head_sha(self, repo: str) -> str:
        return self.room_repos.head(repo) if is_room_repo(repo) else self._inner.head_sha(repo)

    def includes(self, repo: str, tip: str, commit: str) -> bool:
        if is_room_repo(repo):
            return self.room_repos.includes(repo, tip, commit)
        return self._inner.includes(repo, tip, commit)

    def rename_repo(self, repo: str, new_name: str) -> None:
        if is_room_repo(repo):
            self.room_repos.rename(repo, repo_name(new_name))
        else:
            self._inner.rename_repo(repo, new_name)

    def archive_repo(self, repo: str) -> None:
        if is_room_repo(repo):
            return  # kept as it is: the row is the archive
        self._inner.archive_repo(repo)

    def branch_protected(self, repo: str, branch: str) -> bool:
        return False if is_room_repo(repo) else self._inner.branch_protected(repo, branch)

    def branch_exists(self, repo: str, branch: str) -> bool:
        if is_room_repo(repo):
            return branch == BRANCH and self.room_repos.exists(repo)
        return self._inner.branch_exists(repo, branch)

    def delete_branch(self, repo: str, branch: str) -> bool:
        return False if is_room_repo(repo) else self._inner.delete_branch(repo, branch)

    def find_pr(self, repo: str, *, branch: str) -> str | None:
        return None if is_room_repo(repo) else self._inner.find_pr(repo, branch=branch)

    def latest_run(self, repo: str) -> dict | None:
        return None if is_room_repo(repo) else self._inner.latest_run(repo)

    def runs_for_commit(self, repo: str, sha: str) -> list[dict]:
        return [] if is_room_repo(repo) else self._inner.runs_for_commit(repo, sha)

    # ---- by working tree --------------------------------------------------

    def commit_push(self, workdir: Path, message: str) -> bool:
        repo = self.room_repos.origin_repo(workdir)
        if repo is None:
            return self._inner.commit_push(workdir, message)
        # What this clone was built on is this process's copy, not the row:
        # another replica may have pushed since, and then the row has moved
        # on and this push must be refused, not laid over theirs.
        before = self.room_repos.cached_head(repo)
        _git(["add", "-A"], cwd=workdir)
        changed = bool(_git(["status", "--porcelain"], cwd=workdir).stdout.strip())
        if changed:
            _git(["commit", "--quiet", "-m", message], cwd=workdir)
            _git(["push", "--quiet", "origin", f"HEAD:{BRANCH}"], cwd=workdir)
            self.room_repos.pushed(repo, before)
        self.room_repos.deliver(repo)
        return changed

    def open_pr(self, workdir: Path, *, repo: str, branch: str, title: str, body: str) -> str:
        if is_room_repo(repo):
            raise ClientError("a repository the room keeps has no pull requests")
        return self._inner.open_pr(workdir, repo=repo, branch=branch, title=title, body=body)
