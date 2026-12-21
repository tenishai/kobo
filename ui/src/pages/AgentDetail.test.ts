// @vitest-environment jsdom
import { fireEvent, screen, waitFor, within } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AgentDetail from "./AgentDetail.svelte";
import { renderWithClient, stubFetch } from "../test-utils/render";
import { beginDelivery, reportDelivery } from "../lib/delivery.svelte";

const READY_AGENT = {
  name: "warden",
  persona: "keeper",
  team: "shared",
  purpose_tags: [],
  capability: null,
  model: "m",
  model_label: "M",
  skills: [],
  status: "ready",
  repo_full_name: null,
  error: null,
  created_at: "2026-08-17T00:00:00Z",
  steps: [],
  first_reply: null,
  slack: { app_id: null, channels: [], state: "idle" },
  destroy_visible: false,
  has_avatar: false,
  created_by: null,
  group_name: null,
  pending_learnings: 0,
  can_decide_learnings: false,
};

/** Every route AgentDetail's panels touch besides the agent itself and the
 * persona search -- shared across every fixture below since every panel
 * stays mounted regardless of which tab (or none) is active. Individual
 * tests spread this and override `/api/agents/warden` (and, where needed,
 * `/api/personas/search`) for their own fixture shape. */
const BASE_ROUTES = {
  "/api/colleagues/feed": { entries: [], truncated: false },
  "/api/agents/warden/knowledge": { files: [] },
  "/api/agents/warden/intake": { files: [] },
  "/api/agents/warden/skills": { skills: [] },
  "/api/agents/warden/tooling": {
    files: [],
    enforcement: { attested: false, locked: false, locked_file: null },
  },
  "/api/agents/warden/invites": { incoming: [], outgoing: [] },
  "/api/agents/warden/grants": { grants: [] },
  "/api/agents/warden/secrets": {
    keys: [],
    updated_at: null,
    platform: true,
    secret_name: "warden-env",
    unreadable: false,
  },
  "/api/agents/warden/env": { env: {} },
  // Edit details reads the team options the moment it opens (issue #368 put
  // the destroy and convert rows at its foot, so more tests open it).
  "/api/teams": { teams: [], default: "shared" },
  "/api/agents/warden": READY_AGENT,
  "/api/personas/search": { results: [] },
  "/api/": {},
};

// A minimal EventSource stand-in - jsdom has none, and ColleagueConversations
// (mounted unconditionally on the Chat tab, same "every panel stays mounted"
// invariant as every other panel here) opens one as soon as its list query
// resolves. This file's own tests never exercise live SSE updates (that's
// ColleagueConversations.test.ts's job, with its own richer fake); this one
// only needs to exist so the effect doesn't throw `ReferenceError:
// EventSource is not defined` partway through an otherwise-unrelated test.
class NoopEventSource {
  constructor(_url: string) {}
  addEventListener(): void {}
  removeEventListener(): void {}
  close(): void {}
}

/** Opens the portrait menu (agent-page redesign, 2026-10-31): the avatar is
 * its trigger, and the portrait actions are not in the DOM until it opens.
 * Edit details is a button of its own in the header now. */
async function openHeaderMenu(): Promise<void> {
  await fireEvent.click(screen.getByRole("button", { name: "Change portrait" }));
}

/** One item in the Harness tab's own section list. Matched inside its nav
 * so a section never collides with the panel heading of the same name. */
function harnessItem(label: string): HTMLElement {
  return within(screen.getByRole("navigation", { name: "Harness sections" })).getByRole(
    "button",
    { name: new RegExp(`^${label}`) },
  );
}

