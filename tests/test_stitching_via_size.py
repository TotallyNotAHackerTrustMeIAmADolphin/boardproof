"""The via size of propose_stitching_vias keeps the board's minimums (GitHub issue 911).

The board is the island board of ``test_zone_islands`` (KiCad's own refill). The limits are the three project minimums and
the custom rules for a via; how KiCad combines them was measured on kicad-cli 10.0.9 (issue 911).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import board_rules, kicad_cli, stitching_vias as sv, write_layer, zone_islands
from tests.test_zone_islands import island_board

MINIMUMS = ("min_via_diameter", "min_through_hole_diameter", "min_via_annular_width")


def _board(tmp_path: Path, minimums: dict | None = None, rules: str | None = None, zone_clearance: float | None = None) -> Path:
    pcb = island_board(tmp_path, refill=zone_clearance is None)
    if zone_clearance is not None:
        root = write_layer.load(pcb)
        for zone in (n for n in root.children if not n.is_atom and n.name == "zone"):
            zone.find("connect_pads").find("clearance").set_value(0, zone_clearance)
        write_layer.save(root, pcb)
        kicad_cli.refill_and_save(pcb)
    if minimums:
        pro = pcb.with_suffix(".kicad_pro")
        data = json.loads(pro.read_text())
        data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {}).update(minimums)
        write_layer.save_project(data, pro)
    if rules is not None:
        write_layer.save_bytes(f"(version 1)\n{rules}\n".encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    return pcb


def _rule(name: str, kind: str, limits: str, condition: str = "") -> str:
    where = f' (condition "{condition}")' if condition else ""
    return f'(rule "{name}" (constraint {kind} {limits}){where})'


def _propose(pcb: Path, tmp_path: Path) -> dict:
    return sv.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")


def _sizes(proposal: dict) -> list[tuple[float, float]]:
    assert proposal["status"] == "proposed", proposal
    return sorted({(v["size"], v["drill"]) for v in proposal["vias"]})


@pytest.mark.parametrize(
    ("minimums", "want"),
    [
        ({"min_via_diameter": 1.5}, (1.5, 0.3)),
        ({"min_through_hole_diameter": 0.5}, (0.7, 0.5)),  # the ring stays at KiCad's default 0.1 mm
        ({"min_via_annular_width": 0.3}, (0.9, 0.3)),
        ({"min_through_hole_diameter": 0.508, "min_via_annular_width": 0.0}, (0.708, 0.508)),
    ],
)
def test_the_proposed_via_keeps_the_minimum_and_the_confirm_accepts_it(tmp_path: Path, minimums: dict, want: tuple) -> None:
    pcb = _board(tmp_path, minimums)
    proposal = _propose(pcb, tmp_path)
    assert _sizes(proposal) == [want]
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"])
    assert done["status"] == "stitched", done


@pytest.mark.parametrize(
    ("rules", "want"),
    [
        (_rule("d", "via_diameter", "(min 0.8mm)"), (0.8, 0.3)),
        (_rule("h", "hole_size", "(min 0.45mm)", "A.Type == 'Via'"), (0.65, 0.45)),
        (_rule("r", "annular_width", "(min 0.2mm)"), (0.7, 0.3)),
        (_rule("d", "via_diameter", "(max 0.55mm)"), (0.55, 0.3)),
        (_rule("h", "hole_size", "(max 0.25mm)") + _rule("m", "hole_size", "(min 0.2mm)"), (0.6, 0.25)),
        (_rule("pads", "via_diameter", "(min 2mm)", "A.Type == 'Pad'"), (0.6, 0.3)),
        (_rule("other net", "via_diameter", "(min 2mm)", "A.NetName == 'VCC'"), (0.6, 0.3)),
        (_rule("unread", "via_diameter", "(min 0.8mm)", "A.insideCourtyard('U1')"), (0.8, 0.3)),
    ],
)
def test_a_custom_rule_for_the_via_counts(tmp_path: Path, rules: str, want: tuple) -> None:
    pcb = _board(tmp_path, rules=rules)
    proposal = _propose(pcb, tmp_path)
    assert _sizes(proposal) == [want]


def test_a_rule_replaces_only_the_side_it_states(tmp_path: Path) -> None:
    minimums = {"min_via_diameter": 0.8}
    assert _sizes(_propose(_board(tmp_path / "max", minimums, _rule("d", "via_diameter", "(max 2mm)")), tmp_path / "max")) == [(0.8, 0.3)]
    assert _sizes(_propose(_board(tmp_path / "min", minimums, _rule("d", "via_diameter", "(min 0.5mm)")), tmp_path / "min")) == [(0.6, 0.3)]


def test_an_unread_condition_keeps_the_boards_minimum(tmp_path: Path) -> None:
    rules = _rule("d", "via_diameter", "(min 0.5mm)", "A.insideCourtyard('U1')")
    assert _sizes(_propose(_board(tmp_path, {"min_via_diameter": 0.8}, rules), tmp_path)) == [(0.8, 0.3)]


@pytest.mark.parametrize(
    ("minimums", "rules", "names"),
    [
        ({"min_via_diameter": 0.8}, _rule("small", "via_diameter", "(max 0.7mm)"), ["min_via_diameter", "small"]),
        ({"min_through_hole_diameter": 0.4}, _rule("fine", "hole_size", "(max 0.35mm)"), ["min_through_hole_diameter", "fine"]),
        ({"min_via_annular_width": 0.2}, _rule("thin", "annular_width", "(max 0.15mm)"), ["min_via_annular_width", "thin"]),
        ({"min_via_annular_width": 0.3}, _rule("small", "via_diameter", "(max 0.5mm)"), ["min_via_annular_width", "small"]),
        ({"min_through_hole_diameter": 0.6}, _rule("small", "via_diameter", "(max 0.6mm)"), ["min_through_hole_diameter", "small"]),
        ({"min_via_diameter": 1.5, "min_via_annular_width": 0.1}, _rule("thin", "annular_width", "(max 0.2mm)") + _rule("fine", "hole_size", "(max 0.5mm)"), ["min_via_diameter", "thin", "fine"]),
        ({"min_via_diameter": 12.0}, None, ["min_via_diameter"]),
    ],
)
def test_no_size_left_is_incomplete_and_names_the_minimum(tmp_path: Path, minimums: dict, rules: str | None, names: list) -> None:
    proposal = _propose(_board(tmp_path, minimums, rules), tmp_path)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal
    assert all(n in proposal["reason"] for n in names), proposal["reason"]
    assert [a["proposed_via"] for a in proposal["areas_without_via"]] == [None]


@pytest.mark.parametrize(
    "rules",
    ["(rule broken (constraint via_diameter (min 0.8mm))", _rule("sum", "via_diameter", "(min 0.4mm + 0.4mm)")],
)
def test_custom_rules_that_are_not_read_are_incomplete(tmp_path: Path, rules: str) -> None:
    proposal = _propose(_board(tmp_path, rules=rules), tmp_path)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal
    assert "custom rules" in proposal["reason"], proposal


def test_a_room_too_small_for_the_larger_via_says_the_size(tmp_path: Path) -> None:
    proposal = _propose(_board(tmp_path, {"min_via_diameter": 9.0}), tmp_path)
    assert proposal["status"] == "nothing_to_do", proposal
    assert "9.0/0.3 mm" in proposal["areas_without_via"][0]["reason"]


def test_a_via_point_keeps_the_boards_clearance_where_the_zone_states_less(tmp_path: Path) -> None:
    """The finder keeps the zone's clearance only (0 here); the board asks 0.8 mm, and KiCad's refill moves a via that touches
    other copper onto that net (the multichannel_mixer demo)."""
    pcb = _board(tmp_path, {"min_clearance": 0.8, "min_via_diameter": 1.5}, zone_clearance=0.0)
    proposal = _propose(pcb, tmp_path)
    assert proposal["status"] == "proposed", proposal
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"])
    assert done["status"] == "stitched", done


def test_an_area_with_no_point_that_keeps_the_clearance_says_so(tmp_path: Path) -> None:
    proposal = _propose(_board(tmp_path, {"min_clearance": 5.0}, zone_clearance=0.0), tmp_path)
    assert proposal["status"] == "nothing_to_do", proposal
    assert "clearance" in proposal["areas_without_via"][0]["reason"], proposal


def _rule_area(forbidden: str) -> str:
    flags = " ".join(f"({k} {'not_allowed' if k == forbidden else 'allowed'})" for k in ("tracks", "vias", "pads", "copperpour", "footprints"))
    return ('(zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f1") (hatch edge 0.5) '
            f"(connect_pads (clearance 0)) (min_thickness 0.25) (keepout {flags}) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
            "(polygon (pts (xy 137 79) (xy 160 79) (xy 160 96) (xy 137 96))))")


@pytest.mark.parametrize("forbidden", ["tracks", "pads", "footprints"])
def test_a_rule_area_that_allows_vias_takes_no_point_away(tmp_path: Path, forbidden: str) -> None:
    pcb = island_board(tmp_path, extra=(_rule_area(forbidden),))
    proposal = _propose(pcb, tmp_path)
    assert proposal["status"] == "proposed", proposal
    assert sv.confirm_stitching_vias(pcb, proposal["revision_token"])["status"] == "stitched"


def test_a_rule_area_that_forbids_vias_takes_the_points(tmp_path: Path) -> None:
    proposal = _propose(island_board(tmp_path, extra=(_rule_area("vias"),)), tmp_path)
    assert proposal["status"] == "nothing_to_do", proposal
    assert "clearance" in proposal["areas_without_via"][0]["reason"], proposal


def test_a_picked_via_counts_for_the_next_but_asks_no_clearance_of_its_own_net(tmp_path: Path) -> None:
    pick = sv._picker(island_board(tmp_path))
    first = (148.62, 87.12)
    assert pick("GND", [first], 0.6, 0.3) == 0
    assert pick("GND", [first], 0.6, 0.3) is None  # its hole
    assert pick("GND", [(149.27, 87.12)], 0.6, 0.3) == 0  # 0.05 mm of copper, 0.35 mm between the holes


def test_a_conditioned_hole_to_hole_rule_counts_as_if_it_held(tmp_path: Path) -> None:
    pick = sv._picker(_board(tmp_path, rules=_rule("far", "hole_to_hole", "(min 1mm)", "A.Type == 'Pad' && B.Type == 'Pad'")))
    assert pick("GND", [(148.62, 87.12)], 0.6, 0.3) == 0
    assert pick("GND", [(149.27, 87.12)], 0.6, 0.3) is None


def test_a_conditioned_edge_rule_counts_as_if_it_held_and_the_reason_says_so(tmp_path: Path) -> None:
    rules = _rule("edge", "edge_clearance", "(min 12mm)", "A.Type == 'Via'")
    proposal = _propose(_board(tmp_path, rules=rules), tmp_path)
    assert proposal["status"] == "nothing_to_do", proposal
    assert "as if it always held" in proposal["areas_without_via"][0]["reason"], proposal
    assert f"the {zone_islands.MAX_PICKS} deepest" in proposal["areas_without_via"][0]["reason"], proposal
    assert "as if it always held" in sv.SIZE_SENTENCE


def test_two_vias_are_crowded_by_the_larger_one() -> None:
    regions = [{"proposed_via": {"x": 0.0, "y": 0.0, "size": 2.0}}, {"proposed_via": {"x": 1.5, "y": 0.0, "size": 0.6}}]
    zone_islands._drop_crowded(regions, 0.25)
    assert regions[1]["proposed_via"] is None and regions[1]["reason"] == zone_islands.CROWDED


def test_the_area_is_scanned_with_the_nets_own_size(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)

    def point(**kw) -> tuple:
        via = zone_islands.find_cut_off_zone_areas(pcb, ["GND"], **kw)["areas"][0]["proposed_via"]
        return (via["x"], via["y"]) if via else ()

    assert point(size_of=lambda _net: (5.0, 0.3)) == point(via_size_mm=5.0) != point()


def test_a_rule_that_kicad_does_not_report_as_an_error_changes_no_size(tmp_path: Path) -> None:
    rules = '(rule "off" (severity ignore) (constraint via_diameter (min 2mm)))'
    assert _sizes(_propose(_board(tmp_path, rules=rules), tmp_path)) == [(0.6, 0.3)]


def test_rules_that_are_not_read_are_incomplete_without_any_area(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None)
    write_layer.save_bytes(b"(version 1)\n(rule broken\n", pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    assert _propose(pcb, tmp_path)["status"] == "incomplete"


def test_a_net_class_that_is_not_resolved_gives_no_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a):
        raise ValueError("no such class")

    monkeypatch.setattr(board_rules, "_netclass_chain", broken)
    proposal = _propose(island_board(tmp_path), tmp_path)
    assert proposal["status"] == "incomplete" and "net class not resolved" in proposal["reason"], proposal
    assert "net class not resolved" in proposal["areas_without_via"][0]["reason"], proposal  # before any point is judged


def test_vias_that_cannot_be_judged_are_incomplete(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text())
    data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rule_severities", {})["unconnected_items"] = "ignore"
    write_layer.save_project(data, pro)
    proposal = _propose(pcb, tmp_path)
    assert proposal["status"] == "incomplete" and "could not be judged" in proposal["reason"], proposal
    assert "unconnected_items" in proposal["reason"], proposal


def test_a_ring_of_no_width_is_no_via(tmp_path: Path) -> None:
    proposal = _propose(_board(tmp_path, {"min_via_annular_width": 0.0}, _rule("none", "annular_width", "(max 0mm)")), tmp_path)
    assert proposal["status"] == "incomplete" and "annular width" in proposal["reason"], proposal


def test_a_rule_that_lowers_the_edge_minimum_is_not_taken_and_the_reason_says_so(tmp_path: Path) -> None:
    pcb = _board(tmp_path, {"min_copper_edge_clearance": 12.0}, _rule("near", "edge_clearance", "(min 0.1mm)"))
    proposal = _propose(pcb, tmp_path)
    assert proposal["status"] == "nothing_to_do", proposal
    assert "never lowers the board's own" in proposal["areas_without_via"][0]["reason"], proposal
    assert "never lowers the board's own" in sv.SIZE_SENTENCE
