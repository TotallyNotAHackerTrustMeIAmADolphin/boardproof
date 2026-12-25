"""The tests that reach a change, the ones most likely to notice first (issue 676).

``scripts/run_tests.py --changed`` runs what this module chooses. To see the choice for a commit that is already
in the history, without running anything:

    python scripts/changed_tests.py --commit <sha> [--limit S]

1. **What changed** (``changes``): the difference as functions, module-level names and files. Python files are
   compared as syntax trees, so a moved line or a comment changes only the file, not its functions. What stands in a
   ``for``, ``while`` or ``match`` of a module is not taken apart: a change there may matter to every test.
2. **What mentions it** (``Mentions``): a name, signature, decorator, default or docstring is evaluated outside
   its function, so a change there counts for every function that mentions the name in the same file, or in a file
   that also names the module.
3. **What reaches it** (``candidates``): the recorded table (``scripts/reach_table.py``) says which tests run a
   changed function or read a changed file. What the table cannot say makes a test "may reach", never "does not".
4. **The order** (``order``): the tests of ``SCANS`` whose folders hold a changed file (they read the files or go over
   every tool themselves, so they are not left to the time, issue 716); changed and new tests; then, one at a time, the test with the most weight per second,
   where a change counts less the more tests reach it and the more of them are chosen already, until the time is used
   up; last, in the time left, the tests that may reach the change. The time is the wall time that ``estimate``
   expects the run to take, and ``run_order`` puts the tests of a file together for the run (issue 713).
5. **Every other test is counted and listed too**, as one without a sign of the change in the table. That is what the
   table shows, no proof: no test is left out without a word.

Limits: the analysis follows names, not values. A name built from strings, a ``getattr`` on a computed name and a
function that is reached only through an object from elsewhere are found through the table or not at all. The same
holds for the general limits that the table names itself (``reach_table.LIMITS``), apart from a file named in the test.
"""

from __future__ import annotations

import argparse
import ast
import csv
import functools
import io
import re
import subprocess
import sys
import tarfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import reach_table
import suite_shards

ROOT = Path(__file__).resolve().parents[1]
TABLE = Path("evals/suite_times/reach.json.xz")  # both relative to the tree's root
SECONDS = Path("evals/suite_times/issue650_seconds_per_test.csv")
WORKERS = 4
LIMIT_S = 240.0  # the wall time the run of the chosen tests may take, as ``estimate`` expects it
# Measured for issue 713 (a cloud container, 4 cores, -n 4; the figures are a comment there):
START_S = 2.0  # until the first test: 2.4 s with tests from 21 files
START_FILE_S = 0.02  # and 8.8 s with tests from 346: the workers collect each file
TEST_S = 0.0015  # worker time between two tests
END_S = 3.5  # after the last test: 1.3 s, and up to 2 s for the workers to exit (pytest_plugins/run_progress.py)
ALWAYS_S = 11.0  # the check that run_tests.py always takes: the record lacks it, it took 10.9 s
# The tests of SCANS parse the tree once in every worker, which the record books on one test only (issue 716): 741 of them
# took 86 s where their recorded seconds gave 76 s, and a choice for 30 s did not end in them.
SCAN_FACTOR = 1.5
FILE_S = 1.0  # module fixtures, which the recorded seconds book on one test only: 110 s over 117 file starts
# A module fixture built at the end of a run (a late file, or a worker that takes over the rest of another's) is waited
# for in full, and the record shows its test with milliseconds. Without this term, runs of up to 893 tests ended inside
# the estimate; 2011 tests (65 files) and 4000 (346 files) did not.
LATE_S = 16.7  # the longest setup among the tests still running when the 4000 were stopped
# Issue 720: where the table of seconds per file records the module fixtures, that cost stands in place of LATE_S.
LATE_TESTS = 1000  # a step: a choice can stop at 999 tests with up to LATE_S of its limit unused


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True, timeout=60).stdout


# --------------------------------------------------------------------------- the two trees


class Tree:
    """The files of a commit, or of the checkout (tracked and new ones) when ``rev`` is None."""

    def __init__(self, root: Path, rev: str | None = None) -> None:
        self.root, self._texts = root, {}
        if rev is None:
            names = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").decode().split("\0")
            self.names = {n for n in names if n and (root / n).is_file()}
        else:
            with tarfile.open(fileobj=io.BytesIO(_git(root, "archive", rev))) as tar:
                self._texts = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
            self.names = set(self._texts)
        self.folders = {"/".join(parts[:n]) + "/" for parts in (name.split("/") for name in self.names) for n in range(1, len(parts))}

    def data(self, name: str) -> bytes | None:
        if name not in self.names:
            return None
        if name not in self._texts:
            self._texts[name] = (self.root / name).read_bytes()
        return self._texts[name]

    def text(self, name: str) -> str:
        return (self.data(name) or b"").decode("utf-8", "replace")


# --------------------------------------------------------------------------- what changed


@dataclass
class Parts:
    """A Python file as pieces that can change on their own, each as the dump of its syntax tree."""
    bodies: dict[str, str] = field(default_factory=dict)  # function qualname -> its statements
    heads: dict[str, str] = field(default_factory=dict)  # function qualname -> what is evaluated outside it
    names: dict[str, str] = field(default_factory=dict)  # module-level name -> the statements that bind it
    imports: dict[str, str] = field(default_factory=dict)  # module-level name -> what it is imported from
    loose: str = ""  # module-level statements that bind no name


