"""Issue 534: ``os.replace`` on POSIX looks only at the folder, so every writer of the write layer
silently replaced a read-only file and dropped the mode of the one it wrote.

The real-mode tests run a child process as an unprivileged user (root ignores file modes). The tool
tests run in process and fake ``os.access`` for one file, which is what the layer asks."""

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
from boardproof import write_layer

_UID = 1000
_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode semantics")


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def folder():
    path = Path(tempfile.mkdtemp(prefix="bp534-"))
    os.chmod(path, 0o755)
    yield path
    for dirpath, _d, _f in os.walk(path):
        os.chmod(dirpath, 0o755)
    shutil.rmtree(path, ignore_errors=True)


def _as_unprivileged(script: str, folder: Path) -> dict:
    """Run ``script`` (it prints one JSON line) in a child that cannot ignore file modes."""
    root = os.geteuid() == 0
    if root:
        for dirpath, _dirs, files in os.walk(folder):
            for name in [dirpath, *(os.path.join(dirpath, f) for f in files)]:
                os.chown(name, _UID, _UID)
    env = {**os.environ, "PYTHONPATH": str(Path(boardproof.__file__).resolve().parent.parent), "HOME": str(folder)}
    done = subprocess.run(
        [sys.executable, "-c", script, str(folder)],
        capture_output=True, text=True, env=env, timeout=300, cwd=str(folder),
        **({"user": _UID, "group": _UID} if root else {}),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


# Every writer of the layer on one file of its own kind. Each writer takes (path, verify) and writes "new".
_WRITERS = """
import json, os, stat, sys
from pathlib import Path
from boardproof import write_layer
d = Path(sys.argv[1])

BOARD = '(kicad_pcb (version 20241229) (generator "pcbnew") (paper "{}"))'
SHEET = '(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-1111-1111-1111-111111111111") (paper "{}"))'


def pcb(path, verify):
    write_layer.save(write_layer.parse_string(BOARD.format("A3")), path, verify=verify)


def save_pcb(path, verify):
    write_layer.save_pcb(write_layer.parse_string(BOARD.format("A3")), path, verify=verify)


def sch(path, verify):
    write_layer.save(write_layer.parse_string(SHEET.format("A3")), path, verify=verify)


def pro(path, verify):
    write_layer.save_project({"new": 1}, path, verify=verify)


def table(path, verify):
    write_layer.save_bytes(b"new", path, verify=verify or (lambda p: None))


def replace(path, verify):
    temp = path.with_name("staged.tmp")
    temp.write_text("new")
    if verify:
        verify(temp)
    try:
        write_layer.replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


WRITERS = {"a.kicad_pcb": pcb, "b.kicad_pcb": save_pcb, "c.kicad_sch": sch, "d.kicad_pro": pro,
           "fp-lib-table": table, "e.kicad_sch": replace}
"""

_READ_ONLY = _WRITERS + """
out = {}
for name, writer in WRITERS.items():
    path = d / name
    path.write_text("old")
    os.chmod(path, 0o400)
    seen = []
    try:
        writer(path, None if writer is replace else seen.append)
        out[name] = {"raised": None}
    except PermissionError as exc:
        out[name] = {"raised": getattr(exc, "code", None), "errno": exc.errno, "filename": exc.filename, "text": str(exc)}
    out[name].update(content=path.read_text(), mode=stat.S_IMODE(path.stat().st_mode), verified=len(seen))
out["left"] = sorted(p.name for p in d.iterdir() if p.suffix == ".tmp")
print(json.dumps(out))
"""


@_posix
def test_every_writer_refuses_a_read_only_target_before_any_write(folder):
    got = _as_unprivileged(_READ_ONLY, folder)
    left = got.pop("left")
    for name, result in got.items():
        assert result["raised"] == "file_read_only", (name, result)
        assert result["errno"] == errno.EACCES and result["filename"] == str(folder / name), result
        assert result["text"].startswith("file_read_only: ") and name in result["text"], result
        assert (result["content"], result["mode"], result["verified"]) == ("old", 0o400, 0), (name, result)
    assert left == [], "no temporary file is left"


_KEEP_MODE = _WRITERS + """
os.umask(0o022)
out = {}
for mode in (0o600, 0o640, 0o664, 0o200):
    for name, writer in WRITERS.items():
        path = d / name
        if path.exists():
            os.chmod(path, 0o600)
        path.write_text("old")
        os.chmod(path, mode)
        during = []
        writer(path, lambda temp: during.append(stat.S_IMODE(temp.stat().st_mode)))
        after = stat.S_IMODE(path.stat().st_mode)
        os.chmod(path, 0o600)
        out[f"{name} {mode:o}"] = {"mode": mode, "after": after, "during": during, "changed": path.read_text() != "old"}
print(json.dumps(out))
"""


@_posix
def test_every_writer_keeps_the_mode_and_never_opens_the_temporary_file_wider(folder):
    for name, result in _as_unprivileged(_KEEP_MODE, folder).items():
        assert result["changed"] and result["after"] == result["mode"], (name, result)
        for during in result["during"]:
            if not name.startswith("e.kicad_sch"):  # replace_file takes a temporary file its caller made
                assert during == result["mode"] | stat.S_IRUSR | stat.S_IWUSR, (name, oct(during))


_DURING_CHECKS = _WRITERS + """
out = {}
for name, writer in WRITERS.items():
    path = d / name
    path.write_text("old")
    try:
        writer(path, lambda temp, path=path: os.chmod(path, 0o400))
        out[name] = None
    except PermissionError as exc:
        out[name] = getattr(exc, "code", None)
    assert path.read_text() == "old", name
out["left"] = sorted(p.name for p in d.iterdir() if p.suffix == ".tmp")
print(json.dumps(out))
"""


@_posix
def test_a_target_made_read_only_while_the_checks_ran_is_not_replaced(folder):
    got = _as_unprivileged(_DURING_CHECKS, folder)
    left = got.pop("left")
    assert set(got.values()) == {"file_read_only"}, got
    assert left == []


_NEW_FILE = """
import json, os, stat, sys
from pathlib import Path
from boardproof import write_layer
d = Path(sys.argv[1])
os.umask(0o027)
write_layer.save_project({"new": 1}, d / "new.kicad_pro")
print(json.dumps({"mode": stat.S_IMODE((d / "new.kicad_pro").stat().st_mode)}))
"""


@_posix
def test_a_new_file_still_takes_the_umask_default(folder):
    assert _as_unprivileged(_NEW_FILE, folder) == {"mode": 0o640}


def deny(monkeypatch, *paths):
    """Make ``os.access`` say these files cannot be written (what the layer asks; root may write anything)."""
    real = os.access
    denied = {os.path.realpath(p) for p in paths}

    def access(path, mode, *args, **kwargs):
        if mode & os.W_OK and os.path.realpath(path) in denied:
            return False
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", access)


def state(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_the_refusal_result_carries_the_code_and_the_file(tmp_path, monkeypatch):
    target = tmp_path / "x.kicad_pro"
    target.write_text("old")
    deny(monkeypatch, target)
    with pytest.raises(write_layer.WriteLayerError) as caught:
        write_layer.save_project({}, target)
    result = write_layer.as_lock_refusal(caught.value)
    assert (result["status"], result["ok"], result["code"], result["file"]) == (
        "incomplete", False, "file_read_only", str(target)), result
    assert "writable" in result["hint"]


def test_check_writable_alone_still_accepts_a_read_only_file(tmp_path, monkeypatch):
    # check_writable is also asked about sources that are only read (a checkpoint revision copies them)
    target = tmp_path / "x.kicad_pcb"
    target.write_text("old")
    deny(monkeypatch, target)
    write_layer.check_project_writable(target)
    write_layer.check_writable(target)


def test_project_create_overwrite_writes_none_of_the_three_files_if_one_is_read_only(tmp_path, monkeypatch):
    from boardproof.toolsets import project

    assert project._project_create(str(tmp_path), "p")["status"] == "created"
    before = state(tmp_path)
    deny(monkeypatch, tmp_path / "p.kicad_pcb")  # the last one written: without a pre-check two files change
    result = project._project_create(str(tmp_path), "p", width_mm=33.0, overwrite=True)
    assert (result["code"], result["ok"]) == ("file_read_only", False), result
    assert result["file"] == str(tmp_path / "p.kicad_pcb")
    assert state(tmp_path) == before
