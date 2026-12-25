"""One rule for every writer that copies a library symbol into a sheet: the copy holds only what the sheet's file version knows (GitHub issue 673).

A library of KiCad 10 spells a symbol with tokens an older KiCad does not know, and its parser stops at the first of them, so a
sheet of an older file version that holds such a copy does not load in the KiCad its version names (measured with kicad-cli 8.0.9
and 9.0.9: ``Device:R`` in a sheet of 20231120 or 20250114). KiCad 10 reads it without a word. ``fit`` therefore

- spells a token as the sheet's version does, where that version has a word for the same thing (``hide``, ``power``);
- leaves a token out, where the drawing and the netlist stay the same without it;
- refuses by name (``symbol_needs_newer_sheet``) everything else, whatever ``_KICAD8`` and ``_ADDED`` do not list at that place included.

A private field is left out too, although KiCad 10 lists it in the ``libparts`` section of the netlist: no part, net or drawing has
it, and the tools name it in their answer (``private_fields_left_out``).

The versions are those of KiCad's history of ``sch_file_versions.h``: the first schematic version whose parser has the token.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import write_layer
from boardproof.sheet_authoring import SheetAuthoringError

OLDEST = 20231120  # KiCad 8; for an older sheet nothing is changed, and only what KiCad 6 reads is taken (``_KICAD6``)

MARGINS = 20240417
EMBEDDED_FONTS = 20240620
EMBEDDED_FILES = 20240819  # 20240620 had them with another checksum
HIDE_YES = 20241004  # (hide yes) in a pin, pin_names and pin_numbers
PRIVATE_FIELD = 20241209
HATCH = 20250222
FIELD_HIDE = 20250222  # (hide yes) as a child of the property (KiCad 9.0.0 lacks it, later 9.0 releases read it)
POWER_KIND = 20250227  # (power global), (power local)
JUMPERS = 20250425  # the parser got them while the version stayed 20250318
BODY_STYLES = 20250827
CORNER_RADIUS = 20250829
STACKED_PINS = 20250901
TILDE_IS_TEXT = 20250318  # below it KiCad reads ``~`` as an empty field value, pin name or pin number
OVERBAR = 20210606  # below it KiCad reads ``~X~`` as an overbar
ARCS = 20230122  # below it KiCad may turn the ends of an arc around
POS_FILES = 20260101

_TYPES = "input|output|bidirectional|tri_state|passive|unspecified|power_in|power_out|open_collector|open_emitter|unconnected|no_connect|free"
_SHAPES = "line|inverted|clock|inverted_clock|input_low|clock_low|output_low|edge_clock_high|non_logic"
_YES_NO = "yes|no"
_DRAW = "arc bezier circle pin polyline rectangle text text_box"

# What the parser of KiCad 8.0 reads in a library symbol, per place: the pattern of the atoms (T a text, quoted or a bare word, N a number, else that
# bare word), and the children; ``radius:length`` is a child named radius read as the place ``length``. Anything else is refused.
_KICAD8: dict[str, tuple[str, str]] = {
    "top": ("T", f"power pin_names pin_numbers exclude_from_sim:flag in_bom:flag on_board:flag property extends:label symbol:unit {_DRAW}"),
    "unit": ("T", f"unit_name:label {_DRAW}"),
    "power": ("", ""), "pin_names": ("(hide)?", "offset:length"), "pin_numbers": ("hide", ""),
    "flag": (_YES_NO, ""), "maybe": (f"({_YES_NO})?", ""), "label": ("T", ""), "length": ("N", ""), "xy": ("N N", ""), "at": ("N N( N)?", ""), "color": ("N N N N", ""),
    "property": ("T T", "id:length at effects show_name:maybe do_not_autoplace:maybe"),
    "arc": ("(private)?", "start:xy mid:xy end:xy radius:old_arc stroke fill"), "old_arc": ("", "at length angles:xy"),
    "bezier": ("(private)?", "pts stroke fill"), "polyline": ("(private)?", "pts stroke fill"), "pts": ("", "xy"),
    "circle": ("(private)?", "center:xy radius:length stroke fill"),
    "rectangle": ("(private)?", "start:xy end:xy stroke fill"),
    "text": ("(private )?T", "at effects"), "text_box": ("(private )?T", "start:xy end:xy at size:xy stroke fill effects"),
    "stroke": ("", "width:length type:line_style color"), "line_style": ("dash|dot|dash_dot|dash_dot_dot|solid|default", ""),
    "fill": ("", "type:fill_type color"), "fill_type": ("none|outline|background|color", ""),
    "effects": ("(hide)?", "font justify href:label hide:maybe"), "justify": ("((left|right|top|bottom|mirror)( (left|right|top|bottom|mirror))*)?", ""),
    "font": ("((bold|italic)( (bold|italic))*)?", "face:label size:xy thickness:length bold:maybe italic:maybe color line_spacing:length"),
    "pin": (f"({_TYPES}) ({_SHAPES})( hide)?", "at length name:pin_text number:pin_text alternate"), "pin_text": ("T", "effects"),
    "alternate": (f"T ({_TYPES}) ({_SHAPES})", ""),
}
# the same for KiCad 6.0 (by reading its source), for a sheet older than ``OLDEST``
_KICAD6: dict[str, tuple[str, str]] = {
    **{place: (atoms.replace("(private)?", "").replace("(private )?", ""), children) for place, (atoms, children) in _KICAD8.items()},
    "top": ("T", "power pin_names pin_numbers in_bom:flag on_board:flag property extends:label symbol:unit arc bezier circle pin polyline rectangle text"),
    "unit": ("T", "arc bezier circle pin polyline rectangle text"),
    "property": ("T T", "id:length at effects"),
    "line_style": ("dash|dot|dash_dot|solid|default", ""), "fill_type": ("none|outline|background", ""),
    "effects": ("(hide)?", "font justify"), "font": ("((bold|italic)( (bold|italic))*)?", "size:xy thickness:length"),
}
# what later versions added to ``_KICAD8``: since, place, pattern of the atoms (None: as before), further children
_ADDED: tuple[tuple[int, str, str | None, str], ...] = (
    (MARGINS, "text_box", None, "margins:color"),
    (EMBEDDED_FONTS, "top", None, "embedded_fonts:flag"),
    (EMBEDDED_FILES, "top", None, "embedded_files:any"),
    (HIDE_YES, "pin", None, "hide:flag"), (HIDE_YES, "pin_names", None, "hide:flag"), (HIDE_YES, "pin_numbers", "(hide)?", "hide:flag"),
    (PRIVATE_FIELD, "property", "(private )?T T", ""),
    (HATCH, "fill_type", "none|outline|background|color|hatch|reverse_hatch|cross_hatch", ""),
    (FIELD_HIDE, "property", None, "hide:flag"),
    (POWER_KIND, "power", "(global|local)?", ""),
    (JUMPERS, "top", None, "duplicate_pin_numbers_are_jumpers:flag jumper_pin_groups:any"),
    (BODY_STYLES, "top", None, "body_styles:any"),
    (CORNER_RADIUS, "rectangle", None, "radius:length"),
)


def _grammar(version: int) -> dict[str, tuple[str, dict[str, str]]]:
    known = dict(_KICAD6 if version < OLDEST else _KICAD8)
    for since, place, atoms, children in _ADDED:
        if version >= since:
            known[place] = (known[place][0] if atoms is None else atoms, f"{known[place][1]} {children}")
    return {place: (atoms, {name: place_ or name for name, _, place_ in (c.partition(":") for c in children.split())}) for place, (atoms, children) in known.items()}


def _pattern(atoms: str) -> str:
    """``atoms`` as a regular expression over the words of ``_atom``."""
    return re.sub(r"\bT\b", "(?!#( |$))[^ ]+", re.sub(r"\bN\b", "#", atoms))


def _atom(node: SExp) -> str:
    text = write_layer.serialise(node, compact=True).strip()
    return '"' if text.startswith('"') else "#" if re.fullmatch(r"[-+]?[0-9.]+(e[-+]?[0-9]+)?", text, re.IGNORECASE) else text


def _copy(node: SExp) -> SExp:
    """A copy of the tree: ``copy.deepcopy`` took 18 s for the 460 symbols of KiCad's largest demo, this about 4 s."""
    out = copy.copy(node)
    out.children = [_copy(c) for c in node.children]
    return out


