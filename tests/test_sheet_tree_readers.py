"""Every schematic reader walks the sheet tree from the root, never a glob (build ticket 26).

The fixture (``tests/_sheet_tree_fixture.py``) is KiCad's ``complex_hierarchy`` demo plus
stray copies whose references, values and labels differ from the live sheets: a kicad_tools
style ``*_backup_*`` copy, two ``.history/`` copies, an orphan sub-sheet the root does not
reference, and a same-named copy of the sub-sheet in the working directory. The oracle is
``kicad-cli sch export netlist`` of the root, exported fresh in each test. Each reader's
output is compared with it as a set of references or nets, never as a count.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import sheet_tree
from tests._table import pick
from tests._sheet_tree_fixture import build_stray_project, oracle_netlist

pytestmark = [pytest.mark.filterwarnings("ignore::DeprecationWarning"), pytest.mark.usefixtures("empty_kicad_config")]


@pytest.fixture(autouse=True)
def _no_fill_check(monkeypatch):
    """These tests are about the BOM; the stale-fill refusal (issue 320) has its own tests in
    tests/test_export_stale_fill.py, and the demo boards' teardrop zones are not comparable."""
    from boardproof.toolsets import manufacturing

    monkeypatch.setattr(manufacturing, "_unconfirmed_fill", lambda _pcb: None)


def _tools(module) -> dict:
    mcp = MCPServer("test")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _hashes(paths) -> dict[Path, str]:
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


@pytest.fixture(params=[False, True], ids=["Sheetfile", "legacy-Sheet-file"])
def project(request, kicad_demo, tmp_path, monkeypatch):
    """The stray project, with the working directory set to the one holding a stray copy."""
    proj = build_stray_project(kicad_demo, tmp_path, legacy=request.param)
    monkeypatch.chdir(proj.cwd)
    return proj


@pytest.fixture
def oracle(project, tmp_path):
    return oracle_netlist(project.root, tmp_path / "oracle")


# --- the walk itself ------------------------------------------------------------------------


def test_walk_never_parses_an_unreferenced_sheet(project, monkeypatch) -> None:
    parsed: list[Path] = []
    real = sheet_tree._parse

    def spy(path):
        parsed.append(Path(path).resolve())
        return real(path)

    monkeypatch.setattr(sheet_tree, "_parse", spy)
    tree = sheet_tree.walk(project.root)
    sheet_tree.placed_references(tree)

    assert {p.name for p in parsed} == {"complex_hierarchy.kicad_sch", "ampli_ht.kicad_sch"}
    assert not {p.resolve() for p in project.strays} & set(parsed)


def test_placed_references_match_the_oracle(project, oracle) -> None:
    refs = {ref for ref, _ in sheet_tree.placed_references(sheet_tree.walk(project.root)) if not ref.startswith("#")}

    assert refs == oracle.refs


def test_a_missing_sub_sheet_is_a_problem_never_a_silent_drop(project) -> None:
    (project.dir / "ampli_ht.kicad_sch").unlink()

    tree = sheet_tree.walk(project.root)

    assert tree.problems == ("sheet file missing: ampli_ht.kicad_sch",)


# --- the readers ----------------------------------------------------------------------------


def test_bom_is_refused_when_a_sub_sheet_is_missing(project, tmp_path) -> None:
    from boardproof.toolsets import manufacturing

    (project.dir / "ampli_ht.kicad_sch").unlink()
    result = manufacturing.export_manufacturing_package(project.pcb, tmp_path / "mfg")

    assert result["status"] != "ok"
    assert result["bom"] is None
    assert any("ampli_ht.kicad_sch" in e for e in result["errors"]), result


def test_schematic_import_plan_matches_the_oracle(project, oracle, tmp_path) -> None:
    from boardproof import schematic_import

    plan = schematic_import.propose_schematic_import(project.pcb, output_dir=tmp_path / "imported")

    assert plan["status"] == "proposed", plan
    assert {name: sorted(nodes) for name, nodes in plan["nets"].items()} == {
        name: nodes for name, nodes in oracle.nets.items() if name in plan["nets"]
    }
    assert {p.split(".")[0] for nodes in plan["nets"].values() for p in nodes} <= oracle.refs
    assert plan["unreferenced_sheets"] == project.unreferenced


