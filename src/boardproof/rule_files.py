"""A board without a usable project file of its own (GitHub issue 480).

KiCad takes a board's net classes, constraints and rule severities from the ``.kicad_pro`` of the
SAME name beside it. Without that file it uses its built-in defaults and says nothing: a zone fill
or a DSN export of such a board loses the net classes, and ``pcbnew`` saving it writes a default
project file over whatever stands there. ``refusal`` is for the operations whose output carries the
rules (zone fill, DSN export and autorouting, panelizing); ``warning`` is for every other one.

A ``.kicad_dru`` alone is never required: a project without custom rules has none, so its absence
says nothing. A copy that left a ``.kicad_dru`` behind is seen by verify_board's pinned rule
baseline (``dru_sha256``), not here.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

CODE = "project_file_missing"

# The one sentence a refusing tool's description carries (pinned by tests/test_rule_files.py).
SENTENCE = (
    "Refuses with project_file_missing, writing nothing, unless a .kicad_pro of the board's own name beside it is "
    "readable and states the clearance of its Default net class (KiCad may otherwise use its default net classes and rules)."
)

# KiCad holds a clearance as a 32-bit count of nanometres; a larger one overflows.
_MAX_CLEARANCE_MM = 2147


def _finite(text: str) -> float:
    """KiCad's JSON reader rejects NaN, Infinity and a number beyond a double, and then uses its defaults."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is not a number KiCad reads")
    return value


def _whole(text: str) -> int:
    _finite(text)
    return int(text)


def _has_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\0" in value
    if isinstance(value, dict):
        return any(map(_has_nul, value)) or any(map(_has_nul, value.values()))
    return isinstance(value, list) and any(map(_has_nul, value))


_UNREADABLE = object()


def _parse(project: Path) -> Any:
    """The project file as strict JSON, or ``_UNREADABLE``: UTF-8, every number a finite double, every text
    encodable (KiCad's reader rejects a lone surrogate escape, Python's does not) and without a NUL character
    (KiCad reads a class named ``Default`` plus a NUL as ``Default``)."""
    try:
        data = json.loads(project.read_text(encoding="utf-8-sig"), parse_constant=_finite, parse_float=_finite, parse_int=_whole)
        json.dumps(data, ensure_ascii=False).encode("utf-8")
        nul = _has_nul(data)
    except (OSError, ValueError, RecursionError):
        return _UNREADABLE
    return _UNREADABLE if nul else data


def _read_project(project: Path) -> dict[str, Any] | None:
    """The project file as ``_parse`` reads it when its top level is an object, else None."""
    data = _parse(project)
    return data if isinstance(data, dict) else None


_NUMBER, _WHOLE, _TEXT, _FLAG = "a number", "a whole number", "a text", "true or false"
_VERSION = {"version": _WHOLE}
_NET_CLASS = {
    "name": _TEXT, "tuning_profile": _TEXT, "priority": _WHOLE, "nets": [_TEXT],
    **dict.fromkeys(("clearance", "track_width", "via_diameter", "via_drill", "microvia_diameter", "microvia_drill",
                     "diff_pair_width", "diff_pair_gap", "diff_pair_via_gap", "bus_width", "wire_width", "line_style"), _NUMBER),
}
_PROFILE = {
    "profile_name": _TEXT, "type": _WHOLE, "target_impedance": _NUMBER, "enable_time_domain_tuning": _FLAG,
    "via_prop_delay": _NUMBER,
    "via_overrides": [{**dict.fromkeys(("signal_layer_from", "signal_layer_to", "via_layer_from", "via_layer_to"), _TEXT),
                       "delay": _NUMBER}],
    "layer_entries": [{"signal_layer": _TEXT, "top_reference_layer": _TEXT, "bottom_reference_layer": _TEXT,
                       "width": _NUMBER, "diff_pair_gap": _NUMBER, "delay": _NUMBER}],
}
_COMPONENT_CLASS = {
    "component_class": _TEXT, "conditions_operator": _TEXT, "conditions": {"*": {"primary": _TEXT, "secondary": _TEXT}}}
