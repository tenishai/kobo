// @vitest-environment jsdom
// Wire payload (`GET /api/admin/access/requests` beside `GET /api/access/picker`):
// a reviewer sees a level by what the Access tab calls it and the connection
// it is asked on, on the closed row, never as a bare id; a request with no
// level, and a room whose permission tree cannot be read, read as before.
//
// A request for write access (kind `scoped`) is read and decided by itself:
// the permission service's line for it with the agent and the connection,
// who asked, the term and the flags; opened, what it opens, what it never
// does and why, each as plain text. Approving sends
// `POST /api/admin/access/decide` for that one request, with `scope` and
// `days` only when the reviewer changed them.
import { fireEvent, screen, within } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import ReviewPane from "./ReviewPane.svelte";
import { AWS, AWS_ALL, BUDGET, FORECAST, GWORKSPACE, awsArea, request, scopedRequest } from "../../test-utils/accessFixtures";
import { renderWithClient, stubFetch } from "../../test-utils/render";

const ROWS = [
  request(1, "acme-audit", [AWS_ALL]),
  request(2, "acme-audit", [awsArea("compute"), awsArea("security"), "aws_ecs_update_service"], { tiers: { read: 2, mutate: 1 } }),
  request(3, "acme-audit", ["aws_ecs_update_service"], { tiers: { mutate: 1 } }),
];

afterEach(() => vi.unstubAllGlobals());

describe("ReviewPane: levels", () => {
  it("names a level and its connection on the row, and leaves other permissions as they were", async () => {
    stubFetch({ "/api/admin/access/requests": { requests: ROWS }, "/api/admin/access/leases": { leases: [] }, "/api/access/picker": { vendors: [AWS] } });
    renderWithClient(ReviewPane);

    expect(await screen.findByText("Full read access on acme-audit (1 read)")).not.toBeNull();
    expect(screen.getByText("Compute and Security on acme-audit, and 1 more (2 read, 1 mutate)")).not.toBeNull();
    expect(screen.getByText("1 (1 mutate)")).not.toBeNull();
    const table = within(screen.getAllByRole("table")[0]);
    expect(table.queryByText(AWS_ALL)).toBeNull();
    // Inside a row: the level by name, an ordinary permission by its id.
    expect(table.getAllByText("Full read access")).toHaveLength(1);
    expect(table.getAllByText("aws_ecs_update_service")).toHaveLength(2);
    // The decision is unchanged: every waiting row can be ticked.
    expect(table.getAllByRole("checkbox")).toHaveLength(4);
  });

  it("shows a level by its id when the permission tree cannot be read", async () => {
    stubFetch({ "/api/admin/access/requests": { requests: ROWS }, "/api/admin/access/leases": { leases: [] } });
    renderWithClient(ReviewPane);
    expect(await screen.findByText("1 (1 read)")).not.toBeNull();
    expect(screen.getByText(AWS_ALL)).not.toBeNull();
  });
});

/** A room that answers the Review pane's reads and keeps each decision sent. */
function reviewing(requests: unknown[]): { sent: Record<string, unknown>[] } {
  const sent: Record<string, unknown>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
      if (init?.method === "POST" && url.endsWith("/api/admin/access/decide")) {
        const body = JSON.parse(String(init.body)) as { ids: number[] };
        sent.push(body);
        return json({ results: body.ids.map((id) => ({ id, status: "approved", outcome: {} })) });
      }
      if (url.includes("/api/admin/access/requests")) return json({ requests });
      if (url.includes("/api/admin/access/leases")) return json({ leases: [] });
      if (url.includes("/api/access/picker")) return json({ vendors: [AWS, GWORKSPACE] });
      throw new Error(`unstubbed fetch: ${url}`);
    }),
  );
  return { sent };
}

