import { describe, expect, it } from "vitest";
import type { CatalogEntry, VendorSkill } from "./api";
import { indexSkills, indexVendorSkills, searchSkills, searchVendorSkills, skillTeams } from "./skillSearch";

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

  it("searches the offered vendors' skills: this agent's connections first, then by name, one vendor on request", () => {
    const offered = (id: string, name: string, publisher: string, description = "What it is for."): VendorSkill => ({
      id, name, description, source: `src-${publisher}`, path: `skills/${id}`, publisher, vendor: publisher, verified: true,
      repo: `${publisher}/skills`, license: "MIT", terms: "copy", files: 1, scripts: 0, commit: "0123456", page: "", about: [],
    });
    const index = indexVendorSkills(
      [offered("alerts", "Alerts", "stripe"), offered("monitors", "Monitors", "datadog"), offered("dashboards", "Dashboards", "datadog", "Charts for Stripe payments.")],
      { datadog: "Datadog", stripe: "Stripe" },
    );
    const found = (q: string, publisher = "", held: string[] = []): string[] => searchVendorSkills(index, q, publisher, held).map((s) => s.id);
    expect(found("")).toEqual(["alerts", "dashboards", "monitors"]);
    expect(found("", "", ["datadog"])).toEqual(["dashboards", "monitors", "alerts"]);
    // A publisher's name finds its skills; a description match comes after.
    expect(found("stripe")).toEqual(["alerts", "dashboards"]);
    expect(found("", "datadog")).toEqual(["dashboards", "monitors"]);
  });
});