# The JSON types KiCad writes for the values verify_board reads (every project file of KiCad's install and of the tests
# fits). A dict is an object with these keys (``*`` in a key: any text), a list a list of such items, a tuple one of these.
# Not here, so not judged: colours, and any key this table does not name.
_FORM: dict[str, Any] = {
    "board": {"design_settings": {
        "rules": {"min_*": _NUMBER, "max_*": _NUMBER, "solder_*": _NUMBER, "allow_*": _FLAG, "use_*": _FLAG},
        "rule_severities": {"*": _TEXT},
        "drc_exclusions": [(_TEXT, [_TEXT])],
        "meta": _VERSION,
    }},
    "net_settings": {
        "classes": [_NET_CLASS],
        "netclass_patterns": [{"netclass": _TEXT, "pattern": _TEXT}],
        "netclass_assignments": (None, {"*": (_TEXT, [_TEXT])}),
        "meta": _VERSION,
    },
    "text_variables": {"*": _TEXT},
    "component_class_settings": {
        "assignments": [_COMPONENT_CLASS], "sheet_component_classes": {"enabled": _FLAG}, "meta": _VERSION},
    "tuning_profiles": {"tuning_profiles_impedance_geometric": [_PROFILE], "meta": _VERSION},
}
_LISTED = 5


def _type_of(value: Any) -> str:
    names = {bool: _FLAG, int: _NUMBER, float: _NUMBER, str: _TEXT, list: "a list", dict: "an object"}
    return "null" if value is None else names[type(value)]


def _type_wanted(form: Any) -> str:
    if isinstance(form, tuple):
        return " or ".join(map(_type_wanted, form))
    return "null" if form is None else form if isinstance(form, str) else "a list" if isinstance(form, list) else "an object"


def _misfits(value: Any, form: Any, where: str) -> Iterator[str]:
    """Each value below ``where`` whose type is not the one ``form`` (see ``_FORM``) asks for."""
    if isinstance(form, tuple):  # judged by the alternative of its own type, if there is one
        form = next((f for f in form if _type_wanted(f) == _type_of(value)), form)
    found = _type_of(value)
    if found != _type_wanted(form) and not (form == _WHOLE and type(value) is int):
        yield f"{where} is {found}, not {_type_wanted(form)}"
    elif isinstance(form, list):
        for index, item in enumerate(value):
            yield from _misfits(item, form[0], f"{where}[{index}]")
    elif isinstance(form, dict):
        for key, item in value.items():
            if (name := next((k for k in form if fnmatchcase(key, k)), None)) is not None:
                yield from _misfits(item, form[name], f"{where}.{key}" if where else key)


def wrong_types(data: dict[str, Any]) -> str | None:
    """The values verify_board reads from a project file that do not have the type KiCad writes, or None (issue 576).

    KiCad says nothing about such a value and exits 0; what it was measured to do instead of using it is in
    docs/ARCHITECTURE.md (known facts, issue 576)."""
    found = list(_misfits(data, _FORM, ""))
    more = f" and {len(found) - _LISTED} more" if len(found) > _LISTED else ""
    return "; ".join(found[:_LISTED]) + more if found else None


def load_typed(project: Path, named: str | None = None, every_value: bool = True) -> tuple[dict[str, Any], None] | tuple[None, str]:
    """``(data, None)``, or ``(None, why)`` when the project file is not one strict JSON object or, with ``every_value``,
    holds a value of a wrong type (``wrong_types``). ``why`` starts with ``named`` (default: the file name)."""
    named = named or project.name
    data = _parse(project)
    if not isinstance(data, dict):
        top = "" if data is _UNREADABLE else f": its top level is {_type_of(data)}, not an object"
        return None, f"{named} is not a readable project file (one strict UTF-8 JSON object without NUL characters){top}"
    if every_value and (wrong := wrong_types(data)):
        return None, f"{named} holds values of a type KiCad does not write there ({wrong})"
    return data, None


