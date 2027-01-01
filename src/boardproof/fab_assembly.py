"""BOM rows, CPL placements and the caller's rotation and position tables for the fab export (issues 517, 705).

Pure functions; ``toolsets/manufacturing.py`` writes the files.

* **BOM.** One row per part identity (LCSC, else MPN) with one value and footprint; parts of one
  identity that name different MPNs (or, without LCSC, different manufacturers) get separate rows.
  A part with neither number gets a row of its own and is listed, never grouped or dropped. Every
  LCSC number and MPN is in the file, in an added column where the fab's format has none.
* **CPL.** Positions, rotations and sides come from the board's raw ``(at ...)``, ``(layer ...)``
  and ``(attr ...)`` tokens (CLAUDE.md hard rule 2), in the frame of ``kicad-cli pcb export pos
  --use-drill-file-origin``: page millimetres, y up, from the aux origin, bottom-side x not
  negated: the footprint's origin, as there. One exception: a footprint with
  ``(attr through_hole)``, or with neither that nor ``smd`` but a numbered through-hole pad whose
  number no surface pad shares, is placed at the centre of the box round its numbered pads. Each
  pad counts with the size of its front copper round its ``(at)``, the hole; a drill offset, which
  moves the copper off the hole, is not counted (issue 603: JLCPCB's help page asks for "the
  component centroid" and names neither holes nor copper; the leads stand in the holes).
* **Position.** The caller's ``position_offsets`` names the point of a footprint to place, from the
  footprint's origin and in the frame of KiCad's footprint editor: mm, x right, y down, at 0
  degrees, seen from the top. It takes the place of the pad centre above and is never added to it.
  KiCad stores a footprint flipped to the bottom with y negated and then turns it by the stored
  angle (measured with pcbnew 10.0.9), so the same is done here. Every part whose position is not
  KiCad's own is listed, with either cause.
* **Rotation.** No correction ships with the project (no verifiable source): only the caller's
  table is applied, and every uncorrected part is listed. ``kicad_tools``' built-in per-fab
  tables are deliberately not used.
"""

from __future__ import annotations

import csv
import fnmatch
import io
import math
from dataclasses import dataclass, replace
from typing import Any

from boardproof import raw_geometry

ROTATION_NOTE = (
    "Only the rotation_corrections you passed are applied (added to KiCad's angle, counter-clockwise). "
    "Every other rotation is KiCad's own and unverified against the fab's part orientation; so is the "
    "bottom-side convention. Check the fab's placement preview before ordering."
)
POSITION_NOTE = (
    "Offsets are [x, y] in mm from the footprint's origin in the frame of KiCad's footprint editor: x right, y down, at 0 degrees, "
    "seen from the top; the export turns them by KiCad's angle and mirrors them for a bottom part. by_offset: parts placed at your "
    "position_offsets, which replaces the pad centre. at_pad_centre: through-hole parts placed at the centre of their pads instead "
    "of KiCad's position. Every other part stands at KiCad's position. None of it is verified against the fab's part data: check "
    "the fab's placement preview before ordering."
)


@dataclass(frozen=True)
class Placement:
    reference: str
    value: str
    footprint: str
    x: float
    y: float
    rotation: float  # KiCad's stored angle, degrees
    layer: str  # F.Cu or B.Cu
    origin: tuple[float, float] | None = None  # the footprint's own origin, KiCad's position, in the frame of x and y


# --------------------------------------------------------------------------- BOM


def _first(group: list[Any], name: str) -> str:
    """The first non-empty ``name`` among a row's parts."""
    return next((v for i in group if (v := getattr(i, name))), "")


def part_groups(items: list[Any]) -> list[list[Any]]:
    """The BOM rows: items sharing LCSC (else MPN), value and footprint. They are split only where
    two name different MPNs (without LCSC: different manufacturers); an empty one then stays in a
    row of its own. An item with neither number is alone."""
    identities: dict[tuple, list[Any]] = {}
    for item in items:
        if item.lcsc:
            key: tuple = ("lcsc", item.lcsc, item.value, item.footprint)
        elif item.mpn:
            key = ("mpn", item.mpn, item.value, item.footprint)
        else:
            key = ("single", item.reference)
        identities.setdefault(key, []).append(item)
    groups: list[list[Any]] = []
    for key, members in identities.items():
        name = "mpn" if key[0] == "lcsc" else "manufacturer"
        if len({getattr(i, name) for i in members} - {""}) < 2:
            groups.append(members)
            continue
        split: dict[str, list[Any]] = {}
        for item in members:
            split.setdefault(getattr(item, name), []).append(item)
        groups += split.values()
    return sorted(
        groups,
        key=lambda g: (g[0].value, g[0].footprint, g[0].lcsc, _first(g, "mpn"), min(i.reference for i in g)),
    )


