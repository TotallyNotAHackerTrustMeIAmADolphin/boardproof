"""Open links before and after a write (issue 610): a link that closes never hides one that opens on the same net."""

from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import parse_string

from boardproof import bundle_pitch as bp, checkpoint, jog_straightening as js, kicad_cli, net_groups as ng, pad_stitching_vias as psv, pour_step, raw_geometry
from boardproof import schematic_import as si, stitching_vias as sv, track_end_snaps as ts, via_fill_move as vm, via_reduction, write_layer, zone_outline_edit as zo
from boardproof.dangling_copper import net_of_uuids
from boardproof.report_nets import BoardNets

from tests.test_bundle_pitch import BEND_Y, YS, _numbered, _spec
from tests.test_dangling_copper import _add, _seg
from tests.test_dangling_via_move import _proposed as _via_move
from tests.test_footprint_library_update import confirm as lib_confirm, project, propose as lib_propose
from tests.test_import_net_rename import _judged
from tests.test_jog_straightening import chain
from tests.test_orphan_footprints import _cli, make_board
from tests.test_pad_stitching_vias import BOTH, board as pad_board, propose as pad_propose, smd
from tests.test_stitching_vias import _propose as _stitch
from tests.test_track_end_snaps import board as _snap_board
from tests.test_track_jogs import seg as _jog_seg
from tests.test_via_reduction import _board as _reduce_board, _g, _grades, _propose as _reduce, _router, seg as _reduce_seg
from tests.test_zone_islands import island_board
from tests.test_zone_outline_edit import TAB, A, _propose as _zone_propose, _two

FIXTURES = Path(__file__).parent / "fixtures"
SRC = Path(ng.__file__).parent
needs_kicad = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def _bundle(tmp_path: Path, *more) -> Path:
    """The board of tests/test_bundle_pitch.py: three parallel members at y 10, 10.4 and 11.2, each with a bend."""
    pcb = make_board(tmp_path)
    nodes = [_seg(1 + k, (3, y), (8, y), net=net) for k, (net, y) in enumerate(YS.items())]
    nodes += [_seg(11 + k, (8, y), (12, BEND_Y[k]), net=net) for k, (net, y) in enumerate(YS.items())]
    _add(pcb, *_numbered(pcb, [*nodes, *more]))
    return pcb


@needs_kicad
def test_a_link_that_closes_does_not_hide_one_that_opens_on_the_same_net(tmp_path: Path) -> None:
    """/CC1 moves from y 10.4 to 10.7: it leaves the stub above it and reaches the one below, so KiCad counts as many open links as before."""
    board = _bundle(tmp_path, _seg(40, (5, 10.4), (5, 10.3), net="/CC1"), _seg(41, (6, 10.85), (6, 10.95), net="/CC1"))
    proposal = bp.propose_bundle_pitch(board, _spec(0.7), tmp_path / "out")
    assert proposal["status"] == "refused", (proposal["unconnected_before"], proposal["unconnected_after"])
    assert "/CC1" in proposal["reason"]


# ------------------------------------------------------------------------------------------- the comparison


def _uid(k: int) -> str:
    return f"00000000-0000-4000-8000-{k:012d}"


def _tree(*nodes: str):
    return parse_string(_HEAD % (_ORDER, " ".join(nodes)))


def _id(k: int | None) -> str:
    return f'(uuid "{_uid(k)}")' if k else ""


def _t(k: int | None, x1: float, x2: float, y: float = 0.0, net: str = "A", layer: str = "F.Cu") -> str:
    return f'(segment (start {x1} {y}) (end {x2} {y}) (width 0.2) (layer "{layer}") (net "{net}") {_id(k)})'


def _v(k: int | None, x: float, more: str = "", net: str = "A") -> str:
    return f'(via (at {x} 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {more} (net "{net}") {_id(k)})'


def _p(k: int | None, x: float, ref: str = "R1", number: str = "1", shape: str = 'rect (at 0 0) (size 1 1)', layers: str = '"F.Cu"', net: str = "A") -> str:
    return f'(footprint "x" (layer "F.Cu") (at {x} 0) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")) (pad "{number}" smd {shape} (layers {layers}) (net "{net}") {_id(k)}))'


def _z(k: int, *boxes: tuple, layer: str = "F.Cu", net: str = "A") -> str:
    fills = "".join(f'(filled_polygon (layer "{layer}") (pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d})))' for a, b, c, d in boxes)
    a, b, c, d = (pick(box[i] for box in boxes) for i, pick in enumerate((min, min, max, max)))
    return f'(zone (net "{net}") (layer "{layer}") {_id(k)} (polygon (pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d}))) {fills})'


def _found(before: list[str], after: list[str], links: tuple[int, int]) -> list[str]:
    return [o["text"] for o in ng.opened(*(ng._groups(_tree(*nodes), {"A": n}) for nodes, n in zip((before, after), links, strict=True)))]


PADS = [_p(1, 0), _p(2, 5, "R2"), _p(3, 10, "R3")]


def test_a_new_open_link_is_named_although_the_number_stays() -> None:
    [text] = _found([*PADS, _t(4, 0, 5)], [*PADS, _t(4, 5, 10)], (1, 1))
    assert text == "a new open link: R1 pad 1 and R2 pad 1 were joined and are not any more"


def test_a_net_that_opens_twice_names_each_link_and_a_higher_number_is_always_new() -> None:
    more = [*PADS, _p(5, 20, "R5"), _p(6, 30, "R6")]
    assert len(_found([*more, _t(7, 0, 10)], [*more, _t(7, 20, 30), _t(8, 10, 20)], (2, 2))) == 2
    assert _found([*PADS, _t(4, 0, 5)], PADS, (1, 2)) == ["2 open links, 1 before"]
    assert _found([*PADS, _t(4, 0, 10)], PADS, (0, 2)) == ["2 open links, 0 before"]


def test_groups_that_only_grow_are_no_new_link() -> None:
    four = [*PADS, _p(5, 20, "R5")]
    assert _found([*four, _t(4, 0, 5)], [*four, _t(4, 0, 5.2), _t(6, 5, 10)], (2, 1)) == []
    assert _found([*PADS, _t(4, 0, 5)], [*PADS, _t(6, 5, 10)], (1, 0)) == []  # no open link left: nothing to compare


def test_a_track_that_goes_keeps_its_group_joined_only_through_what_is_left() -> None:
    assert _found([*PADS, _t(4, 0, 2.5), _t(5, 2.5, 5)], [*PADS, _t(4, 0, 5)], (1, 1)) == []
    assert _found([*PADS, _t(4, 0, 5), _t(5, 0, 5)], [*PADS, _t(4, 0, 5)], (1, 1)) == []


def test_groups_kicad_does_not_confirm_are_not_compared_unless_the_net_is_unchanged() -> None:
    before = [*PADS, _t(4, 0, 5)]
    assert _found(before, before, (7, 7)) == []  # the same copper: the same groups, whatever they are
    for links in ((2, 2), (2, 1)):
        [text] = _found(before, [*before, _t(5, 5, 6)], links)
        assert "cannot be compared" in text and "KiCad counts 3 groups" in text and "geometry gives 2" in text and "close the net's open links" in text


def test_a_contact_smaller_than_the_drawing_error_is_not_certain() -> None:
    before = [_t(1, 0, 2), _t(2, 2.199, 4), _p(3, 9)]
    assert _found(before, [*before, _p(4, 9, "R4")], (1, 1)) != []
    deep = [_t(1, 0, 2), _t(2, 2.19, 4), _p(3, 9)]
    assert _found(deep, [*deep, _p(4, 9, "R4")], (1, 1)) == []


@pytest.mark.parametrize("ids", [(None, None), (7, 7)], ids=["no uuid", "a shared uuid"])
def test_a_changed_track_without_a_uuid_of_its_own_is_not_compared(ids: tuple) -> None:
    """The two tracks swap what they join: taken as equal by uuid, or left out, nothing would show."""
    a, b = ids
    before = [*PADS, _t(a, 0, 5), _t(b, 5, 7)]
    [text] = _found(before, [*PADS, _t(a, 3.5, 5), _t(b, 5, 10)], (1, 1))
    assert "cannot be compared" in text and "has no uuid of its own" in text
    assert _found(before, [*before, _p(8, 5, "R8")], (1, 1)) == []  # unchanged: known by all of it


@pytest.mark.parametrize("ids", [(None, None), (7, 7), (7, 9)], ids=["no uuid", "a shared uuid", "a new uuid"])
def test_a_changed_pad_without_a_uuid_to_go_by_is_known_by_reference_and_number(ids: tuple) -> None:
    old, new = ids
    rest = [_p(7 if ids == (7, 7) else 2, 5, "R2"), _p(3, 10, "R3"), _t(4, 0, 5), _t(6, 11, 12)]
    before = [_p(old, 0), *rest]
    after = [_p(new, 10.5), *rest]  # R1 leaves its track and lands on R3 and the piece beside it
    texts = _found(before, after, (2, 1))
    assert any("R1 pad 1" in t and "were joined" in t for t in texts), texts
    twice = [_p(None, 0), _p(None, 0.1), *rest]
    assert any("has no uuid of its own" in t for t in _found(twice, [_p(None, 10.5), _p(None, 0.1), *rest], (2, 1)))


