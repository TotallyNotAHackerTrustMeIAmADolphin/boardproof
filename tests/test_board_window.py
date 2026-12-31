"""Issue 383: query_board_window lists the nets, track segments, arcs, vias and pads inside a rectangle.

Board: KiCad's StickHub demo, read in place (never written). Every expected coordinate below was read from the raw
tokens of that file: D4 (at 150.4 96.75 -90), its pad "1" (at -0.45 0 270) (size 0.4 0.6) on F.Cu; C36 on the back,
(at 151.392893 88.342893 45), its pad "1" (at -0.675 0 45) on B.Cu; the arc (start 152.494224 93.454224)
(mid 152.927769 94.10307) (end 153.08001 94.868437) (width 0.6) on F.Cu; the via (at 157.25 102.45) (size 0.5);
the segment (start 143.69 85.34) (end 143.81 85.22) (width 0.15) on F.Cu.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.sexp import parse_string as parse_sexp

from boardproof import board_window, raw_geometry, write_layer
from boardproof.board_window import query_board_window
from boardproof.toolsets import routing


@pytest.fixture()
def stickhub(kicad_demos_dir: Path) -> Path:
    return kicad_demos_dir / "stickhub" / "StickHub.kicad_pcb"


def _one(pcb: Path, layers: list[str], x0: float, y0: float, x1: float, y1: float) -> dict:
    out = query_board_window(str(pcb), [{"layers": layers, "x_min": x0, "y_min": y0, "x_max": x1, "y_max": y1}], detail=True)
    assert out["status"] == "listed", out
    return out["windows"][0]


def _of(window: dict, kind: str) -> list[dict]:
    return [i for i in window["items"] if i["kind"] == kind]


def test_rotated_front_pad_counts_by_its_rotated_outline(stickhub: Path) -> None:
    # page centre: x = 150.4 - 0 , y = 96.75 + (-0.45) -> (150.4, 96.3); turned 270 the 0.4 x 0.6 pad spans x +-0.3
    win = _one(stickhub, ["F.Cu"], 150.65, 96.25, 150.8, 96.35)
    pads = [p for p in _of(win, "pad") if p["reference"] == "D4"]
    assert [p["number"] for p in pads] == ["1"]
    assert pads[0]["at"] == pytest.approx([150.4, 96.3])


def test_back_side_rotated_pad_and_layer_filter(stickhub: Path) -> None:
    # 151.392893 + (-0.675) cos 45 = 150.915596 ; 88.342893 - (-0.675) sin 45 = 88.820190
    box = (150.905, 88.81, 150.925, 88.83)
    win = _one(stickhub, ["B.Cu"], *box)
    pads = [p for p in _of(win, "pad") if p["reference"] == "C36"]
    assert [p["number"] for p in pads] == ["1"] and pads[0]["at"] == pytest.approx([150.915596, 88.820190], abs=1e-6)
    assert pads[0]["net"] in win["nets"]
    front = _one(stickhub, ["F.Cu"], *box)
    assert not [p for p in _of(front, "pad") if p["reference"] == "C36"]


def test_arc_crossing_the_window_counts_though_both_ends_lie_outside(stickhub: Path) -> None:
    win = _one(stickhub, ["F.Cu"], 152.9, 94.08, 152.95, 94.13)
    arcs = [a for a in _of(win, "arc") if a["start"] == [152.494224, 93.454224]]
    assert len(arcs) == 1 and arcs[0]["end"] == [153.08001, 94.868437] and arcs[0]["mid"] == [152.927769, 94.10307]


def test_arc_bulge_counts_where_its_chord_would_miss(stickhub: Path) -> None:
    # raw (start 153.689967 95.798661) (mid 153.826984 96.487491) (end 154.217175 97.071453) (width 0.15) on F.Cu:
    # the mid lies 0.137 mm off the start-end chord, more than half the width
    win = _one(stickhub, ["F.Cu"], 153.825, 96.485, 153.829, 96.489)
    assert [a["mid"] for a in _of(win, "arc")] == [[153.826984, 96.487491]]


def test_segment_and_via_that_only_cross_the_window_edge(stickhub: Path) -> None:
    seg = _one(stickhub, ["F.Cu"], 143.70, 85.20, 143.76, 85.30)  # the centreline crosses, both ends outside
    assert [s for s in _of(seg, "segment") if s["start"] == [143.69, 85.34] and s["end"] == [143.81, 85.22]]
    # 0.06 mm beside the centreline (normal (1, 1)/sqrt 2 from its middle 143.75 85.28): inside the 0.15 mm copper
    side = _one(stickhub, ["F.Cu"], 143.79, 85.32, 143.795, 85.325)
    assert [s["uuid"] for s in _of(side, "segment")] == ["00a04fe8-6f8f-4077-864c-7740ef9cf243"]
    via = _one(stickhub, ["B.Cu"], 157.45, 102.40, 157.60, 102.50)  # the 0.5 mm via reaches x 157.5
    assert [v["at"] for v in _of(via, "via")] == [[157.25, 102.45]]
    beside = _one(stickhub, ["B.Cu"], 157.51, 102.40, 157.60, 102.50)
    assert not _of(beside, "via")


def test_several_windows_in_one_call_and_cap(stickhub: Path) -> None:
    out = query_board_window(str(stickhub), [
        {"layers": ["F.Cu"], "x_min": 150.65, "y_min": 96.25, "x_max": 150.8, "y_max": 96.35},
        {"layers": ["F.Cu", "B.Cu"], "x_min": 0, "y_min": 0, "x_max": 400, "y_max": 400},
    ])
    assert out["status"] == "listed" and len(out["windows"]) == 2
    big = out["windows"][1]
    assert big["items_truncated"] is True and len(big["items"]) == 50 and big["items_count"] > 50
    assert out["frame"] == "page"


@pytest.mark.parametrize("windows", [
    [{"layers": ["X.Cu"], "x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}],
    [{"layers": [], "x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}],
    [{"layers": ["F.Cu"], "x_min": 2, "y_min": 0, "x_max": 1, "y_max": 1}],
    [{"layers": ["F.Cu"], "x_min": 0, "y_min": 0}],
])
def test_bad_window_is_an_error_not_an_empty_list(stickhub: Path, windows: list) -> None:
    out = query_board_window(str(stickhub), windows)
    assert out["status"] == "error" and "windows" not in out and out["reason"]


def test_unreadable_board_is_an_error_not_an_empty_list(tmp_path: Path) -> None:
    bad = tmp_path / "not_a_board.txt"
    bad.write_text("(this is not a board", encoding="utf-8")
    for path in (bad, tmp_path / "missing.kicad_pcb"):
        out = query_board_window(str(path), [{"layers": ["F.Cu"], "x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}])
        assert out["status"] == "error" and "windows" not in out and out["reason"]


# --- review of 51b7d49 (issue 383): frame direction, unreadable layers, footprint (at), padstack and custom boxes ---

_BOX = [{"layers": ["F.Cu"], "x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}]


@pytest.fixture()
def edited(stickhub: Path, monkeypatch):
    """The board as query_board_window reads it, with one node changed in the parsed tree; no file is written
    (a variant KiCad could not load would fail write_layer.save's kicad-cli check)."""

    def make(edit) -> Path:
        root = write_layer.load(stickhub)
        edit(root)
        monkeypatch.setattr(board_window.write_layer, "load", lambda path: root)
        return stickhub

    return make


def _first(root, name):
    return next(c for c in root.children if not c.is_atom and c.name == name)


def _footprint(root, ref: str):
    return next(f for f in root.children if not f.is_atom and f.name == "footprint" and raw_geometry.reference_of(f) == ref)


def _set_pad_layers(root, names: tuple[str, ...]) -> None:
    pad = next(p for p in _footprint(root, "C36").children if not p.is_atom and p.name == "pad" and p.children[0].value == "1")
    old = pad.find("layers")
    pad.children[pad.children.index(old)] = parse_sexp("(layers " + " ".join(f'"{n}"' for n in names) + ")")


def test_tool_text_says_subtract_origin_for_the_local_frame() -> None:
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("t")
    routing.build(mcp)
    text = {t.name: t.description for t in mcp._tool_manager.list_tools()}["query_board_window"]  # type: ignore[attr-defined]
    assert "subtract the origin_mm" in text and "add the origin_mm" not in text
    assert "page = local + origin_mm" in " ".join(routing._TRACE_FRAME_RULE.split())  # the direction the text inverts


@pytest.mark.parametrize("layer", [None, "In5.Cu"])
@pytest.mark.parametrize("kind", ["segment", "arc"])
def test_track_without_a_board_copper_layer_is_an_error(edited, kind: str, layer) -> None:
    def edit(root):
        node = _first(root, kind)
        old = node.find("layer")
        if layer is None:
            node.children.remove(old)
        else:
            node.children[node.children.index(old)] = parse_sexp(f'(layer "{layer}")')

    out = query_board_window(str(edited(edit)), _BOX)
    assert out["status"] == "error" and "layer" in out["reason"], out


@pytest.mark.parametrize("layers", [(), ("In5.Cu",)])
def test_pad_without_a_board_copper_layer_is_an_error(edited, layers) -> None:
    out = query_board_window(str(edited(lambda r: _set_pad_layers(r, layers))), _BOX)
    assert out["status"] == "error" and "C36" in out["reason"], out


def test_pad_on_mask_only_stays_out_without_error(edited) -> None:
    pcb = edited(lambda r: _set_pad_layers(r, ("B.Mask", "B.Paste")))
    win = _one(pcb, ["B.Cu", "F.Cu"], 150.905, 88.81, 150.925, 88.83)
    assert not [p for p in _of(win, "pad") if p["reference"] == "C36"]


def test_footprint_without_its_own_at_is_an_error_not_its_pad_at(stickhub: Path) -> None:
    fp = _footprint(write_layer.load(stickhub), "C36")
    fp.children.remove(fp.find("at"))
    with pytest.raises(raw_geometry.RawGeometryError):
        raw_geometry.at_of(fp, "footprint C36")


def _stub_pad(text: str) -> raw_geometry.PadGeometry:
    return raw_geometry.read_pad(parse_sexp(text), (0.0, 0.0), 0.0, "stub", (("F.Cu", ""), ("In1.Cu", ""), ("B.Cu", "")))


def _span(poly: list) -> tuple[float, float, float, float]:
    return (min(p[0] for p in poly), min(p[1] for p in poly), max(p[0] for p in poly), max(p[1] for p in poly))


def test_padstack_pad_counts_by_the_copper_of_its_largest_layer() -> None:
    pad = _stub_pad('(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") '
                    '(padstack (mode custom) (layer "In1.Cu" (shape circle) (size 1 1)) (layer "B.Cu" (shape circle) (size 3 2))))')
    assert _span(raw_geometry.pad_ring(pad)) == pytest.approx((-1.5, -1.5, 1.5, 1.5))  # a circle's diameter is size x


def test_custom_pad_counts_by_anchor_and_primitives_together() -> None:
    pad = _stub_pad('(pad "1" smd custom (at 0 0) (size 2 2) (layers "F.Cu") '
                    '(primitives (gr_line (start 0 0) (end 3 0) (width 0.2))))')
    assert _span(raw_geometry.pad_ring(pad)) == pytest.approx((-1.0, -1.0, 3.1, 1.0))


def test_shared_helpers_are_public():
    """Issue 385: board_window and track_merge reuse these helpers by their public names."""
    from boardproof import dangling_copper, net_groups, track_edit

    for module, name in ((net_groups, "pairs_per_net"), (dangling_copper, "net_of_uuids"), (track_edit, "xy"), (track_edit, "uuid"), (track_edit, "layer"), (track_edit, "frame")):
        assert callable(getattr(module, name)), name
        assert not hasattr(module, "_" + name), name


# --- issue 863: the board's own layer names, and a window without layers ---


def _named(own: dict[str, str]):
    """Give the rows of the (layers ...) table the board's own names ``{KiCad name: own name}``."""

    def edit(root):
        table = raw_geometry.child(root, "layers")
        for i, row in enumerate(table.children):
            name = str(row.values[0])
            if name in own:
                table.children[i] = parse_sexp(f'({row.name} "{name}" {row.values[1]} "{own[name]}")')

    return edit


_C36 = {"x_min": 150.905, "y_min": 88.81, "x_max": 150.925, "y_max": 88.83}  # pad 1 of C36, on B.Cu only


def _ask(pcb: Path, **window) -> dict:
    return query_board_window(str(pcb), [{**_C36, **window}], detail=True)


def test_the_boards_own_layer_names_are_taken(edited) -> None:
    pcb = edited(_named({"F.Cu": "top_layer", "B.Cu": "bottom_layer"}))
    out = _ask(pcb, layers=["bottom_layer", "B.Cu", "top_layer"])
    assert out["status"] == "listed", out
    win = out["windows"][0]
    assert win["layers"] == ["B.Cu", "F.Cu"] and "layers_note" not in win
    assert [p["number"] for p in _of(win, "pad") if p["reference"] == "C36"] == ["1"]
    assert not [p for p in _of(_ask(pcb, layers=["top_layer"])["windows"][0], "pad") if p["reference"] == "C36"]


def test_without_layers_all_copper_layers_are_taken_and_named(stickhub: Path) -> None:
    win = _ask(stickhub)["windows"][0]
    assert win["layers"] == ["F.Cu", "B.Cu"] and "all copper layers" in win["layers_note"]
    assert [p for p in _of(win, "pad") if p["reference"] == "C36"]


def test_an_unknown_name_is_refused_with_the_names_that_work(edited) -> None:
    out = _ask(edited(_named({"F.Cu": "top_layer"})), layers=["Top_Layer"])
    assert out["status"] == "error" and "windows" not in out
    for word in ("'Top_Layer'", "F.Cu", "top_layer", "B.Cu"):
        assert word in out["reason"], out


@pytest.mark.parametrize(("own", "asked"), [
    ({"F.Cu": "B.Cu"}, "B.Cu"),  # the own name of one copper layer is the KiCad name of the other
    ({"F.Cu": "F.SilkS"}, "F.SilkS"),  # ... of a layer of the table that is not copper
    ({"B.Cu": "In1.Cu"}, "In1.Cu"),  # ... of a copper layer this board does not have
    ({"F.SilkS": "F.Cu"}, "F.Cu"),  # another layer's own name is this copper name
    ({"F.Cu": "sig", "B.Cu": "sig"}, "sig"),  # two rows share an own name
])
def test_a_name_that_could_mean_two_layers_is_refused_by_name(edited, own: dict, asked: str) -> None:
    out = _ask(edited(_named(own)), layers=[asked])
    assert out["status"] == "error" and "windows" not in out, out
    assert f"'{asked}'" in out["reason"] and "not guessed" in out["reason"], out


def test_names_that_clash_do_not_stop_the_other_layer_or_a_window_without_layers(edited) -> None:
    pcb = edited(_named({"F.Cu": "B.Cu"}))
    assert _ask(pcb, layers=["F.Cu"])["windows"][0]["layers"] == ["F.Cu"]
    assert _ask(pcb)["windows"][0]["layers"] == ["F.Cu", "B.Cu"]


@pytest.mark.parametrize("window", [{"layers": None}, {"layers": []}, {"layer": ["F.Cu"]}])
def test_only_a_missing_key_means_all_layers(stickhub: Path, window: dict) -> None:
    out = _ask(stickhub, **window)
    assert out["status"] == "error" and "windows" not in out, out


@pytest.mark.parametrize("name", ["F.Mask", "Edge.Cuts", "F.Silkscreen", "Dwgs.User", "In40.Cu", "Inner1.Cu", "F&B.Cu", "*.Mask"])
def test_an_own_name_that_kicad_uses_for_a_layer_without_a_row_is_refused(edited, name: str) -> None:
    def edit(root):
        _named({"F.Cu": name})(root)
        table = raw_geometry.child(root, "layers")
        table.children[:] = [r for r in table.children if r.is_atom or str(r.values[0]).endswith(".Cu")]

    out = query_board_window(str(edited(edit)), [{**_C36, "layers": [name]}])
    assert out["status"] == "error" and "not guessed" in out["reason"], out


@pytest.mark.parametrize("name", ["F.SilkS", "silk top"])
def test_a_layer_that_is_not_copper_is_refused(edited, name: str) -> None:
    out = _ask(edited(_named({"F.SilkS": "silk top"})), layers=[name])
    assert out["status"] == "error" and "windows" not in out and "unknown" in out["reason"], out


def test_the_names_that_work_leave_out_a_name_that_clashes(edited) -> None:
    out = _ask(edited(_named({"F.Cu": "B.Cu"})), layers=["nope"])
    assert out["reason"].endswith("names that work: ['F.Cu']"), out


def test_an_own_name_in_cu_that_kicad_does_not_use_is_taken(edited) -> None:
    pcb = edited(_named({"F.Cu": "Top.Cu", "B.Cu": "GND.Cu"}))
    assert _ask(pcb, layers=["Top.Cu", "GND.Cu"])["windows"][0]["layers"] == ["F.Cu", "B.Cu"]


def test_a_display_name_on_its_own_row_is_one_layer(edited) -> None:
    out = _ask(edited(_named({"F.SilkS": "F.Silkscreen"})), layers=["F.Silkscreen"])
    assert "unknown" in out["reason"] and "not guessed" not in out["reason"], out
