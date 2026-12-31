"""score_part_rotations (src/boardproof/part_rotation_score.py; GitHub issue 545).

Small boards are built on tmp_path through the write layer (the helpers of tests/test_passive_distance.py) with pads on
round coordinates, so every crossing and length can be counted by hand. The pad places per rotation are compared with
KiCad's own ``pcbnew``, the tree with scipy and the crossing test with shapely.
"""

from __future__ import annotations

import itertools
import json
import math
import random
from pathlib import Path

import numpy as np
import pytest
from kicad_tools.sexp import parse_string

from boardproof import part_rotation_score as prs
from boardproof import raw_geometry, write_layer
from tests import _kicad_faults as faults
from tests import _kicad_oracle as oracle
from tests.test_passive_distance import board, fp, pad, uid

REPO = Path(__file__).resolve().parents[1]


def run(pcb: Path, **kw) -> dict:
    return prs.score_part_rotations(pcb, **kw)


def part(report: dict, ref: str = "U1") -> dict:
    return next(p for p in report["parts"] if p["reference"] == ref)


def poses(report: dict, ref: str = "U1", placement: str = "as_is") -> dict[float, dict]:
    return {p["rotation"]: p for p in part(report, ref)["poses"] if p["placement"] == placement}


def zone(net: str, x0: float, y0: float, x1: float, y1: float, *, hole: str = "", keepout: str = "", pts: str = "") -> str:
    pts = pts or f"(xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})"
    netted = f'(net "{net}")' if net else ""
    return (f'(zone {netted} (layer "B.Cu") (uuid "{uid()}") (hatch edge 0.5) (connect_pads (clearance 0.5)) '
            f'(min_thickness 0.25) {keepout} (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts {pts})) {hole})')


# U1 at (100, 100) with a pad on each side; J1..J4 stand 10 mm out on the side opposite to their net's pad.
def turned_part(angle: float = 0, **kw) -> list[str]:
    u1 = fp("U1", 100, 100, pad("1", -2, 0, "W"), pad("2", 2, 0, "E"), pad("3", 0, -2, "N"), pad("4", 0, 2, "S"),
            angle=angle, **kw)
    return [u1, *(fp(f"J{i}", x, y, pad("1", 0, 0, net))
                  for i, (net, x, y) in enumerate((("W", 110, 100), ("E", 90, 100), ("N", 100, 110), ("S", 100, 90)), 1))]


# --- the score -------------------------------------------------------------------------------------------------------


def test_the_part_that_stands_the_wrong_way_round_scores_best_turned_by_180(tmp_path: Path) -> None:
    report = run(board(tmp_path, *turned_part()), parts=["U1"])
    assert report["status"] == "scored"
    row = part(report)
    assert row["current"]["rotation"] == 0 and row["best"]["rotation"] == 180
    by_angle = poses(report)
    # as it stands W and E overlap on the row and N and S on the column, and each of the two rows meets each column
    assert by_angle[0]["crossings"] == 6 and by_angle[0]["length_mm"] == 48
    assert by_angle[180]["crossings"] == 0 and by_angle[180]["length_mm"] == 32
    assert by_angle[90]["length_mm"] == by_angle[270]["length_mm"] == pytest.approx(4 * math.hypot(2, 10), abs=1e-3)
    assert [p["rotation"] for p in row["poses"]][0] == 180 and row["poses_count"] == 4


def test_the_current_angle_is_always_scored_and_quarter_turns_start_from_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part(30))
    assert sorted(poses(run(pcb, parts=["U1"]))) == [30, 120, 210, 300]
    assert sorted(poses(run(pcb, parts=["U1"], rotations=[45, 405, -315]))) == [30, 45]


