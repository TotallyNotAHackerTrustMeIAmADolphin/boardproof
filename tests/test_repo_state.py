"""The official-or-dirty check reads a tree as clean only when that is proven (issue 500, B1).

``rung_runner._git_repo_state`` compares the files on disk with ``HEAD`` itself, so nothing that
blinds ``git status`` (index flags, the stat cache, user excludes, ``GIT_*`` variables, settings)
decides the answer. One test per case.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import SExp

from boardproof import rung_runner
from tests import _hermetic_git as hg
from tests import _kicad_faults as faults

IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def _commit(repo: Path, message: str = "x") -> None:
    hg.run_git("add", "-A", cwd=repo)
    hg.run_git(*IDENTITY, "commit", "-q", "-m", message, cwd=repo)


def _new(path: Path) -> Path:
    path.mkdir()
    hg.run_git("init", "-q", cwd=path)
    (path / ".gitignore").write_text("/ignored/\n", encoding="utf-8")
    (path / "code.py").write_text("a = 1\n", encoding="utf-8", newline="\n")
    _commit(path)
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    hg.apply_hermetic_env(monkeypatch)
    return _new(tmp_path / "repo")


@pytest.fixture
def sub(repo: Path, tmp_path: Path) -> Path:
    """``repo`` with a committed submodule; the submodule's checkout."""
    child = _new(tmp_path / "child")
    hg.run_git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(child), "sub", cwd=repo)
    _commit(repo, "sub")
    return repo / "sub"


def _dirty(repo: Path, **kwargs) -> bool:
    return rung_runner._git_repo_state(repo, **kwargs)["dirty"]


def _change(path: Path) -> None:
    path.write_text("a = 2\n", encoding="utf-8", newline="\n")


def test_a_committed_tree_is_clean_and_names_its_commit(repo) -> None:
    head = hg.run_git("rev-parse", "HEAD", cwd=repo, text=True).stdout.strip()
    assert rung_runner._git_repo_state(repo) == {"commit": head, "dirty": False}


def test_a_committed_tree_with_a_submodule_is_clean(repo, sub) -> None:
    assert _dirty(repo) is False


def test_a_submodule_that_was_never_checked_out_is_clean(repo, sub) -> None:
    hg.run_git("submodule", "deinit", "-q", "-f", "sub", cwd=repo)
    assert _dirty(repo) is False


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_an_index_flag_cannot_hide_a_change(repo, flag) -> None:
    hg.run_git("update-index", flag, "code.py", cwd=repo)
    _change(repo / "code.py")
    assert _dirty(repo) is True


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_an_index_flag_in_a_submodule_cannot_hide_a_change(repo, sub, flag) -> None:
    hg.run_git("update-index", flag, "code.py", cwd=sub)
    _change(sub / "code.py")
    assert _dirty(repo) is True


