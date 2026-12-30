"""A child sheet that is a symbolic link (issue 818).

The scratch copy held such a sheet under the name of the file behind the link only. kicad-cli leaves out a sheet it does not
find there and exits 0, so ``diff_schematic`` answered ok with none of the child's nets. The copy must hold every sheet under
the name the project uses, as a plain file, and refuse by name what it cannot resolve.

The project is that of ``tests/test_check_symbol_fields.py`` plus an unconnected resistor R99 on its sheet ``connectors``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import project_check, sheet_authoring, sheet_editing, sheet_tree, write_layer
from boardproof.toolsets import diagnostics, schematic as schematic_toolset
from tests import test_check_symbol_fields as _check
from tests._fixture_copy import copy_fixture
from tests.test_check_project import _lib_table
from tests.test_symbol_libs import _write_lib

CHILD = "connectors.kicad_sch"


def _tools() -> dict:
    mcp = MCPServer("test")
    for module in (schematic_toolset, diagnostics):
        module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this process may not create symbolic links")


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    root = _check.build_template(tmp_path_factory)
    child = root.parent / CHILD
    placed = _tools()["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 127, "y": 127, "ref": "R99", "value": "1k"}])
    assert placed["status"] == "ok", placed
    return root


def _project(template: Path, folder: Path) -> Path:
    copy_fixture(template.parent, folder)
    return folder / template.name


@pytest.fixture
def plain(_template, tmp_path) -> Path:
    return _project(_template, tmp_path / "plain")


def _file_link(project: Path) -> None:
    """``connectors.kicad_sch`` -> ``shared/other.kicad_sch``: the name behind the link is another one."""
    (project.parent / "shared").mkdir()
    shutil.move(project.parent / CHILD, project.parent / "shared" / "other.kicad_sch")
    _link(project.parent / CHILD, project.parent / "shared" / "other.kicad_sch")


def _folder_link(project: Path) -> None:
    """The root's sheet symbol names ``sub/connectors.kicad_sch``, and ``sub`` links to the folder ``real``."""
    (project.parent / "real").mkdir()
    shutil.move(project.parent / CHILD, project.parent / "real" / CHILD)
    _link(project.parent / "sub", project.parent / "real")
    _rename_sheet_file(project, CHILD, f"sub/{CHILD}")


def _rename_sheet_file(sheet: Path, old: str, new: str) -> None:
    root = write_layer.load(sheet)
    for node in root.find_children("sheet"):
        for prop in node.find_children("property"):
            if prop.get_string(1) == old:
                prop.set_value(1, new)
    write_layer.save(root, sheet, sub_sheets=False)


KINDS = {"file": (_file_link, CHILD), "folder": (_folder_link, f"sub/{CHILD}")}


@pytest.fixture(params=list(KINDS))
def linked(request, _template, tmp_path) -> tuple[Path, str]:
    project = _project(_template, tmp_path / "linked")
    make, name = KINDS[request.param]
    make(project)
    return project, name


def _copy(project: Path, scratch: Path) -> Path:
    return sheet_authoring._copy_project(sheet_tree.walk(project), [], scratch)


def _no_links(folder: Path) -> bool:
    return not any(p.is_symlink() for p in folder.rglob("*"))


def test_the_copy_holds_a_linked_sheet_under_the_name_the_project_uses(linked, tmp_path):
    project, name = linked
    copied = _copy(project, tmp_path / "scratch")
    held = copied.parent / name
    assert held.is_file() and held.read_bytes() == (project.parent / name).read_bytes()
    assert _no_links(tmp_path / "scratch")
    tree = sheet_tree.walk(copied)
    assert not tree.problems and not tree.unreferenced, tree.report()
    assert sheet_tree.walk(project).rel(project.parent / name) == name


def _nets(result: dict) -> dict:
    assert result.get("ok") is True, result
    return {k: result["totals"]["nets"][k] for k in ("added", "removed", "renamed", "members_changed")}


NONE = {"added": 0, "removed": 0, "renamed": 0, "members_changed": 0}


def test_diff_schematic_sees_the_nets_of_a_linked_child(plain, linked):
    """The silent omission: the child's nets were reported removed, and against itself never seen."""
    result = _tools()["diff_schematic"](str(plain), str(linked[0]))
    assert _nets(result) == NONE, result
    if linked[1] == CHILD:
        assert result["no_symbol_or_net_differences"] is True, result


