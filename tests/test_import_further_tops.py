"""Issue 840: schematic import, orphan removal and connector pin labels on a project with a further top-level sheet.

kicad-cli 10.0.9 gives a part on any top-level sheet the sheet tstamps ``/`` (no top-sheet uuid) and the sheet name
``/<top file name>/``. KiCad's parity check ignores a footprint's path and sheet name, so the values are compared with
kicad-cli's netlist here and a clean parity is only the second condition. Graded with real kicad-cli.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import connector_pin_labels as cpl
from boardproof import kicad_cli, sheet_authoring, write_layer
from boardproof import orphan_footprints as orphans
from boardproof import schematic_import as si
from boardproof.toolsets import project as project_toolset
from tests._fixture_copy import copy_fixture
from tests.rename_fixture import tools as make_tools
from tests.test_census_whole import _give_top_a_child, _name_tops, _top_missing, _top_unloadable

RES = "Resistor_SMD:R_0603_1608Metric"
HEADER = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _ok(result: dict) -> dict:
    assert result["status"] == "ok", result
    return result


def _new(folder: Path, name: str) -> Path:
    made = project_toolset._project_create(str(folder), name)
    assert made["status"] == "created", made
    return Path(made["schematic_path"])


def _add(tools: dict, sheet: Path, ref: str, y: float = 50.8, lib_id: str = "Device:R", footprint: str = RES) -> None:
    _ok(tools["add_symbols"](str(sheet), [{"lib_id": lib_id, "x": 50.8, "y": y, "ref": ref, "value": "1k", "footprint": footprint}]))


def _connector(tools: dict, sheet: Path, ref: str) -> None:
    """A two-pin header with pin 1 on the global label SIG and pin 2 on RET."""
    _add(tools, sheet, ref, y=101.6, lib_id="Connector_Generic:Conn_01x02", footprint=HEADER)
    pins = tools["get_symbol_pins"](str(sheet), [ref], compact=True)["pins"]
    _ok(tools["add_labels"](str(sheet), [
        {"kind": "global", "text": text, "x": p["x"], "y": p["y"], "snap": False, "stub": False}
        for text, p in zip(("SIG", "RET"), sorted(pins, key=lambda p: p["number"]), strict=True)]))


def _two_tops(folder: Path) -> Path:
    """demo.kicad_sch holds R800; top2.kicad_sch, a further top-level sheet, holds R900 and the connector J9."""
    tools = make_tools()
    root, other = _new(folder / "proj", "demo"), _new(folder / "other", "other")
    _add(tools, root, "R800")
    _add(tools, other, "R900")
    _connector(tools, other, "J9")
    shutil.copyfile(other, root.parent / "top2.kicad_sch")
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")
    return root


def _shared_child(folder: Path) -> Path:
    """Both tops use kid.kicad_sch, whose one symbol is R1 below demo and R2 below top2."""
    tools = make_tools()
    root, other = _new(folder / "proj", "demo"), _new(folder / "other", "other")
    for top, name, ref in ((root, "KidA", "R1"), (other, "KidB", "R2")):
        _ok(sheet_authoring.create_sheets(str(top), [{"file": "kid.kicad_sch"}]))
        kid = top.parent / "kid.kicad_sch"
        _add(tools, kid, ref)
        _ok(tools["add_labels"](str(kid), [{"kind": "hier", "text": "A", "x": 101.6, "y": 50.8, "stub": False}]))
        pin = [{"name": "A", "direction": "input"}]
        _ok(sheet_authoring.add_sheet_symbols(str(top), [{"file": "kid.kicad_sch", "name": name, "x": 101.6, "y": 101.6, "pins": pin}]))

    def project_of(sheet):
        symbol = sheet.find_children("symbol")[0]
        return symbol.find_children("instances")[0].find_children("project")[0]

    # the one child file needs the second use's instance entry, as KiCad writes it
    mine = write_layer.load(root.parent / "kid.kicad_sch")
    project_of(mine).append(project_of(write_layer.load(other.parent / "kid.kicad_sch")).find_children("path")[0])
    write_layer.save(mine, root.parent / "kid.kicad_sch")
    shutil.copyfile(other, root.parent / "top2.kicad_sch")
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")
    return root


@pytest.fixture(scope="module")
def templates(tmp_path_factory) -> dict[str, Path]:
    return {name: build(tmp_path_factory.mktemp(name)).parent for name, build in (("two", _two_tops), ("shared", _shared_child))}


def _copy(templates: dict, name: str, tmp_path: Path) -> Path:
    copy_fixture(templates[name], tmp_path / "proj")
    return tmp_path / "proj" / "demo.kicad_sch"


@pytest.fixture
def two(templates, tmp_path) -> Path:
    return _copy(templates, "two", tmp_path)


def _import(sch: Path) -> Path:
    pcb = sch.with_suffix(".kicad_pcb")
    proposal = si.propose_schematic_import(pcb, sch)
    assert proposal["status"] == "proposed", proposal
    done = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert done["status"] == "imported", done
    return Path(done["output_pcb"])


def _sheet_values(pcb: Path) -> dict[str, tuple[str, str, str]]:
    out = {}
    for fp in write_layer.load(pcb).find_children("footprint"):
        out[si._reference_of(fp)] = tuple(fp.find(key).get_string(0) for key in ("path", "sheetname", "sheetfile"))
    return out


def _netlist_values(sch: Path, tmp_path: Path) -> dict[str, tuple[str, str, str]]:
    """What kicad-cli's netlist says of each part, which is what KiCad's own update writes."""
    out = tmp_path / "oracle.net"
    subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(out), str(sch)],
                   check=True, capture_output=True, cwd=sch.parent, timeout=120)
    found = {}
    for comp in re.split(r"\(comp\s", out.read_text(encoding="utf-8"))[1:]:
        ref = re.search(r'\(ref "([^"]*)"\)', comp).group(1)
        names, ids = re.search(r'\(sheetpath\s*\(names "([^"]*)"\)\s*\(tstamps "([^"]*)"\)', comp).groups()
        own = re.findall(r'\(tstamps "([^"]*)"', comp)[-1]
        sheetfile = re.search(r'\(name "Sheetfile"\)\s*\(value "([^"]*)"\)', comp).group(1)
        found[ref] = ("".join(f"/{i}" for i in f"{ids}/{own}".split("/") if i), names, sheetfile)
    return found


def _parity(pcb: Path) -> list:
    return kicad_cli.run_drc(pcb, schematic_parity=True)["schematic_parity"]


@pytest.mark.parametrize("shape, refs", [("two", {"R800", "R900", "J9"}), ("shared", {"R1", "R2"})])
def test_the_import_links_each_footprint_as_kicads_netlist_does(templates, tmp_path, shape, refs):
    sch = _copy(templates, shape, tmp_path)
    out = _import(sch)
    values = _sheet_values(out)
    assert set(values) == refs and values == _netlist_values(sch, tmp_path)
    assert len({path for path, _, _ in values.values()}) == len(refs)
    assert _parity(out) == []
    again = si.propose_schematic_import(out, out.with_suffix(".kicad_sch"))
    assert again["status"] == "proposed" and again["sheet_changes_count"] == 0, again


def _with_orphan(pcb: Path, ref: str = "R999") -> None:
    """A further footprint without copper and without a symbol."""
    root = write_layer.load(pcb)
    copy_of = write_layer.load(pcb).find_children("footprint")[0]
    copy_of.find_children("property")[0].set_value(1, ref)
    copy_of.find_children("uuid")[0].set_value(0, f"00000000-0000-4000-8000-000000000{ref[1:]}")
    copy_of.find_children("path")[0].set_value(0, f"/00000000-0000-4000-9000-000000000{ref[1:]}")
    root.append(copy_of)
    write_layer.save(root, pcb)


def test_a_part_with_units_on_two_top_sheets_is_imported(tmp_path):
    """Both tops have the sheet tstamps ``/``, so kicad-cli lists one unit's uuid and the other is proven by its pins."""
    tools = make_tools()
    root, other = _new(tmp_path / "proj", "demo"), _new(tmp_path / "other", "other")
    for sheet, unit in ((root, 1), (other, 2)):
        _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Amplifier_Operational:LM358", "x": 50.8, "y": 50.8 * unit, "ref": "U1",
                                               "value": "LM358", "unit": unit, "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"}]))
    shutil.copyfile(other, root.parent / "top2.kicad_sch")
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")
    out = _import(root)
    assert _sheet_values(out) == _netlist_values(root, tmp_path) and _parity(out) == []


