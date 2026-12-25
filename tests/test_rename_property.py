"""Field-name alias variants (issue 407): the readers report them per known group, and
propose_rename_property / confirm_rename_property rename a field over every sheet and the lib_symbols copies.

Uses the fixture of tests/test_check_symbol_fields.py (R10 on connectors.kicad_sch carries LCSC; R20 on
mcu.kicad_sch has none), edited only through the tools and the write layer.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from boardproof import field_check, sheet_editing, write_layer
from tests import test_check_symbol_fields as _check
from tests import test_sheet_pins as _base
from tests._fixture_copy import copy_fixture


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    return _check.build_template(tmp_path_factory)


@pytest.fixture
def project(_template, tmp_path) -> Path:
    copy_fixture(_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _template.name


@pytest.fixture
def tools() -> dict:
    return _base._tools()


def _set(tools, project: Path, sheet: str, ref: str, props: dict) -> None:
    result = tools["set_properties"](str(project.parent / sheet), [{"reference": ref, "set": props}], root_sch=str(project))
    assert result["ok"] is True, result


def _names_everywhere(project: Path) -> list[str]:
    """Every property name on every sheet file of the project, placed symbols and lib_symbols entries, raw."""
    names = []
    for file in project.parent.glob("*.kicad_sch"):
        root = write_layer.load(file)
        for sym in root.find_children("symbol"):
            names += [p.get_string(0) for p in sym.find_children("property")]
        for table in root.find_children("lib_symbols"):
            for entry in table.find_children("symbol"):
                names += [p.get_string(0) for p in entry.find_children("property")]
    return names


def _add_library_field(file: Path, name: str, value: str) -> None:
    """Give the first lib_symbols entry of ``file`` a property, through the write layer (a test fixture on tmp_path)."""
    root = write_layer.load(file)
    entry = root.find_children("lib_symbols")[0].find_children("symbol")[0]
    prop = copy.deepcopy(entry.find_children("property")[0])
    write_layer.set_string(prop, 0, name)
    write_layer.set_string(prop, 1, value)
    entry.children.append(prop)
    write_layer.save(root, file)


def test_readers_report_an_alias_group_once_with_who_uses_which_name(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"LCSC Part": "C1"})
    for result in (tools["check_symbol_fields"](str(project), detail=True), tools["get_properties"](str(project))):
        assert result["ok"] is True, result
        groups = result["alias_variants"]
        assert [g["group"] for g in groups] == [list(field_check.LCSC_ALIASES)]
        assert groups[0]["names"]["LCSC Part"] == ["R20"]
        assert "R10" in groups[0]["names"]["LCSC"]


def test_no_alias_finding_when_only_the_first_name_is_used(project, tools) -> None:
    assert tools["get_properties"](str(project))["alias_variants"] == []


def test_rename_covers_every_sheet_and_the_lib_symbols_copies_and_keeps_the_value(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    _set(tools, project, "connectors.kicad_sch", "R10", {"MFR": "Vishay"})
    _add_library_field(project.parent / "mcu.kicad_sch", "MFR", "lib")
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    assert proposal["ok"] is True and proposal["written"] is False, proposal
    assert "MFR" in _names_everywhere(project)  # the proposal writes nothing
    done = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert done["ok"] is True and done["written"] is True, done
    for result in (proposal, done):  # issue 474: the lib_symbols copies it renamed are named, with the ERC consequence
        first_entry = write_layer.load(project.parent / "mcu.kicad_sch").find_children("lib_symbols")[0].find_children("symbol")[0]
        assert result["lib_symbol_mismatch"]["lib_ids"] == [first_entry.get_string(0)], result
        assert "lib_symbol_mismatch" in result["lib_symbol_mismatch"]["note"]
    assert "MFR" not in _names_everywhere(project)
    values = tools["get_properties"](str(project), references=["R10", "R20"], properties=["Manufacturer"])
    got = {s["reference"]: s["properties"]["Manufacturer"] for e in values["sheets"] for s in e["symbols"]}
    assert got == {"R10": "Vishay", "R20": "Yageo"}


def test_no_lib_symbol_mismatch_when_only_placed_symbols_are_renamed(project, tools) -> None:
    """Issue 474 review: the warning appears only when a lib_symbols copy was renamed."""
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    assert proposal["ok"] is True and "lib_symbol_mismatch" not in proposal, proposal
    assert not any(r["library"] for e in proposal["sheets"] for r in e["renamed"])


def test_kicad_cli_netlist_carries_the_new_name_with_the_kept_values(project, tools, tmp_path) -> None:
    """Fail-open checklist item 7: the rename read back through kicad-cli sch export netlist."""
    from boardproof import kicad_cli

    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    _set(tools, project, "connectors.kicad_sch", "R10", {"MFR": "Vishay"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    assert tools["confirm_rename_property"](str(project), proposal["revision_token"])["ok"] is True
    parsed = write_layer.load(kicad_cli.export_netlist(project, tmp_path / "check.net"))
    comps = {c["ref"]: c["fields"] for c in sheet_editing._components_of(parsed)}
    assert comps["R20"]["Manufacturer"] == "Yageo" and comps["R10"]["Manufacturer"] == "Vishay"
    assert not any("MFR" in fields for fields in comps.values())


def _sheet_bytes(project: Path) -> dict[str, bytes]:
    return {f.name: f.read_bytes() for f in project.parent.glob("*.kicad_sch")}


def test_a_duplicate_old_name_with_different_values_is_a_conflict_and_nothing_changes(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    file = project.parent / "mcu.kicad_sch"
    root = write_layer.load(file)
    sym = next(s for s in root.find_children("symbol") if sheet_editing._ref(s) == "R20")
    dup = copy.deepcopy(sheet_editing._property(sym, "MFR"))
    write_layer.set_string(dup, 1, "Other")
    sym.children.append(dup)
    write_layer.save(root, file)
    before = _sheet_bytes(project)
    result = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    assert result["ok"] is False and result["code"] == "conflicting_values", result
    assert _sheet_bytes(project) == before


def test_refusals_leave_every_sheet_unchanged(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo", "Manufacturer": "Vishay"})
    before = _sheet_bytes(project)
    assert tools["propose_rename_property"](str(project), "MFR", "Manufacturer")["code"] == "conflicting_values"
    assert tools["propose_rename_property"](str(project), "NoSuchField", "Other")["code"] == "property_not_found"
    assert _sheet_bytes(project) == before


@pytest.mark.parametrize("name", ["reference", "VALUE", "footprint"])
def test_standard_fields_are_refused_in_any_case(project, tools, name) -> None:
    result = tools["propose_rename_property"](str(project), name, "Other")
    assert result["ok"] is False and result["code"] == "invalid_spec", result


def test_rename_refuses_a_part_with_both_names_and_different_values(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo", "Manufacturer": "Vishay"})
    result = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    assert result["ok"] is False and result["code"] == "conflicting_values", result
    assert result["conflicts"][0]["reference"] == "R20"


def test_confirm_refuses_after_drift(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Other"})
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False and result.get("written") is not True, result
    assert "MFR" in _names_everywhere(project)


def test_the_no_old_name_check_fires_on_a_staged_tree_that_still_has_the_old_name(project, tools, monkeypatch) -> None:
    from boardproof import property_rename

    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    before = (project.parent / "mcu.kicad_sch").read_bytes()
    monkeypatch.setattr(property_rename.write_layer, "set_string", lambda *a: None)  # a rename that renames nothing
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["written"] is False, result
    assert (project.parent / "mcu.kicad_sch").read_bytes() == before


def test_a_failure_on_the_second_sheet_restores_the_first(project, tools, monkeypatch) -> None:
    from boardproof import property_rename

    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    _set(tools, project, "connectors.kicad_sch", "R10", {"MFR": "Vishay"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    real, calls = property_rename.write_layer.save, []

    def save(root, path, **kw):
        calls.append(path)
        if len(calls) == 2:
            raise property_rename.SheetAuthoringError("write_not_verified", "injected failure")
        return real(root, path, **kw)

    monkeypatch.setattr(property_rename.write_layer, "save", save)
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False and result["written"] is False, result
    assert _names_everywhere(project).count("MFR") == 2


@pytest.mark.parametrize("locked", ["mcu.kicad_sch", "connectors.kicad_sch"])  # one of them is written second
def test_a_kicad_lock_file_on_a_written_sheet_refuses_and_no_sheet_changes(project, tools, locked) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    _set(tools, project, "connectors.kicad_sch", "R10", {"MFR": "Vishay"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    before = _sheet_bytes(project)
    (project.parent / f"~{locked}.lck").write_bytes(b'{"hostname":"SOMEONE-ELSES-PC","username":"someone"}')
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False and result["code"] == "file_open_in_kicad" and result.get("lock_file"), result
    assert result.get("locks") and result.get("hint"), result  # the lock refusal's full field set reaches the result
    assert _sheet_bytes(project) == before


def test_a_failed_rename_restores_a_kicad_written_sheet_byte_for_byte(tools, tmp_path, monkeypatch) -> None:
    """Issue 183 (former 182 point 6), as tests/test_rename.py. The sub-sheet is simple_led as KiCad wrote it, in a layout
    write_layer.save does not reproduce; it is written first, then the save of a second sub-sheet fails. Mutant: restore through
    write_layer.save -> the same tree, other bytes."""
    import shutil

    from boardproof.toolsets import project as project_toolset
    from boardproof.sheet_authoring import SheetAuthoringError

    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    led = (root.parent / "led.kicad_sch").resolve()
    shutil.copy(Path(__file__).parent / "fixtures" / "simple_led.kicad_sch", led)
    before = led.read_bytes()
    assert write_layer.serialise(write_layer.load(led)) + "\n" != before.decode()  # else the test proves nothing
    mcu = (root.parent / "mcu.kicad_sch").resolve()
    assert tools["create_sheets"](str(root), [{"file": mcu.name}])["status"] == "ok"
    assert tools["add_symbols"](str(mcu), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R90", "value": "1k"}])["status"] == "ok"
    pin = [{"name": "X", "direction": "input"}]
    placed = tools["add_sheet_symbols"](str(root), [
        {"file": led.name, "name": "LED", "x": 101.6, "y": 50.8, "width": 30.48, "height": 38.1, "pins": pin},
        {"file": mcu.name, "name": "MCU", "x": 101.6, "y": 101.6, "width": 30.48, "height": 38.1, "pins": pin}])
    assert placed["status"] == "ok", placed
    emptied = tools["remove_sheet_pins"](str(root), [{"sheet": n, "pins": ["X"]} for n in ("LED", "MCU")], remove_child_labels=True)
    assert emptied["ok"] is True, emptied
    _set(tools, root, mcu.name, "R90", {"Sim.Pins": "1=+ 2=-"})
    shutil.copy(Path(__file__).parent / "fixtures" / "simple_led.kicad_sch", led)  # KiCad's own bytes again (a file copy)
    proposal = tools["propose_rename_property"](str(root), "Sim.Pins", "Spice.Pins")
    assert proposal["ok"] is True, proposal
    real_save, saved = write_layer.save, []

    def save(node, path, **kw):
        saved.append(Path(path).resolve())
        if len(saved) == 2:
            raise SheetAuthoringError("write_not_verified", "injected failure")
        return real_save(node, path, **kw)

    monkeypatch.setattr(write_layer, "save", save)
    result = tools["confirm_rename_property"](str(root), proposal["revision_token"])
    monkeypatch.undo()
    assert result["ok"] is False, result
    assert saved[0] == led, saved  # the KiCad-written sheet was written before the failure
    assert led.read_bytes() == before
