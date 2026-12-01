"""Colleague pass delivery (colleagues switchboard plan, Task 3/B3): mints a
colleague-scoped switchboard token for an agent and delivers it to the
agent's own namespace as a Secret — the "every agent is born with a
colleague pass" feature, riding the exact same delivery rails
`kobo_api.slack_setup.wire_slack` already proved for delivering pasted
Slack tokens to an agent's namespace as a Secret.

One small function, mirroring `kobo_api.directory`'s own shape (a thin,
named wrapper the pipeline calls rather than reaching for `CabalClient`/
`KubectlClient` primitives directly) — kept in its own module rather than
folded into `kobo_api.directory` or `kobo_api.steps`, since minting and
delivering a secret is a distinct responsibility from either registering an
agent in the directory or running a provisioning step.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from kobo_api.clients import CabalClient, KubectlClient
from kobo_api.composer import CABAL_COLLEAGUE_TOKEN_ENV
from kobo_api.sero import SeroClient, deliver_secret

if TYPE_CHECKING:
    from kobo_api.models import Agent


def deliver_pass(
    kubectl: KubectlClient,
    cabal: CabalClient,
    agent: Agent,
    sero: SeroClient | None = None,
) -> dict[str, dict[str, str]]:
    """Mint a colleague-scoped switchboard token for `agent` and deliver it
    to the agent's own namespace as a Secret named `{agent.name}-cabal`
    (the same `{name}-<suffix>` secret-naming convention `wire_slack`'s own
    `{name}-slack` secret already established), carrying it under the
    `CABAL_COLLEAGUE_TOKEN` key — the literal env var name every composed
    agent's `bundle/agent.yaml` `tools.colleagues.token_env` points at
    (`kobo_api.composer._tools_block`), so the agent's own runtime
    (daedalus's `ColleaguesToolProvider`) can read it straight out of its
    process environment once the platform wires this Secret into its
    envFrom (`gojira.yaml`'s `secrets_from`, appended by
    `kobo_api.steps.WireStep`).

    Idempotent by construction, the same way `wire_slack`'s own secret
    delivery is: `apply_secret` upserts, so calling this again (a retried
    `WireStep`) never fails on an already-existing Secret of this name — it
    just re-mints a fresh token and overwrites it. A re-mint on every re-run
    is accepted (the plan's own call): the switchboard's mint endpoint has
    no "return the existing token" mode, and re-minting a fresh 365-day pass
    on a retry is harmless. Since 2026-09-24 the prior passes ARE revoked,
    just before the mint (`CabalClient.revoke_colleague`), so a running agent
    process holding an earlier pass loses it at that moment and picks up the
    new one at its next boot, which the re-wire's own rollout brings.

    Raises `CabalError` (a `ClientError` subclass) on a minting failure, or
    `ClientError` on a secret-delivery failure — both left unwrapped for the
    caller (`WireStep`) to handle exactly like any other step failure. The
    minted token itself is never logged and never appears in any raised
    message: `CabalClient.mint_colleague`'s own docstring covers the mint
    side of that guarantee, and `KubectlClient.apply_secret`'s docstring
    covers the delivery side (the literal value reaches kubectl only via
    argv/stdin, redacted at debug level, never embedded in a raised
    exception).

    `sero`, when the secrets platform's machine lane is configured
    (`Clients.sero`, gated on `Config.sero_enabled`), REPLACES that direct
    Secret write: the token goes to the platform under `apps/<agent>/cabal`,
    recorded against the human who created the agent, and the platform
    delivers it into the agent's namespace as the SAME `{agent.name}-cabal`
    Secret -- so `gojira.yaml`'s `secrets_from` entry, the Deployment's
    envFrom and the running process see the same contract. The one
    difference is timing: that delivery is eventually consistent (the
    cluster catches up when the platform next re-reads the path, within the
    refresh interval this room asks for), where the direct write below is
    in place the moment it returns. Not a fallback pair: when the
    lane is wired and fails, this raises and the step fails, because an
    agent whose Secret is written by both paths has two sources of truth and
    the next sync would quietly undo a human's repair. Unset (the default),
    the direct write below runs exactly as it always has.

    Answers what was issued, as `delivery.restart_onto` takes it: the pass
    before this one stopped working at the revoke below, so a caller with a
    running agent owes it a restart and must not leave that to a build.
    """
    # Take the earlier passes back first (2026-09-24): every re-wire used
    # to add one more live 365-day pass and revoke none. The switchboard
    # refuses every token the subject was issued before the cutoff, and
    # asking BEFORE the mint means the new pass, issued after, is the only
    # one that works and can never fall to its own revocation. A refusal
    # stops the step here, before a pass is minted over it.
    cabal.revoke_colleague(agent.name)
    token = cabal.mint_colleague(agent.name)
    # The brokers refuse a pass issued before this instant (issue #199). Set
    # after the mint, never before: a mint that fails must not leave a cut
    # that refuses the pass the agent still holds. Committed with the step.
    agent.pass_minted_at = datetime.now(UTC)
    if sero is not None:
        deliver_secret(
            sero,
            # The creating human: the pipeline runs in the background with
            # no request behind it, so the email captured at create time on
            # the agent row is the only person there is to name.
            acting_email=agent.created_by,
            agent_name=agent.name,
            purpose="cabal",
            values={CABAL_COLLEAGUE_TOKEN_ENV: token},
            secret_name=f"{agent.name}-cabal",
        )
        return {f"{agent.name}-cabal": {CABAL_COLLEAGUE_TOKEN_ENV: token}}
    kubectl.apply_secret(
        agent.name, f"{agent.name}-cabal", {CABAL_COLLEAGUE_TOKEN_ENV: token}
    )
    return {f"{agent.name}-cabal": {CABAL_COLLEAGUE_TOKEN_ENV: token}}
