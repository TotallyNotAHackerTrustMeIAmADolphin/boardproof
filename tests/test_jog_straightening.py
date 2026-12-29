"""propose_jog_straightening / confirm_jog_straightening (src/boardproof/jog_straightening.py; GitHub issue 487).

Fixture: the ``simple_led`` board with pad uuids (tests/test_track_end_snaps.py) plus track nodes added through the
write layer, in the free strips above and below the parts (outline 136, 77.5 to 161, 97.5). A chain ends on a via at both
ends: KiCad words a free track end with the track's length, so it would read as another finding after the change. Every assertion on a position reads the raw (start)/(end) tokens back. kicad-cli runs
for real unless a test injects ``drc``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import jog_straightening as js
from boardproof import kicad_cli, track_edit, track_jogs, write_layer
from boardproof.track_bundles import report_track_bundles
from tests.test_orphan_footprints import _cli
from tests.test_track_end_snaps import _ends, _fill, _rule, board
from tests.test_track_jogs import arc, seg, via

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")

# V runs down to (140, 83); a 0.5 mm step at x 145; both outer ends are plain corners
V, S1, S2, S3, W = ((140, 78.5, 140, 83), (140, 83, 145, 83), (145, 83, 145.5, 83.5), (145.5, 83.5, 150, 83.5), (150, 83.5, 150, 78.5))
LOWER = 12.5  # dy of a second chain below the parts


def chain(net=1, dy=0.0, parts=(V, S1, S2, S3, W)) -> list[str]:
    ends = [via(parts[0][0], parts[0][1] + dy, net=net), via(parts[-1][2], parts[-1][3] + dy, net=net)]
    return [seg(x1, y1 + dy, x2, y2 + dy, net=net) for x1, y1, x2, y2 in parts] + ends


def lines(pcb: Path) -> list[tuple]:
    return sorted(tuple(sorted(e)) for e in _ends(pcb).values())


def propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return js.propose_jog_straightening(pcb, output_dir=tmp_path / "out", **kw)


def reason_of(pcb: Path, tmp_path: Path, **kw) -> str:
    """The reason of the one jog left alone; nothing may be proposed or written."""
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    found = propose(pcb, tmp_path, **kw)
    assert found["status"] == "nothing_to_do" and found["revision_token"] is None, found
    assert {p: p.read_bytes() for p in pcb.parent.iterdir()} == before and not (tmp_path / "out").exists()
    [row] = found["not_straightened"]
    assert row["net"] and row["layer"] == "F.Cu" and row["uuid"] and row["offset_mm"]
    return row["reason"]


def edit(pcb: Path, change) -> Path:
    root = write_layer.load(pcb)
    change(root)
    write_layer.save(root, pcb)
    return pcb


def rules(pcb: Path, net: str, constraint: str) -> None:
    text = f"(version 1)\n(rule r (condition \"A.NetName == '{net}'\") (constraint {constraint}))\n"
    pcb.with_suffix(".kicad_dru").write_text(text, encoding="utf-8")


def track(root, start: tuple) -> object:
    return next(n for n in root.children if not n.is_atom and n.name == "segment" and track_edit.xy(n, "start") == start)


CLEAN = {"violations": [], "unconnected_items": [], "ignored_checks": []}


def fake(*reports: dict):
    """A DRC seam: one report per call, the last one repeated."""
    calls: list[bool] = []

    def drc(pcb, refill_zones):
        calls.append(refill_zones)
        return {**CLEAN, **reports[min(len(calls), len(reports)) - 1]}

    return drc, calls


def finding(kind="clearance", x=1.0, uuid="u", severity="error") -> dict:
    return {"type": kind, "severity": severity, "description": kind, "items": [{"uuid": uuid, "description": "d", "pos": {"x": x, "y": 1.0}}]}


# --- the change ---------------------------------------------------------------------------------


def test_a_jog_goes_and_the_corner_moves_along_the_track_before_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    source = pcb.read_bytes()
    old = _ends(pcb)
    found = propose(pcb, tmp_path)
    assert found["status"] == "proposed" and found["not_straightened"] == [], found
    [row] = found["straightened"]
    assert row["corner"] == [140.0, 83.5] and row["offset_mm"] == 0.5 and len(row["removed"]) == 2
    assert not (tmp_path / "out").exists()
    done = js.confirm_jog_straightening(pcb, found["revision_token"])
    assert done["status"] == "straightened", done
    out = Path(done["output_pcb"])
    assert lines(out) == [((140.0, 78.5), (140.0, 83.5)), ((140.0, 83.5), (150.0, 83.5))]
    assert pcb.read_bytes() == source  # a new revision; the source stays
    assert set(_ends(out)) == set(old) - set(row["removed"])  # the uuids stay
    assert track_jogs.find_track_jogs(out)["summary"]["jog"] == 0
    assert "routed" not in json.dumps({k: v for k, v in done.items() if k != "note"}).lower()


def test_the_mirrored_corner_is_used_when_the_first_one_cannot_move(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(S1, S2, S3, W)))  # S1 starts on a via, which is not moved
    found = propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    done = js.confirm_jog_straightening(pcb, found["revision_token"])
    assert done["status"] == "straightened", done
    assert lines(Path(done["output_pcb"])) == [((140.0, 83.0), (150.0, 83.0)), ((150.0, 78.5), (150.0, 83.0))]


def test_a_diagonal_neighbour_is_shortened_or_extended_on_its_own_line(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=((137, 80, 140, 83), S1, S2, S3)))
    done = js.confirm_jog_straightening(pcb, propose(pcb, tmp_path)["revision_token"])
    assert lines(Path(done["output_pcb"])) == [((137.0, 80.0), (140.5, 83.5)), ((140.5, 83.5), (150.0, 83.5))], done


def test_several_jogs_go_in_one_batch_and_nets_limits_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(), *chain(net=3, dy=LOWER))
    assert len(propose(pcb, tmp_path, drc=fake({})[0])["straightened"]) == 2
    assert [r["net"] for r in propose(pcb, tmp_path, nets=["GND"], drc=fake({})[0])["straightened"]] == ["GND"]


def test_a_second_jog_that_shares_a_track_waits_for_the_next_run(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3, (150, 83.5, 150.4, 83.9), (150.4, 83.9, 155, 83.9))))
    found = propose(pcb, tmp_path)
    assert len(found["straightened"]) == 1 and len(found["not_straightened"]) == 1, found
    assert "shares a track" in found["not_straightened"][0]["reason"]
    out = Path(js.confirm_jog_straightening(pcb, found["revision_token"])["output_pcb"])
    again = js.propose_jog_straightening(out, output_dir=tmp_path / "out2", drc=fake({})[0])
    assert len(again["straightened"]) == 1 and again["not_straightened"] == [], again


# --- what is left alone -------------------------------------------------------------------------


@pytest.mark.parametrize("start", [(140.0, 78.5), (140.0, 83.0), (145.0, 83.0), (145.5, 83.5)])
def test_a_locked_track_of_the_jog_is_left_alone(tmp_path: Path, start) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    edit(pcb, lambda root: track(root, start).append(parse_string("(locked yes)")))
    assert "locked" in reason_of(pcb, tmp_path)


def test_a_group_member_is_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    uid = sorted(_ends(pcb))[1]
    edit(pcb, lambda root: root.append(parse_string(f'(group "g" (uuid "22222222-0000-4000-8000-000000000001") (members "{uid}"))')))
    assert "group" in reason_of(pcb, tmp_path)


def test_a_jog_beside_a_parallel_track_of_another_net_is_a_bundle(tmp_path: Path) -> None:
    assert "bundle" in reason_of(board(tmp_path, *chain(), seg(141, 84.3, 149, 84.3, net=3)), tmp_path)


def test_a_bundle_on_the_old_track_only_is_seen_too(tmp_path: Path) -> None:
    # GND lies 0.9 mm above S1, 1.4 mm from S3's line: in_bundle of the straight piece alone would miss it
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), seg(141, 82.1, 144, 82.1, net=3))
    row = next(f for f in track_jogs.find_track_jogs(pcb)["findings"] if f["kind"] == "jog")
    assert row["straight_piece"]["on_line_of"] == "third" and row["in_bundle"] is False, row
    assert "bundle" in reason_of(pcb, tmp_path)


def test_a_foreign_arc_beside_the_new_piece_leaves_the_bundle_state_unknown(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), arc((142, 84.2), (142.5, 84.3), (143, 84.2), net=3))
    found = propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do" and "not known" in found["not_straightened"][0]["reason"], found


def test_a_foreign_arc_beside_the_old_track_only_leaves_the_bundle_state_unknown_too(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), arc((141.3, 82.2), (142.5, 82.1), (143.7, 82.2), net=3))
    found = propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do" and "not known" in found["not_straightened"][0]["reason"], found


def test_a_track_the_bundle_report_cannot_read_gives_no_token(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), seg(141, 83.98, 149, 83.98, net=3))

    def no_net(root):
        node = track(root, (141.0, 83.98))
        node.children[:] = [c for c in node.children if c.is_atom or c.name != "net"]

    found = propose(edit(pcb, no_net), tmp_path)
    assert found["status"] == "incomplete" and "bundle" in found["reason"] and found["revision_token"] is None, found
    assert ["not decided" in r["reason"] for r in found["not_straightened"]] == [True]


@pytest.mark.parametrize("blocker,kept", [(via(142.5, 82.3, net=3), "third"), (via(147.5, 84.2, net=3), "first")])
def test_the_line_the_finder_measured_as_the_better_one_is_tried_first(tmp_path: Path, blocker, kept) -> None:
    pcb = board(tmp_path, *chain(), blocker)
    row = next(f for f in track_jogs.find_track_jogs(pcb)["findings"] if f["kind"] == "jog")
    assert row["straight_piece"]["on_line_of"] == kept, row
    [done] = propose(pcb, tmp_path, drc=fake({})[0])["straightened"]
    assert done["corner"] == {"third": [140.0, 83.5], "first": [150.0, 83.0]}[kept]


# GND beside the third track's line only, where neither S1 nor S3 runs next to it
BESIDE_THIRD = (seg(140.5, 84.4, 144.8, 84.4, net=3), via(140.5, 84.4, net=3), via(144.8, 84.4, net=3))


def test_the_line_laid_never_makes_a_new_bundle(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(), *BESIDE_THIRD)
    row = next(f for f in track_jogs.find_track_jogs(pcb)["findings"] if f["kind"] == "jog")
    assert row["straight_piece"]["on_line_of"] == "first" and report_track_bundles(pcb)["bundles"] == []
    done = js.confirm_jog_straightening(pcb, propose(pcb, tmp_path)["revision_token"])
    assert done["status"] == "straightened" and report_track_bundles(done["output_pcb"])["bundles"] == [], done


def test_a_jog_whose_only_possible_line_makes_a_bundle_is_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), *BESIDE_THIRD)
    assert "bundle" in reason_of(pcb, tmp_path)


def _rename(pcb: Path, names: dict[int, str]) -> Path:
    def change(root):
        def walk(node):
            for c in node.children:
                if c.is_atom:
                    continue
                if c.name == "net" and c.values and len(c.values) == 2 and int(c.values[0]) in names:
                    c.children[1].value = names[int(c.values[0])]
                walk(c)
        walk(root)

    return edit(pcb, change)


@pytest.mark.parametrize("mine,other,held", [
    ("USB_P", "USB_N", True), ("D+", "D-", True), ("usb_dp", "usb_dn", True), ("TX_N1", "TX_P1", True),
    ("USB_P", "OTHER", False), ("VCC", "GND", False),
])
def test_half_of_a_differential_pair_is_left_alone_only_with_its_partner_on_the_board(tmp_path: Path, mine, other, held) -> None:
    assert (js.pair_partner(mine, {mine, other}) == (other if held else None))


def test_a_jog_on_a_pair_net_is_left_alone(tmp_path: Path) -> None:
    pcb = _rename(board(tmp_path, *chain(parts=(V, S1, S2, S3))), {1: "USB_P", 3: "USB_N"})
    assert "differential pair" in reason_of(pcb, tmp_path)


def test_a_pair_partner_that_is_only_on_pads_is_seen_in_the_kicad_10_form(tmp_path: Path) -> None:
    pcb = _rename(board(tmp_path, *chain(parts=(V, S1, S2, S3))), {1: "USB_P", 3: "USB_N"})
    subprocess.run(["kicad-cli", "pcb", "upgrade", "--force", str(pcb)], check=True, capture_output=True, timeout=120)
    assert not [n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "net"]  # no net table
    assert "differential pair" in reason_of(pcb, tmp_path)
    assert "status" in propose(pcb, tmp_path, protect_nets=["USB_N"]) and propose(pcb, tmp_path, protect_nets=["USB_N"])["status"] != "error"


def test_an_unreadable_rules_file_blocks(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    rules(pcb, "GND", "length (max 90mm")
    found = propose(pcb, tmp_path)
    assert found["status"] == "blocked" and ".kicad_dru" in found["reason"] and found["revision_token"] is None, found
    assert ["not decided" in r["reason"] for r in found["not_straightened"]] == [True]


def test_protect_nets_leaves_a_net_alone_and_refuses_an_unknown_name(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    assert "protect_nets" in reason_of(pcb, tmp_path, protect_nets=["VCC"])
    found = propose(pcb, tmp_path, protect_nets=["VCCC"])
    assert found["status"] == "error" and "VCCC" in found["reason"], found


@pytest.mark.parametrize("kind", ["length (max 90mm)", "skew (max 1mm)"])
def test_a_net_under_a_length_or_skew_rule_is_left_alone(tmp_path: Path, kind) -> None:
    pcb = board(tmp_path, *chain())
    rules(pcb, "VCC", kind)
    assert "rule" in reason_of(pcb, tmp_path)


def test_a_length_rule_of_another_net_does_not_stop_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    rules(pcb, "GND", "length (max 90mm)")
    assert propose(pcb, tmp_path)["status"] == "proposed"  # straight_piece is unknown here: the real rules decide


def test_a_net_class_with_a_tuning_profile_is_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    for cls in data["net_settings"]["classes"]:
        cls["tuning_profile"] = "p1"
    write_layer.save_project(data, pro)
    assert "tuning profile" in reason_of(pcb, tmp_path)


def test_an_arc_at_the_outer_corner_is_not_moved(tmp_path: Path) -> None:
    pcb = board(tmp_path, arc((138, 81), (139.41, 81.59), (140, 83)), *chain(parts=(S1, S2, S3))[:-2], via(150, 83.5))
    found = propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do" and "arc" in found["not_straightened"][0]["reason"], found
    assert found["incomplete_reasons"]


def test_a_jog_between_two_vias_has_no_corner_to_move(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(S1, S2, S3)))
    assert "via" in reason_of(pcb, tmp_path)


def test_other_copper_of_the_net_on_the_removed_tracks_is_left_alone(tmp_path: Path) -> None:
    # a T: a branch ends on the middle of S1 without a shared end, so find_track_jogs does not see it as a joint
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), seg(142.5, 83, 142.5, 80))
    assert "touches" in reason_of(pcb, tmp_path)
    pcb = board(tmp_path / "v", *chain(parts=(V, S1, S2, S3)), via(142.5, 83.0))
    assert "touches" in reason_of(pcb, tmp_path / "v")


def test_a_pad_with_the_uuid_of_a_removed_track_still_counts(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    own = track_edit.uuid(track(write_layer.load(pcb), S1[:2]))
    pad = (f'(footprint "x" (layer "F.Cu") (at 142.5 82.6) (uuid "00000000-0000-4000-8000-0000000000f1") (property "Reference" "X1" (at 0 0 0) (layer "F.Fab"))'
           f' (pad "1" smd circle (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "VCC") (uuid "{own}")))')
    edit(pcb, lambda root: root.append(parse_string(pad)))
    assert "touches the piece that would go: pad X1 pad 1" in reason_of(pcb, tmp_path)


def test_copper_that_touches_only_the_edge_of_a_removed_track_counts(tmp_path: Path) -> None:
    # 0.4 mm from S1's centre line: the via's 0.3 mm alone does not reach it, with half the track width it does
    assert "touches" in reason_of(board(tmp_path, *chain(parts=(V, S1, S2, S3)), via(142.5, 82.6)), tmp_path)


SHORT = ((138, 81.6, 140, 83), (140, 83, 140.1, 83), (140.1, 83, 141, 83.9))  # the corner lands past S3's near end


def test_copper_on_the_part_a_shortened_third_track_gives_up_counts(tmp_path: Path) -> None:
    parts = (*SHORT, (141, 83.9, 146, 83.9))
    clear = propose(board(tmp_path / "ok", *chain(parts=parts)), tmp_path / "ok", drc=fake({})[0])
    assert clear["status"] == "proposed" and clear["straightened"][0]["corner"][0] > 141.2, clear
    assert "touches" in reason_of(board(tmp_path, *chain(parts=parts), via(141.12, 84.32)), tmp_path)


def test_a_corner_past_the_far_end_of_the_third_track_is_left_alone(tmp_path: Path) -> None:
    assert "other end" in reason_of(board(tmp_path, *chain(parts=(*SHORT, (141, 83.9, 141.2, 83.9)))), tmp_path)


def test_a_branch_on_the_first_track_leaves_the_mirrored_form_which_keeps_that_track(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(), seg(142.5, 83, 142.5, 80), via(142.5, 80))
    done = js.confirm_jog_straightening(pcb, propose(pcb, tmp_path)["revision_token"])
    assert done["status"] == "straightened" and done["drc_before"]["unconnected"] == done["drc_after"]["unconnected"], done
    assert ((140.0, 83.0), (150.0, 83.0)) in lines(Path(done["output_pcb"]))


def test_a_branch_on_the_part_a_shortened_track_gives_up_is_left_alone(tmp_path: Path) -> None:
    # V comes from below, so the corner moves back along it from (140, 91) to (140, 91.5); W is missing, so no mirror
    parts = ((140, 96, 140, 91), (140, 91, 145, 91), (145, 91, 145.5, 91.5), (145.5, 91.5, 150, 91.5))
    assert propose(board(tmp_path / "ok", *chain(parts=parts)), tmp_path / "ok")["status"] == "proposed"
    pcb = board(tmp_path, *chain(parts=parts), seg(140, 91.3, 137, 91.3))
    assert "touches" in reason_of(pcb, tmp_path)


def test_a_corner_that_would_run_past_the_other_end_of_its_track_is_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=((140, 83.3, 140, 83), S1, S2, S3)))
    assert "other end" in reason_of(pcb, tmp_path)


@pytest.mark.parametrize("before,word", [((136.6, 82.4, 140, 83), "too flat"), ((137, 83, 140, 83), "parallel")])
def test_a_neighbour_that_meets_the_straight_line_flat_or_never_is_left_alone(tmp_path: Path, before, word) -> None:
    assert word in reason_of(board(tmp_path, *chain(parts=(before, S1, S2, S3))), tmp_path)


def test_a_third_track_end_at_the_outer_corner_fails_the_hit_count(tmp_path: Path) -> None:
    assert "3 end(s)" in reason_of(board(tmp_path, *chain(parts=(V, S1, S2, S3)), seg(140, 83, 137, 83)), tmp_path)


def test_tracks_of_different_width_are_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    edit(pcb, lambda root: write_layer.set_number(track(root, (145.0, 83.0)).find("width"), 0, 0.4))
    assert "width" in reason_of(pcb, tmp_path)


def test_ends_that_miss_by_less_than_the_finder_sees_fail_the_hit_count(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(*V), seg(*S1), seg(145.00004, 83, 145.5, 83.5), seg(*S3))
    reason = reason_of(pcb, tmp_path)
    assert "1 end" in reason and "propose_track_end_snaps" in reason


def test_a_hook_is_not_a_jog(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145, 80.6), seg(145, 80.6, 141, 80.6))
    found = propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do" and found["not_straightened"] == [], found


# --- clearance and DRC --------------------------------------------------------------------------


def test_a_blocked_straight_piece_is_listed_with_its_blocker_and_distance(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), via(142.5, 83.9, net=3), via(147.5, 82.6, net=3))
    reason = reason_of(pcb, tmp_path)
    assert "blocked" in reason and "GND" in reason and "mm" in reason


def test_a_jog_the_copper_check_names_is_taken_out_and_the_other_stays(tmp_path: Path) -> None:
    # V comes from the right, so the new corner lies left of the piece straight_piece measures, near the via
    pcb = board(tmp_path, *chain(parts=((143, 80, 140, 83), S1, S2, S3)), via(138.9, 83.5, net=3), *chain(net=3, dy=LOWER))
    found = propose(pcb, tmp_path)
    assert [r["net"] for r in found["straightened"]] == ["GND"], found
    [row] = found["not_straightened"]
    assert row["net"] == "VCC" and "GND" in row["reason"] and "required" in row["reason"]
    assert js.confirm_jog_straightening(pcb, found["revision_token"])["status"] == "straightened"


def test_a_track_keepout_is_found_by_the_real_drc_and_only_that_jog_is_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), *chain(net=3, dy=LOWER))
    zone = ('(zone (net 0) (net_name "") (layers "F.Cu") (uuid "33333333-0000-4000-8000-000000000001") (hatch edge 0.5) '
            "(connect_pads (clearance 0)) (min_thickness 0.25) "
            "(keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed)) "
            "(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
            "(polygon (pts (xy 141 83.4) (xy 143 83.4) (xy 143 84) (xy 141 84))))")
    edit(pcb, lambda root: root.append(parse_string(zone)))
    found = propose(pcb, tmp_path)
    assert [r["net"] for r in found["straightened"]] == ["GND"], found
    [row] = found["not_straightened"]
    assert row["net"] == "VCC" and "items_not_allowed" in row["reason"], row


def test_a_row_that_depends_on_a_rule_takes_the_jog_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def copper(pcb, uuids):
        row = {"kind": "clearance", "distance_mm": 0.2, "required_mm": 0.3, "source": "s", "reason": "a custom rule may hold",
               "changed": {"uuid": uuids[0]}, "other": {"kind": "track", "owner": None, "net": "GND"}}
        return {"status": "complete", "summary": {"violations": 0, "rule_dependent": 1}, "violations": [], "rule_dependent": [row]}

    monkeypatch.setattr(js, "check_changed_copper", copper)
    assert "custom rule may hold" in reason_of(board(tmp_path, *chain()), tmp_path, drc=fake({})[0])


def test_the_drc_rounds_are_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(js, "MAX_DRC_ROUNDS", 0)
    found = propose(board(tmp_path, *chain()), tmp_path, drc=fake({})[0])
    assert found["status"] == "refused" and "rounds" in found["reason"] and found["revision_token"] is None, found


def test_a_new_finding_that_names_no_jog_refuses_the_whole_proposal(tmp_path: Path) -> None:
    drc, calls = fake({}, {"violations": [finding()]})
    found = propose(board(tmp_path, *chain()), tmp_path, drc=drc)
    assert found["status"] == "refused" and found["revision_token"] is None and "clearance" in found["reason"], found
    assert calls == [False, False]  # the stored fill, never a refill


@pytest.mark.parametrize("severity", ["error", "warning"])
def test_a_new_finding_does_not_hide_behind_one_that_went_away(tmp_path: Path, severity) -> None:
    drc, _ = fake({"violations": [finding(x=1.0, severity=severity)]}, {"violations": [finding(x=2.0, severity=severity)]})
    assert propose(board(tmp_path, *chain()), tmp_path, drc=drc)["status"] == "refused"


@pytest.mark.parametrize("before,after", [(0, 1), (1, 0)])
def test_another_number_of_unconnected_pairs_on_a_net_is_not_kept(tmp_path: Path, before, after) -> None:
    pcb = board(tmp_path, *chain())
    a, b = [u for u, e in _ends(pcb).items() if (140.0, 78.5) in e or (150.0, 78.5) in e]
    pair = {"items": [{"uuid": a}, {"uuid": b}]}
    drc, _ = fake({"unconnected_items": [pair] * before}, {"unconnected_items": [pair] * after})
    found = propose(pcb, tmp_path, drc=drc)
    assert found["status"] == "nothing_to_do" and "unconnected" in found["not_straightened"][0]["reason"], found


def _raising(pcb, refill_zones):
    raise subprocess.TimeoutExpired("kicad-cli", 900)


@pytest.mark.parametrize("drc", [
    _raising,
    lambda p, refill_zones: {"unconnected_items": [], "ignored_checks": []},
    lambda p, refill_zones: {"violations": [], "ignored_checks": []},
    lambda p, refill_zones: {"violations": [], "unconnected_items": []},
    *[lambda p, refill_zones, k=k: {**CLEAN, "ignored_checks": [{"key": k}]}
      for k in ("clearance", "unconnected_items", "items_not_allowed", "solder_mask_bridge", "creepage", "track_segment_length", "new_in_kicad_11")],
    lambda p, refill_zones: {**CLEAN, "ignored_checks": ["?"]},
    lambda p, refill_zones: {**CLEAN, "violations": [finding("items_not_allowed", x=float(i)) for i in range(199)]},
    lambda p, refill_zones: {**CLEAN, "violations": [finding(x=float(i)) for i in range(499)]},
])
def test_a_check_that_did_not_run_gives_no_token(tmp_path: Path, drc) -> None:
    found = propose(board(tmp_path, *chain()), tmp_path, drc=drc)
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    [row] = found["not_straightened"]  # the jog itself is still listed
    assert "not decided" in row["reason"] and found["straightened"] == []


def test_a_real_board_whose_project_ignores_a_check_the_change_can_break_gives_no_token(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"].setdefault("rule_severities", {})["solder_mask_bridge"] = "ignore"
    write_layer.save_project(data, pro)
    found = propose(pcb, tmp_path)
    assert found["status"] == "incomplete" and "solder_mask_bridge" in found["reason"], found


def test_a_capped_list_of_the_real_drc_gives_no_token(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    zone = ('(zone (net 0) (net_name "") (layers "B.Cu") (uuid "33333333-0000-4000-8000-000000000002") (hatch edge 0.5) '
            "(connect_pads (clearance 0)) (min_thickness 0.25) "
            "(keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed)) "
            "(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 138 91) (xy 160 91) (xy 160 97) (xy 138 97))))")
    tracks = [seg(139 + 0.4 * (i % 50), 91.5 + i // 50, 139.2 + 0.4 * (i % 50), 91.5 + i // 50, layer="B.Cu", net=3) for i in range(230)]
    edit(pcb, lambda root: [root.append(parse_string(t)) for t in (zone, *tracks)])
    found = propose(pcb, tmp_path)
    assert found["status"] == "incomplete" and "items_not_allowed" in found["reason"] and found["revision_token"] is None, found


def test_when_no_token_can_be_issued_the_jogs_are_still_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_hash(*_a, **_k):
        raise js.checkpoint.Refused("no hash")

    monkeypatch.setattr(js._PENDING, "issue", no_hash)
    found = propose(board(tmp_path, *chain()), tmp_path, drc=fake({})[0])
    assert found["status"] == "incomplete" and "not decided" in found["not_straightened"][0]["reason"], found


def test_an_output_dir_inside_the_project_or_not_empty_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    found = js.propose_jog_straightening(pcb, output_dir=pcb.parent / "new", drc=fake({})[0])
    assert found["status"] == "error" and "inside the source project" in found["reason"], found
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    (tmp_path / "out" / "kept").mkdir(parents=True)
    done = js.confirm_jog_straightening(pcb, token, drc=fake({})[0])
    assert done["status"] == "error" and "not empty" in done["reason"], done


def test_without_the_boards_project_file_nothing_is_proposed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    pcb.with_suffix(".kicad_pro").unlink()
    found = propose(pcb, tmp_path)
    assert found["revision_token"] is None and found["status"] in ("incomplete", "blocked", "error"), found


# --- confirm ------------------------------------------------------------------------------------


def _refused_at_confirm(pcb: Path, tmp_path: Path, **kw) -> dict:
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    done = js.confirm_jog_straightening(pcb, token, **kw)
    assert done["status"] != "straightened" and done.get("ok") is False and done.get("code") == "write_not_verified", done
    assert not (tmp_path / "out" / pcb.name).exists()
    assert {p: p.read_bytes() for p in pcb.parent.iterdir()} == before
    return done


@pytest.mark.parametrize("report", [
    {"violations": [finding()]}, {"violations": None}, {"unconnected_items": None}, {"ignored_checks": [{"key": "clearance"}]},
])
def test_confirm_keeps_nothing_when_the_stored_file_is_worse_or_not_checked(tmp_path: Path, report) -> None:
    drc, calls = fake(report)
    assert "rules_digest" not in str(_refused_at_confirm(board(tmp_path, *chain()), tmp_path, drc=drc)) and calls == [False]


def test_confirm_is_incomplete_and_keeps_nothing_when_kicad_cut_a_list(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    for severity in ("error", "warning"):
        many = [finding("items_not_allowed", x=float(i)) | {"severity": severity} for i in range(199)]
        done = js.confirm_jog_straightening(pcb, token, drc=fake({"violations": many})[0])
        assert done["status"] == "incomplete" and "stops listing items_not_allowed at 199" in done["reason"], done
        assert not (tmp_path / "out" / pcb.name).exists() and {p: p.read_bytes() for p in pcb.parent.iterdir()} == before


def test_confirm_keeps_nothing_when_the_two_runs_used_other_rules(tmp_path: Path) -> None:
    drc = fake({"ignored_checks": [{"key": "silk_overlap"}]})[0]
    assert "rules_digest" in str(_refused_at_confirm(board(tmp_path, *chain()), tmp_path, drc=drc))


def test_confirm_keeps_nothing_when_the_drc_cannot_run(tmp_path: Path) -> None:
    assert "could not run" in str(_refused_at_confirm(board(tmp_path, *chain()), tmp_path, drc=_raising))


def test_confirm_keeps_nothing_when_the_number_of_unconnected_pairs_changes(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    a, b = [u for u, e in _ends(pcb).items() if (140.0, 78.5) in e or (150.0, 78.5) in e]
    drc = fake({"unconnected_items": [{"items": [{"uuid": a}, {"uuid": b}]}]})[0]
    assert "unconnected" in str(_refused_at_confirm(pcb, tmp_path, drc=drc))


@pytest.mark.parametrize("copper", [
    {"status": "complete", "summary": {"violations": 1, "rule_dependent": 0}},
    {"status": "complete", "summary": {"violations": 0, "rule_dependent": 1}},
    {"status": "incomplete", "summary": {"violations": 0, "rule_dependent": 0}},
    {"status": "error", "reason": "x"},
])
def test_confirm_keeps_nothing_when_the_copper_check_is_not_clean(tmp_path: Path, monkeypatch, copper) -> None:
    pcb = board(tmp_path, *chain())
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    monkeypatch.setattr(js, "check_changed_copper", lambda pcb, uuids: {"violations": [], "rule_dependent": [], **copper})
    done = js.confirm_jog_straightening(pcb, token, drc=fake({})[0])
    assert done.get("ok") is False and done.get("code") == "write_not_verified", done
    assert not (tmp_path / "out" / pcb.name).exists()


@pytest.mark.parametrize("what", ["move", "keep_removed", "other"])
def test_confirm_self_check_fires_on_a_corrupted_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what) -> None:
    real = track_edit._apply

    def corrupt(root, plan):
        if what == "keep_removed":
            plan = {**plan, "remove": plan["remove"][1:]}
        real(root, plan)
        gone = {u for u, _t, _p in plan["moves"]}
        nodes = [n for n in root.children if not n.is_atom and n.name == "segment"]
        pick = {"move": lambda n: track_edit.uuid(n) in gone, "other": lambda n: track_edit.uuid(n) not in gone}.get(what)
        if pick:
            write_layer.set_number(next(n for n in nodes if pick(n)).find("start"), 0, 1.0)

    pcb = board(tmp_path, *chain())
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    monkeypatch.setattr(track_edit, "_apply", corrupt)
    done = js.confirm_jog_straightening(pcb, token, drc=fake({})[0])
    assert done.get("ok") is False and done.get("code") == "write_not_verified" and "after reload" in str(done), done
    assert not (tmp_path / "out" / pcb.name).exists()


def test_confirm_refuses_a_changed_board_and_a_spent_token(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    drc = fake({})[0]
    token = propose(pcb, tmp_path, drc=drc)["revision_token"]
    assert js.confirm_jog_straightening(pcb, token, drc=drc)["status"] == "straightened"
    assert "no longer holds the proposal" in js.confirm_jog_straightening(pcb, token, drc=drc)["reason"]
    token = js.propose_jog_straightening(pcb, output_dir=tmp_path / "out2", drc=drc)["revision_token"]
    edit(pcb, lambda root: root.append(parse_string(seg(100, 100, 101, 100))))
    done = js.confirm_jog_straightening(pcb, token)
    assert done["status"] != "straightened" and "changed" in str(done), done
    assert not (tmp_path / "out2").exists()


@pytest.mark.parametrize("kw", [{"jog_max_mm": 0}, {"jog_max_mm": 11}, {"nets": []}, {"nets": "VCC"}, {"protect_nets": "VCC"}])
def test_bad_parameters_are_an_error(tmp_path: Path, kw) -> None:
    found = propose(board(tmp_path, *chain()), tmp_path, **kw)
    assert found["status"] == "error" and found["revision_token"] is None, found


def test_the_new_board_has_no_finding_the_old_one_lacks_by_an_own_drc_run(tmp_path: Path) -> None:
    """Independent of the tool's own comparison: kicad-cli on the source and on the kept revision."""
    pcb = board(tmp_path, *chain(), *chain(net=3, dy=LOWER))
    done = js.confirm_jog_straightening(pcb, propose(pcb, tmp_path)["revision_token"])
    a, b = kicad_cli.run_drc(pcb), kicad_cli.run_drc(Path(done["output_pcb"]))
    assert len(b["unconnected_items"]) == len(a["unconnected_items"])
    assert sorted(v["type"] for v in b["violations"]) == sorted(v["type"] for v in a["violations"])


