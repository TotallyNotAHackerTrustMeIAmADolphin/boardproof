"""propose_rename_project / confirm_rename_project (issue 557).

The small project is ``rename_fixture`` (root ``demo``, sub-sheet ``sub.kicad_sch``, a blank board) with a .kicad_prl
and a .kicad_dru; the KiCad-written oracle is the installed demo ``complex_hierarchy`` (a sheet used twice, a routed
board with footprints that name the root sheet, a symbol library that carries the project's name).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from boardproof import kicad_cli, project_rename, write_layer
from tests import _kicad_faults as faults
from tests import rename_fixture

RULES = b'(version 1)\n(rule "wide"\n  (condition "A.NetClass == \'HV\'")\n  (constraint clearance (min 0.5mm)))\n'


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    root = rename_fixture.build(tmp_path_factory.mktemp("rename_project"))
    write_layer.save_bytes(RULES, root.with_suffix(".kicad_dru"), verify=lambda t: write_layer.same_bytes(t, RULES))
    write_layer.save_project({"meta": {"filename": "demo.kicad_prl", "version": 5},
                              "project": {"files": [{"name": "demo.kicad_sch", "open": True}, {"name": "demo.txt"}]}},
                             root.with_suffix(".kicad_prl"))
    return root


@pytest.fixture
def root(_template, tmp_path) -> Path:
    return rename_fixture.copy_of(_template, tmp_path / "proj")


@pytest.fixture
def tools() -> dict:
    return rename_fixture.tools()


@pytest.fixture
def canned(monkeypatch) -> None:
    """Fixed ERC and DRC reports (4 s each for real), for the tests that are about something else; the netlist stays real."""
    finding = {"type": "pin_not_connected", "severity": "error", "description": "old", "items": []}
    monkeypatch.setattr(kicad_cli, "run_erc", lambda path: {
        "source": Path(path).name, "sheets": [{"path": "/", "uuid_path": "/1", "violations": [dict(finding)]}]})
    monkeypatch.setattr(kicad_cli, "run_drc", lambda path, **kwargs: {
        "source": Path(path).name, "violations": [dict(finding)], "unconnected_items": [], "schematic_parity": []})


def _tree(folder: Path) -> dict[str, bytes | None]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() else None for p in sorted(folder.rglob("*"))}


def _propose(tools, root: Path, new: str = "renamed") -> dict:
    return tools["propose_rename_project"](str(root.parent), new)


def _refused(tools, root: Path, code: str, new: str = "renamed") -> dict:
    before = _tree(root.parent)
    result = _propose(tools, root, new)
    assert (result["ok"], result["written"], result["code"]) == (False, False, code), result
    assert "revision_token" not in result
    assert _tree(root.parent) == before
    return result


def _second_project(root: Path, name: str, sheet: str) -> Path:
    """Another project's root sheet beside the first one, whose one sheet symbol loads ``sheet``."""
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        for prop in node.find_children("property"):
            if prop.get_string(0) == "Sheetfile":
                write_layer.set_string(prop, 1, sheet)
    other = root.parent / "more" / f"{name}.kicad_sch"
    other.parent.mkdir(exist_ok=True)
    write_layer.save(tree, other)
    return other


# --------------------------------------------------------------------------- refusals write nothing


@pytest.mark.parametrize("name", ["a ", "${X}"])
def test_a_name_that_cannot_be_a_project_name_is_refused(root, tools, name):
    _refused(tools, root, "invalid_name", name)


def test_a_case_only_rename_is_refused(root, tools):
    _refused(tools, root, "case_only_rename", "Demo")


@pytest.mark.parametrize("taken", ["renamed.kicad_prl", "Renamed.kicad_pro"])
def test_an_existing_target_is_refused(root, tools, taken):
    write_layer.save_project({}, root.parent / taken)
    before = _tree(root.parent)
    result = tools["propose_rename_project"](str(root.with_suffix(".kicad_pro")), "renamed")
    assert (result["ok"], result["code"], result["files"]) == (False, "target_exists", [taken])
    assert _tree(root.parent) == before


