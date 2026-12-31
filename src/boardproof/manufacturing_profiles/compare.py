"""Compare a board's own rules against a fab's published capability floor.

The precedence this whole package is built around, stated once:

* **The board's own rules are authoritative for what KiCad checks.** A DRC
  run measures the design against its netclasses, its project constraints
  and its ``.kicad_dru`` — nothing else.
* **A manufacturer profile is a capability FLOOR, not a rule set.** It says
  what the fab can physically produce. A design can be perfectly DRC-clean
  against its own rules and still be unmanufacturable at a given fab,
  because its own rules were looser than the fab's process.

So the two are never merged into one verdict. ``compare_to_profile`` reports
them side by side, and every number in every result carries the source it
came from — an agent must never be unable to tell whether ``0.2`` was the
designer's netclass, the fab's floor, or a built-in fallback.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import fab_measure
from .board_rules import BUILTIN_DEFAULTS, _dru_canonical, read_board_design_rules
from .models import CANONICAL_FROM_FAB_FIELD
from .models import UnsupportedConfigurationError
from .registry import get_profile

# Human-readable meaning of each verdict, echoed into results so an agent
# doesn't have to infer semantics from a bare enum string.
VERDICTS: dict[str, str] = {
    "ok": "the board's rule is at or above the fab's published minimum",
    "below_fab_floor": (
        "the board's rule is BELOW the fab's published minimum - DRC-clean against "
        "the board's own rules would still not be manufacturable here"
    ),
    "board_rule_unspecified": (
        "the board declares no rule for this constraint, so it cannot be compared - "
        "this is an unverified gap, not a pass"
    ),
    "board_rule_zero": (
        "the board declares 0 for this rule, which KiCad reads as no constraint, so nothing "
        "holds the board to the fab's minimum - an unverified gap, not a pass"
    ),
    "not_compared": (
        "the board has no rule that means the same constraint as the fab's figure (see the "
        "finding's note), so it was not compared - an unverified gap, not a pass"
    ),
    "board_rule_ambiguous": (
        "a custom rule below the fab's minimum targets this constraint but its condition could "
        "not be mapped to a hole type with confidence, or a placed through-hole pad's drill or ring "
        "could not be measured from its raw tokens, so whether the board is below the floor is "
        "unknown - an unverified gap, not a pass"
    ),
    "outside_fab_limits": "measured on the board: beyond what the fab publishes (see measured_findings)",
    "not_proven": "measured on the board: something could not be read or judged, so it is unknown - not a pass",
    "not_published_by_fab": (
        "the fab does not publish this number on the cited source page, so no floor "
        "exists to compare against"
    ),
}


# --- The board value for the floor comparison ------------------------------------------------
# `effective_rules` is most-restrictive-wins (the LARGEST value): right for checking geometry
# against the rule that applies to an item, wrong for "can the fab build this board": a mains
# clearance of 8 mm hides the 0.15 mm the rest of the board uses (issue 284, a false ok). The
# floor comparison therefore takes the SMALLEST value any source allows, plus the minima of the
# placed copper where the board file can be read. A custom rule with a condition or a layer
# applies to a subset only, so it can lower the value but never establish it alone.

_CUSTOM_PREFIX = "board_custom_rule:"

# Issue 326, from KiCad's source (tag 10.0.7): the board setup `min_silk_clearance` applies to silk against
# silk only (pcbnew/drc/drc_engine.cpp, DRC_ENGINE::loadImplicitRules, layer condition F.SilkS and
# B.SilkS). This tool counts a `.kicad_dru` `silk_clearance` rule toward silk to pad
# unless its layer is one the silk test never pairs with silk: inner copper or a user layer
# (drc_test_provider_silk_clearance.cpp, Run, layerPairs; issue 333). Rows: board_rules._dru_canonical.
_SILK_NOTE = (
    "the fab's figure is silk to pad; KiCad's board setup min_silk_clearance (here {}) is silk to silk "
    "only, so it is not compared; this tool counts a .kicad_dru silk_clearance rule toward silk to pad "
    "unless its layer is inner copper or a user layer (Cmts, Eco, User.N; Dwgs.User counts), which "
    "KiCad's silk test never pairs with silk for silk to pad; every other layer counts, because a pad may carry silk, mask, "
    "paste, adhesive, courtyard, fab or outer copper shapes (issue 333); a rule with a layer or a condition lowers but "
    "never establishes the value"
)
_ALL_HOLES = frozenset({"via", "pad_pth", "pad_npth"})


def _norm(condition: str | None) -> str:
    """Lower-case condition text with KiCad's single and double quoted literals both as single quotes."""
    return (condition or "").lower().replace('\\"', "'").replace('"', "'")


