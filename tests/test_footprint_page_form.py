"""A library footprint with a keepout, a point or a dimension put on a board (GitHub issue 939).

The judge is KiCad: ``tests/_pcbnew_add.py`` adds the same library part with ``pcbnew`` at the same place and angle, and
the raw coordinates are compared with that file."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.schema.pcb import PCB
from mcp.server.mcpserver import MCPServer

from boardproof import board_outline, footprint_flip, footprint_page_form, kicad_cli, own_warnings, placement_anchor, pre_order_check, raw_geometry, schematic_import, verify_board, write_layer
from tests import _kicad_oracle
from tests._fixture_copy import copy_fixture
from tests._self_check_helpers import corrupt_pcb_saves, in_revision_tmp
from tests.test_placement_toolset import _build_and_get_fns

SCRIPT = Path(__file__).with_name("_pcbnew_add.py")
SHT4X = ("Sensor_Humidity", "Sensirion_DFN-4_1.5x1.5mm_P0.8mm_SHT4x_NoCentralPad")
MODULE = ("RF_Module", "Raytac_MDBT42Q")  # keepout zones, text boxes
POINTS = ("Button_Switch_SMD", "SW_DIP_SPSTx01_Slide_6.7x4.1mm_W6.73mm_P2.54mm_LowProfile_JPin")
PARTS = [SHT4X, MODULE, POINTS]
AT = (165.0, 105.0)


def _stock(part: tuple[str, str]) -> Path:
    base = kicad_cli.stock_dir("footprints")
    file = None if base is None else base / f"{part[0]}.pretty" / f"{part[1]}.kicad_mod"
    if file is None or not file.is_file():
        pytest.skip(f"KiCad's footprint {part[0]}:{part[1]} is not installed")
    return file


@pytest.fixture(scope="module")
def kicad(tmp_path_factory):
    python = _kicad_oracle.kicad_python()

    def run(part: tuple[str, str], angle: float, back: bool) -> Any:
        scratch = tmp_path_factory.mktemp("kicad")
        out, jobs = scratch / "kicad.kicad_pcb", scratch / "jobs.json"
        jobs.write_text(json.dumps([{"library": str(_stock(part).parent), "name": part[1], "reference": "U1",
                                     "at": [int(AT[0] * 1e6), int(AT[1] * 1e6)], "angle": angle, "back": back}]), encoding="utf-8")
        _kicad_oracle._run_pcbnew_script(python, SCRIPT, [out, jobs], scratch)
        return write_layer.load(out)

    return run


def _added(tmp_path: Path, part: tuple[str, str], angle: float) -> tuple[Any, Path]:
    """The board root with ``part`` added by kicad_tools and brought into the board's form, saved and read again."""
    path = tmp_path / "ours.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=250, height=200, center=False), path)
    board = write_layer.load_pcb(path)
    board.add_footprint_from_file(_stock(part), "U1", AT[0], AT[1], rotation=angle)
    footprint_page_form.to_page(board.get_footprint("U1")._sexp_node)
    write_layer.save_pcb(board, path)
    return write_layer.load(path), path


def _footprint(root: Any) -> Any:
    return next(c for c in root.children if not c.is_atom and c.name == "footprint")


def _numbers(node: Any) -> list[float]:
    return [float(c.value) for c in node.children if c.is_atom and isinstance(c.value, (int, float))]


def _page(footprint: Any) -> list[tuple[str, tuple[float, ...]]]:
    """Every coordinate KiCad stores on the page, and every text angle, sorted."""
    out: list[tuple[str, tuple[float, ...]]] = []
    for child in (c for c in footprint.children if not c.is_atom):
        if child.name == "zone":
            for polygon in (c for c in child.children if not c.is_atom and c.name == "polygon"):
                pts = next(c for c in polygon.children if not c.is_atom and c.name == "pts")
                out += [("zone", tuple(_numbers(p))) for p in pts.children if not p.is_atom]
        elif child.name == "point":
            out.append(("point", tuple(_numbers(child.find("at")))))
        elif child.name in ("property", "fp_text") and child.find("at") is not None:
            values = _numbers(child.find("at"))
            out.append(("text angle", (values[2] % 360 if len(values) > 2 else 0.0,)))
    return sorted(out)


