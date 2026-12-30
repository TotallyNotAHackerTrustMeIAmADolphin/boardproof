"""Placed footprints against their library files (GitHub issue 274), read-only.

KiCad's DRC says only ``lib_footprint_mismatch`` when a footprint on the board differs from the
library copy it came from. This module names the difference per placed footprint: pads missing on
the board (thermal-via pads for one), pads only the board has, pads whose attributes changed,
graphic items, footprint attributes and footprint-level settings. It is a measurement, never a
verdict: ``none_found`` means no difference in what was compared, and says nothing about the board.

Everything is read from the raw S-expression of the board and of the ``.kicad_mod`` (CLAUDE.md hard
rule 2), nothing is written. The comparison is made in the FOOTPRINT frame: a pad's ``(at x y angle)``
and a text's angle are board-absolute in the ``.kicad_pcb`` (the footprint's own angle is included)
and footprint-relative in the ``.kicad_mod``, so the footprint's angle is taken away from the board's
angle first. The footprint's position, orientation, nets (``net``, ``pinfunction``, ``pintype``),
fields (``property`` items, the reference and value texts), uuids, sheet path, component classes (KiCad writes them from the
schematic) and locked state are
board facts, not library content: they are not compared.

Library resolution is KiCad's (project fp-lib-table, then the global table, then the installed
libraries; ``schematic_import``'s resolver). A footprint whose library cannot be found, whose file
cannot be read, that sits on the back of the board (stored mirrored) or that carries a token this
module does not compare is listed with a status of ``unresolved`` or ``incomplete`` and never counts as
"no difference". Unknown direct children of a footprint are reported (``not_compared``) rather than
ignored, so a token this module has not met cannot hide a difference.

The ``footprint_dirs`` argument is a test seam (the installed-library folders); the MCP tool never
passes it.
"""

from __future__ import annotations

import fnmatch
import math
import shutil
import tempfile
from pathlib import Path
from typing import Any

from boardproof import kicad_cli, raw_geometry, write_layer
from boardproof.schematic_import import Resolver

_NOISE = frozenset({"uuid", "tstamp", "net", "pinfunction", "pintype"})
_SET_LIKE = frozenset({"layers"})
_GRAPHICS = frozenset({"fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve", "fp_text", "fp_text_box", "image", "dimension", "zone", "point"})
_SETTINGS = frozenset(
    {"descr", "tags", "model", "solder_mask_margin", "solder_paste_margin", "solder_paste_ratio", "clearance", "zone_connect", "thermal_width", "thermal_gap", "net_tie_pad_groups", "private_layers", "duplicate_pad_numbers_are_jumpers", "jumper_pad_groups"}
)
# handled elsewhere or board facts that are not library content
_IGNORED = frozenset(
    {"at", "layer", "uuid", "tstamp", "property", "pad", "attr", "path", "sheetname", "sheetfile", "sheet_name", "sheet_file",
     "locked", "placed", "version", "generator", "generator_version", "embedded_fonts", "component_classes", "teardrop", "units"}
)
_INSTANCE_FLAGS = frozenset({"dnp", "exclude_from_bom", "exclude_from_pos_files"})
_TEXT_ANGLE_ITEMS = frozenset({"fp_text", "fp_text_box"})
Canon = tuple


class DiffError(ValueError):
    """A footprint that cannot be compared (reported as ``incomplete``, never skipped)."""


