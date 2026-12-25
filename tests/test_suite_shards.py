"""Issue 674: the full suite shared between containers. ``scripts/suite_shards.py`` and the gate's ``--shard``
and ``--combine``, on a small made-up suite; the real suite is never run or collected here."""

from __future__ import annotations

import importlib
import json
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest

import tests.test_batch_gate as base
import tests.test_batch_gate_workers as workers
from tests._hermetic_git import apply_hermetic_env

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
shards = importlib.import_module("suite_shards")  # the gate imports it by this name

gate = base.gate
root = base.root
SHA = "a" * 40
IDS = sorted(f"tests/test_{f}.py::test_{n}" for f in "abc" for n in range(4))


# --------------------------------------------------------------------------- the parts


def test_every_test_is_in_one_part_and_a_file_stays_whole_unless_it_is_dearer_than_a_fair_share():
    times = {f"tests/test_{f}.py": (4, s) for f, s in (("a", 40.0), ("b", 4.0))}  # c: the average, 5.5 s a test
    parts = shards.plan(reversed(IDS), times, 3)
    assert sorted(sum(parts, [])) == IDS
    assert parts == shards.plan(IDS, times, 3), "the order of the collection must not matter"
    where = {f: [k for k, p in enumerate(parts) if any(f in i for i in p)] for f in ("test_a", "test_b", "test_c")}
    assert [len(where[f]) for f in ("test_a", "test_b", "test_c")] == [2, 1, 1], where
    assert where["test_b"] != where["test_c"] and not set(where["test_c"]) & set(where["test_a"]), "not balanced"


def test_the_committed_table_can_be_read():
    assert len(shards.read_times((ROOT / shards.TIMES).read_text(encoding="utf-8"))) > 100


@pytest.mark.parametrize("text", ["", "# only a comment\n", "tests/test_a.py\t0\t1.0\n", "tests/test_a.py\t1\tnan\n"])
def test_a_table_without_usable_times_is_refused(text):
    with pytest.raises(ValueError):
        shards.read_times(text)


@pytest.mark.parametrize("text", ["0/2", "3/2", "1", "1/2/3", "01/2"])
def test_a_shard_that_is_no_k_of_n_is_a_bad_argument(text, capsys):
    with pytest.raises(SystemExit) as exc:
        gate.main(["--shard", text])
    assert exc.value.code == 2 and "not a shard" in capsys.readouterr().err


# --------------------------------------------------------------------------- one verdict


def record(k, n=2, *, ids=IDS, ran=None, **changed):
    """Shard k of n over IDS: the odd or the even half, unless ``ran`` says otherwise."""
    ran = ids[k - 1::n] if ran is None else ran
    res = shards.result(sha=SHA, shard=(k, n), clean=True, ids=ids, ran=dict.fromkeys(ran, 1.0), failed=[],
                        skips=Counter(), summary="6 passed in 1.00s", seconds=1.0, reasons=[])
    return {**res, **changed}


def verdict(*records, text=None, max_skips=1):
    found, problems = shards.read_results("\n".join(map(shards.render, records)) if text is None else text)

    def skip_faults(counts):
        return [f"{key} {n}x" for key, n in counts.items() if n > max_skips]

    missing, red = shards.combine(found, IDS, SHA, ["tests/test_a.py::test_0"], skip_faults)
    return problems + missing, red


def test_two_whole_shards_are_green():
    known = record(1, failed=["tests/test_a.py::test_0"], skips=[["tests/test_a.py", "why", 1]])
    assert verdict(known, record(2)) == ([], [])


@pytest.mark.parametrize("records,reason", [
    ([], "no shard result"),
    ([record(1)], "1 shard(s) missing: 2/2"),
    ([record(1), record(2), record(2)], "shard 2/2 has 2 results"),
    ([record(1), record(2), record(3, 3, ran=[])], "different numbers of shards"),
    ([record(1), record(2, sha="b" * 40)], "shard 2/2 ran on bbbbbbbbbbbb"),
    ([record(1), record(2, clean=False)], "shard 2/2 ran on a tree that was not clean"),
    ([record(1), record(2, ids=[*IDS[:-1], "tests/test_z.py::test_new"], ran=[])], "shard 2/2 collected another list"),
    ([record(1), record(2, ran=IDS[3::2])], "1 test(s) ran in no shard: tests/test_a.py::test_1"),
    ([record(1), record(2, ran=IDS[1::2] + IDS[:1])], "1 test(s) ran in more than one shard: tests/test_a.py::test_0"),
])
def test_what_is_missing_double_or_foreign_is_incomplete(records, reason):
    missing, _ = verdict(*records)
    assert any(reason in m for m in missing), missing