def _differences(ours: Any, theirs: Any) -> list[Any]:
    a, b = _page(ours), _page(theirs)
    # KiCad adds fields of its own to a footprint that lacks them
    angles = {v for k, v in a if k == "text angle"}
    a = [i for i in a if i[0] != "text angle"]
    extra = {v for k, v in b if k == "text angle"} - angles
    b = [i for i in b if i[0] != "text angle"]
    if len(a) != len(b):
        return [("count", len(a), len(b))]
    wrong = [(x, y) for x, y in zip(a, b, strict=True)
             if x[0] != y[0] or len(x[1]) != len(y[1]) or any(abs(p - q) > 1e-5 for p, q in zip(x[1], y[1], strict=True))]
    return wrong + ([("text angles only KiCad has", extra)] if extra else [])


@pytest.mark.parametrize("part, angle", [(SHT4X, 37.0), (MODULE, 90.0), (POINTS, 180.0)], ids=["sensor", "rf module", "points"])
def test_the_added_part_is_stored_as_kicad_stores_it(tmp_path, kicad, part, angle):
    ours, _ = _added(tmp_path, part, angle)
    assert _differences(_footprint(ours), _footprint(kicad(part, angle, False))) == []


def _boxes(root: Any) -> list[str]:
    return sorted(write_layer.serialise(c, compact=True).split("(uuid")[0]
                  for c in _footprint(root).children if not c.is_atom and c.name == "fp_text_box")


def test_kicad_reads_the_added_text_boxes_as_its_own(tmp_path, kicad):
    """KiCad writes a box turned by another angle than a quarter as (pts ...): compared after it saved ours."""
    _, path = _added(tmp_path, MODULE, 37.0)
    python = _kicad_oracle.kicad_python()
    jobs, resaved, unused = tmp_path / "jobs.json", tmp_path / "resaved.kicad_pcb", tmp_path / "flipped.kicad_pcb"
    jobs.write_text("{}", encoding="utf-8")
    _kicad_oracle._run_pcbnew_script(python, SCRIPT.with_name("_pcbnew_flip.py"), [path, resaved, unused, jobs], tmp_path)
    boxes = _boxes(write_layer.load(resaved))
    assert boxes and boxes == _boxes(kicad(MODULE, 37.0, False))


# the RF module's text boxes make the flip refuse it (footprint_flip), so it has no back side here
@pytest.mark.parametrize("part, angle", [(SHT4X, 37.0), (POINTS, 270.0)], ids=["sensor", "points"])
def test_the_added_part_flipped_to_the_back_is_where_kicad_puts_it(tmp_path, kicad, part, angle):
    ours, _ = _added(tmp_path, part, 0.0)
    flipped = footprint_flip.flipped_copy(_footprint(ours), footprint_flip.Layers.of(ours), AT, angle)
    theirs = _footprint(kicad(part, angle, True))
    assert [d for d in _differences(flipped, theirs) if d[0] != "text angles only KiCad has"] == []


def test_the_check_names_a_keepout_left_in_library_coordinates(tmp_path):
    path = tmp_path / "bad.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=250, height=200, center=False), path)
    board = write_layer.load_pcb(path)
    board.add_footprint_from_file(_stock(SHT4X), "U1", *AT)
    node = board.get_footprint("U1")._sexp_node
    assert "does not lie where" in footprint_page_form.zone_problem(node, write_layer.load(_stock(SHT4X)))


def test_the_check_names_a_missing_keepout(tmp_path):
    root, _ = _added(tmp_path, SHT4X, 0.0)
    node = _footprint(root)
    node.children[:] = [c for c in node.children if c.is_atom or c.name != "zone"]
    assert "has 0 zone(s)" in footprint_page_form.zone_problem(node, write_layer.load(_stock(SHT4X)))


@pytest.mark.parametrize("token", ["dimension", "image"])
def test_an_item_with_no_proven_board_form_is_named_and_nothing_changes(tmp_path, token):
    footprint = write_layer.load(_stock(SHT4X))
    footprint.append(write_layer.SExp.list(token))
    footprint.append(write_layer.SExp.list("at", write_layer.number(1), write_layer.number(2)))
    footprint.append(write_layer.SExp.list("layer", write_layer.string("F.Cu")))
    assert footprint_page_form.unproven(footprint) == [f"({token} ...)"]
    before = write_layer.serialise(footprint, compact=True)
    with pytest.raises(footprint_page_form.Unproven, match=token):
        footprint_page_form.to_page(footprint)
    assert write_layer.serialise(footprint, compact=True) == before


# --- the three paths that add a library footprint ---------------------------------------------------------------------