def _kids(node: SExp, name: str) -> list[SExp]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _words(node: SExp) -> list[Any]:
    return [c.value for c in node.children if c.is_atom]


class _Fit:
    def __init__(self, symbol: SExp, version: int, lib_id: str) -> None:
        self.symbol, self.version, self.lib_id = symbol, version, lib_id

    def refuse(self, what: str, since: int | None) -> SheetAuthoringError:
        if since is None:
            why = (f"and this tool does not know whether the KiCad of the sheet's file version {self.version} reads that")
        else:
            why = (f"known from file version {since} on, and the sheet is of version {self.version}: the KiCad of that version would not load the sheet or would read the symbol "
                   "otherwise, and without it the drawing or the netlist would change")
        return SheetAuthoringError(
            "symbol_needs_newer_sheet",
            f"{self.lib_id} has {what}, {why}; nothing was written. kicad-cli sch upgrade <sheet> brings the sheet to this KiCad's version "
            "(an older KiCad cannot open it afterwards).",
            lib_id=self.lib_id, needs=what, needs_version=since, sheet_version=self.version)

    def yes(self, node: SExp) -> bool:
        words = _words(node)
        if words not in (["yes"], ["no"]) or len(node.children) != 1:
            raise self.refuse(write_layer.serialise(node, compact=True), None)
        return words == ["yes"]

    def run(self) -> None:
        self.drop(self.symbol, "in_pos_files")  # the placed symbol has its own flag
        if self.version < STACKED_PINS:
            for unit in (self.symbol, *_kids(self.symbol, "symbol")):
                for pin in _kids(unit, "pin"):
                    for number in _kids(pin, "number"):
                        if (number.get_string(0) or "").startswith("["):
                            raise self.refuse(f"the stacked pin number {number.get_string(0)!r}", STACKED_PINS)
        if self.version < BODY_STYLES:
            for node in _kids(self.symbol, "body_styles"):
                # an older KiCad finds the De Morgan style by its drawing
                drawn = any((u.get_string(0) or "").rsplit("_", 1)[-1] == "2" and any(not c.is_atom and c.name != "unit_name" for c in u.children)
                            for u in _kids(self.symbol, "symbol"))
                if _words(node) != ["demorgan"] or not drawn:
                    raise self.refuse(write_layer.serialise(node, compact=True), BODY_STYLES)
                self.symbol.children.remove(node)
        if self.version < JUMPERS:
            for node in _kids(self.symbol, "duplicate_pin_numbers_are_jumpers"):
                if self.yes(node):
                    raise self.refuse("(duplicate_pin_numbers_are_jumpers yes)", JUMPERS)
                self.symbol.children.remove(node)
            for node in _kids(self.symbol, "jumper_pin_groups"):
                if node.children:
                    raise self.refuse("(jumper_pin_groups ..)", JUMPERS)
                self.symbol.children.remove(node)
        if self.version < POWER_KIND:
            for node in _kids(self.symbol, "power"):
                if _words(node) not in ([], ["global"]):
                    raise self.refuse(write_layer.serialise(node, compact=True), POWER_KIND)
                node.children.clear()
        if self.version < PRIVATE_FIELD:
            self.private_fields()
        if self.version < EMBEDDED_FILES and _kids(self.symbol, "embedded_files"):
            raise self.refuse("(embedded_files ..)", EMBEDDED_FILES)
        if self.version < EMBEDDED_FONTS:
            for node in _kids(self.symbol, "embedded_fonts"):
                if self.yes(node):
                    raise self.refuse("(embedded_fonts yes)", EMBEDDED_FONTS)
                self.symbol.children.remove(node)
        self.walk(self.symbol)
        self.check()

    def check(self) -> None:
        self.check_place(self.symbol, "top", _grammar(self.version))

    def check_place(self, node: SExp, place: str, grammar: dict[str, tuple[str, dict[str, str]]]) -> None:
        if place == "any":  # texts and data, known as a whole from its version on
            return
        atoms, children = grammar[place]
        below = [c for c in node.children if not c.is_atom]
        if not re.fullmatch(_pattern(atoms), " ".join(_atom(c) for c in node.children if c.is_atom)):
            raise self.refuse(f"{write_layer.serialise(node, compact=True)[:80]!r}", None)
        if place == "pin_names" and self.version < HIDE_YES and below and (len(below) > 1 or node.children[0] is not below[0]):
            raise self.refuse("pin_names with more than one offset or with hide before it", HIDE_YES)
        for child in below:
            if child.name not in children:
                raise self.refuse(f"({child.name} ..) in ({node.name} ..)", None)
            self.check_place(child, children[child.name], grammar)

    @staticmethod
    def drop(node: SExp, name: str) -> None:
        node.children[:] = [c for c in node.children if c.is_atom or c.name != name]

    def private_fields(self) -> None:
        private = [f for f in _kids(self.symbol, "property") if is_private(f)]
        rest = "".join(write_layer.serialise(c, compact=True) for c in self.symbol.children if not any(c is f for f in private))
        for field in private:
            name = _words(field)[1]
            if "${" + str(name).lower() in rest.lower():
                raise self.refuse(f"the private field {name!r}, which a text of the symbol shows", PRIVATE_FIELD)
        self.symbol.children[:] = [c for c in self.symbol.children if not any(c is f for f in private)]

    def walk(self, node: SExp) -> None:
        if node.name == "property" and self.version < FIELD_HIDE:
            self.field_hide(node)
        if node.name in ("pin", "pin_names", "pin_numbers") and self.version < HIDE_YES:
            for hide in _kids(node, "hide"):
                at = node.children.index(hide)
                node.children[at:at + 1] = [write_layer.symbol("hide")] if self.yes(hide) else []
            if node.name == "pin_names":  # KiCad 8 wants one offset, first; KiCad 10 follows the last
                for offset in _kids(node, "offset")[:-1]:
                    node.children[:] = [c for c in node.children if c is not offset]
                node.children.sort(key=lambda c: c.is_atom)
        if node.name == "rectangle" and self.version < CORNER_RADIUS:
            for radius in _kids(node, "radius"):
                if radius.get_float(0) != 0:
                    raise self.refuse("a rectangle with rounded corners", CORNER_RADIUS)
                node.children.remove(radius)
        for child in node.children:
            if child.is_atom:
                continue
            if child.name == "margins" and self.version < MARGINS:
                raise self.refuse("a text box with margins", MARGINS)
            if child.name == "type" and self.version < HATCH and _words(child)[:1] in (["hatch"], ["reverse_hatch"], ["cross_hatch"]):
                raise self.refuse(f"a {_words(child)[0]} fill", HATCH)
            if child.name not in ("embedded_files", "jumper_pin_groups"):  # texts, no tokens
                self.walk(child)
        if self.version < HIDE_YES:  # nothing to hide: KiCad 8 wants a word in it
            node.children[:] = [c for c in node.children if c.is_atom or c.name not in ("pin_names", "pin_numbers") or c.children]

    def field_hide(self, field: SExp) -> None:
        """KiCad 10 follows the last word on hiding, in the field or in its effects."""
        if not _kids(field, "hide"):
            return
        hidden = False
        for node in [c for c in field.children if not c.is_atom]:
            if node.name == "hide":
                hidden = self.yes(node)
            elif node.name == "effects":
                for word in node.children:
                    if (word.value if word.is_atom else word.name) == "hide":
                        hidden = word.is_atom or not word.children or self.yes(word)
        self.drop(field, "hide")
        effects = _kids(field, "effects")
        if not effects:
            effects = [SExp.list("effects", SExp.list("font", SExp.list("size", 1.27, 1.27)))]
            field.children.append(effects[0])
        for node in effects:
            node.children[:] = [c for c in node.children if (c.value if c.is_atom else c.name) != "hide"]
        if hidden:
            effects[-1].children.append(SExp.list("hide", write_layer.symbol("yes")))


