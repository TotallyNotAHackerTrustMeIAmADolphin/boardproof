"""The Eurocircuits class a board reaches (issue 477): the five boards of the reopened issue, one refusal per
kind that is not read, and the class limits. Every board is saved by the write layer, so kicad-cli loads it."""

from __future__ import annotations

import json

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, verify_board, write_layer
from boardproof.manufacturing_profiles.eurocircuits_class import derive_eurocircuits_class
from boardproof.toolsets import verification
from tests.test_silk_overlap import _uid

_LAYERS = (
    '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (9 "F.Adhes" user) (11 "B.Adhes" user) (13 "F.Paste" user)'
    ' (15 "B.Paste" user) (5 "F.SilkS" user) (7 "B.SilkS" user) (1 "F.Mask" user) (3 "B.Mask" user)'
    ' (17 "Dwgs.User" user) (25 "Edge.Cuts" user) (27 "Margin" user) (31 "F.CrtYd" user) (29 "B.CrtYd" user)'
    ' (35 "F.Fab" user) (33 "B.Fab" user))'
)


def _seg(a, b, w=0.3, net="A", layer="F.Cu", extra=""):
    return (f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {w}) (layer "{layer}") (net "{net}")'
            f' (uuid "{_uid(f"seg{a}{b}{w}{layer}")}"){extra})')


def _via(at, size=1.2, drill=0.6, net="A", extra=""):
    return (f'(via (at {at[0]} {at[1]}) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") (net "{net}")'
            f' (uuid "{_uid(f"via{at}")}"){extra})')


def _pad(kind="smd", shape="rect", size="1 1", at="0 0", drill="", layers='"F.Cu" "F.Mask"', net="A", number="1", extra=""):
    return (f'(pad "{number}" {kind} {shape} (at {at}) (size {size}) {drill} (layers {layers}) (net "{net}")'
            f' (uuid "{_uid(f"pad{number}{at}{kind}{size}")}"){extra})')


def _fp(body, at="120 110", ref="J1", extra=""):
    return (f'(footprint "T:{ref}" (layer "F.Cu") (uuid "{_uid(ref)}") (at {at})'
            f' (property "Reference" "{ref}" (at 0 0 0) (layer "F.Fab") (uuid "{_uid(ref + "r")}")'
            f" (effects (font (size 1 1) (thickness 0.15)))){extra} {body})")


def _board(tmp_path, *items, size=(40, 30), thickness=1.6, name="b", outline=None, stack=""):
    edge = outline if outline is not None else (
        f'(gr_rect (start 100 100) (end {100 + size[0]} {100 + size[1]}) (stroke (width 0.05) (type default))'
        f' (fill no) (layer "Edge.Cuts") (uuid "{_uid("edge")}"))'
    )
    text = (f'(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")'
            f' (general (thickness {thickness}) (legacy_teardrops no)) (paper "A4") {_LAYERS}'
            f' (setup (pad_to_mask_clearance 0){stack}) {edge} {" ".join(items)})')
    pcb = tmp_path / f"{name}.kicad_pcb"
    write_layer.save(parse_string(text), pcb)
    return pcb


TRACK = _seg((105, 105), (130, 105))


def _derive(tmp_path, *items, copper="18um", **kw):
    return derive_eurocircuits_class(_board(tmp_path, TRACK, *items, **kw), copper)


def _refused(found, *needles):
    assert found["status"] == "incomplete", found
    assert not {"config_id", "pattern_class", "drill_class", "pcb_proto"} & set(found), found
    text = str(found)
    for needle in needles:
        assert needle in text, found


def test_plain_board_gets_the_loosest_class_and_is_proto_eligible(tmp_path):
    found = _derive(tmp_path)
    assert found["status"] == "complete", found
    assert found["config_id"] == "2layer_18um_pattern3_drillA"
    assert found["pcb_proto"] == {"eligible": True, "blockers": []}


# --------------------------------------------------------------------------- the five boards of the issue


def test_a_thin_copper_line_is_not_given_a_class(tmp_path):
    line = ('(gr_line (start 105 120) (end 130 120) (stroke (width 0.05) (type default)) (layer "F.Cu")'
            f' (uuid "{_uid("thin")}"))')
    _refused(_derive(tmp_path, line), "tighter", "neck", "F.Cu")


def test_a_via_padstack_is_not_given_a_class(tmp_path):
    stack = ' (padstack (mode front_inner_back) (layer "Inner" (size 1.2)) (layer "B.Cu" (size 0.6)))'
    _refused(_derive(tmp_path, _via((110, 115), 1.2, 0.5, extra=stack)), "padstack")


def test_a_pad_padstack_is_not_given_a_class(tmp_path):
    stack = ' (padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1.6 1.6)) (layer "B.Cu" (shape circle) (size 0.9 0.9)))'
    pad = _pad("thru_hole", "circle", "1.6 1.6", drill="(drill 0.8)", layers='"*.Cu"', extra=stack)
    _refused(_derive(tmp_path, _fp(pad)), "padstack")


def test_a_pad_local_clearance_is_not_given_a_class(tmp_path):
    _refused(_derive(tmp_path, _fp(_pad(extra=" (clearance 0.05)"))), "clearance", "J1")


