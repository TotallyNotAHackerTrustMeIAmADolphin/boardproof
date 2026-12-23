"""ngspice for tests: skip when it is absent, fail when ``NGSPICE_REQUIRED`` is set (build ticket 02).

ngspice is an environment fact, not code. Since the owner decision of 2026-10-30 (issue 40) it is
optional while the simulation map is parked: the batch gate no longer sets ``NGSPICE_REQUIRED``, a
live test skips with the reason when ngspice is absent, and ``scripts/known-skips.toml`` allows
exactly those skips (a file and a ``max`` each), so they stay counted and printed and any other skip
is RED. The live tests still run when ``NGSPICE_PATH`` is set. ``NGSPICE_REQUIRED`` (any value but
empty or ``0``) still turns the skip into a failure, for a machine that wants it strict. The rule is
otherwise the same as
``KICAD_DEMOS_REQUIRED`` (``tests/_kicad_demos.py``) and ``KICAD_ROUTING_TOOLS_REQUIRED``
(``tests/_krt.py``).

The binary is found by ``simulation.find_ngspice()``: ``NGSPICE_PATH`` first (the pinned install,
``ngspice_con.exe`` on Windows), then PATH, then platform globs. A ``NGSPICE_PATH`` that is set
but wrong is reported, never silently bypassed.

The version (issue 597, ``require_pinned``): where the pinned install is expected, that is where
``NGSPICE_PATH`` names it or ``NGSPICE_REQUIRED`` is set, another version is a failure. An ngspice
found without ``NGSPICE_PATH`` is whatever the system packages carry (Ubuntu 24.04: 42), so another
version there skips the version test with both versions in the reason, one allowed skip.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NoReturn

import pytest

REQUIRED_FLAG = "NGSPICE_REQUIRED"
PATH_VAR = "NGSPICE_PATH"
PINNED_VERSION = "47"  # the version the recorded fixture and the live tests are pinned to


def ngspice_required(env: Mapping[str, str] = os.environ) -> bool:
    """True when ``NGSPICE_REQUIRED`` is set to anything but empty or ``0``."""
    return env.get(REQUIRED_FLAG, "").strip() not in ("", "0")


def missing(reason: str, env: Mapping[str, str] = os.environ) -> NoReturn:
    """Skip with the reason, or fail when ``NGSPICE_REQUIRED`` is set."""
    if ngspice_required(env):
        pytest.fail(f"ngspice is required ({REQUIRED_FLAG} is set) but not usable: {reason}", pytrace=False)
    pytest.skip(
        f"ngspice not installed/found: {reason.rstrip('. ')}. Set {PATH_VAR} to ngspice_con.exe "
        f"(pinned version {PINNED_VERSION}). ngspice is optional while the simulation map is parked (issue #40); "
        f"{REQUIRED_FLAG}=1 makes this a failure"
    )


def require_pinned(version_output: str, env: Mapping[str, str] = os.environ) -> None:
    """Return when ``ngspice --version`` printed the pinned version, else skip / fail (module docstring).
    An output without a version always fails: unknown is not "another version"."""
    __tracebackhide__ = True  # the skip is reported at the test's file, by which known-skips.toml allows it
    printed = re.search(r"\bngspice-(\d[\w.+-]*)", version_output)
    if printed is None:
        pytest.fail(f"no ngspice version in the output of --version: {version_output[:300]!r}", pytrace=False)
    found = printed.group(1)
    if found == PINNED_VERSION:
        return
    if env.get(PATH_VAR) or ngspice_required(env):
        pytest.fail(
            f"ngspice {found} is installed, not the pinned version {PINNED_VERSION}, and {PATH_VAR} or "
            f"{REQUIRED_FLAG} is set: install the pinned version, or re-record tests/fixtures/spice/ and change PINNED_VERSION",
            pytrace=False,
        )
    pytest.skip(
        f"ngspice of another version than the pinned one: found ngspice {found} without {PATH_VAR}, not the pinned version "
        f"{PINNED_VERSION} (issue #597). Set {PATH_VAR} to the pinned install; another version there is a failure"
    )


def exe_or_missing(
    env: Mapping[str, str] = os.environ,
    find: Callable[[], Path | None] | None = None,
) -> Path:
    """The ngspice executable, or skip / fail by ``NGSPICE_REQUIRED``."""
    if find is None:
        from boardproof.toolsets import simulation

        find = simulation.find_ngspice
    found = find()
    if found is None:
        override = env.get(PATH_VAR)
        missing(
            f"{PATH_VAR}={override!r} is not a file" if override else f"{PATH_VAR} is unset and none is on PATH",
            env,
        )
    return found