def test_the_orphan_removal_takes_the_orphan_and_no_part_of_a_further_top(two, tmp_path):
    out = _import(two)
    _with_orphan(out)
    proposal = orphans.propose_orphan_footprint_removal(out)
    assert proposal["status"] == "proposed" and proposal["orphans_removed"] == ["R999"] and not proposal["orphans_kept"], proposal
    done = orphans.confirm_orphan_footprint_removal(out, proposal["revision_token"])
    assert done["status"] == "removed", done
    assert set(_sheet_values(Path(done["output_pcb"]))) == {"R800", "R900", "J9"}


def _with_outline(pcb: Path) -> None:
    """Room for silkscreen text: without an outline no label finds a place."""
    root = write_layer.load(pcb)
    root.append(parse_string('(gr_rect (start -100 -100) (end 300 300) (stroke (width 0.1) (type solid)) (fill no)'
                             ' (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000000ed"))'))
    write_layer.save(root, pcb)


def test_the_labels_of_a_connector_on_a_further_top_are_written(two):
    out = _import(two)
    _with_outline(out)
    proposal = cpl.propose_connector_pin_labels(out, refs=["J9"])
    assert proposal["status"] == "proposed", proposal
    assert sorted(row["text"] for row in proposal["labels"]) == ["RET", "SIG"]
    done = cpl.confirm_connector_pin_labels(out, proposal["revision_token"])
    assert done["status"] == "applied", done


