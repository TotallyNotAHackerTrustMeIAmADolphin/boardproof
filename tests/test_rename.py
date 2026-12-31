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

SExp = write_layer.SExp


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


def _texts(path: Path, tag: str) -> list[str]:
    return sorted(c.get_string(0) for c in F.children(path, tag))


def _sub(root: Path) -> Path:
    return root.parent / "sub.kicad_sch"


def _pins(root: Path) -> list[str]:
    sheet = F.children(root, "sheet")[0]
    return sorted(p.get_string(0) for p in sheet.find_children("pin"))


def _power_values(path: Path) -> list[str]:
    return sorted(sheet_editing._property(s, "Value").get_string(1) for s in F.children(path, "symbol")
                  if sheet_editing._property(s, "Reference").get_string(1).startswith("#"))


def _refs(path: Path) -> list[str]:
    return sorted(sheet_editing._property(s, "Reference").get_string(1) for s in F.children(path, "symbol"))


def _entry_refs(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for s in F.children(path, "symbol"):
        for inst in s.find_children("instances"):
            for proj in inst.find_children("project"):
                for e in proj.find_children("path"):
                    out.setdefault(sheet_editing._uuid(s), []).append(e.find_children("reference")[0].get_string(0))
    return out


def _others(path: Path, skip: set[str]) -> list[str]:
    return [write_layer.serialise(c, compact=True) for c in write_layer.load(path).children
            if c.is_atom or sheet_editing._uuid(c) not in skip]


# --------------------------------------------------------------------------- rename_net: scopes


def test_a_root_local_label_is_renamed_everywhere_it_stands(root, tools):
    sub_before = F.snapshot(root)["sub.kicad_sch"]
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "I2C_SDA"}])
    assert result["ok"] is True and result["written"] is True, result
    assert _texts(root, "label") == ["I2C_SDA", "I2C_SDA"]
    # the sheet pin and the child's hierarchical label are wired to the renamed net and keep their own names
    assert _pins(root) == ["CLK", "SDA"] and "SDA" in _texts(_sub(root), "hierarchical_label")
    assert F.snapshot(root)["sub.kicad_sch"] == sub_before and result["files_changed"] == ["demo.kicad_sch"]
    assert F.nets(root) == {"/I2C_SDA": ["R1.2", "R10.1"], "/Sub/CLK": ["R3.2"], "/Sub/LOC": ["R10.2"], "GL": ["R2.1", "R3.1"],
                            "VCC": ["R1.1"], "unconnected-(R2-Pad2)": ["R2.2"]}
    assert result["connectivity"]["changed"] is False and result["count"] == 2
    assert {t["kind"] for t in result["renamed"][0]["targets"]} == {"label"}


def test_a_hierarchical_net_renames_the_label_and_the_sheet_pins_together(root, tools):
    """Mutant: leave the sheet pins out (`_find_targets` without the pins) -> test_the_interface_check_fires..., this one."""
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is True and result["written"] is True, result
    assert _texts(_sub(root), "hierarchical_label") == ["SCL", "SDA"] and _pins(root) == ["SCL", "SDA"]
    assert sorted(result["files_changed"]) == ["demo.kicad_sch", "sub.kicad_sch"]
    assert {t["kind"] for t in result["renamed"][0]["targets"]} == {"hierarchical_label", "sheet_pin"}
    assert F.nets(root)["/Sub/SCL"] == ["R3.2"] and "/Sub/CLK" not in F.nets(root)
    # the pin and its label agree: no pin without a label, no label without a pin
    assert sheet_rename._interface_problems(
        sheet_rename._session(sheet_rename.sheet_authoring._require_tree(root)), {root.resolve(): write_layer.load(root), _sub(root).resolve(): write_layer.load(_sub(root))}) == set()


def test_a_global_net_renames_every_global_label_on_every_sheet(root, tools):
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}])
    assert result["ok"] is True and result["written"] is True, result
    assert _texts(root, "global_label") == ["GLOB"] and _texts(_sub(root), "global_label") == ["GLOB"]
    assert F.nets(root)["GLOB"] == ["R2.1", "R3.1"]


def test_a_power_symbols_value_is_renamed_and_the_library_symbol_is_not(root, tools):
    lib_before = write_layer.serialise(F.children(root, "lib_symbols")[0], compact=True)
    result = tools["rename_net"](str(root), [{"old": "VCC", "new": "+3V3"}])
    assert result["ok"] is True and result["written"] is True, result
    assert _power_values(root) == ["+3V3"]
    assert write_layer.serialise(F.children(root, "lib_symbols")[0], compact=True) == lib_before
    assert F.nets(root)["+3V3"] == ["R1.1"]
    assert result["renamed"][0]["targets"][0]["kind"] == "power_symbol"


def test_a_batch_renames_several_nets_in_one_transaction(root, tools):
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}, {"old": "GL", "new": "GLOB"}, {"old": "/Sub/LOC", "new": "LOCAL"}])
    assert result["ok"] is True and result["written"] is True and result["count"] == 5, result
    names = F.nets(root)
    assert {"/DATA", "GLOB", "/Sub/LOCAL"} <= set(names) and not {"/SDA", "GL", "/Sub/LOC"} & set(names)


def test_a_dry_run_proves_everything_and_writes_nothing(root, tools):
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and "would_rename" in result and "renamed" not in result, result
    assert F.snapshot(root) == before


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


def test_a_label_without_pins_counts_as_an_existing_name(root, tools):
    assert tools["add_labels"](str(root), [{"kind": "label", "x": 120.65, "y": 120.65, "text": "LONE"}])["status"] == "ok"
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "/SDA", "new": "LONE"}]), "name_exists", before, root)


