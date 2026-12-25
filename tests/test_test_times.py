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


def test_a_setup_of_a_wide_fixture_is_recorded_as_the_reader_reads_it(tmp_path):
    # Issue 720: the lines of the hook and suite_shards.read_fixture_times, tied by a real run.
    import os
    import subprocess
    import sys

    import tests._test_times as hooks
    import tests.conftest

    assert tests.conftest.pytest_fixture_setup is hooks.pytest_fixture_setup, "the suite records nothing without it"
    assert tests.conftest.pytest_runtest_call is hooks.pytest_runtest_call, "a session fixture is booked on one file only"
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    import suite_shards

    (tmp_path / "test_x.py").write_text(
        "import time\nimport pytest\n"
        "@pytest.fixture(scope='module')\ndef inner():\n    time.sleep(0.2)\n"
        "@pytest.fixture(scope='module')\ndef outer(inner):\n    pass\n"
        "@pytest.fixture\ndef small():\n    pass\n"
        "def test_x(outer, small):\n    pass\n"
        "@pytest.fixture(scope='module')\ndef gone():\n    pytest.skip('no tool')\n"
        "def test_y(gone):\n    pass\n", encoding="utf-8")
    out = tmp_path / "times.out"
    env = {**os.environ, "BOARDPROOF_TEST_TIMES": str(out), "PYTHONPATH": str(root)}
    env.pop("BOARDPROOF_TEST_TIMES_ROLE", None)
    subprocess.run([sys.executable, "-m", "pytest", "-p", "tests._test_times", "--rootdir", ".", "test_x.py"],
                   cwd=tmp_path, env=env, check=True, capture_output=True, timeout=60)
    text = out.read_text(encoding="utf-8")
    assert [line.split(" ")[3] for line in text.splitlines() if " FIXTURE " in line] == ["inner#0", "outer#0"]
    assert 0.2 <= suite_shards.read_fixture_times([text])["test_x.py"] < 0.4, "a requested fixture is not counted twice"


def test_a_build_that_tests_share_is_booked_on_every_file_that_uses_it(tmp_path):
    # Review 1 of issue 720: built_once, copy_of and a session fixture are paid by the first file of a worker only.
    (tmp_path / "conftest.py").write_text(
        "import time\nimport pytest\nfrom tests._test_times import *  # noqa: F403\n"
        "from tests._fixture_copy import built_once\nfrom tests._kept_import import copy_of\n"
        "def build(folder):\n    time.sleep(0.2)\n    (folder / 'a.txt').write_text('a')\n    return folder / 'a.txt'\n"
        "def kept(folder):\n    time.sleep(0.2)\n    folder.mkdir()\n    (folder / 'a.txt').write_text('a')\n"
        "@pytest.fixture\ndef once(request, tmp_path):\n    built_once('one key', build, request, tmp_path / 'once')\n"
        "@pytest.fixture\ndef copied(tmp_path):\n    copy_of('k', tmp_path / 'kept', kept)\n"
        "@pytest.fixture(scope='session')\ndef shared():\n    time.sleep(0.2)\n", encoding="utf-8")
    for name in ("test_x.py", "test_y.py"):
        (tmp_path / name).write_text("def test_it(once, copied, shared):\n    pass\n", encoding="utf-8")
    out = tmp_path / "times.out"
    env = {k: v for k, v in os.environ.items() if k not in (VAR, "PYTEST_ADDOPTS", "BOARDPROOF_TEST_TIMES_ROLE")}
    env |= {VAR: str(out), "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "src")])}
    done = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--rootdir", ".", "."],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout[-2000:]
    sys.path.insert(0, str(ROOT / "scripts"))
    import suite_shards

    found = suite_shards.read_fixture_times([out.read_text(encoding="utf-8")])
    assert found["test_x.py"] >= 0.6 and found["test_y.py"] >= 0.6, found
