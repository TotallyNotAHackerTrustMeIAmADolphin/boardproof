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
from collections.abc import Callable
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
    "netclass membership given by schematic directive labels, and the groups, footprint properties and component "
    "classes stored in the board file that a rule condition or a component class assignment reads",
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


def same(before: Any, after: Any) -> bool:
    """Whether two json values are equal and of one type; an integer and a float also when their magnitude is
    below 2**31 (KiCad's integers have 32 bits). Python's ``==`` holds more: kicad-cli 10.0.9 drops a clearance of ``true`` where ``1`` and
    ``1.0`` are the same limit, and orders classes differently for priority 4294967301 and 4294967301.0 (issue 550)."""
    if isinstance(before, dict) and isinstance(after, dict):
        return before.keys() == after.keys() and all(same(value, after[key]) for key, value in before.items())
    if isinstance(before, list) and isinstance(after, list):
        return len(before) == len(after) and all(map(same, before, after))
    if type(before) is not type(after) and not ({type(before), type(after)} == {int, float} and abs(before) < 2**31):
        return False
    return before == after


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
    if same(before, after):
        return []
    old, new = _number(before), _number(after)
    if old is None or new is None:
        return [_entry(area, subject, setting, before, after, False)]
    return [_entry(area, subject, setting, before, after, True)] if new < old else []


def _constraints(before: dict, after: dict) -> list[dict]:
    out: list[dict] = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if same(old, new) or key in _NOT_CLEARANCE:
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
    if not same(before, after) and not (old_ok and new_ok):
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
            if same(_present(a.get(key)), _present(b.get(key))) or key in _CLASS_NOT_CLEARANCE:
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
    if same(before, after):
        return []
    if not isinstance(before, dict) or not isinstance(after, dict):
        return [_entry("class_assignment", "netclass_assignments", None, before, after, False)]
    return [
        _entry(
            "class_assignment", net, "netclass_assignments",
            _membership(before.get(net), old_classes), _membership(after.get(net), new_classes), False,
        )
        for net in sorted(set(before) | set(after))
        if not same(before.get(net), after.get(net))
    ]


def _patterns(before: Any, after: Any, old_classes: dict, new_classes: dict) -> list[dict]:
    before, after = before or [], after or []
    if same(before, after):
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
        if not same(a, b):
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
        if not same(_present(before.get(key)), _present(after.get(key)))
    ]
    return out


COMPONENT_CLASSES = "component_class_settings"
TUNING_PROFILES = "tuning_profiles"
SETTINGS_VERSION = "design_settings_version"
# Pinned since issue 588, each with its area in the loosening list.
PROJECT_SECTIONS = {COMPONENT_CLASSES: "component_class", TUNING_PROFILES: "tuning_profile", SETTINGS_VERSION: "design_settings"}
_NO_SETTINGS = {
    COMPONENT_CLASSES: {"assignments": [], "sheet_component_classes": {"enabled": False}},
    TUNING_PROFILES: {"tuning_profiles_impedance_geometric": []},
}
# Mask and paste values KiCad keeps in the board file: board.design_settings.rules key -> token of the board's (setup ..).
_MOVED_TO_BOARD = {
    "solder_mask_clearance": "pad_to_mask_clearance", "solder_mask_min_width": "solder_mask_min_width",
    "solder_paste_clearance": "pad_to_paste_clearance", "solder_paste_margin_ratio": "pad_to_paste_clearance_ratio",
}


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _section(name: str, section: Any) -> Any:
    """``{}`` for a section that sets nothing (absent, empty or KiCad's defaults, of any version number), else the
    section with its missing parts filled in."""
    if not isinstance(section, dict):
        return section
    full = {**_NO_SETTINGS[name], **section}
    meta = full.pop("meta", {})
    plain = isinstance(meta, dict) and (not meta or (meta.keys() == {"version"} and _whole(meta["version"])))
    return {} if plain and same(full, _NO_SETTINGS[name]) else {**full, "meta": meta}


def _settings_version(design: dict) -> Any:
    """What is pinned of board.design_settings.meta.version: None where KiCad reads the pinned ``rules`` as current.
    Below 2 it applies the _MOVED_TO_BOARD values of ``rules`` in place of the board's own, from 2 on it ignores
    them (kicad-cli 10.0.9; ``true``, ``1.9`` and 2**32 + 1 count as 1, an absent version as current)."""
    rules, meta = design.get("rules", {}), design.get("meta", {})
    if isinstance(rules, dict) and not rules.keys() & _MOVED_TO_BOARD.keys():
        return None
    if not isinstance(meta, dict):
        return meta
    version = meta.get("version", 2)
    return None if _whole(version) and 2 <= version < 2**31 else version


