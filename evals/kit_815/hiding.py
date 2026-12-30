"""The test that holds the original out of reach: python3 evals/kit_815/hiding.py (as root, seconds).

It starts run.py's own hiding with a stand-in for the agent and looks from inside: no demo of the KiCad
install, no checkout, nothing of the kit. Exit 0 only when all of that holds, for both groups.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import run

LOOK = (f"ls -A {run.DEMOS} | wc -l; test -e {run.REPO} && echo CHECKOUT; "
        r"find / \( -path /proc -o -path /sys \) -prune -o \( -name 'kit-dev-coldfire-xilinx_5213*' "
        r"-o -name 'kit_815*' \) -print 2>/dev/null | grep -v '/work/project/' ; echo END")


def main() -> int:
    if not any(Path(run.DEMOS).glob("kit-dev-coldfire-xilinx_5213/*.kicad_pcb")):
        print("hiding: the demo is not installed here, so nothing is shown")
        return 2
    run.BASE.mkdir(parents=True, exist_ok=True)
    failed = 0
    for group in "AC":
        with tempfile.TemporaryDirectory(dir=run.BASE) as tmp:
            (Path(tmp) / "work").mkdir()
            stand_in = Path(tmp) / "stand_in.sh"
            stand_in.write_text(f"#!/bin/sh\n{LOOK}\n", encoding="utf-8")
            stand_in.chmod(0o755)
            call = run.command(Path(tmp), {"PATH": "/usr/bin:/bin"}, str(stand_in), [], group, 60)
            done = subprocess.run(call, capture_output=True, text=True, timeout=300)
        seen = done.stdout.split()
        held = done.returncode == 0 and seen == ["0", "END"]
        failed += not held
        print(f"group {group}: {'held' if held else f'NOT held: rc {done.returncode} {seen} {done.stderr[-300:]}'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
