"""Every fact of the split known facts still stands under the section it was recorded in (issue 504, audit 765).

The section headings carry the provenance and status of a fact ("read in another project, not reproduced here",
"unofficial: dirty tree", "open silent failures"), so a line that moves to another file takes its heading with it.
``known_facts_sections.tsv`` holds, for every entry of the section as it was in docs/ARCHITECTURE.md before the split,
its heading (``-``: none) and the first 70 characters of the entry. A ticket that rewords the start of an entry, or
removes it, changes its row here.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _entries() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted((ROOT / "docs" / "known-facts").glob("*.md")):
        heading = "-"
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(("**", "###")):
                heading = line
            elif line.startswith("- "):
                found.setdefault(line[:70], []).append(heading)
    return found


def test_every_fact_of_the_split_stands_once_under_its_own_heading() -> None:
    rows = (ROOT / "tests" / "known_facts_sections.tsv").read_text(encoding="utf-8").splitlines()
    assert len(rows) > 400
    entries = _entries()
    wrong = []
    for row in rows:
        heading, start = row.split("\t", 1)
        if entries.get(start) != [heading]:
            wrong.append((start, heading, entries.get(start)))
    assert not wrong, f"{len(wrong)} facts lost, doubled or under another heading: {wrong[:3]}"
