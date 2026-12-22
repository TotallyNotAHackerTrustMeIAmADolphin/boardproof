"""`scripts/cloud_setup.sh` installs every extra the suite needs in a cloud session (issue 554) and
retries its network steps (issue 566).

Without `copilot`, kicad-python is missing and `tests/test_ipc.py::TestConnectionFailsClosed` fails.
"""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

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
    assert len(found) == 3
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
    env = {**os.environ, "LOG": log.as_posix(), "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run([_bash(), "-c", full], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    return result, log.read_text(encoding="utf-8").splitlines()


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
    result, log = _run(tmp_path, f"cd work\n{_section('if [ ! -d ../kicad-src ]', 'fi')}")
    assert result.returncode == 0 and "WARNING: KiCad source not cloned" in result.stderr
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
    assert ("WARNING: KRT" in result.stderr) is (exit_code != 0)


NETWORK = re.compile(
    r"apt-get (?:update|install)|add-apt-repository|submodule update|pip install|setup_krt\.py|\bcurl |git clone|"
    r"claude plugin (?:marketplace add|install)"
)


def test_every_network_step_goes_through_retry() -> None:
    body = SCRIPT
    for function in re.findall(r"^\w+\(\) \{\n.*?^\}$", SCRIPT, re.M | re.S):
        body = body.replace(function, "")
    lines = [line.strip() for line in body.splitlines() if not line.lstrip().startswith("#")]
    steps = [line for line in lines if NETWORK.search(line)]
    assert len(steps) == 12
    assert [line for line in steps if not line.startswith("retry ")] == []


def test_the_demo_projects_are_installed_at_the_pinned_major_version() -> None:
    (packages,) = re.findall(r'^apt_install "KiCad[^\n]*$', SCRIPT, re.M)
    for name in ("kicad", "kicad-demos", "kicad-symbols", "kicad-footprints"):
        assert f"'{name}=10.*'" in packages


def test_large_transfers_that_start_again_from_zero_get_600_seconds_per_try() -> None:
    for step in ("git submodules", "Python packages", "KRT router", "Freerouting download", "KiCad source clone"):
        assert re.search(rf'^ *retry "{step}" 600 ', SCRIPT, re.M), step
