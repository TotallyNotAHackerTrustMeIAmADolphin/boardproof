"""replace_symbols: pads of the footprint that get no net after the swap (GitHub issue 516), with real kicad-cli.

A symbol with fewer pins than the footprint has pads was accepted without a word. Which pins exist is
read from kicad-cli's netlist before and after, which pads exist from the raw ``(pad ...)`` tokens of
the library footprint. A footprint that cannot be read is reported as unknown, never as fine.
"""

from __future__ import annotations

import os
from pathlib import Path

import shutil

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from tests._kicad_faults import rewrite_bytes
from tests import test_replace_symbols as base
from tests.test_replace_symbols import _replace, _tools

_need_kicad_cli, sheet = base._need_kicad_cli, base.sheet  # the fixtures of the replace_symbols tests

SOIC8 = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
R0603 = "Resistor_SMD:R_0603_1608Metric"


def _template_table() -> Path:
    """The global table KiCad copies on its first start."""
    return kicad_cli.find_kicad_cli().parent.parent / "share" / "kicad" / "template" / "fp-lib-table"


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch) -> Path:
    """A KiCad configuration of this test's own, with the global table KiCad creates on first start (its template)."""
    version = ".".join(kicad_cli._run(["version"]).stdout.split(".")[:2])
    home = tmp_path / "kicad-config"
    (home / version).mkdir(parents=True)
    shutil.copyfile(_template_table(), home / version / "fp-lib-table")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(home))
    for name in [n for n in os.environ if n.endswith(("_FOOTPRINT_DIR", "_TEMPLATE_DIR"))]:
        monkeypatch.delenv(name)
    return home / version


def _footprint(sch, ref: str, value: str) -> None:
    out = _tools()["set_properties"](str(sch), [{"reference": ref, "set": {"Footprint": value}}])
    assert out["ok"] is True, out


def _check(result: dict, ref: str = "R1") -> dict:
    entry = next(e for e in result.get("replaced", result.get("would_replace")) if e["reference"] == ref)
    assert len(entry["pad_check"]) == 1, entry["pad_check"]
    return entry["pad_check"][0]


@pytest.mark.parametrize("dry_run", [True])
def test_pads_without_a_pin_on_the_new_symbol_are_warned_with_the_nets_they_lose(sheet, dry_run):
    _footprint(sheet, "R1", SOIC8)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:OnlyOne"}], allow_connectivity_change=True, dry_run=dry_run)
    assert result["ok"] is True, result
    check = _check(result)
    assert check["status"] == "pads_without_net" and check["footprint"] == SOIC8 and check["reference"] == "R1"
    assert check["pads_without_pin"] == ["2", "3", "4", "5", "6", "7", "8"]
    assert check["pads_losing_net"] == [{"pad": "2", "net": "/GNDX"}]  # pads 3 to 8 never had a net
    assert result["warnings"] == [check]


def _project_footprint(sch, pads: str = "") -> Path:
    """``mine:Part`` in a project library, built through the write layer and registered through the tool."""
    lib = sch.parent / "mine.pretty"
    lib.mkdir(exist_ok=True)
    file = lib / "Part.kicad_mod"
    write_layer.save(parse_string(f'(footprint "Part" (version 20240108) (generator "test") (layer "F.Cu") {pads})'), file)
    registered = _tools(library_toolset)["register_library_asset"](str(sch.parent), footprint_lib_path=str(lib))
    assert registered["footprint"]["status"] == "ok", registered
    return file


def _pad(number: str, kind: str, layers: str, x: float) -> str:
    drill = "(drill 0.5) " if kind.endswith("thru_hole") else ""
    return f'(pad "{number}" {kind} circle (at {x} 0) (size 1 1) {drill}(layers {layers}))'


def test_a_sub_sheet_in_a_subfolder_used_twice_is_checked_for_each_reference(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root_sch = Path(made["schematic_path"])
    child = root_sch.parent / "sheets" / "child.kicad_sch"
    child.parent.mkdir()
    tools = _tools()
    assert tools["create_sheets"](str(root_sch), [{"file": "sheets/child.kicad_sch"}])["status"] == "ok"
    added = tools["add_sheet_symbols"](str(root_sch), [{"file": "sheets/child.kicad_sch", "x": 50.8, "y": 50.8,
                                                       "pins": [{"name": "A", "direction": "passive"}]}])
    assert added["ok"] is True, added
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 101.6, "y": 101.6, "ref": "R1", "value": "1k"}])["status"] == "ok"
    _project_footprint(root_sch, " ".join(_pad(n, "smd", '"F.Cu"', 2 * i) for i, n in enumerate("123")))
    out = tools["set_properties"](str(child), [{"reference": "R1", "set": {"Footprint": "mine:Part"}}], root_sch=str(root_sch))
    assert out["ok"] is True, out

    root = write_layer.load(root_sch)  # a second use of the same file, through the S-expression model on tmp_path
    first = next(c for c in root.children if not c.is_atom and c.name == "sheet")
    first_uuid = sheet_editing._uuid(first)
    second = parse_string(write_layer.serialise(first, compact=True))
    second_uuid = "11111111-2222-3333-4444-555555555555"
    write_layer.set_string(second.find_children("uuid")[0], 0, second_uuid)
    second.find_children("at")[0].set_atom(0, 152.4)
    write_layer.set_string(sheet_editing._property(second, "Sheetname"), 1, "again")
    root.children.insert(root.children.index(first) + 1, second)
    write_layer.save(root, root_sch)
    sub = write_layer.load(child)
    node = next(c for c in sub.children if not c.is_atom and c.name == "symbol")
    project = node.find_children("instances")[0].children[0]
    path = next(p for p in project.find_children("path") if first_uuid in p.get_string(0))
    other = parse_string(write_layer.serialise(path, compact=True))
    write_layer.set_string(other, 0, path.get_string(0).replace(first_uuid, second_uuid))
    write_layer.set_string(other.find_children("reference")[0], 0, "R101")
    project.children.append(other)
    write_layer.save(sub, child)

    result = tools["replace_symbols"](str(child), [{"reference": "R1", "lib_id": "Device:R_Small"}], root_sch=str(root_sch), detail=True)
    assert result["ok"] is True, result
    checks = result["replaced"][0]["pad_check"]
    assert {c["reference"]: (c["status"], c["pads_without_pin"]) for c in checks} == {
        "R1": ("pads_without_net", ["3"]), "R101": ("pads_without_net", ["3"])}, checks


def test_the_tool_text_says_what_the_pad_check_reports():
    text = " ".join(_tools()["replace_symbols"].__doc__.split())
    for part in ("pad_check", "warnings", "pads_without_net", "pads_losing_net", "unknown", "not that the pads are fine", "not placed"):
        assert part in text, part


# --------------------------------------------------------------------------- the review of 23f9930: ok only when the library is proven


def _raw(path: Path, text: str) -> None:
    """A library table with exactly this text (no tool writes these shapes)."""
    if not path.is_file():
        shutil.copyfile(_template_table(), path)
    rewrite_bytes(path, lambda _old: text.encode("utf-8"))


def _entry(nick: str, uri: str, kind: str = "KiCad", extra: str = "") -> str:
    return f'(lib (name "{nick}") (type "{kind}") (uri "{uri}") (options "") (descr "") {extra})'


def _table_text(*entries: str) -> str:
    return "(fp_lib_table (version 7) " + " ".join(entries) + ")"


