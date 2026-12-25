"""One targeted test run, under the lock that all worktrees of this repository share (issue 569).

    python <worktree>/scripts/run_tests.py [--wait S] [--timeout S] <paths and pytest options>

Runs ``<shared interpreter> -m pytest -n 4 --dist worksteal <arguments>`` from the root of the worktree this script lies in
(paths are relative to it), with that worktree's ``src`` first on the path, and prints the evidence, the
short summary and the final summary line; the full output is in the log it names. ``boardproof.__file__``
is read before the run, so an option that changes the import path (``-o pythonpath=``) is not covered. The lock
(``batch_gate.run_lock``) is the one the batch gate and ``scripts/builder_check.sh`` take; it covers the
worktrees of one clone, not a second clone on the same machine.

A run is a pass only when pytest returned 0 and ``batch_gate.run_faults`` (shared with the gate) finds nothing;
otherwise one line names the reason.

Exit code: pytest's own, or
- 2: bad arguments, a path outside this worktree included (also pytest's code for an interrupted run);
- 75: another run held the lock for the whole ``--wait``; the holder is named and nothing ran;
- 76: not counted, whatever pytest's own code was: ``boardproof`` or pytest's ``rootdir:`` is not this
  worktree's, there is no rootdir or summary line (``-q`` hides both), pytest exited 0 although no test passed
  (``--collect-only``, all skipped), the counts of selected tests and results differ, a worker crashed, the
  run was stopped early or the log holds an ``INTERNALERROR``, or the lock or the log could not be used;
- 124: the ``--timeout`` was reached; a stopped run is no result.

The defaults for the wait and the time limit fit together into the 600 s limit of an agent's foreground command.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import batch_gate as gate

BUSY, NOT_COUNTED, TIMEOUT = 75, 76, 124


def _run(python: str, args: list[str], timeout: float, fd: int) -> int:
    root = gate.ROOT
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    env.pop("PYTEST_ADDOPTS", None)
    log_dir = Path(tempfile.gettempdir()) / "boardproof-test-runs"
    if gate.inside(log_dir, root):
        print(f"NOT COUNTED: the log directory {log_dir} lies inside the worktree; nothing ran")
        return NOT_COUNTED
    log_dir.mkdir(exist_ok=True)
    for old in log_dir.glob("*.log"):
        with contextlib.suppress(OSError):  # housekeeping: a log in use or gone already is left alone
            if time.time() - old.stat().st_mtime > gate.LOG_MAX_AGE_S:
                old.unlink()
    log = log_dir / f"{root.name}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
    runner = functools.partial(gate.default_runner, keep_fds=(fd,))

    rc = runner([python, "-c", "import boardproof; print(boardproof.__file__)"], env, root, gate.IMPORT_TIMEOUT_S, log)
    imported = (gate._read(log).strip().splitlines() or ["(nothing printed)"])[-1]
    print(f"boardproof.__file__: {imported}")
    if rc != 0 or not gate.inside(imported, root / "src"):
        print(f"NOT COUNTED: boardproof does not come from {root / 'src'}; nothing ran")
        return NOT_COUNTED

    print(f"log: {log}", flush=True)
    rc = runner([python, "-m", "pytest", "-n", "4", "--dist", "worksteal", *args], env, root, timeout, log)
    out = gate._read(log)
    rootdir, summary = gate.rootdir(out), gate.final_summary(out)
    print(f"rootdir: {rootdir}")
    print("\n".join(gate._summary_lines(out) or out.splitlines()[-1 if summary else -40:]))
    if rc is None:
        print(f"TIMEOUT after {timeout:g} s: no result, split the run")
        return TIMEOUT
    if summary is None or not gate.same_path(rootdir or os.devnull, root):
        print(f"NOT COUNTED: no rootdir line of {root} or no summary line (pytest exit code {rc})")
        return NOT_COUNTED
    faults = gate.run_faults(rc, out)
    if rc == 0 and faults:
        print(f"NOT COUNTED: {'; '.join(faults)} (pytest exit code 0)")
        return NOT_COUNTED
    if rc != 0:
        print(f"NOT A PASS: {'; '.join([f'pytest exit code {rc}', *faults])}")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False,
                                 epilog="Every other argument goes to pytest.")
    ap.add_argument("--wait", type=float, default=120, help="seconds to wait for a busy lock (default 120)")
    ap.add_argument("--timeout", type=gate._timeout, default=420, help="seconds the tests may take (default 420)")
    args, rest = ap.parse_known_args(argv)
    if not 0 <= args.wait < math.inf:
        ap.error("--wait must be a finite number of seconds, 0 or more")
    paths = [p for p in (gate.ROOT / a.split("::")[0] for a in rest if a) if os.path.exists(p)]  # Path.exists raises on a long -k
    if any(not gate.inside(p, gate.ROOT) for p in paths) or any(a.startswith("@") for a in rest):
        ap.error("a path outside this worktree, or an @file that may name one (give an option's path as --option=PATH)")
    if not paths:
        ap.error("name at least one test path that exists in this worktree (the full suite is scripts/batch_gate.py)")
    signal.signal(signal.SIGTERM, lambda signum, _: sys.exit(128 + signum))  # `timeout`: stop the tests too
    try:
        python = gate.default_python(gate.ROOT)
        with gate.run_lock(gate.ROOT, f"run_tests.py {' '.join(rest)}", args.wait) as fd:
            return _run(python, rest, args.timeout, fd)
    except gate.LockBusy as exc:
        print(f"BUSY: waited {args.wait:g} s, nothing ran. The lock is held by: {exc}")
        return BUSY
    except (gate.StartError, subprocess.SubprocessError, OSError) as exc:
        print(f"NOT COUNTED: {exc}")
        return NOT_COUNTED


if __name__ == "__main__":
    sys.exit(main())
