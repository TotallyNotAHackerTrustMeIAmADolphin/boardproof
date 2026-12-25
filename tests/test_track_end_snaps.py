"""propose_track_end_snaps / confirm_track_end_snaps (src/boardproof/track_end_snaps.py; GitHub issue 486).

Fixture: the ``simple_led`` board of tests/test_track_end_misses.py (nets VCC 1, LED_ANODE 2, GND 3; R1 pad 1 VCC is an
F.Cu roundrect at (147.5, 85.5)) plus track nodes added through the write layer. Every assertion reads the raw
(start)/(end) tokens back. kicad-cli runs for real unless a test injects ``drc``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, raw_geometry, track_edit as te, track_end_snaps as ts, write_layer
from boardproof.changed_copper import check_changed_copper
from tests.test_orphan_footprints import _cli
from tests.test_track_jogs import arc, seg, via
from tests.test_track_jogs import board as _jog_board

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def board(tmp_path: Path, *nodes: str) -> Path:
    """The simple_led board stores no pad uuids, so KiCad makes new ones on each load and its DRC pairs cannot be
    tied to a net; give every pad a fixed uuid through the write layer."""
    pcb = _jog_board(tmp_path, *nodes)
    root = write_layer.load(pcb)
    k = 0
    for fp in (n for n in root.children if not n.is_atom and n.name == "footprint"):
        for pad in (c for c in fp.children if not c.is_atom and c.name == "pad" and c.find("uuid") is None):
            k += 1
            pad.append(parse_string(f'(uuid "11111111-0000-4000-8000-{k:012d}")'))
    write_layer.save(root, pcb)
    return pcb


def _ends(pcb: Path) -> dict[str, tuple]:
    return {te.uuid(n): (te.xy(n, "start"), te.xy(n, "end")) for n in write_layer.load(pcb).children
            if not n.is_atom and n.name == "segment"}


def _uid(pcb: Path, index: int) -> str:
    return sorted(_ends(pcb))[index]


def _snap(pcb: Path, tmp_path: Path, **kw) -> tuple[dict, dict]:
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", **kw)
    assert proposal["status"] == "proposed", proposal
    return proposal, ts.confirm_track_end_snaps(pcb, proposal["revision_token"])


def test_two_ends_missing_by_5_micrometres_snap_onto_the_end_of_the_longer_piece(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    proposal, done = _snap(pcb, tmp_path)
    assert proposal["snapped"][0]["target"] == "longest piece" and proposal["snapped"][0]["to"] == [145.0, 80.0]
    assert done["status"] == "snapped", done
    ends = _ends(Path(done["output_pcb"]))
    assert sorted(ends.values()) == [((140.0, 80.0), (145.0, 80.0)), ((145.0, 80.0), (147.0, 80.0))]
    assert pcb.read_bytes() != Path(done["output_pcb"]).read_bytes()


def test_a_via_centre_wins_over_the_longest_piece(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145.004, 80), seg(145.006, 80, 150, 80), via(145, 80))
    proposal, done = _snap(pcb, tmp_path)
    assert proposal["snapped"][0]["target"] == "via", proposal
    assert done["status"] == "snapped", done
    assert sorted(_ends(Path(done["output_pcb"])).values()) == [((140.0, 80.0), (145.0, 80.0)), ((145.0, 80.0), (150.0, 80.0))]


def test_a_pad_centre_is_the_target_when_no_via_is_near(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 85.5, 147.503, 85.5))
    proposal, done = _snap(pcb, tmp_path)
    assert proposal["snapped"][0]["target"] == "pad R1.1", proposal
    assert done["status"] == "snapped", done
    assert list(_ends(Path(done["output_pcb"])).values()) == [((140.0, 85.5), (147.5, 85.5))]


def test_a_piece_that_would_reach_zero_length_is_not_snapped_and_nothing_is_written(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145.004, 80), seg(145.008, 80, 150, 80))
    before = pcb.read_bytes()
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do", proposal
    assert "zero length" in proposal["not_snapped"][0]["reason"]
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_a_snap_that_would_turn_a_short_piece_off_the_45_degree_grid_is_not_snapped(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.006, 80.003, 145.106, 80.003))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do", proposal
    assert "45 degree" in proposal["not_snapped"][0]["reason"]


def test_an_arc_at_a_moved_end_is_not_snapped(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), arc((145.005, 80), (146, 79), (147, 80)))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do", proposal
    assert "arc" in proposal["not_snapped"][0]["reason"] and proposal["incomplete_reasons"]


def test_a_short_piece_left_after_the_snap_is_reported(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 145.045, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    [short] = proposal["short_pieces"]
    assert short["length_mm"] == pytest.approx(0.045)


def test_nothing_to_snap_is_nothing_to_do(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 150, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do" and proposal["revision_token"] is None, proposal


@pytest.mark.parametrize("kw", [{"max_miss_mm": 0}, {"max_miss_mm": 0.2}, {"min_piece_mm": -1}, {"min_piece_mm": True}])
def test_bad_parameters_are_refused(tmp_path: Path, kw) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80))
    assert ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", **kw)["status"] == "error"


def test_confirm_refuses_when_the_board_changed_since_the_proposal(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    root = write_layer.load(pcb)
    root.append(parse_string(seg(100, 100, 101, 100)))
    write_layer.save(root, pcb)
    done = ts.confirm_track_end_snaps(pcb, proposal["revision_token"])
    assert done["status"] != "snapped" and "changed" in str(done), done
    assert not (tmp_path / "out" / pcb.name).exists()


def test_confirm_self_check_fires_on_a_corrupted_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    real = te._apply

    def corrupt(root, plan):
        real(root, plan)
        uid, tag, _ = plan["moves"][0]
        node = next(n for n in root.children if not n.is_atom and te.uuid(n) == uid)
        write_layer.set_number(node.find(tag), 0, 1.0)

    monkeypatch.setattr(te, "_apply", corrupt)
    done = ts.confirm_track_end_snaps(pcb, proposal["revision_token"], drc=_fake_drc({})[0])
    assert done.get("ok") is False and done.get("code") == "write_not_verified", done
    uid, tag, _ = proposal_moves(proposal)
    assert any(m["item"] == f"{uid} {tag}" for m in done["mismatches"]["items"]), done
    assert not (tmp_path / "out" / pcb.name).exists()


def proposal_moves(proposal: dict) -> tuple:
    row = proposal["moved"][0]
    return row["uuid"], row["end"], row["to"]


def _fake_drc(extra_after: dict):
    """A DRC seam: the first call (the source copy) is clean; later calls (the snapped copy) carry ``extra_after``."""
    calls = []

    def drc(pcb, refill_zones):
        calls.append(refill_zones)
        report = {"violations": [], "unconnected_items": []}
        if len(calls) > 1:
            report = {**report, **extra_after}
        return report

    return drc, calls


def _error(kind: str) -> dict:
    return {"severity": "error", "type": kind, "description": kind, "items": [{"uuid": "x", "description": "Track", "pos": {"x": 1, "y": 2}}]}


def test_a_new_error_level_drc_finding_refuses_the_proposal(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    drc, calls = _fake_drc({"violations": [_error("clearance")]})
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=drc)
    assert {p: p.read_bytes() for p in pcb.parent.iterdir()} == before and not (tmp_path / "out").exists()
    assert proposal["status"] == "refused" and "clearance" in proposal["reason"], proposal
    assert calls == [False, False]  # the stored fill, never a refill


def test_a_new_unconnected_pair_refuses_the_proposal(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    a, b = sorted(_ends(pcb))
    drc, _ = _fake_drc({"unconnected_items": [{"items": [{"uuid": a}, {"uuid": b}]}]})
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=drc)
    assert proposal["status"] == "refused" and "VCC" in proposal["reason"], proposal


def test_confirm_runs_the_drc_on_the_stored_file_and_refuses_a_new_error(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")

    def drc(path, refill_zones):  # the source run happened at propose; the confirm only runs the stored copy
        report = kicad_cli.run_drc(path, refill_zones=refill_zones)
        return report | {"violations": [*report["violations"], _error("shorting_items")]}

    done = ts.confirm_track_end_snaps(pcb, proposal["revision_token"], drc=drc)
    assert done.get("ok") is False and "shorting_items" in str(done), done
    assert not (tmp_path / "out" / pcb.name).exists()


def test_two_via_centres_near_one_cluster_are_ambiguous_and_not_snapped(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 146, 80), via(145.005, 80), via(145.0, 80.011))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do", proposal
    assert "via centres" in proposal["not_snapped"][0]["reason"]


def test_a_via_exactly_on_one_end_is_the_target_so_that_end_never_leaves_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), via(145.005, 80.0))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed" and proposal["snapped"][0]["to"] == [145.005, 80.0], proposal
    assert proposal["snapped"][0]["target"] == "via", proposal


def test_a_chain_longer_than_max_miss_mm_is_not_snapped(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.008, 80, 145.008, 82), seg(145.016, 80, 150, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", max_miss_mm=0.01)
    assert proposal["status"] == "nothing_to_do", proposal
    assert "farther than max_miss_mm" in proposal["not_snapped"][0]["reason"]


def test_a_locked_segment_at_a_moved_point_is_not_snapped(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    root = write_layer.load(pcb)
    short = next(n for n in root.children if not n.is_atom and n.name == "segment" and te.xy(n, "start") == (145.005, 80.0))
    short.append(parse_string("(locked yes)"))
    write_layer.save(root, pcb)
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do" and "locked" in proposal["not_snapped"][0]["reason"], proposal


def test_confirm_refuses_when_check_changed_copper_finds_a_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    monkeypatch.setattr(ts, "check_changed_copper", lambda pcb, uuids: {"status": "complete", "summary": {"violations": 1, "rule_dependent": 0}})
    done = ts.confirm_track_end_snaps(pcb, proposal["revision_token"])
    assert done.get("ok") is False and "check_changed_copper" in str(done), done
    assert not (tmp_path / "out" / pcb.name).exists()


def _raising_drc(pcb, refill_zones):
    import subprocess
    raise subprocess.TimeoutExpired("kicad-cli", 900)


def test_a_drc_that_cannot_run_makes_the_proposal_incomplete_with_no_token(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=_raising_drc)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal
    assert {p: p.read_bytes() for p in pcb.parent.iterdir()} == before and not (tmp_path / "out").exists()


def test_a_drc_that_cannot_run_at_confirm_keeps_no_revision(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=_fake_drc({})[0])
    assert proposal["status"] == "proposed", proposal
    done = ts.confirm_track_end_snaps(pcb, proposal["revision_token"], drc=_raising_drc)
    assert done["status"] != "snapped" and done.get("ok") is False and "could not run" in str(done), done
    assert not (tmp_path / "out" / pcb.name).exists()
    assert {p: p.read_bytes() for p in pcb.parent.iterdir()} == before


def test_a_drc_report_without_a_violation_list_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
    with pytest.raises(ts.checkpoint.NotVerified):
        ts._measure(pcb, lambda p, refill_zones: {"unconnected_items": []}, set())
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out",
                                          drc=lambda p, refill_zones: {"unconnected_items": []})
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal


def _with_rules(pcb: Path, **rules: float) -> Path:
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"].update(rules)
    write_layer.save_project(data, pro)
    return pcb


def test_an_old_error_of_a_snapped_track_does_not_refuse_the_snap(tmp_path: Path) -> None:
    """The tracks are narrower than the board's minimum before and after; KiCad words the item with its new length."""
    pcb = _with_rules(board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80)), min_track_width=0.3)
    proposal, done = _snap(pcb, tmp_path)
    assert done["status"] == "snapped" and done["drc_after"]["errors"]["track_width"] == 2, done


