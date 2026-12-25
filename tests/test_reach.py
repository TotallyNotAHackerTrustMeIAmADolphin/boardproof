"""Issue 676: what each test reaches. ``tests/_reach.py`` watches a made-up suite through the gate's
``--shard --record``; ``scripts/reach_table.py`` stores it and carries it through issue comments."""

import importlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

import tests.test_batch_gate as base
import tests.test_suite_shards as suite
from tests import _reach
from tests.test_suite_shards import SHA, gate, result_of, run, shards

ROOT = Path(__file__).resolve().parents[1]
repo, root = suite.repo, suite.root  # fixtures
reach = importlib.import_module("reach_table")  # test_suite_shards put scripts/ on the path

SRC = '''import functools
from pathlib import Path
HERE = Path(__file__).parent
TABLE = (HERE / "table.txt").read_text()
def outer(xs):
    return sorted(xs, key=lambda x: helper(x))
def helper(x):
    return x
def for_the_fixture():
    return 1
@functools.cache
def cached():
    return under_cache()
def under_cache():
    return (HERE / "cached.txt").read_text()
def in_inner(): pass
def in_same(): pass
def in_session(): pass
def at_the_end(): pass
def last(): pass
def at_import(): pass
def for_this_file(): pass
def deeper(): pass
@functools.cache
def low(): deeper()
@functools.cache
def high(): low()
KEPT = {}
def keeps(k): KEPT[k] = 1
def keeps_too(k): KEPT.setdefault(k, 1)
def reads(k): return KEPT[k]
def local(k):
    mine = {}
    mine[k] = 1
@functools.cache
def raising(): raise ValueError
@functools.cache
def many(i): pass
@functools.cache
def small(): pass
at_import()
def never():
    pass
'''
TESTS = '''import inspect, linecache, os, subprocess, sys
from pathlib import Path
import pytest
from boardproof import code
DOC = Path("docs/COLLECTED.md").read_text()
code.for_this_file()
linecache.cache["<gen>"] = (7, None, ["made up"], "<gen>")
@pytest.fixture(scope="module")
def wide():
    return code.for_the_fixture()
@pytest.fixture(scope="module")
def by_name():
    return code.helper(1)
def test_first(wide): code.outer([1]); code.cached()
def test_second(wide): code.outer([2]); code.cached()
def test_third(request): request.getfixturevalue("by_name")
def test_fourth(request): request.getfixturevalue("by_name")
def test_reads(tmp_path):
    (tmp_path / "x").write_text("x"); (tmp_path / "x").read_text()
    Path("docs/READ.md").read_text(); list(Path("docs").iterdir())
    Path("docs/WRITTEN.md").write_text("w")
def test_child(): subprocess.run([sys.executable, "-c", "pass", "docs/READ.md"], check=True)
def test_nothing(): pass
def test_broken_import():
    code.helper(1)
    with pytest.raises(ImportError): from tests import broken  # noqa
def test_raising_cache():
    with pytest.raises(ValueError): code.raising()
def test_after_both(): code.helper(1)
def test_generated_line(): assert linecache.getline("<gen>", 1) == "made up"
def test_the_folder_is_gone(tmp_path, monkeypatch, request):
    gone = tmp_path / "gone"; gone.mkdir(); monkeypatch.chdir(gone); gone.rmdir()
    request.getfixturevalue("late")
@pytest.fixture(scope="module")
def late(): pass
@pytest.mark.parametrize("n", range(3))
def test_cache_in_cache(n):
    if n == 0: code.low()
    code.high.cache_clear() if n == 1 else None
    code.high()
def test_twin():
    from boardproof import twin
    twin.same()
def test_many_hit():
    for i in (0, 1, 2, 3, 4, 5, 5): code.many(i)
def test_source_a(): inspect.getsource(code)
def test_source_b(): inspect.getsource(code)
@pytest.fixture(scope="module")
def inner(): return code.in_inner()
@pytest.fixture(scope="module")
def around(request): return request.getfixturevalue("inner")
def test_around_a(around): pass
def test_around_b(around): pass
@pytest.fixture(scope="module")
def same(same): return code.in_same()
def test_same_a(same): pass
def test_same_b(same): pass
@pytest.fixture(scope="module")
def ends():
    yield
    code.at_the_end()
def test_ends_a(ends): pass
def test_ends_b(ends): pass
def test_after(): from tests import helper  # noqa
def test_little_stack():
    base, frame = 0, sys._getframe()
    while frame: frame, base = frame.f_back, base + 1
    def depth(run):  # how many frames deep ``run`` can still be called
        n, old = 0, sys.getrecursionlimit()
        def down(n): return run() if n == 0 else down(n - 1)
        sys.setrecursionlimit(base + 60)
        try:
            while True:
                code.small.cache_clear()
                exec("def probe(): return 1", space)  # a new function each time: its start is always a first one
                down(n); n += 1
        except RecursionError: return n
        finally: sys.setrecursionlimit(old)
    space = {}
    found = [depth(lambda: space["probe"]()), depth(lambda: code.small()), depth(lambda: os.listdir("/"))]
    Path(os.environ["DEPTHS"]).open("a").write(" ".join(map(str, found)) + "\\n")
def test_fails(): code.never(); raise ValueError
'''


