"""Issue 530 (review B1, F2): a read-only file in the user's project must not stop a tool from
writing into the scratch or revision COPY it owns, and save_bytes must refuse a read-only target
of its own and keep a 0600 mode. Run as uid 1000 where the tests run as root (root ignores modes)."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import boardproof
from boardproof import checkpoint, write_layer
from tests import _pair_fixture as fx

_UID = 1000
_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _as_unprivileged(script: str, folder: Path) -> dict:
    """Run ``script`` (it prints one JSON line) in a child that cannot ignore file modes."""
    root = os.geteuid() == 0
    if root:
        for dirpath, _dirs, files in os.walk(folder):
            for name in [dirpath, *(os.path.join(dirpath, f) for f in files)]:
                os.chown(name, _UID, _UID)
        os.chmod(folder, 0o755)
    here = Path(boardproof.__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(here), str(here.parent)])}
    done = subprocess.run(
        [sys.executable, "-c", script, str(folder)],
        capture_output=True, text=True, env=env, timeout=300, cwd=str(here.parent),
        **({"user": _UID, "group": _UID} if root else {}),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.fixture
def folder():
    path = Path(tempfile.mkdtemp(prefix="bp530-"))
    os.chmod(path, 0o755)
    yield path
    for dirpath, _d, _f in os.walk(path):
        os.chmod(dirpath, 0o755)
    shutil.rmtree(path, ignore_errors=True)


# --- the shared helper, in any process ---------------------------------------------------------


@_posix
def test_copy_project_makes_the_copy_writable_and_leaves_the_source_alone(folder):
    src = folder / "src"
    (src / "sub").mkdir(parents=True)
    pcb = src / "b.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    dru = src / "b.kicad_dru"
    dru.write_text("(version 1)")
    os.chmod(dru, 0o444)
    os.chmod(src / "sub", 0o555)
    try:
        copy = checkpoint.copy_project(pcb, folder / "dest")
        assert _mode(copy.with_suffix(".kicad_dru")) & stat.S_IWUSR
        assert _mode(folder / "dest" / "sub") & stat.S_IWUSR
        assert _mode(copy.with_suffix(".kicad_dru")) == 0o644  # only the owner-write bit was added
        assert _mode(dru) == 0o444 and _mode(src / "sub") == 0o555 and dru.read_text() == "(version 1)"
    finally:
        os.chmod(src / "sub", 0o755)


# --- the callers, as an unprivileged user ------------------------------------------------------

_LOAD_PROBE = """
import json, os, sys, stat
from pathlib import Path
from boardproof import dru
from tests import _pair_fixture as fx
board = Path(sys.argv[1]) / "proj" / fx.GOLDEN_NAME
src_dru = board.with_suffix(".kicad_dru")
before = src_dru.read_bytes()
def drc(path, **_k):
    return {**fx.EMPTY_REPORT, "violations": [{"type": "x", "description": "boardproof_probe_track", "items": []}]}
