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
from tests._fixture_copy import copy_fixture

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


def _blocks(sheet: Path) -> list[str]:
    return [n.get_string(0) for n in project_rename._project_nodes(write_layer.load(sheet))]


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


# --------------------------------------------------------------------------- the rename


def test_the_small_project_is_renamed_as_a_whole(root, tools):
    folder = root.parent
    (folder / "build.py").write_text("board = 'demo.kicad_pcb'\nname = 'other'\n", encoding="utf-8")
    (folder / "demo-bom.csv").write_text("R1\n", encoding="utf-8")
    (folder / "photo.bin").write_bytes(b"demo\0")
    before = _tree(folder)
    os.chmod(folder / "demo.kicad_dru", 0o600)
    nets = rename_fixture.nets(root)
    before_prl = (folder / "demo.kicad_prl").read_bytes()
    assert before_prl == before["demo.kicad_prl"]

    found = _propose(tools, root)
    assert found["ok"] is True and found["written"] is False, found
    assert {k: v for k, v in _tree(folder).items()} == before  # the proposal writes nothing
    assert found["instance_blocks"]["demo.kicad_sch"] > 0 and found["instance_blocks"]["sub.kicad_sch"] == 2
    assert found["mentions"] == {"count": 1, "files": [{"file": "build.py", "count": 1, "lines": [1]}]}
    assert found["files_with_the_name"]["files"] == ["demo-bom.csv"]
    assert found["not_searched"]["files"] == ["photo.bin"]
    assert {k: v["same"] for k, v in found["proof"].items()} == {"netlist": True, "erc": True, "drc": True}

    done = tools["confirm_rename_project"](str(folder), found["revision_token"])
    assert done["ok"] is True and done["written"] is True, done
    assert Path(done["project_path"]) == folder / "renamed.kicad_pro"
    after = _tree(folder)
    assert set(after) == {n.replace("demo.kicad", "renamed.kicad") for n in before}  # no old name, no holding folder
    assert after["renamed.kicad_dru"] == RULES
    if os.name != "nt":
        assert (folder / "renamed.kicad_dru").stat().st_mode & 0o777 == 0o600
    assert after["build.py"] == before["build.py"] and after["demo-bom.csv"] == before["demo-bom.csv"]
    for sheet in ("renamed.kicad_sch", "sub.kicad_sch"):
        assert set(_blocks(folder / sheet)) == {"renamed"}
    prl = json.loads(after["renamed.kicad_prl"])
    assert prl["meta"]["filename"] == "renamed.kicad_prl"
    assert [f["name"] for f in prl["project"]["files"]] == ["renamed.kicad_sch", "demo.txt"]
    assert rename_fixture.nets(folder / "renamed.kicad_sch") == nets
    again = tools["confirm_rename_project"](str(folder), found["revision_token"])
    assert again["ok"] is False and _tree(folder) == after  # the token is spent


def test_a_kicad_written_project_with_a_board(kicad_demos_dir, tmp_path, tools):
    folder = tmp_path / "amp"
    copy_fixture(kicad_demos_dir / "complex_hierarchy", folder)
    old = "complex_hierarchy"
    parity = kicad_cli.run_drc(folder / f"{old}.kicad_pcb", schematic_parity=True)["schematic_parity"]
    for made in folder.glob("*.kicad_prl"):
        made.unlink()
    library = (folder / f"{old}.kicad_sym").read_bytes()
    found = tools["propose_rename_project"](str(folder / f"{old}.kicad_pro"), "amp_v2")
    assert found["ok"] is True, found
    assert found["board_sheet_names"] == 10 and found["proof"]["netlist"]["components"] > 0
    assert found["project_file_keys"][f"{old}.kicad_pro"] == [
        "meta.filename", "schematic.top_level_sheets.0.filename", "schematic.top_level_sheets.0.name", "sheets.0.1"]
    assert f"{old}.kicad_sym" in found["files_with_the_name"]["files"]
    # the .kicad_pro keeps no mention; the sheets keep their library names
    assert sorted(k["file"] for k in found["kept_in_project_files"]) == ["amp_v2.kicad_sch", "ampli_ht.kicad_sch"]
    done = tools["confirm_rename_project"](str(folder / f"{old}.kicad_pro"), found["revision_token"])
    assert done["ok"] is True, done
    assert (folder / f"{old}.kicad_sym").read_bytes() == library  # a library is not the project's own file
    board = write_layer.load(folder / "amp_v2.kicad_pcb")
    names = [n.get_string(i) for n, i in project_rename._sheet_file_atoms(board)]
    assert names.count("amp_v2.kicad_sch") == 10 and f"{old}.kicad_sch" not in names
    assert kicad_cli.run_drc(folder / "amp_v2.kicad_pcb", schematic_parity=True)["schematic_parity"] == parity


