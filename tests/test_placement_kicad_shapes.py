"""Issue 893: the placement checks read outlines, pads and board sides as KiCad does, and do not answer clean about
what they cannot read. One board per fault; ``test_kicad_says_the_same`` holds KiCad's own answer."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, write_layer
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