@pytest.mark.parametrize("damage", [
    lambda t: t[:-20],  # cut at the end
    lambda t: t.replace('"clean":true', '"clean":!'),
    lambda t: t.replace("6 passed", "7 passed"),
    lambda t: t.replace('"version":1', '"version":2'),
])
def test_a_damaged_result_is_incomplete(damage):
    text = shards.render(record(1)) + damage(shards.render(record(2)))
    missing, _ = verdict(text=text)
    assert len([m for m in missing if "unreadable" in m or "are whole" in m]) == 1, missing
    assert "1 shard(s) missing: 2/2" in missing


@pytest.mark.parametrize("changed", [{"ran": "5-2"}, {"ran": "0-99"}, {"ran": "0-1,1-2"}, {"shard": [3, 2]}, {"shard": ["1", "2"]},
                                     {"clean": 1}, {"skips": [["f", "r", -1]]}, {"failed": [1]}, {"extra": 1}])
def test_a_record_with_an_impossible_field_is_unreadable_although_its_checksum_fits(changed):
    payload = json.dumps({**record(1), **changed})
    found, problems = shards.read_results(f"{shards.FENCE}\n{shards._checksum(payload)}\n{payload}\n```\n")
    assert found == [] and len(problems) == 1


@pytest.mark.parametrize("second,reason", [
    (record(2, reasons=["lint"]), "shard 2/2: lint"),
    (record(2, failed=["tests/test_b.py::test_1"]), "failures that are not known: tests/test_b.py::test_1"),
    (record(2, skips=[["tests/test_a.py", "why", 1]]), "2x"),  # each shard alone is within the limit
])
def test_a_red_shard_or_too_many_skips_together_are_red(second, reason):
    missing, red = verdict(record(1, skips=[["tests/test_a.py", "why", 1]]), second)
    assert missing == [] and len(red) == 1 and reason in red[0]


def test_a_comment_from_the_web_with_windows_line_ends_and_text_round_it_is_read():
    text = "before\n" + shards.render(record(1)) + "--- comment 2 of 2 ---\n" + shards.render(record(2))
    assert verdict(text=text.replace("\n", "\r\n")) == ([], [])


# --------------------------------------------------------------------------- through the gate, with real pytest runs

SUITE = {
    "tests/conftest.py": "from tests._test_times import *  # noqa: F403\n",
    "tests/test_a.py": "import pytest\n@pytest.mark.parametrize('x', ['a - b', 'c::d', '[e] @f', '\\u2028\\n'])\n"
                       "def test_odd(x): pass\n@pytest.mark.network\ndef test_net(): assert 0\n",
    "tests/test_b.py": "import pytest, time\n@pytest.fixture(scope='module')\ndef wide(): time.sleep(0.2)\ndef test_ok(wide): pass\ndef test_skip(): pytest.skip('no moon today')\n",
    # an in-process session inside a test, as the pytester tests of the real suite start them
    "tests/test_c.py": "import pytest\ndef test_nested(tmp_path):\n"
                       "    (tmp_path / 'test_one.py').write_text('def test_one(): pass')\n"
                       "    assert pytest.main(['-p', 'tests.conftest', '--rootdir', str(tmp_path), str(tmp_path)]) == 0\n",
}
SKIPS = '[[skip]]\nfile = "tests/test_b.py"\nreason = "no moon"\nmax = 1\nwhy = "made up"\n'


@pytest.fixture
def repo(root, monkeypatch, tmp_path):
    apply_hermetic_env(monkeypatch)
    for name in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID"):
        monkeypatch.delenv(name, raising=False)
    files = {**SUITE, "src/boardproof/__init__.py": "", "scripts/known-red.txt": "", "scripts/known-skips.toml": SKIPS,
             "pyproject.toml": base.PYPROJECT, ".gitignore": "__pycache__/\n",
             shards.TIMES.as_posix(): "tests/test_a.py\t4\t1.0\n"}
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    shutil.copy(ROOT / "tests" / "_test_times.py", root / "tests")
    base._git(root, "init", "-q")
    base._git(root, "add", "-A")
    base._git(root, "commit", "-q", "-m", "start")
    return root


