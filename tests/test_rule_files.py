"""A board without its own ``.kicad_pro`` (GitHub issue 480).

The reported case (comment of 2026-12-17): a board COPY under another name, beside the original
project, so KiCad finds no project file for it and silently drops the net classes. Fills, DSN
exports and autorouting are refused; everything else warns; verify_board never passes it.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import shutil
from pathlib import Path

import pytest
from kicad_tools.core.project_file import create_minimal_project

from boardproof import drc_limits, kicad_cli, pour_step, rule_files, stitching_vias, via_fill_move, via_reduction, write_layer, zone_refill
from boardproof import verify_board as gate
from boardproof.toolsets import routing
from tests import _kicad_faults
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
OBSTACLE = FIXTURES / "zone_obstacle"

_CLEAN = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _cli() -> bool:
    try:
        kicad_cli.find_kicad_cli()
    except kicad_cli.KicadCliError:
        return False
    return True


def _copy(tmp_path: Path) -> Path:
    copy_fixture(OBSTACLE, tmp_path / "board")
    return tmp_path / "board" / "zone_obstacle.kicad_pcb"


def _renamed_copy(tmp_path: Path) -> Path:
    """``copy.kicad_pcb`` beside ``zone_obstacle.kicad_pro``: the reported case."""
    board = _copy(tmp_path)
    other = board.with_name("copy.kicad_pcb")
    shutil.copyfile(board, other)
    return other


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_copy_without_a_project_file_of_its_name_is_a_problem_that_names_the_other(tmp_path: Path) -> None:
    why = rule_files.problem(_renamed_copy(tmp_path))
    assert why and "copy.kicad_pro" in why and "zone_obstacle.kicad_pro" in why


def test_a_project_file_without_custom_rules_is_no_problem(tmp_path: Path) -> None:
    board = _copy(tmp_path)
    assert not board.with_suffix(".kicad_dru").exists()
    assert rule_files.problem(board) is None
    assert rule_files.warning(board) is None


def test_an_unreadable_project_file_is_a_problem(tmp_path: Path) -> None:
    board = _copy(tmp_path)
    write_layer.save_project([], board.with_suffix(".kicad_pro"))  # valid JSON, not a project object
    assert "not a readable project file" in (rule_files.problem(board) or "")


def _refused(result: dict, folder: Path, before: dict) -> None:
    assert result["code"] == "project_file_missing", result
    assert result["ok"] is False
    assert "copy.kicad_pro" in result["reason"]
    assert _files(folder) == before


def test_zone_refill_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    _refused(zone_refill.propose_zone_refill(board, tmp_path / "out"), tmp_path, before)
    _refused(zone_refill.confirm_zone_refill(board, "no-token"), tmp_path, before)


def test_pour_step_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    _refused(pour_step.propose_pour_step(board, pours={"GND": "B.Cu"}), tmp_path, before)
    _refused(pour_step.confirm_pour_step(board, "no-token", parity="not_applicable"), tmp_path, before)


def test_via_reduction_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    _refused(via_reduction.propose_via_reduction(board, ["GND"], parity="not_applicable"), tmp_path, before)
    _refused(via_reduction.confirm_via_reduction(board, "no-token"), tmp_path, before)


def test_dsn_export_is_refused_before_kicad_is_started(tmp_path: Path, monkeypatch) -> None:
    board = _renamed_copy(tmp_path)
    monkeypatch.setattr(routing, "run_kicad_specctra", lambda *a, **k: pytest.fail("KiCad was started"))
    with pytest.raises(routing.KicadSpecctraError, match="project_file_missing"):
        routing.export_dsn_with_kicad(board, tmp_path / "work")
    assert not (tmp_path / "work").exists()


def test_verify_board_is_never_a_pass_without_a_project_file(tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)

    result = gate.verify_board(board, parity="not_applicable", parity_reason="fixture",
                               drc=lambda _p, **_k: dict(_CLEAN))

    assert result["verdict"] != "PASS"
    assert [r for r in result["incomplete_reasons"] if r.startswith("project_file_missing:")]


def test_pinning_the_rules_of_a_board_without_a_project_file_warns(tmp_path: Path) -> None:
    pinned = gate.pin_baseline_file(_renamed_copy(tmp_path), drc=lambda _p, **_k: dict(_CLEAN))
    assert "copy.kicad_pro" in pinned["rules_warning"]


# --- the stored fill is graded too ------------------------------------------------------------


_STORED_ERROR = {"type": "clearance", "severity": "error", "description": "Clearance violation",
                 "items": [{"description": "Zone [GND]", "pos": {"x": 1.0, "y": 2.0}}]}


def _stored_only_drc(seen: list, **extra):
    def drc(_path, *, refill_zones, **_kwargs):
        seen.append(refill_zones)
        return dict(_CLEAN) if refill_zones else {**_CLEAN, **extra}
    return drc


def test_an_error_only_the_stored_fill_has_fails_the_board(tmp_path: Path) -> None:
    seen: list = []
    result = gate.verify_board(_copy(tmp_path), parity="not_applicable", parity_reason="fixture",
                               drc=_stored_only_drc(seen, violations=[_STORED_ERROR]))

    assert seen.count(False) == 1 and seen.count(True) == gate.GATE_RUNS
    assert result["verdict"] == "FAIL"
    assert [(v["type"], v["stored_fill_only"]) for v in result["violations"]] == [("clearance", True)]
    assert result["runs"] == gate.GATE_RUNS


def test_an_open_item_only_the_stored_fill_has_fails_the_board(tmp_path: Path) -> None:
    entry = {**_STORED_ERROR, "type": "unconnected_items", "description": "Missing connection"}
    result = gate.verify_board(_copy(tmp_path), parity="not_applicable", parity_reason="fixture",
                               drc=_stored_only_drc([], unconnected_items=[entry]))

    assert result["verdict"] == "FAIL"
    assert [u["net"] for u in result["unconnected"]] == ["GND"]


def test_a_stored_fill_run_that_cannot_finish_is_a_reason(tmp_path: Path) -> None:
    def drc(_path, *, refill_zones, **_kwargs):
        if not refill_zones:
            raise OSError("boom")
        return dict(_CLEAN)

    result = gate.verify_board(_copy(tmp_path), parity="not_applicable", parity_reason="fixture", drc=drc)

    assert result["verdict"] != "PASS"
    assert [r for r in result["incomplete_reasons"] if r.startswith("stored fill:") and "boom" in r]


# --- every other tool warns -------------------------------------------------------------------


async def _call(tool: str, args: dict) -> dict:
    from mcp.client.client import Client

    from boardproof.server import build_server

    async with Client(build_server(), mode="auto") as client:
        for toolset in ("verification", "routing"):
            await client.call_tool("load_toolset", {"name": toolset})
        result = await client.call_tool(tool, args)
        return result.structured_content or json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_a_tool_result_about_such_a_board_carries_rules_warning(tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    result = await _call("query_board_window", {"pcb_path": str(board), "windows": [{"x1": 0, "y1": 0, "x2": 5, "y2": 5}]})
    assert "copy.kicad_pro" in result["rules_warning"]


@pytest.mark.asyncio
async def test_a_tool_result_about_a_whole_project_carries_no_rules_warning(tmp_path: Path) -> None:
    board = _copy(tmp_path)
    result = await _call("query_board_window", {"pcb_path": str(board), "windows": [{"x1": 0, "y1": 0, "x2": 5, "y2": 5}]})
    assert "rules_warning" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["propose_route_with_freerouting", "propose_route_with_retry"])
async def test_the_route_tools_refuse(tool: str, tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    result = await _call(tool, {"pcb_path": str(board)})
    assert result["code"] == "project_file_missing", result
    assert _files(tmp_path) == before


@pytest.mark.asyncio
async def test_every_refusing_tool_says_so_in_its_description() -> None:
    from mcp.client.client import Client

    from boardproof.server import build_server

    async with Client(build_server(), mode="auto") as client:
        for toolset in ("routing", "manufacturing"):
            await client.call_tool("load_toolset", {"name": toolset})
        texts = {t.name: " ".join((t.description or "").split()) for t in (await client.list_tools()).tools}

    for name in ("propose_zone_refill", "propose_zone_outline_edits", "propose_add_or_merge_zones", "propose_via_grid", "propose_via_reduction", "panelize_board", "propose_pour_step",
                 "propose_route_with_freerouting", "propose_route_with_retry", "propose_fab_rules"):
        assert "project_file_missing" in texts[name], name
    assert "project_file_missing" in texts["verify_board"] and "stored_fill_only" in texts["verify_board"]


def test_panelizing_is_refused_before_kikit_is_looked_for(tmp_path: Path, monkeypatch) -> None:
    from boardproof.toolsets import manufacturing

    board = _renamed_copy(tmp_path)
    monkeypatch.setattr(manufacturing, "find_kikit", lambda: pytest.fail("KiKit was looked for"))
    before = _files(tmp_path)
    _refused(manufacturing.panelize_board(board, tmp_path / "panel.kicad_pcb"), tmp_path, before)


def test_fab_rules_are_refused_without_the_demands_of_the_project_file(tmp_path: Path) -> None:
    from boardproof import fab_rules

    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    _refused(fab_rules.propose_fab_rules(board, "jlcpcb"), tmp_path, before)
    _refused(fab_rules.confirm_fab_rules(board, "no-token"), tmp_path, before)


# --- review 1: every saving refill is checked at one place -------------------------------------


def test_the_saving_refill_itself_refuses_a_board_without_a_project_file(tmp_path: Path, monkeypatch) -> None:
    board = _renamed_copy(tmp_path)
    monkeypatch.setattr(kicad_cli, "_run_report", lambda *a, **k: pytest.fail("KiCad was started"))
    with pytest.raises(kicad_cli.KicadCliError, match="project_file_missing"):
        kicad_cli.refill_and_save(board)
    with pytest.raises(kicad_cli.KicadCliError, match="project_file_missing"):
        gate.kicad_refill_in_place(board)


def test_a_comparison_refill_says_so_and_runs(tmp_path: Path, monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(kicad_cli, "_run_report", lambda *a, **k: seen.append(k) or dict(_CLEAN))
    gate.kicad_refill_in_place(_renamed_copy(tmp_path), compare_only=True)
    assert seen


def _sources() -> dict[str, ast.Module]:
    root = Path(rule_files.__file__).parent
    return {p.relative_to(root).as_posix(): ast.parse(p.read_text(encoding="utf-8")) for p in root.rglob("*.py")}


def test_only_refill_and_save_asks_kicad_to_save_a_board() -> None:
    found = [name for name, tree in _sources().items() for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and node.value == "--save-board"]
    assert found == ["kicad_cli.py"]


def _compare_only_sites(tree: ast.AST, where: str = "<module>") -> list[tuple[str, str]]:
    """Every place below ``tree`` that can switch the project check off, as (enclosing scope, value): a
    ``compare_only=`` keyword or parameter default other than a literal ``False``, and the name as a string
    (a ``**`` dictionary)."""
    found: list[tuple[str, str]] = []
    for node in ast.iter_child_nodes(tree):
        values: list[ast.expr] = []
        if isinstance(node, ast.keyword) and node.arg == "compare_only":
            values = [node.value]
        elif isinstance(node, ast.arguments):
            plain = [*node.posonlyargs, *node.args]
            pairs = [*zip(plain[len(plain) - len(node.defaults):], node.defaults, strict=True),
                     *zip(node.kwonlyargs, node.kw_defaults, strict=True)]
            values = [default for arg, default in pairs if arg.arg == "compare_only" and default is not None]
        elif isinstance(node, ast.Constant) and node.value == "compare_only":
            found.append((where, "'compare_only'"))
        found += [(where, ast.unparse(v)) for v in values if not (isinstance(v, ast.Constant) and v.value is False)]
        named = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        inner = (node.name if where == "<module>" else f"{where}.{node.name}") if named else where
        found += _compare_only_sites(node, inner)
    return found


def test_the_comparison_only_refills_are_the_frozen_list() -> None:
    """A new caller that opts out of the project check is added here, for the reviewer: its refilled
    board must be compared and thrown away, never stored. ``kicad_refill_in_place`` only forwards its own
    argument, so its callers are the ones listed.

    The scan covers every scope (module level, class bodies, nested and async functions, lambdas). It does
    not defend against evasion: a keyword name built from strings, ``getattr`` or ``setattr`` on a computed
    string, a changed ``__kwdefaults__`` or ``partial.keywords``, ``exec``/``eval``, frame access."""
    found = sorted((name, *site) for name, tree in _sources().items() for site in _compare_only_sites(tree))
    assert found == [
        ("copper_width.py", "_refill_board", "True"),
        ("manufacturing_profiles/eurocircuits_class.py", "_confirmed_fill.refill", "True"),
        ("mask_opening_distance.py", "_refilled", "True"),
        ("net_groups.py", "groups_of", "True"),
        ("net_propagation.py", "check_written", "True"),
        ("net_propagation.py", "source_differences", "True"),
        ("schematic_import.py", "_refill_board", "True"),
        ("toolsets/manufacturing.py", "_refill_board", "True"),
        ("track_width_edit.py", "_prove", "True"),
        ("track_width_edit.py", "_prove", "True"),
        ("verify_board.py", "_graded", "True"),
        ("verify_board.py", "_verify_board", "True"),
        ("verify_board.py", "kicad_refill_in_place", "compare_only"),
    ]


@pytest.mark.parametrize(("source", "where"), [
    ("async def f():\n    await run(save, b, compare_only=True)", "f"),
    ("def f(flag):\n    save(b, compare_only=flag)", "f"),
    ("save(b, compare_only=True)", "<module>"),
    ("class A:\n    run = partial(save, compare_only=1)", "A"),
    ("def f():\n    def g():\n        return lambda b: save(b, compare_only=not False)", "f.g"),
    ("def f(b, compare_only=True): ...", "f"),
    ("def f(b, *, compare_only=True): ...", "f"),
    ("save(b, **{'compare_only': True})", "<module>"),
])
def test_the_scan_sees_ordinary_ways_to_opt_out(source: str, where: str) -> None:
    assert [site for site, _ in _compare_only_sites(ast.parse(source))] == [where]


def test_the_scan_passes_a_literal_false_and_the_option_has_no_positional_form() -> None:
    assert _compare_only_sites(ast.parse("def f(b, *, compare_only=False):\n    save(b, compare_only=False)")) == []
    for function in (kicad_cli.refill_and_save, gate.kicad_refill_in_place):
        assert inspect.signature(function).parameters["compare_only"].kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.parametrize("module", [stitching_vias, via_fill_move])
def test_via_stitching_and_via_fill_moves_are_refused(module, tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    if module is stitching_vias:
        results = [stitching_vias.propose_stitching_vias(board), stitching_vias.confirm_stitching_vias(board, "no-token")]
    else:
        results = [via_fill_move.propose_via_fill_moves(board), via_fill_move.confirm_via_fill_moves(board, "no-token")]
    for result in results:
        _refused(result, tmp_path, before)


def test_storing_the_fill_in_place_is_refused(tmp_path: Path) -> None:
    board = _renamed_copy(tmp_path)
    before = _files(tmp_path)
    _refused(pour_step.store_refilled_fill(board, fill=lambda _p: pytest.fail("refilled")), tmp_path, before)


# --- review 1: the path that is read, and a file KiCad cannot read ----------------------------


@pytest.mark.parametrize("project_beside", ["link", "target"])
def test_a_linked_board_needs_the_project_file_at_both_ends(project_beside: str, tmp_path: Path, monkeypatch) -> None:
    target = _copy(tmp_path)
    link = tmp_path / "linked" / target.name
    link.parent.mkdir()
    link.symlink_to(target)
    if project_beside == "link":
        target.with_suffix(".kicad_pro").rename(link.with_suffix(".kicad_pro"))
    assert rule_files.problem(link)
    monkeypatch.setattr(routing, "run_kicad_specctra", lambda *a, **k: pytest.fail("KiCad was started"))
    with pytest.raises(routing.KicadSpecctraError, match="project_file_missing"):
        routing.export_dsn_with_kicad(link, tmp_path / "work")


def test_a_target_without_a_project_file_is_named_by_its_folder(tmp_path: Path) -> None:
    target = _copy(tmp_path)
    link = tmp_path / "linked" / "alias.kicad_pcb"
    link.parent.mkdir()
    link.symlink_to(target)
    target.with_suffix(".kicad_pro").rename(link.with_suffix(".kicad_pro"))
    refused = rule_files.refusal(link, "the DSN export")
    assert refused
    for text in (rule_files.problem(link) or "", refused["hint"]):
        assert str(target.parent.resolve()) in text and "zone_obstacle.kicad_pro" in text
        assert str(link.parent) not in text


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999", "9" * 400])
def test_a_project_file_with_a_number_kicad_cannot_read_is_a_problem(value: str, tmp_path: Path) -> None:
    board = _copy(tmp_path)
    project = board.with_suffix(".kicad_pro")
    _kicad_faults.rewrite_bytes(project, lambda good: good.replace(b"{", f'{{"x": {value},'.encode(), 1))
    assert "not a readable project file" in (rule_files.problem(board) or "")


@pytest.mark.parametrize("depth", [5_000, 200_000], ids=["parses-but-too-deep-to-walk", "too-deep-to-parse"])
def test_a_deeply_nested_project_file_is_a_problem_and_never_a_crash(depth: int, tmp_path: Path) -> None:
    board = _copy(tmp_path)
    _kicad_faults.rewrite_bytes(board.with_suffix(".kicad_pro"), lambda _: b'{"x": ' + b"[" * depth + b"]" * depth + b"}")
    assert "not a readable project file" in (rule_files.problem(board) or "")
    result = gate.verify_board(board, parity="not_applicable", parity_reason="fixture",
                               drc=lambda _p, **_k: dict(_CLEAN))
    assert result["verdict"] != "PASS"


@pytest.mark.parametrize("project", [{}, {"net_settings": {"classes": []}}, {"meta": {"version": 1}}])
def test_a_project_file_that_states_no_net_class_is_a_problem(project: dict, tmp_path: Path) -> None:
    board = _copy(tmp_path)
    write_layer.save_project(project, board.with_suffix(".kicad_pro"))
    assert "states no Default net class" in (rule_files.problem(board) or "")


# --- review 2: only what KiCad was measured to take the Default class from is accepted ---------

_DEFAULT = {"name": "Default", "clearance": 2.0}
# Of these, KiCad 10.0.9 takes the 2 mm clearance from the first group only (issue 480).
_TAKEN = {
    "default": [_DEFAULT],
    "integer": [{**_DEFAULT, "clearance": 2}],
    "other class first": [{"name": "Power"}, _DEFAULT],
}
_NOT_TAKEN = {
    "empty class": [{}],
    "nameless class first": [{}, _DEFAULT],
    "null name first": [{"name": None}, _DEFAULT],
    "no Default": [{**_DEFAULT, "name": "Power"}],
    "no clearance": [{"name": "Default"}],
    "text clearance": [{**_DEFAULT, "clearance": "2.0"}],
    "true clearance": [{**_DEFAULT, "clearance": True}],
    "second Default": [_DEFAULT, {**_DEFAULT, "clearance": 0.01}],
    "clearance beyond KiCad's integers": [{**_DEFAULT, "clearance": 1e6}],
    "NUL name that KiCad reads as Default": [_DEFAULT, {"name": "Default\0"}],
    "NUL name with its own clearance": [_DEFAULT, {"name": "Default\0x", "clearance": "2"}],
}
_CASES = [*((c, True) for c in _TAKEN.values()), *((c, False) for c in _NOT_TAKEN.values())]
_CASE_IDS = [*_TAKEN, *_NOT_TAKEN]


def _with_classes(folder: Path, classes: list) -> Path:
    copy_fixture(FIXTURES / "verify_pass_base", folder)
    board = folder / "verify_pass_base.kicad_pcb"
    project = json.loads(board.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    project["net_settings"]["classes"] = classes
    write_layer.save_project(project, board.with_suffix(".kicad_pro"))
    return board


@pytest.mark.parametrize(("classes", "taken"), _CASES, ids=_CASE_IDS)
def test_only_a_stated_default_clearance_is_accepted(classes: list, taken: bool, tmp_path: Path) -> None:
    why = rule_files.problem(_with_classes(tmp_path / "b", classes))
    assert (why is None) is taken, why


@pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")
@pytest.mark.parametrize(("classes", "taken"), _CASES, ids=_CASE_IDS)
def test_kicad_takes_the_clearance_from_exactly_the_accepted_ones(classes: list, taken: bool, tmp_path: Path) -> None:
    report = kicad_cli.run_drc(_with_classes(tmp_path / "b", classes))
    assert any(v["type"] == "clearance" for v in report["violations"]) is taken


@pytest.mark.parametrize("clearance", [-0.1, 2148])
def test_a_clearance_out_of_range_is_a_problem(clearance: float, tmp_path: Path) -> None:
    assert rule_files.problem(_with_classes(tmp_path / "b", [{**_DEFAULT, "clearance": clearance}]))


@pytest.mark.parametrize("junk", [1, "Default", None])
def test_a_class_list_with_anything_but_classes_is_a_problem(junk: object, tmp_path: Path) -> None:
    assert rule_files.problem(_with_classes(tmp_path / "b", [_DEFAULT, junk]))


@pytest.mark.parametrize("extra", [{"x": "\ud800"}, {"\udc00": 1}, {"text_variables": {"A": ["\ud800"]}}])
def test_text_kicad_cannot_decode_makes_the_project_file_unreadable(extra: dict, tmp_path: Path) -> None:
    board = _copy(tmp_path)
    project = json.loads(board.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    write_layer.save_project(project | {"x": "\U0001f600"}, board.with_suffix(".kicad_pro"))
    assert rule_files.problem(board) is None
    write_layer.save_project(project | extra, board.with_suffix(".kicad_pro"))
    assert "not a readable project file" in (rule_files.problem(board) or "")


def test_only_a_missing_file_is_said_to_mean_kicads_defaults(tmp_path: Path) -> None:
    """KiCad reads some files this check refuses (a comment, a stray list entry), so the sentence says unproven."""
    missing = rule_files.problem(_renamed_copy(tmp_path)) or ""
    assert "so KiCad uses its default net classes" in missing
    unproven = rule_files.problem(_with_classes(tmp_path / "b", [])) or ""
    assert "not shown to take" in unproven and "KiCad uses" not in unproven


def test_only_an_existing_project_file_gets_the_hint_to_save_it_in_kicad(tmp_path: Path) -> None:
    """A new project's file holds no class until KiCad saves it; saving a board WITHOUT a file writes defaults."""
    unsaved = rule_files.refusal(_with_classes(tmp_path / "b", []), "the DSN export")
    missing = rule_files.refusal(_renamed_copy(tmp_path), "the DSN export")
    assert unsaved and "saving the board once in KiCad" in unsaved["hint"]
    assert missing and "saving the board once" not in missing["hint"]


