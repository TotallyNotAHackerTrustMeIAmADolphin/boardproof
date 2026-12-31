"""Issue 676: the tests of a change, chosen by what they reach (``scripts/changed_tests.py``,
``scripts/run_tests.py --changed``). A made-up repository with a made-up table; the real suite is not touched."""

from __future__ import annotations

import importlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._hermetic_git import apply_hermetic_env, run_git

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
ct = importlib.import_module("changed_tests")
reach = importlib.import_module("reach_table")

CORE = '''"""Core."""
import functools
import json
LIMIT = 3
DOUBLE = LIMIT * 2

def used(x):
    """Text."""
    return x

def limited(x):
    return x < DOUBLE

def outer():
    def inner(a=1):
        """Inner text."""
        return a
    return inner

class Box:
    size = 1
    def grow(self):
        return self.size
    @property
    def two(self): return 1
    @two.setter
    def two(self, value): self.size = value

def holds():
    class Inner:
        def deep(self): return 5
    return Inner

for n in (1, 2):
    def looped(): pass

try:
    def guarded(): pass
except ImportError:
    pass
'''
FILES = {
    "src/boardproof/__init__.py": "", "src/boardproof/core.py": CORE,
    "src/boardproof/user.py": "from boardproof import core\ndef calls():\n    return core.used(1)\n",
    "docs/A.md": "a\n", "docs/B.md": "b\n",
    "tests/test_a.py": "def test_one(): pass\ndef test_two(): pass\n",
    "tests/test_spy.py": "from boardproof import core\ndef test_spy(monkeypatch): monkeypatch.setattr(core, 'used', None)\n",
    "tests/test_names.py": "# reads docs/B.md through a helper\ndef test_text(): pass\n",
}
IDS = ["tests/test_a.py::test_one", "tests/test_a.py::test_two", "tests/test_spy.py::test_spy", "tests/test_names.py::test_text"]


