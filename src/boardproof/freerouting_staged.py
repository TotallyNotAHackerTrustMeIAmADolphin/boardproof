"""Staged Freerouting autorouter tool: propose_staged_freerouting / confirm_staged_freerouting (issues 525, 541).

Reuses the existing Freerouting infrastructure in ``boardproof.toolsets.routing``
(``find_java``, ``find_freerouting_jar``, ``export_dsn_with_kicad``, ``run_freerouting``,
``import_ses_with_kicad``, ``_apply_specs``, ``custom_rules_not_seen``,
``managed_pair_clearances``) and the shared checkpoint / write layer
(``boardproof.checkpoint``, ``boardproof.write_layer``).

Design contracts:
- No Freerouting jar is bundled or auto-downloaded. ``find_and_verify_freerouting_jar``
  verifies the jar's SHA-256 against ``routing.PINNED_FREEROUTING_SHA256`` and refuses
  a missing or unverified jar with a clear reason.
- Source boards are never modified by ``propose_staged_freerouting``; all stages run on
  a scratch copy in a ``TemporaryDirectory`` with existing copper locked (exported as
  ``fix`` wiring by ``pcbnew_specctra.py``). Earlier stages (e.g. sense or power nets)
  have their resulting copper applied to the scratch board through ``write_layer`` and
  locked for subsequent stages.
- When ``keepout_pours=True`` (default) or ``keepout_corridors`` are supplied, polygon
  keepouts are extracted from raw S-expressions (``raw_geometry``, CLAUDE.md hard rule 2),
  validated for finite polygon vertices and known copper layers, and injected into each
  stage's Specctra DSN ``(structure ...)`` section. Unparseable zones, arcs in outlines,
  missing DSN units/layers, or invalid corridor specs fail closed.
- Every DSN warning surfaces ``.kicad_dru`` custom rules, pair-rule defects, non-default
  netclasses, and isolation classes so the caller knows what Specctra DSN does not
  reliably carry over.
- When a stage fails to reduce the open connection count relative to the previous stage,
  a placement hint is computed from raw S-expression pad coordinates (``raw_geometry``,
  CLAUDE.md hard rule 2).
- ``confirm_staged_freerouting`` applies the diff onto a new revision through
  ``checkpoint.build_revision`` and ``write_layer`` (drift guard, lock guard, reload
  self-check with ``write_not_verified``).
- Copper pours, zone refills, pad stitching vias (issue 488), cut-off pour stitching
  vias, and testpoint placement on routed copper (issue 522) are separate steps. No
  custom A* rip-up router is provided or invoked.
- Hard rule 3: never claims a board is routed or done; only a ``verify_board`` PASS
  counts.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import checkpoint, kicad_cli, raw_geometry, rule_files, write_layer
from boardproof.toolsets import routing as routing_toolset

_CLOCK = time.monotonic
_PENDING = checkpoint.Pending(lambda: _CLOCK())

_DRIFT = (
    "the board or its project/rule files changed since propose_staged_freerouting; "
    "re-run propose_staged_freerouting"
)
_OUTPUT_SUFFIX = "_freerouting_staged"
_SEPARATE_STEPS_NOTE = (
    "Copper pours/zone refills (propose_add_or_merge_zones, propose_zone_refill / confirm_zone_refill), "
    "ground SMD pad stitching vias (issue 488: propose_pad_stitching_vias / confirm_pad_stitching_vias), "
    "cut-off pour stitching vias (propose_stitching_vias / confirm_stitching_vias), and testpoint placement "
    "on existing routed copper (issue 522: propose_testpoint_placement / confirm_testpoint_placement) "
    "are separate steps. No custom A* rip-up router is provided or invoked."
)
_NOT_ROUTED_NOTE = (
    "Staged Freerouting output is NOT a routed or done verdict (hard rule 3): "
    "only a verify_board PASS counts. Check custom rules, netclasses and isolation "
    "after import and run verify_board on the resulting revision. "
    + _SEPARATE_STEPS_NOTE
)

_ISOLATION_NAME_RE = re.compile(r"(?:isol|creepage|high[_-]?volt|\bhv\b|mains|safe(?:ty)?)", re.IGNORECASE)
_PASS_LIMIT_MIN = 1
_PASS_LIMIT_MAX = 9999
_REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Java + pinned Freerouting jar lookup
# ---------------------------------------------------------------------------


def _default_jar_candidates(pcb_path: Path | None) -> list[Path]:
    jar_name = f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}.jar"
    jar_dir = f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}"
    candidates: list[Path] = []
    if pcb_path is not None:
        candidates.append(pcb_path.resolve().parent / ".tools" / jar_dir / jar_name)
    candidates.append(_REPO_ROOT / ".tools" / jar_dir / jar_name)
    return candidates


def find_and_verify_freerouting_jar(
    pcb_path: str | Path | None = None,
    *,
    expected_sha256: str | None = None,
) -> tuple[Path, str]:
    """Locate the Freerouting jar and verify its SHA-256 against the pinned digest.

    If ``FREEROUTING_JAR_PATH`` is set, only that path is checked (no silent fallback
    if it is missing or fails SHA-256 verification). When unset, ``<project>/.tools``
    and ``<repo>/.tools`` are checked for the pinned release jar.
    """
    want = routing_toolset.PINNED_FREEROUTING_SHA256 if expected_sha256 is None else expected_sha256
    if os.environ.get("FREEROUTING_JAR_PATH"):
        jar = routing_toolset.find_freerouting_jar()
        digest = routing_toolset.verify_freerouting_jar(jar, expected_sha256=want)
        return jar, digest

    path = Path(pcb_path) if pcb_path is not None else None
    candidates = _default_jar_candidates(path)
    for candidate in candidates:
        if candidate.is_file():
            digest = routing_toolset.verify_freerouting_jar(candidate, expected_sha256=want)
            return candidate, digest

    searched = ", ".join(str(c) for c in candidates)
    raise routing_toolset.FreeroutingError(
        f"Freerouting {routing_toolset.PINNED_FREEROUTING_VERSION} jar not found. "
        f"Set FREEROUTING_JAR_PATH or place the release jar (SHA-256 {want}) "
        f"at one of: {searched}. Freerouting is GPLv3 and is never bundled or auto-downloaded."
    )


# ---------------------------------------------------------------------------
# DSN rule warnings (.kicad_dru, non-default netclasses, isolation classes)
# ---------------------------------------------------------------------------


def dsn_rule_warnings(pcb_path: str | Path) -> list[dict[str, Any]]:
    """Return explicit warnings about rules Specctra DSN does not reliably carry over.

    Inspects:
    - ``.kicad_dru`` custom rules (via ``routing.custom_rules_not_seen``)
    - ``.kicad_dru`` managed pair clearances and defects (via ``routing.managed_pair_clearances``)
    - ``.kicad_pro`` non-default netclasses and isolation classes (name or elevated clearance)
    """
    path = Path(pcb_path)
    warnings: list[dict[str, Any]] = []

    custom = routing_toolset.custom_rules_not_seen(path)
    if custom:
        names = [str(r.get("name", "?")) for r in custom]
        warnings.append({
            "kind": "kicad_dru_custom_rules",
            "severity": "warning",
            "items": names,
            "message": (
                f"{len(custom)} custom rule(s) in .kicad_dru ({', '.join(names[:8])}"
                f"{', ...' if len(names) > 8 else ''}) are not reliably carried over "
                "into Specctra DSN / Freerouting; check them with KiCad DRC after import."
            ),
        })

    pairs, pair_problems = routing_toolset.managed_pair_clearances(path)
    if pair_problems:
        warnings.append({
            "kind": "kicad_dru_pair_rule_problems",
            "severity": "warning",
            "items": [str(p) for p in pair_problems],
            "message": (
                f"{len(pair_problems)} problem(s) reading .kicad_dru pair clearances; "
                "Freerouting may not see those constraints."
            ),
        })
    elif pairs:
        warnings.append({
            "kind": "kicad_dru_pair_clearances",
            "severity": "warning",
            "items": [f"{p[0]}<->{p[1]}" if isinstance(p, (list, tuple)) and len(p) >= 2 else str(p) for p in pairs],
            "message": (
                f"{len(pairs)} managed pair clearance(s) found in .kicad_dru; "
                "Specctra DSN does not natively represent all KiCad custom rules, so verify with DRC after import."
            ),
        })

    pro_path = path.with_suffix(".kicad_pro")
    if not pro_path.is_file():
        warnings.append({
            "kind": "project_file_missing",
            "severity": "warning",
            "items": [pro_path.name],
            "message": (
                f"{pro_path.name} is missing beside the board; netclasses and isolation classes "
                "could not be inspected before DSN export."
            ),
        })
        return warnings

    try:
        pro_data = json.loads(pro_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warnings.append({
            "kind": "project_file_unreadable",
            "severity": "warning",
            "items": [pro_path.name],
            "message": (
                f"Could not read {pro_path.name} ({exc}); netclasses and isolation classes "
                "could not be inspected before DSN export."
            ),
        })
        return warnings

    classes = ((pro_data.get("net_settings") or {}).get("classes")) or []
    default_clearance: float | None = None
    for cls in classes:
        if isinstance(cls, dict) and cls.get("name") == "Default":
            val = cls.get("clearance")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                default_clearance = float(val)
            break

    non_default: list[str] = []
    isolation: list[str] = []
    for cls in classes:
        if not isinstance(cls, dict):
            continue
        name = str(cls.get("name") or "")
        if not name or name == "Default":
            continue
        non_default.append(name)
        val = cls.get("clearance")
        elevated = (
            isinstance(val, (int, float))
            and not isinstance(val, bool)
            and default_clearance is not None
            and float(val) > default_clearance
        )
        if _ISOLATION_NAME_RE.search(name) or elevated:
            isolation.append(name)

    if non_default:
        warnings.append({
            "kind": "non_default_netclass",
            "severity": "warning",
            "items": non_default,
            "message": (
                f"Non-default netclass(es) present ({', '.join(non_default)}): "
                "Specctra DSN does not reliably carry all KiCad netclass properties "
                "(e.g. diff-pair gaps, custom track/via constraints) into Freerouting. "
                "Verify widths, vias and clearances with DRC after import."
            ),
        })
    if isolation:
        warnings.append({
            "kind": "isolation_class",
            "severity": "warning",
            "items": isolation,
            "message": (
                f"Possible isolation/high-clearance netclass(es) present ({', '.join(isolation)}): "
                "Specctra DSN export and Freerouting can ignore or flatten isolation rules. "
                "Check all isolation clearances with KiCad DRC and verify_board after import."
            ),
        })

    return warnings


# ---------------------------------------------------------------------------
# Specctra DSN net-subset filter (preserves fixed wiring & referenced nets)
# ---------------------------------------------------------------------------


def _tokenize_dsn(text: str) -> list[tuple[str, bool]]:
    """Tokenize Specctra DSN into ``(token, was_quoted)`` pairs."""
    tokens: list[tuple[str, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "()":
            tokens.append((ch, False))
            i += 1
        elif ch.isspace():
            i += 1
        elif ch == '"':
            if (
                len(tokens) >= 2
                and tokens[-2] == ("(", False)
                and tokens[-1] == ("string_quote", False)
            ):
                tokens.append(('"', False))
                i += 1
                continue
            j = i + 1
            buf: list[str] = []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            if j >= n:
                raise ValueError("unterminated quoted string in DSN")
            tokens.append(("".join(buf), True))
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()"':
                j += 1
            tokens.append((text[i:j], False))
            i = j
    return tokens


def _parse_dsn(text: str) -> list[Any]:
    stack: list[list[Any]] = [[]]
    for tok, quoted in _tokenize_dsn(text):
        if tok == "(" and not quoted:
            stack.append([])
        elif tok == ")" and not quoted:
            if len(stack) == 1:
                raise ValueError("unexpected closing parenthesis in DSN")
            node = stack.pop()
            stack[-1].append(node)
        else:
            stack[-1].append((tok, quoted))
    if len(stack) != 1:
        raise ValueError("unclosed parenthesis in DSN")
    if len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise ValueError("DSN must contain a single top-level S-expression")
    return stack[0][0]


def _atom_text(item: Any) -> str | None:
    if isinstance(item, tuple) and len(item) == 2:
        return item[0]
    return None


def _format_dsn(node: Any, indent: int = 0) -> str:
    if isinstance(node, tuple):
        val, quoted = node
        if quoted or not val or any(c.isspace() or c in '()"' for c in val):
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        return val
    if not node:
        return "()"
    if len(node) == 2 and node[0] == ("string_quote", False) and node[1] == ('"', False):
        return '(string_quote ")'
    has_sublist = any(isinstance(c, list) for c in node)
    if not has_sublist:
        return "(" + " ".join(_format_dsn(c) for c in node) + ")"
    pad = "  " * indent
    inner_pad = "  " * (indent + 1)
    head_parts = []
    idx = 0
    while idx < len(node) and not isinstance(node[idx], list):
        head_parts.append(_format_dsn(node[idx]))
        idx += 1
    lines = ["(" + " ".join(head_parts)]
    for child in node[idx:]:
        lines.append(inner_pad + _format_dsn(child, indent + 1))
    lines[-1] += ")" if len(lines) == 1 else ""
    if len(lines) > 1:
        return "\n".join(lines) + f"\n{pad})"
    return lines[0]


def _nets_in_wiring(root: list[Any]) -> set[str]:
    """Collect net names referenced by ``(wiring ...)`` so fixed copper stays valid."""
    referenced: set[str] = set()
    for child in root:
        if isinstance(child, list) and child and _atom_text(child[0]) == "wiring":
            for item in child[1:]:
                if not isinstance(item, list):
                    continue
                for sub in item[1:]:
                    if isinstance(sub, list) and len(sub) >= 2 and _atom_text(sub[0]) == "net":
                        name = _atom_text(sub[1])
                        if name:
                            referenced.add(name)
    return referenced


def filter_dsn_nets(dsn_text: str, target_nets: list[str] | set[str]) -> tuple[str, dict[str, Any]]:
    """Filter a Specctra DSN's ``(network ...)`` section to ``target_nets`` plus wired nets.

    Nets referenced by ``(wiring ...)`` (existing fixed copper) are preserved so they
    continue to act as obstacles without breaking the DSN. Empty ``(class ...)`` nodes
    are dropped, and any ``(class_class ...)`` rule referencing a dropped class is
    pruned as well. Returns ``(filtered_text, report)``.
    """
    tree = _parse_dsn(dsn_text)
    targets = {n for n in target_nets if isinstance(n, str) and n}
    wired = _nets_in_wiring(tree)
    keep = targets | wired

    all_nets_in_dsn: set[str] = set()
    nets_kept: list[str] = []
    nets_removed: list[str] = []
    nets_fixed: list[str] = sorted(wired - targets)
    surviving_classes: set[str] = set()
    dropped_classes: set[str] = set()
    class_class_pruned: list[str] = []

    for child in tree:
        if not (isinstance(child, list) and child and _atom_text(child[0]) == "network"):
            continue
        new_children: list[Any] = [child[0]]
        deferred_class_class: list[Any] = []
        for item in child[1:]:
            if not isinstance(item, list) or not item:
                new_children.append(item)
                continue
            tag = _atom_text(item[0])
            if tag == "net" and len(item) >= 2:
                name = _atom_text(item[1])
                if name is not None:
                    all_nets_in_dsn.add(name)
                if name in keep:
                    nets_kept.append(name)
                    new_children.append(item)
                elif name is not None:
                    nets_removed.append(name)
            elif tag == "class" and len(item) >= 2:
                cls_name = _atom_text(item[1])
                head = [item[0], item[1]]
                kept_members: list[Any] = []
                rules_and_sub: list[Any] = []
                for elem in item[2:]:
                    if isinstance(elem, list):
                        rules_and_sub.append(elem)
                    else:
                        member = _atom_text(elem)
                        if member in keep:
                            kept_members.append(elem)
                if kept_members:
                    if cls_name is not None:
                        surviving_classes.add(cls_name)
                    new_children.append(head + kept_members + rules_and_sub)
                elif cls_name is not None:
                    dropped_classes.add(cls_name)
            elif tag == "class_class" and len(item) >= 2:
                deferred_class_class.append(item)
            else:
                new_children.append(item)

        # Keep class_class rules only when all referenced classes survived.
        for cc_item in deferred_class_class:
            pair_node = cc_item[1]
            if isinstance(pair_node, list):
                tokens = pair_node[1:] if pair_node and _atom_text(pair_node[0]) == "classes" else pair_node
                ref_classes = [_atom_text(tok) for tok in tokens]
            else:
                ref_classes = [_atom_text(pair_node)]
            if any(c in dropped_classes for c in ref_classes if c is not None):
                class_class_pruned.append(" ".join(c for c in ref_classes if c))
            elif all(c in surviving_classes for c in ref_classes if c is not None):
                new_children.append(cc_item)
            else:
                class_class_pruned.append(" ".join(c for c in ref_classes if c))

        child[:] = new_children

    report = {
        "target_nets": sorted(targets),
        "nets_kept": sorted(set(nets_kept)),
        "nets_removed": sorted(set(nets_removed)),
        "nets_fixed": nets_fixed,
        "nets_missing": sorted(targets - all_nets_in_dsn),
        "dropped_classes": sorted(dropped_classes),
        "class_class_pruned": class_class_pruned,
    }
    return _format_dsn(tree) + "\n", report


# ---------------------------------------------------------------------------
# Specctra DSN keepouts over copper pours and caller-supplied corridors (#541)
# ---------------------------------------------------------------------------


def _validate_polygon(points: Any, what: str) -> list[list[float]]:
    """Validate a polygon as >=3 finite ``(x, y)`` pairs (rejecting booleans and non-finite values)."""
    if not isinstance(points, (list, tuple)) or len(points) < 3:
        raise ValueError(f"{what}: polygon must contain at least 3 [x, y] points")
    result: list[list[float]] = []
    for idx, pt in enumerate(points):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"{what}: polygon point {idx} must be a 2-element [x, y] pair")
        x, y = pt
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise ValueError(f"{what}: polygon point {idx} coordinates must be numbers, not {pt!r}")
        fx, fy = float(x), float(y)
        if not (math.isfinite(fx) and math.isfinite(fy)):
            raise ValueError(f"{what}: polygon point {idx} coordinates must be finite, got {pt!r}")
        result.append([fx, fy])
    return result


def extract_pour_keepouts(pcb_path: str | Path) -> list[dict[str, Any]]:
    """Extract copper-pour zone outlines as keepout specs from raw S-expressions.

    Reads the board copper stack via ``raw_geometry.copper_stack`` and all zones via
    ``raw_geometry.read_zones`` (CLAUDE.md hard rule 2). Rule areas (``zone.keepout``)
    are skipped because KiCad's Specctra exporter already emits them. Raises
    ``raw_geometry.RawGeometryError`` or ``ValueError`` (fail closed) on unparseable
    zones, unknown/unproven layer specs, outlines with arcs, or polygons with <3 points.
    """
    root = write_layer.load(pcb_path)
    copper_layers = raw_geometry.copper_stack(root)
    zones = raw_geometry.read_zones(root)
    keepouts: list[dict[str, Any]] = []
    for idx, zone in enumerate(zones, start=1):
        if zone.keepout:
            continue
        label = zone.name or zone.net or zone.uuid or f"zone_{idx}"
        if not zone.layers:
            raise ValueError(f"copper pour zone '{label}' has no (layer ...) or (layers ...) entry")
        layers = raw_geometry.zone_copper_layers(zone.layers, copper_layers)
        if not layers:
            continue
        if zone.holes:
            raise ValueError(
                f"copper pour zone '{label}' contains {len(zone.holes)} hole polygon(s), "
                "which cannot be emitted faithfully as a single solid DSN keepout polygon"
            )
        pts: list[tuple[float, float]] = []
        for item in zone.outline.items:
            if isinstance(item, raw_geometry.Arc):
                raise ValueError(
                    f"copper pour zone '{label}' outline contains an arc segment, "
                    "which cannot be emitted faithfully as a straight-segment DSN keepout polygon"
                )
            pts.append(item)
        polygon = _validate_polygon(pts, f"copper pour zone '{label}'")
        keepouts.append({
            "name": f"pour_{idx}_{label}",
            "source": "copper_pour",
            "net": zone.net,
            "layers": layers,
            "polygon": polygon,
        })
    return keepouts


def _normalize_corridors(
    corridors: Any,
    copper_layers: list[str],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Validate caller-supplied keepout corridors against the board's copper layers."""
    if corridors is None:
        return [], None
    if not isinstance(corridors, list):
        return None, "keepout_corridors must be a list of dicts with 'polygon' and 'layers'"
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(corridors, start=1):
        if not isinstance(entry, dict):
            return None, f"keepout_corridors[{idx}] must be a dict with 'polygon' and 'layers'"
        name = str(entry.get("name") or f"corridor_{idx}").strip()
        if not name:
            return None, f"keepout_corridors[{idx}] name must be non-empty"
        raw_layers = entry.get("layers")
        if not isinstance(raw_layers, list) or not raw_layers or not all(isinstance(ly, str) and ly.strip() for ly in raw_layers):
            return None, f"keepout corridor '{name}' must specify a non-empty list of copper layer names"
        try:
            layers = raw_geometry.zone_copper_layers(raw_layers, copper_layers)
        except raw_geometry.RawGeometryError as exc:
            return None, f"keepout corridor '{name}': {exc}"
        if not layers:
            return None, f"keepout corridor '{name}' matched no copper layers on this board"
        try:
            polygon = _validate_polygon(entry.get("polygon"), f"keepout corridor '{name}'")
        except ValueError as exc:
            return None, str(exc)
        normalized.append({
            "name": name,
            "source": "corridor",
            "layers": layers,
            "polygon": polygon,
        })
    return normalized, None


