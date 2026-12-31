"""propose_passive_placement / confirm_passive_placement (GitHub issue 551; acceptance from issue 761)."""

from __future__ import annotations

import json
import math
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Polygon, box

from boardproof import net_groups, raw_geometry, write_layer
from boardproof import passive_placement as pp

FIXTURES = Path(__file__).resolve().parent / "fixtures"
_uid = iter(range(1, 100000))


def uid() -> str:
    return f"11111111-0000-4000-8000-{next(_uid):012d}"


def pad(number: str, x: float, y: float, net: str | None) -> str:
    netted = f'(net "{net}")' if net is not None else ""
    return f'(pad "{number}" smd rect (at {x} {y}) (size 0.6 0.6) (layers "F.Cu") {netted} (uuid "{uid()}"))'


def fp(ref: str, x: float, y: float, *pads: str, locked: bool = False, extra: str = "", own: str | None = None) -> str:
    lock = "(locked yes)" if locked else ""
    return (f'(footprint "T:{ref}" {lock} (layer "F.Cu") (uuid "{own or uid()}") (at {x} {y} 0) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") (uuid "{uid()}")) {" ".join(pads)} {extra})')


def two(ref: str, x: float, y: float, a: str, b: str, **kw) -> str:
    return fp(ref, x, y, pad("1", 0, 0, a), pad("2", 1, 0, b), **kw)


def track(x0: float, y0: float, x1: float, y1: float, net: str) -> str:
    return f'(segment (start {x0} {y0}) (end {x1} {y1}) (width 0.2) (layer "F.Cu") (net "{net}") (uuid "{uid()}"))'


def area(x0: float, y0: float, x1: float, y1: float) -> str:
    return f"(polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})))"


def keepout(x0: float, y0: float, x1: float, y1: float) -> str:
    return (f'(zone (net "") (layer "F.Cu") (uuid "{uid()}") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.2) '
            "(keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints not_allowed)) "
            f"(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) {area(x0, y0, x1, y1)})")


def pour(net: str) -> str:
    return (f'(zone (net "{net}") (layer "F.Cu") (uuid "{uid()}") (hatch edge 0.5) (connect_pads (clearance 0.3)) (min_thickness 0.2) '
            f"(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) {area(95, 95, 135, 120)})")


def make_board(tmp_path: Path, *nodes: str, name: str = "board", rules: str = "", pro: dict | None = None) -> Path:
    dest = tmp_path / name
    dest.mkdir(parents=True, exist_ok=True)
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for child in [c for c in root.children if c.name in ("footprint", "segment", "via", "zone", "group") or c.name.startswith("gr_")]:
        root.remove(child)
    for a, b in (((90, 90), (160, 90)), ((160, 90), (160, 140)), ((160, 140), (90, 140)), ((90, 140), (90, 90))):
        root.append(parse_string(f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.1) (type solid)) '
                                 f'(layer "Edge.Cuts") (uuid "{uid()}"))'))
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    if rules:
        write_layer.save_bytes(f"(version 1)\n{rules}".encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _path: None)
    if pro:
        data = json.loads(pcb.with_suffix(".kicad_pro").read_text())
        data["board"]["design_settings"].setdefault("rule_severities", {}).update(pro)
        write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))
    return pcb


def raw_at(pcb: Path, ref: str) -> tuple[float, float]:
    for node in write_layer.load(pcb).children:
        if not node.is_atom and node.name == "footprint" and raw_geometry.reference_of(node) == ref:
            return raw_geometry.at_of(node, ref)[:2]
    raise AssertionError(ref)


U1 = fp("U1", 100, 100, pad("1", 0, 0, "FB"), pad("2", 0, 4, "SDA"), pad("3", 0, 8, "+3V3"), pad("4", 0, 12, "GND"))
R1 = two("R1", 130, 100, "FB", "GND")


