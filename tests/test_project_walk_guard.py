"""Issue 837: a registered tool that walks a sheet tree asks which further top-level sheets the project file names.

The tools are those of the server, and what each reaches is read from the AST of ``src/boardproof``: every name of a
function, module attribute or method of its own class that its code mentions, followed to the end. A tool that reaches a
tree walk must reach ``whole_sheets.read_project``; a writing tool, whose netlist comparison reads the further sheets
(issues 824 and 831), may instead reach ``further_top_sheets``. Anything else needs an entry with its reason below.

What this cannot see: a tool with one branch that walks without asking while another branch asks; whether what was read
reaches the answer (``test_project_sheets_readers.py`` holds that for the tools of issue 837); a call by a computed name,
through a value (a function handed over in a table of another module) or on an object of another class; a walk that does
not go through ``sheet_tree`` (kicad_tools' own hierarchy and file collection). A writing tool that reaches
``further_top_sheets`` passes unclassified, although it may leave the further sheets out.
"""

from __future__ import annotations

import ast
import inspect
from functools import cache
from pathlib import Path

from tests.test_read_from import _load_full_server

SRC = Path(__file__).resolve().parent.parent / "src" / "boardproof"
WALKS = {"boardproof.sheet_tree.walk", "boardproof.sheet_tree.copy_as_kicad_reads"}
ASKS = "boardproof.whole_sheets.read_project"
ASKS_FOR_A_WRITE = "boardproof.whole_sheets.further_top_sheets"
# whole_sheets.problem asks whether sheets load, not what they hold: what a tool reaches only through it is no reading
# symbol_libs.embedded_hint only adds a hint to a refusal: that it reads the further sheets says nothing about its callers
NOT_FOLLOWED = {"boardproof.whole_sheets.problem", "boardproof.whole_sheets._below", "boardproof.symbol_libs.embedded_hint"}

# Each entry was measured or read in issue 837. A reason says where the further sheets' content comes from, or how the
# tool says that it does not have it.
_GATE = "its verdict is verify_board's, whose netlist guard sees parts the root tree does not place and answers INCOMPLETE"
_IMPORT = "compares kicad-cli's netlist, which holds the further sheets, with the root's tree and blocks by the reference"
_ONE_SHEET = "writes or renders the one sheet it is given; a write's netlist comparison reads the further sheets (824, 831)"
_REFUSES = "refuses a project with further top-level sheets by name"
EXEMPT = {
    "verify_board": "the gate: its netlist count guard answers INCOMPLETE for parts of further sheets, never PASS",
    **dict.fromkeys(("pin_rule_baseline",), "pins rules; the netlist behind its warnings is kicad-cli's"),
    **dict.fromkeys(("confirm_board_rules", "confirm_input_preparation", "confirm_pour_step", "propose_via_reduction"), _GATE),
    **dict.fromkeys(("propose_schematic_import", "confirm_schematic_import", "propose_orphan_footprint_removal",
                     "confirm_orphan_footprint_removal", "propose_connector_pin_labels", "confirm_connector_pin_labels"), _IMPORT),
    "export_manufacturing_package": "no BOM for such a project (the netlist holds parts the tree does not place), and says so",
    "sch_run_erc": "kicad-cli's ERC, which loads the further sheets",
    **dict.fromkeys(("compare_spice_netlist", "check_net_voltage_limits", "propose_rename_project", "confirm_rename_project"), _REFUSES),
    "check_schematic_style": "names the further sheets as not read (sheet_style._other_roots)",
    "list_assembly_variants": "answers incomplete and names the further sheets",
    "propose_assembly_variants": "refuses DNP by the further sheets' names; a part that is on one is symbol_not_found (finding of 837)",
    "compare_sheet_pins": "compares the sheet symbols of the one sheet it is given",
    "find_floating_connections": "its netlist is kicad-cli's, and _parts_left_out walks each further sheet itself (issue 836)",
    **dict.fromkeys(("create_sheets", "propose_move_region", "propose_label_stubs", "render_region"), _ONE_SHEET),
}


@cache
def _sources() -> tuple[dict, dict, dict]:
    modules, defs, imports = {}, {}, {}
    for file in SRC.rglob("*.py"):
        name = ".".join(("boardproof", *file.relative_to(SRC).with_suffix("").parts)).removesuffix(".__init__")
        modules[name] = ast.parse(file.read_text(encoding="utf-8"))

    def visit(module: str, node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defs[f"{prefix}.{child.name}"] = (module, child)
                visit(module, child, f"{prefix}.{child.name}")
            else:
                visit(module, child, prefix)

    for module, tree in modules.items():
        visit(module, tree, module)
        imports[module] = found = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("boardproof"):
                found.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
            elif isinstance(node, ast.Import):
                found.update({a.asname or a.name: a.name for a in node.names if a.name.startswith("boardproof")})
    return modules, defs, imports


@cache
def _mentions(name: str) -> frozenset[str]:
    _modules, defs, imports = _sources()
    module, node = defs[name]
    parts = name.split(".")
    scopes = [".".join(parts[:i]) for i in range(len(parts), 0, -1)]
    found = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Name):
            found.add(next((f"{s}.{item.id}" for s in scopes if f"{s}.{item.id}" in defs), imports[module].get(item.id, "")))
        elif isinstance(item, ast.Attribute) and isinstance(item.value, ast.Name):
            base = item.value.id
            if base in ("self", "cls"):
                found.add(f"{'.'.join(parts[:-1])}.{item.attr}")
            elif base in imports[module]:
                found.add(f"{imports[module][base]}.{item.attr}")
    if isinstance(node, ast.ClassDef):
        found |= {d for d in defs if d.startswith(name + ".")}
    return frozenset(d for d in found if d in defs and d not in NOT_FOLLOWED)


def _reached(start: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += _mentions(name)
    return seen


def _definition(function) -> str:
    """The AST definition of a registered function: the one of its name that starts nearest its first line."""
    _modules, defs, _imports = _sources()
    line = function.__code__.co_firstlineno
    near = sorted((node.lineno - line, name) for name, (module, node) in defs.items()
                  if module == function.__module__ and node.name == function.__name__ and node.lineno >= line)
    assert near, f"{function.__module__}.{function.__qualname__} is not found in the sources, so it cannot be judged"
    return near[0][1]


def _walkers_that_do_not_ask() -> set[str]:
    mcp, tools = _load_full_server()
    silent = set()
    for tool in tools:
        reached = _reached(_definition(inspect.unwrap(mcp._tool_manager.get_tool(tool.name).fn)))  # noqa: SLF001
        writes = not (tool.annotations and tool.annotations.read_only_hint)
        if reached & WALKS and ASKS not in reached and not (writes and ASKS_FOR_A_WRITE in reached):
            silent.add(tool.name)
    return silent


def test_every_tool_that_walks_a_sheet_tree_asks_for_the_further_top_level_sheets():
    silent = _walkers_that_do_not_ask()
    assert not silent - set(EXEMPT), (
        f"{sorted(silent - set(EXEMPT))} walk a sheet tree and never call whole_sheets.read_project: a part on a further "
        "top-level sheet would be left out without a word (issue 837)")
    assert not set(EXEMPT) - silent, f"{sorted(set(EXEMPT) - silent)} need no entry any more"


def test_the_walk_of_the_sources_sees_what_it_is_for():
    """A guard on the guard: the reference graph follows a tool through its helpers to the walk and to the question."""
    reached = _reached("boardproof.field_check.check_symbol_fields")
    assert reached & WALKS and ASKS in reached
    assert ASKS not in _reached("boardproof.sheet_style.check_schematic_style")