@pytest.fixture
def recorded(repo, capsys, monkeypatch, tmp_path):
    """(printed lines without, printed lines with the recording, the table) of the made-up suite."""
    for name, text in {"src/boardproof/code.py": SRC, "src/boardproof/table.txt": "t", "src/boardproof/cached.txt": "c",
                       "tests/test_d.py": TESTS, "src/boardproof/twin.py": "def same(): pass\n", "src/boardproof/other_twin.py": "def same(): pass\n",
                       "tests/broken.py": "raise ImportError\n", "docs/COLLECTED.md": "", "docs/HELPER.md": "",
                       "tests/helper.py": "from pathlib import Path\nfrom boardproof import code\ncode.last()\nPath('docs/HELPER.md').read_text()\n", "docs/READ.md": "", "docs/WRITTEN.md": "w"}.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    with (repo / "tests" / "conftest.py").open("a", encoding="utf-8") as f:  # loads boardproof.code before any test
        f.write("import pytest\nfrom boardproof import code, other_twin\nother_twin.same()\n@pytest.fixture(scope='session')\ndef same(): return code.in_session()\n")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")  # so that every import opens the source
    monkeypatch.setenv("DEPTHS", str(tmp_path / "depths"))
    (repo / "tests" / "_reach.py").write_bytes((ROOT / "tests" / "_reach.py").read_bytes().replace(b"CACHED_CALLS = 2000", b"CACHED_CALLS = 5"))
    base._git(repo, "add", "-A")
    base._git(repo, "commit", "-qm", "code to reach")
    plain = run(repo, capsys, "--shard", "1/1", "--workers", "2")
    watched = run(repo, capsys, "--shard", "1/1", "--workers", "2", "--record")
    text = "".join(Path(m[1]).read_text(encoding="utf-8") for m in map(re.compile(r"shard reach: (\S+) ").match, watched[1]) if m)
    return plain, watched, text


def test_a_recorded_shard_names_what_each_test_reaches_and_keeps_its_verdict(recorded):
    (rc, plain), (rc_watched, watched), text = recorded
    assert rc == rc_watched == 1 and plain[-1] == watched[-1] and "(1 new failure(s))" in plain[-1]
    ran = [shards.read_results(Path(result_of(lines)).read_text(encoding="utf-8"))[0][0]
           for lines in (plain, watched)]
    assert ran[0]["ran"] == ran[1]["ran"] and ran[0]["failed"] == ran[1]["failed"] == ["tests/test_d.py::test_fails"]

    table, problems = reach.join(text)
    assert problems == []

    def of(name):
        return {u.removeprefix("src/boardproof/") for u in table.tests[f"tests/test_d.py::{name}"]
                if not u.startswith("tests/_test_times.py::")}  # its hooks run for every test

    for name in ("test_first", "test_second"):  # in whichever worker each ran, and whoever built the fixture
        assert {"code.py::outer", "code.py::helper", "code.py::for_the_fixture", "tests/test_d.py::wide"} <= of(name)
        assert {"code.py::cached", "code.py::under_cache", "cached.txt"} <= of(name), "an answer from the cache"
        assert f"tests/test_d.py::{name}" not in of(name)
    assert of("test_reads") == {"docs/READ.md", "docs/"}, "no file outside the tree, none it writes"
    assert of("test_child") == {"!python", "docs/READ.md"}
    assert of("test_nothing") == set()
    assert "code.py::never" in of("test_fails")
    for a in "ab":
        assert "code.py" in of(f"test_source_{a}")
        assert "code.py::in_inner" in of(f"test_around_{a}")
        assert {"code.py::in_same", "code.py::in_session"} <= of(f"test_same_{a}")
        assert "code.py::at_the_end" in of(f"test_ends_{a}")
    assert "code.py::helper" in of("test_third") & of("test_fourth"), "a wide fixture asked for by name"
    assert "docs/COLLECTED.md" in table.files["tests/test_d.py"] and "tests/test_d.py" not in table.files["tests/test_d.py"]
    once = {u.removeprefix("src/boardproof/") for u in table.once}
    assert {"code.py::at_import", "table.txt", "code.py::last", "docs/HELPER.md"} <= once and "code.py::helper" not in once
    assert not {"code.py", "tests/helper.py"} & once, "an import is no read of the file"
    assert {"code.py::under_cache > cached.txt", "code.py::<module> > table.txt"} <= {r.replace("src/boardproof/", "") for r in table.readers}
    assert "code.py::for_this_file" in {u.removeprefix("src/boardproof/") for u in table.files["tests/test_d.py"]} - once
    assert "code.py::helper" in of("test_after_both") and {"code.py::helper", "tests/broken.py::<module>"} <= of("test_broken_import")
    for n in range(3):
        assert {"code.py::high", "code.py::low", "code.py::deeper"} <= of(f"test_cache_in_cache[{n}]")
    unsure = {u.removeprefix("src/boardproof/") for u in table.unsure}
    assert {"code.py::keeps", "code.py::keeps_too", *reach.LIMITS} <= unsure and not {"code.py::reads", "code.py::local"} & unsure
    assert {"twin.py::same", "other_twin.py::same"} <= of("test_twin"), "equal code counts for both files"
    assert set(table.unknown()) - {"tests/test_d.py::test_little_stack"} == {"tests/test_d.py::test_many_hit"}, "more runs of the cached function than were followed"
    plain_depth, watched_depth = ([int(n) for n in line.split()] for line in Path(os.environ["DEPTHS"]).read_text().splitlines())
    assert watched_depth[0] == plain_depth[0], "the recording took a stack frame of the test"
    assert all(a - b <= 2 for a, b in zip(plain_depth, watched_depth, strict=True)), "as the docstring says"


