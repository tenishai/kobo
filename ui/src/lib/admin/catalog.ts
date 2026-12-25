// The vendors the room knows how to describe when an admin adds an
// integration, each with the credential shape it really uses (Kyle,
// 2026-10-25): AWS is a role the gateway assumes, Google Cloud is the room's
// identity granted once on an organization, or on one project (kobo#390, kobo#405),
// either naming the Vertex AI project, Azure is an app registration that trusts the
// room's identity, granted once on a management group or on one subscription, with no
// secret (2026-12-22; it needs the permission service, so it is not offered with it off),
// the rest are API tokens. Datadog, with the
// permission service on, is a service account the service mints a scoped
// application key per agent from (kobo#322); with it off, a key pair served
// through the gateway (`DATADOG_GATEWAY`).
// Slack and GitHub (kobo#377) connect like every vendor, with one difference: their
// credential is also the room's own. Slack's is the app-configuration token pair the
// room makes agents' Slack apps with; GitHub's is the App behind the room's pull
// requests and agent repositories, and, with the permission service on, the one
// agents borrow narrowed installation tokens from.
// Self-hosted models (kobo#390) is the one kind that is only models: an OpenAI-compatible
// endpoint the person runs, named by them, one row per endpoint; the room probes it and
// serves its models through the model gateway. Nothing is leased.
// Okta (2026-11-16) is an API token and the organization's domain; the gateway serves it
// from tools of its own (no vendor MCP server), all agents sharing the one token.
// Fastly (2026-12-22) is an API token and nothing else: the permission service keeps it and
// serves Fastly from tools of its own (no vendor MCP server), all agents sharing the one
// token. It needs the permission service, so it is not offered with the service off.
// An MCP server (2026-12-02) is any server named by its HTTPS address: a named owner, its
// own audit log, one row per server, and one of three ways the room signs in (kobo#616,
// `MCP_SIGN_INS`): the app behind it issues each agent a short token, trusting the room's
// signed identity or a client id and secret, or every agent shares one fixed token. Amplitude (2026-12-02) is a
// service account, read-only, one connection per data region (kobo#610). Both need the permission service, which keeps the credential
// and leases it, so neither is offered with the service off.
// Wiz (2026-12-22) is the client ID and secret of a "Wiz MCP" integration and the tenant's
// data center. The permission service keeps the pair and signs each call to Wiz's own MCP
// server in with it, read only, so it is not offered with the service off.
// A vendor not on this list is still connectable as "Other" with a token.
export type AuthKind = "token" | "basic_token" | "api_keys" | "aws_role" | "aws_hub" | "aws_spoke" | "gcp_identity" | "gcp_parent" | "azure_parent" | "azure_subscription" | "azure_federated" | "datadog_service_account" | "github_app" | "slack_config_token" | "self_hosted_endpoint" | "okta_token" | "fastly_token" | "google_workspace" | "mcp_server" | "amplitude_service_account" | "wiz_service_account";

export type CatalogField = {
  key: string;
  label: string;
  /** Stored in the secrets service and never shown again. */
  secret: boolean;
  optional?: boolean;
  placeholder?: string;
  /** A text area rather than one line (a PEM key). */
  multiline?: boolean;
  /** One of a fixed few, picked from a list rather than typed. */
  choices?: { value: string; label: string }[];
};

export type CatalogEntry = {
  id: string;
  name: string;
  summary: string;
  auth: AuthKind;
  fields: CatalogField[];
  /** One line on what the fields mean, when the kind is not a token. */
  note?: string;
  /** Placeholder for the vendor's MCP address, when there is a usual one. */
  address?: string;
  /** A vendor the room lists by name: an MCP server whose name, address and sign-in are settled. */
  preset?: McpVendor;
};

/** A vendor whose own MCP server takes a key (`GET /api/admin/integrations/mcp/vendors`). The
 * room keeps the list, so a vendor is added there and nowhere else. */
export type McpVendor = {
  id: string;
  name: string;
  summary: string;
  /** The server's whole address. */
  url: string;
  /** What the vendor calls its key, where a person makes one, and the page for it. */
  token_label: string;
  token_help: string;
  token_url: string;
  checked: string;
};

