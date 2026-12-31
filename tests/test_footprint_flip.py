"""``place_footprints`` with a ``side``: a footprint moves to the other side as KiCad's own flip puts it there (issue 563).

The judge is KiCad: ``tests/_pcbnew_flip.py`` runs ``FOOTPRINT::Flip(pos, FLIP_DIRECTION_LEFT_RIGHT)``, then
``SetOrientation`` and ``SetPosition``, in KiCad's Python and saves the board; raw tokens are compared with that file."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import board_outline, footprint_flip, placement_anchor, raw_geometry, write_layer
from tests import _kicad_oracle, flip_board, two_sided_board
from tests._project import give_project
from tests.flip_board import children, differences, footprints, fp, pad
from tests.test_placement_toolset import _build_and_get_fns

SCRIPT = Path(__file__).with_name("_pcbnew_flip.py")
USER = ('(39 "User.1" user)', '(41 "User.2" user)')
DEMOS = {
    "smd, through-hole and offset drills": "stickhub/StickHub.kicad_pcb",
    "custom pads and embedded models": "royalblue54L_feather/RoyalBlue54L-Feather.kicad_pcb",
    "through-hole": "ecc83/ecc83-pp.kicad_pcb",
    "footprints on both sides at many angles": "openair-max/One-Air-Max.kicad_pcb",
}


@pytest.fixture(scope="module")
def kicad(tmp_path_factory) -> Callable[..., tuple[Path, Path]]:
    python = _kicad_oracle.kicad_python()

    def run(source: Path, jobs: dict | None) -> tuple[Path, Path]:
        """``(resaved, flipped)``: the board as KiCad saves it before and after ``jobs`` (None: one flip of each)."""
        scratch = tmp_path_factory.mktemp("kicad")
        resaved, flipped, listed = scratch / "resaved.kicad_pcb", scratch / "flipped.kicad_pcb", scratch / "jobs.json"
        listed.write_text(json.dumps(jobs), encoding="utf-8")
        _kicad_oracle._run_pcbnew_script(python, SCRIPT, [source, resaved, flipped, listed], scratch)
        return resaved, flipped

    return run


@pytest.fixture(scope="module", params=[4, 6], ids=["4 copper layers", "6 copper layers"])
def every_token(request, tmp_path_factory, kicad) -> Path:
    path = tmp_path_factory.mktemp("tokens") / "in.kicad_pcb"
    flip_board.board(path, *flip_board.every_token(request.param), copper=request.param, user=USER)
    saved = kicad(path, {})[0]
    give_project(saved)
    return saved


def _written(result: dict) -> bool:
    """The call wrote every spec. These boards draw copper or lack rules, so the status can be incomplete (issue 894)."""
    return result["status"] in ("ok", "incomplete") and not result["errors"]


def _place(path: Path, specs: list[dict], **more: Any) -> dict:
    return _build_and_get_fns(MCPServer("test"))["place_footprints"](str(path), specs, **more)


def _origin(path: Path) -> tuple[float, float]:
    outline, _ = placement_anchor.outline_rect(write_layer.load(path))
    return outline.origin if outline is not None else (0.0, 0.0)


def _specs(path: Path, side: str | None = None, **more: Any) -> list[dict]:
    """One spec per footprint that puts it where it is, on ``side`` (None: the other one)."""
    ox, oy = _origin(path)
    return [{"reference": g.reference, "x": g.at_mm[0] - ox, "y": g.at_mm[1] - oy,
             "side": side or {"front": "back", "back": "front"}[g.side], **more}
            for g in raw_geometry.read_footprints(write_layer.load(path))]


def _against(kicad_file: Path, ours: dict[str, Any], odd_angle: bool = False) -> list[str]:
    theirs = footprints(write_layer.load(kicad_file))
    assert ours and ours.keys() <= theirs.keys()
    out = []
    for uuid, node in ours.items():
        other = theirs[uuid]
        if odd_angle:  # KiCad turns a rectangle into a polygon when it turns a footprint off the axes
            node, other = (_rectangles_as_corners(n) for n in (node, other))
        out += [f"{raw_geometry.reference_of(node)}{d}" for d in differences(node, other, tolerance=6e-6 if odd_angle else 1.5e-6)]
    return out


def _rectangles_as_corners(footprint: Any) -> Any:
    copy = write_layer.parse_string(write_layer.serialise(footprint, compact=True))
    for item in copy.children:
        if item.is_atom or item.name not in ("fp_rect", "fp_poly"):
            continue
        if item.name == "fp_rect":
            (x0, y0), (x1, y1) = (item.find(n).values for n in ("start", "end"))
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            item.children[:] = [c for c in item.children if c.is_atom or c.name not in ("start", "end")]
        else:
            pts = item.find("pts")
            if len(pts.children) != 4 or any(c.name != "xy" for c in pts.children):
                continue
            corners = [tuple(c.values) for c in pts.children]
            item.children.remove(pts)
        item.name = "fp_rect"
        nodes = [write_layer.SExp.list("xy", *map(write_layer.number, c)) for c in sorted((round(x, 4), round(y, 4)) for x, y in corners)]
        item.children.append(write_layer.SExp.list("pts", *nodes))
    return copy


# --------------------------------------------------------------------------- equal to KiCad's flip


def test_the_tool_writes_what_kicads_flip_writes(every_token, tmp_path, kicad):
    path = tmp_path / "b.kicad_pcb"
    shutil.copyfile(every_token, path)
    result = _place(path, _specs(path), detail=True)
    assert _written(result) and result["flipped_count"] == result["moved_count"] == 21, result
    assert _against(kicad(every_token, None)[1], footprints(write_layer.load(path))) == []
    before, after = (write_layer.load(p) for p in (every_token, path))
    rest = [[write_layer.serialise(c, compact=True) for c in root.children if c.is_atom or c.name != "footprint"] for root in (before, after)]
    assert rest[0] == rest[1]


@pytest.mark.parametrize("angle", [0, 90, 180, -90, 270, 45, 33.3, 123.456])
def test_a_requested_angle_and_place_follow_the_flip_as_in_kicad(every_token, tmp_path, kicad, angle):
    path = tmp_path / "b.kicad_pcb"
    shutil.copyfile(every_token, path)
    ox, oy = _origin(path)
    specs = [{**s, "x": round(s["x"] + 1.234567, 6), "y": s["y"] - 2.5, "rotation": angle} for s in _specs(path)]
    result = _place(path, specs)
    assert _written(result) and result["rotation_kept_count"] == 0, result
    ours = footprints(write_layer.load(path))
    by_ref = {s["reference"]: s for s in specs}
    jobs = {uuid: {"angle": angle, "to": [round((by_ref[raw_geometry.reference_of(n)][k] + o) * 1e6) for k, o in (("x", ox), ("y", oy))]}
            for uuid, n in ours.items()}
    assert _against(kicad(every_token, jobs)[1], ours, odd_angle=angle % 90 != 0) == []


@pytest.mark.parametrize("demo", DEMOS.values(), ids=list(DEMOS))
def test_every_footprint_of_a_demo_board_flips_as_in_kicad(demo, kicad_demos_dir, tmp_path, kicad):
    source = _kicad_oracle.copy_board(kicad_demos_dir, demo, tmp_path)
    resaved, flipped = kicad(source, None)
    root = write_layer.load(resaved)
    layers = footprint_flip.Layers.of(root)
    ours = {uuid: footprint_flip.flipped_copy(node, layers) for uuid, node in footprints(root).items()}
    assert _against(flipped, ours) == []


def test_a_board_in_the_format_of_kicad_7_flips_as_in_kicad(tmp_path, kicad):
    path = flip_board.board(tmp_path / "old.kicad_pcb", *flip_board.legacy(), version=20221018)
    theirs = kicad(path, None)[1]
    result = _place(path, _specs(path))
    assert _written(result) and result["flipped_count"] == 1, result
    ours = footprints(write_layer.load(kicad(path, {})[0]))  # both through KiCad's writer, which stores the old tokens in the new form
    assert [d for d in _against(theirs, ours) if not _is_a_field_kicad_adds(d)] == []


@pytest.mark.parametrize("part", ["Resistor_SMD:R_0603_1608Metric", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "RF_Module:ESP32-WROOM-32"])
@pytest.mark.parametrize("by_path", [False, True])
def test_a_part_added_by_this_tool_flips_with_a_second_call(tmp_path, kicad, part, by_path):
    """No KiCad save in between: the added node still has the library file's version, and the module a keepout on 30 inner layers."""
    path = flip_board.board(tmp_path / "b.kicad_pcb", user=USER)
    library, name = part.split(":")
    source = next(p for p in board_outline._footprint_dirs() if (p / f"{library}.pretty").is_dir()) / f"{library}.pretty" / f"{name}.kicad_mod"
    spec = {"reference": "A1", "x": 60.0, "y": 60.0}
    assert _place(path, [{**spec, "library_id": str(source) if by_path else part}])["placed_count"] == 1
    theirs = kicad(path, None)[1]
    result = _place(path, [{**spec, "side": "back"}])
    assert _written(result) and result["flipped_count"] == 1, result
    ours = kicad(path, {})[0]
    assert _without_uuids(ours) == _without_uuids(theirs) and len(_without_uuids(ours)) > 10


