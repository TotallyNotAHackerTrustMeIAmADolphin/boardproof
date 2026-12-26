"""Issue 743: verify_board lists tracks and vias below their net class beside the verdict."""

from __future__ import annotations

import json
from pathlib import Path

from boardproof import verify_board, write_layer
from boardproof.server import build_server
from boardproof.verify_board import shape_for_display, snapshot_rules
from tests._fixture_copy import copy_fixture
from tests._kicad_faults import rewrite_bytes

FIXTURE = Path(__file__).parent / "fixtures" / "verify_pass_base"
PCB_NAME = "verify_pass_base.kicad_pcb"
PRO_NAME = "verify_pass_base.kicad_pro"


def _copy_base(tmp_path: Path) -> tuple[Path, Path]:
    dest = tmp_path / "board"
    copy_fixture(FIXTURE, dest)
    return dest / PCB_NAME, dest / PRO_NAME


def _clean_drc(pcb: Path, *, refill_zones: bool = True, schematic_parity: bool = False, **_: object) -> dict:
    return {
        "$schema": "https://schemas.kicad.org/drc.v1.json",
        "kicad_version": "10.0.0",
        "coordinate_units": "mm",
        "source": str(pcb),
        "violations": [],
        "unconnected_items": [],
        "schematic_parity": [],
        "ignored_checks": [],
    }


def _touch_refill(pcb: Path) -> None:
    rewrite_bytes(pcb, lambda b: b)


def _grade(pcb: Path, *, baseline: dict | None = None) -> dict:
    if baseline is None:
        baseline = snapshot_rules(pcb, drc=_clean_drc)
    return verify_board.verify_board(
        pcb,
        parity="not_applicable",
        parity_reason="test fixture without schematic",
        baseline=baseline,
        drc=_clean_drc,
        refill=_touch_refill,
    )


def _set_default_netclass(pro: Path, **changes: float) -> None:
    data = json.loads(pro.read_text(encoding="utf-8"))
    for cls in data["net_settings"]["classes"]:
        if cls["name"] == "Default":
            cls.update(changes)
    write_layer.save_project(data, pro)


def _add_forced_neck_fixture(tmp_path: Path) -> Path:
    """Copy the small fixture and build a narrow-pitch pad entry that forces a neck.

    Uses the write layer (never raw text) on a tmp_path copy.
    """
    from kicad_tools.sexp import parse_string

    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, track_width=0.4, clearance=0.2)

    # Add two adjacent pads (VCC and GND) with 0.2 mm width and 0.2 mm gap (0.4 mm pitch),
    # so w_limit = s + 2(g - c) = 0.2 + 2(0.2 - 0.2) = 0.2 mm < 0.4 mm class width.
    # Then attach a 0.2 mm wide, 0.9 mm long VCC segment starting at the VCC pad centre.
    root = write_layer.load(pcb)
    fp = parse_string(
        '(footprint "Test:Narrow" (layer "F.Cu") (at 100 100)'
        ' (property "Reference" "U9")'
        ' (pad "1" smd rect (at 0 0) (size 0.2 0.8) (layers "F.Cu" "F.Paste" "F.Mask") (net "VCC"))'
        ' (pad "2" smd rect (at 0.4 0) (size 0.2 0.8) (layers "F.Cu" "F.Paste" "F.Mask") (net "GND")))'
    )
    seg = parse_string(
        '(segment (start 100 100) (end 100 99.1) (width 0.2) (layer "F.Cu")'
        ' (net "VCC") (uuid "00000000-0000-0000-0000-000000007431"))'
    )
    root.children.append(fp)
    root.children.append(seg)
    write_layer.save(root, pcb)
    return pcb


def test_clean_board_has_checked_empty_under_width(tmp_path: Path) -> None:
    pcb, _pro = _copy_base(tmp_path)
    result = _grade(pcb)

    assert result["verdict"] == "PASS"
    uw = result["under_width"]
    assert uw["status"] == "checked"
    assert uw["reason"] is None
    assert uw["items"] == []
    assert uw["forced_count"] == 0
    assert uw["unforced_count"] == 0
    assert uw["checked"] == 6


def test_unforced_undercut_is_listed_beside_pass(tmp_path: Path) -> None:
    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, track_width=0.4)

    result = _grade(pcb)

    assert result["verdict"] == "PASS"
    uw = result["under_width"]
    assert uw["status"] == "checked"
    assert uw["unforced_count"] == 6
    assert uw["forced_count"] == 0
    assert len(uw["items"]) == 6
    item = next(i for i in uw["items"] if i["net"] == "VCC")
    assert item["layer"] == "F.Cu"
    assert item["start"] and item["end"]
    assert item["delivered_mm"] == 0.25
    assert item["required_mm"] == 0.4
    assert item["forced"] is False
    assert item["neck_verdict"] == "fail"
    assert item["neck_reason"] == "not_forced_by_pad_geometry"