def _hole_targets(condition: str | None) -> tuple[frozenset[str], bool]:
    """(hole kinds a rule condition can match, ambiguous) for `hole_size` and `annular_width`.

    Kinds: ``via``, ``pad_pth``, ``pad_npth``. Only plain `&&` conjunctions of `A.Type == 'via'`,
    `A.Type == 'pad'`, `A.Pad_Type == '...'` and `A.isPlated()` are mapped; `||`, `!` and an
    unknown type next to such a token make the mapping ambiguous. A condition naming none of them
    (a net class, say) does not narrow the hole kind.
    """
    text = _norm(condition)
    if "via_type" in text:
        # `&& A.Via_Type != '...'` only narrows within vias (kicad_tools writes it), so it is dropped,
        # but only beside `A.Type == 'via'`; any other Via_Type test cannot be mapped
        text = re.sub(r"&&\s*\ba\.via_type\s*!=\s*'[^']*'", "", text)
        if "via_type" in text or not re.search(r"\ba\.type\s*==\s*'via'", text):
            return _ALL_HOLES, True
    if not re.search(r"\.type|pad_type|isplated", text):
        return _ALL_HOLES, False
    # B is the other item of a pair: a hole rule that tests it cannot be mapped to a hole kind
    if "||" in text or "!" in text or re.search(r"\bb\.(type|pad_type|isplated)", text):
        return _ALL_HOLES, True
    kinds = _ALL_HOLES
    for kind in re.findall(r"\.type\s*==\s*'([^']*)'", text):
        if kind == "via":
            kinds &= {"via"}
        elif kind == "pad":
            kinds &= {"pad_pth", "pad_npth"}
        else:
            return _ALL_HOLES, True
    for kind in re.findall(r"pad_type\s*==\s*'([^']*)'", text):
        if kind.startswith("npth"):
            kinds &= {"pad_npth"}
        elif kind.startswith("through"):
            kinds &= {"pad_pth"}
        elif kind.startswith(("smd", "connector")):
            kinds = frozenset()  # no hole: KiCad checks no ring or drill there
        else:
            return _ALL_HOLES, True
    if "isplated" in text:
        if re.search(r"isplated\(\)\s*==\s*false", text):
            kinds &= {"pad_npth"}
        elif re.search(r"isplated\(\)\s*==\s*true", text) or re.search(r"isplated\(\)\s*(&&|$)", text):
            kinds &= {"via", "pad_pth"}
        else:
            return _ALL_HOLES, True
    return kinds, False


def _only_hole_kind(condition: str | None) -> bool:
    """True when the condition holds nothing but hole-kind tests, so it narrows no further than the row's own kind."""
    text = re.sub(r"\b[ab]\.", "", _norm(condition))
    text = re.sub(r"pad_type\s*==\s*'[^']*'|\btype\s*==\s*'[^']*'|isplated\(\)(\s*==\s*(true|false))?", " ", text)
    return not re.sub(r"[\s()&]", "", text)


_RING_SHAPES = frozenset({"circle", "rect", "roundrect", "oval"})


