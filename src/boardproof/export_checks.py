"""The checks before an order, run on the files an export has just written, under a time limit (issue 810).

They are those of ``run_pre_order_check``, without a second export. They run in a child process (``python -m
boardproof.export_checks <folder>``), so that at the limit they end together with KiCad. The child writes every finished check
to a file, so what finished is kept. The project and the order files are only read.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import _cancellable_child, owner_report

LIMIT_S = 300  # about five minutes: three times what the checks took on KiCad's video demo (93 s, 4 cores)


@dataclass
class Checked:
    """What the checks said. ``stopped`` None: all of them ran; else why they did not finish."""

    verdict: str | None = None
    entries: list[str] = field(default_factory=list)  # what stands against an order
    small_or_to_judge: list[str] = field(default_factory=list)
    not_known: list[str] = field(default_factory=list)
    told: list[list] = field(default_factory=list)  # [kind, sentence, sentence in full], for the report
    not_checked: list[str] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)  # names for the owner
    unfinished: list[str] = field(default_factory=list)
    stopped: str | None = None


def _worker_command() -> list[str]:
    """The one place the child process is named (tests replace it)."""
    return [sys.executable, "-P", "-X", "utf8", "-m", "boardproof.export_checks"]


def _title(name: str) -> str:
    return "Main board check" if name == "board_gate" else owner_report._ITEMS.get(name, (name, None))[0]


def run(pcb_path: str | Path, output_dir: str | Path, exported: dict[str, Any], *, manufacturer: str,
        schematic_path: str | Path | None, limit_s: float | None = None) -> Checked:
    """Run the checks on the board and on the files of ``exported`` (the export's own answer). Never raises."""
    limit = LIMIT_S if limit_s is None else limit_s
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof-export-checks-", ignore_cleanup_errors=True) as name:
            folder = Path(name)
            request = {"pcb_path": str(Path(pcb_path).absolute()), "output_dir": str(Path(output_dir).absolute()),
                       "exported": owner_report.pack(exported), "manufacturer": manufacturer,
                       "schematic_path": str(Path(schematic_path).absolute()) if schematic_path else None}
            (folder / "request.json").write_text(json.dumps(request, default=str), encoding="utf-8")
            source = str(Path(__file__).resolve().parents[1])  # the same code as here
            env = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(folder)),
                   "PYTHONPATH": os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")]))}
            with (folder / "errors.txt").open("wb") as errors, subprocess.Popen(
                    [*_worker_command(), str(folder)], stdin=subprocess.DEVNULL, stdout=errors, stderr=errors, env=env,
                    start_new_session=os.name != "nt",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0) as child:
                late, _ = _cancellable_child.wait_child(child, timeout=limit)
            parts = _read_parts(folder / "parts.jsonl")
        if "done" in parts:
            return Checked(**owner_report.unpack(parts["done"]))
        stopped = f"the time limit of {limit / 60:g} minutes was reached" if late else "the run of the checks ended early"
        return _partial(parts, request, stopped)
    except Exception as exc:  # noqa: BLE001 - said in the report and the answer, never at the cost of the order files
        return _partial({}, {"pcb_path": str(pcb_path), "manufacturer": manufacturer},
                        f"the checks could not be run ({type(exc).__name__})")


def _read_parts(path: Path) -> dict[str, Any]:
    parts: dict[str, Any] = {}
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    for line in text.splitlines(keepends=True):
        if not line.endswith("\n"):
            break
        name, value = json.loads(line)
        parts[name] = value
    return parts


def _partial(parts: dict[str, Any], request: dict[str, Any], stopped: str) -> Checked:
    """What the finished checks said, and every other one as not run."""
    from boardproof import pre_order_check as poc

    parts = owner_report.unpack(parts)
    graded = parts.get("graded") or {}
    finished = [n for n in poc.ITEMS if n in parts]
    # a check that was not reached counts as one that raised
    missing = {"state": "incomplete", "reasons": [owner_report.Said(f"not run: {stopped}", kind=owner_report.RAISED)]}
    items = {n: parts.get(n, missing) for n in poc.ITEMS}
    told: list[list] = []
    token = owner_report.FULL_SINK.set(told)
    try:
        # no look at the fab's limits and the edge here: this process has no limit left to hold it to
        said = owner_report.for_pre_order(
            graded, items, Path(request["pcb_path"]), request["manufacturer"],
            lambda root: poc._fab_choice(root, None, None, None), fab=False)
    except Exception as exc:  # noqa: BLE001 - said
        said = owner_report.pre_order_section([f"The list of what you have to be told could not be made ({type(exc).__name__}), and {stopped}."])
    finally:
        owner_report.FULL_SINK.reset(token)
    return Checked(verdict=graded.get("verdict"), **{key: said[key] for key, _ in owner_report.SIDE_KEYS}, told=told,
                   not_checked=[owner_report.owner_form(t) for t in poc.NOT_CHECKED],
                   finished=[_title(n) for n in finished], unfinished=[_title(n) for n in poc.ITEMS if n not in finished],
                   stopped=stopped)


def main(argv: list[str]) -> int:
    from boardproof import pre_order_check as poc

    folder = Path(argv[0])
    request = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    with (folder / "parts.jsonl").open("a", encoding="utf-8") as parts:
        def step(name: str, value: Any) -> None:
            parts.write(json.dumps([name, owner_report.pack(value)], default=str) + "\n")
            parts.flush()

        told: list[list] = []
        owner_report.FULL_SINK.set(told)
        result = poc.run_pre_order_check(
            request["pcb_path"], request["output_dir"], parity="required", manufacturer=request["manufacturer"],
            schematic_path=request["schematic_path"], exported=owner_report.unpack(request["exported"]), on_step=step)
        if "items" not in result:
            return 1
        done = [_title(n) for n in result["items"]]
        step("done", {"verdict": result["items"]["board_gate"].get("verdict"),
                      **{key: result[owner_report.KEY][key] for key, _ in owner_report.SIDE_KEYS},
                      "told": told, "not_checked": [owner_report.owner_form(t) for t in result["not_checked"]],
                      "finished": done})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
