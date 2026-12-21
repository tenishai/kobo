"""kobo's OAuth 2.1 Authorization Server (MCP server arc, Task 4): the
`/oauth/*` and `/.well-known/*` routes that turn a Google-verified
Workspace identity into the rotating access/refresh token pairs Tasks
2-3 built (`kobo_api.mcp.jwt`, `kobo_api.mcp.refresh_tokens`). The
2026-08-22 MCP server design's "Identity and auth" section is the flow
narrative this module implements.

**Flow** (public client, PKCE S256, one pre-registered `client_id`):

1. `GET /oauth/authorize` -- validates `client_id`/`redirect_uri`/PKCE,
   mints a short-lived `state` JWT carrying the client's own
   `redirect_uri`, PKCE `code_challenge`, and opaque `state` param, then
   302s to Google, or to the org's own OpenID Connect provider when
   `config.mcp.oauth_issuer` names one (`kobo_api.sign_in.OidcProvider`;
   its callback is `/oauth/callback`, and there is no `hd` to check: the
   provider's own application is the org gate).
2. `GET /oauth/google/callback` -- verifies the `state` JWT, exchanges
   the Google `code` via the injectable `GoogleIdentity` seam, hard-
   checks the verified ID token's `hd` claim against
   `config.mcp.workspace_domain` (the `hd` *hint* sent in step 1 is never
   itself trusted -- only the value Google's own signed ID token
   attests to is), mints an `authorization_code` JWT, and redirects back
   to the client's own `redirect_uri`.
3. `POST /oauth/token`, `grant_type=authorization_code` -- verifies the
   code JWT and PKCE (`hmac.compare_digest`, never `==`), then mints an
   access token and starts a brand-new refresh-token family
   (`kobo_api.mcp.refresh_tokens.create_family`).
4. `POST /oauth/token`, `grant_type=refresh_token` -- rotates via
   `kobo_api.mcp.refresh_tokens.consume`; `None` means `invalid_grant`
   (`consume` has already revoked the family internally if this was a
   replay).

**jti vs rtid (read this before touching a refresh token).**
`kobo_api.mcp.jwt.mint` generates its own `jti` claim internally and
*refuses* a caller-supplied `jti` kwarg (a smuggling guard -- see that
module's `_RESERVED_CLAIMS`). But `kobo_api.mcp.refresh_tokens.
create_family`/`consume` need to hand a specific id back to the caller
for that exact id to be the one persisted and later looked up again
(`consume`'s return value is a jti STRING it has already inserted as a
new row's primary key). Since the refresh JWT can't carry that value as
its own `jti` claim, it rides as a separate extra claim: `rtid` (refresh
token id -- the family-store row id, i.e. `MCPRefreshToken.jti`). A
refresh JWT's own `jti` claim is therefore cosmetic here -- unique per
token, never looked up, never read by this module after mint. Its
`rtid` claim is the ONLY thing ever handed to `consume()`. Every mint of
a refresh token in this module sets `rtid` explicitly; every verify of
one reads `claims["rtid"]`, never `claims["jti"]`, before calling
`consume`.

**Google seam.** `GoogleIdentity` is a two-method `Protocol`
(`auth_url`, `exchange_and_verify`). The real implementation,
`_GoogleOIDC`, is constructed lazily per request from `config.mcp` when
`app.state.mcp_google` isn't set on the FastAPI app; tests inject a fake
there instead, so the whole suite runs with no network dependency on
Google's own endpoints. `_GoogleOIDC` reads the OAuth client secret from
the env var NAMED by `config.mcp.oauth_client_secret_env` at call time
(never cached, never held past the one call that needs it), and
verifies Google's `id_token` against Google's own JWKS via a
module-level-cached `PyJWKClient` (one client for the process, since
Google's JWKS endpoint and keys don't change per request).

**Issuer.** `config.mcp.issuer_base_url` (added by this task; see its
own docstring on `kobo_api.config.MCPConfig` for why it's a new field
rather than reusing `Config.api_base_url`) is this room's externally-
reachable base URL, used to build the well-known documents' absolute
endpoint URLs and the `redirect_uri` kobo registers with Google for its
own callback. Empty (the default, matching an org that hasn't
configured it yet) means the well-known documents fall back to relative
endpoint paths and the Google callback `redirect_uri` falls back to the
incoming request's own base URL -- both fine for local dev/tests,
neither sufficient for a real deployment.

**Redirect allowlist.** An https address `config.mcp.redirect_hosts` lists
(by default the one assistant callback a room allowed before the list
existed), or any URL whose host is this machine (`localhost`, `127.0.0.1`,
`[::1]`, any port, http or https): `kobo_api.mcp.identity.redirect_allowed`.
Checked at `/oauth/authorize` AND again at `/oauth/token`: the
value travels inside the signed `state` -> `authorization_code` JWT
chain (so it can't be forged in transit), but the token endpoint
re-validates the embedded value against the allowlist independently
rather than simply trusting a value that already passed through a JWT
once -- defense in depth against this module's own future edits, not
against the client.

**Two routers.** `token_router` is what every room that mints tokens
serves: the two well-known documents, `/oauth/token` and
`/oauth/register`. `router` adds the sign-in through a client of the
room's own (`/oauth/authorize` and its callbacks) and is what a room with
`mcp.oauth_client_id` mounts. A room that is its own authorization server
(`kobo_api.mcp.identity`: `session`, `proxy`) mounts `token_router` and the
consent page (`kobo_api.mcp.consent`) in place of the sign-in. The client
id, the signing key and the issuer are read through `kobo_api.mcp.identity`
so both speak of the same three values.

**Sync routes, real house style.** Every route here is a plain `def`,
matching `kobo_api.main`'s own routes -- FastAPI runs sync path
functions in a threadpool, so the one network hop this module ever
makes (`_GoogleOIDC.exchange_and_verify`'s call to Google) uses a plain
`httpx.Client` context manager rather than an async client.

**Session dependency.** `get_session` below is a deliberate near-
duplicate of `kobo_api.main.get_session` (same body: read
`request.app.state.session_factory`, yield a session, close it) rather
than an import from `kobo_api.main` -- Task 9 wires this router INTO
`main.py`, and an import in the other direction here would create a
circular import the moment that happens. Both read the same
`app.state.session_factory` any real `create_app` sets, so the behavior
is identical either way.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import uuid
from collections.abc import Iterator
from typing import Protocol
from urllib.parse import urlencode, urlparse

import httpx
import jwt as pyjwt
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from jwt import PyJWKClient
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from kobo_api.config import Config, MCPConfig
from kobo_api.mcp import identity, rate_limit
from kobo_api.mcp.jwt import (
    ACCESS_TTL_S,
    CODE_TTL_S,
    REFRESH_TTL_S,
    STATE_TTL_S,
    TokenError,
    mint,
    verify,
)
from kobo_api.mcp.refresh_tokens import (
    LEFT_REASON,
    consume,
    create_family,
    redeem_code,
    revoke_family,
)
from kobo_api.sign_in import OidcError, OidcProvider, provider_for

log = logging.getLogger(__name__)

# Sign-in through a client of the room's own, plus everything below.
router = APIRouter()
# What every room that mints tokens serves: discovery, token, registration.
token_router = APIRouter()

# --- Redirect allowlist (ruling: checked at /oauth/authorize AND again at
# /oauth/token) --------------------------------------------------------


def _redirect_uri_allowed(cfg: Config, uri: str) -> bool:
    """`identity.redirect_allowed`: an app on this machine, or an https
    address `mcp.redirect_hosts` lists. http and https only, so a file:// or
    custom-scheme address that names its host "localhost" never passes."""
    return identity.redirect_allowed(cfg, uri)


# --- Speed bump on the two routes anyone can post to -----------------------

# Calls per address in `rate_limit.WINDOW_S`, per process. A service that
# refreshes for a whole organisation comes from a few addresses, so the token
# ceiling is far past what its people's assistants ask for.
TOKEN_LIMIT = 300
TOKEN_BUCKET = "oauth-token"
REGISTER_LIMIT = 30
REGISTER_BUCKET = "oauth-register"


def _too_many(request: Request, *, limit: int, bucket: str) -> JSONResponse | None:
    """A 429 when this address is over `limit` for the minute, else None.
    Counted by the address the perimeter reports (the first hop of
    X-Forwarded-For), else the peer."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    address = forwarded or (request.client.host if request.client is not None else "unknown")
    if rate_limit.check(address[:64], limit=limit, bucket=bucket):
        return None
    return JSONResponse(
        {"error": "temporarily_unavailable", "error_description": "too many requests, try again in a minute"},
        status_code=429,
        headers={"Retry-After": str(int(rate_limit.WINDOW_S))},
    )


