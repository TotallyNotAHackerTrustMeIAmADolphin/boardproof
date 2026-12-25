"""One LCSC number on parts with different values is an error in both callers of the BOM check (issue 717).

Both callers: ``check_bom`` (the tool check_bom_against_lcsc) and the item bom_fields of run_pre_order_check.
"""

from __future__ import annotations

from itertools import permutations
from pathlib import Path

import pytest

from boardproof import bom_lcsc, value_compare
from boardproof import pre_order_check as poc
from tests import test_bom_lcsc as _bom
from tests.test_bom_lcsc import _set
from tests.test_bom_lcsc_two_names import _board, _pitch

# the fixtures of tests/test_bom_lcsc.py, reused
_template = _bom._template
project = _bom.project
tools = _bom.tools

DIFFERENT, UNPROVEN = "lcsc_on_different_values", "lcsc_values_not_compared"
CAP = "C_0402_1005Metric"
EXPORT = {"bom": "x", "parts_without_part_number": []}


def _both(project: Path, tools: dict, r33: str, r34: str) -> tuple[dict, dict]:
    """(check_bom, bom_fields) with R33 and R34 on one number, one footprint name and these values."""
    for ref, value in (("R33", r33), ("R34", r34)):
        _set(tools, project, ref, LCSC="C2040", Value=value, Footprint="Lib:" + CAP)
    board = _board({"R33": (CAP, _pitch(0.96)), "R34": (CAP, _pitch(0.96))})
    result = bom_lcsc.check_bom(str(project), references=["R33", "R34"])
    assert result["ok"] is True, result
    return result, poc._bom_fields(Path("board"), project, EXPORT, True, board)


@pytest.mark.parametrize("caller", [0, 1], ids=["check_bom_against_lcsc", "bom_fields"])
def test_two_values_on_one_number_are_an_error_that_names_everything(project, tools, caller) -> None:
    answer = _both(project, tools, "100nF", "10uF")[caller]
    found = {ln["reference"]: [f for f in ln["findings"] if f["code"] == DIFFERENT] for ln in answer["lines"]}
    for ref in ("R33", "R34"):
        [one] = found.get(ref, [None])
        assert one is not None and one["severity"] == "error"
        assert all(text in one["message"] for text in ("C2040", "R33", "R34", "'100nF'", "'10uF'"))
    if caller:
        assert answer["state"] == "findings" and any("'100nF' on R33; '10uF' on R34" in r for r in answer["reasons"])
    else:
        [one] = answer["value_findings"]
        assert one["parts"] == [{"reference": "R33", "value": "100nF"}, {"reference": "R34", "value": "10uF"}] and answer["has_errors"]


def test_what_is_not_proven_is_named_and_makes_the_item_incomplete(project, tools) -> None:
    result, item = _both(project, tools, "100nF 16V", "100nF 50V")
    [one] = result["value_findings"]
    assert one["code"] == UNPROVEN and all(t in one["message"] for t in ("C2040", "'100nF 16V' on R33", "'100nF 50V' on R34"))
    for ref in ("R33", "R34"):
        assert ("warning", UNPROVEN) in {(f["severity"], f["code"]) for f in _bom._lines(result)[ref]["findings"]}
        assert _bom._lines(result)[ref]["severity"] == "warning"
    assert not result["has_errors"]
    assert item["state"] == "incomplete" and one["message"] in item["reasons"]


def test_two_spellings_of_one_value_are_no_finding_and_no_doubt_about_two_names(project, tools) -> None:
    result, item = _both(project, tools, "100nF", "0.1uF")
    assert result["value_findings"] == [] and not any("C2040" in r for r in item["reasons"])
    _set(tools, project, "R33", Footprint="Lib:C1210")
    _set(tools, project, "R34", Footprint="Lib:C_1210_3225Metric")
    rows = _bom._lines(bom_lcsc.check_bom(str(project), references=["R33", "R34"]))
    assert "lcsc_same_package_two_names" in {f["code"] for f in rows["R33"]["findings"]}


