"""Boards with footprints on both sides, for the side rules of the collision report (issue 559).

``fp`` describes one footprint in the stored frame (a back-side footprint's items are already on the
back layers, as KiCad stores them); ``board`` writes them through the write layer; ``drc_pairs`` asks
kicad-cli which courtyard findings it reports, every courtyard rule switched on."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import kicad_cli, write_layer
from tests._project import give_project

COURTYARD_RULES = ("courtyards_overlap", "pth_inside_courtyard", "npth_inside_courtyard")

Box = tuple[float, float, float, float]


def smd(x: float, y: float, w: float = 1.0, h: float = 1.0, side: str = "F") -> str:
    return f'(pad "1" smd rect (at {x} {y}) (size {w} {h}) (layers "{side}.Cu" "{side}.Mask"))'


def pth(x: float, y: float, size: float = 1.6, drill: float = 0.8) -> str:
    return f'(pad "1" thru_hole circle (at {x} {y}) (size {size} {size}) (drill {drill}) (layers "*.Cu" "*.Mask"))'


def npth(x: float, y: float, drill: float = 1.0) -> str:
    return f'(pad "" np_thru_hole circle (at {x} {y}) (size {drill} {drill}) (drill {drill}) (layers "*.Cu" "*.Mask"))'


def courtyard(side: str, box: Box) -> str:
    return (f'(fp_rect (start {box[0]} {box[1]}) (end {box[2]} {box[3]}) (stroke (width 0.05) (type solid)) (fill no) '
            f'(layer "{side}.CrtYd"))')


def fp(ref: str, side: str, x: float, y: float, *items: str, layer: str | None = None, angle: float = 0) -> str:
    mounted = f'(layer "{layer or side + ".Cu"}")' if layer != "" else ""
    return (f'(footprint "Test:{ref}" {mounted} (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "{side}.SilkS") (effects (font (size 1 1) (thickness 0.15)))) '
            f'(property "Value" "v" (at 0 0 0) (layer "{side}.Fab") (effects (font (size 1 1) (thickness 0.15)))) '
            f'(attr smd) {" ".join(items)})')


def board(path: Path, *footprints: str) -> str:
    from kicad_tools.schema import PCB

    write_layer.save_pcb(PCB.create(width=100.0, height=100.0), path)
    root = write_layer.load(path)
    # the outline runs from the page's (0, 0), so that every footprint of these tests stands on the board (issue 862)
    root.children = [c for c in root.children if c.is_atom or c.name != "gr_line"]
    root.children.append(write_layer.parse_string(
        '(gr_rect (start 0 0) (end 200 200) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") '
        '(uuid "0a000000-0000-4000-8000-0000000000ed"))'))
    for text in footprints:
        root.children.append(write_layer.parse_string(text))
    write_layer.save(root, path)
    give_project(path)
    return str(path)


def drc_pairs(path: str) -> dict[str, set[tuple[str, ...]]]:
    """{rule: {(reference, reference)}} of kicad-cli's courtyard findings on ``path``."""
    write_layer.save_project({"board": {"design_settings": {"rule_severities": dict.fromkeys(COURTYARD_RULES, "error")}}},
                             Path(path).with_suffix(".kicad_pro"))
    kicad_cli.ensure_kicad_cli_on_path()
    found: dict[str, set[tuple[str, ...]]] = {}
    for violation in kicad_cli.run_drc(path)["violations"]:
        if violation["type"] in COURTYARD_RULES:
            found.setdefault(violation["type"], set()).add(tuple(sorted(_reference(i) for i in violation["items"])))
    return found


def _reference(item: dict[str, Any]) -> str:
    """"Footprint R1" or "PTH pad 1 [<no net>] of R1": the last word that is a reference."""
    return item["description"].split(" of ")[-1].split()[-1]
