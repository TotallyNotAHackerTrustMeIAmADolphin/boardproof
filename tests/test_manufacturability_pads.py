"""pcb_check_manufacturability measures placed PTH pads (issue 285): smallest drill and annular ring.

Built on the helpers of ``test_manufacturability_floor`` (issue 284). Pad tokens are read raw; whatever
cannot be measured makes the row ``board_rule_ambiguous`` (partial), never ok (P9).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof.manufacturing_profiles import compare_to_profile
from tests.test_manufacturability_floor import _all_above_floor, _board, _compare, _finding, _pcb_with, _rule

FP = (
    '(footprint "T:T" (layer "F.Cu") (uuid "88888888-0000-4000-8000-000000000001") (at 10 10) '
    '(pad "1" {kind} {shape} (at 0 0) (size {size}) {drill} (layers "*.Cu" "*.Mask") '
    '(uuid "99999999-0000-4000-8000-000000000001") {extra}))'
)


def _pad_board(tmp_path: Path, *, size: str = "1 1", drill: str = "(drill 0.6)", shape: str = "circle",
               kind: str = "thru_hole", extra: str = "") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return _pcb_with(tmp_path, FP.format(kind=kind, shape=shape, size=size, drill=drill, extra=extra))


def _pad_result(pcb: Path, board: dict | None = None) -> dict:
    return compare_to_profile(pcb, "jlcpcb", 2, 1.0, board_result=board or {"status": "complete", "effective_rules": {}})


def test_placed_pth_pad_gives_drill_and_ring_rows(tmp_path: Path) -> None:
    result = _pad_result(_pad_board(tmp_path, size="1.0 1.0", drill="(drill 0.6)"))
    assert _finding(result, "pth_drill_mm")["board_value_mm"] == pytest.approx(0.6)
    assert _finding(result, "annular_ring_mm")["board_value_mm"] == pytest.approx(0.2)
    assert _finding(result, "via_drill_mm")["board_value_mm"] is None  # a pad hole is not a via


def test_thin_pth_ring_is_below_the_floor_even_when_the_board_declares_a_wide_rule(tmp_path: Path) -> None:
    result = _pad_result(_pad_board(tmp_path, size="0.9 0.9", drill="(drill 0.7)"), _all_above_floor())  # ring 0.1 < 0.18
    f = _finding(result, "annular_ring_mm")
    assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.1))
    assert result["meets_fab_floor"] is False


def test_small_pth_drill_is_below_the_floor(tmp_path: Path) -> None:
    result = _pad_result(_pad_board(tmp_path, size="1 1", drill="(drill 0.1)"), _all_above_floor())
    assert _finding(result, "pth_drill_mm")["verdict"] == "below_fab_floor"


@pytest.mark.parametrize(("kind", "drill"), [("np_thru_hole", "(drill 0.1)"), ("smd", "")])
def test_npth_and_smd_pads_are_not_pth_rings(tmp_path: Path, kind: str, drill: str) -> None:
    result = _pad_result(_pad_board(tmp_path, size="0.3 0.3", drill=drill, kind=kind), _all_above_floor())
    assert result["below_fab_floor"] == []
    # a 0.1 mm non-plated hole is measured on its own since issue 864, and is under the fab's 0.5 mm
    assert result["meets_fab_floor"] is (kind != "np_thru_hole")
    assert result["measured_limits"]["npth_drill"] == ("outside_fab_limits" if kind == "np_thru_hole" else "ok")
    assert _finding(result, "pth_drill_mm")["board_value_mm"] == pytest.approx(5.0)


def test_oval_drill_uses_the_smaller_hole_dimension_and_each_axis_ring(tmp_path: Path) -> None:
    result = _pad_result(_pad_board(tmp_path, size="1.6 1.2", drill="(drill oval 1.0 0.5)", shape="rect"))
    assert _finding(result, "pth_drill_mm")["board_value_mm"] == pytest.approx(0.5)
    assert _finding(result, "annular_ring_mm")["board_value_mm"] == pytest.approx(0.3)  # min(0.3, 0.35)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"drill": "(drill 0.6 (offset 0.1 0))"},
        {"shape": "custom", "extra": "(options (clearance outline) (anchor circle)) (primitives)"},
        {"shape": "trapezoid"},
        {"drill": "(drill oval 1.0 0.5)", "shape": "oval"},
        {"drill": ""},
    ],
)
def test_unmeasurable_pad_ring_is_ambiguous_never_ok(tmp_path: Path, kwargs: dict) -> None:
    result = _pad_result(_pad_board(tmp_path, **kwargs), _all_above_floor())
    assert _finding(result, "annular_ring_mm")["verdict"] == "board_rule_ambiguous"
    assert result["meets_fab_floor"] is None and result["status"] == "partial"


def test_pad_without_a_drill_makes_the_drill_row_ambiguous(tmp_path: Path) -> None:
    result = _pad_result(_pad_board(tmp_path, drill=""), _all_above_floor())
    assert _finding(result, "pth_drill_mm")["verdict"] == "board_rule_ambiguous"


def test_an_offset_drill_is_still_measured_for_the_drill_row(tmp_path: Path) -> None:
    result = _pad_result(_pad_board(tmp_path, size="0.9 0.9", drill="(drill 0.7 (offset 0.1 0))"), _all_above_floor())
    assert _finding(result, "annular_ring_mm")["verdict"] == "board_rule_ambiguous"  # ring unprovable
    assert _finding(result, "pth_drill_mm")["board_value_mm"] == pytest.approx(0.7)


def test_padstack_inner_size_counts_for_the_ring(tmp_path: Path) -> None:
    stack = (
        '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 0.8 0.8)) '
        '(layer "B.Cu" (shape circle) (size 1.0 1.0)))'
    )
    result = _pad_result(_pad_board(tmp_path, size="1.0 1.0", drill="(drill 0.6)", extra=stack))
    assert _finding(result, "annular_ring_mm")["board_value_mm"] == pytest.approx(0.1)  # (0.8 - 0.6) / 2


def test_pad_only_hole_size_rule_feeds_the_pth_drill_row() -> None:
    board = _board([_rule("pth", "hole_size", 0.1, "A.Pad_Type == 'Through-hole'")])
    f = _finding(_compare(board), "pth_drill_mm")
    assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.1))
    assert _finding(_compare(board), "via_drill_mm")["board_value_mm"] == pytest.approx(0.3)  # not the via row
    narrowed = _board([_rule("pth", "hole_size", 0.1, "A.Pad_Type == 'Through-hole' && A.NetClass == 'X'")])
    f = _finding(_compare(narrowed), "pth_drill_mm")
    assert f["board_conditioned_only"] and f["verdict"] == "board_rule_unspecified"
    npth = _compare(_board([_rule("n", "hole_size", 0.5, "A.Pad_Type == 'NPTH, mechanical'")]))
    assert any("no pad-drill row" in n for n in npth["floor_notes"])  # an NPTH-only rule still has no row


def _pad_drc_types(board: Path, rule: str, min_mm: float) -> set[str]:
    """Violation types kicad-cli reports for a test-local rule on through-hole pads (the one tolerated .kicad_dru)."""
    from boardproof import kicad_cli

    text = f'(version 1)\n(rule pth_probe (condition "A.Pad_Type == \'Through-hole\'") (constraint {rule} (min {min_mm:.4f}mm)))\n'
    write_layer.save_bytes(text.encode("utf-8"), board.with_suffix(".kicad_dru"), verify=lambda path: None)
    return {v["type"] for v in kicad_cli.run_drc(board)["violations"] if "pth_probe" in str(v)}  # the rule name is in the (localised) description


def test_demo_board_pad_minima_agree_with_kicad_drc(kicad_demos_dir: Path, tmp_path: Path) -> None:
    """Cross-check on KiCad's pic_programmer demo: a rule just above our measured minimum is violated, one just below is not."""
    from boardproof.manufacturing_profiles.compare import _placed_minima
    from tests._kicad_oracle import copy_board

    board = copy_board(kicad_demos_dir, "pic_programmer/pic_programmer.kicad_pcb", tmp_path)
    minima, gaps = _placed_minima(board)
    for row, rule in (("pth_drill_mm", "hole_size"), ("annular_ring_mm", "annular_width")):
        value = minima[row]
        assert _pad_drc_types(board, rule, value + 0.002), (row, value, gaps)
        assert not _pad_drc_types(board, rule, value - 0.002), (row, value, gaps)


