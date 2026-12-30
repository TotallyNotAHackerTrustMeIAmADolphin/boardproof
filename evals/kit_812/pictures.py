"""The pictures of one board: python pictures.py <project folder> <out folder>

A scratch copy without pours (teardrops stay), each copper side plotted by `kicad-cli` in KiCad's default
colours with the part outlines in pale grey, the whole board and two close-ups chosen before any run, at one scale for every board. The PNGs
are written by shot.js (Chromium).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from boardproof import write_layer

import check

KIT = Path(__file__).resolve().parent
SIDES = {"front": "F.Cu", "back": "B.Cu"}
# the part outlines (courtyards, no text), under the copper, so that one sees why a track goes round something
EDGE, DARK = "#D0D2CD", "#404040"  # the outline, KiCad's own colour is hardly seen on white
OUTLINES, THEIR_COLOURS, PALE = "F.CrtYd,B.CrtYd", ("#FF26E2", "#26E9FF"), "#ABABAB"
ORIGIN = (73.66, 40.64)  # the top left of the outline: what the plot's own (0, 0) is
PLACES = {"close1": (76.0, 101.0, 56.0, 34.0), "close2": (112.0, 45.0, 56.0, 62.0)}  # x, y, width, height on the board
PX_PER_MM = {"whole": 10, "close1": 22, "close2": 18}


def cropped(svg: str, box: tuple | None, scale: float) -> tuple[str, int, int]:
    """The plot with another view box, sized in pixels."""
    head = re.search(r'width="([\d.]+)mm" height="([\d.]+)mm" viewBox="([^"]+)"', svg)
    width, height = float(head[1]), float(head[2])
    x, y = 0.0, 0.0
    if box is not None:
        x, y, width, height = box[0] - ORIGIN[0], box[1] - ORIGIN[1], box[2], box[3]
    size = round(width * scale), round(height * scale)
    return svg[:head.start()] + f'width="{size[0]}" height="{size[1]}" viewBox="{x} {y} {width} {height}"' + svg[head.end():], *size


def render(project: Path, out: Path) -> list[str]:
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "board"
        shutil.copytree(project, copy)
        board = copy / check.BOARD
        root = write_layer.load(board)
        root.children = [c for c in root.children if c.name != "zone" or check.is_teardrop(c)]
        write_layer.save(root, board)
        jobs, names = [], []
        for side, layer in SIDES.items():
            svg = Path(tmp) / f"{side}.svg"
            subprocess.run(["kicad-cli", "pcb", "export", "svg", "--mode-single", "--layers", f"{OUTLINES},{layer},Edge.Cuts",
                            "--exclude-drawing-sheet", "--page-size-mode", "2", "-o", str(svg), str(board)],
                           check=True, capture_output=True, timeout=300)
            text = svg.read_text(encoding="utf-8")
            # a courtyard line is 0.05 mm, too thin to be seen at this scale
            text = re.sub(rf"stroke:({'|'.join(THEIR_COLOURS)}); stroke-width:[\d.]+", f"stroke:{PALE}; stroke-width:0.1800", text)
            text = text.replace(EDGE, DARK)
            for colour in THEIR_COLOURS:
                text = text.replace(colour, PALE)
            for place in ("whole", *PLACES):
                sized, width, height = cropped(text, PLACES.get(place), PX_PER_MM[place])
                page = Path(tmp) / f"{place}-{side}.svg"
                page.write_text(sized, encoding="utf-8")
                names.append(f"{place}-{side}.png")
                jobs.append({"svg": str(page), "png": str(out / names[-1]), "width": width, "height": height})
        listed = Path(tmp) / "jobs.json"
        listed.write_text(json.dumps(jobs), encoding="utf-8")
        subprocess.run(["node", str(KIT / "shot.js"), str(listed)], check=True, capture_output=True, timeout=300)
    return names


if __name__ == "__main__":
    print(render(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()))
