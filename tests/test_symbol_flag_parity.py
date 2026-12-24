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
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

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


def good_board(tmp_path: Path, *extra: SExp) -> Path:
    return board(tmp_path / "b.kicad_pcb", fp("R1", "smd", "exclude_from_bom"), fp("R2", "smd", "dnp"), fp("C1", "smd"), *extra)


def test_a_reference_two_footprints_share_is_incomplete(sch, tmp_path):
    result = sfp.check(sch, good_board(tmp_path, fp("R1", "smd")))
    assert result["status"] == "incomplete" and rows(result)["R1"]["status"] == "incomplete", result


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


def test_an_unresolved_library_or_an_empty_footprint_field_is_a_gap(sch, tools, tmp_path):
    _footprint_fields(sch, tools, "Nowhere:FP")
    result = sfp.check(sch, None, _library(tmp_path))
    assert result["status"] == "incomplete" and {r["status"] for r in result["symbols"]} == {"unresolved"}, result
    _footprint_fields(sch, tools, "")
    result = sfp.check(sch, None, _library(tmp_path))
    assert result["status"] == "incomplete" and {r["status"] for r in result["symbols"]} == {"no_footprint"}, result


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
