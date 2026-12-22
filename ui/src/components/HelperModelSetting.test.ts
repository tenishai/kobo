// @vitest-environment jsdom
// The Helper model row under Model: the helpers an admin allows and a first
// row for none, one Save that is live only when the choice differs, and the
// sentence an agent on an older runtime reads in place of the list.
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import { renderWithClient } from "../test-utils/render";
import HelperModelSetting from "./HelperModelSetting.svelte";

const HAIKU = { id: "vertex_ai/claude-haiku-4-5", label: "Claude Haiku 4.5", provider_tag: "GCP", available: true, reason: null };
const ROW = { helper: null, helper_label: null, options: [HAIKU], default: null, off: null, min_runtime: "0.17.0" };

function stub(row: Record<string, unknown>): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const saved = init?.method === "PUT" ? { helper: JSON.parse(String(init.body)).model, helper_label: "Claude Haiku 4.5", restarting: true } : {};
      return new Response(JSON.stringify({ ...row, ...saved }), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("HelperModelSetting", () => {
  it("lists none first and the allowed helpers, and saves once the choice differs", async () => {
    stub(ROW);
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    const save = (await screen.findByRole("button", { name: "Save" })) as HTMLButtonElement;
    const rows = screen.getAllByRole("radio") as HTMLInputElement[];
    expect(rows.map((r) => [r.value, r.checked])).toEqual([["", true], [HAIKU.id, false]]);
    expect(screen.getByText("None. It uses its own model.")).not.toBeNull();
    expect(screen.getByText("Used for small side tasks such as deciding what to remember.")).not.toBeNull();
    expect(save.disabled).toBe(true);

    await fireEvent.click(rows[1]);
    expect(save.disabled).toBe(false);
    await fireEvent.click(save);

    await waitFor(() => {
      const put = vi.mocked(fetch).mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === "PUT");
      expect(String(put?.[0])).toBe("/api/agents/clio/helper-model");
      expect(JSON.parse(String((put![1] as RequestInit).body))).toEqual({ model: HAIKU.id });
    });
    // Saved: the list shows what the room holds now, and there is nothing left to save.
    await waitFor(() => expect((screen.getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true));
    expect((screen.getAllByRole("radio")[1] as HTMLInputElement).checked).toBe(true);
    expect(screen.getByRole("button", { name: "Save" }).textContent?.trim()).toBe("Save");
  });

  it("says the runtime must be updated first, with no list", async () => {
    stub({ ...ROW, off: "runtime" });
    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true });

    expect(await screen.findByText("Update the runtime to 0.17.0 or later to choose one.")).not.toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("shows the name alone to someone who cannot change it, and locks the list on a frozen agent", async () => {
    stub({ ...ROW, helper: HAIKU.id, helper_label: "Claude Haiku 4.5" });
    const first = renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: false });
    expect(await screen.findByText("Claude Haiku 4.5")).not.toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    first.unmount();

    renderWithClient(HelperModelSetting, { agentName: "clio", canEdit: true, frozen: true });
    await screen.findByRole("button", { name: "Save" });
    expect((screen.getAllByRole("radio") as HTMLInputElement[]).every((r) => r.disabled)).toBe(true);
  });
});
