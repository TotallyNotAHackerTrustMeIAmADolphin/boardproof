"""Hand routing includes the placement: the guide moves parts and draws tracks in one loop (issue 932)."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_quality, placement_view, server, track_detours
from boardproof.toolsets import routing
from tests import test_route_drc_refill_917 as drc
from tests.test_pin_tracks_925 import FAN, ORIGIN, _build, _footprint, _pad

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
    for word in ("`placement`", "read `copper_shorts` and `copper_summary`; `detail=true` adds `copper_hits`", "`lost_connections`", "`zone_refill`", "**A part stays**"):
        assert word in loop
    stays = loop[loop.index("**A part stays**") :]
    for word in ("when it is locked", "connector or hole", "decoupling capacitor", "repeated block", "the user or a decision", "name it"):
        assert word in stays

    assert "needs no question" in loop
    assert "(sense and Kelvin lines first, converter loops," in main


def test_the_placing_goal_holds_the_preferences_and_the_wiki_points_to_it() -> None:
    goal = _text("kicad-pcb/placement.md")
    goal = goal[goal.index("**The goal, before any tool.**") : goal.index("Part of the `kicad-pcb` skill")]
    for words in ("identical cells in a row or grid", "in one orientation", "blocks on shared edges",
                  "decoupling capacitor at its pin beats the grid", "power path is a straight line", "pins face their partner"):
        assert words in goal
    wiki = (SKILLS.parents[1] / "docs" / "wiki" / "placement.md").read_text(encoding="utf-8")
    assert "kicad-pcb/placement.md" in wiki and "kicad-pcb/SKILL.md), item 3" in wiki
    assert "without asking" not in wiki and "identical cells" not in wiki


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
    def part(ref: str, x: float, y: float, net: str) -> list:
        return _footprint(ref, (ORIGIN[0] + x, ORIGIN[1] + y), 0, _pad(1, (0, 0), (0.5, 0.5), net))

    ends = (30, 20) if crossing else (20, 30)
    pcb = _build(tmp_path / "b.kicad_pcb", part("R11", 20, 22, "X"), part("R12", 30, 28, "X") if crossing else part("R12", 20, 28, "X"),
                 part("R13", ends[0], 22, "Y"), part("R14", ends[1], 28, "Y"))
    result = placement_view.render_board_placement(str(pcb), str(tmp_path / "pic"), nets=["X", "Y"])
    assert (result["numbers"]["crossings"] > 0) is crossing, result["numbers"]
    assert (placement_quality.MOVE_A_PART in result["note"]) is crossing


@pytest.mark.parametrize("detour", [False, True])
def test_the_detour_finder_offers_a_move_only_with_a_detour(tmp_path: Path, detour: bool) -> None:
    mcp = MCPServer("test")
    routing.build(mcp)
    add_traces = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "add_traces")  # type: ignore[attr-defined]
    pcb = _build(tmp_path / "b.kicad_pcb")
    spec = {**FAN[0], "via": [[19, 13.3], [10, 13.3], [10, 16]] if detour else [{"dy": 0.8}]}
    assert add_traces(str(pcb), [spec])["status"] == "complete"
    result = track_detours.find_track_detours(pcb, ["N1"])
    assert bool(result["detours"]) is detour, result
    assert result.get("option") == (placement_quality.MOVE_A_PART if detour else None)


def test_the_route_proposals_and_the_confirm_offer_the_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("krt", "fr", "single"):
        (tmp_path / name).mkdir()
    krt_pcb, fr_pcb, single = (drc._board(tmp_path / name) for name in ("krt", "fr", "single"))
    drc._stub_router(monkeypatch, drc.ACROSS)
    krt_proposal = drc._propose(krt_pcb)
    drc._stub_freerouting(monkeypatch, fr_pcb)
    retry = drc._propose_freerouting(fr_pcb, max_attempts=1)
    drc._stub_freerouting(monkeypatch, single)
    one = drc._tools()["propose_route_with_freerouting"](str(single))
    for proposal in (krt_proposal, retry, one):
        assert routing.HAND_WORK_NOTE in proposal["warning"], proposal
    done = drc._tools()["confirm_route"](str(krt_pcb), krt_proposal["revision_token"])
    assert done["status"] == "confirmed" and done["hand_work"] == routing.HAND_WORK_NOTE, done
    assert placement_quality.MOVE_A_PART in routing.HAND_WORK_NOTE