def test_a_folder_with_no_or_two_projects_is_refused(root, tools):
    write_layer.save_project({}, root.parent / "second.kicad_pro")
    _refused(tools, root, "several_projects")
    root.with_suffix(".kicad_pro").unlink()
    (root.parent / "second.kicad_pro").unlink()
    _refused(tools, root, "project_not_found")


def test_a_missing_root_sheet_is_refused(root, tools):
    root.unlink()
    _refused(tools, root, "no_root_sheet")


@pytest.mark.parametrize("damage", ["missing", "broken"])
def test_an_incomplete_sheet_tree_is_refused(root, tools, damage):
    sub = root.parent / "sub.kicad_sch"
    if damage == "broken":
        faults.rewrite_bytes(sub, lambda data: data[:30])
    else:
        sub.unlink()
    _refused(tools, root, "sheet_tree_incomplete")


def test_another_top_level_sheet_is_refused(root, tools):
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    data.setdefault("schematic", {})["top_level_sheets"] = [{"filename": "demo.kicad_sch"}, {"filename": "sub.kicad_sch"}]
    write_layer.save_project(data, project)
    _refused(tools, root, "several_top_level_sheets")


@pytest.mark.parametrize("text", ['{"a": 1, "a": 2}'])
def test_an_unreadable_project_file_is_refused(root, tools, text):
    faults.rewrite_bytes(root.with_suffix(".kicad_pro"), lambda data: text.encode())
    _refused(tools, root, "project_file_unreadable")


def test_a_same_named_sheet_of_a_project_copy_is_not_shared(root, tools, canned):
    """A revision folder whose root loads its own sub.kicad_sch shares nothing."""
    (root.parent / "more").mkdir()
    write_layer.save(write_layer.load(root.parent / "sub.kicad_sch"), root.parent / "more" / "sub.kicad_sch")
    _second_project(root, "demo", "sub.kicad_sch")
    assert _propose(tools, root)["ok"] is True


def test_an_unreadable_schematic_that_names_a_sheet_is_refused(root, tools):
    stray = _second_project(root, "stray", "../sub.kicad_sch")
    faults.rewrite_bytes(stray, lambda data: data[:-5])
    _refused(tools, root, "sheet_unreadable")


def test_instance_data_for_the_new_name_is_refused(root, tools):
    sub = root.parent / "sub.kicad_sch"
    tree = write_layer.load(sub)
    write_layer.set_string(next(project_rename._project_nodes(tree)), 0, "renamed")
    write_layer.save(tree, sub)
    assert _refused(tools, root, "new_name_in_use")["sheets"] == ["sub.kicad_sch"]


def test_a_pinned_rule_baseline_is_refused(root, tools):
    pinned = root.parent / ".boardproof" / "demo.rule_baseline.json"
    pinned.parent.mkdir()
    pinned.write_text("{}", encoding="utf-8")
    _refused(tools, root, "rule_baseline_pinned")


def test_the_holding_folder_of_a_cut_off_rename_is_refused(root, tools):
    (root.parent / f"{project_rename.HOLD_PREFIX}0011").mkdir()
    _refused(tools, root, "unfinished_rename")


@pytest.mark.skipif(os.name == "nt", reason="needs a symbolic link")
def test_a_linked_project_file_is_refused(root, tools):
    board = root.with_suffix(".kicad_pcb")
    board.rename(root.parent / "real.kicad_pcb")
    board.symlink_to("real.kicad_pcb")
    _refused(tools, root, "not_a_plain_file")


# --------------------------------------------------------------------------- the proof


