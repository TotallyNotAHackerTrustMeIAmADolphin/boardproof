"""The schematic import's duplicate scan counts only placed instances (build ticket 68).

``schematic_import._placed_symbols`` used to count every instance path stored in a sheet,
stale ones included, and called a reference with differing lib ids a duplicate. It refused
KiCad's ``sonde xilinx`` demo (U1 and U2: four units each, every unit with its own rescued
lib id) and any project with a stale instance entry. The scan now reads
``sheet_tree.placed_instances`` (only instance paths reachable from the root) and applies
the unit rule: several units of one symbol under one reference are one part. Fix round 1:
the import also compares the placed references with kicad-cli's netlist, compares the units'
embedded lib symbols' unit counts, and counts off-board symbols. Fix round 2: a symbol
with instance entries but none at its sheet use is refused, each symbol's reference is
compared with the netlist component listing its uuid, and an unreadable unit count fails
closed. Build ticket 83: a unit on another sheet than kicad-cli's component of its part (not
listed in that component's ``tstamps``) is checked pin by pin through the netlist's net nodes.

Tested at the import's public seam, ``propose_schematic_import``, on copies of KiCad demos
(``kicad_demo``). Every schematic change is made through ``boardproof.write_layer``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import schematic_import as si
from boardproof import write_layer

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


DELETED_SHEET = "00000000-0000-0000-0000-0000deadbeef"


def _rename_symbol(sheet: Path, uuid: str, new: str, **properties: str) -> None:
    """Rename the one symbol with ``uuid`` (Reference property and instance entries) and set
    the given properties (``Value="74LS125"``), through the write layer."""
    root = write_layer.load(sheet)
    for symbol in root.find_children("symbol"):
        if any(u.get_string(0) == uuid for u in symbol.find_children("uuid")):
            for prop in symbol.find_children("property"):
                if prop.get_string(0) == "Reference":
                    write_layer.set_string(prop, 1, new)
                elif prop.get_string(0) in properties:
                    write_layer.set_string(prop, 1, properties[prop.get_string(0)])
            for instances in symbol.find_children("instances"):
                for block in instances.find_children("project"):
                    for entry in block.find_children("path"):
                        for ref in entry.find_children("reference"):
                            write_layer.set_string(ref, 0, new)
            write_layer.save(root, sheet)
            return
    raise AssertionError(f"no symbol {uuid} in {sheet}")


DIP14 = "Package_DIP:DIP-14_W7.62mm_LongPads"


R1 = "00000000-0000-0000-0000-00003ebf7d16"  # the resistor R1 (sonde_xilinx:R, one unit)


@pytest.mark.parametrize(
    ("mover", "properties", "rules", "entry"),
    [
        (R1, {}, "different values, different footprints, different unit counts", "value '100'"),
    ],
    ids=["resistor"],
)
def test_a_different_symbol_on_a_free_unit_of_a_reference_is_refused(
    kicad_demo, tmp_path: Path, mover: str, properties: dict, rules: str, entry: str
) -> None:
    """sonde xilinx: U1's unit 1 (a 74LS125 gate) renamed U9, then another symbol renamed U1
    takes the free unit 1. No unit repeats, yet these are two parts. With the resistor R1:
    kicad-cli's netlist keeps one U1 (the resistor, value 100) and drops the 74LS125 without
    an error, and its ERC reports only the 74LS125's unplaced unit A (checked, kicad-cli 10).
    Each case leaves exactly one rule to tell the two symbols apart: a different Value, a
    different Footprint (U2's unit 1, four units like U1) or a different unit count of the
    embedded lib symbol (R1 given U1's Value and Footprint; review finding 2)."""
    project = kicad_demo("sonde xilinx")
    sch = project / "sonde xilinx.kicad_sch"
    _rename_symbol(sch, "00000000-0000-0000-0000-00003ebf7d9f", "U9")  # U1 unit 1
    _rename_symbol(sch, mover, "U1", **properties)

    result = si.propose_schematic_import(project / "sonde xilinx.kicad_pcb", output_dir=tmp_path / "out")

    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "duplicate reference designators" in result["reason"]
    assert f"U1 ({rules}): " in result["reason"], result["reason"]
    assert f"U1 unit 1 {entry}" in result["reason"], result["reason"]
    assert (
        f"U1 unit 2 value '74LS125' footprint '{DIP14}' sonde_xilinx:74LS125_6 (4 units)" in result["reason"]
    ), result["reason"]
    assert "U9" not in result["reason"]


# --- fix round 1 (review of 95795b1) ------------------------------------------------------

SONDE_ROOT = "/5ade2176-b41a-41ec-91fe-ba9644669489"  # the root sheet's instance path
R2 = "00000000-0000-0000-0000-00003ebf8187"


def _only_instance_entry(sheet: Path, uuid: str, *, project: str, path: str, ref: str) -> None:
    """Replace the instance data of the symbol ``uuid`` by one entry ``(project <project>
    (path <path> (reference <ref>) (unit 1)))``, through the write layer; its Reference
    property is left as it is."""
    from kicad_tools.sexp.parser import SExp

    root = write_layer.load(sheet)
    for symbol in root.find_children("symbol"):
        if any(u.get_string(0) == uuid for u in symbol.find_children("uuid")):
            (instances,) = symbol.find_children("instances")
            instances.children[:] = [
                SExp.list(
                    "project",
                    write_layer.string(project),
                    SExp.list(
                        "path",
                        write_layer.string(path),
                        SExp.list("reference", write_layer.string(ref)),
                        SExp.list("unit", write_layer.number(1)),
                    ),
                )
            ]
            write_layer.save(root, sheet)
            return
    raise AssertionError(f"no symbol {uuid} in {sheet}")


# --- fix round 2 (delta review 1 of c9598a8) ----------------------------------------------

U1_UNIT2 = "00000000-0000-0000-0000-00003ebf7dad"  # U1's unit 2 (lib symbol 74LS125_6, only this one)
STALE_ENTRY = "instance data does not match the sheet hierarchy; annotate in KiCad"


def test_a_stale_only_entry_is_refused_even_when_kicad_cli_agrees(kicad_demo, tmp_path: Path) -> None:
    """Fix a on its own: R2's only instance entry sits at a deleted sheet's path but names R2,
    so kicad-cli's netlist matches the sheets symbol by symbol. The entry is still not KiCad's
    data for this hierarchy: refused by name, the user annotates in KiCad."""
    project = kicad_demo("sonde xilinx")
    sch = project / "sonde xilinx.kicad_sch"
    _only_instance_entry(sch, R2, project="sonde xilinx", path=SONDE_ROOT + "/" + DELETED_SHEET, ref="R2")

    result = si.propose_schematic_import(project / "sonde xilinx.kicad_pcb", output_dir=tmp_path / "out")

    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert STALE_ENTRY in result["reason"], result["reason"]
    assert f"R2 uuid {R2} in sonde xilinx.kicad_sch" in result["reason"], result["reason"]
    assert not (tmp_path / "out").exists()


def _edit_netlist_uuids(out: Path, change: dict[str, str | None]) -> None:
    """Replace each symbol uuid in ``change`` by its value (``None`` drops it) in the
    ``(tstamps ...)`` of the netlist's components, through the S-expression API; the
    references stay."""
    root = write_layer.load(out)
    for block in root.find_children("components"):
        for comp in block.find_children("comp"):
            for tstamps in comp.find_children("tstamps"):
                for i in range(len(tstamps.values)):
                    new = change.get(tstamps.get_string(i) or "", "")
                    if new:
                        write_layer.set_string(tstamps, i, new)
                tstamps.children[:] = [
                    c for c in tstamps.children if not (c.is_atom and str(c.value) in change and change[str(c.value)] is None)
                ]
    out.write_text(write_layer.serialise(root), encoding="utf-8")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            {R1: R2, R2: R1},
            [
                f"R1 uuid {R1} in sonde xilinx.kicad_sch: kicad-cli's netlist names it R2",
                f"R2 uuid {R2} in sonde xilinx.kicad_sch: kicad-cli's netlist names it R1",
            ],
        ),
        ({U1_UNIT2: None}, [f"U1 uuid {U1_UNIT2} in sonde xilinx.kicad_sch: kicad-cli's netlist does not list it"]),
    ],
    ids=["two-symbols-swapped", "a-unit-missing-from-its-part"],
)
def test_a_netlist_naming_a_symbol_differently_is_refused(
    kicad_demo, tmp_path: Path, change: dict, expected: list[str]
) -> None:
    """Fix b on its own: the schematic is untouched, but the netlist lists R1's uuid under R2
    and R2's under R1, or U1's component (on the root sheet, like all of U1's units) lacks
    unit 2's uuid, as when kicad-cli gave that unit to another part. Same reference set, same
    instance data; only the per-uuid comparison sees it."""
    from kicad_tools.operations.netlist import Netlist

    project = kicad_demo("sonde xilinx")

    def exporter(sch: Path, out: Path):
        si._kicad_cli_netlist(sch, out)
        _edit_netlist_uuids(out, change)
        return Netlist.load(out)

    result = si.propose_schematic_import(
        project / "sonde xilinx.kicad_pcb", output_dir=tmp_path / "out", netlist_exporter=exporter
    )

    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "the sheets and kicad-cli's netlist name a symbol differently: " in result["reason"], result["reason"]
    for text in expected:
        assert text in result["reason"], result["reason"]