def propose(pcb: Path, *refs: str, **kw) -> dict:
    return pp.propose_passive_placement(pcb, list(refs or ("R1",)), output_dir=pcb.parent.parent / "out", **kw)


def why(result: dict, ref: str) -> str:
    return next(row["reason"] for row in result["not_moved"] if row["reference"] == ref)


def test_moves_the_named_part_and_lists_each_lost_link(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, R1, two("R2", 130, 110, "SDA", "GND"), track(130, 100, 130, 95, "FB"), track(130, 100, 126, 100, "FB"),
                     fp("TP1", 130, 95, pad("1", 0, 0, "FB")), fp("TP2", 126, 100, pad("1", 0, 0, "FB")))
    before = pcb.read_bytes()
    found = propose(pcb)
    assert found["status"] == "incomplete", found  # a connection is lost (issue 894)
    [move] = found["moves"]
    assert move["distance_before_mm"] == 30.0 and move["distance_after_mm"] < 3
    assert len(found["connections_lost"]) == 1 and "lost" in found["summary"], found["connections_lost"]
    done = pp.confirm_passive_placement(pcb, found["revision_token"])
    assert done["status"] == "incomplete", done
    assert {"summary", "coverage_gaps", "not_measured", "not_checked", "not_moved"} <= done.keys()
    out = Path(done["output_pcb"])
    assert raw_at(out, "R1") == pytest.approx(tuple(move["to"]))
    assert raw_at(out, "R2") == (130, 110) and pcb.read_bytes() == before


def test_a_link_between_touching_pads_counts_without_any_track(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, R1, fp("TP1", 130, 100.4, pad("1", 0, 0, "FB")))
    found = propose(pcb)
    assert found["status"] == "incomplete", found
    assert [row["net"] for row in found["connections_lost"]] == ["FB"]


def test_one_link_closed_does_not_make_up_for_one_opened(tmp_path: Path) -> None:
    def groups(x: float) -> dict:
        pcb = make_board(tmp_path, fp("R1", x, 100, pad("1", 0, 0, "FB")), fp("TP1", 110, 100, pad("1", 0, 0, "FB")),
                         fp("TP2", 120, 100, pad("1", 0, 0, "FB")), name=f"at{int(x)}")
        return net_groups.groups_of(write_layer.load(pcb), {"FB": 1})

    lost, unknown = net_groups.opened_items(groups(110.3), groups(120.3))
    assert not unknown
    assert [row["net"] for row in lost] == ["FB"] and "TP1" in lost[0]["text"]


def test_the_old_place_of_a_part_the_proof_refuses_stays_occupied(tmp_path: Path, monkeypatch) -> None:
    # R1 (no courtyard, like all here) stands on the best spot for R2's pin and is itself refused after the search
    pcb = make_board(tmp_path, U1, two("R1", 101, 104, "FB", "GND"), two("R2", 130, 110, "SDA", "GND"))
    real = pp.placement_drc_gate.Gate.check

    def refuse_r1(gate, positions):
        judged = real(gate, positions)
        if "R1" in positions:
            judged["blocked"]["R1"] = ["clearance: planted"]
        return judged

    monkeypatch.setattr(pp.placement_drc_gate.Gate, "check", refuse_r1)
    found = propose(pcb, "R1", "R2", max_distance_mm=4, clearance_mm=0)
    assert [m["reference"] for m in found["moves"]] == ["R2"] and "planted" in why(found, "R1"), found
    x, y = found["moves"][0]["to"]
    assert not (abs(x - 101) < 1.6 and abs(y - 104) < 0.6), (x, y)