@pytest.mark.parametrize(("side", "status"), [(-1, "refused"), (1, "proposed")])
def test_an_old_edge_error_of_a_snapped_track_may_ease_but_not_get_worse(tmp_path: Path, side: int, status: str) -> None:
    """The snap moves the vertical track 8 um to the left; the hole beside it is too close before and after."""
    x = 145.008
    hole = (f'(gr_circle (center {x + side * 0.8} 81) (end {x + side * 0.8 + 0.2} 81) (stroke (width 0.05) (type solid)) (fill no) '
            '(layer "Edge.Cuts") (uuid "22222222-0000-4000-8000-000000000001"))')
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(x, 80, x, 82), seg(145, 82, 150, 82), hole)
    _with_rules(pcb, min_copper_edge_clearance=0.5)
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == status, proposal
    assert [proposal[k]["errors"]["copper_edge_clearance"] for k in ("drc_before", "drc_after")] == [1, 1]


def test_confirm_refuses_an_old_error_of_a_snapped_track_that_got_worse(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))

    def drc(actual: str):
        def run(path, refill_zones):
            report = kicad_cli.run_drc(path, refill_zones=refill_zones)
            item = {"uuid": moved, "description": "Track", "pos": {"x": 1, "y": 2}}
            error = {"severity": "error", "type": "copper_edge_clearance", "description": f"(clearance 0.5000 mm; actual {actual} mm)", "items": [item]}
            return report | {"violations": [*report["violations"], error]}
        return run

    [moved] = {m["uuid"] for m in ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")["moved"]}
    token = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=drc("0.4000"))["revision_token"]
    done = ts.confirm_track_end_snaps(pcb, token, drc=drc("0.3900"))
    assert done.get("code") == "write_not_verified" and "copper_edge_clearance" in str(done["mismatches"]), done
    assert ts.confirm_track_end_snaps(pcb, token, drc=drc("0.4000"))["status"] == "snapped"