def test_a_part_without_a_footprint_is_compared_and_a_skipped_part_is_not(project, tools) -> None:
    for ref, value in (("R33", "10k"), ("R34", "22k"), ("R30", "33k"), ("R31", "47k")):  # R30 is DNP, R31 off board
        _set(tools, project, ref, LCSC="C2040", Value=value)
    _set(tools, project, "R33", Footprint="")
    done = tools["set_symbol_flags"](str(project), [{"reference": "R34", "in_bom": False}])  # the check never looks at in_bom
    assert done["ok"] is True, done
    [one] = bom_lcsc.check_bom(str(project))["value_findings"]
    assert one["code"] == DIFFERENT and [p["reference"] for p in one["parts"]] == ["R33", "R34"]


# (reference, value), (reference, value), the answer
PAIRS = [
    # two spellings of one value
    ("C1", "100nF", "C2", "0.1uF", "equal"), ("C1", "100n", "C2", "100nF", "equal"), ("C1", "100NF", "C2", "0.1\u00b5F", "equal"),
    ("R1", "4k7", "R2", "4.7k", "equal"), ("R1", "R47", "R2", "470m", "equal"), ("R1", "47", "R2", "47 Ohm", "equal"),
    ("C1", "100 nF 16V \u00b110%", "C2", "0.1uF/10%/16V", "equal"), ("U1", "LM358", "U2", "LM358", "equal"),
    # proven different
    ("R1", "1M", "R2", "1m", "different"), ("R1", "4k7", "R2", "47k", "different"), ("R1", "R47", "R2", "47R", "different"),
    ("C1", "100nF 16V", "C2", "10uF 25V", "different"), ("C1", "100nF MLCC", "C2", "10uF MLCC", "different"),
    ("R1", "100", "R2", "220", "different"), ("Y1", "8MHz", "Y2", "16MHz", "different"), ("R1", "10k NTC", "R2", "22k NTC", "different"),
    ("L1", "10uH 50m\u03a9", "L2", "22uH 80m\u03a9", "different"), ("C1", "100n", "L1", "100n", "different"),
    # a rating that only one states or that differs
    ("C1", "100nF 16V", "C2", "100nF", "unproven"), ("R1", "10k 1%", "R2", "10k 5%", "unproven"),
    # a word beside the value that is not known can change it
    ("C1", "2x 100n", "C2", "200n", "unproven"), ("R1", "3 300k", "R2", "300k", "unproven"), ("R1", "3 300k", "R2", "3 0.3M", "unproven"),
    ("R1", "1k 1", "R2", "1k1", "unproven"), ("R1", "10k 4k7", "R2", "10k", "unproven"),
    # no value stated
    ("C1", "", "C2", "", "unproven"), ("C1", "", "C2", "100nF", "unproven"), ("C1", "C", "C2", "C", "unproven"),
    ("C1", "${V}1", "C2", "${V}1", "unproven"), ("C1", "100nF ${V}", "C2", "10uF ${V}", "unproven"),
    # texts with two meanings
    ("R1", "100", "R2", "100R", "unproven"), ("R1", "0603", "R2", "0402", "unproven"), ("R1", "4E7", "R2", "4.7", "unproven"),
    ("R1", "829", "R2", "8.2", "unproven"), ("C1", "103", "C2", "10n", "unproven"), ("C1", "103K", "C2", "10nF", "unproven"),
    ("C1", "10MF", "C2", "10uF", "unproven"), ("R1", "10KF", "R2", "10k", "unproven"), ("R1", "100F", "R2", "100R", "unproven"),
    ("L1", "4R7", "L2", "4.7u", "unproven"), ("L1", "10R", "L2", "22uH", "unproven"), ("R1", "100n", "R2", "100nF", "unproven"),
    ("R1", "4,7k", "R2", "7k", "unproven"), ("U1", "78M05", "U2", "79M05", "unproven"),
    # a unit nothing states
    ("X1", "100n", "X2", "0.1u", "unproven"), ("X1", "100n", "C2", "10uF", "unproven"), ("X1", "100n", "C2", "100n", "unproven"),
    # review of 6dc65bd: a rating written directly behind the value is no decimal place
    ("CE1", "100u10V", "CE2", "100u100V", "unproven"), ("RS1", "10k1W", "RS2", "10k10W", "unproven"), ("C1", "100u10", "C2", "100u100", "unproven"),
    ("CE1", "100u16V", "CE2", "100u25V", "unproven"), ("CE1", "47u16V", "CE2", "47uF 16V", "unproven"), ("C1", "100n16", "C2", "100nF 16V", "unproven"),
    ("C1", "1u16", "C2", "1uF 16V", "unproven"), ("R1", "100k1", "R2", "100k 1%", "unproven"), ("R1", "10k5", "R2", "10k 5%", "unproven"),
    ("R1", "10R5", "R2", "10R 5%", "unproven"), ("R1", "1k10", "R2", "1k 10%", "unproven"),
    ("R1", "1R10", "R2", "1R 10%", "unproven"), ("R1", "4R7", "R2", "4.7", "equal"),
    ("C1", "0u22", "C2", "220nF", "equal"), ("CE1", "4u7F", "CE2", "4.7uF", "equal"), ("R1", "0R01", "R2", "10m", "equal"),
    ("CE1", "10u5F", "CE2", "10uF 5%", "unproven"), ("CE1", "1u10F", "CE2", "1uF 10V", "unproven"),
    # the other listed forms
    ("L1", "2u2", "L2", "2.2UH", "equal"), ("L1", "1H", "L2", "1000mH", "equal"), ("LX1", "4u7H", "LX2", "4.7uH", "equal"),
    ("RV1", "10kOhm", "RV2", "10000 Ohm", "equal"), ("RV1", "10R", "RV2", "10 Ohm", "equal"), ("R1", "4u7F", "R2", "4.7uF", "equal"),
    # one text on two kinds of part
    ("C1", "10", "L1", "10", "unproven"), ("R1", "4E7", "C1", "4E7", "unproven"),
    # F and H are also tolerance letters, R0402 is a package
    ("R1", "10mF", "R2", "10m", "unproven"), ("R1", "10mF", "R2", "10m\u03a9 1%", "unproven"), ("R1", "4m7F", "R2", "4m7", "unproven"),
    ("C1", "100nH", "C2", "100nF", "unproven"), ("RS1", "10mF", "RS2", "10m\u03a9", "unproven"),
    ("R1", "R0402", "R2", "10k", "unproven"), ("R1", "R0402", "R2", "R0603", "unproven"), ("R1", "100", "R2", "0100", "unproven"),
    # two properties of one part, not two values
    ("F1", "3A", "F2", "250V", "unproven"), ("Y1", "8MHz", "Y2", "20pF", "unproven"), ("FB1", "600 Ohm", "FB2", "1uH", "unproven"),
    ("L1", "600 Ohm", "L2", "1uH", "unproven"), ("C1", "16V", "C2", "25V", "unproven"), ("F1", "3A 250V", "F2", "5A 250V", "unproven"),
    ("C1", "100nF 10uF", "C2", "1uF", "unproven"), ("C1", "100nF +10%", "C2", "100nF \u00b110%", "unproven"),
    ("R1", "10k 100 Ohm", "R2", "22k", "unproven"), ("R1", "1206", "R2", "2512", "unproven"), ("CE1", "16V CAP", "CE2", "25V CAP", "unproven"),
    ("C1", "100nF or2", "C2", "or2 0.1uF", "unproven"),  # an unknown word can mean something else in another place
    ("R1", "22 1%", "R2", "47 1%", "different"), ("R1", "22 1%", "R2", "22R 1%", "equal"),
    # delta review of 7be62c1: a bare number counts only beside known ratings
    ("R1", "RES 1", "R2", "RES 2", "unproven"), ("R1", "R_1", "R2", "R_2", "unproven"), ("R1", "10 PTC", "R2", "10k PTC", "unproven"),
    # a marking code with a tolerance letter
    ("C1", "101F", "C2", "100pF", "unproven"), ("C1", "1001F", "C2", "1nF", "unproven"), ("L1", "101H", "L2", "100uH", "unproven"),
    ("C1", "1F 5.5V", "C2", "0.47F 5.5V", "different"),
    ("R1", "103K", "R2", "10k", "unproven"), ("R1", "103M", "R2", "10k", "unproven"), ("R1", "103K", "R2", "103k", "unproven"), ("R1", "100K", "R2", "100k", "equal"),
    ("R1", "10MOHM", "R2", "10mOhm", "unproven"),
    ("C1", "100u6", "C2", "100uF 6V", "unproven"), ("CE1", "100u10F", "CE2", "100u100F", "unproven"),
    # a voltage, a current or a power alone is a rating: a relay has one for its coil and one for its contact
    ("K1", "5V", "K2", "250V", "unproven"), ("F1", "3A", "F2", "5A", "unproven"),
    # part names
    ("U1", "LM358", "U2", "LM358DR", "unproven"),
]


