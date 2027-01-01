"""Issue 569: one test run at a time. ``scripts/run_tests.py`` and the lock in ``scripts/batch_gate.py``.

The lock is tested with real processes: a small git repository with this project's two scripts, a second
worktree of it, and real pytest runs. The Windows branch of ``_try_lock`` is run on a fake ``msvcrt`` only.
"""

from __future__ import annotations

import errno
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
from tests._hermetic_git import apply_hermetic_env, run_git
from tests.test_batch_gate import gate
from tests.test_batch_gate import repo as repo  # noqa: F401  (fixtures: the gate's main() in a small repo)
from tests.test_batch_gate import root as root  # noqa: F401
from tests.test_batch_gate import run_main

ROOT = Path(__file__).resolve().parents[1]
_rt_spec = importlib.util.spec_from_file_location("run_tests", ROOT / "scripts" / "run_tests.py")
run_tests = importlib.util.module_from_spec(_rt_spec)
sys.modules["run_tests"] = run_tests
_rt_spec.loader.exec_module(run_tests)
BUSY, NOT_COUNTED, TIMEOUT = 75, 76, 124
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and lock inheritance")

# Runs until the file "go" appears beside the worktrees; "started" tells the test that it runs.
SLOW = """import pathlib, time
def test_slow():
    base = pathlib.Path(__file__).resolve().parents[2]
    (base / "started").touch()
    end = time.time() + 60
    while not (base / "go").exists() and time.time() < end:
        time.sleep(0.05)
"""


