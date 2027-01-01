"""Issue 914: five false alarms of the pre-order check on a real board, each with the case that must still be reported."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import decoupling_check as dc
from boardproof import fab_assembly, order_tables, write_layer
from boardproof import pre_order_check as poc
from boardproof.manufacturing_profiles import fab_measure
from boardproof.manufacturing_profiles.registry import get_profile
from boardproof.toolsets import manufacturing as mf
from tests import test_decoupling_check as decoupling
from tests import test_fab_export as export
from tests import test_pre_order_shift as shift

# --------------------------------------------------------------------------- 1: net ties and mounting holes


def _footprint(lib: str, ref: str, attr: list[str], pads: list[tuple[str, str]], groups: str | None = None) -> SExp:
    node = SExp.list("footprint", write_layer.string(lib), SExp.list("property", write_layer.string("Reference"), write_layer.string(ref)))
    flags = SExp.list("attr")
    for index, word in enumerate(attr):
        write_layer.set_symbol(flags, index, word)
    node.append(flags)
    for number, kind in pads:
        node.append(SExp.list("pad", write_layer.string(number), SExp.atom(kind), SExp.atom("circle")))
    if groups:
        node.append(SExp.list("net_tie_pad_groups", write_layer.string(groups)))
    return node


def test_only_a_proven_net_tie_or_mounting_hole_that_the_board_leaves_out_is_nothing_to_fit():
    out = ["exclude_from_pos_files", "exclude_from_bom"]
    tie = [("1", "smd"), ("2", "smd")]
    board = SExp.list("kicad_pcb",
                      _footprint("NetTie:NetTie-2", "NT1", out, tie, "1, 2"),
                      _footprint("MountingHole:M3", "H1", out, [("", "np_thru_hole")]),
                      _footprint("MountingHole:M3_Pad_Via", "H2", out, [("1", "thru_hole"), ("1", "thru_hole")]),
                      # still parts
                      _footprint("NetTie:NetTie-2", "NT2", ["exclude_from_bom"], tie, "1, 2"),  # the board still places it
                      _footprint("Conn:Pin_1", "J1", out, [("1", "thru_hole")]),  # a wire soldered by hand
                      _footprint("NetTie:Odd", "NT3", out, [*tie, ("3", "smd")], "1, 2"),  # a pad outside the tie
                      _footprint("MountingHole:Two", "H3", out, [("1", "thru_hole"), ("2", "thru_hole")]))
    assert {ref: kind for ref, (_, kind) in fab_assembly.nothing_to_fit(board).items()} == {
        "NT1": "net tie", "H1": "mounting hole", "H2": "mounting hole"}


def test_the_export_leaves_nothing_to_fit_out_of_both_lists_and_keeps_a_part_without_a_number(tmp_path, monkeypatch):
    pcb = export._project(tmp_path)
    export._edit_footprint(pcb, "D1", export._set_attr("smd", "exclude_from_pos_files", "exclude_from_bom"))
    monkeypatch.setattr(mf, "_nothing_to_fit", lambda _pcb: {
        ref: (lib, "net tie") for ref, lib in (("D1", _library(pcb, "D1")), ("R1", _library(pcb, "R1")))})
    result = mf.export_manufacturing_package(pcb, tmp_path / "out", lcsc_overrides={"R1": "C2"})
    assert [(r["reference"], r["reason"].split(" (")[0]) for r in result["not_in_bom"]] == [("D1", "nothing to fit: net tie")]
    assert "D1" not in export._rows(result["bom"]) and result["bom_not_in_cpl"] == []
    assert "R1" in export._rows(result["bom"])  # it has a number, so somebody buys it
    assert "D1" not in result["parts_without_part_number"] and result["parts_without_part_number"]


def _library(pcb: Path, reference: str) -> str:
    return next(str(n.children[0].value) for n in write_layer.load(pcb).children
                if not n.is_atom and n.name == "footprint" and fab_assembly.raw_geometry.reference_of(n) == reference)


# --------------------------------------------------------------------------- 2: order files of another writer


def _foreign_cpl(at, *, turned=0.0, off=0.0, side="Bottom") -> str:
    x, y = at[0] / 1e6, at[1] / 1e6
    return ("Designator,Val,Mid X,Mid Y,Rotation,Layer\n"
            f"C1,10uF,{146.1 + x:.1f},{-102.5 + y:.1f},{turned:g},Top\n"
            f"U1,MCU,{153.0 + x + off:.1f},{-111.2 + y:.1f},90,{side}\n")


def _compare(tmp_path: Path, existing_cpl: str, existing_bom: str = "Designator,LCSC Part #,Note\nC1,C1525,x\n", **files) -> dict:
    existing = shift._set(tmp_path / "existing", shift.OLD, **{"cpl_jlcpcb.csv": existing_cpl, "bom_jlcpcb.csv": existing_bom, **files})
    fresh = shift._set(tmp_path / "fresh", shift.SHIFT, **{"bom_jlcpcb.csv": "Comment,Designator,LCSC Part #\n10uF,C1,C1525\n"})
    return poc.compare_order_files(existing, fresh)


def test_moved_files_of_another_writer_that_fit_are_compared_part_by_part(tmp_path):
    item = _compare(tmp_path, _foreign_cpl(shift.OLD))
    assert item["state"] == "warnings"  # the columns Val and Note are named
    assert item["different"] == [] and item["origin_offset_mm"] == {"x": -110.0, "y": 60.0}
    assert item["compared_by_part"]["cpl_jlcpcb.csv"] == {"parts": 2, "differences": [], "columns_not_compared": ["Val"]}
    assert item["compared_by_part"]["bom_jlcpcb.csv"]["columns_not_compared"] == ["Note"]


def test_a_rotation_a_moved_part_a_side_and_a_number_that_really_differ_are_named(tmp_path):
    item = _compare(tmp_path, _foreign_cpl(shift.OLD, turned=180, off=0.4, side="Top"), "Designator,LCSC Part #\nC1,C9999\n")
    assert item["state"] == "findings"
    assert item["compared_by_part"]["cpl_jlcpcb.csv"]["differences"] == [
        "C1: rotation 180 instead of 0", "U1: on the top instead of the bottom, position 0.4 mm off"]
    assert item["compared_by_part"]["bom_jlcpcb.csv"]["differences"] == ["C1: LCSC number C9999 instead of C1525"]


@pytest.mark.parametrize("files", [
    {"led-F_Cu.gtl": shift._gerber(move=1000)},  # the copper itself differs: no offset is proven
    {"led-PTH.drl": None},
])
def test_without_a_proven_offset_the_placement_file_stays_different(tmp_path, files):
    item = _compare(tmp_path, _foreign_cpl(shift.OLD), **files)
    assert item["state"] == "findings" and "cpl_jlcpcb.csv" in [d["file"] for d in item["different"]]
    assert "cpl_jlcpcb.csv" not in item.get("compared_by_part", {})


@pytest.mark.parametrize("text", [
    "Designator,Mid X,Mid Y,Rotation,Layer\nC1,1.0,2.0,0,Upside\n",
    "Designator,Mid X,Mid Y,Rotation,Layer\nC1,1,2,0,Top\n",
    "Designator,Mid X,Mid Y,Rotation,Layer\nC1,1.0,2.0,0,Top\nC1,1.0,2.0,0,Top\n",
    "Designator,Mid X,Mid Y,Layer\nC1,1.0,2.0,Top\n",
    "Designator,Mid X,Mid Y,Rotation,Layer\nR1-R4,1.0,2.0,0,Top\n",
])
def test_a_placement_table_that_is_not_understood_is_not_read(text):
    with pytest.raises(order_tables.NotRead):
        order_tables.read(text.encode(), placement=True)


def test_a_part_list_without_a_number_or_with_a_wrong_quantity_is_not_read_as_agreeing():
    with pytest.raises(order_tables.NotRead):
        order_tables.read(b"Designator,Comment\nC1,10uF\n", placement=False)
    with pytest.raises(order_tables.NotRead):
        order_tables.read(b'Designator,LCSC,Qty\n"C1,C2",C5,1\n', placement=False)
    old, new = (order_tables.read(text, placement=False) for text in (b"Designator,LCSC\nC1,\n", b"Designator,LCSC,MPN\nC1,,AB1\n"))
    assert order_tables.differences(old, new, None) == ["C1: its part number AB1 is not in the existing list"]


# --------------------------------------------------------------------------- 3: bulk capacitors


def _bulk_board(tmp_path: Path, value: str, *, inductor: bool = True) -> dict:
    """The rung-1 board with C1 carrying ``value``, 40 mm off, and (with ``inductor``) an inductor pad on its net beside it."""
    root = write_layer.load(decoupling.BOARD)
    c1 = decoupling._fp(root, "C1")
    for node in c1.children:
        if node.name == "property" and node.values and node.values[0] == "Value":
            write_layer.set_string(node, 1, value)
    at = c1.find("at")
    x = float(at.values[0]) + 40.0
    write_layer.set_number(at, 0, x)
    if inductor:
        part = write_layer.parse_string(c1.to_string())
        for node in part.children:
            if node.name == "property" and node.values and node.values[0] == "Reference":
                write_layer.set_string(node, 1, "L1")
        write_layer.set_number(part.find("at"), 0, x + 4.0)
        root.append(part)
    out = tmp_path / "bulk.kicad_pcb"
    write_layer.save(root, out)
    return dc.check_decoupling_placement(out, detail=True)


def test_a_bulk_capacitor_beside_its_inductor_is_counted_and_named_but_not_flagged(tmp_path):
    report = _bulk_board(tmp_path, "330uF/35V")
    [skipped] = report["skipped"]
    assert (skipped["reference"], skipped["reason"], skipped["nearer"], skipped["value"]) == ("C1", dc.BULK, "L1", "330uF/35V")
    assert "C1" not in [r["capacitor"] for r in report["capacitors"]["items"]] and report["summary"]["checked"] == 2
    assert "bulk_capacitors_not_judged" in report["summary"]["coverage_gaps"]
    item = poc._decoupling(tmp_path / "bulk.kicad_pcb", None, None)
    assert any("bulk capacitors" in r and "C1 (330uF/35V" in r for r in item["reasons"])
    assert any("1 of 2 capacitor supply pad(s) too far" in r for r in item["reasons"])


@pytest.mark.parametrize(("value", "inductor"), [("100n", True), ("10uF", True), ("330uF", False), ("bulk", True)])
def test_a_far_capacitor_stays_flagged_without_all_the_proof(tmp_path, value, inductor):
    assert decoupling.row(_bulk_board(tmp_path, value, inductor=inductor), "C1")["status"] == "too_far"


# --------------------------------------------------------------------------- 4: slots


def _slot(tmp_path: Path, width: float, length: float, config: str = "2layer_1oz") -> str:
    rules = get_profile("jlcpcb").configs[config]
    pad = SExp.list("pad", write_layer.string("1"), SExp.atom("thru_hole"), SExp.atom("oval"),
                    SExp.list("drill", SExp.atom("oval"), width, length))
    root = SExp.list("kicad_pcb", SExp.list("footprint", write_layer.string("a:b"), pad))
    return fab_measure.pth_drill_max(tmp_path / "x.kicad_pcb", root, rules)[0]


def test_a_slot_the_fabs_slot_figures_cover_may_be_longer_than_the_largest_drill(tmp_path):
    assert _slot(tmp_path, 1.6, 6.6) == fab_measure.OK


@pytest.mark.parametrize(("width", "length", "config", "verdict"), [
    (6.5, 14.0, "2layer_1oz", fab_measure.OUTSIDE),  # wider than the fab drills
    (0.4, 6.6, "2layer_1oz", fab_measure.NOT_PROVEN),  # narrower than its least slot
    (5.0, 6.6, "2layer_1oz", fab_measure.NOT_PROVEN),  # shorter than twice the width
    (1.6, 6.6, "1layer_1oz", fab_measure.NOT_PROVEN),  # no plated slot figure
])
def test_another_slot_stays_reported(tmp_path, width, length, config, verdict):
    assert _slot(tmp_path, width, length, config) == verdict


# --------------------------------------------------------------------------- 5: a key that fits nothing


def test_a_rotation_key_that_fits_no_part_is_told_by_the_export_and_the_check(tmp_path):
    pcb = export._project(tmp_path)
    result = mf.export_manufacturing_package(pcb, tmp_path / "out", rotation_corrections={"R1": 90.0})
    assert any("rotation_corrections key(s) fit no part" in w and w.endswith("R1") for w in result["warnings"])
    item = poc._order_files(result, poc.collect(tmp_path / "out"))
    assert any("rotation_corrections without a part" in r and "R1" in r for r in item["reasons"])
    assert item["state"] == "warnings"
