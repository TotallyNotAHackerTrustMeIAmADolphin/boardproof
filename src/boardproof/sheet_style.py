"""House style of a schematic, per sheet, in one read-only call (GitHub issue 505, tool ``check_schematic_style``).

The rules (``RULES``) are corrections the owner kept making by eye. Every sheet file of the tree is read once from its raw
S-expression (``sheet_tree.walk``); positions are the raw ``(at ...)`` tokens, no ``kicad_tools`` position property is read and
nothing is written in the project; the sense rule runs one kicad-cli netlist export on a scratch copy. Frame: sheet millimetres, x right, y down. Every number a rule compares with is in ``DEFAULTS`` and can be
replaced per call.

What cannot be read is never a pass: a sheet that is missing or does not parse, a drawing item with a missing or non-finite
coordinate, an item kind this module does not know, a placed symbol whose library symbol is not in the sheet, a reference KiCad may
read differently, and a rule that raised are entries of ``not_measured``, and one entry makes the whole result ``incomplete``.
``no_findings`` is true only when nothing was found AND everything asked for was measured.

A style aid: no finding says anything about ERC, the netlist or the board.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Hashable, Iterable
from functools import cached_property
from itertools import combinations, pairwise
from pathlib import Path
from typing import Any

from boardproof import connectivity_check, default_class_nets, field_check, kicad_cli, output_detail, sheet_authoring, sheet_editing as se, sheet_extents, sheet_overlaps, sheet_tree, spec_check, write_layer
from boardproof import schematic_readability as readability
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.sheet_property_arrange import drawn_box

Point = tuple[float, float]

RULES = ("paper_size", "text_size", "sheet_note", "overlap", "outside_page", "reference_block", "mandatory_fields",
         "ground_alignment", "local_label_in_block", "sense_net_join")

_EARTH = r"^(Earth|Chassis)"  # KiCad's Earth, Earth_Clean and Earth_Protective symbols

DEFAULTS: dict[str, Any] = {
    "paper": "A4",
    "min_text_mm": 1.27,  # KiCad's default text size (50 mil)
    "max_note_lines": 3,
    "max_note_line_chars": 60,
    "ticket_patterns": [r"#\d+", r"(?i)\b(?:ticket|issue|jira|bug)s?[\s:#_-]*\d+"],
    "frame_margin_mm": None,  # None: the default drawing sheet's, unknown when the project names its own
    "ground_patterns": [*default_class_nets.DEFAULT_PATTERNS["ground"], _EARTH],
    "ground_y_tolerance_mm": 0.0,
    "label_near_mm": 25.4,
    "sense_patterns": list(default_class_nets.DEFAULT_PATTERNS["sense"]),
    "power_patterns": [_EARTH, *default_class_nets.DEFAULT_PATTERNS["ground"], *default_class_nets.DEFAULT_PATTERNS["supply"]],
    "net_tie_pattern": r"net[-_ ]?tie",
    "block_size": 100,
    "mandatory_fields": ["Footprint", "Datasheet", "Source", "License", "LCSC"],
}

NOT_CHECKED = [
    "overlap compares the bodies of parts and sheet symbols with each other, and labels, free texts and visible fields with bodies, wires and "
    "each other. Not compared: the body of a power symbol with another body, wires over symbols, junctions, no-connect markers, bus entries, "
    "buses, shapes, text boxes, tables, directive labels and their texts, sheet pins, the fields of labels, and visible Footprint, Datasheet, "
    "Description and ki_ fields. An image makes it incomplete.",
    "outside_page reads a directive label by its anchor and its visible texts, not its stem.",
    "Text extents are estimates from a per-character table (sheet_overlaps), so a near miss is not a finding; a text variable is measured as written.",
    "sheet_note does not read tables, and only level texts are joined into one note.",
    "sense_net_join sees a sense line only by a net name (sense_patterns); a sense line drawn straight to a supply pin with no name of its own is not found.",
    "The drawing sheet (title block, frame texts) and the content of images are not read.",
    "A style aid, not a verdict: it says nothing about ERC, the netlist or the board.",
]

_LABELS = ("label", "global_label", "hierarchical_label")
_AT_KINDS = (*_LABELS, "directive_label", "netclass_flag", "text", "junction", "no_connect", "image")
_POINT_KINDS = ("wire", "bus", "polyline", "bezier")
_BOX_KINDS = ("text_box", "sheet", "bus_entry")
_SHAPE_KINDS = ("rectangle", "circle", "arc")  # measured by sheet_extents


# --------------------------------------------------------------------------- arguments


def _bad(message: str) -> SheetAuthoringError:
    return SheetAuthoringError("invalid_spec", message)


def _rules(value: Any) -> list[str]:
    if value is None:
        return list(RULES)
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value) or len(set(value)) != len(value):
        raise _bad(f"rules must be a non-empty list of distinct names from {list(RULES)}")
    if bad := [v for v in value if v not in RULES]:
        raise _bad(f"unknown rules {bad}; the rules are {list(RULES)}")
    return [r for r in RULES if r in value]


def _check_paper(value: Any) -> str | None:
    return None if isinstance(value, str) and sheet_extents.canonical_name(value) else f"one of {list(sheet_extents.PAPER_MM)}"


def _number(low: float, high: float, whole: bool = False) -> Callable[[Any], str | None]:
    kinds = (int,) if whole else (int, float)
    return lambda v: None if isinstance(v, kinds) and not isinstance(v, bool) and low <= v <= high else f"a {'whole ' if whole else ''}number from {low:g} to {high:g}"


def _check_names(value: Any) -> str | None:
    good = isinstance(value, list) and value and all(isinstance(v, str) and v.strip() for v in value) and len(set(value)) == len(value)
    return None if good else "a non-empty list of distinct names"


def _check_patterns(value: Any) -> str | None:
    if _check_names(value) is not None:
        return "a non-empty list of distinct regular expressions"
    try:
        for pattern in value:
            re.compile(pattern)
    except re.error as exc:
        return f"a list of valid regular expressions ({exc})"
    return None


_VALID: dict[str, Callable[[Any], str | None]] = {  # None: valid, else what it must be
    "paper": _check_paper,
    "min_text_mm": _number(0.1, 50),
    "max_note_lines": _number(1, 1000, whole=True),
    "max_note_line_chars": _number(1, 10_000, whole=True),
    "ticket_patterns": _check_patterns,
    "frame_margin_mm": lambda v: None if v is None else _number(0, 200)(v),
    "ground_patterns": _check_patterns,
    "ground_y_tolerance_mm": _number(0, 1000),
    "label_near_mm": _number(0, 10_000),
    "sense_patterns": _check_patterns,
    "power_patterns": _check_patterns,
    "net_tie_pattern": lambda v: "a valid regular expression" if _check_patterns([v]) else None,
    "block_size": _number(1, 1_000_000, whole=True),
    "mandatory_fields": _check_names,
}


def _thresholds(value: Any) -> dict[str, Any]:
    if value is None:
        return dict(DEFAULTS)
    if not isinstance(value, dict):
        raise _bad(f"thresholds must be an object with keys from {list(DEFAULTS)}")
    if bad := [k for k in value if k not in DEFAULTS]:
        raise _bad(f"unknown thresholds {bad}; the thresholds are {list(DEFAULTS)}{spec_check.hint(value, DEFAULTS)}")
    for key, given in value.items():
        if (need := _VALID[key](given)) is not None:
            raise _bad(f"thresholds.{key} must be {need}, got {given!r}")
    return {**DEFAULTS, **value}


# --------------------------------------------------------------------------- one sheet


def _finite(node: Any, name: str, count: int = 2) -> bool:
    """``(name a b ..)`` is in ``node`` exactly once with at least ``count`` finite numbers in front."""
    found = node.find_children(name)
    if len(found) != 1:
        return False
    values = [found[0].get_float(i) for i in range(count)] if len(found[0].children) >= count else []
    return len(values) == count and all(v is not None and math.isfinite(v) for v in values)


_NUMBERS = frozenset({"at", "xy", "start", "mid", "end", "center", "radius", "size", "length", "offset", "margins"})


def _numbers_ok(node: Any) -> bool:
    """Every coordinate and size token below ``node`` holds finite numbers only."""
    for child in node.children:
        if child.is_atom:
            continue
        if child.name in _NUMBERS:
            values = [child.get_float(i) for i, c in enumerate(child.children) if c.is_atom]
            if any(v is None or not math.isfinite(v) for v in values):
                return False
        if not _numbers_ok(child):
            return False
    return True


def _cells(table: Any) -> list[Any]:
    return [c for holder in table.find_children("cells") for c in holder.find_children("table_cell")]


def _readable(node: Any) -> bool:
    if not _numbers_ok(node) or not all(_finite(p, "at") for _name, p in _drawn_properties(node)):
        return False
    if node.name in _AT_KINDS or node.name == "symbol":
        return _finite(node, "at")
    if node.name in _POINT_KINDS:
        holder = node.find_children("pts")
        points = holder[0].find_children("xy") if len(holder) == 1 else []
        numbers = [p.get_float(i) if len(p.children) >= 2 else None for p in points for i in (0, 1)]
        return len(points) >= 2 and all(v is not None and math.isfinite(v) for v in numbers)
    if node.name in _BOX_KINDS:
        return _finite(node, "at") and _finite(node, "size") and all(_finite(p, "at") for p in node.find_children("pin"))
    if node.name == "table":
        return bool(_cells(node)) and all(_finite(c, "at") and _finite(c, "size") for c in _cells(node))
    if node.name == "rule_area":
        lines = node.find_children("polyline")
        return len(lines) == 1 and _readable(lines[0])
    if node.name in _SHAPE_KINDS:
        try:
            return sheet_extents._measure(node, node)[0] is not None
        except (TypeError, ValueError, IndexError, AttributeError):
            return False
    return False


def _library_readable(lib: Any) -> bool:
    return _numbers_ok(lib) and all(_finite(pin, "at") and _finite(pin, "length", 1) for sub in [lib, *se._kids(lib, "symbol")] for pin in se._kids(sub, "pin"))


def _legacy_style(symbol: Any) -> bool:
    """KiCad reads ``(convert n)`` as the body style; the readers here know ``(body_style n)`` only."""
    return any(n.get_int(0) != 1 for n in symbol.find_children("convert"))


class _Sheet:
    """One sheet file: its parsed root, its findings and what could not be measured on it."""

    def __init__(self, rel: str, path: Path, root: Any, uses: list[str]) -> None:
        self.rel, self.path, self.root, self.uses = rel, path, root, uses
        self.symbols = [s for s in se._kids(root, "symbol") if s.find_children("lib_id")]

    @cached_property
    def graph(self) -> _Graph:
        return _Graph(self.root, [s for s in self.symbols if _readable(s)])

    def unreadable(self) -> list[tuple[str, str]]:
        """``(reason, uuid)`` of every item of the sheet that no rule can judge."""
        out = []
        for node in self.root.children:
            if node.is_atom or node.name in sheet_extents.QUIET:
                continue
            if node.name == "symbol" and not node.find_children("lib_id"):
                out.append(("a symbol without a lib_id", se._uuid(node)))
            elif not _readable(node):
                known = (*_AT_KINDS, *_POINT_KINDS, *_BOX_KINDS, *_SHAPE_KINDS, "symbol", "table", "rule_area")
                why = "with a missing or unreadable coordinate" if node.name in known else "is a kind of item this check does not know"
                out.append((f"{node.name} {why}", se._uuid(node)))
            elif node.name == "symbol" and se._lib_symbol(self.root, node) is None:
                out.append(("a placed symbol whose library symbol is not in the sheet file", se._uuid(node)))
            elif node.name == "symbol" and not _library_readable(se._lib_symbol(self.root, node)):
                out.append(("a placed symbol whose library symbol has an unreadable or missing coordinate", se._uuid(node)))
            elif node.name == "symbol" and _legacy_style(node):
                out.append(("a placed symbol with the legacy body style token (convert), which is not read (save the sheet in KiCad)", se._uuid(node)))
        return out


class _Run:
    """The state of one call: the sheets, the thresholds and the two result lists."""

    def __init__(self, tree: Any, root_file: Path, limits: dict[str, Any]) -> None:
        self.tree, self.root_file, self.limits = tree, root_file, limits
        self.sheets = [_Sheet(tree.rel(f), f, sheet_tree.parsed_sheet(tree, f), [p for g, p in tree.uses if g == f]) for f in tree.files]
        self.findings: list[dict[str, Any]] = []
        self.measured: dict[str, Any] = {}  # what a rule that can find nothing to judge did judge
        self._gaps: dict[tuple[str, str, str], list[str]] = {}

    def find(self, rule: str, sheet: _Sheet, uuid: str, at: Iterable[float] | None, message: str, fix: str, **extra: Any) -> None:
        self.findings.append({"rule": rule, "sheet": sheet.rel, "uuid": uuid, "at": se._round_pt(*at) if at is not None else None,
                              "message": message, "fix": fix, **extra})

    def gap(self, rule: str, sheet: str, reason: str, uuid: str = "") -> None:
        """Something the rule (``*``: every rule) could not measure; one entry per sheet, rule and reason."""
        items = self._gaps.setdefault((sheet, rule, reason), [])
        if uuid:
            items.append(uuid)

    @property
    def not_measured(self) -> list[dict[str, Any]]:
        return [{"sheet": s, "rule": r, "reason": why, **({"uuids": u} if u else {})} for (s, r, why), u in self._gaps.items()]


# --------------------------------------------------------------------------- the rules


def _paper_size(run: _Run, sheet: _Sheet) -> None:
    page = sheet_extents.page_size_mm(sheet.root)
    if page is None:
        run.gap("paper_size", sheet.rel, "the paper token is missing or is not one KiCad reads")
        return
    name = sheet_extents.canonical_name(run.limits["paper"]) or ""
    want = sheet_extents.PAPER_MM[name]
    if not any(math.dist(page, w) < 0.05 for w in (want, want[::-1])):
        run.find("paper_size", sheet, se._uuid(sheet.root), None, f"the page is {page[0]:g} x {page[1]:g} mm, not {name}",
                 f"set the paper to {name} (set_paper) and move the items that then lie outside", page_mm=list(page), paper=name)


def _font(node: Any) -> float:
    """The smaller side of the font size of a text in mm; KiCad's default when the file names none."""
    effects = node.find("effects")
    font = effects.find("font") if effects is not None else None
    if font is None or not font.find_children("size"):
        return min(readability._font_size(None))
    if not _finite(font, "size"):
        raise readability.ReadabilityError("the font size is not two finite numbers")
    size = font.find_children("size")[0]
    return min(size.get_float(0), size.get_float(1))


