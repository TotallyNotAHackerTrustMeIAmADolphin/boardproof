"""The area board-level texts cover, as KiCad itself plots them (GitHub issue 640).

The readers that size a text by its characters cannot size a text variable, a TrueType face, a knockout, a text without a
size or a text box. ``measure`` lets ``kicad-cli pcb export gerbers`` plot a scratch board that holds only such texts, with the
title block, the project's variables and the embedded fonts of the real one, and reads the plot with ``gerber_openings``.
Compared with pcbnew's own outline in ``tests/test_drawn_text.py``.

The plot shows this machine, today, so a text counts as certain only when nothing in it can differ elsewhere:

* each ``${...}`` is a value of the title block or the project file that holds no variable itself and that KiCad draws exactly
  like the value written out (a control on two spare layers of the same plot), and no ``@{...}`` stands in it;
* its TrueType face is installed here in the very style it asks for, by ``fc-match``, and KiCad reports no substitute. Without
  ``fc-match``, as on Windows, the installed fonts cannot be read, so no face is proven. An outline the file stores proves nothing: a machine without the face stores its substitute's;
* the plot shows something at its place.

Any other text is in ``unsure`` with its whole line across the page, when its number of lines is known although its length is not
(``_more_lines``). Else, and for a text box (it wraps), its area has no bound and it is in ``unmeasured``, as is a text whose place
cannot be read, or every text when KiCad cannot plot. A caller must treat the layer of an ``unmeasured`` text as unknown.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import footprint_silk, gerber_openings, kicad_cli, programs, raw_geometry, write_layer

LAYERS = ("F.SilkS", "B.SilkS", "F.Mask", "B.Mask")
KINDS = ("gr_text", "gr_text_box")
_KEPT = {"version", "generator", "generator_version", "general", "paper", "title_block", "layers", "setup"}
_VARIABLE = re.compile(r"\$\{([^{}]*)\}")
_SUBSTITUTED = re.compile(r"Font '(.*)' not found; substituting")
_NUMBERS = re.compile(r"@\{[0-9 .+*/()-]*\}")  # an expression whose value is one number
_PROOF = ("F.Paste", "B.Paste")  # the control: a variable on the first, its value written out on the second
_PROOF_STEP = 40.0  # mm between two controls
# names KiCad fills in itself, whatever the project says, always with one line
_ONE_LINE = {"CURRENT_DATE", "FILEPATH", "FILENAME", "PROJECTNAME", "VCSHASH", "VCSSHORTHASH", "VARIANT", "LAYER", "PAPER"}
_PLAIN_STYLES = {"book", "regular", "roman", "normal"}
_DEFAULT_SIZE = 1.5  # KiCad's own for a text that states none
_FAR = 10_000.0  # mm, beyond any page


@dataclass
class Drawn:
    areas: dict[str, Any] = field(default_factory=dict)  # layer -> what KiCad draws of the texts, each part filled to its hull
    unsure: list[dict] = field(default_factory=list)  # node, layer, geom (the text's line across the page), reason
    unmeasured: list[dict] = field(default_factory=list)  # node, reason


def content(node: Any) -> str:
    """The text as the file stores it; an old bare lock stands before it: ``(gr_text locked "TEXT" ...)``."""
    lead = node.children[:2]
    old = len(lead) == 2 and all(c.is_atom for c in lead) and str(lead[0].value) == "locked"
    return str(node.values[1 if old else 0])


def needs_plot(node: Any) -> bool:
    """Whether ``node`` is a board text whose drawn size does not follow from its characters and its size."""
    if node.name not in KINDS:
        return False
    if node.name == "gr_text_box":
        return True
    effects = node.find_child("effects")
    font = effects.find_child("font") if effects is not None else None
    layer = node.find_child("layer")
    return (
        any(mark in content(node) for mark in ("${", "@{", "%R", "%V"))  # the last two: an old form the readers fill in
        or not all(" " <= c <= "~" or c == "\n" for c in content(node))  # a tab, another line break, an accent: not in their tables
        or font is None or font.find_child("size") is None or font.find_child("thickness") is None or font.find_child("face") is not None
        or layer is not None and "knockout" in [str(v) for v in layer.values]
    )  # fmt: skip


def _known_values(root: Any, pcb: Path) -> dict[str, str]:
    """{variable: value} of the title block and the project file, as far as KiCad may take them from there."""
    block = root.find_child("title_block")

    def own(tag: str) -> str:
        node = block.find_child(tag) if block is not None else None
        return str(node.values[0]) if node is not None and node.values else ""

    found: dict[str, str] = {}
    project = pcb.with_suffix(".kicad_pro")
    if project.is_file():
        values = json.loads(project.read_text(encoding="utf-8")).get("text_variables") or {}
        if not all(isinstance(v, str) for v in values.values()):
            raise ValueError("the project file has a text variable that is no text")
        found = {name: value for name, value in values.items() if name not in _ONE_LINE}
    comments = {str(c.values[0]): str(c.values[1]) for c in (block.children if block is not None else ()) if not c.is_atom and c.name == "comment" and len(c.values) > 1}
    found |= {"TITLE": own("title"), "ISSUE_DATE": own("date"), "REVISION": own("rev"), "COMPANY": own("company")}
    found |= {f"COMMENT{k}": comments.get(str(k), "") for k in range(1, 10)}
    return found | {"FILENAME": pcb.name, "PROJECTNAME": pcb.stem}


def _open(text: str) -> bool:
    return "${" in text or "@{" in text


def _names(nodes: list[Any], known: dict[str, str]) -> list[str]:
    """The variables of ``nodes`` whose value is known and holds no variable itself: those worth a control."""
    names = dict.fromkeys(name for n in nodes for name in _VARIABLE.findall(content(n)))
    return [n for n in names if n in known and not _open(known[n])]


def _expand(text: str, known: dict[str, str], proven: set[str]) -> tuple[str, str]:
    """(the text KiCad draws, "") or ("", why its length is not certain)."""
    for name in _VARIABLE.findall(text):
        if name not in proven:
            return "", f"${{{name}}} is not proven to be a plain value of the title block or the project file, so its length is not certain"
    if _open(_VARIABLE.sub("", text)):
        return "", "it holds an expression, whose length is not certain"
    return _VARIABLE.sub(lambda m: known[m.group(1)], text), ""


def _more_lines(text: str, root: Any, known: dict[str, str], proven: set[str]) -> int:
    """How many line breaks the variables and expressions of ``text`` add at most; raises when that is not known."""
    rest = _NUMBERS.sub("", _VARIABLE.sub("", text))
    if _open(rest):
        raise ValueError("it holds an expression, so its number of lines is not known")
    more = 0
    for name in _VARIABLE.findall(text):
        if name in proven:
            more += known[name].count("\n")
        elif name not in _ONE_LINE:  # a field of a part, a name nobody defined, a value that holds a variable
            if not re.fullmatch(r"\w+(:[^:]+)?", name) or name.startswith(("DRC_", "ERC_")) or _breaks(root, known) or name in known and not _open(known[name]):
                raise ValueError(f"${{{name}}} may have more than one line")
    return more


def _breaks(root: Any, known: dict[str, str]) -> bool:
    """Whether any text a variable can stand for, on this board and in its project, holds a line break or an expression."""
    def texts(node: Any) -> Any:
        for child in node.children:
            if child.is_atom:
                yield str(child.value)
            elif child.name not in ("fp_text", "fp_text_box"):
                yield from texts(child)

    sources = [c for c in root.children if not c.is_atom and c.name in ("title_block", "property", "footprint", "variants")]
    return any("\n" in t or "@{" in t for t in (*known.values(), *(t for node in sources for t in texts(node))))


def _not_proven(node: Any) -> str:
    """Why the face of ``node`` is not proven to be installed in the style it asks for, by fontconfig, which KiCad asks too; "" when it is."""
    font = node.find_child("effects").find_child("font")
    face = str(font.find_child("face").values[0])

    def flag(name: str) -> bool:
        own = font.find_child(name)
        return own is not None and (not own.values or str(own.values[0]) == "yes") or name in [str(v) for v in font.values]

    bold, italic = flag("bold"), flag("italic")
    tool = programs.which("fc-match")
    if tool is None:
        return "the installed fonts cannot be read here (no fc-match)"
    pattern = re.sub(r"([\\\-:,])", r"\\\1", face) + (":bold" if bold else "") + (":italic" if italic else "")
    done = subprocess.run([tool, "-f", "%{family}|%{style}", pattern], capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False)
    family, _, style = done.stdout.partition("|")
    styles = {part.strip().lower() for part in style.split(",")}
    wanted = {"bold italic", "bold oblique"} if bold and italic else {"bold"} if bold else {"italic", "oblique"} if italic else _PLAIN_STYLES
    if done.returncode == 0 and face.lower() in [f.strip().lower() for f in family.split(",")] and styles & wanted:
        return ""
    return "it is not installed here in its style"


def _font(node: Any) -> tuple[float, float, float, str]:
    """(size, stroke, line spacing, face)."""
    effects = node.find_child("effects")
    font = effects.find_child("font") if effects is not None else None

    def number(tag: str, default: float) -> float:
        own = font.find_child(tag) if font is not None else None
        return max(raw_geometry.num(v, f"text {tag}") for v in own.values[:2]) if own is not None else default

    face = font.find_child("face") if font is not None else None
    size = number("size", _DEFAULT_SIZE)
    return size, number("thickness", size / 4), number("line_spacing", 1.0), str(face.values[0]) if face is not None else ""


def _place(node: Any) -> tuple[tuple[float, float], float, float]:
    """(a point of the text on the page, its angle, how far from the point its drawing can start)."""
    size = _font(node)[0]
    if node.name == "gr_text":
        x, y, angle = raw_geometry.at_of(node, "board text")
        return (x, y), angle, 3 * size + 2 * size * max(map(len, content(node).splitlines() or [""]))
    if node.find_child("start") is not None:
        pts = [footprint_silk._xy(node, "start"), footprint_silk._xy(node, "end")]
    else:
        pts = footprint_silk._points(node)[0]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    turned = node.find_child("angle")
    return (((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2), raw_geometry.num(turned.values[0], "angle") if turned is not None else 0.0,
            (max(xs) - min(xs) + max(ys) - min(ys)) / 2)


def _line(node: Any, more: int) -> Any:
    """The text's lines across the whole page, ``more`` than its own ones."""
    from shapely.geometry import Polygon

    at, angle, _ = _place(node)
    size, stroke, spacing, _ = _font(node)
    lines = 1 + content(node).count("\n") + more
    high = (1.91 + (lines - 1) * 1.7 * spacing) * size + stroke + size / 4  # silk_overlap's measured bound; the last is a knockout's rim
    return Polygon([raw_geometry.place(at, angle, p) for p in ((-_FAR, -high), (_FAR, -high), (_FAR, high), (-_FAR, high))])


