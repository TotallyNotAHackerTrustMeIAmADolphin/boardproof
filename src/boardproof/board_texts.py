"""Add, change, move and delete the free texts of a board (``gr_text``), as one propose/confirm pair (issue 694).

``propose_board_texts`` (dry run) takes a list of ``add``, ``change``, ``move`` and ``delete``; ``confirm_board_texts`` writes
exactly that onto a new board revision. An existing text is named by its uuid, a new one can take the style of an existing one
(``like``). One item that cannot be done refuses the whole call. Refused by name: a text on a copper layer (every action), a text
written to Edge.Cuts, a locked text, deleting a member of a group, and everything that is no ``gr_text`` of the board itself.

* **Words are never resolved.** A text variable goes into the file as it is given and stays as it is written.
* **What a text covers is found here, not by the DRC**, which says nothing about a text outside the board, over a courtyard, over
  a pad without a mask opening, or on a Fab or mask layer (measured, kicad-cli 10.0.9). The area is the box, turned with the text,
  round what KiCad plots of it (``drawn_text``). Silkscreen and mask openings are read from KiCad's plot of the board without the
  edited texts; the file's items only give them names, and drawing no item accounts for is listed without one. Pads count by the
  bounding rectangle of their copper with their holes, and courtyards by the box of their outline in the footprint's frame, so both can be listed a little early.
  What cannot be told is in ``not_checked`` with the reason.
* **KiCad's DRC before and after** is shown as lists (``_drc``), not judged: findings that name an edited text apart from the others,
  and a kind whose list KiCad cuts off as ``not_compared``.

The confirm reloads the revision: each named text token for token as proposed, every other node as in the source, KiCad's own
re-save of it read back (``_misread``), and the DRC findings against those of the proposal (``_more``). Positions are page coordinates, read
from raw tokens (hard rule 2).
"""

from __future__ import annotations

import math
import shutil
import tempfile
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from boardproof import board_groups, checkpoint, copper_edge, drawn_text, drc_compare, gerber_openings, kicad_cli, raw_geometry, silk_text_proof, spec_check, write_layer
from boardproof import connector_pin_labels as labels
from boardproof import verify_board as gate
from boardproof.drc_limits import counts_of, truncated_codes

DEFAULT_HEIGHT_MM = 1.0
DEFAULT_THICKNESS_MM = 0.15
MAX_ITEMS = 200
_SIZE_RANGE = (0.001, 250.0)  # KiCad reads any other size as the nearer end (measured, 10.0.9)
_FARTHEST = 1500.0  # mm: leaves room for a text's own length
_WORKERS = 3  # kicad-cli runs at the same time
_TOL = 1e-6
_SEEN = 1e-6  # mm2 of drawing that count as covered
_NAMED = 0.02  # mm a named item's own outline may lie beside what KiCad plots of it
_STYLE = ("layer", "height_mm", "width_mm", "thickness_mm", "rotation_deg", "justify", "mirrored")
_KEYS = {
    "add": {"text", "x", "y", "like", *_STYLE},
    "change": {"uuid", "text", "x", "y", *_STYLE},
    "move": {"uuid", "x", "y", "rotation_deg"},
    "delete": {"uuid"},
}
_EVERY_KEY = {"action"}.union(*_KEYS.values())
_SIDES = {"front": ("F.SilkS", "F.Mask", "F.Cu", "F.CrtYd"), "back": ("B.SilkS", "B.Mask", "B.Cu", "B.CrtYd")}
_WILD = {"SilkS": {"*.SilkS", "F&B.SilkS"}, "Mask": {"*.Mask", "F&B.Mask"}}

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_board_texts"
_KEPT = "nothing was written and the revision_token is still valid"


class _Bad(ValueError):
    """An item that cannot be done; the message is the reason."""


# --- reading a text -------------------------------------------------------------------------------


