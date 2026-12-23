"""Quick copper check of the changed items (src/boardproof/changed_copper.py; GitHub issue 382).

Boards are pic_programmer copies changed through the write layer's low-level API (hard rule 1); the
expected figures are worked out from the raw tokens the test reads itself (hard rule 2).
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from boardproof import board_rules, changed_copper as cc, raw_geometry, write_layer


def _board(kicad_demo) -> Path:
    return kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"


def _nodes(root, name):
    return [c for c in root.children if not c.is_atom and c.name == name]


def _xy(node, name):
    child = node.find(name)
    return float(child.values[0]), float(child.values[1])


def _pick_two_vias(root):
    table = raw_geometry.net_table(root)
    vias = _nodes(root, "via")
    a = vias[0]
    b = next(v for v in vias if raw_geometry.net_name(v, table) != raw_geometry.net_name(a, table))
    return a, b, table


def _move_via(pcb: Path, via_uuid: str, to: tuple[float, float]) -> None:
    root = write_layer.load(pcb)
    via = next(v for v in _nodes(root, "via") if raw_geometry.direct_uuid(v) == via_uuid)
    at = via.find("at")
    write_layer.set_number(at, 0, to[0])
    write_layer.set_number(at, 1, to[1])
    write_layer.save(root, pcb)


def test_a_via_moved_next_to_a_foreign_via_is_flagged_with_the_class_clearance(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    root = write_layer.load(pcb)
    a, b, table = _pick_two_vias(root)
    ua = raw_geometry.direct_uuid(a)
    bx, by = _xy(b, "at")
    ra = float(a.find("size").values[0]) / 2
    rb = float(b.find("size").values[0]) / 2
    data = board_rules._read_project(pcb.with_suffix(".kicad_pro"))
    need = max(board_rules._net_value(data, raw_geometry.net_name(n, table), "clearance")[0] for n in (a, b))
    gap = need / 2  # half the class clearance: a violation on every layer both span
    _move_via(pcb, ua, (bx + ra + rb + gap, by))

    out = cc.check_changed_copper(pcb, uuids=[ua])

    hits = [v for v in out["violations"] if v["kind"] == "clearance" and v["other"]["uuid"] == raw_geometry.direct_uuid(b)]
    assert hits, out
    assert math.isclose(hits[0]["distance_mm"], gap, abs_tol=1e-3)
    assert math.isclose(hits[0]["required_mm"], need, abs_tol=1e-6)
    assert out["gate"] == "not_a_gate" and "verify_board" in out["note"]


def test_the_unchanged_board_has_no_violation_for_a_via(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    a, _b, _t = _pick_two_vias(write_layer.load(pcb))
    out = cc.check_changed_copper(pcb, uuids=[raw_geometry.direct_uuid(a)])
    assert out["status"] in ("complete", "incomplete") and out["violations"] == [], out


def test_an_unknown_uuid_is_an_error_never_skipped(kicad_demo) -> None:
    out = cc.check_changed_copper(_board(kicad_demo), uuids=["00000000-0000-4000-8000-00000000dead"])
    assert out["status"] == "error" and "not found" in out["reason"]


def test_a_confirm_result_names_the_changed_items_and_removed_ones_are_ignored(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    a, _b, _t = _pick_two_vias(write_layer.load(pcb))
    ua = raw_geometry.direct_uuid(a)
    out = cc.check_changed_copper(pcb, confirm_result={"status": "edited", "moved": [{"uuid": ua}], "removed": [{"uuid": "gone"}]})
    assert out["summary"]["changed_items"] == 1, out


def _write_dru(pcb: Path, text: str) -> None:
    write_layer.save_bytes(text.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)


def test_a_conditioned_custom_rule_that_may_apply_makes_the_pair_rule_dependent(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    root = write_layer.load(pcb)
    a, b, table = _pick_two_vias(root)
    ua = raw_geometry.direct_uuid(a)
    bx, by = _xy(b, "at")
    ra = float(a.find("size").values[0]) / 2
    rb = float(b.find("size").values[0]) / 2
    data = board_rules._read_project(pcb.with_suffix(".kicad_pro"))
    need = max(board_rules._net_value(data, raw_geometry.net_name(n, table), "clearance")[0] for n in (a, b))
    _move_via(pcb, ua, (bx + ra + rb + need + 0.05, by))  # clear of the class value
    # a condition on item type is not modelled: the rule may hold, so 2 mm may be required
    _write_dru(pcb, "(version 1)\n(rule big (constraint clearance (min 2mm)) (condition \"A.Type == 'Via'\"))\n")

    out = cc.check_changed_copper(pcb, uuids=[ua])

    rows = [r for r in out["rule_dependent"] if r["other"]["uuid"] == raw_geometry.direct_uuid(b)]
    assert rows and not [v for v in out["violations"] if v["other"]["uuid"] == raw_geometry.direct_uuid(b)], out
    assert rows[0]["required_mm"] == 2.0


def test_a_rule_whose_condition_is_false_for_the_nets_does_not_apply(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    a, _b, _t = _pick_two_vias(write_layer.load(pcb))
    _write_dru(pcb, "(version 1)\n(rule big (constraint clearance (min 2mm)) (condition \"A.NetName == 'no_such_net'\"))\n")
    out = cc.check_changed_copper(pcb, uuids=[raw_geometry.direct_uuid(a)])
    assert out["rule_dependent"] == [] and out["violations"] == [], out


def test_an_unreadable_rules_file_makes_the_result_incomplete(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    a, _b, _t = _pick_two_vias(write_layer.load(pcb))
    _write_dru(pcb, "(rule broken (constraint clearance (min 2)))\n")
    out = cc.check_changed_copper(pcb, uuids=[raw_geometry.direct_uuid(a)])
    assert out["status"] == "incomplete" and any("rules file" in r for r in out["incomplete_reasons"]), out


def test_a_via_moved_next_to_a_foreign_pad_hole_uses_the_hole_clearance(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    root = write_layer.load(pcb)
    a, _b, table = _pick_two_vias(root)
    ua = raw_geometry.direct_uuid(a)
    net_a = raw_geometry.net_name(a, table)
    # a through-hole pad of another net; the via sits so its copper is just outside the pad copper
    # but its edge lies 0.1 mm from the pad's hole: the pad copper overlaps -> clearance; the hole too
    fp, pad = next(
        (fp, p) for fp in _nodes(root, "footprint") for p in _nodes(fp, "pad")
        if p.values[1] == "thru_hole" and raw_geometry.net_name(p, table) not in ("", net_a)
    )
    geo = raw_geometry.read_pad(pad, _xy(fp, "at"), float(fp.find("at").values[2]) if len(fp.find("at").values) > 2 else 0.0, "fp", raw_geometry.board_copper_layers(root))
    drill = float(pad.find("drill").values[-1]) if pad.find("drill").values[0] != "oval" else None
    if drill is None:
        pytest.skip("first pad has an oval drill")
    ra = float(a.find("size").values[0]) / 2
    _move_via(pcb, ua, (geo.at_mm[0] + drill / 2 + ra + 0.1, geo.at_mm[1]))
    # the demo's min_hole_clearance is 0: an unconditioned custom rule sets 0.25 mm for every pair
    _write_dru(pcb, "(version 1)\n(rule holes (constraint hole_clearance (min 0.25mm)))\n")
    out = cc.check_changed_copper(pcb, uuids=[ua])
    holes = [v for v in out["violations"] if v["kind"] == "hole_clearance" and v["hole_of"] == "other"]
    assert holes, (out["violations"], out["incomplete_reasons"])
    assert math.isclose(holes[0]["distance_mm"], 0.1, abs_tol=1e-3)
    assert holes[0]["required_mm"] == 0.25 and holes[0]["source"] == "custom rule 'holes'"


def test_a_via_on_the_copper_ring_of_a_non_plated_hole_is_flagged(kicad_demo) -> None:
    """An np_thru_hole pad larger than its drill carries copper (KiCad's PAD::FlashLayer, issue 423):
    a foreign via on that ring is a clearance violation, not skipped."""
    pcb = _board(kicad_demo)
    root = write_layer.load(pcb)
    a, _b, table = _pick_two_vias(root)
    ua = raw_geometry.direct_uuid(a)
    fp, pad = next(
        (fp, p) for fp in _nodes(root, "footprint") for p in _nodes(fp, "pad")
        if p.values[1] == "thru_hole" and p.values[2] == "circle" and p.find("drill").values[0] != "oval"
        and raw_geometry.net_name(p, table) not in ("", raw_geometry.net_name(a, table))
    )
    write_layer.set_symbol(pad, 1, "np_thru_hole")
    write_layer.save(root, pcb)
    geo = raw_geometry.read_pad(pad, _xy(fp, "at"), float(fp.find("at").values[2]) if len(fp.find("at").values) > 2 else 0.0, "fp", raw_geometry.board_copper_layers(root))
    assert geo.carries_copper
    _move_via(pcb, ua, geo.at_mm)  # right on the pad
    out = cc.check_changed_copper(pcb, uuids=[ua])
    assert [v for v in out["violations"] if v["kind"] == "clearance" and v["other"]["uuid"] == geo.uuid], out


def _via_beside_overridden_pad(pcb: Path, override: float, gap: float, rules: str):
    """A round through-hole pad of another net gets (clearance override); via a is put gap mm from its copper,
    on a side where nothing else is near. Returns (via uuid, pad uuid) or skips."""
    from kicad_tools.sexp import SExp

    root = write_layer.load(pcb)
    a, _b, table = _pick_two_vias(root)
    ua, net_a = raw_geometry.direct_uuid(a), raw_geometry.net_name(a, table)
    ra = float(a.find("size").values[0]) / 2
    copper = raw_geometry.board_copper_layers(root)
    for fp in _nodes(root, "footprint"):
        fat = fp.find("at").values
        for pad in _nodes(fp, "pad"):
            if [str(v) for v in pad.values[1:3]] != ["thru_hole", "circle"] or raw_geometry.net_name(pad, table) in ("", net_a):
                continue
            geo = raw_geometry.read_pad(pad, (float(fat[0]), float(fat[1])), float(fat[2]) if len(fat) > 2 else 0.0, "fp", copper)
            if geo.offset_mm != (0.0, 0.0) or not geo.uuid:
                continue
            pad.children.append(SExp.list("clearance", write_layer.number(override)))
            write_layer.save(root, pcb)
            _write_dru(pcb, rules)
            _move_via(pcb, ua, (geo.at_mm[0] + geo.size_mm[0] / 2 + ra + gap, geo.at_mm[1]))
            return ua, geo.uuid, cc.check_changed_copper(pcb, uuids=[ua])  # only the rows against this pad are read
    pytest.skip("no round through-hole pad")


def test_a_pad_clearance_override_wins_over_a_certain_lower_custom_rule(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    _ua, up, out = _via_beside_overridden_pad(pcb, 1.0, 0.3, "(version 1)\n(rule low (constraint clearance (min 0.1mm)))\n")
    rows = [r for r in out["violations"] if r["kind"] == "clearance" and r["other"]["uuid"] == up]
    assert rows and rows[0]["required_mm"] == 1.0 and math.isclose(rows[0]["distance_mm"], 0.3, abs_tol=1e-3), out


def test_a_pad_clearance_override_also_holds_copper_off_a_hole(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    _ua, up, out = _via_beside_overridden_pad(pcb, 1.0, 0.3, "(version 1)\n")
    # the via's hole is 0.3 mm plus the via's annular ring from the pad copper: under 1.0 mm
    rows = [r for r in out["violations"] if r["kind"] == "hole_clearance" and r["other"]["uuid"] == up and r["hole_of"] == "changed"]
    assert rows and rows[0]["required_mm"] == 1.0, out


def _raise_board_minimum(pcb: Path, key: str, value: float) -> None:
    pro = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(pro)
    data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})[key] = value
    board_rules._write_project(pro, data)


def test_a_pad_clearance_override_never_goes_below_the_board_min_clearance(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    _raise_board_minimum(pcb, "min_clearance", 1.0)
    _ua, up, out = _via_beside_overridden_pad(pcb, 0.2, 0.5, "(version 1)\n")
    rows = [r for r in out["violations"] if r["kind"] == "clearance" and r["other"]["uuid"] == up]
    assert rows and rows[0]["required_mm"] == 1.0 and rows[0]["source"] == "board min_clearance", out


def test_a_pad_clearance_override_never_goes_below_the_board_min_hole_clearance(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    _raise_board_minimum(pcb, "min_hole_clearance", 1.0)
    # the via's hole lies 0.3 mm plus the via's annular ring from the pad copper: above 0.2, under 1.0
    _ua, up, out = _via_beside_overridden_pad(pcb, 0.2, 0.3, "(version 1)\n")
    rows = [r for r in out["violations"] if r["kind"] == "hole_clearance" and r["other"]["uuid"] == up and r["hole_of"] == "changed"]
    assert rows and rows[0]["required_mm"] == 1.0 and rows[0]["source"] == "board min_hole_clearance", out


def test_a_zone_with_no_stored_fill_makes_the_result_incomplete(kicad_demo) -> None:
    pcb = _board(kicad_demo)
    root = write_layer.load(pcb)
    zone = _nodes(root, "zone")[0]
    for fill in [c for c in zone.children if not c.is_atom and c.name == "filled_polygon"]:
        zone.children.remove(fill)
    write_layer.save(root, pcb)
    a, _b, _t = _pick_two_vias(write_layer.load(pcb))
    out = cc.check_changed_copper(pcb, uuids=[raw_geometry.direct_uuid(a)])
    assert out["status"] == "incomplete"
    assert any("no stored fill" in r and raw_geometry.direct_uuid(zone) in r for r in out["incomplete_reasons"]), out


def test_a_confirm_result_without_uuids_is_an_error(kicad_demo) -> None:
    out = cc.check_changed_copper(_board(kicad_demo), uuids=[raw_geometry.direct_uuid(_pick_two_vias(write_layer.load(_board(kicad_demo)))[0])], confirm_result={"status": "edited", "moved": [{"id": 3}]})
    assert out["status"] == "error" and "uuid" in out["reason"]


def test_the_flagged_via_is_also_a_kicad_drc_clearance_finding(kicad_demo) -> None:
    from boardproof import kicad_cli

    pcb = _board(kicad_demo)
    root = write_layer.load(pcb)
    a, b, _table = _pick_two_vias(root)
    ua, ub = raw_geometry.direct_uuid(a), raw_geometry.direct_uuid(b)
    bx, by = _xy(b, "at")
    ra = float(a.find("size").values[0]) / 2
    rb = float(b.find("size").values[0]) / 2
    # observed (cause not verified): kicad-cli DRC reported no clearance or short for a dangling via overlapping
    # foreign copper, so the via is put where it touches nothing
    for k in range(16):
        t = 2 * math.pi * k / 16
        d = ra + rb + 0.05
        _move_via(pcb, ua, (bx + d * math.cos(t), by + d * math.sin(t)))
        rows = cc.check_changed_copper(pcb, uuids=[ua])["violations"]
        if all(r["distance_mm"] > 0 for r in rows):
            break
    else:
        pytest.skip("no free side next to the via")
    ours = {v["other"]["uuid"] for v in rows if v["kind"] == "clearance"}
    report = kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False, all_track_errors=True)
    theirs = set()
    for v in report.get("violations", []):
        found = {i.get("uuid") for i in v.get("items", [])}
        if v.get("type") == "clearance" and ua in found:
            theirs |= found - {ua}
    assert ub in ours and ub in theirs, (cc.check_changed_copper(pcb, uuids=[ua])["violations"], sorted({v.get("type") for v in report["violations"]}), [v for v in report["violations"] if ub in str(v)])
    assert theirs <= ours  # every foreign item KiCad flags against the via is flagged here too


def test_a_drill_with_only_an_offset_is_no_hole() -> None:
    from kicad_tools.sexp import parse_string

    assert cc._drill(parse_string('(pad "1" smd rect (at 0 0) (size 1 1) (drill (offset 0.2 0)))'), (0.0, 0.0), 0.0) is None
    core, radius = cc._drill(parse_string('(pad "1" thru_hole oval (at 0 0) (size 2 1) (drill oval 1.2 0.6 (offset 0.2 0)))'), (0.0, 0.0), 0.0)
    assert radius == 0.3 and core.length == pytest.approx(0.6)