_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def _bound(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [(a.asname or a.name).split(".")[0] for a in node.names]
    return [n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]


@functools.lru_cache(maxsize=4096)
def parts(source: str) -> Parts:
    """SyntaxError when ``source`` is no Python."""
    out = Parts()
    names: dict[str, list[str]] = defaultdict(list)
    loose: list[str] = []
    imports: dict[str, list[str]] = defaultdict(list)

    def head(node) -> str:
        return " ".join([type(node).__name__, ast.dump(node.args), *map(ast.dump, node.decorator_list),
                         ast.dump(node.returns) if node.returns else "", ast.get_docstring(node, clean=False) or ""])

    def function(node, qualname: str) -> None:
        inner: list[str] = []
        place = [f"{qualname}.<locals>"]

        class Outer(ast.NodeTransformer):  # an inner function counts here with what this one evaluates of it
            def visit_FunctionDef(self, sub):
                function(sub, ".".join([*place, sub.name]))
                inner.append(f"{sub.name} {head(sub)}")
                return ast.Pass()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, sub):
                place.append(sub.name)
                sub = self.generic_visit(sub)
                place.pop()
                return sub

        # one name can have several functions (a property and its setter): all of them count
        out.heads[qualname] = out.heads.get(qualname, "") + head(node)
        statements = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
        out.bodies[qualname] = out.bodies.get(qualname, "") + " ".join([ast.dump(Outer().visit(s)) for s in statements] + inner)

    def block(body: list[ast.stmt], prefix: str, owner: str) -> None:
        for node in body:
            if isinstance(node, _FUNCTION):
                function(node, prefix + node.name)
            elif isinstance(node, ast.ClassDef):
                names[owner or node.name].append(" ".join(map(ast.dump, [*node.bases, *node.keywords, *node.decorator_list])))
                block(node.body, f"{prefix}{node.name}.", owner or node.name)
            elif isinstance(node, (ast.If, ast.Try, ast.With)) and any(isinstance(n, (*_FUNCTION, ast.ClassDef)) for n in ast.walk(node)):
                for part in ("body", "orelse", "finalbody"):
                    block(getattr(node, part, []), prefix, owner)
                for handler in getattr(node, "handlers", []):
                    block(handler.body, prefix, owner)
                loose.append(" ".join([type(node).__name__, *map(ast.dump, [
                    *([node.test] if isinstance(node, ast.If) else []), *getattr(node, "items", []),
                    *(h.type for h in getattr(node, "handlers", []) if h.type)])]))
            elif any(isinstance(n, (*_FUNCTION, ast.ClassDef)) for n in ast.walk(node)):  # in a for, while or match
                loose.append(ast.dump(node))
            else:
                bound = [owner] if owner else _bound(node)
                if isinstance(node, ast.ImportFrom) and node.module == "__future__":  # changes how the file is read
                    loose.append(ast.dump(node))
                    continue
                if isinstance(node, (ast.Import, ast.ImportFrom)):  # each imported name on its own, "a.b" as a whole
                    source = f"{node.level} {node.module}" if isinstance(node, ast.ImportFrom) else ""
                    for alias in node.names:
                        imports[alias.asname or alias.name].append(f"{source} {alias.name}")
                    continue
                for name in bound:
                    names[name].append(ast.dump(node))
                if not bound and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):  # no docstring
                    loose.append(ast.dump(node))

    tree = ast.parse(source)
    names["__doc__"].append(ast.get_docstring(tree, clean=False) or "")
    block(tree.body, "", "")
    out.names = {name: " ".join(dumps) for name, dumps in names.items()}
    out.imports = {name: " ".join(sources) for name, sources in imports.items()}
    out.loose = " ".join(loose)
    return out


@dataclass
class Changes:
    functions: set[str] = field(default_factory=set)  # path::qualname: its statements changed
    names: set[tuple[str, str]] = field(default_factory=set)  # (path, name): what it stands for changed
    imports: set[tuple[str, str]] = field(default_factory=set)  # (path, name): imported from elsewhere, seen in this file only
    files: set[str] = field(default_factory=set)  # every changed file
    moved: set[str] = field(default_factory=set)  # files that appeared or left
    listed: set[str] = field(default_factory=set)  # folders ("docs/") a file appeared in or left
    added: set[str] = field(default_factory=set)  # of ``functions``: those that did not exist
    unplaced: set[str] = field(default_factory=set)  # Python files with a change no function or name holds
    new_tests: set[str] = field(default_factory=set)  # test files that did not exist


def _differing(old: dict, new: dict) -> set:
    return {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}


def is_test_file(path: str) -> bool:
    return re.fullmatch(r"tests/test_[^/]*\.py", path) is not None


def changes(old: Tree, new: Tree, paths: Iterable[str]) -> Changes:
    out = Changes()
    for path in paths:
        before, after = old.data(path), new.data(path)
        if before == after:
            continue
        out.files.add(path)
        if before is None or after is None:
            out.moved.add(path)
            folder = path
            while "/" in folder:  # up to the first folder that both trees have
                folder = folder.rpartition("/")[0]
                out.listed.add(folder + "/")
                if folder + "/" in old.folders & new.folders:
                    break
            else:
                out.listed.add("./")
            if before is None and is_test_file(path):
                out.new_tests.add(path)
        if not path.endswith(".py"):
            continue
        try:
            a, b = parts(old.text(path)), parts(new.text(path))
        except (SyntaxError, ValueError, RecursionError):
            out.unplaced.add(path)
            continue
        out.added |= {f"{path}::{f}" for f in b.bodies.keys() - a.bodies.keys()}
        out.functions |= {f"{path}::{f}" for f in _differing(a.bodies, b.bodies) | _differing(a.heads, b.heads)}
        for f in _differing(a.heads, b.heads):
            outer, _, _ = f.rpartition(".<locals>.")
            if outer:
                out.functions.add(f"{path}::{outer}")
            else:
                out.names.add((path, f.rpartition(".")[2]))
                if "." in f and (f in a.heads) != (f in b.heads):  # a method that came or left changes its class
                    out.names.add((path, f.partition(".")[0]))
        out.names |= {(path, n) for n in _differing(a.names, b.names)}
        out.imports |= {(path, n) for n in _differing(a.imports, b.imports)}
        if a.loose != b.loose and before is not None:  # nothing unchanged imports a new module
            out.unplaced.add(path)
    return out