def _filled(area: Any) -> Any:
    from shapely.ops import unary_union

    return unary_union([part.convex_hull for part in getattr(area, "geoms", [area])])


def _controls(names: list[str], known: dict[str, str]) -> list[Any]:
    """Each variable on one spare layer and its value written out at the same place on the other."""
    from kicad_tools.sexp import SExp

    def text(words: str, layer: str, k: int) -> Any:
        return SExp.list(
            "gr_text", write_layer.string(words), SExp.list("at", 0, _PROOF_STEP * k, 0), SExp.list("layer", write_layer.string(layer)),
            SExp.list("effects", SExp.list("font", SExp.list("size", 1, 1), SExp.list("thickness", 0.15))),
        )  # fmt: skip

    return [text(words, layer, k) for k, n in enumerate(names) for words, layer in zip((f"${{{n}}}", known[n]), _PROOF, strict=True) if words]


def _with_controls(layers: Any) -> Any:
    """The layer table with the two spare layers, which a designer can switch off; KiCad reads a row by its name, not its number."""
    from kicad_tools.sexp import SExp

    there = {str(row.values[0]) for row in layers.children if not row.is_atom and row.values}
    more = [write_layer.parse_string(f'({900 + k} "{name}" user)') for k, name in enumerate(_PROOF) if name not in there]
    return SExp.list("layers", *layers.children, *more)