def test_a_new_track_joined_to_nothing_is_a_new_link() -> None:
    [text] = _found(PADS, [*PADS, _t(4, 0, 5), _t(5, 20, 21)], (2, 2))
    assert "track" in text and _uid(5) in text and "joined to nothing that was there" in text


def test_nets_that_become_one_may_stay_apart_but_none_may_open() -> None:
    before = ng._groups(_tree(_p(1, 0), _p(2, 5, "R2"), _t(3, 0, 5), _p(4, 10, "R4", net="B"), _p(5, 15, "R5", net="B")), {"A": 0, "B": 1})
    joined = [_p(1, 0), _p(2, 5, "R2"), _p(4, 10, "R4"), _p(5, 15, "R5")]
    known = ng.renamed(before, {"B": "A"})
    assert known["A"].links == 2
    assert ng.opened(known, ng._groups(_tree(*joined, _t(3, 0, 5)), {"A": 2})) == []
    [bad] = ng.opened(known, ng._groups(_tree(*joined, _t(3, 5, 10)), {"A": 2}))
    assert "R1 pad 1 and R2 pad 1 were joined" in bad["text"]


# ------------------------------------------------------------------------------------------- what is joined


def _count(*nodes: str) -> int:
    return ng._groups(_tree(*nodes), {"A": 0})["A"].count


def test_fills_join_as_kicad_joins_them() -> None:
    ends = [_t(1, 0, 1), _t(2, 9, 10)]
    assert _count(*ends, _z(5, (0, -1, 10, 1))) == 1
    assert _count(*ends, _z(5, (0, -1, 4, 1), (6, -1, 10, 1))) == 2
    assert _count(*ends, _z(5, (0, -1, 10, 1), layer="B.Cu")) == 2  # and the lone fill is no open link for KiCad
    assert _count(*ends, _z(5, (0, -1, 6, 1)), _z(6, (4, -0.5, 10, 0.5))) == 1  # a corner of one lies in the other
    assert _count(*ends, _z(5, (0, -1, 4, 1)), _z(6, (4, -1, 10, 1))) == 1  # a corner of one is a corner of the other
    assert _count(*ends, _z(5, (0, -1, 4, 1)), _z(6, (4, -2, 10, 0.5))) == 2  # a corner on an edge: not certain
    cross = [_z(5, (0, -1, 10, 1)), _z(6, (4, -3, 5, 3)), _t(3, 4.4, 4.6, 2.5)]
    assert _count(*ends, *cross) == 2  # no corner of either lies in the other: KiCad does not join them


def test_a_corner_kicad_may_leave_out_joins_nothing() -> None:
    square = [(0, 0), (4_000_000, 0), (4_000_000, 4_000_000), (0, 4_000_000)]
    assert ng._corners(square) == set(square)
    assert ng._corners([*square[:2], (4_000_000, 900), *square[2:]]) == {square[0], *square[2:]}  # too close, and on the line
    assert ng._corners([square[0], (2_000_000, 0), *square[1:]]) == set(square)  # on the line


@needs_kicad
@pytest.mark.parametrize(("right", "sure"), [((150, 82, 156, 88), True), ((150, 88, 156, 92), True), ((149, 84, 156, 86), True), ((150, 80, 156, 84), False),
                                             ((150.0001, 82, 156, 88), False)], ids=["the same corners", "one corner", "overlap", "a corner on an edge", "beside"])
def test_two_zones_of_a_net_side_by_side_are_joined_as_kicad_joins_them(tmp_path: Path, right: tuple, sure: bool) -> None:
    """The stored fills lie side by side; a track ends in each. Where the reader joins them, KiCad does too."""
    pcb = _snap_board(tmp_path, _jog_seg(144, 85, 146, 85, layer="B.Cu"), _jog_seg(154, right[1] + 1, 155, right[1] + 1, layer="B.Cu"))
    root = write_layer.load(pcb)
    for k, box in ((5, (144, 82, 150, 88)), (6, right)):
        x, y, u, v = box
        ring = f"(pts (xy {x} {y}) (xy {u} {y}) (xy {u} {v}) (xy {x} {v}))"
        root.append(parse_string(f'(zone (net 1) (net_name "VCC") (layer "B.Cu") {_id(k)} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2) '
                                 f'(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) (polygon {ring}) (filled_polygon (layer "B.Cu") {ring}))'))
    write_layer.save(root, pcb)
    root = write_layer.load(pcb)
    links = ng.links_per_net(kicad_cli.run_drc(pcb), root, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    found = ng.groups_of(root, {"VCC": links["VCC"]})["VCC"]
    assert found.count >= links["VCC"] + 1  # never more joined than KiCad
    assert not sure or (found.unclear, found.count) == ("", links["VCC"] + 1)


def test_two_lone_fills_that_touch_leave_the_net_unclear() -> None:
    nodes = [_t(1, 0, 1), _z(5, (20, 0, 30, 1)), _z(6, (24, -3, 25, 3))]
    assert "zone fills touch" in ng._groups(_tree(*nodes), {"A": 0})["A"].unclear


@pytest.mark.parametrize(("more", "count"), [
    ("", 1), ("(remove_unused_layers yes)", 1), ('(remove_unused_layers yes) (zone_layer_connections "B.Cu")', 2),
    ('(remove_unused_layers yes) (zone_layer_connections "F.Cu")', 1), ("(remove_unused_layers no)", 1), ("(backdrill (size 0.5))", 2)])
def test_a_via_meets_a_fill_only_where_kicad_lets_it(more: str, count: int) -> None:
    assert _count(_v(1, 0, more), _t(2, 3, 4), _z(5, (-1, -1, 5, 1))) == count


def test_a_ring_kicad_may_leave_out_joins_with_its_hole_only() -> None:
    beside = _t(2, 0.35, 2)  # its round end reaches x 0.25: inside the ring, outside the hole
    assert _count(_v(1, 0), beside) == 1
    assert _count(_v(1, 0, "(remove_unused_layers yes)"), beside) == 2
    assert _count(_v(1, 0, "(remove_unused_layers yes) (keep_end_layers yes)"), beside) == 1


@pytest.mark.parametrize("shape", [
    "rect (at 0 0) (size 2 1)", "circle (at 0 0) (size 2 2)", "oval (at 0 0) (size 2 1)", "roundrect (at 0 0) (size 2 1) (roundrect_rratio 0.25)",
    "rect (at 0 0 90) (size 1 2)", "rect (at 0 0) (size 2 1) (drill (offset 0 0))",
    'custom (at 0 0) (size 0.5 0.5) (options (clearance outline) (anchor rect)) (primitives (gr_poly (pts (xy -1 -0.5) (xy 1 -0.5) (xy 1 0.5) (xy -1 0.5)) (width 0) (fill yes)))'])
def test_a_pad_joins_what_reaches_its_copper_and_nothing_beside_it(shape: str) -> None:
    assert _count(_p(1, 0, shape=shape), _t(2, 1.05, 3)) == 1
    assert _count(_p(1, 0, shape=shape), _t(2, 1.15, 3)) == 2


@pytest.mark.parametrize("shape", ["trapezoid (at 0 0) (size 2 1) (rect_delta 0 0.5)", "roundrect (at 0 0) (size 2 1) (roundrect_rratio 0) (chamfer_ratio 0.4) (chamfer top_left)"])
def test_a_shape_that_is_not_read_exactly_counts_with_its_middle_only(shape: str) -> None:
    assert _count(_p(1, 0, shape=shape), _t(2, 0.2, 3)) == 1
    assert _count(_p(1, 0, shape=shape), _t(2, 1.05, 3)) == 2


def test_what_is_not_read_stays_a_group_of_its_own() -> None:
    line = '(gr_line (start 0 0) (end 5 0) (stroke (width 0.2)) (layer "F.Cu") (net "A") (uuid "%s"))' % _uid(9)
    assert _count(_t(1, 0, 1), _t(2, 4, 5), line) == 3
    assert _count(_p(1, 0, layers='"F.Paste"'), _t(2, 4, 5)) == 1  # KiCad does not count an opening
    assert _count(_t(1, 0, 1, net="B"), _t(2, 0, 1)) == 1  # another net


def test_a_zone_with_an_undeclared_net_number_goes_by_its_net_name() -> None:
    """KRT writes ``(net 3) (net_name "GND")`` on a KiCad 10 board, which declares no numbers."""
    zone = _z(5, (0, -1, 10, 1)).replace('(net "A")', '(net 3) (net_name "A")')
    assert _count(_t(1, 0, 1), _t(2, 9, 10), zone) == 1
    with pytest.raises(raw_geometry.RawGeometryError):
        _count(_t(1, 0, 1), _z(5, (0, -1, 10, 1)).replace('(net "A")', "(net 3)"))


# ------------------------------------------------------------------------------------------- KiCad agrees


@needs_kicad
@pytest.mark.parametrize("name", ["golden_attiny1616_board/golden_attiny1616_board.kicad_pcb", "krt_stress_congestion.kicad_pcb",
                                  "krt_pad_geometry_isolated.kicad_pcb", "simple_led.kicad_pcb", "uw/r2krt/in/pic_programmer.kicad_pcb"])
def test_every_open_net_of_the_fixture_boards_has_the_groups_kicad_counts(tmp_path: Path, name: str) -> None:
    pcb = Path(shutil.copy(FIXTURES / name, tmp_path))
    root = write_layer.load(pcb)
    links = ng.links_per_net(kicad_cli.run_drc(pcb), root, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    groups = ng.groups_of(root, links)
    assert links and {n: g.unclear for n, g in groups.items() if g.unclear} == {}


@needs_kicad
def test_the_groups_are_read_from_the_fill_the_report_was_made_with(tmp_path: Path) -> None:
    """The board stores no fill; its report refilled the zones. Without that fill the pads of the net would stay apart."""
    pcb = island_board(tmp_path, refill=False)
    root = write_layer.load(pcb)
    before = pcb.read_bytes()
    links = ng.links_per_net(kicad_cli.run_drc(pcb, refill_zones=True), root, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    count = links.get("GND", 0)
    assert ng.groups_of(root, {"GND": count})["GND"].unclear
    assert ng.groups_of(root, {"GND": count}, refill=pcb)["GND"].unclear == ""
    assert pcb.read_bytes() == before


# ------------------------------------------------------------------------------------------- never more joined than KiCad (review 1)


_HEAD = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0") (general (thickness 1.6)) (paper "A4") (layers %s (25 "Edge.Cuts" user)) '
         "(setup (pad_to_mask_clearance 0)) %s)")
_ORDER = '(0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)'
_FILE_ORDER = '(0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal)'


def _kt(k: int, x1: float, y1: float, x2: float, y2: float, layer: str = "F.Cu", net: str = "A") -> str:
    return f'(segment (start {100 + x1} {100 + y1}) (end {100 + x2} {100 + y2}) (width 0.2) (layer "{layer}") (net "{net}") {_id(k)})'


def _kv(k: int, more: str = "", layers: str = '"F.Cu" "B.Cu"', kind: str = "") -> str:
    return f'(via {kind} (at 100 100) (size 1) (drill 0.3) (layers {layers}) {more} (net "A") {_id(k)})'


def _kp(k: int, body: str, x: float = 0, y: float = 0, net: str = "A") -> str:
    return (f'(footprint "x" (layer "F.Cu") {_id(k + 500)} (at {100 + x} {100 + y}) (property "Reference" "R{k}" (at 0 0) (layer "F.SilkS") {_id(k + 700)}) '
            f'(pad "1" {body} (net "{net}") {_id(k)}))')


def _kz(k: int, *boxes: tuple) -> str:
    def ring(b: tuple) -> str:
        return "(pts " + " ".join(f"(xy {100 + x} {100 + y})" for x, y in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3]))) + ")"
    hull = min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)
    fills = "".join(f'(filled_polygon (layer "F.Cu") {ring(b)})' for b in boxes)
    return (f'(zone (net "A") (layer "F.Cu") {_id(k)} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2) '
            f"(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) (polygon {ring(hull)}) {fills})")