def project_sections(data: dict) -> dict[str, Any]:
    """The PROJECT_SECTIONS of a parsed .kicad_pro as pinned; what sets nothing reads like an absent section."""
    pinned = {name: _section(name, data.get(name, {})) for name in _NO_SETTINGS}
    return {**pinned, SETTINGS_VERSION: _settings_version(data.get("board", {}).get("design_settings", {}))}


def _may_read_component_classes(raw: str) -> bool:
    """False only when no rule of this .kicad_dru can read a component class: every form that can
    (``hasComponentClass``, ``ComponentClass``, ``Component_Class``, ``${Class:..}``) says "class" beyond "netclass",
    unless a backslash escape or a variable hides it (kicad-cli 10.0.9, issue 588)."""
    return "\\" in raw or _uses_variable(raw) or "class" in re.sub(r"net[ _-]?class", "", raw.casefold())


def _names_a_profile(net_settings: Any) -> bool:
    """Whether a netclass names a tuning profile; also True for netclasses that cannot be read."""
    if not isinstance(net_settings, dict):
        return True
    classes = net_settings.get("classes")
    if classes is None:
        return False
    return not isinstance(classes, list) or any(
        not isinstance(item, dict) or item.get("tuning_profile") not in (None, "") for item in classes
    )


def _mask_or_paste_differs(rules: Any, board_text: str) -> bool:
    """Whether a _MOVED_TO_BOARD value left in ``rules`` is not the board's own (0 where the board says none): only
    then does the settings version decide anything. True for a value that cannot be read."""
    if not isinstance(rules, dict):
        return True
    for key in rules.keys() & _MOVED_TO_BOARD.keys():
        mine = _number(rules[key])
        try:
            own = [float(v) for v in re.findall(rf"\(\s*{_MOVED_TO_BOARD[key]}\s+([^\s()]+)\s*\)", board_text)] or [0.0]
        except ValueError:
            return True
        if any(value != mine for value in own):  # an unreadable value (None) differs from all
            return True
    return False


def unpinned_sections(baseline: dict, current: dict, current_raw: str | None, board_text: Callable[[], str] | None) -> dict[str, str]:
    """``{name: reason}`` for each PROJECT_SECTIONS key a baseline pinned before issue 588 does not hold and that can
    matter here: the project holds something other than the defaults, or shows a use of one that may have been changed or removed since the
    pin, which such a baseline cannot tell. ``board_text`` reads the .kicad_pcb (only when needed)."""
    found = {}
    if COMPONENT_CLASSES not in baseline:
        if not same(current[COMPONENT_CLASSES], {}):
            found[COMPONENT_CLASSES] = "the project holds something other than KiCad's defaults there"
        elif current_raw is not None and _may_read_component_classes(current_raw):
            found[COMPONENT_CLASSES] = "the .kicad_dru may read a component class, whose assignment could have been removed since"
    if TUNING_PROFILES not in baseline:
        if not same(current[TUNING_PROFILES], {}):
            found[TUNING_PROFILES] = "the project holds something other than KiCad's defaults there"
        elif _names_a_profile(current["net_settings"]):
            found[TUNING_PROFILES] = "a netclass names a tuning profile, whose contents could have been removed since"
    if SETTINGS_VERSION not in baseline:
        rules = current["constraints"]
        if (not isinstance(rules, dict) or rules.keys() & _MOVED_TO_BOARD.keys()) and (
            board_text is None or _mask_or_paste_differs(rules, board_text())
        ):
            found[SETTINGS_VERSION] = "it decides whether solder mask or paste values in the project's rules replace the board's own"
    named = {SETTINGS_VERSION: "board.design_settings.meta.version"}
    return {
        name: f"the baseline says nothing about {named.get(name, name)} of the .kicad_pro (pinned before issue 588) and {why}; {_PIN_AGAIN}"
        for name, why in found.items()
    }


