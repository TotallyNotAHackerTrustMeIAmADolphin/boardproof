"""The public docs state no tool counts and list every lazy toolset (issue 578; before: issue 199 review, B1).

README, docs/OVERVIEW.md and docs/ARCHITECTURE.md used to state how many tools the server starts with, how many
sit in lazy toolsets, the total and a count per toolset, so any two tickets that added a tool conflicted on the
same lines. The live registry is the source of those numbers. `count_claims` finds the forms its pattern
names, each with a sample below; another wording gets past it. Not flagged: two to
twelve as a word in plain phrases ("the three tools", "four schematic tools"), a count of "writing tools", and the exact words in `NOT_REGISTRY_COUNTS`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp.client import Client

from boardproof.server import build_server

from tests._table import pick

REPO = Path(__file__).resolve().parents[1]
DOCS = ["README.md", "docs/OVERVIEW.md", "docs/ARCHITECTURE.md"]
NAMES = "project|verification|sourcing|diagnostics|library|schematic|placement|manufacturing|routing|copilot|simulation"
_BIG = r"\b(?:\d+|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:-\w+)?|\w+teen)\b"
_N = rf"(?:{_BIG}|\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b)"
_KIND = r"(?:(?:more|other|further|additional|lazy|starter|always-loaded|on-demand|MCP)\s+)"
_END = r"(?=\s*(?:tools\b|[),:;.|]|$))"
_FORMS = (
    rf"\bstarts?\s+with\s+(?:\w+\s+)?{_N}{_END}",
    rf"\bstart(?:s|ing)?\s+with\s+(?:\w+\s+)?{_N}\s+(?:[\w-]+\s+)?tools\b",
    rf"{_N}\s+{_KIND}*toolsets\b",
    rf"{_N}\s+{_KIND}+tools\b",
    rf"{_BIG}\s+(?!writing\b)(?:[`\w-]+\s+)?tools\b",
    rf"{_N}\s+`(?:{NAMES})`\s+tools\b",
    rf"`(?:{NAMES})`\**(?:\s+toolset)?\s*(?:\(|:\s*|\|\s*|has\s+|with\s+){_N}{_END}",
    rf"\bremaining\s+{_N}",
    rf"{_N}\s+in\s+total\b",
    rf"\btotal\s+of\s+{_N}\s+tools\b",
    r"\bcounted\s+again\b",
)
# Counts of something else: the router's own registry, and a dated audit of the writing tools.
NOT_REGISTRY_COUNTS = ("`krt_registry.py --json` (71 tools)", "Of 28 tools that write a KiCad file")


def count_claims(text: str, forms: tuple[str, ...] = _FORMS) -> list[str]:
    for known in NOT_REGISTRY_COUNTS:
        text = text.replace(known, "")
    return [m.group(0) for m in re.finditer("|".join(forms), text, re.IGNORECASE | re.MULTILINE)]


def listed_toolsets(text: str) -> set[str]:
    """The toolsets with their own list line that says what they are for: "- `routing`: ..."."""
    return set(re.findall(r"^- `(\w+)`[:,] \S", text, re.MULTILINE)) | set(
        re.findall(r"^- `(\w+)`:\n  - \S", text, re.MULTILINE)
    )


@pytest.mark.parametrize("doc", pick(DOCS, 0, 1))
def test_the_doc_states_no_tool_count(doc):
    text = (REPO / doc).read_text(encoding="utf-8")
    assert count_claims(text) == [], f"{doc}: state no tool count; list_toolsets and load_toolset show the live tools"
    assert "`list_toolsets` lists the current toolsets, and `load_toolset` returns the current tools" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("doc", DOCS)
async def test_the_doc_lists_every_lazy_toolset_of_the_live_registry(doc):
    async with Client(build_server(), mode="auto") as client:
        listing = (await client.call_tool("list_toolsets", {})).structured_content["result"]
    lazy = {entry["name"] for entry in listing if not entry["loaded"]}
    assert lazy
    missing = lazy - listed_toolsets((REPO / doc).read_text(encoding="utf-8"))
    assert not missing, f"{doc}: no list line for {sorted(missing)}"


STALE = ["The server starts with 23 tools", "starts with twenty-three tools", "keeps 198 more in ten lazy toolsets",
     "Ten more toolsets load on demand", "the remaining 198 sit in toolsets", "That is 198 more tools", "221 in total",
     "a total of 221 tools", "it has 221 tools", "**Always loaded (21 tools):**", "`verification` (37 tools), `sourcing`",
     "- `sourcing` (17) and `library`", "- `verification` (37): `pcb_run_drc`", "`routing`: 27 tools", "`copilot` has 11 tools",
     "Only the 9 `copilot` tools go", "the other 9 lazy toolsets", "(counted again on 2026-12-22 after issue 560)",
     "The server has twenty-three tools.", "The server has 221 registered tools.", "The server starts with 23.",
     "- `routing` has 27\n- next", "- **`routing`** (27): tracks", "| `routing` | 27 |", "53 schematic tools",
     "a total of twelve tools", "Only the nine `copilot` tools go", "starts with twelve.", "Ten more tools", "nineteen lazy tools",
     "`simulation` with two tools", "`simulation`: 2.", "`routing` toolset (27)", "nine other tools",
     "starts with ten core tools", "starting with ten tools"]  # fmt: skip


@pytest.mark.parametrize("stale", pick(STALE, 0, 18, 35))
def test_an_old_or_usual_wording_of_a_count_is_caught(stale):
    assert count_claims(stale) != []


@pytest.mark.parametrize("form", pick(_FORMS, 0, 5, 10))
def test_every_form_of_the_pattern_has_a_sample_only_it_catches(form):
    rest = tuple(f for f in _FORMS if f != form)
    assert [s for s in STALE if not count_claims(s, rest)], f"no sample needs {form}"


@pytest.mark.parametrize(
    "fine",
    pick(["the toolset tools `list_toolsets`, `load_toolset`", "9 of 28 writing tools verified their write", "Our four schematic tools use it",
     "`find_track_jogs` (verification toolset, issue 297)",
     "starting with the 0 V net", "a total of 99 pads", "The three tools hold the write lock",
     "the six checkpoint tools", "lists the 14 writing tools", "`routing` has 2 layers in mind", *NOT_REGISTRY_COUNTS], 0, 6, 11),
)  # fmt: skip
def test_other_numbers_are_not_flagged(fine):
    assert count_claims(fine) == []


def test_a_toolset_named_only_in_running_text_is_not_listed():
    assert listed_toolsets("load `routing`\n- `library`\n- `sourcing`: parts.\n- `placement`, x:\n- `copilot`:\n  - `a`\n") == {
        "sourcing", "placement", "copilot"}  # fmt: skip
