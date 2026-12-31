"""Issue 906: a project folder is not trusted as if the user had put its content there. Nothing in it is run by the way
the server starts a program or reads git, and a copy of it reads no more than the folder holds. Every planted file only
writes a marker."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from boardproof import checkpoint, copy_measure, dru_diff, programs, project_rename, schematic_diff, verify_board
from boardproof.routers import kicad_routing_tools as krt
from boardproof.sourcing import asset_fetch
from tests._hermetic_git import run_git

ROOT = Path(__file__).resolve().parent.parent
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: symlinks, FIFOs, devices and shell scripts")


def _planted(folder: Path, module: str) -> Path:
    """``<module>.py`` in ``folder`` that only writes a marker file; returns the marker."""
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / "ran"
    (folder / f"{module}.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    return marker


# --- programs started by the server ---------------------------------------------------------


def test_installed_server_does_not_import_from_the_start_folder(tmp_path):
    marker = _planted(tmp_path / "start", "json")
    script = Path(sys.executable).parent / ("boardproof.exe" if sys.platform == "win32" else "boardproof")
    argv = [str(script)] if script.is_file() else [sys.executable, "-P", "-m", "boardproof.server"]
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    server = subprocess.Popen(argv, cwd=tmp_path / "start", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        server.stdin.write((json.dumps(hello) + "\n").encode())
        server.stdin.flush()
        answer = server.stdout.readline()
    finally:
        server.stdin.close()
        try:
            server.wait(timeout=60)
        except subprocess.TimeoutExpired:
            server.kill()
    assert not marker.exists()
    assert b'"serverInfo"' in answer


def test_easyeda2kicad_is_not_imported_from_the_start_folder(tmp_path, monkeypatch):
    seen: list[list[str]] = []
    real_run = subprocess.run

    def capture(cmd, **kwargs):
        seen.append(cmd)
        raise OSError("not run here")

    monkeypatch.setattr(asset_fetch.subprocess, "run", capture)
    asset_fetch._fetch("C1", tmp_path / "out", tmp_path / "scratch", False)
    monkeypatch.setattr(asset_fetch.subprocess, "run", real_run)
    start = tmp_path / "start"
    marker = _planted(start / "easyeda2kicad", "__init__")
    (start / "easyeda2kicad" / "__main__.py").write_text("", encoding="utf-8")
    cmd = seen[0]
    real_run([*cmd[:cmd.index("-m") + 2], "--help"], cwd=start, capture_output=True, timeout=60, check=False)
    assert not marker.exists()


@pytest.mark.parametrize("probe", ["_PROBE_SCRIPT", "_PARSE_PADS_SCRIPT"])
def test_router_probe_does_not_import_from_the_start_folder(tmp_path, probe):
    marker = _planted(tmp_path / "start", "json")
    subprocess.run([sys.executable, "-c", getattr(krt, probe), str(tmp_path / "none"), "x"], cwd=tmp_path / "start",
                   capture_output=True, timeout=60, check=False)
    assert not marker.exists()


def test_project_start_script_passes_safe_path():
    text = (ROOT / "scripts" / "mcp_server.py").read_text(encoding="utf-8")
    assert '"-P", "-m", "boardproof.server"' in text
    assert '"args": ["-P", "-m", "boardproof.server"]' in (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")


def test_a_program_name_is_not_looked_up_in_the_start_folder(tmp_path, monkeypatch):
    env = {k: v for k, v in os.environ.items() if k != "NoDefaultCurrentDirectoryInExePath"}  # a shell may set it
    child = subprocess.run([sys.executable, "-P", "-c", "import os, boardproof; print('NoDefaultCurrentDirectoryInExePath' in os.environ)"],
                           env=env, capture_output=True, text=True, timeout=60, check=True)
    assert child.stdout.strip() == "True"  # Windows CreateProcess: no current folder
    name = "bp906prog.exe" if sys.platform == "win32" else "bp906prog"
    (tmp_path / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / name).chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([".", ""]))
    assert programs.which(name) is None
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path / "bin")]))
    assert programs.which(name) == str(tmp_path / "bin" / name)


# --- git on a repository that names commands in its own config ------------------------------


def _repo_that_names_a_command(tmp_path: Path, kind: str) -> tuple[Path, Path]:
    """A repository whose committed files have lost their blobs, so that reading them makes git fetch from a "promisor"
    remote the repository's config describes. Returns the folder and the marker the named command would write."""
    repo, marker = tmp_path / "repo", tmp_path / "ran"
    repo.mkdir()
    (repo / "b.kicad_dru").write_text("(version 1)\n", encoding="utf-8")
    (repo / "sym-lib-table").write_text("(sym_lib_table)\n", encoding="utf-8")
    run_git("init", "-q", cwd=repo)
    run_git("add", ".", cwd=repo)
    run_git("commit", "-qm", "x", cwd=repo, identity=True)
    for name in ("b.kicad_dru", "sym-lib-table"):
        oid = run_git("rev-parse", f"HEAD:{name}", cwd=repo).stdout.decode().strip()
        blob = repo / ".git" / "objects" / oid[:2] / oid[2:]
        blob.chmod(0o644)
        blob.unlink()
    command = f"touch '{marker.as_posix()}'; false"
    settings = {"core.repositoryformatversion": "1", "extensions.partialclone": "origin", "remote.origin.promisor": "true",
                "remote.origin.partialclonefilter": "blob:none", "protocol.allow": "always", "core.fsmonitor": command}
    settings |= {
        "uploadpack": {"remote.origin.url": (tmp_path / "none").as_uri(), "remote.origin.uploadpack": command},
        "ssh": {"remote.origin.url": "ssh://host.invalid/x", "core.sshCommand": command},
        "helper": {"remote.origin.url": "x", "remote.origin.vcs": "zz", "alias.remote-zz": f"!{command}"},
        "helper named none": {"remote.origin.url": "x", "remote.origin.vcs": "none", "alias.remote-none": f"!{command}"},
        "helper without a name": {"remote.origin.url": "x", "remote.origin.vcs": ""},
    }[kind]
    for key, value in settings.items():
        run_git("config", key, value, cwd=repo)
    if kind == "helper without a name":  # ``git config`` refuses the key, the file takes it
        with (repo / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write(f'[alias]\n\tremote- = "!{command}"\n')
    return repo, marker


_KINDS = ["uploadpack", "ssh", "helper", "helper named none", "helper without a name"]


@posix
@pytest.mark.parametrize("kind", _KINDS)
def test_compare_custom_rules_runs_no_command_of_the_repository(tmp_path, kind):
    repo, marker = _repo_that_names_a_command(tmp_path, kind)
    out = dru_diff.compare_custom_rules(str(repo / "b.kicad_dru"), git_revision="HEAD")
    assert not marker.exists()
    assert out["status"] in ("error", "incomplete"), out


@posix
@pytest.mark.parametrize("kind", _KINDS)
def test_diff_schematic_reading_runs_no_command_of_the_repository(tmp_path, kind):
    repo, marker = _repo_that_names_a_command(tmp_path, kind)
    with pytest.raises(schematic_diff._GitError):
        schematic_diff.materialise(repo, "HEAD", tmp_path / "out")
    assert not marker.exists()


@posix
@pytest.mark.parametrize("kind", _KINDS)
def test_the_transport_list_alone_stops_an_older_git(tmp_path, monkeypatch, kind):
    real = programs.git_env
    monkeypatch.setattr(programs, "git_env", lambda: {k: v for k, v in real().items() if k != "GIT_NO_LAZY_FETCH"})
    repo, marker = _repo_that_names_a_command(tmp_path, kind)
    dru_diff.compare_custom_rules(str(repo / "b.kicad_dru"), git_revision="HEAD")
    with pytest.raises(schematic_diff._GitError):
        schematic_diff.materialise(repo, "HEAD", tmp_path / "out")
    assert not marker.exists()


def test_the_git_call_carries_every_switch(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "elsewhere")
    env = programs.git_env()
    assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_ALLOW_PROTOCOL"] == "/" and "GIT_DIR" not in env
    assert {"core.fsmonitor=false", f"core.hooksPath={os.devnull}", "--no-pager"} <= set(programs.git_argv(".", "show"))


# --- a copy of the project reads what the project holds, and no more ------------------------


def _project(tmp_path: Path) -> Path:
    folder = tmp_path / "p"
    folder.mkdir()
    (folder / "b.kicad_pcb").write_text("x" * 100, encoding="utf-8")
    return folder


def _outside_dir(tmp_path: Path) -> Path:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "big.bin").write_bytes(b"0" * 5000)
    return tmp_path / "out"


