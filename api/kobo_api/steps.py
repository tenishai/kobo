"""Provisioning steps: repo, onboard, access, wire, build, deploy.

Each class satisfies `kobo_api.provisioner.Step` (a `name` attribute plus
`run(ctx) -> str`) and is meant to run inside `run_pipeline`'s per-step
try/except boundary: raising from `run()` fails just that step (and aborts
everything after it), returning hands the pipeline a human-readable detail
string that isn't persisted anywhere today.

Resume story for both external-creation steps (repo, onboard) mirrors the
same shape: re-check the outside world's state rather than trusting only
what's in the DB row, and only treat a pre-existing thing as *this* agent's
prior work when the row already recorded it — otherwise raise, since a
same-named repo/app that kobo didn't create is not safe to adopt silently.

WireStep encodes the single highest-stakes finding from this project's live
P0 E2E: gojira's generator *preserves* existing `k8s/base/kustomization.yaml`
entries, it does not discover files on disk — an app-authored manifest that
isn't also registered there is silently never applied (the P0 run lost a
rollout to a missing ServiceAccount this way). Writing a manifest and
registering it in kustomization.yaml is therefore one atomic responsibility
here, never split across two steps or made optional.

WireStep's other invariant: it never completes without confirming gojira is
`active`, on every path — including the no-change resume path, where a prior
attempt may have crashed after calling `reprovision()` but before its own
`_wait_active` finished. Skipping that confirmation there would let a
retry mark the step DONE while gojira is still mid-provision (or has actually
failed), and BuildStep/DeployStep would then run against an unverified app.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import httpx
import yaml

from kobo_api import (
    audit,
    context_use,
    delivery,
    gateway_lane,
    github_access,
    helper_model,
    room_notes,
    room_repos,
    spend_limits,
    tools_on_demand,
)
from kobo_api.agent_ask import may_ask
from kobo_api.agent_memory import people_for, people_record, takes_memory_by_default
from kobo_api.avatars import (
    PLACEHOLDER,
    cache_portrait,
    has_picture,
    paint_portrait,
    set_avatar,
)
from kobo_api.bab import ROOM_ACTOR as BAB_ROOM_ACTOR
from kobo_api.catalog import _DESCRIPTION_HEADER_RE
from kobo_api.clients import (
    MODEL_ACCESS_ROLE,
    CabalError,
    ClientError,
    GojiraConflict,
    StorageClient,
    StorageNotFound,
    _build_system_task_envelope,
    _build_task_envelope,
    _extract_relay_reply,
    _relay_turn_failed,
    cabal_enabled,
)
from kobo_api.cloud_identity import (
    SERVICEACCOUNT_YAML_TEMPLATE,  # noqa: F401  (the name older callers import from here)
    runs_direct,
    service_account_manifest,
)
from kobo_api.colleagues import deliver_pass
from kobo_api.composer import (
    AGENTGATEWAY_TOKEN_FILE,
    CABAL_COLLEAGUE_TOKEN_ENV,
    COLLEAGUE_MODE_NONE,
    MODELS_GATEWAY_KEY_ENV,
    BundleSpec,
    _colleagues_md,
    _self_md,
    compose,
    effective_colleague_mode,
    update_agent_yaml_allow,
    update_agent_yaml_ask,
    update_agent_yaml_context,
    update_agent_yaml_helper,
    update_agent_yaml_memory,
    validate_agent_yaml,
    wire_gateway_token,
)
from kobo_api.config import Config, vertex_location_for
from kobo_api.directory import (
    register_card,
    served_card,
    sync_directory,
    sync_directory_from_path,
)
from kobo_api.guardrails import (
    GUARDRAILS_FILE,
    record_starter_rows,
    render_file,
    starter_guardrails,
)
from kobo_api.kinds import (
    KIND_CONNECTED,
    RUN_MODE_HEADLESS,
    is_connected,
    is_contract,
    is_directory,
    owns_repo,
)
from kobo_api.metadata import (
    commit_card_metadata,
    generate_capability,
    generate_tags,
    skill_descriptions_for_agent,
    tooling_filenames_for,
)
from kobo_api.model_providers import (
    deliver_models_key,
    gateway_model_for,
    gateway_on,
    key_models,
    models_secret_name,
)
from kobo_api.models import INVITE_ACCEPTED, A2AInvite, Agent, AgentStatus
from kobo_api.pairs import implicitly_paired
from kobo_api.purpose_tags import decode_tags, encode_tags
from kobo_api.repo_name import split_repo
from kobo_api.search import get_entry, read_marketplace_catalog
from kobo_api.tooling import ToolingError, _validate_content, _validate_filename

log = logging.getLogger(__name__)

# Type-only: `kobo_api.provisioner` imports this module (for `PIPELINE`), so a
# runtime import here would be circular. `from __future__ import annotations`
# (above) already makes every annotation in this file a lazy string, so `Ctx`
# is only ever needed by type checkers, never at import time.
if TYPE_CHECKING:
    from kobo_api.clients import Clients, GitHubClient
    from kobo_api.provisioner import Ctx


class StepWaiting(Exception):
    """Raise from a `Step.run()` to PARK the pipeline on a person: the step
    is recorded WAITING with this message (what it waits for, a link
    included), the agent goes WAITING, the steps after it stay pending, and
    nothing is retried or aborted. `kobo_api.provisioner.sweep_waiting`
    resumes the run when the wait is over; Retry does the same by hand.

    Raised when the deploy platform reports `awaiting_pr` for a connected
    agent (`_wait_active`, and the build step's point 5). The platform
    merges a connected repository's setup pull request itself (owner ruling
    2026-11-16), so this is the wait for a merge it could not make: a
    branch rule on the repository, or a platform from before the ruling
    looking at deploy files a person wrote. A person merges at their own
    pace, which a poll budget would have recorded as a failure.
    """


class StepSkipped(Exception):
    """Raise from a `Step.run()` to mark that step SKIPPED rather than DONE
    or FAILED -- for a best-effort step whose own outcome must never block
    the rest of the pipeline, or the agent's own path to READY.

    `kobo_api.provisioner._run_pipeline_body` gives this its own except
    branch, ahead of the generic one every other exception falls into:
    caught here, the step's `AgentStep` row is recorded SKIPPED with this
    exception's message as the one-line reason, and the loop moves on to
    the next step exactly as if this one had succeeded -- unlike an
    uncaught exception, which fails the step, aborts every step after it,
    and lands the whole agent in FAILED. `AvatarStep` below is the first
    (and, as of this writing, only) step that raises this.
    """


# Gojira onboarding poll cadence: every 5s, up to 300s total (the brief's numbers,
# as module constants so both the step and its tests share one source of truth).
POLL_INTERVAL_S = 5
POLL_TIMEOUT_S = 300

# CI image-build poll cadence: every 10s, up to 900s total (BuildStep's own
# numbers — distinct constants from the gojira-onboarding ones above since the
# two poll different backends on different cadences).
#
# 900 and not 600 because the generated workflow's own deploy step waits up
# to 600s for the rollout, after a build of a minute or two. A room that
# gave up at the same 600s always timed out FIRST on a rollout that never
# finished, and the card said "in_progress" about a run whose failing step
# it never got to see (live, 2026-09-24: a pod stuck on a missing Secret,
# reported as a build that "timed out"). Outlasting the workflow means the
# run concludes while the room is still watching, and `_where_the_run_stands`
# below can name the job and step that failed.
BUILD_POLL_INTERVAL_S = 10
BUILD_POLL_TIMEOUT_S = 900
# How long the step keeps watching a run that is queued or still going. The
# budget above is for a build nobody started or one that ended; a run GitHub
# says is alive is not a failure yet. A build slowed by a package mirror took
# 27 minutes and the room called it failed at 15, while the run went on to
# pass and deploy (2026-12-01).
BUILD_RUNNING_TIMEOUT_S = 3600
# The name of the workflow the platform generates in every repository it deploys
# (`.github/workflows/gojira-ci.yaml`): the build the step watches, when a commit
# has other runs beside it.
PLATFORM_WORKFLOW = "Gojira CI"

# Cap on how many times `head_sha` can advance (change between polls) during a
# single BuildStep invocation. The pipeline pushes at most twice per provision
# (WireStep's push + the platform's auto-merged setup PR landing), so at most
# one advance is ever expected — a second advance indicates an unexpected
# sequence of concurrent pushes and is treated as a bounded failure (raises
# naming the observed shas) rather than looping indefinitely.
BUILD_MAX_HEAD_ADVANCES = 2

# AvatarStep's size cap on a generated PNG before it's pushed/cached -- same
# 4 MiB figure, and the same rationale, as `kobo_api.main.AVATAR_MAX_BYTES`
# (the human-facing `POST .../avatar` route this step mirrors). Duplicated
# rather than imported: `kobo_api.main` imports FROM this module (routes
# wire steps, not the other way around), so importing the constant back
# from there would be circular -- same story as this file's own
# `StepSkipped`/`Ctx` type-only imports above.
AVATAR_MAX_BYTES = 4 * 1024 * 1024

# Grace budget for OnboardStep's post-reprovision status read (live-incident
# fix #2, follow-up to the reprovision fix above `_wait_active`). Deliberately
# NOT POLL_TIMEOUT_S // POLL_INTERVAL_S — that budget belongs to
# `_wait_active`'s much longer "wait for provisioning to actually finish"
# loop; this one only answers the narrower question "did the new run start
# yet", so a small, dedicated count is both sufficient and keeps the bound
# tight. See the call site for the incident this closes.
ONBOARD_REPROVISION_GRACE_POLLS = 6

# Grace budget for ConnectedWireStep's post-reprovision status read (kobo#475,
# live 2026-11-13). The platform answers a provision call before its run has
# marked the app `provisioning`, so the read right after it can still be the
# `active` the last run left behind. On a connected repository that stale
# `active` sends the pipeline on to watch a commit whose build cannot pass:
# the manifests that match the wiring arrive in a setup pull request a person
# merges. Same shape and same size as the onboarding grace above; when it
# runs out with the app still `active`, there was nothing to regenerate.
CONNECTED_REPROVISION_GRACE_POLLS = 6

# After BuildStep fires its one self-heal rerun, gh's API can briefly still
# echo the PRE-rerun completed/non-success payload (the same read-after-write
# lag BuildStep already accounts for on `head_sha`) — this many polls of
# grace are given to that specific run id before a completed-non-success
# verdict is trusted as a genuine second failure. A fixed poll count rather
# than "wait for an observed non-completed status" deliberately: it doesn't
# depend on ever seeing an intermediate queued/in_progress read (which a
# fast-cycling rerun, or a test fake, may never produce), and it's still
# bounded — worst case adds this many polls before either a real result
# lands or the second-failure raise fires.
BUILD_RERUN_STALE_GRACE_POLLS = 3

# HelloStep's fresh-identity propagation window (live incident 2026-08-27): a
# brand-new agent's minutes-old service account and workload-identity binding
# can still be propagating when first contact is made, surfacing as a
# transient ClientError/CabalError (observed as a google-auth 403 minting a
# token, relayed to the operator as a 502) that a manual Retry always clears
# untouched. Three attempts, ~20s apart, absorb that window automatically
# instead of leaving it to a human click.
HELLO_RETRY_ATTEMPTS = 3
HELLO_RETRY_BACKOFF_S = 20

# Module-level sleep seam: tests monkeypatch this to a no-op so a 300s/5s (or
# 900s/10s) poll loop — or a deliberately-triggered timeout, which walks the
# whole loop — never actually blocks. Referenced as a bare name inside each
# step's run() so the monkeypatch (which rebinds this module attribute) is
# visible at call time.
_sleep = time.sleep


def _resolve_persona_body(
    config: Config, storage: StorageClient, engine, agent: Agent
) -> str:
    """Read `agent.persona`'s body straight from the personas bucket (bucket
    catalogs, Task 5) and substitute the agent's own name into it.

    `f"{agent.persona}/persona.md"`: personas are org-wide and flat under
    their id in the bucket (see `kobo_api.personas.create_persona`'s own key
    shape, `f"{prefix}{id_}/persona.md"`) — no team segment needed to find
    one. `engine` is accepted for parity with this step's other bucket-
    catalog callers (and room for a future FTS cross-check) but isn't needed
    for this direct-by-id bucket read.

    Strips the leading `<!-- description: ... -->` header line if present
    (the same convention `kobo_api.catalog._parse_persona_file` parses off
    the packaged/room-authored bodies), then substitutes the agent's name via
    plain `.replace` — never `.format`, which would choke on (or
    misinterpret) any other literal `{...}` the persona's own purpose/
    boundaries text might carry (the ledgered P1a brace hazard this closes).
    """
    return resolve_persona_body(config, storage, agent.persona, agent.name)


def resolve_persona_body(config: Config, storage: StorageClient, persona_id: str, agent_name: str) -> str:
    """The body `bundle/persona.md` carries for `agent_name` wearing
    `persona_id`: the catalog body with its header line gone and `{name}`
    replaced. The one renderer, shared by the pipeline (at birth) and the
    persona-change route (later), so the two can never disagree about what a
    persona looks like in a bundle. Raises `RuntimeError` naming the persona
    when the catalog has no such body."""
    key = f"{persona_id}/persona.md"
    try:
        raw = storage.read_bytes(config.personas_bucket, key)
    except StorageNotFound as exc:
        raise RuntimeError(
            f"persona {persona_id!r} (recorded on agent {agent_name!r}) is not "
            "in the persona catalog"
        ) from exc

    text = raw.decode()
    newline = text.find("\n")
    first_line = text[:newline] if newline != -1 else text
    if _DESCRIPTION_HEADER_RE.match(first_line):
        body = text[newline + 1 :] if newline != -1 else ""
    else:
        body = text
    return body.replace("{name}", agent_name)


def _born_persona_and_rules(config: Config, persona_body: str) -> tuple[str, list[str] | None]:
    """The persona an agent is born with and its starter guardrails (issue #524).
    With `config.guardrails` on, the persona's rules move into the agent's
    `guardrails.md`, so a rule lives in one place; off, the runtime would not read
    that file, so the persona keeps its rules and there is no list (None)."""
    if not config.guardrails:
        return persona_body, None
    return starter_guardrails(persona_body)


def _write_starter_guardrails(bundle_dir: Path, rules: list[str] | None) -> None:
    """`bundle/guardrails.md` at birth, even with no rules: the file is what marks
    an agent whose rules live in its guardrails, not its persona."""
    if rules is not None:
        (bundle_dir / GUARDRAILS_FILE).write_text(render_file(rules), encoding="utf-8")


@dataclass
class StagedSkill:
    id: str
    dir: Path


def _materialize_marketplace_skill(
    storage: StorageClient, config: Config, skill_id: str, entry: dict, dest_dir: Path
) -> str:
    """Download one marketplace-dialect skill's `SKILL.md` into `dest_dir`
    (persona-metadata plan Task 1b).

    Prefers the immutable version-pinned path (`catalog/<id>/versions/
    <version>/SKILL.md`) whenever the catalog entry names a `version`;
    falls back to the mutable head copy (`catalog/<id>/SKILL.md`) only when
    the entry carries no version at all, logging a warning naming the
    skill -- that fallback is a signal worth an operator's attention, not a
    silent, routine choice. Returns the entry's own `content_hash` (empty
    string when absent) as the sha a caller records as this pick's pin --
    the marketplace dialect has no per-object custom metadata to read the
    way the legacy dialect's `source-sha` does. Raises RuntimeError,
    mirroring the legacy path's vanished-skill contract, if even the
    resolved path is gone.
    """
    version = entry.get("version")
    if version:
        key = f"catalog/{skill_id}/versions/{version}/SKILL.md"
    else:
        log.warning(
            "marketplace catalog entry for skill %r carries no version -- "
            "falling back to the mutable head copy at catalog/%s/SKILL.md",
            skill_id,
            skill_id,
        )
        key = f"catalog/{skill_id}/SKILL.md"

    try:
        content = storage.read_bytes(config.skills_bucket, key)
    except StorageNotFound as exc:
        raise RuntimeError(f"skill no longer in the catalog: {skill_id}") from exc

    (dest_dir / "SKILL.md").write_bytes(content)
    return entry.get("content_hash", "")


def _materialize_catalog_skill(
    storage: StorageClient,
    config: Config,
    team: str,
    skill_id: str,
    dest_dir: Path,
    marketplace_catalog: dict[str, dict] | None = None,
) -> str:
    """Download the catalog skill `<team>/<skill_id>/` into dest_dir.

    `marketplace_catalog`, when not None, is the bucket's marketplace-
    dialect `skills` mapping (`kobo_api.search.read_marketplace_catalog`,
    read once by the caller, `_stage_skills`, rather than re-reading it per
    skill). A skill present there is fetched via
    `_materialize_marketplace_skill` instead of the legacy team-prefixed
    directory listing below -- that dialect has no team segment in its
    storage layout at all, so `team` plays no part in resolving its
    content. A marketplace-dialect bucket that doesn't carry this
    particular skill_id falls through to the legacy listing below, which
    naturally raises the same vanished-skill error an empty `list_keys`
    already produces today.

    Same containment rule as before the extraction: a bucket key must not
    escape dest_dir. Returns the SKILL.md object's current source-sha
    custom metadata ("" when the publisher set none). Raises RuntimeError
    when the catalog no longer serves the skill.
    """
    if marketplace_catalog is not None:
        entry = marketplace_catalog.get(skill_id)
        if entry is not None:
            return _materialize_marketplace_skill(storage, config, skill_id, entry, dest_dir)

    prefix = f"{team}/{skill_id}/"
    keys = storage.list_keys(config.skills_bucket, prefix)
    if not keys:
        raise RuntimeError(f"skill no longer in the catalog: {team}/{skill_id}")
    resolved_dest = dest_dir.resolve()
    for key in keys:
        relative = key[len(prefix):]
        if not relative:
            continue
        target = dest_dir / relative
        if not target.resolve().is_relative_to(resolved_dest):
            raise RuntimeError(
                f"skill {skill_id!r} (team {team!r}) bucket key {key!r} "
                f"would download outside its staging directory; refusing to write it"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(storage.read_bytes(config.skills_bucket, key))
    try:
        metadata = storage.object_metadata(config.skills_bucket, f"{prefix}SKILL.md")
    except StorageNotFound:
        metadata = {}
    return metadata.get("metadata", {}).get("source-sha", "")


def _stage_skills(
    storage: StorageClient, config: Config, agent: Agent, staging: Path
) -> list[StagedSkill]:
    """Download every one of `agent.skills`'s entries (each a `{"name": ...,
    "team": ..., "sha": ...}` dict, the shape the DB column holds) from the
    skills bucket into `staging/<id>/`, preserving each object's relative
    path under the bucket's `<team>/<id>/` prefix.

    A skill (or its whole team) that's vanished from the catalog since this
    agent picked it (`storage.list_keys` returns no keys under that prefix)
    is a hard failure, not a silent drop — the composed bundle would
    otherwise ship without a skill the operator believes it has.

    Sha drift: `SKILL.md`'s own `source-sha` custom metadata (set by
    whatever publishes the skills bucket) is compared against the sha
    recorded on the agent row at pick time. A mismatch means the catalog
    entry has moved on since the pick — kobo has only ever kept the ONE
    current copy of a skill's tree in the bucket (unlike the old skills-repo
    git-archive path, which could still resolve an older commit), so there is
    no older content left to actually pin to. The honest move is to proceed
    with what's actually there now and correct the recorded pin to match,
    logged at warning — never to fail the whole provision over a catalog
    that simply moved between pick and assembly. `agent.skills` is
    reassigned to a fresh list (rather than mutating an entry dict in place)
    so the caller's session actually sees the JSON column as dirty and
    commits the correction — mutating a dict already inside the existing
    list would not be detected by SQLAlchemy's change tracking.

    Marketplace dialect (persona-metadata plan Task 1b): the skills
    bucket's dialect probe (`kobo_api.search.read_marketplace_catalog`) is
    read exactly once here, up front, rather than once per skill -- a
    single small JSON read for the whole call, reused by every
    `_materialize_catalog_skill` invocation below.
    """
    staged: list[StagedSkill] = []
    resolved_entries: list[dict] = []
    drifted = False
    marketplace_catalog = read_marketplace_catalog(storage, config.skills_bucket)

    for entry in agent.skills:
        if entry.get("source") in ("local", "vendor"):
            # Local skills live in the repo bundle already; staging is
            # catalog-only. No current path reaches this (compose only runs
            # pre-repo-creation, before a local skill could exist), but a
            # local entry carries no "team" key, so falling through to the
            # lookups below would KeyError. The same goes for a skill that
            # came from its publisher's repository: its files are in the
            # agent's repository and the catalog does not hold it.
            resolved_entries.append(entry)
            continue

        skill_id = entry["name"]
        team = entry["team"]
        recorded_sha = entry.get("sha") or ""

        skill_dir = staging / skill_id
        skill_dir.mkdir(parents=True, exist_ok=True)
        current_sha = _materialize_catalog_skill(
            storage, config, team, skill_id, skill_dir, marketplace_catalog
        )

        if recorded_sha and current_sha and current_sha != recorded_sha:
            log.warning(
                "skill %r (team %r) drifted since agent %r picked it — recorded "
                "sha %r, catalog now at %r; shipping current content and "
                "updating the recorded pin",
                skill_id, team, agent.name, recorded_sha, current_sha,
            )
            entry = {**entry, "sha": current_sha}
            drifted = True

        resolved_entries.append(entry)
        staged.append(StagedSkill(id=skill_id, dir=skill_dir))

    if drifted:
        agent.skills = resolved_entries

    return staged


def _stage_baseline_tools(
    github: GitHubClient, config: Config, bundle_dir: Path
) -> list[str]:
    """Copy the org marketplace's baseline tooling pack into
    `bundle_dir/tools/`, returning the staged filenames (sorted).

    The pack is every `tools/<id>/<id>.py` in the marketplace repo whose id
    starts with `marketplace.BASELINE_TOOL_PREFIX` -- matched by that shape
    exactly, so a non-baseline tool, a `TOOL.md`, and a stray helper module
    sitting beside a baseline tool's own entrypoint are all left behind, and
    so is a check the room has retired (`marketplace.RETIRED_BASELINE_CHECKS`).
    Files land FLAT in `bundle_dir/tools/` under their own basename (the
    layout `kobo_api.tooling.upload_tooling_file` and the runtime's
    enforcement envelope both already expect), never as the per-tool
    subdirectory the marketplace stores them in.

    Every candidate is validated INDEPENDENTLY against the exact same
    `kobo_api.tooling` checks (`_validate_filename`/`_validate_content`:
    size/UTF-8/non-empty/ast/import-allowlist/entrypoint) a single upload
    runs, and a `ToolingError` skips that one file -- mirroring
    `tooling.import_tooling`'s per-file posture. This is not belt-and-braces:
    the marketplace publishes by DIRECT COMMIT with no review gate
    (`kobo_api.marketplace`'s module docstring), so one syntactically broken
    or non-stdlib-importing file really can be sitting in that tree, and
    staging it would ship a bundle the runtime's enforcement loader LOCKS --
    turning one team's bad push into a failed create for every new agent in
    the room. One bad file costs that file only.

    Containment, on the same "this is a shared repo nobody reviews" footing:
    every source path must still resolve INSIDE the clone (so a symlink out
    of the tree can't smuggle content off the cloning machine into an
    agent's bundle), and the destination is always `dest_dir / src.name` --
    a single component from a real directory listing -- so no path in that
    repo can steer a write outside `bundle_dir`.

    Nothing is written until every candidate has been read and validated:
    a failure partway through collection therefore stages nothing at all,
    keeping the "skipped" the warning reports literally true.

    A room with no `skills_repo` configured at all returns `[]` silently --
    it has no marketplace, so there is no pack to miss and nothing worth
    warning about on every single create. Past that point ANY failure is
    swallowed into ONE warning and `[]`/a partial list: a clone that won't
    complete, an unreadable file, a rejected candidate. An agent must not
    fail to exist because the marketplace hiccuped -- the same best-effort
    posture `kobo_api.metadata.tooling_filenames_for` takes for its own
    github read. The pack is a head start, not a precondition; a room that
    wanted it and didn't get it can add the tools through `POST .../tooling`
    after birth.
    """
    # Imported here, not at module scope: `kobo_api.marketplace` imports
    # `kobo_api.skills`, which imports THIS module (`_materialize_catalog_
    # skill`) -- a top-level import would be a cycle that fails at import
    # time, since that name is defined below where the import would sit.
    from kobo_api.marketplace import (
        BASELINE_TOOL_PREFIX,
        RETIRED_BASELINE_CHECKS,
        marketplace_repo,
    )

    if not config.skills_repo:
        return []

    repo = config.skills_repo
    skipped: list[str] = []
    try:
        repo = marketplace_repo(config)
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            github.clone(repo, workdir)
            resolved_clone = workdir.resolve()
            pattern = f"{BASELINE_TOOL_PREFIX}*/{BASELINE_TOOL_PREFIX}*.py"

            collected: list[tuple[str, bytes]] = []
            for src in sorted((workdir / "tools").glob(pattern)):
                if src.name in RETIRED_BASELINE_CHECKS:
                    continue
                if not src.is_file():
                    skipped.append(f"{src.name} (not a regular file)")
                    continue
                if not src.resolve().is_relative_to(resolved_clone):
                    skipped.append(f"{src.name} (resolves outside the marketplace clone)")
                    continue
                raw = src.read_bytes()
                try:
                    _validate_filename(src.name)
                    _validate_content(src.name, raw)
                except ToolingError as exc:
                    skipped.append(f"{src.name} ({exc})")
                    continue
                collected.append((src.name, raw))

        # Collection is complete and the clone is gone: writing now means a
        # failure while READING the marketplace can never leave a half-staged
        # pack behind (see the docstring).
        dest_dir = bundle_dir / "tools"
        for name, raw in collected:
            # mkdir on the first real file, not up front: a room whose
            # marketplace carries no pack at all gets no empty
            # `bundle/tools/` directory in its bundle either.
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / name).write_bytes(raw)
    except Exception as exc:  # noqa: BLE001 - never fatal, see the docstring
        log.warning("baseline tooling skipped for %s: %s", repo, exc)
        return []

    if skipped:
        log.warning("baseline tooling skipped for %s: %s", repo, "; ".join(skipped))
    return [name for name, _raw in collected]


