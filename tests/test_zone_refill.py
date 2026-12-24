"""propose_zone_refill / confirm_zone_refill store a fresh zone fill in a new board revision (issue 384).

Fixtures through the write layer on ``tmp_path`` copies of ``zone_obstacle`` (never hand-edited).
The refill is real kicad-cli unless a test injects ``fill``.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from boardproof import verify_board as gate
from boardproof import write_layer
from boardproof import zone_refill as zr
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

FIXTURES = Path(__file__).parent / "fixtures"
OBSTACLE = FIXTURES / "zone_obstacle"
GOLDEN = FIXTURES / "golden_attiny1616_board"


def _copy(directory: Path, tmp_path: Path) -> Path:
    copy_fixture(directory, tmp_path / "board")
    return next((tmp_path / "board").glob("*.kicad_pcb"))


def _run(pcb: Path, tmp_path: Path, **kw) -> dict:
    proposal = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    return zr.confirm_zone_refill(pcb, proposal["revision_token"], **kw)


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
