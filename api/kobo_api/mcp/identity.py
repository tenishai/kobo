"""Who the room's MCP server takes a caller to be: the person the room does.

The server used to be on only where a room named a sign-in client of its own
for assistants (`mcp.oauth_client_id`). A room already knows its people some
way (its own sign-in, an identity proxy in front of it, or no sign-in at all
on one person's machine), so the server now follows that. Nothing here names
an identity provider or an assistant.

`mode` is the one decision, made once when the room starts:

- `off`: `mcp.enabled: false`, or nothing below applies.
- `external`: `mcp.oauth_client_id` is set. Assistants sign in through that
  client, as they always have (`kobo_api.mcp.oauth_as`).
- `session`: the room has its own sign-in (`sign_in`) and its regime has no
  problems (`Config.auth_regime`). The room is its own authorization server:
  a person signed in to the room presses Allow on a page of the room
  (`kobo_api.mcp.consent`).
- `proxy`: an identity proxy names the person (`iap_audience`, and no
  `sign_in`) and the deployer asked for the server: `mcp.enabled: true`, a
  base address (`mcp.issuer_base_url`) and a signing key. Asked for, never
  assumed, because the server's own paths have to be routed around the
  proxy and the room cannot do that for the deployer.
- `local`: no sign-in, said on purpose (`allow_unauthenticated`). No token:
  the caller is `home_person`, and the server answers only on this machine.

The three values the token lanes read (`client_id`, `signing_key_for`,
`base_url`) and the caller (`caller`) are read here and nowhere else, so
every lane signs, verifies and names a person one way.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from kobo_api.config import ALLOW_UNAUTHENTICATED_ENV, Config
from kobo_api.mcp.jwt import signing_key

log = logging.getLogger(__name__)

OFF = "off"
EXTERNAL = "external"
SESSION = "session"
PROXY = "proxy"
LOCAL = "local"
# The modes in which the room mints tokens itself, for a person it knows.
OWN_MODES = frozenset({SESSION, PROXY})

# What the room is called as an OAuth client and as the audience of its own
# MCP tokens, where no client of the room's own is configured. A session
# cookie's audience is `kobo-room` (`kobo_api.sign_in`), so neither token
# verifies as the other even under one key.
CLIENT_ID = "kobo-mcp"
# The page of the room where a signed-in person allows an assistant
# (`kobo_api.mcp.consent`). Outside the roots the room's perimeter exempts,
# so the perimeter has named the person before the page is reached.
CONSENT_PATH = "/assistant/authorize"
# The label the MCP signing key is derived under from the room's session key.
# Changing it signs every assistant out.
_KEY_LABEL = b"kobo mcp token signing key v1"

# This machine, as a browser or a command-line client names it.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_LOOPBACK_HOST_HEADER = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?")
# Where a `local` room's caller rides on the request: set by `LocalCaller`,
# read by `caller`.
_CALLER_KEY = "kobo.mcp.caller"

_TRUE = ("1", "true", "yes")


def open_on_purpose(cfg: Config, environ: Mapping[str, str]) -> bool:
    """Whether this room has no sign-in and somebody said that is meant
    (`Config.open_room_problem` is the same question, asked at boot)."""
    if cfg.perimeter:
        return False
    return cfg.allow_unauthenticated or environ.get(ALLOW_UNAUTHENTICATED_ENV, "").strip().lower() in _TRUE


def decide(cfg: Config, environ: Mapping[str, str], *, resolver_configured: bool = False) -> tuple[str, str]:
    """The mode this room's MCP server runs in, and one sentence saying why.

    `resolver_configured` is whether a directory group resolver was built
    (`Clients.groups is not None`), which `Config.auth_regime` needs and
    this object cannot see alone.
    """
    block = cfg.mcp
    if block.enabled is False:
        return OFF, "mcp.enabled is false"
    if block.oauth_client_id:
        return EXTERNAL, "assistants sign in through the client mcp.oauth_client_id names"
    if cfg.sign_in_enabled:
        _, problems = cfg.auth_regime(resolver_configured=resolver_configured)
        if problems:
            return OFF, "the room has its own sign-in, but " + "; ".join(problems)
        return SESSION, "a person signed in to the room allows their assistant on a page of the room"
    if cfg.iap_audience:
        missing = [
            name
            for name, have in (
                ("mcp.enabled: true", block.enabled is True),
                ("mcp.issuer_base_url", bool(block.issuer_base_url)),
                (block.jwt_key_env, bool(environ.get(block.jwt_key_env))),
            )
            if not have
        ]
        if missing:
            return OFF, (
                "behind an identity proxy the server is asked for, and this room has not set "
                + ", ".join(missing)
            )
        return PROXY, "the person the identity proxy names allows their assistant on a page of the room"
    if open_on_purpose(cfg, environ):
        return LOCAL, "no sign-in: the server answers on this machine only, as the room's home person"
    return OFF, "the room has no sign-in and nobody has said that is on purpose"


def mode(cfg: Config, environ: Mapping[str, str], *, resolver_configured: bool = False) -> str:
    """`decide` without its sentence."""
    return decide(cfg, environ, resolver_configured=resolver_configured)[0]


def settle(app: Any) -> str:
    """Decide this room's mode once, keep it on `app.state.mcp_mode`, and say
    it in one log line. `create_app` calls this before it adds the room's
    middleware, which reads the answer."""
    cfg: Config = app.state.config
    clients = getattr(app.state, "clients", None)
    chosen, why = decide(cfg, os.environ, resolver_configured=getattr(clients, "groups", None) is not None)
    app.state.mcp_mode = chosen
    wanted = cfg.sign_in_enabled or cfg.mcp.enabled is True
    level = logging.WARNING if chosen == OFF and wanted and cfg.mcp.enabled is not False else logging.INFO
    log.log(level, "mcp: %s (%s)", chosen, why)
    return chosen


def mode_of(app: Any) -> str:
    """The mode `settle` kept. An app nobody settled (a test that mounts one
    piece) reads as the sign-in client's lane when it names one, else off."""
    kept = getattr(app.state, "mcp_mode", None)
    if kept is not None:
        return kept
    return EXTERNAL if app.state.config.mcp.oauth_client_id else OFF