def test_an_edge_clearance_that_a_snap_makes_stricter_is_refused(tmp_path: Path) -> None:
    """Review 2 of issue 604: the snapped start lies in an area whose rule asks for 0.5 mm instead of 0.3 mm; the distance stays 0.275 mm."""
    area = ('(zone (net 0) (net_name "") (layers "F.Cu") (uuid "33333333-0000-4000-8000-000000000001") (name "Z") (hatch edge 0.5) '
            "(connect_pads (clearance 0)) (min_thickness 0.25) "
            "(keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed)) "
            "(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 144 79) (xy 144.878 79) (xy 144.878 81) (xy 144 81))))")
    hole = ('(gr_circle (center 146.5 80.6) (end 146.7 80.6) (stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts") '
            '(uuid "22222222-0000-4000-8000-000000000001"))')
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), hole, area)
    rules = """(version 1)
(rule gap (constraint edge_clearance (min 0.3mm)))
(rule gap (condition "A.intersectsArea('Z')") (constraint edge_clearance (min 0.5mm)))
"""
    write_layer.save_bytes(rules.encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _temporary: None)
    seen = []

    def drc(path, refill_zones):
        report = kicad_cli.run_drc(path, refill_zones=refill_zones)
        [short] = [t for t, e in _ends(path).items() if (147.0, 80.0) in e]
        seen.append([v["description"] for v in report["violations"] if v["type"] == "copper_edge_clearance" and short in {i["uuid"] for i in v["items"]}])
        return report

    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=drc)
    assert "0.3000" in seen[0][0] and "0.5000" in seen[1][0], seen  # the figures of the rule, not of the distance
    assert proposal["status"] == "refused" and "copper_edge_clearance" in proposal["reason"], proposal


