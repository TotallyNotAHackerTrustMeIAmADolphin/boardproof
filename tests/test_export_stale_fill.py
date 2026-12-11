"""Issue 320: export_manufacturing_package refuses a stale or uncheckable stored zone fill.

Fixture: a ``tmp_path`` copy of ``zone_obstacle``; the stale board has its zone outline moved through
the write layer after the fill (the copper geometry changed, the stored fill did not), as in
tests/test_verify_board_stale_fill.py. The comparison and the refill are verify_board's (real kicad-cli)."""

from __future__ import annotations

from pathlib import Path

from boardproof import write_layer
from boardproof.toolsets import manufacturing as mf
from tests._fixture_copy import copy_fixture

OBSTACLE = Path(__file__).parent / "fixtures" / "zone_obstacle"


def _board(tmp_path: Path) -> Path:
    copy_fixture(OBSTACLE, tmp_path / "board")
    return next((tmp_path / "board").glob("*.kicad_pcb"))


def _move_outline(pcb: Path, dx: float) -> None:
    root = write_layer.load(pcb)
    for zone in root.find_all("zone"):
        for xy in zone.find("polygon").find("pts").find_all("xy"):
            write_layer.set_number(xy, 0, float(xy.children[0].value) + dx)
    write_layer.save(root, pcb)


def test_a_board_changed_after_the_fill_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    _move_outline(pcb, 1.0)
    out = tmp_path / "out"
    result = mf.export_manufacturing_package(pcb, out)
    assert result["status"] == "refused"
    assert "stale" in result["reason"] and "propose_zone_refill" in result["reason"]
    assert [z["comparison"] for z in result["stale_zones"]] == ["stale"]
    assert result["stale_zones"][0]["net"]
    assert not out.exists()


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


def test_a_zone_with_no_stored_fill_is_refused(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    root = write_layer.load(pcb)
    for zone in root.find_all("zone"):
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_polygon"]
    write_layer.save(root, pcb)
    out = tmp_path / "out"
    result = mf.export_manufacturing_package(pcb, out)
    assert result["status"] == "refused"
    assert "partly_compared" in result["reason"]
    assert [z["comparison"] for z in result["stale_zones"]] == ["none"]
    assert not out.exists()


def test_a_kicad10_saved_board_names_its_teardrops_by_the_attr_token(kicad_demos_dir, tmp_path: Path) -> None:
    """KiCad 10 saves teardrop zones with no name and no uuid; only ``(attr (teardrop ...))`` marks them."""
    from boardproof import verify_board as gate
    from tests._kicad_oracle import copy_board

    pcb = copy_board(kicad_demos_dir, "royalblue54L_feather/RoyalBlue54L-Feather.kicad_pcb", tmp_path / "b")
    gate.kicad_refill_in_place(pcb)  # a KiCad 10 save of the copy: refilled, teardrops lose name and uuid
    zones = gate.stored_fill_report(pcb)["zones"]
    tear = [z for z in zones if z.get("teardrop")]
    assert tear and all(not z["name"] and not z["uuid"] for z in tear)
    reason = mf._unconfirmed_fill(pcb)["reason"]
    assert f"{len(tear)} teardrop zones cannot be compared yet (issue 445)" in reason
    assert "propose_zone_refill" not in reason, reason


def _zone(name: str, comparison: str) -> dict:
    return {"name": name, "uuid": name, "net": "GND", "comparison": comparison, "differences": ["d"],
            "teardrop": name.startswith("$teardrop")}


def _fake_report(monkeypatch, zones: list[dict], status: str) -> None:
    from boardproof import verify_board as gate

    monkeypatch.setattr(gate, "stored_fill_report", lambda _p: {"zones": zones})
    monkeypatch.setattr(gate, "stored_fill_comparison", lambda _p, _r, _f: {"status": status, "reason": None})


def test_teardrop_zones_are_named_as_the_cause_without_a_refill_hint(monkeypatch) -> None:
    _fake_report(monkeypatch, [_zone("$teardrop_padvia$", "not_compared")] * 2, "partly_compared")
    reason = mf._unconfirmed_fill(Path("x.kicad_pcb"))["reason"]
    assert "2 teardrop zones cannot be compared yet (issue 445)" in reason
    assert "boards with teardrops are refused until then" in reason
    assert "propose_zone_refill" not in reason


def test_stale_zones_keep_the_refill_hint_beside_teardrops_and_the_list_is_capped(monkeypatch) -> None:
    zones = [_zone(f"z{i}", "stale") for i in range(7)] + [_zone("$teardrop_padvia$", "not_compared")]
    _fake_report(monkeypatch, zones, "stale")
    result = mf._unconfirmed_fill(Path("x.kicad_pcb"))
    reason = result["reason"]
    assert "propose_zone_refill" in reason and "1 teardrop zones cannot be compared yet" in reason
    assert "zone z4 " in reason and "zone z5 " not in reason and "and 2 more" in reason
    assert len(result["stale_zones"]) == 8