@pytest.fixture
def trees(tmp_path, monkeypatch):
    """Two worktrees of one small repository that carries the real scripts."""
    apply_hermetic_env(monkeypatch, identity=True)
    monkeypatch.setenv("BOARDPROOF_PYTHON", sys.executable)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("TEMP", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    a, b = tmp_path / "a", tmp_path / "b"
    for d in ("scripts", "tests", "src/boardproof"):
        (a / d).mkdir(parents=True)
    (a / "scripts/pytest_plugins").mkdir()
    for name in ("run_tests.py", "batch_gate.py", "pytest_plugins/run_progress.py"):
        shutil.copy(ROOT / "scripts" / name, a / "scripts" / name)
    (a / "src/boardproof/__init__.py").write_text("", encoding="utf-8")
    (a / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    (a / "tests/test_ok.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    (a / "tests/test_bad.py").write_text("def test_bad():\n    assert 1 == 2, 'why'\n", encoding="utf-8")
    (a / "tests/test_slow.py").write_text(SLOW, encoding="utf-8")
    (a / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    for cmd in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "start"), ("worktree", "add", "-q", "--detach", str(b))):
        run_git("-C", str(a), *cmd)
    return a, b


def start(tree: Path, *args: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, str(tree / "scripts/run_tests.py"), *args], cwd=tree.parent,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def finish(proc: subprocess.Popen) -> tuple[int, str]:
    out, _ = proc.communicate(timeout=90)
    return proc.returncode, out


def wait_for(condition, what: str, limit: float = 30) -> None:
    end = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < end, what
        time.sleep(0.05)


def slow_run(tree: Path, *args: str) -> subprocess.Popen:
    proc = start(tree, *args, "tests/test_slow.py")
    wait_for((tree.parent / "started").exists, "the slow run did not start")
    return proc


# --------------------------------------------------------------------------- the wrapper


def test_a_run_prints_the_evidence_and_the_summary_line(trees):
    a, _ = trees
    rc, out = finish(start(a, "tests/test_ok.py"))
    assert rc == 0, out
    assert f"boardproof.__file__: {a / 'src/boardproof/__init__.py'}" in out
    assert f"rootdir: {a}" in out
    assert re.search(r"^=+ 1 passed in .* =+$", out, re.M), out
    log = Path(re.search(r"^log: (.+)$", out, re.M).group(1))
    assert "4 workers [1 item]" in log.read_text(encoding="utf-8")
    assert not log.is_relative_to(a)
    assert run_git("-C", str(a), "status", "--porcelain", text=True).stdout == ""


def test_the_second_worktree_tests_its_own_code(trees):
    _, b = trees
    rc, out = finish(start(b, "tests/test_ok.py"))
    assert rc == 0 and f"boardproof.__file__: {b / 'src/boardproof/__init__.py'}" in out and f"rootdir: {b}" in out, out


def test_a_failure_keeps_pytests_exit_code_and_is_named(trees):
    rc, out = finish(start(trees[0], "tests/test_bad.py", "tests/test_ok.py"))
    assert rc == 1
    assert "FAILED tests/test_bad.py::test_bad" in out and "1 failed, 1 passed" in out


def test_options_go_through_to_pytest(trees):
    rc, out = finish(start(trees[0], "tests", "-k", "ok", "--dist", "loadfile"))
    assert rc == 0 and "1 passed" in out, out


def test_an_option_value_too_long_for_a_file_name_goes_through(trees):
    rc, out = finish(start(trees[0], "tests/test_ok.py", "-k", " or ".join(["ok"] * 60)))
    assert rc == 0 and "1 passed" in out, out


@pytest.mark.parametrize("args", [(), ("-k", "ok"), ("tests/test_gone.py",), ("--wait", "nan", "tests/test_ok.py"),
                                  ("--wait", "inf", "tests/test_ok.py"), ("--wait", "-1", "tests/test_ok.py")])
def test_no_path_or_an_unbounded_wait_is_refused(trees, args):
    rc, out = finish(start(trees[0], *args))
    assert rc == 2 and "error:" in out, out


def test_a_quiet_run_is_not_counted(trees):
    # -q hides the rootdir line, so nothing proves which tree was tested
    rc, out = finish(start(trees[0], "-q", "tests/test_ok.py"))
    assert rc == NOT_COUNTED and "NOT COUNTED" in out, out


@pytest.mark.parametrize("args", [
    ("-q", "tests/test_bad.py"),  # a failure that does not count is no counted failure
    ("--no-header", "tests/test_ok.py"),  # a summary line, but no rootdir line
    ("--rootdir=tests", "tests/test_ok.py"),
    ("--collect-only", "tests/test_bad.py"),
    ("--setup-plan", "tests/test_bad.py"),
    ("--fixtures", "tests/test_bad.py"),
    ("-n", "0", "tests/test_exits.py"),  # a rootdir line, but no summary line
    ("tests/test_skips.py",),
], ids=lambda a: " ".join(a))
def test_a_run_that_proves_nothing_is_not_counted(trees, args):
    a, _ = trees
    (a / "tests/test_exits.py").write_text("import os\ndef test_exits():\n    os._exit(0)\n", encoding="utf-8")
    (a / "tests/test_skips.py").write_text("import pytest\ndef test_s():\n    pytest.skip('no')\n", encoding="utf-8")
    rc, out = finish(start(a, *args))
    assert rc == NOT_COUNTED and "NOT COUNTED" in out, out


# Issue 653: runs that pytest-xdist can end with exit code 0 although something was lost. How many tests ran by
# then and whether pytest returns 0 or 3 is a race of the workers (issue 654), so no test here fixes either.
REFUSED = r"^NOT (?:COUNTED|A PASS): "
SURROGATE = """import pytest
@pytest.mark.parametrize("i", range(8))
def test_ok(i):
    pass
def test_red():
    assert False, "lone \\udc80 surrogate"
"""
DIES_AT_THE_END = """import os
def pytest_sessionfinish(session):
    if getattr(session.config, "workerinput", {}).get("workerid") == "gw0":
        os._exit(0)
"""


def test_a_failure_that_xdist_cannot_transfer_is_no_pass(trees):
    a, _ = trees
    (a / "tests/test_surrogate.py").write_text(SURROGATE, encoding="utf-8")
    rc, out = finish(start(a, "tests/test_surrogate.py"))
    assert rc != 0 and re.search(rf"{REFUSED}.*INTERNALERROR", out, re.M), out


def test_a_worker_that_dies_after_its_last_test_is_no_pass(trees):
    a, _ = trees
    (a / "tests/conftest.py").write_text(DIES_AT_THE_END, encoding="utf-8")
    rc, out = finish(start(a, "tests/test_ok.py"))
    assert rc != 0 and re.search(rf"{REFUSED}.*worker crashed", out, re.M), out


EXITS = """import pytest
@pytest.fixture
def skips_late():
    yield
    pytest.skip("late")
def test_a(skips_late):
    pass
def test_b(skips_late):
    pass
def test_c():
    pytest.exit("bye", returncode=0)
def test_red():
    assert 0
"""


def test_an_early_end_with_exit_code_0_is_no_pass_when_skips_balance_the_count(trees):
    a, _ = trees
    (a / "tests/test_exit.py").write_text(EXITS, encoding="utf-8")
    rc, out = finish(start(a, "-n", "0", "tests/test_exit.py"))
    log = Path(re.search(r"^log: (.+)$", out, re.M).group(1)).read_text(encoding="utf-8")
    assert "collected 4 items" in log and " 2 passed, 2 skipped in " in log, log
    assert rc == NOT_COUNTED and "NOT COUNTED: the run was stopped early" in out, out


def test_a_run_that_collects_nothing_keeps_pytests_exit_code_and_says_why(trees):
    a, _ = trees
    (a / "tests/test_none.py").write_text("", encoding="utf-8")
    rc, out = finish(start(a, "tests/test_none.py"))
    assert rc == 5 and re.search(r"^NOT A PASS: pytest exit code 5; nothing passed$", out, re.M), out


def log_text(selected="4 workers [9 items]", summary="9 passed in 0.55s", extra=""):
    return f"rootdir: x\n{selected}\n\n.........\n{extra}\n===== {summary} =====\n"


@pytest.mark.parametrize("text", [
    log_text(),
    log_text("collected 9 items"),
    log_text("collected 12 items / 3 deselected / 9 selected", "9 passed, 3 deselected in 0.55s"),
    log_text(summary="4 passed, 2 skipped, 1 xfailed, 2 xpassed in 0.55s"),
    log_text(extra="[gw0] [ 50%] PASSED tests/t.py::test_x[..[gw0] node down: Not properly terminated-replacing crashed worker gw0]"),
    log_text(extra="E   replacing crashed worker gw0\nE   INTERNALERROR> x\nE   !!! Interrupted: x !!!"),
], ids=["workers", "serial", "deselected", "other results", "fault text in an id", "fault text in a message"])
def test_a_complete_log_has_no_fault(text):
    assert gate.run_faults(0, text) == []


@pytest.mark.parametrize("text, reason", [
    (log_text(extra="INTERNALERROR> Traceback"), "INTERNALERROR"),
    (log_text(extra="...[gw3] node down: Not properly terminated\nreplacing crashed worker gw3"), "worker crashed"),
    (log_text(extra="maximum crashed workers reached: 16"), "worker crashed"),
    (log_text(extra="worker gw0 crashed and worker restarting disabled"), "worker crashed"),
    (log_text(extra="!!!!! KeyboardInterrupt !!!!!"), "stopped early"),
    (log_text(extra="! _pytest.outcomes.Exit: two\nlines !"), "stopped early"),
    (log_text("collected 9 items / 1 skipped"), "skipped as a whole"),
    ("4 workers [9 items]\n.........\n", "no final summary line"),
    (log_text(summary="8 passed in 0.55s"), "9 tests selected, but 8 ran"),
    (log_text("collected 9 items", "8 passed in 0.55s"), "9 tests selected, but 8 ran"),
    (log_text(summary="10 passed in 0.55s"), "9 tests selected, but 10 ran"),
    (log_text(selected=""), "no line with the number of collected tests"),
    (log_text(summary="9 skipped in 0.55s"), "nothing passed"),
    (log_text(summary="1 failed, 8 passed in 0.55s"), "pytest exit code 0, but the summary counts 1 failures and errors"),
    (log_text(summary="9 passed, 1 error in 0.55s"), "pytest exit code 0, but the summary counts 1 failures and errors"),
], ids=["internal error", "crash", "too many crashes", "crash, no restart", "stopped", "exit, two lines",
        "module skip", "no summary", "lost", "lost, serial", "too many", "no count", "skips", "failed", "error"])
def test_each_fault_alone_is_named(text, reason):
    (fault,) = gate.run_faults(0, text)
    assert reason in fault


def test_a_setup_error_is_a_result():
    assert gate.run_faults(1, log_text(summary="8 passed, 1 error in 0.55s")) == []


@pytest.mark.parametrize("args", [
    ("tests/test_ok.py", "../b/tests/test_ok.py"),
    ("--rootdir=.", "../b/tests/test_ok.py"),
    ("../b/tests/test_ok.py::test_ok",),
    ("tests/test_ok.py", "@args.txt"),
], ids=lambda a: " ".join(a))
def test_tests_of_another_tree_are_refused(trees, args):
    (trees[0] / "args.txt").write_text("../b/tests/test_ok.py\n", encoding="utf-8")
    rc, out = finish(start(trees[0], *args))
    assert rc == 2 and "outside this worktree" in out, out


def test_a_log_directory_inside_the_worktree_is_refused(trees, monkeypatch):
    a, _ = trees
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(a))
    rc, out = finish(start(a, "tests/test_ok.py"))
    assert rc == NOT_COUNTED and "nothing ran" in out and not (a / "boardproof-test-runs").exists(), out


def test_an_unusable_lock_is_not_counted(trees):
    a, _ = trees
    (a / ".git" / gate.LOCK_NAME).mkdir()
    rc, out = finish(start(a, "tests/test_ok.py"))
    assert rc == NOT_COUNTED and "could not take the test lock" in out, out


def test_logs_older_than_the_gates_limit_are_removed(trees):
    a, _ = trees
    logs = a.parent / "tmp" / "boardproof-test-runs"
    logs.mkdir()
    for name, age in (("old.log", gate.LOG_MAX_AGE_S + 60), ("young.log", 60), ("old.txt", gate.LOG_MAX_AGE_S + 60)):
        (logs / name).touch()
        os.utime(logs / name, (time.time() - age,) * 2)
    assert finish(start(a, "tests/test_ok.py"))[0] == 0
    assert {"young.log", "old.txt"} < {p.name for p in logs.iterdir()} and not (logs / "old.log").exists()


def test_a_foreign_boardproof_is_not_run(trees):
    a, _ = trees
    shutil.rmtree(a / "src" / "boardproof")
    rc, out = finish(start(a, "tests/test_ok.py"))
    assert rc == NOT_COUNTED and "nothing ran" in out and "passed" not in out, out


def test_pytest_addopts_of_the_shell_is_ignored(trees, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--deselect tests/test_ok.py")
    rc, out = finish(start(trees[0], "tests/test_ok.py"))
    assert rc == 0 and "1 passed" in out, out


HANGS_AT_EXIT = """import atexit, time
def pytest_configure(config):
    if hasattr(config, "workerinput"):  # a worker, not the process that reports for the run
        atexit.register(time.sleep, 30)
"""


def test_a_worker_that_does_not_exit_costs_seconds_and_not_the_run(trees):
    # Issue 713: xdist waits 10 s by default, after every test has passed.
    a, _ = trees
    (a / "tests/conftest.py").write_text(HANGS_AT_EXIT, encoding="utf-8")
    rc, out = finish(start(a, "--timeout", "8", "tests/test_ok.py"))
    assert rc == 0 and "1 passed" in out, out


def test_a_timeout_is_no_result_and_frees_the_lock(trees):
    a, b = trees
    rc, out = finish(start(a, "--timeout", "3", "tests/test_slow.py"))
    assert rc == TIMEOUT and "no result" in out, out
    assert finish(start(b, "--wait", "0", "tests/test_ok.py"))[0] == 0


# --------------------------------------------------------------------------- the lock, real processes


def test_a_busy_lock_ends_with_its_own_code_and_names_the_holder(trees):
    a, b = trees
    holder = slow_run(a)
    t0 = time.monotonic()
    rc, out = finish(start(b, "--wait", "1", "tests/test_ok.py"))
    assert rc == BUSY, out
    assert 1 <= time.monotonic() - t0 < 20
    assert f"pid {holder.pid}," in out and str(a) in out and "tests/test_slow.py" in out, out
    assert "passed" not in out
    (a.parent / "go").touch()
    assert finish(holder)[0] == 0


def test_a_waiting_run_starts_when_the_lock_is_free(trees):
    a, b = trees
    holder = slow_run(a)
    waiting = start(b, "--wait", "60", "tests/test_ok.py")
    time.sleep(1.5)
    assert waiting.poll() is None
    (a.parent / "go").touch()
    assert finish(holder)[0] == 0
    rc, out = finish(waiting)
    assert rc == 0 and "1 passed" in out, out


HOLD = """import importlib.util, sys, time
spec = importlib.util.spec_from_file_location("batch_gate", sys.argv[1])
gate = sys.modules["batch_gate"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
with gate.run_lock(gate.ROOT, "a holder"):
    print("held", flush=True)
    time.sleep(60)
"""


def test_the_lock_of_a_killed_holder_is_free_at_once(trees):
    a, b = trees
    holder = subprocess.Popen([sys.executable, "-c", HOLD, str(a / "scripts/batch_gate.py")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "held\n"
        rc, out = finish(start(b, "--wait", "0", "tests/test_ok.py"))
        assert rc == BUSY and "a holder" in out, out
    finally:
        holder.kill()
        holder.communicate()
    assert finish(start(b, "--wait", "0", "tests/test_ok.py"))[0] == 0


@posix_only
def test_a_killed_wrapper_leaves_the_lock_with_its_still_running_tests(trees):
    a, b = trees
    holder = slow_run(a)
    holder.kill()  # SIGKILL: the wrapper cannot stop its pytest
    holder.wait()
    rc, out = finish(start(b, "--wait", "0", "tests/test_ok.py"))
    assert rc == BUSY, "the orphaned run still counts as the one test run"
    (a.parent / "go").touch()
    rc, out = finish(start(b, "--wait", "60", "tests/test_ok.py"))
    assert rc == 0, out


@posix_only
def test_a_terminated_wrapper_stops_its_tests_and_frees_the_lock(trees):
    a, b = trees
    holder = slow_run(a)
    holder.send_signal(signal.SIGTERM)  # what `timeout` sends
    rc, out = finish(holder)
    assert rc == 128 + signal.SIGTERM
    assert "STOPPED from outside: no result" in out and "1 did not run or finish" in out, out  # issue 713
    assert finish(start(b, "--wait", "0", "tests/test_ok.py"))[0] == 0


def test_the_holder_text_replaces_a_dead_holders_and_goes_with_the_lock(repo):
    path = repo / ".git" / gate.LOCK_NAME
    path.write_text("a killed run with a long name\n" * 20, encoding="utf-8")
    with gate.run_lock(repo, "short"):
        text = path.read_text(encoding="utf-8")
        assert text.startswith("short, pid ") and text.count("\n") == 1, text
    assert path.read_text(encoding="utf-8") == ""


def test_the_lock_is_dropped_once_before_the_close(repo, monkeypatch):
    seen = []
    monkeypatch.setattr(gate, "_unlock", lambda fd: seen.append(os.fstat(fd).st_size))  # fails on a closed descriptor
    with gate.run_lock(repo, "a run"):
        assert seen == []
    assert seen == [0]


# --------------------------------------------------------------------------- the Windows branch, on a fake


def test_the_windows_branch_unlocks_the_same_byte(tmp_path, monkeypatch):
    # Windows may free a lock only some time after the close, so it is dropped explicitly
    seen = []
    fake = types.SimpleNamespace(LK_UNLCK=0, locking=lambda fd, mode, n: seen.append((os.lseek(fd, 0, os.SEEK_CUR), mode, n)))
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    fd = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT)
    try:
        with monkeypatch.context() as m:
            m.setattr(os, "name", "nt")
            gate._unlock(fd)
    finally:
        os.close(fd)
    assert seen == [(gate.LOCK_BYTE, 0, 1)]


def test_the_windows_branch_locks_one_byte_far_behind_the_holder_text(tmp_path, monkeypatch):
    seen = []

    def locking(fd, mode, nbytes):
        seen.append((os.lseek(fd, 0, os.SEEK_CUR), mode, nbytes))
        if len(seen) == 2:
            raise OSError(errno.EACCES, "Permission denied")
        if len(seen) == 3:
            raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(LK_NBLCK=2, locking=locking))
    fd = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT)
    try:
        with monkeypatch.context() as m:
            m.setattr(os, "name", "nt")
            first, second = gate._try_lock(fd), gate._try_lock(fd)
            with pytest.raises(OSError):  # any other error is not "busy" and never "locked"
                gate._try_lock(fd)
    finally:
        os.close(fd)
    assert (first, second) == (True, False)
    assert set(seen) == {(gate.LOCK_BYTE, 2, 1)} and gate.LOCK_BYTE > 1_000_000


# --------------------------------------------------------------------------- the batch gate and the hand-back check


def test_a_gate_on_a_busy_lock_is_red_and_runs_nothing(repo, capsys):
    ran = []
    with gate.run_lock(repo, "another run"):
        rc, lines = run_main(repo, capsys, runner=lambda *a: ran.append(a))
    assert rc == 1 and ran == []
    assert re.fullmatch(r"BATCH GATE [0-9a-f]{7}: RED \(another test run holds the lock: another run, pid .*\)", lines[-1]), lines


def test_a_gate_holds_the_lock_during_its_run_and_frees_it(repo, capsys):
    held = []

    def probe():
        try:
            with gate.run_lock(repo, "probe"):
                held.append("free")
        except gate.LockBusy as exc:
            held.append(str(exc))

    rc, lines = run_main(repo, capsys, during=probe)
    assert rc == 0, lines
    assert len(held) == 1 and held[0].startswith("batch gate, pid "), held
    probe()
    assert held[1] == "free"


def test_a_gate_that_cannot_open_the_lock_is_red(repo, capsys):
    (repo / ".git" / gate.LOCK_NAME).mkdir()
    rc, lines = run_main(repo, capsys)
    assert rc == 1 and re.fullmatch(r"BATCH GATE [0-9a-f]{7}: RED \(could not take the test lock: .*\)", lines[-1]), lines


def test_a_git_failure_while_taking_the_lock_is_red(repo, capsys, monkeypatch):
    real = gate.subprocess.run

    def common_dir_fails(cmd, *a, **kw):
        if "--git-common-dir" in cmd:
            raise gate.subprocess.CalledProcessError(128, cmd, "", "fatal: broken\n")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(gate.subprocess, "run", common_dir_fails)
    ran = []
    rc, lines = run_main(repo, capsys, runner=lambda *a: ran.append(a))
    assert rc == 1 and ran == [] and len(lines) == 1
    assert re.fullmatch(r"BATCH GATE [0-9a-f]{7}: RED \(could not take the test lock: git rev-parse .*: broken\)", lines[0]), lines


@posix_only
def test_the_gates_real_runner_hands_the_lock_to_its_child(repo, capsys, monkeypatch):
    # a killed gate leaves its suite running; the suite then keeps the lock (as with the wrapper)
    fds = []

    def fake_popen(cmd, **kw):
        fds.append(kw["pass_fds"])
        raise OSError("not started")

    real = gate.subprocess.Popen
    monkeypatch.setattr(gate.subprocess, "Popen", lambda cmd, *a, **kw: real(cmd, *a, **kw) if cmd[0] == "git" else fake_popen(cmd, **kw))
    gate.main(["--python", "py", "--log-dir", str(repo.parent / "logs")], root=repo)
    assert fds and all(len(f) == 1 for f in fds)


def test_the_hand_back_check_runs_its_tests_through_the_wrapper():
    script = (ROOT / "scripts" / "builder_check.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "-m pytest" not in code
    m = re.search(r"scripts/run_tests\.py --wait (\d+) --timeout (\d+) ", code)
    assert m and int(m[1]) + int(m[2]) <= 8 * 60, "the plugin allows the whole check 9 minutes"


@posix_only
def test_the_hand_back_check_takes_the_lock_and_fails_when_it_is_busy(trees):
    a, b = trees
    shutil.copy(ROOT / "scripts/builder_check.sh", b / "scripts/builder_check.sh")
    text = (b / "scripts/builder_check.sh").read_text(encoding="utf-8")
    (b / "scripts/builder_check.sh").write_text(re.sub(r"--wait \d+", "--wait 0", text), encoding="utf-8")
    (b / "scripts/lint_gate.py").write_text("print('lint: OK')\n", encoding="utf-8")
    by_file: dict[str, list[str]] = {}
    for entry in run_tests.GUARDS:
        file_part, _, func = entry.partition("::")
        by_file.setdefault(file_part, []).append(func or "test_ok")
    for file_part, funcs in by_file.items():
        (b / file_part).write_text("".join(f"def {fn}():\n    pass\n" for fn in funcs), encoding="utf-8")
    (a / ".venv/bin").mkdir(parents=True)
    (a / ".venv/bin/python").symlink_to(sys.executable)

    def run():
        return subprocess.run(["bash", "scripts/builder_check.sh"], cwd=b, capture_output=True, text=True, timeout=90)

    holder = slow_run(a)
    busy = run()
    assert busy.returncode == BUSY and f"pid {holder.pid}," in busy.stdout, busy
    (a.parent / "go").touch()
    assert finish(holder)[0] == 0
    done = run()
    assert done.returncode == 0 and f" {len(run_tests.GUARDS)} passed" in done.stdout, done


def test_guards_cannot_be_combined_with_changed(capsys):
    with pytest.raises(SystemExit) as exc:
        run_tests.main(["--guards", "--changed"])
    # by the message: --changed refuses any path beside it too, so the exit code alone would not see this check go
    assert exc.value.code == 2 and "--guards cannot be combined with --changed" in capsys.readouterr().err


def test_a_guards_run_names_itself_in_the_lock(monkeypatch):
    labels = []

    def busy(_root, label, _wait):
        labels.append(label)
        raise run_tests.gate.LockBusy("x")

    monkeypatch.setattr(run_tests.gate, "run_lock", busy)
    monkeypatch.setattr(run_tests.gate, "default_python", lambda _root: sys.executable)
    monkeypatch.setattr(run_tests.signal, "signal", lambda *_a: None)
    assert run_tests.main(["--guards", "-x"]) == BUSY and labels == ["run_tests.py --guards -x"]


def test_every_quick_guard_check_exists():
    """A renamed file or function would be left out of a FALLBACK run without a word (ticket 756)."""
    gone = []
    for entry in run_tests.GUARDS:
        file, _, func = entry.partition("::")
        path = ROOT / file
        if not path.is_file() or func and not re.search(rf"(?m)^def {func}\(", path.read_text(encoding="utf-8")):
            gone.append(entry)
    assert not gone


def test_the_checks_of_run_46_are_quick_guard_checks():
    """Issue 936: a ticket sees an unlisted saving place or a read-only tool without its row before it lands."""
    assert {"tests/test_kept_nets.py::test_every_place_that_lets_kicad_save_a_board_is_listed",
            "tests/test_read_only_answers.py"} <= set(run_tests.GUARDS)


def test_fallback_keeps_node_id_guard_entries(tmp_path, monkeypatch):
    """Issue 631 review B1: FALLBACK must keep ::func entries in GUARDS instead of dropping them via files & new.names."""
    apply_hermetic_env(monkeypatch, identity=True)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import changed_tests

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_whole.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (tmp_path / "tests/test_part.py").write_text("def test_keep(): pass\ndef test_other(): pass\n", encoding="utf-8")
    run_git("-C", str(tmp_path), "init", "-q")
    run_git("-C", str(tmp_path), "add", "-A")
    run_git("-C", str(tmp_path), "commit", "-q", "-m", "start")
    monkeypatch.setattr(run_tests, "GUARDS", ("tests/test_whole.py", "tests/test_part.py::test_keep"))
    monkeypatch.setattr(changed_tests, "changed_paths", lambda root, base: ["src/mod.py"])
    monkeypatch.setattr(changed_tests, "choose", lambda *a, **kw: (_ for _ in ()).throw(ValueError("no table")))
    monkeypatch.setattr(changed_tests, "scans", lambda paths, ids: [])
    monkeypatch.setattr(run_tests.gate, "ROOT", tmp_path)
    collected = "tests/test_whole.py::test_a\ntests/test_part.py::test_keep\ntests/test_part.py::test_other\n"
    monkeypatch.setattr(run_tests.gate, "collected_ids", lambda out: collected.splitlines())

    def fake_runner(cmd, env, root, timeout, log):
        log.write_text(collected, encoding="utf-8")
        return 0

    got = run_tests._changed(sys.executable, fake_runner, {}, tmp_path / "log.txt", "HEAD", 60)
    assert isinstance(got, list), got
    assert "tests/test_whole.py" in got
    assert "tests/test_part.py::test_keep" in got


def test_a_worker_without_work_takes_some_from_another():
    """Issue 650: with xdist's default the last slow tests of a run could all lie with one worker (a third of the time idle)."""
    source = (Path(__file__).resolve().parents[1] / "scripts" / "run_tests.py").read_text(encoding="utf-8")
    assert '"-n", "4", "--dist", "worksteal", *args' in source