# --- PKCE (S256 only) -------------------------------------------------------


def _pkce_matches(verifier: str, challenge: str) -> bool:
    if not verifier or not challenge:
        return False
    computed = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return hmac.compare_digest(computed, challenge)


# --- Signing key --------------------------------------------------------


def _key(cfg: Config) -> bytes:
    """The key this room signs MCP tokens with (`identity.signing_key_for`):
    the one named by `cfg.mcp.jwt_key_env`, so an org that overlays a
    non-default env var name is honored everywhere this module mints or
    verifies a token, or the one a room with its own sign-in derives."""
    return identity.signing_key_for(cfg)


# --- Session dependency (see module docstring for why this isn't an
# import from kobo_api.main) ----------------------------------------------


def get_session(request: Request) -> Iterator[Session]:
    session_factory: sessionmaker[Session] = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


# --- Google identity seam ---------------------------------------------------


class GoogleIdentity(Protocol):
    """The one seam this module has onto Google: build the URL that sends
    a browser to Google's consent screen, and turn a Google authorization
    `code` into verified ID-token claims. Real impl below (`_GoogleOIDC`);
    tests inject a fake via `app.state.mcp_google`."""

    def auth_url(self, *, state_jwt: str, redirect_uri: str) -> str: ...

    def exchange_and_verify(self, *, code: str, redirect_uri: str) -> dict: ...