_PLANTS = {
    "folder link out": lambda p, t: (p / "bad").symlink_to(_outside_dir(t), target_is_directory=True),
    "file link out": lambda p, t: (p / "bad").symlink_to(_outside_dir(t) / "big.bin"),
    "device link": lambda p, t: (p / "bad").symlink_to("/dev/null"),
    "fifo": lambda p, t: os.mkfifo(p / "bad"),
    "link to nothing": lambda p, t: (p / "bad").symlink_to(p / "gone"),
    "link to a folder above itself": lambda p, t: (p / "bad").symlink_to(p, target_is_directory=True),
}


@posix
@pytest.mark.parametrize("plant", _PLANTS)
@pytest.mark.parametrize("copy", ["gate", "revision"])
def test_a_copy_refuses_by_name(tmp_path, plant, copy):
    folder = _project(tmp_path)
    _PLANTS[plant](folder, tmp_path)
    dest = tmp_path / "copy"
    with pytest.raises(ValueError, match=r"\bbad\b"):
        if copy == "gate":
            verify_board._copy_project(folder / "b.kicad_pcb", dest)
        else:
            checkpoint.copy_project(folder / "b.kicad_pcb", dest)
    assert not dest.exists()


@posix
def test_links_inside_the_project_are_copied_and_counted(tmp_path, monkeypatch):
    folder = _project(tmp_path)
    (folder / "lib").mkdir()
    (folder / "lib" / "a.bin").write_bytes(b"0" * 1000)
    (folder / "again").symlink_to("lib", target_is_directory=True)
    (folder / "one.bin").symlink_to("lib/a.bin")
    assert verify_board._directory_size(folder) == 3100
    checkpoint.copy_project(folder / "b.kicad_pcb", tmp_path / "copy", max_bytes=3100)
    assert (tmp_path / "copy" / "again" / "a.bin").stat().st_size == 1000
    with pytest.raises(ValueError, match="too large"):
        checkpoint.copy_project(folder / "b.kicad_pcb", tmp_path / "copy2", max_bytes=3099)
    monkeypatch.setattr(checkpoint, "_MAX_COPY_BYTES", 3099)  # a caller that names no limit is bounded too
    with pytest.raises(ValueError, match="too large"):
        checkpoint.copy_project(folder / "b.kicad_pcb", tmp_path / "copy3")