def _project_files() -> list[Path]:
    roots = [Path(__file__).parents[1] / "tests", Path(__file__).parents[1] / "evals"]
    if os.environ.get("KICAD_DEMOS_DIR"):
        roots.append(Path(os.environ["KICAD_DEMOS_DIR"]))
    faulty = roots[0] / "fixtures" / "issue643_cases" / "C07" / "C07.kicad_pro"  # a class clearance that is a text, on purpose
    assert faulty.is_file()
    return sorted(p for root in roots for p in root.rglob("*.kicad_pro") if p != faulty)


def test_no_project_file_of_the_demos_fixtures_or_evals_is_refused() -> None:
    files = _project_files()
    assert files
    assert {str(p): why for p in files if (why := rule_files._project_problem(p.with_suffix(".kicad_pcb")))} == {}


def test_the_project_file_project_create_writes_is_no_problem(tmp_path: Path) -> None:
    board = _copy(tmp_path)
    write_layer.save_project(create_minimal_project("x"), board.with_suffix(".kicad_pro"))
    assert rule_files.problem(board) is None


# --- review 1: each guard of the stored-fill run ----------------------------------------------


def _grade_stored(tmp_path: Path, stored, refilled=None) -> dict:
    def drc(_path, *, refill_zones, **_kwargs):
        if refill_zones:
            return dict(refilled or _CLEAN)
        if isinstance(stored, Exception):
            raise stored
        return dict(stored)

    return gate.verify_board(_copy(tmp_path), parity="not_applicable", parity_reason="fixture", drc=drc)