# --------------------------------------------------------------------------- what mentions a changed name


class Mentions:
    """Which functions of the tree mention a name, followed through module-level names that are made from it."""

    def __init__(self, tree: Tree) -> None:
        self.tree = tree
        self.python = sorted(n for n in tree.names if n.endswith(".py") and n.split("/")[0] in ("src", "tests", "scripts", "evals"))

        self.holding: dict[str, set[str]] = defaultdict(set)  # word -> the files it stands in
        for path in self.python:
            for word in set(re.findall(r"[^\W\d]\w*", tree.text(path))):
                self.holding[word].add(path)
        self._files: dict[str, tuple] = {}

    def _of_file(self, path: str) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str]]:
        if path not in self._files:
            self._files[path] = self._read(path)
        return self._files[path]

    def _read(self, path: str) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str]]:
        """(word -> functions, word -> module-level names) of ``path``: identifiers and whole strings."""
        functions, names, imported = defaultdict(set), defaultdict(set), set()

        def words(node) -> set[str]:
            found = set()
            for n in ast.walk(node):
                if isinstance(n, ast.Name):
                    found.add(n.id)
                elif isinstance(n, ast.Attribute):
                    found.add(n.attr)
                elif isinstance(n, ast.alias):
                    found |= {n.name.rpartition(".")[2]}
                elif isinstance(n, ast.arg):
                    found.add(n.arg)  # a fixture asked for as an argument
                elif isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 200:
                    found.add(n.value.rpartition(".")[2])
            return found

        def block(body, prefix: str, owner: str) -> None:
            for node in body:
                if isinstance(node, _FUNCTION):
                    for w in words(node):
                        functions[w].add(prefix + node.name)
                    for w in set().union(*map(words, [*node.decorator_list, node.args])):
                        names[w].add(owner or node.name)
                elif isinstance(node, ast.ClassDef):
                    for w in set().union(*map(words, [*node.bases, *node.decorator_list])):
                        names[w].add(owner or node.name)
                    block(node.body, f"{prefix}{node.name}.", owner or node.name)
                elif isinstance(node, (ast.If, ast.Try, ast.With)):
                    for part in ("body", "orelse", "finalbody"):
                        block(getattr(node, part, []), prefix, owner)
                    for handler in getattr(node, "handlers", []):
                        block(handler.body, prefix, owner)
                else:
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        for alias in node.names:
                            if alias.asname and alias.asname != alias.name:
                                names[alias.name.rpartition(".")[2]].add(alias.asname)
                                imported.add(alias.asname)
                        continue
                    bound = [owner] if owner else _bound(node)
                    for w in words(node):
                        names[w].update(bound)

        try:
            block(ast.parse(self.tree.text(path)).body, "", "")
        except (SyntaxError, ValueError, RecursionError):
            pass  # its own change is "unplaced"; nothing can import it
        return functions, names, imported

    def of(self, changed: Iterable[tuple[str, str]], here: Iterable[tuple[str, str]] = ()) -> set[str]:
        """``path::function`` for everything that mentions one of the ``(path, name)``; ``here`` are imported names,
        which count in another file only where that file takes them from this one."""
        found, todo, seen = set(), [(p, n, False) for p, n in changed] + [(p, n, True) for p, n in here], set()
        while todo:
            path, name, only_here = todo.pop()
            if (path, name, only_here) in seen or not name:
                continue
            seen.add((path, name, only_here))
            stem = Path(path).stem if Path(path).stem != "__init__" else Path(path).parent.name
            package = path.endswith("/__init__.py")
            files = self.holding[name] if path == "tests/conftest.py" or package and only_here else self.holding[name] & self.holding[stem]
            if package:  # its neighbours take from it without its name
                files = files | {f for f in self.holding[name] if f.startswith(path.removesuffix("__init__.py"))}
            if only_here:
                taken = r"[^\n(]*\b{0}\b|import\s*\([^)]*\b{0}\b".format(re.escape(name))
                source = rf"(?:[\w.]*\b{re.escape(stem)}" + (r"|\.+" if package else "") + ")"
                takes = re.compile(rf"\b{re.escape(stem)}\.{re.escape(name)}\b|from\s+{source}\s+(?:import\s{taken})")
                files = {f for f in files if takes.search(self.tree.text(f))}
            for other in sorted({path} | files):  # what conftest.py defines needs no import
                functions, names, imported = self._of_file(other)
                found |= {f"{other}::{f}" for f in functions.get(name, ())}
                todo += [(other, n, n in imported) for n in names.get(name, ()) if n != name or other != path]
        return found


# --------------------------------------------------------------------------- what reaches it


