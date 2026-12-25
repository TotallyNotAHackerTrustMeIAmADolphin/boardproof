"""A board with teardrops is refused with the true reason: KiCad 10 drops their uuid at every save (issue 602).

Found on a KiCad 9 demo, whose file stores each teardrop with a uuid. The teardrops here are KiCad's own, made by the
real kicad-cli on ``verify_pass_base`` and then given a uuid each, as KiCad 9 writes them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, kicad_cli, pour_step, write_layer
from boardproof import verify_board as gate
from boardproof import zone_outline_edit as zo
from boardproof import zone_refill as zr
from tests._fixture_copy import copy_fixture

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


@pytest.mark.parametrize("kw", [{}, {"legacy": True}, {"uuids": False}], ids=["kicad9", "legacy", "kicad10"])
def test_the_proposal_refuses_teardrops_with_the_reason_and_the_repair(tmp_path: Path, kw: dict) -> None:
    pcb = _board(tmp_path, **kw)
    result = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and result["revision_token"] is None, result
    legacy = bool(kw.get("legacy"))
    assert WHY in result["reason"], result["reason"]
    assert (LEGACY_REPAIR in result["reason"], REPAIR in result["reason"]) == (legacy, not legacy), result["reason"]
    assert f"has {len(_teardrops(write_layer.load(pcb)))} teardrop zone(s)" in result["reason"]


@pytest.mark.parametrize("legacy", [False, True])
def test_kicad_drops_the_uuid_of_a_teardrop_with_and_without_a_refill(tmp_path: Path, legacy: bool) -> None:
    """What the reason states, measured."""
    pcb = _board(tmp_path, legacy=legacy)
    count = len(_teardrops(write_layer.load(pcb)))
    for save in (kicad_cli.upgrade_board, gate.kicad_refill_in_place):
        copy_fixture(pcb.parent, tmp_path / save.__name__)
        copy = tmp_path / save.__name__ / pcb.name
        save(copy)
        saved = _teardrops(write_layer.load(copy))
        assert len(saved) == count and not any(gate._zone_uuid(z) for z in saved)


def test_the_shared_writer_names_the_teardrops_and_writes_nothing(tmp_path: Path) -> None:
    """``store_refilled_fill`` and the outline edit reach the writer without the proposal's check."""
    pcb = _board(tmp_path)
    before = pcb.read_bytes()
    stored = pour_step.store_refilled_fill(pcb)
    assert stored["ok"] is False and WHY in stored["reason"] and REPAIR in stored["reason"], stored
    assert pcb.read_bytes() == before