def git(root, *args):
    return run_git("-C", str(root), *args, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    apply_hermetic_env(monkeypatch, identity=True)
    root = tmp_path / "repo"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    git(root, "init", "-q")
    commit(root)
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


def commit(root):
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")


def changed(root, **edits):
    """The changes after replacing text: file -> (old, new), ``None`` as old writes the whole file."""
    for name, (old, new) in edits.items():
        path = root / name
        path.write_text(new if old is None else path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    return ct.changes(ct.Tree(root, "HEAD"), ct.Tree(root), ct.changed_paths(root, "HEAD"))


C = "src/boardproof/core.py"


@pytest.mark.parametrize("old,new,functions,names,imports,unplaced", [
    ("return x\n", "return x + 1\n", {"used"}, set(), set(), set()),
    ("return x\n", "# why\n    return x\n", set(), set(), set(), set()),
    ('"""Text."""', '"""Other."""', {"used"}, {"used"}, set(), set()),
    ("def used(x)", "def used(x, y=0)", {"used"}, {"used"}, set(), set()),
    ("(a=1)", "(a=2)", {"outer", "outer.<locals>.inner"}, set(), set(), set()),
    ("return a\n", "return -a\n", {"outer.<locals>.inner"}, set(), set(), set()),
    ("LIMIT = 3", "LIMIT = 4", set(), {"LIMIT"}, set(), set()),
    ("size = 1", "size = 2", set(), {"Box"}, set(), set()),
    ("import json\n", "", set(), set(), {"json"}, set()),
    ('"""Core."""', '"""Kern."""', set(), {"__doc__"}, set(), set()),
    ("return 1\n", "return 2\n", {"Box.two"}, set(), set(), set()),
    ("return 5\n", "return 6\n", {"holds.<locals>.Inner.deep"}, set(), set(), set()),
    ("except ImportError", "except ValueError", set(), set(), set(), {C}),
    ("LIMIT = 3", "LIMIT = 3\nprint()", set(), set(), set(), {C}),
    ("LIMIT = 3", "LIMIT = = 3", set(), set(), set(), {C}),
], ids=["body", "comment", "docstring", "signature", "inner default", "inner body", "constant", "class value", "import",
        "module docstring", "getter beside a setter", "class in a function", "except type", "loose statement", "no python"])
def test_a_change_becomes_functions_and_names(repo, old, new, functions, names, imports, unplaced):
    ch = changed(repo, **{C: (old, new)})
    assert (ch.functions, ch.names, ch.imports, ch.unplaced, ch.files) == (
        {f"{C}::{f}" for f in functions}, {(C, n) for n in names}, {(C, n) for n in imports}, unplaced, {C})


def test_a_new_file_changes_its_folder_too(repo):
    ch = changed(repo, **{"docs/NEW.md": (None, "n"), "tests/test_new.py": (None, "def test_n(): pass\n")})
    (repo / "docs/deep/er").mkdir(parents=True)
    assert changed(repo, **{"docs/deep/er/X.md": (None, "x")}).listed == {"docs/", "docs/deep/", "docs/deep/er/", "tests/"}, "up to a folder both have"
    assert ch.files == {"docs/NEW.md", "tests/test_new.py"} and ch.listed == {"docs/", "tests/"} and ch.new_tests == {"tests/test_new.py"}


def test_a_name_counts_for_what_mentions_it_also_through_another_name(repo):
    mentions = ct.Mentions(ct.Tree(repo))
    assert mentions.of([(C, "LIMIT")]) == {f"{C}::limited"}, "through DOUBLE"
    assert mentions.of([(C, "used")]) == {"src/boardproof/user.py::calls", "tests/test_spy.py::test_spy"}, "a string in a test counts"
    assert mentions.of([], [(C, "json")]) == set(), "an import counts in its own file"
    (repo / "src/boardproof/__init__.py").write_text("from boardproof.core import used\n", encoding="utf-8")
    (repo / "src/boardproof/user.py").write_text("import boardproof\ndef calls():\n    return boardproof.used(1)\n", encoding="utf-8")
    assert ct.Mentions(ct.Tree(repo)).of([], [("src/boardproof/__init__.py", "used")]) == {"src/boardproof/user.py::calls"}, "taken from there"


def pick(root, ch, tests, *, files=None, readers=(), once=(), unsure=(), ids=IDS, since=None, run_somewhere=True):
    """``run_somewhere``: tests that are gone since ran each function, one each, so the table knows them all."""
    functions = ch.functions | {f"{C}::{f}" for f in ct.parts(CORE).bodies} | {"src/boardproof/user.py::calls"}
    gone = {f"tests/test_gone.py::t{n}": {f} for n, f in enumerate(sorted(functions))} if run_somewhere else {}
    table = reach.Table("a" * 40, {t: set(r) for t, r in (gone | tests).items()}, files or {}, set(readers), set(once), set(unsure))
    hit, own, may, notes = ct.candidates(ch, table, ct.Tree(root), ids, since or ct.Changes())
    assert not (hit.keys() & may.keys() or own & (hit.keys() | may.keys()))
    return hit, own, set(may), may


NONE = dict.fromkeys(IDS, ())


def test_a_constant_of_a_package_counts_for_what_takes_it_from_the_package(repo):
    path = "src/boardproof/__init__.py"
    (repo / path).write_text("LIM = 1\n", encoding="utf-8")
    (repo / "src/boardproof/near.py").write_text("from . import LIM\ndef near(): return LIM\n", encoding="utf-8")
    (repo / "tests/test_a.py").write_text("import boardproof as bp\ndef test_one(): bp.LIM\ndef test_two(): pass\n", encoding="utf-8")
    (repo / "tests/test_spy.py").write_text("import boardproof\ntry:\n    def test_spy(monkeypatch): monkeypatch.setattr(boardproof, 'LIM', 2)\n"
                                            "finally:\n    pass\n", encoding="utf-8")
    assert ct.Mentions(ct.Tree(repo)).of([(path, "LIM")]) == {"src/boardproof/near.py::near", IDS[0], IDS[2]}


def test_a_test_reaches_a_function_a_file_or_a_reader(repo):
    ch = changed(repo, **{C: ("return x\n", "return -x\n"), "docs/A.md": ("a", "b")})
    hit, own, may, _ = pick(repo, ch, NONE | {IDS[0]: {f"{C}::used"}, IDS[3]: {"src/boardproof/user.py::calls"}},
                            readers={"src/boardproof/user.py::calls > docs/A.md"}, files={"tests/test_a.py": {"docs/A.md"}})
    assert set(hit) == set(IDS) and own == may == set()
    assert hit[IDS[0]] == {f"{C}::used": 1.0, "docs/A.md": 1.0} and hit[IDS[1]] == {"docs/A.md": 1.0}, "the collection reads for the file"
    assert "src/boardproof/user.py::calls" in hit[IDS[3]], "the reader of a changed file"
    assert "named in tests/test_spy.py::test_spy" in hit[IDS[2]], "it replaces the changed function and never runs it"


INNER = {C: ("return a\n", "return -a\n")}


@pytest.mark.parametrize("edit,tests,once,expected", [
    ({"docs/A.md": ("a", "c")}, NONE | {IDS[1]: {"!python"}}, (), {IDS[1]}),
    (INNER, NONE | {IDS[1]: {"!git"}}, (), {IDS[1]}),
    (INNER, NONE | {IDS[1]: {"!kicad-cli"}}, (), set()),
    ({"tests/data.kicad_x": (None, "d")}, NONE | {IDS[1]: {"!kicad-cli"}}, (), {IDS[1]}),
    ({C: ("LIMIT = 3", "LIMIT = 4")}, NONE, {f"{C}::limited"}, set(IDS)),
    ({C: ("    def grow", "    def visit_Call(self): pass\n    def grow")}, NONE, (), set(IDS)),
    ({C: ("import json\n", "import json\nimport boardproof.user  # noqa\n")}, NONE, (), set(IDS)),
    ({C: ("import json\n", "import json\nfrom boardproof.user import *\n")}, NONE, (), set(IDS)),
    ({C: ("    def looped(): pass", "    def looped(): return 1")}, NONE, (), set(IDS)),
    ({"tests/conftest.py": (None, "")}, NONE, (), set(IDS)),
    ({"pyproject.toml": (None, "")}, NONE, (), set(IDS)),
    ({"docs/B.md": ("b", "c")}, NONE, (), {IDS[3]}),
    ({C: ("return a\n", "return -a\n")}, NONE | {IDS[1]: {"!python"}}, (), {IDS[1]}),
    ({C: ("return a\n", "return -a\n")}, NONE | {IDS[1]: {reach.UNKNOWN}}, (), {IDS[1]}),
    ({C: ("return a\n", "return -a\n")}, NONE, {f"{C}::outer.<locals>.inner"}, set(IDS)),
    ({C: ("return a\n", "return -a\n")}, {t: () for t in IDS[1:]}, (), {IDS[0]}),
    ({C: ("LIMIT = 3", "LIMIT = 3\nprint()")}, NONE, (), set(IDS)),
], ids=["data for another process", "git", "kicad-cli and code", "kicad-cli and data", "constant once per process", "method found by its name", "import for its effect", "star import", "function in a loop", "conftest", "configuration", "named in the text", "another process", "recording failed", "once per process", "not in the table", "change at import"])
def test_what_the_table_cannot_say_may_reach_the_change(repo, edit, tests, once, expected):
    hit, own, may, _ = pick(repo, changed(repo, **edit), tests, once=once)
    assert (hit, own, may) == ({}, set(), expected)


def test_what_is_newer_than_the_table_may_reach_the_change(repo):
    ch = changed(repo, **{C: ("return a\n", "return -a\n")})
    assert pick(repo, ch, NONE, run_somewhere=False)[2] == set(IDS), "no test is recorded to run the changed function"
    assert pick(repo, changed(repo, **{C: ("LIMIT = 3", "LIMIT = 4")}), NONE | {IDS[0]: {f"{C}::outer.<locals>.inner"}}, run_somewhere=False)[3][IDS[1]] == (
        f"every test may: no test is recorded to run: {C}::limited"), "it only mentions the changed name"
    case = "tests/test_names.py::test_text[new]"
    assert pick(repo, ch, NONE, ids=[*IDS, case])[2] == {case}
    since = ct.Changes(functions={"src/boardproof/user.py::calls"}, files={"src/boardproof/user.py"})
    seen = NONE | {IDS[1]: {"src/boardproof/user.py::calls"}, "tests/test_gone.py::u": {"src/boardproof/user.py::calls"}}
    assert pick(repo, ch, seen, since=since)[2] == {IDS[1]}
    table = reach.Table("a" * 40, {t: set() for t in IDS})
    assert set(ct.candidates(ch, table, ct.Tree(repo), IDS, None)[2]) == set(IDS), "the state of the table is not known"


def test_a_kept_answer_hides_what_lies_behind_it_and_the_later_test_may_reach_it(repo):
    ch = changed(repo, **{C: ("return a\n", "return -a\n")})
    inner, keeper = f"{C}::outer.<locals>.inner", "src/boardproof/user.py::calls"
    hit, _, may, _ = pick(repo, ch, NONE | {IDS[0]: {inner, keeper}, IDS[1]: {keeper}}, unsure={keeper, reach.LIMITS[0]})
    assert (set(hit), may) == ({IDS[0]}, {IDS[1]})
    assert pick(repo, ch, NONE | {IDS[0]: {inner}, IDS[1]: {keeper}}, unsure={keeper})[2] == set(), "nothing changed lies behind it"


def test_a_python_file_that_left_may_reach_a_test_that_names_its_path(repo):
    (repo / "tests/test_a.py").write_text("# asks for src/boardproof/user.py\ndef test_one(): pass\ndef test_two(): pass\n", encoding="utf-8")
    commit(repo)
    (repo / "src/boardproof/user.py").unlink()
    may = pick(repo, changed(repo), NONE)[3]
    assert {t for t, why in may.items() if why == "its file names a changed file"} == {IDS[0], IDS[1]}


def test_changed_and_new_tests_are_the_tickets_own_and_a_new_case_reaches_what_its_function_does(repo):
    ch = changed(repo, **{"tests/test_a.py": ("def test_one(): pass", "def test_one(): assert 1"), "tests/test_new.py": (None, "def test_n(): pass\n"),
                          C: ("return x\n", "return -x\n")})
    ids = [*IDS, "tests/test_new.py::test_n", "tests/test_names.py::test_text[new]"]
    hit, own, may, _ = pick(repo, ch, NONE | {IDS[3]: {f"{C}::used"}}, ids=ids)
    assert own == {IDS[0], "tests/test_new.py::test_n"} and may == set()
    assert IDS[1] in hit and "tests/test_names.py::test_text[new]" in hit


def test_a_kept_answer_hides_a_changed_file_too(repo):
    keeper = "src/boardproof/user.py::calls"
    ch = changed(repo, **{"docs/A.md": ("a", "c")})
    assert pick(repo, ch, NONE | {IDS[0]: {"docs/A.md", keeper}, IDS[1]: {keeper}}, unsure={keeper})[2] == {IDS[1]}
    assert pick(repo, ch, NONE | {"tests/test_gone.py::u": {"docs/A.md", keeper}, IDS[1]: {keeper}}, unsure={keeper})[2] == {IDS[1]}, (
        "the test that met the change is gone")
    assert pick(repo, ch, NONE | {IDS[1]: {keeper}}, files={"tests/test_gone.py": {"docs/A.md", keeper}}, unsure={keeper})[2] == {IDS[1]}, (
        "a file met it while it was collected")


def test_each_change_gets_a_test_before_one_change_gets_many_and_the_limit_holds():
    many = {f"tests/test_m.py::test_{i}": {"a": 1.0} for i in range(6)}
    hit = many | {"tests/test_x.py::rare": {"b": 1.0}, "tests/test_x.py::dear": {"a": 1.0, "b": 1.0}}
    seconds = dict.fromkeys(many, 1.0) | {"tests/test_x.py::rare": 2.0, "tests/test_x.py::dear": 30.0, "own": 1.0, "maybe": 0.5, "maybe dear": 9.0}
    # Issue 713: the limit is the wall time of the run (start, files and the end of it included), no longer 4 x summed.
    out = ct.order(hit, {"own"}, {"maybe": "x", "maybe dear": "x"}, seconds, 7.0)
    assert out.chosen[0] == "own" and out.wall <= 7 and "tests/test_x.py::dear" in out.not_run
    out = ct.order(hit, {"own"}, {"maybe": "x", "maybe dear": "x"}, seconds, 14.0)
    assert "tests/test_x.py::rare" in out.chosen[:3], "the change that nothing else covers"
    assert out.wall <= 14 and out.chosen[-1] == "maybe" and out.may == ["maybe dear"] and out.not_run == ["tests/test_x.py::dear"]
    everything = {*out.chosen, *out.not_run, *out.may}
    assert everything == {*hit, "own", "maybe", "maybe dear"}, "nothing is left out without a word"


def test_many_short_tests_cost_their_files_and_their_number_and_long_ones_the_end_of_the_run():
    # Issue 713: 1200 tests of 10 ms are 3 s on 4 workers by their seconds; their 400 files alone take far longer.
    hit = {f"tests/test_{f}.py::test_{i}": {"a": 1.0} for f in range(400) for i in range(3)}
    out = ct.order(hit, set(), {}, dict.fromkeys(hit, 0.01), 30.0)
    files = len({t.partition("::")[0] for t in out.chosen})
    assert 0 < len(out.chosen) < len(hit) and out.wall <= 30 and {*out.chosen, *out.not_run} == set(hit)
    assert out.wall == pytest.approx(ct.estimate(len(out.chosen), files, out.seconds, 0.01))
    assert ct.estimate(999, 100, 0, 0) == pytest.approx(2 + 0.02 * 100 + 3.5 + (0.0015 * 999 + 1.0 * 100) / 4)
    # measured: 2011 short tests of 65 files had 146 to go after 29 s
    assert ct.estimate(2011, 65, 19.2, 0.1) > 45
    # inferred, not measured: 4000 tests of 346 files, 46 s recorded and 0.1 s each, need about 121 s (late module fixtures)
    assert 121 <= ct.estimate(4000, 346, 46, 0.1) <= 130
    # measured: 21 tests of 21 files, 197.9 s recorded and at most 17.4 s each, took 58.2 s
    assert 58.2 <= ct.estimate(21, 21, 197.9, 17.4) <= 75


@pytest.mark.parametrize("where,limit,chosen", [("reach", 240, True), ("may", 240, True), ("reach", 9, False)])
def test_the_check_of_always_is_chosen_or_named(where, limit, chosen):
    # Review 1 of issue 713: with nothing else chosen it was in no list at all.
    guard, other = "g.py::check", "t.py::a"
    hit = {guard: {"a": 1.0}} | ({} if chosen else {other: {"a": 1.0}})
    reached, may = (hit, {}) if where == "reach" else ({}, dict.fromkeys(hit, "x"))
    out = ct.order(reached, set(), may, {guard: 11.0, other: 0.1}, limit, [guard])
    assert sorted(out.chosen + out.not_run + out.may) == sorted(hit) and (guard in out.chosen) is chosen
    assert not chosen or out.why[guard] == "always"


def test_the_tests_of_a_file_run_together_in_the_order_of_the_collection():
    ids = ["a.py::1", "a.py::2", "b.py::1", "b.py::2"]
    assert ct.run_order(["b.py::2", "a.py::2", "b.py::1", "a.py::1"], ids) == ["b.py::1", "b.py::2", "a.py::1", "a.py::2"]


def test_a_test_without_a_time_costs_the_average_of_its_function_or_file_or_of_all():
    seconds = {"tests/a.py::f[1]": 1.0, "tests/a.py::f[2]": 3.0, "tests/a.py::g": 8.0}
    ids = ["tests/a.py::f[1]", "tests/a.py::f[3]", "tests/a.py::h", "tests/b.py::x"]
    assert list(ct.cost(seconds, ids).values()) == [1.0, 2.0, 4.0, 4.0]


# --------------------------------------------------------------------------- the tests that read the files (issue 716)


def _listed() -> list[str]:
    return [f"tests/{name}" for _, names in ct.SCANS for name in names]


@pytest.fixture(scope="module")
def scan_ids():
    """One id for every listed test, a whole file as each test function it holds."""
    ids = []
    for selector in _listed():
        file, _, name = selector.partition("::")
        found = re.findall(r"^(?:async )?def (test_\w+)", (ROOT / file).read_text(encoding="utf-8"), re.M)
        assert name in found if name else found, f"{selector} is listed in SCANS and does not exist"
        ids += [selector] if name else [f"{file}::{f}" for f in found]
    return list(dict.fromkeys(ids))


# The five failures that the ticket's own tests did not show, and then one change for each rule of SCANS.
@pytest.mark.parametrize("changed,expected", [
    ("src/boardproof/outside_changes.py", "test_ratchets.py::test_tools_that_may_not_write_reach_only_their_frozen_sites"),
    ("docs/wiki/protect-board-files.md", "test_wiki.py::test_every_backticked_tool_name_is_registered"),
    ("tests/test_cloud_setup.py", "test_kicad_demos.py::test_no_test_reaches_a_path_in_a_home_directory"),
    ("src/boardproof/toolsets/placement.py", "test_object_keys.py::test_every_tool_that_takes_an_object_has_an_example"),
    ("src/boardproof/sheet_current.py", "test_usage_log.py::test_every_status_word_the_source_assigns_is_on_the_list"),
    ("src/boardproof/toolsets/verification.py", "test_description_gate_wording.py::test_no_description_claims_a_board_is_complete_or_ready"),
    ("src/boardproof/server.py", "test_argument_hints.py"),
    ("tests/tool_cases/add_text.py", "test_object_keys.py::test_every_tool_that_takes_an_object_has_an_example"),
    (".claude/skills/kicad-pcb/SKILL.md", "test_skill_tool_names.py"),
    (".claude/skills/kicad-pcb/placement.md", "test_skill_texts.py"),
    ("evals/run.py", "test_rung2_batch.py::test_evals_write_kicad_files_only_through_the_write_layer"),
    ("docs/dispatch/dispatching.md", "test_workflow_docs.py"),
    ("CLAUDE.md", "test_workflow_docs.py"),
    ("scripts/git-hooks/pre-push", "test_hook_install.py::test_every_hook_is_stored_executable_in_the_index"),
    (".gitattributes", "test_repo_state.py::test_every_no_text_pattern_of_this_repository_is_covered"),
    ("third_party/new.txt", "test_docs_layout.py::test_no_tracked_file_names_an_old_top_level_path"),
    # tool text is also built from constants of modules outside toolsets/
    ("src/boardproof/zone_corners.py", "test_description_gate_wording.py::test_no_description_claims_a_board_is_complete_or_ready"),
    # one row for each further group
    ("src/boardproof/silk.py", "test_ratchets.py::test_commits_are_the_frozen_list"),
    ("src/boardproof/silk.py", "test_write_guard.py"),
    ("src/boardproof/silk.py", "test_subprocess_decoding.py::test_every_subprocess_call_in_src_names_its_decoding"),
    ("README.md", "test_docs_tool_counts.py"),
    ("tests/test_x.py", "test_hermetic_git.py::test_no_test_runs_a_bare_subprocess_git_call"),
    ("evals/run.py", "test_project_types_design_rules.py::test_the_project_files_of_the_repository_are_read_as_written"),
    ("tests/fixtures/issue643_cases/C01/a.txt", "test_issue643_cases.py::test_every_input_has_its_recorded_bytes"),
    (".claude/settings.json", "test_session_settings.py"),
    ("docs/known-facts/schematic.md", "test_find_overlaps_pin_text_findings.py::test_the_wording_of_tool_text_skill_and_architecture_is_pinned"),
])
def test_a_changed_file_takes_the_tests_that_read_its_folder(changed, expected, scan_ids):
    taken = ct.scans({changed}, scan_ids)
    assert any(t == f"tests/{expected}" or t.startswith(f"tests/{expected}::") for t in taken), taken


def test_what_failed_before_comes_first_in_the_list(scan_ids):
    taken = [ct.function_of(t) for t in ct.scans({"src/boardproof/x.py", "tests/test_x.py", "docs/wiki/a.md"}, scan_ids)]
    first_other = min(n for n, t in enumerate(taken) if t.startswith("tests/test_argument_hints.py"))
    for known in ("test_kicad_demos.py::test_no_test_reaches_a_path_in_a_home_directory", "test_wiki.py::test_every_backticked_tool_name_is_registered",
                  "test_object_keys.py::test_every_tool_that_takes_an_object_has_an_example",
                  "test_usage_log.py::test_every_status_word_the_source_assigns_is_on_the_list",
                  "test_description_gate_wording.py::test_no_description_claims_a_board_is_complete_or_ready",
                  "test_ratchets.py::test_tools_that_may_not_write_reach_only_their_frozen_sites"):
        assert taken.index(f"tests/{known}") < first_other, known


def test_a_change_of_a_script_takes_no_scan_of_the_sources_or_the_tools(scan_ids):
    files = {t.partition("::")[0] for t in ct.scans({"scripts/issues.py"}, scan_ids)}
    assert files and not files & {"tests/test_ratchets.py", "tests/test_wiki.py", "tests/test_object_keys.py"}


def test_the_listed_tests_are_taken_before_the_ranked_ones_while_they_fit_and_their_time_is_counted():
    seconds = {"s.py::a": 8.0, "s.py::big": 40.0, "s.py::b": 4.0, "r.py::r": 1.0}
    out = ct.order({"r.py::r": {"x": 1.0}}, set(), {}, seconds, 18.0, scans=["s.py::a", "s.py::big", "s.py::b"])
    assert out.chosen[:2] == ["s.py::a", "s.py::b"] and "s.py::big" not in out.chosen, "in list order, each if it still fits"
    assert out.why["s.py::a"] == out.why["s.py::b"] == "always"
    assert out.wall <= 18 and out.wall == pytest.approx(ct.estimate(len(out.chosen), 1 + ("r.py::r" in out.chosen), out.seconds, 8.0))
    alone = ct.order({}, set(), {}, seconds, 18.0, scans=["s.py::a"])
    assert alone.chosen == ["s.py::a"], "also when nothing else reaches the change"


def _choose_with_scans(repo, monkeypatch, limit):
    (repo / ct.SECONDS).parent.mkdir(parents=True, exist_ok=True)
    (repo / ct.SECONDS).write_text("file,test,seconds,part,result\n" + "".join(
        f"tests/{t},1,ran\n" for t in ("test_a.py,test_one,0.1", "test_a.py,test_two,20",
                                       "test_spy.py,test_spy[1],16", "test_spy.py,test_spy[2],16")), encoding="utf-8")
    monkeypatch.setattr(ct, "SCANS", ((("src/",), ("test_a.py", "test_spy.py")),))
    commit(repo)
    table = reach.Table(git(repo, "rev-parse", "HEAD"), {t: set() for t in IDS})
    (repo / "evals/suite_times/reach.json.xz").write_bytes(reach.dump(table))
    (repo / C).write_text("def used(x):\n    return -x\n", encoding="utf-8")
    ids = [*IDS[:2], "tests/test_spy.py::test_spy[1]", "tests/test_spy.py::test_spy[2]"]
    return ct.choose(repo, ct.Tree(repo, "HEAD"), ct.Tree(repo), [C], ids, limit)


def test_a_listed_test_counts_for_more_than_its_recorded_seconds(repo, monkeypatch):
    monkeypatch.setattr(ct, "SCAN_FACTOR", 200.0)
    out = _choose_with_scans(repo, monkeypatch, 10.0)  # 0.1 s recorded would fit, 20 s do not
    assert IDS[0] in out.unfit and IDS[0] not in out.chosen
    assert "test_a.py::test_one (1 test, 0 s)" in "\n".join(ct.report(out)), "named with its recorded seconds"


def test_a_listed_test_that_is_left_out_is_named(repo, monkeypatch):
    out = _choose_with_scans(repo, monkeypatch, 10.0)
    assert out.chosen[0] == IDS[0] and out.why[IDS[0]] == "always", "as a listed test, not by the ranked choice"
    assert out.seconds == pytest.approx(0.1), "the recorded seconds, without the factor"
    text = "\n".join(ct.report(out))
    # two cases of 16 s are one test of 32 s: too slow to be taken always
    assert "always: not taken, over 30 s summed: tests/test_spy.py::test_spy (2 tests, 32 s)" in text, text
    assert "always: not taken, no time within the limit: tests/test_a.py::test_two (1 test, 20 s)" in text, text


# --------------------------------------------------------------------------- run_tests.py --changed


@pytest.fixture
def runnable(repo):
    for name in ("run_tests.py", "batch_gate.py", "changed_tests.py", "reach_table.py", "suite_shards.py", "pytest_plugins/run_progress.py"):
        (repo / "scripts" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    (repo / ct.SECONDS).parent.mkdir(parents=True)
    (repo / ct.SECONDS).write_text("file,test,seconds,part,result\ntests/test_a.py,test_one,0.1,1,ran\n", encoding="utf-8")
    commit(repo)
    table = reach.Table(git(repo, "rev-parse", "HEAD"), {t: set() for t in IDS} | {IDS[0]: {f"{C}::used"}})
    (repo / "evals/suite_times/reach.json.xz").write_bytes(reach.dump(table))
    commit(repo)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def run(repo, *args):
    done = subprocess.run([sys.executable, str(repo / "scripts/run_tests.py"), *args], capture_output=True, text=True, timeout=90,
                          env={**os.environ, "BOARDPROOF_PYTHON": sys.executable})
    return done.returncode, done.stdout + done.stderr


def test_changed_runs_the_choice_and_names_the_rest(runnable):
    path = runnable / C
    path.write_text(path.read_text(encoding="utf-8").replace("return x\n", "return -x\n"), encoding="utf-8")
    rc, out = run(runnable, "--changed")
    assert rc == 0 and "2 passed" in out, out
    assert "1 commit(s) before HEAD; 0 of the 4 tests are not in it" in out and "reaches: 2 (test_a 1, test_spy 1)" in out
    rc, out = run(runnable, "--changed", "--limit", "0.01")
    assert rc == 76 and "no test in the time limit reaches the change; nothing ran" in out, "never the whole suite instead"
    names = Path(re.search(r"not run, by name: (\S+)", out)[1]).read_text(encoding="utf-8").splitlines()
    assert {t for t in names if not t.startswith("#")} == set(IDS), "every collected test is named"
    (runnable / "evals/suite_times/reach.json.xz").write_bytes(b"half a table")
    rc, out = run(runnable, "--changed")
    assert "FALLBACK: no table of what the tests reach" in out and "Choose the rest by hand" in out and "chosen:" not in out
    assert rc == 76 and "nothing ran" in out, "none of the lists' files is here, and that never means the whole suite"


def test_changed_always_takes_the_publishability_check_along(runnable):
    # Issue 710: with the table, and without one; never when nothing else was chosen.
    path = runnable / C
    path.write_text(path.read_text(encoding="utf-8").replace("return x\n", "return -x\n"), encoding="utf-8")
    guard = "tests/test_gate_publishable.py::test_the_real_tracked_files_are_publishable"
    assert guard.partition("::")[2] in (ROOT / "tests/test_gate_publishable.py").read_text(encoding="utf-8")
    file = runnable / "tests/test_gate_publishable.py"
    file.write_text("import pytest\n\n@pytest.mark.parametrize('n', range(9))\ndef test_other(n): pass\n\ndef test_the_real_tracked_files_are_publishable(): pass\n", encoding="utf-8")
    rows = "".join(f"tests/test_gate_publishable.py,test_other[{n}],100,1,ran\n" for n in range(9))
    rows += "".join(f"tests/{t},0.1,1,ran\n" for t in ("test_a.py,test_one", "test_a.py,test_two", "test_spy.py,test_spy"))
    (runnable / ct.SECONDS).write_text("file,test,seconds,part,result\n" + rows +
                                       f"tests/test_gate_publishable.py,{guard.partition('::')[2]},6,1,ran\n", encoding="utf-8")
    commit(runnable)
    git(runnable, "update-ref", "refs/remotes/origin/main", "HEAD")
    path.write_text(path.read_text(encoding="utf-8").replace("return -x\n", "return x + 0\n"), encoding="utf-8")
    rc, out = run(runnable, "--changed", "--limit", "30")  # too short for all that may reach the change (issue 713: wall time)
    assert rc == 0 and guard in Path(re.search(r"log: (\S+)\.log", out)[1] + "-chosen.log").read_text(encoding="utf-8").splitlines(), out
    assert "  always: 1 (test_gate_publishable 1)" in out
    assert Path(re.search(r"log: (\S+)\.log", out)[1] + "-chosen.log").read_text(encoding="utf-8").startswith(guard), "first"
    rest = Path(re.search(r"not run, by name: (\S+)", out)[1]).read_text(encoding="utf-8")
    assert "test_other[8]" in rest and guard not in rest, "it is not in both lists"
    # issue 713: at 14 s the recorded 6 s would fit (about 12 s of wall time), the measured 11 s do not (about 17 s)
    rc, out = run(runnable, "--changed", "--limit", "14")
    assert rc == 0 and f"does not fit the limit: {guard}" in out, out
    assert f"\n{guard}  # " in Path(re.search(r"not run, by name: (\S+)", out)[1]).read_text(encoding="utf-8"), "named"
    (runnable / "evals/suite_times/reach.json.xz").write_bytes(b"half a table")
    rc, out = run(runnable, "--changed")
    assert "FALLBACK" in out and rc == 0 and "1 passed" in out, out


def test_changed_ends_at_its_limit_and_names_what_passed_failed_and_did_not_run(runnable):
    # Issue 713: the recorded times are wrong here (one test hangs), and the run still ends at --limit with a result.
    (runnable / "tests/test_a.py").write_text("def test_one(): pass\ndef test_two(): assert 0, 'why two'\n", encoding="utf-8")
    (runnable / "tests/test_spy.py").write_text("import time\ndef test_spy(): time.sleep(60)\n", encoding="utf-8")
    (runnable / ct.SECONDS).write_text("file,test,seconds,part,result\ntests/test_a.py,test_one,0.01,1,ran\n"
                                       "tests/test_spy.py,test_spy,0.1,1,ran\ntests/test_a.py,test_two,0.5,1,ran\n", encoding="utf-8")
    choosing = runnable / "scripts/changed_tests.py"  # a shorter end, so that the test waits less
    choosing.write_text(choosing.read_text(encoding="utf-8").replace("END_S = 3.5", "END_S = 1.0"), encoding="utf-8")
    commit(runnable)
    table = reach.Table(git(runnable, "rev-parse", "HEAD"), {t: {f"{C}::used"} for t in IDS[:3]} | {IDS[3]: set()})
    (runnable / "evals/suite_times/reach.json.xz").write_bytes(reach.dump(table))
    commit(runnable)
    git(runnable, "update-ref", "refs/remotes/origin/main", "HEAD")
    path = runnable / C
    path.write_text(path.read_text(encoding="utf-8").replace("return x\n", "return -x\n"), encoding="utf-8")
    rc, out = run(runnable, "--changed", "--limit", "6")
    assert rc == 124 and "TIMEOUT after 6 s: no result" in out, out
    assert "partial run of 3 selected tests: 1 passed, 1 failed, 0 skipped, 1 did not run or finish" in out, out
    assert f"FAILED {IDS[1]}" in out and "did not run or finish, per file: test_spy 1" in out, out
    names = Path(re.search(r"every test by name: (\S+)", out)[1]).read_text(encoding="utf-8")
    assert f"# passed: 1\n{IDS[0]}\n# failed: 1\n{IDS[1]}\n" in names and f"# did not run or finish: 1\n{IDS[2]}\n" in names
    assert "why two" in names, "the failure is not lost with the summary that never came"
    chosen = Path(re.search(r"log: (\S+)\.log", out)[1] + "-chosen.log").read_text(encoding="utf-8").split()
    assert chosen == IDS[:3], "by value the spy test comes second; the tests of a file run together"


def test_changed_without_a_change_or_with_a_path_runs_nothing(runnable):
    assert run(runnable, "--changed")[0] == 76
    assert run(runnable, "--changed", "-k", "one")[0] == 2, "it would narrow the choice unseen"
    (runnable / "tests/test_broken.py").write_text("import nothing_like_this\n", encoding="utf-8")
    rc, out = run(runnable, "--changed")
    assert rc == 76 and "the suite could not be collected" in out and "chosen:" not in out
    assert run(runnable, "--changed", "tests/test_a.py")[0] == 2
    assert run(runnable, "--base", "HEAD", "tests/test_a.py")[0] == 2


def test_a_table_of_a_commit_that_this_clone_does_not_hold_rules_nothing_out(runnable, tmp_path):
    other = tmp_path / "reach.json.xz"
    (tmp_path / "reach.json.xz").write_bytes(reach.dump(reach.Table("a" * 40, {t: set() for t in IDS})))
    (runnable / "docs/A.md").write_text("new", encoding="utf-8")
    choice = ct.choose(runnable, ct.Tree(runnable, "HEAD"), ct.Tree(runnable), ["docs/A.md"], IDS, 60, other)
    assert "which this clone does not hold: its age is unknown" in choice.notes[0]
    assert {t for t, why in choice.why.items() if why == "may reach"} == set(IDS) and choice.no_sign == []


@pytest.mark.parametrize("table", ["usable", "none"])
def test_changed_runs_the_listed_tests_of_a_changed_folder(runnable, table):
    # Issue 716: with a table and without one; the test calls nothing of the change.
    (runnable / "tests/test_wiki.py").write_text("def test_every_backticked_tool_name_is_registered(): pass\n", encoding="utf-8")
    commit(runnable)
    git(runnable, "update-ref", "refs/remotes/origin/main", "HEAD")
    if table == "none":
        (runnable / "evals/suite_times/reach.json.xz").write_bytes(b"half a table")
    (runnable / "docs/wiki").mkdir(parents=True)
    (runnable / "docs/wiki/page.md").write_text("`no_tool`\n", encoding="utf-8")
    rc, out = run(runnable, "--changed")
    assert rc == 0 and "1 passed" in out, out


@pytest.mark.parametrize("table", ["usable", "none"])
def test_changed_names_a_listed_test_that_is_too_slow_and_does_not_run_it(runnable, table):
    (runnable / "tests/test_wiki.py").write_text("def test_every_backticked_tool_name_is_registered(): raise AssertionError\n", encoding="utf-8")
    with (runnable / ct.SECONDS).open("a", encoding="utf-8") as f:
        f.write("tests/test_wiki.py,test_every_backticked_tool_name_is_registered,100,1,ran\n")
    commit(runnable)
    git(runnable, "update-ref", "refs/remotes/origin/main", "HEAD")
    if table == "none":
        (runnable / "evals/suite_times/reach.json.xz").write_bytes(b"half a table")
    (runnable / "docs/wiki").mkdir(parents=True)
    (runnable / "docs/wiki/page.md").write_text("`no_tool`\n", encoding="utf-8")
    rc, out = run(runnable, "--changed", "--limit", "60")
    assert "always: not taken, over 30 s summed: tests/test_wiki.py::test_every_backticked_tool_name_is_registered" in out, out
    assert rc == 76 and "failed" not in out, out
    if table == "usable":
        names = Path(re.search(r"not run, by name: (\S+)", out)[1]).read_text(encoding="utf-8")
        assert "(no time or too slow): 1\ntests/test_wiki.py::" in names


def test_without_a_table_the_slow_note_names_no_changed_file_and_says_when_it_cannot_tell(runnable):
    (runnable / "evals/suite_times/reach.json.xz").write_bytes(b"half a table")
    with (runnable / ct.SECONDS).open("a", encoding="utf-8") as f:
        f.write("tests/test_wiki.py,test_every_backticked_tool_name_is_registered,100,1,ran\n")
    (runnable / "tests/test_wiki.py").write_text("def test_every_backticked_tool_name_is_registered(): pass\n", encoding="utf-8")
    (runnable / "docs/wiki").mkdir(parents=True)
    (runnable / "docs/wiki/page.md").write_text("`no_tool`\n", encoding="utf-8")
    rc, out = run(runnable, "--changed")  # the slow test is triggered and its own file is changed: it runs whole
    assert rc == 0 and "1 passed" in out and "always: not taken" not in out, out
    (runnable / ct.SECONDS).unlink()
    rc, out = run(runnable, "--changed")
    assert "the recorded seconds are not readable, so no slow test is told apart" in out, out


def test_the_recorded_fixtures_stand_in_place_of_the_late_wait_and_a_file_without_a_record_keeps_it():
    # Issue 720.
    assert ct.late_fixtures(["a", "b"], {"a": 3.0, "b": 5.0}) == 5.0
    assert ct.late_fixtures(["a", "b"], {"a": 3.0}) == ct.LATE_S
    assert ct.late_fixtures(["a", "b"], {"a": 40.0}) == 40.0
    hit = {f"tests/test_{f}.py::test_{i}": {"x": 1.0} for f in "ab" for i in range(1000)}
    seconds = dict.fromkeys(hit, 0.001)
    none = ct.order(hit, set(), {}, seconds, 240.0)
    for files, late in ((("a", "b"), 2.0), (("a",), ct.LATE_S)):
        out = ct.order(hit, set(), {}, seconds, 240.0, fixtures={f"tests/test_{f}.py": 2.0 for f in files})
        assert out.wall == pytest.approx(none.wall - ct.LATE_S + late), files


def test_a_dear_recorded_fixture_holds_the_choice_inside_its_limit():
    # Review 1 of issue 720: the late wait counts while the choice is made, not only in the figure at the end.
    hit = {f"tests/test_a.py::test_{i}": {"x": 1.0} for i in range(3000)}
    out = ct.order(hit, set(), {}, dict.fromkeys(hit, 0.05), 90.0, fixtures={"tests/test_a.py": 60.0})
    assert len(out.chosen) >= ct.LATE_TESTS and out.wall <= 90


def test_the_choice_reads_the_fixtures_from_the_record(repo, monkeypatch):
    seen = []
    real = ct.order
    monkeypatch.setattr(ct, "order", lambda *args: seen.append(args[7:]) or real(*args))
    (repo / ct.suite_shards.TIMES).parent.mkdir(parents=True, exist_ok=True)
    (repo / ct.suite_shards.TIMES).write_text("tests/test_a.py\t2\t20.1\t33.0\n", encoding="utf-8")
    _choose_with_scans(repo, monkeypatch, 60.0)
    assert seen == [({"tests/test_a.py": 33.0},)]
