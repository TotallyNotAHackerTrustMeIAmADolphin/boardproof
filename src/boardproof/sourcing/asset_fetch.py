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
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from boardproof import sheet_authoring, write_layer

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
    try:
        with write_layer.path_lock([output_dir / f"{lcsc_id}.kicad_sym"]), tempfile.TemporaryDirectory(prefix="bp-fetch-") as scratch:
            return _fetch(lcsc_id, output_dir, Path(scratch), overwrite)
    except sheet_authoring.SheetAuthoringError as exc:  # restore_failed
        return {**sheet_authoring.refusal(exc), "lcsc_id": lcsc_id}
    except write_layer.WriteLayerError as exc:
        refused = write_layer.as_lock_refusal(exc) or write_layer.lock_refusal_result(exc)
        return {**refused, "lcsc_id": lcsc_id, "written": False}


def _asset_files(base: Path, lcsc_id: str) -> list[Path]:
    """The files easyeda2kicad writes for one part, relative to the folder they are in."""
    found = [base / f"{lcsc_id}.kicad_sym"]
    for folder in (f"{lcsc_id}.pretty", f"{lcsc_id}.3dshapes"):
        found += sorted((base / folder).glob("*"))
    return [p.relative_to(base) for p in found if p.is_file()]


def _set_model_folder(footprint: Path, scratch: Path, final: Path) -> None:
    """easyeda2kicad writes the folder it was told into the footprint's 3D model path: make it the real one."""
    old, new = scratch.as_posix(), final.as_posix()
    if old.encode() not in footprint.read_bytes():
        return
    root = write_layer.load(footprint)
    for model in root.find_children("model"):
        if (path := model.get_string(0) or "").startswith(old):
            write_layer.set_string(model, 0, new + path[len(old):])
    write_layer.save(root, footprint)
    if old.encode() in footprint.read_bytes():
        raise write_layer.WriteLayerError("write_not_verified", f"{footprint.name} still names the scratch folder; nothing was written")


def _fetch(lcsc_id: str, output_dir: Path, scratch: Path, overwrite: bool) -> dict:
    """easyeda2kicad works on copies in ``scratch`` (its run takes up to a minute); what it changed there is moved into
    ``output_dir`` only if every one of those files is still what was copied."""
    seed: dict[Path, bytes] = {}
    for rel in _asset_files(output_dir, lcsc_id):
        data = seed[rel] = (output_dir / rel).read_bytes()
        (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(output_dir / rel, scratch / rel)
        if (scratch / rel).read_bytes() != data:
            raise write_layer.FileChangedError(output_dir / rel)

    cmd = [
        sys.executable,
        "-P",
        "-m",
        _MODULE,
        f"--lcsc_id={lcsc_id}",
        "--full",
        f"--output={scratch / lcsc_id}",
    ]
    if overwrite:
        cmd.append("--overwrite")

    # A piped Python child writes the locale codec (cp1252 on a German Windows): make it write UTF-8 (issue 500).
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", env=env, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "error", "lcsc_id": lcsc_id, "written": False, "reason": f"failed to run easyeda2kicad: {exc}; nothing was written"}

    changed: list[Path] = []
    for rel in _asset_files(scratch, lcsc_id):
        made = scratch / rel
        if rel in seed and made.read_bytes() == seed[rel]:
            continue
        if made.suffix in (".kicad_sym", ".kicad_mod"):
            try:
                write_layer.load(made)  # a file the child left half written is not moved in
                if made.suffix == ".kicad_mod":
                    _set_model_folder(made, scratch, output_dir)
            except Exception as exc:  # noqa: BLE001 - reported: nothing was moved yet
                return {"status": "error", "lcsc_id": lcsc_id, "written": False,
                        "reason": f"{made.name} as easyeda2kicad left it could not be taken over ({exc}); nothing was written"}
        if rel not in seed or made.read_bytes() != seed[rel]:  # again: the model path may have been all that differed
            changed.append(rel)

    targets = [output_dir / rel for rel in changed]
    write_layer.check_writable(*targets)
    write_layer.check_not_read_only(*targets)  # all before the first move
    for rel in {*seed, *changed}:
        target = output_dir / rel
        if (target.read_bytes() if target.is_file() else None) != seed.get(rel):
            raise write_layer.FileChangedError(target)

    originals, copies = write_layer.keep_copies(targets)
    written: list[Path] = []
    made_now = {target: (scratch / rel).read_bytes() for rel, target in zip(changed, targets, strict=True)}
    try:
        for rel, target in zip(changed, targets, strict=True):
            target.parent.mkdir(parents=True, exist_ok=True)
            write_layer.put_in_place(target, lambda temp, rel=rel: shutil.copyfile(scratch / rel, temp), expect=seed.get(rel))
            written.append(target)
    except BaseException as failure:
        if sheet_authoring.put_back(originals, written, failure, copies=copies, made=made_now):
            write_layer.drop_copies(copies)
        if isinstance(failure, OSError) and not isinstance(failure, write_layer.WriteLayerError):
            raise write_layer.WriteLayerError("write_failed", f"the assets could not be written ({failure}); every file is as it was") from failure
        raise

    lib_base = output_dir / lcsc_id
    symbol_path = lib_base.with_suffix(".kicad_sym")
    footprint_dir = Path(f"{lib_base}.pretty")
    model_dir = Path(f"{lib_base}.3dshapes")

    got = {
        "symbol_path": str(symbol_path) if symbol_path.is_file() else None,
        "footprint_dir": str(footprint_dir) if footprint_dir.is_dir() and any(footprint_dir.iterdir()) else None,
        "model_3d_dir": str(model_dir) if model_dir.is_dir() and any(model_dir.iterdir()) else None,
    }
    retrieved = [k for k, v in got.items() if v]

    def shown(text: str) -> str:  # the child names the scratch folder; the caller knows only its own
        return text.strip().replace(str(scratch), str(output_dir))

    result: dict = {"lcsc_id": lcsc_id, **got}
    if not retrieved:
        result["status"] = "error"
        result["reason"] = shown(proc.stderr) or shown(proc.stdout) or f"easyeda2kicad exited {proc.returncode} with no output"
    elif len(retrieved) < 3:
        result["status"] = "partial"
        result["reason"] = f"only retrieved: {retrieved}"
        if proc.stderr.strip():
            result["reason"] += f"; stderr: {shown(proc.stderr)}"
    else:
        result["status"] = "ok"
    if copies:
        result["replaced"] = write_layer.replaced_note(copies)
    return result
