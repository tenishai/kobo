// @vitest-environment jsdom
import { fireEvent, screen, waitFor, within } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AdminPanel from "../../pages/AdminPanel.svelte";
import { navigate } from "../../lib/router.svelte";
import { catalogEntry, catalogFor, gatewayHolds } from "../../lib/admin/catalog";
import { renderWithClient, stubFetch } from "../../test-utils/render";

// The demo's contract: the panel mounts from the hash, a pane opens from a
// link, and the store's mutations leave an audit row behind.

describe("AdminPanel", () => {
  const ADDONS = {
    addons: [
      {
        id: "secrets",
        name: "Secrets",
        summary: "Holds each agent's secrets in the vault.",
        state: "on",
        detail: "Vault lane at http://sero.internal.",
        keys: ["sero_url"],
        owner: "this team",
        version: "0.1.5",
      },
    ],
  };
  const ROLES = {
    roles: [
      {
        id: "admin", name: "Admin", description: "Runs the room.", builtin: true, groups: ["platform-admins"],
        capabilities: ["create_agents"], admin: ["view_audit"], connectors: [], models: ["sonnet"], updated_at: "2026-10-18T20:00:00",
      },
    ],
    catalogue: {
      capabilities: [{ id: "create_agents", label: "Create agents", desc: "Build an agent." }],
      admin: [{ id: "view_audit", label: "View audit", desc: "Read who changed what." }],
      models: [{ id: "sonnet", label: "Sonnet" }],
      groups: ["platform-admins", "data"],
      connectors: [{ id: "datadog", name: "Datadog", base_access: "read" }],
    },
  };
  const CONNECTIONS = {
    agents: [
      { agent: "janus", group: "platform", lanes: [] },
      { agent: "sage", group: "data", lanes: [{ id: 1, agent: "sage", integration: "datadog", access: "read", state: "applied", state_detail: "live at the gateway", spec: {}, requested_by: "k", decided_by: "k", created_at: "2026-10-24T10:00:00", updated_at: "2026-10-24T10:00:00" }] },
    ],
    integrations: [{ id: "datadog", vendor: "datadog", name: "Datadog", base_access: "read", state: "applied", state_detail: null, credential_ref: null, spec: {}, created_by: "k", created_at: "", updated_at: "" }],
    live: true,
    gateway_repo: true,
  };
  // GitHub as an older install's deployment config carries it (kobo#377): a row like the
  // rest, marked from the deployment config, with Replace and no Remove.
  const GITHUB_FROM_DEPLOYMENT = {
    id: "github", vendor: "github", name: "GitHub", base_access: "read", state: "applied",
    state_detail: "set in the deployment config; Replace to hold it in the room", credential_ref: null,
    spec: { auth: "github_app", source: "deployment", identity: {}, secret_keys: [] }, created_by: "", created_at: "", updated_at: "",
  };
  const PEOPLE = {
    admin_groups: ["platform-admins"],
    operators: ["kyle@example.com"],
    reader_groups: ["sre-leads"],
    slack_operators: [],
  };
  const AUDIT = {
    rows: [
      {
        id: 1,
        at: "2026-10-18T20:00:00Z",
        actor: "kyle@example.com",
        actor_kind: "person",
        action: "agent.create",
        target_kind: "agent",
        target_id: "ward",
        agent_name: "ward",
        summary: "kyle created agent ward",
        outcome: "ok",
        source: "panel",
        request_ip: "203.0.113.7",
        user_agent: null,
        detail: null,
        landed: "applied",
        landed_detail: "stored",
      },
    ],
    next_cursor: null,
    total_in_window: 1,
    actors: ["kyle@example.com"],
    agents: ["ward"],
    families: ["agent"],
  };
  const REQUESTS = [
    {
      id: 7,
      group_name: "growth-eng",
      requested_by: "sam@example.com",
      note: null,
      status: "pending",
      decided_by: null,
      created_at: "2026-10-18T19:00:00",
      decided_at: null,
    },
  ];
  const ADMIN_WHOAMI = {
    email: "kyle@example.com",
    operator: true,
    admin_panel: true,
    groups: [],
    groups_unavailable: false,
  };

  const AWS_SETUP = {
    version: "v0.1.0 f8951a8", mode: "org", principal: "access", role_name: "KoboAccess-Hub", audience: "sts.amazonaws.com",
    identity: { issuer: "https://accounts.google.com", subject: "1234567890", email: "gw@p.iam.gserviceaccount.com", audience: "sts.amazonaws.com" },
    identity_note: null,
    packs: [
      { id: "inventory", purpose: "What exists.", required: true, grants: ["ReadOnlyAccess"] },
      { id: "logs", purpose: "Read logs and metrics.", required: false, grants: ["12 Logs actions"] },
    ],
    chosen: ["inventory", "logs"],
    terraform: 'module "kobo_access_hub" {\n  source = "git::https://github.com/tenishai/cloud-access.git//aws/hub?ref=v0.1.0"\n}',
    cloudformation: { template: "", parameters: {} },
    trust_policy: '{"Statement": []}',
    permissions_policy: '{"Statement": [{"Sid": "AssumeSpokes"}]}',
    checked: true,
  };

  // The Connect Google Cloud page (kobo#390): the identity to grant and the roles three ways.
  const GCP_SETUP = {
    version: "v0.2.0 0503b5b", mode: "project", principal: "access",
    identity: { email: "access@example.iam.gserviceaccount.com", subject: "102000000000000000000" },
    identity_note: null,
    packs: [
      { id: "inventory", purpose: "See what exists.", required: true, roles: ["roles/compute.viewer"] },
      { id: "models", purpose: "Use the project's Vertex AI models.", required: false, roles: ["roles/aiplatform.user"] },
    ],
    chosen: ["inventory"], roles: ["roles/compute.viewer"], target: "",
    gcloud: "gcloud projects add-iam-policy-binding <project id> --member=serviceAccount:access@example.iam.gserviceaccount.com --role=roles/compute.viewer",
    terraform: 'resource "google_project_iam_member" "kobo_access" {}',
    vertex_default_location: "global",
    checked: true,
    agents: { on: false, account: "access@example.iam.gserviceaccount.com", group: "", gcloud: "" },
  };

  const MCP_SETUP = {
    identity: { issuer: "https://accounts.example.com", subject: "102000000000000000000", email: "access@example.iam.gserviceaccount.com", audience: null },
    identity_note: null,
    token_seconds: 900,
  };

  beforeEach(() => {
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      // Before `/api/admin/room`: the stub matches by substring, first wins.
      "/api/admin/runtime/update-all": { started: true, agents: ["ada", "bo"] },
      "/api/admin/runtime": { room_runtime_image: "registry/daedalus-runtime:v0.12.0@sha256:789b43aa", behind: ["ada", "bo"], held: ["cy"], running: false },
      "/api/admin/room": { version: "0.3.126", org_repo: "example/kobo-config", runtime_image: "registry/daedalus-runtime@sha256:789b43aa", cluster: "agents-dev", delivery_backend: "deployed" },
      // Listed before the integrations list: the stub matches by substring, first wins.
      "/api/admin/integrations/aws/setup": AWS_SETUP,
      "/api/admin/integrations/gcp/setup": GCP_SETUP,
      "/api/admin/integrations": { integrations: [GITHUB_FROM_DEPLOYMENT] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    });
  });

  it("shows a project connected on its own, and folds an organization's unconnected accounts into one line", async () => {
    // A Google Cloud project connected by itself is written as kind "account" with no parent;
    // it is a root row (it was hidden, 2026-11-02). An organization's accounts without the role
    // are one counted line with Show, not a row each: a large organization has dozens.
    const PROJECT = {
      id: "example-gcp", vendor: "gcp", name: "example-gcp", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "gcp_identity", kind: "account", project: "my-vertex-project", identity: { project: "my-vertex-project" }, models: { provider: "vertex_ai", project: "my-vertex-project", location: "global" } },
      created_by: "k", created_at: "2026-11-02T01:00:00", updated_at: "2026-11-02T01:00:00",
    };
    const ORG = {
      id: "example-aws", vendor: "aws", name: "example-aws", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "aws_hub", kind: "org", identity: {} }, created_by: "k", created_at: "2026-10-29T01:00:00", updated_at: "2026-10-29T01:00:00",
    };
    const MEMBER = {
      id: "example-it", vendor: "aws", name: "example-it", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "aws_spoke", kind: "account", parent: "example-aws", account_id: "111111111111", identity: {} }, created_by: "k", created_at: "2026-10-29T01:00:00", updated_at: "2026-10-29T01:00:00",
    };
    const waiting = Array.from({ length: 3 }, (_, n) => ({ id: `22222222222${n}`, name: `example-${n}`, integration: null, reason: "no role" }));
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations/example-aws/accounts/check": { organization: "example-aws", connected: [], already: [{ id: "111111111111", name: "example-it", integration: "example-it", reason: null }], without_role: waiting },
      "/api/admin/integrations/aws/setup": AWS_SETUP,
      "/api/admin/integrations/gcp/setup": GCP_SETUP,
      "/api/admin/integrations": { integrations: [ORG, MEMBER, PROJECT] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await screen.findByText("example-gcp");
    expect(screen.getByText("my-vertex-project")).toBeTruthy();
    expect(screen.getByText("Models: Vertex AI, my-vertex-project, global")).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Check accounts" }));
    const line = await screen.findByText(/3 accounts are not connected yet/);
    expect(line.textContent).toContain("Deploy the template to the ones you want, then check again.");
    expect(screen.queryByText("example-0")).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(await screen.findByText("example-0")).toBeTruthy();
    expect(screen.getAllByText("No role yet")).toHaveLength(3);
  });

  it("is admins only, and only while the room has the panel on", async () => {
    vi.unstubAllGlobals();
    stubFetch({ "/api/whoami": { ...ADMIN_WHOAMI, admin_panel: false } });
    navigate({ page: "admin", pane: "services" });
    renderWithClient(AdminPanel);
    expect(await screen.findByRole("heading", { name: "Admins only" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Services" })).toBeNull();
  });

  it("opens the page the hash names, and the old add-ons name still opens Services", async () => {
    navigate({ page: "admin", pane: "addons" });
    renderWithClient(AdminPanel);
    expect(await screen.findByRole("heading", { name: "Services" })).toBeTruthy();
    // Rows come from the server, as a status word plus the detail.
    expect(await screen.findByText("Vault lane at http://sero.internal.")).toBeTruthy();
    expect(screen.getByText("On")).toBeTruthy();
    // A vendor is an integration, not a service the room runs on.
    expect(screen.queryByText("Datadog")).toBeNull();
    // The rail shows the room's own facts, read from the server.
    expect(await screen.findByText("example/kobo-config")).toBeTruthy();
  });

  it("Overview is one row per page, each a link with a number", async () => {
    navigate({ page: "admin", pane: "overview" });
    renderWithClient(AdminPanel);
    expect(await screen.findByRole("heading", { name: "Overview" })).toBeTruthy();
    expect(await screen.findByText("1 of 1 on")).toBeTruthy();
    expect(await screen.findByText("2 agents, 1 without a lane")).toBeTruthy();
    expect(await screen.findByText("1 group request waiting")).toBeTruthy();
    const rows = screen.getAllByRole("link").filter((a) => a.getAttribute("href")?.includes("admin/"));
    expect(rows.length).toBeGreaterThanOrEqual(6);
  });

  it("Overview carries an Agent connections card, with how many agents hold access, when the permission service is on", async () => {
    // The card's figure is the room's cheap count (`/api/admin/access/summary`),
    // never the pane's full read; it opens the Agent connections page.
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations": { integrations: [] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/access/summary": { agents_with_access: 1, agents: 2, fetched_at: "2026-11-01T10:00:00Z" },
      "/api/admin/access/requests": [],
      "/api/admin/access/leases": { leases: [] },
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "overview" });
    renderWithClient(AdminPanel);
    const figure = await screen.findByText("1 agent holds access");
    const card = figure.closest("a") as HTMLAnchorElement;
    expect(card.getAttribute("href")).toContain("admin/connections");
    expect(card.textContent).toContain("Agent connections");
    expect(card.textContent).toContain("Which agents reach which vendors, and what they hold right now.");
    // The lanes card is the other face of the same page, and stays away.
    expect(screen.queryByText(/without a lane|all with a lane/)).toBeNull();
    const summaryCalls = vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/api/admin/access/summary"));
    expect(summaryCalls.length).toBeGreaterThanOrEqual(1);
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/api/admin/access/agents"))).toBe(false);
  });

  it("Services says which release each service runs, and the rail says the room's", async () => {
    const silent = { id: "observability", name: "Observability", summary: "Dashboards for every agent.", state: "on", detail: "Dashboards at http://noto.internal.", keys: ["noto_url"], owner: "this team", version: null };
    // A service whose own UI the deployment gave an address: the row links to it.
    const linked = { id: "tool-gateway", name: "Tool gateway", summary: "Gives agents their tools.", state: "on", detail: "agentgateway at gateway.internal:8080/mcp.", keys: ["agentgateway_url"], owner: "gateway team", version: "1.8.1", url: "https://gateway-ui.example.com/ui/" };
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [...ADDONS.addons.filter((a) => a.id !== "tool-gateway"), silent, linked] },
      "/api/admin/runtime": { room_runtime_image: "registry/daedalus-runtime:v0.12.0", behind: [], held: [], running: false },
      "/api/admin/room": { version: "0.3.126", org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "services" });
    renderWithClient(AdminPanel);
    const table = (await screen.findByText("Vault lane at http://sero.internal.")).closest("table") as HTMLTableElement;
    // The column sits between Status and Detail.
    expect([...table.querySelectorAll("th")].map((th) => th.textContent)).toEqual(["Service", "What it does", "Status", "Version", "Detail"]);
    const cells = (name: string) => [...(within(table).getByText(name).closest("tr") as HTMLTableRowElement).cells].map((td) => td.textContent?.trim());
    expect(cells("Secrets")[3]).toBe("0.1.5");
    // A service that states no release, is off or did not answer.
    expect(cells("Observability")[3]).toBe("Not reported");
    const open = within(within(table).getByText("Tool gateway").closest("tr") as HTMLTableRowElement).getByRole("link", { name: "Open" });
    expect([open.getAttribute("href"), open.getAttribute("target"), open.getAttribute("rel")]).toEqual(["https://gateway-ui.example.com/ui/", "_blank", "noopener noreferrer"]);
    // A row with no such address has no link.
    expect(within(within(table).getByText("Observability").closest("tr") as HTMLTableRowElement).queryByRole("link")).toBeNull();
    const room = (await screen.findByText("This room")).parentElement as HTMLElement;
    expect(room.querySelector("dl > div")?.textContent?.replace(/\s+/g, " ").trim()).toBe("Room 0.3.126");
  });

  it("Reload org config asks first", async () => {
    navigate({ page: "admin", pane: "services" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Reload org config" }));
    expect(await screen.findByRole("heading", { name: "Reload the org config?" })).toBeTruthy();
  });

  it("Update every agent names who moves, asks first, then sends the one press", async () => {
    navigate({ page: "admin", pane: "services" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText(/2 agents run an older runtime than the room's, v0\.12\.0: ada, bo\./)).toBeTruthy();
    expect(screen.getByText(/1 agent holds a runtime of its own and is left alone: cy\./)).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Update every agent" }));
    expect(await screen.findByRole("heading", { name: "Update every agent to the room's runtime?" })).toBeTruthy();
    // Nothing is sent until the admin says so in the dialog.
    const sent = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url).includes("/api/admin/runtime/update-all") && (init as RequestInit | undefined)?.method === "POST");
    expect(sent().length).toBe(0);
    const dialog = screen.getByRole("dialog");
    await fireEvent.click(within(dialog).getByRole("button", { name: "Update every agent" }));
    await waitFor(() => expect(sent().length).toBe(1));
  });

  // Wire payload (PUT /api/admin/runtime): the whole reference as typed, or null
  // to follow the settings file again. Nothing about any agent is sent.
  it("Change runtime opens on the room's runtime and saves the reference typed", async () => {
    navigate({ page: "admin", pane: "services" });
    renderWithClient(AdminPanel);
    // The block has read the room's runtime before the form is opened.
    expect(await screen.findByText(/2 agents run an older runtime than the room's, v0\.12\.0: ada, bo\./)).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Change runtime" }));
    expect(await screen.findByRole("heading", { name: "Change the room's runtime" })).toBeTruthy();
    const field = screen.getByLabelText("Runtime image") as HTMLInputElement;
    expect(field.value).toBe("registry/daedalus-runtime:v0.12.0@sha256:789b43aa");
    expect(screen.getByText(/New agents are built on it at once\. Agents you already have move when you press Update every agent\./)).toBeTruthy();
    // A room that follows its settings file has no settings file to go back to.
    expect(screen.queryByRole("button", { name: "Use the settings file's" })).toBeNull();
    await fireEvent.input(field, { target: { value: " registry/daedalus-runtime:v0.19.1@sha256:abcd " } });
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const puts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/runtime" && (init as RequestInit | undefined)?.method === "PUT");
    await waitFor(() => expect(puts().length).toBe(1));
    expect(JSON.parse(String(puts()[0]?.[1]?.body))).toEqual({ runtime_image: "registry/daedalus-runtime:v0.19.1@sha256:abcd" });
  });

  it("lists every agent under Connections, including those with no lane", async () => {
    navigate({ page: "admin", pane: "connections" });
    renderWithClient(AdminPanel);
    expect(await screen.findByRole("heading", { name: "Connections" })).toBeTruthy();
    expect((await screen.findAllByText("no lane")).length).toBe(1);
    expect(screen.getByText("janus")).toBeTruthy();
    // sage's one lane, live at the gateway (the chip carries the state detail as its title).
    expect(screen.getByTitle("live at the gateway").textContent).toMatch(/datadog/);
  });

  it("with the permission service on, the page is Agent connections and reads what every agent holds", async () => {
    // Issue #371: the same id, the newer page; the old lanes page stays for a room with Access off.
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/access/agents": { agents: [{ name: "janus", team: null, status: "ready", vendors: [] }], fetched_at: "2026-11-01T10:00:00Z" },
    });
    navigate({ page: "admin", pane: "connections" });
    renderWithClient(AdminPanel);
    expect(await screen.findByRole("heading", { name: "Agent connections" })).toBeTruthy();
    expect(await screen.findByRole("link", { name: "Agent connections" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Connections" })).toBeNull();
    expect(await screen.findByText("janus")).toBeTruthy();
    expect(screen.getByText("No agent holds anything yet.")).toBeTruthy();
  });

  it("Integrations is one kind of row, with Slack and GitHub connected through the catalog", async () => {
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    expect(await screen.findByRole("heading", { name: "Integrations" })).toBeTruthy();
    // No service kind and no rows that are always there (kobo#377): the one row is the
    // GitHub app the deployment config carries, a connection like any other.
    expect(await screen.findByText("GitHub")).toBeTruthy();
    expect(screen.queryByText("service")).toBeNull();
    expect(screen.queryByText("Not set up")).toBeNull();
    expect(screen.getAllByText("connection")).toHaveLength(1);
    // Each row carries its vendor's mark beside the name (issue #368).
    expect(document.querySelectorAll("table .vendor-mark").length).toBe(1);
    // A value the deployment config carries reads Connected like any other row, with the
    // provenance as a note and Replace to move it into the room (#337); nothing to Remove.
    expect((await screen.findAllByText("Connected")).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("set in the deployment config").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole("button", { name: "Replace" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    expect(await screen.findByRole("heading", { name: "Add an integration" })).toBeTruthy();
    // The catalog is this room's vendors, one line each; Slack is one of them and GitHub,
    // already connected, is not offered twice.
    for (const vendor of ["Atlassian", "Datadog", "Google Cloud", "AWS", "Okta", "Slack"]) {
      expect(screen.getByText(vendor)).toBeTruthy();
    }
    // Fastly, Wiz and Azure need the permission service, which this room has off.
    expect(screen.queryByRole("button", { name: "Add Fastly" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add Wiz" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add Azure" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add GitHub" })).toBeNull();
    expect(screen.queryByText("PagerDuty")).toBeNull();
    // AWS is its own sheet: what agents may read, the role three ways, paste the ARN. No key anywhere.
    await fireEvent.click(screen.getByRole("button", { name: "Add AWS" }));
    expect(await screen.findByRole("heading", { name: "Connect an AWS organization" })).toBeTruthy();
    expect(await screen.findByText("1234567890")).toBeTruthy();
    // The method comes first and the sheet shows only that method's content (#276).
    expect(screen.getByRole("radio", { name: /By hand/ })).toBeTruthy();
    expect(screen.getByRole("radio", { name: /CloudFormation/ })).toBeTruthy();
    expect(screen.getByText(/cloud-access.git\/\/aws\/hub\?ref=v0.1.0/)).toBeTruthy();
    expect(screen.getByLabelText("Name for this organization")).toBeTruthy();
    expect(screen.getByLabelText("Hub role ARN")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Connect" })).toBeTruthy();
    expect(screen.queryByLabelText(/token/i)).toBeNull();
    expect(document.querySelector("#integration-form input[type=password]")).toBeNull();
  });

  it("a room whose tool gateway keeps no credential itself does not offer the kinds only a gateway holds", async () => {
    // The room says so on the page's answer; a row it already holds of such a kind still shows:
    // here Fastly as an earlier version connected it, by a plain token.
    const FASTLY = {
      id: "fastly", vendor: "fastly", name: "Fastly", base_access: "read", state: "applied", state_detail: "credential stored",
      credential_ref: "apps/kobo/integrations/fastly", spec: { auth: "token", identity: {}, secret_keys: ["TOKEN"] },
      created_by: "kyle@example.com", created_at: "", updated_at: "",
    };
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r@sha256:1", cluster: "agents-dev", delivery_backend: "deployed" },
      "/api/admin/integrations": { integrations: [FASTLY], gateway_credentials: false },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("Fastly")).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    expect(await screen.findByRole("button", { name: "Add Atlassian" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add Okta" })).toBeTruthy();
    for (const vendor of ["Azure", "Wiz", "Fastly"]) {
      expect(screen.queryByRole("button", { name: `Add ${vendor}` })).toBeNull();
    }
    // No vendor on the list is a kind only a gateway holds any more: Azure was the last, and
    // it is offered wherever the permission service is on and not without it.
    expect(catalogFor(true, false).filter(gatewayHolds)).toEqual([]);
    expect(catalogFor(true).filter(gatewayHolds)).toEqual([]);
    expect(catalogFor(true, false).find((c) => c.id === "azure")?.auth).toBe("azure_parent");
    expect(catalogFor(false).some((c) => c.id === "azure")).toBe(false);
    expect(catalogFor(false, false).some((c) => c.id === "datadog")).toBe(false);
    // Fastly is a kind the permission service serves: offered wherever that service is on,
    // whichever tool gateway the room names, and not without it. The entry a row of the
    // vendor opens is the new kind, whatever kind the row was saved with.
    expect(catalogFor(true, false).find((c) => c.id === "fastly")?.auth).toBe("fastly_token");
    expect(catalogFor(false).some((c) => c.id === "fastly")).toBe(false);
    expect(catalogEntry(FASTLY.vendor)?.auth).toBe("fastly_token");
    // Wiz is carried by the permission service, so it is offered on the same terms, and a
    // row an earlier version saved as a key pair opens the new kind's form.
    expect(catalogFor(true, false).find((c) => c.id === "wiz")?.auth).toBe("wiz_service_account");
    expect(catalogFor(false).some((c) => c.id === "wiz")).toBe(false);
    expect(catalogEntry("wiz")?.auth).toBe("wiz_service_account");
  });

  it("Wiz asks for a client ID, a client secret and the data center, and says the four steps in Wiz", async () => {
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations": { integrations: [], gateway_credentials: false },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Wiz" }));
    expect((await screen.findByLabelText("Client secret") as HTMLInputElement).type).toBe("password");
    expect((screen.getByLabelText("Client ID") as HTMLInputElement).type).toBe("text");
    expect((screen.getByLabelText("Data center") as HTMLInputElement).placeholder).toBe("us17");
    expect(document.querySelectorAll("#integration-form input[type=password]").length).toBe(1);
    // Wiz's own server, read only: no address to type and no read or write choice.
    expect(screen.queryByLabelText(/address/i)).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    const note = screen.getByText(/Four steps in Wiz/).textContent ?? "";
    expect(note).toContain("Settings, Tenant, AI Features, Remote MCP Server");
    expect(note).toContain("an integration of the type Wiz MCP");
    expect(note).toContain("\"create penetration test findings\" unticked");
    expect(note).toContain("limit it to Projects");
    expect(note).toContain("the data center shown under Tenant Info");
    expect(note).toContain("allow the room's outbound address");
    expect(note).not.toContain("\u2014");
    expect(screen.getByText(/The client secret is kept by the permission service alone/)).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Client ID"), { target: { value: "wiz-client-1" } });
    await fireEvent.input(screen.getByLabelText("Client secret"), { target: { value: "wiz-secret" } });
    await fireEvent.input(screen.getByLabelText("Data center"), { target: { value: "us17" } });
    await fireEvent.click(screen.getByRole("button", { name: "Add" }));
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toMatchObject({
      vendor: "wiz", name: "Wiz", auth: "wiz_service_account", base_access: "read",
      identity: { client_id: "wiz-client-1", data_center: "us17" }, secrets: { CLIENT_SECRET: "wiz-secret" },
    });
  });

  const AZURE_SETUP = {
    mode: "parent",
    identity: { issuer: "https://accounts.google.com", subject: "102000000000000000000", audience: "api://AzureADTokenExchange" },
    identity_note: null, role: "Reader", target: "", scope: "/providers/Microsoft.Management/managementGroups/<management-group-id>",
    az: "az ad app federated-credential create --id \"$APP_ID\"\naz role assignment create --role Reader", checked: true,
  };
  const AZURE_ROOM = {
    "/api/whoami": ADMIN_WHOAMI,
    "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
    "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
    "/api/admin/integrations/azure/setup": AZURE_SETUP,
  };
  const TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const CLIENT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const SUBSCRIPTION = "22222222-2222-4222-8222-222222222222";

  it("Azure opens on the management group: the three values to copy, the steps, no secret, then the subscriptions to pick", async () => {
    vi.unstubAllGlobals();
    const GROUP = {
      id: "example-azure", vendor: "azure", name: "example-azure", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "azure_parent", kind: "org", parent_resource: "example-platform", identity: {} }, created_by: "k", created_at: "", updated_at: "",
    };
    stubFetch({
      ...AZURE_ROOM,
      "/api/admin/integrations/example-azure/accounts/check": { organization: "example-azure", parent: "example-platform", connected: [], already: [], without_role: [], accounts: [] },
      // One answer for the list and for the connect: the stub tells no method apart.
      "/api/admin/integrations": { integrations: [], gateway_credentials: false, ...GROUP },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Azure" }));
    expect(await screen.findByRole("heading", { name: "Connect Azure" })).toBeTruthy();
    expect(screen.getByRole("radio", { name: /A management group/ }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: /A subscription/ }).getAttribute("aria-checked")).toBe("false");
    // The federated credential's three values, each with its own copy control.
    expect(await screen.findByText("https://accounts.google.com")).toBeTruthy();
    expect(screen.getByText("102000000000000000000")).toBeTruthy();
    expect(screen.getByText("api://AzureADTokenExchange")).toBeTruthy();
    for (const value of ["issuer", "subject identifier", "audience"]) {
      expect(screen.getByRole("button", { name: `Copy the ${value}` })).toBeTruthy();
    }
    const steps = [...document.querySelectorAll("#integration-form ol li")].map((li) => li.textContent ?? "").join(" ");
    for (const said of ["single tenant, no client secret", "Federated credentials, Add credential", "Other issuer",
      "On the management group, open Access control (IAM)", "Choose Reader", "Wait a few minutes"]) {
      expect(steps).toContain(said);
    }
    expect(screen.getByText(/A new federated credential can take a few minutes to work/)).toBeTruthy();
    expect(document.querySelector("#integration-form")?.textContent).not.toContain("\u2014");
    expect(document.querySelector("#integration-form input[type=password]")).toBeNull();
    // The same steps as commands.
    await fireEvent.click(screen.getByRole("radio", { name: /az CLI/ }));
    expect(screen.getByText(/az ad app federated-credential create/)).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Name for this connection"), { target: { value: "example-azure" } });
    await fireEvent.input(screen.getByLabelText("Directory (tenant) ID"), { target: { value: TENANT } });
    await fireEvent.input(screen.getByLabelText("Application (client) ID"), { target: { value: CLIENT } });
    await fireEvent.input(screen.getByLabelText("Management group ID"), { target: { value: "example-platform" } });
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    const body = JSON.parse(String(posts()[0]?.[1]?.body));
    expect(body).toMatchObject({ vendor: "azure", name: "example-azure", auth: "azure_parent", base_access: "read", secrets: {} });
    expect(body.identity).toEqual({ tenant_id: TENANT, client_id: CLIENT, parent_resource: "example-platform" });
    // The commands were asked for with the management group once its ID read whole.
    const setupCalls = vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((u) => u.includes("/azure/setup"));
    expect(setupCalls.some((u) => u.includes("mode=parent") && u.includes("target=example-platform"))).toBe(true);
    // Nothing under it connects by itself: the list of its subscriptions opens.
    expect(await screen.findByRole("heading", { name: "Subscriptions under example-azure" })).toBeTruthy();
  });

  it("Azure as one subscription sends the subscription, and a management group row lists its subscriptions under it", async () => {
    vi.unstubAllGlobals();
    const row = (id: string, spec: Record<string, unknown>) => ({
      id, vendor: "azure", name: id, base_access: "read", state: "applied", state_detail: null, credential_ref: null, spec,
      created_by: "k", created_at: "2026-12-22T01:00:00", updated_at: "2026-12-22T01:00:00",
    });
    stubFetch({
      ...AZURE_ROOM,
      "/api/admin/integrations": {
        gateway_credentials: false,
        integrations: [
          row("example-azure", { auth: "azure_parent", kind: "org", parent_resource: "example-platform", identity: {} }),
          row("example-prod", { auth: "azure_subscription", kind: "account", parent: "example-azure", subscription: SUBSCRIPTION, identity: {} }),
          // A row an earlier version saved still shows, as a connection.
          row("azure", { auth: "azure_federated", identity: { client_id: CLIENT, tenant_id: TENANT } }),
        ],
      },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("example-prod")).toBeTruthy();
    expect(screen.getByText("management group")).toBeTruthy();
    expect(screen.getByText("subscription")).toBeTruthy();
    expect(screen.getByText("connection")).toBeTruthy();
    expect(screen.getByText("example-platform")).toBeTruthy();
    expect(screen.getByText(SUBSCRIPTION)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Check subscriptions" })).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Azure" }));
    await screen.findByText("https://accounts.google.com");
    await fireEvent.click(screen.getByRole("radio", { name: /A subscription/ }));
    expect(screen.queryByLabelText("Management group ID")).toBeNull();
    expect([...document.querySelectorAll("#integration-form ol li")].some((li) => (li.textContent ?? "").includes("On the subscription, open Access control (IAM)"))).toBe(true);
    await fireEvent.input(screen.getByLabelText("Name for this connection"), { target: { value: "example-solo" } });
    await fireEvent.input(screen.getByLabelText("Directory (tenant) ID"), { target: { value: TENANT } });
    await fireEvent.input(screen.getByLabelText("Application (client) ID"), { target: { value: CLIENT } });
    await fireEvent.input(screen.getByLabelText("Subscription ID"), { target: { value: SUBSCRIPTION } });
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    const body = JSON.parse(String(posts()[0]?.[1]?.body));
    expect(body.auth).toBe("azure_subscription");
    expect(body.identity).toEqual({ tenant_id: TENANT, client_id: CLIENT, subscription: SUBSCRIPTION });
  });

  it("asks for no read and write choice at a vendor whose write is asked for one change at a time", async () => {
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations": { integrations: [], gateway_credentials: false, write_by_request: ["gworkspace"] },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Google Workspace" }));
    expect(await screen.findByText(/Write access is requested one change at a time, through an assistant/)).not.toBeNull();
    expect(screen.queryByText("Agents may")).toBeNull();
    expect(screen.queryByRole("radio", { name: "read and write" })).toBeNull();
  });

  it("Fastly asks for the API token alone and says how to make it", async () => {
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations": { integrations: [], gateway_credentials: false },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Fastly" }));
    expect((await screen.findByLabelText("API token") as HTMLInputElement).type).toBe("password");
    expect(document.querySelectorAll("#integration-form input[type=password]").length).toBe(1);
    expect(screen.queryByLabelText(/address/i)).toBeNull();
    expect(screen.queryByLabelText(/domain/i)).toBeNull();
    const note = screen.getByText(/Make the token in Fastly under Account, API tokens/).textContent ?? "";
    expect(note).toContain("a dedicated account rather than a person");
    expect(note).toContain("global:read");
    expect(note).toContain("only if agents may purge");
    expect(note).toContain("every agent shares the one token");
    expect(note).not.toContain("\u2014");
    expect(screen.getByRole("radio", { name: "read and write" })).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("API token"), { target: { value: "fastly-token-1" } });
    await fireEvent.click(screen.getByRole("button", { name: "Add" }));
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toMatchObject({
      vendor: "fastly", name: "Fastly", auth: "fastly_token", base_access: "read", identity: {}, secrets: { TOKEN: "fastly-token-1" },
    });
  });

  it("Atlassian asks for a service account's API key first, and for a user's email with their token on request", async () => {
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Atlassian" }));
    expect(await screen.findByLabelText("Service account API key")).toBeTruthy();
    expect(screen.queryByLabelText("Email of the account the token belongs to")).toBeNull();
    expect(document.querySelectorAll("#integration-form input[type=password]").length).toBe(1);
    await fireEvent.click(screen.getByRole("radio", { name: /A user account/ }));
    expect(await screen.findByLabelText("Email of the account the token belongs to")).toBeTruthy();
    expect(screen.getByLabelText("API token")).toBeTruthy();
    expect(document.querySelectorAll("#integration-form input[type=password]").length).toBe(1);
    // The address is called exactly as given, so the usual one is the vendor's whole address.
    expect((screen.getByLabelText(/Vendor's MCP address/) as HTMLInputElement).value).toBe("https://mcp.atlassian.com/v2/mcp");
    expect(screen.getByText(/Turn on API token access for the Rovo MCP server/)).toBeTruthy();
  });

  // Wire payload (POST /api/admin/integrations): a connected Atlassian is saved again from its
  // row, over the same row. Its tile is gone once it is connected, and removing it to type the
  // credential again would revoke every grant on it.
  it("saves a connected Atlassian again from its row, on the kind and the access it was saved with", async () => {
    const ATLASSIAN = {
      id: "atlassian", vendor: "atlassian", name: "Atlassian", base_access: "write", state: "applied", state_detail: "credential stored",
      credential_ref: "apps/kobo/integrations/atlassian", spec: { auth: "token", identity: { email: "jira-bot@example.com" }, secret_keys: ["TOKEN"] },
      created_by: "kyle@example.com", created_at: "", updated_at: "",
    };
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r@sha256:1", cluster: "agents-dev", delivery_backend: "deployed" },
      "/api/admin/integrations": { integrations: [ATLASSIAN] },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("Atlassian")).toBeTruthy();
    // No tile to add it a second time; the row itself offers the save.
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    expect(await screen.findByRole("heading", { name: "Add an integration" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add Atlassian" })).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await fireEvent.click(screen.getByRole("button", { name: "Replace" }));
    // A row that names an email is a user account's: the form opens on that kind, with the
    // email it holds and the access the row has. Only the token is typed again.
    expect((await screen.findByRole("radio", { name: /A user account/ }) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText("Email of the account the token belongs to") as HTMLInputElement).value).toBe("jira-bot@example.com");
    expect((screen.getByRole("radio", { name: "read and write" }) as HTMLInputElement).checked).toBe(true);
    await fireEvent.input(screen.getByLabelText("API token"), { target: { value: "token-typed-again" } });
    await fireEvent.click(document.querySelector<HTMLButtonElement>('button[type="submit"][form="integration-form"]')!);
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toMatchObject({
      vendor: "atlassian", name: "Atlassian", auth: "basic_token", base_access: "write",
      identity: { email: "jira-bot@example.com" }, secrets: { TOKEN: "token-typed-again" },
    });
  });

  it("AWS offers one account with its Bedrock models: the tick and the region reach the form's identity under aws_role", async () => {
    // kobo#390. Picking One account turns the sheet into a direct role; ticking Bedrock asks
    // the page for the permissions block and submits the provider and region with the ARN.
    const ROLE_SETUP = {
      ...AWS_SETUP, mode: "role", role_name: "KoboAccess-Role",
      terraform: 'module "kobo_access" {}\nresource "aws_iam_role_policy" "kobo_bedrock" {}',
      bedrock_default_region: "us-east-1", bedrock_policy: '{"Statement": [{"Sid": "BedrockInvoke"}]}',
    };
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r@sha256:1", cluster: "agents-dev", delivery_backend: "deployed" },
      "mode=role": ROLE_SETUP,
      "/api/admin/integrations/aws/setup": AWS_SETUP,
      "/api/admin/integrations": { integrations: [] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add AWS" }));
    expect(await screen.findByRole("heading", { name: "Connect an AWS organization" })).toBeTruthy();
    expect(screen.queryByLabelText(/Bedrock models in the room/)).toBeNull();
    await fireEvent.click(screen.getByRole("radio", { name: /One account/ }));
    expect(await screen.findByRole("heading", { name: "Connect an AWS account" })).toBeTruthy();
    expect(await screen.findByLabelText("Role ARN")).toBeTruthy();
    await fireEvent.click(await screen.findByLabelText(/Bedrock models in the room/));
    const region = (await screen.findByLabelText("Region")) as HTMLInputElement;
    expect(region.value).toBe("us-east-1");
    expect(await screen.findByText(/kobo_bedrock/)).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Name for this account"), { target: { value: "acme-models" } });
    // The name is part of the page's query, so the sheet reads again before the ARN field is back.
    await fireEvent.input(await screen.findByLabelText("Role ARN"), { target: { value: "arn:aws:iam::123456789012:role/KoboModels-Bedrock" } });
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const post = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    expect(post).toBeTruthy();
    const body = JSON.parse(String(post?.[1]?.body));
    expect(body.vendor).toBe("aws");
    expect(body.auth).toBe("aws_role");
    expect(body.identity).toEqual({ role_arn: "arn:aws:iam::123456789012:role/KoboModels-Bedrock", models_provider: "bedrock", models_region: "us-east-1" });
    expect(body.secrets).toEqual({});
    const setupCalls = vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((u) => u.includes("/aws/setup"));
    expect(setupCalls.some((u) => u.includes("mode=role") && u.includes("bedrock=1"))).toBe(true);
  });

  it("AWS offers a Bedrock models only role: no tick, the region, and models_only reaches the form's identity", async () => {
    // Owner ruling 2026-11-02: a role that serves models and nothing else connects with
    // nothing to grant, so no agent is offered the account.
    const MODELS_SETUP = {
      ...AWS_SETUP, mode: "models", role_name: "KoboModels-Bedrock", chosen: [], packs: [],
      terraform: 'resource "aws_iam_role" "kobo_models" {}\nresource "aws_iam_role_policy" "kobo_bedrock" {}',
      cloudformation: { template: "", parameters: {} },
      bedrock_default_region: "us-east-1", bedrock_policy: '{"Statement": [{"Sid": "BedrockInvoke"}]}',
    };
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r@sha256:1", cluster: "agents-dev", delivery_backend: "deployed" },
      "mode=models": MODELS_SETUP,
      "/api/admin/integrations/aws/setup": AWS_SETUP,
      "/api/admin/integrations": { integrations: [] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add AWS" }));
    await fireEvent.click(screen.getByRole("radio", { name: /Bedrock models only/ }));
    expect(await screen.findByRole("heading", { name: "Connect an AWS account" })).toBeTruthy();
    expect(await screen.findByText(/Agents are granted nothing in this account/)).toBeTruthy();
    expect(screen.queryByLabelText(/Bedrock models in the room/)).toBeNull();
    expect(((await screen.findByLabelText("Region")) as HTMLInputElement).value).toBe("us-east-1");
    expect(await screen.findByText(/kobo_models/)).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Name for this account"), { target: { value: "acme-models" } });
    await fireEvent.input(await screen.findByLabelText("Role ARN"), { target: { value: "arn:aws:iam::123456789012:role/KoboModels-Bedrock" } });
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const post = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    const body = JSON.parse(String(post?.[1]?.body));
    expect(body.auth).toBe("aws_role");
    expect(body.identity).toEqual({
      role_arn: "arn:aws:iam::123456789012:role/KoboModels-Bedrock", models_provider: "bedrock", models_region: "us-east-1", models_only: "1",
    });
    const setupCalls = vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((u) => u.includes("/aws/setup"));
    expect(setupCalls.some((u) => u.includes("mode=models") && u.includes("bedrock=1"))).toBe(true);
  });

  it("Google Cloud opens on the organization: the identity to grant once, the roles three ways, then the Vertex AI project and tick", async () => {
    // kobo#405. The organization is the first and default scope; the form submits it under
    // `gcp_parent` with the named Vertex AI project, the provider and the location when the
    // box is ticked. No key anywhere, and no service account field.
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Google Cloud" }));
    expect(await screen.findByRole("heading", { name: "Connect Google Cloud" })).toBeTruthy();
    expect(await screen.findByText("access@example.iam.gserviceaccount.com")).toBeTruthy();
    expect(screen.getByRole("radio", { name: /An organization/ }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: /A project/ }).getAttribute("aria-checked")).toBe("false");
    expect(screen.getByRole("heading", { name: "On the organization, once" })).toBeTruthy();
    for (const method of [/gcloud/, /Terraform/, /By hand/]) expect(screen.getByRole("radio", { name: method })).toBeTruthy();
    expect(document.querySelector("#integration-form input[type=password]")).toBeNull();
    expect(screen.queryByLabelText(/Service account/)).toBeNull();
    await fireEvent.input(screen.getByLabelText("Name for this connection"), { target: { value: "Example org" } });
    await fireEvent.input(screen.getByLabelText("Organization or folder"), { target: { value: "organizations/123456789012" } });
    await fireEvent.click(screen.getByLabelText(/Include this project's Vertex AI models in the room/));
    await fireEvent.input(await screen.findByLabelText("Vertex AI project"), { target: { value: "my-vertex-project" } });
    const location = (await screen.findByLabelText("Location")) as HTMLInputElement;
    expect(location.value).toBe("global");
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const post = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    expect(post).toBeTruthy();
    const body = JSON.parse(String(post?.[1]?.body));
    expect(body.vendor).toBe("gcp");
    expect(body.auth).toBe("gcp_parent");
    expect(body.identity).toEqual({
      parent_resource: "organizations/123456789012", models_provider: "vertex_ai", models_project: "my-vertex-project", models_location: "global",
    });
    expect(body.secrets).toEqual({});
    // The tick asks the page for the models pack on the organization too.
    const setupCalls = vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((u) => u.includes("/gcp/setup"));
    expect(setupCalls.some((u) => u.includes("mode=parent") && u.includes("packs=models"))).toBe(true);
  });

  it("Google Cloud as one project: the project is its own Vertex AI project unless another is named", async () => {
    // kobo#390, kobo#405. The project scope submits under `gcp_identity`; the Vertex AI
    // project field follows the project id, so the models spec names the same project.
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Google Cloud" }));
    expect(await screen.findByRole("heading", { name: "Connect Google Cloud" })).toBeTruthy();
    await screen.findByText("access@example.iam.gserviceaccount.com");
    await fireEvent.click(screen.getByRole("radio", { name: /A project/ }));
    expect(await screen.findByRole("heading", { name: "On the project" })).toBeTruthy();
    expect(screen.getByText(/gcloud projects add-iam-policy-binding/)).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Name for this connection"), { target: { value: "Example prod" } });
    await fireEvent.input(screen.getByLabelText("Project id"), { target: { value: "example-prod-1234" } });
    await fireEvent.click(screen.getByLabelText(/Vertex AI models in the room/));
    const vertex = (await screen.findByLabelText("Vertex AI project")) as HTMLInputElement;
    expect(vertex.value).toBe("example-prod-1234");
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const post = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    expect(post).toBeTruthy();
    const body = JSON.parse(String(post?.[1]?.body));
    expect(body.auth).toBe("gcp_identity");
    expect(body.identity).toEqual({ project: "example-prod-1234", models_provider: "vertex_ai", models_project: "example-prod-1234", models_location: "global" });
  });

  it("Google Cloud asks for the service account changes run as, on the sheet and under Edit on a project's row, where the room takes changes there", async () => {
    // Offered only where the permission service takes a change on Google Cloud (`gcp_changes`):
    // the two tests above run without it and see no such field. Sent as `change_service_account`.
    const PROJECT = {
      id: "example-data", vendor: "gcp", name: "Example data", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "gcp_identity", kind: "account", parent: "example-org", project: "example-data-5678", identity: { project: "example-data-5678" } },
      created_by: "k", created_at: "2026-11-02T01:00:00", updated_at: "2026-11-02T01:00:00",
    };
    const ORG = { ...PROJECT, id: "example-org", name: "Example org", spec: { auth: "gcp_parent", kind: "org", parent_resource: "folders/123", identity: {} } };
    const account = "changes@example-data-5678.iam.gserviceaccount.com";
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations/example-data/change-account": { ...PROJECT, spec: { ...PROJECT.spec, change_service_account: account } },
      "/api/admin/integrations/gcp/setup": GCP_SETUP,
      "/api/admin/integrations": { integrations: [ORG, PROJECT], gcp_changes: true },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);

    // A project already connected: Edit on its row, one field, one line that says reads never use it.
    await fireEvent.click(await screen.findByRole("button", { name: "Edit Example data" }));
    expect(await screen.findByRole("heading", { name: "Edit Example data" })).toBeTruthy();
    expect(screen.getByText(/Approved changes run as this account\. Reads never use it\./)).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Service account for changes (optional)"), { target: { value: account } });
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => {
      const put = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url).endsWith("/example-data/change-account") && init?.method === "PUT");
      expect(JSON.parse(String(put?.[1]?.body))).toEqual({ service_account: account });
    });
    // An organization names none: its row has no Edit.
    expect(screen.queryByRole("button", { name: "Edit Example org" })).toBeNull();

    // The sheet, on the project scope.
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Google Cloud" }));
    await screen.findByText("access@example.iam.gserviceaccount.com");
    expect(screen.queryByLabelText("Service account for changes (optional)")).toBeNull();
    await fireEvent.click(screen.getByRole("radio", { name: /A project/ }));
    await fireEvent.input(screen.getByLabelText("Name for this connection"), { target: { value: "Example prod" } });
    await fireEvent.input(screen.getByLabelText("Project id"), { target: { value: "example-prod-1234" } });
    await fireEvent.input(await screen.findByLabelText("Service account for changes (optional)"), { target: { value: "changes@example-prod-1234.iam.gserviceaccount.com" } });
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const post = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    expect(JSON.parse(String(post?.[1]?.body)).identity).toEqual({
      project: "example-prod-1234", change_service_account: "changes@example-prod-1234.iam.gserviceaccount.com",
    });
  });

  it("a connection says how write access is asked for under Edit, with two radios and the vendor's default marked, where there is something to choose", async () => {
    // `write_access` rides a row only where the vendor offers both ways and the permission
    // service says. Saved by `PUT .../write-access`; the vendor's default is sent as null.
    const row = (id: string, vendor: string, name: string, more: Record<string, unknown> = {}) => ({
      id, vendor, name, base_access: "write", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "fastly_token" }, created_by: "k", created_at: "2026-11-02T01:00:00", updated_at: "2026-11-02T01:00:00", ...more,
    });
    const FASTLY = row("fastly", "fastly", "Fastly", { write_access: { by: "choice", set: null, default: "choice" } });
    const AWS_ACCOUNT = row("example-audit", "aws", "example-audit", {
      spec: { auth: "aws_role" }, write_access: { by: "choice", set: "choice", default: "assistant" },
    });
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations/fastly/write-access": { id: "fastly", write_access: { by: "assistant", set: "assistant", default: "choice" } },
      "/api/admin/integrations/example-audit/write-access": { id: "example-audit", write_access: { by: "assistant", set: null, default: "assistant" } },
      "/api/admin/integrations": { integrations: [FASTLY, AWS_ACCOUNT, row("datadog", "datadog", "Datadog")] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    const sent = (id: string) => vi.mocked(fetch).mock.calls.find(([url, init]) => String(url).endsWith(`/${id}/write-access`) && init?.method === "PUT");

    // The row says it in one line, and a connection with nothing to choose has no Edit.
    expect(await screen.findAllByText("Write access: on the Access tab")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Edit Datadog" })).toBeNull();

    await fireEvent.click(screen.getByRole("button", { name: "Edit Fastly" }));
    const group = within(await screen.findByRole("group", { name: "Write access is asked for" }));
    const onTab = group.getByRole("radio", { name: /On the agent's Access tab/ }) as HTMLInputElement;
    const assistant = group.getByRole("radio", { name: /Through an assistant, one change at a time/ }) as HTMLInputElement;
    expect([onTab.checked, assistant.checked]).toEqual([true, false]);
    // The default is marked on the vendor's own, here the first.
    expect(onTab.closest("label")?.textContent).toContain("Default");
    expect(assistant.closest("label")?.textContent).not.toContain("Default");
    expect(group.getByText("No write permission is listed. Each change is requested for exactly what it is for.")).toBeTruthy();
    await fireEvent.click(assistant);
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(JSON.parse(String(sent("fastly")?.[1]?.body))).toEqual({ write: "assistant" }));
    await vi.waitFor(() => expect(screen.queryByRole("group", { name: "Write access is asked for" })).toBeNull());

    // Back to the vendor's default is null: the connection follows its vendor again.
    await fireEvent.click(await screen.findByRole("button", { name: "Edit example-audit" }));
    const cloud = within(await screen.findByRole("group", { name: "Write access is asked for" }));
    expect(cloud.getByRole("radio", { name: /Through an assistant/ }).closest("label")?.textContent).toContain("Default");
    await fireEvent.click(cloud.getByRole("radio", { name: /Through an assistant/ }));
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(JSON.parse(String(sent("example-audit")?.[1]?.body))).toEqual({ write: null }));
  });

  it("Self-hosted models is a form with the address, an optional key, the models and the options, and a row with its host, count, failures and Check models", async () => {
    // kobo#390. The form submits under `self_hosted_endpoint` with the key as the one secret;
    // the row shows the host alone (never the key), how many models answer and which failed,
    // and Check models runs the probe again.
    const LAB = {
      id: "lab-gpu-pool", vendor: "self-hosted", name: "Lab GPU pool", base_access: "read", state: "applied",
      state_detail: "10.0.0.5 answers; 2 of 3 models answer; `old-model` failed: HTTP 404: model 'old-model' does not exist",
      credential_ref: "secret:kobo/self-hosted-lab-gpu-pool",
      spec: {
        auth: "self_hosted_endpoint", base_url: "http://10.0.0.5/v1", options: { chat_template_kwargs: { enable_thinking: false } },
        models: [
          { name: "qwen3-32b", label: "Qwen3 32B", ok: true, reason: null },
          { name: "llama-3-70b", label: "llama-3-70b", ok: true, reason: null },
          { name: "old-model", label: "old-model", ok: false, reason: "HTTP 404: model 'old-model' does not exist" },
        ],
      },
      created_by: "k", created_at: "2026-11-01T10:00:00Z", updated_at: "2026-11-01T10:00:00Z",
    };
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": ADDONS,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations/lab-gpu-pool/models/check": { id: "lab-gpu-pool", models: LAB.spec.models, answering: 2, total: 3, state: "applied", detail: LAB.state_detail },
      "/api/admin/integrations": { integrations: [LAB] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("Lab GPU pool")).toBeTruthy();
    expect(screen.getByText("10.0.0.5")).toBeTruthy();
    expect(screen.getByText("2 of 3 models answer")).toBeTruthy();
    expect(screen.getByText(/old-model failed: HTTP 404/)).toBeTruthy();
    expect(screen.getByText("models")).toBeTruthy();
    expect(document.body.textContent).not.toContain("self-hosted-lab-gpu-pool");
    await fireEvent.click(screen.getByRole("button", { name: "Check models" }));
    const check = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url).endsWith("/api/admin/integrations/lab-gpu-pool/models/check") && init?.method === "POST");
    expect(check).toBeTruthy();
    // A second endpoint is a second row: the kind stays addable.
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    // The description is on the row and on the catalog card.
    expect(await screen.findAllByText("Models you run yourself, on your own machines or clusters, at an address you give the room.")).toHaveLength(2);
    await fireEvent.click(screen.getByRole("button", { name: "Add Self-hosted models" }));
    expect(await screen.findByRole("heading", { name: "Connect self-hosted models" })).toBeTruthy();
    const key = screen.getByLabelText(/API key/) as HTMLInputElement;
    expect(key.type).toBe("password");
    expect(key.required).toBe(false);
    expect(screen.getByLabelText("Base address")).toBeTruthy();
    expect(screen.getByLabelText("Models it serves, one per line").tagName).toBe("TEXTAREA");
    const options = screen.getByLabelText(/Request options for every model/) as HTMLTextAreaElement;
    expect(options.tagName).toBe("TEXTAREA");
    expect(options.placeholder).toContain("enable_thinking");
    // Only models: no MCP address, no read/write choice.
    expect(screen.queryByLabelText(/MCP address/)).toBeNull();
    expect(screen.queryByText("Agents may")).toBeNull();
    await fireEvent.input(screen.getByLabelText("Name for this endpoint"), { target: { value: "Second pool" } });
    await fireEvent.input(screen.getByLabelText("Base address"), { target: { value: "https://models.example.internal/v1" } });
    await fireEvent.input(key, { target: { value: "sk-second" } });
    await fireEvent.input(screen.getByLabelText("Models it serves, one per line"), { target: { value: "qwen3-32b = Qwen3 32B\nllama-3-70b" } });
    await fireEvent.input(options, { target: { value: "chat_template_kwargs: {enable_thinking: false}" } });
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const post = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    expect(post).toBeTruthy();
    const body = JSON.parse(String(post?.[1]?.body));
    expect(body.vendor).toBe("self-hosted");
    expect(body.name).toBe("Second pool");
    expect(body.auth).toBe("self_hosted_endpoint");
    expect(body.identity).toEqual({
      base_url: "https://models.example.internal/v1",
      models: "qwen3-32b = Qwen3 32B\nllama-3-70b",
      options: "chat_template_kwargs: {enable_thinking: false}",
    });
    expect(body.secrets).toEqual({ api_key: "sk-second" });
  });

  it("An MCP server connects by its HTTPS address with an owner, its audit log ticked and one token; Amplitude with a service account", async () => {
    // 2026-12-02. Both need the permission service, which keeps the credential: with it off
    // neither is offered. A server is one row per address, so the kind stays addable; the row
    // names its owner and how many tools it lists, never the token. One fixed token is the
    // last of the ways a server signs the room in (kobo#616), picked here.
    const ORDERS = {
      id: "order-tools", vendor: "mcp", name: "Order tools", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "mcp_server", url: "https://tools.example.com/mcp", identity: { owner: "dana@example.com" }, tools: { read: ["get_order", "search_orders"], write: ["refund_order"] } },
      created_by: "k", created_at: "2026-12-02T10:00:00Z", updated_at: "2026-12-02T10:00:00Z",
    };
    const routes = {
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/integrations/mcp/setup": MCP_SETUP,
      "/api/admin/integrations": { integrations: [ORDERS] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    };
    vi.unstubAllGlobals();
    stubFetch({ ...routes, "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] } });
    navigate({ page: "admin", pane: "integrations" });
    const view = renderWithClient(AdminPanel);
    expect(await screen.findByText("Order tools")).toBeTruthy();
    expect(screen.getByText("2 read tools, 1 that can change things")).toBeTruthy();
    expect(screen.getByText("Owner: dana@example.com")).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add MCP server" }));
    expect(await screen.findByRole("heading", { name: "Connect an MCP server" })).toBeTruthy();
    const address = screen.getByLabelText("Server address") as HTMLInputElement;
    expect(address.required).toBe(true);
    expect(address.pattern).toBe("https://.+");
    const log = screen.getByLabelText("This server keeps its own audit log of the calls it takes") as HTMLInputElement;
    expect(log.required).toBe(true);
    await fireEvent.click(screen.getByLabelText("One fixed token every agent shares"));
    expect((screen.getByLabelText("Token the room calls it with") as HTMLInputElement).type).toBe("password");
    await fireEvent.input(screen.getByLabelText("Name for this server"), { target: { value: "Billing tools" } });
    await fireEvent.input(address, { target: { value: "https://billing.example.com/mcp" } });
    await fireEvent.input(screen.getByLabelText("Owner's email"), { target: { value: "sam@example.com" } });
    await fireEvent.input(screen.getByLabelText("Token the room calls it with"), { target: { value: "room-token" } });
    await fireEvent.click(log);
    await fireEvent.click(screen.getByLabelText("use every tool"));
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    const server = JSON.parse(String(posts()[0]?.[1]?.body));
    expect(server).toMatchObject({
      vendor: "mcp", name: "Billing tools", auth: "mcp_server", address: "https://billing.example.com/mcp", base_access: "write",
      identity: { owner: "sam@example.com", audit_log: "yes" }, secrets: { TOKEN: "room-token" },
    });
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Connect an MCP server" })).toBeNull());
    // Amplitude: a service account, no address and no read/write choice.
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Amplitude" }));
    expect(screen.queryByLabelText(/address/i)).toBeNull();
    expect(screen.queryByText("Agents may")).toBeNull();
    await fireEvent.input(screen.getByLabelText("Service account client ID"), { target: { value: "sa-123" } });
    await fireEvent.input(screen.getByLabelText("Service account client secret"), { target: { value: "amp-secret" } });
    await fireEvent.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(posts().length).toBe(2));
    const amplitude = JSON.parse(String(posts()[1]?.[1]?.body));
    expect(amplitude).toMatchObject({ vendor: "amplitude", name: "Amplitude", auth: "amplitude_service_account", identity: { client_id: "sa-123", region: "us" }, secrets: { CLIENT_SECRET: "amp-secret" } });
    // With the permission service off, neither kind is offered.
    view.unmount();
    vi.unstubAllGlobals();
    stubFetch({ ...routes, "/api/admin/addons": ADDONS });
    renderWithClient(AdminPanel);
    await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
    expect(await screen.findByRole("button", { name: "Add Okta" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add MCP server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add Amplitude" })).toBeNull();
  });

  it("An app that issues its own tokens connects with the room's identity and no secret, or with a client id and secret when the room has none", async () => {
    // kobo#616. The form shows what the admin hands the app's owner for their trust rule
    // (issuer, subject, audience, the server a token is for) and sends no secret; a room with
    // no signed identity says so and asks for a client id and secret. Such a row lists no tools.
    const ACME = {
      id: "acme-tools", vendor: "mcp", name: "Acme tools", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "mcp_server", url: "https://acme.example.com/mcp", sign_in: "identity", token_url: "https://acme.example.com/oauth/token", resource: "https://acme.example.com/mcp", identity: { owner: "dana@example.com" }, groups: ["growth"] },
      created_by: "k", created_at: "2026-12-07T10:00:00Z", updated_at: "2026-12-07T10:00:00Z",
    };
    const routes = {
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    };
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    const open = async () => {
      await fireEvent.click(await screen.findByRole("button", { name: "Add integration" }));
      await fireEvent.click(await screen.findByRole("button", { name: "Add MCP server" }));
      await fireEvent.input(screen.getByLabelText("Name for this server"), { target: { value: "Billing tools" } });
      await fireEvent.input(screen.getByLabelText("Server address"), { target: { value: "https://billing.example.com/mcp/reports" } });
      await fireEvent.input(screen.getByLabelText("Owner's email"), { target: { value: "sam@example.com" } });
      await fireEvent.input(screen.getByLabelText("Token address"), { target: { value: "https://billing.example.com/oauth/token" } });
      await fireEvent.click(screen.getByLabelText("This server keeps its own audit log of the calls it takes"));
    };
    vi.unstubAllGlobals();
    const GROUPS = { groups: [{ name: "shared", kind: "shared" }, { name: "growth", kind: "engineering" }, { name: "payments", kind: "engineering" }] };
    stubFetch({ "/api/admin/integrations/mcp/setup": MCP_SETUP, "/api/admin/integrations": { integrations: [ACME] }, "/api/catalog/groups": GROUPS, ...routes });
    navigate({ page: "admin", pane: "integrations" });
    const view = renderWithClient(AdminPanel);
    expect(await screen.findByText("Issues each agent its own token, trusting this room's identity")).toBeTruthy();
    // A server kept to some groups says so on its row.
    expect(screen.getByText("Only for agents in growth")).toBeTruthy();
    await open();
    // With no group chosen every group's agents are offered it; choosing one keeps it to that group.
    expect(await screen.findByText(/Agents in every group see this server/)).toBeTruthy();
    await fireEvent.change(screen.getByLabelText("Offer it to"), { target: { value: "payments" } });
    expect(await screen.findByText(/Only agents in this group see this server/)).toBeTruthy();
    expect(await screen.findByText("https://accounts.example.com")).toBeTruthy();
    expect(screen.getByText("102000000000000000000")).toBeTruthy();
    expect(screen.getByText("https://billing.example.com/oauth/token")).toBeTruthy();
    // Tokens are for the server address exactly as typed: nothing is added to it.
    expect(screen.getByText("https://billing.example.com/mcp/reports")).toBeTruthy();
    expect(screen.queryByLabelText("Token the room calls it with")).toBeNull();
    expect(screen.queryByLabelText("Client secret")).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(posts().length).toBe(1));
    const trusted = JSON.parse(String(posts()[0]?.[1]?.body));
    expect(trusted).toMatchObject({ vendor: "mcp", name: "Billing tools", auth: "mcp_server", address: "https://billing.example.com/mcp/reports", base_access: "read" });
    expect(trusted.identity).toEqual({ owner: "sam@example.com", token_url: "https://billing.example.com/oauth/token", audit_log: "yes", sign_in: "identity" });
    expect(trusted.secrets).toEqual({});
    expect(trusted.groups).toEqual(["payments"]);
    // A room with no signed identity: the first way is not offered and a secret is asked for, plainly.
    view.unmount();
    vi.unstubAllGlobals();
    stubFetch({
      "/api/admin/integrations/mcp/setup": { identity: null, identity_note: "this room has no signed identity to show an app, so an app signs it in with a client id and a secret instead", token_seconds: 900 },
      "/api/admin/integrations": { integrations: [] }, ...routes,
    });
    renderWithClient(AdminPanel);
    await open();
    expect(await screen.findByText("This room has no signed identity to show an app, so an app signs it in with a client id and a secret instead. The permission service keeps the secret.")).toBeTruthy();
    expect((screen.getByLabelText(/trusting this room's identity/) as HTMLInputElement).disabled).toBe(true);
    await fireEvent.input(screen.getByLabelText("Client ID"), { target: { value: "room-client" } });
    await fireEvent.input(screen.getByLabelText("Client secret"), { target: { value: "app-secret" } });
    await fireEvent.click(screen.getByLabelText("be issued a token for reading, or for reading and writing"));
    await fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(posts().length).toBe(1));
    const kept = JSON.parse(String(posts()[0]?.[1]?.body));
    expect(kept).toMatchObject({ vendor: "mcp", base_access: "write", secrets: { CLIENT_SECRET: "app-secret" } });
    expect(kept.identity).toEqual({ owner: "sam@example.com", token_url: "https://billing.example.com/oauth/token", client_id: "room-client", audit_log: "yes", sign_in: "client_secret" });
  });

  it("Amplitude is one connection per data region: the row says its region and the other one stays addable", async () => {
    // kobo#610. The second connection opens on the region the room does not hold, named for it.
    const amplitude = (id: string, name: string, region: string) => ({
      id, vendor: "amplitude", name, base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "amplitude_service_account", address: "https://mcp.example.com/mcp", identity: { client_id: "sa-123", region } },
      created_by: "k", created_at: "2026-12-07T10:00:00Z", updated_at: "2026-12-07T10:00:00Z",
    });
    const routes = {
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/roles": ROLES,
      "/api/admin/connections": CONNECTIONS,
      "/api/admin/people": PEOPLE,
      "/api/admin/audit": AUDIT,
      "/api/group-requests": { requests: REQUESTS },
    };
    vi.unstubAllGlobals();
    stubFetch({ ...routes, "/api/admin/integrations": { integrations: [amplitude("amplitude", "Amplitude", "us")] } });
    navigate({ page: "admin", pane: "integrations" });
    const view = renderWithClient(AdminPanel);
    expect(await screen.findByText("Data region: US")).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Add Amplitude" }));
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Amplitude EU");
    const region = screen.getByLabelText("Data region") as HTMLSelectElement;
    expect([...region.options].map((o) => o.value)).toEqual(["eu"]);
    await fireEvent.input(screen.getByLabelText("Service account client ID"), { target: { value: "sa-456" } });
    await fireEvent.input(screen.getByLabelText("Service account client secret"), { target: { value: "amp-secret" } });
    await fireEvent.click(screen.getByRole("button", { name: "Add" }));
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    await waitFor(() => expect(posts().length).toBe(1));
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toMatchObject({ vendor: "amplitude", name: "Amplitude EU", identity: { client_id: "sa-456", region: "eu" } });
    // Both regions held: nothing more to add.
    view.unmount();
    vi.unstubAllGlobals();
    stubFetch({ ...routes, "/api/admin/integrations": { integrations: [amplitude("amplitude", "Amplitude", "us"), amplitude("amplitude-eu", "Amplitude EU", "eu")] } });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("Data region: EU")).toBeTruthy();
    await fireEvent.click(screen.getByRole("button", { name: "Add integration" }));
    expect(await screen.findByRole("button", { name: "Add Okta" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add Amplitude" })).toBeNull();
  });

  // Wire payload (POST /api/admin/integrations): every connection whose form takes something
  // typed is saved again from its row, over the same row, on what the row already says.
  it("Replace is on every connection with something to type: a custom MCP server and Amplitude keep their row's own values", async () => {
    const ORDERS = {
      id: "order-tools", vendor: "mcp", name: "Order tools", base_access: "write", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "mcp_server", url: "https://tools.example.com/mcp", identity: { owner: "dana@example.com", audit_log: "yes" }, groups: ["growth"], tools: { read: ["get_order"], write: ["refund_order"] } },
      created_by: "k", created_at: "2026-12-02T10:00:00Z", updated_at: "2026-12-02T10:00:00Z",
    };
    const AMPLITUDE_EU = {
      id: "amplitude-eu", vendor: "amplitude", name: "Amplitude EU", base_access: "read", state: "applied", state_detail: null, credential_ref: null,
      spec: { auth: "amplitude_service_account", address: "https://mcp.example.com/mcp", identity: { client_id: "sa-456", region: "eu" } },
      created_by: "k", created_at: "2026-12-07T10:00:00Z", updated_at: "2026-12-07T10:00:00Z",
    };
    // Nothing to type, and a cloud: neither row offers it.
    const WORKSPACE = { id: "gworkspace", vendor: "gworkspace", name: "Google Workspace", base_access: "read", state: "applied", state_detail: null, credential_ref: null, spec: { auth: "google_workspace", identity: {} }, created_by: "k", created_at: "", updated_at: "" };
    const AWS_ORG = { id: "acme-aws", vendor: "aws", name: "acme-aws", base_access: "read", state: "applied", state_detail: null, credential_ref: null, spec: { auth: "aws_hub", kind: "org", identity: {} }, created_by: "k", created_at: "", updated_at: "" };
    vi.unstubAllGlobals();
    stubFetch({
      "/api/whoami": ADMIN_WHOAMI,
      "/api/admin/room": { org_repo: "example/kobo-config", runtime_image: "r", cluster: "c", delivery_backend: "deployed" },
      "/api/admin/addons": { addons: [{ id: "access", name: "Access", summary: "", state: "on", detail: "", keys: [], owner: "" }] },
      "/api/admin/integrations/mcp/setup": MCP_SETUP,
      "/api/admin/integrations": { integrations: [ORDERS, AMPLITUDE_EU, WORKSPACE, AWS_ORG] },
      "/api/catalog/groups": { groups: [{ name: "shared", kind: "shared" }, { name: "growth", kind: "engineering" }] },
    });
    navigate({ page: "admin", pane: "integrations" });
    renderWithClient(AdminPanel);
    const rowOf = async (name: string) => within((await screen.findByText(name)).closest("tr") as HTMLElement);
    const posts = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => String(url) === "/api/admin/integrations" && init?.method === "POST");
    const submit = () => fireEvent.click(document.querySelector<HTMLButtonElement>('button[type="submit"][form="integration-form"]')!);
    expect((await rowOf("Google Workspace")).queryByRole("button", { name: "Replace" })).toBeNull();
    expect((await rowOf("acme-aws")).queryByRole("button", { name: "Replace" })).toBeNull();

    // The server: its name, its address, its owner and its access are the row's; the token is typed.
    await fireEvent.click((await rowOf("Order tools")).getByRole("button", { name: "Replace" }));
    expect((await screen.findByLabelText("Server address") as HTMLInputElement).value).toBe("https://tools.example.com/mcp");
    expect((screen.getByLabelText("Owner's email") as HTMLInputElement).value).toBe("dana@example.com");
    expect((screen.getByLabelText("This server keeps its own audit log of the calls it takes") as HTMLInputElement).checked).toBe(true);
    await fireEvent.input(screen.getByLabelText("Token the room calls it with"), { target: { value: "new-server-token" } });
    await submit();
    await waitFor(() => expect(posts().length).toBe(1));
    const server = JSON.parse(String(posts()[0]?.[1]?.body));
    expect(server).toMatchObject({
      vendor: "mcp", name: "Order tools", auth: "mcp_server", address: "https://tools.example.com/mcp", base_access: "write",
      secrets: { TOKEN: "new-server-token" }, groups: ["growth"],
    });
    expect(server.identity).toMatchObject({ owner: "dana@example.com", audit_log: "yes" });

    // The save closes the form before the next row is opened.
    await waitFor(() => expect(document.querySelector("#integration-form")).toBeNull());

    // Amplitude stays in its own data region, under its own name, with its client id.
    await fireEvent.click((await rowOf("Amplitude EU")).getByRole("button", { name: "Replace" }));
    expect([...(await screen.findByLabelText("Data region") as HTMLSelectElement).options].map((o) => o.value)).toEqual(["eu"]);
    expect((screen.getByLabelText("Service account client ID") as HTMLInputElement).value).toBe("sa-456");
    await fireEvent.input(screen.getByLabelText("Service account client secret"), { target: { value: "new-amp-secret" } });
    await submit();
    await waitFor(() => expect(posts().length).toBe(2));
    expect(JSON.parse(String(posts()[1]?.[1]?.body))).toMatchObject({
      vendor: "amplitude", name: "Amplitude EU", base_access: "read", identity: { client_id: "sa-456", region: "eu" }, secrets: { CLIENT_SECRET: "new-amp-secret" },
    });
  });

  it("People reads the real lists and the real queue", async () => {
    navigate({ page: "admin", pane: "people" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("platform-admins")).toBeTruthy();
    expect(await screen.findByText("growth-eng")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Added" })).toBeTruthy();
  });

  it("People edits the lists, saves all four together, and shows the room's refusal", async () => {
    navigate({ page: "admin", pane: "people" });
    renderWithClient(AdminPanel);
    await screen.findByText("platform-admins");
    expect(screen.getByText(/come from the room's settings file/)).toBeTruthy();

    await fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = document.getElementById("people-operators") as HTMLInputElement;
    await fireEvent.input(box, { target: { value: "Dee@Example.com" } });
    await fireEvent.keyDown(box, { key: "Enter" });

    const refused = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ error: "that would take you out of the room's admins" }), { status: 409 }));
    const real = globalThis.fetch;
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      init?.method === "PUT" && String(input) === "/api/admin/people" ? refused(input, init) : real(input, init)) as typeof fetch;
    try {
      await fireEvent.click(screen.getByRole("button", { name: "Save" }));
      expect((await screen.findByRole("alert")).textContent).toContain("take you out of the room's admins");
      const sent = JSON.parse(String((refused.mock.calls[0] as unknown as [unknown, RequestInit])[1].body));
      expect(sent).toEqual({ ...PEOPLE, operators: ["kyle@example.com", "dee@example.com"] });
    } finally {
      globalThis.fetch = real;
    }
  });

  it("Audit reads the log as sentences with the action and the landed state", async () => {
    navigate({ page: "admin", pane: "audit" });
    renderWithClient(AdminPanel);
    expect(await screen.findByText("kyle created agent ward")).toBeTruthy();
    expect(screen.getByText("agent.create")).toBeTruthy();
    expect(screen.getByText("· Applied")).toBeTruthy();
    expect(screen.getByRole("link", { name: "CSV" }).getAttribute("href")).toBe("/api/admin/audit/export?format=csv");
  });

  it("opens the role editor from the Create link", async () => {
    navigate({ page: "admin", pane: "roles" });
    renderWithClient(AdminPanel);
    const create = await screen.findByRole("link", { name: "Add role" });
    await fireEvent.click(create);
    expect(await screen.findByRole("heading", { name: "Create a role" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Connectors" })).toBeTruthy();
  });
});