describe("ReviewPane: a request for write access", () => {
  const MARKUP = "<img src=x onerror=alert(1)> **bold** [a link](https://example.com)";
  const WIDE = scopedRequest(8, {
    said: "Change cells of any sheet in every spreadsheet the agent can edit",
    note: MARKUP,
    days: 30,
    term: "30 days from the day it is approved",
    scope: { where: {}, labels: {}, widened_because: "It keeps a sheet in <b>every</b> team's file.", days: 30 },
    flags: [{ dimension: "spreadsheet", sentence: "no spreadsheet named: this request is for every spreadsheet the agent can edit" }],
    opens: [{ service: "sheets", method: "PUT", path: "spreadsheets/*/values/{text}", about: "Write values into a range of a sheet." }],
  });

  it("reads the change, who asked, the term and the flags on the closed row, and is no part of the tick-all", async () => {
    reviewing([scopedRequest(7), WIDE, request(3, "acme-audit", ["aws_ecs_update_service"], { tiers: { mutate: 1 } })]);
    renderWithClient(ReviewPane);

    const narrow = (await screen.findByText("Change cells of Totals!A1:D50 in Budget 2027 and Forecast")).closest("details") as HTMLElement;
    expect(narrow.querySelector(".change__said")?.textContent).toBe("Change cells of Totals!A1:D50 in Budget 2027 and Forecast for ledger on Google Workspace");
    expect(narrow.querySelector(".change__meta")?.textContent?.replace(/\s+/g, " ")).toMatch(/^ ?Asked by owner@example\.com, .+\. No end date\. ?$/);
    const wide = screen.getByText("Change cells of any sheet in every spreadsheet the agent can edit").closest("details") as HTMLElement;
    expect(wide.querySelector(".change__meta")?.textContent).toContain("30 days. Wider than suggested: no spreadsheet named.");
    // Three wait, and only the permission request can be ticked: one box for it, one for all of its kind.
    expect(screen.getByRole("tab", { name: /Waiting/ }).textContent).toContain("3");
    expect(screen.getAllByRole("checkbox", { name: /Select/ })).toHaveLength(2);
    await fireEvent.click(screen.getByRole("checkbox", { name: "Select all waiting" }));
    expect(screen.getByText("1 selected")).not.toBeNull();
  });

  it("shows what it opens, what it never does and why as plain text", async () => {
    reviewing([WIDE]);
    renderWithClient(ReviewPane);
    const row = within((await screen.findByText("Change cells of any sheet in every spreadsheet the agent can edit")).closest("details") as HTMLElement);

    expect(row.getByText("Opens")).not.toBeNull();
    expect(row.getByText("PUT sheets/spreadsheets/*/values/{text}")).not.toBeNull();
    expect(row.getByText("Does not open")).not.toBeNull();
    expect(row.getByText("Any other spreadsheet, and any Doc, Slides file or other file.")).not.toBeNull();
    // The assistant's words are said to be the assistant's, and nothing in them is drawn.
    expect(row.getByText("Why, in the words of the requester's assistant")).not.toBeNull();
    expect(row.getByText(MARKUP)).not.toBeNull();
    expect(row.getByText("It keeps a sheet in <b>every</b> team's file.")).not.toBeNull();
    expect(document.querySelector(".change img, .change b, .change a")).toBeNull();
  });

  it("approves as filed with nothing added, and sends scope and days when the reviewer narrows", async () => {
    const { sent } = reviewing([scopedRequest(7), WIDE]);
    renderWithClient(ReviewPane);
    const narrow = within((await screen.findByText("Change cells of Totals!A1:D50 in Budget 2027 and Forecast")).closest("details") as HTMLElement);

    await fireEvent.click(narrow.getByRole("button", { name: "Approve as filed" }));
    expect(sent).toEqual([{ ids: [7], verdict: "approve", reason: null }]);

    // One spreadsheet unticked, and seven days where none were asked for.
    await fireEvent.click(narrow.getByRole("checkbox", { name: "Forecast" }));
    await fireEvent.input(narrow.getByLabelText("Days until it ends"), { target: { value: "7" } });
    await fireEvent.click(narrow.getByRole("button", { name: "Approve with these changes" }));
    expect(sent[1]).toEqual({ ids: [7], verdict: "approve", reason: null, scope: { spreadsheet: [BUDGET], range: ["Totals!A1:D50"] }, days: 7 });
    // A dimension the request named keeps one of its values.
    await fireEvent.click(narrow.getByRole("checkbox", { name: "Budget 2027" }));
    expect(narrow.getByRole("alert").textContent).toBe("Keep at least one spreadsheet, or deny the request.");
    expect((narrow.getByRole("button", { name: "Approve with these changes" }) as HTMLButtonElement).disabled).toBe(true);

    // A dimension the request left open is held to the values the reviewer names, and its end is cleared.
    const wide = within(screen.getByText("Change cells of any sheet in every spreadsheet the agent can edit").closest("details") as HTMLElement);
    await fireEvent.input(wide.getByLabelText(/Spreadsheet/), { target: { value: `${BUDGET}, ${FORECAST}` } });
    await fireEvent.input(wide.getByLabelText("Days until it ends"), { target: { value: "" } });
    await fireEvent.click(wide.getByRole("button", { name: "Approve with these changes" }));
    expect(sent[2]).toEqual({ ids: [8], verdict: "approve", reason: null, scope: { spreadsheet: [BUDGET, FORECAST] }, days: null });
  });

  it("says an AWS change and a tool of a carried server in words, and marks a custom change", async () => {
    const AWS_CHANGE = scopedRequest(9, {
      integration: "acme-audit", shape: "aws_custom", custom: true, said: "Redeploy the checkout service", dimensions: [],
      scope: { where: {}, labels: {}, widened_because: null, days: 14, account: { name: "acme-audit", id: "111111111111", partition: "aws" } },
      flags: [{ dimension: null, sentence: "custom change: not one of the room's described changes" }],
      opens: [{
        service: "aws", actions: ["ecs:UpdateService"], resources: ["arn:aws:ecs:us-east-1:111111111111:service/web/checkout"],
        conditions: { StringEquals: { "aws:ResourceTag/team": ["payments"] } },
      }],
      does_not_open: [], days: 14,
    });
    const CARRIED = scopedRequest(10, {
      said: "Open pull requests in example-org/site", dimensions: [], flags: [],
      opens: [{ tool: "create_pull_request", line: "Open a pull request in example-org/site", arguments: [{ argument: "repo", one_of: ["example-org/site"] }, { argument: "title", any: true }] }],
    });
    reviewing([AWS_CHANGE, CARRIED]);
    renderWithClient(ReviewPane);

    const aws = within((await screen.findByText("Redeploy the checkout service")).closest("details") as HTMLElement);
    // Marked from the room's own word for it, and its flag reads like any other.
    expect(aws.getByText("Custom change")).not.toBeNull();
    expect(aws.getByText("Wider than suggested: custom change.")).not.toBeNull();
    expect(aws.getByText("In the account acme-audit (111111111111)")).not.toBeNull();
    expect(aws.getByText("ecs:UpdateService")).not.toBeNull();
    expect(aws.getByText("arn:aws:ecs:us-east-1:111111111111:service/web/checkout")).not.toBeNull();
    expect(aws.getByText("aws:ResourceTag/team is payments")).not.toBeNull();

    const carried = within(screen.getByText("Open pull requests in example-org/site").closest("details") as HTMLElement);
    expect(carried.queryByText("Custom change")).toBeNull();
    expect(carried.getByText("Open a pull request in example-org/site")).not.toBeNull();
    expect(carried.getByText("create_pull_request")).not.toBeNull();
    expect(carried.getByText("repo is example-org/site")).not.toBeNull();
    expect(carried.getByText("title can be anything")).not.toBeNull();
    // Nothing is said about this room where the request carries no less than it names.
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("says a custom change over REST in words, keeps its label once it is taken back, and never reads that as denied", async () => {
    const base = "https://compute.googleapis.com/compute/v1";
    const CUSTOM = scopedRequest(11, {
      integration: "example-prod", shape: "gcp_custom_change", custom: true, dimensions: [],
      said: "Custom change on compute: POST projects/example-prod-1234/zones/*/instances/*/reset",
      flags: [
        { dimension: null, sentence: "custom change: not one of the room's described changes" },
        { dimension: null, sentence: "this project names no service account for changes (change_service_account) yet, so the change would be refused until it does" },
      ],
      opens: [{ service: "compute", method: "POST", path: "projects/example-prod-1234/zones/*/instances/*/reset", body: "any", custom: true, base }],
      does_not_open: [],
    });
    const TAKEN = { ...CUSTOM, id: 12, status: "withdrawn", decided_by: "owner@example.com", decided_at: "2026-12-03T10:00:00Z", reason: "taken back before it was decided" };
    reviewing([CUSTOM, TAKEN, request(4, "acme-audit", ["aws_ecs_update_service"], { status: "withdrawn", decided_by: "owner@example.com", reason: "taken back before it was decided" })]);
    renderWithClient(ReviewPane);

    const [waiting, taken] = (await screen.findAllByText(CUSTOM.said as string)).map((line) => within(line.closest("details") as HTMLElement));
    // The fourth form: the method and the service, the exact call, any body, what a * is, where it goes.
    expect(waiting.getByText("A POST call to compute")).not.toBeNull();
    expect(waiting.getByText("POST projects/example-prod-1234/zones/*/instances/*/reset")).not.toBeNull();
    expect(waiting.getByText("Any body")).not.toBeNull();
    expect(waiting.getByText("Each * is any one whole segment")).not.toBeNull();
    expect(waiting.getByText(base)).not.toBeNull();
    // Both flags read as flags do, the one about the project's service account included.
    expect(waiting.getByText(/Wider than suggested: custom change; this project names no service account for changes/)).not.toBeNull();

    // Taken back: the label stays, the row says withdrawn and by whom, nothing to decide, and never denied.
    expect(taken.getByText("Custom change")).not.toBeNull();
    expect(taken.getByText("withdrawn")).not.toBeNull();
    expect(taken.getByText(/Withdrawn by owner@example\.com/).textContent?.replace(/\s+/g, " ")).toContain("Reason: taken back before it was decided");
    expect(taken.queryByRole("button", { name: "Deny" })).toBeNull();
    const row = within(screen.getByRole("table")).getByText("withdrawn").closest("td") as HTMLElement;
    expect(row.textContent).toContain("by owner@example.com");
    expect(screen.queryByText("denied")).toBeNull();
    // Only the one that still waits counts as waiting, and a withdrawn row cannot be ticked.
    expect(screen.getByRole("tab", { name: /Waiting/ }).textContent).toContain("1");
    expect((screen.getByRole("checkbox", { name: "Select request 4" }) as HTMLInputElement).disabled).toBe(true);
  });

  it("tells the reviewer, before approving, when a change would open nothing or only part in this room", async () => {
    const why = "It writes words a person reads, and the room opens it only where the permission service signs them.";
    const note = "This room does not send GitHub's tool calls through the permission service.";
    reviewing([
      scopedRequest(11, { said: "Open pull requests in example-org/site", dimensions: [], reach: { held: true, notes: [], closed: [{ tool: "create_pull_request", why }] } }),
      scopedRequest(12, { said: "Review pull requests in example-org/site", dimensions: [], reach: { held: false, notes: [note], closed: [] } }),
    ]);
    renderWithClient(ReviewPane);
    const part = within((await screen.findByText("Open pull requests in example-org/site")).closest("details") as HTMLElement);
    expect(part.getByText("In this room it would not open: create_pull_request.")).not.toBeNull();
    expect(part.getByText(why)).not.toBeNull();
    const none = within(screen.getByText("Review pull requests in example-org/site").closest("details") as HTMLElement);
    expect(none.getByText("Approving this opens nothing in this room yet.")).not.toBeNull();
    expect(none.getByText(note)).not.toBeNull();
  });
});
