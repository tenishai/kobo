"""A JSON answer the room keeps ready: built once, packed once, checked by its ETag.

Some answers are the same for every caller and change rarely: the skills
catalogue an agent's Skills tab searches, a skill source's entries on the
admin Skills page. Building one per request, and sending all of it each
time, is what made those pages slow. `keep` turns the payload into its bytes,
the same bytes gzipped, and an ETag that is a hash of them; `answer` sends
the packed copy to a browser that takes gzip, and a bare 304 to one that
already holds this version.

The room has no gzip middleware on purpose: it also serves live streams
(chat, the colleagues feed, the MCP server), and a middleware that wraps
every response is one more thing between those and the person reading them.
A route that wants a kept answer says so by calling this, the way the
portrait route does its own caching.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import Response

# Checked against its ETag on every use: a 304 with no body when it has not
# changed. For an answer that changes without its address changing.
CHECKED = "private, no-cache"
# Kept by the browser for good. Only for an address that names one version
# of the answer, so a new version has a new address.
KEPT = "private, max-age=31536000, immutable"


@dataclass(frozen=True)
class Kept:
    """One answer, ready to send. `body` is what `json.loads` reads back."""

    body: bytes
    packed: bytes
    etag: str


def keep(payload: Any) -> Kept:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    # mtime=0: the same payload packs to the same bytes on every instance.
    return Kept(body=body, packed=gzip.compress(body, compresslevel=6, mtime=0),
                etag='"' + hashlib.sha256(body).hexdigest()[:32] + '"')


def _held(request: Request, kept: Kept) -> bool:
    """Whether the caller already holds this version. The packed copy goes
    out under the same tag with `-gzip` before the closing quote, the mark a
    proxy that packs a response adds, so either spelling counts."""
    sent = request.headers.get("if-none-match", "")
    if not sent:
        return False
    plain = kept.etag.strip('"')
    for tag in sent.split(","):
        value = tag.strip().removeprefix("W/").strip('"')
        if value in ("*", plain, f"{plain}-gzip"):
            return True
    return False


def answer(request: Request, kept: Kept, *, cache_control: str = CHECKED) -> Response:
    """`kept` as this caller should get it: nothing but headers when they
    hold it already, packed when they take gzip, plain otherwise."""
    packed = "gzip" in request.headers.get("accept-encoding", "").lower() and len(kept.packed) < len(kept.body)
    headers = {
        "ETag": kept.etag[:-1] + '-gzip"' if packed else kept.etag,
        "Cache-Control": cache_control,
        "Vary": "Accept-Encoding",
    }
    if _held(request, kept):
        return Response(status_code=304, headers=headers)
    if packed:
        headers["Content-Encoding"] = "gzip"
        return Response(kept.packed, media_type="application/json", headers=headers)
    return Response(kept.body, media_type="application/json", headers=headers)
