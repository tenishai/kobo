"""Group membership resolution (access-control arc, Task B1): answers "which
CONFIGURED groups does this email belong to" by asking the directory service
(Okta, today), cached per email, fail-closed.

Fail-closed contract (`GroupResolver.groups_for`): `None` means the resolver
itself failed to get an answer -- an unreachable directory, an auth/server
error, a timeout -- and is DISTINCT from `[]`, which means the directory
answered and this email genuinely belongs to none of the configured groups.
Every caller MUST treat `None` as "grant nothing" (Global Constraints: Okta
unreachable means group-derived visibility vanishes, owner + operator rights
remain; never wider) -- `[]` and `None` must never be collapsed into the same
branch, or a directory outage would silently read as "belongs to nothing"
instead of "couldn't tell", and a caller that grants on `not None` would get
that backwards.

IDP-agnostic seam: `GroupResolver` is a `typing.Protocol`, not a base class,
and names no vendor. `OktaGroupResolver` is the one implementation today; a
future IdP (Google Workspace, Entra ID, ...) is one new class implementing
the same `groups_for` shape -- no change needed to any caller that only ever
depends on the Protocol.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)


@runtime_checkable
class GroupResolver(Protocol):
    def groups_for(self, email: str) -> list[str] | None:
        """CONFIGURED group names `email` currently belongs to.

        `None` means the resolver failed to answer at all (see module
        docstring: fail-closed, callers grant nothing) -- distinct from an
        empty list, a successful "belongs to none of them" answer.
        """
        ...


def _invert_universe(universe: dict[str, list[str]]) -> dict[str, str]:
    """Build the okta-name -> config-name mapping `OktaGroupResolver` tests
    membership against, from the constructor's config-name -> [okta-names]
    input (`Config.groups`/`kobo_api.clients.Clients.real` -- the directory
    splits one human team across several regional groups, so the config
    side is naturally a list; membership only ever needs the reverse
    direction: one Okta group name to the single CONFIG name it backs).

    Raises `ValueError` if the same Okta group name is claimed by two
    DIFFERENT config names -- an ambiguous mapping the old
    dict-keyed-by-config-name shape could silently produce (last write
    wins) but could never even represent once inverted, so it must be
    rejected here instead. The same Okta name appearing twice under the
    SAME config name (a literal duplicate in one entry's list, or the same
    regional group reachable via both `okta_group` and `okta_groups` sugar)
    is not an error -- the second assignment just overwrites the first with
    an identical value.
    """
    inverted: dict[str, str] = {}
    for config_name, okta_names in universe.items():
        for okta_name in okta_names:
            existing = inverted.get(okta_name)
            if existing is not None and existing != config_name:
                raise ValueError(
                    f"okta group {okta_name!r} is claimed by both "
                    f"{existing!r} and {config_name!r} -- a directory group "
                    "can only ever back one room group"
                )
            inverted[okta_name] = config_name
    return inverted


# The directory's words for a person who may no longer sign in. Every other
# status (active, locked out, password expired, not yet activated) is a
# person the company still has.
GONE_STATUSES = frozenset({"DEPROVISIONED", "SUSPENDED"})


class OktaGroupResolver:
    """`GroupResolver` backed by Okta's Users API.

    `GET https://{domain}/api/v1/users/{email}/groups` (email URL-escaped
    into the path -- see `_fetch` below), header `Authorization: SSWS
    {token}`. The response is a JSON list of group objects whose display
    name lives at `profile.name`.

    `universe` (the constructor argument) is CONFIG group name -> LIST of
    Okta group names, matching `Config.groups`/`GroupChoice.okta_groups`
    shape directly (`kobo_api.clients.Clients.real` builds it straight from
    `config.groups`, one list entry per `GroupChoice`, already merged for
    any repeated `name`). Construction inverts this into `self._universe`,
    Okta name -> CONFIG name (`_invert_universe` above) -- that's the
    direction `_fetch` actually needs: for every Okta group the member is
    in, look up the one CONFIG name (if any) it backs. Both the filter
    (only membership in one of these Okta groups counts) and the
    translation (the CONFIG name, not Okta's, is what's returned -- callers
    never see an Okta group name directly) fall out of that single lookup.
    A member of several regional Okta groups that all back the same CONFIG
    name is deduped to that one CONFIG name (see `_fetch`).

    Every failure mode -- non-200 (401/403/500/...), a network error, a
    timeout, a malformed body -- is caught here and answered as `None`;
    nothing this class does ever raises to a caller. Each failure is logged
    (status code and/or a truncated response body, or the exception's
    `repr`) but the token itself is never part of what's logged: it lives
    only in the request's `Authorization` header, which neither an httpx
    exception's message nor a response body ever echoes back.

    Successful answers are cached per email for `ttl_s` seconds (a plain
    dict, `email -> (expires_at, result)`). A failed lookup is cached too,
    but only for the much shorter `failure_ttl_s` floor, in a separate dict
    keyed by email -- a flapping/slow directory would otherwise make every
    group-needing request pay the full HTTP timeout for the whole outage.
    That floor never evicts or shadows a fresh success: `groups_for` only
    ever reaches the failure check (and the network) once a cached success
    is either absent or already past its own TTL, so the two stores can
    never race to overwrite each other's answer. A success once past its
    own TTL is never re-served just because the refetch that would have
    replaced it failed -- fail-closed wins there too. `client` and `now` are
    test seams only (a real `httpx.Client` and `time.time` by default), same
    convention as `kobo_api.github_app.InstallationTokenProvider`.

    `email` is lowercased once at the `groups_for` boundary -- both the
    cache key and the URL path this sends to Okta -- matching the rest of
    the house's convention (`main.py`'s operator checks) that an IAP
    email's case is preserved but an Okta identity is case-insensitive.
    """

    def __init__(
        self,
        domain: str,
        token: str,
        universe: dict[str, list[str]],
        ttl_s: int = 900,
        failure_ttl_s: int = 60,
        client: httpx.Client | None = None,
        now: Callable[[], float] | None = None,
    ):
        self._domain = domain
        self._token = token
        # Inverted at construction (okta name -> config name) -- see
        # `_invert_universe`'s docstring for why, and for the ValueError
        # this raises on a cross-config-name collision.
        self._universe = _invert_universe(universe)
        self._ttl_s = ttl_s
        self._failure_ttl_s = failure_ttl_s
        # A single small JSON GET, not a model roundtrip -- same "quick
        # JSON-API CRUD call" family as HttpxStorageClient (kobo_api.clients),
        # whose 20s/10s-connect default this mirrors: real headroom over
        # httpx's bare 5s, nowhere near the generous timeouts a model call
        # needs.
        self._client = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0))
        self._now = now or time.time
        self._cache: dict[str, tuple[float, list[str]]] = {}
        # Separate from `_cache` on purpose: a failure marker must live
        # beside, never instead of, whatever (possibly stale) success entry
        # is already there -- see the class docstring.
        self._failed_until: dict[str, float] = {}
        # `still_here`'s own answers, kept apart from the group lists: a
        # person the directory no longer has is a 404 on both calls, and
        # only this one reads that as an answer rather than a failure.
        self._standing: dict[str, tuple[float, bool]] = {}
        self._standing_failed_until: dict[str, float] = {}
        # Set by `follow`: the room's own group list when it keeps one
        # (`kobo_api.group_book`), read on every answer so an admin's edit
        # is the next answer and never waits for a restart.
        self._live: Callable[[], dict[str, str] | None] | None = None

    def follow(self, source: Callable[[], dict[str, str] | None]) -> None:
        """Answer from `source` (directory group name -> room group name)
        whenever it has a mapping; None from it means the room keeps no list
        of its own and the mapping this was built with stands."""
        self._live = source

    def still_here(self, email: str) -> bool | None:
        """Whether the directory still has this person as someone who may
        sign in: `GET /api/v1/users/{email}`, same token as the group
        lookup. False for a person it does not know (404) or has
        deactivated or suspended (`GONE_STATUSES`); True for any other
        status; None when it could not say, which a caller must not read
        as either. Cached like the group lists: an answer for `ttl_s`, a
        failure for `failure_ttl_s`."""
        email = email.lower()
        now = self._now()
        cached = self._standing.get(email)
        if cached is not None and cached[0] > now:
            return cached[1]
        failed_until = self._standing_failed_until.get(email)
        if failed_until is not None and failed_until > now:
            return None

        answer = self._fetch_standing(email)
        if answer is None:
            self._standing_failed_until[email] = now + self._failure_ttl_s
        else:
            self._standing[email] = (now + self._ttl_s, answer)
            self._standing_failed_until.pop(email, None)
        return answer

    def _fetch_standing(self, email: str) -> bool | None:
        url = f"https://{self._domain}/api/v1/users/{quote(email, safe='')}"
        try:
            resp = self._client.get(url, headers={"Authorization": f"SSWS {self._token}"})
        except httpx.HTTPError as exc:
            log.warning("directory lookup request failed: %r", exc)
            return None
        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            log.warning("directory lookup failed (%s): %s", resp.status_code, resp.text[:200])
            return None
        try:
            user = resp.json()
        except ValueError as exc:
            log.warning("malformed directory reply: %r", exc)
            return None
        status = user.get("status") if isinstance(user, dict) else None
        if not isinstance(status, str):
            log.warning("directory reply carried no status")
            return None
        return status not in GONE_STATUSES

    def groups_for(self, email: str) -> list[str] | None:
        raw = self.raw_groups_for(email)
        if raw is None:
            return None
        # `self._universe` is Okta name -> CONFIG name (inverted at
        # construction, see `_invert_universe`). A member of several
        # regional Okta groups that all back the same CONFIG name must
        # yield that CONFIG name exactly once -- order-of-first-sight over
        # the response's own order.
        universe = self._live() if self._live is not None else None
        if universe is None:
            universe = self._universe
        config_names: list[str] = []
        for okta_name in raw:
            config_name = universe.get(okta_name)
            if config_name is not None and config_name not in config_names:
                config_names.append(config_name)
        return config_names

    def raw_groups_for(self, email: str) -> list[str] | None:
        """The member's RAW Okta group names, unfiltered by the configured
        universe (reader-role wave, 2026-08-28: `Config.reader_groups`
        names raw directory groups -- a directory group may only back one
        CONFIG group, so a role keyed on a group that already backs one,
        like a lead group inside a team's regional split, could never be
        expressed in CONFIG names). Same cache, same fail-closed None."""
        email = email.lower()
        now = self._now()
        cached = self._cache.get(email)
        if cached is not None:
            expires_at, result = cached
            if expires_at > now:
                return result

        failed_until = self._failed_until.get(email)
        if failed_until is not None and failed_until > now:
            return None

        result = self._fetch(email)
        if result is not None:
            self._cache[email] = (now + self._ttl_s, result)
            self._failed_until.pop(email, None)
        else:
            self._failed_until[email] = now + self._failure_ttl_s
        return result

    def _fetch(self, email: str) -> list[str] | None:
        # Deliberate, explicit percent-encoding of the path segment (rather
        # than relying on however httpx's own URL parser would treat an
        # interpolated raw string) -- an email with a "+" tag
        # (someone+tag@example.com) or other reserved-looking character
        # must land in the path as the literal email Okta expects, not
        # something httpx or an intermediate proxy reinterprets.
        url = f"https://{self._domain}/api/v1/users/{quote(email, safe='')}/groups"
        try:
            resp = self._client.get(url, headers={"Authorization": f"SSWS {self._token}"})
        except httpx.HTTPError as exc:
            # repr(exc) here is safe: an httpx transport exception's message
            # never echoes the request's headers, only method/URL at most --
            # the token (sent only via the Authorization header) never rides
            # along.
            log.warning("group lookup request failed: %r", exc)
            return None

        if resp.status_code != 200:
            log.warning(
                "group lookup failed (%s): %s", resp.status_code, resp.text[:200]
            )
            return None

        try:
            groups = resp.json()
        except ValueError as exc:
            log.warning("malformed group lookup reply: %r (body: %s)", exc, resp.text[:200])
            return None

        if not isinstance(groups, list):
            log.warning("group lookup reply wasn't a list (got %s)", type(groups).__name__)
            return None

        # A list, not a set: response order matters below (`dict.fromkeys`
        # dedups a literal repeat while preserving first-sight order --
        # a set would instead reorder by Python's hash seed, which is not
        # the response order at all).
        okta_names_seen: list[str] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            profile = group.get("profile")
            name = profile.get("name") if isinstance(profile, dict) else None
            if isinstance(name, str):
                okta_names_seen.append(name)
        # Dedup preserving response order; the CONFIG-name translation
        # happens in groups_for -- this cache deliberately holds RAW names
        # so raw_groups_for and groups_for share one fetch and one TTL.
        return list(dict.fromkeys(okta_names_seen))


class OktaAppGroups:
    """The directory groups assigned to one app in Okta: the room's own
    sign-in app, when the room signs people in through the same directory it
    reads groups from. Those groups are who may sign in at all, so they are
    the room's group list (`kobo_api.group_book`).

        GET https://{domain}/api/v1/apps/{app id}/groups?expand=group

    One read, every page of it. `None` means the directory could not say
    (unreachable, refused, a reply that is not the list): the caller keeps
    what it had. A read that stops part way is `None` too, never the pages
    it got, because a short list would read as groups taken away."""

    _MAX_PAGES = 50

    def __init__(self, domain: str, token: str, app_id: str, *, client: httpx.Client | None = None):
        self._domain = domain
        self._token = token
        self._app_id = app_id
        self._client = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0))

    def names(self) -> list[str] | None:
        url: str | None = f"https://{self._domain}/api/v1/apps/{quote(self._app_id, safe='')}/groups"
        params: dict[str, str | int] | None = {"limit": 200, "expand": "group"}
        seen: list[str] = []
        for _ in range(self._MAX_PAGES):
            try:
                resp = self._client.get(url, params=params, headers={"Authorization": f"SSWS {self._token}"})
            except httpx.HTTPError as exc:
                log.warning("app group listing request failed: %r", exc)
                return None
            if resp.status_code != 200:
                log.warning("app group listing failed (%s): %s", resp.status_code, resp.text[:200])
                return None
            try:
                rows = resp.json()
            except ValueError as exc:
                log.warning("malformed app group listing: %r", exc)
                return None
            if not isinstance(rows, list):
                log.warning("app group listing wasn't a list (got %s)", type(rows).__name__)
                return None
            for row in rows:
                group = (row.get("_embedded") or {}).get("group") if isinstance(row, dict) else None
                profile = group.get("profile") if isinstance(group, dict) else None
                name = profile.get("name") if isinstance(profile, dict) else None
                if not (isinstance(name, str) and name):
                    # A row with no name read as "not assigned" would take a
                    # group away from the people in it.
                    log.warning("app group listing held a row with no group name")
                    return None
                seen.append(name)
            # The next page's address carries its own cursor and limit.
            url, params = (resp.links.get("next") or {}).get("url"), None
            if not url:
                return list(dict.fromkeys(seen))
        log.warning("app group listing did not end after %d pages", self._MAX_PAGES)
        return None


class OktaPeopleSearch:
    """A directory-wide person search, answering "which real people match
    this text" (access-tab refinement wave, people search) -- a sibling to
    `OktaGroupResolver` above, sharing its exact client/token/fail-soft
    seam (an `httpx.Client` test seam, `Authorization: SSWS {token}`, every
    failure mode caught and logged without the token ever appearing,
    `search` never raises to a caller) but answering a different question,
    so it is its own class rather than a method bolted onto a resolver
    whose whole shape (a `universe` of CONFIGURED groups) has nothing to do
    with a free-text person search.

    `GET https://{domain}/api/v1/users?q={query}&limit=10`, same header as
    `OktaGroupResolver._fetch`. The response is a JSON list of Okta user
    objects; only three profile fields are ever read out of each --
    `profile.firstName`, `profile.lastName`, `profile.email` -- and the
    result is capped to exactly that: `{"name": "First Last", "email":
    ...}` per person, nothing else about the user (login, status, phone,
    ...) ever leaves this class. An entry with no email is dropped outright
    (email is this room's only usable handle for a person); a missing
    first or last name still yields a trimmed one-part name rather than
    dropping the entry.

    `search` returns `None` on any failure (non-200, a network error, a
    timeout, a malformed body) -- distinct from `[]`, a successful "the
    directory answered, nobody matched" -- same `None`-vs-`[]` contract as
    `OktaGroupResolver.groups_for`, so a caller can tell "directory
    unreachable" from "no results" and answer the two differently (the
    people-search route folds `None` into its own fail-soft `{"people":
    [], "unavailable": true}` shape; a genuine `[]` renders as an honest
    empty result list instead).

    No caching here, deliberately, unlike `OktaGroupResolver`'s per-email
    TTL cache: a typeahead query string is essentially never repeated
    (each keystroke is a fresh `q`), so a cache would only ever hold
    single-use entries -- pure overhead, not a hit rate.
    """

    def __init__(self, domain: str, token: str, *, client: httpx.Client | None = None):
        self._domain = domain
        self._token = token
        # Same "quick JSON-API GET" timeout family as OktaGroupResolver's
        # own client default above.
        self._client = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0))

    def search(self, query: str) -> list[dict] | None:
        url = f"https://{self._domain}/api/v1/users"
        try:
            resp = self._client.get(
                url,
                params={"q": query, "limit": 10},
                headers={"Authorization": f"SSWS {self._token}"},
            )
        except httpx.HTTPError as exc:
            # Same safety note as OktaGroupResolver._fetch: repr(exc) never
            # echoes the request's headers, only method/URL at most -- the
            # token (sent only via the Authorization header) never rides
            # along.
            log.warning("people search request failed: %r", exc)
            return None

        if resp.status_code != 200:
            log.warning(
                "people search failed (%s): %s", resp.status_code, resp.text[:200]
            )
            return None

        try:
            users = resp.json()
        except ValueError as exc:
            log.warning("malformed people search reply: %r (body: %s)", exc, resp.text[:200])
            return None

        if not isinstance(users, list):
            log.warning("people search reply wasn't a list (got %s)", type(users).__name__)
            return None

        people: list[dict] = []
        for user in users:
            if not isinstance(user, dict):
                continue
            profile = user.get("profile")
            if not isinstance(profile, dict):
                continue
            email = profile.get("email")
            if not isinstance(email, str) or not email:
                continue
            first = profile.get("firstName")
            last = profile.get("lastName")
            name_parts = [p for p in (first, last) if isinstance(p, str) and p]
            people.append({"name": " ".join(name_parts), "email": email})
        return people
