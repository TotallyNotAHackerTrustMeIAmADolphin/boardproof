"""Issue 943: the imported session's new copper is compared item by item. Copper proven to change
nothing is left out and named; an item only one reader has refuses, names it and keeps the session.

The board is ``zone_obstacle`` (a filled GND zone) with a hand-laid track and via; KiCad's export and
import are real, Freerouting is replaced at its process boundary."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import ses_copper, write_layer
from boardproof.toolsets import routing as routing_toolset
from tests._fixture_copy import copy_fixture
from tests.test_pcbnew_specctra import (
    FIXTURES,
    PROPOSE_TOOLS,
    _VIA,
    _fake_freerouting,
    _session,
    _tools,
    needs_kicad_python,
)
from tests._self_check_helpers import top_nodes


def _hand_laid_board(tmp_path: Path, via_size: float = 0.8) -> Path:
    """``zone_obstacle`` with a hand-laid GND track (145,94)-(150,94) and a via at (152,94), page mm."""
    project = tmp_path / "proj"
    copy_fixture(FIXTURES / "zone_obstacle", project)
    board = project / "zone_obstacle.kicad_pcb"
    ox, oy = write_layer.load_pcb(board).board_origin
    track = {"start": [145 - ox, 94 - oy], "end": [150 - ox, 94 - oy], "width_mm": 0.25, "layer": "F.Cu", "net": "GND"}
    via = {"x": 152 - ox, "y": 94 - oy, "net": "GND", "size_mm": via_size, "drill_mm": 0.4, "layers": ["F.Cu", "B.Cu"]}
    routing_toolset._apply_specs(board, [track], [via])
    return board


def _wire(x1: float, y1: float, x2: float, y2: float) -> str:
    """A GND wire between two page points in mm (the session counts in 0.1 um, y up)."""
    return (f"(wire (path F.Cu 2500 {x1 * 10000:.2f} {-y1 * 10000:.2f} {x2 * 10000:.2f} {-y2 * 10000:.2f}))")


def _gnd(*items: str) -> str:
    return f"(net GND {' '.join(items)})"


_HAND_VIA = f"(via {_VIA} 1520000 -940000)"


def _ends(board: Path) -> list:
    return sorted((tuple(s.find("start").values), tuple(s.find("end").values))
                  for s in top_nodes(write_layer.load(board), "segment"))


@needs_kicad_python
def test_harmless_copies_are_left_out_named_and_the_rest_is_confirmed(tmp_path, monkeypatch):
    board = _hand_laid_board(tmp_path)
    _fake_freerouting(monkeypatch, _session(_gnd(
        _wire(140, 80, 145, 80),
        _wire(140, 80, 145, 80),  # (a) the same twice
        _wire(145, 80, 145, 80),  # (b) length 0 at the end of a track: its copper is there already
        _wire(140, 82, 140, 82),  # (b') a lone dot: nothing covers it, so it is written as both readers have it
        _wire(145, 94, 150, 94),  # (c) equal to the hand-laid one
        _wire(145, 94, 150.000001, 94),  # (d) 1 nm longer: new copper
        _wire(150, 94, 145, 94),  # (e) the hand-laid one, ends swapped
        _HAND_VIA,
    )))
    tools = _tools()

    proposal = tools["propose_route_with_retry"](str(board), acknowledge_unmodeled_zone_risk=True, max_attempts=1)

    assert proposal["status"] == "pending_confirmation", proposal
    left_out = proposal["attempts"][0]["ses_import"]["copper_left_out"]
    assert left_out["by_reason"] == {ses_copper.ON_BOARD: 3, ses_copper.NEW_TWICE: 1, ses_copper.DOT: 1}, left_out
    assert left_out["count"] == len(left_out["items"]) == 5
    assert all(item["net"] == "GND" for item in left_out["items"])
    assert (proposal["trace_count"], proposal["via_count"], proposal["router_flags"]) == (3, 0, [])

    done = tools["confirm_route"](str(board), proposal["revision_token"])

    assert done["status"] == "confirmed", done
    assert _ends(board) == [
        ((140.0, 80.0), (145.0, 80.0)), ((140.0, 82.0), (140.0, 82.0)),
        ((145.0, 94.0), (150.0, 94.0)), ((145.0, 94.0), (150.000001, 94.0))]
    root = write_layer.load(board)
    assert len(top_nodes(root, "via")) == 1 and len(top_nodes(root, "zone")) == 1


@needs_kicad_python
@pytest.mark.parametrize("tool", PROPOSE_TOOLS)
def test_a_via_only_the_raw_diff_has_refuses_names_it_and_keeps_the_session(tool, tmp_path, monkeypatch):
    """The board's via is 0.6 mm, the session's 0.8 mm at the same place: ``route_delta`` drops it."""
    board = _hand_laid_board(tmp_path, via_size=0.6)
    session = _session(_gnd(_wire(140, 80, 145, 80), _HAND_VIA))
    _fake_freerouting(monkeypatch, session)
    before, pending = board.read_bytes(), set(routing_toolset._PENDING_ROUTES)
    extra = {"acknowledge_unmodeled_zone_risk": True} if tool == "propose_route_with_retry" else {}

    result = _tools()[tool](str(board), **extra)

    assert result["status"] == "incomplete", result
    failed = result["attempts"][0] if extra else result
    [item] = failed["copper_only_one_reader_has"]
    assert (item["only"], item["kind"], item["net"], item["size_mm"]) == ("raw diff", "via", "GND", 0.8), item
    assert "place and net" in item["why"]
    kept = Path(failed["session_file"])
    assert kept.read_text(encoding="utf-8") == session and str(kept) in failed["error" if extra else "reason"]
    shutil.rmtree(kept.parent)
    assert board.read_bytes() == before and set(routing_toolset._PENDING_ROUTES) == pending


def test_only_proven_copies_and_covered_dots_are_left_out():
    """A spec no raw item matches is named; a dot is covered by no narrower or foreign track."""
    wide = ("segment", (0.0, 0.0, 1.0, 0.0), 0.25, "F.Cu", "A")
    dots = [("segment", (1.0, 0.0, 1.0, 0.0), 0.5, "F.Cu", "A"), ("segment", (1.0, 0.0, 1.0, 0.0), 0.25, "F.Cu", "B"),
            ("segment", (1.0, 0.0, 1.0, 0.0), 0.25, "B.Cu", "A")]

    def spec(key):
        return {"start": list(key[1][:2]), "end": list(key[1][2:]), "width_mm": key[2], "layer": key[3], "net": key[4]}

    ghost = ("segment", (5.0, 5.0, 6.0, 5.0), 0.25, "F.Cu", "A")
    result = ses_copper.compare([*dots], [wide], [spec(k) for k in [*dots, ghost]], [], (0.0, 0.0))

    assert result["left_out"] == [] and result["expected_copper"] == []
    assert [(i["only"], i["start"]) for i in result["one_reader"]] == [("route_delta", [5.0, 5.0])]