def _kids(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _copy(node: Any) -> Any:
    return write_layer.parse_string(write_layer.serialise(node, compact=True))


def _font(node: Any) -> Any | None:
    effects = node.find_child("effects")
    return effects.find_child("font") if effects is not None else None


def _state(node: Any) -> dict:
    """A board text from its raw tokens; ``None`` for a size or stroke the file does not state."""
    font = _font(node)
    size = font.find_child("size") if font is not None else None
    stroke = font.find_child("thickness") if font is not None else None
    effects = node.find_child("effects")
    justify = effects.find_child("justify") if effects is not None else None
    words = [str(v) for v in justify.values] if justify is not None else []
    x, y, angle = raw_geometry.at_of(node, "a board text")
    height, width = (raw_geometry.num(v, "text size") for v in size.values[:2]) if size is not None else (None, None)
    return {
        "text": drawn_text.content(node), "x": x, "y": y, "rotation_deg": angle, "layer": str(node.find_child("layer").values[0]),
        "height_mm": height, "width_mm": width,
        "thickness_mm": raw_geometry.num(stroke.values[0], "text thickness") if stroke is not None else None,
        "justify": sorted(w for w in words if w != "mirror"), "mirrored": "mirror" in words,
        "knockout": "knockout" in [str(v) for v in node.find_child("layer").values[1:]],
    }  # fmt: skip


def _index(root: Any) -> dict[str, list[Any]]:
    """{uuid in one spelling: the items that have it}, read once for all items of a call."""
    out: dict[str, list[Any]] = {}
    for node in root.iter_all():
        if not node.is_atom:
            for uid in {drc_compare._as_one(board_groups._text(t.children[0])) for t in silk_text_proof._id_tokens(node) if t.values}:
                out.setdefault(uid, []).append(node)
    return out


def _find(root: Any, ids: dict[str, list[Any]], uid: Any, *, write: bool = True) -> Any:
    """The board text ``uid`` names, or ``_Bad``. ``write``: it is to be edited, not only copied from."""
    if not isinstance(uid, str) or not uid:
        raise _Bad("the uuid of an existing board text is missing")
    found = ids.get(drc_compare._as_one(uid), [])
    if not found:
        raise _Bad(f"no item of the board has the uuid {uid!r}")
    if len(found) > 1:
        raise _Bad(f"several items of the board have the uuid {uid}, so it names no single text")
    node = found[0]
    if not any(node is c for c in _kids(root, "gr_text")):
        raise _Bad(f"{uid} is a ({node.name} ...), not a free text of the board: footprint texts, text boxes, dimensions and tables are not edited here")
    if not silk_text_proof.matchable(node):
        raise _Bad(f"the uuid of {uid} is not stored in the form KiCad reports; saving the board once in KiCad rewrites it")
    if raw_geometry.direct_uuid(node) != uid:
        raise _Bad(f"{uid!r} is stored as {raw_geometry.direct_uuid(node)}: name it so")
    if any(len(_kids(node, tag)) != 1 for tag in ("at", "layer", "effects")):
        raise _Bad(f"the text {uid} does not have one position, one layer and one style")
    if labels._hidden(node):
        raise _Bad(f"the text {uid} is hidden")
    if write and labels._locked(node):
        raise _Bad(f"the text {uid} is locked; unlock it in KiCad first")
    return node


def _group_of(root: Any, uid: str) -> str | None:
    for group in _kids(root, "group"):
        if drc_compare._as_one(uid) in {drc_compare._as_one(m) for m in board_groups._members(group)}:
            return str(group.values[0]) if group.values else ""
    return None


# --- one item -------------------------------------------------------------------------------------


def _number(item: dict, key: str) -> float:
    value = item[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _Bad(f"{key} must be a finite number, got {value!r}")
    return round(float(value), 6) + 0.0  # KiCad keeps 6 decimals


def _check(item: Any) -> dict:
    """``item`` with its values checked and rounded as KiCad stores them."""
    if not isinstance(item, dict) or item.get("action") not in _KEYS:
        raise _Bad(f"action must be one of {', '.join(_KEYS)}" + spec_check.hint(item, _EVERY_KEY))
    action = item["action"]
    given = {k: v for k, v in item.items() if k != "action" and v is not None}
    if extra := sorted(map(str, (set(given) - _KEYS[action]) | (set(item) - _EVERY_KEY))):  # a null is "not given" for a known key only
        raise _Bad(f"{action} does not take {', '.join(extra)} (it takes {', '.join(sorted(_KEYS[action]))})"
                   + spec_check.hint(set(item) - _EVERY_KEY, {"action", *_KEYS[action]}))
    needed = {"add": ("text", "x", "y"), "move": ("x", "y")}.get(action, ())
    if missing := [k for k in needed if k not in given]:
        raise _Bad(f"{action} needs {', '.join(missing)}")
    if action == "add" and "like" not in given and "layer" not in given:
        raise _Bad("add needs a layer, or like to take the style of an existing text")
    if action == "change" and not set(given) - {"uuid"}:
        raise _Bad("change names nothing to change")
    out = dict(given)
    for key in ("x", "y", "height_mm", "width_mm", "thickness_mm", "rotation_deg"):
        if key in given:
            out[key] = _number(given, key)
    for key in ("x", "y"):
        if abs(out.get(key, 0.0)) > _FARTHEST:
            raise _Bad(f"{key} must be within {_FARTHEST:g} mm: KiCad's coordinates end at 2147 mm and its plot wraps round there")
    for key in ("height_mm", "width_mm"):
        if key in out and not _SIZE_RANGE[0] <= out[key] <= _SIZE_RANGE[1]:
            raise _Bad(f"{key} must be {_SIZE_RANGE[0]:g} to {_SIZE_RANGE[1]:g}, the sizes KiCad keeps")
    if "thickness_mm" in out and out["thickness_mm"] <= 0:
        raise _Bad("thickness_mm must be above 0")
    if "rotation_deg" in out and abs(out["rotation_deg"]) > 360:
        raise _Bad("rotation_deg must be -360 to 360")
    if "text" in given:
        if not isinstance(given["text"], str) or not given["text"].strip():
            raise _Bad("text must be a string with a visible character")
        try:
            write_layer.check_text(given["text"])
        except write_layer.InvalidStringError as exc:
            raise _Bad(str(exc)) from exc
    if "layer" in given and not isinstance(given["layer"], str):
        raise _Bad("layer must be a layer name such as F.SilkS")
    if "mirrored" in given and not isinstance(given["mirrored"], bool):
        raise _Bad("mirrored must be true or false")
    if "justify" in given:
        words = given["justify"]
        if not isinstance(words, list) or not all(w in ("left", "right", "top", "bottom") for w in words) or len(set(words)) != len(words) \
                or {"left", "right"} <= set(words) or {"top", "bottom"} <= set(words):
            raise _Bad("justify must be a list of left or right and top or bottom ([] is centred); mirroring is the key mirrored")
        out["justify"] = sorted(words)
    return out


def _writable_layer(root: Any, layer: str) -> None:
    if layer.endswith(".Cu"):
        raise _Bad(f"{layer} is a copper layer: a text there is copper, which can short nets, and this tool does not touch it")
    if layer == "Edge.Cuts":
        raise _Bad("a text on Edge.Cuts would be part of the board outline")
    if layer not in {str(row.values[0]) for table in _kids(root, "layers") for row in table.children if not row.is_atom and row.values}:
        raise _Bad(f"the board has no layer {layer!r}")


def _side(layer: str) -> str:
    return {"F.": "front", "B.": "back"}.get(layer[:2], "")


def _set_style(node: Any, new: dict, old: dict) -> None:
    """Write the changed values of ``new`` into the text ``node``; a token whose value stays is not touched."""
    from kicad_tools.sexp import SExp

    changed = {k for k in new if new[k] != old[k]}
    at, effects = node.find_child("at"), node.find_child("effects")
    if changed & {"x", "y"}:
        write_layer.set_number(at, 0, new["x"])
        write_layer.set_number(at, 1, new["y"])
    if "rotation_deg" in changed:
        write_layer.set_number(at, 2, new["rotation_deg"])
    if "layer" in changed:
        write_layer.set_string(node.find_child("layer"), 0, new["layer"])
    if changed & {"height_mm", "width_mm", "thickness_mm"}:
        font = effects.find_child("font")
        if font is None:
            effects.children.insert(0, font := SExp.list("font"))
        if changed & {"height_mm", "width_mm"}:
            size = font.find_child("size")
            if size is None:
                font.append(size := SExp.list("size"))
            write_layer.set_number(size, 0, new["height_mm"])
            write_layer.set_number(size, 1, new["width_mm"])
        if "thickness_mm" in changed:
            stroke = font.find_child("thickness")
            if stroke is None:
                font.append(stroke := SExp.list("thickness"))
            write_layer.set_number(stroke, 0, new["thickness_mm"])
    if changed & {"justify", "mirrored"}:
        for own in _kids(effects, "justify"):
            effects.remove(own)
        words = [w for w in ("left", "right", "top", "bottom") if w in new["justify"]] + (["mirror"] if new["mirrored"] else [])
        if words:
            effects.append(SExp.list("justify", *(write_layer.symbol(w) for w in words)))
    if "text" in changed:
        write_layer.set_string(node, 0, new["text"])
    # KiCad's stored outline of a TrueType text is in page coordinates: a pure move takes it along, any other change makes it stale
    for cache in _kids(node, "render_cache"):
        if changed - {"x", "y"}:
            node.remove(cache)
        elif changed:
            for point in (p for p in cache.iter_all() if not p.is_atom and p.name == "xy"):
                for axis, key in enumerate(("x", "y")):
                    write_layer.set_number(point, axis, round(raw_geometry.num(point.values[axis], "outline") + new[key] - old[key], 6))


def _wanted(given: dict, old: dict | None) -> dict:
    """The state of the text after ``given``; ``old`` is the text it changes or takes its style from."""
    base = old or {"rotation_deg": 0.0, "justify": [], "mirrored": False, "height_mm": DEFAULT_HEIGHT_MM, "width_mm": DEFAULT_HEIGHT_MM,
                   "thickness_mm": DEFAULT_THICKNESS_MM, "layer": "", "knockout": False}  # fmt: skip
    new = {**base, **{k: given[k] for k in ("text", "x", "y", *_STYLE) if k in given}}
    if "height_mm" in given and "width_mm" not in given:  # the proportions stay
        ratio = base["width_mm"] / base["height_mm"] if base["height_mm"] else 1.0
        new["width_mm"] = round(given["height_mm"] * ratio, 6)
    elif new["height_mm"] is None and new["width_mm"] is not None:
        raise _Bad("the text states no size, so width_mm needs height_mm too")
    if "mirrored" not in given and _side(new["layer"]) != _side(base["layer"]):
        new["mirrored"] = _side(new["layer"]) == "back"
    return new


def _plan_item(root: Any, ids: dict[str, list[Any]], item: Any, taken: set[str]) -> dict:
    """One item as an operation: ``uuid``, the ``source`` node (None for a new text) and the ``node`` it becomes (None: deleted)."""
    given = _check(item)
    action = item["action"]
    if action == "add":
        model = _find(root, ids, given["like"], write=False) if "like" in given else None
        old = _state(model) if model is not None else None
        new, uid = _wanted(given, old), str(uuid.uuid4())
        if model is None:
            node = write_layer.parse_string(f'(gr_text "" (at 0 0 0) (layer "") (uuid "{uid}") (effects (font (size 1 1) (thickness 1))))')
        else:
            node = _copy(model)
            if labels._old_lock(node) is not None:
                node.children.pop(0)
            for own in [*_kids(node, "locked"), *_kids(node, "render_cache")]:
                node.remove(own)
            write_layer.set_string(node.find_child("uuid"), 0, uid)
        _writable_layer(root, new["layer"])
        _set_style(node, new, _state(node))
        return {"action": action, "uuid": uid, "source": None, "node": node, "before": None, "after": _state(node), "asked": new}
    source = _find(root, ids, given.get("uuid"))
    uid, old = given["uuid"], _state(source)
    if old["layer"].endswith(".Cu"):
        _writable_layer(root, old["layer"])
    if uid in taken:
        raise _Bad(f"{uid} is named twice in this call; one change can hold every new value")
    taken.add(uid)
    group = _group_of(root, uid)
    op = {"action": action, "uuid": uid, "source": source, "node": None, "before": old, "after": None, "asked": None}
    if group is not None:
        if action == "delete":
            raise _Bad(f"{uid} is a member of the group {group!r}, which would keep a member that does not exist; take it out of the group first")
        op["in_group"] = group
    if action != "delete":
        new = _wanted(given, old)
        _writable_layer(root, new["layer"])
        node = _copy(source)
        _set_style(node, new, old)
        op |= {"node": node, "after": _state(node), "asked": new}
    return op


def _plan(root: Any, items: list) -> tuple[list[dict], list[dict]]:
    ops, problems, taken, ids = [], [], set(), _index(root)
    for index, item in enumerate(items):
        try:
            ops.append({"index": index, **_plan_item(root, ids, item, taken)})
        except (_Bad, raw_geometry.RawGeometryError) as exc:
            problems.append({"index": index, "reason": str(exc)})
    return ops, problems


def _apply(root: Any, ops: list[dict]) -> None:
    """Put the planned nodes into ``root``; an edited text keeps its place in the file."""
    at = {raw_geometry.direct_uuid(n): n for n in _kids(root, "gr_text")}
    for op in ops:
        if op["action"] == "delete":
            root.children[:] = [c for c in root.children if c is not at[op["uuid"]]]
        elif op["action"] == "add":
            last = max((i for i, c in enumerate(root.children) if not c.is_atom and c.name in ("footprint", "gr_text")), default=len(root.children) - 1)
            root.children.insert(last + 1, _copy(op["node"]))
        else:
            root.children[next(i for i, c in enumerate(root.children) if c is at[op["uuid"]])] = _copy(op["node"])


# --- what a text covers ---------------------------------------------------------------------------


def _hits(a: Any, b: Any) -> bool:
    return a.intersection(b).area > _SEEN


def _box(area: Any, angle: float) -> Any:
    """The box round ``area`` that is turned as the text is."""
    from shapely.affinity import rotate
    from shapely.geometry import box

    # a page angle is counter-clockwise with y down, so it turns back by the same angle in shapely's y-up sense
    return rotate(box(*rotate(area, angle, origin=(0, 0)).bounds), -angle, origin=(0, 0))


def _drawn(root: Any, pcb: Path, node: Any) -> tuple[Any, list[str]]:
    """(the box round what KiCad draws of the text ``node`` or None, what is not certain about it). The layer does not matter for
    the drawing, so a text of any layer is plotted on the silkscreen."""
    alone = _copy(node)
    write_layer.set_string(alone.find_child("layer"), 0, "F.SilkS")
    found = drawn_text.measure(root, pcb, [alone])
    reasons = [f"{u['reason']}: what it covers is listed as KiCad draws it here" for u in [*found.unsure, *found.unmeasured]]
    area = found.areas.get("F.SilkS")
    if area is None or area.is_empty:
        return None, reasons or ["KiCad draws nothing of this text"]
    return _box(area, raw_geometry.at_of(node, "a board text")[2]), reasons


def _expanded(node: Any, owner: Any | None, ref: str) -> Any:
    """A footprint's text with its reference and value in place of their variables, for measuring only."""
    if owner is None or node.name not in ("property", "fp_text"):
        return node
    value = next((str(c.values[1]) for c in owner.children if not c.is_atom and len(c.values) > 1
                  and (c.name, str(c.values[0])) in (("property", "Value"), ("fp_text", "value"))), "")  # fmt: skip
    out = _copy(node)
    at = 2 if labels._old_lock(node) is not None else 1
    words = str(out.children[at].value)
    for old, new in (("${REFERENCE}", ref), ("%R", ref), ("${VALUE}", value), ("%V", value)):
        words = words.replace(old, new)
    write_layer.set_string(out, at, words)
    return out


def _reach(node: Any, pose: tuple) -> Any | None:
    """An area that surely holds the item ``node`` whose drawing is not measured; None when it may be anywhere."""
    from shapely.geometry import MultiPoint

    try:
        points, grow = [], 1.0
        for part in node.iter_all():
            if part.is_atom:
                continue
            if part.name == "arc" or node.name == "zone" and any(pose):  # not bounded by its points; a footprint's zone has another frame
                return None
            if part.name in ("at", "xy", "start", "mid", "end", "center"):
                points.append(raw_geometry.place(pose[:2], pose[2], tuple(raw_geometry.num(v, part.name) for v in part.values[:2])))
            elif part.name in ("width", "scale", "height", "margins"):
                grow += 2 * max(raw_geometry.num(v, part.name) for v in part.values)
            elif part.name == "size":
                grow += 3 * max(raw_geometry.num(v, part.name) for v in part.values)
        if node.name in labels._TEXTS:
            words = str(labels._content(node).values[1 if node.name in ("property", "fp_text") else 0])
            if drawn_text._open(words):
                return None
            grow *= 1 + len(words)
        elif node.name not in ("zone", "gr_poly", "fp_poly", "gr_curve", "fp_curve", "gr_line", "fp_line", "gr_rect", "fp_rect"):
            return None  # an arc, a circle, a table, a barcode: its points do not bound it
        return MultiPoint(points).convex_hull.buffer(grow) if points else None
    except Exception:  # noqa: BLE001 - not understood: it may be anywhere
        return None


def _name(node: Any, ref: str) -> dict:
    out = {"item": node.name, "uuid": raw_geometry.direct_uuid(node) or None}
    if ref:
        out["reference"] = ref
    if node.name == "pad":
        out["pad"] = str(node.values[0]) if node.values else ""
    elif node.name in labels._TEXTS:
        out["text"] = str(labels._content(node).values[1 if node.name in ("property", "fp_text") else 0])[:60]
    return out


def _words(name: dict) -> str:
    return " ".join(str(v) for v in (name["item"], repr(name["text"]) if "text" in name else "", f"of {name['reference']}" if name.get("reference") else "", name["uuid"] or "") if v)


def _holes(node: Any, pad: raw_geometry.PadGeometry) -> list[Any]:
    """The holes of a pad on the page: its drill, which may be wider than its copper or beside it, and every second drill or
    counterbore of either side. The drill's (offset) moves the copper, not the hole."""
    from shapely.geometry import Point, Polygon

    out = []
    drill = raw_geometry.child(node, "drill")
    sizes = [raw_geometry.num(v, "drill") for v in raw_geometry.drill_atoms(drill) if v != "oval"]
    if len(sizes) > 1:
        hx, hy = sizes[0] / 2, sizes[1] / 2
        out.append(Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, p) for p in ((-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy))]))
    elif sizes:
        out.append(Point(pad.at_mm).buffer(sizes[0] / 2))
    for name in ("backdrill", "tertiary_drill", "front_post_machining", "back_post_machining"):
        for more in _kids(node, name):
            out += [Point(pad.at_mm).buffer(raw_geometry.num(size.values[0], name) / 2) for size in _kids(more, "size")]
    return out


