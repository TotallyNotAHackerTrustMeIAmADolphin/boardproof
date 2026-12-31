"""Audit of what every edit goes through (issue 857): no call loses work that is not its own, and a
put-back that fails is named.

Projects are built through the tools on ``tmp_path``; the second writer and the failures are
injected at the write layer's own seams.
"""

from __future__ import annotations

import asyncio
import contextvars
import errno
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from kicad_tools.library.footprint import Footprint
from mcp import Client
from mcp.server.mcpserver import MCPServer

from boardproof import apply_revision, assembly_variants, checkpoint, kicad_cli, outside_changes, property_rename, sheet_authoring, sheet_tree, write_layer
from boardproof.server import build_server
from boardproof.sourcing import asset_fetch
from boardproof.sourcing.footprint_gen import generate_footprint
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests import _kicad_faults as faults
from tests import rename_fixture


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
    return _tools()["add_sheet_symbols"](str(sch), [{"file": "b.kicad_sch", "name": "B", "x": 101.6, "y": 76.2, "pins": [_PIN]}])


_MULTI = {"set_title_block": _title_block, "set_paper": _paper, "add_sheet_pins": _pins, "add_sheet_symbols": _symbols}


def _ready(tool: str, tmp_path: Path) -> Path:
    """The root of ``_two_sheets``, with the unreferenced sheet ``b`` that add_sheet_symbols inserts."""
    sch, _ = _two_sheets(tmp_path)
    if tool == "add_sheet_symbols":
        assert _tools()["create_sheets"](str(sch), [{"file": "b.kicad_sch"}])["status"] == "ok"
    return sch


def _fail_the_second_sheet(monkeypatch, folder: Path, *, put_back_fails: bool) -> list[Path]:
    """The second save into the project raises; with ``put_back_fails`` every later write there too.
    Returns the files saved before the failure."""
    real_save, real_bytes = write_layer.save, write_layer.restore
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

    def restore(data, path):
        if Path(path).parent == folder and failed and put_back_fails:
            refuse(path)
        return real_bytes(data, path)

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "restore", restore)
    return saved


def _with_crlf(sheet: Path) -> bytes:
    """The sheet as KiCad on Windows leaves it, so that a put-back through ``save`` shows."""
    faults.rewrite_bytes(sheet, lambda data: data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    return sheet.read_bytes()


@pytest.mark.parametrize("tool", _MULTI)
def test_a_put_back_that_fails_is_named(tool, tmp_path, monkeypatch):
    sch = _ready(tool, tmp_path)
    saved = _fail_the_second_sheet(monkeypatch, sch.parent, put_back_fails=True)
    result = _MULTI[tool](sch)
    assert result["ok"] is False and result["code"] == "restore_failed", result
    assert result["written"] is True and result["restore_failed"] == [saved[0].name], result
    assert saved[0].name in result["reason"]


@pytest.mark.parametrize("tool", _MULTI)
def test_a_put_back_gives_the_bytes_that_were_there(tool, tmp_path, monkeypatch):
    sch = _ready(tool, tmp_path)
    before = {sheet: _with_crlf(sheet) for sheet in sorted(sch.parent.glob("*.kicad_sch"))}
    saved = _fail_the_second_sheet(monkeypatch, sch.parent, put_back_fails=False)
    result = _MULTI[tool](sch)
    assert saved and result["ok"] is False and result["code"] == "parse_check_failed", result
    assert {sheet: sheet.read_bytes() for sheet in before} == before


@pytest.mark.parametrize("put_back_fails", [False, True])
def test_a_sheet_that_does_not_read_back_after_the_save_is_put_back(put_back_fails, tmp_path, monkeypatch):
    sch, child = _two_sheets(tmp_path)
    before = {sheet: sheet.read_bytes() for sheet in (sch, child)}
    real_load, real_save, real_bytes = write_layer.load, write_layer.save, write_layer.restore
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

    def restore(data, path):
        if put_back_fails and Path(path).parent == sch.parent:
            raise write_layer.WriteLayerError("parse_check_failed", "forced for the test")
        return real_bytes(data, path)

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "load", load)
    monkeypatch.setattr(write_layer, "restore", restore)
    result = _pins(sch)
    monkeypatch.undo()
    if put_back_fails:
        assert result["code"] == "restore_failed" and sorted(result["restore_failed"]) == ["a.kicad_sch", "demo.kicad_sch"], result
    else:
        assert result["code"] == "write_not_verified", result
        assert {sheet: sheet.read_bytes() for sheet in before} == before


