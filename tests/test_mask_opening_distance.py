"""Tests for report_mask_opening_distances (src/boardproof/mask_opening_distance.py; GitHub issue 740)."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import connector_pin_labels, kicad_cli, mask_opening_distance, write_layer
from boardproof.toolsets import verification


def _write_board(tmp_path: Path, body: str, *, setup: str = "(pad_to_mask_clearance 0.05)", sm_to_cu: float = 0.1, dru: str | None = None) -> Path:
    pcb = tmp_path / "board.kicad_pcb"
    pro = tmp_path / "board.kicad_pro"
    sexp = parse_string(
        f"""(kicad_pcb
          (version 20260206)
          (generator "pcbnew")
          (generator_version "10.0")
          (general (thickness 1.6))
          (paper "A4")
          (layers
            (0 "F.Cu" signal)
            (2 "B.Cu" signal)
            (37 "F.Mask" user)
            (39 "B.Mask" user)
            (44 "Edge.Cuts" user)
          )
          (setup {setup})
          (gr_rect (start 0 0) (end 50 30) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-000000000001"))
          {body}
        )"""
    )
    write_layer.save(sexp, pcb)
    pro_data = {
        "board": {
            "design_settings": {
                "rules": {
                    "min_clearance": 0.1,
                    "solder_mask_to_copper_clearance": sm_to_cu,
                },
                "rule_severities": {
                    "solder_mask_bridge": "error",
                    "clearance": "error",
                },
            }
        }
    }
    write_layer.save_project(pro_data, pro)
    if dru is not None:
        write_layer.save_bytes(dru.encode("utf-8"), tmp_path / "board.kicad_dru", verify=lambda _p: [])
    return pcb


def _run_drc(pcb: Path, _tmp_path: Path) -> dict:
    return kicad_cli.run_drc(pcb, severity_all=True, timeout=60)


def test_shared_mask_margin_precedence_and_legacy_max():
    pad = parse_string('(pad "1" smd rect (at 0 0) (size 1 1) (solder_mask_margin 0.02))')
    pad_zero = parse_string('(pad "1" smd rect (at 0 0) (size 1 1) (solder_mask_margin 0.0))')
    pad_none = parse_string('(pad "1" smd rect (at 0 0) (size 1 1))')
    fp = parse_string('(footprint "T:FP" (solder_mask_margin 0.1))')
    fp_none = parse_string('(footprint "T:FP")')
    setup = parse_string("(setup (pad_to_mask_clearance 0.2))")

    # Innermost-wins for mask_opening_distance:
    assert connector_pin_labels.effective_mask_margin(pad, fp, setup) == pytest.approx(0.02)
    assert connector_pin_labels.effective_mask_margin(pad_zero, fp, setup) == pytest.approx(0.0)
    assert connector_pin_labels.effective_mask_margin(pad_none, fp, setup) == pytest.approx(0.1)
    assert connector_pin_labels.effective_mask_margin(pad_none, fp_none, setup) == pytest.approx(0.2)
    assert connector_pin_labels.effective_mask_margin(pad_none, fp_none, None) == pytest.approx(0.0)

    # Legacy silkscreen helper stays conservative max(0.0, ...):
    assert connector_pin_labels._mask_margin(pad, fp, setup) == pytest.approx(0.2)


def test_pad_footprint_board_margins_and_kicad_cli_agreement(tmp_path: Path):
    """Distances agree with kicad-cli on a board with pad, footprint, and board margins."""
    body = """
      (footprint "Test:FP1" (layer "F.Cu") (at 5 5) (uuid "00000000-0000-0000-0000-000000000010")
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000019"))
        (solder_mask_margin 0.1)
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (solder_mask_margin 0.2) (net "A") (uuid "00000000-0000-0000-0000-000000000011"))
        (pad "2" smd rect (at 5 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000012"))
      )
      (footprint "Test:FP2" (layer "F.Cu") (at 15 5) (uuid "00000000-0000-0000-0000-000000000020")
        (property "Reference" "U2" (at 0 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000029"))
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000021"))
      )
      (footprint "Test:FP3" (layer "F.Cu") (at 20 5) (uuid "00000000-0000-0000-0000-000000000030")
        (property "Reference" "U3" (at 0 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000039"))
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (solder_mask_margin 0.0) (net "A") (uuid "00000000-0000-0000-0000-000000000031"))
      )
      (segment (start 4 6.23) (end 6 6.23) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000101"))
      (segment (start 9 6.13) (end 11 6.13) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000102"))
      (segment (start 14 6.08) (end 16 6.08) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000103"))
      (segment (start 19 6.03) (end 21 6.03) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000104"))
      (segment (start 4 3.85) (end 6 3.85) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000105"))
    """
    pcb = _write_board(tmp_path, body, setup="(pad_to_mask_clearance 0.05)", sm_to_cu=0.1)
    report = mask_opening_distance.report_mask_opening_distances(pcb, min_mm=0.05, detail=True)

    assert report["status"] == "complete"
    assert report["coverage_complete"] is True
    assert report["bare_count"] == 1

    # Index rows by (reference, pad, bare)
    by_key = {(r["opening"]["reference"], r["opening"]["pad"], r["bare"]): r for r in report["rows"]}

    # U1.1 bare track inside opening (margin 0.2 -> opening edge at 4.3, track edge at 4.35 -> inside by 0.05)
    bare = by_key[("U1", "1", True)]
    assert bare["distance_to_opening_mm"] == 0.0
    assert bare["distance_to_copper_mm"] == pytest.approx(0.15, abs=0.001)
    assert bare["below_min"] is True
    assert report["rows"][0]["bare"] is True  # sorted first

    # U1.1 nearest non-bare track (margin 0.2 -> opening edge 5.7, track edge 5.73 -> gap 0.03, copper gap 0.23)
    u1_1 = by_key[("U1", "1", False)]
    assert u1_1["margin_mm"] == pytest.approx(0.2)
    assert u1_1["distance_to_opening_mm"] == pytest.approx(0.03, abs=0.001)
    assert u1_1["distance_to_copper_mm"] == pytest.approx(0.23, abs=0.001)
    assert u1_1["below_min"] is True

    # U1.2 inherits footprint margin 0.1 -> opening edge 5.6, track edge 5.63 -> gap 0.03, copper gap 0.13
    u1_2 = by_key[("U1", "2", False)]
    assert u1_2["margin_mm"] == pytest.approx(0.1)
    assert u1_2["distance_to_opening_mm"] == pytest.approx(0.03, abs=0.001)
    assert u1_2["distance_to_copper_mm"] == pytest.approx(0.13, abs=0.001)

    # U2.1 inherits board margin 0.05 -> opening edge 5.55, track edge 5.58 -> gap 0.03, copper gap 0.08
    u2_1 = by_key[("U2", "1", False)]
    assert u2_1["margin_mm"] == pytest.approx(0.05)
    assert u2_1["distance_to_opening_mm"] == pytest.approx(0.03, abs=0.001)
    assert u2_1["distance_to_copper_mm"] == pytest.approx(0.08, abs=0.001)

    # U3.1 explicit pad margin 0.0 overrides board 0.05 -> opening edge 5.5, track edge 5.53 -> gap 0.03, copper gap 0.03
    u3_1 = by_key[("U3", "1", False)]
    assert u3_1["margin_mm"] == pytest.approx(0.0)
    assert u3_1["distance_to_opening_mm"] == pytest.approx(0.03, abs=0.001)
    assert u3_1["distance_to_copper_mm"] == pytest.approx(0.03, abs=0.001)

    # Cross-check against real kicad-cli DRC clearance actual distances
    drc = _run_drc(pcb, tmp_path)
    actual_by_pad: dict[str, float] = {}
    for v in drc.get("violations", []):
        if v["type"] == "clearance":
            m = re.search(r"actual\s+([0-9]+(?:[.,][0-9]+)?)\s*mm", v["description"])
            if m:
                dist = float(m.group(1).replace(",", "."))
                for it in v.get("items", []):
                    desc = it.get("description", "")
                    pm = re.search(r"Pad\s+(\d+)\s+\[A\]\s+of\s+(U\d+)", desc)
                    if pm:
                        key = f"{pm.group(2)}.{pm.group(1)}"
                        actual_by_pad[key] = min(actual_by_pad.get(key, math.inf), dist)

    assert actual_by_pad["U1.1"] == pytest.approx(bare["distance_to_copper_mm"], abs=0.001)
    assert actual_by_pad["U1.2"] == pytest.approx(u1_2["distance_to_copper_mm"], abs=0.001)
    assert actual_by_pad["U2.1"] == pytest.approx(u2_1["distance_to_copper_mm"], abs=0.001)
    assert actual_by_pad["U3.1"] == pytest.approx(u3_1["distance_to_copper_mm"], abs=0.001)

    # And solder_mask_bridge reports all four pads (opening gaps <= 0.03 < 0.1)
    bridge_pads = set()
    for v in drc.get("violations", []):
        if v["type"] == "solder_mask_bridge":
            for it in v.get("items", []):
                pm = re.search(r"Pad\s+(\d+)\s+\[A\]\s+of\s+(U\d+)", it.get("description", ""))
                if pm:
                    bridge_pads.add(f"{pm.group(2)}.{pm.group(1)}")
    assert bridge_pads == {"U1.1", "U1.2", "U2.1", "U3.1"}


def test_untented_via_graphic_and_pour(tmp_path: Path):
    body = """
      (via (at 10 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "A") (tenting none) (uuid "00000000-0000-0000-0000-000000000201"))
      (via (at 10 20) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "A") (tenting front back) (uuid "00000000-0000-0000-0000-000000000202"))
      (segment (start 9 10.98) (end 11 10.98) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000210"))
      (segment (start 9 20.98) (end 11 20.98) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000211"))
      (gr_rect (start 25 10) (end 26 11) (stroke (width 0.1) (type solid)) (fill yes) (layer "F.Mask") (uuid "00000000-0000-0000-0000-000000000301"))
      (segment (start 24 10.5) (end 27 10.5) (width 0.2) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000310"))
      (footprint "Test:FP" (layer "F.Cu") (at 35 10) (uuid "00000000-0000-0000-0000-000000000400")
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000409"))
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000401"))
      )
      (zone (net "B") (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000501")
        (polygon (pts (xy 33 10.6) (xy 37 10.6) (xy 37 13) (xy 33 13)))
        (filled_polygon (layer "F.Cu") (pts (xy 33 10.6) (xy 37 10.6) (xy 37 13) (xy 33 13)))
      )
    """
    pcb = _write_board(tmp_path, body, setup="(pad_to_mask_clearance 0.05)", sm_to_cu=0.1)
    report = mask_opening_distance.report_mask_opening_distances(pcb, side="front", min_mm=0.05, detail=True)

    assert report["coverage_complete"] is True
    # Only untented via produces a via opening (tented via does not)
    via_rows = [r for r in report["rows"] if r["opening"]["kind"] == "via"]
    assert len(via_rows) == 1
    assert via_rows[0]["opening"]["uuid"] == "00000000-0000-0000-0000-000000000201"
    # Via at (10,10) radius 0.4 + margin 0.05 = 0.45; track edge at 10.48 -> gap 0.03, copper gap 0.08
    assert via_rows[0]["distance_to_opening_mm"] == pytest.approx(0.03, abs=0.001)
    assert via_rows[0]["distance_to_copper_mm"] == pytest.approx(0.08, abs=0.001)
    assert via_rows[0]["below_min"] is True

    # Mask graphic has track passing through it -> bare row!
    gfx_bare = [r for r in report["rows"] if r["opening"]["kind"] == "graphic" and r["bare"]]
    assert len(gfx_bare) == 1
    assert gfx_bare[0]["distance_to_opening_mm"] == 0.0
    assert gfx_bare[0]["distance_to_copper_mm"] is None
    assert gfx_bare[0]["below_min"] is True

    # Pad R1.1 vs zone pour B at y=10.6 (pad edge 10.5, opening edge 10.55 -> gap 0.05, copper gap 0.10)
    pour_rows = [r for r in report["rows"] if r["opening"]["kind"] == "pad" and r["copper"]["kind"] == "pour"]
    assert len(pour_rows) == 1
    assert pour_rows[0]["distance_to_opening_mm"] == pytest.approx(0.05, abs=0.001)
    assert pour_rows[0]["distance_to_copper_mm"] == pytest.approx(0.10, abs=0.001)
    assert pour_rows[0]["below_min"] is False


def test_min_mm_sorting_and_side_filter(tmp_path: Path):
    body = """
      (footprint "Test:FP" (layer "F.Cu") (at 5 5) (uuid "00000000-0000-0000-0000-000000000010")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000011"))
        (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000012"))
      )
      (segment (start 4 6.2) (end 6 6.2) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000101"))
      (segment (start 14 6.08) (end 16 6.08) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000102"))
      (footprint "Test:BP" (layer "B.Cu") (at 5 15) (uuid "00000000-0000-0000-0000-000000000020")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu" "B.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000021"))
      )
      (segment (start 4 16.06) (end 6 16.06) (width 1.0) (layer "B.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000201"))
    """
    pcb = _write_board(tmp_path, body, setup="(pad_to_mask_clearance 0.05)")
    report = mask_opening_distance.report_mask_opening_distances(pcb, min_mm=0.05, detail=True)
    dists = [r["distance_to_opening_mm"] for r in report["rows"]]
    assert dists == sorted(dists)
    assert report["below_min_count"] == 2  # B.Cu (0.01) and pad 2 (0.03); pad 1 is 0.15

    front_only = mask_opening_distance.report_mask_opening_distances(pcb, side="front", detail=True)
    assert {r["side"] for r in front_only["rows"]} == {"front"}
    back_only = mask_opening_distance.report_mask_opening_distances(pcb, side="back", detail=True)
    assert {r["side"] for r in back_only["rows"]} == {"back"}


def test_unreadable_opening_and_dru_make_result_incomplete(tmp_path: Path):
    # A pad missing (size ...) cannot be read -> coverage_complete False, status "incomplete"
    body = """
      (footprint "Test:FP" (layer "F.Cu") (at 5 5) (uuid "00000000-0000-0000-0000-000000000010")
        (pad "1" smd rect (at 0 0) (layers "F.Cu" "F.Mask") (net "A")
          (uuid "00000000-0000-0000-0000-000000000011"))
      )
    """
    pcb = _write_board(tmp_path, body)
    report = mask_opening_distance.report_mask_opening_distances(pcb)
    assert report["coverage_complete"] is False
    assert report["status"] == "incomplete"
    assert report["unread"]

    # Sibling .kicad_dru mentioning solder_mask_expansion -> incomplete
    dru_dir = tmp_path / "dru_case"
    dru_dir.mkdir()
    pcb2 = _write_board(
        dru_dir,
        '(footprint "Test:FP" (layer "F.Cu") (at 5 5) (uuid "00000000-0000-0000-0000-000000000010")'
        ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000011")))',
        dru='(version 1)\n(rule "m" (constraint solder_mask_expansion (min 0.1mm)))\n',
    )
    report2 = mask_opening_distance.report_mask_opening_distances(pcb2)
    assert report2["coverage_complete"] is False
    assert report2["status"] == "incomplete"
    assert any("solder_mask_expansion" in u["reason"] for u in report2["unread"])


def test_input_validation_errors(tmp_path: Path):
    pcb = _write_board(tmp_path, "")
    assert mask_opening_distance.report_mask_opening_distances(tmp_path / "missing.kicad_pcb")["status"] == "error"
    assert mask_opening_distance.report_mask_opening_distances(pcb, side="top")["status"] == "error"
    assert mask_opening_distance.report_mask_opening_distances(pcb, min_mm=-0.1)["status"] == "error"
    assert mask_opening_distance.report_mask_opening_distances(pcb, min_mm=float("nan"))["status"] == "error"
    assert mask_opening_distance.report_mask_opening_distances(pcb, min_mm=True)["status"] == "error"  # type: ignore[arg-type]


def test_read_only_and_tool_surface(tmp_path: Path):
    from mcp.server.mcpserver import MCPServer

    pcb = _write_board(
        tmp_path,
        '(footprint "Test:FP" (layer "F.Cu") (at 5 5) (uuid "00000000-0000-0000-0000-000000000010")'
        ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000011")))'
        '(segment (start 4 6.1) (end 6 6.1) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000101"))',
    )
    before = pcb.read_bytes()

    mcp = MCPServer("test")
    names = verification.build(mcp)
    assert "report_mask_opening_distances" in names

    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "report_mask_opening_distances")
    assert tool.annotations.read_only_hint is True

    out = mask_opening_distance.report_mask_opening_distances(pcb)
    assert out["status"] == "complete"
    assert pcb.read_bytes() == before


def test_unfilled_copper_zone_is_incomplete(tmp_path: Path):
    body = """
      (footprint "Test:FP" (layer "F.Cu") (at 10 10) (uuid "00000000-0000-0000-0000-000000000010")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "A") (uuid "00000000-0000-0000-0000-000000000011"))
      )
      (zone (net "B") (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000501")
        (polygon (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15)))
      )
    """
    pcb = _write_board(tmp_path, body)
    report = mask_opening_distance.report_mask_opening_distances(pcb)
    assert report["status"] == "incomplete"
    assert report["coverage_complete"] is False
    assert any(u["kind"] == "zone" and "no stored fill" in u["reason"] for u in report["unread"])


def test_board_zone_on_mask_layer_is_incomplete(tmp_path: Path):
    body = """
      (zone (net "") (layer "F.Mask") (uuid "00000000-0000-0000-0000-000000000502")
        (polygon (pts (xy 10 10) (xy 15 10) (xy 15 15) (xy 10 15)))
      )
      (segment (start 8 12) (end 17 12) (width 0.2) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000101"))
    """
    pcb = _write_board(tmp_path, body)
    report = mask_opening_distance.report_mask_opening_distances(pcb)
    assert report["status"] == "incomplete"
    assert report["coverage_complete"] is False
    assert any(u.get("item") == "zone" for u in report["unread"])


def _load_sexp(body: str):
    return parse_string(
        f"""(kicad_pcb
          (version 20260206)
          (generator "pcbnew")
          (generator_version "10.0")
          (layers
            (0 "F.Cu" signal)
            (2 "B.Cu" signal)
            (37 "F.Mask" user)
            (39 "B.Mask" user)
            (44 "Edge.Cuts" user)
          )
          (setup (pad_to_mask_clearance 0.05))
          {body}
        )"""
    )


@pytest.mark.parametrize(
    "tenting",
    [
        "(tenting bogus)",
        "(tenting (front))",
        "(tenting)",
        "(tenting yes)",
        "(tenting (front maybe))",
    ],
)
def test_malformed_tenting_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tenting: str):
    pcb = _write_board(tmp_path, "")
    tree = _load_sexp(
        f'(via (at 10 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "A") {tenting} (uuid "00000000-0000-0000-0000-000000000201"))'
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: tree)
    report = mask_opening_distance.report_mask_opening_distances(pcb)
    assert report["status"] == "incomplete"
    assert report["coverage_complete"] is False
    assert any("tenting" in u["reason"] for u in report["unread"])


@pytest.mark.parametrize(
    "padstack",
    [
        '(padstack (mode custom) (layer "F.Cu" (shape rect) (size 2.0 0.8)))',
        '(padstack (mode custom) (layer "F.Cu" (size 2.0 0.8)))',
        '(padstack (mode custom) (layer "F.Cu" (shape oval) (size 1.0)))',
    ],
)
def test_non_circular_or_two_value_via_padstack_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, padstack: str):
    pcb = _write_board(tmp_path, "")
    tree = _load_sexp(
        f'(via (at 10 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "A") (tenting none) {padstack} (uuid "00000000-0000-0000-0000-000000000201"))'
        '(segment (start 10 11.0) (end 10 12.0) (width 0.2) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000210"))'
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: tree)
    report = mask_opening_distance.report_mask_opening_distances(pcb)
    assert report["status"] == "incomplete"
    assert report["coverage_complete"] is False
    assert any(u["kind"] == "via" for u in report["unread"])


def test_degenerate_filled_polygon_is_incomplete(tmp_path: Path):
    body = """
      (zone (net "B") (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000501")
        (polygon (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15)))
        (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 15 5)))
      )
    """
    pcb = _write_board(tmp_path, body)
    report = mask_opening_distance.report_mask_opening_distances(pcb)
    assert report["status"] == "incomplete"
    assert report["coverage_complete"] is False
    assert any(u["kind"] == "zone" and "filled_polygon" in u["reason"] for u in report["unread"])


def test_solder_mask_to_copper_clearance_brackets_opening_distance(tmp_path: Path):
    """FOLLOW-UP: bracket opening distance (0.03 mm) with kicad-cli solder_mask_bridge at 0.025 vs 0.035 mm."""
    body = """
      (footprint "Test:FP1" (layer "F.Cu") (at 5 5) (uuid "00000000-0000-0000-0000-000000000010")
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000019"))
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (solder_mask_margin 0.2) (net "A") (uuid "00000000-0000-0000-0000-000000000011"))
      )
      (segment (start 4 6.23) (end 6 6.23) (width 1.0) (layer "F.Cu") (net "B") (uuid "00000000-0000-0000-0000-000000000101"))
    """
    below_dir = tmp_path / "below"
    above_dir = tmp_path / "above"
    below_dir.mkdir()
    above_dir.mkdir()
    pcb_below = _write_board(below_dir, body, setup="(pad_to_mask_clearance 0.05)", sm_to_cu=0.025)
    pcb_above = _write_board(above_dir, body, setup="(pad_to_mask_clearance 0.05)", sm_to_cu=0.035)

    report = mask_opening_distance.report_mask_opening_distances(pcb_below, detail=True)
    assert report["rows"][0]["distance_to_opening_mm"] == pytest.approx(0.03, abs=0.001)

    drc_below = _run_drc(pcb_below, below_dir)
    drc_above = _run_drc(pcb_above, above_dir)
    assert not any(v["type"] == "solder_mask_bridge" for v in drc_below.get("violations", []))
    assert any(v["type"] == "solder_mask_bridge" for v in drc_above.get("violations", []))

