"""The netlist census of the builder tools holds every sheet below the edited one, or the write is refused (issue 616).

``hw/mid.kicad_sch`` is a sheet of the project ``demo`` and uses ``../shared.kicad_sch`` beside the root sheet. The census of
``mid`` left that child out, so ``add_wires`` reported a join with the child's net as a rename. Graded with real kicad-cli.
"""

from __future__ import annotations

import json
import shutil
import string
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from boardproof import kicad_cli, sheet_authoring, sheet_editing, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests import _kicad_faults
from tests._fixture_copy import copy_fixture
from tests.rename_fixture import tools as make_tools

HARMLESS = {
    "add_symbols": [{"lib_id": "Device:R", "x": 152.4, "y": 152.4, "ref": "R9038", "value": "1k"}],
    "add_wires": [{"p1": [12.7, 12.7], "p2": [17.78, 12.7], "route": "direct"}],
    "add_junctions": [[12.7, 12.7]],
    "add_labels": [{"kind": "label", "text": "T38", "x": 12.7, "y": 12.7}],
}


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    return make_tools()


def _ok(result: dict) -> dict:
    assert result["status"] == "ok", result
    return result


def _pins(tools: dict, sheet: Path, ref: str) -> list[tuple[float, float]]:
    pins = tools["get_symbol_pins"](str(sheet), [ref], compact=True)["pins"]
    return [(p["x"], p["y"]) for p in sorted(pins, key=lambda p: p["number"])]


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return _project(tmp_path_factory.mktemp("template"), make_tools()).parent.parent


@pytest.fixture
def mid(template, tmp_path) -> Path:
    """``_project`` with the child above mid's folder."""
    copy_fixture(template, tmp_path / "proj")
    return tmp_path / "proj" / "hw" / "mid.kicad_sch"


def _project(tmp_path: Path, tools: dict, child: str = "../shared.kicad_sch") -> Path:
    """demo.kicad_sch uses hw/mid.kicad_sch (R3), which uses ``child`` (R1, pin 1 on the sheet pin A); returns mid."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    assert made["status"] == "created", made
    root = Path(made["schematic_path"])
    (root.parent / "hw").mkdir()
    mid, below = root.parent / "hw" / "mid.kicad_sch", (root.parent / "hw" / child).resolve()
    _ok(sheet_authoring.create_sheets(str(root), [{"file": "hw/mid.kicad_sch"}, {"file": below.relative_to(root.parent.resolve()).as_posix()}]))
    for sheet, ref in ((below, "R1"), (mid, "R3")):
        _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": ref, "value": "1k"}]))
    x, y = _pins(tools, below, "R1")[0]
    _ok(tools["add_labels"](str(below), [{"kind": "hier", "text": "A", "x": x, "y": y, "snap": False, "stub": False}]))
    pin = [{"name": "M", "direction": "input"}]
    _ok(sheet_authoring.add_sheet_symbols(str(root), [{"file": "hw/mid.kicad_sch", "name": "Mid", "x": 101.6, "y": 50.8, "pins": pin}]))
    pin = [{"name": "A", "direction": "input"}]
    _ok(sheet_authoring.add_sheet_symbols(str(mid), [{"file": child, "name": "Below", "x": 101.6, "y": 50.8, "pins": pin}]))
    return mid


def _name_child(sheet: Path, text: str) -> None:
    """Point the sheet symbol of ``sheet`` at ``text``, also at a name the write layer refuses because it finds no file there."""
    root = write_layer.load(sheet)
    (node,) = root.find_children("sheet")
    prop = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
    write_layer.set_string(prop, 1, text)
    try:
        write_layer.save(root, sheet)
    except write_layer.WriteLayerError as exc:
        assert exc.code in ("sub_sheet_missing", "parse_check_failed"), exc
        _kicad_faults.write_unchecked(root, sheet)


def _refer(sheet: Path, reference: str) -> None:
    """Give every symbol of ``sheet`` the reference, in its field and its instance entries."""
    root = write_layer.load(sheet)
    for node in root.find_children("symbol"):
        for prop in node.find_children("property"):
            if prop.get_string(0) == "Reference":
                write_layer.set_string(prop, 1, reference)
        for ref in (r for i in node.find_children("instances") for p in i.find_children("project")
                    for path in p.find_children("path") for r in path.find_children("reference")):
            write_layer.set_string(ref, 0, reference)
    write_layer.save(root, sheet)


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _as_kicad_reads(sheet: Path) -> list[str]:
    """The references kicad-cli itself exports, past our own refusal of a project that is not whole (issue 821)."""
    with kicad_cli.sheets_asked_by_the_caller():
        return [c["ref"] for c in sheet_tree.netlist_components(sheet)]


def _census_refs(sheet: Path) -> list[str]:
    return sorted(schematic_toolset._netlist_census(sheet)["refs"])


def _join(tools: dict, mid: Path, ref: str = "R3", **extra) -> dict:
    """Wire pin 1 of ``ref`` to the child's sheet pin A."""
    (node,) = write_layer.load(mid).find_children("sheet")
    at = node.find_children("pin")[0].find_children("at")[0]
    end = [float(at.children[0].value), float(at.children[1].value)]
    return tools["add_wires"](str(mid), [{"p1": list(_pins(tools, mid, ref)[0]), "p2": end}], **extra)


@pytest.mark.parametrize("child", ["../shared.kicad_sch", "near.kicad_sch", "../lib/side.kicad_sch"])
def test_a_join_with_a_child_is_reported_as_a_join_wherever_the_child_lies(tmp_path, tools, child):
    (tmp_path / "proj" / "lib").mkdir(parents=True)
    mid = _project(tmp_path, tools, child)
    assert _census_refs(mid) == ["R1", "R3"]
    preview = _ok(_join(tools, mid, dry_run=True))
    result = _ok(_join(tools, mid))
    for nets in (preview["nets"], result["nets"]):
        assert "R1.1" in str(nets["merged"]) and "R3.1" in str(nets["merged"]) and not nets["renamed"], nets
    # kicad-cli on the project's own root agrees
    root = mid.parent.parent / "demo.kicad_sch"
    parsed = write_layer.load(kicad_cli.export_netlist(root, tmp_path / "n.net"))
    nets = [{(n.find("ref").get_string(0), n.find("pin").get_string(0)) for n in net.find_children("node")}
            for net in parsed.find_children("nets")[0].find_children("net")]
    assert {("R1", "1"), ("R3", "1")} in nets


