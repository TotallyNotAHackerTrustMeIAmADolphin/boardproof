"""A kicad-cli failure in a sheet tool's staged check is a refusal, never an exception (issue 183, former issue 142).

kicad-cli refusing to load the project (an unloadable sheet) raised KicadCliError out of every tool whose staged
check exports a netlist or runs ERC, except those going through sheet_editing.run. Each tool here gets the export
and the ERC patched to fail as kicad-cli does on an unloadable sheet, and must answer ``kicad_cli_failed`` with the
sheet named, kicad-cli's message, ``written`` false and every file of the project byte for byte unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof.toolsets import project as project_toolset

from tests._table import pick
from tests._fixture_copy import copy_fixture
from tests.test_sheet_editing import _tools, _wire

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623

MESSAGE = "Failed to load schematic (simulated)"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    return _tools()


@pytest.fixture(scope="module")
def built(tmp_path_factory, tools) -> Path:
    """A root with R1, a wire stub on pin 1 labelled NETA, and a child sheet ``child.kicad_sch`` with pin SIG."""
    made = project_toolset._project_create(str(tmp_path_factory.mktemp("cli") / "proj"), "demo")
    root = Path(made["schematic_path"])
    assert tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"}])["status"] == "ok"
    assert tools["add_wires"](str(root), [_wire((50.8, 46.99), (50.8, 40.64))])["status"] == "ok"
    assert tools["add_labels"](str(root), [{"kind": "label", "x": 50.8, "y": 40.64, "text": "NETA", "snap": False}])["status"] == "ok"
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    placed = tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 38.1,
                                                     "width": 25.4, "height": 25.4,
                                                     "pins": [{"name": "SIG", "direction": "input", "side": "left"}]}])
    assert placed["status"] == "ok", placed
    # drift for sync_sheet_pins: a hierarchical label in the child with no sheet pin; a fresh sheet for add_sheet_symbols
    assert tools["add_labels"](str(root.parent / "child.kicad_sch"),
                               [{"kind": "hier", "x": 38.1, "y": 46.99, "text": "DRIFT", "shape": "input"}])["status"] == "ok"
    assert tools["create_sheets"](str(root), [{"file": "child2.kicad_sch"}])["status"] == "ok"
    return root


@pytest.fixture
def root(built, tmp_path) -> Path:
    target = tmp_path / "proj"
    copy_fixture(built.parent, target)
    return target / built.name


CASES = [
    ("rename_net", lambda r: ([{"old": "NETA", "new": "NETB"}],), {}),
    ("rename_ref", lambda r: ([{"old": "R1", "new": "R7"}],), {}),
    ("set_title_block", lambda r: ([{"title": "Other"}],), {}),
    ("set_paper", lambda r: ([{"sheet": str(r), "size": "A3"}],), {}),
    ("replace_symbols", lambda r: ([{"reference": "R1", "lib_id": "Device:R_Small"}],), {}),
    ("add_sheet_pins", lambda r: ([{"sheet": "Child", "pins": [{"name": "OUT", "direction": "output"}]}],), {}),
    ("move_sheet_pins", lambda r: ([{"sheet": "Child", "pins": [{"name": "SIG", "side": "top"}]}],), {}),
    ("remove_sheet_pins", lambda r: ([{"sheet": "Child", "pins": ["SIG"]}],), {}),
    ("sync_sheet_pins", lambda r: (), {}),
    ("add_sheet_symbols", lambda r: ([{"file": "child2.kicad_sch", "name": "Child2", "x": 203.2, "y": 38.1, "pins": [{"name": "X", "direction": "input", "side": "left"}],
                                        "width": 25.4, "height": 25.4}],), {}),
    ("add_symbols", lambda r: ([{"lib_id": "Device:R", "x": 101.6, "y": 101.6, "ref": "R2", "value": "1k"}],), {}),
    ("add_wires", lambda r: ([_wire((101.6, 50.8), (111.76, 50.8))],), {}),
    ("add_junctions", lambda r: ([[50.8, 43.18]],), {}),
    ("add_labels", lambda r: ([{"kind": "label", "x": 50.8, "y": 43.18, "text": "OTHER", "snap": False}],), {}),
]


@pytest.mark.parametrize(("tool", "args", "kwargs"), pick(CASES, 2, 4, 6, 9, 11, 13), ids=pick([c[0] for c in CASES], 2, 4, 6, 9, 11, 13))
def test_an_unloadable_sheet_is_a_kicad_cli_failed_refusal_naming_the_sheet(tools, root, monkeypatch, tool, args, kwargs):
    before = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}

    def unloadable(*_a, **_k):
        raise kicad_cli.KicadCliError(MESSAGE)

    monkeypatch.setattr(kicad_cli, "export_netlist", unloadable)
    monkeypatch.setattr(kicad_cli, "run_erc", unloadable)
    result = tools[tool](str(root), *args(root), **kwargs)
    assert result["ok"] is False and result["code"] == "kicad_cli_failed", result
    assert result["sheet"] == root.name and root.name in result["reason"] and MESSAGE in result["reason"], result
    assert result["written"] is False
    assert {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()} == before
