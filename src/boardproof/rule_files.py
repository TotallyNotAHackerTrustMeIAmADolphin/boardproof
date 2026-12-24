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


def _read_project(project: Path) -> dict[str, Any] | None:
    """The project file as strict JSON, or None: a UTF-8 object, every number a finite double, every text
    encodable (KiCad's reader rejects a lone surrogate escape, Python's does not) and without a NUL character
    (KiCad reads a class named ``Default`` plus a NUL as ``Default``)."""
    try:
        data = json.loads(project.read_text(encoding="utf-8-sig"), parse_constant=_finite, parse_float=_finite, parse_int=_whole)
        json.dumps(data, ensure_ascii=False).encode("utf-8")
        nul = _has_nul(data)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) and not nul else None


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
    accepted, so a file KiCad could still read (one with comments, say) is refused too. ``every_value`` also asks for
    the right type of each value verify_board reads (``wrong_types``)."""
    project = pcb.with_suffix(".kicad_pro")
    if not project.is_file():
        return f"there is no {project.name} beside {pcb.name}"
    data = _read_project(project)
    if data is None:
        return f"{project.name} beside {pcb.name} is not a readable project file (one strict UTF-8 JSON object without NUL characters)"
    if every_value and (wrong := wrong_types(data)):
        return f"{project.name} beside {pcb.name} holds values of a type KiCad does not write there ({wrong})"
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