# --- issue 725: custom rules -----------------------------------------------------------------------


def _fill(x0, y0, x1, y1, net=3, name="GND") -> str:
    pts = f"(xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})"
    return (f'(zone (net {net}) (net_name "{name}") (layer "F.Cu") (uuid "22222222-0000-4000-8000-000000000001") (hatch edge 0.5) '
            "(connect_pads (clearance 0.2)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
            f'(polygon (pts {pts})) (filled_polygon (layer "F.Cu") (pts {pts})))')


def _two_misses(tmp_path: Path, condition: str) -> Path:
    """Two near misses, the first 0.375 mm beside a GND fill, the second far from everything; a 1 mm clearance rule."""
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), seg(140, 93, 145, 93), seg(145.005, 93, 147, 93),
                _fill(141, 80.5, 144, 81.5))
    _rule(pcb, condition)
    return pcb


def _rule(pcb: Path, condition: str) -> None:
    text = f'(version 1)\n(rule tp_probe (condition "{condition}") (constraint clearance (min 1mm)))\n'
    write_layer.save_bytes(text.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)


@pytest.mark.parametrize("condition", ["A.Reference == 'TP*'", "A.Type == 'Pad' && B.Type == 'Pad'"])
def test_a_test_point_rule_does_not_stop_a_snap_beside_a_zone(tmp_path: Path, condition: str) -> None:
    proposal, done = _snap(_two_misses(tmp_path, condition), tmp_path)
    assert len(proposal["snapped"]) == 2 and proposal["not_snapped"] == [], proposal
    assert done["status"] == "snapped", done


