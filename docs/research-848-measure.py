"""Measurement of issue 848: the further kinds of verify_board that the pre-order check does not say, on KiCad's demo boards.

Usage: python docs/research-848-measure.py run OUT.jsonl [--demos DIR] [--limit SECONDS]
       python docs/research-848-measure.py one KIND BOARD     (the child of ``run``: one row as JSON)
       python docs/research-848-measure.py sample OUT.jsonl   (totals and the judged sample, from the rows of ``run``)
       python docs/research-848-measure.py vias [--demos DIR] (cut-off areas, and how many have a place for a via)

Each board and kind runs in its own process on a scratch copy, with the reader of ``own_checks.FURTHER``. ``seconds`` is the
reader alone, after the imports.
"""

from __future__ import annotations

import argparse
import importlib
import json
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KINDS = ("ground_copper_path", "cut_off_zone_area", "default_class_power_net", "testpoint_distance", "passive_distance")


def one(kind_name: str, board: Path) -> dict:
    from boardproof import own_checks
    from boardproof import verify_board as gate

    # imported before the clock starts, so that ``seconds`` holds no import
    for module in ("copper_path_check", "default_class_nets", "passive_distance", "testpoint_distance", "zone_islands"):
        importlib.import_module(f"boardproof.{module}")

    [kind] = [k for k in own_checks.FURTHER if k.name == kind_name]
    rows: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        pcb = gate._copy_project(board, Path(tmp))  # noqa: SLF001 - as the worker of verify_board does
        start = time.monotonic()
        own_checks._kind_row(kind, pcb, rows.append)  # noqa: SLF001
        seconds = time.monotonic() - start
    return {**rows[0], "seconds": round(seconds, 2)}


def run(out: Path, demos: Path, limit: float) -> None:
    boards = sorted(demos.rglob("*.kicad_pcb"))
    with out.open("w", encoding="utf-8", newline="\n") as lines:
        for board in boards:
            name = board.relative_to(demos).as_posix()
            for kind in KINDS:
                try:
                    done = subprocess.run([sys.executable, __file__, "one", kind, str(board)],
                                          capture_output=True, text=True, timeout=limit)
                    if done.returncode:
                        row = {"kind": kind, "status": "failed", "reason": done.stderr.strip().splitlines()[-1:]}
                    else:
                        row = json.loads(done.stdout.strip().splitlines()[-1])
                except subprocess.TimeoutExpired:
                    row = {"kind": kind, "status": "timeout", "seconds": limit}
                lines.write(json.dumps({"board": name, **row}) + "\n")
                lines.flush()
                print(name, kind, row["status"], row.get("count"), row.get("seconds"), flush=True)


UNROUTED = "multichannel/multichannel_mixer-unrouted.kicad_pcb"  # a second copy of one design
SEED = 848
SIZE = 20


def judged(row: dict) -> bool:
    """Whether the check judged at least one item of the board. Specific to the run of 848: a ground path board with no finding
    and some unproven rows counts as not judged, because there every row was unproven; rows that passed are not in the output."""
    if row["status"] == "not_read" or str(row.get("reason", "")).startswith("nothing was judged"):
        return False
    # the ground path rows of these boards are all ``incomplete``
    return not (row["kind"] == "ground_copper_path" and not row.get("count") and row.get("unproven"))


def sample(rows: list[dict]) -> list[tuple[str, str]]:
    """(board, finding) of one kind: each board's findings shuffled, then one board after another until ``SIZE``."""
    rng = random.Random(SEED)
    found = sorted((r for r in rows if r.get("count")), key=lambda r: r["board"])
    pools = {r["board"]: rng.sample(r["places"], len(r["places"])) for r in found}
    order = list(pools)
    rng.shuffle(order)
    out: list[tuple[str, str]] = []
    while len(out) < SIZE and any(pools.values()):
        for board in order:
            if pools[board] and len(out) < SIZE:
                out.append((board, pools[board].pop()["where"]))
    return out


def summary(raw: Path) -> dict:
    rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    out = {}
    for kind in KINDS:
        mine = [r for r in rows if r["kind"] == kind and r["board"] != UNROUTED]
        out[kind] = {"boards_judged": sum(map(judged, mine)), "boards_with_findings": sum(1 for r in mine if r.get("count")),
                     "findings": sum(r.get("count", 0) for r in mine), "sample": sample(mine)}
    return out


def vias(demos: Path) -> None:
    from boardproof import zone_islands

    total = with_via = 0
    for board in sorted(demos.rglob("*.kicad_pcb")):
        name = board.relative_to(demos).as_posix()
        result = zone_islands.find_cut_off_zone_areas(board)
        if name == UNROUTED or result.get("status") == "error":
            continue
        areas = result["areas"]
        have = sum(a["proposed_via"] is not None for a in areas)
        total, with_via = total + len(areas), with_via + have
        print(name, len(areas), have, flush=True)
    print("total", total, "with a via place", with_via)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    child = sub.add_parser("one")
    child.add_argument("kind")
    child.add_argument("board", type=Path)
    all_ = sub.add_parser("run")
    all_.add_argument("out", type=Path)
    all_.add_argument("--demos", type=Path, default=Path("/usr/share/kicad/demos"))
    all_.add_argument("--limit", type=float, default=300)
    sampled = sub.add_parser("sample")
    sampled.add_argument("raw", type=Path)
    counted = sub.add_parser("vias")
    counted.add_argument("--demos", type=Path, default=Path("/usr/share/kicad/demos"))
    args = parser.parse_args()
    if args.command == "one":
        print(json.dumps(one(args.kind, args.board)))
    elif args.command == "sample":
        print(json.dumps(summary(args.raw), indent=1))
    elif args.command == "vias":
        vias(args.demos)
    else:
        run(args.out, args.demos, args.limit)


if __name__ == "__main__":
    main()