def _colleague_roster(session, agent: Agent) -> list[dict]:
    """The room's own view of who `agent` may reach, for the composed
    bundle's standing colleague knowledge (Task 5). Same underlying rule as
    `kobo_api.pairs.allowed_pairs` -- same non-`SHARED_GROUP` group (via the
    one shared predicate, `implicitly_paired`), plus an ACCEPTED invite
    where `agent` is the inviter -- but `allowed_pairs` itself isn't
    reusable here: it only ever considers READY agents as callers, and
    `agent` is never READY yet at compose time (RepoStep runs early in the
    provisioning pipeline, well before the READY flip). Only READY agents
    are considered as TARGETS, same as `allowed_pairs`: a colleague this
    agent can't actually dispatch to yet (still provisioning, or failed)
    doesn't belong in a "who you can reach" roster.

    Important 6 fix: `skills` is now populated too -- `composer.py`'s
    `_colleague_capability_line` falls back capability -> purpose_tags ->
    skills -> "not yet distilled", but this dict carried no "skills" key at
    all, so that third fallback level was permanently unreachable no matter
    how bare a colleague's roster entry was. Sourced from `other.skills`,
    the same JSON-column shape `_stage_skills` documents (a list of
    `{"name": ..., "team": ..., "sha": ...}` dicts, or a `{"source":
    "local", ...}` entry for a local skill) -- just the names, pick order
    preserved, never re-sorted (the fallback only ever joins them into one
    line; pick order is as meaningful an order as any).
    """
    # Connected agents are left out for the same reason `allowed_pairs`
    # leaves them out of the wire (connected-agents design 2026-09-21):
    # there is no route to one, so a roster line naming it would offer a
    # colleague this agent cannot reach. Kept in step with that function
    # deliberately -- the roster is the page an agent reads to decide who
    # to call, and the pair set is what the switchboard then allows.
    ready_others = (
        session.query(Agent)
        .filter(
            Agent.status == AgentStatus.READY,
            Agent.name != agent.name,
            Agent.kind != KIND_CONNECTED,
        )
        .all()
    )
    accepted_targets = {
        invite.to_agent
        for invite in session.query(A2AInvite)
        .filter(A2AInvite.from_agent == agent.name, A2AInvite.status == INVITE_ACCEPTED)
        .all()
    }
    # Sorted by name so the composed colleagues.md is deterministic:
    # DB order varies run to run, and a nondeterministic bundle file makes
    # every recompose look like a content change in the repo diff.
    roster = []
    for other in sorted(ready_others, key=lambda a: a.name):
        if implicitly_paired(agent.group_name, other.group_name) or other.name in accepted_targets:
            roster.append(
                {
                    "name": other.name,
                    "team": other.team,
                    "purpose_tags": decode_tags(other.purpose_tags),
                    "capability": other.capability,
                    "skills": [
                        entry["name"] for entry in (other.skills or []) if entry.get("name")
                    ],
                }
            )
    return roster


# --- Roster refresh lane (fast-lane + discovery arc, Task 6) -----------------
#
# `_colleague_roster` above answers "who can THIS agent reach" at compose
# time, once, at birth. The functions below are its mirror image, answering
# "who can reach THIS agent" at any later point, so that when the room's own
# view of an agent changes (it goes READY, it is destroyed, its capability
# distills), every OTHER agent who could already see it gets a freshly
# rendered `colleagues.md` over the fast lane instead of carrying a stale one
# until its own next rebuild -- the 2026-08-26 fast-lane and discovery
# design, section 3.3.


def _agents_who_can_see(session, *, name: str, group_name: str | None) -> list[Agent]:
    """The reverse of `_colleague_roster`'s own visibility rule: every READY
    agent, other than `name` itself, that would list `name` in its own
    colleague roster right now. Same two-part predicate `_colleague_roster`
    applies (implicit group pairing via `implicitly_paired`, or an ACCEPTED
    invite the viewer itself sent TO `name`) -- reused verbatim, just walked
    in the other direction: the viewer varies here, `name`/`group_name` are
    the fixed anchor, rather than the other way around. No second visibility
    rule is written; this is the same one, inverted.

    Takes `name`/`group_name` as plain values rather than an `Agent`
    instance, deliberately: a destroy caller must ask this question using
    the departing agent's own name/group captured BEFORE its status leaves
    READY. This function never reads the target's own status at all (only
    compares against it), which is exactly why it stays correct even after
    that flip -- `_colleague_roster` itself only ever lists READY TARGETS,
    so calling it (or checking membership in its output) after the flip
    would wrongly report that nobody could see the departing agent, when a
    moment earlier several agents could.
    """
    # Connected viewers are excluded, matching `_colleague_roster`'s own
    # exclusion above: a connected agent has no bundle and no colleagues.md,
    # so there is no roster of its own to refresh and a knowledge delivery
    # to it would be a system task it never asked for.
    candidates = (
        session.query(Agent)
        .filter(
            Agent.status == AgentStatus.READY,
            Agent.name != name,
            Agent.kind != KIND_CONNECTED,
        )
        .all()
    )
    accepted_from = {
        invite.from_agent
        for invite in session.query(A2AInvite)
        .filter(A2AInvite.to_agent == name, A2AInvite.status == INVITE_ACCEPTED)
        .all()
    }
    return [
        viewer
        for viewer in candidates
        if implicitly_paired(viewer.group_name, group_name) or viewer.name in accepted_from
    ]


def _relay_reply_not_completed(raw: object) -> bool:
    """True unless `raw` is a well-formed relayed task whose status state is
    exactly "completed". Deliberately duplicated from `kobo_api.main`'s
    identically-behaved `_teach_task_not_completed` rather than imported --
    that function is a closure nested inside `create_app` (not reachable
    from this module), and its own docstring already establishes the
    precedent that this specific check is meant to be copied to each new
    caller rather than shared, the same way `_extract_relay_reply` is
    shared but this narrower bool check is not."""
    task: object = raw
    if isinstance(raw, dict):
        if isinstance(raw.get("task"), dict):
            task = raw["task"]
        elif isinstance(raw.get("result"), dict):
            task = raw["result"]

    if not isinstance(task, dict):
        return True

    status = task.get("status")
    if not isinstance(status, dict):
        return True

    return status.get("state") != "completed"


def _render_colleagues_md(viewer: Agent, roster: list[dict], *, mode: str | None = None) -> str:
    """Render `colleagues.md` for `viewer` from `roster` (its own freshly
    computed `_colleague_roster`), via the identical composer function that
    renders it at birth (`kobo_api.composer._colleagues_md`) -- so a
    redelivered file is byte-for-byte what a fresh compose would produce
    for the same roster. Every `BundleSpec` field below other than `name`/
    `colleagues` is unused by `_colleagues_md` (confirmed by reading it) and
    filled with a throwaway placeholder purely to satisfy the dataclass's
    required fields; none of it is ever rendered.

    `mode` renders for a colleague mode other than the row's, so the
    colleague-mode route can write the new document before it touches the
    row (issue #133). None reads the row."""
    spec = BundleSpec(
        name=viewer.name,
        persona_body="",
        model_id=viewer.model_id,
        skills=[],
        runtime_image="",
        vertex_project="",
        vertex_location="",
        colleagues=roster,
        colleague_mode=effective_colleague_mode(mode if mode is not None else viewer.colleague_mode),
    )
    return _colleagues_md(spec)


def _render_self_md(agent: Agent) -> str:
    """Render `self.md` for `agent` from its OWN current row, via the
    identical composer function that renders it at birth (`kobo_api.
    composer._self_md`) -- so a redelivery after capability distills is
    byte-for-byte what a fresh compose would produce. Same throwaway-
    placeholder posture as `_render_colleagues_md` for every `BundleSpec`
    field `_self_md` never reads. `skills` is read for whether there are
    any, which the row's own list of names answers."""
    spec = BundleSpec(
        name=agent.name,
        persona_body="",
        model_id=agent.model_id,
        skills=list(agent.skills or []),
        runtime_image="",
        vertex_project="",
        vertex_location="",
        team=agent.team or "shared",
        group=agent.group_name,
        purpose_tags=decode_tags(agent.purpose_tags),
        capability=agent.capability,
        repo=agent.repo_full_name,
    )
    return _self_md(spec)


def _deliver_knowledge_refresh(
    clients: Clients, target_name: str, filename: str, content: str
) -> bool:
    """One best-effort `knowledge` system-task delivery of `content` under
    `filename` to `target_name`'s own switchboard channel -- the shared
    delivery mechanics both `refresh_colleague_rosters` (per affected
    viewer, `filename="colleagues.md"`) and the capability-distill self.md
    redelivery (`filename="self.md"`) ride. The runtime's own retire-then-
    store semantics for a `knowledge` task REPLACE the file's prior entries
    with this render, a clean replace rather than an append.

    Returns True on a confirmed-completed reply, False on ANY miss (a
    transport error, a non-2xx `CabalError`, or a well-formed-but-not-
    completed reply) -- logged here, never raised, so one target's miss
    never stops a caller from trying the next one. Global Constraints (Task
    6): this is the ONE fast-lane caller in this room with no rebuild
    fallback on a miss -- see `refresh_colleague_rosters`'s docstring for
    why that is the correct discipline here specifically.

    Callers are responsible for the `cabal_enabled(config) and clients.
    cabal is not None` gate; this function assumes `clients.cabal` is
    already wired.
    """
    envelope = _build_system_task_envelope(
        "knowledge", content, metadata={"filename": filename}
    )
    try:
        raw = clients.cabal.relay(target_name, envelope)
        if _relay_reply_not_completed(raw):
            raise CabalError("agent reply was not a completed task")
        _extract_relay_reply(raw)
    except (CabalError, httpx.HTTPError, ValueError) as exc:
        log.warning(
            "roster refresh relay failed for agent %s (%s): %s", target_name, filename, exc
        )
        return False
    return True


def refresh_colleague_rosters(
    clients: Clients, config: Config, session, *, name: str, group_name: str | None
) -> list[str]:
    """Best-effort roster refresh (Task 6, the roster refresh lane): when
    `name`'s presence in the room changes (it just went READY, it is
    departing via destroy-forget, or its capability just distilled),
    redeliver a freshly rendered `colleagues.md` to every agent that can
    currently see it (`_agents_who_can_see`, the same visibility rule
    `_colleague_roster` itself applies, reversed) -- never to every agent in
    the room (spec 3.3's scope discipline: "a room with N agents does not
    redeliver to all N on every change").

    Callers pass `name`/`group_name` as plain values, not an `Agent`
    instance, matching `_agents_who_can_see`'s own contract -- a destroy
    caller must capture the departing agent's name/group BEFORE its status
    leaves READY (see that function's docstring for why).

    BEST-EFFORT ONLY, over the relay, with NO rebuild fallback: unlike the
    knowledge/teach/tooling fast lanes, a miss here is logged and skipped,
    never escalated to a repo commit plus CI rebuild. A stale roster
    already self-describes as a point-in-time snapshot (`_colleagues_md`'s
    own disclaimer text), and paying a full commit-plus-CI-rebuild for a
    single roster line changing is exactly the cost this refresh lane
    exists to remove -- falling back to one here would silently reintroduce
    it. One viewer's miss never blocks refreshing the rest.

    A no-op when the switchboard isn't configured/wired (`cabal_enabled
    (config) and clients.cabal is not None`, the same two-gate every other
    fast-lane caller in this room checks) -- no relay is even attempted.

    Returns the names of the viewers whose delivery missed (issue #291):
    the destroy ledger writes them into its forget step's note, so a stale
    roster is on the record instead of only in a warning. Empty when every
    delivery landed or there was nothing to deliver.
    """
    if not (cabal_enabled(config) and clients.cabal is not None):
        return []
    missed: list[str] = []
    for viewer in _agents_who_can_see(session, name=name, group_name=group_name):
        # A `none` agent has no colleagues.md (issue #131); a delivery would
        # store the doctrine its owner turned off.
        if effective_colleague_mode(viewer.colleague_mode) == COLLEAGUE_MODE_NONE:
            continue
        content = _render_colleagues_md(viewer, _colleague_roster(session, viewer))
        if not _deliver_knowledge_refresh(clients, viewer.name, "colleagues.md", content):
            missed.append(viewer.name)
    return missed


def refresh_after_capability_distill(
    clients: Clients, config: Config, session, agent: Agent
) -> None:
    """Both refresh halves spec 3.3 names for the capability-distill
    trigger: `agent`'s regenerated view reaches every viewer who can see it
    (`refresh_colleague_rosters` -- the colleagues.md line naming `agent`'s
    capability just changed for each of them), AND `agent`'s own `self.md`
    is redelivered to itself, so its self-knowledge does not stay frozen at
    "not yet distilled" forever once the real sentence exists.

    Same best-effort, no-rebuild-fallback, switchboard-gated discipline as
    `refresh_colleague_rosters` for both halves -- see its docstring.
    """
    refresh_colleague_rosters(
        clients, config, session, name=agent.name, group_name=agent.group_name
    )
    if not (cabal_enabled(config) and clients.cabal is not None):
        return
    _deliver_knowledge_refresh(clients, agent.name, "self.md", _render_self_md(agent))


class RepoStep:
    """Composes the agent's daedalus bundle and pushes it as a new GitHub repo."""

    name = "repo"
    label = "Repository"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        github = ctx.clients.github
        storage = ctx.clients.storage
        engine = ctx.session.get_bind()

        repo = f"{config.github_org}/agent-{agent.name}"

        if github.repo_exists(repo):
            if agent.repo_full_name == repo:
                # Idempotent resume: a prior attempt already created and
                # pushed this repo (e.g. it crashed/failed after
                # create_repo_from_dir succeeded but before this run()
                # returned). GitHub already has the composed bundle, so
                # there's nothing left to do — skip compose/validate/create
                # entirely rather than recomposing into a dir that may still
                # have a pushed git history, or calling create_repo_from_dir
                # against a repo that already exists (which would fail).
                return f"already created: {repo}"
            raise RuntimeError(
                f"repo {repo!r} already exists and is not recorded for agent "
                f"{agent.name!r} — refusing to adopt it"
            )

        persona_body, starter = _born_persona_and_rules(
            config, _resolve_persona_body(config, storage, engine, agent)
        )

        staging_dir = ctx.workdir / "staging"
        # Retry safety (mirrors compose_dir's own rmtree below): a prior
        # attempt may have left a partial staging download behind.
        shutil.rmtree(staging_dir, ignore_errors=True)
        staged_skills = _stage_skills(storage, config, agent, staging_dir)

        spec = BundleSpec(
            name=agent.name,
            persona_body=persona_body,
            model_id=agent.model_id,
            skills=staged_skills,
            runtime_image=agent.runtime_image or config.runtime_image,
            vertex_project=config.vertex_project,
            vertex_location=vertex_location_for(config, agent.model_id),
            # Persona metadata (Task 3): thread the agent row's own team
            # (Task 2's own value, "shared" being the same default
            # CreateAgentRequest.team already falls back to) and purpose_tags
            # through to the baked agent-card.json's metadata block.
            team=agent.team or "shared",
            # Access control (access-control arc, Task A2): the agent row's
            # own ACL namespace (`Agent.group_name`'s own docstring: DISTINCT
            # from `team` above, "the two must never be conflated") threaded
            # through untouched so `_self_md` can report it as its own,
            # separately-labelled fact rather than reusing `team`'s value.
            group=agent.group_name,
            purpose_tags=decode_tags(agent.purpose_tags),
            # Switchboard (cabal) base URL (Task 4): when configured, gates
            # the a2a auth block at compose time — presence of cabal_url is
            # the composer's own gate for whether the transport carries
            # auth credentials (issuer/audience/jwks_url).
            cabal_url=config.cabal_url,
            # Self-card knowledge (standing-knowledge arc, Task 4): almost
            # always None here -- capability is "earned" later, well after
            # this first (and only) compose, by regenerate_agent_metadata --
            # but threaded rather than left unset so a future second compose
            # path doesn't silently drop it.
            capability=agent.capability,
            # Colleague roster (standing-knowledge arc, Task 5): the room's
            # own view of who this agent may reach, computed fresh at
            # compose time (see `_colleague_roster`'s own docstring for why
            # `kobo_api.pairs.allowed_pairs` itself isn't reusable here).
            colleagues=_colleague_roster(ctx.session, agent),
            # Agent memory replication (resilience arc, Task 14): threaded
            # straight from org config -- empty means off, and `compose()`
            # emits no supervision at all in that case (see BundleSpec's own
            # field docstring).
            memory_replica_bucket=config.memory_replica_bucket,
            liminal_url=config.liminal_url,
            agentgateway_url=config.agentgateway_url,
            # The repository this step is about to create, named in self.md.
            repo=repo,
            # Archetype marker (team-guide spec 2026-09-14, Task 2b): the
            # row's own create-time recipe, threaded so the composer can
            # SUPPRESS the two sidecars above for a kiosk. The org
            # coordinates are handed over unchanged either way -- the
            # composer, not this step, decides what they compose into.
            archetype=agent.archetype,
            # Colleague mode (issue #131): NULL, the row of every agent born
            # without one, composes as `default`.
            colleague_mode=effective_colleague_mode(agent.colleague_mode),
            # The room's model gateway (kobo#390): on, the model block points
            # at the gateway under the name it serves this entry as.
            models_gateway_url=config.models_gateway_url,
            gateway_model=gateway_model_for(_model_entries(ctx.session), agent.model_id) if gateway_on(config) else None,
            bundle_artifact=delivery.bundle_artifact(config.bundle_registry, agent.name) if config.bundle_registry else None,
        )

        compose_dir = ctx.workdir / "repo"
        # Retry safety: compose() raises FileExistsError if dest already has
        # the skills subtree (a prior attempt may have composed but failed
        # before/at create_repo_from_dir) — clear it before recomposing.
        shutil.rmtree(compose_dir, ignore_errors=True)
        compose(spec, compose_dir)
        _write_starter_guardrails(compose_dir / "bundle", starter)
        born = _write_born_switches(ctx, agent, spec.runtime_image, compose_dir / "bundle")

        # Baseline tooling pack (Task 6): staged into the just-composed bundle
        # rather than up beside `_stage_skills` above, for one mechanical
        # reason -- the rmtree two lines up would wipe anything written into
        # compose_dir before compose() ran. It still runs before
        # validate_agent_yaml/create_repo_from_dir, so the pack is part of the
        # very first push, never a follow-up commit. The return value (the
        # staged filenames) is deliberately unused: the composed tree itself
        # is what ships, and `bundle/tools/` in the repo is already the one
        # source of truth for what tools an agent carries.
        if not agent.skip_baseline:
            _stage_baseline_tools(github, config, compose_dir / "bundle")

        validate_agent_yaml(compose_dir / "bundle")

        # Record the name BEFORE the external call (issue #201). A crash
        # between `create_repo_from_dir` returning and the engine's commit
        # used to leave a repository the room had made but did not remember,
        # and the refuse-to-adopt rule above then failed every retry forever.
        # With the intent committed first, a retry finds the row naming this
        # repo: if GitHub has it, "already created"; if GitHub does not (the
        # crash came before the create), the branch above falls through and
        # the create runs now.
        agent.repo_full_name = repo
        # The fact beside the intent (2026-11-01): the Dockerfile this
        # compose wrote carries `spec.runtime_image` on its FROM line, and
        # the Harness page compares that fact with the room's pin.
        agent.built_runtime_image = spec.runtime_image
        born.record_on(agent)
        if starter is not None:
            record_starter_rows(ctx.session, agent, starter)
        ctx.session.commit()
        github.create_repo_from_dir(repo, compose_dir)
        if spec.bundle_artifact:
            # The pod pulls its bundle at first start (tenishai/kobo#434): it has to be in the
            # registry before the deploy platform's first roll, which the next steps start.
            delivery.publish(compose_dir, agent.name, head_sha=github.local_head(compose_dir) or "")
        return f"created {repo}"


