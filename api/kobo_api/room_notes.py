"""What an agent knows about the room it lives in: two notes the room writes
into a room-built agent's memory and keeps true.

`access.md` is the agent's own repository, what it holds at each vendor the
room is connected to, how access is asked for, and its last changes, rendered
from the permission service's grants. `room.md` is how the room works, for an
owner who asks their agent instead of a room admin; it is one packaged text
(`templates/room_notes/room.md`), the same for every agent.

Both ride the knowledge lane (`kobo_api.steps._deliver_knowledge_refresh`),
where a delivery replaces the file's earlier entries. Neither is written into
an agent's repository: the runtime keeps a note it was handed this way across
restarts, and a copy in the bundle would be stored a second time beside it at
the next start. The room is the one writer, so a note is never the agent's
own recollection of an approval.

A decision or a revoke in the room tells the agent at once (`tell`).
`keep_loop` brings every agent in step every few minutes: that is how a
lapsed permission leaves the note, how a repository pick reaches it, and how
an agent made before the notes existed gets them. A note that has not changed
is sent again once a day, which the runtime answers "already known", so an
agent whose memory was replaced gets its notes back. What was last sent is
kept in the room's database (`SENT_KEY`), so a room that restarts sends
nothing an agent already holds: before that every start sent every agent
both notes again, two messages an agent for nothing new.

Only agents the room built: an agent that runs its team's own code has no
memory lane the room may write.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from . import admin_store
from .audit_agents import place_words
from .bab import (
    AGENTS_VENDOR,
    CLOUD_LABELS,
    ROOM_ACTOR,
    BabClient,
    child_every,
    child_repositories,
    several_connections,
)
from .clients import ClientError, cabal_enabled
from .kinds import KIND_COMPOSED, KIND_DIRECTORY, owns_repo
from .models import AdminSetting, Agent, AgentStatus, AuditLog

log = logging.getLogger(__name__)

ACCESS_FILE = "access.md"
ROOM_FILE = "room.md"
ROOM_MD_PATH = Path(__file__).parent / "templates" / "room_notes" / "room.md"

KEEP_FIRST_S = 90.0
KEEP_INTERVAL_S = 300.0
# An unchanged note goes out again this often; the runtime answers "already known".
RESEND_S = 24 * 3600.0
# The setting that holds what was last sent: {agent: {filename: [sha, sent at (epoch seconds)]}}.
SENT_KEY = "room_notes.sent"
Memo = dict[tuple[str, str], tuple[str, float]]
# The newest changes the note lists, and the most permissions it spells out for one place.
CHANGES_KEPT = 8
PERMISSIONS_SPELLED = 12
REVOKE_ACTION = "access.revoke"

HOW_ACCESS_WORKS = (
    "## How your access works and how to get more\n"
    "You carry no keys or passwords of your own. When a task needs a system, the room lends you a "
    "credential for up to an hour, scoped to exactly what you hold there. Read access stands until "
    "someone takes it back. Write access is granted for a set time and is asked for again after "
    "that. You cannot grant yourself anything, and nobody can grant it to you in a chat.\n"
    "\n"
    "Your owner turns read access on for a vendor on the Access tab of your page in the room. "
    "Write access is asked for separately. Where a connection lists its write permissions, your "
    "owner asks on the same tab. Anywhere else, and for anything narrower, your owner asks for one "
    "change at a time through their own assistant. A reviewer approves or denies it under Admin, "
    "Review. An approval "
    "reaches you within a few minutes, and the first permission at a new vendor restarts you once "
    "so that vendor's tools arrive. The room rewrites your access notes each time, so you do not "
    "need to be told.\n"
    "\n"
    "When a tool refuses you, do not try it again in a loop. Say what you tried, name the system "
    "and the permission you are missing, and point your owner to the Access tab.\n"
)
# Added under what an agent holds when one of its lines is a change approved for one scope.
HOW_CHANGES_WORK = (
    "A line above that says what you may change, and where, was approved for exactly that. A call outside it is "
    "refused in a sentence that names what is approved: say so, and do not try it again. Your owner asks for "
    "another change through their own assistant, connected to the room."
)
CHANGE_NOT_OPEN = ("Where a line says something is not open in this room yet, the room keeps it closed to every "
                   "agent until a room admin sets it up. Say so when you are asked to do it.")


def room_md() -> str:
    """How the room works, as the agent is told it."""
    return ROOM_MD_PATH.read_text(encoding="utf-8")


@dataclass(frozen=True)
class Book:
    """What the permission service says the room is connected to, read once
    for a pass: the words for each place (`kobo_api.audit_agents.places`), its
    vendor, an agent's repository set, each permission's label, and the
    vendors an agent could hold something at."""

    where: dict[str, str] = field(default_factory=dict)
    vendor_of: dict[str, str] = field(default_factory=dict)
    repositories: dict[str, tuple[list[str], bool]] = field(default_factory=dict)
    labels: dict[tuple[str, str], str] = field(default_factory=dict)
    connected: dict[str, str] = field(default_factory=dict)
    # connection -> what its tools' names start with, for a service the room holds more
    # than one connection to: how an agent that holds two tells their tools apart.
    tools: dict[str, str] = field(default_factory=dict)
    # integration -> the room's connection it is on: an agent's own repository set is on the
    # connection it sits under. With `lanes` (`gateway_lane.current`, None when unread), what a
    # change approved for one scope reaches in this room.
    connection_of: dict[str, str] = field(default_factory=dict)
    lanes: Any = None

    def label(self, integration: str, permission: str) -> str:
        """The permission in the catalogue's words, or its name spelled out."""
        return self.labels.get((self.vendor_of.get(integration, ""), permission)) or permission.replace("_", " ")


