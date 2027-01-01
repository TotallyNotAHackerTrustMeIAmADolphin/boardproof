"""`scripts/cloud_setup.sh` installs every extra the suite needs in a cloud session (issue 554) and
retries its network steps (issue 566).

Without `copilot`, kicad-python is missing and `tests/test_ipc.py::TestConnectionFailsClosed` fails.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tests._hermetic_git import hermetic_env, run_git

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "scripts" / "cloud_setup.sh").read_text(encoding="utf-8")
NEEDED = {"dev", "krt", "copilot"}


def _installed_extras() -> set[str]:
    (extras,) = re.findall(
        r'^retry "[^"]*" \d+ \.venv/bin/python -m pip install [^#\n]*-e "\.\[([^\]]*)\]"', SCRIPT, re.M
    )
    return set(extras.split(","))


def test_cloud_setup_installs_the_needed_extras() -> None:
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert NEEDED <= set(declared["project"]["optional-dependencies"])
    assert NEEDED <= _installed_extras()


def test_setup_page_names_the_installed_extras() -> None:
    page = (ROOT / "docs" / "wiki" / "setup-linux-cloud.md").read_text(encoding="utf-8")
    sentence = re.search(r"creates `\.venv` with the (.*?) extras", page, re.S)
    assert sentence is not None
    assert set(re.findall(r"`(\w+)`", sentence.group(1))) == _installed_extras()


# --- network steps (issue 566): the script's own text runs under bash with fake commands, no network ---


def _bash() -> str:
    git = shutil.which("git")
    if sys.platform == "win32" and git:  # Git's bash, not the WSL launcher in System32
        return str(Path(git).parents[1] / "bin" / "bash.exe")
    return shutil.which("bash") or "bash"


def _functions() -> str:
    found = re.findall(r"^\w+\(\) \{\n.*?^\}$", SCRIPT, re.M | re.S)
    assert len(found) == 7  # issue 709 added ok, warn and need; issue 718 record, which writes the closing list's file
    return "\n".join(found).replace("/var/cache/apt/cloud_setup", "apt-kept")


def _section(start: str, end: str) -> str:
    (text,) = re.findall(rf"^{re.escape(start)}.*?^{re.escape(end)}[^\n]*$", SCRIPT, re.M | re.S)
    return text


def _fake(tmp_path: Path, name: str, body: str) -> None:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'#!/bin/sh\necho "{path.name} $*" >> "$LOG"\nn=$(grep -c "^{path.name} " "$LOG")\n{body}\n',
        encoding="utf-8", newline="\n",
    )
    path.chmod(0o755)


def _run(tmp_path: Path, code: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run `code` after the script's functions; the log holds each fake call and each pause."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    log = tmp_path / "log"
    log.touch()
    full = f'set -euo pipefail\nsleep() {{ echo "sleep $1" >> "$LOG"; }}\n{_functions()}\n{code}\necho reached-end\n'
    env = dict(hermetic_env(), HOME=tmp_path.as_posix(), LOG=log.as_posix(),  # never the caller's home folder
               PATH=f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    result = subprocess.run([_bash(), "-c", full], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    return result, log.read_text(encoding="utf-8").splitlines()


def test_a_script_section_gets_a_home_folder_under_tmp_path(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "echo ~")
    assert tmp_path.as_posix() in result.stdout.splitlines()


def test_retry_succeeds_on_the_second_try(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/net", '[ "$n" -ge 2 ]')
    result, log = _run(tmp_path, 'retry "the step" 20 net "a b"')
    assert result.returncode == 0 and "reached-end" in result.stdout
    assert log == ["net a b", "sleep 5", "net a b"]
    assert "ERROR" not in result.stderr


def test_retry_gives_up_after_the_last_try_and_names_the_step(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/net", "exit 7")
    result, log = _run(tmp_path, 'retry "the step" 20 net')
    assert result.returncode == 7 and "reached-end" not in result.stdout
    assert log == ["net ", "sleep 5", "net ", "sleep 15", "net ", "sleep 45", "net "]
    (error,) = [line for line in result.stderr.splitlines() if "ERROR" in line]
    assert "'the step' failed (exit 7) after 4 of 4 tries" in error


def test_retry_never_repeats_a_final_failure(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/net", "exit 97")
    result, log = _run(tmp_path, 'retry "the step" 20 net')
    assert result.returncode == 97 and log == ["net "]
    assert "'the step' failed (exit 97) after 1 of 4 tries" in result.stderr


def test_retry_stops_a_hanging_try(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/net", '[ "$n" -ge 2 ] || exec "$(command -v sleep)" 50')
    result, log = _run(tmp_path, 'retry "the step" 1 net')
    assert result.returncode == 0 and log == ["net ", "sleep 5", "net "]
    assert "exit 124" in result.stderr


def test_apt_retries_update_and_download_but_not_the_install(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/sudo", 'exec "$@"')
    # The first download finds no package, as after an update that could not reach the PPA.
    _fake(tmp_path, "bin/apt-get", 'case "$*" in *--download-only*) [ "$n" -gt 2 ] || exit 100;; esac')
    result, log = _run(tmp_path, "apt_install pkgs --no-install-recommends 'kicad=10.*'")
    assert result.returncode == 0, result.stderr
    kept = "apt-get install -y -qq -o Dir::Cache::archives=apt-kept/"
    download = f"{kept} --no-install-recommends kicad=10.* --download-only"
    assert [line for line in log if not line.startswith("sudo")] == [
        "apt-get update -qq", download, "sleep 5", "apt-get update -qq", download,
        f"{kept} --no-install-recommends kicad=10.*",
    ]
    assert not (tmp_path / "apt-kept").exists()  # the packages do not stay on the disk


def test_apt_keeps_what_a_stopped_try_has_downloaded(tmp_path: Path) -> None:
    # The cloud image clears apt's own archive folder on every update (its docker-clean hook).
    _fake(tmp_path, "bin/sudo", 'exec "$@"')
    _fake(
        tmp_path, "bin/apt-get",
        'dir=default; mkdir -p default\n'
        'for a in "$@"; do case "$a" in Dir::Cache::archives=*) dir=${a#*=};; esac; done\n'
        'case "$*" in update*) rm -f default/*;; *--download-only*) touch "$dir/$n"; [ "$(ls "$dir" | wc -l)" -ge 3 ];; esac',
    )
    result, log = _run(tmp_path, "apt_install pkgs kicad")
    assert result.returncode == 0, result.stderr
    assert len([line for line in log if "--download-only" in line and line.startswith("apt-get")]) == 3


def test_a_failed_real_install_is_not_repeated_and_names_the_step(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/sudo", 'exec "$@"')
    _fake(tmp_path, "bin/apt-get", 'case "$*" in update*|*--download-only*) ;; *) exit 100;; esac')
    result, log = _run(tmp_path, "apt_install pkgs kicad")
    assert result.returncode == 100 and "reached-end" not in result.stdout
    assert "ERROR: cloud_setup: step 'pkgs' failed" in result.stderr
    installs = [line for line in log if line.startswith("apt-get install") and "--download-only" not in line]
    assert len(installs) == 1
    assert not any("timeout" in line and "install" in line and "--download-only" not in line for line in log)


def test_each_try_is_killed_when_it_ignores_the_stop_signal_and_sudo_runs_outside_the_limit(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/timeout", "exit 0")
    _fake(tmp_path, "bin/sudo", 'exec "$@"')
    result, log = _run(tmp_path, 'retry a 20 net x\nretry b 30 sudo net y')
    assert result.returncode == 0, result.stderr
    assert log == [
        "timeout --kill-after=30 20 net x",
        "sudo timeout --kill-after=30 30 net y", "timeout --kill-after=30 30 net y",
    ]


def test_a_failed_kicad_source_clone_only_warns(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/git", "exit 128")
    work = tmp_path / "work"
    work.mkdir()
    result, log = _run(tmp_path, f"cd work\n{_section('if [ -d ../kicad-src ]', 'fi')}")
    assert result.returncode == 0 and "WARNING: cloud_setup: KiCad source not installed" in result.stderr
    assert len([line for line in log if line.startswith("git clone")]) == 4


def test_git_stops_a_stalled_transfer_before_the_first_git_network_step() -> None:
    export = SCRIPT.index("\nexport GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60\n")
    assert export < SCRIPT.index('\nretry "git submodules"')


def test_apt_stops_the_setup_when_the_download_keeps_failing(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/sudo", 'exec "$@"')
    _fake(tmp_path, "bin/apt-get", "exit 100")
    result, log = _run(tmp_path, "apt_install pkgs kicad")
    assert result.returncode == 100 and "step 'pkgs' failed" in result.stderr
    assert not any("install" in line and "--download-only" not in line for line in log)


KEY = "Signed-By: \n -----BEGIN PGP PUBLIC KEY BLOCK-----\n"
URI = "URIs: https://ppa.launchpadcontent.net/kicad/kicad-10.0-releases/ubuntu/\n"


@pytest.mark.parametrize(
    ("source", "ready"),
    [
        (URI + KEY, True),
        (URI + "Signed-By: /etc/apt/keyrings/kicad.gpg\n", True),
        (URI, False),
        (URI + "Signed-By: \n", False),
        ("Enabled: no\n" + URI + KEY, False),
        (URI.replace("10.0", "9.0") + KEY, False),
        (None, False),
    ],
)
def test_signing_key_is_fetched_only_when_the_ppa_is_not_set_up(tmp_path: Path, source: str | None, ready: bool) -> None:
    sources = tmp_path / "sources"
    sources.mkdir()
    if source is not None:
        (sources / "kicad.sources").write_text(source, encoding="utf-8", newline="\n")
    _fake(tmp_path, "bin/sudo", "")
    step = _section('if ! ppa_ready "$KICAD_PPA"', "fi").replace('"$KICAD_PPA";', '"$KICAD_PPA" sources;')
    result, log = _run(tmp_path, f"KICAD_PPA=ppa:kicad/kicad-10.0-releases\n{step}")
    assert result.returncode == 0, result.stderr
    assert any("add-apt-repository" in line for line in log) is not ready


def test_a_wrong_freerouting_checksum_fails_without_a_second_download(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/curl", 'while [ "$1" != -o ]; do shift; done; echo wrong > "$2"')
    result, log = _run(tmp_path, _section("FR_DIR=", "fi"))
    assert result.returncode == 1 and "reached-end" not in result.stdout
    assert "wrong SHA-256" in result.stderr
    assert len(log) == 1
    assert not list(tmp_path.rglob("*.jar"))


@pytest.mark.parametrize(
    ("exit_code", "checkout", "tries"),
    [(2, True, 1), (2, False, 4), (1, True, 4), (0, True, 1)],
    ids=["refused-or-wrong-checksum", "clone-failed", "binary-download-failed", "ok"],
)
def test_krt_retries_the_network_but_not_a_refusal(tmp_path: Path, exit_code: int, checkout: bool, tries: int) -> None:
    _fake(tmp_path, ".venv/bin/python", f"exit {exit_code}")
    if checkout:
        (tmp_path / ".tools" / "KiCadRoutingTools").mkdir(parents=True)
    (step,) = re.findall(r'^retry "KRT router".*$', SCRIPT, re.M)
    result, log = _run(tmp_path, step)
    assert result.returncode == 0  # a missing router is a warning, as before
    assert len([line for line in log if line.startswith("python")]) == tries
    assert ("WARNING: cloud_setup: KRT router not installed" in result.stderr) is (exit_code != 0)


NETWORK = re.compile(
    r"apt-get (?:update|install)|add-apt-repository|submodule update|pip install|setup_krt\.py|\bcurl |git clone|"
    r" plugin (?:marketplace add|install) "  # issue 709: the command is "$CLAUDE" now
)


def test_every_network_step_goes_through_retry() -> None:
    body = SCRIPT
    for function in re.findall(r"^\w+\(\) \{\n.*?^\}$", SCRIPT, re.M | re.S):
        body = body.replace(function, "")
    lines = [line.strip() for line in body.splitlines() if not line.lstrip().startswith("#")]
    steps = [line for line in lines if NETWORK.search(line)]
    assert len(steps) == 10  # issue 709: without the two ponytail lines, which the settings have off
    assert [line for line in steps if not line.startswith("retry ")] == []


def test_the_demo_projects_are_installed_at_the_pinned_major_version() -> None:
    (packages,) = re.findall(r'^apt_install "KiCad[^\n]*$', SCRIPT, re.M)
    for name in ("kicad", "kicad-demos", "kicad-symbols", "kicad-footprints"):
        assert f"'{name}=10.*'" in packages


def test_large_transfers_that_start_again_from_zero_get_600_seconds_per_try() -> None:
    for step in ("git submodules", "Python packages", "KRT router", "Freerouting download", "KiCad source clone"):
        assert re.search(rf'^ *retry "{step}" 600 ', SCRIPT, re.M), step


# --- one script for the environment (issue 709) ---

PLUGIN_STEP = ('RETRY_PAUSES=5', 'unset RETRY_PAUSES')


def test_the_plugins_installed_are_those_the_project_settings_enable(tmp_path: Path) -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    enabled = {name for name, on in settings["enabledPlugins"].items() if on}
    _fake(tmp_path, "bin/claude", "exit 0")
    result, log = _run(tmp_path, f"CLAUDE=claude\n{_section(*PLUGIN_STEP)}")
    assert result.returncode == 0, result.stderr
    installed = [line.split()[-1] for line in log if line.startswith("claude plugin install ")]
    assert enabled and sorted(installed) == sorted(enabled)
    added = {line.split()[-1] for line in log if line.startswith("claude plugin marketplace add ")}
    known = settings["extraKnownMarketplaces"]
    markets = {name.split("@")[1] for name in enabled}
    assert added == {known[m]["source"]["repo"] for m in markets if m in known}
    assert markets - set(known) <= {"claude-plugins-official"}  # the CLI knows this one by itself


def test_a_plugin_or_mcp_server_that_cannot_be_installed_only_warns(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/claude", "exit 1")
    step = _section('step="Claude Code: MCP server and plugins"', PLUGIN_STEP[1])
    result, log = _run(tmp_path, f"ROOT=.\n{step}\n" + "printf '%s\\n' \"${summary[@]}\"")
    assert result.returncode == 0 and "reached-end" in result.stdout
    for name in ("plugin mattpocock-skills", "plugin playbook"):
        assert f"WARNING, not installed: {name}. Later: claude " in result.stdout
        assert f"installed: {name}" not in result.stdout.replace(f"not installed: {name}", "")
    assert log.count("claude plugin install playbook@agent-playbook") == 2  # one pause, so two tries


HOOK_STEP = ('step="git hooks"', "done")


def _clone_with_hooks(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    hooks = clone / "scripts" / "git-hooks"
    hooks.mkdir(parents=True)
    for hook in ("pre-push", "commit-msg"):
        shutil.copy(ROOT / "scripts" / "git-hooks" / hook, hooks)  # keeps the executable bit
    run_git("init", "-q", str(clone))
    return clone


def test_both_hooks_are_installed_and_listed(tmp_path: Path) -> None:
    clone = _clone_with_hooks(tmp_path)
    result, _ = _run(tmp_path, f"cd clone\n{_section(*HOOK_STEP)}\n" + "printf '%s\\n' \"${summary[@]}\"")
    assert result.returncode == 0, result.stderr
    for hook in ("pre-push", "commit-msg"):
        assert os.access(clone / ".git" / "hooks" / hook, os.X_OK)
        assert f"installed: git hook {hook}\n" in result.stdout


@pytest.mark.parametrize("fault", ["not copied", "not executable", "other hooks folder"])
def test_a_hook_git_would_not_run_ends_the_setup_and_is_named(tmp_path: Path, fault: str) -> None:
    clone = _clone_with_hooks(tmp_path)
    step = _section(*HOOK_STEP)
    if fault == "not copied":
        step = re.sub(r"^cp scripts/git-hooks/commit-msg .*\n", "", step, flags=re.M)
    elif fault == "not executable":
        if sys.platform == "win32":
            pytest.skip("no executable bit on Windows")
        (clone / "scripts" / "git-hooks" / "commit-msg").chmod(0o644)
    else:
        run_git("config", "core.hooksPath", "elsewhere", cwd=clone)
    result, _ = _run(tmp_path, f"cd clone\n{step}")
    assert result.returncode != 0 and "reached-end" not in result.stdout
    assert "ERROR: cloud_setup: required, but missing: git hook " in result.stderr


def test_an_early_end_names_the_step_whatever_failed() -> None:
    head = SCRIPT[SCRIPT.index("# Whatever ends the setup early"):SCRIPT.index("# retry NAME")]
    code = f'set -euo pipefail\n{head}\nstep="virtual environment"\nfalse\necho reached-end'
    result = subprocess.run([_bash(), "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 1 and "reached-end" not in result.stdout
    assert "ERROR: cloud_setup: the setup ended in step: virtual environment (exit 1)" in result.stderr


def test_a_failed_freerouting_download_only_warns(tmp_path: Path) -> None:
    _fake(tmp_path, "bin/curl", "exit 22")
    result, log = _run(tmp_path, _section("FR_DIR=", "fi"))
    assert result.returncode == 0 and "Freerouting 2.5.0 not installed" in result.stderr
    assert len([line for line in log if line.startswith("curl")]) == 4


def _field() -> str:
    page = (ROOT / "docs" / "wiki" / "setup-linux-cloud.md").read_text(encoding="utf-8")
    (field,) = re.findall(r"^```bash\n(.*?)^```", page, re.M | re.S)
    return field


@pytest.mark.parametrize("state", ["checkout there", "cloned", "clone fails"])
def test_the_text_for_the_environments_field_calls_the_script(tmp_path: Path, state: str) -> None:
    made = "mkdir -p boardproof/scripts; echo 'echo called' > boardproof/scripts/cloud_setup.sh"
    _fake(tmp_path, "bin/git", "exit 128" if state == "clone fails" else made)
    before = f"{made}\n" if state == "checkout there" else ""
    result, log = _run(tmp_path, f"set +e\n{before}{_field()}")
    assert ("called" in result.stdout) is (state != "clone fails")
    if state == "clone fails":
        assert result.returncode == 1 and "step 'boardproof clone' failed" in result.stderr
    assert len([line for line in log if line.startswith("git clone")]) == {"checkout there": 0, "cloned": 1, "clone fails": 4}[state]


def test_every_item_that_only_warns_names_the_command_that_gets_it_later() -> None:
    warnings = re.findall(r'(?:\|\||^ +) *warn "([^"]*)"(.*)$', SCRIPT, re.M)
    assert {"git submodules", "KRT router", "Freerouting 2.5.0", "KiCad source"} <= {name for name, _ in warnings}
    assert [name for name, command in warnings if not re.match(r' "[^"]{10,}"$', command)] == []


@pytest.mark.parametrize("state", ["none", "there", "nothing to derive"])
def test_the_starter_patterns_never_replace_a_file_and_are_not_printed(tmp_path: Path, state: str) -> None:
    home = tmp_path / "home-x"
    home.mkdir()
    file = home / ".boardproof-forbidden.txt"
    if state == "there":
        file.write_text("mine\n", encoding="utf-8")
    root = "/repo" if state == "nothing to derive" else "/some-place/repo"
    step = _section('step="identity-check patterns"', "fi")
    result, _ = _run(tmp_path, f"HOME={home.as_posix()}\nROOT={root}\n{step}")
    assert result.returncode == 0 and "some-place" not in result.stdout + result.stderr
    if state == "none":
        assert file.read_text(encoding="utf-8").splitlines()[1:] == ["/some-place/", f"{home.as_posix()}/"]
    elif state == "there":
        assert file.read_text(encoding="utf-8") == "mine\n"
    else:
        assert not file.exists() and "WARNING: cloud_setup: identity-check patterns not installed" in result.stderr


@pytest.mark.parametrize("setting", ["HOME=/", "HOME=", "unset HOME"])
def test_the_starter_patterns_need_a_home_folder_of_their_own(tmp_path: Path, setting: str) -> None:
    step = _section('step="identity-check patterns"', "fi")
    line = "patterns=$" "home/.boardproof-forbidden.txt"  # split for the home-path test (test_kicad_demos.py)
    assert f"\n{line}\n" in step
    step = step.replace(line, "patterns=out.txt")  # never the real root folder
    result, _ = _run(tmp_path, f"{setting}\nROOT=/some-place/repo\n{step}")
    assert result.returncode == 0, result.stderr
    if setting != "unset HOME":
        assert not (tmp_path / "out.txt").exists() and "patterns not installed" in result.stderr
    else:  # the shell finds the home folder of the account
        last = (tmp_path / "out.txt").read_text(encoding="utf-8").splitlines()[-1]
        assert last.startswith("/") and last.endswith("/") and len(last) > 2


def test_the_setup_grants_no_permission() -> None:
    # A permission is the owner's to set (issue 709), not a script's in the repository.
    assert "permissions" not in SCRIPT and "send_message" not in SCRIPT


# --- the whole script, with every outside command faked ---

REQUIRED = [
    "KiCad 10 (kicad-cli)", "pcbnew under Python 3.12", "Java 25", "KiCad library tables",
    "virtual environment with boardproof and its MCP server", "git hook pre-push", "git hook commit-msg",
]
OPTIONAL = [
    "identity-check patterns", "git submodules", "KRT router", "Freerouting 2.5.0", "KiCad source",
    "git identity", "MCP server for other repositories", "marketplace agent-playbook", "plugin mattpocock-skills", "plugin playbook",
]
# Each fake logs its call and fails when the call matches $FAIL.
FAKE = 'echo "$(basename "$0") $*" >> "$LOG"\nif [ -n "$FAIL" ] && echo "$(basename "$0") $*" | grep -qE "$FAIL"; then exit 1; fi\n'


def _whole(tmp_path: Path, fail: str = "", kicad: str = "10.0.9") -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the whole script in a throw-away repository and home; a second call is a second setup."""
    repo, home, bins = tmp_path / "work" / "boardproof", tmp_path / "fake-home", tmp_path / "bin"
    if not repo.exists():
        for folder in (repo / "scripts" / "git-hooks", home, bins, tmp_path / "template"):
            folder.mkdir(parents=True, exist_ok=True)
        for hook in ("pre-push", "commit-msg"):
            shutil.copy(ROOT / "scripts" / "git-hooks" / hook, repo / "scripts" / "git-hooks")
        for table in ("sym-lib-table", "fp-lib-table"):
            (tmp_path / "template" / table).write_text("x", encoding="utf-8")
        run_git("init", "-q", str(repo))
        script = SCRIPT.replace("f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7",
                                hashlib.sha256(b"jar\n").hexdigest())
        for path, fake in (("/usr/bin/python3.12", "python3.12"), ("/etc/apt/sources.list.d", "no-sources"),
                           ("/usr/lib/jvm/java-25-openjdk-amd64/bin/java", "java"), ("/usr/share/kicad", tmp_path.as_posix())):
            assert path in script
            script = script.replace(path, fake)
        (repo / "scripts" / "cloud_setup.sh").write_text(script, encoding="utf-8", newline="\n")
        git = shutil.which("git")
        for name, body in {
            "sudo": "", "sleep": "", "python3.12": "", "java": "", "claude": "",
            "kicad-cli": 'echo "$KICAD"', "curl": 'while [ "$1" != -o ]; do shift; done; echo jar > "$2"',
            "python3": 'mkdir -p .venv/bin; cp "$(dirname "$0")/python3.12" .venv/bin/python',
            "git": f'case "$1" in submodule|clone) ;; *) exec "{git}" "$@";; esac',
        }.items():
            (bins / name).write_text(f"#!/bin/sh\n{FAKE}{body}\n", encoding="utf-8", newline="\n")
            (bins / name).chmod(0o755)
    log = tmp_path / "log"
    log.write_text("", encoding="utf-8")
    env = dict(hermetic_env(), HOME=home.as_posix(), LOG=log.as_posix(), FAIL=fail, KICAD=kicad,
               PATH=f"{bins}{os.pathsep}{os.environ['PATH']}")
    result = subprocess.run([_bash(), "boardproof/scripts/cloud_setup.sh"], cwd=repo.parent, env=env,
                            capture_output=True, text=True, timeout=60)
    return result, log.read_text(encoding="utf-8").splitlines()


