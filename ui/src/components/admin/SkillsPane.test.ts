// @vitest-environment jsdom
// The admin Skills page is one row per publisher with one switch each: on,
// that publisher's skills are offered to the room's agents. It shows one
// count, which nothing a person ticks or types changes, lists the vendors the
// room is connected to first, and offers them all with one button. A box
// finds a publisher by name and Connected only keeps to the connected ones.
// A row opens to its skills, with a search and Preview and nothing to add.
// The page opens from the room's own copy of its sources and follows a read
// in the background to the new revision.
import { fireEvent, screen, waitFor, within } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SkillsPane from "./SkillsPane.svelte";
import { renderWithClient } from "../../test-utils/render";

const READ_AT = "2026-12-21T09:00:00.000000Z";
const COMMIT = "0123456789abcdef";

function source(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "acme", spec: "acme/skills", page: "https://github.com/acme/skills", repo: "acme/skills", under: "",
    verified: false, vendor: "", terms: "copy", note: "", offer: "repo:acme", commit: COMMIT, count: 2,
    revision: 5, read_at: READ_AT, tried_at: READ_AT, reading: false, error: null, ...over,
  };
}

/** A publisher's own repository on the room's list. */
function verified(id: string, repo: string, vendor: string, revision: number, over: Record<string, unknown> = {}) {
  return source({ id, spec: repo, repo, page: `https://github.com/${repo}`, verified: true, vendor, offer: vendor, revision, ...over });
}

/** One row of the page: a publisher and its switch. */
function offer(id: string, name: string, sources: string[], over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id, name, vendor: id, verified: true, apart: false, connected: false, offered: false, count: 2, link_only: 0,
    licence: "Apache-2.0", sources, read_at: READ_AT, reading: false, error: null, note: "", ...over,
  };
}

function skill(id: string, name: string, description: string, over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id, name, description, path: `skills/${id}`, group: "", license: "Apache-2.0", files: 2, bytes: 900, scripts: 0,
    terms: "copy", about: [], ...over,
  };
}

const NOTES = skill("release-notes", "Release notes", "Write release notes from merged changes.");
const REVIEW = skill("code-review", "Code review", "Review a change before it merges.");
const TRIAGE = skill("triage", "Triage", "Sort what came in overnight.");
const ACME = offer("repo:acme", "acme/skills", ["acme"], { vendor: "", verified: false, licence: "MIT" });

/** A room as the page reaches it. `sources` and `offers` are what the
 * sources answer says now, `entries` each revision's skills; a test changes
 * them as the room would. Every request is kept in `asked`. */
function room(sources: Record<string, unknown>[], offers: Record<string, unknown>[], entries: Record<string, unknown[]>) {
  const state = {
    sources,
    offers,
    entries,
    added: {} as Record<string, unknown>,
    connected: [] as string[],
    asked: [] as string[],
    onRefresh: () => {},
  };
  const turnOn = (ids: string[], on: boolean): void => {
    state.offers = state.offers.map((o) => (ids.includes(o.id as string) ? { ...o, offered: on } : o));
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      state.asked.push(`${init?.method ?? "GET"} ${url}${init?.body ? ` ${String(init.body)}` : ""}`);
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
      if (url === "/api/admin/skills/sources/refresh") {
        state.onRefresh();
        return json({ started: true, asked_at: "2026-12-21T10:00:00.000000Z" }, 202);
      }
      if (url === "/api/admin/skills/sources") {
        return json({
          sources: state.sources, offers: state.offers, total: state.offers.reduce((n, o) => n + (o.count as number), 0),
          offered: state.offers.filter((o) => o.offered).map((o) => o.id),
          writable: false, added: state.added, connected: state.connected, verified: [],
          publishers: { atlassian: "Atlassian", aws: "AWS", datadog: "Datadog", gcp: "Google Cloud" },
        });
      }
      if (url === "/api/admin/skills/offered/connected") {
        const ids = state.offers.filter((o) => o.connected && o.verified && !o.apart && !o.offered).map((o) => o.id as string);
        turnOn(ids, true);
        return json({ turned_on: ids, offered: state.offers.filter((o) => o.offered).map((o) => o.id) });
      }
      const switched = /^\/api\/admin\/skills\/offered\/(.+)$/.exec(url);
      if (switched) {
        const id = decodeURIComponent(switched[1]);
        turnOn([id], JSON.parse(String(init?.body)).offered);
        return json({ id, offered: state.offers.filter((o) => o.offered).map((o) => o.id) });
      }
      if (url.startsWith("/api/admin/skills/community/preview")) {
        return json({ source: "datadog-labs/agent-skills", path: "skills/dd-monitors", commit: COMMIT, text: "How to manage monitors.", files: ["SKILL.md"] });
      }
      const hit = /^\/api\/admin\/skills\/sources\/([^/]+)\/entries\?rev=(\d+)$/.exec(url);
      if (hit && state.entries[hit[2]]) {
        return json({ id: hit[1], revision: Number(hit[2]), commit: COMMIT, skills: state.entries[hit[2]] });
      }
      return json({ error: "the room holds a newer reading of that source" }, 409);
    }),
  );
  return state;
}

