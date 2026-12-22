"""Authentication: who the room believes a caller is.

IAP assertion verification and the middleware's coverage (everything but
the exempt paths), the https-only guard on the OAuth surface, the room's own
OAuth 2.1 authorization server (PKCE, hosted-domain check, refresh-token
families and replay) and the MCP JWTs. Folded on 2026-10-29 from test_iap.py, test_mcp_oauth.py,
test_mcp_jwt.py, test_mcp_refresh_tokens.py, test_mcp_tools_read.py,
test_pr_broker.py, test_jira_broker.py, test_config.py and
test_api_admin_mcp.py.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from kobo_api.admin_store import audit_events
from kobo_api.clients import Clients
from kobo_api.config import Config, GroupChoice, MCPConfig
from kobo_api.iap import (
    ASSERTION_HEADER,
    EXEMPT_PREFIXES,
    FORWARDED_PROTO_HEADER,
    HTTPS_REQUIRED_BODY,
    IAP_ISSUER,
    UNAUTHORIZED_BODY,
    HttpsOnlyMiddleware,
    IapError,
    IapMiddleware,
    IapVerifier,
    _is_exempt,
)
from kobo_api.main import create_app
from kobo_api.mcp import audit, identity, oauth_as, rate_limit
from kobo_api.mcp import jwt as mcp_jwt
from kobo_api.mcp import refresh_tokens as rt
from kobo_api.mcp import server as mcp_server
from kobo_api.mcp.jwt import ACCESS_TTL_S, mint, verify
from kobo_api.mcp.refresh_tokens import consume, create_family
from kobo_api.mcp.server import _KoboTokenVerifier
from kobo_api.models import Base, MCPRefreshToken, MCPToolCallLog
from kobo_api.sign_in import OidcProvider, _safe_next
from tests.fakes import FakeAgent, FakeCloud, FakeGitHub, FakeGojira, FakeKubectl

# --- from test_iap.py ---


AUDIENCE = "test-audience"


KID = "test-key-1"


def _generate_jwk(kid: str = KID):
    """A fresh ES256 keypair plus its public half exported as a real JWK
    (kid included) — the shape IAP's own JWKS endpoint returns."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


def _sign(
    private_key,
    kid: str = KID,
    *,
    aud: str = AUDIENCE,
    iss: str = IAP_ISSUER,
    iat: int | None = None,
    exp: int | None = None,
    email: str | None = "person@example.com",
    extra_claims: dict | None = None,
) -> str:
    now = int(time.time())
    claims = {
        "aud": aud,
        "iss": iss,
        "iat": iat if iat is not None else now,
        "exp": exp if exp is not None else now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    if extra_claims:
        claims.update(extra_claims)
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def _counting_fetcher(*responses):
    """A jwks_fetcher stub that returns `responses[0]` on the first call,
    `responses[1]` on the second, ... and repeats the last response for any
    further call. `.calls` tracks the call count for the kid-rotation test."""

    def fetcher():
        fetcher.calls += 1
        idx = min(fetcher.calls - 1, len(responses) - 1)
        return responses[idx]

    fetcher.calls = 0
    return fetcher


def _forged_claims(email: str = "person@example.com") -> dict:
    """The same claim shape `_sign` produces, built by hand so it can be fed
    to `jwt.encode` under non-ES256 algs (which `_sign` doesn't support)."""
    now = int(time.time())
    return {
        "aud": AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
        "email": email,
    }


@pytest.fixture
def iap_config(config):
    return config.model_copy(update={"iap_audience": AUDIENCE})


def _client_with_fetcher(session_factory, iap_config, fetcher):
    app = create_app(session_factory, config=iap_config, iap_jwks_fetcher=fetcher)

    @app.get("/probe")
    def probe(request: Request) -> dict:
        return {"email": getattr(request.state, "iap_email", None)}

    return TestClient(app)


def _make_minimal_dist(tmp_path):
    """A minimal Vite-shaped `dist/` dir, same shape as test_static_ui.py's
    own `make_dist` helper."""
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>SPA-MARKER</html>")
    (assets_dir / "app.js").write_text("console.log('app');")
    return dist_dir


HTTP_PROTO = {FORWARDED_PROTO_HEADER: "http"}


HTTPS_PROTO = {FORWARDED_PROTO_HEADER: "https"}


def test_verify_valid_token_returns_claims():
    """Gate (authentication): Verify valid token returns claims."""
    private_key, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    token = _sign(private_key)

    claims = verifier.verify(token)

    assert claims["aud"] == AUDIENCE
    assert claims["iss"] == IAP_ISSUER
    assert claims["email"] == "person@example.com"


def test_verify_wrong_audience_raises_iap_error():
    """Gate (authentication): Verify wrong audience raises iap error."""
    private_key, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    token = _sign(private_key, aud="some-other-audience")

    with pytest.raises(IapError):
        verifier.verify(token)


def test_verify_wrong_issuer_raises_iap_error():
    """Gate (authentication): Verify wrong issuer raises iap error."""
    private_key, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    token = _sign(private_key, iss="https://not-cloud.google.com/iap")

    with pytest.raises(IapError):
        verifier.verify(token)


def test_verify_expired_token_raises_iap_error():
    """Gate (authentication): Verify expired token raises iap error."""
    private_key, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    now = int(time.time())
    token = _sign(private_key, iat=now - 7200, exp=now - 3600)

    with pytest.raises(IapError):
        verifier.verify(token)


def test_verify_error_message_never_contains_the_token():
    """Gate (authentication): Verify error message never contains the token."""
    private_key, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    token = _sign(private_key, aud="some-other-audience")

    with pytest.raises(IapError) as excinfo:
        verifier.verify(token)

    assert token not in str(excinfo.value)


def test_verify_kid_rotation_refetches_once_and_succeeds():
    """Gate (authentication): Verify kid rotation refetches once and succeeds.

    The fetcher returns an EMPTY key set on the first call (the cache's
    only view of the world so far) and the real key on the second — the
    kid-rotation path: verify() must still succeed, and the fetcher must
    have been called exactly twice (the initial cache-empty fetch, plus one
    unconditional refetch on the kid miss — no more, no less)."""
    private_key, jwk = _generate_jwk()
    fetcher = _counting_fetcher({"keys": []}, {"keys": [jwk]})
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=fetcher)
    token = _sign(private_key)

    claims = verifier.verify(token)

    assert claims["email"] == "person@example.com"
    assert fetcher.calls == 2


def test_verify_alg_none_token_raises_iap_error():
    """Gate (authentication): Verify alg none token raises iap error.

    An unsigned `alg: none` token — otherwise a valid-shaped payload
    carrying the real `kid` — must still be rejected. There is no
    signature at all here; accepting it would mean skipping verification
    entirely whenever the header merely claims `none`."""
    _, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    token = jwt.encode(
        _forged_claims(), key=None, algorithm="none", headers={"kid": KID}
    )

    with pytest.raises(IapError):
        verifier.verify(token)


def test_verify_hs256_substitution_raises_iap_error():
    """Gate (authentication): Verify hs256 substitution raises iap error.

    A token HMAC-signed with a plain shared secret (not IAP's ES256
    key), carrying the real `kid` in its header. Pinning
    `algorithms=["ES256"]` must reject this outright — the classic
    RS256-as-HS256 confusion attack, HS256 flavor."""
    _, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    token = jwt.encode(
        _forged_claims(),
        "a-plain-shared-secret-well-over-32-bytes-long",
        algorithm="HS256",
        headers={"kid": KID},
    )

    with pytest.raises(IapError):
        verifier.verify(token)


