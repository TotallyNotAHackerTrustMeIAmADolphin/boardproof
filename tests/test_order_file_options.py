"""Issue 705: order files under other names and with subtracted soldermask, and a position offset per part."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string
from mcp.client import Client
from mcp.server.mcpserver import MCPServer

from boardproof import fab_assembly, write_layer
from boardproof import pre_order_check as poc
from boardproof.toolsets import manufacturing as mf
from tests import test_fab_export as fab
from tests import test_pre_order_check as order
from tests import test_pre_order_shift as shift

NAMES = {"bom_jlcpcb.csv": "parts.csv", "cpl_jlcpcb.csv": "sites.csv"}

# --------------------------------------------------------------------------- other names


def _renamed(tmp_path: Path, names=NAMES, given=NAMES, at=shift.SHIFT, **existing) -> dict:
    shift._set(tmp_path / "old", **existing)
    for new, old in names.items():
        (tmp_path / "old" / new).rename(tmp_path / "old" / old)
    return poc.compare_order_files(poc.collect(tmp_path / "old"), shift._set(tmp_path / "new", at), names=given)


def test_files_under_the_names_the_caller_gives_are_compared_and_named(tmp_path):
    item = _renamed(tmp_path)
    assert item["state"] == "no_findings" and item["origin_offset_mm"] == {"x": -110.0, "y": 60.0}, item
    assert item["order_file_names"] == NAMES and not item["only_fresh"] and not item["not_compared"]
    assert any("parts.csv as bom_jlcpcb.csv" in r and "sites.csv as cpl_jlcpcb.csv" in r for r in item["reasons"])


def test_without_the_names_the_files_are_named_and_nothing_matches(tmp_path):
    item = _renamed(tmp_path, given=None)
    assert item["state"] == "findings" and "origin_offset_mm" not in item and item["order_file_names"] == {}
    assert item["only_fresh"] == sorted(NAMES) and sorted(item["not_compared"]) == ["parts.csv", "sites.csv"]


def test_a_renamed_file_that_differs_is_a_finding_under_its_own_name(tmp_path):
    item = _renamed(tmp_path, **{"cpl_jlcpcb.csv": shift._cpl(rotation=90.0)})
    assert item["state"] == "findings" and "sites.csv" in {d["file"] for d in item["different"]}
    assert "origin_offset_mm" not in item


def test_a_placement_file_from_a_third_origin_is_the_fault_under_its_own_name(tmp_path):
    item = _renamed(tmp_path, **{"cpl_jlcpcb.csv": shift._cpl((5_000_000, 0))})
    assert item["state"] == "findings" and "do not share one origin" in item["reasons"][0] and "sites.csv" in item["reasons"][0]


@pytest.mark.parametrize(("given", "why"), [
    ({"cpl_jlcpcb.csv": "gone.csv"}, "no such file"), ({"cpl_jlcpcb.csv": "notes.txt"}, "not read as an order file"),
    ({"cpl_jlcpcb.csv": "led-F_Cu.gtl"}, "another fresh file"), ({"placement file": "sites.csv"}, "no fresh placement file"),
])
def test_a_name_that_cannot_be_used_is_said_and_the_item_is_not_clear(tmp_path, given, why):
    shift._set(tmp_path / "old")
    (tmp_path / "old" / "notes.txt").write_text("x", encoding="utf-8")
    item = poc.compare_order_files(poc.collect(tmp_path / "old"), shift._set(tmp_path / "new", shift.OLD), names=given)
    assert item["state"] == "incomplete" and why in item["reasons"][0] and next(iter(given.values())) in item["reasons"][0]


def test_a_named_file_that_could_not_be_read_is_not_said_to_be_missing(tmp_path, monkeypatch):
    shift._set(tmp_path / "old")
    fresh = shift._set(tmp_path / "new", shift.OLD)
    (tmp_path / "old" / "sites.csv").write_text("x" * 5000, encoding="utf-8")
    monkeypatch.setattr(poc, "_MAX_FILE", 4000)
    item = poc.compare_order_files(poc.collect(tmp_path / "old"), fresh, names={"cpl_jlcpcb.csv": "sites.csv"})
    assert item["state"] == "incomplete" and not any("no such file" in r for r in item["reasons"])
    assert any("sites.csv for cpl_jlcpcb.csv" in r and "not everything" in r for r in item["reasons"])


def test_a_file_with_the_usual_name_beside_the_named_one_is_still_compared(tmp_path):
    shift._set(tmp_path / "old")
    (tmp_path / "old" / "sites.csv").write_text(shift._cpl(), encoding="utf-8", newline="")
    (tmp_path / "old" / "cpl_jlcpcb.csv").write_text(shift._cpl(rotation=90.0), encoding="utf-8", newline="")
    item = poc.compare_order_files(poc.collect(tmp_path / "old"), shift._set(tmp_path / "new", shift.OLD), names={"cpl_jlcpcb.csv": "sites.csv"})
    assert item["state"] == "findings" and [d["file"] for d in item["different"]] == ["cpl_jlcpcb.csv"]


@pytest.mark.parametrize(("names", "why"), [
    ({"gerbers": "a.zip"}, "bom or placement"), ({"bom": " "}, "bom or placement"), ({"bom": "sub/a.csv"}, "without a folder"),
    ({"bom": "a.csv", "placement": "a.csv"}, "one file for both"), (["a.csv"], "bom or placement"),
])
def test_names_of_another_form_are_refused(tmp_path, names, why):
    assert why in order._refused(tmp_path, order._project(tmp_path), tmp_path / "o", order_files_dir=str(tmp_path), order_file_names=names)


def test_names_without_a_folder_are_refused(tmp_path):
    assert "needs order_files_dir" in order._refused(tmp_path, order._project(tmp_path), tmp_path / "o", order_file_names={"bom": "a.csv"})


# --------------------------------------------------------------------------- subtracted soldermask, and all of it at once


def _silk(at=shift.OLD, extra="") -> str:
    return "%TF.FileFunction,Legend,Top*%\n" + shift._gerber(at, extra=extra)


@pytest.mark.parametrize(("subtracted", "advice"), [(False, "subtract_soldermask=true"), (True, "subtract_soldermask=false")])
def test_a_silkscreen_difference_stays_one_whatever_the_option_says(tmp_path, subtracted, advice):
    old = shift._set(tmp_path / "old", **{"led-F_Silkscreen.gto": _silk(extra="X0Y0D03*\n")})
    fresh = shift._set(tmp_path / "new", shift.OLD, **{"led-F_Silkscreen.gto": _silk()})
    item = poc.compare_order_files(old, fresh, subtracted=subtracted)
    assert item["state"] == "findings" and [d["file"] for d in item["different"]] == ["led-F_Silkscreen.gto"]
    assert item["subtract_soldermask"] is subtracted and any(advice in r and "not checked here" in r for r in item["reasons"])
    keyed = shift._set(tmp_path / "old3", **{"led-F_Silkscreen.gto": _silk(extra="X0Y0D03*\n"), "led-F_Cu.gtl": shift._gerber().replace("Original", "PX1PY1")})
    assert any("only silkscreen" in r for r in poc.compare_order_files(keyed, fresh)["reasons"])  # the origin's name is no content
    old = shift._set(tmp_path / "old2", **{"led-F_Silkscreen.gto": _silk(extra="X0Y0D03*\n"), "led-F_Cu.gtl": shift._gerber(move=1)})
    assert not any("only silkscreen" in r for r in poc.compare_order_files(old, fresh)["reasons"])


def _origin_at(pcb: Path, x: float, y: float) -> None:
    root = write_layer.load(pcb)
    setup = root.find("setup")
    setup.remove(setup.find("aux_axis_origin"))
    setup.append(SExp.list("aux_axis_origin", x, y))
    write_layer.save(root, pcb)


def test_real_files_with_another_origin_other_names_and_subtracted_soldermask(tmp_path, monkeypatch):
    pcb = fab._project(tmp_path)  # origin at (100, 120)
    old = mf.export_manufacturing_package(pcb, tmp_path / "old", subtract_soldermask=True)
    assert old["status"] == "ok" and old["subtract_soldermask"] is True, old
    Path(old["bom"]).rename(tmp_path / "old" / "parts.csv")
    Path(old["placement"]).rename(tmp_path / "old" / "sites.csv")
    _origin_at(pcb, 210.0, 180.0)
    monkeypatch.setattr(poc.gate, "verify_board", lambda *_a, **_k: {"verdict": "INCOMPLETE"})
    call = {"order_files_dir": str(tmp_path / "old"), "order_file_names": {"bom": "parts.csv", "placement": "sites.csv"}}

    item = order._run(pcb, tmp_path / "with", subtract_soldermask=True, **call)["items"]["order_files_match"]
    assert item["state"] == "no_findings" and item["origin_offset_mm"] == {"x": -110.0, "y": 60.0}, item
    assert item["subtract_soldermask"] is True and item["order_file_names"] == NAMES
    assert any("exported with subtract_soldermask" in r for r in item["reasons"])

    result = order._run(pcb, tmp_path / "without", **call)["items"]
    item = result["order_files_match"]
    assert result["order_files"]["export"]["subtract_soldermask"] is False and item["subtract_soldermask"] is False
    assert item["state"] == "findings" and "origin_offset_mm" not in item
    assert any("subtract_soldermask=true" in r for r in item["reasons"])
    silk = {}
    for name in ("old", "without"):
        with zipfile.ZipFile(tmp_path / name / "gerbers" / "gerbers.zip") as archive:
            silk[name] = archive.read(next(n for n in archive.namelist() if n.endswith("F_Silkscreen.gto"))).count(b"\n")
    assert silk["old"] != silk["without"]


# --------------------------------------------------------------------------- a position offset per part

# KiCad's PinHeader_2x03_P2.54mm_Vertical at (100, 100), as pcbnew 10.0.9 saves it on the top at 33 degrees and flipped to the bottom.
# Pad 3 lies at (0, 2.54) in the library; the expected page positions are those pcbnew gives for the pads.
TOP = ('(footprint "Lib:Header" (layer "F.Cu") (at 100 100 33) (property "Reference" "J1") (attr through_hole)'
       ' (pad "1" thru_hole circle (at 0 0 33) (size 1.7 1.7) (drill 1) (layers "*.Cu"))'
       ' (pad "3" thru_hole circle (at 0 2.54 33) (size 1.7 1.7) (drill 1) (layers "*.Cu")))')
BOTTOM = TOP.replace("F.Cu", "B.Cu").replace("0 2.54 33", "0 -2.54 33").replace("J1", "J2")
SMD = '(footprint "Lib:R_0603" (layer "F.Cu") (at 50 40 90) (property "Reference" "R1") (attr smd))'
PAGE = {"J1": (101.383383, 102.130223), "J2": (98.616617, 97.869777)}  # of pad 3


def _placed(table, parts=None, order=(TOP, BOTTOM, SMD)):
    layers = '(layers (0 "F.Cu" signal) (2 "B.Cu" signal))'
    rows, _ = fab_assembly.placements(parse_string(f'(kicad_pcb (version 20241229) {layers} {" ".join(order)})'), set())
    rows, report, errors = fab_assembly.offset_positions(rows, table, parts or {})
    return {p.reference: (p.x, -p.y) for p in rows}, report, errors


def test_an_offset_lands_on_the_same_point_of_the_part_on_either_side_and_at_any_angle():
    at, report, errors = _placed({"Header": [0, 2.54]})
    assert not errors and at["J1"] == pytest.approx(PAGE["J1"], abs=1e-5) and at["J2"] == pytest.approx(PAGE["J2"], abs=1e-5)
    assert at["R1"] == (50, 40) and [m["reference"] for m in report["by_offset"]] == ["J1", "J2"]
    row = report["by_offset"][1]
    assert (row["side"], row["key"], row["matched_by"], row["offset_mm"]) == ("bottom", "Header", "footprint", [0, 2.54])
    assert row["kicad_mm"] == [100, -100] and row["written_mm"] == [98.6166, -97.8698] and report["at_pad_centre"] == []


def test_the_offset_replaces_the_pad_centre_and_parts_left_there_are_listed():
    before, report, _ = _placed(None)
    assert report["at_pad_centre"] == [{"reference": r, "offset_mm": [0.0, 1.27]} for r in ("J1", "J2")] and report["by_offset"] == []
    assert _placed({"Header": [0, 1.27]})[0] == {r: pytest.approx(xy) for r, xy in before.items()}
    at, report, _ = _placed({"Header": [0, 0]})
    assert at["J1"] == (100, 100) and len(report["by_offset"]) == 2


def test_keys_are_matched_as_for_the_rotations():
    parts = {"J1": ("C1", "M1"), "J2": ("", "M2")}
    _, report, errors = _placed({"C1": [1, 0], "M1": [2, 0], "M2": [3, 0], "Head*": [4, 0], "NOPE": [5, 0]}, parts)
    assert not errors and [(m["reference"], m["matched_by"], m["offset_mm"][0]) for m in report["by_offset"]] == [("J1", "lcsc", 1), ("J2", "mpn", 3)]
    assert report["unused_keys"] == ["Head*", "M1", "NOPE"]
    assert "ambiguous for J1" in _placed({"Head*": [1, 0], "*eader": [0, 1]})[2][0]
    assert not _placed({"Head*": [1, 0], "*eader": [1.0, 0.0]})[2]


@pytest.mark.parametrize("offsets", [{"R_*": [1]}, {"R_*": [1, float("nan")]}, {"R_*": [True, 0]}, {"R_*": 1.0}, {" ": [0, 0]}, {"R_*": [10**400, 0]}])
def test_an_unusable_offset_is_refused_before_anything_is_written(tmp_path, offsets):
    result = mf.export_manufacturing_package(fab.GOLDEN / "golden_attiny1616_board.kicad_pcb", tmp_path / "out", position_offsets=offsets)
    assert result["status"] == "refused" and "position_offsets" in result["reason"] and not (tmp_path / "out").exists()


def _cpl(pcb: Path, folder: Path, table, offsets, bom: bool = True) -> mf._Cpl:
    folder.mkdir(exist_ok=True)
    return mf._cpl_from_board(pcb, folder / "cpl.csv", "jlcpcb", mf._Bom(path=folder / "bom.csv" if bom else None), table, offsets)


def test_the_placement_file_takes_the_offset_by_kicads_angle_not_the_corrected_one(tmp_path):
    pcb = fab._project(tmp_path)  # J1 at 90 degrees: its y axis points to page +x
    plain, moved = _cpl(pcb, tmp_path / "a", None, None), _cpl(pcb, tmp_path / "b", {"PinHeader_1x02*": 90}, {"PinHeader_1x02*": [0, 2.54]})
    assert moved.report["rotation"]["corrected"][0]["written_deg"] == 180
    rows = [{r["Designator"]: r for r in csv.DictReader(io.StringIO(c.path.read_text(encoding="utf-8")))} for c in (plain, moved)]
    assert fab._mm(rows[1]["J1"]["Mid X"]) - fab._mm(rows[0]["J1"]["Mid X"]) == pytest.approx(1.27)  # pad 2 instead of the centre
    assert rows[1]["J1"]["Mid Y"] == rows[0]["J1"]["Mid Y"] and {r: v for r, v in rows[0].items() if r != "J1"} == {r: v for r, v in rows[1].items() if r != "J1"}


def test_an_ambiguous_offset_or_one_without_a_bom_writes_no_placement_file(tmp_path):
    pcb = fab._project(tmp_path)
    for offsets, bom, why in (({"R_*": [1, 0], "R_0402*": [2, 0]}, True, "ambiguous for R1"), ({"R_*": [1, 0]}, False, "position_offsets needs the BOM")):
        cpl = _cpl(pcb, tmp_path / "a", None, offsets, bom)
        assert cpl.path is None and why in cpl.errors[0] and not (tmp_path / "a" / "cpl.csv").exists()


def test_an_offset_without_a_part_is_a_warning_of_the_pre_order_check(tmp_path):
    item = poc._order_files({"status": "ok", "position": {"unused_keys": ["NOPE"]}}, {"files": {}, "problems": []})
    assert any("position_offsets without a part: NOPE" in r for r in item["reasons"])


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"position_offsets": {"R_*": [1, True]}}, {"position_offsets": {"R_*": [1, 2, 3]}}, {"subtract_soldermask": "yes"}])
async def test_a_wrong_type_is_refused_through_the_mcp_surface(tmp_path, arguments):
    server = MCPServer("test")
    mf.build(server)
    async with Client(server, mode="auto") as client:
        result = await client.call_tool("export_manufacturing_package", {
            "pcb_path": str(fab.GOLDEN / "golden_attiny1616_board.kicad_pcb"), "output_dir": str(tmp_path / "out"), **arguments})
    assert result.is_error and not (tmp_path / "out").exists()
