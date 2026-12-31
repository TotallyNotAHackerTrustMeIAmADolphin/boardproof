"""GitHub issue 493: the schematic import follows the position-file flag in both directions, on kept and
swapped footprints, and its proposal names what it would change (``flag_differences``, ``field_changes``)
and the copper of another net under a swapped footprint's new pads (``copper_under_new_pads``).

Built on the rung-1 project; a sheet states the flag as ``(in_pos_files yes|no)``, a sheet without that
token states nothing."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import raw_geometry, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_import_conflicting_copper import CROSS, R1206, STUB, VIA, _node
from tests.test_import_footprint_swap import R0805, _fp, _set_footprint, _swap
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available, _relabel, _symbol_with_ref

needs_cli = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")
POS, BOM, DNP = "exclude_from_pos_files", "exclude_from_bom", "dnp"


@pytest.fixture(scope="module")
def first(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("first")
    copy_fixture(RUNG1 / "project", base / "proj")
    return _first_revision(base / "proj" / f"{NAME}.kicad_pcb", base)


@pytest.fixture()
def rev(first: Path, tmp_path: Path) -> Path:
    copy_fixture(first, tmp_path / "rev")
    return tmp_path / "rev" / f"{NAME}.kicad_pcb"


def _state(ref: str, **tokens: str):
    """Set the symbol's flag tokens; one the sheet lacks is added after ``on_board``, where KiCad writes it."""
    def edit(root: SExp) -> None:
        sym = _symbol_with_ref(root, ref)
        for name, value in tokens.items():
            node = sym.find(name)
            if node is None:
                after = next(i for i, c in enumerate(sym.children) if c.name == "on_board")
                sym.children.insert(after + 1, SExp.list(name, write_layer.symbol(value)))
            else:
                write_layer.set_symbol(node, 0, value)

    return edit


def _add_flags(pcb: Path, flags: dict[str, tuple[str, ...]]) -> None:
    root = write_layer.load(pcb)
    for fp in root.children:
        if fp.name == "footprint":
            fp.find("attr").children.extend(write_layer.symbol(f) for f in flags.get(si._reference_of(fp), ()))
    write_layer.save(root, pcb)


@needs_cli
def test_the_flags_follow_the_schematic_both_ways_and_the_proposal_lists_them(rev: Path, tmp_path: Path) -> None:
    """R1 and R3 are swapped, R2, C1 and C2 kept; R1 and C1 lose the flags, R2 and R3 get them, C2's sheet is silent."""
    _add_flags(rev, {"R1": (POS, BOM, DNP), "C1": (POS,), "C2": (POS,)})
    root = write_layer.load(rev)
    r2 = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R2")
    write_layer.set_string(next(p for p in r2.children if p.name == "property" and str(p.values[0]) == "Value"), 1, "old")
    write_layer.save(root, rev)
    for ref in ("R1", "C1"):
        _edit_sch(rev.parent, _state(ref, in_pos_files="yes"))
    for ref in ("R2", "R3"):
        _edit_sch(rev.parent, _state(ref, in_pos_files="no"))
    for ref in ("R1", "R3"):
        _edit_sch(rev.parent, _set_footprint(ref, R0805))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True, update_fields=True)
    assert result["status"] == "imported", result

    def row(ref: str, flag: str, board: bool, schematic: bool | None) -> dict:
        return {"reference": ref, "flag": flag, "board": board, "schematic": schematic, "written": schematic is not None}

    assert proposal["flag_differences"] == [
        row("C1", POS, True, False), row("C2", POS, True, None), row("R1", POS, True, False), row("R1", BOM, True, False),
        row("R1", DNP, True, False), row("R2", POS, False, True), row("R3", POS, False, True),
    ]
    assert result["flag_differences"] == proposal["flag_differences"]
    fields = [{"reference": "R2", "field": "Value", "board": "old", "schematic": "5.1k"}]
    assert proposal["field_changes"] == result["field_changes"] == fields
    out = tmp_path / "out2" / rev.name
    got = {ref: {f for f in si._attr_flags(_fp(out, ref)) if f in (POS, BOM, DNP)} for ref in ("C1", "C2", "R1", "R2", "R3")}
    assert got == {"C1": set(), "C2": {POS}, "R1": set(), "R2": {POS}, "R3": {POS}}