def test_a_version_in_the_name_is_dropped(root, tools, canned):
    """The case of issue 557: a name with a dot that starts with the new name (board_v1.3 to board)."""
    for new in ("board_v1.3", "board"):
        found = _propose(tools, root, new)
        assert found["ok"] is True, found
        done = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
        assert done["ok"] is True, done
    files = {p.name for p in root.parent.iterdir()}
    assert files == {"sub.kicad_sch", *(f"board{s}" for s in project_rename.FILE_SUFFIXES)}
    for sheet in ("board.kicad_sch", "sub.kicad_sch"):
        assert set(_blocks(root.parent / sheet)) == {"board"}
    assert json.loads((root.parent / "board.kicad_prl").read_text(encoding="utf-8"))["meta"]["filename"] == "board.kicad_prl"


def test_a_project_without_a_board_says_so(root, tools, canned):
    root.with_suffix(".kicad_pcb").unlink()
    found = _propose(tools, root)
    assert found["ok"] is True and found["proof"]["drc"]["same"] is None, found
    assert tools["confirm_rename_project"](str(root.parent), found["revision_token"])["ok"] is True


def test_the_whole_git_work_tree_is_searched(root, tools, canned):
    """Scripts and documents that name the files usually lie beside the project folder, not in it."""
    work = root.parent.parent
    (work / ".git").mkdir()
    (work / ".git" / "log").write_text("demo", encoding="utf-8")
    (work / "docs").mkdir()
    (work / "docs" / "make.md").write_text("first\nopen proj/demo.kicad_pcb\n", encoding="utf-8")
    found = _propose(tools, root)
    assert found["searched_from"] == "the git work tree"
    assert found["mentions"]["files"] == [{"file": "docs/make.md", "count": 1, "lines": [2]}]
    sub = work / "docs" / "sharer.kicad_sch"
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        write_layer.set_string(next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile"), 1, "../proj/sub.kicad_sch")
    write_layer.save(tree, sub)
    assert _refused(tools, root, "sheet_used_elsewhere")["users"] == [{"user": "docs/sharer.kicad_sch", "sheet": "sub.kicad_sch"}]


# --------------------------------------------------------------------------- refusals write nothing


@pytest.mark.parametrize("name", ["", "a/b", "a\\b", "a:b", "a\nb", "a\u2028b", "a\u00a0b", " a", "a ", "a.", ".a", "~a", "CON", "nul.x",
                                  "a.kicad_pro", "demo", "${X}", "x" * 201, 5, None])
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


@pytest.mark.parametrize("text", ["{", '{"a": 1, "a": 2}', "[]", '{"a": NaN}', pytest.param("[" * 200_000, id="nested too deep")])
def test_an_unreadable_project_file_is_refused(root, tools, text):
    faults.rewrite_bytes(root.with_suffix(".kicad_pro"), lambda data: text.encode())
    _refused(tools, root, "project_file_unreadable")


def test_a_sheet_another_schematic_loads_is_refused(root, tools):
    _second_project(root, "other", "../sub.kicad_sch")
    assert _refused(tools, root, "sheet_used_elsewhere")["users"] == [{"user": "more/other.kicad_sch", "sheet": "sub.kicad_sch"}]


def test_a_same_named_sheet_of_a_project_copy_is_not_shared(root, tools, canned):
    """A revision folder whose root loads its own sub.kicad_sch shares nothing."""
    (root.parent / "more").mkdir()
    write_layer.save(write_layer.load(root.parent / "sub.kicad_sch"), root.parent / "more" / "sub.kicad_sch")
    _second_project(root, "demo", "sub.kicad_sch")
    assert _propose(tools, root)["ok"] is True


def test_a_sheet_outside_the_tree_is_left_alone(root, tools, canned):
    """A stray sheet that carries the project's name is searched and reported as a mention, but it is no sheet of the project: never changed."""
    stray = root.parent / "orphan.kicad_sch"
    write_layer.save(write_layer.load(root.parent / "sub.kicad_sch"), stray)
    before = stray.read_bytes()
    assert "demo" in _blocks(stray)
    found = _propose(tools, root)
    assert found["ok"] is True and set(found["instance_blocks"]) == {"demo.kicad_sch", "sub.kicad_sch"}, found
    assert [m["file"] for m in found["mentions"]["files"]] == ["orphan.kicad_sch"]
    done = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert done["ok"] is True and set(done["instance_blocks"]) == {"demo.kicad_sch", "sub.kicad_sch"}, done
    assert stray.read_bytes() == before and set(_blocks(root.parent / "sub.kicad_sch")) == {"renamed"}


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


def test_another_projects_instance_data_is_kept_and_listed(root, tools, canned):
    sub = root.parent / "sub.kicad_sch"
    tree = write_layer.load(sub)
    write_layer.set_string(next(project_rename._project_nodes(tree)), 0, "older")
    write_layer.save(tree, sub)
    found = _propose(tools, root)
    assert found["ok"] is True and found["other_project_names"] == {"older": 1}, found
    assert tools["confirm_rename_project"](str(root.parent), found["revision_token"])["ok"] is True
    assert sorted(_blocks(sub)) == ["older", "renamed"]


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


def _lock(path: Path) -> Path:
    lock = path.with_name(f"~{path.name}.lck")
    lock.write_text('{"hostname": "elsewhere", "username": "someone"}', encoding="utf-8")
    return lock


@pytest.mark.parametrize("name", ["demo.kicad_pcb", "demo.kicad_sch", "demo.kicad_pro"])
def test_a_file_open_in_kicad_refuses_the_proposal(root, tools, name):
    lock = _lock(root.parent / name)
    assert _refused(tools, root, "file_open_in_kicad")["lock_file"] == str(lock)


@pytest.mark.parametrize("name", ["sub.kicad_sch", "demo.kicad_dru"])
def test_a_read_only_file_refuses_the_proposal(root, tools, monkeypatch, name):
    real = os.access  # patched, because a mode does not stop a test run as root
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: Path(path).name != name and real(path, mode, **kw))
    assert _refused(tools, root, "file_read_only")["file"] == str(root.parent / name)


