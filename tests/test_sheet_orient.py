"""rotate_items / mirror_items (GitHub issue 93), with real kicad-cli.

The downstream project rotated and mirrored symbols by editing the schematic text. These tests build one
small sheet through the tools (shared by the module, copied per test), turn its symbols in place and read
the result back from the raw file and from kicad-cli's netlist. Pin geometry is cross-checked against the
raw ``(at ...)`` of the library pins in the sheet's own file, never against a ``kicad_tools`` property.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, sheet_orient, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    """R1 (50.8, 50.8) with a wire up from its pin 1 to the label TOP and a junction plus a stub wire on the same
    point; its pin 2 touches pin 1 of R4 (50.8, 58.42) directly; R4's pin 2 has a wire down to the label BOT.
    R2 (101.6, 50.8): a no-connect marker on pin 1 and the label R2B on pin 2. R3 (152.4, 50.8): alone."""
    tools = _tools()
    base = tmp_path_factory.mktemp("orient")
    made = project_toolset._project_create(str(base / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:R", "x": 152.4, "y": 50.8, "ref": "R3", "value": "2k"},
        {"lib_id": "Device:R", "x": 50.8, "y": 58.42, "ref": "R4", "value": "4k"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        {"p1": [50.8, 46.99], "p2": [50.8, 38.1], "route": "direct"},
        {"p1": [50.8, 46.99], "p2": [45.72, 46.99], "route": "direct"},
        {"p1": [50.8, 62.23], "p2": [50.8, 71.12], "route": "direct"},
    ])["status"] == "ok"
    assert tools["add_junctions"](str(sch), [[50.8, 46.99]])["status"] == "ok"
    assert tools["add_labels"](str(sch), [
        {"kind": "label", "x": 50.8, "y": 38.1, "text": "TOP", "snap": False, "stub": False},
        {"kind": "label", "x": 50.8, "y": 71.12, "text": "BOT", "snap": False, "stub": False},
        {"kind": "label", "x": 101.6, "y": 54.61, "text": "R2B", "snap": False, "stub": False},
    ])["status"] == "ok"
    assert tools["add_no_connects"](str(sch), [{"references": ["R2"], "pins": ["1"]}])["status"] == "ok"
    return sch.parent


@pytest.fixture
def sheet(template, tmp_path) -> Path:
    copy_fixture(template, tmp_path / "p")
    return tmp_path / "p" / "demo.kicad_sch"


@pytest.fixture
def tools() -> dict:
    return _tools()


def _root(sch: Path):
    return write_layer.load(sch)


def _nodes(sch: Path, tag: str):
    return [c for c in _root(sch).children if not c.is_atom and c.name == tag]


def _symbol(sch: Path, ref: str):
    return next(s for s in _nodes(sch, "symbol") if sheet_editing._ref(s) == ref)


def _angle(sch: Path, ref: str) -> float:
    return sheet_editing._at(_symbol(sch, ref))[2]


def _mirror(sch: Path, ref: str) -> str:
    return sheet_editing._mirror(_symbol(sch, ref))


def _pins(sch: Path, ref: str) -> dict[str, tuple[float, float]]:
    root = _root(sch)
    return {p["number"]: (p["x"], p["y"]) for p in sheet_editing.pin_positions(root, _symbol(sch, ref))}


def _prop(sch: Path, ref: str, name: str) -> tuple[float, float, float]:
    return sheet_editing._at(sheet_editing._property(_symbol(sch, ref), name))


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def _rotate(sch, items, **kw):
    return sheet_orient.rotate(str(sch), items, None, **kw)


def _mirror_items(sch, items, **kw):
    return sheet_orient.mirror(str(sch), items, None, **kw)


# --------------------------------------------------------------------------- rotate


def _wire_up_r3(sheet: Path) -> None:
    tools = _tools()
    assert tools["add_wires"](str(sheet), [{"p1": [152.4, 46.99], "p2": [152.4, 38.1], "route": "direct"},
                                           {"p1": [152.4, 54.61], "p2": [152.4, 63.5], "route": "direct"}])["status"] == "ok"
    assert tools["add_labels"](str(sheet), [{"kind": "label", "x": 152.4, "y": 38.1, "text": "UP", "snap": False, "stub": False},
                                            {"kind": "label", "x": 152.4, "y": 63.5, "text": "DN", "snap": False, "stub": False}])["status"] == "ok"


def test_two_pins_at_one_point_that_move_differently_are_refused_as_ambiguous(sheet):
    before = _bytes(sheet)
    result = _rotate(sheet, [{"references": ["R1"], "by": 90}, {"references": ["R4"], "by": 270}])
    assert result["ok"] is False and result["code"] == "ambiguous_drag", result
    assert _bytes(sheet) == before


def test_descriptions_name_ambiguous_drag_only_with_move_wires_true():
    import re

    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    seen = set()
    for t in mcp._tool_manager.list_tools():  # type: ignore[attr-defined]
        text = re.sub(r"\s+", " ", t.description or "")
        for m in re.finditer(r"ambiguous_drag", text):
            seen.add(t.name)
            before = text[max(0, m.start() - 160):m.start()]
            # the condition opens the very sentence that names the code: "or false" or any other wording in between fails.
            # move_symbols alone has wire_mode, and its stub mode is never ambiguous (issue 531): the mode is mandatory there
            condition = "with move_wires true and wire_mode drag or elbow" if t.name == "move_symbols" else "with move_wires true,?"
            assert re.search(rf"(?i:{condition}) (two moved items|two pins)[^.()]*\($", before), (t.name, before)
    assert len(seen) >= 3 and "move_symbols" in seen, seen


def test_with_move_wires_two_symbols_sharing_a_pin_point_that_move_differently_stay_refused(sheet):
    before = _bytes(sheet)
    result = sheet_editing.move("symbol", str(sheet), [{"references": ["R1"], "offset": [5.08, 0]}, {"references": ["R4"], "offset": [-5.08, 0]}],
                                None, move_wires=True, snap=True, grid=1.27, allow_connectivity_change=True, dry_run=False)
    assert result["ok"] is False and result["code"] == "ambiguous_drag", result
    assert _bytes(sheet) == before


def _wire_at_shared_point(sheet: Path) -> None:
    """A wire with the label MID on the point where R1's pin 2 and R4's pin 1 touch, so both pins get a stub."""
    tools = _tools()
    assert tools["add_wires"](str(sheet), [{"p1": [50.8, 54.61], "p2": [43.18, 54.61], "route": "direct"}])["status"] == "ok"
    assert tools["add_labels"](str(sheet), [{"kind": "label", "x": 43.18, "y": 54.61, "text": "MID", "snap": False, "stub": False}])["status"] == "ok"


def _stub_pair(sheet: Path, r1: list, r4: list, *, allow: bool = False, mode: str = "stub"):
    return sheet_editing.move("symbol", str(sheet), [{"references": ["R1"], "offset": r1}, {"references": ["R4"], "offset": r4}], None,
                              move_wires=True, snap=True, grid=1.27, allow_connectivity_change=allow, dry_run=False, wire_mode=mode)


def test_stub_mode_two_symbols_moved_the_same_way_along_the_shared_wire_are_refused(sheet):
    """Their stubs would lie on each other: the reason says so and nothing is written."""
    _wire_at_shared_point(sheet)
    before = _bytes(sheet)
    result = _stub_pair(sheet, [-2.54, 0], [-5.08, 0])
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert "draw wires over each other" in result["reason"], result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- issue 531: stub mode is never ambiguous


def test_a_half_turn_of_a_two_pin_part_wired_on_both_sides_is_refused_as_a_crossing(sheet):
    """The pins swap places over their wires: each wire would be dragged across the body onto the other pin's old place."""
    _wire_up_r3(sheet)
    before = _bytes(sheet)
    result = _rotate(sheet, [{"references": ["R3"], "by": 180}])
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert {c["point"] for c in map(lambda c: {"point": tuple(c["point"])}, result["crossings"])} >= {(152.4, 46.99), (152.4, 54.61)}
    assert _bytes(sheet) == before