def test_diff_schematic_sees_a_wiring_change_inside_two_linked_children(_template, tmp_path):
    before, after = _project(_template, tmp_path / "before"), _project(_template, tmp_path / "after")
    label = [{"kind": "label", "text": "NEW_NET", "x": 127.0, "y": 123.19}]
    done = _tools()["add_labels"](str(after.parent / CHILD), label)
    assert done["status"] == "ok", done
    for project in (before, after):
        _file_link(project)
    result = _tools()["diff_schematic"](str(before), str(after))
    assert result["ok"] is True and result["totals"]["nets"]["renamed"] + result["totals"]["nets"]["added"] > 0, result


def _project_rows(project: Path) -> dict:
    result = _tools()["check_project"](str(project), detail=True)
    assert result.get("covered") is True, result
    return {s["sheet"].removeprefix("sub/"): (s.get("connectivity"), s.get("erc")) for s in result["sheets"]}


def test_check_project_reports_a_linked_child_as_the_unlinked_one(plain, linked):
    wanted, got = _project_rows(plain), _project_rows(linked[0])
    assert set(got) == set(wanted)
    assert [u["reference"] for u in got[CHILD][0]["unconnected_pins"]] == [u["reference"] for u in wanted[CHILD][0]["unconnected_pins"]]
    assert "R99" in str(got[CHILD][0]["unconnected_pins"])
    assert got[CHILD][1] is not None


def test_check_connectivity_names_a_linked_child_as_the_project_does(plain, linked):
    project, name = linked
    tools = _tools()
    wanted, got = tools["check_connectivity"](str(plain)), tools["check_connectivity"](str(project))
    assert got["status"] == "ok" and name in got["sheets"], got
    assert got["connection_issues"] == wanted["connection_issues"], got


@pytest.mark.parametrize("tool, args", [
    ("set_title_block", [[{"title": "x"}]]),
    ("set_properties", [[{"reference": "R30", "set": {"LCSC": "C1"}}]]),
    ("rename_ref", [[{"old": "R30", "new": "R300"}]]),
    ("sync_sheet_pins", []),
])
def test_a_call_that_does_not_write_the_linked_sheet_runs(linked, tool, args):
    result = _tools()[tool](str(linked[0]), *args, dry_run=True)
    assert result.get("status") == "ok", result


def test_a_replacement_reaches_the_copy_under_the_project_name(linked):
    project, name = linked
    tree = sheet_tree.walk(project)
    sheet = (project.parent / name).resolve()
    replacement = write_layer.load(sheet)
    for node in [c for c in replacement.children if not c.is_atom and c.name == "symbol"]:
        replacement.children.remove(node)
    nets = sheet_editing.read_nets(tree, sheet, replacement)
    assert not any(ref in ("R10", "R99") for pins in nets.values() for ref, _pin in pins), nets


def test_sheets_below_a_linked_sheet_and_a_sheet_used_twice(_template, tmp_path):
    project = _project(_template, tmp_path / "p")
    folder = project.parent
    tools = _tools()
    spec = {"file": "leaf.kicad_sch", "name": "Leaf", "x": 152.4, "y": 152.4, "width": 25.4, "height": 25.4,
            "pins": [{"name": "A", "direction": "input"}]}
    made = tools["create_sheets"](str(project), [{"file": "leaf.kicad_sch"}])
    assert made["status"] == "ok", made
    done = tools["add_sheet_symbols"](str(folder / CHILD), [spec], root_sch=str(project))
    assert done["status"] == "ok", done
    _rename_sheet_file(project, "mcu.kicad_sch", CHILD)  # the root now uses the linked sheet twice, each time with its leaf
    _file_link(project)
    shutil.copyfile(folder / "mcu.kicad_sch", folder / "shared" / "leaf.kicad_sch")  # a decoy beside the file behind the link: KiCad does not read it
    copied = _copy(project, tmp_path / "scratch")
    assert (copied.parent / "leaf.kicad_sch").read_bytes() == (folder / "leaf.kicad_sch").read_bytes()
    assert not sheet_tree.walk(copied).problems
    assert len([u for f, u in sheet_tree.walk(copied).uses if f.name == "leaf.kicad_sch"]) == 2
    nets = sheet_editing.nets_from(copied)
    assert any("R99" == ref for pins in nets.values() for ref, _pin in pins), nets


def test_one_file_named_directly_and_through_a_link_is_held_under_both_names(_template, tmp_path):
    project = _project(_template, tmp_path / "p")
    (project.parent / "mcu.kicad_sch").unlink()
    _link(project.parent / "mcu.kicad_sch", project.parent / CHILD)
    tree = sheet_tree.walk(project)
    copied = sheet_authoring._copy_project(tree, [], tmp_path / "scratch")
    for name in (CHILD, "mcu.kicad_sch"):
        assert (copied.parent / name).read_bytes() == (project.parent / CHILD).read_bytes()


