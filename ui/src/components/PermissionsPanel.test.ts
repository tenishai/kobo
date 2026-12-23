// @vitest-environment jsdom
// What this agent can reach: one closed row per vendor with its logo and one
// line on where things stand, or its last failed attempt; a row opens on
// click, one at a time, from a link's `?vendor=` or from the session's
// memory.
//
// Wire payload (the room's access routes, as the Access tab reads and sends
// them) and the words a person acts on. Read is one choice of two for each
// connection, Off or Full read: Full read is one
// `PUT /api/agents/{name}/access/read`, Off is one `DELETE` of the same, and
// the option marked is the room's `read_access`. A read permission the
// choice does not stand for is never listed to tick: it is asked for through
// an assistant. Write is asked for: a vendor that still offers write
// permissions lists them apart (`POST /api/agents/{name}/access/requests`), and
// a vendor whose write is asked for one change at a time lists what is
// approved and what waits, with nothing to tick. Which of the two is the
// connection's own setting (`write_by`), and a connection whose whole offer
// is one read and one write permission is one choice of three (`read_write`).
//
// GitHub is one choice of three with one button: Off, Selected repositories
// or Every repository. The button saves the agent's repository set
// (`PUT /api/agents/{name}/github/repositories`) and then asks for read on
// the set (the child integration), never on the connection. The repository
// list draws the selected ones, then the best matches for the typed query,
// never every repository the room sees.
import { fireEvent, screen, within } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import PermissionsPanel from "./PermissionsPanel.svelte";
import { whenDate } from "../lib/time";
import {
  AWS, DATADOG, FILES_WRITE, GCP, GITHUB, GWORKSPACE, MCP_SERVER, answer, grant, readAccess, readWrite, scopedGrant, scopedRequest, standing, writeRow,
  type AccessAnswer,
} from "../test-utils/accessFixtures";
import { renderWithClient } from "../test-utils/render";

type Call = { method: string; path: string; body: unknown };
type Reply = { status?: number; body: unknown };

const REPOSITORIES = {
  available: true,
  repositories: [
    { full_name: "acme-eng/ledger", private: true, default_branch: "main" },
    { full_name: "acme-eng/billing", private: true, default_branch: "main" },
    { full_name: "acme-eng/website", private: false, default_branch: "main" },
  ],
  selected: [] as string[],
  note: null,
  total: 3,
};

/** A room that answers the access routes from `state` and keeps every call
 * that changes something. `on` says what a call does to the room, so the
 * next read answers as the room would. */
function room(
  start: Partial<AccessAnswer>,
  more: { repositories?: unknown; on?: (call: Call, state: AccessAnswer) => Reply | void } = {},
): { calls: Call[]; state: AccessAnswer; repositories: { now: unknown } } {
  const state = answer(start);
  const calls: Call[] = [];
  const repositories = { now: more.repositories ?? REPOSITORIES };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://room.example");
      const method = init?.method ?? "GET";
      const json = (reply: Reply) => new Response(JSON.stringify(reply.body), { status: reply.status ?? 200, headers: { "Content-Type": "application/json" } });
      if (method === "GET" && url.pathname === "/api/agents/ledger/access") return json({ body: state });
      if (method === "GET" && url.pathname.endsWith("/github/repositories")) return json({ body: repositories.now });
      if (method === "GET" && url.pathname === "/api/whoami") {
        return json({ body: { email: "ops@example.com", operator: true, admin_panel: true, groups: [], groups_unavailable: false } });
      }
      if (method !== "GET") {
        const body = init?.body ? JSON.parse(String(init.body)) : Object.fromEntries(url.searchParams);
        const call = { method, path: url.pathname, body };
        calls.push(call);
        return json(more.on?.(call, state) ?? { body: { changed: true, requested: [], revoked: [], status: "pending" } });
      }
      throw new Error(`unstubbed fetch: ${method} ${url.pathname}`);
    }),
  );
  return { calls, state, repositories };
}

const READ = "/api/agents/ledger/access/read";
const COVERS = "Monitors, dashboards, metrics and logs. Nothing is changed in Datadog.";
const datadog = (read = readAccess("off", { covers: COVERS, asks: ["datadog_all_read"] })) => standing(DATADOG, { read });
const HELD_READ = [{ grant_id: 5, name: "datadog_all_read", label: "Everything", expires_at: null, granted_by: "admin@example.com" }];

/** The rows in the order drawn, by their labels. */
function rowLabels(): string[] {
  return Array.from(document.querySelectorAll("section[aria-label]")).map((s) => s.getAttribute("aria-label") ?? "");
}
function expanded(name: RegExp): string | null {
  return screen.getByRole("button", { name }).getAttribute("aria-expanded");
}
async function open(name: RegExp): Promise<void> {
  await fireEvent.click(await screen.findByRole("button", { name }));
}
/** One of a connection's two read options, by its word. */
const readOption = (where: string, word: "Off" | "Full read") =>
  within(screen.getByRole("group", { name: `Read-only access on ${where}` })).getByRole("radio", { name: word }) as HTMLInputElement;

afterEach(() => {
  vi.unstubAllGlobals();
  // The row last opened is remembered for the session; no test inherits another's.
  sessionStorage.clear();
  window.location.hash = "";
});