# --------------------------------------------------------------------------- a change from outside during the call


def _add_text(path: Path, text: str) -> None:
    """Another writer: a further text on a sheet or board, saved while the tool call is working."""
    root = write_layer.load(path)
    layer = ' (layer "F.SilkS")' if root.name == "kicad_pcb" else ""
    root.children.append(write_layer.parse_string(
        f'(gr_text "{text}" (at 10 10 0){layer} (uuid "{text:0<8.8}-1111-1111-1111-111111111111") (effects (font (size 1 1))))'
        if layer else f'(text "{text}" (at 10 10 0) (uuid "{text:0<8.8}-1111-1111-1111-111111111111"))'))
    write_layer.save(root, path)


def _other_writer_during_the_parse_check(monkeypatch, target: Path) -> None:
    real = write_layer.parse_check

    def parse_check(written, kind, **kw):
        if Path(kw.get("target") or written) == target:
            monkeypatch.setattr(write_layer, "parse_check", real)
            contextvars.Context().run(_add_text, target, "abcdabcd")  # another process: none of this call's context
        return real(written, kind, **kw)

    monkeypatch.setattr(write_layer, "parse_check", parse_check)


def test_a_sheet_changed_by_another_writer_during_a_server_call_is_not_replaced(tmp_path, monkeypatch):
    sch = _project(tmp_path)
    _other_writer_during_the_parse_check(monkeypatch, sch)

    async def call() -> dict:
        async with Client(build_server()) as client:
            await client.call_tool("load_toolset", {"name": "schematic"})
            result = await client.call_tool("set_title_block", {"sch_path": str(sch), "items": [{"title": "MINE"}]})
            return result.structured_content or json.loads(result.content[0].text)

    result = asyncio.run(call())
    assert result["ok"] is False and result["code"] == "file_changed_meanwhile", result
    assert "demo.kicad_sch" in result["reason"] and "again" in result["reason"], result
    text = sch.read_text(encoding="utf-8")
    assert "abcdabcd" in text and "MINE" not in text


def test_a_board_changed_while_a_revision_is_applied_is_not_replaced(tmp_path, monkeypatch):
    pcb = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["pcb_path"])

    def write(tmp: Path):
        _add_text(checkpoint.copy_project(pcb, tmp), "revision")

    revision = tmp_path / "rev"
    built = checkpoint.build_revision(revision, source_pcb=pcb, write=write, verify=lambda t, s: {}, success="ok", before_verified="no")
    assert built["status"] == "ok", built
    with outside_changes.tool_call(lambda: []):
        token = apply_revision.propose_apply_revision(pcb, revision / pcb.name)["revision_token"]
    _other_writer_during_the_parse_check(monkeypatch, pcb)
    with outside_changes.tool_call(lambda: []):
        result = apply_revision.confirm_apply_revision(pcb, token)
    assert result["ok"] is False and result["code"] == "file_changed_meanwhile", result
    assert "abcdabcd" in pcb.read_text(encoding="utf-8")


