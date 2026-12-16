"""Placed footprints against their library files (issue 274): the difference is named per footprint.

Libraries and boards are built as S-expression trees and saved through the write layer (never
hand-written files). The library lives in ``<tmp>/fp/Test.pretty``; the module's ``footprint_dirs``
seam points at ``<tmp>/fp`` (the MCP tool never takes it: the guard tests scan for that).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import footprint_library_diff as fld
from boardproof import write_layer
from boardproof.toolsets import library as library_toolset
from tests import _kicad_faults as faults

_n, _s, _sym = write_layer.number, write_layer.string, write_layer.symbol


def pad(number="1", kind="smd", shape="rect", at=(0, 0), size=(1, 1), angle=None, layers=("F.Cu", "F.Mask"), extra=()):
    xy = [_n(at[0]), _n(at[1])] + ([_n(angle)] if angle is not None else [])
    return SExp.list(
        "pad", _s(number), _sym(kind), _sym(shape), SExp.list("at", *xy), SExp.list("size", _n(size[0]), _n(size[1])),
        SExp.list("layers", *[_s(x) for x in layers]), *extra,
    )  # fmt: skip


def via_pad(number, at, angle=None):
    drill = SExp.list("drill", _n(0.3))
    return pad(number, "thru_hole", "circle", at, (0.6, 0.6), angle, ("*.Cu",), (drill,))


def line(a, b, layer="F.SilkS"):
    return SExp.list(
        "fp_line", SExp.list("start", _n(a[0]), _n(a[1])), SExp.list("end", _n(b[0]), _n(b[1])),
        SExp.list("stroke", SExp.list("width", _n(0.12)), SExp.list("type", _sym("solid"))), SExp.list("layer", _s(layer)),
    )  # fmt: skip


def user_text(content, at, angle=0.0):
    return SExp.list(
        "fp_text", _sym("user"), _s(content), SExp.list("at", _n(at[0]), _n(at[1]), _n(angle)), SExp.list("layer", _s("F.Fab")),
        SExp.list("effects", SExp.list("font", SExp.list("size", _n(1), _n(1)), SExp.list("thickness", _n(0.15)))),
    )  # fmt: skip


def point(at):
    return SExp.list("point", SExp.list("at", _n(at[0]), _n(at[1])), SExp.list("size", _n(1)), SExp.list("layer", _s("F.Fab")))


def attr(*flags):
    return SExp.list("attr", *[_sym(f) for f in flags])


def lib_fp(*items, name="FP") -> SExp:
    return SExp.list("footprint", _s(name), SExp.list("version", _n(20241229)), SExp.list("layer", _s("F.Cu")), *items)


def board_fp(*items, name="Test:FP", ref="R1", at=(20.0, 15.0), angle=0.0, layer="F.Cu", value="10k") -> SExp:
    return SExp.list(
        "footprint", _s(name), SExp.list("layer", _s(layer)), SExp.list("uuid", _s("11111111-2222-3333-4444-555555555555")),
        SExp.list("at", _n(at[0]), _n(at[1]), _n(angle)),
        SExp.list("property", _s("Reference"), _s(ref), SExp.list("at", _n(0), _n(-2), _n(angle)), SExp.list("layer", _s("F.SilkS"))),
        SExp.list("property", _s("Value"), _s(value), SExp.list("at", _n(0), _n(2), _n(angle)), SExp.list("layer", _s("F.Fab"))),
        *items,
    )  # fmt: skip


def net(pad_node: SExp, n=1, name="GND") -> SExp:
    pad_node.append(SExp.list("net", _n(n), _s(name)))
    pad_node.append(SExp.list("pinfunction", _s("A")))
    return pad_node


def setup(tmp_path: Path, library: list[SExp], placed: list[SExp], name="FP") -> tuple[Path, Path]:
    pretty = tmp_path / "fp" / "Test.pretty"
    pretty.mkdir(parents=True, exist_ok=True)
    write_layer.save(lib_fp(*library, name=name), pretty / f"{name}.kicad_mod")
    board = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=40.0, height=30.0, title="b"), board)
    root = write_layer.load(board)
    for fp in placed:
        root.append(fp)
    write_layer.save(root, board)
    return board, tmp_path / "fp"


def run(tmp_path: Path, library: list[SExp], placed: list[SExp], references="*", name="FP") -> dict:
    board, libdir = setup(tmp_path, library, placed, name)
    return fld.compare_board(board, references, [libdir])


def only(result: dict) -> dict:
    assert len(result["footprints"]) == 1, result
    return result["footprints"][0]


# --------------------------------------------------------------------------- what is not a difference


@pytest.mark.parametrize("angle", [0.0, 90.0, 270.0, 37.5])
def test_a_rotated_copy_with_board_absolute_pad_angles_is_no_difference(tmp_path: Path, angle: float) -> None:
    """Pad and text angles are board-absolute on the board: the footprint's own angle is taken away first."""
    library = [pad("1", at=(-1, 0), angle=0), pad("2", at=(1, 0), angle=90), user_text("K", (0, 1), 0), line((-2, -1), (2, -1)), point((0.5, 1.5))]
    px, py = _board_point(0.5, 1.5, (20.0, 15.0), angle)
    placed = board_fp(
        net(pad("1", at=(-1, 0), angle=angle)), net(pad("2", at=(1, 0), angle=(90 + angle) % 360), 2, "VCC"),
        user_text("K", (0, 1), angle), line((-2, -1), (2, -1)), SExp.list("point", SExp.list("at", _n(px), _n(py)), SExp.list("size", _n(1)), SExp.list("layer", _s("F.Fab"))),
        angle=angle,
    )  # fmt: skip
    result = run(tmp_path, library, [placed])
    assert result["status"] == "none_found" and result["identical"] == ["R1"] and result["footprints"] == []


