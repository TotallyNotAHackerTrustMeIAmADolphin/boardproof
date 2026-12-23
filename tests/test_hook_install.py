"""The documented installation of both git hooks (issue 584).

Git on Linux ignores a hook without the executable bit and only prints a hint, so the mode stored in
the index is part of the hook. The install commands are read from CONTRIBUTING.md, checked by the git
guardrail an agent shell runs under, and run in a throw-away repository.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests._hermetic_git import hermetic_env, run_git

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ("commit-msg", "pre-push")
ALLOWED = re.search(r'allowed="([^"]+)"', (ROOT / "scripts/git-hooks/commit-msg").read_text(encoding="utf-8")).group(1)
WRONG = "someone@example.invalid"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_issue584", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


guard = _load("git_guardrails")


def _documented(hook: str) -> str:
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    commands = re.findall(rf"`(cp scripts/git-hooks/{hook} [^`]+)`", text)
    assert len(commands) == 1, commands
    return commands[0]


def test_every_hook_is_stored_executable_in_the_index():
    lines = run_git("ls-files", "-s", "scripts/git-hooks", cwd=ROOT, text=True).stdout.splitlines()
    modes = {line.split("\t")[1].rsplit("/", 1)[-1]: line.split()[0] for line in lines}
    assert set(HOOKS) <= set(modes)
    assert {h: m for h, m in modes.items() if m != "100755"} == {}


@pytest.mark.parametrize("hook", HOOKS)
def test_the_guardrail_allows_the_documented_install_command(hook):
    assert guard.check_command(_documented(hook), "bash") is None


@pytest.mark.parametrize("hook", HOOKS)
def test_the_guardrail_allows_the_command_the_batch_gate_prints(hook, tmp_path):
    run_git("init", "-q", str(tmp_path / "r"))
    gate = _load("batch_gate")
    state = dict(zip(("pre-push", "commit-msg"), gate.hook_states(tmp_path / "r"), strict=True))[hook]
    command = re.fullmatch(r"NOT INSTALLED \((.*)\)", state).group(1)
    assert guard.check_command(command, "bash") is None
    assert command == _documented(hook)


@pytest.mark.parametrize(
    "command",
    [
        # the pre-push guard replaced by the other hook, in every spelling of the target
        "cp scripts/git-hooks/commit-msg .git/hooks/pre-push",
        'cp scripts/git-hooks/commit-msg "$(git rev-parse --git-common-dir)/hooks/pre-push"',
        "cd .git/hooks && cp ../../scripts/git-hooks/commit-msg pre-push",
        "install -m 755 scripts/git-hooks/commit-msg .git/hooks/pre-push",
        "ln -sf ../../scripts/git-hooks/commit-msg .git/hooks/pre-push",
        "mv .git/hooks/commit-msg .git/hooks/pre-push",
        "cat scripts/git-hooks/commit-msg > .git/hooks/pre-push",
        # the directory as the target of anything but the reviewed pre-push stays refused
        "cp scripts/git-hooks/commit-msg .git/hooks",
        "cp scripts/git-hooks/commit-msg .git/hooks/",
        'cp scripts/git-hooks/commit-msg "$(git rev-parse --git-common-dir)/hooks/"',
        "chmod -x .git/hooks/pre-push",
        "chmod -R a-x .git/hooks",
        "rm .git/hooks/pre-push",
        "git config core.hooksPath scripts/git-hooks",
    ],
)
def test_the_guardrail_still_refuses_to_replace_or_weaken_the_pre_push_guard(command):
    assert guard.check_command(command, "bash"), command


def _fresh_checkout(tmp_path: Path) -> Path:
    """A new repository holding the hooks as the index stores them, mode included, with a bare remote."""
    if shutil.which("sh") is None:
        pytest.fail("no sh to run the install commands with")
    repo = tmp_path / "clone"
    run_git("init", "-q", "--bare", "-b", "main", str(tmp_path / "remote.git"))
    run_git("init", "-q", "-b", "main", str(repo))
    run_git("checkout-index", f"--prefix={repo.as_posix()}/", "--",
            *(f"scripts/git-hooks/{h}" for h in HOOKS), cwd=ROOT)
    run_git("remote", "add", "origin", str(tmp_path / "remote.git"), cwd=repo)
    run_git("config", "user.name", "x", cwd=repo)
    run_git("config", "user.email", ALLOWED, cwd=repo)
    return repo


def test_the_documented_commands_install_two_working_hooks_in_a_fresh_checkout(tmp_path):
    repo = _fresh_checkout(tmp_path)
    for hook in HOOKS:
        subprocess.run(["sh", "-c", _documented(hook)], cwd=repo, check=True, timeout=60, env=hermetic_env())

    def git(*args: str) -> subprocess.CompletedProcess:
        return run_git(*args, cwd=repo, check=False, text=True)

    git("add", ".")
    refused = git("-c", f"user.email={WRONG}", "commit", "-qm", "wrong identity")
    assert refused.returncode != 0 and "identity guard: BLOCKED" in refused.stderr
    done = git("commit", "-qm", "one")
    assert done.returncode == 0, done.stderr
    pushed = git("push", "-q", "origin", "main")
    assert pushed.returncode == 0, pushed.stderr
    deleted = git("push", "origin", ":main")
    assert deleted.returncode != 0 and "pre-push guard: BLOCKED" in deleted.stderr


def test_the_documented_chmod_repairs_an_older_copy_and_passes_the_guardrail(tmp_path):
    command = 'chmod +x "$(git rev-parse --git-common-dir)/hooks/commit-msg"'
    assert f"`{command}`" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert guard.check_command(command, "bash") is None
    if os.name == "nt":
        return  # no executable bit there, and git does not ask for one
    repo = _fresh_checkout(tmp_path)
    installed = repo / ".git" / "hooks" / "commit-msg"
    installed.parent.mkdir(exist_ok=True)
    installed.write_text("old\n", encoding="utf-8")
    installed.chmod(0o644)
    for step, executable in ((_documented("commit-msg"), False), (command, True)):
        subprocess.run(["sh", "-c", step], cwd=repo, check=True, timeout=60, env=hermetic_env())
        assert os.access(installed, os.X_OK) is executable, step


def test_the_other_pages_give_the_same_command_and_name_both_hooks():
    assert f"`{_documented('commit-msg')}`" in (ROOT / "docs/TESTING.md").read_text(encoding="utf-8")
    page = (ROOT / "docs/wiki/setup-linux-cloud.md").read_text(encoding="utf-8")
    assert [h for h in HOOKS if h not in page] == []


def test_contributing_does_not_promise_that_the_guardrail_sees_every_way_to_change_pre_push():
    # The guardrail reads the command text and misses some forms, so the page must say that.
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    sentence = next(s for s in text.split(". ") if "git guardrail refuses a copy of `commit-msg`" in s)
    assert "best effort" in sentence


def test_cloud_setup_installs_both_hooks_with_the_documented_commands():
    lines = (ROOT / "scripts/cloud_setup.sh").read_text(encoding="utf-8").splitlines()
    assert [h for h in HOOKS if _documented(h) not in lines] == []
