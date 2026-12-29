"""propose_passive_placement / confirm_passive_placement (GitHub issue 551)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, placement_drc_gate
from boardproof import passive_distance as pd
from boardproof import passive_placement as pp
from boardproof import raw_geometry, write_layer

FIXTURES = Path(__file__).resolve().parent / "fixtures"
_uid = iter(range(1, 100000))


def uid() -> str:
    return f"11111111-0000-4000-8000-{next(_uid):012d}"


def pad(number: str, x: float, y: float, net: str | None, *, kind: str = "smd", size: tuple[float, float] = (0.6, 0.6)) -> str:
    netted = f'(net "{net}")' if net is not None else ""
    layers = '"F.Cu"' if kind == "smd" else '"*.Cu"'
    drill = "(drill 0.3)" if kind != "smd" else ""
    return (
        f'(pad "{number}" {kind} rect (at {x} {y}) (size {size[0]} {size[1]}) {drill} '
        f'(layers {layers}) {netted} (uuid "{uid()}"))'
    )


def fp(
    ref: str,
    x: float,
    y: float,
    *pads: str,
    angle: float = 0,
    layer: str = "F.Cu",
    locked: bool = False,
) -> str:
    lock = "(locked yes)" if locked else ""
    return (
        f'(footprint "T:{ref or "none"}" {lock} (layer "{layer}") (uuid "{uid()}") (at {x} {y} {angle}) '
        f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") (uuid "{uid()}")) {" ".join(pads)})'
    )


def two(ref: str, x: float, y: float, a: str | None, b: str | None, **kw) -> str:
    return fp(ref, x, y, pad("1", 0, 0, a), pad("2", 1, 0, b), **kw)


def rect_outline(x0: float, y0: float, x1: float, y1: float) -> str:
    pts = [(x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)]
    return "\n".join(
        f'(gr_line (start {a} {b}) (end {c} {d}) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "{uid()}"))'
        for a, b, c, d in pts
    )


def make_board(tmp_path: Path, *nodes: str, outline: tuple[float, float, float, float] = (90, 90, 160, 140), name: str = "board") -> Path:
    dest = tmp_path / name
    dest.mkdir(parents=True, exist_ok=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for child in [
        c
        for c in root.children
        if c.name == "footprint"
        or (
            c.name.startswith("gr_")
            and any(g.name == "layer" and g.values and str(g.values[0]) == "Edge.Cuts" for g in c.children if not g.is_atom)
        )
    ]:
        root.remove(child)
    for line in rect_outline(*outline).splitlines():
        root.append(parse_string(line))
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def raw_pose(pcb: Path, ref: str) -> tuple[float, float, float]:
    root = write_layer.load(pcb)
    for node in root.children:
        if not node.is_atom and node.name == "footprint" and raw_geometry.reference_of(node) == ref:
            return raw_geometry.at_of(node, f"footprint {ref}")
    raise AssertionError(f"footprint {ref} not found")


U1 = fp("U1", 100, 100, pad("1", 0, 0, "FB"), pad("2", 0, 4, "SDA"), pad("3", 0, 8, "+3V3"), pad("4", 0, 12, "GND"))


def test_propose_and_confirm_moves_far_passive_and_keeps_source_untouched(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    before_bytes = pcb.read_bytes()
    out_dir = tmp_path / "rev_out"

    prop = pp.propose_passive_placement(pcb, output_dir=out_dir)
    assert prop["status"] == "proposed", prop
    assert prop["revision_token"]
    assert "R1" in prop["moved"]
    assert prop["moved"]["R1"]["distance_before_mm"] == 30.0
    assert prop["moved"]["R1"]["distance_after_mm"] < 5.0
    assert pcb.read_bytes() == before_bytes
    assert not out_dir.exists()

    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["status"] == "placed", conf
    assert conf["applied"] == ["R1"]
    assert pcb.read_bytes() == before_bytes
    out_pcb = Path(conf["output_pcb"])
    assert out_pcb.is_file()

    # Cross-check raw (at x y angle) on the written revision
    x, y, ang = raw_pose(out_pcb, "R1")
    assert [round(x, 6), round(y, 6)] == prop["moved"]["R1"]["to"]
    assert ang == 0.0
    assert raw_pose(out_pcb, "U1") == (100.0, 100.0, 0.0)

    # Confirm via check_passive_distance that R1 is now within threshold
    after = pd.check_passive_distance(out_pcb)
    r1_row = next(r for r in after["passives"] if r["reference"] == "R1")
    assert r1_row["distance_mm"] < 5.0
    assert r1_row["over_threshold"] is False


def test_token_is_single_use(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev1")
    assert prop["status"] == "proposed"
    assert pp.confirm_passive_placement(pcb, prop["revision_token"])["status"] == "placed"
    second = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert second["status"] == "error"
    assert "no pending proposal" in second["reason"]


def test_caller_selects_which_passive_to_move(tmp_path: Path) -> None:
    pcb = make_board(
        tmp_path,
        U1,
        two("R1", 130, 100, "FB", "GND"),
        two("R2", 135, 104, "SDA", "GND"),
    )
    prop = pp.propose_passive_placement(pcb, passives=["R1"], output_dir=tmp_path / "rev_sel")
    assert prop["status"] == "proposed"
    assert set(prop["moved"]) == {"R1"}

    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["status"] == "placed"
    out_pcb = Path(conf["output_pcb"])
    assert raw_pose(out_pcb, "R2") == (135.0, 104.0, 0.0)
    assert raw_pose(out_pcb, "R1") != (130.0, 100.0, 0.0)


def test_ends_disagree_skipped_by_default_and_selectable_by_caller(tmp_path: Path) -> None:
    # R_PULL signal pad is 2 mm from U1.2 (SDA), while +3V3 pad is >10 mm from U1.3 (+3V3)
    # Use a part whose +3V3 pin is far away so R_PULL is within threshold on SDA but disagrees on +3V3.
    u_far = fp("U2", 130, 120, pad("1", 0, 0, "+3V3"))
    r_pull = fp("R1", 102, 104, pad("1", 0, 0, "SDA"), pad("2", 1, 0, "+3V3"))
    u_local = fp("U1", 100, 100, pad("1", 0, 0, "FB"), pad("2", 0, 4, "SDA"), pad("3", 0, 12, "GND"))
    pcb = make_board(tmp_path, u_local, u_far, r_pull)

    check = pd.check_passive_distance(pcb)
    assert "R1" in check["ends_disagree"]["references"]

    # Default omits ends_disagree rows (caller chooses)
    default_prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_default")
    assert default_prop["status"] == "nothing_to_do"
    assert default_prop["ends_disagree_skipped"] == ["R1"]

    # Explicit selection moves R1 toward the farther pin (U2.1)
    explicit = pp.propose_passive_placement(pcb, passives=["R1"], output_dir=tmp_path / "rev_explicit")
    assert explicit["status"] == "proposed", explicit
    assert explicit["moved"]["R1"]["trigger"] == "ends_disagree"
    assert explicit["moved"]["R1"]["pin"] == "U2.1"
    assert explicit["moved"]["R1"]["distance_after_mm"] < explicit["moved"]["R1"]["distance_before_mm"]

    # include_ends_disagree=True also selects it
    included = pp.propose_passive_placement(pcb, include_ends_disagree=True, output_dir=tmp_path / "rev_inc")
    assert included["status"] == "proposed", included
    assert "R1" in included["moved"]


def test_rotated_footprint_keeps_angle_and_moves_serving_pad_close(tmp_path: Path) -> None:
    r1 = fp("R1", 130, 120, pad("1", 4, 0, "FB"), pad("2", 0, 0, "GND"), angle=90)
    pcb = make_board(tmp_path, U1, r1)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_rot")
    assert prop["status"] == "proposed", prop
    assert prop["moved"]["R1"]["angle"] == 90.0
    assert prop["moved"]["R1"]["distance_after_mm"] < 5.0

    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["status"] == "placed", conf
    _x, _y, ang = raw_pose(Path(conf["output_pcb"]), "R1")
    assert ang == 90.0


def test_two_moved_passives_do_not_overlap(tmp_path: Path) -> None:
    pcb = make_board(
        tmp_path,
        U1,
        two("R1", 130, 100, "FB", "GND"),
        two("R2", 132, 100, "FB", "GND"),
    )
    prop = pp.propose_passive_placement(pcb, clearance_mm=0.5, output_dir=tmp_path / "rev_two")
    assert prop["status"] == "proposed", prop
    assert set(prop["moved"]) == {"R1", "R2"}
    r1_xy = prop["moved"]["R1"]["to"]
    r2_xy = prop["moved"]["R2"]["to"]
    assert abs(r1_xy[0] - r2_xy[0]) > 0.5 or abs(r1_xy[1] - r2_xy[1]) > 0.5


def test_locked_target_is_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND", locked=True))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_lock")
    assert prop["status"] == "error"
    assert prop["code"] == "locked_footprint"


def test_unknown_pattern_is_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, passives=["R99"], output_dir=tmp_path / "rev_unk")
    assert prop["status"] == "error"
    assert prop["code"] == "parse_gap"


def test_shared_reference_is_refused(tmp_path: Path) -> None:
    pcb = make_board(
        tmp_path,
        U1,
        two("R1", 130, 100, "FB", "GND"),
        two("R1", 135, 100, "FB", "GND"),
    )
    prop = pp.propose_passive_placement(pcb, passives=["R1"], output_dir=tmp_path / "rev_dup")
    assert prop["status"] == "error"
    assert prop["code"] == "ambiguous_reference"


def test_drift_refuses_confirm_and_spends_token(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_drift")
    assert prop["status"] == "proposed"

    # Mutate board via write layer to simulate drift
    root = write_layer.load(pcb)
    root.append(parse_string(two("R9", 140, 120, None, None)))
    write_layer.save(root, pcb)

    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["status"] == "error"
    assert conf["code"] == "drift_detected"

    # Token is spent
    again = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert again["status"] == "error"
    assert "no pending proposal" in again["reason"]


def test_kicad_lock_file_refuses_confirm(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_klock")
    assert prop["status"] == "proposed"

    lock = pcb.parent / f"~{pcb.name}.lck"
    lock.write_text("locked")
    try:
        conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    finally:
        lock.unlink()
    assert conf["ok"] is False
    assert conf["code"] == "file_open_in_kicad"


def test_self_check_catches_corrupted_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    before_bytes = pcb.read_bytes()
    out_dir = tmp_path / "rev_bad"
    prop = pp.propose_passive_placement(pcb, output_dir=out_dir)
    assert prop["status"] == "proposed"

    real_write = pp._write

    def corrupt_write(src: Path, entry: dict, tmp: Path) -> Path:
        corrupted = {
            **entry,
            "positions": {r: (xy[0] + 1.0, xy[1]) for r, xy in entry["positions"].items()},
        }
        return real_write(src, corrupted, tmp)

    monkeypatch.setattr(pp, "_write", corrupt_write)
    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["ok"] is False
    assert conf["code"] == "write_not_verified"
    assert conf["mismatches"]["count"] >= 1
    assert pcb.read_bytes() == before_bytes
    assert not out_dir.exists()


def test_no_free_spot_returns_nothing_to_do(tmp_path: Path) -> None:
    # Tiny board filled around U1 with huge clearance so no free spot exists
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, clearance_mm=5.0, search_radius_mm=1.0, output_dir=tmp_path / "rev_none")
    assert prop["status"] == "nothing_to_do"
    assert prop["revision_token"] is None
    assert len(prop["no_free_spot"]) == 1


def test_invalid_arguments_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    assert pp.propose_passive_placement(pcb, max_distance_mm=-1)["status"] == "error"
    assert pp.propose_passive_placement(pcb, grid_step_mm=0)["status"] == "error"
    assert pp.propose_passive_placement(pcb, search_radius_mm=0)["status"] == "error"
    assert pp.propose_passive_placement(pcb, clearance_mm=-0.1)["status"] == "error"
    assert pp.propose_passive_placement(pcb, passives=[])["status"] == "error"
    assert pp.propose_passive_placement(pcb, output_dir=pcb.parent)["status"] == "error"
    assert pp.propose_passive_placement(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_already_within_threshold_skipped(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 102, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, passives=["R1"], output_dir=tmp_path / "rev_ok")
    assert prop["status"] == "nothing_to_do"
    assert prop["skipped"] == [{"reference": "R1", "reason": "already_within_threshold"}]


def test_unknown_parts_pattern_and_power_net_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    bad_parts = pp.propose_passive_placement(pcb, parts=["U99"], output_dir=tmp_path / "rev_bad_parts")
    assert bad_parts["status"] == "error"
    assert bad_parts["code"] == "parse_gap"
    assert "U99" in bad_parts["unknown_patterns"]

    bad_rail = pp.propose_passive_placement(pcb, power_nets=["+99V"], output_dir=tmp_path / "rev_bad_rail")
    assert bad_rail["status"] == "error"
    assert bad_rail["code"] == "parse_gap"
    assert "+99V" in bad_rail["unknown_power_nets"]


def test_shared_reference_refused_with_and_without_passives_filter(tmp_path: Path) -> None:
    pcb = make_board(
        tmp_path,
        U1,
        two("R1", 130, 100, "FB", "GND"),
        two("R1", 135, 100, "FB", "GND"),
        two("R2", 140, 104, "SDA", "GND"),
    )
    with_filter = pp.propose_passive_placement(pcb, passives=["R1"], output_dir=tmp_path / "rev_dup_f")
    assert with_filter["status"] == "error"
    assert with_filter["code"] == "ambiguous_reference"

    without_filter = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_dup_nf")
    assert without_filter["status"] == "error"
    assert without_filter["code"] == "ambiguous_reference"


def test_self_check_catches_non_pose_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seg = f'(segment (start 105 105) (end 115 105) (width 0.2) (layer "F.Cu") (net "FB") (uuid "{uid()}"))'
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), seg)
    before_bytes = pcb.read_bytes()
    out_dir = tmp_path / "rev_seg"
    prop = pp.propose_passive_placement(pcb, output_dir=out_dir)
    assert prop["status"] == "proposed"

    real_write = pp._write

    def delete_segment(src: Path, entry: dict, tmp: Path) -> Path:
        written = real_write(src, entry, tmp)
        root = write_layer.load(written)
        for child in [c for c in root.children if not c.is_atom and c.name == "segment"]:
            root.remove(child)
        write_layer.save(root, written)
        return written

    monkeypatch.setattr(pp, "_write", delete_segment)
    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["ok"] is False
    assert conf["code"] == "write_not_verified"
    assert pcb.read_bytes() == before_bytes
    assert not out_dir.exists()

    # Also catch flipping locked flag on a footprint
    def flip_locked(src: Path, entry: dict, tmp: Path) -> Path:
        written = real_write(src, entry, tmp)
        root = write_layer.load(written)
        for child in root.children:
            if not child.is_atom and child.name == "footprint" and raw_geometry.reference_of(child) == "U1":
                child.append(parse_string("(locked yes)"))
        write_layer.save(root, written)
        return written

    monkeypatch.setattr(pp, "_write", flip_locked)
    conf2 = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf2["ok"] is False
    assert conf2["code"] == "write_not_verified"
    assert pcb.read_bytes() == before_bytes
    assert not out_dir.exists()


def test_cutout_slot_avoidance(tmp_path: Path) -> None:
    slot = rect_outline(100.5, 99.0, 104.0, 102.0)
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), *slot.splitlines())
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_slot")
    assert prop["status"] == "proposed", prop
    rx, ry = prop["moved"]["R1"]["to"]
    assert not (100.5 <= rx <= 104.0 and 99.0 <= ry <= 102.0)


def test_through_hole_passive_moved(tmp_path: Path) -> None:
    r_th = fp("R1", 130, 100, pad("1", 0, 0, "FB", kind="thru_hole"), pad("2", 2.54, 0, "GND", kind="thru_hole"))
    pcb = make_board(tmp_path, U1, r_th)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_th")
    assert prop["status"] == "proposed", prop
    assert prop["moved"]["R1"]["distance_after_mm"] < 5.0
    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["status"] == "placed", conf


def test_copper_report_uses_reference_not_capacitor_keys(tmp_path: Path) -> None:
    # Put a segment touching R1's pad 1 at (130, 100) so moving R1 reports a lost connection
    seg = f'(segment (start 130 100) (end 135 100) (width 0.2) (layer "F.Cu") (net "FB") (uuid "{uid()}"))'
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), seg)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "rev_cop")
    assert prop["status"] == "proposed", prop
    assert prop["lost_connections"], "expected lost connection for R1 pad 1"
    for row in prop["lost_connections"]:
        assert "capacitor" not in row
        assert row["reference"] == "R1"


def test_grid_too_large_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, grid_step_mm=0.1, search_radius_mm=30.0, output_dir=tmp_path / "rev_big")
    assert prop["status"] == "error"
    assert prop["code"] == "invalid_argument"
    assert "grid" in prop["reason"].lower()


def test_mcp_tool_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import placement

    mcp = MCPServer("test")
    names = placement.build(mcp)
    assert "propose_passive_placement" in names
    assert "confirm_passive_placement" in names

    seen: dict = {}

    def fake_propose(pcb_path, passives=None, **kw):
        seen["propose"] = (pcb_path, passives, kw)
        return {"status": "nothing_to_do"}

    def fake_confirm(pcb_path, revision_token):
        seen["confirm"] = (pcb_path, revision_token)
        return {"status": "placed", "output_pcb": str(tmp_path / "out" / "b.kicad_pcb")}

    monkeypatch.setattr(pp, "propose_passive_placement", fake_propose)
    monkeypatch.setattr(pp, "confirm_passive_placement", fake_confirm)

    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    tools["propose_passive_placement"].fn(
        pcb_path=str(tmp_path / "a.kicad_pcb"),
        passives=["R1"],
        parts=["U1"],
        max_distance_mm=7.5,
        power_nets=["+3V3"],
        use_name_patterns=False,
        include_ends_disagree=True,
        grid_step_mm=0.25,
        search_radius_mm=6.0,
        clearance_mm=0.3,
        output_dir=str(tmp_path / "out"),
    )
    assert seen["propose"] == (
        str(tmp_path / "a.kicad_pcb"),
        ["R1"],
        {
            "parts": ["U1"],
            "max_distance_mm": 7.5,
            "power_nets": ["+3V3"],
            "use_name_patterns": False,
            "include_ends_disagree": True,
            "grid_step_mm": 0.25,
            "search_radius_mm": 6.0,
            "clearance_mm": 0.3,
            "output_dir": str(tmp_path / "out"),
        },
    )

    res = tools["confirm_passive_placement"].fn(
        pcb_path=str(tmp_path / "a.kicad_pcb"),
        revision_token="tok-123",
    )
    assert seen["confirm"] == (str(tmp_path / "a.kicad_pcb"), "tok-123")
    assert res["pcb_path"] == str(tmp_path / "out" / "b.kicad_pcb")
    assert res["source_pcb"] == str(tmp_path / "a.kicad_pcb")



# --- audit 761 -----------------------------------------------------------------------------------


def _segment(a: tuple[float, float], b: tuple[float, float], net: str) -> str:
    return (
        f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) (layer "F.Cu") '
        f'(net "{net}") (uuid "{uid()}"))'
    )


def test_summary_counts_lost_items_and_names_an_unrouted_boards_zones(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), _segment((130, 100), (135, 100), "FB"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert "1 lost connection(s)" in prop["summary"], prop["summary"]


def test_summary_says_incomplete_and_counts_zones_without_tracks() -> None:
    findings = {
        "moved": {"R1": {}}, "board_routed": False, "copper_hits": {}, "lost_connections": [],
        "zone_refill": [{"id": "z"}], "copper_check": {"status": "incomplete", "reasons": ["x"]},
    }
    text = pp._summary(findings)
    assert "1 zone(s) needing refill" in text and "incomplete" in text, text


def test_duplicate_pad_numbers_use_the_nearest_pin_as_the_check_does(tmp_path: Path) -> None:
    u = fp("U1", 100, 100, pad("1", 0, 0, "FB"), pad("1", 40, 0, "FB"), pad("2", 0, 4, "GND"))
    pcb = make_board(tmp_path, u, two("R1", 141, 100, "FB", "GND"))
    row = pd.check_passive_distance(pcb, max_distance_mm=0.5)["passives"][0]
    prop = pp.propose_passive_placement(pcb, max_distance_mm=0.5, grid_step_mm=0.1, output_dir=tmp_path / "out")
    if prop["status"] == "proposed":
        assert prop["moved"]["R1"]["distance_before_mm"] == row["distance_mm"], prop
        assert prop["moved"]["R1"]["distance_after_mm"] < row["distance_mm"]
    else:
        assert prop["no_free_spot"][0]["distance_mm"] == row["distance_mm"], prop


def test_duplicate_pad_numbers_on_the_passive_use_the_nearest_pad(tmp_path: Path) -> None:
    r = fp("R1", 130, 100, pad("1", 20, 0, "FB"), pad("1", 0, 0, "FB"), pad("2", 1, 0, "GND"))
    pcb = make_board(tmp_path, U1, r)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out", search_radius_mm=8.0)
    assert prop["moved"]["R1"]["distance_before_mm"] == 30.0, prop


@pytest.mark.parametrize("nested", [False, True])
def test_member_of_a_locked_group_is_refused(tmp_path: Path, nested: bool) -> None:
    r1 = two("R1", 130, 100, "FB", "GND")
    member = r1.split('(uuid "')[1].split('"')[0]
    inner = uid()
    groups = (
        [f'(group "in" (uuid "{inner}") (members "{member}"))', f'(group "out" (uuid "{uid()}") (locked yes) (members "{inner}"))']
        if nested
        else [f'(group "g" (uuid "{uid()}") (locked yes) (members "{member}"))']
    )
    pcb = make_board(tmp_path, U1, r1, *groups)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop.get("code") == "locked_footprint", prop


def test_target_with_its_own_zone_is_refused(tmp_path: Path) -> None:
    zone = (
        f'(zone (net "") (layers "F.Cu") (uuid "{uid()}") (hatch edge 0.5) (keepout (tracks not_allowed) (vias not_allowed) '
        "(pads allowed) (copperpour not_allowed) (footprints allowed)) (polygon (pts (xy 129 99) (xy 132 99) (xy 132 101) (xy 129 101))))"
    )
    pcb = make_board(tmp_path, U1, fp("R1", 130, 100, pad("1", 0, 0, "FB"), pad("2", 1, 0, "GND"), zone))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop.get("code") == "parse_gap" and "zone" in prop["reason"], prop


@pytest.mark.parametrize("near", [True, False])
def test_unmeasured_passives_are_named_on_every_answer(tmp_path: Path, near: bool) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 102 if near else 130, 100, "FB", "GND"), two("R2", 140, 120, "X", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop["status"] == ("nothing_to_do" if near else "proposed"), prop
    assert prop["not_measured"]["by_reason"] == {"no_part_pin_on_signal_net": ["R2"]}
    assert "not_measured" in prop["coverage_gaps"]


@pytest.mark.parametrize("what", ["angle", "child"])
def test_self_check_covers_a_moved_footprint_beyond_its_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    real_write = pp._write

    def corrupt(src: Path, entry: dict, tmp: Path) -> Path:
        written = real_write(src, entry, tmp)
        root = write_layer.load(written)
        node = next(c for c in root.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == "R1")
        if what == "angle":
            write_layer.set_number(node.find_child("at"), 2, 90.0)
        else:
            node.append(parse_string('(attr smd)'))
        write_layer.save(root, written)
        return written

    monkeypatch.setattr(pp, "_write", corrupt)
    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["code"] == "write_not_verified", conf
    assert not (tmp_path / "out").exists()


def test_a_stray_edge_line_beside_the_outline_is_refused(tmp_path: Path) -> None:
    stray = f'(gr_line (start 170 100) (end 175 100) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "{uid()}"))'
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), stray)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop.get("code") == "parse_gap" and "outline" in prop["reason"], prop


def test_selecting_a_passive_that_cannot_be_measured_is_refused(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), two("R2", 140, 120, "X", "GND"))
    prop = pp.propose_passive_placement(pcb, passives=["R1", "R2"], output_dir=tmp_path / "out")
    assert prop.get("code") == "parse_gap", prop
    assert prop["not_measured"] == [{"reference": "R2", "reason": "no_part_pin_on_signal_net"}]


def test_no_part_is_placed_over_the_board_edge(tmp_path: Path) -> None:
    u = fp("U1", 90.4, 100, pad("1", 0, 0, "FB"), pad("2", 0, 4, "GND"))
    pcb = make_board(tmp_path, u, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    x, y = prop["moved"]["R1"]["to"]
    # R1's pads reach from x-0.3 to x+1.3 and y-0.3 to y+0.3; the outline is (90, 90)-(160, 140), clearance 0.25
    assert x - 0.3 >= 90.25 - 1e-6 and x + 1.3 <= 159.75 and y - 0.3 >= 90.25 and y + 0.3 <= 139.75, prop


def _keepout(x0: float, y0: float, x1: float, y1: float) -> str:
    return (
        f'(zone (net "") (layers "F.Cu") (uuid "{uid()}") (hatch edge 0.5) (keepout (tracks allowed) (vias allowed) '
        "(pads not_allowed) (copperpour allowed) (footprints not_allowed)) "
        f"(polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))))"
    )


def _yard(ref: str, x: float, y: float) -> str:
    box = '(fp_rect (start -0.5 -0.5) (end 1.5 0.5) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))'
    return fp(ref, x, y, pad("1", 0, 0, "FB"), pad("2", 1, 0, "GND"), box)


def _rules(pcb: Path, *rules: str) -> None:
    pcb.with_suffix(".kicad_dru").write_text("\n".join(["(version 1)", *rules]) + "\n")


@pytest.mark.parametrize(
    "rule, finding",
    [
        (None, "items_not_allowed"),
        ('(rule "e" (constraint edge_clearance (min 0.5mm)))', "copper_edge_clearance"),
        ('(rule "c" (constraint courtyard_clearance (min 2mm)))', "courtyards_overlap"),
        ('(rule "w" (severity warning) (constraint courtyard_clearance (min 2mm)))', "courtyards_overlap"),
    ],
)
def test_a_spot_the_drc_refuses_is_not_placed(tmp_path: Path, rule: str | None, finding: str) -> None:
    if rule is None:
        pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), _keepout(94, 94, 110, 106))
    elif "edge" in rule:
        u = fp("U1", 90.6, 100, pad("1", 0, 0, "FB"), pad("2", 0, 4, "GND"))
        pcb = make_board(tmp_path, u, two("R1", 130, 100, "FB", "GND"))
    else:
        pcb = make_board(tmp_path, _yard("U1", 100, 100), _yard("R1", 130, 100))
    if rule:
        _rules(pcb, rule)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop["status"] == "nothing_to_do", prop
    assert prop["not_placed"][0]["reference"] == "R1"
    assert any(f.startswith(finding) for f in prop["not_placed"][0]["findings"]), prop


def test_only_the_refused_part_is_left_out(tmp_path: Path) -> None:
    u2 = fp("U2", 130, 130, pad("1", 0, 0, "SDA2"))
    pcb = make_board(
        tmp_path, U1, u2, two("R1", 130, 100, "FB", "GND"), two("R2", 100, 130, "SDA2", "GND"), _keepout(94, 94, 110, 106)
    )
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    assert set(prop["moved"]) == {"R2"} and [n["reference"] for n in prop["not_placed"]] == ["R1"]
    assert pp.confirm_passive_placement(pcb, prop["revision_token"])["applied"] == ["R2"]


def test_a_move_onto_a_foreign_track_is_not_placed(tmp_path: Path) -> None:
    seg = _segment((90.5, 99), (110, 99), "SDA")
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), seg)
    prop = pp.propose_passive_placement(pcb, search_radius_mm=1.2, output_dir=tmp_path / "out")
    assert prop["status"] == "nothing_to_do", prop
    assert any("clearance" in f or "short" in f or "touches" in f for f in prop["not_placed"][0]["findings"]), prop


@pytest.mark.parametrize(
    "rule",
    [
        '(rule "q" (severity ignore) (constraint courtyard_clearance (min 2mm)))',
        '(rule "q" (severity ignore) (constraint clearance (min 1mm)))',
        '(rule "q" (constraint clearance (min 0mm)))',
    ],
)
def test_a_project_that_hides_such_findings_is_refused(tmp_path: Path, rule: str) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    _rules(pcb, rule)
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop["status"] == "incomplete" and "q" in prop["reason"], prop


def test_a_drc_that_did_not_run_places_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")

    def broken(*_args, **_kwargs):
        raise RuntimeError("no kicad-cli")

    monkeypatch.setattr(kicad_cli, "run_drc", broken)
    again = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out2")
    assert again["status"] == "incomplete" and again["revision_token"] is None, again
    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["status"] == "incomplete" and conf["ok"] is False, conf
    assert not (tmp_path / "out").exists()


def test_the_confirm_judges_the_revision_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    real = placement_drc_gate.Gate.check

    def refusing(self, positions):
        return {**real(self, positions), "blocked": {"R1": ["items_not_allowed: x"]}}

    monkeypatch.setattr(placement_drc_gate.Gate, "check", refusing)
    conf = pp.confirm_passive_placement(pcb, prop["revision_token"])
    assert conf["code"] == "write_not_verified", conf
    assert not (tmp_path / "out").exists()


def test_new_unconnected_items_are_listed(tmp_path: Path) -> None:
    pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"), _segment((130, 100), (135, 100), "FB"))
    prop = pp.propose_passive_placement(pcb, output_dir=tmp_path / "out")
    assert prop["status"] == "proposed", prop
    assert prop["unconnected_new"]["FB"][1] > prop["unconnected_new"]["FB"][0], prop
