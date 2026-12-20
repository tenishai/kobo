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

An agent is moved only once its pod holds the identity token the block
names: the runtime fails every turn on a token file it cannot read. So the
pass first asks for the token in the agent's gojira.yaml (`token_mounts`, or
for a contract agent in the contract it sends the deploy platform again) and
has the deploy platform render it, leaves the bundle as it is, and comes back
(the worker's five-minute beat) to write the block when the Deployment mounts
the token. A deploy platform that does not know the key never mounts it, and
the agent stays on the gateway it has.

A room that names no such gateway does nothing here. Each agent is moved
once per address: which agents were moved, which were asked for their token,
and for which address, is kept as one settings value (`gateway.adopted`), so
the pass clones a repository only for an agent it still has something to
write to.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

import yaml

from kobo_api import admin_store, audit, delivery
from kobo_api.agent_env import GOJIRA_YAML
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import update_agent_yaml_gateway, wire_gateway_token
from kobo_api.config import Config
from kobo_api.kinds import is_contract, owns_repo
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

KEY = "gateway.adopted"


def everyone_moved(session, config: Config) -> bool:
    """Whether every ready agent the room writes reaches the room's gateway:
    each was moved by `adopt_gateway`, or was born on it and seen by a pass
    since. What the room waits for before it moves connected MCP servers off
    the gateway it had (`kobo_api.gateway_pair`). An agent on its team's own
    code is not counted: the room does not write its bundle."""
    url = config.agentgateway_url
    if not url:
        return False
    kept = admin_store.get_setting(session, KEY) or {}
    done = set(kept.get("agents") or []) if kept.get("url") == url else set()
    rows = (
        session.query(Agent)
        .filter(Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None))
        .all()
    )
    return all(agent.name in done for agent in rows if owns_repo(agent))


def ask_for_token(github: GitHubClient, repo: str) -> None:
    """Ask for the agent's gateway token in `repo`'s gojira.yaml and have the
    deploy platform render it. Pushes nothing when the file already asks, and
    asks the platform all the same (`delivery.push` does, for deploy files an
    earlier ask never reached). Raises ClientError when the repository has no
    gojira.yaml to ask in, or the push or the ask fails."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        path = workdir / GOJIRA_YAML
        try:
            data = yaml.safe_load(path.read_text()) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ClientError(f"{repo} has no gojira.yaml the room can read") from exc
        if not isinstance(data, dict):
            raise ClientError(f"{repo} has no gojira.yaml the room can read")
        if wire_gateway_token(data):
            path.write_text(yaml.safe_dump(data, sort_keys=False))
        delivery.push(github, workdir, "kobo: mount the agent's token for the room's gateway", restart=False)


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


def adopt_gateway(session, config: Config, github: GitHubClient, *, resend_contract=None) -> dict:
    """Move every ready agent the room writes onto the room's gateway, once.
    Each agent is its own commit to the database and nothing is raised past a
    single agent; one that failed is tried again on the next pass. `waiting`
    counts agents whose pod does not hold its gateway token yet: asked for on
    the first pass that finds it missing, then only looked at. A contract
    agent keeps no gojira.yaml to ask in: its token is asked for by sending
    its contract again (`resend_contract(agent)`, `steps.resend_contract`)."""
    out = {"moved": 0, "already": 0, "failed": 0, "waiting": 0}
    url = config.agentgateway_url
    if not url:
        return out
    kept = admin_store.get_setting(session, KEY) or {}
    same = kept.get("url") == url
    done = set(kept.get("agents") or []) if same else set()
    asked = set(kept.get("asked") or []) if same else set()

    def keep() -> None:
        admin_store.put_setting(
            session, KEY, {"url": url, "agents": sorted(done), "asked": sorted(asked - done)},
            actor="room", recorded=False,
        )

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
            # None is a room that cannot read deployments: it moves as it always did.
            if delivery.gateway_token_held(name) is False:
                if name not in asked:
                    if not is_contract(agent):
                        ask_for_token(github, agent.repo_full_name)
                    elif resend_contract is not None:
                        resend_contract(agent)
                    else:
                        raise ClientError(f"nothing to send {name}'s contract with")
                    asked.add(name)
                    keep()
                    session.commit()
                out["waiting"] += 1
                continue
            moved = commit_gateway(github, agent.repo_full_name, config)
            done.add(name)
            keep()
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
