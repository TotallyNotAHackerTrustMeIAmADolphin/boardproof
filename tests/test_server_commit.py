"""``server_commit``: the commit the server runs from, or "unknown" (issue 942)."""

import re
from pathlib import Path

import pytest

from boardproof import server_commit as module
from boardproof.server_commit import server_commit
from tests._hermetic_git import run_git


def _checkout(tmp_path: Path) -> Path:
    """A repository with a committed package folder, as a checkout of boardproof has one."""
    package = tmp_path / "repo" / "src" / "boardproof"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "server.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "repo" / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    run_git("init", "-q", cwd=tmp_path / "repo")
    run_git("add", ".", cwd=tmp_path / "repo")
    run_git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c", cwd=tmp_path / "repo")
    return package


def test_a_checkout_names_its_commit_and_date(tmp_path: Path) -> None:
    package = _checkout(tmp_path)
    sha = run_git("rev-parse", "HEAD", cwd=package).stdout.decode().strip()
    date = run_git("log", "-1", "--format=%cs", cwd=package).stdout.decode().strip()
    assert server_commit(package) == f"{sha[:12]} of {date}"


@pytest.mark.parametrize("name", ["server.py", "new_module.py"])
def test_changed_or_new_code_is_said(tmp_path: Path, name: str) -> None:
    package = _checkout(tmp_path)
    (package / name).write_text("a = 2\n", encoding="utf-8")
    assert server_commit(package).endswith(", with uncommitted changes in the server's code")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_a_file_git_does_not_compare_gives_unknown(tmp_path: Path, flag: str) -> None:
    package = _checkout(tmp_path)
    run_git("update-index", flag, "server.py", cwd=package)
    (package / "server.py").write_text("a = 2\n", encoding="utf-8")
    assert server_commit(package) == "unknown"


def test_an_installed_copy_inside_a_checkout_is_unknown(tmp_path: Path) -> None:
    _checkout(tmp_path)
    installed = tmp_path / "repo" / ".venv" / "site-packages" / "boardproof"
    installed.mkdir(parents=True)
    (installed / "__init__.py").write_text("", encoding="utf-8")
    assert server_commit(installed) == "unknown"


def test_a_folder_outside_any_repository_is_unknown(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert server_commit(tmp_path) == "unknown"


def test_no_git_is_unknown(tmp_path: Path, monkeypatch) -> None:
    package = _checkout(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert server_commit(package) == "unknown"


def test_this_checkout_is_named() -> None:
    assert re.match(r"[0-9a-f]{12} of \d{4}-\d{2}-\d{2}", server_commit(module.PACKAGE))
