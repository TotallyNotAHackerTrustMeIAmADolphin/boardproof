"""No subprocess call in ``src/`` decodes with the platform default (issue 500).

On a German Windows the default codec is cp1252, which garbles UTF-8 and raises on the five bytes
it leaves undefined. The guard below reads every module under ``src/`` and fails closed: a call is
accepted only when it is proven to return bytes, or to name UTF-8 with a non-strict error handler.
The behaviour tests force the cp1252 default on any platform and read the result back.

The guard catches mistakes; it is not a defence against evasion. It reads source text, so code
written to get round it does, for example by: ``exec`` or ``eval``; ``getattr`` on ``os`` or on
a module object; dunder access (``os.__dict__``, ``__builtins__``, ``__subclasses__``); frame
access (``sys._getframe``, a traceback's ``f_globals``); a module name computed for
``importlib.import_module``, ``__import__`` or ``sys.modules``; ``ctypes``; a third-party library
that starts a process itself; a pipe's file descriptor reopened with ``open`` or ``os.fdopen``;
or an encoding held in a variable.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"

_SPAWNERS = {"run", "Popen", "call", "check_call", "check_output"}
# Members of ``subprocess`` that start no process. Anything not named here or above is refused.
_INERT = {
    "PIPE", "DEVNULL", "STDOUT", "TimeoutExpired", "SubprocessError", "CalledProcessError",
    "CompletedProcess", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW",
}
_TEXT_MODE = {"text", "universal_newlines", "encoding", "errors"}
_NON_STRICT = {"replace", "backslashreplace", "surrogateescape"}
_OS_SPAWN_PREFIXES = ("system", "popen", "spawn", "posix_spawn", "exec", "startfile", "fork")
_BANNED_MODULES = {"multiprocessing", "pty", "commands"}
# Names that hand out the platform's default codec, and the codec names that mean it.
_LOCALE_NAMES = {"getpreferredencoding", "getencoding", "getdefaultlocale", "getlocale", "text_encoding"}
_LOCALE_CODECS = {"locale", "mbcs", "oem", "ansi"}


def decoding_violations(source: str) -> list[str]:
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    annotations: set[int] = set()
    for node in ast.walk(tree):
        for field in ("annotation", "returns"):
            value = getattr(node, field, None)
            if isinstance(value, ast.AST):
                annotations |= {id(n) for n in ast.walk(value)}
    os_names = {"os"}
    shared_git = _imports_the_shared_programs(tree)
    hits: list[str] = []

    def hit(node: ast.AST, why: str) -> None:
        hits.append(f"line {node.lineno}: {why}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in _BANNED_MODULES:
                    hit(node, f"import {a.name}")
                if a.name == "subprocess" and a.asname:
                    hit(node, "subprocess imported under another name")
                if a.name == "os" and a.asname:
                    os_names.add(a.asname)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "subprocess" or module.split(".")[0] in _BANNED_MODULES:
                hit(node, f"from {module} import (write 'import subprocess')")
            for a in node.names:
                if a.name == "subprocess" or (module == "os" and a.name.startswith(_OS_SPAWN_PREFIXES)):
                    hit(node, f"from {module} import {a.name}")

    for node in ast.walk(tree):
        hits.extend(f"line {node.lineno}: {why}" for why in _codec_problems(node, parents, annotations))
        if isinstance(node, ast.Constant) and node.value == "subprocess":
            hit(node, "the module named in a string (dynamic import)")
        if isinstance(node, ast.Name) and node.id == "subprocess":
            if not isinstance(parents.get(node), ast.Attribute):
                hit(node, "the subprocess module used as a value")
        if not isinstance(node, ast.Attribute):
            continue
        owner = node.value.id if isinstance(node.value, ast.Name) else None
        if node.attr == "subprocess":
            hit(node, f"subprocess reached through {ast.unparse(node.value)}")
        if node.attr.startswith("create_subprocess") or node.attr in {"subprocess_exec", "subprocess_shell"}:
            hit(node, f"asyncio process call {node.attr}")
        if owner in os_names and node.attr.startswith(_OS_SPAWN_PREFIXES):
            hit(node, f"os.{node.attr} starts a process")
        if owner != "subprocess" or node.attr in _INERT:
            continue
        if node.attr == "Popen" and id(node) in annotations:
            continue
        call = parents.get(node)
        if node.attr not in _SPAWNERS or not (isinstance(call, ast.Call) and call.func is node):
            hit(node, f"subprocess.{node.attr} is not a direct run/Popen/call/check_call/check_output call")
            continue
        hits.extend(f"line {call.lineno}: {why}" for why in _call_problems(call, shared_git))
    return hits


def _codec_arguments(call: ast.Call) -> list[ast.expr]:
    """The expressions ``call`` uses as a codec: ``encoding=``, ``x.decode(c)``, ``str(b, c)``
    and ``codecs.decode(b, c)``."""
    found = [k.value for k in call.keywords if k.arg == "encoding"]
    func = call.func
    if isinstance(func, ast.Name) and func.id == "str":
        return found + call.args[1:2]
    if isinstance(func, ast.Attribute) and func.attr == "decode":
        owner = func.value.id if isinstance(func.value, ast.Name) else None
        return found + (call.args[1:2] if owner == "codecs" else call.args[:1])
    return found


def _codec_problems(node: ast.AST, parents: dict, annotations: set[int]) -> list[str]:
    """Decoding with the platform default outside a subprocess call: a wrapper around a pipe, or
    the locale's codec asked for by name."""
    if isinstance(node, ast.ImportFrom):
        if any(a.name == "*" for a in node.names):
            return [f"from {node.module} import * hides the names"]
        if node.module == "codecs":
            return ["from codecs import (write 'import codecs')"]
        return [f"from {node.module} import {a.name}" for a in node.names if a.name in _LOCALE_NAMES | {"TextIOWrapper"}]
    name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
    if name in _LOCALE_NAMES:
        return [f"{name} is the platform default codec"]
    if name == "TextIOWrapper" and id(node) not in annotations:
        call = parents.get(node)
        kw = {k.arg: k.value for k in call.keywords} if isinstance(call, ast.Call) and call.func is node else {}
        values = [v.value if isinstance(v, ast.Constant) else None for v in (kw.get("encoding"), kw.get("errors"))]
        if values[0] != "utf-8" or values[1] not in _NON_STRICT - {"surrogateescape"}:
            return ['TextIOWrapper without encoding="utf-8" and a non-strict errors=']
    if isinstance(node, ast.Call):
        return [f"the codec {c.value!r} is the platform default" for c in _codec_arguments(node)
                if isinstance(c, ast.Constant) and c.value in _LOCALE_CODECS]
    return []


