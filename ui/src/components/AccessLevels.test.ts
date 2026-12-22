// @vitest-environment jsdom
// Wire payload (the room's access routes, as the Access tab reads and sends
// them) and the words a person acts on: when the room sends a connection's
// `read` and `write` blocks, the connection is a Read access block and a
// Write access block, and one button requests and removes exactly what its
// text says.
// Each move between None, Selected areas and Full read access is checked
// for the request (`POST /api/agents/{name}/access/requests`) and the
// removals (`DELETE /api/agents/{name}/access/grants/{id}`) it makes, in
// that order. A connection with no blocks keeps the earlier list.
import { fireEvent, screen, within } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import PermissionsPanel from "./PermissionsPanel.svelte";
import { AWS, AWS_ALL, AWS_SERVICE_READS, DATADOG, DATADOG_ALL, FILES_WRITE, GCP, GITHUB, GWORKSPACE, MCP_SERVER, SHEET_WRITE, answer, awsArea, connectionAccess, grant, request, scopedGrant, scopedRequest, withBlocks, type AccessAnswer } from "../test-utils/accessFixtures";
import { whenDate } from "../lib/time";
import { renderWithClient } from "../test-utils/render";

type Call = { method: string; url: string; body: unknown };

/** A room that answers the access routes and keeps what was asked: a
 * request shows as pending on the next read, a removal takes the grant away. */
function room(start: Partial<AccessAnswer> = {}): { calls: Call[] } {
  const state = answer(start);
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
      if (method === "POST" && url.endsWith("/access/requests")) {
        const body = JSON.parse(String(init?.body)) as { integration: string; permissions: string[] };
        calls.push({ method, url, body });
        const made = request(100 + calls.length, body.integration, body.permissions);
        state.pending = [...state.pending, made];
        return json(made, 201);
      }
      const removed = /\/access\/grants\/(\d+)$/.exec(url);
      if (method === "DELETE" && removed) {
        calls.push({ method, url, body: null });
        state.grants = state.grants.filter((g) => g.id !== Number(removed[1]));
        return json({ revoked: Number(removed[1]) });
      }
      if (method === "GET" && url.endsWith("/api/agents/ledger/access")) return json(withBlocks(state));
      if (method === "GET" && url.endsWith("/github/repositories")) {
        return json({ available: true, repositories: [], selected: ["acme-eng/ledger", "acme-eng/billing"], note: null, total: 2 });
      }
      throw new Error(`unstubbed fetch: ${method} ${url}`);
    }),
  );
  return { calls };
}

async function openAws(): Promise<void> {
  await fireEvent.click(await screen.findByRole("button", { name: /AWS/ }));
  await fireEvent.click(screen.getByRole("button", { name: /acme-audit/ }));
}
const radio = (name: string) => screen.getByRole("radio", { name }) as HTMLInputElement;
const box = (name: string) => screen.getByRole("checkbox", { name }) as HTMLInputElement;
/** The one button that sends: the primary one in the picker. */
const action = () => document.querySelector(".apply__button") as HTMLButtonElement;
const sent = (calls: Call[]) => calls.map((c) => (c.method === "POST" ? { request: (c.body as { permissions: string[] }).permissions } : { remove: Number(c.url.split("/").pop()) }));

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
  window.location.hash = "";
});