def _project_sections(baseline: dict, current: dict, current_raw: str | None, board_text: Callable[[], str] | None) -> list[dict]:
    """Always unproven: more or less of one of these settings can loosen."""
    gaps = unpinned_sections(baseline, current, current_raw, board_text)
    out = []
    for name, area in PROJECT_SECTIONS.items():
        if name in gaps:
            out.append(_entry(area, gaps[name], None, None, current[name], False))
        if name not in baseline or same(baseline[name], current[name]):
            continue
        before, after = baseline[name], current[name]
        if not isinstance(before, dict) or not isinstance(after, dict):
            out.append(_entry(area, name, None, before, after, False))
            continue
        old, new = {**_NO_SETTINGS[name], **before}, {**_NO_SETTINGS[name], **after}
        parts = [key for key in sorted({*old, *new}) if not same(old.get(key), new.get(key))]
        shown = [key for key in parts if key != "meta"] or parts
        out += [_entry(area, name, key, old.get(key), new.get(key), False) for key in shown]
    return out


def _present(value: Any) -> Any:
    """An empty section says what an absent one says (KiCad 10 adds empty ones when it saves)."""
    return None if value in ("", [], {}) else value


def _severities(before: dict, after: dict) -> list[dict]:
    out = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        # "error" is the strictest, and an "ignore" that was removed cannot have become looser.
        if same(old, new) or new == "error" or (new is None and old == "ignore"):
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


