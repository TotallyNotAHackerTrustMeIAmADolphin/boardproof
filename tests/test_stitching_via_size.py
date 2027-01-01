"""The via size of propose_stitching_vias keeps the board's minimums (GitHub issue 911).

The board is the island board of ``test_zone_islands`` (KiCad's own refill). The limits are the three project minimums and
the custom rules for a via; how KiCad combines them was measured on kicad-cli 10.0.9 (issue 911).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import kicad_cli, stitching_vias as sv, write_layer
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
