"""rename_net and rename_ref (GitHub issue 96), with real kicad-cli.

Reproduction before the tools: a net or a reference could only be renamed by editing the schematic text
(a label here, a sheet pin there, the instance data of every unit), and a half-applied edit leaves a net
split or a part that two sheets call by different names. No tool renamed a net or a reference across a sheet
tree.

The project (tests/rename_fixture.py) is built once per module through the tools; every test works on a copy.
Mutants, each shown red by a test named in its docstring: skipping the sheet pins, skipping the netlist check,
renaming only the Reference property, dropping the interface check, dropping the rollback, accepting an
existing name, dropping the net-rule check, dropping the shared-sheet refusal.
"""

from __future__ import annotations

import copy
import json
import types
from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_editing, sheet_rename, write_layer
from tests import rename_fixture as F


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return F.build(tmp_path_factory.mktemp("rename-template"))


@pytest.fixture
def root(template, tmp_path) -> Path:
    return F.copy_of(template, tmp_path / "work")


@pytest.fixture
def tools() -> dict:
    return F.tools()


def _sub(root: Path) -> Path:
    return root.parent / "sub.kicad_sch"


def _refs(path: Path) -> list[str]:
    return sorted(sheet_editing._property(s, "Reference").get_string(1) for s in F.children(path, "symbol"))


def _others(path: Path, skip: set[str]) -> list[str]:
    return [write_layer.serialise(c, compact=True) for c in write_layer.load(path).children
            if c.is_atom or sheet_editing._uuid(c) not in skip]


def test_the_other_nodes_of_every_sheet_are_untouched(root, tools):
    skip = {t for t in (sheet_editing._uuid(c) for c in F.children(root, "global_label"))}
    before = _others(root, skip)
    assert tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}])["ok"] is True
    assert _others(root, skip) == before


# --------------------------------------------------------------------------- rename_net: refusals


def _refuses(result: dict, code: str, before: dict, root: Path) -> None:
    assert result["ok"] is False and result["code"] == code, result
    assert F.snapshot(root) == before


def test_an_existing_net_name_is_refused_without_merge(root, tools):
    """Mutant: accept an existing name (drop the name_exists test) -> this test and the merge test."""
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "VCC"}])
    _refuses(result, "name_exists", before, root)
    assert result["existing"] == "VCC" and result["pins_on_existing"] == ["R1.1"]


def test_unknown_automatic_and_malformed_requests_refuse(root, tools):
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "/NOPE", "new": "X"}]), "not_found", before, root)
    _refuses(tools["rename_net"](str(root), [{"old": "unconnected-(R2-Pad2)", "new": "X"}]), "net_not_named", before, root)
    _refuses(tools["rename_net"](str(root), [{"old": "/Nope/SDA", "new": "X"}]), "not_found", before, root)
    for bad in ("A\u200bB", "A\ufeffB", "A\u2060B"):
        result = tools["rename_net"](str(root), [{"old": "GL", "new": bad}])
        assert result["ok"] is False and result["code"] == "invalid_spec" and "format character" in result["reason"], (bad, result)
    for bad in ("A\x00B", "A\x01B", "A\x08B", "A\x0eB", "A\x1bB"):  # the write layer also refuses C0 later ("cannot be written"); the _specs reason pins that has_label_break refuses it first
        result = tools["rename_net"](str(root), [{"old": "GL", "new": bad}])
        assert result["ok"] is False and result["code"] == "invalid_spec" and "holds a control character, line break" in result["reason"], (bad, result)
    for bad in ("A/B", "D[0..3]", " X", "X\n", ""):
        result = tools["rename_net"](str(root), [{"old": "GL", "new": bad}])
        assert result["ok"] is False and result["code"] in ("invalid_spec", "bus_name_unsupported"), (bad, result)
    for specs in ([], [{"old": "GL"}], [{"old": "GL", "new": "X", "extra": 1}], [{"old": "GL", "new": "X"}, {"old": "GL", "new": "Y"}], "GL"):
        assert tools["rename_net"](str(root), specs)["code"] == "invalid_spec", specs
    assert F.snapshot(root) == before


