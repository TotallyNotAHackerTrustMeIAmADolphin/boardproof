"""Tests for propose_guided_route / confirm_guided_route (issue 489)."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import LineString, Polygon

from boardproof import changed_copper, checkpoint, drc_compare, guided_route as gr, net_groups, raw_geometry, write_layer
from boardproof.changed_copper import check_changed_copper
from boardproof.kicad_cli import find_kicad_cli
from tests.test_orphan_footprints import _cli

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def _default_pro(
    clearance: float = 0.2,
    track_width: float = 0.25,
    via_diameter: float = 0.6,
    via_drill: float = 0.3,
    min_clearance: float = 0.15,
    min_track_width: float = 0.15,
    min_via_diameter: float = 0.45,
    min_via_drill: float = 0.2,
    min_copper_edge_clearance: float = 0.3,
) -> dict[str, Any]:
    return {
        "board": {
            "design_settings": {
                "rules": {
                    "min_clearance": min_clearance,
                    "min_hole_clearance": 0.25,
                    "min_track_width": min_track_width,
                    "min_via_diameter": min_via_diameter,
                    "min_via_drill": min_via_drill,
                    "min_copper_edge_clearance": min_copper_edge_clearance,
                }
            }
        },
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "clearance": clearance,
                    "track_width": track_width,
                    "via_diameter": via_diameter,
                    "via_drill": via_drill,
                }
            ],
            "meta": {"version": 4},
        },
    }


_OUTLINE = (
    '(gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts")'
    ' (uuid "eeeeeeee-0000-4000-8000-000000000001"))'
)


def make_board(
    tmp_path: Path,
    *,
    extra_nodes: tuple[str, ...] = (),
    pads: tuple[tuple[str, str, float, float, str, int, str], ...] | None = None,
    outline: str = _OUTLINE,
    pro: dict[str, Any] | None = None,
    write_pro: bool = True,
    dru_text: str | None = None,
    name: str = "board.kicad_pcb",
) -> Path:
    """Create a minimal valid 2-layer KiCad board + matching .kicad_pro under ``tmp_path`` via write_layer."""
    if pads is None:
        pads = (
            ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
            ("R2", "1", 16.0, 10.0, "smd", 1, "SIG"),
            ("R3", "1", 10.0, 4.0, "smd", 2, "OTHER"),
            ("R4", "1", 10.0, 16.0, "smd", 2, "OTHER"),
        )
    nets: dict[int, str] = {0: ""}
    for _ref, _p, _x, _y, _kind, net_id, net_name in pads:
        nets[net_id] = net_name
    net_defs = "\n  ".join(f'(net {nid} "{nname}")' for nid, nname in sorted(nets.items()))

    fps = []
    for idx, (ref, pnum, x, y, kind, net_id, net_name) in enumerate(pads, start=1):
        layers = '"*.Cu" "*.Mask"' if kind == "thru_hole" else '"F.Cu" "F.Paste" "F.Mask"'
        drill = "(drill 0.5)" if kind == "thru_hole" else ""
        size = "(size 1.2 1.2)" if kind == "thru_hole" else "(size 0.8 0.8)"
        shape = "circle" if kind == "thru_hole" else "rect"
        fps.append(
            f'(footprint "Test:Pad" (layer "F.Cu") (uuid "aaaaaaaa-0000-4000-8000-{idx:012d}") (at {x} {y})'
            f' (property "Reference" "{ref}" (at 0 -1.5 0) (layer "F.SilkS") (uuid "bbbbbbbb-0000-4000-8000-{idx:012d}"))'
            f' (property "Value" "R" (at 0 1.5 0) (layer "F.Fab") (uuid "cccccccc-0000-4000-8000-{idx:012d}"))'
            f' (pad "{pnum}" {kind} {shape} (at 0 0) {size} {drill} (layers {layers})'
            f' (net {net_id} "{net_name}") (uuid "dddddddd-0000-4000-8000-{idx:012d}")))'
        )
    body = "\n  ".join([net_defs, outline, *fps, *extra_nodes])
    sexp = f"""(kicad_pcb (version 20241229) (generator "pcbnew")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
    (36 "B.SilkS" user "B.Silkscreen")
    (37 "F.SilkS" user "F.Silkscreen")
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (35 "F.Paste" user)
    (48 "B.Fab" user)
    (49 "F.Fab" user)
  )
  (setup (pad_to_mask_clearance 0))
  {body}
)"""
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    pcb = src_dir / name
    root = parse_string(sexp)
    write_layer.save(root, pcb)
    if write_pro:
        pro_data = _default_pro() if pro is None else pro
        write_layer.save_project(pro_data, pcb.with_suffix(".kicad_pro"))
    if dru_text is not None:
        pcb.with_suffix(".kicad_dru").write_text(dru_text, encoding="utf-8")
    return pcb


def _net_id(net: Any) -> int:
    """The net of a ``(net ...)`` node as its number; KiCad 10 writes the name instead."""
    value = str(net.values[0])
    return {"SIG": 1, "OTHER": 2}.get(value) or int(value)


def _raw_segments(pcb: Path) -> list[dict[str, Any]]:
    root = write_layer.load(pcb)
    out = []
    for n in root.children:
        if not n.is_atom and n.name == "segment":
            s = n.find("start")
            e = n.find("end")
            w = n.find("width")
            la = n.find("layer")
            net = n.find("net")
            out.append({
                "start": (float(str(s.values[0])), float(str(s.values[1]))),
                "end": (float(str(e.values[0])), float(str(e.values[1]))),
                "width": float(str(w.values[0])),
                "layer": str(la.values[0]),
                "net_id": _net_id(net),
            })
    return out


def _raw_vias(pcb: Path) -> list[dict[str, Any]]:
    root = write_layer.load(pcb)
    out = []
    for n in root.children:
        if not n.is_atom and n.name == "via":
            at = n.find("at")
            size = n.find("size")
            drill = n.find("drill")
            net = n.find("net")
            out.append({
                "at": (float(str(at.values[0])), float(str(at.values[1]))),
                "size": float(str(size.values[0])),
                "drill": float(str(drill.values[0])),
                "net_id": _net_id(net),
            })
    return out


def _raw_vias_k10(pcb: Path) -> list[tuple[float, float]]:
    root = write_layer.load(pcb)
    return [tuple(float(str(v)) for v in n.find("at").values[:2]) for n in root.children if not n.is_atom and n.name == "via"]


def test_simple_single_net_propose_and_confirm(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    orig_bytes = pcb.read_bytes()

    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    assert prop["revision_token"]
    assert prop["segment_count"] >= 1
    assert prop["via_count"] == 0
    assert prop["routed"][0]["net"] == "SIG"
    assert prop["no_path"] == []
    assert prop["clearance"]["status"] == "complete"
    assert prop["clearance"]["summary"]["violations"] == 0
    assert "only a verify_board PASS" in prop["note"]
    assert pcb.read_bytes() == orig_bytes

    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    assert "only a verify_board PASS" in done["note"]
    assert pcb.read_bytes() == orig_bytes

    out_pcb = Path(done["output_pcb"])
    segs = _raw_segments(out_pcb)
    assert len(segs) >= 1
    assert segs[0]["net_id"] == 1
    assert segs[0]["layer"] == "F.Cu"
    # Verify pad-to-pad start and end points match raw pad centres (4, 10) and (16, 10)
    endpoints = {pt for s in segs for pt in (s["start"], s["end"])}
    assert (4.0, 10.0) in endpoints
    assert (16.0, 10.0) in endpoints

    cc = check_changed_copper(out_pcb, uuids=done["added_uuids"])
    assert cc["status"] == "complete"
    assert cc["summary"]["violations"] == 0

    # Single-use token: second confirm refused
    again = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert again["status"] != "applied"


def test_grid_anchored_at_start_pad_centre_with_offset(tmp_path: Path) -> None:
    ko = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000099")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 8 8.5) (xy 12 8.5) (xy 12 12) (xy 8 12))))'
    )
    pcb = make_board(
        tmp_path,
        extra_nodes=(ko,),
        pads=(
            ("R1", "1", 4.37, 10.23, "smd", 1, "SIG"),
            ("R2", "1", 15.81, 10.23, "smd", 1, "SIG"),
        ),
    )
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    segs = _raw_segments(Path(done["output_pcb"]))
    assert len(segs) > 1
    endpoints = {pt for s in segs for pt in (s["start"], s["end"])}
    assert any(math.hypot(x - 4.37, y - 10.23) < 1e-5 for x, y in endpoints)
    assert any(math.hypot(x - 15.81, y - 10.23) < 1e-5 for x, y in endpoints)
    # Every intermediate vertex (excluding the off-grid end pad centre) must lie on the grid anchored at (4.37, 10.23).
    intermediate = [pt for pt in endpoints if math.hypot(pt[0] - 15.81, pt[1] - 10.23) > 1e-5]
    assert len(intermediate) >= 2
    for x, y in intermediate:
        dx_rem = abs(((x - 4.37) / 0.5) - round((x - 4.37) / 0.5)) * 0.5
        dy_rem = abs(((y - 10.23) / 0.5) - round((y - 10.23) / 0.5)) * 0.5
        assert dx_rem < 1e-5 and dy_rem < 1e-5, f"vertex {(x, y)} not on grid anchored at (4.37, 10.23)"


def test_missing_kicad_pro_refused_issue_480(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, write_pro=False)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "incomplete", prop
    assert prop["revision_token"] is None
    assert "480" in prop["reason"] or "project" in prop["reason"].lower()


def test_unreadable_kicad_dru_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, dru_text='(version 1)\n(rule "bad" (constraint clearance\n')
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "incomplete", prop
    assert prop["revision_token"] is None


def test_keepout_tracks_not_allowed_detours_around(tmp_path: Path) -> None:
    ko = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000001")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 8 7) (xy 12 7) (xy 12 13) (xy 8 13))))'
    )
    pcb = make_board(tmp_path, extra_nodes=(ko,))
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    segs = _raw_segments(Path(done["output_pcb"]))
    # Ensure no segment passes through the keepout interior (x in [8, 12], y in [7, 13])
    for s in segs:
        mid_x = (s["start"][0] + s["end"][0]) / 2.0
        mid_y = (s["start"][1] + s["end"][1]) / 2.0
        assert not (8.0 < mid_x < 12.0 and 7.0 < mid_y < 13.0), f"segment entered keepout: {s}"


def test_keepout_wall_uses_via_to_b_cu_when_allowed(tmp_path: Path) -> None:
    # Full vertical keepout wall across F.Cu blocking direct planar route; B.Cu is free.
    ko = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000002")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 9 0.5) (xy 11 0.5) (xy 11 19.5) (xy 9 19.5))))'
    )
    pcb = make_board(tmp_path, extra_nodes=(ko,))
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu", "B.Cu"]}],
        grid_mm=1.0,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    assert prop["via_count"] >= 2
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    vias = _raw_vias(Path(done["output_pcb"]))
    assert len(vias) >= 2


def test_unreachable_net_returns_no_path_with_blocking_window(tmp_path: Path) -> None:
    # Full vertical keepout wall on F.Cu while only F.Cu is allowed -> unreachable!
    ko = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000003")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 9 0.1) (xy 11 0.1) (xy 11 19.9) (xy 9 19.9))))'
    )
    pcb = make_board(tmp_path, extra_nodes=(ko,))
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=1.0,
        max_nodes=2000,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "no_path", prop
    assert prop["revision_token"] is None
    assert prop["segment_count"] == 0
    assert prop["via_count"] == 0
    assert len(prop["no_path"]) == 1
    np_entry = prop["no_path"][0]
    assert np_entry["net"] == "SIG"
    assert np_entry["status"] == "no_path"
    win = np_entry["blocking_window"]
    assert win["min_x"] < win["max_x"] and win["min_y"] < win["max_y"]


def test_partial_batch_never_writes_unreachable_net(tmp_path: Path) -> None:
    # Box R1/R2? No, box R4 (OTHER) inside a tiny F.Cu keepout square while SIG can still route at y=10.
    ko = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000004")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 8 14) (xy 12 14) (xy 12 18) (xy 8 18))))'
    )
    pcb = make_board(tmp_path, extra_nodes=(ko,))
    prop = gr.propose_guided_route(
        pcb,
        [
            {"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]},
            {"net": "OTHER", "start": "R3.1", "end": "R4.1", "layers": ["F.Cu"]},
        ],
        grid_mm=1.0,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    assert [r["net"] for r in prop["routed"]] == ["SIG"]
    assert [r["net"] for r in prop["no_path"]] == ["OTHER"]
    assert "blocking_window" in prop["no_path"][0]

    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    segs = _raw_segments(Path(done["output_pcb"]))
    assert all(s["net_id"] == 1 for s in segs), "unreachable net OTHER must have 0 segments written"


def test_foreign_filled_zone_is_obstacle(tmp_path: Path) -> None:
    zone = (
        '(zone (net 2) (net_name "OTHER") (layer "F.Cu") (uuid "88888888-0000-4000-8000-000000000001")'
        ' (polygon (pts (xy 8 7) (xy 12 7) (xy 12 13) (xy 8 13)))'
        ' (filled_polygon (layer "F.Cu") (pts (xy 8 7) (xy 12 7) (xy 12 13) (xy 8 13))))'
    )
    pcb = make_board(tmp_path, extra_nodes=(zone,))
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    segs = _raw_segments(Path(done["output_pcb"]))
    for s in segs:
        mid_x = (s["start"][0] + s["end"][0]) / 2.0
        mid_y = (s["start"][1] + s["end"][1]) / 2.0
        assert not (8.0 < mid_x < 12.0 and 7.0 < mid_y < 13.0), f"segment crossed foreign zone: {s}"


def test_project_clearance_from_kicad_pro_controls_routing(tmp_path: Path) -> None:
    # Two foreign pads leave a 2.0 mm centre-to-centre gap at x=10 (y=9 and y=11, size 0.8 each -> 1.2 mm copper gap).
    # With small clearance (0.2), track (0.25) fits through the middle at y=10 (needs 0.25 + 2*0.2 = 0.65 < 1.2).
    # With large clearance (0.6), gap is blocked (needs 0.25 + 2*0.6 = 1.45 > 1.2) -> route must detour around!
    pads = (
        ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
        ("R2", "1", 16.0, 10.0, "smd", 1, "SIG"),
        ("B1", "1", 10.0, 9.0, "smd", 2, "OTHER"),
        ("B2", "1", 10.0, 11.0, "smd", 2, "OTHER"),
    )
    p_tight = make_board(tmp_path / "tight", pads=pads, pro=_default_pro(clearance=0.2, min_clearance=0.15))
    prop_t = gr.propose_guided_route(
        p_tight,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "tight" / "out",
    )
    assert prop_t["status"] == "proposed", prop_t
    assert prop_t["segment_count"] == 1  # straight through y=10

    p_wide = make_board(tmp_path / "wide", pads=pads, pro=_default_pro(clearance=0.6, min_clearance=0.15))
    prop_w = gr.propose_guided_route(
        p_wide,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "wide" / "out",
    )
    assert prop_w["status"] == "proposed", prop_w
    assert prop_w["segment_count"] > 1  # must detour around the gap


def test_waypoints_and_start_direction(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(
        pcb,
        [{
            "net": "SIG",
            "start": "R1.1",
            "end": "R2.1",
            "layers": ["F.Cu"],
            "waypoints": [[10.0, 6.0]],
            "start_direction": "N",
        }],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    segs = _raw_segments(Path(done["output_pcb"]))
    # First segment starts at (4, 10) and heads in KiCad N direction (0, -1) -> y decreases
    first = [s for s in segs if (4.0, 10.0) in (s["start"], s["end"])]
    assert first, segs
    other = first[0]["end"] if first[0]["start"] == (4.0, 10.0) else first[0]["start"]
    assert abs(other[0] - 4.0) < 1e-6 and other[1] < 10.0, first[0]
    # Waypoint (10, 6) was visited
    pts = {pt for s in segs for pt in (s["start"], s["end"])}
    assert any(math.hypot(x - 10.0, y - 6.0) <= 0.6 for x, y in pts)


def test_drift_refuses_confirm(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed"
    # Mutate .kicad_pro after proposal -> drift guard must refuse confirm!
    pro_path = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    data["net_settings"]["classes"][0]["clearance"] = 0.25
    write_layer.save_project(data, pro_path)

    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "error", done
    assert "changed" in done["reason"].lower()


def test_self_check_fires_on_corrupted_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path)
    orig_bytes = pcb.read_bytes()
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop

    real_write = gr._write_plan

    def corrupt_write(src: Path, segs: list, vias: list, out_dir: Path) -> dict:
        bad = [{**s, "width_mm": s["width_mm"] + 0.1} for s in segs]
        return real_write(src, bad, vias, out_dir)

    monkeypatch.setattr(gr, "_write_plan", corrupt_write)
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["ok"] is False
    assert done["code"] == "write_not_verified"
    assert pcb.read_bytes() == orig_bytes
    assert not (tmp_path / "out" / "board.kicad_pcb").exists()


def test_invalid_inputs_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    # Unknown net
    r = gr.propose_guided_route(pcb, [{"net": "NOPE", "start": "R1.1", "end": "R2.1"}])
    assert r["status"] == "error"
    # Wrong pad net
    r = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R3.1"}])
    assert r["status"] == "error"
    # Width below min_track_width
    r = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "width_mm": 0.05}])
    assert r["status"] == "error"
    # Unknown key
    r = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "bogus": 1}])
    assert r["status"] == "error"
    # Bad grid
    r = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1"}], grid_mm=0.0)
    assert r["status"] == "error"


def test_unparseable_keepout_refused_incomplete(tmp_path: Path) -> None:
    from tests._kicad_faults import write_unchecked

    cases = [
        # Unknown copper layer
        '(zone (net 0) (net_name "") (layer "Inner9.Cu") (uuid "99999999-0000-4000-8000-000000000010")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 8 7) (xy 12 7) (xy 12 13) (xy 8 13))))',
        # Missing polygon
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000011")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed)))',
        # Fewer than 3 vertices
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000012")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 8 7) (xy 12 7))))',
        # Unsupported (arc ...) vertex
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000013")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 8 7) (arc (start 8 7) (mid 10 6) (end 12 7)) (xy 12 13) (xy 8 13))))',
    ]
    for i, ko in enumerate(cases):
        pcb = make_board(tmp_path / f"case{i}")
        root = write_layer.load(pcb)
        root.append(parse_string(ko))
        write_unchecked(root, pcb)
        prop = gr.propose_guided_route(
            pcb,
            [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
            grid_mm=0.5,
            output_dir=tmp_path / f"case{i}" / "out",
        )
        assert prop["status"] == "incomplete", (i, prop)
        assert prop["revision_token"] is None


def test_unmeasured_pad_copper_refused_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import changed_copper, raw_geometry

    pcb = make_board(tmp_path)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise raw_geometry.UnmeasuredCopper("synthetic unmeasured pad")

    monkeypatch.setattr(changed_copper, "_pad_shape", boom)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] in ("incomplete", "blocked"), prop
    assert prop["revision_token"] is None


def test_duplicate_pad_ref_refused_incomplete(tmp_path: Path) -> None:
    pcb = make_board(
        tmp_path,
        pads=(
            ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
            ("R1", "1", 16.0, 10.0, "smd", 1, "SIG"),
        ),
    )
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R1.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "incomplete", prop
    assert "duplicate" in prop["reason"].lower()


def test_connectivity_check_exact_ref_pad_and_transitive_disconnect(tmp_path: Path) -> None:
    # 3-pad SIG net where R1.1 connects to R10.10? No, R1.1 and R2.1 are disconnected on board
    # while R10.10 sits nearby with a similar REF prefix.
    pcb = make_board(
        tmp_path,
        pads=(
            ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
            ("R2", "1", 16.0, 10.0, "smd", 1, "SIG"),
            ("R10", "10", 10.0, 10.0, "smd", 1, "SIG"),
        ),
    )
    assert gr._pads_connected_on_board(pcb, "SIG", "R1.1", "R2.1") is False
    assert gr._pads_connected_on_board(pcb, "SIG", "R1.1", "R10.10") is False


def test_missing_edge_clearance_refused(tmp_path: Path) -> None:
    pro = _default_pro()
    del pro["board"]["design_settings"]["rules"]["min_copper_edge_clearance"]
    pcb = make_board(tmp_path, pro=pro)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "incomplete", prop
    assert "min_copper_edge_clearance" in prop["reason"]


def test_via_below_board_minimum_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu", "B.Cu"]}],
        via_size_mm=0.2,
        via_drill_mm=0.1,
        grid_mm=1.0,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "error", prop
    assert "min_via_diameter" in prop["reason"]

    prop2 = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu", "B.Cu"]}],
        via_size_mm=0.5,
        via_drill_mm=0.5,
        grid_mm=1.0,
        output_dir=tmp_path / "out2",
    )
    assert prop2["status"] == "error", prop2
    assert "smaller than via_size_mm" in prop2["reason"]


def test_self_check_fires_on_corrupted_via_layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ko = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000020")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 9 0.5) (xy 11 0.5) (xy 11 19.5) (xy 9 19.5))))'
    )
    pcb = make_board(tmp_path, extra_nodes=(ko,))
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu", "B.Cu"]}],
        grid_mm=1.0,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    assert prop["via_count"] >= 1

    real_write = gr._write_plan

    def corrupt_via_layers(src: Path, segs: list, vias: list, out_dir: Path) -> dict:
        bad_vias = [{**v, "layers": ["F.Cu", "F.Cu"]} for v in vias]
        return real_write(src, segs, bad_vias, out_dir)

    monkeypatch.setattr(gr, "_write_plan", corrupt_via_layers)
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["ok"] is False
    assert done["code"] == "write_not_verified"


def test_self_check_fires_on_extra_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop

    real_write = gr._write_plan

    def add_extra_seg(src: Path, segs: list, vias: list, out_dir: Path) -> dict:
        extra = {"start": [1.0, 1.0], "end": [2.0, 1.0], "width_mm": 0.25, "layer": "F.Cu", "net": "SIG"}
        return real_write(src, [*segs, extra], vias, out_dir)

    monkeypatch.setattr(gr, "_write_plan", add_extra_seg)
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["ok"] is False
    assert done["code"] == "write_not_verified"


def test_4layer_through_via_checks_unlisted_layers(tmp_path: Path) -> None:
    # 4-layer board where route allows only F.Cu and In1.Cu, and B.Cu has a full vias not_allowed keepout.
    # Because through-vias span all 4 layers, the router must NOT place a via through B.Cu.
    ko_f = (
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000030")'
        ' (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 9 0.5) (xy 11 0.5) (xy 11 19.5) (xy 9 19.5))))'
    )
    ko_b = (
        '(zone (net 0) (net_name "") (layer "B.Cu") (uuid "99999999-0000-4000-8000-000000000031")'
        ' (keepout (tracks allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
        ' (polygon (pts (xy 0.5 0.5) (xy 19.5 0.5) (xy 19.5 19.5) (xy 0.5 19.5))))'
    )
    sexp = f"""(kicad_pcb (version 20241229) (generator "pcbnew")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
    (39 "F.Mask" user)
    (35 "F.Paste" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "SIG")
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts") (uuid "eeeeeeee-0000-4000-8000-000000000001"))
  (footprint "Test:Pad" (layer "F.Cu") (uuid "aaaaaaaa-0000-4000-8000-000000000001") (at 4 10)
    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.Mask") (uuid "bbbbbbbb-0000-4000-8000-000000000001"))
    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "SIG") (uuid "dddddddd-0000-4000-8000-000000000001")))
  (footprint "Test:Pad" (layer "F.Cu") (uuid "aaaaaaaa-0000-4000-8000-000000000002") (at 16 10)
    (property "Reference" "R2" (at 0 -1.5 0) (layer "F.Mask") (uuid "bbbbbbbb-0000-4000-8000-000000000002"))
    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "SIG") (uuid "dddddddd-0000-4000-8000-000000000002")))
  {ko_f}
  {ko_b}
)"""
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    pcb = src_dir / "board.kicad_pcb"
    write_layer.save(parse_string(sexp), pcb)
    write_layer.save_project(_default_pro(), pcb.with_suffix(".kicad_pro"))

    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu", "In1.Cu"]}],
        grid_mm=1.0,
        max_nodes=2000,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "no_path", prop
    assert prop["via_count"] == 0


def test_edge_cutout_avoided(tmp_path: Path) -> None:
    from shapely.geometry import LineString, Polygon

    slot = '(gr_rect (start 8 7) (end 12 13) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts") (uuid "eeeeeeee-0000-4000-8000-000000000002"))'
    pcb = make_board(tmp_path, extra_nodes=(slot,))
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    cutout = Polygon([(8, 7), (12, 7), (12, 13), (8, 13)])
    for s in _raw_segments(Path(done["output_pcb"])):
        assert not LineString([s["start"], s["end"]]).intersects(cutout), s


def test_kicad_dru_clearance_steers_route(tmp_path: Path) -> None:
    pads = (
        ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
        ("R2", "1", 16.0, 10.0, "smd", 1, "SIG"),
        ("B1", "1", 10.0, 9.0, "smd", 2, "OTHER"),
        ("B2", "1", 10.0, 11.0, "smd", 2, "OTHER"),
    )
    dru = '(version 1)\n(rule "wide_sig_other"\n  (constraint clearance (min 0.6mm))\n  (condition "A.NetName == \'SIG\' && B.NetName == \'OTHER\'"))\n'
    pcb = make_board(tmp_path, pads=pads, pro=_default_pro(clearance=0.2, min_clearance=0.15), dru_text=dru)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    assert prop["segment_count"] > 1  # custom .kicad_dru forces detour around y=10 gap


def test_start_direction_vector(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(
        pcb,
        [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"], "start_direction": [0, -1]}],
        grid_mm=0.5,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    segs = _raw_segments(Path(done["output_pcb"]))
    first = [s for s in segs if (4.0, 10.0) in (s["start"], s["end"])]
    assert first, segs
    other = first[0]["end"] if first[0]["start"] == (4.0, 10.0) else first[0]["start"]
    assert abs(other[0] - 4.0) < 1e-6 and other[1] < 10.0, first[0]


def test_multi_net_sequential_collision_avoidance(tmp_path: Path) -> None:
    # Two crossing nets on F.Cu only: SIG goes horizontally y=10, OTHER goes vertically x=10.
    # Sequential routing on F.Cu must route SIG first, then OTHER must find no_path (or detour) without crossing SIG!
    pcb = make_board(
        tmp_path,
        pads=(
            ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
            ("R2", "1", 16.0, 10.0, "smd", 1, "SIG"),
            ("R3", "1", 10.0, 4.0, "smd", 2, "OTHER"),
            ("R4", "1", 10.0, 16.0, "smd", 2, "OTHER"),
        ),
    )
    prop = gr.propose_guided_route(
        pcb,
        [
            {"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]},
            {"net": "OTHER", "start": "R3.1", "end": "R4.1", "layers": ["F.Cu"]},
        ],
        grid_mm=1.0,
        output_dir=tmp_path / "out",
    )
    assert prop["status"] == "proposed", prop
    assert [r["net"] for r in prop["routed"]] == ["SIG", "OTHER"]
    assert prop["no_path"] == []
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    from shapely.geometry import LineString

    segs = _raw_segments(Path(done["output_pcb"]))
    sig_lines = [LineString([s["start"], s["end"]]) for s in segs if s["net_id"] == 1]
    other_lines = [LineString([s["start"], s["end"]]) for s in segs if s["net_id"] == 2]
    assert sig_lines and other_lines
    for sl in sig_lines:
        for ol in other_lines:
            assert not sl.intersects(ol), f"net SIG crossed OTHER: {sl} vs {ol}"


def _kicad10(pcb: Path) -> Path:
    """``pcb`` as KiCad 10 saves it: no top-level net table, nets by name."""
    done = subprocess.run([find_kicad_cli(), "pcb", "upgrade", "--force", str(pcb)], capture_output=True, timeout=120)
    assert done.returncode == 0, done.stderr
    root = write_layer.load(pcb)
    assert not [c for c in root.children if not c.is_atom and c.name == "net"]
    return pcb


def test_kicad10_board_is_routed(tmp_path: Path) -> None:
    pcb = _kicad10(make_board(tmp_path))
    prop = gr.propose_guided_route(
        pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}], grid_mm=0.5, output_dir=tmp_path / "out"
    )
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    root = write_layer.load(Path(done["output_pcb"]))
    nets = {str(n.find("net").values[0]) for n in root.children if not n.is_atom and n.name == "segment"}
    assert nets == {"SIG"}


# --- audit 757 -----------------------------------------------------------------------------


def _area(n: int, rects: list[tuple[float, float, float, float]], *, tracks: str = "allowed", vias: str = "allowed", layers: str = '"F.Cu" "B.Cu"') -> str:
    """A rule area with one ``(polygon ...)`` per rectangle of ``rects``."""
    polys = "".join(f"(polygon (pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d})))" for a, b, c, d in rects)
    return (
        f'(zone (net 0) (net_name "") (layers {layers}) (uuid "99999999-0000-4000-8000-{n:012d}")'
        f" (keepout (tracks {tracks}) (vias {vias}) (pads allowed) (copperpour allowed) (footprints allowed)) {polys})"
    )


def _via_window_board(tmp_path: Path, half: float, *, dru_text: str | None = None) -> Path:
    """A route that needs one via, and vias allowed only in a square of side 2 * ``half`` round a through-hole pad of its own net."""
    nodes = (
        _area(1, [(9, 0.5, 11, 19.5)], tracks="not_allowed", layers='"F.Cu"'),
        _area(2, [(0.5, 0.5, 19.5, 10 - half), (0.5, 10 + half, 19.5, 19.5)], vias="not_allowed"),
        _area(3, [(0.5, 10 - half, 6 - half, 10 + half), (6 + half, 10 - half, 19.5, 10 + half)], vias="not_allowed"),
    )
    pads = (
        ("R1", "1", 3.0, 10.0, "smd", 1, "SIG"),
        ("R2", "1", 16.0, 10.0, "thru_hole", 1, "SIG"),
        ("R5", "1", 6.0, 10.0, "thru_hole", 1, "SIG"),
    )
    return _kicad10(make_board(tmp_path, pads=pads, extra_nodes=nodes, dru_text=dru_text))


_VIA_ROUTE = [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu", "B.Cu"]}]


def test_no_via_is_drilled_into_an_own_net_hole(tmp_path: Path) -> None:
    pcb = _via_window_board(tmp_path, 0.5)  # every via centre in the window is within drill spacing of R5's hole
    prop = gr.propose_guided_route(pcb, _VIA_ROUTE, grid_mm=0.2, output_dir=tmp_path / "out")
    assert prop["status"] == "no_path", prop


def test_via_keeps_drill_spacing_to_an_own_net_hole(tmp_path: Path) -> None:
    pcb = _via_window_board(tmp_path, 1.6)
    prop = gr.propose_guided_route(pcb, _VIA_ROUTE, grid_mm=0.2, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    vias = _raw_vias_k10(Path(done["output_pcb"]))
    assert vias
    for x, y in vias:  # hole radius 0.25 + via drill radius 0.15 + KiCad's default min_hole_to_hole 0.25
        assert math.hypot(x - 6.0, y - 10.0) >= 0.65 - 1e-6


def test_every_outline_of_a_rule_area_is_an_obstacle(tmp_path: Path) -> None:
    pro = _default_pro()
    pro["board"]["design_settings"]["rule_severities"] = {"items_not_allowed": "ignore"}  # DRC says nothing here
    node = _area(1, [(1, 1, 2, 2), (9, 7, 11, 13)], tracks="not_allowed", layers='"F.Cu"')
    pcb = _kicad10(make_board(tmp_path, extra_nodes=(node,), pro=pro))
    prop = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    wall = Polygon([(9, 7), (11, 7), (11, 13), (9, 13)])
    root = write_layer.load(Path(done["output_pcb"]))
    for n in root.children:
        if not n.is_atom and n.name == "segment":
            ends = [tuple(float(str(v)) for v in n.find(tag).values) for tag in ("start", "end")]
            assert not LineString(ends).intersects(wall), ends


def test_a_new_warning_refuses_the_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The proof does not rest on the planner: copper that KiCad only warns about is refused."""
    pro = _default_pro()
    pro["board"]["design_settings"]["rule_severities"] = {"items_not_allowed": "warning"}
    node = _area(1, [(9, 7, 11, 13)], tracks="not_allowed", layers='"F.Cu"')
    pcb = make_board(tmp_path, extra_nodes=(node,), pro=pro)
    monkeypatch.setattr(gr, "_read_keepouts", lambda root, layers: [])
    prop = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "refused", prop
    assert "items_not_allowed" in prop["reason"]