/** The publishers the page lists, top to bottom. */
function publishers(): (string | null)[] {
  return Array.from(document.querySelectorAll(".offers__name")).map((n) => n.textContent);
}

/** The skills the open row lists, top to bottom. */
function names(): (string | undefined)[] {
  return Array.from(document.querySelectorAll(".skills__name")).map((n) => n.firstChild?.textContent?.trim());
}

const flip = (name: string): HTMLElement => screen.getByRole("switch", { name: `Offer ${name} skills to this room's agents` });

describe("the admin Skills page", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("lists one row per publisher with one count, and opens a row to its skills with nothing to add", async () => {
    const state = room(
      [
        verified("dd", "datadog-labs/agent-skills", "datadog", 5),
        verified("twg", "atlassian/twg-cli", "atlassian", 6, { terms: "link" }),
        verified("cloud", "google/skills", "gcp", 7, { offer: "gcp-products" }),
        source({ revision: 8 }),
      ],
      [
        offer("datadog", "Datadog", ["dd"], { connected: true }),
        offer("gcp-products", "Google Cloud products", ["cloud"], { vendor: "gcp", apart: true, connected: true, count: 217, note: "One skill for each Google Cloud product." }),
        offer("atlassian", "Atlassian", ["twg"], { count: 1, link_only: 1 }),
        ACME,
      ],
      {
        "5": [skill("dd-monitors", "Monitors", "Manage monitors."), skill("dd-logs", "Logs", "Search logs.")],
        "6": [skill("twg-plan", "Plan", "Plan the work.", { terms: "link" })],
      },
    );
    state.connected = ["datadog", "gcp"];
    renderWithClient(SkillsPane);

    // One read, one count, the connected vendors first. A large set is a row of its own.
    expect(await screen.findByText("222 skills")).not.toBeNull();
    expect(publishers()).toEqual(["Datadog", "Google Cloud products", "Atlassian", "acme/skills"]);
    expect(state.asked).toEqual(["GET /api/admin/skills/sources"]);
    expect(screen.getAllByText("Connected").length).toBe(2);
    expect(screen.getAllByText("Verified").length).toBe(3);
    expect(screen.getByText("Not verified")).not.toBeNull();
    expect(screen.getByText("Link only")).not.toBeNull();
    expect(screen.getByText("One skill for each Google Cloud product.")).not.toBeNull();
    // Nothing is ticked here, and nothing is added from here.
    expect(screen.queryByText(/For this room's connections/)).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();

    // A row opens to its skills, read by revision; search runs in the page.
    const datadog = screen.getByText("Datadog").closest("tr") as HTMLElement;
    await fireEvent.click(within(datadog).getByRole("button", { name: "Show skills" }));
    expect(await screen.findByText("Monitors")).not.toBeNull();
    expect(names()).toEqual(["Logs", "Monitors"]);
    expect(state.asked[1]).toBe("GET /api/admin/skills/sources/dd/entries?rev=5");
    await fireEvent.input(screen.getByLabelText("Search Datadog skills"), { target: { value: "monitor" } });
    expect(names()).toEqual(["Monitors"]);
    expect(state.asked.length).toBe(2);

    // Preview reads; its only buttons close it.
    await fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("How to manage monitors.")).not.toBeNull();
    expect(within(dialog).queryByRole("button", { name: /Add/ })).toBeNull();
    await fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));

    // A skill its publisher allows a link to only links to it at the version the room read.
    const atlassian = screen.getByText("Atlassian").closest("tr") as HTMLElement;
    await fireEvent.click(within(atlassian).getByRole("button", { name: "Show skills" }));
    const link = await screen.findByRole("link", { name: "Open at Atlassian" });
    expect(link.getAttribute("href")).toBe(`https://github.com/atlassian/twg-cli/tree/${COMMIT}/skills/twg-plan`);
    expect(screen.getByText("222 skills")).not.toBeNull();   // the count is the same whatever is open
  });

  it("finds a publisher by name and keeps to the connected ones, and the count stays as it was", async () => {
    const state = room(
      [verified("dd", "datadog-labs/agent-skills", "datadog", 5), verified("aws", "aws/agent-toolkit-for-aws", "aws", 6),
       verified("twg", "atlassian/twg-cli", "atlassian", 7), source({ revision: 8 })],
      [offer("aws", "AWS", ["aws"], { connected: true }), offer("datadog", "Datadog", ["dd"], { connected: true }),
       offer("atlassian", "Atlassian", ["twg"]), ACME],
      {},
    );
    state.connected = ["aws", "datadog"];
    renderWithClient(SkillsPane);
    const count = (): string | undefined => document.querySelector(".offers__count")?.textContent?.replace(/\s+/g, " ").trim();

    expect(await screen.findByText("8 skills")).not.toBeNull();
    expect(count()).toBe("8 skills from 4 publishers");
    expect(publishers()).toEqual(["AWS", "Datadog", "Atlassian", "acme/skills"]);

    // Typing narrows the rows as it is typed, by the publisher's name.
    const find = screen.getByLabelText("Find a publisher");
    await fireEvent.input(find, { target: { value: "AT" } });
    expect(publishers()).toEqual(["Datadog", "Atlassian"]);
    expect(count()).toBe("8 skills from 4 publishers");

    // Connected only keeps to the vendors the room is connected to, with what is typed.
    const only = screen.getByRole("button", { name: "Connected only" });
    expect(only.getAttribute("aria-pressed")).toBe("false");
    await fireEvent.click(only);
    expect(only.getAttribute("aria-pressed")).toBe("true");
    expect(publishers()).toEqual(["Datadog"]);
    await fireEvent.input(find, { target: { value: "" } });
    expect(publishers()).toEqual(["AWS", "Datadog"]);
    expect(count()).toBe("8 skills from 4 publishers");

    // Nothing matches: the page says so, and the count is still every skill.
    await fireEvent.input(find, { target: { value: "nobody" } });
    expect(screen.getByText("No publisher matches that.")).not.toBeNull();
    expect(count()).toBe("8 skills from 4 publishers");
    await fireEvent.click(only);
    await fireEvent.input(find, { target: { value: "" } });
    expect(publishers()).toEqual(["AWS", "Datadog", "Atlassian", "acme/skills"]);
    expect(state.asked).toEqual(["GET /api/admin/skills/sources"]);   // narrowing asks the room nothing
  });

  it("offers a publisher with its switch, and every connected vendor with one button", async () => {
    const state = room(
      [verified("dd", "datadog-labs/agent-skills", "datadog", 5), verified("aws", "aws/agent-toolkit-for-aws", "aws", 6),
       verified("cloud", "google/skills", "gcp", 7, { offer: "gcp-products" }), source({ revision: 8 })],
      [
        offer("aws", "AWS", ["aws"], { connected: true }),
        offer("datadog", "Datadog", ["dd"], { connected: true }),
        offer("gcp-products", "Google Cloud products", ["cloud"], { vendor: "gcp", apart: true, connected: true, count: 217 }),
        ACME,
      ],
      {},
    );
    state.connected = ["aws", "datadog", "gcp"];
    renderWithClient(SkillsPane);

    expect(await screen.findByText("223 skills")).not.toBeNull();
    expect(screen.getByText("This room is connected to AWS, Datadog. They are listed first.")).not.toBeNull();
    expect(flip("Datadog").getAttribute("aria-checked")).toBe("false");

    // One switch, one request, and the row says so.
    await fireEvent.click(flip("Datadog"));
    await waitFor(() => expect(flip("Datadog").getAttribute("aria-checked")).toBe("true"));
    expect(state.asked).toContain('PUT /api/admin/skills/offered/datadog {"offered":true}');
    expect(within(screen.getByText("Datadog").closest("tr") as HTMLElement).getByText("Offered")).not.toBeNull();

    // One press offers the rest of the connected vendors. The large set keeps to its own switch.
    await fireEvent.click(screen.getByRole("button", { name: "Offer every connected vendor" }));
    await waitFor(() => expect(flip("AWS").getAttribute("aria-checked")).toBe("true"));
    expect(state.asked).toContain("POST /api/admin/skills/offered/connected");
    expect(flip("Google Cloud products").getAttribute("aria-checked")).toBe("false");
    const done = screen.getByRole("button", { name: "Every connected vendor is offered" }) as HTMLButtonElement;
    expect(done.disabled).toBe(true);
    expect(screen.getByText("223 skills")).not.toBeNull();   // the count did not move

    // A repository an admin added is offered the same way, by its own switch.
    await fireEvent.click(flip("acme/skills"));
    await waitFor(() => expect(flip("acme/skills").getAttribute("aria-checked")).toBe("true"));
    expect(state.asked).toContain('PUT /api/admin/skills/offered/repo%3Aacme {"offered":true}');
  });

  it("says a new room is reading for the first time, and fills in when the read lands", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const unread = { count: 0, revision: 0, read_at: null, tried_at: null, commit: "" };
    const state = room([source(unread)], [{ ...ACME, count: 0, read_at: null, licence: "" }], {});
    renderWithClient(SkillsPane);

    expect(await screen.findByText("Reading for the first time")).not.toBeNull();
    expect(screen.getAllByText("0 skills").length).toBeGreaterThan(0);

    // The room's first read lands; the page, still asking, shows it.
    state.sources = [source({ count: 1, revision: 7 })];
    state.offers = [{ ...ACME, count: 1 }];
    await vi.advanceTimersByTimeAsync(2_100);

    expect((await screen.findAllByText("1 skill")).length).toBeGreaterThan(0);
    expect(screen.queryByText("Reading for the first time")).toBeNull();
  });

  it("checks for new skills in the background and moves the open row to the new revision", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = room([source()], [ACME], { "5": [NOTES, REVIEW] });
    renderWithClient(SkillsPane);
    await fireEvent.click(await screen.findByRole("button", { name: "Show skills" }));
    await screen.findByText("Release notes");

    // The press comes straight back; the read is still under way in the room.
    state.onRefresh = () => {
      state.sources = [source({ reading: true })];
    };
    await fireEvent.click(screen.getByRole("button", { name: "Check for new skills now" }));
    const button = await screen.findByRole("button", { name: "Checking in the background" });
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(names()).toEqual(["Code review", "Release notes"]);   // what the room holds stays on the page

    // The read ends with a new skill: a new revision, which the page asks for.
    state.sources = [source({ count: 3, revision: 6, tried_at: "2026-12-21T10:00:05.000000Z", read_at: "2026-12-21T10:00:05.000000Z" })];
    state.offers = [{ ...ACME, count: 3 }];
    state.entries["6"] = [NOTES, REVIEW, TRIAGE];
    await vi.advanceTimersByTimeAsync(2_100);

    expect(await screen.findByText("Triage")).not.toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Check for new skills now" })).not.toBeNull());
    expect(state.asked.filter((a) => a.startsWith("POST"))).toEqual(["POST /api/admin/skills/sources/refresh"]);
    expect(state.asked).toContain("GET /api/admin/skills/sources/acme/entries?rev=6");
  });

  it("says why a repository could not be read and goes on showing the copy the room has", async () => {
    const why = "acme/skills could not be read: github.com did not answer (ConnectError)";
    room([source({ error: why, tried_at: "2026-12-21T12:00:00.000000Z" })], [{ ...ACME, error: why }], { "5": [NOTES, REVIEW] });
    renderWithClient(SkillsPane);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(why);
    expect(alert.textContent).toContain("The page shows what the room read");
    expect(screen.getAllByText("2 skills").length).toBeGreaterThan(0);
    expect(screen.getByText(/the last read failed/)).not.toBeNull();
  });
});