def test_rule_area_edge_and_courtyard_rules_bound_the_search(tmp_path: Path) -> None:
    # a part without courtyard, a footprint-forbidding area round the pin: KiCad itself reports nothing there
    pcb = make_board(tmp_path, U1, R1, keepout(96, 96, 103, 102))
    found = propose(pcb)
    x, y = found["moves"][0]["to"]
    assert not (95.4 < x < 103.3 and 95.7 < y < 102.3), (x, y)
    rules = ('(rule e (constraint edge_clearance (min 11mm)))\n(rule c (constraint courtyard_clearance (min 2mm)))\n')
    ruled = make_board(tmp_path, U1, R1, name="ruled", rules=rules)
    x, y = propose(ruled, max_distance_mm=8)["moves"][0]["to"]
    assert x - 0.3 >= 101  # 11 mm from the left edge at 90, the pad reaches 0.3 to the left
    pins = [(100, 100 + 4 * i) for i in range(4)]
    assert min(math.hypot(max(abs(px - x - dx) - 0.6, 0), max(abs(py - y) - 0.6, 0)) for px, py in pins for dx in (0, 1)) >= 2


@pytest.mark.parametrize("rules, name", [
    ("(rule d (constraint disallow footprint))", "disallow"),
    ("(rule n (constraint edge_clearance (min -1mm)))", "negative edge_clearance"),
])
def test_a_rule_the_search_does_not_model_refuses_by_name(tmp_path: Path, rules: str, name: str) -> None:
    found = propose(make_board(tmp_path, U1, R1, rules=rules))
    assert found["status"] == "error" and found["code"] == "unknown_constraint" and name in found["reason"], found


@pytest.mark.parametrize("node, code", [
    ('(gr_text "x" (at 100 100) (layer "F.Cu") (uuid "22222222-0000-4000-8000-000000000001") (effects (font (size 1 1))))', "unread_copper"),
    (fp("NT1", 120, 120, pad("1", 0, 0, "FB"), extra='(net_tie_pad_groups "1")'), "unknown_content"),
])
def test_unread_content_refuses(tmp_path: Path, node: str, code: str) -> None:
    found = propose(make_board(tmp_path, U1, R1, node))
    assert found["code"] == code, found


def test_an_unknown_token_refuses_by_name() -> None:
    for text in ('(kicad_pcb (barcode (at 1 1)))', '(kicad_pcb (footprint "x" (keepin yes)))'):
        with pytest.raises(pp._Refused, match="barcode|keepin"):
            pp._check_content(parse_string(text))


def test_named_parts_that_must_stay_say_why(tmp_path: Path) -> None:
    grouped = "33333333-0000-4000-8000-000000000001"
    pcb = make_board(
        tmp_path, U1, two("R1", 130, 100, "FB", "GND", own=grouped),
        two("R2", 130, 103, "FB", "GND", locked=True),
        two("R3", 130, 106, "FB", "GND", extra=keepout(140, 140, 141, 141)),
        two("R4", 101, 100, "FB", "GND"),
        f'(group "g" (uuid "{uid()}") (locked yes) (members "{grouped}"))')
    found = propose(pcb, "R1", "R2", "R3", "R4", "R9", "U1")
    assert found["status"] == "nothing_to_do" and found["revision_token"] is None, found
    for ref, word in (("R1", "group"), ("R2", "locked"), ("R3", "own zone"), ("R4", "already"), ("R9", "no footprint"), ("U1", "not a passive")):
        assert word in why(found, ref), (ref, why(found, ref))
    assert {"summary", "coverage_gaps", "not_measured", "not_checked"} <= found.keys()


def test_a_part_whose_move_is_not_modelled_stays(tmp_path: Path) -> None:
    custom = (f'(pad "1" smd custom (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net "FB") (primitives (gr_circle (center 0 0) '
              f'(end 0.4 0) (width 0.1))) (uuid "{uid()}"))')
    shared = "55555555-0000-4000-8000-000000000001"
    teardrop = (f'(zone (net "GND") (layer "F.Cu") (uuid "{uid()}") (hatch edge 0.5) (attr (teardrop (type padvia))) '
                f"(connect_pads (clearance 0)) (min_thickness 0.1) (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) {area(141, 100, 142, 101)})")
    pcb = make_board(tmp_path, U1, fp("R1", 130, 100, custom, pad("2", 1, 0, "SDA")), two("R2", 130, 105, "FB", "SDA", own=shared),
                     two("R4", 130, 110, "FB", "SDA", own=shared), two("R3", 130, 115, "FB", "GND"), teardrop)
    found = propose(pcb, "R1", "R2", "R3")
    for ref, word in (("R1", "not a plain"), ("R2", "shares its uuid"), ("R3", "teardrops")):
        assert word in why(found, ref), (ref, found)


