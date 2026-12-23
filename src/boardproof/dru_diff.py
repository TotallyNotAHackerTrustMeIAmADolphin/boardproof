"""compare_custom_rules: rule-by-rule diff of two states of a .kicad_dru (GitHub issue 357).

Reads both states with the project's rules-file reader (``dru.parse``, the rule model ``board_rules`` and
``report_clearance_coverage`` use). Fail closed: every change that could let DRC accept what it refused
before is ``loosened`` (a lower min, a higher or dropped max, a dropped min, a removed or added rule or
constraint, a changed condition, layer or severity, a reorder, since the last matching rule wins, and any
change the model does not read). Only a raised min, a lowered max, a newly set min or max and an opt
change are not loosened. The (version N) line is not compared. An unparsed state is incomplete, never none_found (P9).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from boardproof import dru

LISTED = 50
_REV = re.compile(r"^[A-Za-z0-9._/~^@{}-]+$")


def _residual(rule: dru.Rule) -> str:
    """The rule's text without what the model reads (condition, layer, severity, parsed min/opt/max):
    a difference here is a change the structured diff cannot see."""
    node = dru.tokenize(rule.text)[0]
    keep: list[Any] = list(node[:2])
    for part in node[2:]:
        head = dru.atom(part[0]) if isinstance(part, list) and part else None
        if head in ("condition", "layer", "severity") and len(part) == 2:
            continue
        if head == "constraint" and len(part) > 1:
            kept = list(part[:2])
            for item in part[2:]:
                one = dru._constraint(["constraint", part[1], item])
                read = one is not None and any(v is not None for v in (one.min_mm, one.max_mm, one.opt_mm))
                if not read:
                    kept.append(item)
            keep.append(kept)
            continue
        keep.append(part)
    return dru.render(keep)


def _keyed(rules: list[dru.Rule]) -> dict[tuple[str, int], dru.Rule]:
    seen: dict[str, int] = {}
    out = {}
    for rule in rules:
        n = seen.get(rule.name, 0)
        seen[rule.name] = n + 1
        out[(rule.name, n)] = rule
    return out


def _constraints(rule: dru.Rule) -> dict[tuple[str, int], dru.Constraint]:
    seen: dict[str, int] = {}
    out = {}
    for c in rule.constraints:
        n = seen.get(c.kind, 0)
        seen[c.kind] = n + 1
        out[(c.kind, n)] = c
    return out


def _values(c: dru.Constraint | None) -> dict | None:
    return None if c is None else {"min_mm": c.min_mm, "opt_mm": c.opt_mm, "max_mm": c.max_mm}


def _value_loosened(old: dru.Constraint, new: dru.Constraint) -> bool:
    if old.min_mm is not None and (new.min_mm is None or new.min_mm < old.min_mm):
        return True
    return old.max_mm is not None and (new.max_mm is None or new.max_mm > old.max_mm)


def _change(rule: str, change: str, loosened: bool, constraint: str | None = None, old: Any = None, new: Any = None) -> dict:
    return {"rule": rule, "constraint": constraint, "change": change, "old": old, "new": new, "loosened": loosened}


def _rule_changes(name: str, old: dru.Rule, new: dru.Rule) -> list[dict]:
    out = []
    for field in ("condition", "layer", "severity"):
        if getattr(old, field) != getattr(new, field):
            out.append(_change(name, f"{field}_changed", True, None, getattr(old, field), getattr(new, field)))
    oc, nc = _constraints(old), _constraints(new)
    for key in [*oc, *(k for k in nc if k not in oc)]:
        a, b = oc.get(key), nc.get(key)
        if a is None:
            out.append(_change(name, "constraint_added", True, key[0], None, _values(b)))
        elif b is None:
            out.append(_change(name, "constraint_removed", True, key[0], _values(a), None))
        elif _values(a) != _values(b):
            out.append(_change(name, "value_changed", _value_loosened(a, b), key[0], _values(a), _values(b)))
    if _residual(old) != _residual(new):
        out.append(_change(name, "rule_text_changed", True, None, old.text, new.text))
    return out


def diff_rules(old_text: str | None, new_text: str | None, *, detail: bool = False) -> dict:
    """Diff two .kicad_dru texts (None: no file). Pure; reads no file."""
    reasons: list[str] = []
    parsed = []
    for label, text in (("old", old_text), ("new", new_text)):
        if text is None:
            parsed.append([])
            continue
        rules, _version, problems = dru.parse(text)
        reasons.extend(f"{label} state not fully read: {p}" for p in problems)
        parsed.append(rules)
    old, new = _keyed(parsed[0]), _keyed(parsed[1])
    changes: list[dict] = []
    for key, rule in old.items():
        if key not in new:
            changes.append(_change(key[0], "rule_removed", True, old=rule.text))
        else:
            changes.extend(_rule_changes(key[0], rule, new[key]))
    changes.extend(_change(k[0], "rule_added", True, new=r.text) for k, r in new.items() if k not in old)
    old_order = [k for k in old if k in new]
    new_order = [k for k in new if k in old]
    changes.extend(
        _change(k[0], "order_changed", True, old=old_order.index(k), new=new_order.index(k))
        for k in old_order
        if old_order.index(k) != new_order.index(k)
    )
    changes.sort(key=lambda c: not c["loosened"])  # loosened first, stable otherwise
    loosened = [c for c in changes if c["loosened"]]
    status = "incomplete" if reasons else ("findings" if changes else "none_found")
    out: dict[str, Any] = {
        "status": status,
        "summary": {
            "changes": len(changes),
            "loosened": len(loosened),
            "rules_old": len(old),
            "rules_new": len(new),
            "coverage_complete": not reasons,
        },
        "loosened_rules": sorted({c["rule"] for c in loosened}),
        "incomplete_reasons": reasons,
        "changes": changes if detail else changes[:LISTED],
    }
    if not detail and len(changes) > LISTED:
        out["changes_truncated"] = True
    return out


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _git_text(path: Path, revision: str) -> tuple[str | None, str, str | None]:
    """``(text, source, problem)`` of ``path`` at ``revision``; problem is a refusal when it starts with 'refused:'."""
    top = subprocess.run(
        ["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True,
        encoding="utf-8", errors="surrogateescape", timeout=60,  # git writes UTF-8; a path is kept byte for byte
    )
    if top.returncode != 0:
        return None, "", "refused: the file is not inside a git repository"
    root = Path(top.stdout.strip()).resolve()
    try:
        rel = path.resolve().relative_to(root).as_posix()
    except ValueError:
        return None, "", "refused: the file lies outside the repository"
    source = f"{revision}:{rel}"
    shown = subprocess.run(["git", "show", source], cwd=root, capture_output=True, timeout=60)
    if shown.returncode != 0:
        first = (shown.stderr.decode("utf-8", "replace").strip().splitlines() or ["no output"])[0]
        return None, source, f"git show {source} failed: {first}"
    return shown.stdout.decode("utf-8"), source, None


def _against_baseline(path: Path, baseline_path: str, detail: bool) -> dict:
    """Issue 481: the board's project files now against what pin_rule_baseline pinned. The .kicad_dru
    may be absent (removed since pinning is a change to report); the board file proves the path."""
    from boardproof import rule_loosening, verify_board

    board = path.with_suffix(".kicad_pcb")
    if path.suffix != ".kicad_dru":
        return _error(f"not a .kicad_dru path: {path}")
    sources = {"old_source": baseline_path, "new_source": str(path)}
    baseline, problem = verify_board.load_baseline_file(baseline_path)
    if baseline is None:
        return {**rule_loosening.not_compared(problem), **sources}
    try:
        verify_board._require_board(board)
        current = verify_board._current_rules(board, [])
        result = rule_loosening.diff(
            baseline, current, verify_board._dru_raw(board), board_text=verify_board._board_text(board),
            current_variables=verify_board._text_variables(board),
            compare_ignored=False, detail=detail
        )
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        why = f"the current rules could not be read ({type(exc).__name__}: {exc})"
        return {**rule_loosening.not_compared(why), **sources}
    return {**result, **sources}


def compare_custom_rules(
    dru_path: str,
    other_dru_path: str | None = None,
    git_revision: str | None = None,
    detail: bool = False,
    baseline_path: str | None = None,
) -> dict:
    """The current ``dru_path`` (new) against ``other_dru_path``, ``dru_path`` at ``git_revision`` or a
    pinned baseline (old)."""
    if sum(v is not None for v in (other_dru_path, git_revision, baseline_path)) != 1:
        return _error("pass exactly one of other_dru_path, git_revision and baseline_path")
    path = Path(dru_path)
    if baseline_path is not None:
        return _against_baseline(path, baseline_path, detail)
    if path.suffix != ".kicad_dru" or not path.is_file():
        return _error(f"not a .kicad_dru file: {dru_path}")
    new_text = path.read_text(encoding="utf-8")
    if other_dru_path is not None:
        other = Path(other_dru_path)
        if not other.is_file():
            return _error(f"file not found: {other_dru_path}")
        result = diff_rules(other.read_text(encoding="utf-8"), new_text, detail=detail)
        return {**result, "old_source": str(other), "new_source": str(path)}
    if not _REV.match(git_revision) or git_revision.startswith(("-", "^")) or ".." in git_revision:
        return _error("git_revision must be one revision name (letters, digits and . _ / ~ ^ @ { } -), not an option or a range")
    try:
        old_text, source, problem = _git_text(path, git_revision)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        old_text, source, problem = None, "", f"git could not be run: {type(exc).__name__}"
    if problem and problem.startswith("refused:"):
        return _error(problem.removeprefix("refused: "))
    if problem:
        return {
            "status": "incomplete",
            "summary": {"changes": 0, "loosened": 0, "coverage_complete": False},
            "loosened_rules": [],
            "incomplete_reasons": [problem],
            "changes": [],
            "old_source": source,
            "new_source": str(path),
        }
    return {**diff_rules(old_text, new_text, detail=detail), "old_source": source, "new_source": str(path)}
