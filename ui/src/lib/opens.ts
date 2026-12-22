// What a change opens, in plain and specific words.
//
// The permission service says exactly what an approved change would allow as
// a list (`opens`), and an entry comes in one of four forms: a REST rule
// (`method` and `path`), an AWS statement (`service` `aws` with `actions`,
// `resources` and `conditions`), a call to a tool of a carried MCP server
// (`tool`, `arguments` and `line`) or a custom change over REST (`custom`
// with `service`, `method`, `path`, `body` and `base`). A reviewer reads
// this before approving, so each form is said as a sentence with the exact
// thing under it, and an entry in a form this page does not know is listed
// key by key rather than dropped or shown as JSON.
import type { AccessOpens, AccessOpensArgument, AccessScope } from "./api";

export type OpensDetail = {
  /** What the values are: "Actions", "Only when". Null for a line of its own. */
  label: string | null;
  values: string[];
  /** True for exact identifiers (an action, a resource, a tool's name). */
  exact: boolean;
};

export type OpensView = {
  /** What it is for, in a sentence. Empty when the service gave none. */
  line: string;
  /** The exact rule or tool, as the service names it. */
  code: string | null;
  details: OpensDetail[];
};

/** The first sentence of a description; the rest is for the agent. */
function firstSentence(text: string | undefined): string {
  return (text ?? "").split(/(?<=\.)\s/)[0] ?? "";
}

/** "a", "a or b", "a, b or c". */
function either(values: string[]): string {
  if (values.length <= 1) return values.join("");
  return `${values.slice(0, -1).join(", ")} or ${values[values.length - 1]}`;
}

function list(value: unknown): string[] {
  if (Array.isArray(value)) return value.map((v) => (typeof v === "object" && v !== null ? compact(v) : String(v)));
  return value === undefined || value === null ? [] : [typeof value === "object" ? compact(value) : String(value)];
}

/** A nested value on one line: `key: a, b; other: c`. */
function compact(value: unknown): string {
  if (Array.isArray(value)) return value.map(compact).join(", ");
  if (typeof value === "object" && value !== null) {
    return Object.entries(value).map(([k, v]) => `${k}: ${compact(v)}`).join("; ");
  }
  return String(value);
}

// An AWS condition operator as the words between a key and its values. One
// not listed here is said by its own name, so nothing is guessed.
const OPERATORS: Record<string, string> = {
  StringEquals: "is",
  StringNotEquals: "is not",
  StringEqualsIgnoreCase: "is",
  StringLike: "is like",
  StringNotLike: "is not like",
  ArnEquals: "is",
  ArnLike: "is like",
  ArnNotEquals: "is not",
  ArnNotLike: "is not like",
  Bool: "is",
  NumericEquals: "is",
  NumericLessThan: "is less than",
  NumericLessThanEquals: "is at most",
  NumericGreaterThan: "is more than",
  NumericGreaterThanEquals: "is at least",
  DateLessThan: "is before",
  DateGreaterThan: "is after",
  IpAddress: "is within",
  NotIpAddress: "is not within",
};

/** One condition as a line. `ForAllValues:` and `ForAnyValue:` say which values
 * of the key, and `...IfExists` that the key may be absent. */
function conditionLine(operator: string, key: string, values: string[]): string {
  const [, quantifier, bare, ifExists] = /^(?:(ForAllValues|ForAnyValue):)?(.*?)(IfExists)?$/.exec(operator) ?? [];
  const words = OPERATORS[bare ?? ""];
  if (!words) return `${key} (${operator}) ${either(values)}`;
  const subject = quantifier === "ForAllValues" ? `every value of ${key}` : quantifier === "ForAnyValue" ? `any value of ${key}` : key;
  return `${subject} ${words} ${either(values)}${ifExists ? ", when it is set" : ""}`;
}

/** Each condition as one line: `aws:ResourceTag/team is platform or data`. */
export function conditionLines(conditions: AccessOpens["conditions"]): string[] {
  const lines: string[] = [];
  for (const [operator, keys] of Object.entries(conditions ?? {})) {
    if (typeof keys !== "object" || keys === null) continue;
    for (const [key, values] of Object.entries(keys)) lines.push(conditionLine(operator, key, list(values)));
  }
  return lines;
}

/** How one argument of a tool call is held, as a line. */
export function argumentLine(a: AccessOpensArgument): string {
  const left = a.optional ? ", or left out" : "";
  if (a.one_of && a.one_of.length > 0) return `${a.argument} is ${either(a.one_of)}${left}`;
  if (a.like) return `${a.argument} is like ${a.like}${left}`;
  return `${a.argument} can be anything${left}`;
}

