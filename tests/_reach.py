"""What each test reaches: the functions it runs and the files of this repository it reads (issue 676).

A pytest plugin that is loaded only by name, ``-p tests._reach --reach-out FILE``; ``scripts/batch_gate.py
--shard k/n --record`` does that. Without those options nothing of this module is imported or runs.

- **Functions:** ``sys.monitoring`` (Python 3.12) tells the first start of each code object per test; the
  location is then switched off until the next test, so a hot loop costs nothing. Kept are the code objects of
  files in this repository, as ``path::qualname``; a lambda, a comprehension or a generator expression counts for
  the function round it. The test's own function goes without saying.
- **Files:** the interpreter's audit events ``open``, ``os.listdir`` and ``os.scandir`` for paths in this
  repository (a directory ends with ``/``). A module that is only imported is not a file read. A file that code
  of the repository opens is also kept with its reader (``READER > file``, both outside ``tests/``).
- **Other processes:** their code is not seen. The start of one is kept as ``!name`` (``!python``, ``!git``),
  together with the files of this repository its arguments name.

**What happens once and serves many tests** is not left with the test that came first:

- A fixture wider than one test, its teardown included, counts for every test that uses it, directly, through
  another fixture or by name.
- What a test file reaches while it is collected is kept for the file (``files``).
- A function with a ``functools`` cache counts, with what it reached, for every test that got an answer from the cache
  (``!unknown`` when the function ran more than ``CACHED_CALLS`` times in the process).
- ``linecache`` (``inspect.getsource``) forgets the files of this repository between tests, so each test reads them itself.
- What runs while a module is imported, by ``conftest.py`` too, happens in one test or none. It is listed as
  ``once``: a test without it may depend on it all the same.

**What it is not sure of is unknown, never "not reached".** A rare form may end as unknown for good; that costs a
little choice and is no fault. For one test the mark is ``!unknown``. What cannot be told for one test
``scripts/reach_table.py`` puts into ``unsure``, for the whole table: each function that writes into a variable of
its module (the forms and folders ``keepers`` there names), because it may keep answers there that a later test gets without what lies behind them, and the general
limits.

Functions with equal code on the same lines of two files cannot be told apart; each counts for both.

**It must not change a result.** Errors of the recording stay in it and mark the running test ``!unknown``. The
callback for functions is made of C functions, so it needs no stack frame of its own. One effect is left: the audit
hook and the callback of a cached function are Python calls, so code that opens a file, does another audited thing
or runs a cached function gets its RecursionError two frames early.

Each process (an xdist worker, or the only one) writes one JSON file at the end of its session; the controller
writes none. ``scripts/reach_table.py`` puts them together.
"""

from __future__ import annotations

import functools
import json
import linecache
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType

import pytest

ROOT = str(Path(__file__).resolve().parents[1]) + os.sep
# not the repository's own files: caches, the shared interpreter, the restored router
_FOREIGN = tuple(ROOT + d + os.sep for d in (".git", ".venv", ".tools", ".pytest_cache", ".ruff_cache"))
_REWRITER = os.path.join("_pytest", "assertion", "rewrite.py")  # pytest's own import of a test file
TOOL_ID, NESTED_ID = 4, 3  # sys.monitoring has six; coverage uses 1, profilers 2
CACHED_CALLS = 2000  # so many runs of one cached function are followed; an answer from its cache after that is UNKNOWN
UNKNOWN = "!unknown"


def own(path: str) -> bool:
    return path.startswith(ROOT) and not path.startswith(_FOREIGN)


def inside(path: str) -> str | None:
    """``path`` relative to the repository with ``/``, or None when it is not one of its files."""
    path = os.path.abspath(path)
    if path + os.sep == ROOT:
        return "."
    if not own(path) or "__pycache__" in path:
        return None
    return path[len(ROOT):].replace(os.sep, "/")


def unit(code: CodeType) -> str | None:
    """``path::qualname`` of a code object of this repository, else None."""
    if not own(code.co_filename) or code.co_filename == __file__:
        return None
    path = inside(code.co_filename)
    parts = code.co_qualname.split(".")
    while parts and parts[-1].startswith("<"):  # <lambda>, <genexpr>, then the <locals> before it
        parts.pop()
    return path and f"{path}::{'.'.join(parts) or '<module>'}"


@dataclass
class Fixture:
    """One setup of a fixture wider than one test."""
    reached: set = field(default_factory=set)
    uses: list[Fixture] = field(default_factory=list)
    before: dict | None = None  # what was recorded when its teardown began


