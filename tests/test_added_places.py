"""A drawing tool names each point without a junction dot that its call added (GitHub issue 881).

Geometry only: the candidates of ``version_reading`` before and after. A warning beside the answer, never a
refusal and never a changed status.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, version_reading, write_layer
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_version_reading import ENDS, LEFT, MID, RIGHT, THREE, Y, _r, _sheet, _wire

KEY = version_reading.ADDED_KEY
ROW = 25.4  # how far below the rail a part waits to be brought onto it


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


def _direct(a: list, b: list) -> list[dict]:
    return [{"p1": a, "p2": b, "route": "direct"}]


def _added(out: dict, what: str, position: list = MID) -> None:
    assert out["status"] == "ok", out
    note = out[KEY]
    assert (note["severity"], note["count"]) == ("warning", 1)
    (place,) = note["places"]
    assert (Path(place["sheet"]).name, place["position"], place["what"]) == ("demo.kicad_sch", position, what)
    assert Path(place["sheet"]).is_absolute()  # two sheet files of one name in two folders stay apart
    assert "add_junctions" in note["advice"] and "check_connectivity" in note["advice"]


PIN = "a pin or sheet pin lies on the middle of a wire"


def _rail_and_waiting_part(tools: dict, tmp_path: Path) -> Path:
    """A rail between R1 and R2, and R3 one ROW below the place where its pin would lie on it."""
    return _sheet(tools, tmp_path, [*ENDS, _r("R3", 76.2, 50.8 + ROW)], [_wire(LEFT, RIGHT)])


def test_add_wires_names_the_pin_it_draws_over_and_dry_run_does_too(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [])
    before = sch.read_bytes()
    _added(tools["add_wires"](str(sch), _direct(LEFT, RIGHT), dry_run=True), PIN)
    assert sch.read_bytes() == before
    out = tools["add_wires"](str(sch), _direct(LEFT, RIGHT))
    _added(out, PIN)
    assert out["written"] is True and sch.read_bytes() != before


def test_add_symbols_names_the_pin_it_puts_on_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, ENDS, [_wire(LEFT, RIGHT)])
    _added(tools["add_symbols"](str(sch), [_r("R3", 76.2)]), PIN)


def test_add_labels_names_a_power_symbol_put_on_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, ENDS, [_wire(LEFT, RIGHT)])
    _added(tools["add_labels"](str(sch), [{"kind": "power", "text": "power:VCC", "x": MID[0], "y": MID[1]}]), PIN)


def test_move_symbols_refuses_such_a_place_itself_and_a_clear_move_says_nothing(tools, tmp_path):
    """Its own crossing guard (drag_crosses_connection) refuses a move that would lay a pin on a wire's middle, so it
    adds none; rotate_items and the block tools share its writer and are tested below."""
    sch = _rail_and_waiting_part(tools, tmp_path)
    before = sch.read_bytes()
    out = tools["move_symbols"](str(sch), [{"references": ["R3"], "offset": [0, -ROW]}], move_wires=False,
                                allow_connectivity_change=True)
    assert out["code"] == "drag_crosses_connection" and sch.read_bytes() == before
    out = tools["move_symbols"](str(sch), [{"references": ["R3"], "offset": [25.4, 0]}])
    assert out["status"] == "ok" and KEY not in out


def test_rotate_items_names_the_pin_it_turns_onto_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, [*ENDS, {**_r("R3", 76.2), "rotation": 90}], [_wire(LEFT, RIGHT)])
    _added(tools["rotate_items"](str(sch), [{"references": ["R3"], "by": 90}], move_wires=False), PIN)


def _block(tools: dict, tmp_path: Path) -> tuple[Path, dict]:
    """R3 with a short wire over its pin, a place the sheet holds already. The tools that move or copy a block
    refuse to lay it onto other wires, so what they can add is the place the block carries along."""
    y = Y + ROW
    sch = _sheet(tools, tmp_path, [_r("R3", 76.2, 50.8 + ROW)], [_wire([71.12, y], [81.28, y])])
    return sch, {"x1": 68.58, "y1": y - 6.35, "x2": 83.82, "y2": y + 12.7}


def test_move_region_names_it_in_the_proposal_and_in_the_confirm(tools, tmp_path):
    sch, region = _block(tools, tmp_path)
    proposal = tools["propose_move_region"](str(sch), {"dx": 25.4, "dy": 0}, region=region)
    _added(proposal, PIN, [101.6, Y + ROW])
    _added(tools["confirm_move_region"](str(sch), proposal["revision_token"]), PIN, [101.6, Y + ROW])


def test_replicate_group_names_the_place_of_the_copy(tools, tmp_path):
    sch, region = _block(tools, tmp_path)
    _added(tools["replicate_group"](str(sch), region, 1, {"dx": 25.4, "dy": 0}), PIN, [101.6, Y + ROW])


def test_add_sheet_pins_names_a_sheet_pin_put_on_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, ENDS, [])
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    first = [{"name": "A", "direction": "passive", "offset": 2.54}]
    assert tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "x": 127, "y": 63.5, "height": 20.32,
                                                 "pins": first}])["status"] == "ok"
    assert tools["add_wires"](str(sch), _direct([127, 66.04], [127, 83.82]))["status"] == "ok"
    out = tools["add_sheet_pins"](str(sch), [{"sheet": "child", "pins": [{"name": "B", "direction": "passive", "side": "left",
                                                                         "offset": 10.16}]}], allow_connectivity_change=True)
    _added(out, PIN, [127.0, 73.66])


def test_add_sheet_symbols_names_a_sheet_pin_put_on_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, ENDS, [_wire([127, 50.8], [127, 101.6])])
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    out = tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "x": 127, "y": 63.5, "height": 20.32,
                                                "pins": [{"name": "A", "direction": "passive", "offset": 2.54}]}])
    _added(out, PIN, [127.0, 66.04])


def test_add_sheet_pins_compares_the_child_sheets_it_writes_too(tools, tmp_path, monkeypatch):
    sch = _sheet(tools, tmp_path, ENDS, [])
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "x": 127, "y": 63.5, "height": 20.32,
                                                 "pins": [{"name": "A", "direction": "passive"}]}])["status"] == "ok"
    seen = []
    monkeypatch.setattr(version_reading, "added_places", lambda sheets: seen.extend(Path(p).name for p, _r in sheets) or {})
    assert tools["add_sheet_pins"](str(sch), [{"sheet": "child", "pins": [{"name": "B", "direction": "passive"}]}],
                                   allow_connectivity_change=True)["status"] == "ok"
    assert seen == ["demo.kicad_sch", "child.kicad_sch"]


def test_a_wire_of_no_length_puts_nothing_on_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, ENDS, [_wire([152.4, Y], [152.4, Y])])
    out = tools["add_symbols"](str(sch), [_r("R3", 76.2)])
    assert out["status"] == "ok" and KEY not in out
    assert version_reading.candidates(write_layer.load(sch)) == []


@pytest.mark.parametrize("ends, beside, too_far", [
    (((0, 100), (1000, 100)), (500, 101), (500, 102)),
    (((100, 0), (100, 1000)), (99, 500), (98, 500)),
])
def test_the_wire_index_reaches_one_internal_unit_beside_a_straight_wire(ends, beside, too_far):
    index = version_reading._Index([("wire", ends, "")])
    assert index.under(beside, "wire") and not index.under(too_far, "wire")


def test_delete_junctions_names_the_place_it_uncovers(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    assert tools["add_junctions"](str(sch), [MID])["status"] == "ok"
    out = tools["delete_junctions"](str(sch), [{"region": [MID[0] - 1, MID[1] - 1, MID[0] + 1, MID[1] + 1]}],
                                    allow_connectivity_change=True)
    _added(out, PIN)


def test_a_wire_first_and_its_dot_afterwards(tools, tmp_path):
    """The normal order on the way to a tap: warned with the wire, gone with the dot, and not repeated later."""
    sch = _sheet(tools, tmp_path, ENDS, [_wire(LEFT, RIGHT)])
    _added(tools["add_wires"](str(sch), _direct(MID, [MID[0], 30.48])), "a wire ends on the middle of another wire")
    dot = tools["add_junctions"](str(sch), [MID])
    assert dot["status"] == "ok" and KEY not in dot
    assert version_reading.candidates(write_layer.load(sch)) == []


def test_a_place_that_was_there_is_not_repeated(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    out = tools["add_wires"](str(sch), _direct(LEFT, [LEFT[0], 25.4]))
    assert out["status"] == "ok" and KEY not in out
    assert KEY not in tools["add_symbols"](str(sch), [_r("R7", 127.0)])


def test_more_than_ten_places_are_counted(tools, tmp_path):
    sch = _sheet(tools, tmp_path, [_r(f"R{i + 1}", round(30.48 + 5.08 * i, 2)) for i in range(12)], [])
    note = tools["add_wires"](str(sch), _direct([25.4, Y], [96.52, Y]))[KEY]
    assert (note["count"], len(note["places"])) == (12, 10)


def test_a_comparison_that_cannot_be_made_is_said_and_the_write_goes_on(tools, tmp_path, monkeypatch):
    sch = _sheet(tools, tmp_path, THREE, [])

    def broken(_root):
        raise version_reading.NotReadable("a symbol without pins")

    monkeypatch.setattr(version_reading, "candidates", broken)
    out = tools["add_wires"](str(sch), _direct(LEFT, RIGHT))
    assert (out["status"], out["written"]) == ("ok", True)
    assert "not checked" in out[KEY]["not_checked"] and "a symbol without pins" in out[KEY]["not_checked"]