def test_a_stored_fill_report_without_unconnected_items_is_not_clean(tmp_path: Path) -> None:
    result = _grade_stored(tmp_path, {k: v for k, v in _CLEAN.items() if k != "unconnected_items"})
    assert [r for r in result["incomplete_reasons"] if r.startswith("stored fill:") and "unconnected_items" in r]


def test_a_stored_fill_run_kicad_cli_fails_keeps_the_refilled_runs(tmp_path: Path) -> None:
    result = _grade_stored(tmp_path, kicad_cli.KicadCliError("timed out"))
    assert result["verdict"] != "PASS"
    assert result["runs"] == gate.GATE_RUNS
    assert [r for r in result["incomplete_reasons"] if r.startswith("stored fill:") and "timed out" in r]


def test_a_truncated_stored_fill_report_is_named(tmp_path: Path) -> None:
    one = {**_STORED_ERROR, "type": "hole_clearance"}
    many = [{**one, "items": [{"description": "Zone [GND]", "pos": {"x": float(i), "y": 0.0}}]}
            for i in range(drc_limits.list_limit("hole_clearance"))]
    result = _grade_stored(tmp_path, {**_CLEAN, "violations": many})
    assert result["list_complete"] is False
    assert [r for r in result["incomplete_reasons"] if "hole_clearance" in r]


