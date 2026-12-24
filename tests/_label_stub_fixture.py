"""Shared pieces of the issue 523 tests: sheets built with the schematic tools, and kicad-cli's netlist read without project code."""

from __future__ import annotations

import re
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture

RES = {"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R1", "value": "1k"}
TOP, BOTTOM = (101.6, 46.99), (101.6, 54.61)  # the raw (at 101.6 50.8) less and plus the library pin offset 3.81


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def new_sheet(tmp_path: Path, name: str = "proj") -> Path:
    return Path(project_toolset._project_create(str(tmp_path / name), "demo")["schematic_path"])


def add(tools: dict, sch: Path, *specs: dict) -> None:
    out = tools["add_symbols"](str(sch), list(specs))
    assert out["status"] == "ok", out


def wire(tools: dict, sch: Path, *points: tuple[float, float]) -> None:
    specs = [{"p1": list(a), "p2": list(b), "route": "direct", "snap": False} for a, b in zip(points, points[1:], strict=False)]
    assert tools["add_wires"](str(sch), specs)["status"] == "ok"


def on_pin(tools: dict, sch: Path, *labels: tuple) -> None:
    """Labels ``(text, (x, y)[, kind])`` exactly there, without the default stub."""
    specs = [{"kind": (lab[2] if len(lab) > 2 else "label"), "text": lab[0], "x": lab[1][0], "y": lab[1][1], "snap": False, "stub": False} for lab in labels]
    out = tools["add_labels"](str(sch), specs)
    assert out["status"] == "ok", out


def found(tools: dict, sch: Path) -> list[dict]:
    out = tools["find_overlaps"](str(sch), ["label_on_pin"], detail=True)
    assert out["status"] == "ok", out
    return out["findings"]


def netlist(root: Path) -> dict[str, Counter]:
    """Net name -> its (reference, pin) nodes, from the text kicad-cli exports for a copy of the project folder (no project code reads it)."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_fixture(root.parent, Path(tmp) / "p")
        text = kicad_cli.export_netlist(Path(tmp) / "p" / root.name, Path(tmp) / "o.net").read_text(encoding="utf-8")
    nets = text.split("(nets", 1)[1]
    out: dict[str, Counter] = {}
    for block in re.split(r"\(net\s", nets)[1:]:
        name = re.search(r'\(name "((?:[^"\\]|\\.)*)"\)', block).group(1)
        out[name] = Counter(re.findall(r'\(ref "([^"]*)"\)\s*\(pin "([^"]*)"\)', block))
    return out


def labels(sch: Path) -> dict[str, tuple[float, float]]:
    """Text -> raw (at x y) of every label of the sheet (the last one of a text)."""
    root = write_layer.load(sch)
    out = {}
    for node in root.children:
        if not node.is_atom and node.name in ("label", "global_label", "hierarchical_label"):
            at = node.find_children("at")[0]
            out[node.get_string(0)] = (at.get_float(0), at.get_float(1))
    return out


def wires(sch: Path) -> list[list[tuple[float, float]]]:
    """The raw end points of every wire, each wire's ends sorted."""
    root = write_layer.load(sch)
    return sorted(sorted((xy.get_float(0), xy.get_float(1)) for xy in w.find_children("pts")[0].find_children("xy")) for w in root.find_children("wire"))
