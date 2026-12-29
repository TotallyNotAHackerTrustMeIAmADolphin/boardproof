"""compare_copper_width (src/boardproof/copper_width_compare.py; GitHub issue 636).

Boards are built through the write layer with the helpers of tests/test_copper_width.py; every expected width follows from
the drawn geometry. The refill is a stub except in the tests that say KiCad's own fill.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import parse_string

from boardproof import copper_width_compare as cmp
from boardproof import verify_board as gate
from tests.test_copper_width import ENDS, GND, VCC, board, seg, smd, stub_refill, tht, via
from tests.test_zone_fill_pieces import rect, zone

TRACK = seg((100, 80), (120, 80), 2.0)


def compare(tmp_path: Path, before: list[str], after: list[str], **kw) -> dict:
    boards = board(tmp_path / "before", *before), board(tmp_path / "after", *after)
    return cmp.compare_copper_width(*boards, kw.pop("nets", ["VCC"]), **kw)


def only(report: dict) -> dict:
    [path] = report["paths"]
    return path


def test_a_narrower_path_is_listed_with_its_place_and_what_stands_there(tmp_path: Path) -> None:
    necked = [seg((100, 80), (108, 80), 2.0), seg((108, 80), (112, 80), 0.5), seg((112, 80), (120, 80), 2.0)]
    far = via(110, 90, net=GND)
    report = compare(tmp_path, [*ENDS, TRACK, far, tht("TP1", 125, 90, net=(GND, "GND")), seg((105, 78), (115, 78), 0.2, net=GND)],
                     [*ENDS, *necked, far, tht("TP1", 110, 81.5, net=(GND, "GND")), seg((105, 78), (115, 78), 0.2, net=GND)])
    path = only(report)
    assert report["status"] == "measured" and path["change"] == "narrower" and path["place_of"] == "after"
    assert path["before_mm"] == pytest.approx(2.0, abs=0.01) and path["after_mm"] == pytest.approx(0.5, abs=0.01)
    assert path["difference_mm"] == pytest.approx(path["after_mm"] - path["before_mm"], abs=1e-9)
    assert 108 < path["place"]["x_mm"] < 112 and path["place"]["layer"] == "F.Cu" and "track" in path["place"]["on"]
    moved, stayed = path["near"]  # the via at y = 90 is out of reach, the net's own copper is not a neighbour
    assert (moved["item"], moved["kind"], moved["net"], moved["same_before"]) == ("pad TP1.1", "pad", "GND", False)
    assert (stayed["kind"], stayed["net"], stayed["same_before"]) == ("track", "GND", True)
    assert stayed["distance_mm"] == pytest.approx(1.9, abs=0.01)


def test_a_change_within_the_tolerance_is_only_a_count_and_detail_lists_it(tmp_path: Path) -> None:
    pair = [*ENDS, seg((100, 80), (120, 80), 1.0)], [*ENDS, seg((100, 80), (120, 80), 0.96)]
    short = compare(tmp_path / "a", *pair)
    assert short["status"] == "measured" and short["counts_by_kind"] == {"within_tolerance": 1}
    assert short["paths"] == [] and short["paths_count"] == 1 and short["paths_truncated"] is False
    assert only(compare(tmp_path / "b", *pair, detail=True))["difference_mm"] == pytest.approx(-0.04, abs=0.006)
    assert only(compare(tmp_path / "c", *pair, tolerance_mm=0.02))["change"] == "narrower"


def test_lost_joined_wider_and_never_joined_paths_have_their_own_words(tmp_path: Path) -> None:
    before = [*ENDS, TRACK, smd("J3", 100, 90), smd("J4", 120, 90)]
    cut = [*ENDS, seg((100, 80), (109, 80), 2.0), seg((111, 80), (120, 80), 2.0), smd("J3", 100, 90), smd("J4", 120, 90)]
    lost = compare(tmp_path / "a", before, cut, pads=["J1.1", "J2.1"])
    path = only(lost)
    assert (path["change"], path["after_mm"], path["place_of"]) == ("lost", None, "before") and lost["status"] == "measured"
    assert path["place"]["x_mm"] is not None
    assert only(compare(tmp_path / "b", cut, before, pads=["J1.1", "J2.1"]))["change"] == "joined"
    none = compare(tmp_path / "c", before, cut, pads=["J3.1", "J4.1"])
    assert none["counts_by_kind"] == {"no_path": 1} and none["paths"] == []
    wide = [*ENDS, seg((100, 80), (120, 80), 3.0)]
    assert only(compare(tmp_path / "d", [*ENDS, TRACK], wide))["change"] == "wider"


ARC = '(arc (start 100 80) (mid 110 81) (end 120 80) (width 2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-0000000636a1"))'


@pytest.mark.parametrize("side", ["before", "after"])
def test_a_path_that_one_board_does_not_settle_is_unknown_on_that_side(tmp_path: Path, side: str) -> None:
    pair = {"before": [*ENDS, TRACK], "after": [*ENDS, TRACK]}
    pair[side] = [*pair[side], ARC]
    report = compare(tmp_path, pair["before"], pair["after"])
    path = only(report)
    assert report["status"] == "incomplete" and report["counts_by_kind"] == {"unknown": 1}
    assert path["change"] == "unknown" and path["not_measured_on"] == [side] and path["difference_mm"] is None
    assert path[f"{side}_mm"] is None and path["before_mm" if side == "after" else "after_mm"] is not None
    [reason] = report["incomplete_reasons"]
    assert reason.startswith(f"{side}: VCC: an arc track")


def test_a_pad_that_only_one_board_has_makes_its_paths_unknown(tmp_path: Path) -> None:
    report = compare(tmp_path, [*ENDS, TRACK, smd("J3", 110, 80)], [*ENDS, TRACK])
    assert report["status"] == "incomplete" and report["counts_by_kind"] == {"unknown": 2, "within_tolerance": 1}
    assert report["incomplete_reasons"] == ["after: VCC: pad J3.1 was not found on this net"]
    assert all("J3.1" in p["pads"] for p in report["paths"])


def test_a_neck_at_an_end_pad_that_can_hide_a_loss_farther_along_is_counted(tmp_path: Path) -> None:
    def spoke(lane: float) -> list[str]:
        return [*ENDS, seg((100, 80), (103, 80), 0.4), seg((103, 80), (120, 80), lane)]

    report = compare(tmp_path / "a", spoke(3.0), spoke(2.6))
    assert report["counts_by_kind"] == {"within_tolerance": 1} and report["narrowest_at_end_pad_count"] == 1
    middle = [*ENDS, seg((100, 80), (109, 80), 2.0), seg((109, 80), (111, 80), 0.4), seg((111, 80), (120, 80), 2.0)]
    assert compare(tmp_path / "b", middle, middle)["narrowest_at_end_pad_count"] == 0


def test_a_new_zone_that_takes_copper_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)

    def lane(low: float) -> str:
        return zone(("F.Cu", rect(92, 75, 128, low)), net=(VCC, "VCC"), outline=(92, 75, 128, 85))

    taken = zone(("F.Cu", rect(92, 84.2, 128, 88)), outline=(92, 84, 128, 88))
    boards = board(tmp_path / "before", *ENDS, lane(85)), board(tmp_path / "after", *ENDS, lane(84), taken)
    raw = [pcb.read_bytes() for pcb in boards]
    path = only(cmp.compare_copper_width(*boards, ["VCC"]))
    assert path["change"] == "narrower" and path["difference_mm"] == pytest.approx(-1.0, abs=0.03)
    first = path["near"][0]
    assert (first["item"], first["kind"], first["net"], first["same_before"]) == ("zone GND", "zone", "GND", False)
    assert [pcb.read_bytes() for pcb in boards] == raw


def test_a_stale_fill_on_one_board_is_unknown_not_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fill(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        if z.find("filled_polygon") is None:
            z.append(parse_string(f'(filled_polygon (layer "F.Cu") {rect(92, 75, 128, 85)})'))

    stub_refill(monkeypatch, fill)
    full = zone(("F.Cu", rect(92, 75, 128, 85)), net=(VCC, "VCC"), outline=(92, 75, 128, 85))
    empty = zone(net=(VCC, "VCC"), outline=(92, 75, 128, 85))
    report = compare(tmp_path, [*ENDS, full], [*ENDS, TRACK, empty])
    assert report["status"] == "incomplete" and only(report)["not_measured_on"] == ["after"]


def kicad_filled(where: Path, *more: str, y: float = 80) -> Path:
    """A 10 mm lane between two pads with a solid connection (a thermal spoke would be the neck), filled by kicad-cli."""
    ends = [smd(ref, x, y).replace("(size 1.0 1.0)", "(size 1.0 1.0) (zone_connect 2)") for ref, x in (("J1", 100), ("J2", 120))]
    pcb = board(where, *ends, zone(net=(VCC, "VCC"), outline=(92, 75, 128, 85)), *more)
    gate.kicad_refill_in_place(pcb)
    return pcb


def test_the_test_point_moved_into_a_lane_is_found_in_kicads_own_fill(tmp_path: Path) -> None:
    away, there = (tht("TP1", 110, y, net=(GND, "GND")) for y in (95, 84.5))
    path = only(cmp.compare_copper_width(kicad_filled(tmp_path / "a", away), kicad_filled(tmp_path / "b", there), ["VCC"]))
    assert path["change"] == "narrower" and path["difference_mm"] < -0.5
    assert path["near"][0]["item"] == "pad TP1.1" and path["near"][0]["same_before"] is False
    assert abs(path["place"]["x_mm"] - 110) < 3


def test_a_new_zone_along_the_whole_lane_is_named_in_kicads_own_fill(tmp_path: Path) -> None:
    taken = re.sub(r'"0{8}-', '"ffffffff-', zone(outline=(92, 84, 128, 90)))  # of two equal zones KiCad gave the copper to the higher uuid
    path = only(cmp.compare_copper_width(kicad_filled(tmp_path / "a"), kicad_filled(tmp_path / "b", taken), ["VCC"]))
    assert path["change"] == "narrower" and path["place"]["x_mm"] is not None and path["place"]["on"]
    assert ("zone GND", False) in [(i["item"], i["same_before"]) for i in path["near"]]


def test_a_neck_at_the_rim_of_an_off_centre_pad_is_counted_as_at_the_end_pad(tmp_path: Path) -> None:
    away, there = (tht("TP1", 110, y, net=(GND, "GND")) for y in (95, 83))
    report = cmp.compare_copper_width(kicad_filled(tmp_path / "a", away, y=77), kicad_filled(tmp_path / "b", there, y=77), ["VCC"])
    assert report["counts_by_kind"] == {"within_tolerance": 1} and report["narrowest_at_end_pad_count"] == 1


def test_the_neck_is_placed_at_the_end_that_is_narrow_not_at_the_roomy_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)
    lane = zone(("F.Cu", rect(92, 75, 128, 85)), net=(VCC, "VCC"), outline=(92, 75, 128, 85))
    pcb = board(tmp_path, smd("J1", 100, 80), smd("J2", 120, 77), lane)
    spot = only(cmp.cw.report_copper_width(pcb, ["VCC"]))["bottleneck"]  # J2's rim is 2.5 mm from the edge, J1 has 5 mm
    assert abs(spot["x_mm"] - 120) <= 0.5 and spot["y_mm"] == pytest.approx(77.5, abs=0.02) and "pad J2.1" in spot["on"]


def test_the_end_pad_check_takes_both_boards_the_layer_and_an_unlocated_place() -> None:
    from shapely.geometry import box

    net = SimpleNamespace(terminals={"A.1": [{"shapes": {"F.Cu": box(0, 0, 1, 1)}}], "B.1": [{"shapes": {"B.Cu": box(9, 0, 10, 1)}}]})

    def at(x: float | None, layer: str = "F.Cu") -> bool | None:
        return cmp._at_end_pad(net, {"pads": ["A.1", "B.1"], "bottleneck": {"x_mm": x, "y_mm": 0.5, "layer": layer}})

    assert at(1.9) is True and at(2.1) is False and at(8.5) is False and at(8.5, "B.Cu") is True
    assert at(None) is None  # not located is not "elsewhere"


def test_a_place_that_is_not_located_is_counted_and_has_no_neighbours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from shapely.geometry import box

    monkeypatch.setattr(cmp.cw._Net, "anchor", lambda self, key, layer, width: (box(0, 0, 1, 1), str(key[1])))
    assert compare(tmp_path / "a", [*ENDS, TRACK], [*ENDS, TRACK])["narrowest_at_end_pad_count"] == 1
    path = only(compare(tmp_path / "b", [*ENDS, TRACK], [*ENDS, seg((100, 80), (120, 80), 1.0)]))
    assert path["change"] == "narrower" and path["place"]["x_mm"] is None
    assert path["near"] == [] and path["near_count"] is None


@pytest.mark.parametrize("turned", [False, True])
def test_a_neck_at_an_end_pad_on_one_board_is_enough(tmp_path: Path, turned: bool) -> None:
    at_pad = [*ENDS, seg((100, 80), (103, 80), 0.4), seg((103, 80), (120, 80), 2.0)]
    middle = [*ENDS, seg((100, 80), (109, 80), 2.0), seg((109, 80), (111, 80), 0.4), seg((111, 80), (120, 80), 2.0)]
    pair = (middle, at_pad) if turned else (at_pad, middle)
    assert compare(tmp_path, *pair)["narrowest_at_end_pad_count"] == 1


def test_an_item_that_moved_within_reach_is_not_the_same_as_before_and_comes_first(tmp_path: Path) -> None:
    def pair(y: float, width: float) -> list[str]:
        hole = tht("H1", 110, 82, size=0.6, drill=0.6, net=(0, "")).replace("thru_hole", "np_thru_hole")
        ring = tht("TP2", 110, 78.6, size=0.2, drill=0.8, net=(GND, "GND"))  # its hole is wider than its copper
        return [*ENDS, seg((100, 80), (109, 80), 2.0), seg((109, 80), (111, 80), width), seg((111, 80), (120, 80), 2.0),
                tht("TP1", 110, y, size=0.6, drill=0.3, net=(GND, "GND")), hole, ring]

    near = only(compare(tmp_path, pair(82.4, 1.0), pair(82.2, 0.5)))["near"]
    assert [(i["item"], i["same_before"]) for i in near] == [("pad TP1.1", False), ("pad TP2.1", True), ("pad H1.1", True)]
    assert near[0]["distance_mm"] == pytest.approx(1.9, abs=0.06)  # to its copper, not its smaller hole
    assert near[1]["distance_mm"] == pytest.approx(1.0, abs=0.06) and near[2]["distance_mm"] == pytest.approx(1.7, abs=0.06)


def test_a_rule_area_that_allows_copper_is_no_neighbour_and_an_odd_edge_is_named(tmp_path: Path) -> None:
    area = ('(zone (net 0) (net_name "") (layers "F.Cu") (uuid "00000000-0000-4000-8000-0000000636c1") (name "OPEN") (hatch edge 0.5) '
            "(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks allowed) (vias not_allowed) (pads allowed) "
            f"(copperpour allowed) (footprints allowed)) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon {rect(105, 81, 115, 82)}))")
    text = '(gr_text "X" (at 95 95) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000636c2") (effects (font (size 1 1))))'
    seen = cmp._Surroundings(cmp.cw.write_layer.load(board(tmp_path, *ENDS, area, text)))
    assert seen.at("VCC", "F.Cu", (110, 80), 3.0) == []
    assert len(seen.unread) == 1 and seen.unread[0].startswith("board edge: ")


def test_a_pad_that_only_the_after_board_has_makes_its_paths_unknown(tmp_path: Path) -> None:
    report = compare(tmp_path, [*ENDS, TRACK], [*ENDS, TRACK, smd("J3", 110, 80)])
    assert report["counts_by_kind"] == {"unknown": 2, "within_tolerance": 1}
    assert report["incomplete_reasons"] == ["before: VCC: pad J3.1 was not found on this net"]


def test_more_than_fifty_changed_paths_are_cut_with_a_mark_and_over_a_hundred_refused(tmp_path: Path) -> None:
    def row(count: int, width: float) -> list[str]:
        return [*(smd(f"J{n}", 95 + 2 * n, 80) for n in range(1, count + 1)), seg((97, 80), (95 + 2 * count, 80), width)]

    report = compare(tmp_path / "a", row(11, 2.0), row(11, 1.0), resolution_mm=0.05)
    assert (report["paths_count"], len(report["paths"]), report["paths_truncated"]) == (55, 50, True)
    over = compare(tmp_path / "b", row(15, 2.0), row(15, 1.0))
    assert over["status"] == "error" and "105 pad pairs" in over["reason"]


def test_a_net_without_a_named_pad_and_an_unsettled_pair_are_said(tmp_path: Path) -> None:
    ground = [smd("G1", 100, 90, net=(GND, "GND")), smd("G2", 120, 90, net=(GND, "GND"))]
    thin = [*ENDS, *ground, seg((100, 80), (120, 80), 0.03)]
    report = compare(tmp_path, [*ENDS, *ground, TRACK], thin, nets=["VCC", "GND"], pads=["J1.1", "J2.1"], resolution_mm=0.05)
    assert report["nets_without_named_pads"] == ["GND"] and only(report)["change"] == "unknown"
    [reason] = report["incomplete_reasons"]
    assert reason.startswith("after: VCC: J1.1 to J2.1: ") and "narrower than resolution_mm" in reason


def test_a_resolution_coarser_than_the_tolerance_is_refused(tmp_path: Path) -> None:
    pair = [*ENDS, seg((100, 80), (120, 80), 0.99)], [*ENDS, seg((100, 80), (120, 80), 0.51)]
    report = compare(tmp_path / "a", *pair, resolution_mm=0.5)
    assert report["status"] == "error" and "at least resolution_mm" in report["reason"]
    assert only(compare(tmp_path / "b", *pair))["change"] == "narrower"


def test_near_names_own_holes_rule_areas_the_edge_and_unfilled_zones(tmp_path: Path) -> None:
    area = ('(zone (net 0) (net_name "") (layers "F.Cu") (uuid "00000000-0000-4000-8000-0000000636b1") (name "KEEP") (hatch edge 0.5) '
            "(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks allowed) (vias allowed) (pads allowed) "
            f"(copperpour not_allowed) (footprints allowed)) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon {rect(105, 73, 115, 74)}))")
    ends = smd("J1", 100, 71.5), smd("J2", 120, 71.5)
    before = [*ends, seg((100, 71.5), (120, 71.5), 2.0)]
    after = [*ends, seg((100, 71.5), (120, 71.5), 0.6), via(110, 71.5), area, zone(outline=(96, 72.5, 124, 72.9))]
    near = {i["item"]: i for i in only(compare(tmp_path, before, after))["near"]}
    assert set(near) == {"via at (110, 71.5)", "rule area KEEP", "zone GND (no stored fill, its outline)", "board edge"}
    assert near["via at (110, 71.5)"]["net"] == "VCC" and near["via at (110, 71.5)"]["distance_mm"] < 0.15  # its drill
    assert near["rule area KEEP"]["net"] is None and near["board edge"]["same_before"] is True


def test_an_item_that_cannot_be_read_is_named_and_the_nearest_five_are_shown(tmp_path: Path) -> None:
    ground = [via(107 + i / 2, 81.5, net=GND) for i in range(13)]
    odd = zone(("F.Cu", "(pts (arc (start 1 1) (mid 2 2) (end 3 1)))"), outline=(1, 1, 3, 3))
    pair = [*ENDS, TRACK], [*ENDS, seg((100, 80), (107, 80), 2.0), seg((107, 80), (113, 80), 0.5), seg((113, 80), (120, 80), 2.0), *ground, odd]
    report = compare(tmp_path / "a", *pair)
    assert report["near_not_read_count"] == 1 and report["near_not_read"][0].startswith("after: zone: ")
    path = only(report)
    gaps = [i["distance_mm"] for i in path["near"]]
    full = only(compare(tmp_path / "b", *pair, detail=True))
    assert len(gaps) == 5 and gaps == sorted(gaps) and len(full["near"]) == path["near_count"] > 5


def test_what_cannot_be_compared_is_refused(tmp_path: Path) -> None:
    one = board(tmp_path, *ENDS, TRACK)
    two = tmp_path / "copy.kicad_pcb"
    shutil.copy(one, two)

    def reason(*args, **kw) -> str:
        report = cmp.compare_copper_width(*args, **kw)
        assert report["status"] == "error"
        return report["reason"]

    assert "same file" in reason(one, one, ["VCC"])
    assert reason(one, tmp_path / "none.kicad_pcb", ["VCC"]).startswith("after: file not found")
    for bad in (0, -0.1, float("nan"), float("inf"), True, "1"):
        assert "tolerance_mm" in reason(one, two, ["VCC"], tolerance_mm=bad)
    assert "nets must" in reason(one, two, [])
    assert "J9.1" in reason(one, two, ["VCC"], pads=["J1.1", "J9.1"])
    typo = cmp.compare_copper_width(one, two, ["VCCC"])
    assert typo["status"] == "incomplete" and typo["incomplete_reasons"][0].startswith("before and after: VCCC")


# --- time limit (issue 727, following issue 704) -------------------------------------------------------------------


def _limited_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    limit: float = 1.5,
    lines: list[str] | None = None,
) -> tuple[dict, float]:
    import sys
    import time

    script = tmp_path / "worker.py"
    prefix = "".join(line + "\n" for line in (lines or []))
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "folder = pathlib.Path(sys.argv[1])\n"
        f"out = open(folder / 'parts.jsonl', 'w', encoding='utf-8')\n"
        f"out.write({prefix!r})\n"
        "out.flush()\n"
        f"{body}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cmp, "_worker_command", lambda: [sys.executable, str(script)])
    folder = tmp_path / "work"
    folder.mkdir(exist_ok=True)
    request = {
        "before_pcb_path": "b.kicad_pcb",
        "after_pcb_path": "a.kicad_pcb",
        "nets": ["VCC"],
        "pads": None,
        "tolerance_mm": 0.05,
        "resolution_mm": 0.005,
        "detail": False,
    }
    began = time.monotonic()
    return cmp._limited(request, folder, limit, began), time.monotonic() - began


def test_at_the_limit_the_finished_path_is_returned_and_the_other_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import os
    import time

    done_row = {"net": "VCC", "pads": ["J1.1", "J2.1"], "change": "narrower", "before_mm": 2.0, "after_mm": 1.0, "difference_mm": -1.0}
    meta = json.dumps({"meta": {"jobs": [["VCC", "J1.1", "J2.1"], ["VCC", "J1.1", "J3.1"]], "unnamed": [], "reasons": {}}})
    first = json.dumps({"path": 0, "row": done_row, "pair_reasons": []})
    pid = tmp_path / "pid"
    body = (
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid)!r}, 'w').write(str(child.pid))\n"
        "out.write('{\"path\": 1, \"row\": {\"net\": \"VCC\",')\n"
        "out.flush()\n"
        "time.sleep(60)"
    )
    report, took = _limited_worker(tmp_path, monkeypatch, body, lines=[meta, first])
    assert took < 4.5 and report["status"] == "incomplete"  # the limit is 1.5 s
    assert report["counts_by_kind"] == {"narrower": 1, "not_calculated": 1}
    by_pads = {tuple(r["pads"]): r for r in report["paths"]}
    assert by_pads[("J1.1", "J2.1")] == done_row
    assert by_pads[("J1.1", "J3.1")] == {
        "net": "VCC", "pads": ["J1.1", "J3.1"], "change": "not_calculated",
        "before_mm": None, "after_mm": None, "difference_mm": None,
    }
    [reason] = report["incomplete_reasons"]
    assert reason.startswith("VCC: J1.1 to J3.1: not calculated: the time limit of 1.5 s")
    if os.name != "nt":
        for _ in range(50):
            stat = Path(f"/proc/{pid.read_text()}/stat")
            if not stat.exists() or stat.read_text().split()[2] == "Z":
                break
            time.sleep(0.1)
        else:
            pytest.fail("the grandchild still runs")


def test_at_the_limit_before_meta_is_incomplete_not_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report, took = _limited_worker(tmp_path, monkeypatch, "time.sleep(60)", limit=1.0, lines=[])
    assert took < 10 and report["status"] == "incomplete"
    assert report["paths"] == []
    assert any("not calculated: the time limit of 1 s" in r for r in report["incomplete_reasons"])


def test_a_worker_that_dies_is_not_a_complete_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    done_row = {"net": "VCC", "pads": ["J1.1", "J2.1"], "change": "narrower", "before_mm": 2.0, "after_mm": 1.0, "difference_mm": -1.0}
    meta = json.dumps({"meta": {"jobs": [["VCC", "J1.1", "J2.1"], ["VCC", "J1.1", "J3.1"]], "unnamed": [], "reasons": {}}})
    first = json.dumps({"path": 0, "row": done_row, "pair_reasons": []})
    report, _took = _limited_worker(tmp_path, monkeypatch, "sys.exit('out of memory')", limit=30, lines=[meta, first])
    assert report["status"] == "incomplete"
    assert report["counts_by_kind"] == {"narrower": 1, "not_calculated": 1}
    assert "ended early (exit code 1: out of memory)" in report["incomplete_reasons"][0]


def test_the_real_worker_gives_the_same_report_and_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    before = board(tmp_path / "b", *ENDS, seg((100, 80), (120, 80), 2.0))
    after = board(tmp_path / "a", *ENDS, seg((100, 80), (120, 80), 1.0))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(cmp.tempfile, "tempdir", str(scratch))
    here = cmp.compare_copper_width(before, after, ["VCC"], time_limit_s=None)
    there = cmp.compare_copper_width(before, after, ["VCC"], time_limit_s=100)
    assert (here["parameters"].pop("time_limit_s"), there["parameters"].pop("time_limit_s")) == (None, 100)
    assert there["status"] == "measured"
    assert json.dumps(there, sort_keys=True) == json.dumps(here, sort_keys=True)
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("bad", [4, True, False, float("inf"), float("nan"), 3601, "10"])
def test_a_bad_time_limit_is_refused(tmp_path: Path, bad: object) -> None:
    one = board(tmp_path / "b", *ENDS, TRACK)
    two = board(tmp_path / "a", *ENDS, TRACK)
    report = cmp.compare_copper_width(one, two, ["VCC"], time_limit_s=bad)  # type: ignore[arg-type]
    assert report["status"] == "error" and "time_limit_s" in report["reason"]


def test_a_worker_that_dies_after_the_last_path_is_still_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    done_row = {"net": "VCC", "pads": ["J1.1", "J2.1"], "change": "within_tolerance", "before_mm": 2.0, "after_mm": 2.0, "difference_mm": 0.0}
    meta = json.dumps({"meta": {"jobs": [["VCC", "J1.1", "J2.1"]], "unnamed": [], "reasons": {}}})
    first = json.dumps({"path": 0, "row": done_row, "pair_reasons": []})
    report, _took = _limited_worker(tmp_path, monkeypatch, "sys.exit('out of memory')", limit=30, lines=[meta, first])
    assert report["status"] == "incomplete"
    assert any("ended early (exit code 1: out of memory)" in r for r in report["incomplete_reasons"])


def test_not_calculated_is_shown_when_detail_is_false() -> None:
    done_row = {"net": "VCC", "pads": ["J1.1", "J2.1"], "change": "within_tolerance", "before_mm": 2.0, "after_mm": 2.0, "difference_mm": 0.0}
    report = cmp._report(
        [("VCC", "J1.1", "J2.1"), ("VCC", "J1.1", "J3.1")],
        {0: {"row": done_row}},
        {},
        [],
        [],
        0.05,
        0.005,
        detail=False,
        missing="the time limit of 5 s was reached first",
    )
    assert report["status"] == "incomplete"
    assert [r["change"] for r in report["paths"]] == ["not_calculated"]


def test_a_partial_answer_keeps_what_near_could_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    row = {"net": "VCC", "pads": ["J1.1", "J2.1"], "change": "narrower", "before_mm": 2.0, "after_mm": 1.0, "difference_mm": -1.0, "near": []}
    meta = json.dumps({"meta": {"jobs": [["VCC", "J1.1", "J2.1"], ["VCC", "J1.1", "J3.1"]], "unnamed": [], "reasons": {}}})
    first = json.dumps({"path": 0, "row": row, "pair_reasons": [], "unread": ["after: zone z: unreadable"]})
    report, _took = _limited_worker(tmp_path, monkeypatch, "time.sleep(60)", limit=1.0, lines=[meta, first])
    assert report["near_not_read"] == ["after: zone z: unreadable"]


def test_the_worker_passes_pads_tolerance_and_detail_on(tmp_path: Path) -> None:
    ends = (*ENDS, smd("J3", 110, 90))
    tracks = (seg((100, 80), (120, 80), 2.0), seg((110, 80), (110, 90), 1.0))
    one, two = board(tmp_path / "b", *ends, *tracks), board(tmp_path / "a", *ends, *tracks)
    kwargs = {"pads": ["J1.1", "J2.1"], "tolerance_mm": 0.2, "resolution_mm": 0.05, "detail": True}
    here = cmp.compare_copper_width(one, two, ["VCC"], **kwargs)
    there = cmp.compare_copper_width(one, two, ["VCC"], time_limit_s=100, **kwargs)
    assert here["parameters"].pop("time_limit_s") is None and there["parameters"].pop("time_limit_s") == 100
    assert there == here and len(there["paths"]) == 1


def test_each_finished_path_hands_over_what_near_could_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Unreadable(cmp._Surroundings):
        def __init__(self, root: object) -> None:
            super().__init__(root)
            self.unread.append("item x")

    monkeypatch.setattr(cmp, "_Surroundings", Unreadable)
    before = board(tmp_path / "b", *ENDS, seg((100, 80), (120, 80), 2.0))
    after = board(tmp_path / "a", *ENDS, seg((100, 80), (120, 80), 1.0))
    parts: list[dict] = []
    cmp.calculate({"before_pcb_path": str(before), "after_pcb_path": str(after), "nets": ["VCC"], "pads": None,
                   "tolerance_mm": 0.05, "resolution_mm": 0.05, "detail": False}, parts.append)
    assert parts[-1]["unread"] == ["before: item x", "after: item x"]