def test_a_further_top_changed_after_the_proposal_refuses_the_confirm(two):
    pcb = two.with_suffix(".kicad_pcb")
    proposal = si.propose_schematic_import(pcb, two)
    assert proposal["status"] == "proposed", proposal
    top = two.parent / "top2.kicad_sch"
    sheet = write_layer.load(top)
    sheet.find_children("symbol")[0].find_children("property")[1].set_value(1, "2k2")  # R900's value
    write_layer.save(sheet, top)
    done = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert done["status"] != "imported" and not (two.parent.parent / "proj_imported").exists(), done


def _same_reference(root: Path) -> None:
    """R800 is renamed to R900, which top2 holds."""
    sheet = write_layer.load(root)
    symbol = sheet.find_children("symbol")[0]
    symbol.find_children("property")[0].set_value(1, "R900")
    symbol.find_children("instances")[0].find_children("project")[0].find_children("path")[0].find_children("reference")[0].set_value(0, "R900")
    write_layer.save(sheet, root)


def _copied_top(root: Path) -> None:
    """top2 is a copy of the root's file with another reference: its parts get the same footprint path."""
    top = root.parent / "top2.kicad_sch"
    sheet = write_layer.load(root)
    symbol = sheet.find_children("symbol")[0]
    old = sheet.find_children("uuid")[0].get_string(0)
    new = "00000000-0000-4000-8000-0000000000aa"
    sheet.find_children("uuid")[0].set_value(0, new)
    path = symbol.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    assert path.get_string(0) == f"/{old}"
    path.set_value(0, f"/{new}")
    path.find_children("reference")[0].set_value(0, "R801")
    symbol.find_children("property")[0].set_value(1, "R801")
    write_layer.save(sheet, top)
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")


def _child_unloadable(root: Path) -> None:
    _top_unloadable(_give_top_a_child(root.parent / "top2.kicad_sch"))


def _root_not_named(root: Path) -> None:
    _name_tops(root, "top2.kicad_sch")


def _named_with_a_folder(root: Path) -> None:
    _name_tops(root, "demo.kicad_sch", "sub/top2.kicad_sch")


