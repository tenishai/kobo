"""Agent destruction: the resumable teardown ledger, the mirror of
`kobo_api.provisioner`.

Destruction is a step ledger, not a transaction (the 2026-08-17
agent-destruction and destruction-completeness designs and the 2026-08-18
colleagues-switchboard design): six
ordered steps, each tolerant of "already gone" (a repeat delete, or a
resume after a prior attempt got partway), writing rows into the SAME
`agent_steps` table provisioning uses (named per `DESTROY_STEPS`) so the
UI's existing checklist machinery reads them for free. Any step failure
marks the run failed at that step with a plain reason (never an em dash —
these land in `AgentStep.error`/`Agent.error`, both user-facing); a later
`run_destroy` call resumes from the first incomplete step, skipping
whatever is already DONE.

Order is load-bearing, same as `provisioner.PIPELINE`: platform teardown
kills the running workload first (the agent visibly stops existing);
model access (`destroy-access`) comes right after, taking back the GSA's
group membership and the GSA itself while the row is still fully
addressable; Slack, the repo, and the directory listing are paper; the
agent's own row goes last (`destroy-forget`) so a failed run always leaves
a resumable record — the row never disappears until every step before it
is each done or proven already-gone. `destroy-directory` (colleagues
switchboard plan, Task 2) completes with a note only when no switchboard
is configured (nothing to retire); a retire that did not land FAILS the
step (issue #291), so an agent the switchboard still lists stays in the
room as destroy_failed until Destroy again lands it.

Unlike provisioning, `destroy-forget`'s job (deleting the agent's step rows
and the agent row itself) is terminal in the most literal sense: once it
succeeds there is no row left for anything to update. `_run_destroy_body`'s
loop special-cases this — see its comment at the `destroy-forget` branch.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import or_
from sqlalchemy.orm import Session, sessionmaker

from kobo_api import room_repos
from kobo_api.clients import ClientError, cabal_enabled
from kobo_api.cloud_identity import runs_direct
from kobo_api.config import Config
from kobo_api.directory import retire_directory
from kobo_api.kinds import KIND_COMPOSED, is_connected, is_contract, is_directory
from kobo_api.model_providers import gateway_on, revoke_models_key
from kobo_api.models import (
    A2AInvite,
    Agent,
    AgentLearning,
    AgentStatus,
    AgentStep,
    AgentSystemTask,
    AgentUserGrant,
    RepoAccess,
    SlackRelayApp,
    StepStatus,
    ThreadParticipant,
)
from kobo_api.pairs import sync_dispatch_pairs_best_effort
from kobo_api.provisioner import _get_or_create_step, _Heartbeat
from kobo_api.room_credentials import SLACK_NOT_SET_UP, slack_client
from kobo_api.steps import ask_running_set, refresh_colleague_rosters

if TYPE_CHECKING:
    from kobo_api.clients import Clients

log = logging.getLogger(__name__)

# Order is load-bearing (see module docstring). Named distinctly from
# provisioner.PIPELINE's step names ("repo", "onboard", ...) so the two
# ledgers can never collide inside the same agent_steps table.
#
# "destroy-access" sits right after "destroy-platform": platform teardown
# stops the workload first, then the GSA it ran as is torn back down while
# the agent's row is still fully addressable. It runs before "destroy-slack"
# rather than at the very end, mirroring provisioning's own ordering
# (AccessStep runs early there too) and keeping the GCP identity cleanup
# next to the platform step it is the mirror image of.
# "destroy-directory" (colleagues switchboard plan, Task 2) sits right
# before "destroy-forget": every other step above still addresses a fully
# live agent row, and delisting is cheap/idempotent (CabalClient.absorb
# already tolerates "already delisted"), so there's no reason to rush it
# earlier — but it must run before destroy-forget deletes the row this
# step still reads (agent.name).
# "destroy-secrets" (secrets and environment design, 2026-09-22) runs
# FIRST, before the platform teardown, and that order is the point of it.
# Removing an ExternalSecret is a write into the agent's own Kubernetes
# namespace, and "destroy-platform" is the step that deletes that
# namespace: run after it, every removal would be aimed at a namespace
# that is no longer there. Going first also means the credentials are the
# first thing to stop existing, which is the right order for a teardown
# whose whole point is that a destroyed agent leaves no live secret
# behind. The cost is one moment where a still-running pod has lost its
# Secrets; it is already being destroyed, and a pod that cannot read a
# credential it is about to lose is not a regression.
#
# It closes the gap the secrets platform integration documented in so many
# words -- secrets written through the platform were not removed when the
# agent was destroyed -- which left a live credential at a path nobody was
# watching.
DESTROY_STEPS = (
    "destroy-secrets",
    "destroy-platform",
    "destroy-access",
    "destroy-slack",
    "destroy-repo",
    "destroy-directory",
    "destroy-forget",
)

# The UI checklist vocabulary for destroy steps (mirrors provisioner.
# STEP_LABELS) — kept here, next to DESTROY_STEPS, rather than in main.py,
# so the two can never drift apart.
# The directory backend's teardown (issue #207): the folder, the listing,
# the row. Never a namespace, a repository or a cloud identity: this kind
# has none, and a stage that asked anyway would be a stage that could
# delete something that was never the room's.
DIRECTORY_DESTROY_STEPS = (
    "destroy-files",
    "destroy-directory",
    "destroy-forget",
)


# The contract backend's teardown (issue #655): the stored secrets, the
# platform's app (which takes the namespace and the identity the platform
# made with it), the Slack app if one was wired, the directory listing, the
# row. No repository to archive and no access of the room's own to revoke.
CONTRACT_DESTROY_STEPS = (
    "destroy-secrets",
    "destroy-platform",
    "destroy-slack",
    "destroy-directory",
    "destroy-forget",
)


def destroy_steps_for(agent: Agent) -> tuple[str, ...]:
    """The stage list this agent's kind runs, chosen in one place."""
    if is_directory(agent):
        return DIRECTORY_DESTROY_STEPS
    if is_contract(agent):
        return CONTRACT_DESTROY_STEPS
    return DESTROY_STEPS