def _call_problems(call: ast.Call, shared_git: bool) -> list[str]:
    if len(call.args) > 1 or any(isinstance(a, ast.Starred) for a in call.args):
        return ["only the argv may be positional (an encoding could hide in the others)"]
    if any(k.arg is None for k in call.keywords):
        return ["** unpacking hides the keywords"]
    kw = {k.arg: k.value for k in call.keywords}
    if not _TEXT_MODE & kw.keys():
        return []  # bytes in, bytes out

    def literal(name: str) -> object:
        value = kw.get(name)
        return value.value if isinstance(value, ast.Constant) else None

    problems = []
    if literal("encoding") != "utf-8":
        problems.append('text mode without encoding="utf-8"')
    if literal("errors") not in _NON_STRICT:
        problems.append("text mode without a non-strict errors= handler")
    if literal("errors") == "surrogateescape" and not _prints_a_git_path(call, shared_git):
        problems.append("surrogateescape is only for the path git rev-parse prints")
    return problems


def _imports_the_shared_programs(tree: ast.Module) -> bool:
    """``programs`` in this module is ``boardproof.programs``: every import of that name is ``from boardproof import
    programs``, there is at least one, and no other node binds the name (a variable, argument, function, class,
    ``except ... as``, ``match`` capture) or assigns to an attribute of it."""
    good = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if (a.asname or a.name.split(".")[0]) != "programs":
                    continue
                if not (isinstance(node, ast.ImportFrom) and node.module == "boardproof" and not node.level
                        and a.name == "programs" and a.asname is None):
                    return False
                good = True
        elif isinstance(node, ast.Name) and node.id == "programs" and not isinstance(node.ctx, ast.Load):
            return False
        elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            if isinstance(node.value, ast.Name) and node.value.id == "programs":
                return False
        elif not isinstance(node, ast.alias) and "programs" in (getattr(node, f, None) for f in ("name", "arg", "rest")):
            return False
    return good