def test_the_crossing_check_fires_when_it_is_blind(sheet, monkeypatch):
    """Mutant: without the check the half turn is written with two wires laid over each other (kicad-cli keeps the nets,
    which is why only a geometric check can refuse it)."""
    _wire_up_r3(sheet)
    monkeypatch.setattr(sheet_orient, "_crossings", lambda *a, **k: set())
    result = _rotate(sheet, [{"references": ["R3"], "by": 180}])
    assert result["ok"] is True and result["written"] is True, result


def test_allow_connectivity_change_writes_the_change_and_reports_it(sheet):
    result = _rotate(sheet, [{"references": ["R2"], "by": 90}], move_wires=False, allow_connectivity_change=True)
    assert result["ok"] is True and result["written"] is True and result["connectivity"]["changed"] is True, result
    marker = _nodes(sheet, "no_connect")[0]
    assert sheet_editing._at(marker)[:2] == (101.6, 46.99)  # not dragged
    assert len(result["dangling_created"]["labels"]) == 1  # R2B now touches no pin


def test_to_the_present_angle_changes_nothing_and_writes_nothing(sheet):
    before = _bytes(sheet)
    result = _rotate(sheet, [{"references": ["R2"], "to": 0}])
    assert result["ok"] is True and result["written"] is False and result["unchanged"] == ["R2"], result
    assert _bytes(sheet) == before