@pytest.mark.parametrize("ref_a,a,ref_b,b,answer", PAIRS)
def test_two_values_compare_the_same_in_both_directions(ref_a, a, ref_b, b, answer) -> None:
    assert value_compare.compare((ref_a, a), (ref_b, b)) == value_compare.compare((ref_b, b), (ref_a, a)) == answer


def test_the_answer_for_many_parts_does_not_depend_on_their_order() -> None:
    parts = [("C1", "100nF"), ("C2", "0.1uF"), ("C3", "10uF"), ("C4", "100nF 16V")]
    answers = {str((found := value_compare.unlike(p), value_compare.named(found["different"]))) for p in permutations(parts)}
    assert len(answers) == 1
    found = value_compare.unlike(parts)
    assert found == {"different": sorted(parts), "unproven": [parts[0], parts[1], parts[3]]}
    assert value_compare.unlike([("C1", "100nF"), ("C2", "100nF"), ("C3", "0.1uF")]) == {"different": [], "unproven": []}


def test_every_part_of_a_text_that_states_no_value_is_named() -> None:
    assert value_compare.unlike([("C1", ""), ("C2", "")])["unproven"] == [("C1", ""), ("C2", "")]
    assert value_compare.unlike([("C1", "")]) == {"different": [], "unproven": []}  # one part alone has nothing to differ from