def test_a_small_board_is_not_proto_eligible(tmp_path):
    pcb = _board(tmp_path, _seg((101, 105), (108, 105)), size=(10, 10))
    found = derive_eurocircuits_class(pcb, "18um")
    assert found["status"] == "complete", found
    assert found["pcb_proto"]["eligible"] is False and "20 x 20" in str(found["pcb_proto"])


# --------------------------------------------------------------------------- kinds that are not read


def _text(layer):
    return f'(gr_text "x" (at 110 120 0) (layer "{layer}") (uuid "{_uid("t" + layer)}") (effects (font (size 1 1) (thickness 0.05))))'


_ZONE = (f'(zone (net "A") (layer "F.Cu") (uuid "{_uid("z")}") (hatch edge 0.5) (connect_pads (clearance 0.5))'
         " (min_thickness 0.25) (filled_areas_thickness no) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))"
         " (polygon (pts (xy 105 118) (xy 115 118) (xy 115 125))))")


@pytest.mark.parametrize(("item", "needle"), [
    (_ZONE, "not confirmed"),
    (_via((110, 115), extra=' (remove_unused_layers yes) (keep_end_layers no)'), "remove_unused_layers"),
    (_fp(_pad("smd", "custom", extra=' (options (clearance outline) (anchor circle)) (primitives)')), "not read"),
    (_fp(_pad(), extra=" (clearance 0.05)"), "clearance"),
    (_fp(_pad("np_thru_hole", "circle", "2 2", drill="(drill 1)", layers='"*.Cu"', net="", number="")), "np_thru_hole"),
    (_fp(_pad(), extra=' (net_tie_pad_groups "1,2")'), "net_tie_pad_groups"),
])
def test_a_kind_that_is_not_read_is_named_and_gets_no_class(tmp_path, item, needle):
    _refused(_derive(tmp_path, item), needle)


def test_drawings_off_the_copper_are_read(tmp_path):
    assert _derive(tmp_path, _text("F.SilkS"), _text("Dwgs.User"))["status"] == "complete"


@pytest.mark.parametrize("extra", [" (width 0.05)", " (solder_mask_margin 0.1)"])
def test_a_repeated_or_unknown_token_of_a_track_is_refused(tmp_path, extra):
    pcb = _board(tmp_path, TRACK)
    root = write_layer.load(pcb)
    segment = next(c for c in root.children if not c.is_atom and c.name == "segment")
    segment.append(parse_string(extra.strip()))
    write_layer.save(root, pcb)  # kicad-cli loads a repeated token: it must not be read as the first one
    _refused(derive_eurocircuits_class(pcb, "18um"), "segment")


def test_a_short_between_two_nets_is_refused(tmp_path):
    _refused(_derive(tmp_path, _seg((110, 102), (110, 110), net="B")), "short")


def test_an_open_outline_is_refused(tmp_path):
    line = f'(gr_line (start 100 100) (end 140 100) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{_uid("open")}"))'
    _refused(_derive(tmp_path, outline=line), "outline")


def test_a_file_that_is_no_board_is_incomplete(tmp_path):
    _refused(derive_eurocircuits_class(tmp_path / "none.kicad_pcb", "18um"), "could not be read")


def test_a_thicker_copper_in_the_stackup_is_refused(tmp_path):
    stack = ' (stackup (layer "F.Cu" (type "copper") (thickness 0.07)) (layer "B.Cu" (type "copper") (thickness 0.035)))'
    _refused(_derive(tmp_path, copper="35um", stack=stack), "stackup")


def test_a_stackup_copper_layer_without_a_type_is_still_copper(tmp_path):
    stack = ' (stackup (layer "F.Cu" (thickness 0.07)) (layer "B.Cu" (thickness 0.035)))'
    _refused(_derive(tmp_path, copper="35um", stack=stack), "stackup")


# --------------------------------------------------------------------------- the classes


def _pattern(found):
    assert found["status"] == "complete", found
    return found["pattern_class"]


@pytest.mark.parametrize(("width", "cls"), [(0.25, 3), (0.249, 4), (0.175, 5), (0.15, 6), (0.125, 7), (0.1, 8), (0.09, 9)])
def test_track_width(tmp_path, width, cls):
    assert _pattern(_derive(tmp_path, _seg((105, 115), (130, 115), width))) == cls


@pytest.mark.parametrize(("gap", "cls"), [(0.25, 3), (0.2, 4), (0.175, 5), (0.15, 6), (0.1, 8)])
@pytest.mark.parametrize("net", ["A", "B"])
def test_gap_between_tracks_of_any_net(tmp_path, gap, cls, net):
    y = round(105 + 0.3 + gap, 6)
    found = _derive(tmp_path, _seg((105, y), (130, y), net=net))
    assert _pattern(found) == cls, found


def test_too_tight_values_give_no_class(tmp_path):
    _refused(_derive(tmp_path, _seg((105, 105.35), (130, 105.35), net="B")), "tighter")


def test_via_ring_and_drill(tmp_path):
    found = _derive(tmp_path, _via((110, 115), 0.6, 0.25))  # ring 0.175
    assert (found["pattern_class"], found["drill_class"]) == (6, "C"), found
    assert "via" in found["causes"]["drill"]["first"][0]["item"]
    assert found["pcb_proto"]["eligible"] is True


