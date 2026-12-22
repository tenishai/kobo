"""The gateway lane follows the permission (kobo#327, per permission since kobo#365,
read from the gateway's handler cards since #524).

With the permission service on, an agent holds permissions, not lanes: a
grant on a Datadog connection lets it borrow a scoped application key for an
hour; a grant on its GitHub repository set lets it borrow an installation
token narrowed to that set. The tool gateway still has to let the agent's
calls through to the vendor's handler and to the vendor's MCP target, and it
decides that from its own grant table: a scope per target and an allowed
handler list per persona. This module keeps the two in step, so approving
the permission is the only thing anyone grants.

What a permission opens comes from two places:

- **The room's own targets.** The room puts the vendors' MCP servers on the
  gateway itself (`admin_integrations`), so their lanes are the room's to
  say: `TARGET_LANES` per vendor (any permission of that vendor), and
  `TARGET_PERMISSION_LANES` per (vendor, permission) for a vendor whose
  levels open different targets (GitHub: Read opens the read-only
  `github-mcp`, Review and Open pull requests open `github-mcp-write`) or
  different tools of one target (Wiz: each read opens its own area's tools
  on `wiz-mcp`, by the table `WIZ_AREAS`).
- **The gateway's handlers, as their cards say** (`GET /admin/cards`, liminal
  0.10.0). A card's `labels.vendor` names the vendor whose permissions open
  it, each tool's `permissions` the ones that open that tool (`*`: any of the
  vendor's), and its `required_scope` (else the card's) the scope a grant
  must hold to call it. `labels.audience: own-code` keeps a handler to agents
  that run their team's own code (kobo#483: `github-clone` hands its caller a
  token, which a model must never hold). A new handler, or a new tool, reaches
  agents with no change to the room. The cards are the gateway client's to
  answer: in a room that names agentgateway, the card for a toolset the
  permission service serves itself is that service's
  (`gateway_pair.GatewayPair.cards`), in the same shape.

`follow` recomputes the managed part of the agent's gateway grant from its
grants in the permission service and writes it live through the gateway's
admin plane, leaving whatever else the grant carries (scopes and handlers the
room did not put there) alone, and brings the agent's own bundle allow list
in step both ways: a pattern the agent now earns is added, one it no longer
earns is withdrawn (one commit, one restart). For an agent whose tools are
opened on demand the same commit names the services the new list reaches
(`tools.services`, `kobo_api.tools_on_demand.Rider`), so access and its
service lines never restart an agent twice. Best effort: it never raises,
it answers one sentence for the audit row.

What counts as the room's to withdraw is everything a lane names now, every
part a card's lane has ever named (`GatewayManaged`, so a handler that leaves
the cards is still withdrawn from every agent that held it), and the few
things retired before the room kept that record. A failed card read keeps the
last cards read (`GatewayCards`): read as "no handlers", one gateway restart
would strip every agent's tools on the next pass.

A lane new to the cards reaches the agents that already hold its vendor
without anyone granting again: the heal pass finds their gateway grant short
of what the lanes now owe, sets it, and brings the bundle allow list in step
in the same pass (`_heal_ready_agents`).

`tool_rules` says the same thing to the permission service, for a connection
every agent signs in to with one credential: which permissions open which of
its tools. It is read off the connection's gateway target and these lanes,
so the service and the gateway decide a call by one set of facts.

Some of the first gateway's handlers do what a vendor's own server also does,
and an agent the room writes is offered one of the two, not both. Two exist
to put an agent's name on what it writes (`SUPERSEDED_HANDLERS`): where the
permission service signs a vendor's writes instead
(`admin_integrations.signed_vendors`), the vendor's own tools are open for
them. One reads what a vendor's own server reads (`REPLACED_HANDLERS`): where
the room serves that server through the permission service
(`admin_integrations.carried_vendors`), its tools are the ones offered. Such
a handler is then in no lane of a room-written agent. It stays managed, so it
leaves the grant and the allow list of every such agent that held it. An
agent on its team's own code keeps it: its bundle is its team's to point at
the vendor's server, not the room's.

A toolset the permission service serves itself is not one of these. It keeps
the handler's name, its scope and its tool names, so its card takes the place
of the handler's card and the lane a permission earns is the same lane. No
name is listed here for it: which side serves the tools is decided where the
grant is written (`gateway_pair.GatewayPair.grant`).

A change that was approved for one scope (a scoped grant) is not a permission
of its vendor: nobody holds it whole. It earns what the handler cards say of
its name, and nothing from the room's own target tables, so a change in a
Jira project never brings Atlassian's read lane with it. A card may put the
one tool that changes things behind a scope of its own and name no permission
for it (`*`), because which change a call may make is decided on each call
(the permission service's `gcp.change` and `azure.change`, behind `gcp:write`
and `azure:write`). That scope is earned by a change in force on the vendor
and by nothing held whole (`CardTool.for_changes`): a read permission that
earned it would reach the tool with only the service's own check behind it. Where the change is
held on a vendor's own MCP server, the permission service carries each call
and holds its tool and its arguments to the scope, and the grant names the
tools it opens (`opens`). Such a change earns the reach to those tools:
the target that fronts them (`ChangeTarget`: GitHub's write target, the
Atlassian target, a connected server's own), behind its `required_scope` and
the scope each opened tool sits behind. Only on a target the permission
service carries in this room (`admin_integrations.change_targets`): on any
other, the scope would open the tool with nothing holding its arguments. A
tool behind a scope no permission earns stays closed (`Lanes.closed_tools`),
and a change none of whose tools open earns no reach. The scope on the
gateway is reach, never the control: the carrier holds every call. Such a
grant rides the passes every grant rides: `follow` on approve and on revoke,
`heal` when it runs out.

Import-light on purpose: it takes the clients bag and the permission-service
client it is handed, and never imports the app.
"""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import weakref
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple

import yaml
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import delivery
from .clients import ClientError
from .composer import update_agent_yaml_allow
from .kinds import KIND_CONNECTED, owns_repo
from .liminal_admin import ISSUER, GatewayGrant
from .models import Agent, AgentStatus, GatewayCards, GatewayManaged
from .repo_lock import repo_write_lock

log = logging.getLogger(__name__)

class Lane(NamedTuple):
    """What an agent granted a vendor (or one of its permissions) needs on the
    gateway (scopes, handlers) and in its own bundle (allow patterns, matched by
    the runtime with fnmatch): the gateway filters the catalog per grant, the
    runtime offers only what the bundle allows, so a permission has to open both."""

    scopes: tuple[str, ...]
    handlers: tuple[str, ...]
    allow: tuple[str, ...]


# What a scoped grant says in place of a tool's name when its scope leaves the tools open:
# every tool of the server.
EVERY_TOOL = "*"
# What marks a grant as one made for a scope, in the permission service's listing.
SCOPED_KIND = "scoped"


class Change(NamedTuple):
    """A change approved for one scope, as the lanes read it: a scoped grant of
    the write shape `permission`. `vendor` is the name a whole grant on the
    same connection is held under (`connection_vendor`), which is how the
    handler cards know it. `connection` is the room's connection it is on: an
    agent's own repository set counts as the connection it sits under. `tools`
    are the tools of a carried MCP server its scope opens, as the permission
    service lists them (`opens`), `EVERY_TOOL` for a scope that names none;
    empty for a change held anywhere else (the service's own tools, a cloud's
    own policy), which needs no reach of its own."""

    vendor: str
    permission: str
    connection: str
    tools: tuple[str, ...] = ()


class ChangeTarget(NamedTuple):
    """Where a change on one connection is made: the gateway target that
    fronts the vendor's writing tools and reaches them through the permission
    service, which holds each call to its scope. `scope` is the target's
    `required_scope`, `tool_scopes` the scope each tool it names sits behind,
    as `(tool, scope)` pairs. Built by `admin_integrations.change_targets`,
    for the targets the service carries in this room and no others."""

    connection: str
    target: str
    scope: str | None
    tool_scopes: tuple[tuple[str, str], ...] = ()

    def behind(self, tool: str) -> str | None:
        """The scope a grant must hold to call `tool` on the target."""
        return dict(self.tool_scopes).get(tool, self.scope)


