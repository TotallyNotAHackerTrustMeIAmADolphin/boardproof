"""The commit the server's code is checked out at (issue 942): a cloud session's checkout can start old,
and no answer said so. Read from the checkout alone, without a network call."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from boardproof import programs

UNKNOWN = "unknown"
PACKAGE = Path(__file__).resolve().parent


def _git(package: Path, *args: str) -> str:
    done = subprocess.run(programs.git_argv(package, *args), capture_output=True, env=programs.git_env(),
                          timeout=10, check=True)
    return done.stdout.decode("utf-8", "replace")


def server_commit(package: Path = PACKAGE) -> str:
    """``<sha> of <commit date>`` when git tracks the files of ``package``, with a note when the folder differs
    from that commit; ``unknown`` for anything else, such as an installed copy inside a checkout."""
    try:
        # "H" is a tracked file git compares with the commit; another letter is one whose changes git hides.
        files = _git(package, "ls-files", "-v", "--", ".").splitlines()
        if "H __init__.py" not in files or not all(line.startswith("H ") for line in files):
            return UNKNOWN
        head = _git(package, "log", "-1", "--no-show-signature", "--format=%H %cs").strip()
        changed = _git(package, "status", "--porcelain", "--untracked-files=all", "--", ".").strip()
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN
    found = re.fullmatch(r"([0-9a-f]{40,64}) (\d{4}-\d{2}-\d{2})", head)
    if found is None:
        return UNKNOWN
    note = ", with uncommitted changes in the server's code" if changed else ""
    return f"{found[1][:12]} of {found[2]}{note}"