def test_a_project_opened_during_the_write_is_put_back(root, tools, canned, monkeypatch):
    """Kills: no lock check between the last write and the deletion of the old names."""
    found = _propose(tools, root)
    before = _tree(root.parent)
    monkeypatch.setattr(project_rename, "_check_installed", lambda plan, payload: _lock(root.with_suffix(".kicad_pcb")))
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["written"], result["code"]) == (False, False, "file_open_in_kicad"), result
    after = _tree(root.parent)
    after.pop("~demo.kicad_pcb.lck")
    assert after == before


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


@pytest.mark.parametrize(("name", "part", "spoil"), [
    ("run_erc", "erc", lambda r: r["sheets"][0]["violations"].append(FINDING)),
    ("run_erc", "erc", lambda r: r["sheets"][0]["violations"].pop()),
    ("run_drc", "drc", lambda r: r["violations"].append(FINDING)),
    ("run_drc", "drc", lambda r: r["schematic_parity"].append(FINDING)),
    ("export_netlist", "netlist", lambda p: p.write_text(p.read_text(encoding="utf-8").replace('"R10"', '"R11"'), encoding="utf-8")),
    ("export_netlist", "netlist", lambda p: p.write_text(p.read_text(encoding="utf-8").replace('"/SDA"', '"/SDX"'), encoding="utf-8")),
])
def test_any_other_difference_refuses_the_proposal(root, tools, canned, monkeypatch, name, part, spoil):
    _spoil_after(monkeypatch, name, spoil)
    result = _refused(tools, root, "result_differs")
    assert list(result["differences"]) == [part]


def test_a_drc_difference_that_a_repeat_explains_is_accepted(root, tools, canned, monkeypatch):
    """Kills: a comparison of one run each (DRC counts can differ between runs on one unchanged file)."""
    real, calls = kicad_cli.run_drc, []

    def wrapped(path, **kwargs):
        report = real(path, **kwargs)
        calls.append(Path(path).stem)
        if (Path(path).stem, calls.count(Path(path).stem)) in {("renamed", 1), ("demo", 2)}:
            report["violations"].append(FINDING)
        return report

    monkeypatch.setattr(kicad_cli, "run_drc", wrapped)
    found = _propose(tools, root)
    assert found["ok"] is True and found["proof"]["drc"]["runs"] == 2, found


