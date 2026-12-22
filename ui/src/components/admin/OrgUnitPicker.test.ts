// @vitest-environment jsdom
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { describe, expect, it, vi } from "vitest";
import OrgUnitPicker from "./OrgUnitPicker.svelte";
import { renderWithClient, stubFetch } from "../../test-utils/render";

// The picker's contract (2026-11-09): the whole tree is listed with where each project
// sits, only a readable unconnected project can be ticked, and Connect sends exactly the
// ticked ids to the parent's connect route.
describe("OrgUnitPicker", () => {
  const CHECK = {
    organization: "example-platform",
    parent: "folders/123",
    connected: [],
    already: [],
    without_role: [],
    accounts: [
      { id: "example-prod-1234", name: "Example prod", integration: "example-prod-1234", reason: null, connected: true, reachable: true, project_number: "1", folder_path: [] },
      { id: "example-data-5678", name: "Example data", integration: null, reason: null, connected: false, reachable: true, project_number: "2", folder_path: ["Dev"] },
      { id: "example-lab-9012", name: "Example lab", integration: null, reason: "the identity lacks access on example-lab-9012", connected: false, reachable: false, project_number: "3", folder_path: ["Dev", "Labs"] },
    ],
  };
  const CONNECT = { organization: "example-platform", connected: [{ id: "example-data-5678", name: "Example data", integration: "example-data-5678", reason: null }], already: [], refused: [] };

  it("lists the tree, ticks only what can be picked, and connects the ticked ids", async () => {
    stubFetch({ "/accounts/check": CHECK, "/accounts/connect": CONNECT });
    const onclose = vi.fn();
    renderWithClient(OrgUnitPicker, { integrationId: "example-platform", name: "example-platform", onclose });

    await screen.findByText("Example data");
    expect(screen.getByText(/example-data-5678 · Dev/)).toBeTruthy();
    expect(screen.getByText(/example-lab-9012 · Dev \/ Labs/)).toBeTruthy();
    expect(screen.getByText("1 connected · 1 can be picked · 1 not granted yet")).toBeTruthy();

    const prod = screen.getByLabelText("Connect Example prod") as HTMLInputElement;
    const data = screen.getByLabelText("Connect Example data") as HTMLInputElement;
    const lab = screen.getByLabelText("Connect Example lab") as HTMLInputElement;
    expect(prod.disabled && prod.checked).toBe(true);
    expect(lab.disabled).toBe(true);
    expect(data.disabled).toBe(false);

    const connect = screen.getByRole("button", { name: /Connect .*selected/ }) as HTMLButtonElement;
    expect(connect.disabled).toBe(true);
    await fireEvent.click(data);
    expect(screen.getByRole("button", { name: "Connect 1 selected" })).toBeTruthy();

    // Search narrows by id, name or folder.
    await fireEvent.input(screen.getByLabelText("Search projects"), { target: { value: "labs" } });
    expect(screen.queryByText("Example data")).toBeNull();
    expect(screen.getByText("Example lab")).toBeTruthy();
    await fireEvent.input(screen.getByLabelText("Search projects"), { target: { value: "" } });

    await fireEvent.click(screen.getByRole("button", { name: "Connect 1 selected" }));
    await waitFor(() => expect(onclose).toHaveBeenCalled());
    const calls = (fetch as unknown as { mock: { calls: [RequestInfo | URL, RequestInit?][] } }).mock.calls;
    const post = calls.find(([url]) => String(url).includes("/accounts/connect"));
    expect(post).toBeTruthy();
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ accounts: ["example-data-5678"] });
  });

  it("lists an Azure management group's subscriptions in Azure's words", async () => {
    const PROD = "22222222-2222-4222-8222-222222222222";
    const OLD = "33333333-3333-4333-8333-333333333333";
    stubFetch({
      "/accounts/check": {
        organization: "example-azure", parent: "example-platform", connected: [], already: [], without_role: [],
        accounts: [
          { id: PROD, name: "Example Prod", integration: null, reason: null, connected: false, reachable: true, project_number: "", folder_path: ["Workloads", "Production"] },
          { id: OLD, name: "Example Old", integration: null, reason: "subscription is Warned", connected: false, reachable: null, project_number: "", folder_path: [] },
        ],
      },
      "/accounts/connect": { organization: "example-azure", connected: [{ id: PROD, name: "Example Prod", integration: "example-prod", reason: null }], already: [], refused: [] },
    });
    const onclose = vi.fn();
    renderWithClient(OrgUnitPicker, { integrationId: "example-azure", name: "example-azure", vendor: "azure", onclose });

    expect(await screen.findByRole("heading", { name: "Subscriptions under example-azure" })).toBeTruthy();
    await screen.findByText("Example Prod");
    expect(screen.getByText(`${PROD} · Workloads / Production`)).toBeTruthy();
    expect(screen.getByText("0 connected · 1 can be picked · 1 not enabled")).toBeTruthy();
    expect(screen.getByText("Not enabled").getAttribute("title")).toBe("subscription is Warned");
    expect((screen.getByLabelText("Connect Example Old") as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByLabelText("Search subscriptions")).toBeTruthy();
    await fireEvent.click(screen.getByLabelText("Connect Example Prod"));
    await fireEvent.click(screen.getByRole("button", { name: "Connect 1 selected" }));
    await waitFor(() => expect(onclose).toHaveBeenCalled());
    const calls = (fetch as unknown as { mock: { calls: [RequestInfo | URL, RequestInit?][] } }).mock.calls;
    const post = calls.find(([url]) => String(url).includes("/accounts/connect"));
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ accounts: [PROD] });
  });
});