@pytest.mark.parametrize("items", [
    [], None, "R1", [{"references": ["R1"]}], [{"references": ["R1"], "by": 90, "to": 0}], [{"references": ["R1"], "by": 45}],
    [{"references": ["R1"], "by": True}], [{"references": ["R1"], "to": 360}], [{"by": 90}], [{"references": ["R1"], "by": 90, "bogus": 1}],
    [{"references": ["R1"], "axis": "x"}], [{"references": ["R2"], "by": 90}, {"references": ["R2"], "by": 90}],
    [{"references": ["R2"], "by": 90}, {"pattern": "R*", "by": 90}],
])
def test_a_bad_item_refuses_the_whole_call_and_writes_nothing(sheet, items):
    before = _bytes(sheet)
    result = _rotate(sheet, items)
    assert result["ok"] is False and result["code"] in ("invalid_spec", "unusual_orientation"), result
    assert _bytes(sheet) == before


def test_an_unknown_reference_is_refused_as_not_found(sheet):
    before = _bytes(sheet)
    result = _rotate(sheet, [{"references": ["R99"], "by": 90}])
    assert result["ok"] is False and result["code"] == "not_found", result
    assert _bytes(sheet) == before


def test_bad_options_are_refused(sheet):
    for kw in ({"move_wires": "yes"}, {"property_texts": "rotate"}, {"grid": 0}, {"grid": float("nan")}):
        result = _rotate(sheet, [{"references": ["R2"], "by": 90}], **kw)
        assert result["ok"] is False and result["code"] == "invalid_spec", (kw, result)


def test_an_orientation_the_tool_cannot_prove_is_refused(sheet):
    """KiCad itself will not load such a symbol from a file, so the guard is tested on the in-memory node."""
    node = _symbol(sheet, "R2")
    write_layer.set_number(node.find_children("at")[0], 2, 45)
    with pytest.raises(sheet_orient.SheetAuthoringError) as err:
        sheet_orient._stored_rotation(node, "R2")
    assert err.value.code == "unusual_orientation"
    write_layer.set_number(node.find_children("at")[0], 2, 90)
    node.children.insert(node.children.index(node.find_children("at")[0]) + 1, write_layer.SExp.list("mirror", write_layer.symbol("z")))
    with pytest.raises(sheet_orient.SheetAuthoringError) as err:
        sheet_orient._stored_rotation(node, "R2")
    assert err.value.code == "unusual_orientation"


# --------------------------------------------------------------------------- the guards, each with a mutant


