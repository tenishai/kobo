"""One writer at a time per agent repository.

A lane that edits an agent's repository clones a fresh tempdir, writes,
commits and pushes. Two of them at once on one repository end with the
second push refused (the branch moved under it), which surfaces as
"couldn't reach your agent's files" and leaves that change unmade, and
every push that does land starts a build or a restart (issue #268).
Holding this lock across the whole clone-to-push window makes concurrent
writes queue instead of race.

Two locks, one inside the other, both keyed by the repository's full name
(one agent, one repo):

- A lock per process. Route handlers are plain `def`s on a thread pool and
  the background passes run on threads of their own, so this orders the
  writers of one process, and it means one process asks the database for a
  repository's lock from one thread at a time.
- On PostgreSQL, a session-level advisory lock (`pg_advisory_lock`), which
  orders processes: the API replicas, the worker, and a script run beside
  them. The room has all of those, and each has passes that write to agent
  repositories by themselves, so two processes on one repository at the
  same moment is ordinary.

The advisory lock belongs to the database connection that took it, and
that connection is held for the whole window: a clone and a push, seconds
long and sometimes longer. It therefore never comes from the room's own
pool, which requests have used up before (issue #593, and the sizing notes
in `kobo_api.db`). `configure` builds a second engine on the same database
with no pool at all, so each lock opens a connection of its own and closes
it at the end, and since a process waits for one repository from one
thread at a time, it holds at most one such connection per repository
being written.

The wait is bounded (`LOCK_WAIT_S`). A lock that cannot be had in that
time, or that the database cannot be asked for at all, is a
`RepoWriteLockError`: a `ClientError`, so every writer's caller answers it
with the sentence it already has for an agent's files it could not reach,
and nothing is written (the routes that take the lock themselves answer it
through `kobo_api.main._agent_write_turn`). If the connection drops while the lock is held,
the database releases the lock by itself; the block runs to its end, the
failed unlock is logged and the per-process lock is released as always.

On SQLite (local runs, tests), or before `configure` is called, there is
one process by construction and only the per-process lock is taken.

Not re-entrant, in either half: a writer must not call another locked
writer for the same repository from inside. Within one process that never
returns, as before.

Taken by every lane of the room that writes to an agent's repository
after it is made: the skills, tooling, intake, guardrails, persona, memory,
question-tool, helper-model, tools-on-demand, context, Slack and gateway
writers, a runtime
move (`kobo_api.runtime.commit_runtime_image`), a model change
(`kobo_api.model_providers.commit_gateway_model`), the environment, secret
and model edits of gojira.yaml (`kobo_api.agent_env.edit_gojira_yaml`), the
picture, the colleague mode, the directory details and the knowledge files.
The Slack wiring (`kobo_api.slack_setup.wire_slack_values`) holds it from
its clone to its push and lets it go before it waits on the deploy
platform. A new writer takes it too: one that does not still races with
the ones that do.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from kobo_api.clients import ClientError

log = logging.getLogger(__name__)

# How long a writer waits for another process to finish with a repository.
# A window is a clone, a commit and a push, a few seconds each; the longest
# ordinary one is a guardrails save, which also waits on the agent's answer
# before it commits. Two minutes is many ordinary windows queued one behind
# another, and short enough that a writer stuck in another process shows as
# a refusal a person can retry, not as a request that never answers.
LOCK_WAIT_S = 120

# Opening the lock's connection gives up after this long, and a connection
# whose other end vanished is noticed in about a minute by both ends: the
# waiter does not sit on a dead server, and the database does not keep the
# lock of a holder whose machine is gone until the operating system's own
# default (hours) runs out.
CONNECT_TIMEOUT_S = 10
KEEPALIVE_IDLE_S = 30
KEEPALIVE_INTERVAL_S = 10
KEEPALIVE_COUNT = 3

# PostgreSQL's `lock_not_available`: what a wait cut short by `lock_timeout` raises.
_LOCK_NOT_AVAILABLE = "55P03"
# Drivers that read libpq's connection settings.
_LIBPQ_DRIVERS = ("psycopg2", "psycopg")

_locks: dict[str, threading.Lock] = {}
_registry = threading.Lock()
# The engine advisory locks are taken on; None takes none (SQLite, tests).
_lock_engine: Engine | None = None
_keepalives_refused = False


class RepoWriteLockError(ClientError):
    """The repository's write lock could not be had: another process was
    still writing after `LOCK_WAIT_S`, or the database could not be asked.
    Nothing was written. A `ClientError`, so a caller answers it as it
    answers any failure to reach the agent's files."""


def configure(engine: Engine | None) -> None:
    """Take the lock across processes from here on, on `engine`'s database.
    Called once where a process starts (`kobo_api.main.build_default_app`,
    which every role boots through). With SQLite or None the lock stays per
    process. The engine built here shares nothing with `engine` but the
    address: no pool, one connection per lock."""
    global _lock_engine
    previous, _lock_engine = _lock_engine, _engine_for_locks(engine)
    if previous is not None:
        previous.dispose()