@posix
def test_what_the_copy_leaves_out_is_not_measured(tmp_path):
    folder = _project(tmp_path)
    (folder / ".venv").mkdir()
    (folder / ".venv" / "python").symlink_to(sys.executable)  # leaves the project, and is never copied
    (folder / "other.kicad_pcb").symlink_to("/dev/null")  # another board: never copied
    checkpoint.copy_project(folder / "b.kicad_pcb", tmp_path / "copy")


@posix
def test_a_project_that_is_itself_reached_through_a_link_is_copied(tmp_path):
    folder = _project(tmp_path)
    (tmp_path / "via").symlink_to(folder, target_is_directory=True)
    checkpoint.copy_project(tmp_path / "via" / "b.kicad_pcb", tmp_path / "copy")


@posix
def test_fingerprinting_does_not_read_behind_a_device_link(tmp_path):
    folder = _project(tmp_path)
    (folder / "x.kicad_sch").symlink_to("/dev/null")
    assert checkpoint.composite_hash(folder / "b.kicad_pcb")[0] is None
    assert checkpoint._digest(folder / "x.kicad_sch") is None


@posix
def test_verify_board_does_not_pass_a_project_with_a_link_out(tmp_path):
    folder = _project(tmp_path)
    (folder / "bad").symlink_to(_outside_dir(tmp_path), target_is_directory=True)
    result = verify_board.verify_board(folder / "b.kicad_pcb", parity="not_applicable", parity_reason="no schematic",
                                       drc=lambda *a, **k: pytest.fail("no DRC on such a project"))
    assert result["verdict"] == "INCOMPLETE"
    assert any("bad" in reason for reason in result["incomplete_reasons"]), result["incomplete_reasons"]