@dataclass
class Choice:
    chosen: list[str] = field(default_factory=list)  # in the order they were chosen
    not_run: list[str] = field(default_factory=list)  # reach the change, but the time is used up
    may: list[str] = field(default_factory=list)  # may reach it, not run
    no_sign: list[str] = field(default_factory=list)  # the table shows no way from them to the change, not run
    reasons: dict[str, str] = field(default_factory=dict)  # test that may reach it -> why that cannot be ruled out
    seconds: float = 0.0  # of the chosen tests, summed
    wall: float = 0.0  # what ``estimate`` expects their run to take
    why: dict[str, str] = field(default_factory=dict)  # chosen test -> new | reaches | may reach | always (SCANS, run_tests.py)
    unfit: list[str] = field(default_factory=list)  # triggered tests of SCANS that the limit does not hold
    slow: list[str] = field(default_factory=list)  # triggered tests of SCANS over SLOW_S, not chosen by anything else either
    seconds_of: dict[str, float] = field(default_factory=dict)  # test -> its recorded seconds, as the choice counted them
    notes: list[str] = field(default_factory=list)


def function_of(test: str) -> str:
    """``path::Class.test`` of a test id, without its parameters."""
    file, _, rest = test.partition("[")[0].partition("::")
    return f"{file}::{rest.replace('::', '.')}"


def _wide(ch: Changes, table: reach_table.Table, touched: set[str], mentions: Mentions) -> list[str]:
    """Why a change may matter to every test, whatever the table says about it. Each changed function, name and import
    has to lead to something, through the table or through what mentions it; one that leads nowhere is such a reason."""
    why = []
    if setup := sorted(ch.files & {"tests/conftest.py", "pyproject.toml"}):
        why.append(f"{', '.join(setup)} changed, which every test runs under")
    if ch.unplaced:
        why.append(f"a change at import that no function or name holds: {_few(ch.unplaced)}")
    if once := touched & table.once:
        why.append(f"runs or is read once per process, at an import: {_few(once)}")
    known = table.once.union(*table.tests.values(), *table.files.values())
    # what changed, and what mentions it: the same doubt for both
    if unknown := {f for f in (ch.functions | {t for t in touched if "::" in t}) - ch.added - known if not is_test_file(f.partition("::")[0])}:
        why.append(f"no test is recorded to run: {_few(unknown)}")
    nowhere = {f"{p}: {n}" for p, n in ch.names if n != "__doc__" and not is_test_file(p) and not mentions.of([(p, n)])}
    nowhere |= {f"{p}: import {n}" for p, n in ch.imports if not is_test_file(p) and not mentions.of([], [(p, n)])}
    if nowhere:
        why.append(f"nothing mentions what changed: {_few(nowhere)}")
    return why


EVERYONE = "every test may: "


def _few(things: set[str]) -> str:
    return ", ".join(sorted(things)[:3]) + (f" and {len(things) - 3} more" if len(things) > 3 else "")


def candidates(ch: Changes, table: reach_table.Table, tree: Tree, ids: Iterable[str], since: Changes | None = None
               ) -> tuple[dict[str, dict[str, float]], set[str], dict[str, str], list[str]]:
    """(test -> changed thing it reaches -> weight, changed or new tests, test that may reach the change -> why, notes).
    A test in none of them has no sign of the change in the table, and nothing that speaks against the table.
    ``since`` is what changed between the table and the state the change is compared with; None: not known."""
    by_function: dict[str, set[str]] = defaultdict(set)
    for test, reached in table.tests.items():
        by_function[function_of(test)] |= reached

    mentions = Mentions(tree)
    readers = {r.partition(" > ")[0] for r in table.readers if r.partition(" > ")[2] in ch.files | ch.listed}
    read_names = {(r.partition("::")[0], r.rpartition("::")[2].rpartition(".")[2]) for r in readers if not r.endswith("::<module>")}
    mentioned = mentions.of(ch.names | read_names, ch.imports)
    # thing -> weight: what changed itself counts whole, what only mentions a changed name counts half
    things = {f: 0.5 for f in mentioned | readers} | {f: 1.0 for f in ch.functions} | {f: 1.0 for f in ch.files | ch.listed}

    # test functions that name what changed: they call it, replace it or look at it
    named = {(p, f.rpartition("::")[2].rpartition(".")[2]) for f in ch.functions for p in [f.partition("::")[0]]} | ch.names
    naming = {f for f in mentions.of({(p, n) for p, n in named if not is_test_file(p)}) if f.startswith("tests/")}

    everyone = _wide(ch, table, set(things), mentions)
    older: set[str] = set()  # what is no longer as the table saw it
    if since is None:
        everyone.append("the state the table was recorded on is not known here")
    else:
        older = since.functions | since.files | since.listed | mentions.of(since.names, since.imports)
        everyone += [f"since the table: {why}" for why in _wide(since, table, older, mentions)]
    # a file by its path or name; a Python file only when it appeared or left, and then by its whole path
    plain = {p: (p, Path(p).name) for p in ch.files if not p.endswith(".py")} | {p: (p, p) for p in ch.moved if p.endswith(".py")}
    data = any(not f.endswith((".py", ".md")) for f in ch.files)

    reach: dict[str, dict[str, float]] = {}
    own: set[str] = set()
    left: list[tuple[str, set[str] | None]] = []
    keepers = {u for u in table.unsure if not u.startswith("!")}
    # functions that may keep an answer with the change behind it, from whichever test or collected file met the change
    # when the table was recorded
    hiding = set().union(*(reached & keepers for reached in (*table.tests.values(), *table.files.values())
                          if not reached.isdisjoint(things)))
    for test in sorted(ids):
        file, function = test.partition("::")[0], function_of(test)
        if file in ch.new_tests or function in ch.functions:
            own.add(test)
            continue
        reached = table.tests.get(test) or by_function.get(function)
        if reached is None:
            left.append((test, None))
            continue
        reached = reached | table.files.get(file, set()) | {function}
        hit = {t: things[t] for t in reached & things.keys()}
        if file in ch.files:
            hit[file] = 1.0
        if function in naming:
            hit = {t: 2 * w for t, w in hit.items()} | {f"named in {function}": 2.0}
        if hit:
            reach[test] = hit
        else:
            left.append((test, reached))

    may: dict[str, str] = {}
    texts: dict[str, bool] = {}
    for test, reached in left:
        file = test.partition("::")[0]
        if file not in texts:
            text = tree.text(file)
            texts[file] = any(full in text or name in text for full, name in plain.values())
        started = {u[1:] for u in reached or () if u.startswith("!")} - {reach_table.UNKNOWN[1:]}
        if test not in table.tests:
            may[test] = "the table does not know it"
        elif reach_table.UNKNOWN in reached:
            may[test] = "its recording had an error"
        elif started - {"kicad-cli"} or started and data:
            may[test] = f"it starts another process ({', '.join(sorted(started))})"
        elif reached & hiding:
            may[test] = f"an answer may be kept for it by {_few(reached & hiding)}"
        elif reached & older:
            may[test] = f"it reaches what changed since the table: {_few(reached & older)}"
        elif texts[file]:
            may[test] = "its file names a changed file"
        elif everyone:
            may[test] = EVERYONE + everyone[0]
    more = f"; and {len(everyone) - 2} more reasons" if len(everyone) > 2 else ""
    return reach, own, may, [f"every test may reach the change: {'; '.join(everyone[:2])}{more}"] if everyone else []


