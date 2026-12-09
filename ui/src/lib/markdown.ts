// A small markdown renderer for the room's own guide (GettingStarted.svelte).
//
// The guide is written by the room's authors and packaged with the API, so
// the dialect is deliberately narrow: `##`/`###` headings, paragraphs, `-`
// bullet lists, `1.` numbered lists, **bold**, `code`, [text](url) links to
// http(s) or in-app `#/` hashes, and a text block between two ``` lines, shown
// as typed. Everything is HTML-escaped first, so a
// stray angle bracket in a guide file renders as text; nothing in the input
// can reach the page as markup except what this file emits. No dependency,
// no configuration, and a test that pins each construct (markdown.test.ts).

function escapeHtml(text: string): string {
  return text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function safeHref(href: string): string | null {
  if (href.startsWith("#/") || href.startsWith("https://") || href.startsWith("http://")) {
    return href;
  }
  return null;
}

/** Inline constructs, applied to already-escaped text. */
export function renderInline(escaped: string): string {
  let out = escaped.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (whole, text: string, href: string) => {
    const safe = safeHref(href);
    if (safe === null) {
      return text;
    }
    const external = safe.startsWith("http") ? ' rel="noopener" target="_blank"' : "";
    return `<a href="${safe}"${external}>${text}</a>`;
  });
  return out;
}

type Block =
  | { kind: "heading"; level: 2 | 3; text: string }
  | { kind: "paragraph"; text: string }
  | { kind: "code"; text: string }
  | { kind: "list"; ordered: boolean; items: string[] };

function parseBlocks(markdown: string): Block[] {
  const blocks: Block[] = [];
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }
    if (line.trim().startsWith("```")) {
      // A text block: every line up to the closing fence, as typed. One left
      // open runs to the end of the section.
      const kept: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        kept.push(lines[i]);
        i += 1;
      }
      i += 1;
      blocks.push({ kind: "code", text: kept.join("\n") });
      continue;
    }
    const heading = /^(#{2,3})\s+(.+?)\s*$/.exec(line);
    if (heading) {
      blocks.push({
        kind: "heading",
        level: heading[1].length === 2 ? 2 : 3,
        text: heading[2],
      });
      i += 1;
      continue;
    }
    const bullet = /^-\s+(.*)$/.exec(line);
    const numbered = /^\d+\.\s+(.*)$/.exec(line);
    if (bullet || numbered) {
      const ordered = Boolean(numbered);
      const items: string[] = [];
      while (i < lines.length) {
        const match = ordered ? /^\d+\.\s+(.*)$/.exec(lines[i]) : /^-\s+(.*)$/.exec(lines[i]);
        if (!match) {
          break;
        }
        let item = match[1];
        // A wrapped list item continues on indented lines.
        while (i + 1 < lines.length && /^\s{2,}\S/.test(lines[i + 1])) {
          item += ` ${lines[i + 1].trim()}`;
          i += 1;
        }
        items.push(item);
        i += 1;
      }
      blocks.push({ kind: "list", ordered, items });
      continue;
    }
    // Paragraph: consecutive non-blank lines that are not a heading or list.
    const parts: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith("```") &&
      !/^#{2,3}\s/.test(lines[i]) &&
      !/^-\s/.test(lines[i]) &&
      !/^\d+\.\s/.test(lines[i])
    ) {
      parts.push(lines[i].trim());
      i += 1;
    }
    blocks.push({ kind: "paragraph", text: parts.join(" ") });
  }
  return blocks;
}

/** Render a guide section's markdown body to HTML. Safe to place with `{@html}`. */
export function renderMarkdown(markdown: string): string {
  const html: string[] = [];
  for (const block of parseBlocks(markdown)) {
    if (block.kind === "heading") {
      const tag = `h${block.level}`;
      html.push(`<${tag}>${renderInline(escapeHtml(block.text))}</${tag}>`);
    } else if (block.kind === "paragraph") {
      html.push(`<p>${renderInline(escapeHtml(block.text))}</p>`);
    } else if (block.kind === "code") {
      html.push(`<pre><code>${escapeHtml(block.text)}</code></pre>`);
    } else {
      const tag = block.ordered ? "ol" : "ul";
      const items = block.items
        .map((item) => `<li>${renderInline(escapeHtml(item))}</li>`)
        .join("");
      html.push(`<${tag}>${items}</${tag}>`);
    }
  }
  return html.join("\n");
}

/** One stretch of a persona's text, bold or not. */
export interface TextRun {
  text: string;
  bold: boolean;
}

/**
 * A persona's text cut at its `**bold**` marks, as runs a component draws
 * itself (2026-11-17). The built-in personas label each kind of request in
 * bold and the builder shows that shape, so the one place a persona is read
 * in full showed raw asterisks. Bold is the only mark read: a persona is
 * prose somebody wrote, and headings or links are still never invented from
 * it. An unpaired `**` stays as typed.
 */
export function boldRuns(text: string): TextRun[] {
  const runs: TextRun[] = [];
  let last = 0;
  for (const match of text.matchAll(/\*\*([^*\n]+)\*\*/g)) {
    const at = match.index ?? 0;
    if (at > last) {
      runs.push({ text: text.slice(last, at), bold: false });
    }
    runs.push({ text: match[1], bold: true });
    last = at + match[0].length;
  }
  if (last < text.length) {
    runs.push({ text: text.slice(last), bold: false });
  }
  return runs;
}
