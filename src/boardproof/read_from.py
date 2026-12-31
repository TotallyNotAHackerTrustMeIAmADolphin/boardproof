"""Centralized ``read_from`` provenance field for reporting tools (issue 649).

Every tool that reports on a board or schematic (gate, DRC, ERC, checks,
measurements, renders, exports) names the absolute path of the file it read and
a short SHA-256 content identifier in one concise ``read_from`` field so LLM
callers can tell at a glance which file and revision produced a report (#260).

* Single file:  ``{"path": "<abs>", "sha256": "<12 hex>" | None}``
* Multiple:     ``[{"path": ..., "sha256": ...}, ...]``

``sha256`` is the content before the tool runs. The file is hashed again
afterwards; when it differs, the entry also says ``changed: True``, because the
tool may have read either content (or written the file itself). An edit that is
undone during the call is not seen.

A state ``diff_schematic`` reads from git is named by ``revision`` and, when the
tool resolved it, ``commit``; ``sha256`` is ``None`` for a file that is read
from git only.

``path`` and ``sha256`` always describe the original file. Whether a tool works
on a scratch copy of it is not said (issue 763: a list of such tools was wrong
three times). Only the files named in the path arguments are hashed, not what
the tool reads beside them (sub-sheets, ``.kicad_pro``, ``.kicad_dru``,
libraries). When a file is missing, unreadable, or a directory, ``sha256`` is
``None``.

``install(mcp)`` wraps ``mcp.add_tool`` once in ``server.build_server`` so
every read-only tool with a file-path argument in ``PATH_ARGS``, plus the
explicit ``EXTRA_REPORTING_TOOLS``, receives ``read_from`` without per-tool
boilerplate.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import os
from pathlib import Path
from typing import Any

from boardproof import read_guard

KEY = "read_from"
SHA_LEN = 12

# Input parameter names that identify files a reporting tool reads.
PATH_ARGS: tuple[str, ...] = (
    "pcb_path",
    "pcb_paths",
    "before_pcb_path",
    "after_pcb_path",
    "revision_pcb_path",
    "sch_path",
    "schematic_path",
    "root_sch",
    "after_root_sch",
    "parent_sch",
    "before",
    "after",
    "dru_path",
    "other_dru_path",
    "baseline_path",
    "baseline",
    "footprint_path",
    "netlist_path",
    "spice_netlist",
    "krt_log_path",
    "path",
)

# Reporting/export tools whose annotations are not read-only (e.g. they write
# output files or a baseline snapshot) yet still report on an input file.
EXTRA_REPORTING_TOOLS: frozenset[str] = frozenset({
    "pin_rule_baseline",
    "export_manufacturing_package",
    "run_pre_order_check",
})

def _is_read_only(annotations: Any) -> bool:
    if isinstance(annotations, dict):
        return bool(annotations.get("readOnlyHint"))
    return bool(getattr(annotations, "read_only_hint", None) or getattr(annotations, "readOnlyHint", None))


def _resolve_abs(raw_path: str) -> str:
    try:
        return str(Path(raw_path).resolve())
    except (OSError, RuntimeError, ValueError):  # a symlink loop, a NUL in the name: the tool reports it
        return os.path.abspath(raw_path)


def short_sha256(path: str | Path) -> str | None:
    """First ``SHA_LEN`` hex chars of the file's SHA-256, or ``None`` if unreadable or not a file."""
    target = Path(path)
    try:
        if not target.is_file():
            return None
        digest = hashlib.sha256()
        with read_guard.unrecorded(), target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()[:SHA_LEN]
    except (OSError, ValueError):
        return None


def file_entry(raw_path: str) -> dict[str, Any]:
    """One compact ``read_from`` record for ``raw_path``."""
    resolved = _resolve_abs(raw_path)
    entry: dict[str, Any] = {"path": resolved, "sha256": short_sha256(resolved)}
    return entry


def _str_paths(value: Any) -> list[str]:
    if isinstance(value, str) and value:
        return [value]
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str) and v]
    return []


def _extract_paths(arguments: dict[str, Any]) -> list[str]:
    raw: list[str] = []
    for arg in PATH_ARGS:
        raw.extend(_str_paths(arguments.get(arg)))
    seen: set[str] = set()
    unique: list[str] = []
    for item in raw:
        resolved = _resolve_abs(item)
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return unique


def should_wrap(name: str, annotations: Any, signature: inspect.Signature) -> bool:
    """Whether tool ``name`` should automatically carry ``read_from``."""
    if name in EXTRA_REPORTING_TOOLS:
        return True
    if not _is_read_only(annotations):
        return False
    # A parameter of such a name that takes no string names no file (the baseline: dict of the DRC comparison).
    return any(
        arg in signature.parameters and "str" in str(signature.parameters[arg].annotation) for arg in PATH_ARGS
    )