RUNG1 = Path(__file__).resolve().parents[1] / "evals" / "rung1" / "project"
NAME = "rung1_usbc_attiny1616"


def _project(tmp_path: Path, lib_id: str) -> Path:
    """A copy of rung 1 whose C1 has the footprint ``lib_id``."""
    dest = tmp_path / "proj"
    copy_fixture(RUNG1, dest)
    sch = dest / f"{NAME}.kicad_sch"
    root = write_layer.load(sch)
    symbol = next(s for s in root.children if s.name == "symbol" and any(
        p.name == "property" and [str(v) for v in p.values[:2]] == ["Reference", "C1"] for p in s.children))
    prop = next(p for p in symbol.children if p.name == "property" and str(p.values[0]) == "Footprint")
    write_layer.set_string(prop, 1, lib_id)
    write_layer.save(root, sch)
    return dest / f"{NAME}.kicad_pcb"


def _local_part(pcb: Path, dimension: bool) -> None:
    """A project library ``Local`` with the sensor, plus with ``dimension`` a dimension out of one of KiCad's footprints."""
    pretty = pcb.parent / "Local.pretty"
    pretty.mkdir()
    footprint = write_layer.load(_stock(SHT4X))
    if dimension:
        scale = write_layer.load(_stock(("Symbol", "Smolhaj_Scale_0.1")))
        footprint.append(next(c for c in scale.children if not c.is_atom and c.name == "dimension"))
    write_layer.save(footprint, pretty / "Part.kicad_mod")
    table = pcb.parent / "fp-lib-table"  # a library table is no KiCad design file: its bytes
    row = '(lib (name "Local") (type "KiCad") (uri "${KIPRJMOD}/Local.pretty") (options "") (descr ""))'
    write_layer.save_bytes((table.read_text(encoding="utf-8").rstrip().removesuffix(")") + f"  {row}\n)\n").encode(), table, verify=lambda written: None)


def _named(root: Any, ref: str) -> Any:
    return next(c for c in root.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == ref)


def _tools() -> dict:
    return _build_and_get_fns(MCPServer("test"))


def _imported(tmp_path: Path, lib_id: str) -> Path:
    pcb = _project(tmp_path, lib_id)
    proposal = schematic_import.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    done = schematic_import.confirm_schematic_import(pcb, proposal["revision_token"])
    assert done["status"] == "imported", done
    return tmp_path / "out" / pcb.name


def test_the_imported_keepout_is_where_kicad_writes_it_and_stays_with_the_part_when_placed(tmp_path, kicad):
    out = _imported(tmp_path, ":".join(SHT4X))
    part = _named(write_layer.load(out), "C1")
    assert footprint_page_form.zone_problem(part, write_layer.load(_stock(SHT4X))) is None
    ox, oy = placement_anchor.outline_rect(write_layer.load(out))[0].origin
    x, y = ox + 10.0, oy + 10.0  # a place on the board
    moved = _tools()["place_footprints"](str(out), [{"reference": "C1", "x": 10, "y": 10, "rotation": 37}])
    assert not moved.get("errors") and moved.get("moved_count") == 1, moved
    theirs = _footprint(kicad(SHT4X, 37.0, False))
    shift = (x - AT[0], y - AT[1])
    placed = _named(write_layer.load(out), "C1")
    ours_zone = sorted((p[0] - shift[0], p[1] - shift[1]) for k, p in _page(placed) if k == "zone")
    theirs_zone = sorted(p for k, p in _page(theirs) if k == "zone")
    assert len(ours_zone) == len(theirs_zone) > 0
    assert all(math.dist(a, b) < 2e-6 for a, b in zip(ours_zone, theirs_zone, strict=True))


def test_the_import_refuses_a_part_with_a_dimension_by_name_and_writes_nothing(tmp_path):
    pcb = _project(tmp_path, "Local:Part")
    _local_part(pcb, True)
    before = pcb.read_bytes()
    result = schematic_import.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and "C1 (Local:Part): (dimension ...)" in result["reason"], result
    assert not result.get("revision_token") and pcb.read_bytes() == before


def test_the_import_self_check_fires_on_a_keepout_written_elsewhere(tmp_path, monkeypatch):
    pcb = _project(tmp_path, ":".join(SHT4X))
    proposal = schematic_import.propose_schematic_import(pcb, output_dir=tmp_path / "out")

    def shift(root: Any) -> None:
        zone = next(c for f in root.children if f.name == "footprint" for c in f.children if c.name == "zone")
        xy = next(iter(zone.find("polygon").find("pts").children))
        xy.set_value(0, float(xy.values[0]) + 1.0)

    spy = corrupt_pcb_saves(monkeypatch, shift, when=lambda p: ".tmp-" in str(p))
    result = schematic_import.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] != "ok" and "does not lie where" in result["reason"], result
    assert spy and not (tmp_path / "out").exists()