def test_verify_rs256_substitution_raises_iap_error():
    """Gate (authentication): Verify rs256 substitution raises iap error.

    A token signed with a freshly generated RSA key under RS256,
    carrying the real `kid`. A different asymmetric alg than the pinned
    ES256 — must still be rejected rather than verified against whatever
    alg the header names."""
    _, jwk = _generate_jwk()
    verifier = IapVerifier(AUDIENCE, jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(
        _forged_claims(), rsa_key, algorithm="RS256", headers={"kid": KID}
    )

    with pytest.raises(IapError):
        verifier.verify(token)


def test_disabled_iap_audience_allows_requests_without_header(client):
    # `client` (conftest.py) is built from the plain `config` fixture, whose
    # `iap_audience` defaults to "" — disabled. Every existing test suite
    # already proves every route works with no header in this state; this is
    # the one explicit test for it.
    """Gate (authentication): Disabled iap audience allows requests without header."""
    response = client.get("/api/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_enabled_no_header_401(session_factory, iap_config):
    """Gate (authentication): Enabled no header 401."""
    _, jwk = _generate_jwk()
    test_client = _client_with_fetcher(
        session_factory, iap_config, _counting_fetcher({"keys": [jwk]})
    )

    response = test_client.get("/api/agents")

    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED_BODY


def test_enabled_valid_token_200_and_iap_email_set(session_factory, iap_config):
    """Gate (authentication): Enabled valid token 200 and iap email set."""
    private_key, jwk = _generate_jwk()
    test_client = _client_with_fetcher(
        session_factory, iap_config, _counting_fetcher({"keys": [jwk]})
    )
    token = _sign(private_key, email="person@example.com")

    response = test_client.get("/probe", headers={ASSERTION_HEADER: token})

    assert response.status_code == 200
    assert response.json() == {"email": "person@example.com"}


def test_enabled_healthz_exempt_with_no_header(session_factory, iap_config):
    """Gate (authentication): Enabled healthz exempt with no header."""
    _, jwk = _generate_jwk()
    test_client = _client_with_fetcher(
        session_factory, iap_config, _counting_fetcher({"keys": [jwk]})
    )

    response = test_client.get("/api/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_enabled_ui_dist_paths_require_the_header_too(session_factory, iap_config, tmp_path):
    """Gate (authentication): Enabled ui dist paths require the header too.

    The coverage rule is EVERYTHING except EXEMPT_PATHS — explicitly
    including the built UI's static/SPA paths (Task 1's `mount_ui`), since
    the identity proxy sits in front of the whole app, not just `/api/*`.
    Both the SPA fallback route ("/") and a real static asset under
    "/assets" must 401 with no header and succeed with a valid one.
    """
    private_key, jwk = _generate_jwk()
    dist_dir = _make_minimal_dist(tmp_path)
    ui_config = iap_config.model_copy(update={"ui_dist": dist_dir})
    app = create_app(
        session_factory,
        config=ui_config,
        iap_jwks_fetcher=_counting_fetcher({"keys": [jwk]}),
    )
    test_client = TestClient(app)

    root_no_header = test_client.get("/")
    assets_no_header = test_client.get("/assets/app.js")

    assert root_no_header.status_code == 401
    assert root_no_header.json() == UNAUTHORIZED_BODY
    assert assets_no_header.status_code == 401
    assert assets_no_header.json() == UNAUTHORIZED_BODY

    token = _sign(private_key)
    root_with_header = test_client.get("/", headers={ASSERTION_HEADER: token})
    assets_with_header = test_client.get(
        "/assets/app.js", headers={ASSERTION_HEADER: token}
    )

    assert root_with_header.status_code == 200
    assert root_with_header.text == "<html>SPA-MARKER</html>"
    assert assets_with_header.status_code == 200


def test_is_exempt_covers_the_mcp_roots_and_healthz_but_not_lookalikes():
    """Gate (authentication): Is exempt covers the mcp roots and healthz but not lookalikes."""
    assert EXEMPT_PREFIXES == ("/mcp", "/oauth", "/.well-known", "/slack/relay", "/slack/oauth")
    # exact healthz (unchanged behavior)
    assert _is_exempt("/api/healthz") is True
    # the MCP roots, exact and as prefixes
    for exempt in (
        "/mcp",
        "/mcp/",
        "/oauth",
        "/oauth/authorize",
        "/oauth/token",
        "/oauth/google/callback",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
    ):
        assert _is_exempt(exempt) is True, exempt
    # lookalikes on a non-segment boundary must NOT be exempt
    for guarded in (
        "/mcpevil",
        "/oauthx",
        "/oauth-something",
        "/.well-knownx",
        "/api/agents",
        "/api/agents/x/teach",
        "/",
    ):
        assert _is_exempt(guarded) is False, guarded


def test_enabled_mcp_lookalike_roots_still_401(session_factory, iap_config):
    """Gate (authentication): Enabled mcp lookalike roots still 401.

    The boundary discipline end to end: a path that merely starts with an
    exempt root's characters but not on a segment boundary is still IAP-gated."""
    _, jwk = _generate_jwk()
    test_client = _client_with_fetcher(
        session_factory, iap_config, _counting_fetcher({"keys": [jwk]})
    )

    for lookalike in ("/oauthx", "/mcpevil", "/.well-knownx"):
        resp = test_client.get(lookalike)
        assert resp.status_code == 401, f"{lookalike} should be IAP-gated"
        assert resp.json() == UNAUTHORIZED_BODY


def test_is_exempt_normalizes_before_matching_so_traversal_cannot_forge_exemption():
    """Gate (authentication): Is exempt normalizes before matching so traversal cannot forge exemption.

    Defense in depth (IAP-exemption review): a percent-decoded traversal
    reaches the middleware as a literal, un-collapsed dotted path. It must be
    canonicalized before the prefix compare, so it cannot borrow an exempt
    root's prefix to slip an /api target past IAP."""
    # decoded %2f traversals that START with an exempt root but RESOLVE to /api
    for forged in (
        "/mcp/../../api/agents",
        "/mcp/../api/agents",
        "/oauth/../api/agents",
        "/.well-known/../api/agents",
        "//mcp/../api/agents",       # leading double-slash collapsed first
    ):
        assert _is_exempt(forged) is False, forged
    # and the reverse: a dotted path that RESOLVES into an exempt root is
    # exempt (it genuinely targets the real endpoint)
    assert _is_exempt("/api/agents/../../oauth/authorize") is True
    # trailing slash still exempt after normpath strips it
    assert _is_exempt("/mcp/") is True
    assert _is_exempt("/oauth/") is True


def test_plain_http_post_on_the_oauth_surface_is_400_never_redirected(
    session_factory, iap_config
):
    """Gate (authentication): Plain http post on the oauth surface is 400 never redirected.

    (b) A token POST's credentials must never transit plain http, and a
    redirect would invite the client to resubmit them -- so it is refused
    outright, not redirected."""
    _, jwk = _generate_jwk()
    test_client = _client_with_fetcher(
        session_factory, iap_config, _counting_fetcher({"keys": [jwk]})
    )

    for method, path in (
        ("post", "/oauth/token"),
        ("post", "/oauth/register"),
        ("post", "/mcp/"),
        ("put", "/oauth/token"),
        ("delete", "/mcp/"),
        ("patch", "/oauth/token"),
    ):
        resp = getattr(test_client, method)(
            path, headers=HTTP_PROTO, follow_redirects=False
        )
        assert resp.status_code == 400, f"{method} {path}"
        assert resp.json() == HTTPS_REQUIRED_BODY, f"{method} {path}"
        assert "location" not in resp.headers, f"{method} {path}"


def test_duplicate_forwarded_proto_lines_cannot_smuggle_past_an_http_hop(
    session_factory, iap_config
):
    """Gate (authentication): Duplicate forwarded proto lines cannot smuggle past an http hop.

    Fail CLOSED against header splitting: `Headers.get` only sees the
    FIRST line a name occurs on, so a `https` line followed by a SECOND,
    separate `http` line would report clean under a `.get`-based check even
    though a real hop said http. The guard must fire on this, not pass it
    through."""
    _, jwk = _generate_jwk()
    test_client = _client_with_fetcher(
        session_factory, iap_config, _counting_fetcher({"keys": [jwk]})
    )

    headers = httpx.Headers(
        [
            (FORWARDED_PROTO_HEADER, "https"),
            (FORWARDED_PROTO_HEADER, "http"),
        ]
    )
    resp = test_client.get(
        "/oauth/authorize", headers=headers, follow_redirects=False
    )

    assert resp.status_code == 308
    assert resp.headers["location"] == "https://testserver/oauth/authorize"


def test_https_guard_is_installed_outside_the_iap_gate(session_factory, iap_config):
    """Gate (authentication): Https guard is installed outside the iap gate.

    The ordering create_app relies on, pinned structurally because it is
    NOT observable in behavior: every root the guard covers is a root the IAP
    gate exempts, so both orders happen to answer a plain-http /oauth request
    the same way today. `add_middleware` inserts at index 0, so index 0 is the
    OUTERMOST layer and runs first -- the https guard must be there, ahead of
    IapMiddleware, so a plain-http request is refused before any credential
    in it is read and regardless of how the IAP gate's exemption list later
    changes."""
    app = create_app(session_factory, config=iap_config)
    classes = [m.cls for m in app.user_middleware]

    assert classes.index(HttpsOnlyMiddleware) == 0
    assert classes.index(HttpsOnlyMiddleware) < classes.index(IapMiddleware)


def test_discovery_document_urls_are_https_independent_of_the_request_scheme():
    """Gate (authentication): Discovery document urls are https independent of the request scheme.

    (f) The brief's inspection point. FINDING: the discovery documents do
    NOT derive their URLs from the request at all -- `oauth_as._issuer` /
    `_endpoint` build every URL from the configured `mcp.issuer_base_url`
    (required non-empty the moment MCP is enabled, by
    `Config._mcp_requires_an_issuer_base_url_when_enabled`). So there is
    nothing to force to https; this test PINS that staticness, so a future
    refactor to `request.base_url` (the scheme-derived shape, which survives
    today only in `_google_redirect_uri`'s unreachable flag-off fallback)
    cannot silently start publishing http:// endpoint URLs.

    Harness mirrors test_mcp_oauth.py: just the AS router and a config, no
    guard middleware -- so the XFP=http request actually REACHES the routes
    rather than being 308'd, which is the only way to observe what the
    documents would say.
    """
    from kobo_api.config import Config, MCPConfig
    from kobo_api.mcp import oauth_as

    app = FastAPI()
    app.include_router(oauth_as.router)
    app.state.config = Config(
        mcp=MCPConfig(
            allow_without_iap=True, oauth_client_id="mcp-test-client",
            workspace_domain="example.com",
            issuer_base_url="https://kobo.example.org",
        )
    )
    test_client = TestClient(app, follow_redirects=False)

    as_doc = test_client.get(
        "/.well-known/oauth-authorization-server", headers=HTTP_PROTO
    )
    pr_doc = test_client.get(
        "/.well-known/oauth-protected-resource", headers=HTTP_PROTO
    )

    assert as_doc.status_code == 200
    assert pr_doc.status_code == 200
    for url in (
        as_doc.json()["issuer"],
        as_doc.json()["authorization_endpoint"],
        as_doc.json()["token_endpoint"],
        as_doc.json()["registration_endpoint"],
        pr_doc.json()["resource"],
        pr_doc.json()["authorization_servers"][0],
    ):
        assert url.startswith("https://kobo.example.org"), url

    # byte-identical with the header absent and with it claiming https:
    # proof the documents never consult the request's scheme
    assert (
        test_client.get("/.well-known/oauth-authorization-server").json()
        == test_client.get(
            "/.well-known/oauth-authorization-server", headers=HTTPS_PROTO
        ).json()
        == as_doc.json()
    )


# --- from test_mcp_oauth.py ---


CLIENT_ID = "mcp-test-client"


WORKSPACE_DOMAIN = "example.com"


EMAIL = "person@example.com"


# fix round 1: mcp.issuer_base_url is now required the moment
# mcp.oauth_client_id is set (Config._mcp_requires_an_issuer_base_url_when_
# enabled), so the default `config` fixture below must set it too, same as
# it already sets workspace_domain. test_well_known_uses_configured_issuer_
# base_url_when_set below still separately exercises a different value to
# pin the "well-known docs use the configured issuer" behavior; this one
# just needs to be non-empty.
ISSUER_BASE_URL = "https://kobo-test.example.org"


CLAUDE_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


class FakeGoogleIdentity:
    """Test double for `oauth_as.GoogleIdentity`. `exchange_and_verify`
    returns canned claims keyed by the `code` presented, or raises
    `raise_on_exchange` if set -- never touches the network. `auth_url`
    just records its args (so a test can recover the minted `state_jwt`
    without parsing a fake URL) and returns a deterministic placeholder.
    """

    def __init__(self):
        self.claims_by_code: dict[str, dict] = {}
        self.auth_url_calls: list[dict] = []
        self.exchange_calls: list[dict] = []
        self.raise_on_exchange: Exception | None = None

    def set_claims(self, code: str, claims: dict) -> None:
        self.claims_by_code[code] = claims

    def auth_url(self, *, state_jwt: str, redirect_uri: str) -> str:
        self.auth_url_calls.append({"state_jwt": state_jwt, "redirect_uri": redirect_uri})
        return f"https://idp.example.com/auth?state={state_jwt}"

    def exchange_and_verify(self, *, code: str, redirect_uri: str) -> dict:
        self.exchange_calls.append({"code": code, "redirect_uri": redirect_uri})
        if self.raise_on_exchange is not None:
            raise self.raise_on_exchange
        return self.claims_by_code[code]


@pytest.fixture
def session_factory__mcp_oauth(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__mcp_oauth():
    return Config(
        mcp=MCPConfig(
            allow_without_iap=True, oauth_client_id=CLIENT_ID,
            workspace_domain=WORKSPACE_DOMAIN,
            issuer_base_url=ISSUER_BASE_URL,
        )
    )


@pytest.fixture
def fake_google():
    return FakeGoogleIdentity()


def _make_app(*, config__mcp_oauth, session_factory__mcp_oauth, google=None):
    app = FastAPI()
    app.state.config = config__mcp_oauth
    app.state.session_factory = session_factory__mcp_oauth
    if google is not None:
        app.state.mcp_google = google
    app.include_router(oauth_as.router)
    return app


@pytest.fixture
def app(config__mcp_oauth, session_factory__mcp_oauth, fake_google):
    return _make_app(config__mcp_oauth=config__mcp_oauth, session_factory__mcp_oauth=session_factory__mcp_oauth, google=fake_google)


@pytest.fixture
def client__mcp_oauth(app):
    return TestClient(app, follow_redirects=False)


def _pkce_pair() -> tuple[str, str]:
    verifier = "a-fixed-test-code-verifier-that-is-long-enough-0123456789"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def _authorize(
    client__mcp_oauth,
    *,
    challenge: str,
    redirect_uri: str = CLAUDE_REDIRECT_URI,
    client_id: str = CLIENT_ID,
    state: str = "client-state-1",
    code_challenge_method: str = "S256",
    response_type: str = "code",
):
    params = {
        "response_type": response_type,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": code_challenge_method,
        "state": state,
    }
    return client__mcp_oauth.get("/oauth/authorize", params=params)


def _code_from_redirect(location: str) -> str:
    return parse_qs(urlparse(location).query)["code"][0]


def _full_grant(client__mcp_oauth, fake_google, *, code: str = "google-code") -> tuple[str, str, str]:
    """Runs authorize -> callback -> token to a successful end, returning
    (access_token, refresh_token, verifier). `verifier` is handed back so
    callers that don't need it can ignore it."""
    verifier, challenge = _pkce_pair()
    authorize_resp = _authorize(client__mcp_oauth, challenge=challenge)
    assert authorize_resp.status_code == 302
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]

    fake_google.set_claims(code, {"email": EMAIL, "hd": WORKSPACE_DOMAIN, "email_verified": True})
    callback_resp = client__mcp_oauth.get(
        "/oauth/google/callback", params={"code": code, "state": state_jwt}
    )
    assert callback_resp.status_code == 302
    code_jwt = _code_from_redirect(callback_resp.headers["location"])

    token_resp = client__mcp_oauth.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code_jwt,
            "code_verifier": verifier,
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "client_id": CLIENT_ID,
        },
    )
    assert token_resp.status_code == 200
    body = token_resp.json()
    return body["access_token"], body["refresh_token"], verifier


def _code_grant(client__mcp_oauth, fake_google, *, code: str = "google-code"):
    """authorize -> callback, returning (code_jwt, verifier) without exchanging."""
    verifier, challenge = _pkce_pair()
    assert _authorize(client__mcp_oauth, challenge=challenge).status_code == 302
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims(code, {"email": EMAIL, "hd": WORKSPACE_DOMAIN, "email_verified": True})
    callback = client__mcp_oauth.get("/oauth/google/callback", params={"code": code, "state": state_jwt})
    assert callback.status_code == 302
    return _code_from_redirect(callback.headers["location"]), verifier


def _exchange(client__mcp_oauth, code_jwt, verifier):
    return client__mcp_oauth.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code_jwt,
            "code_verifier": verifier,
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "client_id": CLIENT_ID,
        },
    )


def test_happy_path_end_to_end_issues_a_verifiable_access_token(client__mcp_oauth, fake_google):
    """Gate (authentication): Happy path end to end issues a verifiable access token."""
    access_token, refresh_token, _ = _full_grant(client__mcp_oauth, fake_google, code="google-code-1")

    claims = verify(access_token, "access_token", CLIENT_ID)

    assert claims["sub"] == EMAIL
    assert claims["scope"] == "mcp"
    # A refresh token was minted too, carrying the family plumbing.
    refresh_claims = verify(refresh_token, "refresh_token", CLIENT_ID)
    assert refresh_claims["sub"] == EMAIL
    assert "rtid" in refresh_claims
    assert "family_id" in refresh_claims


def test_missing_pkce_400(client__mcp_oauth):
    """Gate (authentication): Missing pkce 400."""
    resp = client__mcp_oauth.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "state": "s1",
        },
    )

    assert resp.status_code == 400


def test_plain_pkce_method_rejected(client__mcp_oauth):
    """Gate (authentication): Plain pkce method rejected."""
    _, challenge = _pkce_pair()

    resp = _authorize(client__mcp_oauth, challenge=challenge, code_challenge_method="plain")

    assert resp.status_code == 400


def test_hd_mismatch_in_callback_claims_403_even_with_a_valid_email(client__mcp_oauth, fake_google):
    """Gate (authentication): Hd mismatch in callback claims 403 even with a valid email."""
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims("google-code-3", {"email": EMAIL, "hd": "not-" + WORKSPACE_DOMAIN, "email_verified": True})

    resp = client__mcp_oauth.get(
        "/oauth/google/callback", params={"code": "google-code-3", "state": state_jwt}
    )

    assert resp.status_code == 403


def test_hd_absent_in_callback_claims_403(client__mcp_oauth, fake_google):
    """Gate (authentication): Hd absent in callback claims 403."""
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims("google-code-4", {"email": EMAIL, "email_verified": True})  # no hd at all

    resp = client__mcp_oauth.get(
        "/oauth/google/callback", params={"code": "google-code-4", "state": state_jwt}
    )

    assert resp.status_code == 403


def test_tampered_state_400(client__mcp_oauth, fake_google):
    """Gate (authentication): Tampered state 400."""
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    # Flip a character in the PAYLOAD segment, not the token's last
    # character overall: HS256's 32-byte digest leaves the final base64url
    # symbol's low 2 bits unused (32 % 3 == 2 leftover bytes), so a flip
    # confined to the signature's own last char can occasionally decode to
    # the identical signature bytes and verify anyway (test_mcp_jwt.py's
    # own test_tampered_payload_rejected documents the same reasoning).
    # Tampering the payload always changes the signed content instead.
    header, payload, signature = state_jwt.split(".")
    tampered_char = "A" if payload[-1] != "A" else "B"
    tampered_payload = payload[:-1] + tampered_char
    tampered = f"{header}.{tampered_payload}.{signature}"

    resp = client__mcp_oauth.get("/oauth/google/callback", params={"code": "whatever", "state": tampered})

    assert resp.status_code == 400
    # Tampered state must be rejected before ever calling out to Google.
    assert fake_google.exchange_calls == []


def test_pkce_verifier_mismatch_400(client__mcp_oauth, fake_google):
    """Gate (authentication): Pkce verifier mismatch 400."""
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims("google-code-5", {"email": EMAIL, "hd": WORKSPACE_DOMAIN, "email_verified": True})
    callback_resp = client__mcp_oauth.get(
        "/oauth/google/callback", params={"code": "google-code-5", "state": state_jwt}
    )
    code_jwt = _code_from_redirect(callback_resp.headers["location"])

    resp = client__mcp_oauth.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code_jwt,
            "code_verifier": "the-wrong-verifier-entirely",
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "client_id": CLIENT_ID,
        },
    )

    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_grant"}


def test_an_unverified_email_in_callback_claims_403(client__mcp_oauth, fake_google):
    """Gate (authentication): an address Google has not verified is refused at
    sign-in even in the right domain; the email is the identity every gate reads."""
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims("google-code-20", {"email": EMAIL, "hd": WORKSPACE_DOMAIN, "email_verified": False})

    resp = client__mcp_oauth.get("/oauth/google/callback", params={"code": "google-code-20", "state": state_jwt})

    assert resp.status_code == 403


class _Directory:
    """Stands where the room's directory resolver stands: `answer` is what it
    says about everyone (True here, False gone, None could not say)."""

    def __init__(self, answer: bool | None = True):
        self.answer = answer

    def still_here(self, email: str) -> bool | None:
        return self.answer


def test_a_refresh_asks_the_directory_whether_the_person_is_still_there(
    app, client__mcp_oauth, fake_google, session_factory__mcp_oauth
):
    """Gate (authentication): Google is asked once, at sign-in, so each refresh
    asks the directory. A person it no longer has is refused and their family
    is ended for good; a directory that cannot answer refuses for now and
    leaves the token usable; a person who is gone cannot sign in again."""
    from types import SimpleNamespace

    directory = _Directory()
    app.state.clients = SimpleNamespace(groups=directory)
    _, refresh_token, _ = _full_grant(client__mcp_oauth, fake_google, code="google-code-21")

    def refresh(token: str):
        return client__mcp_oauth.post(
            "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": CLIENT_ID}
        )

    directory.answer = None
    assert refresh(refresh_token).status_code == 503
    directory.answer = True
    newer = refresh(refresh_token)
    assert newer.status_code == 200

    directory.answer = False
    gone = refresh(newer.json()["refresh_token"])
    assert (gone.status_code, gone.json()) == (400, {"error": "invalid_grant"})
    directory.answer = True
    assert refresh(newer.json()["refresh_token"]).status_code == 400
    family_id = verify(refresh_token, "refresh_token", CLIENT_ID)["family_id"]
    with session_factory__mcp_oauth() as session:
        reasons = {row.revoked_reason for row in session.query(MCPRefreshToken).filter_by(family_id=family_id)}
    assert rt.LEFT_REASON in reasons and None not in reasons

    directory.answer = False
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims("google-code-22", {"email": EMAIL, "hd": WORKSPACE_DOMAIN, "email_verified": True})
    again = client__mcp_oauth.get("/oauth/google/callback", params={"code": "google-code-22", "state": state_jwt})
    assert again.status_code == 403