def _plot(root: Any, pcb: Path, nodes: list[Any], layers: tuple[str, ...], known: dict[str, str]) -> tuple[dict[str, Any], set[str], set[str]]:
    """({layer: what KiCad draws of ``nodes`` alone}, the faces it replaced by another, the variables proven to be their value)."""
    from kicad_tools.sexp import SExp
    from shapely.geometry import box

    names = _names(nodes, known)[:50]  # KiCad's page ends at about 2100 mm
    wanted = (*layers, *(_PROOF if names else ()))
    with tempfile.TemporaryDirectory(prefix="boardproof-texts-") as tmp:
        board = Path(tmp) / "board" / pcb.name
        board.parent.mkdir()
        kept = [_with_controls(c) if c.name == "layers" and names else c for c in root.children if not c.is_atom and c.name in _KEPT]
        write_layer.save(SExp.list("kicad_pcb", *kept, *nodes, *_controls(names, known)), board)
        project = pcb.with_suffix(".kicad_pro")
        if project.is_file():
            shutil.copyfile(project, board.with_suffix(".kicad_pro"))
        messages: list[str] = []
        files = kicad_cli.export_gerber_layers(board, Path(tmp) / "plots", wanted, messages)
        plots = {layer: gerber_openings.parse(files[layer].read_text(encoding="utf-8")) for layer in wanted}
    proven = set()
    if names:
        differs = plots[_PROOF[0]].symmetric_difference(plots[_PROOF[1]])
        for k, name in enumerate(names):
            cell = box(-_FAR, _PROOF_STEP * (k - 0.5), _FAR, _PROOF_STEP * (k + 0.5))
            if differs.intersection(cell).area < 1e-6:
                proven.add(name)
    return {layer: _filled(plots[layer]) for layer in layers}, {m.group(1) for line in messages if (m := _SUBSTITUTED.search(line))}, proven