@pytest.fixture
def recorder():
    """A recorder that is on, but not attached to the interpreter: another one may watch this very run."""
    made = _reach.Recorder("unused")
    made.on = True
    return made


def test_an_error_in_a_callback_stays_out_of_the_test_and_marks_it_unknown(recorder, monkeypatch):
    monkeypatch.setattr(_reach, "inside", lambda path: 1 / 0)
    recorder._audit("open", ("x", "r", 0))
    assert recorder.now.keys() == {_reach.UNKNOWN} and recorder.errors == {"open: ZeroDivisionError"}
    recorder.now.clear()
    monkeypatch.setattr(recorder, "_enter", lambda code: 1 / 0)
    recorder._cached_starts(test_an_error_in_a_callback_stays_out_of_the_test_and_marks_it_unknown.__code__, 0)
    assert recorder.now.keys() == {_reach.UNKNOWN}
    monkeypatch.setattr(recorder, "_record_into", lambda found: setattr(recorder, "now", found))
    monkeypatch.setattr(recorder, "_settle", lambda: 1 / 0)
    outer = {"outer": 0}
    recorder.nested, recorder.now = [(None, outer)], {"inner": 0}
    assert recorder.close({}) == {"outer", "inner", _reach.UNKNOWN} and recorder.nested == [] and recorder.now == {}
    recorder.now.clear()
    recorder._returns(None, 0, None)
    assert recorder.now.keys() == {_reach.UNKNOWN}


def test_an_unknown_test_travels_with_the_table_and_is_named(tmp_path, capsys):
    record_text = json.dumps({"tests": {"tests/test_a.py::t": ["!unknown"], "tests/test_a.py::made_up": []}, "files": {}, "once": [],
                              "readers": [], "errors": ["open: ValueError"]})
    (tmp_path / "run.reach-gw0.out").write_text(record_text, encoding="utf-8")
    said = []
    gate.write_reach(tmp_path, tmp_path, "run", (1, 1), SHA, ["tests/test_a.py::t"], said.append)
    assert said[0] == "what the tests reach: error in the recording: open: ValueError" and said[1].startswith("shard reach: ")
    assert reach.main(["--join", str(tmp_path / "run.shard-reach-1.out"), "--out", str(tmp_path / "t")]) == 0
    assert "so what they reach is unknown: 1 (tests/test_a.py::t)" in (out := capsys.readouterr().out) and "0 function(s) that may keep" in out and reach.LIMITS[1][1:] in out
    assert set(reach.load((tmp_path / "t").read_bytes()).tests) == {"tests/test_a.py::t"}, "only the tests of the shard"


def test_a_record_that_cannot_be_written_is_said_and_no_more(tmp_path, monkeypatch):
    (tmp_path / "run.reach.out").write_text('{"tests": {"t": []}, "files": {}, "once": [], "readers": [], "errors": []}', encoding="utf-8")
    monkeypatch.setattr(reach, "dump", lambda table: 1 / 0)
    said = []
    gate.write_reach(tmp_path, tmp_path, "run", (1, 1), SHA, ["t"], said.append)
    assert said == ["what the tests reach: NOT RECORDED (ZeroDivisionError: division by zero)"]