def test_forced_neck_is_listed_and_marked_forced(tmp_path: Path) -> None:
    pcb = _add_forced_neck_fixture(tmp_path)

    result = _grade(pcb)

    assert result["verdict"] == "PASS"
    uw = result["under_width"]
    assert uw["status"] == "checked"
    neck = next(i for i in uw["items"] if i["net"] == "VCC" and i["delivered_mm"] == 0.2)
    assert neck["layer"] == "F.Cu"
    assert neck["start"] == [100.0, 100.0]
    assert neck["end"] == [100.0, 99.1]
    assert neck["required_mm"] == 0.4
    assert neck["forced"] is True
    assert neck["neck_verdict"] == "necked"
    assert neck["neck_reason"] == "forced_neck"
    assert neck["neck_pad"]
    assert uw["forced_count"] >= 1


def test_under_width_via_is_listed_with_position(tmp_path: Path) -> None:
    from kicad_tools.sexp import parse_string

    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, via_diameter=0.6, via_drill=0.3)

    root = write_layer.load(pcb)
    via = parse_string(
        '(via (at 145 88.77) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu")'
        ' (net "GND") (uuid "00000000-0000-0000-0000-000000007432"))'
    )
    root.children.append(via)
    write_layer.save(root, pcb)

    result = _grade(pcb)

    assert result["verdict"] == "PASS"
    uw = result["under_width"]
    assert uw["status"] == "checked"
    vias = [i for i in uw["items"] if i["kind"] == "via"]
    assert len(vias) == 2  # diameter and drill
    dims = {i["dimension"]: i for i in vias}
    assert dims["diameter"]["net"] == "GND"
    assert dims["diameter"]["layer"] == "F.Cu-B.Cu"
    assert dims["diameter"]["at"] == [145.0, 88.77]
    assert dims["diameter"]["delivered_mm"] == 0.45
    assert dims["diameter"]["required_mm"] == 0.6
    assert dims["diameter"]["forced"] is False
    assert dims["drill"]["delivered_mm"] == 0.2
    assert dims["drill"]["required_mm"] == 0.3
    assert dims["drill"]["forced"] is False


def test_missing_project_is_not_checked_never_none_found(tmp_path: Path) -> None:
    pcb, pro = _copy_base(tmp_path)
    pro.unlink()

    result = verify_board.verify_board(
        pcb,
        parity="not_applicable",
        parity_reason="test fixture without schematic",
        drc=_clean_drc,
    )

    uw = result["under_width"]
    assert uw["status"] == "not_checked"
    assert uw["reason"]
    assert uw["items"] is None


def test_unreadable_project_is_not_checked_never_none_found(tmp_path: Path) -> None:
    pcb, pro = _copy_base(tmp_path)
    rewrite_bytes(pro, lambda _: b"{not valid json")

    result = verify_board.verify_board(
        pcb,
        parity="not_applicable",
        parity_reason="test fixture without schematic",
        drc=_clean_drc,
    )

    uw = result["under_width"]
    assert uw["status"] == "not_checked"
    assert uw["reason"]
    assert uw["items"] is None


def test_incomplete_early_return_is_not_checked(tmp_path: Path) -> None:
    pcb, _pro = _copy_base(tmp_path)
    result = verify_board.verify_board(
        pcb,
        parity="not_applicable",
        parity_reason="test",
        baseline={},
        baseline_path=tmp_path / "b.json",
        drc=_clean_drc,
    )
    assert result["verdict"] == "INCOMPLETE"
    uw = result["under_width"]
    assert uw["status"] == "not_checked"
    assert uw["items"] is None


def test_shape_for_display_keeps_complete_under_width_list(tmp_path: Path) -> None:
    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, track_width=0.4)
    result = _grade(pcb)
    shaped = shape_for_display(result, detail=False)

    assert shaped["under_width"] == result["under_width"]
    assert len(shaped["under_width"]["items"]) == 6
    assert list(shaped)[:3] == ["verdict", "incomplete_reasons", "notes"]


def test_tool_description_and_docs_mention_under_width() -> None:
    mcp = build_server()
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    desc = tools["verify_board"].description
    assert "under_width" in desc
    assert "forced" in desc
    assert "not_checked" in desc
    assert "PASS" in desc

    testing_doc = (Path(__file__).parent.parent / "docs" / "TESTING.md").read_text(encoding="utf-8")
    assert "under_width" in testing_doc
    assert "forced" in testing_doc