def run(repo, capsys, *argv, after_suite=lambda out_path: None):
    """The gate's main() with real pytest runs; only the lint step is a stub. (exit code, printed lines)."""
    def runner(cmd, env, cwd, timeout, out_path):
        if cmd[-1].endswith("lint_gate.py"):
            return 0
        rc = gate.default_runner(cmd, env, cwd, timeout, out_path)
        if out_path.name.endswith(".pytest.out"):
            after_suite(out_path)
        return rc

    capsys.readouterr()
    rc = gate.main(["--python", sys.executable, "--log-dir", str(repo.parent / "logs"), *argv], root=repo, runner=runner)
    return rc, capsys.readouterr().out.splitlines()


def result_of(lines):
    return re.match(r"shard result: (\S+) ", next(line for line in lines if line.startswith("shard result: ")))[1]


def _read_part(lines):
    return Path(re.search(r"; list (\S+)", "\n".join(lines))[1]).read_text(encoding="utf-8").splitlines()


def test_two_shards_and_their_verdict(repo, capsys):
    s7 = base._git(repo, "rev-parse", "HEAD")[:7]
    rc, first = run(repo, capsys, "--shard", "1/2", "--workers", "1")
    assert (rc, first[-1]) == (0, f"BATCH GATE {s7} SHARD 1/2: GREEN"), "\n".join(first)
    rc, second = run(repo, capsys, "--shard", "2/2", "--workers", "2")  # holds test_nested: its worker keeps its file
    assert any("test_nested" in line for line in _read_part(second)), "the nested session must run under a worker"
    assert (rc, second[-1]) == (0, f"BATCH GATE {s7} SHARD 2/2: GREEN"), "\n".join(second)

    both = [result_of(first), result_of(second)]
    found = shards.read_results("".join(Path(f).read_text(encoding="utf-8") for f in both))[0]
    assert [row[3] >= 0.2 for r in found for row in r["files"] if len(row) == 4] == [True], "the gate hands the fixtures on"
    rc, lines = run(repo, capsys, "--combine", *both)
    assert (rc, lines[-1]) == (0, f"BATCH GATE {s7}: GREEN"), "\n".join(lines)
    rc, lines = run(repo, capsys, "--combine", both[0])
    assert rc == 3 and lines[-1].startswith(f"BATCH GATE {s7}: INCOMPLETE (1 shard(s) missing: 2/2; ")
    (repo / "new.txt").write_text("", encoding="utf-8")
    rc, lines = run(repo, capsys, "--combine", *both)
    assert rc == 3 and "this checkout is not clean" in lines[-1]


def test_a_failure_and_a_test_without_an_end_line_turn_the_shard_red_and_the_result_says_so(repo, capsys):
    (repo / "tests" / "test_b.py").write_text("def test_ok(): assert 0\n", encoding="utf-8")
    base._git(repo, "commit", "-qam", "break it")

    def lose_an_end(out_path):
        times = out_path.with_name(out_path.name.replace(".pytest.", ".times."))
        times.write_text(times.read_text(encoding="utf-8").rsplit("\n", 2)[0], encoding="utf-8")

    (repo / "new.txt").write_text("", encoding="utf-8")
    rc, lines = run(repo, capsys, "--shard", "1/1", "--workers", "1", after_suite=lose_an_end)
    (repo / "new.txt").unlink()
    assert rc == 1 and " SHARD 1/1: RED (" in lines[-1]
    assert "the per-test times name 5 of the shard's 6 tests" in lines[-1] and "1 new failure(s)" in lines[-1]
    rc, lines = run(repo, capsys, "--combine", result_of(lines))
    assert rc == 3 and "1 test(s) ran in no shard: tests/test_c.py::test_nested" in lines[-1]
    assert "shard 1/1 ran on a tree that was not clean" in lines[-1]
    assert "shard 1/1: 1 new failure(s)" in lines[-1]


