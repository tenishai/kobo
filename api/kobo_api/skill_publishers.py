"""Verified skill sources: the publishers' own repositories, for the vendors this room lists.

A skill is **verified** when the room read it from the repository its
publisher keeps it in, and that repository is on the list below. Nothing
else earns the word: not a label in somebody's index, not a copy of a
publisher's skill in another repository, not a repository an admin adds by
hand.

The list is kept to the vendors the room itself names: the kinds of
connection it makes (`admin_integrations`) and the MCP servers it lists by
name (`mcp_vendors`), plus the two model makers whose skills most people
start from. Each row was opened and counted on the date beside `SEED`; the
count is what the room's reader makes of the repository at that date
(`community_skills._read`), so a row that drifts shows as a different number
on the admin Skills page, not as a surprise in an agent.

A row is one repository and the folder in it that holds the skills. What a
person may do with a skill is the row's `terms`:

- `copy`: the repository's licence allows a copy that keeps the licence.
- `notice`: a copy is allowed and has to carry the publisher's notice with
  it, or the licence is stated skill by skill. A skill there with no licence
  of its own that allows copying is listed and linked, not copied.
- `link`: the publisher does not allow copies, or states no licence. The
  skill is listed with a link to it and cannot be added.

`words` are how a skill is matched to a vendor by its name when the
publisher is somebody else: whole words in the skill's id or name, never in
its description (a description names every tool a skill touches, which
doubles the list with skills that are not about the vendor at all).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kobo_api import mcp_vendors

# The room's settings read this module for the sources a room starts with,
# so it brings in nothing of the database until a function here is called.
if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from kobo_api.models import AdminIntegration

COPY, NOTICE, LINK = "copy", "notice", "link"
# The vendor an MCP server's connection is kept under; the server's own name
# is in its spec when the room lists it (`mcp_vendors`).
_MCP_VENDOR = "mcp"
# The states of a connection the room does not have: one that never worked
# and one that was taken away (`admin_store`).
_NOT_CONNECTED = ("failed", "revoked")


@dataclass(frozen=True)
class Publisher:
    """A vendor the room lists: its id (the connection kind, or the listed
    MCP server's id), the name a person reads, and the words a skill's name
    is matched on."""

    id: str
    name: str
    words: tuple[str, ...]


@dataclass(frozen=True)
class Seed:
    """One verified source: `repo` on GitHub, read at its default branch,
    and the folder (`path`) whose folders are the skills. `include` keeps
    the skills whose folder name starts with one of its prefixes. `cap`
    keeps the first so many by name, 0 for all. `apart` names a set large
    enough to be offered by itself: the source is a row of its own on the
    admin Skills page (`offer`), turned on by its own switch and by nothing
    else. `note` is a line a person reads beside the source."""

    vendor: str
    repo: str
    path: str = ""
    terms: str = COPY
    include: tuple[str, ...] = ()
    cap: int = 0
    apart: str = ""
    note: str = ""

    @property
    def spec(self) -> str:
        return f"{self.repo}:{self.path}" if self.path else self.repo

    @property
    def offer(self) -> str:
        """What an admin offers this source under: its vendor, or the set
        it is kept apart as."""
        return f"{self.vendor}-{self.apart}" if self.apart else self.vendor

    @property
    def offer_name(self) -> str:
        name = name_of(self.vendor)
        return f"{name} {self.apart}" if self.apart else name


def _listed(vendor_id: str, *words: str) -> Publisher:
    return Publisher(vendor_id, mcp_vendors.get(vendor_id).name, words or (vendor_id,))


PUBLISHERS: tuple[Publisher, ...] = (
    # The kinds of connection the room makes.
    Publisher("github", "GitHub", ("github", "gh")),
    Publisher("datadog", "Datadog", ("datadog", "dd")),
    Publisher("atlassian", "Atlassian", ("atlassian", "jira", "confluence", "twg")),
    Publisher("okta", "Okta", ("okta",)),
    Publisher("gworkspace", "Google Workspace", ("gws", "gmail", "google-workspace")),
    Publisher("slack", "Slack", ("slack",)),
    Publisher("aws", "AWS", ("aws", "amazon")),
    Publisher("gcp", "Google Cloud", ("gcp", "gcloud", "google-cloud", "gke", "bigquery")),
    Publisher("azure", "Azure", ("azure", "entra")),
    Publisher("amplitude", "Amplitude", ("amplitude",)),
    # The MCP servers the room lists by name.
    _listed("airtable"),
    _listed("apify"),
    _listed("circleci"),
    _listed("cloudflare", "cloudflare", "wrangler"),
    _listed("honeycomb"),
    _listed("hugging-face", "huggingface", "hugging-face", "hf"),
    _listed("linear"),
    _listed("monday"),
    _listed("neon"),
    _listed("notion"),
    _listed("posthog"),
    _listed("postman"),
    _listed("stripe"),
    _listed("supabase"),
    _listed("zapier"),
    # The model makers.
    Publisher("anthropic", "Anthropic", ("anthropic", "claude")),
    Publisher("openai", "OpenAI", ("openai", "codex", "chatgpt")),
)
_BY_ID = {p.id: p for p in PUBLISHERS}

# Opened and counted 2026-12-21. Okta publishes no skills and PostHog's
# plugin carries none, so neither has a row; both still match by name.
# A row with another folder is another source, which a room reads on its
# next read. A change to a row's `include`, `cap` or `terms`, or to a
# publisher's words, changes what a read makes of a repository that has not
# changed: raise `community_skills.LISTING_VERSION` with it.
SEED: tuple[Seed, ...] = (
    Seed("github", "github/github-mcp-server", "pkg/skills/catalog/skills"),                    # 18
    Seed("datadog", "datadog-labs/agent-skills"),                                               # 80
    Seed("atlassian", "atlassian/atlassian-mcp-server", "skills"),                              # 15
    Seed("atlassian", "atlassian/twg-cli", "skills", LINK),                                     # 14
    Seed("gworkspace", "googleworkspace/cli", "skills", include=("gws-",),                      # 44
         note="A community project in Google's organization, not an officially supported Google product."),
    Seed("slack", "slackapi/slack-skills-plugin", "skills"),                                    # 9
    Seed("aws", "aws/agent-toolkit-for-aws", "skills/core-skills", NOTICE),                     # 28
    Seed("gcp", "google/skills", "plugins/cloud/google-cloud-developer/skills"),                # 5
    Seed("gcp", "google/skills", "skills/cloud", apart="products",                              # 217
         note="One skill for each Google Cloud product. A large set, offered with its own switch."),
    Seed("azure", "microsoft/azure-skills", ".github/plugins/azure-skills/skills"),             # 28
    Seed("amplitude", "amplitude/mcp-marketplace", "plugins/amplitude/skills"),                 # 38
    Seed("airtable", "Airtable/skills", "plugins/airtable/skills"),                             # 8
    Seed("apify", "apify/apify-claude-code-plugin", "skills"),                                  # 5
    Seed("apify", "apify/agent-skills", "skills", LINK),                                        # 8
    Seed("circleci", "CircleCI-Public/skills", "plugins/circleci/skills", LINK),                # 9
    Seed("cloudflare", "cloudflare/skills", "skills"),                                          # 25
    Seed("honeycomb", "honeycombio/agent-skills", "honeycomb/skills"),                          # 11
    Seed("hugging-face", "huggingface/skills", "skills"),                                       # 18
    Seed("linear", "linear/gemini-plugin", "skills"),                                           # 1
    Seed("monday", "mondaycom/mcp", "plugins/monday-crm/skills"),                               # 10
    Seed("monday", "mondaycom/skills", "skills"),                                               # 6
    Seed("neon", "neondatabase/agent-skills", "skills"),                                        # 7
    Seed("notion", "makenotion/claude-code-notion-plugin", "skills/notion"),                    # 13
    Seed("notion", "makenotion/skills", "skills"),                                              # 2
    Seed("postman", "postmanlabs/postman-plugin", "skills"),                                    # 20
    Seed("stripe", "stripe/ai", "skills"),                                                      # 11
    Seed("supabase", "supabase/agent-skills", "skills"),                                        # 2
    Seed("zapier", "zapier/mcp", "plugins/zapier/skills"),                                      # 4
    Seed("zapier", "zapier/agent-skills", "skills/workflows"),                                  # 7
    Seed("anthropic", "anthropics/skills", "skills", NOTICE),                                   # 19
    Seed("openai", "openai/skills", "skills/.curated", NOTICE),                                 # 39
)
_SEED_BY_PLACE = {(s.repo.lower(), s.path): s for s in SEED}


def seed_specs() -> list[str]:
    """The verified sources as a room's settings write them."""
    return [s.spec for s in SEED]


def seed_at(repo: str, path: str) -> Seed | None:
    """The verified source that is exactly this repository and folder, or
    None. A repository's name is matched whatever its case, as its host does."""
    return _SEED_BY_PLACE.get((repo.lower(), path))


def name_of(vendor_id: str) -> str:
    known = _BY_ID.get(vendor_id)
    return known.name if known is not None else vendor_id


def names(vendor_ids) -> dict[str, str]:
    """The names a page shows for these vendors, by id."""
    return {v: name_of(v) for v in sorted(set(vendor_ids)) if v}


def _spoken(text: str) -> str:
    """A skill's id or name as words, with a space each side of every one,
    so a whole word (or two in a row) is a substring."""
    return " " + " ".join(re.findall(r"[a-z0-9]+", text.lower())) + " "


_NEEDLES = tuple((p.id, tuple(_spoken(w) for w in p.words)) for p in PUBLISHERS)


def about(skill_id: str, name: str, *, besides: str = "") -> list[str]:
    """The vendors a skill is named for: each whose word is a whole word of
    the skill's id or of its name. `besides` is the skill's own publisher,
    left out because that is said already."""
    texts = (_spoken(skill_id), _spoken(name))
    return [vendor for vendor, needles in _NEEDLES
            if vendor != besides and any(n in t for n in needles for t in texts)]


def of_connection(row: AdminIntegration) -> str:
    """The vendor one of the room's connections is to, as the publishers
    are named: its kind, or for an MCP server the room lists by name, that
    name. "" for a connection to nothing the room lists."""
    vendor = row.vendor
    if vendor == _MCP_VENDOR:
        vendor = str((row.spec or {}).get("catalog") or "")
    return vendor if vendor in _BY_ID else ""


def connected(session: Session) -> list[str]:
    """The vendors this room holds a connection to, by id, in order."""
    from kobo_api.models import AdminIntegration

    rows = session.query(AdminIntegration).filter(AdminIntegration.state.notin_(_NOT_CONNECTED)).all()
    return sorted({v for v in map(of_connection, rows) if v})


def held(session: Session, integrations: list[str], vendors_of: Callable[[], dict[str, str]]) -> list[str]:
    """The vendors behind the connections an agent holds something on.
    `integrations` are the connections' ids as the permission service names
    them. One the room has no row for (an agent's own set of repositories
    under a connection) is looked up in what `vendors_of` answers, the
    service's own account of which vendor each is, asked for only then."""
    from kobo_api.models import AdminIntegration

    out: set[str] = set()
    elsewhere: dict[str, str] | None = None
    for integration in set(integrations):
        row = session.get(AdminIntegration, integration)
        if row is not None:
            vendor = of_connection(row)
        else:
            if elsewhere is None:
                elsewhere = vendors_of()
            vendor = elsewhere.get(integration, "")
        if vendor in _BY_ID:
            out.add(vendor)
    return sorted(out)
