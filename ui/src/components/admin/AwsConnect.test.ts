// @vitest-environment jsdom
import { fireEvent, screen, waitFor } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AwsConnect from "./AwsConnect.svelte";
import { renderWithClient, stubFetch } from "../../test-utils/render";

// The sheet's contract for the standard role: one line says the role reads broadly and
// the room narrows every session; one switch, Allow approved changes, on unless turned
// off; the services a change may touch as a short list a person can edit; and every
// choice is asked of the page again, so the snippets say what the sheet shows.
describe("AwsConnect", () => {
  const POLICY = '{"Statement": [{"Sid": "ChangesByServiceFamily"}]}';
  const SETUP = {
    version: "v0.3.0 0000000", mode: "role", principal: "access", role_name: "KoboAccess-Role", audience: "sts.amazonaws.com",
    identity: { issuer: "https://accounts.google.com", subject: "1234567890", email: "access@example.iam.gserviceaccount.com", audience: "sts.amazonaws.com" },
    identity_note: null,
    packs: [{ id: "inventory", purpose: "Read across the account.", required: true, grants: ["ReadOnlyAccess"] }],
    chosen: ["inventory"],
    terraform: 'module "kobo_access" {\n  allow_changes   = true\n  change_services = ["route53", "ecs"]\n}',
    cloudformation: { template: "{}", parameters: { AllowChanges: "Enabled", ChangeServices: "route53,ecs" } },
    trust_policy: '{"Statement": []}',
    checked: true,
    bedrock_default_region: "us-east-1", bedrock_policy: null,
    changes: { allowed: true, policy_name: "bab-changes", services: ["route53", "ecs"], standard_services: ["route53", "ecs"], policy: POLICY },
  };
  const OFF = {
    ...SETUP, terraform: 'module "kobo_access" {\n  allow_changes = false\n}',
    cloudformation: { template: "{}", parameters: { AllowChanges: "Disabled" } },
    changes: { ...SETUP.changes, allowed: false, policy: null },
  };
  const asked = () => vi.mocked(fetch).mock.calls.map(([url]) => decodeURIComponent(String(url))).filter((url) => url.includes("/aws/setup"));

  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("says the role reads broadly, and shows the changes switch on with the standard services", async () => {
    stubFetch({ "/api/admin/integrations/aws/setup": SETUP });
    renderWithClient(AwsConnect, { mode: "role", integration: "acme" });

    expect(await screen.findByText(/The role reads broadly; the room narrows every session\./)).toBeTruthy();
    const allow = screen.getByRole("switch", { name: "Allow approved changes" });
    expect(allow.getAttribute("aria-checked")).toBe("true");
    const list = screen.getByRole("list", { name: "Services a change may touch" });
    expect(Array.from(list.querySelectorAll("li span")).map((item) => item.textContent)).toEqual(["Route 53", "ECS"]);
    expect(screen.getByText(/allow_changes = true/)).toBeTruthy();
    // The standard list is asked for by naming nothing.
    expect(asked().every((url) => !url.includes("services=") && !url.includes("changes=0"))).toBe(true);

    // By hand: the role's read by name, and the policy for changes to paste.
    await fireEvent.click(screen.getByRole("radio", { name: /By hand/ }));
    expect(screen.getByText("ReadOnlyAccess")).toBeTruthy();
    expect(screen.queryByText("ViewOnlyAccess")).toBeNull();
    expect(screen.getByText("bab-changes")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy policy for changes" })).toBeTruthy();
  });

  it("asks the page again with the services a person leaves, adds and refuses", async () => {
    stubFetch({ "/api/admin/integrations/aws/setup": SETUP });
    renderWithClient(AwsConnect, { mode: "role", integration: "acme" });

    await fireEvent.click(await screen.findByRole("button", { name: "Remove ECS" }));
    await waitFor(() => expect(asked().some((url) => url.includes("services=route53") && !url.includes("ecs"))).toBe(true));
    // The last service cannot be removed: a role that allows changes names at least one.
    expect((screen.getByRole("button", { name: "Remove Route 53" }) as HTMLButtonElement).disabled).toBe(true);

    const add = screen.getByLabelText("Add a service") as HTMLInputElement;
    await fireEvent.input(add, { target: { value: "DynamoDB" } });
    await fireEvent.click(screen.getByRole("button", { name: "Add service" }));
    await waitFor(() => expect(asked().some((url) => url.includes("services=route53,dynamodb"))).toBe(true));
    expect(await screen.findByRole("button", { name: "Remove DynamoDB" })).toBeTruthy();
    expect(add.value).toBe("");

    // A wildcard or an action is never a service: said under the field, and never asked for.
    await fireEvent.input(add, { target: { value: "s3:*" } });
    await fireEvent.keyDown(add, { key: "Enter" });
    expect((await screen.findByRole("alert")).textContent).toMatch(/s3:\* is not a service/);
    expect(asked().some((url) => url.includes("*"))).toBe(false);

    // Back to the standard list: nothing is named again.
    const before = asked().length;
    await fireEvent.click(screen.getByRole("button", { name: "Standard list" }));
    expect(await screen.findByRole("button", { name: "Remove ECS" })).toBeTruthy();
    expect(asked().slice(before).every((url) => !url.includes("services="))).toBe(true);
    expect(screen.queryByRole("button", { name: "Standard list" })).toBeNull();
  });

  it("turned off, asks for a read-only role and puts the services away", async () => {
    stubFetch({ "changes=0": OFF, "/api/admin/integrations/aws/setup": SETUP });
    renderWithClient(AwsConnect, { mode: "role", integration: "acme" });

    await fireEvent.click(await screen.findByRole("switch", { name: "Allow approved changes" }));
    expect(await screen.findByText(/allow_changes = false/)).toBeTruthy();
    expect(screen.getByRole("switch", { name: "Allow approved changes" }).getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("Off: the role only reads.")).toBeTruthy();
    expect(screen.queryByRole("list", { name: "Services a change may touch" })).toBeNull();
    await fireEvent.click(screen.getByRole("radio", { name: /By hand/ }));
    expect(screen.queryByRole("button", { name: "Copy policy for changes" })).toBeNull();
  });

  it("asks for the Bedrock block as soon as the box is ticked", async () => {
    // The tick alone reads the page again: it once waited for another change on the sheet.
    stubFetch({ "/api/admin/integrations/aws/setup": SETUP });
    renderWithClient(AwsConnect, { mode: "role", integration: "acme" });
    await fireEvent.click(await screen.findByLabelText(/Bedrock models in the room/));
    await waitFor(() => expect(asked().some((url) => url.includes("bedrock=1"))).toBe(true));
    // The sheet stayed up while it was read again.
    expect(screen.getByRole("switch", { name: "Allow approved changes" })).toBeTruthy();
  });

  it("puts the switch with the member accounts of an organization, and nowhere on a models-only role", async () => {
    const ORG = {
      ...SETUP, mode: "org", role_name: "KoboAccess-Hub", spoke_role_name: "KoboAccess-Role", external_id: "ext-acme", hub_role_arn: null,
      terraform: 'module "kobo_access_hub" {}', permissions_policy: '{"Statement": [{"Sid": "AssumeSpokes"}]}',
      spoke_terraform: 'module "kobo_access" {\n  allow_changes   = true\n}', spoke_trust_policy: '{"Statement": []}', stackset: "aws cloudformation create-stack-set",
    };
    const MODELS = { ...SETUP, mode: "models", role_name: "KoboModels-Bedrock", changes: null, bedrock_policy: '{"Statement": []}' };
    stubFetch({ "mode=org": ORG, "mode=models": MODELS });
    const org = renderWithClient(AwsConnect, { mode: "org", integration: "acme" });
    expect(await screen.findByText(/Each member role reads broadly; the room narrows every session\./)).toBeTruthy();
    expect(screen.getByRole("switch", { name: "Allow approved changes" })).toBeTruthy();
    org.unmount();

    renderWithClient(AwsConnect, { mode: "models", integration: "acme" });
    expect(await screen.findByText(/Models only/)).toBeTruthy();
    expect(screen.queryByRole("switch", { name: "Allow approved changes" })).toBeNull();
  });
});