@dataclass
class _Born:
    """What an agent's first bundle was written with, to record on its row."""

    memory: bool
    people: list | None
    asking: bool
    bounded: object
    helper: bool = False
    on_demand: str | None = None

    def record_on(self, agent) -> None:
        agent.memory_on = self.memory
        agent.asks_people = self.asking
        agent.context_written = context_use.record(self.bounded)
        agent.tools_on_demand_written = self.on_demand
        if not self.helper and agent.helper_model:
            # A helper the first bundle could not name is not kept on the
            # row: the agent follows the room, and the pass writes one later.
            agent.helper_model, agent.helper_model_custom = None, False
        if self.people is not None:
            agent.memory_people = people_record(self.people)


def _write_born_switches(ctx: Ctx, agent, runtime_image: str, bundle_dir: Path) -> _Born:
    """Write into a just-composed bundle what an agent is born with, the same
    for an agent with a repository on a host and one the room keeps the files
    of: the switches and tools go into the first version, so nobody presses
    anything after.

    Memory in conversation (2026-12-08) when the room can read off the
    runtime that it keeps it; a team guide is left out, and so is a runtime
    whose version the room cannot read. Its owner named as who it keeps
    things in mind for, where the runtime reads that
    (`agent_memory.named_people`). The tool that stops and asks a person,
    where the room can read off the runtime that it has it: an older runtime
    refuses to start on a bundle naming it. A long task bounded, where the
    room knows its model's limit and the runtime trims
    (`kobo_api.context_use`); a model gateway that does not answer just now
    costs the birth nothing, the nightly pass writes the bounds. Its helper
    model, where its maker or the room's default gave it one and the runtime
    is new enough for the room to write it (`kobo_api.helper_model`). Its
    tools opened on demand, with that helper as the model that opens them,
    on a runtime that reads the keys (`kobo_api.tools_on_demand`)."""
    memory = takes_memory_by_default(agent, runtime_image)
    people = people_for(ctx.session, agent, runtime_image) if memory else None
    if memory:
        update_agent_yaml_memory(bundle_dir, on=True, people=people)
    asking = may_ask(agent, runtime_image)
    if asking:
        update_agent_yaml_ask(bundle_dir, on=True)
    bounded = context_use.plan_for(
        agent, context_use.room_percent(ctx.session),
        context_use.read_sizes(ctx.session, ctx.config, ctx.clients), runtime_image=runtime_image,
    ).limits
    if bounded is not None:
        update_agent_yaml_context(bundle_dir, limits=bounded)
    helper = helper_model.born_with(ctx.session, ctx.config, agent, runtime_image)
    if helper is not None:
        update_agent_yaml_helper(bundle_dir, model=helper)
    on_demand = tools_on_demand.born(bundle_dir, agent, runtime_image)
    return _Born(
        memory=memory, people=people, asking=asking, bounded=bounded, helper=helper is not None, on_demand=on_demand,
    )


def agent_directory(config: Config, name: str) -> Path:
    """`<directory_root>/<name>`, the folder a directory-delivered agent lives
    in (issue #207). Resolved and containment-checked: a name is already a
    DNS label (`kobo_api.catalog.NAME_RE`), so this cannot escape the root,
    but the check costs nothing and the rule is worth stating once."""
    root = Path(config.directory_root).resolve()
    target = (root / name).resolve()
    if target.parent != root:
        raise RuntimeError(f"agent folder {target} is not directly under {root}")
    return target


READY_MARKER = ".ready"


def place_agent_folder(config: Config, name: str, tree: Path) -> Path:
    """Put `tree` at `<directory_root>/<name>/` in one rename: copy beside the
    target, swap, drop the old folder. A watcher sees either the previous
    complete folder or the new complete one, never a partial write."""
    target = agent_directory(config, name)
    target.parent.mkdir(parents=True, exist_ok=True)
    incoming = target.parent / f".{name}.incoming"
    shutil.rmtree(incoming, ignore_errors=True)
    shutil.copytree(tree, incoming, ignore=shutil.ignore_patterns(".git"))
    previous = target.parent / f".{name}.previous"
    shutil.rmtree(previous, ignore_errors=True)
    if target.exists():
        os.replace(target, previous)
    os.replace(incoming, target)
    shutil.rmtree(previous, ignore_errors=True)
    return target


# A running set that has just restarted refuses connections for a moment (its
# Service has no endpoint yet). Nothing was sent, so asking again is safe.
RUNNING_SET_TRIES = 6
RUNNING_SET_PAUSE_S = 3.0


def ask_running_set(
    url: str, body: dict, *, wait_s: float, sleep: Callable[[float], None] = time.sleep,
) -> httpx.Response:
    """POST `body` to the running set's hook. A connection that could not be
    made is tried again, `RUNNING_SET_TRIES` times in all; anything else
    (an answer, or a request that was sent and then lost) is the caller's.
    Raises `httpx.HTTPError`."""
    for attempt in range(RUNNING_SET_TRIES):
        try:
            return httpx.post(url, json=body, timeout=httpx.Timeout(wait_s, connect=5.0))
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if attempt == RUNNING_SET_TRIES - 1:
                raise
            sleep(RUNNING_SET_PAUSE_S)
    raise AssertionError("unreachable")  # pragma: no cover


def load_agent_folder(config: Config, name: str) -> str:
    """Tell the running set there is a new or changed folder for `name`: one
    POST to `directory_reload_url`, or the `.ready` marker without one."""
    target = agent_directory(config, name)
    if not target.is_dir():
        raise RuntimeError(f"nothing to load: {target} is not a folder")
    if config.directory_reload_url:
        try:
            resp = ask_running_set(config.directory_reload_url, {"name": name, "path": str(target)}, wait_s=30.0)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"the running set did not answer the reload: {exc}") from exc
        if resp.status_code >= 300:
            raise RuntimeError(
                f"the running set refused the reload ({resp.status_code}): {resp.text[:200]}"
            )
        return f"running set told to load {name}"
    (target / READY_MARKER).write_text(datetime.now(UTC).isoformat())
    return f"no reload URL configured; wrote {READY_MARKER} in {target} for a watcher"


def folder_delivery(config: Config):
    """What a push to a room-kept repository does for a folder agent: the
    new tree goes into its folder and the running set is told to load it."""

    def deliver(repo: str, tree: Path) -> None:
        name = room_repos.agent_of(repo)
        place_agent_folder(config, name, tree)
        try:
            load_agent_folder(config, name)
        except RuntimeError as exc:
            raise ClientError(str(exc)) from exc

    return deliver


def contract_delivery():
    """What a push to a room-kept repository does for a contract agent (issue
    #685): the tree's bundle is published under the agent's pointer and the
    agent is rolled; the platform's pod fetches the pointer at every start."""

    def deliver(repo: str, tree: Path) -> None:
        delivery.deliver_tree(tree, room_repos.agent_of(repo))

    return deliver


class ComposeDirectoryStep:
    """RepoStep's counterpart for the directory backend (issue #207): compose
    the same bundle RepoStep would push, validate it, and place it at
    `<directory_root>/<name>/` in one rename, so a watcher never sees a
    half-written folder. A retry replaces the folder: the row names this
    agent, so the folder is the room's. A folder nobody recorded is refused
    at create (`main.create_agent`), the #193 rule for folders."""

    name = "compose"
    label = "Compose the agent"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        storage = ctx.clients.storage
        engine = ctx.session.get_bind()
        target = agent_directory(config, agent.name)

        persona_body, starter = _born_persona_and_rules(
            config, _resolve_persona_body(config, storage, engine, agent)
        )
        staging_dir = ctx.workdir / "staging"
        shutil.rmtree(staging_dir, ignore_errors=True)
        staged_skills = _stage_skills(storage, config, agent, staging_dir)
        spec = BundleSpec(
            name=agent.name,
            persona_body=persona_body,
            model_id=agent.model_id,
            skills=staged_skills,
            runtime_image=agent.runtime_image or config.runtime_image,
            vertex_project=config.vertex_project,
            vertex_location=vertex_location_for(config, agent.model_id),
            team=agent.team or "shared",
            group=agent.group_name,
            purpose_tags=decode_tags(agent.purpose_tags),
            cabal_url=config.cabal_url,
            capability=agent.capability,
            colleagues=_colleague_roster(ctx.session, agent),
            memory_replica_bucket=config.memory_replica_bucket,
            liminal_url=config.liminal_url,
            agentgateway_url=config.agentgateway_url,
            archetype=agent.archetype,
            colleague_mode=effective_colleague_mode(agent.colleague_mode),
            # The room's model gateway (kobo#390): on, the model block points
            # at the gateway under the name it serves this entry as.
            models_gateway_url=config.models_gateway_url,
            gateway_model=gateway_model_for(_model_entries(ctx.session), agent.model_id) if gateway_on(config) else None,
        )
        compose_dir = ctx.workdir / "compose"
        shutil.rmtree(compose_dir, ignore_errors=True)
        compose(spec, compose_dir)
        _write_starter_guardrails(compose_dir / "bundle", starter)
        if starter is not None:
            record_starter_rows(ctx.session, agent, starter)
        born = _write_born_switches(ctx, agent, spec.runtime_image, compose_dir / "bundle")
        born.record_on(agent)
        if not agent.skip_baseline and config.skills_repo:
            _stage_baseline_tools(ctx.clients.github, config, compose_dir / "bundle")
        validate_agent_yaml(compose_dir / "bundle")
        # The deploy contract, as a repository agent carries it: the running
        # set reads its env and the Secrets the pod takes from here, and the
        # Secrets tab edits it.
        contract = compose_dir / "gojira.yaml"
        if not contract.exists():
            contract.write_text("{}\n")
        _update_gojira_yaml(contract, agent, config)

        place_agent_folder(config, agent.name, compose_dir)
        # The agent's files, kept by the room as a repository of its own
        # (`kobo_api.room_repos`): what every later read and edit clones. A
        # retry starts it again from this compose, as it does the folder.
        repos = getattr(ctx.clients.github, "room_repos", None)
        if repos is not None:
            repo = room_repos.repo_name(agent.name)
            repos.create_from_dir(repo, compose_dir, delivered=True, session=ctx.session)
            agent.repo_full_name = repo
        # Same fact RepoStep records: what the composed Dockerfile builds on.
        agent.built_runtime_image = spec.runtime_image
        return f"composed into {target}"


class LoadStep:
    """Tell the running set there is a new or changed agent folder (issue
    #207). With `directory_reload_url` set, one POST carrying the agent's
    name and folder; a non-2xx answer fails the step and the retry asks
    again. Without it, a `.ready` marker is written last in the folder, so a
    watcher that keys on the marker never loads a half-written bundle. The
    seam is deliberately this small; ergon decides which side of it to use."""

    name = "load"
    label = "Load into the running set"

    def run(self, ctx: Ctx) -> str:
        return load_agent_folder(ctx.config, ctx.agent.name)


class DirectoryWireStep:
    """WireStep's counterpart for a folder agent: hands the agent what its
    contract names. Today that is the colleague pass, the Secret
    `<name>-cabal` in the agent's namespace, which the pod reads as
    `CABAL_COLLEAGUE_TOKEN`: without it the agent cannot ask a colleague or
    trade for a tool gateway token. Runs after `LoadStep`, because the
    running set makes the namespace the Secret goes into; the pod waits for
    the Secret its contract names and starts once it is there."""

    name = "wire"
    label = "Deploy wiring"

    def run(self, ctx: Ctx) -> str:
        agent, config = ctx.agent, ctx.config
        issued: dict[str, dict[str, str]] = {}
        handed: list[str] = []
        if cabal_enabled(config) and ctx.clients.cabal is not None:
            issued.update(deliver_pass(ctx.clients.kubectl, ctx.clients.cabal, agent, ctx.clients.sero))
            handed.append("colleague pass")
        # The agent's own key for the room's model gateway (kobo#390), the
        # same way and for the same models as WireStep hands a repository agent.
        if gateway_on(config) and ctx.clients.models_gateway is not None:
            issued.update(deliver_models_key(
                ctx.clients, config, agent,
                models=key_models(
                    _offered_entries(ctx.session, config), _integration_rows(ctx.session),
                    _model_entries(ctx.session), agent.model_id, agent.helper_model,
                ),
                acting_email=agent.created_by,
                spend_limit=spend_limits.limit_for(agent, spend_limits.room_limit(ctx.session)),
            ))
            handed.append("model key")
        if not handed:
            return "nothing to hand over"
        # A pod that had already started (a retry, a repair) holds what these
        # just took back: restart it onto the new ones.
        delivery.restart_onto(ctx.clients.kubectl, agent.name, issued)
        return " and ".join(handed) + " delivered"


# --- The contract backend (issue #655): an agent with no repository ----------
#
# A room with no GitHub organization still makes agents. The bundle the
# composer writes is published to the bundle registry, as it is for an agent
# with a repository once the room runs on artifacts (#434), and the deploy
# platform gets the agent's settings as a contract instead of reading them
# from a gojira.yaml in a repository: the room's runtime image, the bundle,
# the memory volume, the model environment, the Secrets the pod reads. The
# platform copies the image, makes the pod's identity (the Vertex role for an
# agent that reaches the model directly) and applies the render; a change to
# the settings is the same contract sent again (`set_contract`), which the
# platform provisions again. Destroy deletes the platform's app
# (`kobo_api.destroy`), which takes the namespace with it.
#
# The platform's app row is the record: `agent.gojira_app_id`, as for every
# deployed agent, and no `repo_full_name`.

COMPOSE_DIR = "compose"
"""Where a run composes a contract agent's files under its workdir."""


def composed_bundle_dir(ctx: Ctx) -> Path:
    """The bundle this pipeline run composed, for a step after the compose
    that reads a file from it (the agent's card). A retry that starts after
    the compose, on a pod that lost the workdir, has nothing to read here and
    says so."""
    bundle_dir = ctx.workdir / COMPOSE_DIR / "bundle"
    if not bundle_dir.is_dir():
        raise RuntimeError(
            f"{ctx.agent.name}'s composed files are not on this pod any more; retry from the compose step"
        )
    return bundle_dir


def agent_contract(agent: Agent, config: Config, *, secrets_from: list[str] | None = None) -> str:
    """The settings the deploy platform runs a contract agent from: what
    `_update_gojira_yaml` writes into a repository's gojira.yaml, as the text
    the platform's API takes. `secrets_from` names the Secrets the pod must
    have (the colleague pass, the model gateway key), delivered before the
    contract that names them is sent. The pod's identity is the platform's to
    make, so the contract asks for the model role instead of naming an
    account, and the platform names the pod's service account itself."""
    data: dict = {
        "app": agent.name,
        "class": WORKLOAD_CLASS_AGENT,
        "image": agent.runtime_image or config.runtime_image,
        "bundle_image": delivery.bundle_artifact(config.bundle_registry, agent.name),
    }
    _set_service_account_and_model_env(data, agent, config)
    data.pop("service_account")
    data["env"] = {
        **delivery.runtime_env(agent.name, registry=config.bundle_registry, replica_bucket=config.memory_replica_bucket),
        **data["env"],
    }
    if not gateway_on(config):
        data["identity"] = {"gcp_roles": [MODEL_ACCESS_ROLE]}
    data["data_mount"] = {"pvc": f"agent-{agent.name}-techne", "path": "/techne", "fs_group": TECHNE_FS_GROUP}
    if secrets_from:
        data["secrets_from"] = list(secrets_from)
    data["secrets_from_optional"] = delivery.optional_secrets(agent.name)
    if config.agentgateway_url:
        wire_gateway_token(data)
    return yaml.safe_dump(data, sort_keys=False)


def contract_base_files(agent: Agent) -> dict[str, str]:
    """The files beside the contract: the memory volume's claim, which the
    platform applies with its render and never writes itself."""
    return {"pvc.yaml": PVC_YAML_TEMPLATE.format(name=agent.name)}


class ComposeBundleStep:
    """RepoStep's counterpart for the contract backend: compose the same
    bundle RepoStep would push, validate it, publish it to the bundle
    registry under the agent's pointer. Nothing is created on GitHub."""

    name = "compose"
    label = "Compose the agent"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        storage = ctx.clients.storage
        engine = ctx.session.get_bind()

        persona_body, starter = _born_persona_and_rules(
            config, _resolve_persona_body(config, storage, engine, agent)
        )
        staging_dir = ctx.workdir / "staging"
        shutil.rmtree(staging_dir, ignore_errors=True)
        staged_skills = _stage_skills(storage, config, agent, staging_dir)
        spec = BundleSpec(
            name=agent.name,
            persona_body=persona_body,
            model_id=agent.model_id,
            skills=staged_skills,
            runtime_image=agent.runtime_image or config.runtime_image,
            vertex_project=config.vertex_project,
            vertex_location=vertex_location_for(config, agent.model_id),
            team=agent.team or "shared",
            group=agent.group_name,
            purpose_tags=decode_tags(agent.purpose_tags),
            cabal_url=config.cabal_url,
            capability=agent.capability,
            colleagues=_colleague_roster(ctx.session, agent),
            memory_replica_bucket=config.memory_replica_bucket,
            liminal_url=config.liminal_url,
            archetype=agent.archetype,
            colleague_mode=effective_colleague_mode(agent.colleague_mode),
            models_gateway_url=config.models_gateway_url,
            gateway_model=gateway_model_for(_model_entries(ctx.session), agent.model_id) if gateway_on(config) else None,
            bundle_artifact=delivery.bundle_artifact(config.bundle_registry, agent.name),
        )
        compose_dir = ctx.workdir / COMPOSE_DIR
        shutil.rmtree(compose_dir, ignore_errors=True)
        compose(spec, compose_dir)
        _write_starter_guardrails(compose_dir / "bundle", starter)
        # Born as RepoStep's agents are (memory, asking a person, a bounded
        # long task), each where the room can read it off the runtime.
        born_with_memory = takes_memory_by_default(agent, spec.runtime_image)
        born_people = people_for(ctx.session, agent, spec.runtime_image) if born_with_memory else None
        if born_with_memory:
            update_agent_yaml_memory(compose_dir / "bundle", on=True, people=born_people)
        born_asking = may_ask(agent, spec.runtime_image)
        if born_asking:
            update_agent_yaml_ask(compose_dir / "bundle", on=True)
        born_bounded = context_use.plan_for(
            agent, context_use.room_percent(ctx.session),
            context_use.read_sizes(ctx.session, config, ctx.clients), runtime_image=spec.runtime_image,
        ).limits
        if born_bounded is not None:
            update_agent_yaml_context(compose_dir / "bundle", limits=born_bounded)
        born_helper = helper_model.born_with(ctx.session, config, agent, spec.runtime_image)
        if born_helper is not None:
            update_agent_yaml_helper(compose_dir / "bundle", model=born_helper)
        elif agent.helper_model:
            agent.helper_model, agent.helper_model_custom = None, False
        born_on_demand = tools_on_demand.born(compose_dir / "bundle", agent, spec.runtime_image)
        if not agent.skip_baseline and config.skills_repo:
            _stage_baseline_tools(ctx.clients.github, config, compose_dir / "bundle")
        validate_agent_yaml(compose_dir / "bundle")

        agent.built_runtime_image = spec.runtime_image
        agent.memory_on = born_with_memory
        agent.asks_people = born_asking
        agent.context_written = context_use.record(born_bounded)
        agent.tools_on_demand_written = born_on_demand
        if born_people is not None:
            agent.memory_people = people_record(born_people)
        if starter is not None:
            record_starter_rows(ctx.session, agent, starter)
        ctx.session.commit()

        pointer = delivery.publish_tree(compose_dir, agent.name)
        # The agent's files, kept by the room as a repository of its own
        # (`kobo_api.room_repos`): what every later read and edit clones, and
        # whose push publishes the bundle again (issue #685). Delivered: this
        # step just published the same tree.
        repos = getattr(ctx.clients.github, "room_repos", None)
        if repos is not None:
            repo = room_repos.repo_name(agent.name)
            repos.create_from_dir(repo, compose_dir, delivered=True, session=ctx.session)
            agent.repo_full_name = repo
        return f"published {pointer}"


