"""Issue 534: ``os.replace`` on POSIX looks only at the folder, so every writer of the write layer
silently replaced a read-only file and dropped the mode of the one it wrote.

The real-mode tests run a child process as an unprivileged user (root ignores file modes). The tool
tests run in process and fake ``os.access`` for one file, which is what the layer asks."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import boardproof
from boardproof import write_layer

_UID = 1000
_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode semantics")


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def folder():
    path = Path(tempfile.mkdtemp(prefix="bp534-"))
    os.chmod(path, 0o755)
    yield path
    for dirpath, _d, _f in os.walk(path):
        os.chmod(dirpath, 0o755)
    shutil.rmtree(path, ignore_errors=True)


def _as_unprivileged(script: str, folder: Path) -> dict:
    """Run ``script`` (it prints one JSON line) in a child that cannot ignore file modes."""
    root = os.geteuid() == 0
    if root:
        for dirpath, _dirs, files in os.walk(folder):
            for name in [dirpath, *(os.path.join(dirpath, f) for f in files)]:
                os.chown(name, _UID, _UID)
    env = {**os.environ, "PYTHONPATH": str(Path(boardproof.__file__).resolve().parent.parent), "HOME": str(folder)}
    done = subprocess.run(
        [sys.executable, "-c", script, str(folder)],
        capture_output=True, text=True, env=env, timeout=300, cwd=str(folder),
        **({"user": _UID, "group": _UID} if root else {}),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


# Every writer of the layer on one file of its own kind. Each writer takes (path, verify) and writes "new".
_WRITERS = """
import json, os, stat, sys
from pathlib import Path
from boardproof import write_layer
d = Path(sys.argv[1])

BOARD = '(kicad_pcb (version 20241229) (generator "pcbnew") (paper "{}"))'
SHEET = '(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-1111-1111-1111-111111111111") (paper "{}"))'


def pcb(path, verify):
    write_layer.save(write_layer.parse_string(BOARD.format("A3")), path, verify=verify)


def save_pcb(path, verify):
    write_layer.save_pcb(write_layer.parse_string(BOARD.format("A3")), path, verify=verify)


def sch(path, verify):
    write_layer.save(write_layer.parse_string(SHEET.format("A3")), path, verify=verify)


def pro(path, verify):
    write_layer.save_project({"new": 1}, path, verify=verify)


def table(path, verify):
    write_layer.save_bytes(b"new", path, verify=verify or (lambda p: None))


def replace(path, verify):
    temp = path.with_name("staged.tmp")
    temp.write_text("new")
    if verify:
        verify(temp)
    try:
        write_layer.replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


WRITERS = {"a.kicad_pcb": pcb, "b.kicad_pcb": save_pcb, "c.kicad_sch": sch, "d.kicad_pro": pro,
           "fp-lib-table": table, "e.kicad_sch": replace}
"""

_READ_ONLY = _WRITERS + """
out = {}
for name, writer in WRITERS.items():
    path = d / name
    path.write_text("old")
    os.chmod(path, 0o400)
    seen = []
    try:
        writer(path, None if writer is replace else seen.append)
        out[name] = {"raised": None}
    except PermissionError as exc:
        out[name] = {"raised": getattr(exc, "code", None), "errno": exc.errno, "filename": exc.filename, "text": str(exc)}
    out[name].update(content=path.read_text(), mode=stat.S_IMODE(path.stat().st_mode), verified=len(seen))
out["left"] = sorted(p.name for p in d.iterdir() if p.suffix == ".tmp")
print(json.dumps(out))
"""


@_posix
def test_every_writer_refuses_a_read_only_target_before_any_write(folder):
    got = _as_unprivileged(_READ_ONLY, folder)
    left = got.pop("left")
    for name, result in got.items():
        assert result["raised"] == "file_read_only", (name, result)
        assert result["errno"] == errno.EACCES and result["filename"] == str(folder / name), result
        assert result["text"].startswith("file_read_only: ") and name in result["text"], result
        assert (result["content"], result["mode"], result["verified"]) == ("old", 0o400, 0), (name, result)
    assert left == [], "no temporary file is left"


_KEEP_MODE = _WRITERS + """
os.umask(0o022)
out = {}
for mode in (0o600, 0o640, 0o664, 0o200):
    for name, writer in WRITERS.items():
        path = d / name
        if path.exists():
            os.chmod(path, 0o600)
        path.write_text("old")
        os.chmod(path, mode)
        during = []
        writer(path, lambda temp: during.append(stat.S_IMODE(temp.stat().st_mode)))
        after = stat.S_IMODE(path.stat().st_mode)
        os.chmod(path, 0o600)
        out[f"{name} {mode:o}"] = {"mode": mode, "after": after, "during": during, "changed": path.read_text() != "old"}
