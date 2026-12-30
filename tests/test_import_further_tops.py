"""Issue 840: schematic import, orphan removal and connector pin labels on a project with a further top-level sheet.

kicad-cli 10.0.9 gives a part on any top-level sheet the sheet tstamps ``/`` (no top-sheet uuid) and the sheet name
``/<top file name>/``. KiCad's parity check ignores a footprint's path and sheet name, so the values are compared with
kicad-cli's netlist here and a clean parity is only the second condition. Graded with real kicad-cli.
"""

from __future__ import annotations

import json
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
    copy_of.find_children("uuid")[0].set_value(0, "00000000-0000-4000-8000-000000000999")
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


@pytest.mark.parametrize("own_project", [False, True])
def test_a_further_top_given_as_the_schematic_is_refused(two, own_project):
    """top2 alone reads as a whole project: every part of the root's sheet would be an orphan."""
    out = _import(two)
    _with_orphan(out)
    top = out.parent / "top2.kicad_sch"
    if own_project:  # as KiCad writes one when the sheet is opened on its own
        write_layer.save_project({"meta": {"version": 1}}, top.with_suffix(".kicad_pro"))
    for result in (si.propose_schematic_import(out, top), orphans.propose_orphan_footprint_removal(out, top),
                   cpl.propose_connector_pin_labels(out, refs=["J9"], schematic_path=top)):
        assert result["status"] == "blocked" and not result.get("revision_token") and "demo.kicad_pro" in result["reason"], result
        assert "give demo.kicad_sch" in result["reason"], result


def _unreadable(project: Path) -> None:
    project.write_bytes(b"{")


def _listed_as(name: str):
    def rewrite(project: Path) -> None:
        data = json.loads(project.read_text(encoding="utf-8"))
        data["schematic"]["top_level_sheets"][1]["filename"] = name
        write_layer.save_project(data, project)

    return rewrite


@pytest.mark.parametrize("change", [_unreadable, _listed_as("./top2.kicad_sch"), _listed_as("sub\\top2.kicad_sch"),
                                    _listed_as("TOP2.kicad_sch")])
def test_no_other_spelling_and_no_unreadable_file_lets_a_further_top_pass(two, change):
    out = _import(two)
    top = out.parent / "top2.kicad_sch"
    write_layer.save_project({"meta": {"version": 1}}, top.with_suffix(".kicad_pro"))
    change(out.parent / "demo.kicad_pro")
    result = orphans.propose_orphan_footprint_removal(out, top)
    assert result["status"] == "blocked" and "demo.kicad_pro" in result["reason"] and "top2.kicad_pro" in result["reason"], result


def test_a_schematic_of_another_board_is_said_first(two, tmp_path):
    """No list names the file, so it is read; most footprints having no symbol is said before anything else."""
    out = _import(two)
    other = _new(tmp_path / "elsewhere", "other")
    _add(make_tools(), other, "R800")
    result = orphans.propose_orphan_footprint_removal(out, other)
    assert next(iter(result)) == "warning" and result["warning"].startswith("2 of 3 footprints have no symbol in other.kicad_sch"), result
    assert "warning" not in orphans.propose_orphan_footprint_removal(out)


def test_a_copied_project_file_beside_the_root_changes_nothing(two):
    """A second project file that lists the same sheets must not block the root."""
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