def _wait_leaving_failed(gojira, app_id: int) -> None:
    """After a run was asked for again, the platform's row can still read the
    old run's terminal `failed` for a poll (the read-after-write race
    OnboardStep absorbs); give the new run a bounded moment to show."""
    for grace_poll in range(ONBOARD_REPROVISION_GRACE_POLLS):
        if gojira.app_status(app_id).get("status") != "failed":
            return
        if grace_poll < ONBOARD_REPROVISION_GRACE_POLLS - 1:
            _sleep(POLL_INTERVAL_S)
    raise RuntimeError(
        f"gojira app {app_id} is still 'failed' after its settings were sent again and "
        f"{ONBOARD_REPROVISION_GRACE_POLLS} poll(s) of grace — the platform did not start the run"
    )


class ContractStep:
    """OnboardStep's counterpart for the contract backend: send the agent's
    settings to the deploy platform as a contract and wait for it to reach
    `active`. The resume rules are OnboardStep's: a conflict with an app the
    room never recorded is adopted only when the platform holds one under
    this exact name with no repository; a recorded app stuck in `failed` is
    sent its settings again, which runs the platform's provision again."""

    name = "onboard"
    label = "Deployment setup"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        gojira = ctx.clients.gojira
        contract = agent_contract(agent, config)
        base_files = contract_base_files(agent)

        try:
            app_id = gojira.create_contract_app(
                name=agent.name, contract=contract, base_files=base_files,
                cluster=config.gojira_cluster, namespace=agent.name,
            )
        except GojiraConflict as exc:
            if agent.gojira_app_id is None:
                found = gojira.find_contract_app(name=agent.name)
                if found is None:
                    raise RuntimeError(
                        f"the deploy platform already has an app named {agent.name!r} that is not "
                        f"the room's to adopt: {exc}"
                    ) from exc
                log.info("onboard: adopting platform app %s for agent %s (a prior run created it "
                         "and did not record it)", found, agent.name)
                agent.gojira_app_id = found
                ctx.session.commit()
            app_id = agent.gojira_app_id
            if gojira.app_status(app_id).get("status") == "failed":
                gojira.set_contract(app_id, contract=contract, base_files=base_files)
                _wait_leaving_failed(gojira, app_id)
        else:
            agent.gojira_app_id = app_id
            # Committed now: `_wait_active` runs for minutes, and a crash inside
            # it must not forget the id.
            ctx.session.commit()

        return _wait_active(ctx, app_id)


class ContractWireStep:
    """WireStep's counterpart for the contract backend. The Secrets the pod
    must have are delivered into its namespace first (the colleague pass
    when the switchboard is on, the model gateway key when the gateway is),
    then the contract naming them is sent, and the platform's provision
    rolls the agent onto them. The namespace exists by now: ContractStep
    waited for the platform's first deploy. A room with neither has nothing
    to wire and only confirms the app is active."""

    name = "wire"
    label = "Deploy wiring"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        gojira = ctx.clients.gojira
        secrets_from: list[str] = []
        if cabal_enabled(config) and ctx.clients.cabal is not None:
            deliver_pass(ctx.clients.kubectl, ctx.clients.cabal, agent, ctx.clients.sero)
            secrets_from.append(f"{agent.name}-cabal")
        if gateway_on(config) and ctx.clients.models_gateway is not None:
            deliver_models_key(
                ctx.clients, config, agent,
                models=key_models(
                    _offered_entries(ctx.session, config), _integration_rows(ctx.session),
                    _model_entries(ctx.session), agent.model_id, agent.helper_model,
                ),
                acting_email=agent.created_by,
                spend_limit=spend_limits.limit_for(agent, spend_limits.room_limit(ctx.session)),
            )
            secrets_from.append(models_secret_name(agent.name))
        if not secrets_from:
            _wait_active(ctx, agent.gojira_app_id)
            return "nothing to wire; app active"
        gojira.set_contract(agent.gojira_app_id, contract=agent_contract(agent, config, secrets_from=secrets_from))
        _wait_leaving_active(gojira, agent.gojira_app_id)
        return _wait_active(ctx, agent.gojira_app_id)


def resend_contract(agent: Agent, config: Config, clients) -> None:
    """Send a contract agent's contract to the deploy platform again, as the
    room would write it today, naming the Secrets `ContractWireStep` delivered
    at birth and delivering none again. For a setting the contract gained
    after the agent was made (its token for the room's tool gateway,
    `kobo_api.gateway_block`). The platform provisions in the background;
    nothing here waits for it. Raises ClientError when the agent has no app
    or the platform refuses."""
    gojira = getattr(clients, "gojira", None)
    if gojira is None or agent.gojira_app_id is None:
        raise ClientError(f"no deploy platform app to send {agent.name}'s contract to")
    secrets_from: list[str] = []
    if cabal_enabled(config) and getattr(clients, "cabal", None) is not None:
        secrets_from.append(f"{agent.name}-cabal")
    if gateway_on(config) and getattr(clients, "models_gateway", None) is not None:
        secrets_from.append(models_secret_name(agent.name))
    gojira.set_contract(
        agent.gojira_app_id, contract=agent_contract(agent, config, secrets_from=secrets_from or None)
    )


def _wait_leaving_active(gojira, app_id: int) -> None:
    """After a contract is sent, the platform provisions in the background and
    its row can still read the last run's `active` for a moment. Wait a
    bounded moment for the new run to show, so the wait that follows is on
    it and not on the run before; a platform that marks the row at once
    costs this nothing. Never raises: a run too quick to catch is a run that
    finished."""
    for grace_poll in range(ONBOARD_REPROVISION_GRACE_POLLS):
        if gojira.app_status(app_id).get("status") != "active":
            return
        if grace_poll < ONBOARD_REPROVISION_GRACE_POLLS - 1:
            _sleep(POLL_INTERVAL_S)


class ConnectStep:
    """RepoStep's counterpart for an agent the room did not build: checks
    that the repository the route recorded is one this room may work with,
    and creates nothing at all.

    Two checks, in the order a person would make them. The organisation
    first, because the room holds one GitHub App installation and cannot
    reach outside it -- a repository elsewhere is not "missing", it is out
    of scope, and saying so is more useful than a not-found. Then whether
    the App can actually see the repository, which is one answer for "the
    name is wrong" and "nobody granted the room access": from here the two
    are genuinely indistinguishable (`repo_exists` collapses 403 and 404
    alike, as `gh` itself largely does), so the message names both.

    Both messages land verbatim on `AgentStep.error`, which any viewer of
    the agent can read -- so they carry the repository name and nothing
    else, never a client's own error text.
    """

    name = "connect"
    label = "Repository connected"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        org = ctx.config.github_org
        repo = agent.repo_full_name or ""

        if not repo:
            raise RuntimeError("no repository is recorded for this agent. Connect it again")

        # One owner, one name, and nothing in either that would address
        # something else once this value reaches a `gh api` path or a URL.
        # The same rule the connect scan applies before the row exists
        # (`kobo_api.repo_name`), shared rather than restated: a shape the
        # scan accepted and this refused would fail a provision halfway
        # through, for a reason the caller was already told was fine.
        parts = split_repo(repo)
        if parts is None:
            raise RuntimeError(
                f"{repo} does not look like a repository name. Give the owner and "
                f"the repository name, like {org}/example"
            )

        # Case-insensitive, as GitHub itself is.
        if parts[0].lower() != org.lower():
            raise RuntimeError(
                f"{repo} is not in {org}. This room can only connect repositories "
                f"in {org}."
            )

        if not ctx.clients.github.repo_exists(repo):
            raise RuntimeError(
                f"{repo} could not be reached. Check the name, and that this room "
                "has been given access to it."
            )

        return f"connected {repo}"


class AvatarStep:
    """A face at birth: paints the agent's picture and pushes it to its
    just-created repo, the same sequence as `kobo_api.main.generate_avatar`
    (the persona-description lookup, `kobo_api.avatars.paint_portrait` with
    its `AVATAR_MAX_BYTES` cap, `set_avatar`, and `cache_portrait` on the
    row) -- the one difference being what happens when something goes wrong.

    Always a picture (2026-11-20): `kobo_api.avatars.paint_portrait` tries
    the persona prompt with the agent's name, then without it (a famous name
    invites a refusal), and draws a placeholder when neither paints or there
    is no image backend, so no failure of the image model leaves an agent
    faceless. A placeholder is the room's stand-in and stays in the room;
    only a painted picture is pushed to the agent's repository, and a push
    that fails still leaves the room showing it. The one failure left,
    keeping the picture on the row, raises `StepSkipped`: a picture is never
    a reason to leave an otherwise-healthy agent stuck in FAILED. A persona-
    description or purpose-tags lookup failure degrades quietly to a
    generic, tag-free prompt, as before.
    `StepSkipped` is exactly what keeps this best-effort: `kobo_api.
    provisioner._run_pipeline_body` records that as SKIPPED, not FAILED,
    and -- unlike a real failure -- moves straight on to the next step
    rather than aborting the rest of the pipeline.

    Idempotent resume, belt-and-suspenders: a picture already on the row
    (`kobo_api.avatars.has_picture`: this step already ran on a prior
    attempt, or a human already generated/uploaded one via the routes above
    before this ever got a turn) short-circuits to `StepSkipped` before
    touching the image model or the repo at all -- the engine's own DONE/SKIPPED
    resume check (`_get_or_create_step`) already prevents a second run of
    this exact step, but checking the agent's own state here too means a
    stray re-invocation can never overwrite a picture that's already there.
    """

    name = "avatar"
    label = "Paint the portrait"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent

        # Never the picture itself: it is deferred, a megabyte to load just
        # to learn it is there.
        if has_picture(ctx.session, agent):
            raise StepSkipped("agent already has a picture")

        # Same catalog-lookup-by-persona-id idiom as `generate_avatar`'s own
        # (kobo_api.main), with the same id-derived fallback for a persona
        # that's since been removed from the catalog. Unlike that route,
        # this never calls `_maybe_refresh_catalogs` first -- that's an
        # app-level TTL/background-thread concern this step has no `app` to
        # reach, and a stale or empty catalog here just means the honest
        # generic fallback below, never a reason to skip the picture
        # entirely.
        #
        # Wrapped broader than just the "not in the catalog" branch below:
        # `get_entry` itself can raise (a catalog/search backend hiccup),
        # and `decode_tags` raises on a malformed `purpose_tags` column --
        # either one, left unguarded, would propagate straight out of this
        # step and into `_run_pipeline_body`'s generic FAILED branch
        # (kobo_api.provisioner), turning a picture problem into a raw
        # exception on the whole agent. Both degrade to the exact same
        # generic, tag-free prompt a plain unresolved persona already falls
        # back to.
        # A connected agent has no persona row to describe -- its character
        # is its own code, which the room has not read -- so its prompt is
        # built from what the room does know: the name it was given here and
        # the purpose its owner wrote down. That is also its fallback, so
        # the guard below covers both kinds without a second one.
        connected = is_connected(agent)
        generic_description = (
            f"an agent named {agent.name}" if connected else f"A {agent.persona} agent."
        )

        engine = ctx.session.get_bind()
        try:
            persona_description = generic_description
            if not connected:
                persona_entry = get_entry(engine, "persona", agent.persona, team=None)
                if persona_entry is not None:
                    persona_description = persona_entry.description
                else:
                    log.warning(
                        "persona %r not in the catalog, using generic text for avatar prompt",
                        agent.persona,
                    )
            tags = decode_tags(agent.purpose_tags)
        except Exception as exc:  # noqa: BLE001 -- degrade to the generic fallback, never fail the agent
            log.warning(
                "avatar step %s for %s: %s", "persona/tags lookup", agent.name, exc
            )
            persona_description = generic_description
            tags = []

        return self._generate_and_store(ctx, persona_description, tags)

    def _generate_and_store(
        self, ctx: Ctx, persona_description: str, tags: list[str]
    ) -> str:
        """Paint the picture (or draw the placeholder), keep it on the row, and
        -- only for a painted picture of an agent whose repo the room owns --
        commit it into the bundle.

        A connected repo belongs to its team and the room never pushes to it,
        so the room's own copy is the whole of it there. A placeholder is
        never pushed either: it stands in until someone paints a face.
        """
        agent = ctx.agent
        clients = ctx.clients

        painted = paint_portrait(
            clients.image,
            name=agent.name,
            description=persona_description,
            tags=tags,
            max_bytes=AVATAR_MAX_BYTES,
        )

        sha: str | None = None
        if owns_repo(agent) and painted.how != PLACEHOLDER:
            try:
                sha = set_avatar(clients.github, repo=agent.repo_full_name, png=painted.png)
            except Exception as exc:  # noqa: BLE001 -- the room still shows it
                # The fixed, generic outcome below, never `str(exc)`: a push
                # error can carry a whole git command line and its stderr,
                # and a step's result is shown to any viewer.
                log.warning("avatar step %s for %s: %s", "save", agent.name, exc)

        # No explicit commit here: `_run_pipeline_body` (kobo_api.
        # provisioner) commits the session right after every step's `run`
        # returns, so this rides that same commit. A second commit here bought
        # nothing on the happy path and, on failure, poisoned the session for
        # good, so the provisioner's own FAILED-branch commit raised instead of
        # recording this step's honest `StepSkipped`.
        try:
            cache_portrait(agent, painted.png)
        except Exception as exc:
            ctx.session.rollback()
            log.warning("avatar step %s for %s: %s", "keep", agent.name, exc)
            raise StepSkipped("couldn't save the picture") from exc

        if painted.how == PLACEHOLDER:
            return "no picture could be painted, so it has a placeholder; New face on its page tries again"
        if sha is None:
            return "painted a portrait" + ("; its repository copy didn't save" if owns_repo(agent) else "")
        return f"painted a portrait ({sha})"


def _setup_pr_waiting(status_payload: dict) -> StepWaiting:
    """The sentence a connected agent parks on when the platform's setup
    pull request is left for a person, its link included when the platform
    names one. One wording for every step that can find the agent there."""
    url = status_payload.get("setup_pr_url") or ""
    where = f": {url}." if url else "."
    return StepWaiting(
        "The deploy service could not merge its setup pull request"
        f"{where} Someone who can merge in this repository has to. The "
        "room resumes on its own once it is merged."
    )


def _wait_active(ctx: Ctx, app_id: int) -> str:
    """Poll `ctx.clients.gojira.app_status(app_id)` every `POLL_INTERVAL_S` up
    to `POLL_TIMEOUT_S` until it reports `active`; raise on `failed` (naming
    the failed steps) or on exhausting every poll without either.

    Shared by OnboardStep (after its create_app/conflict resolution) and
    WireStep (after a reprovision triggered by a pushed contract change) —
    both wait on the exact same gojira state machine, just reached by a
    different trigger.
    """
    gojira = ctx.clients.gojira
    max_polls = POLL_TIMEOUT_S // POLL_INTERVAL_S
    status_payload: dict = {}
    for poll_count in range(max_polls):
        status_payload = gojira.app_status(app_id)
        status = status_payload.get("status")

        if status == "active":
            return f"gojira app {app_id} active"

        if status == "awaiting_pr" and is_connected(ctx.agent):
            # The platform ended its run with the setup pull request still
            # open: GitHub refused the merge (a branch rule), or the
            # platform predates the hand-over and found deploy files a
            # person wrote. Somebody merges it at their own pace, which is
            # not a failure and not something a poll budget should decide.
            # A composed agent never parks here: for the room's own
            # repositories `awaiting_pr` is only ever a moment on the way
            # to `active`, and the loop keeps polling.
            raise _setup_pr_waiting(status_payload)

        if status == "failed":
            failed_names = [
                step["name"]
                for step in status_payload.get("steps", [])
                if step.get("status") == "failed"
            ]
            names = ", ".join(failed_names) if failed_names else "unknown"
            raise RuntimeError(
                f"gojira provisioning failed for app {app_id}: failed steps: {names}"
            )

        # Only sleep if another poll will follow
        if poll_count < max_polls - 1:
            _sleep(POLL_INTERVAL_S)

    raise RuntimeError(
        f"timed out waiting for gojira app {app_id} to become active after "
        f"{POLL_TIMEOUT_S}s (last status: {status_payload.get('status')!r})"
    )


# The deploy platform's ordinary workload class: one HTTP port, probed.
# Every composed agent runs the room's one runtime, which always serves
# that, so this is what they have always been onboarded as.
WORKLOAD_CLASS_AGENT = "agent"

# What the room says when a connected agent asks to run with no HTTP port
# and this deployment's platform has no class for that. Worded identically
# to the connect route's own refusal (connected-agents design 2026-09-21):
# it is the same fact, and a person reading it on a step should not have to
# work out that it is the same one.
HEADLESS_UNAVAILABLE = "agents with no HTTP port are not available in this room yet"


def _workload_class_for(agent: Agent, config: Config) -> str:
    """Which class the deploy platform should run this agent under.

    Only a connected agent can bring something that serves no HTTP port, and
    only then does this differ from the ordinary class. The headless class is
    named by the deployment rather than hardcoded, and an empty name means
    the platform here does not offer one -- so the room says so plainly
    instead of handing the platform a blank class and letting it answer.
    """
    if not is_connected(agent) or agent.run_mode != RUN_MODE_HEADLESS:
        return WORKLOAD_CLASS_AGENT
    if not config.connected_headless_class:
        raise RuntimeError(HEADLESS_UNAVAILABLE)
    return config.connected_headless_class


class OnboardStep:
    """Connects the pushed repo to gojira and waits for it to reach `active`."""

    name = "onboard"
    label = "Deployment setup"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        gojira = ctx.clients.gojira
        workload_class = _workload_class_for(agent, config)

        try:
            app_id = gojira.create_app(
                name=agent.name,
                repo_full_name=agent.repo_full_name,
                cluster=config.gojira_cluster,
                namespace=agent.name,
                workload_class=workload_class,
                # Nobody is asked to merge the setup PR, for either kind.
                # The room's own repository has nothing to review; a
                # connected one was handed over when it was connected
                # (owner ruling 2026-11-16), and the room says so.
                auto_merge_setup_pr=True,
                handed_over=is_connected(agent),
                # One pull request, not two: what the room would otherwise
                # propose afterwards rides in that same one.
                seed=connected_seed(agent, config) if is_connected(agent) else None,
            )
        except GojiraConflict as exc:
            if agent.gojira_app_id is None:
                # A conflict with nothing recorded: either the platform holds
                # an app for this repository that kobo never made, or a prior
                # run's `create_app` returned and the process died before the
                # commit (issue #201). The repository is the room's own
                # (RepoStep made it, or connect recorded it), so an app the
                # platform holds under this exact name AND repository is the
                # room's, and adopting it is the resume. Anything else is
                # still refused: there is no id to poll and no proof it is ours.
                found = gojira.find_app(name=agent.name, repo_full_name=agent.repo_full_name)
                if found is None:
                    raise RuntimeError(
                        f"gojira already has an app connected for "
                        f"{agent.repo_full_name!r}, but no app id is recorded for "
                        f"agent {agent.name!r} to resume from: {exc}"
                    ) from exc
                log.info(
                    "onboard: adopting platform app %s for agent %s (a prior run "
                    "created it and did not record it)", found, agent.name,
                )
                agent.gojira_app_id = found
                ctx.session.commit()
            # Idempotent resume: a prior attempt's create_app already
            # succeeded and its id was recorded (persisted alongside that
            # attempt's FAILED step row, since the engine commits every
            # dirty attribute on the agent when it records a step failure).
            # This retry's create_app call re-hits the same repo and gojira
            # reports the conflict; trust the id we already have and just
            # keep polling it.
            app_id = agent.gojira_app_id
            # Live-incident fix: a conflict-resume alone can't recover from a
            # platform-side provisioning failure (e.g. an environmental
            # kubectl outage during the original attempt). create_app's
            # conflict only says the app already exists — it says nothing
            # about whether gojira's own provisioning of it ever succeeded.
            # If the id we're resuming onto is stuck in gojira's terminal
            # `failed` state, just polling would read that same stale
            # failure straight back and raise immediately, and nothing would
            # ever tell gojira to actually retry — the product Retry could
            # never converge, even after an operator fixes the environment.
            # So: check gojira's live status here and, if it's failed,
            # re-kick it via reprovision() before waiting — the same call
            # WireStep already makes for its own reprovision trigger. Any
            # other status (provisioning/queued/active) means gojira is
            # already converging or done on its own; keep today's behavior
            # and just wait.
            if gojira.app_status(app_id).get("status") == "failed":
                gojira.reprovision(app_id, handed_over=is_connected(agent))
                # Live-incident fix #2: reprovision() being *accepted* is not
                # the same thing as the platform's status row having been
                # *updated* yet — live, gojira started the new run ~2s later,
                # but this step's very next read landed in the window before
                # that run flipped the row, and saw the OLD run's terminal
                # `failed` (with its now-irrelevant failed-steps detail)
                # straight back, raising immediately even though the rerun
                # was genuinely underway. This is a plain read-after-write
                # race — the same class of lag BuildStep already learned to
                # absorb on CI-run reads (P1c's stale-rerun grace) — so the
                # lesson applies here too: a write that's just been accepted
                # deserves a bounded grace period before a read that
                # contradicts it is trusted. Poll here, locally, until the
                # status actually leaves "failed" (or the small dedicated
                # budget above runs out); only then hand off to
                # `_wait_active`, whose own failed-means-failed semantic is
                # correct for every other caller and must NOT be loosened to
                # accommodate this — the grace belongs only to the moment
                # right after a reprovision kick.
                for grace_poll in range(ONBOARD_REPROVISION_GRACE_POLLS):
                    status = gojira.app_status(app_id).get("status")
                    if status != "failed":
                        break
                    if grace_poll < ONBOARD_REPROVISION_GRACE_POLLS - 1:
                        _sleep(POLL_INTERVAL_S)
                else:
                    raise RuntimeError(
                        f"gojira app {app_id} is still 'failed' after "
                        f"reprovision() was accepted and "
                        f"{ONBOARD_REPROVISION_GRACE_POLLS} poll(s) of grace — "
                        "the platform did not start the requested rerun for "
                        f"app {app_id}"
                    )
        else:
            agent.gojira_app_id = app_id
            # Committed now, not at the end of the step: `_wait_active` below
            # runs for minutes, and a crash inside it must not forget the id.
            ctx.session.commit()

        try:
            return _wait_active(ctx, app_id)
        except StepWaiting:
            # Parked on a merge the platform could not make itself. With the
            # seed that request names the Secrets the room delivers, so they
            # are delivered now and a merge starts an agent that finds them.
            # Only what is missing: a Retry while parked takes nothing back.
            # A delivery that fails must not turn this wait into a failure
            # (nothing resumes a failed agent when somebody merges): the
            # wiring step runs after the merge and delivers what is missing.
            try:
                deliver_connected_identity(ctx.session, ctx.clients, config, agent, only_missing=True)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "onboard: %s's Secrets were not delivered while its setup request waits (%s); "
                    "the wiring step delivers them after the merge", agent.name, type(exc).__name__,
                )
            raise


