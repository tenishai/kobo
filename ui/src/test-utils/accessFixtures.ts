// The access answer (`GET /api/agents/{name}/access`) as a permission service
// with levels sends it, one vendor per shape the Access tab draws: an `all`
// level with areas (AWS), an `all` level over visible read permissions
// (Datadog), no levels and one read permission (GitHub, an MCP server), and
// a read permission no level covers (Google Cloud's model access). The
// labels and descriptions stand in for the permission service's own text.
//
// The room adds each connection's `read` and `write` blocks to that answer
// (api `bab.py` `connection_access`). `connectionAccess` here is the test
// double of that one function, rule for rule, so a component test can hold
// a request and a removal and answer the next read the way the room would;
// AccessLevels.test.ts pins it to the same case the API's own test pins.
import type { AccessAccount, AccessGrant, AccessPermission, AccessRead, AccessRequest, AccessRow, AccessVendor, ApprovedChange, PendingChange } from "../lib/api";

function account(id: string, name: string, ceiling: string[], more: Partial<AccessAccount> = {}): AccessAccount {
  return { id, name, connected: true, ceiling, organization: null, account_id: null, repositories: [], has_repo_set: false, ...more };
}

const read = (name: string, label: string | null, description: string, more: Partial<AccessPermission> = {}): AccessPermission => ({
  name, tier: "read", label, description, tool: true, ...more,
});

/** AWS's per-service read permissions by area: no longer offered, still held by older agents. */
const AWS_SERVICES: Record<string, string[]> = {
  compute: ["ec2", "autoscaling", "elb", "ecs", "eks", "lambda", "ecr"],
  storage: ["s3", "ebs", "efs", "backup", "glacier"],
  databases: ["rds", "dynamodb", "elasticache", "redshift", "opensearch", "documentdb"],
  networking: ["vpc", "route53", "cloudfront", "apigateway", "directconnect", "transitgateway"],
  security: ["iam", "kms", "cloudtrail", "guardduty", "securityhub", "config", "organizations"],
  monitoring: ["cloudwatch", "logs", "xray", "health", "costexplorer", "budgets"],
  messaging: ["sns", "sqs", "eventbridge", "kinesis", "stepfunctions", "ses"],
};
const awsService = (s: string) => `aws_${s}_read`;
export const AWS_SERVICE_READS = Object.values(AWS_SERVICES).flat().map(awsService);

const AWS_AREAS: [string, string, string][] = [
  ["compute", "Compute", "EC2, Auto Scaling, Elastic Load Balancing, ECS, EKS, Lambda and ECR: configuration and status"],
  ["storage", "Storage", "S3, EBS, EFS, Backup and S3 Glacier: configuration and status, never object contents"],
  ["databases", "Databases", "RDS, DynamoDB, ElastiCache, Redshift, OpenSearch and DocumentDB: configuration and status, never rows"],
  ["networking", "Networking", "VPC, Route 53, CloudFront, API Gateway, Direct Connect and Transit Gateway: configuration"],
  ["security", "Security", "IAM, KMS, CloudTrail, GuardDuty, Security Hub, Config and Organizations: configuration and findings, never key material"],
  ["monitoring", "Monitoring", "CloudWatch metrics and alarms, CloudWatch Logs, X-Ray, Health, Cost Explorer and Budgets"],
  ["messaging", "Messaging", "SNS, SQS, EventBridge, Kinesis, Step Functions and SES: configuration and status, never message bodies"],
];

export const AWS_ALL = "aws_all_read";
export const awsArea = (id: string) => `aws_area_${id}_read`;