DESTROY_STEP_LABELS: dict[str, str] = {
    "destroy-files": "Agent folder",
    "destroy-platform": "Deployment teardown",
    "destroy-secrets": "Stored secrets",
    "destroy-access": "Model access",
    "destroy-slack": "Slack app",
    "destroy-repo": "Repository archive",
    "destroy-directory": "Directory listing",
    "destroy-forget": "Room record",
}

# Every purpose the room writes under `apps/<agent>/`: the colleague pass,
# the pasted Slack tokens, and whatever an owner added in the Secrets and
# environment panel. Each one has a Kubernetes Secret named after it
# (`<agent>-cabal`, `<agent>-slack`, `<agent>-env`), which is what
# `secrets_from` in the agent's gojira.yaml names and what the destroy
# step below takes away with the path.
SECRET_PURPOSES = ("cabal", "slack", "env", "models")


# How much older than the agent's row its namespace may be and still count as
# the one the deploy platform made for it. The row's clock (the room's pod)
# and the namespace's (the cluster's API server) are different clocks.
NAMESPACE_CLOCK_SKEW = timedelta(minutes=2)


@dataclass
class DestroyCtx:
    agent: Agent
    session: Session
    config: Config
    clients: Clients
    # Who asked for this destruction: the verified caller on the DELETE
    # that started it, threaded down from the route (secrets and
    # environment design, 2026-09-22). Only "destroy-secrets" reads it, and
    # it reads it because the secrets platform records every removal
    # against a person and the person who pressed destroy IS that person.
    # None for a resume with no request behind it, or a room with no
    # identity perimeter, where the agent's own creator stands in.
    acting_email: str | None = None


def _require_own_namespace(ctx: DestroyCtx) -> None:
    """Raise unless the namespace named after this agent is absent or no
    older than the agent itself (issue #193).

    An agent's name is its namespace, and the deploy platform adopts a
    namespace that is already there, labelling it as its own. So neither
    gojira's labels nor anything kobo records can say whose a namespace is;
    its creation time can. The pipeline runs after the row is written, so a
    namespace made for this agent is younger than the row. One that is
    older belonged to something else first (a platform service, another
    team), and deleting it, or the secrets and identity stored under the
    same name, would destroy what the room never owned. Create and connect
    now refuse a name whose namespace exists; this guards agents made
    before that. It does not catch a namespace someone made in the minutes
    between the create check and the row (`NAMESPACE_CLOCK_SKEW`).

    Runs at the start of destroy-secrets (whatever the secrets platform's
    state), before the platform teardown, and before destroy-access. The GSA
    `agent-<name>` is the room's naming, but an agent whose onboard failed
    never had one made for it, and the same id can belong to an earlier
    install of the room in that project or to a connected repository that
    already deploys as `agent-<name>`. A refusal raises `RuntimeError`; a
    cluster the room cannot ask raises `ClientError`: unknown is not safe.
    """
    agent = ctx.agent
    # `Clients.real` always wires kubectl; only a test's wiring leaves it out.
    if ctx.clients.kubectl is None:
        return
    created = ctx.clients.kubectl.namespace_created_at(agent.name)
    if created is None:
        return
    born = agent.created_at
    if born.tzinfo is not None:
        born = born.astimezone(UTC).replace(tzinfo=None)
    if created < born - NAMESPACE_CLOCK_SKEW:
        raise RuntimeError(
            f"the namespace {agent.name} is older than this agent, so the room "
            "did not make it. Nothing was deleted; an operator needs to check "
            "whose it is"
        )


def _namespace_refusal(ctx: DestroyCtx) -> str | None:
    """destroy-secrets' reading of `_require_own_namespace`: None when the
    namespace is the agent's (or absent), else the failure to record. The
    reason is logged; the failure label is what lands on the step."""
    try:
        _require_own_namespace(ctx)
    except ClientError as exc:
        # Before RuntimeError: ClientError is one, and an unreachable cluster
        # is not a namespace that belongs to someone else.
        log.warning(
            "destroy-secrets: could not check the namespace of agent %s (%s)",
            ctx.agent.name,
            type(exc).__name__,
        )
        return "stored secrets (could not check the namespace)"
    except RuntimeError as exc:
        log.warning("destroy-secrets: agent %s: %s", ctx.agent.name, exc)
        return "stored secrets (namespace not ours)"
    return None


def _destroy_platform(ctx: DestroyCtx) -> str:
    """No `gojira_app_id` recorded means this agent never got that far —
    nothing to tear down. Otherwise `GojiraClient.delete_app` already
    collapses "the platform never heard of this app id" (a 404) into
    `{"already_gone": True}` (kobo_api.clients); anything else is the
    platform's own 202 teardown summary, JSON-dumped for the record.

    Final-review Finding B: `identity.failures` in that summary is
    gojira's own best-effort report of partial GCP teardown it could not
    finish (a leaked GSA, binding, or AR image) - unretryable once
    gojira's rows are gone, since there's no app id left to re-delete.
    The step still succeeds either way (best-effort is gojira's own
    contract, not this step's to enforce), but a non-empty list is logged
    as a warning here so it's visible in the room's logs rather than only
    reachable by parsing this step's JSON-dumped detail.
    """
    agent = ctx.agent
    if agent.gojira_app_id is None:
        return "no deployment to tear down"

    _require_own_namespace(ctx)
    result = ctx.clients.gojira.delete_app(agent.gojira_app_id)
    if result.get("already_gone"):
        return "already gone"

    failures = result.get("identity", {}).get("failures")
    if failures:
        log.warning(
            "destroy-platform: agent %s left %d GCP identity teardown "
            "failure(s) behind: %s",
            agent.name,
            len(failures),
            "; ".join(failures),
        )
    return json.dumps(result)


