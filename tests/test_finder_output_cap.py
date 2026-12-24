"""Issue 364: the route-finishing finders list each finding once, counts first, at most 50 by default, every one with detail=true.

Boards: the ``simple_led`` fixture plus 60 or more hand-made items added through the write layer (tests/test_track_jogs.py).
"""

from __future__ import annotations


from boardproof import output_detail

def test_capped_counts_every_kind_and_keeps_order() -> None:
    items = [{"kind": "b" if i % 3 else "a", "line": f"{i:03d}"} for i in range(70)]
    out = output_detail.capped("findings", items, False)
    assert out["counts_by_kind"] == {"a": 24, "b": 46} and out["findings_count"] == 70 and out["findings_truncated"] is True
    assert out["findings"] == items[:50]
    assert output_detail.capped("detours", items[:3], False, None) == {"detours_count": 3, "detours_truncated": False,
                                                                       "detours": items[:3]}
