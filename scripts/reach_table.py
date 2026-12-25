"""The table of what each test reaches (issue 676): from the shards of a recorded run to one file.

    python scripts/issues.py show <issue> | python scripts/reach_table.py --join - --out <file>

``scripts/batch_gate.py --shard k/n --record`` writes, beside the shard's result, the part of the table that its
tests filled (``tests/_reach.py`` watches them), cut into texts that fit into one issue comment each. ``--join``
reads the texts of all shards back and writes the whole table. It writes nothing and exits 1 unless every piece
of every shard is there once, undamaged and from one sha: a table with a hole would call tests unaffected that
nobody looked at. A second, identical copy of a piece does no harm.

The table (``Table``) holds for each test the functions (``path::qualname``) and the files it reached, for each
test file what its collection reached, which function reads which file, and what ran while a module was imported (``once``). It is stored as xz-compressed JSON:
per test file the entries most of its tests share, and per distinct set of a test the difference to them.
"""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import json
import lzma
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path
from typing import Iterable

VERSION = 1
FENCE = "```boardproof-reach"
UNKNOWN = "!unknown"  # tests/_reach.py puts it where its own recording failed
LIMITS = ("!an answer kept in an object that outlives a test, or in a cache made inside a function",
          "!a file only asked for its existence")  # nothing marks a test for these
_ADDS = {"setdefault", "update", "add", "append", "extend", "insert"}
PIECE = 57000  # characters of the record in one comment, which holds 65536


@dataclass
class Table:
    sha: str = ""
    tests: dict[str, set[str]] = field(default_factory=dict)  # test id -> what it reached
    files: dict[str, set[str]] = field(default_factory=dict)  # test file -> what its collection reached
    readers: set[str] = field(default_factory=set)  # "function > file it opened"
    once: set[str] = field(default_factory=set)  # reached while a module was imported: a test without it may depend on it
    unsure: set[str] = field(default_factory=set)  # what no single test can be marked for: functions that may keep answers, "!general limit"

    def add(self, tests: dict[str, Iterable[str]], files: dict[str, Iterable[str]], readers: Iterable[str],
            once: Iterable[str], unsure: Iterable[str]) -> None:
        for mine, more in (self.tests, tests), (self.files, files):
            for name, reached in more.items():
                mine.setdefault(name, set()).update(reached)
        self.readers.update(readers)
        self.once.update(once)
        self.unsure.update(unsure)

    def unknown(self) -> list[str]:
        """The tests and files whose recording had an error: what they reach is not known."""
        return sorted(name for part in (self.tests, self.files) for name, reached in part.items() if UNKNOWN in reached)