OWN_REPOSITORY_NOTE = "its own repository, granted at create"
"""The note on the permission request the room files for a new agent's own
repository (owner ruling 2026-11-02: every agent reads its own repository)."""


class AccessStep:
    """Grants the agent's GSA workload identity, model access (group
    membership, or the Vertex role directly when the room has no group),
    (resilience arc, Task 14) write access to its own agent-memory replica
    prefix when the room has one configured, and, with the permission
    service on and GitHub connected, Read on its own repository (`_own_repository`).

    An agent whose pod does not run as its Google account
    (`cloud_identity.runs_direct`, bab issue 93) gets the same things by
    another road: the account is made but bound to nothing, the permission
    service is allowed to ask for tokens through it, it joins the room's
    agents group, and the memory prefix is granted to the agent's Kubernetes
    identity itself."""

    name = "access"
    label = "Access"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        cloud = ctx.clients.cloud

        gsa_name = f"agent-{agent.name}"
        email = cloud.ensure_gsa(gsa_name)
        if runs_direct(agent):
            # Nothing runs as the account, so no workload identity binding:
            # that binding is exactly what would let the pod ask for a
            # connection's token itself. `runs_as` is the pod's own identity.
            runs_as = cloud.workload_principal(agent.name, gsa_name)
            if config.bab_service_account:
                cloud.allow_token_creator(email, config.bab_service_account)
            if config.agents_group:
                cloud.add_to_group(email, config.agents_group)
        else:
            cloud.bind_workload_identity(email, namespace=agent.name, ksa=gsa_name)
            runs_as = email
        # Model access: through the org's group where there is one (what a
        # Workspace org has: one grant on the group, every agent joins it),
        # or granted on the Vertex project directly where there is not — a
        # personal GCP project has no Cloud Identity and no groups to join,
        # and this step used to fail there on the first agent (the tenish
        # dogfood, 2026-10-01).
        # With the room's model gateway on (kobo#390) the agent reaches its
        # model through the gateway, whose own identity holds the Vertex
        # role, so nothing is granted to the agent for models.
        if gateway_on(config):
            granted = "model access through the room's model gateway"
        elif config.model_group and not runs_direct(agent):
            cloud.add_to_group(email, config.model_group)
            granted = f"granted model access to {email}"
        else:
            # Also a direct agent in a room whose gateway was turned off
            # after it was born: a Kubernetes identity cannot join a group.
            cloud.grant_model_access(runs_as, config.vertex_project)
            granted = f"granted model access to {runs_as}"
        # Connected agents get no memory prefix (design 2026-09-21): the
        # room replicates the memory its OWN runtime keeps, and it has not
        # read a team's code, so it has nothing to say about whether that
        # code keeps any or where. Identity and model access above are
        # unchanged -- those are the room's to grant either way.
        if config.memory_replica_bucket and not is_connected(agent):
            # Agent memory replication (Task 14): write access to THIS
            # agent's own prefix and nothing wider -- the same per-agent
            # namespace (`{agent.name}/`) `kobo_api.composer._litestream_
            # config` targets, so the entrypoint's litestream process can
            # actually write what it's configured to replicate to, and
            # never anything outside its own agent's namespace.
            cloud.grant_bucket_prefix_write(
                runs_as, config.memory_replica_bucket, f"{agent.name}/"
            )
        return granted + self._own_repository(ctx)

    @staticmethod
    def _own_repository(ctx: Ctx) -> str:
        """Every agent reads its own repository on GitHub (owner ruling
        2026-11-02): with the permission service on and GitHub connected, the
        room writes the agent's repository set as its one repository and files
        and approves a Read request on it as itself
        (`github_access.own_repository_default`; the service lets the room
        decide that one request since 0.4.23, kobo#476). Read is the one level
        that stands until revoked, so it is the one level that works as a
        default; the owner adds repositories or raises the level on the Access
        tab, and a set already picked stands. The gateway grant follows at
        once; the bundle's allow entry for the lane goes in with the wiring
        step's commit (`WireStep`). Best effort: a refusal is a clause in the
        step's sentence, never a failed create, and a service that will not
        let the room decide leaves the request for a reviewer and says so.
        Returns a clause for the sentence, or "" when there is nothing to say."""
        agent = ctx.agent
        bab = getattr(ctx.clients, "bab", None)
        if bab is None or not agent.repo_full_name:
            return ""
        try:
            conn = github_access.connection(bab, BAB_ROOM_ACTOR, ctx.session)
            if conn is None:
                return "; GitHub is not connected, so its own repository is not granted"
            cid = github_access.own_repository_default(bab, conn, agent.name, agent.repo_full_name, OWN_REPOSITORY_NOTE)
            if cid is None:
                return ""
            lane = gateway_lane.follow(ctx.session, ctx.clients, bab, agent_name=agent.name, actor=BAB_ROOM_ACTOR)
        except github_access.DefaultWaits as exc:
            log.warning("own repository for %s: the room could not allow its own request: %s", agent.name, exc)
            return "; reading its own repository on GitHub waits for a reviewer"
        except ClientError as exc:
            log.warning("own repository for %s not granted on GitHub: %s", agent.name, exc)
            return f"; its own repository could not be granted on GitHub: {exc}"
        audit.record(
            ctx.session, action="access.default", target_kind="agent", target_id=agent.name, agent_name=agent.name,
            actor=audit.ROOM_ACTOR, source=audit.SOURCE_ROOM,
            detail={"integration": cid, "repositories": [agent.repo_full_name], "permission": github_access.REPOS_READ,
                    "gateway_lane": lane},
            summary=f"the room granted {agent.name} Read on its own repository {agent.repo_full_name}",
        )
        return "; reads its own repository on GitHub"


# --- WireStep: app-authored manifests, the P0 kustomization-registration gotcha ----

# App-authored (i.e. kobo-authored, not gojira-generated) k8s manifests.
# Both carry the "App-authored (preserved by the generator)" header for the
# same reason the real agent-hello repo's serviceaccount.yaml does: it's the
# human-readable signal, on top of the kustomization registration itself,
# that gojira's generator will never overwrite or drop these two files.
# The service account file itself has two shapes, one per way an agent is
# known to Google Cloud: `kobo_api.cloud_identity.service_account_manifest`.

PVC_YAML_TEMPLATE = """\
# App-authored (preserved by the generator): the agent's memory volume.
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {{name: agent-{name}-techne, namespace: {name}}}
spec:
  accessModes: [ReadWriteOnce]
  resources: {{requests: {{storage: 1Gi}}}}
"""

# uid of the runtime image's `agent` user (the 2026-08-01 P0 foundations plan's
# Dockerfile creates it) — the PVC mount needs
# fsGroup set to this so the seeder can actually write techne.db under /techne.
TECHNE_FS_GROUP = 10001


def _register_resources(kustomization_path, resource_names: list[str]) -> None:
    """Append each of `resource_names` to `kustomization_path`'s `resources`
    list if not already present, then dump the whole file back.

    This is the one atomic step that makes an app-authored manifest actually
    take effect: gojira's generator *preserves* existing kustomization
    entries, it does not discover files on disk by scanning the directory —
    a manifest written without a matching entry here is silently never
    applied. Parses and re-dumps rather than regenerating the file outright,
    so any other entries (gojira's own generated resources, or a prior
    app-authored one) survive untouched. Idempotent: re-registering an
    already-present name is a no-op, so re-running this step never produces
    duplicate entries.
    """
    data = yaml.safe_load(kustomization_path.read_text()) or {}
    resources = list(data.get("resources", []))
    for resource_name in resource_names:
        if resource_name not in resources:
            resources.append(resource_name)
    if resources == data.get("resources", []):
        # Already registered: leave the bytes alone. Re-dumping would strip
        # the generator's comments and re-indent its lists, and
        # ConnectedWireStep reads any byte change as wiring to propose
        # (tenishai/kobo#123 item 11, the wire loop).
        return
    data["resources"] = resources
    kustomization_path.write_text(yaml.safe_dump(data, sort_keys=False))


def _append_secrets_from(data: dict, entry: str) -> None:
    """Append `entry` to `data`'s `secrets_from` list if it isn't already
    there, never replacing whatever else is already in the list —
    `secrets_from` is a generator field the deploy platform reads to build
    the Deployment's `envFrom`.

    Generic over the entry name — unlike `kobo_api.slack_setup._update_
    gojira_secrets_from` (that module's own hardcoded-suffix sibling, for
    its own standalone clone/edit/push flow outside this file) — so this
    version can fold into the SAME `gojira.yaml` write `_update_gojira_yaml`
    below already makes, for the colleague-pass secret (Task 3/B3), rather
    than round-tripping the file a second time the way `wire_slack` does for
    its own `{name}-slack` entry.
    """
    secrets_from = data.get("secrets_from", [])
    if entry not in secrets_from:
        secrets_from.append(entry)
    data["secrets_from"] = secrets_from


def _allow_held_lanes(ctx: Ctx, clone_dir: Path) -> None:
    """The tools a permission the agent already holds earns (kobo#365 lanes;
    its own repository since `AccessStep._own_repository`) ride the bundle
    from birth: their allow entries go into `bundle/agent.yaml` here, in the
    wiring commit, instead of as a second commit and rebuild once the agent is
    Ready (`gateway_lane.sync_allow` skips an agent that is not Ready yet). A
    permission service that cannot be read, or a bundle with no tools section,
    leaves the file as composed; the lane catches up on the next change."""
    bab = getattr(ctx.clients, "bab", None)
    if bab is None:
        return
    try:
        lanes = gateway_lane.current(ctx.session, ctx.clients)
        patterns = sorted(gateway_lane.desired_allow(gateway_lane.held_lanes(bab, ctx.agent.name, BAB_ROOM_ACTOR, lanes=lanes)))
        if patterns:
            update_agent_yaml_allow(clone_dir / "bundle", entries=patterns)
    except ClientError as exc:
        log.warning("allow list for %s not brought in step at wiring: %s", ctx.agent.name, exc)


def _prepare_wire_clone(ctx: Ctx) -> Path:
    """A fresh clone of the agent's repo under `workdir/wire`, for either
    wiring step to edit. Shared rather than written twice so the two can
    never drift on the retry safety: a prior attempt may have left a partial
    clone behind (mirrors RepoStep's compose_dir rmtree).
    """
    clone_dir = ctx.workdir / "wire"
    shutil.rmtree(clone_dir, ignore_errors=True)
    ctx.clients.github.clone(ctx.agent.repo_full_name, clone_dir)
    return clone_dir


def _write_service_account(k8s_base: Path, agent, config) -> None:
    """Write the agent's KSA manifest. Shared by both wiring steps: the
    identity a connected agent runs under is exactly the identity a composed
    one runs under, and this is the manifest that says so.

    Registering it in kustomization.yaml is a separate call on purpose --
    the two wiring steps register different sets of files -- but neither may
    skip it: gojira's generator preserves registered entries, it does not
    scan the directory (see `_register_resources`).
    """
    (k8s_base / "serviceaccount.yaml").write_text(service_account_manifest(agent, config))


# The two direct-Vertex variables. Written only when the room has no model
# gateway; removed from a gateway agent's file. The same two names
# `kobo_api.agent_env.MODEL_ENV_KEYS` reserves at the panel.
VERTEX_ENV_KEYS = ("VERTEXAI_PROJECT", "VERTEXAI_LOCATION")


def _set_service_account_and_model_env(data: dict, agent, config) -> None:
    """The half of gojira.yaml both kinds of agent need: which service
    account the pod runs as, and, when the agent reaches Vertex directly,
    the two model env vars its client reads.

    Shared so the two wiring steps cannot drift on the model location in
    particular -- see the note below on why that must resolve through
    `vertex_location_for` rather than reading `config.vertex_location`.

    With the room's model gateway on (kobo#390) the agent's model access is
    the gateway key (the `<name>-models` Secret, `secrets_from`) and the
    model block the compose wrote; `VERTEXAI_PROJECT` and `VERTEXAI_LOCATION`
    belong to the direct path and would read as noise, or as wrong, on the
    Secrets tab (owner finding 2026-11-02). A gateway agent gets neither,
    and any copy an older wiring left in the file is removed, so a
    reprovision of an agent born before the gateway cleans it up.

    `env` is MERGED, for both kinds, and that changed with the Secrets and
    environment panel (design 2026-09-22). It used to be assigned outright
    for a composed agent, on the reasoning that the room writes that file
    wholesale so there was nothing to lose. There is now: an owner's own
    environment variables live in exactly this mapping, and any later
    reprovision -- a retry, a runtime re-pin, a resumed pipeline -- ran
    this function again and wiped them. The two model keys still win on
    their own names, because those are the room's to set and an owner is
    refused them at the panel (`kobo_api.agent_env.RESERVED_KEYS`).

    A non-mapping `env` is not something the deploy platform could ever
    have run, so there is nothing there to preserve; it is replaced, and
    logged rather than raised because the wiring is still correct and the
    file was already broken before the room read it.
    """
    data["service_account"] = f"agent-{agent.name}"
    through_gateway = gateway_on(config)
    model_env: dict[str, str] = {}
    # A folder agent reaches its model with the key the running set hands
    # it, not through a cloud project: the two Vertex names would be noise.
    if not through_gateway and not is_directory(agent):
        model_env = {
            "VERTEXAI_PROJECT": config.vertex_project,
            # Model-specific Vertex location (Gemini-3.1-Pro-Preview arc): this
            # is the env var the deployed pod's own LiteLLM client actually
            # reads, so it must resolve through the same vertex_location_for
            # lookup RepoStep's BundleSpec.vertex_location uses at compose time
            # — never config.vertex_location directly, or a global-only preview
            # would still 404 against the org's regional default at runtime.
            "VERTEXAI_LOCATION": vertex_location_for(config, agent.model_id),
        }

    # How Slack wakes the agent (2026-10-06): the row is the source of truth
    # and this key wins on its own name, like the model keys, so a reprovision
    # never undoes a change made on the Slack tab. A row from before the
    # choice (NULL) writes nothing, and the runtime defaults to `mention`.
    wake = getattr(agent, "slack_wake", None)
    if wake:
        model_env["SLACK_WAKE_MODE"] = wake
    wake_emoji = getattr(agent, "slack_wake_emoji", None)
    if wake_emoji:
        model_env["SLACK_WAKE_EMOJI"] = wake_emoji
    if getattr(agent, "slack_command_public", False):
        model_env["SLACK_COMMAND_PUBLIC"] = "on"
    # NULL and `knowledge` write nothing: that is the runtime's own default.
    bot_mentions = getattr(agent, "slack_bot_mentions", None)
    if bot_mentions in ("full", "off"):
        model_env["SLACK_BOT_MENTIONS"] = bot_mentions

    existing = data.get("env")
    if existing is not None and not isinstance(existing, dict):
        log.warning(
            "gojira.yaml for %s has a non-mapping env; replacing it", agent.name
        )
        existing = None
    env = {**(existing or {}), **model_env}
    if through_gateway:
        for key in VERTEX_ENV_KEYS:
            env.pop(key, None)
    data["env"] = env


def _update_gojira_yaml(gojira_yaml_path, agent, config) -> None:
    """Round-trip `gojira.yaml`, setting the service_account/env/data_mount
    keys the platform needs to wire the KSA, model env, and techne PVC into
    the generated Deployment. `yaml.safe_load`/`safe_dump` round-tripping
    (rather than preserving comments) is fine here: gojira regenerates the
    manifests from this file on every reprovision anyway, so this file's own
    comments aren't load-bearing the way kustomization.yaml's registered
    entries are.

    When the switchboard is configured (`cabal_enabled(config)`), also
    appends `{agent.name}-cabal` to `secrets_from` (Task 3/B3: every agent
    is born with a colleague pass) — folded into this SAME read-modify-write
    rather than a second round trip, so `WireStep` never needs a second
    reprovision beyond the one it already triggers for this file's other
    edits. Disabled, this function's behavior is byte-identical to before
    this feature existed.
    """
    data = yaml.safe_load(gojira_yaml_path.read_text()) or {}
    _set_service_account_and_model_env(data, agent, config)
    data["data_mount"] = {
        "pvc": f"agent-{agent.name}-techne",
        "path": "/techne",
        "fs_group": TECHNE_FS_GROUP,
    }
    if cabal_enabled(config):
        _append_secrets_from(data, f"{agent.name}-cabal")
    if gateway_on(config):
        # The agent's gateway key (kobo#390), delivered by WireStep before
        # the push the same way the colleague pass is.
        _append_secrets_from(data, models_secret_name(agent.name))
    if config.bundle_registry:
        # One runtime, bundles as artifacts (tenishai/kobo#434): the env the runtime's
        # entrypoint reads, and the Secrets the pod reads when they exist (Slack, env).
        delivery.wire_gojira_yaml(
            data, agent.name, registry=config.bundle_registry, replica_bucket=config.memory_replica_bucket
        )
    if config.agentgateway_url:
        # The token the bundle's gateway block names (`composer._tools_block`).
        wire_gateway_token(data)
    gojira_yaml_path.write_text(yaml.safe_dump(data, sort_keys=False))


def _integration_rows(session):
    # Local import: admin_store is a sibling the steps did not reach before
    # the model gateway; kept here so the module's import graph stays as it was.
    from kobo_api.admin_store import list_integrations

    return list_integrations(session)


def _model_entries(session):
    """Every model the room knows, enabled or not (kobo#405): what names an
    agent's gateway model, so a model hidden since the agent was made still
    composes under the name the gateway serves it as."""
    from kobo_api.room_models import all_entries

    return all_entries(session)


def _offered_entries(session, config):
    """The models an admin offers (kobo#405): what a new agent's key may call."""
    from kobo_api.room_models import enabled_entries

    return enabled_entries(session, config)


