// Searching the skills catalogue in the page. The Skills tab holds the whole
// catalogue (`GET /api/skills/catalog`, one answer the browser keeps), so a
// search is a pass over a list here: nothing is asked of the room while a
// person types, and nothing is cut at a server's row limit.
//
// A skill matches when every word typed is somewhere in its id, name, team,
// tags or description. The order is the one a person expects from a name
// box: the skill called exactly that first, then names that start with it,
// then names that hold every word, then a match on team or tag, then a match
// only the description gives. Ties go by name.
import type { CatalogEntry } from "./api";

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
function rank(skill: IndexedSkill, phrase: string, words: string[]): number | null {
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

/** The skills for the vendors a room, or an agent, is connected to, out of
 * `entries` and in their order: first the ones a connected vendor publishes
 * itself, then the ones named for one. The room says both of each skill
 * (`publisher`, `about`), from a whole word of its id or name and never its
 * description, so this is a pass over the list. */
export function forConnections(entries: CatalogEntry[], connected: string[]): CatalogEntry[] {
  const vendors = new Set(connected);
  const published = entries.filter((e) => e.publisher !== undefined && vendors.has(e.publisher));
  const named = entries.filter(
    (e) => !(e.publisher !== undefined && vendors.has(e.publisher)) && (e.about ?? []).some((v) => vendors.has(v)),
  );
  return [...published, ...named];
}