export const AWS: AccessVendor = {
  id: "aws",
  kind: "cloud",
  label: "AWS",
  connected: true,
  account_noun: "account",
  organizations: [{ id: "acme-aws", name: "acme-aws" }],
  accounts: [
    account("acme-audit", "acme-audit", [AWS_ALL, ...AWS_AREAS.map(([id]) => awsArea(id)), ...AWS_SERVICE_READS, "aws_ecs_update_service"], {
      organization: "acme-aws", account_id: "111111111111",
    }),
  ],
  groups: [
    { name: "Read access", permissions: [
      read(AWS_ALL, "Everything", "Configuration and status of every service in this account. Never the data stored in them: files, database rows, secret values.", {
        level: "all", covers: AWS_SERVICE_READS,
      }),
      ...AWS_AREAS.map(([id, label, description]) => read(awsArea(id), label, description, { level: "area", covers: AWS_SERVICES[id].map(awsService) })),
    ] },
    { name: "Services", permissions: AWS_SERVICE_READS.map((name) => read(name, null, "", { hidden: true })) },
    { name: "Compute", permissions: [
      { name: "aws_ecs_update_service", tier: "mutate", label: "Update an ECS service", description: "Force a new deployment or change the desired count of one ECS service", tool: true },
      { name: "aws_ecs_delete_service", tier: "destroy", label: "Delete an ECS service", description: "Delete one ECS service and stop its tasks", tool: true },
    ] },
  ],
  tiers: [],
};

const DATADOG_READS: [string, string, string, boolean][] = [
  ["monitors", "Monitors", "Monitors, their status and downtime schedules", true],
  ["dashboards", "Dashboards", "Dashboards and the widgets on them", true],
  ["metrics", "Metrics", "Metric queries, metadata and tags", true],
  ["logs", "Logs", "Log search and log pipelines configuration", true],
  ["apm", "APM", "Services, traces and spans", true],
  ["events", "Events", "The event stream", true],
  ["hosts", "Hosts", "The host list and host tags", true],
  ["incidents", "Incidents", "Incidents and their timelines", true],
  ["rum", "RUM", "Real User Monitoring applications and sessions", true],
  ["slos", "SLOs", "Service level objectives and their history", false],
  ["synthetics", "Synthetics", "Synthetic tests and their results", false],
  ["notebooks", "Notebooks", "Notebooks and their cells", false],
];
export const DATADOG_ALL = "datadog_all_read";
const datadogRead = (id: string) => `datadog_${id}_read`;

export const DATADOG: AccessVendor = {
  id: "datadog",
  kind: "service",
  label: "Datadog",
  connected: true,
  account_noun: null,
  organizations: [],
  accounts: [account("datadog", "Datadog", [DATADOG_ALL, ...DATADOG_READS.map(([id]) => datadogRead(id))])],
  groups: [
    { name: "Read access", permissions: [
      read(DATADOG_ALL, "Everything", "Every read permission below: monitors, dashboards, metrics, logs, traces, events, hosts, incidents and RUM. Nothing is changed in Datadog.", {
        level: "all", covers: DATADOG_READS.map(([id]) => datadogRead(id)),
      }),
      ...DATADOG_READS.map(([id, label, description, tool]) => read(datadogRead(id), label, description, { tool })),
    ] },
  ],
  tiers: [],
};

const GITHUB_ROWS: AccessPermission[] = [
  { name: "github_repos_read", tier: "read", label: "Read", description: "Read code, issues, pull requests, checks and workflow runs", tool: true },
  { name: "github_pulls_review", tier: "mutate", label: "Review pull requests", description: "Read, plus review and comment on pull requests", tool: true },
  { name: "github_pulls_write", tier: "mutate", label: "Open pull requests", description: "Review, plus branches, commits and pull requests of its own", tool: true },
];
/** GitHub once the agent's repository set is saved: the one account is the set. */
export const GITHUB: AccessVendor = {
  id: "github",
  kind: "service",
  label: "GitHub",
  connected: true,
  account_noun: null,
  organizations: [],
  accounts: [
    account("github-ledger", "ledger's repositories", GITHUB_ROWS.map((r) => r.name), {
      repositories: ["acme-eng/ledger", "acme-eng/billing"], has_repo_set: true,
    }),
  ],
  groups: [{ name: "Repositories", permissions: GITHUB_ROWS }],
  tiers: [],
};

