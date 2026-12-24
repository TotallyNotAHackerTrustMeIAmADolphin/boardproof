"""Issue 320: export_manufacturing_package refuses a stale or uncheckable stored zone fill.

Fixture: a ``tmp_path`` copy of ``zone_obstacle``; the stale board has its zone outline moved through
the write layer after the fill (the copper geometry changed, the stored fill did not), as in
tests/test_verify_board_stale_fill.py. The comparison and the refill are verify_board's (real kicad-cli)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof.toolsets import manufacturing as mf
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

OBSTACLE = Path(__file__).parent / "fixtures" / "zone_obstacle"


def _board(tmp_path: Path) -> Path:
    copy_fixture(OBSTACLE, tmp_path / "board")
    return next((tmp_path / "board").glob("*.kicad_pcb"))


def test_a_freshly_filled_board_still_exports(tmp_path: Path) -> None:
    result = mf.export_manufacturing_package(_board(tmp_path), tmp_path / "out")
    assert result["status"] in ("ok", "partial"), result
    assert result["gerbers"]


def test_a_board_whose_fill_cannot_be_checked_is_refused(tmp_path: Path, monkeypatch) -> None:
    def broken(_path: Path) -> None:
        raise RuntimeError("kicad-cli not reachable")

    monkeypatch.setattr(mf, "_refill_board", broken)
    out = tmp_path / "out"
    result = mf.export_manufacturing_package(_board(tmp_path), out)
    assert result["status"] == "refused"
    assert "not_compared" in result["reason"] and "kicad-cli not reachable" in result["reason"]
    assert not out.exists()


def _zone(name: str, comparison: str) -> dict:
    return {"name": name, "uuid": name, "net": "GND", "comparison": comparison, "differences": ["d"],
            "teardrop": name.startswith("$teardrop")}


def _fake_report(monkeypatch, zones: list[dict], status: str) -> None:
    from boardproof import verify_board as gate

    monkeypatch.setattr(gate, "stored_fill_report", lambda _p: {"zones": zones})
    monkeypatch.setattr(gate, "stored_fill_comparison", lambda _p, _r, _f: {"status": status, "reason": None})


def test_stale_zones_keep_the_refill_hint_and_the_list_is_capped(monkeypatch) -> None:
    zones = [_zone(f"z{i}", "stale") for i in range(7)] + [_zone("other", "not_compared")]
    _fake_report(monkeypatch, zones, "stale")
    result = mf._unconfirmed_fill(Path("x.kicad_pcb"))
    reason = result["reason"]
    assert "propose_zone_refill" in reason and "issue 445" not in reason
    assert "zone z4 " in reason and "zone z5 " not in reason and "and 3 more" in reason
    assert len(result["stale_zones"]) == 8
    from boardproof import verify_board as gate

    # issue 602: the refill pair refuses a board with teardrops, so one teardrop changes the hint
    _fake_report(monkeypatch, [*zones[:7], _zone("$teardrop_padvia$", "not_compared")], "stale")
    reason = mf._unconfirmed_fill(Path("x.kicad_pcb"))["reason"]
    assert gate.REPAIR_TEARDROPS in reason and "propose_zone_refill" not in reason and "and 3 more" in reason
