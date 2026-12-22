// @vitest-environment jsdom
// The admin Skills page opens from the room's own copy of its sources: two
// reads, neither of which waits on a source, and everything a person does
// with the list after that (search, filter) happens in the page. Refresh
// starts a read in the background and the page follows it to the new
// revision. A skill from its publisher's own repository wears Verified, one
// that may not be copied has a link and no Add, and "For this room's
// connections" keeps the list to the vendors the room is connected to.
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SkillsPane from "./SkillsPane.svelte";
import { renderWithClient } from "../../test-utils/render";

const READ_AT = "2026-12-21T09:00:00.000000Z";

function source(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "acme", spec: "acme/skills", page: "https://github.com/acme/skills", repo: "acme/skills", under: "",
    verified: false, vendor: "", terms: "copy", note: "", when_connected: false, commit: "0123456789abcdef", count: 2,
    revision: 5, read_at: READ_AT, tried_at: READ_AT, reading: false, error: null, ...over,
  };
}

/** A publisher's own repository on the room's list. */
function verified(id: string, repo: string, vendor: string, revision: number, over: Record<string, unknown> = {}) {
  return source({ id, spec: repo, repo, page: `https://github.com/${repo}`, verified: true, vendor, revision, ...over });
}

function skill(id: string, name: string, description: string, over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id, name, description, path: `writing/${id}`, group: "writing", license: "MIT", files: 2, bytes: 900, scripts: 0,
    terms: "copy", about: [], ...over,
  };
}

const NOTES = skill("release-notes", "Release notes", "Write release notes from merged changes.");
const REVIEW = skill("code-review", "Code review", "Review a change before it merges.");
const TRIAGE = skill("triage", "Triage", "Sort what came in overnight.");

/** A room as the page reaches it. `sources` is what the sources answer says
 * now, `entries` each revision's skills; a test changes either as the room
 * would. Every request is kept in `asked`. */
function room(sources: Record<string, unknown>[], entries: Record<string, unknown[]>) {
  const state = {
    sources,
    entries,
    added: {} as Record<string, unknown>,
    connected: [] as string[],
    asked: [] as string[],
    onRefresh: () => {},
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      state.asked.push(`${init?.method ?? "GET"} ${url}`);
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
      if (url === "/api/admin/skills/sources/refresh") {
        state.onRefresh();
        return json({ started: true, asked_at: "2026-12-21T10:00:00.000000Z" }, 202);
      }
      if (url === "/api/admin/skills/sources") {
        return json({
          sources: state.sources, writable: true, added: state.added, connected: state.connected, verified: [],
          publishers: { atlassian: "Atlassian", aws: "AWS", datadog: "Datadog", gcp: "Google Cloud" },
        });
      }
      const hit = /^\/api\/admin\/skills\/sources\/([^/]+)\/entries\?rev=(\d+)$/.exec(url);
      if (hit && state.entries[hit[2]]) {
        return json({ id: hit[1], revision: Number(hit[2]), commit: "0123456789abcdef", skills: state.entries[hit[2]] });
      }
      return json({ error: "the room holds a newer reading of that source" }, 409);
    }),
  );
  return state;
}

function names(): (string | undefined)[] {
  return Array.from(document.querySelectorAll(".skills__name")).map((n) => n.firstChild?.textContent?.trim());
}