class GoogleIdentityError(RuntimeError):
    """`exchange_and_verify` failed: token exchange, network, JWKS lookup,
    signature verification, or an unexpected `iss`. The callback route
    turns this into a 502 rather than letting a raw exception surface as
    an unhandled 500 -- Google being unreachable (or a real attack
    reusing a stale JWKS) is an operational fact, not a bug in this
    module."""


_GOOGLE_CALLBACK = "/oauth/google/callback"
_PROVIDER_CALLBACK = "/oauth/callback"
_GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_GOOGLE_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})

# Cached at module level (ruling: "cache the client at module level") --
# PyJWKClient does its own internal JWKS caching/refresh-on-unknown-kid, so
# one instance for the process is exactly right, same posture as
# `kobo_api.iap.IapVerifier`'s own JWKS cache, just via PyJWT's own client
# instead of a hand-rolled one.
_jwks_client: PyJWKClient | None = None


def _get_jwks_client() -> PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = PyJWKClient(_GOOGLE_JWKS_URL)
    return _jwks_client


class _GoogleOIDC:
    """Real `GoogleIdentity`: httpx + Google's token endpoint + Google's
    JWKS. Constructed lazily per request (see `_google_identity` below)
    from `Config.mcp` alone -- it holds no long-lived network resources of
    its own beyond the module-level JWKS client cache above. The client id
    it reads off the config is the application registered with Google, and
    it is read here only to talk to Google."""

    def __init__(self, config: MCPConfig):
        self._config = config

    def auth_url(self, *, state_jwt: str, redirect_uri: str) -> str:
        params = {
            "client_id": self._config.oauth_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state_jwt,
        }
        if self._config.workspace_domain:
            # A hint only -- the callback hard-checks the verified ID
            # token's own `hd` claim, never this request-side value.
            params["hd"] = self._config.workspace_domain
        return f"{_GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}"

    def exchange_and_verify(self, *, code: str, redirect_uri: str) -> dict:
        client_secret = os.environ.get(self._config.oauth_client_secret_env, "")
        try:
            with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0)) as client:
                response = client.post(
                    _GOOGLE_TOKEN_ENDPOINT,
                    data={
                        "code": code,
                        "client_id": self._config.oauth_client_id,
                        "client_secret": client_secret,
                        "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code",
                    },
                )
                response.raise_for_status()
            id_token = response.json()["id_token"]

            signing_key_obj = _get_jwks_client().get_signing_key_from_jwt(id_token)
            claims = pyjwt.decode(
                id_token,
                key=signing_key_obj.key,
                algorithms=["RS256"],
                audience=self._config.oauth_client_id,
                options={"require": ["exp", "iat"]},
            )
        except Exception as exc:  # network, bad JSON, bad JWKS, bad signature...
            log.warning("mcp oauth: google token exchange/verify failed: %s", exc)
            raise GoogleIdentityError(
                "google token exchange or id_token verification failed"
            ) from exc

        if claims.get("iss") not in _GOOGLE_ISSUERS:
            raise GoogleIdentityError("unexpected issuer in google id_token")

        return claims


