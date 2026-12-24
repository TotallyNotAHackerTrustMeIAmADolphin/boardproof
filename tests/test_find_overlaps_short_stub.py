"""find_overlaps, issue 265: short_stub_to_power (a pin whose wire to a power symbol is under 1.27 mm).

Fixtures are built with the schematic tools. The pin positions of the turned and mirrored transistor are plain arithmetic on the raw
library points of Device:Q_NPN ((-5.08 0), (2.54 5.08), (2.54 -5.08), y up in the library), not sheet_editing.pin_positions.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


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


def _sheet(tmp_path: Path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def _found(tools: dict, sch: Path) -> list[dict]:
    out = tools["find_overlaps"](str(sch), ["short_stub_to_power"])
    assert out["status"] == "ok", out
    return out["findings"]


def _gnd(tools: dict, sch: Path, at: tuple[float, float], ref: str = "#PWR01") -> None:
    assert tools["add_symbols"](str(sch), [{"lib_id": "power:GND", "x": at[0], "y": at[1], "ref": ref, "value": "GND"}])["status"] == "ok"


def _wire(tools: dict, sch: Path, *points: tuple[float, float]) -> None:
    specs = [{"p1": list(a), "p2": list(b), "route": "direct", "snap": False} for a, b in zip(points, points[1:], strict=False)]
    assert tools["add_wires"](str(sch), specs)["status"] == "ok"


RES = {"lib_id": "Device:R", "x": 100.0, "y": 50.0, "ref": "R1", "value": "1k"}
TOP = (100.0, 46.19)  # the raw (at 100 50) less the library pin offset 3.81


def _res(tools: dict, sch: Path) -> None:
    assert tools["add_symbols"](str(sch), [RES])["status"] == "ok"


@pytest.mark.parametrize("length,reported", [(1.26, True)])
def test_threshold_is_one_grid_pitch(tmp_path, tools, length, reported):
    sch = _sheet(tmp_path)
    _res(tools, sch)
    end = (TOP[0], round(TOP[1] - length, 2))
    _gnd(tools, sch, end)
    if length:
        _wire(tools, sch, TOP, end)
    found = _found(tools, sch)
    assert bool(found) is reported, found
    if reported:
        assert found[0]["length"] == pytest.approx(length) and found[0]["pin"] == pytest.approx(list(TOP)) and found[0]["estimated"] is False
        assert [i["kind"] for i in found[0]["items"]] == ["symbol", "symbol"] and found[0]["items"][1]["reference"] == "#PWR01"
    assert sheet_overlaps.MIN_STUB_MM == 1.27
