// @vitest-environment jsdom
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ConnectAssistantCard from "./ConnectAssistantCard.svelte";
import GettingStarted from "../pages/GettingStarted.svelte";
import { navigate } from "../lib/router.svelte";
import { renderWithClient, stubFetch } from "../test-utils/render";

// The card shows what `GET /api/mcp/connection` answers and adds nothing of
// its own, so these stub that one route. Its shape is pinned on the API side
// (api/tests/test_wire_shapes.py).

const SIGNED_IN = {
  mode: "session",
  url: "https://room.example.com/mcp",
  command: "claude mcp add --transport http kobo https://room.example.com/mcp",
  note: "Your assistant opens a page of this room. Sign in if it asks, then press Allow.",
};

const ELSEWHERE = {
  mode: "local",
  note: "This room has no sign-in, so it answers an assistant only on the computer it runs on. Open the room there to see its address.",
};

const GUIDE = {
  sections: [
    { id: "before-you-start", title: "Before you start", summary: "What the room is.", body: "Read this first.\n" },
    { id: "from-your-own-assistant", title: "From your own assistant", summary: "Connect it.", body: "## Connect\n\nAdd the room.\n" },
  ],
};

describe("ConnectAssistantCard", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    Reflect.deleteProperty(navigator, "clipboard");
  });

  it("shows the address, the one command and what to do in any other assistant", async () => {
    stubFetch({ "/api/mcp/connection": SIGNED_IN });
    renderWithClient(ConnectAssistantCard);

    expect((await screen.findByRole("heading", { name: "Connect your assistant" })).tagName).toBe("H2");
    expect(screen.getByText(SIGNED_IN.note)).not.toBeNull();
    expect(screen.getByText(SIGNED_IN.url).tagName).toBe("CODE");
    expect(screen.getByText(SIGNED_IN.command).tagName).toBe("CODE");
    expect(screen.getByText("In any other assistant, add a remote MCP server with this address.")).not.toBeNull();
  });

  it("copies the address and the command, each from its own button", async () => {
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    stubFetch({ "/api/mcp/connection": SIGNED_IN });
    renderWithClient(ConnectAssistantCard);

    const address = await screen.findByRole("button", { name: "Copy the address" });
    await fireEvent.click(address);
    await waitFor(() => expect(address.textContent?.trim()).toBe("Copied"));
    await fireEvent.click(screen.getByRole("button", { name: "Copy the command" }));
    expect(writeText.mock.calls.map((call) => call[0])).toEqual([SIGNED_IN.url, SIGNED_IN.command]);
  });

  it("says why there is no address when the room cannot be reached from here", async () => {
    stubFetch({ "/api/mcp/connection": ELSEWHERE });
    renderWithClient(ConnectAssistantCard);

    expect(await screen.findByText(ELSEWHERE.note)).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Copy the address" })).toBeNull();
    expect(screen.queryByText(/add a remote MCP server/)).toBeNull();
  });

  it("opens the guide's section about your own assistant, and no other", async () => {
    stubFetch({ "/api/guide": GUIDE, "/api/mcp/connection": SIGNED_IN });
    navigate({ page: "getting-started", section: "from-your-own-assistant" });
    const page = renderWithClient(GettingStarted);
    expect(await screen.findByText(SIGNED_IN.url)).not.toBeNull();
    page.unmount();

    navigate({ page: "getting-started", section: "before-you-start" });
    renderWithClient(GettingStarted);
    await screen.findByText("Read this first.");
    expect(screen.queryByRole("heading", { name: "Connect your assistant" })).toBeNull();
  });
});