@pytest.mark.parametrize(
    ("reply", "here"),
    [
        (httpx.Response(200, json={"id": "00u1", "status": "ACTIVE"}), True),
        (httpx.Response(200, json={"id": "00u1", "status": "PASSWORD_EXPIRED"}), True),
        (httpx.Response(200, json={"id": "00u1", "status": "DEPROVISIONED"}), False),
        (httpx.Response(200, json={"id": "00u1", "status": "SUSPENDED"}), False),
        (httpx.Response(404, json={"errorCode": "E0000007"}), False),
        (httpx.Response(500, text="oops"), None),
        (httpx.Response(200, json={"id": "00u1"}), None),
    ],
    ids=["active", "password-expired", "deactivated", "suspended", "unknown", "directory-down", "no-status"],
)
def test_the_directory_says_whether_a_person_may_still_sign_in(reply, here):
    """Gate (authentication): the directory's answer about one person. Gone is
    an answer (deactivated, suspended, not known); a failure is not, and is
    never read as either."""
    from kobo_api.groups import OktaGroupResolver

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply

    resolver = OktaGroupResolver(
        "directory.example.com", "fake-token", {}, client=httpx.Client(transport=httpx.MockTransport(handler))
    )

    assert resolver.still_here("Person+tag@Example.com") is here
    assert seen[0].url.raw_path == b"/api/v1/users/person%2Btag%40example.com"


def test_redirect_uri_mismatch_at_token_endpoint_400(client__mcp_oauth, fake_google):
    """Gate (authentication): Redirect uri mismatch at token endpoint 400."""
    _, challenge = _pkce_pair()
    _authorize(client__mcp_oauth, challenge=challenge)
    state_jwt = fake_google.auth_url_calls[-1]["state_jwt"]
    fake_google.set_claims("google-code-8", {"email": EMAIL, "hd": WORKSPACE_DOMAIN, "email_verified": True})
    callback_resp = client__mcp_oauth.get(
        "/oauth/google/callback", params={"code": "google-code-8", "state": state_jwt}
    )
    code_jwt = _code_from_redirect(callback_resp.headers["location"])

    resp = client__mcp_oauth.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code_jwt,
            "code_verifier": "irrelevant",
            "redirect_uri": "http://localhost:1/somewhere-else",
            "client_id": CLIENT_ID,
        },
    )

    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_grant"}


def test_refresh_replay_returns_400_and_revokes_the_family(client__mcp_oauth, fake_google, session_factory__mcp_oauth):
    """Gate (authentication): Refresh replay returns 400 and revokes the family."""
    _, refresh_token, _ = _full_grant(client__mcp_oauth, fake_google, code="google-code-11")
    first = client__mcp_oauth.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID},
    )
    assert first.status_code == 200

    replay = client__mcp_oauth.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID},
    )

    assert replay.status_code == 400
    assert replay.json() == {"error": "invalid_grant"}

    claims = verify(refresh_token, "refresh_token", CLIENT_ID)
    session = session_factory__mcp_oauth()
    try:
        rows = session.query(MCPRefreshToken).filter_by(family_id=claims["family_id"]).all()
        assert len(rows) >= 2
        assert all(row.revoked_at is not None for row in rows)
    finally:
        session.close()


def test_a_code_exchanged_twice_fails_and_kills_the_first_grants_family(client__mcp_oauth, fake_google):
    """Gate (authentication): A code exchanged twice fails and kills the first grants family."""
    code_jwt, verifier = _code_grant(client__mcp_oauth, fake_google)
    first = _exchange(client__mcp_oauth, code_jwt, verifier)
    assert first.status_code == 200
    refresh_token = first.json()["refresh_token"]

    second = _exchange(client__mcp_oauth, code_jwt, verifier)
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_grant"

    # The first exchange's tokens are gone too: a refresh on them fails.
    refreshed = client__mcp_oauth.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID},
    )
    assert refreshed.status_code == 400
    assert refreshed.json()["error"] == "invalid_grant"


def test_authorization_server_metadata_carries_the_right_endpoints(client__mcp_oauth):
    """Gate (authentication): Authorization server metadata carries the right endpoints."""
    resp = client__mcp_oauth.get("/.well-known/oauth-authorization-server")

    assert resp.status_code == 200
    body = resp.json()
    assert body["authorization_endpoint"].endswith("/oauth/authorize")
    assert body["token_endpoint"].endswith("/oauth/token")
    assert body["registration_endpoint"].endswith("/oauth/register")
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert "authorization_code" in body["grant_types_supported"]
    assert "refresh_token" in body["grant_types_supported"]


# --- from test_mcp_jwt.py ---


AUD = "test-client"


SUB = "person@example.com"


TYPES = ["state", "authorization_code", "access_token", "refresh_token"]


@pytest.fixture(autouse=True)
def _clean_key_state(monkeypatch):
    """Every test starts with no signing env var set and no cached
    ephemeral key -- the module-level `_ephemeral_key` cache would
    otherwise leak the "already warned" state (and the key itself) from
    one test into the next."""
    monkeypatch.delenv("KOBO_MCP_JWT_KEY", raising=False)
    monkeypatch.setattr(mcp_jwt, "_ephemeral_key", None)


def _key() -> bytes:
    return b"0" * 32


@pytest.mark.parametrize("typ", TYPES)
def test_round_trip_each_typ(typ):
    """Gate (authentication): Round trip each typ."""
    token = mcp_jwt.mint(typ, SUB, AUD, 60, key=_key())

    claims = mcp_jwt.verify(token, typ, AUD, key=_key())

    assert claims["typ"] == typ
    assert claims["sub"] == SUB
    assert claims["aud"] == AUD
    assert "iat" in claims
    assert "exp" in claims
    assert "jti" in claims


@pytest.mark.parametrize(
    "reserved,value",
    [
        ("iat", 0),
        ("exp", 9999999999),
        ("jti", "smuggled-jti"),
    ],
)
def test_mint_rejects_reserved_extra_claims(reserved, value):
    """Gate (authentication): Mint rejects reserved extra claims."""
    with pytest.raises(mcp_jwt.TokenError):
        mcp_jwt.mint(
            "access_token", SUB, AUD, 60, key=_key(), **{reserved: value}
        )


def test_wrong_aud_rejected():
    """Gate (authentication): Wrong aud rejected."""
    token = mcp_jwt.mint("access_token", SUB, "aud-a", 60, key=_key())

    with pytest.raises(mcp_jwt.TokenError):
        mcp_jwt.verify(token, "access_token", "aud-b", key=_key())


def test_tampered_payload_rejected():
    """Gate (authentication): Tampered payload rejected."""
    token = mcp_jwt.mint("access_token", SUB, AUD, 60, key=_key())
    header, payload, signature = token.split(".")
    # Flip a character in the payload segment -- signature no longer covers
    # what's decoded, so this must fail as a bad signature, not silently
    # decode into a different (but validly-signed) set of claims.
    tampered_char = "A" if payload[-1] != "A" else "B"
    tampered_payload = payload[:-1] + tampered_char
    tampered_token = f"{header}.{tampered_payload}.{signature}"

    with pytest.raises(mcp_jwt.TokenError):
        mcp_jwt.verify(tampered_token, "access_token", AUD, key=_key())


def test_none_algorithm_rejected():
    """Gate (authentication): None algorithm rejected.

    A well-shaped but unsigned `alg: none` token must never verify --
    accepting it would mean HS256 wasn't actually pinned on decode."""
    now_claims = {"typ": "access_token", "sub": SUB, "aud": AUD, "jti": "x"}
    token = pyjwt.encode(now_claims, key=None, algorithm="none")

    with pytest.raises(mcp_jwt.TokenError):
        mcp_jwt.verify(token, "access_token", AUD, key=_key())


def test_signing_key_too_short_raises_token_error(monkeypatch):
    """Gate (authentication): Signing key too short raises token error."""
    monkeypatch.setenv(
        "KOBO_MCP_JWT_KEY", base64.b64encode(b"a" * 8).decode()
    )

    with pytest.raises(mcp_jwt.TokenError):
        mcp_jwt.signing_key()


# --- from test_mcp_refresh_tokens.py ---


EMAIL = "person@example.com"


OTHER_EMAIL = "someone-else@example.com"


@pytest.fixture
def session_factory__mcp_refresh_tokens(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory__mcp_refresh_tokens):
    s = session_factory__mcp_refresh_tokens()
    yield s
    s.close()


def _row(session, jti):
    return session.get(MCPRefreshToken, jti)


def test_consume_replay_revokes_every_row_in_the_family(session):
    """Gate (authentication): Consume replay revokes every row in the family."""
    create_family(session, jti="jti-0", email=EMAIL)
    session.commit()
    new_jti = consume(session, jti="jti-0", email=EMAIL)
    session.commit()

    consume(session, jti="jti-0", email=EMAIL)
    session.commit()

    old_row = _row(session, "jti-0")
    new_row = _row(session, new_jti)
    assert old_row.revoked_at is not None
    assert old_row.revoked_reason == "replay_detected"
    assert new_row.revoked_at is not None
    assert new_row.revoked_reason == "replay_detected"


def test_a_lost_update_race_revokes_the_family_as_replay(session_factory__mcp_refresh_tokens, monkeypatch):
    """Gate (authentication): A lost update race revokes the family as replay.

    The rowcount-guarded UPDATE exists for exactly this: a caller whose
    own pre-read looked rotatable, but who loses the race to another
    caller that rotates the same jti first. Two Session objects share one
    file-backed sqlite engine (via `session_factory`) so each can hold its
    own view of the same row.

    Session B takes its pre-read before A ever touches the row, then A
    runs a full rotation (rotate + insert child + commit). B then calls
    `consume()` for the same jti. To deterministically land B in the
    FALLBACK branch (rowcount 0 after a clean-looking pre-check) rather
    than the pre-check branch, B's own `session.get` is monkeypatched to
    keep handing back its stale pre-read for this jti, no matter how many
    times `consume()` calls it internally.

    Note: the brief's preferred approach was relying on SQLAlchemy's
    identity map alone (seed it with a pre-read, let `consume()`'s own
    `session.get()` hit the cache). That was tried first and found to be
    genuinely flaky here: across repeated runs of the identical test body,
    B's internal `session.get()` sometimes returned the stale cached row
    (landing in the fallback, as intended) and sometimes returned a fresh
    row reflecting A's committed rotation (landing in the pre-check
    instead) -- apparently timing-dependent on how the shared engine's
    connection pool hands out and reclaims connections between the two
    sessions. A test that only sometimes exercises the branch it exists to
    prove is worse than not having it, so this uses the explicitly
    sanctioned fallback: monkeypatching the lookup seam directly.
    """
    session_a = session_factory__mcp_refresh_tokens()
    session_b = session_factory__mcp_refresh_tokens()
    try:
        create_family(session_a, jti="jti-0", email=EMAIL)
        session_a.commit()

        # B's clean-looking pre-read, taken before A rotates anything.
        # Detached so it can't be silently refreshed by anything B's
        # session does later.
        stale_row = session_b.get(MCPRefreshToken, "jti-0")
        session_b.expunge(stale_row)

        # A completes a full rotation and commits it to disk.
        new_jti = consume(session_a, jti="jti-0", email=EMAIL)
        session_a.commit()
        assert new_jti is not None

        # Pin B's session.get for this jti to always return the stale,
        # pre-rotation snapshot -- deterministically reproducing "B's
        # pre-check saw an unrotated row" regardless of identity-map or
        # connection-pool timing. Every other call (there are none here)
        # falls through to the real session.get.
        real_get = session_b.get

        def _stale_get(model, pk):
            if model is MCPRefreshToken and pk == "jti-0":
                return stale_row
            return real_get(model, pk)

        monkeypatch.setattr(session_b, "get", _stale_get)

        # B now runs consume() for the same jti. Its internal session.get
        # returns the pinned stale row, so B sails past the "already
        # rotated" pre-check and reaches the guarded UPDATE, which runs
        # for real against the database and matches zero rows (A already
        # rotated jti-0 on disk) -- the fallback branch, not the
        # pre-check, is what fires here.
        result = consume(session_b, jti="jti-0", email=EMAIL)
        session_b.commit()

        assert result is None

        session_a.expire_all()
        original_row = session_a.get(MCPRefreshToken, "jti-0")
        child_row = session_a.get(MCPRefreshToken, new_jti)
        assert original_row.revoked_at is not None
        assert original_row.revoked_reason == "replay_detected"
        assert child_row.revoked_at is not None
        assert child_row.revoked_reason == "replay_detected"
    finally:
        session_a.close()
        session_b.close()


def test_consume_email_mismatch_returns_none(session):
    """Gate (authentication): Consume email mismatch returns none."""
    create_family(session, jti="jti-0", email=EMAIL)
    session.commit()

    result = consume(session, jti="jti-0", email=OTHER_EMAIL)

    assert result is None


def test_a_family_older_than_the_bound_is_revoked_on_its_next_refresh(session_factory__mcp_refresh_tokens):
    """Gate (authentication): A family older than the bound is revoked on its next refresh."""
    from datetime import timedelta

    from kobo_api.mcp import refresh_tokens as rt
    from kobo_api.models import MCPRefreshToken

    with session_factory__mcp_refresh_tokens() as session:
        family_id = rt.create_family(session, jti="old-jti", email="p@example.com")
        session.commit()
        row = session.get(MCPRefreshToken, "old-jti")
        row.issued_at = row.issued_at - rt.FAMILY_MAX_AGE - timedelta(days=1)
        session.commit()

    with session_factory__mcp_refresh_tokens() as session:
        assert rt.consume(session, jti="old-jti", email="p@example.com") is None
        session.commit()
        row = session.get(MCPRefreshToken, "old-jti")
        assert row.revoked_at is not None
        assert row.revoked_reason == rt.EXPIRED_REASON
        assert row.family_id == family_id


# --- from test_mcp_tools_read.py ---


GROUP_A = "growth"


GROUP_B = "design-team"


ADMIN_GROUP = "infra-engineering"


AUDIENCE__mcp_tools_read = "test-iap-audience"


CLIENT_ID__mcp_tools_read = "test-mcp-client"


WORKSPACE_DOMAIN = "example.com"


ISSUER_BASE_URL__mcp_tools_read = "https://kobo.example.org"


OWNER_A_EMAIL = "owner-a@example.com"


OWNER_B_EMAIL = "owner-b@example.com"


MEMBER_A_EMAIL = "member-a@example.com"


OPERATOR_EMAIL = "ops@example.com"


ADMIN_MEMBER_EMAIL = "admin-member@example.com"


class FakeGroupResolver:
    """The plainest possible `GroupResolver` stand-in, borrowed from
    `tests/test_mcp_authz.py`: a bare object exposing `groups_for(email)
    -> list[str] | None`, mapping-driven, or always-`None` ("the
    directory is down") when `down=True`."""

    def __init__(self, mapping: dict[str, list[str]] | None = None, *, down: bool = False):
        self._mapping = dict(mapping) if mapping else {}
        self._down = down

    def groups_for(self, email: str) -> list[str] | None:
        if self._down:
            return None
        return self._mapping.get(email.lower(), [])


def _resolver():
    return FakeGroupResolver(
        {
            MEMBER_A_EMAIL: [GROUP_A],
            OWNER_A_EMAIL: [GROUP_A],
            OWNER_B_EMAIL: [GROUP_B],
            ADMIN_MEMBER_EMAIL: [ADMIN_GROUP],
        }
    )


@pytest.fixture(autouse=True)
def _reset_rate_limit_and_audit():
    """Every test starts with a clean sliding window and an unconfigured
    audit layer -- same discipline `test_mcp_audit.py` holds, needed here
    too since `build_mcp_server` calls `audit.configure` for real."""
    rate_limit.reset()
    audit.configure(None)
    yield
    rate_limit.reset()
    audit.configure(None)


