"""Read a board's OWN design rules — netclasses, project constraints, `.kicad_dru`.

This is the concrete fix for archived backlog P1-18: before this module, every
verification tool checked geometry against hardcoded literals
(``clearance_mm=0.2`` etc.), so a "clean" result was clean against numbers
nobody involved in the design had chosen.

Three real sources, all of which KiCad itself consults:

1. ``<board>.kicad_pro`` → ``board.design_settings.rules`` — KiCad's
   *built-in* minimum constraints (``min_clearance``, ``min_track_width``,
   ``min_via_diameter``, ...).
2. ``<board>.kicad_pro`` → ``net_settings.classes`` — the netclasses. KiCad's
   ``clearance`` DRC test measures against the *applied netclass* clearance,
   not against ``min_clearance``, so this is usually the number that
   actually decides pass/fail.
3. ``<board>.kicad_dru`` — custom rules. KiCad applies the **most
   restrictive** of built-in and custom rules, which is the resolution this
   module reproduces.

This module holds no parser. ``.kicad_pro`` is loaded via
``boardproof.rule_files.load_applied``, which refuses a value KiCad does not apply
as written (issue 652); ``.kicad_dru`` via ``rule_files.load_custom``, whose reader is
``boardproof.dru.parse``: it takes lengths in mm, mil and in as KiCad does and names what
it does not read (issue 660).

Deliberate non-use of an available helper: ``kicad_tools.core.project_file``
also exposes ``get_netclass_definitions()``/``get_net_settings()``, but both
*fabricate and insert* a stock KiCad ``Default`` netclass (clearance 0.2,
track 0.25, via 0.6/0.3) when the project declares none. That invented data
is indistinguishable from a real board declaration once returned, which is
precisely the false-evidence failure this module exists to prevent — so
netclasses are read straight off the loaded dict instead, and "the project
declares no netclasses" stays visible as an empty list.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from pathlib import Path
from typing import Any

# KiCad's own fallback minimums, used only when no board source states a
# value. These are the literals the verification tools used to hardcode
# unconditionally; they are still the last resort, but now they are labelled
# as such in every result instead of masquerading as the design's rules.
BUILTIN_DEFAULTS: dict[str, float] = {
    "clearance_mm": 0.2,
    "courtyard_margin_mm": 0.25,
    "edge_clearance_mm": 0.3,
    "hole_to_hole_mm": 0.5,
}

# `.kicad_pro` -> board.design_settings.rules keys, mapped to canonical names.
#
# `min_via_annular_width` feeds BOTH ring rows (issue 331), despite its name: KiCad 10.0.7
# turns it into the unconditioned "board setup constraints" ANNULAR_WIDTH_CONSTRAINT
# (pcbnew/drc/drc_engine.cpp, loadImplicitRules, lines 173-189), which
# drc_test_provider_annular_width.cpp evaluates on vias and PTH pads alike (lines 374-404).
# Measured: pic_programmer, no vias, setting 0.29 mm gives 9 annular_width errors on PTH pads.
# Archived backlog P1-23 had mapped it to the via row only; that dropped a real bound on PTH
# pads, so a low setting could read ok against the fab's PTH floor.
#
# `min_silk_clearance` is deliberately NOT mapped (issue 326): KiCad applies it to silk against
# silk only (pcbnew/drc/drc_engine.cpp, DRC_ENGINE::loadImplicitRules: the "board setup
# constraints silk" rule has m_LayerCondition {F.SilkS, B.SilkS}, and
# drc_test_provider_silk_clearance.cpp, Run, evaluates SILK_CLEARANCE_CONSTRAINT on the other
# item's layer). The fab's figure is silk to pad, so comparing the two raised a silk-to-silk
# rule the fab never asked for. The raw value stays under `project_rules_raw`.
_PROJECT_RULE_KEYS: dict[str, str] = {
    "min_clearance": "clearance_mm",
    "min_track_width": "track_width_mm",
    "min_via_diameter": "via_diameter_mm",
    "min_via_hole": "via_drill_mm",
    "min_via_annular_width": "via_annular_ring_mm",
    "min_through_hole_diameter": "through_hole_diameter_mm",
    "min_hole_to_hole": "hole_to_hole_mm",
    "min_copper_edge_clearance": "edge_clearance_mm",
    "min_text_height": "text_height_mm",
    "min_text_thickness": "text_thickness_mm",
}
# Project rule keys that feed a second row besides their _PROJECT_RULE_KEYS row (issue 331).
_PROJECT_RULE_ALSO: dict[str, str] = {"min_via_annular_width": "annular_ring_mm"}


def _project_rule_rows() -> list[tuple[str, str]]:
    return [*_PROJECT_RULE_KEYS.items(), *_PROJECT_RULE_ALSO.items()]

# `.kicad_pro` -> net_settings.classes[*] keys, mapped to canonical names.
_NETCLASS_KEYS: dict[str, str] = {
    "clearance": "clearance_mm",
    "track_width": "track_width_mm",
    "via_diameter": "via_diameter_mm",
    "via_drill": "via_drill_mm",
}

# `.kicad_dru` constraint types, mapped to canonical names. Only the
# dimensional families are mapped; length/skew/via-count/disallow/assertion
# rules are still reported raw under `custom_rules`, they just don't
# contribute to a single-scalar geometry minimum.
#
# `annular_width` and `hole_size` apply to vias and PTH pads alike in KiCad; the rows below are
# only their default, and `_dru_canonical` picks the rows from the rule's condition (issue 319).
#
# archived backlog P1-24 (found on a real board): `hole_to_hole` and
# `hole_clearance` are two distinct, real KiCad DRU constraint types —
# `hole_to_hole` is hole-to-hole (pad/via perimeter) spacing, `hole_clearance`
# is copper-to-hole clearance (e.g. "track to PTH hole perimeter"). This
# table previously mapped `hole_clearance` to `hole_to_hole_mm` and had no
# entry for the real `hole_to_hole` type at all — the exact rule-matching bug
# the ticket describes, reproduced not by matching on rule *name* (this
# module never did that) but by conflating two constraint *types* in this
# table. `hole_clearance` is deliberately left unmapped here (no `None`
# entry needed — a missing key already means "not mapped"): there is no
# existing single-scalar canonical bucket for "copper to hole clearance" in
# this project's rule set, and inventing one is out of this fix's scope.
# Unmapped constraint types are still visible, raw, under `custom_rules`.
_DRU_CONSTRAINT_KEYS: dict[str, str] = {
    "clearance": "clearance_mm",
    "track_width": "track_width_mm",
    "via_diameter": "via_diameter_mm",
    "hole_size": "via_drill_mm",
    "annular_width": "via_annular_ring_mm",
    "hole_to_hole": "hole_to_hole_mm",
    "edge_clearance": "edge_clearance_mm",
    "silk_clearance": "silk_clearance_mm",
    "courtyard_clearance": "courtyard_margin_mm",
    "text_height": "text_height_mm",
    "text_thickness": "text_thickness_mm",
}

_MM_PER_MIL = 0.0254
_MM_PER_INCH = 25.4


class BoardRulesError(RuntimeError):
    """Raised when a board's rule sources exist but could not be read."""