class WireStep:
    """Writes the agent's app-authored k8s manifests (KSA + techne PVC),
    registers both in kustomization.yaml, and edits gojira.yaml's contract
    (service_account/env/data_mount) — then pushes and, only if that push
    actually changed something, reprovisions and waits for gojira to land the
    change.

    This is the step that encodes the P0 finding described at module level:
    writing a manifest and registering it are one responsibility, never split
    — every test for this step checks kustomization.yaml's *resources* list,
    not just that the manifest files exist on disk.

    Invariant: this step never returns without confirming gojira reached
    `active` — including the no-change resume path (see `run`'s comment
    there), so a crash between a prior run's `reprovision()` and its
    `_wait_active` can never leave the step marked DONE against an
    unconfirmed app.

    When the switchboard is configured (`cabal_enabled(ctx.config)` AND
    `ctx.clients.cabal` is actually wired — the same two-gate discipline
    `HelloStep`/`DirectoryStep` already use), this step also delivers the
    agent's colleague pass (Task 3/B3): `_update_gojira_yaml` above folds
    the `{agent.name}-cabal` `secrets_from` entry into the SAME gojira.yaml
    write this step already makes (no second reprovision), and
    `kobo_api.colleagues.deliver_pass` mints and delivers the token BEFORE
    `commit_push` below — so by the time the push (and the reprovision it
    may trigger) lands, the Secret it names already exists in the
    namespace. Disabled, every part of this addition is a no-op and the
    step's behavior is byte-identical to before this feature existed.

    One qualification on that ordering when the secrets platform's machine
    lane is configured (`ctx.clients.sero`, kobo_api.sero): delivery
    through the platform is eventually consistent. The token is stored
    before the push, same as before, but the agent's namespace only carries
    the Secret once the platform re-reads the path — within the refresh
    interval this room asks for (minutes), which can land after the pod the
    reprovision rolls has already started. A pod that starts without its
    colleague pass picks it up on its next restart rather than never; the
    room does not wait for that here, and this step reporting success means
    the value is stored, not that the cluster has caught up.
    """

    name = "wire"
    label = "Deploy wiring"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        github = ctx.clients.github
        gojira = ctx.clients.gojira

        clone_dir = _prepare_wire_clone(ctx)

        k8s_base = clone_dir / "k8s" / "base"
        _write_service_account(k8s_base, agent, config)
        (k8s_base / "pvc.yaml").write_text(PVC_YAML_TEMPLATE.format(name=agent.name))

        # The P0 gotcha, encoded: both new manifests MUST be registered here,
        # in the same step that writes them — never left for a later step or
        # made conditional.
        _register_resources(k8s_base / "kustomization.yaml", ["serviceaccount.yaml", "pvc.yaml"])

        _update_gojira_yaml(clone_dir / "gojira.yaml", agent, config)
        _allow_held_lanes(ctx, clone_dir)

        issued: dict[str, dict[str, str]] = {}
        # Colleague pass delivery (Task 3/B3): BEFORE the push below, so the
        # Secret `{agent.name}-cabal`'s `secrets_from` entry (just written
        # into gojira.yaml above) already has something to reference by the
        # time that push lands and any reprovision it triggers regenerates
        # the Deployment's envFrom.
        if cabal_enabled(config) and ctx.clients.cabal is not None:
            # `ctx.clients.sero` is None unless the secrets platform's
            # machine lane is configured, in which case it replaces the
            # direct Secret write inside `deliver_pass` -- same Secret
            # name either way, so nothing else in this step changes.
            issued.update(deliver_pass(
                ctx.clients.kubectl, ctx.clients.cabal, agent, ctx.clients.sero
            ))
        # The agent's gateway key (kobo#390): same ordering and same lane as
        # the colleague pass above. The key may call every model the room's
        # providers serve, so Change model later needs no new key.
        if gateway_on(config) and ctx.clients.models_gateway is not None:
            issued.update(deliver_models_key(
                ctx.clients, config, agent,
                models=key_models(
                    _offered_entries(ctx.session, config), _integration_rows(ctx.session),
                    _model_entries(ctx.session), agent.model_id, agent.helper_model,
                ),
                acting_email=agent.created_by,
                spend_limit=spend_limits.limit_for(agent, spend_limits.room_limit(ctx.session)),
            ))

        changed = github.commit_push(clone_dir, "kobo: wire service account, PVC, model env")
        # Both credentials above took back the ones before them. An agent that
        # is already running (a retry, a repair) is restarted onto the new ones
        # here, whatever the build that follows does.
        delivery.restart_onto(ctx.clients.kubectl, agent.name, issued)
        if not changed:
            # Idempotent resume: an earlier attempt already pushed this exact
            # wiring (or nothing about the agent's contract has changed since
            # the last successful wire) — nothing for gojira to regenerate,
            # so don't reprovision for a change that isn't coming. But this
            # step must STILL confirm gojira is active before returning: a
            # prior attempt may have crashed after calling reprovision() but
            # before its own _wait_active completed, in which case gojira
            # could still be mid-provision (or have actually failed) even
            # though there's nothing left to push. Polling is cheap when
            # already active (the first poll returns immediately) and this
            # is the only way to close that crash window.
            _wait_active(ctx, agent.gojira_app_id)
            return "no wiring changes; app active"

        gojira.reprovision(agent.gojira_app_id)
        return _wait_active(ctx, agent.gojira_app_id)


# The branch the room proposes its wiring on, and what the pull request is
# called. Fixed rather than per-attempt: a fresh branch every retry would
# leave a trail of abandoned pull requests in somebody else's repo, and the
# fixed name is what lets a retry find the one already open (`find_pr`).
CONNECTED_WIRE_BRANCH = "kobo/wire"
CONNECTED_WIRE_TITLE = "kobo: service account and model access"

# Written for the owner reviewing it, who should be able to tell what this
# changes without reading the diff -- including the one thing about it that
# is not a plain addition: gojira.yaml is parsed and written back, so
# comments and key order in that file do not survive.
CONNECTED_WIRE_BODY = (
    "This adds the service account the agent runs as, and the two "
    "environment variables its model access needs.{account_moved}\n\n"
    "Files changed:\n"
    "- k8s/base/serviceaccount.yaml: {account_manifest}, the agent's "
    "Kubernetes service account.\n"
    "- k8s/base/kustomization.yaml: that manifest added to the resources "
    "list.\n"
    "- gojira.yaml: service_account, the two VERTEXAI_ environment "
    "variables, and any secret names given when the agent was connected. "
    "Existing environment variables are kept.\n"
    + "{room_wiring}"
    "gojira.yaml is rewritten from its parsed form, so comments and key "
    "order in that one file are not preserved.\n"
)

# The same pull request when the room's model gateway is on: the model
# access is a Secret the room delivers, not two environment variables.
CONNECTED_WIRE_BODY_GATEWAY = (
    "This adds the service account the agent runs as, and names the Secret "
    "that carries the agent's key for the room's model gateway."
    "{account_moved}\n\n"
    "Files changed:\n"
    "- k8s/base/serviceaccount.yaml: {account_manifest}, the agent's "
    "Kubernetes service account.\n"
    "- k8s/base/kustomization.yaml: that manifest added to the resources "
    "list.\n"
    "- gojira.yaml: service_account, the agent's models Secret under "
    "secrets_from, and any secret names given when the agent was connected. "
    "Existing environment variables are kept; VERTEXAI_PROJECT and "
    "VERTEXAI_LOCATION, if an earlier wiring set them, are removed.\n"
    + "{room_wiring}"
    "gojira.yaml is rewritten from its parsed form, so comments and key "
    "order in that one file are not preserved.\n"
)

# What both bodies say to a repository that set an account for itself.
# Every agent in the room runs as the room's account (ruling 2026-11-16,
# which reversed the day-old "keeps its own"): what an agent reaches is
# granted on its Access tab and recorded there, and an account the room did
# not make reaches things nobody in the room can see. Said in words because
# it is the one line in the request that takes something away.
CONNECTED_WIRE_ACCOUNT_MOVED = (
    "\n\nThis also moves the agent onto the room's account. Until now this "
    "repository ran it as {old}. From here it runs as agent-{name}, as every "
    "agent in the room does, so that what it reaches is granted and recorded "
    "in one place. Nothing granted to the old account follows it: ask for "
    "what the agent needs on its Access tab in the room."
)
# The same, for a repository that has a service account file of its own and
# names no account in gojira.yaml: the file is what changes.
CONNECTED_WIRE_MANIFEST_REPLACED = (
    "\n\nThis also replaces the k8s/base/serviceaccount.yaml this repository "
    "had with the room's. The agent runs as agent-{name}, as every agent in "
    "the room does, so that what it reaches is granted and recorded in one "
    "place. Nothing granted to another account follows it: ask for what the "
    "agent needs on its Access tab in the room."
)

# What the room gives the agent beyond identity and models, said in both
# bodies and in the request `kobo_api.connected_wiring` opens later for an
# agent connected before the room gave it.
CONNECTED_WIRE_STORAGE = (
    "- k8s/base/kobo-storage.yaml: added, 1Gi of storage that is kept across "
    "restarts. gojira.yaml mounts it at /data (data_mount) and sets "
    "KOBO_DATA_DIR to that path. A repository that already declares a "
    "data_mount keeps its own and gets neither.\n"
)
CONNECTED_WIRE_TOOLS = (
    "- gojira.yaml: KOBO_TOOLS_URL, the room's tool gateway, and "
    "KOBO_TOOLS_TOKEN_FILE, the file that holds the agent's own token for "
    "it (token_mounts). The room's guide says how an agent uses them to "
    "reach what it has been granted.\n"
)
CONNECTED_WIRE_PASS = (
    "- gojira.yaml: the agent's pass for the room's switchboard (the Secret "
    "<agent>-cabal under secrets_from, read as CABAL_COLLEAGUE_TOKEN), and "
    "KOBO_SWITCHBOARD_URL.\n"
)
CONNECTED_WIRE_FIRST_GATEWAY = (
    "- gojira.yaml: KOBO_GATEWAY_URL, the address the room's tool gateway "
    "had first, for code that trades the pass for a gateway token. The "
    "room's guide says how.\n"
)
CONNECTED_WIRE_MODELS = (
    "- gojira.yaml: KOBO_MODELS_URL, the room's model gateway. The key is "
    "MODELS_GATEWAY_KEY, from the models Secret.\n"
)
# Named at connect so that a Slack app made later, and every later change to
# how Slack wakes the agent, reaches it by a restart and never by another
# pull request (2026-11-14; until then each was a pull request and a second
# one from the deploy platform).
CONNECTED_WIRE_SLACK = (
    "- gojira.yaml: the Secret <agent>-slack under secrets_from_optional. "
    "Nothing is in it until the agent's owner makes it a Slack app in the "
    "room; from then it carries that app's values and how Slack wakes the "
    "agent, and the agent is restarted to read them. No pull request "
    "follows.\n"
)


# The seed's note, quoted by the deploy platform in its setup pull request
# under the list of what the seed added. For the same reader as the bodies
# above, about the same things, in a request the room did not write.
CONNECTED_SEED_NOTE = (
    "The room this agent was connected from asked for these, so that this is "
    "the only pull request connecting it needs:\n\n"
    "- k8s/base/serviceaccount.yaml and service_account in gojira.yaml: the "
    "service account the agent runs as.\n"
    "{models}"
    "{secrets}"
    "{room_wiring}"
)
CONNECTED_SEED_SECRETS = (
    "- gojira.yaml: the secret names given when the agent was connected, "
    "under secrets_from.\n"
)
CONNECTED_SEED_MODELS = (
    "- gojira.yaml: the two VERTEXAI_ environment variables its model access "
    "needs.\n"
)
CONNECTED_SEED_MODELS_GATEWAY = (
    "- gojira.yaml: the agent's models Secret under secrets_from, its key "
    "for the room's model gateway.\n"
)


def connected_seed(agent, config) -> dict:
    """What the room asks the deploy platform to put in its ONE setup pull
    request for a connected repository that has no deploy files yet
    (`GojiraClient.create_app`'s `seed`), so the team is not asked a second
    time by `ConnectedWireStep`: the contract keys, the two files, and a note
    for whoever reviews it.

    Built by the same writers `ConnectedWireStep` runs over a clone, started
    from nothing, so the two cannot drift: when the platform has written
    this into the repository, that step finds the tree already reads the way
    it would write it and proposes nothing. A repository with deploy files of
    its own, or a platform that predates the field, ignores the seed, and
    that step proposes the wiring as it always did."""
    needs: dict = {}
    _set_service_account_and_model_env(needs, agent, config)
    for secret_name in agent.secret_names or []:
        _append_secrets_from(needs, secret_name)
    add_room_wiring(needs, agent, config)
    if slack_app_possible(config, agent):
        name_slack_secret(needs, agent.name)
    lines = connected_room_wiring_lines(config)
    if slack_app_possible(config, agent):
        lines = lines[:-1] + CONNECTED_WIRE_SLACK + "\n"
    return {
        # The platform refuses a key with nothing under it.
        "needs": {key: value for key, value in needs.items() if value not in ({}, [], None, "")},
        "base_files": {
            "serviceaccount.yaml": service_account_manifest(agent, config),
            CONNECTED_STORAGE_FILE: CONNECTED_STORAGE_YAML_TEMPLATE.format(name=agent.name),
        },
        "note": CONNECTED_SEED_NOTE.format(
            models=CONNECTED_SEED_MODELS_GATEWAY if gateway_on(config) else CONNECTED_SEED_MODELS,
            secrets=CONNECTED_SEED_SECRETS if agent.secret_names else "",
            room_wiring=lines,
        ).rstrip("\n"),
    }


def connected_room_wiring_lines(config) -> str:
    return (
        CONNECTED_WIRE_STORAGE
        + (CONNECTED_WIRE_TOOLS if tool_gateway_on(config) else "")
        + (CONNECTED_WIRE_PASS if switchboard_pass_on(config) else "")
        + (CONNECTED_WIRE_FIRST_GATEWAY if gateway_identity_on(config) else "")
        + (CONNECTED_WIRE_MODELS if gateway_on(config) else "")
        + "\n"
    )


def connected_wire_body(config, agent=None, own: OwnAccount | None = None) -> str:
    """`own` is what the repository set for itself before this request
    (`own_account`); None, or nothing in it, is the plain addition."""
    body = CONNECTED_WIRE_BODY_GATEWAY if gateway_on(config) else CONNECTED_WIRE_BODY
    moved = ""
    if own is not None and own.named:
        # Only a name the cluster would take is quoted back.
        old = own.name if own.name else "a service account of its own"
        moved = CONNECTED_WIRE_ACCOUNT_MOVED.replace("{old}", old)
    elif own is not None and own.manifest:
        moved = CONNECTED_WIRE_MANIFEST_REPLACED
    body = body.replace("{account_moved}", moved.replace("{name}", agent.name if agent else ""))
    body = body.replace(
        "{account_manifest}", "replaced with the room's" if own is not None and own.manifest else "added"
    )
    lines = connected_room_wiring_lines(config)
    if agent is not None and slack_app_possible(config, agent):
        lines = lines[:-1] + CONNECTED_WIRE_SLACK + "\n"
    return body.replace("{room_wiring}", lines)


# A branch with no pull request behind it: pushing it again fails non
# fast-forward, and git's own stderr on the step is something no Retry can
# clear. Say what is in the way instead.
CONNECTED_WIRE_BRANCH_IN_THE_WAY = (
    f"the branch {CONNECTED_WIRE_BRANCH} is already in this repository. Delete "
    "it, or open a pull request from it, then press Retry"
)

# Everything this step says when a client fails underneath it. Fixed
# sentences, never the client's own text: whatever is raised here lands
# verbatim on `AgentStep.error`, which any viewer of the agent can read, and
# a `gh` or platform error carries a command line, a URL, and sometimes a
# token. The detail goes to the log instead (same split `AvatarStep` holds).
CONNECTED_WIRE_GITHUB_UNAVAILABLE = (
    "could not reach GitHub for this repository. Try again in a moment, then "
    "press Retry"
)
CONNECTED_WIRE_PLATFORM_UNAVAILABLE = (
    "the deploy service did not answer. Try again in a moment, then press Retry"
)


@contextmanager
def _sanitized(what: str, agent_name: str, message: str):
    """Turn any `ClientError` raised inside into `message`, logging the real
    one server-side. See `CONNECTED_WIRE_GITHUB_UNAVAILABLE` for why."""
    try:
        yield
    except ClientError as exc:
        log.warning("connected wire step %s for %s: %s", what, agent_name, exc)
        raise RuntimeError(message) from exc


class OwnAccount(NamedTuple):
    """What a repository set for itself about the account its agent runs as."""

    # gojira.yaml names an account that is not the room's.
    named: bool
    # That name, when it is one the cluster would take; None otherwise.
    name: str | None
    # k8s/base/serviceaccount.yaml is there and the room did not write it.
    manifest: bool


_SERVICE_ACCOUNT_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")


def own_account(clone_dir: Path, agent, config) -> OwnAccount:
    """Read, before anything is written, the identity wiring the repository
    carries that is not the room's.

    The wiring writes the room's over it either way: every agent in the
    room runs as `agent-<name>`, the account `AccessStep` made and the one
    everything granted on the Access tab is recorded against (ruling
    2026-11-16). For one day before that a repository kept an account it
    named, and before that the step refused such a repository outright.
    This reading is for the pull request, which has to say that the agent
    moves and that what the old account reached does not follow. Byte-equal
    content is the room's OWN manifest from a prior attempt, not a team's.
    """
    expected_name = f"agent-{agent.name}"
    data = yaml.safe_load((clone_dir / "gojira.yaml").read_text()) or {}
    declared = data.get("service_account") if isinstance(data, dict) else None
    named = bool(declared) and declared != expected_name
    readable = named and isinstance(declared, str) and bool(_SERVICE_ACCOUNT_NAME.fullmatch(declared))

    sa_path = clone_dir / "k8s" / "base" / "serviceaccount.yaml"
    ours = service_account_manifest(agent, config)
    return OwnAccount(
        named=named,
        name=declared if readable else None,
        manifest=sa_path.exists() and sa_path.read_text() != ours,
    )


class ConnectedWireStep:
    """WireStep's counterpart for a repository the room does not own: the
    same wiring, proposed as a pull request instead of pushed.

    That is the rule the whole connected pipeline rests on -- the room never
    pushes to a connected repo's branches. What it wants arrives as a pull
    request, and it merges its own; when GitHub says no (a branch rule is
    the one thing that outranks the hand-over), the step fails with the link
    and one instruction. The pipeline already resumes from a failed step, so
    nobody has to hold a thread open waiting for a person.

    The same things land here as in WireStep (2026-11-13; until then a
    connected agent got an identity and model access and nothing else): a
    volume that outlives restarts, and, when the room has a gateway, the
    pass the agent trades for a gateway token. See `add_room_wiring` for
    what each one is and when it is left out. The one thing a connected
    agent still does not get is the bundle: its code is its team's.

    The account its code runs as is the room's, whatever the repository set
    for itself (`own_account`): this step writes `agent-<name>` over it and
    the pull request says so.

    Idempotent on retry in both of the ways this can be re-entered. If a
    pull request from the branch is already open, it is merged rather than
    reopened -- pushing the branch a second time is exactly how this would
    fail forever. And if the wiring is already on the default branch (a
    person merged it between attempts), the freshly cloned tree already
    reads the way this step would write it, so there is nothing to propose
    and the step goes straight on to the platform.
    """

    name = "wire"
    label = "Deploy wiring"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        config = ctx.config
        github = ctx.clients.github
        repo = agent.repo_full_name

        with _sanitized("clone", agent.name, CONNECTED_WIRE_GITHUB_UNAVAILABLE):
            clone_dir = _prepare_wire_clone(ctx)

        k8s_base = clone_dir / "k8s" / "base"
        gojira_yaml_path = clone_dir / "gojira.yaml"
        wire_paths = [
            k8s_base / "serviceaccount.yaml",
            k8s_base / CONNECTED_STORAGE_FILE,
            k8s_base / "kustomization.yaml",
            gojira_yaml_path,
        ]

        own = own_account(clone_dir, agent, config)

        before = _snapshot(wire_paths)
        _write_service_account(k8s_base, agent, config)
        _register_resources(k8s_base / "kustomization.yaml", ["serviceaccount.yaml"])
        _update_connected_gojira_yaml(gojira_yaml_path, agent, config)
        write_connected_storage(clone_dir, agent)

        if _snapshot(wire_paths) == before:
            # Already wired on the default branch: the setup pull request
            # carried the room's seed (`connected_seed`), or a person merged
            # the wiring between attempts. Nothing to propose, so no request
            # opens below to deliver the Secrets; make sure they are there.
            with _sanitized("deliver", agent.name, CONNECTED_WIRE_PLATFORM_UNAVAILABLE):
                deliver_connected_identity(ctx.session, ctx.clients, config, agent, only_missing=True)
            # Still reprovision: the attempt that got the wiring merged may
            # have died before the platform ever regenerated against it, and
            # this step must not return without confirming the app is active
            # (WireStep's own invariant, for the same reason).
            return self._reprovision_and_wait(ctx)

        with _sanitized("find_pr", agent.name, CONNECTED_WIRE_GITHUB_UNAVAILABLE):
            pr_url = github.find_pr(repo, branch=CONNECTED_WIRE_BRANCH)

        if pr_url is None:
            # No pull request, but the branch may still be there: a closed
            # one leaves it behind, and so does a merged one in a
            # repository that does not delete merged branches.
            with _sanitized(
                "branch_exists", agent.name, CONNECTED_WIRE_GITHUB_UNAVAILABLE
            ):
                leftover = github.branch_exists(repo, CONNECTED_WIRE_BRANCH)
            if leftover:
                raise RuntimeError(CONNECTED_WIRE_BRANCH_IN_THE_WAY)

            # Before the pull request, for WireStep's reason: the Secrets the
            # file is about to name exist by the time anything can merge it.
            # Only when a request is being opened, so a Retry that finds one
            # open does not take back a pass the first attempt delivered.
            with _sanitized("deliver", agent.name, CONNECTED_WIRE_PLATFORM_UNAVAILABLE):
                deliver_connected_identity(ctx.session, ctx.clients, config, agent)

            with _sanitized("open_pr", agent.name, CONNECTED_WIRE_GITHUB_UNAVAILABLE):
                pr_url = github.open_pr(
                    clone_dir,
                    repo=repo,
                    branch=CONNECTED_WIRE_BRANCH,
                    title=CONNECTED_WIRE_TITLE,
                    body=connected_wire_body(config, agent, own),
                )

        with _sanitized("merge_pr", agent.name, CONNECTED_WIRE_GITHUB_UNAVAILABLE):
            merged = github.merge_pr(repo, pr_url)

        if not merged:
            # The message a viewer reads on the failed step. A link and one
            # instruction: nothing here is the room's to fix.
            raise RuntimeError(f"Merge this pull request, then press Retry: {pr_url}")

        return self._reprovision_and_wait(ctx)

    def _reprovision_and_wait(self, ctx: Ctx) -> str:
        app_id = ctx.agent.gojira_app_id
        gojira = ctx.clients.gojira
        with _sanitized(
            "reprovision", ctx.agent.name, CONNECTED_WIRE_PLATFORM_UNAVAILABLE
        ):
            # Handed over every time: an app connected before the ruling is
            # one from this run on, and the pull request this run opens is
            # merged by the platform.
            gojira.reprovision(app_id, handed_over=True)
        with _sanitized(
            "wait_active", ctx.agent.name, CONNECTED_WIRE_PLATFORM_UNAVAILABLE
        ):
            # The call above was accepted, not yet started: an `active` read
            # now may be the last run's (CONNECTED_REPROVISION_GRACE_POLLS).
            # Wait for the row to leave `active` before `_wait_active` is
            # allowed to believe one.
            for grace_poll in range(CONNECTED_REPROVISION_GRACE_POLLS):
                if gojira.app_status(app_id).get("status") != "active":
                    break
                if grace_poll < CONNECTED_REPROVISION_GRACE_POLLS - 1:
                    _sleep(POLL_INTERVAL_S)
            return _wait_active(ctx, app_id)


