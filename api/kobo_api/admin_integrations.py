"""Connecting an integration from the admin panel (design 2026-10-18, Arc 2
step 3): one base credential per vendor, held once by the room, served to
agents through the tool gateway.

A connect does three things, in order, each visible on the card:

1. the row and its audit event (`admin_store.put_integration`), state
   `pending`;
2. the credential to the secrets add-on under the room's own path,
   `apps/kobo/integrations/<id>`, synced into the gateway's namespace as the
   Secret `integration-<id>`; the row keeps only the path (`credential_ref`);
3. a pull request on the gateway's config repository adding the vendor's
   `[[target]]` to `targets.toml`, naming the env variable the Secret must
   feed. The gateway serves the target after that pull request merges and
   the gateway rolls, so the row stays `pending` with the link until then.

Disconnect reverses the three. Rows are the truth; the vault and the repo
are projections, and `state_detail` says how far they have caught up.

Datadog through the permission service (kobo#322, `datadog_service_account`)
takes another road: the service account's keys go into the Kubernetes Secret
`bab-datadog` in the permission service's namespace (`bab_namespace`), which
that service reads from env, the service proves it can mint by creating and
deleting a probe key, and the connection is held there with every Datadog
read permission as the ceiling. Nothing reaches the secrets add-on; a lease
is a scoped application key the service mints per agent. The gateway learns
one thing (kobo#327): a `[[target]]` named `datadog-mcp` for Datadog's hosted
MCP server, `auth_method = "service-headers"` (liminal 0.8.0), whose calls
carry each agent's leased key as the `DD_API_KEY` / `DD_APPLICATION_KEY`
headers and whose catalog fetch uses the gateway's own Datadog env.
With the permission service off, Datadog connects as it always has, a key
pair served through the gateway (`api_keys`).

The gateway learns a target two ways (liminal#222, kobo#327). When the room
holds the gateway's admin plane (`clients.liminal_admin`), a Datadog or
token connect PUTs the target there and it serves at once: the row is
Connected with `spec.gateway = "live"` and no pull request is opened; the
disconnect DELETEs it. A gateway whose admin plane predates targets (before
liminal 0.9.0) answers a plain 404, and the connect falls back to the pull
request above; a gateway that refuses the spec fails the row, since a pull
request would carry the same spec. Rows that went by pull request are
removed by pull request.

Slack and GitHub are the two vendors whose credential is also the room's own
(kobo#377; `kobo_api.room_credentials`). Slack's connection is the
app-configuration token pair the room creates agents' Slack apps with
(`slack_config_token`): no permission service row, no gateway target, held
in the room's own Secret and probed by the same dry-run write the boot probe
does, since a pair the room cannot rotate fails twelve hours later. GitHub's
connection is the App the room's own pull requests and agent repositories
use: `_connect_github` holds it in the room's Secret first, and with the
permission service on goes on to the service's Secret, the probe and the two
MCP targets as before (`spec.room_only` marks a row made without it).
Neither has a "service" row any more; both are added, replaced and removed
like every other connection.

Google Cloud (kobo#390, organization first since kobo#405) is the second
cloud through the permission service and the simplest: no role to create, no
trust to federate. The service's one identity (`GET /identity/gcp`, whatever
account the service reports) is granted the role packs once, on the
organization (`gcp_parent`, the AWS hub's shape: the projects under it the
identity can read connect under it, `register_accounts`), or on one project
(`gcp_identity`). The service probes before anything is written (`POST
/probe/gcp`); the row is held there with the read ceiling, and nothing goes
to the gateway. Either scope may also name the room's Vertex AI project: with
the box ticked the row's spec carries `models = {provider: "vertex_ai",
project, location}` (for an organization row the named project, not the
row's), and the probe lists models in that project at the location, refusing
the connect when it cannot; the room's model gateway reads that spec.
`service_account` (act as a narrower account) is no longer on the sheet but
is still accepted for rows that carry it. A project may name
`change_service_account`, the account its approved changes run as: the
service makes a token for it only for a change a reviewer approved, and never
for a read. It is sent only when named (`_gcp_project_spec`), at connect and,
for a project already connected, by `set_gcp_change_account`.

Self-hosted models (kobo#390, `kobo_api.self_hosted`) is the provider that is
only models: an OpenAI-compatible endpoint the person runs, named by them,
one row per endpoint. The room probes it itself (`GET /v1/models`, then one
tiny chat completion per named model with the row's options) and connects
as long as one model answers, marking the ones that did not on the row;
the key, when there is one, goes into the room's own Secret so the gateway
filler can read it back. Nothing reaches the permission service or the
tool gateway: nothing is leased. Check models runs the probe again.

Bedrock (kobo#390) rides an AWS account row: a direct role (`aws_role`) or a
member account's spoke (`aws_spoke`) connected with the Bedrock box ticked
carries `models = {provider: "bedrock", region, role_arn}`, and the model
gateway, running as the room's identity, assumes that role itself for every
call. The connect probe is the one the role already gets (the permission
service assumes it once); the permission service has no Bedrock read yet,
so the models are registered on the gateway and the first call an agent
makes is the check with AWS. An organization's hub row never carries it:
Bedrock is per account.

Okta (`okta_token`) is the vendor the gateway serves from a handler of its
own, with no vendor MCP server behind it: the room checks the API token with
the organization (`GET /api/v1/users?limit=1`), stores the token and the
domain together in the secrets service, synced to the gateway's namespace as
the Secret `integration-okta` that the handler reads on every call, and
holds the connection in the permission service with the read ceiling (or
both levels, for "read and write"). Nothing is leased and no target is
written: the token is one shared credential, and its admin role in Okta is
the outer wall of what any agent can do with it.

Fastly (`fastly_token`) is served by the permission service alone, from tools
of its own: the room checks the API token with Fastly
(`GET /current_customer`), stores it in the secrets service, and hands it to
the permission service, which keeps it and makes every call with it. Fastly's
API is at one address for every account, so the connection has no host.
Nothing is synced to a gateway and no target is written by the connect: the
target is the one the service's card asks for (`_reconcile_service_targets`).
It needs the permission service, at a version that knows Fastly.

Wiz (`wiz_service_account`) is Wiz's own hosted MCP server, carried by the
permission service: the service tries the client ID and secret of a "Wiz MCP"
integration with Wiz before anything is kept (`POST /probe/wiz`), keeps the
pair, and signs every call it carries in with it and the tenant's data
center. The room stores nothing of the credential. One row, id `wiz`, one
target, `wiz-mcp`, and read only. Every agent's call is the one integration's
at Wiz, so what an agent may call is decided by tool name: each read
permission opens its own area's tools (`gateway_lane.WIZ_AREAS`), a tool no
area names is open to nobody, and the rules go to the service with the
connection (`shares_one_credential`). The pair is leased to the service's
carrier alone, so only a gateway that reaches servers through the service can
serve the connection: a room that names no such gateway is refused before
Wiz is asked anything. It needs the permission service, at a version that
knows Wiz.

Azure (`azure_parent`, `azure_subscription`) is the third cloud, in the shape
Google Cloud has and with no secret anywhere. An admin registers an app in
Microsoft Entra, adds a federated credential that trusts the permission
service's identity (`GET /identity/azure` answers the issuer, the subject and
the audience to type; `azure_setup` shows them) and assigns it Reader on a
management group or on one subscription. The service signs in as the app and
reads what was named before anything is written (`POST /probe/azure`), and a
refusal is the connect's, in the service's own sentence. A management group
is the organization shape (`CLOUD_TREES`, the one Google Cloud's folder or
organization has): a row with no ceiling, whose subscriptions an admin picks
under Check subscriptions (`register_accounts`, `connect_accounts`); one
subscription is a row with the read ceiling. The row keeps the tenant ID, the
application (client) ID and the management group or subscription, none of
them a secret. The service's own tools make every call, so nothing is leased
to a gateway and no target is the connection's own: the target follows the
service's card (`_reconcile_service_targets`), on the gateway that reaches
servers through the service, and a room that names no such gateway is refused
before Azure is asked anything. A row an earlier version saved as
`azure_federated` still lists, and is removed before Azure is added again.

A room that names a second tool gateway (`kobo_api.gateway_pair`) serves from
it every MCP server the permission service carries: the service adds the
connection's credential to each call, so that gateway holds none.
`carried_target` says which targets those are. Atlassian is the one whose
credential the room hands over for it, in either sign-in (`_keep_credential`):
a service account's key goes to the secrets service, for the first gateway,
and to the permission service alone, which sends it as a Bearer; an account's
email and API token go to the secrets service joined and to the permission
service apart, which sends them as Basic. The room cannot read a stored value
back, so a connection made before that is handed over when it is saved again.

A room that names only that second gateway (`gateway_credentials_on` is
false) has nothing to serve a connection whose credential only the first
gateway reads: a plain token for a vendor the room has no kind of its own
for, a key pair (`gateway_holds`). A connect of one is refused before anything
is stored, with what to do in its place, and the Integrations page is told
not to offer them.

A connection every agent signs in to with one credential (`shares_one_credential`:
Atlassian, and an MCP server connected with a single token) also tells the
permission service which permissions open which of its tools
(`spec.tool_rules`), so the service decides each call it carries the way the
gateway does. The rules are read off the connection's gateway target and the
lanes (`gateway_lane.tool_rules`) and sent with every put of the connection
(`service_spec`). The pass that fills in missing targets also keeps them
current (`reconcile_targets`): it reads what the service lists for each such
connection and writes the rules again, alone, where they differ.

Where the permission service carries a vendor's server it can also sign what
an agent writes there: a room that names agentgateway, for GitHub's write
target and for Atlassian's target, in either sign-in
(`service_carries`). The room sends such a connection `spec.sign`
(`sign_rules`), the text the service puts in front of a comment, a review, a
new pull request, a new issue. A connection counts as signed (`signs_writes`)
once the service is known to hold those rules: its listing answers them, or
its answer to a write of them does. The pass keeps that record
(`_reconcile_rules`, the `SIGNED_KEY` setting), so every process reads one
answer. For a signed connection the target opens the vendor's own tools for
those writes at the level that earns them, and the first gateway's two
signing handlers are left out of a room-written agent's lanes
(`gateway_lane.SUPERSEDED_HANDLERS`). Until then the target, the lanes and
the grants are the ones a room on the first gateway has, which is where a
room in front of a permission service that lists no rules stays. The room is
told once, at boot, whether and where the service carries
(`configure_signing`). A room whose vendor servers are on the first gateway
is told nothing, and builds what it always built.

The permission service can also serve tools itself, as MCP servers of its
own (`BabClient.tool_cards`: one card per toolset, in the shape of a gateway
handler's card, with the path it answers on). Such a toolset is a target too,
built from its card and nothing else (`service_target_spec`), on the gateway
that reaches servers through the service, under the toolset's own name. The
pass owes it while a connection of the card's vendor is applied, keeps its
scopes the card's, and takes it away when the service lists the card no more
(`reconcile_targets`). The first gateway has a handler of the same name, so
it is never given one.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from . import (
    admin_store,
    cloud_access,
    gateway_lane,
    mcp_vendors,
    model_providers,
    room_credentials,
    room_services,
    self_hosted,
)
from . import bab as bab_mod
from .agent_env import require_our_branch
from .clients import ClientError, Clients, GitHubClient
from .config import SHARED_GROUP, Config
from .liminal_admin import (
    SERVICE_PATH,
    TargetNotFound,
    older_target_spec,
    targets_unsupported,
)
from .models import AdminIntegration
from .steps import first_gateway_on, tool_gateway_on

log = logging.getLogger(__name__)

ROOM_APP = "kobo"
TARGETS_FILE = "targets.toml"
# An AWS account is operator config for the gateway's `aws` handler, not a
# target: `[tool_extras."aws.roles".<id>]` in the trust registry.
REGISTRY_FILE = "registry.toml"
AWS_ROLES_TABLE = "aws.roles"
BRANCH_PREFIX = "kobo/integration-"
# An add and a removal of the same target are different pull requests on different
# branches; opening one closes the other if it is still open.
REMOVE_SUFFIX = "-remove"
SECRET_KEY = "TOKEN"
# An account's email and API token sent together as Basic auth (kobo, 2026-11-02): Atlassian's
# MCP server takes a user's API token only this way (a plain Bearer is for its service-account
# keys). The email is a plain identity field; the stored secret is the joined `email:token`
# the gateway's basic scheme sends; the room checks the pair with the vendor's server, the way
# the gateway will, before anything is stored.
BASIC_AUTH = "basic_token"
BASIC_USER_KEY = "email"
TOKEN_AUTHS = ("token", BASIC_AUTH)
BASIC_PROBE_TIMEOUT_S = 15.0
# The room and its gateway call an MCP server at exactly the address a connection names: nothing
# is added to it and nothing is taken off (`mcp_url`, tenishai/kobo#672). A row written before
# that holds its address without this ending, because the gateway's client used to add it.
MCP_SUFFIX = "/mcp"
# What a token vendor's target needs beyond the credential, by vendor. Atlassian's server keeps an
# Mcp-Session-Id per client, so each agent gets its own upstream session over the shared credential;
# its v2 endpoint (https://mcp.atlassian.com/v2, the one that serves the Jira and Confluence tools
# to an API token; v1 serves only the Teamwork Graph four) also lists tools that create, edit,
# transition and delete. Those sit behind scopes of their own: the Jira writing four behind the one
# the `atlassian_jira_issues_write` permission opens (gateway_lane.TARGET_PERMISSION_LANES, 2026-11-03),
# the Confluence writing two behind a scope no lane grants yet, and the generic executors and the
# graph writers behind one no lane will ever grant. The read tools stay under the lane's
# `required_scope`, and the shared credential is the outer wall for all of them.
ATLASSIAN_VENDOR = "atlassian"
ATLASSIAN_JIRA_WRITE_SCOPE = "atlassian:jira-write"
ATLASSIAN_CONFLUENCE_WRITE_SCOPE = "atlassian:confluence-write"
ATLASSIAN_NEVER_SCOPE = "atlassian:never"
ATLASSIAN_JIRA_WRITE_TOOLS: tuple[str, ...] = ("editJiraIssue", "transitionJiraIssue")
ATLASSIAN_CONFLUENCE_WRITE_TOOLS: tuple[str, ...] = ("createConfluenceContent", "updateConfluenceContent")
# The vendor's tools that write words a person reads in Jira (a new issue, a comment) are closed
# on the first gateway (2026-11-08): those writes go through its `jira-write` handler, which signs
# each with the agent's name, so a Jira page tells agents apart. The field tools (edit, transition)
# stay under the writing scope. Where the permission service signs (`signs_writes`) the two
# tools in `ATLASSIAN_SIGNED_TOOLS` sit behind the writing scope instead (`target_spec`).
ATLASSIAN_NEVER_TOOLS: tuple[str, ...] = ("createJiraIssue", "addOrEditJiraIssueComment",
                                          "executeWrite", "executeDestructive", "addGraphContext", "addTeamworkGraphContext")
ATLASSIAN_SIGNED_TOOLS: tuple[str, ...] = ("createJiraIssue", "addOrEditJiraIssueComment")
ATLASSIAN_WRITE_TOOLS: tuple[str, ...] = ATLASSIAN_JIRA_WRITE_TOOLS + ATLASSIAN_CONFLUENCE_WRITE_TOOLS + ATLASSIAN_NEVER_TOOLS
TARGET_EXTRAS: dict[str, dict[str, Any]] = {
    ATLASSIAN_VENDOR: {"session": "per-persona", "tool_scopes": {
        **dict.fromkeys(ATLASSIAN_JIRA_WRITE_TOOLS, ATLASSIAN_JIRA_WRITE_SCOPE),
        **dict.fromkeys(ATLASSIAN_CONFLUENCE_WRITE_TOOLS, ATLASSIAN_CONFLUENCE_WRITE_SCOPE),
        **dict.fromkeys(ATLASSIAN_NEVER_TOOLS, ATLASSIAN_NEVER_SCOPE),
    }},
}

# How the gateway reaches a vendor (Kyle, 2026-10-25: AWS is a role, not a
# key; GCP is workload identity or a scoped service account; the API-token
# vendors are tokens). `identity` fields are plain values the gateway reads
# from its config; `secrets` are stored in the secrets service and reach the
# gateway as env vars named `secret_env(id, key)`. A kind with no secret
# stores nothing: the gateway's own cloud identity does the work.
AUTH_KINDS = {
    "token": "one bearer token",
    BASIC_AUTH: "an account's email and API token, sent together as Basic auth",
    "api_keys": "one or more named keys",
    "aws_role": "an IAM role the room assumes directly",
    # Hub and spoke (permission service on): one hub role per AWS organization, in its
    # management account, that the room assumes; one spoke role per member account that
    # the hub assumes with an external id. Never an assume across organizations.
    "aws_hub": "an AWS organization: the hub role in its management account",
    "aws_spoke": "an AWS account under a connected organization: the role its hub assumes",
    # Google Cloud (kobo#390): the permission service's own identity, granted the role pack
    # directly on a project (optionally acting as a narrower service account there), or on
    # a folder or organization whose readable projects then connect under it.
    "gcp_identity": "a Google Cloud project the permission service's identity is granted on",
    "gcp_parent": "a Google Cloud organization (or folder): the projects under it the identity can read connect under it, and it may name the Vertex AI project",
    # Azure (2026-12-22): an app registration whose federated credential trusts the permission
    # service's identity, assigned Reader on a management group, whose subscriptions are then
    # picked under it, or on one subscription. No secret anywhere.
    "azure_parent": "an Azure management group: the subscriptions under it are picked and connect under it",
    "azure_subscription": "an Azure subscription the permission service reads as an app registration that trusts its identity",
    # The kind an earlier version saved Azure with: a row of it still lists, and a new
    # connection is one of the two above.
    "azure_federated": "an Azure app registration as an earlier version saved it",
    # Datadog through the permission service (kobo#322): the room holds the service
    # account's API key and a management application key (scoped to
    # service_account_write) for the service, which mints a scoped key per agent.
    "datadog_service_account": "a Datadog service account the permission service mints scoped application keys from",
    # GitHub (kobo#338, kobo#377): the room's GitHub App, held by the room for its own
    # pull requests and agent repositories; with the permission service on it also
    # mints an installation token per agent, narrowed to the granted level and the
    # agent's own repository set (kobo#365: a child integration under this connection,
    # written from the agent's Access tab).
    "github_app": "the room's GitHub App; with the permission service on, agents borrow narrowed installation tokens from it",
    # Self-hosted models (kobo#390): an OpenAI-compatible endpoint the person runs, with an
    # optional key held in the room's own Secret. Only models; nothing is leased.
    self_hosted.AUTH: "an OpenAI-compatible endpoint you run yourself, serving the models you name",
    # Slack (kobo#377): the app-configuration token pair the room creates agents' Slack
    # apps with. The room's own; never leased, never a gateway target.
    "slack_config_token": "the app-configuration token pair the room makes agents' Slack apps with",
    # Okta (2026-11-16): an API token and the organization's domain. The gateway's own
    # `okta` handler reads the pair from a Secret; no vendor MCP server, nothing leased.
    "okta_token": "an Okta API token and the organization's domain, read by the gateway's own Okta tools",
    # Fastly (2026-12-22): an API token and nothing else. The permission service keeps it and
    # serves Fastly from tools of its own; no vendor MCP server, nothing leased to a gateway.
    "fastly_token": "a Fastly API token, kept by the permission service and used by its own Fastly tools",
    # Google Workspace (2026-12-11): nothing to type. The permission service leases each agent
    # a token for the agent's own Google address, and the gateway's own tools call Google with
    # it, so what an agent opens is what people share with that address.
    "google_workspace": "each agent's own Google address, which people share files with; nothing to type",
    # Any MCP server (2026-12-02): its HTTPS address and one bearer token for the room, kept
    # by the permission service and leased to each agent's call. The connection names an
    # owner and says the server keeps its own audit log; nothing connects without both.
    "mcp_server": "an MCP server you name by its HTTPS address, with one token for the room and a named owner",
    # Amplitude (2026-12-02): a service account (client id and secret) the permission service
    # exchanges for a short-lived token per agent. Read-only at the vendor.
    "amplitude_service_account": "an Amplitude service account the permission service exchanges for short-lived read tokens",
    # Wiz (2026-12-22): the client ID and secret of a "Wiz MCP" integration and the tenant's data
    # center. The permission service keeps the pair and signs each call to Wiz's hosted MCP
    # server in with it; nothing is leased to a gateway and the room stores no secret.
    "wiz_service_account": "a Wiz MCP integration's client ID and secret, kept by the permission service, which "
                           "signs each call to Wiz's MCP server in with them",
}
DATADOG_AUTH = "datadog_service_account"
DATADOG_VENDOR = "datadog"
GITHUB_AUTH = room_credentials.GITHUB_AUTH
SLACK_AUTH = room_credentials.SLACK_AUTH
GITHUB_SECRET = room_credentials.BAB_GITHUB_SECRET
# GitHub's hosted MCP server, at its whole address. Read lanes send
# X-MCP-Readonly on every request (the server only honours it per request, not
# per session). The server refuses an unauthenticated initialize and wants the
# credential on Authorization, which liminal's catalog_headers_env may not set,
# so the catalog fetch names a catalog token provider the gateway registers
# (liminal 0.9.2): the gateway mints its own App installation token before
# every fetch, and nobody stores or rotates a long-lived token for it.
GITHUB_MCP_ADDRESS = "https://api.githubcopilot.com/mcp"
GITHUB_MCP_SCOPE = "github:read"
GITHUB_MCP_CATALOG_PROVIDER = "github-app"
# The second target per GitHub connection (kobo#365): the same server without the
# read-only header, open to an agent granted Review pull requests (`github:review`);
# the tools that create branches, commits, pull requests and issues want the scope
# Open pull requests carries (`github:write`), and merge and delete want one no lane
# ever grants, so the gateway refuses them whatever the token could do.
MCP_WRITE_TARGET_SUFFIX = "-mcp-write"
GITHUB_MCP_WRITE_SCOPE = "github:review"
GITHUB_WRITE_SCOPE = "github:write"
GITHUB_NEVER_SCOPE = "github:never"
# Tool names as GitHub's hosted server lists them (read live 2026-11-06). The
# tools that carry prose a person reads (comments, reviews, the body and title
# of a new pull request) are closed here on purpose: the agent makes those
# through the gateway's own `github-write` handler, which signs each one with
# the agent's name and portrait, since GitHub shows the room's App as the
# author of everything an installation token writes. Repository creation and
# forking, issue writes and Copilot requests are no level the room grants.
# Where the permission service signs (`signs_writes`) three of the prose
# tools open instead (`github_write_target_spec`): the two in
# `GITHUB_SIGNED_REVIEW_TOOLS` at the Review level, `GITHUB_SIGNED_OPEN_TOOL`
# at Open pull requests.
GITHUB_WRITE_TOOL_SCOPES: dict[str, str] = {
    **dict.fromkeys((
        "create_branch", "create_or_update_file", "push_files", "update_pull_request",
        "update_pull_request_branch",
    ), GITHUB_WRITE_SCOPE),
    **dict.fromkeys((
        "merge_pull_request", "delete_file", "create_repository", "fork_repository", "issue_write",
        "sub_issue_write", "request_copilot_review", "create_pull_request", "add_issue_comment",
        "add_comment_to_pending_review", "add_reply_to_pull_request_comment", "update_issue_comment",
        "pull_request_review_write",
    ), GITHUB_NEVER_SCOPE),
}
GITHUB_SIGNED_REVIEW_TOOLS: tuple[str, ...] = ("add_issue_comment", "pull_request_review_write")
GITHUB_SIGNED_OPEN_TOOL = "create_pull_request"
# The setting that names the connections the permission service is known to hold the room's
# sign rules for, with the rules it holds: `{"connections": {id: sign}}`. Written by the
# reconcile pass alone (`_reconcile_rules`), never by a person.
SIGNED_KEY = "service.signs"
# What the permission service puts in front of an agent's words where it carries the vendor's
# server (`spec.sign`, built by `sign_rules`). The wording is the one the first gateway's two
# signing handlers write (`github-write` and `jira-write`), which these rules stand in for, so a
# page reads the same whichever way an agent's words reached it. `{agent}` is the service's to
# fill in, with the name of the agent whose call it is; `{org}` and `{room}` are filled in here.
# GitHub: the agent's portrait (its own `bundle/avatar.png`, which GitHub serves to anyone who
# may see the agent's repository), its name in bold, a rule. Jira shows no image a browser
# cannot fetch with the page's own session, so its signature is one line of text and a rule,
# with a link to the agent's page when the room knows its own address.
SIGN = "sign"
SIGN_NAME_PREFIX = "[{agent}] "
GITHUB_SIGN_PORTRAIT = ('<img src="https://github.com/{org}/agent-{agent}/raw/main/bundle/avatar.png" '
                        'width="40" align="left" alt="{agent}">\n\n')
GITHUB_SIGN_NAME = '**{agent}** · room agent\n\n<br clear="all">\n\n---\n\n'
JIRA_SIGN_NAME = "🤖 **{agent}** · room agent"
JIRA_SIGN_LINK = " · [open in the room]({room}/#/agents/{agent})"
JIRA_SIGN_RULE = "\n\n---\n\n"
# The signature is Markdown, so a signed call is made to say its text is.
JIRA_SIGN_FORMAT = "markdown"
GITHUB_PRIVATE_KEY_FIELD = "PRIVATE_KEY"
_DIGITS = re.compile(r"^\d+$")
# How long a connect waits for the permission service to see the Secret it just wrote
# (a mounted Secret takes the kubelet up to about a minute to appear in the pod).
DATADOG_PROBE_TRIES = 12
DATADOG_PROBE_PAUSE_S = 5.0
_sleep = time.sleep
DATADOG_SECRET = "bab-datadog"
DATADOG_SECRET_KEYS = ("API_KEY", "MGMT_APP_KEY")
DATADOG_DEFAULT_SITE = "datadoghq.com"
DATADOG_SITES = frozenset({
    "datadoghq.com", "us3.datadoghq.com", "us5.datadoghq.com", "datadoghq.eu",
    "ap1.datadoghq.com", "ap2.datadoghq.com", "ddog-gov.com",
})
# A vendor's MCP server is its own target on the gateway, named after the
# integration with this suffix: the gateway's resolver leases the integration
# `datadog` for a call on `datadog-mcp` (liminal 0.8.0, the `-mcp` rule).
MCP_TARGET_SUFFIX = "-mcp"
DATADOG_MCP_SCOPE = "datadog:read"
# Header on the call -> key in the leased credentials dict the permission
# service hands the gateway ({DD_API_KEY, DD_APP_KEY, DD_SITE}); the catalog
# fetch reads the same two headers from the gateway pod's env.
DATADOG_MCP_HEADERS = (("DD_API_KEY", "DD_API_KEY"), ("DD_APPLICATION_KEY", "DD_APP_KEY"))
# `spec.gateway` on a row whose target the admin plane holds live (no pull request).
GATEWAY_LIVE = "live"
_AWS_ACCOUNT_ID = re.compile(r"^\d{12}$")
_AWS_ROLE_ARN = re.compile(r"^arn:aws:iam::\d{12}:role/[\w+=,.@/-]+$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
GCP_AUTH = "gcp_identity"
GCP_PARENT_AUTH = "gcp_parent"
GCP_AUTHS = frozenset({GCP_AUTH, GCP_PARENT_AUTH})
# A project id as Google issues them: 6 to 30 characters, lowercase letter first, letters,
# digits and hyphens, no trailing hyphen. A parent is `folders/<number>` or `organizations/<number>`.
_GCP_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
# A Google Cloud service account's email, as the permission service reads one.
_GCP_SERVICE_ACCOUNT = re.compile(r"^[\w.+-]+@[\w.-]+\.gserviceaccount\.com$")
# The key of a Google Cloud project's settings, here and in the permission service, that names
# the service account its approved changes run as. Reads never use it.
GCP_CHANGE_ACCOUNT = "change_service_account"
GCP_CHANGE_ACCOUNT_WRONG = ("the service account for changes must be a service account's email address, such as "
                            "changes@my-project-1234.iam.gserviceaccount.com")
_GCP_PARENT = re.compile(r"^(folders|organizations)/\d+$")
# A Vertex AI location: `global` or a region (`us-east5`, `europe-west4`).
_GCP_LOCATION = re.compile(r"^(global|[a-z]+-[a-z]+\d+)$")
# The one model provider a Google Cloud row offers the room (kobo#390), and where its
# models are served from unless the person says otherwise: `global` (owner ruling, kobo#405).
MODELS_PROVIDER_VERTEX = "vertex_ai"
VERTEX_GLOBAL = "global"
VERTEX_DEFAULT_LOCATION = VERTEX_GLOBAL
SELF_HOSTED_AUTH = self_hosted.AUTH
# Bedrock through an AWS account (kobo#390): the kinds that may carry it (per
# account, never the organization's hub) and what a region looks like.
# Okta: the kind, the vendor (also the row id, so the synced Secret is the one the gateway
# mounts), the key the domain is stored under beside the token, and what a domain looks
# like. The gateway's handler holds the same pattern and calls no other host.
OKTA_AUTH = "okta_token"
OKTA_VENDOR = "okta"
OKTA_DOMAIN_KEY = "DOMAIN"
_OKTA_DOMAIN = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\.(?:okta|oktapreview|okta-emea)\.com$")
# Google Workspace: Drive, Docs, Sheets and Slides. The connection holds no credential; the
# permission service answers the pattern of the agents' Google addresses (`{agent}` standing
# for a name), and the row keeps it so an agent's page can show its own.
GWORKSPACE_AUTH = "google_workspace"
GWORKSPACE_VENDOR = "gworkspace"
GWORKSPACE_PATTERN_KEY = "address_pattern"
# Fastly: the kind, the vendor (also the row id) and the one address its API has for every
# account, which is where the connect check goes and nowhere else.
FASTLY_AUTH = "fastly_token"
FASTLY_VENDOR = "fastly"
FASTLY_API = "https://api.fastly.com"
# Azure: the vendor, the two kinds (one subscription; a management group, the parent shape
# Google Cloud has), the kind an earlier version saved, and what its ids look like. A tenant,
# an application (client) and a subscription are each a GUID; a management group's ID is at
# most 90 letters, digits and - _ ( ) . with no / in it, the shape the permission service holds
# it to as well.
AZURE_VENDOR = "azure"
AZURE_AUTH = "azure_subscription"
AZURE_PARENT_AUTH = "azure_parent"
AZURE_AUTHS = frozenset({AZURE_AUTH, AZURE_PARENT_AUTH})
AZURE_LEGACY_AUTH = "azure_federated"
_AZURE_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_AZURE_GROUP = re.compile(r"^[A-Za-z0-9_()-]([A-Za-z0-9_().-]{0,88}[A-Za-z0-9_()-])?$")
AZURE_ID_EXAMPLE = "00000000-0000-0000-0000-000000000000"
# Kinds served from tools and not from a target of the connection's own: a handler built
# into the first gateway, or a toolset the permission service serves, whose target follows
# the service's card. A connect writes no target for one and a disconnect removes none.
HANDLER_AUTHS = frozenset({OKTA_AUTH, GWORKSPACE_AUTH, FASTLY_AUTH}) | AZURE_AUTHS
# Kinds whose stored credential no gateway reads: the permission service is handed it and
# makes every call. Nothing of theirs is synced to a gateway's namespace, so nothing is
# unsynced either.
SERVICE_ONLY_AUTHS = frozenset({FASTLY_AUTH})
# Kinds whose credential the permission service keeps for itself and hands out as a lease
# (2026-12-02): the target is `<id>-mcp`, which the gateway leases by its name, each call
# carries the lease's `TOKEN`, and the catalog fetch asks the service for one too
# (`catalog_token_provider = "lease:<id>"`). The room holds nothing of the credential.
MCP_SERVER_AUTH = "mcp_server"
# An MCP server signs the room in one of three ways (kobo#616; the names and what the
# service is sent are in `kobo_api.bab`): one fixed token, or, for an app that issues a
# token of its own for each agent's lease, the service's signed identity or a client id
# with a secret. The row keeps `sign_in`, `token_url` and `resource` itself: the service's
# listing does not hand them back.
MCP_CLIENT_SECRET_KEY = "CLIENT_SECRET"
AMPLITUDE_AUTH = "amplitude_service_account"
# Wiz: the kind, the vendor (also the row id), the key its client secret travels under, its
# hosted MCP server's address, the toolsets that server can be asked for (the first is the
# default, and reads only) and what a tenant's data center looks like (us17, eu1). Its
# credential is kept by the permission service like the two above, and is leased to the
# service's own carrier and nobody else.
WIZ_AUTH = "wiz_service_account"
WIZ_VENDOR = gateway_lane.WIZ_VENDOR
WIZ_SECRET_KEY = "CLIENT_SECRET"
WIZ_ADDRESS = "https://mcp.app.wiz.io/"
WIZ_TOOLSETS = ("devops", "core")
_WIZ_DATA_CENTER = re.compile(r"^[a-z]{2,8}[0-9]{1,3}$")
LEASED_AUTHS = frozenset({MCP_SERVER_AUTH, AMPLITUDE_AUTH, WIZ_AUTH})
LEASED_CREDENTIAL_KEY = "TOKEN"
LEASE_CATALOG_PREFIX = "lease:"
MCP_VENDOR = gateway_lane.MCP_VENDOR
# The key of a connection's spec in the permission service that carries its tool rules
# (`service_spec`): `{"default": [permission, ...], "tools": {tool: [permission, ...]}}`.
TOOL_RULES = "tool_rules"
AMPLITUDE_VENDOR = gateway_lane.AMPLITUDE_VENDOR
AMPLITUDE_SECRET_KEY = "CLIENT_SECRET"
AMPLITUDE_DEFAULT_REGION = "us"
# Amplitude's hosted MCP server by data region, at its whole address.
AMPLITUDE_ADDRESSES = {"us": "https://mcp.amplitude.com/mcp", "eu": "https://mcp.eu.amplitude.com/mcp"}
assert set(AMPLITUDE_ADDRESSES) == set(gateway_lane.AMPLITUDE_REGIONS)
# What an MCP server's connection is called everywhere (the row, the permission service, the
# gateway's `<id>-mcp` target, the `<id>:read` scope): the slug of its name.
_SERVER_ID = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
MCP_TOOLS_PAGES = 20
MODELS_PROVIDER_BEDROCK = model_providers.PROVIDER_BEDROCK
BEDROCK_DEFAULT_REGION = cloud_access.BEDROCK_DEFAULT_REGION
BEDROCK_AUTHS = frozenset({"aws_role", "aws_spoke"})
_AWS_REGION = re.compile(r"^[a-z]{2}(-gov)?-[a-z]+-\d$")

# The vendors whose connect sheet asks whether agents may "read", or "read and write": the
# choice lifts the connection's ceiling to the vendor's write permissions and does nothing
# else. Once a vendor's write is only asked for one change at a time (`bab.write_by_request`),
# the sheet stops asking and `bab.connect_ceiling` keeps what was granted before under the
# ceiling. An MCP server's sheet asks too, and keeps asking: there the choice also says which
# tools sit behind which permission, so its ceiling is worked out as it always was.
WRITE_CHOICE_VENDORS: tuple[str, ...] = (ATLASSIAN_VENDOR, OKTA_VENDOR, GWORKSPACE_VENDOR, FASTLY_VENDOR)


def _none_confirmed() -> dict[str, Any]:
    return {}


@dataclass(frozen=True)
class Signing:
    """Where the permission service carries the room's vendor servers, and
    what a signature needs of the room. `carries(name)` says whether the
    gateway that reaches servers through the service is where the target
    `name` is served (`gateway_pair.GatewayPair.serves` for a room that names
    two gateways, `agentgateway_admin.AgentGatewayAdmin.serves` for one that
    names only agentgateway). `confirmed()` answers the connections the
    service is known to hold the room's sign rules for, each with those rules
    (`confirmed_signs`, read from the room's database so the worker that runs
    the pass and a process that saves a connection give one answer).
    `github_org` is the organization the agents' repositories are in, for the
    portrait; `room_url` the room's own https address, for the link to an
    agent's page. Either may be empty. `carrier` is the permission service's
    own address, which a toolset it serves itself is reached under
    (`service_target_spec`)."""

    carries: Callable[[str], bool]
    github_org: str = ""
    room_url: str = ""
    confirmed: Callable[[], dict[str, Any]] = _none_confirmed
    carrier: str = ""


_signing: Signing | None = None


def configure_signing(signing: Signing | None) -> None:
    """Set at boot (`main.create_app`, from `signing_for`). None is a room
    whose vendor servers are on the first gateway: its handlers sign, and
    every spec here is built as it always was."""
    global _signing
    _signing = signing


def confirmed_signs(session: Session) -> dict[str, Any]:
    """The connections the permission service is known to hold the room's sign
    rules for, each with the rules it holds, as the reconcile pass last kept
    them (`_reconcile_rules`)."""
    return dict((admin_store.get_setting(session, SIGNED_KEY) or {}).get("connections") or {})


def signing_for(config: Config, admin, session_factory=None) -> Signing | None:
    """What `configure_signing` is given for this room: a `Signing` when the
    room's gateway client says which targets it serves through the permission
    service (`serves`, which only agentgateway's clients have) and the room
    names that service; None otherwise. `session_factory` is how the confirmed
    connections are read; without one, none is confirmed.

    The room's address is the one a person's browser opens: the one its own
    sign-in names (`sign_in.room_url`), else the one it declares to the
    outside (`slack_relay_url`, else `mcp.issuer_base_url`, where that
    address lived before it had a key of its own). Only an https address
    makes a link."""
    serves = getattr(admin, "serves", None)
    if serves is None or not config.bab_url:
        return None

    def confirmed() -> dict[str, Any]:
        if session_factory is None:
            return {}
        with session_factory() as session:
            return confirmed_signs(session)

    room_url = (
        (config.sign_in.room_url if config.sign_in_enabled else "")
        or config.slack_relay_url
        or config.mcp.issuer_base_url
    )
    room_url = room_url.strip().rstrip("/")
    return Signing(carries=serves, github_org=config.github_org.strip(),
                   room_url=room_url if room_url.startswith("https://") else "", confirmed=confirmed,
                   carrier=config.bab_url.strip().rstrip("/"))


def gateway_holds(vendor: str, auth: str) -> bool:
    """Whether a connection of this kind is one whose credential only the
    first tool gateway reads, from the copy the secrets service syncs to it:
    a vendor's plain token, a named key pair.
    Atlassian's token is not one: the permission service keeps a service
    account's key (`_keep_credential`). Nor is a vendor with a kind of its own
    that the permission service serves or carries (Okta, Fastly, Wiz, Azure):
    only the plain `token` kind is, whatever vendor it names, and a key pair
    made the way an earlier version connected Wiz."""
    return auth == "api_keys" or (auth == "token" and vendor != ATLASSIAN_VENDOR)


def gateway_credentials_on(config: Config) -> bool:
    """Whether the room can serve a connection whose credential a tool
    gateway holds itself (`gateway_holds`). False only in a room that names
    the gateway which reaches every vendor through the permission service
    (`steps.tool_gateway_on`) and not the one it had first
    (`steps.first_gateway_on`): the service keeps no credential of those
    kinds, so nothing there could make the connection's calls. A room with
    the first gateway, and a room with no tool gateway at all, connect them
    as they always have."""
    return first_gateway_on(config) or not tool_gateway_on(config)


# What a connect of the kind an earlier version saved Azure with is told.
AZURE_MOVED = ("Azure connects through the permission service now: add Azure under Add integration, with the directory "
               "(tenant) ID, the application (client) ID and a management group or a subscription. Nothing was saved.")
# What a connect of a `gateway_holds` kind is told in a room where nothing could serve it.
NOTHING_SERVES = ("This room cannot serve a connection of this kind yet, so no agent could use {name} through it and "
                  "nothing was saved. If {name} has an MCP server, it can be connected as one: choose MCP server under "
                  "Add integration.")


def check_auth(auth: str, identity: dict[str, str], secrets: dict[str, str]) -> None:
    """Refuse a connect whose fields do not fit its kind, in one sentence."""
    if auth not in AUTH_KINDS:
        raise ConnectRefused(f"unknown auth kind {auth!r}; one of {', '.join(AUTH_KINDS)}")
    if auth == "token" and not secrets.get(SECRET_KEY, "").strip():
        raise ConnectRefused("an integration needs the vendor's token or key")
    if auth == BASIC_AUTH and not (identity.get(BASIC_USER_KEY, "").strip() and secrets.get(SECRET_KEY, "").strip()):
        raise ConnectRefused("this vendor needs the account's email and its API token")
    if auth == "api_keys" and not any(v.strip() for v in secrets.values()):
        raise ConnectRefused("this vendor needs at least one key")
    if auth == "aws_role" and not _AWS_ROLE_ARN.match(identity.get("role_arn", "").strip()):
        raise ConnectRefused("AWS needs the ARN of a role the room may assume (arn:aws:iam::<account>:role/<name>)")
    if auth == "aws_hub" and not _AWS_ROLE_ARN.match(identity.get("hub_role_arn", "").strip()):
        raise ConnectRefused("an AWS organization needs the ARN of its hub role, in the management account")
    if auth == "aws_spoke":
        if not identity.get("parent", "").strip():
            raise ConnectRefused("an AWS account connects under one of the room's connected organizations")
        if not _AWS_ROLE_ARN.match(identity.get("role_arn", "").strip()):
            raise ConnectRefused("an AWS account needs the ARN of the role its organization's hub assumes")
        if not _AWS_ACCOUNT_ID.match(identity.get("account_id", "").strip()):
            raise ConnectRefused("an AWS account needs its 12-digit account id")
    if auth.startswith("aws_"):
        provider = identity.get("models_provider", "").strip()
        if provider and provider != MODELS_PROVIDER_BEDROCK:
            raise ConnectRefused(f"an AWS account serves models through Bedrock; {provider!r} is not a provider here")
        if provider and auth not in BEDROCK_AUTHS:
            raise ConnectRefused("Bedrock is per account: tick it on an account's role, not on the organization")
        region = identity.get("models_region", "").strip()
        if provider and region and not _AWS_REGION.match(region):
            raise ConnectRefused(f"{region!r} is not an AWS region; one such as {BEDROCK_DEFAULT_REGION}")
    if auth == GCP_AUTH:
        if not _GCP_PROJECT.match(identity.get("project", "").strip()):
            raise ConnectRefused("Google Cloud needs the project's id: 6 to 30 lowercase letters, digits and hyphens, "
                                 "starting with a letter (my-project-1234, not its name or number)")
        sa = identity.get("service_account", "").strip()
        if sa and not _EMAIL.match(sa):
            raise ConnectRefused("the service account to act as must be its email address")
        changes = identity.get(GCP_CHANGE_ACCOUNT, "").strip()
        if changes and not _GCP_SERVICE_ACCOUNT.match(changes):
            raise ConnectRefused(GCP_CHANGE_ACCOUNT_WRONG)
    if auth == GCP_PARENT_AUTH and identity.get(GCP_CHANGE_ACCOUNT, "").strip():
        raise ConnectRefused("a service account for changes is named on a project, not on a folder or organization")
    if auth == GCP_PARENT_AUTH and not _GCP_PARENT.match(identity.get("parent_resource", "").strip()):
        raise ConnectRefused("a Google Cloud organization is named organizations/<number> (a folder, folders/<number>)")
    if auth in GCP_AUTHS:
        provider = identity.get("models_provider", "").strip()
        if provider and provider != MODELS_PROVIDER_VERTEX:
            raise ConnectRefused(f"Google Cloud serves models through Vertex AI; {provider!r} is not a provider here")
        models_project = identity.get("models_project", "").strip()
        if provider and auth == GCP_PARENT_AUTH and not models_project:
            raise ConnectRefused("name the Vertex AI project whose models the room should offer (my-vertex-project)")
        if provider and models_project and not _GCP_PROJECT.match(models_project):
            raise ConnectRefused("the Vertex AI project needs its id: 6 to 30 lowercase letters, digits and hyphens, "
                                 "starting with a letter (my-vertex-project, not its name or number)")
        location = identity.get("models_location", "").strip()
        if provider and location and not _GCP_LOCATION.match(location):
            raise ConnectRefused(f"{location!r} is not a Vertex AI location; global, or a region such as us-east5")
    if auth == AZURE_LEGACY_AUTH:
        raise ConnectRefused(AZURE_MOVED)
    if auth in AZURE_AUTHS:
        if not _AZURE_ID.match(identity.get("tenant_id", "").strip()):
            raise ConnectRefused(f"Azure needs the directory (tenant) ID, an ID such as {AZURE_ID_EXAMPLE}")
        if not _AZURE_ID.match(identity.get("client_id", "").strip()):
            raise ConnectRefused("Azure needs the application (client) ID of the app registration, "
                                 f"an ID such as {AZURE_ID_EXAMPLE}")
    if auth == AZURE_PARENT_AUTH and not _AZURE_GROUP.match(identity.get("parent_resource", "").strip()):
        raise ConnectRefused("an Azure management group is named by its ID: at most 90 letters, digits and - _ ( ) . "
                             "(its ID, not its display name)")
    if auth == AZURE_AUTH and not _AZURE_ID.match(identity.get("subscription", "").strip()):
        raise ConnectRefused(f"Azure needs the subscription ID, an ID such as {AZURE_ID_EXAMPLE} (not the subscription's name)")
    if auth == DATADOG_AUTH:
        if not identity.get("service_account_id", "").strip():
            raise ConnectRefused("Datadog needs the id of the service account the room mints keys from")
        if not all(secrets.get(k, "").strip() for k in DATADOG_SECRET_KEYS):
            raise ConnectRefused("Datadog needs the API key and the management application key (scoped to service_account_write)")
        site = identity.get("site", "").strip()
        if site and site not in DATADOG_SITES:
            raise ConnectRefused(f"{site!r} is not a Datadog site; one of {', '.join(sorted(DATADOG_SITES))}")
    if auth == GITHUB_AUTH:
        given = [identity.get("app_id", "").strip(), identity.get("installation_id", "").strip(),
                 secrets.get(GITHUB_PRIVATE_KEY_FIELD, "").strip()]
        if any(given) and not all(given):
            raise ConnectRefused("GitHub needs the app id, the installation id and the private key together, "
                                 "or all three blank to keep the app the room already holds")
        if given[0] and not (_DIGITS.match(given[0]) and _DIGITS.match(given[1])):
            raise ConnectRefused("the GitHub App id and installation id are numbers")
        if given[2] and not given[2].startswith("-----BEGIN"):
            raise ConnectRefused("the GitHub App private key is the PEM text, starting with -----BEGIN")
    if auth == OKTA_AUTH:
        if not _OKTA_DOMAIN.match(okta_domain(identity.get("domain", ""))):
            raise ConnectRefused("Okta needs the organization's domain, such as example.okta.com "
                                 "(okta.com, oktapreview.com or okta-emea.com; not the -admin address, not a custom domain)")
        if not secrets.get(SECRET_KEY, "").strip():
            raise ConnectRefused("Okta needs an API token, made in its admin console under Security, API, Tokens")
    if auth == FASTLY_AUTH and not secrets.get(SECRET_KEY, "").strip():
        raise ConnectRefused("Fastly needs an API token, made in Fastly under Account, API tokens")
    if auth == MCP_SERVER_AUTH:
        sign_in = mcp_sign_in(identity)
        if sign_in not in bab_mod.MCP_SIGN_INS:
            raise ConnectRefused(f"{sign_in!r} is not a way an MCP server signs the room in; "
                                 f"one of {', '.join(bab_mod.MCP_SIGN_INS)}")
        if sign_in == bab_mod.MCP_SIGN_IN_TOKEN and not secrets.get(SECRET_KEY, "").strip():
            raise ConnectRefused("an MCP server needs the token the room calls it with")
        if sign_in in bab_mod.MCP_APP_SIGN_INS:
            token_url = identity.get("token_url", "").strip()
            if not token_url.startswith("https://") or len(token_url) <= len("https://"):
                raise ConnectRefused("an app that issues its own tokens needs its token address, starting with https://")
        if sign_in == bab_mod.MCP_SIGN_IN_CLIENT_SECRET and not (
                identity.get("client_id", "").strip() and secrets.get(MCP_CLIENT_SECRET_KEY, "").strip()):
            raise ConnectRefused("signing in with a client id and secret needs both, as the app's owner gave them")
        if not _EMAIL.match(identity.get("owner", "").strip()):
            raise ConnectRefused("an MCP server needs a named owner: the email address of the person who answers for it")
        if identity.get("audit_log", "").strip().lower() not in ("yes", "true"):
            raise ConnectRefused("an MCP server connects only when it keeps its own audit log of the calls it takes; "
                                 "confirm that it does")
    if auth == AMPLITUDE_AUTH:
        if not (identity.get("client_id", "").strip() and secrets.get(AMPLITUDE_SECRET_KEY, "").strip()):
            raise ConnectRefused("Amplitude needs a service account's client id and its secret "
                                 "(made in Amplitude under Settings, Service accounts)")
        region = identity.get("region", "").strip()
        if region and region not in AMPLITUDE_ADDRESSES:
            raise ConnectRefused(f"{region!r} is not an Amplitude data region; one of {', '.join(sorted(AMPLITUDE_ADDRESSES))}")
    if auth == WIZ_AUTH:
        if not (identity.get("client_id", "").strip() and secrets.get(WIZ_SECRET_KEY, "").strip()):
            raise ConnectRefused("Wiz needs the client ID and the client secret of a Wiz MCP integration")
        if not _WIZ_DATA_CENTER.match(identity.get("data_center", "").strip().lower()):
            raise ConnectRefused("Wiz needs the tenant's data center, the short name under Tenant Info, such as us17 or eu1")
        toolset = identity.get("toolset", "").strip().lower()
        if toolset and toolset not in WIZ_TOOLSETS:
            raise ConnectRefused(f"{toolset[:16]!r} is not a Wiz toolset; one of {', '.join(WIZ_TOOLSETS)}")
    if auth == SLACK_AUTH:
        try:
            room_credentials.values_from_form(room_credentials.SLACK_VENDOR, identity, secrets)
        except room_credentials.RoomServiceRefused as exc:
            raise ConnectRefused(str(exc)) from None
    if auth == SELF_HOSTED_AUTH:
        try:
            self_hosted.normalize_base_url(identity.get("base_url", ""))
            self_hosted.parse_models(identity.get("models", ""))
            self_hosted.parse_options(identity.get("options", ""))
        except self_hosted.EndpointRefused as exc:
            raise ConnectRefused(str(exc)) from None


class ConnectRefused(ValueError):
    """A connect the room cannot do yet, with the sentence that says why."""


def mcp_sign_in(source: dict[str, Any] | None) -> str:
    """How an MCP server signs the room in, from a connect's identity fields or a row's
    spec: one fixed `token` unless it says otherwise."""
    return str((source or {}).get("sign_in") or bab_mod.MCP_SIGN_IN_TOKEN).strip().lower()


def offered_groups(spec: dict[str, Any] | None) -> list[str]:
    """The room groups a connection is kept to: only their agents are offered it. Empty
    when nobody chose any, which offers it to every group's agents."""
    return [g for g in ((spec or {}).get("groups") or []) if isinstance(g, str) and g]


def offered_to(spec: dict[str, Any] | None, group: str | None) -> bool:
    """Whether an agent in `group` is offered a connection. An agent filed under no group
    is in the room's shared one, as the permission service files it."""
    groups = offered_groups(spec)
    return not groups or (group or SHARED_GROUP) in groups


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def not_offered(session: Session, integration_id: str, agent: str, group: str | None) -> str | None:
    """The sentence that refuses an agent's request for a connection kept to other
    groups; None when the agent's group is offered it."""
    row = session.get(AdminIntegration, integration_id)
    if row is None or offered_to(row.spec, group):
        return None
    return (f"{row.name} is offered to agents in {_and(offered_groups(row.spec))} only, and {agent} is in "
            f"{group or SHARED_GROUP}. A room admin can change that under Admin, Integrations.")


def offered_in_group(session: Session, vendors: list[dict], group: str | None, holds: set[str]) -> list[dict]:
    """An agent's picker without the connections kept to other groups. One the agent
    already holds something on, or has asked for, stays: the tab never hides what an
    agent holds. A vendor left with nothing to show reads as not connected, which is
    how the tab leaves it out."""
    kept = {r.id: r.spec for r in admin_store.list_integrations(session) if offered_groups(r.spec)}
    if not kept:
        return vendors
    for vendor in vendors:
        shown = [a for a in vendor["accounts"]
                 if a["id"] not in kept or a["id"] in holds or offered_to(kept[a["id"]], group)]
        if len(shown) != len(vendor["accounts"]):
            vendor["accounts"] = shown
            vendor["connected"] = any(a["connected"] for a in shown)
    return vendors


def one_row_per_server(vendors: list[dict]) -> list[dict]:
    """An agent's picker with each MCP server as a vendor of its own, under the name the
    admin gave it: an agent may hold several, and "MCP server" says nothing about which.
    The row's id is the server's lane (`mcp:<connection>`); its one account is the
    connection, so a request still names the connection. With no server to show, the
    vendor stands as it was (not connected, which the tab leaves out)."""
    out: list[dict] = []
    for vendor in vendors:
        servers = [a for a in vendor["accounts"] if a["connected"]] if vendor["id"] == MCP_VENDOR else []
        if not servers:
            out.append(vendor)
            continue
        out.extend({**vendor, "id": f"{gateway_lane.SERVER_PREFIX}{a['id']}", "label": a["name"], "accounts": [a],
                    "connected": True, "server": True} for a in servers)
    return out


def _server_groups(session: Session, name: str, groups: list[str] | None, room_groups: list[str] | None) -> list[str]:
    """The groups whose agents are offered an MCP server, as the form gave them. A caller
    that says nothing keeps what the row already holds, so replacing a server never
    widens it by accident; an empty list offers it to every group."""
    if groups is None:
        row = session.get(AdminIntegration, server_id(name))
        return offered_groups(row.spec) if row is not None else []
    wanted = sorted({g.strip() for g in groups if g and g.strip()})
    if room_groups is not None:
        unknown = [g for g in wanted if g not in room_groups]
        if unknown:
            raise ConnectRefused(f"this room has no group named {_and(unknown)}; nothing was connected")
    return wanted


def _offered_sentence(groups: list[str]) -> str:
    return f"; only agents in {_and(groups)} are offered it" if groups else ""


def issues_its_own_tokens(row: AdminIntegration) -> bool:
    """An MCP server whose app issues a token for each agent's lease (kobo#616)."""
    spec = row.spec or {}
    return spec.get("auth") == MCP_SERVER_AUTH and mcp_sign_in(spec) in bab_mod.MCP_APP_SIGN_INS


def credential_path(integration_id: str) -> str:
    return f"apps/{ROOM_APP}/integrations/{integration_id}"


def secret_name(integration_id: str) -> str:
    return f"integration-{integration_id}"


def secret_env(integration_id: str, key: str = SECRET_KEY) -> str:
    """The env var one stored secret reaches the gateway as."""
    return "INTEGRATION_" + re.sub(r"[^A-Za-z0-9]", "_", integration_id).upper() + "_" + re.sub(r"[^A-Za-z0-9]", "_", key).upper()


def token_env(integration_id: str) -> str:
    return secret_env(integration_id, SECRET_KEY)


def mcp_target_name(integration_id: str) -> str:
    """The gateway target that is this integration's MCP server."""
    return f"{integration_id}{MCP_TARGET_SUFFIX}"


def mcp_write_target_name(integration_id: str) -> str:
    """The gateway target that is a GitHub connection's writing MCP server (kobo#365)."""
    return f"{integration_id}{MCP_WRITE_TARGET_SUFFIX}"


def datadog_mcp_address(site: str | None = None) -> str:
    """Datadog's hosted MCP server for a site, at its whole address."""
    return f"https://mcp.{site or DATADOG_DEFAULT_SITE}/v1/mcp"


def mcp_url(spec: dict[str, Any] | None, default: str = "") -> str:
    """The MCP server a connection names, as the address the gateway calls.
    A row written since tenishai/kobo#672 keeps it whole, as `url`. An older
    row keeps `address`, the same address without its `/mcp`, which is put
    back here: such a row is read this way for as long as it lives and never
    rewritten, so no address is converted twice. `default` when the row names
    no server."""
    spec = spec or {}
    if spec.get("url"):
        return str(spec["url"])
    address = str(spec.get("address") or "").rstrip("/")
    return f"{address}{MCP_SUFFIX}" if address else default


def _named_server(spec: dict[str, Any]) -> dict[str, str]:
    """The key a target names its server by: `url`, whole. A connection that
    names no server keeps the empty `address` it always sent, so the gateway
    answers it as it always has."""
    url = mcp_url(spec)
    return {"url": url} if url else {"address": ""}


def mcp_address(pasted: str, default: str = "") -> str:
    """A pasted MCP address as the room keeps it and the gateway calls it:
    exactly as given, with only the whitespace around it gone; `default` when
    nothing was pasted. The room adds nothing to an address and takes nothing
    off, so it has to be the whole one: a host alone is refused, since nobody
    can say which path its server answers at. One exception, for a page
    loaded before this rule: a vendor's usual address pasted without its
    `/mcp`, as the form used to suggest it, is the usual address."""
    address = pasted.strip()
    if not address:
        return default
    if default and address.rstrip("/") + MCP_SUFFIX == default:
        return default
    parts = urlsplit(address)
    if any(c.isspace() for c in address) or parts.fragment or not parts.netloc:
        raise ConnectRefused(f"{address!r} is not one web address; give the MCP server's whole address, "
                             "such as https://tools.example.com/mcp")
    if parts.path in ("", "/"):
        raise ConnectRefused(f"{address} names a host and no path. The room calls an MCP server at exactly the "
                             "address you give and adds nothing to it, so give the whole address, such as "
                             f"{address.rstrip('/')}/mcp if that is where the server answers")
    return address


def target_spec(row: AdminIntegration, confirmed: dict[str, Any] | None = None) -> dict[str, Any]:
    """The target for a token vendor, as the admin plane takes it (the
    `[[target]]` keys without `name`): address, trust tier, bearer token from
    the env the synced Secret feeds. Scopes are the gateway operator's call
    and stay out of here. Only the `token` kind has a spec the gateway knows
    whole; the other kinds go by pull request (`target_stanza`).

    Where the permission service signs an Atlassian connection's writes
    (`signs_writes`), the two tools that write words a person reads sit behind
    the Jira writing scope, not the scope no lane grants: the service puts the
    agent's name on each call (`sign_rules`). `confirmed` is the record of
    what the service signs, for a caller that has read it (`signs_writes`)."""
    out = _token_target_spec(row)
    if signs_writes(row, confirmed):
        out["tool_scopes"].update(dict.fromkeys(ATLASSIAN_SIGNED_TOOLS, ATLASSIAN_JIRA_WRITE_SCOPE))
    return out


def _token_target_spec(row: AdminIntegration) -> dict[str, Any]:
    """`target_spec` as a room whose vendor servers are on the first gateway builds it."""
    spec = row.spec or {}
    auth = spec.get("auth", "token")
    if auth not in TOKEN_AUTHS:
        raise ValueError(f"no live target spec for the {auth!r} kind")
    out: dict[str, Any] = {
        "transport": "http",
        **_named_server(spec),
        "trust": spec.get("trust", "untrusted"),
        "auth_method": "bearer",
        "bearer_token_env": token_env(row.id),
    }
    if auth == BASIC_AUTH:
        out["auth_scheme"] = "basic"  # the env holds `email:token`; the gateway encodes it at the wire
    out.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in TARGET_EXTRAS.get(row.vendor, {}).items()})
    # A vendor with a lane to the room's target is open only to an agent whose grant carries its scope.
    lane = gateway_lane.TARGET_LANES.get(row.vendor)
    if lane is not None:
        out["required_scope"] = lane.scopes[0]
    return out