class _Side:
    """The objects of one side of the board without the edited texts (``root``, saved as ``pcb``)."""

    def __init__(self, root: Any, pcb: Path, side: str, plots: dict[str, Any]) -> None:
        self.silk, self.mask, copper, courtyard = _SIDES[side]
        self.plots, self.root, self.pcb = plots, root, pcb
        self.items: dict[str, list[tuple[dict, Any]]] = {self.silk: [], self.mask: []}
        self.unread: dict[str, list[tuple[dict, Any]]] = {self.silk: [], self.mask: []}  # items not measured, with their ``_reach``
        self.single: dict[int, Any] = {}  # what KiCad draws of one of ``plotted``
        self.plotted: list[tuple[str, Any]] = []  # board texts only KiCad's plot can size
        self.pads: list[tuple[dict, Any]] = []
        self.courtyards: list[tuple[dict, Any]] = []
        self.not_checked: list[str] = []
        self.setup = root.find_child("setup")
        stack = raw_geometry.board_copper_layers(root)
        for owner in [None, *_kids(root, "footprint")]:
            ref = raw_geometry.reference_of(owner) if owner is not None else ""
            pose = raw_geometry.at_of(owner, f"footprint {ref or '?'}") if owner is not None else (0.0, 0.0, 0.0)
            for node in (root if owner is None else owner).children:
                if node.is_atom or node.name in ("footprint", "layers", "setup"):
                    continue
                if node.name == "pad":
                    self._pad(node, owner, ref, pose, copper, stack)
                elif node.name == "via":
                    self._via(node, copper)
                else:
                    self._item(node, owner, ref, pose)
            if owner is not None:
                self._courtyard(owner, ref, pose, courtyard)
        self.long = drawn_text.measure(root, pcb, [n for _, n in self.plotted]) if self.plotted else drawn_text.Drawn()

    def _pad(self, node: Any, owner: Any, ref: str, pose: tuple, copper: str, stack: Any) -> None:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union

        name = _name(node, ref)
        try:
            pad = raw_geometry.read_pad(node, pose[:2], pose[2], f"pad of {ref or '?'}", stack)
            ring = Polygon(raw_geometry.pad_ring(pad, f"footprint {ref or '?'}"))
            through = pad.kind in ("thru_hole", "np_thru_hole")
            whole = unary_union([ring, *(_holes(node, pad) if through else [])])
        except Exception as exc:  # noqa: BLE001 - a pad that cannot be measured is named
            self.not_checked.append(f"pad {name['pad']!r} of {ref or 'a footprint without a reference'} cannot be measured: {exc}")
            self.unread[self.mask].append((name, None))
            return
        on = set(pad.layers)
        if pad.may_be_on(copper) or through:
            self.pads.append((name, whole))
        if on & {self.mask, *_WILD["Mask"]}:
            self.items[self.mask].append((name, ring.buffer(labels._mask_margin(node, owner, self.setup), join_style="mitre")))
        if on & {self.silk, *_WILD["SilkS"]}:
            self.items[self.silk].append((name, ring))

    def _via(self, node: Any, copper: str) -> None:
        from shapely.geometry import Point

        try:
            x, y, _ = raw_geometry.at_of(node, "via")
            size = max(raw_geometry.num(v, "via size") for c in node.iter_all() if not c.is_atom and c.name == "size" for v in c.values)
            self.items[self.mask].append((_name(node, ""), Point(x, y).buffer(size / 2 + labels._mask_margin(self.setup))))
        except Exception:  # noqa: BLE001 - its opening, if it has one, is in the plot
            self.unread[self.mask].append((_name(node, ""), None))

    def _item(self, node: Any, owner: Any | None, ref: str, pose: tuple) -> None:
        on = labels._item_layers(node)
        layers = [layer for layer, kind in ((self.silk, "SilkS"), (self.mask, "Mask")) if on & {layer, *_WILD[kind]}]
        if not layers or node.name in labels._TEXTS and labels._hidden(node):
            return
        if owner is None and drawn_text.needs_plot(node):
            self.plotted += [(layer, node) for layer in layers]
            return
        for layer in layers:
            try:
                if node.name not in labels._TEXTS and node.name.removeprefix("gr_").removeprefix("fp_") not in labels._SHAPES:
                    raise ValueError("not measured")
                shape = labels._shape_geometry(_expanded(node, owner, ref), pose[:2], pose[2], ref)
                self.items[layer].append((_name(node, ref), shape.buffer(labels._mask_margin(node, self.setup)) if layer == self.mask else shape))
            except Exception:  # noqa: BLE001 - what it draws is in the plot; it is named where it can be
                self.unread[layer].append((_name(node, ref), _reach(_expanded(node, owner, ref), pose)))

    def _courtyard(self, owner: Any, ref: str, pose: tuple, layer: str) -> None:
        from shapely.geometry import MultiPoint, box

        try:
            points = raw_geometry.courtyard_extent(owner, layer)
        except Exception as exc:  # noqa: BLE001 - named, never dropped
            self.not_checked.append(f"the courtyard of {ref or 'a footprint without a reference'} on {layer} cannot be measured: {exc}")
            return
        if points:
            corners = box(*MultiPoint(points).bounds).exterior.coords[:-1] if len(points) > 1 else points
            self.courtyards.append(({"item": "footprint", "uuid": raw_geometry.direct_uuid(owner) or None, "reference": ref, "layer": layer},
                                    MultiPoint([raw_geometry.place(pose[:2], pose[2], p) for p in corners]).convex_hull))  # fmt: skip

    def _alone(self, node: Any, layer: str) -> Any:
        from shapely.geometry import Polygon

        if id(node) not in self.single:
            self.single[id(node)] = drawn_text.measure(self.root, self.pcb, [node]).areas.get(layer, Polygon())
        return self.single[id(node)]

    def covered(self, area: Any) -> tuple[list[dict], list[str]]:
        from shapely.ops import unary_union

        found, unsure = [], list(self.not_checked)
        for layer, kind in ((self.silk, "silkscreen"), (self.mask, "mask_opening")):
            plot = self.plots.get(layer)
            if plot is None:
                unsure.append(f"{kind} on {layer}: the board's layer table has no such layer")
                continue
            unread = [name for name, reach in self.unread[layer] if reach is None or reach.intersects(area)]
            if isinstance(plot, str):
                unsure.append(f"{kind} on {layer}: {plot}")
                found += [{"kind": kind, "layer": layer, **name} for name, geom in self.items[layer] if geom.intersects(area)]
                unsure += [f"{kind} on {layer}: {_words(name)} is not measured" for name in unread]
                continue
            left = plot.intersection(area)
            if left.area <= _SEEN:
                continue
            hit = [(name, grown) for name, geom in self.items[layer] if _hits(left, grown := geom.buffer(_NAMED))]
            if (drawn := self.long.areas.get(layer)) is not None and _hits(left, drawn):
                hit += [(_name(node, ""), grown) for at, node in self.plotted if at == layer and _hits(left, grown := self._alone(node, layer).buffer(_NAMED))]
            found += [{"kind": kind, "layer": layer, **name} for name, _ in hit]
            unsure += [f"{kind} on {layer}: {_words(name)} may be here, its place is not measured" for name in unread]
            left = left.difference(unary_union([geom for _, geom in hit]))
            if left.area > _SEEN:
                x, y = left.representative_point().coords[0]
                found.append({"kind": kind, "layer": layer, "item": None, "at": [round(x, 3), round(y, 3)],
                              "reason": "KiCad plots something here that this tool cannot assign to an item it measures"})  # fmt: skip
        found += [{"kind": "pad", **name} for name, ring in self.pads if ring.intersects(area)]
        found += [{"kind": "courtyard", **name} for name, yard in self.courtyards if yard.intersects(area)]
        for texts, what in (([u["node"] for u in self.long.unsure if u["geom"].intersects(area)], "whose length can differ on another machine and in whose line this one stands"),
                            ([u["node"] for u in self.long.unmeasured], "whose area is not known and that may reach here")):  # fmt: skip
            if texts:
                unsure.append(f"{len(texts)} text(s) {what}: " + ", ".join(f"{drawn_text.content(n)[:40]!r} ({raw_geometry.direct_uuid(n)})" for n in texts))
        return found, unsure


