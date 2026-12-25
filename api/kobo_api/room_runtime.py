"""The room's runtime, kept by the room.

Every agent the room builds is built on one runtime image (`Config.
runtime_image`). It used to move only in the room's settings file, which for
most installs is a pull request on a settings repository followed by a
restart of the room. It is one of the few settings that moves often, so it is
the room's to keep: an admin sets it on Admin, Services, the room stores it
(`admin_settings` key `room.runtime`) and from then on the file's value is
where the room started from and nothing more. An install can then have no
settings repository at all.

Laid over the room's settings with the people lists (`kobo_api.room_people.
apply`), so every process follows a save within a few seconds, a save made on
another replica included. Setting it moves no agent: agents follow one press
at a time on their own pages, or all at once with Update every agent, as
before.

`None` means the room follows its settings file again.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from kobo_api import admin_store
from kobo_api.config import Config
from kobo_api.runtime import validate_runtime_image

KEY = "room.runtime"
MAX_LENGTH = 512


class BadRuntime(ValueError):
    """The runtime asked for cannot be the room's, and the sentence says why."""


def checked(runtime_image: str, *, file_runtime: str) -> str:
    """`runtime_image` as the room may keep it. One rule beyond being a
    reference at all: it lives in the registry the install's own runtime
    comes from (`validate_runtime_image`), read off the settings file's
    value, so a runtime set on a page cannot come from anywhere the install
    did not already trust. Whether the image exists is the first build's or
    the first restart's to say."""
    wanted = (runtime_image or "").strip()
    if not wanted:
        raise BadRuntime("name a runtime image")
    if len(wanted) > MAX_LENGTH or any(ch.isspace() for ch in wanted):
        raise BadRuntime("a runtime image is one reference, with no spaces in it")
    rejection = validate_runtime_image(wanted, org_default=file_runtime)
    if rejection is not None:
        raise BadRuntime(rejection)
    return wanted


def kept(session: Session) -> str | None:
    """The runtime the room keeps, or None while it follows its settings file."""
    value = admin_store.get_setting(session, KEY)
    return (value or {}).get("runtime_image") or None


def over(config: Config, runtime_image: str | None) -> Config:
    """`config` with the kept runtime in place of its own."""
    if not runtime_image or runtime_image == config.runtime_image:
        return config
    return config.model_copy(update={"runtime_image": runtime_image})


def save(session: Session, runtime_image: str | None, *, actor: str, before: str, request: Any = None) -> None:
    """Keep `runtime_image` (already `checked`), or with None follow the
    settings file again, and record the change. `before` is what the room
    was building on, kept or from the file."""
    admin_store.put_setting(session, KEY, {"runtime_image": runtime_image}, actor=actor, recorded=False)
    admin_store.record(
        session, actor=actor, action="runtime.put", object_type="runtime", object_id="room",
        before={"runtime_image": before}, after={"runtime_image": runtime_image},
        landed=admin_store.LANDED_APPLIED, landed_detail="stored", request=request,
    )
