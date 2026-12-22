"""Every clearance or creepage loosening since pin_rule_baseline, with before and after (issue 481).

A field case: a .kicad_dru change dropped a mains clearance from 8 to 2.5 mm and DRC stayed clean,
because the rule itself was looser. This module compares the pinned keys of a baseline with the same
keys read now. It does NOT guess which nets are mains or isolation nets: every loosening is listed,
whatever nets it touches (a wrong guess would drop the one that matters).

Fail closed: ``loosened`` is a change that is looser by the values themselves; ``unproven`` is every
change whose direction cannot be proven (possibly loosened). ``none_found`` means only that nothing
of either kind was found in what is compared; ``NOT_COMPARED`` says what is not.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from typing import Any

from boardproof import dru, dru_diff

LISTED = 50

SCOPE = (
    "every loosening of the pinned rule settings, on all nets: boardproof does not identify mains or "
    "isolation nets. loosened: looser by the values themselves. unproven: changed, and it cannot be "
    "proven that it did not loosen (possibly loosened). Listed only: it never changes a verdict."
)
NOT_COMPARED = (
    "local clearance overrides stored in the board file on pads, footprints and zones",
    "other settings stored in the board file (zone settings, board setup) and the geometry creepage is "
    "measured over (board outline, slots)",
    "net names on the board or schematic: a renamed net can stop matching a netclass assignment, pattern "
    "or rule condition",
    "netclass membership given by schematic directive labels, and group, component class or footprint "
    "properties a rule condition reads",
    "tuning profile contents (they can set a smaller differential pair gap)",
    "netclass track widths, via sizes and other values that are not clearances, and board minimums other "
    "than clearances",
    "not reported as changes of the .kicad_dru: whole comment lines, spaces and tabs between tokens, and LF "
    "against CRLF line ends",
)

# .kicad_pro board.design_settings.rules (KiCad 10.0.7 board_design_settings.cpp).
_LOWER_LOOSENS = frozenset({
    "min_clearance", "min_copper_edge_clearance", "min_hole_clearance", "min_hole_to_hole",
    "min_silk_clearance", "solder_mask_to_copper_clearance",
})
# min_groove_width changes the measured creepage and its direction is not measured (read from KiCad 10.0.7
# source only): any change is unproven.
_DIRECTION_UNKNOWN = frozenset({"min_groove_width"})
_NOT_CLEARANCE = frozenset({
    "allow_blind_buried_vias", "allow_microvias", "max_error", "min_connection", "min_microvia_diameter",
    "min_microvia_drill", "min_resolved_spokes", "min_text_height", "min_text_thickness",
    "min_through_hole_diameter", "min_track_width", "min_via_annular_width", "min_via_diameter",
    "solder_mask_clearance", "solder_mask_min_width", "solder_paste_clearance", "solder_paste_margin_ratio",
    "use_height_for_length_calcs",
})
# Netclass keys: a lower value loosens. KiCad's DRC lets a pair's gap undercut the class clearance.
_CLASS_CLEARANCES = ("clearance", "diff_pair_gap")
_CLASS_NOT_CLEARANCE = frozenset({
    "bus_width", "diff_pair_via_gap", "diff_pair_width", "line_style", "microvia_diameter", "microvia_drill",
    "name", "track_width", "via_diameter", "via_drill", "wire_width",
})
_SEVERITY_RANK = {"ignore": 0, "warning": 1, "error": 2}

# .kicad_dru constraint kinds where a higher min (a lower max) refuses more. A change of the rules file is
# silent only when it is on this list's terms (_tightens); everything else is at least unproven.
_MIN_STRICTER = frozenset(
    "clearance creepage hole_clearance hole_to_hole edge_clearance courtyard_clearance silk_clearance "
    "physical_clearance physical_hole_clearance track_width annular_width via_diameter hole_size text_height "
    "text_thickness thermal_relief_gap thermal_spoke_width connection_width diff_pair_gap".split()
)
_MAX_STRICTER = _MIN_STRICTER | {"length", "skew", "diff_pair_uncoupled"}
# The only spelling of a length whose reading is taken as proven (KiCad drops the whole file for some others).
_STRICT_LENGTH = re.compile(r"([0-9]+(?:\.[0-9]+)?)(mm|mil|in)")
_UNIT_MM = {"mm": 1.0, "mil": 0.0254, "in": 25.4}
_MAX_LENGTH_MM = 1000.0  # KiCad holds lengths as 32-bit nanometres
# One token and the blanks before it. A string starts and ends at a blank, a parenthesis or the line's end.
_TOKEN = re.compile(r'''[ \t]*(?:([()])|("[^"]*"|[^ \t()"]+)(?=[ \t()]|$))''')


def _entry(area: str, subject: str, setting: str | None, before: Any, after: Any, loosened: bool) -> dict:
    return {
        "area": area,
        "subject": subject,
        "setting": setting,
        "before": before,
        "after": after,
        "assessment": "loosened" if loosened else "unproven",
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _numeric(area: str, subject: str, setting: str, before: Any, after: Any) -> list[dict]:
    """[] only when the change is proven not looser: both values are read and it went the strict way."""
    if before == after:
        return []
    old, new = _number(before), _number(after)
    if old is None or new is None:
        return [_entry(area, subject, setting, before, after, False)]
    return [_entry(area, subject, setting, before, after, True)] if new < old else []


def _constraints(before: dict, after: dict) -> list[dict]:
    out: list[dict] = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if old == new or key in _NOT_CLEARANCE:
            continue
        if key in _LOWER_LOOSENS:
            out += _numeric("board_minimum", "board", key, old, new)
        else:  # unknown keys and _DIRECTION_UNKNOWN
            out.append(_entry("board_minimum", "board", key, old, new, False))
    return out


def _by_name(classes: Any) -> tuple[dict[str, dict], bool]:
    """``(name -> class, sound)``; not sound when an entry has no name or a name repeats."""
    if classes is None:
        return {}, True
    out: dict[str, dict] = {}
    sound = isinstance(classes, list)
    for item in classes if sound else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] in out:
            sound = False
            continue
        out[item["name"]] = item
    return out, sound


def _class_values(item: dict) -> dict:
    return {key: item.get(key) for key in _CLASS_CLEARANCES}


def _classes(before: Any, after: Any) -> list[dict]:
    old, old_ok = _by_name(before)
    new, new_ok = _by_name(after)
    out: list[dict] = []
    if before != after and not (old_ok and new_ok):
        out.append(_entry("netclass", "net_settings.classes", None, before, after, False))
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name), new.get(name)
        if a is None:
            out.append(_entry("netclass", name, "class_added", None, _class_values(b), False))
            continue
        if b is None:
            out.append(_entry("netclass", name, "class_removed", _class_values(a), None, False))
            continue
        for key in sorted(set(a) | set(b)):
            if _present(a.get(key)) == _present(b.get(key)) or key in _CLASS_NOT_CLEARANCE:
                continue
            if key in _CLASS_CLEARANCES:
                out += _numeric("netclass", name, key, a.get(key), b.get(key))
            else:  # priority decides which class wins; tuning_profile and unknown keys are not modelled
                out.append(_entry("netclass", name, key, a.get(key), b.get(key), False))
    return out


def _membership(names: Any, classes: dict[str, dict]) -> Any:
    """The netclasses an assignment or pattern names, each with its pinned or current clearance."""
    if names is None:
        return None
    listed = names if isinstance(names, list) else [names]
    return [
        {"netclass": n, "clearance": classes.get(n, {}).get("clearance") if isinstance(n, str) else None}
        for n in listed
    ]


def _assignments(before: Any, after: Any, old_classes: dict, new_classes: dict) -> list[dict]:
    """A net that changes class is unproven: its effective class also depends on patterns and priority."""
    before, after = before or {}, after or {}
    if before == after:
        return []
    if not isinstance(before, dict) or not isinstance(after, dict):
        return [_entry("class_assignment", "netclass_assignments", None, before, after, False)]
    return [
        _entry(
            "class_assignment", net, "netclass_assignments",
            _membership(before.get(net), old_classes), _membership(after.get(net), new_classes), False,
        )
        for net in sorted(set(before) | set(after))
        if before.get(net) != after.get(net)
    ]


def _patterns(before: Any, after: Any, old_classes: dict, new_classes: dict) -> list[dict]:
    before, after = before or [], after or []
    if before == after:
        return []
    sound = all(
        isinstance(side, list) and all(isinstance(p, dict) and isinstance(p.get("pattern"), str) for p in side)
        for side in (before, after)
    )
    if not sound:
        return [_entry("class_pattern", "netclass_patterns", None, before, after, False)]
    out = []
    for pattern in sorted({p["pattern"] for p in [*before, *after]}):
        a = [p.get("netclass") for p in before if p["pattern"] == pattern]
        b = [p.get("netclass") for p in after if p["pattern"] == pattern]
        if a != b:
            out.append(_entry(
                "class_pattern", pattern, "netclass_patterns",
                _membership(a or None, old_classes), _membership(b or None, new_classes), False,
            ))
    if not out:
        out.append(_entry("class_pattern", "netclass_patterns", "order", before, after, False))
    return out


def _net_settings(before: dict, after: dict) -> list[dict]:
    old_classes, new_classes = _by_name(before.get("classes"))[0], _by_name(after.get("classes"))[0]
    out = _classes(before.get("classes"), after.get("classes"))
    out += _assignments(before.get("netclass_assignments"), after.get("netclass_assignments"), old_classes, new_classes)
    out += _patterns(before.get("netclass_patterns"), after.get("netclass_patterns"), old_classes, new_classes)
    modelled = {"classes", "netclass_assignments", "netclass_patterns", "meta", "net_colors"}
    out += [
        _entry("net_settings", key, None, before.get(key), after.get(key), False)
        for key in sorted((set(before) | set(after)) - modelled)
        if _present(before.get(key)) != _present(after.get(key))
    ]
    return out


def _present(value: Any) -> Any:
    """An empty section says what an absent one says (KiCad 10 adds empty ones when it saves)."""
    return None if value in ("", [], {}) else value


def _severities(before: dict, after: dict) -> list[dict]:
    out = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        # "error" is the strictest, and an "ignore" that was removed cannot have become looser.
        if old == new or new == "error" or (new is None and old == "ignore"):
            continue
        a, b = _SEVERITY_RANK.get(str(old)), _SEVERITY_RANK.get(str(new))
        if a is not None and b is not None and b > a:
            continue
        out.append(_entry("severity", key, "rule_severities", old, new, a is not None and b is not None))
    return out


def _marker(exclusion: Any) -> Any:
    """The marker of a DRC exclusion without its comment. KiCad writes ``[marker, comment]`` (10.0.7
    board_design_settings.cpp), which verify_board pins as that list's ``str``."""
    if isinstance(exclusion, str) and exclusion.startswith("["):
        try:
            parsed = ast.literal_eval(exclusion)
        except (ValueError, SyntaxError):
            return exclusion
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], str):
            return parsed[0]
    return exclusion


