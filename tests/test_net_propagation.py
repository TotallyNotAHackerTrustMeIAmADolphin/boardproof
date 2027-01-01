"""Copper whose written net differs from KiCad's propagated net (issue 332).

Cases V1-V3 of docs/research-drc-vanished-short.md, on the small board ``verify_pass_base`` since issue 650 (the
tiny_tapeout demo gave the same answers at about 50 s per case). Its outline starts at (136, 77.5): add_traces
takes board-local mm.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from tests._fixture_copy import copy_fixture
from boardproof import net_propagation, raw_geometry, verify_board, write_layer
from boardproof.toolsets import routing as routing_toolset

OX, OY = 136.0, 77.5
FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
BASE = Path(__file__).parent / "fixtures" / "verify_pass_base" / "verify_pass_base.kicad_pcb"


def _local(x: float, y: float) -> list[float]:
    return [round(x - OX, 6), round(y - OY, 6)]


# V1: a VCC track that touches only the LED_ANODE track and ends in the open. V2, V3: a track from pad R1.1 (VCC) to
# pad R1.2 (LED_ANODE), which KiCad cannot give to one net.
V1 = {"start": _local(152, 85.5), "end": _local(152, 83), "width_mm": 0.2, "layer": "F.Cu", "net": "VCC"}
V2 = {"start": _local(147.5, 85.5), "end": _local(149.5, 85.5), "width_mm": 0.2, "layer": "F.Cu", "net": "VCC"}
V3 = {**V2, "net": "GND"}


@pytest.fixture
def small_board(tmp_path):
    copy_fixture(BASE.parent, tmp_path / "board")
    return tmp_path / "board" / BASE.name


def _add_traces():
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["add_traces"]  # type: ignore[attr-defined]


def _segments(path: Path) -> dict[str, str]:
    root = write_layer.load(path)
    table = raw_geometry.net_table(root)
    return {str(n.find("uuid").values[0]): raw_geometry.net_name(n, table)
            for n in root.children if n.name == "segment"}


def test_v1_add_traces_is_incomplete_naming_uuid_and_both_nets(small_board):
    before = _segments(small_board)
    result = _add_traces()(str(small_board), [V1])
    new = {u: n for u, n in _segments(small_board).items() if u not in before}
    assert list(new.values()) == ["VCC"]  # (d) the file keeps the written net: KiCad never saved it
    (uuid,) = new
    assert result["status"] == "incomplete"
    assert result["added"] == 1
    assert uuid in result["reason"] and "VCC" in result["reason"] and "LED_ANODE" in result["reason"]
    assert result["net_differences"] == [
        {"uuid": uuid, "kind": "segment", "written_net": "VCC", "kicad_net": "LED_ANODE",
         "reason": result["net_differences"][0]["reason"]}
    ]

    graded = verify_board.verify_board(small_board, parity="required")
    assert graded["verdict"] == "FAIL"
    assert [d["uuid"] for d in graded["net_differences"]] == [uuid]
    assert graded["net_differences"][0]["kicad_net"] == "LED_ANODE"


@pytest.mark.parametrize("spec", [V2, V3], ids=["V2", "V3"])
def test_v2_v3_keep_their_net_and_the_short(small_board, spec):
    result = _add_traces()(str(small_board), [spec], detail=True)
    assert result["status"] == "incomplete" and result["added"] == 1, result  # the short is named at once (issue 894)
    assert any(h["touches"] for rows in result["copper_hits"].values() for h in rows), result
    graded = verify_board.verify_board(small_board, parity="required")
    assert graded["net_differences"] == []
    assert any(v.get("type") == "shorting_items" for v in graded["violations"])


def test_clean_board_has_no_difference_and_is_not_saved(small_board):
    before = small_board.read_bytes()
    graded = verify_board.verify_board(small_board, parity="required")
    assert graded["net_differences"] == []
    assert small_board.read_bytes() == before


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


def test_a_net_difference_alone_makes_verify_board_fail(tmp_path, monkeypatch):
    pcb = _base(tmp_path)
    uid = str(_first_segment(write_layer.load(pcb)).find("uuid").values[0])
    _stub_kicad(monkeypatch, lambda root: write_layer.set_string(_first_segment(root).find("net"), 0, "OTHER"))
    graded = _graded(pcb)
    assert graded["unconnected"] == [] and graded["violations"] == []
    assert [d["uuid"] for d in graded["net_differences"]] == [uid]
    assert graded["verdict"] == "FAIL"


def test_stubbed_clean_board_passes_with_the_check_done(tmp_path, monkeypatch):
    pcb = _base(tmp_path)
    _stub_kicad(monkeypatch, lambda root: None)
    graded = _graded(pcb)
    assert graded["net_propagation_checked"] is True
    assert graded["net_differences"] == [] and graded["verdict"] == "PASS", graded["incomplete_reasons"]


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
