"""The gate reads a zone's copper layers as KiCad does (``raw_geometry.zone_copper_layers``, issue 644). A copper name that is
not known is a reason against PASS; one KiCad knows and the board lacks (``In7.Cu``) is not (issue 605)."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, write_layer
from boardproof import verify_board as gate
from tests import test_shared_item_uuid as shared

COPPER = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def _four_layers(tmp_path: Path, final: str) -> Path:
    """verify_pass_base with two inner layers and a GND zone on both, filled by kicad-cli; then its layers are written as ``final``."""
    pcb = shared._pass_board(tmp_path)
    root = write_layer.load(pcb)
    root.find("layers").children[1:1] = [parse_string('(4 "In1.Cu" signal)'), parse_string('(6 "In2.Cu" signal)')]
    root.append(parse_string(shared._small("inner", shared.LEFT).replace('(layer "B.Cu")', '(layers "*In.Cu")')))
    write_layer.save(root, pcb)
    kicad_cli.refill_and_save(pcb)
    root = write_layer.load(pcb)
    zone = next(z for z in root.find_all("zone") if z.find("name") is not None and z.find("name").values == ["inner"])
    assert sorted(f.find("layer").values[0] for f in zone.find_all("filled_polygon")) == ["In1.Cu", "In2.Cu"]
    old = zone.find("layers")
    zone.children[zone.children.index(old)] = parse_string(f"(layers {final})")
    write_layer.save(root, pcb)
    return pcb


def test_a_right_fill_on_all_inner_layers_passes(tmp_path: Path) -> None:
    result = shared._verdict(_four_layers(tmp_path, '"*In.Cu"'))
    [zone] = [z for z in result["stored_fill"]["zones"] if z["name"] == "inner"]
    assert (zone["status"], zone["intended_layers"], zone["comparison"]) == ("present", ["In1.Cu", "In2.Cu"], "matches"), zone
    assert result["verdict"] == "PASS", result["incomplete_reasons"]


@pytest.mark.parametrize(("names", "intended"), [
    ('"*In.Cu"', ["In1.Cu", "In2.Cu"]), ('"F&B.Cu"', ["F.Cu", "B.Cu"]), ('"*.Cu"', COPPER),
    ('"F.Cu" "Inner14.Cu"', []),  # not known: undetermined
    ('"*.Cu" "Inner14.Cu"', []),  # no layer of the board is in doubt, the name still is
    ('"F.Cu" "In7.Cu"', ["F.Cu"]),  # a layer the board lacks
])
def test_a_layer_name_that_is_not_the_boards_never_leaves_the_list_unseen(names: str, intended: list[str]) -> None:
    assert gate._zone_copper_layers(parse_string(f"(zone (net 1) (layers {names}))"), COPPER) == intended


@pytest.mark.parametrize("extra", ["Inner14.Cu", "Foo.Cu"])
def test_a_right_fill_with_an_unknown_layer_name_beside_it_never_passes(tmp_path: Path, extra: str) -> None:
    result = shared._verdict(_four_layers(tmp_path, f'"*In.Cu" "{extra}"'))
    [zone] = [z for z in result["stored_fill"]["zones"] if z["name"] == "inner"]
    assert (result["verdict"], zone["status"]) == ("INCOMPLETE", "undetermined"), zone
    assert any("zone inner" in r and "could not be determined" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize(("names", "intended"), [
    ('"F&B.Cu"', ["F.Cu", "B.Cu"]), ('"F&B.Cu" "F.Cu"', ["F.Cu", "B.Cu"]), ('"B.Cu"', ["B.Cu"]),
    ('"*.Cu"', ["F.Cu", "B.Cu"]), ('"*In.Cu"', []),  # which inner layers is not known before the refill
])
def test_without_a_layer_table_only_the_outer_layers_are_known(names: str, intended: list[str]) -> None:
    assert gate._zone_copper_layers(parse_string(f"(zone (net 1) (layers {names}))"), []) == intended


@pytest.mark.parametrize("kept", ["F.Cu", "B.Cu"])
def test_a_missing_fill_is_found_on_a_board_without_a_layer_table(tmp_path: Path, kept: str) -> None:
    """KiCad fills both sides of ``F&B.Cu`` there too; the file holds the fill of one."""
    pcb = shared._pass_board(tmp_path, shared._small("both", shared.LEFT).replace('(layer "B.Cu")', '(layers "F&B.Cu")'))
    root = write_layer.load(pcb)
    root.children.remove(root.find("layers"))
    zone = next(z for z in root.find_all("zone") if z.find("name") is not None and z.find("name").values == ["both"])
    zone.children[zone.children.index(zone.find("layers"))] = parse_string(f'(layers "F&B.Cu" "{kept}")')
    fills = {f.find("layer").values[0]: f for f in zone.find_all("filled_polygon")}
    assert set(fills) == {"F.Cu", "B.Cu"}
    [other] = set(fills) - {kept}
    zone.children.remove(fills[other])
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    assert result["verdict"] == "FAIL", result["incomplete_reasons"]
    assert any(f"no stored fill on {other}" in f for f in result["stored_fill"]["findings"]), result["stored_fill"]


def _named(root, name: str):
    return next(z for z in root.find_all("zone") if z.find("name") is not None and z.find("name").values == [name])


def _rename_row(root, old: str, new: str) -> None:
    row = next(r for r in root.find("layers").children if r.values and r.values[0] == old)
    row.children[0] = write_layer.string(new)


def _drop_fill(zone, layer: str) -> None:
    [fill] = [f for f in zone.find_all("filled_polygon") if f.find("layer").values == [layer]]
    zone.children.remove(fill)


@pytest.mark.parametrize(("layers", "renamed", "dropped"), [
    ("F&B.Cu", ["B.Cu"], "B.Cu"), ("F&B.Cu", ["F.Cu"], "F.Cu"), ("*.Cu", ["B.Cu"], "B.Cu"), ("*.Cu", ["F.Cu", "B.Cu"], "B.Cu"),
    ("*In.Cu", ["In2.Cu"], "In2.Cu"), ("*In.Cu", ["In1.Cu", "In2.Cu"], "In2.Cu"),
])
def test_a_missing_fill_is_found_whatever_the_layer_table_calls_the_layer(tmp_path: Path, layers: str, renamed: list[str], dropped: str) -> None:
    """KiCad takes the layer from its number in the table and fills it; the file holds the other layer's fill only."""
    if layers == "*In.Cu":
        pcb, name = _four_layers(tmp_path, '"*In.Cu"'), "inner"
    else:
        pcb, name = shared._pass_board(tmp_path, shared._small("both", shared.LEFT).replace('(layer "B.Cu")', f'(layers "{layers}")')), "both"
    root = write_layer.load(pcb)
    zone = _named(root, name)
    zone.children[zone.children.index(zone.find("layers"))] = parse_string(f'(layers "{layers}")')
    _drop_fill(zone, dropped)
    for n, row in enumerate(renamed):
        _rename_row(root, row, f"Other{n}")
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    assert result["verdict"] == "FAIL", result["incomplete_reasons"]
    assert any(f"zone {name}" in f and f"no stored fill on {dropped}" in f for f in result["stored_fill"]["findings"]), result["stored_fill"]
    zone = next(z for z in result["stored_fill"]["zones"] if z["name"] == name)
    assert (zone["status"], zone["missing_layers"]) == ("partial", [dropped]) and dropped in zone["intended_layers"], zone
    assert result["stored_fill"]["status"] == "problems" and any(dropped in p for p in result["stored_fill"]["problems"])


