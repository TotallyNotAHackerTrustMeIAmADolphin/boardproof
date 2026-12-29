"""Issue 768: a neck counts as forced only when no class-width track and no class-size through via can touch the pad.

The fixture board of the counterexamples is the two-pad one of ``test_verify_board_under_width`` (class 0.4 mm,
clearance 0.2 mm, 0.2 mm pads at 0.4 mm pitch): the pad formula calls its 0.2 mm track forced, yet 0.4 mm
tracks pass KiCad's DRC there. The proven pad is U1.4 of rung 1 with the copper of ticket 107. Every file is a
``tmp_path`` copy written through the write layer; a ``.kicad_dru`` under ``tmp_path`` is the one exception.
"""

from __future__ import annotations

import json
import math
import re

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, neck_proof, rung_backends, write_layer
from tests.test_neck_pad_entry_protocol6 import BOARD_NAME, PASS_BOARD_3V3, RUNG1, _add, _classify
from tests._fixture_copy import copy_fixture
from tests.test_verify_board_under_width import _add_forced_neck_fixture, _copy_base, _set_default_netclass


@pytest.fixture
def board(tmp_path):
    project = tmp_path / "proj"
    copy_fixture(RUNG1, project)
    _add(project / BOARD_NAME, PASS_BOARD_3V3)
    return project / BOARD_NAME


def _reasons(board):
    return {i["neck_reason"] for i in _classify(board)}


def _why(board):
    return {i.get("neck_unproven") for i in _classify(board)}


def test_the_two_pad_fixture_is_not_forced(tmp_path):
    """A 0.4 mm track into the pad's end, off centre, passes DRC: (99.85, 100.46) downwards."""
    pcb = _add_forced_neck_fixture(tmp_path)
    (item,) = [i for i in _classify(pcb) if i["delivered_mm"] == 0.2]
    assert (item["neck_verdict"], item["neck_reason"], item["neck_pad"]) == ("fail", "not_proven_forced", "U9.1")
    assert item["neck_unproven"].startswith("room ")


@pytest.mark.parametrize("track", [
    ((99.9, 100.0), (99.9, 99.1)),      # 0.1 mm off centre
    ((99.9, 100.0), (99.0, 100.0)),     # from the open side
    ((99.85, 100.46), (99.85, 101.5)),  # into the pad's end
])
def test_the_counterexample_routes_really_pass_drc(tmp_path, track):
    """The premise of the test above, from kicad-cli: each full-width route has no clearance error."""
    pcb = _add_forced_neck_fixture(tmp_path)
    root = write_layer.load(pcb)
    root.children = [c for c in root.children if not (c.name == "segment" and "000000007431" in str(c.find("uuid").values[0]))]
    (sx, sy), (ex, ey) = track
    root.children.append(parse_string(f'(segment (start {sx} {sy}) (end {ex} {ey}) (width 0.4) (layer "F.Cu") '
                                      '(net "VCC") (uuid "00000000-0000-0000-0000-000000007680"))'))
    write_layer.save(root, pcb)
    report = kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False)
    mine = [v["type"] for v in report["violations"] if v["severity"] == "error"
            and any(i["uuid"].endswith("7680") for i in v["items"])]
    assert mine == []


def test_rung_1_u1_pin_4_is_proven(board):
    assert _reasons(board) == {"forced_neck"}


# --- every source that can lower a clearance -------------------------------------------------------


def _footprint(root, reference):
    from boardproof import pour_step

    return next(f for f in root.children if f.name == "footprint" and pour_step._footprint_reference(f) == reference)


def _edit_board(board, edit):
    root = write_layer.load(board)
    edit(root)
    write_layer.save(root, board)


def _edit_project(board, edit):
    pro = board.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    edit({c["name"]: c for c in data["net_settings"]["classes"]})
    write_layer.save_project(data, pro)


def _rules(board, body):
    board.with_suffix(".kicad_dru").write_text("(version 1)\n" + body + "\n", encoding="utf-8", errors="surrogateescape")