@pytest.mark.parametrize("shape", ["rect", "oval"])
def test_round_hole_ring_comes_from_the_shorter_pad_side(tmp_path: Path, shape: str) -> None:
    result = _pad_result(_pad_board(tmp_path, size="1.6 0.8", drill="(drill 0.7)", shape=shape), _all_above_floor())
    f = _finding(result, "annular_ring_mm")  # (0.8 - 0.7) / 2; the longer side would say 0.45
    assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.05))


def test_chamfered_pad_ring_is_ambiguous(tmp_path: Path) -> None:
    extra = "(roundrect_rratio 0.1) (chamfer_ratio 0.3) (chamfer top_left)"
    result = _pad_result(_pad_board(tmp_path, shape="roundrect", extra=extra), _all_above_floor())
    assert _finding(result, "annular_ring_mm")["verdict"] == "board_rule_ambiguous"


@pytest.mark.parametrize(
    "stack",
    [
        "(padstack (mode weird) (layer \"Inner\" (shape circle) (size 1 1)))",
        '(padstack (layer "Inner" (shape circle) (size 1 1)))',
        "(padstack (mode front_inner_back)) (padstack (mode front_inner_back))",
    ],
)
def test_unknown_missing_or_doubled_padstack_gives_no_ring(stack: str) -> None:
    # parsed directly: KiCad itself refuses to load some of these boards
    from kicad_tools.sexp import parse_string

    from boardproof.manufacturing_profiles.compare import _pad_pth

    pad = parse_string(f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.6) {stack})')
    drill, ring, why = _pad_pth(pad)
    assert (drill, ring) == (pytest.approx(0.6), None) and why