def _destroy_secrets(ctx: DestroyCtx) -> str:
    """Remove everything this agent's secrets are held in on the secrets
    platform: for each purpose, the cluster object that delivers it and
    then the path that holds it (secrets and environment design,
    2026-09-22).

    Three purposes, because the room writes three: `cabal` (the colleague
    pass), `slack` (the tokens an owner pasted) and `env` (whatever they
    added in the panel). Then, once all three are gone, the agent's
    identity on the platform (`SeroClient.offboard`): its store, service
    account, role and policy. Named as a fixed list rather than discovered,
    for the reason `destroy-access` gives about the GSA: nothing on the
    agent's row records which of them were ever written, and asking about
    a path that was never there costs one call and answers cleanly.

    Order is load-bearing WITHIN each purpose. The ExternalSecret goes
    first: deleting the path underneath a live one leaves the cluster
    reconciling a path that is gone on purpose, an error in the operator's
    log every interval, and the Kubernetes Secret it owns still sitting
    there. Deleting the object first takes that Secret with it, which is
    the whole point of the step.

    All three are ATTEMPTED whichever ones fail, the same way
    `_destroy_platform` reads gojira's whole failure list rather than
    stopping at the first: a lane that refuses one path is no reason to
    leave the other two live. What failed is collected and raised at the
    end, naming what DID go, so the ledger's error says how far the run
    got and a resume does not have to guess.

    ANY exception counts, not only `ClientError`. A connection reset
    reaching this loop as something else entirely would otherwise abort
    the two purposes after it, which is the failure mode this collection
    exists to prevent -- and "the lane raised something unexpected" is
    exactly when leaving a credential behind matters most.

    Idempotent end to end, by the lane's own contract: an object already
    gone and a path already gone are both successes, so a retried destroy
    does not fail on work a prior attempt finished.

    Two ways this completes with a note rather than doing anything. A room
    with no secrets platform configured never wrote through it, so there
    is nothing there to remove and nothing to say beyond that. An agent
    with nobody on record has no person for the platform to record the
    removal against; the room would rather leave the paths and say so than
    delete credentials under no one's name, and an operator can remove
    them with their own identity. Neither is a failure, for the reason
    `destroy-directory` gives: holding an otherwise-clean destroy hostage
    to something an operator cannot fix mid-run leaves a fully
    teardown-able agent stuck.

    Before any of that, the namespace check (issue #193, `_namespace_refusal`)
    runs in every case. A namespace older than the agent, or a cluster the
    room cannot ask, keeps the stored secrets, still revokes the pass, and
    fails the step, so the ledger stops here for an operator to look.
    """
    agent = ctx.agent
    sero = ctx.clients.sero
    removed: list[str] = []
    failures: list[str] = []
    note: str | None = None

    # Checked first, whatever the branches below find (issue #193): a refusal
    # keeps the stored secrets, still revokes the room's own pass, and fails
    # the step, so no later stage deletes anything under this name.
    refusal = _namespace_refusal(ctx)
    if refusal is not None:
        failures.append(refusal)

    # The operator who pressed destroy, and only then the agent's creator.
    # The platform records this name against the removal, so the person who
    # actually asked for it is the honest answer; `created_by` is the
    # fallback for a resume with no request behind it (the ledger retries
    # itself) and for a room with no identity perimeter.
    acting_email = (ctx.acting_email or agent.created_by or "").strip()
    if sero is None:
        note = "no secrets service configured; nothing was stored through one"
    elif not acting_email:
        note = (
            "no person on record to remove these on behalf of; the stored "
            "secrets stay until an operator removes them"
        )
    elif refusal is None:
        removed, failures = _remove_stored_secrets(ctx, sero, acting_email)

    # The colleague pass, whatever the secrets platform's state: it is the
    # one credential a destroy could not take back (destroy-orphans audit,
    # 2026-09-21), and a destroyed agent's pass still cleared the
    # switchboard. The switchboard now refuses every token the subject was
    # issued before now, and this is where the room asks for that. Strict,
    # like every purpose above: a pass left live is a credential left live.
    if cabal_enabled(ctx.config) and ctx.clients.cabal is not None:
        try:
            ctx.clients.cabal.revoke_colleague(agent.name)
        except Exception as exc:  # noqa: BLE001 - same collection rule as the purposes
            log.warning(
                "destroy-secrets: could not revoke the passes of agent %s (%s)",
                agent.name,
                type(exc).__name__,
            )
            failures.append("passes")
        else:
            removed.append("passes")

    if failures:
        # Raised, not noted: unlike the directory listing, a secret left
        # behind is a live credential, and a step that reported success
        # over one would be the exact gap this step exists to close. The
        # message says what DID go so a resume reads as progress rather
        # than as a run starting over.
        raise RuntimeError(
            f"could not remove {', '.join(failures)}"
            + (f" (removed: {', '.join(removed)})" if removed else "")
        )
    if note is not None and not removed:
        return note
    if note is not None:
        return f"{note}; removed: {', '.join(removed)}"
    return f"removed: {', '.join(removed)}"


def _remove_stored_secrets(ctx: DestroyCtx, sero, acting_email: str) -> tuple[list[str], list[str]]:
    """The secrets-platform half of `_destroy_secrets`: the three purposes,
    then the identity. Returns what went and what did not."""
    agent = ctx.agent
    removed: list[str] = []
    failures: list[str] = []
    for purpose in SECRET_PURPOSES:
        path = f"apps/{agent.name}/{purpose}"
        try:
            sero.unsync(acting_email, agent.name, agent.name, f"{agent.name}-{purpose}")
            sero.delete_secret(acting_email, path)
        except Exception as exc:  # noqa: BLE001 - one purpose failing is not three
            # The exception's CLASS and nothing else, the same rule the
            # secrets routes hold: the platform's own sentence can quote
            # the request it refused, and a destroy step's error string
            # lands on `AgentStep.error`, which any viewer of the agent
            # can read.
            log.warning(
                "destroy-secrets: could not remove %s for agent %s (%s)",
                purpose,
                agent.name,
                type(exc).__name__,
            )
            failures.append(purpose)
            continue
        removed.append(purpose)

    if not failures:
        # The identity last, and only once every object that read through
        # it is gone: the platform refuses to take a store down while an
        # ExternalSecret still points at it (the right refusal; the
        # alternative is a dangling object made on purpose), so the three
        # purposes above are what make this call answerable. What goes:
        # the ClusterSecretStore, the service account, the JWT role and
        # the read-only policy the platform made when this room's first
        # sync onboarded the agent -- the four objects a destroy used to
        # leave behind (registered 2026-09-24, closed here).
        try:
            sero.offboard(acting_email, agent.name, agent.name)
        except Exception as exc:  # noqa: BLE001 - same collection rule as the purposes above
            log.warning(
                "destroy-secrets: could not remove the identity of agent %s (%s)",
                agent.name,
                type(exc).__name__,
            )
            failures.append("identity")
        else:
            removed.append("identity")
    return removed, failures