def test_merge_joins_two_nets_on_purpose_and_says_so(root, tools):
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "VCC"}], merge=True)
    assert result["ok"] is True and result["written"] is True, result
    assert result["connectivity"]["changed"] is True
    assert result["connectivity"]["merged"] == [{"from": "GL", "into": "VCC", "pins_joined": ["R1.1"]}]
    assert F.nets(root)["VCC"] == ["R1.1", "R2.1", "R3.1"] and "GL" not in F.nets(root)


def test_a_rename_chain_and_a_swap_are_not_a_merge(root, tools):
    result = tools["rename_net"](str(root), [{"old": "GL", "new": "VCC"}, {"old": "VCC", "new": "GL"}])
    assert result["ok"] is True and result["written"] is True and "merged" not in result["connectivity"], result
    assert F.nets(root)["VCC"] == ["R2.1", "R3.1"] and F.nets(root)["GL"] == ["R1.1"]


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
    assert _changes(result) == {"/SDA": ("Fast,Default", "Default")}, result
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert [(c["net"], c["old_assignment"], c["new_assignment"]) for c in result["net_class_changes"]] == [("/Sub/CLK", ["Fast"], None)], result


def test_a_rule_that_still_matches_does_not_block_and_the_override_lists_the_orphan(root, tools):
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/*"}])
    assert tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])["ok"] is True
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/DATA"}])
    result = tools["rename_net"](str(root), [{"old": "/DATA", "new": "BUS"}], allow_orphaned_net_rules=True)
    assert result["ok"] is True and result["warnings"][-1]["code"] == "net_rule_orphaned", result


def test_a_rename_into_a_net_class_pattern_refuses(root, tools):
    """Issue 183 (former 182 point 2); issue 764: a gained class is a difference like a lost one."""
    _set_project(root, netclass_patterns=[{"netclass": "Power", "pattern": "/PWR_*"}])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "PWR_SDA"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert _changes(result) == {"/SDA": ("Default", "Power,Default")}, result


@pytest.mark.parametrize(("pattern", "old"), [("/S.A", "/SDA"), ("/[S]DA", "/SDA"), ("VCC[0-9]*", "VCC"), ("/SD|NONE", "/SDA")])
def test_a_net_class_pattern_is_also_read_as_a_regex_as_in_kicad(root, tools, pattern, old):
    """KiCad's CTX_NETCLASS match is an anchored regex OR the * ? wildcard (eda_pattern_match.cpp).
    Mutant: wildcard only -> the regex rules are not reported as orphaned."""
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": pattern}])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": old, "new": "DATA"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert _changes(result) == {old: ("Fast,Default", "Default")}, result


def test_a_pattern_outside_the_board_rules_allowlist_is_judged_by_kicad(root, tools):
    """Issue 764: kicad-cli's netlist says which class such a pattern gives, so nothing is guessed."""
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/S(?:D)A"}])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert _changes(result) == {"/SDA": ("Fast,Default", "Default")}, result


def test_a_label_stored_with_an_escaped_slash_is_renamed(root, tools):
    """KiCad's label dialog stores A/B as A{slash}B; both forms carry the net /A{slash}B."""
    assert tools["add_labels"](str(root), [{"kind": "label", "x": 63.5, "y": 105.41, "text": "A{slash}B", "snap": False}])["status"] == "ok"
    assert F.nets(root).get("/A{slash}B") == ["R2.2"]
    result = tools["rename_net"](str(root), [{"old": "/A{slash}B", "new": "AB"}])
    assert result["ok"] is True and result["written"] is True, result
    assert F.nets(root)["/AB"] == ["R2.2"]


def test_a_local_label_text_with_a_slash_is_renamed(root, tools):
    """Issue 183 (former 182 point 3): kicad-cli names the net of label A/B on the root /A{slash}B."""
    assert tools["add_labels"](str(root), [{"kind": "label", "x": 63.5, "y": 105.41, "text": "A/B", "snap": False}])["status"] == "ok"
    old = next(n for n in F.nets(root) if "R2.2" in F.nets(root)[n])
    assert old == "/A{slash}B"
    result = tools["rename_net"](str(root), [{"old": old, "new": "AB"}])
    assert result["ok"] is True and result["written"] is True, result
    assert F.nets(root)["/AB"] == ["R2.2"]


def test_renaming_only_the_global_side_of_a_local_global_pair_is_refused(root, tools):
    """Issue 183 (former 182 point 4): KiCad joins local X and global X; renaming the global one would split them."""
    assert tools["add_labels"](str(root), [{"kind": "label", "x": 63.5, "y": 105.41, "text": "GL", "snap": False}])["status"] == "ok"
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}]), "write_not_verified", before, root)


def test_a_custom_rules_file_that_mentions_the_net_is_a_warning(root, tools, monkeypatch):
    """The text of the rules file is handed in by a patched reader: a test may not write a .kicad_dru by hand."""
    real = sheet_rename._project_rules
    rules = "(version 1) (rule x (condition \"A.NetName == '/SDA'\") (constraint clearance (min 0.3mm)))"
    monkeypatch.setattr(sheet_rename, "_project_rules", lambda tree: (*real(tree)[:2], rules))
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])
    assert result["ok"] is True and [w["code"] for w in result["warnings"]] == ["rules_file_mentions_net", "rules_file_not_checked"], result


def test_an_unreadable_project_file_refuses(root, tools, monkeypatch):
    def boom(text):
        raise ValueError("not json")

    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=boom))
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "GL", "new": "GLOB"}]), "project_file_unreadable", before, root)


def test_a_sheet_pin_name_that_stays_is_not_a_mismatch(root, tools):
    """The root label renamed, the pin SDA stays wired to it: no refusal from the interface check."""
    assert tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])["ok"] is True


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
    # the restore puts the original bytes back through write_layer.restore, not save (issues 183, 866)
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


# --------------------------------------------------------------------------- rename_ref


def test_a_reference_is_renamed_in_the_instance_data_and_the_property(root, tools):
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is True and result["written"] is True, result
    assert "R7" in _refs(root) and "R1" not in _refs(root)
    assert "R7" in sum(_entry_refs(root).values(), []) and "R1" not in sum(_entry_refs(root).values(), [])
    assert F.nets(root)["VCC"] == ["R7.1"] and F.nets(root)["/SDA"] == ["R10.1", "R7.2"]
    assert result["renamed"][0]["units"][0]["reference_property"] == "renamed"
    assert result["connectivity"]["changed"] is False and result["files_changed"] == ["demo.kicad_sch"]


def test_a_reference_on_a_child_sheet_is_renamed_there(root, tools):
    result = tools["rename_ref"](str(root), [{"old": "R10", "new": "R20"}, {"old": "R3", "new": "R30"}])
    assert result["ok"] is True and result["written"] is True and result["files_changed"] == ["sub.kicad_sch"], result
    assert _refs(_sub(root)) == ["R20", "R30"]
    assert F.nets(root)["/Sub/CLK"] == ["R30.2"]


def test_every_unit_of_a_multi_unit_part_on_every_sheet_follows(root, tools):
    spec = {"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "y": 150.0}
    assert tools["add_symbols"](str(root), [{**spec, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["add_symbols"](str(_sub(root)), [{**spec, "x": 150.0, "unit": 2}])["status"] == "ok"
    result = tools["rename_ref"](str(root), [{"old": "U1", "new": "U9"}])
    assert result["ok"] is True and result["written"] is True, result
    assert sorted((u["sheet"], u["unit"]) for u in result["renamed"][0]["units"]) == [("demo.kicad_sch", "1"), ("sub.kicad_sch", "2")]
    assert "U9" in _refs(root) and "U9" in _refs(_sub(root)) and "U1" not in _refs(root) + _refs(_sub(root))
    assert any("U9" in name for name in F.nets(root)), F.nets(root)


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


def test_a_reference_dry_run_writes_nothing(root, tools):
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and "would_rename" in result, result
    assert F.snapshot(root) == before


def _twin_the_sub_sheet(root: Path) -> None:
    """Use sub.kicad_sch a second time (sheet Sub2); its symbols get a second instance entry with the references R11 and R4."""
    top = write_layer.load(root)
    root_uuid = top.find_children("uuid")[0].get_string(0)
    sheet = next(c for c in top.children if not c.is_atom and c.name == "sheet")
    twin = copy.deepcopy(sheet)
    twin_uuid = "99999999-9999-4999-8999-999999999999"
    write_layer.set_string(twin.find_children("uuid")[0], 0, twin_uuid)
    for prop in twin.find_children("property"):
        if prop.get_string(0) == "Sheetname":
            write_layer.set_string(prop, 1, "Sub2")
    for n, pin in enumerate(twin.find_children("pin")):
        write_layer.set_string(pin.find_children("uuid")[0], 0, f"99999999-9999-4999-8999-99999999990{n}")
    top.children.insert(top.children.index(sheet) + 1, twin)
    write_layer.save(top, root)
    sheet_uuid = sheet.find_children("uuid")[0].get_string(0)
    sub = write_layer.load(_sub(root))
    for symbol in sub.children:
        if symbol.is_atom or symbol.name != "symbol":
            continue
        for inst in symbol.find_children("instances"):
            project = inst.find_children("project")[0]
            entry = next(e for e in project.find_children("path") if e.get_string(0) == f"/{root_uuid}/{sheet_uuid}")
            second = copy.deepcopy(entry)
            write_layer.set_string(second, 0, f"/{root_uuid}/{twin_uuid}")
            write_layer.set_string(second.find_children("reference")[0], 0, {"R10": "R11", "R3": "R4"}[entry.find_children("reference")[0].get_string(0)])
            project.children.append(second)
    write_layer.save(sub, _sub(root))


def test_a_sheet_used_twice_renames_only_the_use_that_carries_the_old_reference(root, tools):
    """Mutant: rename every entry of the symbol (not only the one at the use's path) -> R11 would become R20 too."""
    _twin_the_sub_sheet(root)
    result = tools["rename_ref"](str(root), [{"old": "R10", "new": "R20"}])
    assert result["ok"] is True and result["written"] is True, result
    entries = sorted(sum(_entry_refs(_sub(root)).values(), []))
    assert entries == ["R11", "R20", "R3", "R4"], entries
    assert [u["sheet_use"] for u in result["renamed"][0]["units"]] == [result["renamed"][0]["units"][0]["sheet_use"]] and len(result["renamed"][0]["units"]) == 1


def test_instance_data_that_cannot_be_shown_refuses(root, tools):
    """Mutant: write the Reference property only when the instance entry is missing -> the netlist would keep R1."""
    top = write_layer.load(root)
    symbol = next(c for c in top.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "R1")
    symbol.children[:] = [c for c in symbol.children if c.is_atom or c.name != "instances"]
    write_layer.save(top, root)
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}])
    assert result["ok"] is False and result["code"] in ("instance_data_unproven", "write_not_verified"), result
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


# --------------------------------------------------------------------------- review round 1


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


def test_a_resistor_whose_value_is_the_net_name_is_not_a_power_symbol(root, tools):
    """Mutant: any symbol whose Value is the text counts as a power symbol."""
    assert tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 152.4, "y": 152.4, "ref": "R9", "value": "VCC"}])["status"] == "ok"
    result = tools["rename_net"](str(root), [{"old": "VCC", "new": "X"}])
    assert result["ok"] is True and result["written"] is True, result
    values = {sheet_editing._ref(s): sheet_editing._property(s, "Value").get_string(1) for s in F.children(root, "symbol")}
    assert values["R9"] == "VCC" and values["#PWR01"] == "X"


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
    monkeypatch.setattr(write_layer, "restore", no_restore)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is False and result["code"] == "restore_failed" and result["restore_failed"] == ["demo.kicad_sch"], result
    assert result["written"] is True and "NOT be put back" in result["reason"]
    copy = Path(result["old_content"]["demo.kicad_sch"])
    assert copy.is_file() and str(copy) in result["reason"]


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


def test_an_unannotated_old_reference_is_refused_with_its_own_reason(root, tools):
    result = tools["rename_ref"](str(root), [{"old": "R?", "new": "R7"}])
    assert result["ok"] is False and result["code"] == "invalid_spec" and "unannotated" in result["reason"], result


def _duplicate_refs(monkeypatch, before: list[str], after: list[str]) -> None:
    """Add two parts both named D9 to kicad-cli's components: values ``before`` on the netlist before the edit, ``after`` on the one after it."""
    real = sheet_rename._nets_and_components

    def fake(tree, replace):
        nets, comps = real(tree, replace)
        values = before if replace is None else after
        return nets, comps + [{"ref": "D9", "value": v, "fields": {}} for v in values]

    monkeypatch.setattr(sheet_rename, "_nets_and_components", fake)


def test_duplicate_references_are_compared_as_a_multiset_not_collapsed(root, tools, monkeypatch):
    """Issue 183, former 182 point 5. Mutant: key the table by reference -> a duplicate is refused or its change is missed."""
    _duplicate_refs(monkeypatch, ["1k", "2k"], ["1k", "2k"])
    assert tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}], dry_run=True)["ok"] is True
    monkeypatch.undo()
    _duplicate_refs(monkeypatch, ["2k", "1k"], ["1k", "1k"])
    for name, spec in (("rename_ref", {"old": "R1", "new": "R7"}), ("rename_net", {"old": "/Sub/CLK", "new": "SCL"})):
        result = tools[name](str(root), [spec], dry_run=True)
        assert result["ok"] is False and result["code"] == "write_not_verified", (name, result)
    for before, after in ((["1k"], ["1k", "1k"]), (["1k", "1k"], ["1k"])):  # a duplicate added or removed
        monkeypatch.undo()
        _duplicate_refs(monkeypatch, before, after)
        result = tools["rename_ref"](str(root), [{"old": "R1", "new": "R7"}], dry_run=True)
        assert result["ok"] is False and result["code"] == "write_not_verified", (before, after, result)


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


# --------------------------------------------------------------------------- issue 458: follow_sheet_pins


def test_follow_sheet_pins_renames_sheet_pin_and_hier_label(root, tools):
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "I2C_SDA"}], follow_sheet_pins=True)
    assert result["ok"] is True and result["written"] is True, result
    assert _texts(root, "label") == ["I2C_SDA", "I2C_SDA"]
    assert _pins(root) == ["CLK", "I2C_SDA"]
    assert sorted(_texts(_sub(root), "hierarchical_label")) == ["CLK", "I2C_SDA"]
    assert sorted(result["files_changed"]) == ["demo.kicad_sch", "sub.kicad_sch"]
    assert F.nets(root) == {
        "/I2C_SDA": ["R1.2", "R10.1"],
        "/Sub/CLK": ["R3.2"],
        "/Sub/LOC": ["R10.2"],
        "GL": ["R2.1", "R3.1"],
        "VCC": ["R1.1"],
        "unconnected-(R2-Pad2)": ["R2.2"],
    }


def test_follow_sheet_pins_dry_run_writes_nothing(root, tools):
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "I2C_SDA"}], follow_sheet_pins=True, dry_run=True)
    assert result["ok"] is True and result["written"] is False and result["dry_run"] is True, result
    kinds = {t["kind"] for t in result["would_rename"][0]["targets"]}
    assert kinds == {"label", "sheet_pin", "hierarchical_label"}
    assert F.snapshot(root) == before


def test_follow_sheet_pins_follows_wire_segments_and_mismatched_pin_name(root, tools):
    # Add a wire from sheet pin CLK to a local label ROOT_CLK at the far end.
    top = write_layer.load(root)
    sheet = next(c for c in top.children if not c.is_atom and c.name == "sheet")
    clk_pin = next(p for p in sheet.find_children("pin") if p.get_string(0) == "CLK")
    px, py, _a = sheet_editing._at(clk_pin)
    end_x = round(px + 5.08, 4)
    added = tools["add_wires"](str(root), [{"p1": [px, py], "p2": [end_x, py], "snap": False}])
    assert added["status"] == "ok", added
    assert tools["add_labels"](str(root), [{"kind": "label", "x": end_x, "y": py, "text": "ROOT_CLK", "snap": False, "stub": False}])["status"] == "ok"
    result = tools["rename_net"](str(root), [{"old": "/ROOT_CLK", "new": "EXT_CLK"}], follow_sheet_pins=True)
    assert result["ok"] is True and result["written"] is True, result
    assert _pins(root) == ["EXT_CLK", "SDA"]
    assert sorted(_texts(_sub(root), "hierarchical_label")) == ["EXT_CLK", "SDA"]
    targets = {(t["kind"], t["from"], t["to"]) for t in result["renamed"][0]["targets"]}
    assert ("sheet_pin", "CLK", "EXT_CLK") in targets
    assert ("hierarchical_label", "CLK", "EXT_CLK") in targets
    assert F.nets(root)["/EXT_CLK"] == ["R3.2"]


def test_follow_sheet_pins_refuses_reused_sheet(root, tools):
    top = write_layer.load(root)
    sheet = next(c for c in top.children if not c.is_atom and c.name == "sheet")
    twin = copy.deepcopy(sheet)
    write_layer.set_string(twin.find_children("uuid")[0], 0, "00000000-0000-0000-0000-000000000099")
    write_layer.set_string(sheet_editing._property(twin, "Sheetname"), 1, "Sub2")
    sheet_editing._set_at(twin, 152.4, 50.8)
    top.children.insert(top.children.index(sheet) + 1, twin)
    write_layer.save(top, root)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "I2C_SDA"}], follow_sheet_pins=True)
    _refuses(result, "sheet_used_more_than_once", before, root)


def test_follow_sheet_pins_and_update_net_rules_reject_non_bool(root, tools):
    before = F.snapshot(root)
    for kw in ({"follow_sheet_pins": "yes"}, {"update_net_rules": 1}):
        result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], **kw)
        _refuses(result, "invalid_spec", before, root)


# --------------------------------------------------------------------------- issue 458: update_net_rules


def test_update_net_rules_updates_exact_pattern_and_assignment(root, tools):
    _set_project(
        root,
        netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}, {"netclass": "Other", "pattern": "/Sub/LOC"}],
        netclass_assignments={"/SDA": "Fast", "/Sub/LOC": "Other"},
    )
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
    assert result["ok"] is True and result["written"] is True, result
    assert "demo.kicad_pro" in result["files_changed"]
    assert result["updated_net_rules"] == [
        {"rule": "netclass_pattern", "netclass": "Fast", "from": "/SDA", "to": "/DATA"},
        {"rule": "netclass_assignment", "from": "/SDA", "to": "/DATA"},
    ]
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_patterns"] == [
        {"netclass": "Fast", "pattern": "/DATA"},
        {"netclass": "Other", "pattern": "/Sub/LOC"},
    ]
    assert pro["net_settings"]["netclass_assignments"] == {"/DATA": "Fast", "/Sub/LOC": "Other"}
    assert F.nets(root)["/DATA"] == ["R1.2", "R10.1"]


def test_update_net_rules_handles_swap_cleanly(root, tools):
    _set_project(
        root,
        netclass_patterns=[{"netclass": "Fast", "pattern": "/Sub/CLK"}, {"netclass": "Fast", "pattern": "/Sub/LOC"}],
        netclass_assignments={"/Sub/CLK": "Fast", "/Sub/LOC": "Slow"},
    )
    result = tools["rename_net"](
        str(root),
        [{"old": "/Sub/CLK", "new": "LOC"}, {"old": "/Sub/LOC", "new": "CLK"}],
        update_net_rules=True,
    )
    assert result["ok"] is True and result["written"] is True, result
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_patterns"] == [
        {"netclass": "Fast", "pattern": "/Sub/LOC"},
        {"netclass": "Fast", "pattern": "/Sub/CLK"},
    ]
    assert pro["net_settings"]["netclass_assignments"] == {"/Sub/LOC": "Fast", "/Sub/CLK": "Slow"}


def test_update_net_rules_refuses_non_exact_regex_or_wildcard_pattern(root, tools):
    for pat in ("/SD*", "/S.A"):
        _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": pat}])
        before = F.snapshot(root)
        result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
        _refuses(result, "net_rule_orphaned", before, root)
        assert [c["net"] for c in result["net_class_changes"]] == ["/SDA"], result


def test_update_net_rules_refuses_new_name_with_regex_special_chars(root, tools):
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA+1"}], update_net_rules=True)
    _refuses(result, "net_rule_orphaned", before, root)


def test_update_net_rules_dry_run_writes_nothing(root, tools):
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True, dry_run=True)
    assert result["ok"] is True and result["written"] is False and result["dry_run"] is True, result
    assert "demo.kicad_pro" in result["files_changed"]
    assert "updated_net_rules" not in result  # nothing was updated: a dry run says what it would do (issue 764)
    assert result["would_update_net_rules"] == [{"rule": "netclass_pattern", "netclass": "Fast", "from": "/SDA", "to": "/DATA"}]
    assert F.snapshot(root) == before


def test_update_net_rules_corrupted_project_write_fires_write_not_verified(root, tools, monkeypatch):
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    before = F.snapshot(root)
    real_save_project = write_layer.save_project

    def corrupt_save(data, path, *, verify=None):
        if Path(path).resolve() != root.resolve().with_suffix(".kicad_pro"):
            return real_save_project(data, path, verify=verify)
        bad = copy.deepcopy(data)
        bad["net_settings"]["netclass_patterns"][0]["pattern"] = "/WRONG"
        return real_save_project(bad, path, verify=verify)

    monkeypatch.setattr(write_layer, "save_project", corrupt_save)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert root.with_suffix(".kicad_pro").read_bytes() == before["demo.kicad_pro"]


def test_update_net_rules_failure_restores_written_sheet_byte_for_byte(root, tools, monkeypatch):
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    before = F.snapshot(root)

    def boom(data, path, *, verify=None):
        raise write_layer.WriteLayerError("io_error", "simulated disk error writing .kicad_pro")

    monkeypatch.setattr(write_layer, "save_project", boom)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
    monkeypatch.undo()
    assert result["ok"] is False, result
    assert F.snapshot(root) == before


def test_update_net_rules_refuses_when_project_file_is_locked_in_kicad(root, tools):
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    lock = root.parent / f"~{root.with_suffix('.kicad_pro').name}.lck"
    lock.write_text("locked\n", encoding="utf-8")
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
    assert result["ok"] is False and result["code"] == "file_open_in_kicad", result
    assert F.snapshot(root) == before


def test_update_net_rules_handles_swap_with_assignments_only(root, tools):
    """Round 0 BLOCKS 1: swap with netclass_assignments only must still update .kicad_pro."""
    _set_project(root, netclass_patterns=[], netclass_assignments={"/Sub/CLK": "Fast", "/Sub/LOC": "Slow"})
    result = tools["rename_net"](
        str(root),
        [{"old": "/Sub/CLK", "new": "LOC"}, {"old": "/Sub/LOC", "new": "CLK"}],
        update_net_rules=True,
    )
    assert result["ok"] is True and result["written"] is True, result
    assert "demo.kicad_pro" in result["files_changed"]
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_assignments"] == {"/Sub/LOC": "Fast", "/Sub/CLK": "Slow"}


def test_update_net_rules_merge_reports_dropped_assignment(root, tools):
    """Round 0 BLOCKS 2: merging into a net that already has an assignment must never silently drop the source entry.
    Only an entry of the same class is dropped (issue 764)."""
    _set_project(root, netclass_patterns=[], netclass_assignments={"/Sub/CLK": "Fast", "/Sub/LOC": "Fast"})
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "LOC"}], merge=True, update_net_rules=True)
    assert result["ok"] is True and result["written"] is True, result
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_assignments"] == {"/Sub/LOC": "Fast"}
    assert result["updated_net_rules"] == [{"rule": "netclass_assignment", "from": "/Sub/CLK", "to": "/Sub/LOC", "deduplicated": True}], result


def test_update_net_rules_sheet_reload_failure_restores_project_file(root, tools, monkeypatch):
    """Round 0 FOLLOW-UP 1: sheet reload failure after .kicad_pro write must restore .kicad_pro byte-for-byte."""
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    before = F.snapshot(root)
    real_save_project = write_layer.save_project
    real_load = write_layer.load
    pro_written = False

    def spy_save_project(data, path, *, verify=None):
        nonlocal pro_written
        pro_written = True
        return real_save_project(data, path, verify=verify)

    def bad_reload(path):
        node = real_load(path)
        if pro_written and Path(path).resolve() == root.resolve():
            node.children.pop()
        return node

    monkeypatch.setattr(write_layer, "save_project", spy_save_project)
    monkeypatch.setattr(write_layer, "load", bad_reload)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert pro_written is True
    assert F.snapshot(root) == before


def test_update_net_rules_corrupted_reload_returns_write_not_verified(root, tools, monkeypatch):
    """Round 0 FOLLOW-UP 3: invalid JSON on post-write .kicad_pro reload returns write_not_verified and restores."""
    _set_project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/SDA"}])
    before = F.snapshot(root)
    pro_path = root.with_suffix(".kicad_pro").resolve()
    real_read_text = Path.read_text
    real_save_project = write_layer.save_project
    written = False

    def spy_save(data, path, *, verify=None):
        nonlocal written
        out = real_save_project(data, path, verify=verify)
        written = written or Path(path).resolve() == pro_path
        return out

    def corrupt_after_write(self, *args, **kwargs):
        if written and self.resolve() == pro_path:
            return "{not json"
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(write_layer, "save_project", spy_save)
    monkeypatch.setattr(Path, "read_text", corrupt_after_write)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], update_net_rules=True)
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert F.snapshot(root) == before


def test_update_net_rules_with_allow_orphaned_updates_exact_and_warns_non_exact(root, tools):
    """Round 0 FOLLOW-UP 4: exact pattern updated, non-exact kept and warned when both flags are true."""
    _set_project(
        root,
        netclass_patterns=[
            {"netclass": "Fast", "pattern": "/SDA"},
            {"netclass": "Wild", "pattern": "/SD*"},
        ],
    )
    result = tools["rename_net"](
        str(root),
        [{"old": "/SDA", "new": "DATA"}],
        update_net_rules=True,
        allow_orphaned_net_rules=True,
    )
    assert result["ok"] is True and result["written"] is True, result
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_patterns"] == [
        {"netclass": "Fast", "pattern": "/DATA"},
        {"netclass": "Wild", "pattern": "/SD*"},
    ]
    orphaned_warnings = [w for w in result["warnings"] if w["code"] == "net_rule_orphaned"]
    assert orphaned_warnings and [(c["net"], c["old_class"], c["new_class"]) for c in orphaned_warnings[0]["changes"]] == [
        ("/SDA", "Fast,Wild,Default", "Fast,Default")
    ], result




def test_follow_sheet_pins_refuses_a_wired_sheet_symbol_without_a_file(root, tools, monkeypatch):
    """Mutant: skip such a sheet symbol instead -> its pin keeps the old name and nothing says why."""
    monkeypatch.setattr(sheet_rename, "_sheet_file", lambda *_a: None)
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], follow_sheet_pins=True)
    _refuses(result, "sheet_path_unresolved", before, root)


def test_update_net_rules_holds_the_path_lock_of_the_project_file(root, tools, monkeypatch):
    """Mutant: lock the sheets only -> another call of this server could write the project file in between."""
    seen: list[set] = []
    real = write_layer.path_lock
    monkeypatch.setattr(write_layer, "path_lock", lambda files: seen.append({Path(f) for f in files}) or real(files))
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}], dry_run=True)
    assert result["ok"] is True and root.resolve().with_suffix(".kicad_pro") in seen[0], seen


def test_the_project_file_check_names_a_change_outside_the_net_rules():
    old = {"net_settings": {"netclass_patterns": []}, "board": {"a": 1}}
    new = {"net_settings": {"netclass_patterns": []}, "board": {"a": 2}}
    assert sheet_rename._verify_project_data(old, new, new) == ["unexpected project file change at /board/a"]


# --------------------------------------------------------------------------- issue 764: one proof for every net rule


def _changes(result: dict) -> dict[str, tuple[str, str]]:
    return {c["net"]: (c["old_class"], c["new_class"]) for c in result["net_class_changes"]}


@pytest.mark.parametrize(("name", "bystander"), [("V.1", "V_1"), ("CS*", "CS1")])
def test_a_rewritten_pattern_that_another_net_matched_refuses(root, tools, name, bystander):
    assert tools["rename_net"](str(root), [{"old": "/Sub/LOC", "new": name}, {"old": "/Sub/CLK", "new": bystander}])["ok"] is True
    _set_project(root, netclass_patterns=[{"netclass": "HV", "pattern": f"/Sub/{name}"}])
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": f"/Sub/{name}", "new": "X"}], update_net_rules=True)
    _refuses(result, "net_rule_orphaned", before, root)
    assert _changes(result) == {f"/Sub/{bystander}": ("HV,Default", "Default")}, result


@pytest.mark.parametrize("update", [False, True])
def test_a_merge_of_two_assigned_classes_refuses_and_names_both(root, tools, update):
    _set_project(root, netclass_assignments={"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"]})
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "LOC"}], merge=True, update_net_rules=update)
    _refuses(result, "net_rule_orphaned", before, root)
    assert "HV" in result["reason"] and "LV" in result["reason"], result


def test_a_merge_of_two_assigned_classes_is_never_deduplicated(root, tools):
    _set_project(root, netclass_assignments={"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"]})
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "LOC"}], merge=True, update_net_rules=True,
                                 allow_orphaned_net_rules=True)
    assert result["ok"] is True and not [u for u in result.get("updated_net_rules", []) if u.get("deduplicated")], result
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_assignments"] == {"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"]}


def test_a_swap_that_exchanges_assigned_classes_refuses(root, tools):
    _set_project(root, netclass_assignments={"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"]})
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "LOC"}, {"old": "/Sub/LOC", "new": "CLK"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert {c["net"] for c in result["net_class_changes"]} == {"/Sub/CLK", "/Sub/LOC"}, result


def test_a_netlist_that_states_no_class_refuses(root, tools, monkeypatch):
    monkeypatch.setattr(sheet_editing, "net_classes_of", lambda parsed: {})
    before = F.snapshot(root)
    _refuses(tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}]), "net_rules_unproven", before, root)


def test_a_custom_rule_condition_is_reported_as_not_checked(root, tools, monkeypatch):
    real = sheet_rename._project_rules
    rules = ("(version 1) (rule hv (condition \"A.NetName == '/Sub/CL*'\") (constraint clearance (min 3mm)))"
             " (rule v (condition \"A.Type == 'via'\") (constraint clearance (min 1mm)))")
    monkeypatch.setattr(sheet_rename, "_project_rules", lambda tree: (*real(tree)[:2], rules))
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "SCL"}])
    assert result["ok"] is True, result
    (warning,) = result["warnings"]
    assert warning["code"] == "rules_file_not_checked" and warning["conditions"] == [
        {"rule": "hv", "condition": "A.NetName == '/Sub/CL*'"}], result
    assert "not checked" in result["note"] and "/Sub/CL*" in result["note"], result


def test_an_assignment_of_a_bus_member_in_the_old_name_is_not_proven(root, tools):
    for sheet in (root, _sub(root)):  # as KiCad would have saved it: add_labels refuses a bus-like name
        tree = write_layer.load(sheet)
        for label in (c for c in tree.children if not c.is_atom and c.name == "global_label"):
            write_layer.set_string(label, 0, "A{CS}")
        write_layer.save(tree, sheet)
    _set_project(root, netclass_assignments={"CS": ["HV"]})
    before = F.snapshot(root)
    result = tools["rename_net"](str(root), [{"old": "A{CS}", "new": "PLAIN"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert "bus group" in result["reason"], result


def test_a_custom_rules_assertion_is_reported_as_not_checked(root, tools, monkeypatch):
    real = sheet_rename._project_rules
    rules = "(version 1) (rule a (constraint assertion \"A.NetName != '/Other'\"))"
    monkeypatch.setattr(sheet_rename, "_project_rules", lambda tree: (*real(tree)[:2], rules))
    result = tools["rename_net"](str(root), [{"old": "/SDA", "new": "DATA"}])
    (warning,) = result["warnings"]
    assert warning["code"] == "rules_file_not_checked" and warning["conditions"] == [
        {"rule": "a", "condition": "A.NetName != '/Other'"}], result


def test_two_renamed_nets_of_different_assigned_classes_lose_no_entry(root, tools):
    _set_project(root, netclass_assignments={"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"]})
    result = tools["rename_net"](str(root), [{"old": "/Sub/CLK", "new": "Z"}, {"old": "/Sub/LOC", "new": "Z"}],
                                 merge=True, update_net_rules=True, allow_orphaned_net_rules=True)
    assert result["ok"] is True and "updated_net_rules" not in result, result
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_assignments"] == {"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"]}


def test_a_conflict_on_one_name_does_not_hold_back_an_unrelated_assignment(root, tools):
    _set_project(root, netclass_assignments={"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"], "/SDA": ["MV"]})
    result = tools["rename_net"](
        str(root), [{"old": "/Sub/CLK", "new": "Z"}, {"old": "/Sub/LOC", "new": "Z"}, {"old": "/SDA", "new": "DATA"}],
        merge=True, update_net_rules=True, allow_orphaned_net_rules=True)
    assert result["ok"] is True, result
    assert result["updated_net_rules"] == [{"rule": "netclass_assignment", "from": "/SDA", "to": "/DATA"}], result
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["net_settings"]["netclass_assignments"] == {"/Sub/CLK": ["HV"], "/Sub/LOC": ["LV"], "/DATA": ["MV"]}


def test_an_entry_that_would_land_on_a_held_back_name_is_held_back_too():
    """Mutant: one pass only -> C is moved onto A, which keeps its own entry, and one of the two is dropped."""
    values = {"A": ["HV"], "B": ["LV"], "C": ["MV"]}
    assert sheet_rename._held_assignments(values, {"A": "Z", "B": "Z", "C": "A"}) == {"A", "B", "C"}
    assert sheet_rename._held_assignments(values, {"A": "B", "B": "A"}) == set()


def test_an_entry_moved_onto_a_held_back_name_of_the_same_value_is_reported_as_deduplicated(root):
    _set_project(root, netclass_assignments={"A": ["HV"], "B": ["HV"], "C": ["LV"]})
    session = sheet_rename._session(sheet_rename.sheet_authoring._require_tree(root))
    updated = sheet_rename._plan_project_rule_updates(session, {"A": "B", "B": "C"})  # B is held back: C has another value
    assert updated == [{"rule": "netclass_assignment", "from": "A", "to": "B", "deduplicated": True}]
    assert session.pro_new_data["net_settings"]["netclass_assignments"] == {"B": ["HV"], "C": ["LV"]}


# --------------------------------------------------------------------------- issue 770: the same proof in rename_ref


@pytest.mark.parametrize("rules", [{"netclass_patterns": [{"netclass": "HV", "pattern": "unconnected-(R2-*"}]},
                                   {"netclass_assignments": {"unconnected-(R2-Pad2)": ["HV"]}}])
def test_a_reference_rename_that_takes_an_automatic_net_out_of_its_class_refuses(root, tools, rules):
    """Red before issue 770: ok with no word, and the net was Default afterwards."""
    _set_project(root, **rules)
    before = F.snapshot(root)
    result = tools["rename_ref"](str(root), [{"old": "R2", "new": "R7"}])
    _refuses(result, "net_rule_orphaned", before, root)
    assert [(c["net"], c["new_name"]) for c in result["net_class_changes"]] == [("unconnected-(R2-Pad2)", "unconnected-(R7-Pad2)")], result
    allowed = tools["rename_ref"](str(root), [{"old": "R2", "new": "R7"}], allow_orphaned_net_rules=True, dry_run=True)
    assert allowed["ok"] is True and allowed["warnings"][0]["code"] == "net_rule_orphaned" and "net_rule_orphaned" in allowed["note"], allowed


def test_a_reference_rename_names_the_custom_rules_it_did_not_check(root, tools, monkeypatch):
    real = sheet_rename._project_rules
    rules = "(version 1) (rule r (condition \"A.NetName == 'unconnected-*'\") (constraint clearance (min 1mm)))"
    monkeypatch.setattr(sheet_rename, "_project_rules", lambda tree: (*real(tree)[:2], rules))
    result = tools["rename_ref"](str(root), [{"old": "R2", "new": "R7"}], dry_run=True)
    assert result["ok"] is True and [w["code"] for w in result["warnings"]] == ["rules_file_not_checked"], result
    assert "A.NetName" in result["note"], result


def test_the_automatic_names_follow_their_pins_through_new_references():
    pins = frozenset({("R1", "2")})
    before = {"unconnected-(R1-Pad2)": pins, "unconnected-(R1-Pad2)_1": pins, "/A": pins, "unconnected-(R9-Pad1)": frozenset()}
    after = {"unconnected-(R1-Pad2)": pins, "unconnected-(R2-Pad2)": frozenset({("R2", "2")}), "/A": pins}
    both = {"unconnected-(R1-Pad2)", "unconnected-(R2-Pad2)"}
    assert sheet_rename._auto_renames(before, after, {"R2": "R1"}) == {"unconnected-(R1-Pad2)": both, "unconnected-(R1-Pad2)_1": both}


def test_a_subscript_is_no_bus_group_and_a_group_needs_an_assigned_member(root, tools):
    """Review 1 of ticket 770. Red before: any ``{..}`` with any assignment was "not judged"."""
    nets = sheet_rename._Nets()
    for name in ("unconnected-(U1-V_{CC}-Pad1)", "/A/V^{CC}", "/A/D{x}"):
        nets[name] = frozenset()
    nets.classes = dict.fromkeys(nets, "Default")
    nets.classes.update({n.replace("U1", "U9").replace("/A/", "/Z/"): "Default" for n in nets})
    after = sheet_rename._Nets({n.replace("U1", "U9").replace("/A/", "/Z/"): v for n, v in nets.items()})
    after.classes = nets.classes
    mapping = {n: n.replace("U1", "U9").replace("/A/", "/Z/") for n in nets}
    unrelated = {"net_settings": {"netclass_assignments": {"/nothing": ["Fast"], "CC": ["Fast"]}}}
    assert sheet_rename._class_changes(mapping, nets, after, unrelated, unrelated) == []
    member = {"net_settings": {"netclass_assignments": {"x": ["Fast"]}}}
    assert [c["net"] for c in sheet_rename._class_changes(mapping, nets, after, member, member)] == ["/A/D{x}"]
    # a vector, and a vector or group inside a group, are never judged: their members are not read here
    for name in ("/A/D[0..3]", "/A/E{F{y}}", "/A/G{H[0..1]}"):
        one, two = sheet_rename._Nets({name: frozenset()}), sheet_rename._Nets({"/Z/n": frozenset()})
        one.classes, two.classes = {name: "Default"}, {"/Z/n": "Default"}
        assert sheet_rename._class_changes({name: "/Z/n"}, one, two, unrelated, unrelated), name
