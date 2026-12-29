"""Every fact of the split known facts still stands, whole, under the section it was recorded in (issue 504, audit 765).

The section headings carry the provenance and status of a fact ("read in another project, not reproduced here",
"unofficial: dirty tree", "open silent failures"), so a line that moves to another file takes its heading with it.
``known_facts_sections.tsv`` holds, for every entry of the section as it was in docs/ARCHITECTURE.md before the split,
its heading (``-``: none), a digest of its whole text (the continuation lines too, blank lines left out) and its first
70 characters. A ticket that changes or removes such an entry changes its row here; the failure prints the new digest
where the first 70 characters are unchanged, else `None` (take the new start from the file and compute the digest as below).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _entries() -> dict[str, list[tuple[str, str]]]:
    """(heading, digest) of every entry of the topic files, by the first 70 characters of its first line."""
    found: list[tuple[str, list[str]]] = []
    for path in sorted((ROOT / "docs" / "known-facts").glob("*.md")):
        heading, entry = "-", None
        for line in path.read_text(encoding="utf-8").split("\n"):
            if line.startswith(("**", "###", "# ")):
                heading, entry = ("-" if line.startswith("# ") else line), None
            elif line.startswith("- "):
                entry = [line]
                found.append((heading, entry))
            elif entry is not None and line.strip() and not line.startswith("Evidence references"):
                entry.append(line)
    entries: dict[str, list[tuple[str, str]]] = {}
    for heading, entry in found:
        digest = hashlib.sha256("\n".join(entry).encode()).hexdigest()[:16]
        entries.setdefault(entry[0][:70], []).append((heading, digest))
    return entries


def test_every_fact_of_the_split_stands_once_whole_under_its_own_heading() -> None:
    rows = (ROOT / "tests" / "known_facts_sections.tsv").read_text(encoding="utf-8").split("\n")
    rows = [row.split("\t", 2) for row in rows if row]
    assert len(rows) > 400
    entries = _entries()
    wrong = [(start, "row", (heading, digest), "found", entries.get(start))
             for heading, digest, start in rows if entries.get(start) != [(heading, digest)]]
    assert not wrong, f"{len(wrong)} facts lost, doubled, changed or under another heading: {wrong[:3]}"