def test_a_part_on_a_net_that_cannot_be_compared_stays(tmp_path: Path, monkeypatch) -> None:
    pcb = make_board(tmp_path, U1, R1)
    monkeypatch.setattr(pp.placement_drc_gate.net_groups, "opened_items", lambda *_a: ([], {"FB": "planted"}))
    found = propose(pcb)
    assert found["status"] == "nothing_to_do" and "planted" in why(found, "R1") and found["connections"] == "nothing_moves", found


def test_arguments_that_prove_nothing_are_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, R1)
    for kw in ({"clearance_mm": -1}, {"max_distance_mm": float("nan")}):
        assert propose(pcb, **kw)["code"] == "invalid_argument"
    assert propose(pcb, "R*")["code"] == "invalid_argument"
    unknown = propose(pcb, power_nets=["+3v3_A"])
    assert unknown["code"] == "unknown_power_nets" and unknown["coverage_gaps"] is None and unknown["not_measured"] is None, unknown
    hidden = make_board(tmp_path, U1, R1, name="hidden", pro={"courtyards_overlap": "ignore"})
    found = propose(hidden)
    assert found["code"] == "not_proven" and "courtyards_overlap" in found["reason"], found


def test_duplicate_pad_numbers_measure_the_nearest_pin(tmp_path: Path) -> None:
    u1 = fp("U1", 100, 100, pad("1", -9, 0, "FB"), pad("1", 12, 0, "FB"), pad("4", 0, 12, "GND"))
    [move] = propose(make_board(tmp_path, u1, R1))["moves"]
    assert move["distance_before_mm"] == 18.0


def test_a_new_finding_that_names_no_moved_part_refuses(tmp_path: Path, monkeypatch) -> None:
    pcb = make_board(tmp_path, U1, R1)
    real = pp.placement_drc_gate.kicad_cli.run_drc

    def planted(board, **kw):
        report = real(board, **kw)
        if Path(board).parent.name == "moved":
            report["violations"].append({"type": "starved_thermal", "severity": "error", "description": "planted",
                                         "items": [{"uuid": "44444444-0000-4000-8000-000000000001", "description": "x", "pos": {"x": 1, "y": 1}}]})
        return report

    monkeypatch.setattr(pp.placement_drc_gate.kicad_cli, "run_drc", planted)
    found = propose(pcb)
    assert found["code"] == "not_proven" and "no moved part" in found["reason"], found


def test_zones_are_named_and_refilled(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, R1, pour("GND"))
    found = propose(pcb)
    assert found["status"] == "proposed" and len(found["zones_refilled_on_confirm"]) == 1 and "stale" in found["summary"], found
    done = pp.confirm_passive_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    assert "filled_polygon" in Path(done["output_pcb"]).read_text()