def _added(area: str, setting: str, before: list, after: list) -> list[dict]:
    """A new waiver (DRC exclusion, ignored check) loosens; a removed one does not."""
    known = [_marker(item) for item in before]
    return [_entry(area, str(item), setting, None, item, True) for item in after if _marker(item) not in known]


# Keys a pin stores beside the verdict's: not compared by verify_board, covered by their own digest.
STORED_RAW = ("dru_raw", "text_variables")


def raw_digest(snapshot: dict) -> str:
    """sha256 over the STORED_RAW keys of a pin, line breaks included."""
    stored = {key: snapshot[key] for key in STORED_RAW if key in snapshot}
    return hashlib.sha256(json.dumps(stored, sort_keys=True).encode("utf-8")).hexdigest()


def _trusted(baseline: dict) -> dict:
    """``baseline`` without the STORED_RAW keys unless their digest matches: they then read as not pinned."""
    if baseline.get("raw_digest") == raw_digest(baseline):
        return baseline
    return {key: value for key, value in baseline.items() if key not in STORED_RAW}


def _uses_variable(text: str | None) -> bool:
    """KiCad expands ``${..}`` (and evaluates ``@{..}``) before it reads a rules file (10.0.7
    drc_engine.cpp loadRules), comment lines included."""
    return text is not None and ("${" in text or "@{" in text)