@pytest.mark.parametrize(("shape", "size", "drill", "cls"), [
    ("circle", "1.6 1.6", "(drill 0.8)", 3),
    ("circle", "1.1 1.1", "(drill 0.8)", 8),
    ("rect", "2 1.2", "(drill 0.8)", 4),
    ("oval", "2 1.2", "(drill 0.8)", 4),
    ("roundrect", "2 1.2", "(drill 0.8)", 4),
    ("rect", "1.6 1.6", "(drill 0.8 (offset 0.25 0))", 8),
])
def test_thru_pad_ring(tmp_path, shape, size, drill, cls):
    extra = " (roundrect_rratio 0.25)" if shape == "roundrect" else ""
    pad = _pad("thru_hole", shape, size, drill=drill, layers='"*.Cu" "*.Mask"', extra=extra)
    assert _pattern(_derive(tmp_path, _fp(pad))) == cls


def test_pad_position_follows_the_footprint_turn(tmp_path):
    # footprint turned 90 degrees: local +x goes to page -y, so the pad at x=1 ends 0.15 mm (gap) under the track
    pad = _pad("smd", "rect", "0.4 1", at="1 0 90", net="B")
    y = 105 + 0.15 + 0.15 + 0.2 + 1
    assert _pattern(_derive(tmp_path, _fp(pad, at=f"115 {y} 90"))) == 6


def test_an_arc_is_measured(tmp_path):
    arc = (f'(arc (start 105 115) (mid 110 112) (end 115 115) (width 0.15) (layer "F.Cu") (net "A")'
           f' (uuid "{_uid("arc")}"))')
    assert _pattern(_derive(tmp_path, arc)) == 6


def test_holes_too_close_are_refused(tmp_path):
    _refused(_derive(tmp_path, _via((110, 115)), _via((110.8, 115))), "holes")


def test_board_thickness_against_the_drill_class(tmp_path):
    _refused(_derive(tmp_path, _via((110, 115), 0.8, 0.3), thickness=2.6), "thick")


# --------------------------------------------------------------------------- the tool


async def _call(**args):
    mcp = MCPServer("t")
    verification.build(mcp)
    result = await mcp.call_tool("get_manufacturer_design_rules", args)
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_the_tool_returns_the_class(tmp_path):
    pcb = str(_board(tmp_path, TRACK))
    out = await _call(manufacturer="eurocircuits", copper_weight_oz=0.5, pcb_path=pcb)
    assert out["status"] == "complete", out
    assert out["board_class"]["config_id"] == out["design_rules"]["config_id"] == "2layer_18um_pattern3_drillA"


@pytest.mark.parametrize("args", [
    {"manufacturer": "eurocircuits"},
    {"manufacturer": "jlcpcb", "copper_weight_oz": 1.0},
    {"manufacturer": "eurocircuits", "copper_weight_oz": 0.5, "config_id": "2layer_18um_pattern3_drillA"},
    {"manufacturer": "eurocircuits", "copper_weight_oz": 0.5, "layer_count": 4},
])
@pytest.mark.asyncio
async def test_the_tool_refuses_an_unclear_request(tmp_path, args):
    out = await _call(pcb_path=str(_board(tmp_path, TRACK)), **args)
    assert out["status"] == "incomplete" and "board_class" not in out, out


# --------------------------------------------------------------------------- review round 1: spacing next to an arc


@pytest.mark.parametrize("radius", [3.0, 3.1, 3.2, 3.3, 3.4])
def test_an_exact_spacing_to_an_arc_keeps_its_class(tmp_path, radius):
    # the arc's left-most point is 0.55 mm right of the segment's centre line: gap 0.25 with 0.3 wide copper
    x = 110.55
    arc = (f'(arc (start {x + radius} {120 - radius}) (mid {x} 120) (end {x + radius} {120 + radius}) (width 0.3)'
           f' (layer "F.Cu") (net "A") (uuid "{_uid("exact")}"))')
    assert _pattern(_derive(tmp_path, _seg((110, 118), (110, 122)), arc)) == 3


# --------------------------------------------------------------------------- review round 1: every guard has a red test


@pytest.mark.parametrize(("kw", "copper", "blocker"), [
    ({}, "35um", "35um copper"),
    ({"items": [_seg((105, 115), (130, 115), 0.125)]}, "18um", "pattern class 7"),
    ({"items": [_via((110, 115), 0.6, 0.2)]}, "18um", "drill class D"),
    ({"thickness": 2.4}, "18um", "thickness 2.4"),
])
def test_each_proto_blocker(tmp_path, kw, copper, blocker):
    kw = dict(kw)
    found = _derive(tmp_path, *kw.pop("items", []), copper=copper, **kw)
    assert found["status"] == "complete", found
    assert found["pcb_proto"]["eligible"] is False and blocker in str(found["pcb_proto"]["blockers"]), found


@pytest.mark.parametrize("size", [(4, 30), (600, 30), (500, 450)])
def test_a_board_outside_the_standard_pool_sizes_is_refused(tmp_path, size):
    pcb = _board(tmp_path, _seg((101, 101), (102, 101)), size=size)
    _refused(derive_eurocircuits_class(pcb, "18um"), "580 x 425")


