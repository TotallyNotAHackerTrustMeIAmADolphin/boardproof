"""The full suite shared between containers: the parts, a shard's result, one verdict (issue 674).

``scripts/batch_gate.py`` uses this module for ``--shard k/n`` and ``--combine``; it starts nothing itself.

- ``plan`` divides the collected test ids into ``n`` parts. It depends only on the ids and on the committed
  ``TIMES`` table, so every shard of one sha computes the same parts.
- ``render`` writes a shard's result as a text that fits into one issue comment, ``read_results`` reads
  such texts back.
- ``combine`` gives the verdict. It does not trust ``plan``: it counts, for every test the checkout collects,
  the shards that ran it. GREEN needs exactly one for each test. Whatever is missing, double, unreadable or
  from another tree is INCOMPLETE.

The checksum and the digest find damage (a cut or edited comment), not a forged result.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

TIMES = Path("evals/suite_times/seconds_per_file.tsv")  # relative to the tree's root
VERSION = 1
MAX_LISTED = 50  # failures and reasons written into a result: a comment holds 65536 characters
FENCE = "```boardproof-shard"

Part = list[str]


_HOME = re.compile(r"(?:[A-Za-z]:)?[\\/](?:home|Users|root)[\\/][^\s;,)]*")  # refused by scripts/issues.py


def file_of(test_id: str) -> str:
    return test_id.split("::", 1)[0]


def parse_shard(text: str) -> tuple[int, int]:
    """``k/n`` with 1 <= k <= n; ValueError otherwise."""
    m = re.fullmatch(r"([1-9]\d{0,2})/([1-9]\d{0,2})", text)
    if not m or int(m[1]) > int(m[2]):
        raise ValueError(f"not a shard k/n with 1 <= k <= n: {text}")
    return int(m[1]), int(m[2])


# --------------------------------------------------------------------------- the parts


def read_times(text: str) -> dict[str, tuple[int, float]]:
    """file -> (tests, seconds) from the table's lines ``file<TAB>tests<TAB>seconds``; ValueError if it is not one."""
    times = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        file, tests, seconds = line.split("\t")
        times[file] = int(tests), float(seconds)
        if times[file][0] < 1 or not 0 <= times[file][1] < math.inf:
            raise ValueError(f"no usable time: {line}")
    if not times:
        raise ValueError("the table holds no file")
    return times


def plan(ids: Iterable[str], times: dict[str, tuple[int, float]], n: int) -> list[Part]:
    """``n`` parts of about equal seconds. A test costs the average of its file, in a file without a time the
    average of all. A file stays whole, so its module fixtures are built in one shard only; only a file that
    costs more than a shard's fair share is cut, into runs of neighbouring tests."""
    average = math.fsum(s for _, s in times.values()) / sum(t for t, _ in times.values())
    files = defaultdict(list)
    for i in sorted(ids):
        files[file_of(i)].append(i)
    each = {f: times[f][1] / times[f][0] if f in times else average for f in files}
    fair = math.fsum(each[f] * len(tests) for f, tests in files.items()) / n
    units = []
    for f, tests in files.items():
        cost = each[f] * len(tests)
        size = math.ceil(len(tests) / math.ceil(cost / fair)) if cost > fair else len(tests)
        units += [(each[f] * len(piece), piece) for piece in
                  (tests[a:a + size] for a in range(0, len(tests), size))]
    parts, load = [[] for _ in range(n)], [0.0] * n
    for cost, piece in sorted(units, key=lambda u: (-u[0], u[1])):
        k = min(range(n), key=lambda k: (load[k], len(parts[k]), k))
        parts[k] += piece
        load[k] += cost
    return [sorted(p) for p in parts]


# --------------------------------------------------------------------------- what a shard ran