def _plots(pcb: Path, root: Any, layers: list[str]) -> dict[str, Any]:
    """{layer: what KiCad plots on it, or why that cannot be read}; a layer the board does not have is left out."""
    there = {str(row.values[0]) for table in _kids(root, "layers") for row in table.children if not row.is_atom and row.values}
    wanted = tuple(layer for layer in layers if layer in there)
    try:
        return dict(gerber_openings.read_openings(pcb, wanted)) if wanted else {}
    except Exception as exc:  # noqa: BLE001 - named, never taken for an empty layer
        return dict.fromkeys(wanted, f"KiCad's plot cannot be read: {exc}")


def _coverage(after: Any, pcb: Path, ops: list[dict], pool: ThreadPoolExecutor, scratch: Path) -> dict[str, dict]:
    """{uuid: covers, not_checked} of every text that is new or edited. ``after`` is the edited board, ``pcb`` its file."""
    written = [op for op in ops if op["node"] is not None]
    if not written:
        return {}
    touched = {op["uuid"] for op in written}
    base = write_layer.load(pcb)
    base.children[:] = [c for c in base.children if c.is_atom or c.name != "gr_text" or raw_geometry.direct_uuid(c) not in touched]
    scratch.mkdir()
    file = scratch / pcb.name
    write_layer.save(base, file)
    if pcb.with_suffix(".kicad_pro").is_file():
        shutil.copyfile(pcb.with_suffix(".kicad_pro"), file.with_suffix(".kicad_pro"))
    sides_of = {op["uuid"]: [_side(op["after"]["layer"])] if _side(op["after"]["layer"]) else list(_SIDES) for op in written}
    needed = [s for s in _SIDES if any(s in own for own in sides_of.values())]
    plots = pool.submit(_plots, file, base, [layer for s in needed for layer in _SIDES[s][:2]])
    drawn = dict(zip(touched_order := [op["uuid"] for op in written], pool.map(lambda op: _drawn(after, pcb, op["node"]), written), strict=True))
    try:
        board, edge_problem = copper_edge._board_area(base), ""
    except Exception as exc:  # noqa: BLE001 - an outline that cannot be read is named
        board, edge_problem = None, f"board edge: the outline is not understood: {exc}"
    sides = {s: _Side(base, file, s, plots.result()) for s in needed}
    out = {}
    for op in written:
        uid = op["uuid"]
        area, unsure = drawn[uid]
        if area is None:
            out[uid] = {"covers": [], "not_checked": [f"nothing under this text was checked, because its area is not known: {'; '.join(unsure)}"]}
            continue
        covers, unsure = [], list(unsure)
        for side in sides_of[uid]:
            found, doubts = sides[side].covered(area)
            covers += found
            unsure += doubts
        for other in written:  # the edited texts among themselves
            layer = other["after"]["layer"]
            kind = {"SilkS": "silkscreen", "Mask": "mask_opening"}.get(layer[2:])
            if other is op or kind is None or _side(layer) not in sides_of[uid]:
                continue
            if drawn[other["uuid"]][0] is None:
                unsure.append(f"{kind} on {layer}: the area of the text {other['uuid']} of this call is not known")
            elif area.intersects(drawn[other["uuid"]][0]):
                covers.append({"kind": kind, "layer": layer, **_name(other["node"], ""), "in_this_call": True})
        if board is None:
            unsure.append(edge_problem)
        elif not board.contains(area):
            covers.append({"kind": "board_edge", "layer": "Edge.Cuts", "outside": "partly" if board.intersects(area) else "wholly"})
        out[uid] = {"covers": covers, "not_checked": list(dict.fromkeys(unsure)),
                    "box": [[round(x, 3), round(y, 3)] for x, y in area.exterior.coords[:-1]]}  # fmt: skip
    assert list(out) == touched_order
    return out