describe("Access as levels: a vendor with full read access and areas", () => {
  it("opens on None with nothing to send, and requests the level by itself", async () => {
    const { calls } = room();
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    const group = within(screen.getByRole("group", { name: "Read access" }));
    expect(group.getAllByRole("radio").map((r) => r.getAttribute("aria-labelledby") && (r as HTMLInputElement).checked)).toEqual([true, false, false]);
    expect(radio("None").checked).toBe(true);
    // The level carries the permission service's own description, as given.
    expect(screen.getByText("Configuration and status of every service in this account. Never the data stored in them: files, database rows, secret values.")).not.toBeNull();
    // No checklist until Selected areas is picked, and none of the per-service rows at all.
    expect(screen.queryByRole("checkbox", { name: "Compute" })).toBeNull();
    expect(screen.queryByText("ec2")).toBeNull();
    expect(screen.queryByLabelText("Find a permission")).toBeNull();
    expect(action().textContent?.trim()).toBe("No changes to request");
    expect(action().disabled).toBe(true);

    await fireEvent.click(radio("Full read access"));
    expect(action().textContent?.trim()).toBe("Request full read access");
    await fireEvent.input(screen.getByLabelText("Reason for the reviewer"), { target: { value: "audits the account" } });
    await fireEvent.click(action());

    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ integration: "acme-audit", permissions: [AWS_ALL], note: "audits the account" });
    // The room now holds the request: the level is selected and says so.
    expect(await within(radio("Full read access").closest("label") as HTMLElement).findByText("Pending review")).not.toBeNull();
    await vi.waitFor(() => expect(action().textContent?.trim()).toBe("No changes to request"));
    expect(radio("Full read access").checked).toBe(true);
  });

  it("moves from None to Selected areas: requests the areas ticked, removes nothing", async () => {
    const { calls } = room();
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    await fireEvent.click(radio("Selected areas"));
    const areas = within(screen.getByRole("group", { name: "Selected areas" }));
    expect(areas.getAllByRole("checkbox")).toHaveLength(7);
    // Each area is its label and the permission service's description of it, as given.
    expect(areas.getByText("EC2, Auto Scaling, Elastic Load Balancing, ECS, EKS, Lambda and ECR: configuration and status")).not.toBeNull();
    expect(action().disabled).toBe(true);
    await fireEvent.click(box("Compute"));
    expect(action().textContent?.trim()).toBe("Request Compute");
    await fireEvent.click(box("Security"));
    expect(action().textContent?.trim()).toBe("Request Compute and Security");
    await fireEvent.click(action());

    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(sent(calls)).toEqual([{ request: [awsArea("compute"), awsArea("security")] }]);
  });

  it("moves from Selected areas up to Full read access: requests the level, keeps the areas until it is approved", async () => {
    const { calls } = room({ grants: [grant(1, "acme-audit", awsArea("compute")), grant(2, "acme-audit", awsArea("security"))] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    expect(radio("Selected areas").checked).toBe(true);
    expect(box("Compute").checked).toBe(true);
    expect(within(box("Compute").closest("label") as HTMLElement).getByText("Granted")).not.toBeNull();
    expect(box("Storage").checked).toBe(false);

    await fireEvent.click(radio("Full read access"));
    expect(action().textContent?.trim()).toBe("Request full read access");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(sent(calls)).toEqual([{ request: [AWS_ALL] }]);
  });

  it("moves from Full read access down to Selected areas: requests the areas first, then removes the level", async () => {
    const { calls } = room({ grants: [grant(7, "acme-audit", AWS_ALL)] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    expect(radio("Full read access").checked).toBe(true);
    expect(within(radio("Full read access").closest("label") as HTMLElement).getByText("Granted")).not.toBeNull();
    // The table above names the level the way the block does.
    expect(within(screen.getByRole("table")).getByText("Full read access")).not.toBeNull();

    await fireEvent.click(radio("Selected areas"));
    // Nothing is ticked: each area is reached through the level today, and says so.
    expect(screen.getAllByText("Included in full read access")).toHaveLength(7);
    expect(box("Compute").checked).toBe(false);
    expect(action().textContent?.trim()).toBe("Remove full read access");
    await fireEvent.click(box("Compute"));
    await fireEvent.click(box("Security"));
    expect(action().textContent?.trim()).toBe("Request Compute and Security and remove full read access");
    expect(screen.getByRole("status").textContent).toContain("The removal takes effect immediately. The request is pending until a reviewer approves it.");
    await fireEvent.click(action());

    await vi.waitFor(() => expect(calls).toHaveLength(2));
    expect(sent(calls)).toEqual([{ request: [awsArea("compute"), awsArea("security")] }, { remove: 7 }]);
    expect(await within(box("Compute").closest("label") as HTMLElement).findByText("Pending review")).not.toBeNull();
    expect(radio("Selected areas").checked).toBe(true);
  });

  it("moves to None: removes the level and every area held, requests nothing", async () => {
    const { calls } = room({ grants: [grant(1, "acme-audit", awsArea("compute")), grant(2, "acme-audit", awsArea("security"))] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    // Unticking one held area removes that one.
    await fireEvent.click(box("Compute"));
    expect(action().textContent?.trim()).toBe("Remove Compute");
    await fireEvent.click(box("Compute"));

    await fireEvent.click(radio("None"));
    expect(action().textContent?.trim()).toBe("Remove read access");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(2));
    expect(sent(calls)).toEqual([{ remove: 1 }, { remove: 2 }]);
    await vi.waitFor(() => expect(radio("None").checked).toBe(true));
  });

  it("requests a write permission by itself, and says the level does not include it", async () => {
    const { calls } = room({ grants: [grant(7, "acme-audit", AWS_ALL)] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    const write = within(screen.getByRole("group", { name: "Write access" }));
    expect(write.getByText("Each write permission is requested and reviewed separately and expires. Full read access does not include any of them.")).not.toBeNull();
    const update = box("Update an ECS service");
    // Holding the level ticks no write row.
    expect(update.checked).toBe(false);
    await fireEvent.click(update);
    expect(action().textContent?.trim()).toBe("Request Update an ECS service");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(sent(calls)).toEqual([{ request: ["aws_ecs_update_service"] }]);
  });

  it("greys what the connection does not permit, with the reason: the level, an area and a write permission", async () => {
    const narrow = { ...AWS, accounts: [{ ...AWS.accounts[0], ceiling: [awsArea("compute"), awsArea("storage")] }] };
    room({ vendors: [narrow, DATADOG] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    expect(radio("Full read access").disabled).toBe(true);
    expect(within(radio("Full read access").closest("label") as HTMLElement).getByText("Not permitted on this connection")).not.toBeNull();
    await fireEvent.click(radio("Selected areas"));
    expect(box("Compute").disabled).toBe(false);
    expect(box("Security").disabled).toBe(true);
    expect(within(box("Security").closest("label") as HTMLElement).getByText("Not permitted on this connection")).not.toBeNull();
    expect(box("Update an ECS service").disabled).toBe(true);
    expect(box("Delete an ECS service").disabled).toBe(true);
    // The level, five areas and two write permissions.
    expect(screen.getAllByText("Not permitted on this connection")).toHaveLength(8);
  });

  it("shows a write permission's expiry beside Granted", async () => {
    const soon = new Date(Date.now() + 11.5 * 86_400_000).toISOString();
    room({ grants: [grant(3, "acme-audit", "aws_ecs_update_service", { tier: "mutate", expires_at: soon })] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();
    const row = box("Update an ECS service");
    expect(row.checked).toBe(true);
    expect(row.disabled).toBe(true);
    expect(within(row.closest("label") as HTMLElement).getByText("Granted, expires in 12 days")).not.toBeNull();
  });
});

describe("Access as levels: individual permissions no longer offered", () => {
  const legacy = AWS_SERVICE_READS.slice(0, 23).map((name, i) => grant(200 + i, "acme-audit", name));

  it("counts them in one line, lists them on request, and offers the level in their place", async () => {
    const { calls } = room({ grants: legacy });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });

    const aws = await screen.findByRole("button", { name: /AWS/ });
    expect(aws.textContent).toContain("23 granted");
    await fireEvent.click(aws);
    // Not twenty-three table rows: one line that says where they are.
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText("23 individual permissions granted, listed under Read access.")).not.toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: /acme-audit/ }));

    expect(screen.getByText(/This agent holds 23 individual permissions on this connection\. Requesting full read access replaces them\./)).not.toBeNull();
    expect(radio("Selected areas").checked).toBe(true);
    expect(screen.queryByText("ec2")).toBeNull();
    const toggle = screen.getByRole("button", { name: "Show permissions" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    await fireEvent.click(toggle);
    expect(screen.getByRole("button", { name: "Hide permissions" }).getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("ec2")).not.toBeNull();
    expect(screen.getAllByRole("button", { name: "Revoke now" })).toHaveLength(23);

    // One of them is given up the way a held row always was.
    await fireEvent.click(screen.getAllByRole("button", { name: "Revoke now" })[0]);
    await vi.waitFor(() => expect(sent(calls)).toEqual([{ remove: 200 }]));

    await fireEvent.click(radio("Full read access"));
    expect(action().textContent?.trim()).toBe("Request full read access");
  });

  it("removes them with None, counted, and lists every row for someone who cannot ask", async () => {
    const { calls } = room({ grants: legacy.slice(0, 6) });
    const first = renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();
    await fireEvent.click(radio("None"));
    expect(action().textContent?.trim()).toBe("Remove read access");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(6));
    expect(sent(calls)).toEqual([200, 201, 202, 203, 204, 205].map((id) => ({ remove: id })));
    first.unmount();
    sessionStorage.clear();

    // A reader has no picker, so the table still carries every row.
    room({ grants: legacy.slice(0, 6), can_request: false, can_revoke: false, can_decide: false });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /AWS/ }));
    expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(7);
    expect(screen.queryByRole("group", { name: "Read access" })).toBeNull();
  });
});

describe("Access as levels: a vendor with full read access and no areas", () => {
  it("offers its read permissions under Selected permissions and requests the ones ticked", async () => {
    const { calls } = room();
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /Datadog/ }));

    expect(radio("None").checked).toBe(true);
    expect(screen.queryByRole("radio", { name: "Selected areas" })).toBeNull();
    await fireEvent.click(radio("Selected permissions"));
    const rows = within(screen.getByRole("group", { name: "Selected permissions" }));
    expect(rows.getAllByRole("checkbox")).toHaveLength(12);
    // Issue #474 still holds: a permission no tool uses is greyed with the reason.
    expect(box("SLOs").disabled).toBe(true);
    expect(rows.getAllByText("No tool uses this permission yet")).toHaveLength(3);
    // A vendor with no write permissions has no Write access block.
    expect(screen.queryByRole("group", { name: "Write access" })).toBeNull();

    await fireEvent.click(box("Monitors"));
    await fireEvent.click(box("Dashboards"));
    expect(action().textContent?.trim()).toBe("Request Monitors and Dashboards");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ integration: "datadog", permissions: ["datadog_monitors_read", "datadog_dashboards_read"], note: null });

    // The two now wait for a reviewer, ticked and locked.
    expect(await within(box("Monitors").closest("label") as HTMLElement).findByText("Pending review")).not.toBeNull();
    await vi.waitFor(() => expect(action().textContent?.trim()).toBe("No changes to request"));
    expect(box("Monitors").disabled).toBe(true);

    // More than four are counted, not spelled out.
    for (const name of ["Metrics", "Logs", "APM", "Events", "Hosts"]) await fireEvent.click(box(name));
    expect(action().textContent?.trim()).toBe("Request 5 permissions");
    await fireEvent.click(radio("Full read access"));
    expect(action().textContent?.trim()).toBe("Request full read access");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(2));
    expect(sent(calls)[1]).toEqual({ request: [DATADOG_ALL] });
  });
});