# What KiCad 10.0.9 was measured to apply as written (issues 611, 615; docs/ARCHITECTURE.md, known facts). The board
# constraints with their limits in mm: KiCad puts its own default in the place of a value outside them.
_APPLIED_RULES: dict[str, tuple[float, float]] = {
    **dict.fromkeys(("min_clearance", "min_track_width", "min_via_annular_width", "min_via_diameter", "min_through_hole_diameter",
                     "min_groove_width", "min_text_thickness", "solder_mask_to_copper_clearance"), (0, 25)),
    **dict.fromkeys(("min_microvia_diameter", "min_microvia_drill", "min_hole_to_hole"), (0, 10)),
    **dict.fromkeys(("min_connection", "min_hole_clearance", "min_text_height"), (0, 100)),
    "min_silk_clearance": (-10, 100), "min_copper_edge_clearance": (-0.01, 25), "max_error": (0.0001, 1),
    "min_resolved_spokes": (0, 99),  # a count
}
# Names of older versions: KiCad ignores them and keeps them when it saves a project, so they say nothing about it.
_LEFTOVER_RULES = ("min_via_annulus", "min_via_drill")
_APPLIED_CLASS_MM = 500  # a larger class clearance is cut to it or, from 2148 mm on, dropped
_APPLIED_CLASS_SIZES = ("track_width", "via_diameter", "via_drill", "microvia_diameter", "microvia_drill", "diff_pair_width",
                        "diff_pair_gap", "diff_pair_via_gap")  # up to _MAX_CLEARANCE_MM; a larger one turns negative
_INT32 = (-(2**31), 2**31 - 1)
# The versions of net_settings with which the members and the order of the classes were measured to be read as ``board_rules``
# reads them; with an older one only ``netclass_assignments`` are. Every other version, or none, is not taken as read alike.
_MEMBERS_MEASURED = (3, 4, 5, 6)
_NETS_READ = (0, 1, 2)  # KiCad takes the members from the ``nets`` of the classes and drops the patterns
_ASSIGNMENTS_MEASURED = (*_NETS_READ, *_MEMBERS_MEASURED)
_PROFILES_READ = (None, 5, 6)
_SEVERITIES = ("error", "warning", "ignore")
_CONDITIONS = ("REFERENCE", "FOOTPRINT", "SIDE", "ROTATION", "FOOTPRINT_FIELD", "CUSTOM", "SHEET_NAME")
_COPPER_LAYER = re.compile(r"(?:F|B|In(?:[1-9]|[12][0-9]|30))\.Cu")


def _outside(value: float, limits: tuple[float, float]) -> bool:
    return not limits[0] <= value <= limits[1]


def _member_names(settings: dict[str, Any]) -> list[str]:
    """Every class name a pattern or an assignment uses; the project need not define it."""
    assigned = (settings.get("netclass_assignments") or {}).values()
    return [*(p["netclass"] for p in settings.get("netclass_patterns", []) if "netclass" in p),
            *(name for given in assigned for name in ([given] if isinstance(given, str) else given))]


def _unsure_classes(data: dict[str, Any]) -> list[str]:
    """What stands against the names, the ranks and the clearances of the net classes and against ``min_clearance``."""
    settings = data.get("net_settings", {})
    classes = settings["classes"]
    found = [f"net_settings.classes[{i}] has no name" for i, c in enumerate(classes) if "name" not in c]
    names = [c["name"] for c in classes if "name" in c]
    members = _member_names(settings)
    found += [f"the class {name!r} is defined {names.count(name)} times" for name in dict.fromkeys(names) if names.count(name) > 1]
    if "Default" not in names:
        found.append("there is no class 'Default'")
    if "" in names:
        found.append("a class has an empty name, with which KiCad drops the clearance of every class")
    found += [f"the class name {name!r} holds a backslash, and with one at its end KiCad drops the clearance of every class"
              for name in dict.fromkeys([*names, *members]) if "\\" in name]
    for name in dict.fromkeys(names):
        if first := next((n for n in [*names, *members] if n and name.startswith(f"{n},")), None):
            found.append(f"the class name {name!r} can also be the name KiCad gives a net in the class {first!r} and others")
    for i, pattern in enumerate(settings.get("netclass_patterns", [])):
        if missing := sorted({"netclass", "pattern"} - pattern.keys()):
            found.append(f"net_settings.netclass_patterns[{i}] has no {missing[0]}")
    for c in classes:
        if "clearance" not in c:
            if c.get("name") == "Default":
                found.append("the class 'Default' states no clearance")
        elif _outside(c["clearance"], (0, _APPLIED_CLASS_MM)):
            found.append(f"the class {c.get('name')!r} states a clearance of {c['clearance']} mm, outside 0 to {_APPLIED_CLASS_MM}")
        if _outside(c.get("priority", 0), _INT32):
            found.append(f"the class {c.get('name')!r} states a priority of {c['priority']}, outside 32 bits")
    minimum = data.get("board", {}).get("design_settings", {}).get("rules", {}).get("min_clearance", 0)
    if _outside(minimum, _APPLIED_RULES["min_clearance"]):
        found.append(_rule_outside("min_clearance", minimum))
    return found


