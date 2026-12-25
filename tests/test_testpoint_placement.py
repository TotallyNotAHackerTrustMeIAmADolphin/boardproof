"""propose/confirm_testpoint_placement (GitHub issue 522), with real kicad-cli.

Board: the simple_led fixture (outline 136..161 x 77.5..97.5; J1, R1 and D1 around y 87.5) with tracks, pours and test points
added through the write layer. Every position a test states is read from the raw (at) tokens of the saved revision.
"""

from __future__ import annotations

import copy
import inspect
import json
import math
import shutil
import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_rules, changed_copper, checkpoint, drc_compare, kicad_cli, placement_anchor, raw_geometry, write_layer
from boardproof import testpoint_placement as tpp

FIXTURES = Path(__file__).parent / "fixtures"
NETS = {"VCC": 1, "LED_ANODE": 2, "GND": 3, "SIG": 4, "OTHER": 5}
FAR = (200.0, 60.0)  # outside the board: where an importer leaves unplaced parts


def uid(tag: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"issue-522/{tag}"))


def tp(ref: str, net: str, at=FAR, *, locked: bool = False, layer: str = "F", drill: float = 0.0, size: float = 1.0, lib: str = "TestPoint:TestPoint_Pad_D1.0mm",
       more: str = "") -> str:
    kind, on = ("thru_hole", '"*.Cu" "*.Mask"') if drill else ("smd", f'"{layer}.Cu" "{layer}.Mask"')
    netted = f'(net {NETS[net]} "{net}")' if net else ""
    return (
        f'(footprint "{lib}" {"(locked yes) " if locked else ""}(layer "{layer}.Cu") (uuid "{uid(ref)}") (at {at[0]} {at[1]})'
        f' (property "Reference" "{ref}" (at 0 -1.45 0) (layer "{layer}.Fab") (uuid "{uid(ref + "/r")}") (effects (font (size 1 1) (thickness 0.15))))'
        f' (fp_circle (center 0 0) (end {size} 0) (stroke (width 0.05) (type solid)) (fill no) (layer "{layer}.CrtYd") (uuid "{uid(ref + "/c")}"))'
        f' (pad "1" {kind} circle (at 0 0) (size {size} {size}) {f"(drill {drill})" if drill else ""} (layers {on}) {netted} (uuid "{uid(ref + "/p")}")){more})'
    )


def seg(net: str, *pts: tuple[float, float], width: float = 0.25, layer: str = "F.Cu") -> list[str]:
    return [f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) (layer "{layer}") (net {NETS[net]}) (uuid "{uid(f"{net}{a}{b}{layer}")}"))'
            for a, b in zip(pts, pts[1:], strict=False)]


def pour(net: str, layer: str, box=(137, 78.5, 160, 96.5)) -> str:
    x0, y0, x1, y1 = box
    return (f'(zone (net {NETS[net]}) (net_name "{net}") (layer "{layer}") (uuid "{uid(f"zone{net}{layer}")}") (hatch edge 0.5) (connect_pads (clearance 0.3))'
            f" (min_thickness 0.25) (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.4)) (polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))))")


def keepout(box, what: str = "pads", layer: str = "F.Cu") -> str:
    x0, y0, x1, y1 = box
    flags = " ".join(f"({k} {'not_allowed' if k == what else 'allowed'})" for k in ("tracks", "vias", "pads", "copperpour", "footprints"))
    return (f'(zone (net 0) (net_name "") (layer "{layer}") (uuid "{uid(f"keep{box}{what}")}") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25)'
            f" (keepout {flags}) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))))")


def board(tmp_path: Path, *extra, rules: dict | None = None, dru: str | None = None) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    pcb = dest / "simple_led.kicad_pcb"
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", pcb.with_suffix(suffix))
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"] |= rules or {}
    write_layer.save_project(data, pro)
    if dru:
        write_layer.save_bytes(dru.encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _path: None)
    root = write_layer.load(pcb)
    last = max(i for i, n in enumerate(root.children) if not n.is_atom and n.name == "net")
    for name in ("OTHER", "SIG"):
        root.children.insert(last + 1, parse_string(f'(net {NETS[name]} "{name}")'))
    for text in extra:
        for one in [text] if isinstance(text, str) else text:
            root.append(parse_string(one))
    write_layer.save(root, pcb)
    if any(n.name == "zone" and n.find("keepout") is None for n in root.children if not n.is_atom):
        kicad_cli.refill_and_save(pcb)  # the stored fill is KiCad's own
    return pcb


def propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return tpp.propose_testpoint_placement(pcb, output_dir=tmp_path / "out", **kw)


def at(pcb: Path, ref: str) -> tuple[float, float]:
    [fp] = [n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == ref]
    return raw_geometry.at_of(fp, ref)[:2]


SIGNAL = seg("SIG", (138, 80), (150, 80), (158, 84))  # a free run along the top of the board


def on_segment(p, a, b) -> float:
    t = max(0.0, min(1.0, ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / math.dist(a, b) ** 2))
    return math.dist(p, (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))


def test_a_testpoint_goes_onto_the_track_of_its_net(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG"))
    source = pcb.read_bytes()
    found = propose(pcb, tmp_path, testpoints=["TP1"])
    assert found["status"] == "proposed", found
    assert pcb.read_bytes() == source and not (tmp_path / "out").exists()
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    assert pcb.read_bytes() == source
    where = at(Path(done["output_pcb"]), "TP1")
    assert list(where) == found["moves"][0]["to"]
    assert min(on_segment(where, (138, 80), (150, 80)), on_segment(where, (150, 80), (158, 84))) < 1e-5
    assert "SIG" not in done["unconnected_after"]
    assert "not a routing or done claim" in done["note"]
    again = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert again["status"] == "error"  # single use
    # a second run finds it in place and leaves it there
    second = tpp.propose_testpoint_placement(Path(done["output_pcb"]), output_dir=tmp_path / "out2")
    assert second["status"] == "nothing_to_do" and second["already_on_net_copper"][0]["reference"] == "TP1", second


def test_the_old_position_plays_no_part(tmp_path: Path) -> None:
    spots = [propose(board(tmp_path / str(i), SIGNAL, tp("TP1", "SIG", p)), tmp_path / str(i))["moves"][0]["to"] for i, p in enumerate([FAR, (142, 95)])]
    assert spots[0] == spots[1]


def test_several_testpoints_do_not_meet_and_all_connect(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, [tp(f"TP{i}", "SIG", (200 + i, 60)) for i in range(4)])
    found = propose(pcb, tmp_path, nets=["SIG", "NOPE"])
    assert found["summary"]["moved"] == 4 and found["nets_without_testpoint"] == ["NOPE"], found
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    parts = placement_anchor.read_parts(write_layer.load(done["output_pcb"]), unmeasured=[])
    assert not placement_anchor.collisions({p.reference: p.box for p in parts if p.reference.startswith("TP")}, parts)


def test_a_pour_of_another_net_yields_and_gnd_uses_its_pour(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, pour("GND", "F.Cu"), tp("TP1", "SIG"), tp("TP2", "GND", (205, 60)))
    found = propose(pcb, tmp_path)
    assert found["summary"]["moved"] == 2 and found["summary"]["with_via"] == 0, found
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    assert done["fill_area_change_mm2"], done
    assert not {"SIG"} & set(done["unconnected_after"])


def test_a_gnd_testpoint_over_a_back_pour_gets_a_via_beside_the_pad(tmp_path: Path) -> None:
    pcb = board(tmp_path, pour("GND", "B.Cu"), tp("TP1", "GND"))
    found = propose(pcb, tmp_path)
    [move] = found["moves"]
    via = move["via"]
    assert (via["size"], via["drill"], move["track"]["width"]) == (0.6, 0.3, 0.25)  # the Default class of the project
    assert math.dist((via["x"], via["y"]), move["to"]) >= 0.5 + 0.3 + 0.2  # pad radius, via radius, class clearance
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    root = write_layer.load(done["output_pcb"])
    assert sum(1 for n in root.children if not n.is_atom and n.name == "via") == 1
    second = tpp.propose_testpoint_placement(Path(done["output_pcb"]), output_dir=tmp_path / "out2")
    assert second["status"] == "nothing_to_do" and second["summary"]["already_on_net_copper"] == 1, second


def test_a_through_hole_testpoint_and_a_back_side_one(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, seg("OTHER", (138, 95), (158, 95), layer="B.Cu"), tp("TP1", "SIG", drill=0.5), tp("TP2", "OTHER", (205, 60), layer="B"))
    found = propose(pcb, tmp_path)
    assert found["summary"]["moved"] == 2, found
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    assert at(Path(done["output_pcb"]), "TP2")[1] == 95


def _reason(result: dict, ref: str, where: str) -> str:
    [row] = [r for r in result[where] if r["reference"] == ref]
    return row["reason"]


def test_no_room_and_no_copper_are_reported_and_do_not_stop_the_others(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, seg("OTHER", (140, 92), (143, 92)), seg("LED_ANODE", (140, 92.5), (143, 92.5)), seg("LED_ANODE", (140, 91.5), (143, 91.5)),
                tp("TP1", "SIG"), tp("TP2", "OTHER"), tp("TP3", "GND"))
    found = propose(pcb, tmp_path)
    assert [m["reference"] for m in found["moves"]] == ["TP1"], found
    assert "every spot on its net's copper is blocked" in _reason(found, "TP2", "without_room")
    assert "no track of its net" in _reason(found, "TP3", "without_room")
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed" and {r["reference"] for r in done["without_room"]} == {"TP2", "TP3"}


def test_what_is_refused_and_why(tmp_path: Path) -> None:
    second = f'(pad "2" smd circle (at 3 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 4 "SIG") (uuid "{uid("second")}"))'
    group = f'(group "cell" (uuid "{uid("group")}") (members "{uid("TP4")}"))'
    pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG", locked=True), tp("TP2", ""), tp("TP3", "SIG", more=second), tp("TP4", "SIG"), group,
                tp("TP5", "SIG"), tp("TP5", "SIG", lib="TestPoint:Other").replace(uid("TP5"), uid("TP5b")).replace(uid("TP5/p"), uid("TP5b/p")))
    found = propose(pcb, tmp_path, testpoints=["TP1", "TP2", "TP3", "TP4", "TP5", "R1", "TP9"])
    assert found["status"] == "nothing_to_do" and found["revision_token"] is None
    for ref, part in {"TP1": "locked", "TP2": "no net", "TP3": "2 copper pads", "TP4": "group 'cell'", "TP5": "2 footprints share",
                      "R1": "not a test point", "TP9": "no footprint"}.items():
        assert part in _reason(found, ref, "refused"), ref