def _variables(baseline: dict, current: dict, current_variables: Any) -> list[dict]:
    """A project value that names a variable says nothing fixed unless the variables are pinned and equal."""
    keys = ("constraints", "net_settings", "rule_severities", "drc_exclusions")
    if not _uses_variable(json.dumps([[side.get(key) for key in keys] for side in (baseline, current)])):
        return []
    pinned = baseline.get("text_variables")
    if pinned is not None and pinned == current_variables:
        return []
    return [_entry("text_variables", "a project setting uses a text variable", "text_variables",
                   pinned, current_variables, False)]


def _dru_sha(text: str | None) -> str | None:
    """The digest ``verify_board._current_rules`` records for a .kicad_dru text."""
    if text is None:
        return None
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode("utf-8")).hexdigest()


def _lex(raw: str) -> list[str] | None:
    """The tokens of a .kicad_dru as KiCad's lexer splits it (10.0.7 dsnlexer.cpp), line ends kept as
    ``"\n"``, whole comment lines left out; None for anything this small reader does not cover: a
    backslash, a lone CR, any other control or unusual blank character, a ``#`` after other text, a quote
    that is not a whole string on its line."""
    text = raw.replace("\r\n", "\n")
    if "\\" in text or any(c not in "\t\n" and not c.isprintable() for c in text):
        return None
    tokens: list[str] = []
    for line in text.split("\n"):
        body = line.strip(" \t")
        if body.startswith("#"):
            continue
        position = 0
        while position < len(body):
            match = _TOKEN.match(body, position)
            if match is None:
                return None
            token = match[1] or match[2]
            if "#" in token and not token.startswith('"'):
                return None
            tokens.append(token)
            position = match.end()
        tokens.append("\n")
    return tokens