# What a connect says when nothing that speaks MCP answers at the address it was given.
NOT_AT_THIS_ADDRESS = ("the room and its gateway call an MCP server at exactly the address given and add nothing to "
                       "it, so give the server's whole address, with /mcp on the end when that is where it answers")


def _probe_mcp(name: str, address: str, authorization: str, what: str) -> None:
    """Ask the vendor's MCP server to initialize with the credential as the
    gateway will send it, at the address exactly as given. 401 or 403 is a
    refusal of the credential and 404 an address no server answers at; any
    other answer means the server took it (a protocol complaint still passed
    the door). Raises `ConnectRefused` with the vendor's sentence. The
    credential is never logged."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "kobo", "version": "0"}}}
    try:
        resp = httpx.post(address, json=body, timeout=BASIC_PROBE_TIMEOUT_S,
                          headers={"Authorization": authorization, "Accept": "application/json, text/event-stream"})
    except httpx.HTTPError as exc:
        raise ConnectRefused(f"{name}'s MCP server at {address} could not be reached from the room "
                             f"({exc.__class__.__name__}); nothing was connected") from exc
    if resp.status_code in (401, 403):
        raise ConnectRefused(f"{name} did not accept {what} (HTTP {resp.status_code}); check it, and "
                             "that API token access to its MCP server is turned on for the organization; nothing was connected")
    if resp.status_code == 404:
        raise ConnectRefused(f"nothing answers at {address} (HTTP 404); {NOT_AT_THIS_ADDRESS}; nothing was connected")
    if resp.status_code == 200:
        _probe_scopes(name, address, authorization, what, resp.headers.get("Mcp-Session-Id"))


# The one read every Atlassian session can make, and the first thing its server refuses when
# the token carries none of the scopes the MCP server reads (a classic token, or one made
# under the Jira app instead of the Atlassian MCP app, 2026-11-03: "Unable to resolve user
# scopes from the user-context token"). Passing the door is not enough; this asks the room.
SCOPE_PROBE_TOOL = "getAccessibleAtlassianResources"


def _probe_scopes(name: str, address: str, authorization: str, what: str, session_id: str | None) -> None:
    """One tool call on the session the probe just opened. A result the server
    marks as an error about scopes refuses the connect with a sentence about
    where the right token is made; any other answer (data, an unknown tool, a
    protocol complaint) passes, and a transport failure here never refuses: the
    door already opened, and "I could not ask" is not a fact about the token."""
    headers = {"Authorization": authorization, "Accept": "application/json, text/event-stream"}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    try:
        httpx.post(address, json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                   timeout=BASIC_PROBE_TIMEOUT_S, headers=headers)
        resp = httpx.post(address, timeout=BASIC_PROBE_TIMEOUT_S, headers=headers,
                          json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": SCOPE_PROBE_TOOL, "arguments": {}}})
    except httpx.HTTPError:
        return
    text = _mcp_result_text(resp.text)
    if '"error":true' in text.replace(" ", "") and "scope" in text.lower():
        raise ConnectRefused(f"{name} accepted {what} but it carries none of the scopes its MCP server reads; "
                             "make the token under the Atlassian MCP app (the agent-interface scopes), not under Jira or "
                             "Confluence; nothing was connected")


def _mcp_result_text(raw: str) -> str:
    """The text content of a tools/call answer, from a JSON body or the one
    `data:` line of an event stream; "" when there is none."""
    body = raw
    for line in raw.splitlines():
        if line.startswith("data:"):
            body = line[5:].strip()
            break
    try:
        parsed = json.loads(body)
    except ValueError:
        return ""
    content = (parsed.get("result") or {}).get("content") if isinstance(parsed, dict) else None
    if not isinstance(content, list):
        return ""
    return " ".join(c.get("text", "") for c in content if isinstance(c, dict))


def probe_basic_mcp(name: str, address: str, user: str, token: str) -> None:
    """A user's API token rides as Basic `email:token` (Atlassian's shape for personal tokens)."""
    pair = base64.b64encode(f"{user}:{token}".encode()).decode()
    _probe_mcp(name, address, f"Basic {pair}", "the email and API token")


def probe_bearer_mcp(name: str, address: str, token: str) -> None:
    """A service account's API key rides as a Bearer (Atlassian's shape for service accounts,
    2026-11-03: a key an admin makes under Directory, Service accounts, with scopes fixed at
    creation; the one credential shape that belongs to no person)."""
    _probe_mcp(name, address, f"Bearer {token}", "the service account API key")


def _mcp_answer(raw: str, request_id: int) -> dict | None:
    """The JSON-RPC answer to one request, from a JSON body or whichever
    `data:` line of an event stream carries its id; None when there is none."""
    bodies = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")] or [raw]
    for body in bodies:
        try:
            parsed = json.loads(body)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("id") == request_id:
            return parsed
    return None


def list_mcp_tools(name: str, address: str, token: str) -> list[dict[str, Any]]:
    """The tools an MCP server lists to the token, asked the way the gateway
    will: `initialize` and then `tools/list` at the address exactly as given,
    the token as a Bearer. A refused token, a server that is not
    there and one that lists nothing readable each refuse the connect in one
    sentence. A redirect is never followed, so the token goes to the address
    named and nowhere else. The token is never logged."""
    url = address
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}

    def post(body: dict[str, Any]) -> httpx.Response:
        try:
            return httpx.post(url, json=body, timeout=BASIC_PROBE_TIMEOUT_S, headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise ConnectRefused(f"{name} at {url} could not be reached from the room "
                                 f"({exc.__class__.__name__}); nothing was connected") from exc

    resp = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "kobo", "version": "0"}}})
    if resp.status_code in (401, 403):
        raise ConnectRefused(f"{name} did not accept the token (HTTP {resp.status_code}); nothing was connected")
    if resp.status_code != 200:
        raise ConnectRefused(f"{name} answered HTTP {resp.status_code} at {url}; {NOT_AT_THIS_ADDRESS}; "
                             "nothing was connected")
    if session_id := resp.headers.get("Mcp-Session-Id"):
        headers["Mcp-Session-Id"] = session_id
    post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    for page in range(MCP_TOOLS_PAGES):
        request_id = 2 + page
        resp = post({"jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": {"cursor": cursor} if cursor else {}})
        answer = _mcp_answer(resp.text, request_id) if resp.status_code == 200 else None
        result = answer.get("result") if answer else None
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise ConnectRefused(f"{name} took the token but did not list its tools (HTTP {resp.status_code}); nothing was connected")
        tools.extend(t for t in result["tools"] if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"])
        cursor = result.get("nextCursor") if isinstance(result.get("nextCursor"), str) else None
        if not cursor:
            break
    return tools


def read_only(tool: dict[str, Any]) -> bool:
    """Whether a listed tool says it changes nothing (`annotations.readOnlyHint`).
    A tool that does not say is taken to write."""
    annotations = tool.get("annotations")
    return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True


_basic_probe = probe_basic_mcp  # tests swap these for recorders
_mcp_tools = list_mcp_tools
_bearer_probe = probe_bearer_mcp
# Token vendors whose MCP server is asked before a Bearer key is kept (the others have no
# server to ask, or their own connect path).
PROBED_TOKEN_VENDORS: frozenset[str] = frozenset(TARGET_EXTRAS)


def okta_domain(pasted: str) -> str:
    """The organization's domain as the gateway takes it: lowercase, without
    the scheme or a path a pasted address carries."""
    domain = pasted.strip().lower().removeprefix("https://").removeprefix("http://")
    return domain.split("/", 1)[0]


def probe_okta(name: str, domain: str, token: str) -> None:
    """Ask the organization for one user with the token, the way the gateway's
    handler will send it. Anything but 200 refuses the connect with one
    sentence; a redirect is never followed, so the token goes to the domain
    named and nowhere else. The token is never logged."""
    try:
        resp = httpx.get(f"https://{domain}/api/v1/users", params={"limit": "1"}, timeout=BASIC_PROBE_TIMEOUT_S,
                         headers={"Authorization": f"SSWS {token}", "Accept": "application/json"}, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise ConnectRefused(f"{name} at {domain} could not be reached from the room "
                             f"({exc.__class__.__name__}); nothing was connected") from exc
    if resp.status_code in (401, 403):
        raise ConnectRefused(f"{name} did not accept the API token (HTTP {resp.status_code}); check it is active, belongs "
                             f"to {domain}, and that its admin may read users; nothing was connected")
    if resp.status_code != 200:
        raise ConnectRefused(f"{name} at {domain} answered HTTP {resp.status_code} to a read of one user; "
                             "check the domain; nothing was connected")


_okta_probe = probe_okta


def probe_fastly(name: str, token: str) -> None:
    """Ask Fastly which account the token belongs to, the way the permission
    service's tools will send it: in the `Fastly-Key` header, to Fastly's one
    API address. Anything but 200 refuses the connect with one sentence; a
    redirect is never followed, so the token goes to that address and nowhere
    else. The token is never logged."""
    try:
        resp = httpx.get(f"{FASTLY_API}/current_customer", timeout=BASIC_PROBE_TIMEOUT_S,
                         headers={"Fastly-Key": token, "Accept": "application/json"}, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise ConnectRefused(f"{name} could not be reached from the room "
                             f"({exc.__class__.__name__}); nothing was connected") from exc
    if resp.status_code in (401, 403):
        raise ConnectRefused(f"{name} did not accept the API token (HTTP {resp.status_code}); check it is active and "
                             "has the global:read scope; nothing was connected")
    if resp.status_code != 200:
        raise ConnectRefused(f"{name} answered HTTP {resp.status_code} to a read of the account; nothing was connected")


_fastly_probe = probe_fastly


def datadog_target_spec(row: AdminIntegration) -> dict[str, Any]:
    """The target for Datadog's hosted MCP server (kobo#327), as the admin
    plane takes it: untrusted, flagged, one session per persona, and
    `service-headers` auth, so each agent's call carries the application key
    the permission service leased it while the catalog fetch uses the
    gateway's shared key from its env."""
    spec = row.spec or {}
    return {
        "transport": "http",
        "url": mcp_url(spec),
        "trust": "untrusted",
        "on_untrusted": "flag",
        "identity": "none",
        "session": "per-persona",
        "auth_method": "service-headers",
        "required_scope": DATADOG_MCP_SCOPE,
        "client_name": "liminal-gateway",
        "credential_headers": dict(DATADOG_MCP_HEADERS),
        "catalog_headers_env": dict(DATADOG_MCP_HEADERS),
    }