def test_an_unknown_severity_of_the_stored_fill_run_is_named(tmp_path: Path) -> None:
    result = _grade_stored(tmp_path, {**_CLEAN, "violations": [{**_STORED_ERROR, "severity": "fatal"}]})
    assert [r for r in result["incomplete_reasons"] if "fatal" in r]


def test_what_both_runs_show_is_not_marked_stored_only(tmp_path: Path) -> None:
    gap = {**_STORED_ERROR, "type": "unconnected_items", "description": "Missing connection"}
    both = {**_CLEAN, "violations": [_STORED_ERROR], "unconnected_items": [gap]}
    result = _grade_stored(tmp_path, both, refilled=both)
    assert [v.get("stored_fill_only") for v in result["violations"]] == [None]
    assert [u.get("stored_fill_only") for u in result["unconnected"]] == [None]


@pytest.mark.asyncio
async def test_a_refusal_does_not_carry_rules_warning_too(tmp_path: Path) -> None:
    result = await _call("propose_zone_refill", {"pcb_path": str(_renamed_copy(tmp_path))})
    assert result["code"] == "project_file_missing"
    assert "rules_warning" not in result


@pytest.mark.parametrize("extra", [{"zzz\0": 1}, {"zzz": "a\0b"}, {"zzz": [{"deep": ["\0"]}]}], ids=["key", "value", "nested"])
def test_a_nul_anywhere_in_the_project_file_is_refused(extra: dict, tmp_path: Path) -> None:
    board = _with_classes(tmp_path / "b", [_DEFAULT])
    project = json.loads(board.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    write_layer.save_project({**project, **extra}, board.with_suffix(".kicad_pro"))
    assert rule_files.problem(board) is not None