def test_schematic_import_duplicate_scan_reads_every_live_sheet(project, oracle) -> None:
    """The duplicate-reference scan missed every sub-sheet behind a KiCad 6 ``Sheet file``."""
    from boardproof import schematic_import

    refs = {r["reference"] for r in schematic_import._placed_symbols(project.root)}

    assert refs == oracle.refs


def _uses_legacy_keys(project) -> bool:
    return "Sheet file" in project.root.read_text(encoding="utf-8")


def _assert_refused_for_legacy_keys(project, result, before) -> None:
    """kicad_tools' own walk would skip the sub-sheet behind "Sheet file" and still report
    success, so a tool that lets kicad_tools write refuses before writing anything."""
    assert result["status"] == "incomplete", result
    assert "Sheet file" in result["reason"] and "ampli_ht.kicad_sch" in result["reason"]
    assert _hashes([*project.strays, project.root, project.dir / "ampli_ht.kicad_sch"]) == before
    assert result["unreferenced_sheets"] == project.unreferenced


def test_assign_footprints_verifies_against_the_oracle(project, tmp_path) -> None:
    from boardproof.toolsets import schematic

    # C201 and C301 are the two uses of one symbol on the reused sheet, which holds one
    # footprint: both are named (build ticket 25 fix round 2 refuses naming one of them)
    mapping = {
        "C201": "Capacitor_SMD:C_0805_2012Metric",
        "C301": "Capacitor_SMD:C_0805_2012Metric",
        "C101": "Capacitor_SMD:C_1206_3216Metric",
    }
    before = _hashes([*project.strays, project.root, project.dir / "ampli_ht.kicad_sch"])
    result = _tools(schematic)["assign_footprints"](str(project.root), mapping)

    if _uses_legacy_keys(project):
        return _assert_refused_for_legacy_keys(project, result, before)
    after = oracle_netlist(project.root, tmp_path / "after")
    assert result["status"] == "ok", result
    assert result["assigned"] == mapping
    assert {ref: after.footprints[ref] for ref in mapping} == mapping
    # C301 is the second use of the same symbol: KiCad gives it the same footprint
    assert after.footprints["C301"] == mapping["C201"]
    assert _hashes(project.strays) == {p: before[p] for p in project.strays}
    assert result["unreferenced_sheets"] == project.unreferenced


def test_erc_is_unaffected_by_the_strays(project, kicad_demo, tmp_path) -> None:
    from boardproof.toolsets import verification
    from tests._sheet_tree_fixture import use_legacy_sheet_keys

    clean = kicad_demo("complex_hierarchy")
    if "Sheet file" in project.root.read_text(encoding="utf-8"):
        use_legacy_sheet_keys(clean / "complex_hierarchy.kicad_sch")
    erc = _tools(verification)["sch_run_erc"]

    def violations(result):
        assert result["status"] == "complete", result
        return sorted(str(v) for v in result.get("violations", []))

    assert violations(erc(str(project.root))) == violations(erc(str(clean / "complex_hierarchy.kicad_sch")))


def test_file_schematic_state_names_the_sheet_file_for_both_spellings(project) -> None:
    from boardproof.ipc import adapter

    backend = adapter.FileBackend(sch_path=project.root)
    state = backend.schematic_state(include=["sheets"])

    rows = state["sheets"]["items"] if isinstance(state["sheets"], dict) else state["sheets"]
    assert [r["filename"] for r in rows] == ["ampli_ht.kicad_sch", "ampli_ht.kicad_sch"]


# --- the walk's own edge cases, on sheets built through kicad_tools' S-expression API -------


def _q(text: str):
    from kicad_tools.sexp.parser import SExp

    return SExp.quoted_atom(text)