def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()["rotate_items"](str(sheet), [{"references": ["R2"], "by": 90}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before


def test_the_orientation_check_fires_when_the_angle_written_is_wrong(sheet, monkeypatch):
    """Mutant: the stored angle is off by a quarter turn; the pins are then not where the change puts them."""
    real = sheet_orient._set_orientation
    monkeypatch.setattr(sheet_orient, "_set_orientation", lambda node, rot, mirror: real(node, (rot + 90) % 360, mirror))
    before = _bytes(sheet)
    result = _tools()["rotate_items"](str(sheet), [{"references": ["R2"], "by": 90}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result.get("check") == "orientation", result
    assert _bytes(sheet) == before


def test_the_connectivity_check_fires_when_the_comparison_is_blind(sheet, monkeypatch):
    """Mutant: with the comparison disabled the unsafe turn (R1's contact with R4 broken) goes through."""
    assert _rotate(sheet, [{"references": ["R1"], "by": 90}])["code"] == "connectivity_changed"
    monkeypatch.setattr(sheet_editing, "compare_nets", lambda *a, **k: [])
    assert _rotate(sheet, [{"references": ["R1"], "by": 90}])["ok"] is True


def test_the_staged_check_fires_when_an_unselected_node_changes(sheet, monkeypatch):
    original = sheet_orient._set_orientation

    def greedy(node, rot, mirror):
        original(node, rot, mirror)
        stray = next(n for n in sheet_editing._kids(sheet_editing_root[0], "symbol") if sheet_editing._ref(n) == "R3")
        sheet_editing._set_at(stray, 200.0, 200.0)

    sheet_editing_root = []
    real_run = sheet_editing.run

    def capture(path, root_sch, mutate, **kw):
        def wrapped(index, root):
            sheet_editing_root[:] = [root]
            return mutate(index, root)
        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", capture)
    monkeypatch.setattr(sheet_orient, "_set_orientation", greedy)
    before = _bytes(sheet)
    result = _tools()["rotate_items"](str(sheet), [{"references": ["R2"], "by": 90}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _bytes(sheet) == before


def test_mirroring_twice_about_the_same_axis_restores_the_symbol(sheet):
    before = {n: _prop(sheet, "R2", n) for n in ("Reference", "Value")}
    assert _mirror_items(sheet, [{"references": ["R2"], "axis": "x"}])["ok"] is True
    assert _mirror_items(sheet, [{"references": ["R2"], "axis": "x"}])["ok"] is True
    assert _mirror(sheet, "R2") == "" and not _symbol(sheet, "R2").find_children("mirror") and _angle(sheet, "R2") == 0.0
    assert {n: _prop(sheet, "R2", n) for n in before} == before
    assert _pins(sheet, "R2") == {"1": (101.6, 46.99), "2": (101.6, 54.61)}


# --------------------------------------------------------------------------- mirror


def test_mirror_dry_run_and_bad_items(sheet):
    before = _bytes(sheet)
    result = _mirror_items(sheet, [{"references": ["R2"], "axis": "x"}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and "would_mirror" in result and "mirrored" not in result
    for items in ([{"references": ["R2"]}], [{"references": ["R2"], "axis": "z"}], [{"references": ["R2"], "axis": "x", "by": 90}],
                  [{"axis": "x"}], [{"references": ["R2"], "axis": "x"}, {"references": ["R2"], "axis": "y"}], []):
        bad = _mirror_items(sheet, items)
        assert bad["ok"] is False and bad["code"] == "invalid_spec", (items, bad)
    assert _mirror_items(sheet, [{"references": ["R99"], "axis": "x"}])["code"] == "not_found"
    assert _bytes(sheet) == before


def test_mirror_corrupted_write_is_refused_and_the_orientation_check_fires(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()["mirror_items"](str(sheet), [{"references": ["R2"], "axis": "x"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before
    # mutant: the mirror node is never written
    monkeypatch.setattr(sheet_orient, "_set_orientation", lambda node, rot, mirror: None)
    result = _mirror_items(sheet, [{"references": ["R2"], "axis": "x"}])
    assert result["ok"] is False and result.get("check") == "orientation", result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- the orientation algebra (no kicad-cli)


@pytest.mark.parametrize("rot", sheet_orient.ROTATIONS)
@pytest.mark.parametrize("mirror", sheet_orient.MIRRORS)
def test_every_orientation_after_a_turn_or_a_flip_has_the_transformed_axes(rot, mirror):
    """For all twelve stored forms: the axes of the result are the old axes carried through the visual change."""
    ops = [(f"rot{p}", sheet_orient._rotate_ccw(p)) for p in sheet_orient.BY] + [("flip x", sheet_orient._flip("x")), ("flip y", sheet_orient._flip("y"))]
    for name, op in ops:
        new_rot, new_mirror = sheet_orient.orientation_after(rot, mirror, op, mirror)
        want = [op(*v) for v in sheet_orient._basis(rot, mirror)]
        got = sheet_orient._basis(new_rot, new_mirror)
        assert all(abs(a - b) < 1e-9 for w, g in zip(want, got, strict=True) for a, b in zip(w, g, strict=True)), (rot, mirror, name, new_rot, new_mirror)


def test_the_stored_form_that_is_kept_is_the_one_the_symbol_has():
    flip_x = sheet_orient._flip("x")
    assert sheet_orient.orientation_after(0, "", flip_x, "x") == (0, "x")
    assert sheet_orient.orientation_after(90, "y", sheet_orient._rotate_ccw(90), "y")[1] == "y"
    assert sheet_orient.orientation_after(0, "x", flip_x, "x") == (0, "")
    assert sheet_orient.orientation_after(0, "x", sheet_orient._flip("y"), "x") == (180, "")