def _destroy_access(ctx: DestroyCtx) -> str:
    """Tear back down what `AccessStep` (kobo_api.steps) granted: the
    agent's GSA's model-group membership, then the GSA itself.

    Unlike the other destroy steps, there is no `agent.<field>` recorded to
    tell "never provisioned" apart from "provisioned, now gone" - `AccessStep`
    doesn't stamp anything back onto `Agent` the way `gojira_app_id`/
    `slack_app_id`/`repo_full_name` do. So this step always runs, and relies
    entirely on `remove_from_group`/`delete_gsa`'s own idempotent
    already-gone signals (both `False`) to cover an agent that never made it
    past this point in provisioning, or a resume after a prior teardown
    attempt already took one or both away.

    The email is derived via `CloudClient.gsa_email_for`, never recomposed
    by hand here - the exact same `f"agent-{agent.name}"` id `AccessStep`
    passed to `ensure_gsa`, run back through the identical `gsa_email` +
    project composition (`gsa_email_for` delegates to it on both the real
    `GcloudClient` and `FakeCloud`), so the two sides cannot drift apart.

    Membership is removed BEFORE the GSA is deleted: once the GSA itself is
    gone, its membership becomes a ghost entry no longer reachable by email,
    unremovable by this step (or anything else) afterward.
    """
    _require_own_namespace(ctx)
    agent = ctx.agent
    config = ctx.config
    cloud = ctx.clients.cloud

    email = cloud.gsa_email_for(f"agent-{agent.name}")
    direct = runs_direct(agent)
    replicated = bool(config.memory_replica_bucket) and not is_connected(agent)
    # What the grants were made to: the account, or, for an agent whose pod
    # never ran as it (bab issue 93), its Kubernetes identity. Asked for only
    # when there is something to take back from it.
    runs_as = email
    if direct and (replicated or not gateway_on(config)):
        runs_as = cloud.workload_principal(agent.name, f"agent-{agent.name}")
    if direct:
        removed = False if gateway_on(config) else cloud.revoke_model_access(runs_as, config.vertex_project)
        what = "model access"
        # Before the account goes, for the reason below: a deleted account's
        # membership is a ghost nothing can remove by email.
        if config.agents_group:
            cloud.remove_from_group(email, config.agents_group)
    elif config.model_group:
        removed = cloud.remove_from_group(email, config.model_group)
        what = "membership"
    else:
        removed = cloud.revoke_model_access(email, config.vertex_project)
        what = "model access"
    # The agent's gateway key (kobo#390): revoked by its alias, so the room
    # never has to hold the key to take it back. False when the gateway held
    # none (an agent born before the gateway, or a resume); a gateway that
    # does not answer fails the step, which a resume retries, since a key
    # left live is exactly what this step exists to prevent.
    revoked = revoke_models_key(ctx.clients, agent.name) if gateway_on(config) else False
    # The replica bucket's two bindings, taken back BEFORE the identity goes:
    # a deleted account's bindings linger in the bucket policy as
    # `deleted:serviceAccount:...?uid=` members nothing by email can match
    # later (two left behind by johnny-bravo's first lives, 2026-11-06).
    bucket = (
        cloud.revoke_bucket_prefix_write(runs_as, config.memory_replica_bucket, f"{agent.name}/")
        if replicated else False
    )
    gone = cloud.delete_gsa(email)
    return (f"{what} removed: {removed}, gateway key revoked: {revoked}, "
            f"replica bucket bindings removed: {bucket}, gsa deleted: {gone}")


def _destroy_slack(ctx: DestroyCtx) -> str:
    """No `slack_app_id` recorded means Slack was never set up for this
    agent. Otherwise, provenance decides who is allowed to delete it
    (`agent.slack_app_self_service`, Task 1): a self-service app was
    created directly by its user at Slack's own app site, never by kobo's
    own retired config-token flow — this room has no token for it and no
    business deleting it. That case never calls `delete_app` at all; the
    step simply completes with a fixed provenance note, returned exactly
    like every other step's detail string so it reaches the ledger's logs
    the same way (`_run_destroy_body`'s own `log.info` of this return
    value — nothing logged here).

    Otherwise (a legacy, room-created app) this is byte-identical to
    before: `SlackClient.delete_app` already collapses Slack's own "app
    not found"/"invalid app id" errors into a plain `False` — the
    already-gone signal — never raising for them (kobo_api.clients);
    `True` means Slack genuinely deleted it just now.
    """
    agent = ctx.agent
    # A room-made app's relay row (issue #371) goes whatever else happens
    # here: once the agent is gone the relay must answer 404 for its id, and
    # a create that failed before Slack answered left a row with no app.
    ctx.session.query(SlackRelayApp).filter_by(agent_name=agent.name).delete()
    if agent.slack_app_id is None:
        return "no slack app to remove"

    if agent.slack_app_self_service:
        return "The Slack app belongs to its creator. Remove it in Slack."

    slack = slack_client(ctx.clients)
    if slack is None:
        raise ClientError(SLACK_NOT_SET_UP)
    deleted = slack.delete_app(agent.slack_app_id)
    if deleted:
        return "slack app deleted"
    return "already gone"


def _is_repo_not_found(exc: ClientError) -> bool:
    """Whether `exc` is `GhCLI.rename_repo`/`archive_repo`'s own 404 rewrap
    (kobo_api.clients: both raise `ClientError(f"repo not found: {repo}")`
    on a real 404) — matched on that stable message prefix rather than
    reaching into `.stderr`, since the rewrap constructs a fresh
    `ClientError` carrying no `.stderr` of its own.
    """
    return str(exc).startswith("repo not found: ")


def _is_already_archived(exc: ClientError) -> bool:
    """Whether `exc` is GitHub's real "you tried to archive an
    already-archived repo" answer: a 403 whose body reads "Repository was
    archived so is read-only." (trailing period, confirmed live).

    Detected as a case-insensitive "archived" substring on a 403-class
    message (the `"(HTTP 403)"` marker `gh` appends, same stable-marker
    idiom as `kobo_api.clients._gh_returned_404`'s own `"(HTTP 404)"`
    check) — deliberately never exact-string equality, so GitHub rewording
    its own message text (or a test fixture spelling it slightly
    differently) still matches. `GhCLI.archive_repo` itself does not
    special-case this shape (see its docstring) — recognizing it is this
    step's own job.
    """
    message = str(exc)
    return "(HTTP 403)" in message and "archived" in message.lower()


