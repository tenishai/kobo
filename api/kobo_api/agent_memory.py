"""Memory in conversation for one agent (tenishai/kobo#615).

With it on, the agent records its conversations, keeps what is worth keeping
from them by itself, saves what a person asks it to remember there and then,
and can look up what was said before. The runtime does all of that; the room
only says so in the agent's bundle: the `memory.*` switches and the two
memory tools on the allow list (`composer.update_agent_yaml_memory`).

The choice lives in two stores, like the Slack reading lane: the agents row
(`Agent.memory_on`, what the page and the nightly learnings pass read) and
the agent's repository (what the running agent reads). `commit_memory` moves
the repository half in one commit; the route moves the row once it has landed.

A runtime older than `MEMORY_MIN_RUNTIME` ignores the switches and offers neither
tool, so a bundle that carries them is harmless there, and it would also do
nothing. The switch is therefore refused on such a runtime, and an agent
moved back to one reads as off (`memory_on`): it keeps Teach and its
nightly learnings, as before.

Nobody has to press that switch (2026-12-08). The room turns memory on by
itself wherever it KNOWS the runtime keeps it (`takes_memory_by_default`): at
birth, in the commit that moves an older agent onto such a runtime, and in
the nightly pass for an agent that got there some other way (`adopt_memory`).
The switch is how an owner says no for one agent, and a no is kept
(`Agent.memory_declined`).
"""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path

from kobo_api import audit, delivery
from kobo_api.archetypes import ARCHETYPE_TEAM_GUIDE
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import runtime_version, update_agent_yaml_memory
from kobo_api.kinds import KIND_DIRECTORY, is_connected
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

# The first runtime release that reads the switches.
MEMORY_MIN_RUNTIME = (0, 12, 0)
MEMORY_MIN_RUNTIME_LABEL = ".".join(str(part) for part in MEMORY_MIN_RUNTIME)

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


def runtime_carries_memory(runtime_image: str | None) -> bool:
    """Whether the runtime behind `runtime_image` may be asked to keep memory.
    False only for a tag that is a version older than `MEMORY_MIN_RUNTIME`. A tag
    that is not a version (a build somebody made by hand, a digest, `latest`)
    is let through: the room cannot tell what it carries, the switches are
    harmless where they are not read, and whoever pinned it knows."""
    match = _VERSION_RE.match(runtime_version(runtime_image or ""))
    if match is None:
        return True
    return tuple(int(part) for part in match.groups()) >= MEMORY_MIN_RUNTIME


def runtime_known_to_carry_memory(runtime_image: str | None) -> bool:
    """Whether the room can read off `runtime_image` that it keeps memory: its
    tag is a version at or past `MEMORY_MIN_RUNTIME`. The stricter half of
    `runtime_carries_memory`, for when the room decides and nobody pressed
    anything: a digest with no tag, or a build somebody tagged by hand, may be
    older than the switches, and a page that said memory was on over a runtime
    that ignores it would take Teach and Learnings away for nothing. Pin
    `tag@digest` to keep the exact build and let the room read the version."""
    match = _VERSION_RE.match(runtime_version(runtime_image or ""))
    return match is not None and tuple(int(part) for part in match.groups()) >= MEMORY_MIN_RUNTIME


def takes_memory_by_default(agent, runtime_image: str | None) -> bool:
    """Whether the room turns memory on for `agent` by itself once it runs on
    `runtime_image`. Never for an agent that runs its team's own code or lives
    in a folder (the room writes neither bundle after birth), never for a team
    guide (it answers from what its owner taught it), and never for one whose
    owner turned it off."""
    return (
        not is_connected(agent)
        and getattr(agent, "kind", None) != KIND_DIRECTORY
        and getattr(agent, "archetype", None) != ARCHETYPE_TEAM_GUIDE
        and not getattr(agent, "memory_declined", False)
        and runtime_known_to_carry_memory(runtime_image)
    )


def agent_runtime_image(agent, room_runtime_image: str) -> str:
    """What the agent runs on: the fact from its files when the room has
    read them, else its own pin, else the room's."""
    return agent.built_runtime_image or agent.runtime_image or room_runtime_image


def memory_on(agent, room_runtime_image: str) -> bool:
    """Whether the agent keeps memory in conversation right now: its owner
    turned it on and its runtime acts on it. An agent that runs its team's
    own code has no bundle of the room's, so never."""
    return (
        bool(getattr(agent, "memory_on", False))
        and not is_connected(agent)
        and runtime_carries_memory(agent_runtime_image(agent, room_runtime_image))
    )


def commit_memory(
    github: GitHubClient, repo: str, *, on: bool, redeliver: bool = False
) -> tuple[str, bool]:
    """Clone `repo`, turn memory in conversation on or off in its bundle,
    commit and push. Returns the head and whether the running agent is
    restarting with it: false in a room that builds each change, and for a
    bundle that already says so, which pushes nothing.

    `redeliver` is for that last case when the room's own record disagrees
    with the file (an earlier save whose commit landed and whose delivery
    failed, or switches somebody wrote by hand): the bundle is published as
    it stands and the agent restarted. Raises `ClientError` on any GitHub,
    agent.yaml or delivery failure."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        update_agent_yaml_memory(workdir / "bundle", on=on)
        pushed = delivery.push(
            github, workdir,
            "kobo: it keeps memory in conversation" if on else "kobo: it no longer keeps memory in conversation",
        )
        delivered = pushed and delivery.configured()
        if not pushed and redeliver:
            delivered = delivery.redeliver(github, workdir)
        return github.local_head(workdir), delivered


def adopt_memory(session, github: GitHubClient) -> dict:
    """Turn memory on for every ready agent that is already built on a runtime
    known to keep it and has it off without anybody having said so: one that
    moved there before the room did this by itself, or whose runtime line was
    changed by hand. Its bundle gets the switches (`commit_memory`) and the
    agent restarts with them once; a bundle that already says so only has its
    row put right, since the running agent already reads it.

    Only the runtime the room has READ from the agent's files counts
    (`Agent.built_runtime_image`): an agent whose file has not been read yet
    waits for the next pass. Each agent is its own commit to the database, so
    one failure costs one agent and the pass tries it again next time. Never
    raises past a single agent."""
    out = {"turned_on": 0, "failed": 0}
    rows = (
        session.query(Agent)
        .filter(Agent.status == AgentStatus.READY, Agent.memory_on.is_(False), Agent.repo_full_name.isnot(None))
        .order_by(Agent.name)
        .all()
    )
    for agent in rows:
        if not takes_memory_by_default(agent, agent.built_runtime_image):
            continue
        name = agent.name
        try:
            commit_memory(github, agent.repo_full_name, on=True)
            agent.memory_on = True
            audit.record(
                session, action="agent.memory", target_kind="agent", target_id=name, agent_name=name,
                actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                summary=f"The room turned on memory in conversation for agent {name}",
                detail={"on": True, "previous": False, "by_default": True},
            )
            session.commit()
            out["turned_on"] += 1
        except ClientError as exc:
            session.rollback()
            out["failed"] += 1
            log.warning("could not turn memory on for agent %s (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"] += 1
            log.exception("could not turn memory on for agent %s", name)
    return out