def test_the_current_pose_wins_a_tie(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", 100, 100, pad("1", 0, 0, "A"), angle=270), fp("J1", 110, 100, pad("1", 0, 0, "A")))
    row = part(run(pcb, parts=["U1"]))
    assert row["best"] == row["current"] and row["best"]["rotation"] == 270 and "shortest" not in row


def test_crossings_with_nets_of_other_parts_count_and_are_split(tmp_path: Path) -> None:
    fence = [fp("J8", 105, 90, pad("1", 0, 0, "X")), fp("J9", 105, 110, pad("1", 0, 0, "X"))]
    row = poses(run(board(tmp_path, *turned_part(), *fence), parts=["U1"]))[180]
    assert (row["crossings"], row["with_own_nets"], row["with_other_nets"]) == (1, 0, 1)


def test_a_placement_moves_the_connections_of_other_nets_too(tmp_path: Path) -> None:
    fence = [fp("J8", 105, 90, pad("1", 0, 0, "X")), fp("J9", 105, 110, pad("1", 0, 0, "X"))]
    away = [{"reference": "J8", "x": 150, "y": 90}, {"reference": "J9", "x": 150, "y": 110}]
    report = run(board(tmp_path, *turned_part(), *fence), parts=["U1"], placements=[{"name": "away", "moves": away}])
    assert poses(report)[180]["with_other_nets"] == 1 and poses(report, placement="away")[180]["with_other_nets"] == 0


def test_a_hole_without_copper_is_no_connection(tmp_path: Path) -> None:
    hole = fp("H1", 100, 150, pad("1", 0, 0, "W", kind="np_thru_hole"))
    assert part(run(board(tmp_path, *turned_part(), hole), parts=["U1"]))["current"]["connections"] == 4


def test_a_pose_that_is_shorter_but_crosses_more_is_named(tmp_path: Path) -> None:
    # at 0 the line passes above the fence, 12.8 mm long; at 180 it is 10 mm long and meets the fence
    fence = [fp("J2", 105, 101, pad("1", 0, 0, "X")), fp("J3", 105, 110, pad("1", 0, 0, "X"))]
    pcb = board(tmp_path, fp("U1", 100, 100, pad("1", 0, -4, "A")), fp("J1", 110, 104, pad("1", 0, 0, "A")), *fence)
    row = part(run(pcb, parts=["U1"], rotations=[180]))
    assert (row["best"]["rotation"], row["best"]["crossings"], row["best"]["length_mm"]) == (0, 0, 12.806)
    assert (row["shortest"]["rotation"], row["shortest"]["crossings"], row["shortest"]["length_mm"]) == (180, 1, 10)


def test_many_pads_become_a_tree_that_is_computed_again_per_pose(tmp_path: Path) -> None:
    # A: the part's pad 5 mm left of the anchor, others at x 90, 80 (left) and 112 (right)
    others = [fp(f"J{i}", x, 100, pad("1", 0, 0, "A")) for i, x in enumerate((90, 80, 112), 1)]
    by_angle = poses(run(board(tmp_path, fp("U1", 100, 100, pad("1", -5, 0, "A")), *others), parts=["U1"]))
    assert by_angle[0]["length_mm"] == 10 + 5 + 17 and by_angle[180]["length_mm"] == 10 + 15 + 7
    assert by_angle[0]["connections"] == 3
    assert by_angle[90]["length_mm"] == pytest.approx(10 + math.hypot(10, 5) + math.hypot(12, 5), abs=1e-3)


# --- placements ------------------------------------------------------------------------------------------------------


def test_candidate_positions_are_scored_with_every_rotation_and_relative_to_the_origin(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part())
    swapped = [{"reference": r, "x": x - 50, "y": y - 40} for r, x, y in
               (("J1", 90, 100), ("J2", 110, 100), ("J3", 100, 90), ("J4", 100, 110))]
    report = run(pcb, parts=["U1"], placements=[{"name": "swapped", "moves": swapped}], origin_mm=(50, 40))
    assert poses(report)[180]["crossings"] == 0 and poses(report, placement="swapped")[0]["crossings"] == 0
    assert poses(report, placement="swapped")[180]["crossings"] == 6
    row = part(report)
    assert row["poses_count"] == 8 and row["current"]["placement"] == "as_is"
    assert (row["current"]["x"], row["current"]["y"]) == (50, 60)


def test_a_move_of_the_scored_part_sets_its_place_and_a_moved_part_turns(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", 100, 100, pad("1", 0, 0, "A")), fp("J1", 110, 100, pad("1", 3, 0, "A")))
    placements = [{"name": "p", "moves": [{"reference": "U1", "x": 105, "y": 100, "rotation": 45},
                                          {"reference": "J1", "x": 110, "y": 100, "rotation": 180}]}]
    rows = poses(run(pcb, parts=["U1"], placements=placements), placement="p")
    assert sorted(rows) == [0, 90, 180, 270]
    assert rows[0]["length_mm"] == 2 and (rows[0]["x"], rows[0]["y"]) == (105, 100)


@pytest.mark.parametrize(("placements", "text"), [
    ([], "1 to 50"),
    ([{"name": "a"}], "placements[0]"),
    ([{"name": "as_is", "moves": [{"reference": "J1", "x": 1, "y": 1}]}], "used once"),
    ([{"name": "a", "moves": []}], "non-empty list"),
    ([{"name": "a", "moves": [{"reference": "J1", "x": 1}]}], "a move is"),
    ([{"name": "a", "moves": [{"reference": "J99", "x": 1, "y": 1}]}], "names 0 footprints"),
    ([{"name": "a", "moves": [{"reference": "J1", "x": 1, "y": 1}, {"reference": "J1", "x": 2, "y": 1}]}], "moved twice"),
    ([{"name": "a", "moves": [{"reference": "J1", "x": float("nan"), "y": 1}]}], "finite"),
    ([{"name": "a", "moves": [{"reference": "J1", "x": 1, "y": 1, "rotation": None}]}], "finite"),
])
def test_a_placement_that_cannot_be_applied_is_an_error(tmp_path: Path, placements: list, text: str) -> None:
    report = run(board(tmp_path, *turned_part()), parts=["U1"], placements=placements)
    assert report["status"] == "error" and text in report["reason"]


# --- planes and zones ------------------------------------------------------------------------------------------------


def powered(*extra: str) -> list[str]:
    u1 = fp("U1", 100, 100, pad("1", -2, 0, "SIG"), pad("2", 2, 0, "GND"), pad("3", 0, 2, "+3V3"))
    return [u1, fp("J1", 90, 100, pad("1", 0, 0, "SIG"), pad("2", 0, 5, "GND"), pad("3", 0, 8, "+3V3")), *extra]


def test_ground_without_a_zone_is_left_out_and_listed_and_a_rail_is_counted_and_named(tmp_path: Path) -> None:
    report = run(board(tmp_path, *powered()), parts=["U1"])
    assert report["nets"]["left_out_as_plane"] == [{"net": "GND", "reason": "ground_name_without_zone"}]
    assert report["nets"]["supply_nets_counted"] == ["+3V3"]
    assert part(report)["nets_scored"] == 2


def test_plane_nets_replaces_the_name_rule(tmp_path: Path) -> None:
    pcb = board(tmp_path, *powered())
    all_nets = run(pcb, parts=["U1"], plane_nets=[])
    assert part(all_nets)["nets_scored"] == 3 and all_nets["nets"]["left_out_as_plane"] == []
    rail = run(pcb, parts=["U1"], plane_nets=["+3V3"])
    assert rail["nets"]["left_out_as_plane"] == [{"net": "+3V3", "reason": "plane_nets"}]
    assert part(rail)["nets_scored"] == 2


def test_a_zone_joins_only_the_pads_inside_its_outline_in_that_pose(tmp_path: Path) -> None:
    # GND pad at x 102 (0 degrees) or 98 (180 degrees); the zone reaches from x 85 to 99
    report = run(board(tmp_path, *powered(zone("GND", 85, 90, 99, 110))), parts=["U1"], rotations=[180])
    assert report["nets"]["left_out_as_plane"] == [] and report["nets"]["joined_by_zone"] == []  # not as it stands
    by_angle = poses(report)
    assert by_angle[0]["connections"] == 3 and by_angle[180]["connections"] == 2


def test_a_hole_a_second_area_and_a_rule_area_do_not_join(tmp_path: Path) -> None:
    hole = "(polygon (pts (xy 101 99) (xy 103 99) (xy 103 101) (xy 101 101)))"
    keepout = "(keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))"
    for name, zones in (("hole", [zone("GND", 80, 80, 120, 120, hole=hole)]),
                        ("two", [zone("GND", 85, 90, 95, 110), zone("GND", 101, 90, 110, 110)])):
        assert part(run(board(tmp_path, *powered(*zones), name=name), parts=["U1"]))["current"]["connections"] == 3, name
    for net in ("", "GND"):
        report = run(board(tmp_path, *powered(zone(net, 80, 80, 120, 120, keepout=keepout)), name=f"rule{net}"), parts=["U1"])
        assert report["nets"]["joined_by_zone"] == []
        assert report["nets"]["left_out_as_plane"] == [{"net": "GND", "reason": "ground_name_without_zone"}]


def test_a_teardrop_is_no_plane_and_a_zone_that_joins_little_is_shown(tmp_path: Path) -> None:
    drop = zone("GND", 101, 99, 103, 101, keepout="(attr (teardrop (type padvia)))")
    nets = run(board(tmp_path, *powered(drop), name="drop"), parts=["U1"])["nets"]
    assert nets["left_out_as_plane"] == [{"net": "GND", "reason": "ground_name_without_zone"}]
    # a zone around one pad joins nothing: GND is counted, and named as counted
    nets = run(board(tmp_path, *powered(zone("GND", 101, 99, 103, 101)), name="small"), parts=["U1"])["nets"]
    assert nets["left_out_as_plane"] == nets["joined_by_zone"] == [] and nets["supply_nets_counted"] == ["+3V3", "GND"]
    # a zone around two of three pads leaves one connection, and says so
    third = fp("J2", 130, 100, pad("1", 0, 0, "GND"))
    nets = run(board(tmp_path, *powered(zone("GND", 80, 80, 120, 120), third), name="part"), parts=["U1"])["nets"]
    assert nets["joined_by_zone"] == [{"net": "GND", "pads": 3, "connections_left": 1}]


def test_an_arc_in_the_zone_outline_is_followed(tmp_path: Path) -> None:
    # a circle of radius 12 around (95, 100) made of two arcs holds both ground pads; its chord polygon would not
    pts = "(arc (start 83 100) (mid 95 88) (end 107 100)) (arc (start 107 100) (mid 95 112) (end 83 100))"
    report = run(board(tmp_path, *powered(zone("GND", 0, 0, 0, 0, pts=pts))), parts=["U1"])
    assert part(report)["current"]["connections"] == 2


# --- what is not scored ----------------------------------------------------------------------------------------------


def test_what_is_not_scored_is_named_and_never_reads_as_scored(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part(), fp("U2", 150, 100, pad("1", 0, 0, None)), fp("U3", 160, 100, pad("1", 0, 0, "W")),
                fp("U3", 170, 100, pad("1", 0, 0, "W")))
    report = run(pcb, parts=["U*", "X9"], plane_nets=["NOPE"])
    assert report["status"] == "incomplete" and report["coverage_gaps"] == ["not_scored", "unknown_names"]
    assert report["not_scored"] == {"duplicate_reference": ["U3"], "no_connections": ["U2"]}
    assert report["unknown_names"] == {"parts": ["X9"], "plane_nets": ["NOPE"]}
    assert report["parts_scored"] == 1


def test_one_unknown_name_alone_makes_the_status_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part())
    for arguments in ({"parts": ["U1", "X9"]}, {"parts": ["U1"], "plane_nets": ["NOPE"]}):
        report = run(pcb, **arguments)
        assert (report["status"], report["coverage_gaps"]) == ("incomplete", ["unknown_names"])


def test_a_move_of_a_reference_two_footprints_share_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part(), fp("J1", 120, 120, pad("1", 0, 0, "W")))
    report = run(pcb, parts=["U1"], placements=[{"name": "a", "moves": [{"reference": "J1", "x": 1, "y": 1}]}])
    assert report["status"] == "error" and "names 2 footprints" in report["reason"]


