// @vitest-environment jsdom
import { fireEvent, screen, waitFor, within } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ActivityPanel from "./ActivityPanel.svelte";
import type { AgentActivityRow } from "../lib/api";
import { renderWithClient, stubFetch } from "../test-utils/render";

// Rows as `GET /api/agents/{name}/activity` answers them. The words beside an
// outcome are the server's: the panel shows them and words nothing itself.
const now = Math.floor(Date.now() / 1000);
function recorded(i: number, outcome: string, detail: string, more: Partial<AgentActivityRow> = {}): AgentActivityRow {
  return {
    ts: now - i, handler: "aws", tool: "aws.call", outcome, args: "", ms: 5, detail,
    connection: "aws-prod", args_kept: false, ...more,
  };
}
const ROWS: AgentActivityRow[] = [
  recorded(1, "ok", "", { args: "ec2:DescribeInstances", ms: 212 }),
  recorded(2, "denied", "Refused by the room's rules"),
  recorded(3, "denied", "Refused by the service"),
  recorded(4, "error", "The call was not valid"),
  recorded(5, "error", "Could not be completed"),
  recorded(6, "error", "The service was busy"),
  recorded(7, "error", "The tool returned an error", { handler: "github-mcp", tool: "github-mcp.create_issue", connection: "github" }),
  // The first gateway's rows: no connection, and arguments as it kept them.
  { ts: now - 8, handler: "scratchpad", tool: "scratchpad.list", outcome: "ok", args: "", ms: 3, detail: "", connection: null, args_kept: true },
  { ts: now - 9, handler: "github", tool: "github.read_file", outcome: "denied", args: "", ms: null, detail: "needs github:read" },
];

function mount() {
  stubFetch({
    "/api/agents/clio/activity": { available: true, note: null, rows: ROWS },
    "/api/agents/clio/leases": { available: false, leases: [] },
    "/api/whoami": { email: "sam@example.com", operator: false, admin_panel: false },
  });
  renderWithClient(ActivityPanel, { agentName: "clio" });
}

async function callRows(): Promise<HTMLElement[]> {
  await waitFor(() => expect(screen.getAllByText("aws.call").length).toBe(6));
  return screen.getAllByRole("row").filter((row) => row.classList.contains("row"));
}

describe("ActivityPanel", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("says each call's tool, the connection it ran on and how it ended, in the server's words", async () => {
    mount();
    const rows = await callRows();

    const said = rows.map((row) => {
      const cells = within(row).getAllByRole("cell");
      return [cells[1].textContent?.replace(/\s+/g, " ").trim(), cells[2].textContent?.replace(/\s+/g, " ").trim()];
    });
    expect(said).toEqual([
      ["aws.call on aws-prod", "ok"],
      ["aws.call on aws-prod", "denied Refused by the room's rules"],
      ["aws.call on aws-prod", "denied Refused by the service"],
      ["aws.call on aws-prod", "error The call was not valid"],
      ["aws.call on aws-prod", "error Could not be completed"],
      ["aws.call on aws-prod", "error The service was busy"],
      ["github-mcp.create_issue on github", "error The tool returned an error"],
      ["scratchpad.list", "ok"],
      ["github.read_file", "denied needs github:read"],
    ]);

    // Refusals and errors are counted as the page always counted them.
    const summary = screen.getByText("Refused").closest("dl") as HTMLElement;
    expect(summary.textContent?.replace(/\s+/g, " ").trim()).toBe("Entries9 Refused3 Errors4 Tools used4");
  });

  it("says a call's arguments were not recorded, and shows the operation where there is one", async () => {
    mount();
    const rows = await callRows();
    const open = async (row: HTMLElement) => {
      await fireEvent.click(within(row).getByRole("button"));
    };

    await open(rows[0]);
    expect(document.querySelector(".args-full")?.textContent).toBe("ec2:DescribeInstances");
    await open(rows[0]);

    await open(rows[1]);
    expect(document.querySelector(".args-full")?.textContent).toBe("Arguments are not recorded for this call.");
    expect(document.querySelector(".detail-full")?.textContent).toBe("Refused by the room's rules");
    await open(rows[1]);

    await open(rows[7]);
    expect(document.querySelector(".args-full")?.textContent).toBe("(no arguments)");
  });
});
