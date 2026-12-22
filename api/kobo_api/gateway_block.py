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
  no longer names that gateway. A room that still names both keeps both, and
  an agent moved while it did is visited once more, on the first pass after
  the room stops naming that gateway, to have the block taken out then. The
  other way is not written: a room that names that gateway again gets its
  block back in a bundle only by composing the agent again.

An agent is moved only once its pod holds the identity token the block
names: the runtime fails every turn on a token file it cannot read. So the
pass first asks for the token in the agent's gojira.yaml (`token_mounts`, or
for a contract agent in the contract it sends the deploy platform again) and
has the deploy platform render it, leaves the bundle as it is, and comes back
(the worker's five-minute beat) to write the block when the Deployment mounts
the token. A deploy platform that does not know the key never mounts it, and
the agent stays on the gateway it has.

Two kinds of agent are not moved yet. One whose Deployment is scaled to
nothing is left alone, not asked and not waited for: it uses no tool, and the
pass picks it up when it runs again. One on a runtime older than
`GATEWAY_MIN_RUNTIME` is asked for its token and then waits: that runtime
reads past the gateway block, so the agent could not use the gateway and
must not count as moved.

A room that names no such gateway does nothing here. Each agent is moved
once per address: which agents were moved, which were asked for their token,
which no longer carry the block of the gateway before, and for which address,
is kept as one settings value (`gateway.adopted`), so the pass clones a
repository only for an agent it still has something to write to.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

import yaml

from kobo_api import admin_store, audit, delivery
from kobo_api.agent_env import GOJIRA_YAML
from kobo_api.agent_memory import _VERSION_RE, known_at_least
from kobo_api.clients import ClientError, GitHubClient
from kobo_api.composer import (
    runtime_version,
    update_agent_yaml_gateway,
    wire_gateway_token,
)
from kobo_api.config import Config
from kobo_api.kinds import is_contract, owns_repo
from kobo_api.models import Agent, AgentStatus
from kobo_api.repo_lock import repo_write_lock

log = logging.getLogger(__name__)

KEY = "gateway.adopted"
# The first runtime release that knows the gateway block.
GATEWAY_MIN_RUNTIME = (0, 16, 0)


def runtime_knows_gateway(runtime_image: str | None) -> bool:
    """False only for a runtime whose tag is a version older than
    `GATEWAY_MIN_RUNTIME`. A tag that is not a version (a build somebody made
    by hand, a digest) is let through: the room cannot tell what it carries,
    and a runtime that does not know the block reads past it."""
    tag = runtime_version(runtime_image or "")
    return not _VERSION_RE.match(tag) or known_at_least(runtime_image, GATEWAY_MIN_RUNTIME)


def everyone_moved(session, config: Config) -> bool:
    """Whether every ready agent the room writes reaches the room's gateway:
    each was moved by `adopt_gateway`, or was born on it and seen by a pass
    since. What the room waits for before it moves connected MCP servers off
    the gateway it had (`kobo_api.gateway_pair`). An agent on its team's own
    code is not counted: the room does not write its bundle. Nor is one the
    last pass found scaled to nothing, which uses no tool."""
    url = config.agentgateway_url
    if not url:
        return False
    kept = admin_store.get_setting(session, KEY) or {}
    same = kept.get("url") == url
    done = set(kept.get("agents") or []) if same else set()
    stopped = set(kept.get("stopped") or []) if same else set()
    rows = (
        session.query(Agent)
        .filter(Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None))
        .all()
    )
    return all(agent.name in done | stopped for agent in rows if owns_repo(agent))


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


def commit_gateway(github: GitHubClient, repo: str, config: Config,
                   message: str = "kobo: reach tools through the room's gateway") -> bool:
    """Write the room's gateway block into `repo`'s bundle and deliver it.
    False when the bundle already says so, which pushes nothing."""
    with repo_write_lock(repo), tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        github.clone(repo, workdir)
        if not update_agent_yaml_gateway(
            workdir / "bundle", agentgateway_url=config.agentgateway_url, keep_liminal=bool(config.liminal_url),
        ):
            return False
        delivery.push(github, workdir, message)
        return True