def github_target_spec(row: AdminIntegration) -> dict[str, Any]:
    """The target for GitHub's hosted MCP server (kobo#338), as the admin
    plane takes it: untrusted, flagged, one session per persona, and
    `service-token` auth, so each agent's call carries the installation token
    the permission service leased it. Read-only on every request; the catalog
    fetch carries an App installation token the gateway mints on demand
    (`catalog_token_provider`, liminal 0.9.2)."""
    spec = row.spec or {}
    return {
        "transport": "http",
        "url": mcp_url(spec, GITHUB_MCP_ADDRESS),
        "trust": "untrusted",
        "on_untrusted": "flag",
        "identity": "none",
        "session": "per-persona",
        "auth_method": "service-token",
        "credential_key": "GITHUB_TOKEN",
        "required_scope": GITHUB_MCP_SCOPE,
        "client_name": "liminal-gateway",
        "headers": {"X-MCP-Readonly": "true"},
        "catalog_token_provider": GITHUB_MCP_CATALOG_PROVIDER,
    }


def github_write_target_spec(row: AdminIntegration, confirmed: dict[str, Any] | None = None) -> dict[str, Any]:
    """The second target of a GitHub connection (kobo#365): `github_target_spec`
    without the read-only header, wanting `github:review` (the Review pull
    requests level), with `tool_scopes` sending the creating tools to
    `github:write` (Open pull requests) and merge and delete to a scope no lane
    grants. The leased installation token is what the vendor enforces; the
    scopes are what the gateway enforces before the call leaves.

    Where the permission service signs the connection's writes
    (`signs_writes`), a comment and a review are not named, so they open with
    the target at the Review level, and a new pull request sits behind
    `github:write`: the service puts the agent's name on each (`sign_rules`).
    Every other tool stays where it is. `confirmed` is the record of what the
    service signs, for a caller that has read it (`signs_writes`)."""
    spec = {k: v for k, v in github_target_spec(row).items() if k != "headers"}
    spec["required_scope"] = GITHUB_MCP_WRITE_SCOPE
    spec["tool_scopes"] = dict(GITHUB_WRITE_TOOL_SCOPES)
    if signs_writes(row, confirmed):
        for tool in GITHUB_SIGNED_REVIEW_TOOLS:
            del spec["tool_scopes"][tool]
        spec["tool_scopes"][GITHUB_SIGNED_OPEN_TOOL] = GITHUB_WRITE_SCOPE
    return spec


def _leased_target_spec(row: AdminIntegration, address: str) -> dict[str, Any]:
    """What every target of a `LEASED_AUTHS` connection carries: untrusted,
    flagged, one session per persona, and `service-token` auth, so each
    agent's call carries the token the permission service leased it and the
    catalog fetch asks the service for one of its own."""
    return {
        "transport": "http",
        "url": address,
        "trust": "untrusted",
        "on_untrusted": "flag",
        "identity": "none",
        "session": "per-persona",
        "auth_method": "service-token",
        "credential_key": LEASED_CREDENTIAL_KEY,
        "client_name": "liminal-gateway",
        "catalog_token_provider": f"{LEASE_CATALOG_PREFIX}{row.id}",
    }


def mcp_server_target_spec(row: AdminIntegration) -> dict[str, Any]:
    """The target for an MCP server an admin connected by its address. The
    tools the server marked read-only when it was connected sit behind
    `<id>:read`; every other tool, and any it adds later, behind `<id>:write`.
    The agent's name rides each call as a header (`identity = "forward"`):
    the room shares one token, so that header is how the server's own log
    tells agents apart. It is not signed.

    An app that issues its own tokens (kobo#616) is different on one point:
    the room holds no token to read its tool list with, so every tool sits
    behind `<id>:read` and the token decides. An agent granted reading is
    leased a token whose scope is `read`, one granted every tool `read write`,
    and the app holds each token to its scope. The token names the agent, so
    the header is only a convenience there."""
    spec = row.spec or {}
    read, write = gateway_lane.server_scopes(row.id)
    out = _leased_target_spec(row, mcp_url(spec))
    out["identity"] = "forward"
    if issues_its_own_tokens(row):
        out["required_scope"] = read
        return out
    out["required_scope"] = write
    out["tool_scopes"] = dict.fromkeys((spec.get("tools") or {}).get("read") or [], read)
    return out


def carried_target(spec: dict[str, Any]) -> bool:
    """Whether a target's spec is one the permission service carries for a
    second gateway (`kobo_api.gateway_pair`): the service adds the
    connection's credential to each call and knows the server's address, so
    that gateway needs neither. Told from the spec alone, by how the target
    signs in:

    - a connected MCP server or Amplitude (`_leased_target_spec`): the catalog
      fetch asks the service for a lease;
    - Datadog: each call carries the keys the service leased, as headers;
    - GitHub, both targets: the catalog fetch mints from the room's App;
    - Atlassian, in either sign-in: a service account's key, sent as a
      Bearer, or an account's email and API token (`BASIC_AUTH`), sent as
      Basic, behind the scope Atlassian's lane names. The service keeps
      either (`_keep_credential`);
    - a toolset the service serves itself (`service_target_spec`): the spec
      names the path the service answers on.

    Every other target is the first gateway's own: any other token vendor's,
    whose token only that gateway holds."""
    if spec.get(SERVICE_PATH):
        return True
    provider = str(spec.get("catalog_token_provider") or "")
    if provider.startswith(LEASE_CATALOG_PREFIX) or provider == GITHUB_MCP_CATALOG_PROVIDER:
        return True
    if spec.get("auth_method") == "service-headers":
        return True
    # A token target signs in as a bearer, with the basic scheme for a pair; only Atlassian's
    # sits behind its lane's scope, so no other vendor's token target reads as carried.
    return ((spec.get("auth_method") == "bearer" or spec.get("auth_scheme") == "basic")
            and spec.get("required_scope") == gateway_lane.TARGET_LANES[ATLASSIAN_VENDOR].scopes[0])


def service_target_spec(card: dict[str, Any]) -> dict[str, Any] | None:
    """The target for a toolset the permission service serves itself, from the
    service's card for it (`BabClient.tool_cards`: `{"name", "path", "card"}`).
    The toolset is an MCP server at `path` under the service's own address;
    the gateway in front passes the agent's token on to it, and the service
    needs nothing else from the gateway. Every tool sits behind the card's
    `required_scope`, except a tool that names a scope of its own, which goes
    to `tool_scopes`: what the first gateway reads off its handler's card, so
    a permission opens the same tools on either side.

    None for a card that names no path under the service's address, and in a
    room that was told nothing (`configure_signing`): only a gateway that
    reaches servers through the service can reach this one."""
    path, body = card.get("path"), card.get("card")
    # The path is added to the service's address as written, so it has to start one.
    if _signing is None or not isinstance(path, str) or not path.startswith("/") or not isinstance(body, dict):
        return None
    scope = body.get("required_scope") if isinstance(body.get("required_scope"), str) else None
    own = {
        tool["name"]: tool["required_scope"] for tool in body.get("tools") or []
        if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        and isinstance(tool.get("required_scope"), str) and tool["required_scope"] != scope
    }
    return {"url": f"{_signing.carrier}{path}", SERVICE_PATH: path, "required_scope": scope, "tool_scopes": own}


def service_carries(name: str, spec: dict[str, Any]) -> bool:
    """Whether a call on the target `name`, whose spec is `spec`, goes through
    the permission service: the service carries the target (`carried_target`)
    and the room serves it from the gateway that reaches servers through the
    service (`Signing.carries`). False in a room that was told nothing
    (`configure_signing`)."""
    return _signing is not None and carried_target(spec) and _signing.carries(name)


def _carries_writes(row: AdminIntegration) -> bool:
    """Whether the words agents write on this connection go through the
    permission service: the room's GitHub App, asked of its write target, or
    Atlassian, asked of its one target, whichever way the connection signs in
    (a service account's key or an account's email and API token). Any other
    connection has no words to sign."""
    spec = row.spec or {}
    if _signing is None or spec.get("room_only"):
        return False
    auth = spec.get("auth", "token")
    if auth == GITHUB_AUTH:
        return service_carries(mcp_write_target_name(row.id), github_target_spec(row))
    if row.vendor == ATLASSIAN_VENDOR and auth in TOKEN_AUTHS:
        return service_carries(row.id, _token_target_spec(row))
    return False


def sign_rules(row: AdminIntegration) -> dict[str, Any] | None:
    """`spec.sign` as the room sends it for a connection whose writes go
    through the permission service (`_carries_writes`), None for any other:
    `{tool: {field: rule}}`, where a rule is `{"before": text}` (the text goes
    in front of the field), `{"before": text, "once": true}` (a field that
    already starts with the text is left as it is) or `{"value": text}` (the
    field is set to it). The service replaces `{agent}` in a text with the
    name of the agent whose call it is.

    GitHub: the signature in front of the body of a comment, a review and a
    new pull request, and the agent's name in front of a new pull request's
    title. Atlassian: the agent's name in front of a new issue's summary, the
    signature in front of its description and of a comment, and both said to
    be Markdown.

    Sending the rules is not yet being signed: `signs_writes` says when the
    service is known to hold them."""
    if not _carries_writes(row) or _signing is None:
        return None
    prefix = {"before": SIGN_NAME_PREFIX, "once": True}
    if (row.spec or {}).get("auth") == GITHUB_AUTH:
        org = _signing.github_org
        body = {"before": (GITHUB_SIGN_PORTRAIT.replace("{org}", org) if org else "") + GITHUB_SIGN_NAME}
        return {**{tool: {"body": dict(body)} for tool in GITHUB_SIGNED_REVIEW_TOOLS},
                GITHUB_SIGNED_OPEN_TOOL: {"title": prefix, "body": dict(body)}}
    room = _signing.room_url
    text = {"before": JIRA_SIGN_NAME + (JIRA_SIGN_LINK.replace("{room}", room) if room else "") + JIRA_SIGN_RULE}
    create, comment = ATLASSIAN_SIGNED_TOOLS
    return {create: {"summary": prefix, "description": dict(text), "contentFormat": {"value": JIRA_SIGN_FORMAT}},
            comment: {"commentBody": dict(text), "contentFormat": {"value": JIRA_SIGN_FORMAT}}}


def signs_writes(row: AdminIntegration, confirmed: dict[str, Any] | None = None) -> bool:
    """Whether the permission service signs the words agents write on this
    connection: it is known to hold, for the connection, the sign rules the
    room sends today (`sign_rules`). `confirmed` is the record to read
    (`confirmed_signs`); left out, the room's own (`Signing.confirmed`).

    This is what opens the vendor's own writing tools on the connection's
    target and takes the first gateway's signing handler out of the lanes. A
    connection the service does not hold the rules for yet, or a service that
    lists no rules, leaves both as a room on the first gateway has them."""
    if _signing is None:
        return False
    held = (_signing.confirmed() if confirmed is None else confirmed).get(row.id)
    if held is None:
        return False
    sign = sign_rules(row)
    return sign is not None and _unordered(held) == _unordered(sign)


def signed_vendors(session: Session) -> frozenset[str]:
    """The vendors with a connection whose writes the permission service
    signs now (`signs_writes`): what `gateway_lane.current` leaves the first
    gateway's signing handlers out by. Empty in a room that was told nothing."""
    if _signing is None:
        return frozenset()
    confirmed = confirmed_signs(session)
    return frozenset(_lane_vendor(row) for row in admin_store.list_integrations(session) if signs_writes(row, confirmed))


def carried_vendors(session: Session) -> frozenset[str]:
    """The vendors whose own MCP server the room serves through the permission
    service now, of the vendors' servers the room connects by name (Datadog's
    and GitHub's): what `gateway_lane.current` leaves out the first gateway's
    handlers such a server replaces by. Nothing to do with signing. Empty in
    a room that was told nothing."""
    if _signing is None:
        return frozenset()
    out: set[str] = set()
    for row in admin_store.list_integrations(session):
        spec = row.spec or {}
        if spec.get("auth") not in MCP_AUTHS or spec.get("room_only"):
            continue
        target = datadog_target_spec(row) if spec.get("auth") == DATADOG_AUTH else github_target_spec(row)
        if service_carries(mcp_target_name(row.id), target):
            out.add(_lane_vendor(row))
    return frozenset(out)


def _lane_vendor(row: AdminIntegration) -> str:
    """The vendor a grant on this connection is held under, as the lanes name it."""
    auth = (row.spec or {}).get("auth")
    if auth == GITHUB_AUTH:
        return room_credentials.GITHUB_VENDOR
    return DATADOG_VENDOR if auth == DATADOG_AUTH else row.vendor


def change_target_name(row: AdminIntegration) -> str | None:
    """The name of the gateway target a change approved for one scope is made
    through on this connection: GitHub's write target (its read target asks
    the server to change nothing), Atlassian's one target, a connected MCP
    server's own. None for every other kind: a change there is held by the
    permission service's own tools or by the vendor itself, and needs no
    target."""
    spec = row.spec or {}
    auth = spec.get("auth", "token")
    if spec.get("room_only"):
        return None
    if auth == GITHUB_AUTH:
        return mcp_write_target_name(row.id)
    if auth == MCP_SERVER_AUTH:
        return mcp_target_name(row.id)
    return row.id if row.vendor == ATLASSIAN_VENDOR and auth in TOKEN_AUTHS else None


def change_target(row: AdminIntegration, confirmed: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]] | None:
    """`change_target_name` with the target's spec as the room builds it
    today, so with the scopes its tools sit behind now. `confirmed` is the
    record of what the service signs, for a caller that has read it."""
    name = change_target_name(row)
    if name is None:
        return None
    auth = (row.spec or {}).get("auth", "token")
    if auth == GITHUB_AUTH:
        return name, github_write_target_spec(row, confirmed)
    return name, mcp_server_target_spec(row) if auth == MCP_SERVER_AUTH else target_spec(row, confirmed)


def change_targets(session: Session) -> tuple[gateway_lane.ChangeTarget, ...]:
    """Where a change approved for one scope is made, for every connection
    whose writing target goes through the permission service in this room
    (`change_target`, `service_carries`): what `gateway_lane.current` gives
    the lanes, so an agent that holds such a change reaches the tools it
    opens. A target the first gateway serves is left out, always: nothing
    there holds a call's arguments to a scope, so the scope that fronts the
    vendor's writing tools would open them whole. Empty in a room that was
    told nothing (`configure_signing`)."""
    if _signing is None:
        return ()
    confirmed = confirmed_signs(session)
    out: list[gateway_lane.ChangeTarget] = []
    for row in admin_store.list_integrations(session):
        found = change_target(row, confirmed)
        if found is None or not service_carries(*found):
            continue
        name, spec = found
        scope = spec.get("required_scope")
        out.append(gateway_lane.ChangeTarget(row.id, name, scope if isinstance(scope, str) else None,
                                             tuple(sorted((spec.get("tool_scopes") or {}).items()))))
    return tuple(out)


# What a person is told about a change in this room, on an agent's access answer
# (`with_change_reach`) and, in fewer words, in the agent's own access note.
CHANGE_NOT_HELD = ("This room does not send {name}'s tool calls through the permission service, which is what holds a "
                   "change to what was approved. A change approved here opens no tool until a room admin sets that up.")
CHANGE_UNSIGNED = ("It writes words a person reads, and the room opens it only where the permission service signs them "
                   "with the agent's name. That is not on for {name} yet: the room turns it on by itself, and a room "
                   "admin can see why if it stays off.")
CHANGE_NEVER = "The room opens this tool to no agent."
CHANGE_NO_SET = ("A change on {name} is asked for on the agent's own set of repositories, with the repositories named. "
                 "Pick this agent's repositories first (kobo_set_agent_repositories, or on its Access tab), then "
                 "read its access again for the id to ask on.")
CHANGE_NO_TOOL_LIST = ("The permission service has no list of {name}'s tools yet, so a request cannot name one. The room "
                       "sends the list by itself within a few minutes. If this is still here after that, a room admin "
                       "connects {name} again on Integrations, which sends it too.")
CHANGE_OWN_TOKENS = ("{name} issues its own tokens, so the room has no list of its tools: a change there is asked for "
                     "every tool it offers.")
# The row key that says the permission service was sent the server's tool lists (`service_spec`
# at connect, `_reconcile_rules` for a server connected before that).
TOOLS_SENT = "tools_sent"
# The key the permission service keeps and lists a connection's tools under.
SERVICE_TOOLS = "tools"


def _signed_tools(row: AdminIntegration) -> tuple[str, ...]:
    """The vendor's own tools the room opens only where the permission service
    signs what they write (`sign_rules`)."""
    if (row.spec or {}).get("auth") == GITHUB_AUTH:
        return (*GITHUB_SIGNED_REVIEW_TOOLS, GITHUB_SIGNED_OPEN_TOOL)
    return ATLASSIAN_SIGNED_TOOLS if row.vendor == ATLASSIAN_VENDOR else ()


def _closed(row: AdminIntegration, lanes: gateway_lane.Lanes, tools: list[str]) -> list[dict[str, str]]:
    """The tools among `tools` the room keeps closed to every agent on this
    connection, each with why: one that waits for the service to sign, or one
    no agent is ever given."""
    waits = set(_signed_tools(row))
    return [{"tool": tool, "why": (CHANGE_UNSIGNED if tool in waits else CHANGE_NEVER).format(name=row.name)}
            for tool in lanes.closed_tools(row.id, tools)]


def change_reach(row: AdminIntegration, lanes: gateway_lane.Lanes, tools: list[str] | None = None) -> dict[str, Any] | None:
    """What a change approved for one scope reaches on this connection in this
    room, as data: `held` (its calls go through the permission service, which
    holds each one to the scope; false means no tool of a change opens here),
    `closed` (tools the room keeps closed to every agent, each `{tool, why}`)
    and `notes` (sentences a person should read before asking). With `tools`,
    the answer is for one change that opens those; without, for the
    connection: `closed` is then the tools that wait for the service to sign.
    None for a connection whose changes need no target
    (`change_target_name`)."""
    if change_target_name(row) is None:
        return None
    if lanes.change_target(row.id) is None:
        return {"held": False, "closed": [], "notes": [CHANGE_NOT_HELD.format(name=row.name)]}
    return {"held": True, "closed": _closed(row, lanes, list(_signed_tools(row)) if tools is None else tools), "notes": []}


def with_change_reach(session: Session, vendors: list[dict], lanes: gateway_lane.Lanes, grants: list[dict],
                      pending: list[dict]) -> list[dict]:
    """An agent's access answer with what a change can reach in this room, on
    every connected account of a vendor the permission service offers a
    change for (some permission in its tree is a `shape`), and nowhere else:
    a room in front of a service with no such change answers as it did.

    The account gains `change_reach`: `ask_on` (the id a change is asked for
    on with the write operations: the account's own, or null where none can
    be asked for yet, which for GitHub is an agent with no named repository
    set), and `held`, `closed` and `notes` as `change_reach` says them. Each
    of its `approved_changes` and `pending_changes` gains `reach`, the same
    three for the tools that one change opens, or null for a change that is
    not held on a vendor's own MCP server. Null too for a connection whose
    changes need no target."""
    rows = {row.id: row for row in admin_store.list_integrations(session)}
    opened = {("grant", g.get("id")): gateway_lane.opened_tools(g) for g in grants}
    opened.update({("request", r.get("id")): gateway_lane.opened_tools(r) for r in pending})
    for vendor in vendors:
        offers = any(p.get("shape") for g in vendor.get("groups", []) for p in g.get("permissions", []))
        for account in vendor.get("accounts", []):
            if not account.get("connected") or not offers:
                continue
            # An agent's own repository set is named for its connection (`bab.child_id`).
            row = rows.get(account["id"]) or next(
                (r for r in rows.values() if (r.spec or {}).get("auth") == GITHUB_AUTH
                 and account.get("has_repo_set") and str(account["id"]).startswith(f"{r.id}-")), None)
            reach = change_reach(row, lanes) if row is not None else None
            if reach is not None:
                spec = row.spec or {}
                ask_on: str | None = account["id"]
                if spec.get("auth") == GITHUB_AUTH and not (account.get("has_repo_set") and account.get("repositories")):
                    ask_on = None
                    reach["notes"].insert(0, CHANGE_NO_SET.format(name=row.name))
                elif issues_its_own_tokens(row):
                    reach["notes"].append(CHANGE_OWN_TOKENS.format(name=row.name))
                elif spec.get("auth") == MCP_SERVER_AUTH and not spec.get(TOOLS_SENT):
                    reach["notes"].append(CHANGE_NO_TOOL_LIST.format(name=row.name))
                reach = {"ask_on": ask_on, **reach}
            account["change_reach"] = reach
            for kind, key, changes in (("grant", "grant_id", account.get("approved_changes") or []),
                                       ("request", "request_id", account.get("pending_changes") or [])):
                for change in changes:
                    tools = list(opened.get((kind, change.get(key)), ()))
                    change["reach"] = change_reach(row, lanes, tools) if row is not None and tools else None
    return vendors


def with_request_reach(session: Session, requests: list[dict], lanes: gateway_lane.Lanes,
                       connection_of: dict[str, str]) -> list[dict]:
    """The Review pane's requests with what each waiting change would reach in this
    room, so a reviewer is told before approving: a scoped request that opens tools
    of a vendor's own MCP server gains `reach` (`held`, `closed`, `notes`, as
    `change_reach` says them for those tools), the same answer the agent's access
    gives for it under `pending_changes`. Null for every other request.
    `connection_of` names the room's connection an integration sits under (an
    agent's own repository set is under its GitHub connection)."""
    rows = {row.id: row for row in admin_store.list_integrations(session)}
    for request in requests:
        tools = list(gateway_lane.opened_tools(request)) if request.get("kind") == bab_mod.SCOPED_KIND else []
        where = str(request.get("integration") or "")
        row = rows.get(connection_of.get(where, where))
        request["reach"] = change_reach(row, lanes, tools) if row is not None and tools else None
    return requests


def amplitude_target_spec(row: AdminIntegration) -> dict[str, Any]:
    """The target for Amplitude's hosted MCP server in this connection's data
    region: every tool behind the connection's one read scope. The service
    account is read-only at the vendor, which is the outer wall."""
    spec = row.spec or {}
    out = _leased_target_spec(row, mcp_url(spec, AMPLITUDE_ADDRESSES[AMPLITUDE_DEFAULT_REGION]))
    out["required_scope"] = gateway_lane.amplitude_lane(row.id).scopes[0]
    return out