def test_a_net_that_no_label_carries_is_refused(root, tools, monkeypatch):
    """Mutant: drop the no_label_carries_net test -> a rename that changes nothing would be written."""
    monkeypatch.setattr(sheet_rename, "_find_targets", lambda *a, **k: [])
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}]), "no_label_carries_net", before, root)


def test_a_sheet_used_twice_cannot_have_a_local_name_renamed_for_one_use(root, tools):
    """Mutant: drop the sheet_used_more_than_once refusal -> /Sub/LOC would rename /Sub2/LOC too."""
    top = write_layer.load(root)
    sheet = next(c for c in top.children if not c.is_atom and c.name == "sheet")
    twin = copy.deepcopy(sheet)
    write_layer.set_string(twin.find_children("uuid")[0], 0, "99999999-9999-4999-8999-999999999999")
    for prop in twin.find_children("property"):
        if prop.get_string(0) == "Sheetname":
            write_layer.set_string(prop, 1, "Sub2")
    for pin in twin.find_children("pin"):
        write_layer.set_string(pin.find_children("uuid")[0], 0, "99999999-9999-4999-8999-9999999999" + ("01" if pin.get_string(0) == "SDA" else "02"))
    top.children.insert(top.children.index(sheet) + 1, twin)
    write_layer.save(top, root)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/Sub/LOC", "new": "LOCAL"}])
    _refuses(result, "sheet_used_more_than_once", before, root)
    assert sorted(result["uses"]) == ["/Sub/", "/Sub2/"]


def _set_project(root: Path, **settings) -> None:
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("net_settings", {}).update(settings)
    write_layer.save_project(data, pro)


def test_a_net_class_rule_that_would_be_orphaned_refuses(root, tools):
    """Mutant: drop the rule check -> the pattern /SDA would stop matching and nothing says so."""
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}], netclass_assignments={"/Sub/CLK": "Fast"})
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert result["orphaned_rules"] == [{"rule": "netclass_pattern", "pattern": "/SDA", "netclass": "Fast", "net": "/SDA"}]
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert result["orphaned_rules"] == [{"rule": "netclass_assignment", "net": "/Sub/CLK"}]


def test_an_unreadable_project_file_refuses(root, tools, monkeypatch):
    def boom(text):
        raise ValueError("not json")

    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=boom))
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}]), "project_file_unreadable", before, root)


def test_a_lock_on_a_child_sheet_refuses_the_whole_rename(root, tools):
    sub = _sub(root)
    lock = sub.with_name(f"~{sub.name}.lck")
    lock.write_bytes(b'{"hostname":"other","username":"x"}')
    before = F.snapshot(root)  # the lock file is part of the snapshot
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is False and result["code"] == "file_open_in_kicad", result
    assert {k: v for k, v in F.snapshot(root).items() if k != lock.name} == {k: v for k, v in before.items() if k != lock.name}
    lock.unlink()


# --------------------------------------------------------------------------- rename_net: self-checks


def test_a_corrupted_write_is_refused_and_every_file_is_restored(root, tools, monkeypatch):
    real = write_layer.load
    before = F.snapshot(root)

    def corrupt(path):
        node = real(path)
        if ".tmp" in Path(path).name:
            node.children.pop()
        return node

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert F.snapshot(root) == before


def test_a_failure_on_the_second_file_restores_the_first(root, tools, monkeypatch):
    """Mutant: drop the rollback -> the parent would keep the new pin name with the child's label unchanged."""
    real = write_layer.save
    calls: list[str] = []

    def flaky(node, path, **kw):
        if Path(path).parent == root.parent:  # the real files; the scratch copies of the proof are saved too
            calls.append(Path(path).name)
            if len(calls) == 2:
                raise write_layer.WriteLayerError("write_failed", "disk full")
        return real(node, path, **kw)

    def trees():
        return {f: write_layer.serialise(write_layer.load(f), compact=True) for f in (root, _sub(root))}

    before = trees()
    monkeypatch.setattr(write_layer, "save", flaky)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is False, result
    monkeypatch.undo()
    # the restore puts the original bytes back through write_layer.save_bytes, not save (issue 183)
    assert trees() == before and calls == ["demo.kicad_sch", "sub.kicad_sch"], calls  # written, failed


