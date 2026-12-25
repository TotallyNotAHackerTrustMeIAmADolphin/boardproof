"""propose/confirm_testpoint_placement keep the two distances of check_testpoint_distances (issue 579), with real kicad-cli."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pytest
from kicad_tools.sexp import parse_string
from tests import test_testpoint_distance as distance_cases
from tests.test_alignment_offsets import board as plain_board
from tests.test_alignment_offsets import tp as plain_tp
from tests.test_testpoint_placement import FAR, board, keepout, part, pour, propose, seg, tp, uid

from boardproof import raw_geometry, testpoint_distance, testpoint_places, write_layer
from boardproof import testpoint_placement as tpp


def _uuid_of(pcb: Path, ref: str) -> str:
    return next(raw_geometry.direct_uuid(n) for n in write_layer.load(pcb).children if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == ref)


IS_TP = re.compile(r'"Reference" "(TP\d+|X9)"')


def test_the_search_measures_what_the_check_measures(tmp_path: Path) -> None:
    """Every place of the check's own cases: a test point that stands there, and one that only asks about it."""
    nodes = [*distance_cases.CASES, *(n for _want, more in distance_cases.BARE.values() for n in more)]
    others = [n for n in nodes if not IS_TP.search(n)]
    at = {tuple(float(v) for v in re.search(r"\(at ([\d.]+) ([\d.]+)", n).groups()): None for n in nodes if IS_TP.search(n)}
    del at[(20.0, 40.0)]  # inside the fill of another net: the search leaves that to the refill, see below
    places = {f"TP{500 + i}": spot for i, spot in enumerate(at)}
    there = plain_board(tmp_path / "there", *others, *(plain_tp(ref, *spot) for ref, spot in places.items()))
    asks = plain_board(tmp_path / "asks", *others, plain_tp("TP999", 300, 300))
    out = testpoint_distance.check_testpoint_distances(there, detail=True)
    one = _uuid_of(asks, "TP999")
    search = testpoint_places.read(asks, [one])
    ranks = search.rank(one, np.array(list(places.values())) - 300)
    seen = set()
    for (ref, spot), rank in zip(places.items(), ranks, strict=True):
        [row] = [r for r in out["rows"] if r["testpoint"] == ref]
        webs = sorted(n["mask_between_mm"] for n in out["solder_notes"] if n["testpoint"] == ref)
        mine = search.row(one, np.array(spot) - 300)
        near = mine.get("under_probe_mm", [])
        assert mine["seen"] == ("near" if webs or row["result"] == "finding" else {"clear": "nothing", "unknown": "not_known"}[row["result"]]), (spot, row, mine)
        assert [(u["kind"], u["distance_mm"]) for u in near if u["distance_mm"]] == [(u["kind"], pytest.approx(u["distance_mm"], abs=2e-4)) for u in row["under_probe_mm"]], spot
        assert [n["mask_between_mm"] for n in mine.get("under_solder_mm", [])] == pytest.approx(webs, abs=2e-4), spot
        assert rank == 2 * (not near) + (not webs), spot
        seen.add((mine["seen"], int(rank)))
    assert seen >= {("nothing", 3), ("near", 1), ("near", 2), ("not_known", 1)}, seen


def test_a_moved_test_point_and_its_via_count_where_they_are_now(tmp_path: Path) -> None:
    pcb = plain_board(tmp_path, plain_tp("TP1", 20, 20), plain_tp("TP2", 40, 20).replace('(net 1 "VCC")', '(net 3 "GND")'), plain_tp("TP3", 60, 20))
    one, two, three = (_uuid_of(pcb, ref) for ref in ("TP1", "TP2", "TP3"))
    search = testpoint_places.read(pcb, [one, two, three])
    assert search.row(one, np.array([0.1, 0.0])) == {"seen": "nothing"}  # it is no neighbour of itself
    beside = np.array([18.7, 0.0])  # TP1 0.3 mm from the old place of TP2
    assert search.row(one, beside)["under_probe_mm"][0]["part"] == "TP2" and search.rank(one, np.array([beside]))[0] == 1
    [flow] = search.row(one, np.array([38.85, 0.0]))["under_solder_mm"]  # 60 - 58.85 - 2 x 0.5
    assert (flow["part"], flow["mask_between_mm"]) == ("TP3", pytest.approx(0.15, abs=1e-3))
    search.move(two, np.array([0.0, 30.0]), {"via": {"x": 41.2, "y": 50.0, "size": 0.6, "net": "GND"},
                                              "track": {"start": [40, 50], "end": [41.2, 50], "width": 0.25, "layer": "F.Cu", "net": "GND"}})
    assert search.row(one, beside) == {"seen": "nothing"}
    assert search.row(one, np.array([18.7, 30.0]))["seen"] == "near"
    [via] = search.row(one, np.array([22.2, 30.0]))["under_probe_mm"]  # 42.2 - 0.5 - 0.3 - 41.2
    assert (via["kind"], via["distance_mm"]) == ("via", 0.2) and search.row(one, np.array([22.2, 30.0]))["seen"] == "not_known"