def _sheet(path: Path, *subs: tuple[str, str]) -> Path:
    """A schematic holding one ``(sheet ...)`` node per ``(key, file)`` in ``subs``."""
    from kicad_tools.sexp.parser import SExp, serialize_sexp

    root = SExp.list("kicad_sch", SExp.list("version", 20250114))
    for key, file in subs:
        node = SExp.list("sheet", SExp.list("property", _q("Sheetname"), _q(file or "noname")))
        if key:
            node.append(SExp.list("property", _q(key), _q(file)))
        root.append(node)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_sexp(root), encoding="utf-8")
    return path


def test_walk_reports_a_cycle(tmp_path) -> None:
    root = _sheet(tmp_path / "p" / "root.kicad_sch", ("Sheetfile", "a.kicad_sch"))
    _sheet(tmp_path / "p" / "a.kicad_sch", ("Sheetfile", "root.kicad_sch"))

    tree = sheet_tree.walk(root)

    assert tree.problems == ("sheet hierarchy cycle through root.kicad_sch",)


@pytest.mark.parametrize("name", ["C:/elsewhere/x.kicad_sch"])
def test_walk_reports_a_sheet_outside_the_project(tmp_path, name) -> None:
    _sheet(tmp_path / "outside.kicad_sch")
    root = _sheet(tmp_path / "p" / "root.kicad_sch", ("Sheetfile", name))

    tree = sheet_tree.walk(root)

    assert tree.problems == (f"sheet file outside the project: {name} (in root.kicad_sch)",)
    assert [p.name for p in tree.files] == ["root.kicad_sch"]


def test_walk_reports_a_sheet_node_without_a_file(tmp_path) -> None:
    root = _sheet(tmp_path / "p" / "root.kicad_sch", ("", "nofile"))

    assert sheet_tree.walk(root).problems == ("sheet 'nofile' in root.kicad_sch has no sheet file property",)


def test_walk_reports_an_unparseable_sheet(tmp_path) -> None:
    """The bad sheet is a well-formed S-expression with the wrong root tag (``kicad_pcb``),
    built through the S-expression API: the parser's own error path is not ours to test."""
    from kicad_tools.sexp.parser import SExp, serialize_sexp

    root = _sheet(tmp_path / "p" / "root.kicad_sch", ("Sheetfile", "bad.kicad_sch"))
    (tmp_path / "p" / "bad.kicad_sch").write_text(
        serialize_sexp(SExp.list("kicad_pcb", SExp.list("version", 20250114))), encoding="utf-8"
    )

    (problem,) = sheet_tree.walk(root).problems
    assert problem.startswith("sheet bad.kicad_sch could not be parsed as a kicad_sch")


def test_walk_reports_each_problem_once_for_a_sheet_used_twice(tmp_path) -> None:
    root = _sheet(tmp_path / "p" / "root.kicad_sch", ("Sheetfile", "a.kicad_sch"), ("Sheetfile", "a.kicad_sch"))
    _sheet(tmp_path / "p" / "a.kicad_sch", ("", "nofile"))

    tree = sheet_tree.walk(root)

    assert tree.problems == ("sheet 'nofile' in a.kicad_sch has no sheet file property",)
    assert len(tree.uses) == 3  # the root and both uses of a.kicad_sch


# --- fix round 1 (review of 5b4eef7) -------------------------------------------------------


def _export(project_dir_pcb: Path, out: Path, **kw) -> dict:
    from boardproof.toolsets import manufacturing

    return manufacturing.export_manufacturing_package(project_dir_pcb, out, **kw)


@pytest.fixture
def plain(kicad_demo, tmp_path):
    return build_stray_project(kicad_demo, tmp_path)


