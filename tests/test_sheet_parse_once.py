"""Each schematic sheet file is parsed at most once per tool call (issue 71).

A sheet-tree tool call (``propose_schematic_import``, the BOM, ``verify_board``'s annotation
and netlist-count checks) used to re-parse the same sheet files about eight times: 296
``parse_file`` calls on the 36 sheet files of the vme-wren demo. The parsed sheets now travel
through the call, in the ``parsed`` memo of the ``SheetTree`` (or the dict a caller passes to
``walk`` and ``_annotation_problems``). The memo is owned by one call: nothing is module-level,
so a file edited between two calls is read fresh by the second.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import kicad_tools.sexp as sexp_pkg
import kicad_tools.sexp.parser as parser_mod
from kicad_tools.sexp import Document

from boardproof import schematic_import as si
from boardproof import sheet_tree
from boardproof import verify_board as gate
from boardproof import write_layer


@contextmanager
def counted_sheet_parses(monkeypatch) -> Iterator[list[str]]:
    """The ``.kicad_sch`` paths parsed, through ``kicad_tools``' ``parse_file`` (whichever import
    spelling) or through ``write_layer.load_file``, which ``write_layer.load`` calls and which the
    sheet readers use since issue 213."""
    seen: list[str] = []
    real = parser_mod.parse_file
    real_load_file = write_layer.load_file

    def counting_load_file(path, *args, **kwargs):
        if str(path).endswith(".kicad_sch"):
            seen.append(str(Path(path).resolve()))
        return real_load_file(path, *args, **kwargs)

    def counting(path, *args, **kwargs):
        if str(path).endswith(".kicad_sch"):
            seen.append(str(Path(path).resolve()))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(parser_mod, "parse_file", counting)
    monkeypatch.setattr(sexp_pkg, "parse_file", counting)
    monkeypatch.setattr(write_layer, "load_file", counting_load_file)
    yield seen


def _first_part(sheet: Path, new_value: str) -> None:
    """Change the Value of the first non-power symbol of ``sheet`` through the object model."""
    doc = Document.load(sheet)
    for symbol in doc.root.find_children("symbol"):
        if (symbol.find("lib_id").get_string(0) or "").startswith("power:"):
            continue
        for prop in symbol.find_children("property"):
            if prop.get_string(0) == "Value":
                prop.set_value(1, new_value)
                doc.save(sheet)
                return
    raise AssertionError("no part to edit")


def test_a_schematic_import_parses_each_vme_wren_sheet_at_most_once(kicad_demo, tmp_path, monkeypatch) -> None:
    project = kicad_demo("vme-wren")
    sheets = len(sheet_tree.walk(project / "vme-wren.kicad_sch").files)
    assert sheets > 30  # the case this guards: a 36-file hierarchy

    with counted_sheet_parses(monkeypatch) as seen:
        result = si.propose_schematic_import(project / "vme-wren.kicad_pcb", output_dir=tmp_path / "out")

    assert result["status"] == "proposed", result.get("reason")
    assert len(seen) <= sheets, f"{len(seen)} sheet parses for {sheets} sheet files"
    assert len(seen) == len(set(seen)), "a sheet file was parsed twice"


def test_the_annotation_check_parses_each_vme_wren_sheet_at_most_once(kicad_demo, monkeypatch) -> None:
    root = kicad_demo("vme-wren") / "vme-wren.kicad_sch"
    sheets = len(sheet_tree.walk(root).files)

    with counted_sheet_parses(monkeypatch) as seen:
        problems = gate._annotation_problems(root)

    assert problems == []
    assert len(seen) <= sheets, f"{len(seen)} sheet parses for {sheets} sheet files"


def test_one_walk_serves_every_reader_of_its_tree(kicad_demo, monkeypatch) -> None:
    root = kicad_demo("vme-wren") / "vme-wren.kicad_sch"
    with counted_sheet_parses(monkeypatch) as seen:
        tree = sheet_tree.walk(root)
        walked = len(seen)
        sheet_tree.placed_instances(tree)
        sheet_tree.placed_instances(tree, on_board_only=True)
        sheet_tree.legacy_table_problems(tree)
        sheet_tree.netlist_disagreement(tree, [])
    assert walked == len(tree.files)
    assert len(seen) == walked, "a reader of the tree parsed a sheet again"


def test_a_file_edited_between_two_calls_is_seen_by_the_second(kicad_demo) -> None:
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    sub = project / "ampli_ht.kicad_sch"

    before = sheet_tree.placed_instances(sheet_tree.walk(root))
    assert "EDITED" not in {r["value"] for r in before}

    _first_part(sub, "EDITED")

    after = sheet_tree.placed_instances(sheet_tree.walk(root))
    assert "EDITED" in {r["value"] for r in after}


def test_the_annotation_check_reads_an_edit_made_between_two_calls(kicad_demo) -> None:
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    sub = project / "ampli_ht.kicad_sch"
    assert gate._annotation_problems(root) == []

    doc = Document.load(sub)
    for symbol in doc.root.find_children("symbol"):
        for prop in symbol.find_children("property"):
            if prop.get_string(0) == "Reference" and not (prop.get_string(1) or "").startswith("#"):
                prop.set_value(1, "R?")
                break
        else:
            continue
        break
    for symbol in doc.root.find_children("symbol"):  # the instance entries carry the reference too
        for instances in symbol.find_children("instances"):
            for proj in instances.find_children("project"):
                for path in proj.find_children("path"):
                    for ref in path.find_children("reference"):
                        if not (ref.get_string(0) or "").startswith("#"):
                            ref.set_value(0, "R?")
    doc.save(sub)

    assert any("not fully annotated" in p for p in gate._annotation_problems(root))


def test_a_tree_is_a_snapshot_of_the_call_that_walked_it(kicad_demo) -> None:
    """A file edited during one call is the caller's explicit choice: the tree keeps the parse it
    walked, and a caller that wants the edit walks again. No cache outlives the tree."""
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    tree = sheet_tree.walk(root)
    _first_part(project / "ampli_ht.kicad_sch", "EDITED")

    assert "EDITED" not in {r["value"] for r in sheet_tree.placed_instances(tree)}
    assert "EDITED" in {r["value"] for r in sheet_tree.placed_instances(sheet_tree.walk(root))}


def test_no_module_level_parse_cache() -> None:
    """The memo lives on the tree or in a dict the call passes: no module-level dict of parses."""
    for module in (sheet_tree, si, gate):
        holders = [
            name
            for name, value in vars(module).items()
            if isinstance(value, dict) and not name.startswith("__") and "pars" in name.lower()
        ]
        assert holders == [], (module.__name__, holders)


def test_the_parse_once_spy_sees_a_second_parse_of_a_sheet(kicad_demo, monkeypatch) -> None:
    """Mutant check of the pin above: a reader that parsed a sheet of the tree again through the
    write layer would make ``seen`` longer than the walk, so the pin turns red."""
    root = kicad_demo("vme-wren") / "vme-wren.kicad_sch"
    with counted_sheet_parses(monkeypatch) as seen:
        tree = sheet_tree.walk(root)
        walked = len(seen)
        write_layer.load(root)  # the mutant: one more parse of a sheet
    assert walked == len(tree.files) and len(seen) == walked + 1


def test_parity_doubts_parses_each_sheet_at_most_once(kicad_demo, monkeypatch) -> None:
    """_parity_doubts shares one per-call memo between _annotation_problems_in and sheet_tree.walk."""
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    sheets = len(sheet_tree.walk(root).files)
    assert sheets > 1

    # Stub netlist_components so this test does not depend on kicad-cli runtime.
    netlist_calls = 0

    def fake_netlist_components(*_a, **_kw):
        nonlocal netlist_calls
        netlist_calls += 1
        return []

    monkeypatch.setattr(sheet_tree, "netlist_components", fake_netlist_components)
    with counted_sheet_parses(monkeypatch) as seen:
        gate._parity_doubts(root)
    assert netlist_calls == 1
    assert len(seen) == sheets, f"{len(seen)} parses for {sheets} sheets: {seen}"
    assert len(seen) == len(set(seen))

    # A second call owns a fresh memo and parses each sheet again.
    with counted_sheet_parses(monkeypatch) as seen_second:
        gate._parity_doubts(root)
    assert netlist_calls == 2
    assert len(seen_second) == sheets


def test_netlist_count_problems_calls_placed_instances_once_and_filters_on_board(kicad_demo, monkeypatch) -> None:
    """_netlist_count_problems calls placed_instances once, passes full records to netlist_disagreement,
    and excludes off-board symbols from its own counted set."""
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    real_placed = sheet_tree.placed_instances
    real_disagreement = sheet_tree.netlist_disagreement
    calls: dict[str, object] = {"placed": 0, "records_passed": None}

    def spy_placed(tree, project=None, *, on_board_only=False):
        calls["placed"] = int(calls["placed"]) + 1  # type: ignore[arg-type]
        assert on_board_only is False
        records = real_placed(tree, project=project, on_board_only=on_board_only)
        # Inject one synthetic off-board symbol to verify it is passed to netlist_disagreement
        # yet excluded from _netlist_count_problems' own placed set.
        if records:
            off_board = {**records[0], "ref": "OFFBOARD1", "on_board": "no"}
            records = [*records, off_board]
        return records

    def spy_disagreement(tree, netlist_refs, *, records=None):
        calls["records_passed"] = records
        return real_disagreement(tree, netlist_refs, records=records)

    monkeypatch.setattr(sheet_tree, "placed_instances", spy_placed)
    monkeypatch.setattr(sheet_tree, "netlist_disagreement", spy_disagreement)
    monkeypatch.setattr(sheet_tree, "netlist_components", lambda *_a, **_kw: [])

    problems = gate._netlist_count_problems(root)
    assert calls["placed"] == 1
    assert calls["records_passed"] is not None
    assert any(r["ref"] == "OFFBOARD1" and r["on_board"] == "no" for r in calls["records_passed"])  # type: ignore[attr-defined]
    # Because netlist_components returned [], the real report lists missing on-board parts;
    # OFFBOARD1 must not appear anywhere in problems.
    assert any("missing from the netlist" in p for p in problems)
    assert not any("OFFBOARD1" in p for p in problems)


def test_placed_instances_hoists_rel_and_memoizes_path_key_per_call(kicad_demo, monkeypatch) -> None:
    """placed_instances calls tree.rel once per sheet use and path_key once per distinct path string."""
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    tree = sheet_tree.walk(root)

    rel_calls = 0
    real_rel = sheet_tree.SheetTree.rel

    def spy_rel(self, path):
        nonlocal rel_calls
        rel_calls += 1
        return real_rel(self, path)

    key_calls: list[str] = []
    real_path_key = sheet_tree.path_key

    def spy_path_key(path: str):
        key_calls.append(path)
        return real_path_key(path)

    monkeypatch.setattr(sheet_tree.SheetTree, "rel", spy_rel)
    monkeypatch.setattr(sheet_tree, "path_key", spy_path_key)

    first = sheet_tree.placed_instances(tree)
    assert len(first) > len(tree.uses)
    assert rel_calls == len(tree.uses)
    assert len(key_calls) == len(set(key_calls)), "path_key was called twice for the same path in one call"

    # A second call has its own fresh key_cache (no cross-call caching).
    first_count = len(key_calls)
    second = sheet_tree.placed_instances(tree)
    assert second == first
    assert len(key_calls) == 2 * first_count


def test_netlist_disagreement_reports_duplicates_with_counter(kicad_demo) -> None:
    """netlist_disagreement finds duplicate netlist references identically with Counter."""
    project = kicad_demo("complex_hierarchy")
    root = project / "complex_hierarchy.kicad_sch"
    tree = sheet_tree.walk(root)
    records = sheet_tree.placed_instances(tree)
    placed_refs = sorted({r["ref"] for r in records if not r["ref"].startswith("#") and r["on_board"] == "yes"})
    assert len(placed_refs) >= 2

    # No duplicates
    clean_problems = sheet_tree.netlist_disagreement(tree, placed_refs, records=records)
    assert not any("listed more than once" in p for p in clean_problems)

    # Duplicates: one repeated twice, one repeated three times, passed out of order
    dup_refs = [*placed_refs, placed_refs[1], placed_refs[0], placed_refs[0]]
    dup_problems = sheet_tree.netlist_disagreement(tree, dup_refs, records=records)
    expected = f"listed more than once in kicad-cli's netlist: {placed_refs[0]}, {placed_refs[1]}"
    assert expected in dup_problems