def test_a_snap_that_depends_on_a_rule_is_left_out_and_the_other_is_proposed(tmp_path: Path, monkeypatch) -> None:
    proved, real = [], ts._proof_problems  # the copy each proof judges: it must hold the picked snaps only, not the left one

    def proof(pcb, *args):
        proved.append(set(_ends(pcb).values()))
        return real(pcb, *args)

    monkeypatch.setattr(ts, "_proof_problems", proof)
    proposal, done = _snap(_two_misses(tmp_path, "A.insideArea('nowhere')"), tmp_path)
    [kept] = proposal["snapped"]
    [left] = proposal["not_snapped"]
    assert kept["to"] == [145.0, 93.0] and [145.0, 80.0] in left["points"], proposal
    assert "depends on a custom rule" in left["reason"] and "'tp_probe'" in left["reason"] and "None" not in left["reason"]
    assert {e["from"][1] for e in proposal["moved"]} == {93.0}
    assert done["status"] == "snapped", done
    assert ((145.005, 80.0), (147.0, 80.0)) in _ends(Path(done["output_pcb"])).values()
    assert len(proved) == 2 and all(((145.005, 80.0), (147.0, 80.0)) in ends for ends in proved), proved  # propose, then confirm


def test_when_every_snap_depends_on_a_rule_each_is_named(tmp_path: Path) -> None:
    pcb = _two_misses(tmp_path, "A.insideArea('nowhere')")
    proposal = ts.propose_track_end_snaps(pcb, nets=["VCC"], output_dir=tmp_path / "out")
    assert len(proposal["snapped"]) == 1, proposal
    root = write_layer.load(pcb)
    root.append(parse_string(_fill(141, 93.5, 144, 94.5).replace("000000000001", "000000000002")))
    write_layer.save(root, pcb)
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "nothing_to_do" and proposal["revision_token"] is None, proposal
    assert proposal["snapped"] == [] and len(proposal["not_snapped"]) == 2 and proposal["moved"] == []
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("condition", ["A.Reference == 'R1'", "A.memberOfFootprint('R1')"])
def test_a_fill_inside_a_footprint_is_not_ruled_out_by_its_reference(tmp_path: Path, condition: str) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80))
    root = write_layer.load(pcb)
    r1 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == "R1")
    r1.append(parse_string(_fill(141, 80.375, 144, 81.5)))
    write_layer.save(root, pcb)
    _rule(pcb, condition)
    found = check_changed_copper(pcb, uuids=sorted(_ends(pcb)))
    assert found["summary"]["rule_dependent"] == 1 and found["rule_dependent"][0]["other"]["kind"] == "zone", found


@pytest.mark.parametrize("condition, possible", [("A.Reference == 'R1'", True), ("A.Reference == 'TP*'", False)])
def test_a_rule_on_a_reference_is_judged_by_the_footprint_of_the_pad(tmp_path: Path, condition: str, possible: bool) -> None:
    pcb = board(tmp_path, seg(146, 86.6, 149, 86.6, net=3))
    _rule(pcb, condition)
    found = check_changed_copper(pcb, uuids=sorted(_ends(pcb)))
    assert bool(found["summary"]["rule_dependent"]) is possible and found["summary"]["violations"] == 0, found
