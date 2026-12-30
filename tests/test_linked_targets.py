"""No writer replaces or writes through a symbolic link (issue 811).

The write layer refuses a linked target by name: ``linked_board`` for a board, ``linked_file`` for
any other file. A file that a call read through a link is refused under its own name too, because
the sheet walk resolves paths and a write of the result would change a file the caller did not name.
A linked folder above the file is not a linked target.

Creating a link needs a right on Windows (Developer Mode or an elevated process) that a test may not
have; without it these tests skip.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import apply_revision, checkpoint, sheet_list, sheet_tree, write_layer, zone_refill
from boardproof.sourcing import asset_fetch, footprint_gen
from boardproof.toolsets import placement as placement_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests import test_check_symbol_fields as _check
from tests import test_fix_annotation_per_use as _per_use
from tests._fixture_copy import copy_fixture

OLD = b"the content of the file the link points to\n"


def _link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this process may not create symbolic links")


def _linked_file(tmp_path: Path, name: str, where: str) -> tuple[Path, Path]:
    """``(link, target)``: ``proj/<name>`` linking to a file inside or outside ``proj``."""
    folder = tmp_path / "proj"
    other = folder / "real" if where == "inside" else tmp_path / "other"
    other.mkdir(parents=True, exist_ok=True)
    folder.mkdir(exist_ok=True)
    target = other / name
    target.write_bytes(OLD)
    link = folder / name
    _link(link, target)
    return link, target


def _accept(temp: Path) -> None:
    pass


KINDS = {
    "b.kicad_pcb": lambda p: write_layer.save(SExp("kicad_pcb"), p),
    "s.kicad_sch": lambda p: write_layer.save(SExp("kicad_sch"), p),
    "p.kicad_pro": lambda p: write_layer.save_project({"meta": {"version": 3}}, p),
    "r.kicad_dru": lambda p: write_layer.save_bytes(b"(version 1)\n", p, verify=_accept),
    "f.kicad_mod": lambda p: write_layer.save(SExp("footprint"), p),
    "y.kicad_sym": lambda p: write_layer.save(SExp("kicad_symbol_lib"), p),
}


def _code(name: str) -> str:
    return "linked_board" if name.endswith(".kicad_pcb") else "linked_file"


def _untouched(link: Path, target: Path) -> None:
    assert link.is_symlink() and target.read_bytes() == OLD
    assert not [p for p in link.parent.iterdir() if p.name.endswith(".tmp")], "no temporary file is left"


@pytest.mark.parametrize("where", ["inside", "outside"])
@pytest.mark.parametrize("name", list(KINDS))
def test_the_layer_refuses_a_linked_target_of_every_kind(tmp_path, name, where):
    link, target = _linked_file(tmp_path, name, where)
    with pytest.raises(write_layer.WriteLayerError) as caught:
        KINDS[name](link)
    assert caught.value.code == _code(name) and str(link) in str(caught.value)
    _untouched(link, target)


def test_a_dangling_link_is_refused(tmp_path):
    link = tmp_path / "b.kicad_pcb"
    _link(link, tmp_path / "gone.kicad_pcb")
    with pytest.raises(write_layer.WriteLayerError) as caught:
        KINDS["b.kicad_pcb"](link)
    assert caught.value.code == "linked_board" and link.is_symlink() and not (tmp_path / "gone.kicad_pcb").exists()


def test_a_linked_folder_above_the_file_is_not_a_linked_target(tmp_path):
    (tmp_path / "real").mkdir()
    _link(tmp_path / "folder", tmp_path / "real")
    KINDS["p.kicad_pro"](tmp_path / "folder" / "p.kicad_pro")
    KINDS["r.kicad_dru"](tmp_path / "folder" / "r.kicad_dru")
    assert (tmp_path / "real" / "p.kicad_pro").is_file() and (tmp_path / "real" / "r.kicad_dru").is_file()


def test_a_target_that_becomes_a_link_while_the_checks_run_is_refused_before_the_move(tmp_path):
    path, elsewhere = tmp_path / "r.kicad_dru", tmp_path / "elsewhere"
    write_layer.save_bytes(OLD, path, verify=_accept)
    elsewhere.write_bytes(OLD)

    def swap(temp: Path) -> None:
        path.unlink()
        _link(path, elsewhere)

    with pytest.raises(write_layer.WriteLayerError) as caught:
        write_layer.save_bytes(b"(version 1)\n", path, verify=swap)
    assert caught.value.code == "linked_file"
    _untouched(path, elsewhere)


def test_the_sheet_tree_names_a_linked_sheet_and_the_project_of_a_linked_root(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "real"), "demo")
    sheet = Path(made["schematic_path"])
    (tmp_path / "proj").mkdir()
    link = tmp_path / "proj" / "demo.kicad_sch"
    _link(link, sheet)
    tree = sheet_tree.walk(link)
    assert tree.named(sheet) == link and tree.named(sheet.with_suffix(".kicad_pro")) == link
    assert tree.named(sheet.with_suffix(".kicad_pcb")) == sheet.with_suffix(".kicad_pcb")


def _tools(*modules) -> dict:
    mcp = MCPServer("test")
    for module in modules:
        module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    return _check.build_template(tmp_path_factory)


@pytest.fixture
def project(_template, tmp_path) -> Path:
    """The root sheet of a project whose sheet ``connectors.kicad_sch`` carries the field LCSC."""
    copy_fixture(_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _template.name


def _move_behind_a_link(path: Path, folder: Path) -> Path:
    folder.mkdir(exist_ok=True)
    target = folder / path.name
    shutil.move(path, target)
    _link(path, target)
    return target


def _sheets(project: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in project.parent.glob("*.kicad_*")}


@pytest.mark.parametrize("where", ["inside", "outside"])
def test_a_linked_child_sheet_refuses_the_propose_and_nothing_is_written(project, where):
    folder = project.parent / "shared" if where == "inside" else project.parent.parent / "shared"
    link = project.parent / "connectors.kicad_sch"
    target = _move_behind_a_link(link, folder)
    before = _sheets(project), target.read_bytes()
    tools = _tools(schematic_toolset)
    result = tools["propose_rename_property"](str(project), "LCSC", "LCSC Part")
    # a sheet behind a link that leaves the project folder is already outside the project for the tree walk
    expected = "linked_file" if where == "inside" else "sheet_tree_incomplete"
    assert result.get("code") == expected and not result.get("revision_token"), result
    assert "connectors.kicad_sch" in result["reason"], result
    assert (_sheets(project), target.read_bytes()) == before


@pytest.mark.parametrize("dry_run", [False, True])
def test_one_linked_sheet_of_two_leaves_both_unwritten(project, dry_run):
    target = _move_behind_a_link(project.parent / "connectors.kicad_sch", project.parent / "shared")
    before = _sheets(project), target.read_bytes()
    result = _tools(schematic_toolset)["set_title_block"](
        str(project), [{"title": "new"}, {"sheet": "connectors.kicad_sch", "title": "new"}], dry_run=dry_run)
    assert (_sheets(project), target.read_bytes()) == before
    assert result["ok"] is False and result.get("code") == "linked_file", result


def test_a_link_made_after_the_proposal_leaves_every_sheet(project):
    tools = _tools(schematic_toolset)
    proposal = tools["propose_rename_property"](str(project), "LCSC", "LCSC Part")
    assert proposal["ok"] is True, proposal
    target = _move_behind_a_link(project.parent / "connectors.kicad_sch", project.parent / "shared")
    before = _sheets(project), target.read_bytes()
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False, result  # as drift of the project, or by the link
    assert (_sheets(project), target.read_bytes()) == before


@pytest.mark.parametrize("tool, args", [
    ("set_properties", [[{"reference": "R10", "set": {"LCSC": "C9"}}]]),
    ("add_labels", [[{"kind": "label", "text": "NET9", "x": 50.8, "y": 50.8}]]),
])
def test_a_writer_of_the_linked_sheet_names_the_link(project, tool, args):
    link = project.parent / "connectors.kicad_sch"
    target = _move_behind_a_link(link, project.parent / "shared")
    before = target.read_bytes()
    result = _tools(schematic_toolset)[tool](str(link), *args)
    assert result.get("code") == "linked_file" and str(link) in result["reason"], result
    assert link.is_symlink() and target.read_bytes() == before


@pytest.mark.parametrize("tool, args", [
    ("rename_ref", [[{"old": "R10", "new": "R11"}]]),
    ("set_paper", [[{"sheet": "connectors.kicad_sch", "size": "A3"}]]),
    ("set_title_block", [[{"sheet": "connectors.kicad_sch", "title": "new"}]]),
])
def test_a_project_wide_writer_that_picks_the_linked_sheet_names_the_link(project, tool, args):
    link = project.parent / "connectors.kicad_sch"
    target = _move_behind_a_link(link, project.parent / "shared")
    before = _sheets(project), target.read_bytes()
    result = _tools(schematic_toolset)[tool](str(project), *args)
    assert result.get("code") == "linked_file" and str(link) in result["reason"], result
    assert (_sheets(project), target.read_bytes()) == before


@pytest.mark.parametrize("linked", ["demo.kicad_pcb", "demo.kicad_sch"])
def test_the_propose_of_a_revision_pair_refuses_a_linked_first_argument(tmp_path, linked):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    link = Path(made["project_path"]).with_name(linked)
    target = _move_behind_a_link(link, tmp_path / "other")
    before = target.read_bytes()
    if linked.endswith(".kicad_pcb"):
        result = zone_refill.propose_zone_refill(link)
        assert result["code"] == "linked_board", result
    else:
        result = _tools(schematic_toolset)["propose_label_stubs"](str(link), [{"reference": "R1"}])
        assert result["code"] == "linked_file", result
    assert result["status"] == "error" and not result["revision_token"], result
    assert link.is_symlink() and target.read_bytes() == before and not list((tmp_path / "proj").parent.glob("proj_*"))


def test_apply_revision_still_names_the_link(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    link = Path(made["pcb_path"])
    _move_behind_a_link(link, tmp_path / "other")
    result = apply_revision.propose_apply_revision(link, link)
    assert result["code"] == "linked_board" and "symbolic link" in result["reason"], result


def test_every_pair_refuses_a_linked_first_argument(tmp_path):
    """The wrapper every ``Pending`` propose carries refuses before the function runs."""
    link, target = _linked_file(tmp_path, "b.kicad_pcb", "outside")

    @checkpoint.reads_before_issue
    def propose(pcb_path):
        raise AssertionError("not reached")

    assert propose(link)["code"] == "linked_board"
    assert propose(pcb_path=str(link))["code"] == "linked_board"


def test_add_footprint_writers_refuse_a_linked_board(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    link = Path(made["pcb_path"])
    target = _move_behind_a_link(link, tmp_path / "other")
    before = target.read_bytes()
    with pytest.raises(write_layer.WriteLayerError) as caught:
        write_layer.save_pcb(write_layer.load_pcb(link), link)
    assert caught.value.code == "linked_board"
    result = _tools(placement_toolset)["lock_footprints"](str(link), ["R1"])
    assert result.get("ok") is not True and link.is_symlink() and target.read_bytes() == before, result


def test_generate_footprint_refuses_a_linked_output(tmp_path):
    link, target = _linked_file(tmp_path, "f.kicad_mod", "outside")
    result = footprint_gen.generate_footprint("chip", link, prefix="R", size="0603")
    assert result["code"] == "linked_file", result
    _untouched(link, target)


def test_a_new_sheet_is_not_created_through_a_dangling_link(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    link = tmp_path / "proj" / "sub.kicad_sch"
    _link(link, tmp_path / "proj" / "gone.kicad_sch")
    result = _tools(schematic_toolset)["create_sheets"](made["schematic_path"], [{"file": "sub.kicad_sch"}])
    assert result.get("code") == "linked_file", result
    assert link.is_symlink() and not (tmp_path / "proj" / "gone.kicad_sch").exists()


def test_fetch_part_assets_refuses_a_linked_symbol_library(tmp_path):
    link, target = _linked_file(tmp_path, "C2040.kicad_sym", "outside")
    result = asset_fetch.fetch_part_assets("C2040", link.parent)
    assert result.get("code") == "linked_file", result
    _untouched(link, target)


@pytest.mark.parametrize("tool, args", [
    ("assign_footprints", [{"R10": "Resistor_SMD:R_0805_2012Metric"}]),
    ("propose_assembly_variants", [[{"name": "A", "symbols": [{"reference": "R10", "dnp": True}]}]]),
    ("add_sheet_pins", [[{"sheet": "Connectors", "pins": [{"name": "NEW", "direction": "input"}]}]]),
])
def test_the_other_sheet_writers_refuse_a_linked_child(project, tool, args):
    tools = _tools(schematic_toolset)
    link = project.parent / "connectors.kicad_sch"
    target = _move_behind_a_link(link, project.parent / "shared")
    before = _sheets(project), target.read_bytes()
    result = tools[tool](str(project), *args)
    assert result.get("code") == "linked_file" and str(link) in result["reason"], result
    assert (_sheets(project), target.read_bytes()) == before


def test_the_hint_covers_a_caller_who_named_the_file_behind_the_link(tmp_path):
    link, _target = _linked_file(tmp_path, "p.kicad_pro", "inside")
    with pytest.raises(write_layer.LinkedFileError, match="replace the link with a regular file"):
        write_layer.save_project({}, link)


@pytest.mark.parametrize("tool, args", [
    ("add_labels", [[{"kind": "label", "text": "NET9", "x": 50.8, "y": 50.8}]]),
    ("add_sheet_pins", [[{"sheet": "Connectors", "pins": [{"name": "NEW", "direction": "input"}]}]]),
    ("rename_ref", [[{"old": "R10", "new": "R11"}]]),
])
def test_a_dry_run_refuses_what_the_real_call_would_refuse(project, tool, args):
    link = project.parent / "connectors.kicad_sch"
    target = _move_behind_a_link(link, project.parent / "shared")
    before = target.read_bytes()
    first = link if tool == "add_labels" else project
    result = _tools(schematic_toolset)[tool](str(first), *args, dry_run=True)
    assert result.get("code") == "linked_file", result
    assert link.is_symlink() and target.read_bytes() == before


reused = _per_use.reused  # fixture: a project whose sub-sheet is used twice with the same references


def test_fix_annotation_refuses_a_linked_sheet_it_would_renumber(reused):
    root, sub = reused
    target = _move_behind_a_link(sub, root.parent / "shared")
    before = root.read_bytes(), target.read_bytes()
    result = _tools(schematic_toolset)["fix_annotation"](str(root))
    assert result.get("code") == "linked_file" and str(sub) in result["reason"], result
    assert sub.is_symlink() and (root.read_bytes(), target.read_bytes()) == before


def test_fix_annotation_checks_the_renumbered_sheet_before_the_library_writes(reused):
    """The repair writes in two phases. Before the first, which may touch only unlinked sheets, the
    sheets of the second are checked too."""
    root, sub = reused
    _move_behind_a_link(sub, root.parent / "shared")
    library = SimpleNamespace(_apply_plan_to_texts=lambda: [root])  # its repair would write the root only
    with schematic_toolset._check_repair_writes(library, sheet_tree.walk(root)):
        with pytest.raises(write_layer.LinkedFileError):
            library._apply_plan_to_texts()


def test_the_sheet_list_of_a_linked_root_is_looked_for_in_a_project_file(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    target = root.with_name("v2.kicad_sch")
    shutil.move(root, target)
    _link(root, target)
    change = sheet_list.plan(sheet_tree.walk(root), target.resolve(), {})
    assert change.pro.name == "v2.kicad_pro", change.report