# --- KiCad's DRC and KiCad's reading --------------------------------------------------------------


def _drc(before: dict, after: dict, files: tuple[Path, Path], touched: set[str]) -> dict:
    """Two raw reports as lists. Raises (``checkpoint.Failed``, ``checkpoint.NotVerified``) when they cannot be compared: a list that
    is missing, or an error-level kind at KiCad's limit. A kind of warnings at the limit is in ``not_compared``."""
    for report in (before, after):
        for section in ("violations", "unconnected_items", "ignored_checks"):
            if not isinstance(report.get(section), list):
                raise checkpoint.NotVerified(f"KiCad's DRC report has no readable list {section}, so nothing is known about it")
    every = set(truncated_codes(before)) | set(truncated_codes(after))
    cut = every - {"unconnected_items"}
    exempt = {k for k in cut if drc_compare._only_warnings(files[0], k)
              and not any(v.get("type") == k and v.get("severity") != "warning" for r in (before, after) for v in r["violations"])}  # fmt: skip
    judged = [drc_compare.judged_run(r, f, write_layer.load(f), warnings=True, by_uuid=True, moved=touched, exempt=exempt)
              for r, f in zip((before, after), files, strict=True)]  # fmt: skip
    name = files[0].name
    entry = drc_compare.new_finding_mismatches
    new, gone = drc_compare.new_findings(*judged, name), drc_compare.new_findings(*reversed(judged), name)

    def named(v: dict) -> bool:
        return bool(touched & {i.get("uuid") for i in v["items"]})

    def shown(findings: list[dict]) -> list[dict]:
        return [{"type": v["type"], "severity": v["severity"], **m["actual"]} for v, m in zip(findings, entry(findings, name), strict=True)]

    return {
        "before": dict(counts_of(before)), "after": dict(counts_of(after)),
        "new": shown([v for v in new if named(v)]), "gone": shown([v for v in gone if named(v)]),
        "on_these_texts": shown([v for v in after["violations"] if named(v)]),
        "others_new": shown([v for v in new if not named(v)]), "others_gone": shown([v for v in gone if not named(v)]),
        "not_compared": [f"{k}: KiCad stops listing at {counts_of(after)[k]}, so a new one may be missing here" for k in sorted(exempt)]
        + ["unconnected_items: only counted, because a text that is not on copper connects nothing" + (
            "; KiCad stops counting at its limit" if "unconnected_items" in every else "")],
        "ignored_by_the_project": sorted({str(c.get("key")) for c in after["ignored_checks"]}),
    }  # fmt: skip


