// @vitest-environment jsdom
// The Helper model row under Model: the helpers an admin allows with the
// room's default marked and chosen for an agent that follows the room, a last
// row for no helper, whose value it is with the way back to the room's, one
// Save that is live only when the choice differs, and the sentence an agent
// on an older runtime reads in place of the list.
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import { renderWithClient } from "../test-utils/render";
import HelperModelSetting from "./HelperModelSetting.svelte";

const HAIKU = { id: "vertex_ai/claude-haiku-4-5", label: "Claude Haiku 4.5", provider_tag: "GCP", available: true, reason: null };
const FLASH = { id: "vertex_ai/gemini-2.5-flash", label: "Gemini 2.5 Flash", provider_tag: "GCP", available: true, reason: null };
// An agent that follows the room, whose default is Haiku.
const ROW = {
  helper: HAIKU.id, helper_label: HAIKU.label, custom: false, options: [HAIKU, FLASH], default: HAIKU.id,
  default_label: HAIKU.label, in_force: true, off: null, min_runtime: "0.17.0",
};

/** The room as the server keeps it: a helper of its own, no helper, or back on the room's default. */
function stub(row: Record<string, unknown>): void {
  let held = row;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PUT") {
        const sent = JSON.parse(String(init.body)) as { model?: string | null; custom?: boolean };
        const helper = sent.custom === false ? HAIKU.id : (sent.model ?? null);
        held = { ...held, helper, helper_label: helper === FLASH.id ? FLASH.label : helper ? HAIKU.label : null, custom: sent.custom !== false };
        return new Response(JSON.stringify({ ...held, restarting: true }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify(held), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
}

const sent = (): unknown[] =>
  vi.mocked(fetch).mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "PUT")
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)));
const radios = (): [string, boolean][] => (screen.getAllByRole("radio") as HTMLInputElement[]).map((r) => [r.value, r.checked]);
const save = (): HTMLButtonElement => screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;

afterEach(() => vi.unstubAllGlobals());

describe("HelperModelSetting", () => {
  it("shows the room's default chosen and marked, saves a helper of its own, and goes back to the room's", async () => {
    stub(ROW);
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    await screen.findByRole("button", { name: "Save" });
    // The room's default is chosen and marked; no helper is last and never chosen for it.
    expect(radios()).toEqual([[HAIKU.id, true], [FLASH.id, false], ["", false]]);
    expect((screen.getAllByRole("radio")[0].closest("label") as HTMLElement).textContent).toContain("Room default");
    expect(screen.getByText("No helper. Its own model does these tasks.")).not.toBeNull();
    expect(screen.getByText("The room's value")).not.toBeNull();
    expect(screen.queryByRole("button", { name: /Use the room's/ })).toBeNull();
    expect(screen.getByText("Used for small side tasks such as deciding what to remember.")).not.toBeNull();
    expect(save().disabled).toBe(true);

    // Another helper is its own value.
    await fireEvent.click(screen.getAllByRole("radio")[1]);
    expect(screen.getByText("Its own value")).not.toBeNull();
    expect(save().disabled).toBe(false);
    await fireEvent.click(save());
    await waitFor(() => expect(sent()).toEqual([{ model: FLASH.id }]));
    await waitFor(() => expect(save().disabled).toBe(true));
    expect(radios()).toEqual([[HAIKU.id, false], [FLASH.id, true], ["", false]]);
    expect(screen.getByText("Its own value")).not.toBeNull();

    // The way back to the room's.
    await fireEvent.click(screen.getByRole("button", { name: "Use the room's Claude Haiku 4.5" }));
    expect(radios()[0]).toEqual([HAIKU.id, true]);
    expect(screen.getByText("The room's value")).not.toBeNull();
    await fireEvent.click(save());
    await waitFor(() => expect(sent()[1]).toEqual({ custom: false }));
    await waitFor(() => expect(save().disabled).toBe(true));
    expect(screen.getByText("The room's value")).not.toBeNull();
  });

  it("saves no helper as its own value, and offers the room's to an agent that holds the default as its own", async () => {
    stub({ ...ROW, custom: true });
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    // Its own value is the model the room defaults to: nothing to save, and the way to follow the room.
    await screen.findByRole("button", { name: "Use the room's Claude Haiku 4.5" });
    expect(screen.getByText("Its own value")).not.toBeNull();
    expect(radios()[0]).toEqual([HAIKU.id, true]);
    expect(save().disabled).toBe(true);

    await fireEvent.click(screen.getByRole("radio", { name: "No helper. Its own model does these tasks." }));
    await fireEvent.click(save());
    await waitFor(() => expect(sent()).toEqual([{ model: null }]));
    await waitFor(() => expect(radios()).toEqual([[HAIKU.id, false], [FLASH.id, false], ["", true]]));
    expect(screen.getByText("Its own value")).not.toBeNull();
  });

  it("says when an agent that follows the room has not restarted with the default yet", async () => {
    stub({ ...ROW, helper: null, helper_label: null, in_force: false });
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    expect(await screen.findByText("Not in force yet. The agent restarts with it.")).not.toBeNull();
    expect(radios()[0]).toEqual([HAIKU.id, true]);
  });

  it("lists a helper the agent cannot take with the reason, not to be picked, and says what to do when it is the room's", async () => {
    const reason = "Not served where this agent's model is";
    stub({
      ...ROW, helper: null, helper_label: null, in_force: false, options: [{ ...HAIKU, available: false, reason }, FLASH],
      waiting: "The room's helper model, Claude Haiku 4.5, is not served where this agent's own model is.",
    });
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    expect(await screen.findByText("This agent cannot take the room's helper model. Pick another, or change its model.")).not.toBeNull();
    expect(screen.queryByText("Not in force yet. The agent restarts with it.")).toBeNull();
    const rows = screen.getAllByRole("radio") as HTMLInputElement[];
    expect([rows[0].disabled, rows[1].disabled]).toEqual([true, false]);
    expect((rows[0].closest("label") as HTMLElement).textContent).toContain(reason);
    expect(save().disabled).toBe(true);

    // Another helper is its own value, and can be saved.
    await fireEvent.click(rows[1]);
    expect(save().disabled).toBe(false);
    await fireEvent.click(save());
    await waitFor(() => expect(sent()).toEqual([{ model: FLASH.id }]));
  });

  it("says the runtime must be updated first, with no list", async () => {
    stub({ ...ROW, helper: null, helper_label: null, in_force: null, off: "runtime" });
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    expect(await screen.findByText("Update the runtime to 0.17.0 or later to choose one.")).not.toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("reads as before when the room offers no helper", async () => {
    stub({ ...ROW, helper: null, helper_label: null, options: [], default: null, default_label: null });
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    expect(await screen.findByText("No helper models are offered yet. An admin picks them under Models.")).not.toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
  });

  it("shows the name and whose value it is to someone who cannot change it, and locks the list on a frozen agent", async () => {
    stub(ROW);
    const first = renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: false });
    expect(await screen.findByText("Claude Haiku 4.5")).not.toBeNull();
    expect(screen.getByText("The room's value")).not.toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    first.unmount();

    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true, frozen: true });
    await screen.findByRole("button", { name: "Save" });
    expect((screen.getAllByRole("radio") as HTMLInputElement[]).every((r) => r.disabled)).toBe(true);
  });
});
