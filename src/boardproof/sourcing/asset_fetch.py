"""Fetch ready KiCad symbol/footprint/3D-model assets for an LCSC part number.

Wraps the `easyeda2kicad` CLI tool as an arm's-length subprocess --
deliberately NOT `import easyeda2kicad` anywhere in this codebase. Same
reasoning docs/ARCHITECTURE.md already applied to kiutils: `easyeda2kicad` is
**AGPL-3.0 licensed** (confirmed via `pip show easyeda2kicad`), not the
permissive tool the original research assumed. Importing it as a library
and distributing the combined program would put the whole project under
AGPL (network-copyleft, stricter than plain GPL). Invoking it as a
separately-installed process -- the same arm's-length pattern already used
for `kicad-cli` (kicad_cli.py) and planned for Freerouting -- keeps this
project's own code independently licensed. Flagged for docs/ARCHITECTURE.md,
see archived backlog P1-05 notes.
"""

from __future__ import annotations

import importlib.util
import re
import os
import subprocess
import sys
from pathlib import Path

from boardproof import outside_changes, write_layer

# lcsc_id may originate from third-party sourcing-provider data -- treat it
# as untrusted. Security fix (2026-09-02, independent review): the previous
# `startswith("C")` check let a value like "C:/Windows/Temp/x" through,
# and `output_dir / lcsc_id` silently discards output_dir entirely when the
# right-hand side looks like an absolute/drive-rooted path (documented
# pathlib behavior), writing outside the intended directory. A real LCSC
# part number is always "C" followed by digits only.
_LCSC_ID_RE = re.compile(r"^C\d+$")

# easyeda2kicad is a core dependency (issue 67), still run only as a subprocess. A venv built
# without it must give this actionable answer, not the raw "No module named" of the child.
_MODULE = "easyeda2kicad"  # one name for the find_spec check and the subprocess (issue 452)
MISSING_MODULE_REASON = (
    "easyeda2kicad is not installed for this interpreter; install it with "
    "`python -m pip install \"easyeda2kicad>=1.0.1\"` (or reinstall boardproof) and retry"
)


def fetch_part_assets(lcsc_id: str, output_dir: str | Path, *, overwrite: bool = True) -> dict:
    """Retrieve a KiCad symbol, footprint, and 3D model for an LCSC part
    number into output_dir, via the easyeda2kicad CLI.

    Evidence-gated (docs/ARCHITECTURE.md): a partial or failed fetch is reported
    explicitly in the returned dict's "status"/"reason", never raised as an
    unhandled exception and never silently presented as a full success.
    """
    if not _LCSC_ID_RE.match(lcsc_id):
        return {"status": "error", "reason": f"lcsc_id {lcsc_id!r} is not a valid LCSC part number (expected 'C' followed by digits)"}

    # find_spec only locates the module (no import, so no AGPL code is loaded) for the same
    # interpreter that runs the subprocess below.
    if importlib.util.find_spec(_MODULE) is None:
        return {
            "status": "incomplete",
            "lcsc_id": lcsc_id,
            "symbol_path": None,
            "footprint_dir": None,
            "model_3d_dir": None,
            "reason": MISSING_MODULE_REASON,
        }

    output_dir = Path(output_dir)
    try:
        write_layer.check_writable(output_dir)  # every lock-named entry inside the directory counts
        # easyeda2kicad writes through a link: the symbol library and every file it may overwrite
        write_layer.check_not_linked(output_dir / f"{lcsc_id}.kicad_sym",
                                     *output_dir.glob(f"{lcsc_id}.pretty/*"), *output_dir.glob(f"{lcsc_id}.3dshapes/*"))
    except write_layer.WriteLayerError as exc:
        return write_layer.lock_refusal_result(exc)
    output_dir.mkdir(parents=True, exist_ok=True)
    lib_base = output_dir / lcsc_id

    cmd = [
        sys.executable,
        "-m",
        _MODULE,
        f"--lcsc_id={lcsc_id}",
        "--full",
        f"--output={lib_base}",
    ]
    if overwrite:
        cmd.append("--overwrite")

    # A piped Python child writes the locale codec (cp1252 on a German Windows): make it write UTF-8 (issue 500).
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    try:
        with outside_changes.running(f"{lib_base}.kicad_sym", f"{lib_base}.pretty"):
            proc = subprocess.run(
                cmd, capture_output=True, encoding="utf-8", errors="replace", env=env, check=False, timeout=60
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "error", "lcsc_id": lcsc_id, "reason": f"failed to run easyeda2kicad: {exc}"}

    symbol_path = lib_base.with_suffix(".kicad_sym")
    footprint_dir = Path(f"{lib_base}.pretty")
    model_dir = Path(f"{lib_base}.3dshapes")

    got = {
        "symbol_path": str(symbol_path) if symbol_path.is_file() else None,
        "footprint_dir": str(footprint_dir) if footprint_dir.is_dir() and any(footprint_dir.iterdir()) else None,
        "model_3d_dir": str(model_dir) if model_dir.is_dir() and any(model_dir.iterdir()) else None,
    }
    retrieved = [k for k, v in got.items() if v]

    result: dict = {"lcsc_id": lcsc_id, **got}
    if not retrieved:
        result["status"] = "error"
        result["reason"] = proc.stderr.strip() or proc.stdout.strip() or f"easyeda2kicad exited {proc.returncode} with no output"
    elif len(retrieved) < 3:
        result["status"] = "partial"
        result["reason"] = f"only retrieved: {retrieved}"
        if proc.stderr.strip():
            result["reason"] += f"; stderr: {proc.stderr.strip()}"
    else:
        result["status"] = "ok"
    return result