def _kicad(tmp_path: Path, nodes: list[str], layers: str = _ORDER, net: str = "A") -> ng.NetGroups:
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save(parse_string(_HEAD % (layers, " ".join(nodes))), pcb)
    root = write_layer.load(pcb)
    links = ng.links_per_net(kicad_cli.run_drc(pcb), root, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    return ng.groups_of(root, {net: links.get(net, 0)})[net]


_POLY = 'smd custom (at 0 0) (size 0.4 0.4) (layers "F.Cu") (options (clearance outline) (anchor circle)) (primitives (gr_poly (pts %s) (width 0.1) %s))'
_SQUARE = "(xy -3 -3) (xy 3 -3) (xy 3 3) (xy -3 3)"
_CAVE = "(xy -3 -3) (arc (start 3 -3) (mid 0.5 0) (end 3 3)) (xy -3 3)"
_THT = 'thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.5) (layers "*.Cu") %s'
_SMALL = 'smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu")'
_ROWS = {
    "polygon not filled": [_kp(1, _POLY % (_SQUARE, "(fill none)")), _kt(2, 1, 1, 2, 1.2)],
    "polygon with an arc": [_kp(1, _POLY % (_CAVE, "(fill yes)")), _kt(2, 2, 0, 4, 0)],
    "corner ratio above one half": [_kp(1, 'smd roundrect (at 0 0) (size 2 1) (layers "F.Cu") (roundrect_rratio 1)'), _kt(2, 0, 0.8, 0, 3)],
    "fills of one zone at a corner": [_kt(2, 0.5, 0.5, 1, 0.5), _kt(3, 6, 6, 7, 6), _kz(4, (0, 0, 3, 3), (3, 3, 7, 7))],
    "fills of one zone that overlap": [_kt(2, 0.5, 0.5, 1, 0.5), _kt(3, 6, 6, 7, 6), _kz(4, (0, 0, 3.5, 3.5), (3, 3, 7, 7))],
    "via flashed at its ends only": [_kv(1, "(start_end_only yes)"), _kt(2, 0.45, 0, 3, 0, "In1.Cu")],
    "via with a back drill": [_kv(1, '(backdrill (size 0.4) (layers "B.Cu" "In2.Cu"))'), _kt(2, 0.45, 0, 3, 0, "B.Cu")],
    "via machined from the back": [_kv(1, "(back_post_machining counterbore (size 0.4) (depth 0.3))"), _kt(2, 0.45, 0, 3, 0, "B.Cu")],
    "pad with a back drill": [_kp(1, _THT % '(backdrill (size 0.7) (layers "B.Cu" "In2.Cu"))'), _kt(2, 0.75, 0, 3, 0, "B.Cu")],
    "surface pad on both sides": [_kp(1, 'smd rect (at 0 0) (size 1 1) (layers "F.Cu" "B.Cu")'), _kt(2, 0, 0, 3, 0, "B.Cu")],
    "via ring tokens in the other order": [_kv(1, "(keep_end_layers yes) (remove_unused_layers yes)"), _kt(2, 0.45, 0, 3, 0, "B.Cu")],
    "via with the end layers kept only": [_kv(1, "(keep_end_layers yes)"), _kt(2, 0.45, 0, 3, 0, "In1.Cu")],
    "via with unused rings not removed": [_kv(1, "(remove_unused_layers no) (keep_end_layers yes)"), _kt(2, 0.45, 0, 3, 0, "In1.Cu")],
    "via not named blind": [_kv(1, "(remove_unused_layers yes) (keep_end_layers yes)", '"F.Cu" "In1.Cu"'), _kt(2, 0.45, 0, 3, 0, "In1.Cu")],
    "pad ring tokens in the other order": [_kp(1, _THT % "(keep_end_layers yes) (remove_unused_layers yes)"), _kt(2, 0.75, 0, 3, 0, "B.Cu")],
    "pad with both tokens no": [_kp(1, _THT % "(remove_unused_layers no) (keep_end_layers no)"), _kt(2, 0.75, 0, 3, 0, "B.Cu")],
    "fill off the layers of its zone": [_kt(1, 0.5, 0, 1, 0, "B.Cu"), _kt(2, 3, 0, 4, 0, "B.Cu"),
                                       _kz(3, (-1, -1, 5, 1)).replace('(filled_polygon (layer "F.Cu")', '(filled_polygon (layer "B.Cu")')],
    "zone with two net names": [_kt(1, 0.5, 0, 1, 0), _kt(2, 3, 0, 4, 0), _kp(5, _SMALL, 20, net="B"), _kz(3, (-1, -1, 5, 1)).replace('(net "A")', '(net "A") (net_name "B")')],
    "track that takes the net of a pad": [_kp(9, _SMALL, 5, net="B"), _kz(7, (0, -1, 3, 1)), _kz(8, (7, -1, 10, 1)), _kt(4, 0.5, 0, 1, 0), _kt(5, 8.5, 0, 9, 0), _kt(6, 2, 0, 8, 0)],
}


@needs_kicad
@pytest.mark.parametrize("nodes", _ROWS.values(), ids=_ROWS)
def test_nothing_is_joined_that_kicad_keeps_apart(tmp_path: Path, nodes: list[str]) -> None:
    found = _kicad(tmp_path, nodes)
    assert found.unclear or found.count >= found.links + 1
    assert found.count >= found.links + 1 or found.foreign  # a net KiCad changed is never compared, whatever its number


_RECT = 'smd rect (at 0 0) (size 1 1) (layers "F.Cu")'
_LEAVE = [_kt(903, 0.595, 0, 3, 0), _kt(904, 0.607, 0, 0.607, -4)]


@needs_kicad
@pytest.mark.parametrize("beside", [0.05, 0.15, 0.2, 0.23])
def test_the_round_end_of_an_arc_at_a_rectangular_pad_is_not_read_as_joined(tmp_path: Path, beside: float) -> None:
    x = 100.5 + beside
    found = _kicad(tmp_path, [_kp(1, _RECT), f'(arc (start {x} 100) (mid {x + 1} 100.3) (end {x + 2} 101) (width 0.5) (layer "F.Cu") (net "A") {_id(2)})'])
    assert found.count >= found.links + 1


@needs_kicad
def test_an_arc_whose_line_ends_in_a_rectangular_pad_is_not_read_as_joined(tmp_path: Path) -> None:
    """Delta review 3: it starts 0.14 mm from the middle of the pad, and KiCad keeps the two apart."""
    found = _kicad(tmp_path, [_kp(1, _RECT), f'(arc (start 100.134 99.975) (mid 100.371 100.788) (end 99.637 101.21) (width 0.25) (layer "F.Cu") (net "A") {_id(2)})'])
    assert found.links == 1 and found.count == 2


def _arc(k: int, start: str, mid: str, end: str) -> str:
    return f'(arc (start {start}) (mid {mid}) (end {end}) (width 0.5) (layer "F.Cu") (net "A") {_id(k)})'


@pytest.mark.parametrize(("other", "count"), [
    (_t(3, 2, 4, 1), 1), (_t(3, 2.00001, 4, 1), 2), (_t(3, 1.9, 4, 1.05), 2), (_t(3, 1, 1.01, 0.3), 2), (_t(3, 2.3, 4, 1), 2), (_p(1, 0), 2),
    (_v(3, 0), 2), (_v(3, 0.25), 2), (_v(3, 0.4), 2), (_v(3, 1), 2), (_v(3, 0).replace("(size 0.6)", "(size 9)"), 2),
    (_arc(3, "2 1", "3 1.3", "4 1"), 1), (_arc(3, "2.00001 1", "3 1.3", "4 1"), 2), (_arc(3, "0 1", "1 0.3", "2 0"), 2)],
    ids=["track at an end", "track 10 nm beside", "end on a track", "track on its middle", "round end only", "pad", "via at an end", "end in a via", "round end in a via", "via on its middle", "within a via",
         "arc at an end", "10 nm beside", "arcs that cross"])
def test_an_arc_joins_only_what_kicad_cannot_miss(other: str, count: int) -> None:
    assert _count(_arc(2, "0 0", "1 0.3", "2 1"), other) == count


def test_a_refusal_at_an_arc_says_how_arcs_are_read() -> None:
    arc = _arc(2, "0 0", "1 0.3", "2 1")
    assert ng.ARC_CLAUSE in ng._groups(_tree(arc, _v(3, 0)), {"A": 0})["A"].unclear
    assert "arc" not in ng._groups(_tree(_t(1, 0, 1), _t(2, 3, 4)), {"A": 0})["A"].unclear
    assert "arc" not in ng._groups(_tree(arc, _t(3, 2, 4, 1)), {"A": 1})["A"].unclear  # fewer groups than KiCad: not the arc


@pytest.mark.parametrize(("mid", "count"), [("0.0005 0", 2), ("0.0015 0.00001", 1)])
def test_an_arc_with_a_leg_below_a_micrometre_joins_nothing(mid: str, count: int) -> None:
    assert _count(_arc(2, "0 0", mid, "2 0.1"), _t(3, 2, 4, 0.1)) == count


def test_an_arc_joins_a_fill_one_of_its_ends_lies_in() -> None:
    arc, far = _arc(2, "0 0", "1 0.3", "2 1"), _t(5, 1, 1.01, 0.3)
    assert _count(arc, _z(4, (1.5, 0.5, 5, 5)), _t(3, 3, 4, 3)) == 1
    assert _count(arc, _z(4, (0.5, -1, 1.5, 0.9)), far) == 2
    assert _count(arc, _z(4, (2, 0.5, 5, 5)), _t(3, 3, 4, 3)) == 2  # its end is on the edge only


@pytest.mark.parametrize(("rest", "count"), [("(mid -1 0.3) (end 0 0.6)", 2), ("(mid -1 0.6) (end 0 1.2)", 1), ("(mid -0.1 0.3) (end 0 0.6)", 2), ("(mid -0.1 0.6) (end 0 1.2)", 1)],
                         ids=["near each other", "apart", "near each other and shallow", "apart and shallow"])
def test_an_arc_whose_ends_are_near_each_other_is_not_surely_joined_to_a_wide_track(rest: str, count: int) -> None:
    arc = f'(arc (start 0 0) {rest} (width 0.1) (layer "F.Cu") (net "A") {_id(2)})'
    assert _count(arc, _t(3, 0, 0.3).replace("(width 0.2)", "(width 2)")) == count
    flat = f'(arc (start 0 0) (mid 1.5 0) (end 3 0) (width 2) (layer "F.Cu") (net "A") {_id(3)})'
    assert _count(arc, flat) == _count(flat, arc) == count


@needs_kicad
@pytest.mark.parametrize(("arc", "items"), [
    ("(start 100.7 99.7) (mid 101.7 99.4) (end 102.7 98.5) (width 0.5)", [_kp(901, _RECT), *_LEAVE]),
    ("(start 100.248 99.647) (mid 101.402 98.336) (end 100.216 97.053) (width 0.25)", [_kp(901, _RECT), *_LEAVE]),
    ("(start 100.6478 99.1144) (mid 100.0816 98.975) (end 99.6921 99.4089) (width 0.5)", [_kv(901), *_LEAVE]),
    ("(start 100.355957 100.053799) (mid 99.64 100) (end 100.355957 99.946201) (width 0.1)", [_kt(901, 0.35, 0, 0.65, 0).replace("(width 0.2)", "(width 2)"), _kt(903, 0.63, 0, 8, 0)]),
    ("(start 100 100) (mid 99.999765 99.99997) (end 99.999765 99.999968) (width 0.1)", [_kt(901, 0.5, 0, 1.01, 0).replace("(width 0.2)", "(width 2)"), _kt(903, 0.99, 0, 8, 0)]),
    ("(start 100 100) (mid 100.001515 100) (end 100.001738 100.001546) (width 0.1)", [_kt(901, 0, 0, 1.01, 0).replace("(width 0.2)", "(width 2)"), _kt(903, 0.99, 0, 8, 0)])],
    ids=["round end at a pad", "line in a pad", "at a via", "under a wide track", "of nanometres", "of micrometres"])
def test_an_arc_kicad_misses_does_not_let_a_snap_pass(tmp_path: Path, arc: str, items: list[str]) -> None:
    """Delta reviews 2 to 7: tracks leave what only an arc still overlaps, and a chamfered pad closes in exchange."""
    def vcc(node: str) -> str:
        return node.replace('(net "A")', '(net 1 "VCC")' if node.startswith("(footprint") else "(net 1)")
    chamfered = 'smd roundrect (at 0 0) (size 2 2) (layers "F.Cu") (roundrect_rratio 0) (chamfer_ratio 0.1) (chamfer top_left)'
    nodes = [f'(arc {arc} (layer "F.Cu") (net "A") {_id(902)})', *items, _kt(905, 20, 0, 24, 0), _kt(906, 24, -0.02, 30, -0.02), _kp(907, chamfered, 22.5, -1.11)]
    pcb = _snap_board(tmp_path, *map(vcc, nodes))
    found = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", max_miss_mm=0.03)
    assert found["status"] == "refused" and "unconnected on VCC" in found["reason"], found


@needs_kicad
def test_a_net_that_kicad_renames_on_load_is_not_compared(tmp_path: Path) -> None:
    """KiCad reads ``~RST`` of an old file as ``~{RST}``: R1 overlaps R2 before and R3 after."""
    def groups(x: float) -> dict:
        def pad(k: int, at: float) -> str:
            return (f'(footprint "x" (layer "F.Cu") (tedit 0) {_id(k + 100)} (at {100 + at} 100) (fp_text reference "R{k}" (at 0 0) (layer "F.SilkS") '
                    f'(effects (font (size 1 1) (thickness 0.15))) {_id(k + 200)}) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "~RST") {_id(k)}))')
        board = ('(kicad_pcb (version 20210424) (generator pcbnew) (general (thickness 1.6)) (paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) '
                 f'(37 "F.SilkS" user)) (net 0 "") (net 1 "~RST") {pad(1, x)} {pad(2, 5)} {pad(3, 10)})')
        return ng.groups_of(parse_string(board), {"~RST": 1})
    [found] = ng.opened(groups(4.5), groups(9.5))
    assert "~{RST}" in found["text"] and "let KiCad 10 save the board" in found["text"]


@needs_kicad
def test_a_renamed_net_without_a_pad_is_told_by_the_net_names(tmp_path: Path) -> None:
    board = ('(kicad_pcb (version 20210424) (generator pcbnew) (general (thickness 1.6)) (paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
             '(net 0 "") (net 1 "~RST") (segment (start 100 100) (end 101 100) (width 0.2) (layer "F.Cu") (net 1)) (segment (start 105 100) (end 106 100) (width 0.2) (layer "F.Cu") (net 1)))')
    groups = ng.groups_of(parse_string(board), {"~RST": 1})
    [found] = ng.opened(groups, groups)
    assert "has other net names: ~RST in the file, ~{RST} in the copy" in found["text"] and "let KiCad 10 save the board" in found["text"]


def _renamed_board(*nodes: str) -> tuple:
    """A board of KiCad 5 names and the copy KiCad makes of it, as trees."""
    pads = [_p(1, 0, net="~RST"), *nodes]
    return _tree(*pads), _tree(*(n.replace('"~RST"', '"~{RST}"') for n in pads))


def test_an_old_name_that_becomes_one_the_board_has_is_told_by_the_pads() -> None:
    """No name is new in the copy, so the names alone do not tell; the track of the old name follows the pad and is no contact."""
    root, saved = _renamed_board(_p(2, 5, "R2", net="~{RST}"), _t(3, 8, 9, net="~RST"))
    why = ng._renetted(root, saved)
    assert set(why) == {"~RST", "~{RST}"} and all(text.startswith(ng._IN_COPY) for text in why.values()), why


def test_a_contact_beside_a_renamed_net_is_still_told_as_a_contact() -> None:
    root, saved = _renamed_board(_t(3, 8, 9, net="A"), _p(2, 8, "R2", net="B"))
    next(n for n in saved.children if not n.is_atom and n.name == "segment").find_child("net").set_value(0, "B")
    why = ng._renetted(root, saved)
    assert why["~RST"].startswith(ng._IN_COPY)
    assert "net A and KiCad B" in why["A"] and why["A"] == why["B"] and not why["A"].startswith(ng._IN_COPY)


def test_the_reason_and_the_advice_are_of_the_same_side() -> None:
    """The count does not fit before, and copper of another net is at the net after."""
    [text] = _found([*PADS, _t(4, 0, 5)], [*PADS, _t(4, 0, 5), _t(9, 9, 10, net="B")], (2, 2))
    assert "may touch" in text and "clear that contact" in text


def test_a_net_without_an_item_in_the_copy_is_not_compared() -> None:
    nothing = ng._groups(_tree(_p(1, 0, net="B")), {"A": 1})
    [found] = ng.opened(nothing, nothing)
    assert "has no item on it" in found["text"]


@needs_kicad
def test_an_item_without_a_uuid_is_not_known_by_the_one_kicad_makes_up(tmp_path: Path) -> None:
    fixed = [_kp(1, _SMALL), _kp(2, _SMALL, 5), _kp(3, _SMALL, 10)]
    old, new = (_kicad(tmp_path, [*fixed, _kt(4, 0, 0, end, 0).replace(_id(4), "")]) for end in (5, 5.1))
    assert _uid(1).replace("-", "") in "".join(old.group_of) and any(k.startswith("=") for k in old.group_of)
    [found] = ng.opened({"A": old}, {"A": new})
    assert "has no uuid of its own" in found["text"]


@needs_kicad
def test_coordinates_finer_than_a_nanometre_are_the_same_place(tmp_path: Path) -> None:
    tracks = [_kt(k, 1.12345678 + k / 7, k, 1.9876543 + k / 7, k) for k in range(1, 60)]
    assert _kicad(tmp_path, tracks).foreign == ""


def test_a_board_kicad_does_not_save_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kicad_cli, "_run", lambda args, timeout=None: SimpleNamespace(returncode=1, stdout="", stderr="no"))
    with pytest.raises(kicad_cli.KicadCliError, match="upgrade exited 1"):
        kicad_cli.resave(tmp_path / "b.kicad_pcb")