export const GCP: AccessVendor = {
  id: "gcp",
  kind: "cloud",
  label: "Google Cloud",
  connected: true,
  account_noun: "project",
  organizations: [],
  accounts: [account("acme-prod", "acme-prod", ["gcp_all_read", "gcp_area_compute_read", "gcp_area_data_read", "gcp_vertex_ai_user"])],
  groups: [
    { name: "Read access", permissions: [
      read("gcp_all_read", "Everything", "Configuration and status of every service in this project. Never the data stored in them.", {
        level: "all", covers: ["gcp_compute_read", "gcp_bigquery_read"],
      }),
      read("gcp_area_compute_read", "Compute", "Compute Engine, GKE, Cloud Run and Cloud Functions: configuration and status", { level: "area", covers: ["gcp_compute_read"] }),
      read("gcp_area_data_read", "Data", "BigQuery, Cloud SQL, Spanner and Cloud Storage: configuration and status, never rows or objects", { level: "area", covers: ["gcp_bigquery_read"] }),
    ] },
    { name: "Services", permissions: [read("gcp_compute_read", null, "", { hidden: true }), read("gcp_bigquery_read", null, "", { hidden: true })] },
    { name: "Models", permissions: [read("gcp_vertex_ai_user", "Use Vertex AI models", "Call the models this project serves through Vertex AI")] },
  ],
  tiers: [],
};

/** One MCP server a room admin connected: one read permission, one write. */
export const MCP_SERVER: AccessVendor = {
  id: "mcp:order-desk",
  kind: "service",
  label: "Order Desk",
  connected: true,
  account_noun: "server",
  organizations: [],
  server: true,
  accounts: [account("order-desk", "Order Desk", ["mcp_tools_read", "mcp_tools_write"])],
  groups: [{ name: "Tools", permissions: [
    read("mcp_tools_read", "Use its read tools", "Call the tools the server marks as read-only"),
    { name: "mcp_tools_write", tier: "mutate", label: "Use every tool", description: "Call every tool the server offers, the ones that change things included", tool: true },
  ] }],
  tiers: [],
};

export function grant(id: number, integration: string, permission: string, more: Partial<AccessGrant> = {}): AccessGrant {
  return {
    id, agent: "ledger", integration, permission, tier: "read", gated: false, expires_at: null,
    granted_by: "admin@example.com", created_at: "2026-12-01T10:00:00Z", request_id: id, state: "active", ...more,
  };
}

export function request(id: number, integration: string, permissions: string[], more: Partial<AccessRequest> = {}): AccessRequest {
  return {
    id, agent: "ledger", integration, permissions, tiers: { read: permissions.length }, kind: "standing", status: "pending",
    requested_by: "owner@example.com", note: null, created_at: "2026-12-02T10:00:00Z", decided_at: null, decided_by: null,
    reason: null, outcome: {}, ...more,
  };
}

export type AccessAnswer = {
  agent: string;
  team: string;
  grants: AccessGrant[];
  pending: AccessRequest[];
  vendors: AccessVendor[];
  can_request: boolean;
  can_revoke: boolean;
  can_decide: boolean;
};

export function answer(more: Partial<AccessAnswer> = {}): AccessAnswer {
  return {
    agent: "ledger", team: "shared", grants: [], pending: [], vendors: [AWS, DATADOG, GITHUB, GCP, MCP_SERVER],
    can_request: true, can_revoke: true, can_decide: true, ...more,
  };
}

/** Google Workspace as a permission service with scoped changes lists it:
 * the read level, the write permission that is no longer offered, and the
 * one change that is requested for exactly what it is for. */
export const SHEET_WRITE = "gworkspace_sheet_write";
export const FILES_WRITE = "gworkspace_files_write";
export const BUDGET = "1BudgetBudgetBudgetBudgetBudgetBudget0001";
export const FORECAST = "1ForecastForecastForecastForecastForecast01";
export const GWORKSPACE: AccessVendor = {
  id: "gworkspace",
  kind: "service",
  label: "Google Workspace",
  connected: true,
  account_noun: null,
  organizations: [],
  accounts: [account("gworkspace", "Google Workspace", ["gworkspace_files_read", FILES_WRITE, SHEET_WRITE])],
  groups: [{ name: "Files", permissions: [
    read("gworkspace_files_read", "Read shared files", "Read the Drive files, Docs, Sheets and Slides shared with the agent", { hidden: false }),
    { name: FILES_WRITE, tier: "mutate", label: "Change shared files", description: "Edit the Docs, Sheets and Slides shared with the agent as an editor", tool: true, hidden: true },
    { name: SHEET_WRITE, tier: "mutate", label: "Change cells in a Sheet", description: "Write values into the cells of the Google Sheets a request names", tool: true, hidden: false, shape: true },
  ] }],
  tiers: [],
};