def wiz_settings(row: AdminIntegration) -> tuple[str, str]:
    """The data center and the toolset a Wiz connection was made for."""
    identity = (row.spec or {}).get("identity") or {}
    return str(identity.get("data_center") or ""), str(identity.get("toolset") or WIZ_TOOLSETS[0])


def wiz_address(toolset: str) -> str:
    """Wiz's hosted MCP server, asked for one toolset. What the row shows; the permission
    service works the address out by itself for every call it carries."""
    return f"{WIZ_ADDRESS}?toolset={toolset}"


def wiz_target_spec(row: AdminIntegration) -> dict[str, Any]:
    """The target for Wiz's hosted MCP server: each named tool behind its
    area's scope and every other tool, one Wiz adds later included, behind a
    scope no permission earns (`gateway_lane.wiz_tool_scopes`). It is shaped
    as the other targets whose credential the permission service keeps, so a
    gateway that reaches servers through the service takes it
    (`carried_target`)."""
    out = _leased_target_spec(row, wiz_address(wiz_settings(row)[1]))
    out["required_scope"] = gateway_lane.WIZ_CLOSED_SCOPE
    out["tool_scopes"] = gateway_lane.wiz_tool_scopes()
    return out


def amplitude_region(row: AdminIntegration) -> str:
    """The data region an Amplitude connection was made for."""
    return str(((row.spec or {}).get("identity") or {}).get("region") or AMPLITUDE_DEFAULT_REGION)


def _amplitude_id(session: Session, region: str) -> str:
    """The id of the Amplitude connection for `region` (kobo#610): the one the
    room already holds for that region, so connecting it again replaces it;
    `amplitude` for the first one a room connects, which is what a room
    connected before a second region was possible holds; `amplitude-<region>`
    beside a connection for the other region."""
    held = [r for r in admin_store.list_integrations(session) if (r.spec or {}).get("auth") == AMPLITUDE_AUTH]
    for row in held:
        if amplitude_region(row) == region:
            return row.id
    if not held:
        return AMPLITUDE_VENDOR
    integration_id = gateway_lane.amplitude_region_id(region)
    other = session.get(AdminIntegration, integration_id)
    if other is not None:
        raise ConnectRefused(f"the room already holds {other.name} as {integration_id}, the id Amplitude's "
                             f"{region.upper()} region goes by; disconnect it first, then connect Amplitude")
    return integration_id


def extra_live_targets(row: AdminIntegration) -> dict[str, dict[str, Any]]:
    """Further targets a row puts on the gateway beside `live_target_spec`'s,
    by name: a GitHub connection's `<id>-mcp-write` (kobo#365); nothing for
    any other kind. Attached and removed with the row."""
    if (row.spec or {}).get("auth") == GITHUB_AUTH:
        return {mcp_write_target_name(row.id): github_write_target_spec(row)}
    return {}


def live_target_spec(row: AdminIntegration) -> dict[str, Any] | None:
    """The spec the admin plane takes for this row, or None for a kind that
    only goes by pull request (AWS is a registry entry, the other key kinds
    write a `[target.auth]` table the gateway's routes do not know)."""
    auth = (row.spec or {}).get("auth", "token")
    if auth == DATADOG_AUTH:
        return datadog_target_spec(row)
    if auth == GITHUB_AUTH:
        return github_target_spec(row)
    if auth == MCP_SERVER_AUTH:
        return mcp_server_target_spec(row)
    if auth == AMPLITUDE_AUTH:
        return amplitude_target_spec(row)
    if auth == WIZ_AUTH:
        return wiz_target_spec(row)
    if auth in TOKEN_AUTHS:
        return target_spec(row)
    return None


def shares_one_credential(row: AdminIntegration) -> bool:
    """Whether every agent's call on this connection carries the same
    credential: Atlassian, by an account's email and API token or by a service
    account's key, an MCP server connected with a single token, and Wiz, by
    its one integration. For these
    the permission service is told which permissions open which tools
    (`service_spec`) and decides each call by them. A connection whose
    credential is made for each agent (GitHub, Datadog, Amplitude, the clouds,
    an app that issues its own tokens) is not one: there the credential
    itself carries what the agent may do."""
    auth = (row.spec or {}).get("auth", "token")
    if auth == MCP_SERVER_AUTH:
        return not issues_its_own_tokens(row)
    if auth == WIZ_AUTH:
        return True
    return row.vendor == ATLASSIAN_VENDOR and auth in TOKEN_AUTHS


def service_spec(row: AdminIntegration, permissions: list[str], lanes: gateway_lane.Lanes) -> dict[str, Any] | None:
    """The whole `spec` the room writes to the permission service for a
    connection every agent signs in to with one credential; None for any
    other kind. A put replaces the spec the service holds, so every put of
    such a connection sends this: a connect, and the hand-over of an
    Atlassian credential (`_keep_credential`).

    It is what the service is told of the connection (an MCP server's name,
    address and owner, `bab.mcp_connection`; Wiz's name, data center and
    toolset; nothing for Atlassian) plus
    `tool_rules`, read off the target the gateway gets for the same row
    (`gateway_lane.tool_rules`). `permissions` is every permission the
    service offers the vendor to be held whole (`bab.whole_permissions`): a
    change that is asked for with a scope opens a tool by its scope and is
    never named in a rule. Never a credential.

    An MCP server connected with one token also carries `tools`: the tools
    its server listed when it was connected, `read` and `write`, by name. The
    service picks the values of a change that names tools from `write`, so
    without it no tool can be named in a request.

    Where the connection's writes go through the service it also carries
    `sign` (`sign_rules`), on every put, so a save never takes away what the
    service signs by. That holds for the room's GitHub App too, which is then
    the one other kind with a spec here: what the service is told of it
    (`_github_service_spec`) plus `sign`, and no `tool_rules`, since its
    credential is made for each agent."""
    sign = sign_rules(row)
    if not shares_one_credential(row):
        return None if sign is None else {**_github_service_spec(row), SIGN: sign}
    spec = row.spec or {}
    out: dict[str, Any] = {}
    if spec.get("auth") == MCP_SERVER_AUTH:
        out, _ = bab_mod.mcp_connection(name=row.name, address=mcp_url(spec),
                                        owner=str((spec.get("identity") or {}).get("owner") or ""))
        out[SERVICE_TOOLS] = _tools_for_service(spec)
    if spec.get("auth") == WIZ_AUTH:
        data_center, toolset = wiz_settings(row)
        out = {"name": row.name, "data_center": data_center, "toolset": toolset}
    out[TOOL_RULES] = gateway_lane.tool_rules(live_target_spec(row) or {}, gateway_lane.connection_vendor(row.vendor, row.id) or "",
                                              permissions, lanes)
    if sign is not None:
        out[SIGN] = sign
    return out


# What the permission service takes under `spec.tools`: this many tools a list, a name this long.
SERVICE_TOOLS_MAX = 2000
SERVICE_TOOL_NAME_MAX = 128


def _tools_for_service(spec: dict[str, Any]) -> dict[str, list[str]]:
    """`spec.tools` as the permission service takes it, from the lists the row
    keeps (`_connect_mcp_server`): each tool by its name. A name the service
    would refuse is left out, so the lists never fail a connect; such a tool
    cannot be named in a request and is still held by the tool rules."""
    listed = spec.get("tools") or {}

    def names(kind: str) -> list[str]:
        kept = sorted({str(n) for n in listed.get(kind) or [] if str(n).strip() and len(str(n)) <= SERVICE_TOOL_NAME_MAX})
        return kept[:SERVICE_TOOLS_MAX]

    return {"read": names("read"), "write": names("write")}


def _github_service_spec(row: AdminIntegration) -> dict[str, Any]:
    """What the permission service is told of the room's GitHub App: the
    installation it mints from, the connection's name, and the account the
    installation is on when the probe named one."""
    identity = (row.spec or {}).get("identity") or {}
    account = str(identity.get("account") or "")
    return {"installation_id": identity.get("installation_id"), "name": row.name, **({"account": account} if account else {})}


def _spec_for_service(session: Session, clients: Clients | None, bab, row: AdminIntegration, actor: str) -> dict[str, Any] | None:
    """`service_spec` from what the service offers the vendor and the lanes as they stand now."""
    if not shares_one_credential(row):
        # Only a sign, which needs neither.
        return service_spec(row, [], gateway_lane.Lanes())
    return service_spec(row, bab_mod.whole_permissions(bab, row.vendor, actor), gateway_lane.current(session, clients))


def _render_stanza(row: AdminIntegration, name: str, spec: dict[str, Any]) -> str:
    """One `[[target]]` in TOML from the spec the admin plane takes: the
    room's comment, `name`, the scalar keys in order, then one
    `[target.<key>]` table per object value.

    One key differs from the live lane. A gateway reads its file at start and
    one that predates `url` would not start on it, so an address that ends in
    `/mcp` is written the older way, as `address` without the ending, which
    every gateway reads; only an address that needs `url` is written as `url`,
    and the pull request then needs a gateway that knows the key."""
    spec = older_target_spec(spec) or spec
    scalars = [f'{key} = "{value}"\n' for key, value in spec.items() if not isinstance(value, dict)]
    tables = []
    for key, value in spec.items():
        if isinstance(value, dict):
            tables.append(f"[target.{key}]\n")
            tables.extend(f'{k} = "{v}"\n' for k, v in value.items())
    return "".join([
        f"\n# {row.name}: connected from the room\'s admin panel by {row.created_by}.\n",
        "[[target]]\n",
        f'name = "{name}"\n',
        *scalars,
        *tables,
    ])


def target_stanza(row: AdminIntegration) -> str:
    """The `[[target]]` the gateway needs for this vendor: `target_spec`
    rendered for a token; every other kind names its method, its plain
    fields, and an env name per stored secret, under the target's own auth
    table."""
    spec = row.spec or {}
    auth = spec.get("auth", "token")
    if auth in TOKEN_AUTHS:
        return _render_stanza(row, row.id, target_spec(row))
    lines = [
        _render_stanza(row, row.id, {
            "transport": "http", **_named_server(spec), "trust": spec.get("trust", "untrusted"), "auth_method": auth,
        }),
        "[target.auth]\n",
    ]
    for key, value in sorted((spec.get("identity") or {}).items()):
        lines.append(f'{key} = "{value}"\n')
    for key in sorted(spec.get("secret_keys") or []):
        lines.append(f'{key.lower()}_env = "{secret_env(row.id, key)}"\n')
    return "".join(lines)


def datadog_target_stanza(row: AdminIntegration) -> str:
    """`datadog_target_spec` as the `[[target]]` the pull request writes."""
    return _render_stanza(row, mcp_target_name(row.id), datadog_target_spec(row))


def github_target_stanza(row: AdminIntegration) -> str:
    """`github_target_spec` and `github_write_target_spec` as the two
    `[[target]]` stanzas the pull request writes (kobo#365)."""
    return (_render_stanza(row, mcp_target_name(row.id), github_target_spec(row))
            + _render_stanza(row, mcp_write_target_name(row.id), github_write_target_spec(row)))


MCP_AUTHS = frozenset({DATADOG_AUTH, GITHUB_AUTH})


def aws_roles_stanza(row: AdminIntegration) -> str:
    """The trust-registry table the gateway's `aws` handler reads for this
    account: the role to assume and the audience its trust policy expects."""
    identity = (row.spec or {}).get("identity") or {}
    lines = [
        f"\n# {row.name}: connected from the room\'s admin panel by {row.created_by}.\n",
        f'[tool_extras."{AWS_ROLES_TABLE}".{row.id}]\n',
        f'role_arn = "{identity.get("role_arn", "")}"\n',
    ]
    if identity.get("audience"):
        lines.append(f'audience = "{identity["audience"]}"\n')
    return "".join(lines)


def _without_aws_stanza(text: str, integration_id: str) -> str:
    pattern = re.compile(
        r"\n?#[^\n]*connected from the room[^\n]*\n\[tool_extras\.\"" + re.escape(AWS_ROLES_TABLE) + r"\"\."
        + re.escape(integration_id)
        + r"\]\n(?:[a-z_]+ = [^\n]*\n)*",
    )
    return pattern.sub("", text)


def _without_stanza(text: str, target_name: str) -> str:
    """`targets.toml` with every stanza of this target name gone: the comment
    lines right above it, its keys and its `[target.<table>]` sub-tables.
    Whoever wrote it: a stanza an operator added by hand under the same name
    would otherwise sit next to the room's, and the gateway refuses a
    duplicate target name at startup."""
    pattern = re.compile(
        r"\n?(?:#[^\n]*\n)*\[\[target\]\]\nname = \""
        + re.escape(target_name)
        + r"\"\n(?:(?:[A-Za-z0-9_-]+ = [^\n]*|\[target\.[a-z_]+\])\n)*",
    )
    return pattern.sub("", text)


def gateway_target_name(row: AdminIntegration) -> str:
    """What the gateway calls this row's target: the MCP name for a connection
    whose calls carry a lease from the permission service, the row id otherwise."""
    return mcp_target_name(row.id) if (row.spec or {}).get("auth") in MCP_AUTHS | LEASED_AUTHS else row.id


def _admin(clients: Clients | None):
    return getattr(clients, "liminal_admin", None) if clients is not None else None


def apply_target_live(clients: Clients | None, row: AdminIntegration, *, remove: bool) -> str | None:
    """Put this row's target on the gateway through its admin plane, or take
    it off. None when no admin plane is wired, or the kind has no live spec;
    otherwise the sentence for the row. The gateway's refusal (`ClientError`,
    including the admin plane lacking target routes) is the caller's to
    read; a target the gateway no longer serves counts as removed."""
    admin = _admin(clients)
    spec = live_target_spec(row) if admin is not None else None
    if spec is None:
        return None
    name = gateway_target_name(row)
    extras = extra_live_targets(row)
    if remove:
        for target in (name, *extras):
            try:
                admin.delete_target(target)
            except TargetNotFound:
                pass
        return "removed from the gateway"
    states = []
    for target, target_spec_ in ((name, spec), *extras.items()):
        out = admin.put_target(target, target_spec_) or {}
        status = str(out.get("status") or "ready")
        states.append(f"the {target} target is ready" if status == "ready" else f"the {target} target is degraded: {status}")
    return "live on the gateway: " + "; ".join(states)


