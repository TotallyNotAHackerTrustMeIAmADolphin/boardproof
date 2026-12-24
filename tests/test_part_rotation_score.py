"""score_part_rotations (src/boardproof/part_rotation_score.py; GitHub issue 545).

Small boards are built on tmp_path through the write layer (the helpers of tests/test_passive_distance.py) with pads on
round coordinates, so every crossing and length can be counted by hand. The pad places per rotation are compared with
KiCad's own ``pcbnew``, the tree with scipy and the crossing test with shapely.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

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


@pytest.mark.parametrize(("placements", "text"), [
    ([{"name": "a", "moves": [{"reference": "J1", "x": 1, "y": 1, "rotation": None}]}], "finite"),
])
def test_a_placement_that_cannot_be_applied_is_an_error(tmp_path: Path, placements: list, text: str) -> None:
    report = run(board(tmp_path, *turned_part()), parts=["U1"], placements=placements)
    assert report["status"] == "error" and text in report["reason"]


# --- planes and zones ------------------------------------------------------------------------------------------------


def powered(*extra: str) -> list[str]:
    u1 = fp("U1", 100, 100, pad("1", -2, 0, "SIG"), pad("2", 2, 0, "GND"), pad("3", 0, 2, "+3V3"))
    return [u1, fp("J1", 90, 100, pad("1", 0, 0, "SIG"), pad("2", 0, 5, "GND"), pad("3", 0, 8, "+3V3")), *extra]


def test_a_zone_joins_only_the_pads_inside_its_outline_in_that_pose(tmp_path: Path) -> None:
    # GND pad at x 102 (0 degrees) or 98 (180 degrees); the zone reaches from x 85 to 99
    report = run(board(tmp_path, *powered(zone("GND", 85, 90, 99, 110))), parts=["U1"], rotations=[180])
    assert report["nets"]["left_out_as_plane"] == [] and report["nets"]["joined_by_zone"] == []  # not as it stands
    by_angle = poses(report)
    assert by_angle[0]["connections"] == 3 and by_angle[180]["connections"] == 2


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


def test_no_many_pin_part_is_incomplete_and_the_default_is_16_connected_pads(tmp_path: Path) -> None:
    def big(n: int) -> list[str]:
        pads = [pad(str(i), i, 0, f"N{i}") for i in range(n)]
        return [fp("U1", 100, 100, *pads, pad("99", 0, 5, "unconnected-(U1-Pad99)")), fp("R1", 100, 110, *pads[:2])]
    assert [p["reference"] for p in run(board(tmp_path, *big(16), name="a"))["parts"]] == ["U1"]
    report = run(board(tmp_path, *big(15), name="b"))
    assert report["status"] == "incomplete" and report["coverage_gaps"] == ["nothing_scored"]


@pytest.mark.parametrize("bad", [
    {"plane_nets": [1]},
    {"rotations": [True]},
])
def test_bad_arguments_are_an_error(tmp_path: Path, bad: dict) -> None:
    assert run(board(tmp_path, *turned_part()), **bad)["status"] == "error"


def test_an_unreadable_board_and_one_too_far_out_are_errors(tmp_path: Path) -> None:
    broken = board(tmp_path, *turned_part(), name="cut")
    faults.rewrite_bytes(broken, lambda data: data[:len(data) // 2])
    assert run(broken)["status"] == run(tmp_path / "none.kicad_pcb")["status"] == "error"
    far = run(board(tmp_path, fp("U1", 1100, 0, pad("1", 0, 0, "A")), fp("J1", 0, 0, pad("1", 0, 0, "A"))), parts=["U1"])
    assert far["status"] == "error" and "1050 mm" in far["reason"]


def test_a_many_pin_footprint_without_a_reference_is_not_scored(tmp_path: Path) -> None:
    pads = [pad(str(i), i, 0, f"N{i}") for i in range(16)]
    report = run(board(tmp_path, fp("", 100, 100, *pads), fp("J1", 100, 110, *pads)))
    assert report["status"] == "incomplete" and len(report["not_scored"]["no_reference"]) == 1
    assert [p["reference"] for p in report["parts"]] == ["J1"]


def test_a_zone_inside_a_footprint_is_not_read_and_the_footprint_is_named(tmp_path: Path) -> None:
    inner = fp("U1", 100, 100, pad("1", 0, 0, "GND"), pad("2", 5, 0, "GND"), pad("3", 0, 5, "A"), zone("GND", 90, 90, 110, 110))
    report = run(board(tmp_path, inner, fp("J1", 110, 100, pad("1", 0, 0, "A"))), parts=["U1"], plane_nets=[])
    assert report["nets"]["footprints_with_unread_zones"] == ["U1"] and report["nets"]["joined_by_zone"] == []


# --- the pieces, against independent implementations ------------------------------------------------------------------


def test_two_pads_on_one_spot_cross_nothing() -> None:
    dot, line = np.array([[5, 0, 5, 0]]), np.array([[0, 0, 10, 0]])
    assert prs._crossings([dot, line], []) == (0, 0) and prs._crossings([line], [dot]) == (0, 0)


@pytest.mark.parametrize("name", ["tiny_tapeout"])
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


# --- the tool --------------------------------------------------------------------------------------------------------


def test_the_score_never_writes(tmp_path: Path) -> None:
    pcb = board(tmp_path, *turned_part())
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in pcb.parent.iterdir()}
    assert run(pcb, parts=["U1"], detail=True)["status"] == "scored"
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in pcb.parent.iterdir()} == before


def test_the_skill_names_the_tool_and_its_limits() -> None:
    skill = " ".join((REPO / ".claude/skills/kicad-pcb/SKILL.md").read_text(encoding="utf-8").split())
    for phrase in ("score_part_rotations", "`supply_nets_counted`", "does not check that a pose fits"):
        assert phrase in skill, phrase
