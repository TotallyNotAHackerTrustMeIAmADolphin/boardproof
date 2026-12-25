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

from boardproof import footprint_flip, placement_anchor, raw_geometry, write_layer
from tests._table import pick
from tests import _kicad_oracle, flip_board
from tests.flip_board import children, differences, footprints, fp, pad
from tests.test_placement_toolset import _build_and_get_fns

SCRIPT = Path(__file__).with_name("_pcbnew_flip.py")
USER = ('(39 "User.1" user)', '(41 "User.2" user)')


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
    return kicad(path, {})[0]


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
    assert result["status"] == "ok" and result["flipped_count"] == result["moved_count"] == 21, result
    assert _against(kicad(every_token, None)[1], footprints(write_layer.load(path))) == []
    before, after = (write_layer.load(p) for p in (every_token, path))
    rest = [[write_layer.serialise(c, compact=True) for c in root.children if c.is_atom or c.name != "footprint"] for root in (before, after)]
    assert rest[0] == rest[1]


def test_a_board_in_the_format_of_kicad_7_flips_as_in_kicad(tmp_path, kicad):
    path = flip_board.board(tmp_path / "old.kicad_pcb", *flip_board.legacy(), version=20221018)
    theirs = kicad(path, None)[1]
    result = _place(path, _specs(path))
    assert result["status"] == "ok" and result["flipped_count"] == 1, result
    ours = footprints(write_layer.load(kicad(path, {})[0]))  # both through KiCad's writer, which stores the old tokens in the new form
    assert [d for d in _against(theirs, ours) if not _is_a_field_kicad_adds(d)] == []


def _is_a_field_kicad_adds(difference: str) -> bool:
    """KiCad gives a footprint without a Datasheet or Description field one with a new uuid each time it loads it."""
    return ': (property "Datasheet" ' in difference or ': (property "Description" ' in difference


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


@pytest.mark.parametrize("item, word", pick(UNPROVEN.values(), 26), ids=pick(list(UNPROVEN), 26))
def test_a_token_whose_flip_is_not_proven_refuses_the_footprint_by_name(two, item, word):
    """Put into the file as a tree: kicad-cli need not know the token, the refusal comes first."""
    root = write_layer.load(two)
    footprint = next(n for n in children(root, "footprint") if raw_geometry.reference_of(n) == "R1")
    footprint.children.append(write_layer.parse_string(item.replace("%s", flip_board.ident("odd"))))
    with pytest.raises(footprint_flip.FlipRefused, match=word):
        footprint_flip.flipped_copy(footprint, footprint_flip.Layers.of(root))


@pytest.mark.parametrize("more, words", [
    ({"x": None}, ["R1", "x and y"]),
])
def test_a_side_that_makes_no_sense_is_refused(two, more, words):
    _refused(two, [{**FLIP, **more}], "invalid_spec", "specs[0]", *words)


# --------------------------------------------------------------------------- the rest of the call


def test_kicad_cli_places_the_flipped_footprint_on_the_bottom(two, tmp_path):
    assert _place(two, [{**FLIP, "rotation": 90}])["status"] == "ok"
    row = next(r for r in _kicad_oracle.position_file(two, tmp_path / "pos.csv") if r["Ref"] == "R1")
    ox, oy = _origin(two)
    assert row["Side"] == "bottom" and (float(row["PosX"]), float(row["PosY"])) == pytest.approx((40 + ox, -(40 + oy)))


@pytest.mark.parametrize("stored, refused", [(180, True)])
def test_the_cut_out_check_measures_the_flipped_courtyard(two, stored, refused):
    """R1's courtyard reaches 8 mm to one side: right of its position at angle 0, left at 180. Without a rotation the
    flip gives 180 minus the stored angle, and a mirrored part then lies on the other side of its position."""
    root = write_layer.load(two)
    ox, oy = _origin(two)
    slot = (f'(gr_rect (start {ox + 47} {oy + 38}) (end {ox + 49} {oy + 42}) (stroke (width 0.05) (type solid)) (fill no) '
            f'(layer "Edge.Cuts") (uuid "{flip_board.ident("slot")}"))')
    root.children.append(write_layer.parse_string(slot))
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


@pytest.mark.parametrize("change, word", pick(CORRUPTIONS.values(), 5), ids=pick(list(CORRUPTIONS), 5))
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
