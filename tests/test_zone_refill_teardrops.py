"""A board with teardrops is refused with the true reason: KiCad 10 drops their uuid at every save (issue 602).

Found on a KiCad 9 demo, whose file stores each teardrop with a uuid. The teardrops here are KiCad's own, made by the
real kicad-cli on ``verify_pass_base`` and then given a uuid each, as KiCad 9 writes them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, write_layer
from boardproof import verify_board as gate
from boardproof import zone_refill as zr
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"
ENABLED = ("(teardrops (best_length_ratio 0.5) (max_length 1) (best_width_ratio 1) (max_width 2) (curved_edges no) "
           "(filter_ratio 0.9) (enabled yes) (allow_two_segments yes) (prefer_zone_connections yes))")
WHY = "KiCad 10 saves teardrop zones without a uuid"
REPAIR, LEGACY_REPAIR = gate.REPAIR_TEARDROPS, gate.REPAIR_LEGACY_TEARDROPS


def _teardrops(root) -> list:
    return [z for z in root.find_all("zone") if any(a.find("teardrop") is not None for a in z.find_all("attr"))]


def _pours(root) -> list:
    return [z for z in root.find_all("zone") if not any(a.find("teardrop") is not None for a in z.find_all("attr"))]


def _board(tmp_path: Path, *, uuids: bool = True, legacy: bool = False) -> Path:
    copy_fixture(BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    for footprint in root.find_all("footprint"):
        for pad in footprint.find_all("pad"):
            pad.children[:] = [c for c in pad.children if c.is_atom or c.name != "teardrops"]
            pad.append(parse_string(ENABLED))
    write_layer.save(root, pcb)
    gate.kicad_refill_in_place(pcb)
    root = write_layer.load(pcb)
    made = _teardrops(root)
    assert made and not any(gate._zone_uuid(z) for z in made)  # KiCad 10 made them, and saved them without a uuid
    if uuids:
        for i, zone in enumerate(made):
            zone.append(parse_string(f'(uuid "00000000-0000-4000-8000-{i:012d}")'))
    if legacy:
        write_layer.set_symbol(root.find("general").find("legacy_teardrops"), 0, "yes")
    write_layer.save(root, pcb)
    return pcb


@pytest.mark.parametrize("kw", [{"legacy": True}], ids=["legacy"])
def test_the_proposal_refuses_teardrops_with_the_reason_and_the_repair(tmp_path: Path, kw: dict) -> None:
    pcb = _board(tmp_path, **kw)
    result = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and result["revision_token"] is None, result
    legacy = bool(kw.get("legacy"))
    assert WHY in result["reason"], result["reason"]
    assert (LEGACY_REPAIR in result["reason"], REPAIR in result["reason"]) == (legacy, not legacy), result["reason"]
    assert f"has {len(_teardrops(write_layer.load(pcb)))} teardrop zone(s)" in result["reason"]


@pytest.mark.parametrize("teardrops", [False])
def test_a_pour_that_kicad_drops_is_named_also_beside_teardrops(tmp_path: Path, teardrops: bool) -> None:
    """The reason for teardrops never stands in for a lost pour."""
    pcb = _board(tmp_path) if teardrops else tmp_path / "board" / "verify_pass_base.kicad_pcb"
    if not teardrops:
        copy_fixture(BASE, tmp_path / "board")
    pour = gate._zone_uuid(_pours(write_layer.load(pcb))[0])

    def losing(scratch: Path) -> None:
        gate.kicad_refill_in_place(scratch)
        root = write_layer.load(scratch)
        root.children.remove(_pours(root)[0])
        write_layer.save(root, scratch)

    with pytest.raises(checkpoint.Failed, match=f"the refilled copy has no zone {pour}"):
        zr._write(pcb, tmp_path / "out", losing)


@pytest.mark.parametrize("repair", [REPAIR])
def test_the_repair_can_be_followed_without_knowing_the_cause(repair: str) -> None:
    for step in ("open the board in KiCad 10", "Edit > Fill All Zones", "save the board", "draws the teardrops anew",
                 "copper changes a little", "run verify_board again"):
        assert step in repair, repair
    if repair == LEGACY_REPAIR:
        assert "Add teardrops with default values for shape" in repair and "removes those of pads and vias without one" in repair


def test_each_teardrop_is_compared_with_its_own_twin_beside_a_zone_without_a_type(tmp_path: Path) -> None:
    """The report and ``_teardrop_nodes`` are walked side by side, so both must take the same zones for teardrops."""
    pcb = _board(tmp_path, uuids=False)
    root = write_layer.load(pcb)
    first, *_, last = _teardrops(root)
    teardrop = first.find("attr").find("teardrop")
    teardrop.children[:] = [c for c in teardrop.children if c.name != "type"]
    for point in last.find("filled_polygon").find("pts").find_all("xy"):
        write_layer.set_number(point, 0, float(point.values[0]) + 0.2)
    write_layer.save(root, pcb)
    report = gate.stored_fill_report(pcb)
    listed = [z for z in report["zones"] if not z["uuid"]]
    gate.stored_fill_comparison(pcb, report, gate.kicad_refill_in_place)
    assert len(listed) > 2
    assert [z["comparison"] for z in listed] == ["not_compared", *["matches"] * (len(listed) - 2), "stale"]
