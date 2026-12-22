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

/** Open the "Browse the catalog" picker, which starts on Company skills,
 * and answer its one search box. */
async function openCatalog(): Promise<HTMLElement> {
  await fireEvent.click(await screen.findByRole("button", { name: "Browse the catalog" }));
  return screen.findByLabelText("Search skills");
}

/** The names the open lane lists, top to bottom. */
function listed(): (string | null)[] {
  return Array.from(document.querySelectorAll(".catalog-row__name")).map((n) => n.textContent);
}

/** One skill of a publisher the room offers, as `GET /api/skills/vendor` lists it. */
function offered(id: string, name: string, publisher: string, over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id, name, description: `What ${name} is for.`, source: `src-${publisher}`, path: `skills/${id}`, publisher,
    vendor: publisher, verified: true, repo: `${publisher}/skills`, license: "Apache-2.0", terms: "copy", files: 3,
    scripts: 0, commit: "0123456789abcdef", page: `https://github.com/${publisher}/skills/tree/0123456789abcdef/skills/${id}`,
    about: [], ...over,
  };
}

const OFFERED = {
  publishers: [
    { id: "atlassian", name: "Atlassian", vendor: "atlassian", verified: true, count: 1 },
    { id: "datadog", name: "Datadog", vendor: "datadog", verified: true, count: 2 },
    { id: "stripe", name: "Stripe", vendor: "stripe", verified: true, count: 1 },
  ],
  skills: [
    offered("alerts", "Alerts", "stripe"),
    offered("dashboards", "Dashboards", "datadog"),
    offered("monitors", "Monitors", "datadog"),
    offered("twg-plan", "Plan", "atlassian", { terms: "link", license: "" }),
  ],
};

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
    expect(screen.queryByLabelText("Search skills")).toBeNull();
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

  it("suggests skills for the connections the agent holds, from the catalog and from the vendors the room offers", async () => {
    const monitors = { id: "dd-monitors", name: "Monitors", description: "Manage monitors.", team: "shared", tags: ["verified", "datadog"], publisher: "datadog" };
    stubFetch({
      "/api/agents/warden/skills/suggested": {
        connections: [{ id: "datadog", name: "Datadog" }],
        skills: [
          { ...monitors, lane: "company", for: "datadog", by: "publisher" },
          { ...offered("dashboards", "Dashboards", "datadog"), lane: "vendor", for: "datadog", by: "publisher" },
        ],
      },
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/recommended": NO_RECOMMENDED,
      "/api/skills/catalog": { skills: [COST_REPORT, monitors], connected: ["datadog"], publishers: { datadog: "Datadog" } },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });
    await screen.findByText(/Nothing here yet/);
    expect(asked().some((url) => url.includes("/skills/suggested"))).toBe(false);

    await openSuggestions();
    expect(await screen.findByText(/This agent is connected to Datadog/)).not.toBeNull();
    expect(listed()).toEqual(["Monitors", "Dashboards"]);
    expect(screen.getByText("Verified · Datadog")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Preview Dashboards" })).not.toBeNull();
  });

  it("picks from two lanes with one search box, and adds from both in one change", async () => {
    stubFetch({
      "/api/agents/warden/skills/catalog/batch": { ...BATCH_OK, added: ["cost-report", "monitors"] },
      "/api/agents/warden/skills/suggested": { connections: [{ id: "datadog", name: "Datadog" }], skills: [] },
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/vendor/preview": { source: "datadog/skills", path: "skills/monitors", commit: "0123456789abcdef", text: "How to manage monitors.", files: ["SKILL.md", "LICENSE"] },
      "/api/skills/vendor": OFFERED,
      "/api/skills/catalog": { skills: [COST_REPORT], connected: ["datadog"], publishers: { datadog: "Datadog" } },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    // The picker opens on the room's own catalog. No box narrows it to the room's connections.
    const input = await openCatalog();
    const company = screen.getByRole("tab", { name: /Company skills/ });
    const vendors = screen.getByRole("tab", { name: /Vendor skills/ });
    expect(company.getAttribute("aria-selected")).toBe("true");
    expect(await screen.findByText("Cost report")).not.toBeNull();
    expect(screen.queryByText(/For this room's connections/)).toBeNull();
    await fireEvent.click(screen.getByLabelText("Select Cost report"));

    // The other lane: the vendors an admin offers, this agent's connections first, then by name.
    await fireEvent.click(vendors);
    expect(await screen.findByText(/Skills for this agent's connections \(Datadog\) are listed first/)).not.toBeNull();
    expect(listed()).toEqual(["Dashboards", "Monitors", "Alerts", "Plan"]);
    const filter = screen.getByLabelText("Filter by vendor") as HTMLSelectElement;
    expect(Array.from(filter.options).map((o) => o.textContent)).toEqual(["All vendors", "Atlassian (1)", "Datadog (2)", "Stripe (1)"]);
    // Each says its publisher, that it is verified, its licence and its files.
    const row = screen.getByText("Monitors").closest("li") as HTMLElement;
    expect(row.textContent).toContain("Datadog");
    expect(row.textContent).toContain("Verified");
    expect(row.textContent).toMatch(/Apache-2.0 · 3 files/);
    // One its publisher allows a link to only is listed with the link and the reason, and cannot be selected.
    expect(screen.queryByLabelText("Select Plan")).toBeNull();
    expect(screen.getByText(/allow a link only, so it cannot be added/)).not.toBeNull();
    expect(screen.getByRole("link", { name: "Read it at Atlassian" }).getAttribute("href")).toContain("/skills/twg-plan");

    // The same search box works here, and typing asks the room nothing.
    const before = asked().length;
    await fireEvent.input(input, { target: { value: "monitors" } });
    expect(listed()).toEqual(["Monitors"]);
    expect(asked().length).toBe(before);

    // Preview shows what the agent would read before anything is added.
    await fireEvent.click(screen.getByRole("button", { name: "Preview Monitors" }));
    expect(await screen.findByText("How to manage monitors.")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Add to warden" })).not.toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    // Ticks from both lanes go out as one change.
    await fireEvent.click(screen.getByLabelText("Select Monitors"));
    await fireEvent.click(screen.getByRole("button", { name: "Add 2 skills" }));
    expect(await batchBody()).toEqual({
      skills: [{ name: "cost-report", team: "sre" }],
      vendor: [{ source: "src-datadog", path: "skills/monitors" }],
    });
    // Both are in the table at once, the vendor's with its publisher and repository.
    expect(screen.getByText("monitors", { selector: "code" })).not.toBeNull();
    expect(screen.getByText(/Datadog · datadog\/skills/)).not.toBeNull();
  });

  it("adds a vendor skill straight from its preview", async () => {
    stubFetch({
      "/api/agents/warden/skills/catalog/batch": { ...BATCH_OK, added: ["monitors"] },
      "/api/agents/warden/skills/suggested": { connections: [], skills: [] },
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/vendor/preview": { source: "datadog/skills", path: "skills/monitors", commit: "0123456789abcdef", text: "How to manage monitors.", files: ["SKILL.md"] },
      "/api/skills/vendor": OFFERED,
      "/api/skills/catalog": { skills: [COST_REPORT] },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    await openCatalog();
    await fireEvent.click(screen.getByRole("tab", { name: /Vendor skills/ }));
    await fireEvent.click(await screen.findByRole("button", { name: "Preview Monitors" }));
    await screen.findByText("How to manage monitors.");
    await fireEvent.click(screen.getByRole("button", { name: "Add to warden" }));

    expect(await batchBody()).toEqual({ skills: [], vendor: [{ source: "src-datadog", path: "skills/monitors" }] });
    expect(screen.queryByText("How to manage monitors.")).toBeNull();
    expect(screen.getByText("monitors", { selector: "code" })).not.toBeNull();
  });

  it("says where a vendor is offered when the room offers none", async () => {
    stubFetch({
      "/api/agents/warden/skills/suggested": { connections: [], skills: [] },
      "/api/agents/warden/skills": NO_SKILLS,
      "/api/skills/vendor": { publishers: [], skills: [] },
      "/api/skills/catalog": { skills: [COST_REPORT] },
      "/api/": {},
    });
    renderWithClient(SkillsPanel, { agentName: "warden", frozen: false });

    await openCatalog();
    await fireEvent.click(screen.getByRole("tab", { name: /Vendor skills/ }));
    expect(await screen.findByText("No vendor is offered in this room yet. A room admin offers one under Admin, Skills.")).not.toBeNull();
    expect(listed()).toEqual([]);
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
