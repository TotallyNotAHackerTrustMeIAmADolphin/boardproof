"""Audit of what every edit goes through (issue 857): no call loses work that is not its own, and a
put-back that fails is named.

Projects are built through the tools on ``tmp_path``; the second writer and the failures are
injected at the write layer's own seams.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests import _kicad_faults as faults


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _project(tmp_path: Path) -> Path:
    """A root sheet with R1, as the tools make it."""
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    added = _tools()["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"}])
    assert added["status"] == "ok", added
    return sch


def test_a_file_that_happens_to_have_the_temporary_name_of_a_sheet_survives(tmp_path):
    sch = _project(tmp_path)
    other = sch.with_name(sch.name + ".utf8.tmp")  # another server process writing this sheet used this very name
    other.touch()
    result = _tools()["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 46.99, "text": "X", "snap": False}])
    assert result["status"] == "ok", result
    assert other.is_file() and other.stat().st_size == 0


# --------------------------------------------------------------------------- the put-back of a multi-sheet write


_PIN = {"name": "SER", "direction": "input"}


def _two_sheets(tmp_path: Path) -> tuple[Path, Path]:
    """The root and a sheet ``a`` it references with one sheet pin."""
    sch = _project(tmp_path)
    tools = _tools()
    assert tools["create_sheets"](str(sch), [{"file": "a.kicad_sch"}])["status"] == "ok"
    added = tools["add_sheet_symbols"](str(sch), [{"file": "a.kicad_sch", "name": "A", "x": 101.6, "y": 30.48, "pins": [_PIN]}])
    assert added["status"] == "ok", added
    return sch, sch.with_name("a.kicad_sch")


def _title_block(sch: Path) -> dict:
    return _tools()["set_title_block"](str(sch), [{"title": "NEW"}, {"sheet": "a.kicad_sch", "title": "NEW"}])


def _paper(sch: Path) -> dict:
    return _tools()["set_paper"](str(sch), [{"size": "A3"}, {"sheet": "a.kicad_sch", "size": "A3"}])


def _pins(sch: Path) -> dict:
    return _tools()["add_sheet_pins"](str(sch), [{"sheet": "A", "pins": [{"name": "Q", "direction": "input", "side": "right"}]}])


def _symbols(sch: Path) -> dict:
    assert _tools()["create_sheets"](str(sch), [{"file": "b.kicad_sch"}])["status"] == "ok"
    return _tools()["add_sheet_symbols"](str(sch), [{"file": "b.kicad_sch", "name": "B", "x": 101.6, "y": 76.2, "pins": [_PIN]}])


_MULTI = {"set_title_block": _title_block, "set_paper": _paper, "add_sheet_pins": _pins, "add_sheet_symbols": _symbols}


def _fail_the_second_sheet(monkeypatch, folder: Path, *, put_back_fails: bool) -> list[Path]:
    """The second save into the project raises; with ``put_back_fails`` every later write there too.
    Returns the files saved before the failure."""
    real_save, real_bytes = write_layer.save, write_layer.save_bytes
    saved: list[Path] = []
    failed: list[bool] = []

    def refuse(path):
        raise write_layer.WriteLayerError("parse_check_failed", "forced for the test", file=str(path))

    def save(root, path, **kw):
        if Path(path).parent != folder or (failed and not put_back_fails):
            return real_save(root, path, **kw)
        if failed or saved:
            failed.append(True)
            refuse(path)
        saved.append(Path(path))
        return real_save(root, path, **kw)

    def save_bytes(data, path, **kw):
        if Path(path).parent == folder and failed and put_back_fails:
            refuse(path)
        return real_bytes(data, path, **kw)

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "save_bytes", save_bytes)
    return saved


def _with_crlf(sheet: Path) -> bytes:
    """The sheet as KiCad on Windows leaves it, so that a put-back through ``save`` shows."""
    faults.rewrite_bytes(sheet, lambda data: data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    return sheet.read_bytes()


@pytest.mark.parametrize("tool", _MULTI)
def test_a_put_back_that_fails_is_named(tool, tmp_path, monkeypatch):
    sch, _ = _two_sheets(tmp_path)
    if tool == "add_sheet_symbols":
        assert _tools()["create_sheets"](str(sch), [{"file": "b.kicad_sch"}])["status"] == "ok"
        call = lambda: _tools()["add_sheet_symbols"](str(sch), [{"file": "b.kicad_sch", "name": "B", "x": 101.6, "y": 76.2, "pins": [_PIN]}])
    else:
        call = lambda: _MULTI[tool](sch)
    saved = _fail_the_second_sheet(monkeypatch, sch.parent, put_back_fails=True)
    result = call()
    assert result["ok"] is False and result["code"] == "restore_failed", result
    assert result["written"] is True and result["restore_failed"] == [saved[0].name], result
    assert saved[0].name in result["reason"]


@pytest.mark.parametrize("tool", _MULTI)
def test_a_put_back_gives_the_bytes_that_were_there(tool, tmp_path, monkeypatch):
    sch, child = _two_sheets(tmp_path)
    if tool == "add_sheet_symbols":
        assert _tools()["create_sheets"](str(sch), [{"file": "b.kicad_sch"}])["status"] == "ok"
        call = lambda: _tools()["add_sheet_symbols"](str(sch), [{"file": "b.kicad_sch", "name": "B", "x": 101.6, "y": 76.2, "pins": [_PIN]}])
    else:
        call = lambda: _MULTI[tool](sch)
    before = {sheet: _with_crlf(sheet) for sheet in sorted(sch.parent.glob("*.kicad_sch"))}
    saved = _fail_the_second_sheet(monkeypatch, sch.parent, put_back_fails=False)
    result = call()
    assert saved and result["ok"] is False and result["code"] == "parse_check_failed", result
    assert {sheet: sheet.read_bytes() for sheet in before} == before


@pytest.mark.parametrize("put_back_fails", [False, True])
def test_a_sheet_that_does_not_read_back_after_the_save_is_put_back(put_back_fails, tmp_path, monkeypatch):
    sch, child = _two_sheets(tmp_path)
    before = {sheet: sheet.read_bytes() for sheet in (sch, child)}
    real_load, real_save, real_bytes = write_layer.load, write_layer.save, write_layer.save_bytes
    saved: list[Path] = []

    def save(root, path, **kw):
        real_save(root, path, **kw)
        if Path(path).parent == sch.parent:
            saved.append(Path(path))

    def load(path):
        root = real_load(path)
        if Path(path) in saved and Path(path).name == sch.name:
            root.children.pop()
        return root

    def save_bytes(data, path, **kw):
        if put_back_fails and Path(path).parent == sch.parent:
            raise write_layer.WriteLayerError("parse_check_failed", "forced for the test")
        return real_bytes(data, path, **kw)

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "load", load)
    monkeypatch.setattr(write_layer, "save_bytes", save_bytes)
    result = _pins(sch)
    monkeypatch.undo()
    if put_back_fails:
        assert result["code"] == "restore_failed" and sorted(result["restore_failed"]) == ["a.kicad_sch", "demo.kicad_sch"], result
    else:
        assert result["code"] == "write_not_verified", result
        assert {sheet: sheet.read_bytes() for sheet in before} == before