const NOT_OPENED = [
  "Any other spreadsheet, and any Doc, Slides file or other file.",
  "Deleting, renaming, moving or sharing a spreadsheet, or changing who can open it.",
];
/** A request for write access as the permission service lists it: cells of
 * one range in two spreadsheets, no end date, nothing flagged. */
export function scopedRequest(id: number, more: Partial<AccessRequest> = {}): AccessRequest {
  return request(id, "gworkspace", [SHEET_WRITE], {
    kind: "scoped", tiers: { mutate: 1 }, shape: SHEET_WRITE,
    note: "Ledger posts the weekly numbers into the budget.",
    said: "Change cells of Totals!A1:D50 in Budget 2027 and Forecast",
    scope: { where: { spreadsheet: [BUDGET, FORECAST], range: ["Totals!A1:D50"] }, labels: { spreadsheet: { [BUDGET]: "Budget 2027", [FORECAST]: "Forecast" } }, widened_because: null, days: null },
    opens: [BUDGET, FORECAST].map((sheet) => ({
      service: "sheets", method: "PUT", path: `spreadsheets/${sheet}/values/{text}`, text: ["Totals!A1:D50"],
      about: "Write values into a range of a sheet, replacing what is there. The range goes in text, in A1 form.",
    })),
    does_not_open: NOT_OPENED, flags: [], days: null, term: "no end date",
    dimensions: [
      { name: "spreadsheet", about: "The Google Sheets the agent may change, by id.", values: "listed", when_absent: "every spreadsheet the agent can edit", example: BUDGET },
      { name: "range", about: "The cells the agent may change.", values: "pattern", when_absent: "any sheet", example: "Sheet1!A1:D50" },
    ],
    ...more,
  });
}
/** The grant an approved request becomes. */
export function scopedGrant(id: number, more: Partial<AccessGrant> = {}): AccessGrant {
  return grant(id, "gworkspace", SHEET_WRITE, {
    tier: "mutate", kind: "scoped", shape: SHEET_WRITE, said: "Change cells of Totals!A1:D50 in Budget 2027",
    flags: [], days: null, term: "no end date", requested_by: "owner@example.com", reason: "Ledger posts the weekly numbers.", ...more,
  });
}

/** The double of `bab.scoped_changes`: the changes one connection carries. */
export function scopedChanges(
  vendor: AccessVendor, acct: AccessAccount, grants: AccessGrant[], pending: AccessRequest[],
): { approved_changes: ApprovedChange[]; pending_changes: PendingChange[] } {
  const byName = new Map(vendor.groups.flatMap((g) => g.permissions).map((p) => [p.name, p]));
  const approved: ApprovedChange[] = [];
  for (const g of grants) {
    if (g.integration !== acct.id || g.state === "expired") continue;
    const row = byName.get(g.permission);
    const named = row?.label ?? g.permission;
    const base = { grant_id: g.id, approved_by: g.granted_by, approved_at: g.created_at, expires_at: g.expires_at };
    if (g.kind === "scoped") {
      approved.push({ ...base, said: g.said || named, shape: g.shape ?? g.permission, term: g.term ?? "no end date", days: g.days ?? null, flags: g.flags ?? [], legacy: false });
    } else if (row?.hidden && row.tier !== "read") {
      approved.push({ ...base, said: `Approved before scoped changes: ${named}`, shape: null, term: g.expires_at ? `until ${g.expires_at}` : "no end date", days: null, flags: [], legacy: true });
    }
  }
  const waiting: PendingChange[] = pending
    .filter((r) => r.integration === acct.id && r.kind === "scoped")
    .map((r) => ({
      request_id: r.id, said: r.said ?? r.permissions[0], shape: r.shape ?? r.permissions[0], requested_by: r.requested_by,
      requested_at: r.created_at, term: r.term ?? "no end date", days: r.days ?? null, flags: r.flags ?? [],
    }));
  return { approved_changes: approved, pending_changes: waiting };
}

/** The double of `bab.connection_access`: one connection's two blocks, or
 * null for a vendor they do not fit. */