def _dsn_unit_and_scale(root: list[Any]) -> tuple[str, float]:
    """Read ``(unit <name>)`` from a parsed DSN tree and return ``(unit_name, unit_per_mm)``."""
    unit_name: str | None = None
    for child in root:
        if isinstance(child, list) and len(child) >= 2 and _atom_text(child[0]) == "unit":
            unit_name = _atom_text(child[1])
            break
    if unit_name is None:
        for child in root:
            if isinstance(child, list) and child and _atom_text(child[0]) == "parser":
                for sub in child[1:]:
                    if isinstance(sub, list) and len(sub) >= 2 and _atom_text(sub[0]) == "unit":
                        unit_name = _atom_text(sub[1])
                        break
    if unit_name is None:
        raise ValueError("DSN is missing a (unit ...) declaration")
    unit_lower = unit_name.lower()
    scale = routing_toolset._DSN_UNIT_PER_MM.get(unit_lower)
    if scale is None:
        raise ValueError(f"unsupported DSN unit {unit_name!r}")
    return unit_lower, scale


def add_dsn_keepouts(
    dsn_text: str,
    keepouts: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Inject validated ``(keepout ...)`` polygons into a Specctra DSN's ``(structure ...)`` section.

    Coordinates are converted from KiCad board millimetres to the DSN's declared ``(unit ...)``
    with Y negated (Specctra Y-up vs KiCad Y-down). Fails closed with ``ValueError`` if the
    DSN lacks ``(unit ...)`` or ``(structure ...)``, declares no ``(layer ...)`` entries in
    ``(structure ...)``, or if a keepout has invalid geometry or references an undeclared layer.
    """
    tree = _parse_dsn(dsn_text)
    if not keepouts:
        return _format_dsn(tree) + "\n", {
            "keepouts_added": 0,
            "by_source": {},
            "items": [],
        }

    unit_name, unit_per_mm = _dsn_unit_and_scale(tree)
    structure: list[Any] | None = None
    for child in tree:
        if isinstance(child, list) and child and _atom_text(child[0]) == "structure":
            structure = child
            break
    if structure is None:
        raise ValueError("DSN is missing a (structure ...) section")

    declared_layers: set[str] = set()
    for item in structure[1:]:
        if isinstance(item, list) and len(item) >= 2 and _atom_text(item[0]) == "layer":
            layer_name = _atom_text(item[1])
            if layer_name:
                declared_layers.add(layer_name)
    if not declared_layers:
        raise ValueError(
            "DSN (structure ...) declares no (layer ...) entries; cannot validate keepout layers"
        )

    added_items: list[dict[str, Any]] = []
    by_source: Counter[str] = Counter()
    total_nodes = 0
    for idx, ko in enumerate(keepouts, start=1):
        if not isinstance(ko, dict):
            raise ValueError(f"keepout {idx} must be a dict")
        name = str(ko.get("name") or f"keepout_{idx}").strip()
        if not name:
            raise ValueError(f"keepout {idx} has an empty name")
        layers = ko.get("layers")
        if not isinstance(layers, list) or not layers or not all(isinstance(ly, str) and ly for ly in layers):
            raise ValueError(f"keepout '{name}' must have a non-empty list of layer names")
        polygon = _validate_polygon(ko.get("polygon"), f"keepout '{name}'")
        source = str(ko.get("source") or "custom")
        unknown = [ly for ly in layers if ly not in declared_layers]
        if unknown:
            raise ValueError(
                f"keepout '{name}' references layer(s) {unknown} not declared in DSN (structure ...)"
            )
        for layer in layers:
            poly_node: list[Any] = [("polygon", False), (layer, False), ("0", False)]
            for x, y in polygon:
                y_neg = 0.0 if y == 0.0 else -y
                poly_node.append((routing_toolset._dsn_number(x * unit_per_mm), False))
                poly_node.append((routing_toolset._dsn_number(y_neg * unit_per_mm), False))
            ko_node: list[Any] = [("keepout", False), (name, True), poly_node]
            structure.append(ko_node)
            total_nodes += 1
        by_source[source] += 1
        added_items.append({"name": name, "source": source, "layers": list(layers), "vertices": len(polygon)})

    return _format_dsn(tree) + "\n", {
        "keepouts_added": total_nodes,
        "unit": unit_name,
        "unit_per_mm": unit_per_mm,
        "by_source": dict(by_source),
        "items": added_items,
    }


# ---------------------------------------------------------------------------
# Plateau placement hint (raw S-expression pad coordinates — hard rule 2)
# ---------------------------------------------------------------------------


def _pad_positions_by_net(root: Any) -> list[dict[str, Any]]:
    """Read board-absolute pad coordinates from raw ``(at ...)`` S-expressions."""
    nets = raw_geometry.net_table(root)
    pads: list[dict[str, Any]] = []
    for fp_node in raw_geometry._children(root, "footprint"):
        ref = raw_geometry.reference_of(fp_node) or "?"
        try:
            fx, fy, fang = raw_geometry.at_of(fp_node, f"footprint {ref}")
        except raw_geometry.RawGeometryError:
            continue
        for pad_node in raw_geometry._children(fp_node, "pad"):
            net_node = raw_geometry.child(pad_node, "net")
            if net_node is None or not net_node.values:
                continue
            try:
                net_name = raw_geometry.net_name(pad_node, nets)
                lx, ly, _ang = raw_geometry.at_of(pad_node, f"{ref} pad")
            except raw_geometry.RawGeometryError:
                continue
            if not net_name:
                continue
            wx, wy = raw_geometry.place((fx, fy), fang, (lx, ly))
            pads.append({"ref": ref, "net": net_name, "x": wx, "y": wy})
    return pads


def compute_plateau_hint(
    pcb_path: str | Path,
    open_by_net: dict[str, int] | None = None,
    *,
    window_mm: float = 5.0,
) -> dict[str, Any] | None:
    """Identify the top bottleneck net and densest pad cluster area from raw S-expressions."""
    try:
        root = write_layer.load(pcb_path)
        pads = _pad_positions_by_net(root)
    except Exception:  # noqa: BLE001 - best-effort diagnostic hint, never fails a run
        return None
    if not pads:
        return None

    if open_by_net:
        ranked = sorted(
            ((net, count) for net, count in open_by_net.items() if count > 0),
            key=lambda kv: (-kv[1], kv[0]),
        )
    else:
        counts = Counter(p["net"] for p in pads)
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    if not ranked:
        return None

    top_net, top_count = ranked[0]
    top_set = {n for n, _ in ranked[:5]}
    focus_pads = [p for p in pads if p["net"] in top_set] or pads

    half = max(0.5, float(window_mm) / 2.0)
    best_cluster: list[dict[str, Any]] = []
    for center in focus_pads:
        cx, cy = center["x"], center["y"]
        in_box = [
            p for p in pads
            if (cx - half) <= p["x"] <= (cx + half) and (cy - half) <= p["y"] <= (cy + half)
        ]
        if len(in_box) > len(best_cluster):
            best_cluster = in_box

    refs = sorted({p["ref"] for p in best_cluster})
    area = {
        "min_x": round(min(p["x"] for p in best_cluster), 3),
        "min_y": round(min(p["y"] for p in best_cluster), 3),
        "max_x": round(max(p["x"] for p in best_cluster), 3),
        "max_y": round(max(p["y"] for p in best_cluster), 3),
        "pad_count": len(best_cluster),
        "refs": refs[:10],
    }
    return {
        "bottleneck_net": top_net,
        "bottleneck_open_count": top_count,
        "top_bottleneck_nets": [{"net": n, "open_count": c} for n, c in ranked[:5]],
        "cluster_area_mm": area,
        "hint": (
            f"Routing plateaued at net '{top_net}' ({top_count} open); "
            f"densest pad cluster is around ({area['min_x']}, {area['min_y']})–"
            f"({area['max_x']}, {area['max_y']}) mm ({area['pad_count']} pads, "
            f"refs: {', '.join(area['refs'][:5])}) — consider adjusting placement or fanout."
        ),
    }


# ---------------------------------------------------------------------------
# Helpers for normalizing stages & measuring open connections
# ---------------------------------------------------------------------------


def _normalize_stages(stages: Any, default_max_passes: int) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(stages, list) or not stages:
        return None, "stages must be a non-empty list of net lists or stage dicts"
    if type(default_max_passes) is not int or not (_PASS_LIMIT_MIN <= default_max_passes <= _PASS_LIMIT_MAX):
        return None, f"max_passes must be an integer in {_PASS_LIMIT_MIN}..{_PASS_LIMIT_MAX}, not {default_max_passes!r}"

    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(stages, start=1):
        role: str | None = None
        lock_after = True
        if isinstance(entry, list):
            nets = entry
            mp = default_max_passes
            name = f"stage_{idx}"
        elif isinstance(entry, dict):
            nets = entry.get("nets")
            mp = entry.get("max_passes", default_max_passes)
            name = str(entry.get("name") or f"stage_{idx}")
            raw_role = entry.get("role")
            if raw_role is not None:
                if not isinstance(raw_role, str) or not raw_role.strip():
                    return None, f"stage {idx} ('{name}') role must be a non-empty string when supplied"
                role = raw_role.strip()
            if "lock_after" in entry:
                if not isinstance(entry["lock_after"], bool):
                    return None, f"stage {idx} ('{name}') lock_after must be a boolean"
                if entry["lock_after"] is not True:
                    return None, (
                        f"stage {idx} ('{name}') lock_after=False is not supported: "
                        "pcbnew_specctra.py always locks existing copper on the scratch copy "
                        "so earlier stages (e.g. sense or power nets) remain fixed for later stages."
                    )
                lock_after = True
        else:
            return None, f"stage {idx} must be a list of net names or a dict with 'nets'"
        if not isinstance(nets, list) or not nets or not all(isinstance(n, str) and n.strip() for n in nets):
            return None, f"stage {idx} ('{name}') must specify a non-empty list of net name strings"
        if type(mp) is not int or not (_PASS_LIMIT_MIN <= mp <= _PASS_LIMIT_MAX):
            return None, f"stage {idx} ('{name}') max_passes must be an integer in {_PASS_LIMIT_MIN}..{_PASS_LIMIT_MAX}"
        normalized.append({
            "name": name,
            "nets": list(dict.fromkeys(nets)),
            "max_passes": mp,
            "role": role,
            "lock_after": lock_after,
        })
    return normalized, None


def _measure_open(pcb_path: Path) -> tuple[int, dict[str, int]]:
    """Return ``(total_unconnected, per_net_counts)`` from ``board.get_ratsnest()``."""
    board = write_layer.load_pcb(pcb_path)
    rats = board.get_ratsnest()
    by_net: Counter[str] = Counter()
    for item in rats:
        net = getattr(item, "net_name", None) or getattr(item, "net", None)
        if isinstance(net, str) and net:
            by_net[net] += 1
    return len(rats), dict(by_net)


def _stage_copper_diff(base_pcb: Path, final_pcb: Path) -> dict[str, Any]:
    """Compute final diff between ``base_pcb`` and ``final_pcb`` via KRT delta + raw S-expressions.

    Raises ``ValueError`` if the two diffs disagree on segment/via counts or if existing
    copper was removed.
    """
    delta = routing_toolset.krt_backend.route_delta(base_pcb, final_pcb)
    raw = routing_toolset.raw_copper_delta(write_layer.load(base_pcb), write_layer.load(final_pcb))
    added_kinds = Counter(key[0] for key in raw["added"].elements())
    if (added_kinds["segment"], added_kinds["via"]) != (len(delta["trace_specs"]), len(delta["via_specs"])):
        raise ValueError(
            f"staged copper diff mismatch: raw S-expressions {dict(added_kinds)}, "
            f"route_delta {len(delta['trace_specs'])} segments and {len(delta['via_specs'])} vias"
        )
    if raw["removed"]:
        raise ValueError(f"staged routing removed {sum(raw['removed'].values())} existing copper item(s)")
    expected_copper = sorted(key for key in raw["added"].elements() if key[0] != "arc")
    return {
        "trace_specs": delta["trace_specs"],
        "via_specs": delta["via_specs"],
        "expected_copper": expected_copper,
        "arcs_not_applied": added_kinds["arc"],
    }


def _incomplete(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "incomplete", "ok": False, "reason": reason, **extra}


# ---------------------------------------------------------------------------
# Public propose / confirm tools
# ---------------------------------------------------------------------------


def propose_staged_freerouting(
    pcb_path: str | Path,
    stages: list[list[str] | dict[str, Any]],
    *,
    max_passes: int = 40,
    timeout_seconds: int = 300,
    java_path: str | None = None,
    lock_nets: list[str] | None = None,
    lock_all_existing: bool = True,
    keepout_pours: bool = True,
    keepout_corridors: list[dict[str, Any]] | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run staged Freerouting net subsets on a scratch copy and propose the result.

    Source board is never modified. Call ``confirm_staged_freerouting`` with the
    returned ``revision_token`` to write the verified result into a new revision.
    """
    src = Path(pcb_path)
    if not src.is_file():
        return _incomplete(f"file not found: {pcb_path}")

    norm_stages, err = _normalize_stages(stages, max_passes)
    if err or norm_stages is None:
        return {"status": "error", "ok": False, "reason": err or "invalid stages"}

    if not isinstance(keepout_pours, bool):
        return {"status": "error", "ok": False, "reason": "keepout_pours must be a boolean"}

    if lock_all_existing is not True:
        return {
            "status": "error",
            "ok": False,
            "reason": (
                "lock_all_existing=False is not supported: KiCad's Specctra exporter/importer "
                "(pcbnew_specctra.py) always locks existing copper on the scratch copy so prior "
                "tracks are never ripped up."
            ),
        }

    locked_set: set[str] = set()
    if lock_nets is not None:
        if not isinstance(lock_nets, list) or not all(isinstance(n, str) and n for n in lock_nets):
            return {"status": "error", "ok": False, "reason": "lock_nets must be a list of non-empty net names"}
        locked_set = set(lock_nets)
        for stage in norm_stages:
            overlap = sorted(set(stage["nets"]) & locked_set)
            if overlap:
                return {
                    "status": "error",
                    "ok": False,
                    "reason": (
                        f"stage '{stage['name']}' targets locked net(s) {overlap}; "
                        "remove them from the stage or from lock_nets."
                    ),
                }

    if refused := rule_files.refusal(src, "staged Freerouting"):
        return refused

    try:
        board = write_layer.load_pcb(src)
        raw_geometry.board_copper_layers(board._sexp)
        copper_layers = raw_geometry.copper_stack(board._sexp)
    except Exception as exc:  # noqa: BLE001
        return _incomplete(f"could not load board: {exc}")

    # Validate output_dir before running expensive router subprocesses.
    out_dir = Path(output_dir) if output_dir is not None else checkpoint.default_output_dir(src, _OUTPUT_SUFFIX)
    if problem := checkpoint.output_dir_problem(src, out_dir, what="staged Freerouting"):
        return {"status": "error", "ok": False, "reason": problem}

    # Validate and collect DSN keepouts (copper pours + caller corridors) before invoking Freerouting.
    corridor_keepouts, corridor_err = _normalize_corridors(keepout_corridors, copper_layers)
    if corridor_err or corridor_keepouts is None:
        return {"status": "error", "ok": False, "reason": corridor_err or "invalid keepout_corridors"}

    pour_keepouts: list[dict[str, Any]] = []
    if keepout_pours:
        try:
            pour_keepouts = extract_pour_keepouts(src)
        except (raw_geometry.RawGeometryError, ValueError) as exc:
            return _incomplete(f"could not extract copper pour keepouts from raw S-expressions: {exc}")
    all_keepouts = pour_keepouts + corridor_keepouts

    # Resolve & verify Java + pinned Freerouting jar SHA-256.
    try:
        java = routing_toolset.find_java(java_path) if java_path else routing_toolset.find_java()
        jar, jar_sha256 = find_and_verify_freerouting_jar(src)
    except routing_toolset.FreeroutingError as exc:
        return _incomplete(str(exc))

    warnings = dsn_rule_warnings(src)
    try:
        unrouted_before, open_by_net = _measure_open(src)
    except Exception as exc:  # noqa: BLE001
        return _incomplete(f"could not measure initial unconnected items: {exc}")

    stage_reports: list[dict[str, Any]] = []
    plateau_hints: list[dict[str, Any]] = []
    all_flags: set[str] = set()
    prior_routed_nets: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="boardproof_fr_staged_") as tmp_dir:
        tmp = Path(tmp_dir)
        scratch_dir = tmp / "scratch"
        scratch_pcb = checkpoint.copy_project(src, scratch_dir)
        prev_open = unrouted_before

        for idx, stage in enumerate(norm_stages, start=1):
            stage_dir = tmp / f"stage_{idx}"
            stage_dir.mkdir(parents=True, exist_ok=True)
            locked_from_prior = sorted(prior_routed_nets)
            try:
                export = routing_toolset.export_dsn_with_kicad(scratch_pcb, stage_dir / "dsn")
                dsn_path = Path(export["dsn_path"])
                try:
                    filtered_text, filter_report = filter_dsn_nets(
                        dsn_path.read_text(encoding="utf-8"), stage["nets"]
                    )
                except ValueError as exc:
                    return _incomplete(f"stage {idx} ({stage['name']}): invalid DSN: {exc}")

                if filter_report["nets_missing"]:
                    return _incomplete(
                        f"stage {idx} ({stage['name']}): target net(s) not present in DSN: "
                        f"{filter_report['nets_missing']}"
                    )

                keepout_report: dict[str, Any] = {"keepouts_added": 0, "by_source": {}, "items": []}
                if all_keepouts:
                    try:
                        filtered_text, keepout_report = add_dsn_keepouts(filtered_text, all_keepouts)
                    except ValueError as exc:
                        return _incomplete(f"stage {idx} ({stage['name']}): could not inject DSN keepouts: {exc}")

                filtered_dsn = stage_dir / "stage.dsn"
                filtered_dsn.write_text(filtered_text, encoding="utf-8")

                stage_ses = stage_dir / "stage.ses"
                log = routing_toolset.run_freerouting(
                    filtered_dsn,
                    stage_ses,
                    max_passes=stage["max_passes"],
                    timeout=timeout_seconds,
                    java_path=str(java),
                    jar_path=jar,
                )
                imported = routing_toolset.import_ses_with_kicad(export, stage_ses, stage_dir / "routed")
                stage_flags = routing_toolset._freerouting_flags(imported)
                all_flags.update(stage_flags)

                # Apply this stage's copper onto the scratch board through write_layer
                # so the next stage treats it as existing fixed copper.
                if imported["trace_specs"] or imported["via_specs"]:
                    routing_toolset._apply_specs(
                        scratch_pcb,
                        imported["trace_specs"],
                        imported["via_specs"],
                        expected_copper=imported["expected_copper"],
                    )
                open_after, open_by_net_after = _measure_open(scratch_pcb)
            except routing_toolset.BoardChangedDuringRouting as exc:
                return routing_toolset._board_changed(exc)
            except routing_toolset.KicadSpecctraError as exc:
                return _incomplete(f"stage {idx} ({stage['name']}): Specctra export/import failed: {exc}")
            except routing_toolset.FreeroutingError as exc:
                return _incomplete(f"stage {idx} ({stage['name']}): Freerouting failed: {exc}")
            except write_layer.WriteLayerError as exc:
                return _incomplete(f"stage {idx} ({stage['name']}): scratch write failed: {exc}")

            plateaued = open_after >= prev_open
            hint = None
            if plateaued and open_after > 0:
                hint = compute_plateau_hint(scratch_pcb, open_by_net_after)
                if hint is not None:
                    plateau_hints.append({"stage": stage["name"], **hint})

            stage_reports.append({
                "name": stage["name"],
                "role": stage["role"],
                "nets": stage["nets"],
                "max_passes": stage["max_passes"],
                "lock_all_existing": True,
                "lock_after": stage["lock_after"],
                "lock_nets": sorted(locked_set),
                "locked_from_prior_stages": locked_from_prior,
                "dsn_filter": filter_report,
                "dsn_keepouts": keepout_report,
                "trace_count": len(imported["trace_specs"]),
                "via_count": len(imported["via_specs"]),
                "open_before": prev_open,
                "open_after": open_after,
                "plateaued": plateaued,
                "placement_hint": hint,
                "router_flags": stage_flags,
                "freerouting_log": log,
                "ses_import": imported.get("import"),
            })
            routed_in_stage = {
                str(spec["net"])
                for spec in (*imported["trace_specs"], *imported["via_specs"])
                if isinstance(spec, dict) and isinstance(spec.get("net"), str) and spec["net"]
            }
            prior_routed_nets.update(routed_in_stage)
            prev_open = open_after
            open_by_net = open_by_net_after

        try:
            diff = _stage_copper_diff(src, scratch_pcb)
        except Exception as exc:  # noqa: BLE001
            return _incomplete(f"could not diff staged result against source board: {exc}")

    if diff.get("arcs_not_applied"):
        all_flags.add("arcs_not_applied")
    router_flags = sorted(all_flags)
    stage_order = [
        {"name": s["name"], "role": s["role"], "nets": s["nets"], "lock_after": s["lock_after"]}
        for s in norm_stages
    ]

    payload = {
        "out_dir": str(out_dir),
        "trace_specs": diff["trace_specs"],
        "via_specs": diff["via_specs"],
        "expected_copper": diff["expected_copper"],
        "stages": stage_reports,
        "stage_order": stage_order,
        "dsn_keepouts": {
            "keepout_pours": keepout_pours,
            "pour_keepout_count": len(pour_keepouts),
            "corridor_keepout_count": len(corridor_keepouts),
        },
        "dsn_warnings": warnings,
        "plateau_hints": plateau_hints,
        "router_flags": router_flags,
    }
    try:
        token = _PENDING.issue(src, payload)
    except checkpoint.Refused as exc:
        return _incomplete(str(exc))

    return {
        "status": "pending_confirmation",
        "revision_token": token,
        "output_dir": str(out_dir),
        "java": routing_toolset.java_report(java),
        "freerouting_jar": str(jar),
        "freerouting_jar_sha256": jar_sha256,
        "trace_count": len(diff["trace_specs"]),
        "via_count": len(diff["via_specs"]),
        "unrouted_before": unrouted_before,
        "unrouted_after_scratch": prev_open,
        "open_by_net_after_scratch": open_by_net,
        "stages": stage_reports,
        "stage_order": stage_order,
        "dsn_keepouts": payload["dsn_keepouts"],
        "dsn_warnings": warnings,
        "plateau_hints": plateau_hints,
        "router_flags": router_flags,
        "requires_acknowledgement": bool(router_flags),
        "separate_steps": _SEPARATE_STEPS_NOTE,
        "note": _NOT_ROUTED_NOTE,
    }