def test_a_testpoint_that_ends_a_track_but_does_not_fit_stays(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG", (150, 80)), tp("TP2", "SIG", (150.5, 80.3)))
    found = propose(pcb, tmp_path, testpoints=["TP1"])
    assert "already ends on it" in _reason(found, "TP1", "without_room")


@pytest.mark.parametrize("args", [{"testpoints": []}, {"nets": [""]}, {"testpoints": "TP1"}, {"testpoints": ["TP1"], "nets": ["SIG"]}])
def test_bad_input_is_refused(tmp_path: Path, args: dict) -> None:
    assert propose(board(tmp_path), tmp_path, **args)["status"] == "error"


# ---- the rules come from the board

TRACK = seg("SIG", (140, 80), (156, 80))
WALL = seg("OTHER", (140, 81.2), (156, 81.2))  # 1.2 mm centre to centre: gap to a 1 mm pad = 1.2 - 0.5 - 0.125 = 0.575


def _moved(tmp_path: Path, *extra, **kw) -> bool:
    result = propose(board(tmp_path, TRACK, tp("TP1", "SIG"), *extra, **kw), tmp_path)
    assert result["status"] in ("proposed", "nothing_to_do"), result
    return bool(result["moves"])


def test_the_clearance_is_the_boards_minimum_and_custom_rule(tmp_path: Path) -> None:
    assert _moved(tmp_path / "a", WALL, rules={"min_clearance": 0.57})
    assert not _moved(tmp_path / "b", WALL, rules={"min_clearance": 0.58})
    rule = '(version 1)\n(rule "wide" (constraint clearance (min {}mm)) (condition "A.NetName == \'SIG\'"))\n'
    assert _moved(tmp_path / "c", WALL, dru=rule.format("0.57"))
    assert not _moved(tmp_path / "d", WALL, dru=rule.format("0.58"))


def test_the_edge_clearance_is_the_boards(tmp_path: Path) -> None:
    # pad edge at y 79.5, board edge at 77.5
    assert _moved(tmp_path / "a", rules={"min_copper_edge_clearance": 1.99})
    assert not _moved(tmp_path / "b", rules={"min_copper_edge_clearance": 2.01})
    rule = "(version 1)\n(rule edge (constraint edge_clearance (min {}mm)))\n"
    assert _moved(tmp_path / "c", rules={"min_copper_edge_clearance": 0.3}, dru=rule.format("1.99"))
    assert not _moved(tmp_path / "d", rules={"min_copper_edge_clearance": 0.3}, dru=rule.format("2.01"))


def test_hole_rules_are_the_boards(tmp_path: Path) -> None:
    def holes(net: str = "OTHER") -> list[str]:
        return [f'(via (at {140 + i * 1.0} 81.2) (size 0.4) (drill 0.3) (layers "F.Cu" "B.Cu") (net {NETS[net]}) (uuid "{uid(f"v{i}")}"))' for i in range(-3, 20)]
    # copper to hole: 1.2 - 0.5 - 0.15 = 0.55 at best (and 0.5 mm aside: hypot(1.2, 0.5) = 1.3, 0.65)
    assert _moved(tmp_path / "a", holes(), rules={"min_hole_clearance": 0.54})
    assert not _moved(tmp_path / "b", holes(), rules={"min_hole_clearance": 0.66})

    def drilled(sub: str, value: float) -> bool:
        pcb = board(tmp_path / sub, TRACK, tp("TP1", "SIG", drill=0.5), holes(), rules={"min_hole_to_hole": value, "min_hole_clearance": 0.0})
        return bool(propose(pcb, tmp_path / sub)["moves"])
    assert drilled("c", 0.79)  # 1.2 - 0.25 - 0.15 = 0.8
    assert not drilled("d", 0.91)


def test_a_via_of_the_same_net_keeps_its_distance_too(tmp_path: Path) -> None:
    vias = [f'(via (at {140 + i} 80) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 4) (uuid "{uid(f"s{i}")}"))' for i in range(17)]
    assert not _moved(tmp_path, vias)


def test_a_part_on_the_same_side_blocks_and_one_on_the_other_side_does_not(tmp_path: Path) -> None:
    def cover(layer: str) -> str:
        return (f'(footprint "X:Shield" (layer "{layer}.Cu") (uuid "{uid("shield")}") (at 148 80) (property "Reference" "U9" (at 0 0) (layer "{layer}.Fab") (uuid "{uid("shield/r")}")'
                f' (effects (font (size 1 1) (thickness 0.15)))) (fp_rect (start -10 -2) (end 10 2) (stroke (width 0.05) (type solid)) (fill no) (layer "{layer}.CrtYd") (uuid "{uid("shield/c")}")))')
    assert not _moved(tmp_path / "a", cover("F"))
    assert _moved(tmp_path / "b", cover("B"))


@pytest.mark.parametrize("what", ["pads", "footprints", "copperpour"])
def test_a_rule_area_blocks_unless_it_only_forbids_pour(tmp_path: Path, what: str) -> None:
    assert _moved(tmp_path, keepout((136.5, 78, 160.5, 82), what)) is (what == "copperpour")


def test_a_rule_area_beside_the_pad_blocks_through_the_courtyard(tmp_path: Path) -> None:
    # pad edge at y 80.5, courtyard edge at y 81.0
    assert _moved(tmp_path / "a", keepout((136.5, 81.05, 160.5, 82), "footprints"))
    assert not _moved(tmp_path / "b", keepout((136.5, 80.7, 160.5, 82), "footprints"))


def test_a_fill_narrower_than_the_pad_is_no_spot(tmp_path: Path) -> None:
    # 0.9 mm of pour joined to the GND pin of J1 (141, 88.77); the pad is 1.0 mm wide
    pcb = board(tmp_path, pour("GND", "F.Cu", (140.5, 88.3, 148, 89.2)), tp("TP1", "GND"))
    assert any(poly.area > 3 for _la, poly in tpp._Board(pcb, write_layer.load(pcb)).fills("GND", {"F.Cu"}))
    assert "no track of its net" in _reason(propose(pcb, tmp_path), "TP1", "without_room")


def test_copper_outside_the_board_is_no_spot(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg("SIG", (170, 80), (190, 80)), tp("TP1", "SIG"))
    assert "every spot" in _reason(propose(pcb, tmp_path), "TP1", "without_room")


def test_a_placed_testpoint_blocks_its_courtyard_for_the_next(tmp_path: Path) -> None:
    # 1.5 mm of track: room for two pads (1.0 + 0.2 apart) but not for two courtyards (2.0)
    pcb = board(tmp_path, seg("SIG", (148, 80), (149.5, 80)), tp("TP1", "SIG"), tp("TP2", "SIG", (210, 60)))
    found = propose(pcb, tmp_path)
    assert found["summary"]["moved"] == 1 and found["summary"]["without_room"] == 1, found


def test_a_fill_narrower_than_the_via_takes_no_via(tmp_path: Path) -> None:
    pcb = board(tmp_path, pour("GND", "B.Cu", (140.5, 88.5, 152, 89.0)), tp("TP1", "GND"))
    assert tpp._Board(pcb, write_layer.load(pcb)).fills("GND", {"B.Cu"})
    assert "beside it" in _reason(propose(pcb, tmp_path), "TP1", "without_room")


@pytest.mark.parametrize("blocker", ["none", "vias", "copper", "track"])
def test_the_via_beside_the_pad_obeys_the_rules_too(tmp_path: Path, blocker: str) -> None:
    window = (146.0, 91.0, 152.0, 94.0)  # the only GND fill, on B.Cu
    extra = {"none": [], "vias": [keepout((144, 90, 154, 96), "vias", "B.Cu")],
             # tracks on B.Cu through the fill, 1.0 mm apart: a 0.6 mm via needs 0.3 + 0.2 + 0.125 on each side
             "copper": [s for i in range(12) for s in seg("OTHER", (145, 90 + 0.5 * i), (153, 90 + 0.5 * i), layer="B.Cu", width=0.1)],
             # tracks on F.Cu 2.0 mm apart: room for pad and via, not for a 2.4 mm wide track between them
             "track": [s for i in range(5) for s in seg("OTHER", (140, 88.5 + 2 * i), (158, 88.5 + 2 * i), width=0.1)]}[blocker]
    pcb = board(tmp_path, pour("GND", "B.Cu", window), tp("TP1", "GND"), rules={"min_copper_edge_clearance": 0.2})
    root = write_layer.load(pcb)
    for text in extra:  # after the refill, so the fill itself stays as it was
        root.append(parse_string(text.replace("(net 5)", '(net "OTHER")').replace("(net 0)", "")))
    write_layer.save(root, pcb)
    if blocker == "track":
        assert propose(pcb, tmp_path)["moves"]  # with the class width of 0.25 mm it fits
        pro = pcb.with_suffix(".kicad_pro")
        data = json.loads(pro.read_text(encoding="utf-8"))
        data["net_settings"]["classes"][0]["track_width"] = 2.4
        write_layer.save_project(data, pro)
    found = propose(pcb, tmp_path)
    if blocker == "none":
        [move] = found["moves"]
        via, r = move["via"], move["via"]["size"] / 2
        assert window[0] + r <= via["x"] <= window[2] - r and window[1] + r <= via["y"] <= window[3] - r
    else:
        assert found["moves"] == [] and "beside it" in _reason(found, "TP1", "without_room"), found


def test_unreadable_rules_or_outline_or_no_project_make_no_proposal(tmp_path: Path) -> None:
    pcb = board(tmp_path / "a", TRACK, tp("TP1", "SIG"), dru="(version 1)\n(rule broken (constraint clearance (min 0.2)))\n")
    assert propose(pcb, tmp_path / "a")["status"] == "incomplete"
    pcb.with_suffix(".kicad_dru").unlink()
    assert propose(pcb, tmp_path / "a")["status"] == "proposed"
    root = write_layer.load(pcb)
    stray = parse_string('(gr_line (start 140 90) (end 145 90) (stroke (width 0.1) (type default)) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000000aa"))')
    root.append(stray)
    write_layer.save(root, pcb)
    assert propose(pcb, tmp_path / "a")["status"] == "incomplete"
    root.children.remove(stray)
    root.children.remove(next(n for n in root.children if not n.is_atom and n.name == "gr_rect"))
    write_layer.save(root, pcb)
    assert propose(pcb, tmp_path / "a")["status"] == "incomplete"
    pcb.with_suffix(".kicad_pro").unlink()
    result = propose(pcb, tmp_path / "a")
    assert result["ok"] is False and result["code"] == "project_file_missing"
    assert tpp.confirm_testpoint_placement(pcb, "x")["code"] == "project_file_missing"


def test_defaults_of_kicad_apply_when_the_project_has_no_value() -> None:
    assert board_rules._constraint_before({"board": {"design_settings": {"rules": {}}}}, "min_hole_to_hole")[0] is None
    assert tpp._KICAD_DEFAULTS == {"min_hole_clearance": 0.25, "min_hole_to_hole": 0.25, "min_copper_edge_clearance": 0.5}


# ---- findings of the first review


def part(ref: str, at, items: str, *, angle: float = 0, layer: str = "F") -> str:
    return (f'(footprint "X:{ref}" (layer "{layer}.Cu") (uuid "{uid(ref)}") (at {at[0]} {at[1]} {angle}) (property "Reference" "{ref}" (at 0 0) (layer "{layer}.Fab")'
            f' (uuid "{uid(ref + "/r")}") (effects (font (size 1 1) (thickness 0.15)))) {items})')


def yard(layer: str, x: float, y: float, tag: str = "") -> str:
    return f'(fp_rect (start {-x} {-y}) (end {x} {y}) (stroke (width 0.05) (type solid)) (fill no) (layer "{layer}.CrtYd") (uuid "{uid(f"yard{layer}{x}{y}{tag}")}"))'


def test_a_project_that_ignores_unconnected_items_gets_no_proposal(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG"))
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    for severity, status in (("ignore", "incomplete"), ("warning", "proposed")):
        data["board"]["design_settings"]["rule_severities"] = {"unconnected_items": severity}
        write_layer.save_project(data, pro)
        found = propose(pcb, tmp_path)
        assert found["status"] == status, found
    assert found["revision_token"]


def test_a_pour_that_connects_no_pads_is_no_spot(tmp_path: Path) -> None:
    pcb = board(tmp_path, pour("GND", "F.Cu").replace("(connect_pads (", "(connect_pads no ("), tp("TP1", "GND"), tp("TP2", "GND"))
    found = propose(pcb, tmp_path)
    assert found["moves"] == [] and "that connects pads" in _reason(found, "TP1", "without_room")
    own = tp("TP1", "GND").replace('(size 1.0 1.0)', '(size 1.0 1.0) (zone_connect 0)')
    assert propose(board(tmp_path / "b", pour("GND", "F.Cu"), own), tmp_path / "b")["moves"] == []


def test_a_testpoint_with_its_own_rule_area_or_an_unmeasurable_pad_is_refused(tmp_path: Path) -> None:
    area = keepout((149, 92, 151, 94), "vias").replace('(net 0) (net_name "") ', "")
    custom = tp("TP2", "SIG", (144, 81)).replace("smd circle", "smd custom").replace(
        "(size 1.0 1.0)", '(size 1.0 1.0) (options (clearance outline) (anchor circle)) (primitives (gr_poly (pts (xy 0 0) (xy 1 1.5) (xy -1 1.5)) (width 0) (fill yes)))')
    pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG", (150, 93), more=area), custom, tp("TP3", "SIG", (144, 80.9)).replace("smd circle", "smd trapezoid").replace(
        "(size 1.0 1.0)", "(size 1.0 1.0) (rect_delta 0.4 0)"))
    root = write_layer.load(pcb)
    chamfer = tp("TP4", "SIG", (210, 60)).replace("smd circle", "smd roundrect").replace("(size 1.0 1.0)", "(size 1.0 1.0) (roundrect_rratio 0) (chamfer_ratio 0.3) (chamfer top_left)")
    for text in (chamfer, tp("TP5", "SIG", (215, 60), drill=0.5).replace("(size 1.0 1.0)", "(size 1.0 1.0) (remove_unused_layers yes)")):
        root.append(parse_string(text.replace('(net 4 "SIG")', '(net "SIG")') if not raw_geometry.net_table(root) else text))
    write_layer.save(root, pcb)
    found = propose(pcb, tmp_path)
    assert "cannot be measured" in _reason(found, "TP4", "refused") and "cannot be measured" in _reason(found, "TP5", "refused")
    assert "rule area" in _reason(found, "TP1", "refused")
    assert "cannot be measured" in _reason(found, "TP2", "refused") and "cannot be measured" in _reason(found, "TP3", "refused")
    assert not found["already_on_net_copper"] and not found["moves"]