def test_info_exclude_cannot_hide_an_untracked_file(repo) -> None:
    (repo / ".git" / "info" / "exclude").write_text("new.py\n", encoding="utf-8")
    (repo / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is True


def test_core_excludesfile_cannot_hide_an_untracked_file(repo, tmp_path) -> None:
    ignore = tmp_path / "ignore"
    ignore.write_text("new.py\n", encoding="utf-8")
    hg.run_git("config", "core.excludesFile", ignore.as_posix(), cwd=repo)
    (repo / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is True


def test_the_xdg_ignore_file_cannot_hide_an_untracked_file(repo, tmp_path, monkeypatch) -> None:
    (tmp_path / "xdg" / "git").mkdir(parents=True)
    (tmp_path / "xdg" / "git" / "ignore").write_text("new.py\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (repo / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is True


def test_an_uncommitted_gitignore_cannot_hide_an_untracked_file(repo) -> None:
    (repo / "pkg").mkdir()
    (repo / "pkg" / ".gitignore").write_text("*\n", encoding="utf-8")
    (repo / "pkg" / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is True


def test_the_committed_gitignore_still_ignores(repo) -> None:
    (repo / "ignored").mkdir()
    (repo / "ignored" / "log.txt").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is False


@pytest.mark.parametrize("names", [("GIT_WORK_TREE",), ("GIT_DIR", "GIT_WORK_TREE")], ids=["work_tree", "dir_and_work_tree"])
def test_git_variables_cannot_point_the_check_elsewhere(repo, tmp_path, monkeypatch, names) -> None:
    other = _new(tmp_path / "other")
    _change(repo / "code.py")
    values = {"GIT_WORK_TREE": str(other), "GIT_DIR": str(other / ".git")}
    for name in names:
        monkeypatch.setenv(name, values[name])
    assert _dirty(repo) is True


def test_a_trace_variable_does_not_make_a_clean_tree_dirty(repo, monkeypatch) -> None:
    monkeypatch.setenv("GIT_TRACE", "1")
    assert _dirty(repo) is False


def test_a_weakened_stat_check_cannot_hide_a_change(repo) -> None:
    code = repo / "code.py"
    old = code.stat()
    os.utime(code, ns=(old.st_atime_ns, old.st_mtime_ns - 10**10))
    hg.run_git("update-index", "--refresh", cwd=repo)
    stamp = code.stat()
    hg.run_git("config", "core.checkStat", "minimal", cwd=repo)
    hg.run_git("config", "core.trustctime", "false", cwd=repo)
    _change(code)  # same size, old time
    os.utime(code, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert _dirty(repo) is True


def test_a_submodule_setting_cannot_hide_an_untracked_file(repo, sub) -> None:
    hg.run_git("config", "status.showUntrackedFiles", "no", cwd=sub)
    (sub / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is True


def test_a_submodule_on_another_commit_is_dirty(repo, sub) -> None:
    hg.run_git(*IDENTITY, "commit", "-q", "--allow-empty", "-m", "moved", cwd=sub)
    assert _dirty(repo) is True


def test_files_in_a_submodule_folder_without_a_repository_are_dirty(repo, sub) -> None:
    hg.run_git("submodule", "deinit", "-q", "-f", "sub", cwd=repo)
    (sub / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is True


def test_a_missing_submodule_folder_is_dirty(repo, sub) -> None:
    hg.run_git("submodule", "deinit", "-q", "-f", "sub", cwd=repo)
    sub.rmdir()
    assert _dirty(repo) is True


def test_a_staged_new_file_is_dirty(repo) -> None:
    (repo / "new.py").write_text("x\n", encoding="utf-8")
    hg.run_git("add", "new.py", cwd=repo)
    assert _dirty(repo) is True


def test_a_deleted_file_is_dirty(repo) -> None:
    (repo / "code.py").unlink()
    assert _dirty(repo) is True


def test_a_replace_ref_cannot_stand_in_for_head(repo) -> None:
    head = hg.run_git("rev-parse", "HEAD", cwd=repo, text=True).stdout.strip()
    _change(repo / "code.py")
    _commit(repo, "changed")
    changed = hg.run_git("rev-parse", "HEAD", cwd=repo, text=True).stdout.strip()
    hg.run_git("reset", "-q", "--soft", head, cwd=repo)  # HEAD old, disk new
    hg.run_git("replace", head, changed, cwd=repo)
    assert _dirty(repo) is True


def test_windows_line_endings_alone_are_clean(repo) -> None:
    (repo / "code.py").write_bytes(b"a = 1\r\n")
    assert _dirty(repo) is False


@pytest.mark.parametrize("content", [b"a = 2\r\n", b"a = 1\r", b"a = 1\r\n\r\n", b"a = 1\n\x00"])
def test_anything_beyond_line_endings_is_dirty(repo, content) -> None:
    (repo / "code.py").write_bytes(content)
    assert _dirty(repo) is True


def test_a_changed_executable_bit_is_dirty_where_the_system_has_one(repo) -> None:
    (repo / "code.py").chmod(0o755)
    assert _dirty(repo) is (os.name != "nt")


def test_only_untracked_files_under_the_runs_root_are_left_out(repo) -> None:
    runs = repo / "out"
    runs.mkdir()
    (runs / "manifest.json").write_text("{}\n", encoding="utf-8")
    assert _dirty(repo, exclude=runs) is False
    _commit(repo, "tracked under the runs root")
    _change(runs / "manifest.json")
    assert _dirty(repo, exclude=runs) is True


def test_the_repository_itself_as_runs_root_excludes_nothing(repo) -> None:
    (repo / "new.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo, exclude=repo) is True


def test_a_work_tree_that_does_not_hold_the_code_is_dirty(repo, tmp_path) -> None:
    other = _new(tmp_path / "other")
    hg.run_git("config", "core.worktree", other.as_posix(), cwd=repo)
    assert rung_runner._git_repo_state(repo) == {"commit": None, "dirty": True}


def test_an_unreadable_file_is_dirty(repo, monkeypatch) -> None:
    def refuse(self):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert rung_runner._git_repo_state(repo) == {"commit": None, "dirty": True}


def test_a_file_name_that_is_not_utf8_is_still_checked(tmp_path, monkeypatch) -> None:
    if sys.platform != "linux":
        return  # only a POSIX file system holds such a name; nothing to prove elsewhere
    hg.apply_hermetic_env(monkeypatch)
    repo = _new(tmp_path / os.fsdecode(b"r\xff"))
    name = repo / os.fsdecode(b"f\xff.py")
    name.write_text("a = 1\n", encoding="utf-8")
    _commit(repo)
    assert _dirty(repo) is False
    _change(name)
    assert _dirty(repo) is True


def test_a_git_that_times_out_is_dirty(repo, monkeypatch) -> None:
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=60)

    monkeypatch.setattr(subprocess, "run", slow)
    assert rung_runner._git_repo_state(repo) == {"commit": None, "dirty": True}


def _link(target: Path, link: Path) -> bool:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        return False  # a Windows user without the symlink right: nothing can be linked here
    return True


def test_a_committed_symlink_is_compared_by_its_target(repo) -> None:
    link = repo / "link"
    if not _link(Path("code.py"), link):
        return
    _commit(repo, "link")
    assert _dirty(repo) is False
    link.unlink()
    link.symlink_to(".gitignore")
    assert _dirty(repo) is True


def test_a_file_replaced_by_a_link_to_the_same_bytes_is_dirty(repo, tmp_path) -> None:
    copy = tmp_path / "copy.py"
    copy.write_bytes((repo / "code.py").read_bytes())
    (repo / "code.py").unlink()
    if not _link(copy, repo / "code.py"):
        return
    assert _dirty(repo) is True


def test_a_submodule_folder_replaced_by_a_link_is_dirty(repo, sub, tmp_path) -> None:
    moved = tmp_path / "moved"
    hg.run_git("clone", "-q", str(sub), str(moved), cwd=tmp_path)
    hg.run_git("submodule", "deinit", "-q", "-f", "sub", cwd=repo)
    sub.rmdir()
    if not _link(moved, sub):
        return
    assert _dirty(repo) is True


def test_a_binary_file_gets_no_line_ending_allowance(repo) -> None:
    (repo / "data.bin").write_bytes(b"\x00a\n")
    _commit(repo, "binary")
    (repo / "data.bin").write_bytes(b"\x00a\r\n")
    assert _dirty(repo) is True


@pytest.mark.parametrize("printed", [b"", b"HEAD\n"])
def test_a_rev_parse_that_prints_no_commit_is_dirty(repo, monkeypatch, printed) -> None:
    real_run = subprocess.run

    def fake(argv, **kwargs):
        done = real_run(argv, **kwargs)
        if "rev-parse" in argv and argv[-1] == "HEAD":
            done.stdout = printed
        return done

    monkeypatch.setattr(subprocess, "run", fake)
    assert rung_runner._git_repo_state(repo) == {"commit": None, "dirty": True}


def test_a_submodule_folder_without_a_repository_must_be_empty(repo, sub) -> None:
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _commit(repo, "ignore logs")
    hg.run_git("submodule", "deinit", "-q", "-f", "sub", cwd=repo)
    (sub / "left.log").write_text("x\n", encoding="utf-8")  # the top ignore rules would hide it
    assert _dirty(repo) is True


def test_a_submodule_whose_work_tree_is_elsewhere_is_dirty(repo, sub, tmp_path) -> None:
    other = tmp_path / "other"
    hg.run_git("clone", "-q", str(sub), str(other), cwd=tmp_path)
    hg.run_git("config", "core.worktree", other.as_posix(), cwd=sub)
    (sub / "new.py").write_text("x\n", encoding="utf-8")  # listing the other tree would miss it
    assert _dirty(repo) is True


def _commit_no_text_footprint(repo: Path, name: str = "part.kicad_mod") -> Path:
    """A committed ``.kicad_mod`` with LF bytes under the repository's own ``-text`` rule."""
    footprint = repo / name
    faults.write_unchecked(SExp(name="footprint"), footprint)
    faults.rewrite_bytes(footprint, lambda data: data.replace(b"\r\n", b"\n"))
    _commit(repo, "footprint")
    return footprint


def _to_crlf(path: Path) -> None:
    faults.rewrite_bytes(path, lambda data: data.replace(b"\n", b"\r\n"))


@pytest.mark.parametrize("name", ["part.kicad_mod", "Part.KiCad_Mod"])  # Windows matches either
def test_a_crlf_rewrite_of_a_no_text_file_is_dirty(repo, name) -> None:
    (repo / ".gitattributes").write_text("*.kicad_* -text\n", encoding="utf-8", newline="\n")
    footprint = _commit_no_text_footprint(repo, name)
    assert _dirty(repo) is False
    _to_crlf(footprint)
    assert _dirty(repo) is True


def test_a_submodule_kicad_file_keeps_the_line_ending_allowance_only_on_windows(repo, sub) -> None:
    footprint = _commit_no_text_footprint(sub)
    _commit(repo, "moved sub")
    assert _dirty(repo) is False
    _to_crlf(footprint)  # the top repository's attributes do not reach into a submodule
    assert _dirty(repo) is (os.name != "nt")


def test_on_windows_only_the_top_repository_is_strict_about_kicad_line_endings(repo, sub, monkeypatch) -> None:
    (repo / ".gitattributes").write_text("*.kicad_* -text\n", encoding="utf-8", newline="\n")
    top = _commit_no_text_footprint(repo)
    inner = _commit_no_text_footprint(sub)
    _commit(repo, "moved sub")
    # The Windows branches on any system: rung_runner sees an ``os`` that says ``nt``.
    windows = {name: getattr(os, name) for name in ("environ", "fsdecode", "fsencode", "path", "readlink")}
    monkeypatch.setattr(rung_runner, "os", SimpleNamespace(name="nt", **windows))
    _to_crlf(inner)
    assert _dirty(repo) is False
    _to_crlf(top)
    assert _dirty(repo) is True


def test_every_no_text_pattern_of_this_repository_is_covered() -> None:
    """``_is_blob`` withholds the line-ending allowance from ``*.kicad_*`` only. A new ``-text``
    or ``binary`` pattern, in any tracked ``.gitattributes``, needs the same there first."""
    root = Path(__file__).resolve().parents[1]
    files = hg.run_git("ls-files", "--", "*.gitattributes", cwd=root, text=True).stdout.splitlines()
    rules = [(f, line.split()) for f in files for line in (root / f).read_text(encoding="utf-8").splitlines()]
    no_text = [(f, r[0]) for f, r in rules if r and r[0][0] != "#" and {"-text", "binary"} & set(r[1:])]
    assert no_text == [(".gitattributes", "*.kicad_*")]


def test_core_ignorecase_cannot_widen_the_committed_gitignore(repo) -> None:
    hg.run_git("config", "core.ignoreCase", "true", cwd=repo)
    (repo / "Ignored").mkdir()
    (repo / "Ignored" / "n.py").write_text("x\n", encoding="utf-8")
    assert _dirty(repo) is (os.name != "nt")  # Windows: the two names are one folder
