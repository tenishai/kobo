"""Identity-Aware Proxy assertion verification (deployability plan, Task 2).

When kobo is deployed behind Google's Identity-Aware Proxy, IAP forwards a
signed JWT on every request in the `x-goog-iap-jwt-assertion` header. This
module is the app-side guarantee that a request actually passed through that
proxy — not a misconfigured load balancer, not a direct-to-pod request, and
not a client that simply forged the header — before it ever reaches a route.
See https://cloud.google.com/iap/docs/signed-headers-howto for the header
IAP adds and the JWT it carries.

Fails closed: `IapMiddleware` (registered by `create_app` in
`kobo_api.main` only when `Config.iap_audience` is non-empty) rejects any
request without a valid assertion with a 401, for EVERY path except
`EXEMPT_PATHS` — including the built UI's static assets and SPA fallback
(Task 1's `mount_ui`), since the proxy sits in front of the whole app, not
just `/api/*`.

Also home to `HttpsOnlyMiddleware` (CYBER-1132 ride-along) -- the same
path-matching discipline pointed at a different question: the IAP-exempt
roots that ARE reachable from the internet (`HTTPS_ONLY_PREFIXES`) must
never be answered over plain `http`. It lives beside the IAP gate because
the two share `_normalize`'s canonicalization and the segment-boundary
matching, and because the set it guards is a strict subset of the set the
IAP gate exempts.
"""

from __future__ import annotations

import logging
import posixpath
import re
import threading
import time
from collections.abc import Callable

import httpx
import jwt
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

log = logging.getLogger(__name__)

IAP_ISSUER = "https://cloud.google.com/iap"
IAP_JWKS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
ASSERTION_HEADER = "x-goog-iap-jwt-assertion"
# /metrics: the in-cluster scraper reaches the pod's service directly and
# carries no IAP assertion; the external
# ingress never routes this root. The exposition is request counts and
# durations only - no identities, no payloads.
EXEMPT_PATHS = frozenset({"/api/healthz", "/metrics"})

# Path ROOTS the app-wide IAP assertion check never applies to, because they
# carry their OWN authentication (the MCP server arc): kobo's OAuth 2.1 server
# (/oauth/*, Google-OIDC + Workspace-domain + PKCE) and the MCP surface it
# guards (/mcp, bearer-token-verified per call), plus the public OAuth
# discovery documents (/.well-known/*, unauthenticated by RFC). The deploy's
# ingress split serves these roots off a no-IAP backend, so a real MCP client
# reaches the pod with NO IAP assertion by design -- without this exemption
# the app's own middleware would 401 them before routing, defeating the split.
# Safe when the MCP server is flag-OFF too: those roots then have no routes,
# so an exempted request simply 404s (leaks nothing) instead of 401ing.
# /broker used to be exempt too, for the agent-facing PR and Jira brokers.
# Both retired (kobo#365, 2026-11-04), so the root is no longer exempt: a
# route added there later goes through the gate like any other.
# Matched on a segment boundary (exact, or prefix + "/") so "/oauth" never
# exempts a lookalike like "/oauthx" -- the same boundary discipline the
# OAuth redirect-URI allowlist uses.
# /slack/relay and /slack/oauth (issue #371) are the Slack relay and its
# install callback (kobo_api.slack_relay): Slack posts events to the first
# and sends a person back through the second, neither with an identity
# assertion. The relay verifies Slack's own signature per request; the
# callback trusts only the single-use state the room minted. Both answer
# 404 while the org's `slack_relay` switch is off, so exempting them in a
# room that has not turned the flow on exposes nothing.
EXEMPT_PREFIXES = ("/mcp", "/oauth", "/.well-known", "/slack/relay", "/slack/oauth")


def _normalize(path: str) -> str:
    """Canonicalize before any exemption compare: collapse a leading run of
    slashes to one, then resolve `.` / `..` segments (`posixpath.normpath`).
    Without this, a percent-decoded traversal like `/mcp/..%2f..%2fapi/agents`
    -- which reaches the middleware as the literal, un-collapsed string
    `/mcp/../../api/agents` -- would pass a raw `startswith("/mcp/")` and be
    treated as exempt. Normalizing turns it into `/api/agents` so the prefix
    check sees the real target, making exemption independent of routing
    topology (defense in depth, per the arc's IAP-exemption review). normpath
    strips a trailing slash, so `/mcp/` canonicalizes to `/mcp`, still exempt
    by the exact-equality arm below."""
    collapsed = "/" + path.lstrip("/")
    return posixpath.normpath(collapsed)


