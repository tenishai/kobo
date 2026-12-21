// Read access as levels: what one press on the Access tab would do.
//
// The room works out where an agent stands on a connection and sends it
// as two blocks on the account (`read` and `write`; api `bab.py`
// `connection_access`): the `all` level, the rows to choose in its place,
// the read rows outside that choice, the permissions no longer offered
// that are still held, and one row per write permission, each with its
// status. Nothing here derives that again. This module holds only what
// belongs to the page: which option a person has picked (`Pick`), what
// that pick would request and remove (`planOf`), and the button's words
// for it (`planText`).
//
// An account with no `read` block comes from a permission service with no
// levels, or a vendor the blocks do not fit: the tab draws its earlier list.
import type { AccessRead, AccessRow } from "./api";

/** What the page calls the `all` level, wherever it names it. */
export const FULL_READ = "Full read access";

/** The three options. `some` is the block's `areas` state. */
export type ReadMode = "none" | "some" | "all";

export function modeOf(read: AccessRead): ReadMode {
  return read.state === "all" ? "all" : read.state === "areas" ? "some" : "none";
}

/** The rows under the third option that are granted or asked for. */
export function ticksOf(read: AccessRead): string[] {
  return read.areas.filter((r) => r.status === "granted" || r.status === "pending").map((r) => r.name);
}

/** Whether a row can be asked for now. A row reached through a held level
 * can: that is what moving down from the level asks for. */
export function requestable(row: AccessRow): boolean {
  return row.status === "available" || row.status === "included";
}

/** A row that cannot be asked for and is neither held nor asked for. */
export function blocked(row: AccessRow): boolean {
  return row.status === "no_tool" || row.status === "repositories_required" || row.status === "not_permitted";
}

export type Pick = {
  mode: ReadMode;
  /** The rows ticked under the third option. */
  ticks: string[];
  /** Other rows ticked: read rows outside the options, and write rows. */
  others: string[];
};

export type Removal = { name: string; label: string; grantId: number };

export type Plan = {
  request: AccessRow[];
  remove: Removal[];
  /** True when `remove` leaves the agent no read permission here. */
  removesAllRead: boolean;
};

export function planOf(account: { read?: AccessRead; write?: AccessRow[] }, pick: Pick): Plan {
  const read = account.read ?? null;
  const request: AccessRow[] = [];
  const remove: Removal[] = [];
  let removesAllRead = false;
  const held = (r: AccessRow): Removal[] =>
    r.status === "granted" && r.grant_id !== null ? [{ name: r.name, label: rowName(read, r), grantId: r.grant_id }] : [];
  if (read?.all) {
    if (pick.mode === "all") {
      if (requestable(read.all)) request.push(read.all);
    } else if (pick.mode === "some") {
      request.push(...read.areas.filter((r) => pick.ticks.includes(r.name) && requestable(r)));
      remove.push(...held(read.all), ...read.areas.filter((r) => !pick.ticks.includes(r.name)).flatMap(held));
    } else {
      remove.push(
        ...held(read.all),
        ...read.areas.flatMap(held),
        ...read.individual.filter((i) => i.tier === "read").map((i) => ({ name: i.name, label: i.label ?? serviceOf(i.name), grantId: i.grant_id })),
      );
      // "Read access" is said only when nothing read is left afterwards: a
      // read permission outside the options is not removed by None.
      removesAllRead = remove.length > 0 && !read.other.some((r) => r.status === "granted");
    }
  }
  const single = [...(read?.other ?? []), ...(account.write ?? [])];
  request.push(...single.filter((r) => pick.others.includes(r.name) && requestable(r)));
  return { request, remove, removesAllRead };
}

/** "A", "A and B", "A, B and C". */
export function listed(names: string[]): string {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** `aws_s3_read` is "s3": a permission with no label, by the service part of its id. */
export function serviceOf(name: string): string {
  return name.replace(/^[a-z]+_/, "").replace(/_read$/, "").replace(/_/g, " ");
}

/** A catalogue permission as the page names it: the `all` level by the
 * page's own words, anything else by its label, else by its id's service. */
export function permissionName(p: { name: string; label?: string | null; level?: string | null }): string {
  if (p.level === "all") return FULL_READ;
  return p.label ?? serviceOf(p.name);
}

/** A row of a connection's blocks, named the same way. */
export function rowName(read: AccessRead | null, row: { name: string; label: string | null }): string {
  if (read?.all && row.name === read.all.name) return FULL_READ;
  return row.label ?? serviceOf(row.name);
}

/** A name inside a sentence: "full read access", labels as given. */
function inSentence(name: string): string {
  return name === FULL_READ ? FULL_READ.toLowerCase() : name;
}

/** How many names a button spells out before it counts instead. */
const NAMED = 4;

function requestWords(read: AccessRead | null, request: AccessRow[]): string {
  if (request.length <= NAMED) return listed(request.map((r) => inSentence(rowName(read, r))));
  const areas = read?.areas_kind === "areas" && request.every((r) => read.areas.some((a) => a.name === r.name));
  return `${request.length} ${areas ? "areas" : "permissions"}`;
}

function removeWords(plan: Plan): string {
  if (plan.removesAllRead) return "read access";
  if (plan.remove.length <= NAMED) return listed(plan.remove.map((r) => inSentence(r.label)));
  return `${plan.remove.length} permissions`;
}

export type PlanText = {
  /** The button, which states the exact action. */
  button: string;
  /** False when the press would do nothing. */
  live: boolean;
  /** A line under the button, when the action needs one. */
  note: string | null;
  request: string;
  remove: string;
};

export function planText(read: AccessRead | null, plan: Plan): PlanText {
  const request = plan.request.length > 0 ? requestWords(read, plan.request) : "";
  const remove = plan.remove.length > 0 ? removeWords(plan) : "";
  let button = "No changes to request";
  if (request && remove) button = `Request ${request} and remove ${remove}`;
  else if (request) button = `Request ${request}`;
  else if (remove) button = `Remove ${remove}`;
  const note = request && remove ? "The removal takes effect immediately. The request is pending until a reviewer approves it." : null;
  return { button, live: Boolean(request || remove), note, request, remove };
}

/** The first letter upper-cased, for a name that opens a sentence. */
export function sentenceStart(text: string): string {
  return text ? `${text.slice(0, 1).toUpperCase()}${text.slice(1)}` : text;
}