def _r1(root: SExp) -> SExp:
    return next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1")


def _place(pcb: Path, local: tuple[float, float]) -> list[float]:
    """A point in R1's frame as raw page coordinates."""
    x, y, angle = raw_geometry.at_of(_r1(write_layer.load(pcb)), "R1")
    return [round(v, 4) for v in raw_geometry.place((x, y), angle, local)]


def _near_pad_1(pcb: Path, gap: float) -> tuple[list[float], list[float]]:
    """The centre of R1's pad 1, and the point ``gap`` mm beyond its outer edge."""
    pad = next(p for p in _r1(write_layer.load(pcb)).children if p.name == "pad" and str(p.values[0]) == "1")
    x, y = raw_geometry.at_of(pad, "pad 1")[:2]
    return _place(pcb, (x, y)), _place(pcb, (x - float(pad.find("size").values[0]) / 2 - gap, 0.0))


def _track() -> list[SExp]:
    return [_node("width", 0.2), _node("layer", write_layer.string("F.Cu"))]


def _add_item(pcb: Path, pad: str, uid: str, kind: str, *tokens: SExp) -> None:
    """Add a track or via on the net of R1's ``pad``."""
    root = write_layer.load(pcb)
    net = next(p for p in _r1(root).children if p.name == "pad" and str(p.values[0]) == pad).find("net").children[1]
    root.children.append(_node(kind, *tokens, _node("net", copy.deepcopy(net)), _node("uuid", write_layer.string(uid))))
    write_layer.save(root, pcb)


@needs_cli
def test_a_via_of_another_net_under_a_new_pad_is_named_with_both_nets(rev: Path, tmp_path: Path) -> None:
    old, at = _near_pad_1(rev, 0.45)
    size, layers = _node("size", 0.6), _node("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu"))
    _add_item(rev, "2", VIA, "via", _node("at", *at), size, _node("drill", 0.3), layers)
    # the part's own track, on a net the same import renames: no foreign copper
    _add_item(rev, "1", STUB, "segment", _node("start", *old), _node("end", old[0] + 0.1, old[1]), *_track())
    _edit_sch(rev.parent, _relabel({"CC1": "CC1_NEW"}))
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "o", replace_footprints=True)
    assert proposal["copper_under_new_pads"] == [{
        "uuid": VIA, "kind": "via", "net": "GND", "at": at, "layers": ["F.Cu", "B.Cu"],
        "reference": "R1", "pad": "1", "pad_net": "/CC1_NEW", "touches": True,
    }], proposal
    plain = si.propose_schematic_import(rev, output_dir=tmp_path / "o")
    assert "copper_under_new_pads" not in plain and "field_changes" not in plain


