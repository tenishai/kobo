"""Copy a room's whole database from one engine to another.

The one-time move of a room off its SQLite file and onto Postgres:

    KOBO_COPY_FROM=sqlite:////data/kobo.db \\
    KOBO_COPY_TO=postgresql://kobo:...@host/kobo \\
    python -m kobo_api.copy_db

Both databases must already sit on the same migration (`alembic upgrade
head` builds the target; the room's own boot keeps the source there), and
the target must be empty unless `--replace` is given. Rows travel through
the ORM's own column types, so a JSON column arrives as JSON and not as the
text SQLite kept it in (a hand copy in 2026-08 left `agents.skills` as a
quoted string). The target is written in one transaction: a copy that
fails leaves it as it was.

`--check` reads the source alone and reports what Postgres would refuse
that SQLite never enforced: a value longer than its column, a NUL byte in
text, a row pointing at a parent that is gone. Values are never printed,
only tables, columns and counts.

Exit status: 0 copied and verified (or the check found nothing), 1 the
check found something or the copy did not verify, 2 it never started.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Table, func, insert, inspect, select, text
from sqlalchemy.engine import Connection, Engine

from kobo_api.db import make_engine
from kobo_api.models import Base

FROM_ENV = "KOBO_COPY_FROM"
TO_ENV = "KOBO_COPY_TO"
_VERSION_TABLE = "alembic_version"
_BATCH = 500

Say = Callable[[str], None]


def _tables() -> list[Table]:
    # Parents before children, the order a foreign key needs on the way in.
    return list(Base.metadata.sorted_tables)


def _revision(conn: Connection) -> str | None:
    if not inspect(conn).has_table(_VERSION_TABLE):
        return None
    return conn.execute(text(f"SELECT version_num FROM {_VERSION_TABLE}")).scalar()


def _count(conn: Connection, table: Table) -> int:
    return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _plain(value: Any) -> Any:
    """One value as both engines agree on it: SQLite hands back a naive
    datetime where Postgres hands back an aware one for the same instant."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _rows(conn: Connection, table: Table) -> list[tuple[Any, ...]]:
    # Ordered here and not by the database: the two engines sort text
    # differently (SQLite by byte, Postgres by its collation), and a table
    # keyed on a string would read as different when only its order is.
    keys = [list(table.columns).index(c) for c in table.primary_key.columns]
    rows = [tuple(_plain(v) for v in row) for row in conn.execute(select(table))]
    return sorted(rows, key=lambda row: repr([row[i] for i in keys] if keys else row))


def check(source: Engine, say: Say = print) -> int:
    """What the target would refuse, counted. Returns how many findings."""
    findings = 0
    with source.connect() as conn:
        mapped = {t.name for t in _tables()}
        extra = sorted(set(inspect(conn).get_table_names()) - mapped - {_VERSION_TABLE})
        for name in extra:
            say(f"note: table {name} is not one the room maps and is not copied")
        for table in _tables():
            for column in table.columns:
                length = getattr(column.type, "length", None)
                if length:
                    over = conn.execute(
                        select(func.count())
                        .select_from(table)
                        .where(func.length(column) > length)
                    ).scalar_one()
                    if over:
                        findings += 1
                        say(
                            f"too long: {table.name}.{column.name} has {over} value(s) over {length}"
                        )
                if _python_type(column) is str:
                    nul = conn.execute(
                        select(func.count())
                        .select_from(table)
                        .where(func.instr(column, func.char(0)) > 0)
                    ).scalar_one()
                    if nul:
                        findings += 1
                        say(f"NUL byte: {table.name}.{column.name} in {nul} value(s)")
            for key in table.foreign_keys:
                parent = key.column
                orphans = conn.execute(
                    select(func.count())
                    .select_from(table)
                    .where(key.parent.is_not(None))
                    .where(key.parent.not_in(select(parent)))
                ).scalar_one()
                if orphans:
                    findings += 1
                    say(
                        f"orphan: {table.name}.{key.parent.name} has {orphans} row(s) "
                        f"with no {parent.table.name}.{parent.name}"
                    )
    return findings


def _python_type(column: Any) -> type | None:
    try:
        return column.type.python_type
    except NotImplementedError:
        return None


def _reset_sequences(conn: Connection) -> None:
    """A copied id did not come from the sequence, so the sequence still
    starts at 1 and the room's next insert would collide with a copied row."""
    for table in _tables():
        keys = list(table.primary_key.columns)
        if len(keys) != 1 or _python_type(keys[0]) is not int:
            continue
        name = keys[0].name
        conn.execute(
            text(
                f"SELECT setval(pg_get_serial_sequence('{table.name}', '{name}'), "
                f"(SELECT MAX({name}) FROM {table.name})) "
                f"WHERE (SELECT MAX({name}) FROM {table.name}) IS NOT NULL "
                f"AND pg_get_serial_sequence('{table.name}', '{name}') IS NOT NULL"
            )
        )


def copy(
    source: Engine, target: Engine, *, replace: bool = False, say: Say = print
) -> bool:
    """Copy every mapped table, then read both sides back and compare them
    row for row. True when every table matches."""
    with source.connect() as src, target.connect() as dst:
        here, there = _revision(src), _revision(dst)
        if here is None or here != there:
            raise SystemExit(
                f"the two databases are not on the same migration (source {here}, target {there}); "
                "run `alembic upgrade head` against the target first"
            )
        full = [t.name for t in _tables() if _count(dst, t)]
        if full and not replace:
            raise SystemExit(
                "the target already holds rows in: "
                + ", ".join(full)
                + " (--replace empties it first)"
            )
        for table in reversed(_tables()):
            if table.name in full:
                dst.execute(table.delete())
        for table in _tables():
            found = src.execute(select(table)).mappings()
            copied = 0
            while batch := found.fetchmany(_BATCH):
                dst.execute(insert(table), [dict(row) for row in batch])
                copied += len(batch)
            say(f"copied {table.name}: {copied}")
        if dst.dialect.name == "postgresql":
            _reset_sequences(dst)
        same = True
        for table in _tables():
            if _rows(src, table) != _rows(dst, table):
                same = False
                say(
                    f"MISMATCH {table.name}: source {_count(src, table)} row(s), "
                    f"target {_count(dst, table)}"
                )
        if not same:
            dst.rollback()
            say("nothing was kept: the target is as it was")
            return False
        dst.commit()
    say(f"verified {len(_tables())} tables row for row at migration {here}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m kobo_api.copy_db", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="read the source only and report what the target would refuse",
    )
    parser.add_argument(
        "--replace", action="store_true", help="empty a target that already holds rows"
    )
    args = parser.parse_args(argv)

    # From the environment and never the command line: a database URL
    # carries a password, and a command line is readable by every process.
    source_url = os.environ.get(FROM_ENV)
    if not source_url:
        print(f"set {FROM_ENV} to the database to read")
        return 2
    source = make_engine(source_url, pooled=False)
    if args.check:
        findings = check(source)
        print(
            "nothing the target would refuse"
            if not findings
            else f"{findings} finding(s)"
        )
        return 1 if findings else 0
    target_url = os.environ.get(TO_ENV)
    if not target_url:
        print(f"set {TO_ENV} to the database to write")
        return 2
    return (
        0
        if copy(source, make_engine(target_url, pooled=False), replace=args.replace)
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