def test_the_npth_drill_limit_is_its_own(tmp_path):
    hole = _pad("np_thru_hole", "circle", "0.55 0.55", drill="(drill 0.55)", layers='"*.Cu"', net="", number="")
    found = _derive(tmp_path, _fp(hole))  # 0.55 is class A for a plated hole and class B for an unplated one
    assert found["drill_class"] == "B", found


def _edit(tmp_path, monkeypatch, change, *items):
    """A loadable board, then the tree the reader gets changed by ``change`` (forms KiCad does not write)."""
    pcb = _board(tmp_path, TRACK, *items)
    root = write_layer.load(pcb)
    change(root)
    monkeypatch.setattr(write_layer, "load", lambda path: root)
    return derive_eurocircuits_class(pcb, "18um")


def _find(node, name):
    for c in node.children:
        if c.is_atom:
            continue
        if c.name == name:
            return c
        found = _find(c, name)
        if found is not None:
            return found
    return None


def _swap(name, text):
    def change(root):
        def walk(node):
            for index, c in enumerate(node.children):
                if c.is_atom:
                    continue
                if c.name == name:
                    node.children[index] = parse_string(text)
                    return True
                if walk(c):
                    return True
            return False

        assert walk(root), name

    return change


_POLY = ('(gr_poly (pts (xy 100 100) (xy 140 100) (xy 140 130) (xy 100 130)) (stroke (width 0.05) (type default))'
         f' (fill no) (layer "Edge.Cuts") (uuid "{_uid("poly")}"))')


@pytest.mark.parametrize(("change", "items", "needle"), [
    (_swap("version", "(version 20221018)"), [], "older than"),
    (_swap("layers", '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))'), [],
     "not F.Cu and B.Cu"),
    (lambda root: [_find(root, "setup").append(parse_string("(stackup)")) for _ in range(2)], [], "two stackups"),
])
def test_forms_of_the_tree(tmp_path, monkeypatch, change, items, needle):
    found = _edit(tmp_path, monkeypatch, change, *items)
    _refused(found, needle)


def test_a_via_not_on_both_outer_layers_is_refused(tmp_path, monkeypatch):
    def change(root):
        via = _find(root, "via")
        index = next(i for i, c in enumerate(via.children) if not c.is_atom and c.name == "layers")
        via.children[index] = parse_string('(layers "F.Cu" "In1.Cu")')

    _refused(_edit(tmp_path, monkeypatch, change, _via((110, 115))), "its layers are not F.Cu and B.Cu")


@pytest.mark.parametrize(("item", "needle"), [
    (_fp(_pad(layers='"F.Cu" "Inner1.Cu"')), "Inner1.Cu"),
    (_fp(_pad("thru_hole", "circle", "1.6 1.6", drill="(drill 0.8)", layers='"F.Cu"')), "not on both"),
    (_fp(_pad("smd", drill="(drill 0.5)")), "with a drill"),
    (_fp(_pad("smd", drill="(drill (offset 0.1 0))")), "states no size"),
    (_fp(_pad("thru_hole", layers='"*.Cu"')), "without a drill"),
    (_POLY.replace("(xy 140 130)", "(arc (start 140 100) (mid 141 115) (end 140 130))"), "with arcs"),
    (_POLY.replace('(layer "Edge.Cuts")', '(layers "Edge.Cuts" "F.Mask")'), "second layer"),
    ('(arc (start 105 115) (mid 110 122) (end 109 113) (width 0.2) (layer "F.Cu") (net "A"))', "180 degrees"),
])
def test_forms_that_are_refused_by_name(tmp_path, monkeypatch, item, needle):
    found = _edit(tmp_path, monkeypatch, lambda root: root.append(parse_string(item)))
    _refused(found, needle)


def test_the_net_form_of_kicad_9(tmp_path, monkeypatch):
    def change(root, code):
        for segment in [c for c in root.children if not c.is_atom and c.name == "segment"]:
            index = next(i for i, c in enumerate(segment.children) if not c.is_atom and c.name == "net")
            segment.children[index] = parse_string(f"(net {code})")
        root.append(parse_string('(net 1 "A")'))

    assert _edit(tmp_path, monkeypatch, lambda root: change(root, 1))["status"] == "complete"
    _refused(_edit(tmp_path, monkeypatch, lambda root: change(root, 7)), "not declared")


# --------------------------------------------------------------------------- the merged copper


def _arc(start, mid, end, w=0.3):
    return (f'(arc (start {start[0]} {start[1]}) (mid {mid[0]} {mid[1]}) (end {end[0]} {end[1]}) (width {w})'
            f' (layer "F.Cu") (net "A") (uuid "{_uid(f"arc{start}{end}")}"))')


@pytest.mark.parametrize("middle", [110.35, 110.31])
def test_a_track_in_three_pieces_has_no_gap(tmp_path, middle):
    items = [_seg((105, 115), (110, 115)), _seg((110, 115), (middle, 115)), _seg((middle, 115), (120, 115))]
    assert _pattern(_derive(tmp_path, *items)) == 3


