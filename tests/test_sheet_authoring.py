"""create_sheets and add_sheet_symbols (GitHub issue 75).

Reproduction recorded with kicad-cli 10.0.7 on a project made by project_create and on the
committed simple_led project:

* a blank sheet written by the layer upgrades without change (version 20260306, the format
  ``kicad-cli sch upgrade`` writes);
* after the insert, ``kicad-cli sch erc`` shows, per sheet pin and per new hierarchical label, one
  ``pin_not_connected`` and one ``label_dangling`` (nothing is wired to the interface yet), and no
  ``hier_label_mismatch``; a renamed label does show ``hier_label_mismatch``;
* ``kicad-cli sch export netlist`` lists the sheet as ``/<Name>/``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from tests._refusal_table import RefusalTable

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

PINS = [
    {"name": "SER", "direction": "input"},
    {"name": "SRCLK", "direction": "input"},
    {"name": "Q", "direction": "output"},
    {"name": "VCC", "direction": "passive", "side": "top", "offset": 5.08},
]


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def blank(tmp_path) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    assert made["status"] == "created", made
    return Path(made["schematic_path"])


def _spec(**over):
    spec = {"file": "sensors.kicad_sch", "name": "Sensors", "x": 101.6, "y": 50.8, "pins": PINS}
    spec.update(over)
    return spec


def _node(parent, tag):
    return [c for c in parent.children if not c.is_atom and c.name == tag]


# --------------------------------------------------------------------------- create_sheets


_REFUSED_FILES = [
    ({"file": "demo.kicad_sch"}, "sheet_exists"),
    ({"file": "../outside.kicad_sch"}, "sheet_outside_project"),
    ({"file": "/abs.kicad_sch"}, "invalid_spec"),
    ({"file": "sub\\x.kicad_sch"}, "invalid_spec"),
    ({"file": "notasheet.txt"}, "invalid_spec"),
    ({"file": "nodir/x.kicad_sch"}, "invalid_spec"),
    ({"file": "x.kicad_sch", "title": "line\nbreak"}, "invalid_spec"),
    ({"file": "x.kicad_sch", "extra": 1}, "invalid_spec"),
]


def test_create_sheets_refuses_and_writes_nothing(blank):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(blank.parent) as table:
        for spec, code in _REFUSED_FILES:
            with table.case(spec):
                result = sheet_authoring.create_sheets(str(blank), [{"file": "ok.kicad_sch"}, spec])
                assert result["ok"] is False and result["code"] == code, (spec, result)


def test_create_sheets_removes_what_it_wrote_if_the_tree_is_not_whole_afterwards(blank, monkeypatch):
    real = sheet_tree.walk
    calls = []

    def walk(root):
        calls.append(root)
        tree = real(root)
        if len(calls) == 2:  # the check after the write
            return sheet_tree.SheetTree(tree.root, tree.files, tree.legacy_files, ("injected problem",), tree.unreferenced)
        return tree

    monkeypatch.setattr(sheet_authoring.sheet_tree, "walk", walk)
    result = sheet_authoring.create_sheets(str(blank), [{"file": "a.kicad_sch"}])
    assert result["code"] == "write_not_verified" and "injected problem" in result["reason"]
    assert not (blank.parent / "a.kicad_sch").exists()


def test_the_written_sheet_check_fires_on_a_corrupted_write(blank, monkeypatch):
    """The reload self-check (decision 4) sees a write that does not reload as the tree serialised."""
    real = write_layer.load

    def corrupt(path):
        root = real(path)
        if Path(path).name.endswith(".tmp") or ".tmp" in Path(path).name:
            root.children.pop()  # drop (lib_symbols)
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = sheet_authoring.create_sheets(str(blank), [{"file": "a.kicad_sch"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert not (blank.parent / "a.kicad_sch").exists()
    assert not [p for p in blank.parent.iterdir() if p.name.endswith(".tmp")]


# --------------------------------------------------------------------------- add_sheet_symbols


def _insert(sch: Path, specs=None, **kw):
    return sheet_authoring.add_sheet_symbols(str(sch), specs or [_spec()], **kw)


_BAD_SPECS = [
    ({"file": "missing.kicad_sch"}, "sheet_file_missing", "create_sheets"),
    ({"file": "demo.kicad_sch"}, "sheet_already_referenced", "already a sheet"),
    ({"pins": []}, "invalid_spec", "pins"),
    ({"pins": [{"name": "A", "direction": "in"}]}, "invalid_spec", "direction"),
    ({"pins": [{"name": "A", "direction": "input"}, {"name": "A", "direction": "output"}]}, "invalid_spec", "twice"),
    ({"pins": [{"name": "A\nB", "direction": "input"}]}, "invalid_spec", "control character"),
    *[({"pins": [{"name": f"A{brk}B", "direction": "input"}]}, "invalid_spec", "control character")
      for brk in ("\x7f", "\x85", " ", " ", *["\u200b", "\ufeff", "\u200e", "\u200f", "\u2060"])],
    ({"pins": [{"name": "A", "direction": "input", "side": "middle"}]}, "invalid_spec", "side"),
    ({"pins": [{"name": "A", "direction": "input", "offset": 1.0}]}, "invalid_spec", "multiple of 1.27"),
    ({"height": 15.24, "pins": [{"name": "A", "direction": "input", "offset": 99.06}]}, "invalid_spec", "strictly inside"),
    ({"pins": [{"name": "A", "direction": "input", "offset": 2.54}, {"name": "B", "direction": "input", "offset": 2.54}]}, "invalid_spec", "already sits"),
    ({"x": 101.0}, "invalid_spec", "multiple of 1.27"),
    ({"width": -5}, "invalid_spec", "positive"),
    ({"name": ""}, "invalid_spec", "name"),
    ({"bogus": 1}, "invalid_spec", "specs[0]"),
]


def test_insert_refuses_a_bad_spec_and_changes_nothing(blank):
    """One project for the whole table: no case writes anything (issue 618)."""
    sheet_authoring.create_sheets(str(blank), [{"file": "sensors.kicad_sch"}])
    with RefusalTable(blank.parent) as table:
        for override, code, fragment in _BAD_SPECS:
            with table.case(override):
                result = _insert(blank, [_spec(**override)])
                assert result["ok"] is False and result["code"] == code and fragment in result["reason"], (override, result)


# --------------------------------------------------------------------------- the self-checks fire


def _unchanged_after_refusal(blank, monkeypatch, **patches):
    sheet_authoring.create_sheets(str(blank), [{"file": "sensors.kicad_sch"}])
    for name, value in patches.items():
        monkeypatch.setattr(sheet_authoring, name, value)
    snapshot = {p.name: p.read_bytes() for p in blank.parent.iterdir()}
    result = _insert(blank)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert {p.name: p.read_bytes() for p in blank.parent.iterdir()} == snapshot
    return result


def test_a_new_erc_violation_type_fails_the_insert(blank, monkeypatch):
    real = sheet_authoring.erc_census

    def erc(root):
        counts = real(root)
        if "staged" in str(root):
            counts[("hier_label_mismatch", "error")] += 1
        return counts

    result = _unchanged_after_refusal(blank, monkeypatch, erc_census=erc)
    assert "hier_label_mismatch" in result["reason"]


def test_add_sheet_symbols_corrupted_write_fails_the_insert(blank, monkeypatch):
    real = write_layer.load

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name and root.find_children("sheet"):
            root.find_children("sheet")[0].children.pop()  # the written parent lost the sheet instances
        return root

    sheet_authoring.create_sheets(str(blank), [{"file": "sensors.kicad_sch"}])
    snapshot = {p.name: p.read_bytes() for p in blank.parent.iterdir()}
    monkeypatch.setattr(write_layer, "load", corrupt)
    result = sheet_authoring.add_sheet_symbols(str(blank), [_spec()])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert {p.name: p.read_bytes() for p in blank.parent.iterdir()} == snapshot


def test_a_netlist_that_does_not_see_the_sheet_fails_the_insert(blank, monkeypatch):
    result = _unchanged_after_refusal(blank, monkeypatch, netlist_sheet_names=lambda root: ["/"])
    assert "netlist" in result["reason"] and "Sensors" in result["reason"]


def test_pins_and_labels_that_disagree_fail_the_insert(blank, monkeypatch):
    real = sheet_authoring.label_node

    def wrong_direction(name, direction, side, x, y):
        return real(name, "output" if direction == "input" else direction, side, x, y)

    result = _unchanged_after_refusal(blank, monkeypatch, label_node=wrong_direction)
    assert "disagree" in result["reason"] and "SER" in result["reason"]


# --------------------------------------------------------------------------- a child that already holds symbols


_DEGENERATE = [".kicad_sch", " .kicad_sch", "NUL.kicad_sch", "con.kicad_sch", "COM1.kicad_sch",
               "lpt9.kicad_sch", "aux.x.kicad_sch", "sub/PRN.kicad_sch", "sub./x.kicad_sch"]


def test_degenerate_sheet_file_names_are_refused(blank):
    """One project for the whole table: no case writes anything (issue 618)."""
    (blank.parent / "sub").mkdir(exist_ok=True)
    with RefusalTable(blank.parent) as table:
        for name in _DEGENERATE:
            with table.case(name):
                result = sheet_authoring.create_sheets(str(blank), [{"file": name}])
                assert result["ok"] is False and result["code"] == "invalid_spec", (name, result)
                result = _insert(blank, [_spec(file=name)])
                assert result["ok"] is False and result["code"] == "invalid_spec", (name, result)


# --------------------------------------------------------------------------- add_symbols on a sheet used in a tree (issue 79)


def _use_a_second_time(root_sch: Path, name: str = "Sub2") -> None:
    """A second sheet symbol of sub.kicad_sch in the root, built through the write layer."""
    import copy
    import uuid as uuid_mod

    root = write_layer.load(root_sch)
    node = copy.deepcopy(_node(root, "sheet")[0])
    for item in node.find_children("uuid") + [u for p in node.find_children("pin") for u in p.find_children("uuid")]:
        write_layer.set_string(item, 0, str(uuid_mod.uuid4()))
    sheetname = [p for p in node.find_children("property") if p.get_string(0) == "Sheetname"][0]
    write_layer.set_string(sheetname, 1, name)
    at = node.find_children("at")[0]
    write_layer.set_number(at, 1, at.get_float(1) + 60)
    for prop in node.find_children("property"):
        pat = prop.find_children("at")[0]
        write_layer.set_number(pat, 0, pat.get_float(0) + 60)
    for pin in node.find_children("pin"):
        pat = pin.find_children("at")[0]
        write_layer.set_number(pat, 0, pat.get_float(0) + 60)
    path = node.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    write_layer.set_string(path, 0, path.get_string(0).rsplit("/", 1)[0] + "/" + node.find_children("uuid")[0].get_string(0))
    root.children.insert(root.children.index(_node(root, "sheet")[0]) + 1, node)
    write_layer.save(root, root_sch)
