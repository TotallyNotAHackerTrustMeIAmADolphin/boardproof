"""compare_custom_rules: rule-by-rule diff of two states of a .kicad_dru (GitHub issue 357).

Reads both states with the project's rules-file reader (``dru.parse``, the rule model ``board_rules`` and
``report_clearance_coverage`` use). Each change has ``loosened`` (issue 571): True when its own values prove that the
rule refuses less where it applies and its check is reported (a lower min, a higher max of a kind whose max KiCad was seen to check, a lower severity), False
when they prove that it does not (no lower min and no higher max, a raised severity, an opt change), None when the
direction is not known. A rule REPLACES the class clearance and the board minimum, and the last matching rule wins,
so a removed, added or reordered rule and a changed condition or layer can go either way (one added rule cannot, the
managed test point rule: ``testpoint_rule.only_adds``); so can a min that was
dropped or newly set, because a rule without one leaves the class clearance in force (measured, kicad-cli 10.0.9).
None too: a severity set on a rule that had none (the project's may be the same), a value of a rule that is ignored
before and after, every change of a rule that also
changed in a way with no known or an opposite direction, any change while a state is not fully read, and of a rule
whose name occurs more than once. The (version N) line is not compared. An unparsed state is incomplete, never
none_found (P9).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from boardproof import dru, programs, testpoint_rule

LISTED = 50
# Constraint kinds where a higher min (a lower max) refuses more.
MIN_STRICTER = frozenset(dru.PHYSICAL_KINDS) | frozenset(
    "clearance creepage hole_clearance hole_to_hole edge_clearance courtyard_clearance silk_clearance "
    "track_width annular_width via_diameter hole_size text_height "
    "text_thickness thermal_relief_gap thermal_spoke_width connection_width diff_pair_gap".split()
)
MAX_STRICTER = MIN_STRICTER | {"length", "skew", "diff_pair_uncoupled"}
_MAX_CHECKED = frozenset("track_width hole_size annular_width length skew text_height text_thickness".split())  # measured
_FILL_ONLY = frozenset(("thermal_relief_gap", "thermal_spoke_width"))  # they shape the fill: no DRC finding to loosen
_SEVERITY_RANK = {"ignore": 0, "warning": 1, "error": 2}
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


def _value_loosened(old: dru.Constraint, new: dru.Constraint) -> bool | None:
    kind = old.kind
    if old.unread or new.unread or kind not in MAX_STRICTER or kind in _FILL_ONLY:
        return None
    if (old.min_mm is None) != (new.min_mm is None) or (old.max_mm is None) != (new.max_mm is None):
        return None
    lower = old.min_mm is not None and new.min_mm < old.min_mm
    higher = old.max_mm is not None and new.max_mm > old.max_mm
    if not lower and not higher:
        return False
    tighter = (old.min_mm is not None and new.min_mm > old.min_mm) or (old.max_mm is not None and new.max_mm < old.max_mm)
    proven = (lower and (kind in MIN_STRICTER or kind == "length")) or (higher and kind in _MAX_CHECKED)
    return True if proven and not tighter else None


def _severity_loosened(old: str | None, new: str | None) -> bool | None:
    before, after = _SEVERITY_RANK.get(old or ""), _SEVERITY_RANK.get(new or "")
    return None if before is None or after is None else after < before


def _settle(changes: list[dict]) -> None:
    """Changes of one rule are judged together: one of unknown direction, or a severity that moved against a value,
    leaves none of them proven."""
    seen = {c["loosened"] for c in changes}
    severity = any(c["change"] == "severity_changed" for c in changes)
    if None in seen or (severity and len(seen) > 1):
        for change in changes:
            change["loosened"] = None


def _change(rule: str, change: str, loosened: bool | None, constraint: str | None = None, old: Any = None, new: Any = None) -> dict:
    return {"rule": rule, "constraint": constraint, "change": change, "old": old, "new": new, "loosened": loosened}


def _rule_changes(name: str, old: dru.Rule, new: dru.Rule) -> list[dict]:
    out = []
    for field in ("condition", "layer", "severity"):
        if getattr(old, field) != getattr(new, field):
            loosened = _severity_loosened(old.severity, new.severity) if field == "severity" else None
            out.append(_change(name, f"{field}_changed", loosened, None, getattr(old, field), getattr(new, field)))
    oc, nc = _constraints(old), _constraints(new)
    for key in [*oc, *(k for k in nc if k not in oc)]:
        a, b = oc.get(key), nc.get(key)
        if a is None:
            out.append(_change(name, "constraint_added", None, key[0], None, _values(b)))
        elif b is None:
            out.append(_change(name, "constraint_removed", None, key[0], _values(a), None))
        elif _values(a) != _values(b):
            muted = old.severity == new.severity == "ignore"  # the rule reports nothing in either state
            out.append(_change(name, "value_changed", None if muted else _value_loosened(a, b), key[0], _values(a), _values(b)))
    if _residual(old) != _residual(new):
        out.append(_change(name, "rule_text_changed", None, None, old.text, new.text))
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
            changes.append(_change(key[0], "rule_removed", None, old=rule.text))
        else:
            changes.extend(_rule_changes(key[0], rule, new[key]))
    adds = False if testpoint_rule.only_adds(old_text, new_text) else None  # then the managed rule is the only one added
    changes.extend(_change(k[0], "rule_added", adds, new=r.text) for k, r in new.items() if k not in old)
    old_order = [k for k in old if k in new]
    new_order = [k for k in new if k in old]
    changes.extend(
        _change(k[0], "order_changed", None, old=old_order.index(k), new=new_order.index(k))
        for k in old_order
        if old_order.index(k) != new_order.index(k)
    )
    for name in {c["rule"] for c in changes}:
        _settle([c for c in changes if c["rule"] == name])
    twice = {name for name, n in (*old, *new) if n}  # which of them changed is not known
    for change in changes:
        if reasons or change["rule"] in twice:
            change["loosened"] = None
    changes.sort(key=lambda c: (True, None, False).index(c["loosened"]))  # loosened first, then unknown, stable otherwise
    loosened = [c for c in changes if c["loosened"]]
    unknown = [c for c in changes if c["loosened"] is None]
    status = "incomplete" if reasons else ("findings" if changes else "none_found")
    out: dict[str, Any] = {
        "status": status,
        "summary": {
            "changes": len(changes),
            "loosened": len(loosened),
            "direction_unknown": len(unknown),
            "rules_old": len(old),
            "rules_new": len(new),
            "coverage_complete": not reasons,
        },
        "loosened_rules": sorted({c["rule"] for c in loosened}),
        "direction_unknown_rules": sorted({c["rule"] for c in unknown}),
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
        programs.git_argv(path.parent, "rev-parse", "--show-toplevel"), capture_output=True, env=programs.git_env(),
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
    shown = subprocess.run(programs.git_argv(root, "show", "--no-textconv", "--no-ext-diff", source), capture_output=True, timeout=60, env=programs.git_env())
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
    new_text = path.read_bytes().decode("utf-8")  # as KiCad gets it: a lone CR ends no comment
    if other_dru_path is not None:
        other = Path(other_dru_path)
        if not other.is_file():
            return _error(f"file not found: {other_dru_path}")
        result = diff_rules(other.read_bytes().decode("utf-8"), new_text, detail=detail)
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
            "summary": {"changes": 0, "loosened": 0, "direction_unknown": 0, "coverage_complete": False},
            "loosened_rules": [],
            "direction_unknown_rules": [],
            "incomplete_reasons": [problem],
            "changes": [],
            "old_source": source,
            "new_source": str(path),
        }
    return {**diff_rules(old_text, new_text, detail=detail), "old_source": source, "new_source": str(path)}