def _listed(stdout: str) -> list[str]:
    return [line.removeprefix("cloud_setup: ") for line in stdout.splitlines() if line.startswith("cloud_setup: ")]


def test_the_whole_setup_lists_every_item_also_when_it_runs_again(tmp_path: Path) -> None:
    result, _ = _whole(tmp_path)
    assert result.returncode == 0, result.stderr
    expected = sorted([f"installed: {name}" for name in REQUIRED + OPTIONAL] + ["the test collection works"])
    assert sorted(_listed(result.stdout)) == expected
    (tmp_path / "work" / "kicad-src").mkdir()
    patterns = tmp_path / "fake-home" / ".boardproof-forbidden.txt"
    patterns.write_text("mine\n", encoding="utf-8")
    again, log = _whole(tmp_path)
    assert again.returncode == 0, again.stderr
    assert sorted(line.replace(" (the file was there)", "") for line in _listed(again.stdout)) == expected
    assert patterns.read_text(encoding="utf-8") == "mine\n"
    # issue 718: an old user entry goes, and no new one is made
    assert [line for line in log if line.startswith("claude mcp")] == ["claude mcp remove -s user boardproof"]


@pytest.mark.parametrize(("fail", "kicad", "name"), [
    ("", "9.0.4", "KiCad 10 (kicad-cli)"),
    (r"^python3\.12 -c import wx", "10.0.9", "pcbnew under Python 3.12"),
    ("^java ", "10.0.9", "Java 25"),
    ("^python -c import boardproof.server", "10.0.9", "virtual environment with boardproof and its MCP server"),
])
def test_a_missing_required_item_ends_the_setup_and_is_named(tmp_path: Path, fail: str, kicad: str, name: str) -> None:
    result, _ = _whole(tmp_path, fail, kicad)
    assert result.returncode != 0
    assert f"ERROR: cloud_setup: required, but missing: {name}" in result.stderr