describe("Access as levels: a vendor with no levels", () => {
  it("draws one read permission as one row, by its own label and description", async () => {
    const { calls } = room();
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /Order Desk/ }));

    const readBlock = within(screen.getByRole("group", { name: "Read access" }));
    expect(readBlock.queryAllByRole("radio")).toHaveLength(0);
    expect(readBlock.getAllByRole("checkbox")).toHaveLength(1);
    expect(readBlock.getByText("Call the tools the server marks as read-only")).not.toBeNull();
    // No level here, so the write block does not speak of one.
    const write = within(screen.getByRole("group", { name: "Write access" }));
    expect(write.getByText("Each write permission is requested and reviewed separately and expires.")).not.toBeNull();
    expect(screen.queryByLabelText("Find a permission")).toBeNull();

    await fireEvent.click(box("Use its read tools"));
    expect(action().textContent?.trim()).toBe("Request Use its read tools");
    await fireEvent.click(box("Use every tool"));
    expect(action().textContent?.trim()).toBe("Request Use its read tools and Use every tool");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ integration: "order-desk", permissions: ["mcp_tools_read", "mcp_tools_write"], note: null });
  });

  it("draws GitHub's level step the same way, after its repositories", async () => {
    room({ grants: [grant(5, "github-ledger", "github_repos_read")] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /GitHub/ }));
    await fireEvent.click(await screen.findByRole("button", { name: "Choose the level" }));

    const read = box("Read");
    expect(read.checked).toBe(true);
    expect(within(read.closest("label") as HTMLElement).getByText("Granted")).not.toBeNull();
    expect(box("Review pull requests").checked).toBe(false);
    await fireEvent.click(box("Review pull requests"));
    expect(action().textContent?.trim()).toBe("Request Review pull requests");
    expect(screen.getByRole("button", { name: "Change repositories" })).not.toBeNull();
  });

  it("keeps a read permission no level covers as a row of its own, under the options", async () => {
    const { calls } = room();
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /Google Cloud/ }));
    await fireEvent.click(screen.getByRole("button", { name: /acme-prod/ }));

    expect(radio("None").checked).toBe(true);
    const models = box("Use Vertex AI models");
    expect(models.closest('[role="group"]')).toBeNull();
    await fireEvent.click(models);
    await fireEvent.click(radio("Full read access"));
    expect(action().textContent?.trim()).toBe("Request full read access and Use Vertex AI models");
    await fireEvent.click(action());
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(sent(calls)).toEqual([{ request: ["gcp_all_read", "gcp_vertex_ai_user"] }]);
  });
});