def test_the_folder_of_the_scratch_copies_is_no_difference(root, tools, canned, monkeypatch):
    """ERC names a missing library by its absolute path, which differs between the two copies (demo royalblue54L_feather)."""
    erc, netlist = kicad_cli.run_erc, kicad_cli.export_netlist

    def with_path(path):
        report = erc(path)
        report["sheets"][0]["violations"][0]["description"] = f"The symbol library 'x' was not found at '{Path(path).parent}/lib/x.kicad_sym'"
        return report

    def with_uri(path, out, *args):
        done = netlist(path, out, *args)
        done.write_text(done.read_text(encoding="utf-8").replace('"R10"', write_layer.quote(f"{Path(path).parent}/x")), encoding="utf-8")
        return done

    monkeypatch.setattr(kicad_cli, "run_erc", with_path)
    monkeypatch.setattr(kicad_cli, "export_netlist", with_uri)
    found = _propose(tools, root)
    assert found["ok"] is True, found
    assert tools["confirm_rename_project"](str(root.parent), found["revision_token"])["ok"] is True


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


@pytest.mark.parametrize("step", ["save", "save_project", "digests", "netlist", "delete"])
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


def test_an_old_file_saved_during_the_confirm_is_kept(root, tools, canned, monkeypatch):
    """B1: another program saves the board while confirm runs; the edit was in no file and the result was ok."""
    found = _propose(tools, root)
    before = _tree(root.parent)
    _during_confirm(monkeypatch, lambda: faults.drift(root.with_suffix(".kicad_pcb")))
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["written"], result["code"]) == (False, False, "changed_during_rename"), result
    assert _tree(root.parent) == {**before, "demo.kicad_pcb": before["demo.kicad_pcb"] + b"\n"}


@pytest.mark.parametrize("name", ["sub.kicad_sch", "renamed.kicad_pcb"])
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


@pytest.mark.parametrize("name", ["sub.kicad_sch", "renamed.kicad_pcb"])
def test_a_file_changed_during_its_own_save_is_kept(root, tools, canned, monkeypatch, name):
    """Delta review 1, a and c: kicad-cli runs between reading a file and replacing it."""
    found = _propose(tools, root)
    before = _tree(root.parent)
    real = project_rename._check_leaves

    def meanwhile(old_tree, new_tree, old, new, count, file):
        real(old_tree, new_tree, old, new, count, file)
        if file == name:
            (root.parent / name).touch()
            faults.drift(root.parent / name)

    monkeypatch.setattr(project_rename, "_check_leaves", meanwhile)
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["written"]) == (False, False), result
    assert result["code"] == ("changed_during_rename" if name in before else "target_exists")
    assert _tree(root.parent) == {**before, name: before.get(name, b"") + b"\n"}


def test_a_sheet_changed_before_it_is_read_is_kept(root, tools, canned, monkeypatch):
    """Delta review 1, b: changed after the holding copy was made."""
    found = _propose(tools, root)
    before = _tree(root.parent)
    real = project_rename._apply

    def late(*args):
        faults.drift(root.parent / "sub.kicad_sch")
        return real(*args)

    monkeypatch.setattr(project_rename, "_apply", late)
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert (result["ok"], result["written"], result["code"]) == (False, False, "changed_during_rename"), result
    assert _tree(root.parent) == {**before, "sub.kicad_sch": before["sub.kicad_sch"] + b"\n"}


@pytest.mark.parametrize("name", ["sub.kicad_sch", "renamed.kicad_pcb"])
def test_an_interrupt_right_after_a_replace_puts_everything_back(root, tools, canned, monkeypatch, name):
    """Delta review 1, d."""
    found = _propose(tools, root)
    before = _tree(root.parent)
    real = write_layer.save

    def save(tree, path, **kwargs):
        real(tree, path, **kwargs)
        if Path(path).name == name:
            raise KeyboardInterrupt

    monkeypatch.setattr(write_layer, "save", save)
    with pytest.raises(KeyboardInterrupt):
        tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert _tree(root.parent) == before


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


@pytest.mark.parametrize(("name", "part"), [("run_erc", "erc"), ("run_drc", "drc")])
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