def test_an_empty_library_table_ends_the_setup_and_is_named(tmp_path: Path) -> None:
    assert _whole(tmp_path)[0].returncode == 0
    (tmp_path / "fake-home" / ".config" / "kicad" / "10.0" / "fp-lib-table").unlink()
    (tmp_path / "template" / "fp-lib-table").unlink()
    (tmp_path / "template" / "fp-lib-table").touch()
    result, _ = _whole(tmp_path)
    assert result.returncode != 0 and "required, but missing: KiCad library tables" in result.stderr


def test_everything_optional_may_fail_together_and_is_named_with_its_command(tmp_path: Path) -> None:
    # issue 718: the MCP item is a file now, so a file of somebody else in its place makes it fail, not claude.
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / ".mcp.json").mkdir()
    result, _ = _whole(tmp_path, r"^git (submodule|clone|config --local)|^python scripts/setup_krt|^curl|^claude|pytest")
    assert result.returncode == 0, result.stderr
    listed = _listed(result.stdout)
    for name in OPTIONAL[1:]:
        assert [line for line in listed if line.startswith(f"WARNING, not installed: {name}. Later: ")], name
    assert [line for line in listed if line.startswith("WARNING, the test collection failed. See: .venv/bin/python ")]
    assert not {f"installed: {name}" for name in OPTIONAL[1:]} & set(listed)