# Amplitude keeps an organization's data in one region and serves each region from its own
# address, so a room may hold one connection per region (kobo#610). The first one connected
# keeps the id `amplitude` and the lane it always had, whatever its region; the other is
# `amplitude-<region>`, with a target, a scope and a lane of its own, so a grant on one
# opens nothing of the other. A held grant on that second connection travels as vendor
# `amplitude:<id>` (`held_permissions`). The regions are a fixed set, so every lane a room
# could have written is known here and is managed whether or not it is connected now.
AMPLITUDE_VENDOR = "amplitude"
AMPLITUDE_REGIONS = ("us", "eu")
AMPLITUDE_PREFIX = f"{AMPLITUDE_VENDOR}:"


def amplitude_region_id(region: str) -> str:
    """The id of the Amplitude connection for `region` when the room already holds another."""
    return f"{AMPLITUDE_VENDOR}-{region}"


def amplitude_lane(integration_id: str) -> Lane:
    """The lane a grant on one Amplitude connection earns: its own target, behind its one read scope."""
    target = f"{integration_id}-mcp"
    return Lane(scopes=(f"{integration_id}:read",), handlers=(target,), allow=(f"{target}.*",))


# Wiz's own hosted MCP server (2026-12-22), which the permission service carries: it signs
# every call in as the room's one Wiz integration, so what an agent may call there is decided
# by tool name alone. This table is that decision, and the one place to correct it: each
# read permission the service offers for Wiz, the scope it earns on the `wiz-mcp` target,
# and the tools that sit behind that scope. The gateway's target and the service's tool
# rules are both read off it (`wiz_tool_scopes`, `tool_rules`), and both match a tool by
# its exact name: neither takes a prefix or a pattern. A tool no row names sits behind
# `WIZ_CLOSED_SCOPE`, which no permission earns, so a tool Wiz adds later is open to nobody
# until a row here names it. The names are the ones seen on a Wiz connector, not yet read
# off a live tenant's own list.
WIZ_VENDOR = "wiz"
WIZ_TARGET = "wiz-mcp"
WIZ_ALL = "wiz_all_read"
WIZ_CLOSED_SCOPE = "wiz:closed"
WIZ_AREAS: dict[str, tuple[str, tuple[str, ...]]] = {
    "wiz_issues_read": ("wiz:issues", (
        "list_issues", "get_issue", "list_issues_grouped", "list_threats", "get_threat", "list_detections",
        "list_threat_detection_rules", "list_posture_issues", "get_posture_issue")),
    "wiz_vulnerabilities_read": ("wiz:vulnerabilities", (
        "list_vulnerability_findings", "get_vulnerability_finding", "list_vulnerability_findings_grouped",
        "get_vulnerability_catalog", "list_end_of_life_technologies_findings", "list_sbom")),
    "wiz_configuration_read": ("wiz:configuration", (
        "list_cloud_configurations_findings", "get_cloud_configuration_finding", "list_cloud_configuration_rules",
        "list_compliance_frameworks", "get_compliance_framework", "list_controls", "get_control",
        "list_host_configuration_findings")),
    "wiz_inventory_read": ("wiz:inventory", (
        "list_cloud_resources", "get_cloud_resource", "list_cloud_resources_grouped", "graph_search",
        "execute_graph_query", "list_projects", "get_project", "list_subscriptions", "list_cloud_accounts",
        "list_technologies", "list_network_exposure")),
    "wiz_code_read": ("wiz:code", (
        "list_code_repositories", "list_cicd_scans", "get_cicd_scan", "list_iac_findings", "list_sast_findings",
        "list_sca_library_findings", "list_ci_pipelines")),
    "wiz_runtime_read": ("wiz:runtime", (
        "list_kubernetes_clusters", "list_kubernetes_deployments", "list_cloud_events", "get_cloud_event",
        "list_sensor_cloud_events", "list_container_images", "get_container_image")),
    "wiz_cost_read": ("wiz:cost", (
        "get_cost_analysis_grouped", "list_cost_optimization_opportunities", "get_resource_cost",
        "get_kubernetes_cost")),
}
# Never in any area, whatever is granted: secret findings, the tenant's people, accounts and
# roles, the system activity log, contacts, sensitive-data findings, a resource's raw record,
# and the one tool that writes. The permission service refuses these by itself as well; they
# are named here so the gateway and the rules say so too, and so a row above cannot take one.
WIZ_NEVER_OPENED: tuple[str, ...] = (
    "list_secret_findings", "get_secret_finding", "list_secret_findings_grouped", "list_secrets_detection_rules",
    "list_users", "get_wiz_service_account", "list_wiz_portal_roles", "get_wiz_portal_role",
    "list_identities", "get_identity", "list_principals", "get_principal",
    "list_system_activity_logs", "get_tenant_contacts", "get_account_team_contacts",
    "list_data_findings", "get_data_finding", "get_data_scan_results",
    "create_penetration_test_finding", "get_graph_entity_raw_data",
)


def wiz_tool_scopes() -> dict[str, str]:
    """The scope each named Wiz tool sits behind on the `wiz-mcp` target: its area's, and
    the closed scope for a tool that is never opened, which wins over any area."""
    behind = {tool: scope for scope, tools in WIZ_AREAS.values() for tool in tools}
    return {**behind, **dict.fromkeys(WIZ_NEVER_OPENED, WIZ_CLOSED_SCOPE)}


def wiz_lane(permission: str = WIZ_ALL) -> Lane | None:
    """The lane one Wiz permission earns: the target, behind its own area's scope, or
    behind every area's for full read access. None for a name that is not Wiz's."""
    if permission == WIZ_ALL:
        scopes = tuple(sorted(scope for scope, _ in WIZ_AREAS.values()))
    elif permission in WIZ_AREAS:
        scopes = (WIZ_AREAS[permission][0],)
    else:
        return None
    return Lane(scopes=scopes, handlers=(WIZ_TARGET,), allow=(f"{WIZ_TARGET}.*",))


# vendor -> the lane to a target the room puts on the gateway, for ANY permission of that vendor.
TARGET_LANES: dict[str, Lane] = {
    # Datadog's hosted MCP server (kobo#327), each agent's calls carrying its leased key.
    "datadog": Lane(scopes=("datadog:read",), handlers=("datadog-mcp",), allow=("datadog-mcp.*",)),
    # Atlassian (2026-11-02): one shared credential on the gateway's `atlassian` target
    # (`required_scope atlassian:read`, admin_integrations.target_spec); nothing is leased.
    "atlassian": Lane(scopes=("atlassian:read",), handlers=("atlassian",), allow=("atlassian.*",)),
    # Amplitude's hosted MCP server (2026-12-02), each agent's calls carrying a token the
    # permission service leased from the room's one service account. Read-only at the vendor.
    AMPLITUDE_VENDOR: amplitude_lane(AMPLITUDE_VENDOR),
}
# (vendor, permission) -> the lane to the room's targets that one permission needs; wins
# over the vendor's entry above (kobo#365: GitHub's three levels).
TARGET_PERMISSION_LANES: dict[tuple[str, str], Lane] = {
    ("github", "github_repos_read"): Lane(scopes=("github:read",), handlers=("github-mcp",), allow=("github-mcp.*",)),
    # Review and Open pull requests open the vendor's own write target (branches, commits,
    # edits); Open pull requests also earns the `github:write` scope its creating tools need.
    ("github", "github_pulls_review"): Lane(scopes=("github:review",), handlers=("github-mcp-write",),
                                            allow=("github-mcp-write.*",)),
    ("github", "github_pulls_write"): Lane(scopes=("github:review", "github:write"), handlers=("github-mcp-write",),
                                           allow=("github-mcp-write.*",)),
    # Atlassian's one writing level (2026-11-03): the target's Jira field tools (edit, transition)
    # sit behind `atlassian:jira-write` (admin_integrations.TARGET_EXTRAS); its read permissions
    # keep the vendor lane above. The shared credential is the outer wall, so a read-only
    # connection never offers this permission (its ceiling is the read tier).
    ("atlassian", "atlassian_jira_issues_write"): Lane(scopes=("atlassian:read", "atlassian:jira-write"),
                                                       handlers=("atlassian",), allow=("atlassian.*",)),
    # Wiz: each read earns its own area's scope on the one target, full read access every area's.
    **{(WIZ_VENDOR, permission): lane for permission in (WIZ_ALL, *WIZ_AREAS)
       if (lane := wiz_lane(permission)) is not None},
}
# The permissions a room target serves tools for, where that is not every permission of its
# vendor (kobo#474): Datadog's hosted server serves a fixed default set of tools, and the
# permissions left out here have none in it. A handler's tools say their own (its card).
TARGET_TOOLED: dict[str, frozenset[str]] = {
    "datadog": frozenset({
        "datadog_apm_read", "datadog_dashboards_read", "datadog_events_read", "datadog_hosts_read",
        "datadog_incidents_read", "datadog_logs_read", "datadog_metrics_read", "datadog_monitors_read",
        "datadog_rum_read",
    }),
}
# An MCP server an admin connects by its address (2026-12-02). The permission service files every
# such connection under one vendor with the same two permissions, so the lane is the connection's
# own, named after its id: `<id>-mcp` on the gateway, `<id>:read` for the tools its server marks
# read-only, `<id>:write` for the rest (admin_integrations.mcp_server_target_spec). A held grant
# travels here as vendor `mcp:<id>` (`held_permissions`), and the parts are kept in
# `GatewayManaged` under that vendor from the connect on, so they are withdrawn like any other
# lane, also after the connection is gone.
MCP_VENDOR = "mcp"
MCP_READ = "mcp_tools_read"
MCP_WRITE = "mcp_tools_write"
MCP_PERMISSIONS = frozenset({MCP_READ, MCP_WRITE})
SERVER_PREFIX = f"{MCP_VENDOR}:"
# What the room put there before it kept a record of what it manages, and no lane earns any
# more: withdrawn on the next `follow` (the gateway's `github` handler and the broker sidecar's
# tools, kobo#365). Frozen: from #524 on the room remembers by itself (`GatewayManaged`).
RETIRED_HANDLERS: tuple[str, ...] = ("github",)
RETIRED_ALLOW: dict[str, str] = {"github.*": "github"}
# Allow entries named one by one that the room's own tools used to need and that nothing serves
# any more: the token broker's `github.<tool>` entries (github.search_prs, github.open_pr, ...)
# answer HTTP 405 now that the broker is gone, and the room's own Jira read lane (jira.get_issue,
# jira.find_issues) retired on 2026-11-04 for the Atlassian connection. `sync_allow` withdraws any
# entry under one of these prefixes that no lane earns, on the next sync. "github-mcp." does not
# match "github.".
RETIRED_PREFIXES: tuple[str, ...] = ("github.", "jira.")

