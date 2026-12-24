"""add_symbols and move_symbols: mirror support, unknown spec keys refused (GitHub issue 111).

Found in the walk of issue 108: add_symbols silently ignored a ``mirror`` key (kicad_tools' ``add_symbol``
has no mirror parameter) and accepted any unknown key. KiCad 10.0.7 stores ``(mirror x|y)`` right after
``(at ..)`` (read from the sheets it saved); the placed pin is the library pin rotated, then mirrored
(measured against kicad-cli's netlist in tests/test_sheet_editing.py and here; the KiCad source was not read).
``(mirror y)`` negates the sheet x offset, ``(mirror x)`` the sheet y offset. The mirror belongs to one placed
unit, so it is keyed by (reference, unit).

Fixtures are built through the tools and the write layer on ``tmp_path`` (never a raw text edit).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._refusal_table import RefusalTable

CONN = "Connector_Generic:Conn_01x08"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def sch(tmp_path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def _spec(ref="J1", x=100.33, y=60.96, **extra) -> dict:
    return {"lib_id": CONN, "x": x, "y": y, "ref": ref, **extra}


def test_add_symbols_mirror_self_check_fires_when_the_mirror_is_not_written_and_leaves_the_sheet_unchanged(tools, sch, monkeypatch):
    """Mutation check of the mirror self-check: when the mirror does not reach the text, the write is refused."""
    from boardproof.toolsets import schematic as module

    before = sch.read_bytes()
    monkeypatch.setattr(module, "_apply_mirrors", lambda root, mirrors, old: None)
    res = tools["add_symbols"](str(sch), [_spec("J1", mirror="y")])
    assert res.get("ok") is False and res.get("error") == "write_not_verified", res
    assert res["mismatches"]["items"][0]["subject"] == "J1 unit 1"
    assert sch.read_bytes() == before


_BAD_VALUES = [
    ("x", float("nan")), ("y", float("inf")), ("x", float("-inf")),
    ("rotation", 45), ("rotation", "90"), ("rotation", True), ("rotation", float("nan")),
    ("unit", 0), ("unit", -1), ("unit", 1.5), ("unit", "1"), ("unit", 1.0), ("unit", True),
]


def test_non_finite_coordinates_and_bad_rotation_or_unit_are_refused_as_invalid_spec(tools, sch):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sch.parent) as table:
        for key, bad in _BAD_VALUES:
            with table.case((key, bad)):
                res = tools["add_symbols"](str(sch), [_spec(**{key: bad})] if key not in ("x", "y") else [{**_spec(), key: bad}])
                assert res.get("ok") is False and res["code"] == "invalid_spec", (key, bad, res)
                assert key in res["reason"], (key, bad, res)
