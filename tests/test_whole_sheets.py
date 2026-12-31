"""Issue 821: no check or export answers as if a project were whole when a sheet of it is missing or cannot be read.

kicad-cli 10.0.9 leaves such a sheet out and exits 0 (measured: ERC, netlist, BOM, PDF, SVG), so ``kicad_cli.whole_sheets_first``
asks ``whole_sheets`` before every ``sch erc`` and ``sch export``, and ``_run`` refuses one that did not ask. The project is KiCad's ``complex_hierarchy`` demo
(root plus ``ampli_ht.kicad_sch``, used twice).
"""
from __future__ import annotations

import ast
import json
import os
import shutil
from pathlib import Path

import kicad_tools
import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import (
    assembly_variants,
    kicad_cli,
    project_check,
    schematic_import,
    sheet_authoring,
    sheet_tree,
    verify_board,
    whole_sheets,
    write_layer,
)
from boardproof.toolsets import diagnostics, schematic, verification
from boardproof.toolsets import project as project_toolset
from tests import _kicad_faults
from tests.test_census_whole import _name_tops

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

CHILD = "ampli_ht.kicad_sch"


def _tools(module) -> dict:
    mcp = MCPServer("test")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def root(kicad_demo) -> Path:
    return kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_sch"


def _missing(child: Path) -> None:
    child.unlink()


def _dead_link(child: Path) -> None:
    child.unlink()
    os.symlink("nowhere.kicad_sch", child)


def _link_loop(child: Path) -> None:
    child.unlink()
    os.symlink(child.name, child)


def _folder(child: Path) -> None:
    child.unlink()
    child.mkdir()


def _not_a_schematic(child: Path) -> None:
    _kicad_faults.rewrite_bytes(child, lambda _: b"hello\n")


def _unknown_token(child: Path) -> None:
    """Our parser reads it, KiCad does not: only KiCad's own load check sees it."""
    _kicad_faults.rewrite_bytes(child, lambda b: b.replace(b"(paper", b"(foo 1) (paper", 1))


BROKEN = [_missing, _dead_link, _link_loop, _folder, _not_a_schematic, _unknown_token]


@pytest.mark.parametrize("broken", BROKEN)
def test_erc_is_incomplete_and_names_the_sheet(root, broken):
    broken(root.parent / CHILD)
    result = _tools(verification)["sch_run_erc"](str(root))
    assert result["status"] == "incomplete", result
    assert "ampli_ht" in result["reason"] or "nowhere" in result["reason"], result
    assert "violations" not in result


@pytest.mark.parametrize("broken", [_missing, _unknown_token])
def test_every_schematic_call_of_kicad_cli_refuses(root, tmp_path, broken):
    broken(root.parent / CHILD)
    calls = [
        lambda: kicad_cli.run_erc(root),
        lambda: kicad_cli.export_netlist(root, tmp_path / "n.net"),
        lambda: kicad_cli.export_sch_pdf(root, tmp_path / "s.pdf"),
        lambda: kicad_cli.export_svg(root, tmp_path / "svg"),
        lambda: assembly_variants._bom(root, None, [], tmp_path),
        lambda: schematic_import._kicad_cli_export(root, tmp_path / "import.net"),
    ]
    for call in calls:
        with pytest.raises((kicad_cli.SheetsNotWholeError, sheet_authoring.SheetAuthoringError), match="ampli_ht"):
            call()
    assert not [p for p in tmp_path.rglob("*") if p.suffix in (".net", ".pdf", ".svg", ".csv")]


def test_the_tools_that_read_the_netlist_or_draw_say_so(root, tmp_path):
    _missing(root.parent / CHILD)
    floating = _tools(verification)["find_floating_connections"](str(root))
    assert floating["status"] == "incomplete" and CHILD in floating["reason"], floating
    render = _tools(diagnostics)["render_schematic_diagnostic"](str(root), str(tmp_path / "svg"))
    assert render["status"] == "incomplete" and CHILD in render["reason"], render


def test_a_schematic_call_that_did_not_ask_is_not_run(root, tmp_path):
    with pytest.raises(kicad_cli.KicadCliError, match="whole_sheets_first"):
        kicad_cli._run(["sch", "export", "bom", "-o", str(tmp_path / "b.csv"), str(root)])


