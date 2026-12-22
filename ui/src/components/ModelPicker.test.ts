// @vitest-environment jsdom
// The picker is one list across the clouds (kobo#405): every offered model is
// a row named as the room names it, a family's models sit together, and the
// tag after the name says where the model comes from; a model nobody serves
// cannot be picked. No row says how a model is graded.
import { render, screen } from "@testing-library/svelte";
import { describe, expect, it, vi } from "vitest";

import ModelPicker from "./ModelPicker.svelte";

const MODELS = [
  { id: "self-hosted/lab/qwen3-32b", label: "Qwen3 32B", family: null, tier: null, provider: "self-hosted", provider_tag: "Self-hosted", available: true, reason: null },
  { id: "bedrock/anthropic.claude-3-5-haiku", label: "Claude Cheap on AWS", family: "Claude", tier: "fast", provider: "bedrock", provider_tag: "AWS", available: false, reason: "Ask a kobo admin to connect AWS with Bedrock" },
  { id: "vertex_ai/gemini-2.5-pro", label: "Gemini Best Pro", family: "Gemini", tier: "best", provider: "vertex_ai", provider_tag: "GCP", available: true, reason: null },
  { id: "vertex_ai/claude-sonnet-4-5", label: "Claude Affordable Sonnet", family: "Claude", tier: "balanced", provider: "vertex_ai", provider_tag: "GCP", available: true, reason: null },
];

describe("ModelPicker", () => {
  it("shows one tagged list of names, a family together, with no grade words and no cloud headings", () => {
    render(ModelPicker, { props: { models: MODELS, value: "vertex_ai/claude-sonnet-4-5", onchange: vi.fn(), name: "model" } });

    const rows = screen.getAllByRole("radio");
    expect(rows.map((r) => (r as HTMLInputElement).value)).toEqual([
      "vertex_ai/claude-sonnet-4-5",
      "bedrock/anthropic.claude-3-5-haiku",
      "vertex_ai/gemini-2.5-pro",
      "self-hosted/lab/qwen3-32b",
    ]);
    const tags = Array.from(document.querySelectorAll(".model-row__tag")).map((t) => t.textContent);
    expect(tags).toEqual(["GCP", "AWS", "GCP", "Self-hosted"]);
    expect(document.querySelector(".models__group")).toBeNull();
    const names = Array.from(document.querySelectorAll(".model-row__name")).map((n) => n.textContent);
    expect(names).toEqual(["Claude Affordable Sonnet", "Claude Cheap on AWS", "Gemini Best Pro", "Qwen3 32B"]);
    expect(document.querySelector(".models")?.textContent).not.toMatch(/Balanced|most expensive|cheapest|Best \(|Fast \(/);
    expect((rows[1] as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText("Ask a kobo admin to connect AWS with Bedrock")).not.toBeNull();
  });

  it("offers a last row that picks no model, marks the room's default, and marks a helper the room no longer offers", () => {
    const onchange = vi.fn();
    const models = [MODELS[3], { id: "vertex_ai/claude-haiku-4-5", label: "Claude Haiku 4.5", withdrawn: true }];
    render(ModelPicker, {
      props: { models, value: "", onchange, name: "helper", none: "No helper. Its own model does these tasks.", marked: "vertex_ai/claude-sonnet-4-5" },
    });

    const rows = screen.getAllByRole("radio") as HTMLInputElement[];
    expect(rows.map((r) => r.value)).toEqual(["vertex_ai/claude-sonnet-4-5", "vertex_ai/claude-haiku-4-5", ""]);
    expect(rows[2].checked).toBe(true);
    expect((rows[0].closest("label") as HTMLElement).textContent).toContain("Room default");
    expect(screen.getAllByText("Room default")).toHaveLength(1);
    expect(screen.getByText("No longer offered as a helper")).not.toBeNull();
    rows[0].click();
    expect(onchange).toHaveBeenCalledWith("vertex_ai/claude-sonnet-4-5");
  });
});
