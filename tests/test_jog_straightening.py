"""propose_jog_straightening / confirm_jog_straightening (src/boardproof/jog_straightening.py; GitHub issue 487).

Fixture: the ``simple_led`` board with pad uuids (tests/test_track_end_snaps.py) plus track nodes added through the
write layer, in the free strips above and below the parts (outline 136, 77.5 to 161, 97.5). A chain ends on a via at both
ends: KiCad words a free track end with the track's length, so it would read as another finding after the change. Every assertion on a position reads the raw (start)/(end) tokens back. kicad-cli runs
for real unless a test injects ``drc``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import jog_straightening as js
from boardproof import track_edit, write_layer
from tests.test_orphan_footprints import _cli
from tests.test_track_end_snaps import _ends, board
from tests.test_track_jogs import arc, seg, via

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")

# V runs down to (140, 83); a 0.5 mm step at x 145; both outer ends are plain corners
V, S1, S2, S3, W = ((140, 78.5, 140, 83), (140, 83, 145, 83), (145, 83, 145.5, 83.5), (145.5, 83.5, 150, 83.5), (150, 83.5, 150, 78.5))
LOWER = 12.5  # dy of a second chain below the parts


def chain(net=1, dy=0.0, parts=(V, S1, S2, S3, W)) -> list[str]:
    ends = [via(parts[0][0], parts[0][1] + dy, net=net), via(parts[-1][2], parts[-1][3] + dy, net=net)]
    return [seg(x1, y1 + dy, x2, y2 + dy, net=net) for x1, y1, x2, y2 in parts] + ends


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


# --- what is left alone -------------------------------------------------------------------------


def test_a_group_member_is_left_alone(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)))
    uid = sorted(_ends(pcb))[1]
    edit(pcb, lambda root: root.append(parse_string(f'(group "g" (uuid "22222222-0000-4000-8000-000000000001") (members "{uid}"))')))
    assert "group" in reason_of(pcb, tmp_path)


def test_a_jog_beside_a_parallel_track_of_another_net_is_a_bundle(tmp_path: Path) -> None:
    assert "bundle" in reason_of(board(tmp_path, *chain(), seg(141, 84.3, 149, 84.3, net=3)), tmp_path)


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


@pytest.mark.parametrize("mine,other,held", [
    ("USB_P", "USB_N", True), ("D+", "D-", True), ("usb_dp", "usb_dn", True), ("TX_N1", "TX_P1", True),
    ("USB_P", "OTHER", False), ("VCC", "GND", False),
])
def test_half_of_a_differential_pair_is_left_alone_only_with_its_partner_on_the_board(tmp_path: Path, mine, other, held) -> None:
    assert (js.pair_partner(mine, {mine, other}) == (other if held else None))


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


@pytest.mark.parametrize("kind", ["skew (max 1mm)"])
def test_a_net_under_a_length_or_skew_rule_is_left_alone(tmp_path: Path, kind) -> None:
    pcb = board(tmp_path, *chain())
    rules(pcb, "VCC", kind)
    assert "rule" in reason_of(pcb, tmp_path)


@pytest.mark.parametrize("before,word", [((136.6, 82.4, 140, 83), "too flat")])
def test_a_neighbour_that_meets_the_straight_line_flat_or_never_is_left_alone(tmp_path: Path, before, word) -> None:
    assert word in reason_of(board(tmp_path, *chain(parts=(before, S1, S2, S3))), tmp_path)


# --- clearance and DRC --------------------------------------------------------------------------


def test_a_blocked_straight_piece_is_listed_with_its_blocker_and_distance(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(parts=(V, S1, S2, S3)), via(142.5, 83.9, net=3), via(147.5, 82.6, net=3))
    reason = reason_of(pcb, tmp_path)
    assert "blocked" in reason and "GND" in reason and "mm" in reason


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


@pytest.mark.parametrize("before,after", [(1, 0)])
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


def test_without_the_boards_project_file_nothing_is_proposed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    pcb.with_suffix(".kicad_pro").unlink()
    found = propose(pcb, tmp_path)
    assert found["revision_token"] is None and found["status"] in ("incomplete", "blocked", "error"), found


def _refused_at_confirm(pcb: Path, tmp_path: Path, **kw) -> dict:
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    done = js.confirm_jog_straightening(pcb, token, **kw)
    assert done["status"] != "straightened" and done.get("ok") is False and done.get("code") == "write_not_verified", done
    assert not (tmp_path / "out" / pcb.name).exists()
    assert {p: p.read_bytes() for p in pcb.parent.iterdir()} == before
    return done


# --- confirm ------------------------------------------------------------------------------------


def test_confirm_is_incomplete_and_keeps_nothing_when_kicad_cut_a_list(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain())
    token = propose(pcb, tmp_path, drc=fake({})[0])["revision_token"]
    before = {p: p.read_bytes() for p in pcb.parent.iterdir()}
    for severity in ("error", "warning"):
        many = [finding("items_not_allowed", x=float(i)) | {"severity": severity} for i in range(199)]
        done = js.confirm_jog_straightening(pcb, token, drc=fake({"violations": many})[0])
        assert done["status"] == "incomplete" and "stops listing items_not_allowed at 199" in done["reason"], done
        assert not (tmp_path / "out" / pcb.name).exists() and {p: p.read_bytes() for p in pcb.parent.iterdir()} == before


def test_confirm_keeps_nothing_when_the_drc_cannot_run(tmp_path: Path) -> None:
    assert "could not run" in str(_refused_at_confirm(board(tmp_path, *chain()), tmp_path, drc=_raising))


@pytest.mark.parametrize("copper", [
    {"status": "complete", "summary": {"violations": 1, "rule_dependent": 0}},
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