def _length_mm(token: str) -> float | None:
    match = _STRICT_LENGTH.fullmatch(token)
    if match is None:
        return None
    value = float(match[1]) * _UNIT_MM[match[2]]
    return value if value <= _MAX_LENGTH_MM else None


def _slots(tokens: list[str]) -> dict[int, tuple[str, str]]:
    """``index -> (field, kind)`` of each value of ``(rule .. (constraint KIND (min|max|opt VALUE)))``."""
    stack: list[list[str]] = []
    found: dict[int, tuple[str, str]] = {}
    for index, token in enumerate(tokens):
        if token == "(":
            stack.append([])
        elif token == ")":
            if stack:
                stack.pop()
        elif token != "\n" and stack:
            stack[-1].append(token)
            if (
                len(stack) == 3 and len(stack[2]) == 2 and stack[2][0] in ("min", "max", "opt")
                and stack[0][:1] == ["rule"] and stack[1][:1] == ["constraint"] and len(stack[1]) == 2
            ):
                found[index] = (stack[2][0], stack[1][1])
    return found


def _silent(old: str, new: str) -> bool:
    """True only for what is named as not loosening: the same text, or the same tokens line by line except
    whole comment lines, blanks between tokens and LF for CRLF, and strictly spelled lengths moved the
    strict way (min up, max down, opt either way) on the listed constraint kinds."""
    if old == new:
        return True
    a, b = _lex(old), _lex(new)
    if a is None or b is None or len(a) != len(b):
        return False
    slots = _slots(a)
    for index, (was_token, now_token) in enumerate(zip(a, b, strict=True)):
        if was_token == now_token:
            continue
        field, kind = slots.get(index, ("", ""))
        was, now = _length_mm(was_token), _length_mm(now_token)
        if was is None or now is None or kind not in _MAX_STRICTER:
            return False
        if field == "min" and (kind not in _MIN_STRICTER or now < was):
            return False
        if field == "max" and now > was:
            return False
    return True