def _to_mm(raw: Any) -> float | None:
    """Normalise a KiCad rule value (``0.2``, ``"0.2mm"``, ``"8mil"``) to mm."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    for suffix, scale in (("mm", 1.0), ("mil", _MM_PER_MIL), ("in", _MM_PER_INCH)):
        if text.endswith(suffix):
            try:
                return float(text[: -len(suffix)]) * scale
            except ValueError:
                return None
    try:
        return float(text)
    except ValueError:
        return None


def _positive(value: float | None) -> float | None:
    """Treat 0.0 / negative / missing as *unspecified*.

    KiCad writes ``0.0`` into ``design_settings.rules`` for constraints the
    user never set (the ``simple_led`` fixture in this repo has
    ``min_copper_edge_clearance: 0.0``). Taking that literally would silently
    disable a check, which is worse than falling back to a labelled default.
    """
    if value is None:
        return None
    return value if value > 0 else None


@dataclass(frozen=True)
class ResolvedRule:
    """One canonical rule, its value, and where that value actually came from."""

    name: str
    value_mm: float | None
    source: str
    candidates: dict[str, float]

    def to_dict(self) -> dict:
        return {
            "value_mm": self.value_mm,
            "source": self.source,
            "candidates_mm": dict(self.candidates),
        }


def find_rule_files(pcb_path: str | Path) -> tuple[Path | None, Path | None]:
    """Locate the sibling ``.kicad_pro`` / ``.kicad_dru`` for a board.

    KiCad itself resolves both by same-directory, same-basename convention
    (``kicad-cli pcb drc`` auto-loads ``<board>.kicad_pro``), so this
    mirrors that rather than inventing a search path.
    """
    board = Path(pcb_path)
    pro = board.with_suffix(".kicad_pro")
    dru = board.with_suffix(".kicad_dru")
    return (pro if pro.is_file() else None, dru if dru.is_file() else None)


def read_project_rules(project_path: str | Path) -> tuple[dict[str, Any], list[dict], Any]:
    """Read ``design_settings.rules`` and ``net_settings.classes`` from a `.kicad_pro`.

    Returns ``(raw_rules, netclasses, raw_defaults)``; missing rules or defaults come back
    empty, never fabricated. Raises ``BoardRulesError`` with the reason of
    ``rule_files.load_applied`` for a file that is unreadable, states no net classes or
    holds a value KiCad is not shown to apply as written (issue 652). ``raw_defaults`` is
    passed on as it stands: KiCad's values for new items, which no rule here is read from.
    """
    from boardproof import rule_files  # lazy: this package is imported without the write layer

    data, why = rule_files.load_applied(Path(project_path))
    if data is None:
        raise BoardRulesError(why)
    design_settings = data.get("board", {}).get("design_settings", {})
    return dict(design_settings.get("rules", {})), data["net_settings"]["classes"], design_settings.get("defaults") or {}


# KiCad 10.0.7 PCB_LAYER_ID enum names (the names drc_rule_parser.cpp parseLayer matches against).
_KICAD_LAYER_NAMES: tuple[str, ...] = (
    "F.Cu", *(f"In{i}.Cu" for i in range(1, 31)), "B.Cu",
    "F.Adhes", "B.Adhes", "F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "F.Mask", "B.Mask",
    "Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Edge.Cuts", "Margin",
    "F.CrtYd", "B.CrtYd", "F.Fab", "B.Fab", *(f"User.{i}" for i in range(1, 46)), "Rescue",
)
# Layers drc_test_provider_silk_clearance.cpp (KiCad 10.0.7, Run, the layerPairs list) never pairs with
# silk: each silk layer is paired with its side's SilkS, Mask, Adhes, Paste, CrtYd, Fab and outer Cu,
# plus Edge.Cuts and Margin, and EvalRules gets that second layer. A pad may carry any of those (the
# board file parser accepts any known layer name in a pad's layer list), so only these are excluded.
# This exclusion is for silk to pad only: drc_test_provider_edge_clearance.cpp tests silk to Edge.Cuts
# with UNDEFINED_LAYER, so a rule on any layer enabled on the board acts there (why a Dwgs.User rule,
# enabled on attiny1616, raised silk_edge_clearance markers). Dwgs.User still counts, conservatively.
_SILK_NEVER_PAIRED = frozenset(
    {*(f"In{i}.Cu" for i in range(1, 31)), "Cmts.User", "Eco1.User", "Eco2.User",
     *(f"User.{i}" for i in range(1, 46)), "Rescue"}
)


def _silk_layer_reaches_pads(layer: str) -> bool:
    """Whether a `.kicad_dru` `(layer ...)` may be evaluated against a pad (KiCad 10.0.7 parseLayer).

    `outer` is the outer copper, `inner` the inner copper; any other string is a wxString::Matches
    wildcard (`*` any run, `?` one character, whole name, case sensitive) against each canonical
    layer name, as kicad-cli does (the GUI also matches user layer names). Only a layer set made up
    entirely of layers the silk test never pairs feeds no row; everything else counts, including a
    string that matches no canonical name (it may be a user layer name): unknown is never pass, and
    counting risks only a false alarm.
    """
    if layer in ("outer", "inner"):
        return layer == "outer"
    pattern = re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in layer), re.S)
    matched = {name for name in _KICAD_LAYER_NAMES if pattern.fullmatch(name)}
    return not matched or not matched <= _SILK_NEVER_PAIRED


def _dru_canonical(ctype: str | None, condition: str | None, layer: str | None) -> list[str]:
    """The canonical rows a `.kicad_dru` constraint applies to; empty when its target is not proven.

    `hole_size` and `annular_width` are one constraint each for vias and PTH pads in KiCad
    (pcbnew/drc/drc_test_provider_annular_width.cpp, Run, evaluates ANNULAR_WIDTH_CONSTRAINT on
    both), so the condition decides the rows (issue 319): `A.Type == 'Pad'` the PTH row only,
    `A.Type == 'Via'` the via row only, no hole-kind test both; a condition that cannot be mapped
    feeds neither. A `silk_clearance` rule counts toward silk to pad unless its layer is one the silk
    test never pairs with silk (inner copper, user layers but Dwgs.User; issue 333, `_silk_layer_reaches_pads`).
    """
    if ctype in ("hole_size", "annular_width"):
        from .compare import _hole_targets  # lazy: compare imports this module

        kinds, unsure = _hole_targets(condition)
        rows = (("via", "via_drill_mm"), ("pad_pth", "pth_drill_mm")) if ctype == "hole_size" else (
            ("via", "via_annular_ring_mm"), ("pad_pth", "annular_ring_mm"))
        return [] if unsure else [row for kind, row in rows if kind in kinds]
    if ctype == "silk_clearance" and layer is not None and not _silk_layer_reaches_pads(layer):
        return []
    canonical = _DRU_CONSTRAINT_KEYS.get(ctype or "")
    return [canonical] if canonical else []


def zero_project_rules(project_rules: dict[str, Any], netclasses: list[dict] = ()) -> dict[str, list[str]]:
    """Canonical rows whose project rule the board declares as 0 (KiCad: no constraint), issue 326.

    Exception (issue 339): a 0 ``min_clearance`` is not a zero rule when a net class declares a
    positive clearance, because KiCad 10.0.7 ``loadImplicitRules`` sets the net class clearance as
    the checked minimum. Net class track width and via sizes only set the optimum there, so they
    cancel nothing.
    """
    nc_clear = [_to_mm(nc.get("clearance")) for nc in netclasses if nc.get("clearance") is not None]
    clearance_checked = bool(nc_clear) and all(v is not None and v > 0 for v in nc_clear)
    out: dict[str, list[str]] = {}
    for key, canonical in _project_rule_rows():
        value = _to_mm(project_rules.get(key))
        if key == "min_clearance" and clearance_checked:
            continue
        if value is not None and value <= 0:
            out[canonical] = ["board_project_rules"]
    return out


def read_custom_rules(dru_path: str | Path) -> list[dict]:
    """One row per constraint of a ``.kicad_dru``, with the values ``dru.parse`` reads (``rule_files.load_custom``).

    Raises ``BoardRulesError`` with the file and the reason when a value or the structure of it is not read (issue 660).
    A condition that is not read is no reason to in the cases ``load_custom`` names: its rows say why in ``condition_not_read``.
    """
    from boardproof import dru, rule_files  # lazy: this package is imported without the write layer

    custom, why = rule_files.load_custom(Path(dru_path), unread_conditions=True)
    if why is not None:
        raise BoardRulesError(why)
    return [
        {
            "name": rule.name,
            "constraint_type": constraint.kind,
            "min_mm": constraint.min_mm,
            "max_mm": constraint.max_mm,
            "opt_mm": constraint.opt_mm,
            "condition": rule.condition,
            "layer": rule.layer,
            # the rows this rule applies to, the same list effective_rules uses (issue 326)
            "canonical_rule": _dru_canonical(constraint.kind, rule.condition, rule.layer),
            **({"condition_not_read": unread} if (unread := dru.condition_problem(rule.condition or "")) else {}),
        }
        for rule, constraint in custom
    ]


def _netclass_contributions(netclasses: list[dict]) -> dict[str, tuple[float, str]]:
    """Tightest value per canonical rule across every declared netclass.

    The *minimum* across netclasses, not the maximum: it is the smallest
    geometry that may legally appear anywhere on the board, so using it as a
    single scalar for a geometry pre-check cannot produce false positives.
    A stricter netclass being under-checked is fine here — ``pcb_run_drc``
    remains the authoritative per-net check.
    """
    out: dict[str, tuple[float, str]] = {}
    for nc in netclasses:
        nc_name = str(nc.get("name", "?"))
        for key, canonical in _NETCLASS_KEYS.items():
            value = _positive(_to_mm(nc.get(key)))
            if value is None:
                continue
            current = out.get(canonical)
            if current is None or value < current[0]:
                out[canonical] = (value, f"board_netclass:{nc_name}")
    return out


def resolve_effective_rules(
    project_rules: dict[str, Any],
    netclasses: list[dict],
    custom_rules: list[dict],
) -> dict[str, ResolvedRule]:
    """Combine the three board sources into one canonical rule set.

    Resolution is **most-restrictive-wins**, matching KiCad's documented
    behaviour ("the most restrictive of the built-in and custom rules
    applies"). Values of ``0.0`` or missing are treated as *unspecified*
    (see :func:`_positive`), never as "no limit".
    """
    contributions: dict[str, dict[str, float]] = {}

    def add(canonical: str, source: str, value: float | None) -> None:
        value = _positive(value)
        if value is None:
            return
        contributions.setdefault(canonical, {})[source] = value

    for key, canonical in _project_rule_rows():
        add(canonical, "board_project_rules", _to_mm(project_rules.get(key)))

    for canonical, (value, source) in _netclass_contributions(netclasses).items():
        add(canonical, source, value)

    for rule in custom_rules:
        for canonical in _dru_canonical(rule.get("constraint_type"), rule.get("condition"), rule.get("layer")):
            if rule.get("min_mm") is None:
                continue
            label = f"board_custom_rule:{rule.get('name') or rule.get('constraint_type')}"
            existing = contributions.get(canonical, {}).get(label)
            value = float(rule["min_mm"])
            # Several conditioned rules can share a name/type; keep the most
            # restrictive of them, consistent with KiCad's own resolution.
            if existing is None or value > existing:
                add(canonical, label, value)

    resolved: dict[str, ResolvedRule] = {}
    for canonical, candidates in contributions.items():
        source, value = max(candidates.items(), key=lambda kv: kv[1])
        resolved[canonical] = ResolvedRule(
            name=canonical, value_mm=value, source=source, candidates=candidates
        )
    return resolved


_NO_PROJECT = "no sibling .kicad_pro: netclasses and built-in constraints are unknown"


def read_board_project_rules(pcb_path: str | Path) -> dict:
    """The ``.kicad_pro`` part of ``read_board_design_rules``, for a caller that uses no custom rule: a ``.kicad_dru``
    is not opened and says nothing here, so there is no ``effective_rules`` either.

    ``status`` is ``complete``, ``partial`` without a ``.kicad_pro``, or ``incomplete`` with the reason and without any
    rule when ``read_project_rules`` refuses the file.
    """
    board = Path(pcb_path)
    if not board.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    project_path, _dru = find_rule_files(board)
    project_rules: dict[str, Any] = {}
    netclasses: list[dict] = []
    defaults: dict[str, Any] = {}
    if project_path is not None:
        try:
            project_rules, netclasses, defaults = read_project_rules(project_path)
        except Exception as exc:  # noqa: BLE001 - evidence-gated: report, don't raise
            return {"status": "incomplete", "reason": str(exc), "pcb_path": str(board), "project_file": str(project_path),
                    "warnings": [str(exc)]}
    result = {
        "status": "complete" if project_path else "partial",
        "pcb_path": str(board),
        "project_file": str(project_path) if project_path else None,
        "netclass_count": len(netclasses),
        "netclasses": [
            {
                "name": nc.get("name"),
                # canonical, unit-suffixed names (docs/ARCHITECTURE.md tool
                # conventions) rather than KiCad's raw unsuffixed keys
                **{
                    canonical: _to_mm(nc.get(key))
                    for key, canonical in _NETCLASS_KEYS.items()
                    if nc.get(key) is not None
                },
            }
            for nc in netclasses
        ],
        "project_rules_raw": project_rules,
        "project_defaults_raw": defaults,
        "zero_rules": zero_project_rules(project_rules, netclasses),
        "warnings": [] if project_path else [_NO_PROJECT],
    }
    if project_path is None:
        result["reason"] = _NO_PROJECT
    return result


def read_board_design_rules(pcb_path: str | Path) -> dict:
    """Read a board's own effective design rules from its project files.

    Returns a dict with ``status`` ``complete``/``partial``/``incomplete``:
    ``partial`` when the board has no ``.kicad_pro``, so a caller can never mistake
    "nothing was configured" for "checked and fine", and when the condition of a custom rule is
    not read: KiCad then may ignore the whole ``.kicad_dru``. ``incomplete``, with the reason and
    without any rule, when ``read_project_rules`` refuses the ``.kicad_pro`` or
    ``read_custom_rules`` the ``.kicad_dru`` (issue 660): which rules KiCad applies is then
    not known, and one file's rules alone are not the board's rules.
    """
    project = read_board_project_rules(pcb_path)
    if "pcb_path" not in project:  # no such board
        return project
    board = Path(pcb_path)
    dru_path = board.with_suffix(".kicad_dru")
    dru_name = str(dru_path) if os.path.lexists(dru_path) else None  # a folder or a dangling link is there, and unreadable
    if project["status"] == "incomplete":
        return {**project, "custom_rules_file": dru_name}
    try:
        custom_rules = read_custom_rules(dru_path)
    except Exception as exc:  # noqa: BLE001 - evidence-gated: report, don't raise
        return {"status": "incomplete", "reason": str(exc), "pcb_path": str(board), "project_file": project["project_file"],
                "custom_rules_file": dru_name, "warnings": [str(exc)]}

    # The project's own classes, not the canonical copies in `project`: the reader below takes KiCad's keys.
    netclasses = [
        {"name": nc["name"], **{key: nc[canonical] for key, canonical in _NETCLASS_KEYS.items() if canonical in nc}}
        for nc in project["netclasses"]
    ]
    effective = resolve_effective_rules(project["project_rules_raw"], netclasses, custom_rules)
    result = {
        **project,
        "custom_rules_file": dru_name,
        "custom_rule_count": len(custom_rules),
        "custom_rules": custom_rules,
        "effective_rules": {name: r.to_dict() for name, r in effective.items()},
        "resolution": (
            "most-restrictive-wins across board_project_rules, board_netclass:* "
            "(tightest netclass) and board_custom_rule:*; 0.0 or absent means "
            "unspecified, not 'no limit'"
        ),
    }
    # A missing `.kicad_dru` is normal -- most boards have no custom rules --
    # but a missing `.kicad_pro` means the netclasses and built-in constraints
    # are genuinely unknown, which must never read as "checked and fine".
    if project["project_file"] is None:
        result["reason"] = (
            "board declares no design-rule sources (no sibling .kicad_pro); netclasses "
            "and built-in constraints are unknown"
            if dru_name is None
            else f"{_NO_PROJECT} (only the .kicad_dru custom rules could be read)"
        )
        result["warnings"] = [result["reason"]]
    unread = {f"{rule['name']!r} ({rule['condition_not_read']})": None for rule in custom_rules if "condition_not_read" in rule}
    if unread:  # measured: an unknown function or property in one condition makes KiCad drop every rule of the file
        result["warnings"] = [*result["warnings"], (
            f"{dru_path.name}: the condition of {', '.join(unread)} is not read, so where that rule applies is not known, "
            "and if KiCad cannot read it either it ignores every rule of the file")]
        result |= {"status": "partial", "reason": "; ".join(result["warnings"])}
    return result


__all__ = [
    "BUILTIN_DEFAULTS",
    "BoardRulesError",
    "ResolvedRule",
    "find_rule_files",
    "read_board_design_rules",
    "read_board_project_rules",
    "read_custom_rules",
    "read_project_rules",
    "resolve_effective_rules",
]