def confirm_staged_freerouting(
    pcb_path: str | Path,
    revision_token: str,
    *,
    drc: Any = None,
) -> dict[str, Any]:
    """Apply a proposed staged Freerouting diff onto a new revision via checkpoint and write_layer."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused

    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="staged Freerouting"):
        return {"status": "error", "ok": False, "reason": problem}

    def write(tmp: Path) -> dict[str, Any]:
        copied_pcb = checkpoint.copy_project(src, tmp)
        if entry["trace_specs"] or entry["via_specs"]:
            try:
                write_check = routing_toolset._apply_specs(
                    copied_pcb,
                    entry["trace_specs"],
                    entry["via_specs"],
                    expected_copper=entry["expected_copper"],
                )
            except write_layer.WriteLayerError as exc:
                if exc.code == checkpoint.WRITE_NOT_VERIFIED:
                    mismatches = [
                        checkpoint.mismatch(copied_pcb.name, m.get("item", "copper"), m.get("expected"), m.get("actual"))
                        if isinstance(m, dict)
                        else checkpoint.mismatch(copied_pcb.name, "copper", "expected", str(m))
                        for m in (exc.details.get("mismatches") or [str(exc)])
                    ]
                    raise checkpoint.NotVerified(str(exc), mismatches) from exc
                raise checkpoint.Failed("error", str(exc), ok=False, code=exc.code) from exc
        else:
            write_check = {"status": "ok", "traces_added": 0, "vias_added": 0}
        return {"pcb": copied_pcb, "write_check": write_check}

    def verify(tmp: Path, state: dict[str, Any]) -> dict[str, Any]:
        copied_pcb: Path = state["pcb"]
        # Reload and confirm added copper matches expected_copper (self-check).
        try:
            delta = routing_toolset.raw_copper_delta(write_layer.load(src), write_layer.load(copied_pcb))
        except Exception as exc:  # noqa: BLE001
            raise checkpoint.NotVerified(
                f"could not reload written revision for verification: {exc}",
                [checkpoint.mismatch(copied_pcb.name, "reload", "readable board", str(exc))],
            ) from exc
        if delta["removed"]:
            raise checkpoint.NotVerified(
                "CRITICAL: staged Freerouting removed existing copper",
                [
                    checkpoint.mismatch(
                        copied_pcb.name,
                        "removed_copper",
                        "0 removed items",
                        f"{sum(delta['removed'].values())} removed items",
                    )
                ],
            )
        actual = sorted(key for key in delta["added"].elements() if key[0] != "arc")
        expected = sorted(entry["expected_copper"])
        if actual != expected:
            mismatches = [
                checkpoint.mismatch(
                    copied_pcb.name,
                    "copper_delta",
                    f"{len(expected)} expected items",
                    f"{len(actual)} actual items",
                )
            ]
            raise checkpoint.NotVerified(
                "CRITICAL: written staged Freerouting copper failed read-back verification",
                mismatches,
            )

        # Run KiCad DRC on the new revision (optional stub in unit tests).
        try:
            if drc is not None:
                drc_report = drc(copied_pcb)
            else:
                kicad_cli.ensure_kicad_cli_on_path()
                drc_report = kicad_cli.run_drc(copied_pcb)
            if (
                not isinstance(drc_report, dict)
                or not isinstance(drc_report.get("violations"), list)
                or not isinstance(drc_report.get("unconnected_items"), list)
            ):
                drc_summary: dict[str, Any] = {
                    "status": "incomplete",
                    "reason": "DRC output did not contain list 'violations' and 'unconnected_items'",
                }
            else:
                drc_summary = {
                    "violation_count": len(drc_report["violations"]),
                    "unconnected_count": len(drc_report["unconnected_items"]),
                }
        except Exception as exc:  # noqa: BLE001
            drc_summary = {"status": "incomplete", "reason": f"applied but DRC could not run: {exc}"}

        return {
            "output_pcb": str(out_dir / src.name),
            "traces_applied": len(entry["trace_specs"]),
            "vias_applied": len(entry["via_specs"]),
            "write_check": state["write_check"],
            "drc_after": drc_summary,
            "dsn_warnings": entry["dsn_warnings"],
            "plateau_hints": entry["plateau_hints"],
        }

    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=write,
        verify=verify,
        success="confirmed",
        before_verified="staged Freerouting failed before a revision was verified",
        note=_NOT_ROUTED_NOTE,
    )
    if built["status"] == "confirmed":
        _PENDING.spend(revision_token)
        built["separate_steps"] = _SEPARATE_STEPS_NOTE
        built["note"] = _NOT_ROUTED_NOTE
    return built