describe("Access as levels: the test double of the room's blocks", () => {
  it("answers what the room answers for the case the API's own test pins", () => {
    // Wire payload: `bab.connection_access`, pinned for this same catalogue,
    // ceiling, grant and request in api/tests/test_wire_shapes.py. The two
    // literals are kept identical by hand, so the component tests above
    // stand on the room's real answer.
    const row = (name: string, label: string | null, description: string, status: string, more: object = {}) => ({
      name, label, description, tier: "read", status, grant_id: null, expires_at: null, included_in: null, ...more,
    });
    const vendor = {
      ...DATADOG,
      groups: [{ name: "Read access", permissions: [
        { name: "datadog_all_read", tier: "read", level: "all", label: "Everything", description: "Every read permission on this connection", covers: ["datadog_monitors_read", "datadog_slos_read"], tool: true },
        { name: "datadog_area_slos_read", tier: "read", level: "area", label: "SLOs", description: "Service level objectives", covers: ["datadog_slos_read"], tool: false },
        { name: "datadog_monitors_read", tier: "read", label: "Monitors", description: "List and read monitors", tool: true },
        { name: "datadog_slos_read", tier: "read", label: null, description: "SLOs", hidden: true, tool: false },
      ] }],
    };
    const acct = { ...DATADOG.accounts[0], ceiling: ["datadog_all_read", "datadog_monitors_read", "datadog_slos_read"] };
    const grants = [grant(1, "datadog", "datadog_slos_read")];
    expect(connectionAccess(vendor, acct, grants, [])).toEqual({
      read: {
        state: "areas",
        all: row("datadog_all_read", "Everything", "Every read permission on this connection", "available"),
        areas: [row("datadog_area_slos_read", "SLOs", "Service level objectives", "no_tool", { covered_by_all: true })],
        areas_kind: "areas",
        other: [row("datadog_monitors_read", "Monitors", "List and read monitors", "available")],
        individual: [{ name: "datadog_slos_read", label: null, tier: "read", grant_id: 1, expires_at: null }],
      },
      write: [],
    });
    expect(connectionAccess(vendor, acct, grants, [request(2, "datadog", ["datadog_all_read"])])?.read.state).toBe("all");
    expect(connectionAccess(vendor, acct, [grant(3, "datadog", "datadog_all_read")], [])?.read.other[0]).toEqual(
      row("datadog_monitors_read", "Monitors", "List and read monitors", "included", { included_in: "datadog_all_read" }),
    );
  });
});

