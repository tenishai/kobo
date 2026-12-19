"""Vendors the Integrations page offers by name.

Any MCP server connects by its address, a named owner and a token (the "MCP
server" tile, `admin_integrations._connect_mcp_server`). That asks an admin
to know the address, and reads as a blank form. For a company whose own
hosted MCP server takes a key a program can hold, the page shows a tile with
the company's name instead: the admin pastes the key and nothing else. Under
the tile it is the same connection, made the same way: the room asks the
server for its tools with the key before it keeps anything, the permission
service keeps the key, and an agent uses a tool only once it is granted.

A vendor is listed here only when all of these hold, each checked against
the vendor's own documentation and its live address (the date is on the row):

- it runs the server itself, at a public HTTPS address;
- the server takes a long-lived key sent as `Authorization: Bearer <key>`,
  so no person has to sign in through a browser for an agent to call it;
- the room does not already connect that vendor its own way (GitHub, Slack,
  Atlassian, Datadog and the clouds have tiles of their own).

A vendor that signs people in only through a browser is left out: an agent
is not a person at a browser. One that wants its key in another header waits
until the permission service can send one.

The row's id is the connection's id, the name of its tools' prefix and the
key of its logo (`ui/src/lib/admin/logos.ts`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

IDENTITY_KEY = "catalog"


@dataclass(frozen=True)
class Vendor:
    id: str
    name: str
    # What an agent can do there, in a few words.
    summary: str
    # The server's whole address, called exactly as written.
    url: str
    # What the vendor calls the key, and where a person makes one.
    token_label: str
    token_help: str
    token_url: str
    # When the address and the sign-in were last checked (YYYY-MM-DD).
    checked: str


_CHECKED = "2026-12-19"

VENDORS: tuple[Vendor, ...] = (
    Vendor(
        id="airtable", name="Airtable", summary="Bases, tables and records.",
        url="https://mcp.airtable.com/mcp", token_label="Personal access token",
        token_help="Make a personal access token in Airtable with the scopes and the bases agents should reach. "
                   "Read-only scopes make a read-only connection. On an enterprise plan it can belong to a service account.",
        token_url="https://airtable.com/create/tokens", checked=_CHECKED),
    Vendor(
        id="apify", name="Apify", summary="Web scrapers and automation actors.",
        url="https://mcp.apify.com", token_label="API token",
        token_help="Copy an API token from the Apify Console, under Settings, API & Integrations.",
        token_url="https://console.apify.com/settings/integrations", checked=_CHECKED),
    Vendor(
        id="circleci", name="CircleCI", summary="Pipelines, builds and test results.",
        url="https://mcp.circleci.com/v1/mcp", token_label="Personal API token",
        token_help="Make a personal API token in CircleCI under User settings, Personal API Tokens. "
                   "It can do what its owner can, and CircleCI ends it within a year.",
        token_url="https://app.circleci.com/settings/user/tokens", checked=_CHECKED),
    Vendor(
        id="cloudflare", name="Cloudflare", summary="Zones, DNS, Workers and the rest of an account.",
        url="https://mcp.cloudflare.com/mcp", token_label="API token",
        token_help="Make an API token in the Cloudflare dashboard with only the permissions agents should have. "
                   "An account token belongs to no person. A token limited to certain IP addresses does not work here.",
        token_url="https://dash.cloudflare.com/profile/api-tokens", checked=_CHECKED),
    Vendor(
        id="honeycomb", name="Honeycomb", summary="Queries, traces, boards and triggers.",
        url="https://mcp.honeycomb.io/mcp", token_label="Management API key: its key ID, a colon, then its secret",
        token_help="A team owner makes a Management API key in Honeycomb under Account, Team Settings, API Keys, with the "
                   "Model Context Protocol and Environments scopes. Paste the key ID and the secret with a colon between "
                   "them. A team on Honeycomb's EU site has another address: connect that one as an MCP server.",
        token_url="https://docs.honeycomb.io/integrations/mcp/configuration-guide", checked=_CHECKED),
    Vendor(
        id="hugging-face", name="Hugging Face", summary="Models, datasets, Spaces and papers.",
        url="https://huggingface.co/mcp", token_label="Access token",
        token_help="Make an access token in your Hugging Face settings. A read token lets agents look things up; "
                   "a write token lets them change what the account owns.",
        token_url="https://huggingface.co/settings/tokens", checked=_CHECKED),
    Vendor(
        id="intercom", name="Intercom", summary="Conversations, contacts and help articles.",
        url="https://mcp.intercom.com/mcp", token_label="Access token",
        token_help="In Intercom's Developer Hub open your app, then Configure, Authentication, and copy its access token. "
                   "This address serves US workspaces; a workspace in Europe connects Intercom's EU address as an MCP server.",
        token_url="https://developers.intercom.com/docs/guides/mcp", checked=_CHECKED),
    Vendor(
        id="linear", name="Linear", summary="Issues, projects and cycles.",
        url="https://mcp.linear.app/mcp", token_label="API key",
        token_help="Make an API key in Linear under Settings, Account, Security & Access. A key with only Read turned on "
                   "makes a read-only connection, and a key can be kept to some teams.",
        token_url="https://linear.app/settings/account/security", checked=_CHECKED),
    Vendor(
        # The company writes its name monday.com; a connection's name takes no dot.
        id="monday", name="Monday", summary="Boards, items and updates on monday.com.",
        url="https://mcp.monday.com/mcp", token_label="Personal API token",
        token_help="Copy a personal API token in monday.com from your profile picture, Developers, My access tokens. "
                   "It can do what its owner can.",
        token_url="https://developer.monday.com/api-reference/docs/mcp-api-token", checked=_CHECKED),
    Vendor(
        id="neon", name="Neon", summary="Postgres projects, branches and queries.",
        url="https://mcp.neon.tech/mcp", token_label="API key",
        token_help="Make an API key in the Neon console under Settings, API keys. An organization's key, or one kept "
                   "to a single project, belongs to no person.",
        token_url="https://console.neon.tech/app/settings/api-keys", checked=_CHECKED),
    Vendor(
        id="notion", name="Notion", summary="Pages, databases and comments.",
        url="https://mcp.notion.com/mcp", token_label="MCP token",
        token_help="A workspace owner makes an MCP token in Notion's developer portal with New MCP token. "
                   "Notion offers this on its Business and Enterprise plans.",
        token_url="https://developers.notion.com/guides/mcp/get-started-with-mcp", checked=_CHECKED),
    Vendor(
        id="posthog", name="PostHog", summary="Product analytics, feature flags and error tracking.",
        url="https://mcp.posthog.com/mcp", token_label="Personal API key",
        token_help="Make a personal API key in PostHog with the MCP Server preset, which keeps it to one project.",
        token_url="https://app.posthog.com/settings/user-api-keys?preset=mcp_server", checked=_CHECKED),
    Vendor(
        id="postman", name="Postman", summary="Collections, workspaces and API specs.",
        url="https://mcp.postman.com/minimal", token_label="API key",
        token_help="Make an API key in Postman under your account settings, API keys. This address is Postman's short "
                   "list of tools for US accounts; its full list and its EU address connect as an MCP server.",
        token_url="https://go.postman.co/settings/me/api-keys", checked=_CHECKED),
    Vendor(
        id="stripe", name="Stripe", summary="Customers, payments, invoices and Stripe's own documentation.",
        url="https://mcp.stripe.com", token_label="Agent API key",
        token_help="In the Stripe dashboard, under API keys, create a secret key and choose the option for giving an AI "
                   "agent access to your account. Give it only the permissions agents need: read permissions make a "
                   "read-only connection.",
        token_url="https://dashboard.stripe.com/apikeys", checked=_CHECKED),
    Vendor(
        id="supabase", name="Supabase", summary="Projects, databases and logs.",
        url="https://mcp.supabase.com/mcp", token_label="Personal access token",
        token_help="Make a personal access token in the Supabase dashboard under Account, Access Tokens. "
                   "It reaches every project its owner can.",
        token_url="https://supabase.com/dashboard/account/tokens", checked=_CHECKED),
    Vendor(
        id="zapier", name="Zapier", summary="The apps and actions you choose in Zapier.",
        url="https://mcp.zapier.com/api/v1/connect", token_label="Connection token",
        token_help="At mcp.zapier.com add an MCP server of the kind Other and pick its tools, then generate a token on "
                   "its Settings tab. Zapier shows the token once.",
        token_url="https://mcp.zapier.com", checked=_CHECKED),
)


class UnknownVendor(ValueError):
    """The name is not one this room lists."""


def rows() -> list[dict[str, str]]:
    """The vendors as the Integrations page shows them, by name."""
    return [asdict(v) for v in sorted(VENDORS, key=lambda v: v.name.lower())]


def get(vendor_id: str) -> Vendor:
    for vendor in VENDORS:
        if vendor.id == vendor_id:
            return vendor
    raise UnknownVendor(f"{vendor_id!r} is not a vendor this room lists; connect it as an MCP server by its address")


def preset(identity: dict[str, str], actor: str) -> tuple[str, str, dict[str, str]]:
    """What a listed vendor fixes about its connection: its name, its address,
    one shared key as the sign-in, and that it keeps its own log (a company's
    hosted service does). The owner is the admin connecting it unless they
    named someone else. Answers the name, the address and the identity the
    connect goes on with."""
    vendor = get(identity[IDENTITY_KEY])
    fixed = {k: v for k, v in identity.items() if k not in ("sign_in", "token_url", "client_id")}
    fixed.setdefault("owner", actor)
    fixed["audit_log"] = "yes"
    return vendor.name, vendor.url, fixed