def test_no_many_pin_part_is_incomplete_and_the_default_is_16_connected_pads(tmp_path: Path) -> None:
    def big(n: int) -> list[str]:
        pads = [pad(str(i), i, 0, f"N{i}") for i in range(n)]
        return [fp("U1", 100, 100, *pads, pad("99", 0, 5, "unconnected-(U1-Pad99)")), fp("R1", 100, 110, *pads[:2])]
    assert [p["reference"] for p in run(board(tmp_path, *big(16), name="a"))["parts"]] == ["U1"]
    report = run(board(tmp_path, *big(15), name="b"))
    assert report["status"] == "incomplete" and report["coverage_gaps"] == ["nothing_scored"]


@pytest.mark.parametrize("bad", [
    {"parts": []}, {"parts": "U1"}, {"plane_nets": [1]}, {"rotations": []}, {"rotations": [float("inf")]},
    {"rotations": [True]}, {"rotations": list(range(37))}, {"detail": 1},
])
def test_bad_arguments_are_an_error(tmp_path: Path, bad: dict) -> None:
    assert run(board(tmp_path, *turned_part()), **bad)["status"] == "error"


def test_an_unreadable_board_and_one_too_far_out_are_errors(tmp_path: Path) -> None:
    broken = board(tmp_path, *turned_part(), name="cut")
    faults.rewrite_bytes(broken, lambda data: data[:len(data) // 2])
    assert run(broken)["status"] == run(tmp_path / "none.kicad_pcb")["status"] == "error"
    far = run(board(tmp_path, fp("U1", 1100, 0, pad("1", 0, 0, "A")), fp("J1", 0, 0, pad("1", 0, 0, "A"))), parts=["U1"])
    assert far["status"] == "error" and "1050 mm" in far["reason"]


def test_every_net_left_out_or_counted_is_named_also_when_it_is_on_no_scored_part(tmp_path: Path) -> None:
    def fenced(net: str, **kw) -> dict:
        fence = [fp("J8", 105, 90, pad("1", 0, 0, net)), fp("J9", 105, 110, pad("1", 0, 0, net))]
        return run(board(tmp_path, *turned_part(), *fence, name=f"{net}{len(kw)}"), parts=["U1"], **kw)

    for report, reason in ((fenced("AGND"), "ground_name_without_zone"), (fenced("X", plane_nets=["X"]), "plane_nets")):
        assert poses(report)[180]["crossings"] == 0
        assert [n["reason"] for n in report["nets"]["left_out_as_plane"]] == [reason]
    rail = fenced("+5V")
    assert poses(rail)[180]["crossings"] == 1 and rail["nets"]["supply_nets_counted"] == ["+5V"]


def test_the_net_lists_cover_the_board_also_when_no_part_is_chosen(tmp_path: Path) -> None:
    pcb = board(tmp_path, *powered(zone("GND", 80, 80, 120, 120)))
    named = run(pcb, parts=["U1"])["nets"]
    assert [n["net"] for n in named["joined_by_zone"]] == ["GND"] and named["supply_nets_counted"] == ["+3V3"]
    for arguments in ({}, {"parts": ["ZZ"]}):
        report = run(pcb, **arguments)
        assert report["status"] == "incomplete" and report["nets"] == named


def test_a_ground_net_with_one_pad_is_a_single_pad_net_and_not_left_out_as_a_plane(tmp_path: Path) -> None:
    u1 = fp("U1", 100, 100, pad("1", 0, 0, "W"), pad("2", 1, 0, "GND"))
    report = run(board(tmp_path, u1, fp("J1", 110, 100, pad("1", 0, 0, "W"))), parts=["U1"])
    assert report["nets"]["left_out_as_plane"] == [] and part(report)["single_pad_nets"] == ["GND"]


def test_connected_pads_leaves_out_unconnected_nets_and_holes_without_copper(tmp_path: Path) -> None:
    u1 = fp("U1", 100, 100, pad("1", 0, 0, "W"), pad("2", 1, 0, "unconnected-(U1-Pad2)"),
            pad("3", 2, 0, "W", kind="np_thru_hole"))
    report = run(board(tmp_path, u1, fp("J1", 110, 100, pad("1", 0, 0, "W"))), parts=["U1"])
    assert part(report)["connected_pads"] == 1


def test_a_part_on_ground_alone_shows_why_it_has_no_connections(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", 100, 100, pad("1", 0, 0, "GND")), fp("J1", 110, 100, pad("1", 0, 0, "GND")))
    report = run(pcb, parts=["U1"])
    assert report["not_scored"] == {"no_connections": ["U1"]}
    assert report["nets"]["left_out_as_plane"] == [{"net": "GND", "reason": "ground_name_without_zone"}]


def test_a_many_pin_footprint_without_a_reference_is_not_scored(tmp_path: Path) -> None:
    pads = [pad(str(i), i, 0, f"N{i}") for i in range(16)]
    report = run(board(tmp_path, fp("", 100, 100, *pads), fp("J1", 100, 110, *pads)))
    assert report["status"] == "incomplete" and len(report["not_scored"]["no_reference"]) == 1
    assert [p["reference"] for p in report["parts"]] == ["J1"]


def test_a_zone_inside_a_footprint_is_not_read_and_the_footprint_is_named(tmp_path: Path) -> None:
    inner = fp("U1", 100, 100, pad("1", 0, 0, "GND"), pad("2", 5, 0, "GND"), pad("3", 0, 5, "A"), zone("GND", 90, 90, 110, 110))
    report = run(board(tmp_path, inner, fp("J1", 110, 100, pad("1", 0, 0, "A"))), parts=["U1"], plane_nets=[])
    assert report["nets"]["footprints_with_unread_zones"] == ["U1"] and report["nets"]["joined_by_zone"] == []


def test_the_part_row_counts_pads_names_single_pad_nets_and_measures_the_anchor(tmp_path: Path) -> None:
    u1 = fp("U1", 100, 100, pad("1", 0, 0, "W"), pad("2", 6, 8, "LONE"), pad("3", 1, 1, None))
    row = part(run(board(tmp_path, u1, fp("J1", 110, 100, pad("1", 0, 0, "W"))), parts=["U1"]))
    assert (row["connected_pads"], row["nets_scored"], row["single_pad_nets"]) == (2, 1, ["LONE"])
    assert row["anchor_off_centre_mm"] == 5


# --- the pieces, against independent implementations ------------------------------------------------------------------


def test_the_crossing_test_agrees_with_shapely_touch_and_overlap_included() -> None:
    from shapely.geometry import LineString

    rng = random.Random(545)
    lines = [[rng.randint(0, 6) for _ in range(4)] for _ in range(120)]
    lines = np.array([s for s in lines if s[:2] != s[2:]], dtype=np.int64)
    ours = prs.meets(lines, lines)
    shapes = [LineString([s[:2], s[2:]]) for s in lines.tolist()]
    for i, j in itertools.product(range(len(lines)), repeat=2):
        assert ours[i, j] == shapes[i].intersects(shapes[j]), (lines[i], lines[j])
    far = np.array([[-1_050_000_000, -1_050_000_000, 1_050_000_000, 1_050_000_000],
                    [-1_050_000_000, 1_050_000_000, 1_050_000_000, -1_050_000_000]], dtype=np.int64)
    assert prs.meets(far, far).all()  # the largest allowed spans stay inside int64


def test_the_tree_is_a_minimum_spanning_tree() -> None:
    from scipy.sparse.csgraph import minimum_spanning_tree
    from scipy.spatial.distance import cdist

    rng = np.random.default_rng(545)
    for n in (2, 3, 17, 80):
        points = rng.integers(0, 10**8, (n, 2))
        edges = prs.tree(points, np.empty((0, n), dtype=bool))
        assert len(edges) == n - 1
        total = sum(math.dist(points[a], points[b]) for a, b in edges)
        assert total == pytest.approx(minimum_spanning_tree(cdist(points, points)).sum())
    joined = np.zeros((1, 80), dtype=bool)
    joined[0, ::2] = True
    assert len(prs.tree(points, joined)) == 40


def test_crossings_of_many_connections_are_all_counted() -> None:
    from shapely import STRtree
    from shapely.geometry import LineString

    rng = np.random.default_rng(1)
    own, other = ([rng.integers(0, 1000, (30, 4)) for _ in range(n)] for n in (20, 3))  # 600 lines of 20 nets, 90 of 3
    mine = [[LineString([s[:2], s[2:]]) for s in net.tolist()] for net in own]
    lines = [line for net in mine for line in net]
    rest = [LineString([s[:2], s[2:]]) for net in other for s in net.tolist()]
    inside = sum(int(STRtree(b).query(a, predicate="intersects").shape[1]) for a, b in itertools.combinations(mine, 2))
    outside = int(STRtree(rest).query(lines, predicate="intersects").shape[1])
    assert len(lines) > 2 * prs._CHUNK and prs._crossings(own, other) == (inside, outside)


def test_two_pads_on_one_spot_cross_nothing() -> None:
    dot, line = np.array([[5, 0, 5, 0]]), np.array([[0, 0, 10, 0]])
    assert prs._crossings([dot, line], []) == (0, 0) and prs._crossings([line], [dot]) == (0, 0)


@pytest.mark.parametrize("name", ["video", "tiny_tapeout", "stickhub"])
def test_pad_centres_per_rotation_equal_kicads_own(kicad_demos_dir: Path, tmp_path: Path, name: str) -> None:
    pcb = oracle.copy_board(kicad_demos_dir, oracle.POSITION_BOARDS[name], tmp_path / "b")
    angles = [0, 90, 180, 270, 45, 200]
    kicad = oracle._run_pcbnew_script(oracle.kicad_python(), REPO / "tests/_pcbnew_rotate.py", [pcb, *angles], tmp_path)
    compared = sides = 0
    for footprint in raw_geometry.read_footprints(write_layer.load(pcb)):
        for angle in angles:
            theirs = kicad[str(angle)][footprint.uuid]
            for p in footprint.pads:
                if not p.uuid or p.uuid not in theirs:
                    continue
                x, y = prs.centre(p, footprint, footprint.at_mm, angle)
                assert (x * 1e6, y * 1e6) == pytest.approx(theirs[p.uuid], abs=2), (footprint.reference, p.number, angle)
                compared += 1
                sides |= 1 if footprint.side == "front" else 2
    assert compared > 500
    if name == "stickhub":
        assert sides == 3  # both board sides


def test_a_drill_offset_turns_with_the_pad(tmp_path: Path) -> None:
    offset = '(pad "1" thru_hole rect (at 2 0 30) (size 2 1) (drill 0.5 (offset 1 0)) (layers "*.Cu") (net "A") (uuid "%s"))' % uid()
    pcb = board(tmp_path, fp("U1", 100, 100, offset, angle=30), fp("J1", 110, 100, pad("1", 0, 0, "A")))
    kicad = oracle._run_pcbnew_script(oracle.kicad_python(), REPO / "tests/_pcbnew_rotate.py", [pcb, 120], tmp_path)
    u1 = next(f for f in raw_geometry.read_footprints(write_layer.load(pcb)) if f.reference == "U1")
    x, y = prs.centre(u1.pads[0], u1, u1.at_mm, 120)
    assert (x * 1e6, y * 1e6) == pytest.approx(kicad["120"][u1.uuid][u1.pads[0].uuid], abs=2)
    assert math.dist((x, y), (100, 100)) == pytest.approx(3)  # 2 mm out plus the 1 mm offset, both turned


def test_the_current_pose_equals_the_board_as_stored(kicad_demos_dir: Path, tmp_path: Path) -> None:
    pcb = oracle.copy_board(kicad_demos_dir, oracle.POSITION_BOARDS["video"], tmp_path / "b")
    for footprint in raw_geometry.read_footprints(write_layer.load(pcb)):
        for p in footprint.pads:
            assert prs.centre(p, footprint, footprint.at_mm, footprint.angle_deg) == pytest.approx(
                raw_geometry.place(p.at_mm, p.angle_deg, p.offset_mm), abs=1e-9)


# --- the tool --------------------------------------------------------------------------------------------------------


def test_the_score_never_writes(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part())
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in pcb.parent.iterdir()}
    assert run(pcb, parts=["U1"], detail=True)["status"] == "scored"
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in pcb.parent.iterdir()} == before


async def _call(pcb: Path, **arguments) -> dict:
    from mcp.client import Client

    from boardproof.server import build_server

    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "placement"})
        result = await client.call_tool("score_part_rotations", {"pcb_path": str(pcb), **arguments})
    return json.loads(result.content[0].text)


