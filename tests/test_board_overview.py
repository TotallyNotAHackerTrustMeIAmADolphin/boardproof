"""report_board_tidiness with overview=true (src/boardproof/board_overview.py; GitHub issue 808) and the sentence of a
verify_board PASS. Boards as in tests/test_track_jogs.py (nets VCC 1, LED_ANODE 2, GND 3); every figure follows from the
coordinates given here."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.client import Client
from tests.test_board_tidiness import part
from tests.test_track_jogs import arc, board, via
from tests.test_track_width_changes import seg

from boardproof import board_overview, board_routing_view, board_tidiness, track_width_changes, verify_board
from boardproof.server import build_server

# VCC: a bend of 90 degrees with a width change, and a sideways step: a short piece between two runs of one direction. LED_ANODE: one width, a
# branch, nothing to show. GND: a width change across a via.
TABLE = (
    seg(140, 90, 145, 90, 0.25), seg(145, 90, 145, 95, 0.45),
    seg(140, 100, 145, 100), seg(145, 100, 145.5, 100.5), seg(145.5, 100.5, 150, 100.5),  # step
    seg(160, 80, 170, 80, net=2), seg(165, 80, 165, 85, net=2),
    via(145, 110, net=3), seg(140, 110, 145, 110, 0.25, net=3), seg(145, 110, 150, 110, 0.4, layer="B.Cu", net=3),
)


def look(pcb: Path, **kw) -> dict:
    return board_tidiness.report_board_tidiness(pcb, overview=True, **kw)


def test_the_table_has_bends_branches_vias_and_counts_a_net_with_one_width(tmp_path: Path) -> None:
    tee = seg(160, 120, 170, 120, 0.25), seg(165, 120, 165, 125, 0.2)  # VCC: a width change at a branch
    out = look(board(tmp_path, *TABLE, *tee))
    assert out["status"] == "listed" and out["incomplete_reasons"] == []
    assert out["rows"] == ["VCC\t0.2/0.25/0.45\t2\t1\t1", "GND\t0.25/0.4\t1\t0\t0"]
    assert out["total"] == {"nets": 3, "width_change_places": 3, "sideways_steps": 1, "bends_90_or_less": 1,
                            "short_corners_45": 0, "short_pieces_other": 0}
    assert out["nets_without_row"]["by_width_mm"] == {"0.25": 1}
    assert out["rows_count"] == 2 and out["rows_truncated"] is False
    text = " ".join(out["not_measured"])
    assert "Looks" in text and "find_track_jogs" in text and "Zones" in text


def test_a_45_degree_corner_is_no_step_and_is_counted_once_for_the_board(tmp_path: Path) -> None:
    corner = seg(140, 90, 145, 90, net=2), seg(145, 90, 145.5, 90.5, net=2), seg(145.5, 90.5, 145.5, 95, net=2)
    curve = seg(140, 100, 145, 100, net=3), seg(145, 100, 145.5, 100.134, net=3), seg(145.5, 100.134, 146, 100.423, net=3)
    out = look(board(tmp_path, *corner, *curve))
    assert out["rows"] == [] and out["total"]["sideways_steps"] == 0
    assert out["total"]["short_corners_45"] == 1 and out["total"]["short_pieces_other"] == 1


def test_steps_and_width_changes_come_before_sharp_bends(tmp_path: Path) -> None:
    one = seg(140, 80, 145, 80, net=1), seg(145, 80, 145, 85, net=1)  # one sharp bend
    two = seg(140, 90, 145, 90, net=2), seg(145, 90, 145, 95, net=2), seg(145, 95, 150, 95, net=2)  # two
    out = look(board(tmp_path, *one, *two))
    assert [row.split("\t")[0] for row in out["rows"]] == ["LED_ANODE", "VCC"]
    step = seg(140, 100, 145, 100, net=3), seg(145, 100, 145.5, 100.5, net=3), seg(145.5, 100.5, 150, 100.5, net=3)
    out = look(board(tmp_path / "b", *one, *two, *step))
    assert [row.split("\t")[0] for row in out["rows"]] == ["GND", "LED_ANODE", "VCC"]


def test_the_tiles_are_those_render_board_routing_draws(tmp_path: Path) -> None:
    pcb = board(tmp_path, *TABLE)
    at = look(pcb)["look_at"]
    drawn = board_routing_view.render_board_routing(str(pcb), str(tmp_path / "png"), tile_mm=at["tile_mm"], dpi=50)
    assert at["count"] == len(drawn["images"]) > 1
    assert at["list"] == [f"{i['tile']} " + ",".join(f"{v:.1f}" for v in i["region_mm"]) for i in drawn["images"]]


def test_a_large_board_gets_larger_tiles(tmp_path: Path) -> None:
    at = look(board(tmp_path, seg(0, 0, 900, 0), seg(0, 0, 0, 600)))["look_at"]
    assert at["count"] <= board_overview.TILES_PREFERRED and at["tile_mm"][0] > board_overview.TILE_MM[0]


def test_a_net_that_could_not_be_read_is_marked_and_the_answer_incomplete(tmp_path: Path) -> None:
    no_width = seg(140, 120, 145, 120, net=2).replace("(width 0.25) ", "")
    no_net = seg(140, 130, 145, 130).replace("(net 1)", "(net 99)")
    out = look(board(tmp_path, *TABLE, no_width, no_net))
    assert out["status"] == "incomplete"
    assert out["rows"][0] == "LED_ANODE\t0.25\t0\t0\t0\tnot fully measured: unread item"
    assert "not proven" in out["nets_without_row"]["meaning"]
    reasons = " ".join(out["incomplete_reasons"])
    assert "2 track(s) or via(s) could not be read" in reasons and "1 of them have no readable net" in reasons


def test_an_arc_is_named_as_an_unmeasured_angle_only(tmp_path: Path) -> None:
    out = look(board(tmp_path, *TABLE, arc((150, 90), (151, 91), (152, 92))))
    assert out["status"] == "incomplete"
    reasons = " ".join(out["incomplete_reasons"])
    assert "1 arc(s): the angle" in reasons and "is not found" not in reasons
    assert [row for row in out["rows"] if row.endswith("not fully measured: arc")] == [out["rows"][0]]


@pytest.mark.parametrize("fails", ["raises", "refuses", "all_joints"])
def test_widths_that_could_not_be_measured_give_no_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str) -> None:
    def finder(*_a, **_k) -> dict:
        if fails == "raises":
            raise RuntimeError("boom")
        if fails == "refuses":
            return {"status": "error", "reason": "boom"}
        return {"status": "none_found", "findings": [], "incomplete_reasons": [], "all_joints": {"status": "not_measured", "reason": "boom"}}

    monkeypatch.setattr(track_width_changes, "find_track_width_changes", finder)
    out = look(board(tmp_path, *TABLE))
    assert out["status"] == "error" and "boom" in out["reason"] and "rows" not in out


def test_the_answer_is_capped_and_says_how_many_rows_are_left_out(tmp_path: Path) -> None:
    nets = [f'(net {n} "/a_rather_long_net_name_of_bus_{n}")' for n in range(10, 410)]
    pcb = board(tmp_path, *nets, *[seg(140, n / 2, 145, n / 2, net=n) for n in range(10, 410)],
                *[seg(145, n / 2, 145, n / 2 + 0.2, net=n) for n in range(10, 410)])  # a sharp bend each
    short, full = look(pcb), look(pcb, detail=True)
    assert len(json.dumps(short, indent=2)) <= board_overview.SIZE_CAP_BYTES
    assert short["rows_truncated"] is True and short["rows_count"] == 400 > len(short["rows"]) > 100
    assert len(full["rows"]) == 400 and full["rows_truncated"] is False


@pytest.mark.parametrize("kw", [{"checks": ["jogs"]}, {"checks": []}, {"net_counts": True}, {"grid_mm": 1.0},
                                {"pair_group_max": 9}, {"overview": 1}])
def test_the_overview_takes_no_parameter_of_the_checks(tmp_path: Path, kw: dict) -> None:
    out = board_tidiness.report_board_tidiness(board(tmp_path), **{"overview": True, **kw})
    assert out["status"] == "error"


def test_a_part_without_a_box_gives_no_tiles_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = board_routing_view.read_board

    def no_box(root):
        out = read(root)
        out.box = None
        return out

    monkeypatch.setattr(board_routing_view, "read_board", no_box)
    out = look(board(tmp_path, *TABLE, part("R1", 150, 130)))
    assert out["status"] == "incomplete" and "list" not in out["look_at"] and "no tiles" in out["incomplete_reasons"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "INCOMPLETE"])
async def test_only_a_pass_of_the_tool_says_that_looks_are_not_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    graded = {**verify_board._incomplete_result("not_applicable", "x", []), "verdict": verdict}
    monkeypatch.setattr(verify_board, "verify_board", lambda *_a, **_k: dict(graded))
    pcb = board(tmp_path)
    async with Client(build_server(), mode="auto") as client:
        answer = await client.call_tool("verify_board", {"pcb_path": str(pcb), "parity": "not_applicable", "parity_reason": "x", "tidiness": False})
    result = answer.structured_content or json.loads(answer.content[0].text)
    assert result["verdict"] == verdict
    assert result.get("looks") == (verify_board.LOOKS_NOT_JUDGED if verdict == "PASS" else None)
    assert "report_board_tidiness(overview=true)" in verify_board.LOOKS_NOT_JUDGED


def test_a_pad_with_an_unproven_outline_makes_the_answer_incomplete(tmp_path: Path) -> None:
    pad = part("U1", 150, 80, pads=((0, 0),)).replace("smd rect", "smd trapezoid").replace('(layers "F.Cu") ', '(layers "F.Cu") (net 1 "VCC") ', 1)
    out = look(board(tmp_path, pad, seg(140, 80, 150, 80)))
    assert out["status"] == "incomplete" and "outline is not proven" in " ".join(out["incomplete_reasons"])
    assert out["rows"] == ["VCC\t0.25\t0\t0\t0\tnot fully measured: unproven pad"]


def test_a_board_that_changes_while_it_is_read_gives_no_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *TABLE)
    real = track_width_changes.find_track_width_changes

    def finder(src, **kw):
        out = real(src, **kw)
        Path(src).write_bytes(Path(src).read_bytes() + b"\n")  # someone else saved meanwhile
        return out

    monkeypatch.setattr(track_width_changes, "find_track_width_changes", finder)
    out = look(pcb)
    assert out["status"] == "error" and "changed" in out["reason"] and "rows" not in out


def test_an_item_missing_in_the_tiles_makes_the_answer_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = board_routing_view.read_board

    def one_unread(root):
        out = read(root)
        out.not_read.append({"item": "gr_poly", "reason": "boom"})
        return out

    monkeypatch.setattr(board_routing_view, "read_board", one_unread)
    out = look(board(tmp_path, *TABLE))
    assert out["status"] == "incomplete" and "missing in the tiles" in " ".join(out["incomplete_reasons"])


def test_long_net_names_keep_their_end() -> None:
    one, two = (board_overview._short_name("/sheet/" + "x" * 90 + end) for end in ("/DATA0", "/DATA1"))
    assert one != two and len(one) == board_overview.NAME_MAX and one.endswith("/DATA0")


def test_a_one_width_net_with_an_arc_has_a_marked_row_below_the_nets_with_places(tmp_path: Path) -> None:
    out = look(board(tmp_path, *TABLE, arc((160, 90), (161, 91), (162, 92), net=2)))
    assert out["rows"][-1] == "LED_ANODE\t0.25\t0\t0\t0\tnot fully measured: arc"
    assert "LED_ANODE" not in out["rows"][0] and "not proven" not in out["nets_without_row"]["meaning"]


def test_tracks_without_a_uuid_do_not_mark_each_others_nets(tmp_path: Path) -> None:
    good = [seg(140, 80 + 10 * net, 145, 80 + 10 * net, net=net) for net in (1, 2, 3)]
    bad = seg(140, 130, 145, 130).replace("(net 1)", "(net 99)")
    out = look(board(tmp_path, *[item.replace("(uuid ", "(tstamp ") for item in (*good, bad)]))
    assert out["rows"] == [] and "1 of them have no readable net" in " ".join(out["incomplete_reasons"])


def test_two_rows_of_long_names_that_differ_at_the_end_read_differently(tmp_path: Path) -> None:
    nets = [f'(net {n} "/sheet/{"x" * 90}/DATA{n}")' for n in (10, 11)]
    bends = [s for n in (10, 11) for s in (seg(140, n * 8, 145, n * 8, net=n), seg(145, n * 8, 145, n * 8 + 4, net=n))]
    labels = [row.split("\t")[0] for row in look(board(tmp_path, *nets, *bends))["rows"]]
    assert len(set(labels)) == 2 and labels[0].endswith("/DATA10")
