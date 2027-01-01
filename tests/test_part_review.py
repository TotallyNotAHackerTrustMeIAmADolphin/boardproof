"""Parts the owner should look at (issue 912): a value that stands out among its like, and parts marked not to be placed."""

from __future__ import annotations

from kicad_tools.sexp import parse_string

from boardproof import model_paths, owner_report, part_review, project_check, write_layer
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
    extra += ' (model "part.step")'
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
        assert _review(*NEIGHBOURS, *extra) == ([], {"values": [], "marked": [], "not_listed": [], "no_model": []})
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
    assert _review(*resistors) == ([], {"values": [], "marked": [], "not_listed": [], "no_model": []})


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


def test_a_footprint_without_a_3d_model_is_named_on_the_line_of_things_to_judge(tmp_path, stubbed):
    """Issue 934, on a board KiCad wrote: with its three models nothing is said; without R1's, R1 is named."""
    pcb = base._project(tmp_path)
    with_models = base._run(pcb, tmp_path / "with")
    assert with_models["states"]["part_review"] == "no_findings" and with_models["items"]["part_review"]["no_model_count"] == 0
    root = write_layer.load(pcb)
    [r1] = [f for f in root.find_children("footprint") if str(f.get_string(0)).startswith("Resistor_SMD")]
    r1.remove(r1.find_children("model")[0])
    write_layer.save(root, pcb)
    result = base._run(pcb, tmp_path / "without")
    assert result["states"]["part_review"] == "warnings"
    assert result["items"]["part_review"]["no_model"] == [{"reference": "R1", "footprint": "Resistor_SMD:R_0805_2012Metric"}]
    [said] = [s for s in result["small_or_to_judge"] if "3D model" in s]
    assert said.startswith("Parts to look at") and said.endswith(": R1")
    # the schematic check counts them beside all_resolved, and no verdict of its changes
    checked = model_paths.check_board(pcb)
    assert (checked["footprints_without_model"], checked["footprints_without_model_count"]) == (["R1"], 1)
    assert project_check.check_project(
        str(pcb.with_suffix(".kicad_sch")), None, None,
        lambda _sheet: {"status": "ok", "unconnected_pins": [], "no_connect_pins": [], "connection_issues": [],
                        "missing_from_netlist": []})["totals"]["footprints_without_model"] == 1


def _bare(ref: str, lib: str, attr: str = "", *pads: str, extra: str = "") -> str:
    attrs = f"(attr {attr})" if attr else ""
    return f'(footprint "{lib}" (property "Reference" "{ref}") {attrs} {" ".join(pads)} {extra})'


def test_only_a_proven_tie_hole_fiducial_test_point_or_drawing_goes_without_a_model():
    """A kind alone is no proof: a bought shunt or antenna can have net-tie pads, so the board must also say it is not bought."""
    both = "exclude_from_bom exclude_from_pos_files"
    one = '(pad "1" smd circle)'
    fiducial = '(pad "" smd circle (property pad_prop_fiducial_glob))'
    parts, rows = _review(
        _bare("NT1", "NetTie:NetTie-2", both, one, '(pad "2" smd circle)', extra='(net_tie_pad_groups "1,2")'),
        _bare("H1", "MountingHole:MountingHole_3.2mm", both, '(pad "" np_thru_hole circle)'),
        _bare("FID1", "Fiducial:Fiducial_1mm", "smd exclude_from_bom", fiducial),
        _bare("TP1", "TestPoint:TestPoint_Pad_D1.0mm", both, one),
        _bare("G1", "Symbol:Logo", both),
        # after a schematic sync a hole or tie keeps only the parts-list mark (KiCad's symbols of them are "not in BOM")
        _bare("H3", "MountingHole:MountingHole_4.3mm_M4", "exclude_from_bom", '(pad "" np_thru_hole circle)'),
        _bare("H4", "MountingHole:MountingHole_3.2mm_M3_Pad", "exclude_from_bom", '(pad "1" thru_hole circle)'),
        _bare("NT3", "NetTie:NetTie-2", "exclude_from_bom", one, '(pad "2" smd circle)', extra='(net_tie_pad_groups "1,2")'),
        # none of these is proven, so each is named
        _bare("NT2", "Resistor_SMD:R_Shunt_Kelvin", "smd", one, '(pad "2" smd circle)', extra='(net_tie_pad_groups "1,2")'),
        _bare("H2", "Mechanical:Standoff", "", '(pad "" np_thru_hole circle)'),
        _bare("J1", "Connector:Wire_Pad", both, one),
        _bare("TP3", "TestPoint:TestPoint_Bridge", both, one, '(pad "2" smd circle)'),
        _bare("TP4", "TestPoint:TestPoint_Pad", "exclude_from_bom", one),
        _bare("TP5", "TestPoint:TestPoint_Pad", "exclude_from_pos_files", one),
        _bare("FID3", "Fiducial:Fiducial_1mm", "smd exclude_from_bom", '(pad "1" smd circle (property pad_prop_fiducial_glob))'),
        _bare("FID4", "Fiducial:Fiducial_1mm", "smd exclude_from_bom", fiducial, '(pad "" smd circle)'),
        _bare("FID5", "Fiducial:Fiducial_1mm", "smd", fiducial),
        _bare("G3", "Symbol:Logo", "exclude_from_bom"),
        _bare("TP2", "TestPoint:TestPoint_Loop", "through_hole", one),  # bought
        _bare("FID2", "Fiducial:Fiducial_1mm", "smd exclude_from_bom", '(pad "" smd circle)'),
        _bare("G2", "Symbol:Logo"),
        _bare("U1", "Package:SOT-23", "", one),
        _bare("U2", "Package:SOT-23", "", one, extra='(model "a.step" (hide yes))'),
        _bare("U3", "Package:SOT-23", "", one, extra='(model "")'),
        _bare("U4", "Package:SOT-23", "", one, extra='(model "a.step" (hide yes)) (model "b.step")'))
    named = ["FID2", "FID3", "FID4", "FID5", "G2", "G3", "H2", "J1", "NT2", "TP2", "TP3", "TP4", "TP5", "U1", "U2", "U3"]
    assert [r["reference"] for r in rows["no_model"]] == named
    [line] = [text for text in _lines(parts) if "3D model" in text]
    assert line.startswith("16 part(s)") and line.endswith(", ".join(named))