def test_a_repeated_pad_number_elsewhere_does_not_refuse_the_board(tmp_path: Path) -> None:
    pcb = make_board(
        tmp_path,
        pads=(
            ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
            ("R2", "1", 16.0, 10.0, "smd", 1, "SIG"),
            ("H1", "1", 2.0, 2.0, "thru_hole", 2, "OTHER"),
            ("H1", "1", 18.0, 18.0, "thru_hole", 2, "OTHER"),
        ),
    )
    prop = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop


def test_two_routes_sharing_copper_write_it_once(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    route = {"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}
    prop = gr.propose_guided_route(pcb, [route, route], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    assert prop["segment_count"] == 1
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    again = gr.propose_guided_route(Path(done["output_pcb"]), [route], grid_mm=0.5, output_dir=tmp_path / "out2")
    assert again["status"] == "refused", again
    assert "already" in again["reason"]


# --- every guard of the planner, the self-check and the proof goes red on its own ------------

_F_ROUTE = {"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}


def _plan(pcb: Path, **route: Any) -> dict[str, Any]:
    return gr._validate_and_plan(pcb, [{**_F_ROUTE, **route}], 0.5, None, None, 0.5, 5.0, 100_000)


_BAD_ROUTES = (
    ({"net": "NOPE"}, {}, "does not exist"),
    ({"start": "R3.1"}, {}, "belongs to net"),
    ({"end": "R1.1"}, {}, "identical"),
    ({"layers": ["In9.Cu"]}, {}, "unknown copper layer"),
    ({"layers": ["F.Cu", "B.Cu"]}, {"via_drill": 0.15}, "below board min_via_drill"),
)


@pytest.mark.parametrize(("route", "pro", "words"), _BAD_ROUTES)
def test_each_route_refusal(tmp_path: Path, route: dict, pro: dict, words: str) -> None:
    pcb = make_board(tmp_path, pro=_default_pro(**pro))
    with pytest.raises(checkpoint.Failed, match=words):
        _plan(pcb, **route)


_BAD_BOARDS = (
    # a zone with no stored fill: its copper is unknown
    ('(zone (net 2) (net_name "OTHER") (layer "F.Cu") (uuid "99999999-0000-4000-8000-000000000050")'
     " (connect_pads (clearance 0.2)) (min_thickness 0.25) (polygon (pts (xy 1 1) (xy 3 1) (xy 3 3))))", "no stored fill"),
    # rule areas that cannot be read
    (_area(7, [(1, 1, 3, 3)], tracks="not_allowed", layers='"F.SilkS"'), "no copper layers"),
    (_area(8, [(1, 1, 1, 1)], tracks="not_allowed", layers='"F.Cu"'), "encloses no area"),
)


@pytest.mark.parametrize(("node", "words"), _BAD_BOARDS)
def test_each_board_refusal(tmp_path: Path, node: str, words: str) -> None:
    pcb = make_board(tmp_path, extra_nodes=(node,))
    with pytest.raises(checkpoint.Failed, match=words):
        _plan(pcb)


def test_unapplied_project_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(checkpoint.Failed, match="issue 480"):
        _plan(make_board(tmp_path, write_pro=False))


def test_pad_reader_refuses_unmeasured_copper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_layer.load(make_board(tmp_path))

    def boom(*_args: Any) -> Any:
        raise raw_geometry.UnmeasuredCopper("synthetic")

    monkeypatch.setattr(changed_copper, "_pad_shape", boom)
    with pytest.raises(checkpoint.Failed, match="cannot be measured"):
        gr._read_pads(root, ["F.Cu", "B.Cu"])


_SEG = {"start": [4.0, 10.0], "end": [16.0, 10.0], "width_mm": 0.25, "layer": "F.Cu", "net": "SIG"}
_OLD_SEG = {"start": [2.0, 2.0], "end": [3.0, 2.0], "width_mm": 0.25, "layer": "F.Cu", "net": "OTHER"}
_VIA = {"x": 8.0, "y": 8.0, "size_mm": 0.6, "drill_mm": 0.3, "layers": ["F.Cu", "B.Cu"], "net": "SIG"}
_OLD_VIA = {**_VIA, "x": 12.0, "net": "OTHER"}


def test_self_check_names_each_difference(tmp_path: Path) -> None:
    src = make_board(tmp_path)
    full = gr._write_plan(src, [_OLD_SEG], [_OLD_VIA], tmp_path / "full")["pcb"]
    out = gr._write_plan(src, [_SEG], [_VIA], tmp_path / "w")["pcb"]

    def items(segments: list, vias: list, source: Path) -> set[str]:
        return {m["item"] for m in gr._verify_written(out, segments, vias, src_pcb=source)}

    assert items([_SEG], [_VIA], src) == set()
    assert items([_SEG], [_VIA], full) == {"existing_segment", "existing_via"}
    assert items([], [_VIA], src) == {"segment_count"}
    assert items([_SEG], [], src) == {"via_count"}
    assert items([{**_SEG, "net": "OTHER"}], [_VIA], src) == {"segment"}
    assert items([_SEG], [{**_VIA, "x": 9.0}], src) == {"via"}
    other = make_board(tmp_path / "other", outline=_OUTLINE.replace("20 20", "21 20"))
    assert items([_SEG], [_VIA], other) == {"non_copper"}


def test_written_copper_without_uuid_is_not_verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof.toolsets import routing

    real = routing._apply_specs_to_board

    def strip(board: Any, traces: list, vias: list) -> dict:
        applied = real(board, traces, vias)
        for node in board._sexp.children:
            if not node.is_atom and node.name == "segment":
                node.children = [c for c in node.children if c.name != "uuid"]
        return applied

    monkeypatch.setattr(routing, "_apply_specs_to_board", strip)
    with pytest.raises(checkpoint.NotVerified, match="no uuid"):
        gr._write_plan(make_board(tmp_path), [_SEG], [], tmp_path / "w")


_CLEAN_COPPER = {"status": "complete", "summary": {"violations": 0, "rule_dependent": 0}}
_PROOF_FAULTS = (
    ({"status": "incomplete", "summary": {"violations": 0, "rule_dependent": 0}}, [], True, ["u"], "check_changed_copper"),
    ({"status": "complete", "summary": {"violations": 1, "rule_dependent": 0}}, [], True, ["u"], "check_changed_copper"),
    ({"status": "complete", "summary": {"violations": 0, "rule_dependent": 1}}, [], True, ["u"], "check_changed_copper"),
    (_CLEAN_COPPER, [{"net": "SIG", "before": 0, "after": 1, "text": "open"}], True, ["u"], "unconnected on SIG"),
    (_CLEAN_COPPER, [], False, ["u"], "connectivity:SIG"),
    (_CLEAN_COPPER, [], True, [], "added_uuids"),
)


@pytest.mark.parametrize(("copper", "opened", "joined", "uuids", "item"), _PROOF_FAULTS)
def test_each_proof_fault_is_a_problem(
    monkeypatch: pytest.MonkeyPatch, copper: dict, opened: list, joined: bool, uuids: list, item: str
) -> None:
    measured = {"stored": {"run": {"violations": []}, "unconnected": {}}}
    monkeypatch.setattr(changed_copper, "check_changed_copper", lambda *_a, **_k: copper)
    monkeypatch.setattr(gr, "_measure", lambda *_a: measured)
    monkeypatch.setattr(net_groups, "opened", lambda *_a: opened)
    monkeypatch.setattr(drc_compare, "new_findings", lambda *_a: [])
    monkeypatch.setattr(gr, "_pads_connected_on_board", lambda *_a: joined)
    info = [{"net": "SIG", "start": "R1.1", "end": "R2.1", "segments": 1, "vias": 0}]
    problems, _shown = gr._proof_problems(Path("b.kicad_pcb"), uuids, measured, None, info)
    assert [p["item"] for p in problems] == [item]


def test_confirm_refuses_on_a_proof_problem_and_spends_its_token_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(pcb, [_F_ROUTE], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    real = gr._proof_problems
    monkeypatch.setattr(gr, "_proof_problems", lambda *_a: ([checkpoint.mismatch("b", "x", 1, 2)], {}))
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["code"] == "write_not_verified", done
    assert not (tmp_path / "out" / "board.kicad_pcb").exists()
    monkeypatch.setattr(gr, "_proof_problems", real)
    assert gr.confirm_guided_route(pcb, prop["revision_token"])["status"] == "applied"
    assert prop["revision_token"] not in gr._PENDING._entries


def test_output_dir_inside_the_project_is_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)
    prop = gr.propose_guided_route(pcb, [_F_ROUTE], grid_mm=0.5, output_dir=pcb.parent / "rev")
    assert prop["status"] == "error", prop
    assert "inside the source project" in prop["reason"]


def test_a_custom_hole_to_hole_rule_holds_for_the_planner(tmp_path: Path) -> None:
    rule = '(version 1)\n(rule wide (constraint hole_to_hole (min 3mm)))\n'
    prop = gr.propose_guided_route(_via_window_board(tmp_path, 1.6, dru_text=rule), _VIA_ROUTE, grid_mm=0.2, output_dir=tmp_path / "out")
    assert prop["status"] == "no_path", prop


def test_a_via_of_an_earlier_route_keeps_its_drill_spacing(tmp_path: Path) -> None:
    root = write_layer.load(make_board(tmp_path))
    incomplete: list[str] = []
    clearances = changed_copper.PairClearances(tmp_path / "src" / "board.kicad_pcb", incomplete)

    def ok(extra: list[dict]) -> bool:
        obstacles = gr._LayerObstacles(
            "SIG", ["F.Cu", "B.Cu"], 0.25, 0.6, 0.3, gr._read_board_edge(root), {}, [], clearances, [], extra,
            via_drill_mm=0.3, hole_to_hole_mm=0.25,
        )
        return obstacles.via_ok((8.4, 8.0), "F.Cu", "B.Cu")

    assert ok([])
    assert not ok([_VIA])  # 0.4 mm from the centre of a via of the same net: the drills are 0.1 mm apart


# --- manager's decision on 757: nothing is proven by a check the project mutes ---------------


def _muted_pro(*keys: str) -> dict[str, Any]:
    pro = _default_pro()
    pro["board"]["design_settings"]["rule_severities"] = dict.fromkeys(keys, "ignore")
    return pro


@pytest.mark.parametrize("key", ["items_not_allowed", "clearance"])
def test_a_check_set_to_ignore_is_judged_anyway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    pcb = make_board(tmp_path, pro=_muted_pro(key), extra_nodes=(
        _area(1, [(9, 7, 11, 13)], tracks="not_allowed", layers='"F.Cu"'),
    ) if key == "items_not_allowed" else (
        '(segment (start 9 10.3) (end 11 10.3) (width 0.25) (layer "F.Cu") (net 2) (uuid "77777777-0000-4000-8000-000000000009"))',
    ))
    project = pcb.with_suffix(".kicad_pro").read_bytes()
    monkeypatch.setattr(gr, "_read_keepouts", lambda *_a: [])  # a planner that misses the obstacle
    monkeypatch.setattr(gr, "_LayerObstacles", _Blind)
    monkeypatch.setattr(changed_copper, "check_changed_copper", lambda *_a, **_k: _CLEAN_COPPER)
    prop = gr.propose_guided_route(pcb, [_F_ROUTE], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "refused", prop
    assert key in prop["reason"]
    assert pcb.with_suffix(".kicad_pro").read_bytes() == project


class _Blind(gr._LayerObstacles):
    """A planner that sees no obstacle at all."""

    def track_point_ok(self, p: tuple[float, float], layer: str) -> bool:
        return True

    def track_seg_ok(self, a: tuple[float, float], b: tuple[float, float], layer: str) -> bool:
        return True


def test_a_check_that_stays_ignored_is_refused_by_name(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)

    def stubborn(path: Path, **_kwargs: Any) -> dict:
        return {"violations": [], "unconnected_items": [], "ignored_checks": [{"key": "clearance"}]}

    with pytest.raises(checkpoint.Failed, match="clearance"):
        gr._measure(pcb, stubborn)


def test_a_custom_rule_that_ignores_is_refused_by_name(tmp_path: Path) -> None:
    rule = '(version 1)\n(rule quiet (severity ignore) (constraint clearance (min 0.2mm)))\n'
    with pytest.raises(checkpoint.Failed, match="quiet"):
        _plan(make_board(tmp_path, dru_text=rule))


@pytest.mark.parametrize("case", [
    test_keepout_wall_uses_via_to_b_cu_when_allowed, test_foreign_filled_zone_is_obstacle, test_edge_cutout_avoided,
    test_kicad_dru_clearance_steers_route, test_multi_net_sequential_collision_avoidance,
    test_unreachable_net_returns_no_path_with_blocking_window,
], ids=lambda f: f.__name__)
def test_the_same_on_a_kicad10_board(case: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = make_board
    monkeypatch.setitem(globals(), "make_board", lambda *a, **k: _kicad10(real(*a, **k)))
    case(tmp_path)


# --- the fill: stored and refilled ----------------------------------------------------------


def _pour(x0: float, y0: float, x1: float, y1: float, stored: tuple[float, float, float, float]) -> str:
    """An OTHER pour over the outline, with a stored fill over ``stored`` only."""

    def pts(a: float, b: float, c: float, d: float) -> str:
        return f"(pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d}))"

    return (
        '(zone (net 2) (net_name "OTHER") (layer "F.Cu") (uuid "88888888-0000-4000-8000-000000000002") (hatch edge 0.5)'
        " (connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5))"
        f' (polygon {pts(x0, y0, x1, y1)}) (filled_polygon (layer "F.Cu") {pts(*stored)}))'
    )


def test_a_route_that_splits_a_pour_on_a_stale_fill_is_refused(tmp_path: Path) -> None:
    pads = (
        ("R1", "1", 0.9, 10.0, "smd", 1, "SIG"),
        ("R2", "1", 19.1, 10.0, "smd", 1, "SIG"),
        ("R3", "1", 10.0, 4.0, "smd", 2, "OTHER"),
        ("R4", "1", 10.0, 16.0, "smd", 2, "OTHER"),
    )
    pcb = _kicad10(make_board(tmp_path, pads=pads, extra_nodes=(_pour(0, 0, 20, 20, (9, 3, 11, 5)),)))
    prop = gr.propose_guided_route(pcb, [_F_ROUTE], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "refused", prop
    assert any(m["item"].endswith("OTHER") for m in prop["mismatches"]), prop


def test_an_error_on_the_stored_fill_alone_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The delivered file keeps its stored fill, and a plot reads it: a refill that would retreat does not prove it."""
    pcb = make_board(tmp_path, extra_nodes=(_pour(8, 7, 12, 13, (8, 7, 12, 13)),))
    monkeypatch.setattr(gr, "_LayerObstacles", _Blind)
    monkeypatch.setattr(changed_copper, "check_changed_copper", lambda *_a, **_k: _CLEAN_COPPER)
    prop = gr.propose_guided_route(pcb, [_F_ROUTE], grid_mm=0.5, output_dir=tmp_path / "out")
    assert prop["status"] == "refused", prop
    assert "DRC clearance" in [m["item"] for m in prop["mismatches"]], prop  # the refill retreats and shows none


@pytest.mark.parametrize("waypoints", [[], [[10, 10]]], ids=["one_leg", "two_legs"])
def test_two_vias_of_one_path_keep_their_drill_spacing(tmp_path: Path, waypoints: list) -> None:
    wall = _area(1, [(9.95, 0.5, 10.05, 19.5)], tracks="not_allowed", layers='"F.Cu"')
    window = _area(2, [(0.5, 0.5, 9.0, 19.5), (11.0, 0.5, 19.5, 19.5)], tracks="not_allowed", layers='"B.Cu"')
    pro = _default_pro()
    pro["board"]["design_settings"]["rules"]["min_hole_to_hole"] = 3.0  # further apart than the B.Cu window is wide
    pcb = make_board(tmp_path, pro=pro, extra_nodes=(wall, window))
    with_window = [{**_F_ROUTE, "layers": ["F.Cu", "B.Cu"], "waypoints": waypoints}]
    prop = gr.propose_guided_route(pcb, with_window, grid_mm=0.25, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    done = gr.confirm_guided_route(pcb, prop["revision_token"])
    assert done["status"] == "applied", done
    one, two = (v["at"] for v in _raw_vias(Path(done["output_pcb"])))
    assert math.dist(one, two) >= 3.3 - 1e-6  # both drill radii and min_hole_to_hole


def test_a_net_on_a_second_pad_of_a_repeated_number_is_known(tmp_path: Path) -> None:
    pads = (
        ("R1", "1", 4.0, 10.0, "smd", 1, "SIG"),
        ("H1", "1", 2.0, 2.0, "thru_hole", 2, "OTHER"),
        ("H1", "1", 18.0, 18.0, "thru_hole", 3, "THIRD"),
    )
    pcb = _kicad10(make_board(tmp_path, pads=pads))
    with pytest.raises(checkpoint.Failed, match="duplicate pad identifier H1.1"):
        _plan(pcb, net="THIRD", start="H1.1", end="R1.1")


def test_a_net_that_only_a_track_carries_is_known(tmp_path: Path) -> None:
    track = '(segment (start 2 2) (end 3 2) (width 0.25) (layer "F.Cu") (net 3) (uuid "77777777-0000-4000-8000-000000000010"))'
    pcb = _kicad10(make_board(tmp_path, extra_nodes=('(net 3 "THIRD")', track)))
    with pytest.raises(checkpoint.Failed, match="belongs to net 'SIG', not 'THIRD'"):
        _plan(pcb, net="THIRD")


# --- warning lists at KiCad's limit ----------------------------------------------------------


def _many(kind: str) -> Any:
    def drc(_path: Path, **_kwargs: Any) -> dict:
        entry = {"type": kind, "severity": "warning", "description": kind, "items": []}
        return {"violations": [entry] * 600, "unconnected_items": [], "ignored_checks": []}

    return drc


@pytest.mark.parametrize("kind", ["silk_overlap", "silk_edge_clearance", "text_height", "nonmirrored_text_on_back_layer"])
def test_a_full_list_that_copper_cannot_change_does_not_refuse_the_board(tmp_path: Path, kind: str) -> None:
    assert gr._measure(make_board(tmp_path), _many(kind))["stored"]["run"]["violations"] == []


@pytest.mark.parametrize(("kind", "silk_mm", "dru"), [
    ("silk_over_copper", 0.0, None),
    ("silk_overlap", 0.2, None),  # KiCad then tests silk against tracks and vias too (measured, kicad-cli 10.0.9)
    ("silk_overlap", 0.0, "(version 1)\n(rule s (constraint silk_clearance (min 1mm)))\n"),
])
def test_a_full_list_that_copper_can_change_refuses(tmp_path: Path, kind: str, silk_mm: float, dru: str | None) -> None:
    pro = _default_pro()
    pro["board"]["design_settings"]["rules"]["min_silk_clearance"] = silk_mm
    with pytest.raises(checkpoint.Failed, match=kind):
        gr._measure(make_board(tmp_path, pro=pro, dru_text=dru), _many(kind))


def test_pads_joined_only_by_a_stale_fill_are_not_joined(tmp_path: Path) -> None:
    pads = (("R3", "1", 10.0, 4.0, "thru_hole", 2, "OTHER"), ("R4", "1", 10.0, 16.0, "thru_hole", 2, "OTHER"))
    # A track of another net runs between the pads; the stored fill predates it and still reaches from one to the other.
    wall = '(segment (start 1 10) (end 19 10) (width 0.25) (layer "F.Cu") (net 1) (uuid "77777777-0000-4000-8000-000000000011"))'
    nodes = ('(net 1 "SIG")', wall, _pour(0, 0, 20, 20, (9, 3, 11, 17)))
    pcb = make_board(tmp_path, pads=pads, extra_nodes=nodes)
    assert not gr._pads_connected_on_board(pcb, "OTHER", "R3.1", "R4.1")
