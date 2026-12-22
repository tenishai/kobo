# AGENTS.md — kobo

Instructions for AI coding agents working in this repo. Claude Code loads this via
`CLAUDE.md` (`@AGENTS.md`); other AGENTS.md-aware tools read it directly.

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

A new `/api` route is either offered to assistants as an MCP tool that calls that same route (`api/kobo_api/mcp/tools/`, the route looked up with `_endpoint`), or listed in `api/kobo_api/mcp/coverage.py` with a reason; `NOT_YET` there is the list of what a person can do on a page and an assistant cannot. `api/tests/test_mcp_contract.py` holds it. A change to what a page's route returns is a change to the tool that calls it: read the tool, and update its description and the fields it passes on. A read tool that answers from one route passes on every field of the route's body and is listed in `ANSWERS` (`api/kobo_api/mcp/tools/read.py`), which names what it leaves out and why; the same test calls the route and the tool and fails on a field that is neither passed on nor named.