def bom_csv(groups: list[list[Any]], fab_family: str) -> tuple[str, list[str]]:
    """The BOM text in ``fab_family``'s columns, plus the columns added so that no part number is
    lost: a format without an LCSC or an MPN column gets one when any row has that number."""
    from kicad_tools.export.bom_formats import get_bom_formatter

    headers = list(get_bom_formatter(fab_family).get_headers())
    extra: list[str] = []
    has_lcsc = any(h in headers for h in ("LCSC Part #", "LCSC"))
    has_mpn = any(h in headers for h in ("MPN", "Mfr. Part #", "Manufacturer Part Number/Seeed SKU"))
    if not has_mpn and any(_first(g, "mpn") for g in groups):
        extra += ["MPN", "Manufacturer"]
    if not has_lcsc and any(g[0].lcsc for g in groups):
        extra.append("LCSC Part #")

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(headers + extra)
    for number, group in enumerate(groups, 1):
        first = group[0]
        refs = ",".join(sorted(i.reference for i in group))
        mpn, manufacturer = _first(group, "mpn"), _first(group, "manufacturer")
        cells = {
            "Comment": first.value, "Value": first.value, "Description/Value": first.value,
            "Designator": refs, "Reference": refs, "Part/Designator": refs,
            "Footprint": first.footprint, "Package/Footprint": first.footprint,
            "LCSC Part #": first.lcsc, "LCSC": first.lcsc,
            "MPN": mpn, "Mfr. Part #": mpn, "Manufacturer Part Number/Seeed SKU": mpn,
            "Manufacturer": manufacturer,
            "Item": number, "Qty": len(group), "Quantity": len(group),
        }
        writer.writerow([cells[h] for h in headers + extra])
    return out.getvalue(), extra


def part_number_conflicts(groups: list[list[Any]]) -> list[dict[str, Any]]:
    """Part numbers that appear on more than one row (different value, footprint or other number),
    then rows whose parts name more than one manufacturer (the file shows at most the first one
    named, by part order)."""
    rows: dict[tuple[str, str], list[list[Any]]] = {}
    for group in groups:
        for kind, number in (("lcsc", group[0].lcsc), ("mpn", _first(group, "mpn"))):
            if number:
                rows.setdefault((kind, number), []).append(group)
    conflicts = [
        {kind: number, "references": sorted(i.reference for g in found for i in g)}
        for (kind, number), found in sorted(rows.items())
        if len(found) > 1
    ]
    for group in groups:
        makers = sorted({i.manufacturer for i in group} - {""})
        if len(makers) > 1:
            kind, number = ("lcsc", group[0].lcsc) if group[0].lcsc else ("mpn", group[0].mpn)
            conflicts.append(
                {kind: number, "references": sorted(i.reference for i in group), "manufacturers": makers})
    return conflicts


# --------------------------------------------------------------------------- nothing to fit


def _bare_kind(footprint: Any, lib_id: str, marks: frozenset[str] = frozenset({"exclude_from_bom", "exclude_from_pos_files"})) -> str:
    """"net tie" or "mounting hole" when the footprint is proven to be one, else ""."""
    pads = [_atoms(node) for node in _children(footprint, "pad")]
    groups = {n.strip() for node in _children(footprint, "net_tie_pad_groups") for text in _atoms(node)
              for n in str(text).split(",") if n.strip()}
    if pads and all(atoms and str(atoms[0]) in groups for atoms in pads):  # copper that only joins its own pads
        return "net tie"
    if len(pads) == 1 and len(pads[0]) > 1 and not str(pads[0][0]) and str(pads[0][1]) == "np_thru_hole":
        return "mounting hole"
    # a hole with a plated, numbered or soldered pad can carry a fitted nut: only the board's own marks (``marks``) say it does not
    numbers = {str(atoms[0]) for atoms in pads if atoms and str(atoms[0])}
    drilled = any(len(atoms) > 1 and str(atoms[1]) in ("thru_hole", "np_thru_hole") for atoms in pads)
    marked = marks <= _attributes(footprint)
    if marked and "mountinghole" in lib_id.lower() and len(numbers) <= 1 and drilled:
        return "mounting hole"
    return ""