def _rule_outside(key: str, value: float) -> str:
    low, high = _APPLIED_RULES[key]
    return f"board.design_settings.rules.{key} is {value}{'' if key == 'min_resolved_spokes' else ' mm'}, outside {low} to {high}"


_NO_CLASSES = "net_settings.classes is absent or empty"


def unsure_clearances(data: dict[str, Any]) -> str | None:
    """Why the net class clearances and ``min_clearance`` of a project without wrong types (``wrong_types``) are not shown to be
    what KiCad applies, or None: a class list, name or Default clearance that is absent, a class defined twice, a name with which
    KiCad drops or mixes up clearances, a value out of range, class members in a file of a version not shown to be read alike.
    Another class may leave its clearance out (KiCad then takes Default's), and so may the board its minimum."""
    settings = data.get("net_settings", {})
    if not settings.get("classes"):
        return _NO_CLASSES
    found = _unsure_classes(data)
    version = settings.get("meta", {}).get("version")
    listed = settings.get("netclass_patterns") or any(c.get("nets") for c in settings["classes"])
    if (listed or settings.get("netclass_assignments")) and version not in (_MEMBERS_MEASURED if listed else _ASSIGNMENTS_MEASURED):
        found.append(f"net_settings.meta.version is {'absent' if version is None else version}: KiCad is not shown to read the "
                     "members and the order of the classes of such a file in the way this project does")
    return "; ".join(found) or None


def _unapplied_members(settings: dict[str, Any]) -> Iterator[str]:
    """Class members and ranks the file states and KiCad ignores for its ``net_settings`` version. Unlike the version rule of
    ``unsure_clearances`` this asks what KiCad does with the file, not whether ``board_rules`` reads it alike."""
    version = settings.get("meta", {}).get("version")
    classes, patterns = settings["classes"], settings.get("netclass_patterns")
    nets = [c.get("name") for c in classes if c.get("nets")]
    said = f"net_settings.meta.version is {'absent' if version is None else version}"
    if not (nets or patterns or settings.get("netclass_assignments")):
        return
    if version is not None and version not in _ASSIGNMENTS_MEASURED:
        yield f"{said}, with which KiCad is not shown to read the members of the classes as written"
        return
    if nets and version not in _NETS_READ:
        yield f"{said}, with which KiCad ignores the nets listed in the class {nets[0]!r}"
    if patterns and version in _NETS_READ:
        yield f"{said}, with which KiCad ignores net_settings.netclass_patterns"
    ranks = [c["priority"] for c in classes if "priority" in c and c.get("name") != "Default"]
    if version is not None and version <= 3 and ranks != sorted(ranks):
        yield f"{said}, with which KiCad ranks the classes by their order in the file, not by the priority they state"


def _unapplied_rules(design: dict[str, Any]) -> Iterator[str]:
    rules = design.get("rules", {})
    for key, value in rules.items():
        if key in _APPLIED_RULES:
            if key != "min_clearance" and _outside(value, _APPLIED_RULES[key]):  # min_clearance: _unsure_classes
                yield _rule_outside(key, value)
            elif key == "min_resolved_spokes" and value != int(value):
                yield f"board.design_settings.rules.{key} is {value}, not a whole number"
        elif key.startswith(("min_", "max_")) and key not in _LEFTOVER_RULES:
            yield f"board.design_settings.rules.{key} is not a constraint KiCad is known to read"
    for check, severity in design.get("rule_severities", {}).items():
        if severity not in _SEVERITIES:
            yield f"board.design_settings.rule_severities.{check} is {severity!r}, which KiCad reads as error"