def test_a_file_skipped_as_a_whole_is_never_green_when_shared(repo, capsys):
    """It has no test ids, so no shard holds it (review of issue 674, B1)."""
    (repo / "tests" / "test_m.py").write_text(
        "import pytest\npytest.skip('tool gone', allow_module_level=True)\n", encoding="utf-8")
    base._git(repo, "add", "-A")
    base._git(repo, "commit", "-qm", "a file that skips itself")
    rc, lines = run(repo, capsys, "--shard", "1/1", "--workers", "1")
    assert rc == 1 and "1 file(s) skipped as a whole, so in no shard: tests/test_m.py: tool gone" in lines[-1]
    ids = sorted(gate.collected_ids("\n".join(
        p.read_text(encoding="utf-8") for p in (repo.parent / "logs").glob("*.collect.out"))))
    ids = [i for i in ids if not i.endswith("::test_net")]
    claim = repo.parent / "claim.txt"  # a result of a shard that did not notice: every collected test ran
    claim.write_text(shards.render(record(1, 1, ids=ids, sha=base._git(repo, "rev-parse", "HEAD"))), encoding="utf-8")
    rc, lines = run(repo, capsys, "--combine", str(claim))
    assert rc == 3 and "INCOMPLETE (this checkout skips 1 file(s) as a whole: tests/test_m.py: tool gone)" in lines[-1], "the skipped file alone"


# --------------------------------------------------------------------------- through the gate, with canned output


def run_canned(repo, capsys, runner, *argv):
    capsys.readouterr()
    rc = gate.main(["--python", "py", "--log-dir", str(repo.parent / "logs"), *argv], root=repo, runner=runner)
    return rc, capsys.readouterr().out.splitlines()


TWO = "tests/test_a.py::test_1\ntests/test_b.py::test_2\n\n2 tests collected in 0.01s\n"


@pytest.mark.parametrize("argv,all_out,reason", [
    (["--shard", "3/3"], TWO, "no test is left for this shard"),
    (["--shard", "1/2"], TWO.replace("\n\n2", "\n\n3"), "2 ids read, but 3 collected"),
    (["--shard", "1/2"], TWO, "400 tests selected by the workers, but the shard has 1"),
    (["--shard", "1/2", "--log-dir", "INSIDE"], TWO, "lies inside the tree"),
])
def test_a_shard_that_cannot_run_its_part_is_red_and_never_looks_like_the_verdict_of_the_suite(
        repo, capsys, argv, all_out, reason):
    argv = [str(repo / "logs") if a == "INSIDE" else a for a in argv]
    rc, lines = run_canned(repo, capsys, workers.WorkersRunner(repo, network=0, all_out=all_out), *argv)
    assert rc == 1 and reason in lines[-1]
    assert re.match(rf"BATCH GATE \w{{7}} SHARD {argv[1]}: RED \(", lines[-1]), lines[-1]


def test_a_shard_that_finds_the_test_lock_busy_names_itself(repo, capsys):
    with gate.run_lock(repo, "another run"):
        rc, lines = run_canned(repo, capsys, workers.WorkersRunner(repo), "--shard", "1/2")
    assert rc == 1 and " SHARD 1/2: RED (another test run holds the lock" in lines[-1]


@pytest.mark.parametrize("shard,seconds", [("8/8", 2400), ("300/300", 1800)])
def test_a_shard_has_its_share_of_the_suites_timeout(repo, capsys, shard, seconds):
    _, lines = run_canned(repo, capsys, workers.WorkersRunner(repo, network=0, all_out=TWO), "--shard", shard)
    assert any(f"the suite times out at {seconds} s" in line for line in lines)


@pytest.mark.parametrize("fault,reason", [
    (None, None),
    ("count", "collection could not be read (rc 0, 12 ids, 13 counted)"),
    ("rc", "collection could not be read (rc 2"),
    ("commit", "HEAD changed during the run"),
    ("known-red", "names no owning ticket"),
    ("known-skips", "known-skips file is not TOML"),
])
def test_combine_is_incomplete_when_its_own_checkout_proves_nothing(repo, capsys, tmp_path, fault, reason):
    if fault == "known-red":
        (repo / "scripts" / "known-red.txt").write_text("tests/test_a.py::test_0\n", encoding="utf-8")
        base._git(repo, "commit", "-qam", "an entry without its ticket")
    if fault == "known-skips":
        (repo / "scripts" / "known-skips.toml").write_text("[[skip", encoding="utf-8")
        base._git(repo, "commit", "-qam", "a list that cannot be read")
    text = tmp_path / "results.txt"
    sha = base._git(repo, "rev-parse", "HEAD")
    text.write_text("".join(shards.render(record(k, sha=sha)) for k in (1, 2)), encoding="utf-8")

    def runner(cmd, env, cwd, timeout, out_path):
        out_path.write_text("\n".join(IDS) + f"\n\n{13 if fault == 'count' else 12} tests collected in 0.01s\n")
        if fault == "commit":
            base._git(repo, "commit", "-q", "--allow-empty", "-m", "meanwhile")
        return 2 if fault == "rc" else 0

    rc, lines = run_canned(repo, capsys, runner, "--combine", str(text))
    assert rc == (3 if fault else 0), lines[-1]
    assert reason is None or ("INCOMPLETE (" in lines[-1] and reason in lines[-1])


