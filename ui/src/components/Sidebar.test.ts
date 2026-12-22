// @vitest-environment jsdom
import { screen } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Sidebar from "./Sidebar.svelte";
import { renderWithClient, stubFetch } from "../test-utils/render";

const props = { active: "dashboard" as const, onnewagent: () => {}, onprefetch: () => {} };

beforeEach(() => {
  vi.unstubAllGlobals();
});

describe("Sidebar links to other apps", () => {
  it("draws the server's links after the room's own, opening in a new tab", async () => {
    stubFetch({
      "/api/whoami": { sidebar_links: [{ label: "Chat", url: "https://box.example.com:2/", icon: "chat" }] },
      "/api/": {},
    });
    renderWithClient(Sidebar, props);
    const chat = await screen.findByRole("link", { name: /^Chat/ });
    expect(chat.getAttribute("href")).toBe("https://box.example.com:2/");
    expect(chat.getAttribute("target")).toBe("_blank");
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
  });

  it("is only the room's own entries when there are none", async () => {
    stubFetch({ "/api/": {} });
    renderWithClient(Sidebar, props);
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
  });
});