def _refused(tools: dict, mid: Path, why: str, only: str | None = None) -> None:
    """Every tool that relies on the census refuses with ``why`` and leaves every file as it was."""
    before = _files(mid.parent.parent)
    for name, specs in HARMLESS.items():
        if only in (None, name):
            result = tools[name](str(mid), specs)
            assert result["ok"] is False and result["status"] == "incomplete" and result["code"] == "sheet_tree_incomplete", (name, result)
            assert why in result["reason"] and "nothing was written" in result["reason"], (name, result)
    assert _files(mid.parent.parent) == before


@pytest.mark.parametrize("tool", sorted(HARMLESS))
def test_the_four_tools_write_beside_a_child_above(mid, tools, tool):
    assert "sheets_without_file" not in _ok(tools[tool](str(mid), HARMLESS[tool]))
    assert set(_census_refs(mid)) == {"R1", "R3"} | ({"R9038"} if tool == "add_symbols" else set())


@pytest.mark.parametrize("tool", sorted(HARMLESS))
def test_a_child_whose_file_does_not_exist_is_accepted_and_named(mid, tools, tool):
    (mid.parent.parent / "shared.kicad_sch").unlink()
    (mid.parent.parent / "demo.kicad_pro").unlink()  # else add_symbols refuses the project's tree: unproven_instance_data
    result = _ok(tools[tool](str(mid), HARMLESS[tool]))
    assert result["sheets_without_file"] == [{"sheet": "Below", "in": "mid.kicad_sch", "file": "../shared.kicad_sch"}]


@pytest.mark.parametrize("name", ["", "../../../../../gone/shared.kicad_sch", "/gone/shared.kicad_sch"])
def test_a_sheet_symbol_without_a_file_is_accepted_and_named(mid, tools, name):
    _name_child(mid, name)
    assert _as_kicad_reads(mid) == ["R3"]
    result = _ok(tools["add_wires"](str(mid), HARMLESS["add_wires"], dry_run=True))
    assert result["sheets_without_file"] == [{"sheet": "Below", "in": "mid.kicad_sch", "file": name}]


def test_a_label_with_a_stub_beside_a_child_without_a_file_is_accepted(mid, tools):
    (mid.parent.parent / "shared.kicad_sch").unlink()
    x, y = _pins(tools, mid, "R3")[0]
    result = _ok(tools["add_labels"](str(mid), [{"kind": "label", "text": "SIG", "x": x, "y": y, "snap": False}]))
    assert len(result["stubs"]) == 1 and result["sheets_without_file"][0]["file"] == "../shared.kicad_sch"


@pytest.mark.parametrize(("name", "why"), [("nonexist/../../shared.kicad_sch", "does not exist, and KiCad reads"),
                                           (" ../shared.kicad_sch", "a blank or a / at an end"), ("../shared.kicad_sch ", "a blank or a / at an end"),
                                           ("~/shared.kicad_sch", "leading ~")])
def test_a_file_kicad_finds_under_a_name_we_do_not_is_not_taken_for_absent(mid, tools, monkeypatch, name, why):
    monkeypatch.setenv("HOME", str(mid.parent.parent))
    _name_child(mid, name)
    assert sorted(_as_kicad_reads(mid)) == ["R1", "R3"]
    _refused(tools, mid, why, "add_wires")


