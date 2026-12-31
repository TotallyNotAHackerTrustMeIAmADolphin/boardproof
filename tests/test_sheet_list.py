"""rename_sheet keeps the list of sheet names in the .kicad_pro in step (GitHub issue 701, point 1).

KiCad writes ``"sheets": [[uuid, name], ...]`` at every save of the schematic (``eeschema/files-io.cpp``, ``SCH_EDIT_FRAME::saveProject``);
kicad-cli does not. The list of these projects is written as KiCad writes it, through ``write_layer.save_project``.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

import pytest

from boardproof import kicad_cli, outside_changes, sheet_editing as se, sheet_list, sheet_tree, write_layer
from tests import _kicad_faults as faults, sheet_symbol_fixture as F
from tests.rename_fixture import children, copy_of, snapshot, tools as make_tools


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    root = F.build(tmp_path_factory.mktemp("t701"))
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    own = write_layer.load(root).find_children("uuid")[0].get_string(0)
    data["sheets"] = [[own, root.stem], *([se._uuid(s).upper(), sheet_tree.sheet_name_property(s)] for s in children(root, "sheet"))]
    data["text_variables"] = {"MAKER": "Müller Ω"}
    write_layer.save_project(data, pro)
    return root


@pytest.fixture
def root(template, tmp_path) -> Path:
    return copy_of(template, tmp_path / "p")


def _data(root: Path) -> dict:
    return json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))


def _edit(root: Path, **changes) -> None:
    write_layer.save_project({**_data(root), **changes}, root.with_suffix(".kicad_pro"))


def _rename(root: Path, **more) -> dict:
    return make_tools()["rename_sheet"](str(root), [{"sheet": "A", "new": "Input stage"}], **more)


def test_a_rename_with_a_linked_project_file_writes_nothing(root):
    pro = root.with_suffix(".kicad_pro")
    target = pro.with_name("elsewhere.json")
    os.replace(pro, target)
    try:
        pro.symlink_to(target)
    except OSError:
        pytest.skip("no symbolic links here")
    before = root.read_bytes(), target.read_bytes()
    result = _rename(root)
    assert result.get("code") == "linked_file", result
    assert (root.read_bytes(), target.read_bytes()) == before


def test_the_name_changes_in_the_list_and_nothing_else_in_the_project_file(root):
    before = _data(root)
    preview = _rename(root, dry_run=True)
    assert preview["project_file"] == {"file": "demo.kicad_pro", "sheet_list": "would_update", "entries": 1} and _data(root) == before, preview
    result = _rename(root)
    assert result["ok"] is True and result["project_file"] == {"file": "demo.kicad_pro", "sheet_list": "updated", "entries": 1}, result
    expected = [[uid, "Input stage" if name == "A" else name] for uid, name in before["sheets"]]
    assert expected != before["sheets"] and _data(root) == {**before, "sheets": expected}


def test_a_sheet_the_list_does_not_hold_is_named_and_the_file_stays(root):
    _edit(root, sheets=[e for e in _data(root)["sheets"] if e[1] != "A"])
    raw = root.with_suffix(".kicad_pro").read_bytes()
    out = _rename(root)
    assert out["ok"] is True and out["project_file"]["sheet_list"] == "not_updated" and "not in the list" in out["project_file"]["reason"], out
    assert root.with_suffix(".kicad_pro").read_bytes() == raw


def test_a_name_the_sheet_already_has_repairs_a_stale_list(root):
    """The state the tool left behind before issue 701: the sheet has the new name, the list the old one."""
    tools, good = make_tools(), _data(root)
    stale = [[uid, "OLD" if name == "A" else name] for uid, name in good["sheets"]]
    _edit(root, sheets=stale)
    sheet = root.read_bytes()
    preview = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "A"}], dry_run=True)
    assert preview["written"] is False and preview["project_file"]["sheet_list"] == "would_update" and _data(root)["sheets"] == stale, preview
    out = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "A"}])
    assert out["ok"] is True and out["written"] is True and out["project_file"]["sheet_list"] == "updated", out
    assert _data(root) == good and root.read_bytes() == sheet
    _edit(root, sheets=stale)
    out = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "A"}, {"sheet": "B", "new": "B2"}])
    assert out["ok"] is True and out["project_file"]["entries"] == 2, out
    assert _data(root)["sheets"] == [[uid, "B2" if name == "B" else name] for uid, name in good["sheets"]]


def test_the_project_file_of_another_root_is_named(root):
    """No kicad-cli: the sheet is read with itself as root, and the project file in the folder belongs to the real root."""
    child = root.parent / "a.kicad_sch"
    change = sheet_list.plan(sheet_tree.walk(child), child.resolve(), {"11111111-1111-4111-8111-111111111111": "Z"})
    assert change.data is None and change.report["sheet_list"] == "not_updated" and root.with_suffix(".kicad_pro").name in change.report["reason"], change.report


def test_other_projects_that_hold_the_sheet_or_may_are_named(root):
    """No kicad-cli: two more projects in the folder use the child sheet; one of them has a sheet symbol without its file."""
    for name in ("other", "torn"):
        shutil.copyfile(root, root.with_name(f"{name}.kicad_sch"))
        shutil.copyfile(root.with_suffix(".kicad_pro"), root.with_name(f"{name}.kicad_pro"))
    torn = write_layer.load(root.with_name("torn.kicad_sch"))
    write_layer.set_string(next(p for p in se._kids(se._kids(torn, "sheet")[1], "property") if p.get_string(0) == "Sheetfile"), 1, "gone.kicad_sch")
    write_layer.save(torn, root.with_name("torn.kicad_sch"), sub_sheets=False)
    change = sheet_list.plan(sheet_tree.walk(root), (root.parent / "a.kicad_sch").resolve(), {"11111111-1111-4111-8111-111111111111": "Z"})
    assert change.report["file"] == "demo.kicad_pro" and change.report["other_project_files"] == ["other.kicad_pro", "torn.kicad_pro"], change.report


def test_a_project_file_another_call_is_writing_is_waited_for(root, monkeypatch):
    pro, before = root.with_suffix(".kicad_pro"), snapshot(root)
    monkeypatch.setattr(write_layer, "LOCK_TIMEOUT_S", 0.2)
    taken, release = threading.Event(), threading.Event()

    def holder() -> None:
        with write_layer.path_lock([pro]):
            taken.set()
            release.wait(60)
    thread = threading.Thread(target=holder)
    thread.start()
    assert taken.wait(5)
    try:
        out = _rename(root)
    finally:
        release.set()
        thread.join(10)
    assert out["ok"] is False and out["code"] == "file_busy" and out["never_started"] is True, out
    assert snapshot(root) == before


def test_a_failed_project_file_write_restores_the_sheet(root, monkeypatch):
    """The sheet is written first; another program changes the project file before the second write."""
    before = snapshot(root)
    real = sheet_list.save_names

    def late(change):
        monkeypatch.setattr(change, "raw", change.raw + b" ")
        real(change)
    monkeypatch.setattr(sheet_list, "save_names", late)
    out = _rename(root)
    assert out["ok"] is False and out["code"] == "write_not_verified" and out["written"] is False and "project_file_unchanged" in out["reason"], out
    assert snapshot(root) == before


def test_a_sheet_that_cannot_be_restored_is_said(root, monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("no")
    monkeypatch.setattr(sheet_list, "save_names", refuse)
    monkeypatch.setattr(write_layer, "restore", refuse)
    out = _rename(root)
    assert out["ok"] is False and out["code"] == "restore_failed", out
    assert out["written"] is True and out["restore_failed"] == [root.name], out


@pytest.mark.parametrize("hold", ["lock", "mode"])
def test_a_project_file_that_cannot_be_written_refuses_before_the_sheet_is(root, monkeypatch, hold):
    pro = root.with_suffix(".kicad_pro")
    if hold == "lock":
        (pro.parent / f"~{pro.name}.lck").write_text("{}", encoding="utf-8")
    else:
        real = write_layer.check_not_read_only

        def check(*paths):
            if pro.resolve() in [Path(p).resolve() for p in paths]:
                raise write_layer.ReadOnlyFileError(str(pro))
            real(*paths)
        monkeypatch.setattr(write_layer, "check_not_read_only", check)
    before, saved = snapshot(root), []
    real_save = write_layer.save
    monkeypatch.setattr(write_layer, "save", lambda node, path, **more: (saved.append(Path(path).resolve()), real_save(node, path, **more))[1])
    out = _rename(root)
    assert root.resolve() not in saved, "refused only after the sheet was written"
    assert out["ok"] is False and out["code"] == ("file_open_in_kicad" if hold == "lock" else "file_read_only"), out
    assert snapshot(root) == before


def test_what_the_plan_leaves_alone(root):
    """No kicad-cli: a list that is not as KiCad writes it, a uuid two sheet files share, and no project file."""
    tree = sheet_tree.walk(root)
    uid = next(se._uuid(s) for s in children(root, "sheet") if sheet_tree.sheet_name_property(s) == "A")
    pro = root.with_suffix(".kicad_pro")
    other = next(f for f in tree.files if f.resolve() != root.resolve())
    shared = sheet_list.plan(tree, other.resolve(), {uid: "Z"})  # asked for another file: the root has that uuid too
    assert shared.data is None and "same uuid" in shared.report["reason"]
    for sheets in ({}, [["x"]], [[uid, 3]]):
        _edit(root, sheets=sheets)
        change = sheet_list.plan(tree, root.resolve(), {uid: "Z"})
        assert change.data is None and change.report["sheet_list"] == "not_updated" and "not as KiCad writes it" in change.report["reason"], sheets
    _edit(root, sheets=[[uid, "A"]])
    target = pro.with_name("elsewhere.json")
    os.replace(pro, target)
    pro.symlink_to(target)
    # changed on purpose (issue 811): until then the list was written through the link; now every writer refuses one
    before = target.read_bytes()
    with pytest.raises(write_layer.LinkedFileError):
        sheet_list.save_names(sheet_list.plan(tree, root.resolve(), {uid: "Z"}))
    assert pro.is_symlink() and target.read_bytes() == before
    os.unlink(pro)
    assert sheet_list.plan(tree, root.resolve(), {uid: "Z"}).report["sheet_list"] == "no_project_file"


def test_a_key_that_stands_twice_is_not_dropped():
    with pytest.raises(ValueError):
        json.loads('{"a": 1, "a": 2}', object_pairs_hook=sheet_list._pairs)


def test_kicad_cli_does_not_write_the_list(root, tmp_path):
    """Measured: the netlist export leaves the project file as it is, so only the editor's save would have renewed the list."""
    raw = root.with_suffix(".kicad_pro").read_bytes()
    kicad_cli.export_netlist(root, tmp_path / "out.net")
    assert root.with_suffix(".kicad_pro").read_bytes() == raw