def test_self_check_catches_each_corrupted_write(tmp_path: Path, monkeypatch) -> None:
    pcb = make_board(tmp_path, U1, R1, two("R2", 140, 130, "SDA", "GND"))
    found = propose(pcb)
    write = pp.placement_anchor.write_positions

    def corrupt(change):
        def run(path, positions):
            write(path, change(dict(positions)))

        return run

    def confirm() -> dict:
        return pp.confirm_passive_placement(pcb, found["revision_token"])

    for change in (lambda p: p | {"R2": (141, 130)}, lambda p: {"R1": (p["R1"][0] + 1, p["R1"][1])}):
        monkeypatch.setattr(pp.placement_anchor, "write_positions", corrupt(change))
        assert confirm()["code"] == "write_not_verified"
    monkeypatch.setattr(pp.placement_anchor, "write_positions", write)
    clean = {"blocked": {}, "connections_lost": [], "nets_not_compared": {}}
    for planted in ({"blocked": {"R1": ["x"]}}, {"connections_lost": [{"net": "FB", "text": "new"}]}, {"nets_not_compared": {"FB": "why"}}):
        monkeypatch.setattr(pp.placement_drc_gate.Gate, "judge", lambda *_a, planted=planted: clean | planted)
        assert confirm()["code"] == "write_not_verified", planted
    assert not (tmp_path / "out").exists()


def yard(x0: float, y0: float, x1: float, y1: float) -> str:
    return (f'(fp_rect (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.05) (type solid)) (fill no) '
            f'(layer "F.CrtYd") (uuid "{uid()}"))')


def test_two_named_parts_do_not_take_the_same_spot_and_clearance_keeps_them_apart(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, R1, two("R2", 130, 115, "FB", "GND"))
    first, second = propose(pcb, "R1", "R2", clearance_mm=2)["moves"]
    pads = [(m["to"][0] + dx, m["to"][1]) for m in (first, second) for dx in (0, 1)]
    assert min(math.hypot(max(abs(a[0] - b[0]) - 0.6, 0), max(abs(a[1] - b[1]) - 0.6, 0)) for a in pads[:2] for b in pads[2:]) >= 2


def test_courtyard_and_hole_keep_off_the_edge_and_rule_areas(tmp_path: Path) -> None:
    near = fp("U1", 93, 100, pad("1", 0, 0, "FB"), pad("4", 0, 12, "GND"))
    wide = two("R1", 130, 100, "FB", "GND", extra=yard(-3, -1, 4, 1))
    [move] = propose(make_board(tmp_path, near, wide, name="wide"))["moves"]
    assert move["to"][0] - 3 >= 90.25, move  # the default clearance_mm from the edge at 90
    hole = f'(pad "" np_thru_hole circle (at 0 -3) (size 1 1) (drill 1) (layers "*.Cu") (uuid "{uid()}"))'
    holed = fp("R1", 130, 100, pad("1", 0, 0, "FB"), pad("2", 1, 0, "GND"), hole, extra=yard(-0.5, -0.5, 1.5, 0.5))
    [move] = propose(make_board(tmp_path, U1, holed, keepout(92, 92, 108, 98.5), name="holed"))["moves"]
    x, y = move["to"]
    assert not (91.5 < x < 108.5 and 91.5 < y - 3 < 99.0), move


def test_a_courtyard_drawn_away_from_the_pads_stays_on_the_board(tmp_path: Path) -> None:
    near = fp("U1", 93, 100, pad("1", 0, 0, "FB"), pad("4", 0, 12, "GND"))
    away = two("R1", 130, 100, "FB", "GND", extra=yard(-6, -0.5, -5, 0.5))
    [move] = propose(make_board(tmp_path, near, away))["moves"]
    assert move["to"][0] - 6 >= 90, move


def test_an_end_within_the_bound_stays_within(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 99, 106, "FB", "SDA"))
    [move] = propose(pcb, max_distance_mm=3.5)["moves"]
    x, y = move["to"]
    assert math.hypot(x + 1 - 100, y - 104) <= 3.5 and math.hypot(x - 100, y - 100) <= 3.5, move


