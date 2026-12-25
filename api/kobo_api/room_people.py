"""Who runs the room and who may see it, kept by the room.

Four lists say who is who: `admin_groups`, `operators`, `reader_groups` and
`slack_operators`. They used to be read only from the room's settings file,
so changing an admin meant changing a file somewhere else and reloading.
The People page edits them now, and what it saves is kept here as one
settings value (`admin_store`, key `room.people`).

The file is where the lists start. Once the page has saved them, the kept
lists are the room's lists and the file's four keys are not read again, the
same rule the room's groups follow (`kobo_api.group_book`).

Every reader in the room takes these lists from `app.state.config`, so this
module's job on the read side is to keep that object current: `apply` lays
the kept lists over the settings the room started from, and `follow_loop`
does it every few seconds so a replica follows a save made on another. The
replica that saved applies at once.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from kobo_api import admin_store
from kobo_api.config import Config

log = logging.getLogger(__name__)

KEY = "room.people"
# In the order the People page lists them.
GROUP_KEYS = ("admin_groups", "reader_groups")
EMAIL_KEYS = ("operators", "slack_operators")
KEYS = ("admin_groups", "operators", "reader_groups", "slack_operators")
MAX_ENTRIES = 200
MAX_LENGTH = 254
FOLLOW_INTERVAL_S = 5.0


class BadPeopleEdit(ValueError):
    """A save the People page asked for that cannot be made; the message is
    the sentence the page shows."""


def _cleaned(key: str, entries: Any) -> list[str]:
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise BadPeopleEdit(f"{key} must be a list of names")
    out: list[str] = []
    seen: set[str] = set()
    for raw in entries:
        entry = raw.strip()
        if not entry:
            continue
        if len(entry) > MAX_LENGTH or any(c.isspace() for c in entry):
            raise BadPeopleEdit(f"{raw.strip()[:40]!r} is not a name this list can hold")
        if key in EMAIL_KEYS:
            entry = entry.lower()
            local, at, domain = entry.partition("@")
            if not (local and at and "." in domain):
                raise BadPeopleEdit(f"{entry!r} is not an email address")
        if entry in seen:
            continue
        seen.add(entry)
        out.append(entry)
    if len(out) > MAX_ENTRIES:
        raise BadPeopleEdit(f"{key} can hold {MAX_ENTRIES} entries at most")
    return out


def checked(payload: dict[str, Any]) -> dict[str, list[str]]:
    """The four lists as they would be kept: trimmed, emails lowercased,
    repeats dropped, in the order given."""
    return {key: _cleaned(key, payload.get(key, [])) for key in KEYS}


def kept(session: Session) -> dict[str, list[str]] | None:
    """The lists the room keeps, or None while it still reads them from its
    settings file."""
    value = admin_store.get_setting(session, KEY)
    if value is None:
        return None
    return {key: list(value.get(key) or []) for key in KEYS}


def over(config: Config, value: dict[str, list[str]] | None) -> Config:
    """`config` with the kept lists in place of its own. The lists were
    checked when they were saved, so this is a copy and nothing more."""
    if value is None:
        return config
    return config.model_copy(update={key: list(value[key]) for key in KEYS})


def with_kept(session_factory: Any, config: Config) -> Config:
    """`config` with the kept lists over it, read once; `config` itself when
    the store cannot be read."""
    try:
        with session_factory() as session:
            return over(config, kept(session))
    except Exception:
        log.warning("could not read the room's people lists; using the settings file's", exc_info=True)
        return config


def apply(app: Any) -> None:
    """Make `app.state.config` the room's settings with what the room keeps
    laid over them: these lists, and the runtime an admin set on the
    Services page (`kobo_api.room_runtime`). `app.state.file_config` is what
    the room started from, or what a reload last read. What delivery builds
    an agent on follows the runtime in the same step."""
    from kobo_api import delivery, room_runtime

    with app.state.session_factory() as session:
        value = kept(session)
        runtime = room_runtime.kept(session)
    config = room_runtime.over(over(app.state.file_config, value), runtime)
    app.state.config = config
    delivery.follow_runtime(config.runtime_image)


def apply_quietly(app: Any) -> None:
    """`apply`, for the callers that must not fail: a room that cannot read
    its store keeps the lists it had."""
    try:
        apply(app)
    except Exception:
        log.warning("could not read the room's people lists; using what was read last", exc_info=True)


def save(
    session: Session, lists: dict[str, list[str]], *, actor: str, request: Any = None,
    before: dict[str, list[str]],
) -> dict[str, list[str]]:
    """Keep `lists` (already `checked`) and record the change. `before` is
    what the room was using, kept or from the file, so the record shows a
    first save as the change it is."""
    admin_store.put_setting(session, KEY, lists, actor=actor, recorded=False)
    admin_store.record(
        session, actor=actor, action="people.put", object_type="people", object_id="lists",
        before=before, after=lists, landed=admin_store.LANDED_APPLIED, landed_detail="stored", request=request,
    )
    return lists


def current(config: Config) -> dict[str, list[str]]:
    return {key: list(getattr(config, key)) for key in KEYS}


async def follow_loop(app: Any, *, interval_s: float = FOLLOW_INTERVAL_S) -> None:
    """Keep this process on the kept lists: a save made on another replica,
    or by the page while this one was starting, is in use within
    `interval_s`."""
    import asyncio

    while True:
        await asyncio.sleep(interval_s)
        try:
            await asyncio.to_thread(apply_quietly, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("following the room's people lists failed")