@pytest.mark.parametrize("layer", ["Inner", "B.Cu"])
def test_chamfer_on_a_padstack_layer_gives_no_ring(layer: str) -> None:
    from kicad_tools.sexp import parse_string

    from boardproof.manufacturing_profiles.compare import _pad_pth

    stack = f'(padstack (mode front_inner_back) (layer "{layer}" (shape roundrect) (size 1 1) (chamfer_ratio 0.3) (chamfer top_left)))'
    pad = parse_string(f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.6) {stack})')
    drill, ring, why = _pad_pth(pad)
    assert (drill, ring) == (pytest.approx(0.6), None) and "chamfer" in why[0]


@pytest.mark.parametrize("drill", ["(drill 0)", "(drill -0.3)", "(drill 0.6 0.6)", "(drill oval 1)", "(drill oval 0 1)"])
def test_malformed_drill_is_ambiguous_per_row_never_ok(tmp_path: Path, drill: str) -> None:
    from kicad_tools.sexp import parse_string

    from boardproof.manufacturing_profiles.compare import _pad_pth

    pad = parse_string(f'(pad "1" thru_hole circle (at 0 0) (size 1 1) {drill})')
    assert _pad_pth(pad)[:2] == (None, None) and _pad_pth(pad)[2]
    # one odd pad blanks only its own rows: the board still reads, both rows say ambiguous (P9)
    result = _pad_result(_pad_board(tmp_path, drill=drill), _all_above_floor())
    assert _finding(result, "pth_drill_mm")["verdict"] == "board_rule_ambiguous"
    assert _finding(result, "annular_ring_mm")["verdict"] == "board_rule_ambiguous"
    assert result["meets_fab_floor"] is None


def test_pad_without_a_size_keeps_the_drill_and_has_no_ring() -> None:
    from kicad_tools.sexp import parse_string

    from boardproof.manufacturing_profiles.compare import _pad_pth

    pad = parse_string('(pad "1" thru_hole circle (at 0 0) (drill 0.6))')
    drill, ring, why = _pad_pth(pad)
    assert (drill, ring) == (pytest.approx(0.6), None) and why