# The first gateway's handlers that only sign an agent's writes at their vendor (GitHub: comments,
# reviews, new pull requests; Atlassian: new issues, comments). Where the permission service signs
# that vendor's writes (`Lanes.signed`), no permission opens the vendor's handler for an agent the
# room writes: the vendor's own tools do the same work (`admin_integrations.github_write_target_spec`,
# `admin_integrations.target_spec`).
SUPERSEDED_HANDLERS: frozenset[str] = frozenset({"github-write", "jira-write"})
# The first gateway's handlers a vendor's own server replaces: every read they make, the server
# has a tool for (Datadog's `search_datadog_monitors`, `get_datadog_metric`,
# `search_datadog_metrics` and `search_datadog_events` for the handler's `monitor_search`,
# `monitor_get`, `metric_query` and `events`, as the vendor listed them on 2026-12-21). Where the
# room serves that vendor's server through the permission service (`Lanes.carried`), no
# permission opens the handler for an agent the room writes. Nothing to do with signing.
REPLACED_HANDLERS: frozenset[str] = frozenset({"datadog"})

# A card's `labels.audience` for a handler only an agent running its team's own code may hold.
OWN_CODE = "own-code"
# A tool's `permissions` entry for "any permission of the card's vendor".
ANY_PERMISSION = "*"
# A tool's `risk`, as the platform proposal names them (agora #68): kept with the card for the
# day calls are registered operations. One thing here decides by it: a tool that changes
# something, behind a scope of its own, that names `*` (`CardTool.for_changes`).
RISKS = frozenset({"low", "write", "irreversible"})
CHANGING_RISKS = frozenset({"write", "irreversible"})

ALLOW_COMMIT = "kobo: allow the {vendor} tools"
WITHDRAW_COMMIT = "kobo: withdraw the {vendor} tools"

NOT_WIRED = "the gateway admin plane is not wired; the lane did not change"
# Added to `follow`'s sentence while the room has never read the gateway's cards: the room's own
# targets followed the permission, its handlers did not.
CARDS_UNREAD = ("; the gateway has not listed its handlers' cards (liminal 0.10.0 or later), "
                "so no handler's tools changed")
ALLOW_FAILED = "; the agent's allow list could not be updated"
UNCHANGED = "gateway lane unchanged"
REMOVED = "gateway lane removed"


class CardTool(NamedTuple):
    """One tool as its card says: the scope a grant needs to call it (its own
    `required_scope`, else the card's), the permissions that open it, its risk,
    and whether that scope is one of its own, apart from the card's."""

    name: str
    scope: str | None
    permissions: frozenset[str]
    risk: str | None
    apart: bool = False

    @property
    def for_changes(self) -> bool:
        """Whether this tool's `*` means "whichever change is approved" and not
        "any permission of the vendor": it changes something (`risk` is not
        `low`), it sits behind a scope of its own, and it names no permission.
        Which change a call may make is then decided on each call by whoever
        serves the tool, so the card cannot name one. A read permission must
        never earn that scope, so only a change approved for a scope opens it."""
        return self.apart and self.risk in CHANGING_RISKS and ANY_PERMISSION in self.permissions


class HandlerCard(NamedTuple):
    """A handler a permission can open: its name on the gateway (what a grant's
    `allowed_handlers` and the tool names use), the vendor whose permissions open
    it, whether only an agent that runs its own code may hold it, and its tools.
    `description` is what the card says the handler is, "" where it says nothing."""

    name: str
    vendor: str
    own_code: bool
    tools: tuple[CardTool, ...]
    description: str = ""

    def opened_by(self, permission: str, *, change: bool = False) -> list[CardTool]:
        """The tools `permission` opens: the ones that name it, and the ones
        that name `*`. `change` says the permission is a change approved for a
        scope and not one held whole: a tool whose `*` is for changes alone
        (`CardTool.for_changes`) opens for it and for nothing held whole."""
        return [t for t in self.tools
                if permission in t.permissions or (ANY_PERMISSION in t.permissions and (change or not t.for_changes))]


def parse_cards(raw: Any) -> tuple[HandlerCard, ...]:
    """The handlers a permission can open, from `GET /admin/cards` as the
    gateway answered. A card with no `labels.vendor` is no lane and is left
    out, as is a tool with no `permissions`. A card whose `audience` is not
    one the room knows is left out whole: guessing "anyone" could hand a
    model a credential. Never raises: one bad card costs only its own lane."""
    out: list[HandlerCard] = []
    for entry in raw if isinstance(raw, list) else []:
        name = entry.get("name") if isinstance(entry, dict) else None
        card = entry.get("card") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name or not isinstance(card, dict):
            log.warning("gateway card skipped: no name or card in %r", str(entry)[:120])
            continue
        labels = card.get("labels") if isinstance(card.get("labels"), dict) else {}
        vendor, audience = labels.get("vendor"), labels.get("audience")
        if not isinstance(vendor, str) or not vendor:
            continue
        if audience not in (None, OWN_CODE):
            log.warning("gateway card %s skipped: audience %r is not one the room knows", name, audience)
            continue
        card_scope = card.get("required_scope") if isinstance(card.get("required_scope"), str) else None
        tools: list[CardTool] = []
        for t in card.get("tools") or []:
            if not isinstance(t, dict) or not isinstance(t.get("name"), str):
                continue
            permissions = t.get("permissions")
            if not isinstance(permissions, list) or not permissions or not all(isinstance(x, str) and x for x in permissions):
                if permissions is not None:
                    log.warning("gateway card %s: tool %s has unreadable permissions %r", name, t["name"], permissions)
                continue
            own = t.get("required_scope") if isinstance(t.get("required_scope"), str) else None
            scope = own if own is not None else card_scope
            risk = t.get("risk") if isinstance(t.get("risk"), str) and t.get("risk") in RISKS else None
            tools.append(CardTool(t["name"], scope, frozenset(permissions), risk, own is not None and own != card_scope))
        if tools:
            said = card.get("description")
            out.append(HandlerCard(name, vendor, audience == OWN_CODE, tuple(tools),
                                   " ".join(said.split()) if isinstance(said, str) else ""))
    return tuple(sorted(out, key=lambda c: c.name))


def server_scopes(integration_id: str) -> tuple[str, str]:
    """The (read, write) scopes of a connected MCP server's target."""
    return f"{integration_id}:read", f"{integration_id}:write"


def server_lane(integration_id: str, permission: str) -> Lane | None:
    """The lane one of the two permissions earns on the MCP server connected
    as `integration_id`: its target, and the read scope or both."""
    if permission not in MCP_PERMISSIONS:
        return None
    read, write = server_scopes(integration_id)
    target = f"{integration_id}-mcp"
    return Lane(scopes=(read, write) if permission == MCP_WRITE else (read,), handlers=(target,), allow=(f"{target}.*",))