def _destroy_repo(ctx: DestroyCtx) -> str:
    """Rename the agent's repo to `archived-agent-<name>-<row_id>`, then
    archive it under that name — both idempotent against a resume from any
    point in a prior partial attempt.

    No `repo_full_name` recorded means this agent never got a repo created
    — nothing to archive.

    `gh` renders a permission-denied PATCH as a literal 404, byte-identical
    to a missing repo (grounded live, review carry-forward) — so a bare 404
    on the rename is never trusted as "already gone" on its own. It's
    corroborated against the archive target name: if that name exists, a
    prior attempt already renamed the repo away and this step proceeds
    straight to archiving it; if NEITHER name exists, this is a genuine
    failure (a real permission problem, or the repo is simply gone) and the
    step fails with a plain reason rather than guessing success.

    The archive call tolerates the one already-gone shape that's actually
    its own to recognize: a 403 because the repo is already archived (see
    `_is_already_archived`) — any other archive failure (including a 404,
    which would be a genuinely unexpected state right after a successful
    rename or a corroborated existence check) propagates as a real failure.

    A connected agent's repository is its team's, and the room has never
    written a line to it (connected-agents design 2026-09-21) — so this
    step does nothing at all there. Unlike destroy-slack, which no-ops on
    its own recorded-field check, this one would NOT neutralise itself:
    `repo_full_name` is set for a connected agent too, and the rename below
    would take somebody else's repository away from them.

    The check here asks for an EXPLICIT `composed`, rather than asking
    `is_connected` the way every other reader of the kind does. Those
    readers fail open to composed, which is the harmless direction for
    them; here it is the destructive one. So a kind this code does not
    recognise — a future one, a bad write, a half-applied migration —
    leaves the repository alone rather than archiving it on a guess. The
    room can always archive a repository later; it cannot give one back.
    """
    agent = ctx.agent
    github = ctx.clients.github

    if agent.kind != KIND_COMPOSED:
        return "the repository belongs to its team and is left as it is"

    if agent.repo_full_name is None:
        return "no repo to archive"

    owner = agent.repo_full_name.rsplit("/", 1)[0]
    target_name = f"archived-agent-{agent.name}-{agent.id}"
    target_repo = f"{owner}/{target_name}"

    try:
        github.rename_repo(agent.repo_full_name, target_name)
    except ClientError as exc:
        if not _is_repo_not_found(exc):
            raise
        if not github.repo_exists(target_repo):
            raise RuntimeError(
                "Could not find the repo under its old or archived name. "
                "Check the room's repo access."
            ) from exc
        # Corroborated: a prior attempt already renamed it away.

    try:
        github.archive_repo(target_repo)
    except ClientError as exc:
        if not _is_already_archived(exc):
            raise
        # Already archived by a prior attempt.

    return f"archived as {target_repo}"


# The error the directory step fails with when the retire call did not land
# (issue #291, which hardened #274's note into a failure): the agent lands in
# destroy_failed with this sentence on the step and on the agent, and Destroy
# again runs the step once more. Entries left by destroys before this change
# are still the directory sweep's job (Admin > Services > Sweep directory).
DIRECTORY_RETIRE_MISSED_ERROR = (
    "The switchboard still lists this agent. Destroy again asks it to drop the "
    "entry once more."
)


def _destroy_directory(ctx: DestroyCtx) -> str:
    """Delist the agent from the switchboard's directory
    (`kobo_api.directory.retire_directory`, absorb, 404-tolerant).

    Modeled on `_destroy_slack`'s shape: there's no `agent.<field>`
    recorded to tell "never registered" apart from "registered, now gone"
    (directory membership, like `destroy-access`'s GSA group membership,
    isn't something kobo's own row tracks), so this always attempts the
    retire when the switchboard is configured. A retire that did not land
    (refused, or the switchboard unreachable) FAILS the step with
    `DIRECTORY_RETIRE_MISSED_ERROR` (issue #291): a destroyed agent the
    switchboard still lists keeps showing up to every other agent, which
    is worse than a destroy that stops and says so. The agent lands in
    destroy_failed and Destroy again runs this step once more; absorb is
    idempotent, so a retry after a late success is harmless. The one
    done-with-note case left is an unconfigured switchboard: nothing was
    ever registered, so there is nothing to retire. Entries left behind
    by destroys that ran before this change are the directory sweep's job
    (`kobo_api.directory.sweep_directory`, Admin > Services, issue #274).

    A connected agent is asked about like any other since 2026-11-15: one
    whose code answers is listed (`kobo_api.directory.keep_connected`), so
    "nothing to retire" is no longer knowable from the row. One that was
    never listed costs a call the switchboard answers 404, which absorb
    tolerates.
    """
    if not cabal_enabled(ctx.config):
        return "The directory entry stays until the switchboard returns."

    try:
        # Broad on purpose ("unreachable" covers more than ClientError: a
        # raw connection failure never reaches CabalClient's own
        # CabalError, which only ever wraps a response that DID come back).
        retire_directory(ctx.clients.cabal, ctx.agent)
    except Exception as exc:
        log.warning(
            "destroy-directory: the switchboard did not drop agent %s",
            ctx.agent.name,
            exc_info=True,
        )
        # The fixed sentence, never the switchboard's own text: this lands
        # on `AgentStep.error`/`Agent.error`, which any viewer can read.
        raise RuntimeError(DIRECTORY_RETIRE_MISSED_ERROR) from exc

    return "removed from the directory"


