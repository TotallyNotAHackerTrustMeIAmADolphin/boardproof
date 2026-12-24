"""Edge.Cuts as one outer loop plus slots (src/boardproof/edge_loops.py, GitHub issue 132).

Boards are the golden board (outline (123.5, 85) to (173.5, 125), a 50 x 40 rectangle of four
``gr_line``) with Edge.Cuts items added through the write layer's tree API and saved with
``write_layer.save``. Every expectation is a literal read off the coordinates written here.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import edge_loops, write_layer
from tests._fixture_copy import copy_fixture

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"


def _stroke():
    return SExp.list("stroke", SExp.list("width", 0.1), SExp.list("type", "default"))


def line(a, b, ident=None):
    return SExp.list("gr_line", SExp.list("start", *a), SExp.list("end", *b), _stroke(),
                     SExp.list("layer", "Edge.Cuts"), SExp.list("uuid", ident or str(uuid.uuid4())))


def rect_lines(x0, y0, x1, y1):
    c = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return [line(c[i], c[(i + 1) % 4], f"rect-{x0}-{y0}-{i}") for i in range(4)]


def board_with(tmp_path: Path, nodes) -> Path:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    pcb = tmp_path / "proj" / GOLDEN_NAME
    root = write_layer.load(pcb)
    for node in nodes:
        root.append(node)
    write_layer.save(root, pcb)
    return pcb


def classify(pcb: Path):
    return edge_loops.classify(write_layer.load(pcb))


# --------------------------------------------------------------------------- the 2-D helpers


@pytest.mark.parametrize(
    ("a", "b", "c", "d", "expected"),
    [
        ((0, 0), (2, 0), (1, 0), (3, 0), True),  # parallel
    ],
)
def test_segments_intersect(a, b, c, d, expected):
    assert edge_loops.segments_intersect(a, b, c, d) is expected


def test_shape_distance_counts_containment_unless_asked_not_to():
    big = [(0, 0), (10, 0), (10, 10), (0, 10)]
    small = [(4, 4), (6, 4), (6, 6), (4, 6)]
    assert edge_loops.ring_distance(small, big) == 0.0  # inside: no gap
    assert edge_loops.boundary_distance(small, big) == pytest.approx(4.0)  # the gap to the contour
    assert edge_loops.boundary_distance(small, [(20, 4), (22, 4), (22, 6), (20, 6)]) == pytest.approx(14.0)
    assert edge_loops.shape_distance(small, True, [(5, 5)], False) == 0.0  # a point inside a ring
    assert edge_loops.shape_distance(small, True, [(8, 5)], False) == pytest.approx(2.0)


def test_ring_is_simple_rejects_a_bow_tie_and_a_repeated_point():
    assert edge_loops.ring_is_simple([(0, 0), (4, 0), (4, 4), (0, 4)])
    assert not edge_loops.ring_is_simple([(0, 0), (4, 4), (4, 0), (0, 4)])  # bow tie
    assert not edge_loops.ring_is_simple([(0, 0), (4, 0), (4, 0), (0, 4)])
    assert not edge_loops.ring_is_simple([(0, 0), (4, 0)])


def test_arc_points_follow_the_side_the_mid_point_names():
    pts = edge_loops.arc_points((158, 114), (159, 115), (158, 116))  # the right cap of a stadium
    assert pts[0] == (158, 114) and pts[-1] == (158, 116)
    assert max(p[0] for p in pts) == pytest.approx(159.0, abs=1e-3)
    assert edge_loops.arc_points((0, 0), (1, 0), (2, 0)) is None
