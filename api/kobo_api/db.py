"""SQLAlchemy engine/session plumbing for kobo-api.

File-based SQLite with `check_same_thread=False` (gojira's threading pattern) so a
single engine can be shared across FastAPI's threaded request handlers.
"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from kobo_api.models import Base

# How long a SQLite connection waits for a write lock before giving up.
# The default is 5s, which a single-process room never noticed -- but the
# provisioning heartbeat now writes the agents table from a second thread
# while the pipeline is committing its own rows, and "database is locked"
# there would cost a beat (or, on the pipeline's side, a step). Only ever
# a WAIT: it changes nothing when there is no contention.
SQLITE_BUSY_TIMEOUT_S = 30

_BARE_POSTGRES = "postgresql://"
_PSYCOPG2_POSTGRES = "postgresql+psycopg2://"


def driver_qualified(url: str) -> str:
    """The URL with its Postgres driver named, so SQLAlchemy's default cannot
    choose one for us.

    A bare `postgresql://` leaves the driver to SQLAlchemy, and SQLAlchemy 2.1
    moved that default from psycopg2 to psycopg (v3). The image ships
    psycopg2-binary, the driver every deployed room has run on, so a bare URL
    is read as psycopg2 here, in the one place the app, alembic and the
    schema tripwire all take their engine from. A URL that already names a
    driver, and every non-Postgres URL, is returned untouched.
    """
    if url.startswith(_BARE_POSTGRES):
        return _PSYCOPG2_POSTGRES + url[len(_BARE_POSTGRES) :]
    return url


def _in_memory(url: str) -> bool:
    """A SQLite URL with no file behind it: every connection is its own
    empty database, so SQLAlchemy keeps one per thread and takes no queue
    sizing."""
    if not url.startswith("sqlite"):
        return False
    database = make_url(url).database
    return not database or ":memory:" in database or "mode=memory" in url


def make_engine(url: str, *, pooled: bool = True) -> Engine:
    """The room's engine on `url`. `pooled=False` is the same database with
    no pool at all, a connection opened and closed per use (`unpooled`)."""
    url = driver_qualified(url)
    connect_args: dict[str, object] = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = SQLITE_BUSY_TIMEOUT_S
        if _in_memory(url):
            return create_engine(url, connect_args=connect_args)
        if not pooled:
            return create_engine(url, connect_args=connect_args, poolclass=NullPool)
        # The Postgres sizing below, for the same reason: a room on a SQLite
        # file ran on SQLAlchemy's default of 5+10 with a 30s wait, an open
        # agent page used all fifteen, and the waiters froze the process
        # until its liveness probe killed it (issue #593, 2026-12-01).
        return create_engine(
            url,
            connect_args=connect_args,
            pool_size=10,
            max_overflow=20,
            pool_timeout=10,
        )
    elif url.startswith("postgresql"):
        # Pin the SESSION's timezone, not just the server's default. Two
        # columns the interruption sweep (kobo_api.provisioner) compares
        # against one 60-second cutoff are written differently -- an agent's
        # `created_at` as an aware datetime, its `run_heartbeat_at` as naive
        # UTC -- and both land in TIMESTAMP WITHOUT TIME ZONE, which keeps
        # whatever wall-clock numbers it is given. A session running on any
        # other TimeZone would skew one against the other by hours, quietly,
        # and the only symptom would be live runs swept (or dead ones never
        # swept) near a boundary.
        connect_args["options"] = "-c timezone=UTC"
        if not pooled:
            return create_engine(url, connect_args=connect_args, poolclass=NullPool)
        # 5+10 was gone in one burst of feed requests (2026-10-01), and every
        # waiter then sat 30s in a worker thread. Room for two replicas at
        # 30 each against a 400-connection server, and a waiter gives up in
        # 10s so a wedge surfaces as errors, not as a frozen process.
        # pre_ping retires a connection the server dropped instead of
        # handing it out.
        return create_engine(
            url,
            connect_args=connect_args,
            pool_size=10,
            max_overflow=20,
            pool_timeout=10,
            pool_pre_ping=True,
        )
    return create_engine(url, connect_args=connect_args)


def unpooled(engine: Engine) -> Engine:
    """An engine on `engine`'s database whose connections never come from
    `engine`'s pool, for a writer that must keep landing while the request
    pool is used up (the provisioning heartbeat, issue #593). An in-memory
    database has no second way in, so it gets `engine` back."""
    url = engine.url.render_as_string(hide_password=False)
    if _in_memory(url):
        return engine
    return make_engine(url, pooled=False)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)