@pytest.mark.parametrize("r", [0.25, 0.3, 0.5])
def test_a_filleted_corner_has_no_gap(tmp_path, r):
    s = round(r * 0.7071068, 6)
    items = [_seg((105, 115), (115, 115)), _arc((115, 115), (115 + s, round(115 + r - s, 6)), (115 + r, 115 + r)),
             _seg((115 + r, 115 + r), (115 + r, 125))]
    assert _pattern(_derive(tmp_path, *items)) == 3


def test_a_short_shallow_arc_has_no_gap(tmp_path):
    assert _pattern(_derive(tmp_path, _arc((110, 115), (110.198669, 115.019933), (110.389418, 115.078939)))) == 3


@pytest.mark.parametrize(("gap", "cls"), [(0.25, 3), (0.2, 4), (0.175, 5), (0.15, 6), (0.125, 7), (0.1, 8)])
def test_a_slot_inside_one_piece_of_copper(tmp_path, gap, cls):
    y = round(115 + 0.3 + gap, 6)
    items = [_seg((105, 115), (115, 115)), _seg((105, y), (115, y)), _seg((105, 115), (105, y))]
    found = _derive(tmp_path, *items)
    assert _pattern(found) == cls, found


def test_a_slot_tighter_than_any_class(tmp_path):
    items = [_seg((105, 115), (115, 115)), _seg((105, 115.35), (115, 115.35)), _seg((105, 115), (105, 115.35))]
    _refused(_derive(tmp_path, *items), "tighter", "slot")


def test_a_very_short_gap_between_two_parts_is_not_filtered(tmp_path):
    # two track ends facing each other, 0.12 mm apart: round, so the facing piece is tiny
    found = _derive(tmp_path, _seg((105, 115), (110, 115)), _seg((110.42, 115), (115, 115)))
    assert _pattern(found) == 8, found


def test_a_short_dead_end_is_counted_as_filtered(tmp_path):
    items = [_seg((105, 115), (106, 115)), _seg((105, 115.4), (106, 115.4)), _seg((105, 115), (105, 115.4)),
             _seg((105.2, 115), (105.2, 115.4))]
    found = _derive(tmp_path, *items)
    assert found["status"] == "complete" and "filtered" in found, found


# --------------------------------------------------------------------------- copper pours


def _pour(corners=((104, 110), (130, 110), (130, 128), (104, 128)), extra="(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5))",
          connect="(connect_pads (clearance 0.3))", net="A", name="z", layer="F.Cu"):
    pts = " ".join(f"(xy {x} {y})" for x, y in corners)
    return (f'(zone (net "{net}") (layer "{layer}") (uuid "{_uid(name)}") (hatch edge 0.5) {connect}'
            f" (min_thickness 0.1) (filled_areas_thickness no) {extra} (polygon (pts {pts})))")


def _filled(tmp_path, *items):
    pcb = _board(tmp_path, TRACK, *items)
    kicad_cli.refill_and_save(pcb, compare_only=True)
    return pcb


def test_a_board_with_a_filled_pour_gets_a_class(tmp_path):
    pcb = _filled(tmp_path, _pour(), _via((110, 118)))
    before = pcb.read_bytes()
    found = derive_eurocircuits_class(pcb, "18um")
    assert _pattern(found) == 3, found
    assert pcb.read_bytes() == before


def test_the_refilled_copy_is_thrown_away_and_the_board_is_not_written(tmp_path, monkeypatch):
    pcb = _filled(tmp_path, _pour())
    before, real, given = pcb.read_bytes(), verify_board.kicad_refill_in_place, []

    def refill(scratch, *args, **kwargs):
        given.append(scratch)
        report = real(scratch, *args, **kwargs)
        scratch.write_bytes(scratch.read_bytes() + b"\n")  # the board is already filled: without this a write-back changes no byte
        return report

    monkeypatch.setattr(verify_board, "kicad_refill_in_place", refill)
    assert derive_eurocircuits_class(pcb, "18um")["status"] == "complete"
    assert len(given) == 1 and given[0] != pcb and not given[0].exists() and pcb.read_bytes() == before


def test_a_pour_without_its_fill_is_refused(tmp_path):
    _refused(derive_eurocircuits_class(_board(tmp_path, TRACK, _pour()), "18um"), "not confirmed")


def test_a_stale_fill_is_refused(tmp_path):
    pcb = _filled(tmp_path, _pour())
    root = write_layer.load(pcb)
    for point in _find(_find(root, "zone"), "polygon").children[0].children:
        if float(point.values[0]) == 130:
            write_layer.set_number(point, 0, 127)  # the outline moved after the fill
    write_layer.save(root, pcb)
    _refused(derive_eurocircuits_class(pcb, "18um"), "not confirmed")


def test_the_refilled_copy_is_measured_too(tmp_path):
    # the stored fill edge is moved 0.04 in, which the comparison lets pass: a track of the same net is 0.18 from the
    # stored fill and 0.14 from the refilled one
    pcb = _filled(tmp_path, _pour())
    root = write_layer.load(pcb)
    for point in _find(_find(root, "zone"), "filled_polygon").children[1].children:
        if abs(float(point.values[0]) - 104) < 1e-3:
            write_layer.set_number(point, 0, 104.04)
    root.append(parse_string(_seg((103.71, 112), (103.71, 126))))
    write_layer.save(root, pcb)
    assert _pattern(derive_eurocircuits_class(pcb, "18um")) == 7