out = dru.load_probe(board, "(version 1)\\n", drc)
print(json.dumps({"out": out, "same": src_dru.read_bytes() == before, "mode": stat.S_IMODE(src_dru.stat().st_mode)}))
"""

_MEASURE = """
import json, sys, stat
from pathlib import Path
from boardproof import measured_clearance as mc
from tests.test_measured_clearance import fake, _violation, SENTINEL
from tests import _pair_fixture as fx
board = next(Path(sys.argv[1]).glob("classes_rev*/" + fx.GOLDEN_NAME), None) or next(Path(sys.argv[1]).rglob(fx.GOLDEN_NAME))
board = Path(sys.argv[2]) if len(sys.argv) > 2 else board
out = mc.report_measured_clearances(board, pairs=[{"a": "Mains", "b": "Sense"}], drc=fake([_violation(0.3), SENTINEL]))
print(json.dumps({"status": out["status"], "pair": out["pairs"][0]["status"], "min": out["pairs"][0]["min_mm"]}))
"""


@_posix
def test_load_probe_still_loads_when_the_users_rules_file_is_read_only(folder):
    fx.build_pair_board(folder, classes=False)
    dru_file = folder / "proj" / fx.GOLDEN_NAME.replace(".kicad_pcb", ".kicad_dru")
    dru_file.write_text("(version 1)\n")
    os.chmod(dru_file, 0o444)
    got = _as_unprivileged(_LOAD_PROBE, folder)
    assert got["out"]["loaded"] is True, got
    assert got["same"] and got["mode"] == 0o444


@_posix
def test_measured_clearances_still_measure_when_the_rules_file_is_read_only(folder):
    pcb = fx.build_pair_board(folder)
    rules = pcb.with_suffix(".kicad_dru")
    rules.write_text("(version 1)\n")
    os.chmod(rules, 0o444)
    script = _MEASURE.replace("board = Path(sys.argv[2]) if len(sys.argv) > 2 else board", f"board = Path({str(pcb)!r})")
    got = _as_unprivileged(script, folder)
    assert (got["status"], got["pair"], got["min"]) == ("complete", "measured", 0.3), got


_FAB = """
import json, sys, stat
from pathlib import Path
from boardproof import fab_rules
from tests import _pair_fixture as fx
board = Path(sys.argv[1]) / "proj" / fx.GOLDEN_NAME
src_dru = board.with_suffix(".kicad_dru")
before = src_dru.read_bytes()
fired = {**fx.EMPTY_REPORT, "violations": [{"description": "boardproof_probe_track"}]}
proposal = fab_rules.propose_fab_rules(board, "jlcpcb", output_dir=Path(sys.argv[1]) / "rev")
out = fab_rules.confirm_fab_rules(board, proposal["revision_token"], drc=lambda p, **k: fired)
print(json.dumps({"status": out["status"], "same": src_dru.read_bytes() == before, "mode": stat.S_IMODE(src_dru.stat().st_mode)}))
"""


@_posix
def test_confirm_fab_rules_still_applies_when_the_rules_file_is_read_only(folder):
    pcb = fx.build_pair_board(folder, classes=False)
    rules = pcb.with_suffix(".kicad_dru")
    rules.write_text("(version 1)\n")
    os.chmod(rules, 0o444)
    got = _as_unprivileged(_FAB, folder)
    assert got == {"status": "applied", "same": True, "mode": 0o444}, got


# --- save_bytes itself (F2) --------------------------------------------------------------------

_SAVE_BYTES = """
import errno, json, os, stat, sys
from pathlib import Path
from boardproof import write_layer
d = Path(sys.argv[1])
ro, private = d / "fp-lib-table", d / "sym-lib-table"
try:
    write_layer.save_bytes(b"new", ro, verify=lambda p: None)
    err = None
except PermissionError as exc:
    err = [exc.errno, exc.filename]
write_layer.save_bytes(b"new", private, verify=lambda p: None)
print(json.dumps({"err": err, "ro": ro.read_bytes().decode(), "private": private.read_bytes().decode(),
                  "mode": stat.S_IMODE(private.stat().st_mode), "left": sorted(os.listdir(d))}))
"""


@_posix
def test_save_bytes_refuses_a_read_only_target_and_keeps_a_0600_mode(folder):
    ro, private = folder / "fp-lib-table", folder / "sym-lib-table"
    ro.write_bytes(b"old")
    os.chmod(ro, 0o400)
    private.write_bytes(b"old")
    os.chmod(private, 0o600)
    got = _as_unprivileged(_SAVE_BYTES, folder)
    assert got["err"] == [errno.EACCES, str(ro)], got
    assert got["ro"] == "old" and got["private"] == "new" and got["mode"] == 0o600
    assert got["left"] == ["fp-lib-table", "sym-lib-table"], "no temporary file is left"


@_posix
def test_save_bytes_keeps_a_0600_mode_without_a_uid_drop(folder):
    private = folder / "sym-lib-table"
    private.write_bytes(b"old")
    os.chmod(private, 0o600)
    write_layer.save_bytes(b"new", private, verify=lambda p: None)
    assert private.read_bytes() == b"new" and _mode(private) == 0o600