# kicad-cli drops each of these children and exits 0; the write layer parses the last two
@pytest.mark.parametrize("damage", [lambda b: b[: len(b) // 2], lambda b: b"", lambda b: b.replace(b"(paper", b"(foo 1) (paper", 1),
                                    lambda b: b.replace(b'"1k"', b'"1\nk"', 1)], ids=["cut", "empty", "token", "line-break"])
def test_a_child_kicad_does_not_load_refuses_the_write(mid, tools, tmp_path, damage):
    child = mid.parent.parent / "shared.kicad_sch"
    good = child.read_bytes()
    _kicad_faults.rewrite_bytes(child, damage)
    assert child.read_bytes() != good
    assert _as_kicad_reads(mid) == ["R3"]  # what kicad-cli itself does with it
    _refused(tools, mid, "shared.kicad_sch", "add_wires")


@pytest.mark.parametrize("name", ["../x.kicad_sch ", "../x.kicad_sch\t", " d/x.kicad_sch", "~/x.kicad_sch", "../${PROJECTNAME}.kicad_sch", " "])
@pytest.mark.parametrize("there", [True, False])
def test_a_name_kicad_rewrites_refuses_the_write(mid, tools, name, there):
    """With a file of just that name kicad-cli still reads another one or none; without one, it may find another."""
    if there:
        file = mid.parent / name
        file.parent.mkdir(exist_ok=True)
        shutil.copyfile(mid.parent.parent / "shared.kicad_sch", file)
    _name_child(mid, name)
    assert _as_kicad_reads(mid) == ["R3"]
    for tool in HARMLESS if there and name == "~/x.kicad_sch" else ["add_junctions"]:
        _refused(tools, mid, "KiCad may look for another file", tool)


@pytest.mark.parametrize("end", ["/", "//", "/.", "\\"])
def test_a_name_that_ends_in_a_separator_refuses_the_write(mid, tools, end):
    _name_child(mid, "../shared.kicad_sch" + end)
    assert _as_kicad_reads(mid) == ["R3"]
    _refused(tools, mid, "KiCad may look for another file", "add_junctions")


@pytest.mark.parametrize("name", ["a\tb.kicad_sch", "a\u2028b.kicad_sch", "$(X).kicad_sch", "@{1+1}.kicad_sch", "a/..", "."])
def test_a_name_outside_the_measured_form_is_not_taken_as_written(name):
    assert not sheet_tree._read_as_written(name)


@pytest.mark.parametrize("key", ["SheetFile", "sheetfile", "Sheet File", "private"])
def test_a_file_property_we_do_not_read_is_not_a_sheet_without_a_file(mid, tools, key):
    root = write_layer.load(mid)
    (node,) = root.find_children("sheet")
    prop = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
    if key == "private":
        prop.children.insert(0, write_layer.parse_string("(x private)").children[0])
    else:
        write_layer.set_string(prop, 0, key)
    write_layer.save(root, mid)
    assert sorted(_as_kicad_reads(mid)) == ["R1", "R3"]
    for tool in HARMLESS if key == "SheetFile" else ["add_junctions"]:
        if tool == "add_symbols":  # refused before the census, by the project's tree
            assert tools[tool](str(mid), HARMLESS[tool])["code"] == "unproven_instance_data"
        else:
            _refused(tools, mid, "sheet file property", tool)


def test_a_second_file_property_refuses_the_write(mid, tools):
    root = write_layer.load(mid)
    (node,) = root.find_children("sheet")
    prop = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
    other = write_layer.parse_string(write_layer.serialise(prop))
    write_layer.set_string(other, 0, "SheetFile")
    node.children.insert(node.children.index(prop), other)
    write_layer.save(root, mid)
    _refused(tools, mid, "one Sheetfile property", "add_junctions")


def test_a_wire_that_joins_the_two_nets_of_one_pin_number_is_reported(mid, tools):
    """TDA1950 has two pins 14. The wire takes the doubt about U1.14 away, so only the sheet before the write shows it."""
    _ok(tools["add_symbols"](str(mid), [{"lib_id": "Video:TDA1950", "x": 152.4, "y": 152.4, "ref": "U1"}]))
    pins = tools["get_symbol_pins"](str(mid), ["U1"], compact=True)["pins"]
    ends = [[p["x"], p["y"]] for p in pins if p["number"] == "14"]
    assert len(ends) == 2
    nets = _ok(tools["add_wires"](str(mid), [{"p1": ends[0], "p2": ends[1], "route": "direct"}], dry_run=True))["nets"]
    assert nets["changed"] and len(nets["merged"]) == 1 and "U1.14" in str(nets["merged"]), nets


def test_add_symbols_on_a_child_sheet_of_a_project_with_a_missing_file_stays_refused(mid, tools):
    (mid.parent.parent / "shared.kicad_sch").unlink()
    before = _files(mid.parent.parent)
    result = tools["add_symbols"](str(mid), HARMLESS["add_symbols"])
    assert result["ok"] is False and result["code"] == "unproven_instance_data", result
    assert _files(mid.parent.parent) == before
    root = mid.parent.parent / "demo.kicad_sch"
    assert _ok(tools["add_symbols"](str(root), HARMLESS["add_symbols"]))["sheets_without_file"][0]["in"] == "hw/mid.kicad_sch"


def test_kicad_opens_every_name_of_the_accepted_form_as_it_is_written(mid):
    """One sheet symbol per name, each with a part of its own, in one netlist."""
    marks = [c for c in string.punctuation if c not in "/\\"]
    names = [f"{c}d{c}/{c}a{c}b{c}.kicad_sch" for c in marks if c != "~"] + [f"q/{c}a.kicad_sch" for c in marks]
    names += [f"q/{stem}.kicad_sch" for stem in ("a b", " a", "\u00e4", "a\u0308", "\u90e8", "\u00a0a", "a\u2003b", "a.", "$HOME", "{slash}b", "a%20b")] + ["q/x.sch", "q/noext"]
    good = (mid.parent.parent / "shared.kicad_sch").read_bytes()
    root = write_layer.load(mid)
    (first,) = root.find_children("sheet")
    for i, name in enumerate(names):
        assert sheet_tree._read_as_written(name), name
        file = mid.parent / name
        file.parent.mkdir(exist_ok=True)
        shutil.copyfile(mid.parent.parent / "shared.kicad_sch", file)
        _kicad_faults.rewrite_bytes(file, lambda _old, i=i: good.replace(b'"R1"', f'"R{100 + i}"'.encode()))
        node = write_layer.parse_string(write_layer.serialise(first))
        for prop in node.find_children("property"):
            if prop.get_string(0) in ("Sheetfile", "Sheetname"):
                write_layer.set_string(prop, 1, name if prop.get_string(0) == "Sheetfile" else f"S{i}")
        write_layer.set_string(node.find_children("uuid")[0], 0, str(uuid.uuid4()))
        root.children.append(node)
    _kicad_faults.write_unchecked(root, mid)  # save would load each of the files on its own first
    want = {"R1", "R3"} | {f"R{100 + i}" for i in range(len(names))}
    assert {c["ref"] for c in sheet_tree.netlist_components(mid)} == want
    assert set(_census_refs(mid)) == want


def test_a_child_named_by_its_absolute_path_that_kicad_does_not_load_refuses_the_write(mid, tools):
    child = mid.parent.parent / "shared.kicad_sch"
    _name_child(mid, str(child))
    _kicad_faults.rewrite_bytes(child, lambda b: b.replace(b"(paper", b"(foo 1) (paper", 1))
    _refused(tools, mid, "shared.kicad_sch", "add_wires")


def test_a_load_check_that_could_not_run_is_not_called_a_missing_sheet(mid, tools, monkeypatch):
    def fails(*_args, **_kwargs):
        raise write_layer.WriteLayerError("kicad_cli_unavailable", "no kicad-cli")

    monkeypatch.setattr(write_layer, "parse_check", fails)
    before = _files(mid.parent.parent)
    result = tools["add_wires"](str(mid), HARMLESS["add_wires"])
    assert result["status"] == "incomplete" and "kicad_cli_unavailable" in result["reason"] and "code" not in result, result
    assert _files(mid.parent.parent) == before


def test_a_sheet_that_names_itself_refuses_the_write(mid, tools):
    _name_child(mid, "mid.kicad_sch")
    _refused(tools, mid, "cycle", "add_wires")


def test_the_census_reads_the_file_kicad_reads_however_it_is_named(mid):
    """An absolute path, a file link, and a path out of the project and back in: each time kicad-cli's own reading."""
    project = mid.parent.parent
    names = [str(project / "shared.kicad_sch"), "../../proj/shared.kicad_sch", "..\\shared.kicad_sch"]
    try:
        (project / "link.kicad_sch").symlink_to(project / "shared.kicad_sch")
        names.append("../link.kicad_sch")
    except OSError:
        pass
    for name in names:
        _name_child(mid, name)
        assert sorted(_as_kicad_reads(mid)) == ["R1", "R3"], name
        assert _census_refs(mid) == ["R1", "R3"], name


def test_of_two_files_of_one_name_the_census_reads_the_named_one(mid):
    root = write_layer.load(mid.parent.parent / "shared.kicad_sch")
    for node in root.find_children("symbol"):
        for prop in node.find_children("property"):
            if prop.get_string(0) == "Reference":
                write_layer.set_string(prop, 1, "R77")
        node.children = [c for c in node.children if c.is_atom or c.name != "instances"]
    write_layer.save(root, mid.parent / "shared.kicad_sch")
    assert _census_refs(mid) == ["R1", "R3"]
    _name_child(mid, "shared.kicad_sch")
    assert _census_refs(mid) == ["R3", "R77"]


def test_dots_behind_a_folder_link_refuse_the_write(mid, tools):
    """KiCad takes ``hw/..`` for the project folder; the file system takes the folder above the link's target."""
    project = mid.parent.parent
    (project / "deep" / "er").mkdir(parents=True)
    (project / "hw").rename(project / "deep" / "er" / "hw")
    try:
        (project / "hw").symlink_to(project / "deep" / "er" / "hw", target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make links")
    shutil.copyfile(project / "shared.kicad_sch", project / "deep" / "er" / "shared.kicad_sch")
    _refused(tools, mid, "folder link", "add_wires")


def test_more_dots_than_folders_refuse_the_write(mid, tools):
    """From the scratch copy such a path leads elsewhere."""
    shared = mid.parent.parent / "shared.kicad_sch"
    name = "../" * (len(mid.parent.parts) + 3) + shared.relative_to(shared.anchor).as_posix()
    _name_child(mid, name)
    _refused(tools, mid, "climbs above the top folder", "add_wires")


def test_the_stub_proof_reads_the_same_copy(mid, tools, monkeypatch):
    calls: list[Path] = []
    real = sheet_tree.copy_as_kicad_reads
    monkeypatch.setattr(sheet_tree, "copy_as_kicad_reads", lambda sheet, *rest, **named: calls.append(Path(sheet)) or real(sheet, *rest, **named))
    x, y = _pins(tools, mid, "R3")[0]
    result = _ok(tools["add_labels"](str(mid), [{"kind": "label", "text": "SIG", "x": x, "y": y, "snap": False}]))
    assert len(result["stubs"]) == 1
    # the census of the sheet, of the staged one and of the control, and the copy the control is built in
    assert calls == [mid] * 4


def test_a_reference_shared_with_the_child_above_is_told_apart(mid, tools):
    """R1 on mid and R1 in the child: the pins are told apart by the project's netlist, which needs both sheets read."""
    _refer(mid, "R1")
    result = _join(tools, mid, "R1")
    assert result["status"] == "ok" and "nets from the project netlist of demo.kicad_sch" in result["compared"], result
    assert len(result["nets"]["merged"]) == 1, result["nets"]


def test_a_join_with_the_child_above_needs_no_project_around_it(mid, tools):
    """No reference is shared, so the pins need no telling apart; that must be judged from the child's symbols too."""
    (mid.parent.parent / "demo.kicad_pro").unlink()
    nets = _ok(_join(tools, mid))["nets"]
    assert len(nets["merged"]) == 1, nets


def test_a_join_with_an_unannotated_part_of_the_child_above_is_reported(mid, tools):
    """The netlist's nets leave ``R?`` out, so the project's netlist with every pin told apart is needed."""
    _refer(mid.parent.parent / "shared.kicad_sch", "R?")
    nets = _ok(_join(tools, mid))["nets"]
    assert len(nets["merged"]) == 1 and "R3.1" in str(nets["merged"]) and "R?.1" in str(nets["merged"]), nets


@pytest.mark.parametrize("tool", ["check_connectivity", "fix_annotation", "assign_footprints"])
def test_a_child_sheet_with_a_child_above_names_the_root_sheet_to_call(mid, tools, tool):
    root = mid.parent.parent / "demo.kicad_sch"
    args = ({"R3": "Resistor_SMD:R_0402_1005Metric"},) if tool == "assign_footprints" else ()
    before = _files(root.parent)
    result = tools[tool](str(mid), *args)
    assert result["status"] == "incomplete", result
    assert "sheet file outside the project: ../shared.kicad_sch" in result["reason"]
    assert f"mid.kicad_sch is a child sheet: call it on the project's root sheet, {root}" in result["reason"]
    assert _files(root.parent) == before
    assert "outside the project" not in str(tools[tool](str(root), *args))


def test_without_a_project_around_the_reason_claims_no_root(mid, tools):
    (mid.parent.parent / "demo.kicad_pro").unlink()
    reason = tools["check_connectivity"](str(mid))["reason"]
    assert "if mid.kicad_sch is a child sheet, call it on the project's root sheet" in reason and "demo" not in reason


# --- the further top-level sheets the project file names are read too (issue 824) ----------------------------------


@pytest.fixture(scope="module")
def two_tops_template(tmp_path_factory) -> Path:
    """demo.kicad_sch holds R800 and, apart from it, a global label NETX on a wire that a second wire crosses;
    top2.kicad_sch, a further top-level sheet of the project, holds R900 with pin 1 on a global label NETX."""
    tmp, tools = tmp_path_factory.mktemp("tops"), make_tools()
    made = project_toolset._project_create(str(tmp / "proj"), "demo")
    root = Path(made["schematic_path"])
    top = root.parent / "top2.kicad_sch"
    shutil.copyfile(project_toolset._project_create(str(tmp / "empty"), "empty")["schematic_path"], top)
    for sheet, ref in ((root, "R800"), (top, "R900")):
        _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": ref, "value": "1k"}]))
    x, y = _pins(tools, top, "R900")[0]
    _ok(tools["add_labels"](str(top), [{"kind": "global", "text": "NETX", "x": x, "y": y, "snap": False, "stub": False}]))
    _ok(tools["add_labels"](str(root), [{"kind": "global", "text": "NETX", "x": 101.6, "y": 25.4, "snap": False, "stub": False}]))
    x, y = _pins(tools, root, "R800")[0]
    _ok(tools["add_wires"](str(root), [{"p1": [101.6, 25.4], "p2": [101.6, 76.2], "route": "direct"},
                                      {"p1": [x, y], "p2": [127.0, y], "route": "direct"}]))
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")
    return root.parent


@pytest.fixture
def two_tops(two_tops_template, tmp_path) -> Path:
    copy_fixture(two_tops_template, tmp_path / "proj")
    return tmp_path / "proj" / "demo.kicad_sch"


def _name_tops(root: Path, *names: str) -> None:
    """Each entry carries its sheet's own uuid, as KiCad writes it (kicad-cli reads the root's references by it)."""
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    entries = []
    for name in names:
        sheet = root.parent / name
        ident = write_layer.load(sheet).find_children("uuid")[0].get_string(0) if sheet.is_file() else str(uuid.uuid4())
        entries.append({"filename": name, "name": name, "uuid": ident})
    data.setdefault("schematic", {})["top_level_sheets"] = entries
    write_layer.save_project(data, project)


def _onto_netx(tools: dict, root: Path, tool: str) -> list:
    x, y = _pins(tools, root, "R800")[0]
    return {"add_labels": [{"kind": "global", "text": "NETX", "x": x, "y": y, "snap": False, "stub": False}],
            "add_wires": [{"p1": [x, y], "p2": [101.6, 25.4], "route": "direct"}],
            "add_symbols": [{"lib_id": "power:+5V", "x": x, "y": y, "ref": "#PWR900", "value": "NETX"}],
            "add_junctions": [[101.6, y]]}[tool]


@pytest.mark.parametrize("tool", ["add_labels", "add_wires", "add_symbols"])
def test_a_join_with_a_further_top_level_sheet_is_told(two_tops, tools, tool):
    """``add_wires`` ends on the label's wire, the others put the name NETX on R800's pin."""
    result = _ok(tools[tool](str(two_tops), _onto_netx(tools, two_tops, tool)))
    merged = {pin for net in result["nets"]["merged"] for pin in net["pins"]}
    assert {"R800.1", "R900.1"} <= merged, result["nets"]


def test_a_stub_label_is_compared_with_the_whole_project(two_tops, tools):
    x, y = _pins(tools, two_tops, "R800")[0]
    result = _ok(tools["add_labels"](str(two_tops), [{"kind": "global", "text": "NETX", "x": x, "y": y, "snap": False}]))
    assert result["stubs"] and {"R800.1", "R900.1"} <= {p for net in result["nets"]["merged"] for p in net["pins"]}, result


def test_the_census_of_a_junction_write_holds_the_further_top_level_sheet(two_tops, tools, monkeypatch):
    """``add_junctions`` reports no nets; its check compares the two censuses."""
    seen: list[dict] = []
    real = schematic_toolset._netlist_census
    monkeypatch.setattr(schematic_toolset, "_netlist_census", lambda *a: seen.append(real(*a)) or seen[-1])
    _ok(tools["add_junctions"](str(two_tops), _onto_netx(tools, two_tops, "add_junctions")))
    before, after = (census["named_nets"]["NETX"] for census in seen)
    assert before == {("R900", "1")} and after == {("R800", "1"), ("R900", "1")}


def _top_missing(top: Path) -> None:
    top.unlink()


def _top_unloadable(top: Path) -> None:
    _kicad_faults.rewrite_bytes(top, lambda b: b.replace(b"(paper", b"(foo 1) (paper", 1))


def _give_top_a_child(top: Path) -> Path:
    """Put in the place of ``top`` a sheet with a child sheet ``below.kicad_sch``; returns the child. Built as the root of
    another project: the sheet tools take no further top-level sheet as a parent."""
    made = Path(project_toolset._project_create(str(top.parent.parent / "other"), "other")["schematic_path"])
    _ok(sheet_authoring.create_sheets(str(made), [{"file": "below.kicad_sch"}]))
    _ok(make_tools()["add_labels"](str(made.parent / "below.kicad_sch"), [{"kind": "hier", "text": "A", "x": 50.8, "y": 50.8, "stub": False}]))
    pin = [{"name": "A", "direction": "input"}]
    _ok(sheet_authoring.add_sheet_symbols(str(made), [{"file": "below.kicad_sch", "name": "Below", "x": 101.6, "y": 101.6, "pins": pin}]))
    shutil.copyfile(made, top)
    shutil.copyfile(made.parent / "below.kicad_sch", top.parent / "below.kicad_sch")
    _name_tops(top.parent / "demo.kicad_sch", "demo.kicad_sch", top.name)
    return top.parent / "below.kicad_sch"


def _top_child_unloadable(top: Path) -> None:
    _top_unloadable(_give_top_a_child(top))


@pytest.mark.parametrize("broken, named", [(_top_missing, "top2.kicad_sch"), (_top_unloadable, "top2.kicad_sch"),
                                           (_top_child_unloadable, "below.kicad_sch")])
@pytest.mark.parametrize("tool", sorted(HARMLESS))
def test_a_writer_refuses_by_name_a_further_top_level_sheet_it_cannot_read(two_tops, tools, tool, broken, named):
    args = _onto_netx(tools, two_tops, tool)
    broken(two_tops.parent / "top2.kicad_sch")
    before = two_tops.read_bytes()
    result = tools[tool](str(two_tops), args)
    assert result["status"] != "ok" and named in result["reason"], result
    assert two_tops.read_bytes() == before


def test_a_top_level_sheet_named_with_a_folder_refuses_the_write(two_tops, tools):
    _name_tops(two_tops, "demo.kicad_sch", "sub/top2.kicad_sch")
    _refused(tools, two_tops, "sub/top2.kicad_sch", "add_junctions")


def _unannotate(sheet: Path, reference: str) -> None:
    """Make the one symbol ``reference`` of ``sheet`` an unannotated one."""
    _refer_one(sheet, reference, "R?")


def _refer_one(sheet: Path, reference: str, new: str) -> None:
    """Give the one symbol ``reference`` of ``sheet`` the reference ``new``."""
    root = write_layer.load(sheet)
    node = next(n for n in root.find_children("symbol")
                if any(p.get_string(0) == "Reference" and p.get_string(1) == reference for p in n.find_children("property")))
    for prop in node.find_children("property"):
        if prop.get_string(0) == "Reference":
            write_layer.set_string(prop, 1, new)
    for ref in (r for i in node.find_children("instances") for p in i.find_children("project")
                for path in p.find_children("path") for r in path.find_children("reference")):
        write_layer.set_string(ref, 0, new)
    write_layer.save(root, sheet)


# --- pins are told apart across the further top-level sheets too (issue 831) ---------------------------------------

OPEN_PARTS = {"root": ("R801",), "further": ("R900",), "both": ("R801", "R900")}


def _open_parts(root: Path, tools: dict, where: str) -> tuple[str, str]:
    """Add R801 to the root and unannotate the parts of ``where``; returns the names of R800's and R900's pin 1."""
    _ok(tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 76.2, "y": 101.6, "ref": "R801", "value": "1k"}]))
    for ref in OPEN_PARTS[where]:
        _unannotate(root if ref == "R801" else root.parent / "top2.kicad_sch", ref)
    return "R800.1", "R?.1" if "R900" in OPEN_PARTS[where] else "R900.1"


