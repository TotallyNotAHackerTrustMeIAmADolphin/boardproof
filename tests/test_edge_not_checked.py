"""Issue 838: the placement checks do not answer as if a board edge they never looked at had passed.

The edge rules (``edge_clearance``, ``off_board``, ``edge_connector_placement``) are the library's, and it compares
footprints with one bounding box. They count as looked at only when the outline is proven to be that box.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.schema import pcb as kicad_pcb
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.toolsets import verification

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
EDGE_RULES = ["edge_clearance", "off_board", "edge_connector_placement"]
A, B, C, D = (136, 77.5), (161, 77.5), (161, 97.5), (136, 97.5)


def _tool(name: str):
    mcp = MCPServer("test")
    verification.build(mcp)
    return mcp._tool_manager.get_tool(name).fn


def _line(a, b, n):
    return (f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type solid))'
            f' (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-{n:012d}"))')


def _loop(*pts, n=0):
    return [_line(pts[i], pts[(i + 1) % len(pts)], n + i + 1) for i in range(len(pts))]


def _rect(a, c, extra=""):
    return (f'(gr_rect (start {a[0]} {a[1]}) (end {c[0]} {c[1]}) {extra} (stroke (width 0.05) (type solid))'
            ' (fill no) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-000000000099"))')


def _board(tmp_path: Path, edges: list[str]) -> str:
    pcb = tmp_path / "b.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.find("layer") is not None
                 and c.find("layer").values[:1] == ["Edge.Cuts"]]:
        root.remove(node)
    for text in edges:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return str(pcb)


def _answers(pcb: str):
    return (_tool("pcb_check_placement")(pcb), _tool("pcb_validate_proposed_placements")(pcb, {"R1": [500.0, 500.0, 0.0]}),
            _tool("pcb_check_collisions")(pcb))


def _assert_not_checked(pcb: str, why: str) -> None:
    placement, proposed, collisions = _answers(pcb)
    for out in (placement, proposed, collisions):
        assert out["status"] == "incomplete"
        assert why in out["reason"]
        assert out["not_checked"] == EDGE_RULES
    assert placement["passed"] is not True
    assert proposed["is_valid"] is not True


@pytest.mark.parametrize(("edges", "why"), [
    ([], "no Edge.Cuts outline"),
    (_loop(A, B, C, D)[:3], "not one axis-aligned rectangle"),
    (_loop(A, C, B, D), "not one axis-aligned rectangle"),
    (_loop(A, B, (161, 87), (150, 87), (150, 97.5), D), "not one axis-aligned rectangle"),
    ([_rect(A, C, "(radius 5)")], "radius"),
    ([_rect(A, B)], "no area"),
    ([_rect(A, C), *_loop((140, 80), (145, 80), (145, 85), (140, 85))], "cut-out"),
], ids=["empty", "open", "bowtie", "l_shape", "corner_radius", "flat", "slot"])
def test_an_outline_that_is_not_proven_is_not_passed(tmp_path, edges, why):
    _assert_not_checked(_board(tmp_path, edges), why)


def test_the_other_checks_keep_their_results(tmp_path):
    """Two footprints on top of each other are still reported on a board without an outline."""
    pcb = _board(tmp_path, [])
    out = _tool("pcb_validate_proposed_placements")(pcb, {"R1": [20.0, 20.0, 0.0], "D1": [20.0, 20.0, 0.0]})
    assert out["collision_count"] > 0 and out["is_valid"] is False and out["status"] == "incomplete"


@pytest.mark.parametrize("edges", [_loop(A, B, C, D), [_rect(A, C)]], ids=["four_lines", "rect"])
def test_a_proven_rectangle_is_checked(tmp_path, edges):
    placement, proposed, collisions = _answers(_board(tmp_path, edges))
    assert [o["status"] for o in (placement, proposed, collisions)] == ["complete"] * 3
    assert not any("not_checked" in o for o in (placement, proposed, collisions))
    assert "off_board" in {c["violation_type"] for c in proposed["collisions"]}


def test_a_library_outline_that_differs_is_not_proven(tmp_path, monkeypatch):
    pcb = _board(tmp_path, _loop(A, B, C, D))
    monkeypatch.setattr(kicad_pcb.PCB, "get_board_outline", lambda self: [(0.0, 0.0), (5.0, 0.0), (5.0, 5.0)])
    _assert_not_checked(pcb, "kicad_tools reads another outline")