def test_an_old_hook_that_the_copy_did_not_replace_ends_the_setup(tmp_path: Path) -> None:
    assert _whole(tmp_path)[0].returncode == 0
    (tmp_path / "bin" / "cp").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
    (tmp_path / "bin" / "cp").chmod(0o755)
    hook = tmp_path / "work" / "boardproof" / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\n# old\n", encoding="utf-8", newline="\n")
    result, _ = _whole(tmp_path)
    assert result.returncode != 0 and "required, but missing: git hook commit-msg" in result.stderr


# --- the closing list in a file, the git identity, one MCP registration (issue 718) ---


def _list_file(tmp_path: Path) -> list[str]:
    path = tmp_path / "work" / "boardproof" / ".tools" / "cloud_setup.txt"
    return [line.removeprefix("cloud_setup: ") for line in path.read_text(encoding="utf-8").splitlines()]


def test_the_closing_list_is_also_in_a_file_and_a_new_run_replaces_it(tmp_path: Path) -> None:
    for fail in (r"^git (submodule|clone)|^curl|^claude|pytest", ""):
        result, _ = _whole(tmp_path, fail)
        assert result.returncode == 0, result.stderr
        head, *listed = _list_file(tmp_path)
        assert re.fullmatch(r"run of \d{4}-\d\d-\d\d \d\d:\d\d UTC", head)
        assert listed == _listed(result.stdout)