@pytest.mark.parametrize("where", sorted(OPEN_PARTS))
def test_a_join_across_top_level_sheets_is_told_beside_an_unannotated_part(two_tops, tools, where):
    args = _onto_netx(tools, two_tops, "add_wires")
    pins = _open_parts(two_tops, tools, where)
    result = _ok(tools["add_wires"](str(two_tops), args))
    merged = {pin for net in result["nets"]["merged"] for pin in net["pins"]}
    assert set(pins) <= merged, result["nets"]
    assert result["compared"] == "demo.kicad_sch as root; top-level sheets also read: top2.kicad_sch", result


@pytest.mark.parametrize("where", sorted(OPEN_PARTS))
def test_a_split_across_top_level_sheets_is_told_beside_an_unannotated_part(two_tops, tools, where):
    before_wires = {w.find_children("uuid")[0].get_string(0) for w in write_layer.load(two_tops).find_children("wire")}
    _ok(tools["add_wires"](str(two_tops), _onto_netx(tools, two_tops, "add_wires")))
    wire = [w.find_children("uuid")[0].get_string(0) for w in write_layer.load(two_tops).find_children("wire")]
    wire = [u for u in wire if u not in before_wires]
    pins = _open_parts(two_tops, tools, where)
    before = two_tops.read_bytes()
    result = tools["delete_wires"](str(two_tops), [{"uuids": wire}])
    assert result["code"] == "connectivity_changed", result
    split = json.dumps([c for c in result["connectivity"]["changes"]["items"] if c["type"] in ("split", "orphaned")])
    assert all(pin in split for pin in pins), result["connectivity"]
    assert two_tops.read_bytes() == before


