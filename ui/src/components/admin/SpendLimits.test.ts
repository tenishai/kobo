// @vitest-environment jsdom
// Monthly spend limits under the Usage table: what each row says about its
// limit, and what a save sends. The three choices for an agent are three
// different bodies, and the room reads them apart.
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SpendLimits from "./SpendLimits.svelte";
import { renderWithClient, stubFetch } from "../../test-utils/render";

const LIMITS = {
  measured: true, room: 50, resets: "2027-01-01",
  agents: [
    { agent: "ward", custom: true, limit: 20, spent: 21.5, keyed: true, on_gateway: true },
    { agent: "wren", custom: false, limit: 50, spent: 3, keyed: true, on_gateway: false },
    { agent: "direct", custom: false, limit: 50, spent: 0, keyed: false, on_gateway: null },
  ],
  residents: [{ resident: "chat", label: "Chat", custom: false, limit: 50, spent: 1, keyed: true, on_gateway: true }],
};

function sent(): unknown[] {
  return vi.mocked(fetch).mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "PUT")
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)));
}

describe("SpendLimits", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("says what stands in the way of a limit and sends each choice as its own body", async () => {
    stubFetch({ "/api/admin/spend/limits": { ...LIMITS, failed: [] } });
    renderWithClient(SpendLimits);

    expect(await screen.findByText(/Limit reached/)).not.toBeNull();
    expect(screen.getByText(/Not in force yet/)).not.toBeNull();
    expect(screen.getByText(/Calls its model directly/)).not.toBeNull();
    expect(screen.getByText(/\$50\.00 a month for each agent/)).not.toBeNull();

    // An agent's own amount.
    await fireEvent.click(screen.getByRole("button", { name: "Edit wren's monthly spend limit" }));
    await fireEvent.click(screen.getByLabelText("Set amount"));
    await fireEvent.input(screen.getByLabelText("US dollars a month"), { target: { value: "12.50" } });
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()).toEqual([{ agent: "wren", custom: true, limit: 12.5 }]));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // Back on the room's limit, then no limit for the room itself.
    await fireEvent.click(screen.getByRole("button", { name: "Edit ward's monthly spend limit" }));
    await fireEvent.click(screen.getByLabelText(/The room's limit/));
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()[1]).toEqual({ agent: "ward", custom: false, limit: null }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    await fireEvent.click(screen.getByLabelText("No limit"));
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()[2]).toEqual({ agent: null, limit: null }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // A program that is not an agent is named as one that is not, with no page to open.
    expect(screen.queryByRole("link", { name: "Chat" })).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Edit Chat's monthly spend limit" }));
    await fireEvent.click(screen.getByLabelText("No limit"));
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()[3]).toEqual({ resident: "chat", custom: true, limit: null }));
  });
});