# ---- the choice

STUBS = [*seg("SIG", (142, 82), (142.05, 82)), *seg("SIG", (154, 82), (154.05, 82))]


def bare(ref: str, x: float, y: float, net: str, more: str = "") -> str:
    """A bare 1 x 1 mm pad; its courtyard is small, so that only copper keeps a test point away."""
    number = {"OTHER": 5, "SIG": 4}[net]
    return part(ref, (x, y), f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") {more} (net {number} "{net}") (uuid "{uid(ref + "/p")}"))'
                f' (fp_rect (start -0.2 -0.2) (end 0.2 0.2) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid(ref + "/c")}"))')


def near(y: float) -> list[str]:
    """A covered track ``y`` mm above and below the left stub."""
    return [*seg("OTHER", (139, 82 - y), (145, 82 - y)), *seg("OTHER", (139, 82 + y), (145, 82 + y))]


@pytest.mark.parametrize("extra", [
    [bare("U8", 155.45, 82, "OTHER")],  # 0.4 to 0.45 mm to a bare pad of another net
    [bare("U8", 155.36, 82, "SIG", "(solder_mask_margin 0.2)")],  # own net, 0.31 to 0.36 mm of copper gap, 0.11 to 0.16 mm of mask
])
def test_a_place_that_keeps_the_distances_goes_before_one_with_more_room(tmp_path: Path, extra) -> None:
    crowded = near(0.85)  # 0.225 mm to a covered track: less room than at the right stub
    pcb = board(tmp_path, STUBS, crowded, extra, tp("TP1", "SIG"))
    found = propose(pcb, tmp_path)
    [move] = found["moves"]
    assert move["to"][0] < 143 and move["distances"] == {"seen": "nothing"}, found
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["distances"] == {"probe_mm": 0.5, "solder_mm": 0.2, "kept_count": 1, "not_kept": [], "unknown": []}, done


def test_when_no_place_keeps_them_it_says_so_and_the_confirm_measures_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, STUBS[1:], bare("U8", 155.45, 82, "OTHER"), tp("TP1", "SIG"))
    found = propose(pcb, tmp_path)
    [move] = found["moves"]
    [pad] = move["distances"]["under_probe_mm"]
    assert (move["distances"]["seen"], pad["part"], pad["net"], pad["distance_mm"]) == ("near", "U8", "OTHER", 0.45)
    assert (found["summary"]["something_near"], found["summary"]["distances_not_known"]) == (1, 0)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    [row] = done["distances"]["not_kept"]
    assert done["status"] == "placed" and row["reference"] == "TP1" and row["under_probe_mm"][0]["distance_mm"] == 0.45, done


def test_what_cannot_be_measured_is_unknown_and_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, STUBS[:1], tp("TP1", "SIG"), dru='(version 1)\n(rule "m" (constraint solder_mask_expansion (opt 0.1mm)))\n')
    found = propose(pcb, tmp_path)
    assert found["moves"][0]["distances"] == {"seen": "not_known"} and found["summary"]["distances_not_known"] == 1
    assert "solder_mask_expansion" in found["distances"]["not_known"][0]
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed" and "solder_mask_expansion" in done["distances"]["unknown"][0]["not_measured"][0], done

    def broken(*_a: object) -> None:
        raise OSError("SENTINEL")
    monkeypatch.setattr(tpp.testpoint_places, "read", broken)
    found = propose(pcb, tmp_path / "second")
    assert found["moves"][0]["distances"] == {"seen": "not_known"} and "SENTINEL" in found["distances"]["not_known"][0]
    monkeypatch.setattr(testpoint_distance, "_examine", broken)
    assert "SENTINEL" in tpp._distances(pcb, found["moves"])["unknown"][0]["not_measured"][0]


def test_a_place_with_a_via_is_chosen_by_the_distances_too(tmp_path: Path) -> None:
    """Two windows, 4.15 and 2.3 mm wide, for the test point: covered tracks close in on the left one, a bare pad is at most 0.49 mm away in the right one."""
    walls = [keepout(box, "pads") for box in ((136, 77, 161, 92.35), (137, 94.65, 160, 97), (136, 92, 142, 95), (146.15, 92, 150.85, 95), (153.15, 92, 160, 95))]
    tracks = [*seg("OTHER", (141, 92.55), (147, 92.55)), *seg("OTHER", (141, 94.45), (147, 94.45))]
    pcb = board(tmp_path, pour("GND", "B.Cu"), walls, tracks, bare("U8", 153.34, 93.5, "OTHER"), tp("TP1", "GND", FAR))
    [move] = propose(pcb, tmp_path)["moves"]
    assert "via" in move and move["to"][0] < 146 and move["distances"] == {"seen": "nothing"}, move


