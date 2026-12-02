// @vitest-environment jsdom
// The admin Groups page: what it says about a room's groups, and what each
// change sends. A save sends only what changed, so a rename never resets a
// section and hiding a group never renames it.
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import GroupsPane from "./GroupsPane.svelte";
import { renderWithClient, stubFetch } from "../../test-utils/render";

const VIEW = {
  kept: true, can_read: true, read_at: "2026-12-02T15:00:00", rule: null,
  groups: [
    { name: "data", kind: "engineering", hidden: false, agents: 2, admins: false, directory: [{ name: "corp_us_data_all", gone: false }] },
    { name: "platform", kind: "engineering", hidden: false, agents: 1, admins: true,
      directory: [{ name: "corp_us_platform_all", gone: false }, { name: "corp_in_platform_all", gone: true }] },
  ],
  unplaced: [{ name: "corp_us_support_all", gone: false }],
};

function sent(): [string, unknown][] {
  return vi.mocked(fetch).mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "PUT")
    .map(([url, init]) => [String(url), JSON.parse(String((init as RequestInit).body))]);
}

describe("GroupsPane", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows what is behind each group and sends each change as its own small body", async () => {
    stubFetch({ "/api/admin/groups": VIEW });
    renderWithClient(GroupsPane);

    expect(await screen.findByText(/2 groups from 3 directory groups/)).not.toBeNull();
    expect(screen.getByText("corp_in_platform_all (not assigned)")).not.toBeNull();
    expect(screen.getByText("Waiting for a group (1)")).not.toBeNull();

    // A waiting directory group, put in a group by name.
    await fireEvent.input(screen.getByLabelText("Group for corp_us_support_all"), { target: { value: "support" } });
    await fireEvent.click(screen.getByRole("button", { name: "Place" }));
    await waitFor(() => expect(sent()).toEqual([["/api/admin/groups/placement", { directory_group: "corp_us_support_all", group: "support" }]]));

    // The rule: split on "_" and use part 3, with the example worked out.
    await fireEvent.click(screen.getByLabelText("Place them by their name"));
    await fireEvent.input(screen.getByLabelText("Part of the name to use"), { target: { value: "3" } });
    expect(screen.getByText("corp_us_support_all goes to support")).not.toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
    await waitFor(() => expect(sent()[1]).toEqual(["/api/admin/groups/rule", { rule: { separator: "_", part: 3 } }]));

    // Hiding a group sends the one field; the admins' group cannot be renamed.
    await fireEvent.click(screen.getByRole("button", { name: "Edit group data" }));
    await fireEvent.click(screen.getByLabelText("Show in the group menus"));
    await fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()[2]).toEqual(["/api/admin/groups/group", { name: "data", hidden: true }]));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await fireEvent.click(screen.getByRole("button", { name: "Edit group platform" }));
    expect((screen.getByLabelText(/^Name/) as HTMLInputElement).disabled).toBe(true);
  });
});