# --------------------------------------------------------------------------- the tests that read the files themselves

# What triggers a group: a folder ("x/"), a whole path, a suffix ("*.md") or "" for every file.
SRC, TESTS = "src/boardproof/", "tests/"
# What triggers the tests over every registered tool. All of the sources: tool text and schemas are also built from
# constants of modules outside toolsets/.
ALL_TOOLS = (SRC, "tests/tool_cases/")
DOCS = ("docs/", "*.md")
# (triggers, test files or ``file::function`` under tests/). Issue 716: these tests read files or walk over the running
# server, so a table of what a test runs does not tell how much they have to do with a change. The order counts: when the
# time does not hold all, the earlier ones are taken. A new test of this kind is listed here.
SCANS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # first what has failed once although the ticket's own tests passed
    ((TESTS,), ("test_kicad_demos.py::test_no_test_reaches_a_path_in_a_home_directory",)),
    (("docs/wiki/", *ALL_TOOLS), ("test_wiki.py",)),
    (ALL_TOOLS, ("test_object_keys.py::test_every_tool_that_takes_an_object_has_an_example",
                 "test_object_keys.py::test_every_free_entry_names_an_object_of_an_example")),
    ((SRC,), ("test_usage_log.py::test_every_status_word_the_source_assigns_is_on_the_list",)),  # every new status word
    (ALL_TOOLS, ("test_description_gate_wording.py",)),
    ((SRC, TESTS), ("test_ratchets.py::test_tools_that_may_not_write_reach_only_their_frozen_sites",)),
    # every registered tool
    (ALL_TOOLS, ("test_argument_hints.py", "test_unknown_arguments.py", "test_tool_registry.py", "test_server.py",
                 "test_usage_log.py::test_every_registered_tool_produces_one_record",
                 "test_write_guard_tools.py::test_each_writing_tool_refuses_while_the_lock_exists_and_writes_once_it_is_gone",
                 "test_gate_field.py::test_no_tool_output_but_the_gates_says_routed_or_done",
                 "test_usage_log.py::test_tool_descriptions_and_schemas_are_byte_identical_with_the_wrapper",
                 "test_sheet_orient.py::test_descriptions_name_ambiguous_drag_only_with_move_wires_true")),
    ((*DOCS, *ALL_TOOLS), ("test_find_overlaps_pin_text_findings.py::test_the_wording_of_tool_text_skill_and_architecture_is_pinned",)),
    ((".claude/skills/", *ALL_TOOLS), ("test_skill_tool_names.py",)),
    ((*DOCS, *ALL_TOOLS), ("test_docs_tool_counts.py",)),
    # the sources
    ((SRC, *ALL_TOOLS), ("test_write_guard.py",)),
    ((SRC, TESTS), ("test_ratchets.py",)),
    ((SRC,), (
        "test_usage_log.py::test_the_list_scan_notices_a_new_word",
        "test_usage_log.py::test_a_new_word_in_a_conditional_or_a_success_keyword_turns_the_drift_test_red",
        "test_courtyard_outlines.py::test_every_caller_of_the_collision_check_passes_the_board",
        "test_drc_before_after.py::test_only_the_shared_functions_feed_the_comparison",
        "test_drc_before_after.py::test_there_is_one_definition_of_the_limits",
        "test_mechanical_clearance.py::test_no_module_names_one_of_the_two_alone",
        "test_open_links.py::test_no_tool_counts_open_links_without_asking",
        "test_pour_step.py::test_no_registered_tool_forwards_the_test_seams_of_the_pour_step",
        "test_pre_order_check.py::test_only_the_pre_order_check_hands_a_gate_run_over",
        "test_reduced_tables.py::test_every_drc_and_erc_goes_through_the_one_place",
        "test_report_nets.py::test_no_module_beside_the_gate_reads_a_net_with_the_gates_own_token_reader",
        "test_rule_files.py::test_only_refill_and_save_asks_kicad_to_save_a_board",
        "test_rule_files.py::test_the_comparison_only_refills_are_the_frozen_list",
        "test_schematic_one_serialiser.py::test_no_module_uses_kicad_tools_own_to_sexp_text_except_through_parse_string",
        "test_sheet_tree_readers.py::test_no_reader_in_src_globs_for_schematics_or_uses_kicad_tools_tree_walkers",
        "test_subprocess_decoding.py::test_every_subprocess_call_in_src_names_its_decoding",
        "test_output_gate_wording.py",
        "test_rung_backends_under_width.py::test_the_check_has_one_call_site_and_no_backend_copy")),
    # the tests
    ((TESTS,), (
        "test_hermetic_git.py::test_no_test_runs_a_bare_subprocess_git_call",
        "test_krt_required.py::test_no_test_module_decides_a_krt_skip_on_its_own",
        "test_ladder_data_home.py::test_no_test_reads_the_scratch_folder",
        "test_ngspice_required.py::test_no_other_test_module_decides_an_ngspice_skip_itself",
        "test_kicad_demos.py::test_the_exempt_test_data_is_still_there_and_hides_no_other_use",
        "test_verify_board_project_form.py::test_every_project_file_of_the_tests_and_of_kicads_install_has_the_normal_form")),
    ((TESTS, "evals/"), (
        "test_project_types_design_rules.py::test_the_project_files_of_the_repository_are_read_as_written",
        "test_project_types_readers.py::test_every_project_of_the_tests_and_of_kicads_install_is_read_as_before",
        "test_rule_files.py::test_no_project_file_of_the_demos_fixtures_or_evals_is_refused")),
    (("tests/fixtures/issue643_cases/",), ("test_issue643_cases.py::test_every_input_has_its_recorded_bytes",)),
    # the evals
    (("evals/",), (
        "test_rung2_batch.py::test_evals_write_kicad_files_only_through_the_write_layer",
        "test_rung2_batch.py::test_the_evals_ratchet_kills_the_reviews_mutants",
        "test_rung1_own_usbc_asset.py::test_every_stage_and_the_project_hold_the_own_library_and_no_model",
        "test_rung1_own_usbc_asset.py::test_no_file_under_evals_has_the_old_assets_content_or_library_names")),
    # docs, rules, skills and settings
    (DOCS, ("test_docs_layout.py", "test_workflow_docs.py", "test_agent_definitions.py", "test_issue9_followups.py",
            "test_public_docs_links.py", "test_playbook_briefs.py",
            "test_batch_gate_workers.py::test_every_live_doc_invocation_of_the_gate_runs_it_at_workers_4",
            "test_finder_lines_wording.py::test_no_doc_says_a_changed_finder_returns_lines",
            "test_asset_fetch.py::test_no_tracked_doc_calls_easyeda2kicad_optional_or_an_assets_extra")),
    ((".claude/",), ("test_session_settings.py", "test_agent_definitions.py")),
    (("scripts/git-hooks/",), ("test_hook_install.py::test_every_hook_is_stored_executable_in_the_index",)),
    (("*.gitattributes",), ("test_repo_state.py::test_every_no_text_pattern_of_this_repository_is_covered",)),
    # every tracked file
    (("",), ("test_docs_layout.py::test_no_tracked_file_names_an_old_top_level_path",
             "test_retired_stubs.py::test_no_tracked_file_names_a_stub",
             "test_skills_tracked.py", "test_gitignore.py::test_no_tracked_file_is_ignored",
             "test_gitignore.py::test_tracked_but_ignored_allowance_is_still_needed_or_removed",
             "test_agent_definitions.py::test_hand_made_worktrees_are_history_only",
             "test_rung1_own_usbc_asset.py::test_no_file_or_directory_named_for_the_old_asset_exists_outside_scratch")),
)
SLOW_S = 30.0  # a listed test function whose cases sum to more is not taken always (write guard: 365 s of 100 tools)


