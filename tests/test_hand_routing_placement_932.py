"""Hand routing includes the placement: the guide moves parts and draws tracks in one loop (issue 932)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp import Client

from boardproof import placement_quality, placement_view, server, track_detours
from tests.test_pin_tracks_925 import FAN, _build, tools  # noqa: F401 - tools is a fixture

SKILLS = Path(__file__).resolve().parents[1] / ".claude" / "skills"


def _text(name: str) -> str:
    return " ".join((SKILLS / name).read_text(encoding="utf-8").split())


def test_the_hand_work_loop_names_the_placement_step_and_its_tool_in_order() -> None:
    main = _text("kicad-pcb/SKILL.md")
    assert "hand routing always includes it" in main[: main.index("## The order")]
    loop = main[main.index("**The hand work:**") : main.index("3a. ")]
    assert "Hand routing always includes the placement" in loop
    steps = ("`render_board_placement`", "moving, turning or swapping a part", "`propose_track_window_clear`",
             "`place_footprints` (`check_copper` on)", "`add_traces`", "`pcb_run_drc`", "open the picture")
    places = [loop.index(step) for step in steps]
    assert places == sorted(places)
    for word in ("`placement`", "`copper_hits`", "`lost_connections`", "`zone_refill`", "**A part stays**", "locked",
                 "connector or hole", "decoupling capacitor", "repeated block", "the user or a decision", "name it"):
        assert word in loop


def test_the_finishing_skill_points_to_the_one_rule() -> None:
    for name in ("kicad-route-finishing/SKILL.md", "kicad-route-finishing/stage-loop.md"):
        text = _text(name)
        assert "`kicad-pcb`, item 3" in text
        assert "removes the problem" not in text and "**A part stays**" not in text


def test_the_server_names_the_placement_before_the_first_track() -> None:
    how = server.HOW_TO_ROUTE
    assert how.index("render_board_placement") < how.index("place_footprints") < how.index("add_traces (board-local")
    assert "not fixed" in how
    assert "moving parts too" in server.INSTRUCTIONS and len(server.INSTRUCTIONS) < 2048


@pytest.mark.parametrize("crossing", [False, True])
def test_the_placement_picture_offers_a_move_only_where_lines_cross(tmp_path: Path, crossing: bool) -> None:
    from tests.test_pin_tracks_925 import ORIGIN, _footprint, _pad

    def part(ref: str, x: float, y: float, net: str) -> list:
        return _footprint(ref, (ORIGIN[0] + x, ORIGIN[1] + y), 0, _pad(1, (0, 0), (0.5, 0.5), net))

    ends = (30, 20) if crossing else (20, 30)
    pcb = _build(tmp_path / "b.kicad_pcb", part("R11", 20, 22, "X"), part("R12", 30, 28, "X") if crossing else part("R12", 20, 28, "X"),
                 part("R13", ends[0], 22, "Y"), part("R14", ends[1], 28, "Y"))
    result = placement_view.render_board_placement(str(pcb), str(tmp_path / "pic"), nets=["X", "Y"])
    assert (result["numbers"]["crossings"] > 0) is crossing, result["numbers"]
    assert (placement_quality.MOVE_A_PART in result["note"]) is crossing


@pytest.mark.parametrize("detour", [False, True])
def test_the_detour_finder_offers_a_move_only_with_a_detour(tmp_path: Path, tools: dict, detour: bool) -> None:  # noqa: F811
    pcb = _build(tmp_path / "b.kicad_pcb")
    spec = {**FAN[0], "via": [[19, 13.3], [10, 13.3], [10, 16]] if detour else [{"dy": 0.8}]}
    assert tools["add_traces"](str(pcb), [spec])["status"] == "complete"
    result = track_detours.find_track_detours(pcb, ["N1"])
    assert bool(result["detours"]) is detour, result
    assert result.get("option") == (placement_quality.MOVE_A_PART if detour else None)