BROKEN = {
    "same reference": (_same_reference, "R900"),
    "same footprint path": (_copied_top, "same footprint path"),
    "missing": (lambda root: _top_missing(root.parent / "top2.kicad_sch"), "top2.kicad_sch"),
    "unloadable": (lambda root: _top_unloadable(root.parent / "top2.kicad_sch"), "top2.kicad_sch"),
    "child unloadable": (_child_unloadable, "below.kicad_sch"),
    "root not named": (_root_not_named, "does not name demo.kicad_sch"),
    "named with a folder": (_named_with_a_folder, "sub/top2.kicad_sch"),
}


@pytest.fixture(scope="module")
def imported(templates, tmp_path_factory) -> Path:
    """The two-tops project imported, with the orphan R999 on its board."""
    out = _import(_copy(templates, "two", tmp_path_factory.mktemp("imported")))
    _with_orphan(out)
    return out.parent


@pytest.mark.parametrize("shape", sorted(BROKEN))
def test_each_broken_shape_blocks_all_three_by_name(imported, tmp_path, shape):
    copy_fixture(imported, tmp_path / "proj")
    sch = tmp_path / "proj" / "demo.kicad_sch"
    pcb = sch.with_suffix(".kicad_pcb")
    break_it, named = BROKEN[shape]
    break_it(sch)
    before = pcb.read_bytes()
    for result in (si.propose_schematic_import(pcb, sch), orphans.propose_orphan_footprint_removal(pcb, sch),
                   cpl.propose_connector_pin_labels(pcb, refs=["J9"], schematic_path=sch)):
        assert result["status"] == "blocked" and not result.get("revision_token") and named in result["reason"], result
        assert "orphans_removed" not in result and "labels" not in result, result
    assert pcb.read_bytes() == before


# --- the orphan removal works on the board's own project, read whole --------------------------------------------------


@pytest.fixture
def board(two) -> Path:
    """The imported two-tops board with the orphan R999."""
    out = _import(two)
    _with_orphan(out)
    return out


def _multi_list(project: Path, *names: str) -> None:
    write_layer.save_project({"meta": {"version": 1}, "schematic": {"top_level_sheets": [
        {"filename": n, "name": n, "uuid": "00000000-0000-0000-0000-000000000000"} for n in names]}}, project)


def _assert_only_the_orphan(pcb: Path, parts: set[str], sch: Path | None = None) -> None:
    proposal = orphans.propose_orphan_footprint_removal(pcb, sch)
    assert proposal["status"] == "proposed" and proposal["orphans_removed"] == ["R999"] and not proposal["orphans_kept"], proposal
    done = orphans.confirm_orphan_footprint_removal(pcb, proposal["revision_token"])
    assert done["status"] == "removed", done
    assert set(_sheet_values(Path(done["output_pcb"]))) == parts


@pytest.mark.parametrize("given", [None, "demo.kicad_sch", "top2.kicad_sch"])
def test_the_whole_project_is_read_whichever_of_its_sheets_is_given(board, given):
    _assert_only_the_orphan(board, {"R800", "R900", "J9"}, given and board.parent / given)


@pytest.mark.parametrize("given", [None, "top2.kicad_sch"])
def test_a_child_below_both_tops_keeps_both_references(templates, tmp_path, given):
    out = _import(_copy(templates, "shared", tmp_path))
    _with_orphan(out)
    _assert_only_the_orphan(out, {"R1", "R2"}, given and out.parent / given)


def test_left_over_project_files_change_nothing(board):
    """A further top with a project of its own that lists several sheets, and an old project file beside the board's."""
    shutil.copyfile(_new(board.parent.parent / "x", "extra"), board.parent / "extra.kicad_sch")
    _multi_list(board.parent / "top2.kicad_pro", "top2.kicad_sch", "extra.kicad_sch")
    _multi_list(board.parent / "demo_old.kicad_pro", "demo.kicad_sch", "gone.kicad_sch")
    _assert_only_the_orphan(board, {"R800", "R900", "J9"}, board.parent / "top2.kicad_sch")


def _refused(pcb: Path, named: str, sch: Path | None = None) -> None:
    before = pcb.read_bytes()
    result = orphans.propose_orphan_footprint_removal(pcb, sch)
    assert result["status"] == "blocked" and not result.get("revision_token") and "orphans_removed" not in result, result
    assert named in result["reason"] and pcb.read_bytes() == before, result