def test_courtyards_count_on_the_side_they_are_on(tmp_path: Path) -> None:
    back = seg("SIG", (140, 80), (156, 80), layer="B.Cu")
    pad = f'(pad "1" thru_hole circle (at 0 4) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (uuid "{uid("U9/p")}"))'

    def moved(sub: str, items: str) -> bool:
        return bool(propose(board(tmp_path / sub, back, tp("TP1", "SIG", layer="B"), part("U9", (148, 80), items)), tmp_path / sub)["moves"])
    assert not moved("a", yard("F", 10, 2) + yard("B", 10, 2))
    assert moved("b", yard("F", 10, 5) + pad)  # a front part with a through-hole pad and no courtyard on the back


def test_a_turned_courtyard_blocks_only_its_own_area(tmp_path: Path) -> None:
    # 12 x 1.2 mm at 45 degrees around (148, 84): its bounding box is 9.3 mm wide, the track lies in the empty corner of it
    pcb = board(tmp_path, seg("SIG", (144.5, 80.5), (145.5, 80.5)), tp("TP1", "SIG"), part("U9", (148, 84), yard("F", 6, 0.6), angle=45))
    found = propose(pcb, tmp_path)
    assert found["summary"]["moved"] == 1, found
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    along = board(tmp_path / "b", seg("SIG", (144.5, 87.5), (145.5, 86.5)), tp("TP1", "SIG"), part("U9", (148, 84), yard("F", 6, 0.6), angle=45))
    assert propose(along, tmp_path / "b")["moves"] == []