@needs_kicad
def test_a_blind_via_spans_the_stack_not_the_order_of_the_file(tmp_path: Path) -> None:
    nodes = [_kv(1, layers='"F.Cu" "In1.Cu"', kind="blind"), _kt(2, 0, 0, 3, 0, "B.Cu"), _kt(3, 0, 0, 0, 3, "In1.Cu")]
    found = _kicad(tmp_path, nodes, _FILE_ORDER)
    assert (found.unclear, found.count, found.links) == ("", 2, 1)


@needs_kicad
@pytest.mark.parametrize("named", ['"F.Cu"', '"F.Mask"'])
def test_a_plated_pad_is_on_every_layer_whatever_its_layers_say(tmp_path: Path, named: str) -> None:
    """Issue 617. A pad that is left out would lower the number of groups, which can hide an open link."""
    plated = _kp(1, (_THT % "").replace('"*.Cu"', named))
    joined = _kicad(tmp_path, [plated, _kt(2, 0.75, 0, 3, 0, "B.Cu"), _kt(3, 9, 9, 10, 9)])
    assert (joined.count, joined.links) == (2, 1) and (not joined.unclear or "Mask" in named)  # KiCad takes the number from a pad named on the mask only: refused
    beside = _kicad(tmp_path, [plated, _kt(2, 0.75, 0, 3, 0, "B.Cu"), _kt(3, 9, 9, 10, 9), _kt(4, 0, 0.7, 0, 3, "B.Cu", net="B"), _kp(5, _SMALL, 20, net="B")])
    assert beside.foreign


