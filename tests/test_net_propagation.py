"""Copper whose written net differs from KiCad's propagated net (issue 332).

Cases V1-V3 of docs/research-drc-vanished-short.md on a scratch copy of the tiny_tapeout demo,
whose write-layer frame offset is (56.5, 53.5) (issue 300 O2): add_traces takes board-local mm.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from tests._fixture_copy import copy_fixture
from boardproof import net_propagation, verify_board, write_layer
from boardproof.toolsets import routing as routing_toolset

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"


def _add_traces():
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["add_traces"]  # type: ignore[attr-defined]


def test_check_written_never_saves_the_users_board(tmp_path):
    pcb = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    before = pcb.read_bytes()
    ids = set(net_propagation.copper_nets(write_layer.load(pcb))) or {"none"}
    assert net_propagation.check_written(pcb, ids, save=lambda copy: None)["ok"] is True
    assert pcb.read_bytes() == before


def test_check_written_fails_closed_when_kicad_cannot_run(tmp_path):
    pcb = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, pcb)

    def broken(copy):
        raise OSError("no kicad-cli")

    result = net_propagation.check_written(pcb, {"x"}, save=broken)
    assert result["ok"] is False and "could not be checked" in result["reason"]


# --- review of c6eb84b: synthetic trees (parsed, never written to a KiCad file) ---------------


def _tree(*items: str):
    return parse_string("(kicad_pcb " + " ".join(items) + ")")


def _seg(uid: str, net: str, key: str = "uuid") -> str:
    return f'(segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net "{net}") ({key} "{uid}"))'


def _via(uid: str, net: str | None) -> str:
    net_part = "" if net is None else f' (net "{net}")'
    return f'(via (at 0 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu"){net_part} (uuid "{uid}"))'


def test_an_item_missing_from_the_saved_copy_is_a_difference():
    (diff,) = net_propagation.differences(_tree(_seg("a", "VBUS")), _tree())
    assert diff["uuid"] == "a" and diff["written_net"] == "VBUS" and diff["kicad_net"] is None


def test_a_tstamp_id_is_compared():
    (diff,) = net_propagation.differences(_tree(_seg("t", "VBUS", "tstamp")), _tree(_seg("t", "GND", "tstamp")))
    assert (diff["uuid"], diff["kicad_net"]) == ("t", "GND")


def test_a_repeated_uuid_is_refused():
    with pytest.raises(ValueError, match="used twice"):
        net_propagation.differences(_tree(_seg("d", "VBUS"), _seg("d", "GND")), _tree(_seg("d", "GND")))


def test_a_netless_item_kicad_puts_on_a_net_is_information_only():
    diffs, assigned = net_propagation.compare(_tree(_via("v", None), _seg("s", "VBUS")),
                                              _tree(_via("v", "GND"), _seg("s", "HK_CSB")))
    assert assigned == [{"uuid": "v", "kind": "via", "kicad_net": "GND"}]
    assert [(d["uuid"], d["written_net"], d["kicad_net"]) for d in diffs] == [("s", "VBUS", "HK_CSB")]


def _clean_report() -> dict:
    return {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


BASE = Path(__file__).parent / "fixtures" / "verify_pass_base" / "verify_pass_base.kicad_pcb"


def _stub_kicad(monkeypatch, saved_change):
    """Every kicad-cli DRC clean; the saving run applies ``saved_change`` to its scratch copy."""
    from boardproof import kicad_cli

    def fake_drc(path, **kwargs):
        return _clean_report()

    def fake_save(path, timeout=None, *, schematic_parity=False, compare_only=False):
        root = write_layer.load(path)
        saved_change(root)
        write_layer.save(root, path)
        return _clean_report()

    monkeypatch.setattr(kicad_cli, "run_drc", fake_drc)
    monkeypatch.setattr(kicad_cli, "refill_and_save", fake_save)


def _base(tmp_path: Path) -> Path:
    copy_fixture(BASE.parent, tmp_path / "b")
    return tmp_path / "b" / BASE.name


def _first_segment(root):
    return next(n for n in root.children if n.name == "segment")


def _graded(pcb: Path) -> dict:
    baseline = verify_board.snapshot_rules(pcb, drc=lambda p, **k: _clean_report())
    return verify_board.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline=baseline)


def test_no_saved_copy_with_the_real_drc_is_never_a_pass(tmp_path, monkeypatch):
    pcb = _base(tmp_path)
    _stub_kicad(monkeypatch, lambda root: None)
    from boardproof import kicad_cli

    def broken_save(path, timeout=None, *, schematic_parity=False, compare_only=False):
        raise kicad_cli.KicadCliError("save failed")

    monkeypatch.setattr(kicad_cli, "refill_and_save", broken_save)
    graded = _graded(pcb)
    assert graded["net_propagation_checked"] is False
    assert any("propagated nets were not compared" in r for r in graded["incomplete_reasons"])
    assert graded["verdict"] != "PASS"


def test_an_unreadable_saved_copy_is_unchecked_and_incomplete(tmp_path, monkeypatch):
    pcb = _base(tmp_path)
    _stub_kicad(monkeypatch, lambda root: None)
    monkeypatch.setattr(verify_board, "_load_or_error", lambda path: ValueError("unreadable"))
    graded = _graded(pcb)
    assert graded["net_propagation_checked"] is False
    assert any("could not be compared" in r for r in graded["incomplete_reasons"])
    assert graded["verdict"] == "INCOMPLETE"


def test_a_comparison_that_raises_is_unchecked_and_never_a_pass(tmp_path, monkeypatch):
    pcb = _base(tmp_path)
    root = write_layer.load(pcb)
    first, second = [n for n in root.children if n.name == "segment"][:2]
    write_layer.set_string(second.find("uuid"), 0, str(first.find("uuid").values[0]))
    write_layer.save(root, pcb)  # the base board now holds two segments with one uuid
    _stub_kicad(monkeypatch, lambda saved_root: None)
    graded = _graded(pcb)
    assert graded["net_propagation_checked"] is False
    assert any("used twice" in r for r in graded["incomplete_reasons"])
    assert graded["verdict"] != "PASS"


def test_add_traces_reports_a_difference_from_the_check(tmp_path, monkeypatch):
    pcb = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    monkeypatch.setattr(net_propagation, "check_written", lambda path, ids: {
        "ok": False, "reason": "net differs", "net_differences": [{"uuid": sorted(ids)[0]}]})
    result = _add_traces()(str(pcb), [{"start": [5.0, 8.73], "end": [10.0, 8.73], "net": "VCC"}])
    assert result["status"] == "incomplete" and result["net_differences"]