@pytest.mark.parametrize("mode", ["netlist-has-an-unplaced-part"])
def test_bom_refuses_a_netlist_that_disagrees_with_the_sheets(plain, tmp_path, monkeypatch, mode) -> None:
    """kicad-cli drops an unreadable sub-sheet with exit 0: the BOM is only built when its
    netlist and the placed instances agree, both ways."""
    real = sheet_tree.netlist_components

    def tampered(root):
        comps = real(root)
        if mode == "netlist-lacks-a-placed-part":
            return [c for c in comps if c["ref"] != "C101"]
        extra = dict(comps[0], ref="X999" if mode == "netlist-has-an-unplaced-part" else comps[0]["ref"])
        return [*comps, extra]

    monkeypatch.setattr(sheet_tree, "netlist_components", tampered)
    result = _export(plain.pcb, tmp_path / "mfg")

    assert result["bom"] is None, result
    needle = {"netlist-lacks-a-placed-part": "C101", "netlist-has-an-unplaced-part": "X999"}.get(mode, "more than once")
    assert any(needle in e for e in result["errors"]), result["errors"]


@pytest.mark.parametrize("tool", ["fix_annotation"])
@pytest.mark.parametrize("where", ["."])
def test_a_backup_root_inside_the_project_is_refused_and_nothing_is_written(plain, monkeypatch, tool, where) -> None:
    """Backups inside the project would be the very stray copies this ticket is about."""
    from boardproof.toolsets import schematic

    backup_root = plain.dir / where
    monkeypatch.setenv("BOARDPROOF_BACKUP_DIR", str(backup_root))
    files_before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in plain.dir.rglob("*") if p.is_file()}
    args = (str(plain.root), {"C101": "Capacitor_SMD:C_0805_2012Metric"}) if tool == "assign_footprints" else (str(plain.root),)

    result = _tools(schematic)[tool](*args)

    assert result["status"] == "incomplete", result
    assert "inside the project" in result["reason"] and "backup_dir" not in result
    files_after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in plain.dir.rglob("*") if p.is_file()}
    assert files_after == files_before
    assert where == "." or not backup_root.exists()


def test_backup_root_defaults_to_a_per_user_data_directory(tmp_path, monkeypatch) -> None:
    import os

    from boardproof.toolsets import schematic

    monkeypatch.delenv("BOARDPROOF_BACKUP_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    expected = (tmp_path / "local") if os.name == "nt" else (tmp_path / "xdg")

    assert schematic.backup_root() == expected / "boardproof" / "schematic-backups"


# --- a rule broken once becomes a test ---------------------------------------------------------

# Functions that list a directory and name .kicad_sch for another reason than reading sheets.
_DIRECTORY_SCAN_ALLOWED = {
    ("sheet_tree.py", "walk"): "lists unreferenced sheets, never reads them",
    ("gate_state.py", "_scan"): "stats project inputs to stale a verdict; never parses a sheet",
    ("parts_index_refresh.py", "_check_target"): "only tests whether a folder holds a project file name, to refuse it as a download target; never opens or parses a sheet",
}
# The same for one listing call only, as (its source text, the reason): a further call in the function that ``_scan_source``
# counts as a listing is a hit. What is done with the result of the allowed call is not scanned; the named behaviour tests guard that.
_LISTING_ALLOWED = {
    ("project_rename.py", "_make_plan"): (
        "folder.iterdir()",
        "compares the names in the folder with the new file names (target_exists), which must see files outside the sheet tree; "
        "the sheets come from sheet_tree.walk: test_rename_project.py, test_a_sheet_outside_the_tree_is_left_alone"),
    ("pre_order_check.py", "run_pre_order_check"): (
        "pcb.parent.iterdir()",
        "looks for a version in the name of every file beside the board, whatever it is; the schematic's revision and parts are read "
        "from the root: test_pre_order_check.py, test_a_sheet_outside_the_tree_counts_by_its_name_only"),
}
_LISTING_CALLS = {"iterdir", "scandir", "listdir"}
_GLOB_CALLS = {"glob", "rglob", "iglob"}
_BANNED_CALLS = {"build_hierarchy", "extract_bom", "extract_bom_hierarchical", "find_schematic", "iter_missing_footprint_symbols"}


def _strings(node) -> list[str]:
    """String constants under ``node``, f-string parts included."""
    import ast

    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _scan_source(text: str, filename: str) -> list[str]:
    """Banned kicad_tools tree walkers, and functions that list a directory (os.walk, Path.walk, iterdir,
    scandir, listdir, glob) and name ``kicad_sch`` (plain string, f-string part, or a module
    constant holding it), unless the function or its one listing call is allowed above with its reason."""
    import ast

    tree = ast.parse(text)
    sch_constants = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign) and any("kicad_sch" in s for s in _strings(node.value))
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def called(n) -> str:
        return n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")

    def lists(n) -> bool:
        """os.walk, Path.walk, iterdir, scandir, listdir, or a glob whose pattern is not a plain string
        naming another file type (``glob("*.kicad_pro")`` selects no sheet)."""
        if not isinstance(n, ast.Call):
            return False
        name = called(n)
        if name == "walk":
            # os.walk or Path.walk; not sheet_tree.walk (the project's own sheet tree, which readers should use) nor ast.walk
            return isinstance(n.func, ast.Attribute) and getattr(n.func.value, "id", "") not in ("sheet_tree", "ast")
        if name in _GLOB_CALLS:
            first = n.args[0] if n.args else None
            return not (isinstance(first, ast.Constant) and isinstance(first.value, str) and "kicad_sch" not in first.value)
        return name in _LISTING_CALLS

    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and called(node) in _BANNED_CALLS:
            hits.append(f"{filename}:{node.lineno} {called(node)}")
        if isinstance(node, ast.ImportFrom) and any(a.name in _BANNED_CALLS for a in node.names):
            hits.append(f"{filename}:{node.lineno} import")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            listings = [ast.unparse(n) for n in ast.walk(node) if lists(n)]
            allowed = _LISTING_ALLOWED.get((filename, node.name), ("", ""))[0]
            if allowed in listings:
                listings.remove(allowed)
            names_sch = any("kicad_sch" in s for s in _strings(node)) or any(
                isinstance(n, ast.Name) and n.id in sch_constants for n in ast.walk(node)
            )
            if listings and names_sch and (filename, node.name) not in _DIRECTORY_SCAN_ALLOWED:
                hits.append(f"{filename}:{node.lineno} {node.name} lists a directory and names kicad_sch")
    return hits


