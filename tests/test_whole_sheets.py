"""Issue 821: no check or export answers as if a project were whole when a sheet of it is missing or cannot be read.

kicad-cli 10.0.9 leaves such a sheet out and exits 0 (measured: ERC, netlist, BOM, PDF, SVG), so ``kicad_cli._run``
asks ``whole_sheets`` before every ``sch erc`` and ``sch export``. The project is KiCad's ``complex_hierarchy`` demo
(root plus ``ampli_ht.kicad_sch``, used twice).
"""
from __future__ import annotations

import ast
import json
import os
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import assembly_variants, kicad_cli, project_check, schematic_import, write_layer
from boardproof.toolsets import diagnostics, verification
from tests import _kicad_faults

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
        with pytest.raises(kicad_cli.SheetsNotWholeError, match="ampli_ht"):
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
        ("toolsets/schematic.py", "_netlist_census"),
        ("verify_board.py", "_netlist_count_problems"),
    ]
