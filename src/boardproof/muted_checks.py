"""Which DRC checks a project has switched off or lowered, and which of them may not be (issue 591).

KiCad says nothing about a finding whose check is muted, so a board with an open net or a short came back
clean. ``verify_board`` therefore gives no PASS while a copper check (``COPPER_CHECKS``) is below ``error``, in
the project's severities or in a ``.kicad_dru`` rule, also when it was so at the pin. Whether a rule is harmless is
not judged. Every other check may be lowered; the answer names each one below KiCad's default
(``schematic_parity`` judges the parity checks).

Two more settings switch checks off with no severity at all. KiCad reports no short between two nets whose clearance is
zero, nearly so or beyond its range, and one defect in the ``.kicad_dru`` makes it ignore the whole file. How KiCad resolves a clearance is
not predicted here (the first attempt was wrong for conditions, comments, class names and classes in the board file):
``verify_board`` asks KiCad with one more run, whose rules file ends in ``SHORT_RULE``. The last matching rule wins, so that
run looks for shorts whatever net classes and rules set. Only a local clearance on a pad, footprint or zone outranks it:
a scratch copy that holds one KiCad reports no short with (``odd_local_clearance``) loses its local clearances.
``clearances_are_plain`` says when the run is not needed.

Measured with kicad-cli 10.0.9 (tests/test_verify_board_muted_checks.py): a severity in the ``.kicad_pro`` other than
``ignore`` and ``warning`` counts as ``error``; the last ``(severity ..)`` of a rule wins; ``exclusion`` leaves the
finding an error.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from boardproof import dru, write_layer

# Every check of KiCad 10.0.9 with its default severity, as KiCad writes them into a new .kicad_pro.
KICAD_DEFAULTS: dict[str, str] = {
    **dict.fromkeys((
        "annular_width", "clearance", "copper_edge_clearance", "courtyards_overlap", "creepage",
        "diff_pair_gap_out_of_range", "diff_pair_uncoupled_length_too_long", "drill_out_of_range", "footprint",
        "hole_clearance", "invalid_outline", "item_on_disabled_layer", "items_not_allowed", "length_out_of_range",
        "malformed_courtyard", "microvia_drill_out_of_range", "npth_inside_courtyard", "pth_inside_courtyard",
        "shorting_items", "skew_out_of_range", "solder_mask_bridge", "starved_thermal", "text_on_edge_cuts",
        "through_hole_pad_without_hole", "too_many_vias", "track_angle", "track_on_post_machined_layer",
        "track_segment_length", "track_width", "tracks_crossing", "unconnected_items", "unresolved_variable",
        "zones_intersect",
    ), "error"),
    **dict.fromkeys((
        "connection_width", "copper_sliver", "duplicate_footprints", "extra_footprint", "footprint_symbol_field_mismatch",
        "footprint_symbol_mismatch", "hole_to_hole", "holes_co_located", "isolated_copper", "lib_footprint_issues",
        "lib_footprint_mismatch", "mirrored_text_on_front_layer", "missing_footprint", "missing_tuning_profile",
        "net_conflict", "nonmirrored_text_on_back_layer", "padstack", "silk_edge_clearance", "silk_over_copper",
        "silk_overlap", "text_height", "text_thickness", "track_dangling", "via_dangling",
    ), "warning"),
    **dict.fromkeys((
        "footprint_filters_mismatch", "footprint_type_mismatch", "missing_courtyard", "track_not_centered_on_via",
        "tuning_profile_track_geometries",
    ), "ignore"),
}
# Checks a project cannot lower (KiCad has no severity setting for them); a .kicad_dru rule can.
_RULE_ONLY = ("via_diameter", "assertion_failure")

_BODY = "judges the part's body outline, not copper"
_TEXT = "judges a text"
_BY_DEFAULT = "KiCad's own default is {}: asking for error would refuse every project with KiCad's defaults"
# The checks that may be lowered, each with the reason. All others are copper checks: KiCad's default is error and
# they judge copper, holes, solder mask openings, the board edge or an electrical property of a net.
LEFT_OUT: dict[str, str] = {
    "courtyards_overlap": _BODY,
    "malformed_courtyard": _BODY,
    "npth_inside_courtyard": _BODY,
    "pth_inside_courtyard": _BODY,
    "text_on_edge_cuts": _TEXT,
    "unresolved_variable": _TEXT,
    "assertion_failure": "a check the project itself adds with a rule; none of KiCad's checks depends on it",
    **{check: _BY_DEFAULT.format(level) for check, level in KICAD_DEFAULTS.items() if level != "error"},
    **dict.fromkeys(("missing_footprint", "extra_footprint", "duplicate_footprints", "net_conflict"),
                    "judged by schematic_parity (issue 592): a finding fails and an ignored check is refused while parity is required"),
}
COPPER_CHECKS = frozenset({*KICAD_DEFAULTS, *_RULE_ONLY} - LEFT_OUT.keys())

# The .kicad_dru constraints whose check is in LEFT_OUT. A constraint not named here counts as a copper check.
OTHER_CONSTRAINTS = frozenset({
    "assertion", "connection_width", "courtyard_clearance", "hole_to_hole", "silk_clearance", "text_height",
    "text_thickness", "via_dangling",
})

_RANK = {"ignore": 0, "warning": 1, "error": 2}
# KiCad allows about 0.0005 mm less than the clearance (measured), so touching copper goes unreported at 0.0004 mm, and a
# zone can end 0.0005 mm beyond a tiny one. At 0.01 mm every gap up to 0.009 mm is reported; no fab holds such a gap.
_SMALLEST_MM = 0.01
_LARGEST_MM = 1000  # KiCad holds lengths as 32-bit nanometres: at 2200 mm it reports no short (measured)
# One rule: when its track width or hole size fires, KiCad has read its clearance too.
SHORT_RULE_NAME = "boardproof_probe_short"
SHORT_RULE = (f'(rule "{SHORT_RULE_NAME}" (constraint clearance (min {_SMALLEST_MM}mm)) (constraint track_width (min 1000mm)) '
              "(constraint hole_size (min 1000mm)))")
_SHORTS = ("shorting_items", "tracks_crossing", "zones_intersect")
_COMMENT_LINE = re.compile(r"(?:^|[\r\n])\s*#")  # KiCad skips such a line of a board file, and never writes one
_PAD_SHAPES = ("outline", "convexhull")
_LOCAL_CLEARANCE = re.compile(r"\(\s*clearance\s+([^\s()]+)\s*\)")
_NO_RULES = re.compile(r"\s*(?:\(version\s+[0-9]+\)\s*)?")
_VARIABLE = re.compile(r"\$\{([^${}]*)\}")
_NO_PASS = "a PASS needs it at error"
_DROPPED = "KiCad ignores the whole .kicad_dru because of a defect in it, so none of its rules was checked"


def is_copper_finding(finding: dict) -> bool:
    return finding.get("type") in COPPER_CHECKS


def is_short(finding: dict) -> bool:
    """Whether a finding of the run with ``SHORT_RULE`` says that copper of two nets touches or lies closer than
    0.009 mm (a zone poured at a clearance of zero ends 0.0005 mm from the other net)."""
    return finding.get("type") in _SHORTS or (
        finding.get("type") == "clearance" and SHORT_RULE_NAME in str(finding.get("description")))


def _plain(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and _SMALLEST_MM <= value <= _LARGEST_MM


def odd_local_clearance(token: str) -> bool:
    """Whether KiCad may report no short under this ``(clearance ..)`` of the board file. 0 sets nothing (measured);
    ``outline`` and ``convexhull`` are the zone shape of a custom pad, not a length."""
    if token in _PAD_SHAPES:
        return False
    try:
        value = float(token.strip('"'))
    except ValueError:
        return True
    return value != 0 and not _plain(value)


def drop_local_clearances(scratch: Path) -> None:
    """Remove every local clearance from a SCRATCH copy that has an odd one, so that ``SHORT_RULE`` holds for every pair
    and is the source KiCad names; the stored fill stays as it is."""
    text = scratch.read_text(encoding="utf-8")
    if _COMMENT_LINE.search(text):
        raise ValueError("the board file has a comment line, which can hide a clearance; save the board once in KiCad")
    if not any(odd_local_clearance(token) for token in _LOCAL_CLEARANCE.findall(text)):
        return
    root = write_layer.load(scratch)
    nodes = [root]
    while nodes:
        node = nodes.pop()
        for child in [child for child in node.children if not child.is_atom]:
            if child.name == "clearance" and child.get_string(0) not in _PAD_SHAPES:
                node.remove(child)
            else:
                nodes.append(child)
    write_layer.save(root, scratch)


def has_rules(raw: str | None) -> bool:
    """Whether the .kicad_dru holds anything beyond ``(version N)``; a comment counts, because a variable or a lone CR in
    it can hold a rule for KiCad."""
    return raw is not None and _NO_RULES.fullmatch(raw) is None


def clearances_are_plain(rules: dict[str, Any], raw: str | None, board_text: str) -> bool:
    """True only when none of the settings known to hide a short is there: no custom rule, no tuning profile, no net class
    in the board file (KiCad 5), no comment line there, no odd local clearance, and every value that sets a clearance in the project absent or
    between ``_SMALLEST_MM`` and ``_LARGEST_MM`` (a board minimum of 0 is KiCad's default)."""
    classes = rules["net_settings"].get("classes")
    return (
        not has_rules(raw)
        and rules["tuning_profiles"] == {}
        and _COMMENT_LINE.search(board_text) is None
        and re.search(r"\(\s*net_class\b", board_text) is None
        and not any(odd_local_clearance(token) for token in _LOCAL_CLEARANCE.findall(board_text))
        and (rules["constraints"].get("min_clearance", 0) == 0 or _plain(rules["constraints"]["min_clearance"]))
        and isinstance(classes, list)
        and all(isinstance(c, dict) and all(c.get(key) is None or _plain(c[key]) for key in ("clearance", "diff_pair_gap"))
                for c in classes)
    )


def project_checks(severities: dict[str, Any], reports: list[dict]) -> tuple[list[dict], list[str]]:
    """``(lowered, reasons)`` of the project's severities. What is ignored comes from KiCad's own reports
    (``ignored_checks``), the rest from the project file."""
    lowered: list[dict] = []
    reasons: list[str] = []
    if any(not isinstance(report.get("ignored_checks"), list) for report in reports):
        reasons.append("a DRC report has no ignored_checks: which checks were switched off is not known")
    ignored = {str(entry.get("key", "?")) for report in reports for entry in report.get("ignored_checks") or []}
    ignored |= {check for check in KICAD_DEFAULTS if severities.get(check) == "ignore"}
    for check, default in sorted(KICAD_DEFAULTS.items()):
        severity = "ignore" if check in ignored else "warning" if severities.get(check) == "warning" else default
        if _RANK[severity] >= _RANK[default]:
            continue
        lowered.append({"check": check, "severity": severity, "kicad_default": default, "set_by": "project"})
        if check in COPPER_CHECKS:
            reasons.append(f"the copper check {check} is set to {severity} in the project's rule severities: {_NO_PASS}")
    for check in sorted(ignored - KICAD_DEFAULTS.keys()):
        lowered.append({"check": check, "severity": "ignore", "kicad_default": None, "set_by": "project"})
        reasons.append(f"KiCad ignores the check {check}, which boardproof does not know: it may be a copper check")
    return lowered, reasons


def _expanded(text: str, variables: dict[str, Any]) -> str:
    """KiCad expands ``${NAME}`` in the whole file, comments included, before it reads the rules."""
    return _VARIABLE.sub(lambda m: v if isinstance(v := variables.get(m.group(1)), str) else m.group(0), text)


def _states_zero(constraint: list) -> bool:
    """Whether a clearance constraint plainly states a minimum too small for KiCad to report a short."""
    for part in constraint[2:]:
        if isinstance(part, list) and len(part) > 1 and dru.atom(part[0]) == "min":
            mm = dru._constraint(["constraint", "clearance", part]).min_mm
            if str(part[1]).startswith("-") or (mm is not None and mm < _SMALLEST_MM):
                return True
    return False


def _not_loaded(reports: list[dict], loading: dict, raw: str | None) -> str | None:
    """Why the run with ``SHORT_RULE`` does not show that KiCad reads the rules file, or None when it does."""
    if loading["loaded"]:
        return None
    ignored = {entry.get("key") for report in reports for entry in report.get("ignored_checks") or []}
    muted = sorted(ignored & {"track_width", "drill_out_of_range"})  # the checks the probe rules use
    if loading["loaded"] is None or muted or not has_rules(raw):
        why = f"the project ignores {' and '.join(muted)}" if muted else loading["reason"]
        return f"it could not be shown that KiCad reads the design rules and looks for every short ({why})"
    return _DROPPED


def rules_file(raw: str | None, variables: dict[str, Any], loaded: bool | None = None) -> tuple[list[dict] | None, list[str], list[str]]:
    """``(lowered, reasons, rules with a clearance of zero)`` of the .kicad_dru text: every rule with a severity below
    error is named, None when they could not be read. ``loaded``: whether KiCad is known to read the file."""
    if raw is None:
        return [], [], []
    text = _expanded(raw, variables)
    if "${" in text:
        return None, ["the .kicad_dru uses a variable the project does not set to a plain text: a muted check cannot be ruled out"], []
    problems = dru.parse(text)[2]
    who = "KiCad reads the .kicad_dru but boardproof cannot" if loaded else "KiCad may ignore the whole .kicad_dru"
    if any(type(p) is not dru.Unread for p in problems):
        return None, [f"{who}, so its rules could not be judged: {'; '.join(problems)}"], []
    lowered: list[dict] = []
    # A value, word or condition that is only not read hides no severity, but KiCad must be known to read the file (issue 571).
    reasons = [f"{who}: {'; '.join(problems)}"] if problems and not loaded else []
    zero: list[str] = []
    for node in (node for node in dru.tokenize(text) if dru.atom(node[0]) == "rule"):
        name = f"rule {dru.render(node[1])}"
        parts = {key: [part for part in node[2:] if dru.atom(part[0]) == key] for key in ("severity", "constraint")}
        kinds = [str(part[1]) for part in parts["constraint"]]
        below = [str(part[1]) for part in parts["severity"] if part[1] not in ("error", "exclusion")]
        if below:
            lowered += [{"check": kind, "severity": below[-1], "kicad_default": None, "set_by": name} for kind in kinds or ["?"]]
            copper = [kind for kind in kinds if kind not in OTHER_CONSTRAINTS]
            if copper or not kinds:
                reasons.append(f"{name} of the .kicad_dru has severity {below[-1]} on a copper check "
                               f"({', '.join(copper) or 'no constraint read'}): {_NO_PASS}")
        if any(part[1] == "clearance" and _states_zero(part) for part in parts["constraint"]):
            zero.append(name)
    return lowered, reasons, zero


def _zero_setters(net_settings: dict, zero_rules: list[str]) -> list[str]:
    """The rules and net classes that set a clearance too small for KiCad to report a short."""
    classes = [f"net class {c.get('name')}" for c in net_settings.get("classes") or []
               if type(c.get("clearance")) in (int, float) and c["clearance"] < _SMALLEST_MM]
    return [*zero_rules, *classes]


def zero_note(net_settings: dict, zero_rules: list[str]) -> list[str]:
    named = _zero_setters(net_settings, zero_rules)
    return [f"a clearance below {_SMALLEST_MM} mm is set by {', '.join(named)}: KiCad may report no short there on its own, so shorts were looked "
            f"for in an extra run with a clearance of {_SMALLEST_MM} mm"] if named else []


def note(lowered: list[dict]) -> list[str]:
    """One line for the answer's notes, or none."""
    if not lowered:
        return []
    named = ", ".join(f"{entry['check']} {entry['severity']}" + ("" if entry["set_by"] == "project" else f" ({entry['set_by']})")
                      for entry in lowered)
    return [f"checks below KiCad's default severity, whose findings are missing or only warnings: {named}"]


# --- what a finding list was not asked for (issue 782): ERC, and a single DRC run --------------------

# Every ERC check of KiCad 10 that a project can set, with its default (ERC_SETTINGS; tests/test_switched_off_checks.py asks
# kicad-cli which keys there are and which are off).
ERC_DEFAULTS: dict[str, str] = {
    **dict.fromkeys((
        "bus_definition_conflict", "bus_entry_needed", "bus_to_bus_conflict", "bus_to_net_conflict", "different_unit_footprint",
        "different_unit_net", "duplicate_reference", "duplicate_sheet_names", "extra_units", "hier_label_mismatch",
        "label_dangling", "missing_power_pin", "pin_not_connected", "pin_not_driven", "power_pin_not_driven", "unannotated",
        "undefined_netclass", "unit_value_mismatch", "unresolved_variable", "wire_dangling",
    ), "error"),
    **dict.fromkeys((
        "endpoint_off_grid", "field_name_whitespace", "footprint_link_issues", "ground_pin_not_ground",
        "isolated_pin_label", "label_multiple_wires", "lib_symbol_issues", "lib_symbol_mismatch", "missing_bidi_pin",
        "missing_input_pin", "missing_unit", "multiple_net_names", "net_not_bus_member", "no_connect_connected",
        "no_connect_dangling", "pin_to_pin", "same_local_global_label", "same_local_global_power", "similar_label_and_power",
        "similar_labels", "similar_power", "stacked_pin_name", "unconnected_wire_endpoint",
    ), "warning"),
    **dict.fromkeys(("footprint_filter", "four_way_junction", "simulation_model_issue", "single_global_label"), "ignore"),
}
_PIN_TYPES = ("input", "output", "bidirectional", "tri_state", "passive", "free", "unspecified", "power_in", "power_out",
              "open_collector", "open_emitter", "no_connect")
# KiCad's default pin conflict map, a row per pin type: 0 nothing, 1 warning, 2 error.
ERC_PIN_MAP = tuple(tuple(int(c) for c in row) for row in (
    "000000100002", "020100102222", "000000101012", "010000112112", "000000100002", "000000000002",
    "111110111112", "000100100002", "021200102222", "020100102002", "021100102002", "222222222222"))


def _project_json(project: Path) -> dict:
    """The ``.kicad_pro``, {} when there is none (KiCad's defaults apply). Raises when it cannot be read."""
    if not project.exists():
        return {}
    data = json.loads(project.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("it does not hold an object")
    return data


def _section(data: dict, *keys: str) -> dict:
    for key in keys:
        data = data.get(key, {})
        if not isinstance(data, dict):
            raise ValueError(f"{key} is not an object")
    return data


def _weaker_pin_map(erc: dict) -> list[dict]:
    """The cells of the project's pin conflict map that report less than KiCad's default. No report lists them."""
    matrix = erc.get("pin_map")
    if matrix is None:
        return []
    size = len(_PIN_TYPES)
    if not (isinstance(matrix, list) and len(matrix) == size and all(isinstance(r, list) and len(r) == size for r in matrix)):
        raise ValueError("erc.pin_map is not KiCad's 12 by 12 table")
    weaker = []
    for i, row in enumerate(matrix):
        for j, value in enumerate(row):
            if value == ERC_PIN_MAP[i][j] and type(value) is int:
                continue
            if type(value) is not int or value not in (0, 1, 2):
                raise ValueError(f"erc.pin_map holds {value!r}, whose effect is not known")
            if value < ERC_PIN_MAP[i][j]:
                weaker.append({"pins": [_PIN_TYPES[i], _PIN_TYPES[j]], "severity": ("ignore", "warning")[value],
                               "kicad_default": ("ignore", "warning", "error")[ERC_PIN_MAP[i][j]]})
    return weaker


def switched_off(defaults: dict[str, str], severities: dict[str, Any], report: dict) -> tuple[list[dict], list[dict], list[str]]:
    """``(lowered_checks, off_by_default, reasons)`` of one report: every check below KiCad's default and every check that
    is off by default, by name, with KiCad's description where the report gives one. A report without its list gives a reason."""
    listed = report.get("ignored_checks")
    reasons: list[str] = []
    if not (isinstance(listed, list) and all(isinstance(e, dict) and isinstance(e.get("key"), str) for e in listed)):
        reasons.append("the report has no readable ignored_checks: which checks were switched off is not known")
        listed = []
    described = {e["key"]: str(e.get("description", "")) for e in listed}
    lowered, off = [], []
    for check in sorted({*defaults, *described}):
        default = defaults.get(check)
        severity = severities.get(check)
        severity = "ignore" if check in described or severity == "ignore" else "warning" if severity == "warning" else default
        entry = {"check": check, **({"description": described[check]} if check in described else {})}
        if default is None or _RANK[severity] < _RANK[default]:
            lowered.append({**entry, "severity": severity, "kicad_default": default, "set_by": "project"})
        elif default == "ignore" and severity == "ignore":
            off.append(entry)
    return lowered, off, reasons


def erc_settings(sch_path: str | Path, report: dict) -> dict[str, Any]:
    """What KiCad's ERC of ``sch_path`` did not report because of a setting: ``lowered_checks``, ``off_by_default`` and, when
    it cannot be told, ``incomplete_reasons``."""
    erc: dict = {}
    problem: list[str] = []
    severities: dict = {}
    weaker: list[dict] = []
    project = Path(sch_path).with_suffix(".kicad_pro")
    try:
        erc = _section(_project_json(project), "erc")
        severities = _section(erc, "rule_severities")
        weaker = _weaker_pin_map(erc)
    except (OSError, ValueError) as exc:
        problem = [f"the settings in {project.name} could not be judged: {exc}"]
    lowered, off, reasons = switched_off(ERC_DEFAULTS, severities, report)
    lowered += [{"check": "pin_to_pin", **cell, "set_by": "the project's pin conflict map"} for cell in weaker]
    reasons += problem
    return {"lowered_checks": lowered, "off_by_default": off, **({"incomplete_reasons": reasons} if reasons else {})}


def drc_settings(pcb_path: str | Path, report: dict, board_text: str) -> dict[str, Any]:
    """``erc_settings`` for one DRC run of ``pcb_path``: the project's severities and the .kicad_dru's too. A clearance
    that hides a short (no run with ``SHORT_RULE`` here) is named under ``shorts_not_ruled_out``."""
    board = Path(pcb_path)
    severities: dict = {}
    net_settings: dict = {}
    problem: list[str] = []
    by_rule: list[dict] = []
    hidden: list[str] = []
    try:
        data = _project_json(board.with_suffix(".kicad_pro"))
        severities = _section(data, "board", "design_settings", "rule_severities")
        net_settings = _section(data, "net_settings")
        minimum = _section(data, "board", "design_settings", "rules").get("min_clearance", 0)
        if minimum != 0 and not _plain(minimum):
            hidden.append(f"the board's minimum clearance is {minimum!r}")
        rules = board.with_suffix(".kicad_dru")
        found, why, zero = rules_file(rules.read_text(encoding="utf-8") if rules.exists() else None, _section(data, "text_variables"))
        if found is None:
            problem += why
        by_rule = found or []
        if named := _zero_setters(net_settings, zero):
            hidden.append(f"a clearance below {_SMALLEST_MM} mm is set by {', '.join(named)}: KiCad may report no short there, "
                          "and only verify_board looks past it")
        if any(odd_local_clearance(token) for token in _LOCAL_CLEARANCE.findall(board_text)):
            hidden.append("a pad, footprint or zone has a local clearance near zero or out of range: KiCad may report no short there")
    except Exception as exc:  # noqa: BLE001 - settings that cannot be judged are never clean
        problem.append(f"the project's rule settings could not be judged ({type(exc).__name__}: {exc})")
    lowered, off, reasons = switched_off(KICAD_DEFAULTS, severities, report)
    reasons += problem
    return {"lowered_checks": [*lowered, *by_rule], "off_by_default": off,
            **({"shorts_not_ruled_out": hidden} if hidden else {}), **({"incomplete_reasons": reasons} if reasons else {})}


def excluded_findings(path: str | Path, kind: str, report: dict, severity_all: bool) -> dict[str, Any]:
    """The number of findings the user has excluded. With all severities KiCad lists each one, marked ``excluded``; without,
    it leaves them out, and ``excluded_not_listed`` is the number of exclusions the project holds (None when not readable)."""
    if severity_all:
        entries = [*(report.get("violations") or []), *(report.get("unconnected_items") or []), *(report.get("schematic_parity") or [])]
        entries += [v for sheet in report.get("sheets") or [] for v in sheet.get("violations") or []]
        return {"excluded_count": sum(v.get("excluded") is True for v in entries)}
    try:
        data = _project_json(Path(path).with_suffix(".kicad_pro"))
        holder = _section(data, "board", "design_settings") if kind == "pcb" else _section(data, "erc")
        held = holder.get("drc_exclusions" if kind == "pcb" else "erc_exclusions", [])
        count = len(held) if isinstance(held, list) else None
    except (OSError, ValueError):
        count = None
    return {"excluded_not_listed": count}


def judge(
    rules: dict[str, Any], reports: list[dict], raw: str | None, variables: dict[str, Any], loading: dict | None,
) -> tuple[list[dict] | None, list[str], list[str]]:
    """``(lowered, reasons, notes)`` for the rules a board was graded against (``verify_board._current_rules``).
    ``loading`` is what the run with ``SHORT_RULE`` found, None when there was none. ``lowered`` is None when the settings
    could not be read."""
    try:
        by_project, reasons = project_checks(rules["rule_severities"], reports)
        why = _not_loaded(reports, loading, raw) if loading is not None else None
        loaded = loading["loaded"] if loading is not None else None
        by_rule, rule_reasons, zero = rules_file(raw, variables, loaded) if why != _DROPPED else ([], [], [])
        notes = [*note([*by_project, *(by_rule or [])]), *(zero_note(rules["net_settings"], zero) if loaded else [])]
        lowered = None if by_rule is None else [*by_project, *by_rule]
        return lowered, [*reasons, *([why] if why else []), *rule_reasons], notes
    except Exception as exc:  # noqa: BLE001 - fail closed: rules that cannot be judged are never clean
        return None, [f"whether a copper check is muted could not be judged ({type(exc).__name__}: {exc})"], []