def _drop_lib_symbol(sheet: Path, name: str) -> None:
    """Remove the embedded ``(lib_symbols (symbol <name> ...))`` entry, through the write layer."""
    root = write_layer.load(sheet)
    (table,) = root.find_children("lib_symbols")
    before = len(table.children)
    table.children[:] = [c for c in table.children if not (c.name == "symbol" and c.get_string(0) == name)]
    assert len(table.children) == before - 1, f"no lib symbol {name} in {sheet}"
    write_layer.save(root, sheet)


def test_an_unreadable_unit_count_is_a_mismatch(kicad_demo, tmp_path: Path) -> None:
    """Review low finding: a unit count that cannot be read (U1 unit 2's embedded lib symbol
    74LS125_6 removed) was left out of the comparison. It now fails closed."""
    project = kicad_demo("sonde xilinx")
    _drop_lib_symbol(project / "sonde xilinx.kicad_sch", "74LS125_6")

    result = si.propose_schematic_import(project / "sonde xilinx.kicad_pcb", output_dir=tmp_path / "out")

    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "U1 (unit count unreadable): " in result["reason"], result["reason"]
    assert f"U1 unit 2 value '74LS125' footprint '{DIP14}' sonde_xilinx:74LS125_6 (unit count unknown)" in result[
        "reason"
    ]


