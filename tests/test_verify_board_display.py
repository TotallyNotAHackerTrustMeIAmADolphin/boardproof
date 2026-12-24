"""Issue 276: the verify_board answer groups warnings by default; detail=true gives the full list.

Only the display is cut. The verdict, errors and the unconnected list are never shortened."""

from __future__ import annotations


from boardproof.verify_board import EXAMPLES_PER_GROUP, shape_for_display


def _warning(kind: str, description: str, n: int) -> dict:
    return {
        "type": kind,
        "severity": "warning",
        "description": description,
        "items": [{"description": f"Footprint R{n}", "pos": {"x": n, "y": 0.0}}],
    }


def _result() -> dict:
    warnings = [_warning("footprint_symbol_field_mismatch", 'Missing field "ki_fp_filters"', n) for n in range(95)]
    warnings += [_warning("silk_overlap", "Silkscreen overlap", n) for n in range(3)]
    return {
        "verdict": "FAIL",
        "unconnected": [{"net": "N1", "items": [1, 2]}],
        "violations": [{"type": "clearance"}],
        "warnings": warnings,
        "incomplete_reasons": ["rules not pinned"],
        "notes": ["a note"],
        "runs": 3,
    }


def test_default_groups_warnings_by_type_and_description_with_counts_and_examples() -> None:
    out = shape_for_display(_result(), detail=False)

    assert "warnings" not in out
    groups = {(g["type"], g["description"]): g for g in out["warnings_grouped"]}
    big = groups[("footprint_symbol_field_mismatch", 'Missing field "ki_fp_filters"')]
    assert big["count"] == 95
    assert len(big["examples"]) == EXAMPLES_PER_GROUP
    assert groups[("silk_overlap", "Silkscreen overlap")]["count"] == 3
    assert out["warnings_total"] == 98


def test_default_says_it_is_a_cut() -> None:
    out = shape_for_display(_result(), detail=False)

    assert out["warnings_cut"] is True
    assert "detail=true" in out["warnings_note"]


def test_verdict_first_and_nothing_else_shortened() -> None:
    result = _result()
    out = shape_for_display(result, detail=False)

    assert list(out)[:3] == ["verdict", "incomplete_reasons", "notes"]
    for key in ("verdict", "unconnected", "violations", "incomplete_reasons", "notes", "runs"):
        assert out[key] == result[key]


def test_detail_returns_the_full_list_unchanged() -> None:
    result = _result()
    out = shape_for_display(result, detail=True)

    assert out["warnings"] == result["warnings"]
    assert out["warnings_cut"] is False
    assert "warnings_grouped" not in out
    assert list(out)[:3] == ["verdict", "incomplete_reasons", "notes"]


def test_input_is_not_mutated() -> None:
    result = _result()
    snapshot = list(result["warnings"])
    shape_for_display(result, detail=False)
    assert result["warnings"] == snapshot


def test_few_warnings_all_shown_is_not_a_cut() -> None:
    few = [_warning("silk_overlap", "Silkscreen overlap", n) for n in range(EXAMPLES_PER_GROUP)]
    out = shape_for_display({**_result(), "warnings": few}, detail=False)

    assert out["warnings_cut"] is False
    assert "warnings_note" not in out
    assert out["warnings_grouped"][0]["examples"] == few


def test_groups_are_capped_largest_first_and_the_note_counts_what_is_left_out() -> None:
    many = []
    for kind in range(25):
        many += [_warning(f"t{kind}", "d", n) for n in range(kind + 1)]
    out = shape_for_display({**_result(), "warnings": many}, detail=False)

    counts = [g["count"] for g in out["warnings_grouped"]]
    assert len(counts) == 20
    assert counts == sorted(counts, reverse=True)
    assert counts[0] == 25
    assert out["warnings_cut"] is True
    assert "5 more group" in out["warnings_note"] and "detail=true" in out["warnings_note"]
    assert out["warnings_total"] == len(many)


def test_many_single_warning_groups_are_a_cut_by_the_group_cap_alone() -> None:
    singles = [_warning(f"t{n}", "d", n) for n in range(21)]
    out = shape_for_display({**_result(), "warnings": singles}, detail=False)

    assert len(out["warnings_grouped"]) == 20
    assert all(g["count"] == 1 for g in out["warnings_grouped"])
    assert out["warnings_cut"] is True
    assert "1 more group" in out["warnings_note"]


def test_no_warnings_is_not_a_cut() -> None:
    out = shape_for_display({**_result(), "warnings": []}, detail=False)

    assert out["warnings_cut"] is False
    assert out["warnings_grouped"] == []
    assert out["warnings_total"] == 0
