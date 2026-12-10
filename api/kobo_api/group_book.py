"""The room's group list, kept by the room (2026-12-02).

A room that signs people in through the directory it reads groups from has
an app there, and the directory groups assigned to that app are exactly who
may sign in. They are the room's groups from then on: the room reads them
(`kobo_api.groups.OktaAppGroups`), keeps them here, and the admin panel's
Groups page is where a person shapes them. The list in the org config is
what this starts from, once, and is not read again after that.

Two kinds of name. A directory group is a name the directory gave: the room
never renames one, it only says which room group it rolls into. A room group
is the name people see in the room, and several directory groups can roll
into one (a team split across regions is one team here).

What is kept, as one settings value (`admin_store`, key `room.groups`):

    rule       how a directory group that has just arrived finds its room
               group: split its name on `separator`, take part number `part`.
               None leaves new arrivals unplaced until a person places them.
    groups     room group name -> {kind, hidden}
    directory  directory group name -> {group, gone}. `group` is None while
               it is unplaced; `gone` is true once it is no longer assigned
               to the app. A gone group stops counting toward membership and
               keeps its place, so assigning it again restores it.
    read_at    when the directory was last read

`GroupBook` is what the rest of the room reads: the list as `GroupChoice`s,
cached for a few seconds so every replica follows an edit made on another.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from kobo_api import admin_store
from kobo_api.config import SHARED_GROUP, Config, GroupChoice
from kobo_api.models import AdminIntegration, AdminRoleGroup, AdminSetting, Agent

log = logging.getLogger(__name__)

KEY = "room.groups"
KINDS = ("engineering", "non-engineering")
# A room group's name is also its team in the permission service, so it stays
# to what an id there may hold.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
READ_INTERVAL_S = 600.0


class BadGroupEdit(ValueError):
    """An edit the Groups page asked for that cannot be made; the message is
    the sentence the page shows."""


def checked_name(name: str) -> str:
    name = (name or "").strip()
    if name == SHARED_GROUP:
        raise BadGroupEdit(f"{SHARED_GROUP} is the room's own group for everyone and cannot be used here")
    if not NAME.match(name):
        raise BadGroupEdit("a group name is letters, numbers, dots, dashes and underscores, 63 at most")
    return name


def checked_rule(rule: dict[str, Any] | None) -> dict[str, Any] | None:
    if rule is None:
        return None
    separator, part = rule.get("separator"), rule.get("part")
    if not isinstance(separator, str) or not 1 <= len(separator) <= 3 or separator.strip() != separator:
        raise BadGroupEdit("the rule splits a name on one to three characters, with no spaces")
    if not isinstance(part, int) or isinstance(part, bool) or not 1 <= part <= 10:
        raise BadGroupEdit("the rule takes one part of the name, numbered 1 to 10")
    return {"separator": separator, "part": part}


def seed(groups: list[GroupChoice]) -> dict[str, Any]:
    """The list as the org config has it. The first entry to name a group or
    claim a directory group wins, as the resolver's own reading does."""
    value: dict[str, Any] = {"rule": None, "groups": {}, "directory": {}, "read_at": None}
    for group in groups:
        value["groups"].setdefault(group.name, {"kind": group.kind, "hidden": group.hidden})
        for name in group.okta_groups:
            value["directory"].setdefault(name, {"group": group.name, "gone": False})
    return value


def derive(rule: dict[str, Any] | None, name: str) -> str | None:
    """The room group `rule` gives a directory group, or None when there is
    no rule, the name has too few parts, or the part is not a usable name."""
    if not rule:
        return None
    parts = name.split(rule["separator"])
    if len(parts) < rule["part"]:
        return None
    got = parts[rule["part"] - 1].strip()
    return got if NAME.match(got) and got != SHARED_GROUP else None


def _place(value: dict[str, Any], name: str, group: str | None) -> None:
    value["directory"][name]["group"] = group
    if group is not None:
        value["groups"].setdefault(group, {"kind": "engineering", "hidden": False})