def reads_otherwise(symbol: SExp, library_version: int | None, version: int | None) -> bool:
    """Whether KiCad may read the text of the library ``symbol`` otherwise in a sheet of ``version`` than in its older library (issue 679).
    These are all the places where the symbol parser of KiCad 10.0.9 asks for the file's version (sch_io_kicad_sexpr_parser.cpp lines
    644, 776, 1108, 1362, 1705-1747): ``~`` (an overbar, or an empty field, pin name or pin number), a second body style that is only drawn, an arc.
    It answers yes too often, never too seldom; ``lib_refresh.embeddable`` then proves the copy. A library of unknown version counts as the oldest."""
    def between(limit: int) -> bool:
        return version is not None and (library_version or 0) < limit <= version

    text = write_layer.serialise(symbol, compact=True)
    return ((between(OVERBAR) or between(TILDE_IS_TEXT)) and "~" in text
            or between(ARCS) and "(arc" in text
            or between(BODY_STYLES) and any((u.get_string(0) or "").rsplit("_", 1)[-1] == "2" for u in _kids(symbol, "symbol")))


def _tildes(symbol: SExp) -> list[tuple[SExp, int]]:
    """The fields, pin names and pin numbers of a library symbol whose text is ``~``, each with the index of that atom."""
    places = [(field, 2 if is_private(field) else 1) for field in _kids(symbol, "property")]
    for unit in (symbol, *_kids(symbol, "symbol")):
        places += [(node, 0) for pin in _kids(unit, "pin") for word in ("name", "number") for node in _kids(pin, word)]
    return [(node, i) for node, i in places if len(node.children) > i and node.children[i].is_atom and node.children[i].value == "~"]


