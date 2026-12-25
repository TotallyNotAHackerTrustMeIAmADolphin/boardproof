"""check_symbol_flag_parity (GitHub issue 290): symbol flags against footprint attributes, read-only.

The schematic is built with the project's own tools (``set_symbol_flags`` sets the real flags); boards and libraries are S-expression trees saved
through the write layer. The library lives in ``<tmp>/fp/Test.pretty`` and the module's ``footprint_dirs`` seam points at ``<tmp>/fp`` (the MCP tool
never takes it).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof import symbol_flag_parity as sfp
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_set_properties import _split_part

_s, _sym = write_layer.string, write_layer.symbol


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def sch(tmp_path, tools) -> Path:
    """R1 (in_bom no), R2 (dnp yes), C1 (defaults)."""
    sheet = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sheet), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:C", "x": 101.6, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    done = tools["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": False}, {"reference": "R2", "dnp": True}])
    assert done["ok"] is True, done
    return sheet


def fp(ref: str, *attrs: str, name: str = "Test:FP") -> SExp:
    items = [_s(name), SExp.list("layer", _s("F.Cu")), SExp.list("property", _s("Reference"), _s(ref), SExp.list("layer", _s("F.SilkS")))]
    if attrs:
        items.append(SExp.list("attr", *[_sym(a) for a in attrs]))
    return SExp.list("footprint", *items)


def board(path: Path, *footprints: SExp) -> Path:
    write_layer.save_pcb(PCB.create(width=40.0, height=30.0, title="b"), path)
    root = write_layer.load(path)
    for item in footprints:
        root.append(item)
    write_layer.save(root, path)
    return path


def rows(result: dict) -> dict[str, dict]:
    return {r["reference"]: r for r in result["symbols"]}


def flags_of(result: dict, ref: str) -> set[tuple[str, str]]:
    return {(d["flag"], d["symbol"]) for d in rows(result)[ref]["differences"]}


def good_board(tmp_path: Path, *extra: SExp) -> Path:
    return board(tmp_path / "b.kicad_pcb", fp("R1", "smd", "exclude_from_bom"), fp("R2", "smd", "dnp"), fp("C1", "smd"), *extra)


def test_a_consistent_project_is_none_found_and_names_the_board(sch, tmp_path):
    result = sfp.check(sch, good_board(tmp_path))
    assert result["status"] == "none_found" and result["source"] == "board" and result["source_file"] == "b.kicad_pcb", result
    assert result["checked"] == 3 and result["consistent_count"] == 3 and result["symbols"] == []


def test_every_disagreement_is_listed_in_one_call(sch, tmp_path):
    result = sfp.check(sch, board(tmp_path / "b.kicad_pcb", fp("R1", "smd"), fp("R2", "smd"), fp("C1", "smd", "exclude_from_bom", "dnp")))
    assert result["status"] == "differences" and result["different_count"] == 3, result
    assert flags_of(result, "R1") == {("in_bom", "no")}
    assert flags_of(result, "R2") == {("dnp", "yes")}
    assert flags_of(result, "C1") == {("in_bom", "yes"), ("dnp", "no")}


def test_the_board_next_to_the_root_sheet_is_the_default_source(sch, tmp_path):
    board(sch.with_suffix(".kicad_pcb"), fp("R1", "smd"), fp("R2", "smd", "dnp"), fp("C1", "smd"))
    result = sfp.check(sch)
    assert result["source"] == "board" and result["status"] == "differences" and list(rows(result)) == ["R1"], result


def test_on_board_no_with_a_footprint_on_the_board_differs_and_without_one_is_consistent(sch, tmp_path):
    _set_node(sch, "C1", "on_board", "no")
    result = sfp.check(sch, good_board(tmp_path))
    assert flags_of(result, "C1") == {("on_board", "no")}, result
    result = sfp.check(sch, board(tmp_path / "c.kicad_pcb", fp("R1", "exclude_from_bom"), fp("R2", "dnp")))
    assert result["status"] == "none_found" and result["consistent_count"] == 3, result


def test_a_board_only_attribute_is_not_compared(sch, tmp_path):
    """kicad-cli's parity DRC says nothing about board_only (measured, issue 290), so the tool does not either."""
    result = sfp.check(sch, board(tmp_path / "b.kicad_pcb", fp("R1", "exclude_from_bom"), fp("R2", "dnp"), fp("C1", "board_only")))
    assert result["status"] == "none_found", result