def _board_point(x: float, y: float, pos: tuple[float, float], angle: float) -> tuple[float, float]:
    import math

    a = math.radians(angle)
    return pos[0] + x * math.cos(a) + y * math.sin(a), pos[1] - x * math.sin(a) + y * math.cos(a)


def test_position_nets_fields_uuid_and_locked_state_are_not_differences(tmp_path: Path) -> None:
    library = [pad("1"), line((0, 2), (1, 2))]
    placed = board_fp(net(pad("1")), line((0, 2), (1, 2)), SExp.list("locked", _sym("yes")), at=(3.3, 4.4), value="100k", ref="R99")
    assert run(tmp_path, library, [placed])["status"] == "none_found"


# --------------------------------------------------------------------------- the peer's case


def test_pads_the_board_lacks_are_listed_with_their_place_and_drill(tmp_path: Path) -> None:
    """A library version with thermal vias, a board copy without: DRC says lib_footprint_mismatch, this says which pads."""
    vias = [via_pad("29", (dx, dy)) for dx in (-1.0, 0.0, 1.0) for dy in (-1.0, 1.0)]
    library = [pad("29", at=(0, 0), size=(4, 4)), *vias]
    result = run(tmp_path, library, [board_fp(net(pad("29", at=(0, 0), size=(4, 4), angle=90.0)), angle=90.0)])
    row = only(result)
    assert result["status"] == "differences" and row["status"] == "different"
    missing = row["differences"]["pads"]["missing_on_board"]
    assert len(missing) == 6 and row["summary"]["pads_missing_on_board"] == 6
    assert {m["number"] for m in missing} == {"29"} and all("(drill 0.3)" in m["drill"] for m in missing)
    assert "(at -1 -1 0)" in {m["at"] for m in missing}
    assert "extra_on_board" not in row["differences"]["pads"] and "changed" not in row["differences"]["pads"]


def test_extra_and_changed_pads_are_named(tmp_path: Path) -> None:
    library = [pad("1", size=(1, 1)), pad("2", at=(2, 0), size=(1, 1), layers=("F.Cu", "F.Paste", "F.Mask"))]
    placed = board_fp(pad("1", size=(1.2, 1)), pad("2", at=(2, 0), size=(1, 1), layers=("F.Mask", "F.Paste", "F.Cu")), pad("3", at=(4, 0)))
    pads = only(run(tmp_path, library, [placed]))["differences"]["pads"]
    assert [c["number"] for c in pads["changed"]] == ["1"]
    assert pads["changed"][0]["changes"] == [{"property": "size", "library": "(size 1 1)", "board": "(size 1.2 1)"}]
    assert [p["number"] for p in pads["extra_on_board"]] == ["3"] and "missing_on_board" not in pads


def test_a_pad_moved_in_the_footprint_frame_is_changed_even_when_the_footprint_is_rotated(tmp_path: Path) -> None:
    library = [pad("1", at=(1, 0), angle=0)]
    placed = board_fp(pad("1", at=(1.5, 0), angle=90.0), angle=90.0)
    changed = only(run(tmp_path, library, [placed]))["differences"]["pads"]["changed"]
    assert [c["property"] for c in changed[0]["changes"]] == ["at"]
    assert changed[0]["board"]["at"] == "(at 1.5 0 0)"