def test_the_named_repair_works(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    pour = gate._zone_uuid(_pours(write_layer.load(pcb))[0])
    outline = _pours(write_layer.load(pcb))[0].find("polygon").find("pts").find_all("xy")
    xs, ys = ([float(p.values[i]) for p in outline] for i in (0, 1))
    edit = {"uuid": pour, "cut_rect": {"x": min(xs) - 1, "y": min(ys) - 1, "width": 1.5, "height": 1.5}}

    def edited(name: str) -> dict:
        proposal = zo.propose_zone_outline_edits(pcb, [edit], output_dir=tmp_path / name)
        assert proposal["status"] == "proposed", proposal
        return zo.confirm_zone_outline_edits(pcb, proposal["revision_token"])

    refused = edited("a")
    assert refused["status"] == "blocked" and WHY in refused["reason"] and REPAIR in refused["reason"], refused
    gate.kicad_refill_in_place(pcb)
    report = gate.stored_fill_report(pcb)
    assert gate.stored_fill_comparison(pcb, report, gate.kicad_refill_in_place)["status"] == "matches"
    assert edited("b")["status"] == "edited"


@pytest.mark.parametrize("teardrops", [False, True])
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


def test_a_legacy_board_is_told_the_repair_that_works(tmp_path: Path) -> None:
    """A refill and save alone does not help there: KiCad does not redraw legacy teardrops, so nothing confirms them."""
    pcb = _board(tmp_path, legacy=True)
    refused = pour_step.store_refilled_fill(pcb)
    assert refused["ok"] is False and LEGACY_REPAIR in refused["reason"] and REPAIR not in refused["reason"], refused
    gate.kicad_refill_in_place(pcb)
    assert pour_step.store_refilled_fill(pcb)["ok"] is False
    root = write_layer.load(pcb)
    write_layer.set_symbol(root.find("general").find("legacy_teardrops"), 0, "no")  # what KiCad's dialog does
    write_layer.save(root, pcb)
    gate.kicad_refill_in_place(pcb)
    assert pour_step.store_refilled_fill(pcb)["ok"] is True


def test_the_writer_counts_every_teardrop(tmp_path: Path) -> None:
    pcb = _board(tmp_path, uuids=False)
    root = write_layer.load(pcb)
    made = _teardrops(root)
    made[0].append(parse_string('(uuid "00000000-0000-4000-8000-000000000001")'))
    write_layer.save(root, pcb)
    refused = pour_step.store_refilled_fill(pcb)
    assert len(made) > 1 and f"has {len(made)} teardrop zone(s)" in refused["reason"], refused


def test_a_zone_marked_teardrop_without_a_type_is_refilled(tmp_path: Path) -> None:
    """KiCad reads it as an ordinary zone and keeps its uuid."""
    copy_fixture(BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    _pours(root)[0].append(parse_string("(attr (teardrop))"))
    write_layer.save(root, pcb)
    assert gate.fill_repair(gate.stored_fill_report(pcb)["zones"]) == gate.REPAIR_BY_TOOL
    proposal = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    assert zr.confirm_zone_refill(pcb, proposal["revision_token"])["status"] == "refilled"


@pytest.mark.parametrize("repair", [REPAIR, LEGACY_REPAIR])
def test_the_repair_can_be_followed_without_knowing_the_cause(repair: str) -> None:
    for step in ("open the board in KiCad 10", "Edit > Fill All Zones", "save the board", "draws the teardrops anew",
                 "copper changes a little", "run verify_board again"):
        assert step in repair, repair
    if repair == LEGACY_REPAIR:
        assert "Add teardrops with default values for shape" in repair and "removes those of pads and vias without one" in repair


@pytest.mark.parametrize("legacy", [False, True])
def test_the_gates_repair_does_not_name_the_tool_that_refuses(tmp_path: Path, legacy: bool) -> None:
    zones = gate.stored_fill_report(_board(tmp_path, legacy=legacy))["zones"]
    assert all(z["uuid"] for z in zones)  # so the uuids alone would point to the tool
    assert gate.fill_repair(zones) == (LEGACY_REPAIR if legacy else REPAIR)


def test_a_track_end_teardrop_is_one_too(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    root = write_layer.load(pcb)
    for zone in _teardrops(root):
        write_layer.set_symbol(zone.find("attr").find("teardrop").find("type"), 0, "track_end")
    write_layer.save(root, pcb)
    assert WHY in zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")["reason"]
    assert WHY in pour_step.store_refilled_fill(pcb)["reason"]


def test_a_zone_marked_teardrop_without_a_type_can_get_a_new_outline(tmp_path: Path) -> None:
    copy_fixture(BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    pour = _pours(root)[0]
    pour.append(parse_string("(attr (teardrop))"))
    write_layer.save(root, pcb)
    corner = [float(v) for v in pour.find("polygon").find("pts").find("xy").values]
    edit = {"uuid": gate._zone_uuid(pour), "add_rect": {"x": corner[0] - 0.5, "y": corner[1] - 0.5, "width": 1, "height": 1}}
    assert zo.propose_zone_outline_edits(pcb, [edit], output_dir=tmp_path / "out")["status"] == "proposed"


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