@pytest.mark.parametrize("copper", [2, 4])
@pytest.mark.parametrize("names", ['"F.Cu" "In5.Cu"', '"F.Cu" "In1.Cu" "In5.Cu"', '"F.Cu" "B.Cu" "In5.Cu" "In6.Cu"', '"In5.Cu" "F.Cu"'])
def test_a_zone_that_also_names_layers_the_board_lacks_lands_on_kicads_layers(tmp_path, kicad, copper, names):
    """KiCad keeps an absent layer when it reads a zone and can store the zone on it, so the flip leaves it out."""
    path = flip_board.board(tmp_path / "b.kicad_pcb", fp("R1", 60, 60, 0, ZONE.format("", "").replace('(layer "F.Cu")', f"(layers {names})")),
                            copper=copper, user=USER)
    theirs = kicad(path, None)[1]
    assert _place(path, [FLIP | {"x": 60.0, "y": 60.0}])["flipped_count"] == 1
    assert _zone_layers(kicad(path, {})[0]) == _zone_layers(theirs)


def test_a_zone_on_the_back_and_on_a_layer_the_board_lacks_flips_to_the_front(tmp_path, kicad):
    """KiCad misreads the stored form itself (as In5.Cu), so what counts here is what it reads after the flip."""
    path = flip_board.board(tmp_path / "b.kicad_pcb", fp("R1", 60, 60, 0, ZONE.format("", "").replace('(layer "F.Cu")', '(layers "B.Cu" "In5.Cu")')), user=USER)
    assert _place(path, [FLIP])["flipped_count"] == 1
    assert _zone_layers(kicad(path, {})[0]) == [["F.Cu"]]