def _spoil_after(monkeypatch, name: str, spoil):
    """Let ``kicad_cli.<name>`` spoil its result for the renamed copy only."""
    real = getattr(kicad_cli, name)

    def wrapped(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        if Path(path).stem == "renamed":
            spoil(result)
        return result

    monkeypatch.setattr(kicad_cli, name, wrapped)


FINDING = {"type": "clearance", "severity": "error", "description": "new", "items": []}


def test_a_kicad_cli_failure_is_no_proof(root, tools, monkeypatch):
    def fail(*args, **kwargs):
        raise kicad_cli.KicadCliError("crashed")

    monkeypatch.setattr(kicad_cli, "run_erc", fail)
    _refused(tools, root, "kicad_cli_failed")


def test_net_names_and_references_must_be_equal_even_when_the_name_explains_the_change():
    plan = project_rename._Plan(Path("."), "demo", "renamed", [], [])
    for at in (("export", "nets", "net", "name"), ("export", "components", "comp", "ref")):
        assert project_rename._netlist_differences([(at, '"demo"')], [(at, '"renamed"')], plan)
    at = ("export", "components", "comp", "property", "value")
    assert not project_rename._netlist_differences([(at, '"demo.kicad_sch"')], [(at, '"renamed.kicad_sch"')], plan)
    assert project_rename._netlist_differences([(at, '"x"')], [(at, '"y"')], plan)


# --------------------------------------------------------------------------- the self-check and the way back


@pytest.mark.parametrize("damage", ["left", "other"])
def test_a_corrupted_write_is_caught_and_the_project_is_untouched(root, tools, canned, monkeypatch, damage):
    """An instance block the edit misses, and a leaf it should not touch. kicad-cli reports neither as a netlist change."""
    real = project_rename._edit_tree

    def corrupt(tree, old, new):
        count = real(tree, old, new)
        if tree.name == "kicad_sch" and count:
            node = next(project_rename._project_nodes(tree)) if damage == "left" else tree.find_children("uuid")[0]
            write_layer.set_string(node, 0, old if damage == "left" else "00000000-0000-0000-0000-000000000001")
        return count - (damage == "left" and tree.name == "kicad_sch")

    monkeypatch.setattr(project_rename, "_edit_tree", corrupt)
    result = _refused(tools, root, "write_not_verified")
    assert result["check"] == ("no_old_project_left" if damage == "left" else "only_the_name_changed")


def test_a_board_footprint_that_still_names_the_old_sheet_is_caught():
    """Kills: the count of changed leaves ignored. On a board it is the only sign of a missed footprint."""
    text = '(kicad_pcb (footprint "A" (sheetfile "{}.kicad_sch")) (footprint "B" (property "Sheetfile" "{}.kicad_sch")))'
    before, whole, half = (write_layer.parse_string(text.format(*n)) for n in (("demo", "demo"), ("renamed", "renamed"), ("renamed", "demo")))
    project_rename._check_leaves(before, whole, "demo", "renamed", 2, "b")
    with pytest.raises(project_rename.SheetAuthoringError, match="only_the_name_changed"):
        project_rename._check_leaves(before, half, "demo", "renamed", 2, "b")
    edited = write_layer.parse_string(text.format("demo", "demo"))
    assert project_rename._edit_tree(edited, "demo", "renamed") == 2  # both spellings are edited


@pytest.mark.parametrize("step", ["save", "digests", "delete"])
def test_a_failure_at_any_step_puts_every_original_back(root, tools, canned, monkeypatch, step):
    found = _propose(tools, root)
    assert found["ok"] is True, found
    before = _tree(root.parent)
    if step in ("save", "save_project"):
        real = getattr(write_layer, step)

        def failing(data, path, **kwargs):
            if Path(path).name in ("renamed.kicad_sch", "renamed.kicad_prl"):  # sub.kicad_sch is already replaced
                raise OSError("disk full")
            return real(data, path, **kwargs)

        monkeypatch.setattr(write_layer, step, failing)
    elif step == "digests":
        real_edit = project_rename._edit_json

        def other_bytes(data, old, new):
            edited, keys = real_edit(data, old, new)
            return {**edited, "extra": 1}, keys

        monkeypatch.setattr(project_rename, "_edit_json", other_bytes)
    elif step == "netlist":
        _spoil_after(monkeypatch, "export_netlist", lambda p: p.write_text(p.read_text(encoding="utf-8").replace('"R10"', '"R11"'), encoding="utf-8"))
    else:
        real_unlink = Path.unlink

        def denied(self, *args, **kwargs):
            if self == root:  # the last old name: the others are already deleted
                raise PermissionError("denied")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", denied)
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert result["ok"] is False and result["written"] is False, result
    assert result["code"] == ("write_not_verified" if step in ("digests", "netlist") else "write_failed"), result
    assert _tree(root.parent) == before
    monkeypatch.undo()
    assert tools["confirm_rename_project"](str(root.parent), found["revision_token"])["ok"] is True  # the token still holds


def test_a_failed_restore_says_so_and_keeps_the_originals(root, tools, canned, monkeypatch):
    found = _propose(tools, root)
    sub = (root.parent / "sub.kicad_sch").read_bytes()

    def fail(*args, **kwargs):
        raise OSError("broken")

    monkeypatch.setattr(project_rename, "_check_installed", fail)
    monkeypatch.setattr(write_layer, "replace_file", fail)
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["written"], result["code"]) == (False, True, "restore_failed"), result
    assert result["files"] == ["sub.kicad_sch"]
    assert sub in [p.read_bytes() for p in Path(result["originals"]).iterdir()]
    monkeypatch.undo()
    assert _propose(tools, root)["code"] == "unfinished_rename"


