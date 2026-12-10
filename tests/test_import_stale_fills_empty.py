"""Issue 435: the schematic import's island check (_stale_fills, issue 390) on a zone with no stored fill.

Since issue 435 such a zone is compared with one refill: a refill that saves nothing or fails blocks the
proposal (fail closed), a saved refill that leaves the zone empty too lets it go ahead. Fixture: a
``tmp_path`` copy of ``zone_obstacle`` with its fill removed through the write layer."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import schematic_import as si
from boardproof import verify_board as gate
from boardproof import write_layer
from tests._fixture_copy import copy_fixture

OBSTACLE = Path(__file__).parent / "fixtures" / "zone_obstacle"


def _strip(pcb: Path) -> None:
    root = write_layer.load(pcb)
    for zone in root.find_all("zone"):
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_polygon"]
    write_layer.save(root, pcb)


@pytest.fixture()
def empty_board(tmp_path: Path) -> tuple[Path, set[str]]:
    copy_fixture(OBSTACLE, tmp_path / "board")
    pcb = next((tmp_path / "board").glob("*.kicad_pcb"))
    _strip(pcb)
    return pcb, set(gate._zone_nodes(write_layer.load(pcb)))


def _broken(_path: Path) -> None:
    raise RuntimeError("refill crashed")


@pytest.mark.parametrize("refill", [lambda _path: None, _broken], ids=["saves_nothing", "fails"])
def test_an_unproven_refill_of_an_empty_zone_blocks(empty_board, monkeypatch, refill) -> None:
    pcb, uuids = empty_board
    monkeypatch.setattr(si, "_refill_board", refill)
    with pytest.raises(si._Blocked):
        si._stale_fills(pcb, uuids)


def test_a_saved_refill_that_leaves_the_zone_empty_goes_ahead(empty_board, monkeypatch) -> None:
    pcb, uuids = empty_board
    monkeypatch.setattr(si, "_refill_board", _strip)
    si._stale_fills(pcb, uuids)  # no _Blocked