def _snapshot(paths: list[Path]) -> dict[str, str | None]:
    """What each of `paths` holds right now, `None` for one that is absent.

    How `ConnectedWireStep` tells "there is a change to propose" from "the
    wiring is already here". Deliberately a content comparison of the three
    files the room writes rather than a git diff: the step must answer the
    question from the clone it already has, and nothing else in the tree is
    any of its business.
    """
    return {
        str(path): path.read_text() if path.exists() else None for path in paths
    }


def _update_connected_gojira_yaml(gojira_yaml_path: Path, agent, config) -> None:
    """The connected half of the gojira.yaml contract: the service account
    and model env every agent needs, plus whichever Secrets the owner told
    the room their namespace will hold.

    `secret_names` are names only -- the pod does not start until the owner
    creates them, which the connect report says plainly. What the room
    itself gives the agent (storage, the gateway pass, the models key) is
    `add_room_wiring`.
    """
    text = gojira_yaml_path.read_text()
    data = yaml.safe_load(text) or {}
    _set_service_account_and_model_env(data, agent, config)
    for secret_name in agent.secret_names or []:
        _append_secrets_from(data, secret_name)
    add_room_wiring(data, agent, config)
    if slack_app_possible(config, agent):
        name_slack_secret(data, agent.name)
    if data == (yaml.safe_load(text) or {}):
        # The file already means this. Keep the owner's bytes (comments,
        # key order, indentation): a re-dump is a change ConnectedWireStep
        # would propose, and the deploy platform would then regenerate
        # against — the loop of tenishai/kobo#123 item 11.
        return
    gojira_yaml_path.write_text(yaml.safe_dump(data, sort_keys=False))


# --- What the room gives an agent that runs its team's own code -----------------
#
# A room-built agent reads all of this out of the bundle the room composed. A
# connected agent has no bundle, so the same things reach it the only way the
# room can speak to code it did not write: environment variables and Secrets,
# named in gojira.yaml. The names are a published contract (the guide's
# "An agent that runs its team's own code"); changing one breaks every team
# that read it.

# Where the agent's volume is mounted, and the variable that says so. A team
# reads the variable rather than the path, so a team that moves the mount in
# its own gojira.yaml changes one line.
CONNECTED_DATA_PATH = "/data"
CONNECTED_DATA_DIR_ENV = "KOBO_DATA_DIR"
# The room's tool gateway, an MCP server, and the file that holds the agent's
# own token for it: its pod's identity, written for that gateway and renewed
# by the cluster (`composer.wire_gateway_token`).
CONNECTED_TOOLS_URL_ENV = "KOBO_TOOLS_URL"
CONNECTED_TOOLS_TOKEN_FILE_ENV = "KOBO_TOOLS_TOKEN_FILE"
# The switchboard, where the agent's pass is its name. In a room that still
# names the gateway it had first, the pass is also traded there for that
# gateway's token, and `KOBO_GATEWAY_URL` is that gateway.
CONNECTED_SWITCHBOARD_URL_ENV = "KOBO_SWITCHBOARD_URL"
CONNECTED_GATEWAY_URL_ENV = "KOBO_GATEWAY_URL"
# The room's model gateway, when it has one (an OpenAI-compatible base URL).
CONNECTED_MODELS_URL_ENV = "KOBO_MODELS_URL"

# Its own file, not `pvc.yaml`: that name is one a team's repository may
# already use, and the room does not overwrite a team's file.
CONNECTED_STORAGE_FILE = "kobo-storage.yaml"

CONNECTED_STORAGE_YAML_TEMPLATE = """\
# App-authored (preserved by the generator): the agent's storage, kept
# across restarts and mounted where gojira.yaml's data_mount says.
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {{name: agent-{name}-data, namespace: {name}}}
spec:
  accessModes: [ReadWriteOnce]
  resources: {{requests: {{storage: 1Gi}}}}
"""


def connected_storage_claim(agent_name: str) -> str:
    return f"agent-{agent_name}-data"


def tool_gateway_on(config) -> bool:
    """Whether the room names the tool gateway a connected agent reaches with
    its pod's own token: the address and the token file are wired then."""
    return bool(getattr(config, "agentgateway_url", ""))


def first_gateway_on(config) -> bool:
    """Whether the room names the gateway it had first, the one that holds a
    connection's credential itself: its address, its admin plane or its
    config repository. A room that names only the gateway above reaches every
    vendor through the permission service, which keeps the credential, so a
    connection whose credential only the first gateway reads has nothing
    behind it there (`admin_integrations.gateway_credentials_on`)."""
    return bool(config.liminal_url or config.liminal_admin_url or config.gateway_config_repo)


def gateway_identity_on(config) -> bool:
    """Whether a connected agent is told the gateway the room had first, the
    one its pass is traded for a token to: the room still names that gateway
    AND has a switchboard to mint the pass."""
    return bool(config.liminal_url) and cabal_enabled(config)


def switchboard_pass_on(config) -> bool:
    """Whether a connected agent is given a pass: the room has a switchboard
    to mint it and a tool gateway of either kind. With no gateway the pass
    would open nothing, so nothing is wired (the gateway is an add-on)."""
    return cabal_enabled(config) and (bool(config.liminal_url) or tool_gateway_on(config))


def room_gateway_on(config) -> bool:
    """Whether the room has anything of a gateway to wire a connected agent
    to: what the catch-up offer and the Access tab's line are gated on."""
    return tool_gateway_on(config) or switchboard_pass_on(config)


def add_room_wiring(data: dict, agent, config) -> None:
    """Add to a connected agent's parsed gojira.yaml what the room gives it,
    and nothing else: every edit here is an addition, so this is safe to
    run over a file whose identity and model wiring a team has since
    changed by hand (`kobo_api.connected_wiring` does, for an agent
    connected before the room gave any of this).

    Storage: the same volume a room-built agent keeps its memory on, 1Gi,
    mounted at `CONNECTED_DATA_PATH`. A repository that already declares a
    `data_mount` keeps its own; the room adds no second one.

    Tool gateway (`tool_gateway_on`): the mount that puts the agent's own
    token for the gateway in a file, and the two variables that name the
    gateway and the file.

    Switchboard pass (`switchboard_pass_on`): the Secret that carries the
    agent's pass, and the switchboard's URL. While the room still names the
    gateway it had first (`gateway_identity_on`), that gateway's URL too; a
    room that no longer names it writes that variable into no new file.

    Model gateway: the Secret that carries the agent's key, and the URL.
    """
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
    claim = connected_storage_claim(agent.name)
    if not data.get("data_mount"):
        data["data_mount"] = {
            "pvc": claim,
            "path": CONNECTED_DATA_PATH,
            "fs_group": TECHNE_FS_GROUP,
        }
    mount = data["data_mount"]
    if isinstance(mount, dict) and mount.get("pvc") == claim and mount.get("path"):
        env[CONNECTED_DATA_DIR_ENV] = str(mount["path"])
    if tool_gateway_on(config):
        wire_gateway_token(data)
        env[CONNECTED_TOOLS_URL_ENV] = config.agentgateway_url
        env[CONNECTED_TOOLS_TOKEN_FILE_ENV] = AGENTGATEWAY_TOKEN_FILE
    if switchboard_pass_on(config):
        _append_secrets_from(data, f"{agent.name}-cabal")
        env[CONNECTED_SWITCHBOARD_URL_ENV] = config.cabal_url
    if gateway_identity_on(config):
        env[CONNECTED_GATEWAY_URL_ENV] = config.liminal_url
    if gateway_on(config):
        _append_secrets_from(data, models_secret_name(agent.name))
        env[CONNECTED_MODELS_URL_ENV] = f"{config.models_gateway_url.rstrip('/')}/v1"
    if env:
        data["env"] = env


def slack_app_possible(config, agent) -> bool:
    """Whether the room could make this agent a Slack app: the room hands
    Slack's events on, and the agent serves a port to take them at."""
    return bool(getattr(config, "slack_relay", False)) and getattr(agent, "run_mode", None) != RUN_MODE_HEADLESS


def reads_slack_secret(data: dict, agent_name: str) -> bool:
    """Whether an agent started from this gojira.yaml reads `<agent>-slack`."""
    entry = f"{agent_name}-slack"
    return entry in (data.get("secrets_from") or []) or entry in (data.get("secrets_from_optional") or [])


def name_slack_secret(data: dict, agent_name: str) -> bool:
    """Name `<agent>-slack` as a Secret the agent reads when it exists, in a
    parsed gojira.yaml that does not read it yet. True when it changed."""
    if reads_slack_secret(data, agent_name):
        return False
    optional = data.get("secrets_from_optional")
    if not isinstance(optional, list):
        optional = []
        data["secrets_from_optional"] = optional
    optional.append(f"{agent_name}-slack")
    return True


def write_connected_storage(clone_dir: Path, agent) -> None:
    """Write and register the claim behind the room's `data_mount`, when the
    file names the room's claim. A repository on its own volume gets no
    claim it would never mount."""
    data = yaml.safe_load((clone_dir / "gojira.yaml").read_text()) or {}
    mount = data.get("data_mount")
    if not isinstance(mount, dict) or mount.get("pvc") != connected_storage_claim(agent.name):
        return
    k8s_base = clone_dir / "k8s" / "base"
    (k8s_base / CONNECTED_STORAGE_FILE).write_text(
        CONNECTED_STORAGE_YAML_TEMPLATE.format(name=agent.name)
    )
    _register_resources(k8s_base / "kustomization.yaml", [CONNECTED_STORAGE_FILE])


def deliver_connected_identity(session, clients, config, agent, *, only_missing: bool = False) -> None:
    """Mint and deliver the Secrets `add_room_wiring` names: the gateway
    pass and the models key, each only when the room has that add-on wired.
    Each call takes back the one before it, so this runs when a wiring
    request is opened and never on a pass that merely checks one.

    `only_missing` is for the places with no request to open (the setup pull
    request carried the seed): a Secret the agent already has is left alone,
    so nothing a running agent holds is taken back. A read that fails is
    raised, never taken for "missing". A running agent is restarted onto what
    was issued (`delivery.restart_onto`)."""
    issued: dict[str, dict[str, str]] = {}

    def has(secret: str, key: str) -> bool:
        return only_missing and key in clients.kubectl.secret_literals(agent.name, secret, missing_ok=True)

    if switchboard_pass_on(config) and clients.cabal is not None and not has(
        f"{agent.name}-cabal", CABAL_COLLEAGUE_TOKEN_ENV
    ):
        issued.update(deliver_pass(clients.kubectl, clients.cabal, agent, clients.sero))
    if gateway_on(config) and clients.models_gateway is not None and not has(
        models_secret_name(agent.name), MODELS_GATEWAY_KEY_ENV
    ):
        issued.update(deliver_models_key(
            clients, config, agent,
            models=key_models(
                _offered_entries(session, config), _integration_rows(session), _model_entries(session), agent.model_id,
                agent.helper_model,
            ),
            acting_email=agent.created_by,
            spend_limit=spend_limits.limit_for(agent, spend_limits.room_limit(session)),
        ))
    delivery.restart_onto(clients.kubectl, agent.name, issued)


# --- BuildStep ------------------------------------------------------------------


class BuildStep:
    """Polls the pushed repo's CI run for the repo's *current* head commit
    until it completes, self-healing one first-run failure per watched
    commit along the way; raises unless it eventually succeeds.

    Replaces an earlier version that watched `github.latest_run` (the most
    recent run anywhere in the repo) and could latch onto a stale run: a
    regeneration PR's own CI completing right after this step's real push
    could be mistaken for this push's result. Fixed by polling
    `runs_for_commit` against a specific sha rather than "latest across the
    whole repo" — a run for any other commit can never be mistaken for this
    one, structurally, no matter what else is running in the repo
    concurrently.

    Three more field-observed defects, all addressed here, are fixed together:

    1. `head_sha` is re-resolved on *every* poll, not once at entry. gojira's
       setup PR auto-merges onto this repo mid-provision, and kobo's own
       WireStep push races that merge landing — a single read-after-write
       can catch the head mid-transition and pin the rest of this
       invocation to a commit that's already been superseded. Nothing else
       pushes to these repos, so a resolved head that changes between polls
       means exactly one thing: the setup-PR merge just landed. When that
       happens, BuildStep switches to watching the new sha from that poll
       onward (noted in the detail string) rather than staying pinned to
       the stale one — the one-rerun heal budget below applies per watched
       sha, so an advance gets its own fresh budget (bounded: this
       pipeline pushes at most twice per provision, so at most one advance
       is ever expected).

    2. A completed run's *conclusion* is treated as heal-able whenever it
       isn't "success" — not only on an auth-propagation failure (kobo's
       first two live builds both failed on WIF auth propagation, the
       original motivation for the rerun), but also e.g. "cancelled": a live
       incident saw GitHub's concurrency pending-queue rule cancel the newer
       of two pending runs in a group outright rather than queueing it. The
       product's Retry button used to just re-poll that same stuck run
       forever, requiring an operator to `gh run rerun` by hand — now any
       completed non-success conclusion triggers exactly one automatic
       rerun per watched sha (so Retry is self-sufficient), and the eventual
       success detail names which conclusion it healed. A second non-success
       against the same watched sha in the same invocation is treated as a
       real failure and raises, naming the run id and conclusion.

    3. That second-failure check is itself given a short post-rerun grace
       (`BUILD_RERUN_STALE_GRACE_POLLS` polls) against gh's read-after-write
       lag: the poll right after `rerun()` fires can still come back with
       the *same* completed/non-success payload the rerun was meant to fix,
       simply because GitHub's API hasn't caught up with its own rerun yet.
       Without the grace window that stale echo would be misread as a
       genuine second failure and raise immediately, before the rerun ever
       had a chance to actually run.

    4. A cap on head advances (`BUILD_MAX_HEAD_ADVANCES`) prevents unbounded
       looping if the head oscillates between multiple shas mid-poll (a sign
       of unexpected concurrent pushes beyond the pipeline's pushes-at-most-
       twice invariant). On exceeding the cap, BuildStep raises rather than
       continuing to loop and potentially healing indefinitely.

    5. On a connected repository a failed run is not judged while the
       platform's setup pull request is open (kobo#475, live 2026-11-13).
       The room's wiring changes `gojira.yaml`; the manifests that match it
       arrive in a setup pull request the platform merges (or leaves for a
       person, when GitHub refuses it), and until then the commit under
       watch fails its own manifest check, rerun or not. Every connect
       showed a failed build once for it. So before a
       non-success run is rerun or raised, the step asks the platform where
       the app stands: `awaiting_pr` parks the agent on that pull request
       (the waiting sweep resumes it at the merge, and the watch moves to
       the merge commit), `provisioning` means the pull request is still
       being written and the run is left alone for now. A platform that
       cannot be read changes nothing: the run is judged as before.

    6. A successful run that ended before the agent was created is run again,
       once, and the step waits for that. Only the platform's own workflow is
       run again: a team's repository has runs of its own on the same commit.
       GitHub refuses to run again a run more than 30 days old; the step then
       asks for a commit. Reconnecting a repository after a
       destroy finds a head the room and the platform already wired, so no
       commit lands and no run starts; the old run's deploy went to the
       namespace the destroy removed, and Deploy waited for a rollout nobody
       was doing (2026-11-16).
    """

    name = "build"
    label = "Image build"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        github = ctx.clients.github
        # Set once the step has asked for a build that ended before the agent
        # existed to run again (point 6), and how many polls have read it back
        # unchanged since.
        redeploy_asked = False

        # Watched sha: re-resolved at the top of every iteration below
        # (never cached across polls) — `sha` starts as None purely so the
        # very first resolve is recognized as "establishing a baseline"
        # rather than "the head just advanced".
        sha: str | None = None
        rerun_attempted = False
        # The conclusion the one-per-watched-sha rerun healed, if any — named
        # in the eventual success detail rather than the old generic
        # "(after automatic rerun)" phrasing, since the fix that made any
        # non-success conclusion heal-able (not just "failure") makes naming
        # which one actually happened worth surfacing.
        healed_conclusion: str | None = None
        # Set once if/when the watched head advances mid-poll; carried
        # through to the final success detail regardless of which poll it
        # happened on, since it's a fact about this invocation as a whole.
        advance_note: str | None = None
        # Count the number of times the head advances (changes between polls);
        # when this exceeds BUILD_MAX_HEAD_ADVANCES, raise a bounded error
        # rather than looping indefinitely (see point 4 in the class docstring
        # and BUILD_MAX_HEAD_ADVANCES). Track observed shas to include them
        # in the error message.
        head_advances = 0
        observed_shas: list[str] = []
        # The run id the one rerun was fired against, and how many more
        # polls of that run get benefit-of-the-doubt on a stale
        # completed/non-success echo (see BUILD_RERUN_STALE_GRACE_POLLS and
        # point 3 in the class docstring). 0 means "no grace in effect" —
        # either no rerun has fired yet, or its grace window has lapsed.
        reran_run_id: int | None = None
        stale_grace_polls_remaining = 0

        max_polls = BUILD_POLL_TIMEOUT_S // BUILD_POLL_INTERVAL_S
        # A countdown rather than `for poll_count in range(max_polls)` so the
        # self-heal rerun below can reset it: a first build that fails late
        # (say, poll 55 of 60) would otherwise leave the healed rerun only
        # the few polls left in the *original* budget to complete in,
        # starving it of the time a fresh build actually needs. Bounded:
        # this reset can fire at most once per watched sha (gated by
        # `rerun_attempted`), so the worst case is two full budgets per sha
        # — never unbounded. Note this countdown is NOT reset merely because
        # the watched sha advances — only an actual rerun resets it — so the
        # overall timeout still bounds the invocation even across an advance.
        polls_remaining = max_polls
        # Every poll made, whatever reset the countdown, against the ceiling
        # for a run that is still going (BUILD_RUNNING_TIMEOUT_S).
        polls_made = 0
        running_max = BUILD_RUNNING_TIMEOUT_S // BUILD_POLL_INTERVAL_S
        runs: list[dict] = []
        while polls_remaining > 0:
            new_sha = github.head_sha(agent.repo_full_name)
            if sha is not None and new_sha != sha:
                head_advances += 1
                # The cap exists because nothing else pushes to a repo the
                # room owns, so more movement than the setup PR explains is
                # an anomaly worth stopping for. On a team's own repo that
                # reasoning does not hold: other people push there, and a
                # head that keeps moving is ordinary. The watch restarts on
                # each new head and the overall poll budget below -- which
                # an advance never resets -- is what bounds the step.
                if head_advances > BUILD_MAX_HEAD_ADVANCES and not is_connected(agent):
                    if sha not in observed_shas:
                        observed_shas.append(sha)
                    if new_sha not in observed_shas:
                        observed_shas.append(new_sha)
                    raise RuntimeError(
                        f"head advanced more than {BUILD_MAX_HEAD_ADVANCES} times — "
                        f"repository is receiving unexpected pushes (observed shas: "
                        f"{observed_shas!r})"
                    )
                if new_sha not in observed_shas:
                    observed_shas.append(new_sha)
                log.info(
                    "BuildStep head for %s advanced from %s to %s mid-poll; "
                    "switching to watch the new commit",
                    agent.repo_full_name, sha, new_sha,
                )
                advance_note = f"head advanced to {new_sha[:8]}"
                # A new commit gets its own one-rerun heal budget — the old
                # sha's rerun (if any, including any grace still in effect
                # for it) has no bearing on this one.
                rerun_attempted = False
                healed_conclusion = None
                reran_run_id = None
                stale_grace_polls_remaining = 0
                redeploy_asked = False
            sha = new_sha

            runs = github.runs_for_commit(agent.repo_full_name, sha)
            polls_remaining -= 1
            polls_made += 1
            still_running = False

            # This poll gets the benefit of the doubt on a stale
            # completed/non-success echo if a grace window is still open —
            # consumed here (not only when it's actually used) so the
            # window is a bounded number of *polls* since the rerun, not a
            # bounded number of *stale sightings*.
            in_stale_grace = stale_grace_polls_remaining > 0
            if stale_grace_polls_remaining > 0:
                stale_grace_polls_remaining -= 1

            # Empty means CI hasn't registered a run against this commit
            # yet (registration lag right after the push) — keep polling,
            # this is not a failure.
            if runs:
                # Newest-first; a commit normally has exactly one CI run,
                # but if more than one somehow exists (e.g. a manual
                # workflow_dispatch alongside the push-triggered run) the
                # most recent is the relevant one. On a team's repository the
                # commit also carries the team's own workflows: the platform's
                # build is the one watched when it is there.
                run = next((r for r in runs if r.get("workflow") == PLATFORM_WORKFLOW), runs[0])
                still_running = run.get("status") in ("queued", "in_progress")
                if run.get("status") == "completed":
                    run_id = run.get("id")
                    conclusion = run.get("conclusion")
                    if (conclusion == "success" and run.get("workflow") in (PLATFORM_WORKFLOW, None)
                            and _ended_before(run, agent.created_at)):
                        # Point 6: this commit was built and deployed before the
                        # agent existed, so its deploy went to a namespace a
                        # destroy has since removed. Run it again, once.
                        if not redeploy_asked:
                            redeploy_asked = True
                            log.info(
                                "build run %s for commit %s ended before %s was created; "
                                "running it again so it deploys",
                                run_id, sha, agent.name,
                            )
                            try:
                                github.rerun(agent.repo_full_name, run_id)
                            except ClientError as exc:
                                log.warning("build run %s could not be run again: %s", run_id, exc)
                                raise RuntimeError(
                                    f"the last build of commit {sha[:8]} was for an agent since "
                                    "destroyed, and GitHub did not run it again (it refuses a run "
                                    "over 30 days old): push a commit to the repository, then Retry"
                                ) from None
                            polls_remaining = max_polls
                        if polls_remaining > 0:
                            _sleep(BUILD_POLL_INTERVAL_S)
                        continue
                    if conclusion == "success":
                        notes = []
                        if redeploy_asked:
                            notes.append("ran again: its first deploy was for an agent since destroyed")
                        if healed_conclusion is not None:
                            notes.append(f"healed a {healed_conclusion} run")
                        if advance_note is not None:
                            notes.append(advance_note)
                        suffix = f" ({'; '.join(notes)})" if notes else ""
                        return (
                            f"build run {run_id} succeeded for commit {sha}{suffix}"
                        )
                    standing = _setup_pr_standing(ctx)
                    if standing is not None and standing.get("status") == "awaiting_pr":
                        # Point 5: this commit cannot build until the setup
                        # pull request is in, and the platform left it for a
                        # person. Park on it.
                        raise _setup_pr_waiting(standing)
                    if standing is not None and standing.get("status") == "provisioning":
                        # The platform is still writing that pull request.
                        # Neither rerun nor judge the run until it says which.
                        log.info(
                            "build run %s for commit %s ended %r while the platform "
                            "is still provisioning; not judging it yet",
                            run_id, sha, conclusion,
                        )
                    elif in_stale_grace and run_id == reran_run_id:
                        # Almost certainly gh's read-after-write lag echoing
                        # the pre-rerun payload back at us, not a genuine
                        # second failure — ignore and keep polling. See
                        # BUILD_RERUN_STALE_GRACE_POLLS / docstring point 3.
                        log.info(
                            "build run %s for commit %s still reports stale "
                            "pre-rerun conclusion %r after rerun; ignoring "
                            "(%d grace poll(s) left)",
                            run_id, sha, conclusion, stale_grace_polls_remaining,
                        )
                    elif not rerun_attempted:
                        rerun_attempted = True
                        healed_conclusion = conclusion
                        reran_run_id = run_id
                        log.info(
                            "build run %s for commit %s completed with conclusion "
                            "%r; auto-rerunning once",
                            run_id, sha, conclusion,
                        )
                        github.rerun(agent.repo_full_name, run_id)
                        # Keep polling the same sha/run — gh reruns reuse
                        # the run's id rather than minting a new one. Reset
                        # the budget: see the countdown comment above.
                        polls_remaining = max_polls
                        stale_grace_polls_remaining = BUILD_RERUN_STALE_GRACE_POLLS
                    else:
                        raise RuntimeError(
                            f"build run {run_id} completed with conclusion "
                            f"{conclusion!r} for commit {sha}: "
                            f"{_where_the_run_stands(github, agent.repo_full_name, run)} "
                            "(after an automatic rerun already failed once this "
                            "invocation)"
                        )

            if polls_remaining <= 0 and still_running and polls_made < running_max:
                # The budget is spent and the run is alive: one more poll, and
                # again, up to the ceiling. The step stays in progress.
                polls_remaining = 1
            if polls_remaining > 0:
                _sleep(BUILD_POLL_INTERVAL_S)

        if redeploy_asked:
            standing = (
                "a build was asked to run again so it deploys, and it had not "
                "finished"
            )
        else:
            standing = (
                _where_the_run_stands(github, agent.repo_full_name, runs[0])
                if runs
                else "no CI run has registered for this commit yet"
            )
        raise RuntimeError(
            f"timed out waiting for build run to complete after "
            f"{polls_made * BUILD_POLL_INTERVAL_S}s for commit {sha}: {standing}"
        )