print(json.dumps(out))
"""


@_posix
def test_every_writer_keeps_the_mode_and_never_opens_the_temporary_file_wider(folder):
    for name, result in _as_unprivileged(_KEEP_MODE, folder).items():
        assert result["changed"] and result["after"] == result["mode"], (name, result)
        for during in result["during"]:
            if not name.startswith("e.kicad_sch"):  # replace_file takes a temporary file its caller made
                assert during == result["mode"] | stat.S_IRUSR | stat.S_IWUSR, (name, oct(during))


_DURING_CHECKS = _WRITERS + """
out = {}
for name, writer in WRITERS.items():
    path = d / name
    path.write_text("old")
    try:
        writer(path, lambda temp, path=path: os.chmod(path, 0o400))
        out[name] = None
    except PermissionError as exc:
        out[name] = getattr(exc, "code", None)
    assert path.read_text() == "old", name
out["left"] = sorted(p.name for p in d.iterdir() if p.suffix == ".tmp")
print(json.dumps(out))
"""


@_posix
def test_a_target_made_read_only_while_the_checks_ran_is_not_replaced(folder):
    got = _as_unprivileged(_DURING_CHECKS, folder)
    left = got.pop("left")
    assert set(got.values()) == {"file_read_only"}, got
    assert left == []


_NEW_FILE = """
import json, os, stat, sys
from pathlib import Path
from boardproof import write_layer
d = Path(sys.argv[1])
os.umask(0o027)
write_layer.save_project({"new": 1}, d / "new.kicad_pro")
print(json.dumps({"mode": stat.S_IMODE((d / "new.kicad_pro").stat().st_mode)}))
"""


@_posix
def test_a_new_file_still_takes_the_umask_default(folder):
    assert _as_unprivileged(_NEW_FILE, folder) == {"mode": 0o640}


def deny(monkeypatch, *paths):
    """Make ``os.access`` say these files cannot be written (what the layer asks; root may write anything)."""
    real = os.access
    denied = {os.path.realpath(p) for p in paths}

    def access(path, mode, *args, **kwargs):
        if mode & os.W_OK and os.path.realpath(path) in denied:
            return False
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", access)


def state(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


_EMPTY_BOARD = '(kicad_pcb (version 20241229) (generator "pcbnew"))'


def test_the_refusal_result_carries_the_code_and_the_file(tmp_path, monkeypatch):
    target = tmp_path / "x.kicad_pro"
    write_layer.save_project({"old": 1}, target)
    deny(monkeypatch, target)
    with pytest.raises(write_layer.WriteLayerError) as caught:
        write_layer.save_project({}, target)
    result = write_layer.as_lock_refusal(caught.value)
    assert (result["status"], result["ok"], result["code"], result["file"]) == (
        "incomplete", False, "file_read_only", str(target)), result
    assert "writable" in result["hint"]


def test_check_writable_alone_still_accepts_a_read_only_file(tmp_path, monkeypatch):
    # check_writable is also asked about sources that are only read (a checkpoint revision copies them)
    target = tmp_path / "x.kicad_pcb"
    write_layer.save(write_layer.parse_string(_EMPTY_BOARD), target)
    deny(monkeypatch, target)
    write_layer.check_project_writable(target)
    write_layer.check_writable(target)


def test_project_create_overwrite_writes_none_of_the_three_files_if_one_is_read_only(tmp_path, monkeypatch):
    from boardproof.toolsets import project

    assert project._project_create(str(tmp_path), "p")["status"] == "created"
    before = state(tmp_path)
    deny(monkeypatch, tmp_path / "p.kicad_pcb")  # the last one written: without a pre-check two files change
    result = project._project_create(str(tmp_path), "p", width_mm=33.0, overwrite=True)
    assert (result["code"], result["ok"]) == ("file_read_only", False), result
    assert result["file"] == str(tmp_path / "p.kicad_pcb")
    assert state(tmp_path) == before


# --- tools that write several files: every one is checked before the first write ----------------


def touched(folder: Path) -> dict:
    """Bytes, inode and mtime of every KiCad file: a file replaced and then restored still shows."""
    return {str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns)
            for p in sorted(folder.rglob("*")) if p.suffix in (".kicad_sch", ".kicad_pro", ".kicad_pcb")}


@pytest.fixture
def tools() -> dict:
    from tests import test_sheet_pins

    return test_sheet_pins._tools()


def _refused(result: dict, name: str) -> None:
    assert (result["ok"], result["code"]) == (False, "file_read_only"), result
    assert Path(result["file"]).name == name, result


@pytest.fixture
def two_sheets(tmp_path_factory, tmp_path):
    """``demo.kicad_sch`` with the child ``sub.kicad_sch`` (tests/rename_fixture)."""
    from tests import rename_fixture

    return rename_fixture.copy_of(rename_fixture.build(tmp_path_factory.mktemp("bp534")), tmp_path / "p")


def test_rename_net_checks_every_sheet_first_and_still_dry_runs(two_sheets, tools, monkeypatch):
    deny(monkeypatch, two_sheets.parent / "sub.kicad_sch")
    renames = [{"old": "/Sub/CLK", "new": "SCL"}]
    before = touched(two_sheets.parent)
    assert tools["rename_net"](str(two_sheets), renames, dry_run=True)["ok"] is True
    _refused(tools["rename_net"](str(two_sheets), renames), "sub.kicad_sch")
    assert touched(two_sheets.parent) == before


def test_assembly_variants_checks_the_project_file_before_the_sheets(two_sheets, tools, monkeypatch):
    from boardproof import assembly_variants
    from tests import test_assembly_variants

    assert tools["set_properties"](str(two_sheets), [{"reference": "R1", "set": {"LCSC": "C1000"}}])["status"] == "ok"
    found = assembly_variants.propose_assembly_variants(str(two_sheets), test_assembly_variants.SPEC)
    assert found["ok"] is True, found
    deny(monkeypatch, two_sheets.with_suffix(".kicad_pro"))  # written after the sheets
    before = touched(two_sheets.parent)
    _refused(assembly_variants.confirm_assembly_variants(str(two_sheets), found["revision_token"]), "demo.kicad_pro")
    assert touched(two_sheets.parent) == before


def test_rename_property_checks_every_sheet_first(tmp_path_factory, tmp_path, tools, monkeypatch):
    from tests import test_check_symbol_fields as check
    from tests import test_rename_property as base
    from tests._fixture_copy import copy_fixture

    template = check.build_template(tmp_path_factory)
    copy_fixture(template.parent, tmp_path / "proj")
    project = tmp_path / "proj" / template.name
    base._set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    base._set(tools, project, "connectors.kicad_sch", "R10", {"MFR": "Vishay"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    written = sorted(base._sheet_bytes(project))
    before = touched(project.parent)
    for name in ("mcu.kicad_sch", "connectors.kicad_sch"):
        with monkeypatch.context() as patch:
            deny(patch, project.parent / name)
            _refused(tools["confirm_rename_property"](str(project), proposal["revision_token"]), name)
        assert touched(project.parent) == before, (name, written)


@pytest.mark.parametrize("module, items", [
    ("test_set_title_block", [{"title": "Main"}, {"sheet": "sensors.kicad_sch", "title": "Sensors"}]),
    ("test_set_paper", [{"size": "A3"}, {"sheet": "sensors.kicad_sch", "size": "A3"}]),
], ids=["title_block", "paper"])
def test_title_block_and_paper_check_every_sheet_first(tmp_path_factory, tmp_path, monkeypatch, module, items):
    import importlib

    from tests._fixture_copy import copy_fixture

    base = importlib.import_module(f"tests.{module}")
    template = base.template.__wrapped__(tmp_path_factory)
    copy_fixture(template, tmp_path / "proj")
    project = tmp_path / "proj" / "demo.kicad_sch"
    deny(monkeypatch, project.parent / "sensors.kicad_sch")  # the second sheet written
    before = touched(project.parent)
    assert base._set(project, items, dry_run=True)["ok"] is True
    _refused(base._set(project, items), "sensors.kicad_sch")
    assert touched(project.parent) == before


def test_add_sheet_pins_checks_the_parent_before_it_writes_a_child(tmp_path, tools, monkeypatch):
    from tests import test_sheet_pins

    root = test_sheet_pins.build_root(tmp_path, tools)
    spec = [{"sheet": "MCU", "pins": [{"name": "Q", "direction": "output"}]}]  # Q needs a new label in the child
    deny(monkeypatch, root)
    before = touched(root.parent)
    _refused(tools["add_sheet_pins"](str(root), spec), root.name)
    assert touched(root.parent) == before


def test_add_sheet_symbols_checks_the_parent_before_it_writes_a_child(tmp_path, monkeypatch):
    from boardproof import sheet_authoring
    from tests import test_sheet_authoring

    blank = test_sheet_authoring.blank.__wrapped__(tmp_path)
    assert sheet_authoring.create_sheets(str(blank), [{"file": "sensors.kicad_sch"}])["status"] == "ok"
    deny(monkeypatch, blank)
    before = touched(blank.parent)
    _refused(test_sheet_authoring._insert(blank), blank.name)
    assert touched(blank.parent) == before


def test_assign_footprints_checks_every_sheet_it_changes_and_ignores_the_others(two_sheets, tools, monkeypatch):
    from boardproof import sheet_tree

    placed = sorted((ref, Path(file).name) for ref, file in (
        (ref, path) for ref, path in sheet_tree.placed_references(sheet_tree.walk(two_sheets))))
    on_root = next(ref for ref, name in placed if name == two_sheets.name and ref.startswith("R"))
    on_sub = next(ref for ref, name in placed if name == "sub.kicad_sch" and ref.startswith("R"))
    footprint = "Resistor_SMD:R_0603_1608Metric"
    deny(monkeypatch, two_sheets.parent / "sub.kicad_sch")
    before = touched(two_sheets.parent)
    result = tools["assign_footprints"](str(two_sheets), {on_root: footprint, on_sub: footprint})
    _refused(result, "sub.kicad_sch")
    assert result["written_sheets"] == [] and touched(two_sheets.parent) == before
    result = tools["assign_footprints"](str(two_sheets), {on_root: footprint})  # sub is not changed: no refusal
    assert result["status"] == "ok", result


def test_a_schematic_tool_refuses_before_it_writes_its_temporary_file(two_sheets, tools, monkeypatch):
    deny(monkeypatch, two_sheets)
    before = touched(two_sheets.parent)
    names = sorted(p.name for p in two_sheets.parent.iterdir())
    from boardproof.toolsets import schematic

    staged: list = []  # the refusal comes before the temporary file is written and checked
    monkeypatch.setattr(schematic, "_verify_schematic_write", lambda *a, **k: staged.append(a) or {})
    result = tools["add_labels"](str(two_sheets), [{"kind": "label", "text": "SPARE", "x": 50.8, "y": 50.8}])
    assert "file_read_only" in json.dumps(result), result
    assert touched(two_sheets.parent) == before and sorted(p.name for p in two_sheets.parent.iterdir()) == names
    assert staged == []


# --- copies the tool saves into stay writable although the source is read-only ------------------


@pytest.fixture
def read_only_board(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    board = src / "b.kicad_pcb"
    write_layer.save(write_layer.parse_string(_EMPTY_BOARD), board)
    write_layer.save_project({}, board.with_suffix(".kicad_pro"))
    for file in src.iterdir():
        os.chmod(file, 0o444)
    yield board
    for file in src.iterdir():
        os.chmod(file, 0o644)


def test_the_routing_trial_copy_of_a_read_only_board_takes_writes(read_only_board, tmp_path):
    from boardproof.toolsets import routing

    routing._trial_copy(read_only_board, tmp_path / "trial")
    assert all(_mode(p) & stat.S_IWUSR for p in (tmp_path / "trial").iterdir())


def test_the_pour_step_scratch_copy_of_a_read_only_board_takes_writes(read_only_board, tmp_path):
    from boardproof import pour_step

    copy = pour_step._scratch_copy(read_only_board, tmp_path / "scratch")
    assert all(_mode(p) & stat.S_IWUSR for p in copy.parent.iterdir())


def test_the_rung_runner_working_copy_of_a_read_only_input_takes_writes(tmp_path):
    from tests import test_rung_runner as base

    project = base.project.__wrapped__(tmp_path)
    for file in project.iterdir():
        os.chmod(file, 0o444)
    modes = []

    def backend(board, params, timeout_s, log):
        modes.extend(_mode(p) for p in board.parent.iterdir() if p.is_file())
        return {"status": "ok"}

    base.make_run(project, tmp_path, backend=backend)
    assert modes and all(mode & stat.S_IWUSR for mode in modes), [oct(m) for m in modes]


def test_a_sheet_editing_tool_and_a_board_tool_answer_with_the_code(two_sheets, tools, monkeypatch):
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import placement

    sheet = two_sheets.parent / "sub.kicad_sch"
    board = two_sheets.with_suffix(".kicad_pcb")
    mcp = MCPServer("t")
    placement.build(mcp)
    board_tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
    deny(monkeypatch, sheet, board)
    before = touched(two_sheets.parent)
    reference = next(p.get_string(1) for s in write_layer.load(sheet).find_children("symbol")
                     for p in s.find_children("property") if p.get_string(0) == "Reference" and p.get_string(1)[0] == "R")
    edited = tools["set_properties"](str(sheet), [{"reference": reference, "set": {"MFR": "Yageo"}}], root_sch=str(two_sheets))
    _refused(edited, "sub.kicad_sch")
    moved = board_tools["move_reference_designators_to_layer"](str(board), [], "F.Fab")
    _refused(moved, board.name)
    assert touched(two_sheets.parent) == before


# --- fix_annotation writes in two phases: every sheet of both is checked before the first write ---


@pytest.fixture
def two_phases(tmp_path):
    """A reused sheet (per-use phase writes sub) with a duplicated power symbol on the root (repair phase
    writes root)."""
    from tests import test_fix_annotation_erc as erc
    from tests import test_fix_annotation_per_use as per_use

    root, sub = per_use.reused.__wrapped__(tmp_path)
    erc._place(erc.tools.__wrapped__(), root,
               ("power:GND", "#PWR01", 50.8, 50.8, {}), ("power:GND", "#PWR01", 76.2, 50.8, {}))
    return root, sub


@pytest.mark.parametrize("read_only", ["sub", "root"], ids=["reused_sheet", "repaired_sheet"])
def test_fix_annotation_writes_no_sheet_when_a_reused_sheet_is_read_only(two_phases, tools, monkeypatch, read_only):
    root, sub = two_phases
    target = sub if read_only == "sub" else root
    deny(monkeypatch, target)
    before = touched(root.parent)
    result = tools["fix_annotation"](str(root))
    _refused(result, target.name)
    assert touched(root.parent) == before


def test_fix_annotation_writes_both_phases_when_the_read_only_sheet_is_not_written(two_phases, tools, monkeypatch):
    from boardproof import sheet_authoring
    from tests import test_fix_annotation_per_use as per_use

    root, sub = two_phases
    assert sheet_authoring.create_sheets(str(root), [{"file": "other.kicad_sch"}])["status"] == "ok"
    assert sheet_authoring.add_sheet_symbols(
        str(root), [{"file": "other.kicad_sch", "name": "Other", "x": 152.4, "y": 50.8, "pins": per_use.PIN}])["status"] == "ok"
    other = root.parent / "other.kicad_sch"
    deny(monkeypatch, other)
    before = touched(root.parent)
    result = tools["fix_annotation"](str(root))
    assert result["status"] == "ok" and result["per_use"]["count"] == 4, result
    after = touched(root.parent)
    assert {name for name in before if after[name] != before[name]} == {root.name, sub.name}


def test_assembly_variants_refuses_a_read_only_board_before_the_sheets(two_sheets, tools, monkeypatch):
    from boardproof import assembly_variants
    from tests import test_assembly_variants

    assert tools["set_properties"](str(two_sheets), [{"reference": "R1", "set": {"LCSC": "C1000"}}])["status"] == "ok"
    found = assembly_variants.propose_assembly_variants(str(two_sheets), test_assembly_variants.SPEC)
    assert found["ok"] is True, found
    board = two_sheets.with_suffix(".kicad_pcb")
    deny(monkeypatch, board)  # written last, and its restore would have to write it too
    before = touched(two_sheets.parent)
    _refused(assembly_variants.confirm_assembly_variants(str(two_sheets), found["revision_token"]), board.name)
    assert touched(two_sheets.parent) == before


def test_the_rerun_working_copy_of_a_read_only_input_takes_writes(tmp_path):
    from boardproof import rung_runner
    from tests import test_rung_runner as base

    project = base.project.__wrapped__(tmp_path)
    for file in project.iterdir():
        os.chmod(file, 0o444)  # the frozen copy keeps these modes, and the re-run copies the frozen one
    report, clock = base.make_run(project, tmp_path)
    modes = []

    def backend(board, params, timeout_s, log):
        modes.extend(_mode(p) for p in board.parent.iterdir() if p.is_file())
        return {"status": "ok"}

    rung_runner.rerun_attempt(report["run_dir"], 2, backend=backend, gate=lambda b: dict(base.PASS), clock=clock)
    assert modes and all(mode & stat.S_IWUSR for mode in modes), [oct(m) for m in modes]


def test_the_routing_trial_copy_takes_writes_to_read_only_library_tables(read_only_board, tmp_path):
    from boardproof.toolsets import routing

    tables = [read_only_board.parent / name for name in ("fp-lib-table", "sym-lib-table")]
    for table in tables:
        write_layer.save_bytes(b"(table)", table, verify=lambda p: None)
        os.chmod(table, 0o444)
    routing._trial_copy(read_only_board, tmp_path / "trial")
    for table in tables:
        assert _mode(tmp_path / "trial" / table.name) & stat.S_IWUSR, table.name


# --- a staged temporary file is never more open than its target, not even before the chmod --------


_STAGED = """
import json, os, stat, sys
from pathlib import Path
from boardproof import write_layer
d = Path(sys.argv[1])
os.umask(0o022)
created = {}
real_chmod = os.chmod