const TOKEN: CatalogField[] = [{ key: "TOKEN", label: "API token", secret: true }];

/** Atlassian's two credential shapes (kobo, 2026-11-03). `service` is the one that belongs to no person. */
export const ATLASSIAN_KINDS = [
  { id: "service", auth: "token" as AuthKind, label: "A service account (recommended)", tokenLabel: "Service account API key" },
  { id: "user", auth: "basic_token" as AuthKind, label: "A user account", tokenLabel: "API token" },
] as const;
export type AtlassianKind = (typeof ATLASSIAN_KINDS)[number]["id"];

/** The one kind that is only models (kobo#390); a room may hold many rows of it. */
export const SELF_HOSTED = "self-hosted";
export const SELF_HOSTED_AUTH = "self_hosted_endpoint";
export const SELF_HOSTED_SUMMARY = "Models you run yourself, on your own machines or clusters, at an address you give the room.";

/** Any MCP server by its address; a room may hold many rows of it. */
export const MCP_SERVER = "mcp";
export const MCP_SERVER_AUTH = "mcp_server";
/** How an MCP server signs the room in (kobo#616), the one with no secret first. `fields`
 * are the catalogue fields the form asks for; `note` is what the admin should know. */
export const MCP_SIGN_INS = [
  {
    id: "identity", label: "The app issues each agent its own token, trusting this room's identity (recommended)",
    fields: ["owner", "token_url"],
    note: "Nothing secret changes hands. The app's owner adds a rule that trusts this room's identity, shown above, and the app then issues a token for one agent at a time, good for 15 minutes at most. The app's own log names the agent.",
  },
  {
    id: "client_secret", label: "The app issues each agent its own token, for a client id and secret",
    fields: ["owner", "token_url", "client_id", "CLIENT_SECRET"],
    note: "The app's owner makes a client id and secret for this room. The permission service keeps the secret; the app still issues a token for one agent at a time, good for 15 minutes at most, and its own log names the agent.",
  },
  {
    id: "token", label: "One fixed token every agent shares",
    fields: ["owner", "TOKEN"],
    note: "Every agent calls the server with the one token, so make the token a service account's, not a person's. The agent's name rides each call as a header the server can log; it is not signed.",
  },
] as const;
export type McpSignIn = (typeof MCP_SIGN_INS)[number]["id"];
/** Amplitude's data regions: a room holds one connection for each (kobo#610). */
export const AMPLITUDE_REGIONS = ["us", "eu"] as const;
export const AMPLITUDE_AUTH = "amplitude_service_account";
/** Kinds whose credential the permission service keeps and leases: offered only with it on. */
/** Google Workspace: nothing to type; each agent uses its own Google address. */
export const GWORKSPACE_AUTH = "google_workspace";
/** Fastly: one API token, kept by the permission service and used by its own tools. */
export const FASTLY_AUTH = "fastly_token";
/** Wiz: a Wiz MCP integration's client ID and secret, kept by the permission service. */
export const WIZ_AUTH = "wiz_service_account";
/** Azure: a management group, or one subscription. No secret; the permission service signs in. */
export const AZURE_PARENT_AUTH = "azure_parent";
export const AZURE_SUBSCRIPTION_AUTH = "azure_subscription";
export const ACCESS_ONLY = new Set<string>([MCP_SERVER_AUTH, AMPLITUDE_AUTH, GWORKSPACE_AUTH, FASTLY_AUTH, WIZ_AUTH, AZURE_PARENT_AUTH, AZURE_SUBSCRIPTION_AUTH]);

