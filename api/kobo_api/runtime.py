"""Changing an existing agent's runtime image (#15).

Every agent is BUILT on the org default (`Config.runtime_image`) — there is
no runtime choice at create time. This module is the only way that moves
afterwards, and it exists for two jobs: pinning one agent to a specific tag
or digest of the org runtime, and carrying an agent that was created on an
older alternative runtime back onto the default. Without it either job
means destroy-and-recreate — which discards Slack wiring, accumulated agent
memory and channel membership, none of which is a runtime concern.

THE VALUE LIVES IN TWO PLACES AND BOTH HAVE TO MOVE TOGETHER. The
`Dockerfile`'s `FROM` ref is what a build actually uses, but
`Agent.runtime_image` (`kobo_api.models`) is what `kobo_api.main.
_runtime_image_for_repo` reads, and that accessor is what four *unrelated*
post-create write paths pass when they re-pin the Dockerfile on their own
commits:

    slack_setup.wire_slack            tooling.upload_tooling_file
    intake.upload_intake_file         tooling.import_tooling

So a change that rewrote only the Dockerfile would be reverted by the next
teach note, tool upload or Slack re-wire — and because the generated CI
rebuilds and hard-rotates the pod (Recreate strategy) on every push, the
revert would take effect rather than sit inert. That revert is named in the
commit that makes it and logged (`kobo_api.composer.repin_commit_note`,
issue #140). The row is the authority; the file is a projection of it.
`commit_runtime_image` below moves the file, and `move_agent` moves the row
with it: the one move both the owner's press on an agent's own page and the
admin's press for every agent behind the room (`move_every_agent`) make.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session, object_session

from kobo_api import audit, delivery
from kobo_api.agent_ask import may_ask, writes_bundle
from kobo_api.agent_memory import people_for, people_record, takes_memory_by_default
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import (
    update_agent_yaml_ask,
    update_agent_yaml_helper,
    update_agent_yaml_memory,
    update_dockerfile_runtime_image,
)
from kobo_api.kinds import KIND_DIRECTORY, is_connected
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

# The advisory lock one replica holds while it moves every agent
# (`move_every_agent`); ASCII "koborun", distinct from the nightly sweep's
# and the catalog ingest's so none of them ever waits on another.
RUNTIME_MOVE_LOCK_ID = 0x6B6F626F72756E


def registry_root_of(org_default: str) -> str:
    """Where this room's images come from, derived from the one runtime it
    builds on rather than configured beside it.

    Named once because two unrelated readers ask it: the runtime-image
    validator below, which refuses a ref from anywhere else, and the
    connect scan, which warns when a team's own base image comes from
    somewhere else. Two derivations of the same rule would be two rules.
    """
    return org_default.rsplit("/", 1)[0] + "/"


def validate_runtime_image(runtime_image: str, *, org_default: str) -> str | None:
    """`None` when `runtime_image` may be used, else the rejection copy.

    PROVENANCE IS THE WHOLE RULE: an image may be any ref under the org
    default's own registry root, and nothing else. Existence is CI's
    problem — a bad tag fails the first build loudly — but a foreign
    registry is not something a room ever runs, so it is refused before it
    can reach a Dockerfile.

    The root is derived from `org_default` rather than configured beside
    it, so the one runtime an org builds on is also the one thing that says
    where its images come from; there is no second list to drift from it.

    Returns the message rather than raising, because both callers answer
    422 with it in a JSON body and neither wants an exception to format.
    """
    registry_root = registry_root_of(org_default)
    if not runtime_image.startswith(registry_root):
        return (
            f"runtime_image must live under {registry_root!r} "
            f"(got {runtime_image!r})"
        )
    return None


def commit_runtime_image(
    github: GitHubClient, repo: str, runtime_image: str, *,
    memory: bool = False, people: list[str] | None = None, ask: bool | None = None,
    helper: str | None = None, on_demand: Callable[[Path], object] | None = None,
) -> str:
    """Clone `repo`, re-point its `Dockerfile`'s `FROM` at `runtime_image`,
    commit, and push. Returns the pushed commit's local sha.

    `memory` turns memory in conversation on in the bundle in the same commit
    (`kobo_api.agent_memory.takes_memory_by_default`): the caller is moving
    the agent onto a runtime that keeps it, and the agent should come back
    with it. One restart carries both: a commit that moved `FROM` builds, and
    that build's deploy is the restart, so the bundle is published and no
    second restart is asked for ahead of it. A commit that found `FROM`
    already there builds nothing, and the bundle is delivered by a restart as
    any bundle change is. `people` rides the same commit for an agent that
    keeps memory after the move (`kobo_api.agent_memory.people_for`).

    `ask` writes the runtime's question tool into the bundle (true) or takes
    it out (false) in the same commit, and leaves the bundle alone when None
    (`kobo_api.agent_ask`). Taking it out is not optional on a move to a
    runtime that does not know the tool: that runtime refuses to start on a
    bundle that names it.

    `helper` names the agent's helper model in the bundle in the same commit,
    in the form the bundle names a model (`kobo_api.helper_model.rides_a_move`):
    the room's default, for an agent that follows the room and is moving onto
    a runtime new enough to take one. None leaves the bundle's helper alone.

    `on_demand` is called with the bundle after all of the above, in the same
    commit (`kobo_api.tools_on_demand.Rider`): it writes the keys for tools
    opened on demand for an agent moving onto a runtime that reads them, and
    takes them out on a move off one.

    Same clone-mutate-push idiom as `kobo_api.metadata.commit_card_metadata`
    and `kobo_api.tooling.upload_tooling_file`, and the same
    no-op-still-returns-head semantics: re-pinning to the image the file
    already names pushes nothing and reports the unchanged head, because
    `update_dockerfile_runtime_image` is idempotent by construction.

    Raises `ClientError` on any GitHub-side failure — the caller answers
    502 and, critically, must do so BEFORE committing its session, so the
    row and the file cannot disagree. Nothing is swallowed here.

    THE PUSH IS THE DEPLOY. The agent repo's generated CI rebuilds and
    hard-rotates the pod on every push, so there is no separate rebuild or
    redeploy step for a caller to forget; landing the commit is what moves
    the running agent onto the new runtime.
    """
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        moved = update_dockerfile_runtime_image(workdir / "Dockerfile", runtime_image) is not None
        if memory or people is not None:
            update_agent_yaml_memory(workdir / "bundle", on=True, people=people)
        if ask is not None:
            update_agent_yaml_ask(workdir / "bundle", on=ask)
        if helper is not None:
            update_agent_yaml_helper(workdir / "bundle", model=helper)
        if on_demand is not None:
            on_demand(workdir / "bundle")
        delivery.push(github, workdir, f"kobo: runtime image -> {runtime_image}", restart=not moved)
        return github.local_head(workdir)


@dataclass(frozen=True)
class RuntimeMove:
    """What one agent's move did: the pushed commit, the runtime the agent
    held by choice before (None when it followed the room), whether memory
    in conversation came on with it, and the helper model the commit wrote
    with it (a catalogue id, None when it wrote none)."""

    sha: str
    previous: str | None
    memory_turned_on: bool
    helper: str | None = None


def move_agent(
    github: GitHubClient, agent: Agent, runtime_image: str, *, room_runtime: str,
    helper: tuple[str, str] | None = None, on_demand=None,
) -> RuntimeMove:
    """Move `agent` onto `runtime_image`: the row in memory, then the file.
    The caller commits its session only when this returns, so a push that
    fails (`ClientError`) leaves the row and the file on the value they
    already agreed on once the caller rolls back.

    Both columns move (2026-11-01): the fact, because the commit writes
    exactly this ref on the FROM line; and the choice. Asking for the room's
    own runtime means "follow the room", so the choice clears and the next
    room move carries this agent too, instead of pinning it to today's pin
    for good. Any other ref is a deliberate hold and is kept.

    Memory in conversation comes with a runtime that keeps it (2026-12-08):
    the switches ride the same commit, so the agent restarts once and comes
    back with both. Only where the room can read the version off the ref,
    and never for an agent whose owner turned memory off.

    The question tool moves with the runtime too (`kobo_api.agent_ask`): the
    same commit writes it for a runtime the room knows has it and takes it
    out for any other, since a runtime without it does not start on a bundle
    that names it.

    `helper` is the room's default helper model for an agent that follows
    the room, as `kobo_api.helper_model.rides_a_move` answers it: the same
    commit names it and the row keeps it, so the agent restarts once.

    `on_demand` is the agent's `kobo_api.tools_on_demand.Rider` for the
    runtime it moves onto: the same commit writes the keys for tools opened
    on demand, or takes them out, and the row keeps what it wrote."""
    previous = agent.runtime_image
    brings_memory = not agent.memory_on and takes_memory_by_default(agent, runtime_image)
    # Who it keeps things in mind for goes in the same commit, for an agent
    # that has memory on once it is there: one restart, not two.
    # Read BEFORE the row changes (issue #704): a query after the change
    # flushes it, which opens a write transaction on the caller's session,
    # and in a room that keeps its own repositories the push below writes
    # the new head through a session of its own (`RoomRepoStore.pushed`).
    # On SQLite that second writer then waits on the first and fails with
    # "database is locked". Nothing between here and the push may query.
    session = object_session(agent)
    people = (
        people_for(session, agent, runtime_image)
        if session is not None and (agent.memory_on or brings_memory)
        else None
    )
    agent.runtime_image = None if runtime_image == room_runtime else runtime_image
    agent.built_runtime_image = runtime_image
    # The question tool: written once, for an agent that does not carry it
    # yet, and taken out on every move to a runtime the room cannot read as
    # having it, whatever the row says (a file is cheap to check, and a
    # runtime without the tool does not start on a bundle that names it).
    asks = None
    if writes_bundle(agent):
        if not may_ask(agent, runtime_image):
            asks = False
        elif not agent.asks_people:
            asks = True
    sha = commit_runtime_image(
        github, agent.repo_full_name, runtime_image, memory=brings_memory, people=people, ask=asks,
        helper=helper[1] if helper else None, on_demand=on_demand,
    )
    if on_demand is not None:
        on_demand.keep(agent)
    if helper:
        agent.helper_model = helper[0]
    if asks is not None:
        agent.asks_people = asks
    if brings_memory:
        agent.memory_on = True
    if people is not None:
        agent.memory_people = people_record(people)
    return RuntimeMove(sha=sha, previous=previous, memory_turned_on=brings_memory, helper=helper[0] if helper else None)


def agents_off_the_room_runtime(session: Session, room_runtime: str) -> tuple[list[Agent], list[Agent]]:
    """The ready agents the room builds whose files name a runtime other
    than the room's, as two lists: those that follow the room and are
    behind it, and those that hold a runtime of their own by choice.

    Only the runtime the room has READ from the agent's files counts
    (`Agent.built_runtime_image`), the same fact the agent's own page
    compares: an agent whose file has not been read yet is in neither list.
    An agent on its team's code and a directory entry have no runtime line
    the room writes, and are in neither."""
    rows = (
        session.query(Agent)
        .filter(
            Agent.status == AgentStatus.READY,
            Agent.repo_full_name.isnot(None),
            Agent.built_runtime_image.isnot(None),
            Agent.built_runtime_image != room_runtime,
        )
        .order_by(Agent.name)
        .all()
    )
    rows = [a for a in rows if not is_connected(a) and a.kind != KIND_DIRECTORY]
    return [a for a in rows if a.runtime_image is None], [a for a in rows if a.runtime_image is not None]


def move_every_agent(
    session: Session, github: GitHubClient, room_runtime: str, *, actor: str,
    helper_for: Callable[[Agent], tuple[str, str] | None] | None = None,
    on_demand_for: Callable[[Agent], object] | None = None,
) -> dict:
    """Move every agent that follows the room and is behind it onto the
    room's runtime, one after another, each its own commit to its repository
    and to the database: one failure costs one agent, which stays behind and
    is moved by the next press. An agent that holds a runtime of its own is
    left where it is. `actor` is the admin who pressed, and each agent's
    record carries their name. `helper_for` answers the room's default
    helper model for an agent that follows the room, and `on_demand_for` its
    keys for tools opened on demand on the room's runtime (`move_agent`).
    Never raises past a single agent."""
    out: dict = {"moved": [], "failed": [], "memory_turned_on": []}
    behind, _held = agents_off_the_room_runtime(session, room_runtime)
    for agent in behind:
        name, was = agent.name, agent.built_runtime_image
        try:
            move = move_agent(
                github, agent, room_runtime, room_runtime=room_runtime,
                helper=helper_for(agent) if helper_for is not None else None,
                on_demand=on_demand_for(agent) if on_demand_for is not None else None,
            )
            audit.record(
                session, action="agent.runtime.change", target_kind="agent", target_id=name, agent_name=name,
                actor=actor,
                summary=f"{actor.split('@', 1)[0]} moved agent {name} to the room's runtime, with every agent behind it",
                detail={
                    "runtime_image": room_runtime, "previous": move.previous, "moved_from": was,
                    "memory_turned_on": move.memory_turned_on, "helper_model": move.helper,
                    "with_every_agent": True,
                },
            )
            session.commit()
            out["moved"].append(name)
            if move.memory_turned_on:
                out["memory_turned_on"].append(name)
        except ClientError as exc:
            session.rollback()
            out["failed"].append(name)
            log.warning("could not move agent %s to the room's runtime (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"].append(name)
            log.exception("could not move agent %s to the room's runtime", name)
    return out