def _destroy_forget(ctx: DestroyCtx) -> str:
    """Delete every one of this agent's step rows (including this very
    step's own, already committed as RUNNING by the caller), every row
    keyed by its name, and the agent row itself, all in one transaction.
    Terminal: nothing survives this call to mark DONE afterward. See
    `_run_destroy_body`'s `destroy-forget` special case.

    Then, once the deletion is committed, the three places that learned the
    agent existed learn it is gone: the switchboard's dispatch pairs, the
    colleague rosters of every agent that could see it, and the permission
    service's topology. All three are best-effort (the row is already gone;
    a hiccup here must not undo that), but none is silent any more (issue
    #291): the detail this step returns names each one that did not land,
    and `_run_destroy_body` logs it as the step's note. The next trigger of
    each (any pair change, roster refresh or topology push) carries the same
    facts, so a miss heals itself; the note is there so the operator can
    see the gap instead of hearing about it from another agent.
    """
    session = ctx.session
    agent = ctx.agent
    # Captured before the delete: the roster refresh below asks "who could
    # see this agent" by name and group, and the ORM row is gone by then.
    departing_name = agent.name
    departing_group_name = agent.group_name
    # Colleague invites are rows this step owns too (cleanup arc): destroy
    # used to leave them behind, so a destroyed agent kept appearing in
    # live agents' invite lists. Both directions, matched on the agent's
    # NAME, which is what the invite columns store.
    session.query(A2AInvite).filter(
        or_(A2AInvite.from_agent == agent.name, A2AInvite.to_agent == agent.name)
    ).delete(synchronize_session=False)
    # Repo-access rows die with the agent (agent PR broker): they are keyed
    # by NAME, so leaving them would hand a future agent that happens to
    # reuse this name every repository this one was ever approved for --
    # the broker would mint for the new agent on the old grants. The audit
    # trail's home is the broker's own record, never a row that can turn
    # back into a live grant.
    session.query(RepoAccess).filter_by(agent_name=agent.name).delete(
        synchronize_session=False
    )
    # The same rule for every other table keyed by the agent's NAME (issue
    # #291 audit): a visibility grant, a seat in a shared thread, a queued
    # learning or a system-task record left behind would all attach
    # themselves to the next agent to take this name. Memories die with
    # the agent; so does everything the room wrote down about it.
    for model in (AgentUserGrant, ThreadParticipant, AgentLearning, AgentSystemTask):
        session.query(model).filter_by(agent_name=agent.name).delete(
            synchronize_session=False
        )
    session.query(AgentStep).filter_by(agent_id=agent.id).delete()
    session.delete(agent)
    session.commit()
    # The files the room kept for it (`kobo_api.room_repos`: a contract
    # agent's; a folder agent's went with its folder) go with the row.
    repos = getattr(ctx.clients.github, "room_repos", None)
    if repos is not None and room_repos.is_room_repo(agent.repo_full_name):
        repos.delete(agent.repo_full_name)

    missed = _tell_the_room_the_agent_is_gone(ctx, departing_name, departing_group_name)
    if missed:
        return "forgotten; still to catch up: " + "; ".join(missed)
    return "forgotten"


def _tell_the_room_the_agent_is_gone(
    ctx: DestroyCtx, departing_name: str, departing_group_name: str | None
) -> list[str]:
    """The three projections of "this agent exists" that destroy-forget
    updates after its commit, each attempted whatever the others did, each
    returning a plain phrase when it did not land. Runs only after the
    agent's row is gone, so nothing here can throw into `_run_destroy_body`
    and have the engine try to fail a step on a row that no longer exists:
    every branch catches everything.

    - Dispatch pairs (access-control arc, Task C4): `allowed_pairs` is
      recomputed fresh from current rows, so the destroyed agent's pairs
      drop out on their own. `sync_dispatch_pairs_best_effort` answers None
      both when the switchboard is not wired and when the push failed, so
      the gate is checked here first and only a wired miss is recorded.
    - Colleague rosters (fast-lane + discovery arc, Task 6): every agent
      that could see the departed one gets a fresh colleagues.md over the
      relay. The viewers whose delivery missed are named.
    - Topology (the permission service, kobo_api.bab): the room pushes the
      agents that remain, then tells the service the departed agent is gone
      (`remove_agent`, kobo#476): its grants everywhere, its waiting
      requests, its repository set and its `agents` integration (kobo#310)
      go with it. The service refuses that while its topology still lists
      the agent, so when the push missed the room deletes the `agents`
      integration alone, as it did before. `push_topology`, `remove_agent`
      and `remove_agent_integration` swallow the client error and answer
      None/False; anything else is caught here.
    - The tool gateway: the agent's own grant there is taken back
      (`gateway_lane.ISSUER`'s, by the agent's name). Nothing is said when
      the room has no gateway to ask.
    """
    clients = ctx.clients
    config = ctx.config
    session = ctx.session
    missed: list[str] = []

    switchboard = cabal_enabled(config) and clients.cabal is not None
    if switchboard:
        try:
            pushed = sync_dispatch_pairs_best_effort(clients, config, session)
        except Exception:  # nothing may escape after the commit
            log.warning("dispatch-pairs sync raised after agent %s was destroyed", departing_name, exc_info=True)
            pushed = None
        if pushed is None:
            missed.append("the switchboard's allowed pairs (next pair change resends them)")

    try:
        unreached = refresh_colleague_rosters(
            clients,
            config,
            session,
            name=departing_name,
            group_name=departing_group_name,
        )
    except Exception:  # same rule
        log.warning("roster refresh failed after agent %s was destroyed", departing_name, exc_info=True)
        unreached = ["every colleague"]
    if unreached:
        missed.append("the colleague roster of " + ", ".join(unreached))

    bab = getattr(clients, "bab", None)
    if bab is not None:
        from kobo_api.bab import (
            ROOM_ACTOR,
            push_topology,
            remove_agent,
            remove_agent_integration,
        )

        actor = ctx.acting_email or ROOM_ACTOR
        try:
            out = push_topology(bab, session.query(Agent).all(), actor)
        except Exception:  # same rule
            log.warning("topology push raised after agent %s was destroyed", departing_name, exc_info=True)
            out = None
        if out is None:
            missed.append("the permission service's topology (next push resends it)")
        # What the agent held goes with it: its grants, its waiting requests,
        # its repository set, and the `agents` integration others could hold
        # an `a2a_ask` on (kobo#310). The service takes that only once its
        # topology no longer lists the agent.
        forget = remove_agent if out is not None else remove_agent_integration
        try:
            gone = forget(bab, departing_name, actor)
        except Exception:  # same rule
            log.warning("permission service cleanup raised after agent %s was destroyed", departing_name, exc_info=True)
            gone = False
        if not gone:
            missed.append("what this agent held in the permission service (not withdrawn there yet)")

    # The reach the room gave it at the tool gateway goes too (its grant there,
    # one policy of its own on a gateway that keeps them apart). The passes that
    # keep a grant in step look only at agents that still exist, so nothing
    # else would take this one away, and an agent made later under the same
    # name would start with it.
    admin = getattr(clients, "liminal_admin", None)
    if admin is not None:
        from kobo_api.gateway_lane import ISSUER

        try:
            admin.revoke(ISSUER, departing_name)
        except Exception:  # same rule
            log.warning("gateway grant of agent %s was not taken back after it was destroyed", departing_name, exc_info=True)
            missed.append("its reach at the tool gateway (not taken back there yet)")

    return missed


