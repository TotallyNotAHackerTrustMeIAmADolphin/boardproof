"""Copper drawings and texts, taken from KiCad's own plot (issue 477).

No token reader per kind: a scratch board holding only the drawings is plotted by kicad-cli
(``gerber_openings.read_openings``), one board per net of the drawings, and the plot of the whole board must
equal the drawings and the rest together.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

import shapely
from kicad_tools.sexp import SExp

from boardproof import gerber_openings, write_layer

from .eurocircuits_narrow import merge

COPPER_LAYERS = ("F.Cu", "B.Cu")
PLOT_TOL_MM = 0.01  # the plots may differ by a strip narrower than this
_BOARD_SETTINGS = frozenset(("version", "generator", "generator_version", "general", "paper", "title_block",
                             "layers", "setup", "net", "property"))
_FOOTPRINT_PLACE = frozenset(("layer", "uuid", "at", "attr", "property"))


def _tree(root: Any, keep_top: Any, keep_inner: Any) -> Any:
    """``root`` with the top-level nodes ``keep_top`` takes and, in each footprint, the children ``keep_inner`` takes."""
    children = []
    for c in root.children:
        if not c.is_atom and c.name == "footprint":
            children.append(SExp(name="footprint", children=[g for g in c.children if g.is_atom or keep_inner(g)]))
        elif c.is_atom or keep_top(c):
            children.append(c)
    return SExp(name=root.name, children=children)


def plot(path: Path, root: Any, drawings: list[tuple[Any, str]]) -> tuple[dict, list[str]]:
    """({layer: [(net, geometry)]}, problems) for the copper ``drawings`` (node, net) of the board at ``path``."""
    drawn = {id(node) for node, _ in drawings}
    out: dict[str, list] = {layer: [] for layer in COPPER_LAYERS}
    with tempfile.TemporaryDirectory(prefix="boardproof-drawings-") as scratch:

        def read(name: str, tree: Any) -> dict:
            board = Path(scratch) / name / path.name
            board.parent.mkdir()
            write_layer.save(tree, board)
            if path.with_suffix(".kicad_pro").is_file():  # a text can show a variable of the project
                shutil.copyfile(path.with_suffix(".kicad_pro"), board.with_suffix(".kicad_pro"))
            return gerber_openings.read_openings(board, COPPER_LAYERS)

        for number, net in enumerate(sorted({net for _, net in drawings})):
            mine = {id(node) for node, own in drawings if own == net}
            alone = _tree(
                root,
                lambda c, mine=mine: id(c) in mine or c.name in _BOARD_SETTINGS,
                # a footprint's fields off the copper stay: a text may name one
                lambda g, mine=mine: id(g) in mine or (g.name in _FOOTPRINT_PLACE and id(g) not in drawn),
            )
            for layer, area in read(f"drawings{number}", alone).items():
                out[layer].append((net, area))
        rest = read("rest", _tree(root, lambda c: id(c) not in drawn, lambda g: id(g) not in drawn))
        whole = gerber_openings.read_openings(path, COPPER_LAYERS)
    problems = []
    for layer in COPPER_LAYERS:
        parts = merge([rest[layer], *(area for _, area in out[layer])])
        for area in (shapely.difference(whole[layer], parts), shapely.difference(parts, whole[layer])):
            for piece in shapely.get_parts(area):
                if piece.geom_type == "Polygon" and not piece.buffer(-PLOT_TOL_MM / 2).is_empty:
                    x0, y0, x1, y1 = piece.bounds
                    problems.append(f"drawings: on {layer} at ({(x0 + x1) / 2:.3f}, {(y0 + y1) / 2:.3f}) the plot of the "
                                    "whole board and the plots of its parts differ")
    return out, problems