def outlined(pcb: Path, item: str) -> Path:
    root = write_layer.load(pcb)
    for child in [c for c in root.children if (c.name or "").startswith("gr_")]:
        root.remove(child)
    root.append(parse_string(item))
    write_layer.save(root, pcb)
    return pcb


@pytest.mark.asyncio
async def test_positions_through_the_server_are_board_local_like_place_footprints(tmp_path: Path) -> None:
    rect = f'(gr_rect (start 50 40) (end 150 140) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "{uid()}"))'
    pcb = outlined(board(tmp_path, *turned_part()), rect)
    move = {"reference": "J1", "x": 40, "y": 60}  # page (90, 100)
    report = await _call(pcb, parts=["U1"], placements=[{"name": "left", "moves": [move]}])
    assert report["origin_mm"] == [50, 40]
    assert (part(report)["current"]["x"], part(report)["current"]["y"]) == (50, 60)
    # W is now 8 mm from J1 at 0 degrees, the other three lines are 12 mm
    assert poses(report, placement="left")[0]["length_mm"] == 8 + 3 * 12


@pytest.mark.asyncio
async def test_positions_need_an_outline_that_reads_exactly(tmp_path: Path) -> None:
    curve = ('(gr_curve (pts (xy 50 40) (xy 60 30) (xy 70 30) (xy 80 40)) (stroke (width 0.1) (type default)) '
             f'(layer "Edge.Cuts") (uuid "{uid()}"))')
    pcb = outlined(board(tmp_path, *turned_part()), curve)
    move = {"reference": "J1", "x": 40, "y": 60}
    refused = await _call(pcb, parts=["U1"], placements=[{"name": "left", "moves": [move]}])
    assert refused["status"] == "error" and "no known origin" in refused["reason"]
    assert (await _call(pcb, parts=["U1"]))["status"] == "scored"