def test_a_symbol_with_no_footprint_is_a_gap_never_ok(sch, tmp_path):
    result = sfp.check(sch, board(tmp_path / "b.kicad_pcb", fp("R1", "exclude_from_bom"), fp("R2", "dnp")))
    assert result["status"] == "incomplete" and rows(result)["C1"]["status"] == "no_footprint", result
    assert result["unresolved_or_incomplete_count"] == 1


def test_a_gap_and_a_difference_together_are_incomplete_and_both_listed(sch, tmp_path):
    result = sfp.check(sch, board(tmp_path / "b.kicad_pcb", fp("R1", "smd"), fp("R2", "dnp")))
    assert result["status"] == "incomplete" and result["different_count"] == 1, result
    assert rows(result)["R1"]["status"] == "differs" and rows(result)["C1"]["status"] == "no_footprint"


def test_a_reference_two_footprints_share_is_incomplete(sch, tmp_path):
    result = sfp.check(sch, good_board(tmp_path, fp("R1", "smd")))
    assert result["status"] == "incomplete" and rows(result)["R1"]["status"] == "incomplete", result


def test_an_unreadable_board_or_sheet_is_incomplete(sch, tmp_path):
    assert sfp.check(sch, tmp_path / "missing.kicad_pcb")["status"] == "incomplete"
    broken = tmp_path / "broken.kicad_pcb"
    broken.mkdir()  # a path that is no readable board file
    assert sfp.check(sch, broken)["status"] == "incomplete"
    assert sfp.check(tmp_path / "nope.kicad_sch")["status"] == "incomplete"


def _set_node(sch: Path, ref: str, name: str, value: str, unit: int = 0) -> None:
    root = write_layer.load(sch)
    nodes = [c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == ref]
    write_layer.set_symbol(nodes[unit].find_children(name)[0], 0, value)
    write_layer.save(root, sch)


def test_an_unreadable_flag_node_is_incomplete(sch, tmp_path):
    root = write_layer.load(sch)  # a second (dnp ..) node: KiCad loads it, the reader refuses to pick one
    c1 = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "C1")
    c1.append(SExp.list("dnp", _sym("no")))
    write_layer.save(root, sch)
    result = sfp.check(sch, good_board(tmp_path))
    assert result["status"] == "incomplete" and rows(result)["C1"]["status"] == "incomplete", result