def _is_the_shared_git_path_call(argv: ast.expr | None) -> bool:
    """Exactly ``programs.git_argv(<folder>, "rev-parse", "--show-toplevel")``."""
    if not (isinstance(argv, ast.Call) and isinstance(argv.func, ast.Attribute) and argv.func.attr == "git_argv"
            and isinstance(argv.func.value, ast.Name) and argv.func.value.id == "programs"):
        return False
    if argv.keywords or len(argv.args) != 3 or isinstance(argv.args[0], ast.Starred):
        return False
    return [a.value if isinstance(a, ast.Constant) else None for a in argv.args[1:]] == ["rev-parse", "--show-toplevel"]


def _prints_a_git_path(call: ast.Call, shared_git: bool) -> bool:
    """A ``git ... rev-parse --show-toplevel`` run, written as a literal list or as the shared git call: its output is a
    path used again."""
    argv = call.args[0] if call.args else None
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "run"):
        return False
    if shared_git and _is_the_shared_git_path_call(argv):
        return True
    if not isinstance(argv, ast.List):
        return False
    words = [e.value if isinstance(e, ast.Constant) else None for e in argv.elts]
    return words[:1] == ["git"] and words[-2:] == ["rev-parse", "--show-toplevel"]


def test_every_subprocess_call_in_src_names_its_decoding() -> None:
    files = sorted(SRC.rglob("*.py"))
    assert len(files) > 50 and any(f.name == "rung_runner.py" for f in files)
    found = {
        f.relative_to(SRC).as_posix(): hits
        for f in files
        if (hits := decoding_violations(f.read_text(encoding="utf-8")))
    }
    assert found == {}


_SHARED = ("import subprocess\nfrom boardproof import programs\n"
           "subprocess.run({}, encoding='utf-8', errors='surrogateescape')")
_TOP = "programs.git_argv(p, 'rev-parse', '--show-toplevel')"