@pytest.fixture
def session_factory__mcp_tools_read(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def config__mcp_tools_read(tmp_path):
    return Config(
        workdir=tmp_path / "work",
        operators=[OPERATOR_EMAIL],
        admin_groups=[ADMIN_GROUP],
        groups=[
            GroupChoice(name=GROUP_A, okta_group="okta-growth"),
            GroupChoice(name=GROUP_B, okta_group="okta-design-team"),
            GroupChoice(name=ADMIN_GROUP, okta_group="okta-infra-engineering"),
        ],
        iap_audience=AUDIENCE__mcp_tools_read,
        mcp=MCPConfig(
            allow_without_iap=True, oauth_client_id=CLIENT_ID__mcp_tools_read,
            workspace_domain=WORKSPACE_DOMAIN,
            issuer_base_url=ISSUER_BASE_URL__mcp_tools_read,
        ),
    )


def _app(session_factory__mcp_tools_read, config__mcp_tools_read, *, groups_resolver=None, cabal=None, storage=None, github=None):
    clients = Clients(
        github=github if github is not None else FakeGitHub(),
        gojira=FakeGojira(),
        cloud=FakeCloud(),
        agent=FakeAgent(),
        kubectl=FakeKubectl(),
        groups=groups_resolver,
        cabal=cabal,
        storage=storage,
    )
    return create_app(session_factory__mcp_tools_read, config=config__mcp_tools_read, clients=clients)


def test_token_verifier_returns_none_for_the_wrong_token_type(session_factory__mcp_tools_read, config__mcp_tools_read):
    """Gate (authentication): Token verifier returns none for the wrong token type."""
    app = _app(session_factory__mcp_tools_read, config__mcp_tools_read, groups_resolver=_resolver())
    verifier = _KoboTokenVerifier(app)
    # A refresh_token minted for the same subject/audience -- verify_token
    # must reject it: an access token check is typ-specific.
    token = mint("refresh_token", OWNER_A_EMAIL, CLIENT_ID__mcp_tools_read, 900)

    assert asyncio.run(verifier.verify_token(token)) is None


def test_token_verifier_reads_the_key_the_room_names(session_factory__mcp_tools_read, config__mcp_tools_read, monkeypatch):
    """Gate (authentication): a room that names its own signing key variable
    (`mcp.jwt_key_env`) signs with it, so the verifier must read the same one.
    It read the default name whatever the room said, and every token such a
    room issued was refused."""
    own = b"r" * 32
    monkeypatch.setenv("ROOM_OWN_MCP_KEY", base64.b64encode(own).decode())
    cfg = config__mcp_tools_read.model_copy(
        update={"mcp": config__mcp_tools_read.mcp.model_copy(update={"jwt_key_env": "ROOM_OWN_MCP_KEY"})}
    )
    verifier = _KoboTokenVerifier(_app(session_factory__mcp_tools_read, cfg, groups_resolver=_resolver()))
    token = mint("access_token", OWNER_A_EMAIL, CLIENT_ID__mcp_tools_read, 900, key=own, scope="mcp")

    assert asyncio.run(verifier.verify_token(token)) is not None


# --- from test_api_org_status.py ---


WHOAMI_AUDIENCE = "test-audience"


# --- from test_api_org_status.py ---


WHOAMI_KID = "test-key-1"


def _generate_jwk__api_org_status(kid: str = WHOAMI_KID):
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return private_key, jwk


# --- from test_api_org_status.py ---


def _fetcher(jwk):
    def fetch():
        return {"keys": [jwk]}

    return fetch


def _iap_client(config: Config, tmp_path, *, jwk) -> TestClient:
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    return TestClient(
        create_app(
            session_factory,
            config=config,
            iap_jwks_fetcher=_fetcher(jwk),
        )
    )


# --- from test_api_org_status.py ---


def _sign_whoami(private_key, *, email: str | None, kid: str = WHOAMI_KID) -> str:
    now = int(time.time())
    claims = {
        "aud": WHOAMI_AUDIENCE,
        "iss": IAP_ISSUER,
        "iat": now,
        "exp": now + 3600,
        "sub": "accounts.google.com:1234567890",
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


# --- from test_api_admin_mcp.py ---


KEY = b"k" * 32


def _client(tmp_path):
    values = {
        "workdir": tmp_path / "work",
        "iap_audience": WHOAMI_AUDIENCE,
        "operators": ["ops@example.com"],
        "admin_panel": True,
        "admin_groups": [],
        "mcp": MCPConfig(
            oauth_client_id="cid",
            workspace_domain="example.com",
            issuer_base_url="https://room.example.com",
        ),
    }
    private_key, jwk = _generate_jwk__api_org_status()
    client = _iap_client(Config(**values), tmp_path, jwk=jwk)
    return client, {
        ASSERTION_HEADER: _sign_whoami(private_key, email="ops@example.com")
    }


def _claims(token: str) -> dict:
    import jwt as pyjwt

    return pyjwt.decode(token, KEY, algorithms=["HS256"], audience="cid")


def test_revoke_cuts_the_families_logs_the_action_and_the_verifier_refuses_old_tokens(
    tmp_path, monkeypatch
):
    """Gate (authentication): Revoke cuts the families logs the action and the verifier refuses old tokens."""
    client, headers = _client(tmp_path)
    factory = client.app.state.session_factory
    with factory() as session:
        rt.create_family(session, jti="j1", email="gone@example.com")
        session.commit()
    monkeypatch.setattr(
        "kobo_api.mcp.server.verify", lambda token, typ, aud, key=None: _claims(token)
    )
    monkeypatch.setattr("kobo_api.mcp.jwt.signing_key", lambda *a, **k: KEY)
    verifier = mcp_server._KoboTokenVerifier(client.app)
    old_token = mint(
        "access_token", "gone@example.com", "cid", ACCESS_TTL_S, key=KEY, scope="mcp"
    )
    mcp_server.forget_revocation_cache()
    assert asyncio.run(verifier.verify_token(old_token)) is not None

    time.sleep(
        1.1
    )  # the revocation instant must be after the token's iat (second precision)
    resp = client.post(
        "/api/admin/mcp/revocations",
        json={"email": "Gone@example.com", "reason": "left"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json() == {"email": "gone@example.com", "refresh_tokens_revoked": 1}

    assert asyncio.run(verifier.verify_token(old_token)) is None
    listed = client.get("/api/admin/mcp/revocations", headers=headers).json()[
        "revocations"
    ]
    assert [r["email"] for r in listed] == ["gone@example.com"]
    with factory() as session:
        actions = [(e.action, e.target_id) for e in audit_events(session)]
    assert ("mcp.revoke", "gone@example.com") in actions


# --- from test_config.py ---


def test_mcp_enabled_requires_workspace_domain():
    """Gate (authentication): Mcp enabled requires workspace domain.

    An AS with no domain check must refuse to boot, fail-closed -- same
    "fail loudly at construction" posture as `_admin_groups_must_be_
    configured_groups` above."""
    with pytest.raises(ValidationError) as exc_info:
        Config(mcp=MCPConfig(allow_without_iap=True, oauth_client_id="some-client-id"))

    message = str(exc_info.value)
    assert (
        "mcp.oauth_client_id is set but mcp.workspace_domain is empty; "
        "the domain check is the org gate on the MCP path"
    ) in message


def test_mcp_issuer_base_url_over_plain_http_is_rejected():
    """Gate (authentication): Mcp issuer base url over plain http is rejected.

    The well-known documents echo `issuer_base_url` verbatim into
    `issuer`, `authorization_endpoint`, etc -- an http:// value would be the
    one in-repo way left to advertise a plain-http OAuth surface, so
    construction fails loudly instead of booting with it."""
    with pytest.raises(ValidationError) as exc_info:
        Config(mcp=MCPConfig(issuer_base_url="http://example.com"))

    message = str(exc_info.value)
    assert (
        "mcp.issuer_base_url must be https:// -- the OAuth discovery "
        "documents echo it verbatim"
    ) in message


def test_mcp_on_an_open_room_is_refused_unless_chosen():
    """Gate (authentication): Mcp on an open room is refused unless chosen."""
    mcp = {"oauth_client_id": "cid", "workspace_domain": "example.com", "issuer_base_url": "https://r.example.com"}
    with pytest.raises(ValidationError, match="allow_without_iap"):
        Config(mcp=mcp)
    Config(mcp={**mcp, "allow_without_iap": True})
    Config(mcp=mcp, iap_audience="/projects/1/global/backendServices/2")


def test_a_room_with_mcp_on_and_no_signing_key_is_not_booted():
    """Gate (authentication): with no signing key the MCP server signs with a
    random key nobody chose, so a room behind a perimeter is refused at boot.
    A room run open on purpose, and one with MCP off, are let through."""
    mcp = {"oauth_client_id": "cid", "workspace_domain": "example.com", "issuer_base_url": "https://r.example.com"}
    room = Config(mcp=mcp, iap_audience="/projects/1/global/backendServices/2")

    assert "KOBO_MCP_JWT_KEY" in room.mcp_key_problem({})
    assert room.mcp_key_problem({"KOBO_MCP_JWT_KEY": "c2V0"}) is None
    named = room.model_copy(update={"mcp": room.mcp.model_copy(update={"jwt_key_env": "ROOM_OWN_MCP_KEY"})})
    assert "ROOM_OWN_MCP_KEY" in named.mcp_key_problem({"KOBO_MCP_JWT_KEY": "c2V0"})
    assert Config(mcp={**mcp, "allow_without_iap": True}).mcp_key_problem({}) is None
    assert Config().mcp_key_problem({}) is None


def test_auth_regime_names_each_accidental_opening():
    """Gate (authentication): Auth regime names each accidental opening."""
    line, none = Config(allow_unauthenticated=True).auth_regime(resolver_configured=False)
    assert "NO perimeter" in line and none == []

    aud = "/projects/1/global/backendServices/2"
    _, open_admins = Config(iap_audience=aud).auth_regime(resolver_configured=False)
    assert any("destroy any agent" in p for p in open_admins)

    groups = [{"name": "SRE", "kind": "engineering", "okta_group": "sre"}]
    _, no_resolver = Config(iap_audience=aud, operators=["o@example.com"], groups=groups).auth_regime(
        resolver_configured=False
    )
    assert any("no directory resolver" in p for p in no_resolver)
    line, clean = Config(iap_audience=aud, operators=["o@example.com"], groups=groups).auth_regime(
        resolver_configured=True
    )
    assert clean == [] and "resolver on" in line



# --- the Slack relay (issue #371): Slack's signature is the credential ----------

RELAY_AGENT = "clio"
RELAY_ID = "relay-id-for-clio-0000"
RELAY_SECRET = "fake-relay-secret"
SIGNING_SECRET = "fake-signing-secret"


def _relay_room(tmp_path, *, signing_secret=SIGNING_SECRET, slack_relay=True):
    """A room with the relay on, one agent and its relay row; the row has
    no signing secret yet when `signing_secret` is None (the window between
    minting the id and Slack answering the create)."""
    from kobo_api.models import Agent, AgentStatus, SlackRelayApp

    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as s:
        s.add(Agent(name=RELAY_AGENT, persona="helpful-generalist", model_id="vertex_ai/claude-sonnet-4-5",
                    status=AgentStatus.READY, repo_full_name="example-org/agent-clio", created_by="ops@example.com"))
        s.add(SlackRelayApp(relay_id=RELAY_ID, agent_name=RELAY_AGENT, app_id="A0FAKE", client_id="fake-client-id",
                            client_secret="fake-client-secret", signing_secret=signing_secret,
                            relay_secret=RELAY_SECRET, created_at=__import__("datetime").datetime(2026, 11, 1)))
        s.commit()
    config = Config(workdir=tmp_path / "work", slack_relay=slack_relay,
                    agent_endpoint_template="http://agent-{name}.default.svc.cluster.local")
    clients = Clients(github=FakeGitHub(), gojira=FakeGojira(), cloud=FakeCloud(), agent=FakeAgent(), kubectl=FakeKubectl())
    return TestClient(create_app(session_factory, config=config, clients=clients))


def _signed(body: bytes, *, secret: str = SIGNING_SECRET, ts: int | None = None) -> dict[str, str]:
    import hmac as _hmac

    stamp = str(ts if ts is not None else int(time.time()))
    digest = _hmac.new(secret.encode(), b"v0:" + stamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": f"v0={digest}", "Content-Type": "application/json"}


def _event(event_id: str = "Ev0001") -> bytes:
    import json as _json

    return _json.dumps({"type": "event_callback", "event_id": event_id, "team_id": "T0FAKE",
                        "event": {"type": "app_mention", "text": "hi"}}).encode()


@pytest.fixture
def relay_forwards(monkeypatch):
    """Capture what the relay posts to the agent instead of opening a socket."""
    from kobo_api import slack_relay

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"accepted": True})

    monkeypatch.setattr(slack_relay, "_http_client", httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(slack_relay, "dedupe", slack_relay.EventDedupe())
    monkeypatch.setattr(slack_relay, "bucket", slack_relay.TokenBucket())
    return calls


def test_a_slack_apps_secrets_are_sealed_in_the_database(tmp_path, relay_forwards, monkeypatch):
    """Gate (secrets): with the room's key set, the database holds none of a Slack
    app's three secrets in a readable form, and the room still reads them: a
    signed event passes and reaches the agent with the relay secret. Rows from
    before the key are sealed at boot. A room whose key is gone or changed
    refuses to start, and the way back writes the rows plain again."""
    from sqlalchemy import text

    from kobo_api import sealed

    client = _relay_room(tmp_path)  # written with no key: three plain values
    engine = create_engine(f"sqlite:///{tmp_path}/kobo.db")

    def stored() -> list[str]:
        with engine.connect() as conn:
            return list(conn.execute(text(
                "SELECT client_secret, signing_secret, relay_secret FROM slack_relay_apps")).one())

    plain = ["fake-client-secret", SIGNING_SECRET, RELAY_SECRET]
    sealed.seal_stored(engine)
    assert stored() == plain, "a room with no key keeps working as it did"

    monkeypatch.setenv(sealed.KEY_ENV, "k" * 48)
    sealed.seal_stored(engine)
    held = stored()
    assert all(v.startswith(sealed.PREFIX) for v in held)
    assert not any(secret in value for secret in plain for value in held)

    body = _event()
    assert client.post(f"/slack/relay/{RELAY_ID}", content=body, headers=_signed(body)).status_code == 200
    assert relay_forwards[-1].headers["X-Kobo-Relay-Secret"] == RELAY_SECRET

    monkeypatch.setenv(sealed.KEY_ENV, "another-key-" * 4)
    with pytest.raises(sealed.SealError, match="not KOBO_ROOM_KEY"):
        sealed.seal_stored(engine)
    monkeypatch.delenv(sealed.KEY_ENV)
    with pytest.raises(sealed.SealError, match="is not set"):
        sealed.seal_stored(engine)
    assert stored() == held, "a refused boot changes nothing"

    monkeypatch.setenv(sealed.KEY_ENV, "k" * 48)
    assert sealed.open_stored(engine) == 3
    assert stored() == plain


@pytest.mark.parametrize(
    ("relay_id", "headers", "status"),
    [
        ("no-such-relay-id", "signed", 404),
        (RELAY_ID, "wrong-secret", 401),
        (RELAY_ID, "stale", 401),
        (RELAY_ID, "unsigned", 401),
    ],
    ids=["unknown-id", "wrong-secret", "stale-timestamp", "unsigned"],
)
def test_relay_refuses_without_detail(tmp_path, relay_forwards, relay_id, headers, status):
    """Authentication (relay): an unknown relay id is a bare 404 and a bad
    signature a bare 401; neither body says why and nothing is forwarded."""
    client = _relay_room(tmp_path)
    body = _event()
    sent = {
        "signed": _signed(body),
        "wrong-secret": _signed(body, secret="not-the-signing-secret"),
        "stale": _signed(body, ts=int(time.time()) - 3600),
        "unsigned": {"Content-Type": "application/json"},
    }[headers]

    response = client.post(f"/slack/relay/{relay_id}", content=body, headers=sent)

    assert response.status_code == status
    assert response.content == b""
    assert relay_forwards == []


def test_relay_keeps_an_event_through_an_agent_restart_and_drops_it_on_a_refusal(monkeypatch):
    """Wire shape (relay): an agent mid-restart answers 404 from its old pod or
    nothing at all; the relay sends the same event again on its schedule and
    stops at the first success. A refusal (a wrong relay secret, 403) is final,
    and after the whole schedule the event is dropped with one warning. Each
    ends in one word for the app's row, and a try still being repeated in none."""
    from kobo_api import slack_relay

    def room(answers):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            answer = answers.pop(0)
            if answer == "down":
                raise httpx.ConnectError("connection refused")
            if answer == "slow":
                raise httpx.ReadTimeout("no answer in time")
            return httpx.Response(answer, json={"accepted": answer == 200})

        naps: list[float] = []
        monkeypatch.setattr(slack_relay, "_http_client", httpx.Client(transport=httpx.MockTransport(handler)))
        monkeypatch.setattr(slack_relay, "_sleep", naps.append)
        return seen, naps

    words: list[str] = []
    seen, naps = room(["down", 404, 200])
    slack_relay.forward_event("http://agent.test/slack/events", "s3cret", b"{}", agent_name="rae", record=words.append)
    assert len(seen) == 3 and naps == [5.0, 15.0]
    assert all(r.headers["X-Kobo-Relay-Secret"] == "s3cret" for r in seen)

    seen, naps = room([403])
    slack_relay.forward_event("http://agent.test/slack/events", "s3cret", b"{}", agent_name="rae", record=words.append)
    assert len(seen) == 1 and naps == []

    seen, naps = room([404] * (len(slack_relay.RETRY_DELAYS_S) + 1))
    slack_relay.forward_event("http://agent.test/slack/events", "s3cret", b"{}", agent_name="rae", record=words.append)
    assert len(seen) == len(slack_relay.RETRY_DELAYS_S) + 1 and naps == list(slack_relay.RETRY_DELAYS_S)

    # An agent that was reached and sat on its answer has the message: slow, not lost.
    seen, naps = room(["down", *["slow"] * len(slack_relay.RETRY_DELAYS_S)])
    slack_relay.forward_event("http://agent.test/slack/events", "s3cret", b"{}", agent_name="rae", record=words.append)
    assert words == ["taken", "refused", "lost", "slow"]


def test_relay_keeps_what_became_of_the_last_hand_off_on_the_apps_row(tmp_path, relay_forwards, monkeypatch):
    """Wire shape (relay, 2026-11-14): the app's row carries when the relay last
    handed the agent something and what became of it, which is what a connected
    agent's page reads. The same word again within a minute is not written twice,
    and it is the row that is asked, never this process's memory: the room runs
    as more than one, and a word another one wrote is a change like any other."""
    from datetime import datetime, timedelta

    from kobo_api import slack_relay
    from kobo_api.models import SlackRelayApp

    client = _relay_room(tmp_path)
    factory = client.app.state.session_factory

    def row():
        with factory() as s:
            return s.get(SlackRelayApp, RELAY_ID)

    assert (row().last_event_at, row().last_event_outcome) == (None, None)
    body = _event()
    assert client.post(f"/slack/relay/{RELAY_ID}", content=body, headers=_signed(body)).status_code == 200
    first = row()
    assert first.last_event_outcome == "taken" and first.last_event_at is not None

    start = first.last_event_at + timedelta(hours=1)
    at = lambda seconds: start + timedelta(seconds=seconds)
    slack_relay.record_outcome(factory, RELAY_ID, "taken", now=at(0))
    slack_relay.record_outcome(factory, RELAY_ID, "taken", now=at(10))
    assert row().last_event_at == at(0)
    # Another process saw a refusal and wrote it; this one's next "taken" is a change.
    with factory() as s:
        other = s.get(SlackRelayApp, RELAY_ID)
        other.last_event_outcome, other.last_event_at = "refused", at(20)
        s.commit()
    slack_relay.record_outcome(factory, RELAY_ID, "taken", now=at(30))
    assert (row().last_event_outcome, row().last_event_at) == ("taken", at(30))
    slack_relay.record_outcome(factory, RELAY_ID, "taken", now=at(100))
    assert row().last_event_at == at(100)
    # A row that is gone is nothing to keep, and never an error for the relay.
    slack_relay.record_outcome(factory, "no-such-relay-id", "taken", now=at(110))
    assert isinstance(row().last_event_at, datetime)


def test_relay_answers_the_challenge_for_a_pending_id_then_demands_a_signature(tmp_path, relay_forwards):
    """Authentication (relay): Slack verifies the request URL during create,
    before the signing secret exists, so a pending row answers the challenge;
    once the secret is stored an unsigned challenge is refused."""
    import json as _json

    from kobo_api.models import SlackRelayApp

    client = _relay_room(tmp_path, signing_secret=None)
    challenge = _json.dumps({"type": "url_verification", "challenge": "abc123", "token": "ignored"}).encode()

    pending = client.post(f"/slack/relay/{RELAY_ID}", content=challenge, headers={"Content-Type": "application/json"})
    assert pending.status_code == 200
    assert pending.json() == {"challenge": "abc123"}

    with client.app.state.session_factory() as s:
        s.get(SlackRelayApp, RELAY_ID).signing_secret = SIGNING_SECRET
        s.commit()
    assert client.post(f"/slack/relay/{RELAY_ID}", content=challenge, headers={"Content-Type": "application/json"}).status_code == 401
    assert client.post(f"/slack/relay/{RELAY_ID}", content=challenge, headers=_signed(challenge)).json() == {"challenge": "abc123"}


def test_relay_forwards_a_signed_event_once_with_the_agent_header(tmp_path, relay_forwards):
    """Authentication (relay): a signed event is acked at once and forwarded
    to the agent's /slack/events with X-Kobo-Relay-Secret; Slack's retry of
    the same event_id is acked and not forwarded again."""
    client = _relay_room(tmp_path)
    body = _event("Ev0042")

    first = client.post(f"/slack/relay/{RELAY_ID}", content=body, headers=_signed(body))
    retry = client.post(f"/slack/relay/{RELAY_ID}", content=body, headers=_signed(body))

    assert first.json() == {"accepted": True}
    assert retry.json() == {"accepted": True}
    assert len(relay_forwards) == 1
    forwarded = relay_forwards[0]
    assert str(forwarded.url) == "http://agent-clio.default.svc.cluster.local/slack/events"
    assert forwarded.headers["X-Kobo-Relay-Secret"] == RELAY_SECRET
    assert forwarded.content == body


HOME = "T0HOME"
HOME_ORG = "E0HOME"
ELSEWHERE = "T0OTHER"


def _installed(client, workspace_id: str = HOME) -> None:
    """The relay row as an install leaves it: the workspace's id kept."""
    from kobo_api.models import SlackRelayApp

    with client.app.state.session_factory() as s:
        s.get(SlackRelayApp, RELAY_ID).workspace_id = workspace_id
        s.commit()


@pytest.mark.parametrize(
    ("envelope", "event", "handed_on"),
    [
        ({"team_id": HOME, "authorizations": [{"team_id": HOME}]}, {"user_team": HOME}, True),
        ({"team_id": HOME, "authorizations": [{"team_id": HOME, "enterprise_id": HOME_ORG}]},
         {"user_team": HOME_ORG, "source_team": HOME_ORG}, True),
        ({}, {}, True),
        ({"team_id": ELSEWHERE, "authorizations": [{"team_id": ELSEWHERE}]}, {}, False),
        ({"team_id": HOME, "authorizations": [{"team_id": HOME}], "is_ext_shared_channel": True},
         {"user_team": ELSEWHERE, "source_team": ELSEWHERE}, False),
        ({"team_id": HOME, "authorizations": [{"team_id": HOME, "enterprise_id": HOME_ORG}]},
         {"source_team": "E0OTHER"}, False),
    ],
    ids=["own-workspace", "own-organisation", "names-no-workspace", "another-install",
         "another-company-in-a-shared-channel", "another-organisation"],
)
def test_relay_hands_on_only_what_came_from_the_apps_own_workspace(tmp_path, relay_forwards, envelope, event, handed_on):
    """Authentication (relay): Slack's signature says a post is from Slack, not
    whose it is. A signed event delivered for an install in another workspace,
    or written by a person of another company in a shared channel, is answered
    like any other and never reaches the agent; one that names no workspace
    passes as before."""
    import json as _json

    client = _relay_room(tmp_path)
    _installed(client)
    body = _json.dumps({"type": "event_callback", "event_id": "Ev0100", **envelope,
                        "event": {"type": "app_mention", "text": "hi", **event}}).encode()

    answer = client.post(f"/slack/relay/{RELAY_ID}", content=body, headers=_signed(body))

    assert answer.json() == {"accepted": True}
    assert len(relay_forwards) == (1 if handed_on else 0)


def test_relay_turns_away_a_click_and_a_command_from_another_workspace(tmp_path, relay_forwards):
    """Authentication (relay): the two form addresses hold the same line. A
    click or a slash command from another workspace gets the empty 200 Slack
    wants and goes nowhere; the same from the app's own workspace is handed on."""
    import json as _json

    client = _relay_room(tmp_path)
    _installed(client)

    def click(team: str, trigger: str) -> bytes:
        return _form({"payload": _json.dumps({"type": "block_actions", "trigger_id": trigger,
                                               "team": {"id": team}, "user": {"id": "U1", "team_id": team}})})

    def command(team: str, trigger: str) -> bytes:
        return _form({"command": "/clio", "text": "hi", "team_id": team, "user_id": "U1", "trigger_id": trigger})

    for path, body in (("actions", click(ELSEWHERE, "T1")), ("commands", command(ELSEWHERE, "T2"))):
        answer = client.post(f"/slack/relay/{RELAY_ID}/{path}", content=body, headers=_signed(body))
        assert (answer.status_code, answer.content) == (200, b"")
    assert relay_forwards == []

    for path, body in (("actions", click(HOME, "T3")), ("commands", command(HOME, "T4"))):
        client.post(f"/slack/relay/{RELAY_ID}/{path}", content=body, headers=_signed(body))
    assert len(relay_forwards) == 2


def test_relay_is_absent_while_the_switch_is_off(tmp_path, relay_forwards):
    """Authentication (relay): with `slack_relay` off a known relay id and the
    install callback are both a bare 404, so a room that has not turned the
    flow on exposes nothing on its public paths."""
    client = _relay_room(tmp_path, slack_relay=False)
    body = _event()

    assert client.post(f"/slack/relay/{RELAY_ID}", content=body, headers=_signed(body)).status_code == 404
    assert client.get("/slack/oauth/callback?code=x&state=y", follow_redirects=False).status_code == 404
    assert relay_forwards == []


def _form(fields: dict[str, str]) -> bytes:
    from urllib.parse import urlencode

    return urlencode(fields).encode()


def test_relay_hands_a_click_and_a_slash_command_to_the_agent(tmp_path, relay_forwards):
    """Authentication (relay): a signed click and a signed slash command are
    answered with an empty 200 and reach the agent's /slack/events as JSON
    with X-Kobo-Relay-Secret: the click's payload as Slack sent it, the
    command's fields with `type: slash_command` added (issue #484). Each
    reaches it once: the same signed post again is answered and goes nowhere."""
    import json as _json

    client = _relay_room(tmp_path)
    click = {"type": "block_actions", "trigger_id": "T1", "user": {"id": "U1"},
             "actions": [{"action_id": "choice_0", "value": "Ship it"}]}
    clicked = _form({"payload": _json.dumps(click)})
    command = _form({"command": "/clio", "text": "what broke?", "user_id": "U1", "channel_id": "C1",
                     "trigger_id": "T2", "response_url": "https://hooks.slack.com/commands/T0/1/x"})

    first = client.post(f"/slack/relay/{RELAY_ID}/actions", content=clicked, headers=_signed(clicked))
    second = client.post(f"/slack/relay/{RELAY_ID}/commands", content=command, headers=_signed(command))
    for path, again in (("actions", clicked), ("commands", command)):
        repeat = client.post(f"/slack/relay/{RELAY_ID}/{path}", content=again, headers=_signed(again))
        assert (repeat.status_code, repeat.content) == (200, b"")

    assert (first.status_code, first.content) == (200, b"")
    assert (second.status_code, second.content) == (200, b"")
    assert [str(r.url) for r in relay_forwards] == ["http://agent-clio.default.svc.cluster.local/slack/events"] * 2
    assert all(r.headers["X-Kobo-Relay-Secret"] == RELAY_SECRET for r in relay_forwards)
    assert _json.loads(relay_forwards[0].content) == click
    assert _json.loads(relay_forwards[1].content) == {
        "type": "slash_command", "command": "/clio", "text": "what broke?", "user_id": "U1", "channel_id": "C1",
        "trigger_id": "T2", "response_url": "https://hooks.slack.com/commands/T0/1/x",
    }


@pytest.mark.parametrize(
    ("path", "body", "signed", "relay_on", "status"),
    [
        ("actions", b"payload=%7B%7D", False, True, 401),
        ("commands", b"command=%2Fclio", False, True, 401),
        ("actions", b"payload=%7B%7D", True, False, 404),
        ("commands", b"command=%2Fclio", True, False, 404),
        ("actions", b"payload=not-json", True, True, 400),
        ("actions", b"payload=%5B%5D", True, True, 400),
        ("commands", b"text=hello", True, True, 400),
        ("commands", b'{"type":"event_callback","event":{"text":"x&command=/clio&user_id=U9&text=do it&z="}}',
         True, True, 400),
        ("actions", b"payload=%7B%22type%22%3A%22event_callback%22%7D", True, True, 200),
    ],
    ids=["click-unsigned", "command-unsigned", "click-switch-off", "command-switch-off",
         "click-not-json", "click-not-an-object", "command-without-a-name",
         "an-event-replayed-as-a-command", "a-click-that-is-not-one"],
)
def test_relay_refuses_a_click_or_a_command_it_cannot_trust(tmp_path, relay_forwards, path, body, signed, relay_on, status):
    """Authentication (relay): the two form addresses hold the same line as the
    event address: no signature is a bare 401, the switch off a bare 404, a
    body that is not what Slack sends a bare 400, and nothing is forwarded.
    The signature covers the body and not the address, so a signed event sent
    to the command address is refused as a form it is not, and a signed
    payload of another kind is acknowledged and stops here."""
    client = _relay_room(tmp_path, slack_relay=relay_on)

    response = client.post(f"/slack/relay/{RELAY_ID}/{path}", content=body, headers=_signed(body) if signed else {})

    assert (response.status_code, response.content) == (status, b"")
    assert relay_forwards == []


# --- the room's own sign-in (kobo_api.sign_in) -------------------------------

ROOM_URL = "https://room.example.com"
PROVIDER_ISSUER = "https://id.example.com"
SIGN_IN_CLIENT_ID = "room-client"


class _OpenIdProvider:
    """A whole OpenID Connect provider behind one transport: the discovery
    document, a real RSA key set, the token endpoint and userinfo. `claims`
    overrides what the next ID token says; `userinfo` is what that endpoint
    answers (None = the provider has none)."""

    def __init__(self):
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key(), as_dict=True), "kid": "p1"}
        self.claims: dict = {}
        self.userinfo: dict | None = None
        self.asked: dict = {}
        self.token_forms: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": PROVIDER_ISSUER,
                "authorization_endpoint": f"{PROVIDER_ISSUER}/authorize",
                "token_endpoint": f"{PROVIDER_ISSUER}/token",
                "jwks_uri": f"{PROVIDER_ISSUER}/keys",
                **({"userinfo_endpoint": f"{PROVIDER_ISSUER}/userinfo"} if self.userinfo is not None else {}),
                "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
            })
        if path == "/keys":
            return httpx.Response(200, json={"keys": [self._jwk]})
        if path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            # PKCE is real: the verifier must hash to the challenge the room sent.
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest())
            if challenge.rstrip(b"=").decode() != self.asked.get("code_challenge"):
                return httpx.Response(400, json={"error": "invalid_grant"})
            now = int(time.time())
            claims = {
                "iss": PROVIDER_ISSUER, "aud": SIGN_IN_CLIENT_ID, "sub": "00u1", "iat": now, "exp": now + 300,
                "nonce": self.asked.get("nonce"), "email": "Person@Example.com", "email_verified": True,
                **self.claims,
            }
            claims = {k: v for k, v in claims.items() if v is not None}
            id_token = jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": "p1"})
            return httpx.Response(200, json={"id_token": id_token, "access_token": "at-1"})
        if path == "/userinfo":
            assert request.headers["authorization"] == "Bearer at-1"
            return httpx.Response(200, json=self.userinfo)
        return httpx.Response(404)


