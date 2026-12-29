"""One rule for long tool answers (GitHub issue 230): counts and the first items by default, the
full list only when the caller passes ``detail=true``. Safety fields (status, code, revision_token,
not_measured, gate, refusal reasons) never go through here."""

from __future__ import annotations

import json
import os
import secrets
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from boardproof import usage_log

LIMIT = 20  # items of an attention list shown without detail
DETAIL_NOTE = "Lists are cut to the first 20 items; pass detail=true for every item."


def listing(name: str, items: list, detail: bool) -> dict[str, Any]:
    """``{name: items, name_count: n}``; without ``detail`` at most LIMIT items, and
    ``name_truncated: true`` when some were cut."""
    out: dict[str, Any] = {name: list(items) if detail else list(items[:LIMIT]), f"{name}_count": len(items)}
    if not detail and len(items) > LIMIT:
        out[f"{name}_truncated"] = True
    return out


def counted(name: str, items: list, detail: bool) -> dict[str, Any]:
    """A list that needs no attention: only ``name_count`` without ``detail``, the list too with it."""
    out: dict[str, Any] = {f"{name}_count": len(items)}
    if detail:
        out[name] = list(items)
    return out


FINDINGS_LIMIT = 50  # issue 364: one board gave 83 000 characters when findings and lines were both listed


def capped(name: str, items: list, detail: bool, kind_key: str | None = "kind") -> dict[str, Any]:
    """Counts first (``counts_by_kind`` by ``kind_key``, ``name_count``), then ``name_truncated`` (always present)
    and the list: the first FINDINGS_LIMIT items without ``detail``, every item with it. Each item once."""
    out: dict[str, Any] = {}
    if kind_key:
        kinds: dict[str, int] = {}
        for item in items:
            kinds[str(item.get(kind_key))] = kinds.get(str(item.get(kind_key)), 0) + 1
        out["counts_by_kind"] = dict(sorted(kinds.items()))
    out[f"{name}_count"] = len(items)
    out[f"{name}_truncated"] = not detail and len(items) > FINDINGS_LIMIT
    out[name] = list(items) if detail else list(items[:FINDINGS_LIMIT])
    return out


# --- the size of a whole answer (issue 792) ------------------------------------------------------

# Characters of the answer as indented JSON. Claude Code refuses an MCP result over 25,000 tokens by default and moves a
# text result over 50,000 characters to a file (its MCP documentation); 40,000 is under both at 1.6 characters a token or more.
ANSWER_LIMIT = 40_000
NEVER_CUT = frozenset({"verdict", "incomplete_reasons", "reasons", "status", "states", "state", "counts", "truncated", "full_lists"})
_FIRST = ("verdict", "status", "incomplete_reasons", "states", "counts", "truncated", "full_lists")
_CAPS = (50, 20, 10, 5, 3, 1, 0)  # items kept of every list while the answer is over the limit
_MAP_KEYS = 100  # a dict with more keys than this is data (one key per net, say) and is cut as a list is
_TEXT = 2000  # characters kept of a long text while the answer is over the limit
ENV_VAR = "BOARDPROOF_ANSWER_DIR"  # another folder for the complete answers
KEPT_FILES = 20


def size(answer: Any) -> int:
    """Characters of ``answer`` as a client may get it: indented, non-ASCII escaped, so never an underestimate."""
    return len(json.dumps(answer, indent=2, default=str))


def answers_dir() -> Path:
    value = os.environ.get(ENV_VAR, "").strip()
    return Path(value) if value else usage_log.data_dir() / "answers"