def _more(drc: dict, known: dict) -> list[dict]:
    """The new findings of ``drc`` that the proposal's ``known`` one does not have. Those on an edited text are compared one by one. The
    others by how many more of a kind there are than on the source board: KiCad can name another partner for the same fault once
    any text of the board changed (measured, 10.0.9: ``copper_edge_clearance`` on the RoyalBlue54L_feather demo)."""
    seen, more = Counter(_key(f) for f in known["new"]), []
    for finding in drc["new"]:
        if seen[_key(finding)] > 0:
            seen[_key(finding)] -= 1
        else:
            more.append(finding)

    def grown(run: dict) -> Counter:
        out = Counter((f["type"], f["severity"]) for f in run["others_new"])
        out.subtract((f["type"], f["severity"]) for f in run["others_gone"])
        return out

    now, then = grown(drc), grown(known)
    return more + [f for f in drc["others_new"] if now[f["type"], f["severity"]] > max(0, then[f["type"], f["severity"]])]


def _key(finding: dict) -> tuple:
    return finding["type"], finding["severity"], tuple(sorted(str(i["uuid"]) for i in finding["items"]))


def _as_read(pcb: Path) -> dict[str, dict]:
    """{uuid: state} of the board texts as KiCad reads them: from its own re-save of a scratch copy."""
    with tempfile.TemporaryDirectory(prefix="boardproof-read-") as tmp:
        copy = Path(tmp) / pcb.name
        shutil.copyfile(pcb, copy)
        kicad_cli.resave(copy)
        return {raw_geometry.direct_uuid(n): _state(n) for n in _kids(write_layer.load(copy), "gr_text")}