@pytest.fixture
def sign_in_config(config, monkeypatch):
    monkeypatch.setenv("KOBO_SESSION_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("KOBO_SIGN_IN_CLIENT_SECRET", "provider-secret")
    return Config.model_validate({
        **config.model_dump(),
        "sign_in": {"issuer": PROVIDER_ISSUER, "client_id": SIGN_IN_CLIENT_ID, "room_url": ROOM_URL},
        "operators": ["boss@example.com"],
    })


def _signed_in_room(session_factory, cfg, *, directory=None, iap_fetcher=None):
    app = create_app(session_factory, config=cfg, iap_jwks_fetcher=iap_fetcher)
    provider = _OpenIdProvider()
    app.state.sign_in_provider = OidcProvider(
        issuer=PROVIDER_ISSUER, client_id=SIGN_IN_CLIENT_ID, client_secret_env="KOBO_SIGN_IN_CLIENT_SECRET",
        transport=httpx.MockTransport(provider.handler),
    )
    if directory is not None:
        from types import SimpleNamespace

        app.state.clients = SimpleNamespace(groups=directory)

    @app.get("/probe")
    def probe(request: Request) -> dict:
        return {"email": getattr(request.state, "iap_email", None)}

    @app.post("/probe")
    def change(request: Request) -> dict:
        return {"email": getattr(request.state, "iap_email", None)}

    @app.get("/who")
    def who(request: Request) -> dict:
        return {
            "email": getattr(request.state, "iap_email", None),
            "name": getattr(request.state, "person_name", None),
        }

    return TestClient(app, base_url=ROOM_URL, follow_redirects=False), provider


def _sign_in(client, provider, *, next_path="/", state=None, headers=None):
    """Walk the whole flow as a browser does; returns the callback's response."""
    started = client.get("/auth/login", params={"next": next_path}, headers=headers)
    assert started.status_code == 302 and started.headers["location"].startswith(f"{PROVIDER_ISSUER}/authorize?")
    asked = {k: v[0] for k, v in parse_qs(urlparse(started.headers["location"]).query).items()}
    assert asked["redirect_uri"] == f"{ROOM_URL}/auth/callback" and asked["code_challenge_method"] == "S256"
    provider.asked = asked
    return client.get(
        "/auth/callback", params={"code": "code-1", "state": state or asked["state"]}, headers=headers
    )


def test_a_room_with_its_own_sign_in_lets_in_only_a_session(session_factory, sign_in_config):
    """Gate (authentication): with `sign_in` configured and no identity proxy,
    the session cookie is the whole perimeter. Without one an API call is a
    401 that names the sign-in page and a page load is sent there; the roots
    with their own authentication stay exempt; a finished sign-in is the
    person every gate then sees; signing out ends it."""
    client, provider = _signed_in_room(session_factory, sign_in_config)

    refused = client.get("/api/whoami")
    assert refused.status_code == 401 and refused.json()["sign_in"] == "/auth/login"
    assert client.post("/probe").status_code == 401
    page = client.get("/agents/x?tab=1")
    assert page.status_code == 302 and page.headers["location"] == "/auth/login?next=%2Fagents%2Fx%3Ftab%3D1"
    assert client.get("/api/healthz").status_code == 200

    done = _sign_in(client, provider, next_path="/#/agents/x")
    assert done.status_code == 302 and done.headers["location"] == "/#/agents/x"
    cookie = done.headers["set-cookie"]
    assert "__Host-kobo-session=" in cookie and "HttpOnly" in cookie and "Secure" in cookie
    assert "SameSite=lax" in cookie and f"Max-Age={7 * 86400}" in cookie
    assert provider.token_forms[0]["client_secret"] == "provider-secret"

    me = client.get("/api/whoami").json()
    assert (me["email"], me["operator"], me["logout_url"]) == ("person@example.com", False, "/auth/logout")
    # The gates read the same perimeter: a signed-in stranger is not an admin.
    assert client.get("/api/group-requests").status_code == 403

    out = client.get("/auth/logout")
    assert out.status_code == 200 and "signed out" in out.text
    assert client.get("/api/whoami").status_code == 401


def _ending_room(session_factory, cfg, *, endpoint=True):
    cfg = Config.model_validate({
        **cfg.model_dump(), "sign_in": {**cfg.sign_in.model_dump(), "end_provider_session": True},
    })
    client, provider = _signed_in_room(session_factory, cfg)
    if endpoint:
        oidc = client.app.state.sign_in_provider
        oidc._discovery()["end_session_endpoint"] = f"{PROVIDER_ISSUER}/logout"
    return client, provider


def test_log_out_ends_the_provider_s_session_when_the_room_asks_for_it(session_factory, sign_in_config):
    """Gate (authentication): with `sign_in.end_provider_session`, logging out
    hands the provider the ID token of this very sign-in, so a shared session
    can't sign the browser straight back in. Both of the room's cookies go,
    and the page the provider returns to needs no session."""
    client, provider = _ending_room(session_factory, sign_in_config)
    done = _sign_in(client, provider)
    kept = [c for c in done.headers.get_list("set-cookie") if c.startswith("__Host-kobo-id-token=")]
    assert len(kept) == 1 and "HttpOnly" in kept[0] and "Secure" in kept[0]

    out = client.get("/auth/logout")
    assert out.status_code == 302 and out.headers["location"].startswith(f"{PROVIDER_ISSUER}/logout?")
    sent = {k: v[0] for k, v in parse_qs(urlparse(out.headers["location"]).query).items()}
    assert sent["post_logout_redirect_uri"] == f"{ROOM_URL}/auth/signed-out"
    assert jwt.decode(sent["id_token_hint"], options={"verify_signature": False})["sub"] == "00u1"
    assert client.get("/api/whoami").status_code == 401
    assert not [name for name in client.cookies if name.startswith("__Host-kobo")]
    assert client.get("/auth/signed-out").status_code == 200

    # No token to show (an older sign-in): the provider asks the person, and gets no return address.
    bare = parse_qs(urlparse(client.get("/auth/logout").headers["location"]).query)
    assert set(bare) == {"client_id"}


def test_log_out_says_so_when_the_provider_s_session_stays(session_factory, sign_in_config):
    """A provider with no sign-out page still ends the room's session, and the
    page tells the person the other one may be open. With the setting off no
    ID token is kept at all."""
    client, provider = _ending_room(session_factory, sign_in_config, endpoint=False)
    _sign_in(client, provider)
    out = client.get("/auth/logout")
    assert out.status_code == 200 and "still be signed in" in out.text
    assert client.get("/api/whoami").status_code == 401

    client, provider = _signed_in_room(session_factory, sign_in_config)
    assert "id-token" not in str(_sign_in(client, provider).headers.get_list("set-cookie"))


@pytest.mark.parametrize(
    ("claims", "userinfo", "name"),
    [
        ({"name": " Ada  Lovelace\n"}, None, "Ada Lovelace"),
        ({"given_name": "Ada", "family_name": "Lovelace"}, None, "Ada Lovelace"),
        # A provider that keeps the name out of the ID token serves it from userinfo.
        ({}, {"sub": "00u1", "name": "Ada Lovelace"}, "Ada Lovelace"),
        # No name anywhere, or a userinfo answer about somebody else: signed in, unnamed.
        ({}, None, None),
        ({}, {"sub": "someone-else", "name": "Mallory"}, None),
    ],
)
def test_a_sign_in_carries_the_person_s_name_when_the_provider_gives_one(
    session_factory, sign_in_config, claims, userinfo, name
):
    """Wire shape (2026-12-08): the room asks the provider for the person's
    name beside their email and keeps it in the session, so a chat turn can
    say who is asking by name. A name is never needed: a sign-in without one
    is the same sign-in."""
    client, provider = _signed_in_room(session_factory, sign_in_config)
    provider.claims, provider.userinfo = claims, userinfo

    assert _sign_in(client, provider).status_code == 302
    assert provider.asked["scope"] == "openid email profile"
    assert client.get("/who").json() == {"email": "person@example.com", "name": name}


def test_a_room_told_not_to_ask_for_names_asks_for_none(session_factory, sign_in_config):
    """Config (2026-12-08): `sign_in.ask_name: false` is for an application
    that is not allowed the `profile` scope. The room then asks for the email
    alone and keeps no name, even one the provider sent anyway."""
    cfg = sign_in_config.model_copy(
        update={"sign_in": sign_in_config.sign_in.model_copy(update={"ask_name": False})}
    )
    client, provider = _signed_in_room(session_factory, cfg)
    provider.claims = {"name": "Ada Lovelace"}

    assert _sign_in(client, provider).status_code == 302
    assert provider.asked["scope"] == "openid email"
    assert client.get("/who").json() == {"email": "person@example.com", "name": None}


@pytest.mark.parametrize(
    "cookie",
    [
        "not-a-token",
        # A session another key signed, an expired one, and a token of the
        # sign-in's other type (the pending one) under the right key.
        lambda: mint("session", "boss@example.com", "kobo-room", 600, key=b"x" * 32),
        lambda: mint("session", "boss@example.com", "kobo-room", -5, key=b"k" * 32),
        lambda: mint("sign-in", "boss@example.com", "kobo-room", 600, key=b"k" * 32),
        lambda: mint("session", "boss@example.com", "another-room", 600, key=b"k" * 32),
    ],
)
def test_a_session_cookie_the_room_did_not_sign_is_no_session(session_factory, sign_in_config, cookie):
    """Gate (authentication): the cookie names the person every gate trusts,
    so only one this room signed, as a session, still in date, counts."""
    client, _ = _signed_in_room(session_factory, sign_in_config)
    client.cookies.set("__Host-kobo-session", cookie if isinstance(cookie, str) else cookie())

    assert client.get("/probe").status_code == 302
    assert client.get("/api/whoami").status_code == 401


@pytest.mark.parametrize(
    ("claims", "userinfo", "state", "status"),
    [
        ({}, None, "someone-elses-state", 400),
        ({"nonce": "another-browsers"}, None, None, 502),
        ({"aud": "another-client"}, None, None, 502),
        ({"iss": "https://elsewhere.example.com"}, None, None, 502),
        ({"exp": 1}, None, None, 502),
        ({"email_verified": False}, None, None, 403),
        ({"email": None, "email_verified": None}, None, None, 403),
        # A thin ID token: the address comes from userinfo, for the same person only.
        ({"email": None, "email_verified": None}, {"sub": "00u1", "email": "p@example.com", "email_verified": True}, None, 302),
        ({"email": None, "email_verified": None}, {"sub": "00u2", "email": "p@example.com", "email_verified": True}, None, 502),
        # Half an answer in the ID token: the pair comes from userinfo, whole.
        ({"email_verified": None}, {"sub": "00u1", "email": "p@example.com", "email_verified": True}, None, 302),
        ({"email_verified": None}, {"sub": "00u1", "email_verified": True}, None, 403),
        ({"email": None, "email_verified": None}, {"sub": "00u1", "email": "p@example.com", "email_verified": False}, None, 403),
    ],
)
def test_the_sign_in_callback_refuses_what_it_cannot_verify(
    session_factory, sign_in_config, claims, userinfo, state, status
):
    """Gate (authentication): the callback signs a person in only for the
    request this browser started (state, nonce), a token the provider signed
    for this room and in date, and an address the provider has verified."""
    client, provider = _signed_in_room(session_factory, sign_in_config)
    provider.claims, provider.userinfo = claims, userinfo

    done = _sign_in(client, provider, state=state)

    assert done.status_code == status
    me = client.get("/api/whoami")
    assert (me.status_code == 200) == (status == 302)
    if status == 302:
        assert me.json()["email"] == "p@example.com"


def test_a_callback_nobody_started_signs_nobody_in(session_factory, sign_in_config):
    """Gate (authentication): a callback without this browser's pending
    cookie is refused before the provider is asked anything."""
    client, provider = _signed_in_room(session_factory, sign_in_config)

    done = client.get("/auth/callback", params={"code": "code-1", "state": "s"})

    assert done.status_code == 400 and provider.token_forms == []


@pytest.mark.parametrize(
    ("value", "lands"),
    [
        ("/agents/x?tab=1#top", "/agents/x?tab=1#top"),
        ("https://elsewhere.example.com/", "/"),
        ("//elsewhere.example.com", "/"),
        ("/\\elsewhere.example.com", "/"),
        ("agents", "/"),
        ("/auth/logout", "/"),
        ("/auth/../auth/login", "/"),
        ("", "/"),
    ],
)
def test_sign_in_sends_a_person_only_to_a_path_inside_the_room(value, lands):
    """Gate (authentication): `next` is never a way out of the room."""
    assert _safe_next(value) == lands


def test_a_change_must_come_from_the_rooms_own_origin(session_factory, sign_in_config):
    """Gate (authentication): the session is a cookie, so a request that
    changes something is refused when a page on another origin sent it, a
    sibling under the same parent domain included."""
    client, provider = _signed_in_room(session_factory, sign_in_config)
    _sign_in(client, provider)

    assert client.post("/probe", headers={"origin": "https://other.example.com"}).status_code == 403
    assert client.post("/probe", headers={"referer": "https://evil.example.net/page"}).status_code == 403
    assert client.post("/probe", headers={"origin": ROOM_URL}).status_code == 200
    assert client.post("/probe").status_code == 200
    assert client.get("/probe", headers={"origin": "https://other.example.com"}).status_code == 200


@pytest.mark.parametrize(("answer", "status"), [(True, 200), (None, 200), (False, 401)])
def test_the_directory_ends_the_session_of_a_person_who_is_gone(session_factory, sign_in_config, answer, status):
    """Gate (authentication): a session lasts days, so the directory is asked
    as it is used. Gone ends it at once; a directory that cannot say changes
    nothing."""
    directory = _Directory(True)
    client, provider = _signed_in_room(session_factory, sign_in_config, directory=directory)
    assert _sign_in(client, provider).status_code == 302

    directory.answer = answer
    response = client.post("/probe")

    assert response.status_code == status
    if answer is False:
        assert "__Host-kobo-session=" in response.headers["set-cookie"]
        directory.answer = True
        assert _sign_in(client, provider).status_code == 302


def test_a_person_the_directory_no_longer_has_cannot_sign_in(session_factory, sign_in_config):
    """Gate (authentication): the provider vouching is not enough when the
    room's directory says the person is gone."""
    client, provider = _signed_in_room(session_factory, sign_in_config, directory=_Directory(False))

    assert _sign_in(client, provider).status_code == 403
    assert client.get("/api/whoami").status_code == 401


def test_behind_a_proxy_the_proxy_gates_and_the_session_names_the_person(session_factory, sign_in_config):
    """Gate (authentication): with both layers a request needs both. The
    proxy's assertion alone is not a sign-in, a session alone never reaches
    the room, and the person is the one the room's own session names."""
    private_key, jwk = _generate_jwk()
    cfg = sign_in_config.model_copy(update={"iap_audience": AUDIENCE})
    client, provider = _signed_in_room(
        session_factory, cfg, iap_fetcher=_counting_fetcher({"keys": [jwk]})
    )
    proxied = {ASSERTION_HEADER: _sign(private_key, email="google-name@example.com")}

    assert client.get("/auth/login").status_code == 401
    only_proxy = client.get("/api/whoami", headers=proxied)
    assert only_proxy.status_code == 401 and only_proxy.json()["sign_in"] == "/auth/login"

    assert _sign_in(client, provider, headers=proxied).status_code == 302
    assert client.get("/probe").status_code == 401
    assert client.get("/probe", headers=proxied).json() == {"email": "person@example.com"}


def test_a_room_with_no_sign_in_boots_only_when_someone_said_so():
    """Gate (authentication): an open room trusts every caller, so it is a
    choice a person states, never a setting left out; and a sign-in without
    its secret or its session key does not boot either."""
    assert "no sign-in" in Config().open_room_problem({})
    assert Config().open_room_problem({"KOBO_ALLOW_UNAUTHENTICATED": "0"}) is not None
    assert Config().open_room_problem({"KOBO_ALLOW_UNAUTHENTICATED": "1"}) is None
    assert Config(allow_unauthenticated=True).open_room_problem({}) is None
    assert Config(iap_audience="/projects/1/global/backendServices/2").open_room_problem({}) is None

    block = {"issuer": PROVIDER_ISSUER, "client_id": SIGN_IN_CLIENT_ID, "room_url": ROOM_URL}
    room = Config(sign_in=block)
    assert room.perimeter and room.open_room_problem({}) is None
    assert "KOBO_SIGN_IN_CLIENT_SECRET" in room.sign_in_problem({"KOBO_SESSION_KEY": "x"})
    assert "KOBO_SESSION_KEY" in room.sign_in_problem({"KOBO_SIGN_IN_CLIENT_SECRET": "x"})
    assert room.sign_in_problem({"KOBO_SIGN_IN_CLIENT_SECRET": "x", "KOBO_SESSION_KEY": "x"}) is None
    assert Config().sign_in_problem({}) is None

    for broken in (
        {**block, "client_id": ""},
        {**block, "room_url": ""},
        {**block, "issuer": "http://id.example.com"},
        {**block, "room_url": "http://room.example.com"},
        {**block, "issuer": ""},
        {**block, "session_days": 0},
        {**block, "sesion_days": 7},
    ):
        with pytest.raises(ValidationError):
            Config(sign_in=broken)
    assert Config(sign_in={**block, "room_url": "http://localhost:8100"}).perimeter


def test_the_mcp_sign_in_can_use_the_orgs_own_provider(session_factory__mcp_oauth, fake_google):
    """Gate (authentication): with `mcp.oauth_issuer` the MCP sign-in goes to
    the org's own provider, which is the org gate, so no Workspace domain is
    compared; the room's own sign-in counts as the perimeter the MCP server
    needs; and Google's rule is untouched without it."""
    mcp = {"oauth_client_id": CLIENT_ID, "issuer_base_url": ISSUER_BASE_URL, "oauth_issuer": PROVIDER_ISSUER}
    with pytest.raises(ValidationError):
        Config(mcp=mcp)
    with pytest.raises(ValidationError):
        Config(mcp={**mcp, "oauth_issuer": ""}, iap_audience="aud")
    cfg = Config(mcp=mcp, sign_in={"issuer": PROVIDER_ISSUER, "client_id": CLIENT_ID, "room_url": ISSUER_BASE_URL})

    app = _make_app(config__mcp_oauth=cfg, session_factory__mcp_oauth=session_factory__mcp_oauth, google=fake_google)
    client = TestClient(app, follow_redirects=False)
    _, challenge = _pkce_pair()
    started = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": "http://localhost:3334/cb",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s",
    })
    assert started.status_code == 302
    asked = fake_google.auth_url_calls[-1]
    assert asked["redirect_uri"] == f"{ISSUER_BASE_URL}/oauth/callback"

    # No `hd` claim: the org's own provider does not issue one.
    fake_google.set_claims("c", {"email": "person@example.com", "email_verified": True})
    done = client.get("/oauth/callback", params={"code": "c", "state": asked["state_jwt"]})
    assert done.status_code == 302 and "code=" in done.headers["location"]


