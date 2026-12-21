"""Slack events over HTTPS, relayed by the room (issue #371, phase 2 of #304).

Two public routes, served off the same no-identity-proxy backend as the
room's OAuth server and MCP surface (`kobo_api.iap.EXEMPT_PREFIXES`):

- `POST /slack/relay/{relay_id}`: Slack posts an event envelope for one
  agent's app. The relay id is the room's own (minted before the app
  exists, `kobo_api.models.SlackRelayApp`), never the Slack app id, so
  nothing public names the app. The route answers Slack's `url_verification`
  challenge, verifies `X-Slack-Signature` with that app's signing secret
  inside the five-minute `X-Slack-Request-Timestamp` window, drops a
  repeated `event_id`, acks `200` at once (Slack's three-second rule) and
  forwards the envelope to the agent in a background task with
  `X-Kobo-Relay-Secret`. Unknown id and bad signature are a bare 404 and
  401. A token bucket per relay id keeps one app from flooding the room.
  Log lines carry the agent's name and an outcome word, never a body.
  What became of the last hand-off is kept on the app's row too (`taken`,
  `refused`, `lost`), which is what a connected agent's page reads to say
  whether it is taking Slack's messages.
- `POST /slack/relay/{relay_id}/actions` and `.../commands` (issue #484):
  the two things Slack sends that are not events, a click on a button or a
  menu the agent posted and the agent's slash command. Slack posts both as
  a form, signed the same way; the routes verify, answer an empty `200` at
  once and forward JSON to the same agent address the events go to: a
  click's `payload` as Slack sent it (its `type` is `block_actions`), a
  command's fields as one object with `"type": "slash_command"` added.
- `GET /slack/oauth/callback`: where Slack sends the person after Install
  to Slack. `state` is the single-use nonce the room minted for that agent
  (`<relay_id>.<nonce>`, fifteen minutes); the code is exchanged with
  `oauth.v2.access` using the app's client pair, the bot token goes through
  the agent's secrets lane exactly as the paste flow's does, the workspace
  and app name are recorded, the agent is restarted, and the person lands
  back on the agent's Access tab with the Slack row in view (`vendor=slack`
  in the hash). Any failure lands there too, with `slack=failed` added and
  nothing else.

Both routes answer 404 while the org's `slack_relay` switch is off, so a
room that has not turned the flow on has nothing public here.

The agent-side contract (daedalus): `POST <agent endpoint>/slack/events`
with header `X-Kobo-Relay-Secret` equal to the agent's `SLACK_RELAY_SECRET`
and the envelope as the body; `200 {"accepted": true}`. The agent endpoint
is `config.agent_endpoint_template` with the agent's name, the same address
the switchboard uses.

Dedupe and the rate limit are per process, like the MCP speed bump: with two
replicas a retry can land on the other one, and the agent's own dedupe (the
runtime keeps the last two thousand event ids) is the wall that holds.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, quote, urlencode

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import or_, update
from sqlalchemy.orm import Session, sessionmaker

from kobo_api import audit, delivery
from kobo_api.archetypes import ARCHETYPE_TEAM_GUIDE
from kobo_api.clients import ClientError
from kobo_api.config import Config
from kobo_api.kinds import owns_repo
from kobo_api.models import AdminIntegration, Agent, SlackRelayApp
from kobo_api.room_credentials import SLACK_VENDOR, slack_client
from kobo_api.sero import deliver_secret
from kobo_api.slack_setup import (
    ACTIONS_SUFFIX,
    COMMANDS_SUFFIX,
    allow_slack_tools,
    bot_scopes,
)

log = logging.getLogger(__name__)

router = APIRouter()

# Header the agent checks on every forwarded event.
RELAY_SECRET_HEADER = "X-Kobo-Relay-Secret"
# Slack's own headers.
SIGNATURE_HEADER = "X-Slack-Signature"
TIMESTAMP_HEADER = "X-Slack-Request-Timestamp"
# How far a Slack timestamp may sit from the room's clock; Slack's own
# recommendation against replay.
SIGNATURE_WINDOW_S = 300
# `secrets.token_urlsafe(16)` is 22 characters: the relay id's size.
RELAY_ID_BYTES = 16
# The per-agent relay secret, 32 random bytes as url-safe text.
RELAY_SECRET_BYTES = 32
# The install nonce lives this long; the person is on the page when it is minted.
STATE_TTL = timedelta(minutes=15)
# The longest address the install callback is sent back to (`started_from`).
RETURN_TO_MAX = 200
# Slack retries an event up to three times over a few minutes; keeping this
# many ids per process covers a busy workspace's retries many times over.
DEDUPE_MAX = 5000
# Events per second one app may post, and the burst it may save up.
RATE_PER_S = 30.0
RATE_BURST = 30
# How long the room waits on the agent per forwarded event.
FORWARD_TIMEOUT_S = 10.0
# Slack's install page.
SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
# The one sentence the failed redirect carries, as a hash query value.
FAILED_QUERY = "slack=failed"
# The Access tab scrolls to the Slack row and highlights it once when the
# hash carries this; the page clears it after reading.
VENDOR_QUERY = "vendor=slack"


# --- ids, secrets and urls ------------------------------------------------------


def new_relay_id() -> str:
    return secrets.token_urlsafe(RELAY_ID_BYTES)


def new_relay_secret() -> str:
    return secrets.token_urlsafe(RELAY_SECRET_BYTES)


def public_base_url(request: Request, cfg: Config) -> str:
    """The room's address as Slack reaches it: `slack_relay_url`, else the
    address the room declares to the outside for its MCP server
    (`mcp.issuer_base_url`, where this address lived before it had a key of
    its own), else the request's own base. The relay URL and the install
    callback are on the one host the identity proxy leaves open."""
    declared = cfg.slack_relay_url or cfg.mcp.issuer_base_url
    if declared:
        return declared.rstrip("/")
    return str(request.base_url).rstrip("/")


def started_from(request: Request, cfg: Config) -> str | None:
    """Where the person pressing Install has the room open, when that is not
    the room's public address: a room on one machine, opened at a local
    address while Slack reaches it through a tunnel that carries only
    Slack's paths. The install callback sends them back there
    (`SlackRelayApp.oauth_return_to`). A room with its own sign-in names its
    address in its settings (`sign_in.room_url`), and that is the one used.
    A room with no sign-in at all is open at whatever address the request
    came to. None behind an identity proxy alone, whose pages are on the
    public address, and None when the two are the same address."""
    if cfg.sign_in_enabled:
        here = cfg.sign_in.room_url.rstrip("/")
    elif cfg.perimeter:
        return None
    else:
        here = str(request.base_url).rstrip("/")
    if not here or here == public_base_url(request, cfg) or len(here) > RETURN_TO_MAX:
        return None
    return here


def relay_url(base: str, relay_id: str) -> str:
    return f"{base}/slack/relay/{relay_id}"


def callback_url(base: str) -> str:
    return f"{base}/slack/oauth/callback"


def face_url(base: str, relay_id: str) -> str:
    """Where Slack fetches the agent's picture for every message it posts
    (the runtime's SLACK_ICON_URL): under the relay prefix, which the identity
    proxy leaves open, keyed by the relay id rather than the agent's name so
    the room's agent list is not enumerable from outside."""
    return f"{base}/slack/relay/{relay_id}/face.png"


def agent_events_url(cfg: Config, agent_name: str) -> str | None:
    """Where the agent takes forwarded events, or None when the room does
    not know its agents' addresses (no `agent_endpoint_template`)."""
    if not cfg.agent_endpoint_template:
        return None
    return cfg.agent_endpoint_template.format(name=agent_name).rstrip("/") + "/slack/events"


def install_url(client_id: str, state: str, redirect_uri: str, team: str | None = None) -> str:
    """Slack's install page for this app: the bot scopes the manifest
    carries, the room's callback and the single-use state. `team` opens the
    page on that workspace for a person signed in to several; Slack treats
    it as a hint and falls back to its own choice when it cannot honor it,
    and with none the link is the one it always was."""
    fields = {
        "client_id": client_id,
        "scope": ",".join(bot_scopes()),
        "redirect_uri": redirect_uri,
        "state": state,
    }
    if team:
        fields["team"] = team
    return f"{SLACK_AUTHORIZE_URL}?{urlencode(fields)}"


def home_workspace(session: Session, row: SlackRelayApp) -> str | None:
    """The workspace an install link opens on: the one this app was installed
    in before, else the one the room's latest install landed in (the room
    makes every agent's app with one token pair, so in one workspace). A pair
    replaced since that install may belong to another workspace, so it names
    none then; and a room nothing was installed from names none."""
    if row.workspace_id:
        return row.workspace_id
    latest = (
        session.query(SlackRelayApp)
        .filter(SlackRelayApp.workspace_id.isnot(None), SlackRelayApp.installed_at.isnot(None))
        .order_by(SlackRelayApp.installed_at.desc())
        .first()
    )
    if latest is None:
        return None
    pair = session.get(AdminIntegration, SLACK_VENDOR)
    if pair is not None and pair.updated_at > latest.installed_at:
        return None
    return latest.workspace_id


def mint_state(row: SlackRelayApp, *, now: datetime | None = None, return_to: str | None = None) -> str:
    """A fresh single-use install nonce on `row` (the caller commits); the
    state the install link carries names the row and the nonce. `return_to`
    is where the callback sends the person afterwards (`started_from`); it
    is kept on the row beside the nonce, never in the link."""
    nonce = secrets.token_urlsafe(24)
    row.oauth_state = nonce
    row.oauth_return_to = return_to
    row.oauth_state_expires_at = (now or datetime.now(UTC).replace(tzinfo=None)) + STATE_TTL
    return f"{row.relay_id}.{nonce}"


def current_state(row: SlackRelayApp, *, now: datetime | None = None) -> str | None:
    """The row's live state when it has one that has not expired, else None."""
    moment = now or datetime.now(UTC).replace(tzinfo=None)
    if row.oauth_state and row.oauth_state_expires_at and row.oauth_state_expires_at > moment:
        return f"{row.relay_id}.{row.oauth_state}"
    return None


def consume_state(session: Session, state: str, *, now: datetime | None = None) -> SlackRelayApp | None:
    """The row a valid, unexpired `state` names, with the nonce cleared so
    the same link cannot finish an install twice; None for anything else."""
    relay_id, sep, nonce = (state or "").partition(".")
    if not sep or not relay_id or not nonce:
        return None
    row = session.get(SlackRelayApp, relay_id)
    if row is None or not row.oauth_state or row.oauth_state_expires_at is None:
        return None
    moment = now or datetime.now(UTC).replace(tzinfo=None)
    if row.oauth_state_expires_at <= moment:
        return None
    if not hmac.compare_digest(row.oauth_state, nonce):
        return None
    row.oauth_state = None
    row.oauth_state_expires_at = None
    return row


# --- signature, dedupe, rate ----------------------------------------------------


def verify_signature(
    signing_secret: str, timestamp: str | None, body: bytes, signature: str | None, *, now: float | None = None
) -> bool:
    """Slack's request signing: `v0=` + HMAC-SHA256 over `v0:<ts>:<body>`
    with the app's signing secret, and the timestamp within the window."""
    if not timestamp or not signature or not signing_secret:
        return False
    try:
        issued = int(timestamp)
    except ValueError:
        return False
    moment = time.time() if now is None else now
    if abs(moment - issued) > SIGNATURE_WINDOW_S:
        return False
    basestring = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(signing_secret.encode(), basestring, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class EventDedupe:
    """The last `DEDUPE_MAX` event ids this process saw, per relay id."""

    def __init__(self, capacity: int = DEDUPE_MAX):
        self._capacity = capacity
        self._seen: set[str] = set()
        self._order: collections.deque[str] = collections.deque()
        self._lock = threading.Lock()

    def seen(self, relay_id: str, event_id: str) -> bool:
        """True when `event_id` was already accepted for `relay_id`; records
        it otherwise."""
        key = f"{relay_id}:{event_id}"
        with self._lock:
            if key in self._seen:
                return True
            self._seen.add(key)
            self._order.append(key)
            while len(self._order) > self._capacity:
                self._seen.discard(self._order.popleft())
            return False


class TokenBucket:
    """One bucket per key: `rate` tokens a second up to `burst`."""

    def __init__(self, rate: float = RATE_PER_S, burst: int = RATE_BURST, clock=time.monotonic):
        self._rate = rate
        self._burst = float(burst)
        self._clock = clock
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            tokens, last = self._state.get(key, (self._burst, now))
            tokens = min(self._burst, tokens + (now - last) * self._rate)
            if tokens < 1.0:
                self._state[key] = (tokens, now)
                return False
            self._state[key] = (tokens - 1.0, now)
            return True


dedupe = EventDedupe()
bucket = TokenBucket()

# The one pool the relay forwards through; tests swap it for a mock
# transport. Built lazily so importing this module opens nothing.
_http_client: httpx.Client | None = None
_http_lock = threading.Lock()


def _client() -> httpx.Client:
    global _http_client
    with _http_lock:
        if _http_client is None:
            _http_client = httpx.Client(timeout=httpx.Timeout(FORWARD_TIMEOUT_S, connect=3.0))
        return _http_client


# While an agent restarts, the relay's post lands on no pod at all or on the
# old one, which has no Slack token yet and answers 404: the Install to Slack
# flow rebuilds and redeploys the agent (about two minutes, 2026-11-02), and a
# model change or a Wakes on change rolls it too. Slack sends each event once
# (it had its 200), so an event that meets a restart is kept and sent again on
# this schedule, about four minutes in all. A late pod that already took an
# earlier try drops the duplicate itself (the runtime keeps the last two
# thousand event ids). Statuses that mean "not here yet", never a refusal:
# the agent's own 403 on a wrong relay secret, or any other 4xx, ends it.
RETRY_DELAYS_S: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0, 60.0, 60.0)
RETRY_STATUSES: frozenset[int] = frozenset({404, 502, 503, 504})
_sleep = time.sleep  # tests swap it for a recorder


# What became of a hand-off, as the app's row keeps it: the agent took it,
# the agent answered with a refusal, the agent was reached and did not answer
# in time, or it never arrived (every try met no agent). A try that is still
# being repeated is none of the four yet.
TAKEN = "taken"
REFUSED = "refused"
SLOW = "slow"
LOST = "lost"
# The same outcome is written again at most this often per app: a busy
# channel is one write a minute, and a change of outcome is written at once.
# The row itself is asked, in the one statement that writes it, because the
# room runs as more than one process and each sees only its own hand-offs:
# a count kept in memory left "refused" on the row after another process
# had since seen the agent take a message.
RECORD_EVERY_S = 60.0


def record_outcome(
    session_factory: sessionmaker[Session], relay_id: str, outcome: str, *, now: datetime | None = None
) -> None:
    """Keep what became of the last hand-off on the app's row. Never a
    reason for the relay to fail: a row that is gone, or a store that cannot
    be written, is logged and the event has already gone where it was going."""
    now = now or datetime.now(UTC).replace(tzinfo=None)
    try:
        with session_factory() as session:
            session.execute(
                update(SlackRelayApp)
                .where(
                    SlackRelayApp.relay_id == relay_id,
                    or_(
                        SlackRelayApp.last_event_outcome.is_(None),
                        SlackRelayApp.last_event_outcome != outcome,
                        SlackRelayApp.last_event_at.is_(None),
                        SlackRelayApp.last_event_at < now - timedelta(seconds=RECORD_EVERY_S),
                    ),
                )
                .values(last_event_at=now, last_event_outcome=outcome)
            )
            session.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning("slack relay: could not keep the last outcome (%s)", type(exc).__name__)


def _recorder(request: Request, relay_id: str) -> Callable[[str], None]:
    """`record_outcome` for one app, on the room's own session factory."""
    session_factory: sessionmaker[Session] = request.app.state.session_factory
    return lambda outcome: record_outcome(session_factory, relay_id, outcome)


def forward_event(
    url: str, relay_secret: str, body: bytes, *, agent_name: str, record: Callable[[str], None] | None = None
) -> None:
    """Hand one envelope to the agent, trying again through a restart (see
    `RETRY_DELAYS_S`). Outcome is logged by word and status only; the body
    never reaches a log line. Runs after Slack has its 200. `record` is told
    the outcome word once it is known."""
    record = record or (lambda outcome: None)
    delays = (0.0, *RETRY_DELAYS_S)
    # The last try reached something and waited out its answer: the agent has
    # the message and is slow with it, which is not the same as no agent.
    slow = False
    for attempt, delay in enumerate(delays):
        if delay:
            _sleep(delay)
        slow = False
        try:
            resp = _client().post(
                url,
                content=body,
                headers={RELAY_SECRET_HEADER: relay_secret, "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            slow = isinstance(exc, httpx.ReadTimeout)
            outcome = f"unreachable ({type(exc).__name__})"
        else:
            if resp.status_code < 400:
                log.info("slack relay: forwarded one event to agent %s%s", agent_name,
                         f" after {attempt} more {'try' if attempt == 1 else 'tries'}" if attempt else "")
                record(TAKEN)
                return
            if resp.status_code not in RETRY_STATUSES:
                log.warning("slack relay: agent %s refused an event (%s)", agent_name, resp.status_code)
                record(REFUSED)
                return
            outcome = f"answered {resp.status_code}"
        last = attempt == len(delays) - 1
        log.log(logging.WARNING if last else logging.INFO, "slack relay: agent %s %s; %s", agent_name, outcome,
                "the event is dropped" if last else "trying again, it may be restarting")
    record(SLOW if slow else LOST)


# --- session --------------------------------------------------------------------


def get_session(request: Request) -> Iterator[Session]:
    """The room's request-scoped session, the same way `kobo_api.main` and
    the OAuth server open one: read the factory off app state so this
    router imports nothing from main."""
    session_factory: sessionmaker[Session] = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def _bare(status: int) -> Response:
    return Response(status_code=status)


# --- whose workspace --------------------------------------------------------------
#
# Slack's signature says a post came from Slack for this app. It does not say
# the post came from the workspace the app was installed in, or from a person
# who belongs to it: a channel shared with another company carries that
# company's people, and they can mention the agent like anyone else. The row
# has kept the workspace's id since the install (`workspace_id`), and these
# read it. Each needs Slack to say the post is from somewhere else; a post
# that names no workspace, and a row from before the id was kept, pass as
# they always did.


def _ids(*values: object) -> set[str]:
    return {value for value in values if isinstance(value, str) and value}


def _elsewhere(row: SlackRelayApp, named: set[str], also_home: set[str] | None = None) -> bool:
    """Whether Slack named workspaces for this post and none is the app's own.
    `also_home` is whatever else counts as home (the company's organisation
    id, which is how a large company's own people are marked)."""
    home = row.workspace_id
    return bool(home) and bool(named) and not named & ({home} | (also_home or set()))


def event_from_elsewhere(row: SlackRelayApp, envelope: dict) -> bool:
    """An event the agent should not be handed: one delivered for an install
    in another workspace, or written by a person from another company
    (`user_team`, or `source_team`, which Slack sets on a shared channel's
    posts). `authorizations` is the install the event was delivered for."""
    listed = envelope.get("authorizations")
    installs = [a for a in listed if isinstance(a, dict)] if isinstance(listed, list) else []
    if _elsewhere(row, _ids(envelope.get("team_id"), *(a.get("team_id") for a in installs))):
        return True
    event = envelope.get("event")
    if not isinstance(event, dict):
        return False
    author = _ids(event.get("user_team")) or _ids(event.get("source_team"))
    return _elsewhere(row, author, _ids(*(a.get("enterprise_id") for a in installs)))


def click_from_elsewhere(row: SlackRelayApp, payload: dict) -> bool:
    """A click whose workspace and whose person are both somewhere else."""
    team = payload.get("team") if isinstance(payload.get("team"), dict) else {}
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    return _elsewhere(row, _ids(team.get("id"), user.get("team_id")))


def _turned_away(row: SlackRelayApp, what: str) -> None:
    log.warning("slack relay: %s from outside the workspace of agent %s was not handed on", what, row.agent_name)


# --- routes ---------------------------------------------------------------------


@router.get("/slack/relay/{relay_id}/face.png")
def face(relay_id: str, request: Request, session: Session = Depends(get_session)) -> Response:  # noqa: B008
    """The agent's picture, for Slack to show on every message the agent posts
    (2026-11-03). Public like the relay itself: Slack fetches it with no
    credential. A picture is not a secret, but the room's agent list is, so a
    relay id that names no app, or an agent with no picture yet, is a bare 404
    with the same shape as every other miss on this prefix."""
    cfg: Config = request.app.state.config
    if not cfg.slack_relay:
        return _bare(404)
    row = session.get(SlackRelayApp, relay_id)
    if row is None:
        return _bare(404)
    # The picture alone (2026-11-20): it is a deferred column, and reading it
    # through the agent would load it then, and raise for a row a destroy
    # deleted in between.
    stored = session.query(Agent.avatar_png).filter_by(name=row.agent_name).scalar()
    if not stored:
        return _bare(404)
    return Response(content=base64.b64decode(stored), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=300"})


@router.post("/slack/relay/{relay_id}")
async def relay(
    relay_id: str,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(get_session),  # noqa: B008
) -> Response:
    cfg: Config = request.app.state.config
    if not cfg.slack_relay:
        return _bare(404)
    if not bucket.allow(relay_id):
        return _bare(429)
    row = session.get(SlackRelayApp, relay_id)
    if row is None:
        return _bare(404)

    body = await request.body()
    try:
        envelope = json.loads(body)
    except ValueError:
        return _bare(400)
    if not isinstance(envelope, dict):
        return _bare(400)

    signature = request.headers.get(SIGNATURE_HEADER)
    timestamp = request.headers.get(TIMESTAMP_HEADER)
    signed = bool(row.signing_secret) and verify_signature(
        row.signing_secret or "", timestamp, body, signature
    )

    if envelope.get("type") == "url_verification":
        # Slack verifies the request URL during `apps.manifest.create`, when
        # the row exists and the signing secret does not yet. The challenge
        # carries nothing secret, so a pending row answers it; once the
        # secret is stored every challenge is verified like any other post.
        if row.signing_secret and not signed:
            return _bare(401)
        return JSONResponse({"challenge": str(envelope.get("challenge", ""))})

    if not signed:
        return _bare(401)

    # Answered like any other event: Slack is owed its 200, and the sender
    # learns nothing about the room from the difference.
    if event_from_elsewhere(row, envelope):
        _turned_away(row, "an event")
        return JSONResponse({"accepted": True})

    event_id = envelope.get("event_id")
    if isinstance(event_id, str) and event_id and dedupe.seen(relay_id, event_id):
        log.info("slack relay: dropped a repeated event for agent %s", row.agent_name)
        return JSONResponse({"accepted": True})

    url = agent_events_url(cfg, row.agent_name)
    if url is None:
        log.warning("slack relay: no agent endpoint template; event for agent %s dropped", row.agent_name)
        return JSONResponse({"accepted": True})

    background.add_task(
        forward_event, url, row.relay_secret, body, agent_name=row.agent_name, record=_recorder(request, relay_id)
    )
    return JSONResponse({"accepted": True})


# What a slash command is called on its way to the agent: Slack's form has no
# `type` of its own, so the room adds one beside the fields.
SLASH_COMMAND_TYPE = "slash_command"
# The one kind of click the agent is handed. Slack posts other things to the
# same address (a shortcut, a dialog's answer); none is something an agent
# asked for, so each is acknowledged and goes no further.
ACTION_TYPE = "block_actions"
# Every field of a Slack form is a plain lowercase name. A signed post of
# another kind (an event's JSON) read as a form has a first field that is not,
# which is how one is told from the other: the signature covers the body, not
# the address it was sent to.
_FORM_FIELD = re.compile(r"^[a-z_]+$")


async def _signed_form(
    relay_id: str, request: Request, session: Session
) -> tuple[SlackRelayApp, dict[str, str], str | None] | Response:
    """The common front of the two form routes: the switch, the bucket, the
    row, Slack's signature over the raw body. Answers the row, the form's
    fields (first value of each) and the agent's address, or what to send
    back instead. Slack never challenges these two addresses, so a row with
    no signing secret yet has nothing to answer here."""
    cfg: Config = request.app.state.config
    if not cfg.slack_relay:
        return _bare(404)
    if not bucket.allow(relay_id):
        return _bare(429)
    row = session.get(SlackRelayApp, relay_id)
    if row is None:
        return _bare(404)
    body = await request.body()
    if not row.signing_secret or not verify_signature(
        row.signing_secret, request.headers.get(TIMESTAMP_HEADER), body, request.headers.get(SIGNATURE_HEADER)
    ):
        return _bare(401)
    try:
        form = {key: values[0] for key, values in parse_qs(body.decode("utf-8"), keep_blank_values=True).items()}
    except (UnicodeDecodeError, ValueError):
        return _bare(400)
    if not form or not all(_FORM_FIELD.match(key) for key in form):
        return _bare(400)
    return row, form, agent_events_url(cfg, row.agent_name)


def _repeated(relay_id: str, trigger_id: object) -> bool:
    """Whether this click or command was already taken: Slack's `trigger_id`
    is one per interaction, and the same dedupe that holds event ids holds it."""
    return isinstance(trigger_id, str) and bool(trigger_id) and dedupe.seen(relay_id, trigger_id)


@router.post("/slack/relay/{relay_id}" + ACTIONS_SUFFIX)
async def relay_action(
    relay_id: str,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(get_session),  # noqa: B008
) -> Response:
    """A click on something the agent posted (Slack's interactivity address).
    The form carries one field, `payload`, a JSON object; that object is what
    the agent receives when it is a click (`ACTION_TYPE`), once. An empty `200`
    is the whole answer Slack wants."""
    admitted = await _signed_form(relay_id, request, session)
    if isinstance(admitted, Response):
        return admitted
    row, form, url = admitted
    try:
        payload = json.loads(form.get("payload", ""))
    except ValueError:
        return _bare(400)
    if not isinstance(payload, dict):
        return _bare(400)
    if payload.get("type") != ACTION_TYPE:
        return _bare(200)
    if click_from_elsewhere(row, payload):
        _turned_away(row, "a click")
        return _bare(200)
    if _repeated(relay_id, payload.get("trigger_id")):
        return _bare(200)
    if url is None:
        log.warning("slack relay: no agent endpoint template; click for agent %s dropped", row.agent_name)
        return _bare(200)
    background.add_task(
        forward_event, url, row.relay_secret, json.dumps(payload).encode("utf-8"), agent_name=row.agent_name,
        record=_recorder(request, relay_id),
    )
    return _bare(200)


@router.post("/slack/relay/{relay_id}" + COMMANDS_SUFFIX)
async def relay_command(
    relay_id: str,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(get_session),  # noqa: B008
) -> Response:
    """The agent's slash command. Slack shows the person nothing for an empty
    `200`; the agent then says in the channel who asked what and answers in
    that thread, or tells the person alone why it cannot (the form's
    `response_url` goes along for that)."""
    admitted = await _signed_form(relay_id, request, session)
    if isinstance(admitted, Response):
        return admitted
    row, form, url = admitted
    if not form.get("command"):
        return _bare(400)
    if _elsewhere(row, _ids(form.get("team_id"))):
        _turned_away(row, "a command")
        return _bare(200)
    if _repeated(relay_id, form.get("trigger_id")):
        return _bare(200)
    if url is None:
        log.warning("slack relay: no agent endpoint template; command for agent %s dropped", row.agent_name)
        return _bare(200)
    body = json.dumps({**form, "type": SLASH_COMMAND_TYPE}).encode("utf-8")
    background.add_task(
        forward_event, url, row.relay_secret, body, agent_name=row.agent_name, record=_recorder(request, relay_id)
    )
    return _bare(200)


def _agent_page(name: str | None, *, failed: bool) -> str:
    """Where the callback sends the person: the agent's Access tab with the
    Slack row brought into view (`?vendor=slack`, which the page reads once),
    or the agent list when the state named no agent."""
    if name:
        path = f"/#/agents/{quote(name)}/access?{VENDOR_QUERY}"
        return f"{path}&{FAILED_QUERY}" if failed else path
    return f"/#/agents?{FAILED_QUERY}" if failed else "/#/agents"


def _failed(name: str | None, back: str = "") -> RedirectResponse:
    return RedirectResponse(back + _agent_page(name, failed=True), status_code=302)


@router.get("/slack/oauth/callback")
def oauth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    session: Session = Depends(get_session),  # noqa: B008
) -> Response:
    cfg: Config = request.app.state.config
    if not cfg.slack_relay:
        return _bare(404)

    row = consume_state(session, state or "")
    if row is None:
        # Nothing names an agent we can trust, so nothing to show but the list.
        log.info("slack install: callback with no usable state")
        return _failed(None)
    name = row.agent_name
    # Where the person had the room open when it is not the public address
    # this callback answers on; empty keeps the redirect on this address.
    back = row.oauth_return_to or ""
    row.oauth_return_to = None
    # The nonce is spent whatever happens next: a second visit with the same
    # link must not finish an install the first one did not.
    session.commit()

    if error or not code or not row.client_id or not row.client_secret:
        log.info("slack install: declined or incomplete for agent %s", name)
        return _failed(name, back)

    clients = request.app.state.clients
    slack = slack_client(clients)
    if slack is None:
        log.warning("slack install: the room has no Slack integration (agent %s)", name)
        return _failed(name, back)
    agent = session.query(Agent).filter_by(name=name).first()
    if agent is None:
        return _failed(None, back)

    try:
        answer = slack.oauth_access(
            client_id=row.client_id,
            client_secret=row.client_secret,
            code=code,
            redirect_uri=callback_url(public_base_url(request, cfg)),
        )
    except ClientError as exc:
        log.warning("slack install: exchange failed for agent %s (%s)", name, type(exc).__name__)
        return _failed(name, back)

    bot_token = str(answer.get("access_token") or "")
    if not bot_token:
        log.warning("slack install: no bot token in Slack's answer for agent %s", name)
        return _failed(name, back)

    acting_email = (row.created_by or agent.created_by or "").strip() or None
    try:
        store_bot_token(clients, agent_name=name, bot_token=bot_token, acting_email=acting_email)
    except ClientError as exc:
        log.warning("slack install: could not store the bot token for agent %s (%s)", name, type(exc).__name__)
        return _failed(name, back)

    team = answer.get("team") if isinstance(answer.get("team"), dict) else {}
    row.workspace_name = str(team.get("name") or "")[:200] or None
    row.workspace_id = str(team.get("id") or "")[:32] or None
    row.app_name = agent.name
    row.installed_at = datetime.now(UTC).replace(tzinfo=None)
    # What this install may do, in Slack's words: the row offers Update in
    # Slack when a later release asks for more (`slack_setup.scopes_owed`).
    row.scopes = str(answer.get("scope") or "")
    agent.slack_wired = True
    if row.app_id and not agent.slack_app_id:
        agent.slack_app_id = row.app_id

    audit.record(
        session,
        request=request,
        action="slack.install",
        target_kind="agent",
        target_id=name,
        agent_name=name,
        actor=acting_email,
        summary=f"{(acting_email or 'someone').split('@', 1)[0]} installed agent {name}'s Slack app",
        detail={"workspace": row.workspace_name},
        source=audit.SOURCE_API,
    )
    session.commit()

    # The token is stored; the pod reads it at its next start. Through the secrets
    # platform that start must come AFTER the cluster has re-read the value, so the
    # restart waits for the key, off the request (tenishai/kobo#434 follow-up).
    # The same restart carries the Slack tools into an agent born before the room
    # composed them (issue #484): an install, or an Update in Slack, is the moment
    # its app can use them. Only the room's own agents; a team's repository is its
    # own, and a team guide never acts.
    github = getattr(clients, "github", None)
    repo = agent.repo_full_name if owns_repo(agent) and agent.archetype != ARCHETYPE_TEAM_GUIDE else None

    def _allow_tools() -> str | None:
        return allow_slack_tools(github, repo=repo)

    delivery.restart_once_secret_carries(
        clients.kubectl, name, f"{name}-slack", ["SLACK_BOT_TOKEN"],
        before=_allow_tools if repo and github is not None else None,
    )
    log.info("slack install: agent %s installed to a workspace", name)
    return RedirectResponse(back + _agent_page(name, failed=False), status_code=302)


def store_bot_token(clients, *, agent_name: str, bot_token: str, acting_email: str | None) -> None:
    """Put `SLACK_BOT_TOKEN` beside the app's other values in the agent's
    Slack secret: through the secrets lane when the room has one (its put
    merges, so the five values Create stored stay), else by reading the
    namespace Secret back and writing it whole. Raises `ClientError`."""
    secret_name = f"{agent_name}-slack"
    if getattr(clients, "sero", None) is not None:
        deliver_secret(
            clients.sero,
            acting_email=acting_email,
            agent_name=agent_name,
            purpose="slack",
            values={"SLACK_BOT_TOKEN": bot_token},
            secret_name=secret_name,
        )
        return
    kubectl = clients.kubectl
    # A failed read raises: written whole over it, the token would be the
    # only value left.
    existing = kubectl.secret_literals(agent_name, secret_name, missing_ok=True)
    kubectl.apply_secret(agent_name, secret_name, {**existing, "SLACK_BOT_TOKEN": bot_token})