@needs_cli
def test_copper_near_a_pad_that_is_not_measured_is_listed_and_kicad_decides(rev: Path, tmp_path: Path) -> None:
    """One chamfered corner: only a box is known for the pad, so ``touches`` is null; the track is clear, the confirm imports."""
    installed = si.Resolver(rev.parent, None).resolve(R1206)[0]
    lib = write_layer.load(installed)
    pad = next(c for c in lib.children if not c.is_atom and c.name == "pad" and str(c.values[0]) == "1")
    after = next(i for i, c in enumerate(pad.children) if c.name == "roundrect_rratio") + 1
    pad.children[after:after] = [_node("chamfer_ratio", 0.2), _node("chamfer", "top_left")]
    write_layer.set_string(lib, 0, "R_CHAMFER")
    write_layer.save(lib, rev.parent / "lib" / "Rung1_USBC" / "Rung1_USBC.pretty" / "R_CHAMFER.kicad_mod")
    _edit_sch(rev.parent, _set_footprint("R1", "Rung1_USBC:R_CHAMFER"))
    # the part's own track from pad 2 toward pad 1: not measured there, but it touches pad 2, so the option removes it
    near = [_place(rev, end) for end in ((1.0, 0.0), (-0.58, 0.7))]
    _add_item(rev, "2", STUB, "segment", _node("start", *near[0]), _node("end", *near[1]), *_track())
    own = si.propose_schematic_import(rev, output_dir=tmp_path / "o4", replace_footprints=True, remove_conflicting_copper=True)
    assert own["status"] == "proposed" and [c["uuid"] for c in own["conflicting_copper"]] == [STUB], own
    assert [(c["uuid"], c["pad"], c["touches"]) for c in own["copper_under_new_pads"]] == [(STUB, "1", None)]
    size = float(pad.find("size").values[0])
    left = raw_geometry.at_of(pad, "pad 1")[0] - size / 2 - 0.35  # 0.25 mm between the pad and the 0.2 mm track
    ends = [_place(rev, (left, y)) for y in (-1.0, 1.0)]
    _add_item(rev, "2", CROSS, "segment", _node("start", *ends[0]), _node("end", *ends[1]), *_track())
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert [(c["uuid"], c["net"], c["pad_net"], c["touches"]) for c in proposal["copper_under_new_pads"]] == [
        (CROSS, "GND", "/CC1", None), (STUB, "GND", "/CC1", None)], proposal
    assert result["status"] == "imported", result
    blocked = si.propose_schematic_import(rev, output_dir=tmp_path / "o3", replace_footprints=True, remove_conflicting_copper=True)
    assert blocked["status"] == "blocked" and "is not measured" in blocked["reason"], blocked


def test_copper_that_reaches_a_pad_only_by_its_own_width_touches_it() -> None:
    """The far end of a long pad: the via's centre lies outside the circle that holds the pad, its copper does not."""
    root = parse_string('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (footprint "L:R" (layer "F.Cu") (at 0 0) (property "Reference" "R1")'
                        ' (pad "1" smd rect (at 0 0) (size 1.125 1.75) (layers "F.Cu"))))')
    pad = raw_geometry.read_footprints(root)[0].pads[0]

    def via(y: float) -> SExp:
        return parse_string(f'(via (at 0 {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu"))')

    assert si._touches(via(1.125), pad, ["F.Cu", "B.Cu"]) is True  # 0.05 mm of overlap
    assert si._touches(via(1.2), pad, ["F.Cu", "B.Cu"]) is False  # 0.025 mm clear


def _plan(sym: dict, board: list[str]) -> dict:
    return {"symbol_fields": {"R1": {"fields": {}, "dnp": False, BOM: False, **sym}}, "board_flags": [("R1", board)]}


@pytest.mark.parametrize("targets", [{"R1"}, set()])
@pytest.mark.parametrize("stated, board, written", [(True, [], []), (None, [POS], []), (False, [POS], [POS])])
def test_a_position_flag_that_was_not_written_as_planned_fails_the_self_check(targets, stated, board, written) -> None:
    root = parse_string(f'(kicad_pcb (footprint "L:R" (property "Reference" "R1") (attr smd {" ".join(written)})))')
    sync = {"targets": targets, "before_props": si._property_snapshot(root), "remove_extra": False}
    problem = si._fields_problem(root, _plan({POS: stated}, board), sync)
    if not targets and written == board:
        assert problem is None  # not synced: the flag stays as it was
    else:
        assert problem is not None and POS in problem[0]


def test_without_update_fields_a_difference_is_listed_as_not_written() -> None:
    assert si._flag_differences(_plan({POS: False}, ["smd", POS]), set()) == [
        {"reference": "R1", "flag": POS, "board": True, "schematic": False, "written": False}]


