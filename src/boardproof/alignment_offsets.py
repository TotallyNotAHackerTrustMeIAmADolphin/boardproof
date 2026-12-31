"""Vias and test-point pads just off a line, as a sorted diff-able text list (GitHub issue 307).

Read-only. A line is the same x (a column) or the same y (a row) as a neighbour of the same kind (via with via,
test-point pad with test-point pad, within ``neighbour_max_mm``), or the axis of a horizontal or vertical segment of
the item's own net that ends on the item. An item is listed when its offset from that line is above ``floor_mm``
(below it, it counts as aligned) and at most ``tol_mm``. Such offsets (0.005 to 0.15 mm on a real board) are
invisible by eye.

Every figure comes from raw tokens: the via ``(at)`` and ``(size)``, the segment ``(start)``/``(end)``, and the pad
``(at)``/``(size)`` placed with the footprint's raw ``(at x y angle)`` through ``raw_geometry.place`` (hard rule 2).
A test point is a footprint whose reference is ``TP`` followed by a digit, or whose library id names ``TestPoint``.

P9: an unreadable via, segment, test-point footprint or pad makes the result ``incomplete`` when nothing was found,
and ``summary.coverage_complete`` false otherwise. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

import math
import re
from itertools import combinations
from pathlib import Path
from typing import Any

from boardproof import output_detail, raw_geometry, write_layer

DEFAULT_TOL_MM = 0.15
DEFAULT_FLOOR_MM = 0.001
DEFAULT_NEIGHBOUR_MAX_MM = 3.0
MAX_TOL_MM = 1.0
MAX_NEIGHBOUR_MM = 50.0
_AXIS_EPS_MM = 1e-6  # a segment is horizontal or vertical when its other coordinate differs by no more than this
_TP_REF = re.compile(r"^TP\d")

NOT_CHECKED = [
    "Only vias and the pads of test-point footprints (reference TP<digit> or a library id naming TestPoint) are read; "
    "other pads are not.",
    "A neighbour is an item of the same kind within neighbour_max_mm; a via is not compared with a test point.",
    "A track axis is a horizontal or vertical segment of the item's own net with an end inside the item (a via by its size; "
    "a test-point pad by its copper on the segment's layer: its layers and its exact circle, oval, rect or roundrect outline "
    "with its rotation; any other pad shape makes the result incomplete); diagonal segments and arcs are not axes.",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _valid(value: Any, low: float, high: float, *, low_open: bool, high_open: bool = False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    return (low < value if low_open else low <= value) and (value < high if high_open else value <= high)


def _fmt(p: tuple[float, float]) -> str:
    return f"({p[0]:.4f}, {p[1]:.4f})"


def _pt(node: Any, name: str) -> tuple[float, float]:
    child = node.find(name)
    if child is None or len(child.values) < 2:
        raise raw_geometry.RawGeometryError(f"no ({name} x y)")
    return raw_geometry.num(child.values[0], name), raw_geometry.num(child.values[1], name)


def _uid(node: Any) -> str:
    return raw_geometry.direct_uuid(node) or "no uuid"


def basis_as_test_point(fp: Any) -> list[str]:
    """By what a footprint counts as a test point: ``reference``, ``library_id``, both, or nothing (it is none)."""
    lib_id = str(fp.children[0].value) if fp.children and fp.children[0].is_atom else ""
    found = {"reference": bool(_TP_REF.match(raw_geometry.reference_of(fp))), "library_id": "testpoint" in lib_id.lower()}
    return [name for name, hit in found.items() if hit]


def is_test_point(fp: Any) -> bool:
    """The one answer to what a test point is (a raw footprint node), shared by the tools that report or leave one out."""
    return bool(basis_as_test_point(fp))


def find_alignment_offsets(
    pcb_path: str | Path,
    tol_mm: float = DEFAULT_TOL_MM,
    floor_mm: float = DEFAULT_FLOOR_MM,
    neighbour_max_mm: float = DEFAULT_NEIGHBOUR_MAX_MM,
    detail: bool = False,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid(tol_mm, 0.0, MAX_TOL_MM, low_open=True):
        return _error(f"tol_mm must be a finite number above 0 and at most {MAX_TOL_MM}")
    if not _valid(floor_mm, 0.0, tol_mm, low_open=False, high_open=True):
        return _error("floor_mm must be a finite number from 0 up to, not including, tol_mm")
    if not _valid(neighbour_max_mm, 0.0, MAX_NEIGHBOUR_MM, low_open=True):
        return _error(f"neighbour_max_mm must be a finite number above 0 and at most {MAX_NEIGHBOUR_MM}")
    try:
        root = write_layer.load(src) if board_root is None else board_root
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")

    unreadable: list[str] = []
    items: list[dict] = []  # kind (via, tp), label, at, radius, net
    segments: list[tuple[str, str, tuple[float, float], tuple[float, float]]] = []  # net, layer, start, end
    for node in root.children:
        if node.is_atom:
            continue
        try:
            if node.name == "via":
                net, at = raw_geometry.net_name(node, table), _pt(node, "at")
                size = node.find("size")
                if size is None or not size.values:
                    raise raw_geometry.RawGeometryError("no (size d)")
                radius = raw_geometry.num(size.values[0], "size") / 2
                items.append({"kind": "via", "label": f"via {net or '(no net)'} {_fmt(at)}", "at": at, "r": radius, "net": net})
            elif node.name == "segment":
                layer = node.find("layer")
                if layer is None or not layer.values:
                    raise raw_geometry.RawGeometryError("no (layer ...)")
                segments.append((raw_geometry.net_name(node, table), str(layer.values[0]), _pt(node, "start"), _pt(node, "end")))
            elif node.name == "footprint" and is_test_point(node):
                ref = raw_geometry.reference_of(node) or "?"
                fx, fy, fa = raw_geometry.at_of(node, f"footprint {ref}")
                for pad in (c for c in node.children if not c.is_atom and c.name == "pad"):
                    number = next((str(c.value) for c in pad.children if c.is_atom), "")
                    what = f"{ref} pad {number or '?'}"
                    geometry = raw_geometry.read_pad(pad, (fx, fy), fa, f"footprint {ref}", board_copper).whole()
                    at = geometry.at_mm
                    net = raw_geometry.net_name(pad, table)
                    items.append({"kind": "tp", "label": f"{what} {net or '(no net)'} {_fmt(at)}", "at": at,
                                  "pad": geometry, "net": net})
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {_uid(node)}: {exc}")

    findings: list[dict] = []

    def add(kind: str, axis: str, offset: float, item: dict, other: str, other_at: tuple[float, float]) -> None:
        offset = round(offset, 6)  # file coordinates have at most 6 decimals; drop float noise at the bounds
        if floor_mm < offset <= tol_mm:
            findings.append({"kind": kind, "axis": axis, "offset_mm": round(offset, 6), "item": item["label"],
                             "item_at": list(item["at"]), "other": other, "other_at": list(other_at)})

    for a, b in combinations(sorted(items, key=lambda i: i["label"]), 2):
        if a["kind"] != b["kind"] or math.dist(a["at"], b["at"]) > neighbour_max_mm:
            continue
        add("neighbour", "x", abs(a["at"][0] - b["at"][0]), a, b["label"], b["at"])
        add("neighbour", "y", abs(a["at"][1] - b["at"][1]), a, b["label"], b["at"])
    unproven: set[str] = set()  # test-point pads whose copper outline on a track's layer is not proven

    def reaches(item: dict, layer: str, end: tuple[float, float]) -> bool:
        if item["kind"] == "via":
            return math.dist(end, item["at"]) <= item["r"]
        covered = raw_geometry.pad_covers(item["pad"], layer, end)
        if covered is None:
            unproven.add(item["label"])
        return bool(covered)

    for item in items:
        for net, layer, s, e in segments:
            if net != item["net"] or not (reaches(item, layer, s) or reaches(item, layer, e)):
                continue
            label = f"track {net or '(no net)'} {_fmt(min(s, e))} -> {_fmt(max(s, e))}"
            if abs(s[1] - e[1]) <= _AXIS_EPS_MM and abs(s[0] - e[0]) > _AXIS_EPS_MM:
                add("track", "y", abs(item["at"][1] - s[1]), item, label, s)
            elif abs(s[0] - e[0]) <= _AXIS_EPS_MM and abs(s[1] - e[1]) > _AXIS_EPS_MM:
                add("track", "x", abs(item["at"][0] - s[0]), item, label, s)
    for f in findings:
        f["line"] = f"{f['axis']}\t{f['offset_mm']:.4f}\t{f['kind']}\t{f['item']}\t{f['other']}"
    findings.sort(key=lambda f: f["line"])

    reasons = [f"{len(unreadable)} item(s) could not be read (see unreadable)"] if unreadable else []
    if unproven:
        reasons.append(f"{len(unproven)} test-point pad(s) have a copper outline that is not proven on a track's layer "
                       "(custom, trapezoid, chamfered, padstack or unresolved layers); their track axes are not read")
    if not items:
        status = "incomplete" if unreadable else "nothing_checked"
    elif findings:
        status = "findings"
    else:
        status = "incomplete" if reasons else "none_found"
    return {
        "status": status,
        **output_detail.capped("findings", findings, detail, "kind"),
        "unreadable": sorted(unreadable),
        "incomplete_reasons": reasons,
        "parameters": {"tol_mm": tol_mm, "floor_mm": floor_mm, "neighbour_max_mm": neighbour_max_mm},
        "summary": {
            "vias_checked": sum(1 for i in items if i["kind"] == "via"),
            "test_point_pads_checked": sum(1 for i in items if i["kind"] == "tp"),
            "coverage_complete": not reasons and bool(items),
            "neighbour": sum(1 for f in findings if f["kind"] == "neighbour"),
            "track": sum(1 for f in findings if f["kind"] == "track"),
        },
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