def digest(ids: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def read_test_times(texts: Iterable[str]) -> dict[str, float]:
    """test id -> seconds of the tests with a START and an END line (``tests/_test_times.py``)."""
    ran: dict[str, float] = {}
    for text in texts:
        started: dict[str, datetime] = {}
        for line in text.splitlines():
            stamp, _, rest = line.partition(" ")
            event, _, test_id = rest.partition(" ")
            try:
                at = datetime.fromisoformat(stamp)
            except ValueError:
                continue  # a torn line: its test counts as not run
            if event == "START":
                started[test_id] = at
            elif event == "END" and test_id in started:
                ran[test_id] = ran.get(test_id, 0.0) + (at - started.pop(test_id)).total_seconds()
    return ran


def to_ranges(numbers: Iterable[int]) -> str:
    out: list[list[int]] = []
    for i in sorted(numbers):
        if out and i == out[-1][1] + 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return ",".join(f"{a}-{b}" for a, b in out)


def from_ranges(text: str, total: int) -> list[int]:
    """The numbers of ``to_ranges``; ValueError for anything it would not write for a list of ``total`` tests."""
    numbers: list[int] = []
    for item in text.split(",") if text else []:
        m = re.fullmatch(r"(\d{1,9})-(\d{1,9})", item)
        if not m or not int(m[1]) <= int(m[2]) < total:
            raise ValueError(f"not a range of test numbers: {item[:40]}")
        numbers += range(int(m[1]), int(m[2]) + 1)
    if to_ranges(set(numbers)) != text:
        raise ValueError("the test numbers are not in order or not unique")
    return numbers


# --------------------------------------------------------------------------- the result as text


def result(*, sha: str, shard: tuple[int, int], clean: bool, ids: Part, ran: dict[str, float], failed: Part,
           skips: Counter, summary: str, seconds: float, reasons: list[str]) -> dict:
    """The record of one shard. ``ids`` is everything the shard collected, ``ran`` what it ran."""
    files: dict[str, list] = {}
    for i, s in ran.items():
        row = files.setdefault(file_of(i), [0, 0.0])
        row[0] += 1
        row[1] += s
    return {
        "version": VERSION, "sha": sha, "shard": list(shard), "clean": clean,
        "collected": len(ids), "collection": digest(ids),
        "ran": to_ranges(n for n, i in enumerate(sorted(ids)) if i in ran),
        "failed": failed[:MAX_LISTED], "skips": [[f, r, n] for (f, r), n in sorted(skips.items())],
        "summary": summary, "seconds": round(seconds), "reasons": [_HOME.sub("<path>", r)[:300] for r in reasons[:MAX_LISTED]],
        "files": [[f, n, round(s, 1)] for f, (n, s) in sorted(files.items())],
    }


def _checksum(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def render(res: dict) -> str:
    """The comment: two lines for a reader, then the record as one line of JSON with its checksum."""
    k, n = res["shard"]
    verdict = "RED" if res["reasons"] else "GREEN"
    payload = json.dumps(res, separators=(",", ":"))  # ASCII, no line break
    return (f"Shard {k}/{n} of the full suite on `{res['sha']}`: {verdict}\n\n"
            f"{res['summary']}; {len(res['files'])} files, {res['seconds']} s. This is not the verdict of the suite.\n\n"
            f"{FENCE}\n{_checksum(payload)}\n{payload}\n```\n")


_BLOCK = re.compile(rf"^{FENCE}[ \t]*\n([0-9a-f]{{16}})\n(.*)\n```[ \t]*$", re.M)
_TYPES = {"version": int, "sha": str, "shard": list, "clean": bool, "collected": int, "collection": str, "ran": str,
          "failed": list, "skips": list, "summary": str, "seconds": int, "reasons": list, "files": list}


def _check(res: dict) -> None:
    """ValueError unless ``res`` has the form ``result`` writes."""
    if not isinstance(res, dict) or res.get("version") != VERSION:
        raise ValueError("another version or no record")
    if set(res) != set(_TYPES) or any(type(res[k]) is not t for k, t in _TYPES.items()):
        raise ValueError("a field is missing, unknown or of another type")
    if any(type(k) is not int for k in res["shard"]):
        raise ValueError("a shard number that is no number")
    parse_shard("/".join(map(str, res["shard"])))
    from_ranges(res["ran"], res["collected"])
    if any(type(i) is not str for i in res["failed"] + res["reasons"]):
        raise ValueError("a failure or a reason that is no text")
    if any(type(f) is not str or type(r) is not str or type(n) is not int or n < 1 for f, r, n in res["skips"]):
        raise ValueError("a skip without a file, a reason or a count")


def read_results(text: str) -> tuple[list[dict], list[str]]:
    """(records, problems) of all result blocks in ``text``; other text round them is ignored."""
    text = text.replace("\r\n", "\n")
    found, problems = [], []
    blocks = _BLOCK.findall(text)
    if len(blocks) != text.count(FENCE):
        problems.append(f"{text.count(FENCE)} result blocks begin, {len(blocks)} are whole")
    for checksum, payload in blocks:
        try:
            if _checksum(payload) != checksum:
                raise ValueError("the checksum does not fit")
            res = json.loads(payload)
            _check(res)
        except (ValueError, TypeError, RecursionError) as exc:
            problems.append(f"an unreadable result: {exc}")
        else:
            found.append(res)
    return found, problems


# --------------------------------------------------------------------------- the verdict


def _some(items: list[str]) -> str:
    return ", ".join(items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")


def combine(results: list[dict], ids: Part, sha: str, known_red: Iterable[str],
            skip_faults: Callable[[Counter], list[str]]) -> tuple[list[str], list[str]]:
    """(why the run is incomplete, why it is red); GREEN is both empty. ``ids`` and ``sha`` come from the
    checkout that asks, never from a result. ``skip_faults`` judges the skips of all shards together."""
    missing, red = [], []
    counts = sorted({r["shard"][1] for r in results})
    if not results:
        missing.append("no shard result")
    if len(counts) > 1:
        missing.append(f"results of runs with different numbers of shards ({', '.join(map(str, counts))})")
    for n in counts:
        seen = Counter(r["shard"][0] for r in results if r["shard"][1] == n)
        absent = [f"{k}/{n}" for k in range(1, n + 1) if not seen[k]]
        if absent:
            missing.append(f"{len(absent)} shard(s) missing: {_some(absent)}")
        missing += [f"shard {k}/{n} has {c} results" for k, c in sorted(seen.items()) if c > 1]

    ids, collection, times_run, skips = sorted(ids), digest(ids), Counter(), Counter()
    if not ids or len(set(ids)) != len(ids):
        missing.append("this checkout collects no tests, or one id twice")
    for r in results:
        name = "shard {}/{}".format(*r["shard"])
        if r["sha"] != sha:
            missing.append(f"{name} ran on {r['sha'][:12]}, not on {sha[:12]}")
        elif r["collection"] != collection or r["collected"] != len(ids):
            missing.append(f"{name} collected another list of tests ({r['collected']}, here {len(ids)})")
        else:
            times_run.update(from_ranges(r["ran"], len(ids)))
        if not r["clean"]:
            missing.append(f"{name} ran on a tree that was not clean")
        red += [f"{name}: {reason}" for reason in r["reasons"]]
        new = sorted(set(r["failed"]) - set(known_red))
        if new and not r["reasons"]:
            red.append(f"{name}: failures that are not known: {_some(new)}")
        for file, reason, n in r["skips"]:
            skips[file, reason] += n
    never = [i for n, i in enumerate(ids) if not times_run[n]]
    twice = [i for n, i in enumerate(ids) if times_run[n] > 1]
    if never:
        missing.append(f"{len(never)} test(s) ran in no shard: {_some(never)}")
    if twice:
        missing.append(f"{len(twice)} test(s) ran in more than one shard: {_some(twice)}")
    red += skip_faults(skips)
    return missing, red