def test_thin_thermal_spokes_count_as_width(tmp_path):
    pad = _fp(_pad("smd", "rect", "2 2", layers='"F.Cu"'), at="117 119")
    pour = _pour(connect="(connect_pads (clearance 0.3))",
                 extra="(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.15))")
    found = derive_eurocircuits_class(_filled(tmp_path, pad, pour), "18um")
    assert _pattern(found) == 6, found
    assert "neck" in str(found["causes"]["pattern"])


def test_a_rule_area_is_no_copper(tmp_path):
    area = (f'(zone (net "") (layers "F.Cu" "B.Cu") (uuid "{_uid("ra")}") (hatch edge 0.5) (connect_pads (clearance 0))'
            " (min_thickness 0.25) (filled_areas_thickness no) (keepout (tracks not_allowed) (vias not_allowed)"
            " (pads allowed) (copperpour not_allowed) (footprints allowed)) (fill)"
            " (polygon (pts (xy 105 120) (xy 110 120) (xy 110 125))))")
    assert _pattern(_derive(tmp_path, area)) == 3


# --------------------------------------------------------------------------- oval drills (slots)


def _slot(size, drill, shape="oval", kind="thru_hole", at="0 0"):
    return _fp(_pad(kind, shape, size, drill=drill, layers='"*.Cu"', at=at,
                    net="" if kind == "np_thru_hole" else "A", number="" if kind == "np_thru_hole" else "1"))


@pytest.mark.parametrize(("item", "cls"), [
    (_slot("2 3", "(drill oval 1 2)"), 3),
    (_slot("1 2", "(drill oval 0.7 1.7)"), 8),  # ring 0.15
    (_slot("2 1", "(drill oval 1.7 0.7)"), 8),
    (_slot("1.1 3", "(drill oval 0.7 1.7)", "rect"), 4),  # ring 0.2
    (_slot("1 2", "(drill oval 1 2)", kind="np_thru_hole"), 3),
])
def test_a_slot_is_read(tmp_path, item, cls):
    found = _derive(tmp_path, item)
    assert _pattern(found) == cls, found
    assert found["drill_class"] == "A" and "slot" in str(found["not_measured"])


def test_a_slot_narrower_than_the_publishers_limit_is_refused(tmp_path):
    _refused(_derive(tmp_path, _slot("1 2", "(drill oval 0.49 1.5)")), "drill slot")


def test_a_slot_that_leaves_its_pad_is_refused(tmp_path):
    _refused(_derive(tmp_path, _slot("1 1", "(drill oval 0.6 1.5)", "rect")), "ring")


def test_holes_are_measured_to_the_slot_not_its_centre(tmp_path):
    _refused(_derive(tmp_path, _slot("2 4", "(drill oval 1 3)"), _via((120, 111.9))), "holes")


# --------------------------------------------------------------------------- copper drawings and texts


def _copper_text(thickness, size=3.0, net="", at=(110, 122), layer="F.Cu"):
    return (f'(gr_text "II" (at {at[0]} {at[1]} 0) (layer "{layer}") (uuid "{_uid(f"ct{thickness}{at}{layer}")}")'
            f" (effects (font (size {size} {size}) (thickness {thickness}))))")


@pytest.mark.parametrize(("thickness", "cls"), [(0.3, 3), (0.15, 6)])
def test_copper_text_is_measured_from_kicads_plot(tmp_path, thickness, cls):
    found = _derive(tmp_path, _copper_text(thickness))
    assert _pattern(found) == cls, found


def test_a_copper_rectangle_and_a_footprint_line_are_measured(tmp_path):
    rect = (f'(gr_rect (start 108 120) (end 112 124) (stroke (width 0.3) (type default)) (fill no) (layer "B.Cu")'
            f' (uuid "{_uid("cr")}"))')
    line = f'(fp_line (start 0 0) (end 4 0) (stroke (width 0.15) (type default)) (layer "F.Cu") (uuid "{_uid("fl")}"))'
    assert _pattern(_derive(tmp_path, rect)) == 3
    assert _pattern(_derive(tmp_path, rect, _fp(line))) == 6


def test_the_gap_to_a_copper_drawing_counts(tmp_path):
    line = (f'(gr_line (start 105 105.45) (end 130 105.45) (stroke (width 0.3) (type default)) (layer "F.Cu")'
            f' (uuid "{_uid("gap")}"))')
    assert _pattern(_derive(tmp_path, line)) == 6


def test_a_drawing_with_a_net_on_another_nets_copper_is_a_short(tmp_path):
    line = (f'(gr_line (start 110 102) (end 110 110) (stroke (width 0.3) (type default)) (layer "F.Cu") (net "B")'
            f' (uuid "{_uid("short")}"))')
    _refused(_derive(tmp_path, line), "short")