def _write_complete(complete: dict) -> tuple[str | None, str | None]:
    """``(path, None)`` of the file that holds ``complete``, or ``(None, why it could not be written)``. Only the newest
    ``KEPT_FILES`` are kept."""
    try:
        folder = answers_dir().absolute()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"answer-{time.time_ns()}-{secrets.token_hex(4)}.json"
        part = path.with_suffix(".part")
        try:
            part.write_text(json.dumps(complete, indent=1, default=str), encoding="utf-8")
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        for old in sorted(folder.glob("answer-*.json"), key=lambda p: p.name, reverse=True)[KEPT_FILES:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass  # a file too many is kept; the one just written stands
    return str(path), None


def _shrink(node: Any, cap: int, path: str, seen: dict[str, list[int]]) -> Any:
    """``node`` with every list, large map and long text cut to ``cap``; ``seen[path]`` adds up ``[there, shown]``."""
    def note(there: int, shown: int) -> None:
        total = seen.setdefault(path, [0, 0])
        total[0] += there
        total[1] += shown

    if isinstance(node, str):
        keep = _TEXT if cap > 1 else _TEXT // 10
        if len(node) <= keep:
            return node
        note(len(node), keep)
        return node[:keep]
    if isinstance(node, (list, tuple)):
        kept = list(node[:cap])
        note(len(node), len(kept))
        return [_shrink(item, cap, f"{path}[]", seen) for item in kept]
    if isinstance(node, dict):
        keys = list(node)
        if len(keys) > max(cap, _MAP_KEYS):
            note(len(keys), cap)
            keys = keys[:cap]
        return {k: node[k] if k in NEVER_CUT else _shrink(node[k], cap, f"{path}.{k}" if path else str(k), seen) for k in keys}
    return node


def _skeleton(node: Any, keep: Collection[str]) -> Any:
    """Only the parts that are never cut, at whatever depth they stand; None where there is none."""
    if not isinstance(node, dict):
        return None
    out = {k: v if k in keep else _skeleton(v, keep) for k, v in node.items()}
    return {k: v for k, v in out.items() if k in keep or v} or None


def _ordered(answer: dict) -> dict:
    return {**{k: answer[k] for k in _FIRST if k in answer}, **{k: v for k, v in answer.items() if k not in _FIRST}}


def limited(view: dict, complete: dict, *, cuts: dict, detail: bool, keep: Collection[str] = (),
            retry: str = "call again with detail=true for every item") -> dict:
    """The answer of a tool, within ``ANSWER_LIMIT`` (issue 792). ``view`` is the default answer, ``complete`` the one
    with every item, ``cuts`` what ``view`` already leaves out of ``complete`` (``{name: {"count": n, ...}}``).
    ``detail=True`` gives ``complete`` when it fits. Whenever something is left out, ``complete`` goes to a file and the
    answer carries ``truncated`` and ``full_lists``. A file that cannot be written is said; with ``detail=True`` the
    complete answer is then returned as it is, uncut. The keys of ``NEVER_CUT`` and ``keep`` are never cut: when they
    alone are over the limit, ``full_lists.over_size_limit`` says so."""
    if detail and size(complete) <= ANSWER_LIMIT:
        return _ordered(complete)
    if not detail and not cuts and size(view) <= ANSWER_LIMIT:
        return _ordered(view)
    path, error = _write_complete(complete)
    if error is not None and detail:
        return _ordered({**complete, "full_lists": {"error": f"the answer is over {ANSWER_LIMIT} characters and the file for it "
                                                              f"could not be written ({error}): nothing is cut here"}})
    if path is None:
        full_lists: dict[str, Any] = {"error": f"the complete lists could not be written to a file ({error}); {retry}"}
    else:
        full_lists = {"path": path, "holds": "the complete answer, every list in full"}
    if detail:
        full_lists["why"] = f"detail=true is over {ANSWER_LIMIT} characters, so this is the short answer"

    def assemble(body: dict, seen: dict[str, list[int]]) -> dict:
        truncated = dict(cuts)
        truncated.update({name: {"count": there, "shown": shown} for name, (there, shown) in seen.items() if shown < there})
        return _ordered({**body, "truncated": truncated, "full_lists": full_lists})

    protected = NEVER_CUT | frozenset(keep)
    out = assemble(view, {})
    for cap in _CAPS:
        if size(out) <= ANSWER_LIMIT:
            return out
        seen: dict[str, list[int]] = {}
        body = {k: v if k in protected else _shrink(v, cap, str(k), seen) for k, v in view.items()}
        out = assemble(body, seen)
    if size(out) <= ANSWER_LIMIT:
        return out
    body = _skeleton(view, protected) or {}
    omitted = {str(k): {"omitted": True, **({"count": len(v)} if isinstance(v, (list, dict)) else {})}
               for k, v in view.items() if k not in protected}
    out = _ordered({**body, "truncated": {**cuts, **omitted}, "full_lists": full_lists})
    if size(out) > ANSWER_LIMIT:
        full_lists["over_size_limit"] = f"the parts that are never cut are alone over {ANSWER_LIMIT} characters"
    return out