_VARIABLE = re.compile(r"\$\{([^${}]*)\}")
_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Names KiCad fills itself, even when the project sets one of the same name (measured with kicad-cli 10.0.9 over
# the 17553 upper, lower and title case words of its binaries, issue 550). Held as prefixes in any case: wider
# than measured, so a relative of a measured name is refused too.
_KICAD_FILLS = re.compile(
    r"(comment|company|current_|drc_|erc_|file|issue_date|projectname|revision|title|variant|vcs)", re.IGNORECASE
)


def _project_values(baseline: dict, current: dict) -> str:
    keys = ("constraints", "net_settings", "rule_severities", "drc_exclusions")
    return json.dumps([[side.get(key) for key in keys] for side in (baseline, current)], ensure_ascii=False)


def _all_text(variables: Any) -> bool:
    """Whether every variable is text under a printable name. Else no variable counts as fixed: one value that is
    not text can make kicad-cli 10.0.9 drop the others too, and a name cut at a NUL sets another variable
    (measured, issue 550)."""
    return isinstance(variables, dict) and all(
        name.isprintable() and isinstance(value, str) for name, value in variables.items()
    )


def _changed_variables(text: str, before: Any, after: Any) -> list[str]:
    """The variables ``text`` uses whose value differs; every differing one when a use cannot be named."""
    if not _uses_variable(text):
        return []
    if not _all_text(before) or not _all_text(after):
        return [] if same(before, after) else ["(not readable)"]
    differing = sorted(name for name in {*before, *after} if before.get(name) != after.get(name))
    if _uses_variable(_VARIABLE.sub("", text)):
        return differing
    used = set(_VARIABLE.findall(text))
    return [name for name in differing if name in used]


def _unfixed_variable(text: str, variables: Any) -> str | None:
    """The first variable use in a rules file that the project's text_variables do not provably fix, or None.
    Any other name can come from the board file (title block, board properties), the date or an expression."""
    rest = _VARIABLE.sub("", text)
    if _uses_variable(rest):
        return "an expression or an unclosed variable"
    names = _VARIABLE.findall(text)
    if names and not _all_text(variables):
        return "text_variables holds a value that is not text or a name with an unprintable character"
    for name in names:
        value = variables.get(name)
        if not _PLAIN_NAME.fullmatch(name) or _KICAD_FILLS.match(name) or not isinstance(value, str) or _uses_variable(value):
            return f"${{{name}}}"
    return None


def _variables(baseline: dict, current: dict, current_variables: Any) -> list[dict]:
    """A project value that names a variable says nothing fixed unless that variable is pinned and equal."""
    text = _project_values(baseline, current)
    if not _uses_variable(text):
        return []
    pinned = baseline.get("text_variables")
    if pinned is not None and not _changed_variables(text, pinned, current_variables):
        return []
    return [_entry("text_variables", "a project setting uses a text variable", "text_variables",
                   pinned, current_variables, False)]


def _dru_sha(raw: str | None) -> str | None:
    """The digest ``verify_board._current_rules`` records for a .kicad_dru: sha256 of its bytes (issue 550)."""
    return None if raw is None else hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _collapsed_sha(text: str | None) -> str | None:
    """The digest pins held before issue 550. It is blind to a rule commented out by joined lines, so it only
    tells an old pin from an edited one and never carries a match."""
    return None if text is None else _dru_sha(re.sub(r"\s+", " ", text).strip())


def pinned_sha_fits(data: dict) -> bool:
    """Whether a baseline file's ``dru_sha256`` belongs to the rules text the same file holds."""
    raw, text, pinned = data.get("dru_raw"), data.get("dru_text"), data.get("dru_sha256")
    if isinstance(raw, str) and pinned == _dru_sha(raw) and text == _translated(raw):
        return True
    return pinned == _collapsed_sha(text)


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


def _neutral(old: str | None, new: str | None) -> bool:
    """True only when KiCad provably reads the same rules from both texts: the same tokens on the same lines,
    where whole comment lines, blanks between tokens and LF for CRLF may differ (measured with kicad-cli
    10.0.9, issue 550). A text with a variable is never proven: an unclosed ``${`` in a comment swallows the
    rules after it. Stricter than ``_silent``, which also accepts tightened lengths."""
    if old is None or new is None or _uses_variable(old) or _uses_variable(new):
        return False
    tokens = _lex(old)
    return tokens is not None and tokens == _lex(new)


_PIN_AGAIN = "pin again with pin_rule_baseline"


def grade_rules_text(
    baseline: dict, current: dict, current_raw: str | None, current_variables: Any
) -> tuple[list[str], bool]:
    """``(reasons, neutral)`` for verify_board's verdict: why the pinned .kicad_dru text cannot be relied on, and
    whether a changed text is proven to hold the same rules. A changed text that is not neutral shows as a
    changed ``dru_sha256``. Accepted as pinned: the raw text verified by both digests, or, for a pin result
    passed inline (digests only), the digest of exactly the current bytes and text variables."""
    pinned = baseline.get("dru_sha256")
    values = _project_values(baseline, current)
    if any(key in baseline for key in STORED_RAW):
        known = _trusted(baseline)
        verified = all(key in known for key in STORED_RAW)
        raw, variables = known.get("dru_raw"), known.get("text_variables")
    else:
        now = {"dru_raw": current_raw, "text_variables": current_variables}
        verified = baseline.get("raw_digest") == raw_digest(now)
        raw, variables = current_raw, current_variables
    if not verified:
        if pinned is None and current_raw is None and not _uses_variable(values):
            return [], False  # no rules file then or now, and no value a text variable could change
        return ["the .kicad_dru cannot be compared with the baseline: it holds no verified raw rules text and "
                f"text variables for this state of the project; pass baseline_path instead of an inline result, or {_PIN_AGAIN}"], False
    if _dru_sha(raw) != pinned:
        return ["the baseline's dru_sha256 is not the digest of its raw rules text (pins made before issue 550 "
                f"hold one that cannot see a rule commented out by joined lines); {_PIN_AGAIN}"], False
    reasons = []
    changed = _changed_variables("\n".join([values, raw or "", current_raw or ""]), variables, current_variables)
    if changed:
        reasons.append("text variable(s) the rules file or a pinned project setting uses changed since pinning: "
                       + ", ".join(changed))
    unfixed = _unfixed_variable(current_raw, current_variables) if current_raw is not None else None
    if unfixed is not None:
        reasons.append(f"the .kicad_dru uses a text variable the project does not provably set ({unfixed}): KiCad can "
                       "fill it from the board's title block, the date or an expression; write the value itself")
    return reasons, raw != current_raw and _neutral(raw, current_raw)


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
    """Compares the raw TEXTS: a universal-newline read turns a lone CR, which KiCad reads as a blank, into a
    line break. A pin with the collapsed digest of before issue 550 is still listed, never passed."""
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
    if pinned not in (_dru_sha(raw), _collapsed_sha(raw)) or baseline.get("dru_text", _translated(raw)) != _translated(raw):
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
    board_text: Callable[[], str] | None = None,
    current_variables: Any = None,
    compare_ignored: bool = True,
    detail: bool = False,
) -> dict:
    """``baseline`` (a pin_rule_baseline snapshot) against ``current`` (``verify_board._current_rules``).

    ``board_text``: reads the .kicad_pcb, called only for a baseline from before issue 588 (None: such a baseline is unproven).
    ``current_variables``: the project's text_variables now (None: not read).
    ``compare_ignored`` false: ``current`` holds no ignored_checks (they come from a DRC report).
    """
    baseline = _trusted(baseline)
    changes = [
        *_area("text_variables", lambda: _variables(baseline, current, current_variables)),
        *_area("board_minimum", lambda: _constraints(_mapping(baseline, "constraints"), _mapping(current, "constraints"))),
        *_area("netclass", lambda: _net_settings(_mapping(baseline, "net_settings"), _mapping(current, "net_settings"))),
        *_area("project_section", lambda: _project_sections(baseline, current, current_dru_raw, board_text)),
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