export const CATALOG: CatalogEntry[] = [
  {
    // Two credential shapes, picked on the sheet (ATLASSIAN_KINDS): a service account's API key
    // (auth `token`, the key alone, sent as a Bearer) or a user's email with their API token
    // (auth `basic_token`). The email field is shown only for the second.
    id: "atlassian", name: "Atlassian", summary: "Jira issues and Confluence pages.", auth: "token",
    fields: [
      { key: "email", label: "Email of the account the token belongs to", secret: false, placeholder: "someone@example.com" },
      { key: "TOKEN", label: "API token", secret: true },
    ],
    address: "https://mcp.atlassian.com/v2/mcp",
    note: "An Atlassian admin makes the service account under Directory, Service accounts, gives it Jira and Confluence access like a user, and creates its API key with scopes (Jira and Confluence read and search; Jira write too if agents may write). Scopes are fixed when the key is made, so choose them all then. Turn on API token access for the Rovo MCP server under Rovo in Atlassian administration. The room checks the key with Atlassian before it saves; agents reach Jira and Confluence through the gateway with it, each in its own session, once granted Atlassian on their Access tab. With read and write, an agent granted Write issues can create, edit, comment on and move Jira issues; nothing else writes.",
  },
  {
    id: "datadog", name: "Datadog", summary: "Monitors, dashboards and logs.", auth: "datadog_service_account",
    fields: [
      { key: "service_account_id", label: "Service account id", secret: false, placeholder: "00000000-0000-0000-0000-000000000000" },
      { key: "API_KEY", label: "API key", secret: true },
      { key: "MGMT_APP_KEY", label: "Management application key, scoped to service_account_write", secret: true },
      { key: "site", label: "Site", secret: false, optional: true, placeholder: "datadoghq.com" },
    ],
    note: "Make a service account for the room with a role that holds service_account_write and every Datadog read permission; the room mints a short-lived, scoped application key per agent from it. Agents also reach Datadog's MCP server through the gateway with that key.",
  },
  {
    id: "github", name: "GitHub", summary: "The room's own pull requests and agent repositories; code, issues and pull requests for agents.", auth: "github_app",
    fields: [
      { key: "app_id", label: "App ID", secret: false, placeholder: "123456" },
      { key: "installation_id", label: "Installation ID", secret: false, placeholder: "12345678" },
      { key: "PRIVATE_KEY", label: "Private key (PEM)", secret: true, multiline: true, placeholder: "-----BEGIN RSA PRIVATE KEY-----" },
    ],
    note: "The room's GitHub App. App ID and the private key come from the app's settings page on GitHub (Developer settings, GitHub Apps); the installation ID is the number at the end of the installation's URL under Install App. The room opens its own pull requests with it (skills, tooling) and, with the permission service on, mints each agent a short-lived installation token narrowed to the repositories its owner picks on its Access tab and its level; agents also reach GitHub's MCP server through the gateway with that token. For that the app must hold every permission agents may be granted: metadata, contents, issues, pull requests, actions and checks, with pull requests and contents writable for the Review and Open levels.",
  },
  {
    id: "slack", name: "Slack", summary: "Lets the room create agents' Slack apps.", auth: "slack_config_token",
    fields: [
      { key: "CONFIG_TOKEN", label: "App configuration token", secret: true, placeholder: "xoxe.xoxp-..." },
      { key: "REFRESH_TOKEN", label: "Refresh token", secret: true, placeholder: "xoxe-..." },
    ],
    note: "Both values come from api.slack.com/apps, under Your App Configuration Tokens: generate a token for your workspace and paste the pair. Every Slack app the room creates belongs to the account that generated the token, so use a dedicated kobo account rather than your own: create a Slack user for kobo in your workspace, sign in as it at api.slack.com/apps, generate the token there, and keep its sign-in with the room's operators. The token pair rotates on its own once pasted.",
  },
  {
    id: "gcp", name: "Google Cloud", summary: "An organization, granted once, or one project: resources, settings and the Vertex AI models for the room.", auth: "gcp_parent",
    fields: [
      { key: "parent_resource", label: "Organization", secret: false, placeholder: "organizations/123456789012" },
    ],
    note: "No key. Grant the room's identity the roles the page shows, once on the organization, whose projects then connect by themselves, or on one project. Tick Vertex AI and name the project whose models the room offers.",
  },
  {
    id: "aws", name: "AWS", summary: "An organization: its management account's hub role, then the accounts under it.", auth: "aws_hub",
    fields: [
      { key: "hub_role_arn", label: "Hub role ARN", secret: false, placeholder: "arn:aws:iam::123456789012:role/KoboAccess-Hub" },
    ],
    note: "No access key. The hub role lives in the organization's management account and trusts the room's identity; each member account then gets its own role that the hub assumes.",
  },
  {
    id: "azure", name: "Azure", summary: "A management group, granted once, or one subscription. Read only.", auth: "azure_parent",
    fields: [
      { key: "tenant_id", label: "Directory (tenant) ID", secret: false, placeholder: "00000000-0000-0000-0000-000000000000" },
      { key: "client_id", label: "Application (client) ID", secret: false, placeholder: "00000000-0000-0000-0000-000000000000" },
      { key: "parent_resource", label: "Management group ID", secret: false, placeholder: "example-platform" },
    ],
    note: "No secret. Register an app in Microsoft Entra, add the federated credential the page shows, and assign it Reader on a management group, whose subscriptions you then pick, or on one subscription.",
  },
  {
    id: "wiz", name: "Wiz", summary: "Security issues, vulnerabilities, inventory and cost.", auth: "wiz_service_account",
    fields: [
      { key: "client_id", label: "Client ID", secret: false },
      { key: "CLIENT_SECRET", label: "Client secret", secret: true },
      { key: "data_center", label: "Data center", secret: false, placeholder: "us17" },
    ],
    note: "Four steps in Wiz. 1. Turn on Settings, Tenant, AI Features, Remote MCP Server. 2. Add an integration of the type Wiz MCP: keep its default permissions, leave \"create penetration test findings\" unticked, and limit it to Projects if agents should see only some. 3. Copy its client ID and client secret here, and the data center shown under Tenant Info. 4. If the tenant restricts IP addresses, allow the room's outbound address. The integration only reads, and every agent shares it: Wiz's log shows the integration, the room's audit shows which agent asked. Secret findings, sensitive-data findings, users and roles are never opened to an agent.",
  },
  {
    id: "fastly", name: "Fastly", summary: "Services, TLS, traffic and purges by surrogate key.", auth: "fastly_token",
    fields: TOKEN,
    note: "Make the token in Fastly under Account, API tokens, signed in as a dedicated account rather than a person, with the read-only scope global:read. Add the purge scope, purge_select, only if agents may purge. A token can do whatever its scopes allow, and every agent shares the one token, so leave every other scope off. The room checks the token with Fastly before it saves.",
  },
  {
    id: "okta", name: "Okta", summary: "People, groups and app assignments.", auth: "okta_token",
    fields: [
      { key: "domain", label: "Okta domain", secret: false, placeholder: "example.okta.com" },
      { key: "TOKEN", label: "API token", secret: true },
    ],
    note: "Make the token in Okta's admin console under Security, API, Tokens, signed in as a dedicated admin account rather than a person. A token can do whatever the admin who made it can, and every agent shares it, so give that admin the narrowest role that fits: a read-only admin for lookups, a group membership admin over the groups agents may fill for changes. Okta retires a token nobody has used for 30 days.",
  },
  {
    id: "gworkspace", name: "Google Workspace", summary: "Drive, Docs, Sheets and Slides.", auth: "google_workspace",
    fields: [],
    note: "Nothing to type. Turn on the Drive, Docs, Sheets and Slides APIs in your Google Cloud project first. Each agent gets a Google address of its own, and people share files with it.",
  },
  {
    id: "amplitude", name: "Amplitude", summary: "Product analytics: charts, dashboards and queries.", auth: "amplitude_service_account",
    fields: [
      { key: "client_id", label: "Service account client ID", secret: false },
      { key: "CLIENT_SECRET", label: "Service account client secret", secret: true },
      { key: "region", label: "Data region", secret: false, choices: AMPLITUDE_REGIONS.map((r) => ({ value: r, label: r.toUpperCase() })) },
    ],
    note: "Make the service account in Amplitude's organization settings, in the data region you pick here. Then give it projects, or it sees nothing: in Amplitude, Settings, Members & Groups, tick SA: and its name, Manage Project Access, pick the projects, Viewer. It only reads, and every agent shares it: Amplitude's log shows the service account, the room's audit shows which agent asked. One connection per data region: add Amplitude again for the other.",
  },
  {
    id: MCP_SERVER, name: "MCP server", summary: "Any MCP server, yours or a vendor's, at its HTTPS address.", auth: "mcp_server",
    fields: [
      { key: "owner", label: "Owner's email", secret: false, placeholder: "name@example.com" },
      { key: "token_url", label: "Token address", secret: false, placeholder: "https://tools.example.com/oauth/token" },
      { key: "client_id", label: "Client ID", secret: false },
      { key: "CLIENT_SECRET", label: "Client secret", secret: true },
      { key: "TOKEN", label: "Token the room calls it with", secret: true },
    ],
    note: "The owner is the person who answers for this server.",
  },
  {
    id: SELF_HOSTED, name: "Self-hosted models", summary: SELF_HOSTED_SUMMARY, auth: "self_hosted_endpoint",
    fields: [
      { key: "base_url", label: "Base address", secret: false, placeholder: "http://10.0.0.5 or https://models.example.internal/v1" },
      { key: "api_key", label: "API key", secret: true, optional: true },
      { key: "models", label: "Models it serves, one per line", secret: false, multiline: true, placeholder: "qwen3-32b = Qwen3 32B\nllama-3-70b" },
      { key: "options", label: "Request options for every model", secret: false, optional: true, multiline: true, placeholder: "chat_template_kwargs: {enable_thinking: false}" },
    ],
    note: "The address is the root the server answers /v1/models at; the room adds /v1 when it is missing. On connect the room lists the models there and asks each one you named for a short answer, so an entry nothing stands behind is marked rather than offered. The options block, written as in the example, is sent with every request to every model of this row.",
  },
];

