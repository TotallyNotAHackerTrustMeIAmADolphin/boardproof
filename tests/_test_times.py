"""Per-test START/END timestamps for the batch gate (issue 65).

Active only when ``BOARDPROOF_TEST_TIMES`` names a file; ``scripts/batch_gate.py`` sets it for the
suite run. One line per event, appended and closed at once so a killed run keeps what it wrote:
``<ISO time, milliseconds> START|END <node id>``. ``tests/conftest.py`` re-exports the hooks.

Each setup of a fixture wider than a function, one of an installed plugin aside, also writes ``<ISO time> FIXTURE <seconds> <name>#<param> <test file>``
(issue 720): the START to END time of a test holds it, but does not tell it apart. A build that tests of several files
share (a session or package fixture, ``built_once``, ``copy_of``) is written again for each file that uses it (``book``).
Other caches of a process (the netlist memo, a ``functools.cache`` helper) are not booked.

Under pytest-xdist (``--workers N`` of the gate, build ticket 154) the controller process reports every
event again, so it writes nothing, and each worker writes its own file, ``<name>-gwN.out`` for
``<name>.out`` (``config.workerinput`` names the worker; the role is kept in the environment, see ``ROLE_ENV``): no two processes share a file.
"""

from __future__ import annotations

import os
import time
from datetime import datetime

import pytest

ENV = "BOARDPROOF_TEST_TIMES"
# The role of THIS process ("controller", "gw0", ... or "" for a serial run) is kept in the environment
# as "<pid>:<role>", not in module globals: a test that loads the conftest again (tests/test_krt_required.py,
# tests/test_kicad_demos.py) resets the globals, and the first --workers 4 gate run then wrote a worker's
# events into the base file. The pid keeps a nested pytest subprocess, which inherits the variable, from
# taking the role of its parent; its own session start overwrites it.
ROLE_ENV = "BOARDPROOF_TEST_TIMES_ROLE"


def pytest_sessionstart(session):
    if os.environ.get(ROLE_ENV, "").partition(":")[0] == str(os.getpid()):
        return  # a session inside a test of this process (pytester): the worker keeps its role and its file (issue 674)
    config = session.config
    if config.pluginmanager.hasplugin("dsession"):
        role = "controller"
    else:
        role = getattr(config, "workerinput", {}).get("workerid") or ""
    os.environ[ROLE_ENV] = f"{os.getpid()}:{role}"


def _path() -> str | None:
    path = os.environ.get(ENV)
    if not path:
        return None
    pid, _, role = os.environ.get(ROLE_ENV, "").partition(":")
    if pid != str(os.getpid()):
        role = ""  # inherited from a parent process, or never set: a serial run
    if role == "controller":
        return None
    if role:
        base, ext = os.path.splitext(path)
        path = f"{base}-{role}{ext}"
    return path


def _write(kind: str, rest: str) -> None:
    path = _path()
    if not path:
        return
    stamp = datetime.now().isoformat(timespec="milliseconds")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {kind} {rest}\n")
    except OSError:
        pass  # best effort (issue 452): a missing directory never breaks the run; the gate treats no file as not red


_file = ""  # of the test that runs: a session or package fixture is booked on the file that first asked for it


_shared: dict[str, float] = {}  # build that tests of this process share -> its seconds


def book(key: str, seconds: float | None = None) -> None:
    """A shared build, ``seconds`` when it was just made, booked on the test file that runs: at every use, because
    another choice of tests pays it in another file."""
    key = "_".join(key.split())
    if seconds is not None:
        _shared[key] = max(seconds, _shared.get(key, 0.0))
    if key in _shared and _file:
        _write("FIXTURE", f"{_shared[key]:.3f} {key} {_file}")


def pytest_runtest_call(item):
    for name in getattr(item, "fixturenames", ()):
        book(f"session:{name}")


def pytest_runtest_logstart(nodeid, location):
    global _file
    _file = nodeid.partition("::")[0]
    _write("START", nodeid)


def pytest_runtest_logfinish(nodeid, location):
    _write("END", nodeid)


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef, request):
    start = time.perf_counter()  # the fixtures it requests are set up before this hook, so they are not counted twice
    outcome = yield
    if outcome.excinfo:
        return  # a build that failed or skipped is not the cost of a build
    code = getattr(fixturedef.func, "__code__", None)  # not a plugin's: pytest's own cost nothing to speak of
    if fixturedef.scope != "function" and code and "site-packages" not in code.co_filename:
        seconds = time.perf_counter() - start
        if fixturedef.scope in ("session", "package"):
            book(f"session:{fixturedef.argname}", seconds)
        else:
            file = request.node.nodeid.partition("::")[0]
            _write("FIXTURE", f"{seconds:.3f} {fixturedef.argname}#{request.param_index} {file}")