@pytest.mark.parametrize("where", sorted(OPEN_PARTS))
def test_a_move_beside_a_further_top_level_sheet_is_not_refused(two_tops, tools, where):
    _open_parts(two_tops, tools, where)
    result = _ok(tools["move_symbols"](str(two_tops), [{"references": ["R?" if "R801" in OPEN_PARTS[where] else "R801"], "offset": [2.54, 0]}]))
    assert result["connectivity"]["changed"] is False, result


def test_a_move_in_an_annotated_project_with_a_further_top_level_sheet_is_not_refused(two_tops, tools):
    result = _ok(tools["move_symbols"](str(two_tops), [{"references": ["R800"], "offset": [2.54, 0]}]))
    assert result["written"] is True, result


def test_a_no_connect_beside_an_unannotated_part_on_a_further_top_level_sheet(two_tops, tools):
    _unannotate(two_tops.parent / "top2.kicad_sch", "R900")
    result = _ok(tools["add_no_connects"](str(two_tops), [{"references": ["R800"], "pins": ["2"]}]))
    assert result["connectivity"]["changed"] is False, result


@pytest.mark.parametrize("tool", ["add_wires", "add_junctions", "move_symbols"])
def test_where_the_further_top_level_sheet_cannot_be_proven_the_write_is_refused_by_its_name(two_tops, tools, tool):
    """A text variable in a label of the further sheet may depend on a reference, so no renamed copy proves anything."""
    top = two_tops.parent / "top2.kicad_sch"
    _ok(tools["add_labels"](str(top), [{"kind": "global", "text": "V_${FOO}", "x": 101.6, "y": 101.6, "snap": False, "stub": False}]))
    args = (_onto_netx(tools, two_tops, tool) if tool != "move_symbols" else [{"references": ["R800"], "offset": [2.54, 0]}])
    _unannotate(top, "R900")
    before = two_tops.read_bytes()
    result = tools[tool](str(two_tops), args)
    assert result.get("code") == "connectivity_unverifiable", result
    assert "on top2.kicad_sch holds a text variable (${FOO})" in result["reason"] and "R?" in result["reason"], result
    assert "give every part a reference of its own first" in result["reason"], result
    assert two_tops.read_bytes() == before


