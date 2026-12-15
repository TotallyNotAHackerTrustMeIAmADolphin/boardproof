"""The per-test START/END timestamps the batch gate asks pytest for (issue 65).

The hook lives in ``tests/_test_times.py`` and is re-exported by ``tests/conftest.py``; it writes only
when ``BOARDPROOF_TEST_TIMES`` names a file. Each case runs a tiny test file in a subprocess pytest.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VAR = "BOARDPROOF_TEST_TIMES"
LINE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3} (START|END) (\S+)$")

TINY = "def test_ok():\n    pass\n\n\ndef test_bad():\n    assert False\n"


def _pytest(tmp_path, times: Path | None):
    (tmp_path / "conftest.py").write_text("from tests._test_times import *  # noqa: F403\n", encoding="utf-8")
    (tmp_path / "test_tiny.py").write_text(TINY, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in (VAR, "PYTEST_ADDOPTS")}
    env["PYTHONPATH"] = str(ROOT)
    if times is not None:
        env[VAR] = str(times)
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", str(tmp_path)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def test_start_and_end_for_every_test_failing_one_included(tmp_path):
    times = tmp_path / "t.times.out"
    _pytest(tmp_path, times)
    lines = times.read_text(encoding="utf-8").splitlines()
    assert all(LINE.match(x) for x in lines), lines
    seen = [(m[1], m[2].split("::")[-1]) for m in map(LINE.match, lines)]
    assert seen == [("START", "test_ok"), ("END", "test_ok"), ("START", "test_bad"), ("END", "test_bad")]


def test_nothing_is_written_when_the_variable_is_unset(tmp_path):
    _pytest(tmp_path, None)
    assert not list(tmp_path.glob("*.times.out"))


def test_the_committed_conftest_carries_the_hooks():
    from tests import _test_times, conftest
    assert conftest.pytest_runtest_logstart is _test_times.pytest_runtest_logstart
    assert conftest.pytest_runtest_logfinish is _test_times.pytest_runtest_logfinish


def test_a_times_file_in_a_missing_directory_is_no_internal_error(tmp_path):
    """Issue 452 item 3: per-test times are best effort; an unwritable path must not break the run."""
    proc = _pytest(tmp_path, tmp_path / "no" / "such" / "dir" / "t.times.out")
    assert "INTERNALERROR" not in proc.stdout + proc.stderr, proc.stdout[-2000:]
    assert "1 failed, 1 passed" in proc.stdout, proc.stdout[-2000:]


def test_the_testing_md_awk_example_lists_each_test_with_its_duration(tmp_path):
    """Issue 452 item 6: the awk line of docs/TESTING.md runs on a real times file."""
    import shutil

    text = (ROOT / "docs/TESTING.md").read_text(encoding="utf-8")
    line = next(x.strip() for x in text.splitlines() if x.strip().startswith("awk '") and "<run>.times*.out" in x)
    program = line[len("awk '"):line.index("' <run>.times*.out")]
    times = tmp_path / "t.times.out"
    _pytest(tmp_path, times)
    awk = shutil.which("awk")
    if not awk:
        pytest.skip("awk not on PATH")
    out = subprocess.run([awk, program, str(times)], capture_output=True, text=True, timeout=60, check=True).stdout
    rows = [r.split(" ", 1) for r in out.splitlines()]
    assert [r[1].split("::")[-1] for r in rows] == ["test_ok", "test_bad"], out
    assert all(0 <= float(r[0]) < 60 for r in rows), out