def measure(root: Any, pcb: str | Path, nodes: list[Any]) -> Drawn:
    """What KiCad draws of the board texts ``nodes`` of ``root`` (the tree of ``pcb``) on the silk and mask layers. Never raises:
    what cannot be told is in ``unsure`` or ``unmeasured``, with the reason."""
    from shapely.geometry import Point

    out, pcb = Drawn(), Path(pcb)
    if not nodes:
        return out
    layer_of = {id(n): str(n.find_child("layer").values[0]) for n in nodes}
    try:
        known = _known_values(root, pcb)
        areas, replaced, proven = _plot(root, pcb, nodes, tuple(dict.fromkeys(layer_of.values())), known)
    except Exception as exc:  # noqa: BLE001 - without KiCad's plot no text has a known area
        out.unmeasured = [{"node": n, "reason": f"KiCad's plot of it cannot be read: {exc}"} for n in nodes]
        return out
    out.areas = areas
    for node in nodes:
        layer = layer_of[id(node)]
        try:
            text, why = _expand(content(node), known, proven)
            at, _, reach = _place(node)
            face = _font(node)[3]
            if not why and face and (doubt := "KiCad draws a substitute for it here" if face in replaced else _not_proven(node)):
                why = f"its TrueType face is {face!r} and {doubt}, so its length is not certain"
            if not why and text.strip() and (areas[layer].is_empty or areas[layer].distance(Point(at)) > reach):
                why = "KiCad's plot shows nothing at its place"
            if not why:
                continue
            if node.name == "gr_text_box":
                raise ValueError(f"{why}, and a text box wraps it")
            line = _line(node, _more_lines(content(node), root, known, proven))
            out.unsure.append({"node": node, "layer": layer, "geom": line, "reason": f"board text {content(node)[:40]!r}: {why}"})
        except Exception as exc:  # noqa: BLE001 - a text that cannot be read has no known area
            out.unmeasured.append({"node": node, "reason": f"board text {content(node)[:40]!r}: {exc}" if node.values else str(exc)})
    return out