class _ProviderOIDC:
    """`GoogleIdentity` over any OpenID Connect provider, for a room whose
    `mcp.oauth_issuer` names one (the seam keeps its first provider's name).
    The provider object is the room sign-in's own (`kobo_api.sign_in`), so
    discovery, the key set and the ID token checks are one piece of code."""

    def __init__(self, provider: OidcProvider):
        self._provider = provider

    def auth_url(self, *, state_jwt: str, redirect_uri: str) -> str:
        try:
            return self._provider.auth_url(state=state_jwt, redirect_uri=redirect_uri)
        except OidcError as exc:
            raise GoogleIdentityError(str(exc)) from exc

    def exchange_and_verify(self, *, code: str, redirect_uri: str) -> dict:
        try:
            return self._provider.exchange(code=code, redirect_uri=redirect_uri)
        except OidcError as exc:
            raise GoogleIdentityError(str(exc)) from exc


def _google_identity(request: Request) -> GoogleIdentity:
    existing = getattr(request.app.state, "mcp_google", None)
    if existing is not None:
        return existing
    cfg: Config = request.app.state.config
    if cfg.mcp.oauth_issuer:
        return _ProviderOIDC(
            provider_for(cfg.mcp.oauth_issuer, cfg.mcp.oauth_client_id, cfg.mcp.oauth_client_secret_env)
        )
    return _GoogleOIDC(cfg.mcp)


def _google_redirect_uri(request: Request, cfg: Config) -> str:
    """The redirect_uri kobo presents to Google for its OWN callback --
    distinct from the client's `redirect_uri` (Claude.ai/localhost, where
    the final authorization code goes). Must be identical between the
    initial auth request and the token exchange, so it's computed the
    same deterministic way both times rather than threaded through the
    state JWT."""
    if identity.base_url(cfg):
        base = identity.base_url(cfg).rstrip("/")
    else:
        base = str(request.base_url).rstrip("/")
    # A provider of the org's own is registered with the plain address; the
    # Google one keeps the address every existing Google client lists.
    return f"{base}{_PROVIDER_CALLBACK if cfg.mcp.oauth_issuer else _GOOGLE_CALLBACK}"


# --- Well-known documents ---------------------------------------------------


def _issuer(cfg: Config) -> str:
    return identity.base_url(cfg).rstrip("/")