def _destroy_files(ctx: DestroyCtx) -> str:
    """Remove `<directory_root>/<name>/` (issue #207). The folder is the
    room's by construction: create refused a name whose folder already
    existed, so one that exists now was composed by this room for this row.
    Containment is still checked before the rmtree; a folder that is not
    directly under the root is never touched."""
    if not ctx.config.directory_root:
        return "no directory root configured; nothing to remove"
    root = Path(ctx.config.directory_root).resolve()
    target = (root / ctx.agent.name).resolve()
    if target.parent != root:
        raise RuntimeError(f"agent folder {target} is not directly under {root}; refusing")
    # Its files as the room kept them (`kobo_api.room_repos`) go with the folder.
    repos = getattr(ctx.clients.github, "room_repos", None)
    if repos is not None:
        repos.delete(room_repos.repo_name(ctx.agent.name))
    removed = "already gone"
    if target.exists():
        shutil.rmtree(target)
        removed = f"removed {target}"
    # Tell the running set, and wait for it: a create under the same name
    # must not find the old agent's namespace, memory or Secrets.
    if ctx.config.directory_remove_url:
        try:
            resp = ask_running_set(ctx.config.directory_remove_url, {"name": ctx.agent.name}, wait_s=180.0)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"the running set did not answer the removal: {exc}") from exc
        if resp.status_code >= 300:
            raise RuntimeError(f"the running set refused the removal ({resp.status_code}): {resp.text[:200]}")
        removed += "; running set took it down"
    return removed


_DESTROY_FUNCS = {
    "destroy-files": _destroy_files,
    "destroy-platform": _destroy_platform,
    "destroy-secrets": _destroy_secrets,
    "destroy-access": _destroy_access,
    "destroy-slack": _destroy_slack,
    "destroy-repo": _destroy_repo,
    "destroy-directory": _destroy_directory,
    "destroy-forget": _destroy_forget,
}


# In-flight registry (review Finding 1): guards against a second concurrent
# `run_destroy` launch for the same agent_id landing on top of one already
# running. Before this, a re-DELETE against an agent already DESTROYING fell
# through the route's status gate and fired a second daemon thread against
# the same AgentStep rows — "safe" only by accident, via layered exception
# handling elsewhere (worst case a spurious DESTROY_FAILED from two threads
# racing the same commit). `run_destroy` below registers `agent_id` here
# before starting the thread (a non-blocking check-and-add under
# `_destroying_lock`) and `_run_destroy_body_and_release` frees it in a
# `finally` once the thread's body returns, however it returns.
#
# In-process only (a plain set + Lock, not a cross-process lock): with more
# than one replica this is best-effort, and two pods CAN run this ledger for
# the same agent at once. What stands between a caller and that is the
# route's own status gate (`kobo_api.main`'s destroy route commits
# DESTROYING before launching), not this registry. The exposure is small
# because every step here tolerates "already gone" by design: the worst case
# is a spurious DESTROY_FAILED from two threads racing the same commits on
# steps that each individually do no harm twice. There is no conditional
# row claim (`provisioner._claim_step`'s shape) because destroy has no
# step-reset path to pair one with -- a claim that only matched PENDING
# would turn every resume into a silent no-op.
_destroying_agent_ids: set[int] = set()
_destroying_lock = threading.Lock()


def _run_destroy_body_and_release(
    session_factory: sessionmaker[Session],
    agent_id: int,
    clients: Clients,
    config: Config,
    acting_email: str | None = None,
) -> None:
    """Runs `_run_destroy_body`, then always frees `agent_id`'s in-flight
    slot (registered by `run_destroy` just before this function's thread was
    started) — a `finally` so the slot is released whether the run finished
    cleanly, failed a step, or hit `_run_destroy_body`'s own engine-level
    recovery path.
    """
    # The same heartbeat a provision has (issue #203): a destroy that dies
    # mid-way stops beating, and `sweep_interrupted` flips the row to
    # DESTROY_FAILED so the next DELETE can resume it, instead of leaving it
    # DESTROYING forever with nothing to notice.
    beat = _Heartbeat(session_factory, agent_id)
    try:
        try:
            beat.start()
        except Exception:
            log.warning(
                "could not start the heartbeat for destroying agent %s; the run "
                "continues but may be swept as interrupted",
                agent_id,
                exc_info=True,
            )
        _run_destroy_body(session_factory, agent_id, clients, config, acting_email)
    finally:
        beat.stop()
        with _destroying_lock:
            _destroying_agent_ids.discard(agent_id)


def _record_destroy_outcome(
    session_factory: sessionmaker[Session], agent_name: str, acting_email: str | None, *, ok: bool, detail: str
) -> None:
    """The audit log learns how the destroy went (issue #316): the `agent.destroy`
    row the DELETE wrote lands `applied` or `failed` with the engine's sentence;
    a run with no such row behind it (a resume from the sweep) writes its own.
    Its own session, since the agent's row is gone by the time it is called;
    fail-soft, the teardown's own outcome never hangs on the log."""
    from kobo_api import audit

    landed = audit.LANDED_APPLIED if ok else audit.LANDED_FAILED
    session = session_factory()
    try:
        latest = audit.latest_for(session, "agent", agent_name)
        if latest is not None and latest.action == "agent.destroy" and latest.landed == audit.LANDED_PENDING:
            latest.landed, latest.landed_detail = landed, detail
        else:
            audit.record(
                session, action="agent.destroy", target_kind="agent", target_id=agent_name, agent_name=agent_name,
                actor=acting_email or audit.ROOM_ACTOR, source=audit.SOURCE_RUNTIME,
                outcome=audit.OUTCOME_OK if ok else audit.OUTCOME_FAILED, landed=landed, landed_detail=detail,
                summary=f"Destroyed agent {agent_name}" if ok else f"Destroying agent {agent_name} failed",
            )
        session.commit()
    except Exception:  # the log never fails the teardown
        session.rollback()
        log.warning("destroy: could not record the outcome for agent %s", agent_name, exc_info=True)
    finally:
        session.close()


