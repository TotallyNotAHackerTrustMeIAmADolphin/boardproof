"""Build the board every run of issue 812 gets: python build.py <folder>

KiCad's installed demo `pic_programmer` (CC BY-SA 4.0, read from the installation, never committed), its
tracks and vias removed, then the tracks of `routes.txt` added (made once by make_routes.py with
Freerouting, so that every run gets the same board), its copper texts moved to Dwgs.User (the router does
not see them), and the pour refilled by KiCad. Writes go through Boardproof's write layer and kicad-cli.
The build fails unless the result has no DRC error and nothing unconnected.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import write_layer

KIT = Path(__file__).resolve().parent
DEMO = Path("/usr/share/kicad/demos/pic_programmer")
BOARD = "pic_programmer.kicad_pcb"
TRACKS = ("segment", "arc", "via")


def layer_of(node) -> str:
    layer = node.find("layer")
    return str(layer.values[0]) if layer is not None else ""


def unrouted(folder: Path):
    """A copy of the demo in `folder`, and its parsed board without tracks, vias and copper texts."""
    shutil.copytree(DEMO, folder)
    root = write_layer.load(folder / BOARD)
    root.children = [c for c in root.children if c.name not in TRACKS]
    for node in root.children:
        if node.name == "gr_text" and layer_of(node).endswith(".Cu"):
            write_layer.set_string(node.find("layer"), 0, "Dwgs.User")
    return root


def findings(board: Path, out: Path) -> dict:
    """kicad-cli's DRC of `board` with refilled zones: the errors and the unconnected items."""
    subprocess.run(["kicad-cli", "pcb", "drc", "--severity-error", "--refill-zones", "--save-board",
                    "--format", "json", "-o", str(out), str(board)], check=True, capture_output=True, timeout=300)
    report = json.loads(out.read_text(encoding="utf-8"))
    return {key: report[key] for key in ("violations", "unconnected_items")}


def build(folder: Path) -> None:
    root = unrouted(folder)
    for line in (KIT / "routes.txt").read_text(encoding="utf-8").splitlines():
        root.children.append(parse_string(line))
    write_layer.save(root, folder / BOARD)
    with tempfile.TemporaryDirectory() as tmp:
        got = findings(folder / BOARD, Path(tmp) / "drc.json")
    if got["violations"] or got["unconnected_items"]:
        sys.exit(f"kit: the built board is not clean: {len(got['violations'])} errors, "
                 f"{len(got['unconnected_items'])} unconnected")
    for extra in folder.glob("*.kicad_prl"):
        extra.unlink()


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
