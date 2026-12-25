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


def _wires(tools: dict, sch: Path, rails: list[tuple[list[float], list[float]]]) -> None:
    assert tools["add_wires"](str(sch), [{"p1": a, "p2": b, "route": "direct", "snap": False} for a, b in rails])["status"] == "ok"


def _add(tools: dict, sch: Path, specs: list[dict]) -> None:
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"


RES = {"lib_id": "Device:R", "x": 100.0, "y": 50.0, "ref": "R1", "value": "1k"}  # pins (100, 46.19) and (100, 53.81)
BOTTOM = (100.0, 53.81)
TOP = (100.0, 46.19)


@pytest.mark.parametrize("y2,reported", [(57.62, True)])
def test_pin_on_pin_needs_the_two_pins_on_one_point(tmp_path, tools, y2, reported):
    sch = _sheet(tmp_path)
    _add(tools, sch, [RES, {**RES, "ref": "R2", "y": y2}])
    found = _kind(tools, sch, "pin_on_pin")
    assert bool(found) is reported, found
    if reported:
        assert found[0]["pin"] == pytest.approx(list(BOTTOM)) and sorted(i["reference"] for i in found[0]["items"]) == ["R1", "R2"]
        assert found[0]["estimated"] is False


def test_a_power_flag_is_not_a_power_symbol_for_the_stub(tmp_path, tools):
    """A flag on the pin (length 0) and the ground 10 mm away: no finding (a real project showed false positives for flags)."""
    sch = _sheet(tmp_path)
    _add(tools, sch, [RES, {"lib_id": "power:PWR_FLAG", "x": TOP[0], "y": TOP[1], "ref": "#FLG01", "value": "PWR_FLAG"},
                      {"lib_id": "power:GND", "x": TOP[0], "y": TOP[1] - 10.0, "ref": "#PWR01", "value": "GND"}])
    _wires(tools, sch, [(list(TOP), [TOP[0], TOP[1] - 10.0])])
    assert _kind(tools, sch, "short_stub_to_power") == []


def test_three_parts_on_one_point_are_one_finding(tmp_path, tools):
    """Issue 270: one finding per point, listing every part there (it was one per pair: three findings for three parts)."""
    sch = _sheet(tmp_path)
    _add(tools, sch, [RES, {**RES, "ref": "R2", "y": 57.62}, {**RES, "ref": "R3", "y": 57.62}])
    found = _kind(tools, sch, "pin_on_pin")  # R2 and R3 also share their lower pin: a second point with two parts
    assert sorted(f["parts"] for f in found) == [2, 3], found
    top = next(f for f in found if f["parts"] == 3)
    assert sorted(i["reference"] for i in top["items"]) == ["R1", "R2", "R3"]


def test_two_pins_of_one_part_on_one_point_count_the_part_once(tmp_path, tools, monkeypatch):
    """Issue 270 review: R1 reads with its bottom pin twice (no library part has two coincident pins); alone it is no
    finding, with R2 on the point it is one finding with parts 2, not 3."""
    from boardproof import sheet_overlaps

    real = sheet_overlaps._read

    def doubled(root):
        out = real(root)
        for b in out[0]:
            if sheet_overlaps.se._ref(b.node) == "R1":
                b.pins = [*b.pins, *b.pins]
        return out

    monkeypatch.setattr(sheet_overlaps, "_read", doubled)
    alone = _sheet(tmp_path / "a")
    _add(tools, alone, [RES])
    assert _kind(tools, alone, "pin_on_pin") == []
    sch = _sheet(tmp_path / "b")
    _add(tools, sch, [RES, {**RES, "ref": "R2", "y": 57.62}])
    found = _kind(tools, sch, "pin_on_pin")
    assert [f["parts"] for f in found] == [1 + 1], found


def test_a_power_body_is_excluded_from_pin_on_pin(tmp_path, tools, monkeypatch):
    """Issue 270: a power symbol with a visible pin on a part's pin is no pin_on_pin (the symbol library hides power pins,
    so R2 stands in as a power symbol)."""
    from boardproof import sheet_overlaps

    sch = _sheet(tmp_path)
    _add(tools, sch, [RES, {**RES, "ref": "R2", "y": 57.62}])
    assert len(_kind(tools, sch, "pin_on_pin")) == 1
    real = sheet_overlaps._is_power
    monkeypatch.setattr(sheet_overlaps, "_is_power", lambda root, node: sheet_overlaps.se._ref(node) == "R2" or real(root, node))
    assert _kind(tools, sch, "pin_on_pin") == []
