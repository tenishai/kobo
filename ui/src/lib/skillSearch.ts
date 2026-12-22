// Searching skills in the page. The Skills tab holds its two lists whole:
// the room's own catalogue (`GET /api/skills/catalog`) and the skills of
// the publishers an admin offers (`GET /api/skills/vendor`), each one answer
// the browser keeps. So a search is a pass over a list here: nothing is
// asked of the room while a person types, and nothing is cut at a server's
// row limit.
//
// A skill matches when every word typed is somewhere in its id, name, team
// or publisher, tags or description. The order is the one a person expects
// from a name box: the skill called exactly that first, then names that
// start with it, then names that hold every word, then a match on team,
// publisher or tag, then a match only the description gives. Ties go by name.
import type { CatalogEntry, VendorSkill } from "./api";

/** One skill with the text it is searched by, lowercased once. */
export type IndexedSkill = {
  entry: CatalogEntry;
  /** Its id and its name. */
  named: string[];
  /** Id, name, team and tags. */
  labelled: string;
  /** All of that and the description. */
  all: string;
};

export function indexSkills(entries: CatalogEntry[]): IndexedSkill[] {
  return entries.map((entry) => {
    const named = [entry.id.toLowerCase(), entry.name.toLowerCase()];
    const labelled = [...named, entry.team.toLowerCase(), ...entry.tags.map((t) => t.toLowerCase())].join(" ");
    return { entry, named, labelled, all: `${labelled} ${entry.description.toLowerCase()}` };
  });
}

/** How well `skill` answers the search, 0 best, or null when it does not. */
function rank(skill: { named: string[]; labelled: string; all: string }, phrase: string, words: string[]): number | null {
  if (!words.every((w) => skill.all.includes(w))) {
    return null;
  }
  if (skill.named.includes(phrase)) {
    return 0;
  }
  if (skill.named.some((n) => n.startsWith(phrase))) {
    return 1;
  }
  if (skill.named.some((n) => words.every((w) => n.includes(w)))) {
    return 2;
  }
  if (words.every((w) => skill.labelled.includes(w))) {
    return 3;
  }
  return 4;
}

/** The skills that answer `q`, best first; every skill, in the catalogue's
 * own order (by name), when nothing is typed. `team` keeps the list to one
 * team; "" is every team. */
export function searchSkills(index: IndexedSkill[], q: string, team = ""): CatalogEntry[] {
  const pool = team === "" ? index : index.filter((s) => s.entry.team === team);
  const phrase = q.trim().toLowerCase().replace(/\s+/g, " ");
  if (phrase === "") {
    return pool.map((s) => s.entry);
  }
  const words = phrase.split(" ");
  const hits: { entry: CatalogEntry; rank: number }[] = [];
  for (const skill of pool) {
    const r = rank(skill, phrase, words);
    if (r !== null) {
      hits.push({ entry: skill.entry, rank: r });
    }
  }
  hits.sort(
    (a, b) =>
      a.rank - b.rank ||
      a.entry.name.localeCompare(b.entry.name, undefined, { sensitivity: "base" }) ||
      a.entry.team.localeCompare(b.entry.team),
  );
  return hits.map((h) => h.entry);
}

/** The teams that publish a skill, for the picker's team filter. */
export function skillTeams(entries: CatalogEntry[]): string[] {
  return [...new Set(entries.map((e) => e.team).filter((t) => t !== ""))].sort((a, b) => a.localeCompare(b));
}

/** One offered skill with the text it is searched by, lowercased once. */
export type IndexedVendorSkill = {
  skill: VendorSkill;
  /** Its id and its name. */
  named: string[];
  /** Id, name, publisher and repository. */
  labelled: string;
  /** All of that and the description. */
  all: string;
};

/** `names` is each offered publisher's name, by id. */
export function indexVendorSkills(skills: VendorSkill[], names: Record<string, string>): IndexedVendorSkill[] {
  return skills.map((skill) => {
    const named = [skill.id.toLowerCase(), skill.name.toLowerCase()];
    const labelled = [...named, (names[skill.publisher] ?? skill.publisher).toLowerCase(), skill.repo.toLowerCase()].join(" ");
    return { skill, named, labelled, all: `${labelled} ${skill.description.toLowerCase()}` };
  });
}

/** The offered skills that answer `q`, best first. `publisher` keeps the
 * list to one offered publisher; "" is all of them. `held` is the vendors
 * behind the connections one agent holds: among skills that answer equally
 * well, and before anything is typed, theirs come first. Then by name. */
export function searchVendorSkills(index: IndexedVendorSkill[], q: string, publisher = "", held: string[] = []): VendorSkill[] {
  const pool = publisher === "" ? index : index.filter((s) => s.skill.publisher === publisher);
  const phrase = q.trim().toLowerCase().replace(/\s+/g, " ");
  const words = phrase === "" ? [] : phrase.split(" ");
  const mine = new Set(held);
  const hits: { skill: VendorSkill; rank: number }[] = [];
  for (const one of pool) {
    const r = phrase === "" ? 0 : rank(one, phrase, words);
    if (r !== null) {
      hits.push({ skill: one.skill, rank: r });
    }
  }
  hits.sort(
    (a, b) =>
      a.rank - b.rank ||
      Number(!mine.has(a.skill.vendor)) - Number(!mine.has(b.skill.vendor)) ||
      a.skill.name.localeCompare(b.skill.name, undefined, { sensitivity: "base" }) ||
      a.skill.publisher.localeCompare(b.skill.publisher),
  );
  return hits.map((h) => h.skill);
}