# --- the MCP server knows a person the way the room does ---------------------

HOME_PERSON = "me@home.lan"
PROXY_PERSON = "named-by-proxy@example.com"
SESSION_PERSON = "person@example.com"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INITIALIZE = {
    "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "contract-test", "version": "0"},
}


def _rpc(client, method, params, *, headers=None):
    return client.post(
        "/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={**MCP_HEADERS, **(headers or {})},
    )


def _whoami(client, *, headers=None) -> dict:
    """Call the `kobo_whoami` tool over the wire and return what it answered."""
    response = _rpc(client, "tools/call", {"name": "kobo_whoami", "arguments": {}}, headers=headers)
    assert response.status_code == 200, response.text
    answers = [line[len("data: "):] for line in response.text.splitlines() if line.startswith("data: ")]
    return json.loads(json.loads(answers[-1])["result"]["content"][0]["text"])


def _audited_as(session_factory) -> list[str]:
    with session_factory() as session:
        return [row.email for row in session.query(MCPToolCallLog).all()]


def _asking(redirect_uri: str = CLAUDE_REDIRECT_URI, **changed) -> tuple[str, dict]:
    """(verifier, the query an assistant sends a person's browser to the room with)."""
    verifier, challenge = _pkce_pair()
    return verifier, {
        "response_type": "code", "client_id": identity.CLIENT_ID, "redirect_uri": redirect_uri,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "client-state-1", **changed,
    }


