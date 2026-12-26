"""Issue 364: the skills and the architecture must not say that a changed finder returns `lines` (each finding carries `line`).

Per text line, every chunk between '.' and ';' is attributed to the tool named last on that line; a chunk that speaks of
lines while that tool is one of the seven changed finders fails. report_track_bundles, report_critical_nets and
report_sense_pairs keep their `lines` and are not flagged.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANGED = {"find_track_jogs", "find_redundant_copper", "find_track_end_misses", "find_track_width_changes",
           "find_alignment_offsets", "find_track_detours", "find_zone_fill_pieces"}
KEPT = {"report_track_bundles", "report_critical_nets", "report_sense_pairs"}
TOOL = re.compile(r"\b(" + "|".join(sorted(CHANGED | KEPT)) + r")\b")
LINES = re.compile(r"(?<!sense )\blines\b", re.IGNORECASE)


def offenders(text: str) -> list[str]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        tool = None
        for chunk in re.split(r"[.;]", line):
            names = TOOL.findall(chunk)
            if names:
                tool = names[-1]
            if tool in CHANGED and LINES.search(chunk.split(tool)[-1] if tool in chunk else chunk):
                out.append(f"{n}: {tool}: {chunk.strip()[:120]}")
    return out


def test_no_doc_says_a_changed_finder_returns_lines() -> None:
    files = (
        sorted((ROOT / ".claude" / "skills").glob("**/SKILL.md"))
        + [ROOT / "docs/ARCHITECTURE.md"]
        + sorted((ROOT / "docs" / "known-facts").glob("*.md"))
    )
    bad = {str(p.relative_to(ROOT)): offenders(p.read_text(encoding="utf-8")) for p in files}
    assert not {k: v for k, v in bad.items() if v}


def test_the_kept_tools_and_sense_lines_are_not_flagged() -> None:
    assert offenders("`report_critical_nets` gives `lines` that diff; `report_track_bundles` as lines") == []
    assert offenders("`find_track_jogs` lists findings; the sense lines are pairs") == []
    assert offenders("`find_track_jogs` (jogs as diff-able lines); `report_track_bundles` as lines") != []