def test_combine_goes_with_no_other_mode_and_the_new_files_are_cleaned_up_with_their_run():
    with pytest.raises(SystemExit):
        gate.main(["--combine", "x", "--shard", "1/2"])
    assert all(gate._LOG_FILE.fullmatch(f"abcdef1.shard-{kind}.out") for kind in ("args", "result"))


def test_a_result_names_no_machine_path():
    reason = "KICAD_ROUTING_TOOLS_PATH is not a directory: /home/someone/krt; and C:\\Users\\someone\\x gone"
    res = shards.result(sha=SHA, shard=(1, 1), clean=True, ids=IDS, ran={}, failed=[], skips=Counter(), summary="",
                        seconds=0, reasons=[reason])
    assert res["reasons"] == ["KICAD_ROUTING_TOOLS_PATH is not a directory: <path>; and <path> gone"]


# --------------------------------------------------------------------------- the module fixtures (issue 720)


def test_the_fixture_record_of_a_run_is_what_the_reader_of_the_table_reads():
    def line(seconds, fixture, file):
        return f"2026-01-01T00:00:00.000 FIXTURE {seconds} {fixture} {file}\n"

    a, b = "tests/test_a.py", "tests/test_b.py"
    # two workers: each builds "one", the dearer build counts; the two fixtures and the two params add up
    texts = [line("4.000", "one#0", a) + line("2.000", "two#0", a), line("9.000", "one#0", a) + line("1.000", "one#1", a) + "torn FIXT"]
    fixtures = shards.read_fixture_times(texts)
    assert fixtures == {a: 12.0}
    results = [shards.result(sha=SHA, shard=(k, 2), clean=True, ids=IDS, ran=dict.fromkeys(IDS[k - 1::2], 2.0), failed=[],
                             skips=Counter(), summary="", seconds=1.0, reasons=[], fixtures=fixtures) for k in (1, 2)]
    found, problems = shards.read_results("".join(map(shards.render, results)))
    assert not problems
    text = shards.times_table(found, f"{a}\t4\t8.0\n", "a run")
    assert shards.read_fixtures(text) == {a: 24.0}, "a cut file adds its parts up; a file with nothing recorded has no cost"
    assert shards.read_times(text)[b] == (4, 8.0)
    with pytest.raises(ValueError, match="exactly once"):
        shards.times_table(found[:1], f"{a}\t4\t8.0\n", "half a run")
    with pytest.raises(ValueError, match="exactly once"):
        shards.times_table(found + found[:1], f"{a}\t4\t8.0\n", "one twice")


def test_a_result_without_a_fixture_record_leaves_the_table_without_one():
    text = shards.times_table([record(1), record(2)], "tests/test_a.py\t4\t8.0\n", "an old run")
    assert shards.read_fixtures(text) == {} and len(shards.read_times(text)) == 3


def test_the_writer_takes_whole_clean_runs_only_takes_the_speed_out_and_runs_once():
    # Review 1 of issue 720.
    a = "tests/test_a.py"
    whole = [record(k) for k in (1, 2)]
    half = record(1, ran=IDS[0:1], reasons=["stopped"])
    for bad, why in (([half, record(2)], "every test"), ([whole[0], record(2, clean=False)], "clean"),
                     ([whole[0], record(2, ran=IDS[0::2])], "every test")):
        with pytest.raises(ValueError, match=why):
            shards.times_table(bad, f"{a}\t4\t8.0\n", "bad")
    fixtures = [shards.result(sha=SHA, shard=(k, 2), clean=True, ids=IDS, ran=dict.fromkeys(IDS[k - 1::2], 3.0), failed=[],
                              skips=Counter(), summary="", seconds=1.0, reasons=[], fixtures={a: 10.0}) for k in (1, 2)]
    previous = f"{a}\t4\t6.0\n"  # the containers took 12 s for it: half as fast
    text = shards.times_table(fixtures, previous, "a run")
    assert shards.read_times(text)[a] == (4, 6.0) and shards.read_fixtures(text)[a] == 10.0
    with pytest.raises(ValueError, match="already"):
        shards.times_table(fixtures, text, "a run")
    assert shards.times_table(fixtures, f"{a}\t4\t0.0\n" + "tests/test_b.py\t4\t9.0\n", "a run")