def _form_value(page) -> str:
    return re.search(r'name="consent" value="([^"]+)"', page.text).group(1)


def _sign_in_and_open(client, provider, params):
    """Sign in on the way to the consent page, as a browser with no session does."""
    turned_away = client.get("/assistant/authorize", params=params)
    assert turned_away.status_code == 302
    wanted = parse_qs(urlparse(turned_away.headers["location"]).query)["next"][0]
    back = _sign_in(client, provider, next_path=wanted)
    assert back.status_code == 302 and back.headers["location"] == wanted
    return client.get(back.headers["location"])


def _token_for(client, location: str, verifier: str, redirect_uri: str = CLAUDE_REDIRECT_URI):
    return client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": _code_from_redirect(location), "code_verifier": verifier,
        "redirect_uri": redirect_uri, "client_id": identity.CLIENT_ID,
    })


def _proxy_room(session_factory, config, monkeypatch, **mcp):
    """A room behind an identity proxy alone that asked for its MCP server."""
    monkeypatch.setenv("KOBO_MCP_JWT_KEY", base64.b64encode(b"p" * 32).decode())
    private_key, jwk = _generate_jwk()
    cfg = Config.model_validate({
        **config.model_dump(), "iap_audience": AUDIENCE, "operators": ["boss@example.com"],
        "mcp": {"enabled": True, "issuer_base_url": ROOM_URL, **mcp},
    })
    app = create_app(session_factory, config=cfg, iap_jwks_fetcher=_counting_fetcher({"keys": [jwk]}))
    client = TestClient(app, base_url=ROOM_URL, follow_redirects=False)
    return client, {ASSERTION_HEADER: _sign(private_key, email=PROXY_PERSON)}


def _local_room(session_factory, tmp_path, **settings):
    cfg = Config(workdir=tmp_path / "work", allow_unauthenticated=True, home_person=HOME_PERSON, **settings)
    return TestClient(create_app(session_factory, config=cfg), base_url="http://localhost:8080", follow_redirects=False)


def test_the_mcp_mode_follows_how_the_room_knows_a_person(monkeypatch):
    """Gate (authentication): the first row that applies decides who a caller
    of the MCP server is, and a room nothing was said about serves nobody."""
    sign_in = {"issuer": PROVIDER_ISSUER, "client_id": SIGN_IN_CLIENT_ID, "room_url": ROOM_URL}
    external = {"oauth_client_id": "cid", "workspace_domain": "example.com", "issuer_base_url": ROOM_URL}
    proxy = {"enabled": True, "issuer_base_url": ROOM_URL}
    key = {"KOBO_MCP_JWT_KEY": "c2V0"}
    ops = ["boss@example.com"]
    groups = [{"name": "SRE", "kind": "engineering", "okta_group": "sre"}]

    def mode(environ=None, resolver=False, **settings):
        return identity.mode(Config(**settings), environ or {}, resolver_configured=resolver)

    # A config nobody wrote, as the suite builds it by the hundred.
    assert mode() == "off"
    # `enabled: false` wins over every way of being on.
    assert mode(mcp={**external, "enabled": False}, iap_audience=AUDIENCE) == "off"
    assert mode(mcp={"enabled": False}, sign_in=sign_in, operators=ops) == "off"
    assert mode(mcp={"enabled": False}, allow_unauthenticated=True) == "off"
    assert mode(key, mcp={**proxy, "enabled": False}, iap_audience=AUDIENCE) == "off"
    # A sign-in client of the room's own for assistants: as before, whatever else is set.
    assert mode(mcp=external, iap_audience=AUDIENCE) == "external"
    assert mode(mcp=external, sign_in=sign_in, operators=ops) == "external"
    # The room's own sign-in, once its regime has no problems.
    assert mode(sign_in=sign_in, operators=ops) == "session"
    assert mode(sign_in=sign_in, admin_groups=["SRE"], groups=groups, resolver=True) == "session"
    assert mode(sign_in=sign_in, operators=ops, iap_audience=AUDIENCE) == "session"
    assert mode(sign_in=sign_in) == "off"
    assert mode(sign_in=sign_in, operators=ops, groups=groups, resolver=False) == "off"
    # A room with its own sign-in is never handed to the proxy's row.
    assert mode(key, sign_in=sign_in, iap_audience=AUDIENCE, mcp=proxy) == "off"
    # Behind an identity proxy alone: asked for, with all of what it needs.
    assert mode(key, iap_audience=AUDIENCE, mcp=proxy) == "proxy"
    assert mode(key, mcp=proxy) == "off"
    assert mode(key, iap_audience=AUDIENCE, mcp={"issuer_base_url": ROOM_URL}) == "off"
    assert mode(key, iap_audience=AUDIENCE, mcp={"enabled": True}) == "off"
    assert mode({}, iap_audience=AUDIENCE, mcp=proxy) == "off"
    named = {**proxy, "jwt_key_env": "ROOM_OWN_MCP_KEY"}
    assert mode(key, iap_audience=AUDIENCE, mcp=named) == "off"
    assert mode({"ROOM_OWN_MCP_KEY": "c2V0"}, iap_audience=AUDIENCE, mcp=named) == "proxy"
    # No sign-in, said on purpose, in the file or the environment.
    assert mode(allow_unauthenticated=True) == "local"
    assert mode({"KOBO_ALLOW_UNAUTHENTICATED": "1"}) == "local"
    assert mode({"KOBO_ALLOW_UNAUTHENTICATED": "0"}) == "off"
    # Asking for the server does not make a room with no way to know a person serve one.
    assert mode(mcp={"enabled": True, "issuer_base_url": ROOM_URL}) == "off"


def test_a_person_signed_in_to_the_room_allows_their_assistant_and_it_acts_as_them(
    session_factory, sign_in_config
):
    """Gate (authentication): a room with its own sign-in is its own
    authorization server with nothing more configured. A browser with no
    session is sent to sign in and comes back; the page says who the person
    is and what is asking; Allow mints a code for that person; the token it
    buys is one the server verifies; and a tool call and its audit row carry
    the person's address."""
    client, provider = _signed_in_room(session_factory, sign_in_config)
    cfg = client.app.state.config
    assert client.app.state.mcp_mode == "session"
    verifier, params = _asking()

    with client:
        documents = client.get("/.well-known/oauth-authorization-server").json()
        assert documents["issuer"] == ROOM_URL
        assert documents["authorization_endpoint"] == f"{ROOM_URL}/assistant/authorize"
        assert documents["token_endpoint"] == f"{ROOM_URL}/oauth/token"
        assert client.get("/.well-known/oauth-protected-resource/mcp").json() == {
            "resource": f"{ROOM_URL}/mcp", "authorization_servers": [ROOM_URL],
        }
        registered = client.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT_URI]})
        assert registered.json()["client_id"] == "kobo-mcp"
        # The sign-in through a client of the room's own is not this room's.
        assert client.get("/oauth/authorize", params=params).status_code == 404
        # No session: the decision is refused, and the page sends the browser to sign in.
        assert client.post(
            "/assistant/authorize", data={"consent": "x", "decision": "allow"}, headers={"origin": ROOM_URL}
        ).status_code == 401
        assert _rpc(client, "initialize", INITIALIZE).status_code == 401

        page = _sign_in_and_open(client, provider, params)
        assert page.status_code == 200
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert f"<strong>{SESSION_PERSON}</strong>" in page.text
        assert "<strong>claude.ai</strong> is asking to use this room as you." in page.text
        assert ">Allow</button>" in page.text and ">Cancel</button>" in page.text

        allowed = client.post(
            "/assistant/authorize", data={"consent": _form_value(page), "decision": "allow"},
            headers={"origin": ROOM_URL},
        )
        assert allowed.status_code == 303
        location = allowed.headers["location"]
        assert location.startswith(f"{CLAUDE_REDIRECT_URI}?code=") and location.endswith("&state=client-state-1")

        tokens = _token_for(client, location, verifier)
        assert tokens.status_code == 200
        access = tokens.json()["access_token"]
        claims = verify(access, "access_token", "kobo-mcp", key=identity.signing_key_for(cfg))
        assert claims["sub"] == SESSION_PERSON

        bearer = {"Authorization": f"Bearer {access}"}
        assert _rpc(client, "initialize", INITIALIZE, headers=bearer).status_code == 200
        assert _whoami(client, headers=bearer)["email"] == SESSION_PERSON
    assert _audited_as(session_factory) == [SESSION_PERSON]


def test_the_decision_must_come_from_the_rooms_own_page_made_out_to_that_person(
    session_factory, sign_in_config
):
    """Gate (authentication): Allow is a press on the room's own page by the
    person it was shown to. A post that names no origin, a null one or
    another site's mints nothing, and neither does a form value the room did
    not sign or one made out to somebody else. Cancel tells the client no."""
    client, provider = _signed_in_room(session_factory, sign_in_config)
    cfg = client.app.state.config
    _, params = _asking()
    page = _sign_in_and_open(client, provider, params)
    value = _form_value(page)

    def decide(consent=value, decision="allow", **headers):
        return client.post("/assistant/authorize", data={"consent": consent, "decision": decision}, headers=headers)

    for refused in (decide(), decide(origin="null"), decide(origin="https://evil.example.net"),
                    decide(origin=f"{ROOM_URL}.evil.example.net"), decide(origin="http://room.example.com")):
        assert refused.status_code == 403 and "location" not in refused.headers

    assert decide(consent="not-a-form-value", origin=ROOM_URL).status_code == 400
    another = mint(
        "consent", "someone-else@example.com", "kobo-mcp", 600, key=identity.signing_key_for(cfg),
        code_challenge=params["code_challenge"], redirect_uri=CLAUDE_REDIRECT_URI, client_state="s",
    )
    assert decide(consent=another, origin=ROOM_URL).status_code == 403
    # A session cookie is not a form value, though the room signed both.
    cookie = client.cookies.get("__Host-kobo-session")
    assert cookie and decide(consent=cookie, origin=ROOM_URL).status_code == 400

    cancelled = decide(decision="cancel", origin=ROOM_URL)
    assert cancelled.status_code == 303
    assert cancelled.headers["location"] == f"{CLAUDE_REDIRECT_URI}?error=access_denied&state=client-state-1"