export const OTHER: CatalogEntry = { id: "", name: "", summary: "A vendor not on this list.", auth: "token", fields: TOKEN };

/** Datadog with the permission service off: one key pair served through the gateway. */
export const DATADOG_GATEWAY: CatalogEntry = {
  id: "datadog", name: "Datadog", summary: "Monitors, dashboards and logs.", auth: "api_keys",
  fields: [
    { key: "API_KEY", label: "API key", secret: true },
    { key: "APP_KEY", label: "Application key, from a Datadog service account", secret: true },
  ],
  note: "Make the application key under a service account, not a person, so it outlives them.",
};

/** A kind whose credential only a tool gateway holds itself: a vendor's plain token, a key
 * pair. Atlassian's token is not one: the permission service keeps a service account's key
 * as it keeps a user's email and token. Nor is a vendor with a kind of its own that the
 * permission service serves or carries (Okta, Fastly, Wiz, Azure). */
export function gatewayHolds(c: CatalogEntry): boolean {
  return c.auth === "api_keys" || (c.auth === "token" && c.id !== "atlassian");
}

/** The catalog as this room offers it: Datadog's shape follows whether the permission
 * service is on. Slack and GitHub are offered either way: the room's own needs ride
 * their credential (kobo#377), whatever agents may be granted. `gatewayCredentials` is
 * the room's word on the kinds a tool gateway holds the credential for (`gatewayHolds`):
 * false in a room whose gateway reaches every vendor through the permission service,
 * where nothing could serve one, so they are left out. */