def test_a_library_part_with_an_inner_keepout_flips_on_two_layers(tmp_path, kicad):
    path = flip_board.board(tmp_path / "b.kicad_pcb", copper=2, user=USER)
    name = "Atmel_ATSAMR21G18-MR210UA_NoRFPads.kicad_mod"
    source = next(f for d in board_outline._footprint_dirs() if d.is_dir() for f in sorted(d.glob(f"*.pretty/{name}")))
    spec = {"reference": "A1", "x": 60.0, "y": 60.0}
    assert _place(path, [{**spec, "library_id": str(source)}])["placed_count"] == 1
    theirs = _zone_layers(kicad(path, None)[1])
    assert _place(path, [{**spec, "side": "back"}])["flipped_count"] == 1
    assert _zone_layers(kicad(path, {})[0]) == theirs != []


def _zone_layers(path: Path) -> list[list[str]]:
    (footprint,) = children(write_layer.load(path), "footprint")
    return sorted(sorted(c.values) for z in children(footprint, "zone") for c in z.children if not c.is_atom and c.name in ("layer", "layers"))


def _without_uuids(path: Path) -> list[str]:
    """The items of the one footprint on the board, sorted: KiCad gives an item without a uuid a new one at each load."""
    (footprint,) = children(write_layer.load(path), "footprint")
    for item in footprint.children:
        item.children[:] = [c for c in item.children if c.is_atom or c.name != "uuid"]
    texts = [write_layer.serialise(c, compact=True) for c in footprint.children if c.is_atom or c.name != "uuid"]
    return sorted(t for t in texts if not t.startswith(('(property "Datasheet" "" ', '(property "Description" "" ')))  # KiCad adds these


@pytest.mark.parametrize("angle", [33.3, 123.456, -0.1])
def test_angles_are_written_without_float_noise(every_token, angle):
    root = write_layer.load(every_token)
    for node in children(root, "footprint"):
        out = footprint_flip.flipped_copy(node, footprint_flip.Layers.of(root), None, angle)
        for item in [out, *out.children]:
            for at in children(item, "at") if not item.is_atom else []:
                assert all(round(v, 9) == v for v in at.values), (raw_geometry.reference_of(node), at.values)


def _is_a_field_kicad_adds(difference: str) -> bool:
    """KiCad gives a footprint without a Datasheet or Description field one with a new uuid each time it loads it."""
    return ': (property "Datasheet" ' in difference or ': (property "Description" ' in difference


def _seen(node: Any, out: dict[str, set[str]]) -> dict[str, set[str]]:
    for child in node.children:
        if not child.is_atom:
            out.setdefault(node.name, set()).add(child.name)
            _seen(child, out)
    return out


def test_every_token_the_flip_accepts_is_in_a_comparison_with_kicad(kicad_demos_dir, tmp_path):
    """A token added to a table without a board that proves it turns this red."""
    boards = [flip_board.board(tmp_path / "a.kicad_pcb", *flip_board.every_token(), user=USER),
              flip_board.board(tmp_path / "b.kicad_pcb", *flip_board.legacy(), version=20221018),
              _kicad_oracle.copy_board(kicad_demos_dir, DEMOS["custom pads and embedded models"], tmp_path / "demo")]
    seen: dict[str, set[str]] = {}
    for path in boards:
        for node in footprints(write_layer.load(path)).values():
            _seen(node, seen)
    graphics = [n for n in seen if n.startswith(("fp_", "gr_")) and n != "fp_text"]
    assert {n.removeprefix("fp_").removeprefix("gr_") for n in graphics} == footprint_flip.GRAPHICS
    tables = {"FOOTPRINT": ["footprint"], "MODEL": ["model"], "PAD": ["pad"], "GRAPHIC": graphics, "TEXT": ["fp_text", "property"],
              "FONT": ["font"], "ZONE": ["zone"], "FILL": ["fill"], "POINT": ["point"], "STACK": ["layer"],
              "DRILLED_LAYERS": ["backdrill", "tertiary_drill"], "POST_MACHINING": ["front_post_machining", "back_post_machining"],
              "FILLED": ["filled_polygon"]}
    assert {n.removesuffix("_KEEPS") for n in vars(footprint_flip) if n.endswith("_KEEPS")} == set(tables)
    for table, names in tables.items():
        tokens = set().union(*(seen[n] for n in names))
        assert getattr(footprint_flip, f"{table}_KEEPS") <= tokens, table


