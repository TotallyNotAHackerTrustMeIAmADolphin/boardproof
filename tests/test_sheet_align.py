"""The box of a placed symbol, ``sheet_align.symbol_box`` (GitHub issue 90), with real kicad-cli.

The boxes are cross-checked against the raw library geometry of the sheet's own file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_align, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def tools() -> dict:
    return _tools()


@pytest.fixture
def sheet(tmp_path, tools) -> Path:
    """R1 (50.8, 50.8), R2 (71.12, 60.96), R3 (101.6, 55.88), C1 (127, 50.8), all upright; every pin of
    the resistors carries a label on it (A1/B1, A2/B2, A3/B3), so a moved symbol must drag its labels."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 71.12, "y": 60.96, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:R", "x": 101.6, "y": 55.88, "ref": "R3", "value": "2k"},
        {"lib_id": "Device:C", "x": 127.0, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    labels = []
    for n, (x, y) in enumerate([(50.8, 50.8), (71.12, 60.96), (101.6, 55.88)], start=1):
        labels += [{"kind": "label", "x": x, "y": y - 3.81, "text": f"A{n}", "snap": False, "stub": False},
                   {"kind": "label", "x": x, "y": y + 3.81, "text": f"B{n}", "snap": False, "stub": False}]
    assert tools["add_labels"](str(sch), labels)["status"] == "ok"
    return sch


def _root(sch: Path):
    return write_layer.load(sch)


def _nodes(sch: Path, tag: str):
    return [c for c in _root(sch).children if not c.is_atom and c.name == tag]


def _symbol(sch: Path, ref: str):
    return next(s for s in _nodes(sch, "symbol") if sheet_editing._ref(s) == ref)


def _at(sch: Path, ref: str) -> tuple[float, float]:
    return sheet_editing._at(_symbol(sch, ref))[:2]


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


# --------------------------------------------------------------------------- bounding boxes


def test_the_symbol_box_is_the_raw_library_geometry_of_the_sheet_file(sheet):
    """Device:R in this very file: rectangle (-1.016, -2.54)..(1.016, 2.54), pins at (0, +-3.81) of length 1.27.
    Read from the raw lib_symbols node, not from a kicad_tools property."""
    root = _root(sheet)
    lib = next(e for t in root.children if not t.is_atom and t.name == "lib_symbols" for e in t.children
               if not e.is_atom and e.name == "symbol" and e.get_string(0) == "Device:R")
    rect = next(r for sub in lib.children if not sub.is_atom and sub.name == "symbol"
                for r in sub.children if not r.is_atom and r.name == "rectangle")
    start, end = rect.find_children("start")[0], rect.find_children("end")[0]
    assert sorted([start.get_float(0), end.get_float(0)]) == [-1.016, 1.016]
    assert sorted([start.get_float(1), end.get_float(1)]) == [-2.54, 2.54]
    r1 = _symbol(sheet, "R1")
    assert sheet_align.symbol_box(root, r1) == pytest.approx((49.784, 46.99, 51.816, 54.61))


def test_the_box_follows_rotation_and_agrees_with_the_pin_positions(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "rot"), "rot")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k", "rotation": 90}])["status"] == "ok"
    root = _root(sch)
    node = _symbol(sch, "R1")
    pins = sheet_editing.pin_positions(root, node)
    box = sheet_align.symbol_box(root, node)
    assert box == pytest.approx((min(p["x"] for p in pins), 50.8 - 1.016, max(p["x"] for p in pins), 50.8 + 1.016))
    assert box[2] - box[0] == pytest.approx(7.62)


# --------------------------------------------------------------------------- the guards


def test_a_hidden_pin_is_not_part_of_the_box(tmp_path, tools):
    """KiCad's body box skips hidden pins (eeschema/lib_symbol.cpp). The embedded power:GND pin has no hide flag in this
    file (measured: `(pin power_in line (at 0 0 270) (length 0) ...)`), so it counts; the library symbol is changed
    in memory only (nothing is saved) to a hidden pin 25.4 mm away, which must leave the box alone, in both spellings."""
    made = project_toolset._project_create(str(tmp_path / "pwr"), "pwr")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "power:GND", "x": 50.8, "y": 50.8, "ref": "#PWR01"}])["status"] == "ok"
    root = _root(sch)
    node = _symbol(sch, "#PWR01")
    base = sheet_align.symbol_box(root, node)
    lib = sheet_editing._lib_symbol(root, node)
    pins = [p for sub in sheet_editing._kids(lib, "symbol") for p in sheet_editing._kids(sub, "pin")]
    assert pins and not any(sheet_align._hidden(p) for p in pins)
    for pin in pins:
        write_layer.set_number(pin.find_children("at")[0], 1, 25.4)
    visible = sheet_align.symbol_box(root, node)
    assert visible[1] < base[1] or visible[3] > base[3]                     # a visible pin far away widens the box
    for spelling in (lambda: SExp.list("hide", write_layer.symbol("yes")), lambda: write_layer.symbol("hide")):
        for pin in pins:
            for child in list(pin.children):
                if (not child.is_atom and child.name == "hide") or (child.is_atom and str(child.value) == "hide"):
                    pin.children.remove(child)
            pin.children.append(spelling())
        assert all(sheet_align._hidden(p) for p in pins)
        assert sheet_align.symbol_box(root, node) == pytest.approx(base)


