"""Issue 298: clear a window of track segments and move track ends in place (propose/confirm).

Fixtures are tmp copies of the imported rung-1 board with copper added through the write layer far away from
every pad (x 1 to 12 mm; the footprints sit near x 190), as tests/test_dangling_copper.py does. Coordinates are
the raw (page) coordinates of the file; every assertion reads the raw (start)/(end)/(at) tokens back.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import track_edit as te, write_layer
from tests.test_dangling_copper import NET, U, _add, _seg, _via
from tests.test_orphan_footprints import _cli, _digest, make_board

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


@pytest.fixture()
def board(tmp_path: Path) -> Path:
    pcb = make_board(tmp_path)
    _add(
        pcb,
        _seg(1, (1, 1), (2, 1)),  # inside the window
        _seg(2, (2, 1), (3, 1)),  # inside the window
        _seg(3, (3, 1), (9, 1)),  # one end outside
        _seg(4, (1, 2), (2, 2), layer="B.Cu"),  # other layer
        _seg(5, (1, 3), (2, 3), net="GND"),  # other net
        _seg(6, (5, 5), (6, 5), net="/CC1"),
        _via(7, (6, 5), "/CC1"),
        _seg(8, (6, 5), (7, 5), layer="B.Cu", net="/CC1"),
        _seg(9, (10, 5), (11, 5), net="VBUS", locked=True),
    )
    return pcb


def _node(pcb: Path, n: int):
    return next(c for c in write_layer.load(pcb).children if not c.is_atom and c.find("uuid") is not None and str(c.find("uuid").values[0]) == U.format(n))


def _xy(node, tag: str) -> list[float]:
    return [float(v) for v in node.find(tag).values[:2]]


WINDOW = {"net": NET, "layer": "F.Cu", "x_min": 0.5, "y_min": 0.5, "x_max": 3.5, "y_max": 1.5}


def _confirm(pcb: Path, proposal: dict) -> dict:
    assert proposal["status"] == "proposed", proposal
    return te.confirm_track_edit(pcb, proposal["revision_token"])


def test_self_check_fires_on_a_corrupted_write(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2]}])
    real = te._apply

    def corrupt(root, plan):
        real(root, plan)
        seg = next(c for c in root.children if not c.is_atom and c.name == "segment")
        write_layer.set_number(seg.find("start"), 0, 77)  # an unintended change

    monkeypatch.setattr(te, "_apply", corrupt)
    before = _digest(board.parent.parent)
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _digest(board.parent.parent) == before


def test_self_check_fires_when_a_removed_segment_survives(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    monkeypatch.setattr(te, "_apply", lambda root, plan: None)  # nothing is removed
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["code"] == "write_not_verified", result


def test_self_check_fires_when_a_trailing_removed_segment_survives(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(board, _seg(21, (30, 30), (31, 30)))  # the last top-level node: a dropped count check alone would miss it
    window = {"net": NET, "layer": "F.Cu", "x_min": 29, "y_min": 29, "x_max": 32, "y_max": 31, "expected": 1}
    proposal = te.propose_track_window_clear(board, [window])
    monkeypatch.setattr(te, "_apply", lambda root, plan: None)
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["code"] == "write_not_verified", result


def test_self_check_fires_when_a_moved_end_misses_its_target(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2]}])
    plan = proposal and te._PENDING._entries[proposal["revision_token"]].payload["plan"]
    real = te._apply
    monkeypatch.setattr(te, "_apply", lambda root, p: real(root, {**p, "moves": [[u, t, [x, y + 0.08]] for u, t, (x, y) in p["moves"]]}))
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert plan["moves"] and result["code"] == "write_not_verified", result


def test_move_refuses_locked_copper(board: Path) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": "VBUS", "layer": "F.Cu", "from": [11, 5], "to": [11, 6]}])
    assert proposal["status"] == "refused" and "locked" in proposal["reason"], proposal


def test_window_clear_refuses_a_group_member(board: Path) -> None:
    group = SExp.list("group", write_layer.string(""), SExp.list("members", write_layer.string(U.format(1))))
    _add(board, group)
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    assert proposal["status"] == "refused" and "group member" in proposal["reason"], proposal


def _arc(n: int, a, b, layer="F.Cu") -> SExp:
    return SExp.list(
        "arc",
        SExp.list("start", write_layer.number(a[0]), write_layer.number(a[1])),
        SExp.list("mid", write_layer.number((a[0] + b[0]) / 2), write_layer.number(a[1] + 0.5)),
        SExp.list("end", write_layer.number(b[0]), write_layer.number(b[1])),
        SExp.list("width", write_layer.number(0.2)),
        SExp.list("layer", write_layer.string(layer)),
        SExp.list("net", write_layer.string(NET)),
        SExp.list("uuid", write_layer.string(U.format(n))),
    )
