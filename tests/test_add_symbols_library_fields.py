"""add_symbols and replace_symbols take over the fields of the library symbol, as KiCad does (GitHub issue 162).

A user project placed diodes, switches and an IC from a project library with ``add_symbols``: the instances had
an empty Footprint, Datasheet ``~`` and no LCSC although the library symbol carried all three; a symbol placed
by hand in KiCad copies every library field. Fixtures: a project library made through kicad_tools' S-expression
model and the write layer on ``tmp_path`` (no raw text edit); the instances are read from the raw sheet and from
kicad-cli's netlist.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools(module=schematic_toolset) -> dict:
    mcp = MCPServer("test")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _prop(name: str, value: str, hidden: bool = False) -> str:
    return f'(property "{name}" "{value}" (at 0 0 0) (effects (font (size 1.27 1.27)){" (hide yes)" if hidden else ""}))'


def _symbol(name: str, props: list[str], pin_x: float = 0) -> str:
    return (f'(symbol "{name}" (pin_numbers hide) (pin_names (offset 0)) (in_bom yes) (on_board yes) '
            + _prop("Reference", "D") + " " + _prop("Value", name) + " " + " ".join(props) + " "
            + f'(symbol "{name}_0_1" (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none)))) '
            + f'(symbol "{name}_1_1" (pin passive line (at {pin_x} 3.81 270) (length 1.27) (name "A" (effects (font (size 1.27 1.27)))) '
              '(number "1" (effects (font (size 1.27 1.27))))) '
              f'(pin passive line (at {pin_x} -3.81 90) (length 1.27) (name "B" (effects (font (size 1.27 1.27)))) '
              '(number "2" (effects (font (size 1.27 1.27))))))) ')


_FULL = [_prop("Footprint", "Diode_SMD:D_SOD-123", True), _prop("Datasheet", "https://example.com/d.pdf", True),
         _prop("Description", "Schottky diode"), _prop("LCSC", "C8598", True), _prop("MPN", "SS14")]
_LIB = ('(kicad_symbol_lib (version 20231120) (generator "test") (generator_version "8.0") '
        + _symbol("Full", _FULL) + _symbol("Bare", [_prop("Footprint", ""), _prop("Datasheet", "~")])
        + _symbol("Shown", [_prop("Footprint", "Diode_SMD:D_SMA"), _prop("Datasheet", "https://example.com/s.pdf")])
        + _symbol("Legacy", [_prop("Footprint", "Diode_SMD:D_SMB").replace("(hide yes)", "")[:-2] + " hide))", _prop("LCSC", "C7", True).replace("(hide yes)", "hide")])
        + _symbol("Valued", [_prop("Footprint", "Diode_SMD:D_SOD-123", True)]).replace('(property "Value" "Valued"', '(property "Value" "1N5819"') + ")")


@pytest.fixture
def sheet(tmp_path) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    lib = tmp_path / "proj" / "lib" / "parts.kicad_sym"
    lib.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(parse_string(_LIB), lib)
    registered = _tools(library_toolset)["register_library_asset"](str(tmp_path / "proj"), symbol_lib_path=str(lib))
    assert registered["symbol"]["status"] == "ok", registered
    return sch


def _node(sch: Path, ref: str):
    for c in write_layer.load(sch).children:
        if not c.is_atom and c.name == "symbol" and c.find_children("lib_id") and sheet_editing._ref(c) == ref:
            return c
    raise AssertionError(ref)


def _spec(ref="D1", lib="parts:Full", **extra) -> dict:
    return {"lib_id": lib, "x": 50.8, "y": 50.8, "ref": ref, **extra}


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def test_the_field_check_fires_on_a_corrupted_write(sheet, monkeypatch):
    """The self-check: a write that drops or alters a field the netlist should carry is write_not_verified, sheet untouched."""
    from boardproof.toolsets import schematic as sch_mod

    real = sch_mod._apply_library_fields

    def corrupt(root, overrides, old_uuids):
        expected = real(root, overrides, old_uuids)
        for node in root.children:
            if not node.is_atom and node.name == "symbol" and node.find_children("lib_id"):
                prop = sheet_editing._property(node, "LCSC")
                if prop is not None:
                    write_layer.set_string(prop, 1, "C999")
        return expected

    monkeypatch.setattr(sch_mod, "_apply_library_fields", corrupt)
    before = _bytes(sheet)
    result = _tools()["add_symbols"](str(sheet), [_spec()])
    assert result["ok"] is False and result["error"] == "write_not_verified", result
    assert "netlist_follows_fields" in str(result) and "LCSC" in str(result)
    assert _bytes(sheet) == before


# ---------------------------------------------------------------- wording (critical-class text)

_ROOT = Path(__file__).resolve().parents[1]


def _doc(name: str) -> str:
    return next(t.description for t in MCPServer_tools() if t.name == name)


def MCPServer_tools():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return mcp._tool_manager.list_tools()  # type: ignore[attr-defined]


def test_the_add_symbols_text_says_what_is_copied_and_what_overrides():
    text = _doc("add_symbols")
    for needle in ("takes over every", "Footprint, Datasheet, Description, LCSC", "hidden state", "lacks stays absent", "properties",
                   "netlist_follows_fields", "invalid_spec", "set_properties", "library_fields true"):
        assert needle in text, needle


def test_the_replace_symbols_text_names_the_library_fields_option_and_its_default():
    text = _doc("replace_symbols")
    for needle in ("library_fields (default false", "never touched", "keeps the symbol's own field", "library_fields_taken"):
        assert needle in text, needle


def test_the_schematic_skill_names_the_field_copy():
    skill = (_ROOT / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8")
    assert "takes over every field of the library symbol" in skill and "`properties` map" in skill and "`library_fields: true`" in skill


# ---------------------------------------------------------------- per placement, not per reference (review of issue 162)


def _by_ref_in_order(sch: Path, ref: str) -> list[dict]:
    return [{p.get_string(0): p.get_string(1) for p in sheet_editing._kids(n, "property")}
            for n in write_layer.load(sch).children
            if not n.is_atom and n.name == "symbol" and n.find_children("lib_id") and sheet_editing._ref(n) == ref]


def test_two_unannotated_specs_each_keep_their_own_property_overrides(sheet):
    result = _tools()["add_symbols"](str(sheet), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R?", "properties": {"LCSC": "C1"}},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R?", "properties": {"LCSC": "C2"}}])
    assert result["status"] == "ok", result
    assert [p["LCSC"] for p in _by_ref_in_order(sheet, "R?")] == ["C1", "C2"]
