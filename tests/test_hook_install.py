"""The documented installation of both git hooks (issues 584 and 598).

Git on Linux ignores a hook without the executable bit and only prints a hint, so the mode stored in
the index is part of the hook. The install commands are read from CONTRIBUTING.md, checked by the git
guardrail an agent shell runs under, and run in a throw-away repository.
"""

from __future__ import annotations

import importlib.util
import json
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


# Issue 598: the exception for installing the reviewed pre-push guard is one exact command.
COMMON = "$(git rev-parse --git-common-dir)"
SOURCE = "scripts/git-hooks/pre-push"


def _hook_commands(text: str, markdown: bool) -> list[str]:
    """The commands of a text that name a stored hook file next to another word, whatever the program:
    code spans and fenced lines of a page, or the lines of a script that are no comment."""
    if markdown:
        fences = re.findall(r"(?ms)^```[^\n]*\n(.*?)^```", text)
        spans = re.findall(r"`([^`\n]+)`", re.sub(r"(?ms)^```.*?^```", "", text))
        lines = spans + [line for block in fences for line in block.splitlines()]
    else:
        lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    return [s.strip() for s in lines
            if re.search(r"git-hooks[\\/]+(commit-msg|pre-push)", s) and len(s.split()) > 1]


def _commands_in(path: str) -> list[str]:
    return _hook_commands((ROOT / path).read_text(encoding="utf-8"), path.endswith(".md"))


def test_the_reader_of_the_documents_sees_an_install_command_in_any_form():
    others = [f"install -m 644 {SOURCE} .git/hooks/pre-push", f"cp -f {SOURCE} .git/hooks/", f"ln -s ../../{SOURCE} x"]
    page = f"Run `{others[0]}`, see `{SOURCE}`.\n\n```\n{others[1]}\n```\n\nor `{others[2]}`\n"
    assert sorted(_hook_commands(page, True)) == sorted(others)
    assert _hook_commands(f"# {others[0]}\n  {others[1]}\n", False) == [others[1]]


@pytest.mark.parametrize("path, hooks", [
    ("CONTRIBUTING.md", HOOKS), ("CLAUDE.md", ()), ("docs/TESTING.md", HOOKS),  # issue 698: the table moved
    ("scripts/cloud_setup.sh", HOOKS),
])
def test_every_documented_install_command_is_the_one_the_guardrail_allows(path, hooks):
    commands = _commands_in(path)
    assert sorted(set(commands)) == sorted(_documented(h) for h in hooks)
    assert {c: r for c in commands for sh in ("bash", "powershell") if (r := guard.check_command(c, sh))} == {}


@pytest.mark.parametrize("command", [
    f"cp {SOURCE} .git/hooks/pre-push",
    f"cd /work/repo && cp {SOURCE} \"{COMMON}/hooks/pre-push\"",
    # not the guard's files: a plain copy, also with an option value or a named target directory
    f"cp {SOURCE} /tmp/pre-push.bak",
    "cp .git/hooks/pre-push /tmp/pre-push.bak",
    "cp -t /tmp other/pre-push",
    "install -m 644 notes.txt build/notes.txt",
    "cp -t.git/info other/exclude",
    # reading a protected file stays allowed when a plain flag stands before the destination
    "cp .git/hooks/pre-push -v /tmp/pre-push.bak",
    "cp .git/packed-refs --verbose -- /tmp/packed-refs.bak",
    "cp .git/packed-refs --verbose /tmp/packed-refs.bak",
    "install .git/hooks/pre-push -D /tmp/x/pre-push",
    "cp -S .bak .git/hooks/pre-push /tmp/pre-push.bak",
    "cp .git/hooks/pre-push --target-directory /tmp",
    "robocopy .git/hooks /tmp/hooks pre-push",
    "robocopy . D:/bak /E /XD .git .venv",
    "robocopy . D:/bak /MIR /XD .git node_modules /XF packed-refs /R:1",
    "robocopy /LOG:C:/x.log /E .git D:/bak",
    "robocopy /E .git D:/bak",
    # Git Bash turns /E into a path, so options are written //E there; a dash is read as an option too
    "robocopy //E .git /d/bak",
    "robocopy -E .git /d/bak",
    "robocopy . /d/bak //E //XD .git .venv",
    "robocopy //server/share/repo /d/bak //XD .git .venv",
    'robocopy "$SRC" /d/bak /XD .git .venv',
    "robocopy other /d/bak .git notes.txt",
    # the stored hook file of a worktree is no installed guard
    'cp other/pre-push "$WT/scripts/git-hooks/pre-push"',
])
def test_the_guardrail_allows_the_exact_install_and_copies_elsewhere(command):
    assert guard.check_command(command, "bash") is None