def adopt_gateway(session, config: Config, github: GitHubClient, *, resend_contract=None) -> dict:
    """Move every ready agent the room writes onto the room's gateway, once.
    Each agent is its own commit to the database and nothing is raised past a
    single agent; one that failed is tried again on the next pass. `waiting`
    counts agents whose pod does not hold its gateway token yet (asked for on
    the first pass that finds it missing, then only looked at) or whose
    runtime is too old to know the gateway; `stopped`, agents scaled to
    nothing, which are left alone. A contract
    agent keeps no gojira.yaml to ask in: its token is asked for by sending
    its contract again (`resend_contract(agent)`, `steps.resend_contract`).

    An agent moved while the room still named the gateway before keeps that
    gateway's block. Once the room names it no longer, the agent is visited
    one more time and the block is taken out (counted as `moved`); one scaled
    to nothing waits until it runs again."""
    out = {"moved": 0, "already": 0, "failed": 0, "waiting": 0, "stopped": 0}
    url = config.agentgateway_url
    if not url:
        return out
    kept = admin_store.get_setting(session, KEY) or {}
    same = kept.get("url") == url
    done = set(kept.get("agents") or []) if same else set()
    asked = set(kept.get("asked") or []) if same else set()
    was_stopped = set(kept.get("stopped") or []) if same else set()
    # Agents whose bundle is known not to carry the block of the gateway before.
    let_go = set(kept.get("let_go") or []) if same else set()
    stopped: set[str] = set()
    written = {"stopped": was_stopped}

    def keep(*, whole: bool = False) -> None:
        # Mid-pass the stopped list is not whole yet: an agent found stopped last
        # time and not reached yet this time stays on it until the pass ends.
        written["stopped"] = (stopped if whole else stopped | was_stopped) - done
        admin_store.put_setting(
            session, KEY,
            {"url": url, "agents": sorted(done), "asked": sorted(asked - done),
             "stopped": sorted(written["stopped"]), "let_go": sorted(let_go & done)},
            actor="room", recorded=False,
        )

    rows = (
        session.query(Agent)
        .filter(Agent.status == AgentStatus.READY, Agent.repo_full_name.isnot(None))
        .order_by(Agent.name)
        .all()
    )
    for agent in rows:
        if not owns_repo(agent):
            continue
        name = agent.name
        if name in done and (config.liminal_url or name in let_go):
            continue
        try:
            # None is a room that cannot read deployments: it moves as it always did.
            dep = delivery.agent_deployment(name)
            if name in done:
                # Moved while the room named the gateway before, which it has stopped naming.
                if delivery.scaled_to_nothing(dep):
                    continue
                changed = commit_gateway(github, agent.repo_full_name, config,
                                         "kobo: the room no longer names its first tool gateway")
                let_go.add(name)
                keep()
                if changed:
                    audit.record(
                        session, action="agent.gateway", target_kind="agent", target_id=name, agent_name=name,
                        actor=audit.ROOM_ACTOR, actor_kind=audit.ACTOR_ROOM, source=audit.SOURCE_ROOM,
                        summary=f"The room took the tool gateway it no longer names out of agent {name}'s bundle",
                        detail={"gateway": url},
                    )
                    out["moved"] += 1
                session.commit()
                continue
            if delivery.scaled_to_nothing(dep):
                stopped.add(name)
                out["stopped"] += 1
                continue
            if dep is not None and not delivery.holds_gateway_token(dep):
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
            if not runtime_knows_gateway(agent.built_runtime_image):
                out["waiting"] += 1
                continue
            moved = commit_gateway(github, agent.repo_full_name, config)
            done.add(name)
            if not config.liminal_url:
                let_go.add(name)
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
    if stopped - done != written["stopped"]:
        # Who is stopped is what `everyone_moved` reads, so it is kept even on a
        # pass that wrote nothing else.
        keep(whole=True)
        session.commit()
    return out
