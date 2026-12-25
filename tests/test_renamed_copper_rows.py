"""A layer table whose copper rows KiCad takes for other layers than their names say is refused by every reader that goes by
the names of a zone's layers (issue 658). KiCad goes by the place of the row; the oracle is ``pcbnew``."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import (
    changed_copper, checkpoint, copper_path_check, isolation, jog_straightening, pour_step, raw_geometry, testpoint_placement, via_fill_move,
    write_layer, zone_fill_pieces, zone_islands, zone_outline_edit,
)  # fmt: skip
from boardproof import schematic_import as si
from tests import test_copper_path_check as paths
from tests import test_courtyard_pad_forms as forms
from tests import test_import_footprint_swap as swap
from tests import test_import_net_rename as rename
from tests.test_zone_copper_layers import _zone

USUAL = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
# the names of the rows, by place; the number of each row is its place, which is KiCad's number for none but the first
TABLES = {
    "usual": USUAL, "two": ["F.Cu", "B.Cu"], "inner_by_name": ["F.Cu", "In2.Cu", "In1.Cu", "B.Cu"], "high": ["F.Cu", "In3.Cu", "In5.Cu", "B.Cu"],
    "back": ["F.Cu", "Bottom"], "front": ["Top", "B.Cu"], "inner": ["F.Cu", "Power", "In2.Cu", "B.Cu"], "inner_cu": ["F.Cu", "In1.Cu", "PWR.Cu", "B.Cu"],
    "swapped": ["B.Cu", "F.Cu"], "old_inner": ["F.Cu", "Inner14.Cu", "Inner13.Cu", "B.Cu"], "back_second": ["F.Cu", "B.Cu", "In1.Cu", "In2.Cu"],
    "twice": ["F.Cu", "Power", "In1.Cu", "B.Cu"], "same_name": ["F.Cu", "In1.Cu", "In1.Cu", "B.Cu"], "zero": ["F.Cu", "In01.Cu", "In2.Cu", "B.Cu"],
    "over": ["F.Cu", "In31.Cu", "In2.Cu", "B.Cu"],
}  # fmt: skip
# whole (layers ...) nodes: a copper name after the other rows, one that is not typed as copper, a second table
LATE = {
    "after": ['(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (4 "In1.Cu" signal) (6 "In2.Cu" signal))'],
    "user": ['(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" user) (6 "In2.Cu" user) (25 "Edge.Cuts" user))'],
    "unknown_type": ['(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" Signal) (25 "Edge.Cuts" user))'],
    "second_table": ['(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))',
                     '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal))'],
}  # fmt: skip


def _table(root, names: list[str]) -> None:
    table = root.find("layers")
    others = [r for r in table.children if r.is_atom or str(r.values[0]) not in USUAL]
    table.children[:] = [parse_string(f'({i} "{name}" signal)') for i, name in enumerate(names)] + others


def _renamed(pcb: Path, old: str, new: str) -> Path:
    root = write_layer.load(pcb)
    row = next(r for r in root.find("layers").children if r.values and r.values[0] == old)
    row.children[0] = write_layer.string(new)
    write_layer.save(root, pcb)
    return pcb


def _board(tmp_path: Path, *zones: str) -> Path:
    """Four copper layers, In1.Cu called "Power" in the table, and the ground pour of the ground path tests on B.Cu."""
    return _renamed(paths.build(tmp_path, paths.WHOLE, inner_layers=True, extra=zones), "In1.Cu", "Power")


def test_a_table_is_read_by_name_exactly_where_kicad_takes_each_row_for_its_name(tmp_path: Path) -> None:
    source = write_layer.load(paths.FIXTURES / "simple_led.kicad_pcb")
    boards = []
    for key, names in TABLES.items():
        root = parse_string(write_layer.serialise(source))
        _table(root, names)
        for n, layer in enumerate([*dict.fromkeys(names), "*.Cu", "F&B.Cu", "*In.Cu"]):
            root.append(parse_string(_zone(layer, [layer], n=n + 20)))
        boards.append(tmp_path / f"{key}.kicad_pcb")
        write_layer.save(root, boards[-1])
    for key, tables in LATE.items():
        root = parse_string(write_layer.serialise(source))
        at = root.children.index(root.find("layers"))
        root.children[at:at + 1] = [parse_string(text) for text in tables]
        boards.append(tmp_path / f"{key}.kicad_pcb")
        write_layer.save(root, boards[-1])
    script = Path(__file__).with_name("_pcbnew_copper_rows.py")
    kicad = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, boards, tmp_path)
    for board, (key, names) in zip(boards, TABLES.items(), strict=False):
        zones = kicad[key]["zones"]
        try:
            stack = raw_geometry.copper_stack(write_layer.load(board))
        except raw_geometry.RawGeometryError:
            stack = None
        same = all(zones[name] == [name] for name in names) and set(zones["*.Cu"]) == set(names) and len(kicad[key]["stack"]) == len(names)
        assert (stack == names) if same else (stack is None), (key, kicad[key])
        if same:
            for wildcard in ("*.Cu", "F&B.Cu", "*In.Cu"):
                assert set(raw_geometry.zone_copper_layers([wildcard], stack)) == set(zones[wildcard]), (key, wildcard)
    for key in LATE:
        assert "In1.Cu" in kicad[key]["stack"], kicad[key]
        with pytest.raises(raw_geometry.RawGeometryError):
            raw_geometry.copper_stack(write_layer.load(tmp_path / f"{key}.kicad_pcb"))


@pytest.mark.parametrize("rows", ['(0 "F.Cu" signal)', '(25 "Edge.Cuts" user)', ""])
def test_a_table_without_two_copper_rows_is_refused(rows: str) -> None:
    with pytest.raises(raw_geometry.RawGeometryError, match="fewer than two copper rows"):
        raw_geometry.copper_stack(parse_string(f"(kicad_pcb (layers {rows}))"))


def test_a_missing_fill_on_a_late_copper_row_is_never_complete(tmp_path: Path) -> None:
    pcb = paths.build(tmp_path, paths.WHOLE, extra=(INNER,))
    root = write_layer.load(pcb)
    root.children[root.children.index(root.find("layers"))] = parse_string(LATE["after"][0])
    write_layer.save(root, pcb)
    result = changed_copper.check_changed_copper(pcb, ["00000000-0000-4000-8000-000000000001"])
    assert result["status"] == "error" and "In1.Cu" in result["reason"], result


def test_a_user_name_beside_the_usual_one_changes_nothing() -> None:
    root = parse_string('(kicad_pcb (layers (0 "F.Cu" signal "Top") (4 "In1.Cu" power "GND") (6 "In2.Cu" mixed) (2 "B.Cu" jumper "Bottom") '
                        '(25 "Edge.Cuts" user) (39 "User.1" signal)))')
    assert raw_geometry.copper_stack(root) == USUAL


def test_the_refusal_names_the_row_the_layer_and_the_way_out() -> None:
    root = parse_string('(kicad_pcb (layers (0 "F.Cu" signal) (2 "Bottom" signal) (25 "Edge.Cuts" user)))')
    with pytest.raises(raw_geometry.RawGeometryError, match="'Bottom' that KiCad takes for B.Cu.*kicad-cli pcb upgrade --force"):
        raw_geometry.copper_stack(root)
    assert raw_geometry.copper_stack(parse_string("(kicad_pcb)")) == []


INNER = _zone("extra", ["*In.Cu"], fills=("In2.Cu",))  # KiCad fills In1.Cu too; the file does not hold that fill


@pytest.mark.parametrize("call", [
    lambda pcb, out: via_fill_move.propose_via_fill_moves(pcb, output_dir=out),
    lambda pcb, out: zone_outline_edit.propose_zone_outline_edits(
        pcb, [{"name": "extra", "add_rect": {"x": 139, "y": 80, "width": 5, "height": 5}}], output_dir=out),
    lambda pcb, out: isolation.propose_keepouts_and_slots(pcb, output_dir=out, keepouts=[
        {"name": "K", "layers": ["F.Cu"], "polygon": [[101, 71], [105, 71], [105, 75], [101, 75]]}]),
    lambda pcb, out: pour_step.propose_pour_step(pcb, pours={"VCC": "F.Cu"}, output_dir=out),
    lambda pcb, out: testpoint_placement.propose_testpoint_placement(pcb, output_dir=out),
    lambda pcb, out: jog_straightening.propose_jog_straightening(pcb, output_dir=out),
    lambda pcb, _out: zone_islands.find_cut_off_zone_areas(pcb, nets=["GND"]),
    lambda pcb, _out: zone_fill_pieces.find_zone_fill_pieces(pcb),
    lambda pcb, _out: changed_copper.check_changed_copper(pcb, ["00000000-0000-4000-8000-000000000001"]),
    lambda pcb, _out: copper_path_check.check_ground_copper_paths(pcb),
], ids=["via_fill_move", "zone_outline_edit", "isolation", "pour_step", "testpoint_placement", "straighten_jogs", "zone_islands",
        "zone_fill_pieces", "changed_copper", "copper_path_check"])  # fmt: skip
def test_no_tool_answers_from_a_renamed_row(tmp_path: Path, call) -> None:
    result = call(_board(tmp_path, INNER), tmp_path / "out")
    assert result["status"] in ("error", "incomplete", "blocked") and result.get("revision_token") is None, result
    assert "'Power' that KiCad takes for an inner layer (In1.Cu" in str(result), result
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("what", ["net rename", "footprint swap"])
def test_the_import_plans_nothing_that_needs_the_copper_of_a_renamed_row(tmp_path: Path, what: str) -> None:
    pcb = tmp_path / "proj" / f"{rename.NAME}.kicad_pcb"
    rename.copy_fixture(rename.RUNG1 / "project", pcb.parent)
    rev = rename._first_revision(pcb, tmp_path) / pcb.name
    if what == "net rename":
        rename._stub(rev, "/UPDI")
        rename._edit_sch(rev.parent, rename._relabel({"UPDI": "UPDI_NEW"}))
    else:
        rename._edit_sch(rev.parent, swap._set_footprint("R1", swap.R0805))
    _renamed(rev, "B.Cu", "Bottom")
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=what == "footprint swap")
    assert result["status"] == "blocked" and result["reason"].startswith("the layer table calls") and "'Bottom' that KiCad takes for B.Cu" in result["reason"], result


def test_the_via_fill_self_check_refuses_a_renamed_row(tmp_path: Path) -> None:
    pcb = _board(tmp_path, INNER)
    with pytest.raises(checkpoint.NotVerified, match="'Power' that KiCad takes for an inner layer"):
        via_fill_move._verify(pcb, {"pcb": pcb, "moves": []})


def test_without_a_table_no_tool_leaves_a_layer_out(tmp_path: Path) -> None:
    """KiCad gives such a board F.Cu and B.Cu: the keepout tool reads both, the others refuse."""
    pcb = paths.build(tmp_path, paths.WHOLE, extra=(_zone("both", ["*.Cu"], net=(1, "VCC")),))
    root = write_layer.load(pcb)
    root.children.remove(root.find("layers"))
    write_layer.save(root, pcb)
    assert next(p["layers"] for p in isolation._Copper(root).pours if p["name"] == "both") == {"F.Cu", "B.Cu"}
    for result in (pour_step.propose_pour_step(pcb, pours={"GND": "F.Cu"}, output_dir=tmp_path / "o"), zone_fill_pieces.find_zone_fill_pieces(pcb),
                   via_fill_move.propose_via_fill_moves(pcb, output_dir=tmp_path / "o"), zone_islands.find_cut_off_zone_areas(pcb),
                   changed_copper.check_changed_copper(pcb, ["00000000-0000-4000-8000-000000000001"]), copper_path_check.check_ground_copper_paths(pcb)):
        assert result["status"] in ("error", "incomplete") and result.get("revision_token") is None, result


@pytest.mark.parametrize("tables", [
    ['(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In1.Cu" signal) (2 "B.Cu" signal))'], ['(layers (0 "F.Cu" signal) (2 "Bottom" signal))'],
    LATE["unknown_type"], LATE["second_table"],
], ids=["twice", "renamed", "late", "second table"])
def test_the_way_out_is_a_copy_and_no_promise(tables: list[str]) -> None:
    """``pcb upgrade`` leaves a file that KiCad does not open where it ends up with an odd number of copper layers."""
    with pytest.raises(raw_geometry.RawGeometryError) as refused:
        raw_geometry.copper_stack(parse_string(f"(kicad_pcb {' '.join(tables)})"))
    text = str(refused.value)
    assert "on a copy" in text and "only if KiCad opens it" in text
    assert "save the board" not in text and "which writes" not in text