def _ended_before(run: dict, created_at: datetime | None) -> bool:
    """Whether a completed run last changed before `created_at`. A run with no
    time on it (a client that does not report one) counts as fresh."""
    stamp = run.get("updated_at")
    if not stamp or created_at is None:
        return False
    try:
        ended = datetime.fromisoformat(str(stamp))  # Python 3.11+ reads the trailing Z
    except ValueError:
        return False
    created = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    return ended < created


def _setup_pr_standing(ctx: Ctx) -> dict | None:
    """The platform's status for a connected agent's app, for BuildStep's
    point 5; None for a composed agent (its setup pull request is never
    left for a person, so there is nobody to wait for), an agent with no
    app, or a platform that could not be read."""
    agent = ctx.agent
    gojira = getattr(ctx.clients, "gojira", None)
    if not is_connected(agent) or gojira is None or agent.gojira_app_id is None:
        return None
    try:
        return gojira.app_status(agent.gojira_app_id)
    except ClientError as exc:
        log.warning("build step: platform status for %s could not be read: %s", agent.name, exc)
        return None


def _where_the_run_stands(github: GitHubClient, repo: str, run: dict) -> str:
    """One clause naming where a CI run is, for the card: the job and step
    that ended badly (failed, cancelled, timed out), or the job and step
    still running, read from the run's jobs. A job that concluded badly
    with no such step (a runner that fell over before the steps began) is
    named as that.

    Falls back to the run's own status when the jobs cannot be read, and
    says only that: a `ClientError` from gh carries the command line and
    whatever gh printed (URLs, auth hints), which belongs in the log and not
    on a card every viewer of the agent can read -- the same rule
    `CONNECTED_WIRE_GITHUB_UNAVAILABLE` states. Only `ClientError` is
    absorbed; anything else is a programming error and surfaces as one.

    Reads at most once, only when a step is about to raise: this is the
    detail an operator wants on a failed card, not a per-poll cost.
    """
    run_id = run.get("id")
    status = run.get("status")
    conclusion = run.get("conclusion")
    verdict = f"run {run_id} {status}" + (f"/{conclusion}" if conclusion else "")
    try:
        jobs = github.run_jobs(repo, run_id)
    except ClientError as exc:
        log.warning("build step: jobs of run %s in %s could not be read: %s", run_id, repo, exc)
        return f"{verdict} (its jobs could not be read)"
    # A run still going is described by where it IS: a job may have absorbed
    # an earlier step's failure (continue-on-error) and kept going, and the
    # step still running is the one an operator is waiting on. A run that
    # concluded is described by what ended it.
    if status != "completed":
        for job in jobs:
            running = next(
                (s for s in job.get("steps") or [] if s.get("status") == "in_progress"), None
            )
            if running is not None:
                return (
                    f"{verdict}: job {job.get('name')!r} is still running step "
                    f"{running.get('name')!r}"
                )
    for job in jobs:
        steps = job.get("steps") or []
        ended_badly = next((s for s in steps if _step_ended_badly(s)), None)
        if ended_badly is not None:
            how = ended_badly.get("conclusion")
            verb = "failed at step" if how == "failure" else f"ended {how!r} at step"
            return f"{verdict}: job {job.get('name')!r} {verb} {ended_badly.get('name')!r}"
    for job in jobs:
        running = next((s for s in job.get("steps") or [] if s.get("status") == "in_progress"), None)
        if running is not None:
            return (
                f"{verdict}: job {job.get('name')!r} is still running step "
                f"{running.get('name')!r}"
            )
    for job in jobs:
        how = job.get("conclusion")
        if job.get("status") == "completed" and how not in (None, "success", "skipped"):
            return f"{verdict}: job {job.get('name')!r} concluded {how!r} with no failing step"
        if job.get("status") != "completed":
            return f"{verdict}: job {job.get('name')!r} is {job.get('status')} with no step started"
    return verdict


def _step_ended_badly(step: dict) -> bool:
    """A completed step whose conclusion is anything but success or skipped:
    failure, cancelled, timed_out, action_required -- the outcomes a card
    should name."""
    return step.get("status") == "completed" and step.get("conclusion") not in (
        None,
        "success",
        "skipped",
    )


# --- DeployStep -------------------------------------------------------------------


class DeployStep:
    """Waits for the generated Deployment's rollout to finish, then verifies
    the *live* spec actually carries WireStep's contract before declaring
    victory.

    Defense-in-depth for a field incident: a regeneration-PR's `kubectl
    apply` raced WireStep's own apply and landed last, leaving the live
    Deployment on an older, unwired tree — no model env, no KSA. `rollout_ok`
    alone couldn't catch this: the older tree rolled out perfectly cleanly,
    it just wasn't the generation the wire step intended. DeployStep passed,
    and the gap only surfaced two steps later as a confusing HelloStep
    failure. Task 1 (this plan) serializes the generated CI so the race
    itself shouldn't recur, but this check catches the *symptom* — a live
    spec missing the wired contract — structurally, regardless of root
    cause, right where the wiring is knowable and the remediation (retry
    once the latest run has landed) is obvious.
    """

    name = "deploy"
    label = "Deploy"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        kubectl = ctx.clients.kubectl

        if not kubectl.rollout_ok(namespace=agent.name, deploy=agent.name):
            raise RuntimeError(f"rollout failed for {agent.name}/{agent.name}")

        # The wired model env is the two Vertex variables, and only when the
        # agent reaches Vertex directly. Through the room's model gateway the
        # model access is the `<name>-models` Secret (envFrom, which the env
        # names do not list) and the model block in the bundle, so there is
        # no env name to look for; the service account check below is the
        # live-spec contract a gateway agent carries.
        if not gateway_on(ctx.config):
            env_names = kubectl.deploy_env_names(namespace=agent.name, deploy=agent.name)
            missing = [var for var in VERTEX_ENV_KEYS if var not in env_names]
            if missing:
                raise RuntimeError(
                    f"live spec for {agent.name}/{agent.name} is missing wired model "
                    f"env {missing!r} (live env names: {env_names!r}) — a concurrent "
                    "CI apply may have raced the wire step's own apply and landed an "
                    "older tree; retry after the latest run completes"
                )

        expected_sa = f"agent-{agent.name}"
        actual_sa = kubectl.deploy_service_account(namespace=agent.name, deploy=agent.name)
        if actual_sa != expected_sa:
            raise RuntimeError(
                f"live spec for {agent.name}/{agent.name} has service account "
                f"{actual_sa!r}, expected {expected_sa!r} — a concurrent CI apply "
                "may have raced the wire step's own apply and landed an older "
                "tree; retry after the latest run completes"
            )

        return f"rollout ok for {agent.name}; live spec verified"


# --- HelloStep --------------------------------------------------------------------


def _earn_capability(ctx: Ctx) -> None:
    """Generate this agent's capability sentence and push it to its card —
    the "capability is earned" moment (persona-metadata plan, Task 3),
    hooked onto HelloStep's tail, right after first contact succeeds.

    Global Constraints: capability generation must NEVER block readiness —
    every failure here (persona/skill/tooling lookups, the model call
    itself, the card commit, the directory resync below) is caught, logged,
    and swallowed; HelloStep's own reply is already recorded on `ctx.agent`
    by the time this runs and nothing this function does can undo that.

    Four independent boundaries, deliberately: generation (persona body +
    skill descriptions + tooling filenames -> one capability string) is one
    unit — any failure there leaves `agent.capability` untouched (null,
    unless a prior earn/PATCH/Regenerate already set it). Once generation
    succeeds, `agent.capability` is stored on the row immediately (the row
    is the room's own truth), and ONLY THEN is the roster/self.md refresh
    below fired, in its own boundary, before the card commit is even
    attempted: neither redelivery reads or waits on the GitHub card, so
    there is no reason to gate one on the other. The card commit is a
    further, independent boundary: a failure there leaves the just-stored
    capability in place but the card uncommitted (logged), since delivery
    is best-effort and a later Regenerate can always retry it. This
    ordering is why `tooling_filenames_for` swallows its own github-side
    failures internally (never propagating into the generation boundary);
    otherwise a broken GitHub client would prevent generation (and the row
    store) from ever happening at all, when the only thing it should
    actually block is the card commit.

    A fourth, best-effort tail (colleagues switchboard plan, Task 4b): only
    after that card commit actually SUCCEEDS, and only when the switchboard
    is configured, re-run `kobo_api.directory.sync_directory` so the
    directory's own copy of the card picks up the capability line
    `DirectoryStep` (which ran earlier in the pipeline now, before HelloStep)
    legitimately couldn't have seen yet. A raising cabal client here is
    caught and logged, same discipline as the card-commit boundary above —
    it must never fail HelloStep, and by construction can't touch
    `agent.capability` (already stored) or the just-committed card (already
    committed) either way.
    """
    agent = ctx.agent
    try:
        engine = ctx.session.get_bind()
        persona_body = _resolve_persona_body(ctx.config, ctx.clients.storage, engine, agent)
        skill_descriptions = skill_descriptions_for_agent(engine, agent)
        tooling_filenames = tooling_filenames_for(
            ctx.clients.github,
            ctx.clients.kubectl,
            ctx.clients.agent,
            repo=agent.repo_full_name,
            namespace=agent.name,
            deploy=agent.name,
        )
        capability = generate_capability(
            ctx.clients.name, persona_body, skill_descriptions, tooling_filenames
        )
    except Exception:
        log.warning(
            "capability generation failed for agent %s — leaving capability unset",
            agent.name,
            exc_info=True,
        )
        return

    agent.capability = capability
    # The agent tags itself (2026-09-29): the create form no longer asks
    # for purpose tags, so the first contact is where they come from. Only
    # when it has none: tags a person or the persona builder set stand.
    if not decode_tags(agent.purpose_tags):
        tags = generate_tags(ctx.clients.name, persona_body, capability, agent.group_name)
        if tags:
            agent.purpose_tags = encode_tags(tags)

    try:
        # Roster refresh lane (Task 6): the room's regenerated view of this
        # agent (its colleagues.md line, and its own self.md) reaches
        # everyone affected the moment capability distills -- own boundary,
        # ahead of the card commit below, since neither redelivery touches
        # GitHub at all. Best-effort and switchboard-gated internally;
        # this outer try/except is belt-and-suspenders against a coding
        # bug in the refresh path itself, matching every other boundary
        # here (capability generation must never block readiness).
        refresh_after_capability_distill(ctx.clients, ctx.config, ctx.session, agent)
    except Exception:
        log.warning(
            "roster/self-knowledge refresh failed for agent %s after capability "
            "distilled; affected rosters and this agent's self.md may be stale "
            "until the next change",
            agent.name,
            exc_info=True,
        )

    try:
        commit_card_metadata(
            ctx.clients.github,
            agent.repo_full_name,
            team=agent.team,
            purpose_tags=decode_tags(agent.purpose_tags),
            capability=capability,
        )
    except ClientError:
        log.warning(
            "card commit failed for agent %s — capability stored, card left "
            "uncommitted (Regenerate can retry)",
            agent.name,
            exc_info=True,
        )
    else:
        if cabal_enabled(ctx.config):
            try:
                sync_directory(ctx.clients.github, ctx.clients.cabal, ctx.config, agent)
            except Exception:
                log.warning(
                    "directory resync failed for agent %s after the capability "
                    "card commit — the directory's copy stays without the "
                    "capability line until the next successful resync",
                    agent.name,
                    exc_info=True,
                )


def _make_first_contact(ctx: Ctx, hello_text: str) -> str:
    """One attempt at first contact, via whichever path is selected:
    directly over the agent's a2a endpoint (`ctx.clients.agent.hello`, the
    legacy path) or, when the switchboard is wired, by relaying the same
    a2a task envelope through it (`ctx.clients.cabal.relay`).

    Contact path selection (colleagues switchboard plan, Task 4b): when
    `cabal_enabled(ctx.config)` is true AND `ctx.clients.cabal` is actually
    wired (either gate alone isn't enough, same two-gate discipline the
    chat route already uses), the relay path builds the exact same task
    envelope shape `_build_task_envelope` produces (never a forked shape)
    and reads the reply back through `_extract_relay_reply`, the identical
    helper the chat route uses (`kobo_api.clients`), so the two callers can
    never drift on how a relayed reply is read. When the switchboard isn't
    wired, the direct path runs completely unchanged: byte-identical to
    before Task 4b, Global Constraints' "org keys optional = feature off =
    legacy behavior".

    Raises `ClientError` (a `CabalError` from `relay` itself or from
    `_extract_relay_reply` on a malformed reply is a subclass) on failure,
    and on a reply whose task the agent marked failed (`_relay_turn_failed`);
    `HelloStep.run` is this function's only caller and is what retries it.
    """
    agent = ctx.agent
    if cabal_enabled(ctx.config) and ctx.clients.cabal is not None:
        envelope = _build_task_envelope([{"role": "user", "text": hello_text}])
        raw = ctx.clients.cabal.relay(agent.name, envelope)
        reply = _extract_relay_reply(raw)
        if _relay_turn_failed(raw):
            # The agent could not carry the turn out and the text is the
            # reason. Not first words: another attempt, then a failed step
            # that says so.
            raise CabalError(f"the agent could not answer: {reply[:300]}")
        return reply
    return ctx.clients.agent.hello(namespace=agent.name, service=agent.name, text=hello_text)


class HelloStep:
    """First contact: says hello to the freshly-deployed agent, the "one-
    click" pipeline's last step. Contact itself is one attempt of
    `_make_first_contact` (see there for the direct-vs-relay path
    selection); this class's own job is retrying that attempt and, once it
    succeeds, running the capability tail.

    Retry (live incident 2026-08-27): a brand-new agent's minutes-old
    service account and workload-identity binding can still be propagating
    when first contact is made, so a `ClientError`/`CabalError` here, on
    either path, gets up to `HELLO_RETRY_ATTEMPTS` tries, `HELLO_RETRY_
    BACKOFF_S` apart (the module's own `_sleep` seam, never a real sleep in
    a test), before it's left to propagate up to the engine's own per-step
    try/except: failing this step exactly the way an uncaught `ClientError`
    from `hello()` always has, same retryable semantics, just absorbing a
    known transient window first instead of making the operator click Retry
    for it by hand. This ordering only works because `DirectoryStep` now
    runs BEFORE this step (Task 4b's reorder): the agent is already
    registered in the switchboard's directory by the time first contact
    needs to ride its relay.

    Its tail (`_earn_capability`, persona-metadata plan Task 3, extended by
    Task 4b's directory resync) generates this agent's capability sentence
    and pushes it to its card. Wrapped in its own defensive try/except here
    too (belt-and-suspenders on top of `_earn_capability`'s own internal
    boundaries) so that even a bug in that code path could never turn a
    successful first contact into a failed HelloStep: capability
    generation must never block readiness.
    """

    name = "hello"
    label = "First contact"

    def run(self, ctx: Ctx) -> str:
        agent = ctx.agent
        hello_text = "hello! how did you get here?"

        reply: str | None = None
        for attempt in range(1, HELLO_RETRY_ATTEMPTS + 1):
            try:
                reply = _make_first_contact(ctx, hello_text)
                break
            except ClientError:
                if attempt == HELLO_RETRY_ATTEMPTS:
                    raise
                log.warning(
                    "hello attempt %d/%d failed for agent %s, retrying in "
                    "%ds (fresh-identity propagation window)",
                    attempt,
                    HELLO_RETRY_ATTEMPTS,
                    agent.name,
                    HELLO_RETRY_BACKOFF_S,
                    exc_info=True,
                )
                _sleep(HELLO_RETRY_BACKOFF_S)
        agent.first_reply = reply

        try:
            _earn_capability(ctx)
        except Exception:
            log.warning(
                "capability generation/card commit crashed unexpectedly for "
                "agent %s",
                agent.name,
                exc_info=True,
            )

        try:
            # What the agent holds and how the room works (`kobo_api.
            # room_notes`), so its first conversation already knows its own
            # repository and its access. The worker's pass keeps both true
            # from here on, and sends them if this misses.
            room_notes.deliver(ctx.clients, ctx.config, agent, room_notes.revokes(ctx.session, agent.name))
        except Exception:
            log.warning(
                "the room notes could not be delivered to agent %s at first contact",
                agent.name,
                exc_info=True,
            )

        return f"agent replied: {reply!r}"


# --- DirectoryStep (colleagues switchboard plan, Task 2: the directory seam) ------


class DirectoryStep:
    """Registers the freshly-deployed agent in the switchboard's directory
    (`kobo_api.directory.sync_directory`) — runs right BEFORE `HelloStep`
    (colleagues switchboard plan, Task 4b's reorder: agents compose LOCKED,
    only switchboard-signed calls accepted, so first contact needs the
    agent already registered before it can ride the relay). The card
    registered here legitimately lacks a capability line yet — that's
    earned moments later, on HelloStep's own tail, whose best-effort
    resync backfills the directory's copy once it exists; this step makes
    no attempt to generate or wait for one itself.

    Global Constraints: org config is boot-time only, and an absent
    switchboard means the feature is off everywhere — `cabal_enabled` being
    false makes this step a plain no-op that returns normally (DONE), so a
    room with no switchboard configured stays exactly as green on this step
    as it was before the step existed. When the switchboard IS configured,
    any `sync_directory` failure (a card-fetch problem, a non-2xx
    `graduate`) is left to propagate — the engine's own per-step try/except
    (`kobo_api.provisioner._run_pipeline_body`) turns that into a FAILED row
    the product's existing Retry already knows how to re-run, same as every
    other step here. Either way this step never blocks or reruns anything
    earlier in the chain — its own outcome is the only thing it can affect.
    """

    name = "directory"
    label = "Joins the agent directory"

    def run(self, ctx: Ctx) -> str:
        if not cabal_enabled(ctx.config):
            return "switchboard not configured; nothing to register"
        if is_directory(ctx.agent):
            # The card is in the composed folder, not in a repository (#207).
            sync_directory_from_path(
                ctx.clients.cabal, ctx.config, ctx.agent, agent_directory(ctx.config, ctx.agent.name) / "bundle"
            )
        elif is_contract(ctx.agent):
            # No repository (#655): the running agent serves its card, and the
            # files this run composed are the fallback while it is not up yet.
            card = served_card(ctx.config, ctx.agent.name)
            if card is not None:
                register_card(ctx.clients.cabal, ctx.config, ctx.agent, card)
            else:
                sync_directory_from_path(ctx.clients.cabal, ctx.config, ctx.agent, composed_bundle_dir(ctx))
        else:
            sync_directory(ctx.clients.github, ctx.clients.cabal, ctx.config, ctx.agent)
        return f"registered {ctx.agent.name} in the directory"
