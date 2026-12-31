"""check_ground_copper_paths (src/boardproof/copper_path_check.py; GitHub issue 283).

The motivating failure: a pour split by one track put two GND pins of an MCU about 100 mm of copper apart while DRC
was clean. The fixtures are copies of ``simple_led`` with an IC (U1: two GND pads 18.5 mm apart edge to edge), a capacitor
and a GND pour on B.Cu appended through ``kicad_tools`` nodes and saved by the write layer (never raw text). The
pour is one polygon (whole), two polygons joined only by a long track (split), two polygons with nothing between
(cut) or has no stored fill (unfilled).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import copper_path_check as cp
from boardproof import write_layer

FIXTURES = Path(__file__).parent / "fixtures"

_U1 = """(footprint "Package_SO:SOIC-8" (layer "F.Cu") (uuid "00000000-0000-4000-8000-0000000000a1") (at 120 100 0)
  (fp_text reference "U1" (at 0 -4) (layer "F.SilkS") (uuid "00000000-0000-4000-8000-0000000000a2")
    (effects (font (size 1 1) (thickness 0.15))))
  (pad "1" smd rect (at -10 0 0) (size 1.5 1.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "GND"))
  (pad "2" smd rect (at 10 0 0) (size 1.5 1.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "GND"))
  (pad "3" smd rect (at 0 -3 0) (size 1.5 1.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "VCC")))
"""
_C1 = """(footprint "Capacitor_SMD:C_0805_2012Metric" (layer "F.Cu") (uuid "00000000-0000-4000-8000-0000000000c1") (at {x} {y} 0)
  (fp_text reference "C1" (at 0 -1.5) (layer "F.SilkS") (uuid "00000000-0000-4000-8000-0000000000c2")
    (effects (font (size 1 1) (thickness 0.15))))
  (pad "1" smd rect (at -0.95 0 0) (size 1 1.4) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "VCC"))
  (pad "2" smd rect (at 0.95 0 0) (size 1 1.4) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "GND")))