def test_units_with_different_flags_are_incomplete(sch, tmp_path, tools):
    spec = {"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "y": 90.17}
    assert tools["add_symbols"](str(sch), [{**spec, "x": 50.8, "unit": 1}, {**spec, "x": 101.6, "unit": 2}])["status"] == "ok"
    _set_node(sch, "U1", "dnp", "yes", unit=1)
    result = sfp.check(sch, good_board(tmp_path, fp("U1", "smd")))
    assert result["status"] == "incomplete" and rows(result)["U1"]["status"] == "incomplete", result


def _library(tmp_path: Path, *attrs: str) -> list[Path]:
    pretty = tmp_path / "fp" / "Test.pretty"
    pretty.mkdir(parents=True, exist_ok=True)
    items = [SExp.list("version", write_layer.number(20241229)), SExp.list("layer", _s("F.Cu"))]
    if attrs:
        items.append(SExp.list("attr", *[_sym(a) for a in attrs]))
    write_layer.save(SExp.list("footprint", _s("FP"), *items), pretty / "FP.kicad_mod")
    return [tmp_path / "fp"]


def _footprint_fields(sch: Path, tools: dict, value: str) -> None:
    sch.with_suffix(".kicad_pcb").unlink(missing_ok=True)  # project_create writes an empty board beside the sheet; without it the library is the source
    done = tools["set_properties"](str(sch), [{"reference": r, "set": {"Footprint": value}} for r in ("R1", "R2", "C1")])
    assert done["ok"] is True, done


def test_without_a_board_the_library_footprint_is_the_source_and_is_named(sch, tools, tmp_path):
    _footprint_fields(sch, tools, "Test:FP")
    result = sfp.check(sch, None, _library(tmp_path, "smd", "exclude_from_bom"))
    assert result["source"] == "library" and result["source_file"] is None, result
    assert result["status"] == "differences" and set(rows(result)) == {"R2", "C1"}, result
    assert flags_of(result, "R2") == {("dnp", "yes"), ("in_bom", "yes")} and flags_of(result, "C1") == {("in_bom", "yes")}


def test_an_unresolved_library_or_an_empty_footprint_field_is_a_gap(sch, tools, tmp_path):
    _footprint_fields(sch, tools, "Nowhere:FP")
    result = sfp.check(sch, None, _library(tmp_path))
    assert result["status"] == "incomplete" and {r["status"] for r in result["symbols"]} == {"unresolved"}, result
    _footprint_fields(sch, tools, "")
    result = sfp.check(sch, None, _library(tmp_path))
    assert result["status"] == "incomplete" and {r["status"] for r in result["symbols"]} == {"no_footprint"}, result


def test_a_project_with_no_placed_symbol_is_nothing_checked(tmp_path):
    empty = Path(project_toolset._project_create(str(tmp_path / "empty"), "e")["schematic_path"])
    assert sfp.check(empty, board(tmp_path / "e.kicad_pcb"))["status"] == "nothing_checked"


def test_nothing_is_changed(sch, tmp_path):
    pcb = good_board(tmp_path)
    before = {p: p.read_bytes() for p in (sch, pcb)}
    sfp.check(sch, pcb)
    assert {p: p.read_bytes() for p in before} == before


def test_the_tool_is_registered_in_the_library_toolset_and_read_only(sch, tmp_path):
    mcp = MCPServer("test")
    assert "check_symbol_flag_parity" in library_toolset.build(mcp)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "check_symbol_flag_parity")  # type: ignore[attr-defined]
    assert tool.annotations.read_only_hint is True  # type: ignore[union-attr]
    assert set(tool.parameters["properties"]) == {"root_sch", "pcb_path"}  # no test seam on the MCP surface
    result = tool.fn(str(sch), str(good_board(tmp_path)))
    assert result["status"] == "none_found", result


def test_a_sheet_that_cannot_be_read_makes_the_whole_check_incomplete(tmp_path, tools):
    root, child = _split_part(tmp_path, tools)
    child.unlink()  # the root still lists the sub-sheet: its symbols cannot be seen, so "no difference" would be a guess
    result = sfp.check(root, board(tmp_path / "b.kicad_pcb", fp("U1", "smd")))
    assert result["status"] == "incomplete" and "sheet" in result["reason"], result


def test_a_stale_instance_path_is_a_gap_not_a_comparison(sch, tmp_path):
    tree = write_layer.load(sch)  # R1's only (instances ..) entry now names a sheet path no sheet use has
    r1 = next(c for c in tree.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "R1")
    entry = r1.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    write_layer.set_string(entry, 0, "/00000000-0000-0000-0000-00000000dead")
    write_layer.save(tree, sch)
    result = sfp.check(sch, good_board(tmp_path))
    assert result["status"] == "incomplete" and any(r["status"] == "incomplete" and r["reference"] for r in result["symbols"]), result


def test_a_symbol_use_the_instance_reader_has_no_record_of_is_a_gap(sch, tmp_path, monkeypatch):
    real = sfp.sheet_tree.placed_instances
    monkeypatch.setattr(sfp.sheet_tree, "placed_instances", lambda tree: [r for r in real(tree) if r["ref"] != "C1"])
    result = sfp.check(sch, good_board(tmp_path))
    assert result["status"] == "incomplete" and rows(result)["C1"]["status"] == "incomplete", result


# --------------------------------------------------------------------------- against kicad-cli's own parity DRC


