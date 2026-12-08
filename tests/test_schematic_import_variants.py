"""Issue 428 with real kicad-cli: a schematic whose variants come from confirm_assembly_variants (issue 421)
goes through the schematic import; the netlist's (fields) hold the base values, the import writes them,
and the board's variant nodes survive a kicad-cli load (pcb export pos --variant)."""

from __future__ import annotations

import pytest
from kicad_tools.sexp import parse_file, parse_string

from boardproof import kicad_cli, write_layer
from boardproof import schematic_import as si
from tests import rename_fixture
from tests.test_assembly_variants_board import _FP, SPEC, _confirm, _pos, _refs

pytestmark = pytest.mark.skipif(not kicad_cli.find_kicad_cli(), reason="kicad-cli needed")

_PADS = (' (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "{pu}3"))'
         ' (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "{pu}4")))')
_FP_PADS = _FP[:-1] + _PADS  # issue 421's footprint text with two pads, so the import has pins to net


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = rename_fixture.build(tmp_path_factory.mktemp("sivariants"))
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"LCSC": "C1000"}}])["status"] == "ok"
    got = t["assign_footprints"](str(root), dict.fromkeys(("R1", "R2", "R3", "R10"), "Resistor_SMD:R_0603"))
    assert got["status"] == "ok", got
    pcb = root.with_suffix(".kicad_pcb")
    board = write_layer.load(pcb)
    for i, (ref, x) in enumerate((("R1", 10), ("R2", 40), ("R3", 20), ("R10", 30))):
        uuid = f"00000000-0000-4000-8000-00000000000{i}"
        board.children.append(parse_string(_FP_PADS.format(uuid=uuid, pu=f"1000000{i}-0000-4000-8000-00000000000", ref=ref, val="x", x=x)))
    write_layer.save(board, pcb)
    return root


@pytest.fixture
def root(template, tmp_path):
    root = rename_fixture.copy_of(template, tmp_path / "p")
    assert _confirm(root, SPEC)["ok"] is True
    return root


def test_the_netlist_fields_of_a_variant_part_are_its_base_values(root, tmp_path):
    out = kicad_cli.export_netlist(root, tmp_path / "n.kicad_net")
    comps = {c["reference"]: c for c in si._netlist_components(parse_file(str(out)))}
    assert comps["R1"]["variants"] is True
    assert comps["R1"]["value"] == "10k"  # FabA overrides Value to 22k; the netlist keeps the base
    assert comps["R1"]["fields"].get("LCSC") == "C1000"
    # kicad-cli writes a variant's DNP inside (variants (variant (property (name "dnp")))): never the base DNP
    assert (comps["R3"]["dnp"], comps["R10"]["dnp"]) == (False, False)


def _variant_nodes(pcb, ref):
    fp = next(f for f in write_layer.load(pcb).children if f.name == "footprint" and si._reference_of(f) == ref)
    return [write_layer.serialise(c) for c in fp.children if c.name == "variant"]


def test_import_writes_base_fields_and_kicad_still_reads_the_variants(root, tmp_path):
    pcb = root.with_suffix(".kicad_pcb")
    before = {r: _variant_nodes(pcb, r) for r in ("R1", "R3", "R10")}
    assert all(before.values())
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "rev", update_fields=True, detail=True)
    assert proposal["status"] == "proposed", proposal
    assert proposal["variant_refs"] == ["R1", "R3", "R10"] and proposal["variant_held"] == []
    done = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert done["status"] == "imported", done
    rev = tmp_path / "rev" / pcb.name
    assert {r: _variant_nodes(rev, r) for r in before} == before
    fp = next(f for f in write_layer.load(rev).children if f.name == "footprint" and si._reference_of(f) == "R1")
    props = {str(p.values[0]): str(p.values[1]) for p in fp.children if p.name == "property"}
    assert props["LCSC"] == "C1000" and props["Value"] == "10k"  # base fields, not FabA's 22k
    rev_root = rev.with_suffix(".kicad_sch")
    assert _refs(_pos(rev_root, tmp_path, "FabA")) == {"R1", "R2", "R10"}
    assert _refs(_pos(rev_root, tmp_path, "FabB")) == {"R1", "R2", "R3"}