def test_boards_the_search_cannot_read_refuse(tmp_path: Path, monkeypatch) -> None:
    broken = propose(make_board(tmp_path, U1, R1, name="rules", rules="(rule x (constraint clearance (min 1mm))"))
    assert broken["code"] == "unread_rules", broken
    cut = fp("H1", 120, 120, extra=f'(fp_circle (center 0 0) (end 1 0) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts") (uuid "{uid()}"))')
    holed = propose(make_board(tmp_path, U1, R1, cut, name="cut"))
    assert holed["status"] == "error" and "Edge.Cuts" in holed["reason"], holed
    real = pp.placement_anchor.read_parts
    monkeypatch.setattr(pp.placement_anchor, "read_parts",
                        lambda *a, **kw: [replace(p, side_known=p.reference != "U1") for p in real(*a, **kw)])
    found = propose(make_board(tmp_path, U1, R1, name="side"))
    assert found["code"] == "unread_board" and "neither" in found["reason"] and found["coverage_gaps"] is None, found


def test_a_shared_pad_uuid_keeps_the_part(tmp_path: Path) -> None:
    shared = '(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net "FB") (uuid "66666666-0000-4000-8000-000000000001"))'
    pcb = make_board(tmp_path, U1, fp("R1", 130, 100, shared, pad("2", 1, 0, "GND")), fp("TP1", 140, 130, shared))
    assert "a pad of it shares its uuid" in why(propose(pcb), "R1")


@pytest.mark.parametrize("case, words", [
    ("cut", "cut off at its limit"), ("ignored", "ignored clearance"), ("class", "clearance below"), ("local", "local clearance"),
])
def test_a_drc_that_cannot_be_relied_on_refuses(tmp_path: Path, monkeypatch, case: str, words: str) -> None:
    gate = pp.placement_drc_gate
    tp = f'(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net "GND") (clearance 0.00001) (uuid "{uid()}"))'
    pcb = make_board(tmp_path, U1, R1, *([fp("TP1", 140, 130, tp)] if case == "local" else []))
    if case == "cut":
        monkeypatch.setattr(gate.drc_limits, "list_limit", lambda kind: 0 if kind == "unconnected_items" else 500)
    if case == "ignored":
        real = gate.kicad_cli.run_drc
        monkeypatch.setattr(gate.kicad_cli, "run_drc", lambda *a, **kw: real(*a, **kw) | {"ignored_checks": [{"key": "clearance"}]})
    if case == "class":
        data = json.loads(pcb.with_suffix(".kicad_pro").read_text())
        data["net_settings"]["classes"][0]["clearance"] = 0
        write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))
    found = propose(pcb)
    assert found["code"] == "not_proven" and words in found["reason"], found


def test_a_revision_that_cannot_be_written_or_judged_is_not_verified(tmp_path: Path, monkeypatch) -> None:
    pcb = make_board(tmp_path, U1, R1)
    found = propose(pcb)

    def fails(error: Exception):
        def run(*_a, **_kw):
            raise error

        return run

    for target, name, error in ((pp.placement_anchor, "write_positions", pp.placement_anchor.NotVerified("planted", [])),
                                (pp.tpp, "_rest", ValueError("planted")),
                                (pp.placement_drc_gate.Gate, "judge", pp.placement_drc_gate.Refused("planted"))):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, fails(error))
            done = pp.confirm_passive_placement(pcb, found["revision_token"])
        assert done.get("code") == "write_not_verified", (name, done)


def test_a_zone_inside_a_footprint_is_not_claimed_as_refilled(tmp_path: Path) -> None:
    zone = (f'(zone (net "GND") (layer "F.Cu") (uuid "{uid()}") (hatch edge 0.5) (connect_pads (clearance 0.3)) (min_thickness 0.2) '
            f"(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) {area(95, 95, 110, 110)})")
    pcb = make_board(tmp_path, U1, R1, fp("J1", 140, 120, pad("1", 1, 1, "GND"), extra=zone))
    found = propose(pcb)
    done = pp.confirm_passive_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    assert done["zones_refilled"] == [] and "refilled" not in done["summary"], done