@pytest.mark.parametrize("named", ['"F.Cu"', '"F.Mask"'])
def test_the_reader_itself_puts_a_plated_pad_on_every_layer(named: str) -> None:
    """KiCad's copy names every layer already, so the test above does not see how the reader decides."""
    plated = _kp(1, (_THT % "").replace('"*.Cu"', named))
    found = ng._groups(_tree(plated, _kt(2, 0.75, 0, 3, 0, "B.Cu")), {"A": 0})["A"]
    assert found.count == 1 and len(found.pads) == 1 and found.pads <= set(found.group_of)


@needs_kicad
def test_plain_items_are_joined_as_kicad_joins_them(tmp_path: Path) -> None:
    """The rows above without what makes them special: the reader is not merely blind."""
    nodes = [_kp(1, _POLY % (_SQUARE, "(fill yes)")), _kt(2, 1, 1, 2, 1.2), _kp(3, _THT % "", 10), _kt(4, 10.75, 0, 13, 0, "B.Cu"),
             _kp(5, 'smd roundrect (at 0 0) (size 2 1) (layers "F.Cu") (roundrect_rratio 0.5)', 20), _kt(6, 20.9, 0, 23, 0)]
    found = _kicad(tmp_path, nodes)
    assert (found.unclear, found.count, found.links) == ("", 3, 2)


@needs_kicad
def test_two_errors_that_cancel_in_the_count_do_not_let_a_snap_pass(tmp_path: Path) -> None:
    """Review 1: the snap leaves the frame of a pad that is not filled, and another track reaches a chamfered pad: 4 open links before and after."""
    def vcc(node: str) -> str:
        return node.replace('(net "A")', '(net 1 "VCC")' if node.startswith("(footprint") else "(net 1)")
    chamfered = 'smd roundrect (at 0 0) (size 2 2) (layers "F.Cu") (roundrect_rratio 0) (chamfer_ratio 0.1) (chamfer top_left)'
    nodes = [_kp(901, _POLY % (_SQUARE, "(fill none)")), _kt(903, 2.857, 0, 1.2, 0), _kt(904, 2.845, 0, 2.845, -2.4), _kt(905, 20, 0, 24, 0),
             _kt(906, 24, -0.02, 30, -0.02), _kp(907, chamfered, 22.5, -1.11)]
    pcb = _snap_board(tmp_path, *map(vcc, nodes))
    found = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", max_miss_mm=0.03)
    assert found["status"] == "refused" and "unconnected on VCC" in found["reason"], found


_STACK = ('thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1 1)) '
          '(layer "B.Cu" (shape rect) (size 1 1) (offset 2 0)))')
_BACK = 'smd rect (at 0 0) (size 1 1) (layers "B.Cu")'
_JUMPER = (f'(footprint "x" (layer "F.Cu") {_id(600)} (at 100 100) (duplicate_pad_numbers_are_jumpers yes) (property "Reference" "J1" (at 0 0) (layer "F.SilkS") {_id(601)}) '
           f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "A") {_id(1)}) (pad "1" smd rect (at 3 0) (size 1 1) (layers "F.Cu") {_id(2)}))')


@needs_kicad
@pytest.mark.parametrize(("fixed", "before", "after"), [
    ([_kp(1, _SMALL), _kp(2, _SMALL, 5), _kp(3, _SMALL, 10)], _kt(4, 0, 0, 5, 0, net=""), _kt(4, 5, 0, 10, 0, net="")),
    ([_kp(1, _STACK), _kp(2, _BACK, 6), _kp(3, _BACK, 12)], _kt(4, 2.2, 0, 6, 0, "B.Cu", net=""), _kt(4, 6, 0, 12, 0, "B.Cu", net="")),
    ([_kp(1, _SMALL), _kp(2, 'thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "F.Cu" "*In.Cu")', 5), _kp(3, 'thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")', 10),
      _kp(5, 'thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")', 15)], _kt(4, 5, 0, 10, 0, "In1.Cu", net=""), _kt(4, 10, 0, 15, 0, "In1.Cu", net="")),
    ([_JUMPER, _kp(5, _SMALL, 8), _kp(6, _SMALL, 14)], _kt(4, 3, 0, 8, 0, net=""), _kt(4, 8, 0, 14, 0, net="")),
], ids=["track", "padstack with an offset", "inner layers by a wildcard", "jumper partner without a net"])
def test_copper_without_a_net_is_read_with_the_net_kicad_gives_it(tmp_path: Path, fixed: list[str], before: str, after: str) -> None:
    """The file names no net on the track; it joins two pads before and two others after."""
    old, new = (_kicad(tmp_path, [*fixed, node]) for node in (before, after))
    assert old.links and new.links
    assert ng.opened({"A": old}, {"A": new}) != []