def _is_exempt(path: str) -> bool:
    path = _normalize(path)
    if path in EXEMPT_PATHS:
        return True
    return any(path == p or path.startswith(p + "/") for p in EXEMPT_PREFIXES)


# --- https-only OAuth surface (Task 2c, CYBER-1132 ride-along) --------------

# The header the Google load balancer always sets, naming the protocol the
# CLIENT spoke to it. In-cluster callers that reach the pod's Service
# directly -- kubelet probes,
# the /metrics scraper -- never set it. That asymmetry is the whole
# discriminator below: absent == internal == untouched.
FORWARDED_PROTO_HEADER = "x-forwarded-proto"

# The subset of EXEMPT_PREFIXES that is reachable FROM THE INTERNET (served
# off the deploy's no-IAP ingress backend): kobo's OAuth 2.1 server, its
# public discovery documents, and the MCP surface. Spelled out literally
# rather than derived from EXEMPT_PREFIXES on purpose: a future IAP
# exemption for an in-cluster lane must not silently enroll itself into
# https enforcement and break a plain-http internal caller.
# Matched with the same normalize-then-segment-boundary discipline
# `_is_exempt` uses, so "/oauthx" is never treated as the OAuth surface.
HTTPS_ONLY_PREFIXES = ("/mcp", "/oauth", "/.well-known", "/slack/relay", "/slack/oauth")

# Plain-language 400 body, verbatim, for a non-idempotent request that
# arrived over plain http.
HTTPS_REQUIRED_BODY = {"error": "this endpoint requires https"}

# Methods that are safe to answer with a redirect. Everything else carries a
# body -- an /oauth/token POST carries the authorization code and PKCE
# verifier -- and those credentials have ALREADY transited plain http by the
# time we see them; a redirect would merely invite the client to send them a
# second time. Refuse instead.
_REDIRECTABLE_METHODS = frozenset({"GET", "HEAD"})


def _requires_https(path: str) -> bool:
    """Whether `path` is on the externally-reachable OAuth/MCP surface, and so
    must never be answered over plain http."""
    path = _normalize(path)
    return any(path == p or path.startswith(p + "/") for p in HTTPS_ONLY_PREFIXES)


def _is_plain_http(request: Request) -> bool:
    """Whether the ORIGINAL client spoke plain http, per X-Forwarded-Proto --
    fail CLOSED, not first-hop-wins.

    `Headers.get` returns only the FIRST header line a name occurs on; a
    proxy (or an attacker who can inject a header) sending the name TWICE --
    "x-forwarded-proto: https" then a second "x-forwarded-proto: http" --
    would report clean under a `.get`-based check even though a real hop
    said http. So this reads every line with `getlist`, splits each line on
    "," (the header also accumulates left-to-right, oldest hop first, WITHIN
    one line -- "http, https" -- per RFC 7239's forwarding convention),
    strips and lowercases each token, and fires if "http" appears ANYWHERE
    in the result. A header with no "http" token at all -- "https", or a
    junk value like "wss" -- stays allowed: those aren't a claim of plain
    http, so there's nothing to refuse. A header entirely ABSENT still
    returns False (an in-cluster caller reaching the pod's Service directly,
    unchanged).
    """
    lines = request.headers.getlist(FORWARDED_PROTO_HEADER)
    tokens = (part.strip().lower() for line in lines for part in line.split(","))
    return "http" in tokens


