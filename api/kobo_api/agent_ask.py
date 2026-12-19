"""An agent that can stop and ask a person a question.

The runtime has a tool for it, `ask.person`: the agent ends its turn with one
question and the person's answer is the next message of the conversation. In
Slack the asked person's reply in the thread reaches the agent without a
mention; in the room's chat the reply is marked as a question
(`asks` on `POST /api/agents/{name}/chat`). The runtime does all of that; the
room only names the tool in the agent's bundle (`composer.update_agent_yaml_ask`).

Nobody presses anything for it. The room writes the tool wherever it KNOWS
the runtime has it (`may_ask`): at birth, in the commit that moves an agent
onto such a runtime, and in the nightly pass for an agent that got there some
other way (`adopt_ask`).

Unlike the memory switches, which an older runtime ignores, a runtime older
than `ASK_MIN_RUNTIME` refuses to start on a bundle that names the tool's
group. So the check is the strict one (a version the room can read off the
runtime ref, never a bare digest or a hand-made tag), and a move onto any
other runtime takes the tool out in the same commit (`kobo_api.runtime`).
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from kobo_api import audit, delivery
from kobo_api.agent_memory import known_at_least
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import update_agent_yaml_ask
from kobo_api.kinds import writes_after_birth
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

# The first runtime release that knows the tool.
ASK_MIN_RUNTIME = (0, 15, 0)


def writes_bundle(agent) -> bool:
    """Whether the room writes `agent`'s bundle after birth: not for an agent
    that runs its team's own code, and not yet for one the deploy platform
    runs from a contract (`kobo_api.kinds.writes_after_birth`). A folder
    agent's files are a repository the room keeps (`kobo_api.room_repos`), so
    the room writes those like any other."""
    return writes_after_birth(agent)


def may_ask(agent, runtime_image: str | None) -> bool:
    """Whether the room writes the tool for `agent` once it runs on
    `runtime_image`: an agent whose bundle the room writes, on a runtime
    whose tag is a version at or past `ASK_MIN_RUNTIME`."""
    return writes_bundle(agent) and known_at_least(runtime_image, ASK_MIN_RUNTIME)


def commit_ask(github: GitHubClient, repo: str, *, on: bool) -> tuple[str, bool]:
    """Clone `repo`, write the tool into its bundle or take it out, commit
    and push. Returns the head and whether the running agent is restarting
    with it: false in a room that builds each change, and for a bundle that
    already says so, which pushes nothing. Raises `ClientError` on any
    GitHub, agent.yaml or delivery failure."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        update_agent_yaml_ask(workdir / "bundle", on=on)
        pushed = delivery.push(
            github, workdir,
            "kobo: it can stop and ask a person" if on else "kobo: it no longer stops to ask a person",
        )
        return github.local_head(workdir), pushed and delivery.configured()


def adopt_ask(session, github: GitHubClient) -> dict:
    """Write the tool for every ready agent that is already built on a
    runtime known to have it and does not carry it yet: one that got there
    before the room did this, or whose runtime line was changed by hand. The
    agent restarts with it once; a bundle that already names the tool only
    has its row put right.

    Like `agent_memory.adopt_memory`: only the runtime the room has READ from
    the agent's files counts (`Agent.built_runtime_image`), each agent is its
    own commit to the database, and nothing is raised past a single agent."""
    out = {"turned_on": 0, "failed": 0}
    rows = (
        session.query(Agent)
        .filter(Agent.status == AgentStatus.READY, Agent.asks_people.is_(False), Agent.repo_full_name.isnot(None))
        .order_by(Agent.name)
        .all()
    )
    for agent in rows:
        if not may_ask(agent, agent.built_runtime_image):
            continue
        name = agent.name
        try:
            commit_ask(github, agent.repo_full_name, on=True)
            agent.asks_people = True
            audit.record(
                session, action="agent.ask", target_kind="agent", target_id=name, agent_name=name,
                actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                summary=f"The room let agent {name} stop and ask a person a question",
                detail={"on": True, "by_default": True},
            )
            session.commit()
            out["turned_on"] += 1
        except ClientError as exc:
            session.rollback()
            out["failed"] += 1
            log.warning("could not let agent %s ask a person (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"] += 1
            log.exception("could not let agent %s ask a person", name)
    return out