@pytest.mark.parametrize("command", [
    # the four commands of the issue
    f"cp other/pre-push {SOURCE} .git/hooks/",
    "cp -t .git/hooks other/pre-push",
    f"cp {SOURCE} .git/refs/heads/main",
    f"install -m 644 {SOURCE} .git/hooks/pre-push",
    # another target, another source, more sources
    f"cp {SOURCE} .git/packed-refs",
    f"cp {SOURCE} .git/hooks",
    f"cp {SOURCE} .git/hooks/",
    f"cp {SOURCE} \"{COMMON}/hooks/\"",
    f"cp {SOURCE} \"{COMMON}/refs/heads/main\"",
    f"cp {SOURCE} scripts/git-hooks/commit-msg .git/hooks/",
    f"cp {SOURCE} other/pre-push .git/hooks/pre-push",
    f"cp /tmp/x/{SOURCE} .git/hooks/pre-push",
    f"cp other/{SOURCE} \"{COMMON}/hooks/pre-push\"",
    f"cp \"$(pwd)\"{SOURCE} .git/hooks/pre-push",
    f"cp {SOURCE}.bak .git/hooks/pre-push",
    f"cd /tmp/x && cp {SOURCE} /work/repo/.git/hooks/pre-push",
    f"cd /tmp/x && cp {SOURCE} \"$REPO/.git/hooks/pre-push\"",
    # another command or an option
    f"install {SOURCE} .git/hooks/pre-push",
    f"ln -sf ../../{SOURCE} .git/hooks/pre-push",
    f"ln {SOURCE} .git/hooks/pre-push",
    f"cp --no-preserve=mode {SOURCE} .git/hooks/pre-push",
    f"cp --attributes-only {SOURCE} .git/hooks/pre-push",
    # the destination is not the last word
    f"cp -t .git/hooks {SOURCE}",
    f"cp -t .git/refs/heads {SOURCE}",
    "cp other/pre-push -t .git/hooks",
    "cp -t.git/hooks other/pre-push",
    "cp -ft .git/hooks other/pre-push",
    "cp --target-directory=.git/hooks other/pre-push",
    "cp --target-directory .git/hooks other/pre-push",
    "cp --target=.git/hooks other/pre-push",
    f"cp -t \"{COMMON}/hooks\" other/pre-push",
    f"cp -t\"{COMMON}/hooks\" other/pre-push",
    f"cp --target-directory=\"{COMMON}/hooks\" other/pre-push",
    "cd .git && cp -t hooks ../other/pre-push",
    "install -t .git/hooks other/pre-push",
    "ln -st .git/hooks ../../other/pre-push",
    "install other/pre-push .git/hooks/pre-push -m 644",
    "install other/pre-push .git/hooks/pre-push --mode 644",
    "install other/pre-push -S\"$(date)\" .git/hooks/pre-push -m 644",
    "cp other/pre-push .git/hooks/pre-push -S .bak",
    "cp other/pre-push .git/hooks/pre-push --suffix .bak",
    *(f"{cmd} other/pre-push .git/hooks/pre-push {opt} x" for cmd, opts in {
        "cp": ("-S", "--suffix", "--suf", "--no-preserve", "--no-pre", "--sparse", "--context", "--unknown"),
        "install": ("-m", "-g", "-o", "-S", "-Dm", "--mode", "--mod", "--group", "--owner", "--strip-program"),
        "ln": ("-S", "--suffix"),
    }.items() for opt in opts),
    f"cp {SOURCE} .git/refs/heads/main --suf .bak",
    f"cp other/pre-push {SOURCE} .git/hooks/ --suf .bak",
    "install other/pre-push .git/hooks/pre-push -o root -g root -m 644 -v",
    "cp other/pre-push .git/hooks/pre-push -St -S x",
    # a target the guard cannot resolve, by its file name
    'H="$(git rev-parse --git-common-dir)/hooks"; cp other/pre-push "$H/pre-push"',
    'cp other/pre-push "$(git rev-parse --git-path hooks)/pre-push"',
    'rm "$(git rev-parse --git-path hooks)/pre-push"',
    'echo > "$H/pre-push"',
    # the destination is the second word
    "robocopy other .git/hooks pre-push",
    "robocopy other .git/hooks /MIR",
    "robocopy /LOG:C:/x.log other .git/hooks pre-push",
    "robocopy /tmp .git/hooks pre-push",
    'robocopy /tmp "$REPO/.git/hooks" pre-push',
    "robocopy //MIR other .git/hooks pre-push",
    "robocopy -MIR other .git/hooks pre-push",
    "robocopy //E other .git/hooks pre-push //R:1",
    "robocopy //server/share .git/hooks pre-push",
    'robocopy "//LOG:$X" other .git/hooks pre-push',
    'robocopy "-LOG:$X" other .git/hooks pre-push',
    "xcopy //Y other/pre-push .git/hooks //E",
    'robocopy "/LOG:$X" other .git/hooks pre-push',
    f'robocopy other "{COMMON}/hooks" pre-push',
    'cp other/pre-push .git/hooks/pre-push "-f$(x)" y',
    "xcopy other .git/hooks /EXCLUDE:x",
    # what was read as the destination before stays read
    "install other/pre-push --strip-program .git/hooks/pre-push",
    "cp -t /tmp .git/hooks/pre-push",
    'cp other/pre-push -- "-$X/.git/hooks/pre-push"',
    'robocopy "$(git rev-parse --git-common-dir)/hooks/" -S',
])
def test_the_install_exception_covers_nothing_but_the_documented_command(command):
    assert guard.check_command(command, "bash"), command