def _parity(sch: Path, pcb: Path) -> dict:
    """kicad-cli's parity DRC reduced to language-independent keys: footprint_symbol_mismatch per reference (one per differing BOM or DNP
    setting), extra_footprint per reference, missing_footprint references (the description holds the reference; its text is localised)."""
    report = kicad_cli.run_drc(pcb, schematic_parity=True)
    out: dict = {"mismatch": {}, "extra": set(), "missing": set()}
    for item in report.get("schematic_parity", []):
        names = [i["description"].removeprefix("Footprint ") for i in item["items"]]
        if item["type"] == "footprint_symbol_mismatch":
            for n in names:
                out["mismatch"][n] = out["mismatch"].get(n, 0) + 1
        elif item["type"] == "extra_footprint":
            out["extra"].update(names)
        elif item["type"] == "missing_footprint":
            out["missing"].update(r for r in ("R1", "R2", "C1") if f" {r} " in f" {item['description']} ")
    # the field-text mismatches (value, footprint field) are noise here: the fixture keeps Value and Footprint equal on both sides
    return out


def _linked(sch: Path, tools: dict):
    """Footprints that KiCad can pair with the symbols: the symbol's uuid as path, equal Footprint and Value fields."""
    done = tools["set_properties"](str(sch), [{"reference": r, "set": {"Footprint": "Test:FP"}} for r in ("R1", "R2", "C1")])
    assert done["ok"] is True, done
    root = write_layer.load(sch)
    syms = {sheet_editing._ref(c): c for c in root.children if not c.is_atom and c.name == "symbol"}

    def make(ref: str, *attrs: str) -> SExp:
        node = fp(ref, *attrs)
        node.append(SExp.list("property", _s("Value"), _s(sheet_editing._property(syms[ref], "Value").get_string(1)), SExp.list("layer", _s("F.Fab"))))
        node.append(SExp.list("path", _s("/" + sheet_editing._uuid(syms[ref]))))
        return node

    return make


@pytest.fixture
def need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed: the parity cases are measured against it")


def test_bom_and_dnp_mismatches_are_flagged_by_kicad_and_by_the_tool(sch, tools, need_kicad_cli):
    make = _linked(sch, tools)
    pcb = sch.with_suffix(".kicad_pcb")
    board(pcb, make("R1", "smd", "exclude_from_bom"), make("R2", "smd", "dnp"), make("C1", "smd"))
    assert _parity(sch, pcb)["mismatch"] == {} and sfp.check(sch, pcb)["status"] == "none_found"
    board(pcb, make("R1", "smd"), make("R2", "smd"), make("C1", "smd", "exclude_from_bom", "dnp"))
    kicad, tool = _parity(sch, pcb), sfp.check(sch, pcb)
    assert kicad["mismatch"] == {"R1": 1, "R2": 1, "C1": 2}, kicad
    assert tool["status"] == "differences" and {r: len(v["differences"]) for r, v in rows(tool).items()} == kicad["mismatch"], tool


def test_on_board_no_with_a_footprint_is_extra_for_kicad_and_a_difference_for_the_tool(sch, tools, need_kicad_cli):
    make = _linked(sch, tools)
    _set_node(sch, "C1", "on_board", "no")
    pcb = sch.with_suffix(".kicad_pcb")
    board(pcb, make("R1", "smd", "exclude_from_bom"), make("R2", "smd", "dnp"), make("C1", "smd"))
    assert _parity(sch, pcb)["extra"] == {"C1"}
    assert flags_of(sfp.check(sch, pcb), "C1") == {("on_board", "no")}
    board(pcb, make("R1", "smd", "exclude_from_bom"), make("R2", "smd", "dnp"))
    assert _parity(sch, pcb)["extra"] == set() and sfp.check(sch, pcb)["status"] == "none_found"


def test_on_board_yes_with_no_footprint_is_missing_for_kicad_and_no_footprint_for_the_tool(sch, tools, need_kicad_cli):
    make = _linked(sch, tools)
    pcb = sch.with_suffix(".kicad_pcb")
    board(pcb, make("R1", "smd", "exclude_from_bom"), make("R2", "smd", "dnp"))
    assert _parity(sch, pcb)["missing"] == {"C1"}
    tool = sfp.check(sch, pcb)
    assert tool["status"] == "incomplete" and rows(tool)["C1"]["status"] == "no_footprint", tool