describe("Read access is one choice of two for each connection", () => {
  it("asks for full read with one call, then reads In review until a reviewer decides", async () => {
    const { calls } = room({ vendors: [datadog()] }, {
      on: (_, state) => {
        state.vendors = [datadog(readAccess("waiting", { covers: COVERS }))];
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Datadog/);

    // Two options and no switch, Off marked, and one line that says what a pick does.
    // What read only includes is the catalogue's own words, behind a click. Nothing to tick.
    expect(readOption("Datadog", "Off").checked).toBe(true);
    expect(readOption("Datadog", "Full read").checked).toBe(false);
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.getByText("Choose Full read to request read-only access. A reviewer approves it.")).not.toBeNull();
    expect(screen.getByText(COVERS).closest("details")?.querySelector("summary")?.textContent).toBe("What read only includes");
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(screen.queryByText("Monitors")).toBeNull();

    await fireEvent.click(readOption("Datadog", "Full read"));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "PUT", path: READ, body: { connection: "datadog" } }]));

    // The request waits: the row says so, what is held stays marked, and both options are held.
    expect(await screen.findByText("In review")).not.toBeNull();
    expect(screen.getByText(`Waiting for review. Asked by owner@example.com, ${whenDate("2026-12-02T10:00:00Z")}.`)).not.toBeNull();
    expect(readOption("Datadog", "Off").checked).toBe(true);
    expect(readOption("Datadog", "Full read").checked).toBe(false);
    expect(readOption("Datadog", "Full read").disabled).toBe(true);
    expect(screen.getByRole("button", { name: /Datadog/ }).textContent).toContain("Read access waiting for review");
    // The room did not say this person may take the request back (an older permission service): nothing is offered.
    expect(screen.queryByRole("button", { name: "Take back" })).toBeNull();
  });

  it("takes a waiting read request back with one call, and the choice is open again", async () => {
    const waiting = readAccess("waiting", { covers: COVERS, requests: [{ id: 14, requested_by: "owner@example.com" }], can_take_back: true });
    const { calls } = room({ vendors: [datadog(waiting)] }, {
      on: (_, state) => {
        state.vendors = [datadog()];
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Datadog/);

    expect(screen.getByText("In review")).not.toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Take back" }));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "POST", path: "/api/agents/ledger/access/requests/14/withdraw", body: {} }]));
    await vi.waitFor(() => expect(screen.queryByRole("button", { name: "Take back" })).toBeNull());
    expect(screen.queryByText("In review")).toBeNull();
    expect(readOption("Datadog", "Full read").disabled).toBe(false);
  });

  it("turns read off with one call", async () => {
    const { calls } = room({ vendors: [datadog(readAccess("on", { covers: COVERS, held: HELD_READ }))] }, {
      on: (_, state) => {
        state.vendors = [datadog()];
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Datadog/);
    expect(readOption("Datadog", "Full read").checked).toBe(true);
    expect(screen.getByRole("button", { name: /Datadog/ }).textContent).toContain("Read access on");

    await fireEvent.click(readOption("Datadog", "Off"));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "DELETE", path: READ, body: { connection: "datadog" } }]));
    await vi.waitFor(() => expect(readOption("Datadog", "Off").checked).toBe(true));
    expect(screen.getByRole("button", { name: /Datadog/ }).textContent).toContain("No access");
  });

  it("says read held for one part with neither option marked: Full read asks for the rest, Off takes it back", async () => {
    const part = readAccess("part", { covers: COVERS, part: ["Monitors", "Logs"], asks: ["datadog_all_read"], held: HELD_READ });
    const { calls } = room({ vendors: [datadog(part)] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Datadog/);

    expect(screen.getByText("Read only for part: Monitors and Logs.", { exact: false })).not.toBeNull();
    expect(screen.getByText("Part")).not.toBeNull();
    expect(readOption("Datadog", "Off").checked).toBe(false);
    expect(readOption("Datadog", "Full read").checked).toBe(false);
    expect(screen.getByRole("button", { name: /Datadog/ }).textContent).toContain("Read access to part");
    await fireEvent.click(readOption("Datadog", "Full read"));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "PUT", path: READ, body: { connection: "datadog" } }]));
    await vi.waitFor(() => expect(readOption("Datadog", "Off").disabled).toBe(false));
    await fireEvent.click(readOption("Datadog", "Off"));
    await vi.waitFor(() => expect(calls[1]).toEqual({ method: "DELETE", path: READ, body: { connection: "datadog" } }));
  });

  it("draws the two options for each connected account of a cloud, named for it", async () => {
    const second = { ...AWS.accounts[0], id: "acme-data", name: "acme-data", account_id: "222222222222" };
    const unconnected = { ...AWS.accounts[0], id: "acme-lab", name: "acme-lab", connected: false, ceiling: [] };
    const aws = standing({ ...AWS, accounts: [AWS.accounts[0], second, unconnected] }, {
      read: { "acme-audit": readAccess("on", { covers: "Configuration and status of every service in this account." }) },
    });
    const { calls } = room({ vendors: [aws] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/AWS/);

    expect(screen.getAllByRole("radio", { name: "Full read" })).toHaveLength(2);
    expect(readOption("acme-audit", "Full read").checked).toBe(true);
    expect(readOption("acme-data", "Off").checked).toBe(true);
    // What read covers is said once for the vendor, not on every account.
    expect(screen.getAllByText("Configuration and status of every service in this account.")).toHaveLength(1);
    expect(screen.getByRole("button", { name: /AWS/ }).textContent).toContain("Read access on in 1 of 2 accounts");
    await fireEvent.click(readOption("acme-data", "Full read"));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "PUT", path: READ, body: { connection: "acme-data" } }]));
  });

  it("holds both options for someone who may not ask, and where there is nothing to ask for", async () => {
    room({ vendors: [datadog()], can_request: false, can_revoke: false });
    const reader = renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Datadog/);
    expect(readOption("Datadog", "Full read").disabled).toBe(true);
    reader.unmount();

    room({ vendors: [datadog(readAccess("off", { asks: [], why_not: "This connection allows no read access." }))] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    expect(await screen.findByText("This connection allows no read access.")).not.toBeNull();
    expect(readOption("Datadog", "Full read").disabled).toBe(true);
  });
});

