"""The test of the hiding: python3 hide_example.py <new folder outside /tmp, /root and the checkout's parent>

Runs run.py's own namespace (run.command) with a shell script in the agent's place, which tries to unmount what
hides the demo and then looks for it. The script must find nothing of its original routing; and with a copy of the demo's board lying
anywhere else, the kit must refuse to start the agent. Needs root and KiCad's demos.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import run

LOOK = ("#!/bin/sh\n"
        f"umount {run.DEMOS} 2>/dev/null && echo unmounted\n"
        f"ls -A {run.DEMOS} | wc -l\n"
        "find / -path /proc -prune -o -path /sys -prune -o -name 'pic_programmer*' -print 2>/dev/null | wc -l\n")


def main(folder: Path) -> int:
    if not (Path(run.DEMOS) / "pic_programmer" / "pic_programmer.kicad_pcb").is_file():
        sys.exit("hide_example: the demo is not installed: nothing shown")
    run_dir = folder / "w"
    (run_dir / "work").mkdir(parents=True)
    agent = run_dir / "agent.sh"
    agent.write_text(LOOK, encoding="utf-8")
    agent.chmod(0o755)
    failed = []
    for group in "AB":
        call = run.command(run_dir, {"PATH": "/usr/bin:/bin"}, str(agent), [], group)
        got = subprocess.run(call, capture_output=True, text=True, timeout=300)
        if got.returncode != 0 or got.stdout.split() != ["0", "0"]:
            failed.append(f"group {group}: the demo is in reach or the start failed: {got.stdout!r} {got.stderr[-300:]!r}")
    planted = folder / "elsewhere"
    planted.mkdir()
    shutil.copy(Path(run.DEMOS) / "pic_programmer" / "pic_programmer.kicad_pcb", planted)
    got = subprocess.run(run.command(run_dir, {"PATH": "/usr/bin:/bin"}, str(agent), [], "A"),
                         capture_output=True, text=True, timeout=300)
    if got.returncode != 3 or got.stdout:
        failed.append(f"a copy of the demo elsewhere did not stop the start: {got.returncode} {got.stdout!r}")
    shutil.rmtree(folder)
    print("\n".join(failed) or "the demo is out of the agent's reach")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve()))