class HttpsOnlyMiddleware(BaseHTTPMiddleware):
    """Refuses plain-`http` requests to kobo's externally-reachable OAuth/MCP
    surface (`HTTPS_ONLY_PREFIXES`). Registered unconditionally by
    `create_app` (`kobo_api.main`), and registered LAST so it runs FIRST --
    outside `IapMiddleware`, because these are exactly the roots IAP exempts,
    and a plain-http request should be turned away before any credential is
    read rather than after.

    Three-way on `X-Forwarded-Proto` (see `_is_plain_http`, which reads
    EVERY header line the client or a hop sent, not just the first):

    * absent, or present with no "http" token anywhere across all its lines
      (i.e. only `https`, which is all the GCLB ever sets besides `http`, or
      a junk value) -> pass through untouched. An in-cluster caller reaching
      the pod's Service directly; `/metrics` and the kubelet
      probes all live here and legitimately speak http.
    * an "http" token anywhere AND the path is on the external surface ->
      308 for GET/HEAD to the same URL with the scheme swapped (host, path
      and query preserved, and an explicit default port -- :80 or :443 --
      dropped the way Starlette's own `HTTPSRedirectMiddleware` does, since
      carrying :80 forward onto `https://` would otherwise redirect straight
      into a dead end), or 400 `HTTPS_REQUIRED_BODY` for any other method.

    Non-external paths over plain http are left alone even so: the IAP
    fronting already owns them, and widening this guard's scope would be the
    easy way to break an internal caller nobody remembered.

    Same `BaseHTTPMiddleware` websocket caveat as `IapMiddleware`: only
    `http` scopes pass through here. No websocket routes exist today.

    One sharp edge, accepted rather than special-cased: a plain-http CORS
    preflight (`OPTIONS`) against the external surface gets this guard's
    bare 400 with no CORS headers attached, so a browser reports it as an
    opaque network failure rather than surfacing `HTTPS_REQUIRED_BODY` --
    this middleware is registered outermost by design (see `create_app`) so
    it runs before any CORS middleware could add those headers, and the case
    is moot in practice once the load balancer's own redirect-to-https is in
    place, since a browser would never reach this app over plain http at all.

    `plain_http_ok` names roots this room answers over plain http all the
    same. Empty for every room but one: a room with no sign-in serves its
    MCP server to its own machine only (`kobo_api.mcp.server.
    local_transport_security` refuses every other `Host`), there is no
    certificate on `localhost`, and a proxy on that machine in front of the
    room reports `http` truthfully. `create_app` passes `("/mcp",)` for that
    room and nothing for any other.
    """

    def __init__(self, app: ASGIApp, *, plain_http_ok: tuple[str, ...] = ()):
        super().__init__(app)
        self._plain_http_ok = plain_http_ok

    def _answers_plain_http(self, path: str) -> bool:
        path = _normalize(path)
        return any(path == p or path.startswith(p + "/") for p in self._plain_http_ok)

    async def dispatch(self, request: Request, call_next):
        if not _is_plain_http(request):
            return await call_next(request)
        if not _requires_https(request.url.path) or self._answers_plain_http(request.url.path):
            return await call_next(request)

        if request.method.upper() in _REDIRECTABLE_METHODS:
            # Mirrors starlette.middleware.httpsredirect.HTTPSRedirectMiddleware:
            # keep path and query verbatim (the client's own un-normalized
            # path, never the canonicalized one), but an explicit DEFAULT
            # port for the ORIGINAL scheme -- :80, since this guard only
            # ever sees requests reported as http -- must not survive the
            # swap to https verbatim, or "Host: testserver:80" would redirect
            # to "https://testserver:80/...", a dead end for any CLI/SDK
            # client that won't silently reconnect on a nonstandard port. A
            # genuinely non-default port (":8443") is preserved.
            url = request.url
            netloc = url.hostname if url.port in (80, 443) else url.netloc
            return RedirectResponse(
                str(url.replace(scheme="https", netloc=netloc)), status_code=308
            )
        return JSONResponse(HTTPS_REQUIRED_BODY, status_code=400)

# IAP rotates its signing keys infrequently; caching for this long avoids a
# JWKS round trip on every request while still picking up a rotation well
# inside any plausible rotation window. A `kid` miss (the key genuinely
# rotated since the last fetch) is handled separately, below, by an
# immediate one-shot refetch rather than waiting out this TTL.
_JWKS_CACHE_TTL_S = 12 * 60 * 60

# Plain-language 401 body, verbatim — never any detail about *why* the
# assertion was rejected (missing header vs. bad signature vs. expired all
# look the same from outside).
UNAUTHORIZED_BODY = {"error": "you need to sign in to use this room"}