def _as_link(path: Path, target: Path) -> None:
    target.parent.mkdir(exist_ok=True)
    shutil.move(path, target)
    path.symlink_to(target)


def test_a_schematic_of_another_folder_is_refused(board, tmp_path):
    (tmp_path / "linked").mkdir()
    link = tmp_path / "linked" / "demo.kicad_sch"
    link.symlink_to(board.parent / "demo.kicad_sch")
    _refused(board, "demo.kicad_sch, beside demo.kicad_pro", link)
    _refused(board, "not a schematic of this board's project", _new(tmp_path / "elsewhere", "other"))


def test_a_board_of_another_name_is_refused(board):
    other = Path(shutil.copyfile(board, board.parent / "renamed.kicad_pcb"))
    shutil.copyfile(board.parent / "demo.kicad_sch", board.parent / "renamed.kicad_sch")
    _refused(other, "no renamed.kicad_pro")


@pytest.mark.parametrize("linked", [["demo.kicad_pro"], ["demo.kicad_sch"],
                                    ["demo.kicad_sch", "demo.kicad_sch"], ["top2.kicad_sch"]])
def test_a_linked_file_is_refused(board, tmp_path, linked):
    """Also a chain of links (the second entry links the file behind the first link again)."""
    path = board.parent / linked[0]
    for step in range(len(linked)):
        _as_link(path, tmp_path / f"store{step}" / path.name)
        path = tmp_path / f"store{step}" / path.name
    _refused(board, "link")


def test_a_linked_board_is_refused(board, tmp_path):
    _as_link(board, tmp_path / "store" / board.name)
    result = orphans.propose_orphan_footprint_removal(board)
    assert result["status"] == "error" and result["code"] == "linked_board" and not result.get("revision_token"), result


def test_a_linked_sheet_below_a_top_is_refused(templates, tmp_path):
    out = _import(_copy(templates, "shared", tmp_path))
    _as_link(out.parent / "kid.kicad_sch", out.parent / "store" / "kid.kicad_sch")
    _refused(out, "link")


def _spelled(name: str):
    return lambda folder: _multi_list(folder / "demo.kicad_pro", "demo.kicad_sch", name)


@pytest.mark.parametrize("break_it, named", [
    (_spelled("top2.kicad_sch "), "top2.kicad_sch"),
    (_spelled("./top2.kicad_sch"), "./top2.kicad_sch"),
    (_spelled("TOP2.kicad_sch"), "TOP2.kicad_sch"),
    (lambda folder: _multi_list(folder / "demo.kicad_pro", "top2.kicad_sch"), "does not name demo.kicad_sch"),
    (lambda folder: (folder / "top2.kicad_sch").unlink(), "top2.kicad_sch"),
    (lambda folder: write_layer.save_project({"schematic": {"top_level_sheets": 5}}, folder / "demo.kicad_pro"), "demo.kicad_pro"),
    (lambda folder: (folder / "demo.kicad_pro").unlink(), "no demo.kicad_pro"),
])
def test_a_project_that_is_not_read_whole_is_refused(board, break_it, named):
    break_it(board.parent)
    _refused(board, named)


def test_the_confirm_checks_the_project_again(board, tmp_path):
    """The same bytes behind a link: no file has changed, and the confirm still refuses."""
    proposal = orphans.propose_orphan_footprint_removal(board)
    assert proposal["status"] == "proposed", proposal
    _as_link(board.parent / "demo.kicad_pro", tmp_path / "store" / "demo.kicad_pro")
    done = orphans.confirm_orphan_footprint_removal(board, proposal["revision_token"])
    assert done["status"] != "removed" and "link" in done["reason"], done
    assert not (board.parent.parent / "proj_imported_orphans_removed").exists()


def _renumber(sheet_file: Path, old: str, new: str) -> None:
    sheet = write_layer.load(sheet_file)
    for symbol in sheet.find_children("symbol"):
        prop = symbol.find_children("property")[0]
        if prop.get_string(1) == old:
            write_layer.set_string(prop, 1, new)
            entry = symbol.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
            write_layer.set_string(entry.find_children("reference")[0], 0, new)
    write_layer.save(sheet, sheet_file)