SOURCES = {
    "pad clearance": lambda b: _edit_board(b, lambda r: _footprint(r, "U1").find_all("pad")[4].children.append(
        parse_string("(clearance 0.05)"))),
    "footprint clearance": lambda b: _edit_board(b, lambda r: _footprint(r, "C1").children.append(
        parse_string("(clearance 0.05)"))),
    "net tie": lambda b: _edit_board(b, lambda r: _footprint(r, "C1").children.append(
        parse_string('(net_tie_pad_groups "1,2")'))),
    "board file net class": lambda b: _edit_board(b, lambda r: r.children.append(
        parse_string('(net_class "Default" "" (clearance 0.05))'))),
    "pair gap": lambda b: _edit_project(b, lambda c: c["Power"].update(diff_pair_gap=0.05)),
    "tuning profile": lambda b: _edit_project(b, lambda c: c["Default"].update(tuning_profile="p")),
    "custom clearance rule": lambda b: _rules(b, '(rule "f" (constraint clearance (min 0.05mm)))'),
    "rules not read in full": lambda b: _rules(b, '(rule "f" (constraint no_such_thing (min 0.05mm)))'),
    "text variable in rules": lambda b: _rules(b, '(rule "${W}" (constraint track_width (min 0.127mm)))'),
    "rules not utf-8": lambda b: _rules(b, "# \udcff"),
}