def test_an_old_inner_layer_name_does_not_hide_the_finding_of_another_zone(tmp_path: Path) -> None:
    pcb = _four_layers(tmp_path, '"Inner14.Cu" "Inner13.Cu"')
    root = write_layer.load(pcb)
    root.append(parse_string(shared._small("cut", shared.RIGHT, shared.B)))  # outline only, on B.Cu
    _rename_row(root, "In1.Cu", "Inner14.Cu")
    _rename_row(root, "In2.Cu", "Inner13.Cu")
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    assert result["verdict"] == "FAIL"
    assert any("zone cut" in f and "no stored fill on B.Cu" in f for f in result["stored_fill"]["findings"]), result["stored_fill"]
    assert {z["name"]: z["status"] for z in result["stored_fill"]["zones"] if z["name"]} == {"inner": "undetermined", "cut": "none"}


@pytest.mark.parametrize(("layers", "renamed"), [
    ("*.Cu", ["B.Cu"]), ("*.Cu", ["F.Cu", "B.Cu"]), ("F&B.Cu", ["F.Cu"]), ("*In.Cu", ["In2.Cu"]), ("*In.Cu", ["In1.Cu", "In2.Cu"]),
])
def test_a_right_fill_passes_whatever_the_layer_table_calls_the_layer(tmp_path: Path, layers: str, renamed: list[str]) -> None:
    if layers == "*In.Cu":
        pcb = _four_layers(tmp_path, '"*In.Cu"')
    else:
        pcb = shared._pass_board(tmp_path, shared._small("both", shared.LEFT).replace('(layer "B.Cu")', f'(layers "{layers}")'))
    root = write_layer.load(pcb)
    if layers != "*In.Cu":
        zone = _named(root, "both")
        zone.children[zone.children.index(zone.find("layers"))] = parse_string(f'(layers "{layers}")')
    for n, row in enumerate(renamed):
        _rename_row(root, row, f"Other{n}")
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    assert result["verdict"] == "PASS", (result["incomplete_reasons"], result["stored_fill"])
    zone = next(z for z in result["stored_fill"]["zones"] if z["name"])
    assert zone["layer_names"] == [layers] and zone["intended_layers"] == zone["filled_layers"][::1 if layers == "*In.Cu" else -1]
    assert zone["status"] == "present" and result["stored_fill"]["problems"] == [] and result["stored_fill"]["status"] == "present"