def _authorize_path(cfg: Config) -> str:
    """Where a person is sent to allow an assistant: the sign-in through the
    room's own client where it names one, else the room's consent page."""
    return "/oauth/authorize" if cfg.mcp.oauth_client_id else identity.CONSENT_PATH


def _endpoint(cfg: Config, path: str) -> str:
    base = _issuer(cfg)
    return f"{base}{path}" if base else path


@token_router.get("/.well-known/oauth-authorization-server")
def authorization_server_metadata(request: Request) -> dict:
    cfg: Config = request.app.state.config
    return {
        "issuer": _issuer(cfg),
        "authorization_endpoint": _endpoint(cfg, _authorize_path(cfg)),
        "token_endpoint": _endpoint(cfg, "/oauth/token"),
        "registration_endpoint": _endpoint(cfg, "/oauth/register"),
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


@token_router.get("/.well-known/oauth-protected-resource")
def protected_resource_metadata(request: Request) -> dict:
    cfg: Config = request.app.state.config
    return {
        "resource": _endpoint(cfg, "/mcp"),
        "authorization_servers": [_issuer(cfg)],
    }


# --- GET /oauth/authorize ---------------------------------------------------


@router.get("/oauth/authorize")
def authorize(
    request: Request,
    response_type: str = "",
    client_id: str = "",
    redirect_uri: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "",
    state: str = "",
) -> Response:
    cfg: Config = request.app.state.config

    if response_type != "code":
        return JSONResponse({"error": "unsupported_response_type"}, status_code=400)

    if client_id != identity.client_id(cfg):
        return JSONResponse({"error": "unauthorized_client"}, status_code=400)

    if not _redirect_uri_allowed(cfg, redirect_uri):
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "redirect_uri is not on the allowlist",
            },
            status_code=400,
        )

    if code_challenge_method != "S256" or not code_challenge:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "PKCE with code_challenge_method=S256 is required",
            },
            status_code=400,
        )

    state_jwt = mint(
        "state",
        identity.client_id(cfg),
        identity.client_id(cfg),
        STATE_TTL_S,
        key=_key(cfg),
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
        client_state=state,
    )

    google = _google_identity(request)
    google_redirect = _google_redirect_uri(request, cfg)
    try:
        location = google.auth_url(state_jwt=state_jwt, redirect_uri=google_redirect)
    except GoogleIdentityError as exc:
        # Only a provider read from its discovery document can fail here.
        log.warning("mcp oauth: the sign-in provider could not be reached: %s", exc)
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "the sign-in provider could not be reached",
            },
            status_code=502,
        )
    return RedirectResponse(location, status_code=302)


# --- GET /oauth/google/callback ----------------------------------------------


@router.get(_GOOGLE_CALLBACK)
@router.get(_PROVIDER_CALLBACK)
def google_callback(request: Request, code: str = "", state: str = "") -> Response:
    cfg: Config = request.app.state.config

    try:
        state_claims = verify(state, "state", identity.client_id(cfg), key=_key(cfg))
    except TokenError:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "state is invalid or expired",
            },
            status_code=400,
        )

    google = _google_identity(request)
    google_redirect = _google_redirect_uri(request, cfg)
    try:
        id_claims = google.exchange_and_verify(code=code, redirect_uri=google_redirect)
    except GoogleIdentityError as exc:
        log.warning("mcp oauth: google exchange failed: %s", exc)
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "could not verify the google sign in",
            },
            status_code=502,
        )

    # The Workspace check is Google's org gate. A provider of the org's own
    # signs in nobody but the org's people, so there is no domain to compare.
    if not cfg.mcp.oauth_issuer and id_claims.get("hd") != cfg.mcp.workspace_domain:
        return JSONResponse(
            {
                "error": "forbidden",
                "error_description": "account is outside the configured workspace",
            },
            status_code=403,
        )

    # Google marks an address it has not confirmed belongs to the account;
    # the email is the identity every gate reads, so an unconfirmed one is
    # not one. A boolean in an ID token, the word in some older answers.
    if id_claims.get("email_verified") not in (True, "true"):
        return JSONResponse(
            {
                "error": "forbidden",
                "error_description": "the account's email is not verified",
            },
            status_code=403,
        )

    email = id_claims.get("email", "")
    # Google has just vouched for the person, so a directory that cannot
    # answer does not stop a sign-in; one that says they are gone does.
    if _still_here(request, email) is False:
        log.warning("mcp oauth: sign-in refused, the directory no longer has %s", email)
        return JSONResponse(
            {
                "error": "forbidden",
                "error_description": "the account is no longer active in the directory",
            },
            status_code=403,
        )

    code_jwt = mint_code(
        cfg,
        email=email,
        code_challenge=state_claims["code_challenge"],
        redirect_uri=state_claims["redirect_uri"],
    )
    location = back_to_client(
        state_claims["redirect_uri"], {"code": code_jwt}, state_claims.get("client_state", "")
    )
    return RedirectResponse(location, status_code=302)