def _drawn_properties(owner: Any) -> list[tuple[str, Any]]:
    """``(name, node)`` of the properties of a symbol, sheet symbol or label that KiCad draws (visible and not blank)."""
    out = []
    for prop in owner.find_children("property"):
        name, text, _private = sheet_tree.property_parts(prop)
        if text.strip() and readability._prop_visible(prop):
            out.append((name, prop))
    return out


def _library_texts(root: Any, symbol: Any) -> list[Any]:
    """The nodes that carry the texts the library symbol draws for a placed symbol: visible pin numbers and names, and its own texts
    (the placed unit and body style)."""
    lib = se._lib_symbol(root, symbol)
    if lib is None:
        return []
    unit = (symbol.find_children("unit")[0].get_int(0) if symbol.find_children("unit") else 1) or 1
    style = (symbol.find_children("body_style")[0].get_int(0) if symbol.find_children("body_style") else 1) or 1
    shown = [what for what in ("number", "name") if not sheet_overlaps._flag(lib, f"pin_{what}s")]
    out = []
    for sub in [lib, *se._kids(lib, "symbol")]:
        found = readability._unit_style(sub.get_string(0) or "") if sub is not lib else (0, 0)
        if found is None or found[0] not in (0, unit) or found[1] not in (0, style):
            continue
        out += [t for kind in ("text", "text_box") for t in se._kids(sub, kind) if (t.get_string(0) or "").strip()]
        for pin in se._kids(sub, "pin"):
            if not se._pin_hidden(pin):
                out += [t for what in shown for t in pin.find_children(what) if (t.get_string(0) or "") not in ("", "~")]
    return out


