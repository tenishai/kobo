"""Two tool gateways at once: the one the room has, and agentgateway beside it.

A room moves to agentgateway by what the permission service carries. Every
MCP server the room connects moves, all of them at once: a server an admin
connected by its address, and the vendors' own servers (Datadog, GitHub's
read target and its write target, Amplitude, Atlassian). agentgateway reaches
each through the permission service, which holds its credential and knows its
address (`admin_integrations.carried_target` says which targets those are).
The first gateway keeps its own handlers, and a target only it holds the
credential for (a vendor connected with a plain token). Nothing else stays.
So a room names both gateways, and an agent's bundle holds both blocks
(`composer._tools_block`, `gateway_block.adopt_gateway`).

The room still drives one admin interface (`liminal_admin.LiminalAdminClient`).
`GatewayPair` answers it for the two:

- **A target** goes to the gateway that serves its kind. A server the
  permission service carries goes to agentgateway and comes off the first
  gateway, which is where it was before the room named a second.
  `list_targets` leaves out a server the first gateway still serves and
  agentgateway does not, so the pass that fills in a missing target
  (`admin_integrations.reconcile_targets`) is also the pass that moves the
  servers a room already had.
- **The servers move after the agents.** An agent reaches agentgateway only
  once its pod holds its token and its bundle names the gateway
  (`gateway_block.adopt_gateway`). Until `ready()` says every agent does, a
  server stays on the first gateway, new ones included, and is listed there;
  then all of them move on one pass. Moved first, a server would be out of
  reach of every agent still on its way. A server that has moved stays moved
  (`serves`): an agent made later is on its way for a few minutes, and a
  server saved in that time is put where the other agents already reach it.
- **A grant** is written to both, whole. Each gateway reads the part it
  serves: a scope or a target it does not know opens nothing there.
- **Reading a grant back** answers with the first gateway's, except for the
  scopes and targets agentgateway serves. A target counts as held only when
  agentgateway holds it. A scope counts as held only when both gateways hold
  it: the scope that opens a vendor's server on agentgateway also opens the
  first gateway's handler for that vendor. A grant that either gateway has
  lost a part of is then short of what the agent's permissions owe, and the
  heal pass writes both.
- **A toolset the permission service serves itself** (a target whose spec
  names `liminal_admin.SERVICE_PATH`) takes the place of the first gateway's
  handler of the same name, and the agents see one of the two. Such a target
  is only ever put on agentgateway. While it is there the cards answer the
  service's card for that name and not the first gateway's (`cards`), so the
  lane a permission earns keeps its scope, its handler name and its allow
  pattern, and no agent's bundle changes. The grant written to the first
  gateway leaves that name out of its handlers (`grant`), and the pass that
  puts the target takes the name off the grants the first gateway already
  holds (`let_go`). A grant reads as holding the name when agentgateway's
  does, as for any target, so the heal pass finds nothing to write. When the
  target goes, the name reads as missing, and the heal pass writes it back
  to both.
- **What an agent did** is read from both. The first gateway keeps an audit
  of its own; a call through agentgateway is recorded by the permission
  service, and `AgentGatewayAdmin.audit` answers it in the first gateway's
  row shape. `audit` is the two lists as one, newest first, and a side that
  does not answer leaves the other's rows. `last_call` is the newer of the
  two sides' newest calls.
- The cloud sign-in checks are the first gateway's own.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from kobo_api.clients import ClientError
from kobo_api.liminal_admin import (
    SERVICE_PATH,
    GatewayGrant,
    TargetNotFound,
    last_audited_call,
)

log = logging.getLogger(__name__)


class GatewayPair:
    """`LiminalAdminClient` for a room with two gateways. `first` is the gateway
    the room had, which keeps its own handlers; `servers` the one that serves
    every MCP server the permission service carries, a vendor's own included;
    `is_server(spec)` says whether a target's spec is such a server's
    (`admin_integrations.carried_target`); and `ready()` whether the agents
    can reach `servers` yet (no `ready`: they can)."""

    def __init__(
        self, first, servers, *, is_server: Callable[[dict[str, Any]], bool],
        ready: Callable[[], bool] | None = None,
    ):
        self._first = first
        self._servers = servers
        self._is_server = is_server
        self._ready = ready

    def _moving(self) -> bool:
        """Whether carried servers go to `servers` yet. Unanswerable is no:
        a server left where it is still works."""
        if self._ready is None:
            return True
        try:
            return bool(self._ready())
        except Exception:
            log.exception("could not tell whether the agents reach the second gateway; servers stay")
            return False

    # ---- targets -----------------------------------------------------------

    def list_targets(self) -> list[dict]:
        moved = self._servers.list_targets()
        names = {str(t.get("name")) for t in moved}
        moving = self._moving()
        kept = [
            t for t in self._first.list_targets()
            if str(t.get("name")) not in names and not (moving and self._is_server(t.get("spec") or {}))
        ]
        return sorted([*kept, *moved], key=lambda t: str(t.get("name")))

    def serves(self, name: str) -> bool:
        """Whether `servers` is where a carried server named `name` is served,
        or where a put of it goes now: the agents reach `servers`, or the
        server is there already. The second half keeps the answer the same
        while an agent made after the move is still on its way. It is what
        `admin_integrations.service_carries` asks, since a call goes through
        the permission service only on its way through `servers`. A list that
        cannot be read is no."""
        if self._moving():
            return True
        try:
            return name in {str(t.get("name")) for t in self._servers.list_targets()}
        except ClientError as exc:
            log.warning("could not tell whether the second gateway serves %s; taken as no: %s", name, exc)
            return False

    def put_target(self, name: str, spec: dict) -> dict:
        if SERVICE_PATH in spec:
            # The first gateway has a handler of this name and is never given a target of it.
            if not self.serves(name):
                raise ClientError(f"the {name} tools wait until the agents reach the gateway that serves them")
            return self._servers.put_target(name, spec)
        if not self._is_server(spec) or not self.serves(name):
            return self._first.put_target(name, spec)
        out = self._servers.put_target(name, spec)
        # Served twice, an agent would be offered every one of its tools twice.
        try:
            self._first.delete_target(name)
        except TargetNotFound:
            pass
        return out

    def delete_target(self, name: str) -> dict:
        found = None
        # A toolset the permission service serves is on agentgateway alone: what the first
        # gateway has of that name is a handler, which is not the room's to remove.
        gateways = (self._servers,) if name in self._served()[2] else (self._servers, self._first)
        for gateway in gateways:
            try:
                found = gateway.delete_target(name)
            except TargetNotFound:
                continue
        if found is None:
            raise TargetNotFound(f"neither gateway serves a {name} target")
        return found

    # ---- grants ------------------------------------------------------------

    def _served(self) -> tuple[set[str], set[str], set[str]]:
        """The (scopes, targets) agentgateway serves now, and which of those
        targets are toolsets the permission service serves itself: each
        stands in for the first gateway's handler of the same name."""
        scopes: set[str] = set()
        targets: set[str] = set()
        own: set[str] = set()
        for target in self._servers.list_targets():
            spec = target.get("spec") or {}
            targets.add(str(target.get("name")))
            scopes.update(s for s in (spec.get("required_scope"), *(spec.get("tool_scopes") or {}).values()) if s)
            if SERVICE_PATH in spec:
                own.add(str(target.get("name")))
        return scopes, targets, own

    def list_grants(self) -> list[GatewayGrant]:
        scopes, targets, _ = self._served()
        theirs = {g.persona: g for g in self._servers.list_grants()}
        out: list[GatewayGrant] = []
        for grant in self._first.list_grants():
            other = theirs.pop(grant.persona, None)
            if other is None or other.issuer != grant.issuer:
                other_scopes: set[str] = set()
                other_targets: set[str] = set()
            else:
                # Held on both: the first gateway's handlers read some of these scopes too.
                other_scopes = set(other.scopes) & scopes & set(grant.scopes)
                other_targets = targets if other.allowed_handlers is None else set(other.allowed_handlers) & targets
            out.append(GatewayGrant(
                issuer=grant.issuer, persona=grant.persona,
                scopes=tuple(sorted((set(grant.scopes) - scopes) | other_scopes)),
                allowed_handlers=None if grant.allowed_handlers is None else tuple(
                    sorted((set(grant.allowed_handlers) - targets) | other_targets)),
            ))
        # One only agentgateway holds: shown, so it can be set right or taken away.
        out.extend(theirs.values())
        return out

    def grant(self, grant: GatewayGrant) -> None:
        """Whole to agentgateway. To the first gateway without the handlers
        the permission service serves on agentgateway now: the agent reaches
        those tools there, under the same names. A grant that allows every
        handler is not narrowed. A list that cannot be read leaves the grant
        whole, and the next pass over the targets takes the names off it
        (`let_go`)."""
        first = grant
        if grant.allowed_handlers is not None:
            try:
                own = self._served()[2]
            except ClientError as exc:
                log.warning("could not tell which tools the permission service serves; %s's grant goes whole: %s",
                            grant.persona, exc)
                own = set()
            if own & set(grant.allowed_handlers):
                first = GatewayGrant(issuer=grant.issuer, persona=grant.persona, scopes=grant.scopes,
                                     allowed_handlers=tuple(h for h in grant.allowed_handlers if h not in own))
        self._both(lambda gateway: gateway.grant(first if gateway is self._first else grant))

    def let_go(self) -> list[str]:
        """Take off the first gateway's grants each handler the permission
        service serves on agentgateway now, for every agent whose grant on
        agentgateway names it too, and name the agents whose grant was
        written. `grant` writes them that way from then on; this is for a
        grant written before the target arrived, or one something else set
        back. The pass that puts such a target calls it
        (`admin_integrations.reconcile_targets`). A grant that allows every
        handler is not narrowed, and a grant only the first gateway holds is
        left as it is. One agent's refusal never stops the rest."""
        own = self._served()[2]
        if not own:
            return []
        theirs = {(g.issuer, g.persona): g for g in self._servers.list_grants()}
        written: list[str] = []
        for grant in self._first.list_grants():
            other = theirs.get((grant.issuer, grant.persona))
            if grant.allowed_handlers is None or other is None:
                continue
            twice = set(grant.allowed_handlers) & (own if other.allowed_handlers is None else own & set(other.allowed_handlers))
            if not twice:
                continue
            try:
                self._first.grant(GatewayGrant(
                    issuer=grant.issuer, persona=grant.persona, scopes=grant.scopes,
                    allowed_handlers=tuple(h for h in grant.allowed_handlers if h not in twice)))
            except ClientError as exc:
                log.warning("%s's grant on the first gateway still names %s: %s", grant.persona, ", ".join(sorted(twice)), exc)
                continue
            written.append(grant.persona)
        return sorted(written)

    def revoke(self, issuer: str, persona: str) -> None:
        self._both(lambda gateway: gateway.revoke(issuer, persona))

    def _both(self, write: Callable[[Any], None]) -> None:
        """Write to each gateway even when the other refuses, then say the
        first refusal: one gateway that is down must not leave the other
        holding a grant the room has just taken away."""
        refused: ClientError | None = None
        for gateway in (self._first, self._servers):
            try:
                write(gateway)
            except ClientError as exc:
                refused = refused or exc
        if refused is not None:
            raise refused

    # ---- cards --------------------------------------------------------------

    def cards(self) -> list[dict]:
        """One card for each name: the first gateway's, except for a name the
        permission service serves on agentgateway now, where the card is the
        service's (`AgentGatewayAdmin.cards`). With no such target this is the
        first gateway's answer, and the permission service is not asked. A
        name the service lists no card for has none in this answer, and the
        lanes keep its last card for a while (`gateway_lane.VANISHED_GRACE_S`).
        Any failure raises `ClientError`, so the caller keeps the cards it had."""
        cards = self._first.cards()
        own = self._served()[2]
        if not own:
            return cards
        theirs = [card for card in self._servers.cards() if card.get("name") in own]
        return [card for card in cards if card.get("name") not in own] + theirs

    # ---- what an agent did ---------------------------------------------------

    def audit(self, *, persona: str, since: float | None = None, limit: int = 200) -> list[dict]:
        """The first gateway's audit rows and the calls the permission service
        recorded on the way through agentgateway, as one list, newest first,
        cut to `limit`. Each side is asked for `limit`, so the cut loses
        nothing newer than what it keeps. One side that does not answer
        (`AgentGatewayAdmin.audit` raises when the permission service does
        not) leaves the other's rows and a line in the log: a list has no
        place to carry what was missed beside the rows. With no row to show
        its refusal is raised, so the page says what it could not read."""
        rows: list[dict] = []
        refused: list[ClientError] = []
        for gateway in (self._first, self._servers):
            try:
                rows.extend(gateway.audit(persona=persona, since=since, limit=limit))
            except ClientError as exc:
                refused.append(exc)
        if refused and not rows:
            raise refused[0]
        for exc in refused:
            log.warning("one gateway did not say what %s did; the other's rows stand: %s", persona, exc)
        return sorted(rows, key=_when, reverse=True)[:limit]

    def last_call(self, *, persona: str, since: float) -> float | None:
        """When either gateway last saw a call from `persona` since `since`,
        in seconds since the epoch: the newer of the first gateway's newest
        audited call (`liminal_admin.last_audited_call`) and the newest the
        permission service recorded (`AgentGatewayAdmin.last_call`). None
        when both saw none. A side that cannot say raises here unless the
        other saw a call, since "none" would claim more than the room read."""
        seen: list[float] = []
        refused: ClientError | None = None
        for ask in (lambda: last_audited_call(self._first, persona=persona, since=since),
                    lambda: self._servers.last_call(persona=persona, since=since)):
            try:
                at = ask()
            except ClientError as exc:
                refused = refused or exc
                continue
            if at is not None:
                seen.append(at)
        if seen:
            return max(seen)
        if refused is not None:
            raise refused
        return None

    # ---- the first gateway's own -------------------------------------------

    def aws_identity(self, audience: str) -> dict[str, str]:
        return self._first.aws_identity(audience)

    def aws_probe(self, role_arn: str, audience: str) -> dict[str, str]:
        return self._first.aws_probe(role_arn, audience)


def _when(row: dict) -> float:
    """An audit row's time for ordering; a row with none goes last."""
    ts = row.get("ts")
    return float(ts) if isinstance(ts, (int, float)) else float("-inf")
