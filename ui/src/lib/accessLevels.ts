// Names and small rules the Access tab's parts share.
//
// The room works out where an agent stands on a connection and sends it on
// the account: `read_access` (the one Read switch; api `bab.py`
// `read_switch`) and `write` (one row per write permission still asked for
// by name, each with its status). Nothing here derives that again. This
// module holds only what belongs to the page: how a permission is named and
// which rows can be ticked.
import type { AccessRow } from "./api";

/** What the page calls a vendor's `all` level, wherever it names it. */
export const FULL_READ = "Full read access";

/** Whether a row can be asked for now. */
export function requestable(row: AccessRow): boolean {
  return row.status === "available" || row.status === "included";
}

/** A row that cannot be asked for and is neither held nor asked for. */
export function blocked(row: AccessRow): boolean {
  return row.status === "no_tool" || row.status === "repositories_required" || row.status === "not_permitted";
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

/** A row of a connection, named the same way. */
export function rowName(row: { name: string; label: string | null }): string {
  return row.label ?? serviceOf(row.name);
}