def _unapplied_condition(kind: str, given: dict[str, str]) -> str | None:
    from boardproof import dru  # not at the top: it imports the write layer, which imports this module

    base = kind.split("-")[0]
    primary, secondary = given.get("primary", ""), given.get("secondary", "")
    if base not in _CONDITIONS:
        return "is of a type KiCad does not know"
    if not primary.strip() or (base == "FOOTPRINT_FIELD" and not secondary.strip()):
        return "states no value, so KiCad leaves it out"
    for text in (primary, secondary):
        if not text.isprintable() or any(mark in text for mark in ('"\\' if base == "CUSTOM" else '"\\\'')):
            return "holds a quote, a backslash or a control character, with which KiCad can drop every assignment"
    if base == "CUSTOM" and (why := dru.condition_problem(primary)):
        return f"is not read here ({why}); KiCad drops every assignment for one it cannot read"
    if base == "SIDE" and primary not in ("Any", "Front", "Back"):
        return f"is {primary!r}, not Any, Front or Back"
    if base == "ROTATION" and primary != "Any" and not (re.fullmatch(r"0|-?[1-9][0-9]{0,2}", primary) and -179 <= int(primary) <= 180):
        return f"is {primary!r}, not Any or a plainly written whole number of degrees from -179 to 180, as KiCad holds the rotation of a part"
    if base == "REFERENCE" and any(part != part.strip() for part in primary.strip().split(",")):
        return "has a blank beside a comma, which KiCad takes as part of the reference"
    return None


def _unapplied_component_classes(section: dict[str, Any]) -> Iterator[str]:
    for i, assigned in enumerate(section.get("assignments", [])):
        where = f"component_class_settings.assignments[{i}]"
        if missing := sorted(_COMPONENT_CLASS.keys() - assigned.keys()):
            yield f"{where} has no {missing[0]}"
            continue
        name = assigned["component_class"]
        if not name or not name.isprintable() or '"' in name or "\\" in name:
            yield f"{where}.component_class is {name!r}: with an empty name, a double quote or a backslash KiCad drops every assignment"
        if assigned["conditions_operator"] not in ("ALL", "ANY"):
            yield f"{where}.conditions_operator is {assigned['conditions_operator']!r}, not ALL or ANY"
        for kind, given in assigned["conditions"].items():
            if why := _unapplied_condition(kind, given):
                yield f"{where}.conditions.{kind} {why}"


def _unapplied_profiles(section: dict[str, Any], used: set[str]) -> Iterator[str]:
    """KiCad reads the lengths of a tuning profile as whole nanometres."""
    names = [p.get("profile_name") for p in section.get("tuning_profiles_impedance_geometric", [])]
    yield from (f"the tuning profile {n!r} is defined {names.count(n)} times" for n in dict.fromkeys(names) if n and names.count(n) > 1)
    for i, profile in enumerate(section.get("tuning_profiles_impedance_geometric", [])):
        where = f"tuning_profiles.tuning_profiles_impedance_geometric[{i}]"
        for key, form in (("layer_entries", "the layer"), ("via_overrides", "the layers")):
            stated = [tuple(part[k] for k in _PROFILE[key][0] if "layer" in k and "reference" not in k and k in part) for part in profile.get(key, [])]
            yield from (f"{where}.{key} states {form} {', '.join(map(repr, on))} {stated.count(on)} times" for on in dict.fromkeys(stated)
                        if stated.count(on) > 1)
        parts = [(where, profile, _PROFILE)]
        for key in ("layer_entries", "via_overrides"):
            parts += [(f"{where}.{key}[{k}]", part, _PROFILE[key][0]) for k, part in enumerate(profile.get(key, []))]
        for at, part, form in parts:
            if missing := sorted(form.keys() - part.keys()):
                yield f"{at} has no {missing[0]}"
            for key in ("width", "diff_pair_gap", "delay", "via_prop_delay"):
                if (value := part.get(key, 0)) != int(value) or _outside(value, (0, _INT32[1])):
                    yield f"{at}.{key} is {value}, not a whole number (KiCad counts lengths in nanometres) from 0 to {_INT32[1]}"
            for key in ("signal_layer", "signal_layer_from", "signal_layer_to", "via_layer_from", "via_layer_to"):
                if key in part and not _COPPER_LAYER.fullmatch(part[key]):
                    yield f"{at}.{key} is {part[key]!r}, not KiCad's name of a copper layer"
        kind = profile.get("type", 0)
        if kind not in (0, 1):
            yield f"{where}.type is {kind}, not 0 or 1"
        if kind == 1 and profile.get("profile_name") in used:
            yield from (f"{at}.width is stated without a diff_pair_gap, and KiCad then makes no rule for the pair"
                        for at, part, _form in parts[1:] if part.get("width", 0) > 0 and part.get("diff_pair_gap", 0) <= 0)