def test_a_reference_shared_with_a_further_top_level_sheet_is_told_apart(two_tops, tools):
    args = _onto_netx(tools, two_tops, "add_wires")
    _refer(two_tops.parent / "top2.kicad_sch", "R800")
    result = _ok(tools["add_wires"](str(two_tops), args))
    assert any(net["pins"].count("R800.1") == 2 for net in result["nets"]["merged"]), result["nets"]


def test_properties_of_a_part_also_on_a_further_top_level_sheet_are_refused(two_tops, tools):
    _refer(two_tops.parent / "top2.kicad_sch", "R800")
    before = two_tops.read_bytes()
    result = tools["set_properties"](str(two_tops), [{"reference": "R800", "set": {"Value": "2k"}}])
    assert result["code"] == "part_spans_sheets" and "top2.kicad_sch" in result["reason"], result
    assert two_tops.read_bytes() == before


def test_a_stub_label_beside_a_shared_reference_is_proven_on_every_top_level_sheet(two_tops, tools):
    _refer(two_tops, "R900")
    x, y = _pins(tools, two_tops, "R900")[0]
    result = _ok(tools["add_labels"](str(two_tops), [{"kind": "global", "text": "NETX", "x": x, "y": y, "snap": False}]))
    assert result["stubs"] and result["compared"].endswith("top-level sheets also read: top2.kicad_sch"), result
    assert any(net["pins"].count("R900.1") == 2 for net in result["nets"]["merged"]), result["nets"]


