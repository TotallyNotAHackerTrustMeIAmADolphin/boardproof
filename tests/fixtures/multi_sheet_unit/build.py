"""Rebuild this folder (issue 678): the three parts of ``verify_pass_base`` on a sub-sheet, plus U1, an LM324 whose units 1 and 2
are on ``amp_a.kicad_sch`` and 3 to 5 on ``amp_b.kicad_sch``, and U2, an LM358 whose units 1 and 2 are on ``amp_b.kicad_sch`` and
3 on ``amp_a.kicad_sch``, every pin open. Made with the project's own tools; the board takes U1 and U2
from ``propose_schematic_import``. ``python tests/fixtures/multi_sheet_unit/build.py`` from the repository root, with
``PYTHONPATH=src:.``. The uuids are new on each build; U1's DNP pick was the same on four builds (kicad-cli 10.0.9)."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from boardproof import schematic_import, sheet_authoring
from boardproof.toolsets import schematic
from boardproof.toolsets.project import _project_create
from tests.test_verify_board_netlist_guard import _hierarchical_pass_board

HERE = Path(__file__).resolve().parent
UNITS = {"amp_a": [("U1", 1), ("U1", 2), ("U2", 3)], "amp_b": [("U1", 3), ("U1", 4), ("U1", 5), ("U2", 1), ("U2", 2)]}
LIBRARY = {"U1": "LM324", "U2": "LM358"}
FOOTPRINTS = {"U1": "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm", "U2": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"}


def _ok(result: dict, status: str = "ok") -> dict:
    assert result["status"] == status, result
    return result


def main() -> None:
    server = MCPServer("build")
    schematic.build(server)
    add_symbols = next(t.fn for t in server._tool_manager.list_tools() if t.name == "add_symbols")
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        pcb = _hierarchical_pass_board(tmp)
        for name in UNITS:
            shutil.copy(_project_create(str(tmp / name), name)["schematic_path"], pcb.with_name(f"{name}.kicad_sch"))
        _ok(sheet_authoring.add_sheet_symbols(str(pcb.with_suffix(".kicad_sch")), [
            {"file": f"{name}.kicad_sch", "name": name.upper(), "x": 101.6, "y": 101.6 + 40.64 * i,
             "pins": [{"name": f"IN_{name[-1].upper()}", "direction": "input"}]} for i, name in enumerate(UNITS)]))
        for name, units in UNITS.items():
            _ok(add_symbols(str(pcb.with_name(f"{name}.kicad_sch")), [
                {"lib_id": f"Amplifier_Operational:{LIBRARY[ref]}", "ref": ref, "unit": unit, "x": 50.8 + 38.1 * i, "y": 50.8,
                 "footprint": FOOTPRINTS[ref]} for i, (ref, unit) in enumerate(units)]))
        proposal = _ok(schematic_import.propose_schematic_import(pcb, output_dir=tmp / "out"), "proposed")
        _ok(schematic_import.confirm_schematic_import(pcb, proposal["revision_token"]), "imported")
        for path in (tmp / "out").iterdir():
            if path.name.startswith("verify_pass_base.kicad_") or path.suffix == ".kicad_sch":
                shutil.copy(path, HERE / path.name)


if __name__ == "__main__":
    main()