@needs_kicad
def test_a_via_ring_kicad_reads_otherwise_does_not_let_a_snap_pass(tmp_path: Path) -> None:
    """Review 2: ``keep_end_layers`` before ``remove_unused_layers``; the via keeps no ring, and a chamfered pad closes in exchange."""
    def vcc(node: str) -> str:
        return node.replace('(net "A")', '(net 1 "VCC")' if node.startswith("(footprint") else "(net 1)")
    chamfered = 'smd roundrect (at 0 0) (size 2 2) (layers "F.Cu") (roundrect_rratio 0) (chamfer_ratio 0.1) (chamfer top_left)'
    nodes = [_kv(901, "(keep_end_layers yes) (remove_unused_layers yes)"), _kt(903, 0.245, 0, 1.8, 0, "B.Cu"), _kt(904, 0.257, 0, 0.257, -2.4, "B.Cu"),
             _kt(905, 20, 0, 24, 0), _kt(906, 24, -0.02, 30, -0.02), _kp(907, chamfered, 22.5, -1.11)]
    pcb = _snap_board(tmp_path, *map(vcc, nodes))
    found = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", max_miss_mm=0.03)
    assert found["status"] == "refused" and "unconnected on VCC" in found["reason"], found


@needs_kicad
def test_an_import_on_a_project_that_ignores_open_links_proves_nothing(tmp_path: Path) -> None:
    def board(name: str, track: str, severity: str) -> Path:
        pcb = tmp_path / severity / f"{name}.kicad_pcb"
        pcb.parent.mkdir(exist_ok=True)
        write_layer.save(parse_string(_HEAD % (_ORDER, " ".join([_kp(1, _SMALL), _kp(2, _SMALL, 5), _kp(3, _SMALL, 10), track]))), pcb)
        write_layer.save_project({"board": {"design_settings": {"rule_severities": {"unconnected_items": severity}}}, "meta": {"version": 3}}, pcb.with_suffix(".kicad_pro"))
        return pcb
    for severity in ("error", "ignore"):
        old, new = board("b", _kt(4, 0, 0, 5, 0), severity), board("a", _kt(4, 5, 0, 10, 0), severity)
        if severity == "error":
            assert "were joined and are not any more" in si._drc_problem(old, new, write_layer.load(new), set(), set())[0][0]
        else:
            with pytest.raises(checkpoint.Failed, match="unconnected_items to ignore"):
                si._drc_problem(old, new, write_layer.load(new), set(), set())


@needs_kicad
@pytest.mark.parametrize("uid", [_id(4), ""], ids=["uuid", "no uuid"])
def test_a_track_that_lands_on_another_net_has_opened_its_own(tmp_path: Path, uid: str) -> None:
    """KiCad gives the track the net of the pad it lands on, so it is gone from its own net and the number stays."""
    fixed = [_kp(1, _SMALL), _kp(2, _SMALL, 5), _kp(3, _SMALL, 0, 9, net="B")]
    old, new = (_kicad(tmp_path, [*fixed, _kt(4, 0, y, 2, y).replace(_id(4), uid)]) for y in (0, 9))
    assert old.unclear == "" and (old.links, new.links) == (1, 1)
    [found] = ng.opened({"A": old}, {"A": new})
    assert "net A and KiCad B" in found["text"] and "clear that contact" in found["text"]


def test_foreign_copper_on_either_side_stops_the_shortcut() -> None:
    touching = _t(4, 0, 5, net="B")
    for nodes in (([*PADS, touching], PADS), (PADS, [*PADS, touching])):
        [text] = _found(*nodes, (2, 2))
        assert "may touch" in text
    before = ng._groups(_tree(*PADS, touching), {"A": 2})
    assert ng.renamed(before, {"A": "N"})["N"].foreign


@pytest.mark.parametrize("net", ["", "B"])
def test_copper_of_no_net_or_another_net_at_the_net_is_never_compared(net: str) -> None:
    """KiCad gives such a track the net of the pads it touches: it joins R1 and R2 before, R2 and R3 after."""
    before, after = [*PADS, _t(4, 0, 5, net=net)], [*PADS, _t(4, 5, 10, net=net)]
    for nodes in (after, before):
        [text] = _found(before, nodes, (1, 1))
        assert "may touch" in text and "cannot be compared" in text and "clear that contact first" in text
    beside = [*PADS, _t(4, 0, 5, y=3, net=net)]
    assert _found(beside, beside, (2, 2)) == []


@pytest.mark.parametrize(("nodes", "flagged"), [
    ([_v(1, 0), _z(5, (-1, -1, 1, 1), net="B")], True), ([_t(1, 0, 1), _z(5, (-1, -1, 1, 1), net="B")], False), ([_p(1, 0), _p(2, 0.5, "R2", net="B")], False),
    ([_v(1, 0, '(remove_unused_layers yes) (zone_layer_connections "B.Cu")'), _z(5, (-1, -1, 1, 1), net="B")], False),
    ([_v(1, 0, '(remove_unused_layers yes) (zone_layer_connections "F.Cu")'), _z(5, (0.25, -1, 1, 1), net="B")], True),
    ([_v(1, 0, "(remove_unused_layers yes)"), _t(2, 0.35, 2, net="B")], False), ([_v(1, 0), _t(2, 0.35, 2, net="B")], True),
    ([_v(1, 0, "(token_of_kicad_11 yes)"), _t(2, 0.35, 2, net="B")], True),
    ([_t(1, 0, 1), '(gr_line (start 0 0) (end 0 5) (stroke (width 0.2)) (layer "F.Cu"))'], True), ([_t(1, 0, 1), '(gr_circle (center 5 0) (end 6 0) (stroke (width 0.1)) (layer "F.Cu"))'], False),
    ([_t(1, 0, 1), '(gr_line (start 0 0) (end 0 5) (stroke (width 0.2)) (layer "F.SilkS"))'], False),
    ([_t(1, 0, 1), '(gr_arc (start 9 9) (mid 9.5 9.2) (end 10 9) (stroke (width 0.2)) (layer "F.Cu"))'], True)],
    ids=["via in a fill", "track in a fill", "two pads", "via without a ring there", "via whose ring reaches a fill", "track beside a hole", "track on a ring", "track on an unread via", "graphic", "graphic beside", "silk", "graphic with an arc"])
def test_which_foreign_copper_counts(nodes: list[str], flagged: bool) -> None:
    assert bool(ng._groups(_tree(*nodes), {"A": 0})["A"].foreign) is flagged


@pytest.mark.parametrize("more", ["(padstack (mode front_inner_back))", "(token_of_kicad_11 yes)", "(size 0.6)"])
def test_an_item_with_a_token_that_is_not_known_joins_nothing(more: str) -> None:
    assert _count(_v(1, 0, more), _t(2, 0, 3)) == 2
    assert _count(_p(1, 0, shape=f"rect (at 0 0) (size 1 1) {more.replace('0.6', '1 1')}"), _t(2, 0, 3)) == 2
    assert _count(_t(1, 0, 1).replace("(width 0.2)", f"(width 0.2) {more.replace('(size 0.6)', '(width 0.2)')}"), _t(2, 0, 3)) == 2


def test_a_pad_that_cannot_be_read_joins_nothing() -> None:
    assert _count(_p(1, 0, layers='"F.Cu" "Inner1.Cu"'), _t(2, 0, 3)) == 2


def test_an_item_with_two_uuids_is_not_known_by_one() -> None:
    before, after = ([*PADS[:2], _v(4, x).replace(_id(4), _id(4) + _id(8))] for x in (0.0, 0.1))
    assert _count(*before) == 3  # and an unproven token joins nothing
    assert any("has no uuid of its own" in t for t in _found(before, after, (2, 2)))


def test_the_groups_must_be_certain_after_the_write_too() -> None:
    before = [*PADS, _t(4, 0, 5)]
    [text] = _found(before, [*PADS, _t(4, 0, 5), _t(5, 5, 6), _v(6, 5.5, "(token_of_kicad_11 yes)")], (1, 1))
    assert "cannot be compared" in text


def test_a_changed_jumper_setting_is_a_change() -> None:
    def nodes(more: str) -> list[str]:
        return [PADS[0].replace("(at 0 0) (property", f"(at 0 0) {more} (property", 1), *PADS[1:]]
    assert _found(nodes(""), nodes(""), (7, 7)) == []
    assert _found(nodes(""), nodes("(duplicate_pad_numbers_are_jumpers yes)"), (7, 7)) != []


def test_equal_items_on_each_other_are_counted_one_by_one() -> None:
    twice = [_t(None, 0, 1), _t(None, 0, 1)]
    assert len(ng._groups(_tree(*twice), {"A": 0})["A"].group_of) == 2


def _gr(body: str, net: str = "B") -> str:
    return f'({body} (layer "F.Cu") (net "{net}") {_id(77)})'


