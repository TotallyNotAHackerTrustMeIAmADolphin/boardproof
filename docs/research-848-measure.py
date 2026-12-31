"""Measurement of issue 848: the further kinds of verify_board that the pre-order check does not say, on KiCad's demo boards.

Usage: python docs/research-848-measure.py run OUT.jsonl [--demos DIR] [--limit SECONDS]
       python docs/research-848-measure.py one KIND BOARD     (the child of ``run``: one row as JSON)

Each board and kind runs in its own process on a scratch copy, with the reader of ``own_checks.FURTHER``. ``seconds`` is the
reader alone, after the imports.
"""

from __future__ import annotations

import argparse
import importlib
import json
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
    args = parser.parse_args()
    if args.command == "one":
        print(json.dumps(one(args.kind, args.board)))
    else:
        run(args.out, args.demos, args.limit)


if __name__ == "__main__":
    main()