@pytest.mark.parametrize(("layers", "table"), [('"F.Cu" "*In.Cu"', ["F.Cu", "B.Cu"]), ('"F.Cu" "*In.Cu"', [])])
def test_a_wildcard_over_no_inner_layer_adds_none(layers: str, table: list[str]) -> None:
    assert gate._zone_copper_layers(parse_string(f"(zone (net 1) (layers {layers}))"), table) == ["F.Cu"]


def test_a_right_fill_of_inner_layers_on_a_two_layer_board_is_present(tmp_path: Path) -> None:
    """KiCad 10 fills In1.Cu to In30.Cu there, and saves the zone as ``(layer "In1.Cu")``."""
    pcb = shared._pass_board(tmp_path, shared._small("inner", shared.LEFT).replace('(layer "B.Cu")', '(layers "*In.Cu")'))
    root = write_layer.load(pcb)
    zone = _named(root, "inner")
    zone.children[zone.children.index(zone.find("layer"))] = parse_string('(layers "*In.Cu")')
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    [zone] = [z for z in result["stored_fill"]["zones"] if z["name"] == "inner"]
    assert result["verdict"] == "PASS" and zone["status"] == "present" and len(zone["intended_layers"]) == 30, zone


def test_a_name_the_board_lacks_is_shown_and_never_called_missing(tmp_path: Path) -> None:
    result = shared._verdict(_four_layers(tmp_path, '"In1.Cu" "In2.Cu" "In7.Cu"'))
    [zone] = [z for z in result["stored_fill"]["zones"] if z["name"] == "inner"]
    assert result["verdict"] == "PASS" and zone["layer_names"] == ["In1.Cu", "In2.Cu", "In7.Cu"], result["incomplete_reasons"]
    assert (zone["status"], zone["intended_layers"], zone["missing_layers"]) == ("present", ["In1.Cu", "In2.Cu"], []), zone


def test_a_failed_refill_keeps_what_the_names_say_and_never_passes(tmp_path: Path) -> None:
    def failing(_pcb: Path) -> None:
        raise OSError("no refill")
    pcb = _four_layers(tmp_path, '"*In.Cu"')
    report = gate.stored_fill_report(pcb)
    report["comparison"] = gate.stored_fill_comparison(pcb, report, failing)
    [zone] = [z for z in report["zones"] if z["name"] == "inner"]
    assert (zone["comparison"], zone["intended_layers"]) == ("not_compared", ["In1.Cu", "In2.Cu"])
    assert any("zone inner" in r and "no refill" in r for r in gate._stored_fill_verdict(report)[1])


@pytest.mark.parametrize(("outline", "text"), [
    ("(polygon (pts (xy 140 89) (xy 141 89) (xy 141 90)))", "the refill regenerates a teardrop the file does not hold"),
    ("", "a teardrop in the refilled copy could not be read"),
], ids=["read", "unreadable"])
def test_a_teardrop_only_the_refill_has_is_not_called_an_outline_of_the_file(tmp_path: Path, outline: str, text: str) -> None:
    def refill(pcb: Path) -> None:
        root = write_layer.load(pcb)
        root.append(parse_string(
            '(zone (net "GND") (layer "F.Cu") (hatch edge 0.5) (attr (teardrop (type padvia))) (fill yes) '
            f'{outline} (filled_polygon (layer "F.Cu") (pts (xy 140 89) (xy 141 89) (xy 141 90))))'))
        write_layer.save(root, pcb)
    pcb = shared._pass_board(tmp_path)
    report = gate.stored_fill_report(pcb)
    report["comparison"] = gate.stored_fill_comparison(pcb, report, refill)
    assert [p.split(": ", 1)[1] for p in report["problems"]] == [text]
    assert any(gate._stored_fill_verdict(report))