def test_fix_annotation_does_not_write_over_a_sheet_changed_during_the_call(tmp_path, monkeypatch):
    sch = _project(tmp_path)
    assert _tools()["add_symbols"](str(sch), [{"lib_id": "power:GND", "x": 76.2, "y": 76.2, "ref": "#PWR01"}])["status"] == "ok"
    root = write_layer.load(sch)
    _unannotate(root)
    write_layer.save(root, sch)
    real = schematic_toolset._fix_annotation_plan

    def plan(*args, **kw):
        contextvars.Context().run(_add_text, sch, "abcdabcd")
        return real(*args, **kw)

    monkeypatch.setattr(schematic_toolset, "_fix_annotation_plan", plan)
    with outside_changes.tool_call(lambda: []):
        result = _tools()["fix_annotation"](str(sch))
    assert result.get("code") == "file_changed_meanwhile", result
    assert "abcdabcd" in sch.read_text(encoding="utf-8")


def _unannotate(root) -> None:
    """Every ``#PWR`` reference of the sheet becomes ``#PWR?``."""
    def walk(node):
        for child in node.children:
            if not child.is_atom:
                walk(child)
        if node.name in ("property", "reference") and node.children:
            values = [c.value for c in node.children if c.is_atom]
            for index, value in enumerate(values):
                if str(value).startswith("#PWR"):
                    write_layer.set_string(node, index, "#PWR?")

    walk(root)


def test_writing_a_file_twice_in_one_call_is_no_change_from_outside(tmp_path):
    sch = _project(tmp_path)
    with outside_changes.tool_call(lambda: []):
        _add_text(sch, "onetwoth")
        _add_text(sch, "fourfive")
    assert "onetwoth" in sch.read_text(encoding="utf-8") and "fourfive" in sch.read_text(encoding="utf-8")


def test_another_call_of_this_server_before_the_lock_is_no_change_from_outside(tmp_path):
    """A tool reads a sheet to learn what to lock, waits for the lock and reads again: what the holder wrote is no refusal."""
    sch = _project(tmp_path)
    with outside_changes.tool_call(lambda: []):
        sch.read_bytes()
        contextvars.Context().run(_add_text, sch, "otherone")
        with write_layer.path_lock([sch]):
            _add_text(sch, "mineisok")
    text = sch.read_text(encoding="utf-8")
    assert "otherone" in text and "mineisok" in text


def test_a_change_after_an_outer_lock_is_still_seen_under_a_nested_one(tmp_path):
    sch = _project(tmp_path)
    with outside_changes.tool_call(lambda: []), write_layer.path_lock([sch]):
        root = write_layer.load(sch)
        contextvars.Context().run(_add_text, sch, "otherone")
        with write_layer.path_lock([sch]), pytest.raises(write_layer.FileChangedError):
            write_layer.save(root, sch)


# --------------------------------------------------------------------------- a crash after the replace


def _through_save(sch: Path) -> None:
    write_layer.save(write_layer.load(sch), sch)


def _through_save_bytes(sch: Path) -> None:
    data = sch.read_bytes()
    write_layer.save_bytes(data, sch, verify=lambda temp: write_layer.same_bytes(temp, data))