def _triggers(path: str, trigger: str) -> bool:
    if trigger.startswith("*"):
        return path.endswith(trigger[1:])
    return path.startswith(trigger) if trigger.endswith("/") or not trigger else path == trigger


def scans(paths: Iterable[str], ids: Iterable[str]) -> list[str]:
    """The tests of ``SCANS`` that a change of ``paths`` triggers, in the order of the list, as they are in ``ids``."""
    paths = list(paths)
    by_name: dict[str, list[str]] = defaultdict(list)
    for test in ids:
        by_name[function_of(test)].append(test)
        by_name[test.partition("::")[0]].append(test)
    return list(dict.fromkeys(
        test for triggers, names in SCANS if any(_triggers(p, t) for p in paths for t in triggers)
        for name in names for test in by_name.get(f"tests/{name}", ())))


def too_slow(tests: list[str], seconds: dict[str, float]) -> list[str]:
    """Those of ``tests`` whose test function takes more than ``SLOW_S`` summed over its cases."""
    total: dict[str, float] = defaultdict(float)
    for test in tests:
        total[function_of(test)] += seconds[test]
    return [t for t in tests if total[function_of(t)] > SLOW_S]


def by_function(tests: list[str], seconds: dict[str, float]) -> str:
    """Each test function of ``tests`` by name, with the number of its cases and their summed seconds."""
    found: dict[str, list[float]] = defaultdict(list)
    for test in tests:
        found[test.partition("[")[0]].append(seconds.get(test, 0.0))
    return ", ".join(f"{name} ({len(s)} test{'s' * (len(s) > 1)}, {sum(s):.0f} s)" for name, s in found.items())


# --------------------------------------------------------------------------- the order


def read_seconds(text: str) -> dict[str, float]:
    return {f"{row['file']}::{row['test']}": float(row["seconds"]) for row in csv.DictReader(io.StringIO(text))}


def cost(seconds: dict[str, float], ids: Iterable[str]) -> dict[str, float]:
    """Seconds for each id: its own, else the average of its function, of its file, of all."""
    groups: dict[str, list[float]] = defaultdict(list)
    for test, s in seconds.items():
        for key in (function_of(test), test.partition("::")[0], ""):
            groups[key].append(s)
    average = {k: sum(v) / len(v) for k, v in groups.items()}
    return {t: seconds.get(t) or next((average[k] for k in (function_of(t), t.partition("::")[0], "") if k in average), 1.0)
            for t in ids}