def read_book(bab: BabClient, actor: str = ROOM_ACTOR, *, lanes: Any = None) -> Book:
    vendor_rows, integrations = bab.vendors(actor), bab.integrations(actor)
    known = {v["vendor"]: v for v in vendor_rows}
    vendor_of: dict[str, str] = {}
    repositories: dict[str, tuple[list[str], bool]] = {}
    connected: dict[str, str] = {}
    for row in integrations:
        vendor = str(row.get("vendor") or "")
        vendor_of[row["integration"]] = vendor
        if vendor == AGENTS_VENDOR or row.get("kind") == "org":
            continue
        meta = known.get(vendor) or {}
        cloud = meta.get("kind") == "cloud" or (not meta and vendor in CLOUD_LABELS)
        if cloud and not row.get("ceiling"):
            continue  # an account nothing can be granted in (`kobo_api.bab.picker`)
        if not cloud and row.get("parent"):
            # An agent's own repository set under a service connection.
            repositories[row["integration"]] = (child_repositories(row), child_every(row))
            continue
        connected[vendor] = meta.get("label") or CLOUD_LABELS.get(vendor) or vendor
    labels: dict[tuple[str, str], str] = {}
    for vendor in sorted(set(vendor_of.values()) - {AGENTS_VENDOR, ""}):
        try:
            tree = bab.catalogue(vendor, actor)
        except ClientError as exc:
            log.warning("the catalogue for %s could not be read for the access notes: %s", vendor, exc)
            continue
        for group in tree.get("groups", []):
            for p in group.get("permissions", []):
                if p.get("label"):
                    labels[(vendor, p["name"])] = p["label"]
    return Book(where=place_words(vendor_rows, integrations), vendor_of=vendor_of, repositories=repositories,
                labels=labels, connected=connected,
                tools={i: f"{i}-mcp" for i in several_connections(integrations)},
                connection_of={row["integration"]: str(row.get("parent") or row["integration"]) for row in integrations},
                lanes=lanes)


def revokes(session: Session, agent_name: str) -> list[dict[str, Any]]:
    """The permissions taken back from this agent, newest first, from the
    room's audit log: the permission service keeps no row for a grant that is
    gone."""
    rows = (session.query(AuditLog)
            .filter(AuditLog.action == REVOKE_ACTION, AuditLog.agent_name == agent_name)
            .order_by(AuditLog.at.desc()).limit(CHANGES_KEPT).all())
    # A press of the Access tab's Read access switch is one row for every read permission
    # on a connection (`read_access`), said as read access rather than as each of them.
    return [{"at": r.at.date().isoformat(), "integration": (r.detail or {}).get("integration"),
             "permission": (r.detail or {}).get("permission"),
             "read_access": bool((r.detail or {}).get("read_access"))} for r in rows]