@pytest.mark.parametrize("sheet, old", [("demo.kicad_sch", "R800"), ("top2.kicad_sch", "R900")])
def test_a_renumbered_part_is_no_orphan(board, sheet, old):
    """The board still says ``old``; the footprint's path names the symbol, which KiCad's update would rename."""
    _renumber(board.parent / sheet, old, "R850")
    proposal = orphans.propose_orphan_footprint_removal(board)
    assert proposal["status"] == "proposed" and proposal["orphans_removed"] == ["R999"] and not proposal["orphans_kept"], proposal
    assert proposal["renumbered"] == {old: f"{old} is R850 in the schematic: update the board from the schematic"}, proposal
    assert "judged_by_reference_alone" not in proposal and "warning" not in proposal
    done = orphans.confirm_orphan_footprint_removal(board, proposal["revision_token"])
    assert done["status"] == "removed", done
    assert set(_sheet_values(Path(done["output_pcb"]))) == {"R800", "R900", "J9"}


def _footprint(root, ref: str):
    return next(f for f in root.find_children("footprint") if si._reference_of(f) == ref)


@pytest.mark.parametrize("unit_of", ["demo.kicad_sch", "top2.kicad_sch"])
def test_a_renumbered_part_with_units_on_two_tops_is_no_orphan(tmp_path, unit_of):
    """The netlist lists one unit's uuid only; the footprint may name either (the sheets give the other)."""
    tools = make_tools()
    root, other = _new(tmp_path / "proj", "demo"), _new(tmp_path / "other", "other")
    for sheet, unit in ((root, 1), (other, 2)):
        _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Amplifier_Operational:LM358", "x": 50.8, "y": 50.8 * unit, "ref": "U1",
                                               "value": "LM358", "unit": unit, "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"}]))
    shutil.copyfile(other, root.parent / "top2.kicad_sch")
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")
    out = _import(root)
    _with_orphan(out)
    symbol = write_layer.load(out.parent / unit_of).find_children("symbol")[0].find_children("uuid")[0].get_string(0)
    pcb = write_layer.load(out)
    write_layer.set_string(_footprint(pcb, "U1").find("path"), 0, f"/{symbol}")
    write_layer.save(pcb, out)
    for name in ("demo.kicad_sch", "top2.kicad_sch"):
        _renumber(out.parent / name, "U1", "U7")
    proposal = orphans.propose_orphan_footprint_removal(out)
    assert proposal["orphans_removed"] == ["R999"] and "U1 is U7" in proposal["renumbered"]["U1"], proposal
    done = orphans.confirm_orphan_footprint_removal(out, proposal["revision_token"])
    assert done["status"] == "removed" and set(_sheet_values(Path(done["output_pcb"]))) == {"U1"}, done


def test_a_path_that_cannot_be_read_keeps_the_footprint(board):
    root = write_layer.load(board)
    write_layer.set_string(_footprint(root, "R999").find("path"), 0, "/abc")
    write_layer.save(root, board)
    result = orphans.propose_orphan_footprint_removal(board)
    assert result["status"] == "nothing_to_do" and "cannot be read" in result["orphans_kept"]["R999"][0], result


def test_a_number_given_to_another_symbol_is_still_said(board):
    """R800 is R850 now and R900 took the number R800: nothing of it is offered, and the renumbering is told."""
    _renumber(board.parent / "demo.kicad_sch", "R800", "R850")
    _renumber(board.parent / "top2.kicad_sch", "R900", "R800")
    result = orphans.propose_orphan_footprint_removal(board)
    assert result["orphans_removed"] == ["R999"] and set(result["renumbered"]) == {"R800", "R900"}, result
    assert "R800 is R850" in result["renumbered"]["R800"], result


def test_a_copy_of_a_live_footprint_is_said_to_be_one(board):
    root = write_layer.load(board)
    write_layer.set_string(_footprint(root, "R999").find("path"), 0, _footprint(root, "R800").find("path").get_string(0))
    write_layer.save(root, board)
    result = orphans.propose_orphan_footprint_removal(board)
    assert result["status"] == "nothing_to_do" and "R800, which has a footprint of its own" in result["renumbered"]["R999"], result