# --- issue 725: custom rules and stored fills -------------------------------------------------------


@pytest.mark.parametrize("custom", [False, True])
def test_a_stored_fill_of_another_net_is_named_as_that_and_never_counts_as_free(tmp_path: Path, custom: bool) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), _fill(141, 82, 149, 85))
    if custom:
        _rule(pcb, "A.Reference == 'TP*'")
    [found] = [f for f in track_jogs.find_track_jogs(pcb)["findings"] if f["kind"] == "jog"]
    piece = found["straight_piece"]
    assert piece["status"] == "unknown" and piece["meets_clearance"] is None and piece["refill_nets"] == ["GND"], piece
    assert any("refill" in r for r in piece["reasons"]), piece
    reason = reason_of(pcb, tmp_path)
    assert "which this tool does not do" in reason  # left alone before anything is tried
    assert "refill" in reason and "GND" in reason and "blocked" not in reason and "None mm" not in reason


def test_a_blocker_under_a_custom_rule_names_the_rule_and_no_none(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), via(142.5, 83.5, net=3), via(147.5, 83, net=3))
    _rule(pcb, "A.Reference == 'TP*'")
    reason = reason_of(pcb, tmp_path)
    assert "blocked" in reason and "custom rule" in reason and "'tp_probe'" in reason and "None" not in reason, reason


def test_the_joints_of_the_edit_are_in_the_proposal_and_the_confirm_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 780: the call is wired with this edit's own plan (what counts as a joint: tests/test_collinear_joints.py)."""
    monkeypatch.setattr(js.te, "joints_left", lambda src, plan, tree: {"of": [src.name, len(plan["remove"])]})
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    found = propose(pcb, tmp_path)
    assert found["collinear_joints"] == {"of": [pcb.name, 2]}, found
    assert js.confirm_jog_straightening(pcb, found["revision_token"])["collinear_joints"] == found["collinear_joints"]