def test_a_setup_that_ends_early_leaves_its_list_with_the_step(tmp_path: Path) -> None:
    result, _ = _whole(tmp_path, "^java ")
    assert result.returncode != 0
    listed = _list_file(tmp_path)
    assert "installed: pcbnew under Python 3.12" in listed
    assert listed[-1] == "ERROR: the setup ended in step: check of Java 25 (exit 1)"


def test_the_closing_list_holds_no_machine_path_and_no_value_of_a_variable(tmp_path: Path, monkeypatch) -> None:
    canary = "canary-7c1f"
    for name in ("GITHUB_TOKEN", "KICAD_PPA", "BOARDPROOF_REPO", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.setenv(name, canary)
    result, _ = _whole(tmp_path, r"^git (submodule|clone)|^python scripts/setup_krt|^curl|^claude|pytest")
    assert result.returncode == 0, result.stderr
    text = "\n".join(_list_file(tmp_path))
    machine_path = re.compile(r"(?<![\w.~:/-])/[A-Za-z]")
    assert canary not in text and tmp_path.as_posix() not in text and not machine_path.search(text)
    # No text of the list is built from a variable, also the warnings this run did not reach.
    body = SCRIPT
    for function in re.findall(r"^\w+\(\) \{\n.*?^\}$", SCRIPT, re.M | re.S):
        body = body.replace(function, "")
    calls = re.findall(r'(?<![\w$])(?:ok|warn|record|need) "([^"\n]*)"(?: "([^"\n]*)")?', body)
    assert len(calls) > 30
    built = [part for call in calls for part in call if "$" in part]
    assert built == ["git hook $hook"]  # a loop over the two hooks' fixed names
    assert [part for call in calls for part in call if machine_path.search(part)] == []


def test_a_write_to_the_list_file_that_fails_later_does_not_end_the_setup(tmp_path: Path) -> None:
    if not Path("/dev/full").exists():
        pytest.skip("no /dev/full on this system")
    result, _ = _run(tmp_path, "summary=()\nLIST=/dev/full\nok x\nwarn y z")
    assert result.returncode == 0 and "reached-end" in result.stdout, result.stderr


def test_a_list_file_that_cannot_be_written_does_not_end_the_setup(tmp_path: Path) -> None:
    assert _whole(tmp_path)[0].returncode == 0
    path = tmp_path / "work" / "boardproof" / ".tools" / "cloud_setup.txt"
    path.unlink()
    path.mkdir()
    result, _ = _whole(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "WARNING: cloud_setup: the closing list is not written to a file" in result.stderr
    assert "the test collection works" in _listed(result.stdout)


ALIAS = "TotallyNotAHackerTrustMeIAmADolphin"
ADDRESS = f"60357333+{ALIAS}@users.noreply.github.com"


def _identity_step() -> str:
    (step,) = re.findall(r'^step="git identity"\n(?:.+\n)+', SCRIPT, re.M)
    return step


def _config(clone: Path, key: str) -> str:
    return run_git("config", "--local", "--get-all", key, cwd=clone, check=False, text=True).stdout


def test_the_setup_sets_the_documented_identity_for_the_repository_only(tmp_path: Path) -> None:
    documented = dict(re.findall(
        r"^git config (user\.\w+) (\S+)$", (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8"), re.M
    ))
    assert documented == {"user.name": ALIAS, "user.email": ADDRESS, "user.useConfigOnly": "true"}
    clone = _clone_with_hooks(tmp_path)
    run_git("config", "user.email", "old@example.invalid", cwd=clone)
    run_git("config", "--add", "user.email", "older@example.invalid", cwd=clone)
    # A real-looking identity of the machine and of the environment: neither is taken over.
    machine = tmp_path / "gitconfig"
    machine.write_text("[user]\n\tname = Some Person\n\temail = person@example.invalid\n", encoding="utf-8")
    before = machine.read_bytes()
    env = (f"export GIT_CONFIG_GLOBAL={machine.as_posix()} EMAIL=env@example.invalid "
           "GIT_AUTHOR_NAME=Env GIT_AUTHOR_EMAIL=env@example.invalid")
    result, _ = _run(tmp_path, f"{env}\ncd clone\n{_identity_step()}")
    assert result.returncode == 0, result.stderr
    assert {key: _config(clone, key).strip() for key in documented} == documented
    assert machine.read_bytes() == before
    for which in ("AUTHOR", "COMMITTER"):
        ident = run_git("var", f"GIT_{which}_IDENT", cwd=clone, text=True).stdout
        assert ident.startswith(f"{ALIAS} <{ADDRESS}> ")


@pytest.mark.parametrize("broken", ["user.name", "user.email", "user.useConfigOnly"])
def test_an_identity_that_cannot_be_set_only_warns_and_leaves_no_address_without_the_name(
    tmp_path: Path, broken: str
) -> None:
    clone = _clone_with_hooks(tmp_path)
    git = shutil.which("git")
    _fake(tmp_path, "bin/git", f'case "$*" in *{broken}*) exit 1;; esac\nexec "{git}" "$@"')
    result, _ = _run(tmp_path, f"cd clone\n{_identity_step()}")
    assert result.returncode == 0 and "reached-end" in result.stdout
    assert "WARNING: cloud_setup: git identity not installed" in result.stderr
    if broken == "user.name":
        assert _config(clone, "user.email") == ""
        # Also with the address already there, the hook refuses the machine's name with it.
        run_git("config", "user.email", ADDRESS, cwd=clone)
        run_git("config", "user.name", "Real Person", cwd=clone)
        hook = ROOT / "scripts" / "git-hooks" / "commit-msg"
        refused, _ = _run(tmp_path, f"cd clone\nsh '{hook.as_posix()}' message")
        assert refused.returncode != 0 and "name" in refused.stderr


def _server(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]


def test_other_repositories_get_the_server_from_the_folder_of_the_checkouts(tmp_path: Path) -> None:
    result, _ = _whole(tmp_path)
    assert result.returncode == 0, result.stderr
    repo = tmp_path / "work" / "boardproof"
    written = _server(repo.parent / ".mcp.json")
    # The same name as the project's own entry, so that the nearer file wins in this repository.
    assert written.keys() == _server(ROOT / ".mcp.json").keys() == {"boardproof"}
    entry = written["boardproof"]
    assert entry["command"].endswith("/work/boardproof/.venv/bin/python")
    assert entry["args"] == [entry["command"].removesuffix(".venv/bin/python") + "scripts/mcp_server.py"]
    # The board sets are there from the start (issue 942).
    assert entry["env"] == {"BOARDPROOF_TOOLSETS": "placement,routing,verification,diagnostics"}


@pytest.mark.parametrize("ending", ["\n", ""])
def test_the_mcp_file_of_an_earlier_setup_is_renewed(tmp_path: Path, ending: str) -> None:
    assert _whole(tmp_path)[0].returncode == 0
    path = tmp_path / "work" / ".mcp.json"
    new = path.read_text(encoding="utf-8")
    old = json.loads(new)
    del old["mcpServers"]["boardproof"]["env"]
    path.write_text(json.dumps(old) + ending, encoding="utf-8", newline="\n")
    result, _ = _whole(tmp_path)
    assert result.returncode == 0, result.stderr
    assert path.read_text(encoding="utf-8") == new
    assert "MCP server for other repositories not installed" not in result.stderr


def test_an_mcp_file_of_somebody_else_is_kept_and_warned_about(tmp_path: Path) -> None:
    assert _whole(tmp_path)[0].returncode == 0
    path = tmp_path / "work" / ".mcp.json"
    path.write_text("mine\n", encoding="utf-8")
    result, _ = _whole(tmp_path)
    assert result.returncode == 0, result.stderr
    assert path.read_text(encoding="utf-8") == "mine\n"
    assert "WARNING: cloud_setup: MCP server for other repositories not installed" in result.stderr


@pytest.mark.parametrize("root", ["/repo", '/a"b/repo', "/a\\b/repo", "/a$b/repo"])
def test_no_mcp_file_for_the_root_folder_or_a_path_json_cannot_hold(tmp_path: Path, root: str) -> None:
    _fake(tmp_path, "bin/claude", "exit 0")
    step = _section('step="Claude Code: MCP server and plugins"', 'mcp_json=')
    step += "\n" + _section('if [ "$(cat', "fi")
    line = 'mcp_file="$(dirname "$ROOT")/.mcp.json"'
    assert f"\n{line}\n" in step
    step = step.replace(line, "mcp_file=out.json")  # never the real folder
    result, _ = _run(tmp_path, f"ROOT='{root}'\n{step}")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "out.json").exists()
    assert "MCP server for other repositories not installed" in result.stderr


def test_the_documented_way_to_keep_the_board_sets_out_survives_a_new_setup(tmp_path: Path) -> None:
    page = " ".join((ROOT / "docs" / "wiki" / "setup-linux-cloud.md").read_text(encoding="utf-8").split())
    assert 'set the value of `BOARDPROOF_TOOLSETS` to `""`' in page
    assert _whole(tmp_path)[0].returncode == 0
    path = tmp_path / "work" / ".mcp.json"
    mine = json.loads(path.read_text(encoding="utf-8"))
    mine["mcpServers"]["boardproof"]["env"]["BOARDPROOF_TOOLSETS"] = ""
    path.write_text(json.dumps(mine), encoding="utf-8")
    result, _ = _whole(tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(path.read_text(encoding="utf-8")) == mine