describe("Read means read", () => {
  it("lists no read-tier permission the choice does not cover to tick: it is asked for through an assistant", async () => {
    const models = "gcp_vertex_ai_user";
    const gcp = standing(GCP, {
      read: readAccess("on", { covers: "Configuration and status of every service in this project. Never the data stored in them." }),
      other: [writeRow(GCP, models)],
    });
    const { calls } = room({ vendors: [gcp] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Cloud/);

    expect(screen.queryByRole("region", { name: "Other permissions" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Use Vertex AI models" })).toBeNull();
    // One section says how: the steps, and a sentence that asks for what read only does not cover.
    const more = within(screen.getByRole("region", { name: "Write and other access" }));
    expect(more.getByText(/Use it for write access, and for any read access the choice above does not cover\./)).not.toBeNull();
    expect(more.getByText(/Use the kobo tools to request access for the agent ledger on Google Cloud, beyond its read-only access\./)).not.toBeNull();
    expect(screen.queryByRole("region", { name: "Write permissions" })).toBeNull();
    expect(calls).toEqual([]);
  });

  it("lists one the agent holds with Revoke now, and counts it apart from read access on the row", async () => {
    const models = "gcp_vertex_ai_user";
    const held = grant(12, "acme-prod", models);
    room({ vendors: [standing(GCP, { read: readAccess("off"), other: [writeRow(GCP, models, "granted", { grant_id: 12 })] })], grants: [held] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    const row = await screen.findByRole("button", { name: /Google Cloud/ });
    expect(row.textContent).toContain("1 other permission");
    expect(row.textContent).not.toContain("Read access");
    await fireEvent.click(row);
    const more = within(screen.getByRole("region", { name: "Write and other access" }));
    expect(within(more.getByRole("table")).getByText("Use Vertex AI models")).not.toBeNull();
    expect(more.getByRole("button", { name: "Revoke now" })).not.toBeNull();
    expect(more.queryByText("None yet.")).toBeNull();
    expect(readOption("acme-prod", "Off").checked).toBe(true);
  });
});

describe("Write access is asked for", () => {
  it("lists the write permissions a vendor still offers apart from read, and requests the ones ticked", async () => {
    const aws = standing(AWS, {
      read: readAccess("on"),
      write: [writeRow(AWS, "aws_ecs_update_service"), writeRow(AWS, "aws_ecs_delete_service", "not_permitted")],
    });
    const { calls } = room({
      vendors: [aws, datadog()],
      grants: [grant(8, "acme-audit", "aws_ecs_update_service", { tier: "mutate", expires_at: "2099-01-01T00:00:00Z" })],
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/AWS/);

    const write = within(screen.getByRole("region", { name: "Write permissions" }));
    expect(write.getByText("Tick what the agent needs and send the request. A reviewer approves it.")).not.toBeNull();
    // What is held whole is a row with Revoke now; the read permissions are no row of it.
    expect(within(write.getByRole("table")).getAllByRole("row")).toHaveLength(2);
    expect(write.getByRole("button", { name: "Revoke now" })).not.toBeNull();
    expect((write.getByRole("checkbox", { name: "Delete an ECS service" }) as HTMLInputElement).disabled).toBe(true);
    expect(write.getByText("Not permitted on this connection")).not.toBeNull();
    await fireEvent.click(write.getByRole("checkbox", { name: "Update an ECS service" }));
    await fireEvent.click(write.getByRole("button", { name: "Request Update an ECS service" }));
    await vi.waitFor(() => expect(calls).toEqual([{
      method: "POST", path: "/api/agents/ledger/access/requests",
      body: { integration: "acme-audit", permissions: ["aws_ecs_update_service"], note: null },
    }]));
    expect(screen.getByRole("button", { name: /AWS/ }).textContent).toContain("Read access on, 1 write permission");

    // A vendor with no write permission has no such block, and no assistant section or Approved changes either.
    await open(/Datadog/);
    expect(screen.queryByRole("region", { name: "Write permissions" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Write and other access" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Approved changes" })).toBeNull();
  });

  const WIDE = scopedRequest(31, {
    said: "Change cells of any sheet in every spreadsheet the agent can edit", days: 30,
    flags: [{ dimension: "spreadsheet", sentence: "no spreadsheet named: this request is for every spreadsheet the agent can edit" }],
  });
  const HELD = {
    grants: [
      grant(20, "gworkspace", "gworkspace_files_read"),
      scopedGrant(21, {
        granted_by: "reviewer@example.com", created_at: "2026-12-10T10:00:00Z", expires_at: "2027-03-10T10:00:00Z", days: 90,
        opens: [{ service: "sheets", method: "PUT", path: "spreadsheets/1Budget/values/{text}", text: ["Totals!A1:D50"], about: "Write values into a range of a sheet." }],
      }),
      grant(22, "gworkspace", FILES_WRITE, { tier: "mutate", granted_by: "reviewer@example.com", created_at: "2026-11-02T10:00:00Z", expires_at: "2027-01-10T09:00:00Z" }),
    ],
    pending: [WIDE],
  };
  const workspace = () => standing(GWORKSPACE, { read: readAccess("on", { covers: "Read the Drive files, Docs, Sheets and Slides shared with the agent" }), ...HELD });
  const lines = () => [...document.querySelectorAll(".changes__row")].map((row) => [
    row.querySelector(".changes__said")?.textContent, row.querySelector(".changes__meta")?.textContent,
  ]);

  it("lists approved and waiting changes in the service's words, with what each opens and nothing to tick", async () => {
    room({ vendors: [workspace()], ...HELD });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Workspace/);

    const section = within(screen.getByRole("region", { name: "Write and other access" }));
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
    // A waiting change the room does not say this person may take back offers nothing.
    expect(section.queryByRole("button", { name: "Take back" })).toBeNull();
    // How to ask is three steps: connect, paste one sentence that names the agent and the vendor, a reviewer approves.
    expect(section.getByText("Requested through your assistant, one request at a time, so the agent gets exactly what it needs. Use it for write access, and for any read access the choice above does not cover.")).not.toBeNull();
    expect(section.getByRole("link", { name: "How to connect" }).getAttribute("href")).toBe("#/getting-started/from-your-own-assistant");
    expect(section.getByText("Use the kobo tools to request access for the agent ledger on Google Workspace, beyond its read-only access. Ask me what it needs to read or change and where, then file the narrowest request for review.")).not.toBeNull();
    expect(section.getByRole("button", { name: "Copy" })).not.toBeNull();
    expect(section.getByText("A reviewer approves it. It then shows here.")).not.toBeNull();
    // What a change opens is the service's own list, behind a click.
    expect(section.getAllByText("What it opens")).toHaveLength(2);
    expect(section.getByText("PUT sheets/spreadsheets/1Budget/values/{text}")).not.toBeNull();

    // Write access is nothing to tick here: no box, no table of permissions, no write block.
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("region", { name: "Write permissions" })).toBeNull();
    expect(screen.queryByText("Change cells in a Sheet")).toBeNull();
    expect(screen.getByRole("button", { name: /Google Workspace/ }).textContent).toContain("Read access on, 2 approved changes, 1 waiting for review");
  });

  it("says beside a change what this room does not open of it, and nothing when all of it opens", async () => {
    const why = "It writes words a person reads, and the room opens it only where the permission service signs them.";
    const part = workspace();
    part.accounts[0].approved_changes![0].reach = { held: true, notes: [], closed: [{ tool: "create_pull_request", why }] };
    part.accounts[0].approved_changes![1].reach = { held: true, notes: [], closed: [] };
    room({ vendors: [part], ...HELD });
    const first = renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Workspace/);
    // One line beside the one change, the reason behind a click; the change that opens whole says nothing.
    expect(screen.getAllByRole("note")).toHaveLength(1);
    expect(screen.getByText("Not open in this room yet: create_pull_request.")).not.toBeNull();
    expect(screen.getByText(why).closest("details")?.querySelector("summary")?.textContent).toBe("Why");
    first.unmount();

    // A room that cannot hold a change to its scope there: the vendor says why once, each change says it is not open.
    const note = "This room does not send its tool calls through the permission service. A change approved here opens no tool until a room admin sets that up.";
    const none = workspace();
    none.accounts[0].change_reach = { ask_on: "gworkspace", held: false, closed: [], notes: [note] };
    for (const c of [...none.accounts[0].approved_changes!, ...none.accounts[0].pending_changes!]) c.reach = { held: false, closed: [], notes: [note] };
    room({ vendors: [none], ...HELD });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await screen.findByRole("region", { name: "Write and other access" });
    expect(screen.getAllByText(note)).toHaveLength(1);
    expect(screen.getAllByText("Not open in this room yet.")).toHaveLength(3);
  });

  it("takes a waiting change back with one call where the room says this person may, and labels a custom change", async () => {
    const mine = workspace();
    Object.assign(mine.accounts[0].pending_changes![0], { can_take_back: true, custom: true });
    const { calls } = room({ vendors: [mine], ...HELD }, {
      on: (_, state) => {
        const after = workspace();
        after.accounts[0].pending_changes = [];
        state.vendors = [after];
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Workspace/);

    const section = within(screen.getByRole("region", { name: "Write and other access" }));
    // The label is the row's own word, beside the change it is on and nowhere else.
    expect(section.getAllByText("Custom change")).toHaveLength(1);
    expect(section.getByText("Custom change").closest(".changes__row")?.querySelector(".changes__said")?.textContent).toBe(WIDE.said);
    await fireEvent.click(section.getByRole("button", { name: "Take back" }));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "POST", path: "/api/agents/ledger/access/requests/31/withdraw", body: {} }]));
    await vi.waitFor(() => expect(lines()).toHaveLength(2));
    expect(section.queryByRole("button", { name: "Take back" })).toBeNull();
  });

  it("revokes a change through the route every grant is removed by", async () => {
    const { calls } = room({ vendors: [workspace()], ...HELD });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Workspace/);
    await fireEvent.click(within(screen.getByRole("region", { name: "Write and other access" })).getAllByRole("button", { name: "Revoke now" })[1]);
    await vi.waitFor(() => expect(calls).toEqual([{ method: "DELETE", path: "/api/agents/ledger/access/grants/22", body: {} }]));
  });
});

describe("Write is chosen on the tab or asked for through an assistant, as the connection says", () => {
  it("lists a vendor's write permissions again where its connection says so, and says a narrower change is still there", async () => {
    // The connection's write is chosen here: the whole write permission is a row to tick,
    // the changes it holds stay listed, and one line says a change is the narrower way.
    const held = { grants: [grant(20, "gworkspace", "gworkspace_files_read"), scopedGrant(21)], pending: [] };
    const workspace = standing(GWORKSPACE, { read: readAccess("on"), write: [writeRow(GWORKSPACE, FILES_WRITE)], ...held });
    workspace.accounts[0].write_by = "choice";
    const { calls } = room({ vendors: [workspace], ...held });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Workspace/);

    const write = within(screen.getByRole("region", { name: "Write permissions" }));
    await fireEvent.click(write.getByRole("checkbox", { name: "Change shared files" }));
    await fireEvent.click(write.getByRole("button", { name: "Request Change shared files" }));
    await vi.waitFor(() => expect(calls).toEqual([{
      method: "POST", path: "/api/agents/ledger/access/requests",
      body: { integration: "gworkspace", permissions: [FILES_WRITE], note: null },
    }]));
    const changes = within(screen.getByRole("region", { name: "Approved changes" }));
    expect(changes.getByText("Change cells of Totals!A1:D50 in Budget 2027")).not.toBeNull();
    // The narrower way is one line that opens to the same steps; it is not the vendor's own section.
    expect(changes.getByText("Request one exact change through your assistant").closest("details")?.textContent).toContain("Use the kobo tools to request access for the agent ledger on Google Workspace, beyond its read-only access.");
    expect(screen.queryByRole("region", { name: "Write and other access" })).toBeNull();
  });

  const SERVER_READ = "Call the tools the server marks as read-only";
  const server = (choice: Parameters<typeof readWrite>[2], read = readAccess("off", { asks: ["mcp_tools_read"], covers: SERVER_READ })) =>
    standing(MCP_SERVER, { read, choice });
  const option = (name: string) => screen.getByRole("radio", { name: new RegExp(`^${name}`) }) as HTMLInputElement;

  it("draws a connected MCP server as No access, Read only, Read and write, and files one request for what is picked", async () => {
    const { calls } = room({ vendors: [server({})] }, {
      on: (call, state) => {
        if (call.path.endsWith("/withdraw")) state.vendors = [server({})];
        else if (call.method === "POST") state.vendors = [server({ waiting: "read_write", status: "pending", requests: [{ id: 41, requested_by: "owner@example.com" }], can_take_back: true })];
        return { body: { id: 41, status: call.path.endsWith("/withdraw") ? "withdrawn" : "pending" } };
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Order Desk/);

    // Three options and no switch, each with what it gives in the catalogue's words.
    expect(screen.getByRole("button", { name: /Order Desk/ }).textContent).toContain("No access");
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByRole("region", { name: "Write permissions" })).toBeNull();
    expect(screen.getAllByRole("radio").map((r) => (r as HTMLInputElement).checked)).toEqual([true, false, false]);
    expect(screen.getByText(SERVER_READ)).not.toBeNull();
    expect(screen.getByText("Call every tool the server offers, the ones that change things included")).not.toBeNull();

    // Read and write is one request for both permissions, on the connection.
    await fireEvent.click(option("Read and write"));
    await vi.waitFor(() => expect(calls).toEqual([{
      method: "POST", path: "/api/agents/ledger/access/requests",
      body: { integration: "order-desk", permissions: ["mcp_tools_read", "mcp_tools_write"], note: null },
    }]));
    // It waits: what is held is still marked, the option asked for says so, and nothing more is asked.
    await screen.findByText("Waiting for review");
    expect(option("No access").checked).toBe(true);
    expect(option("Read only").disabled).toBe(true);
    expect(option("Read and write").disabled).toBe(true);
    expect(screen.getByRole("button", { name: /Order Desk/ }).textContent).toContain("1 waiting for review");
    expect(screen.getByText(/Asked by owner@example\.com/)).not.toBeNull();

    // Take back is one call, and the choice is open again.
    await fireEvent.click(screen.getByRole("button", { name: "Take back" }));
    await vi.waitFor(() => expect(calls[1]).toEqual({ method: "POST", path: "/api/agents/ledger/access/requests/41/withdraw", body: {} }));
    await vi.waitFor(() => expect(screen.queryByText("Waiting for review")).toBeNull());
    expect(option("Read only").disabled).toBe(false);

    // Read only is the read choice's own request.
    await fireEvent.click(option("Read only"));
    await vi.waitFor(() => expect(calls[2]).toEqual({ method: "PUT", path: READ, body: { connection: "order-desk" } }));
  });

  it("goes down with no review: Read only revokes the write permission, No access takes back both", async () => {
    const both = () => server({ held: "read_write", status: "granted", grant_id: 9, expires_at: "2027-01-20T10:00:00Z" }, readAccess("on", { covers: SERVER_READ }));
    const { calls } = room({ vendors: [both()], grants: [grant(8, "order-desk", "mcp_tools_read"), grant(9, "order-desk", "mcp_tools_write", { tier: "mutate" })] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Order Desk/);

    expect(screen.getByRole("button", { name: /Order Desk/ }).textContent).toContain("Read and write");
    expect(option("Read and write").checked).toBe(true);
    expect(screen.getByText(`Write access ends ${whenDate("2027-01-20T10:00:00Z")}.`)).not.toBeNull();
    await fireEvent.click(option("Read only"));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "DELETE", path: "/api/agents/ledger/access/grants/9", body: {} }]));
    await fireEvent.click(option("No access"));
    await vi.waitFor(() => expect(calls.slice(1)).toEqual([
      { method: "DELETE", path: READ, body: { connection: "order-desk" } },
      { method: "DELETE", path: "/api/agents/ledger/access/grants/9", body: {} },
    ]));
  });
});