def test_a_plot_that_differs_from_its_parts_is_refused(tmp_path, monkeypatch):
    from boardproof import gerber_openings

    real = gerber_openings.read_openings

    def lose(path, layers):
        out = real(path, layers)
        if "drawings0" in str(path):
            out = {layer: area.buffer(-0.1) for layer, area in out.items()}
        return out

    monkeypatch.setattr(gerber_openings, "read_openings", lose)
    _refused(_derive(tmp_path, _copper_text(0.3)), "differ")


# --------------------------------------------------------------------------- slivers against a pour's own net


def test_a_sliver_between_a_pour_and_its_own_net_says_so(tmp_path):
    strip = _seg((103.8, 112), (103.8, 126))  # 0.05 from the pour edge at 104, same net
    pcb = _filled(tmp_path, _pour())
    root = write_layer.load(pcb)
    root.append(parse_string(strip))
    write_layer.save(root, pcb)
    _refused(derive_eurocircuits_class(pcb, "18um"), "tighter", "same net (A)", "refill")


def test_the_board_is_only_read(tmp_path):
    pcb = _filled(tmp_path, _pour(), _copper_text(0.3))
    before = {f.name: f.read_bytes() for f in tmp_path.iterdir()}
    derive_eurocircuits_class(pcb, "18um")
    assert {f.name: f.read_bytes() for f in tmp_path.iterdir()} == before


# --------------------------------------------------------------------------- review round 2: thin copper beside other copper


def _thin(width, gap, x0=108, x1=125, tag="thin2"):
    y = round(105 + 0.15 + gap + width / 2, 6)
    return (f'(gr_line (start {x0} {y}) (end {x1} {y}) (stroke (width {width}) (type default)) (layer "F.Cu")'
            f' (uuid "{_uid(f"{tag}{width}{gap}")}"))')


@pytest.mark.parametrize(("width", "gap"), [(0.05, 0.15), (0.05, 0.125), (0.05, 0.1), (0.02, 0.14), (0.05, 0.175)])
def test_a_thin_line_beside_a_track_is_refused(tmp_path, width, gap):
    _refused(_derive(tmp_path, _thin(width, gap)), "tighter", "neck")


@pytest.mark.parametrize("gap", [0.1, 0.15])
def test_a_thin_spur_beside_the_track_it_hangs_on_is_refused(tmp_path, gap):
    root = (f'(gr_line (start 108 105) (end 108 {105 + 0.15 + gap + 0.025}) (stroke (width 0.3) (type default))'
            f' (layer "F.Cu") (uuid "{_uid(f"root{gap}")}"))')
    _refused(_derive(tmp_path, _thin(0.05, gap, tag="spur"), root), "tighter", "neck")


def test_a_narrow_place_says_what_it_is_narrower_than(tmp_path):
    items = [_seg((105, 115), (115, 115)), _seg((105, 115.32), (115, 115.32)), _seg((105, 115), (105, 115.32))]
    found = _derive(tmp_path, *items)  # a 0.02 slot
    slots = [e for e in found["too_tight"]["first"] if e["kind"] == "slot"]
    assert slots and all("mm" not in e and e["narrower_than_mm"] == 0.1 for e in slots), found


# --------------------------------------------------------------------------- review round 2: every new guard


def _area_zone(extra, layers='(layer "F.Cu")', name="g"):
    return (f'(zone (net "A") {layers} (uuid "{_uid(name)}") (hatch edge 0.5) (connect_pads (clearance 0.3))'
            f" (min_thickness 0.1) {extra} (polygon (pts (xy 105 118) (xy 115 118) (xy 115 125))))")


_FILL = '(filled_polygon (layer "F.Cu") (pts (xy 105 118) (xy 115 118) (xy 115 125)))'
_DRAWN = f'(gr_line (start 108 120) (end 112 120) (stroke (width 0.3) (type default)) (layer "F.Cu") (uuid "{_uid("gd")}"))'


@pytest.mark.parametrize(("item", "needle"), [
    (_area_zone("", '(layer "In1.Cu")'), "a zone on"),
    (_area_zone("(filled_areas_thickness yes)"), "filled_areas_thickness"),
    (_area_zone(f"(keepout (tracks allowed)) {_FILL}"), "rule area with a fill"),
    (_area_zone(_FILL.replace('(layer "F.Cu")', '(layer "F.SilkS")')), "a filled_polygon on"),
    (_area_zone(_FILL.replace("(xy 115 125)", "")), "three or more"),
    (_DRAWN.replace('(layer "F.Cu")', '(layer "F.Cu") (net "A") (net "B")'), "written twice"),
    (_DRAWN.replace('(layer "F.Cu")', '(layers "*.Cu")'), "it draws on"),
    (_fp(_pad("thru_hole", "circle", "2 2", drill="(drill oval 0 1)", layers='"*.Cu"')), "not above zero"),
    (_fp(_pad("thru_hole", "circle", "2 2", drill="(drill oval 1)", layers='"*.Cu"')), "malformed drill"),
])
def test_forms_of_zones_drawings_and_drills_are_refused(tmp_path, monkeypatch, item, needle):
    _refused(_edit(tmp_path, monkeypatch, lambda root: root.append(parse_string(item))), needle)


