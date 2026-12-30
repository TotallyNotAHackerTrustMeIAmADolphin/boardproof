"""The two verdicts of issue 814: python count.py <out folder of a run> x 8

A run's folder holds meta.json and check.json as run.py published them. Every run of one group is paired with
every run of the other (16 pairs). `mistakes`: the run with fewer failed checks wins the pair. `trouble`: a run without
a failed check beats a run with one, whatever they cost (a run that gives up early is cheap); between two of the
same kind the lower cost wins, and a run cut off at the time limit without a cost is the
dearest of its kind. A group is better on a figure when it wins at least BAR of the 16 pairs; a tie
counts for neither, and so does a pair that a missing cost figure leaves open. `runs` is the table of what each
run did. The count refuses a set of runs that is not four and four of one kit, server, project and time limit.
"""

from __future__ import annotations

import json
import sys
from itertools import combinations
from pathlib import Path

BAR = 13
COLUMNS = ("wall_seconds", "minutes", "cost_usd", "tokens_in", "tokens_out", "calls", "failed_calls", "trouble", "timed_out", "flagged")
SAME = ("task", "kit_commit", "server_commit", "given_sha256", "model", "effort", "limit_s")


def chance(bar: int = BAR) -> tuple[int, int]:
    """Without a difference and without ties: in how many of the ways to split eight ranked runs into two
    groups of four does one named group win at least `bar` pairs."""
    ways = list(combinations(range(8), 4))
    reach = sum(sum(mine < other for mine in group for other in set(range(8)) - set(group)) >= bar for group in ways)
    return reach, len(ways)


def verdict(a: list, b: list, beats=lambda x, y: x < y) -> dict:
    """Of two lists of four results; `beats(x, y)`: x wins the pair against y."""
    wins_a, wins_b = sum(beats(x, y) for x in a for y in b), sum(beats(y, x) for x in a for y in b)
    better = "B" if wins_b >= BAR else "A" if wins_a >= BAR else "no difference shown"
    return {"A": a, "B": b, "pairs_A": wins_a, "pairs_B": wins_b, "open_or_tied": 16 - wins_a - wins_b, "better": better}


def less_trouble(x: tuple, y: tuple) -> bool:
    """(had a failed check, cost): a clean run first, then the cheaper one; an unknown cost decides nothing."""
    if x[0] != y[0]:
        return not x[0]
    return x[1] is not None and y[1] is not None and x[1] < y[1]


def cost(meta: dict) -> float | None:
    """A run cut off at the time limit reports no cost and counts as the dearest of its kind."""
    spent = meta.get("cost_usd")
    return float("inf") if spent is None and meta.get("timed_out") else spent


def count(folders: list[Path]) -> dict:
    runs = []
    for folder in folders:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        if meta["trial"]:
            raise ValueError(f"{folder}: a trial does not count")
        if not meta.get("checked"):
            raise ValueError(f"{folder}: not checked")
        check = json.loads((folder / "check.json").read_text(encoding="utf-8"))
        runs.append((meta, check))
    names = sorted(f"{meta['group']}{meta['n']}" for meta, _ in runs)
    if names != [f"{group}{n}" for group in "AB" for n in range(1, 5)]:
        raise ValueError(f"not the runs A1 to A4 and B1 to B4: {names}")
    for key in SAME:
        if len({meta[key] for meta, _ in runs}) != 1:
            raise ValueError(f"the runs differ in {key}")
    def of(group: str, figure) -> list:
        return [figure(meta, check) for meta, check in sorted(runs, key=lambda r: r[0]["n"]) if meta["group"] == group]

    out = {"mistakes": verdict(*(of(g, lambda meta, check: len(check["mistakes"])) for g in "AB")),
           "trouble": verdict(*(of(g, lambda meta, check: [bool(check["mistakes"]), cost(meta)]) for g in "AB"),
                              beats=less_trouble)}
    out["runs"] = {f"{meta['group']}{meta['n']}": {"failed_checks": sorted(check["mistakes"]), "said_done":
                   check["figures"].get("said_done"), **{key: meta.get(key) for key in COLUMNS}}
                   for meta, check in sorted(runs, key=lambda r: (r[0]["group"], r[0]["n"]))}
    for row in (out["trouble"]["A"] + out["trouble"]["B"]):
        if row[1] == float("inf"):  # no number of standard JSON
            row[1] = "cut off"
    out["chance"] = "one named group, no difference: %d of %d" % chance()
    return out


if __name__ == "__main__":
    print(json.dumps(count([Path(p) for p in sys.argv[1:]]), indent=2))