def test_place_footprints_adds_the_keepout_at_the_part(tmp_path):
    pcb = _project(tmp_path, ":".join(SHT4X))
    result = _tools()["place_footprints"](str(pcb), [{"reference": "U9", "library_id": str(_stock(SHT4X)), "x": 10, "y": 10,
                                                      "rotation": 37}])
    assert result["placed_count"] == 1 and not result["errors"], result
    assert footprint_page_form.zone_problem(_named(write_layer.load(pcb), "U9"), write_layer.load(_stock(SHT4X))) is None


def test_place_footprints_refuses_a_part_with_a_dimension_by_name(tmp_path):
    pcb = _project(tmp_path, ":".join(SHT4X))
    _local_part(pcb, True)
    before = pcb.read_bytes()
    result = _tools()["place_footprints"](str(pcb), [{"reference": "U9", "x": 10, "y": 10,
                                                      "library_id": str(pcb.parent / "Local.pretty" / "Part.kicad_mod")}])
    assert result["errors"][0]["code"] == "footprint_unsupported" and "(dimension ...)" in result["errors"][0]["reason"], result
    assert pcb.read_bytes() == before


def test_place_footprints_self_check_fires_on_a_keepout_written_elsewhere(tmp_path, monkeypatch):
    pcb = _project(tmp_path, ":".join(SHT4X))
    before = pcb.read_bytes()
    monkeypatch.setattr(footprint_page_form, "to_page", lambda node: None)  # the keepout stays in library coordinates
    result = _tools()["place_footprints"](str(pcb), [{"reference": "U9", "library_id": str(_stock(SHT4X)), "x": 10, "y": 10}])
    assert result["status"] != "ok" and "keepout" not in str(result.get("placed")) and "does not lie where" in str(result), result
    assert pcb.read_bytes() == before


def _hole(pcb: Path, footprint: str) -> dict:
    return board_outline.propose_board_outline(
        pcb, {"x": 100, "y": 100, "width": 60, "height": 40}, output_dir=pcb.parent.parent / "outline",
        mounting_holes=[{"reference": "H1", "x": 120, "y": 120, "keepout_radius_mm": 4, "footprint": footprint}])


def test_a_mounting_hole_with_a_keepout_gets_it_at_the_hole(tmp_path):
    pcb = _project(tmp_path, ":".join(SHT4X))
    _local_part(pcb, False)
    proposal = _hole(pcb, "Local:Part")
    assert proposal["status"] == "proposed", proposal
    done = board_outline.confirm_board_outline(pcb, proposal["revision_token"])
    assert done["status"] == "built", done
    part = _named(write_layer.load(tmp_path / "outline" / pcb.name), "H1")
    assert part.values[0] == "Local:Part"  # with the nickname, or no later check can read its library footprint
    assert footprint_page_form.zone_problem(part, write_layer.load(_stock(SHT4X))) is None


def test_a_mounting_hole_footprint_with_a_dimension_is_refused_by_name(tmp_path):
    pcb = _project(tmp_path, ":".join(SHT4X))
    _local_part(pcb, True)
    proposal = _hole(pcb, "Local:Part")
    assert proposal["status"] != "proposed" and "(dimension ...)" in str(proposal), proposal


# --- boards that exist already: verify_board and the pre-order check ----------------------------------------------------


def _left_in_library_coordinates(tmp_path: Path, lib_id: str, monkeypatch: Any) -> Path:
    """The board an import wrote before issue 939: the part's zone still holds the library's points."""
    pcb = _project(tmp_path, ":".join(SHT4X))
    with monkeypatch.context() as patch:
        patch.setattr(footprint_page_form, "to_page", lambda node: None)
        patch.setattr(footprint_page_form, "zone_problem", lambda *a: None)
        path = _stock(SHT4X) if lib_id is None else lib_id
        result = _tools()["place_footprints"](str(pcb), [{"reference": "U9", "library_id": str(path), "x": 10, "y": 10}])
    assert result["placed_count"] == 1, result
    root = write_layer.load(pcb)
    write_layer.set_string(_named(root, "U9"), 0, ":".join(SHT4X))
    write_layer.save(root, pcb)
    return pcb