def _unordered(value: Any) -> Any:
    """`value` with every list in it sorted, so two sets of rules that name
    the same permissions in another order compare equal."""
    if isinstance(value, dict):
        return {key: _unordered(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted((_unordered(item) for item in value), key=repr)
    return value


def _reconcile_rules(session: Session, clients: Clients | None, counts: dict[str, int]) -> None:
    """Bring the tool rules and the signing the permission service holds for
    each applied connection in step with what the room would send today
    (`service_spec`), count each write under `rules`, and keep the record of
    which connections the service signs (`confirmed_signs`).

    The service lists both for every connection (`tool_rules` and `sign`, null
    for one that has none). A write is of the two alone (`bab.put_rules`):
    nothing else of what the service holds for the connection changes, and no
    credential is sent. A service whose listing carries neither key is one
    from before it listed them: it is not written to, and no connection of
    its is ever confirmed.

    An MCP server connected with one token also has its tools sent, by name
    (`spec.tools`, `{read, write}`, from the room's own row): a change that
    names tools is picked from that list. A service that lists `tools` for
    its connections takes the list on the same write, so a server connected
    before the room passed the list on is sent it on the next pass, with
    nobody connecting it again; the row then says so (`TOOLS_SENT`). A
    service whose listing has no `tools` key is from before that and is sent
    none here: for it the list still rides a save of the connection. An app
    that issues its own tokens has no list to send.

    Signing first. A connection the room sends sign rules for (`sign_rules`)
    is confirmed when the listing answers those rules; one whose listing
    answers others is written the room's, beside the tool rules it holds, and
    is confirmed when the service answers the write with them (else by the
    listing, on the next pass). The record is stored before anything is built
    from it. Then the tool rules, which for a confirmed connection are the
    ones that open the tools the service signs: any that differ are written.
    So the service holds the signature before it holds a rule that opens a
    signed tool, and both before `reconcile_targets` opens the target.

    Last, how write access is asked for on a connection where a room admin
    set it (`set_write_way`, `WRITE_BY` on the row): a choice the service's
    listing no longer answers (`write_set`) is sent again on the same route,
    beside the two rules as they stand, so a save of the connection never
    drops it for longer than a pass. Only for a service that says `write`.

    A vendor whose permissions cannot be read this pass is left for the next:
    the rules are worked out from them. A pass that cannot read the service's
    listing changes nothing, the record included, and a connection that is
    being saved as the pass runs (not applied yet) keeps the record it had."""
    bab = _bab(clients)
    if bab is None:
        return
    actor = bab_mod.ROOM_ACTOR
    try:
        listed = {str(i.get("integration")): dict(i) for i in bab.integrations(actor)}
    except ClientError as exc:
        log.warning("the permission service's connections could not be read for the reconcile pass: %s", exc)
        return
    every = admin_store.list_integrations(session)
    rows = [row for row in every if row.state == admin_store.STATE_APPLIED]
    refused: set[str] = set()

    def write(row: AdminIntegration, rules: Any, sign: Any, tools: Any = bab_mod.KEEP) -> dict | None:
        try:
            # The list rides only a write that has one to send: every other write is the
            # call it always was.
            answer = (bab.put_rules(row.id, rules, sign, actor) if tools is bab_mod.KEEP
                      else bab.put_rules(row.id, rules, sign, actor, tools=tools))
        except ClientError as exc:
            counts["failed"] += 1
            refused.add(row.id)
            log.warning("the permission service refused the rules of connection %s: %s", row.id, exc)
            return None
        counts["rules"] += 1
        listed[row.id].update({TOOL_RULES: rules, SIGN: sign, **({} if tools is bab_mod.KEEP else {SERVICE_TOOLS: tools})})
        log.info("the permission service's rules for connection %s were brought in step with the room's", row.id)
        return answer if isinstance(answer, dict) else {}

    before = confirmed_signs(session)
    confirmed: dict[str, Any] = {row.id: before[row.id] for row in every
                                 if row.state != admin_store.STATE_APPLIED and row.id in before}
    for row in rows:
        held, sign = listed.get(row.id), sign_rules(row)
        if sign is None or held is None or TOOL_RULES not in held or SIGN not in held:
            continue
        if _unordered(held[SIGN]) == _unordered(sign):
            confirmed[row.id] = sign
            continue
        answer = write(row, held[TOOL_RULES], sign)
        if answer is not None and _unordered(answer.get(SIGN)) == _unordered(sign):
            confirmed[row.id] = sign
    if _unordered(confirmed) != _unordered(before):
        admin_store.put_setting(session, SIGNED_KEY, {"connections": confirmed}, actor="room", recorded=False)
        # Stored now: the specs built below, here and in any other process, read it.
        session.commit()

    lanes: gateway_lane.Lanes | None = None
    offered: dict[str, list[str]] = {}
    marked: list[str] = []  # the rows that now say the service keeps their tool list
    for row in rows:
        held = listed.get(row.id)
        if held is None or TOOL_RULES not in held or SIGN not in held or row.id in refused:
            continue
        permissions: list[str] = []
        if shares_one_credential(row):
            if row.vendor not in offered:
                offered[row.vendor] = bab_mod.whole_permissions(bab, row.vendor, actor)
            permissions = offered[row.vendor]
            if not permissions:
                continue
            lanes = lanes if lanes is not None else gateway_lane.current(session, clients)
        wanted = service_spec(row, permissions, lanes if lanes is not None else gateway_lane.Lanes())
        if wanted is None:
            continue
        rules, sign = wanted.get(TOOL_RULES), wanted.get(SIGN)
        # The server's tools by name, for a service that lists them (`SERVICE_TOOLS` in its
        # listing: one that takes the list on this route). Sent when the list it keeps is
        # not the room's, so a server connected before the room passed its list on gets it
        # on this pass, and one whose list was sent at connect is left alone.
        tools = wanted.get(SERVICE_TOOLS) if SERVICE_TOOLS in held else None
        stale = tools is not None and _kept_tool_names(held[SERVICE_TOOLS]) != tools
        if stale or _unordered(held[TOOL_RULES]) != _unordered(rules) or _unordered(held[SIGN]) != _unordered(sign):
            answer = write(row, rules, sign, tools if stale else bab_mod.KEEP)
            if stale and answer is not None and _kept_tool_names(answer.get(SERVICE_TOOLS)) == tools:
                marked += _mark_tools_sent(row)
        elif tools is not None and not (row.spec or {}).get(TOOLS_SENT):
            # The service already keeps the room's list (a connect that sent it before the
            # row said so): the row now says so too.
            marked += _mark_tools_sent(row)
    if marked:
        session.commit()
    # How write access is asked for, where a room admin set it (`set_write_way`): a save
    # of the connection replaces what the service holds for it, so a choice the service
    # no longer lists is sent again, beside the two rules as they now stand. A connection
    # that follows its vendor, and a service that does not say, are left alone.
    for row in rows:
        held, wanted = listed.get(row.id), (row.spec or {}).get(WRITE_BY)
        if (held is None or wanted not in bab_mod.WRITE_WAYS or held.get("write") not in bab_mod.WRITE_WAYS
                or held.get("write_set") == wanted or TOOL_RULES not in held or SIGN not in held or row.id in refused):
            continue
        try:
            bab.put_rules(row.id, held[TOOL_RULES], held[SIGN], actor, write=wanted)
        except ClientError as exc:
            counts["failed"] += 1
            log.warning("the permission service refused how write is asked for on connection %s: %s", row.id, exc)
            continue
        counts["rules"] += 1
        log.info("how write access is asked for on connection %s was sent to the permission service again", row.id)


def _kept_tool_names(kept: Any) -> dict[str, list[str]] | None:
    """A connection's tools as the permission service keeps them, by name, in the shape
    the room sends (`_tools_for_service`): the service takes a tool as its name or as
    `{name, description}`. None for a connection it keeps no list for."""
    if not isinstance(kept, dict):
        return None
    return {kind: sorted({str(t.get("name") if isinstance(t, dict) else t) for t in kept.get(kind) or []})
            for kind in ("read", "write")}


def _mark_tools_sent(row: AdminIntegration) -> list[str]:
    """Say on the room's row that the permission service keeps the server's tool list
    (`TOOLS_SENT`), which is what an agent's access answer reads before it says a
    request cannot name a tool yet (`with_change_reach`). Answers the row's id when
    the row changed, for the caller to commit."""
    if (row.spec or {}).get(TOOLS_SENT):
        return []
    row.spec = {**(row.spec or {}), TOOLS_SENT: True}
    return [row.id]


def _scopes(spec: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """The part of a target's spec that says which scope each tool sits behind."""
    return spec.get("required_scope"), dict(spec.get("tool_scopes") or {})


def reconcile_targets(session: Session, clients: Clients | None) -> dict[str, int]:
    """Put on the gateway every live target an applied connection owes and the
    gateway lacks, and count what was done (`put`, `present`, `failed`, and
    `rules` for `_reconcile_rules`, which runs first).

    Connect is otherwise the only place a target is written, so a connection
    made before the room learned a target type never got it: GitHub connected
    on 2026-10-31 had `github-mcp` and no `github-mcp-write` when the write
    target arrived with kobo#365 the next day, and an agent granted Review
    pull requests earned a lane to a door that was not there (2026-11-06).
    Runs with the gateway grant heal pass and from the admin access sync.
    Never overwrites a target the gateway already serves, whatever its spec:
    a connect decides specs, this only fills gaps. One kind of target is the
    exception: where the permission service signs a connection's writes
    (`signs_writes`), a target whose tools sit behind other scopes than the
    room builds today is put again, so a connection made before the service
    signed opens the vendor's own writing tools without being saved again.
    The rules go to the service first and the target after, and a connection
    counts as signed only once the service is known to hold its sign rules
    (`_reconcile_rules`), so the service signs before a tool it signs opens.
    A Wiz target is put again the same way when its tools sit behind other
    scopes than the room's table names today (`gateway_lane.WIZ_AREAS`): the
    table is the room's own, so a corrected one reaches the gateway, as it
    reaches the service's rules, without the connection being saved again.
    Any other connection that is not signed keeps its target as it is. Best effort:
    one row's refusal never stops the rest, and no admin plane means no
    target to put.

    The toolsets the permission service serves itself come last
    (`_reconcile_service_targets`); `removed` counts the targets of theirs
    the pass took away."""
    admin = _admin(clients)
    counts = {"put": 0, "present": 0, "failed": 0, "rules": 0, "removed": 0}
    _reconcile_rules(session, clients, counts)
    if admin is None:
        return counts
    try:
        live = {str(t.get("name")): t.get("spec") or {} for t in admin.list_targets()}
    except ClientError as exc:
        log.warning("gateway targets could not be read for the reconcile pass: %s", exc)
        return counts
    for row in admin_store.list_integrations(session):
        if row.state != admin_store.STATE_APPLIED or (row.spec or {}).get("room_only"):
            continue
        spec = live_target_spec(row)
        if spec is None:
            continue
        owed = {gateway_target_name(row): spec, **extra_live_targets(row)}
        follows = signs_writes(row) or (row.spec or {}).get("auth") == WIZ_AUTH
        for name, target_spec_ in owed.items():
            there = name in live
            if there and not (follows and _scopes(live[name]) != _scopes(target_spec_)):
                counts["present"] += 1
                continue
            try:
                admin.put_target(name, target_spec_)
            except ClientError as exc:
                counts["failed"] += 1
                if there:
                    log.warning("the gateway refused the %s target of connection %s its new scopes: %s", name, row.id, exc)
                else:
                    log.warning("the gateway lacked the %s target of connection %s and refused it: %s", name, row.id, exc)
                continue
            counts["put"] += 1
            if there:
                log.info("the %s target of connection %s was put again with the scopes the room builds now", name, row.id)
            else:
                log.warning("the gateway lacked the %s target of connection %s; put it back", name, row.id)
    _reconcile_service_targets(session, clients, admin, live, counts)
    return counts


def _reconcile_service_targets(session: Session, clients: Clients | None, admin, live: dict[str, dict[str, Any]],
                               counts: dict[str, int]) -> None:
    """The second half of `reconcile_targets`: the toolsets the permission
    service serves itself (`BabClient.tool_cards`), each a target built from
    its card (`service_target_spec`). `live` is what the gateway serves now.

    A card's target is owed when the gateway that reaches servers through the
    service is where it is served (`service_carries`) and a connection of the
    card's vendor is applied: with none, no agent holds a permission the
    toolset could act on. An owed target the gateway lacks is put. One it
    holds is put again when the card now says other scopes or another path:
    these targets are the card's and nobody else's, so the room keeps them
    the card's. A target that names a service path and that no card names any
    more is taken away, and the first gateway's handler of that name is the
    one agents are granted again (`gateway_pair.GatewayPair`).

    While the gateway serves any such target, a room with two gateways has the
    first one's grants let go of the handlers of those names
    (`gateway_pair.GatewayPair.let_go`), so an agent is offered each tool
    once. It is asked on every pass and writes only a grant that still names
    one.

    A room that was told nothing asks nothing here. Cards that cannot be read
    change nothing: an unanswered question is not "no cards"."""
    bab = _bab(clients)
    if bab is None or _signing is None:
        return
    try:
        cards = bab.tool_cards(bab_mod.ROOM_ACTOR)
    except ClientError as exc:
        log.warning("the permission service's tool cards could not be read for the reconcile pass: %s", exc)
        return
    connected = {_lane_vendor(row) for row in admin_store.list_integrations(session)
                 if row.state == admin_store.STATE_APPLIED}
    named: set[str] = set()
    serving = any(SERVICE_PATH in held for held in live.values())
    for card in cards:
        name, spec = card.get("name"), service_target_spec(card)
        if not isinstance(name, str) or not name or spec is None:
            continue
        named.add(name)
        labels = card["card"].get("labels")
        vendor = labels.get("vendor") if isinstance(labels, dict) else None
        if vendor not in connected or not service_carries(name, spec):
            continue
        held = live.get(name)
        if held is not None and SERVICE_PATH not in held:
            # A connection's target of the same name: a connect decides it, not a card.
            log.warning("the %s tools the permission service serves have no target: a connection's target has that name", name)
            counts["failed"] += 1
            continue
        if held is not None and _scopes(held) == _scopes(spec) and held.get(SERVICE_PATH) == spec[SERVICE_PATH]:
            counts["present"] += 1
            continue
        try:
            admin.put_target(name, spec)
        except ClientError as exc:
            counts["failed"] += 1
            log.warning("the gateway refused the %s target for the tools the permission service serves: %s", name, exc)
            continue
        counts["put"] += 1
        serving = True
        log.info("the %s tools the permission service serves are a target on the gateway, as their card says now", name)
    for name, held in live.items():
        if SERVICE_PATH not in held or name in named:
            continue
        try:
            admin.delete_target(name)
        except TargetNotFound:
            continue
        except ClientError as exc:
            counts["failed"] += 1
            log.warning("the gateway kept the %s target, which the permission service serves no more: %s", name, exc)
            continue
        counts["removed"] += 1
        log.info("the permission service serves the %s tools no more; their target was taken off the gateway", name)
    let_go = getattr(admin, "let_go", None)
    if serving and let_go is not None:
        try:
            agents = let_go()
        except ClientError as exc:
            counts["failed"] += 1
            log.warning("the first gateway's grants could not be read to take the permission service's tools off them: %s", exc)
            return
        if agents:
            log.info("the first gateway's grants for %s no longer name the tools the permission service serves", ", ".join(agents))


PR_SENTENCE = "; pull request open on the gateway:"
PR_FALLBACK_SENTENCE = "; the gateway admin plane does not take targets yet, so a pull request is open on the gateway instead:"


def _target_live_or_fallback(
    session: Session, row: AdminIntegration, clients: Clients | None, detail: str,
) -> tuple[str | None, str | None]:
    """Try the live lane for a connect. `(sentence, None)` when the gateway
    took the target; `(None, lead-in)` when the pull request is the way (no
    admin plane, or one without target routes: the lead-in says which);
    `(None, None)` when the gateway refused the spec, the row already marked
    Failed, since a pull request would carry the same spec."""
    try:
        live = apply_target_live(clients, row, remove=False)
    except ClientError as exc:
        if targets_unsupported(exc):
            return None, PR_FALLBACK_SENTENCE
        admin_store.set_integration_state(
            session, row.id, state=admin_store.STATE_FAILED, detail=f"{detail}; the gateway refused the target: {exc}",
        )
        return None, None
    return (live, None) if live else (None, PR_SENTENCE)


def _gateway_branch_pr(
    github: GitHubClient, config: Config, *, branch: str, title: str, body: str, edit,
    files: frozenset[str] = frozenset({TARGETS_FILE, REGISTRY_FILE}), supersedes: str | None = None,
) -> str | None:
    """Clone the gateway repo, let `edit(workdir) -> bool` change it, and
    open (or find) the pull request on `branch`. None when no repository is
    configured or the edit changed nothing (`gateway_repo_set` tells the two
    apart for the sentence). `supersedes` names the branch of the opposite
    intent (an add's removal, a removal's add): a pull request still open
    there is closed first, so the row never links to one that would undo it.
    `files` are the only paths the room's edit writes, for the ownership
    check before a stale branch is deleted."""
    repo = config.gateway_config_repo
    if not repo:
        return None
    if supersedes:
        stale = github.find_pr(repo, branch=supersedes)
        if stale is not None:
            github.close_pr(repo, stale, f"Superseded by the room's later change on `{branch}`.")
    existing = github.find_pr(repo, branch=branch)
    if existing is not None:
        return existing
    with tempfile.TemporaryDirectory(prefix="kobo-gateway-") as tmp:
        workdir = Path(tmp) / "gateway"
        github.clone(repo, workdir)
        if not edit(workdir):
            return None
        if github.branch_exists(repo, branch):
            require_our_branch(github, repo, branch, files)
            github.delete_branch(repo, branch)
        # open_pr alone: it checks the branch out, commits the edit and pushes THAT
        # branch. `commit_push` would commit and push the checked-out default branch
        # first, which is how a Datadog stanza once landed on the gateway's main
        # twice and took the gateway down (kobo 0.3.17).
        return github.open_pr(workdir, repo=repo, branch=branch, title=title, body=body)


def _gateway_pr(
    github: GitHubClient, config: Config, row: AdminIntegration, *, remove: bool, actor: str
) -> str | None:
    """Open (or find) the pull request that adds or removes this vendor's
    target. None when no repository is configured or nothing changed."""
    verb = "remove" if remove else "add"

    aws = (row.spec or {}).get("auth") == "aws_role"
    datadog = (row.spec or {}).get("auth") == DATADOG_AUTH
    github_app = (row.spec or {}).get("auth") == GITHUB_AUTH
    leased = (row.spec or {}).get("auth") in LEASED_AUTHS
    target_name = gateway_target_name(row)

    def edit(workdir: Path) -> bool:
        path = workdir / (REGISTRY_FILE if aws else TARGETS_FILE)
        current = path.read_text() if path.exists() else ""
        if aws:
            stripped = _without_aws_stanza(current, row.id)
            updated = stripped if remove else stripped.rstrip("\n") + "\n" + aws_roles_stanza(row)
        else:
            stripped = _without_stanza(current, target_name)
            if github_app:
                stripped = _without_stanza(stripped, mcp_write_target_name(row.id))
            stanza = (datadog_target_stanza(row) if datadog else github_target_stanza(row) if github_app
                      else _render_stanza(row, target_name, live_target_spec(row) or {}) if leased else target_stanza(row))
            updated = stripped if remove else stripped.rstrip("\n") + "\n" + stanza
        if updated == current:
            return False
        path.write_text(updated)
        return True

    if aws:
        what = "account"
        added = (
            f"Adds the `{row.id}` account to `[tool_extras.\"{AWS_ROLES_TABLE}\"]` in the trust registry. "
            f"The gateway\'s `aws` handler assumes the role with its own identity, one session per agent, "
            f"once a lane grants `{row.id}:read`. No secret is involved. Serves after this merges and the gateway rolls."
        )
    elif datadog:
        what = "target"
        added = (
            f"Adds the `{target_name}` target: Datadog\'s hosted MCP server at {(row.spec or {}).get('address', '')}. "
            f"Each agent\'s calls carry its own application key leased from the permission service "
            f"(`[target.credential_headers]`); the catalog fetch uses the gateway\'s shared Datadog key from its env "
            f"(`[target.catalog_headers_env]`, DD_API_KEY / DD_APP_KEY). Needs the gateway on liminal 0.8.0 or later. "
            f"Serves after this merges and the gateway rolls."
        )
    elif github_app:
        what = "targets"
        added = (
            f"Adds the `{target_name}` and `{mcp_write_target_name(row.id)}` targets: GitHub\'s hosted MCP server at "
            f"{mcp_url(row.spec, GITHUB_MCP_ADDRESS)}. Each agent\'s calls carry its own installation "
            f"token leased from the permission service (`service-token`, `GITHUB_TOKEN`), narrowed to the agent\'s "
            f"repository set. `{target_name}` is read-only on every request (`github:read`); "
            f"`{mcp_write_target_name(row.id)}` wants `{GITHUB_MCP_WRITE_SCOPE}`, sends the branch-, commit-, pull-request- "
            f"and issue-creating tools to `{GITHUB_WRITE_SCOPE}` and merge and delete to `{GITHUB_NEVER_SCOPE}`, which no "
            f"lane grants. The catalog fetch carries an installation token the gateway mints from its own App "
            f"(`catalog_token_provider = \"{GITHUB_MCP_CATALOG_PROVIDER}\"`). Needs the gateway on liminal 0.9.2 or later. "
            f"Serves after this merges and the gateway rolls."
        )
    elif leased:
        what = "target"
        added = (
            f"Adds the `{target_name}` target: {row.name}'s MCP server at {(row.spec or {}).get('address', '')}. "
            f"Each agent's calls carry a token leased from the permission service (`service-token`, "
            f"`{LEASED_CREDENTIAL_KEY}`), and the catalog fetch asks the service for one "
            f"(`catalog_token_provider = \"{LEASE_CATALOG_PREFIX}{row.id}\"`). The gateway holds no secret for it. "
            f"Serves after this merges and the gateway rolls."
        )
    else:
        what = "target"
        added = (
            f"Adds the `{row.id}` target. Its credential is the Secret `{secret_name(row.id)}` "
            f"in the `{config.gateway_namespace or '<gateway namespace>'}` namespace, synced by the "
            f"secrets add-on; the gateway\'s deployment must carry it as the env variable "
            f"`{token_env(row.id)}` (key `{SECRET_KEY}`). The target serves after this merges and "
            f"the gateway rolls."
        )
    removed = (f"Removes the `{target_name}` and `{mcp_write_target_name(row.id)}` targets." if github_app
               else f"Removes the `{row.id if aws else target_name}` {what}.")
    body = f"Opened by the room\'s admin panel for {actor}.\n\n" + (removed if remove else added)
    add_branch, remove_branch = f"{BRANCH_PREFIX}{row.id}", f"{BRANCH_PREFIX}{row.id}{REMOVE_SUFFIX}"
    return _gateway_branch_pr(
        github, config, branch=remove_branch if remove else add_branch, supersedes=add_branch if remove else remove_branch,
        title=f"kobo: {verb} the {row.name} {what}", body=body, edit=edit,
    )

def probe_aws_role(clients: Clients | None, role_arn: str, audience: str) -> dict[str, str] | None:
    """Ask the gateway to assume the role once. None when no admin plane is
    wired (the room cannot check); `ConnectRefused` with AWS\'s sentence when
    it is and AWS said no, so nothing is written for a role that does not work."""
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    if admin is None:
        return None
    try:
        return admin.aws_probe(role_arn, audience)
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; fix the role\'s trust policy and connect again") from exc


def _bab(clients: Clients | None):
    return getattr(clients, "bab", None) if clients is not None else None


def datadog_secret_literals(identity: dict[str, str], secrets: dict[str, str]) -> dict[str, str]:
    """The four env variables the permission service's Datadog minter reads, as the
    Secret `bab-datadog` carries them."""
    return {
        "DD_SITE": identity.get("site") or DATADOG_DEFAULT_SITE,
        "DD_API_KEY": secrets["API_KEY"],
        "DD_MGMT_APP_KEY": secrets["MGMT_APP_KEY"],
        "DD_SERVICE_ACCOUNT_ID": identity["service_account_id"],
    }


def github_secret_literals(identity: dict[str, str], secrets: dict[str, str]) -> dict[str, str]:
    """The env variables the permission service's GitHub minter reads, as the
    Secret `bab-github` carries them."""
    out = {
        "GITHUB_APP_ID": identity["app_id"],
        "GITHUB_APP_INSTALLATION_ID": identity["installation_id"],
        "GITHUB_APP_PRIVATE_KEY": secrets[GITHUB_PRIVATE_KEY_FIELD],
    }
    if identity.get("api_url"):
        out["GITHUB_API_URL"] = identity["api_url"]
    return out


def _attach_mcp_target(
    session: Session, clients: Clients | None, config: Config, row: AdminIntegration, *,
    detail: str, waiting: bool, actor: str, label: str,
) -> AdminIntegration:
    """The gateway's half of a connection through the permission service
    (kobo#327): the vendor's `<id>-mcp` target. Live through the admin plane
    when the room holds one; a pull request on the gateway's config repository
    otherwise. Independent of the Secret restart, so a waiting row gets it too."""
    live, fallback = _target_live_or_fallback(session, row, clients, detail)
    if live is None and fallback is None:
        return row  # the gateway refused the spec; the row says so
    if live:
        row.spec = {**dict(row.spec or {}), "gateway": GATEWAY_LIVE}
        admin_store.set_integration_state(
            session, row.id, state=admin_store.STATE_PENDING if waiting else admin_store.STATE_APPLIED, detail=f"{detail}; {live}",
        )
        return row
    github = getattr(clients, "github", None) if clients is not None else None
    pr: str | None = None
    if github is not None and config.gateway_config_repo:
        try:
            pr = _gateway_pr(github, config, row, remove=False, actor=actor)
        except (ClientError, OSError) as exc:
            admin_store.set_integration_state(
                session, row.id, state=admin_store.STATE_FAILED, detail=f"{detail}; the gateway pull request failed: {exc}",
            )
            return row
    if pr:
        detail += f"{fallback} {pr}; agents reach {label} after it merges and the gateway rolls"
        row.spec = {**dict(row.spec or {}), "pull_request": pr}
        state = admin_store.STATE_PENDING
    elif config.gateway_config_repo:
        detail += f"; the gateway already carries the {mcp_target_name(row.id)} target"
        state = admin_store.STATE_PENDING if waiting else admin_store.STATE_APPLIED
    else:
        detail += f"; no gateway config repository is set, so add the {mcp_target_name(row.id)} target by hand"
        state = admin_store.STATE_PENDING if waiting else admin_store.STATE_APPLIED
    admin_store.set_integration_state(session, row.id, state=state, detail=detail)
    return row


def _probe_through_secret(bab, kubectl, config: Config, *, secret: str, literals: dict[str, str], probe, undo_hint: str) -> bool:
    """Write the permission service's Secret and probe until the service has read
    it. True when the row must wait (the service has not read the Secret yet);
    any other refusal takes the Secret back and raises with the vendor's sentence."""
    where = f"the Secret {secret} in the {config.bab_namespace} namespace, read by the permission service"
    try:
        kubectl.apply_secret(config.bab_namespace, secret, literals)
    except ClientError as exc:
        raise ConnectRefused(f"{where} could not be written: {exc}; nothing was connected") from exc
    for attempt in range(DATADOG_PROBE_TRIES):
        try:
            probe()
            return False
        except ClientError as exc:
            # The permission service reads the Secret from a mount, and the kubelet takes
            # up to a minute to project a Secret just written; until then the probe answers
            # "not configured" (or, on an older service, "cannot mint for ... yet").
            text = str(exc).lower()
            if "not configured" in text or "cannot mint for" in text:
                if attempt < DATADOG_PROBE_TRIES - 1:
                    _sleep(DATADOG_PROBE_PAUSE_S)
                continue
            try:
                kubectl.delete_secret(config.bab_namespace, secret)
            except ClientError as undo:
                log.warning("connect refused and %s was left behind: %s", secret, undo)
            raise ConnectRefused(f"{exc}; {undo_hint}") from exc
    return True


def _connect_github(
    session: Session, clients: Clients | None, config: Config, bab, *, vendor: str, name: str, base_access: str,
    address: str, trust: str, actor: str, identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """GitHub (kobo#338, kobo#377): the one row for the room's GitHub App. The
    pasted app (or, with the fields blank, the app the room already holds: the
    row being replaced, or the deployment config's) is held in the room's own
    Secret as this connection's credential, where the room's pull requests and
    agent repositories read it (`kobo_api.room_credentials`). With the
    permission service on, it is then written to the service's Secret and
    probed, and the `github-mcp` and `github-mcp-write` targets go on the
    gateway (kobo#365); a refusal there takes the room's copy back too, so a
    bad app connects nothing. Without the service the row is `room_only`:
    the room's own, nothing for agents to ask for. The connection carries no
    repository list of its own: each agent's set is a child integration under
    it, written from the agent's Access tab (`kobo_api.github_access`)."""
    room = room_credentials.services(clients)
    if room is None:
        raise ConnectRefused(room_credentials.NOWHERE_TO_STORE)
    kubectl = getattr(clients, "kubectl", None) if clients is not None else None
    if bab is not None and kubectl is None:
        raise ConnectRefused("this room cannot write the permission service's Secret; nothing was connected")
    if not identity.get("app_id"):
        app = room_credentials.github_app(clients, config)
        if app is None:
            raise ConnectRefused("paste the app id, the installation id and the private key: "
                                 "this room holds no GitHub App yet")
        try:
            pem = app.pem()
        except ClientError as exc:
            raise ConnectRefused(f"the room's GitHub App key could not be read: {exc}") from exc
        identity["app_id"], identity["installation_id"] = str(app.app_id), str(app.installation_id)
        secrets[GITHUB_PRIVATE_KEY_FIELD] = pem
    identity.pop("repositories", None)
    try:
        values = room_credentials.values_from_form(room_credentials.GITHUB_VENDOR, identity, secrets)
    except room_credentials.RoomServiceRefused as exc:
        raise ConnectRefused(str(exc)) from None
    inst = identity["installation_id"]
    held_before = room.read(room_credentials.store.GITHUB, fresh=True)
    try:
        room_credentials.store_values(clients, room_credentials.GITHUB_VENDOR, values, actor=actor)
    except ClientError as exc:
        raise ConnectRefused(f"the room could not hold the app in its own secret store: {exc}; nothing was connected") from exc

    def take_back() -> None:
        """A refusal downstream: the room keeps what it held before, or nothing."""
        try:
            if held_before is not None:
                room.put(room_credentials.store.GITHUB, held_before, actor=held_before.get("updated_by") or actor)
            else:
                room.delete(room_credentials.store.GITHUB)
        except ClientError as undo:
            log.warning("github connect refused and the room's copy was left behind: %s", undo)

    ref = room_credentials.credential_ref(room, room_credentials.GITHUB_VENDOR)
    base_spec: dict[str, Any] = {
        "url": mcp_address(address, GITHUB_MCP_ADDRESS),
        "trust": trust if trust in ("trusted", "untrusted") else "untrusted",
        "auth": GITHUB_AUTH,
        "secret_keys": [],
    }
    if bab is None:
        spec = {**base_spec, "identity": {"app_id": identity["app_id"], "installation_id": inst, "source": "room"},
                "room_only": True}
        row = admin_store.put_integration(
            session, vendor=vendor, name=name, base_access=base_access, spec=spec, credential_ref=ref, actor=actor,
        )
        admin_store.set_integration_state(
            session, row.id, state=admin_store.STATE_APPLIED,
            detail="held by the room for its own pull requests and agent repositories; with the permission "
                   "service off, agents cannot be granted GitHub",
        )
        return row
    where = f"the Secret {GITHUB_SECRET} in the {config.bab_namespace} namespace, read by the permission service"
    probed: dict[str, Any] = {}

    def probe() -> None:
        probed.update(bab.probe_github(inst, actor) or {})

    try:
        waiting = _probe_through_secret(
            bab, kubectl, config, secret=GITHUB_SECRET, literals=github_secret_literals(identity, secrets), probe=probe,
            undo_hint="check the app id, the installation id and the private key and connect again",
        )
    except ConnectRefused:
        take_back()
        raise
    account = str(probed.get("account") or "")
    spec = {
        **base_spec,
        "identity": {"app_id": identity["app_id"], "installation_id": inst, "source": "room",
                     **({"account": account} if account else {})},
    }
    row = admin_store.put_integration(
        session, vendor=vendor, name=name, base_access=base_access, spec=spec, credential_ref=ref, actor=actor,
    )
    if waiting:
        detail = (f"the permission service has not read {where} yet; it does within a minute or two, "
                  "so remove this row and add GitHub again to check the app")
    else:
        detail = (f"GitHub agreed: the permission service read installation {inst}"
                  + (f" on {account}" if account else "") + f" and minted a probe token that sees "
                  f"{probed.get('repositories', 0)} repositories; the app is in {where}")
    # With `sign` where this connection's writes go through the permission service (`service_spec`).
    spec_for_bab = _spec_for_service(session, clients, bab, row, actor) or _github_service_spec(row)
    try:
        # Every github permission, not the read tier alone: the levels (Read, Review
        # pull requests, Open pull requests) are each agent's to ask on its own
        # repository set, and Review's to decide (kobo#365).
        bab.put_integration(row.id, vendor, spec_for_bab, bab_mod.all_permissions(bab, vendor, actor), actor)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"{detail}; the permission service refused: {exc}")
        return row
    detail += ("; connected in the permission service: each agent picks its repositories on its Access tab and asks "
               "for a level (Read, Review pull requests, Open pull requests); the room's own pull requests use the same app")
    return _attach_mcp_target(session, clients, config, row, detail=detail, waiting=waiting, actor=actor,
                              label="GitHub\'s MCP server (the read and the write targets)")


def _connect_slack(
    session: Session, clients: Clients | None, *, vendor: str, name: str, base_access: str, trust: str, actor: str,
    identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """Slack (kobo#377): the app-configuration token pair, held in the room's own
    Secret as this connection's credential, where the room reads it to make and
    remove agents' Slack apps and writes each rotation back. The probe is the
    boot probe's: a server dry-run of the write, so a room that could not keep
    a rotated pair refuses now rather than twelve hours on. No permission
    service row and no gateway target: agents never lease Slack."""
    room = room_credentials.services(clients)
    if room is None:
        raise ConnectRefused(room_credentials.NOWHERE_TO_STORE)
    try:
        values = room_credentials.values_from_form(room_credentials.SLACK_VENDOR, identity, secrets)
    except room_credentials.RoomServiceRefused as exc:
        raise ConnectRefused(str(exc)) from None
    held_before = room.read(room_credentials.store.SLACK, fresh=True)
    try:
        room_credentials.store_values(clients, room_credentials.SLACK_VENDOR, values, actor=actor)
    except ClientError as exc:
        raise ConnectRefused(f"the room could not hold the pair in its own secret store: {exc}; nothing was connected") from exc
    try:
        room_credentials.check_slack_writable(clients)
    except ClientError as exc:
        try:
            if held_before is not None:
                room.put(room_credentials.store.SLACK, held_before, actor=held_before.get("updated_by") or actor)
            else:
                room.delete(room_credentials.store.SLACK)
        except ClientError as undo:
            log.warning("slack connect refused and the room's copy was left behind: %s", undo)
        raise ConnectRefused(f"the pair was stored but the room could not write it back the way a rotation will: {exc}; "
                             "nothing was connected") from exc
    spec: dict[str, Any] = {
        "address": "", "trust": trust if trust in ("trusted", "untrusted") else "untrusted", "auth": SLACK_AUTH,
        "identity": {}, "secret_keys": sorted(secrets), "room_only": True,
    }
    row = admin_store.put_integration(
        session, vendor=vendor, name=name, base_access=base_access, spec=spec,
        credential_ref=room_credentials.credential_ref(room, room_credentials.SLACK_VENDOR), actor=actor,
        integration_id=room_credentials.SLACK_VENDOR,
    )
    admin_store.set_integration_state(
        session, row.id, state=admin_store.STATE_APPLIED,
        detail="held by the room; agents' Slack apps are made with it, and the pair rotates on its own",
    )
    return row


def _connect_datadog(
    session: Session, clients: Clients | None, config: Config, bab, *, vendor: str, name: str, base_access: str,
    address: str, trust: str, actor: str, identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """Datadog through the permission service (kobo#322). The Secret is written
    first because the service reads it from env: a probe that answers "not
    configured" means the service has not restarted onto it yet, so the row waits
    and says so; any other refusal takes the Secret back and connects nothing."""
    if bab is None:
        raise ConnectRefused("Datadog through a service account needs the permission service; turn Access on first, "
                             "or connect Datadog with its key pair for the gateway")
    kubectl = getattr(clients, "kubectl", None) if clients is not None else None
    if kubectl is None:
        raise ConnectRefused("this room cannot write the permission service's Secret; nothing was connected")
    identity["site"] = identity.get("site") or DATADOG_DEFAULT_SITE
    sa = identity["service_account_id"]
    where = f"the Secret {DATADOG_SECRET} in the {config.bab_namespace} namespace, read by the permission service"
    try:
        kubectl.apply_secret(config.bab_namespace, DATADOG_SECRET, datadog_secret_literals(identity, secrets))
    except ClientError as exc:
        raise ConnectRefused(f"{where} could not be written: {exc}; nothing was connected") from exc
    waiting = False
    for attempt in range(DATADOG_PROBE_TRIES):
        try:
            bab.probe_datadog(sa, actor)
            waiting = False
            break
        except ClientError as exc:
            # The permission service reads the Secret from a mount, and the kubelet takes
            # up to a minute to project a Secret just written; until then the probe answers
            # "not configured" (or, on an older service, "cannot mint for datadog yet").
            # That is a wait, not a refused key: try again for a while, then let the row
            # say so. Any other refusal takes the Secret back and connects nothing.
            text = str(exc).lower()
            if "not configured" in text or "cannot mint for" in text:
                waiting = True
                if attempt < DATADOG_PROBE_TRIES - 1:
                    _sleep(DATADOG_PROBE_PAUSE_S)
                continue
            try:
                kubectl.delete_secret(config.bab_namespace, DATADOG_SECRET)
            except ClientError as undo:
                log.warning("datadog connect refused and %s was left behind: %s", DATADOG_SECRET, undo)
            raise ConnectRefused(f"{exc}; check the service account id and both keys and connect again") from exc
    spec: dict[str, Any] = {
        "url": mcp_address(address, datadog_mcp_address(identity["site"])),
        "trust": trust if trust in ("trusted", "untrusted") else "untrusted",
        "auth": DATADOG_AUTH,
        "identity": {"service_account_id": sa, "site": identity["site"]},
        "secret_keys": sorted(secrets),
    }
    row = admin_store.put_integration(
        session, vendor=vendor, name=name, base_access=base_access, spec=spec, credential_ref=None, actor=actor,
    )
    if waiting:
        detail = (f"the permission service has not read {where} yet; it does within a minute or two, "
                  "so remove this row and add Datadog again to check the keys")
    else:
        detail = f"Datadog agreed: the permission service minted and removed a probe key for service account {sa}; the keys are in {where}"
    spec_for_bab = {"site": identity["site"], "service_account_id": sa, "name": name}
    try:
        bab.put_integration(row.id, vendor, spec_for_bab, bab_mod.read_permissions(bab, vendor, actor), actor)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"{detail}; the permission service refused: {exc}")
        return row
    detail += "; connected in the permission service, agents may ask for its read permissions"
    return _attach_mcp_target(session, clients, config, row, detail=detail, waiting=waiting, actor=actor, label="Datadog\'s MCP server")


_PARENT_LABEL = {"aws": "AWS organizations", "gcp": "Google Cloud folders or organizations",
                 "azure": "Azure management groups"}


@dataclass(frozen=True)
class CloudTree:
    """A cloud whose identity is granted once on a parent, and whose units under the
    parent an admin picks: Google Cloud's projects under a folder or organization,
    Azure's subscriptions under a management group. The permission service lists the
    whole tree down (`register_accounts`), and each picked unit is read once and then
    held under the parent (`connect_accounts`). `key` is what names a unit in the
    service's spec and in the row's; `auth` is the kind a picked unit is saved with;
    `reader` is who reads it there."""

    vendor: str
    auth: str
    noun: str
    parent_noun: str
    key: str
    unit_id: re.Pattern
    not_an_id: str
    reader: str


CLOUD_TREES = {
    "gcp": CloudTree("gcp", GCP_AUTH, "project", "folder or organization", "project", _GCP_PROJECT,
                     "not a Google Cloud project id", "the identity"),
    AZURE_VENDOR: CloudTree(AZURE_VENDOR, AZURE_AUTH, "subscription", "management group", "subscription", _AZURE_ID,
                            "not an Azure subscription ID", "the app registration"),
}


def _org_or_refused(bab, parent: str, actor: str, vendor: str | None = "aws") -> dict:
    """The connected organization (AWS), folder or organization (Google Cloud) or
    management group (Azure) an account, project or subscription hangs under.
    `vendor=None` takes whichever vendor's it is."""
    for i in bab.integrations(actor):
        if i["integration"] == parent and i.get("kind") == "org" and (vendor is None or i.get("vendor") == vendor):
            return i
    raise ConnectRefused(f"{parent!r} is not one of the room's connected {_PARENT_LABEL.get(vendor or '', 'organizations')}")


def _org_hub(bab, parent: str, actor: str) -> str:
    """The hub role ARN of a connected organization: bab keeps it in the row's spec, which
    its listing does not return, so the console asks the probe-free way: the org row's
    accounts call fails without it, and the setup page needs it for the spoke's trust."""
    _org_or_refused(bab, parent, actor)
    return str(bab.org_hub_role_arn(parent, actor))


def aws_setup(clients: Clients | None, *, integration_id: str, packs: list[str] | None, actor: str = "operator@room",
              mode: str = "role", parent: str | None = None, account_id: str | None = None,
              bedrock: bool = False) -> dict[str, Any]:
    """Everything the Connect AWS page shows: who the role must trust, which
    packs exist, and the three ways to create the role, each pre-filled. With
    the permission service on, the principal is bab (it mints the leases); the
    gateway otherwise.

    Three modes. `role`: one flat role the room assumes (the gateway path, or
    bab without an organization). `org`: the hub role in an organization's
    management account, trusting the room's identity. `account`: a member
    account's spoke role under a connected organization, trusting the hub
    with this account's external id.

    With `bedrock` (kobo#390, `role` and `account` only) the snippets carry the
    Bedrock permissions block too: appended to the Terraform, and as a policy
    of its own for CloudFormation and by hand. The trust policy is unchanged.

    `models`: a role that serves Bedrock models and nothing else (owner ruling
    2026-11-02, the account that holds the room's Bedrock role carried the
    full read ceiling and was offered to agents). Its Terraform is a plain
    role with the trust policy and the Bedrock permissions, there is no
    CloudFormation template, and Bedrock is always on."""
    bab = _bab(clients)
    if mode == "models":
        bedrock = True
    bedrock_block = {
        "bedrock_default_region": BEDROCK_DEFAULT_REGION,
        "bedrock_policy": cloud_access.bedrock_permissions_policy() if bedrock and mode != "org" else None,
    }
    bedrock_tf = "\n" + cloud_access.bedrock_terraform_snippet() if bedrock and mode != "org" else ""
    if mode == "account":
        if bab is None:
            raise ConnectRefused("accounts under an organization need the permission service")
        if not parent or not account_id or not _AWS_ACCOUNT_ID.match(account_id):
            raise ConnectRefused("an account set-up needs the organization and the 12-digit account id")
        hub = _org_hub(bab, parent, actor)
        external_id = bab.external_id_for_org(parent)
        chosen = cloud_access.chosen_packs(packs)
        return {
            "version": cloud_access.version(), "mode": "account", "principal": "access",
            "role_name": cloud_access.ROLE_NAME, "audience": cloud_access.AUDIENCE,
            "parent": parent, "account_id": account_id, "hub_role_arn": hub, "external_id": external_id,
            "identity": None, "identity_note": None,
            "packs": cloud_access.aws_packs(), "chosen": chosen,
            "terraform": cloud_access.spoke_terraform_snippet(hub, external_id, integration_id, chosen) + bedrock_tf,
            "cloudformation": {"template": cloud_access.cloudformation_template(),
                               "parameters": {**cloud_access.cloudformation_parameters("", integration_id, chosen),
                                              "HubRoleArn": hub, "ExternalId": external_id}},
            "trust_policy": cloud_access.spoke_trust_policy(hub, external_id),
            "checked": True,
            **bedrock_block,
        }
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    identity: dict[str, str] | None = None
    identity_note: str | None = None
    principal = "access" if bab is not None else "gateway"
    if bab is not None:
        try:
            identity = bab.aws_identity(actor)
        except ClientError as exc:
            identity_note = str(exc)
    elif admin is None:
        identity_note = "the gateway\'s admin plane is not wired, so the room cannot read its identity; fill the subject in by hand"
    else:
        try:
            identity = admin.aws_identity(cloud_access.AUDIENCE)
        except ClientError as exc:
            identity_note = str(exc)
    subject = (identity or {}).get("subject", "")
    chosen = cloud_access.chosen_packs(packs)
    if mode == "org":
        if bab is None:
            raise ConnectRefused("organizations need the permission service")
        # The member accounts' half (#275): one external id for the whole organization and
        # one spoke template, so the role is deployed once (a StackSet) and the hub then
        # finds every account that has it. The hub ARN is known once the organization is
        # connected; before that the snippets carry a placeholder the owner fills in.
        external_id = bab.external_id_for_org(integration_id)
        try:
            hub = _org_hub(bab, integration_id, actor)
        except (ConnectRefused, ClientError):
            hub = ""
        hub_shown = hub or f"arn:aws:iam::<management account>:role/{cloud_access.HUB_ROLE_NAME}"
        return {
            "version": cloud_access.version(), "mode": "org", "principal": "access",
            "role_name": cloud_access.HUB_ROLE_NAME, "audience": cloud_access.AUDIENCE,
            "identity": identity, "identity_note": identity_note,
            "packs": cloud_access.aws_packs(), "chosen": chosen,
            "terraform": cloud_access.hub_terraform_snippet(subject, integration_id),
            "cloudformation": {"template": cloud_access.cloudformation_template(),
                               "parameters": {**cloud_access.cloudformation_parameters("", integration_id, chosen),
                                              "HubRoleArn": hub_shown, "ExternalId": external_id}},
            "trust_policy": cloud_access.hub_trust_policy(subject),
            "permissions_policy": cloud_access.hub_permissions_policy(),
            "external_id": external_id,
            "hub_role_arn": hub or None,
            "spoke_role_name": cloud_access.ROLE_NAME,
            "spoke_terraform": cloud_access.spoke_terraform_snippet(hub_shown, external_id, integration_id, chosen),
            "spoke_trust_policy": cloud_access.spoke_trust_policy(hub_shown, external_id),
            "stackset": cloud_access.stackset_snippet(hub_shown, external_id, integration_id, chosen),
            "checked": True,
            **bedrock_block,
        }
    if mode == "models":
        return {
            "version": cloud_access.version(), "mode": "models", "principal": principal,
            "role_name": cloud_access.MODELS_ROLE_NAME, "audience": cloud_access.AUDIENCE,
            "identity": identity, "identity_note": identity_note,
            "packs": [], "chosen": [],
            "terraform": cloud_access.models_role_terraform_snippet(subject),
            "cloudformation": {"template": "", "parameters": {}},
            "trust_policy": cloud_access.trust_policy(subject),
            "checked": bab is not None or admin is not None,
            **bedrock_block,
        }
    return {
        "version": cloud_access.version(),
        "mode": "role",
        "role_name": cloud_access.ROLE_NAME,
        "audience": cloud_access.AUDIENCE,
        "principal": principal,
        "identity": identity,
        "identity_note": identity_note,
        "packs": cloud_access.aws_packs(),
        "chosen": chosen,
        "terraform": cloud_access.terraform_snippet(subject, integration_id, chosen) + bedrock_tf,
        "cloudformation": {
            "template": cloud_access.cloudformation_template(),
            "parameters": cloud_access.cloudformation_parameters(subject, integration_id, chosen),
        },
        "trust_policy": cloud_access.trust_policy(subject),
        "checked": bab is not None or admin is not None,
        **bedrock_block,
    }


def vertex_models_url(project: str, location: str) -> str:
    """The one Vertex AI read the probe makes: list one publisher model in the project at
    the location. Regional locations have their own host; `global` uses the plain one."""
    host = "aiplatform.googleapis.com" if location == VERTEX_GLOBAL else f"{location}-aiplatform.googleapis.com"
    return f"https://{host}/v1/projects/{project}/locations/{location}/publishers/google/models?pageSize=1"


def gcp_setup(clients: Clients | None, *, integration_id: str, packs: list[str] | None, actor: str = "operator@room",
              mode: str = cloud_access.GCP_PROJECT_MODE, target: str = "", config: Config | None = None) -> dict[str, Any]:
    """Everything the Connect Google Cloud page shows (kobo#390): the identity to grant
    (the permission service's service account, as it reports itself), the packs, and
    the roles bound three ways: `gcloud` commands, Terraform, and the plain list. `mode`
    is `parent` (an organization, or a folder, whose readable projects connect under it;
    the default scope since kobo#405) or `project` (one project); `target` is the id
    typed so far, so the snippets read whole. The models pack rides either scope: on an
    organization the one grant covers the Vertex AI project too. `agents` is the room's
    own step, done once whatever is connected: the agents group and the grant it needs
    on the permission service's account, so Google Cloud's log names each agent."""
    bab = _bab(clients)
    mode = cloud_access.GCP_PARENT_MODE if mode == cloud_access.GCP_PARENT_MODE else cloud_access.GCP_PROJECT_MODE
    identity: dict[str, str] | None = None
    identity_note: str | None = None
    if bab is None:
        identity_note = "Google Cloud connects through the permission service; turn Access on first"
    else:
        try:
            got = bab.identity("gcp", actor)
            identity = {"email": str(got.get("email") or ""), "subject": str(got.get("subject") or "")}
        except ClientError as exc:
            identity_note = str(exc)
    chosen = cloud_access.gcp_chosen_packs(packs)
    roles = cloud_access.gcp_roles(chosen)
    email = (identity or {}).get("email", "")
    account = (config.bab_service_account if config else "") or email
    group = config.agents_group if config else ""
    return {
        "version": cloud_access.version(),
        "mode": mode,
        "agents": {
            "on": bool(config and config.bab_service_account),
            "account": account,
            "group": group,
            "gcloud": cloud_access.gcp_agents_group_snippet(account, group),
        },
        "principal": "access",
        "identity": identity,
        "identity_note": identity_note,
        "packs": cloud_access.gcp_packs(),
        "chosen": chosen,
        "roles": roles,
        "target": target,
        "gcloud": cloud_access.gcloud_snippet(email, target, roles, mode),
        "terraform": cloud_access.gcp_terraform_snippet(email, target, roles, mode),
        "vertex_default_location": VERTEX_DEFAULT_LOCATION,
        "checked": bab is not None,
    }


def vertex_models_spec(identity: dict[str, str], *, row_project: str | None = None) -> dict[str, str] | None:
    """The `models` a Google Cloud row carries when the Vertex AI box is ticked
    (kobo#405): the provider, the Vertex AI project (the one named, else the row's
    own project) and the location. None when the box is not ticked."""
    if identity.get("models_provider") != MODELS_PROVIDER_VERTEX:
        return None
    project = identity.get("models_project") or row_project or ""
    return {"provider": MODELS_PROVIDER_VERTEX, "project": project,
            "location": identity.get("models_location") or VERTEX_DEFAULT_LOCATION}


def _vertex_probe_fields(models: dict[str, str]) -> dict[str, str]:
    """What the probe body carries so the permission service lists models in the
    Vertex AI project at the location with its own token: the service does the
    read, since the token is its to mint, never the room's."""
    return {"vertex_location": models["location"], "vertex_url": vertex_models_url(models["project"], models["location"])}


def _probe_vertex_project(bab, actor: str, models: dict[str, str]) -> dict[str, Any]:
    """Read the Vertex AI project and list its models there, as the same probe a
    project row makes; a refusal is the connect's refusal."""
    try:
        return bab.probe("gcp", actor, what=f"the Vertex AI project {models['project']}",
                         project=models["project"], service_account=None, **_vertex_probe_fields(models))
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; grant the room's identity the roles on this page, including the models pack, "
                             f"and connect again") from exc


def _vertex_detail(models: dict[str, str], probe: dict[str, Any]) -> str:
    return (f"; Vertex AI answers at {models['location']} in {models['project']}, so its models serve the room" if probe.get("vertex")
            else f"; Vertex AI at {models['location']} in {models['project']} was not checked by the permission service, "
                 f"the models are taken at their word")


def _connect_gcp(
    session: Session, clients: Clients | None, config: Config, bab, *, vendor: str, name: str, base_access: str,
    trust: str, actor: str, auth: str, identity: dict[str, str],
) -> AdminIntegration:
    """Google Cloud through the permission service (kobo#390), the AWS shape without
    the role: the service's own identity is granted on the organization or the project,
    so the probe is the service reading it (and, with models ticked, listing Vertex AI
    models in the named project), and nothing is written until it does. An organization
    (or folder) is the hub shape: no ceiling of its own, its readable projects connect
    under it, and it may carry the Vertex AI project (kobo#405). Leases come from the
    service; the gateway has nothing to learn."""
    if bab is None:
        raise ConnectRefused("Google Cloud connects through the permission service; turn Access on first")
    row_id = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:64]
    base_spec: dict[str, Any] = {
        "address": "", "trust": trust if trust in ("trusted", "untrusted") else "untrusted", "auth": auth, "secret_keys": [],
    }
    if auth == GCP_PARENT_AUTH:
        parent_resource = identity["parent_resource"]
        models = vertex_models_spec(identity)
        detail = f"{parent_resource} is held as a {parent_resource.split('/', 1)[0][:-1]} in the permission service"
        if models:
            # The Vertex AI project is listed before anything is written; a refusal saves nothing.
            detail += _vertex_detail(models, _probe_vertex_project(bab, actor, models))
        spec = {**base_spec, "kind": "org", "parent_resource": parent_resource, "identity": {"parent_resource": parent_resource}}
        if models:
            spec["models"] = models
        row = admin_store.put_integration(
            session, vendor=vendor, name=name, base_access=base_access, spec=spec, credential_ref=None, actor=actor,
            integration_id=row_id,
        )
        try:
            # Nothing is granted on a folder or organization; its projects carry the ceilings.
            bab.put_integration(row.id, vendor, {"parent_resource": parent_resource, "name": name}, [], actor)
        except ClientError as exc:
            admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                              detail=f"{detail}; the permission service refused: {exc}")
            return row
        try:
            # Nothing under it connects by itself (2026-11-09): an admin picks the projects
            # under Check projects, from the whole tree the permission service lists.
            found = bab.org_accounts(row.id, actor)
            detail += f"; {len(found)} project(s) found under it, none connected yet: pick them under Check projects"
        except ClientError as exc:
            detail += f"; its projects could not be listed yet: {exc}"
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
        return row

    project = identity["project"]
    service_account = identity.get("service_account") or None
    # The account approved changes run as, when the admin named one. Sent only then, so a
    # project connected without it is saved exactly as it was before the field was there.
    change_account = identity.get(GCP_CHANGE_ACCOUNT) or None
    parent_id = identity.get("parent") or None
    if parent_id:
        _org_or_refused(bab, parent_id, actor, vendor="gcp")
    models = vertex_models_spec(identity, row_project=project)
    # Models only (the `models` shape of the AWS sheet, here for Vertex AI, 2026-11-09): the
    # project serves the room's models and nothing else, so it is held with no ceiling and no
    # agent is ever offered it; the Models pane still lists it.
    models_only = str(identity.get("models_only", "")).strip().lower() in ("1", "true", "yes")
    if models_only and not models:
        raise ConnectRefused("a models-only project needs its Vertex AI models ticked; otherwise connect it for its resources")
    if models_only and change_account:
        raise ConnectRefused("a models-only project takes no changes, so it names no service account for them")
    body: dict[str, Any] = {"project": project, "service_account": service_account}
    if models and models["project"] == project:
        # The probe reaches Vertex AI at the location too, in the same read.
        body.update(_vertex_probe_fields(models))
    try:
        probe = bab.probe("gcp", actor, what=f"the project {project}", **body)
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; grant the room's identity the roles on this page on the project and connect again") from exc
    if models and models["project"] != project:
        # A Vertex AI project other than the row's own is read on its own.
        probe["vertex"] = _probe_vertex_project(bab, actor, models).get("vertex")
    spec = {
        **base_spec,
        "kind": "account", "project": project,
        "identity": {k: v for k, v in identity.items() if k in ("project", "service_account", "parent")},
    }
    if probe.get("project_number"):
        spec["project_number"] = str(probe["project_number"])
    if parent_id:
        spec["parent"] = parent_id
    if models:
        spec["models"] = models
    if models_only:
        spec["models_only"] = True
    if change_account:
        spec[GCP_CHANGE_ACCOUNT] = change_account
    row = admin_store.put_integration(
        session, vendor=vendor, name=name, base_access=base_access, spec=spec, credential_ref=None, actor=actor,
        integration_id=row_id,
    )
    detail = f"Google Cloud agreed: the permission service reached project {project}"
    if probe.get("project_number"):
        detail += f" (number {probe['project_number']})"
    detail += f" as {probe.get('subject') or 'its identity'}" + (f", acting as {service_account}" if service_account else "")
    if models:
        detail += _vertex_detail(models, probe)
    try:
        bab.put_integration(row.id, vendor, _gcp_project_spec(name, spec),
                            [] if models_only else bab_mod.read_permissions(bab, vendor, actor), actor, parent=parent_id)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    detail += ("; connected in the permission service for its models alone, no agent is offered it" if models_only
               else "; connected in the permission service, agents may ask for its read permissions")
    if change_account:
        detail += f"; approved changes run as {change_account}"
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
    return row


def _gcp_project_spec(name: str, spec: dict[str, Any]) -> dict[str, Any]:
    """What the permission service is told of one Google Cloud project, from the spec of
    the room's row: the project, the service account reads act as when the row names
    one, its name, and the service account changes run as (`GCP_CHANGE_ACCOUNT`) when it
    names one. The last key is left out otherwise, so a project with none is described
    as it always was."""
    identity = spec.get("identity") or {}
    out: dict[str, Any] = {"project": spec.get("project") or identity.get("project"),
                           "service_account": identity.get("service_account") or None, "name": name}
    if spec.get(GCP_CHANGE_ACCOUNT):
        out[GCP_CHANGE_ACCOUNT] = spec[GCP_CHANGE_ACCOUNT]
    return out


def gcp_takes_changes(bab, actor: str) -> bool:
    """Whether the permission service offers a change on Google Cloud: its catalogue for
    the vendor carries a write shape. A service from before it did, or one that cannot be
    read, is no: the Integrations page then asks for no service account for changes, at
    connect or on a project's row."""
    return bab is not None and bab_mod.takes_changes(bab, "gcp", actor)


# ---- how write access is asked for on a connection ---------------------------
# A setting of each connection, held by the permission service: on the agent's Access tab
# (`choice`: the vendor's whole write permissions are listed there) or through an
# assistant, one change at a time (`assistant`). Each vendor has a default, and a
# connection may say otherwise. There is something to choose only where the vendor has
# both a change to ask for through an assistant and a whole write permission to list on
# the tab (`bab.chooses_write`).
WRITE_BY = admin_store.WRITE_BY
WRITE_NEEDS_NEWER = ("this room's permission service does not take this setting yet: it needs a newer version, which "
                     "a room admin updates")


def _write_setting(row: dict) -> dict[str, Any]:
    """One connection's setting as the Integrations page reads it, from its row in the
    permission service's listing: `by` (how write is asked for now), `set` (what the
    connection says for itself, null when it follows its vendor) and `default` (the
    vendor's)."""
    return {"by": row.get("write"), "set": row.get("write_set"), "default": bab_mod.default_way(row)}


def write_settings(bab, held: list[dict], actor: str, *, only: str | None = None) -> dict[str, dict[str, Any]]:
    """`{connection id: its write setting}` for every connection that has something to
    choose, from the permission service's whole listing (`held`): the service says how
    write is asked for there (`write` on its row), the row is not an organization nor an
    agent's own set under a service connection, and its vendor has both ways to offer
    (`bab.chooses_write`). `only` answers for one connection. Empty in front of a service
    that does not say."""
    offers: dict[str, bool] = {}
    out: dict[str, dict[str, Any]] = {}
    kinds = {str(row.get("integration")): row.get("kind") for row in held}
    for row in held:
        vendor = str(row.get("vendor") or "")
        if only is not None and row.get("integration") != only:
            continue
        if row.get("write") not in bab_mod.WRITE_WAYS or row.get("kind") == "org" or (
                row.get("parent") and kinds.get(str(row["parent"])) != "org") or vendor == bab_mod.AGENTS_VENDOR:
            continue
        if vendor not in offers:
            offers[vendor] = bab_mod.chooses_write(bab, vendor, actor)
        if offers[vendor]:
            out[str(row["integration"])] = _write_setting(row)
    return out


def set_write_way(session: Session, clients: Clients | None, *, integration_id: str, write: str | None, actor: str,
                  request: Any = None) -> dict[str, Any]:
    """Say how write access is asked for on one connection: `choice`, `assistant`, or None
    to follow its vendor's default. The permission service is told on its rules route,
    with the two rules it lists for the connection sent back as they are, so nothing else
    of the connection moves and nothing an agent holds changes. The room's row, when it
    has one, keeps the choice (`WRITE_BY`), so the pass that keeps a connection's rules
    current puts it back if a later save of the connection drops it. One audit row.
    Answers the setting as the service then lists it."""
    bab = _bab(clients)
    if bab is None:
        raise ConnectRefused("how write access is asked for is kept by the permission service; turn Access on first")
    if write is not None and write not in bab_mod.WRITE_WAYS:
        raise ConnectRefused("write access is asked for on the agent's Access tab (choice) or through an assistant "
                             "(assistant)")
    try:
        listing = bab.integrations(actor)
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; nothing was changed") from exc
    held = next((i for i in listing if i.get("integration") == integration_id), None)
    if held is None:
        raise ConnectRefused(f"the permission service holds no connection {integration_id!r}")
    if held.get("write") not in bab_mod.WRITE_WAYS or TOOL_RULES not in held or SIGN not in held:
        raise ConnectRefused(WRITE_NEEDS_NEWER)
    if integration_id not in write_settings(bab, listing, actor, only=integration_id):
        raise ConnectRefused(f"there is nothing to choose for {held.get('name') or integration_id}: a connection "
                             "has this setting where its vendor offers both write permissions to list on the "
                             "agent's Access tab and a change to ask for through an assistant")
    before = _write_setting(held)
    try:
        bab.put_rules(integration_id, held[TOOL_RULES], held[SIGN], actor, write=write)
        now = next((i for i in bab.integrations(actor) if i.get("integration") == integration_id), None) or held
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; nothing was changed") from exc
    row = session.get(AdminIntegration, integration_id)
    if row is not None:
        spec = {k: v for k, v in (row.spec or {}).items() if k != WRITE_BY}
        row.spec = {**spec, WRITE_BY: write} if write else spec
        session.flush()
    after = _write_setting(now)
    name = row.name if row is not None else str(held.get("name") or integration_id)
    admin_store.record(session, actor=actor, action="integration.write_access", object_type="integration",
                       object_id=integration_id, before={"name": name, "write": before["by"], "write_set": before["set"]},
                       after={"name": name, "write": after["by"], "write_set": after["set"]},
                       landed=admin_store.LANDED_APPLIED, landed_detail="the permission service holds it",
                       request=request)
    return after


def set_gcp_change_account(session: Session, clients: Clients | None, *, integration_id: str, service_account: str,
                           actor: str) -> AdminIntegration:
    """Name, change or clear the service account one connected Google Cloud project's
    approved changes run as, without connecting the project again. The permission
    service is told first, with the ceiling and the parent it already holds for the
    project, so nothing an agent holds there moves; the room's row follows only once it
    has agreed. An empty `service_account` clears it: a change approved there is then
    refused until one is named, and the service flags a request for its reviewer."""
    bab = _bab(clients)
    if bab is None:
        raise ConnectRefused("Google Cloud connects through the permission service; turn Access on first")
    row = session.get(AdminIntegration, integration_id)
    spec = dict(row.spec or {}) if row is not None else {}
    if row is None or row.vendor != "gcp" or spec.get("auth") != GCP_AUTH or spec.get("kind") != "account":
        raise ConnectRefused(f"{integration_id!r} is not a connected Google Cloud project")
    if spec.get("models_only"):
        raise ConnectRefused(f"{row.name} serves the room's models only: it takes no changes, so it names no service "
                             "account for them")
    wanted = service_account.strip()
    if wanted and not _GCP_SERVICE_ACCOUNT.match(wanted):
        raise ConnectRefused(GCP_CHANGE_ACCOUNT_WRONG)
    try:
        held = next((i for i in bab.integrations(actor) if i.get("integration") == row.id), None)
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; nothing was changed") from exc
    if held is None:
        raise ConnectRefused(f"the permission service holds no connection {row.id!r}; connect the project again")
    if wanted:
        spec[GCP_CHANGE_ACCOUNT] = wanted
    else:
        spec.pop(GCP_CHANGE_ACCOUNT, None)
    try:
        bab.put_integration(row.id, row.vendor, _gcp_project_spec(row.name, spec), list(held.get("ceiling") or []),
                            actor, parent=held.get("parent"))
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; nothing was changed") from exc
    state, detail = row.state, row.state_detail
    updated = admin_store.put_integration(session, vendor=row.vendor, name=row.name, base_access=row.base_access,
                                          spec=spec, credential_ref=None, actor=actor, integration_id=row.id)
    said = f"approved changes run as {wanted}" if wanted else "no service account for changes is named"
    kept = re.sub(r"; (approved changes run as \S+|no service account for changes is named)$", "", detail or "")
    admin_store.set_integration_state(session, row.id, state=state, detail=f"{kept}; {said}" if kept else said)
    return updated


# What an Azure connect is told in front of a permission service from before it signed in to Azure.
AZURE_NEEDS_NEWER = "this room's permission service does not connect Azure yet; it needs a newer version first"
# And in a room where no gateway reaches the tools the permission service serves itself.
AZURE_NEEDS_TOOLS = ("Azure is read through the permission service's own tools, and this room's tool gateway does not "
                     "reach those yet, so no agent could use the connection and nothing was saved.")


def _older_service(exc: ClientError) -> bool:
    """Whether the permission service answered that it has nothing for the vendor asked about."""
    return getattr(exc, "status", None) == 501


def azure_setup(clients: Clients | None, *, actor: str = "operator@room", mode: str = cloud_access.AZURE_PARENT_MODE,
                target: str = "") -> dict[str, Any]:
    """Everything the Connect Azure page shows: the three values an admin types into the
    app registration's federated credential (the issuer, the subject and the audience the
    permission service signs in with, read from it now and never written down here), the
    role to assign, and the same steps as `az` commands. `mode` is `parent` (a management
    group, whose subscriptions are picked under it; the default) or `subscription` (one);
    `target` is the ID typed so far, so the commands read whole. A room with no identity
    to show says why in `identity_note`."""
    bab = _bab(clients)
    mode = (cloud_access.AZURE_SUBSCRIPTION_MODE if mode == cloud_access.AZURE_SUBSCRIPTION_MODE
            else cloud_access.AZURE_PARENT_MODE)
    identity: dict[str, str] | None = None
    identity_note: str | None = None
    if bab is None:
        identity_note = "Azure connects through the permission service; turn Access on first"
    else:
        try:
            got = bab.identity(AZURE_VENDOR, actor)
            identity = {key: str(got.get(key) or "") for key in ("issuer", "subject", "audience")}
            if not all(identity.values()):
                identity, identity_note = None, "the permission service did not say who it signs in to Azure as"
        except ClientError as exc:
            identity_note = AZURE_NEEDS_NEWER if _older_service(exc) else str(exc)
    shown = identity or {}
    return {
        "mode": mode,
        "identity": identity,
        "identity_note": identity_note,
        "role": cloud_access.AZURE_ROLE,
        "target": target,
        "scope": cloud_access.azure_scope(target, mode),
        "az": cloud_access.azure_cli_snippet(shown.get("issuer", ""), shown.get("subject", ""), shown.get("audience", ""),
                                             target, mode),
        "checked": bab is not None,
    }


def _connect_azure(
    session: Session, clients: Clients | None, config: Config, bab, *, name: str, trust: str, actor: str, auth: str,
    identity: dict[str, str],
) -> AdminIntegration:
    """Azure through the permission service, in Google Cloud's shape and with no secret:
    the service signs in to Microsoft Entra as the app registration (its federated
    credential trusts the service's identity) and reads the management group or the
    subscription, and nothing is written until it does. A management group is the parent
    shape: no ceiling of its own, and its subscriptions are picked under it
    (`connect_accounts`). One subscription is held with the read ceiling. Read only,
    whatever was asked. The service's own tools make every call, so the gateway learns
    nothing from the connect: the target follows the service's card."""
    if bab is None:
        raise ConnectRefused("Azure connects through the permission service, which signs in as the app registration and "
                             "decides what each agent may read; turn Access on first")
    if not tool_gateway_on(config):
        # The token the service gets for the app registration never leaves it: only a
        # gateway that reaches the service's own tools could put Azure in front of an agent.
        raise ConnectRefused(AZURE_NEEDS_TOOLS)
    earlier = next((r for r in admin_store.list_integrations(session)
                    if (r.spec or {}).get("auth") == AZURE_LEGACY_AUTH), None)
    if earlier is not None:
        # A row of the earlier kind has a gateway target and a row in the service of its
        # own, which only its Remove takes back.
        raise ConnectRefused(f"{earlier.name} is connected here the way an earlier version did it; remove that "
                             "connection first, then add Azure again")
    row_id = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:64]
    held = session.get(AdminIntegration, row_id) if row_id else None
    if held is not None and held.vendor != AZURE_VENDOR:
        raise ConnectRefused(f"{held.name} is already the name of another connection here; give this one a name of its own")
    try:
        known = any(v.get("vendor") == AZURE_VENDOR for v in bab.vendors(actor))
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; nothing was connected") from exc
    if not known:
        raise ConnectRefused(AZURE_NEEDS_NEWER)
    app = {"tenant_id": identity["tenant_id"], "client_id": identity["client_id"]}
    group = identity.get("parent_resource", "") if auth == AZURE_PARENT_AUTH else ""
    asked = {"parent": group} if group else {"subscription": identity["subscription"]}
    what = f"the management group {group}" if group else f"the subscription {identity['subscription']}"
    try:
        probe = bab.probe(AZURE_VENDOR, actor, what=what, **app, **asked)
    except ClientError as exc:
        if _older_service(exc):
            raise ConnectRefused(AZURE_NEEDS_NEWER) from exc
        raise ConnectRefused(f"{exc}; nothing was connected") from exc
    base_spec: dict[str, Any] = {
        "address": "", "trust": trust if trust in ("trusted", "untrusted") else "untrusted", "auth": auth, "secret_keys": [],
    }
    signed_in = f"Azure agreed: the permission service signed in as app registration {app['client_id']}"
    if group:
        spec = {**base_spec, "kind": "org", "parent_resource": group, "identity": {**app, "parent_resource": group}}
        for_service: dict[str, Any] = {**app, "parent_resource": group, "name": name}
        ceiling: list[str] = []  # nothing is granted on a management group; its subscriptions carry the ceilings
        found = int(probe.get("subscriptions") or 0)
        detail = (f"{signed_in} and read management group {group}; {found} subscription(s) under it: "
                  "pick the ones to connect under Check subscriptions")
    else:
        # The ID as Azure writes it, so the service's listing and the row agree on one spelling.
        subscription = str(probe.get("subscription") or identity["subscription"])
        spec = {**base_spec, "kind": "account", "subscription": subscription, "identity": {**app, "subscription": subscription}}
        for_service = {**app, "subscription": subscription, "name": name}
        ceiling = bab_mod.read_permissions(bab, AZURE_VENDOR, actor)
        detail = (f"{signed_in} and read subscription {probe.get('name') or subscription}; connected in the permission "
                  "service, agents may ask for its read permissions")
    row = admin_store.put_integration(session, vendor=AZURE_VENDOR, name=name, base_access="read", spec=spec,
                                      credential_ref=None, actor=actor, integration_id=row_id or None)
    try:
        bab.put_integration(row.id, AZURE_VENDOR, for_service, ceiling, actor)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{signed_in}; the permission service refused: {exc}")
        return row
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
    return row