def late_fixtures(files: Iterable[str], fixtures: dict[str, float]) -> float:
    """The longest wait for module fixtures built at the end of a run: the dearest recorded one of ``files``, and no
    less than ``LATE_S`` when one of them has no record."""
    return max((fixtures.get(f, LATE_S) for f in files), default=0.0)


def estimate(tests: int, files: int, summed: float, longest: float, late: float = LATE_S) -> float:
    """The wall seconds of a run of ``tests`` tests from ``files`` files, grouped by file, whose recorded seconds are
    ``summed`` and at most ``longest`` each. The last term is how far the last of the workers can run past their mean
    when each takes the next test as it gets free (the bound of list scheduling); from ``LATE_TESTS`` tests on, ``late``
    (``late_fixtures``) comes on top.

    The estimate is measured for some hundred tests. For a choice of thousands it is an expectation that can miss. It
    is no upper bound; a run that misses it is stopped at
    its limit and is no pass."""
    if not tests:
        return 0.0
    work = summed + TEST_S * tests + FILE_S * files
    late = late if tests >= LATE_TESTS else 0.0
    return START_S + START_FILE_S * files + END_S + work / WORKERS + longest * (WORKERS - 1) / WORKERS + late


def run_order(chosen: list[str], ids: list[str]) -> list[str]:
    """``chosen`` as it has to run: the tests of a file together, so that its module fixtures are built once per
    worker and not again at each change of file; the files by their first chosen test, and within a file in the
    order of ``ids``, the collection."""
    place = {t: n for n, t in enumerate(ids)}
    files: dict[str, list[str]] = {}
    for test in chosen:
        files.setdefault(test.partition("::")[0], []).append(test)
    return [t for tests in files.values() for t in sorted(tests, key=lambda t: place.get(t, len(place)))]


def order(reach: dict[str, dict[str, float]], own: set[str], may: dict[str, str], seconds: dict[str, float],
          limit: float, always: Iterable[str] = (), scans: Iterable[str] = (),
          fixtures: dict[str, float] | None = None) -> Choice:
    """``limit`` is wall time: ``estimate`` of the chosen tests stays within it. A test of ``always`` that fits it
    alone has its time set aside first, and is chosen when any test is chosen or it is in ``reach`` or ``may`` itself.
    A test of ``scans`` is chosen whatever else is: each in turn, if it still fits beside those before it. One of either
    that does not fit is treated like every other test."""
    out = Choice()
    fixtures = fixtures or {}
    files: set[str] = set()
    longest = 0.0
    late = 0.0  # ``late_fixtures`` of ``files``
    count = 0

    def add(test: str) -> None:
        nonlocal longest, count, late
        late = max(late, late_fixtures([test.partition("::")[0]], fixtures))
        out.seconds += seconds[test]
        longest = max(longest, seconds[test])
        count += 1
        files.add(test.partition("::")[0])

    def fits(test: str) -> bool:
        file = test.partition("::")[0]
        return estimate(count + 1, len(files) + (file not in files), out.seconds + seconds[test],
                        max(longest, seconds[test]), max(late, late_fixtures([file], fixtures))) <= limit

    conditional = dict.fromkeys(always)
    fixed: list[str] = []
    for test in dict.fromkeys([*conditional, *scans]):
        if test not in own and fits(test):
            fixed.append(test)
            add(test)
    always = fixed
    asked: set[str] = set()  # those of ``always`` that are in one of the lists to choose from

    def take(test: str, why: str) -> bool:
        if test in always:
            asked.add(test)
            return True
        if not fits(test):
            return False
        out.chosen.append(test)
        out.why[test] = why
        add(test)
        return True

    out.not_run += [t for t in sorted(own, key=lambda t: (seconds[t], t)) if not take(t, "new")]

    many: dict[str, int] = defaultdict(int)
    for hit in reach.values():
        for thing in hit:
            many[thing] += 1
    covered: dict[str, int] = defaultdict(int)
    same: dict[str, int] = defaultdict(int)  # chosen cases of one test function: the next one tells less

    def worth(test: str) -> float:
        gain = sum(w / (many[thing] * (1 + covered[thing])) ** 0.5 for thing, w in reach[test].items())
        return gain * 0.7 ** same[function_of(test)] / (seconds[test] + 0.02)  # so the many tests of a few milliseconds come early

    import heapq

    heap = [(-worth(t), t) for t in reach]
    heapq.heapify(heap)
    while heap:
        old, test = heapq.heappop(heap)
        now = -worth(test)  # it can only have become less since it was put in
        if heap and now > heap[0][0] and now > old:
            heapq.heappush(heap, (now, test))
            continue
        if not take(test, "reaches"):
            out.not_run.append(test)
            continue
        same[function_of(test)] += 1
        for thing in reach[test]:
            covered[thing] += 1

    # a reason of its own first, then what holds for every test
    out.may = [t for t in sorted(may, key=lambda t: (may[t].startswith(EVERYONE), seconds[t], t)) if not take(t, "may reach")]
    if out.chosen or asked or set(always) - conditional.keys():
        out.chosen[:0] = always  # first: a run that is stopped has done them
        out.why |= dict.fromkeys(always, "always")
        out.wall = estimate(count, len(files), out.seconds, longest, late)
    else:
        out.seconds = 0.0
    return out


# --------------------------------------------------------------------------- the whole way