def server_parts(integration_id: str) -> frozenset[tuple[str, str, str]]:
    """(kind, value, vendor) for everything a connected MCP server's lanes name."""
    lane = server_lane(integration_id, MCP_WRITE)
    assert lane is not None
    return frozenset((kind, value, integration_id)
                     for kind, values in (("scope", lane.scopes), ("handler", lane.handlers), ("allow", lane.allow))
                     for value in values)


def _target_lane(vendor: str, permission: str) -> Lane | None:
    if vendor.startswith(SERVER_PREFIX):
        return server_lane(vendor[len(SERVER_PREFIX):], permission)
    if vendor.startswith(AMPLITUDE_PREFIX):
        return amplitude_lane(vendor[len(AMPLITUDE_PREFIX):])
    return TARGET_PERMISSION_LANES.get((vendor, permission)) or TARGET_LANES.get(vendor)


def _merged(parts: list[Lane]) -> Lane:
    return Lane(*(tuple(sorted({x for lane in parts for x in getattr(lane, field)})) for field in Lane._fields))


@dataclass(frozen=True)
class Lanes:
    """What each permission opens: the room's targets, plus the gateway's
    handlers as `cards` say. `known` is False when the room has never read
    the cards (a gateway older than liminal 0.10.0, or one that has not
    answered since the room first started): then only the targets are
    managed, so nothing the cards would name is ever withdrawn on a guess.
    `remembered` is every (kind, value, vendor) a card's lane has named.
    `servers` is the same for every MCP server an admin has connected by its
    address, now or before: the room wrote those lanes itself, so they are
    managed whether or not the cards were ever read. `signed` names the
    vendors whose writes the permission service signs
    (`admin_integrations.signed_vendors`) and `carried` the vendors whose own
    server the room serves through that service
    (`admin_integrations.carried_vendors`): such a vendor's handler in
    `SUPERSEDED_HANDLERS` or in `REPLACED_HANDLERS` opens for no permission
    of an agent the room writes, and is still managed. `changes` is where a
    change approved for one scope is made, for each connection whose writing
    target the permission service carries
    (`admin_integrations.change_targets`); a connection with none gives such
    a change no reach."""

    cards: tuple[HandlerCard, ...] = ()
    known: bool = False
    remembered: frozenset[tuple[str, str, str]] = frozenset()
    servers: frozenset[tuple[str, str, str]] = frozenset()
    signed: frozenset[str] = frozenset()
    carried: frozenset[str] = frozenset()
    changes: tuple[ChangeTarget, ...] = ()

    def _stood_in_for(self, card: HandlerCard) -> bool:
        """Whether the vendor's own server does this handler's work in this room."""
        return ((card.name in SUPERSEDED_HANDLERS and card.vendor in self.signed)
                or (card.name in REPLACED_HANDLERS and card.vendor in self.carried))

    def lane_for(self, vendor: str, permission: str, *, own_code: bool = False) -> Lane | None:
        """The lane one active grant earns: the room's target lane for it, and
        every handler with a tool the permission opens, with the scopes those
        tools need. `own_code` admits the handlers kept to agents that run
        their team's own code, and keeps the handlers a vendor's own server
        stands in for (`_stood_in_for`), which only an agent the room writes
        gives up. None for a permission that opens nothing."""
        parts = [lane] if (lane := _target_lane(vendor, permission)) is not None else []
        parts += self._card_lanes(vendor, permission, own_code)
        return _merged(parts) if parts else None

    def _card_lanes(self, vendor: str, permission: str, own_code: bool, *, change: bool = False) -> list[Lane]:
        """The handlers with a tool `permission` opens, each as a lane. `change`:
        the permission is a change approved for a scope (`HandlerCard.opened_by`)."""
        parts: list[Lane] = []
        for card in self.cards:
            if card.vendor != vendor or (card.own_code and not own_code) or (not own_code and self._stood_in_for(card)):
                continue
            if opened := card.opened_by(permission, change=change):
                parts.append(Lane(scopes=tuple(sorted({t.scope for t in opened if t.scope})), handlers=(card.name,),
                                  allow=() if card.own_code else (f"{card.name}.*",)))
        return parts

    def change_target(self, connection: str) -> ChangeTarget | None:
        """Where a change on `connection` is made, or None: the connection has
        no writing target the permission service carries in this room, or the
        target is not one the room manages and could never be withdrawn."""
        target = next((t for t in self.changes if t.connection == connection), None)
        if target is None or target.target not in self.managed_handlers or target.scope not in self.managed_scopes:
            return None
        return target

    def closed_tools(self, connection: str, tools: Iterable[str]) -> list[str]:
        """The tools among `tools` that stay closed to every agent on the
        connection's change target: each sits behind a scope no permission
        earns, so no grant ever carries it. [] for a connection with no such
        target, where nothing of a change is reached at all."""
        target = self.change_target(connection)
        if target is None:
            return []
        return [tool for tool in dict.fromkeys(tools) if tool != EVERY_TOOL and target.behind(tool) not in self.managed_scopes]

    def change_lane(self, change: Change, *, own_code: bool = False) -> Lane | None:
        """The lane one change approved for a scope earns. What the handler
        cards say of its name, as for any permission, and never the room's
        own target tables: those are for a permission held whole. That
        includes a tool that changes things behind a scope of its own and
        names no permission (Google Cloud's and Azure's `change`, behind
        `gcp:write` and `azure:write`), which a change opens and no
        permission held whole does (`CardTool.for_changes`). And, for a
        change held on a carried MCP server, the reach to the tools its scope
        opens: the connection's change target, its `required_scope`, and the
        scope each opened tool sits behind when a permission earns it. A tool
        behind any other scope stays closed, and a change with no tool left
        open earns no reach. None for a change that opens nothing here."""
        parts = self._card_lanes(change.vendor, change.permission, own_code, change=True)
        target = self.change_target(change.connection) if change.tools else None
        if target is not None:
            wanted: set[str | None] = set()
            for tool in change.tools:
                if tool == EVERY_TOOL:
                    wanted.update({target.scope, *(scope for _, scope in target.tool_scopes)})
                else:
                    wanted.add(target.behind(tool))
            opened = {scope for scope in wanted if scope in self.managed_scopes}
            if opened:
                pattern = f"{target.target}.*"
                parts.append(Lane(scopes=tuple(sorted({*opened, str(target.scope)})), handlers=(target.target,),
                                  allow=(pattern,) if pattern in self.managed_allow else ()))
        return _merged(parts) if parts else None

    def opens_tool(self, vendor: str, permission: str) -> bool:
        """Whether holding this permission puts any tool in front of an agent
        the room builds (kobo#474), so the picker greys a row that opens
        nothing instead of offering a grant that does nothing. A room target
        serves every permission of its vendor unless `TARGET_TOOLED` says
        otherwise; a handler serves the ones its tools name. Before the room
        has read any cards no handler opens, so nothing a handler would serve
        is offered; a grant made anyway opens once the cards are read."""
        if vendor == MCP_VENDOR:
            return permission in MCP_PERMISSIONS  # each connection's own target serves both
        tooled = TARGET_TOOLED.get(vendor)
        if _target_lane(vendor, permission) is not None and (tooled is None or permission in tooled):
            return True
        return any(card.vendor == vendor and not card.own_code and not self._stood_in_for(card)
                   and card.opened_by(permission) for card in self.cards)

    def parts(self) -> frozenset[tuple[str, str, str]]:
        """(kind, value, vendor) for every scope, handler and allow pattern
        the cards' lanes name now: what `remember` keeps."""
        out: set[tuple[str, str, str]] = set()
        for card in self.cards:
            out.add(("handler", card.name, card.vendor))
            out.update(("scope", t.scope, card.vendor) for t in card.tools if t.scope)
            if not card.own_code:
                out.add(("allow", f"{card.name}.*", card.vendor))
        return frozenset(out)

    @cached_property
    def _managed(self) -> frozenset[tuple[str, str, str]]:
        targets = [*TARGET_LANES.items(), *((v, lane) for (v, _), lane in TARGET_PERMISSION_LANES.items()),
                   *((i, amplitude_lane(i)) for i in map(amplitude_region_id, AMPLITUDE_REGIONS))]
        out = {(kind, value, vendor) for vendor, lane in targets
               for kind, values in (("scope", lane.scopes), ("handler", lane.handlers), ("allow", lane.allow))
               for value in values}
        out.update(("handler", h, "") for h in RETIRED_HANDLERS)
        out.update(("allow", p, v) for p, v in RETIRED_ALLOW.items())
        out.update(self.servers)
        if self.known:
            out.update(self.parts() | self.remembered)
        return frozenset(out)

    @cached_property
    def managed_scopes(self) -> frozenset[str]:
        return frozenset(value for kind, value, _ in self._managed if kind == "scope")

    @cached_property
    def managed_handlers(self) -> frozenset[str]:
        return frozenset(value for kind, value, _ in self._managed if kind == "handler")

    @cached_property
    def allow_vendor(self) -> dict[str, str]:
        """allow pattern -> the vendor it belongs to, for the commit message."""
        return {value: vendor for kind, value, vendor in sorted(self._managed) if kind == "allow"}

    @property
    def managed_allow(self) -> frozenset[str]:
        return frozenset(self.allow_vendor)