export function catalogFor(accessOn: boolean, gatewayCredentials = true): CatalogEntry[] {
  const all = accessOn ? CATALOG : CATALOG.filter((c) => !ACCESS_ONLY.has(c.auth)).map((c) => (c.id === "datadog" ? DATADOG_GATEWAY : c));
  return gatewayCredentials ? all : all.filter((c) => !gatewayHolds(c));
}

/** A listed vendor as a tile: the MCP server form with everything but the key filled in. */
export function vendorEntry(v: McpVendor): CatalogEntry {
  return {
    id: MCP_SERVER, name: v.name, summary: v.summary, auth: "mcp_server", address: v.url, preset: v,
    fields: [{ key: "TOKEN", label: v.token_label, secret: true }],
    note: v.token_help,
  };
}

/** The mark and the key a tile goes by: a listed vendor's own id, else the entry's. */
export function tileId(c: CatalogEntry): string {
  return c.preset?.id ?? c.id;
}

/** The vendors whose credential is also the room's own (kobo#377). */
export const ROOM_VENDORS = new Set(["slack", "github"]);

/** The vendors whose credential the permission service keeps for itself, handed to it on a
 * save and never read back (api `admin_integrations._keep_credential`): a connected one is
 * saved again from its row. */
export const SAVED_AGAIN = new Set(["atlassian", "okta", "fastly"]);

export function catalogEntry(id: string): CatalogEntry | undefined {
  return CATALOG.find((c) => c.id === id);
}
