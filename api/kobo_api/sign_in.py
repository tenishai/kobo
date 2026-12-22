"""The room's own sign-in, through any OpenID Connect provider.

A room used to know who a person was only from an identity proxy's signed
header (`kobo_api.iap`), which ties it to the one cloud that runs that proxy.
With a `sign_in` block in the config the room signs people in itself: it
sends a browser to the provider (Okta, Entra ID, Cognito, Google, anything
with a discovery document), checks what comes back, and keeps a signed
session cookie for `sign_in.session_days`. Nothing here is specific to a
provider or a cloud.

Three parts:

* `OidcProvider`: discovery, the authorization address, the code exchange and
  the ID token check. The MCP server's sign-in uses the same class when
  `mcp.oauth_issuer` is set (`kobo_api.mcp.oauth_as`).
* `/auth/login`, `/auth/callback`, `/auth/logout`, `/auth/signed-out` (`router`).
* `SessionMiddleware`: every request outside the exempt roots carries a valid
  session or is turned away. It stamps `request.state.iap_email`, the one
  identity attribute every gate already reads, so nothing downstream knows
  which way a person came in.

An identity proxy can stay in front as an outer layer. `IapMiddleware` then
runs first and still refuses a request without its assertion; this module
runs inside it and its session says who the person is.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import os
import secrets
import threading
import time
from functools import lru_cache
from urllib.parse import quote, urlencode, urlparse

import httpx
import jwt as pyjwt
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from kobo_api.config import Config
from kobo_api.iap import UNAUTHORIZED_BODY, _is_exempt, _normalize
from kobo_api.mcp.jwt import TokenError, mint, signing_key, verify

log = logging.getLogger(__name__)

LOGIN_PATH = "/auth/login"
CALLBACK_PATH = "/auth/callback"
LOGOUT_PATH = "/auth/logout"
# Where the provider sends a browser back once it has ended its own session.
SIGNED_OUT_PATH = "/auth/signed-out"
_AUTH_PATHS = frozenset({LOGIN_PATH, CALLBACK_PATH, LOGOUT_PATH, SIGNED_OUT_PATH})

# Where `exchange` puts the ID token itself when the caller asks to keep it.
_ID_TOKEN = "_id_token"
# A browser drops a cookie over 4096 bytes, name and attributes included.
_ID_TOKEN_COOKIE_MAX = 3800

# The audience and types of the two tokens this module signs, so neither can
# stand in for the other or for one of the MCP server's.
_AUDIENCE = "kobo-room"
_SESSION_TYP = "session"
_LOGIN_TYP = "sign-in"
# How long a person has to finish signing in at the provider.
_LOGIN_TTL_S = 10 * 60

# How long a "still here" answer from the directory stands before the next
# request asks again, and how soon to ask again when it could not say.
_STANDING_TTL_S = 60 * 60
_STANDING_RETRY_S = 60

_DISCOVERY_TTL_S = 60 * 60
_JWKS_TTL_S = 12 * 60 * 60
# Signature algorithms an ID token may use. Never taken from the token's own
# header alone: a token signed with anything else is refused.
_ID_TOKEN_ALGORITHMS = ("RS256", "ES256")
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class OidcError(RuntimeError):
    """The provider could not be reached, answered something unusable, or
    returned a token that fails a check. The message is short and never
    holds a token or a secret."""


class OidcProvider:
    """One OpenID Connect provider and one application registered with it.

    Everything is read from the provider's discovery document
    (`<issuer>/.well-known/openid-configuration`), so the same code serves
    any provider. `transport` is the test seam: a real boot leaves it None
    and the calls go out over the network.
    """

    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret_env: str,
        transport: httpx.BaseTransport | None = None,
    ):
        self._issuer = issuer.rstrip("/")
        self._client_id = client_id
        self._secret_env = client_secret_env
        self._transport = transport
        self._lock = threading.Lock()
        self._document: dict | None = None
        self._document_at = 0.0
        self._keys: dict[str, dict] = {}
        self._keys_at: float | None = None

    def _http(self) -> httpx.Client:
        return httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), transport=self._transport)

    def _discovery(self) -> dict:
        with self._lock:
            fresh = self._document is not None and time.monotonic() - self._document_at < _DISCOVERY_TTL_S
            if fresh:
                return self._document
            try:
                with self._http() as client:
                    response = client.get(f"{self._issuer}/.well-known/openid-configuration")
                    response.raise_for_status()
                    document = response.json()
            except Exception as exc:
                raise OidcError("the sign-in provider's discovery document could not be read") from exc
            # The document must describe the issuer it was asked for, or a
            # mistyped address would hand sign-ins to whoever answers there.
            if str(document.get("issuer", "")).rstrip("/") != self._issuer:
                raise OidcError("the sign-in provider's discovery document names a different issuer")
            for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not document.get(field):
                    raise OidcError(f"the sign-in provider's discovery document has no {field}")
            self._document = document
            self._document_at = time.monotonic()
            return document

    def _key(self, kid: str) -> dict | None:
        """The provider's signing key `kid`: from the cache, refetched when
        the cache is old, and once more when the key is not in it (the
        provider rotated since the last fetch)."""
        document = self._discovery()
        with self._lock:
            stale = self._keys_at is None or time.monotonic() - self._keys_at >= _JWKS_TTL_S
            if stale or kid not in self._keys:
                with self._http() as client:
                    response = client.get(document["jwks_uri"])
                    response.raise_for_status()
                    keys = response.json().get("keys", [])
                self._keys = {key["kid"]: key for key in keys if key.get("kid")}
                self._keys_at = time.monotonic()
            return self._keys.get(kid)

    def auth_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_challenge: str | None = None,
        name: bool = False,
    ) -> str:
        params = {
            "client_id": self._client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            # `profile` is where a provider keeps the person's name.
            "scope": "openid email profile" if name else "openid email",
            "state": state,
        }
        if nonce:
            params["nonce"] = nonce
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        endpoint = self._discovery()["authorization_endpoint"]
        separator = "&" if urlparse(endpoint).query else "?"
        return f"{endpoint}{separator}{urlencode(params)}"

    def end_session_url(self, *, id_token: str | None, return_to: str) -> str | None:
        """Where to send a browser to end its session at the provider, or
        None when the provider has no such page. The ID token names the
        session to end; without one the provider asks the person first, and
        it may refuse a return address, so none is sent."""
        endpoint = self._discovery().get("end_session_endpoint")
        if not endpoint:
            return None
        params = {"client_id": self._client_id}
        if id_token:
            params |= {"id_token_hint": id_token, "post_logout_redirect_uri": return_to}
        separator = "&" if urlparse(endpoint).query else "?"
        return f"{endpoint}{separator}{urlencode(params)}"

    def exchange(
        self,
        *,
        code: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_verifier: str | None = None,
        name: bool = False,
        keep_id_token: bool = False,
    ) -> dict:
        """Trade an authorization `code` for the person's verified claims.
        Raises `OidcError` for every way that can fail. With `name` the
        person's name is looked for as well, and not finding one is never a
        failure. With `keep_id_token` the verified token itself comes back
        beside the claims, under `_ID_TOKEN`."""
        document = self._discovery()
        try:
            tokens = self._token_request(document, code, redirect_uri, code_verifier)
            claims = self._verify_id_token(document, tokens["id_token"])
            if nonce is not None and not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
                raise OidcError("the sign-in answer does not belong to this browser")
            # Some providers (Okta's own authorization server among them)
            # leave the address out of an ID token issued beside an access
            # token and serve it from the userinfo endpoint instead. The
            # address and whether it is verified are taken as a pair from
            # one answer, never one from each.
            if "email" not in claims or "email_verified" not in claims:
                info = self._userinfo(document, tokens.get("access_token"), claims["sub"])
                if "email" in info and "email_verified" in info:
                    claims = {**claims, **info}
            elif name and not person_name(claims):
                claims = {**self._name_from_userinfo(document, tokens, claims["sub"]), **claims}
            return {**claims, _ID_TOKEN: tokens["id_token"]} if keep_id_token else claims
        except OidcError:
            raise
        except Exception as exc:  # network, bad JSON, bad key set, bad signature
            log.warning("sign-in: code exchange or ID token check failed: %s", type(exc).__name__)
            raise OidcError("the sign-in could not be verified with the provider") from exc

    def _token_request(self, document: dict, code: str, redirect_uri: str, verifier: str | None) -> dict:
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
        if verifier:
            data["code_verifier"] = verifier
        secret = os.environ.get(self._secret_env, "")
        # A provider that lists no methods takes the secret as basic auth
        # (the specification's default); one that lists the form method takes
        # it in the body, which has no encoding rules to get wrong.
        methods = document.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        auth = None
        if "client_secret_post" in methods:
            data["client_id"] = self._client_id
            data["client_secret"] = secret
        else:
            auth = (quote(self._client_id, safe=""), quote(secret, safe=""))
        with self._http() as client:
            response = client.post(document["token_endpoint"], data=data, auth=auth)
            response.raise_for_status()
            return response.json()

    def _verify_id_token(self, document: dict, id_token: str) -> dict:
        kid = pyjwt.get_unverified_header(id_token).get("kid")
        jwk = self._key(kid) if kid else None
        if jwk is None:
            raise OidcError("the sign-in answer is signed with a key the provider does not list")
        return pyjwt.decode(
            id_token,
            key=pyjwt.PyJWK.from_dict(jwk).key,
            algorithms=list(_ID_TOKEN_ALGORITHMS),
            audience=self._client_id,
            issuer=document["issuer"],
            leeway=60,
            options={"require": ["exp", "iat", "sub"]},
        )

    def _userinfo(self, document: dict, access_token: str | None, subject: str) -> dict:
        endpoint = document.get("userinfo_endpoint")
        if not endpoint or not access_token:
            return {}
        with self._http() as client:
            response = client.get(endpoint, headers={"Authorization": f"Bearer {access_token}"})
            response.raise_for_status()
            info = response.json()
        # The two answers must be about the same person.
        if info.get("sub") != subject:
            raise OidcError("the provider's two answers name different people")
        return {key: info[key] for key in ("email", "email_verified", *_NAME_CLAIMS) if key in info}

    def _name_from_userinfo(self, document: dict, tokens: dict, subject: str) -> dict:
        """The name claims of the userinfo answer, or {} when it has none or
        cannot be asked: a name is a courtesy and never stops a sign-in."""
        try:
            info = self._userinfo(document, tokens.get("access_token"), subject)
        except Exception as exc:  # noqa: BLE001 -- a name is never worth a failed sign-in
            log.info("sign-in: no name from the provider's userinfo: %s", type(exc).__name__)
            return {}
        return {key: info[key] for key in _NAME_CLAIMS if key in info}


@lru_cache(maxsize=8)
def provider_for(issuer: str, client_id: str, client_secret_env: str) -> OidcProvider:
    """One provider object per registered application for the life of the
    process, so its discovery document and keys are fetched once."""
    return OidcProvider(issuer=issuer, client_id=client_id, client_secret_env=client_secret_env)


# Where a provider puts a person's name, and how much of one the room keeps.
_NAME_CLAIMS = ("name", "given_name", "family_name")
_NAME_MAX = 80


def person_name(claims: dict) -> str | None:
    """The person's name as the provider gave it (`name`, else the given and
    family names), on one line, or None when it gave none."""
    name = claims.get("name")
    if not isinstance(name, str) or not name.strip():
        parts = [claims.get(key) for key in ("given_name", "family_name")]
        name = " ".join(part for part in parts if isinstance(part, str))
    return " ".join(name.split())[:_NAME_MAX].strip() or None


def email_is_verified(claims: dict) -> bool:
    """The address is the identity every gate reads, so one the provider has
    not confirmed is not one. A boolean in an ID token, the word in some
    older answers."""
    return claims.get("email_verified") in (True, "true")


# --- the session ------------------------------------------------------------


def _provider(request: Request) -> OidcProvider:
    existing = getattr(request.app.state, "sign_in_provider", None)
    if existing is not None:
        return existing
    block = request.app.state.config.sign_in
    return provider_for(block.issuer, block.client_id, block.client_secret_env)


def _key(cfg: Config) -> bytes:
    return signing_key(cfg.sign_in.session_key_env)


def _secure(cfg: Config) -> bool:
    return cfg.sign_in.room_url.startswith("https://")


def session_cookie_name(cfg: Config) -> str:
    # The `__Host-` prefix makes a browser refuse the cookie unless it is
    # Secure, has no Domain and Path=/, so another site under the same
    # parent domain cannot set one. A laptop room on plain http cannot use it.
    return "__Host-kobo-session" if _secure(cfg) else "kobo-session"


def _login_cookie_name(cfg: Config) -> str:
    return "__Host-kobo-sign-in" if _secure(cfg) else "kobo-sign-in"


def _id_token_cookie_name(cfg: Config) -> str:
    return "__Host-kobo-id-token" if _secure(cfg) else "kobo-id-token"


def mint_session(cfg: Config, email: str, name: str | None = None) -> str:
    named = {"name": name} if name else {}
    return mint(
        _SESSION_TYP, email.lower(), _AUDIENCE, cfg.sign_in.session_days * 86400, key=_key(cfg), **named
    )


def session_person(cfg: Config, token: str | None) -> tuple[str, str | None] | None:
    """Whose session `token` is, as (email, name), or None when it is
    missing, expired, signed with another key or not a session at all. The
    name is None for a session made without one."""
    if not token:
        return None
    try:
        claims = verify(token, _SESSION_TYP, _AUDIENCE, key=_key(cfg))
    except TokenError:
        return None
    name = claims.get("name")
    return claims["sub"], name if isinstance(name, str) and name else None


def session_email(cfg: Config, token: str | None) -> str | None:
    """The email of `session_person`, or None."""
    person = session_person(cfg, token)
    return person[0] if person else None


def _set_cookie(response: Response, cfg: Config, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name, value, max_age=max_age, path="/", httponly=True, secure=_secure(cfg), samesite="lax"
    )


def _drop_cookie(response: Response, cfg: Config, name: str) -> None:
    response.delete_cookie(name, path="/", httponly=True, secure=_secure(cfg), samesite="lax")


def _safe_next(value: str | None) -> str:
    """Where to send a person after sign-in: a path inside the room, never
    an address elsewhere and never one of the sign-in pages themselves."""
    if not value or not value.startswith("/") or value.startswith(("//", "/\\")):
        return "/"
    if any(ord(ch) < 0x20 for ch in value) or "\\" in value:
        return "/"
    if _normalize(urlparse(value).path) in _AUTH_PATHS:
        return "/"
    return value


def _redirect_uri(cfg: Config) -> str:
    return f"{cfg.sign_in.room_url.rstrip('/')}{CALLBACK_PATH}"


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin: 0; font: 16px/1.5 system-ui, sans-serif; display: grid; min-height: 100vh; place-items: center; }}
  main {{ max-width: 28rem; padding: 1.5rem; }}
  h1 {{ font-size: 1.25rem; margin: 0 0 0.5rem; }}
  p {{ margin: 0 0 1rem; }}
</style>
</head>
<body>
<main>
<h1>{title}</h1>
<p>{body}</p>
<p><a href="{href}">{link}</a></p>
</main>
</body>
</html>
"""