def _num(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    return round(float(value), 5) + 0.0


def _angle(value: float, frame: float) -> float:
    return round((value - frame) % 360.0, 4) % 360.0


def _canon(node: Any, frame: float = 0.0, top: bool = False) -> Canon:
    """A comparable tuple of a node: numbers rounded, noise tokens dropped, ``layers`` sorted. ``top``:
    the node is a pad or text item whose own ``at`` (or ``angle``) angle is board-absolute."""
    if node.is_atom:
        return (_num(node.value),)
    kids: list[Any] = []
    for child in node.children:
        if child.is_atom:
            kids.append(_num(child.value))
        elif child.name in _NOISE:
            continue
        elif top and child.name == "at" and len(child.children) >= 2:
            vals = [_num(c.value) for c in child.children if c.is_atom]
            ang = float(vals[2]) if len(vals) > 2 else 0.0
            kids.append(("at", vals[0], vals[1], _angle(ang, frame)))
        elif top and node.name == "fp_text_box" and child.name == "angle" and child.values:
            kids.append(("angle", _angle(float(child.values[0]), frame)))
        else:
            kids.append(_canon(child))
    if node.name in _SET_LIKE:
        kids.sort(key=str)
    return (node.name, *kids)


def _fmt(item: Any) -> str:
    if isinstance(item, tuple):
        return "(" + " ".join(_fmt(x) for x in item) + ")"
    return f"{item:g}" if isinstance(item, float) else str(item)


def _children(fp: Any, name: str) -> list[Any]:
    return [c for c in fp.children if not c.is_atom and c.name == name]


def _angle_of(fp: Any) -> float:
    at = fp.find("at")
    if at is None or len(at.values) < 2:
        raise DiffError("the footprint has no readable (at x y)")
    return float(at.values[2]) if len(at.values) > 2 else 0.0


def _position(fp: Any) -> tuple[float, float]:
    at = fp.find("at")
    return float(at.values[0]), float(at.values[1])


def _reference(fp: Any) -> str:
    for prop in _children(fp, "property"):
        if len(prop.values) > 1 and str(prop.values[0]) == "Reference":
            return str(prop.values[1])
    for text in _children(fp, "fp_text"):
        if len(text.values) > 1 and str(text.values[0]) == "reference":
            return str(text.values[1])
    return ""


# --- pads --------------------------------------------------------------------------------------


def _pad_props(pad: Any, frame: float) -> dict[str, Any]:
    atoms = [c.value for c in pad.children if c.is_atom]
    if len(atoms) < 3:
        raise DiffError("a pad has no number, type and shape")
    props: dict[str, Any] = {"type": str(atoms[1]), "shape": str(atoms[2])}
    flags = [_num(a) for a in atoms[3:]]
    if flags:
        props["flags"] = tuple(flags)  # for example 'custom' or a bare keyword
    for child in pad.children:
        if child.is_atom or child.name in _NOISE:
            continue
        if child.name == "at":
            vals = [_num(c.value) for c in child.children if c.is_atom]
            if len(vals) < 2:
                raise DiffError("a pad has no readable (at x y)")
            ang = float(vals[2]) if len(vals) > 2 else 0.0
            props["at"] = ("at", vals[0], vals[1], _angle(ang, frame))
        else:
            props[child.name] = _canon(child)
    return props


def _pad_number(pad: Any) -> str:
    atoms = [c.value for c in pad.children if c.is_atom]
    return str(atoms[0]) if atoms else ""


def _pad_label(props: dict[str, Any], number: str) -> dict[str, Any]:
    out: dict[str, Any] = {"number": number, "type": props["type"], "shape": props["shape"]}
    for key in ("at", "size", "drill", "layers"):
        if key in props:
            out[key] = _fmt(props[key])
    return out


def _distance(a: dict[str, Any], b: dict[str, Any]) -> float:
    pa, pb = a.get("at", ("at", 0.0, 0.0, 0.0)), b.get("at", ("at", 0.0, 0.0, 0.0))
    return math.hypot(pa[1] - pb[1], pa[2] - pb[2])


def _prop_changes(lib: dict[str, Any], board: dict[str, Any]) -> list[dict[str, str | None]]:
    changes = []
    for key in sorted(set(lib) | set(board)):
        if lib.get(key) != board.get(key):
            changes.append({"property": key, "library": _fmt(lib[key]) if key in lib else None, "board": _fmt(board[key]) if key in board else None})
    return changes


def _diff_pads(lib_fp: Any, board_fp: Any, frame: float) -> dict[str, list]:
    lib: dict[str, list[dict]] = {}
    board: dict[str, list[dict]] = {}
    for fp, bucket, ang in ((lib_fp, lib, 0.0), (board_fp, board, frame)):
        for pad in _children(fp, "pad"):
            bucket.setdefault(_pad_number(pad), []).append(_pad_props(pad, ang))
    missing: list[dict] = []
    extra: list[dict] = []
    changed: list[dict] = []
    for number in sorted(set(lib) | set(board), key=lambda n: (len(n), n)):
        left, right = list(lib.get(number, [])), list(board.get(number, []))
        for item in list(left):  # identical pairs first
            if item in right:
                right.remove(item)
                left.remove(item)
        while left and right:
            _, i, j = min(((_distance(a, b), i, j) for i, a in enumerate(left) for j, b in enumerate(right)), key=lambda t: t[0])
            a, b = left.pop(i), right.pop(j)
            changed.append({"number": number, "library": _pad_label(a, number), "board": _pad_label(b, number), "changes": _prop_changes(a, b)})
        missing += [_pad_label(p, number) for p in left]
        extra += [_pad_label(p, number) for p in right]
    return {"missing_on_board": missing, "extra_on_board": extra, "changed": changed}


# --- graphics, attributes, settings -----------------------------------------------------------


def _point_local(point: Any, pos: tuple[float, float], frame: float) -> Canon:
    """A footprint ``point`` is stored board-absolute on a board: back to the footprint frame (file
    coordinates run y down, a positive angle turns counter-clockwise on screen)."""
    at = point.find("at")
    if at is None or len(at.values) < 2:
        raise DiffError("a point has no readable (at x y)")
    dx, dy, rad = float(at.values[0]) - pos[0], float(at.values[1]) - pos[1], math.radians(frame)
    local = ("at", _num(dx * math.cos(rad) - dy * math.sin(rad)), _num(dx * math.sin(rad) + dy * math.cos(rad)))
    return (point.name, *(local if c.name == "at" else _canon(c) for c in point.children if not c.is_atom and c.name not in _NOISE))


def _graphic_items(fp: Any, frame: float, pos: tuple[float, float] | None = None) -> list[Canon]:
    out = []
    for child in fp.children:
        if child.is_atom or child.name not in _GRAPHICS:
            continue
        if child.name == "point" and pos is not None:
            out.append(_point_local(child, pos, frame))
            continue
        if child.name == "fp_text" and child.values and str(child.values[0]) in ("reference", "value"):
            continue  # a field
        out.append(_canon(child, frame, top=child.name in _TEXT_ANGLE_ITEMS))
    return out


def _diff_multiset(lib: list[Canon], board: list[Canon]) -> dict[str, list[str]]:
    left, right = list(lib), list(board)
    for item in list(left):
        if item in right:
            right.remove(item)
            left.remove(item)
    return {"missing_on_board": sorted(_fmt(x) for x in left), "extra_on_board": sorted(_fmt(x) for x in right)}


def _attrs(fp: Any) -> set[str]:
    out: set[str] = set()
    for attr in _children(fp, "attr"):
        out |= {str(c.value) for c in attr.children if c.is_atom}
    return out


def _settings(fp: Any) -> dict[str, list[Canon]]:
    out: dict[str, list[Canon]] = {}
    for child in fp.children:
        if not child.is_atom and child.name in _SETTINGS:
            out.setdefault(child.name, []).append(_canon(child))
    # KiCad writes the default explicitly; an absent token and "no" are the same setting
    if out.get("duplicate_pad_numbers_are_jumpers") == [("duplicate_pad_numbers_are_jumpers", "no")]:
        del out["duplicate_pad_numbers_are_jumpers"]
    return {k: sorted(v, key=str) for k, v in out.items()}


def _unknown_tags(fp: Any) -> set[str]:
    return {c.name for c in fp.children if not c.is_atom and c.name not in _GRAPHICS | _SETTINGS | _IGNORED}


def compare_footprint(lib_fp: Any, board_fp: Any) -> dict[str, Any]:
    """The differences of one placed footprint against its library footprint, or a DiffError."""
    if any(str(v) == "B.Cu" for c in _children(board_fp, "layer") for v in c.values):
        raise DiffError("a back-side footprint is stored mirrored: not compared")
    frame = _angle_of(board_fp)
    unknown = sorted(_unknown_tags(lib_fp) | _unknown_tags(board_fp))
    if unknown:
        raise DiffError(f"the footprint holds tokens that are not compared: {', '.join(unknown)}")
    pads = _diff_pads(lib_fp, board_fp, frame)
    graphics = _diff_multiset(_graphic_items(lib_fp, 0.0), _graphic_items(board_fp, frame, _position(board_fp)))
    la, ba = _attrs(lib_fp), _attrs(board_fp)
    attributes = {
        "only_in_library": sorted(la - ba),
        "only_on_board": sorted(ba - la),
        "per_instance_flags": sorted(_INSTANCE_FLAGS & (la ^ ba)),
    }
    ls, bs = _settings(lib_fp), _settings(board_fp)
    settings = [
        {"property": k, "library": [_fmt(x) for x in ls.get(k, [])] or None, "board": [_fmt(x) for x in bs.get(k, [])] or None}
        for k in sorted(set(ls) | set(bs))
        if ls.get(k) != bs.get(k)
    ]
    diffs: dict[str, Any] = {}
    if any(pads.values()):
        diffs["pads"] = {k: v for k, v in pads.items() if v}
    if any(graphics.values()):
        diffs["graphics"] = {k: v for k, v in graphics.items() if v}
    if attributes["only_in_library"] or attributes["only_on_board"]:
        diffs["attributes"] = attributes
    if settings:
        diffs["settings"] = settings
    return diffs


def _summary(diffs: dict[str, Any]) -> dict[str, int]:
    pads, graphics = diffs.get("pads", {}), diffs.get("graphics", {})
    return {
        "pads_missing_on_board": len(pads.get("missing_on_board", [])),
        "pads_extra_on_board": len(pads.get("extra_on_board", [])),
        "pads_changed": len(pads.get("changed", [])),
        "graphics_missing_on_board": len(graphics.get("missing_on_board", [])),
        "graphics_extra_on_board": len(graphics.get("extra_on_board", [])),
        "attribute_differences": len(diffs.get("attributes", {}).get("only_in_library", [])) + len(diffs.get("attributes", {}).get("only_on_board", [])),
        "setting_differences": len(diffs.get("settings", [])),
    }


# KiCad 9's footprint version: a file older than KiCad 9 (or a `module` head) is upgraded to the installed kicad-cli's format.
_CURRENT_FP_VERSION = 20241229


def _load_current(path: Path) -> Any:
    """The library footprint in the current format. An old file (easyeda2kicad's `module` head,
    `tedit`, fp_text fields, bare `(width ..)`) is upgraded by KiCad's own `fp upgrade` on a copy
    in a temporary folder, so the differ never compares legacy syntax; the library file is never written."""
    node = write_layer.load(path)
    version = node.find("version")
    old = node.name == "module" or version is None or not version.values or int(str(version.values[0])) < _CURRENT_FP_VERSION
    if node.name not in ("footprint", "module") or not old:
        return node
    with tempfile.TemporaryDirectory(prefix="boardproof_fp_upgrade_") as tmp:
        pretty = Path(tmp) / "scratch.pretty"
        pretty.mkdir()
        shutil.copyfile(path, pretty / path.name)
        kicad_cli.upgrade_footprint_library(pretty)
        return write_layer.load(pretty / path.name)


def compare_board(pcb_path: str | Path, references: str = "*", footprint_dirs: list[str | Path] | None = None) -> dict[str, Any]:
    """Compare every placed footprint whose reference matches ``references`` (comma-separated fnmatch
    patterns, case-sensitive) with its library file. Read-only."""
    pcb = Path(pcb_path)
    if not pcb.is_file() or pcb.suffix != ".kicad_pcb":
        return {"status": "incomplete", "reason": f"{pcb.name} is not a readable .kicad_pcb"}
    patterns = [p.strip() for p in references.split(",") if p.strip()]
    if not patterns:
        return {"status": "incomplete", "reason": "references holds no pattern"}
    try:
        board = write_layer.load(pcb)
        raw_geometry.board_copper_layers(board)  # raises where a copper layer cannot be told by its name
    except Exception as exc:  # noqa: BLE001 - an unreadable board is incomplete, never clean
        return {"status": "incomplete", "reason": f"cannot read {pcb.name}: {exc}"}
    resolver = Resolver(pcb.parent, footprint_dirs)
    cache: dict[str, tuple[Any, str, str]] = {}
    rows: list[dict[str, Any]] = []
    identical: list[str] = []
    unmatched = list(patterns)
    for fp in _children(board, "footprint"):
        ref = _reference(fp)
        unmatched = [p for p in unmatched if not fnmatch.fnmatchcase(ref, p)]
        if not any(fnmatch.fnmatchcase(ref, p) for p in patterns):
            continue
        lib_id = str(fp.values[0]) if fp.values else ""
        row: dict[str, Any] = {"reference": ref, "library_id": lib_id}
        if lib_id not in cache:
            path, source, reason = resolver.resolve(lib_id)
            node: Any = None
            if path is not None:
                try:
                    node = _load_current(path)
                    if node.name != "footprint":
                        node, reason = None, f"{path.name} is not a footprint file"
                except kicad_cli.KicadCliError as exc:
                    node, reason = None, f"cannot upgrade {path.name} to the current format: {exc}"
                except Exception as exc:  # noqa: BLE001
                    node, reason = None, f"cannot read {path.name}: {exc}"
            cache[lib_id] = (node, source, reason)
        node, source, reason = cache[lib_id]
        if node is None:
            rows.append({**row, "status": "unresolved", "reason": reason})
            continue
        row["library_source"] = source
        try:
            diffs = compare_footprint(node, fp)
        except DiffError as exc:
            rows.append({**row, "status": "incomplete", "reason": str(exc)})
            continue
        if diffs:
            rows.append({**row, "status": "different", "summary": _summary(diffs), "differences": diffs})
        else:
            identical.append(ref)
    different = [r for r in rows if r["status"] == "different"]
    gaps = [r for r in rows if r["status"] != "different"]
    checked = len(rows) + len(identical)
    if not checked:
        status = "nothing_checked"
    elif gaps:
        status = "incomplete"
    else:
        status = "differences" if different else "none_found"
    return {
        "status": status,
        "measurement_only": True,
        "checked": checked,
        "different_count": len(different),
        "unresolved_or_incomplete_count": len(gaps),
        "identical_count": len(identical),
        "identical": sorted(identical),
        "footprints": rows,
        **({"unmatched_references": unmatched} if unmatched else {}),
        "note": "a comparison of the board file with the library files, not a verdict. Pads are matched by number, then by position; "
        "positions and angles are in the footprint frame (mm, degrees). Not compared: position, orientation, nets, fields, uuids, component classes, locked state. "
        "A library from another KiCad version can show version skew (3D model path variables, description text) as differences. "
        "unresolved, incomplete and nothing_checked are never 'no difference'.",
    }