def _dead(path: Path) -> None:
    path.unlink()
    _link(path, path.parent / "gone" / path.name)


def _loop(path: Path) -> None:
    path.unlink()
    _link(path, path)


def _pipe(path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("this process may not create symbolic links")
    path.unlink()
    os.mkfifo(path.parent / "pipe")
    _link(path, path.parent / "pipe")


@pytest.mark.parametrize("break_it", [_dead, _loop, _pipe])
def test_a_sheet_link_that_leads_to_no_file_is_refused_by_name(plain, tmp_path, break_it):
    break_it(plain.parent / CHILD)
    with pytest.raises(sheet_authoring.SheetAuthoringError) as caught:
        _copy(plain, tmp_path / "scratch")
    assert caught.value.code == "sheet_tree_incomplete" and CHILD in str(caught.value)
    with pytest.raises(sheet_tree.SheetsNotWhole, match="connectors"):
        sheet_tree.copy_as_kicad_reads(plain, tmp_path / "kicad")
    tools = _tools()
    for result in (tools["check_project"](str(plain)),
                   tools["render_region"](str(plain), 0, 0, 100, 100, str(tmp_path / "out")),
                   tools["add_labels"](str(plain), [{"kind": "label", "text": "N", "x": 50.8, "y": 50.8}], dry_run=True)):
        assert result.get("ok") is False and CHILD in result["reason"], result


def test_a_sheet_name_that_climbs_out_of_a_folder_link_is_refused(_template, tmp_path):
    project = _project(_template, tmp_path / "p")
    (project.parent / "deep" / "down").mkdir(parents=True)
    _link(project.parent / "sub", project.parent / "deep" / "down")
    shutil.copyfile(project.parent / CHILD, project.parent / "deep" / CHILD)
    _rename_sheet_file(project, CHILD, f"sub/../{CHILD}")
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="connectors"):
        _copy(project, tmp_path / "scratch")


@pytest.mark.parametrize("name", ["demo.kicad_pro", "sym-lib-table", "fp-lib-table"])
def test_a_linked_file_beside_the_root_is_followed_or_refused(plain, tmp_path, name):
    name = plain.with_suffix(".kicad_pro").name if name.endswith(".kicad_pro") else name
    path = plain.parent / name
    if not path.exists():
        _lib_table(path, name.replace("-", "_"), '"${KIPRJMOD}/lib"')
    (tmp_path / "other").mkdir()
    shutil.move(path, tmp_path / "other" / "behind")
    _link(path, tmp_path / "other" / "behind")
    copied = _copy(plain, tmp_path / "followed")
    held = copied.parent / name
    assert not held.is_symlink() and held.read_bytes() == path.read_bytes()
    (tmp_path / "other" / "behind").unlink()
    with pytest.raises(sheet_authoring.SheetAuthoringError, match=name.replace(".", r"\.")):
        _copy(plain, tmp_path / "refused")


@pytest.mark.parametrize("dead", [False, True])
def test_a_library_table_row_that_is_a_link_is_reported(tmp_path, dead):
    project, scratch = tmp_path / "p", tmp_path / "s"
    (project / "real").mkdir(parents=True)
    scratch.mkdir()
    if not dead:
        _write_lib(project / "real" / "x.kicad_sym")
    _link(project / "lib.kicad_sym", project / "real" / "x.kicad_sym")
    _lib_table(project / "sym-lib-table", "sym_lib_table", '"${KIPRJMOD}/lib.kicad_sym"')
    problems = project_check._copy_project_libraries(project, scratch)
    assert len(problems) == 1 and "lib.kicad_sym" in problems[0] and "link" in problems[0], problems


@pytest.mark.parametrize("name", ["demo.kicad_pro", "sym-lib-table"])
def test_a_revision_in_which_a_file_beside_the_root_is_a_link_is_not_compared(plain, name):
    name = plain.with_suffix(".kicad_pro").name if name.endswith(".kicad_pro") else name
    path = plain.parent / name
    if path.exists():
        path.unlink()
    _link(path, plain.parent / "elsewhere")

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.symlinks=true", *args],
                       cwd=plain.parent, check=True, capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    path.unlink()
    result = _tools()["diff_schematic"](str(plain), before_revision="HEAD", root_sch=str(plain))
    assert result.get("ok") is False and name in str(result) and "symbolic link" in str(result), result