def fold(value: dict[str, Any], names: list[str]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """`value` after a read of the directory that found `names`, and what
    the read changed (`added`, `back`, `gone`; a key is absent when empty).

    A read that found nothing changes nothing: an app with no group assigned
    is a room that is not run this way, never every group taken away."""
    if not names:
        return value, {}
    out = copy.deepcopy(value)
    added, back, gone = [], [], []
    for name in names:
        entry = out["directory"].get(name)
        if entry is None:
            out["directory"][name] = {"group": None, "gone": False}
            _place(out, name, derive(out.get("rule"), name))
            added.append(name)
        elif entry.get("gone"):
            entry["gone"] = False
            back.append(name)
    live = set(names)
    for name, entry in out["directory"].items():
        if name not in live and not entry.get("gone"):
            entry["gone"] = True
            gone.append(name)
    changed = {"added": sorted(added), "back": sorted(back), "gone": sorted(gone)}
    return out, {k: v for k, v in changed.items() if v}


def choices(value: dict[str, Any]) -> list[GroupChoice]:
    """The kept list as the rest of the room reads a group: by name, each
    with the directory groups that count toward it right now. A room group
    nothing counts toward has no member and is left out."""
    backing: dict[str, list[str]] = {}
    for name in sorted(value["directory"]):
        entry = value["directory"][name]
        if entry.get("group") and not entry.get("gone"):
            backing.setdefault(entry["group"], []).append(name)
    return [
        GroupChoice(
            name=name, okta_groups=backing[name],
            kind=value["groups"][name].get("kind", "engineering"), hidden=bool(value["groups"][name].get("hidden")),
        )
        for name in sorted(value["groups"])
        if name in backing
    ]


class GroupBook:
    """The room's groups for every reader: the kept list when the room keeps
    one, the config's otherwise. One read of the store per `ttl_s`, so a
    replica follows an edit made on another within that long; the replica
    that made the edit calls `forget` and follows it at once."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        config_groups: Callable[[], list[GroupChoice]],
        *,
        ttl_s: float = 15.0,
        now: Callable[[], float] = time.monotonic,
    ):
        self._session_factory = session_factory
        self._config_groups = config_groups
        self._ttl_s = ttl_s
        self._now = now
        self._lock = threading.Lock()
        self._at: float | None = None
        self._kept: list[GroupChoice] | None = None
        self._inverted: dict[str, str] | None = None

    def _load(self) -> None:
        now = self._now()
        with self._lock:
            if self._at is not None and now - self._at < self._ttl_s:
                return
        try:
            with self._session_factory() as session:
                row = session.get(AdminSetting, KEY)
                value = None if row is None else dict(row.value)
            kept = None if value is None else choices(value)
        except Exception:  # the store or a bad value: what was read last stands
            log.warning("could not read the room's kept groups; using what was read last", exc_info=True)
            with self._lock:
                self._at = now
            return
        inverted = None if kept is None else {n: g.name for g in kept for n in g.okta_groups}
        with self._lock:
            self._kept, self._inverted, self._at = kept, inverted, now

    def forget(self) -> None:
        with self._lock:
            self._at = None

    def kept(self) -> bool:
        """Whether the room keeps its own list (it has read the directory)."""
        self._load()
        return self._kept is not None

    def current(self) -> list[GroupChoice]:
        self._load()
        return list(self._kept) if self._kept is not None else list(self._config_groups())

    def inverted(self) -> dict[str, str] | None:
        """Directory group name -> room group name, for the resolver
        (`OktaGroupResolver.follow`); None while the room keeps no list."""
        self._load()
        return self._inverted


def _row_for_write(session: Session) -> AdminSetting | None:
    """The kept value's row, locked until the caller commits: a read of the
    directory and a person's edit both rewrite the whole value."""
    return session.query(AdminSetting).filter_by(key=KEY).with_for_update().one_or_none()


def _stamp() -> str:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0).isoformat()


def read_directory(session: Session, source: Any, config: Config, *, actor: str = "room", request: Any = None) -> dict | None:
    """Read the groups assigned to the room's app and fold them into the
    kept list, uncommitted. The first read starts the list from the config.
    Answers what changed, or None when the directory could not say (nothing
    is written then)."""
    # Asked before the store is touched, so no row waits locked on the directory.
    names = source.names()
    if names is None:
        return None
    row = _row_for_write(session)
    stored = None if row is None else dict(row.value)
    after, changed = fold(seed(config.groups) if stored is None else stored, names)
    after["read_at"] = _stamp()
    admin_store.put_setting(session, KEY, after, actor=actor, recorded=False)
    if changed or stored is None:
        admin_store.record(
            session, actor=actor, action="groups.read", object_type="groups", object_id="directory",
            before=None, after={"found": len(names), "started": stored is None, **changed},
            landed=admin_store.LANDED_APPLIED, landed_detail="stored", request=request,
        )
    return changed