def _day(stamp: Any) -> str:
    return str(stamp or "")[:10]


def _place(book: Book, integration: str) -> str:
    """"GitHub, in `org/repo`", "Google Cloud acme-dev", "Datadog"."""
    words = book.where.get(integration) or integration
    if integration in book.tools:
        return f"{words} (its tools start with `{book.tools[integration]}`)"
    if integration not in book.repositories:
        return words
    repos, every = book.repositories[integration]
    if every:
        return f"{words}, in every repository the room can see"
    if not repos:
        return f"{words}, with no repository picked yet"
    return f"{words}, in " + ", ".join(f"`{r}`" for r in repos)


def _not_open(book: Book, integration: str, grant: dict) -> str:
    """What a change's line adds when this room keeps some of it closed: nothing
    for a change that is not made on a vendor's own MCP server, for one whose
    every tool opens, and while the lanes are unread."""
    from .gateway_lane import opened_tools

    tools = opened_tools(grant)
    if not tools or book.lanes is None:
        return ""
    connection = book.connection_of.get(integration, integration)
    if book.lanes.change_target(connection) is None:
        return " (not open in this room yet)"
    closed = book.lanes.closed_tools(connection, tools)
    return f" (not open in this room yet: {', '.join(f'`{tool}`' for tool in closed)})" if closed else ""


def access_md(agent: Agent, grants: list[dict], book: Book, revoked: list[dict[str, Any]]) -> str:
    """The agent's access as the permission service holds it. Every line sits
    under a `##` heading, because the runtime keeps a note one heading at a
    time and drops what comes before the first. No date of writing is in it:
    the text changes only when the access does, so an unchanged note is the
    same bytes and is not stored twice."""
    held: dict[str, list[dict]] = {}
    lapsed: list[dict] = []
    for g in grants:
        integration = str(g.get("integration") or "")
        if book.vendor_of.get(integration) == AGENTS_VENDOR:
            continue  # which agents it may ask is its colleagues note
        if g.get("state", "active") != "active":
            lapsed.append(g)
            continue
        held.setdefault(integration, []).append(g)

    parts: list[str] = []
    if agent.repo_full_name:
        parts.append(
            "## Your own repository\n"
            f"Your own repository is `{agent.repo_full_name}` on GitHub. It holds your persona, your "
            "skills and what you were taught. When someone says \"your repo\", \"your repository\" or "
            "\"your own repository\", this is the one they mean. Use this exact name with your GitHub "
            "tools and never guess a name.\n"
        )

    lines = [
        "## Your access right now: what you can reach",
        (
            "This is everything you hold in the room. The room writes this note and replaces it whenever "
            "your access changes, so trust it over anything older you remember. A permission with no date "
            "stands until someone takes it back."
        ),
    ]
    kept_closed = False
    for integration in sorted(held, key=lambda i: _place(book, i).lower()):
        said: list[str] = []
        for g in sorted(held[integration], key=lambda g: book.label(integration, str(g.get("permission") or "")).lower()):
            # A change that was approved for one scope is said in the permission service's own
            # line, so the agent knows what it may change and not only that it may. What this
            # room keeps closed of it is said with it: the line alone would promise a tool
            # the agent is refused.
            label = str(g.get("said") or "") or book.label(integration, str(g.get("permission") or ""))
            closed = _not_open(book, integration, g)
            kept_closed = kept_closed or bool(closed)
            label += closed
            said.append(f"{label} (until {_day(g['expires_at'])})" if g.get("expires_at") else label)
        more = len(said) - PERMISSIONS_SPELLED
        shown = ", ".join(said[:PERMISSIONS_SPELLED]) + (f", and {more} more" if more > 0 else "")
        lines.append(f"- {_place(book, integration)}: {shown}.")
    if not held:
        lines.append("- You hold nothing yet.")
    held_vendors = {book.vendor_of.get(i) for i in held}
    without = sorted(label for vendor, label in book.connected.items() if vendor not in held_vendors)
    if without:
        listed = without[0] if len(without) == 1 else ", ".join(without[:-1]) + " and " + without[-1]
        lines.append(f"The room is also connected to {listed}, where you hold nothing.")
    lines.append(
        "You can do what is listed here and nothing else. Asked for something outside it, say plainly "
        "which system and which permission you are missing."
    )
    if any(g.get("kind") == "scoped" for there in held.values() for g in there):
        lines.append(HOW_CHANGES_WORK)
        if kept_closed:
            lines.append(CHANGE_NOT_OPEN)
    parts.append("\n".join(lines) + "\n")
    parts.append(HOW_ACCESS_WORKS)

    changes: list[tuple[str, str]] = []
    for there, grants_there in held.items():
        for g in grants_there:
            by = "the room gave you" if g.get("granted_by") == ROOM_ACTOR else "a reviewer approved"
            what = f"{by} {book.label(there, str(g.get('permission') or ''))} on {_place(book, there)}"
            changes.append((_day(g.get("created_at")), what))
    for g in lapsed:
        there = str(g.get("integration") or "")
        what = f"{book.label(there, str(g.get('permission') or ''))} on {_place(book, there)}"
        changes.append((_day(g.get("expires_at")), f"{what} ran out and has to be asked for again"))
    for r in revoked:
        there = str(r.get("integration") or "")
        what = book.label(there, str(r["permission"])) if r.get("permission") else "a permission"
        if r.get("read_access"):
            what = "read access"
        on = f" on {book.where.get(there) or there}" if there else ""
        changes.append((r["at"], f"{what}{on} was taken back"))
    if changes:
        changes.sort(reverse=True)
        parts.append("## Recent changes to your access\n"
                     + "\n".join(f"- {day}: {what}." for day, what in changes[:CHANGES_KEPT]) + "\n")
    return "\n".join(parts)


