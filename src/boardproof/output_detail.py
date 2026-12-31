"""One rule for long tool answers (GitHub issue 230): counts and the first items by default, the
full list only when the caller passes ``detail=true``. Safety fields (status, code, revision_token,
not_measured, gate, refusal reasons) never go through here."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import sys
import time
from collections import Counter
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
NEVER_CUT = frozenset({"verdict", "incomplete_reasons", "reasons", "status", "states", "state", "counts", "truncated", "full_lists", "tell_the_owner", "order", "small_or_to_judge", "not_known"})
CUT_KEY = "cut_by_size_limit"  # in every section the size guard cut: what, and what the rest of the section describes
CUT_NOTE = "the other counts and flags of this section describe it before the size limit"
_COMPLETENESS = ("all_listed", "returned", "truncated")  # they speak of a list as it was before the cut: absent beside one
_WARNING_LISTS = ("warnings", "warnings_new", "warnings_grouped", "warnings_new_grouped")
_FIRST = ("order", "small_or_to_judge", "not_known", "verdict", "status", "incomplete_reasons", "states", "counts", "tell_the_owner", "truncated", "full_lists", CUT_KEY)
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


def _write_complete(complete: dict, project: Path) -> tuple[str | None, str | None]:
    """``(path, None)`` of the file that holds ``complete``, or ``(None, why there is none)``. Only the newest ``KEPT_FILES``
    are kept. A folder that is relative or inside ``project`` is not used: the file lies outside the project."""
    try:
        folder = answers_dir()
        if not folder.is_absolute():
            return None, f"the folder {folder} is relative; set {ENV_VAR} to an absolute folder outside the project"
        if folder.resolve().is_relative_to(project.resolve()):
            return None, f"the folder {folder} lies inside the project; set {ENV_VAR} to a folder outside it"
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


def keep_complete(complete: dict, project: Path) -> dict[str, Any]:
    """The ``full_lists`` entry for a tool that shortens its own answer (issue 852): the file that holds ``complete``
    with its sha256, or why there is none."""
    path, error = _write_complete(complete, project)
    if path is not None:
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError as exc:
            path, error = None, f"{type(exc).__name__}: {exc}"
    if path is None:
        return {"error": f"the complete lists could not be written to a file ({error}); call again with detail=true"}
    return {"path": path, "sha256": digest, "holds": "the complete answer, every list in full"}


def _key(node: Any) -> str:
    return json.dumps(node, sort_keys=True, default=str)


def _objects(node: Any, found: Counter) -> Counter:
    """How often each object stands in a list of ``node``, at any depth."""
    if isinstance(node, dict):
        for value in node.values():
            _objects(value, found)
    elif isinstance(node, (list, tuple)):
        for item in node:
            if isinstance(item, dict):
                found[_key(item)] += 1
            _objects(item, found)
    return found


def _compare(complete: Any, answer: Any, path: str, present: Counter, seen: dict[str, list[int]]) -> None:
    """Adds to ``seen[path]`` ``[there, shown]`` for what ``answer`` holds of ``complete``. Computed from the two, so that no
    cut depends on a record of whoever made it. An item of a missing list that stands elsewhere in the answer (an example of
    a group) counts as shown."""
    def note(there: int, shown: int) -> None:
        total = seen.setdefault(path, [0, 0])
        total[0] += there
        total[1] += shown

    if isinstance(complete, dict) and isinstance(answer, dict):
        missing = [k for k in complete if k not in answer]
        if missing and len(complete) > _MAP_KEYS:  # a map: said once, not key by key
            note(len(complete), len(complete) - len(missing))
        for k, value in complete.items():
            name = f"{path}.{k}" if path else str(k)
            if k in answer:
                _compare(value, answer[k], name, present, seen)
            elif len(complete) <= _MAP_KEYS:
                if isinstance(value, (list, tuple)):
                    here = 0
                    for item in value:  # each one that stands elsewhere counts for one, not for all that are like it
                        if isinstance(item, dict) and present[found := _key(item)]:
                            present[found] -= 1
                            here += 1
                    if here < len(value):
                        total = seen.setdefault(name, [0, 0])
                        total[0] += len(value)
                        total[1] += here
                elif value not in (None, {}, ""):
                    total = seen.setdefault(name, [0, 0])
                    total[0] += len(value) if isinstance(value, dict) else 1
    elif isinstance(complete, (list, tuple)) and isinstance(answer, (list, tuple)):
        note(len(complete), len(answer))
        for there, shown in zip(complete, answer, strict=False):
            _compare(there, shown, f"{path}[]", present, seen)
    elif isinstance(complete, str) and isinstance(answer, str):
        note(len(complete), len(answer))
    elif type(complete) in (dict, list, str):
        note(1, 0)


def differences(complete: dict, answer: dict) -> dict[str, dict[str, int]]:
    """``{path: {"count": n, "shown": k}}`` for everything of ``complete`` that ``answer`` does not hold."""
    seen: dict[str, list[int]] = {}
    _compare(complete, answer, "", _objects(answer, Counter()), seen)
    return {name: {"count": there, "shown": shown} for name, (there, shown) in seen.items() if shown < there}


def _set_flags(node: Any, path: str, cut: Collection[str]) -> None:
    """The flags of the sections (``warnings_cut``, ``<list>_truncated``) from what was compared as cut."""
    def is_cut(name: str) -> bool:
        return any(c == name or c.startswith((f"{name}[", f"{name}.")) for c in cut)

    if isinstance(node, dict):
        here = f"{path}." if path else ""
        if "warnings_cut" in node:
            node["warnings_cut"] = any(is_cut(f"{here}{name}") for name in _WARNING_LISTS)
        for k in [k for k in node if f"{k}_count" in node or f"{k}_truncated" in node]:
            if is_cut(f"{here}{k}"):
                node[f"{k}_truncated"] = True
        for k, value in node.items():
            _set_flags(value, f"{here}{k}", cut)
    elif isinstance(node, list):
        for item in node:
            _set_flags(item, f"{path}[]", cut)


def _shrink(node: Any, cap: int, rows: Collection[str] = (), row_cap: int | None = None) -> Any:
    """``node`` with every list, large map and long text cut to ``cap``. A list under a key of ``rows`` keeps every item, and
    what an item holds is cut to ``row_cap`` (``cap`` when not given)."""
    if isinstance(node, str):
        keep = _TEXT if cap > 1 else _TEXT // 10
        return node[:keep]
    if isinstance(node, (list, tuple)):
        return [_shrink(item, cap, rows, row_cap) for item in node[:cap]]
    if isinstance(node, dict):
        keys = list(node)
        if len(keys) > max(cap, _MAP_KEYS):
            keys = keys[:cap]
        inner = cap if row_cap is None else row_cap
        return {k: node[k] if k in NEVER_CUT else [_shrink(item, inner, rows) for item in node[k]] if k in rows
                else _shrink(node[k], cap, rows, row_cap) for k in keys}
    return node


def _lost(before: Any, after: Any) -> tuple[int, int] | None:
    """``(shown, total)`` when ``after`` holds less of the list, map or text ``before`` itself, else None."""
    if isinstance(before, (list, tuple, str)) and len(after) < len(before):
        return len(after), len(before)
    if isinstance(before, dict) and len(before) > _MAP_KEYS and len(after) < len(before):
        return len(after), len(before)
    return None


def _mark_cuts(before: Any, after: Any) -> None:
    """Puts ``CUT_KEY`` first in every section of ``after`` that holds less than ``before``, and takes its claims of
    completeness out. Read from the two, so no section needs a list of its keys."""
    if isinstance(after, list):
        for there, here in zip(before, after, strict=False):
            _mark_cuts(there, here)
    if not isinstance(after, dict) or not isinstance(before, dict):
        return
    cut: dict[str, dict[str, int]] = {}
    for key, there in before.items():
        if key not in after:
            # a large map's dropped keys are said once, by the section that holds the map (_lost)
            if len(before) <= _MAP_KEYS and isinstance(there, (list, tuple, dict, str)) and there:
                cut[str(key)] = {"shown": 0, "total": len(there)}
            continue
        here = after[key]
        if lost := _lost(there, here):
            cut[str(key)] = {"shown": lost[0], "total": lost[1]}
        if isinstance(there, (list, tuple)):  # lists straight inside a list have no section of their own
            inner = [(len(b), len(a)) for a, b in zip(there, here, strict=False) if isinstance(a, (list, str))]
            if any(shown < total for shown, total in inner):
                cut[f"{key}[]"] = {"shown": sum(s for s, _ in inner), "total": sum(t for _, t in inner)}
        _mark_cuts(there, here)
    if not cut:
        return
    for claim in _COMPLETENESS:
        after.pop(claim, None)
    rest = dict(after)
    after.clear()
    after.update({CUT_KEY: {"cut": cut, "note": CUT_NOTE}, **rest})


def _mark_rows(complete: Any, body: Any, rows: Collection[str], where: str | None) -> None:
    """Every row of a list of ``rows`` that shows fewer places (or unproven items) than ``complete`` says how many are left
    out and where they stand: ``where``, and without a file the tool of the row. Every row is in ``body``, in its place."""
    if not isinstance(complete, dict) or not isinstance(body, dict):
        return
    for key, there in complete.items():
        if key not in body:
            continue
        if key not in rows:
            _mark_rows(there, body[key], rows, where)
            continue
        for full, row in zip(there, body[key], strict=True):
            for name in ("places", "unproven"):
                if f"{name}_count" in row or not (left := len(full.get(name, [])) - len(row.get(name, []))):
                    continue
                if not row.get(name):
                    row.pop(name, None)  # an empty list would read as "none"
                row[f"{name}_left_out"] = left
                row[f"{name}_in"] = where or row.get("tool")
            # said by the two keys above, so the section's note on the cut would only cost room
            if set(row.get(CUT_KEY, {}).get("cut", {"": 0})) <= {"places", "unproven"}:
                del row[CUT_KEY]


def _skeleton(node: Any, keep: Collection[str]) -> Any:
    """Only the parts that are never cut, at whatever depth they stand; None where there is none."""
    if not isinstance(node, dict):
        return None
    out = {k: v if k in keep else _skeleton(v, keep) for k, v in node.items()}
    return {k: v for k, v in out.items() if k in keep or v} or None


def _ordered(answer: dict) -> dict:
    return {**{k: answer[k] for k in _FIRST if k in answer}, **{k: v for k, v in answer.items() if k not in _FIRST}}


def limited(complete: dict, view: dict | None = None, *, project: Path, detail: bool = False, keep: Collection[str] = (),
            reserve: int = 0, rows: Collection[str] = (), retry: str = "call again with detail=true for every item") -> dict:
    """The answer of a tool, within ``ANSWER_LIMIT`` (issue 792): the last step, after every field is in ``complete``.
    ``complete`` holds every item, ``view`` is the default answer made from it (itself when not given). ``detail=True``
    gives ``complete`` when it fits. Whenever the answer does not hold all of ``complete``, that goes to a file outside
    ``project``, and the answer carries ``truncated`` (compared here, ``differences``) and ``full_lists``. A file that
    cannot be written is said; with ``detail=True`` the complete answer is then returned uncut. The keys of ``NEVER_CUT``
    and ``keep`` are never cut: when they alone are over the limit, ``full_lists.over_size_limit`` says so. ``reserve``: the
    characters of the fields that are added to the answer after this step. ``rows``: keys of lists with one short row per
    thing that was looked at; no row is cut, only what a row holds, and that before another list is cut further. A row says
    what it does not show (``_mark_rows``)."""
    limit = ANSWER_LIMIT - reserve
    if detail and size(complete) <= limit:
        return _ordered(complete)
    view = complete if view is None else view
    if not detail and size(view) <= limit and not differences(complete, view):
        return _ordered(view)
    path, error = _write_complete(complete, project)
    if path is None and detail:
        return _ordered({**complete, "full_lists": {"error": f"the answer is over {ANSWER_LIMIT} characters and there is no file "
                                                              f"for it ({error}): nothing is cut here"}})
    if path is None:
        full_lists: dict[str, Any] = {"error": f"the complete lists could not be written to a file ({error}); {retry}"}
    else:
        full_lists = {"path": path, "holds": "the complete answer, every list in full"}
    if detail:
        full_lists["why"] = f"detail=true is over {ANSWER_LIMIT} characters, so this is the short answer"

    def assemble(body: dict) -> dict:
        body = copy.deepcopy(body)
        _mark_cuts(view, body)
        _mark_rows(complete, body, rows, "full_lists.path" if path else None)
        truncated = differences(complete, body)
        _set_flags(body, "", truncated)
        return _ordered({**body, "truncated": truncated, "full_lists": full_lists})

    protected = NEVER_CUT | frozenset(keep)
    out = assemble(view)
    for cap in (*((sys.maxsize,) if rows else ()), *_CAPS):  # with rows, first: their places only, no list cut
        if size(out) <= limit:
            return out
        out = assemble({k: v if k in protected else _shrink(v, cap, rows) for k, v in view.items()})
        if rows and size(out) > limit:  # what the rows hold goes first: the other lists stay as long as they can
            out = assemble({k: v if k in protected else _shrink(v, cap, rows, 0) for k, v in view.items()})
    if size(out) <= limit:
        return out
    out = assemble(_skeleton(view, protected) or {})
    if size(out) > limit:
        full_lists["over_size_limit"] = f"the parts that are never cut are alone over {ANSWER_LIMIT} characters"
    return out