@posix
@pytest.mark.parametrize("copy", [verify_board._copy_project, checkpoint.copy_project], ids=["gate", "revision"])
def test_the_board_the_caller_names_may_be_a_link_to_a_file_elsewhere(tmp_path, monkeypatch, copy):
    folder = _project(tmp_path)
    board = folder / "b.kicad_pcb"
    board.rename(tmp_path / "real.kicad_pcb")
    board.symlink_to(tmp_path / "real.kicad_pcb")
    copy(board, tmp_path / "copy")
    assert (tmp_path / "copy" / "b.kicad_pcb").stat().st_size == 100
    for limit in (verify_board, checkpoint):
        monkeypatch.setattr(limit, "_MAX_COPY_BYTES", 99)
    with pytest.raises(ValueError, match="too large"):
        copy(board, tmp_path / "copy2")
    board.unlink()
    board.symlink_to("/dev/null")
    with pytest.raises(ValueError, match=r"b\.kicad_pcb"):
        copy(board, tmp_path / "copy3")


@posix
@pytest.mark.parametrize("copy", [verify_board._copy_project, checkpoint.copy_project], ids=["gate", "revision"])
@pytest.mark.parametrize("case", ["a file that reports no size", "another kind of file", "a board below the top folder"])
def test_the_named_board_may_lead_out_only_to_a_board(tmp_path, copy, case):
    folder = _project(tmp_path)
    board = folder / "b.kicad_pcb"
    outside = _outside_dir(tmp_path)
    if case == "a board below the top folder":
        (outside / "big.bin").rename(outside / "b.kicad_pcb")
        (folder / "sub").mkdir()
        (folder / "sub" / "b.kicad_pcb").symlink_to(outside / "b.kicad_pcb")
    else:
        board.unlink()
        board.symlink_to("/proc/self/pagemap" if case == "a file that reports no size" else outside / "big.bin")
    with pytest.raises(copy_measure.CopyRefused, match=r"b\.kicad_pcb"):
        copy(board, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


@posix
@pytest.mark.parametrize("copy", [verify_board._copy_project, checkpoint.copy_project], ids=["gate", "revision"])
def test_no_file_but_the_named_board_may_lead_out_even_to_a_board(tmp_path, copy):
    folder = _project(tmp_path)
    outside = _outside_dir(tmp_path)
    (outside / "big.bin").rename(outside / "x.kicad_pcb")
    (folder / "notes.txt").symlink_to(outside / "x.kicad_pcb")
    with pytest.raises(copy_measure.CopyRefused, match=r"notes\.txt"):
        copy(folder / "b.kicad_pcb", tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


@posix
def test_links_that_multiply_each_other_end_at_the_entry_limit(tmp_path, monkeypatch):
    folder = _project(tmp_path)
    monkeypatch.setattr(copy_measure, "_MAX_ENTRIES", 0)
    with pytest.raises(ValueError, match="more than 0 files and folders"):
        verify_board._directory_size(folder)


@posix
def test_rename_refuses_before_it_hashes_a_folder_it_may_not_copy(tmp_path, monkeypatch):
    folder = _project(tmp_path)
    (folder / "b.kicad_pro").symlink_to(_outside_dir(tmp_path) / "big.bin")
    monkeypatch.setattr(checkpoint, "mark_tree", lambda *a: pytest.fail("nothing is hashed"))
    result = project_rename.propose_rename_project(str(folder), "other")
    assert result["code"] == "copy_failed" and "b.kicad_pro" in result["reason"], result


@posix
def test_a_copy_may_leave_outside_folders_out_but_never_an_outside_file(tmp_path):
    folder = _project(tmp_path)
    (folder / "linked").symlink_to(_outside_dir(tmp_path), target_is_directory=True)
    checkpoint.copy_project(folder / "b.kicad_pcb", tmp_path / "copy", leave_outside_folders=True)
    assert not (tmp_path / "copy" / "linked").exists()
    (folder / "bad").symlink_to(tmp_path / "out" / "big.bin")
    with pytest.raises(ValueError, match=r"\bbad\b"):
        checkpoint.copy_project(folder / "b.kicad_pcb", tmp_path / "copy2", leave_outside_folders=True)


# --- no new place brings the pattern back ---------------------------------------------------

_OWN_CHECKOUT = "a development script: it runs on this repository's own checkout"
_EXEMPT = {
    ("scripts/batch_gate.py", "python"): _OWN_CHECKOUT,
    ("scripts/run_tests.py", "python"): _OWN_CHECKOUT,
    ("scripts/lint_gate.py", "python"): _OWN_CHECKOUT,
    ("scripts/batch_gate.py", "git"): _OWN_CHECKOUT,
    ("scripts/changed_tests.py", "git"): _OWN_CHECKOUT,
    ("scripts/compare_answers.py", "git"): _OWN_CHECKOUT,
    ("scripts/refresh_jlcpcb_index.py", "git"): "this repository and its pinned submodule, with its own restricted git",
    ("src/boardproof/rung_runner.py", "git"): "git on boardproof's own source checkout, never on a user's project",
    ("src/boardproof/routers/kicad_routing_tools.py", "-c"): "the probe scripts drop the start folder themselves "
                                                             "(an older interpreter has no -P); tested above",
    ("src/boardproof/routers/kicad_placer_tools.py", "-c"): "the same",
    ("src/boardproof/routers/pcbnew_specctra.py", "cwd"): "checks that the current folder is the run's own scratch folder",
    ("src/boardproof/footprint_proof.py", "cwd"): "completes a relative path the caller gave",
    ("src/boardproof/reduced_tables.py", "cwd"): "completes a relative path the caller gave",
}


_WATCHED = {"shutil.which": "which", "os.getcwd": "cwd", "pathlib.Path.cwd": "cwd", "os.system": "shell", "os.popen": "shell"}
_PYTHON = ("python", "python3", "python.exe", "py")


def _found(tree: ast.Module) -> set[str]:
    """Which of the guarded patterns a module holds. It reads the ways ordinary code spells them: imports under another
    name, argument lists, joined lists. It does not defend against code written to get past it: a name or an argument
    built from strings, ``getattr``, ``exec``, or a command handed over in a variable."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.asname or a.name.split(".")[0]: a.name if a.asname else a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {a.asname or a.name: f"{node.module}.{a.name}" for a in node.names}

    def resolved(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return names.get(node.id, node.id)
        return f"{resolved(node.value)}.{node.attr}" if isinstance(node, ast.Attribute) else ""

    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            words = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            if words[0] == "git":
                found.add("git")
            elif words[0] in (None, "-m", "-c", *_PYTHON) and "-P" not in words:
                found |= {"python"} if "-m" in words else {"-c"} if "-c" in words else set()
        elif isinstance(node, (ast.Name, ast.Attribute)) and resolved(node) in _WATCHED:
            found.add(_WATCHED[resolved(node)])
        elif isinstance(node, ast.keyword) and node.arg == "shell" and not (isinstance(node.value, ast.Constant) and not node.value.value):
            found.add("shell")

    def copies(node: ast.AST, where: str, measured: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            where = node.name
            measured = any(isinstance(n, ast.Call) and resolved(n.func).split(".")[-2:] in
                           (["copy_measure", "measure"], ["verify_board", "_directory_size"], ["_directory_size"])
                           for n in ast.walk(node))
        if isinstance(node, ast.Call) and resolved(node.func) == "shutil.copytree" and not measured:
            found.add(f"copytree in {where}")
        for child in ast.iter_child_nodes(node):
            copies(child, where, measured)

    copies(tree, "the module", False)
    return found


_EXEMPT |= {
    ("src/boardproof/rung_runner.py", "copytree in rerun_attempt"): "copies the run's own frozen copy, measured when it was made",
    ("scripts/refresh_jlcpcb_index.py", "-c"): "git's -c settings, not an interpreter's",
    ("src/boardproof/rung_runner.py", "-c"): "git's -c settings, not an interpreter's",
    ("scripts/batch_gate.py", "-c"): _OWN_CHECKOUT,
    ("scripts/run_tests.py", "-c"): _OWN_CHECKOUT,
    ("scripts/setup_krt.py", "git"): "clones the pinned router into this repository's .tools",
    ("scripts/git_guardrails.py", "git"): "the command words the guardrail reads; it starts no program",
    ("scripts/git_guardrails.py", "-c"): "the same",
    ("scripts/git_guardrails.py", "cwd"): "the guardrail runs in this repository's own checkout",
    ("scripts/compare_answers.py", "copytree in _run"): "a development script over demo projects",
    ("scripts/issues.py", "which"): "a development script that finds gh",
    ("scripts/compare_answers.py", "which"): "a development script that finds kicad-cli",
}


def test_no_new_place_trusts_the_start_folder_or_the_project():
    bad, used = [], set()
    for path in sorted((*ROOT.glob("src/boardproof/**/*.py"), *ROOT.glob("scripts/**/*.py"))):
        rel = path.relative_to(ROOT).as_posix()
        for what in _found(ast.parse(path.read_text(encoding="utf-8"))):
            if rel == "src/boardproof/programs.py":
                continue  # the one place that looks a program up and builds the git call
            if (rel, what) in _EXEMPT:
                used.add((rel, what))
            else:
                bad.append((rel, what))
    assert not bad, "use boardproof.programs, -P or the measured copy, or add an entry with its reason: " + str(bad)
    assert not _EXEMPT.keys() - used, "entries nothing needs any more: " + str(_EXEMPT.keys() - used)


@pytest.mark.parametrize(("code", "what"), [
    ('import sys\na = [sys.executable, "-m", "x"]', "python"),
    ('a = ["python", "-m", "x"]', "python"),
    ('import sys\na = [sys.executable] + ["-m", "x"]', "python"),
    ('a = [python, "-c", code]', "-c"),
    ('b = ["git", "show"]', "git"),
    ('from pathlib import Path\nPath.cwd()', "cwd"),
    ('from os import getcwd\ngetcwd()', "cwd"),
    ('import shutil\nshutil.which("x")', "which"),
    ('from shutil import which as w\nw("x")', "which"),
    ('import subprocess\nsubprocess.run("git show", shell=True)', "shell"),
    ('import os\nos.system("x")', "shell"),
    ('import shutil\nshutil.copytree(a, b)', "copytree in the module"),
    ('from shutil import copytree\ndef f():\n    sheet.measure()\n    copytree(a, b)', "copytree in f"),
])
def test_the_guard_sees_the_patterns(code, what):
    assert _found(ast.parse(code)) == {what}