@pytest.mark.parametrize(("item", "near", "far"), [
    (_p(2, 0, "R2", net="B", shape="circle (at 0 0) (size 1 1) (drill 2)").replace(" smd ", " thru_hole "), 1.05, 1.2),
    (_gr("gr_line (start 0 -5) (end 0 5) (stroke (width 1))"), 0.55, 0.7), (_gr("gr_circle (center 0 0) (end 2 0) (stroke (width 0.2))"), 2.15, 5),
    (_p(2, 0, "R2", net="B", shape='custom (at 0 0) (size 0.2 0.2) (options (clearance outline) (anchor rect)) (primitives (gr_poly (pts (xy -1 -1) (xy 1 -1) (xy 1 1) (xy -1 1)) (width 0.4) (fill yes)))'), 1.25, 1.4),
    (_p(2, 0, "R2", net="B", shape='custom (at 0 0) (size 0.2 0.2) (options (clearance outline) (anchor rect)) (primitives (gr_line (start -2 0) (end 2 0) (width 0.4)))'), 2.05, 3),
    (_p(2, 0, "R2", net="B", shape="trapezoid (at 0 0) (size 1 1) (rect_delta 0 0.5)"), 0.6, 2)],
    ids=["hole wider than the ring", "line width", "circle", "polygon line width", "custom pad with a line", "trapezoid"])
def test_foreign_copper_is_never_read_too_small(item: str, near: float, far: float) -> None:
    """``near`` and ``far``: where a track of the net begins, its round end 0.1 before that.
    The trapezoid's right side runs from (0.25, -0.5) to (0.75, 0.5), or mirrored: a slope of 1 in 2 through (0.5, 0), so a round end of
    radius 0.1 on y 0 reaches it up to x = 0.5 + 0.1 * sqrt(1.25) = 0.612. ``one_axis_trapezoid`` in ``test_pad_drawing`` compares that outline with pcbnew."""
    assert ng._groups(_tree(_t(1, near, 9), item), {"A": 0})["A"].foreign
    assert not ng._groups(_tree(_t(1, far, 9), item), {"A": 0})["A"].foreign


def test_the_reach_of_a_circle_and_of_a_padstack_is_not_read_too_small() -> None:
    circle = _gr("gr_circle (center 0 0) (end 2 0) (stroke (width 0.2))")
    assert ng._groups(_tree(_t(1, -9, -2.15), circle), {"A": 0})["A"].foreign
    stack = (_p(2, 0, "R2", net="B", layers='"*.Cu"', shape='circle (at 0 0) (size 1 1) (drill 0.5) (padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1 1)) '
                                                        '(layer "B.Cu" (shape rect) (size 1 1) (offset 2 0)))').replace(" smd ", " thru_hole "))
    assert ng._groups(_tree(_t(1, 2.4, 9, layer="B.Cu"), stack), {"A": 0})["A"].foreign


def test_a_pad_on_an_unread_layer_makes_every_net_uncertain() -> None:
    assert "is not read" in ng._groups(_tree(_t(1, 50, 51), _p(2, 0, "R2", net="B", layers='"F.Cu" "Inner1.Cu"')), {"A": 0})["A"].foreign


@pytest.mark.parametrize(("shape", "count"), [
    ("roundrect (at 0 0) (size 2 1) (roundrect_rratio 0) (chamfer_ratio 0.5) (chamfer top_left)", 1), ("roundrect (at 0 0) (size 2 1) (roundrect_rratio 0) (chamfer_ratio 0.6) (chamfer top_left)", 2),
    ("rect (at 0 0) (size 2 1) (chamfer_ratio 0.4) (chamfer top_left)", 1), ("rect (at 0 0) (size 2 1) (chamfer top_left)", 2),
    ("trapezoid (at 0 0) (size 1 1) (rect_delta 0 0.9)", 1), ("trapezoid (at 0 0) (size 1 1) (rect_delta 0 1)", 2)])
def test_a_shape_beyond_what_is_proven_joins_nothing(shape: str, count: int) -> None:
    assert _count(_p(1, 0, shape=shape), _t(2, 0, 3)) == count


def test_a_chamfered_rectangle_is_not_read_as_a_rectangle() -> None:
    assert _count(_p(1, 0, shape="rect (at 0 0) (size 2 1) (chamfer_ratio 0.4) (chamfer top_left)"), _t(2, 1.05, 3)) == 2


def test_a_pad_that_may_have_no_ring_joins_with_its_hole_only() -> None:
    def pad(more: str) -> str:
        return _p(1, 0, shape=f"circle (at 0 0) (size 2 2) (drill 0.6) {more}", layers='"*.Cu"').replace(" smd ", " thru_hole ")
    beside = _t(2, 0.9, 3)
    assert _count(pad(""), beside) == 1 and _count(pad("(remove_unused_layers yes)"), beside) == 2
    assert _count(pad("(remove_unused_layers yes) (keep_end_layers yes)"), beside) == 1


def test_fills_that_are_not_proven_join_nothing() -> None:
    ends = [_t(1, 0, 1), _t(2, 9, 10)]
    zone = _z(5, (0, -1, 10, 1))
    assert _count(*ends, zone) == 1
    assert _count(*ends, zone.replace('(filled_polygon (layer "F.Cu")', '(filled_polygon (layer "F.Cu") (token_of_kicad_11 yes)')) == 2
    twice = zone.replace("(filled_polygon", "(polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))) (filled_polygon")
    assert _count(*ends, twice) == 2  # a zone with two outlines
    ends = [_t(1, 0, 1), _t(3, 0, 1, -0.3), _t(2, 9, 10), _t(4, 9, 10, -0.3)]
    crossed = "(pts (xy 0 -1) (xy 10 1) (xy 10 -1) (xy 0 1))"
    assert _count(*ends, f'(zone (net "A") (layer "F.Cu") {_id(5)} (polygon (pts (xy 0 -1) (xy 10 -1) (xy 10 1) (xy 0 1))) (filled_polygon (layer "F.Cu") {crossed}))') == 4


def test_two_fills_join_at_a_real_corner_or_a_clear_overlap_only() -> None:
    ends = [_t(1, 0.5, 1), _t(2, 9, 9.5)]

    def ring(k: int, *points: tuple) -> str:
        pts = f'(pts {" ".join(f"(xy {x} {y})" for x, y in points)})'
        return f'(zone (net "A") (layer "F.Cu") {_id(k)} (polygon {pts}) (filled_polygon (layer "F.Cu") {pts}))'
    left = ring(5, (0, -1), (5, -1), (5, 0), (5, 1), (0, 1))  # (5, 0) lies on a straight side of both
    right = ring(6, (5, -2), (10, -2), (10, 2), (5, 2), (5, 0))
    assert _count(*ends, left, right) == 2
    assert _count(*ends, _z(5, (0, -1, 5.002, 1)), _z(6, (5, -2, 10, 2))) == 2 and _count(*ends, _z(5, (0, -1, 5.02, 1)), _z(6, (5, -2, 10, 2))) == 1


def test_a_fill_that_reaches_out_of_its_outline_meets_only_what_is_near_the_outline() -> None:
    """KiCad looks a fill's neighbours up by the box round the zone's outline."""
    def zone(k: int, fill: tuple, outline: str) -> str:
        return _z(k, fill).replace(_z(k, fill).split("(polygon ")[1].split(") (filled")[0], outline, 1)
    box = "(pts (xy 0 -1) (xy 5 -1) (xy 5 1) (xy 0 1))"
    assert _count(_t(1, 0, 1), _t(2, 5.05, 6), zone(5, (0, -1, 6, 1), box)) == 1
    assert _count(_t(1, 0, 1), _t(2, 5.2, 6), zone(5, (0, -1, 6, 1), box)) == 2
    assert _count(_t(1, 0, 1), _t(2, 3, 4), zone(5, (0, -1, 6, 1), box.replace("(xy 5 1)", "(arc (start 5 -1) (mid 5.5 0) (end 5 1))"))) == 1
    assert _count(_t(1, 0, 1), _t(2, 3, 4), zone(5, (0, -1, 6, 1), "(pts)")) == 2  # no outline to go by


def test_fills_joined_to_each_other_only_leave_the_net_unclear() -> None:
    nodes = [_t(1, 0, 1), _z(5, (20, 0, 30, 5)), _z(6, (24, 3, 34, 9))]
    assert "joined to each other and to nothing else" in ng._groups(_tree(*nodes), {"A": 1})["A"].unclear


def test_an_uncertain_net_stays_uncertain_when_it_is_renamed() -> None:
    before = ng._groups(_tree(_p(1, 0), _p(2, 5, "R2")), {"A": 7})
    assert ng.renamed(before, {"A": "N"})["N"].unclear


@pytest.mark.parametrize("read", [lambda report, root: ng.pairs_per_net(report, {}, "b"), lambda report, root: ng.links_per_net(report, root, {}, "b")])
def test_a_project_that_ignores_open_links_proves_nothing(read) -> None:
    root = _tree(*PADS)
    read({"unconnected_items": [], "ignored_checks": [{"key": "silk_overlap"}]}, root)
    with pytest.raises(checkpoint.Failed) as refused:
        read({"unconnected_items": [], "ignored_checks": [{"key": "unconnected_items"}]}, root)
    assert refused.value.status == "incomplete" and "unconnected_items to ignore" in refused.value.reason


