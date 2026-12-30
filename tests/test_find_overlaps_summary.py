"""find_overlaps, issue 809: the three reported cases, turned and mirrored; overlaps first and wiring counted apart; what is not
compared is named and what cannot be judged is incomplete. Sheets are built with the schematic tools (items no tool writes through the
write layer); the picture is the svg of kicad-cli."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_find_overlaps_own_graphics import _cross, _ink

_TURNS = [(by, axis) for by in (0, 90, 180, 270) for axis in (None, "x", "y")]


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


def _turned(tmp_path: Path, lib_id: str, ref: str, value: str) -> tuple[dict, Path, list[str]]:
    """Twelve copies of one part, 30 mm apart, in every turn and mirror."""
    tools = _tools()
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    refs = [f"{ref}{i + 1}" for i in range(len(_TURNS))]
    specs = [{"lib_id": lib_id, "x": 30.48 + 30.48 * (i % 6), "y": 50.8 + 50.8 * (i // 6), "ref": r, "value": value} for i, r in enumerate(refs)]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    for r, (by, axis) in zip(refs, _TURNS, strict=True):
        if by:
            assert tools["rotate_items"](str(sch), [{"references": [r], "by": by}])["ok"]
        if axis:
            assert tools["mirror_items"](str(sch), [{"references": [r], "axis": axis}])["ok"]
    return tools, sch, refs


def _set(tools: dict, sch: Path, ref: str, prop: str, offset: list[float]) -> None:
    out = tools["set_property_positions"](str(sch), [{"references": [ref], "properties": {prop: {"offset": offset, "angle": 0, "justify": ""}}}])
    assert out["ok"], out


def _find(tools: dict, sch: Path, kinds: list[str] | None = None, **more) -> dict:
    return tools["find_overlaps"](str(sch), kinds, **more)


@pytest.mark.parametrize("value", ["GND", "+3V3"])
def test_the_name_of_a_power_symbol_over_its_own_arrow_is_found_on_every_turn_and_mirror(tmp_path, value):
    tools, sch, refs = _turned(tmp_path, f"power:{value}", "#PWR0", value)
    spots = []
    for r, (by, _axis) in zip(refs, _TURNS, strict=True):
        # the name pushed just far enough that the stem or arrow runs about half way into it
        offset = [1.27, 0.0] if by in (0, 180) else [0.0, -1.27 if value == "GND" else 0.0]
        _set(tools, sch, r, "Value", offset)
    found = {f["items"][1]["reference"]: f for f in _find(tools, sch, ["text_over_own_graphics"])["findings"]}
    nodes = {sheet_overlaps.se._ref(n): sheet_overlaps.se._at(n)[:2] for n in sheet_overlaps.se._kids(write_layer.load(sch), "symbol")}
    for r in refs:
        if _touched(sch, tmp_path / "svg", value, nodes[r]):
            spots.append(r)
    assert spots == refs and sorted(found) == sorted(refs), (spots, sorted(found))


def test_a_value_across_the_body_of_a_mirrored_or_turned_fet_is_found(tmp_path):
    tools, sch, refs = _turned(tmp_path, "Transistor_FET:AO3400A", "Q", "AO3400A")
    for r in refs:
        _set(tools, sch, r, "Value", [0.0, 0.0])
    found = _find(tools, sch, ["text_over_own_graphics"])["findings"]
    assert sorted(f["items"][1]["reference"] for f in found if f["items"][0]["property"] == "Value") == sorted(refs)


def test_a_reference_over_a_power_symbol_is_found_on_every_turn_and_mirror(tmp_path):
    tools, sch, refs = _turned(tmp_path, "power:+3V3", "#PWR0", "+3V3")
    nodes = {sheet_overlaps.se._ref(n): sheet_overlaps.se._at(n)[:2] for n in sheet_overlaps.se._kids(write_layer.load(sch), "symbol")}
    specs = [{"lib_id": "Device:R", "x": 30.48 + 25.4 * i, "y": 152.4, "ref": f"R{i + 1}", "value": "1k"} for i in range(len(refs))]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    for i, r in enumerate(refs):
        x, y = nodes[r]
        # the arrow lies 1.27 to 2.54 mm from the anchor, above it, below it or beside it by the turn
        by, axis = _TURNS[i]
        dx, dy = {0: (0.0, -1.9), 90: (-1.9, 0.0), 180: (0.0, 1.9), 270: (1.9, 0.0)}[by]
        dx, dy = (dx, -dy) if axis == "x" else (-dx, dy) if axis == "y" else (dx, dy)
        out = tools["set_property_positions"](str(sch), [{"references": [f"R{i + 1}"], "properties": {"Reference": {"at": [x + dx, y + dy], "angle": 0, "justify": ""}}}])
        assert out["ok"], out
    found = _find(tools, sch, ["text_symbol"])["findings"]
    pairs = {(f["items"][0]["text"], f["items"][1]["reference"]) for f in found}
    assert {(f"R{i + 1}", r) for i, r in enumerate(refs)} <= pairs


def _from(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1.0)))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def _touched(sch: Path, out: Path, text: str, near) -> bool:
    """A glyph stroke of the ``text`` drawn nearest to ``near`` crosses a drawn line, or comes so close that the two strokes
    (0.15 mm wide and more) touch in the picture."""
    glyphs, other, _circles = _ink(sch, out)
    segments = min((g for name, g in glyphs if name == text and g), key=lambda g: math.dist(g[0][0], near))
    return any(_cross(a, b, c, d) or min(_from(a, c, d), _from(b, c, d), _from(c, a, b), _from(d, a, b)) < 0.15
               for a, b in segments for c, d in other)


def _wired(tmp_path: Path) -> tuple[dict, Path]:
    """One resistor on a rail (pin_on_wire) and, elsewhere, two free texts on each other."""
    tools = _tools()
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 101.6, "y": 101.6, "ref": "R1", "value": "1k"}])["status"] == "ok"
    out = tools["add_wires"](str(sch), [{"p1": [91.44, 97.79], "p2": [111.76, 97.79]}])
    assert out["status"] == "ok", out
    assert tools["add_text"](str(sch), [{"x": 150.0, "y": 100.0, "text": "AB"}, {"x": 150.0, "y": 100.0, "text": "CD"}], snap=False)["status"] == "ok"
    return tools, sch


def test_overlaps_come_first_and_wiring_is_counted_apart(tmp_path):
    tools, sch = _wired(tmp_path)
    out = _find(tools, sch)
    assert out["status"] == "ok", out
    assert set(out["counts"]) | set(out["wiring_counts"]) == set(sheet_overlaps.KINDS)
    assert set(out["wiring_counts"]) == {"pin_on_wire", "short_stub_to_power", "pin_on_pin", "label_on_pin"}
    assert out["counts"]["text_text"] == 1 and out["wiring_counts"]["pin_on_wire"] == 1
    assert out["found_overlaps"] == sum(out["counts"].values()) and out["found_wiring"] == 1
    assert out["found"] == out["found_overlaps"] + out["found_wiring"] == len(out["findings"])
    wiring = [f["kind"] in out["wiring_counts"] for f in out["findings"]]
    assert wiring == sorted(wiring)
    cut = _find(tools, sch, max_findings=1)
    assert cut["findings"][0]["kind"] not in cut["wiring_counts"] and cut["found_wiring"] == 1 and cut["listed_by_kind"]["pin_on_wire"] == 0
    only = _find(tools, sch, ["pin_on_wire"])
    assert only["kinds_not_run"] == [k for k in sheet_overlaps.KINDS if k != "pin_on_wire"]


def _add(sch: Path, node: str) -> None:
    root = write_layer.load(sch)
    root.append(parse_string(node))
    write_layer.save(root, sch)


_LOOK = '(stroke (width 0) (type default)) (fill (type none))'
_FONT = '(effects (font (size 1.27 1.27)))'


def test_left_out_items_are_counted_and_leave_the_answer_ok(tmp_path):
    tools, sch = _wired(tmp_path)
    _add(sch, f'(text_box "TB" (exclude_from_sim no) (at 180 100 0) (size 20 10) (margins 1 1 1 1) {_LOOK} {_FONT} (uuid "00000000-0000-0000-0000-000000000901"))')
    out = _find(tools, sch)
    assert out["status"] == "ok" and out["skipped"] == [] and {"sheet": "demo.kicad_sch", "item": "text_box", "count": 1} in out["not_compared"]


def test_compared_has_one_line_per_kind_asked_for_and_an_empty_result_is_no_proof(tmp_path):
    tools, sch = _wired(tmp_path)
    out = _find(tools, sch)
    assert list(out["compared"]) == list(sheet_overlaps.KINDS) == list(sheet_overlaps.COMPARED) and all(out["compared"].values())
    assert "an empty result is no proof" in out["note"] and "render_schematic_diagnostic" in out["note"] and "never_compared" not in out
    assert list(_find(tools, sch, ["text_wire"])["compared"]) == ["text_wire"]


def test_the_compared_lines_say_visible_pins_and_names_inside_the_body_only():
    pins = ("wire_through_pin", "label_over_own_symbol", "pin_on_wire", "short_stub_to_power", "pin_on_pin", "label_on_pin")
    assert all("visible pin" in sheet_overlaps.COMPARED[k] for k in pins)
    assert "visible pin number" in sheet_overlaps.COMPARED["text_over_pin_text"]
    assert "drawn inside the body (name offset above 0)" in sheet_overlaps.COMPARED["text_over_pin_text"]


def test_drawn_lines_are_named_as_not_compared_and_leave_the_answer_ok(tmp_path):
    tools, sch = _wired(tmp_path)
    _add(sch, '(polyline (pts (xy 150 90) (xy 150 110)) (stroke (width 0) (type default)) (uuid "00000000-0000-0000-0000-000000000902"))')
    out = _find(tools, sch)
    assert out["status"] == "ok" and {"sheet": "demo.kicad_sch", "item": "polyline", "count": 1} in out["not_compared"]


def test_a_visible_footprint_is_compared_like_a_value(tmp_path):
    tools, sch = _wired(tmp_path)
    _set_shown(tools, sch, "R1")
    _set(tools, sch, "R1", "Footprint", [48.4, -1.6])
    out = _find(tools, sch, ["text_text"])
    assert out["status"] == "ok" and any("R_0603" in i["text"] for f in out["findings"] for i in f["items"]), out


def _set_shown(tools: dict, sch: Path, ref: str) -> None:
    out = tools["set_properties"](str(sch), [{"reference": ref, "set": {"Footprint": {"value": "Resistor_SMD:R_0603_1608Metric", "hidden": False}}}])
    assert out["ok"], out


def test_a_symbol_without_library_data_is_incomplete_for_every_kind(tmp_path, monkeypatch):
    tools, sch = _wired(tmp_path)
    monkeypatch.setattr(sheet_overlaps.se, "_lib_symbol", lambda root, node: None)
    out = _find(tools, sch, ["pin_on_wire"])
    assert out["status"] == "incomplete" and out["skipped"][0]["reason"] == "no_library_data"


def test_a_text_drawn_otherwise_than_stored_is_incomplete(tmp_path):
    tools, sch = _wired(tmp_path)
    assert tools["add_text"](str(sch), [{"x": 180.0, "y": 140.0, "text": "${REVISION}"}], snap=False)["status"] == "ok"
    out = _find(tools, sch, ["text_text"])
    assert out["status"] == "incomplete" and out["skipped"][0]["reason"] == "drawn_text_unknown"


_FIELD = '(property "Note" "LABELFIELD" (at 150 100 0) (show_name no) (effects (font (size 1.27 1.27))))'


def test_a_labels_own_visible_field_is_incomplete(tmp_path):
    tools, sch = _wired(tmp_path)
    _add(sch, f'(global_label "G" (shape input) (at 180 120 0) {_FONT} (uuid "00000000-0000-0000-0000-000000000903") {_FIELD})')
    out = _find(tools, sch, ["text_text"])
    assert out["status"] == "incomplete"
    assert {"reason": "field_not_placed", "owner": "global_label", "property": "Note", "count": 1, "sheet": "demo.kicad_sch"} in out["skipped"]


def test_a_visible_ki_field_is_compared(tmp_path):
    tools, sch = _wired(tmp_path)
    root = write_layer.load(sch)
    symbol = sheet_overlaps.se._kids(root, "symbol")[0]
    symbol.append(parse_string('(property "ki_keywords" "KIWORDS" (at 150 100 0) (effects (font (size 1.27 1.27))))'))
    write_layer.save(root, sch)
    out = _find(tools, sch, ["text_text"])
    assert any(i["text"] == "KIWORDS" for f in out["findings"] for i in f["items"]), out


def test_sheet_pin_names_and_library_texts_are_counted(tmp_path):
    tools, sch = _wired(tmp_path)
    assert tools["create_sheets"](str(sch), [{"file": "a.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(sch), [{"file": "a.kicad_sch", "x": 30.48, "y": 30.48, "name": "A",
                                                  "pins": [{"name": "X", "direction": "input"}]}])["status"] == "ok"
    assert tools["add_symbols"](str(sch), [{"lib_id": "Timer:NE555P", "x": 200.66, "y": 150.0, "ref": "U1", "value": "555"}])["status"] == "ok"
    root = write_layer.load(sch)
    lib = next(s for s in sheet_overlaps.se._kids(sheet_overlaps.se._kids(root, "lib_symbols")[0], "symbol") if "555" in s.get_string(0))
    sheet_overlaps.se._kids(lib, "symbol")[0].append(parse_string('(text "T" (at 0 0 0) (effects (font (size 1.27 1.27))))'))
    write_layer.save(root, sch)
    items = {e["item"]: e["count"] for e in _find(tools, sch, ["text_text"])["not_compared"] if e["sheet"] == "demo.kicad_sch"}
    assert items["sheet_pin_name"] == 1 and items["library_symbol_text"] == 1


@pytest.mark.parametrize("owner", ["symbol_shown", "symbol_variable", "sheet_variable", "label", "global_label", "hierarchical_label"])
def test_every_source_of_an_unknown_drawn_text_is_incomplete(tmp_path, owner):
    tools, sch = _wired(tmp_path)
    if owner == "sheet_variable":
        assert tools["create_sheets"](str(sch), [{"file": "a.kicad_sch"}])["status"] == "ok"
        assert tools["add_sheet_symbols"](str(sch), [{"file": "a.kicad_sch", "x": 30.48, "y": 30.48, "name": "A", "pins": [{"name": "X", "direction": "input"}]}])["status"] == "ok"
    root = write_layer.load(sch)
    if owner.startswith("symbol"):
        text, shown = ("X", "(show_name yes)") if owner == "symbol_shown" else ("${V}", "")
        sheet_overlaps.se._kids(root, "symbol")[0].append(parse_string(f'(property "Note" "{text}" (at 180 130 0) {shown} {_FONT})'))
    elif owner == "sheet_variable":
        sheet_overlaps.se._kids(root, "sheet")[0].append(parse_string(f'(property "Note" "${{V}}" (at 180 130 0) {_FONT})'))
    else:
        shape = "" if owner == "label" else "(shape input)"
        root.append(parse_string(f'({owner} "${{V}}" {shape} (at 180 130 0) {_FONT} (uuid "00000000-0000-0000-0000-000000000904"))'))
    write_layer.save(root, sch)
    out = _find(tools, sch, ["text_text"])
    assert out["status"] == "incomplete" and [s["reason"] for s in out["skipped"]] == ["drawn_text_unknown"], out


def test_overlaps_come_before_wiring_kinds_that_the_kind_order_puts_first(tmp_path, monkeypatch):
    tools, sch = _wired(tmp_path)
    found = [{"kind": kind, "sheet": "demo.kicad_sch", "at": [0, 0], "items": [{"uuid": kind}]}
             for kind in ("pin_on_wire", "text_over_own_graphics")]
    monkeypatch.setattr(sheet_overlaps, "_findings", lambda *_a, **_k: (found, []))
    assert [f["kind"] for f in _find(tools, sch)["findings"]] == ["text_over_own_graphics", "pin_on_wire"]
    assert [f["kind"] for f in _find(tools, sch, max_findings=1)["findings"]] == ["text_over_own_graphics"]


def test_check_project_names_why_a_pin_count_did_not_run(tmp_path, monkeypatch):
    tools, sch = _wired(tmp_path)
    monkeypatch.setattr(sheet_overlaps.se, "_lib_symbol", lambda root, node: None)
    out = tools["check_project"](str(sch))
    assert "no_library_data on demo.kicad_sch" in out["checks_not_run"]["pin_on_wire"], out["checks_not_run"]
