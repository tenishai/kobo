"""The two kinds of agent this room holds, and how a connected one runs.

A `composed` agent is one the room built: it owns the repo, writes the
bundle into it, and keeps editing it. A `connected` agent is a team's own
repo with the team's own code in it; the room deploys it, gives it an
identity and model access, and never pushes to its branches. Connecting
hands the repository's deploy files to the room and the deploy platform
(owner ruling 2026-11-16): what they change there is a pull request they
merge themselves.

The marker lives on the agent row (`Agent.kind`) rather than being
inferred from anything else on it, because four separate readers consult
it -- the pipeline selector, the destroy ledger, both read routes, and
the UI's tab model -- and every one of them has to agree. It is compared
against the constants below, never truth-tested, so a future kind gets
the composed behaviour until it asks for its own (the `archetype`
precedent in `kobo_api.composer`).

`run_mode` is recorded only for connected agents, since only they can
bring something that does not serve HTTP. It is the deploy platform's
workload class in disguise: `http` is the ordinary probed class, and
`headless` asks for one with no network probes at all, which a room only
offers once its deploy platform names the class (`Config.
connected_headless_class`; empty means the run mode is off).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, typing only
    from kobo_api.models import Agent

KIND_COMPOSED = "composed"
KIND_CONNECTED = "connected"
# A `directory` agent (issue #207, ergon's laptop and team tiers) is one the
# room composed into a folder under `Config.directory_root` for a running set
# of local daedalus processes to load. No repository, no cluster, no image:
# the folder is the artifact, and destroy removes the folder.
KIND_DIRECTORY = "directory"
# A `contract` agent (issue #655, the trial without GitHub) is one the room
# composed and handed to the deploy platform as a contract: the bundle is
# published to the bundle registry and the platform runs the room's runtime
# on it, in the agent's own namespace. No repository: the platform's app row
# is the record, and destroy deletes that app.
KIND_CONTRACT = "contract"

RUN_MODE_HTTP = "http"
RUN_MODE_HEADLESS = "headless"


def kind_for_backend(delivery_backend: str) -> str:
    """The kind a room's `delivery_backend` gives an agent it makes."""
    return {"directory": KIND_DIRECTORY, "gojira": KIND_CONTRACT}.get(delivery_backend, KIND_COMPOSED)


def is_directory(agent: Agent) -> bool:
    """A directory-delivered agent (issue #207): composed into a folder, never
    deployed. Compared, never truth-tested, like `is_connected`."""
    return agent.kind == KIND_DIRECTORY


def is_contract(agent: Agent) -> bool:
    """An agent the deploy platform runs from a contract (issue #655): the
    room composed it, published the bundle and sent the platform its
    settings. Deployed and addressable like a composed agent, with no
    repository behind it."""
    return agent.kind == KIND_CONTRACT


def writes_after_birth(agent: Agent) -> bool:
    """Whether the room rewrites this agent's bundle after birth. Not for
    one that runs its team's code, and not yet for one delivered as a
    contract: the room has no repository to write into, and republishing the
    bundle from the row is the next step. A folder agent's files are a
    repository the room keeps (`kobo_api.room_repos`), so it is written like
    one on a git host."""
    return agent.kind not in (KIND_CONNECTED, KIND_CONTRACT)


def owns_repo(agent: Agent) -> bool:
    """Whether the room wrote and keeps a repository for this agent: a
    composed agent's on the git host, and a folder agent's in the room itself
    (`kobo_api.room_repos`). A connected agent's repository is the team's, so
    writes that assume a room-owned repo (the avatar commit, knowledge saves,
    the allow list, the room's notes) ask this, not `is_connected`."""
    return agent.kind in (KIND_COMPOSED, KIND_DIRECTORY)


def is_connected(agent: Agent) -> bool:
    """Whether this agent's repo belongs to its team rather than the room.

    The one question every reader actually asks, named once so none of
    them spells the comparison itself and none of them ever reaches for
    the falsiness of the column instead of its value.
    """
    return agent.kind == KIND_CONNECTED