# --------------------------------------------------------------------------- review round 1


def _during_confirm(monkeypatch, change) -> None:
    """Run ``change`` after the new files are written and before the old names are deleted."""
    monkeypatch.setattr(project_rename, "_check_installed", lambda plan, payload: change())


@pytest.mark.parametrize("name", ["sub.kicad_sch"])
def test_a_written_file_changed_during_the_confirm_is_kept_beside_the_originals(root, tools, canned, monkeypatch, name):
    """B1, the way back: a change on top of a file confirm wrote is not overwritten by the held copy."""
    found = _propose(tools, root)
    before = _tree(root.parent)
    _during_confirm(monkeypatch, lambda: faults.drift(root.parent / name))
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["written"], result["code"], result["files"]) == (False, True, "changed_during_rename", [name]), result
    after = _tree(root.parent)
    assert after[name].endswith(b"\n\n")
    assert {k: v for k, v in after.items() if k in before and k != name} == {k: v for k, v in before.items() if k != name}
    if name == "sub.kicad_sch":
        assert before[name] in [p.read_bytes() for p in Path(result["originals"]).iterdir()]
    else:  # a new file: every original is back
        assert "originals" not in result and not [n for n in after if n.startswith(project_rename.HOLD_PREFIX)]


def test_a_target_that_appears_during_the_confirm_is_not_overwritten(root, tools, canned, monkeypatch):
    found = _propose(tools, root)
    before = _tree(root.parent)
    real = project_rename._edit_tree

    def appear(tree, old, new):
        (root.parent / "renamed.kicad_dru").touch()
        return real(tree, old, new)

    monkeypatch.setattr(project_rename, "_edit_tree", appear)
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["code"]) == (False, "target_exists"), result
    assert _tree(root.parent) == {**before, "renamed.kicad_dru": b""}


def test_over_several_runs_the_highest_count_of_a_finding_is_compared():
    """Kills: the counts of several DRC runs added up."""
    plan = project_rename._Plan(Path("."), "demo", "renamed", [], [])

    def runs(*counts):
        return [{"violations": [FINDING] * n} for n in counts]

    assert not project_rename._report_differences(runs(1, 0), runs(1, 1), plan)
    assert project_rename._report_differences(runs(2, 2), runs(1, 3), plan)


