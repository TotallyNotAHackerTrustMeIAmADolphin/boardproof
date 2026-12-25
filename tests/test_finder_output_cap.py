"""Issue 364: the route-finishing finders list each finding once, counts first, at most 50 by default, every one with detail=true.

Boards: the ``simple_led`` fixture plus 60 or more hand-made items added through the write layer (tests/test_track_jogs.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.test_redundant_copper import seg as wseg
from tests.test_track_jogs import board, seg, via
from tests.test_zone_fill_pieces import rect, zone

from boardproof import (
    alignment_offsets,
    output_detail,
    redundant_copper,
    track_end_misses,
    track_jogs,
    track_width_changes,
    zone_fill_pieces,
)

N = 60
CASES = {
    "jogs_off_angle": (track_jogs.find_track_jogs, "findings", lambda: [seg(100, 40 + 2 * i, 103, 41 + 2 * i) for i in range(N)]),
    "end_misses_short_off_angle": (track_end_misses.find_track_end_misses, "findings",
                                   lambda: [seg(100, 40 + i, 100.1, 40.03 + i) for i in range(N)]),
    "redundant_parallel_overlap": (redundant_copper.find_redundant_copper, "findings",
                                   lambda: [s for i in range(N) for s in (wseg(100, 40 + 1.5 * i, 110, 40 + 1.5 * i),
                                                                           wseg(100, 40.1 + 1.5 * i, 110, 40.1 + 1.5 * i))]),
    "width_changes": (track_width_changes.find_track_width_changes, "findings",
                      lambda: [s for i in range(N) for s in (wseg(100, 40 + 1.5 * i, 105, 40 + 1.5 * i, 0.25),
                                                             wseg(105, 40 + 1.5 * i, 110, 40 + 1.5 * i, 0.4))]),
    "alignment_offsets": (alignment_offsets.find_alignment_offsets, "findings",
                          lambda: [v for i in range(N) for v in (via(100 + 5 * (i % 10), 40 + 5 * (i // 10)),
                                                                 via(100.05 + 5 * (i % 10), 41.5 + 5 * (i // 10)))]),
    "zone_fill_pieces": (zone_fill_pieces.find_zone_fill_pieces, "pieces",
                         lambda: [zone(*[("F.Cu", rect(102 + 2 * (i % 10), 52 + 2 * (i // 10), 103 + 2 * (i % 10), 53 + 2 * (i // 10)))
                                         for i in range(N)])]),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_default_is_capped_with_full_counts_and_detail_lists_every_finding_once(tmp_path: Path, case: str) -> None:
    finder, name, nodes = CASES[case]
    pcb = board(tmp_path, *nodes())
    short, full = finder(pcb), finder(pcb, detail=True)
    total = full[f"{name}_count"]
    assert total > output_detail.FINDINGS_LIMIT, full
    assert len(full[name]) == total and full[f"{name}_truncated"] is False
    assert len(short[name]) == output_detail.FINDINGS_LIMIT and short[f"{name}_truncated"] is True
    assert short[f"{name}_count"] == total and short[name] == full[name][: output_detail.FINDINGS_LIMIT]
    assert "lines" not in short and "lines" not in full
    lines = [f["line"] for f in full[name]]
    assert len(set(lines)) == len(lines) == total and lines == sorted(lines)
    if "counts_by_kind" in full:
        assert sum(short["counts_by_kind"].values()) == total and short["counts_by_kind"] == full["counts_by_kind"]
        assert list(short)[:2] == ["status", "counts_by_kind"]  # counts first


def test_capped_counts_every_kind_and_keeps_order() -> None:
    items = [{"kind": "b" if i % 3 else "a", "line": f"{i:03d}"} for i in range(70)]
    out = output_detail.capped("findings", items, False)
    assert out["counts_by_kind"] == {"a": 24, "b": 46} and out["findings_count"] == 70 and out["findings_truncated"] is True
    assert out["findings"] == items[:50]
    assert output_detail.capped("detours", items[:3], False, None) == {"detours_count": 3, "detours_truncated": False,
                                                                       "detours": items[:3]}