@pytest.mark.parametrize("command", [
    f"Copy-Item {SOURCE} .git/refs/heads/main",
    f"Copy-Item -Path other/pre-push,{SOURCE} -Destination .git/hooks",
    "Copy-Item -Destination .git/hooks/pre-push -Path other/pre-push",
    "cp -Dest .git/hooks/pre-push other/pre-push",
    "Copy-Item -Destination:.git/hooks/pre-push other/pre-push",
    *(f"Copy-Item other/pre-push .git/hooks/pre-push {opt}" for opt in (
        "-ErrorAction Stop", "-ErrorAction SilentlyContinue", "-ea 0", "-Filter x", "-Exclude x", "-Force -ea 0")),
    f"Copy-Item {SOURCE} .git/refs/heads/main -ErrorAction Stop",
    f"Copy-Item {SOURCE} .git/packed-refs -ea 0",
    "robocopy $opts other .git/hooks pre-push",
    "robocopy -$X other .git/hooks pre-push",
    "Copy-Item other/pre-push .git/hooks -Exclude a, b",
    "Copy-Item other/pre-push .git/hooks -Exclude a,b",
    "Copy-Item other/pre-push .git/hooks -Exclude a,$x",
    "$x = 'a','b'; Copy-Item other/pre-push .git/hooks -Exclude $x",
    f"Copy-Item {SOURCE} .git/hooks -Exclude a, b, c",
    "Copy-Item other/pre-push .git/hooks/pre-push -Include 'a' , 'b' -Force",
    "Copy-Item other/pre-push .git/hooks/pre-push -Include 'a' ,'b'",
    "Copy-Item other/pre-push .git/hooks/pre-push -Exclude @('a', 'b')",
    "Copy-Item other/pre-push .git/hooks/pre-push -Exclude ('a', 'b') -Force",
    'Remove-Item "$H\\pre-push"',
])
def test_the_install_exception_covers_nothing_else_in_powershell(command):
    assert guard.check_command(command, "powershell"), command