def _row(section: dict) -> dict:
    return next(r for r in section["kinds"] if r["kind"] == own_warnings.MISPLACED_ZONE)


def test_the_warning_names_a_part_whose_keepout_lies_elsewhere(tmp_path, monkeypatch):
    pcb = _left_in_library_coordinates(tmp_path, None, monkeypatch)
    row = _row(own_warnings.read(pcb))
    assert row["status"] == "read" and row["count"] == 1 and row["places"][0]["reference"] == "U9", row
    assert "does not lie where" in row["places"][0]["where"]
    result = verify_board.verify_board(pcb, parity="required")
    assert _row(result["boardproof_warnings"])["count"] == 1
    assert not any("U9" in str(r) or "keepout" in str(r) for r in result["incomplete_reasons"])
    item = pre_order_check._board_gate(result, detail=False)
    assert any("U9" in r for r in item["reasons"]), item["reasons"]


def test_a_part_whose_library_cannot_be_read_is_not_checked_by_name(tmp_path, monkeypatch):
    pcb = _left_in_library_coordinates(tmp_path, None, monkeypatch)
    root = write_layer.load(pcb)
    write_layer.set_string(_named(root, "U9"), 0, "Nowhere:Part")
    write_layer.save(root, pcb)
    row = _row(own_warnings.read(pcb))
    assert row["status"] == "partly_read" and "count" not in row, row
    assert row["unproven"][0]["reference"] == "U9" and "not checked" in row["unproven"][0]["reason"], row
    assert row["reason"] == "the parts in unproven were not checked"
    reasons = [r for _, r in pre_order_check._zone_parts({own_warnings.KEY: {"kinds": [row]}})]
    assert any("not checked" in r and "U9" in r for r in reasons), reasons


def test_the_pre_order_check_says_when_the_zones_were_not_read():
    row = {"kind": own_warnings.MISPLACED_ZONE, "status": "not_read", "reason": "boom"}
    [(state, reason)] = pre_order_check._zone_parts({own_warnings.KEY: {"kinds": [row]}})
    assert state == "warnings" and "not checked (boom)" in reason


# --- what the review asked for ------------------------------------------------------------------------------------------


def _node(name: str, *children: Any) -> Any:
    return write_layer.SExp.list(name, *children)


def _at(name: str, x: float, y: float) -> Any:
    return _node(name, write_layer.number(x), write_layer.number(y))


def _odd_part(folder: Path) -> Path:
    """The sensor with a zone that is symmetric about no axis: two corners, an arc and a stored fill."""
    footprint = write_layer.load(_stock(SHT4X))
    zone = next(c for c in footprint.children if not c.is_atom and c.name == "zone")
    zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "polygon"]
    def points() -> Any:
        return _node("pts", _at("xy", 1, 2), _at("xy", 5, 2), _node("arc", _at("start", 5, 8), _at("mid", 3, 9), _at("end", 1, 8)))
    zone.append(_node("polygon", points()))
    zone.append(_node("filled_polygon", _node("layer", write_layer.string("F.Cu")), points()))
    folder.mkdir(exist_ok=True)
    write_layer.save(footprint, folder / "Odd.kicad_mod")
    return folder / "Odd.kicad_mod"


def _zone_numbers(footprint: Any, name: str) -> list[tuple[float, float]]:
    zone = next(c for c in footprint.children if not c.is_atom and c.name == "zone")
    pts = next(c for c in zone.children if not c.is_atom and c.name == name).find("pts")
    nodes = [n for p in pts.children for n in (p.children if p.name == "arc" else [p])]
    return [tuple(_numbers(n)) for n in nodes]


def test_every_point_of_an_outline_and_a_fill_is_moved_arcs_included():
    with tempfile.TemporaryDirectory() as tmp:
        footprint = write_layer.load(_odd_part(Path(tmp) / "Odd.pretty"))
    footprint.append(_node("at", write_layer.number(165), write_layer.number(105), write_layer.number(90)))
    footprint_page_form.to_page(footprint)
    # a quarter turn of KiCad takes (x, y) to (y, -x)
    wanted = [(167, 104), (167, 100), (173, 100), (174, 102), (173, 104)]
    assert _zone_numbers(footprint, "polygon") == wanted and _zone_numbers(footprint, "filled_polygon") == wanted