def nothing_to_fit(root: Any) -> dict[str, tuple[str, str]]:
    """``{reference: (footprint name, kind)}`` of the footprints of ``root`` that are nothing to buy or place (issue 914),
    proven by their shape: a net tie (every pad in ``net_tie_pad_groups``) or a mounting hole (an unnumbered unplated hole as
    the only pad; with another pad only a MountingHole footprint with at most one pad number that the board marks
    ``exclude_from_bom`` and ``exclude_from_pos_files``). A reference that two footprints carry is not listed. Whether the
    part has a part number is the caller's to ask."""
    out: dict[str, tuple[str, str]] = {}
    seen: set[str] = set()
    for node in _children(root, "footprint"):
        reference = raw_geometry.reference_of(node)
        if reference in seen:
            out.pop(reference, None)
            continue
        seen.add(reference)
        lib_id = str(_atoms(node)[0]) if _atoms(node) else ""
        if reference and (kind := _bare_kind(node, lib_id)):
            out[reference] = (lib_id, kind)
    return out


# --------------------------------------------------------------------------- CPL


def _children(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _atoms(node: Any) -> list[Any]:
    return [c.value for c in node.children if c.is_atom]


def value_of(footprint: Any) -> str:
    for child in footprint.children:
        if child.is_atom or len(child.children) < 2:
            continue
        if (child.name, child.children[0].value) in (("property", "Value"), ("fp_text", "value")):
            return str(child.children[1].value)
    return ""


def _attributes(footprint: Any) -> set[str]:
    return {str(a) for node in _children(footprint, "attr") for a in _atoms(node)}


def _centroid_offset(footprint: Any, origin: tuple[float, float], angle: float, owner: str) -> tuple[float, float]:
    """Page offset from the footprint origin to the centre of the box round its numbered pads, for a
    through-hole part (whose origin is usually pin 1); (0, 0) for any other. The footprint's own
    attribute decides, as in KiCad: ``smd`` keeps the origin whatever pads it has. Only a
    footprint with neither ``smd`` nor ``through_hole`` is judged by its pads. Each pad's front
    copper is taken round its ``(at)``, the hole, without the drill offset (module docstring)."""
    attributes = _attributes(footprint)
    if "smd" in attributes:
        return (0.0, 0.0)
    pads = [(node, _atoms(node)) for node in _children(footprint, "pad")]
    numbered = [(node, atoms) for node, atoms in pads if atoms and str(atoms[0])]
    smd = {str(atoms[0]) for _, atoms in numbered if atoms[1] == "smd"}
    through = "through_hole" in attributes or any(
        atoms[1] == "thru_hole" and str(atoms[0]) not in smd for _, atoms in numbered
    )
    if not through or not numbered:
        return (0.0, 0.0)
    corners = []
    for node, _ in numbered:
        pad = raw_geometry.read_pad(node, origin, angle, owner, None)
        corners += [raw_geometry.place(pad.at_mm, pad.angle_deg, (x, y))
                    for x1, y1, x2, y2 in raw_geometry.copper_boxes(pad) for x in (x1, x2) for y in (y1, y2)]
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    return ((min(xs) + max(xs)) / 2 - origin[0], (min(ys) + max(ys)) / 2 - origin[1])


def placements(root: Any, schematic_dnp: set[str], nothing: dict[str, str] | None = None) -> tuple[list[Placement], list[dict[str, str]]]:
    """``(placements, left_out)`` for every footprint of the parsed board ``root``; ``left_out``
    names each footprint not in the CPL and why (``nothing``: {reference: why} of the parts that are nothing to place). Raises RawGeometryError on a missing or
    malformed token and on a footprint on neither outer copper side."""
    raw_geometry.board_copper_layers(root)  # raises where a copper layer cannot be told by its name
    aux_x, aux_y = raw_geometry.read_origins(root).aux_axis_mm
    out: list[Placement] = []
    left_out: list[dict[str, str]] = []
    for node in _children(root, "footprint"):
        reference = raw_geometry.reference_of(node)
        attributes = _attributes(node)
        reason = (
            "exclude_from_pos_files (board)" if "exclude_from_pos_files" in attributes
            else "dnp (board)" if "dnp" in attributes
            else "dnp (schematic)" if reference in schematic_dnp
            else "drawing only: no reference and no pad" if not reference and not _children(node, "pad")
            else (nothing or {}).get(reference, "")
        )
        if reason:
            left_out.append({"reference": reference, "reason": reason})
            continue
        lib_id = str(_atoms(node)[0]) if _atoms(node) else ""
        what = f"footprint {reference or lib_id or '?'}"
        x, y, angle = raw_geometry.at_of(node, what)
        layers = _children(node, "layer")
        layer = str(layers[0].values[0]) if layers and layers[0].values else ""
        if layer not in ("F.Cu", "B.Cu"):
            raise raw_geometry.RawGeometryError(f"{what}: layer {layer!r} is neither F.Cu nor B.Cu")
        dx, dy = _centroid_offset(node, (x, y), angle, what)
        out.append(Placement(reference, value_of(node), lib_id, x + dx - aux_x + 0.0, aux_y - (y + dy) + 0.0,
                             angle % 360.0, layer, (x - aux_x + 0.0, aux_y - y + 0.0)))
    return out, left_out


def reference_problems(rows: list[Placement]) -> list[str]:
    """CPL rows whose designator is missing, unannotated or used twice."""
    seen: dict[str, int] = {}
    for p in rows:
        seen[p.reference] = seen.get(p.reference, 0) + 1
    bad = sorted(r or "(none)" for r, n in seen.items() if n > 1 or not r or "?" in r or "*" in r)
    return [f"CPL designators missing, unannotated or used twice: {', '.join(bad)}"] if bad else []


# --------------------------------------------------------------------------- the caller's tables


def _finite(value: Any) -> bool:
    try:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _key_problem(name: str, key: Any) -> str | None:
    if not isinstance(key, str) or not key.strip():
        return f"{name}: every key must be a non-empty LCSC number, MPN or footprint pattern"
    return None


def offset_problem(table: dict[str, list[float]] | None) -> str | None:
    """Why ``table`` cannot be used as position_offsets, else None."""
    for key, offset in (table or {}).items():
        if problem := _key_problem("position_offsets", key):
            return problem
        if not isinstance(offset, (list, tuple)) or len(offset) != 2 or not all(map(_finite, offset)):
            return f"position_offsets[{key!r}] must be [x, y], two finite numbers of mm"
    return None


def table_problem(table: dict[str, float] | None) -> str | None:
    """Why ``table`` cannot be used, else None."""
    for key, degrees in (table or {}).items():
        if problem := _key_problem("rotation_corrections", key):
            return problem
        if not _finite(degrees):
            return f"rotation_corrections[{key!r}] must be a finite number of degrees"
    return None


def _match(table: dict[str, Any], footprint: str, lcsc: str, mpn: str) -> tuple[str, list[str]]:
    """``(matched_by, keys)``: the LCSC number, else the MPN, else every footprint pattern that
    matches the full name or the name after the library prefix."""
    for kind, number in (("lcsc", lcsc), ("mpn", mpn)):
        if number and number in table:
            return kind, [number]
    names = {footprint, footprint.split(":", 1)[-1]}
    keys = [k for k in table if any(n == k or fnmatch.fnmatchcase(n, k) for n in names)]
    return "footprint", keys


def _to_page(p: Placement, offset: tuple[float, float]) -> tuple[float, float]:
    """An offset in the footprint editor's frame as a step on the page (y down). Needs KiCad's own angle."""
    x, y = offset
    return raw_geometry.place((0.0, 0.0), p.rotation, (x, -y if p.layer == "B.Cu" else y))


def _from_page(p: Placement, step: tuple[float, float]) -> tuple[float, float]:
    x, y = raw_geometry.place((0.0, 0.0), -p.rotation, step)
    return x, -y if p.layer == "B.Cu" else y


def offset_positions(
    rows: list[Placement], table: dict[str, list[float]] | None, parts: dict[str, tuple[str, str]]
) -> tuple[list[Placement], dict[str, Any], list[str]]:
    """``(rows at their offset, report, errors)``, keys as in ``correct_rotations``. ``rows`` are those of ``placements``: their
    rotation must still be KiCad's. Two footprint patterns with different offsets for one part are an error."""
    table = table or {}
    used: set[str] = set()
    by_offset, centred, errors, out = [], [], [], []
    for p in rows:
        origin = p.origin or (p.x, p.y)
        matched_by, keys = _match(table, p.footprint, *parts.get(p.reference, ("", "")))
        used.update(keys)
        if not keys:
            step = (p.x - origin[0], origin[1] - p.y)
            if max(map(abs, step)) > 1e-6:
                centred.append({"reference": p.reference, "offset_mm": [round(v, 4) + 0.0 for v in _from_page(p, step)]})
            out.append(p)
            continue
        if len({tuple(map(float, table[k])) for k in keys}) > 1:
            errors.append(f"position_offsets is ambiguous for {p.reference} ({p.footprint}): "
                          f"{', '.join(sorted(keys))} give different offsets")
        offset = table[keys[0]]
        dx, dy = _to_page(p, (offset[0], offset[1]))
        moved = replace(p, x=origin[0] + dx + 0.0, y=origin[1] - dy + 0.0)
        by_offset.append({
            "reference": p.reference, "footprint": p.footprint, "side": "bottom" if p.layer == "B.Cu" else "top",
            "matched_by": matched_by, "key": keys[0], "offset_mm": list(offset),
            "kicad_mm": [round(v, 4) for v in origin], "written_mm": [round(moved.x, 4), round(moved.y, 4)],
        })
        out.append(moved)
    report = {
        "by_offset": sorted(by_offset, key=lambda c: c["reference"]),
        "at_pad_centre": sorted(centred, key=lambda c: c["reference"]),
        "unused_keys": sorted(set(table) - used),
        "note": POSITION_NOTE,
    }
    return out, report, errors


def correct_rotations(
    rows: list[Placement], table: dict[str, float] | None, parts: dict[str, tuple[str, str]]
) -> tuple[list[Placement], dict[str, Any], list[str]]:
    """``(rows with corrected rotation, report, errors)``. ``parts`` maps a reference to its
    ``(lcsc, mpn)``. Two footprint patterns with different angles for one part are an error."""
    table = table or {}
    used: set[str] = set()
    corrected, uncorrected, errors, out = [], [], [], []
    for p in rows:
        matched_by, keys = _match(table, p.footprint, *parts.get(p.reference, ("", "")))
        used.update(keys)
        if not keys:
            uncorrected.append(p.reference)
            out.append(p)
            continue
        if len({float(table[k]) % 360 for k in keys}) > 1:
            errors.append(f"rotation_corrections is ambiguous for {p.reference} ({p.footprint}): "
                          f"{', '.join(sorted(keys))} give different angles")
        written = (p.rotation + table[keys[0]]) % 360.0
        corrected.append({
            "reference": p.reference, "footprint": p.footprint, "side": "bottom" if p.layer == "B.Cu" else "top",
            "matched_by": matched_by, "key": keys[0], "kicad_deg": round(p.rotation, 4), "written_deg": round(written, 4) % 360,
        })
        out.append(replace(p, rotation=written))
    report = {
        "corrected": sorted(corrected, key=lambda c: c["reference"]),
        "uncorrected": sorted(uncorrected),
        "unused_keys": sorted(set(table) - used),
        "note": ROTATION_NOTE,
    }
    return out, report, errors


def cpl_csv(rows: list[Placement], fab_family: str) -> str:
    """The CPL text in ``fab_family``'s columns, rotations as given (no built-in correction)."""
    from kicad_tools.export.pnp import PlacementData, PnPExportConfig, get_pnp_formatter

    formatter = get_pnp_formatter(fab_family, PnPExportConfig(), rotation_corrections={})
    return formatter.format([
        # rounded as printed before the wrap: 359.96 is "0.0", not "360.0"
        PlacementData(p.reference, p.value, p.footprint, p.x, p.y, round(p.rotation % 360, 1) % 360, p.layer)
        for p in rows
    ])


# --------------------------------------------------------------------------- spreadsheet formulas


FORMULA_NOTE = (
    "Written to the CSV files unchanged, because values such as -12V or +3V3 are legitimate and the fab must "
    "get them as they are. A spreadsheet may read a cell that starts like this as a formula: import the files "
    "as text, and check these values first."
)


def formula_values(records: list[tuple[str, str, str]]) -> list[dict[str, str]]:
    """The ``(reference, field, value)`` records whose value a spreadsheet may read as a formula."""
    return [
        {"reference": reference, "field": name, "value": value}
        for reference, name, value in sorted(set(records))
        if value.startswith(("=", "+", "-", "@", "\t", "\r"))
    ]
