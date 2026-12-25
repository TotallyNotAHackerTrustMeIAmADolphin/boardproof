"""cut_circle, add_circle and move_corners of propose_zone_outline_edits (GitHub issue 630)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from boardproof import edge_loops, zone_outline_edit as zo
from tests.test_zone_outline_edit import _ARC, LEFT, A, B, _board, _propose, _raw_outline, _two, _zone

MIDDLE = (147, 87)  # on the right edge of the left zone, (137, 79) to (147, 96)
CUT = {"x": 147, "y": 87, "radius": 3}
BACK = {"x": 143, "y": 86, "width": 4, "height": 2}  # fills a part of CUT again


def _reach(ring: list, middle: tuple = MIDDLE) -> tuple[float, float]:
    """The nearest and the farthest point, from ``middle``, of the outline's part within 3.5 mm of it."""
    near = min(edge_loops.point_segment_distance(middle, a, b) for a, b in zip(ring, ring[1:] + ring[:1], strict=True))
    return near, max(d for p in ring if (d := math.dist(p, middle)) < 3.5)


def test_circles_and_corners_are_written_filled_and_measured(tmp_path: Path) -> None:
    """The one run through the real fill and DRC: a cut circle, a disc added on the left edge and a moved corner."""
    pcb = _two(tmp_path)
    proposal = _propose(pcb, tmp_path, {"uuid": A, "cut_circle": CUT}, {"uuid": A, "move_corners": [{"from": [147, 96], "to": [146, 95]}]},
                        {"uuid": B, "cut_circle": {"x": 160, "y": 87, "radius": 0.5}}, {"uuid": B, "add_circle": {"x": 150, "y": 90, "radius": 1}})
    assert proposal["status"] == "proposed", proposal
    left, right = proposal["zones"]
    assert left["cut_circles"] == [CUT | {"nearest_mm": pytest.approx(3, abs=1e-5)}] and left["cut_circles"][0]["nearest_mm"] >= 3
    assert left["outline_area_mm2"]["after"] == pytest.approx(170 - math.pi * 9 / 2 - (10 + 6) / 2, abs=0.05)
    assert right["outline_area_mm2"]["after"] == pytest.approx(170 - math.pi / 8 + math.pi / 2, abs=0.05)
    done = zo.confirm_zone_outline_edits(pcb, proposal["revision_token"])
    assert done["status"] == "edited" and done["zones"][0]["cut_circles"] == left["cut_circles"], done
    ring = _raw_outline(Path(done["output_pcb"]), A)
    assert (146, 95) in ring and (147, 96) not in ring and [list(p) for p in ring] == left["outline_after"]
    near, far = _reach(ring)
    assert 3 <= near and far <= 3.0101
    assert done["zones"][0]["fill_area_mm2"]["B.Cu"]["after"] < done["zones"][0]["fill_area_mm2"]["B.Cu"]["before"] - 14


@pytest.mark.parametrize("radius", [0.05, 1.6, 4, 7.9])
def test_a_cut_never_comes_nearer_and_a_disc_never_reaches_further_than_the_radius(radius: float) -> None:
    square = [(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)]
    middle = (0.0, 10.123456)
    circle = {"x": middle[0], "y": middle[1], "radius": radius}
    cut = zo._with_circle(square, "cut_circle", circle)
    near = min(edge_loops.point_segment_distance(middle, a, b) for a, b in zip(cut, cut[1:] + cut[:1], strict=True))
    assert radius <= near < radius + 1e-5
    assert max(math.dist(p, middle) for p in cut if p not in square) < radius + 0.0101
    disc = zo._with_circle(square, "add_circle", circle)
    assert max(math.dist(p, middle) for p in disc if p not in square) <= radius
    chords = [edge_loops.point_segment_distance(middle, a, b) for a, b in zip(disc, disc[1:] + disc[:1], strict=True) if a[0] < 0 or b[0] < 0]
    assert len(chords) >= 2 and min(chords) > radius - 0.0101