def _variable_label(tools: dict, top: Path) -> None:
    _ok(tools["add_labels"](str(top), [{"kind": "global", "text": "V_${FOO}", "x": 101.6, "y": 101.6, "snap": False, "stub": False}]))


def test_a_no_connect_beside_a_further_top_level_sheet_that_cannot_be_proven_reports_no_removed_net(two_tops, tools):
    _variable_label(tools, two_tops.parent / "top2.kicad_sch")
    _unannotate(two_tops.parent / "top2.kicad_sch", "R900")
    result = _ok(tools["add_no_connects"](str(two_tops), [{"references": ["R800"], "pins": ["2"]}]))
    assert result["connectivity"]["changed"] is False, result


def test_a_renamed_copy_that_is_not_whole_refuses(two_tops, tools, monkeypatch):
    real = sheet_editing.whole_sheets
    monkeypatch.setattr(sheet_editing, "whole_sheets", SimpleNamespace(further_top_sheets=real.further_top_sheets,
                                                                       problem=lambda *a, **k: "a sheet is left out"))
    args = _onto_netx(tools, two_tops, "add_wires")
    _unannotate(two_tops.parent / "top2.kicad_sch", "R900")
    result = tools["add_wires"](str(two_tops), args)
    assert result.get("code") == "connectivity_unverifiable" and "the renamed copy is not whole" in result["reason"], result


def test_a_further_top_level_tree_with_an_unreadable_sheet_is_refused_by_name(two_tops):
    child = _give_top_a_child(two_tops.parent / "top2.kicad_sch")
    child.unlink()
    child.mkdir()  # a sheet file that is there and cannot be read
    with pytest.raises(sheet_editing.Unverifiable, match="top-level sheet top2.kicad_sch"):
        sheet_editing.project_trees(sheet_tree.walk(two_tops))


def test_the_changed_sheets_reach_the_further_top_level_trees(two_tops):
    top = (two_tops.parent / "top2.kicad_sch").resolve()
    node = write_layer.load(top)
    assert sheet_editing.project_trees(sheet_tree.walk(two_tops), {top: node})[1].parsed[top] is node


def test_the_pad_check_sees_the_same_reference_on_a_further_top_level_sheet(two_tops, tools):
    _refer(two_tops.parent / "top2.kicad_sch", "R800")
    result = _ok(tools["replace_symbols"](str(two_tops), [{"reference": "R800", "lib_id": "Device:C"}]))
    assert "more than one placed symbol" in json.dumps(result["replaced"]), result


def test_a_conflict_beside_an_unannotated_part_on_a_further_top_level_sheet_refuses_the_whole_call(two_tops, tools):
    top = two_tops.parent / "top2.kicad_sch"
    _ok(tools["add_symbols"](str(two_tops), [{"lib_id": "Device:R", "x": 76.2, "y": 101.6, "ref": "R801", "value": "1k"}]))
    _refer(top, "R800")
    _ok(tools["add_symbols"](str(top), [{"lib_id": "Device:R", "x": 101.6, "y": 101.6, "ref": "R901", "value": "1k"}]))
    _unannotate(top, "R901")
    before = two_tops.read_bytes()
    result = tools["set_properties"](str(two_tops), [{"reference": "R800", "set": {"Value": "2k"}},
                                                     {"reference": "R801", "set": {"Value": "2k"}}])
    assert result.get("code") == "part_spans_sheets", result
    assert two_tops.read_bytes() == before


@pytest.mark.parametrize("fault, why", [("two_nets", "a pin is on two nets"), ("topology", "does not reproduce")])
def test_a_renamed_netlist_that_is_wrong_names_the_sheets_of_the_parts(two_tops, tools, monkeypatch, fault, why):
    real = sheet_editing.nets_from

    def wrong(root, capture=None):
        nets = real(root, capture)
        renamed = sorted(node for nodes in nets.values() for node in nodes if node[0].startswith(sheet_editing._UNIQUE_PREFIX))
        if renamed and fault == "two_nets":
            nets["extra"] = frozenset(renamed[:1])
        elif renamed:
            nets = {name: nodes - set(renamed[:1]) for name, nodes in nets.items()}
        return nets

    args = _onto_netx(tools, two_tops, "add_wires")
    _unannotate(two_tops.parent / "top2.kicad_sch", "R900")
    monkeypatch.setattr(sheet_editing, "nets_from", wrong)
    reason = tools["add_wires"](str(two_tops), args)["reason"]
    assert why in reason and "parts on " in reason and ".kicad_sch)" in reason, reason


def test_no_annotation_is_offered_where_a_unit_draws_a_pin_number_twice(two_tops, tools):
    """Such a pin is on two nets whatever the references are, so annotating is not seen to end the doubt."""
    top = two_tops.parent / "top2.kicad_sch"
    for sheet, ref in ((two_tops, "U1"), (top, "U2")):
        _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Video:TDA1950", "x": 101.6, "y": 127.0, "ref": ref, "value": "TDA1950"}]))
    _refer_one(top, "U2", "U1")
    root = write_layer.load(top)  # written directly: with these parts in place every tool write already asks
    write_layer.set_string(root.find_children("global_label")[0], 0, "V_${FOO}")
    write_layer.save(root, top)
    reason = tools["add_junctions"](str(two_tops), [[12.7, 12.7]])["reason"]
    assert "U1" in reason and "give every part a reference of its own" not in reason, reason


@pytest.mark.parametrize("tool", ["add_wires", "add_junctions", "move_symbols"])
def test_annotating_the_parts_as_the_refusal_says_makes_the_write_work(two_tops, tools, tool):
    top = two_tops.parent / "top2.kicad_sch"
    _variable_label(tools, top)
    _unannotate(top, "R900")
    args = (_onto_netx(tools, two_tops, tool) if tool != "move_symbols" else [{"references": ["R800"], "offset": [2.54, 0]}])
    assert tools[tool](str(two_tops), args).get("code") == "connectivity_unverifiable"
    _refer(top, "R900")
    _ok(tools[tool](str(two_tops), args))