@pytest.mark.parametrize(("extra", "needle"), [
    ('(image_that_is_new)', "is not read"),
    (_seg((110, 102), (110, 110), net="B"), "short"),
])
def test_what_only_the_refilled_copy_shows_is_refused(tmp_path, monkeypatch, extra, needle):
    from boardproof.manufacturing_profiles import eurocircuits_class as module

    pcb = _filled(tmp_path, _pour())

    real = module._confirmed_fill

    def with_extra(path, board):
        root = real(path, board)
        root.append(parse_string(extra))
        return root

    monkeypatch.setattr(module, "_confirmed_fill", with_extra)
    _refused(derive_eurocircuits_class(pcb, "18um"), needle)


def test_a_zone_the_comparison_does_not_match_is_refused_even_when_the_summary_matches(tmp_path, monkeypatch):
    from boardproof import verify_board as gate

    pcb = _filled(tmp_path, _pour())
    real = gate.stored_fill_comparison

    def lie(path, report, refill):
        summary = real(path, report, refill)
        report["zones"][0]["comparison"] = "not_compared"
        return summary

    monkeypatch.setattr(gate, "stored_fill_comparison", lie)
    _refused(derive_eurocircuits_class(pcb, "18um"), "not confirmed")


@pytest.mark.parametrize("net", ["B", ""])
def test_the_pour_note_is_only_for_copper_of_the_pours_own_net(tmp_path, net):
    pcb = _filled(tmp_path, _pour())
    root = write_layer.load(pcb)
    root.append(parse_string(_seg((103.8, 112), (103.8, 126), net=net)))  # 0.05 from the pour
    write_layer.save(root, pcb)
    found = derive_eurocircuits_class(pcb, "18um")
    assert found["status"] == "incomplete" and "same net" not in str(found), found


def test_copper_in_the_parts_but_not_in_the_whole_plot_is_refused(tmp_path, monkeypatch):
    from boardproof import gerber_openings

    real = gerber_openings.read_openings

    def more(path, layers):
        out = real(path, layers)
        if "drawings0" in str(path):
            out = {layer: area.buffer(0.1) for layer, area in out.items()}
        return out

    monkeypatch.setattr(gerber_openings, "read_openings", more)
    _refused(_derive(tmp_path, _copper_text(0.3)), "differ")


def test_a_text_that_shows_a_project_variable_is_plotted_with_the_project(tmp_path):
    text = (f'(gr_text "${{V}}" (at 110 122 0) (layer "F.Cu") (uuid "{_uid("var")}")'
            " (effects (font (size 3 3) (thickness 0.3))))")
    pcb = _board(tmp_path, TRACK, text)
    write_layer.save_project({"text_variables": {"V": "II"}}, pcb.with_suffix(".kicad_pro"))
    assert _pattern(derive_eurocircuits_class(pcb, "18um")) == 3


@pytest.mark.parametrize(("other", "said"), [("A", True), ("B", False), ("", False)])
def test_the_pour_note_needs_one_named_net(other, said):
    from shapely.geometry import box

    from boardproof.manufacturing_profiles.eurocircuits_class import _pour_note

    items = [{"net": "A", "what": "zone z"}, {"net": other, "what": "segment s"}]
    note = _pour_note(items, [box(0, 0, 1, 1), box(1.05, 0, 2, 1)], 1.02, 0.5, 0.1)
    assert ("same net (A)" in note) is said
    empty = [{"net": "", "what": "zone z"}]
    assert _pour_note(empty, [box(0, 0, 1, 1)], 1.02, 0.5, 0.1) == ""


# --------------------------------------------------------------------------- review round 3: each criterion decides a board


def _spur(width, length):
    """A spur from the track at x=115 whose round end stands ``length`` beyond the track's edge."""
    end = round(105 + 0.15 + length - width / 2, 6)
    return (f'(gr_line (start 115 105) (end 115 {end}) (stroke (width {width}) (type default)) (layer "F.Cu")'
            f' (uuid "{_uid(f"nub{width}{length}")}"))')


def test_a_small_wide_spur_counts_by_its_area(tmp_path):
    assert _pattern(_derive(tmp_path, _spur(0.12, 0.1))) == 8


def test_a_thin_spur_counts_by_how_far_it_reaches(tmp_path):
    _refused(_derive(tmp_path, _spur(0.02, 0.12)), "tighter", "neck")


def test_a_tiny_stroke_on_its_own_is_refused(tmp_path):
    y = round(105 + 0.15 + 0.15 + 0.025, 6)
    dot = (f'(gr_line (start 115 {y}) (end 115.0001 {y}) (stroke (width 0.05) (type default)) (layer "F.Cu")'
           f' (uuid "{_uid("dot")}"))')
    _refused(_derive(tmp_path, dot), "tighter", "neck")


@pytest.mark.parametrize("radius", ["0.000001", "5"])
def test_a_corner_radius_on_the_outline_is_read(tmp_path, radius):
    """Issue 839: an everyday rounded board gets its class, as a sharp one does."""
    edge = (f'(gr_rect (start 100 100) (end 140 130) (radius {radius}) (stroke (width 0.05) (type default))'
            f' (fill no) (layer "Edge.Cuts") (uuid "{_uid("edge")}"))')
    assert _derive(tmp_path, outline=edge) == _derive(tmp_path)
