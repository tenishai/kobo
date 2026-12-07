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
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from kobo_api import delivery
from kobo_api.clients import GitHubClient
from kobo_api.composer import runtime_version, update_agent_yaml_memory
from kobo_api.kinds import is_connected
from kobo_api.repo_lock import repo_write_lock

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