@pytest.mark.parametrize("unannotated", [False, True])
def test_set_properties_treats_a_further_top_level_sheet_as_a_child_sheet(two_tops, tools, tmp_path, unannotated):
    """R800 is also on the other sheet, so its item conflicts; an unannotated part there decides between the item and the call."""
    child_root = Path(project_toolset._project_create(str(tmp_path / "child"), "demo")["schematic_path"])
    _ok(sheet_authoring.create_sheets(str(child_root), [{"file": "below.kicad_sch"}]))
    _ok(tools["add_labels"](str(child_root.parent / "below.kicad_sch"), [{"kind": "hier", "text": "A", "x": 50.8, "y": 50.8, "stub": False}]))
    _ok(sheet_authoring.add_sheet_symbols(str(child_root), [{"file": "below.kicad_sch", "name": "Below", "x": 101.6, "y": 101.6,
                                                             "pins": [{"name": "A", "direction": "input"}]}]))
    answers = []
    for root, other in ((two_tops, two_tops.parent / "top2.kicad_sch"), (child_root, child_root.parent / "below.kicad_sch")):
        if root == child_root:
            _ok(tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R800", "value": "1k"}]))
        _ok(tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 76.2, "y": 101.6, "ref": "R801", "value": "1k"}]))
        _ok(tools["add_symbols"](str(other), [{"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R901", "value": "1k"}]))
        if root == two_tops:
            _refer_one(other, "R900", "R800")
        else:
            _ok(tools["add_symbols"](str(other), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R900", "value": "1k"}]))
            _refer_one(other, "R900", "R800")
        if unannotated:
            _refer_one(other, "R901", "R?")
        result = tools["set_properties"](str(root), [{"reference": "R800", "set": {"Value": "2k"}},
                                                     {"reference": "R801", "set": {"Value": "2k"}}])
        answers.append((result["status"], result.get("code"), [c["code"] for c in result.get("skipped", [])], result.get("written")))
    assert answers[0] == answers[1], answers
    assert (answers[0][1] == "part_spans_sheets") is unannotated, answers


def test_a_sheet_without_a_file_on_a_further_top_level_sheet_is_listed(two_tops, tools):
    args = _onto_netx(tools, two_tops, "add_junctions")
    _give_top_a_child(two_tops.parent / "top2.kicad_sch").unlink()
    result = _ok(tools["add_junctions"](str(two_tops), args))
    assert [s["file"] for s in result["sheets_without_file"]] == ["below.kicad_sch"], result


@pytest.mark.parametrize("further", [False, True])
def test_the_project_file_is_copied_only_for_further_top_level_sheets(two_tops, monkeypatch, further):
    """A project with one top-level sheet is exported as before."""
    if not further:
        _name_tops(two_tops, "demo.kicad_sch")
    beside: list[bool] = []
    real = kicad_cli.export_netlist
    monkeypatch.setattr(kicad_cli, "export_netlist", lambda root, *a: beside.append(Path(root).with_suffix(".kicad_pro").is_file()) or real(root, *a))
    census = schematic_toolset._netlist_census(two_tops)
    assert beside == [further] and ("R900" in census["refs"]) is further


def test_no_copy_of_a_top_level_sheet_that_does_not_lie_beside_the_root(two_tops, tmp_path):
    other = tmp_path / "other" / "top2.kicad_sch"
    with pytest.raises(sheet_tree.SheetsNotWhole, match="does not lie in the folder"):
        sheet_tree.copy_as_kicad_reads(two_tops, tmp_path / "copy", further=[other])
    assert not (tmp_path / "copy").exists()


WRITERS = ["add_labels", "add_wires", "add_symbols", "add_junctions"]


def _alone(name: str) -> str:
    return f"{name} as root"


@pytest.mark.parametrize("tool", WRITERS)
def test_a_writer_on_a_further_top_level_sheet_says_which_sheets_it_read(two_tops, tools, tool):
    result = _ok(tools[tool](str(two_tops.parent / "top2.kicad_sch"), HARMLESS[tool]))
    assert result["compared"] == _alone("top2.kicad_sch") and "scope" not in result.get("nets", {}), result


@pytest.mark.parametrize("tool", WRITERS)
def test_a_writer_on_a_child_sheet_says_which_sheets_it_read(mid, tools, tool):
    result = _ok(tools[tool](str(mid), HARMLESS[tool]))
    assert result["compared"] == _alone("mid.kicad_sch") and "scope" not in result.get("nets", {}), result


def test_a_further_top_level_sheet_with_a_project_file_of_its_own_claims_no_more(two_tops, tools):
    """Review 2: its own project file does not make it a whole project."""
    top = two_tops.parent / "top2.kicad_sch"
    shutil.copyfile(two_tops.with_suffix(".kicad_pro"), top.with_suffix(".kicad_pro"))
    _name_tops(top, "top2.kicad_sch")
    result = _ok(tools["add_labels"](str(top), HARMLESS["add_labels"]))
    assert result["compared"] == _alone("top2.kicad_sch"), result


@pytest.mark.parametrize("further", [False, True])
def test_a_writer_on_the_project_root_says_which_sheets_it_read(two_tops, tools, further):
    if not further:
        _name_tops(two_tops, "demo.kicad_sch")
    compared = _ok(tools["add_junctions"](str(two_tops), [[12.7, 12.7]]))["compared"]
    assert compared == "demo.kicad_sch as root" + ("; top-level sheets also read: top2.kicad_sch" if further else ""), compared


def test_sheets_without_a_file_stay_listed_where_pins_are_told_apart_across_top_level_sheets(two_tops, tools):
    """The further sheet holds a part and a sheet symbol whose file is gone, and its reference is shared with the root."""
    top = two_tops.parent / "top2.kicad_sch"
    child = _give_top_a_child(top)
    _ok(tools["add_symbols"](str(top), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R900", "value": "1k"}]))
    child.unlink()
    _refer(two_tops, "R900")
    result = _ok(tools["add_junctions"](str(two_tops), [[12.7, 12.7]]))
    assert "top-level sheets also read: top2.kicad_sch" in result["compared"], result
    assert [s["file"] for s in result["sheets_without_file"]] == ["below.kicad_sch"], result