def test_the_staged_check_fires_when_the_rename_touches_an_unselected_node(root, tools, monkeypatch):
    real = write_layer.set_string
    real_number = write_layer.set_number
    seen: dict = {}
    original = sheet_rename._find_targets

    def spy(session, *a, **k):
        seen["session"] = session
        return original(session, *a, **k)

    def stray(node, index, value):
        real(node, index, value)
        symbol = next(c for c in seen["session"].news[root.resolve()].children if not c.is_atom and c.name == "symbol")
        real_number(sheet_editing._property(symbol, "Value").find_children("at")[0], 0, 99.0)  # invisible to the netlist

    monkeypatch.setattr(sheet_rename, "_find_targets", spy)
    monkeypatch.setattr(write_layer, "set_string", stray)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert F.snapshot(root) == before


def test_the_interface_check_fires_when_a_pin_is_left_behind(root, tools, monkeypatch):
    """Mutant: sheet pins left out of the targets. The hierarchical label alone is renamed, the pin keeps CLK."""
    original = sheet_rename._find_targets
    monkeypatch.setattr(sheet_rename, "_find_targets",
                        lambda *a, **k: [t for t in original(*a, **k) if t.kind != "sheet_pin"])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["interface_problems"], result
    assert F.snapshot(root) == before


def test_the_netlist_check_fires_when_the_written_name_is_not_the_asked_one(root, tools, monkeypatch):
    """Mutant: no netlist comparison -> a rename that wrote another name would be saved."""
    real = write_layer.set_string

    def wrong(node, index, value):
        real(node, index, value + "X" if value == "GLOB" else value)

    monkeypatch.setattr(write_layer, "set_string", wrong)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "netlist" in result["reason"], result
    assert result["differences"], result
    assert F.snapshot(root) == before


def test_the_netlist_check_fires_when_a_pin_ties_the_old_name(root, tools, monkeypatch):
    """A net can be named by something other than the labels: the check sees a different netlist and refuses."""
    original = sheet_rename._find_targets

    def only_one(*a, **k):
        found = original(*a, **k)
        return found[:1]

    monkeypatch.setattr(sheet_rename, "_find_targets", only_one)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert F.snapshot(root) == before


