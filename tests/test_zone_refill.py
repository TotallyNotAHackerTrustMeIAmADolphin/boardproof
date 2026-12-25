"""propose_zone_refill / confirm_zone_refill store a fresh zone fill in a new board revision (issue 384).

Fixtures through the write layer on ``tmp_path`` copies of ``zone_obstacle`` (never hand-edited).
The refill is real kicad-cli unless a test injects ``fill``.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

from boardproof import verify_board as gate
from boardproof import write_layer
from boardproof import zone_refill as zr
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
OBSTACLE = FIXTURES / "zone_obstacle"
GOLDEN = FIXTURES / "golden_attiny1616_board"


def _copy(directory: Path, tmp_path: Path) -> Path:
    copy_fixture(directory, tmp_path / "board")
    return next((tmp_path / "board").glob("*.kicad_pcb"))


def _move_outline(pcb: Path, dx: float) -> None:
    """The zone outline moves 1 mm, the stored fill stays: a stale stored fill."""
    root = write_layer.load(pcb)
    for zone in root.find_all("zone"):
        for xy in zone.find("polygon").find("pts").find_all("xy"):
            write_layer.set_number(xy, 0, float(xy.children[0].value) + dx)
    write_layer.save(root, pcb)


def _strip_fill(pcb: Path) -> None:
    root = write_layer.load(pcb)
    for zone in root.find_all("zone"):
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_polygon"]
    write_layer.save(root, pcb)


def _comparison(pcb: Path) -> str:
    stored = gate.stored_fill_report(pcb)
    return gate.stored_fill_comparison(pcb, stored, gate.kicad_refill_in_place)["status"]


def _stripped(pcb: Path) -> str:
    return write_layer.serialise(zr.without_fill(write_layer.load(pcb)), compact=True)


def _run(pcb: Path, tmp_path: Path, **kw) -> dict:
    proposal = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    return zr.confirm_zone_refill(pcb, proposal["revision_token"], **kw)


def test_a_stale_fill_matches_after_confirm_and_only_fill_changed(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    _move_outline(pcb, 1.0)
    assert _comparison(pcb) == "stale"
    before = pcb.read_bytes()
    result = _run(pcb, tmp_path)
    assert result["status"] == "refilled", result
    out = Path(result["output_pcb"])
    assert _comparison(out) == "matches"
    assert result["stored_fill_comparison"] == "matches"
    assert _stripped(out) == _stripped(pcb)
    assert pcb.read_bytes() == before  # the source is untouched


def test_a_stripped_fill_is_stored_again(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    _strip_fill(pcb)
    result = _run(pcb, tmp_path)
    assert result["status"] == "refilled", result
    assert _comparison(Path(result["output_pcb"])) == "matches"


def test_a_board_without_zones_is_nothing_to_do(tmp_path: Path) -> None:
    pcb = _copy(GOLDEN, tmp_path)
    result = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "nothing_to_do"
    assert result["revision_token"] is None


def test_a_failed_refill_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)

    def broken(_path, timeout=None):
        raise RuntimeError("kicad-cli timed out")

    result = _run(pcb, tmp_path, fill=broken)
    assert result["status"] != "refilled"
    assert result.get("ok") is False or result["status"] == "incomplete"
    assert not (tmp_path / "out").exists()


def test_a_refill_that_fills_nothing_and_saves_is_stored_empty(tmp_path: Path) -> None:
    """Issue 435: a zone KiCad's saved refill leaves empty is what KiCad fills."""
    pcb = _copy(OBSTACLE, tmp_path)

    def empty(path, timeout=None):
        _strip_fill(path)

    result = _run(pcb, tmp_path, fill=empty)
    assert result["status"] == "refilled", result


def test_a_refill_that_saves_nothing_on_an_empty_fill_is_refused(tmp_path: Path) -> None:
    """Issue 435 / 332: no proof the refill saved, so an empty fill is not stored."""
    pcb = _copy(OBSTACLE, tmp_path)
    _strip_fill(pcb)

    result = _run(pcb, tmp_path, fill=lambda path, timeout=None: None)
    assert result["status"] != "refilled"
    assert not (tmp_path / "out").exists()


def test_a_write_that_changes_more_than_fill_is_caught(tmp_path: Path, monkeypatch) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    real = zr._transplant

    def sloppy(target, refilled):
        real(target, refilled)
        # a change the fill comparison cannot see: the plot settings disappear
        setup = target.find("setup")
        setup.children[:] = [c for c in setup.children if c.is_atom or c.name != "pcbplotparams"]

    monkeypatch.setattr(zr, "_transplant", sloppy)
    result = _run(pcb, tmp_path)
    assert result.get("code") == "write_not_verified", result
    assert not (tmp_path / "out").exists()