describe("AgentDetail tabs", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", NoopEventSource);
    location.hash = "#/agents/warden";
    // `parseHash`/`route` (router.svelte.ts) only resync on a real
    // `hashchange` event (or `navigate`, which needs the module already
    // wired up) — the router module was already imported (and `route`
    // initialized from whatever the hash was at that point) well before
    // this test's `beforeEach` runs, so setting `location.hash` alone
    // doesn't retroactively update it. A manual `hashchange` dispatch
    // drives the same `sync()` listener a real navigation would.
    window.dispatchEvent(new Event("hashchange"));
    stubFetch(BASE_ROUTES);
  });

  it("defaults to Chat when ready and shows no checklist", async () => {
    // A real steps entry (same shape the provisioning fixture below uses)
    // so this actually proves the ready state HIDES an existing checklist,
    // rather than trivially finding nothing because READY_AGENT.steps is
    // normally [].
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        steps: [{ name: "clone", label: "Clone the repo", status: "pending", error: null }],
      },
    });
    renderWithClient(AgentDetail);
    const chatTab = await screen.findByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("true");
    expect(screen.queryByText("Clone the repo")).toBeNull();
  });

  it("switches tabs without unmounting the panel it left", async () => {
    stubFetch({ ...BASE_ROUTES, "/api/agents/warden": { ...READY_AGENT, can_decide_learnings: true } });
    renderWithClient(AgentDetail);
    const chatTab = await screen.findByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("true");

    // Ready is the one status where every tab trigger is reachable — none
    // of them dead-end into a 409, so none should be disabled.
    for (const label of ["Chat", "Slack", "Access", "Harness", "Secrets"]) {
      expect((screen.getByRole("tab", { name: label }) as HTMLButtonElement).disabled).toBe(
        false,
      );
    }

    await fireEvent.click(screen.getByRole("tab", { name: "Harness" }));
    expect(screen.getByRole("tab", { name: "Harness" }).getAttribute("aria-selected")).toBe(
      "true",
    );
    expect(document.getElementById("panel-chat")?.hasAttribute("hidden")).toBe(true);
    expect(document.getElementById("panel-chat")).not.toBeNull();
  });

  it("puts the five grow-it sections inside Harness, not in the row", async () => {
    stubFetch({ ...BASE_ROUTES, "/api/agents/warden": { ...READY_AGENT, can_decide_learnings: true } });
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });

    // They are not tabs any more, and there is no menu left to open. Nor
    // is Settings: that tab is Secrets now (issue #368).
    for (const label of ["Learnings", "Memory", "Skills", "Guardrails", "Settings"]) {
      expect(screen.queryByRole("tab", { name: label })).toBeNull();
    }
    expect(screen.queryByRole("button", { name: /^More ▾/ })).toBeNull();

    await fireEvent.click(screen.getByRole("tab", { name: "Harness" }));
    await fireEvent.click(harnessItem("Memory"));
    expect(harnessItem("Memory").getAttribute("aria-current")).toBe("true");
    expect(document.getElementById("harness-memory")?.hasAttribute("hidden")).toBe(false);
  });

  it("has no Learnings section for an agent that keeps memory in conversation (issue #615)", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        can_decide_learnings: true,
        memory: { on: true, available: true, needs_runtime: "0.12.0" },
      },
    });
    renderWithClient(AgentDetail);

    await fireEvent.click(await screen.findByRole("tab", { name: "Harness" }));
    expect(harnessItem("Memory")).not.toBeNull();
    const nav = screen.getByRole("navigation", { name: "Harness sections" });
    expect(within(nav).queryByRole("button", { name: /^Learnings/ })).toBeNull();
  });

  it("selects no tab while provisioning and shows the checklist above the tabs", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        status: "provisioning",
        steps: [{ name: "clone", label: "Clone the repo", status: "pending", error: null }],
      },
    });
    renderWithClient(AgentDetail);
    const chatTab = await screen.findByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("false");
    expect(chatTab.hasAttribute("disabled")).toBe(true);
    expect(screen.getByText("Clone the repo")).not.toBeNull();
    // The build log is a header button (issue #368), there at every status.
    expect(screen.getByRole("button", { name: /build log/i })).not.toBeNull();
  });

  it("opens the build log in a sheet from the header, and reads it only then", async () => {
    // Listed before the bare agent route: the stub matches by substring.
    stubFetch({
      "/api/agents/warden/build-log": {
        run: { conclusion: "success", status: "completed", head_sha: "abcdef1234567" },
        log: "step one\nstep two",
      },
      ...BASE_ROUTES,
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/build-log"))).toBe(false);

    await fireEvent.click(screen.getByRole("button", { name: /build log/i }));
    const dialog = await screen.findByRole("dialog", { name: "Build log" });
    expect(await within(dialog).findByText("success")).not.toBeNull();
    expect(within(dialog).getByText(/step two/)).not.toBeNull();
  });

  it("offers the destroy on a failed agent, above the tabs it cannot open", async () => {
    // The destroy lives at the foot of Edit details, and a failed agent's
    // tabs are all dead, so there was no way to ask for it. It sits above
    // the tabs for one, under the checklist.
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        status: "failed",
        error: "setup failed",
        kind: "connected",
        destroy_visible: true,
      },
    });
    renderWithClient(AgentDetail);
    const destroy = await screen.findByRole("button", { name: "Destroy" });
    expect(destroy.closest('[role="tabpanel"]')).toBeNull();
    expect((screen.getByRole("tab", { name: "Secrets" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    expect(screen.getAllByText("Destroy this agent")).toHaveLength(1);
  });

  it("offers the destroy above the tabs again when a destroy failed, since the editor rests while frozen", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        status: "destroy_failed",
        error: "the cloud identity would not go",
        destroy_visible: true,
      },
    });
    renderWithClient(AgentDetail);
    const again = await screen.findByRole("button", { name: "Destroy again" });
    expect(again.closest('[role="tabpanel"]')).toBeNull();
    expect(screen.getByText("the cloud identity would not go")).not.toBeNull();
    expect(screen.getAllByText("Destroy this agent")).toHaveLength(1);
  });

  it("shows a parked connected agent as waiting, with Resume instead of Retry", async () => {
    // Its setup pull request is open and GitHub would not let the platform
    // merge it, so a person does. The banner is
    // not an alert, it carries the reason, and Resume is the same request
    // Retry makes (the route treats waiting as a resume).
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        status: "waiting",
        kind: "connected",
        error:
          "The deploy service could not merge its setup pull request: https://github.com/o/r/pull/9. Someone who can merge in this repository has to. The room resumes on its own once it is merged.",
      },
    });
    renderWithClient(AgentDetail);
    const resume = await screen.findByRole("button", { name: "Resume" });
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    // Not an alert: the page has other polite status regions (the checklist's
    // own count line), so the banner is found from its button, not by role.
    expect(screen.queryByRole("alert")).toBeNull();
    const banner = resume.closest(".waiting-banner");
    expect(banner).not.toBeNull();
    expect(banner?.getAttribute("role")).toBe("status");
    expect(banner?.textContent).toContain("pull/9");
  });

  it("offers no destroy on a failed agent to someone who may not destroy it", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        status: "failed",
        error: "setup failed",
        destroy_visible: false,
      },
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("button", { name: "Retry" });
    expect(screen.queryByRole("button", { name: "Destroy" })).toBeNull();
  });

  it("offers no destroy while an agent is still being built", async () => {
    // The room refuses a destroy mid-build, so the page does not offer one.
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, status: "provisioning", destroy_visible: true },
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Secrets" });
    expect(screen.queryByRole("button", { name: "Destroy" })).toBeNull();
    // Not behind Edit details either: the editor opens while building, and
    // a destroy row there would be one the room refuses.
    await fireEvent.click(screen.getByRole("button", { name: /Edit details/ }));
    await screen.findByRole("dialog", { name: "Edit details" });
    expect(screen.queryByText("Destroy this agent")).toBeNull();
  });

  it("disables every tab trigger while provisioning, so a click can't dead-end into a 409", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, status: "provisioning", can_decide_learnings: true },
    });
    renderWithClient(AgentDetail);
    const chatTab = await screen.findByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("false");

    const harnessTab = screen.getByRole("tab", { name: "Harness" }) as HTMLButtonElement;
    const settingsTab = screen.getByRole("tab", { name: "Secrets" }) as HTMLButtonElement;
    const slackTab = screen.getByRole("tab", { name: "Slack" }) as HTMLButtonElement;
    expect((chatTab as HTMLButtonElement).disabled).toBe(true);
    expect(harnessTab.disabled).toBe(true);
    expect(settingsTab.disabled).toBe(true);
    expect(slackTab.disabled).toBe(true);

    // A disabled trigger can't be selected at all — no default tab was
    // chosen either (defaultTab returns null for a non-ready status), so
    // clicking just leaves every trigger unselected.
    await fireEvent.click(harnessTab);
    expect(harnessTab.getAttribute("aria-selected")).toBe("false");
  });

  it("does not auto-select a tab while destroying, but tabs stay clickable (frozen makes read-only content reachable)", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, status: "destroying", destroy_visible: true },
    });
    renderWithClient(AgentDetail);
    const chatTab = await screen.findByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("false");
    expect((chatTab as HTMLButtonElement).disabled).toBe(false);

    await fireEvent.click(chatTab);
    expect(chatTab.getAttribute("aria-selected")).toBe("true");
  });

  it("asks the room nothing about skills until the Skills section is the one showing", async () => {
    // Every tab and every Harness section is mounted when the page opens.
    // The Skills section used to ask for the agent's skills, the teams, a
    // catalog search and suggestions on every page load, whoever was looking.
    const skillsAsked = (): string[] =>
      vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/skills"));
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });
    await fireEvent.click(screen.getByRole("tab", { name: "Harness" }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(skillsAsked()).toEqual([]);

    await fireEvent.click(harnessItem("Skills"));
    await vi.waitFor(() => {
      expect(skillsAsked().sort()).toEqual(["/api/agents/warden/skills", "/api/skills/catalog"]);
    });
  });

  it("remembers the tab and the harness section in the hash", async () => {
    renderWithClient(AgentDetail);
    await fireEvent.click(await screen.findByRole("tab", { name: "Harness" }));
    await fireEvent.click(harnessItem("Skills"));

    await vi.waitFor(() => {
      expect(location.hash).toBe("#/agents/warden/harness/skills");
    });
  });

  it("opens on the tab and section the hash names", async () => {
    location.hash = "#/agents/warden/harness/tooling";
    window.dispatchEvent(new Event("hashchange"));
    renderWithClient(AgentDetail);

    const harnessTab = await screen.findByRole("tab", { name: "Harness" });
    expect(harnessTab.getAttribute("aria-selected")).toBe("true");
    expect(harnessItem("Guardrails").getAttribute("aria-current")).toBe("true");
    expect(screen.getByRole("tab", { name: "Chat" }).getAttribute("aria-selected")).toBe(
      "false",
    );
  });

  it("ignores a hash naming a tab this room does not have", async () => {
    // A stale bookmark from before the harness wave: the page falls back to
    // its default rather than selecting nothing.
    location.hash = "#/agents/warden/overview";
    window.dispatchEvent(new Event("hashchange"));
    renderWithClient(AgentDetail);

    const chatTab = await screen.findByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("true");
  });

  it("lands a bookmark to the old Settings tab on Secrets (issue #368)", async () => {
    location.hash = "#/agents/warden/settings";
    window.dispatchEvent(new Event("hashchange"));
    renderWithClient(AgentDetail);

    const secretsTab = await screen.findByRole("tab", { name: "Secrets" });
    expect(secretsTab.getAttribute("aria-selected")).toBe("true");
    await vi.waitFor(() => {
      expect(location.hash).toBe("#/agents/warden/secrets");
    });
  });

  it("preserves the selected tab across a destroy transition", async () => {
    // `client` (exposed by `renderWithClient`) re-resolves the same agent
    // query with a destroying status, the same way a real poll would
    // (status.ts keeps polling while an agent is non-terminal) -- this
    // forces that re-resolution deterministically rather than faking
    // timers around the real interval.
    const { client } = renderWithClient(AgentDetail);
    const slackTab = await screen.findByRole("tab", { name: "Slack" });
    await fireEvent.click(slackTab);
    expect(slackTab.getAttribute("aria-selected")).toBe("true");

    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, status: "destroying", destroy_visible: true },
    });
    await client.invalidateQueries({ queryKey: ["agents", "warden"] });

    await screen.findByText("This agent is being destroyed.");
    const slackTabAfter = screen.getByRole("tab", { name: "Slack" });
    expect(slackTabAfter.getAttribute("aria-selected")).toBe("true");
  });

  it("shows the Slack tab, and renders the setup section unconditionally inside it", async () => {
    // Slack self-service (2026-08-17): the setup section (manifest reveal,
    // instructions, three paste fields) renders for every signed-in user
    // now, no gate. The agent payload's old visibility flag for the setup
    // lane is gone entirely, and AgentDetail no longer threads any such
    // prop into SlackPanel.
    renderWithClient(AgentDetail);
    const slackTab = await screen.findByRole("tab", { name: "Slack" });
    await fireEvent.click(slackTab);
    expect(screen.getByRole("button", { name: "Show the manifest" })).not.toBeNull();
    expect(screen.getByLabelText("App ID")).not.toBeNull();
  });

  it("reads Restarting, in amber, while the cluster says the agent is mid-restart, never Down", async () => {
    // A change the owner asked for takes the agent off for a minute by
    // design (2026-11-01): the banner and the header pill say restarting,
    // and the red Down banner with its dashboard link stays away.
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        health: { state: "down", reason: "0 of 1 running", checked_at: "2026-11-01T10:01:00Z", rolling: true },
      },
    });
    renderWithClient(AgentDetail);
    expect(await screen.findByText("This agent is restarting. Back in about a minute.")).toBeTruthy();
    expect(screen.queryByText(/^This agent is down/)).toBeNull();
    expect(screen.getByText("restarting")).toBeTruthy();
  });

  it("freezes every control while a change this page pushed is still on its way", async () => {
    // Mutation gate (issue #290): a save that is building or rolling rests
    // the controls the way destroy does, and the banner says why. Reading
    // (the tabs) stays open.
    beginDelivery("warden", "abc123def456");
    try {
      renderWithClient(AgentDetail);
      await screen.findByText(/^Updating: the changes you made are on their way/);
      // The chat box answers for the whole page: it rests on `frozen` alone.
      expect(
        (screen.getByLabelText("Your message") as HTMLTextAreaElement).disabled,
      ).toBe(true);
      expect(
        (screen.getByRole("button", { name: "Start a shared thread" }) as HTMLButtonElement)
          .disabled,
      ).toBe(true);
      expect((screen.getByRole("tab", { name: "Harness" }) as HTMLButtonElement).disabled).toBe(
        false,
      );
      expect(screen.queryByText("This agent is being destroyed.")).toBeNull();
    } finally {
      // A failed delivery unfreezes the page (and leaves the next test a
      // quiet record).
      reportDelivery("warden", "abc123def456", "failed");
    }
    await waitFor(() => {
      expect(
        (screen.getByLabelText("Your message") as HTMLTextAreaElement).disabled,
      ).toBe(false);
    });
  });

  it("renders frozen panels and one notice while destroying", async () => {
    // Same ordering discipline as the beforeEach above: specific subpaths
    // before the bare agent route, since stubFetch matches by
    // `url.includes` — "/api/agents/warden" alone would also answer
    // "/api/agents/warden/knowledge" etc. with this agent payload, which
    // isn't shaped like those endpoints' real responses and leaves those
    // panels' queries permanently pending instead of settled.
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": {
        ...READY_AGENT,
        status: "destroying",
        destroy_visible: true,
        can_decide_learnings: true,
      },
    });
    renderWithClient(AgentDetail);
    expect(await screen.findByText("This agent is being destroyed.")).not.toBeNull();
    // Let MemoryPanel's own knowledge/intake queries (mounted alongside the
    // notice, since every panel stays mounted per the tab invariant) settle
    // past their initial Skeleton — otherwise those transient loading
    // indicators (also role="status") would inflate the count below.
    await new Promise((resolve) => setTimeout(resolve, 50));
    // One destroy announcer, not two: this used to be DangerZone's own
    // "Destroying this agent…" role="status" line duplicating this notice
    // (fixed by dropping DangerZone's live-region attributes — the visible
    // text stays, see DangerZone.svelte). StepChecklist's own step-count
    // announcer ("N of N steps done") is a separate, pre-existing
    // role="status", but it no longer renders at all while frozen (the
    // checklist is gated on `!isFrozen` now), so there is nothing left to
    // exclude here — kept anyway as a defensive filter.
    const destroyAnnouncers = screen
      .getAllByRole("status")
      .filter((el) => !el.classList.contains("step-checklist__sr-only"));
    expect(destroyAnnouncers).toHaveLength(1);
    const chatTab = screen.getByRole("tab", { name: "Chat" });
    expect(chatTab.getAttribute("aria-selected")).toBe("false");
    // Destruction leaves read-only content reachable, Harness included.
    await fireEvent.click(screen.getByRole("tab", { name: "Harness" }));
    expect(harnessItem("Memory")).not.toBeNull();
    await fireEvent.click(chatTab);
    await openHeaderMenu();
    const avatarButton = screen.getByRole("button", { name: /give warden a face/i });
    expect((avatarButton as HTMLButtonElement).disabled).toBe(true);

    // Frozen (destroying/destroy_failed) is the one non-ready status where
    // tabs stay fully clickable — the destruction ruling makes read-only
    // content reachable even though it's not "ready"; only per-panel
    // CONTROLS (like the avatar button above) freeze, never the tabs
    // themselves.
    for (const label of ["Chat", "Slack", "Harness", "Secrets"]) {
      expect((screen.getByRole("tab", { name: label }) as HTMLButtonElement).disabled).toBe(
        false,
      );
    }
  });

  it("keeps the destroy out of every tab: it lives at the foot of Edit details (issue #368)", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, destroy_visible: true },
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });

    // It used to be a sibling of the tab strip, so it rendered under
    // whichever tab somebody had open -- including Chat, which is where
    // most visits start. Then a Settings row; now behind Edit details.
    for (const id of ["panel-chat", "panel-secrets", "panel-harness"]) {
      expect(document.getElementById(id)?.textContent).not.toContain("Destroy this agent");
    }

    await fireEvent.click(screen.getByRole("button", { name: /Edit details/ }));
    const dialog = await screen.findByRole("dialog", { name: "Edit details" });
    expect(within(dialog).getByText("Destroy this agent")).not.toBeNull();
    expect(within(dialog).getByRole("button", { name: "Destroy" })).not.toBeNull();
  });

  it("gives a connected agent the same Edit details: its one line, and the destroy at the foot", async () => {
    stubFetch({
      // First, so the save is not answered by the agent's own route.
      "/api/agents/warden/metadata": {
        team: "shared",
        purpose_tags: [],
        capability: "Answers questions about the billing export.",
        group: "shared",
        sha: null,
      },
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, kind: "connected", destroy_visible: true },
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("heading", { name: "warden" });

    await fireEvent.click(await screen.findByRole("button", { name: /Edit details/ }));
    const dialog = await screen.findByRole("dialog", { name: "Edit details" });
    // What the room composed is not drawn for one.
    expect(within(dialog).queryByLabelText("Team")).toBeNull();
    expect(within(dialog).queryByLabelText("Purpose tags")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Regenerate" })).toBeNull();
    expect(within(dialog).getByText("Destroy this agent")).not.toBeNull();
    expect(document.getElementById("panel-secrets")?.textContent ?? "").not.toContain(
      "Destroy this agent",
    );

    await fireEvent.input(within(dialog).getByLabelText("What it does"), {
      target: { value: "Answers questions about the billing export." },
    });
    await fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      const call = vi
        .mocked(fetch)
        .mock.calls.find(([url]) => String(url).includes("/metadata"));
      expect(JSON.parse(String(call?.[1]?.body))).toEqual({
        capability: "Answers questions about the billing export.",
      });
    });
    // Nothing was delivered anywhere, so there is no chip to wait on.
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit details" })).toBeNull());
  });

  it('shows a "Download the portrait" link, with the per-agent filename, when has_avatar is true', async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...READY_AGENT, has_avatar: true },
    });
    renderWithClient(AgentDetail);
    // The portrait actions are items in the header's overflow menu now —
    // waiting for Chat confirms the page finished mounting, then the menu
    // opens.
    await screen.findByRole("tab", { name: "Chat" });
    await openHeaderMenu();

    const link = (await screen.findByRole("link", {
      name: "Download the portrait",
    })) as HTMLAnchorElement;
    expect(link.getAttribute("download")).toBe("warden-portrait.png");
    expect(link.getAttribute("href")).toContain("/api/agents/warden/avatar");
    // The download is the full picture; the header shows the small copy.
    expect(link.getAttribute("href")).not.toContain("size=small");
  });

  it('hides "Download the portrait" when has_avatar is false (nothing to download yet)', async () => {
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });
    await openHeaderMenu();

    expect(screen.queryByRole("link", { name: "Download the portrait" })).toBeNull();
  });

  it('a file over the 2 MiB cap shows the plain client-side copy and never PUTs', async () => {
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });
    await openHeaderMenu();

    const oversized = new Uint8Array(2 * 1024 * 1024 + 1);
    const file = new File([oversized], "too-big.png", { type: "image/png" });

    const input = screen.getByLabelText("Upload a portrait") as HTMLInputElement;
    await fireEvent.change(input, { target: { files: [file] } });

    expect(
      await screen.findByText("That image is too large. Two megabytes at most."),
    ).not.toBeNull();
    expect(
      vi
        .mocked(fetch)
        .mock.calls.some(
          ([url, init]) =>
            String(url).includes("/avatar") && (init as RequestInit | undefined)?.method === "PUT",
        ),
    ).toBe(false);
  });

  it('uploading a valid file shows "Uploading…" while pending, PUTs the exact raw bytes, and lands the saved note on success', async () => {
    let resolvePut!: (value: Response) => void;
    const putResponse = new Promise<Response>((resolve) => {
      resolvePut = resolve;
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/api/agents/warden/avatar") && init?.method === "PUT") {
          return putResponse;
        }
        const routes: Record<string, unknown> = {
          "/api/colleagues/feed": { entries: [], truncated: false },
          "/api/agents/warden/knowledge": { files: [] },
          "/api/agents/warden/intake": { files: [] },
          "/api/agents/warden/skills": { skills: [] },
          "/api/agents/warden/tooling": {
            files: [],
            enforcement: { attested: false, locked: false, locked_file: null },
          },
          "/api/agents/warden/invites": { incoming: [], outgoing: [] },
          "/api/agents/warden/grants": { grants: [] },
          "/api/agents/warden": READY_AGENT,
          "/api/personas/search": { results: [] },
        };
        for (const [needle, payload] of Object.entries(routes)) {
          if (url.includes(needle)) {
            return new Response(JSON.stringify(payload), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );

    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });
    await openHeaderMenu();

    const pngBytes = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3]);
    const file = new File([pngBytes], "face.png", { type: "image/png" });

    const input = screen.getByLabelText("Upload a portrait") as HTMLInputElement;
    await fireEvent.change(input, { target: { files: [file] } });

    expect(await screen.findByText("Uploading…")).not.toBeNull();

    resolvePut(
      new Response(JSON.stringify({ sha: "cafefeed" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    expect(
      await screen.findByText("Saved. It'll ride along with the next update."),
    ).not.toBeNull();

    const putCall = vi
      .mocked(fetch)
      .mock.calls.find(
        ([url, init]) =>
          String(url).includes("/avatar") && (init as RequestInit | undefined)?.method === "PUT",
      );
    expect(putCall).toBeDefined();
    const sentBody = (putCall as [RequestInfo | URL, RequestInit])[1].body as ArrayBuffer;
    expect(new Uint8Array(sentBody)).toEqual(pngBytes);
  });
});

describe("AgentDetail portrait (2026-11-20)", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", NoopEventSource);
    location.hash = "#/agents/warden";
    window.dispatchEvent(new Event("hashchange"));
  });

  // Always a portrait: when the room could only draw its placeholder, the page
  // says so, and shows the new picture under its own version at once.
  it("says a new face came out as the placeholder and shows it by its version", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/api/agents/warden/avatar") && init?.method === "POST") {
          return new Response(
            JSON.stringify({ sha: "0a1b2c3d4e5f", version: "0a1b2c3d4e5f", how: "placeholder" }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        const routes: Record<string, unknown> = {
          "/api/colleagues/feed": { entries: [], truncated: false },
          "/api/agents/warden/knowledge": { files: [] },
          "/api/agents/warden/intake": { files: [] },
          "/api/agents/warden/skills": { skills: [] },
          "/api/agents/warden/tooling": {
            files: [],
            enforcement: { attested: false, locked: false, locked_file: null },
          },
          "/api/agents/warden/invites": { incoming: [], outgoing: [] },
          "/api/agents/warden/grants": { grants: [] },
          "/api/agents/warden": READY_AGENT,
          "/api/personas/search": { results: [] },
        };
        for (const [needle, payload] of Object.entries(routes)) {
          if (url.includes(needle)) {
            return new Response(JSON.stringify(payload), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );

    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });
    await openHeaderMenu();
    await fireEvent.click(screen.getByRole("button", { name: "Give warden a face" }));

    expect(
      await screen.findByText(
        "Couldn't paint a face this time, so it has a placeholder. Try New face again later.",
      ),
    ).not.toBeNull();
    const img = screen.getByRole("img", { name: "warden's picture" }) as HTMLImageElement;
    expect(img.getAttribute("src")).toBe("/api/agents/warden/avatar?v=0a1b2c3d4e5f&size=small");
  });
});