describe("the admin Skills page", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("opens with two reads of the room's copy, then searches and filters in the page", async () => {
    const state = room([source()], { "5": [NOTES, REVIEW] });
    state.added = { "release-notes": { source: "acme/skills", path: "writing/release-notes", commit: "0123456789abcdef" } };
    renderWithClient(SkillsPane);

    expect(await screen.findByText("Release notes")).not.toBeNull();
    expect(names()).toEqual(["Code review", "Release notes"]);
    expect(screen.getByText("In the catalog")).not.toBeNull();
    expect(screen.getByText(/2 skills, at 0123456, read/)).not.toBeNull();
    expect(state.asked).toEqual(["GET /api/admin/skills/sources", "GET /api/admin/skills/sources/acme/entries?rev=5"]);

    await fireEvent.input(screen.getByLabelText("Search the skills"), { target: { value: "merge review" } });
    expect(names()).toEqual(["Code review"]);
    await fireEvent.input(screen.getByLabelText("Search the skills"), { target: { value: "" } });
    await fireEvent.change(screen.getByLabelText("Show"), { target: { value: "added" } });
    expect(names()).toEqual(["Release notes"]);
    // Nothing a person did with the list asked the room anything.
    expect(state.asked.length).toBe(2);
  });

  it("says a new room is reading its sources for the first time, and fills in when the read lands", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = room([source({ count: 0, revision: 0, read_at: null, tried_at: null, commit: "" })], {});
    renderWithClient(SkillsPane);

    expect(await screen.findByText(/Reading sources for the first time/)).not.toBeNull();
    expect(screen.getByText("reading for the first time")).not.toBeNull();

    // The room's first read lands; the page, still asking, shows it.
    state.sources = [source({ count: 1, revision: 7 })];
    state.entries = { "7": [TRIAGE] };
    await vi.advanceTimersByTimeAsync(2_100);

    expect(await screen.findByText("Triage")).not.toBeNull();
    expect(screen.queryByText(/Reading sources for the first time/)).toBeNull();
  });

  it("refreshes in the background and moves to the new revision when the read ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = room([source()], { "5": [NOTES, REVIEW] });
    renderWithClient(SkillsPane);
    await screen.findByText("Release notes");

    // The press comes straight back; the read is still under way in the room.
    state.onRefresh = () => {
      state.sources = [source({ reading: true })];
    };
    await fireEvent.click(screen.getByRole("button", { name: "Check the sources for new skills" }));
    const button = await screen.findByRole("button", { name: "Refreshing in the background" });
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(names()).toEqual(["Code review", "Release notes"]);   // what the room holds stays on the page

    // The read ends with a new skill: a new revision, which the page asks for.
    state.sources = [source({ count: 3, revision: 6, tried_at: "2026-12-21T10:00:05.000000Z", read_at: "2026-12-21T10:00:05.000000Z" })];
    state.entries["6"] = [NOTES, REVIEW, TRIAGE];
    await vi.advanceTimersByTimeAsync(2_100);

    expect(await screen.findByText("Triage")).not.toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Check the sources for new skills" })).not.toBeNull());
    expect(state.asked.filter((a) => a.startsWith("POST"))).toEqual(["POST /api/admin/skills/sources/refresh"]);
    expect(state.asked).toContain("GET /api/admin/skills/sources/acme/entries?rev=6");
  });

  it("says why a source could not be read and goes on showing the copy the room has", async () => {
    room(
      [source({ error: "acme/skills could not be read: github.com did not answer (ConnectError)", tried_at: "2026-12-21T12:00:00.000000Z" })],
      { "5": [NOTES, REVIEW] },
    );
    renderWithClient(SkillsPane);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("acme/skills could not be read: github.com did not answer (ConnectError)");
    expect(alert.textContent).toContain("The list shows what the room read");
    expect(await screen.findByText("Release notes")).not.toBeNull();
    expect(screen.getByText(/the last read failed/)).not.toBeNull();
  });

  it("marks a publisher's own skills Verified, links one that may not be copied, and keeps to the room's connections", async () => {
    const state = room(
      [
        verified("dd", "datadog-labs/agent-skills", "datadog", 5),
        verified("twg", "atlassian/twg-cli", "atlassian", 6, { spec: "atlassian/twg-cli:skills", under: "skills", terms: "link" }),
        // Google Cloud's long list is read, and listed only when the page is kept to the room's connections.
        verified("cloud", "google/skills", "gcp", 7, { when_connected: true }),
        source({ revision: 8 }),
      ],
      {
        "5": [skill("dd-monitors", "Monitors", "Manage monitors.")],
        "6": [skill("twg-plan", "Plan", "Plan the work.", { path: "skills/twg-plan", terms: "link" })],
        "7": [skill("gke-basics", "GKE basics", "Run a cluster.")],
        // Named for AWS; the other one only mentions it.
        "8": [skill("aws-notes", "AWS notes", "Notes.", { about: ["aws"] }), skill("standup", "Standup", "Posts to AWS.")],
      },
    );
    state.connected = ["aws", "gcp"];
    renderWithClient(SkillsPane);

    expect(await screen.findByText("Monitors")).not.toBeNull();
    expect(names()).toEqual(["AWS notes", "Monitors", "Plan", "Standup"]);
    expect(screen.getAllByText("Verified · Datadog").length).toBeGreaterThan(0);
    // Three can be copied. The fourth has a link to its publisher at the version listed, and no Add.
    expect(screen.getAllByRole("button", { name: "Add" }).length).toBe(3);
    const link = screen.getByRole("link", { name: "Open at Atlassian" });
    expect(link.getAttribute("href")).toBe("https://github.com/atlassian/twg-cli/tree/0123456789abcdef/skills/twg-plan");

    // The vendor's own skills first, then the one named for a connected vendor. Nothing more is asked of the room.
    const asked = state.asked.length;
    await fireEvent.click(screen.getByLabelText(/For this room's connections \(2\)/));
    expect(names()).toEqual(["GKE basics", "AWS notes"]);
    expect(state.asked.length).toBe(asked);
  });
});