def test_a_footprint_without_a_path_is_judged_by_its_reference(board):
    root = write_layer.load(board)
    stray = _footprint(root, "R999")
    stray.remove(stray.find("path"))
    write_layer.save(root, board)
    root = write_layer.load(board)
    live = _footprint(root, "R800")
    live.remove(live.find("path"))  # counted too: its reference alone says it is in use
    write_layer.save(root, board)
    proposal = orphans.propose_orphan_footprint_removal(board)
    assert proposal["orphans_removed"] == ["R999"] and proposal["judged_by_reference_alone"] == 2, proposal
    assert proposal["removable_without_path"] == ["R999"], proposal
    assert "renumbered" not in proposal


def test_a_part_drawn_again_under_its_number_is_not_offered(board):
    """The reference exists, the path names no symbol."""
    root = write_layer.load(board)
    write_layer.set_string(_footprint(root, "R800").find("path"), 0, "/00000000-0000-4000-9000-0000000000bb")
    write_layer.save(root, board)
    proposal = orphans.propose_orphan_footprint_removal(board)
    assert proposal["orphans_removed"] == ["R999"] and "renumbered" not in proposal, proposal


def test_most_footprints_without_a_symbol_are_said_first(tmp_path):
    tools = make_tools()
    sch = _new(tmp_path / "proj", "demo")
    _add(tools, sch, "R800")
    out = _import(sch)
    assert "warning" not in orphans.propose_orphan_footprint_removal(out)
    _with_orphan(out)
    _with_orphan(out, "R998")
    result = orphans.propose_orphan_footprint_removal(out)
    assert next(iter(result)) == "warning" and result["warning"].startswith("2 of 3 footprints have no symbol"), result


def test_the_import_of_a_further_top_alone_touches_no_footprint_of_the_others(two):
    """As on main: it lists them and changes nothing of them, also where one shares a net with the top read."""
    out = _import(two)
    root = write_layer.load(out)
    theirs = next(f for f in root.find_children("footprint") if si._reference_of(f) == "R800")
    j9 = next(f for f in root.find_children("footprint") if si._reference_of(f) == "J9")
    for pad, shared in zip(theirs.find_children("pad"), j9.find_children("pad"), strict=True):  # top2's nets, SIG and RET
        net, other = pad.find_children("net")[0], shared.find_children("net")[0]
        write_layer.set_number(net, 0, other.get_int(0))
        write_layer.set_string(net, 1, other.get_string(1))
    write_layer.save(root, out)
    before = write_layer.serialise(theirs)
    top = out.parent / "top2.kicad_sch"
    proposal = si.propose_schematic_import(out, top)
    assert proposal["status"] == "proposed", proposal
    done = si.confirm_schematic_import(out, proposal["revision_token"])
    assert done["status"] == "imported", done
    after = next(f for f in write_layer.load(done["output_pcb"]).find_children("footprint") if si._reference_of(f) == "R800")
    assert write_layer.serialise(after) == before


def test_a_copied_project_file_beside_the_root_changes_nothing(two):
    shutil.copyfile(two.with_suffix(".kicad_pro"), two.parent / "demo_old.kicad_pro")
    assert si.propose_schematic_import(two.with_suffix(".kicad_pcb"), two)["status"] == "proposed"


def test_a_project_with_one_root_is_read_as_before(tmp_path):
    """The joined tree of a plain project is the walk's own, and nothing about further sheets appears."""
    from boardproof import sheet_tree, whole_sheets

    tools = make_tools()
    sch = _new(tmp_path / "proj", "demo")
    _add(tools, sch, "R800")
    tree = sheet_tree.walk(sch)
    project = whole_sheets.read_project(tree)
    assert project.tree is tree and not project.read and not project.not_read
    out = _import(sch)
    assert _sheet_values(out)["R800"][1:] == ("/", "demo.kicad_sch")
    assert _sheet_values(out) == _netlist_values(sch, tmp_path)