def _pad_pth(pad: Any) -> tuple[float | None, float | None, list[str]]:
    """(drill, ring, gaps) of one plated through-hole pad, from the raw ``(drill ...)``, ``(size ...)`` and padstack.

    Drill: round ``(drill d)`` is d, ``(drill oval x y)`` is the smaller of x and y (KiCad's hole size). Ring: the
    least copper from the hole edge to the pad edge over the front size and every padstack layer, proven only for a
    centred hole in a circle, rect, roundrect or oval pad (oval hole: rect pad only). Anything else is a gap: the
    value is None and the reason names it. A gap makes the row ambiguous, never ok (P9).
    """
    atoms = [c.value for c in pad.children if c.is_atom]
    shape = str(atoms[2]) if len(atoms) > 2 else ""
    drill_node = pad.find("drill")
    holes = [c.value for c in drill_node.children if c.is_atom] if drill_node is not None else []
    try:
        if holes and str(holes[0]) == "oval" and len(holes) == 3:
            dx, dy = float(holes[1]), float(holes[2])
        elif len(holes) == 1:
            dx = dy = float(holes[0])
        else:
            raise ValueError
        if min(dx, dy) <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return None, None, ["a through-hole pad has no readable (drill ...)"]
    drill = min(dx, dy)
    if drill_node.find("offset") is not None:
        return drill, None, ["a pad with an offset drill: its ring is not measured"]
    sizes: list[tuple[str, float, float]] = []
    try:
        size = pad.find("size")
        sizes.append((shape, float(size.values[0]), float(size.values[1])))
        if any(not c.is_atom and c.name in ("chamfer", "chamfer_ratio") for c in pad.children):
            return drill, None, ["a chamfered pad: its cut corner can shrink the ring, so it is not measured"]
        stacks = [c for c in pad.children if not c.is_atom and c.name == "padstack"]
        for stack in stacks:
            mode = stack.find("mode")
            if len(stacks) > 1 or mode is None or not mode.values or str(mode.values[0]) not in ("front_inner_back", "custom"):
                raise ValueError
            for layer in (c for c in stack.children if not c.is_atom and c.name == "layer"):
                if any(not c.is_atom and c.name in ("chamfer", "chamfer_ratio") for c in layer.children):
                    return drill, None, ["a chamfered pad: its cut corner can shrink the ring, so it is not measured"]
                lsize = layer.find("size")
                sizes.append((str(layer.find("shape").values[0]), float(lsize.values[0]), float(lsize.values[1])))
    except (AttributeError, IndexError, TypeError, ValueError):
        return drill, None, ["a pad whose size or padstack could not be read: its ring is not measured"]
    rings = []
    for lshape, w, h in sizes:
        if lshape not in _RING_SHAPES or (dx != dy and lshape != "rect"):
            return drill, None, [f"a {lshape or 'unknown'} pad with {'an oval' if dx != dy else 'a round'} hole: its ring is not measured"]
        rings.append(min((w - dx) / 2, (h - dy) / 2) if dx != dy else (min(w, h) - dx) / 2)
    return drill, min(rings), []


def _placed_minima(pcb_path: str | Path, root: Any = None) -> tuple[dict[str, float], dict[str, list[str]]]:
    """(minima, gaps): the smallest track width, via diameter, via drill and ring, PTH pad drill and ring from
    the raw tokens, and per canonical row the reasons a placed item could not be measured. ``root``: the board's raw tree when the
    caller has read it."""
    from boardproof import write_layer

    root = write_layer.load(Path(pcb_path)) if root is None else root
    found: dict[str, list[float]] = {
        "track_width_mm": [], "via_diameter_mm": [], "via_drill_mm": [], "via_annular_ring_mm": [],
        "pth_drill_mm": [], "annular_ring_mm": [],
    }  # fmt: skip
    gaps: dict[str, list[str]] = {}

    def number(node: Any, name: str) -> float | None:
        child = node.find(name)
        try:
            return float(child.values[0]) if child is not None and child.values else None
        except (TypeError, ValueError):
            return None

    for node in root.children:
        if node.is_atom:
            continue
        if node.name in ("segment", "arc"):
            width = number(node, "width")
            if width is not None and width > 0:
                found["track_width_mm"].append(width)
        elif node.name == "via":
            size, drill = number(node, "size"), number(node, "drill")
            if size is not None and size > 0:
                found["via_diameter_mm"].append(size)
            if drill is not None and drill > 0:
                found["via_drill_mm"].append(drill)
            if size is not None and drill is not None and size > drill > 0:
                found["via_annular_ring_mm"].append((size - drill) / 2)
        elif node.name == "footprint":
            for pad in (c for c in node.children if not c.is_atom and c.name == "pad"):
                atoms = [c.value for c in pad.children if c.is_atom]
                if len(atoms) < 2 or str(atoms[1]) != "thru_hole":
                    continue  # smd, connect and np_thru_hole carry no PTH ring
                drill, ring, why = _pad_pth(pad)
                if drill is not None:
                    found["pth_drill_mm"].append(drill)
                else:
                    gaps.setdefault("pth_drill_mm", []).extend(why)
                if ring is not None:
                    found["annular_ring_mm"].append(ring)
                else:
                    gaps.setdefault("annular_ring_mm", []).extend(why)
    return {k: min(v) for k, v in found.items() if v}, gaps