def tool_rules(target: dict[str, Any], vendor: str, permissions: Iterable[str], lanes: Lanes) -> dict[str, Any]:
    """The rules the permission service decides a tool call by, for a
    connection every agent signs in to with one credential. They are read off
    the two things the gateway decides by: the connection's target (a tool
    named in `tool_scopes` sits behind that scope, every other tool behind
    `required_scope`) and the lanes (the scopes a permission earns). Nothing
    is said twice, so the service's answer and the gateway's are one answer.

    `vendor` is the name a grant on the connection is held under
    (`connection_vendor`) and `permissions` every permission the service
    offers there to be held whole. A change that is asked for with a scope
    is left out by the caller (`bab.whole_permissions`): the service opens a
    tool to one by its scope, never by a rule, and a rule that named it
    would read as if holding it opened the tool whole. `default` lists the
    permissions that earn `required_scope`:
    any one of them opens a tool the target does not name, one the server
    adds later included. `tools` lists, for each named tool, the permissions
    that earn its scope; a scope no permission earns leaves an empty list,
    which opens the tool to nobody. A permission counts when it earns the
    scope for any agent, one that runs its team's own code included: the
    rules name permissions, not kinds of agent."""
    earned: dict[str, list[str]] = {}
    for permission in sorted(set(permissions)):
        lane = lanes.lane_for(vendor, permission, own_code=True)
        for scope in lane.scopes if lane is not None else ():
            earned.setdefault(scope, []).append(permission)
    behind: dict[str, str] = target.get("tool_scopes") or {}
    return {"default": list(earned.get(str(target.get("required_scope")), [])),
            "tools": {tool: list(earned.get(scope, [])) for tool, scope in sorted(behind.items())}}


# How long one ask for the cards serves a process before the next, answered or not. The heal
# pass always asks (`current(..., refresh=True)`) and is the one that keeps the answer.
CARDS_FRESH_S = 60.0
# How long a handler that leaves the cards keeps its lane. A gateway that restarts with a handler
# that failed to load (discovery skips it and says so only in its log) or a deploy rolled back
# within the hour costs no agent two commits and two restarts. Keeping a lane to a handler the
# gateway no longer serves opens nothing: there is nothing there to call.
VANISHED_GRACE_S = 3600.0


class _Read(NamedTuple):
    asked: float  # monotonic time of this process's last ask
    raw: list | None  # its last answer, with any handler that left the answer less than the grace ago
    read_at: datetime | None  # when that answer came
    missing: dict[str, float]  # handler -> monotonic time it was first missing from an answer


# admin client -> this process's last ask; one thread asks at a time, the others use the last answer.
_READS: weakref.WeakKeyDictionary[Any, _Read] = weakref.WeakKeyDictionary()
_ASKING = threading.Lock()


def _read_cards(admin) -> list | None:
    """The gateway's cards now, or None when it cannot answer (an older
    gateway, or one restarting): never an empty list for "unknown"."""
    cards = getattr(admin, "cards", None)
    if cards is None:  # an admin client from before liminal 0.10.0
        return None
    try:
        return cards()
    except ClientError as exc:
        log.warning("the gateway's handler cards could not be read; keeping the last ones read: %s", exc)
        return None


def _kept_cards(session: Session) -> list | None:
    row = session.get(GatewayCards, 1)
    return row.cards if row is not None else None