def test_an_exporter_that_writes_no_netlist_file_is_refused(kicad_demo, tmp_path: Path) -> None:
    """Without the netlist file there is nothing to match symbol by symbol: fail closed."""
    project = kicad_demo("sonde xilinx")

    def exporter(sch: Path, out: Path):
        netlist = si._kicad_cli_netlist(sch, out)
        out.unlink()
        return netlist

    result = si.propose_schematic_import(
        project / "sonde xilinx.kicad_pcb", output_dir=tmp_path / "out", netlist_exporter=exporter
    )

    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "netlist file could not be read" in result["reason"], result["reason"]

JETSON = "jetson-agx-thor-baseboard"

J1_UNIT2 = "48de9417-629d-4e35-936c-4de92aa18993"  # som_io2.kicad_sch

NAMED_DIFFERENTLY = "the sheets and kicad-cli's netlist name a symbol differently: "


def _reason_problems(reason: str, prefix: str) -> set[str]:
    """The ``; ``-separated problems after ``prefix`` in a refusal reason."""
    assert reason.startswith(prefix), reason
    return set(reason[len(prefix) :].split("; "))

J1_LIB = "antmicroB2BConnectors:Hermaphroditic_Molex_203456-0003_CUSTOM_Jetson_AGX_Thor_H8mm"


def _drop_lib_body(sheet: Path, lib: str, body: str) -> None:
    """Remove the body ``(symbol <body> ...)`` from the embedded ``(lib_symbols (symbol <lib>
    ...))`` entry, through the write layer."""
    root = write_layer.load(sheet)
    (table,) = root.find_children("lib_symbols")
    (entry,) = [c for c in table.find_children("symbol") if c.get_string(0) == lib]
    before = len(entry.children)
    entry.children[:] = [c for c in entry.children if not (c.name == "symbol" and c.get_string(0) == body)]
    assert len(entry.children) == before - 1, f"no body {body} in {lib} in {sheet}"
    write_layer.save(root, sheet)


def test_a_unit_on_another_sheet_without_readable_pins_is_refused(kicad_demo, tmp_path: Path) -> None:
    """jetson-agx-thor-baseboard: the body of J1's unit 2 (``..._2_1``) is removed from
    som_io2.kicad_sch's embedded lib symbol. Units 3 to 11 keep theirs, so the unit count (11)
    still agrees with the other sheets and the duplicate scan passes. Unit 2 sits on another
    sheet than kicad-cli's J1, and none of its pins can be read: unknown fails closed."""
    project = kicad_demo(JETSON)
    _drop_lib_body(project / "som_io2.kicad_sch", J1_LIB, "Hermaphroditic_Molex_203456-0003_CUSTOM_Jetson_AGX_Thor_H8mm_2_1")

    result = si.propose_schematic_import(project / f"{JETSON}.kicad_pcb", output_dir=tmp_path / "out")

    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert _reason_problems(result["reason"], NAMED_DIFFERENTLY) == {
        f"J1 unit 2 uuid {J1_UNIT2} in som_io2.kicad_sch: a unit on another sheet than kicad-cli's J1, "
        "and no pin of unit 2 can be read from the sheet's embedded lib symbol",
    }, result["reason"]
