"""The room's user guide, one markdown file per section.

The guide is packaged with the API (`templates/guide/NN-<id>.md`) so the two
places people read it agree byte for byte: the Getting started page in the
room, and the `kobo_guide` MCP tool a person's own assistant reads it through.
There is no third copy anywhere.

A section file is plain markdown with two rules the loader depends on:

* the first line is the title, as an `# ` heading;
* an optional `<!-- summary: ... -->` comment right under it is the one-line
  summary the section list shows (and the MCP listing returns). Without it the
  summary is the first paragraph.

Files sort by name, so the `NN-` prefix is the reading order and the rest of
the stem is the section id (`01-before-you-start.md` -> `before-you-start`).
Loaded once per process: the files are part of the image and cannot change
underneath a running room.

Two sections are the exception to "the same text everywhere". The one an
app's owner reads (`APP_ACCESS_SECTION`) ships with example values for the rule
that trusts a room, and a room that has a signed identity shows its own in
their place. The one about a person's own assistant (`ASSISTANT_SECTION`) ships
with an example address, and a room that serves assistants shows its own. Both
go through `with_room_values`, on both read surfaces, so they still agree with
each other.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

_PACKAGE_GUIDE_DIR = Path(__file__).parent / "templates" / "guide"

_FILENAME_RE = re.compile(r"^(?P<order>\d{2})-(?P<id>[a-z][a-z0-9-]*)\.md$")
_SUMMARY_RE = re.compile(r"^<!--\s*summary:\s*(?P<summary>.+?)\s*-->$")

# The section an app's owner builds to, and what its text block ships with. None of the
# room's values is a secret: they are what the owner writes into a rule that trusts the room.
APP_ACCESS_SECTION = "custom-app-mcp-access"
EXAMPLE_ISSUER = "https://accounts.example.com"
EXAMPLE_SUBJECT = "1234567890"
EXAMPLE_AUDIENCE = "your token address, exactly as you give it to the admin"
EXAMPLE_NOTE = "These are example values. A room that has a signed identity shows its own here."
ROOM_NOTE = "These are this room's own values. None of them is a secret."
# The section about a person's own assistant, and the address its text block ships with.
ASSISTANT_SECTION = "from-your-own-assistant"
EXAMPLE_ASSISTANT_URL = "https://kobo.example.com/mcp"
EXAMPLE_ASSISTANT_NOTE = "This is an example address. A room that serves assistants shows its own here."
ROOM_ASSISTANT_NOTE = "This is this room's own address."
# A page that was renamed is still found by the id people were sent before.
FORMER_IDS = {"for-app-owners": APP_ACCESS_SECTION}
_ONE_VALUE = re.compile(r"[^\s`]{1,300}")  # one word of text: it sits on a line of a text block


@dataclass(frozen=True)
class GuideSection:
    id: str
    title: str
    summary: str
    body: str

    def listing(self) -> dict:
        return {"id": self.id, "title": self.title, "summary": self.summary}

    def full(self) -> dict:
        return {**self.listing(), "body": self.body}


class GuideError(Exception):
    """A packaged section file does not follow the two rules above."""


def _parse_section(path: Path) -> GuideSection:
    match = _FILENAME_RE.fullmatch(path.name)
    if match is None:
        raise GuideError(f"guide file {path.name!r} is not NN-<id>.md")
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("# "):
        raise GuideError(f"guide file {path.name!r} must open with a '# Title' line")
    title = lines[0][2:].strip()
    rest = lines[1:]
    summary = ""
    # Skip blank lines, then take the summary comment if it is there.
    i = 0
    while i < len(rest) and not rest[i].strip():
        i += 1
    if i < len(rest):
        found = _SUMMARY_RE.match(rest[i].strip())
        if found:
            summary = found.group("summary")
            i += 1
    body = "\n".join(rest[i:]).strip() + "\n"
    if not summary:
        for line in body.splitlines():
            if line.strip() and not line.startswith("#"):
                summary = line.strip()
                break
    if not title or not body.strip():
        raise GuideError(f"guide file {path.name!r} has an empty title or body")
    return GuideSection(id=match.group("id"), title=title, summary=summary, body=body)


@lru_cache(maxsize=1)
def load_guide(directory: Path | None = None) -> tuple[GuideSection, ...]:
    """Every section in reading order. Raises `GuideError` on a malformed
    file, so a broken guide fails the test suite rather than a reader."""
    folder = directory or _PACKAGE_GUIDE_DIR
    sections = tuple(_parse_section(p) for p in sorted(folder.glob("*.md")))
    ids = [s.id for s in sections]
    if len(ids) != len(set(ids)):
        raise GuideError("two guide files share an id")
    return sections


def with_room_values(
    section: GuideSection, identity: dict | None, *, assistant_url: str | None = None
) -> GuideSection:
    """`section` as this room shows it. Two sections change. The one for an app's owner,
    only when the room has a signed identity (`issuer` and `subject`, from the permission
    service): its example issuer and subject give way to the room's own, and the audience
    too when the room's identity carries one fixed audience. The one about a person's own
    assistant, only when the room's server for assistants has an address the reader can
    use (`assistant_url`): the example address gives way to it. Anything else is returned
    as packaged, example values and all."""
    if section.id == ASSISTANT_SECTION:
        if not assistant_url or not _ONE_VALUE.fullmatch(assistant_url):
            return section
        body = section.body.replace(EXAMPLE_ASSISTANT_URL, assistant_url)
        return replace(section, body=body.replace(EXAMPLE_ASSISTANT_NOTE, ROOM_ASSISTANT_NOTE))
    if section.id != APP_ACCESS_SECTION or not identity:
        return section
    issuer, subject = str(identity.get("issuer") or ""), str(identity.get("subject") or "")
    if not (_ONE_VALUE.fullmatch(issuer) and _ONE_VALUE.fullmatch(subject)):
        return section
    body = section.body.replace(EXAMPLE_ISSUER, issuer).replace(EXAMPLE_SUBJECT, subject).replace(EXAMPLE_NOTE, ROOM_NOTE)
    audience = str(identity.get("audience") or "")
    if _ONE_VALUE.fullmatch(audience):
        body = body.replace(EXAMPLE_AUDIENCE, audience)
    return replace(section, body=body)


def find_section(section_id: str, directory: Path | None = None) -> GuideSection | None:
    section_id = FORMER_IDS.get(section_id, section_id)
    for section in load_guide(directory):
        if section.id == section_id:
            return section
    return None