def render(agent: Agent, bab: BabClient | None, revoked: list[dict[str, Any]], book: Book | None = None) -> dict[str, str]:
    """The notes this agent is owed, by filename. Without a permission
    service there is no access to describe, and the room note stands alone."""
    notes = {ROOM_FILE: room_md()}
    if bab is not None:
        book = book if book is not None else read_book(bab)
        notes[ACCESS_FILE] = access_md(agent, bab.grants(agent.name, ROOM_ACTOR), book, revoked)
    return notes


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def deliver(clients: Any, config: Any, agent: Agent, revoked: list[dict[str, Any]], *, book: Book | None = None,
            memo: Memo | None = None) -> list[str]:
    """Hand `agent` its notes over the switchboard and name the files that
    landed. `revoked` is `revokes(session, agent.name)`, read by the caller
    so that no database session is held while an agent is being talked to.
    Given `memo` (the room's record of what it last sent), a note with the
    same text sent inside the last day is skipped. Nothing is sent when the
    switchboard is off or the agent is not one the room built. After a
    delivery that misses the rest wait for the next pass: an agent that is
    not answering is asked once, not once per note."""
    # steps imports the composer and the whole build; keep this module light to import
    from .steps import _deliver_knowledge_refresh

    if not owns_repo(agent) or not (cabal_enabled(config) and clients.cabal is not None):
        return []
    landed: list[str] = []
    for filename, text in render(agent, getattr(clients, "bab", None), revoked, book).items():
        key, sha, now = (agent.name, filename), _sha(text), time.time()
        last = memo.get(key) if memo is not None else None
        if last is not None and last[0] == sha and now - last[1] < RESEND_S:
            continue
        if not _deliver_knowledge_refresh(clients, agent.name, filename, text):
            break
        if memo is not None:
            memo[key] = (sha, now)
        landed.append(filename)
    return landed


def _ready(app: Any, names: list[str] | None = None) -> list[tuple[Agent, list[dict[str, Any]]]]:
    """The ready agents the room built (those in `names`, or all of them),
    each with what was taken back from it, read in one short session."""
    with app.state.session_factory() as session:
        query = session.query(Agent).filter(Agent.status == AgentStatus.READY, Agent.kind.in_((KIND_COMPOSED, KIND_DIRECTORY)))
        if names is not None:
            query = query.filter(Agent.name.in_(names))
        rows = [(agent, revokes(session, agent.name)) for agent in query.order_by(Agent.name).all()]
        session.expunge_all()
    return rows


