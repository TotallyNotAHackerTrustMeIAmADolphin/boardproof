"""Parts the owner should look at (issue 912): a value that stands out among its like, and parts marked not to be placed."""

from __future__ import annotations

from kicad_tools.sexp import parse_string

from boardproof import owner_report, part_review
from boardproof import pre_order_check as poc
from tests import test_pre_order_check as base
from tests.test_passive_distance import fp, pad, two

stubbed = base.stubbed  # the gate and the export as stubs
NOTHING_LEFT_OUT = {"status": "ok", "not_in_bom": []}


def _cap(ref: str, value: str, a: str = "+3V3", b: str = "GND", attr: str = "") -> str:
    return _with(two(ref, 0, 0, a, b), value, attr)


def _with(footprint: str, value: str, attr: str = "", tie: bool = False) -> str:
    extra = f'(property "Value" "{value}" (at 0 0) (layer "F.Fab"))' + (f" (attr {attr})" if attr else "")
    extra += ' (net_tie_pad_groups "1,2")' if tie else ""
    return footprint[:-1] + f" {extra})"


def _board(*footprints: str):
    return parse_string(f"(kicad_pcb (version 20241229) {' '.join(footprints)})")


def _review(*footprints: str, export: dict | None = None):
    return part_review.review(_board(*footprints), NOTHING_LEFT_OUT if export is None else export)


def _lines(parts, state: str = "warnings") -> list[str]:
    assert all(reason.kind == owner_report.JUDGE for at, reason in parts if at != "no_findings")
    return [str(reason) for at, reason in parts if at == state]


NEIGHBOURS = tuple(_cap(f"C{i}", "100nF") for i in (1, 2, 3))


def test_the_planted_capacitor_of_100pf_among_100nf_is_named_with_its_neighbours():
    parts, rows = _review(*NEIGHBOURS, _cap("C4", "100pF"))
    [line] = _lines(parts)
    for said in ("C4", "'100pF'", "'100nF'", "C1, C2, C3", "+3V3", "GND"):
        assert said in line
    assert [r["reference"] for r in rows["values"]] == ["C4"]


def test_a_bulk_capacitor_another_pair_of_nets_and_a_single_neighbour_are_no_outlier():
    for extra in ((_cap("C4", "10uF"),), (_cap("C4", "1nF"),), (_cap("C4", "10pF"),), (_cap("C4", "100pF", "+1V8"),)):
        assert _review(*NEIGHBOURS, *extra) == ([], {"values": [], "marked": [], "not_listed": []})
    assert _lines(_review(NEIGHBOURS[0], _cap("C4", "100pF"))[0]) == []


def test_a_small_capacitor_for_high_frequencies_beside_another_majority_is_no_outlier():
    """As on the demo vme-wren: 100pF, two of 100nF and many of 1uF on one clock supply."""
    many = tuple(_cap(f"C{i}", "1uF") for i in (6, 7, 8, 9))
    assert _lines(_review(*NEIGHBOURS[:2], *many, _cap("C4", "100pF"))[0]) == []


def test_as_many_small_capacitors_as_large_ones_are_a_design_and_no_outlier():
    assert _lines(_review(*NEIGHBOURS, *(_cap(f"C{i}", "100pF") for i in (4, 5, 6)))[0]) == []


def test_a_capacitor_that_is_not_fitted_is_not_compared():
    assert _review(NEIGHBOURS[0], _cap("C2", "100nF", attr="dnp"), _cap("C4", "100pF"))[1]["values"] == []


def test_a_capacitor_that_only_the_schematic_marks_dnp_is_not_compared():
    export = {"status": "ok", "not_in_bom": [{"reference": "C4", "reason": "dnp"}]}
    assert _review(*NEIGHBOURS, _cap("C4", "100pF"), export=export)[1]["values"] == []


def test_only_capacitors_are_compared():
    resistors = tuple(_with(two(f"R{i}", 0, 0, "+3V3", "GND"), value) for i, value in enumerate(("100k", "100k", "100k", "100", "TBD"), 1))
    assert _review(*resistors) == ([], {"values": [], "marked": [], "not_listed": []})


def test_a_capacitor_with_both_pads_on_one_net_is_not_compared():
    shorted = tuple(_cap(f"C{i}", value, "GND", "GND") for i, value in enumerate(("100nF", "100nF", "100nF", "100pF"), 1))
    assert _lines(_review(*shorted)[0]) == []


def test_a_value_that_cannot_be_read_among_its_like_is_incomplete_and_counted():
    parts, _ = _review(*NEIGHBOURS, _cap("C4", "TBD"))
    [line] = _lines(parts, "incomplete")
    assert "1 capacitor(s)" in line and "C4 'TBD'" in line
    assert _review(NEIGHBOURS[0], _cap("C4", "TBD"))[0] == []  # nothing to compare with


def test_a_board_that_names_no_net_was_not_compared():
    bare = _with(two("C1", 0, 0, None, None), "100nF")
    assert "no pad" in _lines(_review(bare)[0], "incomplete")[0]


def test_dnp_and_excluded_from_both_are_one_line_each_and_the_rest_is_counted():
    parts, rows = _review(
        _with(two("R1", 0, 0, "A", "B"), "10k", "smd dnp"),
        _with(two("R2", 0, 0, "A", "B"), "22k"),
        _with(two("C38", 0, 0, "+5V", "GND"), "330uF", "exclude_from_bom exclude_from_pos_files"),
        _with(fp("H1", 0, 0, pad("1", 0, 0, "GND")), "Hole", "dnp"),
        _with(two("JP1", 0, 0, "A", "B"), "Jumper", "exclude_from_bom exclude_from_pos_files", tie=True),
        _with(two("R3", 0, 0, "A", "unconnected-(R3-Pad2)"), "1k", "dnp"),
        _with(two("J1", 0, 0, "A", "B"), "Conn", "exclude_from_pos_files"),
        export={"status": "ok", "not_in_bom": [{"reference": "R2", "reason": "dnp"}]})
    dnp, both = _lines(parts)
    assert dnp.startswith("2 part(s)") and "R1 '10k'" in dnp and "R2 '22k' (schematic)" in dnp
    assert both.startswith("1 part(s)") and "C38 '330uF'" in both
    assert all("3 further" in line and "J1" not in line for line in (dnp, both))
    assert [r["reference"] for r in rows["not_listed"]] == ["H1", "JP1", "R3"]


def test_without_the_parts_list_the_schematics_dnp_is_not_known():
    parts, _ = _review(*NEIGHBOURS, export={"status": "incomplete"})
    assert "schematic" in _lines(parts, "incomplete")[0]


def test_the_pre_order_check_tells_the_owner_as_a_thing_to_judge(tmp_path, monkeypatch, stubbed):
    found = ([("warnings", owner_report.Said("C4 '100pF' stands out", kind=owner_report.JUDGE))],
             {"values": [{"reference": "C4"}], "marked": [], "not_listed": []})
    monkeypatch.setattr(part_review, "review", lambda *_a: found)
    result = base._run(base._project(tmp_path), tmp_path / "order")
    assert result["states"]["part_review"] == "warnings" and result["items"]["part_review"]["values_count"] == 1
    assert "Parts to look at: C4 '100pF' stands out" in result["small_or_to_judge"]
    [said] = [s for s in result[owner_report.KEY]["small_or_to_judge"] if "C4 '100pF'" in s]
    assert said.startswith("Parts to look at")
    assert "part_review" in poc.ITEMS
