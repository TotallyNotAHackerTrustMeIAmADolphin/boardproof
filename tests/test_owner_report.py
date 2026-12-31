"""Issue 803: ``tell_the_owner``, what the owner has to be told before a board is ordered, and copper near the board edge.

The board with every kind of finding is the ``verify_pass_base`` fixture, changed through the write layer and graded by the
real ``kicad-cli``. Only the tests of how many findings are put into sentences build the result by hand.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.client import Client

from boardproof import copper_edge, kicad_cli, output_detail, own_warnings, owner_report, verify_board, write_layer
from boardproof import pre_order_check as poc
from boardproof.server import build_server
from tests.test_pre_order_check import _baseline, _project, _set_project
from tests.test_silk_overlap import _board, _uid


def _text(section: dict) -> str:
    assert section["count"] == len(owner_report.every_entry(section))
    assert section["note"] in (owner_report.NOTE, owner_report.PRE_ORDER_NOTE)
    return "\n".join(owner_report.every_entry(section))


def _one(section: dict, *words: str) -> str:
    found = [e for e in owner_report.every_entry(section) if all(w in e for w in words)]
    assert len(found) == 1, f"{words}: {_text(section)}"
    return found[0]


# --------------------------------------------------------------------------- the copper near the edge


def _zone(x: float, layer: str = "F.Cu", name: str = "z1") -> str:
    """A zone of net +5V whose stored fill reaches ``x``; the outline of ``_board`` ends at x = 161."""
    pts = f"(pts (xy 155 80) (xy {x} 80) (xy {x} 84) (xy 155 84))"
    return (f'(zone (net "+5V") (layer "{layer}") (uuid "{_uid(name)}") (hatch edge 0.5) (connect_pads (clearance 0.5))'
            f' (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon {pts})'
            f' (filled_polygon (layer "{layer}") {pts}))')


def _edge_board(tmp_path: Path, name: str, items: list[str]) -> Path:
    pcb = _board(tmp_path, name, [])
    root = write_layer.load(pcb)
    for text in items:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def test_a_zone_fill_close_to_the_edge_is_found_with_its_net_and_distance_and_a_far_one_is_not(tmp_path: Path) -> None:
    near = copper_edge.find_copper_near_edge(_edge_board(tmp_path, "near", [_zone(160.99)]), 0.2)
    [found] = near["findings"]
    assert near["status"] == "complete" and (found["kind"], found["net"], found["layer"]) == ("zone_fill", "+5V", "F.Cu")
    assert found["distance_mm"] == 0.01 and found["position_mm"][0] == 160.99
    assert copper_edge.find_copper_near_edge(_edge_board(tmp_path, "far", [_zone(160.8)]), 0.2)["findings"] == []
    [out] = copper_edge.find_copper_near_edge(_edge_board(tmp_path, "out", [_zone(162)]), 0.2)["findings"]
    assert out["distance_mm"] == 0.0


def test_an_outline_that_cannot_be_read_is_never_no_copper_near_the_edge(tmp_path: Path) -> None:
    pcb = _edge_board(tmp_path, "open", [_zone(160.99)])
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.name.startswith("gr_")]:
        root.remove(node)
    write_layer.save(root, pcb)
    assert copper_edge.find_copper_near_edge(pcb, 0.2)["status"] == "incomplete"
    said = owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    _one(said, "Could not be checked: copper near the board edge")


def test_the_list_and_the_pre_order_item_name_the_fill_that_the_boards_own_rule_lets_pass(tmp_path: Path) -> None:
    pcb = _edge_board(tmp_path, "rule", [_zone(160.99)])
    said = owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    entry = _one(said, "closer to the board edge")
    assert "the 0.2 mm of JLCPCB" in entry and "stored in the file" in entry and "copper pour of net +5V on F.Cu" in entry and "0.01 mm" in entry
    graded = {"verdict": "PASS", "violations": [], "incomplete_reasons": []}
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), graded, False)
    assert item["state"] == "findings" and item["copper_near_edge_count"] == 1, item
    assert any("closest 0.01 mm" in r for r in item["reasons"]), item["reasons"]


_LIMIT = 0.2
_SHAPES = {"circle": (2.0, 2.0), "rect": (2.0, 1.0), "oval": (2.0, 1.0), "roundrect": (2.0, 1.0)}


def _reach(shape: str, angle: float) -> float:
    """How far the copper of the pad reaches towards +x from its centre, worked out by hand."""
    w, h = _SHAPES[shape]
    c, s = abs(math.cos(math.radians(angle))), abs(math.sin(math.radians(angle)))
    r = {"circle": w / 2, "rect": 0.0, "oval": h / 2, "roundrect": 0.25 * h}[shape]
    return (w / 2 - r) * c + (h / 2 - r) * s + r


def _footprint(ref: str, pad: str, x: float, y: float) -> str:
    return (f'(footprint "T:{ref}" (layer "F.Cu") (uuid "{_uid(ref)}") (at {x} {y} 0)'
            f' (property "Reference" "{ref}" (at 0 0 0) (layer "F.Fab") (uuid "{_uid(ref + "/ref")}")'
            f' (effects (font (size 1 1) (thickness 0.15)))) {pad})')


def _pad(ref: str, shape: str, angle: float, size: tuple[float, float] = (2.0, 1.0), extra: str = "") -> str:
    ratio = " (roundrect_rratio 0.25)" if shape == "roundrect" and "no_ratio" not in extra else ""
    extra = extra.replace("no_ratio", "")
    return (f'(pad "1" smd {shape} (at 0 0 {angle}) (size {size[0]} {size[1]}) (layers "F.Cu"){ratio}{extra}'
            f' (uuid "{_uid(ref + "/1")}"))')


@pytest.mark.parametrize("angle", [0, 45])
def test_each_exact_pad_shape_is_near_the_edge_exactly_when_kicad_says_so(tmp_path: Path, angle: int) -> None:
    items, close = [], set()
    for n, (shape, gap) in enumerate((s, g) for s in _SHAPES for g in (_LIMIT - 0.01, _LIMIT + 0.01)):
        ref = f"P{n}"
        x = round(161 - gap - _reach(shape, angle), 6)
        items.append(_footprint(ref, _pad(ref, shape, angle, _SHAPES[shape]), x, 79.5 + n * 2.3))
        if gap < _LIMIT:
            close.add(_uid(ref + "/1"))
    pcb = _edge_board(tmp_path, f"shapes{angle}", items)
    write_layer.save_project({"board": {"design_settings": {"rules": {"min_copper_edge_clearance": _LIMIT}}}},
                             pcb.with_suffix(".kicad_pro"))
    kicad = {i["uuid"] for v in kicad_cli.run_drc(pcb)["violations"] if v["type"] == "copper_edge_clearance" for i in v["items"]}
    found = copper_edge.find_copper_near_edge(pcb, _LIMIT)["findings"]
    assert {f["item"] for f in found} == close == kicad & {_uid(f"P{n}/1") for n in range(8)}
    assert all(f["exact"] and f["distance_mm"] == pytest.approx(_LIMIT - 0.01, abs=0.001) for f in found), found


@pytest.mark.parametrize(("shape", "extra"), [
    ("trapezoid", " (rect_delta 0 0.2)"), ("roundrect", "no_ratio"), ("roundrect", " (chamfer_ratio 0.2) (chamfer top_left)"),
    ("rect", " (remove_unused_layers yes)"), ("custom", " (options (clearance outline) (anchor rect)) (primitives)"),
], ids=["trapezoid", "no ratio", "chamfered", "removed rings", "custom"])
def test_a_pad_whose_outline_is_not_read_may_be_close_and_is_never_said_to_be(tmp_path: Path, shape: str, extra: str) -> None:
    pcb = _edge_board(tmp_path, "unsure", [_footprint("P1", _pad("P1", shape, 0, extra=extra), 159.95, 87)])
    [found] = copper_edge.find_copper_near_edge(pcb, _LIMIT)["findings"]
    assert found["exact"] is False and "distance_mm" not in found and found["at_least_mm"] <= 0.06, found
    said = owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    assert "exact outline is not measured" in _one(said, "MAY be closer")
    assert "ON or PAST" not in _text(said) and "item(s) lie closer" not in _text(said)
    graded = {"verdict": "PASS", "incomplete_reasons": []}
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), graded, False)
    assert any("may be closer" in r for r in item["reasons"]) and not any("the closest" in r for r in item["reasons"])
    clear = _edge_board(tmp_path, "clear", [_footprint("P1", _pad("P1", shape, 0, extra=extra), 158, 87)])
    assert copper_edge.find_copper_near_edge(clear, _LIMIT)["findings"] == []


@pytest.mark.parametrize("layer", ["F.Mask", "F.SilkS"])
def test_a_zone_that_is_no_copper_is_never_named(tmp_path: Path, layer: str) -> None:
    pcb = _edge_board(tmp_path, "mask", [_zone(162, layer)])
    assert copper_edge.find_copper_near_edge(pcb, _LIMIT)["findings"] == []
    assert copper_edge.find_copper_outside_edge(pcb)["findings"] == []


def test_copper_past_the_outline_has_its_own_sentence_and_a_stale_pour_is_said(tmp_path: Path) -> None:
    pcb = _edge_board(tmp_path, "past", [_zone(162), _zone(160.99, "B.Cu", "z2")])
    stale = {"zones": [{"uuid": _uid("z2"), "comparison": "stale"}]}
    said = owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers, stored_fill=stale))
    assert "cutting the board will cut this copper" in _one(said, "ON or PAST the board outline")
    assert "a refill would change it" in _one(said, "closer to the board edge")
    assert "a refill would change it" not in _text(owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers)))


# --------------------------------------------------------------------------- a board with every kind


def _faulty(tmp_path: Path) -> Path:
    pcb = _project(tmp_path)

    def change(data: dict) -> None:
        design = data["board"]["design_settings"]
        design.setdefault("rule_severities", {})["clearance"] = "ignore"  # a check switched off
        design["rules"].update(min_clearance=0.05, min_copper_edge_clearance=0.01)  # looser than the fab
        data["net_settings"]["classes"][0]["track_width"] = 1.0  # every track is now narrower than its class

    _set_project(pcb, change)
    root = write_layer.load(pcb)
    footprint = next(c for c in root.children if not c.is_atom and c.name == "footprint")
    for field in [c for c in footprint.children if not c.is_atom and c.name == "property"]:
        if field.values[0] == "Value":  # schematic and board differ
            field.set_atom(1, "47k")
    write_layer.save(root, pcb)
    return pcb


def test_every_listed_kind_is_one_sentence_of_the_list_of_verify_board(tmp_path: Path) -> None:
    pcb = _faulty(tmp_path)
    result = verify_board.verify_board(pcb, parity="required", baseline_path=_baseline(pcb, tmp_path))
    assert "tell_the_owner" not in result  # only the tool's answer carries it
    said = verify_board.owner_section(result, pcb)
    assert "clearance" in _one(said, "switched off in the project settings")
    looser = _one(said, "looser than the limits of JLCPCB (assumed, with 1 oz copper; another fab may differ)")
    assert "clearance 0.05 mm" in looser and "edge clearance 0.01 mm" in looser
    assert " mm instead of 1.0 mm" in _one(said, "narrower than their net class")
    _one(said, "did not run the schematic check (ERC)", "part number")


def test_the_pre_order_check_says_the_list_once_and_adds_what_it_alone_checks(tmp_path: Path) -> None:
    pcb = _faulty(tmp_path)
    result = poc.run_pre_order_check(pcb, tmp_path / "order", parity="required",
                                     not_applicable={"decoupling_distance": "no IC on the board"})
    said = result["tell_the_owner"]
    _one(said, "switched off in the project settings", "clearance")
    _one(said, "narrower than their net class")
    _one(said, "Parts list", "neither an LCSC number")
    _one(said, "Order files compared with the board could not be completed")
    _one(said, "Decoupling capacitors", "no IC on the board")
    assert "did not run the schematic check" not in _text(said)
    assert json.dumps(result).count('"tell_the_owner"') == 1
    # issue 847: the three lists, and what only stands against an order in the first
    stands, small, unknown = ("\n".join(said[key]) for key in ("entries", "small_or_to_judge", "not_known"))
    assert "switched off in the project settings" in small and "narrower than their net class" in small
    assert "copper check clearance is set to ignore" in stands and "neither an LCSC number" in stands
    assert "no IC on the board" in unknown and "the design rules were not recorded" in unknown
    assert "Order files compared with the board could not be completed" in unknown


def test_a_board_without_findings_has_no_finding_sentence_and_still_says_what_did_not_run(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(
        min_copper_edge_clearance=0.5, min_via_annular_width=0.2, min_hole_to_hole=0.5))
    result = verify_board.verify_board(pcb, parity="required", baseline_path=_baseline(pcb, tmp_path))
    said = _text(verify_board.owner_section(result, pcb))
    assert result["verdict"] == "PASS", result
    for absent in ("switched off", "looser", "narrower", "closer to the board edge", "could not certify", "missing"):
        assert absent not in said, said
    assert "did not run the schematic check (ERC)" in said and "no go-ahead" in owner_report.NOTE


def test_findings_of_schematic_parity_and_part_fields_are_said(tmp_path: Path) -> None:
    item = {"description": "Footprint R1", "pos": {"x": 1.0, "y": 2.0}}
    result = {"runs": 1, "lowered_checks": [], "parity": {"status": "required", "renamed_nets": []},
              "under_width": {"status": "checked", "items": []}, "rule_loosening": {"status": "none_found"},
              "warnings": [{"type": "footprint_symbol_field_mismatch", "items": [item]},
                           {"type": "footprint_symbol_mismatch", "items": [item],
                            "description": "L:A doesn't match footprint given by symbol (L:B)"},
                           {"type": "silk_overlap", "items": [item]}],
              own_warnings.KEY: {"kinds": []}}
    said = owner_report.section(owner_report.gate_entries(result))
    assert said["count"] == 2, said
    assert "Footprint R1 at (1, 2)" in _one(said, "part number", "wrong part may be bought")
    _one(said, "footprint on the board is not the one the schematic names")
    renamed = result | {"parity": {"status": "required", "renamed_nets": [{"board_net": "A", "schematic_net": "/A"}]},
                        "warnings": [{"type": "net_conflict", "items": [item]}]}
    assert "the wiring is the same" in _one(owner_report.section(owner_report.gate_entries(renamed)), "Schematic and board")


@pytest.mark.parametrize("description, words, consequence", [
    ("Value (10K) doesn't match symbol value (47K)", "the value of a part differs", "wrong part may be bought or fitted"),
    ("L:A doesn't match footprint given by symbol (L:B)", "footprint on the board is not the one", "wrong package"),
    # kicad-cli 10.0.9 `drc --schematic-parity` writes these two
    ("Footprint attributes don't match symbol: 'Do not populate' settings differ", "a part setting", "against the schematic"),
    ("Footprint attributes don't match symbol: 'Exclude from bill of materials' settings differ", "a part setting",
     "against the schematic"),
    ("Valeur (10K) differente", "a footprint, a value or a part setting differs", "bought or assembled"),
])
def test_a_mismatch_of_symbol_and_footprint_says_what_differs(description: str, words: str, consequence: str) -> None:
    item = {"description": "Footprint R1", "pos": {"x": 1.0, "y": 2.0}}
    result = {"runs": 1, "lowered_checks": [], "parity": {"status": "required", "renamed_nets": []},
              "under_width": {"status": "checked", "items": []}, "rule_loosening": {"status": "none_found"},
              "warnings": [{"type": "footprint_symbol_mismatch", "description": description, "items": [item]}],
              own_warnings.KEY: {"kinds": []}}
    said = _one(owner_report.section(owner_report.gate_entries(result)), "Schematic and board differ")
    assert words in said and consequence in said, said
    assert ("wrong package" in said) == ("wrong package" in consequence), said


def test_very_many_findings_are_counted_and_the_size_limit_cuts_nothing_of_the_list(tmp_path: Path) -> None:
    item = {"description": "Track [N] on F.Cu " + "x" * 200, "pos": {"x": 1.0, "y": 2.0}}
    result = {"runs": 1, "parity": {"status": "required"}, "rule_loosening": {"status": "none_found"},
              "violations": [{"type": f"kind_{n % 30}", "description": "d" * 300, "items": [item]} for n in range(3000)],
              "warnings": [{"type": f"warn_{n}", "items": [item]} for n in range(200)],
              "unconnected": [{"net": f"/net{n}"} for n in range(500)],
              "lowered_checks": [{"check": f"check_{n}", "severity": "ignore"} for n in range(60)],
              "under_width": {"status": "checked", "items": [
                  {"net": "N", "layer": "F.Cu", "start": [0, 0], "delivered_mm": 0.1, "required_mm": 0.2}] * 5000},
              "incomplete_reasons": [f"reason {n} " + "y" * 400 for n in range(50)], own_warnings.KEY: {"kinds": []}}
    said = owner_report.section(owner_report.gate_entries(result))
    assert said["count"] < 20 and all(len(e) <= owner_report.MAX_SENTENCE for e in said["entries"]), said["count"]
    assert "500 connection(s)" in _text(said) and "and 497 more: " in _text(said)
    assert "22 further kind(s)" in _text(said) and "5000 track or via item(s)" in _text(said)
    complete = {"verdict": "FAIL", "tell_the_owner": said, "violations": result["violations"]}
    answer = output_detail.limited(complete, project=tmp_path)
    assert answer["tell_the_owner"] == said and output_detail.size(answer) <= output_detail.ANSWER_LIMIT
    assert list(answer)[:2] == ["verdict", "tell_the_owner"]


def test_a_new_kind_of_the_table_reaches_the_list_and_a_cosmetic_one_does_not(monkeypatch) -> None:
    kinds = (own_warnings.Kind("open_hole", "check_vias_in_pads", None, "solder runs into the hole"),
             own_warnings.Kind("tidy", "propose_track_cleanup", None, None))
    monkeypatch.setattr(own_warnings, "KINDS", kinds)
    rows = [{"kind": k.name, "status": "read", "count": 2, "places": [{"net": "N", "layer": "F.Cu", "at": [1, 2]}], "tool": k.tool}
            for k in kinds]
    result = {"runs": 1, "parity": {"status": "required"}, "lowered_checks": [], "rule_loosening": {"status": "none_found"},
              "under_width": {"status": "checked", "items": []}, own_warnings.KEY: {"kinds": rows}}
    said = owner_report.section(owner_report.gate_entries(result))
    assert said["count"] == 1 and "open hole" in _one(said, "solder runs into the hole", "net N on F.Cu")
    rows[1] = {"kind": "tidy", "status": "not_read", "reason": "boom", "tool": "t"}
    _one(owner_report.section(owner_report.gate_entries(result)), "tidy", "did not run", "boom")


def test_a_part_that_fails_is_said_and_the_verdict_stays(tmp_path: Path, monkeypatch) -> None:
    pcb = _project(tmp_path)
    result = verify_board.verify_board(pcb, parity="required", baseline_path=_baseline(pcb, tmp_path))
    with monkeypatch.context() as broken:
        broken.setattr(owner_report, "_under_width", lambda result: 1 / 0)
        one = verify_board.owner_section(result, pcb)
    with monkeypatch.context() as broken:
        broken.setattr(owner_report, "for_gate", lambda result, path: 1 / 0)
        all_gone = verify_board.owner_section(result, pcb)
    assert result["verdict"] == "PASS"
    _one(one, "Could not be checked: track widths", "ZeroDivisionError")
    _one(all_gone, "could not be made")


def test_a_board_that_could_not_be_graded_says_that_nothing_is_known(tmp_path: Path) -> None:
    gone = tmp_path / "gone.kicad_pcb"
    result = verify_board.verify_board(gone, parity="not_applicable", parity_reason="x")
    _one(verify_board.owner_section(result, gone), "could not grade the board")


@pytest.mark.asyncio
async def test_the_answer_of_the_tool_carries_the_list(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    async with Client(build_server(), mode="auto") as client:
        answer = await client.call_tool("verify_board", {"pcb_path": str(pcb), "parity": "required"})
    result = answer.structured_content or json.loads(answer.content[0].text)
    _one(result["tell_the_owner"], "did not run the schematic check (ERC)")
    assert list(result)[0] == "verdict"


def _graded(**changed) -> dict:
    return {"runs": 1, "parity": {"status": "required"}, "lowered_checks": [], "rule_loosening": {"status": "none_found"},
            "under_width": {"status": "checked", "items": []}, own_warnings.KEY: {"kinds": []}} | changed


def _said(**changed) -> dict:
    return owner_report.section(owner_report.gate_entries(_graded(**changed)))


def test_a_stale_pour_a_net_difference_a_loosened_rule_and_what_was_not_read_are_said() -> None:
    _one(_said(stored_fill={"findings": ["stored fill: zone A is stale"]}), "out of date", "zone A")
    _one(_said(net_differences=[{"kind": "segment", "uuid": "u1"}]), "does not give that copper", "segment u1")
    loosened = {"status": "loosened", "summary": {"loosened": 1, "unproven": 0},
                "changes": [{"area": "netclass", "subject": "Default", "before": 0.2, "after": 0.1}]}
    _one(_said(rule_loosening=loosened), "1 rule setting(s) were loosened", "netclass Default 0.2 -> 0.1")
    _one(_said(lowered_checks=None), "switched off could not be read")
    _one(_said(parity={"status": "not_applicable", "reason": "why"}), "were not compared", "why")


def test_a_severity_of_a_custom_rule_is_not_said_to_switch_the_check_off() -> None:
    said = _said(lowered_checks=[{"check": "clearance", "severity": "ignore", "set_by": 'rule "hv only"'}])
    assert 'rule "hv only" sets clearance to ignore' in _one(said, "conditions match")
    assert "switched off" not in _text(said)


def test_a_capped_kind_is_a_lower_bound_and_an_unrun_comparison_is_named_first() -> None:
    finding = {"type": "clearance", "description": "d", "items": []}
    assert "at least 1 error(s)" in _one(_said(violations=[finding], list_complete=False), "clearance")
    reasons = ["a " * 30, "b " * 30, "c " * 30, "the schematic could not be read"]
    assert "the schematic could not be read" in _one(_said(incomplete_reasons=reasons), "could not certify")


def test_the_pre_order_list_says_that_the_schematic_was_not_compared(tmp_path: Path) -> None:
    item = {"state": "incomplete", "reasons": ["verify_board did not compare the board with x.kicad_sch: other name"]}
    said = owner_report.for_pre_order(_graded(), {"board_gate": item}, tmp_path / "gone.kicad_pcb", "jlcpcb",
                                      owner_report.own_layers)
    _one(said, "did not compare the board with x.kicad_sch")


def test_the_size_guard_that_cuts_other_lists_to_a_few_leaves_the_whole_list(tmp_path: Path) -> None:
    said = owner_report.section([f"sentence {n}." for n in range(14)])
    complete = {"verdict": "FAIL", "tell_the_owner": said, **{k: ["x" * 2000] * 50 for k in "abc"}}
    answer = output_detail.limited(complete, project=tmp_path)
    assert len(answer["a"]) < 14 and answer["tell_the_owner"] == said


@pytest.mark.parametrize(("shape", "extra", "word"), [
    ("rect", "", "1 copper item(s) lie closer"), ("trapezoid", " (rect_delta 0 0.2)", "1 pad(s) or via(s) may be closer"),
])
def test_a_pad_on_two_layers_is_counted_once_and_named_once(tmp_path: Path, shape: str, extra: str, word: str) -> None:
    pad = (f'(pad "1" thru_hole {shape} (at 0 0 0) (size 2 1) (drill 0.5) (layers "*.Cu"){extra} (uuid "{_uid("P1/1")}"))')
    pcb = _edge_board(tmp_path, "tht", [_footprint("P1", pad, 159.95, 87)])
    assert len(copper_edge.find_copper_near_edge(pcb, _LIMIT)["findings"]) == 2  # a row per copper layer
    graded = {"verdict": "PASS", "incomplete_reasons": []}
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), graded, False)
    assert any(r.startswith(word) for r in item["reasons"]), item["reasons"]
    said = owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    [entry] = [e for e in said["entries"] if "board edge than" in e]
    assert entry.startswith("1 ") and entry.count("pad of P1") == 1, entry


def test_a_pad_with_an_exact_and_an_unread_layer_is_said_as_close_and_not_as_may(tmp_path: Path) -> None:
    stack = ('(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 0.9 0.9))'
             ' (layer "B.Cu" (shape roundrect) (size 2 1)))')
    pad = f'(pad "1" thru_hole rect (at 0 0 0) (size 2 1) (drill 0.5) (layers "*.Cu") {stack} (uuid "{_uid("P1/1")}"))'
    pcb = _edge_board(tmp_path, "mixed", [_footprint("P1", pad, 159.95, 87)])
    rows = copper_edge.find_copper_near_edge(pcb, _LIMIT)["findings"]
    assert {r["exact"] for r in rows} == {True, False}, rows
    graded = {"verdict": "PASS", "incomplete_reasons": []}
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), graded, False)
    assert any(r.startswith("1 copper item(s) lie closer") for r in item["reasons"]), item["reasons"]
    assert not any("may be closer" in r for r in item["reasons"]), item["reasons"]
    assert all("physical" not in r for r in item["copper_near_edge"]), item["copper_near_edge"]
    said = owner_report.section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    _one(said, "item(s) lie closer")
    assert "MAY be closer" not in _text(said)