def _through_a_schematic_tool(sch: Path) -> None:
    result = _tools()["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 46.99, "text": "X", "snap": False}])
    assert result["status"] == "ok", result


@pytest.mark.parametrize("write", [_through_save, _through_save_bytes, _through_a_schematic_tool])
def test_the_new_content_is_on_disk_before_it_replaces_the_file(write, tmp_path, monkeypatch):
    sch = _project(tmp_path)
    done: list[tuple[str, int]] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        done.append(("fsync", os.fstat(fd).st_ino))
        real_fsync(fd)

    def replace(source, target):
        if Path(target) == sch:
            done.append(("replace", os.stat(source).st_ino))
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    write(sch)
    assert done and done[-1][0] == "replace" and ("fsync", done[-1][1]) in done[:-1], done


def test_a_put_back_does_not_say_that_another_writers_content_is_the_new_one(tmp_path):
    sch = _project(tmp_path)
    original = sch.read_bytes()
    with outside_changes.tool_call(lambda: []):
        _add_text(sch, "mineisok")
        contextvars.Context().run(_add_text, sch, "otherone")
        with pytest.raises(sheet_authoring.SheetAuthoringError) as refused:
            sheet_authoring.put_back({sch: original}, [sch], OSError("disk full"))
    reason = str(refused.value)
    assert refused.value.code == "restore_failed" and refused.value.details["restore_failed"] == [sch.name]
    assert f"changed by another program meanwhile and keep that change: {sch.name}" in reason, reason
    assert "hold the new content" not in reason, reason
    assert "otherone" in sch.read_text(encoding="utf-8")


def test_a_scratch_copy_of_the_call_is_not_judged(tmp_path):
    """kicad-cli or a router changes a tool's scratch copy between two saves of it: nobody's work is in it."""
    sch = _project(tmp_path)
    with outside_changes.tool_call(lambda: []):
        copy = Path(shutil.copy(sch, tmp_path / "scratch.kicad_sch"))
        root = write_layer.load(copy)
        contextvars.Context().run(_add_text, copy, "otherone")
        write_layer.save(root, copy)
    assert "otherone" not in copy.read_text(encoding="utf-8")


def test_a_tools_own_check_for_a_change_answers_before_the_layers(tmp_path):
    """derive_symbols, the project rename and the sheet list say in their own words that a file changed meanwhile."""
    sch = _project(tmp_path)

    def own_check(_temp: Path) -> None:
        raise ValueError("the tool's own answer")

    with outside_changes.tool_call(lambda: []):
        root = write_layer.load(sch)
        contextvars.Context().run(_add_text, sch, "otherone")
        with pytest.raises(ValueError, match="own answer"):
            write_layer.save(root, sch, verify=own_check)
        with pytest.raises(write_layer.FileChangedError):
            write_layer.save(root, sch)


# --------------------------------------------------------------------------- the five places of issue 866


def _full_disk_at(monkeypatch, number: int, *, stays: bool = False, under: Path | None = None) -> None:
    """The ``number``-th flush to disk that is not a kept copy fails with "no space" (with ``stays``, every later one too)."""
    real, count = write_layer.to_disk, []

    def to_disk(fh):
        if write_layer.COPIES_DIR not in str(fh.name) and (under is None or Path(fh.name).is_relative_to(under)):
            count.append(1)
            if len(count) == number or (stays and len(count) > number):
                raise OSError(errno.ENOSPC, "No space left on device")
        real(fh)

    monkeypatch.setattr(write_layer, "to_disk", to_disk)


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _touch(path: Path) -> None:
    """Another writer."""
    def write():
        faults.rewrite_bytes(path, lambda data: data + b"\n")

    contextvars.Context().run(write)


def _old_project(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    folder = _project(tmp_path).parent
    for file in sorted(folder.glob("demo.kicad_*")):
        if file.suffix != ".kicad_prl":
            faults.rewrite_bytes(file, lambda data: data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    return folder, _files(folder)


def _create_again(folder: Path) -> dict:
    with outside_changes.tool_call(lambda: []):
        return project_toolset._project_create(str(folder), "demo", overwrite=True)


def test_project_create_says_what_it_wrote_over_and_keeps_it(tmp_path):
    folder, before = _old_project(tmp_path)
    result = _create_again(folder)
    assert result["status"] == "created", result
    assert sorted(result["replaced"]["files"]) == ["demo.kicad_pcb", "demo.kicad_pro", "demo.kicad_sch"], result
    for name, copy in result["replaced"]["old_content"].items():
        assert Path(copy).read_bytes() == before[name]


def test_a_new_project_answers_as_before(tmp_path):
    result = project_toolset._project_create(str(tmp_path / "new"), "demo")
    assert "replaced" not in result and not (tmp_path / "new" / write_layer.COPIES_DIR).exists()


@pytest.mark.parametrize("flush", [2, 3])
def test_a_full_disk_in_project_create_leaves_the_old_project(flush, tmp_path, monkeypatch):
    folder, before = _old_project(tmp_path)
    _full_disk_at(monkeypatch, flush)
    with pytest.raises(OSError, match="No space"):
        _create_again(folder)
    assert _files(folder) == before


def test_a_put_back_of_project_create_that_fails_names_the_copy(tmp_path, monkeypatch):
    folder, before = _old_project(tmp_path)
    _full_disk_at(monkeypatch, 2, stays=True)
    result = _create_again(folder)
    assert result["code"] == "restore_failed" and result["written"] is True, result
    assert result["restore_failed"] == ["demo.kicad_pro"], result
    copy = result["old_content"]["demo.kicad_pro"]
    assert copy in result["reason"] and Path(copy).read_bytes() == before["demo.kicad_pro"]


def test_project_create_keeps_a_change_made_during_the_call(tmp_path, monkeypatch):
    folder, before = _old_project(tmp_path)
    sch = folder / "demo.kicad_sch"
    _other_writer_during_the_parse_check(monkeypatch, sch)
    result = _create_again(folder)
    assert result["code"] == "file_changed_meanwhile", result
    assert b"abcdabcd" in sch.read_bytes()
    assert (folder / "demo.kicad_pro").read_bytes() == before["demo.kicad_pro"]


def _generate(target: Path) -> dict:
    with outside_changes.tool_call(lambda: []):
        return generate_footprint("chip", target, size="0603", name="R_0603")


def _footprint(tmp_path: Path) -> tuple[Path, bytes]:
    target = tmp_path / "x.pretty" / "R_0603.kicad_mod"
    assert "replaced" not in _generate(target)
    _touch(target)  # corrected by hand
    return target, target.read_bytes()


def test_generate_footprint_says_what_it_wrote_over_and_keeps_it(tmp_path):
    target, before = _footprint(tmp_path)
    result = _generate(target)
    assert result["status"] == "ok" and Path(result["replaced"]["old_content"][target.name]).read_bytes() == before, result


def test_a_full_disk_leaves_the_old_footprint(tmp_path, monkeypatch):
    target, before = _footprint(tmp_path)
    _full_disk_at(monkeypatch, 1)
    result = _generate(target)
    assert result["status"] == "incomplete" and "No space" in result["reason"], result
    assert _files(target.parent) == {target.name: before}


def test_a_footprint_changed_during_the_call_is_not_written_over(tmp_path, monkeypatch):
    target, before = _footprint(tmp_path)
    real = Footprint.save

    def save(self, path):
        _touch(target)
        real(self, path)

    monkeypatch.setattr(Footprint, "save", save)
    result = _generate(target)
    assert result["code"] == "file_changed_meanwhile", result
    assert _files(target.parent) == {target.name: before + b"\n"}


_LIB = '(kicad_symbol_lib (version 20241209) (generator "{}"))'


def _easyeda_writes(monkeypatch, meanwhile=lambda: None) -> None:
    """easyeda2kicad as far as files go: a symbol library, a footprint naming the 3D folder it was given, a model."""

    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if "--full" not in cmd:  # kicad-cli, which the write layer runs
            return real(cmd, *args, **kwargs)
        base = Path(next(a for a in cmd if a.startswith("--output=")).removeprefix("--output="))
        write_layer.save(write_layer.parse_string(_LIB.format("new")), Path(f"{base}.kicad_sym"))
        pretty, shapes = Path(f"{base}.pretty"), Path(f"{base}.3dshapes")
        pretty.mkdir(exist_ok=True)
        shapes.mkdir(exist_ok=True)
        root = write_layer.parse_string('(footprint "P" (layer "F.Cu"))')
        root.children.append(write_layer.parse_string(f'(model "{shapes.as_posix()}/P.wrl")'))
        write_layer.save(root, pretty / "P.kicad_mod")
        (shapes / "P.wrl").write_text("new model", encoding="utf-8")
        meanwhile()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(asset_fetch.subprocess, "run", run)


def _fetch(folder: Path) -> dict:
    with outside_changes.tool_call(lambda: []):
        return asset_fetch.fetch_part_assets("C1", folder)


def _old_assets(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    folder = tmp_path / "assets"
    (folder / "C1.pretty").mkdir(parents=True)
    (folder / "C1.3dshapes").mkdir()
    write_layer.save(write_layer.parse_string(_LIB.format("old")), folder / "C1.kicad_sym")
    write_layer.save(write_layer.parse_string('(footprint "P" (layer "B.Cu"))'), folder / "C1.pretty" / "P.kicad_mod")
    (folder / "C1.3dshapes" / "P.wrl").write_text("old model", encoding="utf-8")
    return folder, _files(folder)


def test_fetch_names_the_real_3d_folder_and_keeps_what_it_wrote_over(tmp_path, monkeypatch):
    folder, before = _old_assets(tmp_path)
    _easyeda_writes(monkeypatch)
    result = _fetch(folder)
    assert result["status"] == "ok", result
    model = write_layer.load(folder / "C1.pretty" / "P.kicad_mod").find_children("model")[0].get_string(0)
    assert model == f"{folder.resolve().as_posix()}/C1.3dshapes/P.wrl"
    copies = result["replaced"]["old_content"]
    assert {name: Path(copy).read_bytes() for name, copy in copies.items()} == {
        Path(rel).name: data for rel, data in before.items()}


def test_a_fetch_of_the_same_assets_writes_nothing_over(tmp_path, monkeypatch):
    folder = tmp_path / "assets"
    _easyeda_writes(monkeypatch)
    assert _fetch(folder)["status"] == "ok"
    before = _files(folder)
    result = _fetch(folder)
    assert result["status"] == "ok" and "replaced" not in result, result
    assert _files(folder) == before


def test_fetch_does_not_write_over_a_library_saved_while_it_ran(tmp_path, monkeypatch):
    folder, before = _old_assets(tmp_path)
    _easyeda_writes(monkeypatch, meanwhile=lambda: _touch(folder / "C1.kicad_sym"))
    result = _fetch(folder)
    assert result["code"] == "file_changed_meanwhile" and result["written"] is False, result
    assert _files(folder) == {**before, "C1.kicad_sym": before["C1.kicad_sym"] + b"\n"}


@pytest.mark.parametrize("flush", [3, 4])  # flush 1 is the model path in the scratch footprint, 2 the first move
def test_a_full_disk_in_fetch_leaves_the_old_assets(flush, tmp_path, monkeypatch):
    folder, before = _old_assets(tmp_path)
    _easyeda_writes(monkeypatch, meanwhile=lambda: _full_disk_at(monkeypatch, flush))
    result = _fetch(folder)
    assert result["code"] == "write_failed" and result["written"] is False, result
    assert _files(folder) == before


def test_a_put_back_of_fetch_that_fails_names_the_copy(tmp_path, monkeypatch):
    folder, before = _old_assets(tmp_path)
    _easyeda_writes(monkeypatch, meanwhile=lambda: _full_disk_at(monkeypatch, 3, stays=True))
    result = _fetch(folder)
    assert result["code"] == "restore_failed" and result["written"] is True, result
    for name, copy in result["old_content"].items():
        assert Path(copy).read_bytes() == next(d for rel, d in before.items() if rel.endswith(name))


def _variants(root: Path):
    found = assembly_variants.propose_assembly_variants(str(root), [{"name": "FabA", "symbols": [
        {"reference": "R1", "fields": {"Value": "22k"}}, {"reference": "R10", "dnp": True}]}])
    assert found["ok"] is True, found
    return lambda: assembly_variants.confirm_assembly_variants(str(root), found["revision_token"])


def _property(root: Path):
    tools = rename_fixture.tools()
    for sheet, ref in ((root, "R1"), (root.with_name("sub.kicad_sch"), "R10")):
        assert tools["set_properties"](str(sheet), [{"reference": ref, "set": {"MFR": "x"}}], root_sch=str(root))["ok"] is True
    found = property_rename.propose_rename_property(str(root), "MFR", "Maker")
    assert found["ok"] is True, found
    return lambda: property_rename.confirm_rename_property(str(root), found["revision_token"])


def _net(root: Path):
    tools = rename_fixture.tools()
    return lambda: tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])


_RENAMES = {"assembly_variants": _variants, "rename_property": _property, "rename_net": _net}


def _prepared(tool: str, tmp_path: Path):
    root = rename_fixture.build(tmp_path / "p")
    call = _RENAMES[tool](root)
    for sheet in root.parent.rglob("*.kicad_sch"):
        _with_crlf(sheet)
    if tool != "rename_net":  # a proposal is bound to the bytes: take it again
        call = _RENAMES[tool](root)
    return root, call, _files(root.parent)


@pytest.mark.parametrize("tool", _RENAMES)
def test_a_full_disk_at_the_second_write_gives_every_byte_back(tool, tmp_path, monkeypatch):
    root, call, before = _prepared(tool, tmp_path)
    _full_disk_at(monkeypatch, 2, under=root.parent)
    with outside_changes.tool_call(lambda: []):
        try:
            result = call()
        except OSError as exc:
            result = {"ok": False, "reason": str(exc)}
    assert result["ok"] is False and "No space" in result["reason"], result
    assert _files(root.parent) == before


@pytest.mark.parametrize("tool", _RENAMES)
def test_a_failed_put_back_is_restore_failed_and_names_the_copy(tool, tmp_path, monkeypatch):
    root, call, before = _prepared(tool, tmp_path)
    _full_disk_at(monkeypatch, 2, stays=True, under=root.parent)
    with outside_changes.tool_call(lambda: []):
        result = call()
    assert result["ok"] is False and result["code"] == "restore_failed" and result["written"] is True, result
    (name, copy), = result["old_content"].items()
    assert result["restore_failed"] == [name] and copy in result["reason"], result
    assert Path(copy).read_bytes() == before[name]


@pytest.mark.parametrize("tool", _RENAMES)
def test_a_rename_that_worked_leaves_no_copies(tool, tmp_path):
    root, call, _ = _prepared(tool, tmp_path)
    with outside_changes.tool_call(lambda: []):
        assert call()["ok"] is True
    assert not list(root.parent.rglob(write_layer.COPIES_DIR))


@pytest.mark.parametrize("tool", _RENAMES)
def test_a_rename_keeps_a_change_made_during_the_call(tool, tmp_path, monkeypatch):
    root, call, _ = _prepared(tool, tmp_path)
    _other_writer_during_the_parse_check(monkeypatch, root)
    with outside_changes.tool_call(lambda: []):
        result = call()
    assert result["ok"] is False and result["code"] == "file_changed_meanwhile", result
    assert "abcdabcd" in root.read_text(encoding="utf-8")


def test_a_fetch_that_times_out_says_that_nothing_was_written(tmp_path, monkeypatch):
    folder, before = _old_assets(tmp_path)

    def late():
        raise subprocess.TimeoutExpired("easyeda2kicad", 60)

    _easyeda_writes(monkeypatch, meanwhile=late)
    result = _fetch(folder)
    assert result["status"] == "error" and result["written"] is False and "nothing was written" in result["reason"], result
    assert _files(folder) == before


def test_no_kept_copy_is_taken_for_a_sheet_or_another_design_file(tmp_path):
    folder, _ = _old_project(tmp_path)
    result = _create_again(folder)
    assert result["status"] == "created", result
    assert sheet_tree.walk(folder / "demo.kicad_sch").unreferenced == ()
    copies = [p for p in (folder / write_layer.COPIES_DIR).rglob("*") if p.is_file()]
    assert len(copies) == 3 and not [p for p in copies if p.suffix.startswith(".kicad_")], copies


def test_a_3d_model_changed_while_the_fetch_ran_is_not_written_over(tmp_path, monkeypatch):
    folder, before = _old_assets(tmp_path)
    model = folder / "C1.3dshapes" / "P.wrl"
    _easyeda_writes(monkeypatch, meanwhile=lambda: model.write_text("mine", encoding="utf-8"))
    result = _fetch(folder)
    assert result["code"] == "file_changed_meanwhile", result
    assert _files(folder) == {**before, "C1.3dshapes/P.wrl": b"mine"}


def test_put_in_place_refuses_a_target_that_is_not_what_was_read(tmp_path):
    target = tmp_path / "model.wrl"
    target.write_text("theirs", encoding="utf-8")
    for expect in (b"read before", None):
        with pytest.raises(write_layer.FileChangedError):
            write_layer.put_in_place(target, lambda temp: temp.write_text("mine", encoding="utf-8"), expect=expect)
    assert _files(tmp_path) == {"model.wrl": b"theirs"}


def test_a_put_back_keeps_a_model_another_writer_changed_after_the_move(tmp_path):
    target = tmp_path / "model.wrl"
    target.write_text("theirs", encoding="utf-8")
    with pytest.raises(sheet_authoring.SheetAuthoringError) as refused:
        sheet_authoring.put_back({target: b"old"}, [target], OSError("disk full"), made={target: b"mine"})
    assert "keep that change: model.wrl" in str(refused.value)
    assert target.read_bytes() == b"theirs"


@pytest.mark.parametrize("original", [b"old", None])
def test_a_put_back_of_a_model_that_is_gone_is_no_failure(original, tmp_path):
    target = tmp_path / "model.wrl"  # another program removed it after the move
    assert sheet_authoring.put_back({target: original}, [target], OSError("disk full"), made={target: b"mine"}) is True
    assert _files(tmp_path) == ({} if original is None else {"model.wrl": original})


def _interrupt_after_the_move(monkeypatch, moved: Path) -> None:
    real = os.replace

    def replace(source, target):
        real(source, target)
        if Path(target).resolve() == moved.resolve():
            monkeypatch.setattr(os, "replace", real)
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", replace)


def _kept(folder: Path) -> set[str]:
    return {p.name for p in folder.rglob("*.kept")}


@pytest.mark.parametrize("name", ["demo.kicad_pro", "demo.kicad_sch"])
def test_an_interrupted_project_create_keeps_the_copies(name, tmp_path, monkeypatch):
    folder, before = _old_project(tmp_path)
    _interrupt_after_the_move(monkeypatch, folder / name)
    with pytest.raises(KeyboardInterrupt):
        _create_again(folder)
    assert f"{name}.kept" in _kept(folder)


def test_an_interrupted_fetch_keeps_the_copies(tmp_path, monkeypatch):
    folder, _ = _old_assets(tmp_path)
    _easyeda_writes(monkeypatch, meanwhile=lambda: _interrupt_after_the_move(monkeypatch, folder / "C1.pretty" / "P.kicad_mod"))
    with pytest.raises(KeyboardInterrupt):
        _fetch(folder)
    assert "P.kicad_mod.kept" in _kept(folder)


@pytest.mark.parametrize("tool", _RENAMES)
def test_an_interrupted_rename_keeps_the_copies(tool, tmp_path, monkeypatch):
    root, call, _ = _prepared(tool, tmp_path)
    _interrupt_after_the_move(monkeypatch, root.parent / "sub.kicad_sch")
    with outside_changes.tool_call(lambda: []), pytest.raises(KeyboardInterrupt):
        call()
    assert "sub.kicad_sch.kept" in _kept(root.parent)


def test_only_the_shared_put_back_restores():
    source = Path(write_layer.__file__).parent
    callers = [p.name for p in sorted(source.rglob("*.py")) if "write_layer.restore(" in p.read_text(encoding="utf-8")]
    assert callers == ["sheet_authoring.py"]