def _kept_or_refuse(session: Session) -> dict[str, Any]:
    row = _row_for_write(session)
    if row is None:
        raise BadGroupEdit("the room has not read its groups from the directory yet")
    return copy.deepcopy(dict(row.value))


def _agents_by_group(session: Session) -> dict[str, int]:
    counts: dict[str, int] = {}
    for (group,) in session.query(Agent.group_name).filter(Agent.group_name.isnot(None)).all():
        counts[group] = counts.get(group, 0) + 1
    return counts


def _save(session: Session, value: dict[str, Any], *, actor: str, request: Any, action: str, object_id: str,
          before: dict | None, after: dict | None) -> None:
    # A room group nothing rolls into and no agent sits in is only a leftover name.
    used = {e["group"] for e in value["directory"].values() if e.get("group")} | set(_agents_by_group(session))
    value["groups"] = {name: body for name, body in value["groups"].items() if name in used}
    admin_store.put_setting(session, KEY, value, actor=actor, recorded=False)
    admin_store.record(
        session, actor=actor, action=action, object_type="groups", object_id=object_id, before=before, after=after,
        landed=admin_store.LANDED_APPLIED, landed_detail="stored", request=request,
    )


def set_rule(session: Session, rule: dict[str, Any] | None, *, actor: str, request: Any = None) -> int:
    """Keep `rule` and place by it every directory group that has no place
    yet. Groups a person placed stay where they were put. Answers how many
    it placed."""
    rule = checked_rule(rule)
    value = _kept_or_refuse(session)
    before = value.get("rule")
    value["rule"] = rule
    placed = 0
    for name in sorted(value["directory"]):
        entry = value["directory"][name]
        if entry.get("group") is None and not entry.get("gone"):
            group = derive(rule, name)
            if group is not None:
                _place(value, name, group)
                placed += 1
    _save(session, value, actor=actor, request=request, action="groups.rule", object_id="rule",
          before={"rule": before}, after={"rule": rule, "placed": placed})
    return placed


def place(
    session: Session, directory_group: str, group: str | None, *, config: Config, actor: str, request: Any = None
) -> None:
    """Roll one directory group into `group` (made if it is new), or take it
    out of every group with None."""
    value = _kept_or_refuse(session)
    entry = value["directory"].get(directory_group)
    if entry is None:
        raise BadGroupEdit(f"the directory has no group named {directory_group} assigned to the room")
    group = None if group is None else checked_name(group)
    before = entry.get("group")
    if before == group:
        return
    # The panel is for the room's admins, so the last directory group behind
    # an admin group is the one move that could shut everyone out of it.
    if before in config.admin_groups and not entry.get("gone"):
        others = [e for n, e in value["directory"].items()
                  if n != directory_group and e.get("group") == before and not e.get("gone")]
        if not others:
            raise BadGroupEdit(f"{directory_group} is the only directory group behind {before}, which holds the room's admins")
    _place(value, directory_group, group)
    _save(session, value, actor=actor, request=request, action="groups.place", object_id=directory_group,
          before={"group": before}, after={"group": group})