/** The names of the things a REST path points at, where the scope has them,
 * and what its `{text}` stands for. */
function restWhere(o: AccessOpens, scope: AccessScope | null | undefined): string {
  const parts = (o.path ?? "").split("/");
  const names = Object.values(scope?.labels ?? {})
    .flatMap((byValue) => Object.entries(byValue).filter(([value]) => parts.includes(value)).map(([, name]) => name))
    .join(", ");
  const text = o.text && o.text.length > 0 ? `{text} is ${o.text.join(" or ")}` : "";
  if (names && text) return `In ${names}, where ${text}`;
  if (names) return `In ${names}`;
  return text ? `Where ${text}` : "";
}

/** How many segments of a path are a `*`: each stands for one whole segment. */
function wildcards(path: string): number {
  return path.split("/").filter((part) => part === "*").length;
}

/** A custom change over REST: one method on one path of one service, with
 * the keys its body may set, or any body. Said as what it is and no more:
 * the method is named, never turned into a verb, since what a POST does is
 * the vendor's to say. The exact call sits under the sentence, then what
 * holds the body, what a `*` stands for, and the address it is sent to when
 * the service gave one. */
function customRestView(o: AccessOpens): OpensView {
  const method = String(o.method ?? "").toUpperCase();
  const path = String(o.path ?? "");
  const service = typeof o.service === "string" ? o.service : "";
  const keys = typeof o.body === "object" && o.body !== null && Array.isArray(o.body.keys) ? o.body.keys.map(String) : [];
  const stars = wildcards(path);
  return {
    line: `A ${method} call${service ? ` to ${service}` : ""}`,
    code: `${method} ${path}`,
    details: [
      keys.length > 0
        ? { label: "Body keys", values: keys, exact: true }
        : { label: "Body", values: ["Any body"], exact: false },
      ...(stars > 0 ? [{ label: "Path", values: [`${stars === 1 ? "The *" : "Each *"} is any one whole segment`], exact: false }] : []),
      ...(typeof o.base === "string" && o.base ? [{ label: "Sent to", values: [o.base], exact: true }] : []),
    ],
  };
}

export function opensView(o: AccessOpens, scope?: AccessScope | null): OpensView {
  // A custom change over REST also has a method and a path, so it is read first.
  if (o.custom === true && typeof o.method === "string" && typeof o.path === "string") return customRestView(o);
  if (typeof o.tool === "string" && o.tool) {
    const held = (o.arguments ?? []).map(argumentLine);
    return {
      line: o.line ?? "",
      code: o.tool,
      details: held.length > 0 ? [{ label: "Arguments", values: held, exact: false }] : [],
    };
  }
  if (o.service === "aws" && Array.isArray(o.actions)) {
    const conditions = conditionLines(o.conditions);
    return {
      line: firstSentence(o.about) || (typeof o.line === "string" ? o.line : ""),
      code: null,
      details: [
        { label: "Actions", values: list(o.actions), exact: true },
        { label: "Resources", values: list(o.resources).length > 0 ? list(o.resources) : ["none named"], exact: list(o.resources).length > 0 },
        ...(conditions.length > 0 ? [{ label: "Only when", values: conditions, exact: false }] : []),
      ],
    };
  }
  if (typeof o.method === "string" && typeof o.path === "string") {
    const where = restWhere(o, scope);
    return {
      line: firstSentence(o.about),
      code: `${o.method} ${o.service ? `${o.service}/` : ""}${o.path}`,
      details: where ? [{ label: null, values: [where], exact: false }] : [],
    };
  }
  // A form this page does not know: every key it carries, on a line each.
  const { about, line, ...rest } = o;
  return {
    line: firstSentence(typeof about === "string" ? about : undefined) || (typeof line === "string" ? line : ""),
    code: null,
    details: Object.entries(rest)
      .filter(([, value]) => value !== null && value !== undefined && value !== "")
      .map(([key, value]) => ({ label: key.replace(/_/g, " "), values: list(value), exact: false })),
  };
}

/** The account a change is for, where its connection is a cloud account:
 * "Production (123456789012)", with the partition when it is not `aws`. */
export function accountLine(scope: AccessScope | null | undefined): string {
  const account = scope?.account;
  if (!account || (!account.name && !account.id)) return "";
  const named = account.name && account.id ? `${account.name} (${account.id})` : (account.name ?? account.id ?? "");
  return account.partition && account.partition !== "aws" ? `${named}, partition ${account.partition}` : named;
}
