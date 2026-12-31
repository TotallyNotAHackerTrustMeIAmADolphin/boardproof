"""How a program is found and how git is called, so that a folder of files from someone else decides neither (issue 906).

On Windows ``CreateProcess`` looks for a bare program name in the current folder before the system folder and ``PATH``
(Microsoft's ``CreateProcessW`` page), unless ``NoDefaultCurrentDirectoryInExePath`` exists
(``NeedCurrentDirectoryForExePathW``). ``boardproof/__init__.py`` sets it for this process and what it starts.
``which`` is for a lookup by hand: ``shutil.which`` of Python 3.11 puts the current folder first on Windows whatever
that variable says.
"""

from __future__ import annotations

import os
import shutil
import sys

# A repository's own config can name commands. These switch off what git reads it for in the commands we run.
GIT_SAFE_ARGS = ("--no-pager", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}")
_REDIRECTING = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR",
                "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS")


def which(name: str) -> str | None:
    """``shutil.which``, but never a program found through the current folder or a relative ``PATH`` entry."""
    found = shutil.which(name)
    if found is None or os.path.isabs(found):
        return found
    suffixes = [""]
    if sys.platform == "win32":  # as Windows runs it: a name without an extension of PATHEXT is no program
        suffixes = [s for s in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if s]
        if os.path.splitext(name)[1].upper() in (s.upper() for s in suffixes):
            suffixes = [""]
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        for suffix in suffixes:
            candidate = os.path.join(folder, name + suffix)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def git_env() -> dict[str, str]:
    """The caller's environment for a git that only reads a repository nobody vouches for: no variable that redirects it,
    no lazy fetch of a missing object and no transport at all (a partial clone's config can name the command that a fetch
    runs). ``GIT_ALLOW_PROTOCOL`` lists the transports git may use and is set because older git lacks the first switch.
    ``/`` is its only entry: an empty value allows a remote helper with an empty name, and a word such as ``none`` allows
    a helper of that name, which the repository's config can define as an alias."""
    env = {k: v for k, v in os.environ.items() if k not in _REDIRECTING and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="/", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="0")
    return env


def git_argv(cwd: str | os.PathLike[str], *args: str) -> list[str]:
    return ["git", *GIT_SAFE_ARGS, "-C", os.fspath(cwd), *args]
