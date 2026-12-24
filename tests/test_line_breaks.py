"""No raw line break reaches a KiCad file we write (build ticket 25).

KiCad writes a line break inside a quoted value as ``\\n`` (``\\r``) and reads its files line
by line. A raw line feed inside a string leaves the token open: in a sub-sheet KiCad leaves
the whole sheet out of the design with no error (mixelpixx #423; on ``complex_hierarchy`` the
netlist falls from 68 components to 10 and ``kicad-cli`` still exits 0).

Every test here works on a copy of KiCad's own ``complex_hierarchy`` demo (``kicad_demo``
fixture, never vendored) and grades with ``kicad-cli`` output, never with a tool's return
value: the netlist component count (68 before, 68 after unless the write adds a part), the
values KiCad reads back (its netlist, or its own re-save via ``upgrade --force``), and the raw
bytes of every quoted string in the written files.

KiCad files are written only through the tools under test, ``kicad_tools``' object model or
the write layer, on ``tmp_path`` copies (CLAUDE.md hard rule 1).
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import Document, SExp, parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli
from boardproof import write_layer as wl
from tests._table import pick
from tests._fixture_copy import copy_fixture

DEMO = "complex_hierarchy"
ROOT = "complex_hierarchy.kicad_sch"
SUB = "ampli_ht.kicad_sch"  # the sub-sheet, used twice by the root
COMPONENTS = 68  # kicad-cli 10.0.7 on the installed demo; asserted again before every write
BREAKS = {"LF": "\n", "CR": "\r", "CRLF": "\r\n"}


# --------------------------------------------------------------------------- oracles


def _cli() -> str:
    return str(kicad_cli.find_kicad_cli())


def netlist(project: Path) -> tuple[int, list[dict[str, str]]]:
    """``kicad-cli sch export netlist`` of the project's root: the component count and each
    component's ref, value and footprint as KiCad read them."""
    out = project.parent / f"{project.name}-netlist.net"
    proc = subprocess.run(
        [_cli(), "sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(out), str(project / ROOT)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    assert out.is_file(), f"kicad-cli wrote no netlist (exit {proc.returncode}): {proc.stderr[-500:]}"
    root = parse_string(out.read_text(encoding="utf-8"))
    out.unlink()
    comps = [c for c in root.find("components").children if c.name == "comp"]
    fields = []
    for comp in comps:
        fields.append({
            key: (comp.find(key).get_string(0) if comp.find(key) is not None else "")
            for key in ("ref", "value", "footprint")
        })
    return len(comps), fields


@pytest.fixture
def project(kicad_demo) -> Path:
    """A fresh copy of ``complex_hierarchy`` whose netlist holds the 68 components."""
    copy = kicad_demo(DEMO)
    count, _ = netlist(copy)
    assert count == COMPONENTS, f"the installed demo has {count} components, not {COMPONENTS}"
    return copy


# --------------------------------------------------------------------------- step 1: the facts


def test_the_oracle_sees_a_dropped_sub_sheet(project: Path) -> None:
    """Negative control: a sub-sheet KiCad cannot load leaves the netlist with 10 components
    and kicad-cli still writes it. The 68-count assertions below can therefore see a drop.
    (An unknown token after the symbols drops nothing: KiCad keeps what it read before.)"""
    sheet = project / SUB
    doc = Document.load(sheet)
    doc.root.children.insert(1, SExp.list("boardproof_marker", 1))  # unknown token, not raw text
    doc.save(sheet)
    count, _ = netlist(project)
    assert count == 10


# --------------------------------------------------------------------------- the tools


def _tools(module) -> dict:
    mcp = MCPServer("t25")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def sch_tools() -> dict:
    from boardproof.toolsets import schematic

    return _tools(schematic)


def _unchanged(project: Path, before: dict[str, bytes]) -> None:
    after = {p.name: p.read_bytes() for p in project.glob("*.kicad_sch")}
    assert after == before


def _snapshot(project: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in project.glob("*.kicad_sch")}


def _footprints_of(fields: list[dict[str, str]], ref: str) -> list[str]:
    return [f["footprint"] for f in fields if f["ref"] == ref]


def _placed_symbol(root: SExp, ref: str) -> SExp:
    for sym in root.find_all("symbol"):
        if sym.find("lib_id") is None:
            continue
        if any(p.get_string(0) == "Reference" and p.get_string(1) == ref for p in sym.find_all("property")):
            return sym
    raise AssertionError(f"no placed symbol {ref}")


def _footprint_property(root: SExp, ref: str) -> SExp:
    return next(p for p in _placed_symbol(root, ref).find_all("property") if p.get_string(0) == "Footprint")


def test_assign_footprints_self_check_fires_on_a_corrupted_write(project: Path, sch_tools: dict, monkeypatch) -> None:
    """The self-check (decision 4): the temporary sheet is reloaded and must serialise as the
    tree did. A write that lands a different footprint (still a file KiCad loads, so the
    parse check passes) is caught before the move. Decision 9: a failed self-check is a
    demonstrated tool fault, ``ok: false`` with ``write_not_verified`` (not ``incomplete``),
    and the result lists each mismatch: expected, actual, file location (fix round 2). Every
    sheet byte-identical, no temporary file left."""
    real = wl._write_temp

    def corrupted(text: str, path: Path) -> Path:
        return real(text.replace('"Lib:FP"', '"Lib:XX"'), path)

    monkeypatch.setattr(wl, "_write_temp", corrupted)
    before = _snapshot(project)

    result = sch_tools["assign_footprints"](str(project / ROOT), {"RV201": "Lib:FP", "RV301": "Lib:FP"})

    assert result["ok"] is False and result["status"] == "error", result
    assert result["error"] == "write_not_verified" and SUB in result["reason"]
    assert not result["reason"].startswith("write_not_verified: write_not_verified")
    mismatches = result["mismatches"]
    assert mismatches["count"] == 1
    (item,) = mismatches["items"]
    assert item["file"] == SUB and item["references"] == ["RV201", "RV301"]
    assert (item["expected"], item["actual"]) == ("Lib:FP", "Lib:XX")
    assert item["symbol"]  # the symbol's uuid: where in the file
    assert result["write_check"]["missing"]["count"] == 1  # the node-level view, as board_outline reports it
    assert result["written_sheets"] == []
    _unchanged(project, before)
    assert not list(project.glob(".*.tmp"))
    assert netlist(project)[0] == COMPONENTS


# --------------------------------------------------------------------------- assign_footprints on a sheet used twice
#
# Delta review 1 (fix round 2), blocker 1: ``ampli_ht.kicad_sch`` is used twice, so each of its
# symbols is placed as two instances (RV201 and RV301). KiCad keeps one ``Footprint`` property
# per symbol, shared by both, and the symbol's ``Reference`` property holds the first instance's
# reference only. Matching on that property set RV301 silently with RV201, called RV301 "not
# placed", and gave RV301 RV201's id when the two ids differed.


@pytest.mark.parametrize(("named", "other"), [("RV201", "RV301")])
def test_assign_footprints_refuses_one_instance_of_a_shared_symbol(
    project: Path, sch_tools: dict, named: str, other: str
) -> None:
    """Naming one instance of a symbol on a reused sheet would change the other too: refused
    before anything is written, naming the instance left out. RV301 is a placed instance:
    never "no placed symbol"."""
    before = _snapshot(project)

    result = sch_tools["assign_footprints"](str(project / ROOT), {named: "Lib:FP"})

    assert result["status"] != "ok", result
    assert f"{named} shares its symbol with {other}" in result["reason"]
    assert "map both to the same id" in result["reason"]
    assert "no placed symbol" not in str(result)
    assert "backup_dir" not in result  # refused before the backup, before any write
    _unchanged(project, before)
    assert netlist(project)[0] == COMPONENTS


def test_assign_footprints_refuses_two_ids_for_one_symbol(project: Path, sch_tools: dict) -> None:
    """RV201 and RV301 share one Footprint property: two different ids cannot both hold."""
    before = _snapshot(project)

    result = sch_tools["assign_footprints"](str(project / ROOT), {"RV201": "Lib:A", "RV301": "Lib:B"})

    assert result["status"] != "ok", result
    assert "RV201" in result["reason"] and "RV301" in result["reason"]
    assert "'Lib:A'" in result["reason"] and "'Lib:B'" in result["reason"]
    assert "no placed symbol" not in str(result)
    _unchanged(project, before)


def test_assign_footprints_names_a_component_it_changed_outside_the_mapping(
    project: Path, sch_tools: dict, monkeypatch
) -> None:
    """Backstop: kicad-cli's netlist before and after the write. A component outside the
    mapping whose footprint changed is an error naming it, with the backup to go back to.
    Unreachable with the staging above, so the writer is patched to change R201's symbol too
    (it still saves and self-checks exactly the tree it was handed)."""
    from boardproof.toolsets import schematic

    real = schematic._save_footprint_sheet

    def stowaway(sheet: Path, root: SExp, *rest) -> None:
        if sheet.name == SUB:
            wl.set_string(_footprint_property(root, "R201"), 1, "Lib:STOWAWAY")
        real(sheet, root, *rest)

    monkeypatch.setattr(schematic, "_save_footprint_sheet", stowaway)

    result = sch_tools["assign_footprints"](str(project / ROOT), {"RV201": "Lib:FP", "RV301": "Lib:FP"})

    assert result["ok"] is False and result["status"] == "error", result
    assert result["error"] == "footprint_changed_outside_mapping"
    assert "R201" in result["reason"] and "R301" in result["reason"]
    assert {c["ref"] for c in result["changed_outside_mapping"]["items"]} == {"R201", "R301"}
    assert Path(result["backup_dir"]).is_dir()
    _, fields = netlist(project)
    assert _footprints_of(fields, "R201") == ["Lib:STOWAWAY"]  # the fault was real, and reported


def test_assign_footprints_names_a_write_layer_code_once(project: Path, sch_tools: dict, monkeypatch) -> None:
    """Delta review 1, low: the reason read "parse_check_failed: parse_check_failed: ..."."""

    def refuses(written, kind, *, target=None):
        raise wl.WriteLayerError("parse_check_failed", "kicad-cli could not load it")

    monkeypatch.setattr(wl, "parse_check", refuses)
    before = _snapshot(project)

    result = sch_tools["assign_footprints"](str(project / ROOT), {"RV201": "Lib:FP", "RV301": "Lib:FP"})

    assert result["error"] == "parse_check_failed", result
    assert result["reason"].count("parse_check_failed") == 1, result["reason"]
    _unchanged(project, before)


# --------------------------------------------------------------------------- sheet names and sheet pins


def _effects(justify: str) -> SExp:
    return SExp.list(
        "effects",
        SExp.list("font", SExp.list("size", wl.number(1.27), wl.number(1.27))),
        SExp.list("justify", wl.symbol(justify)),
    )


def _sheet_pin(name: str, x: float, y: float) -> SExp:
    """A sheet pin on a sheet's right edge, built from typed atoms (KiCad 10's form)."""
    return SExp.list(
        "pin", wl.string(name), wl.symbol("input"),
        SExp.list("at", wl.number(x), wl.number(y), wl.number(0)),
        SExp.list("uuid", wl.string(str(uuid.uuid4()))),
        _effects("right"),
    )


def _insert_before(root: SExp, name: str, node: SExp) -> None:
    index = next(i for i, child in enumerate(root.children) if child.name == name)
    root.children.insert(index, node)


def _root_with_sheet_pin(project: Path, pin_name: str) -> SExp:
    """The root of ``project`` with a sheet pin named ``pin_name`` on its first sheet's right
    edge, placed from the raw ``(at)`` and ``(size)`` of that sheet."""
    root = wl.load(project / ROOT)
    sheet = next(iter(root.find_all("sheet")))
    at, size = sheet.find("at"), sheet.find("size")
    assert at is not None and size is not None
    right_edge = float(at.children[0].value) + float(size.children[0].value)
    _insert_before(sheet, "instances", _sheet_pin(pin_name, right_edge, float(at.children[1].value) + 3.81))
    return root


@pytest.mark.parametrize("brk", pick(BREAKS, 2), ids=pick(list(BREAKS), 2))
def test_the_write_layer_refuses_a_line_break_in_a_sheet_pin_name(project: Path, brk: str) -> None:
    """A sheet-pin name is the one field where escaping is not enough: KiCad 10.0.7 writes it
    unescaped (next test), so the next save in KiCad breaks the root. The layer refuses it
    by name before any file is written. No tool writes sheet pins today."""
    before = _snapshot(project)
    root = _root_with_sheet_pin(project, f"PIN{BREAKS[brk]}name")
    with pytest.raises(wl.WriteLayerError) as refused:
        wl.save(root, project / ROOT)
    assert refused.value.code == "line_break_in_sheet_pin"
    assert refused.value.details["pins"] == [f"PIN{BREAKS[brk]}name"]
    _unchanged(project, before)
    assert not list(project.glob(".*.tmp"))


# --------------------------------------------------------------------------- libraries and projects


@pytest.mark.parametrize("brk", pick(BREAKS, 0), ids=pick(list(BREAKS), 0))
def test_register_library_asset_never_writes_a_raw_line_break(project: Path, brk: str) -> None:
    """The lib tables are read by KiCad's own S-expression lexer. ``kicad_tools``' ``to_string``
    escapes a LF but writes a CR raw; a nickname is one token of a lib id, so the tool refuses
    any line break and names the parameter."""
    from boardproof.toolsets import library

    copy_fixture(project / "complex_hierarchy.pretty", project / "extra.pretty")
    table = project / "fp-lib-table"
    before = table.read_bytes()
    result = _tools(library)["register_library_asset"](
        str(project), footprint_lib_path=str(project / "extra.pretty"), nickname=f"extra{BREAKS[brk]}lib"
    )
    assert result["status"] == "error", result
    assert "nickname" in result["footprint"]["reason"]
    assert table.read_bytes() == before


@pytest.mark.parametrize("brk", pick(BREAKS, 0), ids=pick(list(BREAKS), 0))
def test_generate_footprint_refuses_a_line_break_by_name(tmp_path: Path, brk: str) -> None:
    """``kicad_tools``' ``Footprint.to_sexp`` escapes nothing: a LF or CR in ``name`` reached
    the ``.kicad_mod`` raw. A footprint name is one line, so the tool refuses it."""
    from boardproof.toolsets import sourcing

    out = tmp_path / "fp" / "x.kicad_mod"
    result = _tools(sourcing)["generate_footprint"](
        package_type="chip",
        output_path=str(out),
        params=sourcing.FootprintParams(size="0603", name=f"R_0603{BREAKS[brk]}x"),
    )
    assert result["status"] != "ok"
    assert "name" in result["reason"]
    assert not out.exists()