describe("AgentDetail persona soul-line (persona-naming law, hardening wave)", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", NoopEventSource);
    location.hash = "#/agents/warden";
    window.dispatchEvent(new Event("hashchange"));
  });

  it("renders the persona's NAME once the catalog search answers with a matching id, with who-they-are on the hover", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/personas/search": {
        results: [
          {
            id: "keeper",
            name: "Keeper",
            description: "a calm, steady presence who never panics",
            team: "shared",
            tags: [],
            builtin: true,
          },
        ],
      },
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });

    const header = document.querySelector(".agent-detail__header") as HTMLElement;
    // The name, never the bare id -- that is the naming law. The
    // who-they-are half no longer takes a grey line of its own (page-shell
    // wave): it rides along as the hover on the same element.
    const persona = await within(header).findByText("Keeper");
    expect(persona.getAttribute("title")).toBe(
      "Keeper -- a calm, steady presence who never panics",
    );
  });

  it("falls back to the bare persona id when the search has no entry matching it (an archived or deleted-from-catalog persona) -- picking the right entry by id, not just the first result", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/personas/search": {
        // A result set that is non-empty but contains no entry for "keeper"
        // -- pins that the lookup filters by id rather than just grabbing
        // whatever the search happens to return first.
        results: [
          {
            id: "someone-else",
            name: "Someone Else",
            description: "an unrelated persona",
            team: "shared",
            tags: [],
            builtin: true,
          },
        ],
      },
    });
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });

    // Wait for the persona search fetch to actually resolve, and for its
    // result to settle all the way through TanStack Query's cache and
    // Svelte's own reactivity, before asserting -- the fallback text (the
    // bare id, "keeper") is ALSO what's on screen during the brief window
    // before that fetch settles, so a plain `findByText("keeper")` (which
    // resolves on the FIRST match) would pass on that transient initial
    // render even under a broken id-matching implementation that naively
    // grabbed the first search result instead of filtering by id -- never
    // actually exercising the fallback decision this test means to pin. A
    // handful of drained macrotask ticks (empirically enough here, and far
    // cheaper than a fixed real-time sleep) stands in for "wait until the
    // query has settled" since the component exposes no query-state hook a
    // test could await directly.
    await vi.waitFor(() => {
      expect(
        vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/api/personas/search")),
      ).toBe(true);
    });
    for (let i = 0; i < 10; i++) {
      await new Promise((resolve) => setTimeout(resolve, 0));
    }

    const header = document.querySelector(".agent-detail__header") as HTMLElement;
    expect(within(header).getByText("keeper")).not.toBeNull();
    expect(within(header).queryByText(/Someone Else/)).toBeNull();
    expect(within(header).queryByText(/--/)).toBeNull();
  });
});