describe("The rows", () => {
  const some = () => ({ vendors: [standing(AWS), datadog(readAccess("on", { held: HELD_READ })), standing(MCP_SERVER)] });

  it("draws every vendor as a closed row with its one line, the busy ones first, and opens one at a time", async () => {
    room(some());
    renderWithClient(PermissionsPanel, { agentName: "ledger" });

    const row = await screen.findByRole("button", { name: /Datadog/ });
    expect(row.querySelector(".vendor-mark")).not.toBeNull();
    // Closed: no option drawn, each row with its summary and its action. Read held sorts a vendor first.
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
    expect(document.querySelectorAll('[aria-expanded="true"]')).toHaveLength(0);
    expect(row.textContent).toContain("Read access on");
    expect(row.textContent).toContain("Manage");
    expect(screen.getByRole("button", { name: /AWS/ }).textContent).toContain("No access");
    // An MCP server goes by the name its admin gave it; the note says what it is.
    expect(screen.getByRole("button", { name: /Order Desk/ }).textContent).toContain("MCP server");
    expect(rowLabels()).toEqual(["Datadog", "AWS", "Order Desk"]);

    await open(/AWS/);
    expect(expanded(/AWS/)).toBe("true");
    await fireEvent.click(row);
    expect(expanded(/Datadog/)).toBe("true");
    expect(expanded(/AWS/)).toBe("false");
    await fireEvent.click(row);
    expect(document.querySelectorAll('[aria-expanded="true"]')).toHaveLength(0);
  });

  it("opens the row a link names and drops the query from the hash, and keeps the row last opened for the session", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    window.location.hash = "#/agents/ledger/access?vendor=datadog";
    room(some());
    const first = renderWithClient(PermissionsPanel, { agentName: "ledger" });

    expect(await screen.findByRole("group", { name: "Read-only access on Datadog" })).not.toBeNull();
    expect(expanded(/AWS/)).toBe("false");
    await vi.waitFor(() => expect(scroll).toHaveBeenCalled());
    expect(window.location.hash).toBe("#/agents/ledger/access");
    first.unmount();

    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    expect(await screen.findByRole("group", { name: "Read-only access on Datadog" })).not.toBeNull();
  });

  it("says the last failed attempt on the row, trimmed, with the whole reason on hover", async () => {
    // The agent only says its credential did not resolve; the owner reads the
    // permission service's reason here. The route drops a failure a newer
    // lease cleared, so this panel reads one route and nothing else.
    const reason = "The vendor answered 422 for the narrowed token: the installation does not allow pull requests write. Ask a room admin to widen the app.";
    const twelveMinutesAgo = new Date(Date.now() - 12 * 60_000).toISOString();
    room({ vendors: [{ ...datadog(), last_failure: null }, { ...standing(AWS), last_failure: { at: twelveMinutesAgo, kind: "lease.failed", reason } }] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });

    const aws = await screen.findByRole("button", { name: /AWS/ });
    const line = aws.querySelector(".row__summary") as HTMLElement;
    expect(line.textContent?.trim()).toBe(
      "Last attempt failed 12 min ago: The vendor answered 422 for the narrowed token: the installation does not allow pull requests write.",
    );
    expect(line.getAttribute("title")).toBe(reason);
    expect(line.className).toContain("row__summary--warn");
    // A vendor with a failure has something to look at: it sorts first.
    expect(rowLabels()).toEqual(["AWS", "Datadog"]);
    expect(vi.mocked(fetch).mock.calls.every(([url]) => String(url).includes("/access"))).toBe(true);
  });

  it("lists only the vendors the room is connected to, and says where an admin adds one when there are none", async () => {
    // An owner can do nothing with an unconnected vendor, so it is not a row.
    const unconnected = { ...DATADOG, connected: false, accounts: [{ ...DATADOG.accounts[0], connected: false }] };
    room({ vendors: [unconnected, standing(AWS)] });
    const first = renderWithClient(PermissionsPanel, { agentName: "ledger" });
    expect(await screen.findByRole("button", { name: /AWS/ })).not.toBeNull();
    expect(screen.queryByRole("button", { name: /Datadog/ })).toBeNull();
    first.unmount();

    room({ vendors: [unconnected] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    expect(await screen.findByText(/No vendors are connected yet/)).not.toBeNull();
    // The word Integrations is the link into the admin panel for someone who may open it.
    expect((await screen.findByRole("link", { name: "Integrations" })).getAttribute("href")).toBe("#/admin/integrations");
  });

  it("shows the agent's own Google address to share with, once it holds Google Workspace", async () => {
    const address = "agent-ledger@room-project.iam.gserviceaccount.com";
    room({ vendors: [{ ...standing(GWORKSPACE), address }] });
    const before = renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/Google Workspace/);
    expect(screen.queryByText(/Share a file, folder or shared drive/)).toBeNull();
    before.unmount();

    room({ vendors: [{ ...standing(GWORKSPACE, { read: readAccess("on") }), address }], grants: [grant(9, "gworkspace", "gworkspace_files_read")] });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    expect(await screen.findByText(address)).not.toBeNull();
    expect(screen.getByText(/Share a file, folder or shared drive with this address/)).not.toBeNull();
    expect(within(screen.getByText(/Share a file, folder or shared drive with this address/).closest("p")!).getByRole("button", { name: "Copy" })).not.toBeNull();
  });

  it("says a connected agent is waiting on a merge the room could not make", async () => {
    // An agent that runs its team's own code reaches the gateway only once
    // its repository carries the room's wiring; a granted permission that
    // silently does nothing was the alternative.
    const pull = "https://github.com/acme-eng/ledger/pull/9";
    room({ vendors: [datadog()], wiring: { state: "waiting", pull_request: pull } } as Partial<AccessAnswer>);
    renderWithClient(PermissionsPanel, { agentName: "ledger" });

    const note = await screen.findByText(/The room could not merge its wiring pull request/);
    expect(within(note).getByRole("link", { name: "Open the pull request" }).getAttribute("href")).toBe(pull);
  });
});

