"""Issue 893: the placement checks read outlines, pads and board sides as KiCad does, and do not answer clean about
what they cannot read. One board per fault; ``test_kicad_says_the_same`` holds KiCad's own answer."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.placement import DesignRules
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, placement_conflicts, write_layer
from boardproof.toolsets import verification
from tests.two_sided_board import board, courtyard, fp, npth, pth, smd

TOOLS = ("pcb_check_placement", "pcb_check_collisions")
RULES = {"courtyards_overlap": "courtyard_overlap", "pth_inside_courtyard": "courtyard_overlap",
         "clearance": "pad_clearance", "shorting_items": "pad_clearance"}


def _tool(name: str):
    mcp = MCPServer("test")
    verification.build(mcp)
    return mcp._tool_manager.get_tool(name).fn


def _rows(out: dict, tool: str) -> list[tuple[str, tuple[str, ...]]]:
    rows = out["violations" if tool == "pcb_check_placement" else "collisions"]
    return sorted((r["type"], tuple(sorted(r["components"]))) for r in rows)


def _pad(x: float, y: float, w: float, h: float, net: str = "", angle: float = 0, extra: str = "") -> str:
    netted = f'(net "{net}")' if net else ""
    return f'(pad "1" smd rect (at {x} {y} {angle}) (size {w} {h}) (layers "F.Cu" "F.Mask") {netted} {extra})'


def _circle(radius: float) -> str:
    return f'(fp_circle (center 0 0) (end {radius} 0) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))'


def _line(a: tuple, b: tuple) -> str:
    return (f'(fp_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type solid)) '
            '(layer "F.CrtYd"))')


def _arc(a: tuple, m: tuple, b: tuple) -> str:
    return (f'(fp_arc (start {a[0]} {a[1]}) (mid {m[0]} {m[1]}) (end {b[0]} {b[1]}) '
            '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))')


ROUNDED = (_line((-4, -4), (4, -4)), _arc((4, -4), (5.414, -3.414), (6, -2)), _line((6, -2), (6, 2)),
           _arc((6, 2), (5.414, 3.414), (4, 4)), _line((4, 4), (-4, 4)), _arc((-4, 4), (-5.414, 3.414), (-6, 2)),
           _line((-6, 2), (-6, -2)), _arc((-6, -2), (-5.414, -3.414), (-4, -4)))
CUSTOM = ('(pad "1" smd custom (at 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net "A") (options (clearance outline) '
          '(anchor rect)) (primitives (gr_poly (pts (xy -0.2 -0.2) (xy 5 -0.2) (xy 5 0.2) (xy -0.2 0.2)) (width 0) '
          '(fill yes))))')

FOUND = {
    "round courtyards": ((fp("A", "F", 30, 30, _circle(3)), fp("B", "F", 35.5, 30, _circle(3))), "courtyard_overlap"),
    "a courtyard of lines and arcs": ((fp("A", "F", 30, 30, *ROUNDED), fp("B", "F", 35, 32, courtyard("F", (-1, -1, 1, 1)))),
                                      "courtyard_overlap"),
    "a second outline": ((fp("A", "F", 30, 30, courtyard("F", (-1, -1, 1, 1)), courtyard("F", (5, -1, 11, 1))),
                          fp("B", "F", 38, 31.5, courtyard("F", (-1, -1.3, 1, 1)))), "courtyard_overlap"),
    "turned pads": ((fp("A", "F", 30, 30, _pad(0, 0, 0.4, 3, "A", 90)), fp("B", "F", 33.1, 30, _pad(0, 0, 0.4, 3, "B", 90))),
                    "pad_clearance"),
    "a custom pad": ((fp("A", "F", 30, 30, CUSTOM), fp("B", "F", 34, 30, _pad(0, 0, 1, 1, "B"))), "pad_clearance"),
    "a hole in the other side's courtyard": (
        (fp("A", "F", 30, 30, courtyard("F", (-3, -3, 3, 3)), pth(0, 0)),
         fp("B", "B", 31, 30, courtyard("B", (-3, -3, 3, 3)), smd(0, 2, side="B"))), "courtyard_overlap"),
}
CLEAN = {
    "turned pads with air": (fp("A", "F", 30, 30, _pad(0, 0, 3, 0.4, "A", 90)), fp("B", "F", 30, 33.5, _pad(0, 0, 3, 0.4, "B", 90))),
    "a header pin beside a part on the back": (fp("A", "F", 30, 30, courtyard("F", (-1, -1, 1, 1)), pth(0, 0)),
                                               fp("B", "B", 32.1, 30, courtyard("B", (-1, -1, 1, 1)), smd(0, 0, side="B"))),
    "opposite sides, one part drilled far away": (
        fp("A", "F", 30, 30, courtyard("F", (-6, -6, 6, 6)), pth(-5, 0)), fp("B", "B", 31, 30, courtyard("B", (-2, -2, 2, 2)),
                                                                              smd(0, 0, side="B"))),
    "touching pads of one net": (fp("A", "F", 30, 30, courtyard("F", (-0.4, -0.4, 0.4, 0.4)), _pad(0, 0, 1, 1, "N")),
                                 fp("B", "F", 31, 30, courtyard("F", (-0.4, -0.4, 0.4, 0.4)), _pad(0, 0, 1, 1, "N"))),
}


@pytest.mark.parametrize("name", FOUND)
def test_the_fault_is_found_by_the_three_tools(tmp_path, name):
    footprints, kind = FOUND[name]
    path = board(tmp_path / "b.kicad_pcb", *footprints)
    for tool in TOOLS:
        out = _tool(tool)(path)
        assert (kind, ("A", "B")) in _rows(out, tool), (tool, out)
    b = footprints[1]
    at = b.split("(at ")[1].split(")")[0].split()
    out = _tool("pcb_validate_proposed_placements")(path, {"B": [float(at[0]), float(at[1]), float(at[2])]})
    assert kind in {c["violation_type"] for c in out["collisions"]} and out["is_valid"] is False, out


@pytest.mark.parametrize("name", CLEAN)
def test_no_finding(tmp_path, name):
    path = board(tmp_path / "b.kicad_pcb", *CLEAN[name])
    out = _tool("pcb_check_placement")(path)
    assert out["passed"] is True and out["violations"] == [] and out["status"] == "complete", out


def test_a_proposed_turn_turns_the_pads(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, _pad(0, 0, 0.4, 3, "A")), fp("B", "F", 33.1, 30, _pad(0, 0, 0.4, 3, "B")))
    check = _tool("pcb_validate_proposed_placements")
    assert check(path, {"B": [33.1, 30, 0]})["is_valid"] is True
    assert check(path, {"A": [30, 30, 90], "B": [33.1, 30, 90]})["is_valid"] is False


UNREAD = {
    "an open courtyard": ((fp("A", "F", 30, 30, *ROUNDED[:-1]), fp("B", "F", 60, 30, _pad(0, 0, 1, 1))), "courtyard on F.CrtYd"),
    "a pad known only as a box": (
        (fp("A", "F", 30, 30, CUSTOM.replace("(gr_poly", "(gr_curve (pts (xy 0 0) (xy 2 2) (xy 4 2) (xy 5 0)) (width 0.2)) (gr_poly")
            .replace("(xy 5 -0.2) (xy 5 0.2)", "(xy 0.2 -0.2) (xy 0.2 0.2)")),
         fp("B", "F", 34, 31.5, _pad(0, 0, 1, 1, "B"))), "known only as a box"),
    "a copper drawing near a pad": (
        (fp("A", "F", 30, 30, '(fp_line (start 0 0) (end 4 0) (stroke (width 0.2) (type solid)) (layer "F.Cu"))'),
         fp("B", "F", 34, 30, _pad(0, 0, 1, 1, "B"))), "fp_line on F.Cu"),
}


@pytest.mark.parametrize("name", UNREAD)
def test_what_is_not_read_makes_the_answer_incomplete_by_name(tmp_path, name):
    footprints, words = UNREAD[name]
    path = board(tmp_path / "b.kicad_pcb", *footprints)
    for tool in TOOLS:
        out = _tool(tool)(path)
        assert out["status"] == "incomplete" and words in out["reason"] and out["not_read"], (tool, out)
    out = _tool("pcb_validate_proposed_placements")(path, {})
    assert out["status"] == "incomplete" and out["is_valid"] is not True


def test_the_connector_rule_is_a_hint(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("J1", "F", 100, 100, courtyard("F", (-1, -1, 1, 1)), smd(0, 0)))
    out = _tool("pcb_check_placement")(path)
    assert out["passed"] is True and out["violation_count"] == 0
    assert [(h["type"], h["severity"]) for h in out["hints"]] == [("edge_connector_placement", "info")]
    proposed = _tool("pcb_validate_proposed_placements")(path, {"J1": [100, 100, 0]})
    assert proposed["is_valid"] is True and len(proposed["hints"]) == 1


def test_silk_over_a_pad_is_found(tmp_path):
    silk = '(fp_line (start -1 0) (end 1 0) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))'
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, silk), fp("B", "F", 31, 30, _pad(0, 0, 1, 1)))
    out = _tool("pcb_check_collisions")(path)
    assert ("A", "B") in {(f["footprint"], f["pad_footprint"]) for f in out["silk_over_pads"]["findings"]}


def test_a_partial_part_makes_the_answer_incomplete(tmp_path):
    curve = ('(fp_curve (pts (xy 0 3) (xy 1 4) (xy 2 4) (xy 3 3)) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))')
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, curve))
    out = _tool("pcb_check_collisions")(path)
    assert out["silk_overlaps"]["status"] == "partial"
    assert out["status"] == "incomplete" and "silk_overlaps" in out["reason"]


def test_a_rule_the_project_ignores_is_named(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, courtyard("F", (-1, -1, 1, 1))))
    write_layer.save_project({
        "board": {"design_settings": {"rule_severities": {"courtyards_overlap": "ignore"}}},
        "net_settings": {"meta": {"version": 4}, "classes": [{"name": "Default", "clearance": 0.2}]},
    }, Path(path).with_suffix(".kicad_pro"))
    for tool in TOOLS:
        assert _tool(tool)(path)["kicad_ignores"] == ["courtyards_overlap"]


@pytest.mark.parametrize("name", [*FOUND, *CLEAN])
def test_kicad_says_the_same(tmp_path, name):
    footprints = (FOUND.get(name) or (CLEAN[name],))[0]
    path = board(tmp_path / "b.kicad_pcb", *footprints)
    write_layer.save_project({
        "board": {"design_settings": {"rule_severities": dict.fromkeys(RULES, "error")}},
        "net_settings": {"meta": {"version": 4}, "classes": [{"name": "Default", "clearance": 0.2}]},
    }, Path(path).with_suffix(".kicad_pro"))
    kicad_cli.ensure_kicad_cli_on_path()
    kicad = {RULES[v["type"]] for v in kicad_cli.run_drc(path)["violations"] if v["type"] in RULES}
    # a footprint without courtyard artwork is compared as its pad box, which KiCad's courtyard rules skip
    rows = _tool("pcb_check_placement")(path)["violations"]
    assert {r["type"] for r in rows if "no courtyard artwork" not in r["description"]} == kicad


def test_a_justified_text_over_a_pad_is_possible_not_proven(tmp_path):
    text = ('(fp_text user "X" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15)) (justify left)))')
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, text), fp("B", "F", 31, 30, _pad(0, 0, 1, 1)))
    out = _tool("pcb_check_collisions")(path)["silk_over_pads"]
    assert out["status"] == "complete" and ("A", "B") in {(f["footprint"], f["pad_footprint"]) for f in out["possible"]}
    assert ("A", "B") not in {(f["footprint"], f["pad_footprint"]) for f in out["findings"]}


def test_a_proposed_pose_of_a_footprint_without_pad_and_courtyard_is_applied(tmp_path):
    line = '(fp_line (start 0 0) (end 4 0) (stroke (width 0.3) (type solid)) (layer "F.Cu"))'
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 60, 60, line), fp("B", "F", 34, 30, _pad(0, 0, 1, 1, "B")))
    check = _tool("pcb_validate_proposed_placements")
    assert check(path, {})["status"] == "complete"
    assert check(path, {"A": [34, 30, 0]})["status"] == "incomplete"


def _project(path: str, rules: str | None = None) -> None:
    write_layer.save_project({"net_settings": {"meta": {"version": 4}, "classes": [{"name": "Default", "clearance": 0.2}]}},
                             Path(path).with_suffix(".kicad_pro"))
    if rules:
        write_layer.save_bytes(f"(version 1)\n{rules}\n".encode(), Path(path).with_suffix(".kicad_dru"), verify=lambda _p: None)


def _types(path: str) -> set[str]:
    return {r["type"] for r in _tool("pcb_check_placement")(path)["violations"]}


def test_a_courtyard_clearance_rule_is_applied(tmp_path):
    yard = courtyard("F", (-1, -1, 1, 1))
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, yard), fp("B", "F", 32.5, 30, yard))
    _project(path)
    assert _types(path) == set()
    _project(path, "(rule c (constraint courtyard_clearance (min 1mm)))")
    assert _types(path) == {"courtyard_overlap"}


@pytest.mark.parametrize("where", ["pad", "footprint"])
def test_a_local_clearance_is_applied(tmp_path, where):
    own = "(clearance 1)"
    a = _pad(0, 0, 1, 1, "A", extra=own if where == "pad" else "")
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, *([own] if where == "footprint" else []), a),
                 fp("B", "F", 31.5, 30, _pad(0, 0, 1, 1, "B")))
    assert "pad_clearance" in _types(path)


def test_copper_against_a_hole_without_copper_and_holes_against_each_other(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, npth(0, 0)), fp("B", "F", 30.6, 30, _pad(0, 0, 1, 1, "B")))
    assert "pad_clearance" in _types(path)
    path = board(tmp_path / "h.kicad_pcb", fp("A", "F", 30, 30, npth(0, 0)), fp("B", "F", 31.2, 30, npth(0, 0)))
    assert "hole_to_hole" in _types(path)


def test_a_footprint_zone_is_named(tmp_path):
    zone = ('(zone (net "") (layer "F.Cu") (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2) (fill yes) '
            '(polygon (pts (xy 30 30) (xy 32 30) (xy 32 32))))')
    out = _tool("pcb_check_placement")(board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, zone)))
    assert out["status"] == "incomplete" and "zone" in out["reason"], out


# Planted boards of review 1 (B1 to B5): KiCad's own report is the measure. name: (footprints, .kicad_dru, project)
def _classes(hv: float, gap: float = 0.25, **rules: float) -> dict:
    default = {"name": "Default", "clearance": 0.2, "diff_pair_gap": 0.25}
    return {"board": {"design_settings": {"rules": rules, "rule_severities": {}}},
            "net_settings": {"meta": {"version": 4}, "classes": [default, {"name": "HV", "clearance": hv, "diff_pair_gap": gap}],
                             "netclass_patterns": [{"netclass": "HV", "pattern": "HV*"}]}}


_STROKE = "(stroke (width 0.3) (type solid))"
_PLURAL = f'(fp_line (start 0 0) (end 4 0) {_STROKE} (layers "F.Cu" "F.Mask"))'
_SINGLE = f'(fp_line (start 0 0) (end 4 0) {_STROKE} (layer "F.Cu"))'
_PTH = '(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.9) (layers "*.Cu" "*.Mask") (net "A"))'


def _pair_of(a: str, b: str, x: float) -> tuple[str, str]:
    return (fp("A", "F", 30, 30, courtyard("F", (-0.5, -0.5, 0.5, 0.5)), a),
            fp("B", "F", x, 30, courtyard("F", (-0.5, -0.5, 0.5, 0.5)), b))


PLANTED = {
    "B1 a drawing on two layers": ((fp("A", "F", 30, 30, _PLURAL), fp("B", "F", 34, 30, _pad(0, 0, 1, 1, "B"))), None, _classes(1.0)),
    "B2 a drawing over a bare hole": ((fp("A", "F", 30, 30, _SINGLE), fp("B", "F", 34, 30, npth(0, 0))), None, _classes(1.0)),
    "B3 the project's hole clearance": (_pair_of(_PTH, _pad(0, 0, 1, 1, "B"), 31.3), None, _classes(1.0, min_hole_clearance=0.5)),
    "B4 a hole clearance rule": (_pair_of(npth(0, 0), _pad(0, 0, 1, 1, "B"), 31.5),
                                 "(rule h (constraint hole_clearance (min 1.0mm)))", _classes(1.0)),
    "B5 a wider net class": (_pair_of(_pad(0, 0, 1, 1, "HV"), _pad(0, 0, 1, 1, "LV"), 31.5), None, _classes(1.0)),
}
_COPPER_TYPES = ("clearance", "shorting_items", "hole_clearance")


def _planted(tmp_path, footprints, rules, project) -> tuple[dict, set[str]]:
    path = board(tmp_path / "b.kicad_pcb", *footprints)
    write_layer.save_project(project, Path(path).with_suffix(".kicad_pro"))
    if rules:
        write_layer.save_bytes(f"(version 1)\n{rules}\n".encode(), Path(path).with_suffix(".kicad_dru"), verify=lambda _p: None)
    kicad_cli.ensure_kicad_cli_on_path()
    kicad = {v["type"] for v in kicad_cli.run_drc(path)["violations"] if v["type"] in _COPPER_TYPES}
    return _tool("pcb_check_placement")(path), kicad


@pytest.mark.parametrize("name", PLANTED)
def test_what_kicad_reports_is_never_answered_clean(tmp_path, name):
    out, kicad = _planted(tmp_path, *PLANTED[name])
    assert kicad, "the planted fault must be one KiCad reports"
    assert out["passed"] is not True
    if name.startswith(("B1", "B2")):
        assert out["status"] == "incomplete" and "fp_line" in out["reason"], out
    else:
        assert "pad_clearance" in {r["type"] for r in out["violations"]}, out


def test_a_conditioned_rule_is_a_gap_and_no_finding(tmp_path):
    rules = "(rule far (condition \"A.NetName == 'LV'\") (constraint clearance (min 1.0mm)))"
    footprints = _pair_of(_pad(0, 0, 1, 1, "X"), _pad(0, 0, 1, 1, "LV"), 31.5)
    out, kicad = _planted(tmp_path, footprints, rules, _classes(0.2))
    assert kicad == {"clearance"}
    assert out["violations"] == [] and out["passed"] is None and "'far'" in out["reason"], out
    far = _pair_of(_pad(0, 0, 1, 1, "X"), _pad(0, 0, 1, 1, "LV"), 33)
    out, _ = _planted(tmp_path, far, rules, _classes(0.2))
    assert out["status"] == "complete" and out["passed"] is True, out


def test_the_two_nets_of_a_differential_pair_keep_the_pair_gap(tmp_path):
    footprints = _pair_of(_pad(0, 0, 1, 1, "HV_P"), _pad(0, 0, 1, 1, "HV_N"), 31.3)
    out, kicad = _planted(tmp_path, footprints, None, _classes(1.0, gap=0.25))
    assert kicad == set() and out["passed"] is True, out


def test_an_explicit_clearance_is_the_whole_boards_value(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", *PLANTED["B5 a wider net class"][0])
    write_layer.save_project(PLANTED["B5 a wider net class"][2], Path(path).with_suffix(".kicad_pro"))
    out = _tool("pcb_check_placement")(path, clearance_mm=0.2)
    assert out["passed"] is True and "clearance_mm" in out["board_clearances_not_used"], out


# review 2
def test_a_drawing_within_a_net_class_distance_of_a_pad_is_named(tmp_path):
    out, kicad = _planted(tmp_path, (fp("A", "F", 30, 30, _SINGLE), fp("B", "F", 34, 31, _pad(0, 0, 1, 1, "HV"))), None, _classes(1.0))
    assert kicad == {"clearance"} and out["status"] == "incomplete" and "fp_line" in out["reason"], out


def test_classes_that_are_not_used_do_not_prove_that_a_rule_cannot_match(tmp_path):
    rules = "(rule h (condition \"A.NetClass == 'HV'\") (constraint hole_clearance (min 1.0mm)))"
    _planted(tmp_path, _pair_of(npth(0, 0), _pad(0, 0, 1, 1, "HV"), 31.5), rules, _classes(0.2))
    out = _tool("pcb_check_placement")(str(tmp_path / "b.kicad_pcb"), clearance_mm=0.2)
    assert out["passed"] is not True and "'h'" in out["reason"], out


def test_an_unconditioned_clearance_rule_replaces_the_net_classes(tmp_path):
    out, kicad = _planted(tmp_path, _pair_of(_pad(0, 0, 1, 1, "HV"), _pad(0, 0, 1, 1, "LV"), 31.5),
                          "(rule r (constraint clearance (min 0.1mm)))", _classes(1.0))
    assert kicad == set() and out["passed"] is True, out


def _net_pair(x: float, a: str = "X", b: str = "Y") -> tuple[str, str]:
    return _pair_of(_pad(0, 0, 1, 1, a), _pad(0, 0, 1, 1, b), x)


_HOLES = (fp("A", "F", 30, 30, npth(0, 0)), fp("B", "F", 32, 30, npth(0, 0)))
_YARDS = (fp("A", "F", 30, 30, courtyard("F", (-1, -1, 1, 1))), fp("B", "F", 32.5, 30, courtyard("F", (-1, -1, 1, 1))))
# name: (footprints, rules, words of the reason)
GAPS = {
    "a conditioned courtyard rule": (_YARDS, "(rule y (condition \"A.Reference == 'A'\") (constraint courtyard_clearance (min 1mm)))", "'y'"),
    "a conditioned hole to hole rule": (_HOLES, "(rule d (condition \"A.Type == 'Pad'\") (constraint hole_to_hole (min 2mm)))", "'d'"),
    "a layer rule": (_net_pair(31.5), "(rule l (layer outer) (constraint clearance (min 1mm)))", "'l'"),
    "a rule under the other name, on a hole": (_pair_of(npth(0, 0), _pad(0, 0, 1, 1, "N"), 31.5),
                                               "(rule m (constraint mechanical_hole_clearance (min 1mm)))", "'m'"),
    "a physical rule on one net": (_net_pair(31.5, "N", "N"), "(rule p (constraint physical_clearance (min 1mm)))", "'p'"),
}


@pytest.mark.parametrize("name", GAPS)
def test_a_rule_that_is_not_applied_is_a_gap(tmp_path, name):
    footprints, rules, words = GAPS[name]
    path = board(tmp_path / "b.kicad_pcb", *footprints)
    _project(path, rules)
    out = _tool("pcb_check_placement")(path)
    assert out["status"] == "incomplete" and words in out["reason"], out


def test_a_conditioned_edge_rule_is_a_gap(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 2, 100, courtyard("F", (-1, -1, 1, 1))))
    _project(path, "(rule e (condition \"A.Reference == 'A'\") (constraint edge_clearance (min 3mm)))")
    out = _tool("pcb_check_placement")(path)
    assert out["status"] == "incomplete" and "'e'" in out["reason"], out


def test_a_rule_distance_that_is_not_read_is_named(tmp_path):
    rule = placement_conflicts.Pending("u", "clearance", None)
    distances = placement_conflicts.Distances(0.2, 0.25, pending=(rule,))
    assert any("'u'" in line for line in placement_conflicts.conflicts([], DesignRules(), distances)[1])


def test_a_net_class_in_the_board_file_is_named(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", *_net_pair(33))
    _project(path)
    root = write_layer.load(Path(path))
    root.children.append(write_layer.parse_string('(net_class "Default" "" (clearance 2) (add_net "X"))'))
    write_layer.save(root, Path(path))
    out = _tool("pcb_check_placement")(path)
    assert out["status"] == "incomplete" and "net class" in out["reason"], out
    # with the caller's value and no rule that reads a class, the classes are not used
    assert _tool("pcb_check_placement")(path, clearance_mm=0.2)["status"] == "complete"


def test_a_silk_clearance_rule_is_a_gap_of_the_silk_part(tmp_path):
    silk = '(fp_line (start -1 0) (end 1 0) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))'
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, silk), fp("B", "F", 32, 30, _pad(0, 0, 1, 1)))
    _project(path, "(rule s (constraint silk_clearance (min 1mm)))")
    out = _tool("pcb_check_collisions")(path)["silk_over_pads"]
    assert out["status"] == "partial" and "'s'" in str(out["not_checked"]), out