# --- the three values every token lane reads --------------------------------


def client_id(cfg: Config) -> str:
    """The OAuth client id, which is also the audience of every MCP token:
    the room's own sign-in client for assistants where it names one, else
    the constant every room shares."""
    return cfg.mcp.oauth_client_id or CLIENT_ID


def base_url(cfg: Config) -> str:
    """The address the server is reached at, as the room was told it: the
    one its sign-in client for assistants was registered with, else the
    room's own (`sign_in.room_url`), else the one a deployer behind a proxy
    gave (`mcp.issuer_base_url`)."""
    if cfg.mcp.oauth_client_id or not cfg.sign_in_enabled:
        return cfg.mcp.issuer_base_url
    return cfg.sign_in.room_url


def signing_key_for(cfg: Config) -> bytes:
    """The key MCP tokens are signed and verified with.

    The key in the variable the room names (`mcp.jwt_key_env`) when it is
    set. Otherwise, in a room with its own sign-in and no sign-in client for
    assistants, a key derived from the session key: every replica holds the
    session key already, so they agree, a restart signs nobody out, and
    there is nothing new to store. The derived key is not the session key
    (HKDF-SHA256 under a label of its own), so what signs a session cookie
    never signs an MCP token.
    """
    if cfg.mcp.oauth_client_id or not cfg.sign_in_enabled or os.environ.get(cfg.mcp.jwt_key_env):
        return signing_key(cfg.mcp.jwt_key_env)
    return derived_key(signing_key(cfg.sign_in.session_key_env))


def derived_key(session_key: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_KEY_LABEL).derive(session_key)


# --- the caller ---------------------------------------------------------------


def caller(ctx: Any) -> str:
    """THE one place the MCP server reads who is calling a tool.

    A `local` room names its home person on the request (`LocalCaller`).
    Every other mode verified a bearer token, and the SDK keeps what
    `_KoboTokenVerifier` returned at
    `ctx.request_context.request.user.access_token.user_email`. Read
    defensively: a malformed or stubbed `ctx` resolves to "", the same
    "caller unknown" a request with no identity gives, and never raises
    before the tool runs.
    """
    request = request_of(ctx)
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and _CALLER_KEY in scope:
        return scope[_CALLER_KEY] or ""
    try:
        user = getattr(request, "user", None)
    except Exception:  # noqa: BLE001 -- Starlette asserts when no auth layer ran
        return ""
    email = getattr(getattr(user, "access_token", None), "user_email", None)
    return email or ""