def snapshot(arguments: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Compute the ``read_from`` value for ``arguments`` before the tool runs."""
    paths = _extract_paths(arguments)
    if not paths:
        return None
    entries = [file_entry(p) for p in paths]
    return entries[0] if len(entries) == 1 else entries


def longest(arguments: dict[str, Any]) -> dict[str, Any]:
    """The field as large as ``install`` can attach it for ``arguments`` (empty when no file is named), for a tool that
    keeps its answer within a size limit before the field is on it."""
    entries = [{"path": p, "sha256": "0" * SHA_LEN, "changed": True} for p in _extract_paths(arguments)]
    return {KEY: entries[0] if len(entries) == 1 else entries} if entries else {}


def _mark_changed(provenance: dict[str, Any] | list[dict[str, Any]] | None) -> None:
    """Hash every named file again and mark one that differs from the pre-call hash."""
    for entry in [provenance] if isinstance(provenance, dict) else provenance or []:
        if entry["sha256"] is None and "revision" in entry:
            continue  # read from git only: the working file says nothing about it
        if short_sha256(entry["path"]) != entry["sha256"]:
            entry["changed"] = True


def _mark_revisions(
    provenance: dict[str, Any] | list[dict[str, Any]] | None, arguments: dict[str, Any], result: Any
) -> None:
    """``diff_schematic`` can read a state from a git revision: name the revision and the commit the tool says it
    read, and drop the hash of a working file that no state reads."""
    before = ("before", "root_sch")
    sides = (
        ("before", before, arguments.get("before_revision")),
        ("after", ("after", "after_root_sch") if arguments.get("after") else before, arguments.get("after_revision")),
    )
    if not any(revision for _, _, revision in sides):
        return
    states = result.get("states") if isinstance(result, dict) else None
    commits = {state.get("label"): state.get("commit") for state in states or []}
    for entry in [provenance] if isinstance(provenance, dict) else provenance or []:
        read = [
            (label, revision) for label, keys, revision in sides
            if entry["path"] in [_resolve_abs(p) for key in keys for p in _str_paths(arguments.get(key))]
        ]
        from_git = [(label, revision) for label, revision in read if revision]
        if not from_git:
            continue
        entry["revision"] = ",".join(dict.fromkeys(revision for _, revision in from_git))
        if all(commits.get(label) for label, _ in from_git):
            entry["commit"] = ",".join(dict.fromkeys(commits[label] for label, _ in from_git))
        if len(from_git) == len(read):
            entry["sha256"] = None


def _finish(result: Any, provenance: Any, arguments: dict[str, Any]) -> Any:
    """Everything that is known only after the call."""
    _mark_revisions(provenance, arguments, result)
    _mark_changed(provenance)
    return _attach(result, provenance)


def _attach(result: Any, provenance: dict[str, Any] | list[dict[str, Any]] | None) -> Any:
    if provenance is None or not isinstance(result, dict) or KEY in result:
        return result
    return {**result, KEY: provenance}


def wrap_tool(fn: Any, *, name: str, annotations: Any) -> Any:
    """Wrap ``fn`` to attach ``read_from`` when it is a reporting tool."""
    signature = inspect.signature(fn)
    if not should_wrap(name, annotations, signature):
        return fn

    def _bind(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            bound = dict(signature.bind_partial(*args, **kwargs).arguments)
        except TypeError:
            bound = dict(kwargs)
        if name == "diff_schematic" and not bound.get("after"):
            bound.pop("after_root_sch", None)  # the tool reads it only beside ``after``
        return bound

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            arguments = _bind(args, kwargs)
            provenance = snapshot(arguments)
            result = await fn(*args, **kwargs)
            return _finish(result, provenance, arguments)

    else:

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            arguments = _bind(args, kwargs)
            provenance = snapshot(arguments)
            result = fn(*args, **kwargs)
            return _finish(result, provenance, arguments)

    wrapper._read_from_wrapped = True  # type: ignore[attr-defined]
    return wrapper


def install(mcp: Any) -> None:
    """Wrap ``mcp.add_tool`` once so every reporting tool carries ``read_from``."""
    original = mcp.add_tool

    def add_tool(fn: Any, *args: Any, **kwargs: Any) -> Any:
        name = kwargs.get("name") or getattr(fn, "__name__", "")
        annotations = kwargs.get("annotations")
        return original(wrap_tool(fn, name=name, annotations=annotations), *args, **kwargs)

    mcp.add_tool = add_tool