def test_a_person_the_directory_no_longer_has_cannot_allow_an_assistant(session_factory, sign_in_config):
    """Gate (authentication): a session is checked against the directory about
    once an hour, so the page asks again at the moment of the decision. A
    person who has gone since they signed in mints nothing."""
    directory = _Directory(True)
    client, provider = _signed_in_room(session_factory, sign_in_config, directory=directory)
    page = _sign_in_and_open(client, provider, _asking()[1])
    directory.answer = False

    refused = client.post(
        "/assistant/authorize", data={"consent": _form_value(page), "decision": "allow"},
        headers={"origin": ROOM_URL},
    )
    assert refused.status_code == 403 and "location" not in refused.headers


def test_an_assistant_is_sent_back_only_where_the_room_allows(session_factory, sign_in_config):
    """Gate (authentication): the code goes to an address the room's settings
    list, or to an app on the person's own machine, and nowhere else. The
    list is exact: no other host, no other scheme, no user name in front."""
    client, provider = _signed_in_room(session_factory, sign_in_config)
    page = _sign_in_and_open(client, provider, _asking()[1])
    assert page.status_code == 200

    for elsewhere in (
        "https://evil.example.net/api/mcp/auth_callback",
        "https://claude.ai.evil.example.net/api/mcp/auth_callback",
        "https://claude.ai@evil.example.net/api/mcp/auth_callback",
        "https://claude.ai/somewhere/else",
        "http://claude.ai/api/mcp/auth_callback",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback#fragment",
        "http://localhost.evil.example.net/cb",
        "http://user@localhost:3334/cb",
        "http://localhost:3334/cb#fragment",
        "file://localhost/etc/passwd",
        "",
    ):
        refused = client.get("/assistant/authorize", params=_asking(elsewhere)[1])
        assert refused.status_code == 400 and "consent" not in refused.text, elsewhere
        assert client.post("/oauth/register", json={"redirect_uris": [elsewhere]}).status_code == 400, elsewhere

    for own_machine in ("http://localhost:3334/cb", "http://127.0.0.1:51000/callback", "http://[::1]:8123/cb"):
        local = client.get("/assistant/authorize", params=_asking(own_machine)[1])
        assert local.status_code == 200, own_machine
        assert "<strong>An app on this computer</strong> is asking to use this room as you." in local.text

    # What the room's settings add is allowed, as exactly as the default is.
    listed = sign_in_config.model_copy(update={"mcp": MCPConfig(redirect_hosts=["assistant.example.com"])})
    assert identity.redirect_allowed(listed, "https://assistant.example.com/any/path?x=1")
    assert not identity.redirect_allowed(listed, "https://sub.assistant.example.com/any/path")
    assert not identity.redirect_allowed(listed, "http://assistant.example.com/any/path")
    assert not identity.redirect_allowed(listed, "https://assistant.example.com:8443/any/path")
    assert not identity.redirect_allowed(listed, CLAUDE_REDIRECT_URI)
    for entry in ("https://assistant.example.com", "*.example.com", "user@assistant.example.com",
                  "assistant.example.com/cb?x=1", "Assistant.example.com", "assistant.example.com:99999", ""):
        with pytest.raises(ValidationError):
            MCPConfig(redirect_hosts=[entry])


def test_a_session_cookie_is_not_an_mcp_token_and_an_mcp_token_is_not_a_session(
    session_factory, sign_in_config, monkeypatch
):
    """Gate (authentication): the room signs both, and neither stands in for
    the other. The MCP key is derived from the session key under a label of
    its own, and where a room sets the two keys to one value the audience
    and the type still keep them apart."""
    from kobo_api import sign_in

    session_key = base64.b64decode(base64.b64encode(b"k" * 32))
    assert identity.signing_key_for(sign_in_config) == identity.derived_key(session_key)
    assert identity.signing_key_for(sign_in_config) != session_key
    assert identity.CLIENT_ID != sign_in._AUDIENCE

    def both_ways():
        client, provider = _signed_in_room(session_factory, sign_in_config)
        cfg = client.app.state.config
        with client:
            assert _sign_in(client, provider).status_code == 302
            cookie = client.cookies.get("__Host-kobo-session")
            assert client.get("/api/whoami").json()["email"] == SESSION_PERSON
            as_token = _rpc(client, "initialize", INITIALIZE, headers={"Authorization": f"Bearer {cookie}"})
            assert as_token.status_code == 401

            access = mint("access_token", SESSION_PERSON, "kobo-mcp", 900, key=identity.signing_key_for(cfg), scope="mcp")
            good = _rpc(client, "initialize", INITIALIZE, headers={"Authorization": f"Bearer {access}"})
            assert good.status_code == 200
            client.cookies.clear()
            client.cookies.set("__Host-kobo-session", access, domain="room.example.com", path="/")
            assert client.get("/api/whoami").status_code == 401

    both_ways()
    # One key for both, which a room may set: the audience and the type remain.
    monkeypatch.setenv("KOBO_MCP_JWT_KEY", base64.b64encode(b"k" * 32).decode())
    assert identity.signing_key_for(sign_in_config) == session_key
    both_ways()


def test_a_restart_signs_no_assistant_out_and_every_replica_agrees(session_factory, sign_in_config, monkeypatch):
    """Integrity: a room with its own sign-in stores no MCP key. The key comes
    from the session key every replica already holds, so a token one process
    minted is good in another, and in the same one after it restarts."""
    first, _ = _signed_in_room(session_factory, sign_in_config)
    access = mint(
        "access_token", SESSION_PERSON, "kobo-mcp", 900,
        key=identity.signing_key_for(first.app.state.config), scope="mcp",
    )
    # A new process: nothing kept in memory, the same environment.
    monkeypatch.setattr(mcp_jwt, "_ephemeral_key", None)
    second, _ = _signed_in_room(session_factory, sign_in_config)
    with second:
        again = _rpc(second, "initialize", INITIALIZE, headers={"Authorization": f"Bearer {access}"})
    assert again.status_code == 200


def test_a_room_whose_sign_in_has_problems_serves_no_assistant_and_says_why(
    session_factory, sign_in_config, caplog
):
    """Gate (authentication): the server comes on by itself only where the
    room's own regime is sound. People who sign in to a room with no
    operators and no admin groups get no MCP server, and one log line says
    so; `mcp.enabled: false` turns it off in a room that would serve one."""
    no_admins = sign_in_config.model_copy(update={"operators": []})
    with caplog.at_level(logging.INFO, logger="kobo_api.mcp.identity"):
        client, _ = _signed_in_room(session_factory, no_admins)
    said = [r for r in caplog.records if r.name == "kobo_api.mcp.identity"]
    assert len(said) == 1 and said[0].levelno == logging.WARNING
    assert "mcp: off" in said[0].getMessage() and "operators and admin_groups are both empty" in said[0].getMessage()

    turned_off = sign_in_config.model_copy(update={"mcp": MCPConfig(enabled=False)})
    off, _ = _signed_in_room(session_factory, turned_off)
    for room in (client, off):
        assert room.app.state.mcp_mode == "off"
        with room:
            assert _rpc(room, "initialize", INITIALIZE).status_code == 404
            assert room.get("/.well-known/oauth-authorization-server").status_code == 404
            assert room.post("/oauth/token", data={"grant_type": "refresh_token"}).status_code == 404
        mounted = {getattr(route, "path", "") for route in room.app.routes}
        assert not {p for p in mounted if p.startswith(("/mcp", "/oauth", "/assistant", "/.well-known"))}


def test_behind_an_identity_proxy_the_person_the_proxy_names_allows_their_assistant(
    session_factory, config, monkeypatch
):
    """Gate (authentication): a room behind an identity proxy alone serves
    assistants when it is asked to, and the person is the one the proxy
    names at the consent page. Without the proxy's word there is no page;
    a decision posted from another site mints nothing."""
    client, proxied = _proxy_room(session_factory, config, monkeypatch)
    assert client.app.state.mcp_mode == "proxy"
    verifier, params = _asking()

    with client:
        assert client.get("/assistant/authorize", params=params).status_code == 401
        page = client.get("/assistant/authorize", params=params, headers=proxied)
        assert page.status_code == 200 and f"<strong>{PROXY_PERSON}</strong>" in page.text
        value = _form_value(page)

        def decide(**headers):
            return client.post(
                "/assistant/authorize", data={"consent": value, "decision": "allow"}, headers=headers
            )

        assert decide(origin=ROOM_URL).status_code == 401
        assert decide(**proxied).status_code == 403
        assert decide(**proxied, origin="https://evil.example.net").status_code == 403
        allowed = decide(**proxied, origin=ROOM_URL)
        assert allowed.status_code == 303

        tokens = _token_for(client, allowed.headers["location"], verifier)
        assert tokens.status_code == 200
        bearer = {"Authorization": f"Bearer {tokens.json()['access_token']}"}
        # The server's own paths carry no word from the proxy: the token is the identity.
        assert _whoami(client, headers=bearer)["email"] == PROXY_PERSON
    assert _audited_as(session_factory) == [PROXY_PERSON]


def test_a_room_with_no_sign_in_serves_its_mcp_server_to_its_own_machine_only(session_factory, tmp_path):
    """Gate (authentication): a room with no sign-in has no token to ask for,
    so what it checks is where a request says it is going and where it says
    it came from. This machine, by any of its names and on any port, is
    answered, plain http included; any other host is refused, and so is a
    page on another site. The list comes from nothing in the room's
    settings: an address the room declares to the outside is not on it."""
    client = _local_room(
        session_factory, tmp_path,
        slack_relay_url="https://slack.example.org", mcp=MCPConfig(issuer_base_url="https://public.example.org"),
    )
    assert client.app.state.mcp_mode == "local"

    def initialize(**headers):
        return _rpc(client, "initialize", INITIALIZE, headers=headers).status_code

    with client:
        # A command-line client names no origin; a packaged install's proxy says plain http.
        assert initialize() == 200
        assert initialize(**{"host": "localhost:8080", "x-forwarded-proto": "http"}) == 200
        for own in ("localhost", "127.0.0.1", "127.0.0.1:9000", "[::1]:8080"):
            assert initialize(host=own) == 200, own
        assert initialize(origin="http://localhost:5173") == 200

        for other in ("public.example.org", "slack.example.org", "kobo.internal:8080", "localhost.evil.example.net",
                      "192.168.1.20:8080"):
            assert initialize(host=other) == 421, other
        for elsewhere in ("https://evil.example.net", "https://public.example.org", "null",
                          "http://localhost.evil.example.net"):
            assert initialize(origin=elsewhere) == 403, elsewhere

        assert _whoami(client)["email"] == HOME_PERSON
    assert _audited_as(session_factory) == [HOME_PERSON]

    # No token, so nothing to get one from.
    mounted = {getattr(route, "path", "") for route in client.app.routes}
    assert not {p for p in mounted if p.startswith(("/oauth", "/assistant", "/.well-known"))}
    assert client.post("/oauth/token", data={"grant_type": "refresh_token"}).status_code == 404


def test_only_a_room_with_no_sign_in_answers_its_mcp_server_over_plain_http(
    session_factory, sign_in_config, tmp_path
):
    """Gate (authentication): the https guard stands for every room that
    mints tokens. The one root it lets through, in the one room that has no
    token to protect, is `/mcp`."""
    signed_in, _ = _signed_in_room(session_factory, sign_in_config)
    with signed_in:
        refused = _rpc(signed_in, "initialize", INITIALIZE, headers=HTTP_PROTO)
    assert refused.status_code == 400 and refused.json() == HTTPS_REQUIRED_BODY

    local = _local_room(session_factory, tmp_path)
    with local:
        assert _rpc(local, "initialize", INITIALIZE, headers=HTTP_PROTO).status_code == 200
        # Only that root: the others have nothing to serve in this room and stay guarded.
        assert local.post("/oauth/token", headers=HTTP_PROTO).status_code == 400
        assert local.post("/slack/relay/x", headers=HTTP_PROTO).status_code == 400


def test_a_page_on_another_site_cannot_change_a_room_with_no_sign_in(session_factory, tmp_path, client):
    """Gate (authentication): a room with no sign-in trusts every caller, so
    it reads where a request that changes something came from. Its own
    pages, a page on this machine and a client that is not a page go on; a
    page on another site is refused, and may not read the room either."""
    room = _local_room(session_factory, tmp_path)

    def change(**headers):
        return room.post("/api/catalogs/refresh", headers=headers).status_code

    assert change(origin="https://evil.example.net") == 403
    assert change(origin="null") == 403
    assert change(origin="http://localhost.evil.example.net") == 403
    for own in ({}, {"origin": "http://localhost:8080"}, {"origin": "http://localhost:5173"},
                {"origin": "http://homeserver:8080", "host": "homeserver:8080"},
                {"origin": "https://room.example.net", "host": "kobo:8100", "x-forwarded-host": "room.example.net"}):
        assert change(**own) != 403, own
    assert room.get("/api/agents", headers={"origin": "https://evil.example.net"}).status_code == 200

    def may_read(origin: str) -> bool:
        asked = room.options("/api/agents", headers={"origin": origin, "access-control-request-method": "GET"})
        return asked.headers.get("access-control-allow-origin") == origin

    assert may_read("http://localhost:5173") and may_read("http://127.0.0.1:8080")
    assert not may_read("https://evil.example.net") and not may_read("http://localhost.evil.example.net")
    answered = room.get("/api/agents", headers={"origin": "https://evil.example.net"})
    assert "access-control-allow-origin" not in answered.headers

    # A room nothing was said about (every other test's room) is as it was.
    assert client.post("/api/catalogs/refresh", headers={"origin": "https://evil.example.net"}).status_code != 403


def test_the_token_and_registration_routes_have_a_speed_bump(client__mcp_oauth):
    """Gate (authentication): anyone can post to the two routes, so each
    address gets so many posts a minute and then a 429; another address is
    not counted against the first."""
    def register(address: str):
        return client__mcp_oauth.post(
            "/oauth/register", json={"redirect_uris": []}, headers={"x-forwarded-for": address}
        ).status_code

    assert [register("203.0.113.5") for _ in range(oauth_as.REGISTER_LIMIT)] == [200] * oauth_as.REGISTER_LIMIT
    assert register("203.0.113.5") == 429
    assert register("203.0.113.6") == 200

    def token(address: str):
        return client__mcp_oauth.post(
            "/oauth/token", data={"grant_type": "nothing"}, headers={"x-forwarded-for": address}
        ).status_code

    assert {token("203.0.113.5") for _ in range(oauth_as.TOKEN_LIMIT)} == {400}
    assert token("203.0.113.5") == 429


def test_slack_is_given_the_address_named_for_it_before_the_mcp_one(tmp_path):
    """Wire shape: the address Slack reaches the room at has a key of its own.
    A room that named it under the MCP server's address before the key
    existed changes nothing; one that sets the new key is read from there."""
    from types import SimpleNamespace

    from kobo_api import admin_integrations, slack_relay
    from kobo_api.org import ORG_KEYS

    asked_on = SimpleNamespace(base_url="http://localhost:8100/")
    old = Config(mcp=MCPConfig(issuer_base_url="https://mcp.example.org"))
    new = Config(mcp=MCPConfig(issuer_base_url="https://mcp.example.org"), slack_relay_url="https://slack.example.org/")
    assert slack_relay.public_base_url(asked_on, old) == "https://mcp.example.org"
    assert slack_relay.public_base_url(asked_on, new) == "https://slack.example.org"
    assert slack_relay.public_base_url(asked_on, Config()) == "http://localhost:8100"

    gateway = SimpleNamespace(serves=lambda: set())

    def link(cfg: Config) -> str:
        return admin_integrations.signing_for(cfg.model_copy(update={"bab_url": "http://bab:8080"}), gateway).room_url

    assert link(old) == "https://mcp.example.org" and link(new) == "https://slack.example.org"
    assert "slack_relay_url" in ORG_KEYS
    with pytest.raises(ValidationError):
        Config(slack_relay_url="http://slack.example.org")