def test_a_pad_turned_in_the_footprint_is_changed(tmp_path: Path) -> None:
    changed = only(run(tmp_path, [pad("1", angle=0)], [board_fp(pad("1", angle=180.0), angle=90.0)]))["differences"]["pads"]["changed"]
    assert changed[0]["board"]["at"] == "(at 0 0 90)" and changed[0]["library"]["at"] == "(at 0 0 0)"


def test_graphics_attributes_and_settings(tmp_path: Path) -> None:
    descr = SExp.list("descr", _s("old text"))
    library = [pad("1"), line((0, 0), (1, 0)), line((0, 1), (1, 1)), attr("smd"), descr, user_text("K", (0, 1))]
    placed = board_fp(
        pad("1", angle=90.0), line((0, 0), (1, 0)), line((0, 5), (1, 5)), attr("smd", "dnp"), SExp.list("descr", _s("new text")), user_text("K", (0, 1), 90.0), angle=90.0
    )  # fmt: skip
    diffs = only(run(tmp_path, library, [placed]))["differences"]
    assert diffs["graphics"]["missing_on_board"] == ["(fp_line (start 0 1) (end 1 1) (stroke (width 0.12) (type solid)) (layer F.SilkS))"]
    assert diffs["graphics"]["extra_on_board"] == ["(fp_line (start 0 5) (end 1 5) (stroke (width 0.12) (type solid)) (layer F.SilkS))"]
    assert diffs["attributes"] == {"only_in_library": [], "only_on_board": ["dnp"], "per_instance_flags": ["dnp"]}
    assert diffs["settings"] == [{"property": "descr", "library": ["(descr old text)"], "board": ["(descr new text)"]}]
    assert "pads" not in diffs  # the turned text (absolute 90 on a 90 degree footprint) is the library's 0: no difference


def test_a_footprint_point_is_compared_in_the_footprint_frame(tmp_path: Path) -> None:
    library = [pad("1"), point((1.0, 2.0))]
    wrong = board_fp(pad("1"), point((1.0, 2.0)), at=(20.0, 15.0))  # still the library's coordinates: not placed in the frame
    diffs = only(run(tmp_path, library, [wrong]))["differences"]
    assert len(diffs["graphics"]["missing_on_board"]) == 1 and len(diffs["graphics"]["extra_on_board"]) == 1


def test_the_default_explicit_jumper_setting_is_not_a_difference(tmp_path: Path) -> None:
    placed = board_fp(pad("1"), SExp.list("duplicate_pad_numbers_are_jumpers", _sym("no")))
    assert run(tmp_path, [pad("1")], [placed])["status"] == "none_found"
    placed = board_fp(pad("1"), SExp.list("duplicate_pad_numbers_are_jumpers", _sym("yes")))
    assert run(tmp_path / "again", [pad("1")], [placed])["status"] == "differences"


# --------------------------------------------------------------------------- never "no difference" for what was not compared


def test_an_unknown_library_nickname_and_a_missing_footprint_are_unresolved_not_identical(tmp_path: Path) -> None:
    result = run(tmp_path, [pad("1")], [board_fp(pad("1"), name="Nowhere:FP", ref="R1"), board_fp(pad("1"), name="Test:Nope", ref="R2"), board_fp(pad("1"), name="Bare", ref="R3")])
    rows = {r["reference"]: r for r in result["footprints"]}
    assert {r["status"] for r in rows.values()} == {"unresolved"} and len(rows) == 3
    assert result["status"] == "incomplete" and result["identical"] == [] and result["unresolved_or_incomplete_count"] == 3
    assert rows["R2"]["reason"] and rows["R3"]["reason"]


def test_an_unreadable_library_file_is_unresolved(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path, [pad("1")], [board_fp(pad("1"))])
    faults.rewrite_bytes(libdir / "Test.pretty" / "FP.kicad_mod", lambda data: data[:30])
    result = fld.compare_board(board, "*", [libdir])
    assert result["status"] == "incomplete" and only(result)["status"] == "unresolved"


def test_a_back_side_copy_is_incomplete(tmp_path: Path) -> None:
    result = run(tmp_path, [pad("1")], [board_fp(pad("1", layers=("B.Cu", "B.Mask")), layer="B.Cu")])
    assert result["status"] == "incomplete" and only(result)["status"] == "incomplete" and "back-side" in only(result)["reason"]


def test_a_token_that_is_not_compared_is_refused_not_ignored() -> None:
    """KiCad rejects an unknown token in a saved board, so this one is a tree comparison."""
    placed = board_fp(pad("1"), SExp.list("brand_new_token", _n(1)), at=(1.0, 2.0))
    with pytest.raises(fld.DiffError, match="brand_new_token"):
        fld.compare_footprint(lib_fp(pad("1")), placed)
    with pytest.raises(fld.DiffError, match="brand_new_token"):  # on the library side too
        fld.compare_footprint(lib_fp(pad("1"), SExp.list("brand_new_token", _n(1))), board_fp(pad("1")))