# --------------------------------------------------------------------------- review of issue 90: boxes of real library parts


def _parts(tmp_path, tools, specs) -> Path:
    made = project_toolset._project_create(str(tmp_path / "parts"), "parts")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    return sch


def _mirrored(node, word):
    """Put (mirror word) on a loaded placed symbol, in memory only."""
    at = node.find_children("at")[0]
    node.children.insert(node.children.index(at) + 1, SExp.list("mirror", write_layer.symbol(word)))


def _q_expected(root, node):
    """Expected box of Device:Q_NPN from independent pieces: the pin connection points (pin_positions, checked against the
    netlist) and the raw circle of the body (centre and radius read from the library node, placed with ``place``)."""
    lib = sheet_editing._lib_symbol(root, node)
    circle = next(c for sub in sheet_editing._kids(lib, "symbol") for c in sheet_editing._kids(sub, "circle"))
    centre = circle.find_children("center")[0]
    radius = circle.find_children("radius")[0].get_float(0)
    sx, sy, rot = sheet_editing._at(node)
    dx, dy = sheet_editing.place(centre.get_float(0), centre.get_float(1), rot, sheet_editing._mirror(node))
    pins = sheet_editing.pin_positions(root, node)
    xs = [p["x"] for p in pins] + [sx + dx - radius, sx + dx + radius]
    ys = [p["y"] for p in pins] + [sy + dy - radius, sy + dy + radius]
    return (min(xs), min(ys), max(xs), max(ys))


@pytest.mark.parametrize("rotation,mirror", [(90, "y"), (90, "x"), (0, "x"), (180, "y"), (270, "x"), (0, "")])
def test_the_box_of_a_rotated_and_mirrored_circle_part_follows_pins_and_the_raw_circle(tmp_path, tools, rotation, mirror):
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:Q_NPN", "x": 50.8, "y": 50.8, "ref": "Q1", "value": "q", "rotation": rotation}])
    root = _root(sch)
    node = _symbol(sch, "Q1")
    if mirror:
        _mirrored(node, mirror)
    assert sheet_editing._mirror(node) == mirror
    assert sheet_align.symbol_box(root, node) == pytest.approx(_q_expected(root, node), abs=1e-4)


def test_the_box_of_a_mirrored_and_rotated_q_npn_matches_the_svg_ground_truth(tmp_path, tools):
    """Measured on kicad-cli's SVG export: rotation 90 and mirror y gives (-5.08, -4.089)..(5.08, 5.08) around the origin;
    mirror x flips the vertical extent, so a box that ignores the mirror fails the second assertion."""
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:Q_NPN", "x": 50.8, "y": 50.8, "ref": "Q1", "value": "q", "rotation": 90},
                                   {"lib_id": "Device:Q_NPN", "x": 101.6, "y": 50.8, "ref": "Q2", "value": "q", "rotation": 90}])
    root = _root(sch)
    n1, n2 = _symbol(sch, "Q1"), _symbol(sch, "Q2")
    _mirrored(n1, "y")
    _mirrored(n2, "x")
    assert sheet_align.symbol_box(root, n1) == pytest.approx((45.72, 50.8 - 4.089, 55.88, 55.88), abs=1e-3)
    assert sheet_align.symbol_box(root, n2) == pytest.approx((96.52, 50.8 - 5.08, 106.68, 50.8 + 4.089), abs=1e-3)