@pytest.mark.parametrize("source", SOURCES)
def test_a_source_that_can_lower_the_clearance_is_not_proven(board, source):
    SOURCES[source](board)
    root = write_layer.load(board)
    project = json.loads(board.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert neck_proof.clearance_unknown(board, root, project, "+3V3", {"+3V3": 0.2, "GND": 0.2})
    # the others are also refused where the file is read, so the ladder never gets as far as the proof
    if source not in ("board file net class", "rules not read in full", "text variable in rules", "rules not utf-8",
                      "tuning profile"):
        assert _reasons(board) == {"not_proven_forced"}


def test_a_rules_file_without_a_clearance_rule_keeps_the_proof(board):
    _rules(board, '(rule "w" (constraint track_width (min 0.127mm)))')
    assert _reasons(board) == {"forced_neck"}


def test_a_class_via_narrower_than_the_track_is_searched(board):
    _edit_project(board, lambda c: c["Power"].update(via_diameter=0.2))
    pro = board.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_via_diameter"] = 0.2
    write_layer.save_project(data, pro)
    assert _reasons(board) == {"not_proven_forced"}


def test_a_wider_pad_of_the_same_net_that_overlaps_is_reached_instead(board):
    """A second +3V3 pad that overlaps U1.4 and sticks out of the QFN gives room."""
    def add(root):
        _footprint(root, "U1").children.append(parse_string(
            '(pad "99" smd rect (at -2.1 0.4) (size 1.6 0.1) (layers "F.Cu") (net "+3V3"))'))

    _edit_board(board, add)
    assert _reasons(board) == {"not_proven_forced"}


def test_a_search_that_does_not_end_is_no_proof(board, monkeypatch):
    monkeypatch.setattr(neck_proof, "_MAX_SQUARES", 1)
    assert _why(board) == {"the search for room did not end on F.Cu"}


# --- pad shapes: inside the copper as an obstacle, round it as a target, against kicad-cli ----------

_CUSTOM = ('(options (clearance outline) (anchor circle)) (primitives (gr_poly (pts (xy -0.6 -0.3) (xy 0.6 -0.3) '
           '(xy 0.1 0.4)) (width 0.1) (fill yes)))')
_ARM = ('(options (clearance outline) (anchor circle)) (primitives (gr_poly (pts (xy 0.3 -0.1) (xy 1 -0.1) '
        '(xy 1 0.1) (xy 0.3 0.1)) (width 0) (fill yes)))')
SHAPES = {
    "rect": ("rect", "(size 1.2 0.6)"),
    "rounded": ("roundrect", "(size 1.2 0.6) (roundrect_rratio 0.25)"),
    "chamfered": ("roundrect", "(size 1.2 0.8) (roundrect_rratio 0.15) (chamfer_ratio 0.3) "
                               "(chamfer top_left bottom_right)"),
    "trapezoid": ("trapezoid", "(size 1.2 0.8) (rect_delta 0 0.3)"),
    "oval": ("oval", "(size 1.2 0.6)"),
    "circle": ("circle", "(size 0.8 0.8)"),
    "custom": ("custom", "(size 0.3 0.3) " + _CUSTOM),
    "custom unfilled": ("custom", "(size 0.2 0.2) " + _CUSTOM.replace("(fill yes)", "(fill no)")),
    # the anchor sticks out of the polygon, so a wrong anchor shape claims copper that is not there
    "custom circle anchor": ("custom", "(size 1 1) " + _ARM),
    "custom rect anchor": ("custom", "(size 1 0.6) " + _ARM.replace("(anchor circle)", "(anchor rect)")),
}


@pytest.mark.parametrize("name", SHAPES)
def test_the_obstacle_shape_is_inside_kicads_copper_and_the_target_box_is_round_it(tmp_path, name):
    """Point-like pads of another net (KiCad renames a via that touches a pad, a pad keeps its net): one at the
    rim of the obstacle shape or anywhere in it must short with the pad; one just outside the target box must not."""
    shape, body = SHAPES[name]
    pcb, _pro = _copy_base(tmp_path)
    root = write_layer.load(pcb)
    fp = parse_string(f'(footprint "t:s" (layer "F.Cu") (at 100 100) (property "Reference" "U9") (pad "1" smd {shape} '
                      f'(at 0 0 30) {body} (drill (offset 0.1 0.05)) (layers "F.Cu") (net "VCC")))')
    root.children.append(fp)
    pad = next(p for p in rung_backends._neck_pads(root, ["F.Cu", "B.Cu"]) if p.ref == "U9")
    solid = neck_proof.inner_solid(pad.node)
    x0, y0, x1, y1 = neck_proof.outer_box(pad.node, pad.box, pad.radius)

    grid = [(i / 50, j / 50) for i in range(-60, 61) for j in range(-60, 61)]
    inside = [(i, j) for i, j in grid if solid.distance(i, j) <= 0
              and any(solid.distance(i + a, j + b) > 0 for a, b in ((0.02, 0), (-0.02, 0), (0, 0.02), (0, -0.02)))]
    deep = [(i, j) for i, j in grid if solid.distance(i, j) <= 0]
    inside = inside[:: max(1, len(inside) // 40)] + deep[:: max(1, len(deep) // 40)]
    assert inside
    outside = [(x0 + (x1 - x0) * k / 6, y) for k in range(7) for y in (y0 - 0.012, y1 + 0.012)]
    outside += [(x, y0 + (y1 - y0) * k / 6) for k in range(7) for x in (x0 - 0.012, x1 + 0.012)]
    for index, local in enumerate(inside + outside):
        x, y = pad.to_world(*local)
        root.children.append(parse_string(
            f'(footprint "t:p" (layer "F.Cu") (at {x:.6f} {y:.6f}) (property "Reference" "P{index}") '
            '(pad "1" smd circle (at 0 0) (size 0.004 0.004) (layers "F.Cu") (net "PROBE")))'))
    write_layer.save(root, pcb)
    report = kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False)
    shorted = set()
    for violation in report["violations"]:
        text = " ".join(i["description"] for i in violation["items"])
        if violation["type"] == "shorting_items" and "of U9" in text:
            shorted.update(int(n) for n in re.findall(r"of P(\d+)", text))
    assert shorted == set(range(len(inside))), name


def test_a_pad_with_room_on_another_of_its_layers_is_not_proven(tmp_path):
    """A through-hole pad: walled in on F.Cu, open on B.Cu."""
    pcb, _pro = _copy_base(tmp_path)
    root = write_layer.load(pcb)
    wall = "".join(f'(pad "{n}" smd rect (at {x} {y}) (size {w} {h}) (layers "F.Cu") (net "GND"))'
                   for n, x, y, w, h in ((2, -0.5, 0, 0.4, 1.4), (3, 0.5, 0, 0.4, 1.4),
                                         (4, 0, -0.5, 1.4, 0.4), (5, 0, 0.5, 1.4, 0.4)))
    root.children.append(parse_string(
        '(footprint "t:s" (layer "F.Cu") (at 100 100) (property "Reference" "U9") '
        '(pad "1" thru_hole circle (at 0 0) (size 0.3 0.3) (drill 0.15) (layers "*.Cu") (net "VCC"))' + wall + ")"))
    write_layer.save(root, pcb)
    pads = rung_backends._neck_pads(root, ["F.Cu", "B.Cu"])
    project = rung_backends._project_rules(pcb)
    contact = next(p for p in pads if p.ref == "U9" and p.number == "1")
    own = [p for p in pads if p.ref == "U9"]
    assert rung_backends._not_proven(pcb, root, project, contact, own, ["F.Cu", "B.Cu"]).endswith("on B.Cu")


def test_the_disc_distance_of_a_square_pad_is_exact():
    assert neck_proof._Solid(((-1.0, -1.0, 1.0, 1.0, 0.0),)).distance(2.0, 2.0) == pytest.approx(math.sqrt(2))


# --- copper KiCad does not test a track against (DRC_TEST_PROVIDER_COPPER_CLEARANCE) ----------------

_SKIPPED = {
    "a free pad": (0.25, '(pad "{n}" smd rect (at {x} 0) (size 0.2 0.8) (layers "F.Cu") '
                         '(net "unconnected-(U9-Pad{n})") (pintype "free"))'),
    "an unused layer removed": (0.46, '(pad "{n}" thru_hole rect (at {x} 0) (size 0.2 1.4) (drill 0.02) '
                                      '(layers "*.Cu") (remove_unused_layers yes) (net "GND"))'),
}


@pytest.mark.parametrize("name", _SKIPPED)
def test_a_neighbour_kicad_does_not_test_the_track_against_is_no_wall(tmp_path, name):
    """A 0.4 mm track between the two neighbours passes DRC, so the neck there is not forced."""
    distance, neighbour = _SKIPPED[name]
    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, track_width=0.4, clearance=0.2)
    root = write_layer.load(pcb)
    walls = "".join(neighbour.format(n=n, x=x) for n, x in ((2, -distance), (3, distance)))
    root.children.append(parse_string(
        '(footprint "t:s" (layer "F.Cu") (at 100 100) (property "Reference" "U9") '
        '(pad "1" smd rect (at 0 0) (size 0.2 0.8) (layers "F.Cu") (net "VCC"))' + walls + ")"))
    root.children.append(parse_string('(segment (start 100 100) (end 100 99.1) (width 0.4) (layer "F.Cu") '
                                      '(net "VCC") (uuid "00000000-0000-0000-0000-000000007680"))'))
    write_layer.save(root, pcb)
    report = kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False)
    assert [v["type"] for v in report["violations"] if v["severity"] == "error"
            and any(i["uuid"].endswith("7680") for i in v["items"])] == []

    root = write_layer.load(pcb)
    pads = [p for p in rung_backends._neck_pads(root, ["F.Cu", "B.Cu"]) if p.ref == "U9"]
    contact = next(p for p in pads if p.number == "1")
    project = rung_backends._project_rules(pcb)
    assert rung_backends._not_proven(pcb, root, project, contact, pads, ["F.Cu", "B.Cu"])