@pytest.fixture
def record(tmp_path, monkeypatch) -> None:
    """The record of written files (issue 702), which the test configuration turns off, in a folder of its own."""
    monkeypatch.setenv(outside_changes.ENV_VAR, str(tmp_path / "record"))
    monkeypatch.setattr(outside_changes, "default_dir", lambda: tmp_path / "default")
    monkeypatch.setattr(outside_changes, "_distrusted", set())
    monkeypatch.setattr(outside_changes, "_undelivered", {})


def test_the_sheet_and_the_project_file_are_recorded_and_a_change_from_outside_is_named(root, record):
    from tests.test_sheet_pins import _wrapped

    rename, pro = _wrapped()["rename_sheet"], root.with_suffix(".kicad_pro")
    first = rename(str(root), [{"sheet": "A", "new": "A2"}])
    assert first["project_file"]["sheet_list"] == "updated" and outside_changes.KEY not in first, first
    assert [outside_changes.compare(f)[0] for f in (root, pro)] == [outside_changes.SAME] * 2
    for file in (root, pro):
        faults.drift(file)
    out = rename(str(root), [{"sheet": "A2", "new": "A3"}])
    assert out["ok"] is True and {Path(f["file"]).name for f in out[outside_changes.KEY]["files"]} == {root.name, pro.name}, out
    assert [outside_changes.compare(f)[0] for f in (root, pro)] == [outside_changes.SAME] * 2