def spy(path, mode, *args, **kwargs):
    if str(path).endswith(".tmp"):
        created.setdefault(str(path), stat.S_IMODE(os.stat(path).st_mode))  # before its first chmod
    return real_chmod(path, mode, *args, **kwargs)


(d / "a.kicad_pro").write_text("old")
(d / "fp-lib-table").write_text("old")
real_chmod(d / "a.kicad_pro", 0o600)
real_chmod(d / "fp-lib-table", 0o600)
os.chmod = spy
write_layer.save_project({"new": 1}, d / "a.kicad_pro")
write_layer.save_bytes(b"new", d / "fp-lib-table", verify=lambda p: None)
print(json.dumps({"created": list(created.values())}))
"""


@_posix
def test_a_temporary_file_is_created_no_wider_than_owner_read_write(folder):
    assert _as_unprivileged(_STAGED, folder) == {"created": [0o600, 0o600]}


@_posix
def test_the_schematic_tools_temporary_file_is_no_wider_than_the_sheet(two_sheets, tools, monkeypatch):
    from boardproof.toolsets import schematic

    os.chmod(two_sheets, 0o600)
    seen = []
    real = schematic._verify_schematic_write

    def spy(path, tmp, *args, **kwargs):
        seen.append(_mode(tmp))
        return real(path, tmp, *args, **kwargs)

    monkeypatch.setattr(schematic, "_verify_schematic_write", spy)
    old = os.umask(0o022)
    try:
        result = tools["add_labels"](str(two_sheets), [{"kind": "label", "text": "SPARE", "x": 50.8, "y": 50.8}])
    finally:
        os.umask(old)
    assert result["status"] == "ok", result
    assert seen == [0o600] and _mode(two_sheets) == 0o600


def test_storing_the_fill_of_a_read_only_board_answers_file_read_only(tmp_path, monkeypatch):
    from boardproof import pour_step
    from boardproof import zone_refill

    board = tmp_path / "b.kicad_pcb"
    write_layer.save(write_layer.parse_string(_EMPTY_BOARD), board)
    # issue 480: a fill is not stored for a board without its own project file
    write_layer.save_project({"net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}}, board.with_suffix(".kicad_pro"))
    before = board.read_bytes()
    # no zone and no kicad-cli needed: the steps before the save are not under test
    monkeypatch.setattr(zone_refill, "_zone_uuids", lambda tree: ["z"])
    monkeypatch.setattr(zone_refill, "_write", lambda src, dest, fill: board)
    monkeypatch.setattr(zone_refill, "_verify", lambda *a: {"zones": {}})
    deny(monkeypatch, board)
    result = pour_step.store_refilled_fill(board, fill=lambda p: None)
    assert (result["ok"], result["code"]) == (False, "file_read_only"), result
    assert board.read_bytes() == before


def test_fix_annotation_checks_every_sheet_when_the_library_has_no_plan_step(two_phases, tools, monkeypatch):
    from kicad_tools.cli import sch_fix_annotation as module

    root, sub = two_phases
    monkeypatch.delattr(module, "_apply_plan_to_texts")
    deny(monkeypatch, sub)
    before = touched(root.parent)
    _refused(tools["fix_annotation"](str(root)), sub.name)
    assert touched(root.parent) == before
