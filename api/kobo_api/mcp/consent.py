"""The page of the room where a person allows their assistant.

A room that is its own authorization server (`kobo_api.mcp.identity`:
`session`, `proxy`) has no second sign-in to send a person through. It
already knows who is at the browser, the way it knows for every other page:
the room's own session, or the identity proxy in front of it. So the
authorization step is one page of the room:

* `GET /assistant/authorize` checks the client's request exactly as the
  sign-in lane does (`oauth_as.authorize`: the client id, the redirect
  address against `mcp.redirect_hosts`, PKCE S256), then shows who the
  person is and what is asking, with Allow and Cancel. The path is not one
  the room's perimeter exempts, so a person with no session is sent to sign
  in and comes back here.
* `POST /assistant/authorize` takes the decision. It must carry an `Origin`
  header equal to the room's own address, and the signed form value the page
  was given, made out to the same person. Allow mints the single-use
  authorization code and sends the browser back to the client; Cancel sends
  the client `access_denied`.

Everything after the code is `kobo_api.mcp.oauth_as`'s: the token exchange,
PKCE, the rotating refresh families, the directory check on each refresh,
revocation. Nothing here knows which identity provider or which assistant
is involved.
"""

from __future__ import annotations

import html
import logging
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from kobo_api.config import Config
from kobo_api.mcp import identity, oauth_as
from kobo_api.mcp.jwt import TokenError, mint, verify

log = logging.getLogger(__name__)

router = APIRouter()

# The signed form value the page carries from GET to POST: who it was shown
# to and what they were shown. Ten minutes to read one page.
_CONSENT_TYP = "consent"
_CONSENT_TTL_S = 10 * 60

