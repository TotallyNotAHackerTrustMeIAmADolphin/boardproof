"""One LCSC number on the same package under two footprint names is a warning, everything else an error (issue 706).

The names are KiCad's and the short ones other libraries use. ``0402`` and ``0603`` are codes of the imperial and of
the metric system, so a name with such a code alone is only read when the pads on the board show its size.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import bom_lcsc, raw_geometry
from tests import test_bom_lcsc as _bom
from tests.test_bom_lcsc import _set

# the fixtures of tests/test_bom_lcsc.py, reused
_template = _bom._template
project = _bom.project
tools = _bom.tools

ERROR, WARNING = "lcsc_on_different_footprints", "lcsc_same_package_two_names"
SMD2 = (("smd", -1.0), ("smd", 1.0))


def _board(parts: dict[str, tuple[str, tuple]]):
    """The raw tree of a board that is only read: reference -> (footprint name, pads as (kind, factor of half the pitch))."""
    prints = []
    for ref, (name, pads) in parts.items():
        rows = "".join(
            f'(pad "{i}" {kind} rect (at {x} 0) (size 0.3 0.3) (layers "F.Cu" "F.Mask"))' for i, (kind, x) in enumerate(pads, 1))
        prints.append(f'(footprint "Lib:{name}" (layer "F.Cu") (at 50 50 90) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")){rows})')
    return parse_string(f'(kicad_pcb (version 20241229) (generator "pcbnew") (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) {"".join(prints)})')


def _pitch(mm: float) -> tuple:
    return tuple((kind, side * mm / 2) for kind, side in SMD2)


def _findings(project: Path, tools: dict, board=None, **names: str) -> dict[str, list[dict]]:
    for ref in ("R33", "R34"):
        _set(tools, project, ref, LCSC="C2040", **({"Footprint": "Lib:" + names[ref]} if names else {}))
    more = {} if board is None else {"pcb_path": "board", "board_root": board}
    result = bom_lcsc.check_bom(str(project), references=["R33", "R34"], **more)
    assert result["ok"] is True, result
    rows = _bom._lines(result)
    return {ref: [f for f in rows[ref]["findings"] if f["code"] in (ERROR, WARNING)] for ref in rows}


def test_the_same_package_under_two_names_is_a_warning_on_both_lines(project, tools) -> None:
    board = _board({"R33": ("C_0402", _pitch(1.0)), "R34": ("C_0402_1005Metric", _pitch(0.96))})
    for found in _findings(project, tools, board).values():
        [one] = found
        assert (one["severity"], one["code"]) == ("warning", WARNING)
        assert "C_0402" in one["message"] and "C_0402_1005Metric" in one["message"]


def test_a_size_beyond_doubt_needs_no_board_and_a_hand_solder_variant_is_said(project, tools) -> None:
    [one] = _findings(project, tools, R33="C1210", R34="C_1210_3225Metric_Pad1.33x2.70mm_HandSolder")["R33"]
    assert (one["severity"], one["code"]) == ("warning", WARNING)
    assert "hand-solder variant with larger pads: ['C_1210_3225Metric_Pad1.33x2.70mm_HandSolder']" in one["message"]
    # without a board nothing shows whether 0402 alone is the imperial or the metric code
    [one] = _findings(project, tools, R33="C_0402", R34="C_0402_1005Metric")["R33"]
    assert (one["severity"], one["code"]) == ("error", ERROR) and "imperial and a metric code" in one["message"]


def test_a_warning_does_not_lower_a_line_that_is_an_error(project, tools) -> None:
    for ref, name in (("R33", "C1210"), ("R34", "C_1210_3225Metric")):
        _set(tools, project, ref, LCSC="C25804", Footprint="Lib:" + name)  # an 0603 part: package_footprint_mismatch
    rows = _bom._lines(bom_lcsc.check_bom(str(project), references=["R33", "R34"]))
    assert WARNING in {f["code"] for f in rows["R34"]["findings"]} and rows["R34"]["severity"] == "error"


# (name, pads) of the second footprint; the first is C_0603_1608Metric with its own pads
DIFFERENT = {
    "0603 metric by its full name": ("C_0201_0603Metric", _pitch(0.64)),
    "0603 metric by its pads": ("C_0603", _pitch(0.64)),
    "pads too far apart for the size": ("C_0603", _pitch(3.0)),
    "metric size only": ("C_1608", _pitch(1.55)),
    "metric size of another package": ("C_0603_1005Metric", _pitch(1.55)),
    "another family": ("R_0603_1608Metric", _pitch(1.55)),
    "another family, LED": ("LED_0603", _pitch(1.55)),
    "a size in a longer name": ("C_0603_1608Metric_Reverse", _pitch(1.55)),
    "an array": ("C_0603x4", _pitch(1.55)),
    "three pads": ("C_0603", (*_pitch(1.55), ("smd", 2.0))),
    "through hole": ("C_0603", (("thru_hole", -0.775), ("thru_hole", 0.775))),
}


@pytest.mark.parametrize("second", DIFFERENT.values(), ids=DIFFERENT.keys())
def test_another_package_or_any_doubt_stays_an_error(second) -> None:
    pads = {fp.reference: list(fp.pads) for fp in raw_geometry.read_footprints(_board({"A": ("C_0603_1608Metric", _pitch(1.55)), "B": second}))}
    found = bom_lcsc._two_names_finding("C1", [("C_0603_1608Metric", pads["A"], "1u"), (second[0], pads["B"], "1u")])
    assert found is not None and (found["severity"], found["code"]) == ("error", ERROR)


def test_one_different_package_among_equal_ones_keeps_the_error() -> None:
    names = ["C1210", "C_1210_3225Metric", "C_0805_2012Metric"]
    assert bom_lcsc._two_names_finding("C1", [(n, None, "1u") for n in names[:2]])["severity"] == "warning"
    assert bom_lcsc._two_names_finding("C1", [(n, None, "1u") for n in names])["severity"] == "error"
    assert bom_lcsc._two_names_finding("C1", [(names[0], None, "1u")] * 2) is None


@pytest.mark.parametrize("short,full", [("C_0201", "C_0201_0603Metric"), ("C_0402", "C_0402_1005Metric"), ("C_0603", "C_0603_1608Metric")])
def test_a_code_of_both_systems_is_not_read_without_a_board(short: str, full: str) -> None:
    found = bom_lcsc._two_names_finding("C1", [(short, None, "1u"), (full, None, "1u")])
    assert found["severity"] == "error" and "imperial and a metric code" in found["message"]


# review of ca5af6b, BLOCKS 1: one of two parts of different value has the wrong number, whatever the package
def test_two_values_on_one_number_under_two_names_stay_an_error(project, tools) -> None:
    _set(tools, project, "R33", Value="100nF")
    _set(tools, project, "R34", Value="10uF")
    for found in _findings(project, tools, R33="C1210", R34="C_1210_3225Metric").values():
        [one] = found
        assert (one["severity"], one["code"]) == ("error", ERROR) and "'100nF', '10uF'" in one["message"]


@pytest.mark.parametrize("a,b,severity", [
    ("1M", "1m", "error"), ("", "", "error"), ("C", "C", "error"), ("${VAL}1", "${VAL}1", "error"), ("@{1+1}", "@{1+1}", "error"),
    ("1k 1", "1k1", "error"), ("10\u00b3", "103", "error"), ("100n", "100n", "warning"),
])
def test_values_count_as_equal_only_when_they_are_the_same_text(a: str, b: str, severity: str) -> None:
    assert bom_lcsc._two_names_finding("C1", [("C1210", None, a), ("C_1210_3225Metric", None, b)])["severity"] == severity


def test_a_second_symbol_of_one_reference_with_another_value_keeps_the_error(project, tools, monkeypatch) -> None:
    for ref in ("R1", "R33", "R34"):
        _set(tools, project, ref, LCSC="C2040", Value="100nF", Footprint="Lib:C1210")
    _set(tools, project, "R33", Value="10uF")
    _set(tools, project, "R34", Footprint="Lib:C_1210_3225Metric")
    real = bom_lcsc.field_check._walk

    def walk(tree):  # R1 carries the reference R33 too: one line, whose first symbol (R1, 100nF) alone looks equal to R34
        for rel, rows in real(tree):
            for sym in rows:
                if sym.refs == ["R1"]:
                    sym.refs[:] = ["R33"]
            yield rel, rows

    monkeypatch.setattr(bom_lcsc.field_check, "_walk", walk)
    rows = _bom._lines(bom_lcsc.check_bom(str(project), references=["R33", "R34"]))
    assert len(rows["R33"]["units"]) == 2
    assert ERROR in {f["code"] for f in rows["R34"]["findings"]}
