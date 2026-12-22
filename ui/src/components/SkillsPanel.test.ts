// @vitest-environment jsdom
import { fireEvent, screen } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SkillsPanel from "./SkillsPanel.svelte";
import { renderWithClient, stubFetch } from "../test-utils/render";

const NO_SKILLS = { skills: [], checked_at: null, checking: false };
const NO_CATALOGUE = { skills: [] };
const NO_RECOMMENDED = { results: [] };

// A skill whose name is not its id: the page shows the name and the agent
// carries it under the id.
const COST_REPORT = {
  id: "cost-report",
  name: "Cost report",
  description: "Summarizes recent spend.",
  team: "sre",
  tags: ["billing"],
};

const BATCH_OK = { sha: "abc123def456", directory: "off", added: ["cost-report"], refused: [] };

/** `count` skills, named so that their order by name is their number. The
 * first sixty are tagged `database`. */
function manySkills(count: number): unknown[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `runbook-${String(i).padStart(3, "0")}`,
    name: `Runbook ${String(i).padStart(3, "0")}`,
    description: "What to do when it pages.",
    team: "sre",
    tags: i < 60 ? ["database"] : [],
  }));
}

/** Every URL fetch was called with. */
function asked(): string[] {
  return vi.mocked(fetch).mock.calls.map(([url]) => String(url));
}

/** Tick one row and press the sticky "Add 1 skill": one press saves, no
 * second confirm (issue #287). */
async function pickAndAdd(name: string): Promise<void> {
  await fireEvent.click(screen.getByLabelText(`Select ${name}`));
  await fireEvent.click(screen.getByRole("button", { name: "Add 1 skill" }));
}

/** The body of the one batch POST the picker sends. */
async function batchBody(): Promise<unknown> {
  await new Promise((resolve) => setTimeout(resolve, 0));
  const call = vi
    .mocked(fetch)
    .mock.calls.find(
      ([url, init]) =>
        String(url).includes("/api/agents/warden/skills/catalog/batch") &&
        (init as RequestInit | undefined)?.method === "POST",
    );
  expect(call).toBeDefined();
  return JSON.parse((call as [RequestInfo | URL, RequestInit])[1].body as string);
}

/** Open the "Suggestions" disclosure. */
async function openSuggestions(): Promise<void> {
  await fireEvent.click(await screen.findByRole("button", { name: "Suggestions" }));
}

/** Open the "Browse the catalog" disclosure and put focus in its search
 * box. The list opens on `focusin` (a bubbling event the combobox's wrapper
 * listens for); jsdom's plain `focus` does not bubble the way a browser's
 * paired focusin does, so it is fired here. */
async function openCatalog(): Promise<HTMLElement> {
  await fireEvent.click(await screen.findByRole("button", { name: "Browse the catalog" }));
  const input = await screen.findByLabelText("Search skills catalog");
  await fireEvent.focusIn(input);
  return input;
}