def test_a_complete_listing_keeps_gaps_beside_differences(tmp_path: Path) -> None:
    result = run(tmp_path, [pad("1")], [board_fp(pad("1", size=(2, 2)), ref="R1"), board_fp(pad("1"), name="Nowhere:FP", ref="R2"), board_fp(pad("1"), ref="R3")])
    assert result["status"] == "incomplete"
    assert (result["different_count"], result["unresolved_or_incomplete_count"], result["identical_count"], result["checked"]) == (1, 1, 1, 3)
    assert result["identical"] == ["R3"]


# --------------------------------------------------------------------------- selection, tool, read-only


def test_references_select_by_pattern_and_nothing_matched_is_nothing_checked(tmp_path: Path) -> None:
    placed = [board_fp(pad("1", size=(2, 2)), ref="C1"), board_fp(pad("1"), ref="R1"), board_fp(pad("1", size=(2, 2)), ref="R2")]
    board, libdir = setup(tmp_path, [pad("1")], placed)
    assert [r["reference"] for r in fld.compare_board(board, "R*", [libdir])["footprints"]] == ["R2"]
    assert fld.compare_board(board, "R*", [libdir])["checked"] == 2
    assert fld.compare_board(board, "C1, R2", [libdir])["different_count"] == 2
    none = fld.compare_board(board, "Z*", [libdir])
    assert none["status"] == "nothing_checked" and none["checked"] == 0
    assert fld.compare_board(board, " , ", [libdir])["status"] == "incomplete"


def test_a_missing_or_wrong_board_is_incomplete(tmp_path: Path) -> None:
    assert fld.compare_board(tmp_path / "no.kicad_pcb")["status"] == "incomplete"
    (tmp_path / "x.txt").write_text("x")
    assert fld.compare_board(tmp_path / "x.txt")["status"] == "incomplete"


def test_the_board_and_the_library_are_not_changed(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path, [pad("1"), via_pad("2", (1, 1))], [board_fp(pad("1", size=(2, 2)))])
    lib = libdir / "Test.pretty" / "FP.kicad_mod"
    before = (board.read_bytes(), lib.read_bytes())
    assert fld.compare_board(board, "*", [libdir])["status"] == "differences"
    assert (board.read_bytes(), lib.read_bytes()) == before


def tool():
    mcp = MCPServer("test")
    library_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["compare_footprints_to_library"]  # type: ignore[attr-defined]


def test_the_tool_resolves_through_the_project_fp_lib_table(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path, [pad("1")], [board_fp(pad("1", size=(2, 2)))])
    result = tool()(str(board), "R1")
    assert result["status"] == "incomplete" and only(result)["status"] == "unresolved"  # no table, no installed library with that nickname
    (tmp_path / "fp-lib-table").write_text(f'(fp_lib_table (version 7) (lib (name "Test")(type "KiCad")(uri "{(libdir / "Test.pretty").as_posix()}")(options "")(descr "")))\n', encoding="utf-8")
    result = tool()(str(board), "R1")
    assert result["status"] == "differences" and only(result)["library_source"] == "project"


def test_the_tool_has_no_test_seam_and_says_what_it_does_not_do() -> None:
    mcp = MCPServer("test")
    library_toolset.build(mcp)
    found = {t.name: t for t in mcp._tool_manager.list_tools()}["compare_footprints_to_library"]  # type: ignore[attr-defined]
    assert set(found.parameters["properties"]) == {"pcb_path", "references"}
    text = found.description
    assert "unresolved" in text and "never" in text and "no difference" in text and "writes nothing" in text


def test_the_old_fp_text_reference_and_value_are_fields_not_graphics() -> None:
    def old_text(kind, content):
        return SExp.list("fp_text", _sym(kind), _s(content), SExp.list("at", _n(0), _n(-2)), SExp.list("layer", _s("F.SilkS")))

    lib = lib_fp(pad("1"), old_text("reference", "REF**"), old_text("value", "FP"))
    assert fld.compare_footprint(lib, board_fp(pad("1"), old_text("reference", "R7"), old_text("value", "10k"))) == {}