def test_courtyards_from_lines_arcs_holes_and_open_outlines(tmp_path: Path) -> None:
    def line(x0, y0, x1, y1) -> str:
        return f'(fp_line (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid(f"l{x0}{y0}{x1}{y1}")}"))'
    arc = f'(fp_arc (start 2 -1) (mid 3 0) (end 2 1) (stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid("arc")}"))'
    slot = line(2, 1, -2, 1) + line(-2, 1, -2, -1) + line(-2, -1, 2, -1) + arc
    frame = yard("F", 5, 4) + yard("F", 3, 2)
    pcb = board(tmp_path, part("U1", (145, 82), slot), part("U2", (150, 92), frame), part("U3", (156, 80), line(0, 0, 2, 0) + line(2, 0, 2, 2)))
    seen = tpp._Board(pcb, write_layer.load(pcb))
    area = {p.reference: seen.courtyards[id(p)]["front"].area for p in seen.parts}
    assert area["U1"] == pytest.approx(8 + math.pi / 2, abs=0.01)
    assert area["U2"] == pytest.approx(10 * 8 - 6 * 4)
    assert area["U3"] == pytest.approx(2.0)  # the hull of an outline that does not close
    [note] = [n for n in seen.notes if "convex hull" in n]
    assert "U3" in note and "U1" not in note and "U2" not in note


def test_courtyard_polygons_with_arcs_curves_and_turned_rectangles_are_measured(tmp_path: Path) -> None:
    end = '(stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{}"))'
    poly = f'(fp_poly (pts (xy -2 1) (xy -2 -1) (arc (start 2 -1) (mid 3 0) (end 2 1))) {end.format(uid("poly"))}'
    k = 4 / 3 * (math.sqrt(2) - 1)  # four curves that make a circle of radius 1
    curves = "".join(
        "(fp_curve (pts " + " ".join(f"(xy {x * c - y * s} {x * s + y * c})" for x, y in ((1, 0), (1, k), (k, 1), (0, 1))) + f") {end.format(uid(f'curve{i}'))}"
        for i, (c, s) in enumerate(((1, 0), (0, 1), (-1, 0), (0, -1))))
    pcb = board(tmp_path, part("U1", (145, 82), poly), part("U2", (150, 92), curves), part("U3", (156, 82), yard("F", 2, 1), angle=30))
    seen = tpp._Board(pcb, write_layer.load(pcb))
    area = {p.reference: seen.courtyards[id(p)]["front"].area for p in seen.parts}
    assert area["U1"] == pytest.approx(8 + math.pi / 2, abs=0.01)
    assert area["U2"] == pytest.approx(math.pi, abs=0.02)
    assert area["U3"] == pytest.approx(4 * 2)
    assert not [n for n in seen.notes if "convex hull" in n and "U" in n], seen.notes


