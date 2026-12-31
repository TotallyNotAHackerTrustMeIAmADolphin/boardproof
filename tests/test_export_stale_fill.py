"""Issue 320: export_manufacturing_package refuses a stale or uncheckable stored zone fill.

Fixture: a ``tmp_path`` copy of ``zone_obstacle``; the stale board has its zone outline moved through
the write layer after the fill (the copper geometry changed, the stored fill did not), as in
tests/test_verify_board_stale_fill.py. The comparison and the refill are verify_board's (real kicad-cli)."""

from __future__ import annotations

from pathlib import Path

from boardproof import write_layer
from boardproof.toolsets import manufacturing as mf
from tests import test_zone_refill_teardrops as teardrops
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


def _teardrop_board(tmp_path: Path) -> Path:
    """A small board saved by KiCad 10: refilled, its teardrops without a name and a uuid (issue 650: not a demo of 25 s per case)."""
    return teardrops._board(tmp_path, uuids=False)


def test_a_kicad10_saved_board_with_fresh_teardrops_compares_and_exports(tmp_path: Path) -> None:
    """Issue 445: teardrop zones (no uuid, no name) are matched by type, layers, net and outline."""
    from boardproof import verify_board as gate

    pcb = _teardrop_board(tmp_path)
    report = gate.stored_fill_report(pcb)
    tear = [z for z in report["zones"] if z.get("teardrop")]
    assert tear and all(not z["name"] and not z["uuid"] for z in tear)
    summary = gate.stored_fill_comparison(pcb, report, gate.kicad_refill_in_place)
    assert summary["status"] == "matches", [z for z in report["zones"] if z["comparison"] != "matches"][:3]
    assert mf._unconfirmed_fill(pcb) is None


def test_a_teardrop_missing_from_the_file_makes_the_fill_stale(tmp_path: Path) -> None:
    """The refill regenerates teardrops (FillAllZones), so one the file lacks is a stale fill."""
    pcb = _teardrop_board(tmp_path)
    root = write_layer.load(pcb)
    first = next(c for c in root.children if c.name == "zone" and any(
        a.find("teardrop") is not None for a in c.find_all("attr")))
    root.children.remove(first)
    write_layer.save(root, pcb)
    result = mf._unconfirmed_fill(pcb)
    assert result is not None and "stale" in result["reason"]
    assert any(z["teardrop"] and z["comparison"] == "stale" for z in result["stale_zones"])


def test_a_moved_teardrop_outline_makes_the_fill_stale(tmp_path: Path) -> None:
    pcb = _teardrop_board(tmp_path)
    root = write_layer.load(pcb)
    first = next(c for c in root.children if c.name == "zone" and any(
        a.find("teardrop") is not None for a in c.find_all("attr")))
    for xy in first.find("polygon").find("pts").find_all("xy"):
        write_layer.set_number(xy, 0, float(xy.children[0].value) + 0.5)
    write_layer.save(root, pcb)
    result = mf._unconfirmed_fill(pcb)
    assert result is not None and "stale" in result["reason"]
    assert sum(z["teardrop"] and z["comparison"] == "stale" for z in result["stale_zones"]) >= 1


def test_a_refill_that_saves_nothing_proves_no_teardrop(tmp_path: Path) -> None:
    """Issue 909: an unsaved copy equals the stored fill, for a teardrop (no uuid) as for any zone (issue 436)."""
    from boardproof import verify_board as gate

    pcb = _teardrop_board(tmp_path)
    report = gate.stored_fill_report(pcb)
    summary = gate.stored_fill_comparison(pcb, report, lambda _path: None)
    tear = [z for z in report["zones"] if z.get("teardrop")]
    assert tear and all(z["filled_layers"] for z in tear)
    assert {(z["comparison"], *z["differences"]) for z in tear} == {("not_compared", "the refill saved nothing (no proof it ran)")}
    assert summary["status"] == "partly_compared", summary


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


def _first_teardrop(root):
    return next(c for c in root.children if c.name == "zone" and any(
        a.find("teardrop") is not None for a in c.find_all("attr")))


def test_a_teardrop_fill_shifted_under_an_unchanged_outline_is_stale(tmp_path: Path) -> None:
    """The matched teardrop's fill is compared, not just its outline (review of 2a4da06, BLOCKS 1)."""
    pcb = _teardrop_board(tmp_path)
    root = write_layer.load(pcb)
    for fp in _first_teardrop(root).find_all("filled_polygon"):
        for xy in fp.find("pts").find_all("xy"):
            write_layer.set_number(xy, 0, float(xy.children[0].value) + 0.2)
    write_layer.save(root, pcb)
    result = mf._unconfirmed_fill(pcb)
    assert result is not None and "stale" in result["reason"]
    assert any(z["teardrop"] and z["comparison"] == "stale" for z in result["stale_zones"])


def test_legacy_teardrops_are_not_compared(tmp_path: Path) -> None:
    """KiCad does not regenerate legacy teardrops on a refill (UpdateTeardrops returns early)."""
    pcb = _teardrop_board(tmp_path)
    root = write_layer.load(pcb)
    flag = root.find("general").find("legacy_teardrops")
    flag.children[0].value = "yes"
    write_layer.save(root, pcb)
    result = mf._unconfirmed_fill(pcb)
    assert result is not None
    tear = [z for z in result["stale_zones"] if z["teardrop"]]
    assert tear and all(z["comparison"] == "not_compared" for z in tear)
    assert all("legacy teardrops" in z["differences"][0] for z in tear)


def test_an_old_board_version_counts_as_legacy_teardrops_despite_the_flag(tmp_path: Path) -> None:
    """KiCad's parser treats a version below 20230517 as legacy teardrops whatever the flag says."""
    from boardproof import verify_board as gate

    pcb = _teardrop_board(tmp_path)
    root = write_layer.load(pcb)
    assert str(root.find("general").find("legacy_teardrops").values[0]) == "no"
    write_layer.set_number(root.find("version"), 0, 20230516)
    assert gate._legacy_teardrops(root)
