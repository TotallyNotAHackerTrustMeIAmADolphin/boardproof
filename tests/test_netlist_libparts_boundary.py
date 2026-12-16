"""Issue 476: no netlist reader lets the last (comp ...) absorb fields of the (libparts ...) section after it.

Field report: a parser that split a KiCad netlist on "(comp" gave the last component the libpart fields.
Readers covered (each walks the parsed tree and reads only the children of (components)):
schematic_import._netlist_components, sheet_editing._components_of (sheet_rename reads through it),
sheet_tree.netlist_components (toolsets/manufacturing.py reads through it), spice_compare.read_kicad_netlist,
toolsets/schematic._netlist_census (refs and count) and kicad_tools' Netlist.from_sexp. Each is pinned on a real
kicad-cli export and on a netlist whose libpart carries a field named like a component field.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli, schematic_import, sheet_editing, sheet_tree, spice_compare, write_layer
from boardproof.toolsets import schematic as schematic_toolset

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_sch"

# the last comp has no fields; its libpart carries Value, Footprint, Datasheet and a field "MPN"
HOSTILE = """(export (version "E")
  (design (source "x.kicad_sch") (tool "test"))
  (components
    (comp (ref "R1") (value "330")
      (fields (field (name "MPN") "RC0805-330R"))
      (libsource (lib "Device") (part "R") (description "Resistor"))
      (sheetpath (names "/") (tstamps "/"))
      (tstamps "00000000-0000-0000-0000-000000000001"))
    (comp (ref "D1") (value "LED")
      (libsource (lib "Device") (part "LED") (description "LED"))
      (sheetpath (names "/") (tstamps "/"))
      (tstamps "00000000-0000-0000-0000-000000000002")))
  (libparts
    (libpart (lib "Device") (part "LED")
      (fields
        (field (name "Reference") "D")
        (field (name "Value") "LIBPART_VALUE")
        (field (name "Footprint") "LIBPART_FP")
        (field (name "Datasheet") "LIBPART_DS")
        (field (name "MPN") "LIBPART_MPN"))
      (property (name "dnp"))
      (property (name "LIBPART_PROP") (value "x"))))
  (nets))
"""


def _readers(tree, net_file: Path, sch: Path, monkeypatch) -> dict[str, dict]:
    """The last component as each reader sees it: name -> {value, fields, properties}."""
    from kicad_tools.operations.netlist import Netlist

    imp = schematic_import._netlist_components(tree)[-1]
    edit = sheet_editing._components_of(tree)[-1]
    monkeypatch.setattr(kicad_cli, "export_netlist", lambda root, out, timeout=None: Path(shutil.copy(net_file, out)))
    tree_comps = sheet_tree.netlist_components("unused.kicad_sch")
    kt = Netlist.from_sexp(tree).components[-1]
    spice = spice_compare.read_kicad_netlist(net_file)["parts"]
    census = schematic_toolset._netlist_census(sch)
    return {
        "schematic_import": {"ref": imp["reference"], "value": imp["value"], "fields": imp["fields"], "dnp": imp["dnp"]},
        "sheet_editing": {"ref": edit["ref"], "value": edit["value"], "fields": edit["fields"], "properties": edit["properties"]},
        "sheet_tree": {"ref": tree_comps[-1]["ref"], "value": tree_comps[-1]["value"], "fields": tree_comps[-1]["fields"],
                       "properties": tree_comps[-1]["properties"], "footprint": tree_comps[-1]["footprint"]},
        "spice_compare": {"ref": list(spice)[-1], **spice[list(spice)[-1]], "fields": {}, "count": len(spice)},
        "schematic._netlist_census": {"ref": census["refs"][-1], "value": None, "fields": {}, "count": census["components"]},
        "kicad_tools.Netlist": {"ref": kt.reference, "value": kt.value, "fields": kt.properties, "footprint": kt.footprint},
    }


def test_hostile_libpart_fields_never_reach_the_last_component(tmp_path, monkeypatch):
    net = tmp_path / "hostile.net"
    net.write_text(HOSTILE, encoding="utf-8")
    sch = Path(shutil.copy(FIXTURE, tmp_path / FIXTURE.name))  # a real root for the census's sheet walk
    seen = _readers(write_layer.load(net), net, sch, monkeypatch)
    for reader, comp in seen.items():
        assert comp["ref"] == "D1", reader
        assert comp["value"] in ("LED", None), reader
        assert comp.get("count", 2) == 2, reader
        assert comp["fields"] == {}, (reader, comp["fields"])
        assert "LIBPART" not in repr(comp), (reader, comp)
    assert seen["schematic_import"]["dnp"] is False
    assert seen["sheet_editing"]["properties"] == []
    assert seen["sheet_tree"]["properties"] == {}
    assert seen["spice_compare"]["lib_id"] == "Device:LED"
    assert seen["sheet_tree"]["footprint"] == "" and seen["kicad_tools.Netlist"]["footprint"] == ""


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_real_export_last_component_keeps_only_its_own_fields(tmp_path, monkeypatch):
    sch = Path(shutil.copy(FIXTURE, tmp_path / FIXTURE.name))
    net = kicad_cli.export_netlist(sch, tmp_path / "real.net")
    tree = write_layer.load(net)
    assert tree.find_children("libparts"), "the export has a libparts section after the components"
    seen = _readers(tree, net, sch, monkeypatch)
    count = len(seen_refs := [c["ref"] for c in sheet_editing._components_of(tree)])
    for reader, comp in seen.items():
        assert comp["ref"] == "R1" == seen_refs[-1], reader
        assert comp["value"] in ("330", None), reader
        assert comp.get("count", count) == count, reader
        # R1's own fields; its libpart adds Reference "R", Value "R" and Description "Resistor"
        assert "Reference" not in comp["fields"] and "Value" not in comp["fields"], (reader, comp["fields"])
        assert comp["fields"].get("Description", "") == "", (reader, comp["fields"])
    assert seen["spice_compare"]["lib_id"] == "Device:R"