describe("Access as levels: an earlier permission service", () => {
  it("draws the earlier list when the catalogue carries no level fields", async () => {
    // Every level field stripped, as a permission service without levels answers.
    const plain = (v: typeof AWS) => ({
      ...v,
      groups: v.groups.map((g) => ({
        ...g,
        permissions: g.permissions.filter((p) => !p.level).map(({ level: _l, covers: _c, hidden: _h, ...p }) => p),
      })),
    });
    room({ vendors: [plain(AWS), plain(DATADOG), plain(MCP_SERVER), plain(GCP), plain(GITHUB)] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await openAws();

    expect(screen.getByLabelText("Find a permission")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Confirm request" })).not.toBeNull();
    expect(screen.getByText("0 selected")).not.toBeNull();
    // The list says a row's state in the same words the blocks do.
    expect(screen.getAllByText("Not permitted on this connection").length).toBeGreaterThan(0);
    expect(screen.getByLabelText(/ec2/)).not.toBeNull();
    expect(screen.queryByRole("group", { name: "Read access" })).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    // A vendor with one read permission keeps the list too.
    await fireEvent.click(screen.getByRole("button", { name: /Order Desk/ }));
    expect(screen.getByLabelText("Find a permission")).not.toBeNull();
    expect(screen.getByLabelText(/Use its read tools/)).not.toBeNull();
  });
});

describe("Write access held for exactly what it is for", () => {
  const WIDE = scopedRequest(31, {
    said: "Change cells of any sheet in every spreadsheet the agent can edit", days: 30,
    flags: [{ dimension: "spreadsheet", sentence: "no spreadsheet named: this request is for every spreadsheet the agent can edit" }],
  });
  const HELD = {
    vendors: [GWORKSPACE],
    grants: [
      grant(20, "gworkspace", "gworkspace_files_read"),
      scopedGrant(21, { granted_by: "reviewer@example.com", created_at: "2026-12-10T10:00:00Z", expires_at: "2027-03-10T10:00:00Z", days: 90 }),
      grant(22, "gworkspace", FILES_WRITE, { tier: "mutate", granted_by: "reviewer@example.com", created_at: "2026-11-02T10:00:00Z", expires_at: "2027-01-10T09:00:00Z" }),
    ],
    pending: [WIDE],
  };
  const lines = () => [...document.querySelectorAll(".changes__row")].map((row) => [
    row.querySelector(".changes__said")?.textContent, row.querySelector(".changes__meta")?.textContent,
  ]);

  it("lists approved and waiting changes in the service's words, and offers no tick for one", async () => {
    room(HELD);
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /Google Workspace/ }));

    const section = within(screen.getByRole("region", { name: "Approved changes" }));
    expect(lines()).toEqual([
      ["Change cells of Totals!A1:D50 in Budget 2027",
       `Approved by reviewer@example.com, ${whenDate("2026-12-10T10:00:00Z")}. Ends ${whenDate("2027-03-10T10:00:00Z")}.`],
      // Granted whole before changes were asked for this way: said so, never widened, still revocable.
      ["Approved before scoped changes: Change shared files",
       `Approved by reviewer@example.com, ${whenDate("2026-11-02T10:00:00Z")}. Ends ${whenDate("2027-01-10T09:00:00Z")}.`],
      ["Change cells of any sheet in every spreadsheet the agent can edit",
       `Waiting for review. Asked by owner@example.com, ${whenDate("2026-12-02T10:00:00Z")}. 30 days. Wider than suggested: no spreadsheet named.`],
    ]);
    expect(section.getAllByRole("button", { name: "Revoke now" })).toHaveLength(2);
    expect(section.getByText("Changes are requested through an assistant connected to this room.", { exact: false })).not.toBeNull();
    expect(section.getByRole("link", { name: "Connect your assistant" }).getAttribute("href")).toBe("#/getting-started/from-your-own-assistant");

    // The table keeps the read permission alone: no change and no request for one is a row of it.
    const table = within(screen.getByRole("table"));
    expect(table.getAllByRole("row")).toHaveLength(2);
    expect(table.getByText("Read shared files")).not.toBeNull();
    // Nothing to tick for write access: the one box is the read permission, and there is no Write access block.
    expect(screen.getAllByRole("checkbox").map((b) => document.getElementById(b.getAttribute("aria-labelledby") ?? "")?.textContent)).toEqual(["Read shared files"]);
    expect(screen.queryByRole("group", { name: "Write access" })).toBeNull();
    expect(screen.queryByText("Change cells in a Sheet")).toBeNull();
    expect(screen.queryByText(SHEET_WRITE)).toBeNull();
  });

  it("revokes a change through the route every grant is removed by", async () => {
    const { calls } = room(HELD);
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /Google Workspace/ }));
    await fireEvent.click(within(screen.getByRole("region", { name: "Approved changes" })).getAllByRole("button", { name: "Revoke now" })[1]);
    await vi.waitFor(() => expect(lines()).toHaveLength(2));
    expect(sent(calls)).toEqual([{ remove: 22 }]);
  });

  it("says where a change is asked for at a vendor that takes one, and nothing at a vendor that takes none", async () => {
    room({ vendors: [GWORKSPACE, DATADOG] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await fireEvent.click(await screen.findByRole("button", { name: /Google Workspace/ }));
    expect(within(screen.getByRole("region", { name: "Approved changes" })).getByText("None.")).not.toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: /Datadog/ }));
    expect(screen.queryByRole("region", { name: "Approved changes" })).toBeNull();
  });
});