def test_field_changes_lists_a_changed_a_new_and_a_removed_field() -> None:
    root = parse_string('(kicad_pcb (footprint "L:R" (property "Reference" "R1") (property "Value" "1k")'
                        ' (property "Datasheet" "~") (property private "MPN" "old") (property "Extra" "x")))')
    plan = {"symbol_fields": {"R1": {"fields": {"MPN": "new", "LCSC": "C1", "Datasheet": "", "Description": ""}, "value": "1k"}},
            "already_present": ["R1"]}
    rows = [{"reference": "R1", "field": "LCSC", "board": None, "schematic": "C1"},
            {"reference": "R1", "field": "MPN", "board": "old", "schematic": "new"}]
    assert si._field_changes(root, plan, {"R1"}, False) == rows
    assert si._field_changes(root, plan, {"R1"}, True) == [
        {"reference": "R1", "field": "Extra", "board": "x", "schematic": None}, *rows]
    assert si._field_changes(root, plan, set(), True) == []


def test_a_custom_field_named_like_a_flag_is_no_flag() -> None:
    tree = parse_string(f'(export (components (comp (ref "R1") (property (name "{BOM}") (value "no")) (property (name "{POS}") (value "no")))'
                        f' (comp (ref "R2") (property (name "{BOM}")) (property (name "{POS}")))))')
    assert [(c[BOM], c[POS]) for c in si._netlist_components(tree)] == [(False, False), (True, True)]


def test_a_part_states_the_position_flag_only_when_each_of_its_units_does(monkeypatch) -> None:
    sheet = parse_string('(kicad_sch (symbol (in_pos_files yes) (uuid "a")) (symbol (uuid "b")) (symbol (in_pos_files yes) (uuid "c")) (symbol (in_pos_files no) (uuid "d")))')
    records = [{"ref": r, "sheet": "s", "uuid": u} for r, u in (("U1", "a"), ("U1", "b"), ("U2", "c"), ("U3", "c"), ("U3", "d"))]
    monkeypatch.setattr(si, "placed_instances", lambda tree: records)
    monkeypatch.setattr(si, "parsed_sheet", lambda tree, path: sheet)
    tree = type("Tree", (), {"files": ["s"], "rel": staticmethod(str)})()
    assert si._silent_position_flag(tree) == {"U1", "U3"}  # U1 has a silent unit, the units of U3 contradict each other


def test_the_texts_name_the_lists_and_the_skill_names_the_swap() -> None:
    assert "exclude_from_pos_files" in si.FIELDS_SENTENCE and "flag_differences" in si.FIELDS_SENTENCE
    assert "gives no statement" in si.FIELDS_SENTENCE and "call set_symbol_flags with in_pos_files" in si.FIELDS_SENTENCE
    assert "kicad-cli sch upgrade <sheet>" in si.FIELDS_SENTENCE and "KiCad 9 cannot open the sheet afterwards" in si.FIELDS_SENTENCE  # issue 672
    assert "field_changes" in si.FIELDS_SENTENCE and "copper_under_new_pads" in si.SWAP_SENTENCE
    for text in (si.SWAP_SENTENCE, si._copper_under_new_pads.__doc__):  # what the chamfered-pad test measures
        assert "may import" in text and "is not measured" in text
    exception = "unless it also touches an old or new pad of a swapped footprint"
    assert exception in si.SWAP_SENTENCE
    skill = (Path(__file__).resolve().parents[1] / ".claude/skills/kicad-pcb/SKILL.md").read_text(encoding="utf-8")
    head = skill.split("---", 2)[1]
    body = (Path(__file__).resolve().parents[1] / ".claude/skills/kicad-pcb/part-swap.md").read_text(encoding="utf-8")
    assert "replace a part on a routed board" in head
    assert exception in body and "`touches: null`" in body and "may import" in body
    assert "propose_schematic_import" in body and "replace_footprints=true" in body