def _with_vanished(answer: list, before: list | None, missing: dict[str, float], now: float) -> tuple[list, dict[str, float]]:
    """The answer, plus each handler the cards before it had and it lacks,
    for `VANISHED_GRACE_S` from when it was first missing."""
    named = {c.get("name") for c in answer if isinstance(c, dict)}
    kept, still = list(answer), {}
    for card in before or []:
        name = card.get("name") if isinstance(card, dict) else None
        if isinstance(name, str) and name not in named and now - missing.get(name, now) < VANISHED_GRACE_S:
            kept.append(card)
            still[name] = missing.get(name, now)
    for name in still:
        if name not in missing:
            log.warning("the gateway's %s handler left its cards; its lane is kept for %d minutes", name, VANISHED_GRACE_S // 60)
    return kept, still


def _ask(admin, last: _Read | None, session: Session | None) -> _Read:
    got = _read_cards(admin)
    now = time.monotonic()
    if got is None:
        return _Read(now, last.raw if last else None, last.read_at if last else None, last.missing if last else {})
    before = last.raw if last is not None else (_kept_cards(session) if session is not None else None)
    raw, missing = _with_vanished(got, before, last.missing if last else {}, now)
    return _Read(now, raw, datetime.now(UTC).replace(tzinfo=None), missing)


def current(session: Session | None, clients, *, refresh: bool = False) -> Lanes:
    """The lanes as of now. The cards come from the gateway, asked at most
    once every `CARDS_FRESH_S` per process, answered or not (`refresh` asks
    now); when it cannot answer, the last cards it gave are kept, this
    process's or, after a restart, the database's."""
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    raw: list | None = None
    if admin is not None:
        last = _READS.get(admin)
        due = refresh or last is None or time.monotonic() - last.asked >= CARDS_FRESH_S
        if due and _ASKING.acquire(blocking=refresh or last is None):
            try:
                last = _READS[admin] = _ask(admin, _READS.get(admin), session)
            finally:
                _ASKING.release()
        raw = last.raw if last is not None else None
    if raw is None and session is not None:
        raw = _kept_cards(session)
    kept = [(r.kind, r.value, r.vendor) for r in session.query(GatewayManaged).all()] if session is not None else []
    remembered = frozenset(part for part in kept if not part[2].startswith(SERVER_PREFIX))
    servers = frozenset((kind, value, vendor[len(SERVER_PREFIX):]) for kind, value, vendor in kept
                        if vendor.startswith(SERVER_PREFIX))
    signed, carried, changes = _vendors_served(session)
    return Lanes(cards=parse_cards(raw) if raw is not None else (), known=raw is not None, remembered=remembered,
                 servers=servers, signed=signed, carried=carried, changes=changes)


def _vendors_served(session: Session | None) -> tuple[frozenset[str], frozenset[str], tuple[ChangeTarget, ...]]:
    """The vendors whose writes the permission service signs in this room now,
    the ones whose own server the room serves through it, and where a change
    approved for a scope is made on each connection it carries. Imported
    here, not at module top, to keep this module import-light."""
    if session is None:
        return frozenset(), frozenset(), ()
    from .admin_integrations import carried_vendors, change_targets, signed_vendors

    return signed_vendors(session), carried_vendors(session), change_targets(session)


def remember(session: Session, clients, lanes: Lanes) -> None:
    """Keep this process's last answer from the gateway, when it first came
    in that shape, and every part its lanes name, on the caller's session
    (the caller commits). The heal pass calls it after asking afresh."""
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    last = _READS.get(admin) if admin is not None else None
    if last is None or last.raw is None or last.read_at is None or not lanes.known:
        return
    row = session.get(GatewayCards, 1)
    if row is None:
        session.add(GatewayCards(id=1, cards=last.raw, read_at=last.read_at))
    elif row.cards != last.raw:
        row.cards, row.read_at = last.raw, last.read_at
    for kind, value, vendor in sorted(lanes.parts() - lanes.remembered):
        if session.get(GatewayManaged, (kind, value)) is None:
            session.add(GatewayManaged(kind=kind, value=value, vendor=vendor, first_seen=last.read_at))


def remember_server(session: Session, integration_id: str) -> None:
    """Keep the lane parts of an MCP server an admin just connected, on the
    caller's session (the caller commits). From here on the room manages them:
    an agent that stops earning one loses it, also once the server is gone."""
    now = datetime.now(UTC).replace(tzinfo=None)
    for kind, value, _ in sorted(server_parts(integration_id)):
        if session.get(GatewayManaged, (kind, value)) is None:
            session.add(GatewayManaged(kind=kind, value=value, vendor=f"{SERVER_PREFIX}{integration_id}"[:64], first_seen=now))


def withdraw_lane(clients, lane: Lane) -> list[str]:
    """Take one lane's scopes and handlers off every gateway grant the room
    issued, and name the agents that carried any. For a connection that is
    being removed: the permission service has ended its grants, and nothing
    else walks the agents that held only this one (`heal` leaves an agent
    holding nothing alone), so a server connected later under the same name
    would inherit them. A grant that allows every handler keeps doing so; a
    grant left with nothing is revoked. Raises `ClientError`."""
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    if admin is None:
        return []
    touched: list[str] = []
    for grant in admin.list_grants():
        if grant.issuer != ISSUER:
            continue
        scopes = set(grant.scopes) - set(lane.scopes)
        handlers = None if grant.allowed_handlers is None else set(grant.allowed_handlers) - set(lane.handlers)
        if scopes == set(grant.scopes) and (handlers is None or handlers == set(grant.allowed_handlers)):
            continue
        if not scopes and handlers is not None and not handlers:
            admin.revoke(ISSUER, grant.persona)
        else:
            admin.grant(GatewayGrant(issuer=ISSUER, persona=grant.persona, scopes=tuple(sorted(scopes)),
                                     allowed_handlers=None if handlers is None else tuple(sorted(handlers))))
        touched.append(grant.persona)
    return sorted(touched)


def runs_own_code(session: Session, agent_name: str) -> bool:
    """Whether this agent is a team's own code on the team's own runtime, so
    the handlers kept to such agents (`OWN_CODE`) open for it. Compared, never
    truth-tested: any other kind, and an agent the room does not know, gets
    what a built one gets."""
    agent = session.query(Agent).filter_by(name=agent_name).one_or_none()
    return agent is not None and agent.kind == KIND_CONNECTED


def connection_vendor(vendor: str | None, integration_id: str | None) -> str | None:
    """The vendor a grant on this connection is held under: the connection's own
    name where each connection has a lane of its own, else its vendor."""
    if vendor == MCP_VENDOR:
        return f"{SERVER_PREFIX}{integration_id}"
    if vendor == AMPLITUDE_VENDOR and integration_id != AMPLITUDE_VENDOR:
        return f"{AMPLITUDE_PREFIX}{integration_id}"
    return vendor


# The covers each permission service last gave, by vendor: what a level stands for when
# the catalogue cannot be read for a moment. Without it one failed read would look like a
# level that covers nothing, and the heal pass would withdraw the tools of an agent that
# holds only that level. Memory only; a room that has never read a vendor's catalogue
# treats its levels as covering nothing, which is what it did before it knew of levels.
_COVERS_KEPT: weakref.WeakKeyDictionary[Any, dict[str, dict[str, tuple[str, ...]]]] = weakref.WeakKeyDictionary()


class Covered:
    """What each level stands for. The permission service's catalogue may mark a
    permission as a level and name the read permissions it `covers` (the field the
    Access tab's picker reads); holding the level counts as holding those, so the
    lanes, the handler cards and the allow list all see the covered names.

    One of these reads a vendor's catalogue at most once, and only for a vendor
    some agent holds a grant on: the heal pass makes one for the whole pass, not
    one per agent. A catalogue with no `covers` yields nothing, and so does one
    that cannot be read and never was (`_COVERS_KEPT` otherwise)."""

    def __init__(self, bab, actor: str):
        self._bab, self._actor = bab, actor
        self._by_vendor: dict[str, dict[str, tuple[str, ...]]] = {}

    def _levels(self, vendor: str) -> dict[str, tuple[str, ...]]:
        if vendor not in self._by_vendor:
            try:
                kept = _COVERS_KEPT.setdefault(self._bab, {})
            except TypeError:  # a client that cannot be weakly referenced keeps nothing
                kept = {}
            try:
                tree = self._bab.catalogue(vendor, self._actor)
                kept[vendor] = {str(p["name"]): tuple(str(c) for c in p["covers"])
                                for g in tree.get("groups", []) for p in g.get("permissions", [])
                                if p.get("name") and p.get("covers")}
            except ClientError as exc:
                log.info("the %s catalogue could not be read for what its levels cover: %s", vendor, exc)
            self._by_vendor[vendor] = kept.get(vendor, {})
        return self._by_vendor[vendor]

    def by(self, vendor: str | None, permission: str) -> tuple[str, ...]:
        """Every permission a holder of `permission` at `vendor` also holds, in the
        catalogue's order, the permission itself left out. () for an ordinary one."""
        if not vendor:
            return ()
        levels = self._levels(vendor)
        out: list[str] = []
        seen, todo = {permission}, [permission]
        while todo:
            for name in levels.get(todo.pop(0), ()):
                if name not in seen:
                    seen.add(name)
                    out.append(name)
                    todo.append(name)
        return tuple(out)


Held = tuple[str, str] | Change
"""One thing an agent holds, as the lanes read it: `(vendor, permission)` for a
permission held whole, a `Change` for one approved for a scope."""


def opened_tools(grant: dict) -> tuple[str, ...]:
    """The tools of a carried MCP server a scoped grant opens, as the permission
    service lists them under `opens` (`{tool, arguments, line}` each), each once.
    Empty for a grant held any other way: its `opens` names no tool."""
    opens = grant.get("opens")
    return tuple(dict.fromkeys(str(o["tool"]) for o in opens if isinstance(o, dict) and isinstance(o.get("tool"), str)
                               and o["tool"])) if isinstance(opens, list) else ()


def holdings(bab, agent_name: str, actor: str, *, covered: Covered | None = None) -> tuple[list[Held], bool]:
    """What the agent holds now (`held_permissions`), and whether the permission
    service has any grant of its on record, in force or run out. The second is
    how the heal pass tells an agent whose every grant ran out, which gives up
    what those grants earned, from one that never held any, which it leaves
    alone: a grant that ran out stays listed (`state` `expired`), one that was
    never made is not there."""
    rows = {i.get("integration"): i for i in bab.integrations(actor)}
    covered = covered if covered is not None else Covered(bab, actor)
    held: list[Held] = []
    on_record = False
    for g in bab.grants(agent_name, actor):
        row = rows.get(g.get("integration"))
        vendor = connection_vendor(row.get("vendor"), row.get("integration")) if row is not None else None
        if not vendor:
            continue
        on_record = True
        if g.get("state", "active") != "active":
            continue
        permission = str(g.get("permission") or "")
        if g.get("kind") == SCOPED_KIND:
            change = Change(str(vendor), permission, str(row.get("parent") or row.get("integration")), opened_tools(g))
            if change not in held:
                held.append(change)
            continue
        for name in (permission, *covered.by(row.get("vendor"), permission)):
            if (str(vendor), name) not in held:
                held.append((str(vendor), name))
    return held, on_record


def held_permissions(bab, agent_name: str, actor: str, *, covered: Covered | None = None) -> list[Held]:
    """(vendor, permission) for every active grant the agent holds, and for every
    permission a held level covers (`Covered`): an agent holding only a vendor's
    `all` level earns what one holding each covered permission earns. A grant on
    an integration the permission service no longer lists counts for nothing.
    A grant on an MCP server connected by its address names that connection
    (`mcp:<id>`): each has a lane of its own. So does a grant on the Amplitude
    connection of a second region (`amplitude:<id>`). A grant made for a scope
    is a `Change`, with the connection it is on and the tools it opens there:
    it is never read as a permission held whole. `covered` is the caller's
    when it asks for many agents in one pass; without one the vendors this agent
    holds something on are read for this call."""
    return holdings(bab, agent_name, actor, covered=covered)[0]


def lanes_of(held: list[Held], lanes: Lanes, *, own_code: bool = False) -> list[Lane]:
    """The lanes those permissions and changes earn, each once."""
    out: list[Lane] = []
    for entry in held:
        if isinstance(entry, Change):
            lane = lanes.change_lane(entry, own_code=own_code)
        else:
            lane = lanes.lane_for(*entry, own_code=own_code)
        if lane is not None and lane not in out:
            out.append(lane)
    return out


def held_lanes(bab, agent_name: str, actor: str, *, lanes: Lanes, own_code: bool = False,
               covered: Covered | None = None) -> list[Lane]:
    """The lanes of every (vendor, permission) the agent holds an active grant
    on, a held level's covered permissions included (`held_permissions`).
    `own_code` adds the handlers kept to agents that run their own code."""
    return lanes_of(held_permissions(bab, agent_name, actor, covered=covered), lanes, own_code=own_code)


def desired_allow(lanes: list[Lane]) -> set[str]:
    """The bundle allow patterns the agent's lanes earn."""
    return {p for lane in lanes for p in lane.allow}


def _vendors_of(patterns: set[str], lanes: Lanes) -> str:
    return ", ".join(sorted({lanes.allow_vendor.get(p, p.split(".", 1)[0]) for p in patterns}))


def sync_allow(session: Session, clients, *, agent_name: str, patterns: set[str], lanes: Lanes) -> str:
    """Make the agent's own bundle admit exactly the managed patterns in
    `patterns` (one commit, one restart): the ones it lacks are added, the
    managed ones it carries and no longer earns are withdrawn; entries the
    room never put there stay. The same commit carries the service lines of
    an agent whose tools are opened on demand (`tools_on_demand.Rider`),
    read off the list as this leaves it. Returns a clause for the sentence:
    "" when nothing had to change or the agent is not the room's own, else
    what was pushed or why it could not be."""
    agent = session.query(Agent).filter_by(name=agent_name).one_or_none()
    github = getattr(clients, "github", None) if clients is not None else None
    if agent is None or not owns_repo(agent) or not agent.repo_full_name or github is None:
        return ""
    if agent.status != AgentStatus.READY:
        return ""
    wanted = sorted(patterns & lanes.managed_allow)
    withdraw = sorted(lanes.managed_allow - patterns)
    repo = agent.repo_full_name
    # The services the list reaches are named in the same commit, so an agent
    # whose tools are opened on demand restarts once for both. Imported here,
    # not at module top, to keep this module import-light.
    from . import tools_on_demand

    services = tools_on_demand.rider(session, clients, agent, lanes=lanes)
    try:
        with repo_write_lock(repo), tempfile.TemporaryDirectory(prefix="kobo-allow-") as tmp:
            workdir = Path(tmp) / "repo"
            github.clone(repo, workdir)
            before = _allow_entries(workdir / "bundle")
            withdraw = sorted(set(withdraw) | {p for p in before if p.startswith(RETIRED_PREFIXES) and p not in patterns})
            if not update_agent_yaml_allow(workdir / "bundle", entries=wanted, remove=withdraw):
                return ""
            if services is not None:
                services(workdir / "bundle")
            added = [p for p in wanted if p not in before]
            gone = [p for p in withdraw if p in before]
            delivery.push(github, workdir, _commit_message(added, gone, lanes))
    except (ClientError, OSError) as exc:
        log.warning("allow list for %s could not be updated: %s", agent_name, exc)
        return f"{ALLOW_FAILED}: {exc}"
    if services is not None:
        # On the caller's session, for the caller to commit. One that does not
        # costs the nightly pass a clone and no restart (`tools_on_demand.sync`).
        services.keep(agent)
    said = []
    if added:
        said.append(f"now allows {', '.join(added)}")
    if gone:
        said.append(f"no longer allows {', '.join(gone)}")
    return f"; the agent {' and '.join(said)} (it restarts once)"


def _commit_message(added: list[str], gone: list[str], lanes: Lanes) -> str:
    """One commit for both halves: "kobo: allow the github tools",
    "kobo: withdraw the github tools", or both joined when a level change
    opens one target and closes another."""
    parts = []
    if added:
        parts.append(ALLOW_COMMIT.format(vendor=_vendors_of(set(added), lanes)))
    if gone:
        parts.append(WITHDRAW_COMMIT.format(vendor=_vendors_of(set(gone), lanes)) if not added
                     else f"withdraw the {_vendors_of(set(gone), lanes)} tools")
    return "; ".join(parts)


def _allow_entries(bundle_dir: Path) -> list[str]:
    """The bundle's allow list as it stands, [] when it cannot be read (the
    editor raises its own `ClientError` for the sentence)."""
    try:
        data = yaml.safe_load((bundle_dir / "agent.yaml").read_text())
        return [str(p) for p in ((data or {}).get("tools") or {}).get("allow") or []]
    except (OSError, yaml.YAMLError, AttributeError):
        return []


def _owed_grant(existing: GatewayGrant | None, held: list[Lane], lanes: Lanes):
    """(old scopes, old handlers, new scopes, new handlers) for one agent:
    the managed part recomputed from the lanes it holds, everything else
    kept. A grant that allows every handler (None) is never narrowed."""
    scopes = {s for lane in held for s in lane.scopes}
    handlers = {h for lane in held for h in lane.handlers}
    old_scopes = set(existing.scopes) if existing is not None else set()
    new_scopes = (old_scopes - lanes.managed_scopes) | scopes
    old_handlers: set[str] | None
    new_handlers: set[str] | None
    if existing is not None and existing.allowed_handlers is None:
        old_handlers = new_handlers = None
    else:
        old_handlers = set(existing.allowed_handlers) if existing is not None else set()
        new_handlers = (old_handlers - lanes.managed_handlers) | handlers
    return old_scopes, old_handlers, new_scopes, new_handlers


def follow(session: Session, clients, bab, *, agent_name: str, actor: str) -> str:
    """Bring the agent's gateway grant in step with its permissions, and its
    bundle's allow list with the lanes it holds, and say what happened in
    one sentence. Scopes and handlers the room does not manage stay; a grant
    that allows every handler (None) is never narrowed; allow entries the
    room manages are added and withdrawn as the lanes say, others stay."""
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    if admin is None:
        return NOT_WIRED
    try:
        lanes = current(session, clients)
        held = held_lanes(bab, agent_name, actor, lanes=lanes, own_code=runs_own_code(session, agent_name))
        allowed = sync_allow(session, clients, agent_name=agent_name, patterns=desired_allow(held), lanes=lanes)
        if not lanes.known:
            allowed += CARDS_UNREAD
        existing = next((g for g in admin.list_grants() if g.issuer == ISSUER and g.persona == agent_name), None)
        old_scopes, old_handlers, new_scopes, new_handlers = _owed_grant(existing, held, lanes)
        if new_scopes == old_scopes and new_handlers == old_handlers:
            return UNCHANGED + allowed
        if not new_scopes and new_handlers is not None and not new_handlers:
            admin.revoke(ISSUER, agent_name)
            return REMOVED + allowed
        admin.grant(GatewayGrant(
            issuer=ISSUER, persona=agent_name, scopes=tuple(sorted(new_scopes)),
            allowed_handlers=None if new_handlers is None else tuple(sorted(new_handlers)),
        ))
        shown_handlers = "every handler" if new_handlers is None else (", ".join(sorted(new_handlers)) or "none")
        return f"gateway lane set: scopes {', '.join(sorted(new_scopes)) or 'none'}; handlers {shown_handlers}{allowed}"
    except ClientError as exc:
        log.warning("gateway lane for %s did not follow its permissions: %s", agent_name, exc)
        return f"the gateway admin plane refused: {exc}"


# How often the room checks the gateway still holds what it granted. Something
# other than the room can rewrite a grant: the gateway's own boot seed
# (grants.toml) re-applies a file stanza over the live row on every restart,
# which took ledger's GitHub lane away for a day (2026-11-04).
HEAL_INTERVAL_S = 300.0


def heal(clients, bab, agent_names: list[str], actor: str, *, lanes: Lanes,
         own_code: frozenset[str] = frozenset(), covered: Covered | None = None) -> list[str]:
    """Set each agent's gateway grant back to what its permissions owe when
    something else has changed it, or the lanes have, and name the agents it
    set back. Only the gateway grant: the bundle allow list lives in the
    agent's repository, which nothing but the room writes, so the caller
    brings it in step for the agents named here and no others. An agent
    holding no permission is left alone, so an agent whose grant lives only
    in the gateway's own file keeps it; one whose permissions open nothing
    any more (its handler left the cards) is set back like any other.
    `own_code` names the agents that run their team's own code, which the
    same permissions open a little more for (`OWN_CODE`). What a level covers
    is read once per vendor for the whole pass (`covered`, the caller's when it
    goes on to use it), never once per agent. An agent whose every grant ran
    out is not one holding no permission: the service still lists what it
    held, and the pass takes back what those grants earned (`holdings`), so
    the reach of a change that ended goes with it. Best effort: one agent's
    failure never stops the rest."""
    admin = getattr(clients, "liminal_admin", None) if clients is not None else None
    if admin is None or bab is None:
        return []
    covered = covered if covered is not None else Covered(bab, actor)
    try:
        live = {g.persona: g for g in admin.list_grants() if g.issuer == ISSUER}
    except ClientError as exc:
        log.warning("gateway grants could not be read for the heal pass: %s", exc)
        return []
    healed: list[str] = []
    for name in agent_names:
        try:
            held, on_record = holdings(bab, name, actor, covered=covered)
            if not on_record:
                continue
            existing = live.get(name)
            old_scopes, old_handlers, new_scopes, new_handlers = _owed_grant(
                existing, lanes_of(held, lanes, own_code=name in own_code), lanes)
            if new_scopes == old_scopes and new_handlers == old_handlers:
                continue
            if not new_scopes and new_handlers is not None and not new_handlers:
                admin.revoke(ISSUER, name)  # everything it held ran out, and the room put all of it there
            else:
                admin.grant(GatewayGrant(
                    issuer=ISSUER, persona=name, scopes=tuple(sorted(new_scopes)),
                    allowed_handlers=None if new_handlers is None else tuple(sorted(new_handlers)),
                ))
        except ClientError as exc:
            log.warning("gateway grant for %s could not be checked or set back: %s", name, exc)
            continue
        log.warning(
            "gateway grant for %s had drifted from its permissions (scopes %s, handlers %s); set back to scopes %s, handlers %s",
            name, sorted(old_scopes), "all" if old_handlers is None else sorted(old_handlers),
            sorted(new_scopes), "all" if new_handlers is None else sorted(new_handlers),
        )
        healed.append(name)
    return healed


def _heal_ready_agents(app) -> list[str]:
    # The same pass fills in a live target the gateway lacks for an applied
    # connection (2026-11-06: `github-mcp-write` was never put, since connect
    # is otherwise the only writer). Imported here, not at module top, to
    # keep this module import-light.
    from .admin_integrations import reconcile_targets
    from .bab import ROOM_ACTOR

    clients = app.state.clients
    bab = getattr(clients, "bab", None)
    with app.state.session_factory() as session:
        ready = session.query(Agent).filter(Agent.status == AgentStatus.READY).all()
        names = [a.name for a in ready]
        own_code = frozenset(a.name for a in ready if a.kind == KIND_CONNECTED)
        reconcile_targets(session, clients)
        # The pass reads the cards afresh and is the one that keeps the read: a later
        # request, or a room restarted while the gateway cannot answer, works from it.
        lanes = current(session, clients, refresh=True)
    with app.state.session_factory() as session:
        try:
            remember(session, clients, lanes)
            session.commit()
        except SQLAlchemyError as exc:  # another replica kept the same read a moment before
            session.rollback()
            log.info("the gateway cards were not kept this pass: %s", exc)
    # One read of each vendor's catalogue for the pass: what its levels cover.
    covered = Covered(bab, ROOM_ACTOR)
    healed = heal(clients, bab, names, ROOM_ACTOR, lanes=lanes, own_code=own_code, covered=covered)
    # A grant that was short is also how a lane new to the cards shows up on an agent
    # that already held its vendor (AWS, 2026-11-13): the bundle has to admit the lane's
    # tools too, or the agent holds a permission it has no tool for. An agent whose
    # repository could not be written is kept and tried again on the next pass.
    owed: set[str] = (getattr(app.state, "allow_owed", None) or set()) & set(names) | set(healed)
    for name in sorted(owed):
        try:
            held, on_record = holdings(bab, name, ROOM_ACTOR, covered=covered)
            if not on_record:
                owed.discard(name)  # as `heal`: an agent that never held anything is left alone
                continue
            with app.state.session_factory() as session:
                said = sync_allow(session, clients, agent_name=name, patterns=desired_allow(lanes_of(held, lanes)),
                                  lanes=lanes)
                session.commit()  # what the same commit wrote for tools on demand, kept on the agent's row
        except ClientError as exc:
            log.warning("allow list for %s could not be brought in step: %s", name, exc)
            continue
        if not said.startswith(ALLOW_FAILED):
            owed.discard(name)
            if said:
                log.info("allow list for %s brought in step with its permissions%s", name, said)
    app.state.allow_owed = owed
    return healed


def _adopt_gateway(app) -> None:
    from .learnings import _adopt_gateway as adopt

    with app.state.session_factory() as session:
        adopt(session, app.state.config, app.state.clients)


# How soon after the worker starts the moved-listings pass first runs, and how
# many times it comes back at that pace while a listing still waits for its
# agent to answer at the new address (agents start a minute or two after the
# room does). After that the beat carries on.
FIRST_LISTINGS_PASS_S = 30.0
LISTINGS_CATCH_UP_PASSES = 10


async def heal_loop(app, *, interval_s: float = HEAL_INTERVAL_S) -> None:
    """`heal` over every ready agent, every `interval_s` for the life of the
    process. Sleeps first: the gateway was in step at boot a minute ago as
    often as not, and a restart of either side is caught one interval later."""
    import asyncio

    async def listings_follow_addresses() -> int:
        # An agent whose address changed is listed where it now answers
        # (`kobo_api.directory.keep_reachable`). Its own try, like the rest.
        try:
            from . import directory

            return int(await asyncio.to_thread(directory.keep_reachable, app) or 0)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("moved listings pass failed")
            return 0

    # Not left for the first beat: after an upgrade that moves every agent,
    # nobody can chat to one until its listing has followed it. An agent
    # still starting is come back for at the same pace, not five minutes on.
    for _ in range(LISTINGS_CATCH_UP_PASSES):
        await asyncio.sleep(min(interval_s, FIRST_LISTINGS_PASS_S))
        if not await listings_follow_addresses():
            break
    while True:
        await asyncio.sleep(interval_s)
        await listings_follow_addresses()
        try:
            await asyncio.to_thread(_heal_ready_agents, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("gateway grant heal pass failed")
        # An agent waiting for its gateway token is moved onto the room's
        # gateway on the beat after its pod holds it, not the next night
        # (`kobo_api.gateway_block`). A room that names no such gateway, or
        # has moved everyone, reads one setting here and nothing else.
        try:
            await asyncio.to_thread(_adopt_gateway, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("gateway move pass failed")
        # The same beat keeps agents that run their team's own code wired
        # (`kobo_api.connected_wiring`). Its own try: a repository the room
        # cannot read must not cost the grants their heal, or the reverse.
        try:
            from . import connected_wiring

            await asyncio.to_thread(connected_wiring.keep, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("connected wiring pass failed")
        # And lists the ones whose code has started answering the
        # switchboard (`kobo_api.directory.keep_connected`), so Chat and
        # other agents can ask them.
        try:
            from . import directory

            await asyncio.to_thread(directory.keep_connected, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("connected directory pass failed")


def tally(sentence: str) -> str:
    """Which bucket a `follow` sentence falls in: `set`, `unchanged` or `failed`."""
    if sentence.startswith(("gateway lane set", REMOVED)):
        return "set"
    if "could not be updated" in sentence:
        return "failed"
    if sentence == NOT_WIRED or sentence.startswith(UNCHANGED):
        return "unchanged"
    return "failed"


__all__ = [
    "AMPLITUDE_REGIONS",
    "AMPLITUDE_VENDOR",
    "ANY_PERMISSION",
    "CARDS_UNREAD",
    "EVERY_TOOL",
    "HEAL_INTERVAL_S",
    "MCP_PERMISSIONS",
    "MCP_READ",
    "MCP_VENDOR",
    "MCP_WRITE",
    "OWN_CODE",
    "REPLACED_HANDLERS",
    "RETIRED_HANDLERS",
    "RETIRED_PREFIXES",
    "RISKS",
    "SUPERSEDED_HANDLERS",
    "TARGET_LANES",
    "TARGET_PERMISSION_LANES",
    "TARGET_TOOLED",
    "CardTool",
    "Change",
    "ChangeTarget",
    "Covered",
    "HandlerCard",
    "Lane",
    "Lanes",
    "amplitude_lane",
    "amplitude_region_id",
    "connection_vendor",
    "current",
    "desired_allow",
    "follow",
    "heal",
    "heal_loop",
    "held_lanes",
    "held_permissions",
    "holdings",
    "lanes_of",
    "opened_tools",
    "parse_cards",
    "remember",
    "remember_server",
    "runs_own_code",
    "server_lane",
    "server_parts",
    "server_scopes",
    "sync_allow",
    "tally",
    "tool_rules",
    "withdraw_lane",
]
