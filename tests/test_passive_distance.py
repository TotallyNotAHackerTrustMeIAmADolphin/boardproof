"""check_passive_distance (src/boardproof/passive_distance.py; GitHub issue 536).

Boards are built on tmp_path through the write layer: the simple_led fixture with its footprints removed, plus
hand-made footprint nodes whose pad places are chosen so each distance is a round number.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import passive_distance as pd
from boardproof import write_layer

FIXTURES = Path(__file__).resolve().parent / "fixtures"
_uid = iter(range(1, 100000))


def uid() -> str:
    return f"00000000-0000-4000-8000-{next(_uid):012d}"


def pad(number: str, x: float, y: float, net: str | None, *, kind: str = "smd", extra: str = "") -> str:
    netted = f'(net "{net}")' if net is not None else ""
    layers = '"F.Cu"' if kind == "smd" else '"*.Cu"'
    drill = "(drill 0.3)" if kind != "smd" else ""
    return (f'(pad "{number}" {kind} rect (at {x} {y}) (size 0.6 0.6) {drill} (layers {layers}) {extra} {netted} '
            f'(uuid "{uid()}"))')


def fp(ref: str, x: float, y: float, *pads: str, angle: float = 0, layer: str = "F.Cu") -> str:
    return (f'(footprint "T:{ref or "none"}" (layer "{layer}") (uuid "{uid()}") (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") (uuid "{uid()}")) {" ".join(pads)})')


def two(ref: str, x: float, y: float, a: str | None, b: str | None, **kw) -> str:
    """A two-pad passive with pad 1 at the origin of the footprint and pad 2 one mm to its right."""
    return fp(ref, x, y, pad("1", 0, 0, a), pad("2", 1, 0, b), **kw)


def board(tmp_path: Path, *nodes: str, name: str = "board") -> Path:
    dest = tmp_path / name
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for child in [c for c in root.children if c.name == "footprint"]:
        root.remove(child)
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def run(pcb: Path, **kw) -> dict:
    return pd.check_passive_distance(pcb, **kw)


def rows(report: dict) -> dict[str, dict]:
    return {r["reference"]: r for r in report["passives"]}


U1 = fp("U1", 100, 100, pad("1", 0, 0, "FB"), pad("2", 0, 2, "+3V3"), pad("3", 0, 4, "GND"), pad("4", 0, 6, "SDA"))


# --- the measure -----------------------------------------------------------------------------------------------------


def test_the_distance_is_pad_centre_to_pin_centre_of_the_nearest_part_pin_on_the_net(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 130, 100, "FB", "GND")))
    row = rows(report)["R1"]
    assert (row["distance_mm"], row["pin"], row["net"], row["pad"]) == (30.0, "U1.1", "FB", "1")
    assert row["over_threshold"] is True and report["status"] == "findings"
    assert report["summary"]["over_threshold"] == 1 and report["threshold_mm"] == 10.0


def test_a_rotated_footprint_is_placed_from_its_raw_tokens(tmp_path: Path) -> None:
    # pad 1 at local (5, 0), footprint at (100, 120) turned 90: KiCad's y-down rotation puts it at (100, 115)
    r1 = fp("R1", 100, 120, pad("1", 5, 0, "FB"), pad("2", 0, 0, "GND"), angle=90)
    assert rows(run(board(tmp_path, U1, r1)))["R1"]["distance_mm"] == 15.0


def test_a_ground_pad_never_makes_a_far_resistor_look_near(tmp_path: Path) -> None:
    # pad 2 (GND) sits on U1's GND pin, pad 1 (FB) is 30 mm from the FB pin
    r1 = fp("R1", 100, 104, pad("2", 0, 0, "GND"), pad("1", 30, 0, "FB"))
    row = rows(run(board(tmp_path, U1, r1)))["R1"]
    assert row["net"] == "FB" and row["distance_mm"] == pytest.approx(30.2655)


def test_a_rail_pad_never_makes_a_far_signal_pad_look_near(tmp_path: Path) -> None:
    pullup = fp("R2", 100, 102, pad("1", 0, 0, "+3V3"), pad("2", 30, 0, "SDA"))
    row = rows(run(board(tmp_path, U1, pullup)))["R2"]
    assert (row["net"], row["basis"], row["distance_mm"]) == ("SDA", "signal", pytest.approx(30.2655))


def test_a_supply_only_passive_is_measured_to_the_supply_pin(tmp_path: Path) -> None:
    row = rows(run(board(tmp_path, U1, two("C1", 103, 102, "+3V3", "GND"))))["C1"]
    assert (row["basis"], row["pin"], row["distance_mm"], row["over_threshold"]) == ("supply", "U1.2", 3.0, False)


def test_power_nets_named_by_the_caller_are_rails(tmp_path: Path) -> None:
    nodes = (U1, fp("U2", 100, 130, pad("1", 0, 0, "VSYS")), fp("R1", 101, 130, pad("1", 0, 0, "VSYS"), pad("2", 40, 0, "FB")))
    assert rows(run(board(tmp_path, *nodes, name="a")))["R1"]["distance_mm"] == 1.0  # VSYS read as a signal
    row = rows(run(board(tmp_path, *nodes, name="b"), power_nets=["VSYS"]))["R1"]
    assert row["net"] == "FB" and row["distance_mm"] == pytest.approx(50.8035)


def test_a_two_signal_passive_reports_the_nearer_end_and_every_pad_with_detail(tmp_path: Path) -> None:
    nodes = (U1, fp("J1", 160, 100, pad("1", 0, 0, "IN")), fp("R1", 158, 100, pad("1", 0, 0, "IN"), pad("2", 1, 0, "FB")))
    report = run(board(tmp_path, *nodes), detail=True)
    row = rows(report)["R1"]
    assert (row["pin"], row["distance_mm"]) == ("J1.1", 2.0)
    assert [(p["pad"], p["pin"], p["distance_mm"]) for p in row["pads"]] == [("1", "J1.1", 2.0), ("2", "U1.1", 59.0)]
    assert "pads" not in rows(run(board(tmp_path, *nodes, name="compact")))["R1"]


def test_a_back_side_passive_says_so(tmp_path: Path) -> None:
    row = rows(run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND", layer="B.Cu"))))["R1"]
    assert row["same_side"] is False


def test_test_points_are_not_the_part_a_passive_serves(tmp_path: Path) -> None:
    tp = fp("TP1", 129, 100, pad("1", 0, 0, "FB"))
    report = run(board(tmp_path, U1, tp, two("R1", 130, 100, "FB", "GND")))
    assert rows(report)["R1"]["pin"] == "U1.1"
    assert report["classification"]["footprints_not_counted_as_parts"] == ["TP1"]


# --- what could not be measured is named, and never clean ------------------------------------------------------------


@pytest.mark.parametrize(
    "node, reason",
    [
        (two("R9", 110, 100, None, None), "no_net"),
        (two("R9", 110, 100, "unconnected-(R9-Pad1)", None), "no_net"),
        (two("R9", 110, 100, "GND", "AGND"), "only_ground_nets"),
        (two("R9", 110, 100, "ORPHAN", "GND"), "no_part_pin_on_signal_net"),
        (two("R9", 110, 100, "+12V", "GND"), "no_part_pin_on_supply_net"),
        # the signal net has no part pin: the +3V3 end must not stand in for it
        (two("R9", 100, 103, "ORPHAN", "+3V3"), "no_part_pin_on_signal_net"),
    ],
)
def test_an_unmeasurable_passive_is_listed_and_the_result_is_incomplete(tmp_path: Path, node: str, reason: str) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), node))
    assert report["not_measured"] == {"count": 1, "by_reason": {reason: ["R9"]}}
    assert report["status"] == "incomplete" and report["summary"]["coverage_complete"] is False
    assert "R9" not in rows(report)


def test_chained_passives_with_no_part_on_the_net_are_not_paired_with_each_other(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "MID", "GND"), two("R2", 101, 101, "MID", "GND")))
    assert report["not_measured"]["by_reason"] == {"no_part_pin_on_signal_net": ["R1", "R2"]}
    assert report["status"] == "incomplete" and report["passives"] == []


def test_one_end_without_a_part_pin_is_unmeasured_and_never_clean(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "ORPHAN")))
    assert rows(report)["R1"]["nets_without_part_pin"] == ["ORPHAN"]
    assert report["partly_measured"] == {"count": 1, "references": ["R1"]}
    assert report["summary"]["coverage_gaps"] == ["partly_measured"] and report["status"] == "incomplete"


def test_an_unconnected_end_has_nothing_to_measure(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "unconnected-(R1-Pad2)")))
    assert report["status"] == "none_found"


def test_duplicate_and_unreferenced_footprints_are_named(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), two("R1", 130, 100, "FB", "GND"),
                       two("", 130, 110, "FB", "GND")))
    assert report["not_measured"]["by_reason"] == {"duplicate_reference": ["R1"]}
    assert report["unreferenced_footprints"]["count"] == 1 and report["summary"]["passives_found"] == 1
    assert "unreferenced_footprints" in report["summary"]["coverage_gaps"] and report["status"] == "incomplete"


def test_a_mounting_hole_without_a_reference_is_not_a_passive(tmp_path: Path) -> None:
    hole = fp("", 140, 100, pad("1", 0, 0, "GND", kind="thru_hole"), pad("1", 1, 0, "GND", kind="thru_hole"))
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), hole))
    assert report["summary"]["passives_found"] == 1 and report["unreferenced_footprints"]["count"] == 0
    assert report["status"] == "none_found"


def test_a_board_with_no_passive_is_never_clean(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1))
    assert report["status"] == "incomplete" and report["summary"]["coverage_gaps"] == ["nothing_checked"]


def test_all_near_and_all_measured_is_none_found(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND")))
    assert report["status"] == "none_found" and report["summary"]["coverage_complete"] is True


# --- selection, order, size ------------------------------------------------------------------------------------------


def test_named_references_and_patterns_and_parts(tmp_path: Path) -> None:
    nodes = (U1, fp("J1", 129, 100, pad("1", 0, 0, "FB")), two("R1", 130, 100, "FB", "GND"),
             two("C1", 103, 102, "+3V3", "GND"))
    pcb = board(tmp_path, *nodes)
    assert list(rows(run(pcb, passives=["R*"]))) == ["R1"]
    assert list(rows(run(pcb, passives=["C1"]))) == ["C1"]
    assert rows(run(pcb))["R1"]["pin"] == "J1.1"
    assert rows(run(pcb, parts=["U*"]))["R1"]["pin"] == "U1.1"
    bad = run(pcb, passives=["C1", "R77"])
    assert bad["classification"]["unknown_patterns"] == ["R77"] and bad["status"] == "incomplete"
    assert run(pcb, parts=["Q*"])["classification"]["unknown_patterns"] == ["Q*"]


def test_worst_first_and_the_list_is_capped_with_counts_per_kind(tmp_path: Path) -> None:
    nodes = [two(f"R{i}", 100 + i, 100, "FB", "GND") for i in range(1, 61)]
    nodes.append(two("C1", 103, 102, "+3V3", "GND"))
    pcb = board(tmp_path, U1, *nodes)
    report = run(pcb)
    assert list(report)[:2] == ["status", "summary"]
    assert report["passives_count"] == 61 and report["passives_truncated"] is True and len(report["passives"]) == 50
    assert report["passives"][0]["reference"] == "R60"
    assert report["summary"]["checked_by_kind"] == {"C": 1, "R": 60}
    assert report["summary"]["over_threshold_by_kind"] == {"R": 50}
    full = run(pcb, detail=True)
    assert len(full["passives"]) == 61 and full["passives_truncated"] is False
    assert full["summary"] == report["summary"]


def test_many_pin_signal_nets_are_flagged_as_possible_rails(tmp_path: Path) -> None:
    u3 = fp("U3", 140, 100, *[pad(str(i), i, 0, "VSYS") for i in range(1, 6)])
    report = run(board(tmp_path, U1, u3, two("R1", 141, 100, "VSYS", "GND")))
    assert report["classification"]["signal_nets_with_many_part_pins"] == [{"net": "VSYS", "part_pins": 5}]


def test_the_threshold_is_the_callers(tmp_path: Path) -> None:
    pcb = board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    assert run(pcb, max_distance_mm=30.0)["status"] == "none_found"  # the bound itself is within
    assert run(pcb, max_distance_mm=29.9)["status"] == "findings"


@pytest.mark.parametrize("kw", [{"max_distance_mm": -1}, {"max_distance_mm": float("nan")}, {"passives": "R1"},
                                {"parts": [1]}, {"power_nets": "VSYS"}, {"detail": 1}, {"passives": []}])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert run(board(tmp_path, U1), **kw)["status"] == "error"


def test_a_missing_or_unreadable_board_is_an_error(tmp_path: Path) -> None:
    assert run(tmp_path / "no.kicad_pcb")["status"] == "error"
    refused = run(board(tmp_path, U1).with_suffix(".kicad_pro"))  # JSON, not a board: never read as an empty one
    assert refused["status"] == "error" and "could not read the board" in refused["reason"]


def test_the_check_never_writes(tmp_path: Path) -> None:
    pcb = board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir()}
    run(pcb, detail=True)
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir()} == before


# --- the tool --------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_tool_is_read_only_and_its_text_states_the_limits() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import verification

    server = MCPServer("t")
    assert "check_passive_distance" in verification.build(server)
    tool = next(t for t in await server.list_tools() if t.name == "check_passive_distance")
    assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint is False
    assert set(tool.input_schema["properties"]) == {
        "pcb_path", "passives", "parts", "max_distance_mm", "power_nets", "use_name_patterns", "detail"}
    assert tool.input_schema["required"] == ["pcb_path"]
    text = " ".join(tool.description.split())
    for phrase in ("pad centre to pin centre", "screening figure", "not_measured", "status incomplete",
                   "check_decoupling_placement", "Not a verdict on layout quality", "not verify_board",
                   "nearest pin, which need not be the pin the part was meant for"):
        assert phrase in text, phrase


@pytest.mark.asyncio
async def test_a_call_through_the_server_returns_the_report(tmp_path: Path) -> None:
    from mcp.client import Client

    from boardproof.server import build_server

    pcb = board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "verification"})
        result = await client.call_tool("check_passive_distance", {"pcb_path": str(pcb)})
    assert json.loads(result.content[0].text)["summary"]["over_threshold"] == 1


def test_the_skill_names_the_tool_and_its_limit() -> None:
    skill = " ".join((FIXTURES.parents[1] / ".claude/skills/kicad-pcb/placement.md").read_text(encoding="utf-8").split())
    for phrase in ("check_passive_distance", "`not_measured`", "screening figure"):
        assert phrase in skill, phrase


def test_over_the_installed_demo_boards_every_board_reads_and_every_passive_is_accounted_for(kicad_demos_dir: Path) -> None:
    boards = [b for b in sorted(kicad_demos_dir.rglob("*.kicad_pcb")) if "backup" not in str(b).lower()]
    assert boards
    total = 0
    for b in boards:
        report = run(b, detail=True)
        assert report["status"] != "error", (b.name, report)
        accounted = len(report["passives"]) + report["not_measured"]["count"]
        assert accounted == report["summary"]["passives_found"], b.name
        total += accounted
    assert total > 100


# --- ends that disagree about the bound (review of a290cb3, BLOCKS 1) -----------------------------------------------


@pytest.mark.parametrize("name", ["+BATT", "+3.3V_ESP", "VEE", "GND-ISO", "Earth"])
def test_an_unknown_rail_or_ground_name_never_makes_a_far_passive_read_clean(tmp_path: Path, name: str) -> None:
    u2 = fp("U2", 131, 100, pad("1", 0, 0, name))  # next to R1's second pad; R1's FB pad is 30 mm from U1
    report = run(board(tmp_path, U1, u2, two("R1", 130, 100, "FB", name)))
    assert report["status"] == "incomplete" and report["summary"]["coverage_complete"] is False
    assert report["summary"]["coverage_gaps"] == ["ends_disagree"] and report["summary"]["ends_disagree"] == 1
    assert report["ends_disagree"] == {"count": 1, "references": ["R1"]}
    assert rows(report)["R1"]["farther"] == {"pad": "1", "net": "FB", "pin": "U1.1", "distance_mm": 30.0}


def test_a_recognised_suffixed_rail_judges_the_signal_end_and_the_far_passive_is_a_finding(tmp_path: Path) -> None:
    u2 = fp("U2", 131, 100, pad("1", 0, 0, "+3.3VA"))  # a supply name since issue 727
    report = run(board(tmp_path, U1, u2, two("R1", 130, 100, "FB", "+3.3VA")))
    assert report["status"] == "findings" and "+3.3VA" in report["classification"]["power_nets"]
    assert rows(report)["R1"]["over_threshold"] is True and rows(report)["R1"]["distance_mm"] == 30.0


def test_two_near_ends_agree_and_two_far_ends_are_a_finding(tmp_path: Path) -> None:
    u2 = fp("U2", 102, 100, pad("1", 0, 0, "IN"))
    near = run(board(tmp_path, U1, u2, two("R1", 101, 100, "FB", "IN"), name="near"))
    assert near["status"] == "none_found" and "farther" not in rows(near)["R1"]
    far = run(board(tmp_path, U1, u2, two("R1", 150, 100, "FB", "IN"), name="far"))
    assert far["status"] == "findings" and far["ends_disagree"]["count"] == 0


def test_the_cap_never_hides_a_flagged_row(tmp_path: Path) -> None:
    u2 = fp("U2", 100, 100, pad("1", 0, 0, "FB"))
    nodes = [two(f"R{i}", 101 + i * 0.1, 100, "FB", "GND") for i in range(1, 61)]
    report = run(board(tmp_path, U1, u2, *nodes, two("R99", 100, 100, "FB", "ORPHAN")))
    assert report["passives_truncated"] is True and report["passives"][0]["reference"] == "R99"


# --- a caller's rail name that names nothing (BLOCKS 2) --------------------------------------------------------------


def test_a_power_net_that_is_no_net_of_the_board_is_named_and_never_clean(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND")), power_nets=["FB_TYPO", "+3V3"])
    assert report["classification"]["unknown_power_nets"] == ["FB_TYPO"]
    assert report["summary"]["coverage_gaps"] == ["unknown_power_nets"] and report["status"] == "incomplete"


# --- guards the first tests did not hold (BLOCKS 4) ------------------------------------------------------------------


def test_the_pad_centre_includes_the_drill_offset(tmp_path: Path) -> None:
    offset = ('(pad "1" thru_hole rect (at 0 0) (size 2 2) (drill 0.8 (offset 3 0)) (layers "*.Cu") (net "FB") '
              f'(uuid "{uid()}"))')
    assert rows(run(board(tmp_path, U1, fp("R1", 130, 100, offset))))["R1"]["distance_mm"] == 33.0


def test_a_through_hole_pad_is_on_both_sides(tmp_path: Path) -> None:
    j1 = fp("J1", 100, 100, pad("1", 0, 0, "IN", kind="thru_hole"))
    report = run(board(tmp_path, j1, two("R1", 101, 100, "IN", "GND", layer="B.Cu")))
    assert rows(report)["R1"]["same_side"] is True


def test_a_non_plated_hole_is_not_a_pin(tmp_path: Path) -> None:
    hole = (f'(pad "1" np_thru_hole circle (at 0 0) (size 1 1) (drill 1) (layers "*.Cu") (net "FB") (uuid "{uid()}"))')
    report = run(board(tmp_path, U1, fp("J1", 130, 100, hole), two("R1", 130, 100, "FB", "GND")))
    assert rows(report)["R1"]["pin"] == "U1.1"


def test_no_passive_is_ever_a_pin_to_another(tmp_path: Path) -> None:
    pcb = board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), two("R2", 130, 101, "FB", "GND"),
                two("X1", 130, 102, "FB", "GND"))
    # R2 is a passive by the rule although not selected; X1 only because it was selected
    assert rows(run(pcb, passives=["R1"], parts=["R*", "U*"]))["R1"]["pin"] == "U1.1"
    assert rows(run(pcb, passives=["R1", "X1"]))["R1"]["pin"] == "U1.1"


def test_parts_that_look_like_passives_are_named(tmp_path: Path) -> None:
    nodes = (U1, *[fp(ref, 140, 100 + i, pad("1", 0, 0, "FB")) for i, ref in enumerate(["R?", "RS1", "CP1", "LED1"])])
    report = run(board(tmp_path, *nodes, two("R1", 101, 100, "FB", "GND")))
    assert report["classification"]["parts_with_passive_like_references"] == ["CP1", "R?", "RS1"]


@pytest.mark.asyncio
async def test_every_parameter_reaches_the_check_through_the_server(tmp_path: Path) -> None:
    from mcp.client import Client

    from boardproof.server import build_server

    pcb = board(tmp_path, U1, fp("J1", 129, 100, pad("1", 0, 0, "FB")), two("R1", 130, 100, "FB", "GND"),
                two("C1", 103, 102, "+3V3", "GND"))
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "verification"})
        result = await client.call_tool("check_passive_distance", {
            "pcb_path": str(pcb), "passives": ["R*"], "parts": ["U*"], "power_nets": ["NOPE"],
            "use_name_patterns": False, "max_distance_mm": 31.0, "detail": True})
    report = json.loads(result.content[0].text)
    [row] = report["passives"]
    assert (row["reference"], row["pin"], row["over_threshold"]) == ("R1", "U1.1", False) and "pads" in row
    assert report["classification"]["unknown_power_nets"] == ["NOPE"] and report["threshold_mm"] == 31.0
    assert report["classification"]["power_nets"] == []


@pytest.mark.asyncio
async def test_the_default_bound_is_stated_once() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import verification

    server = MCPServer("t")
    verification.build(server)
    tool = next(t for t in await server.list_tools() if t.name == "check_passive_distance")
    assert tool.input_schema["properties"]["max_distance_mm"]["default"] == pd.DEFAULT_MAX_DISTANCE_MM
    source = (FIXTURES.parents[1] / "src/boardproof/toolsets/verification.py").read_text(encoding="utf-8")
    assert "max_distance_mm: float = passive_distance.DEFAULT_MAX_DISTANCE_MM" in source


# --- every connected end not on a net named like ground is compared (delta review 1) ---------------------------------


@pytest.mark.parametrize("name", ["GND-ISO", "Earth"])
def test_a_far_decoupling_capacitor_on_an_unknown_ground_never_reads_clean(tmp_path: Path, name: str) -> None:
    u2 = fp("U2", 131, 100, pad("1", 0, 0, name))  # next to C1's ground pad; its +3V3 pad is far from U1's supply pin
    report = run(board(tmp_path, U1, u2, two("C1", 130, 100, "+3V3", name)))
    assert report["status"] == "incomplete" and report["ends_disagree"]["references"] == ["C1"]
    assert rows(report)["C1"]["farther"]["net"] == "+3V3"


def test_a_supply_end_with_no_part_pin_is_partly_measured(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "+12V")))
    assert rows(report)["R1"]["nets_without_part_pin"] == ["+12V"]
    assert report["partly_measured"]["references"] == ["R1"] and report["status"] == "incomplete"


def test_the_row_distance_of_a_signal_passive_is_never_a_supply_end(tmp_path: Path) -> None:
    row = rows(run(board(tmp_path, U1, fp("R1", 100, 102, pad("1", 0, 0, "+3V3"), pad("2", 30, 0, "SDA"))),
                   detail=True))["R1"]
    assert (row["net"], row["basis"]) == ("SDA", "signal")
    assert [(p["net"], p["distance_mm"]) for p in row["pads"]] == [("+3V3", 0.0), ("SDA", pytest.approx(30.2655))]


@pytest.mark.parametrize("bound, disagrees", [(1.0, True), (30.0, False), (29.0, True), (0.5, False)])
def test_an_end_exactly_on_the_bound_is_within_it(tmp_path: Path, bound: float, disagrees: bool) -> None:
    # R1: pad 1 is 1.0 mm from U1.1 (FB), pad 2 is 30.0 mm from U2.1 (IN)
    u2 = fp("U2", 132, 100, pad("1", 0, 0, "IN"))
    r1 = fp("R1", 101, 100, pad("1", 0, 0, "FB"), pad("2", 1, 0, "IN"))
    report = run(board(tmp_path, U1, u2, r1), max_distance_mm=bound)
    assert report["ends_disagree"]["count"] == int(disagrees)


# --- unreferenced footprints (delta review 1, regression) ------------------------------------------------------------


def test_an_unreferenced_two_pad_footprint_with_one_netted_pad_is_named(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), two("", 130, 110, "FB", None)))
    assert report["unreferenced_footprints"]["count"] == 1 and report["status"] == "incomplete"


def test_an_unreferenced_footprint_with_no_net_is_not_named(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), two("", 130, 110, None, None)))
    assert report["unreferenced_footprints"]["count"] == 0 and report["status"] == "none_found"


# --- the tool text says what the code does ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_tool_text_names_only_emitted_reasons_and_the_end_rule() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import verification

    server = MCPServer("t")
    verification.build(server)
    tool = next(t for t in await server.list_tools() if t.name == "check_passive_distance")
    text = " ".join(tool.description.split())
    assert "empty_reference" not in text and "every passive that could not be judged" not in text
    for phrase in ("nets named like ground", "unreferenced_footprints", "supply ends included"):
        assert phrase in text, phrase