# --------------------------------------------------------------------------- twice


def _twice(path: Path) -> None:
    there, back = _specs(path), _specs(path)
    for spec in back:
        spec["side"] = {"front": "back", "back": "front"}[spec["side"]]
    for specs in (there, back):
        result = _place(path, specs)
        assert _written(result) and result["flipped_count"] == len(specs), result


def test_flipping_twice_gives_the_original(every_token, tmp_path, kicad):
    """Token for token, on a board that KiCad itself has flipped and saved once."""
    path = tmp_path / "b.kicad_pcb"
    shutil.copyfile(kicad(every_token, None)[1], path)
    before = footprints(write_layer.load(path))
    _twice(path)
    assert [d for uuid, node in footprints(write_layer.load(path)).items() for d in differences(node, before[uuid], tolerance=0)] == []


def test_flipping_twice_changes_only_the_forms_kicads_flip_does_not_keep(every_token, tmp_path, kicad):
    """A text kept upright but stored upside down, the filled mark of a zone inside a footprint and an unwritten
    "as the pad" in a padstack: what two flips make of them is what two flips in KiCad make of them."""
    path = tmp_path / "b.kicad_pcb"
    shutil.copyfile(every_token, path)
    before = footprints(write_layer.load(path))
    _twice(path)
    ours = footprints(write_layer.load(path))
    twice = kicad(kicad(every_token, None)[1], None)[1]
    # both read and saved by KiCad once more: it sorts the corners of a rectangle when it reads one
    assert _against(kicad(twice, {})[0], footprints(write_layer.load(kicad(path, {})[0]))) == []
    changed = {d.split(":")[0] for uuid, node in ours.items() for d in differences(node, before[uuid], tolerance=0)}
    assert changed == {"/footprint/fp_text/at", "/footprint/fp_text/effects/justify", "/footprint/property/at",
                       "/footprint/zone/fill", "/footprint/pad/padstack/layer"}


# --------------------------------------------------------------------------- what is refused


@pytest.fixture
def two(tmp_path) -> Path:
    """R1 on the front, turned by 30, with an asymmetric pad pattern; R2 on the back; R3 locked on the front."""
    pads = (pad("1", "smd", "rect", "1 2 30", "2 1", '"F.Cu" "F.Mask" "F.Paste"', '(net "A")'),
            pad("2", "thru_hole", "oval", "-1 0 30", "2 1", '"*.Cu" "*.Mask"', "(drill 0.5 (offset 0.2 0.1))", '(net "B")'),
            pad("3", "smd", "rect", "3 0 30", "2 1", '"F.Cu" "In1.Cu"', '(net "B")'))
    yard = f'(fp_rect (start 0 -3) (end 8 3) {flip_board.STROKE} (fill no) (layer "F.CrtYd") (uuid "%s"))'
    return flip_board.board(
        tmp_path / "two.kicad_pcb", fp("R1", 60, 60, 30, *pads, yard),
        fp("R2", 100, 60, 0, pad("1", "smd", "rect", "0 0", "1 1", '"B.Cu" "B.Mask"'), side="B"),
        fp("R3", 140, 60, 0, pad("1", "smd", "rect", "0 0", "1 1", '"F.Cu" "F.Mask"'), extra="(locked yes)"),
        user=USER)