@needs_kicad
def test_a_bundle_is_not_moved_on_a_project_that_ignores_open_links(tmp_path: Path) -> None:
    board = _bundle(tmp_path, _seg(40, (5, 10.4), (5, 10.3), net="/CC1"), _seg(41, (6, 10.85), (6, 10.95), net="/CC1"))
    project_file = board.with_suffix(".kicad_pro")
    data = json.loads(project_file.read_text(encoding="utf-8")) if project_file.exists() else {}
    data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rule_severities", {})["unconnected_items"] = "ignore"
    write_layer.save_project(data, project_file)
    found = bp.propose_bundle_pitch(board, _spec(0.7), tmp_path / "out")
    assert found["status"] == "incomplete" and "unconnected_items to ignore" in found["reason"], found


def test_a_cut_list_of_open_links_proves_nothing() -> None:
    link = {"items": [{"uuid": _uid(1)}, {"uuid": _uid(2)}]}
    with pytest.raises(checkpoint.Failed, match="unconnected_items at 499"):
        ng.pairs_per_net({"unconnected_items": [link] * 499}, {_uid(1): "A", _uid(2): "A"}, "b")


def test_a_graded_link_of_the_stored_fill_only_does_not_count() -> None:
    entry = {"net": "A", "items": [{"uuid": _uid(1), "description": "Pad 1 [A] of R1 on F.Cu"}]}
    grade = {"unconnected": [entry, entry | {"stored_fill_only": True}]}
    assert ng.graded_links(grade, Path("b.kicad_pcb"), _tree(*PADS, _t(4, 0, 5)))["A"].links == 1


def test_open_links_reads_the_refilled_fill_when_the_run_refilled(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(ng, "groups_of", lambda root, links, refill=None: seen.append(refill) or {})
    for refill in (True, False):
        ng.open_links({"unconnected_items": []}, Path("b.kicad_pcb"), _tree(*PADS), refill)
    assert seen == [Path("b.kicad_pcb"), None]


# ------------------------------------------------------------------------------------------- every tool asks


@pytest.fixture()
def said(monkeypatch: pytest.MonkeyPatch):
    """Switched on, the comparison names a new link on every net at an unchanged number."""
    def switch(net: str) -> None:
        monkeypatch.setattr(ng, "opened", lambda before, after: [{"net": net, "before": 1, "after": 1, "text": "SENTINEL"}])
    return switch


@needs_kicad
def test_bundle_pitch_and_track_end_snaps_ask(tmp_path: Path, said) -> None:
    said("/CC1")
    found = bp.propose_bundle_pitch(_bundle(tmp_path), _spec(0.6), tmp_path / "out")
    assert found["status"] == "refused" and "SENTINEL" in found["reason"]
    pcb = _snap_board(tmp_path / "s", _jog_seg(140, 80, 145, 80), _jog_seg(145.005, 80, 147, 80))
    found = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "refused" and "SENTINEL" in found["reason"]


@needs_kicad
def test_jog_straightening_asks(tmp_path: Path, said) -> None:
    pcb = _snap_board(tmp_path, *chain())
    assert js.propose_jog_straightening(pcb, output_dir=tmp_path / "out")["status"] == "proposed"
    said("VCC")
    found = js.propose_jog_straightening(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "SENTINEL" in found["not_straightened"][0]["reason"]


def _refuses(done: dict, out: Path) -> None:
    assert done["ok"] is False and done["code"] == "write_not_verified" and "SENTINEL" in done["reason"], done
    assert not out.exists()


@needs_kicad
def test_stitching_vias_and_via_moves_ask(tmp_path: Path, said) -> None:
    pcb, found, _ = _stitch(tmp_path / "a")
    moved, _, move = _via_move(tmp_path / "b")
    said("GND")
    _refuses(sv.confirm_stitching_vias(pcb, found["revision_token"]), tmp_path / "a" / "out")
    _refuses(vm.confirm_via_fill_moves(moved, move["revision_token"]), tmp_path / "b" / "out")


@needs_kicad
def test_pad_stitching_vias_ask(tmp_path: Path, said) -> None:
    pcb = pad_board(tmp_path, *BOTH, smd("U1"))
    found = pad_propose(pcb, tmp_path)
    said("GND")
    _refuses(psv.confirm_pad_stitching_vias(pcb, found["revision_token"]), Path(found["output_pcb"]).parent)


def test_a_library_update_asks(tmp_path: Path, said) -> None:
    board, libdir = project(tmp_path)
    found = lib_propose(board, libdir, tmp_path)
    said("GND")
    _refuses(lib_confirm(board, found), tmp_path / "out")


def test_a_library_update_compares_with_the_board_before_the_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board, libdir = project(tmp_path)
    found, pads = lib_propose(board, libdir, tmp_path), []
    monkeypatch.setattr(ng, "links_per_net", lambda report, root, known, name: pads.append(len(root.find_all("pad"))) or {})
    assert lib_confirm(board, found)["status"] == "updated"
    assert pads[0] < pads[1]  # the update adds pads


@needs_kicad
def test_a_zone_edit_names_the_link(tmp_path: Path, said) -> None:
    pcb = _two(tmp_path)
    found = _zone_propose(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    said("GND")
    done = zo.confirm_zone_outline_edits(pcb, found["revision_token"])
    assert done["status"] == "edited" and done["unconnected_opened"]["nets"] == ["GND"]
    assert done["unconnected_opened"]["items"] == [{"net": "GND", "link": "SENTINEL"}]


def test_an_import_asks(monkeypatch: pytest.MonkeyPatch, said) -> None:
    link = {"unconnected_items": [{"items": [{"uuid": "p1"}, {"uuid": "p2"}], "description": "u"}]}
    assert _judged(monkeypatch, link, link) is None
    said("N")
    assert _judged(monkeypatch, link, link)[0] == "net 'N': SENTINEL"


def test_the_pour_step_asks_for_every_net_but_the_planes() -> None:
    def side(track: str) -> tuple:
        root = _tree(*PADS, track, _p(11, 40, "R8", net="GND"), _p(12, 50, "R9", net="GND"))
        entries = [{"net": n, "items": [{"uuid": "", "description": f"Pad 1 [{n}] of R1 on F.Cu"}]} for n in ("A", "GND")]
        return Path("b.kicad_pcb"), root, {"unconnected": entries, "violations": []}
    boards = [side(_t(4, 0, 5)), side(_t(4, 5, 10))]
    nets = BoardNets({"A", "GND"})
    opened = pour_step._opened_links(boards, nets, {"GND": "B.Cu"})
    assert [o["net"] for o in opened] == ["A"]
    before, after = boards[0][2], {"unconnected": boards[1][2]["unconnected"][:1], "violations": []}
    assert pour_step._assess(before, after, {"GND": "B.Cu"}, [], None, nets)["accepted"]  # the links read alike
    found = pour_step._assess(before, after, {"GND": "B.Cu"}, [], None, nets, opened)
    assert not found["accepted"] and "R1 pad 1 and R2 pad 1 were joined" in found["reasons"][0]


def test_via_reduction_asks() -> None:
    def side(track: str, entries: int = 1) -> tuple:
        entry = {"net": "A", "items": [{"uuid": _uid(1), "description": "Pad 1 [A] of R1 on F.Cu"}]}
        return {"unconnected": [entry] * entries}, Path("b.kicad_pcb"), _tree(*PADS, track)
    [text] = via_reduction._opened(side(_t(4, 0, 5)), side(_t(5, 5, 10)))
    assert text.startswith("net A: a new open link: R1 pad 1 and R2 pad 1")
    assert via_reduction._opened(side(_t(4, 0, 5)), side(_t(5, 0, 5.1))) == []
    bad = side(_t(5, 5, 10))
    bad[0]["unconnected"][0]["items"] = []
    assert "cannot be compared" in via_reduction._opened(side(_t(4, 0, 5)), bad)[0]


def test_via_reduction_rejects_a_net_whose_links_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(via_reduction, "_opened", lambda before, after: calls.append((before, after)) or ["SENTINEL"])
    _grades(monkeypatch, _g(), _g())
    [row] = _reduce(_reduce_board(tmp_path), _router([_reduce_seg(141, 86.23, 147.5, 85.5)]))["nets"]
    assert row["status"] == "rejected" and "SENTINEL" in row["reason"] and len(calls) == 1
    (_, old, _), (_, new, _) = calls[0]
    assert "base" in old.parts and "cand" in new.parts


def test_no_tool_counts_open_links_without_asking() -> None:
    """A module that reads the open links per net compares them through ``net_groups``. It does not see a module that reads the
    ``unconnected_items`` of two reports by itself."""
    readers = {"pairs_per_net", "links_per_net"}
    silent = []
    for path in sorted(SRC.rglob("*.py")):
        called = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "") for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                  if isinstance(n, ast.Call)}
        judged = called & (readers | {"groups_of", "open_links", "graded_links"})
        if judged and path.name != "net_groups.py" and not called & {"opened", "refuse_opened", "opened_items"}:
            silent.append(path.name)
    assert silent == []