def test_one_text_on_two_kinds_of_part_is_compared() -> None:
    assert value_compare.unlike([("C1", "100n"), ("L1", "100n")])["different"] == [("C1", "100n"), ("L1", "100n")]


def test_the_two_names_rule_gets_the_references_and_a_finding_stays_on_its_lines(project, tools) -> None:
    for ref, value, name in (("R33", "4k7", "R1210"), ("R34", "4.7k", "R_1210_3225Metric")):  # equal only on R<n>
        _set(tools, project, ref, LCSC="C2040", Value=value, Footprint="Lib:" + name)
    rows = _bom._lines(bom_lcsc.check_bom(str(project), references=["R33", "R34"]))
    assert [f["code"] for f in rows["R33"]["findings"] if "2 different footprints" in f["message"]] == ["lcsc_same_package_two_names"]
    _set(tools, project, "R34", Value="4.7k 1%")
    _set(tools, project, "R10", LCSC="C2040", Value="22k")
    rows = _bom._lines(bom_lcsc.check_bom(str(project), references=["R10", "R33", "R34"]))
    carries = {ref: {f["code"] for f in ln["findings"]} & {DIFFERENT, UNPROVEN} for ref, ln in rows.items()}
    assert carries == {"R10": {DIFFERENT}, "R33": {DIFFERENT, UNPROVEN}, "R34": {DIFFERENT, UNPROVEN}}
