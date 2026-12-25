"""Follow-ups of issue 214 (GitHub issue 219): the Edge.Cuts chaining gap against KiCad's tolerance,
the guards of ``placement_anchor.cutout_boxes`` pinned directly (through ``place_footprints`` the frame
check shadows them), the ARCHITECTURE sentences on well-formed slots, and a ``gr_curve`` outer loop.

Boards are the golden board (outline (123.5, 85) to (173.5, 125)) with Edge.Cuts items replaced or added
through the write layer's tree API on a ``tmp_path`` copy; geometry is read off the raw tokens.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import edge_loops, placement_anchor, write_layer
from boardproof.toolsets import placement as placement_toolset
from tests.test_placement_rounded_outline import BOX, _golden, _line, _replace_outline

X0, Y0, X1, Y1 = BOX
CURVE = ('(gr_curve (pts (xy 123.5 85) (xy 150 80) (xy 160 90) (xy 173.5 85)) (stroke (width 0.1) (type default)) '
         '(layer "Edge.Cuts") (uuid "22222222-2222-2222-2222-222222222222"))')


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _rect(gap: float = 0.0, dy: float = 0.0) -> list[SExp]:
    """The golden rectangle of four lines whose first line ends ``gap`` mm short of the second line's start
    (and ``dy`` mm off it in y: a diagonal gap)."""
    return [_line((X0, Y0), (X1 - gap, Y0 + dy)), _line((X1, Y0), (X1, Y1)), _line((X1, Y1), (X0, Y1)), _line((X0, Y1), (X0, Y0))]


def _board(tmp_path: Path, name: str, nodes: list[SExp]) -> Path:
    return _replace_outline(_golden(tmp_path, name), nodes)


def _cutouts(pcb: Path):
    return placement_anchor.cutout_boxes(write_layer.load(pcb))


def test_each_open_chain_reports_the_nearest_of_its_own_free_ends(tmp_path):
    nodes = _rect(5e-4) + [_line((130, 90), (140, 100))]  # a gap of 5e-4 mm at a corner, and a stray line of length 14.14 mm
    problems = edge_loops.classify(write_layer.load(_board(tmp_path, "two", nodes))).problems
    assert sum("is 0.0005 mm from another free end" in p for p in problems) >= 1, problems
    assert sum("is 14.1 mm from another free end" in p for p in problems) == 1, problems
    assert not any("is 40 mm" in p or "is 50 mm" in p for p in problems), problems


# ---- 1. the chaining gap -------------------------------------------------------------------------------


KICAD_SENTENCE = "a gap above that is invalid_outline"
GAP_RE = re.compile(r"its nearest free end is ([0-9.e-]+) mm from another free end")


def _claims_are_true(problem: str) -> None:
    """A gap figure and the KiCad sentence appear together, only for a real gap above SNAP."""
    m = GAP_RE.search(problem)
    assert (m is not None) == (KICAD_SENTENCE in problem), problem
    if m:
        assert float(m.group(1)) > edge_loops.SNAP, problem
    else:
        assert "join other open chains" not in problem and "0 mm" not in problem, problem


def _open_chain_problems(tmp_path, name, nodes):
    problems = edge_loops.classify(write_layer.load(_board(tmp_path, name, nodes))).problems
    assert problems, "expected an open chain"
    return problems


@pytest.mark.parametrize("name,extra", [
    ("zero_length", [_line((130, 90), (130, 90))]),
])
def test_an_open_chain_without_a_real_gap_claims_no_gap_and_no_kicad_rule(tmp_path, name, extra):
    for problem in _open_chain_problems(tmp_path, name, _rect() + extra):
        _claims_are_true(problem)
        assert "open chain" in problem


def test_a_closed_outline_never_computes_the_free_ends(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(edge_loops, "_free_ends", lambda pieces: calls.append(1) or [])
    assert edge_loops.classify(write_layer.load(_board(tmp_path, "closed", _rect()))).problems == ()
    assert calls == []
    _open_chain_problems(tmp_path, "open", _rect(5e-4))
    assert calls, "an open chain asks for the free ends"


def test_the_free_ends_are_computed_once_however_many_chains_are_open(tmp_path, monkeypatch):
    calls = []
    real = edge_loops._free_ends
    monkeypatch.setattr(edge_loops, "_free_ends", lambda pieces: calls.append(1) or real(pieces))
    strays = [_line((130 + i, 90), (130 + i, 91)) for i in range(5)]
    problems = _open_chain_problems(tmp_path, "many", _rect() + strays)
    assert len(problems) == 5 and len(calls) == 1


# ---- 2. the guards of cutout_boxes, called directly ----------------------------------------------------


def _add(pcb: Path, text: str) -> Path:
    root = write_layer.load(pcb)
    root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def test_cutout_boxes_guard_on_read_problems_a_stray_text(tmp_path):
    pcb = _add(_golden(tmp_path), '(gr_text "EDGE" (at 150 90 0) (layer "Edge.Cuts") (effects (font (size 1 1) (thickness 0.15))))')
    with pytest.raises(placement_anchor.EdgeCutsUnreadable, match="is not read exactly: gr_text on Edge.Cuts"):
        _cutouts(pcb)


def test_cutout_boxes_guard_on_a_footprint_carrying_edge_cuts(tmp_path):
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    fp = next(n for n in root.children if not n.is_atom and n.name == "footprint")
    fp.append(parse_string('(fp_line (start 0 0) (end 1 1) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))'))
    write_layer.save(root, pcb)
    with pytest.raises(placement_anchor.EdgeCutsUnreadable, match="a footprint carries Edge.Cuts items"):
        _cutouts(pcb)


def test_cutout_boxes_guard_on_an_open_outline_with_no_outer_loop(tmp_path):
    pcb = _board(tmp_path, "open", _rect()[:3])
    with pytest.raises(placement_anchor.EdgeCutsUnreadable, match="no outer loop that can be read: an open chain"):
        _cutouts(pcb)


def test_cutout_boxes_still_returns_the_slot_of_a_well_formed_board(tmp_path):
    pcb = _board(tmp_path, "slot", _rect() + [_line((130, 90), (140, 90)), _line((140, 90), (140, 100)),
                                              _line((140, 100), (130, 100)), _line((130, 100), (130, 90))])
    assert _cutouts(pcb) == ((130.0, 90.0, 140.0, 100.0),)


# ---- 3. the ARCHITECTURE sentences on well-formed slots ------------------------------------------------


def test_architecture_states_what_well_formed_slots_are_and_that_they_are_not_refused():
    arch = (Path(__file__).parents[1] / "docs" / ("ARCHITECTURE" + ".md")).read_text(encoding="utf-8")
    assert arch.count("well-formed slots") == 2
    assert "circles, rectangular polygons, stadiums and well-formed slots (separate inner loops) are not refused" in arch
    assert "a circle, a stadium or a rectangular `gr_poly` with well-formed slots (`placement_anchor.cutout_boxes`)" in arch


# ---- 4. a gr_curve outer loop ---------------------------------------------------------------------------


@pytest.mark.parametrize("nodes", [_rect()[1:]])
def test_a_gr_curve_outer_loop_is_refused_by_name(tmp_path, tools, nodes):
    """The curve alone, or the curve as the missing first side of a rectangle: never read, so never an outline."""
    pcb = _board(tmp_path, "curve", nodes)
    _add(pcb, CURVE)
    with pytest.raises(placement_anchor.EdgeCutsUnreadable, match=r"gr_curve 22222222-2222-2222-2222-222222222222 is not read"):
        _cutouts(pcb)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "R1", "x": 10.0, "y": 5.0}])
    # the frame check refuses first (no code), naming the curve; cutout_boxes above is the second wall
    assert result["status"] == "error" and "1 gr_curve" in result["reason"] and "nothing was moved" in result["reason"], result
    assert pcb.read_bytes() == before


def test_architecture_records_the_measured_chaining_tolerance():
    arch = (Path(__file__).parents[1] / "docs" / ("ARCHITECTURE" + ".md")).read_text(encoding="utf-8")
    assert "reports no `invalid_outline` for gaps of 1e-4, 2e-4, 5e-4, 9e-4, 1e-3, 2e-3, 5e-3, 9.9e-3 and 1e-2 mm and reports it from 1.01e-2 mm up" in arch
    assert "KiCad's default chaining tolerance is 0.01 mm. `edge_loops.SNAP` stays 1e-4 mm" in arch
    assert "KiCad judges the Euclidean length of the gap" in arch and "the tool's `close()` is a box of SNAP per axis" in arch
    assert edge_loops.SNAP == 1e-4
