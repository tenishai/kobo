import { describe, expect, it } from "vitest";
import { boldRuns, renderInline, renderMarkdown } from "./markdown";

describe("renderMarkdown", () => {
  it("renders bold, code and links, and drops unsafe link targets", () => {
    expect(renderInline("**Save** the `KEY=value` line")).toBe(
      "<strong>Save</strong> the <code>KEY=value</code> line",
    );
    expect(renderMarkdown("See [Slack](#/getting-started/slack).")).toContain(
      '<a href="#/getting-started/slack">Slack</a>',
    );
    expect(renderMarkdown("Open [Slack](https://api.slack.com/apps).")).toContain(
      'href="https://api.slack.com/apps" rel="noopener" target="_blank"',
    );
    expect(renderMarkdown("Bad [link](javascript:steal).")).toBe("<p>Bad link.</p>");
  });

  it("shows a text block as typed, with no marks read inside it", () => {
    const html = renderMarkdown("Keep this rule:\n\n```\nIssuer: https://a.example\nscope=read **write** <b>\n```\n\nThen go on.");
    expect(html).toBe(
      "<p>Keep this rule:</p>\n<pre><code>Issuer: https://a.example\nscope=read **write** &lt;b&gt;</code></pre>\n<p>Then go on.</p>",
    );
  });

  it("escapes HTML in the source so nothing but its own tags reach the page", () => {
    const html = renderMarkdown("Type <b>bold</b> & \"quotes\".");
    expect(html).toBe("<p>Type &lt;b&gt;bold&lt;/b&gt; &amp; &quot;quotes&quot;.</p>");
  });

});

describe("boldRuns", () => {
  it("cuts a persona's text at its bold marks and leaves everything else as typed", () => {
    expect(boldRuns("1. **A new request.** Say what is asked.")).toEqual([
      { text: "1. ", bold: false },
      { text: "A new request.", bold: true },
      { text: " Say what is asked.", bold: false },
    ]);
    expect(boldRuns("No marks, a <b>tag</b> and one ** alone.")).toEqual([
      { text: "No marks, a <b>tag</b> and one ** alone.", bold: false },
    ]);
    expect(boldRuns("")).toEqual([]);
  });
});