@pytest.mark.parametrize("snippet", [
    "import subprocess\nsubprocess.run(a, text=True)",
    "import subprocess\nsubprocess.run(a, universal_newlines=True)",
    "import subprocess\nsubprocess.run(a, errors='replace')",
    "import subprocess\nsubprocess.run(a, encoding='utf-8')",
    "import subprocess\nsubprocess.run(a, text=True, encoding='utf-8', errors='strict')",
    "import subprocess\nsubprocess.run(a, encoding='cp1252', errors='replace')",
    "import subprocess\nsubprocess.run(a, encoding=enc, errors='replace')",
    "import subprocess\nsubprocess.Popen(a, text=True)",
    "import subprocess\nsubprocess.check_output(a, text=True)",
    "import subprocess\nsubprocess.run(a, **opts)",
    "import subprocess\nsubprocess.run(*a)",
    "import subprocess\nsubprocess.Popen(a, -1, None)",
    "import subprocess\nsubprocess.getoutput('x')",
    "import subprocess\nsubprocess.getstatusoutput('x')",
    "import subprocess\nrunner = subprocess.run",
    "import subprocess\nf(subprocess.Popen)",
    "import subprocess\ns = subprocess\ns.run(a, text=True)",
    "import subprocess\ngetattr(subprocess, 'run')(a)",
    "import subprocess as sp\nsp.run(a)",
    "from subprocess import run",
    "from subprocess import PIPE",
    "from boardproof.kicad_cli import subprocess",
    "from boardproof import kicad_cli\nkicad_cli.subprocess.run(a, text=True)",
    "import importlib\nimportlib.import_module('subprocess').run(a)",
    "import os\nos.system('x')",
    "import os\nos.popen('x').read()",
    "import os as o\no.spawnv(0, a, b)",
    "from os import popen",
    "import asyncio\nasyncio.create_subprocess_exec('x')",
    "import multiprocessing",
    "from multiprocessing import Process",
    "import pty",
    "import subprocess\nsubprocess.run(a, encoding='utf-8', errors='surrogateescape')",
    "import subprocess\nsubprocess.run(['git', 'log'], encoding='utf-8', errors='surrogateescape')",
    "import subprocess\nsubprocess.run(['x', '--show-toplevel'], encoding='utf-8', errors='surrogateescape')",
    "import subprocess\nsubprocess.Popen(['git', '--show-toplevel'], encoding='utf-8', errors='surrogateescape')",
    "import io\nio.TextIOWrapper(p.stdout)",
    "import io\nio.TextIOWrapper(p.stdout, encoding='utf-8')",
    "from io import TextIOWrapper\nTextIOWrapper(p.stdout, errors='replace')",
    "import io\nw = io.TextIOWrapper",
    "import locale\nb.decode(locale.getpreferredencoding(False))",
    "import locale\nlocale.getencoding()",
    "from locale import getpreferredencoding",
    "import locale\nlocale.getdefaultlocale()",
    "import io\nio.text_encoding(None)",
    "import subprocess\nsubprocess.run(['x', 'rev-parse', '--show-toplevel'], encoding='utf-8', errors='surrogateescape')",
    "import subprocess\nsubprocess.check_output(['git', 'rev-parse', '--show-toplevel'], encoding='utf-8', errors='surrogateescape')",
    "import io\nio.TextIOWrapper(p.stdout, errors='replace')",
    "from io import TextIOWrapper",
    "str(b, 'mbcs')",
    "str(b, encoding='oem')",
    "import codecs\ncodecs.decode(b, 'mbcs')",
    "from codecs import decode",
    "from os import *",
    "from io import *",
    "open(f, encoding='locale')",
    "b.decode(encoding='mbcs')",
    "b.decode('oem')",
    *(_SHARED.format(argv) for argv in (
        "programs.git_argv(p, 'log')",
        "programs.git_argv(p, 'rev-parse', 'HEAD')",
        "programs.git_argv(p, 'log', 'rev-parse', '--show-toplevel')",
        "programs.git_argv(p, 'rev-parse', '--show-toplevel', 'x')",
        "programs.git_argv(*p, 'rev-parse', '--show-toplevel')",
        "programs.git_argv(p, *a)",
        "other.git_argv(p, 'rev-parse', '--show-toplevel')",
        "git_argv(p, 'rev-parse', '--show-toplevel')",
        "programs.other(p, 'rev-parse', '--show-toplevel')",
    )),
    _SHARED.replace("from boardproof import programs", "import programs").format(_TOP),
    _SHARED.replace("from boardproof import programs", "from other import programs").format(_TOP),
    _SHARED.replace("from boardproof import programs", "from boardproof import programs\nprograms = x").format(_TOP),
    _SHARED.replace("from boardproof import programs\n", "").format(_TOP),
    _SHARED.replace("subprocess.run", "subprocess.check_output").format(_TOP),
    *(_SHARED.replace("from boardproof import programs", "from boardproof import programs\n" + more).format(_TOP) for more in (
        "from boardproof import dru as programs",
        "import programs.evil",
        "programs.git_argv = other",
        "try:\n    pass\nexcept E as programs:\n    pass",
        "def f(programs):\n    pass",
        "def programs():\n    pass",
        "match x:\n    case programs:\n        pass",
        "match x:\n    case {{**programs}}:\n        pass",
    )),
    _SHARED.replace("from boardproof import programs", "from boardproof import dru as programs").format(_TOP),
])
def test_the_guard_refuses_what_it_cannot_prove(snippet) -> None:
    assert decoding_violations(snippet) != []