def test_every_unit_of_a_multi_unit_part_on_every_sheet_follows(root, tools):
    spec = {"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "y": 150.0}
    assert tools["add_symbols"](str(root), [{**spec, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["add_symbols"](str(_sub(root)), [{**spec, "x": 150.0, "unit": 2}])["status"] == "ok"
    result = tools["rename_ref"](str(root), [{"old": "U1", "new": "U9"}])
    assert result["ok"] is True and result["written"] is True, result
    assert sorted((u["sheet"], u["unit"]) for u in result["renamed"][0]["units"]) == [("demo.kicad_sch", "1"), ("sub.kicad_sch", "2")]
    assert "U9" in _refs(root) and "U9" in _refs(_sub(root)) and "U1" not in _refs(root) + _refs(_sub(root))
    assert any("U9" in name for name in F.nets(root)), F.nets(root)


# --------------------------------------------------------------------------- rename_ref


def test_a_swap_and_a_chain_work_and_a_taken_reference_refuses(root, tools):
    before = F.snapshot(root)
    taken = tools["rename_ref"](str(root), [{"old": "R1", "new": "R2"}])
    _refuses(taken, "reference_exists", before, root)
    swapped = tools["rename_ref"](str(root), [{"old": "R1", "new": "R2"}, {"old": "R2", "new": "R1"}])
    assert swapped["ok"] is True and swapped["written"] is True, swapped
    assert F.nets(root)["VCC"] == ["R2.1"] and F.nets(root)["GL"] == ["R1.1", "R3.1"]


def test_bad_reference_requests_refuse(root, tools):
    before = F.snapshot(root)
    _refuses(tools["rename_ref"](str(root), [{"old": "R99", "new": "R100"}]), "not_found", before, root)
    _refuses(tools["rename_ref"](str(root), [{"old": "#PWR01", "new": "#PWR09"}]), "invalid_spec", before, root)
    for bad in ("R?", "#R1", "R 1", 'R"1', ""):
        assert tools["rename_ref"](str(root), [{"old": "R1", "new": bad}])["code"] == "invalid_spec", bad
    assert tools["rename_ref"](str(root), [{"old": "R1", "new": "R5"}, {"old": "R2", "new": "R5"}])["code"] == "invalid_spec"
    assert F.snapshot(root) == before


def test_an_unchanged_name_writes_nothing(root, tools):
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R1"}])
    assert result["ok"] is True and result["written"] is False and result["renamed"][0]["unchanged"] is True, result
    assert F.snapshot(root) == before


def test_the_reference_netlist_check_fires_when_only_the_property_is_renamed(root, tools, monkeypatch):
    """Mutant: rename the Reference property and leave the instance entry. KiCad reads the entry, so the netlist keeps R1."""
    real = write_layer.set_string

    def only_the_property(node, index, value):
        if getattr(node, "name", "") == "reference":
            return
        real(node, index, value)

    monkeypatch.setattr(write_layer, "set_string", only_the_property)
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert F.snapshot(root) == before


def test_the_component_check_fires_when_the_rename_also_changes_a_value(root, tools, monkeypatch):
    """Mutant: no component comparison. The selected symbol's Value changes with its reference: the staged check and
    the pins of every net stay equal, only the component table differs."""
    real = write_layer.set_string
    box: dict = {}
    original = sheet_rename._session

    def spy(tree):
        box["session"] = original(tree)
        return box["session"]

    def also_the_value(node, index, value):
        real(node, index, value)
        if value == "R7" and getattr(node, "name", "") == "property":
            symbol = next(c for c in box["session"].news[root.resolve()].children
                          if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "R7")
            real(sheet_editing._property(symbol, "Value"), 1, "99k")

    monkeypatch.setattr(sheet_rename, "_session", spy)
    monkeypatch.setattr(write_layer, "set_string", also_the_value)
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "components" in result["reason"], result
    assert F.snapshot(root) == before


def test_a_reference_corrupted_write_is_refused(root, tools, monkeypatch):
    real = write_layer.load
    before = F.snapshot(root)

    def corrupt(path):
        node = real(path)
        if ".tmp" in Path(path).name:
            node.children.pop()
        return node

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert F.snapshot(root) == before


def test_the_reference_staged_check_fires_when_the_rename_touches_another_symbol(root, tools, monkeypatch):
    real = write_layer.set_string
    box: dict = {}
    original = sheet_rename._session

    def spy(tree):
        box["session"] = original(tree)
        return box["session"]

    def stray(node, index, value):
        real(node, index, value)
        other = next(c for c in box["session"].news[root.resolve()].children
                     if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "R2")
        write_layer.set_number(sheet_editing._property(other, "Value").find_children("at")[0], 0, 99.0)  # invisible to the netlist

    monkeypatch.setattr(sheet_rename, "_session", spy)
    monkeypatch.setattr(write_layer, "set_string", stray)
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert F.snapshot(root) == before


def test_a_lock_on_the_root_sheet_refuses_a_reference_rename(root, tools):
    lock = root.with_name(f"~{root.name}.lck")
    lock.write_bytes(b'{"hostname":"other","username":"x"}')
    before = F.snapshot(root)  # the lock file is part of the snapshot
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is False and result["code"] == "file_open_in_kicad", result
    assert {k: v for k, v in F.snapshot(root).items() if k != lock.name} == {k: v for k, v in before.items() if k != lock.name}
    lock.unlink()


def test_the_net_component_check_fires_when_a_component_value_differs_after(root, tools, monkeypatch):
    """Mutant: rename_net without the component comparison."""
    real = sheet_rename._nets_and_components
    calls: list[int] = []

    def altered(tree, replace):
        nets, comps = real(tree, replace)
        calls.append(1)
        if replace:
            comps = [{**c, "value": "99k"} if c["ref"] == "R1" else c for c in comps]
        return nets, comps

    monkeypatch.setattr(sheet_rename, "_nets_and_components", altered)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "components" in result["differences"][0], result
    assert F.snapshot(root) == before


def test_a_whole_file_the_call_did_not_select_must_stay_unchanged(root, tools, monkeypatch):
    """Mutant: drop the unselected-file check of _staged_files. A plan that also edits sub.kicad_sch (a change the netlist cannot see)."""
    real = sheet_rename._plan_nets

    def greedy(session, *a, **k):
        out = real(session, *a, **k)
        sub = session.news[_sub(root).resolve()]
        symbol = next(c for c in sub.children if not c.is_atom and c.name == "symbol")
        write_layer.set_number(sheet_editing._property(symbol, "Value").find_children("at")[0], 0, 99.0)
        return out

    monkeypatch.setattr(sheet_rename, "_plan_nets", greedy)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "did not select" in result["reason"], result
    assert F.snapshot(root) == before


# --------------------------------------------------------------------------- review round 1


def test_a_restore_that_fails_is_reported_not_swallowed(root, tools, monkeypatch):
    real = write_layer.save
    n: list[str] = []

    def flaky(node, path, **kw):
        if Path(path).parent == root.parent:
            n.append(Path(path).name)
            if len(n) >= 2:
                raise write_layer.WriteLayerError("write_failed", "disk full")
        return real(node, path, **kw)

    def no_restore(data, path, **kw):
        raise write_layer.WriteLayerError("write_failed", "disk full")

    monkeypatch.setattr(write_layer, "save", flaky)
    monkeypatch.setattr(write_layer, "save_bytes", no_restore)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["restore_failed"] == ["demo.kicad_sch"], result
    assert "NOT be restored" in result["reason"]


def test_a_reference_rename_restores_the_first_file_when_the_second_fails(root, tools, monkeypatch):
    real = write_layer.save
    calls: list[str] = []

    def flaky(node, path, **kw):
        if Path(path).parent == root.parent:
            calls.append(Path(path).name)
            if len(calls) == 2:
                raise write_layer.WriteLayerError("write_failed", "disk full")
        return real(node, path, **kw)

    def trees():
        return {f: write_layer.serialise(write_layer.load(f), compact=True) for f in (root, _sub(root))}

    before = trees()
    monkeypatch.setattr(write_layer, "save", flaky)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}, {"old": "R10", "new": "R20"}])
    assert result["ok"] is False, result
    monkeypatch.undo()
    assert trees() == before and len(calls) == 2, calls


@pytest.mark.parametrize(("tool", "specs"), [("rename_ref", [{"old": "R1", "new": "R77"}]),
                                             ("rename_net", [{"old": "/LED_ANODE", "new": "ANODE"}])])
def test_a_failed_rename_restores_a_kicad_written_sheet_byte_for_byte(tool, specs, tools, tmp_path, monkeypatch):
    """Issue 183 (former 182 point 6). A sheet as KiCad wrote it, in a layout write_layer.save does not reproduce; the
    reload after the write is made to fail. Mutant: restore through write_layer.save -> the same tree, other bytes."""
    import shutil

    fixtures = Path(__file__).parent / "fixtures"
    for suffix in ("kicad_sch", "kicad_pro"):
        shutil.copy(fixtures / f"simple_led.{suffix}", tmp_path / f"simple_led.{suffix}")
    sch = (tmp_path / "simple_led.kicad_sch").resolve()
    before = sch.read_bytes()
    assert write_layer.serialise(write_layer.load(sch)) + "\n" != before.decode()  # else the test proves nothing
    real_save, real_load = write_layer.save, write_layer.load
    saved: list[Path] = []

    def save(node, path, **kw):
        saved.append(Path(path).resolve())
        return real_save(node, path, **kw)

    def load(path):
        node = real_load(path)
        if Path(path).resolve() == sch and sch in saved:
            node.children.pop()
        return node

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "load", load)
    result = tools[tool](str(sch), specs)
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert sch in saved  # the sheet was written before the failure
    assert sch.read_bytes() == before