def test_a_whole_project_answers_as_before(root, tmp_path):
    result = _tools(verification)["sch_run_erc"](str(root))
    assert result["status"] == "complete", result
    netlist = kicad_cli.export_netlist(root, tmp_path / "n.net")
    assert len(write_layer.load(netlist).find_children("components")[0].find_children("comp")) == 68


def _top_sheets(root: Path, *names: str) -> None:
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    data.setdefault("schematic", {})["top_level_sheets"] = [
        {"filename": name, "name": f"T{i}", "uuid": f"00000000-0000-0000-0000-00000000000{i}"}
        for i, name in enumerate(names, 1)
    ]
    write_layer.save_project(data, project)


def test_a_further_top_level_sheet_must_be_whole_too(root, tmp_path):
    """kicad-cli loads the top-level sheets the project file names, and leaves a missing one out with exit 0."""
    _top_sheets(root, root.name, "other.kicad_sch")
    with pytest.raises(kicad_cli.SheetsNotWholeError, match="other.kicad_sch"):
        kicad_cli.run_erc(root)
    other = root.parent / "other.kicad_sch"
    shutil.copyfile(root.parent / CHILD, other)
    kicad_cli.export_netlist(root, tmp_path / "n.net")
    _unknown_token(other)
    with pytest.raises(kicad_cli.SheetsNotWholeError, match="other.kicad_sch"):
        kicad_cli.run_erc(root)


def test_a_project_file_that_cannot_be_read_is_not_proven(root):
    _kicad_faults.rewrite_bytes(root.with_suffix(".kicad_pro"), lambda _: b"{")
    with pytest.raises(kicad_cli.SheetsNotWholeError, match=r"kicad_pro"):
        kicad_cli.run_erc(root)


def test_a_check_that_could_not_run_refuses(root, tmp_path, monkeypatch):
    def fails(*_args, **_kwargs):
        raise write_layer.WriteLayerError("kicad_cli_unavailable", "no kicad-cli")

    monkeypatch.setattr(write_layer, "parse_check", fails)
    with pytest.raises(kicad_cli.SheetsNotWholeError, match="kicad_cli_unavailable"):
        kicad_cli.export_netlist(root, tmp_path / "n.net")


def test_a_caller_that_asked_is_not_asked_again(root, tmp_path):
    _missing(root.parent / CHILD)
    with kicad_cli.sheets_asked_by_the_caller():
        kicad_cli.export_netlist(root, tmp_path / "n.net")
    with pytest.raises(kicad_cli.SheetsNotWholeError):
        kicad_cli.run_erc(root)


def test_check_project_runs_erc_beside_a_missing_sheet_only(root):
    def check() -> dict:
        return project_check.check_project(str(root), None, ["erc"], lambda _: {"status": "ok"})

    _unknown_token(root.parent / CHILD)
    result = check()
    assert result["status"] == "incomplete" and CHILD in result["checks_not_run"]["erc"], result
    _missing(root.parent / CHILD)
    result = check()
    assert result["status"] == "incomplete" and "erc" not in result["checks_not_run"], result


def test_who_may_say_it_asked_is_frozen():
    """A new caller is added here, for the reviewer: it must have asked the question, or proved the same, and say what
    it found."""
    package = Path(kicad_cli.__file__).parent
    found = sorted(
        (path.relative_to(package).as_posix(), function.name)
        for path in package.rglob("*.py")
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(function, ast.FunctionDef) and function.name != "sheets_asked_by_the_caller"
        for node in ast.walk(function)
        if isinstance(node, (ast.Attribute, ast.Name))
        and getattr(node, "attr", getattr(node, "id", "")) == "sheets_asked_by_the_caller"
    )
    assert found == [
        ("project_check.py", "_check_tree"),
        ("sheet_editing.py", "_renamed_nets"),  # asks whole_sheets.problem first and refuses with its words (issue 831)
        ("toolsets/schematic.py", "_netlist_census"),
        ("verify_board.py", "_netlist_count_problems"),
    ]


def _other_top_sheet(root: Path) -> Path:
    """A further top-level sheet of the project, a whole copy of the child."""
    _top_sheets(root, root.name, "other.kicad_sch")
    other = root.parent / "other.kicad_sch"
    shutil.copyfile(root.parent / CHILD, other)
    return other


