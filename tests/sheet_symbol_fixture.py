"""The project the tests of move_sheet_symbols and rename_sheet work on (build ticket 524), built only through the tools.

Root ``demo``: the sheet symbols ``A`` (pins IN left, OUT right) and ``B`` (pins IN left, LOOSE bottom) and R1.

* R1 pin 2 is wired to A.IN (one wire with a fixed end);
* A.OUT is wired to B.IN with the local label LINK in the middle of the wire (wiring between two sheet symbols);
* B.LOOSE has a wire with the local label LS at its end; its child label joins no symbol, so no netlist shows it.

a.kicad_sch: R10 between the hierarchical labels IN and OUT, and R11 on the local label LOC. b.kicad_sch: R20 on IN,
the hierarchical label LOOSE alone.
"""

from __future__ import annotations

from pathlib import Path

from boardproof.toolsets import project as project_toolset
from tests.rename_fixture import tools

A_IN, A_OUT, B_IN, B_LOOSE = (101.6, 55.88), (132.08, 55.88), (177.8, 55.88), (182.88, 76.2)
R1_PIN, LOOSE_END = (63.5, 55.88), (182.88, 83.82)


def wire(p1, p2):
    return {"p1": list(p1), "p2": list(p2), "route": "direct", "snap": False}


def label(text, at, kind="label", **more):
    return {"kind": kind, "text": text, "x": at[0], "y": at[1], "snap": False, **more}


def resistor(ref, x, y):
    return {"lib_id": "Device:R", "x": x, "y": y, "ref": ref, "value": "1k"}


def ok(result):
    assert result.get("status") == "ok" and result.get("ok", True) is True, result
    return result


def build(folder: Path) -> Path:
    t = tools()
    root = Path(project_toolset._project_create(str(folder / "proj"), "demo")["schematic_path"])
    ok(t["create_sheets"](str(root), [{"file": "a.kicad_sch"}, {"file": "b.kicad_sch"}]))
    a, b = str(root.parent / "a.kicad_sch"), str(root.parent / "b.kicad_sch")
    ok(t["add_symbols"](a, [resistor("R10", 50.8, 50.8), resistor("R11", 76.2, 50.8)]))
    ok(t["add_labels"](a, [label("IN", (50.8, 46.99), "hier", shape="input"), label("OUT", (50.8, 54.61), "hier", shape="output"),
                           label("LOC", (76.2, 46.99))]))
    ok(t["add_symbols"](b, [resistor("R20", 50.8, 50.8)]))
    ok(t["add_labels"](b, [label("IN", (50.8, 46.99), "hier", shape="input"), label("LOOSE", (76.2, 46.99), "hier", shape="passive")]))
    ok(t["add_symbols"](str(root), [resistor("R1", 63.5, 52.07)]))
    ok(t["add_sheet_symbols"](str(root), [
        {"file": "a.kicad_sch", "name": "A", "x": 101.6, "y": 50.8, "width": 30.48, "height": 25.4,
         "pins": [{"name": "IN", "direction": "input", "offset": 5.08}, {"name": "OUT", "direction": "output", "offset": 5.08}]},
        {"file": "b.kicad_sch", "name": "B", "x": 177.8, "y": 50.8, "width": 30.48, "height": 25.4,
         "pins": [{"name": "IN", "direction": "input", "offset": 5.08}, {"name": "LOOSE", "direction": "passive", "side": "bottom", "offset": 5.08}]}]))
    ok(t["add_wires"](str(root), [wire(R1_PIN, A_IN), wire(A_OUT, B_IN), wire(B_LOOSE, LOOSE_END)]))
    ok(t["add_labels"](str(root), [label("LINK", (152.4, 55.88)), label("LS", LOOSE_END)]))
    return root