def _engine_for_locks(engine: Engine | None) -> Engine | None:
    if engine is None or engine.dialect.name != "postgresql":
        return None
    connect_args: dict[str, object] = {}
    if engine.driver in _LIBPQ_DRIVERS:
        connect_args = {
            "connect_timeout": CONNECT_TIMEOUT_S,
            "keepalives": 1,
            "keepalives_idle": KEEPALIVE_IDLE_S,
            "keepalives_interval": KEEPALIVE_INTERVAL_S,
            "keepalives_count": KEEPALIVE_COUNT,
        }
    # The URL object, never its text: it carries the password.
    return create_engine(engine.url, poolclass=NullPool, connect_args=connect_args)


def lock_key(repo: str) -> int:
    """The advisory lock's key for `repo`: the first eight bytes of a
    SHA-256 over the name, as the signed 64-bit integer PostgreSQL takes.
    The same in every process and every release (Python's `hash()` is
    neither). Lower-cased first, since a repository's name is not
    case-sensitive where it is hosted."""
    digest = hashlib.sha256(f"kobo:repo-write:{repo.lower()}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _lock_for(repo: str) -> threading.Lock:
    with _registry:
        lock = _locks.get(repo)
        if lock is None:
            lock = _locks[repo] = threading.Lock()
        return lock


def _set_keepalives(connection: Connection, repo: str) -> None:
    """Ask the database to notice a holder that vanished. Best effort: the
    lock does not depend on it, and a database that refuses is asked once."""
    global _keepalives_refused
    if _keepalives_refused:
        return
    try:
        connection.execute(
            text(
                "SELECT set_config('tcp_keepalives_idle', :idle, false), "
                "set_config('tcp_keepalives_interval', :interval, false), "
                "set_config('tcp_keepalives_count', :count, false)"
            ),
            {
                "idle": str(KEEPALIVE_IDLE_S),
                "interval": str(KEEPALIVE_INTERVAL_S),
                "count": str(KEEPALIVE_COUNT),
            },
        )
    except SQLAlchemyError as exc:
        _keepalives_refused = True
        log.warning(
            "the database would not take keepalive settings for write locks (%s, first seen on %s)",
            type(exc).__name__, repo,
        )


def _take(connection: Connection, repo: str, key: int) -> None:
    try:
        connection.execute(
            text("SELECT set_config('lock_timeout', :wait, false)"), {"wait": f"{LOCK_WAIT_S}s"}
        )
        _set_keepalives(connection, repo)
        connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
    except SQLAlchemyError as exc:
        if getattr(getattr(exc, "orig", None), "pgcode", None) == _LOCK_NOT_AVAILABLE:
            raise RepoWriteLockError(
                f"another change to {repo} was still being written after {LOCK_WAIT_S}s"
            ) from exc
        raise RepoWriteLockError(f"the room's database gave no write lock for {repo}") from exc


def _give_back(connection: Connection, repo: str, key: int) -> None:
    """Unlock, and never raise: the block has done its work or raised its
    own failure, and either is what the caller should see."""
    try:
        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
    except Exception as exc:  # noqa: BLE001
        # The connection dropped, and the database let the lock go with it.
        log.warning(
            "the write lock for %s was not given back (%s); the database releases it with the connection",
            repo, type(exc).__name__,
        )


def _close(connection: Connection, repo: str) -> None:
    try:
        connection.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("the write lock's connection for %s did not close (%s)", repo, type(exc).__name__)


@contextmanager
def _database_lock(engine: Engine | None, repo: str) -> Iterator[None]:
    """Hold `repo`'s advisory lock on a connection of its own for the
    block; nothing at all when `engine` is None. AUTOCOMMIT, as
    `kobo_api.learnings.single_sweeper` is: the lock is the session's, not
    a transaction's, and a connection held this long must not sit idle in
    one."""
    if engine is None:
        yield
        return
    key = lock_key(repo)
    try:
        connection = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    except SQLAlchemyError as exc:
        raise RepoWriteLockError(f"the room's database gave no write lock for {repo}") from exc
    try:
        # A wait that fails holds nothing, so nothing is unlocked for it.
        _take(connection, repo, key)
        try:
            yield
        finally:
            _give_back(connection, repo, key)
    finally:
        _close(connection, repo)


@contextmanager
def repo_write_lock(repo: str) -> Iterator[None]:
    """Hold `repo`'s write lock for the block, in this process and, on
    PostgreSQL, across every process of the room. Raises
    `RepoWriteLockError` when another process keeps it past `LOCK_WAIT_S`.
    Not re-entrant: a writer must not call another locked writer for the
    same repo from inside."""
    with _lock_for(repo), _database_lock(_lock_engine, repo):
        yield
