"""A stored fill KiCad widens on load is never confirmed, by any reader of the comparison (issue 600).

Boards of issue 572: in a file older than version 20250210 KiCad reads the stored fill of a zone without
``(filled_areas_thickness no)`` ``min_thickness / 2`` too large. The points in the file equal a fresh refill, so only the
form of the file shows it. Fills, refills, reads and verdicts come from the real kicad-cli.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import copper_resistance, copper_width, kicad_cli, raw_geometry, write_layer
from boardproof import schematic_import as si
from boardproof import verify_board as gate
from boardproof import zone_refill as zr
from boardproof.toolsets import manufacturing as mf
from tests._fixture_copy import copy_fixture
from tests.test_zone_outline_edit import LEFT, RIGHT, VCC, A, B, _board, _zone
from tests.test_zone_refill_fill_form import NO, YES, _read_by_kicad, _rings

PASS_BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"
WIDE = (137, 79, 160, 96)  # holds both GND through-hole pads, J1.2 and D1.1


def _store_fresh_fill(pcb: Path) -> Path:
    """The points of a fresh kicad-cli refill in the file, its form left as it is (what issue 572 fixed in the writer)."""
    with gate._graded_copy(pcb) as scratch:
        kicad_cli.refill_and_save(scratch)
        fresh = write_layer.load(scratch)
    root = write_layer.load(pcb)
    zr._transplant(root, fresh)
    write_layer.save(root, pcb)
    return pcb


def _two(tmp_path: Path, token: str = "", *, version: int | None = None, **kw) -> Path:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left", extra=token), _zone(B, RIGHT, VCC, name="right", extra=NO), **kw)
    if version is not None:
        root = write_layer.load(pcb)
        write_layer.set_number(root.find("version"), 0, version)
        write_layer.save(root, pcb)
    return _store_fresh_fill(pcb)


def _compare(pcb: Path) -> tuple[str, dict[str, dict]]:
    report = gate.stored_fill_report(pcb)
    summary = gate.stored_fill_comparison(pcb, report, gate.kicad_refill_in_place)
    return summary["status"], {z["uuid"]: z for z in report["zones"]}


def _says_why_and_how(text: str) -> bool:
    return "KiCad reads" in text and "filled_areas_thickness" in text and "confirm_zone_refill" in text


def _set_min_thickness(pcb: Path, value: str | None) -> None:
    root = write_layer.load(pcb)
    zone = gate._zone_nodes(root)[A]
    zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "min_thickness"]
    if value is not None:
        zone.children.insert(4, parse_string(f"(min_thickness {value})"))
    write_layer.save(root, pcb)


@pytest.mark.parametrize(("token", "kw", "widened"), [
    ("", {}, True),
    (YES, {}, True),
    (NO, {}, False),
    (YES + NO, {}, False),
    (NO + YES, {}, False),
    ("", {"version": 20250209}, True),
    ("", {"version": 20250210}, False),
    ("", {"kicad10": True}, False),
], ids=["old", "old-yes", "old-no", "yes-then-no", "no-then-yes", "last-widened-version", "first-plain-version", "kicad10"])
def test_the_comparison_matches_only_what_kicad_reads_as_stored(tmp_path: Path, token: str, kw: dict, widened: bool) -> None:
    pcb = _two(tmp_path, token, **kw)
    stored = _rings(pcb)
    assert (_read_by_kicad(pcb, tmp_path)[A] != stored[A]) is widened  # KiCad's own reading is the oracle
    status, zones = _compare(pcb)
    assert zones[B]["comparison"] == "matches"  # carries the token: read as stored in every form
    if widened:
        assert status == "stale" and zones[A]["comparison"] == "stale", zones[A]
        assert _says_why_and_how(" ".join(zones[A]["differences"])), zones[A]
    else:
        assert status == "matches" and zones[A]["differences"] == [], zones


@pytest.mark.parametrize(("value", "widened"), [("0", False), (None, True)], ids=["zero", "missing"])
def test_the_minimum_thickness_decides_too(tmp_path: Path, value: str | None, widened: bool) -> None:
    pcb = _two(tmp_path)
    _set_min_thickness(pcb, value)  # after the fill, so the refill may differ: judged by KiCad's reading alone
    assert (_read_by_kicad(pcb, tmp_path)[A] != _rings(pcb)[A]) is widened
    differences = _compare(pcb)[1][A]["differences"]
    assert any("KiCad reads" in d for d in differences) is widened, differences


def test_verify_board_never_passes_a_widened_fill_that_breaks_no_rule(tmp_path: Path) -> None:
    """Nothing foreign lies close to the small zone, so no DRC run reports it: before issue 600 this was a PASS."""
    copy_fixture(PASS_BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    root.find("zone").children.insert(5, parse_string(NO))
    small = _zone(A, (139.5, 88.3, 143, 92), name="small").replace('(net 3) (net_name "GND")', '(net "GND")')
    root.append(parse_string(small))
    write_layer.set_number(root.find("version"), 0, 20250209)
    write_layer.save(root, pcb)
    _store_fresh_fill(pcb)
    pinned = gate.pin_baseline_file(pcb)
    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
    assert result["violations"] == [] and result["unconnected"] == [], result
    assert result["verdict"] == "FAIL", result["incomplete_reasons"]
    [finding] = result["stored_fill"]["findings"]
    assert "small" in finding and _says_why_and_how(finding)
    assert "beyond the tolerance" not in finding  # the points do equal the refill


def test_copper_width_gives_no_figure_for_a_widened_fill(tmp_path: Path) -> None:
    pcb = _store_fresh_fill(_board(tmp_path, _zone(A, WIDE, name="wide")))
    report = copper_width.report_copper_width(pcb, ["GND"])
    assert report["status"] == "incomplete" and all(p["width_mm"] is None for p in report["paths"]), report
    why = " ".join(report["incomplete_reasons"])
    assert "zone wide" in why and _says_why_and_how(why)


def test_copper_resistance_gives_no_figure_for_a_widened_fill(tmp_path: Path) -> None:
    pcb = _store_fresh_fill(_board(tmp_path, _zone(A, WIDE, name="wide")))
    report = copper_resistance.report_copper_resistance(
        pcb, [{"net": "GND", "source": ["J1.2"], "sink": ["D1.1"], "current_a": 1}], copper_um=35.0)
    assert report["status"] == "incomplete", report
    why = " ".join(report["incomplete_reasons"])
    assert "zone wide" in why and _says_why_and_how(why)


def test_the_schematic_import_refuses_to_anchor_through_a_widened_fill(tmp_path: Path) -> None:
    pcb = _two(tmp_path)
    si._stale_fills(pcb, {B})  # read as stored: goes ahead
    with pytest.raises(si._Blocked) as refused:
        si._stale_fills(pcb, {A, B})
    assert f"zone {A}" in str(refused.value) and B not in str(refused.value) and _says_why_and_how(str(refused.value))


def test_the_export_says_so_before_anything_is_plotted(tmp_path: Path) -> None:
    pcb, out = _two(tmp_path), tmp_path / "out"
    result = mf.export_manufacturing_package(pcb, out)
    assert result["status"] == "refused", result
    assert "zone left (net GND)" in result["reason"] and _says_why_and_how(result["reason"])
    assert [z["zone"] for z in result["stale_zones"]] == ["left"] and not out.exists()


def test_the_named_repair_repairs_it(tmp_path: Path) -> None:
    pcb = _two(tmp_path)
    proposal = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    done = zr.confirm_zone_refill(pcb, proposal["revision_token"])
    assert done["status"] == "refilled", done
    assert _compare(Path(done["output_pcb"]))[0] == "matches"
    assert mf._unconfirmed_fill(Path(done["output_pcb"])) is None


_FILLED = '(filled_polygon (layer "B.Cu") (pts (xy 137 79) (xy 147 79) (xy 147 96)))'


@pytest.mark.parametrize(("board", "want"), [
    ("(kicad_pcb (version 20240108) {z})", [0.125]),
    ('(kicad_pcb (version 20240108) (footprint "x" {z}))', [0.125]),
    ("(kicad_pcb (version 20240108) {z} {marked})", [0.125, None]),  # one uuid twice: each zone is read on its own
    ("(kicad_pcb (version 20240108) {marked} {z})", [None, 0.125]),
    ("(kicad_pcb (version 20240108) {unfilled})", [None]),  # nothing stored, nothing widened
    ("(kicad_pcb (version 20250209) {z})", [0.125]),
    ("(kicad_pcb (version 20250210) {z})", [None]),
], ids=["board", "in-a-footprint", "shared-uuid", "shared-uuid-turned", "no-fill", "last-widened", "first-plain"])
def test_every_zone_with_a_fill_is_judged_on_its_own_node(tmp_path: Path, board: str, want: list) -> None:
    unfilled = _zone(A, LEFT)
    z = unfilled[:-1] + _FILLED + ")"
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save(parse_string(board.format(z=z, unfilled=unfilled, marked=z.replace("(hatch", NO + " (hatch"))), pcb)
    assert [zone.get("read_wider_mm") for zone in gate.stored_fill_report(pcb)["zones"]] == want


def test_a_zone_without_a_uuid_is_named_with_a_repair_that_works(tmp_path: Path) -> None:
    """confirm_zone_refill refuses a zone without a uuid, so the text must not send the user there."""
    pcb = _two(tmp_path)
    root = write_layer.load(pcb)
    zone = gate._zone_nodes(root)[A]
    zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "uuid"]
    write_layer.save(root, pcb)
    report = gate.stored_fill_report(pcb)
    summary = gate.stored_fill_comparison(pcb, report, gate.kicad_refill_in_place)
    [bare] = [z for z in report["zones"] if not z["uuid"]]
    assert summary["status"] == "stale" and bare["comparison"] == "stale"
    assert "KiCad reads" in bare["differences"][0] and gate.REPAIR_IN_KICAD in bare["differences"][0]
    assert zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")["status"] == "blocked"


@pytest.mark.parametrize(("tokens", "widened"), [
    ("(min_thickness 0.25) (min_thickness 0)", False), ("(min_thickness 0) (min_thickness 0.25)", True),
], ids=["last-is-zero", "last-is-not-zero"])
def test_kicad_takes_the_last_minimum_thickness(tmp_path: Path, tokens: str, widened: bool) -> None:
    pcb = _two(tmp_path)
    root = write_layer.load(pcb)
    zone = gate._zone_nodes(root)[A]
    at = next(i for i, c in enumerate(zone.children) if not c.is_atom and c.name == "min_thickness")
    zone.children[at:at + 1] = parse_string(f"(x {tokens})").children
    write_layer.save(root, pcb)
    assert (_read_by_kicad(pcb, tmp_path)[A] != _rings(pcb)[A]) is widened
    assert ("read_wider_mm" in {z["uuid"]: z for z in gate.stored_fill_report(pcb)["zones"]}[A]) is widened


def test_a_negative_minimum_thickness_widens_nothing() -> None:
    root = parse_string("(kicad_pcb (version 20240108) (zone (min_thickness -0.2)))")
    assert raw_geometry.fill_read_wider_mm(root, root.find("zone")) == 0


# --- copper KiCad reads and the comparison does not (review round 1) ------------------------------------------------


def _segment_board(tmp_path: Path) -> Path:
    """verify_pass_base in the KiCad 10 form plus a small GND zone the refill leaves empty (its minimum thickness is
    wider than its outline) whose legacy fill_segments KiCad turns into copper."""
    copy_fixture(PASS_BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    root.append(parse_string(
        f'(zone (net "GND") (layer "B.Cu") (uuid "{A}") (name "segments") (hatch edge 0.5) (connect_pads (clearance 0.3)) '
        "(min_thickness 2.5) (fill yes (thermal_gap 0.3) (thermal_bridge_width 2.5)) "
        "(polygon (pts (xy 144 92) (xy 146 92) (xy 146 94) (xy 144 94))) "
        "(fill_segments (pts (xy 144.5 92.5) (xy 145.5 92.5)) (pts (xy 144.5 93.5) (xy 145.5 93.5))))"))
    write_layer.save(root, pcb)
    return pcb


def _in_a_module(tmp_path: Path) -> Path:
    pcb = _two(tmp_path)
    root = write_layer.load(pcb)
    nested = gate._zone_nodes(root)[A]
    root.children[:] = [c for c in root.children if c is not nested]
    root.find("footprint").append(nested)
    root.find("footprint").name = "module"
    write_layer.save(root, pcb)
    return pcb


@pytest.mark.parametrize(("make", "why"), [(_segment_board, "fill_segments"), (_in_a_module, "module")])
def test_copper_the_comparison_does_not_read_is_never_confirmed(tmp_path: Path, make, why: str) -> None:
    pcb = make(tmp_path)
    assert _read_by_kicad(pcb, tmp_path)[A]  # KiCad reads copper there
    status, zones = _compare(pcb)
    assert status != "matches" and zones[A]["comparison"] in ("not_compared", "stale"), zones[A]
    out = tmp_path / "out"
    refused = mf.export_manufacturing_package(pcb, out)
    assert refused["status"] == "refused" and not out.exists()
    assert (why in str(zones[A]) and gate.REPAIR_IN_KICAD in refused["reason"]
            and gate.REPAIR_BY_TOOL not in refused["reason"]), refused
    assert zr.propose_zone_refill(pcb, output_dir=tmp_path / "rev")["status"] == "blocked"
    kicad_cli.refill_and_save(pcb)  # what KiCad's own refill and save does: the named repair works
    assert _compare(pcb)[0] == "matches"


def test_verify_board_never_passes_a_legacy_segment_fill(tmp_path: Path) -> None:
    pcb = _segment_board(tmp_path)
    pinned = gate.pin_baseline_file(pcb)
    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
    assert result["verdict"] == "INCOMPLETE", result["verdict"]
    [reason] = result["incomplete_reasons"]
    assert "segments" in reason and "fill_segments" in reason and gate.REPAIR_IN_KICAD in reason
    [zone] = [z for z in result["stored_fill"]["zones"] if z["name"] == "segments"]  # the empty refill does not make it fine
    assert zone["status"] == "undetermined" and any("fill_segments" in p for p in result["stored_fill"]["problems"]), result["stored_fill"]


@pytest.mark.parametrize("fault", ["shared", "missing"])
def test_the_repair_never_names_a_tool_that_refuses_the_board(tmp_path: Path, fault: str) -> None:
    pcb = _two(tmp_path)
    root = write_layer.load(pcb)
    other = gate._zone_nodes(root)[B]
    if fault == "shared":
        write_layer.set_string(other.find("uuid"), 0, A)
    else:
        other.children[:] = [c for c in other.children if c.is_atom or c.name != "uuid"]
    write_layer.save(root, pcb)
    assert zr.propose_zone_refill(pcb, output_dir=tmp_path / "rev")["status"] == "blocked"
    with pytest.raises(si._Blocked) as refused:
        si._stale_fills(pcb, {A})
    width = " ".join(copper_width.report_copper_width(pcb, ["GND"])["incomplete_reasons"])
    for reason in (mf._unconfirmed_fill(pcb)["reason"], str(refused.value), width):
        assert "KiCad reads" in reason and gate.REPAIR_IN_KICAD in reason and gate.REPAIR_BY_TOOL not in reason


def test_a_module_teardrop_without_a_uuid_leaves_the_other_zones_compared(tmp_path: Path) -> None:
    pcb = _in_a_module(tmp_path)
    root = write_layer.load(pcb)
    stray = root.find("module").find("zone")
    stray.children[:] = [c for c in stray.children if c.is_atom or c.name != "uuid"]
    stray.children.insert(0, parse_string("(attr (teardrop (type padvia)))"))
    write_layer.save(root, pcb)
    zones = _compare(pcb)[1]
    assert zones[B]["comparison"] == "matches" and zones[""]["comparison"] == "stale", zones
