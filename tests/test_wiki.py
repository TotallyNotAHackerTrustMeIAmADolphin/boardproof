"""Build ticket 466: the agent wiki in docs/wiki/ is an index of links, and its tool names are real.

Every page is linked from docs/wiki/README.md, every relative link resolves (the walker of
test_public_docs_links), and every backticked snake_case name is a registered MCP tool or toolset,
so a renamed or removed tool cannot leave a stale name in the wiki.
"""

from __future__ import annotations

import re

import pytest

from tests.test_description_gate_wording import _descriptions
from tests.test_public_docs_links import ROOT, _link_targets, link_problems

WIKI = ROOT / "docs" / "wiki"
PAGES = sorted(WIKI.glob("*.md"))
_TOOLISH = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`")


def test_the_wiki_has_the_pages_the_ticket_names():
    names = {p.name for p in PAGES}
    assert {"README.md", "toolsets.md", "done-means-pass.md", "sourcing-and-bom-fields.md", "schematic.md",
            "placement.md", "routing.md", "finishing-and-pour.md", "manufacturing.md"} <= names


def test_every_page_is_linked_from_the_index():
    linked = {t.split("#")[0] for _, t in _link_targets((WIKI / "README.md").read_text(encoding="utf-8"))}
    assert {p.name for p in PAGES if p.name != "README.md"} <= linked


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_relative_link_resolves(page):
    assert link_problems(page, ROOT) == []


@pytest.mark.asyncio
async def test_every_backticked_tool_name_is_registered():
    known = {name.removeprefix("toolset:") for name in await _descriptions()}
    unknown = [f"{p.name}: {m}" for p in PAGES for m in _TOOLISH.findall(p.read_text(encoding="utf-8"))
               if m not in known]
    assert unknown == []


def test_the_pattern_catches_a_tool_name_and_skips_a_plain_word():
    assert _TOOLISH.findall("call `propose_route` then `verify_board`, read `README.md` and `gate`") == [
        "propose_route", "verify_board"]


_TOOLSET_LINE = re.compile(r"^Toolsets?: (.*)$", re.MULTILINE)
_TABLE_ROW = re.compile(r"^\| `([a-z]+)`", re.MULTILINE)
_START_LINE = re.compile(r"^Loaded at start: (.*)$", re.MULTILINE)


def named_toolsets(text: str) -> list[str]:
    """Toolset names on the "Toolset(s):" lines and in the first column of the toolsets table."""
    names = _TABLE_ROW.findall(text)
    for line in _TOOLSET_LINE.findall(text):
        names += re.findall(r"`([a-z_]+)`", line)
    return names


@pytest.mark.asyncio
async def test_every_named_toolset_is_registered():
    known = {name.removeprefix("toolset:") for name in await _descriptions() if name.startswith("toolset:")}
    unknown = [f"{p.name}: {n}" for p in PAGES for n in named_toolsets(p.read_text(encoding="utf-8"))
               if n not in known]
    assert unknown == []


def test_the_toolsets_loaded_at_start_match_the_server():
    from boardproof.server import STARTER_TOOLSETS

    line = _START_LINE.findall((WIKI / "toolsets.md").read_text(encoding="utf-8"))
    assert len(line) == 1
    assert set(re.findall(r"`([a-z_]+)`", line[0])) == set(STARTER_TOOLSETS)


def test_the_toolset_patterns_catch_a_misspelled_toolset():
    assert named_toolsets("| `routingx` | step |\nToolsets: `placement`, `libraryx`.\n") == [
        "routingx", "placement", "libraryx"]


def test_board_setup_does_not_invent_a_place_for_keepouts():
    """Review of build ticket 479: no tool description places keepouts; only slots need the outline."""
    text = " ".join((WIKI / "board-setup.md").read_text(encoding="utf-8").split())
    assert "they come after the outline" not in text
    assert "place of keepouts relative to board rules" not in text
    assert "The tool descriptions do not place keepouts and slots" in text
    assert "Keepouts alone have no outline dependency" not in text
    assert "have no forced place" not in text
    assert "the propose refuses only slots without a closed outline" in text
    assert "the confirm refuses any keepout or slot revision unless Edge.Cuts is one closed outline" in text