"""
_VIA = '(via (at {x} {y}) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-{n:012d}"))'
_SEG = '(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.4) (layer "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-{n:012d}"))'


def _rect(x1, y1, x2, y2) -> str:
    return f"(xy {x1} {y1}) (xy {x2} {y1}) (xy {x2} {y2}) (xy {x1} {y2})"


def _zone(fills: list[tuple], layer: str = "B.Cu", net: tuple = (3, "GND"), n: int = 1) -> str:
    filled = "".join(f'(filled_polygon (layer "{layer}") (pts {_rect(*f)}))' for f in fills)
    return (
        f'(zone (net {net[0]}) (net_name "{net[1]}") (layer "{layer}") (uuid "00000000-0000-4000-8000-0000000000e{n}") (hatch edge 0.5) '
        "(connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
        f"(polygon (pts {_rect(100, 70, 140, 110)})) {filled})"
    )


WHOLE = [(105, 95, 135, 105)]
SPLIT = [(105, 95, 119, 105), (121, 95, 135, 105)]
ISLAND = (105, 80, 119, 90)  # a pour island with no copper to the rest


def build(tmp_path: Path, fills: list[tuple] | None, *, detour: bool = False, cap_at=(125.0, 103.0), cap_via=(125.95, 103.0),
          u1: str = _U1, extra: tuple = (), zone_layer: str = "B.Cu", inner_layers: bool = False, right_via: bool = True) -> Path:
    """fills None: a GND zone with no stored fill. detour: a B.Cu GND track from the left island round to the right one."""
    dest = tmp_path / "board"
    dest.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    if inner_layers:
        table = next(c for c in root.children if not c.is_atom and c.name == "layers")
        for at, text in ((1, '(4 "In1.Cu" signal)'), (2, '(6 "In2.Cu" signal)')):  # stack order: F, In1, In2, B
            table.children.insert(at, parse_string(text))
    nodes = [u1, _C1.format(x=cap_at[0], y=cap_at[1]), _zone(fills or [], zone_layer), *extra]
    nodes += [_VIA.format(x=110, y=100.3, n=1), _VIA.format(x=cap_via[0], y=cap_via[1], n=3)]
    if right_via:
        nodes.append(_VIA.format(x=130, y=100.3, n=2))
    if detour:
        pts = [(112, 100.3), (112, 140), (128, 140), (128, 100.3)]
        nodes += [_SEG.format(x1=a[0], y1=a[1], x2=b[0], y2=b[1], n=10 + i) for i, (a, b) in enumerate(zip(pts, pts[1:], strict=False))]
        nodes += [_SEG.format(x1=110, y1=100.3, x2=112, y2=100.3, n=20), _SEG.format(x1=128, y1=100.3, x2=130, y2=100.3, n=21)]
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def ic_row(report: dict, ref: str = "U1") -> dict:
    [row] = [r for r in report["ics"]["items"] if r["ic"] == ref]
    return row


def cap_row(report: dict, ref: str = "C1") -> dict:
    [row] = [r for r in report["capacitors"]["items"] if r["capacitor"] == ref]
    return row


def check(pcb: Path, **kw) -> dict:
    kw.setdefault("detail", True)
    return cp.check_ground_copper_paths(pcb, **kw)


# --- the ground pads of one IC ---------------------------------------------------------------------------------------


def test_one_whole_pour_gives_a_short_path_close_to_the_straight_gap(tmp_path: Path) -> None:
    report = check(build(tmp_path, WHOLE))
    row = ic_row(report)
    assert row["status"] == "ok" and row["ground_pads"] == ["1", "2"]
    assert row["worst"]["straight_mm"] == pytest.approx(18.5, abs=0.01)
    assert 18.0 < row["worst"]["path_mm"] < 21.0  # approximate: grid path, pad edge to pad edge
    assert report["approximate"] is True and report["summary"]["coverage_complete"] is True


def test_a_split_pour_joined_by_a_long_track_is_a_long_path_dozens_of_mm_over_the_gap(tmp_path: Path) -> None:
    row = ic_row(check(build(tmp_path, SPLIT, detour=True)))
    assert row["status"] == "long_path"
    assert row["worst"]["straight_mm"] == pytest.approx(18.5, abs=0.01)
    assert row["worst"]["path_mm"] > 85.0 and row["worst"]["excess_mm"] > 60.0


def test_a_split_pour_with_nothing_between_is_no_copper_path(tmp_path: Path) -> None:
    report = check(build(tmp_path, SPLIT))
    row = ic_row(report)
    assert row["status"] == "no_copper_path" and row["worst"]["path_mm"] is None
    assert report["summary"]["no_copper_path"] >= 1 and report["summary"]["all_checked_paths_ok"] is False


def test_a_zone_with_no_stored_fill_makes_a_missing_path_incomplete_never_ok(tmp_path: Path) -> None:
    report = check(build(tmp_path, None))
    row = ic_row(report)
    assert row["status"] == "incomplete" and any("no stored fill" in r for r in row["reasons"])
    assert report["nets"][0]["unfilled_zones"]


def test_a_fine_path_stays_ok_when_another_zone_of_the_net_has_no_fill(tmp_path: Path) -> None:
    """The path is over less copper than the board has, so it is an upper bound: the row stays ok."""
    pcb = build(tmp_path, WHOLE)
    root = write_layer.load(pcb)
    extra = _zone([]).replace("0000000000e1", "0000000000e2").replace('(layer "B.Cu")', '(layer "F.Cu")', 1)
    root.append(parse_string(extra))
    write_layer.save(root, pcb)
    report = check(pcb)
    assert ic_row(report)["status"] == "ok" and report["nets"][0]["unfilled_zones"]


# --- the capacitor ground pad to its IC ------------------------------------------------------------------------------


def test_a_capacitor_on_the_ic_pour_reaches_the_nearest_ic_ground_pad(tmp_path: Path) -> None:
    row = cap_row(check(build(tmp_path, WHOLE)))
    assert row["status"] == "ok" and row["ic"] == "U1" and row["supply_net"] == "VCC"
    assert row["nearest"]["pad_b"] == "2" and row["nearest"]["path_mm"] < 12.0


def test_a_capacitor_ground_on_an_island_has_no_copper_path_to_the_ic(tmp_path: Path) -> None:
    pcb = build(tmp_path, [*SPLIT, ISLAND], detour=True, cap_at=(112.0, 85.0), cap_via=(112.95, 85.0))
    row = cap_row(check(pcb))
    assert row["status"] == "no_copper_path" and row["nearest"]["path_mm"] is None


# --- completeness, parameters, the default shape ----------------------------------------------------------------------


def test_every_ic_with_two_ground_pads_has_a_row_and_a_single_pad_is_listed_not_dropped(tmp_path: Path) -> None:
    report = check(build(tmp_path, WHOLE), ics=["U1", "J1"])
    assert [r["ic"] for r in report["ics"]["items"]] == ["U1"]
    assert {"reference": "J1", "reason": "one_ground_pad_on_net", "net": "GND", "pad": "2"} in report["skipped"]
    (tmp_path / "x").mkdir()
    assert check(build(tmp_path / "x", WHOLE), ics=["Z9"])["classification"]["unknown_references"] == ["Z9"]


def test_default_view_carries_the_worst_pair_only_and_says_so(tmp_path: Path) -> None:
    pcb = build(tmp_path, SPLIT, detour=True)
    default = check(pcb, detail=False)
    full = check(pcb)
    assert "pairs" not in ic_row(default) and "pairs" in ic_row(full)
    assert ic_row(default)["worst"] == ic_row(full)["worst"] and ic_row(default)["status"] == ic_row(full)["status"]


def test_thresholds_are_parameters(tmp_path: Path) -> None:
    pcb = build(tmp_path, SPLIT, detour=True)
    assert ic_row(check(pcb, min_excess_mm=500.0))["status"] == "ok"
    assert ic_row(check(pcb, max_detour_ratio=50.0))["status"] == "ok"
    assert ic_row(check(pcb, grid_mm=0.2))["status"] == "long_path"


def test_a_net_over_the_cell_cap_is_incomplete_not_ok(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cp, "MAX_NODES", 1000)
    report = check(build(tmp_path, WHOLE))
    assert ic_row(report)["status"] == "incomplete" and report["nets"][0]["usable"] is False


def test_bad_parameters_and_a_missing_file_are_errors(tmp_path: Path) -> None:
    pcb = build(tmp_path, WHOLE)
    assert cp.check_ground_copper_paths(tmp_path / "nope.kicad_pcb")["status"] == "error"
    for kw in ({"grid_mm": 0}, {"grid_mm": True}, {"max_detour_ratio": float("nan")}, {"min_excess_mm": -1}, {"detail": "yes"}, {"ics": "U1"}):
        assert cp.check_ground_copper_paths(pcb, **kw)["status"] == "error", kw


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = build(tmp_path, SPLIT, detour=True)
    before = pcb.read_bytes()
    check(pcb)
    assert pcb.read_bytes() == before


def test_arc_points_follow_the_arc_on_the_side_of_the_mid_point() -> None:
    pts = cp.arc_points((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0))
    assert all(abs(x * x + y * y - 1) < 1e-9 for x, y in pts) and max(y for _x, y in pts) > 0.99
    pts = cp.arc_points((1.0, 0.0), (0.0, -1.0), (-1.0, 0.0))
    assert min(y for _x, y in pts) < -0.99 and max(y for _x, y in pts) < 1e-9
    assert cp.arc_points((0, 0), (1, 1), (2, 2)) == [(0, 0), (2, 2)]


# --- review of 48de88b: duplicate pad numbers, the guards, the capacitor row, coverage -------------------------------

_SEG_NET1 = '(segment (start 118 97) (end 122 97) (width 0.4) (layer "B.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000000030"))'
_ARC = ('(arc (start 112 100.3) (mid 120 92.3) (end 128 100.3) (width 0.4) (layer "B.Cu") (net 3) '
        '(uuid "00000000-0000-4000-8000-000000000031"))')
_DUPLICATE = _U1.replace('(pad "2" smd', '(pad "1" smd')


def sub(tmp_path: Path, name: str) -> Path:
    (tmp_path / name).mkdir()
    return tmp_path / name


def test_two_pads_with_one_number_on_one_footprint_stay_two_pads(tmp_path: Path) -> None:
    """Exposed pads made of several pads share one number; a split between them must not read as one node (path 0)."""
    row = ic_row(check(build(tmp_path, SPLIT, u1=_DUPLICATE)))
    assert row["ground_pads"] == ["1", "1"]
    assert row["status"] == "no_copper_path" and row["worst"]["path_mm"] is None
    whole = ic_row(check(build(sub(tmp_path, "w"), WHOLE, u1=_DUPLICATE)))
    assert whole["status"] == "ok" and whole["worst"]["path_mm"] > 15.0


def test_the_capacitor_row_is_judged_by_its_own_path_not_the_ics_split(tmp_path: Path) -> None:
    report = check(build(tmp_path, SPLIT, detour=True))
    assert ic_row(report)["status"] == "long_path"  # the IC's own split stays in the IC row
    row = cap_row(report)
    assert row["nearest"]["pad_b"] == "2" and row["nearest"]["path_mm"] < 8.0
    assert row["status"] == "ok"
    assert report["summary"]["flagged"] == 1


def test_a_track_of_another_net_does_not_bridge_a_split(tmp_path: Path) -> None:
    assert ic_row(check(build(tmp_path, SPLIT, extra=(_SEG_NET1,))))["status"] == "no_copper_path"


def test_a_zone_of_another_net_does_not_bridge_a_split(tmp_path: Path) -> None:
    other = _zone([(118, 95, 122, 105)], net=(1, "VCC"), n=2)
    assert ic_row(check(build(tmp_path, SPLIT, extra=(other,))))["status"] == "no_copper_path"


def test_an_arc_track_joins_the_islands_and_its_length_follows_the_arc(tmp_path: Path) -> None:
    row = ic_row(check(build(tmp_path, SPLIT, extra=(_ARC,))))
    assert row["status"] == "ok" and 26.0 < row["worst"]["path_mm"] < 31.0  # a half circle of radius 8 is 25.1 mm


def test_a_through_hole_ground_pad_reaches_the_pour_on_the_back_layer_without_a_via(tmp_path: Path) -> None:
    tht = _U1.replace('(pad "2" smd rect (at 10 0 0) (size 1.5 1.5) (layers "F.Cu" "F.Paste" "F.Mask")',
                      '(pad "2" thru_hole rect (at 10 0 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu" "*.Mask")')
    assert tht != _U1
    row = ic_row(check(build(tmp_path, WHOLE, u1=tht, right_via=False)))
    assert row["status"] == "ok" and row["worst"]["path_mm"] < 21.0
    # the same board with an SMD pad 2 and no via there: pad 2 has no way to the back layer
    assert ic_row(check(build(sub(tmp_path, "n"), WHOLE, right_via=False)))["status"] == "no_copper_path"


def test_a_through_via_links_the_inner_layers_it_spans(tmp_path: Path) -> None:
    row = ic_row(check(build(tmp_path, WHOLE, zone_layer="In1.Cu", inner_layers=True)))
    assert row["status"] == "ok" and row["worst"]["path_mm"] < 21.0


def test_a_pad_rotated_by_footprint_and_pad_angle_is_drawn_turned(tmp_path: Path) -> None:
    """Cross-checked against the raw (at) tokens: footprint (at 120 100 90), pad (at -10 0 90) size 3 x 1 sits at (120, 110) and
    stands upright (1 wide, 3 tall)."""
    from boardproof import raw_geometry

    u1 = _U1.replace("(at 120 100 0)", "(at 120 100 90)").replace(
        '(pad "1" smd rect (at -10 0 0) (size 1.5 1.5)', '(pad "1" smd rect (at -10 0 90) (size 3 1)')
    root = write_layer.load(build(tmp_path, WHOLE, u1=u1))
    raw_fp = next(n for n in root.children if n.name == "footprint" and n.find("at").values == [120, 100, 90])
    raw_pad = next(c for c in raw_fp.children if c.name == "pad" and c.values[0] == "1")
    assert [float(v) for v in raw_pad.find("at").values] == [-10.0, 0.0, 90.0]
    pad = next(p for f in raw_geometry.read_footprints(root) if f.reference == "U1" for p in f.pads if p.number == "1")
    assert pad.at_mm == pytest.approx((120.0, 110.0))
    [(_kind, points)], _hold, exact = cp.pad_items(pad, "F.Cu")
    assert exact
    xs, ys = zip(*points, strict=True)
    assert (min(xs), max(xs)) == pytest.approx((119.5, 120.5)) and (min(ys), max(ys)) == pytest.approx((108.5, 111.5))


def test_more_ground_pads_than_the_full_pair_limit_measure_the_first_pad_and_say_so(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cp, "FULL_PAIRS_UP_TO", 1)
    report = check(build(tmp_path, WHOLE))
    assert ic_row(report)["pairs_scope"] == "first pad against the others"
    summary = report["summary"]
    assert "partial_pair_scope" in summary["coverage_gaps"] and summary["coverage_complete"] is False


def test_an_unnumbered_ground_pad_is_listed_as_skipped_and_breaks_coverage(tmp_path: Path) -> None:
    extra_pad = '(pad "" smd rect (at 0 3 0) (size 1 1) (layers "F.Cu") (net 3 "GND"))'
    report = check(build(tmp_path, WHOLE, u1=_U1.rstrip()[:-1] + extra_pad + ")"))
    assert {"reference": "U1", "reason": "unnumbered_pad_on_ground_net", "nets": ["GND"]} in report["skipped"]
    assert "skipped" in report["summary"]["coverage_gaps"] and report["summary"]["coverage_complete"] is False


def test_the_top_level_status_reflects_the_rows_and_is_not_a_pass_word(tmp_path: Path) -> None:
    assert check(build(tmp_path, SPLIT))["status"] == "findings"
    assert check(build(sub(tmp_path, "w"), WHOLE))["status"] == "ok"


@pytest.mark.parametrize("missing", ["numpy", "PIL", "scipy"])
def test_the_missing_library_message_names_the_library(tmp_path: Path, monkeypatch, missing: str) -> None:
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == missing else real(name, *a))
    out = cp.check_ground_copper_paths(build(tmp_path, WHOLE))
    assert out["status"] == "error" and f"({missing})" in out["reason"]


# --- the tool: registration, annotations, wording ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_tool_is_read_only_and_carries_the_pinned_wording() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import verification

    server = MCPServer("t")
    assert "check_ground_copper_paths" in verification.build(server)
    tool = next(t for t in await server.list_tools() if t.name == "check_ground_copper_paths")
    assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint is False
    assert tool.input_schema["required"] == ["pcb_path"]
    text = " ".join(tool.description.split())
    for phrase in ("Read-only batch check", "no DRC violation", "approximate", "path_mm", "straight_mm", "no_copper_path", "long_path",
                   "incomplete", "stored fill", "not a verdict on layout quality", "not verify_board", "coverage_complete"):
        assert phrase in text, phrase


@pytest.mark.asyncio
async def test_a_call_through_the_server_returns_the_report(tmp_path: Path) -> None:
    from mcp.client import Client

    from boardproof.server import build_server

    pcb = build(tmp_path, SPLIT, detour=True)
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "verification"})
        result = await client.call_tool("check_ground_copper_paths", {"pcb_path": str(pcb)})
    report = json.loads(result.content[0].text)
    assert ic_row(report)["status"] == "long_path"


def test_skill_and_architecture_name_the_check() -> None:
    root = Path(__file__).resolve().parents[1]
    skill = " ".join((root / ".claude/skills/kicad-verification/finders.md").read_text(encoding="utf-8").split())
    arch = " ".join((root / "docs/known-facts/routing.md").read_text(encoding="utf-8").split())
    assert "check_ground_copper_paths" in skill and "approximate" in skill
    assert "check_ground_copper_paths" in arch and "no_copper_path" in arch


# --- KiCad's installed demo boards ----------------------------------------------------------------------------------


def test_over_a_demo_board_every_ic_with_two_ground_pads_has_a_row(kicad_demo) -> None:
    pcb = next(p for p in kicad_demo("pic_programmer").glob("*.kicad_pcb"))
    report = cp.check_ground_copper_paths(pcb, grid_mm=0.2)
    assert report["status"] in ("ok", "findings", "nothing_checked")
    for row in report["ics"]["items"] + report["capacitors"]["items"]:
        assert row["status"] in ("ok", "long_path", "no_copper_path", "incomplete")
    assert report["summary"]["ics_checked"] == len(report["ics"]["items"])


def test_a_missing_library_is_an_error_naming_it_never_an_ok(tmp_path: Path, monkeypatch) -> None:
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "scipy" else real(name, *a))
    out = cp.check_ground_copper_paths(build(tmp_path, WHOLE))
    assert out["status"] == "error" and "scipy" in out["reason"]


def test_capacitor_on_voltage_with_suffix_is_checked_without_power_nets(tmp_path: Path) -> None:
    pcb = build(tmp_path, WHOLE)
    root = write_layer.load(pcb)
    root.children.append(parse_string('(net 4 "+3V3A")'))
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        for pad in (c for c in fp.children if not c.is_atom and c.name == "pad"):
            net = pad.find("net")
            if net is not None and len(net.values) > 1 and str(net.values[1]) == "VCC":
                write_layer.set_number(net, 0, 4)
                write_layer.set_string(net, 1, "+3V3A")
    write_layer.save(root, pcb)
    report = cp.check_ground_copper_paths(pcb)
    assert [r["supply_net"] for r in report["capacitors"]["items"]] == ["+3V3A"]
    assert not any("no_supply_pad_on_capacitor" in s["reason"] for s in report["skipped"])


def test_unrecognised_capacitor_net_names_net_and_points_to_power_nets(tmp_path: Path) -> None:
    pcb = build(tmp_path, WHOLE)
    root = write_layer.load(pcb)
    root.children.append(parse_string('(net 4 "RAIL_CUSTOM")'))
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        for pad in (c for c in fp.children if not c.is_atom and c.name == "pad"):
            net = pad.find("net")
            if net is not None and len(net.values) > 1 and str(net.values[1]) == "VCC":
                write_layer.set_number(net, 0, 4)
                write_layer.set_string(net, 1, "RAIL_CUSTOM")
    write_layer.save(root, pcb)
    report = cp.check_ground_copper_paths(pcb)
    skip = next(s for s in report["skipped"] if s["reference"] == "C1")
    assert skip["reason"].startswith("no_supply_pad_on_capacitor")
    assert "RAIL_CUSTOM" in skip["reason"]
    assert "power_nets" in skip["reason"]
    assert skip["unrecognised_nets"] == ["RAIL_CUSTOM"]
    # And passing power_nets checks it:
    fixed = cp.check_ground_copper_paths(pcb, power_nets=["RAIL_CUSTOM"])
    assert [r["supply_net"] for r in fixed["capacitors"]["items"]] == ["RAIL_CUSTOM"]