@pytest.mark.asyncio
async def test_the_tool_is_read_only_and_its_text_states_the_limits() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import placement

    server = MCPServer("t")
    assert "score_part_rotations" in placement.build(server)
    tool = next(t for t in await server.list_tools() if t.name == "score_part_rotations")
    assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint is False
    assert set(tool.input_schema["properties"]) == {"pcb_path", "parts", "rotations", "placements", "plane_nets", "detail"}
    assert tool.input_schema["required"] == ["pcb_path"]
    for phrase in ("at least 16 connected pads", "minimum spanning tree", "Whether a pose fits is not checked",
                   "not verify_board", "BOARD-LOCAL", "footprints_with_unread_zones", "single_pad_nets",
                   "only a call with placements is refused", "without pads on unconnected-(...) nets and np_thru_hole pads",
                   "unless the net is left out as a plane"):
        assert phrase in tool.description, phrase
    assert "the tool refuses an outline it cannot read exactly" not in tool.description
    assert prs.MANY_PINS == 16


def test_the_skill_names_the_tool_and_its_limits() -> None:
    skill = " ".join((REPO / ".claude/skills/kicad-pcb/placement.md").read_text(encoding="utf-8").split())
    for phrase in ("score_part_rotations", "`supply_nets_counted`", "does not check that a pose fits"):
        assert phrase in skill, phrase