describe("AgentDetail Access tab (access-control Task C2)", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", NoopEventSource);
    location.hash = "#/agents/warden";
    window.dispatchEvent(new Event("hashchange"));
  });

  /** Every route AgentDetail's panels touch, with `/api/agents/warden/invites`
   * answering `invitesStatus`/`invitesBody` -- the one thing that decides
   * whether the Access tab shows at all (per `tabs.ts`'s own doc comment,
   * never `whoami.operator`). `/api/whoami` and the bare `/api/agents` list
   * are included unconditionally since RequestAccessCard (mounted whenever
   * invites 403s) reads both for its own-agents picker. */
  function stubAccessProbe(invitesStatus: number, invitesBody: unknown): void {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/agents/warden/invites")) {
          return new Response(JSON.stringify(invitesBody), {
            status: invitesStatus,
            headers: { "Content-Type": "application/json" },
          });
        }
        const routes: Record<string, unknown> = {
          "/api/colleagues/feed": { entries: [], truncated: false },
          "/api/agents/warden/knowledge": { files: [] },
          "/api/agents/warden/intake": { files: [] },
          "/api/agents/warden/skills": { skills: [] },
          "/api/agents/warden/tooling": {
            files: [],
            enforcement: { attested: false, locked: false, locked_file: null },
          },
          "/api/agents/warden/grants": { grants: [] },
          "/api/teams": { teams: [], default: "shared" },
          "/api/agents/warden": READY_AGENT,
          "/api/whoami": {
            email: "me@example.com",
            operator: false,
            groups: [],
            groups_unavailable: false,
          },
          "/api/agents": { agents: [], groups_unavailable: false },
          "/api/personas/search": { results: [] },
        };
        for (const [needle, payload] of Object.entries(routes)) {
          if (url.includes(needle)) {
            return new Response(JSON.stringify(payload), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
  }

  it("owner/operator (invites 200): the Access tab shows the vendors, Owners is in the header and Agent to agent in the Harness", async () => {
    stubAccessProbe(200, { incoming: [], outgoing: [] });
    renderWithClient(AgentDetail);

    const accessTab = await screen.findByRole("tab", { name: "Access" });
    expect((accessTab as HTMLButtonElement).disabled).toBe(false);
    await fireEvent.click(accessTab);

    const panel = document.getElementById("panel-access") as HTMLElement;
    // No group on this fixture (group_name: null) -- the no-group fact
    // line, not the "Everyone in <group>" one.
    expect(within(panel).getByText(/This agent is not in a group\./)).not.toBeNull();
    expect(await within(panel).findByText("What this agent can reach")).not.toBeNull();
    // People and Other agents left the tab (issue #368).
    expect(within(panel).queryByText("People")).toBeNull();
    expect(within(panel).queryByText("Other agents")).toBeNull();
    expect(within(panel).queryByRole("button", { name: "Add person" })).toBeNull();

    // Owners: a header button, with no count while nobody has been added,
    // opening the sheet.
    const owners = screen.getByRole("button", { name: "Owners" });
    expect(owners.closest(".agent-detail__header")).not.toBeNull();
    await fireEvent.click(owners);
    expect(await screen.findByRole("dialog", { name: "Owners" })).not.toBeNull();
    expect(screen.getByLabelText("Add someone by email")).not.toBeNull();

    // Agent to agent: a Harness section for this caller.
    await fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await fireEvent.click(screen.getByRole("tab", { name: "Harness" }));
    await fireEvent.click(harnessItem("Agent to agent"));
    expect(
      within(document.getElementById("harness-a2a") as HTMLElement).getByRole("button", {
        name: "Request another team's agent",
      }),
    ).not.toBeNull();

    // A caller who already administers this agent isn't shown the
    // request-access affordance meant for someone else's agent.
    expect(screen.queryByText("Request colleague access")).toBeNull();
  });

  it("counts the owners on the header button", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        const routes: Record<string, unknown> = {
          ...BASE_ROUTES,
          "/api/agents/warden/grants": {
            grants: [
              { email: "a@example.com", role: "view", added_by: "o@example.com" },
              { email: "b@example.com", role: "manage", added_by: "o@example.com" },
            ],
          },
        };
        for (const [needle, payload] of Object.entries(routes)) {
          if (url.includes(needle)) {
            return new Response(JSON.stringify(payload), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    renderWithClient(AgentDetail);

    const owners = await screen.findByRole("button", { name: /^Owners/ });
    await waitFor(() => expect(owners.textContent?.replace(/\s+/g, " ").trim()).toBe("Owners 2"));
  });

  it("stranger (invites 403): no Access tab, no Owners button, no Agent to agent, but the Request colleague access card renders instead", async () => {
    stubAccessProbe(403, { error: "Only this agent's owner or a room operator can change it." });
    renderWithClient(AgentDetail);

    await screen.findByRole("tab", { name: "Chat" });
    expect(await screen.findByText("Request colleague access")).not.toBeNull();
    expect(screen.queryByRole("tab", { name: "Access" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Owners/ })).toBeNull();
    await fireEvent.click(screen.getByRole("tab", { name: "Harness" }));
    expect(
      within(screen.getByRole("navigation", { name: "Harness sections" })).queryByRole("button", {
        name: /Agent to agent/,
      }),
    ).toBeNull();
  });

  it("a caller who owns nothing sees the explanatory copy in the request-access card, not a picker", async () => {
    stubAccessProbe(403, { error: "Only this agent's owner or a room operator can change it." });
    renderWithClient(AgentDetail);

    expect(
      await screen.findByText(/you need an agent of your own/i),
    ).not.toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });
});

describe("AgentDetail for a connected agent (design 2026-09-21)", () => {
  // A connected row as the read route serves one: no persona anybody can
  // look up, no capability, no skills, no purpose tags, and a repository
  // that belongs to its team.
  const CONNECTED_AGENT = {
    ...READY_AGENT,
    kind: "connected",
    persona: "connected",
    capability: null,
    skills: [],
    purpose_tags: [],
    repo_full_name: "acme/release-bot",
  };

  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", NoopEventSource);
    location.hash = "#/agents/warden";
    window.dispatchEvent(new Event("hashchange"));
    stubFetch({ ...BASE_ROUTES, "/api/agents/warden": CONNECTED_AGENT });
  });

  it("has the same tabs as any agent, less the Slack tab", async () => {
    renderWithClient(AgentDetail);

    await screen.findByRole("heading", { name: "warden" });
    expect(screen.queryByRole("tab", { name: "Slack" })).toBeNull();
    // Harness survives because a connected agent still runs on something,
    // and Secrets because a team's own service has exactly as many of them.
    const row = document.querySelector(".detail-tabs__list") as HTMLElement;
    expect(within(row).getAllByRole("tab").map((t) => t.textContent?.trim())).toEqual([
      "Chat",
      "Access",
      "Harness",
      "Secrets",
    ]);
  });

  it("says on its Chat tab what is missing until its code answers, then offers the box", async () => {
    const standing = (state: string, text: string) => ({
      checks: [{ id: "chat", state, line: text, at: null, pull_request: null }],
    });
    stubFetch({
      "/api/agents/warden/checks": standing("idle", "Its code does not answer chat yet."),
      ...BASE_ROUTES,
      "/api/agents/warden": CONNECTED_AGENT,
    });
    const { client } = renderWithClient(AgentDetail);

    await fireEvent.click(await screen.findByRole("tab", { name: "Chat" }));
    const panel = document.getElementById("panel-chat") as HTMLElement;
    await waitFor(() => expect(within(panel).getByText("Its code does not answer chat yet.")).not.toBeNull());
    expect(within(panel).queryByRole("textbox")).toBeNull();

    client.setQueryData(["agents", "warden", "checks"], standing("ok", "Answering chat."));
    expect(await within(panel).findByRole("textbox", { name: "Your message" })).not.toBeNull();
  });

  it("reduces its Harness to what it runs on, and says why", async () => {
    renderWithClient(AgentDetail);

    await fireEvent.click(await screen.findByRole("tab", { name: "Harness" }));
    const nav = screen.getByRole("navigation", { name: "Harness sections" });
    // Agent to agent is here too: this caller administers the agent (the
    // invites stub answers 200), and pairs are about reaching agents.
    expect(within(nav).getAllByRole("button").map((b) => b.textContent?.trim())).toEqual([
      "Model and runtime",
      "Identity and access",
      "Agent to agent",
      "Activity",
    ]);
    expect(
      screen.getByText(
        "This agent brings its own harness. The room shows what it runs on and nothing more.",
      ),
    ).not.toBeNull();
  });

  it("opens on a tab, so the page is never blank under its tab bar", async () => {
    // Not on Chat, which may hold one line and no box yet. A caller who may
    // administer it lands on Access, where what it may reach and its Slack
    // row are.
    renderWithClient(AgentDetail);

    const access = await screen.findByRole("tab", { name: "Access" });
    await waitFor(() => expect(access.getAttribute("aria-selected")).toBe("true"));
    expect(location.hash).toBe("#/agents/warden/access");
  });

  it("shows the connected marker and the repository itself as the link", async () => {
    renderWithClient(AgentDetail);

    const header = (await screen.findByRole("heading", { name: "warden" }))
      .closest(".agent-detail__header") as HTMLElement;
    expect(within(header).getByText("connected")).not.toBeNull();
    const repoLink = within(header).getByRole("link", { name: "acme/release-bot" });
    expect(repoLink.getAttribute("href")).toBe("https://github.com/acme/release-bot");
    expect(within(header).queryByText("source")).toBeNull();
  });

  it("renders nothing the room composed: no persona line and no capability sentence", async () => {
    renderWithClient(AgentDetail);

    const header = (await screen.findByRole("heading", { name: "warden" }))
      .closest(".agent-detail__header") as HTMLElement;
    expect(header.querySelector(".agent-detail__persona")).toBeNull();
    expect(header.querySelector(".agent-detail__capability")).toBeNull();
    expect(
      screen.queryByText("Not written yet. It arrives after first contact."),
    ).toBeNull();
  });

  it("shows the line its owner wrote under its name", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...CONNECTED_AGENT, capability: "Cuts the weekly release." },
    });
    renderWithClient(AgentDetail);

    const header = (await screen.findByRole("heading", { name: "warden" }))
      .closest(".agent-detail__header") as HTMLElement;
    expect(header.querySelector(".agent-detail__capability")?.textContent).toContain(
      "Cuts the weekly release.",
    );
  });

  it("keeps purpose chips off the page, since nothing here can edit them", async () => {
    // A converted row (Task 6) still carries whatever tags it had.
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...CONNECTED_AGENT, purpose_tags: ["ops", "oncall"] },
    });
    renderWithClient(AgentDetail);

    await screen.findByRole("heading", { name: "warden" });
    expect(screen.queryByText("ops")).toBeNull();
    expect(screen.queryByText("oncall")).toBeNull();
  });

  it("still keeps the Access tab when the caller may administer it", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden/invites": { incoming: [], outgoing: [] },
      "/api/agents/warden": CONNECTED_AGENT,
    });
    renderWithClient(AgentDetail);

    expect(await screen.findByRole("tab", { name: "Access" })).not.toBeNull();
  });
});