def _misread(ops: list[dict], before: dict[str, dict], after: dict[str, dict]) -> list[dict]:
    """Where KiCad reads an edited text otherwise than asked, or a value that was to stay otherwise than in the source."""
    def same(key: str, want: Any, got: Any) -> bool:
        if want is None or not isinstance(want, float) or got is None:
            return want is None or want == got  # None: the file states no such value, KiCad's own default holds
        gap = abs(want - got)
        return min(gap % 360, 360 - gap % 360) < _TOL if key == "rotation_deg" else gap < _TOL

    wrong = []
    for op in ops:
        uid, got = op["uuid"], after.get(op["uuid"])
        if op["asked"] is None or got is None:
            if (op["asked"] is None) != (got is None):
                wrong.append({"uuid": uid, "item": "text", "expected": "absent" if op["asked"] is None else "present", "actual": "present" if got else "absent"})
            continue
        for key, asked in op["asked"].items():
            kept = op["before"] is not None and op["before"][key] == asked
            want = before.get(uid, {}).get(key, asked) if kept else asked
            if not same(key, want, got[key]):
                wrong.append({"uuid": uid, "item": key, "expected": want, "actual": got[key]})
    return wrong


def _judge(source: Path, edited: Path, ops: list[dict], pool: ThreadPoolExecutor) -> dict:
    """KiCad's DRC and KiCad's reading of the board ``source`` and the edited one, each in a project folder of its own."""
    reads = [pool.submit(_as_read, p) for p in (source, edited)]
    runs = [pool.submit(kicad_cli.run_drc, p) for p in (source, edited)]
    wrong = _misread(ops, *(r.result() for r in reads))
    return {"wrong": wrong, "drc": _drc(*(r.result() for r in runs), (source, edited), {op["uuid"] for op in ops})}


# --- propose and confirm --------------------------------------------------------------------------


def _project_copy(src: Path, dest: Path, out_dir: Path) -> Path:
    return checkpoint.copy_project(src, dest, outputs=(out_dir.name,), max_bytes=gate._MAX_COPY_BYTES)


def _notes(op: dict) -> list[str]:
    new, notes = op["after"], []
    if new is None:
        return notes
    if op["before"] is not None and op["before"]["mirrored"] != new["mirrored"]:
        notes.append(f"mirrored is now {str(new['mirrored']).lower()}")
    if None not in (new["thickness_mm"], new["height_mm"]) and new["thickness_mm"] > min(new["height_mm"], new["width_mm"]) / 4 + _TOL:
        notes.append("KiCad draws the stroke at a quarter of the text size at most")
    if op["source"] is not None and _kids(op["source"], "render_cache") and not _kids(op["node"], "render_cache"):
        notes.append("the stored outline of this TrueType text no longer fits and is dropped; KiCad makes it again")
    return notes


def _shown(op: dict, coverage: dict) -> dict:
    words = (op["after"] or op["before"])["text"]
    out = {"index": op["index"], "action": op["action"], "uuid": op["uuid"], "before": op["before"], "after": op["after"]}
    if drawn_text._open(words):
        out["text_variable"] = "written as it is, not resolved"
    if "in_group" in op:
        out["in_group"] = op["in_group"]
    if notes := _notes(op):
        out["notes"] = notes
    return {**out, **coverage.get(op["uuid"], {})}


