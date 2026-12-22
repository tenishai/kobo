import { describe, expect, it } from "vitest";
import type { CatalogEntry } from "./api";
import { forConnections, indexSkills, searchSkills, skillTeams } from "./skillSearch";

function skill(id: string, name: string, description: string, team = "sre", tags: string[] = []): CatalogEntry {
  return { id, name, description, team, tags };
}

const CATALOGUE = [
  skill("billing-digest", "Billing digest", "A weekly report on cost for finance.", "finops"),
  skill("cost", "Cost", "What a service costs."),
  skill("cost-report", "Cost report", "Summarizes recent spend."),
  skill("incident-review", "Incident review", "Write up an incident.", "sre", ["cost"]),
  skill("on-call", "On call", "Who to page.", ""),
];
const INDEX = indexSkills(CATALOGUE);
const ids = (found: CatalogEntry[]): string[] => found.map((e) => e.id);

describe("searching the skills catalogue in the page", () => {
  it("lists everything, in the catalogue's order, when nothing is typed", () => {
    expect(ids(searchSkills(INDEX, "  "))).toEqual(ids(CATALOGUE));
  });

  it("puts the skill named for the search first, then names that start with it, then the rest", () => {
    // Named exactly; a name that starts with it; a tag; a description.
    expect(ids(searchSkills(INDEX, "cost"))).toEqual(["cost", "cost-report", "incident-review", "billing-digest"]);
  });

  it("matches on every word typed, wherever each one is, and on part of a word", () => {
    expect(ids(searchSkills(INDEX, "report cost"))).toEqual(["cost-report", "billing-digest"]);
    expect(ids(searchSkills(INDEX, "eview"))).toEqual(["incident-review"]);
    expect(searchSkills(INDEX, "cost nothing-like-this")).toEqual([]);
  });

  it("keeps to one team when asked, and offers the teams that publish a skill", () => {
    expect(ids(searchSkills(INDEX, "cost", "finops"))).toEqual(["billing-digest"]);
    expect(skillTeams(CATALOGUE)).toEqual(["finops", "sre"]);
  });

  it("keeps to the room's connections: a connected vendor's own skills first, then the ones named for one", () => {
    const listed: CatalogEntry[] = [
      { ...skill("aws-costs", "AWS costs", "Reads the bill."), about: ["aws"] },
      { ...skill("dd-monitors", "Monitors", "Manage monitors."), publisher: "datadog" },
      { ...skill("jira-sync", "Jira sync", "Mentions Datadog and AWS."), publisher: "stripe", about: ["atlassian"] },
      skill("standup", "Standup", "Posts to Datadog."),
    ];
    expect(ids(forConnections(listed, ["aws", "datadog"]))).toEqual(["dd-monitors", "aws-costs"]);
    expect(ids(forConnections(listed, ["atlassian"]))).toEqual(["jira-sync"]);
    expect(forConnections(listed, [])).toEqual([]);
  });
});
