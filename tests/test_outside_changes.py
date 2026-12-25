"""Issue 702: the record of the KiCad files Boardproof wrote and the notice "changed outside Boardproof".

Most cases save a ``.kicad_pro``, which goes through the same ``_commit`` as every other save and needs no kicad-cli.
``faults.drift`` stands in for the change from outside.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import checkpoint, outside_changes, write_layer
from boardproof import verify_board as gate
from boardproof.server import build_server
from tests import _kicad_faults as faults

FIXTURES = Path(__file__).parent / "fixtures"
CHANGED, SAME, NO_RECORD = outside_changes.CHANGED, outside_changes.SAME, outside_changes.NO_RECORD


@pytest.fixture(autouse=True)
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "record"
    monkeypatch.setenv(outside_changes.ENV_VAR, str(folder))
    monkeypatch.setattr(outside_changes, "_distrusted", set())
    monkeypatch.setattr(outside_changes, "_undelivered", {})
    monkeypatch.setattr(outside_changes, "default_dir", lambda: tmp_path / "default")
    return folder


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "p"
    folder.mkdir()
    for src in FIXTURES.glob("simple_led.*"):
        shutil.copy(src, folder / src.name)
    return folder


def _state(path: Path) -> str:
    return outside_changes.compare(path)[0]


def _in_call():
    """As the wrapper of a writing tool runs it: entries are stored when the call ends. Inside a call: that call."""
    return contextlib.nullcontext() if outside_changes._call.get() else outside_changes.tool_call(lambda: [])


def _project(data: dict, path: Path) -> Path:
    with _in_call():
        return write_layer.save_project(data, path)


def _saved(folder: Path, name: str = "a") -> Path:
    return _project({"meta": {"filename": name}}, folder / f"{name}.kicad_pro")


async def _call(client: Client, tool: str, **kwargs) -> dict:
    result = await client.call_tool(tool, kwargs)
    return result.structured_content or json.loads(result.content[0].text)


# --------------------------------------------------------------------------- the states


def test_a_written_file_is_the_same_until_it_changes(tmp_path: Path) -> None:
    path = _saved(tmp_path)
    state, at = outside_changes.compare(path)
    assert state == SAME and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at)
    faults.drift(path)
    assert outside_changes.compare(path) == (CHANGED, at)
    _saved(tmp_path)
    assert _state(path) == SAME


def test_no_entry_a_damaged_one_and_one_of_another_file_are_no_record(tmp_path: Path, record: Path) -> None:
    assert _state(FIXTURES / "simple_led.kicad_pcb") == NO_RECORD
    path = _saved(tmp_path)
    (entry,) = record.glob("*.json")
    good = json.loads(entry.read_text(encoding="utf-8"))
    for text in ("", "{", "[]", json.dumps({**good, "path": "elsewhere"}), json.dumps({**good, "sha256": None})):
        entry.write_text(text, encoding="utf-8")
        assert _state(path) == NO_RECORD, text


def test_the_record_can_be_turned_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(outside_changes.ENV_VAR, "off")
    assert _state(_saved(tmp_path)) == NO_RECORD


def test_an_entry_replaced_while_the_file_is_hashed_is_not_a_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, real = _saved(tmp_path), outside_changes._digest

    def slow(p: Path) -> str | None:  # another call of Boardproof writes the file after the entry was read
        monkeypatch.setattr(outside_changes, "_digest", real)
        _project({"meta": {"filename": "other"}}, path)
        return real(p)

    monkeypatch.setattr(outside_changes, "_digest", slow)
    assert _state(path) == NO_RECORD
    assert _state(path) == SAME


def test_a_link_replaced_while_its_file_is_hashed_is_not_a_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "real").mkdir()
    link, real_digest = tmp_path / "a.kicad_pro", outside_changes._digest
    link.symlink_to(_saved(tmp_path / "real"))

    def slow(p: str | Path) -> str | None:
        monkeypatch.setattr(outside_changes, "_digest", real_digest)
        _project({"meta": {}}, link)
        return real_digest(p)

    monkeypatch.setattr(outside_changes, "_digest", slow)
    assert _state(link) != CHANGED
    assert not link.is_symlink() and _state(link) == SAME


# --------------------------------------------------------------------------- Boardproof's own writes


def test_a_sheet_put_back_after_a_failed_write_is_no_outside_change(project: Path) -> None:
    sheet = project / "simple_led.kicad_sch"
    original = sheet.read_bytes()
    with _in_call():
        write_layer.save(write_layer.load(sheet), sheet)
        write_layer.save_bytes(original, sheet, verify=lambda temp: write_layer.same_bytes(temp, original))
    assert sheet.read_bytes() == original and _state(sheet) == SAME


def test_a_file_put_back_with_replace_file_is_no_outside_change(tmp_path: Path) -> None:
    path = _saved(tmp_path)
    kept = shutil.copy(path, tmp_path / "kept")
    _project({"meta": {}}, path)
    with _in_call():
        write_layer.replace_file(kept, path)
    assert _state(path) == SAME


def test_a_revision_is_recorded_with_what_another_program_wrote_into_it(project: Path, tmp_path: Path) -> None:
    source, out = project / "simple_led.kicad_pcb", tmp_path / "rev"

    def write(tmp: Path) -> None:
        board = checkpoint.copy_project(source, tmp)
        _saved(tmp, "simple_led")
        faults.drift(tmp / "simple_led.kicad_pro")  # kicad-cli or a router, after the last save of the layer
        faults.drift(board)

    with outside_changes.tool_call(lambda: [source]) as notice:
        done = checkpoint.build_revision(out, source_pcb=source, write=write, verify=lambda tmp, _: {}, success="ok", before_verified="x")
        assert done["status"] == "ok" and notice() is None
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_sch"):
        assert _state(out / f"simple_led{suffix}") == SAME, suffix
    assert _state(source) == NO_RECORD


def test_two_saves_of_one_call_with_another_program_between_them_give_no_notice(tmp_path: Path) -> None:
    with outside_changes.tool_call(lambda: []) as notice:
        faults.drift(_saved(tmp_path))
        _saved(tmp_path)
        assert notice() is None


def test_a_failed_move_keeps_the_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _saved(tmp_path)

    def denied(*_: object) -> None:
        raise OSError("no")

    monkeypatch.setattr(write_layer.os, "replace", denied)
    with pytest.raises(OSError, match="no"):
        _project({"meta": {}}, path)
    assert _state(path) == SAME
    faults.drift(path)
    assert _state(path) == CHANGED


def test_a_writer_outside_the_layer_records_what_it_changed_also_when_it_fails(tmp_path: Path) -> None:
    left_alone, changed = _saved(tmp_path, "a"), _saved(tmp_path, "b")
    faults.drift(left_alone)
    with pytest.raises(RuntimeError), _in_call(), outside_changes.running(tmp_path):
        faults.drift(changed)
        shutil.copy(changed, tmp_path / "new.kicad_pro")
        raise RuntimeError("half way")
    assert _state(changed) == SAME and _state(tmp_path / "new.kicad_pro") == SAME
    assert _state(left_alone) == CHANGED  # not its write: the change from outside stays named


# --------------------------------------------------------------------------- a record that fails


@pytest.mark.parametrize("broken", ["mkdir", "write_text"])
def test_a_record_that_cannot_be_written_leaves_the_write_and_no_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    path = _saved(tmp_path)

    def fail(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(Path, broken, fail)
    assert _project({"meta": {"filename": "second"}}, path) == path
    monkeypatch.undo()
    monkeypatch.setenv(outside_changes.ENV_VAR, str(tmp_path / "record"))
    assert json.loads(path.read_text(encoding="utf-8")) == {"meta": {"filename": "second"}}
    assert _state(path) == NO_RECORD


def test_an_old_entry_that_cannot_be_removed_is_not_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _saved(tmp_path)

    def fail(*_: object, **__: object) -> None:
        raise PermissionError("read-only folder")

    for owner, name in ((Path, "unlink"), (Path, "write_text"), (os, "truncate")):
        monkeypatch.setattr(owner, name, fail)
    _project({"meta": {}}, path)
    assert _state(path) == NO_RECORD


def test_a_record_folder_that_takes_no_update_is_not_believed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _saved(tmp_path)
    faults.drift(path)
    monkeypatch.setattr(outside_changes.os, "access", lambda *_: False)
    assert _state(path) == NO_RECORD


def test_nothing_is_written_beside_the_project_and_entries_of_gone_files_are_swept(tmp_path: Path, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "p"
    folder.mkdir()
    _saved(folder, "gone").unlink()
    monkeypatch.setattr(outside_changes, "_entries_written", 0)
    path = _saved(folder)
    assert [p.name for p in folder.iterdir()] == ["a.kicad_pro"]
    assert [json.loads(p.read_text(encoding="utf-8"))["path"] for p in record.iterdir()] == [outside_changes._key(path)]


# --------------------------------------------------------------------------- the tools


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "INCOMPLETE"])
async def test_verify_board_names_the_file_and_keeps_its_verdict(project: Path, monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    monkeypatch.setattr(gate, "verify_board", lambda *_, **__: {"verdict": verdict, "unconnected": [], "violations": [], "incomplete_reasons": []})
    pro, args = _saved(project, "simple_led"), {"pcb_path": str(project / "simple_led.kicad_pcb"), "parity": "required", "baseline": {}}
    async with Client(build_server(), mode="auto") as client:
        before = await _call(client, "verify_board", **args)
        faults.drift(pro)
        after = await _call(client, "verify_board", **args)
    quiet, told = before.pop("changed_outside"), after.pop("changed_outside")
    assert (quiet["count"], quiet["same_as_last_write"]) == (0, 1)
    assert quiet["no_record"] == {"count": 2, "files": ["simple_led.kicad_pcb", "simple_led.kicad_sch"]}
    assert "no readable record" in quiet["note"]
    assert [row["file"] for row in told["files"]] == ["simple_led.kicad_pro"] and told["files"][0]["last_write"]
    assert told["note"] == outside_changes.NOTE and "normal save in KiCad looks the same" in told["note"]
    assert before.pop("project_sha") != after.pop("project_sha")
    assert before == after and after["verdict"] == verdict


@pytest.mark.asyncio
async def test_a_writing_tool_names_the_file_once_and_writes_as_usual(tmp_path: Path) -> None:
    folder = tmp_path / "made"
    sheet = folder / "x.kicad_sch"
    async with Client(build_server(), mode="auto") as client:
        await _call(client, "project_create", directory=str(folder), name="x")
        await _call(client, "load_toolset", name="schematic")
        faults.drift(sheet)
        told = await _call(client, "set_paper", sch_path=str(sheet), items=[{"size": "A3"}])
        again = await _call(client, "set_paper", sch_path=str(sheet), items=[{"size": "A4"}])
        faults.drift(folder / "x.kicad_pcb")  # not named by the next call, which overwrites it
        made = await _call(client, "project_create", directory=str(folder), name="x", overwrite=True)
    assert told["ok"] is True and [Path(r["file"]).name for r in told["changed_outside"]["files"]] == ["x.kicad_sch"]
    assert again["ok"] is True and "changed_outside" not in again
    assert made["status"] == "created" and [Path(r["file"]).name for r in made["changed_outside"]["files"]] == ["x.kicad_pcb"]


def test_fetched_assets_and_a_generated_footprint_are_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from boardproof.sourcing import asset_fetch, footprint_gen

    def fetch(cmd: list[str], **_: object) -> SimpleNamespace:  # easyeda2kicad writes these two itself
        base = next(a for a in cmd if a.startswith("--output=")).removeprefix("--output=")
        Path(f"{base}.pretty").mkdir(exist_ok=True)
        for name in (f"{base}.kicad_sym", f"{base}.pretty/x.kicad_mod"):
            shutil.copy(_saved(tmp_path), name)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(asset_fetch.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(asset_fetch, "subprocess", SimpleNamespace(run=fetch, TimeoutExpired=TimeoutError))
    with _in_call():
        asset_fetch.fetch_part_assets("C1", tmp_path / "out")
        made = footprint_gen.generate_footprint("chip", tmp_path / "c.kicad_mod", size="0603")
    assert _state(tmp_path / "out" / "C1.kicad_sym") == _state(tmp_path / "out" / "C1.pretty" / "x.kicad_mod") == SAME
    assert made["status"] == "ok" and _state(tmp_path / "c.kicad_mod") == SAME


def test_a_kikit_panel_is_recorded(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from boardproof.toolsets import manufacturing

    source, panel = project / "simple_led.kicad_pcb", project / "out" / "panel.kicad_pcb"

    def kikit(command: list[str], **_: object) -> SimpleNamespace:  # KiKit writes the panel and its project file itself
        if command[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="1", stderr="")
        for suffix in (".kicad_pcb", ".kicad_pro"):
            shutil.copy(source.with_suffix(suffix), Path(command[-1]).with_suffix(suffix))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(manufacturing, "find_kikit", lambda: Path("kikit"))
    monkeypatch.setattr(manufacturing.subprocess, "run", kikit)
    monkeypatch.chdir(tmp_path)
    with _in_call():
        manufacturing.panelize_board(source, panel, run_drc=False)
    assert not list(tmp_path.glob("--version*"))
    assert _state(panel) == _state(panel.with_suffix(".kicad_pro")) == SAME
    assert _state(source) == NO_RECORD


@pytest.mark.asyncio
async def test_a_sheet_the_annotation_repair_wrote_is_recorded(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_tools.cli import sch_fix_annotation

    sheet, wrote = project / "simple_led.kicad_sch", []

    def repair(path: Path, dry_run: bool = False, **_: object) -> int:  # the library writes the sheets in place
        if dry_run:
            print(json.dumps({"renames": []}))
        else:
            faults.drift(path)
            wrote.append(path)
        return 0

    monkeypatch.setattr(sch_fix_annotation, "run_fix_annotation", repair)
    async with Client(build_server(), mode="auto") as client:
        await _call(client, "load_toolset", name="schematic")
        await _call(client, "fix_annotation", sch_path=str(sheet))
    assert wrote and _state(sheet) == SAME


# --------------------------------------------------------------------------- review 1


def test_a_writer_that_writes_the_bytes_already_there_is_recorded(tmp_path: Path) -> None:
    path = _saved(tmp_path)
    faults.drift(path)
    os.utime(path, (1, 1))
    with _in_call(), outside_changes.running(path):
        path.touch()  # the same bytes, written again
    assert _state(path) == SAME


def test_a_writer_through_a_link_records_the_file_behind_it(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    real, link = _saved(tmp_path / "real"), tmp_path / "link.kicad_pro"
    link.symlink_to(real)
    with _in_call(), outside_changes.running(link):
        faults.drift(link)
    assert _state(link) == _state(real) == SAME
    _saved(tmp_path / "real")  # the file itself, by its own name
    assert _state(link) == _state(real) == SAME
    with _in_call(), outside_changes.running(link):  # a writer that replaces the link leaves the file behind it alone
        link.unlink()
        shutil.copy(real, link)
        faults.drift(link)
    assert not link.is_symlink() and _state(link) == _state(real) == SAME


def test_a_save_onto_a_link_replaces_it_and_leaves_the_entry_behind_it(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    real, link = _saved(tmp_path / "real"), tmp_path / "a.kicad_pro"
    link.symlink_to(real)
    _project({"meta": {}}, link)
    assert not link.is_symlink() and _state(link) == _state(real) == SAME


def test_a_write_with_the_record_off_or_elsewhere_drops_the_default_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for number, other in enumerate(("off", str(tmp_path / "other"))):
        monkeypatch.delenv(outside_changes.ENV_VAR)
        path = _saved(tmp_path)
        assert _state(path) == SAME
        monkeypatch.setenv(outside_changes.ENV_VAR, other)
        _project({"meta": {"n": number}}, path)
        monkeypatch.delenv(outside_changes.ENV_VAR)
        assert _state(path) == NO_RECORD, other
        monkeypatch.setenv(outside_changes.ENV_VAR, other)


def _temp(folder: Path, text: str) -> Path:
    path = folder / f"{text}.tmp"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_file_another_process_put_in_place_gets_no_entry_of_this_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, mine, theirs = _saved(tmp_path), _temp(tmp_path, "mine"), _temp(tmp_path, "theirs")
    with _in_call(), outside_changes.moving(mine, path):
        os.replace(mine, path)
        os.replace(theirs, path)
    assert _state(path) == NO_RECORD
    mine, theirs, real = _temp(tmp_path, "mine"), _temp(tmp_path, "theirs"), outside_changes._write

    def late(key: str, entry: dict) -> None:  # the other process moves between the look and the entry
        os.replace(theirs, path)
        real(key, entry)

    monkeypatch.setattr(outside_changes, "_write", late)
    with _in_call(), outside_changes.moving(mine, path):
        os.replace(mine, path)
    assert _state(path) == NO_RECORD


def test_a_failed_move_leaves_the_entry_another_process_wrote(tmp_path: Path) -> None:
    path = _saved(tmp_path)
    with pytest.raises(OSError, match="no"), _in_call(), outside_changes.moving(_temp(tmp_path, "mine"), path):
        token = outside_changes._call.set(None)  # the other process: a call of its own
        _project({"meta": {"filename": "theirs"}}, path)
        outside_changes._call.reset(token)
        raise OSError("no")
    assert _state(path) == SAME


def test_an_interrupt_right_after_the_move_records_the_new_file(tmp_path: Path) -> None:
    path, mine = _saved(tmp_path), _temp(tmp_path, "mine")
    with pytest.raises(KeyboardInterrupt), _in_call(), outside_changes.moving(mine, path):
        os.replace(mine, path)
        raise KeyboardInterrupt
    assert _state(path) == SAME


@pytest.mark.asyncio
async def test_a_tool_names_a_changed_board_it_does_not_overwrite(project: Path) -> None:
    pro = _saved(project, "simple_led")
    faults.drift(pro)
    async with Client(build_server(), mode="auto") as client:
        out = await _call(client, "confirm_silkscreen_minimums", pcb_path=str(project / "simple_led.kicad_pcb"), revision_token="none")
    assert [Path(r["file"]).name for r in out["changed_outside"]["files"]] == ["simple_led.kicad_pro"]


def test_the_report_says_when_not_every_file_was_looked_at(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import gate_state

    monkeypatch.setattr(gate_state, "_scan", lambda _: gate_state._Scan(error="too large"))
    assert "too large" in outside_changes.project_report(project / "simple_led.kicad_pcb")["not_compared"]


def test_what_a_failed_call_found_in_a_file_it_overwrote_is_told_by_the_next(tmp_path: Path) -> None:
    path = _saved(tmp_path)
    faults.drift(path)
    with pytest.raises(RuntimeError), outside_changes.tool_call(lambda: []):
        _saved(tmp_path)
        raise RuntimeError
    with pytest.raises(RuntimeError), outside_changes.tool_call(lambda: []):
        raise RuntimeError  # the next call fails too
    with outside_changes.tool_call(lambda: []) as notice:
        assert [r["file"] for r in notice()["files"]] == [str(path)]
    with outside_changes.tool_call(lambda: []) as notice:
        assert notice() is None


@pytest.mark.asyncio
async def test_an_async_writing_tool_carries_the_notice(tmp_path: Path) -> None:
    from boardproof import gate_state

    path = _saved(tmp_path)
    faults.drift(path)

    async def tool(sch_path: str) -> dict:
        return {"ok": True}

    out = await gate_state.attach_gate_field(tool, {"readOnlyHint": False}, gate_state.GateState())(sch_path=str(path))
    assert out["changed_outside"]["count"] == 1


def test_a_result_that_takes_no_notice_leaves_it_for_the_next_call(tmp_path: Path) -> None:
    from boardproof import gate_state

    path = _saved(tmp_path)
    faults.drift(path)

    def listing(directory: str) -> list[str]:
        return [str(_saved(Path(directory)))]

    def answering(directory: str) -> dict:
        return {"ok": True}

    first, second = (gate_state.attach_gate_field(tool, {"readOnlyHint": False}, gate_state.GateState()) for tool in (listing, answering))
    assert first(directory=str(tmp_path)) == [str(path)]
    assert [r["file"] for r in second(directory=str(tmp_path))["changed_outside"]["files"]] == [str(path)]


def test_a_tool_that_may_not_write_leaves_no_entry_for_its_scratch_copy(tmp_path: Path, record: Path) -> None:
    """Issue 702, full run: 23 tools that write no KiCad file of the user save scratch copies through the write layer."""
    from boardproof import gate_state

    scratch = tmp_path / "scratch.kicad_pro"

    def tool(sch_path: str) -> dict:
        write_layer.save_project({"meta": {}}, scratch)  # still there after the call, so only the wrapper decides
        return {"ok": True}

    def tidy_tool(sch_path: str) -> dict:
        write_layer.save_project({"meta": {}}, scratch).unlink()
        return {"ok": True}

    for fn, read_only in ((tool, True), (tidy_tool, False)):
        gate_state.attach_gate_field(fn, {"readOnlyHint": read_only}, gate_state.GateState())(sch_path="x.kicad_sch")
        assert not record.exists(), fn.__name__
    gate_state.attach_gate_field(tool, {"readOnlyHint": False}, gate_state.GateState())(sch_path="x.kicad_sch")
    assert _state(scratch) == SAME


def test_an_entry_added_while_the_entries_are_stored_does_not_fail_the_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = outside_changes._identity
    with outside_changes.tool_call(lambda: []):
        path = _saved(tmp_path)
        entries = outside_changes._call.get().entries

        def late(p: str | Path):  # a thread of the call that is not done yet
            entries.setdefault("late", ({}, None))
            return real(p)

        monkeypatch.setattr(outside_changes, "_identity", late)
    assert _state(path) == SAME