def test_unlocked_text_is_compared_and_component_classes_are_a_board_fact() -> None:
    """Issue 274 review: unlocked was dropped (a difference read as identical); component_classes is the board's."""
    unlocked = SExp.list("unlocked", _sym("yes"))
    lib_text = user_text("K", (0, 1))
    lib_text.append(unlocked)
    diffs = fld.compare_footprint(lib_fp(pad("1"), lib_text), board_fp(pad("1"), user_text("K", (0, 1))))
    assert len(diffs["graphics"]["missing_on_board"]) == 1 and len(diffs["graphics"]["extra_on_board"]) == 1
    classes = SExp.list("component_classes", SExp.list("class", _s("analog")))
    # a board fact (KiCad writes it from the schematic's class assignment; no library footprint carries it)
    assert fld.compare_footprint(lib_fp(pad("1")), board_fp(pad("1"), classes)) == {}


def legacy_module(*items) -> SExp:
    """An easyeda2kicad-style file: `module` head, no version, `tedit`, fp_text fields, bare `(width ..)`."""
    def text(kind, content, at, layer):
        return SExp.list(
            "fp_text", _sym(kind), _s(content), SExp.list("at", _n(at[0]), _n(at[1])), SExp.list("layer", _s(layer)),
            SExp.list("effects", SExp.list("font", SExp.list("size", _n(1), _n(1)), SExp.list("thickness", _n(0.15)))),
        )  # fmt: skip
    old_line = SExp.list(
        "fp_line", SExp.list("start", _n(-1), _n(-1)), SExp.list("end", _n(1), _n(-1)),
        SExp.list("layer", _s("F.SilkS")), SExp.list("width", _n(0.12)),
    )  # fmt: skip
    return SExp.list(
        "module", _s("FP"), SExp.list("layer", _s("F.Cu")), SExp.list("tedit", _sym("5DC5F6A4")), attr("smd"),
        text("reference", "REF**", (0, -2), "F.SilkS"), text("value", "FP", (0, 2), "F.Fab"),
        text("user", "%R", (0, 0), "F.Fab"), old_line, *items,
    )  # fmt: skip


def test_a_legacy_module_library_file_is_upgraded_and_compared_without_spurious_differences(tmp_path: Path) -> None:
    # Issue 460 item 14: easyeda2kicad writes the pre-v6 form; KiCad's own `fp upgrade` normalises it.
    placed = board_fp(attr("smd"), user_text("${REFERENCE}", (0, 0)), line((-1, -1), (1, -1)), pad("1"), value="FP")
    board, libdir = setup(tmp_path, [pad("1")], [placed])
    faults.write_unchecked(legacy_module(pad("1")), libdir / "Test.pretty" / "FP.kicad_mod")
    before = (libdir / "Test.pretty" / "FP.kicad_mod").read_bytes()
    result = fld.compare_board(board, "*", [libdir])
    assert result["status"] == "none_found", result
    assert (libdir / "Test.pretty" / "FP.kicad_mod").read_bytes() == before  # the library file is never written


def test_a_legacy_file_kicad_cannot_upgrade_is_unresolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board, libdir = setup(tmp_path, [pad("1")], [board_fp(pad("1"))])
    faults.write_unchecked(legacy_module(pad("1")), libdir / "Test.pretty" / "FP.kicad_mod")

    def failing(pretty, timeout=None):
        raise fld.kicad_cli.KicadCliError("kicad-cli fp upgrade exited 3")

    monkeypatch.setattr(fld.kicad_cli, "upgrade_footprint_library", failing)
    result = fld.compare_board(board, "*", [libdir])
    row = only(result)
    assert result["status"] == "incomplete" and row["status"] == "unresolved" and "upgrade" in row["reason"], row

def test_a_library_file_that_is_no_footprint_is_still_refused(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path, [pad("1")], [board_fp(pad("1"))])
    faults.rewrite_bytes(libdir / "Test.pretty" / "FP.kicad_mod", lambda data: data.replace(b"(footprint", b"(kicad_symbol_lib", 1))
    row = only(fld.compare_board(board, "*", [libdir]))
    assert row["status"] == "unresolved" and "not a footprint file" in row["reason"]


def test_a_footprint_file_at_an_older_version_is_upgraded_before_the_compare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board, libdir = setup(tmp_path, [pad("1")], [board_fp(pad("1"))])
    old = SExp.list("footprint", _s("FP"), SExp.list("version", _n(20221018)), SExp.list("layer", _s("F.Cu")), pad("1"))
    write_layer.save(old, libdir / "Test.pretty" / "FP.kicad_mod")
    calls = []
    real = fld.kicad_cli.upgrade_footprint_library
    monkeypatch.setattr(fld.kicad_cli, "upgrade_footprint_library", lambda pretty, timeout=None: (calls.append(pretty), real(pretty, timeout))[1])
    assert fld.compare_board(board, "*", [libdir])["status"] == "none_found"
    assert len(calls) == 1