def test_a_corner_given_as_a_point_is_read(tmp_path: Path) -> None:
    """KiCad writes the ends of a tuning pattern as (end (xy ...)); on two demo boards that stopped the measurement."""
    root = parse_string("(kicad_pcb (generated (end (xy 50 6)) (at 3 4)) (segment (start 7 1) (end 8 1)))")
    assert testpoint_places._last_x(root) == 50


def test_the_proposal_leaves_the_project_as_it_is(tmp_path: Path) -> None:
    pcb = board(tmp_path, STUBS[:1], tp("TP1", "SIG"), dru="(version 1)\n")
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir()}
    assert propose(pcb, tmp_path)["moves"][0]["distances"] == {"seen": "nothing"}
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir()} == before and not (tmp_path / "out").exists()


def test_copper_that_the_plot_lacks_makes_every_answer_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A parked test point outside what KiCad plots has no opening here: then no place reads as nothing near."""
    from shapely.geometry import MultiPolygon

    pcb = plain_board(tmp_path, plain_tp("TP1", 20, 20))
    monkeypatch.setattr(testpoint_distance.gerber_openings, "read_openings", lambda _p, layers: dict.fromkeys(layers, MultiPolygon()))
    search = testpoint_places.read(pcb, [_uuid_of(pcb, "TP1")])
    assert "does not show the copper of TP1 pad 1" in search.unknown[0] and search.row(_uuid_of(pcb, "TP1"), np.zeros(2)) == {"seen": "not_known"}


def test_what_lies_under_or_beside_the_test_point_itself(tmp_path: Path) -> None:
    """Its own opening can lay a covered track bare; without an opening a drawing that touches it still counts. As the check says."""
    wide = plain_tp("TP1", 300, 300).replace('(net 1 "VCC")', '(net 1 "VCC") (solder_mask_margin 0.3)')
    closed = plain_tp("TP2", 320, 300).replace('"F.Cu" "F.Mask"', '"F.Cu"')
    others = [distance_cases.seg(100.825, 38, 100.825, 42, 3), *distance_cases.drawn("gr_line", 60, "(start 60 40.6) (end 60 44)", "(stroke (width 0.2) (type solid)) (net 3)")[2:]]
    asks = plain_board(tmp_path / "asks", *others, wide, closed)
    there = plain_board(tmp_path / "there", *others, wide.replace("(at 300 300 0)", "(at 100 40 0)"), closed.replace("(at 320 300 0)", "(at 60 40 0)"))
    rows = {r["testpoint"]: r for r in testpoint_distance.check_testpoint_distances(there)["rows"]}
    assert (rows["TP1"]["result"], rows["TP1"]["under_probe_mm"][0]["distance_mm"], rows["TP2"]["result"]) == ("finding", 0.2, "unknown")
    one, two = (_uuid_of(asks, ref) for ref in ("TP1", "TP2"))
    search = testpoint_places.read(asks, [one, two])
    assert search.row(one, np.array([-240.0, -200.0])) == {"seen": "nothing"}  # another part of the board first
    [track] = search.row(one, np.array([-200.0, -260.0]))["under_probe_mm"]
    assert (track["kind"], track["distance_mm"], search.row(one, np.array([-200.0, -260.0]))["seen"]) == ("track", 0.2, "near")
    assert search.row(two, np.array([-260.0, -260.0]))["seen"] == "not_known"


def test_exposed_copper_counts_in_every_part_of_the_board_that_is_asked_for(tmp_path: Path) -> None:
    pcb = plain_board(tmp_path, plain_tp("TP1", 300, 300), distance_cases.opened(140), distance_cases.seg(141, 38, 141, 42, 3))
    one = _uuid_of(pcb, "TP1")
    search = testpoint_places.read(pcb, [one])
    assert [search.row(one, np.array([x - 300.0, -260.0]))["seen"] for x in (60, 140)] == ["nothing", "near"]


def test_a_solder_distance_that_is_not_kept_is_in_the_confirm_too(tmp_path: Path) -> None:
    pcb = board(tmp_path, STUBS[1:], bare("U8", 155.3, 82, "SIG", "(solder_mask_margin 0.15)"), tp("TP1", "SIG"))
    found = propose(pcb, tmp_path)
    [flow] = found["moves"][0]["distances"]["under_solder_mm"]
    assert (flow["part"], found["moves"][0]["distances"]["seen"]) == ("U8", "near")
    [row] = tpp.confirm_testpoint_placement(pcb, found["revision_token"])["distances"]["not_kept"]
    assert row["under_probe_mm"] == [] and row["under_solder_mm"][0]["mask_between_mm"] == pytest.approx(flow["mask_between_mm"], abs=1e-3)


# ---- what the proposal says, and what only the confirm can say


def _small(ref: str, net: str, at=FAR, **kw) -> str:
    """A test point with a courtyard smaller than its pad, so that two can stand close."""
    return tp(ref, net, at, **kw).replace("(end 1.0 0)", "(end 0.3 0)")


def _agree(pcb: Path, tmp_path: Path) -> tuple[dict, dict]:
    """The rows of the proposal and the measurement of the confirm, which must say the same."""
    found = propose(pcb, tmp_path)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    rows = {m["reference"]: m["distances"]["seen"] for m in found["moves"]}
    measured = {r["reference"]: value for key, value in (("not_kept", "near"), ("unknown", "not_known")) for r in done["distances"][key]}
    assert rows == {ref: measured.get(ref, "nothing") for ref in rows}, (found["moves"], done["distances"])
    assert (found["summary"]["something_near"], found["summary"]["distances_not_known"]) == (list(rows.values()).count("near"), list(rows.values()).count("not_known"))
    return rows, done["distances"]


def test_a_row_counts_the_test_points_that_moved_after_it(tmp_path: Path) -> None:
    comes = board(tmp_path / "a", STUBS[1:], seg("OTHER", (155.35, 82), (155.4, 82)), _small("TP1", "SIG"), _small("TP2", "OTHER", (210, 60)))
    assert _agree(comes, tmp_path / "a")[0] == {"TP1": "near", "TP2": "near"}
    goes = board(tmp_path / "b", STUBS[1:], seg("OTHER", (142, 82), (142.05, 82)), _small("TP1", "SIG"), _small("TP2", "OTHER", (155.4, 82)))
    assert _agree(goes, tmp_path / "b")[0] == {"TP1": "nothing", "TP2": "nothing"}


def test_a_pad_on_an_inner_layer_is_placed_and_not_known(tmp_path: Path) -> None:
    pcb = board(tmp_path)
    root = write_layer.load(pcb)
    root.find("layers").children[1:1] = [parse_string('(1 "In1.Cu" signal)'), parse_string('(2 "In2.Cu" signal)')]
    for text in (tp("TP1", "SIG").replace('"F.Cu" "F.Mask"', '"In1.Cu"'), seg("SIG", (145, 82), (145.05, 82), layer="In1.Cu")[0]):
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    rows, measured = _agree(pcb, tmp_path)
    assert rows == {"TP1": "not_known"} and "no copper pad" in measured["unknown"][0]["not_measured"][0]


def test_an_error_while_ranking_leaves_the_choice_to_the_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: object) -> None:
        raise ValueError("SENTINEL")
    pcb = board(tmp_path, STUBS, tp("TP1", "SIG"))
    for i, name in enumerate(("rank", "row", "move")):
        with monkeypatch.context() as patch:
            patch.setattr(testpoint_places.Places, name, broken)
            found = propose(pcb, tmp_path / str(i))
        assert found["status"] == "proposed" and found["moves"][0]["distances"]["seen"] == "not_known" and "SENTINEL" in found["distances"]["not_known"][0], found


def test_a_row_of_the_check_without_a_list_is_unknown_and_stops_nothing() -> None:
    from types import SimpleNamespace

    rows = [{"uuid": "u", "result": "unknown", "not_measured": ["REASON"]}]
    out = tpp._by_testpoint([{"reference": "TP1", "uuid": "u"}], SimpleNamespace(unread=[]), [], [], [], "", rows, [])
    assert (out["kept_count"], out["not_kept"], out["unknown"][0]["not_measured"]) == (0, [], ["REASON"])


def test_what_the_search_cannot_see_is_measured_by_the_confirm_and_never_called_kept(tmp_path: Path) -> None:
    """The opening of TP2 lays its own track bare, 0.4 mm from TP1: that shows only on the written board."""
    wide = _small("TP2", "OTHER", (210, 60)).replace("(size 1.0 1.0)", "(size 1.0 1.0) (solder_mask_margin 0.15)")
    pcb = board(tmp_path, STUBS[1:], seg("OTHER", (154.95, 82), (155.55, 82)), _small("TP1", "SIG"), wide)
    found = propose(pcb, tmp_path)
    assert '"kept"' not in json.dumps(found) and "not_kept" not in json.dumps(found)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    [row] = done["distances"]["not_kept"]
    assert done["status"] == "placed" and (row["reference"], row["under_probe_mm"][0]["kind"], row["under_probe_mm"][0]["distance_mm"]) == ("TP1", "track", pytest.approx(0.4, abs=1e-3)), done
