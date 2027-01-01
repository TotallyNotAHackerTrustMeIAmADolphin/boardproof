"""The ``placement_quality`` warning of the placement checks and the route proposal (GitHub issue 924).

The real board is the rung-1 layout: U1.4 has C3 beside it, U2.3 (nearest C2, 6.1 mm) and U2.2 (nearest C1, 3.55 mm)
have no capacitor within 3 mm. C2 stands 9.6 mm from U1.4 too, which C3 serves.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import decoupling_check, placement_quality, write_layer
from boardproof.toolsets import verification
from tests import test_pad_shape_readers as shapes
from tests import test_pre_order_false_alarms as alarms
from tests import test_route_drc_refill_917 as route
from tests.test_decoupling_check import BOARD, mutated


def test_pins_without_a_near_capacitor_and_the_capacitors_they_lack_are_named() -> None:
    block = placement_quality.block(BOARD)
    caps = block["capacitors"]
    assert block["status"] == "findings" and "before_routing" not in block
    assert (caps["supply_pins_judged"], caps["supply_pins_without_capacitor"], caps["capacitors_too_far"]) == (3, 2, 2)
    assert caps["worst"] == ["C2 6.10 mm from U2.3", "C1 3.55 mm from U2.2"]  # C3 serves U1.4
    assert caps["worst_pins"] == ["U2.3 6.10 mm from C2", "U2.2 3.55 mm from C1"]
    assert "check_passive_distance" in block["full_list"] and block["not_checked"]


def test_a_pin_that_loses_its_capacitor_is_named_and_the_block_takes_a_read_tree(tmp_path: Path) -> None:
    board = mutated(tmp_path, c3_at=(160.0, 120.0, 0))
    block = placement_quality.block(board, write_layer.load(board))
    assert block["capacitors"]["supply_pins_without_capacitor"] == 3
    assert "U1.4 9.61 mm from C2" in block["capacitors"]["worst_pins"]


def test_a_rail_with_no_capacitor_at_all_is_a_finding(tmp_path: Path) -> None:
    root = write_layer.load(BOARD)
    for node in [n for n in root.children if n.name == "footprint"]:
        if any(c.name == "property" and list(c.values[:2]) == ["Reference", "C1"] for c in node.children):
            root.children.remove(node)
    board = tmp_path / "no_c1.kicad_pcb"
    write_layer.save(root, board)
    caps = placement_quality.block(board)["capacitors"]
    assert caps["pins_with_no_capacitor_to_ground_on_their_net"] == "1: U2.2"
    assert caps["supply_pins_without_capacitor"] == 2


def _fake(monkeypatch: pytest.MonkeyPatch, pins: dict, unsure: set = frozenset(), gaps: tuple = (), passives: tuple = (),
          bulk: set = frozenset()) -> dict:
    def decoupling(_path, *, pins: dict, **_kw):
        pins.update(pins=found, unsure_nets=set(unsure), bulk=set(bulk))
        return {"status": "ok", "summary": {"coverage_gaps": list(gaps)}}

    found = pins
    monkeypatch.setattr(placement_quality.decoupling_check, "check_decoupling_placement", decoupling)
    monkeypatch.setattr(placement_quality.passive_distance, "check_passive_distance", lambda *_a, **_k: {
        "status": "none_found", "passives": list(passives), "summary": {"coverage_gaps": []}})
    return placement_quality.block("x")


def _row(ref: str, distance: float, basis: str = "signal") -> dict:
    return {"reference": ref, "kind": ref.rstrip("0123456789"), "distance_mm": distance, "over_threshold": distance > 10,
            "pin": "U1.1", "net": "n", "basis": basis}


def test_what_is_not_proven_is_not_judged_and_never_reads_as_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    block = _fake(monkeypatch, {
        ("U1", "1", "+3V3"): [(1.0, 5.0, "C1")],  # near only by an outline that is not exact
        ("U1", "2", "+5V"): [(9.0, 9.0, "C2")],  # another capacitor of its net was not measured
        ("U1", "3", "VCC"): [(0.5, 0.5, "C3")],
    }, unsure={"+5V"}, passives=(_row("R1", 2.0),))
    caps = block["capacitors"]
    assert caps["pins_not_judged"] == "2: U1.1, U1.2"
    assert caps["supply_pins_without_capacitor"] == 0 and block["status"] == "incomplete"


def test_all_near_is_none_found_and_a_gap_of_a_check_takes_that_away(monkeypatch: pytest.MonkeyPatch) -> None:
    near = {("U1", "1", "VCC"): [(0.5, 0.5, "C1")]}
    assert _fake(monkeypatch, near, passives=(_row("R1", 2.0),))["status"] == "none_found"
    block = _fake(monkeypatch, near, gaps=("unclassified_shared_nets",), passives=(_row("R1", 2.0),))
    assert block["status"] == "incomplete" and "unclassified_shared_nets" in block["not_checked"][0]


def test_the_worst_three_passives_and_no_supply_capacitor_among_them(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = (_row("C9", 40.0, "supply"), _row("R1", 11.0), _row("R2", 14.0), _row("L1", 20.0, "supply"), _row("C4", 12.0), _row("R3", 3.0))
    block = _fake(monkeypatch, {}, passives=rows)
    passives = block["passives"]
    assert (passives["over_bound"], passives["checked"]) == (4, 5) and block["status"] == "findings"
    assert [r.split()[0] for r in passives["worst"]] == ["L1", "R2", "C4"]


def test_further_capacitors_of_a_served_rail_and_bulk_ones_of_another_part_are_not_too_far(monkeypatch: pytest.MonkeyPatch) -> None:
    block = _fake(monkeypatch, {
        ("U1", "1", "+3V3"): [(0.5, 0.5, "C1"), (30.0, 30.0, "C2")],
        ("U1", "2", "+5V"): [(5.0, 5.0, "C6"), (6.0, 6.0, "C4"), (8.0, 8.0, "C3"), (9.0, 9.0, "C5")],
        ("U1", "3", "+5V"): [(0.4, 0.4, "C6")],
    }, bulk={"C4"})
    assert block["capacitors"]["capacitors_too_far"] == 1 and block["capacitors"]["worst"] == ["C3 8.00 mm from U1.2"]  # C6 serves, C4 is bulk, C5 is further


def test_a_board_that_cannot_be_read_has_no_counts(tmp_path: Path) -> None:
    block = placement_quality.block(tmp_path / "missing.kicad_pcb")
    assert block["status"] == "incomplete"
    for part in ("capacitors", "passives"):
        assert block[part]["status"] == "incomplete" and block[part]["reason"] and len(block[part]) == 2


def test_the_check_names_the_nets_of_a_capacitor_it_did_not_measure(tmp_path: Path) -> None:
    root = write_layer.load(BOARD)
    twin = next(n for n in root.children if n.name == "footprint"
                and any(c.name == "property" and list(c.values[:2]) == ["Reference", "C1"] for c in n.children))
    root.children.append(twin)
    board = tmp_path / "twin.kicad_pcb"
    write_layer.save(root, board)
    seen: dict = {}
    decoupling_check.check_decoupling_placement(board, pins=seen)
    assert "/VBUS_F" in seen["unsure_nets"]


@pytest.mark.parametrize("tool", ["pcb_check_collisions", "pcb_check_placement"])
def test_the_check_answers_carry_the_block_and_keep_their_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    mcp = MCPServer("test")
    verification.build(mcp)
    fn = {t.name: t.fn for t in mcp._tool_manager.list_tools()}[tool]  # type: ignore[attr-defined]
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copyfile(BOARD.with_suffix(suffix), tmp_path / f"b{suffix}")
    with_block = fn(str(tmp_path / "b.kicad_pcb"))
    assert with_block["placement_quality"]["capacitors"]["capacitors_too_far"] == 2
    assert len(json.dumps(with_block["placement_quality"], indent=2)) < 1500  # it shares the answer budget
    monkeypatch.setattr(placement_quality, "block", lambda *_a, **_k: {"status": "none_found"})
    without = fn(str(tmp_path / "b.kicad_pcb"))
    verdict = ("status", "reason", "passed", "violation_count", "collision_count", "counts_by_kind", "clearance_count")
    assert {k: with_block.get(k) for k in verdict} == {k: without.get(k) for k in verdict}


@pytest.mark.parametrize("backend", ["freerouting", "kicad_routing_tools"])
def test_a_route_proposal_carries_the_block_and_says_when_to_repair(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    pcb = route._board(tmp_path)
    asked: list = []

    def block(path, root=None, *, route: bool = False) -> dict:
        asked.append(route)
        return {"status": "warning"}

    monkeypatch.setattr(placement_quality, "block", block)
    (route._stub_freerouting(monkeypatch, pcb) if backend == "freerouting" else route._stub_router(monkeypatch, route.ACROSS))
    result = route._tools()["propose_route_with_retry"](
        str(pcb), backend=backend, acknowledge_unmodeled_zone_risk=True, max_attempts=1)
    assert result["placement_quality"] == {"status": "warning"} and asked == [True], result


def test_the_sentence_about_routing_comes_with_findings_only(monkeypatch: pytest.MonkeyPatch) -> None:
    assert placement_quality.block(BOARD, route=True)["before_routing"] == placement_quality.BEFORE_ROUTING
    _fake(monkeypatch, {})
    assert "before_routing" not in placement_quality.block("x", route=True)


def _footprint(root, ref: str):
    return next(n for n in root.children if n.name == "footprint"
                and any(c.name == "property" and list(c.values[:2]) == ["Reference", ref] for c in n.children))


def _pad(footprint, number: str):
    return next(c for c in footprint.children if c.name == "pad" and str(c.values[0]) == number)


def _saved(root, tmp_path: Path) -> Path:
    write_layer.save(root, tmp_path / "m.kicad_pcb")
    return tmp_path / "m.kicad_pcb"


@pytest.mark.parametrize("case", ["dnp", "unconnected-(C3-Pad2)", "/RESET"])
def test_a_capacitor_that_is_not_proven_to_decouple_serves_no_pin(tmp_path: Path, case: str) -> None:
    root = write_layer.load(BOARD)
    c3 = _footprint(root, "C3")  # the one beside U1.4
    if case == "dnp":
        c3.find("attr").children.append(write_layer.symbol("dnp"))
    else:
        net = _pad(c3, "2").find("net")
        write_layer.set_string(net, len(net.values) - 1, case)
    caps = placement_quality.block(_saved(root, tmp_path))["capacitors"]
    if case == "dnp":
        assert caps["supply_pins_without_capacitor"] == 3
    else:
        assert caps["pins_not_judged"] == "1: U1.4" and caps["supply_pins_without_capacitor"] == 2


@pytest.mark.parametrize("case", ["no_reference", "unnumbered_pad", "unmeasured_pad"])
def test_the_check_names_the_nets_of_what_may_be_a_capacitor(tmp_path: Path, case: str) -> None:
    root = write_layer.load(BOARD)
    c1 = _footprint(root, "C1")
    if case == "no_reference":
        prop = next(c for c in c1.children if c.name == "property" and c.values[0] == "Reference")
        write_layer.set_string(prop, 1, "")
    elif case == "unnumbered_pad":
        write_layer.set_string(_pad(c1, "1"), 0, "")
    else:
        shapes._replace_pad(root, "C1", "1", shapes._spec(shapes.TWICE))
    seen: dict = {}
    decoupling_check.check_decoupling_placement(_saved(root, tmp_path), pins=seen)
    assert "/VBUS_F" in seen["unsure_nets"]


def test_a_gap_of_the_passives_or_no_judged_pin_takes_none_found_away(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fake(monkeypatch, {}, passives=(_row("R1", 2.0),))["not_checked"] == ["capacitors: no supply pin was judged"]
    near = {("U1", "1", "VCC"): [(0.5, 0.5, "C1")]}
    _fake(monkeypatch, near)
    monkeypatch.setattr(placement_quality.passive_distance, "check_passive_distance", lambda *_a, **_k: {
        "status": "incomplete", "passives": [_row("R1", 2.0)], "summary": {"coverage_gaps": ["not_measured"]}})
    assert placement_quality.block("x")["not_checked"] == ["passives: not_measured"]


@pytest.mark.parametrize("check", ["check_decoupling_placement", "check_passive_distance"])
@pytest.mark.parametrize("fails", ["error", "raises"])
def test_a_part_that_failed_is_named_as_not_checked(monkeypatch: pytest.MonkeyPatch, check: str, fails: str) -> None:
    _fake(monkeypatch, {("U1", "1", "VCC"): [(0.5, 0.5, "C1")]}, passives=(_row("R1", 2.0),))

    def broken(*_a, **_k):
        if fails == "raises":
            raise ValueError("no")
        return {"status": "error", "reason": "no"}

    module = placement_quality.decoupling_check if check.startswith("check_dec") else placement_quality.passive_distance
    monkeypatch.setattr(module, check, broken)
    block = placement_quality.block("x")
    assert block["status"] == "incomplete" and len(block["not_checked"]) == 1


def test_the_check_hands_over_its_bulk_capacitors(tmp_path: Path) -> None:
    alarms._bulk_board(tmp_path, "330uF/35V")  # writes bulk.kicad_pcb, C1 beside an inductor, far from the IC
    seen: dict = {}
    decoupling_check.check_decoupling_placement(tmp_path / "bulk.kicad_pcb", max_pad_gap_mm=3.0, pins=seen)
    assert seen["bulk"] == {"C1"}


def test_a_far_capacitor_that_does_not_go_to_ground_is_not_named(tmp_path: Path) -> None:
    root = write_layer.load(BOARD)
    net = _pad(_footprint(root, "C2"), "2").find("net")  # C2 is the nearest to U2.3, 6.1 mm away
    write_layer.set_string(net, len(net.values) - 1, "/RESET")
    caps = placement_quality.block(_saved(root, tmp_path))["capacitors"]
    assert "C2" not in " ".join(caps["worst"] + caps["worst_pins"])


def test_an_unjudged_bulk_capacitor_is_named_as_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    near = {("U1", "1", "VCC"): [(0.5, 0.5, "C1")]}
    block = _fake(monkeypatch, near, gaps=("bulk_capacitors_not_judged",), passives=(_row("R1", 2.0),))
    assert block["status"] == "incomplete" and block["not_checked"] == ["capacitors: bulk_capacitors_not_judged"]


def test_the_descriptions_an_agent_reads_name_the_block() -> None:
    mcp = MCPServer("test")
    verification.build(mcp)
    route.routing.build(mcp)
    told = {t.name: t.description for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    for tool in ("pcb_check_collisions", "pcb_check_placement", "propose_route_with_retry"):
        assert "placement_quality" in told[tool], tool
