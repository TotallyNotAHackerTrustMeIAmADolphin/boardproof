"""GitHub issue 897: the import from the schematic says what differs between the schematic and the board: a net that
loses its class, a pad that keeps a net the netlist does not give it, a library table entry that cannot be resolved,
values and fields that are not written, and what a swapped footprint loses."""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_rules, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_board_rules import _add_dru
from tests.test_import_footprint_swap import R0805, _set_footprint
from tests.test_schematic_import import (
    NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available, _node, _relabel, _symbol_with_ref,
)

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")

R0603 = "Resistor_SMD:R_0603_1608Metric"


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def _net_class(pcb: Path, pattern: str, clearance: float = 1.0) -> None:
    """A class HV that is the project's Default but for the clearance, on ``pattern``."""
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    settings = data["net_settings"]
    default = next(c for c in settings["classes"] if c["name"] == "Default")
    settings["classes"].append({**default, "name": "HV", "clearance": clearance, "priority": 0})
    settings["netclass_patterns"] = [*(settings.get("netclass_patterns") or []), {"netclass": "HV", "pattern": pattern}]
    write_layer.save_project(data, pro)


def _on_r1(pcb: Path, edit) -> None:
    root = write_layer.load(pcb)
    edit(next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1"))
    write_layer.save(root, pcb)


def _propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return si.propose_schematic_import(pcb, output_dir=tmp_path / "out2", **kw)


# --- B1: a net that loses its class ------------------------------------------


def test_a_renamed_net_that_loses_its_class_blocks_naming_both_classes(rev: Path, tmp_path: Path) -> None:
    _net_class(rev, "/UPDI")
    _edit_sch(rev.parent, _relabel({"UPDI": "UPDI_NEW"}))
    result = _propose(rev, tmp_path)
    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "allow_orphaned_net_rules" in result["reason"], result
    assert result["net_class_change_count"] == 1
    change = result["net_class_changes"][0]
    assert (change["net"], change["new_name"]) == ("/UPDI", "/UPDI_NEW")
    assert change["old_class"].split(",")[0] == "HV" and change["new_class"] == "Default", change
    assert change["old_clearance"] == 1.0 and change["new_clearance"] < 1.0, change


def test_the_caller_may_take_the_lost_class_and_both_answers_name_it(rev: Path, tmp_path: Path) -> None:
    _net_class(rev, "/UPDI")
    _edit_sch(rev.parent, _relabel({"UPDI": "UPDI_NEW"}))
    proposal = _propose(rev, tmp_path, allow_orphaned_net_rules=True)
    assert proposal["status"] == "proposed" and proposal["net_class_change_count"] == 1, proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported" and result["net_class_changes"][0]["net"] == "/UPDI", result


def test_a_rename_inside_the_pattern_is_not_named(rev: Path, tmp_path: Path) -> None:
    _net_class(rev, "/UPDI*")
    _edit_sch(rev.parent, _relabel({"UPDI": "UPDI_NEW"}))
    result = _propose(rev, tmp_path)
    assert result["status"] == "proposed" and "net_class_changes" not in result, result


def _classes(tmp_path: Path, pads: dict, pin_net: dict, netlist_nets: set[str], patterns=(("HV", "/A"),), **settings):
    pro = tmp_path / "b.kicad_pro"
    default = {"name": "Default", **dict.fromkeys(board_rules._DEFAULT_FILL_KEYS, 0.2)}
    data = {"net_settings": {"meta": {"version": 4}, "classes": [default, {**default, "name": "HV", "clearance": 1.0, **settings}],
                             "netclass_patterns": [{"netclass": c, "pattern": p} for c, p in patterns]}}
    write_layer.save_project(data, pro)
    pads = {(r, p): {n} for (r, p), n in pads.items()}
    changes, _ = si._net_class_changes(tmp_path / "b.kicad_pcb", pads, pin_net, {r for r, _ in pads}, netlist_nets)
    return [(c["net"], c["new_name"], c["old_class"], c["new_class"]) for c in changes]


TWO = {("R1", "1"): "/A", ("R2", "1"): "/A", ("R3", "1"): "/B"}


@pytest.mark.parametrize("moved, netlist_nets, expected", [
    ({}, {"/A", "/B"}, []),
    ({("R2", "1"): "/B"}, {"/A", "/B"}, []),  # one pin rewired to a net that stays: listed in renetted only
    ({("R2", "1"): "/N"}, {"/A", "/B", "/N"}, [("/A", "/N", "HV", "Default")]),  # split off a new name
    ({("R1", "1"): "/B", ("R2", "1"): "/B"}, {"/B"}, [("/A", "/B", "HV", "Default")]),  # merged away
    ({("R1", "1"): "/N", ("R2", "1"): "/N", ("R3", "1"): "/A"}, {"/N", "/A"}, [("/A", "/N", "HV", "Default"),
                                                                               ("/B", "/A", "Default", "HV")]),
])
def test_which_nets_are_judged(tmp_path: Path, moved: dict, netlist_nets: set[str], expected: list) -> None:
    pin_net = {key: moved.get(key, net) for key, net in TWO.items()}
    got = _classes(tmp_path, TWO, pin_net, netlist_nets)
    assert [(n, m, o.split(",")[0], w.split(",")[0]) for n, m, o, w in got] == expected


def test_a_pattern_that_cannot_be_resolved_blocks_a_rename(tmp_path: Path) -> None:
    pin_net = {key: "/N" if net == "/A" else net for key, net in TWO.items()}
    with pytest.raises(si._Blocked, match="cannot be told"):
        _classes(tmp_path, TWO, pin_net, {"/N", "/B"}, patterns=(("HV", "(?i)/a"),))
    with pytest.raises(si._Blocked, match="lists its nets"):
        _classes(tmp_path, TWO, pin_net, {"/N", "/B"}, nets=["/A"])


# --- B5: a pad that keeps a net -------------------------------------------------


def test_a_pad_the_netlist_gives_no_net_is_named_and_not_claimed(rev: Path, tmp_path: Path) -> None:
    def add_pad(fp) -> None:
        pad = copy.deepcopy(fp.find_children("pad")[-1])
        write_layer.set_string(pad, 0, "3")
        write_layer.set_string(pad.find("uuid"), 0, str(uuid.uuid4()))
        write_layer.set_number(pad.find("at"), 0, 5.0)
        fp.append(pad)

    _on_r1(rev, add_pad)
    proposal = _propose(rev, tmp_path)
    assert proposal["status"] == "proposed", proposal
    assert [(p["reference"], p["pad"]) for p in proposal["pads_not_in_netlist"]] == [("R1", "3")], proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported" and result["pads_not_in_netlist"] == proposal["pads_not_in_netlist"], result
    assert "pads_not_in_netlist" in result["verified"] and "every pad net" not in result["verified"]
    assert "NOT AS THE SCHEMATIC" in result["note"]


# --- B3: the library tables -----------------------------------------------------


def _table(folder: Path, *libs: tuple[str, str], extra: tuple = (), compact: bool = True, kind: str = "KiCad") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    rows = [_node("lib", _node("name", n), _node("type", kind), _node("uri", u), _node("options", ""), _node("descr", ""), *extra)
            for n, u in libs]
    (folder / "fp-lib-table").write_text(
        write_layer.serialise(_node("fp_lib_table", _node("version", 7), *rows), compact=compact) + "\n", encoding="utf-8")


@pytest.fixture()
def tables(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    """``(project, global table folder, a library of its own that shadows the installed Resistor_SMD)``."""
    own = tmp_path / "own" / "Resistor_SMD.pretty"
    copy_fixture(si._installed_footprint_dirs()[0] / "Resistor_SMD.pretty", own)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MY_LIBS", raising=False)
    (tmp_path / "proj").mkdir()
    config = si.Resolver(tmp_path / "proj", None)
    config._read("global")
    return tmp_path / "proj", config._reader.config, own


def test_an_entry_with_a_variable_that_is_not_set_is_refused_by_name(tables) -> None:
    project, _config, _own = tables
    _table(project, ("Resistor_SMD", "${MY_LIBS}/Resistor_SMD.pretty"))
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file is None and "MY_LIBS" in reason and "Resistor_SMD" in reason, reason


def test_the_global_table_is_read_and_a_variable_of_kicads_settings_resolves(tables, tmp_path: Path) -> None:
    project, config, own = tables
    _table(config, ("Resistor_SMD", "${MY_LIBS}/Resistor_SMD.pretty"))
    assert "MY_LIBS" in si.Resolver(project, None).resolve(R0603)[2]
    (config / "kicad_common.json").write_text(json.dumps({"environment": {"vars": {"MY_LIBS": str(tmp_path / "own")}}}),
                                              encoding="utf-8")
    file, source, reason = si.Resolver(project, None).resolve(R0603)
    assert (file, source) == (own / "R_0603_1608Metric.kicad_mod", "global"), reason


def test_an_older_versions_stock_variable_resolves_as_in_kicad(tables) -> None:
    project, _config, _own = tables
    _table(project, ("Resistor_SMD", "${KICAD7_FOOTPRINT_DIR}/Resistor_SMD.pretty"))
    file, source, reason = si.Resolver(project, None).resolve(R0603)
    assert file == si._installed_footprint_dirs()[-1] / "Resistor_SMD.pretty" / "R_0603_1608Metric.kicad_mod", reason


def test_a_table_that_cannot_be_read_or_a_disabled_entry_never_falls_through(tables) -> None:
    project, _config, own = tables
    # a long uri on a line of its own: KiCad skips the whole table (kicad-cli's DRC does not know the library then)
    _table(project, ("Resistor_SMD", own.as_posix()), compact=False)
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file is None and "cannot be read" in reason, reason
    _table(project, ("Resistor_SMD", own.as_posix()), extra=(_node("disabled"),))
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file is None and "disabled" in reason, reason


def test_a_nickname_declared_twice_or_of_another_type_is_refused(tables) -> None:
    project, _config, own = tables
    _table(project, ("Resistor_SMD", own.as_posix()), ("Resistor_SMD", own.as_posix()))
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file is None and "declared 2 times" in reason, reason
    _table(project, ("Resistor_SMD", own.as_posix()), kind="Eagle")
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file is None and "'Eagle'" in reason, reason


def test_a_variable_of_the_environment_wins_over_kicads_settings(tables, tmp_path: Path, monkeypatch) -> None:
    project, config, own = tables
    _table(project, ("Resistor_SMD", "${MY_LIBS}/Resistor_SMD.pretty"))
    config.mkdir(parents=True, exist_ok=True)
    (config / "kicad_common.json").write_text(json.dumps({"environment": {"vars": {"MY_LIBS": str(tmp_path / "other")}}}),
                                              encoding="utf-8")
    monkeypatch.setenv("MY_LIBS", str(tmp_path / "own"))
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file == own / "R_0603_1608Metric.kicad_mod", reason


# --- B4: values and fields that are not written ----------------------------------


def test_a_changed_value_is_counted_and_named_without_update_fields(rev: Path, tmp_path: Path) -> None:
    def set_value(root) -> None:
        prop = next(p for p in _symbol_with_ref(root, "R1").children if p.name == "property" and str(p.values[0]) == "Value")
        write_layer.set_string(prop, 1, "47K")

    _edit_sch(rev.parent, set_value)
    proposal = _propose(rev, tmp_path)
    row = next(r for r in proposal["field_differences"] if r["field"] == "Value")
    assert (row["reference"], row["schematic"]) == ("R1", "47K"), proposal
    assert proposal["field_differences_count"] == len(proposal["field_differences"])
    assert "update_fields=true" in proposal["field_differences_note"]
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported" and result["field_differences"] == proposal["field_differences"], result
    assert "field_differences" not in _propose(rev, tmp_path, update_fields=True)


def test_only_ten_differences_are_shown_with_the_count() -> None:
    plan = {"field_differences": [{"reference": f"R{i}"} for i in range(13)]}
    out = si._difference_listing(plan, False)
    assert len(out["field_differences"]) == 10 and out["field_differences_count"] == 13
    assert len(si._difference_listing(plan, True)["field_differences"]) == 13


def test_the_differences_of_a_variant_held_part_are_named_as_such() -> None:
    root = parse_string('(kicad_pcb (footprint "L:A" (property "Reference" "R1") (property "Value" "1K")))')
    plan = {"footprints": [], "already_present": ["R1"], "variant_held": ["R1"],
            "symbol_fields": {"R1": {"fields": {}, "value": "2K"}}}
    rows = si._not_written_fields(root, plan)
    assert [(r["field"], r.get("variant_held")) for r in rows] == [("Value", True)], rows
    assert "variant_held" in si._difference_listing({"field_differences": rows}, False)["field_differences_note"]


def _footprint(*children: str):
    return parse_string(f'(footprint "L:R" {" ".join(children)})')


def _pad(number: str, *own: str) -> str:
    return f'(pad "{number}" smd rect (at 0 0) (size 1 1) {" ".join(own)})'


@pytest.mark.parametrize("old, new, lost", [
    ([_pad("1", "(clearance 0.5)")], [_pad("1")], [("pad 1 clearance", "0.5")]),
    ([_pad("1", "(clearance 0.5)")], [_pad("1", "(clearance 0.5)")], []),
    # two pads of one number: an override counts as brought only when every library pad of the number has it
    ([_pad("1", "(clearance 0.5)"), _pad("1", "(clearance 0.2)")], [_pad("1"), _pad("1", "(clearance 0.2)")],
     [("pad 1 clearance", "0.5"), ("pad 1 clearance", "0.2")]),
    ([_pad("1", "(clearance 0.5)")], [], [("pad 1 clearance", "0.5")]),
    (['(fp_text_box "NOTE" (start 0 0) (end 1 1))'], [], [("text 'NOTE'", "NOTE")]),
])
def test_what_a_swap_loses(old: list, new: list, lost: list) -> None:
    got = si._lost_in_swap("R1", _footprint(*old), _footprint(*new))
    assert [(r["item"], r["board"]) for r in got] == lost, got


# --- item 6: what a swapped locked footprint loses --------------------------------


def test_a_swap_names_the_clearance_and_the_text_the_old_footprint_had(rev: Path, tmp_path: Path) -> None:
    def own_settings(fp) -> None:
        fp.append(_node("locked", write_layer.symbol("yes")))
        fp.append(_node("clearance", 0.5))
        fp.append(_node("fp_text", write_layer.symbol("user"), "TEST POINT", _node("at", 0, 0, 0),
                        _node("layer", write_layer.string("F.Fab")), _node("uuid", write_layer.string(str(uuid.uuid4())))))

    _on_r1(rev, own_settings)
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal = _propose(rev, tmp_path, replace_footprints=True, replace_locked=True)
    assert proposal["status"] == "proposed", proposal
    lost = {(r["reference"], r["item"], r["board"]) for r in proposal["swap_settings_lost"]}
    assert lost == {("R1", "clearance", "0.5"), ("R1", "text 'TEST POINT'", "TEST POINT")}, proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported" and result["swap_settings_lost"] == proposal["swap_settings_lost"], result


def test_a_rule_condition_that_names_a_net_is_named_on_a_rename(rev: Path, tmp_path: Path) -> None:
    _add_dru(rev, '(version 1)\n(rule "updi" (condition "A.NetName == \'/UPDI\'") (constraint clearance (min 0.3mm)))\n')
    _edit_sch(rev.parent, _relabel({"UPDI": "UPDI_NEW"}))
    proposal = _propose(rev, tmp_path)
    assert proposal["net_rules_not_checked"]["code"] == "rules_file_not_checked", proposal


def test_a_confirm_that_finds_a_lost_class_writes_nothing(rev: Path, tmp_path: Path, monkeypatch) -> None:
    proposal = _propose(rev, tmp_path)
    change = {"net": "/A", "new_name": "/B", "old_class": "HV", "new_class": "Default",
              "old_clearance": 1.0, "new_clearance": 0.2}
    monkeypatch.setattr(si, "_net_class_changes", lambda *a, **k: ([change], None))
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "error" and "allow_orphaned_net_rules" in result["reason"], result
    assert not (tmp_path / "out2").exists()


@pytest.mark.parametrize("name", ["MY_LIBS", "KIPRJMOD"])
def test_the_environment_does_not_win_for_a_text_variable_or_kiprjmod(tables, tmp_path: Path, monkeypatch, name: str) -> None:
    project, _config, _own = tables
    if name == "MY_LIBS":  # KiCad takes the project's text variable, not the environment
        write_layer.save_project({"text_variables": {name: "elsewhere"}}, project / "p.kicad_pro")
    _table(project, ("Resistor_SMD", "${%s}/Resistor_SMD.pretty" % name))
    monkeypatch.setenv(name, str(tmp_path / "own"))
    file, _source, reason = si.Resolver(project, None).resolve(R0603)
    assert file is None and name in reason, reason