def test_a_nested_sheet_with_the_file_name_of_the_root_is_refused(root, tools):
    """B4: a footprint names only the file, so the board cannot tell d/demo.kicad_sch from demo.kicad_sch."""
    nested = root.parent / "d" / "demo.kicad_sch"
    nested.parent.mkdir()
    write_layer.save(write_layer.load(root.parent / "sub.kicad_sch"), nested)
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        write_layer.set_string(next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile"), 1, "d/demo.kicad_sch")
    write_layer.save(tree, root)
    assert _refused(tools, root, "same_named_sheet")["sheets"] == ["d/demo.kicad_sch"]


def test_a_kept_mention_of_a_non_ascii_name_is_listed(root, tools, canned):
    """B5: the project file holds such a name as a \\u escape."""
    for new in ("m\u00fcller", "plain"):
        found = _propose(tools, root, new)
        assert found["ok"] is True, found
        if new != "plain":
            assert tools["confirm_rename_project"](str(root.parent), found["revision_token"])["ok"] is True
            project = root.parent / "m\u00fcller.kicad_pro"
            write_layer.save_project({**json.loads(project.read_text(encoding="utf-8")), "text_variables": {"T": "m\u00fcller rev A"}}, project)
    assert "plain.kicad_pro" in [k["file"] for k in found["kept_in_project_files"]]


@pytest.mark.parametrize("form", ["folder", "file"])
@pytest.mark.parametrize("point", ["before the deletion", "during the deletion"])
def test_a_killed_confirm_is_named_by_the_next_calls(root, tools, point, form):
    """B6: the holding folder is looked for before the project file and the new name."""
    folder = root.parent
    (folder / f"{project_rename.HOLD_PREFIX}0011").mkdir()
    write_layer.save_project({}, folder / "renamed.kicad_pro")
    if point == "during the deletion":
        root.with_suffix(".kicad_pro").unlink()
    path = str(folder if form == "folder" else root.with_suffix(".kicad_pro"))
    assert tools["propose_rename_project"](path, "renamed")["code"] == "unfinished_rename"
    assert tools["confirm_rename_project"](path, "0" * 64 + "-" + "0" * 16)["code"] == "unfinished_rename"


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


def test_a_sheet_the_scratch_copy_leaves_out_is_refused(root, tools):
    """B7: a backup folder is not copied, so a sheet in one could not be checked."""
    kept = root.parent / "x-backups" / "sub.kicad_sch"
    kept.parent.mkdir()
    write_layer.save(write_layer.load(root.parent / "sub.kicad_sch"), kept)
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        write_layer.set_string(next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile"), 1, "x-backups/sub.kicad_sch")
    write_layer.save(tree, root)
    assert _refused(tools, root, "copy_failed")["files"] == ["x-backups/sub.kicad_sch"]


@pytest.mark.skipif(os.name == "nt", reason="needs a symbolic link")
def test_the_folders_that_are_not_searched_are_named(root, tools, canned):
    folder = root.parent
    (folder / "node_modules").mkdir()
    (folder.parent / "elsewhere").mkdir()
    (folder / "linked").symlink_to(folder.parent / "elsewhere", target_is_directory=True)
    assert _propose(tools, root)["not_searched"]["folders"] == ["linked", "node_modules"]


@pytest.mark.parametrize("change", ["sheet", "project", "board", "rules"])
def test_drift_after_the_proposal_is_refused(root, tools, canned, change):
    found = _propose(tools, root)
    target = {"sheet": root.parent / "sub.kicad_sch", "project": root.with_suffix(".kicad_pro"),
              "board": root.with_suffix(".kicad_pcb"), "rules": root.with_suffix(".kicad_dru")}[change]
    faults.drift(target)
    before = _tree(root.parent)
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert result["ok"] is False and "drift_detected" in result["reason"], result
    assert _tree(root.parent) == before


def test_a_target_that_appears_after_the_proposal_is_refused(root, tools, canned):
    found = _propose(tools, root)
    write_layer.save_project({}, root.parent / "renamed.kicad_prl")
    result = tools["confirm_rename_project"](str(root.parent), found["revision_token"])
    assert result["ok"] is False and root.is_file()
    assert (root.parent / "renamed.kicad_prl").read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize(("part", "count", "severity", "refused"), [
    ("violations", 199, "error", True), ("schematic_parity", 199, "error", True), ("unconnected_items", 499, "error", True),
    ("violations", 199, "warning", False), ("violations", 198, "error", False)])
def test_a_drc_list_that_kicad_cut_is_no_proof(root, tools, canned, monkeypatch, part, count, severity, refused):
    """Issue 574: equal lists that are cut at KiCad's limit do not show that the DRC is the same."""
    real = kicad_cli.run_drc
    monkeypatch.setattr(kicad_cli, "run_drc", lambda path, **kw: real(path, **kw) | {part: [{**FINDING, "type": "annular_width" if severity == "error" else "silk_overlap", "severity": severity}] * count})
    if refused:
        assert f"at {count}" in _refused(tools, root, "drc_list_cut")["reason"]
    else:
        assert _propose(tools, root)["ok"] is True
