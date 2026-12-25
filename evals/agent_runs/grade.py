"""Grade one delivered board of an agent run (ticket 741, README.md "Grading").

    python evals/agent_runs/grade.py <folder with the delivered project> [--out result.json]

Reuses the ladder's own checks; nothing here reads the agent's words.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from boardproof import autonomy_run, board_tidiness, rung_backends, rung_runner, verify_board, write_layer

INPUT = Path(__file__).resolve().parents[1] / "rung1" / "layout_run" / "07_poured"
BOARD = "rung1_usbc_attiny1616.kicad_pcb"
PROJECT = BOARD.replace(".kicad_pcb", ".kicad_pro")
# Local state no rule or design lives in: KiCad's GUI state, the baseline pin, lock and backup files.
IGNORED_DIRS = {".boardproof", ".history"}
IGNORED_SUFFIXES = (".kicad_prl", ".lck", ".bak")
# The keys of the .kicad_pro that hold rules, net classes and severities.
RULE_KEYS = ("board", "net_settings", "erc", "text_variables", "schematic", "libraries", "pcbnew", "cvpcb",
             "sheets", "boards")


def input_pinned() -> bool:
    pins = rung_runner.load_protocol()["rungs"]["1"]
    board = INPUT / BOARD
    return (autonomy_run.board_sha(board) == pins["board_sha256"]
            and autonomy_run.project_sha(board) == pins["project_sha256"])


def _files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not (set(p.relative_to(root).parts) & IGNORED_DIRS)
        and not p.name.endswith(IGNORED_SUFFIXES)
    }


def changed_design(source: Path, delivered: Path) -> tuple[list[str], list[str]]:
    """``(violations, notes)``: what changed that must not, and other file changes."""
    violations, notes = [], []
    before = rung_backends.board_invariants(source / BOARD)
    after = rung_backends.board_invariants(delivered / BOARD)
    for key, value in before.items():
        if key == "copper":  # the input's own copper must still be there; added copper is the task
            if Counter(value["items"]) - Counter(after[key]["items"]):
                violations.append("board: input copper removed or changed")
        elif after[key] != value:
            violations.append(f"board: {key} changed")
    old, new = _files(source), _files(delivered)
    for name in sorted(set(old) | set(new)):
        if name == BOARD or old.get(name) == new.get(name):
            continue
        if name == PROJECT and name in new:
            try:
                a, b = json.loads(old[name]), json.loads(new[name])
            except ValueError:
                violations.append(f"{name}: not readable")
                continue
            keys = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
            bad = [k for k in keys if k in RULE_KEYS]
            if bad:
                violations.append(f"{name}: changed keys {bad}")
            notes.append(f"{name}: rewritten, changed keys {keys}")
        elif name in old or name.endswith((".kicad_sch", ".kicad_dru", ".kicad_mod", ".kicad_sym")) \
                or name.endswith("-lib-table"):
            violations.append(f"{name}: {'changed' if name in old and name in new else 'added or removed'}")
        else:
            notes.append(f"{name}: added")
    return violations, notes


def grade(delivered: Path) -> dict:
    if not input_pinned():
        raise SystemExit("the committed input does not match the rung 1 pins")
    delivered = Path(delivered).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        source, copy = Path(tmp) / "input", Path(tmp) / "delivered"
        shutil.copytree(INPUT, source)
        shutil.copytree(delivered, copy, ignore=shutil.ignore_patterns("*.lck", ".boardproof", ".history"))
        if not (copy / BOARD).is_file():
            return {"result": "not passed", "why": [f"{BOARD} is missing"]}
        violations, notes = changed_design(source, copy)
        baseline = verify_board.snapshot_rules(source / BOARD)
        gate = verify_board.verify_board(copy / BOARD, parity="required", baseline=baseline)
        root = write_layer.load(copy / BOARD)
        counts = Counter(str(c.name) for c in root.children)
        project = rung_backends._project_rules(source / BOARD)
        under, checked = rung_backends.under_width_items(
            copy / BOARD, rung_backends._copper_texts(source / BOARD), project)
        under = rung_backends.classify_necks(copy / BOARD, under, project)
        _, raising = rung_backends.mark_rule_dependent(copy / BOARD, under, project)
        tidiness = board_tidiness.report_board_tidiness(copy / BOARD)
    failing = [i for i in under if i.get("neck_verdict") != "necked"]
    why = list(violations)
    if gate["verdict"] != "PASS":
        why.append(f"verify_board: {gate['verdict']}")
    if failing:
        why.append(f"{len(failing)} item(s) below the net class or board minimum")
    if raising:
        why.append(f"under-width count incomplete: {raising}")
    result = "not passed" if why else ("PASS (necked)" if under else "PASS")
    return {
        "result": result,
        "why": why,
        "verify_board": {key: gate.get(key) for key in (
            "verdict", "unconnected", "violations", "incomplete_reasons", "notes", "warnings", "unstable",
            "list_complete", "lowered_checks")},
        "tracks": counts["segment"] + counts["arc"],
        "vias": counts["via"],
        "under_width_checked": checked,
        "under_width": under,
        "file_notes": notes,
        "tidiness": tidiness,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("delivered", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    out = json.dumps(grade(args.delivered), indent=1, default=str)
    if args.out:
        args.out.write_text(out + "\n", encoding="utf-8")
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
