"""Two rules of the write layer and the guard for scripts (issue 880).

A call of a read-only tool never replaces a KiCad file it did not create, and no call replaces one it never read. The
tools here are wrong on purpose: they are registered on the real server, so every wrapper of a real tool is around
them. The other writer comes in the middle of the call, through the write layer and outside the call's context.
"""

from __future__ import annotations

import ast
import contextvars
import json
import shutil
from pathlib import Path

import pytest
from mcp import Client

from boardproof import outside_changes, read_guard, write_layer
from boardproof.server import build_server

OTHER = {"meta": {"filename": "other writer"}}


@pytest.fixture(autouse=True)
def _record(tmp_path, monkeypatch):
    monkeypatch.setenv(outside_changes.ENV_VAR, str(tmp_path / "record"))


@pytest.fixture
def project(tmp_path) -> Path:
    return write_layer.save_project({"meta": {"filename": "demo"}}, tmp_path / "demo.kicad_pro")


def _other_writer(path: str) -> None:
    contextvars.Context().run(write_layer.save_project, OTHER, path)


async def _answer(tool, path: Path, *, read_only: bool, argument: str = "pcb_path") -> str:
    mcp = build_server()
    mcp.add_tool(tool, annotations={"readOnlyHint": read_only})
    async with Client(mcp) as client:
        result = await client.call_tool(tool.__name__, {argument: str(path)})
    return json.dumps([result.is_error, [c.text for c in result.content]])