@pytest.mark.parametrize("snippet", [
    "import subprocess\nsubprocess.run(a, capture_output=True, timeout=1)",
    "import subprocess\nsubprocess.run(a, encoding='utf-8', errors='replace')",
    "import subprocess\nsubprocess.run(['git', 'rev-parse', '--show-toplevel'], encoding='utf-8', errors='surrogateescape')",
    "import io\nio.TextIOWrapper(p.stdout, encoding='utf-8', errors='replace')",
    "import subprocess\ndef f(p: subprocess.Popen) -> subprocess.CompletedProcess[str]:\n    pass",
    "import subprocess\ntry:\n    pass\nexcept subprocess.TimeoutExpired:\n    pass",
    "import os\nos.path.join('a', 'b')",
    _SHARED.format(_TOP),
])
def test_the_guard_accepts_the_safe_forms(snippet) -> None:
    assert decoding_violations(snippet) == []


# --- behaviour: a German Windows' default codec, forced on any platform --------------------

# "Á" is UTF-8 c3 81, and cp1252 leaves 0x81 undefined: the platform default raises on it.
NAME = "Ábc-Ö"


@pytest.fixture
def cp1252(monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")


def _repo(tmp_path: Path, monkeypatch) -> Path:
    from tests import _hermetic_git as hg

    hg.apply_hermetic_env(monkeypatch)  # the code under test runs git with the inherited environment
    repo = tmp_path / NAME
    repo.mkdir()
    hg.run_git("init", "-q", cwd=repo)
    (repo / "rules.txt").write_text("first text\n", encoding="utf-8")
    hg.run_git("add", "-A", cwd=repo)
    hg.run_git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x", cwd=repo)
    return repo


def test_git_repo_state_reads_a_non_ascii_checkout(tmp_path, monkeypatch, cp1252) -> None:
    """Official or dirty is decided here: a clean tree stays clean, a changed one stays dirty."""
    from boardproof import rung_runner

    repo = _repo(tmp_path, monkeypatch)
    state = rung_runner._git_repo_state(repo)
    assert state["dirty"] is False and len(state["commit"]) == 40
    (repo / f"{NAME}.txt").write_text("x\n", encoding="utf-8")
    assert rung_runner._git_repo_state(repo)["dirty"] is True


def test_dru_diff_reads_a_file_in_a_non_ascii_checkout(tmp_path, monkeypatch, cp1252) -> None:
    from boardproof import dru_diff

    repo = _repo(tmp_path, monkeypatch)
    text, source, problem = dru_diff._git_text(repo / "rules.txt", "HEAD")
    assert (text, source, problem) == ("first text\n", "HEAD:rules.txt", None)


# --- official or dirty: anything git did not prove reads as dirty --------------------------


def _state(repo: Path) -> dict:
    from boardproof import rung_runner

    return rung_runner._git_repo_state(repo)


def test_a_corrupted_index_does_not_hide_a_change(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    (repo / "rules.txt").write_text("changed\n", encoding="utf-8")
    (repo / ".git" / "index").write_bytes(b"not an index")
    assert _state(repo)["dirty"] is True


@pytest.mark.parametrize("command", ["ls-tree", "ls-files"])
def test_a_git_step_that_fails_silently_reads_as_dirty(tmp_path, monkeypatch, command) -> None:
    repo = _repo(tmp_path, monkeypatch)
    real_run = subprocess.run

    def fail(argv, **kwargs):
        if command in argv:
            argv = [sys.executable, "-c", "raise SystemExit(1)"]
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail)
    assert _state(repo) == {"commit": None, "dirty": True}


def test_a_repository_without_a_commit_reads_as_dirty(tmp_path, monkeypatch) -> None:
    """``rev-parse HEAD`` fails there but prints the word HEAD, which read as a commit."""
    from tests import _hermetic_git as hg

    hg.apply_hermetic_env(monkeypatch)
    hg.run_git("init", "-q", cwd=tmp_path)
    assert _state(tmp_path) == {"commit": None, "dirty": True}


def test_a_repository_setting_cannot_hide_untracked_files(tmp_path, monkeypatch) -> None:
    from tests import _hermetic_git as hg

    repo = _repo(tmp_path, monkeypatch)
    hg.run_git("config", "status.showUntrackedFiles", "no", cwd=repo)
    (repo / "new.py").write_text("x\n", encoding="utf-8")
    assert _state(repo)["dirty"] is True


def test_a_repository_setting_cannot_hide_a_changed_submodule(tmp_path, monkeypatch) -> None:
    from tests import _hermetic_git as hg

    repo = _repo(tmp_path, monkeypatch)
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    child = tmp_path / "child"
    child.mkdir()
    hg.run_git("init", "-q", cwd=child)
    hg.run_git(*identity, "commit", "-q", "--allow-empty", "-m", "x", cwd=child)
    hg.run_git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(child), "sub", cwd=repo)
    hg.run_git(*identity, "commit", "-q", "-m", "sub", cwd=repo)
    hg.run_git("config", "diff.ignoreSubmodules", "all", cwd=repo)
    hg.run_git("config", "submodule.sub.ignore", "all", cwd=repo)
    assert _state(repo)["dirty"] is False
    (repo / "sub" / "new.py").write_text("x\n", encoding="utf-8")
    assert _state(repo)["dirty"] is True