def _custom_candidates(
    custom_rules: list[dict], notes: list[str]
) -> tuple[list[tuple], list[tuple], dict[str, list[str]]]:
    """(candidates, ambiguous, zero), the first two each (canonical, value, label, conditioned), one per
    mapped custom rule; zero maps a row to the min-0 rules KiCad may apply to it (issue 334)."""
    cands: list[tuple] = []
    ambiguous: list[tuple] = []
    zero: dict[str, list[str]] = {}
    for rule in custom_rules:
        value = rule.get("min_mm")
        if value is None:
            continue  # a max-only rule never lowers or sets a minimum
        ctype = rule.get("constraint_type")
        label = f"{_CUSTOM_PREFIX}{rule.get('name') or ctype}"
        conditioned = bool(rule.get("condition") or rule.get("layer"))
        if ctype in ("hole_size", "annular_width"):
            kinds, unsure = _hole_targets(rule.get("condition"))
            if ctype == "hole_size":
                targets = [c for k, c in (("via", "via_drill_mm"), ("pad_pth", "pth_drill_mm")) if k in kinds]
            else:
                targets = [c for k, c in (("via", "via_annular_ring_mm"), ("pad_pth", "annular_ring_mm")) if k in kinds]
            conditioned = bool(rule.get("layer")) or not _only_hole_kind(rule.get("condition"))
            if ctype == "hole_size" and not targets:
                notes.append(f"{label}: hole_size rule targets no via or PTH pad hole (NPTH or SMD pads only); no pad-drill row exists for it, so it was not compared")
        else:  # a silk_clearance rule on an exact silk or inner copper layer feeds no row (issue 326)
            targets, unsure = _dru_canonical(ctype, rule.get("condition"), rule.get("layer")), False
        for canonical in targets:
            if value <= 0:
                # KiCad applies the last matching rule and a min of 0 or less is no constraint (measured,
                # kicad-cli 10.0.7, issue 334); only a later unconditioned positive rule overrides it.
                zero.setdefault(canonical, []).append(label)
                continue
            if not unsure and not conditioned:
                zero.pop(canonical, None)
            (ambiguous if unsure else cands).append((canonical, float(value), label, conditioned))
    return cands, ambiguous, zero


def floor_board_values(board: dict, pcb_path: str | Path | None, root: Any = None) -> tuple[dict[str, dict], list[str], bool]:
    """Per canonical rule: the smallest value any source allows, for the fab floor comparison.

    Returns ``({canonical: {value_mm, source, candidates_mm, conditioned_only, ambiguous_mm}}, notes,
    placed_unreadable)``; the last is true when the board file exists but could not be parsed (unknown,
    so the caller must not say ok). A path that does not exist is not that case.
    A board result without a ``custom_rules`` key (a caller-built overlay) is taken as given.
    """
    notes: list[str] = []
    unreadable = False
    general: dict[str, dict[str, float]] = {}
    conditioned: dict[str, dict[str, float]] = {}
    ambiguous: dict[str, dict[str, float]] = {}
    unmeasured: dict[str, list[str]] = {}
    has_custom = "custom_rules" in board
    zero: dict[str, list[str]] = {}
    for canonical, rule in (board.get("effective_rules") or {}).items():
        value = rule.get("value_mm")
        cands = rule.get("candidates_mm") or ({rule.get("source", "board"): value} if value is not None else {})
        for label, candidate in cands.items():
            if has_custom and label.startswith(_CUSTOM_PREFIX):
                continue  # re-derived below, by hole type and condition
            general.setdefault(canonical, {})[label] = float(candidate)
    if has_custom:
        cands, amb, zero = _custom_candidates(board.get("custom_rules") or [], notes)
        for canonical, value, label, cond in cands:
            bucket = conditioned if cond else general
            bucket.setdefault(canonical, {})[label] = min(value, bucket.get(canonical, {}).get(label, value))
        for canonical, value, label, _cond in amb:
            ambiguous.setdefault(canonical, {})[label] = value
    if pcb_path is not None:
        try:
            minima, gaps = _placed_minima(pcb_path, root)
            for canonical, value in minima.items():
                general.setdefault(canonical, {})[f"placed_items:{canonical}"] = value
            for canonical, why in gaps.items():
                unmeasured[canonical] = sorted(set(why))
                notes.append(f"{canonical}: placed pads not measured ({'; '.join(unmeasured[canonical])})")
        except Exception as exc:  # noqa: BLE001 - extra evidence only; the rule sources still apply
            notes.append(f"placed items not read ({exc}); only the declared rules were compared")
            unreadable = Path(pcb_path).is_file()

    out: dict[str, dict] = {}
    for canonical in set(general) | set(conditioned) | set(ambiguous) | set(unmeasured) | set(zero):
        g, c = general.get(canonical, {}), conditioned.get(canonical, {})
        allc = {**c, **g}
        source, value = min(allc.items(), key=lambda kv: kv[1]) if g else (None, None)
        out[canonical] = {
            "value_mm": value,
            "source": source,
            "candidates_mm": allc,
            "conditioned_only": bool(c) and not g,
            "ambiguous_mm": ambiguous.get(canonical, {}),
            "unmeasured": unmeasured.get(canonical, []),
            "zero_rules": zero.get(canonical, []),
        }
    return out, notes, unreadable