@pytest.mark.parametrize("broken", [_unknown_token, _missing])
def test_connectivity_and_annotation_ask_although_the_library_runs_kicad_cli(root, tmp_path, monkeypatch, broken):
    """``kicad_tools`` exports the netlist itself, past our wrappers."""
    monkeypatch.setenv("BOARDPROOF_BACKUP_DIR", str(tmp_path / "backups"))
    other = _other_top_sheet(root)
    broken(other)
    before = {p: p.read_bytes() for p in root.parent.glob("*.kicad_sch")}
    tools = _tools(schematic)
    for name in ("check_connectivity", "fix_annotation"):
        result = tools[name](str(root))
        assert result["status"] == "incomplete" and "other.kicad_sch" in result["reason"], (name, result)
    project = project_check.check_project(str(root), None, ["connectivity"], schematic._connectivity_of)
    assert project["status"] == "incomplete" and "other.kicad_sch" in project["checks_not_run"]["connectivity"], project
    assert not (tmp_path / "backups").exists()
    assert {p: p.read_bytes() for p in root.parent.glob("*.kicad_sch")} == before


def test_check_project_runs_no_erc_when_more_than_a_missing_sheet_is_wrong(root):
    other = _other_top_sheet(root)
    _unknown_token(other)
    _missing(root.parent / CHILD)
    result = project_check.check_project(str(root), None, ["erc"], lambda _: {"status": "ok"})
    assert "erc" in result["checks_not_run"] and "erc_violations" not in result["totals"], result


def test_the_gates_netlist_guard_names_a_missing_top_level_sheet(root):
    """The guard exports the netlist without the question of ``_run``, so it has to report the answer itself."""
    _top_sheets(root, root.name, "other.kicad_sch")
    assert any("other.kicad_sch" in p for p in verify_board._netlist_count_problems(root))


# --- kicad_tools runs kicad-cli itself: every import of it is judged -----------------------------------------------

# The modules of kicad_tools that build a ``sch erc`` or ``sch export`` command of their own.
LIBRARY_RUNS_KICAD_CLI = {
    "audit/auditor.py", "cli/export_netlist.py", "cli/readiness_cmd.py", "cli/runner.py", "cli/sch_validate.py",
    "mcp/tools/screenshot.py", "operations/netlist.py", "report/figures.py",
}
# Every name src/boardproof imports from kicad_tools. ASKS: a call of it can run kicad-cli on a schematic, and the
# tool asks ``require_whole_sheets`` first. The others only read, parse or write files given to them.
ASKS = {"analyze_schematic", "run_fix_annotation", "sch_fix_annotation"}
NO_SCHEMATIC_RUN = {
    "AssemblyConfig", "AssemblyPackage", "BOMItem", "ConnectionIssue", "DesignRules", "Footprint", "GerberConfig",
    "GerberExporter", "KICAD_SCH_FORMAT_VERSION", "MANUFACTURER_PRESETS", "Netlist", "PCB", "PlacementData",
    "PnPExportConfig", "SExp", "Schematic", "SymbolDef", "_collect_schematic_files", "backfill_footprints_from_pcb",
    "create_minimal_project", "expand_kicad_vars", "generators", "get_bom_formatter", "get_pnp_formatter",
    "parse_file", "parse_json_report", "parse_string", "project_file",
    # issue 838, the placement checks on a loaded board: kicad_tools.placement and optim.edge_placement
    "Conflict", "ConflictSeverity", "ConflictType", "DRCViolation", "PlacementAnalyzer", "PlacementCollision", "Point",
    "_is_connector",
    # issue 875, the imports of kicad_cli.py: it replaces how these modules find kicad-cli and the library folders, and
    # calls none of their functions. ``runner`` builds sch commands of its own: the next-but-one test keeps them unused.
    "runner", "library_path", "footprints", "grid", "library", "registry", "symbol",
}


def test_the_library_modules_that_run_kicad_cli_on_a_schematic_are_frozen():
    library = Path(kicad_tools.__file__).parent
    found = set()
    for path in library.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.List, ast.Tuple)):
                words = [getattr(e, "value", None) for e in node.elts]
                if any(a == "sch" and b in ("erc", "export") for a, b in zip(words, words[1:], strict=False)):
                    found.add(path.relative_to(library).as_posix())
    assert found == LIBRARY_RUNS_KICAD_CLI