describe("AgentDetail convert to connected (design 2026-09-21)", () => {
  // The operator action for an agent the room composed whose repository has
  // stopped running the room's runtime. Offered off `destroy_visible`, the
  // operator flag the detail already carries: the server's convert gate is
  // the same operator gate that flag is computed from.
  const OPERATOR_VIEW = { ...READY_AGENT, destroy_visible: true };

  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", NoopEventSource);
    location.hash = "#/agents/warden";
    window.dispatchEvent(new Event("hashchange"));
    stubFetch({ ...BASE_ROUTES, "/api/agents/warden": OPERATOR_VIEW });
  });

  /** Opens Edit details, where both one-way changes live since issue #368,
   * and returns its dialog. */
  async function openEditDetails(): Promise<HTMLElement> {
    await screen.findByRole("tab", { name: "Chat" });
    await fireEvent.click(screen.getByRole("button", { name: /Edit details/ }));
    return screen.findByRole("dialog", { name: "Edit details" });
  }

  it("offers the action to an operator looking at a composed, ready agent", async () => {
    renderWithClient(AgentDetail);
    const dialog = await openEditDetails();

    expect(within(dialog).getByText("Convert to connected")).not.toBeNull();
    expect(within(dialog).getByRole("button", { name: "Convert" })).not.toBeNull();
  });

  it("keeps the action out of every other tab, where it used to render", async () => {
    renderWithClient(AgentDetail);
    await screen.findByRole("tab", { name: "Chat" });

    const chatPanel = document.getElementById("panel-chat") as HTMLElement;
    expect(chatPanel.textContent).not.toContain("Convert to connected");
  });

  it("asks no run mode question, since a composed agent already serves web traffic", async () => {
    renderWithClient(AgentDetail);
    await openEditDetails();
    await fireEvent.click(screen.getByRole("button", { name: "Convert" }));

    expect(screen.queryByRole("radio")).toBeNull();
    expect(
      screen.queryByText("It does not listen on a port (a chat bot or a worker)"),
    ).toBeNull();
  });

  it("drops the selected tab when the convert takes its tab away", async () => {
    // The poll right after a convert brings back a kind with no Slack tab.
    // Before this was handled, the tab stayed selected against a tab bar
    // that no longer offered it, and the panel area under it was empty.
    const { client } = renderWithClient(AgentDetail);
    const slackTab = await screen.findByRole("tab", { name: "Slack" });
    await fireEvent.click(slackTab);
    expect(slackTab.getAttribute("aria-selected")).toBe("true");

    client.setQueryData(["agents", "warden"], {
      ...OPERATOR_VIEW,
      kind: "connected",
    });
    await waitFor(() => expect(screen.queryByRole("tab", { name: "Slack" })).toBeNull());
    // ...and the page moves to a tab the agent still has, never to none.
    const selected = screen
      .getAllByRole("tab")
      .filter((tab) => tab.getAttribute("aria-selected") === "true")
      .map((tab) => tab.textContent?.trim());
    expect(selected).toEqual(["Access"]);
  });

  // The three refusals below open the editor and read its text: the row
  // has to be absent, not merely behind something.

  it("hides the action from a caller who is not an operator", async () => {
    stubFetch({ ...BASE_ROUTES, "/api/agents/warden": READY_AGENT });
    renderWithClient(AgentDetail);

    const dialog = await openEditDetails();
    expect(dialog.textContent).not.toContain("Convert to connected");
    expect(dialog.textContent).not.toContain("No way back");
  });

  it("hides the action on an agent that is already connected", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...OPERATOR_VIEW, kind: "connected" },
    });
    renderWithClient(AgentDetail);

    await screen.findByRole("heading", { name: "warden" });
    // Its editor has no such row, and the text is nowhere on the page.
    await fireEvent.click(await screen.findByRole("button", { name: /Edit details/ }));
    await screen.findByRole("dialog", { name: "Edit details" });
    expect(screen.queryByText("Convert to connected")).toBeNull();
  });

  it("hides the action while the agent is still being provisioned", async () => {
    stubFetch({
      ...BASE_ROUTES,
      "/api/agents/warden": { ...OPERATOR_VIEW, status: "provisioning" },
    });
    renderWithClient(AgentDetail);

    await screen.findByRole("heading", { name: "warden" });
    await fireEvent.click(screen.getByRole("button", { name: /Edit details/ }));
    const dialog = await screen.findByRole("dialog", { name: "Edit details" });
    expect(dialog.textContent).not.toContain("Convert to connected");
  });
});