def _page(title: str, body: str, *, link: str, href: str = LOGIN_PATH, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        _PAGE.format(
            title=html.escape(title), body=html.escape(body), link=html.escape(link), href=html.escape(href)
        ),
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _could_not_sign_in(cfg: Config, body: str, status_code: int) -> HTMLResponse:
    response = _page("Sign-in did not finish", body, link="Try again", status_code=status_code)
    _drop_cookie(response, cfg, _login_cookie_name(cfg))
    return response


router = APIRouter()


@router.get(LOGIN_PATH)
def login(request: Request, next: str = "/") -> Response:
    cfg: Config = request.app.state.config
    target = _safe_next(next)
    if session_email(cfg, request.cookies.get(session_cookie_name(cfg))):
        return RedirectResponse(target, status_code=302)

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    try:
        location = _provider(request).auth_url(
            state=state,
            redirect_uri=_redirect_uri(cfg),
            nonce=nonce,
            code_challenge=challenge,
            name=cfg.sign_in.ask_name,
        )
    except OidcError as exc:
        log.warning("sign-in: %s", exc)
        return _page(
            "Sign-in is not available right now",
            f"The room could not reach {cfg.sign_in.provider}. Try again in a minute.",
            link="Try again",
            href=f"{LOGIN_PATH}?{urlencode({'next': target})}",
            status_code=502,
        )
    # What the callback needs to recognize its own request, kept in this
    # browser only: the state it sent, the nonce the ID token must carry, the
    # PKCE verifier and where the person was going.
    pending = mint(
        _LOGIN_TYP, state, _AUDIENCE, _LOGIN_TTL_S, key=_key(cfg), nonce=nonce, verifier=verifier, next=target
    )
    response = RedirectResponse(location, status_code=302)
    _set_cookie(response, cfg, _login_cookie_name(cfg), pending, _LOGIN_TTL_S)
    return response


@router.get(CALLBACK_PATH)
def callback(request: Request, code: str = "", state: str = "", error: str = "") -> Response:
    cfg: Config = request.app.state.config
    provider_name = cfg.sign_in.provider
    try:
        pending = verify(
            request.cookies.get(_login_cookie_name(cfg), ""), _LOGIN_TYP, _AUDIENCE, key=_key(cfg)
        )
    except TokenError:
        return _could_not_sign_in(cfg, "The sign-in took too long or was started in another browser.", 400)
    if not state or not hmac.compare_digest(pending["sub"], state):
        return _could_not_sign_in(cfg, "The sign-in answer does not belong to this browser.", 400)
    if error or not code:
        log.info("sign-in: the provider answered %r", error[:80])
        return _could_not_sign_in(cfg, f"{provider_name} did not sign you in.", 403)

    try:
        claims = _provider(request).exchange(
            code=code,
            redirect_uri=_redirect_uri(cfg),
            nonce=pending["nonce"],
            code_verifier=pending["verifier"],
            name=cfg.sign_in.ask_name,
            keep_id_token=cfg.sign_in.end_provider_session,
        )
    except OidcError as exc:
        log.warning("sign-in: %s", exc)
        return _could_not_sign_in(cfg, f"The room could not check the answer from {provider_name}.", 502)

    email = str(claims.get("email") or "").lower()
    if not email or not email_is_verified(claims):
        return _could_not_sign_in(cfg, f"{provider_name} has no verified email address for you.", 403)
    # The provider has just vouched for the person, so a directory that
    # cannot answer does not stop a sign-in; one that says they are gone does.
    if _still_here(request, email) is False:
        log.warning("sign-in refused: the directory no longer has %s", email)
        return _could_not_sign_in(cfg, "Your account is no longer active in the directory.", 403)

    response = RedirectResponse(_safe_next(pending.get("next")), status_code=302)
    session = mint_session(cfg, email, person_name(claims) if cfg.sign_in.ask_name else None)
    _set_cookie(response, cfg, session_cookie_name(cfg), session, cfg.sign_in.session_days * 86400)
    id_token = claims.get(_ID_TOKEN)
    if id_token and len(id_token) <= _ID_TOKEN_COOKIE_MAX:
        # Only `logout` reads it, to tell the provider which session to end.
        _set_cookie(response, cfg, _id_token_cookie_name(cfg), id_token, cfg.sign_in.session_days * 86400)
    _drop_cookie(response, cfg, _login_cookie_name(cfg))
    return response


@router.get(LOGOUT_PATH)
def logout(request: Request) -> Response:
    """End the room's own session. The provider's session is left alone (it
    is the person's sign-in to everything else too) unless
    `sign_in.end_provider_session` is set, so this answers with a page
    instead of the room: sending a browser straight back would sign it in
    again without a word."""
    cfg: Config = request.app.state.config
    location = None
    body = "Your session in this room has ended."
    if cfg.sign_in.end_provider_session:
        try:
            location = _provider(request).end_session_url(
                id_token=request.cookies.get(_id_token_cookie_name(cfg)),
                return_to=f"{cfg.sign_in.room_url.rstrip('/')}{SIGNED_OUT_PATH}",
            )
        except OidcError as exc:
            log.warning("sign-out: %s", exc)
        if location is None:
            log.warning("sign-out: the provider's session was not ended")
            body += f" You may still be signed in to {cfg.sign_in.provider}."
    if location:
        response: Response = RedirectResponse(location, status_code=302, headers={"Cache-Control": "no-store"})
    else:
        response = _page("You are signed out", body, link="Sign in again")
    _drop_cookie(response, cfg, session_cookie_name(cfg))
    _drop_cookie(response, cfg, _id_token_cookie_name(cfg))
    return response


@router.get(SIGNED_OUT_PATH)
def signed_out() -> Response:
    """Where the provider sends a browser back after ending its session."""
    return _page("You are signed out", "Your session has ended here and at the sign-in page.", link="Sign in again")


def _still_here(request: Request, email: str) -> bool | None:
    """Whether the room's directory still has this person: True or False from
    the directory, None when it could not say. A room with no directory
    wired has nobody to ask, and that is True."""
    clients = getattr(request.app.state, "clients", None)
    check = getattr(getattr(clients, "groups", None), "still_here", None)
    return True if check is None else check(email)


class SessionMiddleware(BaseHTTPMiddleware):
    """Turns away any request that has no valid session, except the sign-in
    pages themselves and the roots that carry their own authentication
    (`kobo_api.iap._is_exempt`: the health check, the MCP server and its
    OAuth pages, the Slack relay). Registered by `create_app` only when
    `sign_in` is configured, and BEFORE `IapMiddleware` so it runs inside it.

    Without a session an API call gets a 401 that names the sign-in page; a
    page load is sent there. With one:

    * a request that changes something must come from the room's own origin.
      The cookie is `SameSite=Lax`, which already keeps it off another
      site's form post; the origin check covers a sibling site under the
      same parent domain, which `SameSite` counts as the same site.
    * about once an hour per person the directory is asked whether they are
      still there. Gone ends the session at once; a directory that cannot
      answer changes nothing.
    * `request.state.iap_email` becomes the session's address. When an
      identity proxy in front named a different one, that is logged and the
      session's stands: the room's sign-in is the identity, the proxy is
      the outer gate.

    Same `BaseHTTPMiddleware` caveat as `IapMiddleware`: only `http` scopes
    pass through here, and no websocket routes exist today.
    """

    def __init__(self, app: ASGIApp, *, config: Config):
        super().__init__(app)
        self._config = config
        self._origin = _origin(config.sign_in.room_url)
        self._lock = threading.Lock()
        self._asked: dict[str, float] = {}
        self._mismatches: set[tuple[str, str]] = set()

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if _is_exempt(path) or _normalize(path) in _AUTH_PATHS:
            return await call_next(request)

        cfg = self._config
        person = session_person(cfg, request.cookies.get(session_cookie_name(cfg)))
        if person is None:
            return self._turn_away(request)
        email, name = person
        if request.method.upper() in _UNSAFE_METHODS and not self._same_origin(request):
            log.warning("sign-in: refused a %s to %s from another origin", request.method, path)
            return JSONResponse({"error": "this request did not come from the room"}, status_code=403)
        if await run_in_threadpool(self._gone, request, email):
            log.warning("sign-in: session ended, the directory no longer has %s", email)
            response = self._turn_away(request)
            _drop_cookie(response, cfg, session_cookie_name(cfg))
            return response

        proxied = getattr(request.state, "iap_email", None)
        if proxied and proxied.lower() != email and (proxied, email) not in self._mismatches:
            self._mismatches.add((proxied, email))
            log.warning("sign-in: the identity proxy named %s, the room's session is %s", proxied, email)
        request.state.iap_email = email
        request.state.person_name = name
        return await call_next(request)

    def _turn_away(self, request: Request) -> Response:
        path = _normalize(request.url.path)
        if request.method.upper() != "GET" or path == "/api" or path.startswith("/api/"):
            return JSONResponse({**UNAUTHORIZED_BODY, "sign_in": LOGIN_PATH}, status_code=401)
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"{LOGIN_PATH}?{urlencode({'next': target})}", status_code=302)

    def _same_origin(self, request: Request) -> bool:
        claimed = request.headers.get("origin") or request.headers.get("referer")
        # A browser names the origin on every request that changes something;
        # a caller that names none is not a page on another site.
        return claimed is None or _origin(claimed) == self._origin

    def _gone(self, request: Request, email: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._asked.get(email, 0.0) > now:
                return False
        answer = _still_here(request, email)
        with self._lock:
            if answer is False:
                self._asked.pop(email, None)
            else:
                self._asked[email] = now + (_STANDING_TTL_S if answer else _STANDING_RETRY_S)
        return answer is False


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}".lower()