def _self_hosted_probe(base_url: str, api_key: str | None, models: list[dict[str, str]], options: dict[str, Any]) -> self_hosted.ProbeResult:
    """The room's own probe of a self-hosted endpoint, as one sentence when it
    refuses. Not through the permission service: nothing is leased here."""
    try:
        return self_hosted.probe(base_url, api_key, models, options, client=self_hosted.http_client())
    except self_hosted.EndpointRefused as exc:
        raise ConnectRefused(str(exc)) from None


def _connect_self_hosted(
    session: Session, clients: Clients | None, config: Config, *, vendor: str, name: str, base_access: str,
    trust: str, actor: str, identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """Self-hosted models (kobo#390): probe the endpoint and each named model
    first, write nothing until at least one answers; then the key, when
    there is one, into the room's own Secret, and the row with the probe's
    verdict per model. The gateway filler runs after (`connect`)."""
    base_url = self_hosted.normalize_base_url(identity.get("base_url", ""))
    models = self_hosted.parse_models(identity.get("models", ""))
    options = self_hosted.parse_options(identity.get("options", ""))
    api_key = secrets.get(self_hosted.KEY_FIELD) or None
    kubectl = getattr(clients, "kubectl", None) if clients is not None else None
    namespace = room_services.room_namespace(config) if api_key else ""
    if api_key and (not namespace or kubectl is None):
        raise ConnectRefused(f"the endpoint's key has nowhere to live: {room_services.NOWHERE_TO_STORE}")
    probe = _self_hosted_probe(base_url, api_key, models, options)
    if not probe.answering:
        raise ConnectRefused(f"none of the models answered at {self_hosted.host_of(base_url)}: {probe.sentence()}")
    row_id = self_hosted.row_id(name)
    if not row_id:
        raise ConnectRefused("name this endpoint with letters or digits")
    spec: dict[str, Any] = {
        "address": "", "trust": trust if trust in ("trusted", "untrusted") else "untrusted", "auth": SELF_HOSTED_AUTH,
        "secret_keys": [self_hosted.KEY_FIELD] if api_key else [], "identity": {},
        "base_url": base_url, "options": options, "models": probe.models, "listed": probe.listed,
    }
    credential_ref = self_hosted.credential_ref(namespace, row_id) if api_key else None
    row = admin_store.put_integration(
        session, vendor=vendor, name=name, base_access=base_access, spec=spec, credential_ref=credential_ref, actor=actor,
        integration_id=row_id,
    )
    if api_key:
        try:
            kubectl.apply_secret(namespace, self_hosted.secret_name(row_id), {self_hosted.KEY_FIELD: api_key})
        except ClientError as exc:
            admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                              detail=f"the room could not keep the key: {exc}")
            return row
    detail = f"{self_hosted.host_of(base_url)} answers; {probe.sentence()}"
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
    return row


def check_models(session: Session, clients: Clients | None, config: Config, *, integration_id: str, actor: str) -> dict[str, Any]:
    """Check models on a Self-hosted row (kobo#390): the connect probe again,
    with the row's key read back from the room's Secret; the verdict per
    model replaces the row's, the gateway filler follows, and a row whose
    models all stopped answering reads Failed until one answers again."""
    row = session.get(AdminIntegration, integration_id)
    if row is None or (row.spec or {}).get("auth") != SELF_HOSTED_AUTH:
        raise ConnectRefused(f"no self-hosted endpoint {integration_id!r}")
    spec = dict(row.spec or {})
    kubectl = getattr(clients, "kubectl", None) if clients is not None else None
    try:
        api_key = self_hosted.read_key(kubectl, row.credential_ref)
    except ClientError as exc:
        raise ConnectRefused(f"the endpoint's key could not be read back: {exc}") from None
    named = [{"name": str(m.get("name")), "label": str(m.get("label") or m.get("name"))}
             for m in spec.get("models") or [] if isinstance(m, dict) and m.get("name")]
    probe = _self_hosted_probe(str(spec.get("base_url") or ""), api_key, named, dict(spec.get("options") or {}))
    before = admin_store.integration_dict(row)
    row.spec = {**spec, "models": probe.models, "listed": probe.listed}
    session.flush()
    admin_store.record(session, actor=actor, action="integration.check_models", object_type="integration",
                       object_id=row.id, before=before, after=admin_store.integration_dict(row))
    detail = f"{self_hosted.host_of(str(spec.get('base_url') or ''))} answers; {probe.sentence()}"
    state = admin_store.STATE_APPLIED if probe.answering else admin_store.STATE_FAILED
    admin_store.set_integration_state(session, row.id, state=state, detail=detail)
    _fill_models_gateway(session, clients, config, row)
    return {"id": row.id, "models": probe.models, "answering": len(probe.answering), "total": len(probe.models),
            "state": state, "detail": row.state_detail}


def _fill_models_gateway(session: Session, clients: Clients | None, config: Config, row: AdminIntegration | None) -> None:
    """After a connect or a disconnect that touches a provider (kobo#390):
    run the gateway filler. A gateway that did not take the models leaves
    the row connected, with the refusal on its line; the models it did take
    serve, the rest show as not available until the next sync."""
    result = model_providers.sync_from_session(session, clients, config)
    if result is None or result.ok or row is None or row.state != admin_store.STATE_APPLIED:
        return
    admin_store.set_integration_state(
        session, row.id, state=admin_store.STATE_APPLIED, detail=f"{row.state_detail or 'connected'}; {result.failure}"
    )