def test_a_recording_that_cannot_start_or_be_read_never_changes_the_verdict(repo, capsys):
    source = (ROOT / "tests" / "_reach.py").read_text(encoding="utf-8")
    (repo / "tests" / "_reach.py").write_text(source.replace("NESTED_ID = 4, 3", "NESTED_ID = 4, 99"), encoding="utf-8")
    base._git(repo, "add", "-A")
    base._git(repo, "commit", "-qm", "no such tool id")
    rc, lines = run(repo, capsys, "--shard", "1/1", "--workers", "1", "--record")
    assert rc == 0 and lines[-1].endswith(" SHARD 1/1: GREEN"), "\n".join(lines)
    assert [x for x in lines if x.startswith(("what the tests reach", "shard reach"))] == [
        "what the tests reach: NOT RECORDED (0 of 7 tests)"]


def table_of(k):
    tests = {f"tests/test_a.py::test_{k}[{i}]": {"src/a.py::f", f"src/a.py::g{k}{i % 3}"} for i in range(5)}
    return reach.Table(SHA, tests, {f"tests/test_{k}.py": {"docs/"}, "tests/test_a.py": {f"docs/{k}.md"}}, {f"src/a.py::f > {k}"}, {f"src/a.py::once{k}"}, {f"src/a.py::keeps{k}"})


def pieces(monkeypatch, sha=SHA, n=2):
    monkeypatch.setattr(reach, "PIECE", 100)
    return [reach.render(reach.dump(table_of(k)), (k, n), sha) for k in range(1, n + 1)]


def test_the_pieces_of_all_shards_give_the_whole_table(monkeypatch, tmp_path, capsys):
    first, second = pieces(monkeypatch)
    assert len(first) > 1 and not any(shards.FENCE in p for p in first)
    source, out = tmp_path / "comments.txt", tmp_path / "table"
    source.write_text("\n--- comment ---\n".join(second[::-1] + first + first[:1]).replace("\n", "\r\n"), encoding="utf-8", newline="")
    assert reach.main(["--join", str(source), "--out", str(out)]) == 0
    whole = reach.load(out.read_bytes())
    one, two = table_of(1), table_of(2)
    assert whole.tests == one.tests | two.tests and whole.readers == one.readers | two.readers and whole.once == one.once | two.once and whole.unsure == one.unsure | two.unsure and whole.sha == SHA
    assert whole.files["tests/test_a.py"] == {"docs/1.md", "docs/2.md"} and len(whole.files) == 3


@pytest.mark.parametrize("change,reason", [
    (lambda a, b: [], "no piece"),
    (lambda a, b: a, "shard 2/2: missing"),
    (lambda a, b: a + b[1:], "shard 2/2: a piece is missing"),
    (lambda a, b: a[:-1] + [a[-1][:-10]] + b, "pieces begin"),
    (lambda a, b: [a[0].replace("\n/", "\nA", 1)] + a[1:] + b, "shard 1/2: "),
    (lambda a, b: a + [p.replace(SHA, "b" * 40) for p in b], "different runs"),
    (lambda a, b: a + [p.replace(f"{reach.FENCE} 2/2", f"{reach.FENCE} 2/3") for p in b], "different runs"),
], ids=["empty", "no shard", "no piece", "cut", "changed", "other sha", "other count"])
def test_a_hole_in_the_pieces_writes_nothing(monkeypatch, tmp_path, capsys, change, reason):
    source, out = tmp_path / "comments.txt", tmp_path / "table"
    source.write_text("\n".join(change(*pieces(monkeypatch))), encoding="utf-8")
    assert reach.main(["--join", str(source), "--out", str(out)]) == 1 and not out.exists()
    assert reason in capsys.readouterr().out


@pytest.mark.parametrize("data", [b"", b"no xz", reach.lzma.compress(b"[]"), reach.lzma.compress(b'{"version":2}')])
def test_another_file_is_no_table(data):
    with pytest.raises(ValueError, match="no table of what the tests reach"):
        reach.load(data)


def test_record_goes_with_a_shard_only_and_its_files_are_cleaned_up_with_the_run(capsys):
    with pytest.raises(SystemExit):
        gate.main(["--record"])
    assert "--record goes with --shard only" in capsys.readouterr().err
    assert all(gate._LOG_FILE.fullmatch(f"abcdef1.{kind}.out") for kind in ("reach", "reach-gw3", "shard-reach-2"))
    assert sys.version_info >= (3, 12), "the shared interpreter of a recorded run"