def _run_destroy_body(
    session_factory: sessionmaker[Session],
    agent_id: int,
    clients: Clients,
    config: Config,
    acting_email: str | None = None,
) -> None:
    session = session_factory()
    try:
        agent = session.get(Agent, agent_id)
        if agent is None:
            # Already forgotten (or never existed) — nothing to destroy and
            # nothing to record a failure against. Mirrors provisioner's
            # own unknown-agent-id tolerance.
            log.warning("run_destroy: agent %s not found, nothing to destroy", agent_id)
            return

        try:
            agent.status = AgentStatus.DESTROYING
            agent.error = None
            session.commit()

            ctx = DestroyCtx(
                agent=agent,
                session=session,
                config=config,
                clients=clients,
                acting_email=acting_email,
            )
            agent_name = agent.name

            failed_step_name: str | None = None
            for name in destroy_steps_for(agent):
                step_row = _get_or_create_step(session, agent_id, name)

                if step_row.status == StepStatus.DONE:
                    continue

                if failed_step_name is not None:
                    step_row.status = StepStatus.FAILED
                    step_row.error = f"aborted: {failed_step_name}"
                    session.commit()
                    continue

                step_row.status = StepStatus.RUNNING
                step_row.started_at = datetime.now(UTC)
                session.commit()

                try:
                    detail = _DESTROY_FUNCS[name](ctx)
                except Exception as exc:  # noqa: BLE001 - a step's failure, not a bug here
                    log.warning(
                        "destroy step %r failed for agent %s: %s", name, agent_id, exc
                    )
                    step_row.status = StepStatus.FAILED
                    step_row.error = str(exc)
                    step_row.finished_at = datetime.now(UTC)
                    agent.status = AgentStatus.DESTROY_FAILED
                    agent.error = str(exc)
                    session.commit()
                    failed_step_name = name
                    continue

                if name == "destroy-forget":
                    # _destroy_forget already deleted every AgentStep row
                    # for this agent (including this step's own, just
                    # committed as RUNNING above) and the agent row itself,
                    # then committed, and told the switchboard, the
                    # colleagues and the permission service (its detail
                    # names whichever did not land, issue #291). There is
                    # nothing left here to mark DONE: the row disappearing
                    # IS the completion signal, and this log line is the
                    # step's note.
                    log.info("destroy step %r done for agent %s: %s", name, agent_id, detail)
                    _record_destroy_outcome(
                        session_factory, agent_name, acting_email, ok=True,
                        detail=f"destroyed; {detail}" if detail else "destroyed",
                    )
                    return

                log.info("destroy step %r done for agent %s: %s", name, agent_id, detail)
                step_row.status = StepStatus.DONE
                step_row.finished_at = datetime.now(UTC)
                session.commit()
            if failed_step_name is not None:
                _record_destroy_outcome(
                    session_factory, agent_name, acting_email, ok=False,
                    detail=f"{failed_step_name} failed: {agent.error}" if agent.error else f"{failed_step_name} failed",
                )
        except Exception as exc:
            # Engine-level failure: anything outside a step's own body (a
            # commit, a session going bad, ...). Mirrors provisioner's own
            # engine-level recovery (`_run_pipeline_body`) — the session
            # that hit the error may itself be poisoned, so clean it up
            # best-effort and record the failure through a fresh one.
            log.exception("run_destroy: engine-level failure for agent %s", agent_id)

            try:
                session.rollback()
            except Exception:  # best-effort cleanup only
                log.warning("run_destroy: rollback of broken session failed", exc_info=True)

            recovery_session = session_factory()
            try:
                recovered_agent = recovery_session.get(Agent, agent_id)
                if recovered_agent is None:
                    log.warning(
                        "run_destroy: agent %s not found while recording engine failure",
                        agent_id,
                    )
                    return
                recovered_agent.status = AgentStatus.DESTROY_FAILED
                recovered_agent.error = str(exc)
                recovery_session.commit()
            finally:
                recovery_session.close()
    finally:
        session.close()


def run_destroy(
    session_factory: sessionmaker[Session],
    agent_id: int,
    clients: Clients,
    config: Config,
    acting_email: str | None = None,
) -> threading.Thread | None:
    """Fire the destroy ledger for `agent_id` on a daemon thread and return
    it immediately — mirrors `kobo_api.provisioner.run_pipeline`'s exact
    fire-and-return shape (its own session opened fresh from
    `session_factory`, never the caller's, so it's safe to call this from a
    request handler and let the request return before destruction
    finishes).

    Safe to call again for the same `agent_id` once a prior invocation has
    finished (running or failed): it resumes from the first incomplete
    step, same as provisioning's own retry story.

    Safe to call again *while a prior invocation is still running*, too
    (review Finding 1) — unlike `run_pipeline`, which still carries that
    caveat. A non-blocking check-and-add against the module-level
    `_destroying_agent_ids` registry (under `_destroying_lock`) means a
    second call for an `agent_id` already in flight returns `None`
    immediately instead of starting a duplicate thread against the same
    AgentStep rows. The route calling this never inspects the return
    value, so its 202 response contract is unaffected either way — only
    the duplicate launch itself disappears.
    """
    with _destroying_lock:
        if agent_id in _destroying_agent_ids:
            log.info(
                "run_destroy: agent %s already has a destroy in flight, skipping launch",
                agent_id,
            )
            return None
        _destroying_agent_ids.add(agent_id)

    try:
        thread = threading.Thread(
            target=_run_destroy_body_and_release,
            args=(session_factory, agent_id, clients, config, acting_email),
            daemon=True,
        )
        thread.start()
    except Exception:
        # Construction or `.start()` itself failed (e.g. the OS refused a
        # new thread) — the slot was claimed above but the thread whose
        # `finally` would normally release it (_run_destroy_body_and_
        # release) never ran. Without this, the slot stays claimed forever
        # and every later run_destroy call for this agent_id silently
        # returns None.
        with _destroying_lock:
            _destroying_agent_ids.discard(agent_id)
        raise

    return thread
