import { describe, expect, it } from "vitest";
import { accountLine, opensView } from "./opens";

describe("what a change opens, in words", () => {
  it("says a REST rule by its sentence, the rule and the names of what it points at", () => {
    const view = opensView(
      { service: "sheets", method: "PUT", path: "spreadsheets/1Budget/values/{text}", text: ["Totals!A1:D50"], about: "Write values into a range. The range goes in text." },
      { where: { spreadsheet: ["1Budget"] }, labels: { spreadsheet: { "1Budget": "Budget 2027" } } },
    );
    expect(view).toEqual({
      line: "Write values into a range.",
      code: "PUT sheets/spreadsheets/1Budget/values/{text}",
      details: [{ label: null, values: ["In Budget 2027, where {text} is Totals!A1:D50"], exact: false }],
    });
  });

  it("says an AWS statement as its actions, its resources and each condition as a line", () => {
    const view = opensView({
      service: "aws",
      actions: ["ecs:UpdateService", "ecs:DescribeServices"],
      resources: ["arn:aws:ecs:us-east-1:111111111111:service/web/checkout"],
      conditions: { StringEquals: { "aws:ResourceTag/team": ["payments", "platform"] }, "ForAllValues:StringLike": { "aws:TagKeys": ["team"] }, Odd: { "aws:x": "1" } },
    });
    expect(view.code).toBeNull();
    expect(view.details).toEqual([
      { label: "Actions", values: ["ecs:UpdateService", "ecs:DescribeServices"], exact: true },
      { label: "Resources", values: ["arn:aws:ecs:us-east-1:111111111111:service/web/checkout"], exact: true },
      { label: "Only when", values: ["aws:ResourceTag/team is payments or platform", "every value of aws:TagKeys is like team", "aws:x (Odd) 1"], exact: false },
    ]);
    expect(accountLine({ where: {}, account: { name: "Production", id: "111111111111", partition: "aws" } })).toBe("Production (111111111111)");
    expect(accountLine({ where: {}, account: { name: "Gov", id: "222222222222", partition: "aws-us-gov" } })).toBe("Gov (222222222222), partition aws-us-gov");
  });

  it("says a tool of a carried server by the service's sentence, the tool and how each argument is held", () => {
    const view = opensView({
      tool: "create_pull_request",
      line: "Open pull requests in example-org/site",
      arguments: [{ argument: "repo", one_of: ["example-org/site"] }, { argument: "base", like: "release/*", optional: true }, { argument: "title", any: true }],
    });
    expect(view).toEqual({
      line: "Open pull requests in example-org/site",
      code: "create_pull_request",
      details: [{ label: "Arguments", values: ["repo is example-org/site", "base is like release/*, or left out", "title can be anything"], exact: false }],
    });
  });

  it("says a custom change over REST by its method and service, the exact call, and any body or the keys it may set", () => {
    const base = "https://compute.googleapis.com/compute/v1";
    const call = { service: "compute", method: "POST", path: "projects/example-prod-1234/zones/*/instances/*/reset", custom: true, base };
    expect(opensView({ ...call, body: "any" })).toEqual({
      line: "A POST call to compute",
      code: "POST projects/example-prod-1234/zones/*/instances/*/reset",
      details: [
        { label: "Body", values: ["Any body"], exact: false },
        { label: "Path", values: ["Each * is any one whole segment"], exact: false },
        { label: "Sent to", values: [base], exact: true },
      ],
    });
    // The keys a body may set, a path with no *, and no address given.
    expect(opensView({ service: "dns", method: "PATCH", path: "managedZones/example-zone", body: { keys: ["description", "labels"] }, custom: true })).toEqual({
      line: "A PATCH call to dns",
      code: "PATCH managedZones/example-zone",
      details: [{ label: "Body keys", values: ["description", "labels"], exact: true }],
    });
  });

  it("lists the keys of a form it does not know, never raw JSON and never nothing", () => {
    const view = opensView({ queue: "orders", verbs: ["send", "receive"], limits: { per_minute: 60 } });
    expect(view).toEqual({
      line: "",
      code: null,
      details: [
        { label: "queue", values: ["orders"], exact: false },
        { label: "verbs", values: ["send", "receive"], exact: false },
        { label: "limits", values: ["per_minute: 60"], exact: false },
      ],
    });
  });
});