def test_the_box_of_unit_2_of_a_multi_unit_part_uses_that_unit_only(tmp_path, tools):
    """LM358 unit 2 rotated 90 at (101.6, 101.6): box (96.52, 93.98)..(106.68, 109.22) (SVG ground truth)."""
    sch = _parts(tmp_path, tools, [
        {"lib_id": "Amplifier_Operational:LM358", "x": 101.6, "y": 101.6, "ref": "U1", "value": "x", "unit": 2, "rotation": 90},
        {"lib_id": "Amplifier_Operational:LM358", "x": 152.4, "y": 101.6, "ref": "U1", "value": "x", "unit": 3}])
    root = _root(sch)
    by_x = {round(sheet_editing._at(n)[0], 2): n for n in _nodes(sch, "symbol")}
    two, power = (sheet_align.symbol_box(root, by_x[x]) for x in (101.6, 152.4))
    assert two == pytest.approx((96.52, 93.98, 106.68, 109.22), abs=1e-3)
    assert (power[2] - power[0], power[3] - power[1]) != pytest.approx((two[2] - two[0], two[3] - two[1]), abs=1e-3)


def test_the_box_of_an_arc_part_includes_the_arc_bulge(tmp_path, tools):
    """Device:L is arcs bulging to x = +0.6323 of the origin: the axis extreme of the circle through start, mid and end,
    which none of the three points reaches."""
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:L", "x": 152.4, "y": 50.8, "ref": "L1", "value": "1u"}])
    box = sheet_align.symbol_box(_root(sch), _symbol(sch, "L1"))
    assert box[2] - 152.4 == pytest.approx(0.6323, abs=1e-3)
    assert box[0] == pytest.approx(152.4, abs=1e-3)


def test_the_body_style_selects_the_drawing_and_the_pins(tmp_path, tools):
    """The placed symbol's (body_style 2) selects the *_2 sub-symbols. 74LS00 has the same extent in both styles, so the
    style-2 pin of the library node (in memory only) is moved 5.08 mm out: only a box that filters by body style sees it."""
    sch = _parts(tmp_path, tools, [{"lib_id": "74xx:74LS00", "x": 50.8, "y": 50.8, "ref": "U1", "value": "x", "unit": 1}])
    root = _root(sch)
    node = _symbol(sch, "U1")
    lib = sheet_editing._lib_symbol(root, node)
    style2 = next(sub for sub in sheet_editing._kids(lib, "symbol") if sub.get_string(0) == "74LS00_1_2")
    for pin in sheet_editing._kids(style2, "pin"):
        at = pin.find_children("at")[0]
        if at.get_float(0) < 0:
            write_layer.set_number(at, 0, -12.7)
    first = sheet_align.symbol_box(root, node)
    assert first[0] == pytest.approx(50.8 - 7.62, abs=1e-3)                    # style 1 (default): the style-2 pin is not seen
    at = node.find_children("at")[0]
    node.children.insert(node.children.index(at) + 1, SExp.list("body_style", 2))
    assert sheet_align.symbol_box(root, node)[0] == pytest.approx(50.8 - 12.7, abs=1e-3)   # style 2: it is


# --------------------------------------------------------------------------- review of issue 90: numbers (F3)


def test_an_arc_extreme_that_is_none_of_its_three_points_is_in_the_box(tmp_path, tools):
    """An arc of radius 5 around the library origin from -60 to 60 degrees whose mid point is at 10 degrees (library node, in memory
    only): the circle's x extreme 5.0 lies between the points, the mid point only reaches 4.924."""
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])
    root = _root(sch)
    node = _symbol(sch, "R1")
    sub = sheet_editing._kids(sheet_editing._lib_symbol(root, node), "symbol")[0]
    sub.children.append(SExp.list("arc", SExp.list("start", 2.5, -4.330127), SExp.list("mid", 4.924039, 0.868241),
                                  SExp.list("end", 2.5, 4.330127)))
    box = sheet_align.symbol_box(root, node)
    assert box[2] == pytest.approx(50.8 + 5.0, abs=1e-3)
    assert box[1] == pytest.approx(50.8 - 4.330127, abs=1e-3) and box[3] == pytest.approx(50.8 + 4.330127, abs=1e-3)


# --------------------------------------------------------------------------- delta review of issue 90: F-a argument types

_JUNK = [[], ["top"], [1], {}, {"a": 1}, None, True, False, 0, 5, 1.5, "", "zzz"]


# --------------------------------------------------------------------------- delta review of issue 90: F-b pin lines and bezier curves


def test_the_end_of_a_pin_line_is_in_the_box(tmp_path, tools):
    """A pin whose line is 10 mm long runs from its connection point (0, 3.81) along 270 degrees to library y = -6.19: that end,
    reached by nothing else, is the bottom of the box (library node changed in memory only)."""
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])
    root = _root(sch)
    node = _symbol(sch, "R1")
    for sub in sheet_editing._kids(sheet_editing._lib_symbol(root, node), "symbol"):
        for pin in sheet_editing._kids(sub, "pin"):
            if pin.find_children("at")[0].get_float(1) > 0:
                write_layer.set_number(pin.find_children("length")[0], 0, 10.0)
    box = sheet_align.symbol_box(root, node)
    assert box[3] == pytest.approx(50.8 + 6.19, abs=1e-3) and box[1] == pytest.approx(50.8 - 3.81, abs=1e-3)