@drc_compare.names_checks_off(warnings=True)
@checkpoint.reads_before_issue
def propose_board_texts(pcb_path: str | Path, items: list[dict], output_dir: str | Path | None = None) -> dict:
    """Dry run: every edited text before and after, what it covers, and KiCad's DRC before and after. Writes nothing."""
    if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
        return {"status": "error", "reason": f"items must be a list of 1 to {MAX_ITEMS} objects"}
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_texts")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the new board revision"):
        return {"status": "error", "reason": problem}
    seen, note = checkpoint._design_hash(src), checkpoint.composite_hash(src)[1]
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof-board-texts-") as tmp, ThreadPoolExecutor(_WORKERS) as pool:
            before = _project_copy(src, Path(tmp) / "before", out_dir)
            edited = _project_copy(src, Path(tmp) / "after", out_dir)
            root = write_layer.load(before)
            ops, problems = _plan(root, items)
            if problems:
                return {"status": "refused", "revision_token": None, "reason": "nothing is proposed: every item must be possible", "problems": problems}
            if all(op["before"] == op["after"] for op in ops):
                return {"status": "nothing_to_do", "revision_token": None, "reason": "every named text already is as asked"}
            ops = [op for op in ops if op["before"] != op["after"]]
            _apply(root, ops)
            write_layer.save(root, edited)
            coverage = _coverage(root, edited, ops, pool, Path(tmp) / "base")
            judged = _judge(before, edited, ops, pool)
    except checkpoint.NotVerified as exc:
        return {"status": "incomplete", "reason": exc.reason}
    except checkpoint.Failed as exc:
        return {"status": exc.status, "reason": exc.reason}
    except Exception as exc:  # noqa: BLE001 - unreadable, or KiCad did not run: no proposal
        return {"status": "incomplete", "reason": f"could not plan the texts: {exc}"}
    if judged["wrong"]:
        by_uid = {op["uuid"]: op["index"] for op in ops}
        return {"status": "refused", "revision_token": None, "reason": "KiCad would read a text otherwise than asked", "problems": [
            {"index": by_uid[w["uuid"]], "reason": f"KiCad reads {w['item']} as {w['actual']!r}, not {w['expected']!r}"} for w in judged["wrong"]]}  # fmt: skip
    drc = judged["drc"]
    try:
        payload = {
            "out_dir": str(out_dir), "drc": drc,
            "ops": [{**op, "source": _text(op["source"]), "node": _text(op["node"])} for op in ops],
        }  # fmt: skip
        token = _PENDING.issue(src, payload)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    if checkpoint._design_hash(src) != seen:
        _PENDING.spend(token)
        return {"status": "incomplete", "reason": f"the project changed while the proposal was made{f' ({note})' if note else ''}: propose again"}
    asked = {op["index"] for op in ops}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
        "texts": [_shown(op, coverage) for op in ops],
        **({"unchanged": [i for i in range(len(items)) if i not in asked]} if len(asked) < len(items) else {}),
        "drc": drc,
        "note": (
            "creates a new board revision; the original is untouched. Read covers, not_checked and drc of this proposal: KiCad's DRC does not "
            "report a text outside the board, over a courtyard or over a pad without a mask opening. Call confirm_board_texts to apply."
        ),
    }  # fmt: skip


def _text(node: Any) -> str | None:
    return write_layer.serialise(node, compact=True) if node is not None else None


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    pcb = _project_copy(src, tmp, Path(entry["out_dir"]))
    root = write_layer.load(pcb)
    ops = [{**op, "node": write_layer.parse_string(op["node"]) if op["node"] is not None else None} for op in entry["ops"]]
    touched = {op["uuid"] for op in ops}
    there = {raw_geometry.direct_uuid(n): _text(n) for n in _kids(root, "gr_text")}
    if any(there.get(op["uuid"]) != op["source"] for op in ops):
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    others = labels._others(root, touched)
    _apply(root, ops)
    write_layer.save(root, pcb)
    return {"pcb": pcb, "src": src, "ops": ops, "touched": touched, "others": others}


def _verify(state: dict, entry: dict) -> dict:
    """From a fresh parse and from KiCad: see the module's head."""
    pcb: Path = state["pcb"]
    fresh = write_layer.load(pcb)
    others = labels._others(fresh, state["touched"])
    if others != state["others"]:
        raise checkpoint.NotVerified("CRITICAL: something other than the named texts changed", [
            checkpoint.mismatch(pcb.name, "nodes that are no named text", len(state["others"]), len(others))])  # fmt: skip
    got = sorted((uid, _text(n)) for n in _kids(fresh, "gr_text") if (uid := raw_geometry.direct_uuid(n)) in state["touched"])
    want = sorted((op["uuid"], op["node"]) for op in entry["ops"] if op["node"] is not None)
    if got != want:
        raise checkpoint.NotVerified("CRITICAL: a text is not as proposed after the reload", [
            checkpoint.mismatch(pcb.name, "named texts", want, got)])  # fmt: skip
    with tempfile.TemporaryDirectory(prefix="boardproof-board-texts-") as tmp, ThreadPoolExecutor(_WORKERS) as pool:
        judged = _judge(_project_copy(state["src"], Path(tmp) / "before", Path(entry["out_dir"])), pcb, state["ops"], pool)
    if judged["wrong"]:
        raise checkpoint.NotVerified("CRITICAL: KiCad reads a text otherwise than proposed", [
            checkpoint.mismatch(pcb.name, f"{w['item']} of {w['uuid']}", w["expected"], w["actual"]) for w in judged["wrong"]])  # fmt: skip
    more = _more(judged["drc"], entry["drc"])
    if more:
        raise checkpoint.NotVerified(f"KiCad's DRC reports {len(more)} new finding(s) that the proposal did not show (first: {more[0]['description']})", [
            checkpoint.mismatch(pcb.name, f"DRC {f['type']}", "absent, or shown in the proposal", f) for f in more])  # fmt: skip
    return {"texts": [{k: op[k] for k in ("index", "action", "uuid", "before", "after")} for op in entry["ops"]], "drc": judged["drc"]}


@drc_compare.names_checks_off(warnings=True)
def confirm_board_texts(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new board revision, verified before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the new board revision"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=lambda tmp, state: _verify(state, entry), success="applied",
        before_verified="the texts failed before a revision was verified", note=_KEPT,
    )  # fmt: skip
    if built.get("stale") or built["status"] == "applied":
        _PENDING.spend(revision_token)
    if built["status"] == "applied":
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = "only the named texts changed. This is no verdict on the board: only a verify_board PASS is one."
    return built