class IapError(RuntimeError):
    """The assertion is missing, malformed, or fails verification.

    The message is always a short, static, human-safe sentence — it must
    NEVER include the token text (or any fragment of it), since this
    exception's message may be logged.
    """


def _default_jwks_fetcher() -> dict:
    """GET IAP's public JWKS over the network. A JWKS fetch is a small, fast
    call — 10s is generous, not a budget users should ever wait out before
    finding out whether they're allowed in."""
    response = httpx.get(IAP_JWKS_URL, timeout=10.0)
    response.raise_for_status()
    return response.json()


class IapVerifier:
    """Verifies a `x-goog-iap-jwt-assertion` token: signature (ES256 only,
    pinned — never taken from the token's own `alg` header, which an
    attacker fully controls), `aud` == `audience`, `iss` == `IAP_ISSUER`,
    and that `exp`/`iat` are present.

    `jwks_fetcher` defaults to `_default_jwks_fetcher` (a real network call
    to Google's public endpoint); tests inject one that returns a real,
    locally-generated JWK set instead, so the verify path below always runs
    against genuine cryptography, never a mock.
    """

    def __init__(self, audience: str, jwks_fetcher: Callable[[], dict] | None = None):
        self._audience = audience
        self._fetch = jwks_fetcher or _default_jwks_fetcher
        self._lock = threading.Lock()
        self._keys: dict[str, dict] = {}
        self._fetched_at: float | None = None

    def _refresh_locked(self) -> None:
        """Unconditionally re-fetch and replace the cached kid->JWK map.
        Caller must hold `self._lock`. A malformed/unreachable JWKS response
        propagates to the caller as-is — `verify` below is the one place
        that turns it into an `IapError`."""
        jwks = self._fetch()
        self._keys = {
            key["kid"]: key for key in jwks.get("keys", []) if key.get("kid")
        }
        self._fetched_at = time.monotonic()

    def _key_for(self, kid: str) -> dict | None:
        """The JWK for `kid`. Refreshes the cache first if it's stale (past
        `_JWKS_CACHE_TTL_S`) or has never been populated. If `kid` still
        isn't found after that lookup, refetches ONCE more before giving up
        — an unknown kid on an otherwise-fresh cache means a key rotation,
        not a cache-expiry problem, and deserves its own unconditional
        refetch rather than waiting out the TTL.
        """
        with self._lock:
            stale = (
                self._fetched_at is None
                or time.monotonic() - self._fetched_at >= _JWKS_CACHE_TTL_S
            )
            if stale:
                self._refresh_locked()

            key = self._keys.get(kid)
            if key is None:
                self._refresh_locked()
                key = self._keys.get(kid)
            return key

    def verify(self, token: str) -> dict:
        """Return the verified claims, or raise `IapError`. Never raises
        anything else — every failure mode (bad header, unreachable JWKS,
        bad signature, wrong audience/issuer, expired, missing claims) is
        normalized to `IapError` with a plain, token-free message; full
        exception detail goes to the log only, never into the message a
        caller might surface to an HTTP response.
        """
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            log.info("iap: malformed assertion header: %s", exc)
            raise IapError("malformed assertion") from exc

        kid = header.get("kid")
        if not kid:
            log.info("iap: assertion header has no kid")
            raise IapError("assertion missing key id")

        try:
            jwk = self._key_for(kid)
        except Exception as exc:  # JWKS fetch/parse failure — never the token
            log.warning("iap: jwks fetch failed: %s", exc)
            raise IapError("could not verify assertion") from exc

        if jwk is None:
            log.info("iap: no signing key found for kid %s", kid)
            raise IapError("unknown signing key")

        try:
            pyjwk = jwt.PyJWK.from_dict(jwk)
        except Exception as exc:  # broad: PyJWKError isn't an InvalidKeyError
            log.warning("iap: malformed jwk for kid %s: %s", kid, exc)
            raise IapError("could not verify assertion") from exc

        try:
            return jwt.decode(
                token,
                key=pyjwk.key,
                algorithms=["ES256"],
                audience=self._audience,
                issuer=IAP_ISSUER,
                options={"require": ["exp", "iat"]},
            )
        except jwt.InvalidTokenError as exc:
            log.info("iap: assertion failed verification: %s", exc)
            raise IapError("invalid assertion") from exc


