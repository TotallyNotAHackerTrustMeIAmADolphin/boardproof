"""render_board_routing (GitHub issue 635): the routing without the pours. A small board built here; every check reads the
colour of a pixel at a place known from the file's own figures."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from PIL import Image

from boardproof import write_layer
from boardproof.toolsets import diagnostics
from tests import test_courtyard_pad_forms as forms
from tests import test_custom_pad_box as box

FRONT, IN1, BACK, GREY = (200, 52, 52), (127, 200, 127), (77, 127, 196), (150, 150, 150)
WHITE = (255, 255, 255)
INNER = (["4", "'In1.Cu", "signal"], ["6", "'In2.Cu", "signal"])
PX = 10  # pixels per mm at 254 dpi


def _track(a, b, net, layer="F.Cu", width=1.0, kind="segment", mid=None):
    return [kind, ["start", *a], *([["mid", *mid]] if mid else []), ["end", *b], ["width", width], ["layer", f"'{layer}"], ["net", f"'{net}"]]


def _via(at, *more, layers=("F.Cu", "B.Cu"), kind=()):
    return ["via", *kind, ["at", *at], ["size", 2], ["drill", 0.8], *more, ["layers", *(f"'{n}" for n in layers)], ["net", "'V"]]  # a backdrill stands before the (layers)


def _smd(shape, at, *more):
    return ["pad", "'1", "smd", shape, ["at", *at], ["size", 2, 2], ["layers", "'F.Cu", "'F.Mask"], *more, ["net", "'P"]]


ITEMS = [
    _track((5, 5), (15, 5), "LONG_A"), _track((10, 5), (20, 5), "LONG_A"),  # on top of each other from x 10 to 15
    _track((5, 10), (15, 10), "ARC", kind="arc", mid=(10, 15), layer="B.Cu"),
    _via((25, 5), layers=("In1.Cu", "F.Cu"), kind=("blind",)),
    _via((30, 5), layers=("F.Cu", "In1.Cu")),  # a through via is on every layer, whatever it names
    _via((35, 5), ["padstack", ["mode", "front_inner_back"], ["layer", "'Inner", ["size", 1.2]], ["layer", "'B.Cu", ["size", 3]]]),
    _via((35, 12), ["remove_unused_layers", "yes"], ["keep_end_layers", "yes"]),
    ["zone", ["net", "'GND"], ["layer", "'F.Cu"], ["polygon", ["pts", ["xy", 1, 20], ["xy", 39, 20], ["xy", 39, 29], ["xy", 1, 29]]],
     ["filled_polygon", ["layer", "'F.Cu"], ["pts", ["xy", 1, 20], ["xy", 39, 20], ["xy", 39, 29], ["xy", 1, 29]]]],
    ["gr_line", ["start", 1, 18], ["end", 9, 18], ["stroke", ["width", 1], ["type", "solid"]], ["layer", "'B.Cu"]],
]  # fmt: skip
PARTS = [
    box._placed("R1", _smd("rect", (0, 0)), at=(25, 12)),
    box._placed("R2", _smd("roundrect", (0, 0), ["roundrect_rratio", 0], ["chamfer_ratio", 0.8], ["chamfer", "top_left"]), at=(30, 12)),
]


def _save(path: Path, *more) -> Path:
    write_layer.save(box._board(*ITEMS, *more, *PARTS, edge=(0, 0, 40, 30), inner=INNER), path)
    return path


@pytest.fixture(scope="module")
def tool():
    mcp = MCPServer("test")
    diagnostics.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["render_board_routing"]  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def drawn(tool, tmp_path_factory):
    """The board from (2, 1) to (39, 29), so that x and y of a crop differ: all layers in one picture, then one per layer."""
    tmp = tmp_path_factory.mktemp("routing")
    board = _save(tmp / "b.kicad_pcb")
    before = board.read_bytes()
    region = [[2, 1, 39, 29]]
    one = tool(str(board), str(tmp / "one"), regions=region, net_names=False, dpi=254)
    each = tool(str(board), str(tmp / "each"), regions=region, net_names=False, one_picture_per_layer=True, dpi=254)
    assert board.read_bytes() == before
    return one, each


def _at(image: dict, x: float, y: float) -> tuple[int, int, int]:
    with Image.open(image["png"]) as png:
        return png.convert("RGB").getpixel((round((x - 2) * PX), round((y - 1) * PX)))  # type: ignore[return-value]


def _over(colour, alpha, under=WHITE):
    return tuple(round(c * alpha + u * (1 - alpha)) for c, u in zip(colour, under, strict=True))


def _near(found, wanted) -> bool:
    return all(abs(a - b) <= 2 for a, b in zip(found, wanted, strict=True))


def test_two_tracks_on_top_of_each_other_look_darker_and_every_end_has_a_dot(drawn) -> None:
    image = drawn[0]["images"][0]
    once = _over(FRONT, 0.5)
    assert _near(_at(image, 7, 5), once) and _near(_at(image, 18, 5), once)
    assert _near(_at(image, 12.5, 5), _over(FRONT, 0.5, once))
    assert _at(image, 7, 5.8) == WHITE  # half the width is 0.5 mm
    for x in (5, 10, 15, 20):
        assert _near(_at(image, x, 5), tuple(round(v * 0.45) for v in FRONT)), x


def test_an_arc_goes_through_its_middle_point(drawn) -> None:
    image = drawn[0]["images"][0]
    assert _near(_at(image, 10, 15), _over(BACK, 0.5))
    assert _at(image, 10, 10) == WHITE


def test_the_pours_are_not_drawn_and_the_answer_and_the_picture_say_so(drawn) -> None:
    result, image = drawn[0], drawn[0]["images"][0]
    assert _at(image, 20, 25) == WHITE and _at(image, 5, 18) == WHITE
    assert result["status"] == "ok" and result["authoritative"] is False and result["pours_shown"] is False
    assert "NOT shown" in result["note"] and "verify_board" in result["note"]
    assert result["not_drawn_on_board"] == {"zones": 1, "copper_graphics": {"gr_line": 1}}
    assert image["drawn"] == {"segments": 2, "arcs": 1, "vias": 4, "pads": 2}
    assert image["region_px"] == [370, 280] and image["height_px"] == 280 + 2 * 18 + 8  # the strip of two lines lies under the region
    with Image.open(image["png"]) as png:
        assert png.convert("RGB").getpixel((3, 283)) == (255, 248, 205)


def test_a_via_is_drawn_on_the_layers_and_in_the_sizes_kicad_gives_it(drawn) -> None:
    front, in1, in2, back = drawn[1]["images"]
    assert [i["layers"] for i in (front, in1, in2, back)] == [["F.Cu"], ["In1.Cu"], ["In2.Cu"], ["B.Cu"]]
    for image, there in ((front, True), (in1, True), (in2, False), (back, False)):  # the blind one
        assert (_at(image, 24.3, 5) != WHITE) is there
    assert _near(_at(front, 24.3, 5), _over(FRONT, 0.7)) and _near(_at(front, 25.7, 5), _over(IN1, 0.7))  # its two end layers
    assert _at(front, 25, 5) == WHITE  # the hole
    for image in (front, in1, in2, back):
        assert _near(_at(image, 30.7, 5), _over(GREY, 0.3))
    assert [_at(i, 35.8, 5) != WHITE for i in (front, in1, in2, back)] == [True, False, False, True]
    assert [_at(i, 36.3, 5) != WHITE for i in (front, in1, in2, back)] == [False, False, False, True]


def test_a_ring_kicad_may_leave_off_is_only_outlined(drawn) -> None:
    front, in1, _, back = drawn[1]["images"]
    assert _near(_at(front, 35.7, 12), _over(GREY, 0.3)) and _near(_at(back, 35.7, 12), _over(GREY, 0.3))
    assert _at(in1, 35.7, 12) == WHITE and any(_at(in1, 35.7 + k / PX, 12) != WHITE for k in range(5))
    assert drawn[1]["rings_drawn_as_outline"] == 1


def test_a_pad_is_drawn_on_its_layer_and_one_known_by_its_box_is_named(drawn) -> None:
    front, _, _, back = drawn[1]["images"]
    assert _near(_at(front, 25.5, 12.5), _over(FRONT, 0.3)) and _at(back, 25.5, 12.5) == WHITE
    assert _at(front, 29.2, 11.2) != WHITE  # the box, also where the cut corner may be
    assert drawn[0]["pads_drawn_as_box"] == ["R2 pad 1"]


def test_what_cannot_be_read_makes_the_answer_incomplete_and_is_named(tool, tmp_path) -> None:
    no_width = [c for c in _track((5, 17), (9, 17), "N") if not (isinstance(c, list) and c[0] == "width")]
    bad_pad = ["pad", "'7", "smd", "rect", ["at", 0, 0], ["size", 1, 1], ["layers", "'F.Cu", "'In9.Cu"]]
    board = _save(tmp_path / "bad.kicad_pcb", no_width, _via((9, 25), kind=("buried",), layers=("In1.Cu", "In7.Cu")), box._placed("U9", bad_pad, at=(20, 20)))
    result = tool(str(board), str(tmp_path / "out"), dpi=100)
    assert (result["status"], result["ok"], result["code"]) == ("incomplete", False, "items_not_read")
    assert Path(result["images"][0]["png"]).is_file()
    assert [r["item"].split(" (")[0] for r in result["not_read"]] == ["segment", "via", "U9 pad 7"]
    assert "width" in result["not_read"][0]["reason"] and "In7.Cu" in result["not_read"][1]["reason"]


def test_net_names_are_written_and_the_ones_left_out_are_listed(tool, tmp_path) -> None:
    board = _save(tmp_path / "n.kicad_pcb", _track((5, 17), (6, 17), "A_NAME_FAR_TOO_LONG_FOR_A_PICTURE_THIS_NARROW"), _track((20, 17), (30, 17), "\u4e2d"))
    out = str(tmp_path / "out")
    named, plain = (tool(str(board), out, regions=[[4, 1, 32, 18]], net_names=n, dpi=254)["images"][0] for n in (True, False))
    assert named["names_without_room"] == ["A_NAME_FAR_TOO_LONG_FOR_A_PICTURE_THIS_NARROW (F.Cu)"]
    assert named["names_with_missing_characters"] == ["\u4e2d"]
    assert plain["names_without_room"] == []


def test_a_name_lies_on_its_track(tool, tmp_path) -> None:
    board = _save(tmp_path / "n.kicad_pcb")
    pictures = []
    for names in (True, False):
        png = tool(str(board), str(tmp_path / str(names)), regions=[[2, 1, 22, 9]], net_names=names, dpi=254)["images"][0]["png"]
        with Image.open(png) as image:
            pictures.append(image.convert("RGB").crop((0, 0, 200, 80)))
    changed = [(x, y) for x in range(200) for y in range(80) if pictures[0].getpixel((x, y)) != pictures[1].getpixel((x, y))]
    assert changed and all(abs(y - 40) <= 12 and 30 <= x <= 180 for x, y in changed)


def test_the_whole_board_is_the_default_and_a_chosen_layer_is_drawn_alone(tool, tmp_path) -> None:
    result = tool(str(_save(tmp_path / "w.kicad_pcb")), str(tmp_path / "out"), layers=["B.Cu"], dpi=100)
    image = result["images"][0]
    assert image["region_mm"] == [-1, -1, 41, 31] and image["layers"] == ["B.Cu"]
    assert image["drawn"]["segments"] == 0 and image["drawn"]["arcs"] == 1


def test_a_call_that_cannot_be_drawn_is_refused_and_writes_nothing(tool, tmp_path) -> None:
    board, out = str(_save(tmp_path / "r.kicad_pcb")), tmp_path / "out"
    for code, given in {
        "invalid_spec": {"layers": ["F.Cu", "In5.Cu"]}, "region_outside_board": {"regions": [[60, 5, 70, 9]]},
    }.items():
        assert tool(board, str(out), **given)["code"] == code
    assert tool(board, str(out), layers=[])["code"] == "invalid_spec" and tool(board, str(out), dpi=2401)["code"] == "invalid_spec"
    assert tool(str(tmp_path / "none.kicad_pcb"), str(out))["code"] == "file_not_found"
    big, odd = tmp_path / "big.kicad_pcb", tmp_path / "odd.kicad_pcb"
    write_layer.save(box._board(edge=(0, 0, 400, 300)), big)
    assert tool(str(big), str(out), dpi=600)["code"] == "region_too_large"
    write_layer.save(forms._node(["kicad_pcb", ["version", 20241229], ["generator", "'pcbnew"]]), odd)
    assert tool(str(odd), str(out))["code"] == "board_unreadable"
    assert not out.exists()


def test_the_layers_have_the_colours_of_kicads_default_theme() -> None:
    from boardproof.board_routing_view import _colour

    wanted = {"F.Cu": FRONT, "B.Cu": BACK, "In1.Cu": IN1, "In8.Cu": (242, 237, 161), "In12.Cu": (247, 111, 142), "In13.Cu": (167, 165, 198),
              "In17.Cu": (237, 124, 51), "In20.Cu": (167, 165, 198), "In30.Cu": (242, 237, 161)}  # fmt: skip
    assert {name: _colour(name) for name in wanted} == wanted  # common/settings/builtin_color_themes.h


# --- the findings of the first review: what KiCad writes in another form, and what the reader must not guess ------------

FOUR = (["4", "'In1.Cu", "signal"], ["12", "'In5.Cu", "signal"])  # In5: a pale colour
FORMS = [
    _via((5, 5), ["backdrill", ["size", 1.2], ["layers", "'B.Cu", "'In5.Cu"]], layers=("F.Cu", "In1.Cu"), kind=("blind",)),
    _via((10, 5), ["tertiary_drill", ["size", 1.2], ["layers", "'F.Cu", "'In1.Cu"]], layers=("In5.Cu", "B.Cu"), kind=("micro",)),
    _via((15, 5), ["padstack", ["mode", "custom"], ["layer", "'In1.Cu", ["size", 1.2]], ["layer", "'B.Cu", ["size", 3]]]),
    _via((20, 5), ["start_end_only", "yes"], ["zone_layer_connections", "'In1.Cu"]),
    [c for c in _track((5, 10), (15, 10), "MASKED") if not (isinstance(c, list) and c[0] == "layer")] + [["layers", "'F.Cu", "'F.Mask"]],
    _track((5, 14), (15, 14), "PALE", layer="In5.Cu"),
    ["gr_text", "'edge", ["at", 20, 20], ["layer", "'Edge.Cuts"], ["effects", ["font", ["size", 1, 1], ["thickness", 0.1]]]],
    box._placed("J1", ["pad", "'1", "smd", "rect", ["at", 0, 0], ["size", 2, 2], ["layers", "'F&B.Cu"], ["remove_unused_layers", "yes"], ["net", "'P"]],
                ["fp_line", ["start", 0, 5], ["end", 3, 5], ["stroke", ["width", 0.5], ["type", "solid"]], ["layer", "'F.Cu"]],
                ["zone", ["net", "'GND"], ["layer", "'B.Cu"], ["polygon", ["pts", ["xy", 1, 20], ["xy", 9, 20], ["xy", 9, 29]]]], at=(25, 10)),
    box._placed("J2", ["pad", "'1", "thru_hole", "oval", ["at", 0, 0], ["size", 5, 3], ["drill", "oval", 3, 1], ["layers", "'*.Cu"], ["net", "'Q"]], at=(32, 10)),
]  # fmt: skip


@pytest.fixture(scope="module")
def other(tool, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("forms")
    write_layer.save(box._board(*FORMS, edge=(0, 0, 40, 30), inner=FOUR), tmp / "f.kicad_pcb")
    return [tool(str(tmp / "f.kicad_pcb"), str(tmp), regions=[[2, 1, 41, 31]], net_names=False, one_picture_per_layer=k, dpi=254) for k in (False, True)]


def _there(result: dict, x: float, y: float) -> list[bool]:
    return [_at(i, x, y) != WHITE for i in result["images"]]


def test_a_backdrill_does_not_move_a_via_to_its_own_layers(other) -> None:
    assert other[1]["status"] == "ok"
    assert _there(other[1], 5.7, 5) == [True, True, False, False]  # F, In1, In5, B
    assert _there(other[1], 10.7, 5) == [False, False, True, True]


def test_a_custom_via_padstack_and_the_rings_kept_by_a_zone(other) -> None:
    assert _there(other[1], 15.8, 5) == [True, False, True, True] and _there(other[1], 16.3, 5) == [False, False, False, True]
    assert _there(other[1], 20.7, 5) == [True, True, False, True] and other[1]["rings_drawn_as_outline"] == 1  # no smd pad among them


def test_a_track_with_a_mask_opening_and_one_on_a_pale_layer_are_drawn(other) -> None:
    front, _, in5, _ = other[1]["images"]
    assert _near(_at(front, 10, 10), _over(FRONT, 0.5))
    assert any(_near(_at(in5, 10, 14.3 + k / PX), tuple(round(v * 0.75) for v in (167, 165, 198))) for k in range(4))


def test_a_pad_on_both_outer_layers_has_both_colours_and_an_oval_hole_is_oval(other) -> None:
    image = other[0]["images"][0]
    assert _near(_at(image, 24.5, 10.5), _over(FRONT, 0.3)) and _near(_at(image, 25.5, 10.5), _over(BACK, 0.3))
    assert _at(image, 33.1, 10) == WHITE and _at(image, 32, 10.9) != WHITE


def test_the_outline_is_drawn_and_copper_inside_a_footprint_is_counted(other) -> None:
    result = other[0]
    assert any(sum(_at(result["images"][0], 40 + k / PX, 15)) < 500 for k in (-1, 0, 1))
    assert result["not_drawn_on_board"] == {"zones": 1, "copper_graphics": {"fp_line": 1}}
    assert len(result["outline_problems"]) == 1 and "gr_text" in result["outline_problems"][0]


def _read(*nodes):
    from boardproof.board_routing_view import read_board

    return read_board(box._board(*nodes, edge=(0, 0, 40, 30), inner=FOUR))


@pytest.mark.parametrize(("node", "reason"), [
    (_track((5, 5), (5, 5), "O", kind="arc", mid=(9, 5)), "three points along an arc"),  # KiCad: a full circle
    (_track((5, 5), (9, 5), "O", kind="arc", mid=(12, 5)), "three points along an arc"),
    (_track((5, 5), (9, 5), "O", kind="arc", mid=(5, 5)), "three points along an arc"),
    ([*_track((5, 5), (9, 5), "O"), ["net", "'Q"]], "a repeated net"),
    (["module", *box._placed("M1", _smd("rect", (0, 0)))[1:]], "not a token this view knows"),
    (_track((5, 5), (9, 5), "O") + [["taper", 1]], "a taper"),
    (_via((5, 5), ["taper", 1]), "a taper"),
    (_via((5, 5), kind=("skip",)), "unknown type"),
    (_via((5, 5), ["padstack", ["mode", "other"]]), "padstack"),
    (box._placed("F1", ["fp_new", ["layer", "'F.Cu"]]), "fp_new"),
], ids=["closed arc", "arc back on itself", "arc middle on an end", "two nets", "module", "track token", "via token", "via type", "padstack", "footprint token"])  # fmt: skip
def test_what_the_reader_does_not_know_is_named_and_not_guessed(node, reason) -> None:
    board = _read(node)
    assert len(board.not_read) == 1 and reason in board.not_read[0]["reason"]
    assert not board.tracks and not board.copper and not board.graphics


def test_the_lists_are_complete_and_the_strip_says_what_is_missing(tool, tmp_path) -> None:
    no_drill = [[c for c in _via((1 + k, 25)) if not (isinstance(c, list) and c[0] == "drill")] for k in range(30)]
    short = [_track((1 + k, 20), (1 + k, 20.2), f"NET_NUMBER_{k}", width=0.1) for k in range(30)]
    region = {"regions": [[0, 19.5, 40, 21]], "dpi": 100}
    strips = []
    for name, more in (("ok", ()), ("bad", no_drill)):
        write_layer.save(box._board(*short, *more, edge=(0, 0, 40, 30)), tmp_path / f"{name}.kicad_pcb")
        result = tool(str(tmp_path / f"{name}.kicad_pcb"), str(tmp_path), **region)
        with Image.open(result["images"][0]["png"]) as png:
            top = result["images"][0]["region_px"][1]
            strips.append([[x for x in range(480) for y in range(top + 4 + 18 * r, top + 22 + 18 * r) if sum(png.getpixel((x, y))) < 200] for r in (0, 1)])
    assert len(result["not_read"]) == 30
    assert result["images"][0]["names_without_room_truncated"] is True
    full = tool(str(tmp_path / "bad.kicad_pcb"), str(tmp_path), detail=True, **region)["images"][0]
    assert len(full["names_without_room"]) == full["names_without_room_count"] > 20
    assert max(strips[0][0]) > 300  # the warning runs over the strip
    assert max(strips[1][1]) > max(strips[0][1]) + 80  # "30 item(s) could not be read" after the legend


def test_a_net_that_only_shows_the_edge_of_its_copper_is_listed(tool, tmp_path) -> None:
    board = str(_save(tmp_path / "e.kicad_pcb"))
    regions = [[6, 5.2, 14, 9], [25.3, 12.3, 27, 15]]
    track, pad = tool(board, str(tmp_path), regions=regions, dpi=254)["images"]
    assert track["names_without_room"] == ["LONG_A (F.Cu)"] and pad["names_without_room"] == ["P"]


def test_a_net_whose_track_only_shows_its_edge_is_named_at_its_pad(tool, tmp_path) -> None:
    pad = ["pad", "'1", "smd", "rect", ["at", 0, 0], ["size", 2, 2], ["layers", "'F.Cu"], ["net", "'X"]]
    path = tmp_path / "x.kicad_pcb"
    write_layer.save(box._board(_track((5, 5), (15, 5), "X"), box._placed("R1", pad, at=(10, 12))), path)
    images = [tool(str(path), str(tmp_path), regions=[[4, 5.2, 24, 19]], net_names=n, dpi=254)["images"][0] for n in (True, False)]
    assert images[0]["names_without_room"] == []
    crops = []
    for image in images:
        with Image.open(image["png"]) as png:
            crops.append(png.convert("RGB").crop((40, 35, 80, 78)))  # round the pad at pixel (60, 68)
    assert crops[0].tobytes() != crops[1].tobytes()


def test_a_hidden_text_of_a_footprint_is_no_copper() -> None:
    hidden = ["effects", ["font", ["size", 1, 1], ["thickness", 0.1]], ["hide", "yes"]]
    texts = [["fp_text", "user", "'x", ["at", 0, 0], ["layer", "'F.Cu"], hidden], ["property", "'Note", "'x", ["at", 0, 0], ["layer", "'F.Cu"], hidden]]
    assert _read(box._placed("T1", *texts)).graphics == []
    assert [k for k, _ in _read(["gr_text", "'x", ["at", 5, 5], ["layer", "'F.Cu"], hidden]).graphics] == ["gr_text"]  # KiCad shows this one


def test_a_name_is_shown_as_kicad_shows_it_and_pictures_without_names_have_their_own_file(tool, tmp_path) -> None:
    from boardproof.board_routing_view import _unescaped

    assert _unescaped("/VPP{slash}MCLR{odd}") == "/VPP/MCLR{odd}"
    board = str(_save(tmp_path / "s.kicad_pcb"))
    named, plain = (tool(board, str(tmp_path), net_names=n, dpi=50)["images"][0]["png"] for n in (True, False))
    assert named != plain


# --- tiles and the resolution (issue 690) ---


def _covered(boxes, x: float, y: float) -> bool:
    return any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes)


def test_the_tiles_cover_the_whole_board_and_each_is_listed(tool, tmp_path) -> None:
    board = _save(tmp_path / "t.kicad_pcb", _track((38, 28), (55, 28), "OUT"))  # copper beyond the outline is part of the board
    before = board.read_bytes()
    result = tool(str(board), str(tmp_path / "out"), tile_mm=[20, 12], tile_overlap_mm=3, dpi=100)
    tiles, images = result["tiles"], result["images"]
    assert (result["status"], result["board_box_mm"], tiles["covers_mm"]) == ("ok", [0, 0, 55.5, 30], [-1, -1, 56.5, 31])
    assert (tiles["columns"], tiles["rows"], tiles["count"], tiles["drawn"], tiles["pictures"], tiles["not_drawn"]) == (4, 4, 16, 16, 16, [])
    assert tiles["tile_mm"] == [20, 12] and tiles["overlap_mm"][0] == pytest.approx(7.5) and tiles["overlap_mm"][1] == pytest.approx(16 / 3, abs=1e-3)
    boxes = [i["region_mm"] for i in images]
    assert [i["tile"] for i in images[:5]] == ["r1c1", "r1c2", "r1c3", "r1c4", "r2c1"] and len({i["png"] for i in images}) == 16
    assert boxes[0][:2] == [-1, -1] and boxes[-1][2:] == [56.5, 31]
    assert all(_covered(boxes, -1 + 57.5 * i / 200, -1 + 32 * k / 100) for i in range(201) for k in range(101))
    assert all(Path(i["png"]).is_file() and set(i) == {"tile", "png", "region_mm", "drawn", "names_without_room_count"} for i in images)
    assert board.read_bytes() == before


def test_one_tile_is_enough_for_a_small_board_and_layers_multiply_the_pictures(tool, tmp_path) -> None:
    result = tool(str(_save(tmp_path / "s.kicad_pcb")), str(tmp_path / "out"), tile_mm=100, one_picture_per_layer=True, layers=["F.Cu", "B.Cu"], net_names=False)
    assert result["tiles"]["count"] == 1 and result["tiles"]["overlap_mm"] == [None, None] and result["tiles"]["tile_mm"] == [42, 32]
    assert [i["layers"] for i in result["images"]] == [["F.Cu"], ["B.Cu"]] and result["tiles"]["pictures"] == 2
    assert result["dpi"] == int(2000 * 25.4 / 42)


@pytest.mark.parametrize("fails", ["draw", "write"])
def test_a_tile_that_is_missing_is_named_and_the_others_are_drawn(tool, tmp_path, monkeypatch, fails) -> None:
    from boardproof import board_routing_view as view

    board, out, real = _save(tmp_path / "m.kicad_pcb"), tmp_path / "out", view._picture

    def picture(board, box, *more):
        if box[0] > 0:
            raise MemoryError("too big")
        return real(board, box, *more)

    if fails == "draw":
        monkeypatch.setattr(view, "_picture", picture)
    else:
        name = view._file_name("m", (19.0, -1.0, 41.0, 31.0), ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], True, True, 100)
        (out / name).mkdir(parents=True)  # a folder stands where the picture goes
    result = tool(str(board), str(out), tile_mm=[22, 40], dpi=100)
    [missing] = result["tiles"]["not_drawn"]
    assert (result["status"], result["ok"], result["code"]) == ("incomplete", False, "tiles_not_drawn") and "1 tile(s)" in result["reason"]
    assert missing["tile"] == "r1c2" and missing["region_mm"] == [19, -1, 41, 31] and missing["reason"]
    assert [i["tile"] for i in result["images"]] == ["r1c1"] and result["tiles"]["drawn"] == 1 and result["tiles"]["count"] == 2


def test_tiles_that_cannot_be_laid_are_refused(tool, tmp_path) -> None:
    board, out = str(_save(tmp_path / "r.kicad_pcb")), tmp_path / "out"
    for given in ({"tile_mm": 0.5}, {"tile_mm": [10]}, {"tile_mm": True}, {"tile_mm": 10, "tile_overlap_mm": 10}, {"tile_mm": 10, "tile_overlap_mm": -1},
                  {"tile_overlap_mm": 2}, {"tile_mm": 10, "regions": [[0, 0, 5, 5]]}):
        assert tool(board, str(out), **given)["code"] == "invalid_spec", given
    assert tool(board, str(out), tile_mm=1, tile_overlap_mm=0.99)["code"] == "too_many_tiles"
    big = tmp_path / "big.kicad_pcb"
    write_layer.save(box._board(edge=(0, 0, 200, 200)), big)
    assert tool(str(big), str(out), tile_mm=100, dpi=2400)["code"] == "region_too_large"
    assert not out.exists()


def test_auto_follows_the_size_of_the_region_and_the_default_stays(tool, tmp_path) -> None:
    board = str(_save(tmp_path / "d.kicad_pcb"))
    plain = tool(board, str(tmp_path / "a"), regions=[[0, 0, 36, 30]])
    assert plain["dpi"] == 300 and plain["images"][0]["region_px"] == [425, 354] and "tiles" not in plain and "dpi" not in plain["images"][0]
    auto = tool(board, str(tmp_path / "b"), regions=[[0, 0, 36, 30], [4, 4, 8, 6]], dpi="auto", net_names=False)
    assert auto["dpi"] == "auto" and [i["dpi"] for i in auto["images"]] == [1411, 2400]
    assert auto["images"][0]["region_px"][0] == pytest.approx(2000, abs=2)
    tight = tool(board, str(tmp_path / "c"), regions=[[4, 4, 8, 6]])  # 47 x 24 px: no room for a name
    assert tight["images"][0]["names_without_room_count"] and "auto" in tight["dpi_hint"] and "dpi_hint" not in auto


def test_a_tile_of_the_size_of_the_board_is_one_tile_despite_float_noise() -> None:
    from boardproof.board_routing_view import _spread

    for low, high in ((90.3, 138.655), (0.1, 0.7), (101.6 - 1, 149.955 - 1.6), (-1.0, 2000.0)):
        for size in (high - low, round(high - low, 4), high - low - 1e-13, high - low - 1e-7):
            assert _spread(low, high, size, 0.05) == (1, 0.0), (low, high, size)
    assert _spread(0, 2000, 1999.999998, 2)[0] == 2


@pytest.mark.asyncio
async def test_dpi_takes_a_number_as_text_as_before_and_auto(tmp_path) -> None:
    mcp = MCPServer("t")
    diagnostics.build(mcp)
    board = str(_save(tmp_path / "n.kicad_pcb"))
    for dpi, width in (("300", 118), (300, 118), ("auto", 945)):  # 10 mm at the highest, 2400
        out = tmp_path / str(dpi)
        await mcp.call_tool("render_board_routing", {"pcb_path": board, "output_dir": str(out), "regions": [[0, 0, 10, 10]], "dpi": dpi, "net_names": False})
        [png] = out.glob("*.png")
        with Image.open(png) as picture:
            assert abs(max(480, width) - picture.width) <= 1, dpi


def test_a_wrong_dpi_is_refused_with_both_forms(tool, tmp_path) -> None:
    refused = tool(str(_save(tmp_path / "x.kicad_pcb")), str(tmp_path / "out"), dpi="fine")
    assert refused["code"] == "invalid_spec" and '"auto"' in refused["reason"]