def test_a_git_step_that_warns_reads_as_dirty(tmp_path, monkeypatch) -> None:
    """git exits 0 when it could not open a directory, and only says so on stderr."""
    repo = _repo(tmp_path, monkeypatch)
    real_run = subprocess.run

    def warn(argv, **kwargs):
        done = real_run(argv, **kwargs)
        if "ls-files" in argv:
            done.stderr = b"warning: could not open directory 'x/': Permission denied\n"
        return done

    monkeypatch.setattr(subprocess, "run", warn)
    assert _state(repo)["dirty"] is True


# A path that is not UTF-8 is faked in git's output, so this runs on every platform.


def _git_printing(monkeypatch, toplevel: bytes) -> list:
    """Fake git: ``--show-toplevel`` really prints ``toplevel``; later calls record the folder they are given (``-C``,
    else ``cwd``)."""
    real_run = subprocess.run
    cwds: list = []

    def fake(argv, **kwargs):
        if "--show-toplevel" in argv:
            kwargs.pop("cwd", None)
            code = f"import sys; sys.stdout.buffer.write({toplevel!r} + b'\\n')"
            return real_run([sys.executable, "-c", code], **kwargs)
        cwds.append(Path(argv[argv.index("-C") + 1]) if "-C" in argv else kwargs["cwd"])
        text = "encoding" in kwargs
        out = "" if "status" in argv else "0" * 40
        return subprocess.CompletedProcess(argv, 0, out if text else b"old", "" if text else b"")

    monkeypatch.setattr(subprocess, "run", fake)
    return cwds


def test_dru_diff_keeps_the_bytes_of_the_top_level(tmp_path, monkeypatch) -> None:
    from boardproof import dru_diff

    cwds = _git_printing(monkeypatch, str(tmp_path).encode("utf-8") + b"/r\xff")
    root = Path(str(tmp_path) + "/r\udcff")
    text, source, problem = dru_diff._git_text(root / "rules.txt", "HEAD")
    assert (text, source, problem) == ("old", "HEAD:rules.txt", None)
    assert cwds == [root.resolve()]


@pytest.mark.parametrize("render", ["pages", "regions"])
def test_the_png_worker_child_speaks_utf8(tmp_path, monkeypatch, cp1252, render) -> None:
    """``-I`` ignores PYTHONUTF8, so the flag has to be on the command line of both renderers."""
    from boardproof import png_render

    run_child = png_render._run_child
    seen = []
    monkeypatch.setattr(png_render, "_run_child", lambda cmd: (seen.append(cmd), ("", "not run"))[1])
    if render == "pages":
        with pytest.raises(png_render.PngRenderError):
            png_render.render_pdf_pages("x.pdf", tmp_path, "s", 72)
    else:
        png_render.render_pdf_regions("x.pdf", [(1, None)], 72)
    [cmd] = seen
    flags = cmd[:cmd.index(next(a for a in cmd if a.endswith("_worker.py")))]
    code = "import sys; print(sys.flags.utf8_mode, sys.flags.isolated, 'Ábc-Ö')"
    assert run_child([*flags, "-c", code]) == ("1 1 Ábc-Ö\n", None)
    _, fault = run_child([*flags, "-c", "raise SystemExit('Ábc-Ö')"])
    assert fault.endswith("Ábc-Ö")


