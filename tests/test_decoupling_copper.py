"""propose_decoupling_placement on a routed board (issue 726): copper hits, lost connections, zone fills, the time limit.

The board is the rung-1 board with C3 at its pre-114 place and synthetic copper added through the write layer. The
placer is the stand-in of ``test_krt_decoupling_placement``; C3's proposed pose puts pad 1 (+3V3) at (150.068, 108.239)
and pad 2 (GND) at (148.518, 108.239), from (152.225, 111.2) and (153.775, 111.2) (read raw below).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Point

from boardproof import changed_copper, decoupling_copper, kicad_cli, placement_anchor, raw_geometry, rule_files, write_layer
from boardproof import krt_decoupling_placement as kdp
from tests import test_krt_decoupling_placement as base
from tests.test_krt_decoupling_placement import PRE_114_C3, RULE_C3, _propose, _stand_in

board, placer = base.board, base.placer  # the fixtures of that file

POWER, GND = 1, 8  # the board's net numbers, checked below
NEW_1, NEW_2 = (150.068, 108.239), (148.518, 108.239)
OLD_1, OLD_2 = (152.225, 111.2), (153.775, 111.2)


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _track(n: int, start: tuple, end: tuple, net: int, layer: str = "F.Cu") -> str:
    return (f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width 0.2) (layer "{layer}") '
            f'(net {net}) (uuid "{_id(n)}"))')


def _via(n: int, at: tuple, net: int) -> str:
    return f'(via (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}) (uuid "{_id(n)}"))'


def _zone(n: int, net: int, name: str, ring: list) -> str:
    pts = " ".join(f"(xy {x} {y})" for x, y in ring)
    return (f'(zone (net {net}) (net_name "{name}") (layer "F.Cu") (uuid "{_id(n)}") (hatch edge 0.5) '
            f"(connect_pads (clearance 0.2)) (min_thickness 0.25) (fill yes) (polygon (pts {pts})) "
            f'(filled_polygon (layer "F.Cu") (pts {pts})))')


def _add(pcb: Path, *items: str) -> None:
    root = write_layer.load(pcb)
    for text in items:
        root.append(parse_string(text))
    write_layer.save(root, pcb)


def _routed(pcb: Path) -> None:
    """1: a GND track through the new pad 1. 2: a +3V3 via beside the new pad 2. 3: a +3V3 track ending on the old pad 1.
    4: a GND via in the old pad 2. 5: a +3V3 track from the old pad 1 to the new one. 6: a +3V3 track far from both."""
    _add(pcb,
         _track(1, (NEW_1[0], 106.5), (NEW_1[0], 110.0), GND),
         _via(2, (NEW_2[0] - 0.6, NEW_2[1]), POWER),
         _track(3, OLD_1, (OLD_1[0], 113.0), POWER),
         _via(4, OLD_2, GND),
         _track(5, OLD_1, NEW_1, POWER),
         _track(6, (160.0, 113.0), (162.0, 113.0), POWER))


def _nets(pcb: Path) -> dict:
    return raw_geometry.net_table(write_layer.load(pcb))


def _ids(rows: list[dict]) -> set[str]:
    return {r["id"] for r in rows}


def test_the_coordinates_of_this_file_are_the_boards(board) -> None:
    assert (_nets(board)[POWER], _nets(board)[GND]) == ("+3V3", "GND")
    for pose, want in ((RULE_C3, (NEW_1, NEW_2)), (PRE_114_C3, (OLD_1, OLD_2))):
        tree = placement_anchor.posed_tree(board, {"C3": pose})
        pads = next(f for f in raw_geometry.read_footprints(tree) if f.reference == "C3").pads
        assert [p.at_mm for p in pads] == [pytest.approx(w) for w in want]


def test_a_place_on_foreign_copper_is_marked_with_the_items_it_hits(board, placer) -> None:
    _routed(board)
    placer({"C3": RULE_C3})
    found = _propose(board)
    assert found["status"] == "incomplete", found
    hits = {(h["pad"], h["id"]): h for h in found["copper_hits"]["C3"]}
    assert set(hits) == {("C3 pad 1", _id(1)), ("C3 pad 2", _id(2))}, hits
    assert hits["C3 pad 1", _id(1)]["touches"] and hits["C3 pad 1", _id(1)]["net"] == "GND"
    assert hits["C3 pad 2", _id(2)]["kind"] == "via"
    assert "C3" in found["summary"] and "copper_hits" in found["summary"]


def test_a_place_too_close_without_touching_is_a_hit(board, placer) -> None:
    pads = next(f for f in raw_geometry.read_footprints(placement_anchor.posed_tree(board, {"C3": RULE_C3}))
                if f.reference == "C3").pads
    top = min(y for p in pads if p.number == "1" for _x, y in raw_geometry.pad_ring(p))
    _add(board, _track(7, (NEW_1[0] - 0.2, top - 0.15), (NEW_1[0] + 0.2, top - 0.15), GND))  # 0.05 mm of air
    placer({"C3": RULE_C3})
    [hit] = [h for h in _propose(board)["copper_hits"]["C3"] if h["id"] == _id(7)]
    assert not hit["touches"] and 0 < hit["distance_mm"] < hit["required_mm"]


def test_a_foreign_pad_at_the_new_place_is_a_hit(board) -> None:
    r3 = next(f for f in raw_geometry.read_footprints(write_layer.load(board)) if f.reference == "R3")
    target = r3.pads[0].at_mm
    after = placement_anchor.posed_tree(board, {"C3": (target[0] + 0.775, target[1], 180.0)})  # C3 pad 2 on R3 pad 1
    found = decoupling_copper.report(board, write_layer.load(board), after, {"C3"})
    assert any(h["kind"] == "pad" and h["owner"].startswith("R3 pad") for h in found["copper_hits"]["C3"]), found


def test_the_tracks_that_lose_their_connection_are_named(board, placer) -> None:
    _routed(board)
    placer({"C3": RULE_C3})
    found = _propose(board)
    lost = {r["pad"]: _ids(r["items"]) for r in found["lost_connections"]}
    # 5 reaches the new pad and 6 never touched the old one: neither is named
    assert lost == {"C3 pad 1": {_id(3)}, "C3 pad 2": {_id(4)}}
    assert "Connections are lost at C3" in found["summary"]


def test_a_routed_board_is_said_plainly_and_so_is_what_was_not_checked(board, placer) -> None:
    placer({"C3": RULE_C3})
    bare = _propose(board)
    assert bare["board_routed"] is False and "no tracks or vias" in bare["summary"]
    _routed(board)
    found = _propose(board)
    assert found["board_routed"] is True and found["routed_copper"] == {"track_segments": 4, "vias": 2}
    assert found["summary"].startswith("The board is routed (4 track segments, 2 vias)")
    assert any("keepouts" in line for line in found["not_checked"])
    assert any("nothing is refilled" in line for line in found["not_checked"])
    # the rung-1 B.Cu pour has no stored fill: the check says so and never reads as complete
    assert found["copper_check"]["status"] == "incomplete" and "incomplete" in found["summary"]


def test_zone_fills_that_would_refill_are_named(board, placer) -> None:
    ring = [(147.0, 107.0), (151.5, 107.0), (151.5, 109.5), (147.0, 109.5)]
    far = [(160.0, 115.0), (162.0, 115.0), (162.0, 117.0), (160.0, 117.0)]
    _add(board, _zone(20, GND, "GND", ring), _zone(21, GND, "GND", far))
    placer({"C3": RULE_C3})
    found = _propose(board)
    assert _ids(found["zone_refill"]) == {_id(20)} and found["zone_refill"][0]["capacitors"] == ["C3"]
    assert "need a refill" in found["summary"]
    assert all(h["kind"] != "zone" for h in found["copper_hits"].get("C3", []))


def _wide_zone(x0: float, x1: float, clearance: float = 0.5, thermal: float = 0.3) -> str:
    """An unfilled zone beside C3's old place whose own distances are more than the net class's."""
    ring = f"(xy {x0} 110.0) (xy {x1} 110.0) (xy {x1} 112.5) (xy {x0} 112.5)"
    return (f'(zone (net {GND}) (net_name "GND") (layer "F.Cu") (uuid "{_id(22)}") (hatch edge 0.5) '
            f"(connect_pads (clearance {clearance})) (min_thickness 0.25) (fill yes (thermal_gap {thermal})) (polygon (pts {ring})))")


@pytest.mark.parametrize("old", [True, False])
def test_a_zone_within_its_own_clearance_of_the_old_or_new_place_is_named(board, old) -> None:
    pose = (OLD_1[0] + 0.775 + 0.15, OLD_1[1], 0.0)  # the old place is then 0.55 mm from the new-place zone
    tree = placement_anchor.posed_tree(board, {"C3": pose})
    pads = next(f for f in raw_geometry.read_footprints(tree if not old else write_layer.load(board))
                if f.reference == "C3").pads
    edge = max(x for p in pads for x, _y in raw_geometry.pad_ring(p))
    _add(board, _wide_zone(edge + 0.4, edge + 2.0))  # 0.4 mm of air: inside 0.5, outside the class clearance
    after = placement_anchor.posed_tree(board, {"C3": pose if not old else RULE_C3})
    found = decoupling_copper.report(board, write_layer.load(board), after, {"C3"})
    assert _ids(found["zone_refill"]) == {_id(22)}, found


def test_a_zone_within_its_thermal_gap_is_named(board) -> None:
    pads = next(f for f in raw_geometry.read_footprints(write_layer.load(board)) if f.reference == "C3").pads
    edge = max(x for p in pads for x, _y in raw_geometry.pad_ring(p))  # pad 2, GND, the zone's net
    _add(board, _wide_zone(edge + 0.55, edge + 2.0, clearance=0.2, thermal=0.6))
    after = placement_anchor.posed_tree(board, {"C3": RULE_C3})
    found = decoupling_copper.report(board, write_layer.load(board), after, {"C3"})
    assert _ids(found["zone_refill"]) == {_id(22)}, found


def test_a_pair_a_rule_may_change_is_a_marked_hit(board, monkeypatch) -> None:
    _routed(board)
    monkeypatch.setattr(changed_copper.PairClearances, "candidates",
                        lambda *_a: ([(0.0, "class"), (5.0, "a rule that may hold")], True))
    after = placement_anchor.posed_tree(board, {"C3": RULE_C3})
    found = decoupling_copper.report(board, write_layer.load(board), after, {"C3"})
    marked = [h for h in found["copper_hits"]["C3"] if h.get("rule_dependent")]
    assert marked and all(h["reason"] for h in marked), found


def test_a_box_round_a_pad_proves_no_contact() -> None:
    def item(boxed: bool) -> changed_copper._Item:
        it = changed_copper._Item("", "pad", "n")
        it.shapes, it.boxed = [("F.Cu", Point(0, 0), 0.5)], {"F.Cu"} if boxed else set()
        return it

    assert decoupling_copper._sure_contact(item(False), item(False))
    assert not decoupling_copper._sure_contact(item(True), item(False))
    assert not decoupling_copper._sure_contact(item(False), item(True))


def test_unread_rules_are_not_checked_never_no_hit(board, monkeypatch) -> None:
    _routed(board)
    monkeypatch.setattr(rule_files, "load_applied", lambda _path: (None, "the project is unreadable"))
    after = placement_anchor.posed_tree(board, {"C3": RULE_C3})
    found = decoupling_copper.report(board, write_layer.load(board), after, {"C3"})
    assert found["copper_check"]["status"] == "not_checked" and found["copper_hits"] is None


def test_unread_copper_is_unknown_never_nothing_lost(board, placer, monkeypatch) -> None:
    def broken(*_a):
        raise raw_geometry.RawGeometryError("unread")

    monkeypatch.setattr(changed_copper, "_read_items", broken)
    placer({"C3": RULE_C3})
    found = _propose(board)
    assert found["lost_connections"] is None and found["copper_hits"] is None and found["zone_refill"] is None
    assert found["copper_check"]["status"] == "not_checked"
    assert "NOT checked" in found["summary"] and "unknown" in found["summary"]


def test_confirm_carries_the_findings_and_names_no_item_as_changed(board, placer) -> None:
    _routed(board)
    placer({"C3": RULE_C3})
    found = _propose(board)
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["status"] == "incomplete", done
    for key in ("copper_hits", "lost_connections", "zone_refill", "copper_check", "board_routed", "summary", "not_calculated"):
        assert done[key] == found[key]
    assert changed_copper._confirm_uuids(done) == []  # check_changed_copper must not take a hit item as the change


def test_kicad_drc_agrees_on_the_hit_and_the_lost_track(board, placer) -> None:
    """Both tracks hang on a pad of their own net (R2 pad 2 GND, U1 pin 4 +3V3): KiCad gives a loose track the net of
    the pad it touches."""
    _add(board,
         _track(31, (146.925, 108.6), (150.3, 108.6), GND),  # runs into the new +3V3 pad of C3
         _track(32, OLD_1, (151.55, 107.9), POWER))
    placer({"C3": RULE_C3})
    found = _propose(board)
    assert _id(31) in {h["id"] for h in found["copper_hits"]["C3"]}
    assert _id(32) in {i["id"] for r in found["lost_connections"] for i in r["items"]}
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    before, after = (kicad_cli.run_drc(p, refill_zones=False) for p in (board, Path(done["output_pcb"])))

    def items(report: dict, kind: str) -> set[str]:
        return {i.get("uuid") for v in report.get("violations", []) if v.get("type") == kind for i in v.get("items", [])}

    assert _id(31) in items(after, "shorting_items") - items(before, "shorting_items")
    assert _id(32) in items(after, "track_dangling") - items(before, "track_dangling")


# --- the time limit -----------------------------------------------------------------------------------------------------

C1_POSE = (146.1, 102.6, 0.0)  # 0.1 mm from where it is: legal


@pytest.fixture
def batched(monkeypatch, placer):
    """One capacitor per run, a clock the runs move, and a stand-in that moves only what is not locked."""
    monkeypatch.setattr(kdp, "_BATCHES", (1, 1))
    now = [0.0]
    monkeypatch.setattr(kdp, "_now", lambda: now[0])
    runs: list[dict] = []

    def use(poses: dict, took: float = 1.0, fail: dict | None = None) -> list[dict]:
        def run(trial: Path, run_dir: Path, refs: list[str], seed: int, timeout: int) -> dict:
            root = write_layer.load(trial)
            locked = placement_anchor.locked_references(root)
            at = {p.reference: p.at for p in placement_anchor.read_parts(root, unmeasured=[])}
            free = {r: p for r, p in poses.items() if r not in locked}
            runs.append({"free": sorted(free), "locked": locked, "at": at, "timeout": timeout})
            now[0] += took
            if fail and len(runs) in fail:
                raise RuntimeError(fail[len(runs)])
            return _stand_in(free)(trial, run_dir, refs, seed, timeout)

        monkeypatch.setattr(kdp, "_run_placer", run)
        return runs

    return use


def _two(board: Path, **kw) -> dict:
    return _propose(board, capacitors=["C1", "C3"], **kw)


def test_the_batches_are_fixed_sizes() -> None:
    names = [f"C{i}" for i in range(40)]
    assert [len(b) for b in kdp._batches(names)] == [8, 24, 8]
    assert [len(b) for b in kdp._batches(names[:8])] == [8] and sum(kdp._batches(names), []) == names


def test_a_later_run_sees_the_earlier_capacitors_placed_and_locked(board, batched) -> None:
    runs = batched({"C1": C1_POSE, "C3": RULE_C3})
    found = _two(board, timeout_seconds=100)
    assert found["status"] == "incomplete", found
    assert [r["free"] for r in runs] == [["C1"], ["C3"]] and found["placer"]["runs"] == 2
    assert "C1" in runs[1]["locked"] and runs[1]["at"]["C1"] == pytest.approx(C1_POSE[:2])
    assert set(found["moved"]) == {"C1", "C3"} and found["not_calculated"] == []
    assert [r["timeout"] for r in runs] == [100, 99]


def test_the_time_limit_returns_the_finished_capacitors_and_names_the_others(board, batched) -> None:
    runs = batched({"C1": C1_POSE, "C3": RULE_C3}, took=95.0)
    found = _two(board, timeout_seconds=100)
    assert len(runs) == 1 and found["status"] == "incomplete", found
    assert set(found["moved"]) == {"C1"} and set(found["grading_after"]) == {"C1"}
    [left] = found["not_calculated"]
    assert left["capacitor"] == "C3" and left["reason"].startswith("time_limit")
    assert "PARTIAL: 1 of 2 capacitors were not calculated" in found["summary"]
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["status"] == "incomplete" and done["applied"] == ["C1"] and done["not_calculated"] == found["not_calculated"]


def test_a_timeout_in_a_later_run_keeps_the_earlier_ones(board, batched) -> None:
    batched({"C1": C1_POSE, "C3": RULE_C3}, fail={2: "place_simple timed out after 99 s and was killed"})
    found = _two(board, timeout_seconds=100)
    assert found["status"] == "incomplete" and set(found["moved"]) == {"C1"}, found
    assert found["not_calculated"][0]["reason"].startswith("time_limit")


def test_a_timeout_in_the_first_run_proposes_nothing_and_names_all(board, batched) -> None:
    batched({"C1": C1_POSE}, fail={1: "place_simple timed out after 100 s and was killed"})
    found = _two(board, timeout_seconds=100)
    assert found["status"] == "error" and found["code"] == "time_limit", found
    assert [r["capacitor"] for r in found["not_calculated"]] == ["C1", "C3"] and "revision_token" not in found


def test_a_partial_result_with_nothing_to_move_is_not_nothing_to_do(board, batched) -> None:
    batched({"C3": RULE_C3}, fail={2: "boom"})  # the first run (C1) leaves C1 where it is
    found = _two(board, timeout_seconds=100)
    assert found["status"] == "partial" and found["revision_token"] is None, found
    assert [r["capacitor"] for r in found["not_calculated"]] == ["C3"]
