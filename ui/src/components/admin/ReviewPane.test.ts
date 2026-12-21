// @vitest-environment jsdom
// Wire payload (`GET /api/admin/access/requests` beside `GET /api/access/picker`):
// a reviewer sees a level by what the Access tab calls it and the connection
// it is asked on, on the closed row, never as a bare id; a request with no
// level, and a room whose permission tree cannot be read, read as before.
import { screen, within } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import ReviewPane from "./ReviewPane.svelte";
import { AWS, AWS_ALL, awsArea, request } from "../../test-utils/accessFixtures";
import { renderWithClient, stubFetch } from "../../test-utils/render";

const ROWS = [
  request(1, "acme-audit", [AWS_ALL]),
  request(2, "acme-audit", [awsArea("compute"), awsArea("security"), "aws_ecs_update_service"], { tiers: { read: 2, mutate: 1 } }),
  request(3, "acme-audit", ["aws_ecs_update_service"], { tiers: { mutate: 1 } }),
];

afterEach(() => vi.unstubAllGlobals());

describe("ReviewPane: levels", () => {
  it("names a level and its connection on the row, and leaves other permissions as they were", async () => {
    stubFetch({ "/api/admin/access/requests": { requests: ROWS }, "/api/admin/access/leases": { leases: [] }, "/api/access/picker": { vendors: [AWS] } });
    renderWithClient(ReviewPane);

    expect(await screen.findByText("Full read access on acme-audit (1 read)")).not.toBeNull();
    expect(screen.getByText("Compute and Security on acme-audit, and 1 more (2 read, 1 mutate)")).not.toBeNull();
    expect(screen.getByText("1 (1 mutate)")).not.toBeNull();
    const table = within(screen.getAllByRole("table")[0]);
    expect(table.queryByText(AWS_ALL)).toBeNull();
    // Inside a row: the level by name, an ordinary permission by its id.
    expect(table.getAllByText("Full read access")).toHaveLength(1);
    expect(table.getAllByText("aws_ecs_update_service")).toHaveLength(2);
    // The decision is unchanged: every waiting row can be ticked.
    expect(table.getAllByRole("checkbox")).toHaveLength(4);
  });

  it("shows a level by its id when the permission tree cannot be read", async () => {
    stubFetch({ "/api/admin/access/requests": { requests: ROWS }, "/api/admin/access/leases": { leases: [] } });
    renderWithClient(ReviewPane);
    expect(await screen.findByText("1 (1 read)")).not.toBeNull();
    expect(screen.getByText(AWS_ALL)).not.toBeNull();
  });
});