def test_the_static_scan_catches_an_f_string_glob_and_a_walk_filter() -> None:
    src = "\n".join(
        [
            "import os",
            "from kicad_tools.schema.hierarchy import build_hierarchy",
            "def a(d, stem):",
            "    return list(d.glob(f'{stem}*.kicad_sch'))",
            "SUFFIX = '.kicad_sch'",
            "def b(d):",
            "    return [f for _, _, fs in os.walk(d) for f in fs if f.endswith(SUFFIX)]",
            "def c(d):",
            "    return [p for p in d.iterdir() if p.suffix == '.kicad_sch']",
            "def e(d):",
            "    return [f for _, _, fs in d.walk() for f in fs if f.endswith('.kicad_sch')]",
            "def g(d):",
            "    return sheet_tree.walk(d / 'x.kicad_sch'), sheet_tree.walk(root=d / 'x.kicad_sch')",
        ]
    )

    hits = _scan_source(src, "example.py")

    assert [h.split(" ", 1)[1] for h in hits] == [
        "import",
        "a lists a directory and names kicad_sch",
        "b lists a directory and names kicad_sch",
        "c lists a directory and names kicad_sch",
        "e lists a directory and names kicad_sch",
    ]


@pytest.mark.parametrize(("filename", "function"), pick(sorted(_LISTING_ALLOWED), 1))
def test_an_allowed_listing_call_excuses_no_second_listing(filename, function) -> None:
    listing = _LISTING_ALLOWED[(filename, function)][0]
    lines = [f"def {function}(folder, pcb):", f"    a = [p for p in {listing} if p.name == 'x.kicad_sch']"]

    assert _scan_source("\n".join(lines), filename) == []
    assert _scan_source("\n".join(lines), "other.py") != []
    for second in ("folder.glob('*.kicad_sch')", "os.listdir(folder)", "folder.walk()", "folder.walk(False)", "Path.walk(folder)", listing):
        assert _scan_source("\n".join([*lines, f"    b = {second}"]), filename) != [], second
