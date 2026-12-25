"""add_symbols puts the Reference and Value texts where the library symbol has them, by the function add_labels uses (GitHub issue 721).

The expected points are written out: the library places of the stock symbols (Y up), turned counter-clockwise and then mirrored.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing as se, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

# offsets on the sheet (Y down) from the symbol's origin, per rotation; mirror "x" negates the second number, "y" the first
GND = {"lib_id": "power:GND", "Reference": ((0, 6.35), 0, []), "Value": ((0, 3.81), 0, [])}
P5V = {"lib_id": "power:+5V", "Reference": ((0, 3.81), 0, []), "Value": ((0, -3.556), 0, [])}
CAP = {"lib_id": "Device:C", "Reference": ((0.635, -2.54), 0, ["left"]), "Value": ((0.635, 2.54), 0, ["left"])}
RES = {"lib_id": "Device:R", "Reference": ((2.032, 0), 90, []), "Value": ((0, 0), 90, [])}
TURN = {0: lambda x, y: (x, y), 90: lambda x, y: (y, -x), 180: lambda x, y: (-x, -y), 270: lambda x, y: (-y, x)}
FLIP = {"": lambda x, y: (x, y), "x": lambda x, y: (x, -y), "y": lambda x, y: (-x, y)}


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def sch(tmp_path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])


def _symbols(sch: Path) -> list:
    return se._kids(write_layer.load(sch), "symbol")


def _texts(node) -> dict:
    x, y, _ = se._at(node)
    out = {}
    for name in ("Reference", "Value"):
        prop = se._property(node, name)
        px, py, angle = se._at(prop)
        out[name] = ((round(px - x, 3), round(py - y, 3)), angle, se._raw_justify(prop))
    return out


def test_the_texts_follow_the_library_in_every_rotation_and_mirror(sch, tools):
    cases = [(kind, rotation, mirror) for kind in (GND, P5V, CAP, RES) for rotation in TURN for mirror in FLIP]
    specs = [{"lib_id": kind["lib_id"], "ref": f"{'#PWR' if kind['lib_id'].startswith('power') else kind['lib_id'][-1]}{n + 1}",
              "x": 25.4 + 15.24 * (n % 12), "y": 25.4 + 15.24 * (n // 12), "rotation": rotation, "mirror": mirror}
             for n, (kind, rotation, mirror) in enumerate(cases)]
    out = tools["add_symbols"](str(sch), specs)
    assert out["status"] == "ok", out
    for node, (kind, rotation, mirror) in zip(_symbols(sch), cases, strict=True):
        for name, ((x, y), angle, justify) in _texts(node).items():
            (lx, ly), library_angle, library_justify = kind[name]
            assert (x, y) == FLIP[mirror](*TURN[rotation](lx, ly)), (kind["lib_id"], rotation, mirror, name)
            assert (angle, justify) == (library_angle, library_justify), (kind["lib_id"], rotation, mirror, name)


def test_add_labels_writes_the_same_texts_as_add_symbols(sch, tools):
    assert tools["add_symbols"](str(sch), [{"lib_id": "power:GND", "ref": "#PWR01", "x": 50.8, "y": 50.8, "rotation": 90}])["status"] == "ok"
    assert tools["add_labels"](str(sch), [{"kind": "power", "text": "power:GND", "x": 101.6, "y": 50.8, "rotation": 90}])["status"] == "ok"
    first, second = _symbols(sch)
    assert _texts(first) == _texts(second)


def _move(prop) -> None:
    write_layer.set_number(prop.find_children("at")[0], 1, 1.27)


def _turn(prop) -> None:
    write_layer.set_number(prop.find_children("at")[0], 2, 90)


def _justify(prop) -> None:
    se._set_justify(prop, ["left"])  # GND's library texts have none


@pytest.mark.parametrize(("tool", "name", "lose"), [("add_symbols", "Value", _move), ("add_symbols", "Value", _turn), ("add_symbols", "Value", _justify),
                                                    ("add_symbols", "Reference", _move), ("add_labels", "Value", _move), ("add_labels", "Reference", _turn)])
def test_a_write_that_lost_a_text_attribute_is_refused(sch, tools, monkeypatch, tool, name, lose):
    real = se.place_library_texts

    def corrupt(root, node):
        real(root, node)
        lose(se._property(node, name))

    monkeypatch.setattr(se, "place_library_texts", corrupt)
    before = sch.read_bytes()
    spec = {"lib_id": "power:GND", "ref": "#PWR01"} if tool == "add_symbols" else {"kind": "power", "text": "power:GND"}
    out = tools[tool](str(sch), [{**spec, "x": 50.8, "y": 50.8}])
    assert out["ok"] is False and out["code"] == "write_not_verified" and f"the {name} text is at" in out["reason"], out
    assert sch.read_bytes() == before


def test_a_library_symbol_without_the_field_keeps_the_old_place():
    root = write_layer.parse_string(
        '(kicad_sch (lib_symbols (symbol "a:B" (property "Reference" "U" (at 0 5.08 0)))) '
        '(symbol (lib_id "a:B") (at 10 10 0) (property "Reference" "U1" (at 10 4.92 0) (effects (font (size 1.27 1.27)))) '
        '(property "Value" "B" (at 10 7.46 0) (effects (font (size 1.27 1.27))))))')
    node = se._kids(root, "symbol")[0]
    se.place_library_texts(root, node)
    assert se._at(se._property(node, "Value")) == (10, 7.46, 0) and se._at(se._property(node, "Reference")) == (10, 4.92, 0)
    assert se.library_text_faults(root, node) == []