def _text_size(run: _Run, sheet: _Sheet) -> None:
    low = run.limits["min_text_mm"]

    def judge(uuid: str, at: Point, what: str, text: str, nodes: list[Any]) -> None:
        try:
            size = min(_font(n) for n in nodes)
        except readability.ReadabilityError as exc:
            run.gap("text_size", sheet.rel, f"{what}: {exc}", uuid)
            return
        if size < low - 1e-6:
            run.find("text_size", sheet, uuid, at, f"{what} {text[:40]!r} is {size:g} mm high or wide, below {low:g} mm",
                     f"set the text size to at least {low:g} mm", what=what, size_mm=size)

    for node in sheet.root.children:
        if node.is_atom:
            continue
        uuid = se._uuid(node)
        if node.name in (*_LABELS, "text", "text_box") and (node.get_string(0) or "").strip():
            judge(uuid, se._at(node)[:2], node.name, node.get_string(0) or "", [node])
        if node.name in ("symbol", "sheet", *_LABELS, "directive_label", "netclass_flag"):
            for name, prop in _drawn_properties(node):
                judge(uuid, se._at(prop)[:2] if _finite(prop, "at") else se._at(node)[:2], f"property {name}", sheet_tree.property_parts(prop)[1], [prop])
        if node.name == "sheet":
            for pin in node.find_children("pin"):
                judge(se._uuid(pin), se._at(pin)[:2], "sheet pin", pin.get_string(0) or "", [pin])
        if node.name == "table" and (cells := [c for c in _cells(node) if (c.get_string(0) or "").strip()]):
            judge(uuid, se._at(cells[0])[:2], "table", cells[0].get_string(0) or "", cells)
        if node.name == "symbol" and (texts := _library_texts(sheet.root, node)):
            judge(uuid, se._at(node)[:2], "library text", se._ref(node), texts)


# the kinds of find_overlaps that are items drawn over each other; its wiring kinds (pin_on_wire and others) stay with that tool and
# check_project, and text_hidden_behind_symbol repeats text_symbol
OVERLAP_KINDS = ("symbol_symbol", "text_text", "text_symbol", "text_wire", "label_over_own_symbol", "text_over_pin_text",
                 "text_over_own_graphics", "pin_on_pin")
_SKIPPED = {"no_geometry": "a symbol whose library symbol draws nothing, so its box is unknown",
            "no_library_data": "a symbol whose library symbol is not in the sheet file, so its box and pins are unknown",
            "paper_unreadable": "the paper token is missing or is not one KiCad reads",
            "frame_unknown": "the project names its own drawing sheet or its project file cannot be read, so the frame is unknown (pass frame_margin_mm)"}
_BOXED_BY_OVERLAPS = ("symbol", "sheet", "text", *_LABELS)


def _reused(run: _Run, sheet: _Sheet, page_check: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float | None]:
    given = run.limits["frame_margin_mm"]
    margin = float(given) if given is not None else sheet_overlaps._frame_margin(run.root_file)
    return (*sheet_overlaps._findings(sheet.rel, sheet.root, margin, page_check), margin)


def _overlap(run: _Run, sheet: _Sheet) -> None:
    for image in se._kids(sheet.root, "image"):
        run.gap("overlap", sheet.rel, "the size of an image is not read", se._uuid(image))
    found, skipped, _margin = _reused(run, sheet, False)
    for s in skipped:
        run.gap("overlap", sheet.rel, _SKIPPED.get(s["reason"], s["reason"]), s.get("uuid", ""))
    for f in found:
        if f["kind"] in OVERLAP_KINDS:
            items = [{k: v for k, v in i.items() if k != "box"} for i in f["items"]]
            run.find("overlap", sheet, _item_uuid(items[0]), f["at"], f"{f['kind']}: " + " and ".join(_named(i) for i in items), f["fix"],
                     kind=f["kind"], items=items, estimated=f["estimated"])


def _item_uuid(item: dict[str, Any]) -> str:
    return item["uuid"] or item.get("owner_uuid", "")  # a property has no uuid of its own: its symbol's


def _named(item: dict[str, Any]) -> str:
    text = item.get("reference") or item.get("name") or item.get("text") or ""
    return f"{item['kind']} {str(text)[:40]!r}" if text else item["kind"]


def _corners(node: Any) -> tuple[float, float, float, float]:
    """The box of a node with ``(at x y)`` and ``(size w h)`` (a table cell)."""
    (x, y, _a), size = se._at(node), node.find_children("size")[0]
    return x, y, x + size.get_float(0), y + size.get_float(1)


def _texts_not_reused(sheet: _Sheet) -> list[tuple[Any, str, Any, str]]:
    """``(owner, name, node, text as drawn)`` of the visible property texts that ``find_overlaps`` leaves out or measures short: Footprint,
    Datasheet, Description and ``ki_`` fields, the fields of labels and directive labels, and a field drawn with its name."""
    out = []
    for owner in sheet.root.children:
        if owner.is_atom or owner.name not in ("symbol", "sheet", "directive_label", "netclass_flag", *_LABELS) or not _readable(owner):
            continue
        for name, prop in _drawn_properties(owner):
            named = readability._yes(prop, "show_name", bare=False)
            quiet = owner.name not in ("symbol", "sheet") or name.startswith("ki_") or (owner.name == "symbol" and name in readability._QUIET_PROPERTIES)
            if named or quiet:
                text = sheet_tree.property_parts(prop)[1]
                out.append((owner, name, prop, f"{name}: {text}" if named else text))
    return out


def _property_box(owner: Any, prop: Any, text: str) -> tuple[float, float, float, float]:
    if owner.name == "symbol":
        return drawn_box(owner, prop, text)
    effects = prop.find("effects")
    return readability._text_box(text, se._at(prop), readability._font_size(effects), *readability._justify(effects))


def _outside_page(run: _Run, sheet: _Sheet) -> None:
    """``find_overlaps``' outside_page (symbols, sheet symbols, labels and texts), and the same test for what it does not read:
    wires, buses, bus entries, junctions, no-connect markers, shapes, text boxes and tables, and the texts of ``_texts_not_reused``."""
    found, skipped, margin = _reused(run, sheet, True)
    for s in skipped:
        run.gap("outside_page", sheet.rel, _SKIPPED.get(s["reason"], s["reason"]), s.get("uuid", ""))
    page = sheet_extents.page_size_mm(sheet.root)
    fix = "move the item inside the frame (move_symbols, move_labels, move_text or move_items), or shorten the text"

    def add(uuid: str, at: Iterable[float], kind: str, name: str, frame: dict[str, float], paper: dict[str, float], estimated: bool) -> None:
        where = ", ".join(f"{side} by {mm:g} mm" for side, mm in (paper or frame).items())
        run.find("outside_page", sheet, uuid, at, f"{name} is over the {'paper edge' if paper else 'frame'}: {where}", fix, kind=kind,
                 over_frame_mm=frame, over_paper_mm=paper, estimated=estimated)

    texts = _texts_not_reused(sheet) if page is not None else []
    own = {(se._uuid(owner), name) for owner, name, _prop, _text in texts}  # measured below, with the field's name
    for f in found:
        item = f["items"][0]
        if f["kind"] == "outside_page" and (item.get("owner_uuid"), item.get("property")) not in own:
            add(_item_uuid(item), f["at"], item["kind"], _named(item), f["over_frame_mm"], f["over_paper_mm"], f["estimated"])
    if page is None:
        return
    for owner, name, prop, text in texts:
        box = _property_box(owner, prop, text)
        frame = sheet_overlaps._sides(box, *page, margin, sheet_overlaps.TEXT_MM) if margin is not None else {}
        paper = sheet_overlaps._sides(box, *page, 0.0, sheet_overlaps.TEXT_MM)
        if frame or paper:
            add(se._uuid(owner), se._at(prop)[:2], "property", f"property {name} {text[:40]!r}", frame, paper, True)
    for node in sheet.root.children:
        if node.is_atom or node.name in sheet_extents.QUIET or node.name in _BOXED_BY_OVERLAPS or not _readable(node):
            continue  # an item that is not readable is a gap already
        if node.name == "image":
            run.gap("outside_page", sheet.rel, "the size of an image is not read", se._uuid(node))
            continue
        parts = _cells(node) if node.name == "table" else node.find_children("polyline") if node.name == "rule_area" else [node]
        boxes = [_corners(p) if p.name == "table_cell" else sheet_extents._measure(sheet.root, p)[0] for p in parts]
        box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
        frame = sheet_overlaps._sides(box, *page, margin, sheet_overlaps.BODY_MM) if margin is not None else {}
        paper = sheet_overlaps._sides(box, *page, 0.0, sheet_overlaps.BODY_MM)
        if frame or paper:
            add(se._uuid(node), box[:2], node.name, f"the {node.name}", frame, paper, False)


# --- notes


_CONTINUES = re.compile(r"\n\s*(?=[=\u2248])")
_OPERATOR = re.compile(r"[*/^+\u00d7\u00b7]|\d\s*-\s*\d")


def _is_derivation(text: str) -> bool:
    """A chain of two or more equals signs with arithmetic in one statement (``V = 0.8*(1+R1/R2) = 3.3``); a line that starts with an
    equals sign continues the line before. A SPICE directive (a text starting with a dot) is none."""
    if text.lstrip().startswith("."):
        return False
    statements = re.split(r"[;\n]|,(?!\d)|(?<!\d),", _CONTINUES.sub(" ", text))
    return any(len(re.findall(r"[=\u2248]", s)) >= 2 and _OPERATOR.search(s) for s in statements)