def mint_code(cfg: Config, *, email: str, code_challenge: str, redirect_uri: str) -> str:
    """The single-use authorization code for `email`: what the sign-in
    callback above and the room's consent page (`kobo_api.mcp.consent`) both
    hand the client, and what `/oauth/token` below exchanges."""
    return mint(
        "authorization_code",
        email,
        identity.client_id(cfg),
        CODE_TTL_S,
        key=_key(cfg),
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
    )


def back_to_client(redirect_uri: str, answer: dict[str, str], client_state: str) -> str:
    """The client's own redirect address with the room's answer on it, and
    the `state` the client sent when it sent one."""
    query = dict(answer)
    if client_state:
        query["state"] = client_state
    separator = "&" if urlparse(redirect_uri).query else "?"
    return f"{redirect_uri}{separator}{urlencode(query)}"


# --- POST /oauth/token -------------------------------------------------------


def _token_response(cfg: Config, *, email: str, rtid: str, family_id: str) -> dict:
    access_token = mint(
        "access_token",
        email,
        identity.client_id(cfg),
        ACCESS_TTL_S,
        key=_key(cfg),
        scope="mcp",
    )
    refresh_token = mint(
        "refresh_token",
        email,
        identity.client_id(cfg),
        REFRESH_TTL_S,
        key=_key(cfg),
        rtid=rtid,
        family_id=family_id,
    )
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_S,
        "refresh_token": refresh_token,
        "scope": "mcp",
    }


def _grant_authorization_code(
    cfg: Config,
    session: Session,
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    client_id: str,
) -> JSONResponse:
    if client_id != identity.client_id(cfg):
        return JSONResponse({"error": "invalid_client"}, status_code=400)

    try:
        claims = verify(
            code, "authorization_code", identity.client_id(cfg), key=_key(cfg)
        )
    except TokenError:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    embedded_redirect_uri = claims.get("redirect_uri", "")
    if not _redirect_uri_allowed(cfg, embedded_redirect_uri):
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    if redirect_uri and redirect_uri != embedded_redirect_uri:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    if not _pkce_matches(code_verifier, claims.get("code_challenge", "")):
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    email = claims["sub"]
    own_jti = uuid.uuid4().hex
    try:
        family_id = create_family(session, jti=own_jti, email=email)
        # Spend the code (issue #196). Its own jti is the key, so a second
        # exchange of the same code, sequential or concurrent, fails here
        # and takes the first exchange's family down with it.
        replayed = redeem_code(
            session, jti=claims["jti"], email=email, family_id=family_id
        )
        if replayed is not None:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        session.commit()
    except OperationalError:
        session.rollback()
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=503)

    return JSONResponse(
        _token_response(cfg, email=email, rtid=own_jti, family_id=family_id)
    )