_WALL = '(pad "{n}" thru_hole rect (at {x} 0) (size 0.2 1.4) (drill 0.02) (layers "*.Cu") {token} (net "GND"))'
_CUT_AWAY = {
    "backdrill": '(backdrill (size 0.04) (layers "F.Cu" "B.Cu"))',
    "tertiary drill": '(tertiary_drill (size 0.04) (layers "F.Cu" "B.Cu"))',
    "countersink": "(front_post_machining countersink (size 0.04) (depth 0.01) (angle 90))",
    "counterbore": "(front_post_machining counterbore (size 0.04) (depth 0.01))",
}


def _between_walls(tmp_path, token, *, copper=("F.Cu", "B.Cu"), distance=0.46):
    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, track_width=0.4, clearance=0.2)
    root = write_layer.load(pcb)
    walls = "".join(_WALL.format(n=n, x=x, token=token) for n, x in ((2, -distance), (3, distance)))
    root.children.append(parse_string(
        '(footprint "t:s" (layer "F.Cu") (at 100 100) (property "Reference" "U9") '
        '(pad "1" smd rect (at 0 0) (size 0.2 0.8) (layers "F.Cu") (net "VCC"))' + walls + ")"))
    write_layer.save(root, pcb)
    pads = [p for p in rung_backends._neck_pads(root, ["F.Cu", "B.Cu"]) if p.ref == "U9"]
    contact = next(p for p in pads if p.number == "1")
    project = rung_backends._project_rules(pcb)
    return pcb, rung_backends._not_proven(pcb, root, project, contact, pads, list(copper))