def _micro_via_below_minimum(data: dict[str, Any], pcb: Path) -> str | None:
    """A class micro via diameter that replaces a larger board minimum, when the board has a micro via."""
    from boardproof import write_layer  # not at the top: it imports this module

    minimum = data.get("board", {}).get("design_settings", {}).get("rules", {}).get("min_microvia_diameter", 0)
    below = [c for c in data["net_settings"]["classes"] if c.get("microvia_diameter", minimum) < minimum]
    if not below or not any("micro" in map(str, via.values) for via in write_layer.load(pcb).find_children("via")):
        return None
    return (f"the class {below[0].get('name')!r} states a micro via diameter of {below[0]['microvia_diameter']} mm, which KiCad applies "
            f"in place of board.design_settings.rules.min_microvia_diameter ({minimum} mm)")


def unapplied_values(data: dict[str, Any], pcb: Path | None = None) -> str | None:
    """The values verify_board relies on that KiCad is not shown to apply as the project states them, or None (issue 615).

    For a project without wrong types (``wrong_types``). KiCad says nothing about such a value and exits 0. The checks
    list what was measured to be applied as written (kicad-cli 10.0.9; docs/ARCHITECTURE.md, known facts); anything else is
    named. ``pcb``: also the micro via diameter, which counts only with a micro via on the board. Not judged: what KiCad
    matches with a net class pattern, a class name the project does not define, ``drc_exclusions``, the sizes only a
    schematic uses, keys KiCad no longer uses but keeps when it saves (``min_via_drill``, ``min_via_annulus``, ``allow_*``, the
    solder mask and paste values), and unknown keys outside the constraints (``min_*``, ``max_*``) and the net classes."""
    settings = data.get("net_settings", {})
    if not settings.get("classes"):
        return _NO_CLASSES
    found = [*_unsure_classes(data), *_unapplied_members(settings)]
    version = settings.get("meta", {}).get("version")
    for c in settings["classes"]:
        named = f"the class {c.get('name')!r}"
        found += [f"{named} states a {key} of {c[key]} mm, outside 0 to {_MAX_CLEARANCE_MM}"
                  for key in _APPLIED_CLASS_SIZES if _outside(c.get(key, 0), (0, _MAX_CLEARANCE_MM))]
        found += [f"{named} has the key {key!r}, which KiCad is not known to read"
                  for key in c if key not in _NET_CLASS and not key.endswith("_color")]
        if c.get("tuning_profile") and version not in _PROFILES_READ:
            found.append(f"{named} names a tuning profile, which KiCad is shown to read only with net_settings.meta.version 5 or 6 or none")
    if any(c.get("tuning_profile") for c in settings["classes"]):
        found += [f"the class name {name!r} holds a single quote: when a class of that name, or a net's joined classes, has a tuning profile, KiCad can drop the profile rules and the whole .kicad_dru"
                  for name in dict.fromkeys([*(c.get("name", "") for c in settings["classes"]), *_member_names(settings)]) if "'" in name]
    found += _unapplied_rules(data.get("board", {}).get("design_settings", {}))
    found += _unapplied_component_classes(data.get("component_class_settings", {}))
    found += _unapplied_profiles(data.get("tuning_profiles", {}), {c.get("tuning_profile") for c in settings["classes"]})
    if pcb is not None:
        try:
            found += filter(None, [_micro_via_below_minimum(data, pcb)])
        except Exception as exc:  # noqa: BLE001 - fail closed: a board that cannot be read shows nothing
            found.append(f"whether its micro via minimum applies could not be seen in {pcb.name} ({type(exc).__name__}: {exc})")
    return "; ".join(found) or None


