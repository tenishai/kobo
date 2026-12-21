// @vitest-environment jsdom
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Setup from "./Setup.svelte";
import { navigate, route } from "../lib/router.svelte";
import { renderWithClient } from "../test-utils/render";

// The first finish ends on a done state: the room is ready, one button goes
// on to the first agent, and the person is shown where their own assistant
// connects. The form's own steps are the API's to pin; this walks the
// shortest way through them to reach the end.

const CONNECTION = {
  mode: "local",
  url: "http://localhost:8080/mcp",
  command: "claude mcp add --transport http kobo http://localhost:8080/mcp",
  note: "This room has no sign-in, so your assistant connects from this computer and acts as you.",
};

const PLACES = [
  { id: "openai", label: "OpenAI", address: "https://api.openai.com/v1", key: "needed", kind: "key", key_prefix: "sk-", key_url: "https://platform.openai.com/api-keys" },
  { id: "address", label: "Another address", address: "", key: "optional", kind: "address", key_prefix: "", key_url: "" },
];

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
}

describe("Setup", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    navigate({ page: "dashboard" });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const post = init?.method === "POST";
        if (url.includes("/api/mcp/connection")) return json(CONNECTION);
        if (url.includes("/api/setup/models")) return json({ address: "http://10.0.0.5:8000", host: "10.0.0.5", models: ["llama-3"], suggested: "llama-3" });
        if (url.includes("/api/setup") && post) return json({ connection: "c1", offered: ["llama-3"], failed: [] });
        if (url.includes("/api/setup")) return json({ needed: true, admin: true, admin_panel: false, places: PLACES });
        return json({});
      }),
    );
  });

  it("ends the first setup on a done state that says where your assistant connects", async () => {
    renderWithClient(Setup);
    await fireEvent.click(await screen.findByRole("radio", { name: /A model you run yourself/ }));
    await fireEvent.input(screen.getByPlaceholderText("http://10.0.0.5:8000"), { target: { value: "http://10.0.0.5:8000" } });
    await fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await fireEvent.click(await screen.findByRole("button", { name: "Finish" }));

    expect((await screen.findByRole("heading", { name: "Your room is ready" })).tagName).toBe("H1");
    expect(screen.getByText("llama-3 can now run agents.")).not.toBeNull();
    await waitFor(() => expect(route.page).toBe("setup"));
    expect(await screen.findByText(CONNECTION.url)).not.toBeNull();
    expect(screen.getByText(CONNECTION.command)).not.toBeNull();

    await fireEvent.click(screen.getByRole("button", { name: "Make your first agent" }));
    await waitFor(() => expect(route.page).toBe("dashboard"));
    expect(screen.queryByText("Your room is ready")).toBeNull();
  });
});