def _on_disk(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("reads", [True, False])
@pytest.mark.asyncio
async def test_a_read_only_call_never_replaces_a_file_it_did_not_create(project, reads):
    def looks(pcb_path: str) -> dict:
        if reads:
            Path(pcb_path).read_bytes()
        _other_writer(pcb_path)
        write_layer.save_project({"mine": 1}, pcb_path)
        return {"status": "ok"}

    answer = await _answer(looks, project, read_only=True)
    assert ("replace_not_allowed" in answer or "file_changed_meanwhile" in answer) and '"ok"' not in answer, answer
    assert _on_disk(project) == OTHER
    assert [p.name for p in project.parent.glob("demo*")] == [project.name]


@pytest.mark.asyncio
async def test_a_read_only_call_is_refused_without_another_writer_too(project):
    def looks(pcb_path: str) -> dict:
        Path(pcb_path).read_bytes()
        write_layer.save_project({"mine": 1}, pcb_path)
        return {"status": "ok"}

    before = project.read_bytes()
    answer = await _answer(looks, project, read_only=True)
    assert "replace_not_allowed" in answer and "read-only" in answer, answer
    assert project.read_bytes() == before


@pytest.mark.asyncio
async def test_a_read_only_call_may_replace_a_file_it_created(tmp_path, project):
    def scratch(pcb_path: str) -> dict:
        copy = Path(pcb_path).with_name("scratch.kicad_pro")
        write_layer.save_project({"first": 1}, copy)
        write_layer.save_project({"second": 2}, copy)
        return {"status": "ok"}

    answer = await _answer(scratch, project, read_only=True)
    assert "ok" in answer and "replace_not_allowed" not in answer, answer
    assert _on_disk(tmp_path / "scratch.kicad_pro") == {"second": 2}


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.asyncio
async def test_no_call_replaces_a_file_it_never_read(project, recorded):
    """``recorded``: the file has an entry in the record of writes, so the notice digests it before the tool runs; that
    digest is no read of the tool's."""
    if recorded:
        with outside_changes.tool_call(lambda: []):
            project.read_bytes()
            write_layer.save_project(_on_disk(project), project)
        assert outside_changes.compare(project)[0] == outside_changes.SAME

    def blind(pcb_path: str) -> dict:
        _other_writer(pcb_path)
        write_layer.save_project({"mine": 1}, pcb_path)
        return {"status": "ok"}

    answer = await _answer(blind, project, read_only=False)
    assert "replace_not_allowed" in answer and "never read" in answer, answer
    assert _on_disk(project) == OTHER


@pytest.mark.asyncio
async def test_a_writing_call_that_read_the_file_is_told_of_the_change(project):
    def proper(pcb_path: str) -> dict:
        Path(pcb_path).read_bytes()
        _other_writer(pcb_path)
        write_layer.save_project({"mine": 1}, pcb_path)
        return {"status": "ok"}

    answer = await _answer(proper, project, read_only=False)
    assert "file_changed_meanwhile" in answer, answer
    assert _on_disk(project) == OTHER


@pytest.mark.asyncio
async def test_what_the_server_reads_to_decide_whether_a_tool_runs_is_no_read_of_the_tool(tmp_path):
    """``sheet_scope`` looks at the project of a sheet argument before the tool runs."""
    for source in (Path(__file__).parent / "fixtures").glob("simple_led.*"):
        shutil.copy(source, tmp_path / source.name)
    pro = tmp_path / "simple_led.kicad_pro"
    before = pro.read_bytes()

    def blind_sheet(sch_path: str) -> dict:
        write_layer.save_project({"mine": 1}, Path(sch_path).with_suffix(".kicad_pro"))
        return {"status": "ok"}

    answer = await _answer(blind_sheet, tmp_path / "simple_led.kicad_sch", read_only=False, argument="sch_path")
    assert "replace_not_allowed" in answer, answer
    assert pro.read_bytes() == before


@pytest.mark.asyncio
async def test_the_digest_of_read_from_is_no_read_of_the_tool(project):
    def export_manufacturing_package(pcb_path: str) -> dict:  # a name of read_from.EXTRA_REPORTING_TOOLS
        write_layer.save_project({"mine": 1}, pcb_path)
        return {"status": "ok"}

    before = project.read_bytes()
    answer = await _answer(export_manufacturing_package, project, read_only=False)
    assert "replace_not_allowed" in answer, answer
    assert project.read_bytes() == before


@pytest.mark.parametrize("name", ["fp-lib-table", "FP-LIB-TABLE", "Sym-Lib-Table"])
def test_a_library_table_is_judged_however_its_name_is_cased(tmp_path, name):
    (tmp_path / name).write_text("", encoding="utf-8")
    with read_guard.guarding():
        assert read_guard.unowned(tmp_path / name) == "never_read"


def _script(path: Path) -> None:
    data = _on_disk(path)
    _other_writer(str(path))
    write_layer.save_project({**data, "mine": 1}, path)


def test_a_script_without_the_context_writes_over_what_was_saved_meanwhile(project):
    _script(project)
    assert _on_disk(project) == {"meta": {"filename": "demo"}, "mine": 1}


def test_a_script_inside_the_context_is_refused_and_the_change_is_kept(project):
    with write_layer.guarded(project), pytest.raises(write_layer.FileChangedError):
        _script(project)
    assert _on_disk(project) == OTHER


def test_the_context_refuses_a_save_of_what_was_loaded_before_it(project):
    data = _on_disk(project)
    _other_writer(str(project))
    with write_layer.guarded(project), pytest.raises(write_layer.UnownedFileError):
        write_layer.save_project(data, project)
    assert _on_disk(project) == OTHER


def test_the_context_lets_a_script_load_and_save(project):
    with write_layer.guarded(project):
        write_layer.save_project({**_on_disk(project), "mine": 1}, project)
    assert _on_disk(project)["mine"] == 1
    assert read_guard.unowned(project) is None  # outside the context nothing is judged


def test_the_context_holds_the_write_lock(project, monkeypatch):
    monkeypatch.setattr(write_layer, "LOCK_TIMEOUT_S", 0.05)

    def other_call() -> None:
        with write_layer.path_lock([project]):
            pass

    with write_layer.guarded(project):
        import threading

        caught: list[BaseException] = []

        def run() -> None:
            try:
                other_call()
            except write_layer.WriteLayerError as exc:
                caught.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
    assert [e.code for e in caught] == ["file_busy"]


def test_replace_file_refuses_a_file_never_read(project, tmp_path):
    new = tmp_path / "new"
    new.write_text("{}", encoding="utf-8")
    before = project.read_bytes()
    with read_guard.guarding(), pytest.raises(write_layer.UnownedFileError):
        write_layer.replace_file(new, project)
    assert project.read_bytes() == before
    assert write_layer.as_lock_refusal(write_layer.UnownedFileError(project, "never_read"))["code"] == "replace_not_allowed"


# A thread starts with an empty context, so what it writes is not judged by the guard. Each place of ``src/`` that starts
# one is named here with what it writes; none writes a KiCad file of the user. A new place is red until it is looked at
# and entered. A child process is not judged either: writers outside the write layer are pinned by
# ``tests/test_write_guard.py`` (``OUTSIDE_WRITERS``).
THREAD_STARTS = {
    "_cancellable_child.py": 1,  # runs the functions of run_cancellable, below
    "_resistance_worker.py": 1,  # waits for the parent to end
    "_width_compare_worker.py": 1,  # the same
    "_width_worker.py": 1,  # the same
    "board_texts.py": 2,  # plots and DRC of scratch copies
    "lib_refresh.py": 1,  # kicad-cli on scratch libraries
    "own_checks.py": 1,  # waits for the parent to end
    "project_rename.py": 1,  # ERC and DRC of scratch copies
    "schematic_import.py": 1,  # a netlist export
    "sheet_current.py": 1,  # reads and compares
    "supervisor.py": 2,  # the pipes of the server process
    "symbol_derive.py": 1,  # measures scratch projects
    "toolsets/routing.py": 1,  # asks which router can run
    "toolsets/verification.py": 3,  # run_cancellable: three read-only copper reports
    "verify_board.py": 3,  # reads the warnings and the copper width; kicad-cli on scratch copies
}
_STARTS_A_THREAD = {"Thread", "Timer", "ThreadPoolExecutor", "ProcessPoolExecutor", "run_in_executor",
                    "start_new_thread", "run_cancellable"}


def test_no_new_place_starts_a_thread_unlooked_at():
    """Ordinary call forms only (``x.Thread(...)``, ``Thread(...)``); a name built to get past the scan is not seen."""
    src = Path(__file__).resolve().parents[1] / "src" / "boardproof"
    found: dict[str, int] = {}
    for file in src.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                if name in _STARTS_A_THREAD:
                    key = file.relative_to(src).as_posix()
                    found[key] = found.get(key, 0) + 1
    assert found == THREAD_STARTS