def load_clearances(project: Path) -> tuple[dict[str, Any], None] | tuple[None, str]:
    """``load_typed`` for a reader that states which clearance applies: also ``(None, why)`` for ``unsure_clearances``."""
    data, why = load_typed(project)
    if data is not None and (unsure := unsure_clearances(data)):
        return None, f"{project.name} does not state the clearances in a form KiCad was measured to apply as written ({unsure})"
    return (None, str(why)) if data is None else (data, None)


def not_applied(data: dict[str, Any]) -> str | None:
    """``unsure_clearances``, then ``unapplied_values``: for a project without wrong types whose classes are resolved through
    ``board_rules`` and whose other class values or board constraints are used too."""
    return unsure_clearances(data) or unapplied_values(data)


def load_applied(project: Path) -> tuple[dict[str, Any], None] | tuple[None, str]:
    """``load_typed`` for a reader that also uses class sizes or board constraints: ``(None, why)`` for ``not_applied`` too."""
    data, why = load_typed(project)
    if data is not None and (unproven := not_applied(data)):
        return None, f"{project.name} states values KiCad is not shown to apply as written ({unproven})"
    return (None, str(why)) if data is None else (data, None)


def load_custom(dru_path: Path, unread_conditions: bool = False) -> tuple[list[tuple[Any, Any]], str | None]:
    """``([(rule, constraint)], why)`` of a ``.kicad_dru``, all of it as ``dru.parse`` reads it, and why the file is not
    read in full (any problem ``dru.parse`` names), or None. No file is no rules. A value that is not read is
    None in its constraint, never a guess, so only a caller that says "not checked" may use rules that come with a ``why``.
    ``unread_conditions``: a condition that is not read (``dru.condition_problem``) is no ``why`` when it is one
    quoted string without an escape or a variable, the last of its rule, on a rule with a constraint; the caller then treats its
    rule as one that may or may not apply, and says that KiCad ignores the whole file if it cannot read the condition."""
    from boardproof import dru  # not at the top: it imports the write layer, which imports this module

    if not os.path.lexists(dru_path):
        return [], None
    if not dru_path.is_file():  # a folder or a dangling link of that name is there, and unreadable
        return [], f"{dru_path.name} is not a file that can be read"
    try:
        rules, _version, problems = dru.parse(dru_path.read_bytes().decode("utf-8"))  # bytes: a lone CR is no line end for KiCad
        ours = [p for p in problems if isinstance(p, dru.Unread) and p.in_condition]
        # only when the caller can see each of them on a rule it gets: not an earlier condition of two, nor a rule without a constraint
        if unread_conditions and len(ours) == sum(dru.condition_problem(r.condition or "") is not None for r in rules if r.constraints):
            problems = [p for p in problems if p not in ours]
    except Exception as exc:  # noqa: BLE001 - whatever is raised, the rules are not known
        return [], f"{dru_path.name} cannot be read: {exc}"
    return ([(r, c) for r in rules for c in r.constraints],
            f"{dru_path.name} is not read in full: {'; '.join(map(str, problems))}" if problems else None)


def _states_default_clearance(data: dict[str, Any]) -> bool:
    """Whether ``net_settings.classes`` is what KiCad writes, as far as the Default class needs it: every entry an
    object with a text name (KiCad can stop reading the list at one without), one of them Default, with a
    numeric clearance in KiCad's range."""
    settings = data.get("net_settings")
    classes = settings.get("classes") if isinstance(settings, dict) else None
    if not isinstance(classes, list) or not all(isinstance(c, dict) and isinstance(c.get("name"), str) for c in classes):
        return False
    clearances = [c.get("clearance") for c in classes if c["name"] == "Default"]
    return len(clearances) == 1 and type(clearances[0]) in (int, float) and 0 <= clearances[0] <= _MAX_CLEARANCE_MM