def _still_here(request: Request, email: str) -> bool | None:
    """Whether the room's directory still has this person: True or False
    from the directory, None when it could not say. A room with no
    directory wired has nobody to ask, and that is True: the Google and
    domain checks at sign-in are then all there is, as before."""
    clients = getattr(request.app.state, "clients", None)
    resolver = getattr(clients, "groups", None)
    check = getattr(resolver, "still_here", None)
    return True if check is None else check(email)


def _grant_refresh_token(
    request: Request, session: Session, *, refresh_token: str, client_id: str
) -> JSONResponse:
    cfg: Config = request.app.state.config
    if client_id and client_id != identity.client_id(cfg):
        return JSONResponse({"error": "invalid_client"}, status_code=400)

    try:
        claims = verify(
            refresh_token, "refresh_token", identity.client_id(cfg), key=_key(cfg)
        )
    except TokenError:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    email = claims["sub"]
    rtid = claims.get("rtid", "")
    # Google is asked once, at sign-in; a refresh is the room's own token
    # coming back, up to thirty days later. So each refresh asks the
    # directory whether the person is still there (cached, so a client that
    # refreshes every fifteen minutes costs one lookup each time). Asked
    # before the session is first used: a slow directory holds no database
    # connection. One that cannot answer refuses for now and leaves the
    # token as it was, so the next try works once it can.
    here = _still_here(request, email)
    if here is None:
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=503)
    if here is False:
        log.warning("mcp oauth: refresh refused, the directory no longer has %s", email)
        try:
            revoke_family(
                session, family_id=claims.get("family_id", ""), reason=LEFT_REASON
            )
            session.commit()
        except OperationalError:
            session.rollback()
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    try:
        new_jti = consume(session, jti=rtid, email=email)
        session.commit()
    except OperationalError:
        session.rollback()
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=503)

    if new_jti is None:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    return JSONResponse(
        _token_response(
            cfg, email=email, rtid=new_jti, family_id=claims.get("family_id", "")
        )
    )


@token_router.post("/oauth/token")
def token(
    request: Request,
    session: Session = Depends(get_session),  # noqa: B008
    grant_type: str = Form(""),
    code: str = Form(""),
    code_verifier: str = Form(""),
    redirect_uri: str = Form(""),
    client_id: str = Form(""),
    refresh_token: str = Form(""),
) -> JSONResponse:
    cfg: Config = request.app.state.config
    refused = _too_many(request, limit=TOKEN_LIMIT, bucket=TOKEN_BUCKET)
    if refused is not None:
        return refused

    if grant_type == "authorization_code":
        return _grant_authorization_code(
            cfg,
            session,
            code=code,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            client_id=client_id,
        )
    if grant_type == "refresh_token":
        return _grant_refresh_token(
            request, session, refresh_token=refresh_token, client_id=client_id
        )

    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


# --- POST /oauth/register ----------------------------------------------------


class ClientRegistrationRequest(BaseModel):
    """RFC 7591 dynamic client registration request. Only `redirect_uris`
    matters here -- kobo has exactly one pre-registered public client
    (`identity.client_id`), so every other RFC 7591 field a real
    client might send (`client_name`, `grant_types`, ...) is accepted and
    ignored rather than rejected."""

    redirect_uris: list[str] = []

    model_config = {"extra": "allow"}


@token_router.post("/oauth/register")
def register(payload: ClientRegistrationRequest, request: Request) -> Response:
    cfg: Config = request.app.state.config
    refused = _too_many(request, limit=REGISTER_LIMIT, bucket=REGISTER_BUCKET)
    if refused is not None:
        return refused

    if not all(_redirect_uri_allowed(cfg, uri) for uri in payload.redirect_uris):
        return JSONResponse(
            {
                "error": "invalid_redirect_uri",
                "error_description": "one or more redirect_uris are not allowed",
            },
            status_code=400,
        )

    return JSONResponse(
        {
            "client_id": identity.client_id(cfg),
            "token_endpoint_auth_method": "none",
            "redirect_uris": payload.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }
    )


# The sign-in router serves everything the token router does. Included last,
# once every route above is on it.
router.include_router(token_router)