_HEADERS = {
    "Cache-Control": "no-store",
    # Never inside another site's frame, where a press could be borrowed.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin: 0; font: 16px/1.5 system-ui, sans-serif; display: grid; min-height: 100vh; place-items: center; }}
  main {{ max-width: 30rem; padding: 1.5rem; }}
  h1 {{ font-size: 1.25rem; margin: 0 0 0.75rem; }}
  p {{ margin: 0 0 1rem; }}
  form {{ display: flex; gap: 0.75rem; margin-top: 1.5rem; }}
  button {{ font: inherit; padding: 0.5rem 1.25rem; border-radius: 0.5rem; border: 1px solid currentColor; background: none; color: inherit; cursor: pointer; }}
  button.allow {{ background: CanvasText; color: Canvas; border-color: CanvasText; }}
</style>
</head>
<body>
<main>
<h1>{title}</h1>
{body}
</main>
</body>
</html>
"""

TITLE = "Connect an assistant to this room"
ALLOW = "Allow"
CANCEL = "Cancel"


def _page(title: str, paragraphs: list[str], *, form: str = "", status_code: int = 200) -> HTMLResponse:
    """`paragraphs` are already escaped where they carry a value."""
    body = "\n".join(f"<p>{text}</p>" for text in paragraphs) + form
    return HTMLResponse(
        _PAGE.format(title=html.escape(title), body=body), status_code=status_code, headers=_HEADERS
    )


def _cannot(reason: str, status_code: int = 400) -> HTMLResponse:
    return _page(
        "This assistant cannot be connected",
        [html.escape(reason), "Nothing was allowed. You can close this page."],
        status_code=status_code,
    )


def _person(request: Request) -> str | None:
    """Who the room's perimeter says is at the browser: the one attribute
    every gate in the room reads."""
    return getattr(request.state, "iap_email", None) or None


def _origin(url: str) -> str:
    parsed = urlparse(url)
    default = {"https": 443, "http": 80}.get(parsed.scheme)
    try:
        port = parsed.port
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}" + (f":{port}" if port and port != default else "")


def _from_the_room(request: Request, cfg: Config) -> bool:
    """Whether the decision was posted by a page of this room. A browser
    names the origin on every form post, so one that names none, or `null`,
    or another address, is not this page."""
    claimed = request.headers.get("origin")
    room = _origin(identity.base_url(cfg))
    return bool(claimed) and bool(room) and _origin(claimed) == room


@router.get(identity.CONSENT_PATH)
def consent_page(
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
        return _cannot("It asked for something other than an authorization code.")
    if client_id != identity.client_id(cfg):
        return _cannot("It named a client this room does not know.")
    if not identity.redirect_allowed(cfg, redirect_uri):
        return _cannot("It asked to be sent back to an address this room does not allow.")
    if code_challenge_method != "S256" or not code_challenge:
        return _cannot("It did not send the proof this room asks every assistant for (PKCE, S256).")

    email = _person(request)
    if not email:
        return _cannot("The room does not know who you are. Sign in to the room first.", 401)

    consent = mint(
        _CONSENT_TYP,
        email,
        identity.client_id(cfg),
        _CONSENT_TTL_S,
        key=identity.signing_key_for(cfg),
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
        client_state=state,
    )
    form = (
        f'\n<form method="post" action="{identity.CONSENT_PATH}">'
        f'<input type="hidden" name="consent" value="{html.escape(consent, quote=True)}">'
        f'<button class="allow" type="submit" name="decision" value="allow">{ALLOW}</button>'
        f'<button type="submit" name="decision" value="cancel">{CANCEL}</button>'
        "</form>"
    )
    return _page(TITLE, what_the_page_says(email, redirect_uri), form=form)


def what_the_page_says(email: str, redirect_uri: str) -> list[str]:
    """The consent page's paragraphs, escaped."""
    asking = html.escape(identity.redirect_name(redirect_uri))
    return [
        f"You are signed in as <strong>{html.escape(email)}</strong>.",
        f"<strong>{asking}</strong> is asking to use this room as you.",
        (
            "If you allow it, it can do what you can do here: see your agents, change them and talk to them. "
            "It cannot do more than you can."
        ),
        "Allow it only if you have just asked your assistant to connect to this room.",
    ]


@router.post(identity.CONSENT_PATH)
def decide(request: Request, consent: str = Form(""), decision: str = Form("")) -> Response:
    cfg: Config = request.app.state.config

    if not _from_the_room(request, cfg):
        log.warning("mcp consent: refused a decision that did not come from the room's own page")
        return JSONResponse({"error": "this request did not come from the room"}, status_code=403)

    email = _person(request)
    if not email:
        return _cannot("The room does not know who you are. Sign in to the room first.", 401)

    try:
        claims = verify(consent, _CONSENT_TYP, identity.client_id(cfg), key=identity.signing_key_for(cfg))
    except TokenError:
        return _cannot("This page is out of date. Go back to your assistant and connect again.")
    if claims["sub"] != email:
        return _cannot("This page was opened by a different person. Go back to your assistant and connect again.", 403)

    redirect_uri = claims.get("redirect_uri", "")
    # Checked when the page was shown, and again now: the list may have changed.
    if not identity.redirect_allowed(cfg, redirect_uri):
        return _cannot("It asked to be sent back to an address this room does not allow.")
    client_state = claims.get("client_state", "")

    if decision != "allow":
        location = oauth_as.back_to_client(redirect_uri, {"error": "access_denied"}, client_state)
        return RedirectResponse(location, status_code=303)

    # The room's perimeter has just vouched for the person, so a directory
    # that cannot answer does not stop this; one that says they are gone does.
    if oauth_as._still_here(request, email) is False:
        log.warning("mcp consent: refused, the directory no longer has %s", email)
        return _cannot("Your account is no longer active in the directory.", 403)

    code = oauth_as.mint_code(
        cfg, email=email, code_challenge=claims.get("code_challenge", ""), redirect_uri=redirect_uri
    )
    return RedirectResponse(oauth_as.back_to_client(redirect_uri, {"code": code}, client_state), status_code=303)


@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_metadata_for_mcp(request: Request) -> dict:
    """The same document as `/.well-known/oauth-protected-resource`, at the
    address a client builds from the server's own (`/mcp`), which is where
    the server's sign-in challenge points."""
    return oauth_as.protected_resource_metadata(request)
