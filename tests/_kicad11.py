"""A stand-in ``kicad-cli`` that answers a chosen version and saves in that version's file format (issue 875).

It runs the installed ``kicad-cli`` for the real work. When it says 11 it then stamps the files that run saved with
KiCad 11's versions (issue 873, from KiCad's source at 11.0.0-rc1), as a real 11 would have saved them. It does not
write KiCad 11's new tokens: what is tested is what Boardproof does with a file it must not use.

Its files are scratch copies of a test; they are read and rewritten through ``write_layer``'s tree.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

VERSIONS = {"kicad_pcb": 20261031, "kicad_sch": 20261130, "kicad_symbol_lib": 20261130, "footprint": 20261031}
_SRC = Path(__file__).resolve().parents[1] / "src"

_SCRIPT = """\
import sys
sys.path[:0] = [{tests_dir!r}, {src!r}]
import _kicad11
sys.exit(_kicad11.main(sys.argv[1:], {says!r}, {real!r}, {log!r}))
"""


def make(folder: Path, says: str = "11.0.0", real: str | None = None) -> Path:
    """An executable ``kicad-cli`` in ``folder`` that answers ``version`` with ``says``; its calls go to ``calls.log``."""
    folder.mkdir(parents=True, exist_ok=True)
    real = real or os.environ.get("KICAD_CLI_PATH") or shutil.which("kicad-cli") or ""
    script = _SCRIPT.format(tests_dir=str(Path(__file__).parent), src=str(_SRC), says=says, real=real, log=str(folder / "calls.log"))
    if os.name == "nt":
        source = folder / "kicad_cli_stand_in.py"
        source.write_text(script, encoding="utf-8")
        exe = folder / "kicad-cli.cmd"
        exe.write_text(f'@"{sys.executable}" "{source}" %*\r\n', encoding="utf-8")
    else:
        exe = folder / "kicad-cli"
        exe.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        exe.chmod(0o755)
    return exe


def calls(exe: Path) -> list[str]:
    log = exe.parent / "calls.log"
    return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []


def stamp(file: Path) -> None:
    """Give ``file`` the version KiCad 11 would have saved it with."""
    from boardproof import write_layer

    root = write_layer.load(file)
    version = VERSIONS.get(root.name or "")
    node = root.find("version")
    if version and node is not None:
        write_layer.set_number(node, 0, version)
        file.write_text(write_layer.serialise(root) + "\n", encoding="utf-8")


def _saved(args: list[str]) -> list[Path]:
    """The files a ``kicad-cli`` run with ``args`` saves."""
    if len(args) < 3 or not (args[1] == "upgrade" or "--save-board" in args):
        return []
    target = Path(args[-1])
    return sorted(target.glob("*.kicad_mod")) if target.is_dir() else [target]


def main(args: list[str], says: str, real: str, log: str) -> int:
    import subprocess

    with open(log, "a", encoding="utf-8") as fh:
        fh.write(" ".join(args) + "\n")
    if args == ["version"]:
        print(says)
        return 0
    done = subprocess.run([real, *args], check=False)
    if done.returncode == 0 and says.startswith(("11.", "10.99")):
        for file in _saved(args):
            stamp(file)
    return done.returncode