export function connectionAccess(
  vendor: AccessVendor, acct: AccessAccount, grants: AccessGrant[], pending: AccessRequest[],
): { read: AccessRead; write: AccessRow[] } | null {
  const every = vendor.groups.flatMap((g) => g.permissions);
  // A write permission no longer offered is an approved change, not a read row;
  // a change that is requested for a scope is never a row at all.
  const hidden = every.filter((p) => p.hidden && p.tier === "read");
  const shown = every.filter((p) => !p.hidden && !p.shape);
  const full = shown.find((p) => p.level === "all") ?? null;
  const areas = shown.filter((p) => p.level === "area");
  const plain = shown.filter((p) => p.level !== "all" && p.level !== "area");
  const reads = plain.filter((p) => p.tier === "read");
  const writes = plain.filter((p) => p.tier !== "read");
  const covered = new Set(full?.covers ?? []);
  let choices: AccessPermission[];
  let other: AccessPermission[];
  let kind: "areas" | "permissions" = "permissions";
  if (!full) {
    if (areas.length + reads.length > 1) return null;
    [choices, other] = [[], [...areas, ...reads]];
  } else if (areas.length > 0) {
    [choices, other, kind] = [areas, reads, "areas"];
  } else {
    [choices, other] = [reads.filter((p) => covered.has(p.name)), reads.filter((p) => !covered.has(p.name))];
  }
  const held = new Map(grants.filter((g) => g.integration === acct.id && g.state !== "expired").map((g) => [g.permission, g]));
  const waiting = new Set(pending.filter((r) => r.integration === acct.id && r.kind !== "repositories").flatMap((r) => r.permissions));
  const byAll = (p: AccessPermission) => full !== null && p !== full && (p.level === "area" || covered.has(p.name));
  const includedIn = (p: AccessPermission): string | null => {
    if (p.tier !== "read") return null;
    if (full && held.has(full.name) && byAll(p)) return full.name;
    return areas.find((a) => held.has(a.name) && (a.covers ?? []).includes(p.name))?.name ?? null;
  };
  const row = (p: AccessPermission, more: Partial<AccessRow> = {}): AccessRow => {
    const grant = held.get(p.name);
    let through: string | null = null;
    let status: AccessRow["status"];
    if (grant) status = "granted";
    else if (waiting.has(p.name)) status = "pending";
    else if (p.tool === false) status = "no_tool";
    else if (acct.all_repositories && p.tier !== "read") status = "repositories_required";
    else if (!acct.ceiling.includes(p.name)) status = "not_permitted";
    else if ((through = includedIn(p)) !== null) status = "included";
    else status = "available";
    return {
      name: p.name, label: p.label ?? null, description: p.description ?? null, tier: p.tier, status,
      grant_id: grant?.id ?? null, expires_at: grant?.expires_at ?? null, included_in: through, ...more,
    };
  };
  const asked = (p: AccessPermission) => held.has(p.name) || waiting.has(p.name);
  const individual = hidden.filter((p) => held.has(p.name)).map((p) => {
    const g = held.get(p.name) as AccessGrant;
    return { name: p.name, label: p.label ?? null, tier: p.tier, grant_id: g.id, expires_at: g.expires_at };
  });
  let state: AccessRead["state"] = "none";
  if (full && asked(full)) state = "all";
  else if (choices.some(asked) || individual.length > 0 || (!full && other.some(asked))) state = "areas";
  return {
    read: {
      state, all: full ? row(full) : null, areas: choices.map((p) => row(p, { covered_by_all: byAll(p) })),
      areas_kind: kind, other: other.map((p) => row(p)), individual,
    },
    write: writes.map((p) => row(p)),
  };
}

/** The answer as the room sends it: on every connected account the changes
 * it carries, and the blocks when any permission in the answer carries a
 * level field. */
export function withBlocks(a: AccessAnswer): AccessAnswer {
  const known = a.vendors.some((v) => v.groups.some((g) => g.permissions.some((p) => Boolean(p.level) || p.hidden !== undefined)));
  return {
    ...a,
    vendors: a.vendors.map((v) => ({
      ...v,
      accounts: v.accounts.map((acct) => (acct.connected
        ? { ...acct, ...(known ? (connectionAccess(v, acct, a.grants, a.pending) ?? {}) : {}), ...scopedChanges(v, acct, a.grants, a.pending) }
        : acct)),
    })),
  };
}