def test_the_check_mirrors_the_library_for_a_part_on_the_back(tmp_path):
    part = _odd_part(tmp_path / "Odd.pretty")
    out, jobs = tmp_path / "kicad.kicad_pcb", tmp_path / "jobs.json"
    jobs.write_text(json.dumps([{"library": str(part.parent), "name": "Odd", "reference": "U1",
                                 "at": [165000000, 105000000], "angle": 37, "back": True}]), encoding="utf-8")
    _kicad_oracle._run_pcbnew_script(_kicad_oracle.kicad_python(), SCRIPT, [out, jobs], tmp_path)
    assert footprint_page_form.zone_problem(_footprint(write_layer.load(out)), write_layer.load(part)) is None


def test_a_new_parts_zone_counts_for_its_staging_box_and_a_placed_parts_does_not(tmp_path):
    footprint = write_layer.load(_odd_part(tmp_path / "Odd.pretty"))
    assert schematic_import._extent(footprint)[2:] == (5, 9)
    # a placed part may hold a keepout left in library coordinates, which would reach across the whole board
    assert schematic_import._extent(footprint, (165.0, 105.0), placed=True)[2] > 100
    assert schematic_import._extent(footprint, (165.0, 105.0), placed=True)[0] > 100


@pytest.mark.parametrize("where, wanted", [("fp_text_box", "(angle ...) in (fp_text_box ...)"), ("zone", "(surprise ...) in a zone")])
def test_an_unknown_token_inside_an_item_is_named(where, wanted):
    footprint = write_layer.load(_stock(MODULE))
    item = next(c for c in footprint.children if not c.is_atom and c.name == where)
    item.append(_node(wanted[1:].split()[0], write_layer.number(1)))
    assert footprint_page_form.unproven(footprint) == [wanted]


def test_a_refused_part_is_left_out_and_the_others_are_added(tmp_path):
    pcb = _project(tmp_path, ":".join(SHT4X))
    _local_part(pcb, True)
    result = _tools()["place_footprints"](str(pcb), [
        {"reference": "U8", "x": 10, "y": 10, "library_id": str(_stock(SHT4X))},
        {"reference": "U9", "x": 20, "y": 10, "library_id": str(pcb.parent / "Local.pretty" / "Part.kicad_mod")}])
    assert result["placed_count"] == 1, result
    refs = {raw_geometry.reference_of(c) for c in write_layer.load(pcb).children if not c.is_atom and c.name == "footprint"}
    assert "U8" in refs and "U9" not in refs


def test_the_mounting_hole_self_check_fires_on_a_keepout_written_elsewhere(tmp_path, monkeypatch):
    pcb = _project(tmp_path, ":".join(SHT4X))
    _local_part(pcb, False)
    proposal = _hole(pcb, "Local:Part")

    def shift(root: Any) -> None:
        zone = next(c for f in root.children if f.name == "footprint" for c in f.children if c.name == "zone")
        xy = next(iter(zone.find("polygon").find("pts").children))
        xy.set_value(0, float(xy.values[0]) + 1.0)

    spy = corrupt_pcb_saves(monkeypatch, shift, when=in_revision_tmp(tmp_path / "outline"))
    result = board_outline.confirm_board_outline(pcb, proposal["revision_token"])
    assert result["status"] != "built" and "does not lie where" in result["reason"], result
    assert spy and not (tmp_path / "outline").exists()


def test_the_warning_names_a_part_that_lost_its_keepout(tmp_path):
    root, path = _added(tmp_path, SHT4X, 0.0)
    node = _footprint(root)
    node.children[:] = [c for c in node.children if c.is_atom or c.name != "zone"]
    write_layer.set_string(node, 0, ":".join(SHT4X))
    write_layer.save(root, path)
    row = _row(own_warnings.read(path))
    assert row["count"] == 1 and "has 0 zone(s)" in row["places"][0]["reason"], row


@pytest.mark.parametrize("verdict", ["PASS", "INCOMPLETE"])
def test_the_pre_order_check_names_the_part_whatever_the_verdict(verdict):
    row = {"kind": own_warnings.MISPLACED_ZONE, "status": "read", "places": [{"where": "U9 (Lib:Part): elsewhere"}]}
    result = {"verdict": verdict, "warnings": [], "incomplete_reasons": [], "rule_loosening": {"status": "none_found"},
              own_warnings.KEY: {"status": "read", "kinds": [row]}}
    assert any("U9" in r for r in pre_order_check._board_gate(result, detail=False)["reasons"])