def _project_problem(pcb: Path, every_value: bool = False) -> str | None:
    """Why it is not shown that KiCad reads net classes from the project file beside this very path, or None.

    None proves one thing: KiCad can parse the file and takes the Default net class with its clearance from it
    (read from KiCad's ``NET_SETTINGS`` and measured with kicad-cli 10.0.9). It does not check the other
    classes' values, the net assignments, the constraints or the severities. Only the form named here is
    accepted, so a file KiCad could still read (one with comments, say) is refused too. ``every_value`` also asks whether
    each value verify_board relies on has the right type (``wrong_types``) and is applied as written (``unapplied_values``)."""
    project = pcb.with_suffix(".kicad_pro")
    if not project.is_file():
        return f"there is no {project.name} beside {pcb.name}"
    data, why = load_typed(project, f"{project.name} beside {pcb.name}", every_value)
    if data is None:
        return why
    if every_value and (unapplied := unapplied_values(data, pcb)):
        return f"{project.name} beside {pcb.name} states values KiCad is not shown to apply as written ({unapplied})"
    if not _states_default_clearance(data):
        return f"{project.name} beside {pcb.name} states no Default net class with a clearance in a well-formed net_settings.classes"
    return None


def _find(pcb_path: str | Path, every_value: bool = False) -> tuple[Path, str] | None:
    """The board path whose project file has a problem, and the problem. A linked board is checked beside the
    path given (what KiCad's editor reads) and beside its target (what a resolved copy reads)."""
    given = Path(pcb_path)
    if (what := _project_problem(given, every_value)) is not None:
        return given, what
    target = Path(os.path.realpath(given))
    if target != Path(os.path.abspath(given)) and (what := _project_problem(target, every_value)) is not None:
        return target, f"{what} in {target.parent}, where the given path links to"
    return None


def problem(pcb_path: str | Path, every_value: bool = False) -> str | None:
    """Why the board's own project file cannot be relied on (``_project_problem``), or None."""
    bad = _find(pcb_path, every_value)
    if bad is None:
        return None
    pcb, what = bad
    others = sorted(p.name for p in pcb.parent.glob("*") if p.suffix in (".kicad_pro", ".kicad_dru") and p.stem != pcb.stem)
    found = f" (rule files of another name in that folder, which KiCad does not read for this board: {', '.join(others)})" if others else ""
    if pcb.with_suffix(".kicad_pro").is_file():
        return (f"{what}{found}, so KiCad is not shown to take all of the board's net classes, constraints and rule "
                "severities from it and may use its defaults for them")
    return f"{what}{found}, so KiCad uses its default net classes, constraints and rule severities instead of the board's"


def _hint(pcb_path: str | Path, every_value: bool = False) -> str:
    bad = _find(pcb_path, every_value)
    pcb = bad[0] if bad else Path(pcb_path)
    if bad and _project_problem(pcb) is None:  # only a value is wrong: another copy of the file would hold it too
        return f"Correct what is named here in the project's board setup in KiCad (or in {pcb.stem}.kicad_pro) and save, then retry."
    where = "beside the board" if pcb == Path(pcb_path) else f"in {pcb.parent}"
    unsaved = (" If the file is a new project's own and was never saved, saving the board once in KiCad writes its net classes."
               if pcb.with_suffix(".kicad_pro").is_file() else "")
    return (f"Copy the project file of the board's project to {pcb.stem}.kicad_pro {where} (and its "
            f"custom rules, if it has any, to {pcb.stem}.kicad_dru), then retry.{unsaved}")


def refusal(pcb_path: str | Path, action: str) -> dict[str, Any] | None:
    """The ``ok: false`` tool result that refuses ``action``, or None. A board file that does not
    exist is left to the caller's own message."""
    pcb = Path(pcb_path)
    why = problem(pcb) if pcb.is_file() else None
    if why is None:
        return None
    return {"status": "incomplete", "ok": False, "code": CODE, "file": str(pcb),
            "reason": f"{CODE}: {action} refused: {why}. {_hint(pcb)} Nothing was written.",
            "hint": _hint(pcb)}


def warning(pcb_path: str | Path, every_value: bool = False) -> str | None:
    """The ``rules_warning`` sentence of a result about a board ``problem`` names, or None."""
    pcb = Path(pcb_path)
    why = problem(pcb, every_value) if pcb.is_file() else None
    if why is None:
        return None
    return (f"{why}. Rule-based findings here may be against those defaults, and saving this board from "
            f"KiCad can write a default project file. {_hint(pcb, every_value)}")