def _wrap(row: str, width: float, size: Point) -> list[str]:
    """The lines a text box of inner ``width`` breaks one stored line into, word by word (an estimate, as every text width)."""
    lines = [""]
    for word in row.split(" "):
        longer = f"{lines[-1]} {word}" if lines[-1] else word
        if lines[-1] and readability._text_width(longer, size) > width:
            lines.append(word)
        else:
            lines[-1] = longer
    return lines


class _Note:
    def __init__(self, node: Any) -> None:
        self.node = node
        self.at = se._at(node)[:2]
        text = (node.get_string(0) or "").strip("\n")
        self.text = text
        self.wrapped = False
        rows = text.split("\n")
        self.lines, self.longest = len(rows), max(len(r) for r in rows)
        effects = node.find("effects")
        size = readability._font_size(effects)
        self.height = size[1]
        at = se._at(node)
        self.level = node.name == "text" and at[2] % 180 == 0  # a text box is a note of its own, never a line of a stack
        if node.name == "text_box":
            width, tall = (node.find_children("size")[0].get_float(i) for i in (0, 1))
            margins = node.find_children("margins")
            inner = (width if at[2] % 180 == 0 else tall) - (sum(margins[0].get_float(i) for i in (0, 2)) if margins else 0.0)
            if inner <= 0:
                raise readability.ReadabilityError("a text box with no room for text")
            drawn = [line for row in rows for line in _wrap(row, inner, size)]
            self.lines, self.wrapped, self.longest = len(drawn), len(drawn) > len(rows), max(len(line) for line in drawn)
        else:
            h, v = readability._justify(effects)
            self.box = readability._text_box(text, at, size, h, v)

    def continues(self, above: _Note) -> bool:
        """This text is drawn as the next line under ``above``: level, sharing some width, at most one text height further down."""
        if not (self.level and above.level):
            return False
        gap = self.box[1] - above.box[3]
        return min(self.box[2], above.box[2]) > max(self.box[0], above.box[0]) and -above.height < gap <= above.height + 0.05 and self.box[1] > above.box[1]


def _notes(sheet: _Sheet) -> list[list[_Note]]:
    """The notes of a sheet: each text box, and each free text with the texts stacked under it line by line (``add_text`` writes one
    line per text, so a note of several lines is several texts)."""
    single = [_Note(n) for n in se._kids(sheet.root, "text") + se._kids(sheet.root, "text_box") if (n.get_string(0) or "").strip() and _readable(n)]
    single.sort(key=lambda n: (n.at[1], n.at[0]))
    out: list[list[_Note]] = []
    for note in single:
        home = next((stack for stack in out if note.continues(stack[-1])), None)
        if home is None:
            out.append([note])
        else:
            home.append(note)
    return out


def _sheet_note(run: _Run, sheet: _Sheet) -> None:
    limits = run.limits
    for stack in _notes(sheet):
        text = "\n".join(n.text for n in stack)
        lines, longest = sum(n.lines for n in stack), max(n.longest for n in stack)
        problems = [name for name, bad in (
            ("too_many_lines", lines > limits["max_note_lines"]), ("long_line", longest > limits["max_note_line_chars"]),
            ("ticket_number", any(re.search(p, text) for p in limits["ticket_patterns"])), ("derivation", _is_derivation(text))) if bad]
        if problems:
            first = stack[0]
            run.find("sheet_note", sheet, se._uuid(first.node), first.at, f"note {text[:40]!r}: " + ", ".join(problems),
                     f"shorten it to at most {limits['max_note_lines']} lines of {limits['max_note_line_chars']} characters without ticket numbers or "
                     "calculations (set_text, delete_text); put the reasoning in the project's documents",
                     problems=problems, lines=lines, longest_line=longest, estimated=any(n.wrapped for n in stack),
                     items=[{"kind": n.node.name, "uuid": se._uuid(n.node), "at": se._round_pt(*n.at)} for n in stack])