class Recorder:
    def __init__(self, out: str) -> None:
        self.out = out
        self.now: dict = defaultdict(int)  # code objects and texts of what runs now
        self.nested: list[tuple[CodeType, dict]] = []  # an import or a cached function runs: its code, what was recorded outside
        self.fixtures: dict[int, Fixture] = {}  # by id of the FixtureDef: its last setup
        self.tests: dict[str, set] = {}
        self.used: dict[str, list[Fixture]] = {}
        self.files: dict[str, set] = {}
        self.once: set = set()
        self.caches: dict[int, tuple] = {}  # id -> (the cache, its function's code, hits so far)
        self.cached: dict[CodeType, set] = {}
        self.cached_calls: dict[CodeType, int] = defaultdict(int)
        self.readers: set[str] = set()
        self.errors: set[str] = set()
        self.twins: dict[CodeType, list[CodeType]] = {}  # code objects compare equal without their file: all equal ones
        self.collecting = ""
        self.on = False

    # ---- the interpreter's callbacks

    def start(self) -> None:
        monitoring, events = sys.monitoring, sys.monitoring.events
        monitoring.use_tool_id(TOOL_ID, "boardproof-reach")
        try:
            monitoring.use_tool_id(NESTED_ID, "boardproof-reach-nested")
        except ValueError:
            monitoring.free_tool_id(TOOL_ID)
            raise
        monitoring.register_callback(NESTED_ID, events.PY_START, self._cached_starts)
        monitoring.register_callback(NESTED_ID, events.PY_RETURN, self._returns)
        self._record_into(self.now)
        monitoring.set_events(TOOL_ID, events.PY_START)
        self.on = True
        sys.addaudithook(self._audit)  # stays for the life of the process; ``on`` switches it off

    def stop(self) -> None:
        self.on = False
        for tool in (TOOL_ID, NESTED_ID):
            sys.monitoring.set_events(tool, 0)
            sys.monitoring.free_tool_id(tool)

    def _record_into(self, found: dict) -> None:
        """From here on every start goes into ``found``, once per code object. ``max`` asks ``found[...]`` for each
        argument, which puts it there and gives 0; of equal ones ``max`` returns the first, DISABLE. All of it is C."""
        self.now = found
        sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.PY_START,
                                         functools.partial(max, sys.monitoring.DISABLE, key=found.__getitem__))
        sys.monitoring.restart_events()

    def _kept(self, found: dict) -> set:
        """The texts and the repository's code objects; ``list`` copies in one step, whoever else writes."""
        return {x for x in list(found) if isinstance(x, str) or isinstance(x, CodeType) and own(x.co_filename)}

    def _wrong(self, where: str, exc: BaseException) -> None:
        self.errors.add(f"{where}: {type(exc).__name__}")
        self.now[UNKNOWN] = 0

    def _audit(self, event: str, args: tuple) -> None:
        if self.on and event in _EVENTS:
            try:
                _EVENTS[event](self, args)
            except Exception as exc:  # never into the code under test
                self._wrong(event, exc)

    def _open(self, args: tuple) -> None:
        path, mode, flags = args
        if isinstance(path, int) or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
            return
        self._read(path, "")

    def _list(self, args: tuple) -> None:
        if not isinstance(args[0], int):
            self._read(args[0] or ".", "/")

    def _read(self, path, end: str) -> None:
        path = os.fsdecode(path)
        name = inside(path)
        if name is None or not os.path.lexists(path):  # also a name relative to an open folder (shutil.rmtree)
            return
        frame = sys._getframe(3)
        while frame is not None and not own(frame.f_code.co_filename):
            if frame.f_code.co_filename.startswith("<frozen importlib") or frame.f_code.co_filename.endswith(_REWRITER):
                return  # an import, not a read
            frame = frame.f_back
        reader = unit(frame.f_code) if frame is not None else None
        self.now[name + end] = 0
        if reader and not reader.startswith("tests/") and not name.startswith("tests/"):
            self.readers.add(f"{reader} > {name}{end}")

    def _child(self, args: tuple) -> None:
        executable, argv, cwd = args[0], args[1], args[2]
        argv = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else list(argv)
        words = [os.fsdecode(a) for a in argv]
        name = os.path.basename(os.fsdecode(executable) if executable else words[0]).lower().removesuffix(".exe")
        self.now["!python" if name.startswith("python") else f"!{name}"] = 0
        for word in words:
            path = os.path.join(os.fsdecode(cwd) if cwd else os.getcwd(), word)
            if len(word) < 1000 and (name := inside(path)) and os.path.isfile(path):
                self.now[name] = 0

    # ---- what runs once and serves many: imports and cached functions

    def _executes(self, args: tuple) -> None:
        """``exec`` of a code object, which is how every module starts."""
        code = args[0]
        if isinstance(code, CodeType) and code.co_name == "<module>" and own(code.co_filename):
            todo = [code]
            while todo:
                one = todo.pop()
                twins = self.twins.setdefault(one, [])
                if not any(one is t for t in twins):
                    twins.append(one)
                todo += [c for c in one.co_consts if isinstance(c, CodeType)]
            sys.monitoring.set_local_events(NESTED_ID, code, sys.monitoring.events.PY_RETURN)
            if code.co_filename != self.collecting:  # what the collected file itself runs is kept for that file
                self._enter(code)

    def _cached_starts(self, code: CodeType, _offset: int):
        try:
            self.cached_calls[code] += 1
            if self.cached_calls[code] > CACHED_CALLS:
                return sys.monitoring.DISABLE
            self._enter(code)
        except Exception as exc:
            self._wrong("cached", exc)

    def _enter(self, code: CodeType) -> None:
        self.nested.append((code, self.now))
        self._record_into(defaultdict(int))

    def _returns(self, code: CodeType, _offset: int, _value) -> None:
        try:
            if any(code is c for c, _ in self.nested):
                self._leave(code)
            if code.co_name == "<module>":
                self._find_caches(sys._getframe(1).f_globals)
        except Exception as exc:
            self._wrong("return", exc)

    def _leave(self, code: CodeType | None) -> None:
        """End the nested ``code`` and all inside it (one that raised has no return); None ends all."""
        self._note_hits()  # an answer from another cache belongs to the function that asked for it
        ended, inner = None, self.now
        while self.nested and (code is None or ended is not code):
            ended, outer = self.nested.pop()
            self._record_into(outer)
            found = self._kept(inner)
            (self.once if ended.co_name == "<module>" else self.cached.setdefault(ended, set())).update(found)
            outer.update(dict.fromkeys(found, 0))
            inner = outer

    def _find_caches(self, names: dict) -> None:
        values = list(names.values())
        for value in values + [v for c in values if isinstance(c, type) for v in vars(c).values()]:
            value = getattr(value, "__func__", value) if isinstance(value, (staticmethod, classmethod)) else value
            if isinstance(value, functools._lru_cache_wrapper) and id(value) not in self.caches:
                code = getattr(value.__wrapped__, "__code__", None)
                if code is not None and own(code.co_filename):
                    self.caches[id(value)] = (value, code, value.cache_info().hits)
                    events = sys.monitoring.events
                    sys.monitoring.set_local_events(NESTED_ID, code, events.PY_START | events.PY_RETURN)

    def _note_hits(self) -> None:
        for key, (cache, code, hits) in self.caches.items():
            if (more := cache.cache_info().hits) != hits:
                self.caches[key] = (cache, code, more)
                if more:  # not only cleared
                    self.now[code] = 0
                    if self.cached_calls[code] > CACHED_CALLS:
                        self.now[UNKNOWN] = 0

    # ---- which test it belongs to

    def swap(self, new: dict) -> dict:
        """What runs from here on is recorded in ``new``; returns what was recorded until now. Never raises: it runs
        inside pytest's hooks, where an error would end the run."""
        try:
            self._settle()
        except Exception as exc:
            if self.nested:  # give up what is nested: all of it to what stands outside
                outermost = self.nested[0][1]
                for found in (self.now, *(outer for _, outer in self.nested[1:])):
                    outermost.update(dict.fromkeys(list(found), 0))
                self.nested.clear()
                self.now = outermost
            self._wrong("swap", exc)
        old = self.now
        self._record_into(new)
        return old

    def close(self, old: dict) -> set:
        """``swap`` back to ``old``; returns what was recorded since."""
        return self._kept(self.swap(old))

    def _settle(self) -> None:
        if self.nested:  # an import or a cached function that raised
            self._leave(None)
        self._note_hits()
        for path in list(linecache.cache):
            if own(path):  # an absolute path; "<generated>" is not touched
                linecache.cache.pop(path, None)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_make_collect_report(self, collector):
        if not self.on or not isinstance(collector, pytest.File):
            return (yield)
        self.once |= self.close(defaultdict(int))  # before the first file: conftest.py
        self.collecting = str(collector.path)
        try:
            return (yield)
        finally:
            self.collecting = ""
            self.files.setdefault(collector.nodeid, set()).update(self.close(defaultdict(int)))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        if not self.on:
            return (yield)
        old = self.swap(defaultdict(int))
        try:
            return (yield)
        finally:
            self.tests.setdefault(item.nodeid, set()).update(self.close(old))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if not self.on or fixturedef.scope == "function":
            return (yield)
        old = self.swap(defaultdict(int))
        try:
            return (yield)
        finally:
            mine = self.fixtures[id(fixturedef)] = Fixture(self.close(old))
            try:
                mine.uses = self._fixtures_of(request._pyfuncitem, mine)
                fixturedef.addfinalizer(functools.partial(self._teardown_starts, mine))  # the last one in runs first
            except Exception as exc:
                self._wrong("fixture", exc)
                mine.reached.add(UNKNOWN)

    def _teardown_starts(self, fixture: Fixture) -> None:
        if self.on:
            fixture.before = self.swap(defaultdict(int))

    @pytest.hookimpl(tryfirst=True)
    def pytest_fixture_post_finalizer(self, fixturedef):
        fixture = self.fixtures.get(id(fixturedef))
        if self.on and fixture is not None and fixture.before is not None:
            fixture.reached |= self.close(fixture.before)
            fixture.before = None

    def _fixtures_of(self, item, but: Fixture | None = None) -> list[Fixture]:
        """The wide fixtures the test has set up or asked for until now, all of one name included."""
        request = item._request
        defs = [*request._fixture_defs.values(), *(d for name in request.fixturenames for d in request._arg2fixturedefs.get(name, ()))]
        return [f for d in defs if (f := self.fixtures.get(id(d))) is not None and f is not but]

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item):
        if self.on:
            try:
                self.used.setdefault(item.nodeid, []).extend(self._fixtures_of(item))
            except Exception as exc:
                self._wrong("fixtures", exc)
        return (yield)

    # ---- the session

    def begin(self) -> None:
        try:
            self.start()
        except Exception as exc:
            print(f"reach: not recorded: {type(exc).__name__}: {exc}", file=sys.stderr)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self, session):
        if self.on and session.config.pluginmanager.hasplugin("dsession"):
            self.stop()  # the xdist controller runs no test

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session):
        if not self.on:
            return
        try:
            self.once |= self.close(defaultdict(int))
            self.stop()
            self.write(getattr(session.config, "workerinput", {}).get("workerid"))
        except Exception as exc:
            print(f"reach: not recorded: {type(exc).__name__}: {exc}", file=sys.stderr)

    def _whole(self, found: set, fixtures: list[Fixture]) -> set:
        """``found`` with what the fixtures, and then the cached functions, reached."""
        found, todo, seen = set(found), list(fixtures), set()
        while todo:
            if id(f := todo.pop()) not in seen:
                seen.add(id(f))
                found |= f.reached
                todo += f.uses
        todo = [c for c in found if c in self.cached]
        while todo:
            more = self.cached[todo.pop()] - found
            found |= more
            todo += [c for c in more if c in self.cached]
        return found

    def write(self, worker: str | None) -> None:
        names: dict = {}

        def texts(found: set, test: str = "") -> list[str]:
            file, _, function = test.partition("[")[0].partition("::")  # the test's own function goes without saying
            for code in found:
                if code not in names:
                    names[code] = {code} if isinstance(code, str) else {unit(c) for c in self.twins.get(code, [code])}
            return sorted(set().union(*(names[c] for c in found)) - {None, f"{file}::{function.replace('::', '.')}"})

        base, ext = os.path.splitext(self.out)
        record = {"tests": {t: texts(self._whole(s, self.used.get(t, [])), t) for t, s in self.tests.items()},
                  "files": {f: texts(self._whole(s, [])) for f, s in self.files.items()},
                  "once": texts(self.once), "readers": sorted(self.readers), "errors": sorted(self.errors)}
        with open(f"{base}-{worker}{ext}" if worker else self.out, "w", encoding="utf-8") as f:
            json.dump(record, f)


_EVENTS = {"open": Recorder._open, "os.listdir": Recorder._list, "os.scandir": Recorder._list,
           "subprocess.Popen": Recorder._child, "exec": Recorder._executes}


def pytest_addoption(parser):
    parser.addoption("--reach-out", help="record what each test reaches in this file (issue 676)")


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config):
    if out := early_config.known_args_namespace.reach_out:
        recorder = Recorder(out)
        early_config.pluginmanager.register(recorder, "boardproof-reach")
        recorder.begin()  # before conftest.py is imported, and the modules it imports