def said_outright(symbol: SExp, as_read: SExp, version: int | None) -> SExp:
    """The text ``symbol`` of a library for a newer sheet of ``version``, with what KiCad took from the library's age written down: the body
    styles that ``as_read`` (the symbol as KiCad reads it in its library, in KiCad's form) declares, and an empty text for ``~`` where
    ``as_read`` has none. KiCad's own form is not always such a text: it turns hidden texts into fields and renames them at the next read.
    Whether the result reads as in the library is for the caller to prove (``lib_refresh._judge``)."""
    if version is None:
        return symbol
    styles = _kids(as_read, "body_styles") if version >= BODY_STYLES and not _kids(symbol, "body_styles") else []
    empty = version >= TILDE_IS_TEXT and _tildes(symbol) and not _tildes(as_read)
    if not styles and not empty:
        return symbol
    out = _copy(symbol)
    for node, i in _tildes(out) if empty else []:
        write_layer.set_string(node, i, "")
    first_unit = next((i for i, c in enumerate(out.children) if not c.is_atom and c.name in ("property", "symbol")), len(out.children))
    out.children[first_unit:first_unit] = [_copy(s) for s in styles]
    return out


def is_private(field: SExp) -> bool:
    return len(_words(field)) > 2 and _words(field)[0] == "private"