def resolve_check_rules(
    explicit: dict[str, float | None],
    board_result: dict | None,
    fab_floor: dict[str, float | None] | None,
    *,
    manufacturer_label: str | None = None,
) -> dict[str, dict]:
    """Resolve the rule values a geometry check should actually run with.

    Precedence, highest first:

    1. an explicit argument the caller passed (caller intent always wins),
    2. the board's own effective rule (authoritative for what KiCad checks),
    3. the manufacturer profile's floor (used only where the board is silent),
    4. this project's built-in fallback literal.

    Returns ``{rule_name: {"value_mm": float, "source": str}}`` — the source
    label is mandatory, never omitted.
    """
    board_effective = (board_result or {}).get("effective_rules") or {}
    resolved: dict[str, dict] = {}
    for name, explicit_value in explicit.items():
        if explicit_value is not None:
            resolved[name] = {"value_mm": float(explicit_value), "source": "explicit_argument"}
            continue
        board_rule = board_effective.get(name)
        if board_rule and board_rule.get("value_mm") is not None:
            resolved[name] = {
                "value_mm": float(board_rule["value_mm"]),
                "source": board_rule.get("source", "board"),
            }
            continue
        fab_value = (fab_floor or {}).get(name)
        if fab_value is not None:
            resolved[name] = {
                "value_mm": float(fab_value),
                "source": f"manufacturer_profile:{manufacturer_label or '?'}",
            }
            continue
        default = BUILTIN_DEFAULTS.get(name)
        if default is not None:
            resolved[name] = {"value_mm": float(default), "source": "builtin_default"}
    return resolved


# The copper thickness in mm a stackup states for each weight (1 oz is 0.035 mm); a plated 1 oz layer may be stated a little thicker.
# A thickness between two bands counts as the heavier one.
_WEIGHT_BANDS_MM = ((0.5, 0.015, 0.022), (1.0, 0.030, 0.050), (2.0, 0.060, 0.080), (3.0, 0.095, 0.115))
_OUTER = ("F.Cu", "B.Cu")


class CopperWeight(ValueError):
    """Which copper weight the fab's figures are to be taken for is not proven (audit 860)."""


def _side(thick: float) -> tuple[float, str]:
    """(weight, words) of one stated thickness; a weight above the last band is infinite."""
    for index, (oz, low, high) in enumerate(_WEIGHT_BANDS_MM):
        if thick <= high:
            where = "between the known weights" if index else "below the lightest known weight"
            return oz, f"{oz:g} oz" if thick >= low else f"{thick:g} mm, {where}, taken as {oz:g} oz"
    return float("inf"), f"{thick:g} mm, more than {_WEIGHT_BANDS_MM[-1][0]:g} oz"


def stated_copper(root: Any) -> tuple[float, str] | None:
    """(heaviest outer copper weight, what the board states) of the stackup of the parsed board ``root``, None when it states
    none. A side without a thickness counts as 1 oz. Raises for a thickness that cannot be read."""
    setup = root.find("setup")
    stack = setup.find("stackup") if setup is not None else None
    sides: dict[str, tuple[float, str]] = {}
    for layer in (c for c in (stack.children if stack is not None else []) if not c.is_atom and c.name == "layer"):
        name = str(layer.values[0]) if layer.values else ""
        if name not in _OUTER:
            continue
        for node in (c for c in layer.children if not c.is_atom and c.name == "thickness"):
            try:
                thick = float(node.values[0])
            except (IndexError, TypeError, ValueError):
                thick = float("nan")
            if not 0 < thick < float("inf"):
                raise CopperWeight(f"the copper thickness the board's stackup states for {name} cannot be read ({thick:g}): "
                                   "correct the stackup")
            sides[name] = max(sides.get(name, (0.0, "")), _side(thick))
    if not sides:
        return None
    for name in _OUTER:
        sides.setdefault(name, (1.0, "no thickness, taken as 1 oz"))
    words = [sides[name][1] for name in _OUTER]
    said = words[0] if words[0] == words[1] else "; ".join(f"{name}: {sides[name][1]}" for name in _OUTER)
    return max(sides[name][0] for name in _OUTER), said


def _has_figures(profile: Any, layer_count: int | None, weight: float) -> bool:
    try:
        profile.get_rules(layer_count, weight, None)
    except UnsupportedConfigurationError:
        return False
    return True


def heavier_than_named(thick: float, named_oz: float) -> bool:
    """Whether a stated copper thickness is more than copper of ``named_oz``: a rule set may name the base copper, which is
    plated to a stated 1 oz. One reading for the manufacturability check and the Eurocircuits class (issue 864)."""
    return _side(thick)[0] > max(named_oz, 1.0)