def test_a_standing_error_of_the_testpoint_moves_along_and_a_new_one_does_not(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG", drill=0.5), rules={"min_through_hole_diameter": 0.8})
    done = tpp.confirm_testpoint_placement(pcb, propose(pcb, tmp_path)["revision_token"])
    assert done["status"] == "placed", done
    root = write_layer.load(done["output_pcb"])
    x, y = at(Path(done["output_pcb"]), "TP1")

    r1 = next(raw_geometry.direct_uuid(n) for n in root.children if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == "R1")

    def errors(*items) -> list:
        found = [{"type": "t", "severity": "error", "description": "d", "items": [{"uuid": u, "description": "i", "pos": {"x": px, "y": py}} for u, px, py in items]}]
        run = drc_compare.judged_run(tpp._own_findings_moved_along({"violations": found}, root, {uid("TP1"), r1}), pcb, root)
        return sorted((i["description"], round(i["pos"]["x"], 4), round(i["pos"]["y"], 4)) for i in run["violations"][0]["items"])
    assert errors((uid("TP1/p"), x, y)) == [("i", 0.0, 0.0)]
    assert errors((uid("TP1/p"), x, y), (r1, 1, 2)) == [("i", 1.0, 2.0), ("i", round(x, 4), round(y, 4))]  # between two moved ones
    assert errors((uid("TP1/p"), x, y), (uid("other"), 1, 2)) == [("i", 1.0, 2.0), ("i", round(x, 4), round(y, 4))]


def test_pads_of_the_own_net_and_slots_block(tmp_path: Path) -> None:
    pads = "".join(f'(pad "{i}" smd rect (at {i - 9} 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 4 "SIG") (uuid "{uid(f"own{i}")}"))' for i in range(18))
    assert not _moved(tmp_path / "a", part("J9", (148, 80), pads + f'(fp_rect (start 20 20) (end 21 21) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid("away")}"))'))
    slot = f'(gr_rect (start 139 80.8) (end 157 81.5) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts") (uuid "{uid("slot")}"))'
    assert _moved(tmp_path / "b", slot, rules={"min_copper_edge_clearance": 0.29})
    assert not _moved(tmp_path / "c", slot, rules={"min_copper_edge_clearance": 0.31})


def test_missing_board_minimums_use_kicads_defaults(tmp_path: Path) -> None:
    def moved(sub: str, *extra, drill: float = 0.0) -> bool:
        # its courtyard (radius 0.4) stays clear of the holes: a hole inside a courtyard blocks by itself
        pcb = board(tmp_path / sub, TRACK, tp("TP1", "SIG", drill=drill).replace("(end 1.0 0)", "(end 0.4 0)"), *extra)
        pro = pcb.with_suffix(".kicad_pro")
        data = json.loads(pro.read_text(encoding="utf-8"))
        data["board"]["design_settings"]["rules"] = {}
        write_layer.save_project(data, pro)
        return bool(propose(pcb, tmp_path / sub)["moves"])

    def edge(y: float) -> str:
        return f'(gr_rect (start 139 {y}) (end 157 {y + 0.5}) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts") (uuid "{uid("slot")}"))'
    assert moved("a", edge(81.01)) and not moved("b", edge(80.99))  # 0.5 mm copper to edge

    def holes(y: float) -> list[str]:  # an unplated hole without copper: only the hole clearance (0.25 mm) applies
        return [part(f"H{i}", (140 + 0.25 * i, y), f'(pad "" np_thru_hole circle (at 0 0) (size 0.4 0.4) (drill 0.4) (layers "*.Mask") (uuid "{uid(f"np{i}")}"))'
                     + f'(fp_circle (center 0 9) (end 0.01 9) (stroke (width 0.01) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid(f"nc{i}")}"))') for i in range(-4, 69)]
    assert moved("c", holes(80.96)) and not moved("d", holes(80.93))


def test_the_hole_of_a_testpoint_keeps_its_distance_from_copper(tmp_path: Path) -> None:
    # hole edge at 80.4 (drill 0.8), copper edge at 81.075: 0.675
    assert _through(tmp_path / "a", 0.67) and not _through(tmp_path / "b", 0.68)


def _through(tmp_path: Path, hole_clearance: float) -> bool:
    pcb = board(tmp_path, TRACK, WALL, tp("TP1", "SIG", drill=0.8), rules={"min_hole_clearance": hole_clearance})
    return bool(propose(pcb, tmp_path)["moves"])


def test_a_rule_that_may_apply_and_a_courtyard_rule_count(tmp_path: Path) -> None:
    rule = '(version 1)\n(rule "maybe" (constraint clearance (min {}mm)) (layer "F.Cu"))\n'
    assert _moved(tmp_path / "a", WALL, dru=rule.format("0.57")) and not _moved(tmp_path / "b", WALL, dru=rule.format("0.58"))
    yards = '(version 1)\n(rule "yard" (constraint courtyard_clearance (min {}mm)))\n'
    near = part("U9", (148, 84), yard("F", 10, 2))  # its courtyard edge at y 82, that of the test point at 81
    assert _moved(tmp_path / "c", near, dru=yards.format("0.99")) and not _moved(tmp_path / "d", near, dru=yards.format("1.01"))


def test_an_arc_takes_a_testpoint(tmp_path: Path) -> None:
    arc = f'(arc (start 144 82) (mid 148 80) (end 152 82) (width 0.25) (layer "F.Cu") (net 4) (uuid "{uid("trackarc")}"))'
    pcb = board(tmp_path, arc, tp("TP1", "SIG"))
    done = tpp.confirm_testpoint_placement(pcb, propose(pcb, tmp_path)["revision_token"])
    assert done["status"] == "placed", done


def test_a_testpoint_is_tried_again_after_another_left_its_place(tmp_path: Path) -> None:
    # TP2 (net OTHER) stands on the only track of SIG until its own turn; TP1 comes first and finds no room then
    pcb = board(tmp_path, seg("SIG", (148, 80), (148.5, 80)), seg("OTHER", (140, 94), (150, 94)), tp("TP1", "SIG"), tp("TP2", "OTHER", (148.2, 80)))
    found = propose(pcb, tmp_path)
    assert [m["reference"] for m in found["moves"]] == ["TP2", "TP1"] and not found["without_room"], found


def test_only_the_cached_outline_of_a_moved_text_may_change() -> None:
    def root(cache: str, text: str = "t"):
        return parse_string(f'(kicad_pcb (footprint "a" (uuid "{uid("TP1")}") (at 1 2) (fp_text user "{text}" (at 0 0) (render_cache "{cache}" 0))))')
    moved = {uid("TP1")}
    assert tpp._rest(root("x"), moved, set()) == tpp._rest(root("y"), moved, set())
    assert tpp._rest(root("x"), set(), set()) != tpp._rest(root("y"), set(), set())
    assert tpp._rest(root("x"), moved, set()) != tpp._rest(root("x", "u"), moved, set())


def test_vias_of_the_own_net_do_not_stop_the_short_track(tmp_path: Path) -> None:
    pcb = board(tmp_path, pour("GND", "B.Cu", (138, 88, 160, 96.5)), tp("TP1", "GND"))
    root = write_layer.load(pcb)
    for i in range(5):  # rows 2.0 mm apart: room for the pad and its via, less than the width of a 2.4 mm track between them
        for k in range(23):
            root.append(parse_string(f'(via (at {138 + k} {88.5 + 2 * i}) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net "GND") (uuid "{uid(f"g{i}/{k}")}"))'))
    write_layer.save(root, pcb)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["net_settings"]["classes"][0]["track_width"] = 2.4
    write_layer.save_project(data, pro)
    assert propose(pcb, tmp_path)["summary"]["with_via"] == 1


def test_the_layer_of_a_back_side_through_hole_testpoint_is_the_back(tmp_path: Path) -> None:
    assert propose(board(tmp_path, SIGNAL, tp("TP1", "SIG", layer="B", drill=0.5)), tmp_path)["moves"][0]["layer"] == "B.Cu"


def _error_types(pcb: Path) -> set[str]:
    return {v["type"] for v in kicad_cli.run_drc(pcb)["violations"]}


PIN = '(pad "{0}" {1} circle (at {2} 0) (size {3} {3}) (drill 0.6) (layers "*.Cu" "*.Mask") (uuid "{4}"))'


def test_a_drilled_hole_keeps_out_of_courtyards_on_both_sides(tmp_path: Path) -> None:
    # KiCad: pth_inside_courtyard and npth_inside_courtyard look at the courtyards of both sides, whatever severity the project gives them
    back = part("U9", (148, 80), yard("B", 10, 2), layer="B")
    drilled = board(tmp_path / "a", TRACK, tp("TP1", "SIG", drill=0.5), back)
    found = propose(drilled, tmp_path / "a")
    assert found["moves"] == [] and "every spot" in _reason(found, "TP1", "without_room"), found
    assert _moved(tmp_path / "b", back)  # a surface pad passes
    # drill 0.5: its edge is 0.25 mm from the track, its centre outside in both
    assert propose(board(tmp_path / "d", TRACK, tp("TP1", "SIG", drill=0.5), part("U9", (148, 82.2), yard("B", 10, 2), layer="B")), tmp_path / "d")["moves"] == []
    assert propose(board(tmp_path / "e", TRACK, tp("TP1", "SIG", drill=0.5), part("U9", (148, 82.27), yard("B", 10, 2), layer="B")), tmp_path / "e")["moves"]
    in_place = board(tmp_path / "c", TRACK, tp("TP1", "SIG", (148, 80), drill=0.5), back)
    assert "pth_inside_courtyard" in _error_types(in_place)  # the rule is KiCad's


@pytest.mark.parametrize("kind", ["thru_hole", "np_thru_hole"])
def test_the_hole_of_another_part_blocks_the_courtyard_of_a_testpoint(tmp_path: Path, kind: str) -> None:
    size = 0.9 if kind == "thru_hole" else 0.6

    def pins(y: float) -> str:  # a front part with a row of pins and a front courtyard beside a back track
        row = "".join(PIN.format("" if kind != "thru_hole" else i, kind, i - 10, size, uid(f"pin{i}")) for i in range(21))
        return part("J9", (148, y), yard("F", 10.5, 0.6) + row)
    back = seg("SIG", (140, 85), (156, 85), layer="B.Cu")

    def moved(sub: str, y: float, *, on: tuple[float, float] = FAR) -> Path:
        return board(tmp_path / sub, back, tp("TP1", "SIG", on, layer="B"), pins(y))
    # the test point's courtyard has radius 1, the holes radius 0.3: the hole edge is inside it at 1.2 mm and outside it at 1.35 mm
    assert propose(moved("a", 86.2), tmp_path / "a")["moves"] == []
    assert propose(moved("b", 86.35), tmp_path / "b")["moves"]
    assert ("pth" if kind == "thru_hole" else "npth") + "_inside_courtyard" in _error_types(moved("c", 86.2, on=(148, 85)))


def _areas(pcb: Path) -> tuple[dict[str, float], list[str]]:
    seen = tpp._Board(pcb, write_layer.load(pcb))
    return {p.reference: seen.courtyards[id(p)]["front"].area for p in seen.parts if "front" in seen.courtyards[id(p)]}, seen.notes


def _line(tag: str, *pts: tuple[float, float]) -> str:
    return "".join(f'(fp_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid(f"{tag}{i}")}"))'
                   for i, (a, b) in enumerate(zip(pts, pts[1:], strict=False)))


def test_only_an_outline_strictly_inside_another_is_a_hole(tmp_path: Path) -> None:
    # KiCad (kicad-cli 10.0.9): doubled outlines are malformed_courtyard and still courtyards_overlap; a frame 0.05 mm inside is a hole
    square = _line("square", (-3, -2), (3, -2), (3, 2), (-3, 2), (-3, -2))
    shapes = {"U1": yard("F", 3, 2) + yard("F", 3, 2, "again"), "U2": yard("F", 3, 2) + square,
              "U3": yard("F", 3, 2) + yard("F", 2, 2), "U4": yard("F", 3, 2) + yard("F", 2, 3), "U5": yard("F", 3, 2) + yard("F", 2.95, 1.95)}
    area, notes = _areas(board(tmp_path, [part(ref, (145, 82), items) for ref, items in shapes.items()]))
    assert [area[r] for r in ("U1", "U2", "U3")] == pytest.approx([24, 24, 24])
    assert area["U4"] == pytest.approx(34)  # the hull of a cross: 6 x 6 less four corners of 0.5
    assert area["U5"] == pytest.approx(6 * 4 - 5.9 * 3.9)
    [note] = [n for n in notes if "convex hull" in n]
    assert all(r in note for r in ("U1", "U2", "U3", "U4")) and "U5" not in note
    assert not _moved(tmp_path / "b", part("U1", (148, 80), yard("F", 10, 2) + yard("F", 10, 2, "again")))


def test_separate_courtyards_islands_and_near_outlines(tmp_path: Path) -> None:
    far = _line("far", (5, 0), (6, 0), (6, 1), (5, 1), (5, 0))
    shapes = {"U1": yard("F", 3, 2) + far, "U2": yard("F", 3, 2) + yard("F", 2, 1) + yard("F", 1, 0.5), "U3": yard("F", 3, 2) + yard("F", 2.99, 1.99)}
    area, notes = _areas(board(tmp_path, [part(ref, (145, 82), items) for ref, items in shapes.items()]))
    assert [area[r] for r in ("U1", "U2", "U3")] == pytest.approx([25, 24 - 8 + 2, 24])
    [note] = [n for n in notes if "convex hull" in n]
    assert "U3" in note and "U1" not in note and "U2" not in note


def test_the_hull_note_states_what_is_true(tmp_path: Path) -> None:
    gap = _line("gap", (-3, -2), (3, -2), (3, 2), (-3, 2), (-3, -1.996))  # 0.004 mm open: closed for KiCad, not on the grid here
    area, notes = _areas(board(tmp_path, part("U1", (145, 82), gap), part("U2", (150, 92), yard("F", 3, 0))))
    [note] = [n for n in notes if "convex hull" in n]
    assert "U1" in note and "U2" in note and area["U1"] == pytest.approx(24, abs=0.05)
    assert "does not close on a 0.005 mm grid" in note and "encloses no area" in note and "gap over" not in note


def test_a_doubled_courtyard_of_the_testpoint_itself_still_counts(tmp_path: Path) -> None:
    ring = f'(fp_circle (center 0 0) (end 1 0) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid("again")}"))'
    pcb = board(tmp_path, TRACK, tp("TP1", "SIG", more=ring), part("U1", (148, 82.6), yard("F", 10, 2)))  # 0.6 mm beside the track
    assert propose(pcb, tmp_path)["moves"] == []


def test_a_malformed_courtyard_does_not_stop_the_others(tmp_path: Path) -> None:
    def poly(tag: str, *pts: tuple[float, float]) -> str:
        return (f'(fp_poly (pts {" ".join(f"(xy {x} {y})" for x, y in pts)}) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid(tag)}"))')
    bow = ((-3, -2), (3, 2), (3, -2), (-3, 2))
    uneven = ((-3, -2), (3, 2), (3, -2), (-3, 0.5))
    shapes = {"U1": poly("bow", *bow), "U2": poly("bow2", *bow) + yard("F", 3, 2), "U3": poly("two", (-3, -2), (3, 2)),
              "U4": yard("F", 3, 2) + _line("dot", (0, 0), (0, 0)), "U5": yard("F", 3, 0),
              "U6": poly("uneven", *uneven), "U7": poly("uneven2", *uneven) + yard("F", 3, 2),
              "U8": f'(fp_circle (center 0 0) (end 0 0) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid("dot circle")}"))'}
    pcb = board(tmp_path, TRACK, tp("TP1", "SIG"), [part(ref, (148, 90), items) for ref, items in shapes.items()])
    found = propose(pcb, tmp_path)
    assert found["summary"]["moved"] == 1, found
    area, notes = _areas(pcb)
    assert [area[f"U{i}"] for i in range(1, 9)] == pytest.approx([24, 24, 0, 24, 0, 6 * 3.25, 24, 0])
    [note] = [n for n in notes if "convex hull" in n]
    assert all(r in note for r in ("U1", "U2", "U3", "U5", "U6", "U7", "U8")) and "U4" not in note
    assert not _moved(tmp_path / "b", part("U3", (148, 80), poly("two", (-10, -0.2), (10, 0.2))))  # the two-point one still blocks


def _rule_area(*pts: tuple[float, float]) -> str:
    return keepout((0, 0, 1, 1)).split("(polygon")[0] + f'(polygon (pts {" ".join(f"(xy {x} {y})" for x, y in pts)})))'


def test_a_rule_area_drawn_as_a_ring_with_a_slit_forbids_only_the_ring(tmp_path: Path) -> None:
    def frame(x0, y0, x1, y1) -> list[tuple[float, float]]:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    ring = _rule_area(*frame(136.2, 77.7, 160.8, 97.3), *frame(137, 78.3, 160, 96.5)[::-1])
    pcb = board(tmp_path / "a", TRACK, tp("TP1", "SIG"), ring)
    found = propose(pcb, tmp_path / "a")
    assert found["moves"] and not [n for n in found["not_measured"] if "rule area" in n], found
    assert not _moved(tmp_path / "b", _rule_area(*frame(136.2, 77.7, 160.8, 97.3), *frame(139, 81, 158, 96)[::-1]))  # the track is on the ring
    # both loops the same way round: kicad-cli 10.0.9 reports items_not_allowed inside too
    both = _rule_area(*frame(136.2, 77.7, 160.8, 97.3), *frame(137, 78.3, 160, 96.5))
    assert "items_not_allowed" in _error_types(board(tmp_path / "c", tp("TP1", "SIG", (148, 80)), both))
    assert not _moved(tmp_path / "d", both)


def test_every_part_of_a_rule_area_that_crosses_itself_blocks_and_it_is_named(tmp_path: Path) -> None:
    # an uneven bow-tie: a small part at the left, a large one at the right, wound the other way round
    area = _rule_area((138, 78), (162, 88), (162, 72), (138, 82))
    for sub, x in (("left", 140), ("right", 155)):
        pcb = board(tmp_path / sub, seg("SIG", (x, 80), (x + 0.5, 80)), tp("TP1", "SIG"), area)
        found = propose(pcb, tmp_path / sub)
        assert found["moves"] == [] and [n for n in found["not_measured"] if "rule area" in n and "crosses itself" in n], found


def _spot(tmp_path: Path, x: float, y: float, area: str) -> tuple[bool, list[str]]:
    """Whether a test point goes onto a 0.1 mm track at x, y beside the rule area, and the notes on rule areas."""
    found = propose(board(tmp_path / f"{x}_{y}", seg("SIG", (x, y), (x + 0.1, y)), tp("TP1", "SIG"), area), tmp_path / f"{x}_{y}")
    return bool(found["moves"]), [n for n in found["not_measured"] if "rule area" in n]


@pytest.mark.parametrize("points", [((140, 80), (150, 80)), ((140, 80), (143, 80), (150, 80)), ((145, 80),), ((145, 80), (145, 80))])
def test_a_rule_area_without_an_area_blocks_on_its_line(tmp_path: Path, points) -> None:
    area = _rule_area(*points)
    assert not _spot(tmp_path, 145, 80, area)[0] and _spot(tmp_path, 155, 80, area)[0] and _spot(tmp_path, 145, 84, area)[0]
    assert "items_not_allowed" in _error_types(board(tmp_path / "kicad", tp("TP1", "SIG", (145, 80)), area))


def test_a_rule_area_outline_without_a_point_encloses_nothing() -> None:
    area, crossed = tpp._wound_area([])
    assert area.is_empty and not crossed


def test_the_overlap_of_two_opposite_loops_is_free_and_the_note_says_no_more(tmp_path: Path) -> None:
    one = [(138, 78), (150, 78), (150, 84), (138, 84), (138, 78)]
    two = [(146, 78), (146, 84), (158, 84), (158, 78), (146, 78)]  # the other way round; the loops share the line y 78
    area = _rule_area(*one, *two, (138, 78))
    results = {x: _spot(tmp_path, x, 81, area) for x in (141, 148, 155)}
    assert [results[x][0] for x in (141, 148, 155)] == [False, True, False]
    [note] = results[148][1]
    assert "crosses itself" in note and "goes round" in note and "enclose" not in note


def test_a_crossing_rule_area_that_closes_on_its_right_side_blocks_on_both(tmp_path: Path) -> None:
    area = _rule_area((158, 78), (140, 84), (140, 78), (158, 84))  # the last edge is not written
    for x in (142, 156):
        moved, notes = _spot(tmp_path, x, 81, area)
        assert not moved and notes, x


def test_a_pour_that_connects_no_pads_takes_no_via_either(tmp_path: Path) -> None:
    pcb = board(tmp_path, pour("GND", "B.Cu").replace("(connect_pads (", "(connect_pads no ("), tp("TP1", "GND"))
    found = propose(pcb, tmp_path)
    assert found["moves"] == [] and "no stored fill that connects pads on another layer" in _reason(found, "TP1", "without_room")


@pytest.mark.parametrize("old", ["(size 1.0 1.0)", "(fp_circle"])
def test_the_reason_names_the_own_setting_that_keeps_fill_off(tmp_path: Path, old: str) -> None:
    new = f"{old} (zone_connect 0)" if old.startswith("(size") else f"(zone_connect 0) {old}"
    found = propose(board(tmp_path, pour("GND", "F.Cu"), tp("TP1", "GND").replace(old, new, 1), tp("TP2", "SIG")), tmp_path)
    assert "its own zone connection setting (none)" in _reason(found, "TP1", "without_room")
    assert "zone connection" not in _reason(found, "TP2", "without_room")
    shield = part("U9", (148, 80), yard("F", 11, 2))  # the track is there, but covered
    covered = board(tmp_path / "b", seg("GND", (140, 80), (156, 80)), tp("TP1", "GND").replace(old, new, 1), shield)
    assert "every spot on its net's copper is blocked" in _reason(propose(covered, tmp_path / "b"), "TP1", "without_room")


def test_the_hull_note_names_a_footprint_once_and_text_is_no_courtyard(tmp_path: Path) -> None:
    items = _line("open", (0, 0), (2, 0), (2, 2))
    text = f'(fp_text user "x" (at 0 0) (layer "F.CrtYd") (uuid "{uid("text")}") (effects (font (size 1 1) (thickness 0.15))))'
    area, notes = _areas(board(tmp_path, part("U9", (148, 90), items + items.replace("F.CrtYd", "B.CrtYd")), part("U8", (156, 90), yard("F", 1, 1) + text)))
    [note] = [n for n in notes if "convex hull" in n]
    assert note.count("U9") == 1 and "U8" not in note and note.startswith(f"{note.count(',') - note.split(':')[0].count(',') + 1} footprint(s)")
    assert area["U8"] == pytest.approx(4)


def test_every_courtyard_side_of_the_testpoint_counts(tmp_path: Path) -> None:
    ring = f'(fp_circle (center 0 0) (end 1 0) (stroke (width 0.05) (type solid)) (fill no) (layer "B.CrtYd") (uuid "{uid("back ring")}"))'
    back = part("U9", (148, 80), yard("B", 10, 2), layer="B")
    assert propose(board(tmp_path / "a", TRACK, tp("TP1", "SIG", more=ring), back), tmp_path / "a")["moves"] == []


def test_courtyards_keep_the_error_of_their_polylines(tmp_path: Path) -> None:
    # radius 1 around y 80: a courtyard from 81.003 on is inside the 0.005 mm the polylines may be off, one from 81.01 on is not
    assert not _moved(tmp_path / "a", part("U9", (148, 82.003), yard("F", 10, 1)))
    assert _moved(tmp_path / "b", part("U9", (148, 82.01), yard("F", 10, 1)))


def test_the_layer_is_the_one_the_pad_is_on(tmp_path: Path) -> None:
    turned = tp("TP1", "SIG").replace('(layer "F.Cu") (uuid', '(layer "B.Cu") (uuid', 1)  # footprint on the back, pad on the front
    [move] = propose(board(tmp_path, TRACK, turned), tmp_path)["moves"]
    assert move["layer"] == "F.Cu"


def test_a_testpoint_on_a_pour_that_connects_no_pads_is_not_on_its_net(tmp_path: Path) -> None:
    # the stored fill is older than the setting, so it still covers the pad
    pcb = board(tmp_path, pour("GND", "F.Cu"), tp("TP1", "GND", (150, 93)))
    assert propose(pcb, tmp_path)["already_on_net_copper"], "the fill must cover the pad"
    root = write_layer.load(pcb)
    [zone] = [n for n in root.children if not n.is_atom and n.name == "zone"]
    zone.find("connect_pads").children.insert(0, parse_string("(x no)").children[0])
    write_layer.save(root, pcb)
    found = propose(pcb, tmp_path)
    assert found["already_on_net_copper"] == [] and "that connects pads" in _reason(found, "TP1", "without_room")
    own = tp("TP1", "GND", (150, 93)).replace("(size 1.0 1.0)", "(size 1.0 1.0) (zone_connect 0)")
    other = board(tmp_path / "b", pour("GND", "F.Cu"))
    root = write_layer.load(other)
    root.append(parse_string(own if raw_geometry.net_table(root) else own.replace('(net 3 "GND")', '(net "GND")')))
    write_layer.save(root, other)
    assert propose(other, tmp_path / "b")["already_on_net_copper"] == []


def test_a_large_hole_counts_with_its_true_radius(tmp_path: Path) -> None:
    # drill 10, the test point 0.01 mm inside in a direction between two corners of a coarse polygon
    turn = math.radians(90 - 5.625)
    x, y = 148 - 5.99 * math.cos(turn), 80 + 5.99 * math.sin(turn)
    hole = part("H9", (x, y), yard("F", 5.2, 5.2) + f'(pad "" np_thru_hole circle (at 0 0) (size 10 10) (drill 10) (layers "*.Mask") (uuid "{uid("large")}"))')
    pcb = board(tmp_path, seg("SIG", (148, 80), (148.0001, 80), layer="B.Cu"), tp("TP1", "SIG", layer="B"), hole)
    assert propose(pcb, tmp_path)["moves"] == []


@pytest.mark.parametrize(("zone", "footprint", "pad", "joined"), [
    (False, 0, 2, True), (False, 2, 0, False), (False, 0, None, False), (False, 2, None, True),
    (True, 0, 2, True), (True, 2, None, True), (True, 2, 0, False), (True, None, None, False)])
def test_the_pads_own_zone_connection_wins_then_the_footprints_then_the_zones(tmp_path: Path, zone, footprint, pad, joined: bool) -> None:
    pour_ = pour("GND", "F.Cu").replace("(connect_pads (", "(connect_pads no (") if zone else pour("GND", "F.Cu")

    def point(where) -> str:
        text = tp("TP1", "GND", where)
        text = text if pad is None else text.replace("(size 1.0 1.0)", f"(size 1.0 1.0) (zone_connect {pad})")
        return text if footprint is None else text.replace("(fp_circle", f"(zone_connect {footprint}) (fp_circle", 1)
    away = propose(board(tmp_path / "a", pour_, point(FAR)), tmp_path / "a")
    assert bool(away["moves"]) is joined, away
    on = board(tmp_path / "b", pour_, point((150, 93)))
    assert bool(propose(on, tmp_path / "b")["already_on_net_copper"]) is joined
    is_open = any(i["uuid"] == uid("TP1/p") for e in kicad_cli.run_drc(on)["unconnected_items"] for i in e["items"])
    assert is_open is not joined  # KiCad's own answer


# ---- the self-check of the confirm


def _ready(tmp_path: Path) -> tuple[Path, dict, bytes]:
    pcb = board(tmp_path, SIGNAL, pour("GND", "B.Cu"), tp("TP1", "SIG"), tp("TP2", "GND", (205, 60)))
    found = propose(pcb, tmp_path)
    assert found["summary"]["moved"] == 2 and found["summary"]["with_via"] == 1, found
    return pcb, found, pcb.read_bytes()


def _refused(tmp_path: Path, pcb: Path, before: bytes, done: dict, reason: str) -> None:
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert reason in done["reason"], done
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def _named(root, name: str, tag: str | None = None):
    return next(n for n in root.children if not n.is_atom and n.name == name and (tag is None or raw_geometry.direct_uuid(n) == uid(tag)))


def _gnd_track(root):
    return next(n for n in root.children if not n.is_atom and n.name == "segment" and n.find("net").values[-1] in (3, "GND"))


def test_a_write_that_is_not_the_plan_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, found, before = _ready(tmp_path)
    real = placement_anchor._set_at
    monkeypatch.setattr(placement_anchor, "_set_at", lambda node, x, y: real(node, x + 0.01, y))
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    _refused(tmp_path, pcb, before, done, "do not read back")
    assert "TP1 (at)" in done["mismatches"]["items"][0]["item"]


@pytest.fixture(scope="module")
def written(tmp_path_factory) -> dict:
    """A placement as ``_write`` leaves it for the check, on disk."""
    tmp = tmp_path_factory.mktemp("written")
    pcb, found, _before = _ready(tmp)
    entry = tpp._PENDING.claim(found["revision_token"], pcb, drift_reason="")[0]
    state = tpp._write(pcb, entry, tmp / "copy", None, None)
    return state | {"report": kicad_cli.run_drc(state["pcb"])}


_SET = write_layer.set_number


@pytest.mark.parametrize(("change", "what"), [
    (lambda r: None, None),
    (lambda r: _SET(_named(r, "footprint", "TP1").find("at"), 1, 80.001), "TP1 (at)"),
    (lambda r: r.children.remove(_named(r, "footprint", "TP1")), "TP1 (at)"),
    (lambda r: _named(r, "footprint", "TP1").find("at").append(write_layer.number(90)), "another node"),
    (lambda r: _SET(_named(r, "via").find("drill"), 0, 0.25), "via of TP2"),
    (lambda r: r.children.remove(_named(r, "via")), "via of TP2"),
    (lambda r: _SET(_gnd_track(r).find("width"), 0, 0.3), "track of TP2"),
    (lambda r: _SET(_gnd_track(r).find("end"), 0, 150.5), "track of TP2"),
    (lambda r: r.children.remove(_named(r, "gr_rect")), "another node"),
    (lambda r: _SET(_named(r, "footprint", "TP1").find("pad").find("size"), 0, 1.1), "another node"),
    (lambda r: _SET(_named(r, "zone").find("min_thickness"), 0, 0.3), "another node"),
    (lambda r: r.append(parse_string(seg("OTHER", (140, 94), (141, 94))[0])), "another node"),
])
def test_each_difference_from_the_plan_is_found(written: dict, change, what: str | None) -> None:
    root = write_layer.load(written["pcb"])
    change(root)
    wrong = tpp._read_back("b", root, written["moves"], written["before"])
    assert (any(what in m["item"] for m in wrong) if what else wrong == []), wrong


def _checks(written: dict, hook=lambda report: report) -> dict:
    """The confirm's check on the written copy, with its kicad-cli DRC report passed through ``hook``."""
    return tpp._verify(written["pcb"].parent, written | {"drc": lambda pcb: hook(copy.deepcopy(written["report"]))})


def _refusal(written: dict, hook=lambda report: report) -> str:
    with pytest.raises(checkpoint.NotVerified) as caught:
        _checks(written, hook)
    assert caught.value.mismatches
    return caught.value.reason


def test_the_check_passes_on_what_was_written(written: dict) -> None:
    done = _checks(written)
    assert [m["reference"] for m in done["placed"]] == ["TP1", "TP2"] and not {"SIG", "GND"} & set(done["unconnected_after"])


def test_a_spot_that_does_not_fit_is_refused(written: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tpp._Board, "fits", lambda self, tp, own: False)
    assert "do not fit" in _refusal(written)


def test_a_new_drc_error_is_refused_and_a_warning_is_not(written: dict) -> None:
    def with_finding(severity: str):
        finding = {"type": "clearance", "severity": severity, "description": "new", "items": [{"description": "pad", "pos": {"x": 1, "y": 2}}]}
        return lambda r: r | {"violations": [*r["violations"], finding]}
    assert "new error-level DRC" in _refusal(written, with_finding("error"))
    assert _checks(written, with_finding("warning"))["placed"]


def test_a_link_that_opened_behind_one_that_closed_is_refused(written: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tpp.net_groups, "opened", lambda before, after: [{"net": "SIG", "before": 1, "after": 1, "text": "SENTINEL"}])
    assert "net SIG: SENTINEL" in _refusal(written)
    monkeypatch.undo()
    assert "groups" in written["before"] and _checks(written)["placed"]


def test_a_net_whose_count_does_not_fall_by_the_placed_testpoint_is_refused(written: dict) -> None:
    ends = [{"uuid": raw_geometry.direct_uuid(n), "description": "track", "pos": {"x": 1, "y": 1}}
            for n in write_layer.load(written["pcb"]).children if not n.is_atom and n.name == "segment" and n.find("net").values[-1] in (4, "SIG")]
    pair = {"type": "unconnected_items", "severity": "error", "description": "u", "items": ends}
    assert written["before"]["isolated"] == {"SIG": 1, "GND": 1}
    assert len(written["before"]["unconnected"]["SIG"]) == 1  # so one open item is no rise, but no fall either
    assert "more unconnected items than the move allows" in _refusal(written, lambda r: r | {"unconnected_items": [*r["unconnected_items"], pair]})


@pytest.mark.parametrize(("kind", "count", "refused"), [("drill_out_of_range", 199, True), ("drill_out_of_range", 198, False), ("clearance", 199, False), ("clearance", 499, True)])
def test_a_drc_list_that_kicad_cut_proves_nothing(written: dict, kind: str, count: int, refused: bool) -> None:
    found = [{"type": kind, "severity": "error", "description": "old", "items": [{"description": f"via {i}", "pos": {"x": i, "y": 2}}]} for i in range(count)]
    full = written["report"] | {"violations": [*written["report"]["violations"], *found]}
    before = written["before"]["errors"] | {"violations": [v | {"reported": v} for v in full["violations"] if v["severity"] == "error"]}
    known = written | {"before": written["before"] | {"errors": before}}

    def cut(report):
        return report | {"violations": [*(v for v in report["violations"] if v["type"] != kind), *found]}
    if refused:
        with pytest.raises(checkpoint.Failed, match=f"stops listing {kind} at {count}") as caught:
            _checks(known, cut)
        assert caught.value.status == "incomplete"
    else:
        assert _checks(known, cut)["placed"]
    warnings = [f | {"severity": "warning", "type": "silk_overlap"} for f in found]
    assert _checks(written, lambda r: r | {"violations": [*r["violations"], *warnings]})["placed"]


def test_a_drc_that_fails_proves_nothing(written: dict) -> None:
    def broken(_report):
        raise kicad_cli.KicadCliError("crashed")
    assert "could not run" in _refusal(written, broken)


def test_an_unconnected_item_that_names_the_testpoint_is_refused(written: dict) -> None:
    sig, gnd = written["moves"]
    root = write_layer.load(written["pcb"])
    track = next(raw_geometry.direct_uuid(n) for n in root.children if not n.is_atom and n.name == "segment" and n.find("net").values[-1] in (4, "SIG"))
    zone = raw_geometry.direct_uuid(_named(root, "zone"))
    two = {"SIG": ["one", "two"], "GND": ["one", "two"]}  # so the count itself is right
    state = written | {"before": written["before"] | {"unconnected": written["before"]["unconnected"] | two}}

    def open_end(report: dict, *ends: str) -> dict:
        items = [{"uuid": u, "description": "end", "pos": {"x": 1, "y": 1}} for u in ends]
        return report | {"unconnected_items": [*report["unconnected_items"], {"type": "unconnected_items", "severity": "error", "description": "u", "items": items}]}
    for other, end in ((track, uid("TP1/p")), (zone, uid("TP2/p")), (zone, gnd["via_uuid"]), (zone, gnd["track_uuid"])):
        assert "their connection is not proven" in _refusal(state, lambda r, other=other, end=end: open_end(r, other, end))
    elsewhere = _refusal(state, lambda r: open_end(r, track, track))  # names no test point; the board has no such link, and a real one is in the next test
    assert "their connection is not proven" not in elsewhere and "geometry gives" in elsewhere
    assert sig["net"] == "SIG"


def test_a_net_that_stays_open_elsewhere_can_still_take_its_testpoint(tmp_path: Path) -> None:
    pcb = board(tmp_path, SIGNAL, seg("SIG", (138, 94), (139, 94)), tp("TP1", "SIG"))
    done = tpp.confirm_testpoint_placement(pcb, propose(pcb, tmp_path)["revision_token"])
    assert done["status"] == "placed" and done["unconnected_after"]["SIG"] == 1, done


def test_a_changed_board_is_refused(tmp_path: Path) -> None:
    pcb, found, _before = _ready(tmp_path)
    root = write_layer.load(pcb)
    root.append(parse_string(seg("OTHER", (140, 94), (141, 94))[0]))
    write_layer.save(root, pcb)
    assert "changed since the proposal" in tpp.confirm_testpoint_placement(pcb, found["revision_token"])["reason"]


def test_the_confirm_result_feeds_the_changed_copper_check(tmp_path: Path) -> None:
    pcb, found, _before = _ready(tmp_path)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    out = changed_copper.check_changed_copper(done["output_pcb"], confirm_result=done)
    assert out["summary"]["changed_items"] == 4 and not out["violations"], out


def test_no_seam_is_reachable_from_the_tools() -> None:
    from boardproof.toolsets import placement

    source = inspect.getsource(placement)
    assert "def confirm_testpoint_placement(pcb_path: str, revision_token: str, width_paths: dict | None = None) -> dict:" in source


@pytest.mark.parametrize(("side", "width", "status"), [("F", 1.0, "proposed"), ("B", 14.0, "nothing_to_do")])
def test_a_part_without_a_courtyard_counts_with_its_copper_on_its_own_side(tmp_path: Path, side: str, width: float, status: str) -> None:
    """J9's pad is 1 mm wide on the front and 14 mm on the back, where it covers the track of SIG (issue 601)."""
    wide = (f'(footprint "X:J9" (layer "{side}.Cu") (uuid "{uid("J9")}") (at 148 81.6) (property "Reference" "J9" (at 0 0 0) (layer "{side}.Fab"))'
            f' (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (uuid "{uid("J9/p")}")'
            ' (padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1 1)) (layer "B.Cu" (shape rect) (size 14 1)))))')
    pcb = board(tmp_path, seg("SIG", (151, 80.6), (153, 80.6), layer=f"{side}.Cu"), tp("TP1", "SIG", layer=side), wide)
    [part] = [p for p in placement_anchor.read_parts(write_layer.load(pcb)) if p.reference == "J9"]
    area = tpp._courtyards(part, [])[part.side].bounds
    assert area[2] - area[0] == pytest.approx(width)
    found = propose(pcb, tmp_path)
    assert found["status"] == status, found


def test_a_pad_whose_copper_is_not_measured_is_named_with_its_footprint(tmp_path: Path) -> None:
    text = ('(footprint "X:J9" (layer "B.Cu") (at 148 81.6) (property "Reference" "J9" (at 0 0 0) (layer "B.Fab"))'
            ' (pad "2" smd rect (at 0 0) (size 1 1) (layers "B.Cu"))'
            ' (pad "1" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 1 1)))))')
    [part] = [p for p in placement_anchor.read_parts(write_layer.load(board(tmp_path, text))) if p.reference == "J9"]
    with pytest.raises(raw_geometry.RawGeometryError, match="footprint J9 pad 1: .*not measured"):
        tpp._courtyards(part, [])
