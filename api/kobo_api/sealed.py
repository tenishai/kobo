"""Secrets the room keeps in its own database, sealed with a key the database
does not hold.

A few secrets have to sit in the room's own tables because the room reads them
on every request: a Slack app's signing secret checks each event Slack sends.
Stored plain, anyone who can read the database, a dump of it or a backup holds
them. `SealedText` is a text column that seals what it writes with the key in
`KOBO_ROOM_KEY` and opens what it reads, so the tables hold nothing usable on
their own.

The key is optional, and a room without one works as it did before: the column
stores plain text and boot says so. Once the key is set, boot seals the rows
already there (`seal_stored`). A sealed row and no key, or another key, is a
room that cannot check a single Slack event, so boot refuses to start and says
which it is.

`python -m kobo_api.sealed open` writes the rows back plain, with the key still
set. That is the way back before a downgrade to a release that cannot read a
sealed row, and the first half of changing the key.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import sys
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Text, text
from sqlalchemy.engine import Engine
from sqlalchemy.types import TypeDecorator

log = logging.getLogger(__name__)

KEY_ENV = "KOBO_ROOM_KEY"
PREFIX = "sealed:v1:"
_MIN_KEY_CHARS = 32

# Every sealed column, for the boot pass and the way back: table -> (primary
# key, columns). A new `SealedText` column goes here too.
SEALED_COLUMNS: dict[str, tuple[str, tuple[str, ...]]] = {
    "slack_relay_apps": ("relay_id", ("client_secret", "signing_secret", "relay_secret")),
}


class SealError(RuntimeError):
    """The key is unusable, or a sealed value cannot be opened with it."""


@lru_cache(maxsize=4)
def _fernet_for(raw: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()))


def _fernet() -> Fernet | None:
    raw = os.environ.get(KEY_ENV, "").strip()
    if not raw:
        return None
    if len(raw) < _MIN_KEY_CHARS:
        raise SealError(f"{KEY_ENV} is too short: use at least {_MIN_KEY_CHARS} random characters")
    return _fernet_for(raw)


def is_sealed(value: str | None) -> bool:
    return bool(value) and value.startswith(PREFIX)


def seal(value: str | None) -> str | None:
    """`value` as the database should hold it: sealed when the room has a key,
    unchanged when it has none or the value is empty or sealed already."""
    if not value or is_sealed(value):
        return value
    fernet = _fernet()
    if fernet is None:
        return value
    return PREFIX + fernet.encrypt(value.encode()).decode()


def unseal(value: str | None) -> str | None:
    """What a stored value says. A plain one, from before the room had a key,
    reads as it is."""
    if not is_sealed(value):
        return value
    fernet = _fernet()
    if fernet is None:
        raise SealError(f"a stored secret is sealed and {KEY_ENV} is not set")
    try:
        return fernet.decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise SealError(f"a stored secret was sealed with a key that is not {KEY_ENV}") from exc


class SealedText(TypeDecorator):
    """A text column sealed with the room's key on the way in and opened on
    the way out. Two writes of one value store different text, so a sealed
    column cannot be filtered on."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return seal(value)

    def process_result_value(self, value, dialect):
        return unseal(value)


def _rewrite(engine: Engine, change) -> tuple[int, int]:
    """Pass every stored value through `change`, writing back the ones it
    alters. Returns (values changed, values still plain). Raw SQL, so the
    column type's own sealing stays out of the way."""
    changed = plain = 0
    with engine.begin() as conn:
        for table, (key, columns) in SEALED_COLUMNS.items():
            rows = conn.execute(text(f"SELECT {key}, {', '.join(columns)} FROM {table}")).all()
            for row in rows:
                for column, stored in zip(columns, row[1:], strict=True):
                    if not stored:
                        continue
                    now = change(stored)
                    if now != stored:
                        conn.execute(
                            text(f"UPDATE {table} SET {column} = :value WHERE {key} = :key"),
                            {"value": now, "key": row[0]},
                        )
                        changed += 1
                    plain += not is_sealed(now)
    return changed, plain


def seal_stored(engine: Engine) -> None:
    """At boot: every sealed value must open with the room's key, and with a
    key set the plain ones are sealed. Raises `SealError`, in plain words, when
    a sealed value cannot be opened: the room would otherwise start and then
    fail every request that reads one."""

    _fernet()  # a key too short to use stops the boot here, not at the first write

    def change(stored: str) -> str:
        unseal(stored)
        return seal(stored) or stored

    changed, plain = _rewrite(engine, change)
    if changed:
        log.info("sealed %d stored secret(s) with %s", changed, KEY_ENV)
    if plain:
        log.warning(
            "%d stored secret(s) sit plain in the database: set %s to seal them", plain, KEY_ENV
        )


def open_stored(engine: Engine) -> int:
    """Write every sealed value back plain. Returns how many."""
    changed, _ = _rewrite(engine, lambda stored: unseal(stored) or stored)
    return changed


def main(argv: list[str] | None = None) -> int:
    from kobo_api.config import Config
    from kobo_api.db import make_engine

    args = sys.argv[1:] if argv is None else argv
    if args != ["open"]:
        print("usage: python -m kobo_api.sealed open")
        return 2
    try:
        count = open_stored(make_engine(Config.load(None).db_url, pooled=False))
    except SealError as exc:
        print(str(exc))
        return 1
    print(f"{count} stored secret(s) written back plain. Unset {KEY_ENV} before the room starts again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
