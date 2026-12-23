"""The sheet of the move_region tests (issue 509), built through the tools on a new project.

Block (region ``REGION``): R1 and R2 hang on a corner-shaped wire with a tap (junction, local label IN); R1 ends in GND #PWR01.
R2 goes over a corner to R3, which stays: the horizontal wire from (63.5, 58.42) to (88.9, 58.42) crosses the edge of the
region and carries the label OUT inside it. R3 ends in GND #PWR02. A note lies in the block, a second one outside.
"""

from __future__ import annotations

from pathlib import Path

from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

SExp = write_layer.SExp
REGION = {"x1": 40.64, "y1": 33.02, "x2": 72.39, "y2": 67.31}


def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _wire(*p: float) -> dict:
    return {"p1": [p[0], p[1]], "p2": [p[2], p[3]], "route": "direct", "snap": False}


def build(directory: Path) -> Path:
    t = tools()
    sch = Path(project_toolset._project_create(str(directory / "proj"), "demo")["schematic_path"])
    done = [
        t["add_symbols"](str(sch), [
            {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"},
            {"lib_id": "Device:R", "x": 63.5, "y": 50.8, "ref": "R2", "value": "2k"},
            {"lib_id": "Device:R", "x": 88.9, "y": 62.23, "ref": "R3", "value": "3k"},
            {"lib_id": "power:GND", "x": 50.8, "y": 60.96, "ref": "#PWR01", "value": "GND"},
            {"lib_id": "power:GND", "x": 88.9, "y": 71.12, "ref": "#PWR02", "value": "GND"}]),
        t["add_wires"](str(sch), [
            _wire(50.8, 46.99, 50.8, 43.18), _wire(50.8, 43.18, 57.15, 43.18), _wire(57.15, 43.18, 63.5, 43.18), _wire(63.5, 43.18, 63.5, 46.99),
            _wire(57.15, 43.18, 57.15, 39.37), _wire(50.8, 54.61, 50.8, 60.96), _wire(63.5, 54.61, 63.5, 58.42), _wire(63.5, 58.42, 88.9, 58.42),
            _wire(88.9, 66.04, 88.9, 71.12)]),
        t["add_junctions"](str(sch), [[57.15, 43.18]]),
        t["add_labels"](str(sch), [
            {"kind": "label", "x": 57.15, "y": 39.37, "text": "IN", "snap": False},
            {"kind": "label", "x": 68.58, "y": 58.42, "text": "OUT", "snap": False}]),
        t["add_text"](str(sch), [{"text": "block", "x": 45.72, "y": 35.56}, {"text": "stays", "x": 120.65, "y": 35.56}]),
    ]
    assert all(d["status"] == "ok" for d in done), done
    return sch


# --------------------------------------------------------------------------- readers (raw nodes, kicad-cli)


def nodes(sch: Path) -> dict[str, SExp]:
    return {sheet_editing._uuid(n): n for n in write_layer.load(sch).children if not n.is_atom and sheet_editing._uuid(n)}


def symbol_at(sch: Path) -> dict[str, tuple[float, float]]:
    return {sheet_editing._ref(n): sheet_editing._at(n)[:2] for n in nodes(sch).values() if n.name == "symbol"}


def text_at(sch: Path) -> dict[str, tuple[float, float]]:
    return {n.get_string(0): sheet_editing._at(n)[:2] for n in nodes(sch).values() if n.name in ("label", "text")}


def wires(sch: Path) -> set[frozenset]:
    return {frozenset(sheet_editing._wire_ends(n)) for n in nodes(sch).values() if n.name == "wire"}


def nets(sch: Path, scratch: Path) -> set[frozenset]:
    """The groups of (reference, pin) of kicad-cli's netlist, named nets with their name."""
    parsed = write_layer.load(kicad_cli.export_netlist(sch, scratch / "read.net"))
    out = set()
    for block in parsed.find_children("nets"):
        for net in block.find_children("net"):
            name = str(net.find_children("name")[0].children[0].value)
            pins = {(str(n.find_children("ref")[0].children[0].value), str(n.find_children("pin")[0].children[0].value)) for n in net.find_children("node")}
            out.add(frozenset(pins | (set() if "Net-(" in name else {name})))
    return out


def edit(sch: Path, change) -> None:
    """Change the fixture through the write layer: ``change(root)`` edits the tree in memory."""
    root = write_layer.load(sch)
    change(root)
    write_layer.save(root, sch)
