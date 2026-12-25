"""pour_step.store_refilled_fill stores KiCad's refilled zone fill in the board in place (issue 56, part B).

Fixtures through the write layer on ``tmp_path`` copies of ``zone_obstacle`` (never hand-edited).
The refill is real kicad-cli unless a test injects ``fill``.
"""

from __future__ import annotations

from pathlib import Path

from boardproof import kicad_cli, pour_step, write_layer, zone_refill
from boardproof import verify_board as gate
from tests._fixture_copy import copy_fixture

OBSTACLE = Path(__file__).parent / "fixtures" / "zone_obstacle"


def _outline_only(tmp_path: Path) -> Path:
    copy_fixture(OBSTACLE, tmp_path / "board")
    pcb = next((tmp_path / "board").glob("*.kicad_pcb"))
    write_layer.save(zone_refill.without_fill(write_layer.load(pcb)), pcb)
    return pcb


def _comparison(pcb: Path) -> str:
    stored = gate.stored_fill_report(pcb)
    return gate.stored_fill_comparison(pcb, stored, gate.kicad_refill_in_place)["status"]


def test_an_outline_only_board_gets_a_fill_that_matches_a_fresh_refill(tmp_path: Path) -> None:
    pcb = _outline_only(tmp_path)
    assert not any(z["filled_in_file"] for z in pour_step.read_zone_polygons(pcb))
    before = write_layer.serialise(zone_refill.without_fill(write_layer.load(pcb)), compact=True)

    result = pour_step.store_refilled_fill(pcb)

    assert result["ok"] is True and result["status"] == "stored", result
    assert all(z["filled_in_file"] for z in pour_step.read_zone_polygons(pcb))
    assert _comparison(pcb) == "matches"
    after = write_layer.serialise(zone_refill.without_fill(write_layer.load(pcb)), compact=True)
    assert after == before  # only the fill changed


def test_a_corrupted_write_is_not_verified_and_the_board_is_untouched(tmp_path: Path, monkeypatch) -> None:
    pcb = _outline_only(tmp_path)
    original = pcb.read_bytes()
    real = zone_refill._transplant

    def drop_one_zone(target, refilled):  # the splice loses the fill of one zone
        real(target, refilled)
        zone = next(iter(gate._zone_nodes(target).values()))
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_polygon"]

    monkeypatch.setattr(zone_refill, "_transplant", drop_one_zone)
    result = pour_step.store_refilled_fill(pcb)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert pcb.read_bytes() == original


def test_a_failed_refill_writes_nothing(tmp_path: Path) -> None:
    pcb = _outline_only(tmp_path)
    original = pcb.read_bytes()

    def broken(_path, *_a, **_k):
        raise kicad_cli.KicadCliError("refill crashed")

    result = pour_step.store_refilled_fill(pcb, fill=broken)
    assert result["ok"] is False and "refill crashed" in result["reason"]
    assert pcb.read_bytes() == original


def test_a_zone_the_saved_refill_leaves_empty_is_stored_ok(tmp_path: Path) -> None:
    """Issue 435: nothing stored and nothing after a refill that saved matches."""
    pcb = _outline_only(tmp_path)

    def empty_refill(path, *_a, **_k):
        write_layer.save(zone_refill.without_fill(write_layer.load(path)), path)

    assert pour_step.store_refilled_fill(pcb, fill=empty_refill)["ok"] is True


def test_a_refill_that_saves_nothing_is_not_stored(tmp_path: Path) -> None:
    """Issue 435 / 332: an unchanged scratch copy is no proof the refill ran."""
    pcb = _outline_only(tmp_path)
    original = pcb.read_bytes()
    result = pour_step.store_refilled_fill(pcb, fill=lambda *_a, **_k: None)
    assert result["ok"] is False, result
    assert pcb.read_bytes() == original


def _router(status="ok"):
    return lambda board, params, timeout_s, log: {"status": status, "cause": None, "facts": {"x": 1}}


def test_the_backend_stores_the_fill_after_an_ok_route(tmp_path: Path) -> None:
    from boardproof import rung_backends

    board = tmp_path  # only its existence is read
    seen = []
    run = rung_backends.with_stored_fill(_router(), store=lambda b: seen.append(b) or {"ok": True})
    outcome = run(board, {}, 1.0, tmp_path / "log")
    assert seen == [board] and outcome["status"] == "ok" and outcome["facts"]["x"] == 1


def test_a_failed_store_fails_the_attempt_and_a_failed_route_is_not_stored(tmp_path: Path) -> None:
    from boardproof import rung_backends

    board = tmp_path  # only its existence is read
    bad = rung_backends.with_stored_fill(_router(), store=lambda b: {"ok": False, "code": "write_not_verified"})
    outcome = bad(board, {}, 1.0, tmp_path / "log")
    assert outcome["status"] == "failure" and outcome["cause"] == "fill-not-stored"
    assert outcome["facts"]["fill_store"]["code"] == "write_not_verified"
    seen = []
    skipped = rung_backends.with_stored_fill(_router("timeout"), store=lambda b: seen.append(b) or {"ok": True})
    assert skipped(board, {}, 1.0, tmp_path / "log")["status"] == "timeout" and seen == []


def test_refill_and_save_passes_refill_and_save_board_and_run_drc_never_saves(monkeypatch) -> None:
    """Issue 332: --save-board saves nothing without --refill-zones, so both are pinned together."""
    seen: list[tuple] = []
    monkeypatch.setattr(kicad_cli, "_run_report", lambda *_a, extra_args=(), **_k: seen.append(tuple(extra_args)) or {})
    kicad_cli.refill_and_save("x.kicad_pcb", compare_only=True)  # no such board: the flags only (issue 480)
    kicad_cli.run_drc("x.kicad_pcb", refill_zones=True)
    assert "--refill-zones" in seen[0] and "--save-board" in seen[0]
    assert "--save-board" not in seen[1]