def private_fields_left_out(symbol: SExp, version: int | None) -> list[str]:
    """The names of the private fields of the library ``symbol`` that ``fit`` leaves out for a sheet of ``version``."""
    return [] if version is None or version >= PRIVATE_FIELD else [str(_words(f)[1]) for f in _kids(symbol, "property") if is_private(f)]


def without_private(symbol: SExp, version: int | None) -> SExp:
    """The library ``symbol`` a copy in a sheet of ``version`` is compared with."""
    if not private_fields_left_out(symbol, version):
        return symbol
    out = copy.deepcopy(symbol)
    out.children[:] = [c for c in out.children if c.is_atom or c.name != "property" or not is_private(c)]
    return out


def fit(symbol: SExp, version: int | None, lib_id: str) -> SExp:
    """``symbol`` as a sheet of file ``version`` can hold it: itself where nothing has to change, else a changed copy.
    Raises ``symbol_needs_newer_sheet`` (the module doc says when)."""
    if version is not None and version >= POS_FILES:
        return symbol
    if version is None:
        raise SheetAuthoringError("symbol_needs_newer_sheet", f"the sheet has no file version that can be read, so whether it can hold {lib_id} is not known; nothing was written", lib_id=lib_id)
    if version < OLDEST:
        _Fit(symbol, version, lib_id).check()
        return symbol
    out = copy.deepcopy(symbol)
    _Fit(out, version, lib_id).run()
    return symbol if write_layer.serialise(out) == write_layer.serialise(symbol) else out


def holds(symbol: SExp, version: int | None) -> bool:
    """False when the copy ``symbol`` is known to need a newer sheet than one of ``version``, or another spelling in it. Not judged, so
    True: a sheet older than ``OLDEST`` (what KiCad 7 reads is not listed here) and a form this module does not list."""
    if version is None:
        return False
    if version < OLDEST or version >= POS_FILES:
        return True
    out = _copy(symbol)
    try:
        _Fit(out, version, symbol.get_string(0) or "").run()
    except SheetAuthoringError as exc:
        if exc.details.get("needs_version") is not None:
            return False
    return write_layer.serialise(out) == write_layer.serialise(symbol)  # what was changed before an unlisted form stopped it counts