describe("SkillsPanel", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("keeps both disclosures shut until they are asked for", async () => {
    stubFetch({
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/catalog": NO_CATALOGUE,
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    const catalog = await screen.findByRole("button", { name: "Browse the catalog" });
    const suggestions = screen.getByRole("button", { name: "Suggestions" });
    expect(catalog.getAttribute("aria-expanded")).toBe("false");
    expect(suggestions.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByLabelText("Search skills catalog")).toBeNull();
  });

  it("asks the room nothing until the Skills section is shown", async () => {
    stubFetch({
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/catalog": { skills: [COST_REPORT] },
      "/api/": {},
    });
    const view = renderWithClient(SkillsPanel, { agentName: "warden", frozen: false, active: false });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(asked()).toEqual([]);

    // The person opens the section: the agent's skills and the catalogue,
    // and nothing else.
    await view.rerender({
      component: SkillsPanel,
      componentProps: { agentName: "warden", frozen: false, active: true },
      client: view.client,
    });
    await screen.findByText(/Nothing here yet/);
    expect(asked().sort()).toEqual(["/api/agents/warden/skills", "/api/skills/catalog"]);
  });

  it("opens each disclosure on click, with the teams that publish skills", async () => {
    stubFetch({
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/catalog": { skills: [COST_REPORT, { ...COST_REPORT, id: "launch-notes", name: "Launch notes", team: "growth" }] },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    await openCatalog();
    expect(
      screen
        .getByRole("button", { name: "Browse the catalog" })
        .getAttribute("aria-expanded"),
    ).toBe("true");
    const teams = screen.getByLabelText("Filter by team") as HTMLSelectElement;
    expect(Array.from(teams.options).map((o) => o.value)).toEqual(["", "growth", "sre"]);

    await openSuggestions();
    expect(
      screen.getByRole("button", { name: "Suggestions" }).getAttribute("aria-expanded"),
    ).toBe("true");
  });

  it("lists the agent's own skills first, with Edit and Remove per row", async () => {
    stubFetch({
      "/api/agents/warden/skills": {
        skills: [{ name: "cost-report", editable: true, team: "sre", source: "catalog", sha: null }],
        checked_at: null,
        checking: false,
      },
      "/api/skills/catalog": NO_CATALOGUE,
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    expect(await screen.findByText("cost-report")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Edit cost-report" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "Remove cost-report" })).not.toBeNull();
  });

  it("says when the room is checking the list against the agent's files", async () => {
    stubFetch({
      "/api/agents/warden/skills": { skills: [], checked_at: null, checking: true },
      "/api/skills/catalog": NO_CATALOGUE,
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    expect(await screen.findByText(/Checking the agent's files/)).not.toBeNull();
  });

  it("asks for suggestions when they are opened, and adds one by its id", async () => {
    stubFetch({
      "/api/agents/warden/skills/catalog/batch": BATCH_OK,
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/recommended": { results: [COST_REPORT] },
      "/api/skills/catalog": NO_CATALOGUE,
      "/api/": {},
    });

    renderWithClient(SkillsPanel, {
      agentName: "warden",
      frozen: false,
      recommendWho: "watches billing",
      recommendWhat: "cost billing",
    });
    await screen.findByText(/Nothing here yet/);
    expect(asked().some((url) => url.includes("/api/skills/recommended"))).toBe(false);

    await openSuggestions();

    expect(await screen.findByText("For what this agent does")).not.toBeNull();
    await screen.findByLabelText("Select Cost report");
    await pickAndAdd("Cost report");

    expect(await batchBody()).toEqual({ skills: [{ name: "cost-report", team: "sre" }] });
    // No confirm step: the picked row is in the table with its state already.
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("cost-report", { selector: "code" })).not.toBeNull();
  });

  it("suggests skills for the connections the agent holds, and keeps the picker to the room's connections on request", async () => {
    const monitors = { id: "dd-monitors", name: "Monitors", description: "Manage monitors.", team: "shared", tags: ["verified", "datadog"], publisher: "datadog" };
    const awsNotes = { id: "aws-notes", name: "AWS notes", description: "Notes.", team: "sre", tags: [], about: ["aws"] };
    stubFetch({
      "/api/agents/warden/skills/suggested": {
        connections: [{ id: "datadog", name: "Datadog" }],
        skills: [{ ...monitors, for: "datadog", by: "publisher" }],
      },
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/recommended": NO_RECOMMENDED,
      "/api/skills/catalog": {
        skills: [awsNotes, COST_REPORT, monitors],
        connected: ["aws", "datadog"],
        publishers: { aws: "AWS", datadog: "Datadog" },
      },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });
    await screen.findByText(/Nothing here yet/);
    expect(asked().some((url) => url.includes("/skills/suggested"))).toBe(false);

    await openSuggestions();
    expect(await screen.findByText(/This agent is connected to Datadog/)).not.toBeNull();
    expect(screen.getByLabelText("Select Monitors")).not.toBeNull();
    expect(screen.getByText("Verified · Datadog")).not.toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Suggestions" }));

    // The picker: the whole catalogue, then only what is for the room's
    // connections, the publisher's own first. The room is asked nothing more.
    await openCatalog();
    expect(await screen.findByText("3 skills")).not.toBeNull();
    const before = asked().length;
    await fireEvent.click(screen.getByLabelText(/For this room's connections/));
    const listed = Array.from(document.querySelectorAll(".catalog-row__name")).map((n) => n.textContent);
    expect(listed).toEqual(["Monitors", "AWS notes"]);
    expect(asked().length).toBe(before);
  });

  it("searches the catalogue in the page: typing asks the room nothing, a name match comes first", async () => {
    stubFetch({
      "/api/agents/warden/skills/catalog/batch": BATCH_OK,
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/catalog": {
        skills: [
          { id: "billing-digest", name: "Billing digest", description: "A weekly cost report for finance.", team: "finops", tags: [] },
          COST_REPORT,
          { id: "on-call", name: "On call", description: "Who to page.", team: "sre", tags: [] },
        ],
      },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    const input = await openCatalog();
    expect(await screen.findByText("3 skills")).not.toBeNull();
    const before = asked().length;

    await fireEvent.input(input, { target: { value: "cost report" } });

    // Both mention it; the one named for it is first. "On call" is gone.
    const names = Array.from(document.querySelectorAll(".catalog-row__name")).map((n) => n.textContent);
    expect(names).toEqual(["Cost report", "Billing digest"]);
    expect(asked().length).toBe(before);

    await pickAndAdd("Cost report");
    expect(await batchBody()).toEqual({ skills: [{ name: "cost-report", team: "sre" }] });
  });

  it("shows every skill in the catalogue, not the first fifty", async () => {
    stubFetch({
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/catalog": { skills: manySkills(130) },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    const input = await openCatalog();
    expect(await screen.findByText("130 skills")).not.toBeNull();
    // A screenful first, and the rest one press away, said in so many words.
    expect(document.querySelectorAll(".catalog-row").length).toBe(100);
    await fireEvent.click(screen.getByRole("button", { name: "Show all 130 skills" }));
    expect(document.querySelectorAll(".catalog-row").length).toBe(130);

    // A search that leaves more than fifty shows them all.
    await fireEvent.input(input, { target: { value: "database" } });
    expect(await screen.findByText("60 skills")).not.toBeNull();
    expect(document.querySelectorAll(".catalog-row").length).toBe(60);
  });

  it("omits the recommended strip when the agent has no capability or tags", async () => {
    stubFetch({
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/catalog": NO_CATALOGUE,
      "/api/skills/recommended": NO_RECOMMENDED,
      "/api/": {},
    });

    renderWithClient(SkillsPanel, {
      agentName: "warden",
      frozen: false,
      recommendWho: "",
      recommendWhat: "",
    });

    await openSuggestions();
    // Let any in-flight microtasks settle before asserting an absence.
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(screen.queryByText(/Recommended for this agent/)).toBeNull();
    expect(asked().some((url) => url.includes("/api/skills/recommended"))).toBe(false);
  });
});