def test_a_root_sheet_listed_by_another_project_file_is_refused(root, tools):
    """B2: KiCad 10 names further root sheets in the .kicad_pro, not in a sheet symbol."""
    other = root.parent / "more" / "other.kicad_pro"
    other.parent.mkdir()
    write_layer.save_project({"schematic": {"top_level_sheets": [{"filename": "other.kicad_sch"}, {"filename": "../demo.kicad_sch"}]}}, other)
    assert _refused(tools, root, "sheet_used_elsewhere")["users"] == [{"user": "more/other.kicad_pro", "sheet": "demo.kicad_sch"}]
    faults.rewrite_bytes(other, lambda data: data[:-5])
    _refused(tools, root, "sheet_unreadable")


@pytest.mark.parametrize(("name", "part"), [("run_drc", "drc")])
def test_a_changed_number_of_equal_findings_is_a_difference(root, tools, canned, monkeypatch, name, part):
    """B3: KiCad reports the same finding more than once (demos openair-max, multichannel)."""

    def twice(report):
        found = report["sheets"][0]["violations"] if part == "erc" else report["violations"]
        found.append(dict(found[0]))

    _spoil_after(monkeypatch, name, twice)
    assert list(_refused(tools, root, "result_differs")["differences"]) == [part]


def test_a_finding_that_names_the_project_differs_only_by_the_name():
    """Kills: the name not replaced in a finding (a false refusal), and the replacement hiding another change."""
    plan = project_rename._Plan(Path("."), "m\u00fcller", "renamed", [], [])

    def report(*texts):
        return [{"violations": [{**FINDING, "description": t} for t in texts]}]

    assert not project_rename._report_differences(report("in m\u00fcller.kicad_sch", "m\u00fcller:R"), report("in renamed.kicad_sch", "m\u00fcller:R"), plan)
    assert len(project_rename._report_differences(report("in m\u00fcller.kicad_sch"), report("in renamed.kicad_sch", "in renamed.kicad_sch"), plan)) == 1
    assert len(project_rename._report_differences(report("in m\u00fcller.kicad_sch"), report("in other.kicad_sch"), plan)) == 2


def test_the_leaf_check_sees_a_wrong_leaf_and_an_added_or_dropped_node():
    """B7: the right number of changed leaves but a wrong one, and a node more or fewer at the end of the file."""
    text = '(kicad_sch (symbol (instances (project "demo" (path "/1" (reference "{}")))))(uuid "{}"){})'
    before = write_layer.parse_string(text.format("R1", "u", ""))
    for bad in (text.format("R2", "u", ""), text.format("R1", "u", "(junction)").replace('"demo"', '"renamed"'), text.format("R1", "u", "").replace('"demo"', '"renamed"').replace('(uuid "u")', "")):
        with pytest.raises(project_rename.SheetAuthoringError, match="only_the_name_changed"):
            project_rename._check_leaves(before, write_layer.parse_string(bad), "demo", "renamed", 1, "s")


def test_a_folder_that_cannot_be_listed_is_refused(root, tools, monkeypatch):
    """B7: a sheet of ours may be used in there."""
    (root.parent / "closed").mkdir()
    real = os.scandir

    def scandir(path="."):
        if Path(path).name == "closed":
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert project_rename.propose_rename_project(str(root.with_suffix(".kicad_pro")), "renamed")["code"] == "search_incomplete"


@pytest.mark.parametrize(("part", "count", "severity", "refused"), [
    ("violations", 199, "warning", False)])
def test_a_drc_list_that_kicad_cut_is_no_proof(root, tools, canned, monkeypatch, part, count, severity, refused):
    """Issue 574: equal lists that are cut at KiCad's limit do not show that the DRC is the same."""
    real = kicad_cli.run_drc
    monkeypatch.setattr(kicad_cli, "run_drc", lambda path, **kw: real(path, **kw) | {part: [{**FINDING, "type": "annular_width" if severity == "error" else "silk_overlap", "severity": severity}] * count})
    if refused:
        assert f"at {count}" in _refused(tools, root, "drc_list_cut")["reason"]
    else:
        assert _propose(tools, root)["ok"] is True
