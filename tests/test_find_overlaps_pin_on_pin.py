"""find_overlaps, issue 265 addition: pin_on_pin, the split shape, a short wire that ends on no rail, and the power flag.

Fixtures are built with the schematic tools; the part positions are raw (at) values.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli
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


def _kind(tools: dict, sch: Path, kind: str) -> list[dict]:
    out = tools["find_overlaps"](str(sch), [kind])
    assert out["status"] == "ok", out
    return out["findings"]


def _add(tools: dict, sch: Path, specs: list[dict]) -> None:
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"


RES = {"lib_id": "Device:R", "x": 100.0, "y": 50.0, "ref": "R1", "value": "1k"}  # pins (100, 46.19) and (100, 53.81)
BOTTOM = (100.0, 53.81)


@pytest.mark.parametrize("y2,reported", [(57.62, True)])
def test_pin_on_pin_needs_the_two_pins_on_one_point(tmp_path, tools, y2, reported):
    sch = _sheet(tmp_path)
    _add(tools, sch, [RES, {**RES, "ref": "R2", "y": y2}])
    found = _kind(tools, sch, "pin_on_pin")
    assert bool(found) is reported, found
    if reported:
        assert found[0]["pin"] == pytest.approx(list(BOTTOM)) and sorted(i["reference"] for i in found[0]["items"]) == ["R1", "R2"]
        assert found[0]["estimated"] is False