def check_config_layers(root: Any, manufacturer: str, config_id: str) -> None:
    """Raise for a ``config_id`` that is not for as many copper layers as the board has: the figures of more layers are
    looser (issue 864)."""
    from boardproof import raw_geometry

    profile = get_profile(manufacturer)
    if config_id in profile.configs and (layers := raw_geometry.board_copper_layers(root)):  # an unknown id is refused where used
        profile.get_rules(len(layers), None, config_id)


def copper_weight(root: Any, manufacturer: str, layer_count: int | None, given: float | None,
                  config_id: str | None) -> tuple[float | None, str]:
    """``(weight, basis)``: the copper weight the fab's figures are taken for, and in words what the board states and what was
    used. That is the heaviest stated outer copper, or the next heavier weight the fab has figures for. A ``given`` weight or a
    ``config_id`` below the stated weight is refused. With ``config_id`` the rule set names the weight, and ``given`` is
    returned as it is."""
    stated = stated_copper(root)
    if config_id is not None:
        check_config_layers(root, manufacturer, config_id)
        if stated is None:
            return given, "from config_id"
        heaviest, said = stated
        named = get_profile(manufacturer).get_rules(layer_count, given, config_id).copper_weight_oz
        if heaviest > max(named, 1.0):  # a rule set may name the base copper, which is plated to a stated 1 oz
            raise CopperWeight(f"the board's stackup states {said}, heavier than the {named:g} oz of config_id {config_id}")
        same = said == f"{named:g} oz"
        return given, f"{named:g} oz, from config_id" + ("" if same else f"; the board's stackup states {said}")
    if stated is None:
        if given is not None:
            return given, f"{given:g} oz, as given"
        return 1.0, "1 oz is assumed: the board states no copper weight"
    heaviest, said = stated
    if given is not None:
        if given < heaviest - 1e-9:
            raise CopperWeight(f"copper_weight_oz is {given:g}, below what the board's stackup states ({said})")
        same = said == f"{given:g} oz"
        return given, f"{given:g} oz, as given" + ("" if same else f"; the board's stackup states {said}")
    profile = get_profile(manufacturer)
    weights = sorted({rules.copper_weight_oz for rules in profile.configs.values()})
    usable = [w for w in weights if _has_figures(profile, layer_count, w)]
    if not usable:
        profile.get_rules(layer_count, 1.0, None)  # raises with its own reason: no rule set for this board at any weight
    used = next((w for w in usable if w >= heaviest - 1e-9), None)
    if used is None:
        raise CopperWeight(f"the board's stackup states {said}, more than any figures of {profile.display_name} for this board")
    if said == f"{used:g} oz":
        return used, f"{used:g} oz, from the board's stackup"
    why = (f", and the {profile.display_name} profile has no figures for it: {profile.display_name} delivers {used:g} oz in this "
           "profile") if used > heaviest else ""
    return used, f"judged with {used:g} oz figures: the board's stackup states {said}{why}"


# How each field of FabDesignRules is judged (issue 864). tests/test_manufacturability_limits.py fails for a field
# that is not here, so a new limit cannot be forgotten. ("board_rule", canonical key of CANONICAL_FROM_FAB_FIELD),
# ("measured", check of fab_measure), ("not_checked", why), ("not_a_limit", what it is).
FIELD_JUDGEMENT: dict[str, tuple[str, str]] = {
    "config_id": ("not_a_limit", "the name of the rule set"),
    "description": ("not_a_limit", "words"),
    "field_notes": ("not_a_limit", "the source quotes"),
    "copper_weight_oz": ("not_a_limit", "which rule set applies (copper_weight)"),
    **{field: ("board_rule", canonical) for canonical, field in CANONICAL_FROM_FAB_FIELD.items()},
    "recommended_annular_ring_mm": ("not_a_limit", "advice; min_annular_ring_mm is the limit"),
    "min_copper_to_vcut_edge_mm": ("not_checked", "the board does not say which edges are V-cut"),
    "min_solder_mask_to_trace_mm": ("not_checked", "no check measures it"),
    "min_pad_size_mm": ("not_checked", "no profile states it"),
    "max_pth_drill_mm": ("measured", "pth_drill_max"),
    "min_npth_drill_mm": ("measured", "npth_drill"),
    "min_via_hole_to_hole_mm": ("measured", "via_hole_to_hole"),
    "min_solder_mask_dam_mm": ("measured", "mask_dam"),
    "max_board_width_mm": ("measured", "board_size"),
    "max_board_height_mm": ("measured", "board_size"),
    "min_board_width_mm": ("measured", "board_size"),
    "min_board_height_mm": ("measured", "board_size"),
}