def _reading_proven(raw: str | None) -> bool:
    """Whether dru.parse's values of this file may be called certain: lexed in full, no problem found and
    every length of a listed kind strictly spelled."""
    if raw is None:
        return True  # no file: nothing to misread
    tokens = _lex(raw)
    if _uses_variable(raw) or tokens is None or dru.parse(raw.replace("\r\n", "\n"))[2]:
        return False
    return all(_length_mm(tokens[i]) is not None for i, (_, kind) in _slots(tokens).items() if kind in _MAX_STRICTER)


def _certain(change: dict) -> bool:
    """Looser by the values of a proven reading; a removal is never certain."""
    if change["change"] == "severity_changed":
        return change["new"] == "ignore"
    if change["change"] == "value_changed":
        old, new = change["old"], change["new"]
        return change["constraint"] in _MAX_STRICTER and any(
            old[k] is not None and new[k] is not None and (new[k] < old[k] if k == "min_mm" else new[k] > old[k])
            for k in ("min_mm", "max_mm")
        )
    return False


def _translated(raw: str | None) -> str | None:
    """``raw`` as a universal-newline read gives it (the baseline's ``dru_text``)."""
    return None if raw is None else raw.replace("\r\n", "\n").replace("\r", "\n")


def _custom_rules(baseline: dict, current_raw: str | None) -> list[dict]:
    """Compares the raw TEXTS: the pinned digest collapses line breaks, and a universal-newline read turns a
    lone CR, which KiCad reads as a blank, into one."""
    pinned = baseline.get("dru_sha256")

    def unproven(why: str) -> list[dict]:
        return [_entry("custom_rule", why, ".kicad_dru", None, None, False)]

    raw = baseline.get("dru_raw")
    out = []
    if any(_uses_variable(text) for text in (raw, baseline.get("dru_text"), current_raw) if isinstance(text, str)):
        out = unproven("the .kicad_dru uses a text variable, which KiCad expands before it reads the file")
    if not (isinstance(raw, str) or (raw is None and pinned is None)):
        return out + unproven(
            "the baseline holds no verified raw .kicad_dru text: pass baseline_path (the pin_rule_baseline "
            "file) instead of an inline result; a file made before this text was stored needs a new pin"
        )
    if _dru_sha(raw) != pinned or baseline.get("dru_text", _translated(raw)) != _translated(raw):
        return out + unproven("the baseline's .kicad_dru text does not match its digest")
    if raw == current_raw or (raw is not None and current_raw is not None and _silent(raw, current_raw)):
        return out
    proven = _reading_proven(raw) and _reading_proven(current_raw)
    diff = dru_diff.diff_rules(_translated(raw), _translated(current_raw), detail=True)
    for change in diff["changes"]:
        setting = change["constraint"] or change["change"]
        certain = proven and _certain(change)
        entry = _entry("custom_rule", change["rule"], setting, change["old"], change["new"], certain)
        out.append({**entry, "change": change["change"]})
    for reason in diff["incomplete_reasons"]:
        out += unproven(reason)
    return out or unproven("the .kicad_dru changed and is not proven tightening or neutral")


def _mapping(rules: dict, key: str) -> dict:
    value = rules[key]
    if not isinstance(value, dict):
        raise ValueError(f"{key} is not an object")
    return value