def _refused(path: Path, specs: list[dict], code: str, *words: str) -> dict:
    before = path.read_bytes()
    result = _place(path, specs)
    assert result["status"] == "error" and result["code"] == code, result
    assert path.read_bytes() == before and [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []
    for word in words:
        assert word in result["reason"], (word, result["reason"])
    return result


FLIP = {"reference": "R1", "x": 40.0, "y": 40.0, "side": "back"}
STACK = '(pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 0.8) (layers "*.Cu" "*.Mask") (padstack (mode {}) {}) (uuid "%s"){})'
BACK = '(layer "B.Cu" (shape rect) (size 1 1){})'
INNER = '(layer "Inner" (shape rect) (size 1 1))'
ZONE = ('(zone (net "") (layer "F.Cu") (uuid "%s") (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25) '
        '(fill (thermal_gap 0.5) (thermal_bridge_width 0.5){}) (polygon (pts (xy 61 61) (xy 64 61) (xy 64 63))){})')
UNPROVEN = {
    "text box": ('(fp_text_box "b" (start 1 1) (end 6 3) (margins 0 0 0 0) (layer "F.SilkS") (uuid "%s") '
                 f'(effects {flip_board.FONT}) (border no))', "fp_text_box"),
    "font outline": (f'(fp_text user "t" (at 0 0 0) (layer "F.SilkS") (uuid "%s") (effects {flip_board.FONT}) (render_cache "t" 0))', "render_cache"),
    "outline font": ('(fp_text user "t" (at 0 0 0) (layer "F.SilkS") (uuid "%s") (effects (font (face "Arial") (size 1 1))))', "face"),
    "unknown justification": (f'(fp_text user "t" (at 0 0 0) (layer "F.SilkS") (uuid "%s") (effects {flip_board.FONT} (justify middle)))', "middle"),
    "private layers": ('(private_layers "F.SilkS")', "private_layers"),
    "stackup": ('(stackup (layer "F.Cu"))', "stackup"),
    "graphic on a wildcard layer": (f'(fp_line (start 0 0) (end 1 1) {flip_board.STROKE} (layers "F&B.Cu") (uuid "%s"))', "F&B.Cu"),
    "graphic on every copper layer": (f'(fp_line (start 0 0) (end 1 1) {flip_board.STROKE} (layers "*.Cu" "*.Mask") (uuid "%s"))', "[*].Cu"),
    "a second place": ('(pad "1" smd rect (at 0 0) (at 1 1) (size 1 1) (layers "F.Cu") (uuid "%s"))', "2 .at"),
    "a second justification": (f'(fp_text user "t" (at 0 0 0) (layer "F.SilkS") (uuid "%s") (effects {flip_board.FONT} (justify left) (justify top)))',
                               "justify left top"),
    "surplus drill values": ('(pad "1" thru_hole rect (at 0 0) (size 2 2) (drill oval 1 0.5 3) (layers "*.Cu") (uuid "%s"))', "drill"),
    "zone on inner layers the board lacks": (ZONE.format("", "").replace('(layer "F.Cu")', '(layers "In7.Cu" "In8.Cu")'), "In7.Cu"),
    "padstack roundrect without its ratio": (STACK.format("front_inner_back", INNER + BACK.format("").replace("rect", "roundrect"), ""), "ratio"),
    "padstack beside a roundrect without its ratio": (STACK.format("front_inner_back", INNER + BACK.format(""), "").replace("circle", "roundrect"), "ratio"),
    "padstack chamfer without its ratio": (STACK.format("front_inner_back", INNER + BACK.format(" (roundrect_rratio 0.1) (chamfer top_left)").replace(
        "rect)", "roundrect)"), ""), "ratio"),
    "padstack rectangle with a ratio": (STACK.format("front_inner_back", INNER + BACK.format(" (roundrect_rratio 0.1)"), ""), "ratio"),
    "padstack rectangle with a chamfer": (STACK.format("front_inner_back", INNER + BACK.format(" (chamfer_ratio 0.1) (chamfer top_left)"), ""), "ratio"),
    "padstack spoke angle": (STACK.format("front_inner_back", INNER + BACK.format(" (thermal_bridge_angle 45)"), ""), "thermal_bridge_angle"),
    "padstack beside a pad spoke angle": (STACK.format("front_inner_back", INNER + BACK.format(""), " (thermal_bridge_angle 30)"), "thermal_bridge_angle"),
    "padstack trapezoid": (STACK.format("front_inner_back", INNER + BACK.format("").replace("rect", "trapezoid"), ""), "trapezoid"),
    "unknown token": ("(brand_new yes)", "brand_new"),
    "unknown pad token": ('(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (brand_new yes) (uuid "%s"))', "brand_new"),
    "unknown pad layer": ('(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "Rescue") (uuid "%s"))', "Rescue"),
    "inner layer the board lacks": ('(pad "1" smd rect (at 0 0) (size 1 1) (layers "In7.Cu") (uuid "%s"))', "In7.Cu"),
    "zone connections by layer": ('(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (zone_layer_connections "In1.Cu") '
                                  '(uuid "%s"))', "zone_layer_connections"),
    "legacy arc": ('(fp_arc (start 1 1) (end 2 2) (angle 90) (width 0.1) (layer "F.SilkS") (uuid "%s"))', "angle"),
    "unknown primitive": ('(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (options (clearance outline) (anchor rect)) '
                          '(primitives (gr_vector (start 0 0) (end 1 1))) (uuid "%s"))', "gr_vector"),
    "unknown drill token": ('(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.5 (tilt 3)) (layers "*.Cu") (uuid "%s"))', "tilt"),
    "unknown corner": ('(pad "1" smd roundrect (at 0 0) (size 1 1) (layers "F.Cu") (chamfer left) (uuid "%s"))', "chamfer"),
    "a second layer token": ('(fp_line (start 0 0) (end 1 1) (layer "F.SilkS") (layer "F.Fab") (uuid "%s"))', "layer"),
    "padstack without its inner entry": (STACK.format("front_inner_back", BACK.format(""), ""), "padstack"),
    "custom padstack without every layer": (STACK.format("custom", '(layer "In1.Cu" (shape rect) (size 1 1)) ' + BACK.format(""), ""), "padstack"),
    "padstack with its own thermal gap": (STACK.format("front_inner_back", INNER + BACK.format(" (thermal_gap 1)"), ""), "thermal_gap"),
    "padstack beside a pad thermal gap": (STACK.format("front_inner_back", INNER + BACK.format(""), " (thermal_gap 1)"), "thermal_gap"),
    "padstack zone connection": (STACK.format("front_inner_back", INNER + BACK.format(" (zone_connect 2)"), ""), "zone_connect"),
    "padstack that names a layer twice": (STACK.format("front_inner_back", INNER + INNER + BACK.format(""), ""), "padstack"),
    "padstack with a custom shape": (STACK.format("front_inner_back", INNER.replace("rect", "custom") + BACK.format(""), ""), "custom shape"),
    "padstack offset without a drill": (STACK.format("front_inner_back", INNER + BACK.format(" (offset 0.1 0)"), "").replace("(drill 0.8) ", ""),
                                        "without a drill"),
    "an unlocked that is neither yes nor no": (f'(fp_text user "t" (at 0 0 0) (unlocked maybe) (layer "F.SilkS") (uuid "%s") '
                                               f'(effects {flip_board.FONT}))', "unlocked"),
    "a pad place with four values": ('(pad "1" smd rect (at 0 0 0 0) (size 1 1) (layers "F.Cu") (uuid "%s"))', "4 values"),
    "a point with one value": ('(fp_line (start 0) (end 1 1) (layer "F.SilkS") (uuid "%s"))', "1 values"),
    "a place that is no number": ('(pad "1" smd rect (at 0 zero) (size 1 1) (layers "F.Cu") (uuid "%s"))', "zero"),
    "zone without a layer": (ZONE.format("", "").replace('(layer "F.Cu") ', ""), "zone with 0 layer"),
    "zone attribute": (ZONE.format("", " (attr (teardrop (type padvia)))"), "attr"),
    "zone fill token": (ZONE.format(" (brand_new 1)", ""), "brand_new"),
    "model token": ('(model "x.step" (offset (xyz 0 0 0)) (at (xyz 0 0 0)))', "model"),
}


@pytest.mark.parametrize("item, word", UNPROVEN.values(), ids=list(UNPROVEN))
def test_a_token_whose_flip_is_not_proven_refuses_the_footprint_by_name(two, item, word):
    """Put into the file as a tree: kicad-cli need not know the token, the refusal comes first."""
    root = write_layer.load(two)
    footprint = next(n for n in children(root, "footprint") if raw_geometry.reference_of(n) == "R1")
    footprint.children.append(write_layer.parse_string(item.replace("%s", flip_board.ident("odd"))))
    with pytest.raises(footprint_flip.FlipRefused, match=word):
        footprint_flip.flipped_copy(footprint, footprint_flip.Layers.of(root))


def test_a_footprint_on_an_inner_layer_is_not_flipped(two):
    root = write_layer.load(two)
    footprint = children(root, "footprint")[0]
    write_layer.set_string(children(footprint, "layer")[0], 0, "In1.Cu")
    with pytest.raises(footprint_flip.FlipRefused, match="In1.Cu"):
        footprint_flip.flipped_copy(footprint, footprint_flip.Layers.of(root))


def test_the_tool_refuses_the_whole_call_for_an_unproven_token_and_names_the_footprint(two):
    root = write_layer.load(two)
    children(root, "footprint")[0].children.append(write_layer.parse_string('(private_layers "F.SilkS")'))
    write_layer.save(root, two)
    result = _refused(two, [{"reference": "R2", "x": 10.0, "y": 10.0}, FLIP], "flip_unsupported", "specs[1]", "R1", "private_layers")
    assert result["errors"][0]["reference"] == "R1"


def test_a_user_layer_that_kicad_pairs_is_refused_and_a_plain_one_stays(two):
    line = f'(fp_line (start 0 0) (end 1 1) {flip_board.STROKE} (layer "User.1") (uuid "{flip_board.ident("u")}"))'
    for kinds, refused in ((("front", "back"), True), (("user", "back"), True), (("user", "user"), False)):
        path = flip_board.board(two.with_name("user.kicad_pcb"), fp("R1", 60, 60, 0, line),
                                user=tuple(f'({39 + 2 * i} "User.{i + 1}" {kind})' for i, kind in enumerate(kinds)))
        if refused:
            _refused(path, [FLIP], "flip_unsupported", "R1", "User.1")
        else:
            assert _place(path, [FLIP])["flipped_count"] == 1


def test_a_locked_footprint_is_refused_by_name_and_the_others_flip(two):
    result = _place(two, [{**FLIP, "reference": "R3"}, FLIP])
    assert result["status"] == "partial" and result["flipped"] == [{"reference": "R1", "side": "back", "rotation": 150.0}]
    assert [e["code"] for e in result["errors"]] == ["locked_footprint"] and "R3" in result["errors"][0]["reason"]
    sides = {g.reference: g.side for g in raw_geometry.read_footprints(write_layer.load(two))}
    assert sides == {"R1": "back", "R2": "back", "R3": "front"}


@pytest.mark.parametrize("more, words", [
    ({"side": "bottom"}, ["'bottom'", "front", "back"]), ({"side": "B.Cu"}, ["'B.Cu'"]), ({"side": 1}, ["1"]), ({"side": ["back"]}, ["back"]),
    ({"layer": "F.Cu"}, ["'back'", "'F.Cu'"]), ({"x": None}, ["R1", "x and y"]), ({"y": "4"}, ["R1", "x and y"]),
    ({"rotation": float("nan")}, ["R1", "rotation"]), ({"rotation": "90"}, ["R1", "rotation"]),
])
def test_a_side_that_makes_no_sense_is_refused(two, more, words):
    _refused(two, [{**FLIP, **more}], "invalid_spec", "specs[0]", *words)


def test_a_layer_without_a_side_names_the_way_to_flip(two):
    _refused(two, [{"reference": "R1", "x": 1.0, "y": 1.0, "layer": "B.Cu"}], "footprint_on_other_side", "R1", "side")
    assert _place(two, [{**FLIP, "layer": "B.Cu"}])["flipped_count"] == 1


def test_a_new_footprint_with_the_back_side_is_refused(two):
    _refused(two, [{**FLIP, "reference": "R9", "library_id": "Resistor_SMD:R_0603_1608Metric"}], "back_side_add_unsupported", "R9", "second call")


def test_a_reference_that_two_footprints_share_is_not_flipped(tmp_path):
    chip = pad("1", "smd", "rect", "0 0", "1 1", '"F.Cu"')
    path = flip_board.board(tmp_path / "b.kicad_pcb", fp("R1", 60, 60, 0, chip), fp("R1", 90, 60, 0, chip).replace(flip_board.ident("R1"), flip_board.ident("other")))
    _refused(path, [FLIP], "ambiguous_reference", "R1", "2 footprints")


def test_a_footprint_on_no_board_side_is_not_flipped(tmp_path):
    path = Path(two_sided_board.board(tmp_path / "b.kicad_pcb", two_sided_board.fp("R1", "F", 130, 100, two_sided_board.smd(0, 0), layer="In1.Cu")))
    _refused(path, [FLIP], "footprint_side_unknown", "R1", "In1.Cu")


# --------------------------------------------------------------------------- the rest of the call


def test_the_side_it_is_on_is_a_plain_move_so_a_repeated_call_does_not_flip_back(two):
    first = _place(two, [FLIP])
    saved = two.read_bytes()
    second = _place(two, [FLIP])
    assert first["flipped_count"] == 1 and "flipped_count" not in second and second["rotation_kept_count"] == 1, second
    assert two.read_bytes() == saved


def test_one_call_can_add_move_and_flip(two):
    result = _place(two, [FLIP, {"reference": "R2", "x": 80.0, "y": 20.0},
                          {"reference": "R9", "library_id": "Resistor_SMD:R_0603_1608Metric", "x": 20.0, "y": 90.0}], detail=True)
    assert _written(result) and result["placed"] == ["R9"] and result["moved"] == ["R1", "R2"], result
    assert [f["reference"] for f in result["flipped"]] == ["R1"] and result["rotation_kept"] == ["R2"]


def test_kicad_cli_places_the_flipped_footprint_on_the_bottom(two, tmp_path):
    assert _place(two, [{**FLIP, "rotation": 90}])["status"] == "ok"
    row = next(r for r in _kicad_oracle.position_file(two, tmp_path / "pos.csv") if r["Ref"] == "R1")
    ox, oy = _origin(two)
    assert row["Side"] == "bottom" and (float(row["PosX"]), float(row["PosY"])) == pytest.approx((40 + ox, -(40 + oy)))


def test_a_flipped_footprint_no_longer_collides_with_the_side_it_left(tmp_path):
    C = (-3.0, -3.0, 3.0, 3.0)
    parts = [two_sided_board.fp(r, "F", x, 100, two_sided_board.courtyard("F", C), two_sided_board.smd(0, 0)) for r, x in (("R1", 130), ("R2", 160))]
    path = Path(two_sided_board.board(tmp_path / "b.kicad_pcb", *parts))
    ox, oy = _origin(path)
    on_r2 = {"reference": "R1", "x": 160 - ox, "y": 100 - oy}
    assert _place(path, [on_r2])["collisions_count"] == 1
    assert _place(path, [{**on_r2, "side": "back"}])["collisions_count"] == 0
    assert "courtyards_overlap" not in two_sided_board.drc_pairs(str(path))


@pytest.mark.parametrize("stored, refused", [(180, True), (0, False)])
def test_the_cut_out_check_measures_the_flipped_courtyard(two, stored, refused):
    """R1's courtyard reaches 8 mm to one side: right of its position at angle 0, left at 180. Without a rotation the
    flip gives 180 minus the stored angle, and a mirrored part then lies on the other side of its position."""
    root = write_layer.load(two)
    ox, oy = _origin(two)
    slot = (f'(gr_rect (start {ox + 47} {oy + 38}) (end {ox + 49} {oy + 42}) (stroke (width 0.05) (type solid)) (fill no) '
            f'(layer "Edge.Cuts") (uuid "{flip_board.ident("slot")}"))')
    outer = (f'(gr_rect (start {ox} {oy}) (end {ox + 200} {oy + 200}) (stroke (width 0.05) (type solid)) (fill no) '
             f'(layer "Edge.Cuts") (uuid "{flip_board.ident("outline")}"))')
    root.children += [write_layer.parse_string(outer), write_layer.parse_string(slot)]
    footprint = next(n for n in children(root, "footprint") if raw_geometry.reference_of(n) == "R1")
    write_layer.set_number(children(footprint, "at")[0], 2, stored)
    write_layer.save(root, two)
    spec = {"reference": "R1", "x": 45.0, "y": 40.0, "side": "back"}
    if refused:
        _refused(two, [spec], "in_cutout")
    else:
        assert _place(two, [spec])["status"] == "ok"


# --------------------------------------------------------------------------- the self-check


def _tamper(monkeypatch, change: Callable[[Any], None]) -> None:
    """The flip that is written gets ``change``; the trial flip before it stays right."""
    real = footprint_flip.flip
    trial = footprint_flip.flipped_copy

    def copy(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as m:
            m.setattr(footprint_flip, "flip", real)
            return trial(*args, **kwargs)

    def wrong(footprint: Any, *args: Any, **kwargs: Any) -> None:
        real(footprint, *args, **kwargs)
        change(footprint)

    monkeypatch.setattr(footprint_flip, "flipped_copy", copy)
    monkeypatch.setattr(footprint_flip, "flip", wrong)


def _pads(footprint: Any) -> list[Any]:
    return children(footprint, "pad")


CORRUPTIONS = {
    "pad position": (lambda f: write_layer.set_number(children(_pads(f)[0], "at")[0], 1, 2), "pad 1 is at"),
    "pad angle": (lambda f: write_layer.set_number(children(_pads(f)[0], "at")[0], 2, 30), "pad 1 has angle"),
    "pad side": (lambda f: write_layer.set_string(children(_pads(f)[0], "layers")[0], 0, "F.Cu"), "pad 1 is on"),
    "pad inner layer": (lambda f: write_layer.set_string(children(_pads(f)[2], "layers")[0], 1, "In1.Cu"), "pad 3 is on"),
    "pad type": (lambda f: write_layer.set_symbol(_pads(f)[0], 1, "connect"), "of type connect"),
    "footprint angle": (lambda f: write_layer.set_number(children(f, "at")[0], 2, 10), "R1 is at"),
    "pad paste side": (lambda f: write_layer.set_string(children(_pads(f)[0], "layers")[0], 2, "F.Paste"), "pad 1 is on"),
    "pad net": (lambda f: write_layer.set_string(children(_pads(f)[0], "net")[0], 0, "B"), "pad 1 changed its net"),
    "pad number": (lambda f: write_layer.set_string(_pads(f)[0], 0, "7"), "is now pad '7'"),
    "drill offset": (lambda f: write_layer.set_number(_pads(f)[1].find("offset"), 1, 0.1), "pad 2 has its copper at"),
    "pad lost": (lambda f: f.children.remove(_pads(f)[1]), "has 2 pads, had 3"),
    "footprint side": (lambda f: write_layer.set_string(children(f, "layer")[0], 0, "F.Cu"), "R1 is on"),
    "footprint position": (lambda f: write_layer.set_number(children(f, "at")[0], 0, 3), "R1 is at"),
}


@pytest.mark.parametrize("change, word", CORRUPTIONS.values(), ids=list(CORRUPTIONS))
def test_place_footprints_self_check_fires_on_a_wrong_flip(two, monkeypatch, change, word):
    _tamper(monkeypatch, change)
    result = _refused(two, [FLIP], "write_not_verified")
    assert any(word in m for m in result["mismatches"]), result["mismatches"]


def test_place_footprints_self_check_fires_when_another_item_changes(two, monkeypatch):
    real = write_layer.save_pcb

    def save(board: Any, path: Path, **kwargs: Any) -> Path:
        other = next(n for n in children(board._sexp, "footprint") if raw_geometry.reference_of(n) == "R3")
        write_layer.set_number(children(other, "at")[0], 0, 99)
        return real(board, path, **kwargs)

    monkeypatch.setattr(write_layer, "save_pcb", save)
    result = _refused(two, [FLIP], "write_not_verified")
    assert result["mismatches"] == ["footprint:R3"] * len(result["mismatches"])


def test_place_footprints_self_check_fires_when_the_file_is_not_what_was_saved(two, monkeypatch):
    real = write_layer.serialise
    monkeypatch.setattr(write_layer, "serialise", lambda node, **kw: real(node, **kw).replace('"R1"', '"RX"') if node.name == "kicad_pcb" else real(node, **kw))
    _refused(two, [FLIP], "write_not_verified")