describe("GitHub: what it reads and where, as one choice with one button", () => {
  /** GitHub before a set is saved: one placeholder account carrying the connection's id. */
  const PLACEHOLDER = { ...GITHUB, accounts: [{ ...GITHUB.accounts[0], id: "github", name: "GitHub", repositories: [], has_repo_set: false }] };
  const noSet = () => standing(PLACEHOLDER, { read: readAccess("off", { asks: [], why_not: "Pick this agent's repositories first." }) });
  const GH_COVERS = "Read code, issues, pull requests, checks and workflow runs";
  const OFF = readAccess("off", { asks: ["github_repos_read"], covers: GH_COVERS });
  const ON = readAccess("on", { covers: GH_COVERS, held: [{ grant_id: 6, name: "github_repos_read", label: "Read", expires_at: null, granted_by: "admin@example.com" }] });
  const withSet = (more = {}, read = OFF) => standing({ ...GITHUB, accounts: [{ ...GITHUB.accounts[0], ...more }] }, {
    read,
    write: [writeRow(GITHUB, "github_pulls_review"), writeRow(GITHUB, "github_pulls_write")],
  });
  const SAVED = ["acme-eng/ledger", "acme-eng/billing"];
  const REPOS = "/api/agents/ledger/github/repositories";
  const puts = (calls: Call[]) => calls.filter((c) => c.path === REPOS);
  const mode = (name: string) => screen.getByRole("radio", { name: new RegExp(`^${name}`) }) as HTMLInputElement;
  const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;

  it("saves the selected repositories and asks for read on the set with one button, never on the connection", async () => {
    const { calls } = room({ vendors: [noSet()] }, {
      on: (call, state) => {
        if (call.path === REPOS) {
          const sent = (call.body as { repositories: string[] }).repositories;
          // The save makes the child: the access view and the list follow.
          state.vendors = [withSet({ repositories: sent })];
          return { body: { integration: "github-ledger", repositories: sent, changed: true } };
        }
        state.vendors = [withSet({ repositories: SAVED }, readAccess("waiting", { covers: GH_COVERS }))];
        return { body: { changed: true, requested: ["github_repos_read"], request_id: 3, status: "pending" } };
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });

    const github = await screen.findByRole("button", { name: /GitHub/ });
    expect(github.textContent).toContain("no repositories picked yet");
    await fireEvent.click(github);
    // Off is marked, no list is drawn, and there is nothing to send. No switch anywhere.
    expect(mode("Off").checked).toBe(true);
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByLabelText("Find a repository")).toBeNull();
    expect(button("Request read-only access").disabled).toBe(true);
    // No write permission is offered on the room's own connection.
    expect(screen.queryByRole("region", { name: "Write permissions" })).toBeNull();

    // Selected repositories: searchable, nothing ticked, the button dead until something is.
    await fireEvent.click(mode("Selected repositories"));
    const search = await screen.findByLabelText("Find a repository");
    expect(search.getAttribute("placeholder")).toBe("Find a repository (3 the room can see)");
    expect(button("Request read-only access").disabled).toBe(true);
    expect(screen.getByText("Select at least one repository.")).not.toBeNull();
    await fireEvent.input(search, { target: { value: "acme-eng/l" } });
    expect(screen.queryByLabelText(/billing/)).toBeNull();
    await fireEvent.click(screen.getByLabelText(/acme-eng\/ledger/));
    await fireEvent.input(search, { target: { value: "" } });
    await fireEvent.click(screen.getByLabelText(/acme-eng\/billing/));
    expect(screen.getByText("2 selected")).not.toBeNull();

    // One press: the set, then read on the set the room made of it.
    await fireEvent.click(button("Request read-only access"));
    await vi.waitFor(() => expect(calls).toEqual([
      { method: "PUT", path: REPOS, body: { repositories: SAVED } },
      { method: "PUT", path: READ, body: { connection: "github-ledger" } },
    ]));
    expect(await screen.findByText("In review")).not.toBeNull();
    expect(mode("Selected repositories").checked).toBe(true);
    // Its write permissions are listed apart, on the set.
    expect(within(screen.getByRole("region", { name: "Write permissions" })).getByRole("checkbox", { name: "Review pull requests" })).not.toBeNull();
  });

  // Wire payload (PUT /api/agents/{name}/github/repositories): every repository
  // is asked for as `{all: true}`, never as a list.
  it("saves every repository as one set, then asks for read on it", async () => {
    const { calls } = room({ vendors: [noSet()] }, {
      on: (call, state) => {
        if (call.path !== REPOS) return;
        state.vendors = [withSet({ repositories: [], all_repositories: true })];
        return { body: { integration: "github-ledger", repositories: [], all: true, changed: true } };
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/GitHub/);
    await fireEvent.click(mode("Every repository"));
    expect(screen.queryByLabelText("Find a repository")).toBeNull();
    await fireEvent.click(button("Request read-only access"));
    await vi.waitFor(() => expect(calls).toEqual([
      { method: "PUT", path: REPOS, body: { all: true } },
      { method: "PUT", path: READ, body: { connection: "github-ledger" } },
    ]));
  });

  it("turns read off from Off with the same button, on the set", async () => {
    const { calls } = room({ vendors: [withSet({}, ON)] }, { repositories: { ...REPOSITORIES, selected: SAVED } });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/GitHub/);
    expect(mode("Selected repositories").checked).toBe(true);
    await fireEvent.click(mode("Off"));
    await fireEvent.click(button("Turn read-only access off"));
    await vi.waitFor(() => expect(calls).toEqual([{ method: "DELETE", path: READ, body: { connection: "github-ledger" } }]));
  });

  it("pre-checks the saved set, keeps the button dead until it changes, and shows the 422 sentence inline", async () => {
    room({ vendors: [withSet({}, ON)] }, {
      repositories: { ...REPOSITORIES, selected: SAVED },
      on: () => ({ status: 422, body: { error: "The installation cannot see acme-eng/website." } }),
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });

    const github = await screen.findByRole("button", { name: /GitHub/ });
    expect(github.textContent).toContain("2 repositories");
    await fireEvent.click(github);
    expect(((await screen.findByLabelText(/acme-eng\/ledger/)) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText(/acme-eng\/website/) as HTMLInputElement).checked).toBe(false);
    expect(button("Save repositories").disabled).toBe(true);

    await fireEvent.click(screen.getByLabelText(/acme-eng\/website/));
    expect(button("Save repositories").disabled).toBe(false);
    await fireEvent.click(button("Save repositories"));
    expect((await screen.findByRole("alert")).textContent).toContain("The installation cannot see acme-eng/website.");
    expect((screen.getByLabelText(/acme-eng\/website/) as HTMLInputElement).checked).toBe(true);
  });

  it("draws the selected repositories first, then at most forty matches for the typed query", async () => {
    const many = {
      ...REPOSITORIES,
      repositories: [
        ...REPOSITORIES.repositories,
        ...Array.from({ length: 120 }, (_, i) => ({ full_name: `acme-eng/svc-${String(i).padStart(3, "0")}`, private: true, default_branch: "main" })),
      ],
      selected: SAVED, total: 2279,
    };
    room({ vendors: [withSet({}, ON)] }, { repositories: many });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/GitHub/);
    const search = await screen.findByLabelText("Find a repository");
    expect(search.getAttribute("placeholder")).toBe("Find a repository (2279 the room can see)");

    // Nothing typed: the two selected, then the first forty of the rest, and
    // a line saying how many more there are.
    const repoBoxes = () => [...document.querySelectorAll<HTMLInputElement>(".services input[type=checkbox]")];
    expect(repoBoxes()).toHaveLength(42);
    expect(repoBoxes().slice(0, 2).every((b) => b.checked)).toBe(true);
    expect(screen.getByText(/81 more match/)).not.toBeNull();

    // Typing narrows the rest; the selected stay, so they can be unticked.
    await fireEvent.input(search, { target: { value: "svc-00" } });
    expect(repoBoxes()).toHaveLength(12);
    expect(screen.getByLabelText(/svc-009/)).not.toBeNull();
    expect(screen.queryByLabelText(/svc-010/)).toBeNull();
    expect(screen.queryByText(/more match/)).toBeNull();
  });

  it("shows the note and no list when the room cannot list repositories", async () => {
    room({ vendors: [noSet()] }, {
      repositories: { available: false, repositories: [], selected: [], note: "The room's GitHub app cannot list repositories: the installation was not found." },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/GitHub/);
    await fireEvent.click(mode("Selected repositories"));
    expect(await screen.findByText(/cannot list repositories/)).not.toBeNull();
    expect(screen.queryByLabelText("Find a repository")).toBeNull();
    expect(button("Request read-only access").disabled).toBe(true);
  });

  it("sends a repository added to a set the agent holds something on for review, and marks it waiting", async () => {
    const waiting = { id: 12, added: ["acme-eng/website"], removed: [], requested_by: "dana@example.com", created_at: "2026-11-12T10:00:00" };
    const held = room({ vendors: [withSet({}, ON)] }, {
      repositories: { ...REPOSITORIES, selected: SAVED },
      on: () => {
        // The set in force is unchanged: the addition is a reviewer's to allow.
        held.repositories.now = { ...REPOSITORIES, selected: SAVED, waiting };
        return { status: 202, body: { integration: "github-ledger", repositories: SAVED, changed: false, waiting } };
      },
    });
    renderWithClient(PermissionsPanel, { agentName: "ledger" });
    await open(/GitHub/);
    await fireEvent.click(await screen.findByLabelText(/acme-eng\/website/));
    // Said before the press: what is added is a reviewer's to allow.
    expect(screen.getByText("What you add waits for a reviewer.")).not.toBeNull();
    await fireEvent.click(button("Save repositories"));
    await vi.waitFor(() => expect(puts(held.calls)).toHaveLength(1));
    expect(puts(held.calls)[0].body).toEqual({ repositories: [...SAVED, "acme-eng/website"] });
    // Read is already held: the button asks for nothing more.
    expect(held.calls).toHaveLength(1);

    // The new one stays ticked and says it waits; nothing claims the set was saved.
    expect(await screen.findByText(/Waiting for review: acme-eng\/website\./)).not.toBeNull();
    const added = screen.getByLabelText(/acme-eng\/website/) as HTMLInputElement;
    expect(added.checked).toBe(true);
    expect(added.closest("label")?.textContent).toContain("waiting for review");
    expect(screen.queryByText(/Repositories saved/)).toBeNull();
  });
});