def _sequence(rules: dict, key: str) -> list:
    value = rules[key]
    if not isinstance(value, list):
        raise ValueError(f"{key} is not a list")
    return value


def _area(name: str, compare: Any) -> list[dict]:
    try:
        return compare()
    except Exception as exc:  # noqa: BLE001 - fail closed: an area that cannot be read is possibly loosened
        why = f"could not be compared ({type(exc).__name__}: {exc})"
        return [_entry(name, why, None, None, None, False)]


def not_compared(reason: str) -> dict:
    """The answer when there is nothing to compare: never ``none_found``."""
    return {"status": "not_compared", "reason": reason, "scope": SCOPE, "not_compared": list(NOT_COMPARED)}


def diff(
    baseline: dict,
    current: dict,
    current_dru_raw: str | None,
    *,
    current_variables: Any = None,
    compare_ignored: bool = True,
    detail: bool = False,
) -> dict:
    """``baseline`` (a pin_rule_baseline snapshot) against ``current`` (``verify_board._current_rules``).

    ``current_variables``: the project's text_variables now (None: not read).
    ``compare_ignored`` false: ``current`` holds no ignored_checks (they come from a DRC report).
    """
    baseline = _trusted(baseline)
    changes = [
        *_area("text_variables", lambda: _variables(baseline, current, current_variables)),
        *_area("board_minimum", lambda: _constraints(_mapping(baseline, "constraints"), _mapping(current, "constraints"))),
        *_area("netclass", lambda: _net_settings(_mapping(baseline, "net_settings"), _mapping(current, "net_settings"))),
        *_area("severity", lambda: _severities(_mapping(baseline, "rule_severities"), _mapping(current, "rule_severities"))),
        *_area("drc_exclusion", lambda: _added(
            "drc_exclusion", "drc_exclusions", _sequence(baseline, "drc_exclusions"), _sequence(current, "drc_exclusions"))),
        *_area("custom_rule", lambda: _custom_rules(baseline, current_dru_raw)),
    ]
    skipped = list(NOT_COMPARED)
    if compare_ignored:
        changes += _area("ignored_check", lambda: _added(
            "ignored_check", "ignored_checks", _sequence(baseline, "ignored_checks"), _sequence(current, "ignored_checks")))
    else:
        skipped.append("the checks DRC itself reports as ignored (verify_board compares them; no DRC ran here)")
    changes.sort(key=lambda c: c["assessment"] != "loosened")  # loosened first, stable otherwise
    loosened = sum(c["assessment"] == "loosened" for c in changes)
    unproven = len(changes) - loosened
    out: dict[str, Any] = {
        "status": "loosened" if loosened else ("unproven" if unproven else "none_found"),
        "summary": {"loosened": loosened, "unproven": unproven},
        "changes": changes if detail else changes[:LISTED],
        "scope": SCOPE,
        "not_compared": skipped,
    }
    if not detail and len(changes) > LISTED:
        out["changes_truncated"] = True
    return out


def note_lines(result: dict, *, rules_file: bool = False) -> list[str]:
    """verify_board's notes; ``rules_file``: the .kicad_dru entries too (no ``rule_changes`` notes them)."""
    lines = []
    for c in result.get("changes", []):
        if c["area"] == "custom_rule" and not rules_file:
            continue
        word = "loosened" if c["assessment"] == "loosened" else "possibly loosened"
        lines.append(
            f"rule setting {word} since pinning: {c['area']} {c['subject']}"
            + (f" {c['setting']}" if c["setting"] and c["setting"] != c["subject"] else "")
            + f": {json.dumps(c['before'])} -> {json.dumps(c['after'])}"
        )
    if result.get("changes_truncated"):
        total = result["summary"]["loosened"] + result["summary"]["unproven"]
        lines.append(
            f"rule loosening list cut to the first {LISTED} of {total}; compare_custom_rules with "
            "baseline_path and detail=true lists all except ignored checks"
        )
    return lines
