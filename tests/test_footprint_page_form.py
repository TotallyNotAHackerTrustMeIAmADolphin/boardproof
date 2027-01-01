"""A library footprint with a keepout, a point or a dimension put on a board (GitHub issue 939).

The judge is KiCad: ``tests/_pcbnew_add.py`` adds the same library part with ``pcbnew`` at the same place and angle, and
the raw coordinates are compared with that file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.schema.pcb import PCB

from boardproof import footprint_flip, footprint_page_form, kicad_cli, write_layer
from tests import _kicad_oracle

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


@pytest.mark.parametrize("angle", [0.0, 90.0, 37.0, 180.0])
@pytest.mark.parametrize("part", PARTS, ids=["sensor", "rf module", "points"])
def test_the_added_part_is_stored_as_kicad_stores_it(tmp_path, kicad, part, angle):
    ours, _ = _added(tmp_path, part, angle)
    theirs = kicad(part, angle, False)
    assert _differences(_footprint(ours), _footprint(theirs)) == []


def _boxes(root: Any) -> list[str]:
    return sorted(write_layer.serialise(c, compact=True).split("(uuid")[0]
                  for c in _footprint(root).children if not c.is_atom and c.name == "fp_text_box")


@pytest.mark.parametrize("angle", [0.0, 90.0, 37.0])
def test_kicad_reads_the_added_text_boxes_as_its_own(tmp_path, kicad, angle):
    """KiCad writes a box turned by another angle than a quarter as (pts ...): compared after it saved ours."""
    _, path = _added(tmp_path, MODULE, angle)
    python = _kicad_oracle.kicad_python()
    jobs, resaved, unused = tmp_path / "jobs.json", tmp_path / "resaved.kicad_pcb", tmp_path / "flipped.kicad_pcb"
    jobs.write_text("{}", encoding="utf-8")
    _kicad_oracle._run_pcbnew_script(python, SCRIPT.with_name("_pcbnew_flip.py"), [path, resaved, unused, jobs], tmp_path)
    boxes = _boxes(write_layer.load(resaved))
    assert boxes and boxes == _boxes(kicad(MODULE, angle, False))


# the RF module's text boxes make the flip refuse it (footprint_flip), so it has no back side here
@pytest.mark.parametrize("angle", [0.0, 37.0, 270.0])
@pytest.mark.parametrize("part", [SHT4X, POINTS], ids=["sensor", "points"])
def test_the_added_part_flipped_to_the_back_is_where_kicad_puts_it(tmp_path, kicad, part, angle):
    ours, _ = _added(tmp_path, part, 0.0)
    flipped = footprint_flip.flipped_copy(_footprint(ours), footprint_flip.Layers.of(ours), AT, angle)
    theirs = _footprint(kicad(part, angle, True))
    assert [d for d in _differences(flipped, theirs) if d[0] != "text angles only KiCad has"] == []
    assert footprint_page_form.zone_problem(theirs, write_layer.load(_stock(part))) is None


@pytest.mark.parametrize("part", PARTS, ids=["sensor", "rf module", "points"])
def test_the_check_takes_what_kicad_writes(kicad, part):
    for angle in (0.0, 37.0):
        assert footprint_page_form.zone_problem(_footprint(kicad(part, angle, False)), write_layer.load(_stock(part))) is None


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


@pytest.mark.parametrize("token", ["dimension", "image", "fp_ellipse", "barcode"])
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