def _reference_block(run: _Run) -> None:
    """Per sheet use: the parts' numbers share one block of ``block_size``, and no two sheet uses share a block. A sheet use's
    block is the one most of its parts are in (the lower one on a tie); a multi-unit part counts on the first sheet it is on."""
    size = run.limits["block_size"]
    by_rel = {s.rel: s for s in run.sheets}
    nodes = {(s.rel, se._uuid(n)): n for s in run.sheets for n in s.symbols}
    for problem in sheet_tree.legacy_table_problems(run.tree):
        run.gap("reference_block", "", problem)
    uses: dict[tuple[str, str], list[tuple[str, str, int]]] = {}  # (sheet, use path) -> (reference, uuid, number)
    units: dict[str, set[str]] = {}  # the units met of each reference: a further unit is the same part, a repeated one is another part
    for rec in sheet_tree.placed_instances(run.tree):
        ref, rel, uuid = rec["ref"], rec["sheet"], rec["uuid"]
        if ref.startswith("#") or (rel, uuid) not in nodes:  # power symbols; a symbol without a lib_id is a gap of its own
            continue
        if rec["unproven_paths"] or rec["live_entries"] or rec["stale_only"] == "yes":
            run.gap("reference_block", rel, "the reference KiCad reads for this sheet use is not proven (annotate in KiCad)", uuid)
            continue
        number = re.search(r"(\d+)$", ref)
        if number is None:
            run.find("reference_block", by_rel[rel], uuid, se._at(nodes[rel, uuid])[:2], f"{ref or 'the symbol'} does not end in a number", "annotate it (fix_annotation or rename_ref)",
                     problem="no_number", reference=ref, use=rec["path"])
        else:
            met = units.setdefault(ref, set())
            further_unit = bool(met) and rec["unit"] not in met
            met.add(rec["unit"])
            if further_unit:
                continue
            uses.setdefault((rel, rec["path"]), []).append((ref, uuid, int(number[1])))
    taken: dict[int, tuple[str, str]] = {}
    for rel, path in ((run.tree.rel(f), p) for f, p in run.tree.uses):
        parts = uses.get((rel, path), [])
        if not parts:
            continue
        counts = Counter(n // size for _r, _u, n in parts)
        block = min(counts, key=lambda b: (-counts[b], b))
        sheet = by_rel[rel]
        for ref, uuid, number in parts:
            if number // size != block:
                run.find("reference_block", sheet, uuid, se._at(nodes[rel, uuid])[:2],
                         f"{ref} is outside the block {block * size} to {block * size + size - 1} of most parts of this sheet",
                         "renumber it into the sheet's block (rename_ref)", problem="outside_block", reference=ref, block=block * size, use=path)
        if block in taken:
            ref, uuid, _n = next(p for p in parts if p[2] // size == block)
            run.find("reference_block", sheet, uuid, se._at(nodes[rel, uuid])[:2],
                     f"this sheet use numbers its parts in the block {block * size} to {block * size + size - 1}, which {taken[block][0]} already uses",
                     "give each sheet a block of its own (rename_ref)", problem="block_shared", reference=ref, block=block * size, use=path,
                     shared_with={"sheet": taken[block][0], "use": taken[block][1]})
        else:
            taken[block] = (rel, path)


def _mandatory_fields(run: _Run) -> None:
    """Each placed part has every field of ``mandatory_fields``, not empty, blank or ``~``; Source also names a version (a digit).
    DNP parts are checked. Not checked: power symbols, parts marked off board, and LCSC on a part marked not in the BOM."""
    by_rel = {s.rel: s for s in run.sheets}
    for rel, rows in field_check._walk(run.tree):
        for sym in rows:
            if not sym.lib_id or {"power", "off_board"} & set(field_check._reasons(sym.parsed, sym.node, [*sym.refs, sym.own])):
                continue
            held = field_check._props(sym.node)
            if "footprint" in held:  # KiCad reads a property named "footprint" as the Footprint field (field_check)
                held.setdefault("Footprint", held["footprint"])
            in_bom = not any(n.get_string(0) == "no" for n in sym.node.find_children("in_bom"))
            gaps = {}
            for name in run.limits["mandatory_fields"]:
                if name == "LCSC" and not in_bom:
                    continue
                problem = field_check._problem(held.get(name))
                if problem is None and name == "Source" and not re.search(r"\d", held[name]):
                    problem = "no_version"
                if problem is not None:
                    gaps[name] = problem
            if gaps:
                run.find("mandatory_fields", by_rel[rel], sym.uuid, se._at(sym.node)[:2], f"{sym.refs[0]}: " + ", ".join(f"{k} {v}" for k, v in gaps.items()),
                         "fill the fields (set_properties, assign_footprints for the Footprint)", reference=sym.refs[0], fields=gaps)


# --- what is joined to what


class _Union:
    def __init__(self) -> None:
        self.parent: dict[Hashable, Hashable] = {}

    def find(self, item: Hashable) -> Hashable:
        self.parent.setdefault(item, item)
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def join(self, a: Hashable, b: Hashable) -> None:
        self.parent[self.find(a)] = self.find(b)


def _key(p: Point) -> tuple[int, int]:
    return round(p[0] * 1e4), round(p[1] * 1e4)  # KiCad's schematic unit is 100 nm


# KiCad joins every wire that passes under one of these (connection_graph.cpp, updateItemConnectivity)
_JOINING = ("junction", *_LABELS, "directive_label", "netclass_flag")


class _Pin:
    def __init__(self, symbol: Any, number: str, name: str, at: Point, names_net: bool) -> None:
        self.symbol, self.number, self.name, self.at, self.names_net = symbol, number, name, at, names_net


class _Graph:
    """What the wires of one sheet join, from raw tokens. A pin, a sheet pin and a wire end join what is on their very point; a
    junction and a label of any kind (``_JOINING``) also join every wire passing over them (KiCad's rule, ``connection_graph.cpp``); a wire end on the
    middle of another wire joins nothing. Names join nothing here: ``piece`` is one wired piece, ``group`` the pieces that
    share a part (a power symbol has one pin and bridges nothing; a sheet symbol is no part)."""

    def __init__(self, root: Any, symbols: list[Any]) -> None:
        self.root = root
        self.points, self._groups = _Union(), _Union()
        self.wires = [seg for w in se._kids(root, "wire") for seg in pairwise(se._wire_ends(w))]
        self._rows: dict[int, list[tuple[Point, Point]]] = {}
        self._columns: dict[int, list[tuple[Point, Point]]] = {}
        self._slanted: list[tuple[Point, Point]] = []
        for a, b in self.wires:
            self.points.join(_key(a), _key(b))
            if _key(a)[1] == _key(b)[1]:
                self._rows.setdefault(_key(a)[1], []).append((a, b))
            elif _key(a)[0] == _key(b)[0]:
                self._columns.setdefault(_key(a)[0], []).append((a, b))
            else:
                self._slanted.append((a, b))
        self.labels = [(n, se._at(n)[:2]) for kind in _LABELS for n in se._kids(root, kind)]
        for kind in _JOINING:
            for node in se._kids(root, kind):
                self._over(se._at(node)[:2])
        self.buses = [seg for b in se._kids(root, "bus") for seg in pairwise(se._wire_ends(b))]
        self.sheet_pins = [(s, p, se._at(p)[:2]) for s in se._kids(root, "sheet") for p in se._kids(s, "pin")]
        self.power = {id(s) for s in symbols if connectivity_check.is_power(root, s) or se._ref(s).startswith("#")}
        self.pins: list[_Pin] = []
        for symbol in symbols:
            alternates = connectivity_check._alternates(symbol)
            for pin in se.pin_positions(root, symbol, with_type=True, with_hidden=True):
                supply = pin["type"] == "power_in" and (id(symbol) in self.power or (pin["hidden"] and pin["number"] not in alternates))
                self.pins.append(_Pin(symbol, pin["number"], pin["name"], (pin["x"], pin["y"]), supply))
        first: dict[int, Hashable] = {}
        for pin in self.pins:
            piece = self.piece(pin.at)
            self._groups.find(piece)
            self._groups.join(piece, first.setdefault(id(pin.symbol), piece))
        entries = [(e, _entry_ends(e)) for e in se._kids(root, "bus_entry")]
        self.bus_ends = {self.piece(p) for _e, ends in entries for p in ends}
        self.odd: list[tuple[str, Any]] = []  # wiring whose joins are not followed here
        self.odd += [("a bus entry that does not lead from one wire to one bus", e) for e, ends in entries if sum(self.on_bus(p) for p in ends) != 1]
        self.odd += [("a label whose text can be a bus name, not on a bus", n) for n, at in self.labels if _is_bus(n.get_string(0) or "") and not self.on_bus(at)]

        self.odd += [("a label where a wire meets a bus, which can name either", n) for n, at in self.labels
                     if self.on_bus(at) and not _is_bus(n.get_string(0) or "") and any(se._segment_contains(a, b, at) for a, b in self.wires)]

    def on_bus(self, at: Point) -> bool:
        return any(se._segment_contains(a, b, at) for a, b in self.buses)

    def bus_names(self) -> list[tuple[set[str], Any]]:
        """Per connected bus that has labels: their texts and one of the labels."""
        joined = _Union()
        for a, b in self.buses:
            joined.join(_key(a), _key(b))
        stops = [p for seg in self.buses for p in seg] + [se._at(j)[:2] for j in se._kids(self.root, "junction")] + [at for _n, at in self.labels]
        for p in stops:  # any touch counts as a join here: more labels on one bus only means more doubt
            for a, b in self.buses:
                if se._segment_contains(a, b, p):
                    joined.join(_key(p), _key(a))
        held: dict[Hashable, tuple[set[str], Any]] = {}
        for node, at in self.labels:
            if self.on_bus(at):
                held.setdefault(joined.find(_key(at)), (set(), node))[0].add(node.get_string(0) or "")
        return list(held.values())

    def _over(self, at: Point) -> None:
        x, y = _key(at)
        for a, b in [*self._rows.get(y, ()), *self._columns.get(x, ()), *self._slanted]:
            if se._segment_contains(a, b, at):
                self.points.join((x, y), _key(a))

    def piece(self, at: Point) -> Hashable:
        return self.points.find(_key(at))

    def group(self, at: Point) -> Hashable:
        return self._groups.find(self.piece(at))

    def parts(self) -> dict[Hashable, int]:
        """How many placed parts (power symbols not counted) each group has."""
        held: dict[Hashable, set[int]] = {}
        for pin in self.pins:
            if id(pin.symbol) not in self.power:
                held.setdefault(self.group(pin.at), set()).add(id(pin.symbol))
        return {g: len(s) for g, s in held.items()}


def _entry_ends(entry: Any) -> list[Point]:
    (x, y, _a), size = se._at(entry), entry.find_children("size")[0]
    return [(x, y), (x + size.get_float(0), y + size.get_float(1))]


def _matches(name: str, patterns: list[str]) -> bool:
    """A label text or supply name against patterns. A slash is part of the name here, not a sheet path, so it is judged in KiCad's escaped
    form: the whole name, and each side of the slash."""
    name = name.replace("/", "{slash}")
    return default_class_nets._name_role(name, {"hit": [re.compile(p, re.IGNORECASE) for p in patterns]}) is not None


def _odd_wiring(run: _Run, rule: str, sheet: _Sheet) -> None:
    for reason, node in sheet.graph.odd:
        run.gap(rule, sheet.rel, reason, se._uuid(node))


def _ground_alignment(run: _Run, sheet: _Sheet) -> None:
    _odd_wiring(run, "ground_alignment", sheet)
    graph, tolerance = sheet.graph, run.limits["ground_y_tolerance_mm"] + 1e-6
    groups: dict[Hashable, list[Any]] = {}
    for pin in graph.pins:
        if id(pin.symbol) in graph.power and _matches(connectivity_check._value(pin.symbol), run.limits["ground_patterns"]):
            held = groups.setdefault(graph.group(pin.at), [])
            if not any(s is pin.symbol for s in held):
                held.append(pin.symbol)
    for symbols in groups.values():
        rows = [(s, se._at(s)[:2]) for s in symbols]
        ys = [se._r(at[1]) for _s, at in rows]
        if max(ys) - min(ys) <= tolerance:
            continue
        counts = Counter(ys)
        common = max(counts, key=lambda y: (counts[y], y))  # the most used one, the lower one on the page on a tie
        node, at = max(rows, key=lambda r: abs(r[1][1] - common))
        run.find("ground_alignment", sheet, se._uuid(node), at, f"{len(rows)} ground symbols of one group lie at Y {', '.join(f'{y:g}' for y in sorted(counts))} mm",
                 f"put them on one line, for example Y {common:g} (move_symbols)", common_y=common, y_values=sorted(counts),
                 items=[{"uuid": se._uuid(s), "at": se._round_pt(*p), "net": connectivity_check._value(s)} for s, p in rows])


def _local_label_in_block(run: _Run, sheet: _Sheet) -> None:
    """The same local label on two wired pieces of one group, or on two pieces at most ``label_near_mm`` apart (right-angled, between
    their nearest points) of which one hangs on a single part: a part joined by labels only is no group of its own."""
    _odd_wiring(run, "local_label_in_block", sheet)
    graph, near = sheet.graph, run.limits["label_near_mm"]
    parts = graph.parts()
    where: dict[Hashable, set[Point]] = {}
    for p in [q for w in graph.wires for q in w] + [q.at for q in graph.pins] + [at for _n, at in graph.labels]:
        where.setdefault(graph.piece(p), set()).add(p)
    names: dict[str, dict[Hashable, list[tuple[Any, Point]]]] = {}
    exempt = 0
    for node, at in graph.labels:
        name = node.get_string(0) or ""
        if node.name != "label":
            continue
        if graph.on_bus(at) or graph.piece(at) in graph.bus_ends:
            exempt += 1  # KiCad needs these labels
            continue
        if "${" in name:
            run.gap("local_label_in_block", sheet.rel, "a label with a text variable, whose name is not known here", se._uuid(node))
            continue
        names.setdefault(_plain(name), {}).setdefault(graph.piece(at), []).append((node, at))
    run.measured["bus_labels_exempt"] = run.measured.get("bus_labels_exempt", 0) + exempt
    for pieces in names.values():
        name = next(iter(pieces.values()))[0][0].get_string(0) or ""
        linked, basis = _Union(), {}
        for a, b in combinations(pieces, 2):
            groups = [graph.group(pieces[p][0][1]) for p in (a, b)]
            if groups[0] == groups[1]:
                why = "same_group"
            elif 1 in (parts.get(groups[0]), parts.get(groups[1])) and min(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p in where[a] for q in where[b]) <= near:
                why = "lone_part_nearby"
            else:
                continue
            linked.join(a, b)
            basis[a, b] = why
        sets: dict[Hashable, list[Hashable]] = {}
        for piece in pieces:
            sets.setdefault(linked.find(piece), []).append(piece)
        for held in sets.values():
            if len(held) < 2:
                continue
            labels = [row for piece in held for row in pieces[piece]]
            whys = {why for (a, _b), why in basis.items() if a in held}
            run.find("local_label_in_block", sheet, se._uuid(labels[0][0]), labels[0][1], f"local label {name!r} joins {len(held)} wired pieces inside one block",
                     "draw the wire and drop the labels (add_wires or connect_pins, delete_labels); keep labels for nets between groups or sheets",
                     label=name, basis="same_group" if "same_group" in whys else "lone_part_nearby",
                     items=[{"uuid": se._uuid(n), "at": se._round_pt(*p)} for n, p in labels])


_ESCAPE = re.compile(r"(?<![~^_$])\{(slash|dblquote|quote|lt|gt|backslash|bar|comma|colon|brace|dollar|space|tab|return)\}")
_MARKUP = re.compile(r"[~^_$]\{[^{}]*\}")
_SOLID = "\0"  # stands for a resolved escape or a piece of markup: neither a brace nor one of ~ ^ _


def _is_bus(name: str) -> bool:
    """The text may be a bus: it holds brackets with two dots (``D[0..7]``, also inside markup), or, with its escapes resolved as KiCad does
    before it looks for a bus (``{brace}`` is an opening brace), a closing brace and an opening brace that is not proven to open markup or a text
    variable (``USB{DP DM}``). What is not proven counts as a bus, so this is wider than KiCad: ``A[3..3]`` and ``~{X{Y}`` are plain names there."""
    if re.search(r"\[[^\]]*\.\.[^\]]*\]", name):
        return True
    name = _ESCAPE.sub(lambda m: "{" if m[1] == "brace" else _SOLID, name)
    if "}" not in name:
        return False
    while (short := _MARKUP.sub(_SOLID, name)) != name:
        name = short
    return "{" in name


_MAX_RANGE = 1024
_WORD = r"[A-Za-z0-9_+./-]"
_RANGE = re.compile(rf"({_WORD}*)\[([0-9]+)\.\.([0-9]+)\]([+PN-]?)")
_GROUP = re.compile(rf"({_WORD}*)(?<!_)\{{((?:{_WORD}|[\[\]])+(?: (?:{_WORD}|[\[\]])+)*)\}}")


def _names_in(text: str) -> list[str] | None:
    """The net names a label text can give: itself when it is no bus (``_is_bus``), or the members of a bus range or group (with and without
    the group's prefix). None when that is not proven. Only the plain bus forms are read, all of plain characters (``_WORD``): a range
    ``D[0..7]`` with two different ends at most ``_MAX_RANGE`` apart and at most one ``+``, ``-``, ``P`` or ``N`` after it, and a group ``USB{DP DM}``
    of names or such ranges with one space between them, whose prefix does not end in ``_`` (``_{`` opens subscript markup). KiCad reads more
    forms (commas, quotes, escapes, markup), so every other text that may be a bus, and every text with a text variable, is None."""
    if "${" in text:
        return None
    if not _is_bus(text):
        return [text]
    if span := _RANGE.fullmatch(text):
        low, high = sorted((int(span[2]), int(span[3])))
        return [f"{span[1]}{i}{span[4]}" for i in range(low, high + 1)] if 0 < high - low <= _MAX_RANGE else None
    group = _GROUP.fullmatch(text)
    if group is None:
        return None
    names: list[str] = []
    for part in group[2].split(" "):
        members = _names_in(part) if _RANGE.fullmatch(part) else [part] if re.fullmatch(f"{_WORD}+", part) else None
        if members is None:
            return None
        names += members
    return [n for name in names for n in ([name, f"{group[1]}.{name}"] if group[1] else [name])]


def _has_bus_alias(run: _Run) -> bool:
    """The project defines a bus alias (or its project file cannot be read): its members are names no label shows."""
    if any(s.root.find_children("bus_alias") for s in run.sheets):
        return True
    pro = run.root_file.with_suffix(".kicad_pro")
    try:
        return pro.is_file() and bool(json.loads(pro.read_text(encoding="utf-8")).get("schematic", {}).get("bus_aliases"))
    except (OSError, ValueError, AttributeError):
        return True


def _nothing_to_judge(run: _Run, nets: _Hierarchy) -> bool:
    """No sense name can be in the project: not among the names of its wires, nor among the texts and bus members of any label or sheet
    pin, and every such text is understood."""
    texts = {row[1] for row in nets.names}
    for sheet in run.sheets:
        for node, at in [*sheet.graph.labels, *((pin, at) for _s, pin, at in sheet.graph.sheet_pins)]:
            text = node.get_string(0) or ""
            if sheet.graph.on_bus(at) and not _is_bus(text):  # the name of an alias, or a label on a crossing
                return False
            texts.add(text)
    found: set[str] = set()
    for text in texts:
        names = _names_in(text)
        if names is None:
            return False
        found.update(names)
    return not _has_bus_alias(run) and not _sense_names(found, run.limits["sense_patterns"])


def _plain(name: str) -> str:
    """A name with KiCad's escapes resolved: ``VPP{slash}MCLR`` and ``VPP/MCLR`` are one net (the pic_programmer demo holds both)."""
    for escape, char in readability._ESCAPES.items():
        name = name.replace(escape, char)
    return name


def _pin_numbers(number: str) -> list[str]:
    """The numbers of a stacked pin: ``[1-3,7]`` is 1, 2, 3 and 7 (KiCad's ``ExpandStackedPinNotation``); any other text is one number.
    kicad-cli's netlist writes a space inside the brackets into the number (``[1, 2]`` gives ``1`` and ``_2``), so such a pin makes the sense
    rule incomplete."""
    if not (number.startswith("[") and number.endswith("]")):
        return [number]
    out: list[str] = []
    for part in filter(None, (p.strip() for p in number[1:-1].split(","))):
        first, dash, last = (t.strip() for t in part.partition("-"))
        if not dash:
            out.append(part)
            continue
        a, b = re.fullmatch(r"(.*?)([0-9]+)", first), re.fullmatch(r"(.*?)([0-9]+)", last)
        if not a or not b or a[1] != b[1] or int(a[2]) > int(b[2]) or int(b[2]) - int(a[2]) > 10_000:
            return [number]
        out += [f"{a[1]}{i}" for i in range(int(a[2]), int(b[2]) + 1)]
    return out or [number]


class _Hierarchy:
    """The nets of the whole project: the wired pieces of every sheet use, joined by local names on one sheet use, by global labels and
    supply names everywhere, and by a sheet pin and the hierarchical label of its name. ``doubt`` compares them with kicad-cli's
    own netlist, so a join that only KiCad knows is not missed in silence."""

    def __init__(self, run: _Run) -> None:
        self.nets = _Union()
        self.names: list[tuple[Hashable, str, str, _Sheet, Any, Point, str]] = []  # net, name, kind, sheet, node, at, use
        pins: list[tuple[Hashable, str, str, _Sheet, Any, Point, str]] = []  # sheet pins name a net too; after the labels, which say it better
        self.uses = [(sheet, path) for sheet in run.sheets for path in sheet.uses]
        for sheet, path in self.uses:
            local, shared = set(), set()
            for node, at in sheet.graph.labels:
                name = node.get_string(0) or ""
                if _is_bus(name) or sheet.graph.on_bus(at):
                    continue
                plain = _plain(name)
                scope = ("global", plain) if node.name == "global_label" else ("local", path, plain)
                (shared if node.name == "global_label" else local).add(plain)
                self._name((path, sheet.graph.piece(at)), scope, name, "label", sheet, node, at, path)
            for pin in sheet.graph.pins:
                if not pin.names_net:
                    continue
                power = id(pin.symbol) in sheet.graph.power
                name = connectivity_check._value(pin.symbol) if power else pin.name
                if name in ("", "~"):
                    continue
                lib = se._lib_symbol(sheet.root, pin.symbol)
                only_here = power and lib is not None and any(p.get_string(0) == "local" for p in lib.find_children("power"))
                plain = _plain(name)
                (local if only_here else shared).add(plain)
                self._name((path, sheet.graph.piece(pin.at)), ("local", path, plain) if only_here else ("global", plain), name,
                           "power" if power else "hidden_pin", sheet, pin.symbol, pin.at, path)
            for name in local & shared:
                self.nets.join(("local", path, name), ("global", name))
            for child, pin, at in sheet.graph.sheet_pins:
                name = pin.get_string(0) or ""
                if not _is_bus(name) and not sheet.graph.on_bus(at):
                    self.nets.join((path, sheet.graph.piece(at)), ("local", f"{path}/{se._uuid(child)}", _plain(name)))
                    pins.append(((path, sheet.graph.piece(at)), name, "label", sheet, pin, at, path))

        self.names += pins

    def _name(self, piece: Hashable, scope: Hashable, name: str, kind: str, sheet: _Sheet, node: Any, at: Point, path: str) -> None:
        self.nets.join(piece, scope)
        self.names.append((piece, name, kind, sheet, node, at, path))

    def net(self, sheet: _Sheet, path: str, at: Point) -> Hashable:
        return self.nets.find((path, sheet.graph.piece(at)))

    def pin_nets(self) -> set[tuple[tuple[str, str, str], Hashable]]:
        """``((sheet use, symbol uuid, pin number), net)`` of every pin; pins that share a number are each in it."""
        return {((path, se._uuid(p.symbol), number), self.net(sheet, path, p.at))
                for sheet, path in self.uses for p in sheet.graph.pins for number in _pin_numbers(p.number)}


    def doubt(self, run: _Run, judged: set[str]) -> str | None:
        """Why the nets followed here are not proven to be KiCad's, or None. kicad-cli's netlist (from a scratch copy) must hold the same
        pins on every net and must name each net by a name found on it here, or by a pin when none was found; no pin number of a part
        may be on two nets; and every net with a name in ``judged`` must have a pin in the comparison, else its joins are not seen."""
        try:
            with tempfile.TemporaryDirectory(prefix="boardproof-style-") as tmp:
                copy = sheet_authoring._copy_project(run.tree, [], Path(tmp))
                root = write_layer.load(kicad_cli.export_netlist(copy, Path(tmp) / "style.net"))
            theirs: dict[frozenset[tuple[str, str]], str] = {}
            for block in root.find_children("nets"):
                for net in block.find_children("net"):
                    pins = frozenset(tuple(n.find_children(k)[0].get_string(0) or "" for k in ("ref", "pin")) for n in net.find_children("node"))
                    theirs[pins] = net.find_children("name")[0].get_string(0) or ""  # type: ignore[index]
        except Exception as exc:  # noqa: BLE001 - no netlist, no proof
            return f"kicad-cli's netlist, which the nets are compared with, could not be read ({type(exc).__name__}: {exc})"
        refs = {(rec["path"], rec["uuid"]): rec["ref"] for rec in sheet_tree.placed_instances(run.tree, on_board_only=True)}
        ours: dict[Hashable, set[tuple[str, str]]] = {}
        where: dict[tuple[str, str], Hashable] = {}
        for (path, uuid, number), net in self.pin_nets():
            ref = refs.get((path, uuid), "#")  # power symbols and parts marked off board are not in the netlist
            if not ref.startswith("#"):
                ours.setdefault(net, set()).add((ref, number))
                if where.setdefault((ref, number), net) != net:
                    return f"pin {number} of {ref} is drawn at points on two nets; kicad-cli's netlist lists pin numbers, not points, so what each joins is not proven"
        names: dict[Hashable, set[str]] = {}
        for piece, name, *_rest in self.names:
            names.setdefault(self.nets.find(piece), set()).add(_plain(name))
        if unseen := sorted({row[1] for row in self.names if row[1] in judged and self.nets.find(row[0]) not in ours}):
            return f"named nets without a pin in kicad-cli's netlist, so what they join is not proven: {', '.join(unseen[:5])}"
        wrong = []
        for net, pins in ours.items():
            given = theirs.get(frozenset(pins))
            held = names.get(net, set())
            if given is None:
                wrong.append(min(pins))
            elif not (any(_plain(given) == n or _plain(given).endswith(f"/{n}") for n in held) if held else given.startswith(("Net-(", "unconnected-("))):
                wrong.append(min(pins))
        if wrong or len(ours) != len(theirs):
            example = f", for example at {', '.join(f'{r}.{p}' for r, p in sorted(wrong)[:5])}" if wrong else ""
            return f"the nets followed here are not those of kicad-cli's netlist ({len(ours)} here, {len(theirs)} there, {len(wrong)} differ{example})"
        return None


def _sense_names(names: set[str], patterns: list[str]) -> set[str]:
    """The names that match a sense pattern (``_matches``), a dot also read as an underscore (``ISNS.P``, a member of the group ``ISNS{P N}``).
    With the default patterns also ``CSN`` beside its ``CSP`` (alone it is a chip select): the two are compared as whole names, each slash and dot
    read as an underscore, so ``U1/CSN`` is no pair of ``U2/CSP``."""
    found = {n for n in names if _matches(n, patterns) or _matches(n.replace(".", "_"), patterns)}
    if patterns == DEFAULTS["sense_patterns"]:
        whole = {n: default_class_nets._words(re.sub(r"[/.]", "_", n)).upper() for n in names}
        present = set(whole.values())
        for name, text in whole.items():
            low = default_class_nets._SENSE_NEGATIVE.match(text)
            if low and f"{low['head']}P{low['tail'] or ''}" in present:
                found.add(name)
    return found


def _sense_net_join(run: _Run) -> None:
    """A net with a sense name that also carries a supply or ground name is joined to it without a net tie (a net tie keeps two nets);
    two net ties between one sense net and one supply net join them at more than one point."""
    nets = _Hierarchy(run)
    names = {row[1] for row in nets.names}
    sense = _sense_names(names, run.limits["sense_patterns"])
    run.measured["sense_nets"] = sorted(sense)
    if _nothing_to_judge(run, nets):
        return
    for sheet in run.sheets:
        _odd_wiring(run, "sense_net_join", sheet)
        crossing = [(n, at) for n, at in sheet.graph.labels if n.name != "label"] + [(p, at) for _s, p, at in sheet.graph.sheet_pins]
        for node, at in crossing:
            if _is_bus(node.get_string(0) or "") or sheet.graph.on_bus(at):
                run.gap("sense_net_join", sheet.rel, "a bus that crosses sheets is not followed to its member nets", se._uuid(node))
        for texts, node in sheet.graph.bus_names():
            if len(texts) > 1:
                run.gap("sense_net_join", sheet.rel, "a bus with more than one name, whose members KiCad joins, is not followed", se._uuid(node))
        for node, _at in sheet.graph.labels:
            if "${" in (node.get_string(0) or ""):
                run.gap("sense_net_join", sheet.rel, "a label with a text variable, whose name is not known here", se._uuid(node))
    supplies = {name for _p, name, kind, *_rest in nets.names if name not in sense and (kind != "label" or _matches(name, run.limits["power_patterns"]))}
    if (doubt := nets.doubt(run, sense | supplies)) is not None:
        run.gap("sense_net_join", "", doubt)
    supply: dict[Hashable, set[str]] = {}
    for piece, name, *_rest in nets.names:
        if name in supplies:
            supply.setdefault(nets.nets.find(piece), set()).add(name)
    sensed: dict[Hashable, set[str]] = {}
    for piece, name, _kind, sheet, node, at, path in nets.names:
        net = nets.nets.find(piece)
        if name not in sense or name in sensed.setdefault(net, set()):
            continue
        sensed[net].add(name)
        if net in supply:
            power = ", ".join(sorted(supply[net]))
            run.find("sense_net_join", sheet, se._uuid(node), at, f"sense net {name!r} is the same net as {power}",
                     "join them through one net-tie symbol (Device:NetTie_2) at the point where the sense line is meant to start",
                     problem="no_net_tie", sense_net=name, power_net=power, use=path)
    ties: dict[tuple[Hashable, Hashable], list[tuple[str, _Sheet, Any]]] = {}
    tie = re.compile(run.limits["net_tie_pattern"], re.IGNORECASE)
    refs = {(r["path"], r["uuid"]): r["ref"] for r in sheet_tree.placed_instances(run.tree)}
    for sheet, path in nets.uses:
        for symbol in sheet.symbols:
            if not (tie.search(symbol.find_children("lib_id")[0].get_string(0) or "") or tie.search(sheet_tree._property(symbol, "Footprint"))):
                continue
            ends = {nets.net(sheet, path, p.at) for p in sheet.graph.pins if p.symbol is symbol}
            for s in ends & sensed.keys():
                for p in ends & supply.keys():
                    if s != p and sensed[s]:
                        ties.setdefault((s, p), []).append((refs.get((path, se._uuid(symbol)), se._ref(symbol)), sheet, symbol))
    for (s, p), rows in ties.items():
        if len(rows) > 1:
            _ref, sheet, symbol = rows[1]
            name, power = sorted(sensed[s])[0], ", ".join(sorted(supply[p]))
            run.find("sense_net_join", sheet, se._uuid(symbol), se._at(symbol)[:2], f"{len(rows)} net ties join sense net {name!r} and {power}",
                     "keep one net tie, at the point where the sense line is meant to start", problem="several_net_ties", sense_net=name, power_net=power,
                     net_ties=[r[0] for r in rows])


_PER_SHEET: dict[str, Callable[[_Run, _Sheet], None]] = {"paper_size": _paper_size, "text_size": _text_size, "sheet_note": _sheet_note, "overlap": _overlap,
                                                              "outside_page": _outside_page, "ground_alignment": _ground_alignment,
                                                              "local_label_in_block": _local_label_in_block}
_PROJECT: dict[str, Callable[[_Run], None]] = {"reference_block": _reference_block, "mandatory_fields": _mandatory_fields,
                                                    "sense_net_join": _sense_net_join}


# --------------------------------------------------------------------------- the call


def _tree(sch_path: str, root_sch: str | None) -> tuple[Path, Any]:
    """The root file and its tree, incomplete or not; refused when the root itself does not load or the sheet is not in a whole tree."""
    file = Path(sch_path)
    if not file.is_file():
        raise SheetAuthoringError("file_not_found", f"sheet not found: {file}")
    root_file = sheet_authoring.find_root(file, root_sch)
    if not root_file.is_file():
        raise SheetAuthoringError("root_not_found", f"root sheet not found: {root_file}")
    tree = sheet_tree.walk(root_file)
    if not tree.files:
        raise SheetAuthoringError("sheet_tree_incomplete", f"the root sheet {root_file.name} cannot be loaded: " + "; ".join(tree.problems), **tree.report())
    if not tree.problems and file.resolve() not in {f.resolve() for f in tree.files}:
        raise SheetAuthoringError("parent_not_in_tree", f"{file.name} is not reached from the root sheet {root_file.name}", **tree.report())
    return root_file, tree


def _other_roots(root_file: Path, tree: Any) -> str | None:
    """Why the tree is not the whole project: a project file (in the root's folder or above it) that names this root names further
    top-level sheets too (KiCad 10), or a project file cannot be read."""
    root, held = root_file.resolve(), {f.resolve() for f in tree.files}
    for folder in list(root.parents)[:sheet_authoring.MAX_PARENTS_SEARCHED]:
        for pro in sorted(folder.glob("*.kicad_pro")):
            try:
                settings = json.loads(pro.read_text(encoding="utf-8"))
                named = [(folder / str(entry["filename"])).resolve() for entry in settings.get("schematic", {}).get("top_level_sheets", [])]
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                return f"the project file {pro.name} cannot be read, so the project's top-level sheets are not known ({type(exc).__name__})"
            missing = sorted(n.name for n in named if n not in held)
            if missing and (root in named or pro == root.with_suffix(".kicad_pro")):
                return f"the project has further top-level sheets, which are not read or compared: {', '.join(missing)}"
    return None


def _parent_project(root_file: Path) -> str | None:
    """Why ``root_file``, given as the root, may be a child sheet of another project around it, or None. A sheet with a project file of
    its own name is a root."""
    if root_file.with_suffix(".kicad_pro").is_file():
        return None
    around = sheet_authoring.discover_projects(root_file)
    if around["contains"]:
        return f"the given root is a child sheet of {', '.join(r.name for r, _t in around['contains'])}, whose other sheets are not read (pass that as root_sch)"
    return f"the given root may be a child sheet of a project that does not read whole: {'; '.join(around['unreadable'])}" if around["unreadable"] else None


def _guarded(run: _Run, rule: str, rel: str, step: Callable[..., None], *args: Any) -> None:
    try:
        step(*args)
    except Exception as exc:  # noqa: BLE001 - a rule that cannot read a sheet is reported, never read as nothing found
        run.gap(rule, rel, f"the rule could not read the sheet ({type(exc).__name__}: {exc})")


def check_schematic_style(sch_path: str, root_sch: str | None = None, rules: Any = None, thresholds: Any = None, detail: bool = False) -> dict[str, Any]:
    """Read-only: the findings of the chosen rules on every sheet file of the project (see the module docstring)."""
    try:
        chosen, limits = _rules(rules), _thresholds(thresholds)
        root_file, tree = _tree(sch_path, root_sch)
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)
    run = _Run(tree, root_file, limits)
    for problem in [*tree.problems, *filter(None, [_other_roots(root_file, tree), _parent_project(root_file)])]:
        run.gap("*", "", problem)
    for sheet in run.sheets:
        for reason, uuid in sheet.unreadable():
            run.gap("*", sheet.rel, reason, uuid)
    for rule in chosen:
        if rule in _PROJECT:
            _guarded(run, rule, "", _PROJECT[rule], run)
        else:
            for sheet in run.sheets:
                _guarded(run, rule, sheet.rel, _PER_SHEET[rule], run, sheet)
    return _answer(run, root_file, chosen, detail)


def _answer(run: _Run, root_file: Path, chosen: list[str], detail: bool) -> dict[str, Any]:
    order = {s.rel: i for i, s in enumerate(run.sheets)}
    found = sorted(run.findings, key=lambda f: (order[f["sheet"]], RULES.index(f["rule"]), f["at"] or [], f["uuid"]))
    gaps = run.not_measured
    sheets = []
    for sheet in run.sheets:
        counts = {r: sum(1 for f in found if f["sheet"] == sheet.rel and f["rule"] == r) for r in chosen}
        sheets.append({"sheet": sheet.rel, "uses": len(sheet.uses), "findings": sum(counts.values()), "by_rule": {r: n for r, n in counts.items() if n},
                       "measured": not any(g["sheet"] in ("", sheet.rel) for g in gaps)})
    report = {k: v for k, v in run.tree.report().items() if k != "sheets"}
    report["unreferenced_sheets"] = [r for r in report["unreferenced_sheets"] if not any(p.startswith(".") for p in r.split("/")[:-1])]
    listed = output_detail.capped("findings", found, detail, None)
    return {
        "status": "incomplete" if gaps else "ok", "ok": not gaps, "written": False, "root": run.tree.rel(root_file),
        **({"reason": f"{len(gaps)} thing(s) could not be measured (not_measured); no sheet they touch counts as free of findings"} if gaps else {}),
        "no_findings": not found and not gaps, "rules": chosen, "thresholds": run.limits,
        "counts": {r: sum(1 for f in found if f["rule"] == r) for r in chosen},
        "measured": run.measured, "sheets": sheets, "not_measured": gaps, **listed,
        **({"detail_note": f"findings is cut to the first {output_detail.FINDINGS_LIMIT}; pass detail=true for every one."} if listed["findings_truncated"] else {}),
        "not_checked": NOT_CHECKED, **report,
    }