def request_of(ctx: Any) -> Any:
    """The HTTP request a tool call arrived on, or None for a `ctx` that
    carries none (a test double, a call outside a request)."""
    try:
        return getattr(getattr(ctx, "request_context", None), "request", None)
    except Exception:  # noqa: BLE001 -- the SDK raises outside a request
        return None


class LocalCaller:
    """Wraps the MCP app of a `local` room: every request is the room's home
    person's, the same person `HomePersonMiddleware` gives the room's pages.
    Read from the room's settings on each request, and "" when the room
    names nobody, which is who the room's own pages see too."""

    def __init__(self, inner: Any, room: Any):
        self._inner = inner
        self._room = room

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = {**scope, _CALLER_KEY: self._room.state.config.home_person.strip()}
        await self._inner(scope, receive, send)


# --- where an assistant may be sent back to ---------------------------------


def _redirect_host(uri: str) -> tuple[str, str] | None:
    """(`loopback` or `service`, the host) for a redirect address the room
    could allow by its shape alone, else None: http or https, no user name,
    no fragment, no space, control character or backslash, a port that is a
    number."""
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in uri) or "\\" in uri:
        return None
    try:
        parsed = urlparse(uri)
        parsed.port  # noqa: B018 -- raises on a port that is not a number
    except ValueError:
        return None
    if "@" in parsed.netloc or parsed.fragment or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if parsed.scheme in ("http", "https") and host in _LOOPBACK_NAMES:
        return "loopback", host
    if parsed.scheme == "https":
        return "service", host
    return None


def redirect_allowed(cfg: Config, uri: str) -> bool:
    """Whether an assistant may be sent back to `uri`: an app on this
    machine (any port), or an https address `mcp.redirect_hosts` lists. An
    entry with a path allows that one address exactly; an entry that is a
    host allows any path on exactly that host."""
    if not uri:
        return False
    found = _redirect_host(uri)
    if found is None:
        return False
    if found[0] == "loopback":
        return True
    netloc = urlparse(uri).netloc.lower()
    for entry in cfg.mcp.redirect_hosts:
        if "/" in entry:
            if uri == f"https://{entry}":
                return True
        elif netloc == entry:
            return True
    return False


def redirect_name(uri: str) -> str:
    """What the consent page calls the thing asking: the service's host, or
    an app on this computer."""
    found = _redirect_host(uri)
    if found is None or found[0] == "loopback":
        return "An app on this computer"
    return found[1]


# --- where a person finds the server ----------------------------------------


def is_loopback_host(host_header: str | None) -> bool:
    """Whether a `Host` header names this machine, with or without a port."""
    return bool(host_header) and _LOOPBACK_HOST_HEADER.fullmatch(host_header) is not None


def served_url(app: Any, request: Any) -> str | None:
    """The MCP server's address as the caller of `request` can use it, or
    None: off, or a `local` room opened from another machine, where the
    server does not answer."""
    chosen = mode_of(app)
    if chosen == OFF:
        return None
    if chosen == LOCAL:
        headers = getattr(request, "headers", None)
        host = headers.get("host") if headers is not None else None
        if not is_loopback_host(host):
            return None
        forwarded = (headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        scheme = forwarded if forwarded in ("http", "https") else getattr(getattr(request, "url", None), "scheme", "http")
        return f"{scheme}://{host}/mcp"
    base = base_url(app.state.config).rstrip("/")
    return f"{base}/mcp" if base else None


_NOTES = {
    OFF: "This room does not serve assistants. Whoever runs the room can turn that on.",
    LOCAL: "This room has no sign-in, so your assistant connects from this computer and acts as you.",
    SESSION: "Your assistant opens a page of this room. Sign in if it asks, then press Allow.",
    PROXY: "Your assistant opens a page of this room behind your organisation's sign-in. Press Allow there.",
    EXTERNAL: "Your assistant sends you to your organisation's sign-in, then connects as you.",
}
_LOCAL_ELSEWHERE = (
    "This room has no sign-in, so it answers an assistant only on the computer it runs on. "
    "Open the room there to see its address."
)


def connection(app: Any, request: Any) -> dict[str, str]:
    """What `GET /api/mcp/connection` answers: the mode, the address and the
    one command when the caller can use them, and a sentence. No secret."""
    chosen = mode_of(app)
    url = served_url(app, request)
    out = {"mode": chosen, "note": _NOTES[chosen]}
    if url is None:
        if chosen == LOCAL:
            out["note"] = _LOCAL_ELSEWHERE
        return out
    return {**out, "url": url, "command": f"claude mcp add --transport http kobo {url}"}