def google_address(session: Session, agent: str) -> str | None:
    """The agent's own Google address, the one a person shares a file with: the connected
    Google Workspace row's pattern with the agent's name in it. None when the room has not
    connected Google Workspace."""
    row = session.get(AdminIntegration, GWORKSPACE_VENDOR)
    pattern = str(((row.spec or {}).get("identity") or {}).get(GWORKSPACE_PATTERN_KEY) or "") if row is not None else ""
    return pattern.replace("{agent}", agent) if "{agent}" in pattern and agent else None


def _connect_gworkspace(session: Session, bab, *, name: str, base_access: str, actor: str) -> AdminIntegration:
    """Google Workspace: nothing is typed and nothing is stored. The permission service is
    asked whether it has anything to mint with (agents have Google addresses here, and it
    holds an identity Google knows), then holds the connection. One row, id `gworkspace`,
    the name the gateway's tools lease by. A service that cannot mint connects nothing."""
    if bab is None:
        raise ConnectRefused("Google Workspace needs the permission service, which hands each agent "
                             "its own Google access; turn Access on first")
    try:
        bab.probe(GWORKSPACE_VENDOR, actor, what="Google Workspace")
        pattern = str(bab.identity(GWORKSPACE_VENDOR, actor).get("subject") or "")
    except ClientError as exc:
        raise ConnectRefused(str(exc)) from exc
    if "{agent}" not in pattern:
        raise ConnectRefused("the permission service did not say what the agents' Google addresses are")
    spec: dict[str, Any] = {"address": "", "trust": "trusted", "auth": GWORKSPACE_AUTH,
                            "identity": {GWORKSPACE_PATTERN_KEY: pattern}, "secret_keys": []}
    row = admin_store.put_integration(session, vendor=GWORKSPACE_VENDOR, name=name, base_access=base_access, spec=spec,
                                      credential_ref=None, actor=actor)
    # "Agents may read and write" lifts the ceiling to the level that changes files; what a
    # person shares, and as Viewer or Editor, is the outer wall either way.
    writes = base_access == "write"
    try:
        ceiling = bab_mod.connect_ceiling(bab, GWORKSPACE_VENDOR, actor, writes=writes)
        bab.put_integration(row.id, GWORKSPACE_VENDOR, {"name": name}, ceiling, actor)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"the permission service refused: {exc}")
        return row
    detail = ("connected; an agent granted it reads the Drive files, Docs, Sheets and Slides shared with its own "
              "Google address" + (", and changes the ones shared with it as Editor" if writes else ""))
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
    return row


def _connect_okta(
    session: Session, clients: Clients | None, config: Config, bab, *, name: str, base_access: str, trust: str,
    actor: str, identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """Okta: check the token with the organization, store it beside the domain
    where the gateway's handler reads them, and hold the connection in the
    permission service. One row, id `okta`: its synced Secret is the one the
    gateway mounts. A token Okta refuses is stored nowhere."""
    if bab is None:
        raise ConnectRefused("Okta needs the permission service, which decides what each agent may do there; turn Access on first")
    sero = clients.sero if clients is not None else None
    if sero is None or not config.sero_url:
        raise ConnectRefused("the Secrets add-on is off, so the room has nowhere to hold the credential; turn it on first")
    domain = okta_domain(identity["domain"])
    token = secrets[SECRET_KEY].strip()
    _okta_probe(name, domain, token)
    stored = {SECRET_KEY: token, OKTA_DOMAIN_KEY: domain}
    spec: dict[str, Any] = {
        "address": "",
        "trust": trust if trust in ("trusted", "untrusted") else "untrusted",
        "auth": OKTA_AUTH,
        "identity": {"domain": domain},
        "secret_keys": sorted(stored),
    }
    row = admin_store.put_integration(session, vendor=OKTA_VENDOR, name=name, base_access=base_access, spec=spec,
                                      credential_ref=None, actor=actor)
    path = credential_path(row.id)
    try:
        sero.put_secret(actor, path, stored)
        if config.gateway_namespace:
            sero.ensure_synced(actor, ROOM_APP, path, config.gateway_namespace, secret_name(row.id))
        row.credential_ref = path
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"the secrets add-on refused: {exc}")
        return row
    detail = f"{name} accepted the API token for {domain}; credential stored"
    if not config.gateway_namespace and first_gateway_on(config):
        # Only the first gateway reads the synced copy; a room without one owes nobody a sync.
        detail += "; no gateway namespace is set, so it is not synced to the gateway yet"
    # "Agents may read and write" lifts the ceiling to the level that changes things; the
    # token's own admin role in Okta is the outer wall either way.
    writes = base_access == "write"
    try:
        ceiling = bab_mod.connect_ceiling(bab, OKTA_VENDOR, actor, writes=writes)
        for_service = {"domain": domain, "name": name}
        bab.put_integration(row.id, OKTA_VENDOR, for_service, ceiling, actor)
        # A service that serves Okta's tools itself makes each call with the token, so it is
        # handed it here: on the first connect and on every Replace, which is this same path.
        kept = _keep_credential(bab, row.id, OKTA_VENDOR, for_service, ceiling, actor, {"token": token},
                                what="the API token")
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    detail += ("; connected in the permission service, agents may ask to look people and groups up"
               + (" and to change group membership and assignments" if writes else "")) + kept
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
    return row


def _connect_fastly(
    session: Session, clients: Clients | None, config: Config, bab, *, name: str, base_access: str, trust: str,
    actor: str, secrets: dict[str, str],
) -> AdminIntegration:
    """Fastly: check the token with Fastly, store it, and hand it to the
    permission service, which keeps it and serves Fastly's tools itself. One
    row, id `fastly`. Fastly's API is at one address for every account, so
    the connection carries no host, and no gateway reads the stored token, so
    nothing is synced to one. A token Fastly refuses is stored nowhere."""
    if bab is None:
        raise ConnectRefused("Fastly needs the permission service, which decides what each agent may do there; turn Access on first")
    sero = clients.sero if clients is not None else None
    if sero is None or not config.sero_url:
        raise ConnectRefused("the Secrets add-on is off, so the room has nowhere to hold the credential; turn it on first")
    held = session.get(AdminIntegration, FASTLY_VENDOR)
    if held is not None and (held.spec or {}).get("auth") != FASTLY_AUTH:
        # A row of the plain token kind has a gateway target and a synced copy of its own,
        # which only its Remove takes back.
        raise ConnectRefused(f"{held.name} is connected here the way an earlier version did it; remove that "
                             "connection first, then add Fastly again")
    _service_knows(bab, FASTLY_VENDOR, "a Fastly API token", actor)
    token = secrets[SECRET_KEY].strip()
    _fastly_probe(name, token)
    spec: dict[str, Any] = {
        "address": "",
        "trust": trust if trust in ("trusted", "untrusted") else "untrusted",
        "auth": FASTLY_AUTH,
        "identity": {},
        "secret_keys": [SECRET_KEY],
    }
    row = admin_store.put_integration(session, vendor=FASTLY_VENDOR, name=name, base_access=base_access, spec=spec,
                                      credential_ref=None, actor=actor)
    path = credential_path(row.id)
    try:
        sero.put_secret(actor, path, {SECRET_KEY: token})
        row.credential_ref = path
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"the secrets add-on refused: {exc}")
        return row
    detail = f"{name} accepted the API token; credential stored"
    # "Agents may read and write" lifts the ceiling to the one level that changes something,
    # a purge; the token's own scope at Fastly is the outer wall either way.
    writes = base_access == "write"
    try:
        ceiling = bab_mod.connect_ceiling(bab, FASTLY_VENDOR, actor, writes=writes)
        for_service = {"name": name}
        bab.put_integration(row.id, FASTLY_VENDOR, for_service, ceiling, actor)
        # The service makes every call with the token, so it is handed it here: on the first
        # connect and on every connect after it, which is this same path.
        kept = _keep_credential(bab, row.id, FASTLY_VENDOR, for_service, ceiling, actor, {"token": token},
                                what="the API token")
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    if not kept:
        # Only the service's own tools reach Fastly: a service that took no token serves nothing.
        admin_store.set_integration_state(
            session, row.id, state=admin_store.STATE_FAILED,
            detail=f"{detail}; the permission service did not take the API token, so no agent can use the connection: "
                   "it needs a newer version first")
        return row
    detail += ("; connected in the permission service, agents may ask to read services, TLS, statistics and the account"
               + (" and to purge by surrogate key" if writes else "")) + kept
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
    return row


def server_id(name: str) -> str:
    """The id an MCP server's connection goes by, from the name the admin gave it."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]", "-", name.strip().lower())).strip("-")


def _service_knows(bab, vendor: str, what: str, actor: str) -> None:
    """Refuse a kind the permission service is too old to keep a credential
    for, before the room asks anyone anything."""
    try:
        known = any(v.get("vendor") == vendor for v in bab.vendors(actor))
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; nothing was connected") from exc
    if not known:
        raise ConnectRefused(f"this room's permission service does not keep {what} yet; it needs a newer version first")


def _check_server_id(session: Session, bab, integration_id: str, name: str, actor: str) -> None:
    """Refuse a name whose id would land on something else: another kind of
    connection, a vendor the permission service knows, or the id an agent's
    own slice of a connection goes by (`<connection>-<agent>`)."""
    if not _SERVER_ID.match(integration_id):
        raise ConnectRefused(f"{name!r} cannot name an MCP server: use 2 to 40 letters, digits, spaces or hyphens, "
                             "starting with a letter (it becomes the name of its tools)")
    taken = f"the name {name!r} is taken: {{}}; give the server another name"
    row = session.get(AdminIntegration, integration_id)
    if row is not None and (row.spec or {}).get("auth") != MCP_SERVER_AUTH:
        raise ConnectRefused(taken.format(f"the room already holds {row.name} as {integration_id}"))
    if any(v.get("vendor") == integration_id for v in bab.vendors(actor)):
        raise ConnectRefused(taken.format(f"{integration_id} is a vendor the room connects its own way"))
    if integration_id in map(gateway_lane.amplitude_region_id, gateway_lane.AMPLITUDE_REGIONS):
        raise ConnectRefused(taken.format(f"{integration_id} is kept for Amplitude's connection in that data region"))
    for held in bab.integrations(actor):
        if held.get("integration") == integration_id and held.get("vendor") != MCP_VENDOR:
            raise ConnectRefused(taken.format(f"the permission service holds a {held.get('vendor')} connection as {integration_id}"))
    for other in admin_store.list_integrations(session):
        if (other.spec or {}).get("auth") == GITHUB_AUTH and integration_id.startswith(f"{other.id}-"):
            raise ConnectRefused(taken.format(f"ids that start with {other.id}- belong to agents' own repository sets"))


def _connect_mcp_server(
    session: Session, clients: Clients | None, config: Config, bab, *, name: str, base_access: str, address: str,
    actor: str, identity: dict[str, str], secrets: dict[str, str], groups: list[str] | None = None,
) -> AdminIntegration:
    """Any MCP server, by its address. The room asks the server for its tools
    with the token, so a token it refuses is kept nowhere; the permission
    service keeps the token and leases it; the gateway gets one target, the
    tools the server marks read-only behind one scope and the rest behind
    another. The row carries the owner and the tool lists as they stood, and
    the room groups it is kept to when the admin chose any (`offered_groups`).

    An app that issues its own tokens (kobo#616) connects through
    `_connect_mcp_app` instead: nothing of it is listed, since the room never
    holds one of its tokens."""
    if bab is None:
        raise ConnectRefused("an MCP server needs the permission service, which keeps its token and decides what each "
                             "agent may use; turn Access on first")
    _service_knows(bab, MCP_VENDOR, "MCP servers", actor)
    if not address.strip().startswith("https://"):
        raise ConnectRefused("an MCP server is reached over HTTPS: give its whole address starting with https://, "
                             "such as https://tools.example.com/mcp (the room and its gateway call it exactly as given)")
    # A listed vendor's address is the room's own and known whole, a bare host included
    # (some answer at their root); a typed one has to name its path.
    address = address if identity.get(mcp_vendors.IDENTITY_KEY) else mcp_address(address)
    integration_id = server_id(name)
    _check_server_id(session, bab, integration_id, name, actor)
    owner = identity["owner"].strip()
    if mcp_sign_in(identity) in bab_mod.MCP_APP_SIGN_INS:
        return _connect_mcp_app(session, clients, config, bab, integration_id=integration_id, name=name,
                                base_access=base_access, address=address, owner=owner, actor=actor,
                                identity=identity, secrets=secrets, groups=groups)
    token = secrets[SECRET_KEY].strip()
    tools = _mcp_tools(name, address, token)
    read = sorted({t["name"] for t in tools if read_only(t)})
    write = sorted({t["name"] for t in tools} - set(read))
    if not tools:
        raise ConnectRefused(f"{name} lists no tools to this token, so there is nothing to connect")
    writes = base_access == "write"
    if not writes and not read:
        raise ConnectRefused(f"{name} marks none of its {len(tools)} tools as read-only, so a read connection would open "
                             "nothing; connect it for reading and writing, or have the server mark its read tools (readOnlyHint)")
    spec: dict[str, Any] = {
        "url": address,
        "trust": "untrusted",
        "auth": MCP_SERVER_AUTH,
        "identity": {"owner": owner},
        "audit_log": True,
        "tools": {"read": read, "write": write},
        # The permission service is sent both lists with the connection (`service_spec`).
        TOOLS_SENT: True,
        "secret_keys": [SECRET_KEY],
        **({"groups": groups} if groups else {}),
        # A vendor the page lists by name (`kobo_api.mcp_vendors`): its tile, its logo.
        **({"catalog": identity[mcp_vendors.IDENTITY_KEY]} if identity.get(mcp_vendors.IDENTITY_KEY) else {}),
    }
    row = admin_store.put_integration(session, vendor=MCP_VENDOR, name=name, base_access=base_access, spec=spec,
                                      credential_ref=None, actor=actor, integration_id=integration_id)
    detail = (f"{name} accepted the token and lists {len(tools)} tool{'' if len(tools) == 1 else 's'}: "
              f"{len(read)} marked read-only, {len(write)} not")
    try:
        ceiling = bab_mod.all_permissions(bab, MCP_VENDOR, actor) if writes else bab_mod.read_permissions(bab, MCP_VENDOR, actor)
        _, credential = bab_mod.mcp_connection(name=name, address=address, owner=owner, token=token)
        # Every agent's call carries this one token, so the service is told which permission opens
        # which tool, from the target the gateway gets below.
        for_service = _spec_for_service(session, clients, bab, row, actor)
        bab.put_integration(row.id, MCP_VENDOR, for_service, ceiling, actor, credential=credential)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    gateway_lane.remember_server(session, row.id)
    detail += ("; the permission service keeps the token, and agents may ask to use its read tools"
               + (" or every tool" if writes else "")) + _offered_sentence(groups or [])
    return _attach_mcp_target(session, clients, config, row, detail=detail, waiting=False, actor=actor, label=name)


def mcp_resource(address: str) -> str:
    """The server an app's token is for: the address the gateway calls, exactly as the
    admin gave it. The app's owner puts the same value in their rule for which tokens
    the server accepts, so it is never reshaped."""
    return mcp_address(address)


def _connect_mcp_app(
    session: Session, clients: Clients | None, config: Config, bab, *, integration_id: str, name: str, base_access: str,
    address: str, owner: str, actor: str, identity: dict[str, str], secrets: dict[str, str],
    groups: list[str] | None = None,
) -> AdminIntegration:
    """An MCP server whose app issues a token of its own for each agent's lease
    (kobo#616). The permission service asks the app for one read token before
    anything is kept, signing in as the form says: with its signed identity
    (no secret anywhere) or with a client id and secret (which the service
    keeps). An app that refuses is kept nowhere. The room never holds a token
    of the app's, so the row carries no tool lists: every tool sits behind the
    read scope on the gateway and the token's own scope decides what a call
    may do."""
    sign_in = mcp_sign_in(identity)
    by_secret = sign_in == bab_mod.MCP_SIGN_IN_CLIENT_SECRET
    token_url = identity["token_url"].strip()
    resource = mcp_resource(address)
    client_id = identity.get("client_id", "").strip() if by_secret else ""
    client_secret = secrets.get(MCP_CLIENT_SECRET_KEY, "").strip() if by_secret else ""
    try:
        probe = bab.probe_mcp(token_url, resource, sign_in, actor, client_id=client_id or None,
                              client_secret=client_secret or None)
    except ClientError as exc:
        said = str(exc).replace(client_secret, "***") if client_secret else str(exc)
        raise ConnectRefused(f"{said}; nothing was connected") from None
    spec: dict[str, Any] = {
        "url": address,
        "trust": "untrusted",
        "auth": MCP_SERVER_AUTH,
        "sign_in": sign_in,
        "token_url": token_url,
        "resource": resource,
        "identity": {"owner": owner, **({"client_id": client_id} if by_secret else {})},
        "audit_log": True,
        "secret_keys": [MCP_CLIENT_SECRET_KEY] if by_secret else [],
        **({"groups": groups} if groups else {}),
    }
    row = admin_store.put_integration(session, vendor=MCP_VENDOR, name=name, base_access=base_access, spec=spec,
                                      credential_ref=None, actor=actor, integration_id=integration_id)
    who = str(probe.get("signed_in_as") or (f"client_id {client_id}" if by_secret else "its signed identity"))
    detail = f"{name} issued the permission service a token ({who})"
    writes = base_access == "write"
    try:
        ceiling = bab_mod.all_permissions(bab, MCP_VENDOR, actor) if writes else bab_mod.read_permissions(bab, MCP_VENDOR, actor)
        for_service, credential = bab_mod.mcp_connection(
            name=name, address=address, owner=owner, sign_in=sign_in, token_url=token_url, resource=resource,
            client_id=client_id, client_secret=client_secret)
        bab.put_integration(row.id, MCP_VENDOR, for_service, ceiling, actor, credential=credential)
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    gateway_lane.remember_server(session, row.id)
    detail += ("; the permission service keeps the client secret" if by_secret else "; no secret is kept anywhere")
    detail += (", and each agent granted it is issued a token of its own, for reading"
               + (" or for reading and writing" if writes else "")) + _offered_sentence(groups or [])
    return _attach_mcp_target(session, clients, config, row, detail=detail, waiting=False, actor=actor, label=name)


# What the guide shows an app's owner in place of its example values (`guide.with_room_values`).
# Anybody signed in may open the guide, so the service is asked at most once in ten minutes,
# and again after one when it had nothing to say.
_TRUST_VALUES_KEEP_S, _TRUST_VALUES_RETRY_S = 600.0, 60.0
_trust_values: tuple[Any, float, dict[str, str] | None] | None = None


def mcp_trust_values(clients: Clients | None) -> dict[str, str] | None:
    """The issuer, subject and audience of the room's signed identity, as an app's owner
    writes them into a trust rule; None for a room with no permission service, one whose
    service has no signed identity, and one whose service did not answer. Never raises:
    the guide then shows its example values."""
    global _trust_values
    bab = _bab(clients)
    if bab is None:
        return None
    now, held = time.monotonic(), _trust_values
    if held is not None and held[0] is bab and now < held[1]:
        return held[2]
    values: dict[str, str] | None = None
    try:
        got = bab.mcp_identity(bab_mod.ROOM_ACTOR)
        if got.get("issuer") and got.get("subject"):
            values = {key: str(got.get(key) or "") for key in ("issuer", "subject", "audience")}
    except ClientError:
        values = None
    _trust_values = (bab, now + (_TRUST_VALUES_KEEP_S if values else _TRUST_VALUES_RETRY_S), values)
    return values


def mcp_setup(clients: Clients | None, *, actor: str = "operator@room") -> dict[str, Any]:
    """What the MCP server form shows for an app that issues its own tokens
    (kobo#616): the signed identity an app's owner writes a trust rule for
    (`issuer`, `subject`, `email`, and `audience`, null when each app's token
    address is the audience), or the sentence that says the room has none, in
    which case the form offers a client id and secret."""
    bab = _bab(clients)
    identity: dict[str, str | None] | None = None
    identity_note: str | None = None
    if bab is None:
        identity_note = "an MCP server connects through the permission service; turn Access on first"
    else:
        try:
            got = bab.mcp_identity(actor)
            identity = {"issuer": str(got.get("issuer") or ""), "subject": str(got.get("subject") or ""),
                        "email": str(got.get("email") or "") or None, "audience": str(got.get("audience") or "") or None}
        except ClientError as exc:
            identity_note = ("this room has no signed identity to show an app, so an app signs it in with a client id "
                             "and a secret instead" if "no signed identity" in str(exc) else str(exc))
    return {"identity": identity, "identity_note": identity_note, "token_seconds": bab_mod.MCP_TOKEN_SECONDS}


def _connect_amplitude(
    session: Session, clients: Clients | None, config: Config, bab, *, name: str, actor: str,
    identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """Amplitude through the permission service: the service exchanges the
    service account's client id and secret for a token once to check them (a
    pair Amplitude refuses is kept nowhere), then keeps the pair and leases a
    short-lived token per agent. One row per data region (`_amplitude_id`);
    read-only."""
    if bab is None:
        raise ConnectRefused("Amplitude needs the permission service, which keeps the service account and decides what "
                             "each agent may read; turn Access on first")
    _service_knows(bab, AMPLITUDE_VENDOR, "Amplitude", actor)
    region = identity.get("region") or AMPLITUDE_DEFAULT_REGION
    integration_id = _amplitude_id(session, region)
    client_id = identity["client_id"]
    secret = secrets[AMPLITUDE_SECRET_KEY].strip()
    try:
        bab.probe_amplitude(client_id, secret, region, actor)
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; check the service account's client id and secret, its data region, and that MCP "
                             "access is on for the organization; nothing was connected") from exc
    spec: dict[str, Any] = {
        "url": AMPLITUDE_ADDRESSES[region],
        "trust": "untrusted",
        "auth": AMPLITUDE_AUTH,
        "identity": {"client_id": client_id, "region": region},
        "secret_keys": [AMPLITUDE_SECRET_KEY],
    }
    row = admin_store.put_integration(session, vendor=AMPLITUDE_VENDOR, name=name, base_access="read", spec=spec,
                                      credential_ref=None, actor=actor, integration_id=integration_id)
    detail = f"Amplitude accepted the service account {client_id} for its {region.upper()} region"
    try:
        bab.put_integration(row.id, AMPLITUDE_VENDOR, {"name": name, "region": region},
                            bab_mod.read_permissions(bab, AMPLITUDE_VENDOR, actor), actor,
                            credential={"client_id": client_id, "client_secret": secret})
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    detail += "; the permission service keeps it, and agents may ask to read and query analytics"
    return _attach_mcp_target(session, clients, config, row, detail=detail, waiting=False, actor=actor,
                              label="Amplitude's MCP server")


# What a Wiz connect is told in a room where no gateway reaches servers through the service.
WIZ_NEEDS_CARRIER = ("Wiz is reached through the permission service, which signs each call in itself, and this room's "
                     "tool gateway does not reach servers that way yet, so no agent could use the connection and "
                     "nothing was saved.")


def _connect_wiz(
    session: Session, clients: Clients | None, config: Config, bab, *, name: str, actor: str,
    identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """Wiz through the permission service: the service tries the Wiz MCP
    integration's client ID and secret with Wiz once (a pair Wiz refuses is
    kept nowhere), then keeps the pair and signs each call it carries to Wiz's
    hosted MCP server in with it and the tenant's data center. One row, id
    `wiz`; read only. The connection goes to the service with its tool rules
    (`service_spec`), so no tool is open there before the rules are. The room
    stores nothing of the credential."""
    if bab is None:
        raise ConnectRefused("Wiz needs the permission service, which keeps the integration's client ID and secret and "
                             "decides what each agent may read; turn Access on first")
    if not tool_gateway_on(config):
        # The pair is leased to the service's own carrier alone: a gateway that holds a
        # connection's credential itself would be handed none.
        raise ConnectRefused(WIZ_NEEDS_CARRIER)
    held = session.get(AdminIntegration, WIZ_VENDOR)
    if held is not None and (held.spec or {}).get("auth") != WIZ_AUTH:
        # A row of the key pair kind has a stored pair and a gateway target of its own,
        # which only its Remove takes back.
        raise ConnectRefused(f"{held.name} is connected here the way an earlier version did it; remove that "
                             "connection first, then add Wiz again")
    _service_knows(bab, WIZ_VENDOR, "a Wiz connection", actor)
    client_id, secret = identity["client_id"], secrets[WIZ_SECRET_KEY].strip()
    data_center = identity["data_center"].lower()
    toolset = identity.get("toolset", "").lower() or WIZ_TOOLSETS[0]
    try:
        bab.probe_wiz(client_id, secret, data_center, toolset, actor)
    except ClientError as exc:
        raise ConnectRefused(f"{exc}; check the client ID and secret of the Wiz MCP integration and the data center "
                             "under Tenant Info; nothing was connected") from exc
    spec: dict[str, Any] = {
        "url": wiz_address(toolset),
        "trust": "untrusted",
        "auth": WIZ_AUTH,
        "identity": {"client_id": client_id, "data_center": data_center, "toolset": toolset},
        "secret_keys": [WIZ_SECRET_KEY],
    }
    row = admin_store.put_integration(session, vendor=WIZ_VENDOR, name=name, base_access="read", spec=spec,
                                      credential_ref=None, actor=actor)
    detail = f"Wiz accepted the client ID {client_id} for the {data_center} data center"
    try:
        bab.put_integration(row.id, WIZ_VENDOR, _spec_for_service(session, clients, bab, row, actor) or {},
                            bab_mod.read_permissions(bab, WIZ_VENDOR, actor), actor,
                            credential={"client_id": client_id, "client_secret": secret})
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED,
                                          detail=f"{detail}; the permission service refused: {exc}")
        return row
    detail += ("; the permission service keeps it, and agents may ask to read issues, vulnerabilities, configuration, "
               "inventory, code, runtime events and cost")
    return _attach_mcp_target(session, clients, config, row, detail=detail, waiting=False, actor=actor,
                              label="Wiz's MCP server")


def _connect(
    session: Session,
    clients: Clients | None,
    config: Config,
    *,
    vendor: str,
    name: str,
    base_access: str,
    credential: str,
    address: str,
    trust: str,
    actor: str,
    auth: str = "token",
    identity: dict[str, str] | None = None,
    secrets: dict[str, str] | None = None,
    groups: list[str] | None = None,
    room_groups: list[str] | None = None,
    notes: ProbeNotes | None = None,
) -> AdminIntegration:
    """The three steps above. The row is committed by the caller; a
    projection that fails leaves the row `pending` with the failure in
    `state_detail`, never an exception past the audit event."""
    identity = {k: v.strip() for k, v in (identity or {}).items() if v and v.strip()}
    secrets = {k.upper(): v for k, v in (secrets or {}).items() if v and v.strip()}
    if credential.strip() and SECRET_KEY not in secrets:
        secrets[SECRET_KEY] = credential.strip()
    if auth == MCP_SERVER_AUTH and identity.get(mcp_vendors.IDENTITY_KEY):
        # A vendor the page lists by name: its name and address are the room's to say.
        try:
            name, address, identity = mcp_vendors.preset(identity, actor)
        except mcp_vendors.UnknownVendor as exc:
            raise ConnectRefused(str(exc)) from None
    check_auth(auth, identity, secrets)
    if groups and auth != MCP_SERVER_AUTH:
        raise ConnectRefused("only an MCP server can be offered to some groups and not to others")
    if gateway_holds(vendor, auth) and not gateway_credentials_on(config):
        # Nothing is stored and nobody is asked: no gateway this room names could use the credential.
        raise ConnectRefused(NOTHING_SERVES.format(name=name.strip() or "the vendor"))
    bab = notes if notes is not None and notes.service is not None else _bab(clients)
    if auth == SLACK_AUTH:
        return _connect_slack(session, clients, vendor=vendor, name=name, base_access=base_access, trust=trust,
                              actor=actor, identity=identity, secrets=secrets)
    if auth == OKTA_AUTH:
        return _connect_okta(session, clients, config, bab, name=name, base_access=base_access, trust=trust,
                             actor=actor, identity=identity, secrets=secrets)
    if auth == FASTLY_AUTH:
        return _connect_fastly(session, clients, config, bab, name=name, base_access=base_access, trust=trust,
                               actor=actor, secrets=secrets)
    if auth == GWORKSPACE_AUTH:
        return _connect_gworkspace(session, bab, name=name, base_access=base_access, actor=actor)
    if auth == MCP_SERVER_AUTH:
        return _connect_mcp_server(session, clients, config, bab, name=name, base_access=base_access, address=address,
                                   actor=actor, identity=identity, secrets=secrets,
                                   groups=_server_groups(session, name, groups, room_groups))
    if auth == AMPLITUDE_AUTH:
        return _connect_amplitude(session, clients, config, bab, name=name, actor=actor, identity=identity, secrets=secrets)
    if auth == WIZ_AUTH:
        return _connect_wiz(session, clients, config, bab, name=name, actor=actor, identity=identity, secrets=secrets)
    if auth == DATADOG_AUTH:
        return _connect_datadog(session, clients, config, bab, vendor=vendor, name=name, base_access=base_access,
                                address=address, trust=trust, actor=actor, identity=identity, secrets=secrets)
    if auth == GITHUB_AUTH:
        return _connect_github(session, clients, config, bab, vendor=vendor, name=name, base_access=base_access,
                               address=address, trust=trust, actor=actor, identity=identity, secrets=secrets)
    if auth in GCP_AUTHS:
        row = _connect_gcp(session, clients, config, bab, vendor=vendor, name=name, base_access=base_access,
                           trust=trust, actor=actor, auth=auth, identity=identity)
        _fill_models_gateway(session, clients, config, row)
        return row
    if auth in AZURE_AUTHS:
        return _connect_azure(session, clients, config, bab, name=name, trust=trust, actor=actor, auth=auth,
                              identity=identity)
    if auth == SELF_HOSTED_AUTH:
        row = _connect_self_hosted(session, clients, config, vendor=vendor, name=name, base_access=base_access,
                                   trust=trust, actor=actor, identity=identity, secrets=secrets)
        _fill_models_gateway(session, clients, config, row)
        return row
    row = _connect_cloud_or_token(session, clients, config, bab, vendor=vendor, name=name, base_access=base_access,
                                  address=address, trust=trust, actor=actor, auth=auth, identity=identity, secrets=secrets)
    if (row.spec or {}).get("models"):
        # An AWS account with Bedrock ticked (kobo#390): the gateway learns its models now.
        _fill_models_gateway(session, clients, config, row)
    return row


def probe_warnings(answer: Any) -> list[str]:
    """What a probe of the permission service says is worth a person's eye: the connection
    is good, and something about what it can reach is not (an Amplitude service account
    that can see no project, a Google Cloud folder with no project under it). Sentences
    only, a handful at most; anything else in the answer is ignored."""
    said = answer.get("warnings") if isinstance(answer, dict) else None
    if not isinstance(said, list):
        return []
    return [w.strip() for w in said if isinstance(w, str) and w.strip()][:5]


class ProbeNotes:
    """The permission service as one connect sees it, remembering what its probes warned
    of. Every `probe...` call goes through and its warnings are kept, whichever vendor's
    connect made it, so a vendor that starts warning needs nothing new here. Everything
    else is the service's own."""

    def __init__(self, service):
        self.service = service
        self.warnings: list[str] = []

    def __getattr__(self, name: str):
        attr = getattr(self.service, name)
        if not name.startswith("probe") or not callable(attr):
            return attr

        def noted(*args, **kwargs):
            answer = attr(*args, **kwargs)
            self.warnings += [w for w in probe_warnings(answer) if w not in self.warnings]
            return answer

        return noted


def connect(session: Session, clients: Clients | None, config: Config, **fields) -> AdminIntegration:
    """Connect one vendor (`_connect`), and keep on the row what the permission service's
    probes warned of on the way (`spec.warnings`): a connection that is good and reaches
    nothing says so on its row, not in an agent's empty answer a week later. A connect that
    warns of nothing clears what the last one left."""
    notes = ProbeNotes(_bab(clients))
    row = _connect(session, clients, config, notes=notes, **fields)
    spec = {k: v for k, v in (row.spec or {}).items() if k != "warnings"}
    if notes.warnings:
        spec["warnings"] = list(notes.warnings)
    if spec != (row.spec or {}):
        row.spec = spec
    return row


def _keep_credential(bab, integration_id: str, vendor: str, spec: dict[str, Any], ceiling: list[str], actor: str,
                     credential: dict[str, str], what: str = "the email and API token") -> str:
    """Hand a connection's own credential to the permission service to keep,
    and say so for the row's detail (`what` names it there): an Atlassian
    connection's email and API token (`{"email", "token"}`, which the service
    sends as Basic) or its service account's key (`{"token"}` alone, sent as
    a Bearer), or Okta's or Fastly's API token. The service needs it to make the
    connection's calls itself: carried for a second gateway
    (`carried_target`) or as tools it serves. The first gateway reads its own
    copy from the secrets service as before, so a room that runs both serves
    the connection from either. The service keeps one shape for a connection:
    saving either replaces the other.

    Saving the connection is the only hand-over there is: the secrets service
    never gives a value back, so the room cannot pass on a credential it was
    given before. A connection made earlier is handed over when an admin
    saves it again.

    The hand-over is a put of the connection, and a put replaces the spec the
    service holds, so it carries `spec`: the one the put before it sent, tool
    rules included.

    Only a service that keeps this vendor's credential is handed one. Its
    listing says so by answering `credential_kept` for the row; a service that
    does not answer is left as it was and nothing is added to the detail. A
    refusal (`ClientError`) is the caller's to put on the row: that is where
    a service that does not take a credential in this shape says so. The
    credential is never logged and never part of what is returned."""
    listed = next((i for i in bab.integrations(actor) if i.get("integration") == integration_id), {})
    if listed.get("credential_kept") is None:
        return ""
    bab.put_integration(integration_id, vendor, spec, ceiling, actor, credential=dict(credential))
    return f"; the permission service keeps {what} as well"


def bedrock_models_spec(identity: dict[str, str]) -> dict[str, str] | None:
    """The `models` an AWS account row carries when the Bedrock box is ticked:
    the provider, the region the gateway calls, and the role it assumes (the
    row's own). None when the box is not ticked."""
    if identity.get("models_provider") != MODELS_PROVIDER_BEDROCK:
        return None
    return {"provider": MODELS_PROVIDER_BEDROCK, "region": identity.get("models_region") or BEDROCK_DEFAULT_REGION,
            "role_arn": identity["role_arn"]}


def _connect_cloud_or_token(
    session: Session, clients: Clients | None, config: Config, bab, *, vendor: str, name: str, base_access: str,
    address: str, trust: str, actor: str, auth: str, identity: dict[str, str], secrets: dict[str, str],
) -> AdminIntegration:
    """The AWS kinds and the token kinds: probe, row, credential, then the
    permission service or the gateway. Split from `connect` so the Bedrock
    filler runs once over whatever row this leaves."""
    sero = clients.sero if clients is not None else None
    probe: dict[str, str] | None = None
    hub_role_arn: str | None = None
    if auth in ("aws_hub", "aws_spoke") and bab is None:
        raise ConnectRefused("AWS organizations and their accounts need the permission service; turn Access on first")
    if auth == "aws_role":
        identity.setdefault("audience", cloud_access.AUDIENCE)
        if bab is not None:
            try:
                probe = bab.probe_aws(identity["role_arn"], identity["audience"], actor)
            except ClientError as exc:
                raise ConnectRefused(f"{exc}; fix the role\'s trust policy and connect again") from exc
        else:
            probe = probe_aws_role(clients, identity["role_arn"], identity["audience"])
    elif auth == "aws_hub":
        identity.setdefault("audience", cloud_access.AUDIENCE)
        try:
            probe = bab.probe_aws(identity["hub_role_arn"], identity["audience"], actor)
        except ClientError as exc:
            raise ConnectRefused(f"{exc}; fix the hub role\'s trust policy and connect again") from exc
    elif auth == "aws_spoke":
        hub_role_arn = _org_hub(bab, identity["parent"], actor)
        identity["external_id"] = bab.external_id_for_org(identity["parent"])
        identity.setdefault("audience", cloud_access.AUDIENCE)
        try:
            probe = bab.probe_aws(identity["role_arn"], identity["audience"], actor,
                                  hub_role_arn=hub_role_arn, external_id=identity["external_id"])
        except ClientError as exc:
            raise ConnectRefused(f"{exc}; the account\'s role must trust the organization\'s hub with this external id; "
                                 "fix it and connect again") from exc
    if secrets and (sero is None or not config.sero_url):
        raise ConnectRefused("the Secrets add-on is off, so the room has nowhere to hold the credential; turn it on first")
    probe_note = ""
    # An Atlassian connection's credential as the permission service keeps it, and what the
    # row's detail calls it (`_keep_credential`); None for every other vendor.
    kept: tuple[dict[str, str], str] | None = None
    if auth in TOKEN_AUTHS:
        address = mcp_address(address)
    if auth == BASIC_AUTH:
        # The pair is checked with the vendor's server first, then stored joined as the one value
        # the gateway's basic scheme sends; the email stays readable on the row.
        if address:
            _basic_probe(name, address, identity[BASIC_USER_KEY], secrets[SECRET_KEY])
            probe_note = f"{name} accepted the email and API token; "
        if vendor == ATLASSIAN_VENDOR:
            # The same pair, apart: the service sends it as Basic.
            kept = ({"email": identity[BASIC_USER_KEY], "token": secrets[SECRET_KEY]}, "the email and API token")
        secrets = {SECRET_KEY: f"{identity[BASIC_USER_KEY]}:{secrets[SECRET_KEY]}"}
    elif auth == "token":
        if address and vendor in PROBED_TOKEN_VENDORS:
            # A service account's key is checked the same way, as the Bearer the gateway sends.
            _bearer_probe(name, address, secrets[SECRET_KEY])
            probe_note = f"{name} accepted the service account API key; "
        if vendor == ATLASSIAN_VENDOR:
            # The key alone: the service sends it as a Bearer.
            kept = ({"token": secrets[SECRET_KEY]}, "the service account API key")
    spec: dict[str, Any] = {
        # An MCP server's whole address is `url`; a kind with none keeps the empty `address` it always had.
        **({"url": address} if address and auth in TOKEN_AUTHS else {"address": address}),
        "trust": trust if trust in ("trusted", "untrusted") else "untrusted",
        "auth": auth,
        "identity": {k: v for k, v in identity.items() if k != "external_id"},
        "secret_keys": sorted(secrets),
    }
    if auth == "aws_hub":
        spec["kind"] = "org"
    elif auth == "aws_spoke":
        spec["kind"], spec["parent"], spec["account_id"] = "account", identity["parent"], identity["account_id"]
    # Models only (the `models` shape of the AWS sheet): the role holds the Bedrock
    # permissions and nothing else, so the row gets no ceiling and no agent is offered
    # the account; the person's tick is implied.
    models_only = auth == "aws_role" and str(identity.get("models_only", "")).strip().lower() in ("1", "true", "yes")
    if models_only:
        identity.setdefault("models_provider", MODELS_PROVIDER_BEDROCK)
    models = bedrock_models_spec(identity) if auth in BEDROCK_AUTHS else None
    if models:
        spec["models"] = models
        spec["identity"] = {k: v for k, v in spec["identity"].items()
                            if k not in ("models_provider", "models_region", "models_only")}
    if models_only:
        spec["models_only"] = True
    # Organizations, their accounts and directly assumed roles are named by the person
    # (acme-aws, acme-prod, acme-models), so the row id is the name, not the vendor: a
    # vendor may hold many of them (kobo#390: one account for Bedrock, another for audit).
    wanted_id = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:64] if auth.startswith("aws_") else None
    row = admin_store.put_integration(
        session, vendor=vendor, name=name, base_access=base_access, spec=spec,
        credential_ref=None, actor=actor, integration_id=wanted_id,
    )
    path = credential_path(row.id)
    try:
        if secrets:
            sero.put_secret(actor, path, dict(secrets))
            if config.gateway_namespace:
                sero.ensure_synced(actor, ROOM_APP, path, config.gateway_namespace, secret_name(row.id))
            row.credential_ref = path
    except ClientError as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"the secrets add-on refused: {exc}")
        return row
    detail = f"{probe_note}credential stored" if secrets else "no secret to store; the connection uses the room\'s own identity"
    minter = "the permission service" if bab is not None else "the gateway"
    if probe is not None:
        detail = f"AWS agreed: {minter} assumed the role in account {probe['account']}"
    elif auth == "aws_role":
        detail = "not checked with AWS: the gateway\'s admin plane is not wired; the role is taken at its word"
    if secrets and not config.gateway_namespace and first_gateway_on(config):
        # Only the first gateway reads the synced copy; a room without one owes nobody a sync.
        detail += "; no gateway namespace is set, so it is not synced to the gateway yet"
    if models:
        # No Bedrock read at connect: the permission service's AWS probe assumes the role
        # and stops there. The models are registered on the gateway as this role; the
        # first call an agent makes is the check with AWS.
        detail += (f"; Bedrock models in {models['region']} serve the room through this role, "
                   "registered on the model gateway and not yet checked with AWS")
    # The permission service holds the connection: what agents may be granted there (the
    # ceiling is every read permission the catalogue offers for the vendor; the role's or
    # token's own policy is the outer wall) and, for a cloud, what to assume.
    if bab is not None:
        parent_id: str | None = None
        if auth == "aws_role":
            spec_for_bab: dict[str, Any] = {"role_arn": identity["role_arn"], "audience": identity["audience"], "name": name}
            ceiling = [] if models_only else bab_mod.read_permissions(bab, vendor, actor)
        elif auth == "aws_hub":
            spec_for_bab = {"hub_role_arn": identity["hub_role_arn"], "audience": identity["audience"], "name": name,
                            "external_id": bab.external_id_for_org(wanted_id or name)}
            ceiling = []  # nothing is granted on an organization; its accounts carry the ceilings
        elif auth == "aws_spoke":
            parent_id = identity["parent"]
            spec_for_bab = {"spoke_role_arn": identity["role_arn"], "external_id": identity["external_id"],
                            "account_id": identity["account_id"], "audience": identity["audience"], "name": name}
            ceiling = bab_mod.read_permissions(bab, vendor, actor)
        else:
            # "Agents may read and write" on the sheet lifts the ceiling to every permission the
            # catalogue offers (its mutate tier too, with bab's shorter validity); "read" keeps
            # the read tier. The credential's own rights are the outer wall either way.
            ceiling = bab_mod.connect_ceiling(bab, vendor, actor, writes=base_access == "write")
            # An Atlassian connection signs every agent in with the one credential, so its spec
            # carries the tool rules (`service_spec`); any other vendor here sends an empty spec.
            spec_for_bab = _spec_for_service(session, clients, bab, row, actor) or {}
        try:
            bab.put_integration(row.id, vendor, spec_for_bab, ceiling, actor, parent=parent_id)
            if auth == "aws_hub":
                detail += "; connected in the permission service as an organization"
            elif models_only:
                detail += "; connected in the permission service with nothing to grant: it serves Bedrock models only"
            else:
                detail += "; connected in the permission service, agents may ask for its read permissions"
            if kept is not None:
                credential, what = kept
                detail += _keep_credential(bab, row.id, vendor, spec_for_bab, ceiling, actor, credential, what=what)
        except ClientError as exc:
            admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"{detail}; the permission service refused: {exc}")
            return row
        if auth == "aws_hub":
            # The accounts register themselves (#275): every one the hub can reach with the
            # organization's external id is connected now; the rest wait for the role.
            try:
                found = register_accounts(session, clients, config, org_id=row.id, actor=actor)
                detail += (f"; {len(found['connected'])} account(s) carry the role and are connected, "
                           f"{len(found['without_role'])} do not yet")
            except ClientError as exc:
                detail += f"; its accounts could not be checked yet: {exc}"
    if bab is not None and auth in ("aws_role", "aws_hub", "aws_spoke"):
        # Leases come from the permission service; the gateway has nothing to learn.
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
        return row
    # A token's target goes live through the admin plane when the room holds one
    # (liminal#222); the other kinds, and a room without one, go by pull request.
    live, fallback = _target_live_or_fallback(session, row, clients, detail)
    if live is None and fallback is None:
        return row
    if live:
        row.spec = {**dict(row.spec or {}), "gateway": GATEWAY_LIVE}
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=f"{detail}; {live}")
        return row
    try:
        pr = _gateway_pr(clients.github, config, row, remove=False, actor=actor)
    except (ClientError, OSError) as exc:
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_FAILED, detail=f"{detail}; the gateway pull request failed: {exc}")
        return row
    if pr:
        detail += f"{fallback} {pr}; serves after it merges and the gateway rolls"
        row.spec = {**dict(row.spec or {}), "pull_request": pr}
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_PENDING, detail=detail)
        return row
    if config.gateway_config_repo:
        detail += "; the gateway already carries this target"
        admin_store.set_integration_state(session, row.id, state=admin_store.STATE_APPLIED, detail=detail)
        return row
    detail += "; no gateway config repository is set, so add the target by hand"
    admin_store.set_integration_state(session, row.id, state=admin_store.STATE_PENDING, detail=detail)
    return row