def test_a_bezier_counts_by_its_control_points(tmp_path, tools):
    """Documented: a bezier contributes its four control points, so the box can be slightly too large (library node in memory only)."""
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])
    root = _root(sch)
    node = _symbol(sch, "R1")
    sub = sheet_editing._kids(sheet_editing._lib_symbol(root, node), "symbol")[0]
    pts = SExp.list("pts", *(SExp.list("xy", x, y) for x, y in ((0.0, 0.0), (0.0, 10.0), (10.0, 10.0), (10.0, 0.0))))
    sub.children.append(SExp.list("bezier", pts))
    box = sheet_align.symbol_box(root, node)
    assert box[2] == pytest.approx(50.8 + 10.0, abs=1e-3) and box[1] == pytest.approx(50.8 - 10.0, abs=1e-3)


# --------------------------------------------------------------------------- second delta review of issue 90: pinned guards


def test_the_box_of_the_power_unit_and_of_unit_2_vs_unit_1(tmp_path, tools):
    """B-2. LM358 unit 3 (the power unit) unrotated at (152.4, 101.6): pins at x -2.54 and y +-7.62, nothing else, so the box is
    the line (149.86, 93.98)..(149.86, 109.22). Units 1 and 2 have the same drawing, so unit 2's pin is moved in the library node (in
    memory only): only a box that picks the placed unit's own sub-symbol sees it."""
    sch = _parts(tmp_path, tools, [
        {"lib_id": "Amplifier_Operational:LM358", "x": 152.4, "y": 101.6, "ref": "U1", "value": "x", "unit": 3},
        {"lib_id": "Amplifier_Operational:LM358", "x": 50.8, "y": 50.8, "ref": "U1", "value": "x", "unit": 1},
        {"lib_id": "Amplifier_Operational:LM358", "x": 101.6, "y": 50.8, "ref": "U1", "value": "x", "unit": 2}])
    root = _root(sch)
    by_x = {round(sheet_editing._at(n)[0], 2): n for n in _nodes(sch, "symbol")}
    assert sheet_align.symbol_box(root, by_x[152.4]) == pytest.approx((149.86, 93.98, 149.86, 109.22), abs=1e-3)
    lib = sheet_editing._lib_symbol(root, by_x[50.8])
    unit2 = next(sub for sub in sheet_editing._kids(lib, "symbol") if sub.get_string(0) == "LM358_2_1")
    for pin in sheet_editing._kids(unit2, "pin"):
        if pin.find_children("at")[0].get_float(0) > 0:
            write_layer.set_number(pin.find_children("at")[0], 0, 12.7)
    assert sheet_align.symbol_box(root, by_x[50.8])[2] == pytest.approx(50.8 + 7.62, abs=1e-3)      # unit 1: its own pin at 7.62
    assert sheet_align.symbol_box(root, by_x[101.6])[2] == pytest.approx(101.6 + 12.7, abs=1e-3)    # unit 2: the moved pin


def test_a_hide_no_flag_leaves_the_pin_in_the_box(tmp_path, tools):
    """B-6. (hide no) is no hide: a pin carrying it counts (library node changed in memory only)."""
    sch = _parts(tmp_path, tools, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])
    root = _root(sch)
    node = _symbol(sch, "R1")
    pins = [p for sub in sheet_editing._kids(sheet_editing._lib_symbol(root, node), "symbol") for p in sheet_editing._kids(sub, "pin")]
    for pin in pins:
        write_layer.set_number(pin.find_children("at")[0], 1, 25.4 if pin.find_children("at")[0].get_float(1) > 0 else -25.4)
        pin.children.append(SExp.list("hide", write_layer.symbol("no")))
    assert not any(sheet_align._hidden(p) for p in pins)
    box = sheet_align.symbol_box(root, node)
    assert box[1] == pytest.approx(25.4, abs=1e-3) and box[3] == pytest.approx(76.2, abs=1e-3), box     # the far pins are counted
    for pin in pins:
        pin.children.pop()
        pin.children.append(SExp.list("hide", write_layer.symbol("yes")))
    assert sheet_align.symbol_box(root, node)[3] < 55.0                                              # hidden: they are not