def table_age(root: Path, sha: str) -> str:
    try:
        n = int(_git(root, "rev-list", "--count", f"{sha}..HEAD"))
    except (subprocess.SubprocessError, ValueError):
        return f"recorded on {sha[:9]}, which this clone does not hold: its age is unknown"
    return f"recorded on {sha[:9]}, {n} commit(s) before HEAD"


def choose(root: Path, old: Tree, new: Tree, paths: Iterable[str], ids: Iterable[str] | None, limit: float,
           table_file: Path | None = None, always: Iterable[str] = ()) -> Choice:
    """ValueError when there is no usable table. ``ids`` None takes the tests of the table."""
    try:
        table = reach_table.load((table_file or root / TABLE).read_bytes())
    except OSError as exc:
        raise ValueError(f"no table of what the tests reach: {exc.strerror}") from exc
    ids = sorted(table.tests if ids is None else ids)
    ch = changes(old, new, paths)
    try:
        then = Tree(root, table.sha)
        since = changes(then, old, sorted(then.names | old.names))
    except subprocess.SubprocessError:
        since = None  # a shallow clone, or a table of another repository
    reach, own, may, notes = candidates(ch, table, new, ids, since)
    seconds = cost(read_seconds((root / SECONDS).read_text(encoding="utf-8")), ids)
    always = [t for t in always if t in seconds]
    seconds |= {t: max(seconds[t], ALWAYS_S) for t in always}
    listed = scans(ch.files, ids)
    slow = too_slow(listed, seconds)
    recorded = dict(seconds)
    seconds |= {t: seconds[t] * SCAN_FACTOR for t in listed if t not in slow}
    try:
        fixtures = suite_shards.read_fixtures((root / suite_shards.TIMES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        fixtures = {}  # no record: every file is estimated as one without
    out = order(reach, own, may, seconds, limit, always, [t for t in listed if t not in slow], fixtures)
    chosen = set(out.chosen)
    out.unfit = [t for t in listed if t not in slow and t not in chosen]
    out.slow = [t for t in slow if t not in chosen]
    out.seconds_of = recorded
    out.seconds = sum(recorded[t] for t in out.chosen)  # shown as recorded; ``wall`` holds the factor
    out.no_sign = [t for t in ids if t not in reach and t not in own and t not in may and t not in out.why]
    out.reasons = may
    unknown = sum(t not in table.tests for t in ids)
    out.notes = [f"table: {len(table.tests)} tests, {table_age(root, table.sha)}; {unknown} of the {len(ids)} tests are not in it",
                 f"changed: {len(ch.files)} file(s), {len(ch.functions)} function(s), {len(ch.names)} module-level name(s)", *notes]
    return out


def changed_paths(root: Path, base: str) -> list[str]:
    """Files that differ between ``base`` and the checkout, new ones that git does not ignore included."""
    out = _git(root, "diff", "--name-only", "--no-renames", "-z", base) + _git(root, "ls-files", "-z", "--others", "--exclude-standard")
    return sorted({p for p in out.decode().split("\0") if p})


def report(choice: Choice) -> list[str]:
    def files(tests: list[str]) -> str:
        count: dict[str, int] = defaultdict(int)
        for t in tests:
            count[t.partition("::")[0]] += 1
        first = sorted(count.items(), key=lambda x: (-x[1], x[0]))
        more = f" and {len(first) - 8} more files" if len(first) > 8 else ""
        return ", ".join(f"{Path(f).stem} {n}" for f, n in first[:8]) + more

    kinds = {why: [t for t in choice.chosen if choice.why[t] == why] for why in ("new", "reaches", "may reach", "always")}
    lines = [*choice.notes, f"chosen: {len(choice.chosen)} tests, {choice.seconds:.0f} s summed, about {choice.wall:.0f} s of wall time on {WORKERS} workers"]
    lines += [f"  {why}: {len(tests)} ({files(tests)})" for why, tests in kinds.items() if tests]
    if choice.slow:
        lines.append(f"always: not taken, over {SLOW_S:g} s summed: {by_function(choice.slow, choice.seconds_of)}")
    if choice.unfit:
        lines.append(f"always: not taken, no time within the limit: {by_function(choice.unfit, choice.seconds_of)}")
    lines.append(f"not run, reach the change: {len(choice.not_run)}" + (f" ({files(choice.not_run)})" if choice.not_run else ""))
    lines.append(f"not run, may reach it: {len(choice.may)}" + (f" ({files(choice.may)})" if choice.may else ""))
    lines.append(f"not run, no sign of the change in the table: {len(choice.no_sign)}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--commit", required=True, help="a commit; its difference to its parent is the change")
    ap.add_argument("--limit", type=float, default=LIMIT_S, help=f"wall seconds the chosen tests may take (default {LIMIT_S:g})")
    ap.add_argument("--table", type=Path, help=f"another table than {TABLE}")
    ap.add_argument("--find", nargs="*", default=[], help="say for each test id or part of one where it is in the choice")
    args = ap.parse_args(argv)
    parent = f"{args.commit}^"
    paths = [p for p in _git(ROOT, "diff", "--name-only", "--no-renames", "-z", parent, args.commit).decode().split("\0") if p]
    try:
        choice = choose(ROOT, Tree(ROOT, parent), Tree(ROOT, args.commit), paths, None, args.limit, args.table)
    except ValueError as exc:
        print(f"NO CHOICE: {exc}")
        return 1
    print("\n".join(report(choice)))
    for part in args.find:
        for name, tests in ("chosen", choice.chosen), ("not run, reaches", choice.not_run), ("not run, may reach", choice.may):
            hits = [n for n, t in enumerate(tests, 1) if part in t]
            if hits:
                print(f"{part}: {name}: {len(hits)}, first at place {hits[0]} of {len(tests)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