@pytest.mark.parametrize("command", [
    "Copy-Item .git/hooks/pre-push backup -ErrorAction Stop",
    "Copy-Item .git/hooks/pre-push -Force backup",
    "Copy-Item -ea Stop .git/hooks/pre-push backup",
    "Copy-Item -Path .git/hooks/pre-push backup",
    "Copy-Item .git/hooks/pre-push -Exclude a, b backup",
    "Copy-Item a, b c; Copy-Item .git/hooks/pre-push backup",
    "Copy-Item -Path .git/hooks/pre-push -Destination backup",
    "Copy-Item .git/hooks/pre-push -Destination:backup -ErrorAction Stop",
])
def test_reading_the_installed_guard_stays_allowed_in_powershell(command):
    assert guard.check_command(command, "powershell") is None


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("copy", ["cp", "install", "ln", "Copy-Item", "robocopy", "xcopy"])
def test_a_copy_command_without_arguments_does_not_crash_the_guardrail(copy, tool):
    def code(command: str) -> int:
        return guard.decide(json.dumps({"tool_name": tool, "tool_input": {"command": command}}).encode())[0]

    assert code(f"git status; {copy}") == code(f"git status; command -v {copy}") == 0
    assert code(f"command -v {copy}; rm hooks/pre-push") == code(f"{copy}; rm hooks/pre-push") == 2


def test_a_word_that_may_be_the_destination_is_refused_as_unsure():
    reason = guard.check_command("install .git/hooks/pre-push -m 644", "bash")
    assert "may be the destination" in reason and "switch it off" not in reason


@pytest.mark.parametrize("command", [f"cp {SOURCE} .git/hooks/", f"install -m 644 {SOURCE} .git/hooks/pre-push"])
def test_a_refused_install_of_the_reviewed_hook_names_the_command_that_works(command):
    assert _documented("pre-push") in guard.check_command(command, "bash")


@pytest.mark.parametrize("hook", HOOKS)
def test_the_batch_gate_reports_a_hook_without_the_executable_bit_as_not_installed(hook, tmp_path):
    if os.name == "nt":
        return  # no executable bit there, and git does not ask for one
    gate = _load("batch_gate")
    repo = _fresh_checkout(tmp_path)

    def state(**kw) -> str:
        return dict(zip(("pre-push", "commit-msg"), gate.hook_states(repo, **kw), strict=True))[hook]

    installed = repo / ".git" / "hooks" / hook
    subprocess.run(["sh", "-c", _documented(hook)], cwd=repo, check=True, timeout=60, env=hermetic_env())
    assert state() == "installed"
    installed.chmod(0o644)
    assert state(windows=True) == "installed"
    for content, differs in ((None, False), ("#!/bin/sh\nexit 0\n", True)):
        if content:
            installed.write_text(content, encoding="utf-8")
            installed.chmod(0o644)
            assert state(windows=True) == f"DIFFERS from scripts/git-hooks/{hook}"
        text = state()
        assert text.startswith("NOT INSTALLED (") and "executable" in text
        command = re.search(r"repair: (.*?)(?:; the git guardrail|\)$)", text).group(1)
        assert (_documented(hook) in command) is differs
        # The guardrail refuses every chmod of the installed pre-push, and the text says so.
        refused = guard.check_command(command, "bash") is not None
        assert refused is (hook == "pre-push") and refused is ("a person runs it" in text)
        subprocess.run(["sh", "-c", command], cwd=repo, check=True, timeout=60, env=hermetic_env())
        assert state() == "installed"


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
    run_git("config", "user.name", ALLOWED.split("+")[1].split("@")[0], cwd=repo)  # the hook checks the name too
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
    sentence = next(s for s in text.split(". ") if "git guardrail also refuses a copy of `commit-msg`" in s)
    assert "best effort" in sentence
    install = next(s for s in text.split(". ") if "For `pre-push` the git guardrail allows" in s)
    assert "can read" in install


def test_cloud_setup_installs_both_hooks_with_the_documented_commands():
    lines = (ROOT / "scripts/cloud_setup.sh").read_text(encoding="utf-8").splitlines()
    assert [h for h in HOOKS if _documented(h) not in lines] == []