def register_accounts(session: Session, clients: Clients | None, config: Config, *, org_id: str, actor: str) -> dict[str, Any]:
    """Ask the permission service which of an organization's accounts carry the spoke
    role (probed through the hub with the organization's one external id) and connect
    the ones that do: a row here and an account under the organization there, with the
    read ceiling. Accounts without the role are reported, not created. Safe to run again:
    connected accounts are left alone. A parent whose units are picked (`CLOUD_TREES`:
    a Google Cloud folder or organization, an Azure management group) is listed and
    nothing under it is connected here (`_list_units`)."""
    bab = _bab(clients)
    if bab is None:
        raise ConnectRefused("checking an organization\'s accounts needs the permission service")
    org = _org_or_refused(bab, org_id, actor, vendor=None)
    tree = CLOUD_TREES.get(str(org.get("vendor")))
    if tree is not None:
        return _list_units(bab, tree, org_id=org_id, actor=actor)
    # An organization connected before external ids were per organization has none in
    # the permission service; give it its id now (the same derivation the set-up page
    # shows), so discover can probe its accounts. Its spoke rows keep their own ids.
    if not (org.get("external_id") or (org.get("spec") or {}).get("external_id")):
        bab.put_integration(org_id, "aws", {"hub_role_arn": org.get("hub_role_arn") or bab.org_hub_role_arn(org_id, actor),
                                            "audience": cloud_access.AUDIENCE, "name": org.get("name") or org_id,
                                            "external_id": bab.external_id_for_org(org_id)}, [], actor)
    found = bab.discover_accounts(org_id, actor, cloud_access.ROLE_NAME)
    taken = {r.id for r in admin_store.list_integrations(session)} | {i["integration"] for i in bab.integrations(actor)}
    ceiling: list[str] | None = None
    out: dict[str, Any] = {"organization": org_id, "connected": [], "without_role": [], "already": []}
    for a in found.get("accounts", []):
        entry = {"id": a["id"], "name": a.get("name") or a["id"], "integration": a.get("integration"), "reason": a.get("reason")}
        if a.get("connected"):
            out["already"].append(entry)
            continue
        if not a.get("reachable"):
            out["without_role"].append(entry)
            continue
        base = re.sub(r"[^a-z0-9-]", "-", str(entry["name"]).lower()).strip("-")[:60] or a["id"]
        row_id = base if base not in taken else f"{base}-{a['id'][-4:]}"
        taken.add(row_id)
        if ceiling is None:
            ceiling = bab_mod.read_permissions(bab, "aws", actor)
        spec_for_bab = {"spoke_role_arn": a["role_arn"], "account_id": a["id"], "audience": cloud_access.AUDIENCE, "name": entry["name"]}
        bab.put_integration(row_id, "aws", spec_for_bab, ceiling, actor, parent=org_id)
        row = admin_store.put_integration(
            session, vendor="aws", name=str(entry["name"]), base_access="read",
            spec={"address": "", "trust": "untrusted", "auth": "aws_spoke", "kind": "account", "parent": org_id,
                  "account_id": a["id"], "identity": {"parent": org_id, "role_arn": a["role_arn"], "account_id": a["id"],
                                                      "audience": cloud_access.AUDIENCE}, "secret_keys": []},
            credential_ref=None, actor=actor, integration_id=row_id,
        )
        admin_store.set_integration_state(
            session, row.id, state=admin_store.STATE_APPLIED,
            detail="found through the organization\'s hub: the account carries the role; connected in the permission service, "
                   "agents may ask for its read permissions")
        entry["integration"] = row.id
        out["connected"].append(entry)
    return out


def _list_units(bab, tree: CloudTree, *, org_id: str, actor: str) -> dict[str, Any]:
    """The picked half of `register_accounts` (kobo#390, picked since 2026-11-09): the
    permission service lists every project under the folder or organization, or every
    subscription under the management group, the whole tree down, and says which it can
    read. Nothing connects here: the list is what the admin picks from
    (`connect_accounts`), so a parent of a hundred units does not become a hundred rows.
    The AWS-shaped keys stay for the pane: `already` holds the connected ones,
    `without_role` the ones that cannot be read yet, `connected` is empty."""
    found = bab.discover_accounts(org_id, actor)
    out: dict[str, Any] = {"organization": org_id, "parent": found.get("parent") or found.get("parent_resource"),
                           "connected": [], "already": [], "without_role": [], "accounts": []}
    for a in found.get("accounts", []):
        unit = str(a.get(tree.key) or a["id"])
        entry = {"id": unit, "name": a.get("name") or unit, "integration": a.get("integration"),
                 "reason": a.get("reason"), "connected": bool(a.get("connected")), "reachable": a.get("reachable"),
                 "project_number": str(a.get("project_number") or ""), "folder_path": list(a.get("folder_path") or [])}
        out["accounts"].append(entry)
        if entry["connected"]:
            out["already"].append(entry)
        elif not entry["reachable"]:
            out["without_role"].append(entry)
    return out


UNITS_PER_CONNECT = 50


def connect_accounts(session: Session, clients: Clients | None, *, org_id: str, actor: str,
                     accounts: list[str]) -> dict[str, Any]:
    """Connect the units an admin picked under a parent (2026-11-09; `CLOUD_TREES`): the
    projects under a Google Cloud folder or organization, the subscriptions under an
    Azure management group. Each must sit under the parent (the permission service's
    listing says where), is read once by the service before anything is written, and
    then is held there with the read ceiling and here as a row under the parent. A
    project's row id IS the project id (the gateway's handler leases by that id); a
    subscription's is its name in the room's spelling, since Azure's tools take either
    the name or the ID. A unit already connected is left alone; one that cannot be read,
    or one not under the parent, is reported, not written."""
    bab = _bab(clients)
    if bab is None:
        raise ConnectRefused("connecting what is under a parent needs the permission service")
    org = _org_or_refused(bab, org_id, actor, vendor=None)
    tree = CLOUD_TREES.get(str(org.get("vendor")))
    if tree is None:
        raise ConnectRefused(f"{org_id!r} is not a Google Cloud folder or organization or an Azure management group; "
                             "an AWS organization's accounts connect under Check accounts")
    wanted: list[str] = []
    for raw in accounts:
        unit = str(raw or "").strip()
        if unit and unit not in wanted:
            wanted.append(unit)
    if not wanted:
        raise ConnectRefused(f"pick at least one {tree.noun}")
    if len(wanted) > UNITS_PER_CONNECT:
        raise ConnectRefused(f"pick at most {UNITS_PER_CONNECT} {tree.noun}s at a time")
    azure = tree.vendor == AZURE_VENDOR
    # A subscription ID reads the same in either case; a project id is lowercase already.
    under = {str(a.get(tree.key) or a["id"]).lower(): a for a in bab.org_accounts(org_id, actor)}
    app: dict[str, str] = {}
    if azure:
        # A subscription signs in as its management group's app registration.
        kept = dict((getattr(session.get(AdminIntegration, org_id), "spec", None) or {}).get("identity") or {})
        app = {key: str(org.get(key) or kept.get(key) or "") for key in ("tenant_id", "client_id")}
    taken = {r.id for r in admin_store.list_integrations(session)} | {i["integration"] for i in bab.integrations(actor)}
    out: dict[str, Any] = {"organization": org_id, "connected": [], "already": [], "refused": []}
    ceiling: list[str] | None = None
    for unit in wanted:
        listed = under.get(unit.lower())
        entry = {"id": unit, "name": (listed or {}).get("name") or unit, "integration": (listed or {}).get("integration"), "reason": None}
        if not tree.unit_id.match(unit):
            entry["reason"] = tree.not_an_id
            out["refused"].append(entry)
            continue
        if listed is None:
            entry["reason"] = f"not under {org_id} as the permission service lists it"
            out["refused"].append(entry)
            continue
        if listed.get("connected"):
            out["already"].append(entry)
            continue
        unit = entry["id"] = str(listed.get(tree.key) or listed["id"])
        try:
            probe = bab.probe(tree.vendor, actor, what=f"the {tree.noun} {unit}", **app, **{tree.key: unit})
        except ClientError as exc:
            entry["reason"] = str(exc)
            out["refused"].append(entry)
            continue
        if ceiling is None:
            ceiling = bab_mod.read_permissions(bab, tree.vendor, actor)
        name = str(entry["name"])
        spec: dict[str, Any] = {"address": "", "trust": "untrusted", "auth": tree.auth, "kind": "account", "parent": org_id,
                                tree.key: unit, "identity": {"parent": org_id, tree.key: unit}, "secret_keys": [],
                                "folder_path": list(listed.get("folder_path") or [])}
        if azure:
            base = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]", "-", name.lower())).strip("-")[:60] or unit
            row_id = base if base not in taken else f"{base}-{unit[:8]}"
            for_service: dict[str, Any] = {tree.key: unit, "name": name}
        else:
            row_id = unit
            for_service = {tree.key: unit, "service_account": None, "name": name}
            number = str(probe.get("project_number") or listed.get("project_number") or "")
            if number:
                spec["project_number"] = number
        taken.add(row_id)
        bab.put_integration(row_id, tree.vendor, for_service, ceiling, actor, parent=org_id)
        row = admin_store.put_integration(
            session, vendor=tree.vendor, name=name, base_access="read", spec=spec, credential_ref=None, actor=actor,
            integration_id=row_id,
        )
        admin_store.set_integration_state(
            session, row.id, state=admin_store.STATE_APPLIED,
            detail=f"picked under its {tree.parent_noun}: {tree.reader} can read the {tree.noun}; connected in the "
                   "permission service, agents may ask for its read permissions")
        entry["integration"] = row.id
        out["connected"].append(entry)
    return out


def _remove_from_gateway(clients: Clients | None, config: Config, row: AdminIntegration, *, actor: str) -> str:
    """The gateway half of a disconnect, as one sentence. A target the admin
    plane holds live (`spec.gateway = "live"`, or a row that never had a pull
    request while the room holds an admin plane) is deleted there; a target
    that went by pull request gets the removal pull request. An admin plane
    without target routes sends the row down the pull-request path too."""
    spec = row.spec or {}
    went_live = spec.get("gateway") == GATEWAY_LIVE
    admin = _admin(clients)
    if went_live or (admin is not None and not spec.get("pull_request") and live_target_spec(row) is not None):
        if admin is None:
            return "left: the gateway\'s admin plane is not wired, so its live target stays"
        try:
            removed = apply_target_live(clients, row, remove=True)
        except ClientError as exc:
            if went_live or not targets_unsupported(exc):
                return f"left: {exc}"
        else:
            if removed:
                return removed
    github = getattr(clients, "github", None) if clients is not None else None
    try:
        pr = _gateway_pr(github, config, row, remove=True, actor=actor) if github is not None else None
    except (ClientError, OSError) as exc:
        return f"left: {exc}"
    return f"pull request open: {pr}" if pr else "nothing to remove"


def disconnect(session: Session, clients: Clients | None, config: Config, *, integration_id: str, actor: str) -> dict[str, Any]:
    """Reverse the three steps. The row goes first (it is the truth); each
    projection\'s outcome is reported back as a sentence."""
    bab = _bab(clients)
    row = session.get(AdminIntegration, integration_id)
    if row is None:
        # Connected straight into the permission service (never through this panel): take it out of there.
        if bab is not None:
            try:
                out = bab.delete_integration(integration_id, actor)
            except ClientError as exc:
                if "no integration" in str(exc):
                    # Gone on both sides: a second Remove while the first one was still
                    # opening the gateway's pull request lands here. Nothing to refuse.
                    return {"id": integration_id, "secret": "none", "gateway": "none", "access": "already removed"}
                raise ConnectRefused(str(exc)) from exc
            return {"id": integration_id, "secret": "none", "gateway": "none",
                    "access": f"removed; {out.get('grants_revoked', 0)} grant(s) revoked"}
        raise ConnectRefused(f"no integration {integration_id!r}")
    outcome: dict[str, Any] = {"id": integration_id, "secret": "left", "gateway": "left"}
    auth = (row.spec or {}).get("auth")
    # Slack, and a GitHub row made without the permission service, are the room's own
    # (kobo#377): nothing of theirs is in the service or on the gateway.
    room_only = auth in (SLACK_AUTH, SELF_HOSTED_AUTH) or bool((row.spec or {}).get("room_only"))
    if bab is not None and not room_only:
        try:
            out = bab.delete_integration(integration_id, actor)
            outcome["access"] = f"removed; {out.get('grants_revoked', 0)} grant(s) revoked"
        except ClientError as exc:
            outcome["access"] = f"left: {exc}"
    if auth in MCP_AUTHS or auth == SLACK_AUTH:
        # The keys live in the permission service's Secret and, for the room's own two
        # vendors, in the room's; never in the add-on or the gateway.
        kubectl = getattr(clients, "kubectl", None) if clients is not None else None
        gone: list[str] = []
        try:
            if auth in MCP_AUTHS and not room_only:
                if kubectl is None:
                    raise ClientError("this room cannot reach the permission service's namespace")
                kubectl.delete_secret(config.bab_namespace, DATADOG_SECRET if auth == DATADOG_AUTH else GITHUB_SECRET)
                gone.append("the permission service's")
            if auth in (GITHUB_AUTH, SLACK_AUTH):
                room_credentials.remove_values(clients, row.vendor)
                gone.append("the room's")
            outcome["secret"] = "removed"
        except ClientError as exc:
            outcome["secret"] = f"left: {exc}" + (f" (removed {' and '.join(gone)})" if gone else "")
    elif auth in LEASED_AUTHS:
        # The permission service keeps the credential and forgot it with the connection above.
        forgotten = str(outcome.get("access", "")).startswith("removed")
        outcome["secret"] = "removed" if forgotten else "left: the permission service still keeps it"
    elif auth == SELF_HOSTED_AUTH:
        # The key lives in the room's own Secret (kobo_api.self_hosted); a row without one has nothing to take back.
        kubectl = getattr(clients, "kubectl", None) if clients is not None else None
        if not row.credential_ref:
            outcome["secret"] = "none"
        elif kubectl is None:
            outcome["secret"] = "left: this room cannot reach its own Secrets"
        else:
            namespace, _, name = row.credential_ref[len(self_hosted.CREDENTIAL_REF_PREFIX):].partition("/")
            try:
                kubectl.delete_secret(namespace, name)
                outcome["secret"] = "removed"
            except ClientError as exc:
                outcome["secret"] = f"left: {exc}"
    else:
        sero = clients.sero if clients is not None else None
        if sero is not None and row.credential_ref:
            try:
                if config.gateway_namespace and auth not in SERVICE_ONLY_AUTHS:
                    sero.unsync(actor, ROOM_APP, config.gateway_namespace, secret_name(integration_id))
                sero.delete_secret(actor, row.credential_ref)
                outcome["secret"] = "removed"
            except ClientError as exc:
                outcome["secret"] = f"left: {exc}"
    # The gateway's target goes the way it came: off the admin plane, or by pull request.
    # A kind the gateway serves from its own handler never had a target: its tools stop
    # answering when the Secret above is gone. A toolset the permission service serves has
    # the card's target, which the next reconcile pass takes away with the card.
    nothing_there = room_only or auth in HANDLER_AUTHS
    outcome["gateway"] = "nothing to remove" if nothing_there else _remove_from_gateway(clients, config, row, actor=actor)
    if auth in LEASED_AUTHS:
        # The service ended the grants; the gateway's own grants still name the lane, and
        # nothing else walks an agent that held only this one. A server connected later
        # under the same name must inherit nobody.
        # The connection's own lane: removing one Amplitude region leaves the other's alone.
        lane = (gateway_lane.server_lane(row.id, gateway_lane.MCP_WRITE) if auth == MCP_SERVER_AUTH
                else gateway_lane.wiz_lane() if auth == WIZ_AUTH else gateway_lane.amplitude_lane(row.id))
        try:
            swept = gateway_lane.withdraw_lane(clients, lane) if lane is not None else []
        except ClientError as exc:
            outcome["gateway"] = f"left: {outcome['gateway']}; agents' gateway grants still name it: {exc}"
        else:
            if swept:
                outcome["gateway"] += f"; taken off the gateway grant of {', '.join(swept)}"
    went_wrong = any(str(v).startswith("left:") for v in outcome.values())
    served_models = bool((row.spec or {}).get("models"))
    admin_store.remove_integration(
        session, integration_id, actor=actor,
        landed=admin_store.LANDED_FAILED if went_wrong else admin_store.LANDED_APPLIED,
        detail="; ".join(f"{k}: {outcome[k]}" for k in ("access", "secret", "gateway") if k in outcome),
    )
    if served_models:
        # The provider is gone from the rows; the filler deletes exactly its models.
        result = model_providers.sync_from_session(session, clients, config)
        if result is not None:
            outcome["models"] = result.sentence()
    return outcome