def edit(
    session: Session, name: str, *, config: Config, actor: str, request: Any = None,
    new_name: str | None = None, kind: str | None = None, hidden: bool | None = None,
) -> dict[str, Any]:
    """Change one room group: its section, whether the menus show it, its
    name. A new name that another group already has folds this group into
    that one. A new name moves everything filed under the old one in the
    room's own store (agents, roles); the caller moves what lives elsewhere
    (personas, the permission service's teams) and is told with `renamed`
    and `agents`."""
    value = _kept_or_refuse(session)
    body = value["groups"].get(name)
    if body is None:
        raise BadGroupEdit(f"there is no group named {name}")
    before = {"name": name, **body}
    if kind is not None:
        if kind not in KINDS:
            raise BadGroupEdit(f"a group's section is one of: {', '.join(KINDS)}")
        body["kind"] = kind
    if hidden is not None:
        body["hidden"] = bool(hidden)
    out: dict[str, Any] = {"name": name, "renamed": False, "agents": 0}
    if new_name is not None and new_name.strip() != name:
        new_name = checked_name(new_name)
        # The org config names the room's admins by this name; a rename here
        # would quietly take their standing away.
        if name in config.admin_groups:
            raise BadGroupEdit(f"{name} holds the room's admins by that name in the org config. Change it there first.")
        folded = new_name in value["groups"]
        if not folded:
            value["groups"][new_name] = body
        del value["groups"][name]
        for entry in value["directory"].values():
            if entry.get("group") == name:
                entry["group"] = new_name
        moved = session.query(Agent).filter(Agent.group_name == name).all()
        for agent in moved:
            agent.group_name = new_name
        held = {r.role_id for r in session.query(AdminRoleGroup).filter_by(group_name=new_name)}
        for row in session.query(AdminRoleGroup).filter_by(group_name=name).all():
            session.delete(row)
            if row.role_id not in held:
                session.add(AdminRoleGroup(role_id=row.role_id, group_name=new_name))
        # A connection kept to this group stays kept to it under the new name.
        for row in session.query(AdminIntegration).all():
            kept = (row.spec or {}).get("groups") or []
            if name in kept:
                row.spec = {**row.spec, "groups": sorted({new_name if g == name else g for g in kept})}
        out = {"name": new_name, "was": name, "renamed": True, "agents": len(moved), "folded": folded}
    after = {"name": out["name"], **value["groups"][out["name"]]}
    if after == before:
        return out
    _save(session, value, actor=actor, request=request, action="groups.edit", object_id=name, before=before, after=after)
    return out


def view(session: Session, config: Config, *, can_read: bool) -> dict[str, Any]:
    """What the Groups page shows. `kept` false is a room whose list is still
    the org config's: shown, and not editable here."""
    row = session.get(AdminSetting, KEY)
    value = seed(config.groups) if row is None else dict(row.value)
    agents = _agents_by_group(session)
    rolled: dict[str, list[dict[str, Any]]] = {name: [] for name in value["groups"]}
    unplaced: list[dict[str, Any]] = []
    for name in sorted(value["directory"]):
        entry = value["directory"][name]
        item = {"name": name, "gone": bool(entry.get("gone"))}
        if entry.get("group") in rolled:
            rolled[entry["group"]].append(item)
        elif not item["gone"]:
            unplaced.append(item)
    return {
        "kept": row is not None,
        "can_read": can_read,
        "read_at": value.get("read_at"),
        "rule": value.get("rule"),
        "groups": [
            {
                "name": name,
                "kind": value["groups"][name].get("kind", "engineering"),
                "hidden": bool(value["groups"][name].get("hidden")),
                "agents": agents.get(name, 0),
                "admins": name in config.admin_groups,
                "directory": rolled[name],
            }
            for name in sorted(value["groups"])
        ],
        "unplaced": unplaced,
    }


def read_once(app: Any, *, actor: str = "room", request: Any = None) -> dict | None:
    """One read of the directory for this room, committed. None when the room
    has no app to read or the directory could not say."""
    clients = app.state.clients
    source = getattr(clients, "app_groups", None) if clients is not None else None
    if source is None:
        return None
    with app.state.session_factory() as session:
        changed = read_directory(session, source, app.state.config, actor=actor, request=request)
        if changed is None:
            return None
        session.commit()
    app.state.group_book.forget()
    return changed


async def read_loop(app: Any, *, first_s: float = 20.0, interval_s: float = READ_INTERVAL_S) -> None:
    """Keep the room's groups in step with the directory: once shortly after
    start, then every `interval_s`. A room with no app to read does nothing."""
    import asyncio

    clients = app.state.clients
    if getattr(clients, "app_groups", None) is None:
        return
    delay = first_s
    while True:
        await asyncio.sleep(delay)
        delay = interval_s
        try:
            changed = await asyncio.to_thread(read_once, app)
            if changed is None:
                log.warning("the directory could not list the room's groups; the kept list stands")
            elif changed:
                log.info("room groups read from the directory: %s", {k: len(v) for k, v in changed.items()})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reading the room's groups from the directory failed")