@pytest.mark.parametrize(("edits", "reason"), [
    ([{"cut_circle": {"x": 142, "y": 87, "radius": 1}}], "cut_circle would make a hole"),
    ([{"cut_circle": {"x": 142, "y": 87, "radius": 6}}], "splits the zone"),
    ([{"cut_circle": {"x": 142, "y": 87, "radius": 30}}], "cut_circle removes the whole zone"),
    ([{"cut_circle": {"x": 149, "y": 87, "radius": 1}}], "changes nothing"),
    ([{"add_circle": {"x": 149, "y": 87, "radius": 1}}], "the circle does not share an edge"),
    ([{"add_circle": {"x": 149, "y": 87, "radius": 2.5}}], "meets zone " + B),
    ([{"cut_circle": CUT | {"radius": 0}}], "radius must be above 0 and at most 100 mm"),
    ([{"cut_circle": CUT | {"radius": 100.1}}], "radius must be above 0 and at most 100 mm"),
    ([{"cut_circle": {"x": 147, "y": 87}}], "exactly the numbers x, y and radius"),
    ([{"cut_circle": CUT | {"r": 3}}], "unknown key 'r'"),
    ([{"cut_circle": CUT}, {"add_rect": BACK}], "0.0 mm from the middle of cut_circle"),
    ([{"cut_circle": CUT}, {"outline": [[137, 79], [145, 79], [145, 96], [137, 96]]}], "2.0 mm from the middle of cut_circle"),
    ([{"move_corners": []}], "move_corners must be a non-empty list"),
    ([{"move_corners": [{"from": [147, 96]}]}], "lacks the required key 'to'"),
    ([{"move_corners": [{"from": [147, 95.9], "to": [146, 95]}]}], "no corner of the outline is at (147, 95.9); the nearest is (147.0, 96.0)"),
    ([{"move_corners": [{"from": [147, 96], "to": [146, 95]}, {"from": [147, 96], "to": [145, 95]}]}], "named twice"),
    ([{"move_corners": [{"from": [147, 96], "to": [147, 96]}]}], "move_corners changes nothing"),
    ([{"move_corners": [{"from": [147, 96], "to": [130, 70]}]}], "leaves the board outline"),
    ([{"move_corners": [{"from": [147, 96], "to": [136.5, 85]}]}], "crosses itself"),
    ([{"move_corners": [{"from": [147, 96], "to": [147, 79]}]}], "repeats a point"),
    ([{"move_corners": [{"from": [147, 96], "to": [1e6, 79]}]}], "at most 100000 mm"),
])
def test_a_circle_or_a_corner_is_refused_with_its_reason(tmp_path: Path, edits: list[dict], reason: str) -> None:
    result = _propose(_two(tmp_path), tmp_path, *({"uuid": A} | e for e in edits))
    assert result["status"] == "refused" and reason in result["reason"], result
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("edit", [{"cut_circle": CUT}, {"move_corners": [{"from": [137, 79], "to": [138, 80]}]}])
def test_an_outline_with_an_arc_takes_neither(tmp_path: Path, edit: dict) -> None:
    result = _propose(_board(tmp_path, _zone(A, LEFT, polygon=_ARC)), tmp_path, {"uuid": A} | edit)
    assert result["status"] == "refused" and "has an arc in its outline" in result["reason"], result


def test_corners_of_one_edit_move_together(tmp_path: Path) -> None:
    """One after the other they would cross on the way."""
    moves = [{"from": [137, 79], "to": [147, 79]}, {"from": [147, 79], "to": [147, 96]}, {"from": [147, 96], "to": [137, 96]}, {"from": [137, 96], "to": [137, 79]}]
    result = _propose(_two(tmp_path), tmp_path, {"uuid": A, "move_corners": moves})
    assert result["zones"][0]["outline_after"] == [[147, 79], [147, 96], [137, 96], [137, 79]], result
