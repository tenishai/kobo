"""Moving agents that already exist onto the room's tool gateway.

A new agent is born with the gateway block its room names
(`composer._tools_block`). One born before the room named a gateway that
speaks plain MCP (`Config.agentgateway_url`) carries the block of the gateway
before it, or none, and would keep it for ever: nothing else rewrites that
part of a bundle. `adopt_gateway` is the pass that moves them, run with the
room's other nightly passes and at a worker's start.

What it changes in an agent's `tools` block, and nothing else:

- `gateway` becomes the room's: its address and where the agent reads its
  own identity token.
- `liminal`, the block of the gateway before it, is taken out when the room
  no longer names that gateway. A room that still names both keeps both.

A room that names no such gateway does nothing here. Each agent is moved
once per address: which agents were moved, and for which address, is kept as
one settings value (`gateway.adopted`), so the pass clones a repository only
for an agent it has not yet looked at.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from kobo_api import admin_store, audit, delivery
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import update_agent_yaml_gateway
from kobo_api.config import Config
from kobo_api.kinds import owns_repo
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

KEY = "gateway.adopted"


def commit_gateway(github: GitHubClient, repo: str, config: Config) -> bool:
    """Write the room's gateway block into `repo`'s bundle and deliver it.
    False when the bundle already says so, which pushes nothing."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        if not update_agent_yaml_gateway(
            workdir / "bundle", agentgateway_url=config.agentgateway_url, keep_liminal=bool(config.liminal_url),
        ):
            return False
        delivery.push(github, workdir, "kobo: reach tools through the room's gateway")
        return True


def adopt_gateway(session, config: Config, github: GitHubClient) -> dict:
    """Move every ready agent the room writes onto the room's gateway, once.
    Each agent is its own commit to the database and nothing is raised past a
    single agent; one that failed is tried again on the next pass."""
    out = {"moved": 0, "already": 0, "failed": 0}
    url = config.agentgateway_url
    if not url:
        return out
    kept = admin_store.get_setting(session, KEY) or {}
    done = set(kept.get("agents") or []) if kept.get("url") == url else set()
    rows = (
        session.query(Agent)
        .filter(Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None))
        .order_by(Agent.name)
        .all()
    )
    for agent in rows:
        if agent.name in done or not owns_repo(agent):
            continue
        name = agent.name
        try:
            moved = commit_gateway(github, agent.repo_full_name, config)
            done.add(name)
            admin_store.put_setting(session, KEY, {"url": url, "agents": sorted(done)}, actor="room", recorded=False)
            if moved:
                audit.record(
                    session, action="agent.gateway", target_kind="agent", target_id=name, agent_name=name,
                    actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                    summary=f"The room moved agent {name} onto its tool gateway",
                    detail={"gateway": url},
                )
            session.commit()
            out["moved" if moved else "already"] += 1
        except ClientError as exc:
            session.rollback()
            out["failed"] += 1
            log.warning("could not move agent %s onto the room's gateway (%s)", name, type(exc).__name__)
        except Exception:
            session.rollback()
            out["failed"] += 1
            log.exception("could not move agent %s onto the room's gateway", name)
    return out