def test_the_easyeda2kicad_child_speaks_utf8(tmp_path, monkeypatch, cp1252) -> None:
    from boardproof.sourcing import asset_fetch

    real_run = subprocess.run

    def child(cmd, *args, **kwargs):
        code = "import sys; sys.stderr.write('Ábc-Ö'); sys.exit(1)"
        return real_run([sys.executable, "-c", code], *args, **kwargs)

    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")  # a user's setting must not win over the parent's decoding
    monkeypatch.setattr(asset_fetch.subprocess, "run", child)
    result = asset_fetch.fetch_part_assets("C2040", tmp_path)
    assert result["reason"] == "Ábc-Ö"


@pytest.mark.parametrize("windows", [True, False], ids=["tasklist", "ps"])
def test_the_lock_process_list_survives_any_codepage_byte(monkeypatch, cp1252, windows) -> None:
    """tasklist prints in the OEM codepage; 0x81 is u-umlaut there and undefined in cp1252."""
    from boardproof import kicad_lock

    line = b'"pcbnew.exe","42"\r\n"B\x81ro.exe","43"\r\n' if windows else b"pcbnew\nB\x81ro\n"
    real_run = subprocess.run

    def child(argv, **kwargs):
        kwargs.pop("creationflags", None)
        return real_run([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({line!r})"], **kwargs)

    monkeypatch.setattr(kicad_lock.subprocess, "run", child)
    assert kicad_lock.kicad_processes_running(windows=windows) == ["pcbnew.exe" if windows else "pcbnew"]


@pytest.mark.parametrize("windows", [True, False], ids=["tasklist", "ps"])
@pytest.mark.parametrize("lead", [b"\xc3\x85", b"\x85", b"\xa0"], ids=["utf8_A_ring", "byte_85", "byte_a0"])
def test_a_byte_above_ascii_never_turns_another_name_into_kicad(monkeypatch, windows, lead) -> None:
    from boardproof import kicad_lock

    line = b'"' + lead + b'pcbnew.exe","42"\r\n' if windows else lead + b"pcbnew\n"

    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=line, stderr=b"")

    monkeypatch.setattr(kicad_lock.subprocess, "run", fake)
    assert kicad_lock.kicad_processes_running(windows=windows) == []


def test_pgrep_output_is_split_at_newlines_only(monkeypatch) -> None:
    from boardproof.ipc import discovery

    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout="7 /tmp/a\u2028b/kicad\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(discovery.sys, "platform", "linux")
    assert discovery.find_kicad_gui_processes() == [{"name": "/tmp/a\u2028b/kicad", "pid": "7"}]


@pytest.mark.parametrize(("platform", "line", "expected"), [
    ("win32", b'"B\x81ro.exe","7"\r\n"pcbnew.exe","42"\r\n', [{"name": "pcbnew.exe", "pid": "42"}]),
    ("linux", b"42 /opt/\xc3\x81bc/kicad \x81\n", [{"name": "/opt/Ábc/kicad �", "pid": "42"}]),
], ids=["tasklist", "pgrep"])
def test_gui_process_discovery_survives_any_byte(monkeypatch, cp1252, platform, line, expected) -> None:
    from boardproof.ipc import discovery

    real_run = subprocess.run

    def child(argv, **kwargs):
        return real_run([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({line!r})"], **kwargs)

    monkeypatch.setattr(subprocess, "run", child)
    monkeypatch.setattr(discovery.sys, "platform", platform)
    assert discovery.find_kicad_gui_processes() == expected