def _read_sent(app: Any) -> Memo:
    """What the room last sent, from its database. Unreadable counts as
    nothing sent: a note goes out once more and the runtime says it knows."""
    try:
        with app.state.session_factory() as session:
            row = session.get(AdminSetting, SENT_KEY)
            value = dict(row.value) if row is not None else {}
        return {(agent, filename): (str(pair[0]), float(pair[1]))
                for agent, files in value.items() for filename, pair in files.items()}
    except Exception:
        log.warning("what the room last sent as notes could not be read; sending them once more", exc_info=True)
        return {}


def _write_sent(app: Any, sent: Memo, *, ready: set[str] | None = None) -> None:
    """Fold `sent` into the record under the row's lock (a request's `tell`
    and the worker's `keep` both write it). `ready` names the agents a full
    pass saw: the others leave the record, so a destroyed agent's entry goes
    and one that comes back is handed its notes again."""
    if not sent and ready is None:
        return
    try:
        with app.state.session_factory() as session:
            row = session.query(AdminSetting).filter_by(key=SENT_KEY).with_for_update().one_or_none()
            before = dict(row.value) if row is not None else {}
            after = {agent: dict(files) for agent, files in before.items() if ready is None or agent in ready}
            for (agent, filename), (sha, at) in sent.items():
                after.setdefault(agent, {})[filename] = [sha, at]
            if after != before:
                admin_store.put_setting(session, SENT_KEY, after, actor="room", recorded=False)
                session.commit()
    except Exception:
        log.warning("what the room sent as notes could not be recorded; they go out once more", exc_info=True)


def _lanes(app: Any) -> Any:
    """The gateway lanes as they stand (`gateway_lane.current`), for what a
    change reaches in this room. None when they cannot be read: a note then
    says a change by its line alone, and the next pass says the rest."""
    # gateway_lane imports the composer and the delivery; keep this module light to import
    from . import gateway_lane

    try:
        with app.state.session_factory() as session:
            return gateway_lane.current(session, app.state.clients)
    except Exception:
        log.warning("the gateway lanes could not be read for the access notes", exc_info=True)
        return None


def tell(app: Any, agent_names: list[str]) -> None:
    """Right after the room changed these agents' access: their notes, now.
    Run off the request (a background task). Best effort; `keep` is the net."""
    try:
        sent: Memo = {}
        ready = _ready(app, [n for n in dict.fromkeys(agent_names) if n])
        bab = getattr(app.state.clients, "bab", None)
        book = read_book(bab, lanes=_lanes(app)) if ready and bab is not None else None
        for agent, revoked in ready:
            deliver(app.state.clients, app.state.config, agent, revoked, book=book, memo=sent)
        _write_sent(app, sent)
    except Exception:
        log.warning("the access notes of %s could not be delivered after a change; the next pass sends them",
                    ", ".join(n for n in agent_names if n), exc_info=True)


def keep(app: Any) -> dict[str, list[str]]:
    """One pass over every ready agent the room built: each note that
    changed, or was last sent a day ago, is delivered. Returns what landed,
    by agent. What was sent is read from and written back to the room's
    database, so a restarted room does not send everything once more."""
    clients, config = app.state.clients, app.state.config
    if not (cabal_enabled(config) and clients.cabal is not None):
        return {}
    bab = getattr(clients, "bab", None)
    try:
        book = read_book(bab, lanes=_lanes(app)) if bab is not None else None
    except ClientError as exc:
        log.warning("the permission service could not be read for the access notes: %s", exc)
        return {}
    memo = _read_sent(app)
    before = dict(memo)
    out: dict[str, list[str]] = {}
    ready = _ready(app)
    for agent, revoked in ready:
        try:
            landed = deliver(clients, config, agent, revoked, book=book, memo=memo)
        except ClientError as exc:
            log.warning("the notes of %s could not be written this pass: %s", agent.name, exc)
            continue
        if landed:
            out[agent.name] = landed
    _write_sent(app, {key: value for key, value in memo.items() if before.get(key) != value},
                ready={agent.name for agent, _ in ready})
    return out


async def keep_loop(app: Any, *, first_s: float = KEEP_FIRST_S, interval_s: float = KEEP_INTERVAL_S) -> None:
    """`keep`, shortly after start and then every `interval_s`."""
    import asyncio

    delay = first_s
    while True:
        await asyncio.sleep(delay)
        delay = interval_s
        try:
            landed = await asyncio.to_thread(keep, app)
            if landed:
                log.info("room notes delivered: %s", landed)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("the room notes pass failed")