def compare_to_profile(
    pcb_path: str | Path,
    manufacturer: str,
    layer_count: int | None = None,
    copper_weight_oz: float | None = None,
    board_result: dict | None = None,
    config_id: str | None = None,
    *,
    root: Any = None,
    measure: bool = True,
) -> dict:
    """Check one board's effective rules against a fab's capability floor.

    Raises nothing for a bad manufacturer — that is the caller's job to turn
    into an evidence-gated tool error; this function propagates
    :class:`UnknownManufacturerError` so it cannot be swallowed silently.

    A row's board value is the minimum over all its rule sources; KiCad's
    custom-over-implicit precedence is not modelled (issue 339). The minimum can
    only raise a false alarm, never a false ok. Any 0 rule on a row gives
    ``board_rule_zero`` even when the geometry meets the floor: KiCad checks nothing.
    Exception: a 0 ``min_clearance`` with positive net class clearances is not a zero rule
    (``zero_project_rules``), because KiCad checks the net class clearance. ``root``: the raw tree of the
    board for its placed items, when the caller has read it. ``measure`` False: for a caller that reads one rule row
    only; the limits measured on the board are then not looked at and ``meets_fab_floor`` is not given.
    """
    profile = get_profile(manufacturer)
    fab_rules = profile.get_rules(layer_count, copper_weight_oz, config_id)
    if layer_count is None:  # echo the chosen config's values, not null
        layer_count = profile.config_layer_count(fab_rules.config_id)
    if copper_weight_oz is None:
        copper_weight_oz = fab_rules.copper_weight_oz
    floor = profile.canonical_floor(layer_count, copper_weight_oz, config_id)

    board = board_result if board_result is not None else read_board_design_rules(pcb_path)
    if board.get("status") == "incomplete":
        return {
            "status": "incomplete",
            "reason": board.get("reason", "board design rules could not be read"),
            "pcb_path": str(pcb_path),
        }
    board_effective, floor_notes, placed_unreadable = floor_board_values(board, pcb_path, root)

    findings: list[dict] = []
    for canonical, fab_field in CANONICAL_FROM_FAB_FIELD.items():
        fab_value = floor.get(canonical)
        board_rule = board_effective.get(canonical) or {}
        board_value = board_rule.get("value_mm")
        note = None
        if canonical == "silk_clearance_mm":  # every silk row says what was counted (issue 333)
            silk = (board.get("project_rules_raw") or {}).get("min_silk_clearance")
            note = _SILK_NOTE.format("not set" if silk is None else silk)
        if fab_value is None:
            verdict = "not_published_by_fab"
        elif board_value is not None and board_value < fab_value - 1e-9:
            verdict = "below_fab_floor"
        elif board_rule.get("unmeasured") or any(
            v < fab_value - 1e-9 for v in (board_rule.get("ambiguous_mm") or {}).values()
        ):
            verdict = "board_rule_ambiguous"
        elif board_rule.get("zero_rules") or canonical in (board.get("zero_rules") or {}):  # any 0 rule, issue 339
            verdict = "board_rule_zero"
        elif board_value is None and canonical == "silk_clearance_mm":
            verdict = "not_compared"
        elif board_value is None:
            verdict = "board_rule_unspecified"
        else:
            verdict = "ok"
        findings.append(
            {
                "rule": canonical,
                "verdict": verdict,
                "board_value_mm": board_value,
                "board_value_source": board_rule.get("source"),
                "board_candidates_mm": board_rule.get("candidates_mm", {}),
                "board_conditioned_only": bool(board_rule.get("conditioned_only")),
                "board_ambiguous_rules_mm": board_rule.get("ambiguous_mm", {}),
                "board_unmeasured_pads": board_rule.get("unmeasured", []),
                "board_zero_rules": board_rule.get("zero_rules", []),
                "fab_floor_mm": fab_value,
                "fab_floor_source": f"{profile.display_name} {fab_rules.config_id} "
                f"({profile.source_url}, fetched {profile.source_fetched_date})",
                "fab_field": fab_field,
                "fab_field_note": fab_rules.field_notes.get(fab_field),
                "note": note,
            }
        )

    measured: dict[str, tuple[str, str]] = {}
    if measure and root is None and not Path(pcb_path).exists():  # only a caller with its own board_result gets this far
        floor_notes.append("no board file at pcb_path: the limits measured on the board were not looked at")
    elif measure:
        if root is None and Path(pcb_path).is_file():
            from boardproof import write_layer

            try:
                root = write_layer.load(Path(pcb_path))
            except Exception:  # noqa: BLE001 - every measured row then says the board could not be read
                root = None
        measured = fab_measure.measure(Path(pcb_path), root, fab_rules)
    outside = [name for name, (verdict, _) in measured.items() if verdict == fab_measure.OUTSIDE]
    unproven = [name for name, (verdict, _) in measured.items() if verdict == fab_measure.NOT_PROVEN]

    below = [f for f in findings if f["verdict"] == "below_fab_floor"]
    unspecified = [f for f in findings if f["verdict"] in ("board_rule_unspecified", "board_rule_zero", "not_compared")]
    zero = [f for f in findings if f["verdict"] == "board_rule_zero"]
    ambiguous = [f for f in findings if f["verdict"] == "board_rule_ambiguous"]
    unpublished = [f for f in findings if f["verdict"] == "not_published_by_fab"]

    # Evidence-gated: only claim "manufacturable" when every comparable rule
    # was actually comparable. Anything unknown downgrades to incomplete.
    if below or outside:
        manufacturable = False
        status = "complete"
    elif unspecified or ambiguous or placed_unreadable or unproven or not measure or board.get("status") != "complete":
        manufacturable = None
        status = "partial"
    else:
        manufacturable = True
        status = "complete"

    result: dict[str, Any] = {
        "status": status,
        "pcb_path": str(pcb_path),
        "manufacturer": profile.id,
        "manufacturer_display_name": profile.display_name,
        "layer_count": layer_count,
        "copper_weight_oz": copper_weight_oz,
        "fab_config_id": fab_rules.config_id,
        "source_url": profile.source_url,
        "source_fetched_date": profile.source_fetched_date,
        "meets_fab_floor": manufacturable,
        "precedence": (
            "The board's own rules are authoritative for what KiCad's DRC checks. "
            "The manufacturer profile is a capability floor only: a design can be "
            "DRC-clean against its own rules and still be unmanufacturable at this fab."
        ),
        "verdict_meanings": dict(VERDICTS),
        "below_fab_floor_count": len(below),
        "below_fab_floor": below,
        "unspecified_count": len(unspecified),
        "zero_count": len(zero),
        "ambiguous_count": len(ambiguous),
        "board_value_method": (
            "the SMALLEST value any source allows (board setup, tightest netclass, custom rules whose "
            "condition can match, the smallest placed track, via and PTH pad drill and ring where the board file was read); a "
            "custom rule with a condition or layer can lower it but never establish it alone"
        ),
        "floor_notes": floor_notes,
        "not_published_by_fab_count": len(unpublished),
        "findings": findings,
        "measured_limits": {name: verdict for name, (verdict, _) in measured.items()},
        "measured_findings": [{"check": name, "verdict": verdict, "detail": detail}
                              for name, (verdict, detail) in measured.items() if verdict in (fab_measure.OUTSIDE, fab_measure.NOT_PROVEN)],
        "limits_not_checked": [*(f"{field}: {why}" for field, (how, why) in FIELD_JUDGEMENT.items() if how == "not_checked"),
                               "solder mask: narrow places inside one connected opening; via to pad holes: the pad figure's board rule only"],
        "board_rules_status": board.get("status"),
        "board_rules_warnings": board.get("warnings", []),
    }
    from boardproof import drc_compare  # imports the write layer's users

    if off := drc_compare.fab_checks_off(pcb_path, [f["rule"] for f in findings if f["verdict"] not in ("not_published_by_fab", "not_compared")]):
        result["checks_off"] = off
    if status != "complete":
        reasons = []
        if unspecified:
            reasons.append(
                f"{len(unspecified)} rule(s) not declared by the board, declared as 0 (no constraint) or "
                "without a board rule of the same meaning, so they could not be compared against the fab floor"
            )
        if unproven:
            reasons.append(f"not proven on the board: {', '.join(unproven)} (see measured_findings)")
        if not measure:
            reasons.append("the limits measured on the board were not looked at")
        if placed_unreadable:
            reasons.append("the board file exists but its placed items could not be read, so tracks and vias were not compared")
        if ambiguous:
            reasons.append(
                f"{len(ambiguous)} rule(s) have a custom rule below the fab floor whose condition could not be mapped, "
                "or a placed pad that could not be measured"
            )
        if board.get("status") != "complete":
            reasons.extend(board.get("warnings", []) or ["board rule sources incomplete"])
        result["reason"] = "; ".join(reasons)
    return result


__all__ = ["VERDICTS", "compare_to_profile", "resolve_check_rules"]