def test_every_import_of_kicad_tools_is_judged():
    """A new name is added to one of the two sets above, for the reviewer. ``Netlist`` is only loaded from a file,
    and ``Schematic`` has a ``run_erc`` of its own, which the next test keeps unused."""
    package = Path(kicad_cli.__file__).parent
    found: set[str] = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "kicad_tools":
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.Import):
                found |= {a.name for a in node.names if a.name.split(".")[0] == "kicad_tools"}
    assert found == ASKS | NO_SCHEMATIC_RUN


def test_of_the_librarys_runner_only_the_lookup_is_touched():
    """Issue 875: ``kicad_cli`` imports ``kicad_tools.cli.runner`` to give it its own lookup. It is the one module that
    imports it, under the one name, nothing takes that name from it, the module is never handed on, and only the lookup is
    used through it. The scan does not defend against evasion: names built from strings, getattr on a computed string,
    exec, dunder or frame access."""
    package = Path(kicad_cli.__file__).parent
    imports: list[tuple] = []
    used: set[str] = set()
    handed_on: list[tuple] = []
    for path in package.rglob("*.py"):
        nodes = list(ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
        bases = {id(n.value) for n in nodes if isinstance(n, ast.Attribute)}
        handed_on += [(path.name, n.lineno) for n in nodes if id(n) not in bases
                      and "kicad_tools_runner" in (getattr(n, "id", None), getattr(n, "attr", None))]
        for node in nodes:
            if isinstance(node, ast.ImportFrom):
                imports += [(path.name, node.module, a.name, a.asname) for a in node.names
                            if a.name in ("runner", "kicad_tools_runner") or (node.module or "").endswith("cli.runner")]
            elif isinstance(node, ast.Import):
                imports += [(path.name, None, a.name, a.asname) for a in node.names if a.name.endswith("cli.runner")]
            elif isinstance(node, ast.Attribute):
                owner = node.value.id if isinstance(node.value, ast.Name) else getattr(node.value, "attr", None)
                if owner in ("kicad_tools_runner", "runner") and (owner == "kicad_tools_runner" or path.name == "kicad_cli.py"):
                    used.add(node.attr)
    assert imports == [("kicad_cli.py", "kicad_tools.cli", "runner", "kicad_tools_runner")]
    assert handed_on == []
    assert used == {"KiCadCLILookup", "KICAD_CLI_FOUND", "KICAD_CLI_NOT_FOUND", "locate_kicad_cli"}


def test_no_call_runs_the_librarys_own_erc():
    package = Path(kicad_cli.__file__).parent
    calls = [
        f"{path.name}:{node.lineno}"
        for path in package.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "run_erc"
        and not (isinstance(node.func.value, ast.Name) and node.func.value.id == "kicad_cli")
    ]
    assert calls == []


# --- the scratch copy holds every sheet kicad-cli reads from the originals, or there is no copy --------------------


def _copy(root: Path, scratch: Path) -> Path:
    return sheet_authoring._copy_project(sheet_tree.walk(root), [], scratch)


def test_the_copy_holds_the_further_top_level_sheets_and_what_is_below_them(root, tmp_path):
    other = root.parent / "other.kicad_sch"
    shutil.copyfile(root, other)  # a second tree that shares the child
    _top_sheets(root, root.name, other.name)
    copied = _copy(root, tmp_path / "copy")
    assert sorted(p.name for p in copied.parent.glob("*.kicad_sch")) == sorted([root.name, other.name, CHILD])
    kicad_cli.require_whole_sheets(copied)


def test_a_writer_works_on_a_whole_project_with_a_further_top_level_sheet(root, tmp_path):
    """A byte copy of the child shares its references and holds no instance data of its own, so its pins cannot be told
    apart and the write is refused by name (issue 831); a further sheet with parts of its own is written beside."""
    other = _other_top_sheet(root)
    _name_tops(root, root.name, other.name)  # with the sheets' own uuids, as KiCad writes them: kicad-cli reads by them
    result = _tools(schematic)["add_junctions"](str(root), [[25.4, 25.4]])
    assert result.get("code") == "connectivity_unverifiable" and other.name in result["reason"], result
    assert "give every part a reference of its own" not in result["reason"], result  # it would not end this refusal
    shutil.copyfile(project_toolset._project_create(str(tmp_path / "fresh"), "fresh")["schematic_path"], other)
    added = _tools(schematic)["add_symbols"](str(other), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R900", "value": "1k"}])
    assert added["status"] == "ok", added
    _name_tops(root, root.name, other.name)
    result = _tools(schematic)["add_junctions"](str(root), [[25.4, 25.4]])
    assert result["status"] == "ok" and other.name in result["compared"], result
    result = _tools(schematic)["set_paper"](str(root), [{"size": "A3"}])
    assert result["status"] == "ok", result


def test_no_copy_where_a_further_top_level_sheet_cannot_be_held(root, tmp_path):
    other = _other_top_sheet(root)
    _not_a_schematic(other)
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="other.kicad_sch"):
        _copy(root, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


@pytest.mark.parametrize("spelling", ["../{folder}/{child}", "{absolute}"])
def test_no_copy_of_a_sheet_named_by_leaving_the_project_folder(root, tmp_path, spelling):
    """Issue 823: KiCad reads it from the originals, and a copy elsewhere would not hold it where the name leads."""
    name = spelling.format(folder=root.parent.name, child=CHILD, absolute=(root.parent / CHILD).as_posix())
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        prop = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
        write_layer.set_string(prop, 1, name)
    write_layer.save(tree, root)
    with pytest.raises(sheet_authoring.SheetAuthoringError, match=CHILD):
        _copy(root, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


def test_the_bom_copy_of_the_variants_says_it_does_not_hold_a_further_top_level_sheet(root):
    _other_top_sheet(root)
    result = assembly_variants.list_assembly_variants(str(root))
    reasons = str(result.get("incomplete_reasons", result.get("reason")))
    assert result["status"] == "incomplete" and "other.kicad_sch" in reasons and "missing" not in reasons, result


def test_the_refusal_of_a_writer_does_not_say_kicad_cli_failed():
    result = sheet_authoring.kicad_cli_refusal(kicad_cli.SheetsNotWholeError("sheets not whole: x"), "a.kicad_sch")
    assert result["code"] == "sheet_tree_incomplete" and "failed" not in result["reason"], result


@pytest.mark.parametrize("listed", ["sub/other.kicad_sch", "sub\\other.kicad_sch", "../{folder}/other.kicad_sch", "link"])
def test_a_top_level_sheet_kicad_may_read_as_another_file_is_refused(root, tmp_path, listed):
    """For a name with a folder, kicad-cli reads the base name in the project folder, and here there is none."""
    (root.parent / "sub").mkdir()
    shutil.copyfile(root.parent / CHILD, root.parent / "sub" / "other.kicad_sch")
    if listed == "link":
        listed = "other.kicad_sch"
        os.symlink("sub/other.kicad_sch", root.parent / listed)
    name = listed.format(folder=root.parent.name)
    _top_sheets(root, root.name, name)
    result = _tools(verification)["sch_run_erc"](str(root))
    assert result["status"] == "incomplete" and "other.kicad_sch" in result["reason"], result
    assert "missing" not in result["reason"], result
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="other.kicad_sch"):
        _copy(root, tmp_path / "copy")


def test_a_top_level_sheet_of_another_ending_that_loads_is_not_called_unloadable(root, tmp_path):
    other = root.parent / "other.bak"
    shutil.copyfile(root.parent / CHILD, other)
    _top_sheets(root, root.name, other.name)
    kicad_cli.export_netlist(root, tmp_path / "n.net")
    _unknown_token(other)
    with pytest.raises(kicad_cli.SheetsNotWholeError, match="other.bak"):
        kicad_cli.run_erc(root)


def test_no_copy_where_a_linked_root_takes_its_top_level_sheet_beside_the_link(root, tmp_path):
    """KiCad reads the project file and the top-level sheets beside the link, a folder the copy does not take them from."""
    project = root.parent
    (project / "real").mkdir()
    root.rename(project / "real" / root.name)
    shutil.copyfile(project / CHILD, project / "real" / CHILD)
    os.symlink(Path("real") / root.name, root)
    _other_top_sheet(root)
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="does not lie in the folder of the root sheet's file"):
        _copy(root, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


def test_what_a_copy_remembers_answers_for_those_bytes_only_and_never_reaches_the_caller(root, tmp_path):
    copied = _copy(root, tmp_path / "copy")  # remembers both sheets
    memo: dict = {}
    assert whole_sheets.problem(copied, parsed=memo) is None
    assert all(node.find_children("symbol") for node in memo.values()), "a reduced node reached the caller"
    changed = write_layer.load(copied)
    for node in changed.find_children("sheet"):
        prop = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
        write_layer.set_string(prop, 1, "gone.kicad_sch")
    _kicad_faults.write_unchecked(changed, copied)
    assert "gone.kicad_sch" in str(whole_sheets.problem(copied))


def test_a_sheet_that_changed_after_it_was_read_is_not_remembered_as_read(root, tmp_path):
    """An editor saves the root between the walk and the copy: the old sheet list must not be kept for the new bytes."""
    tree = sheet_tree.walk(root)
    saved = write_layer.load(root)
    for node in saved.find_children("sheet"):
        prop = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
        write_layer.set_string(prop, 1, "gone.kicad_sch")
    _kicad_faults.write_unchecked(saved, root)
    assert "gone.kicad_sch" in str(whole_sheets.problem(root))
    copied = sheet_authoring._copy_project(tree, [], tmp_path / "copy")
    assert "gone.kicad_sch" in str(whole_sheets.problem(root))
    assert "gone.kicad_sch" in str(whole_sheets.problem(copied))


def test_what_is_remembered_is_the_parse_of_the_bytes_that_were_read(root, tmp_path, monkeypatch):
    """An editor saves while the sheet is being parsed: the entry belongs to the bytes that were read, no others."""
    sheet = tmp_path / "s.kicad_sch"
    shutil.copyfile(root, sheet)
    real = write_layer.parse_string

    def saved_meanwhile(text):
        shutil.copyfile(root.parent / CHILD, sheet)
        return real(text)

    sheet_tree._READ.clear()
    monkeypatch.setattr(write_layer, "parse_string", saved_meanwhile)
    sheet_tree._parse(sheet)
    assert sheet_tree.read_of(sheet) is None, "bytes that were never parsed have an entry"
    shutil.copyfile(root, sheet)
    assert len(sheet_tree.read_of(sheet).find_children("sheet")) == 2


@pytest.mark.parametrize("exporter", ["export_netlist", "import"])
def test_the_question_is_asked_at_every_call_of_a_process(root, tmp_path, exporter):
    """One process, the same project asked again and again: whole, child gone, whole; and after an export of the broken
    project by a caller that had asked itself (the suite's netlist memo replayed that one without asking: full run 21)."""
    export = {
        "export_netlist": lambda: kicad_cli.export_netlist(root, tmp_path / "n.net"),
        "import": lambda: schematic_import._kicad_cli_export(root, tmp_path / "n.net"),
    }[exporter]
    child, kept = root.parent / CHILD, tmp_path / "kept"
    export()
    child.rename(kept)
    with pytest.raises(kicad_cli.SheetsNotWholeError):
        export()
    kept.rename(child)
    export()
    child.rename(kept)
    if exporter == "export_netlist":
        with kicad_cli.sheets_asked_by_the_caller():
            export()
    with pytest.raises(kicad_cli.SheetsNotWholeError):
        export()
    if exporter == "export_netlist":
        assert not (tmp_path / "n.net").exists(), "a refused export left an earlier netlist behind"
    kept.rename(child)
    export()


@pytest.mark.parametrize(("tool", "arguments"), [
    ("assign_footprints", [{"RV201": "Lib:FP", "RV301": "Lib:FP"}]),
    ("check_connectivity", []),
    ("fix_annotation", []),
])
def test_a_tool_that_refuses_for_an_unreadable_sheet_says_so_with_the_writers_code(root, tmp_path, monkeypatch, tool, arguments):
    """The code and the sheet report of the other writers (``sheet_tree_incomplete``), with nothing written."""
    monkeypatch.setenv("BOARDPROOF_BACKUP_DIR", str(tmp_path / "backups"))
    _unknown_token(root.parent / CHILD)
    before = {p: p.read_bytes() for p in root.parent.glob("*.kicad_sch")}
    result = _tools(schematic)[tool](str(root), *arguments)
    assert result["status"] == "incomplete" and result["error"] == "sheet_tree_incomplete", result
    assert CHILD in result["reason"] and result["sheets"] == [root.name, CHILD] and result["sheet_problems"] == [], result
    assert not (tmp_path / "backups").exists()
    assert {p: p.read_bytes() for p in root.parent.glob("*.kicad_sch")} == before