def keepers(root: Path) -> set[str]:
    """``path::function`` of the functions in ``src/``, ``scripts/`` and ``tests/`` that write into a variable of their
    module, so may keep an answer there for a later test: ``X[k] = v``, a method of ``_ADDS`` on ``X``, ``global X``.
    Not seen: ``X[a][b] = v``, ``X[a].append(v)``, ``X.attribute = v`` and other methods."""
    found: set[str] = set()

    def scan(path: str, node: ast.AST, prefix: str, module: set[str]) -> None:
        for sub in ast.iter_child_nodes(node):
            if isinstance(sub, ast.ClassDef):
                scan(path, sub, f"{prefix}{sub.name}.", module)
            elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inside = list(ast.walk(sub))
                mine = {n.arg for n in inside if isinstance(n, ast.arg)} | {
                    n.id for n in inside if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                written = {n.value.id for n in inside if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name)}
                written |= {n.func.value.id for n in inside if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                            and n.func.attr in _ADDS and isinstance(n.func.value, ast.Name)}
                if written & module - mine or any(isinstance(n, ast.Global) for n in inside):
                    found.add(f"{path}::{prefix}{sub.name}")
            else:
                scan(path, sub, prefix, module)

    for folder in ("src", "scripts", "tests"):
        for file in sorted((root / folder).rglob("*.py")):
            tree = ast.parse(file.read_bytes())
            names = {n.id for s in tree.body if not isinstance(s, (ast.FunctionDef, ast.ClassDef)) for n in ast.walk(s)
                     if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            scan(file.relative_to(root).as_posix(), tree, "", names)
    return found


def read_records(texts: Iterable[str], sha: str) -> tuple[Table, list[str]]:
    """(the table of one shard, what went wrong) from the files ``tests/_reach.py`` wrote."""
    table, problems = Table(sha), []
    for text in texts:
        try:
            record = json.loads(text)
            table.add(record["tests"], record["files"], record["readers"], record["once"], LIMITS)
            problems += record["errors"]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            problems.append(f"an unreadable record: {type(exc).__name__}")
    return table, sorted(set(problems))


# --------------------------------------------------------------------------- the stored form


def _gaps(numbers: Iterable[int]) -> list[int]:
    numbers = sorted(numbers)
    return [b - a for a, b in zip([0, *numbers], numbers, strict=False)]


def dump(table: Table) -> bytes:
    count = Counter(u for reached in (*table.tests.values(), *table.files.values(), table.once) for u in reached)
    units = sorted(count)
    number = {u: n for n, u in enumerate(units)}
    groups: dict[str, list[str]] = defaultdict(list)
    for test in sorted(table.tests):
        groups[test.split("::", 1)[0]].append(test)
    stored = {}
    for file, tests in groups.items():
        shared = Counter(u for t in tests for u in table.tests[t])
        base = {u for u, n in shared.items() if 2 * n > len(tests)}
        sets: dict[tuple, int] = {}
        names = {t.split("::", 1)[1]: sets.setdefault(tuple(_gaps(number[u] for u in table.tests[t] ^ base)), len(sets))
                 for t in tests}
        stored[file] = [_gaps(number[u] for u in base), list(sets), names]
    text = json.dumps({"version": VERSION, "sha": table.sha, "units": units, "tests": stored,
                       "files": {f: _gaps(number[u] for u in r) for f, r in sorted(table.files.items())},
                       "once": _gaps(number[u] for u in table.once), "readers": sorted(table.readers), "unsure": sorted(table.unsure)}, separators=(",", ":"))
    return lzma.compress(text.encode(), preset=9 | lzma.PRESET_EXTREME)


def load(data: bytes) -> Table:
    """The table of ``dump``; ValueError for anything else."""
    try:
        stored = json.loads(lzma.decompress(data))
        if stored["version"] != VERSION:
            raise ValueError("another version")
        units = stored["units"]

        def names(gaps: list[int]) -> set[str]:
            return {units[n] for n in accumulate(gaps)}

        table = Table(stored["sha"], files={f: names(r) for f, r in stored["files"].items()}, readers=set(stored["readers"]),
                      once=names(stored["once"]), unsure=set(stored["unsure"]))
        for file, (base, sets, tests) in stored["tests"].items():
            whole = names(base)
            reached = [whole ^ names(s) for s in sets]
            table.tests.update({f"{file}::{t}": reached[n] for t, n in tests.items()})
        return table
    except (lzma.LZMAError, KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"no table of what the tests reach: {type(exc).__name__}: {exc}") from exc


# --------------------------------------------------------------------------- the way through the comments


def render(data: bytes, shard: tuple[int, int], sha: str) -> list[str]:
    """One text per comment. Each names the shard, the sha, its place and the digest of the whole part."""
    text = base64.b64encode(data).decode()
    pieces = [text[a:a + PIECE] for a in range(0, len(text), PIECE)]
    digest = hashlib.sha256(data).hexdigest()
    k, n = shard
    return [f"What the tests of shard {k}/{n} reach on `{sha}`, piece {i} of {len(pieces)} (`scripts/reach_table.py`).\n\n"
            f"{FENCE} {k}/{n} {i}/{len(pieces)} {sha} {digest}\n{piece}\n```\n" for i, piece in enumerate(pieces, 1)]


_BLOCK = re.compile(rf"^{FENCE} (\d+)/(\d+) (\d+)/(\d+) ([0-9a-f]{{40}}) ([0-9a-f]{{64}})[ \t]*\n([A-Za-z0-9+/=]+)\n```[ \t]*$", re.M)


def join(text: str) -> tuple[Table | None, list[str]]:
    """(the whole table, []) from the comments of all shards, or (None, why not)."""
    text = text.replace("\r\n", "\n")
    blocks = _BLOCK.findall(text)
    problems = []
    if len(blocks) != text.count(FENCE):
        problems.append(f"{text.count(FENCE)} pieces begin, {len(blocks)} are whole")
    if not blocks:
        return None, [*problems, "no piece of a table"]
    heads = {(int(n), sha) for _, n, _, _, sha, _, _ in blocks}
    if len(heads) > 1:
        return None, [*problems, "pieces of different runs (another sha or another number of shards)"]
    n, sha = heads.pop()
    table = Table(sha)
    for k in range(1, n + 1):
        mine = {b[2:4] + b[5:] for b in blocks if int(b[0]) == k}  # (piece, of, digest, text)
        ordered = [p[3] for p in sorted(mine, key=lambda p: int(p[0]))]
        try:
            data = base64.b64decode("".join(ordered), validate=True)
            if {p[2] for p in mine} != {hashlib.sha256(data).hexdigest()}:
                raise ValueError("a piece is missing, damaged or from another run")
            part = load(data)
            table.add(part.tests, part.files, part.readers, part.once, part.unsure)
        except ValueError as exc:
            problems.append(f"shard {k}/{n}: {exc if mine else 'missing'}")
    return (None if problems else table), problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--join", nargs="+", metavar="FILE", required=True, help="texts with the shards' comments, - for stdin")
    ap.add_argument("--out", type=Path, required=True, help="the file the whole table is written to")
    args = ap.parse_args(argv)
    texts = [sys.stdin.read() if f == "-" else Path(f).read_text(encoding="utf-8") for f in args.join]
    table, problems = join("\n".join(texts))
    if table is None:
        print(f"NOT WRITTEN: {'; '.join(problems)}")
        return 1
    data = dump(table)
    args.out.write_bytes(data)
    print(f"{args.out}: {len(table.tests)} tests of {len(table.files)} files on {table.sha}, {len(data) / 1000:.0f} KB")
    if unknown := table.unknown():
        print(f"unknown, with an error in the recording, so what they reach is unknown: {len(unknown)} ({', '.join(unknown[:5])})")
    keepers = sorted(u for u in table.unsure if not u.startswith("!"))
    print(f"not sure for any test: {len(keepers)} function(s) that may keep answers in a variable of their module, and "
          + "; ".join(sorted(u[1:] for u in table.unsure if u.startswith("!"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