def test_every_demo_board_reads_and_every_many_pin_part_is_accounted_for(kicad_demos_dir: Path) -> None:
    total = 0
    for name in ("video", "stickhub", "pic_programmer", "multichannel"):
        report = run(Path(kicad_demos_dir) / oracle.POSITION_BOARDS[name])
        assert report["status"] in ("scored", "incomplete"), (name, report)
        for row in report["parts"]:
            assert row["best"]["crossings"] <= row["current"]["crossings"]
        total += report["parts_scored"]
    assert total > 5


@pytest.mark.parametrize("net", ["+5V_ESP", "3V3_EN"])
def test_an_unrecognised_voltage_net_is_named_apart_from_the_supply_nets(tmp_path: Path, net: str) -> None:
    """Issue 760: ``3V3_EN`` is no supply (issue 727); a rail left out of the allowlist is still named."""
    u1 = fp("U1", 100, 100, pad("1", -2, 0, "SIG"), pad("2", 2, 0, net))
    j1 = fp("J1", 90, 100, pad("1", 0, 0, "SIG"), pad("2", 0, 5, net))
    nets = run(board(tmp_path, u1, j1), parts=["U1"])["nets"]
    assert nets["supply_nets_counted"] == [] and nets["unrecognised_voltage_nets_counted"] == [net]