def test_the_confirmed_revision_has_fresh_zone_fill(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, R1, pour("GND"))
    found = propose(pcb)
    done = pp.confirm_passive_placement(pcb, found["revision_token"])
    x, y = found["moves"][0]["to"]
    fb_pad = box(x - 0.3, y - 0.3, x + 0.3, y + 0.3)
    [zone] = [z for z in write_layer.load(done["output_pcb"]).children if not z.is_atom and z.name == "zone"]
    fills = [Polygon([(float(p.values[0]), float(p.values[1])) for p in fill.find("pts").children if not p.is_atom])
             for fill in zone.children if not fill.is_atom and fill.name == "filled_polygon"]
    assert fills and sum(f.intersection(fb_pad).area for f in fills) < 1e-6


def test_a_hard_check_set_to_warning_still_refuses_the_part(tmp_path: Path, monkeypatch) -> None:
    own = "77777777-0000-4000-8000-000000000001"
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND", own=own), pro={"courtyards_overlap": "warning"})
    real = pp.placement_drc_gate.kicad_cli.run_drc

    def planted(board, **kw):
        report = real(board, **kw)
        if Path(board).parent.name == "moved":
            report["violations"].append({"type": "courtyards_overlap", "severity": "warning", "description": "planted",
                                         "items": [{"uuid": own, "description": "R1", "pos": {"x": 1, "y": 1}}]})
        return report

    monkeypatch.setattr(pp.placement_drc_gate.kicad_cli, "run_drc", planted)
    found = propose(pcb)
    assert found["status"] == "nothing_to_do" and "planted" in why(found, "R1"), found


def test_a_custom_rule_that_hides_a_courtyard_check_refuses(tmp_path: Path) -> None:
    rules = "(rule q (severity ignore) (constraint courtyard_clearance (min 0.1mm)))"
    found = propose(make_board(tmp_path, U1, R1, rules=rules))
    assert found["code"] == "not_proven" and "severity ignore on courtyard_clearance" in found["reason"], found
    assert found["coverage_gaps"] == [] and found["not_measured"]["count"] == 0  # a refusal after reading says it too


def test_a_backdrilled_pad_or_a_distance_that_reads_otherwise_keeps_the_part(tmp_path: Path, monkeypatch) -> None:
    pcb = make_board(tmp_path, U1, R1)
    with monkeypatch.context() as patch:
        patch.setattr(pp.raw_geometry, "unsure_rings", lambda *_a: {"F.Cu"})
        assert "backdrilled" in why(propose(pcb), "R1")
    real = pp._pin_places
    monkeypatch.setattr(pp, "_pin_places", lambda root: {k: [(x + (k[0] == "U1"), y) for x, y in v] for k, v in real(root).items()})
    assert "does not read as" in why(propose(pcb), "R1")


def test_a_drc_that_names_a_part_that_is_not_moved_refuses(tmp_path: Path, monkeypatch) -> None:
    real = pp.placement_drc_gate.Gate.check
    monkeypatch.setattr(pp.placement_drc_gate.Gate, "check", lambda gate, positions: real(gate, positions) | {"blocked": {"U1": ["x"]}})
    found = propose(make_board(tmp_path, U1, R1))
    assert found["code"] == "not_proven" and "U1" in found["reason"], found


def test_a_proposal_that_cannot_be_bound_to_the_project_says_what_was_measured(tmp_path: Path, monkeypatch) -> None:
    def refuse(*_a, **_kw):
        raise pp.checkpoint.Refused("planted")

    monkeypatch.setattr(pp._PENDING, "issue", refuse)
    found = propose(make_board(tmp_path, U1, R1))
    assert found["code"] == "not_proven" and found["coverage_gaps"] == [] and found["not_measured"]["count"] == 0, found


def test_an_unexpected_failure_after_the_check_says_what_was_measured(tmp_path: Path, monkeypatch) -> None:
    def fail(*_a, **_kw):
        raise ValueError("planted")

    monkeypatch.setattr(pp, "_mover", fail)
    found = propose(make_board(tmp_path, U1, R1))
    assert found["code"] == "unread_board" and found["coverage_gaps"] == [] and found["not_measured"]["count"] == 0, found
