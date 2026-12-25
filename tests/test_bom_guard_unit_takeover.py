"""The BOM's guard catches a part that takes a free unit of another part's reference (build ticket 73).

``sheet_tree.netlist_disagreement`` is the guard ``export_manufacturing_package`` runs before it
writes a BOM from kicad-cli's netlist (build ticket 26), and ``verify_board``'s netlist count
guard runs it too (build ticket 50). It used the unit rule alone: a reference names two parts
only when one unit repeats. When a different symbol takes a free unit of a multi-unit part's
reference, no unit repeats, kicad-cli's netlist keeps one of the two and drops the other with
exit 0, and the BOM shipped without it. The guard now applies build ticket 68's rule: a unit
repeats, or the units of one reference differ in Value, Footprint or the unit count of their
embedded lib symbol (an unreadable count fails closed), and it names the rule that fired.

Tested at the guard's public seam and at the BOM's, ``export_manufacturing_package``, on copies
of KiCad demos (``kicad_demo``). Every schematic change goes through ``boardproof.write_layer``
(the helpers of ``tests/test_import_duplicate_scan.py``).
"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from boardproof import sheet_tree, write_layer
from boardproof.toolsets import manufacturing
from tests._table import pick
from tests.test_import_duplicate_scan import (
    DELETED_SHEET,
    DIP14,
    R1,
    R2,
    SONDE_ROOT,
    STALE_ENTRY,
    U1_UNIT2,
    _drop_lib_symbol,
    _only_instance_entry,
    _rename_symbol,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

U1_UNIT1 = "00000000-0000-0000-0000-00003ebf7d9f"  # U1's unit 1 (a 74LS125 gate, four units)
DUPLICATE_ENTRIES = "more than one instance entry at the symbol's own sheet use"
RESISTOR_FP = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal"


def _bom(result: dict) -> dict[str, tuple[str, str]]:
    """Designator -> (Comment, Footprint) of the BOM file."""
    rows: dict[str, tuple[str, str]] = {}
    with open(result["bom"], newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            for ref in row["Designator"].split(","):
                rows[ref.strip()] = (row["Comment"], row["Footprint"])
    return rows


def _takeover(kicad_demo, mover: str, **properties: str) -> Path:
    """sonde xilinx with U1's unit 1 renamed U9 and ``mover`` renamed U1 (it takes the free
    unit 1); returns the root sheet."""
    project = kicad_demo("sonde xilinx")
    sch = project / "sonde xilinx.kicad_sch"
    _rename_symbol(sch, U1_UNIT1, "U9")
    _rename_symbol(sch, mover, "U1", **properties)
    return sch


def test_the_bom_is_refused_when_a_resistor_takes_a_free_unit_of_the_74ls125(kicad_demo, tmp_path: Path) -> None:
    """The ticket's construction: R1 renamed U1 takes U1's free unit 1. kicad-cli's netlist
    lists U1 as the 100 ohm resistor and drops the 74LS125 package U1 without an error (checked
    first, kicad-cli 10); before ticket 73 the BOM shipped that way (status ok, U1 = '100')."""
    sch = _takeover(kicad_demo, R1)
    listed = {c["ref"]: (c["value"], c["footprint"]) for c in sheet_tree.netlist_components(sch)}
    assert listed["U1"] == ("100", RESISTOR_FP)  # kicad-cli kept the resistor, dropped the 74LS125

    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "mfg")

    assert result["bom"] is None, result
    assert any(
        "U1 (different values, different footprints, different unit counts): " in e for e in result["errors"]
    ), result["errors"]
    assert not list((tmp_path / "mfg").glob("bom_*.csv"))


def test_an_unreadable_unit_count_fails_closed(kicad_demo) -> None:
    """U1 unit 2's embedded lib symbol 74LS125_6 removed: its unit count cannot be read, so
    the units of U1 cannot be shown to be one part. Refused, never passed."""
    project = kicad_demo("sonde xilinx")
    sch = project / "sonde xilinx.kicad_sch"
    _drop_lib_symbol(sch, "74LS125_6")

    problems = sheet_tree.netlist_disagreement(sheet_tree.walk(sch), [c["ref"] for c in sheet_tree.netlist_components(sch)])

    text = "; ".join(problems)
    assert "U1 (unit count unreadable): " in text, problems
    assert f"U1 unit 2 value '74LS125' footprint '{DIP14}' sonde_xilinx:74LS125_6 (unit count unknown)" in text


def _add_entry_at_live_path(
    sheet: Path, uuid: str, *, project: str | None, ref: str, path: str = SONDE_ROOT
) -> None:
    """Give the symbol ``uuid`` a second ``(path <path> (reference <ref>) (unit 1))`` entry
    (``path`` spelled as given, the root sheet's by default) in a new ``(project <project>)``
    block after its own when ``project`` is given, else as a second ``path`` inside its own
    project block. Written through the write layer; the Reference property stays as it is."""
    from kicad_tools.sexp.parser import SExp

    root = write_layer.load(sheet)
    for symbol in root.find_children("symbol"):
        if any(u.get_string(0) == uuid for u in symbol.find_children("uuid")):
            (instances,) = symbol.find_children("instances")
            entry = SExp.list(
                "path",
                write_layer.string(path),
                SExp.list("reference", write_layer.string(ref)),
                SExp.list("unit", write_layer.number(1)),
            )
            if project is None:
                instances.find_children("project")[-1].children.append(entry)
            else:
                instances.children.append(SExp.list("project", write_layer.string(project), entry))
            write_layer.save(root, sheet)
            return
    raise AssertionError(f"no symbol {uuid} in {sheet}")


PROJECT_NAMES = {
    "foreign-project": "other",
    "same-project": None,
    "other-case": "Sonde Xilinx",
    "padded-name": " sonde xilinx",
}


@pytest.mark.parametrize("project", pick(PROJECT_NAMES.values(), 0), ids=pick(PROJECT_NAMES.keys(), 0))
def test_a_second_entry_at_the_live_path_that_renames_a_unit_to_another_part_is_refused(
    kicad_demo, tmp_path: Path, project: str | None
) -> None:
    """U1's unit 2 gets a second instance entry at the live sheet use's path, naming another
    existing part. kicad-cli 10 takes the LAST entry at a path, whatever project it belongs to:
    its netlist lists that part as a 74LS125 in DIP-14 and drops the real one (checked), exit 0.
    ``placed_instances`` read this project's entry first, so the symbol was not ``stale_only``
    and the BOM shipped a wrong part. A symbol with more than one entry at its own sheet use is
    refused by name, whatever project the entries belong to and whichever part they name (which
    part is not read by the check, so one stands for all: issue 618)."""
    project_dir = kicad_demo("sonde xilinx")
    sch = project_dir / "sonde xilinx.kicad_sch"
    _add_entry_at_live_path(sch, U1_UNIT2, project=project, ref="R14")
    listed = {c["ref"]: (c["value"], c["footprint"]) for c in sheet_tree.netlist_components(sch)}
    assert listed["R14"] == ("74LS125", DIP14)  # kicad-cli took the last entry

    result = manufacturing.export_manufacturing_package(project_dir / "sonde xilinx.kicad_pcb", tmp_path / "mfg")

    assert result["bom"] is None, result
    assert any(
        DUPLICATE_ENTRIES in e and f"U1 uuid {U1_UNIT2} in sonde xilinx.kicad_sch" in e and "R14" in e
        for e in result["errors"]
    ), result["errors"]


def test_a_stale_only_entry_is_refused_even_when_kicad_cli_agrees(kicad_demo) -> None:
    """R2's only instance entry sits at a deleted sheet's path but names R2: kicad-cli agrees
    today, but the entry is not KiCad's data for this hierarchy. Refused by name."""
    project = kicad_demo("sonde xilinx")
    sch = project / "sonde xilinx.kicad_sch"
    _only_instance_entry(sch, R2, project="sonde xilinx", path=SONDE_ROOT + "/" + DELETED_SHEET, ref="R2")

    problems = sheet_tree.netlist_disagreement(sheet_tree.walk(sch), [c["ref"] for c in sheet_tree.netlist_components(sch)])

    assert any(STALE_ENTRY in p and f"R2 uuid {R2} in sonde xilinx.kicad_sch" in p for p in problems), problems


def test_the_gate_does_not_pass_a_part_on_a_free_unit_of_another_parts_reference(kicad_demo) -> None:
    """verify_board's netlist count guard (build ticket 50) runs the same guard: with clean DRC
    reports the takeover lowers the verdict and names U1 with the rules that fired."""
    from tests.test_verify_board_netlist_guard import _clean_gate

    sch = _takeover(kicad_demo, R1)

    result = _clean_gate(sch.with_suffix(".kicad_pcb"))

    assert result["verdict"] != "PASS", result
    assert any(
        r.startswith("netlist count guard: a reference names more than one placed symbol: ")
        and "U1 (different values, different footprints, different unit counts): " in r
        for r in result["incomplete_reasons"]
    ), result["incomplete_reasons"]


# kicad-cli 10 reads an instance path as a vector of ids (build ticket 73, measured on sonde xilinx
# and pic_programmer): case does not matter, empty segments are dropped, a segment may be 32 hex
# digits, braced, or an 8-digit legacy timestamp, and the project name is ignored. Each spelling
# below was measured to make the entry the symbol's LIVE entry (kicad-cli takes the last one).
SPELLINGS = {
    "uppercase": lambda p: p.upper(),
    "trailing-slash": lambda p: p + "/",
    "doubled-slash": lambda p: p.replace("/", "//"),
    "no-leading-slash": lambda p: p[1:],
    "no-hyphens": lambda p: p.replace("-", ""),
    "braced": lambda p: "/".join(f"{{{seg}}}" if seg else seg for seg in p.split("/")),
    "braced-no-hyphens": lambda p: "/".join(f"{{{seg.replace('-', '')}}}" if seg else seg for seg in p.split("/")),
    "braced-no-hyphens-uppercase": lambda p: "/".join(
        f"{{{seg.replace('-', '')}}}".upper() if seg else seg for seg in p.split("/")
    ),
    "exact": lambda p: p,
}


R4 = "84fb99cd-cd4d-45fa-95d5-fc922374f67b"


def _disagreement(root: Path) -> list[str]:
    refs = [c["ref"] for c in sheet_tree.netlist_components(root)]
    return sheet_tree.netlist_disagreement(sheet_tree.walk(root), refs)


UNPROVEN = "an instance path or symbol_instances key whose reading by kicad-cli is not proven"


@pytest.mark.parametrize(
    "path",
    [
        " " + SONDE_ROOT,
    ],
    ids=["leading-space"],
)
def test_an_instance_path_that_is_not_proven_to_be_read_as_kicad_does_is_refused(kicad_demo, path: str) -> None:
    """A path in a form nobody measured (kicad-cli read each of these as no live path, but that is
    only the cases measured) is refused by name, so a spelling nobody thought of cannot fail open."""
    project_dir = kicad_demo("sonde xilinx")
    sch = project_dir / "sonde xilinx.kicad_sch"
    _add_entry_at_live_path(sch, U1_UNIT2, project=None, ref="R14", path=path)

    problems = _disagreement(sch)

    assert any(UNPROVEN in p and f"U1 uuid {U1_UNIT2} in sonde xilinx.kicad_sch" in p for p in problems), problems


def _to_legacy_table(sheet: Path, *, key_of: dict[str, str], ref_of: dict[str, str] | None = None) -> None:
    """Rewrite ``sheet`` the KiCad 6 way through the write layer: version 20211123, no
    ``(instances)`` on any symbol, one ``(symbol_instances)`` table with a ``(path "/<symbol
    uuid>" (reference R) (unit N))`` entry per placed symbol (the root has no uuid in the key).
    ``key_of`` maps a symbol uuid to the key to write for it instead, ``ref_of`` to the
    reference; the Reference properties stay as they are."""
    from kicad_tools.sexp.parser import SExp

    root = write_layer.load(sheet)
    table = SExp.list("symbol_instances")
    for symbol in root.find_children("symbol"):
        uuid = symbol.find_children("uuid")[0].get_string(0)
        for instances in list(symbol.find_children("instances")):
            for block in instances.find_children("project"):
                for entry in block.find_children("path"):
                    ref = (ref_of or {}).get(uuid) or entry.find_children("reference")[0].get_string(0)
                    unit = entry.find_children("unit")[0]
                    table.children.append(
                        SExp.list(
                            "path",
                            write_layer.string(key_of.get(uuid, "/" + uuid)),
                            SExp.list("reference", write_layer.string(ref)),
                            SExp.list("unit", write_layer.number(int(unit.get_value(0)))),
                        )
                    )
            symbol.children.remove(instances)
    for version in root.find_children("version"):
        write_layer.set_number(version, 0, 20211123)
    root.children.append(table)
    write_layer.save(root, sheet)


@pytest.mark.parametrize("key", ["/zz", "/urn:uuid:" + U1_UNIT2, " /" + U1_UNIT2], ids=["text", "urn", "space"])
def test_a_legacy_table_key_that_is_not_proven_to_be_read_as_kicad_does_is_refused(kicad_demo, key: str) -> None:
    project_dir = kicad_demo("sonde xilinx")
    sch = project_dir / "sonde xilinx.kicad_sch"
    _to_legacy_table(sch, key_of={U1_UNIT2: key})

    problems = _disagreement(sch)

    assert any(UNPROVEN in p and f"symbol_instances path {key!r}" in p for p in problems), problems


def test_two_legacy_table_keys_for_one_path_are_refused(kicad_demo) -> None:
    """Which of two keys that read as the same path kicad-cli keeps is not measured: refused."""
    from kicad_tools.sexp.parser import SExp

    project_dir = kicad_demo("sonde xilinx")
    sch = project_dir / "sonde xilinx.kicad_sch"
    _to_legacy_table(sch, key_of={U1_UNIT2: "/" + U1_UNIT2.upper()})
    root = write_layer.load(sch)
    root.find_children("symbol_instances")[0].children.append(
        SExp.list(
            "path",
            write_layer.string("/" + U1_UNIT2),
            SExp.list("reference", write_layer.string("U1")),
            SExp.list("unit", write_layer.number(2)),
        )
    )
    write_layer.save(root, sch)

    problems = _disagreement(sch)

    assert any(UNPROVEN in p and "a second entry for the same path" in p for p in problems), problems


@pytest.mark.parametrize("spelling", SPELLINGS.values(), ids=SPELLINGS.keys())
def test_the_import_stale_check_reads_instance_paths_as_kicad_does(spelling) -> None:
    """``schematic_import._stale_only_entries`` (called by the import) compared paths as strings, so
    an entry at the use's path in another spelling counted as stale and a symbol KiCad reads fine
    was refused. It compares by ``path_key`` now; a path ``path_key`` rejects still counts as stale."""
    from boardproof import schematic_import

    def record(paths: list[str]) -> dict:
        return {"reference": "U1", "uuid": U1_UNIT2, "sheet": "s.kicad_sch", "path": SONDE_ROOT, "instance_paths": paths}

    assert schematic_import._stale_only_entries([record([spelling(SONDE_ROOT)])]) == []
    assert len(schematic_import._stale_only_entries([record(["/zzzz"])])) == 1
    assert len(schematic_import._stale_only_entries([record(["/5ade2176-0000-4000-8000-000000000000"])])) == 1