class IapMiddleware(BaseHTTPMiddleware):
    """Rejects, with a 401, any request whose path isn't exempt (`_is_exempt`:
    `EXEMPT_PATHS` exactly, or under an `EXEMPT_PREFIXES` root that carries its
    own auth) and doesn't carry a valid `ASSERTION_HEADER` — registered by `create_app`
    (`kobo_api.main`) only when `Config.iap_audience` is non-empty. On
    success, stashes the verified `email` claim at `request.state.iap_email`
    for downstream use (future team mapping).

    Coverage caveat: `BaseHTTPMiddleware` only sees ASGI `http` scopes. Any
    future `@app.websocket(...)` route runs over the `websocket` scope and
    would NOT pass through this middleware at all — it would need its own
    IAP verification. No websocket routes exist today, but this is not
    something to discover the hard way later.
    """

    def __init__(self, app: ASGIApp, *, verifier: IapVerifier):
        super().__init__(app)
        self._verifier = verifier

    async def dispatch(self, request: Request, call_next):
        if _is_exempt(request.url.path):
            return await call_next(request)

        token = request.headers.get(ASSERTION_HEADER)
        if not token:
            return JSONResponse(UNAUTHORIZED_BODY, status_code=401)

        try:
            claims = self._verifier.verify(token)
        except IapError as exc:
            log.info("iap: rejected request to %s: %s", request.url.path, exc)
            return JSONResponse(UNAUTHORIZED_BODY, status_code=401)

        request.state.iap_email = claims.get("email")
        return await call_next(request)


# This machine as a browser names it in an `Origin` header. The pattern is
# also what the room's CORS layer allows in a room with no sign-in.
LOOPBACK_ORIGIN = r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?"
_LOOPBACK_ORIGIN = re.compile(LOOPBACK_ORIGIN)
_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
NOT_FROM_THE_ROOM_BODY = {"error": "this request did not come from the room"}


class OpenRoomOriginMiddleware(BaseHTTPMiddleware):
    """A room with no sign-in (`Config.perimeter` false, said on purpose)
    has no session to tell its own pages from a page on another site, so it
    reads where a request that changes something says it came from. A
    browser names the origin on every such request. One that names this
    machine, or the very address this request arrived on (the room's own
    page, opened at whatever name the room is reached by), goes on; one that
    names anything else is refused. A request that names no origin is not a
    page (a command-line client, another service) and goes on.

    `/mcp` is left to the MCP transport, which holds a stricter list of its
    own (`kobo_api.mcp.server.local_transport_security`). Registered by
    `create_app` only for a room with no sign-in; a room with one checks the
    origin against its own address in `SessionMiddleware`.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method.upper() not in _CHANGING_METHODS:
            return await call_next(request)
        path = _normalize(request.url.path)
        if path == "/mcp" or path.startswith("/mcp/"):
            return await call_next(request)
        origin = request.headers.get("origin")
        if origin is None or _LOOPBACK_ORIGIN.fullmatch(origin) or self._own_address(request, origin):
            return await call_next(request)
        log.warning("refused a %s to %s from another origin", request.method, path)
        return JSONResponse(NOT_FROM_THE_ROOM_BODY, status_code=403)

    @staticmethod
    def _own_address(request: Request, origin: str) -> bool:
        scheme, sep, host = origin.partition("://")
        if not sep or scheme not in ("http", "https") or not host:
            return False
        arrived_on = {
            value.strip().lower()
            for value in (request.headers.get("host"), request.headers.get("x-forwarded-host"))
            if value
        }
        return host.lower() in arrived_on


class HomePersonMiddleware(BaseHTTPMiddleware):
    """A room with no sign-in at all (`Config.perimeter` false) cannot tell
    its callers apart, and some of what it does still needs a person on
    record: a secret is stored under someone's name, an agent has someone
    who made it. An install that has one person (`Config.home_person`, the
    one who set it up) names them here, and every request is theirs.

    Registered only when the room has no perimeter and names a home person,
    so it can never stand in for an identity a perimeter would have checked.
    """

    def __init__(self, app: ASGIApp, *, email: str):
        super().__init__(app)
        self._email = email

    async def dispatch(self, request: Request, call_next):
        request.state.iap_email = self._email
        return await call_next(request)
