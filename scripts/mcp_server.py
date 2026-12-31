"""Start the boardproof MCP server with the project's .venv on Windows or POSIX (issue 469)."""

import os
import subprocess
import sys
from pathlib import Path


def venv_python(root: Path) -> Path | None:
    venv = root / ".venv"
    return next((p for p in (venv / "Scripts" / "python.exe", venv / "bin" / "python") if p.is_file()), None)


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    python = venv_python(root)
    if python is None:
        sys.exit(f"boardproof: no virtualenv interpreter under {root / '.venv'} (create .venv and install the project)")
    argv = [str(python), "-P", "-m", "boardproof.server", *sys.argv[1:]]
    if os.name == "posix":
        os.execv(argv[0], argv)  # replace this process, so signals reach the server
    sys.exit(subprocess.call(argv))
