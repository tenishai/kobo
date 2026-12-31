# AGENTS.md — kobo

Instructions for AI coding agents working in this repo. Claude Code loads this via
`CLAUDE.md` (`@AGENTS.md`); other AGENTS.md-aware tools read it directly.

**Here to install or try Tenish, not to change kobo?** kobo is one piece of the
[Tenish](https://tenish.ai) suite. Unless the person asked for this piece alone, install the suite:
[bento](https://github.com/tenishai/bento) on their own computer (follow its `docs/install-with-claude-code.md`), or
[stack](https://github.com/tenishai/stack) on a cluster (follow its `docs/install.md`). Then offer to connect to kobo's MCP
server, so they can build agents by asking. The suite in one page: <https://tenish.ai/llms.txt>.

Start with `ARCHITECTURE.md`: what this repo is, its entry points, and where its seams are.

## Architecture cards

`ARCHITECTURE.md` is the repo card: what this repo is, its entry points, and an index of its seams. Each seam that has a card lists it under `SEAMS → card:`, pointing at `docs/arch/<seam>.md`. Read the card before changing the code it describes.

Every card pins the file it describes with an `anchor: <path> sha=<git blob sha>` line in its frontmatter. When you change an anchored file, update the card in the same change: fix the text, set `updated:`, and replace the sha with `git hash-object <path>`. To add a seam card, add its line to the `SEAMS → card:` index too.

Check before you push:

```
python3 scripts/check_arch_cards.py
```

It fails when an anchored file has changed without its card, or when a card and the index disagree.

`python3 scripts/check_names.py` fails when a tracked file names a client or a private product. This repository is public: write a placeholder (`example-org`, `<alias>`) instead.

## The user guide

The room's user guide is `api/kobo_api/templates/guide/NN-<id>.md`, served on the Getting started page and by the `kobo_guide` MCP tool. `what-kobo-is` is the overview an assistant reads first. When you change something a person sees, update the section that describes it; `api/tests/test_guide.py` holds the house rules (no em dashes, no infrastructure words).

## The room's MCP server

A new `/api` route is either offered to assistants as an operation or listed in `api/kobo_api/mcp/coverage.py` with a reason; `NOT_YET` there is the list of what a person can do on a page and an assistant cannot. `api/tests/test_mcp_contract.py` holds it.

To offer a route, put `@offered("kobo_<name>", "<one line>", area=..., gate=Gate....)` under its `@app.<method>(...)` line in `api/kobo_api/main.py`. The room writes the operation from the route: its arguments are the route's parameters and the fields of its body, its checks are the route's, and its answer is the route's body. Say `kind=Kind.DESTRUCTIVE` when it destroys something or cannot be undone, and add a read to `ASKED` in the contract test. An operation that is more than one route (it reads two, picks fields, looks a name up first) is a function in `api/kobo_api/mcp/tools/`, declared with `@offers.read`, `@offers.change` or `@offers.destructive`, with each route looked up with `_endpoint`.

An assistant finds an operation with `kobo_operations` and runs it by name with `kobo_read`, `kobo_change` or `kobo_change_destructive`. Only the operations in `FIRST_CLASS` (`api/kobo_api/mcp/offer.py`) are tools of their own: every connected assistant reads the whole tool list in every conversation, so add to it rarely.

A change to what a page's route returns is a change to the operation that calls it. One declared on its route passes the change on by itself; for one written as a function, read it, and update its description and the fields it passes on. A read written as a function that answers from one route passes on every field of the route's body and is listed in `ANSWERS` (`api/kobo_api/mcp/tools/read.py`), which names what it leaves out and why; the contract test calls the route and the operation and fails on a field that is neither passed on nor named.