def test_a_stored_fill_that_does_not_match_a_fresh_refill_is_caught(tmp_path: Path, monkeypatch) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    real = zr._transplant

    def shifted(target, refilled):
        real(target, refilled)
        for zone in target.find_all("zone"):
            for fp in zone.find_all("filled_polygon"):
                for xy in fp.find("pts").find_all("xy"):
                    write_layer.set_number(xy, 0, float(xy.children[0].value) + 0.5)

    monkeypatch.setattr(zr, "_transplant", shifted)
    uuids = [z["uuid"] for z in gate.stored_fill_report(pcb)["zones"]]
    result = _run(pcb, tmp_path)  # the real stored_fill_comparison, no stub (issue 397)
    assert result.get("code") == "write_not_verified", result
    assert uuids and all(f"zone {u} " in str(result) for u in uuids), result
    assert ": stale" in str(result), result
    assert not (tmp_path / "out").exists()


def _never_filled(pcb: Path) -> None:
    """A never-filled zone: no filled_polygon and (fill ...) without the yes atom."""
    _strip_fill(pcb)
    root = write_layer.load(pcb)
    for zone in root.find_all("zone"):
        fill = zone.find("fill")
        fill.children[:] = [c for c in fill.children if not (c.is_atom and c.value == "yes")]
    write_layer.save(root, pcb)


def _fill_flags(pcb: Path) -> list[bool]:
    root = write_layer.load(pcb)
    return [any(c.is_atom and c.value == "yes" for c in z.find("fill").children) for z in root.find_all("zone")]


def test_a_never_filled_zone_gets_the_fill_flag(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    _never_filled(pcb)
    assert _fill_flags(pcb) == [False]
    result = _run(pcb, tmp_path)
    assert result["status"] == "refilled", result
    out = Path(result["output_pcb"])
    assert _fill_flags(out) == [True]
    assert _comparison(out) == "matches"


def test_a_changed_fill_setting_is_caught(tmp_path: Path, monkeypatch) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    real = zr._transplant

    def resettled(target, refilled):
        real(target, refilled)
        for zone in target.find_all("zone"):
            gap = zone.find("fill").find("thermal_gap")
            write_layer.set_number(gap, 0, float(gap.children[0].value) + 0.1)

    monkeypatch.setattr(zr, "_transplant", resettled)
    result = _run(pcb, tmp_path)
    assert result.get("code") == "write_not_verified", result


def _duplicate_zone(pcb: Path) -> None:
    root = write_layer.load(pcb)
    zone = root.find("zone")
    root.children.append(copy.deepcopy(zone))
    write_layer.save(root, pcb)


def test_duplicate_zone_uuids_are_refused_by_name(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    uuid = str(write_layer.load(pcb).find("zone").find("uuid").values[0])
    _duplicate_zone(pcb)
    result = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked", result
    assert uuid in result["reason"]


def test_duplicate_zone_uuids_are_refused_at_confirm(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    root = write_layer.load(pcb)
    uuid = str(root.find("zone").find("uuid").values[0])
    target = write_layer.load(pcb)
    target.children.append(copy.deepcopy(target.find("zone")))
    try:
        zr._transplant(target, root)
    except Exception as exc:  # noqa: BLE001
        assert uuid in str(exc)
    else:
        raise AssertionError("duplicate uuids were not refused")


def test_a_zone_left_empty_by_an_unsaved_refill_is_named(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    _strip_fill(pcb)
    root = write_layer.load(pcb)
    zone = root.find("zone")
    uuid = str(zone.find("uuid").values[0])

    result = _run(pcb, tmp_path, fill=lambda path, timeout=None: None)
    assert result["status"] != "refilled"
    text = str(result)
    assert uuid in text and "F.Cu" in text or uuid in text and "B.Cu" in text, result


def test_the_rung1_board_refills_without_a_self_check_refusal(tmp_path: Path) -> None:
    """Issue 395: confirm refused this board with "something other than the zone fill changed"."""
    pcb = _copy(FIXTURES / "uw" / "r1fr" / "out", tmp_path)
    # issue 480: the delivered folder holds no project file, and a refill without one is refused
    shutil.copy(FIXTURES / "uw" / "r1fr" / "in" / f"{pcb.stem}.kicad_pro", pcb.with_suffix(".kicad_pro"))
    result = _run(pcb, tmp_path)
    assert result["status"] == "refilled", result
    assert _stripped(Path(result["output_pcb"])) == _stripped(pcb)