def test_two_plain_walls_prove_the_neck(tmp_path):
    assert _between_walls(tmp_path, "")[1] is None


@pytest.mark.parametrize("name", _CUT_AWAY)
def test_a_pad_with_a_token_that_may_take_copper_away_is_no_wall(tmp_path, name):
    """KiCad cuts such a pad down to its hole on the layer (``PAD::GetEffectiveShape``): measured, a 0.4 mm track
    between two of them passes DRC. An unknown token is not known to leave the copper tested either."""
    assert _between_walls(tmp_path, _CUT_AWAY[name])[1]


def test_a_micro_via_is_searched_where_the_board_has_inner_layers(tmp_path):
    pcb, _why_two = _between_walls(tmp_path, "", distance=0.4)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_microvia_diameter"] = 0.1
    data["net_settings"]["classes"][0]["microvia_diameter"] = 0.1
    write_layer.save_project(data, pro)
    root = write_layer.load(pcb)
    pads = [p for p in rung_backends._neck_pads(root, ["F.Cu", "B.Cu"]) if p.ref == "U9"]
    contact = next(p for p in pads if p.number == "1")
    project = rung_backends._project_rules(pcb)
    two = rung_backends._not_proven(pcb, root, project, contact, pads, ["F.Cu", "B.Cu"])
    four = rung_backends._not_proven(pcb, root, project, contact, pads, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    assert two is None and four


def test_a_pad_with_a_token_nobody_knows_is_no_wall():
    """KiCad does not load such a board today; a later KiCad may, so only listed tokens make a wall."""
    pad = '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") {} (net "G"))'
    assert neck_proof.inner_solid(parse_string(pad.format(""))).boxes
    assert neck_proof.inner_solid(parse_string(pad.format("(some_new_token yes)"))) == neck_proof._Solid()


@pytest.mark.parametrize("kind", ["micro", "blind", "buried"])
def test_a_board_with_a_via_that_does_not_go_through_is_not_proven(board, kind):
    """The claim covers through vias only; a board that shows it uses another kind gets no proof."""
    root = write_layer.load(board)
    root.children.append(parse_string(
        f'(via {kind} (at 140 100) (size 0.3) (drill 0.1) (layers "F.Cu" "B.Cu") (net 8) '
        '(uuid "00000000-0000-4000-8000-000000000768"))'))
    project = rung_backends._project_rules(board)
    pads = rung_backends._neck_pads(root, ["F.Cu", "B.Cu"])
    contact = next(p for p in pads if p.ref == "U1" and p.number == "4")
    why = rung_backends._not_proven(board, root, project, contact, pads, ["F.Cu", "B.Cu"])
    assert why == "the board has a micro, blind or buried via"


def test_the_own_nets_pair_gap_is_held_against_the_largest_clearance(board):
    """A pair partner in a wider class is lowered to the gap, though the gap is above the own net's clearance."""
    _edit_project(board, lambda c: (c["Default"].update(clearance=0.3, diff_pair_gap=0.35),
                                    c["Power"].update(diff_pair_gap=0.25)))
    assert all(w and "gap of the net '+3V3'" in w for w in _why(board))


def test_another_nets_pair_gap_is_refused_too(board):
    _edit_project(board, lambda c: c["Default"].update(diff_pair_gap=0.05))
    assert all(w and "gap to net" in w for w in _why(board))


def test_a_free_pin_on_a_named_net_stays_a_wall():
    """``PAD::IsFreePad`` also needs an ``unconnected-(`` net: a track over such a pad is reported."""
    pad = '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "{}") (pintype "free"))'
    assert neck_proof.inner_solid(parse_string(pad.format("GND"))).boxes
    assert neck_proof.inner_solid(parse_string(pad.format("unconnected-(U1-Pad1)"))) == neck_proof._Solid()
