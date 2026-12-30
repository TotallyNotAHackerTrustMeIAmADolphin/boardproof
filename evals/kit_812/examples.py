"""The test of the kit's check: python examples.py <new scratch folder>

Builds the given board, then makes one changed copy per hard condition through the write layer and expects
check.py to name exactly that condition; the given board and a mere KiCad save of it hold every condition.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import write_layer

import build
import check


def footprint(root, ref: str):
    return check.footprints(root)[ref]


def shift(ref: str, dx: float):
    def change(root):
        at = footprint(root, ref).find("at")
        write_layer.set_number(at, 0, round(float(at.values[0]) + dx, 6))
    return change


def add(line: str):
    return lambda root: root.children.append(parse_string(line))


def drop(name: str, net: str | None = None):
    def change(root):
        gone = next(c for c in root.children if c.name == name and (net is None or str(c.find("net").values[-1]) == net))
        root.children.remove(gone)
    return change


def thinner(root):
    node = next(c for c in root.children if c.name == "segment" and str(c.find("net").values[-1]) == "VCC")
    write_layer.set_number(node.find("width"), 0, 0.5)


def renet(root):
    pad = footprint(root, "R1").find("pad")
    write_layer.set_string(pad.find("net"), 0, "GND")


def outline(root):
    line = next(c for c in root.children if c.name == "gr_line" and "Edge.Cuts" in check.layers_of(c))
    write_layer.set_number(line.find("start"), 0, float(line.find("start").values[0]) + 1)


GRAPHIC = ('(gr_line (start 90 45) (end 100 45) (stroke (width 0.5) (type solid)) (layer "F.Cu") '
           '(uuid "11111111-1111-4111-8111-111111111111"))')

CASES = {  # name: (change, the conditions that must be named, one that may be named too)
    "given": (None, set(), set()),
    "small move": (shift("R7", 0.2), set(), {"DRC"}),
    "large move": (shift("R7", 8.0), {"parts"}, {"DRC"}),
    "connector moved": (shift("P101", 0.5), {"parts"}, {"DRC"}),
    "track removed": (drop("segment", "VCC"), {"DRC"}, set()),
    "narrower": (thinner, {"track width"}, set()),
    "net changed": (renet, {"nets"}, {"DRC", "parts"}),
    "outline": (outline, {"outline"}, {"DRC"}),
    "pour removed": (drop("zone"), {"pours"}, {"DRC"}),
    "drawn copper": (add(GRAPHIC), {"other copper"}, {"DRC"}),
}


def main(folder: Path) -> int:
    build.build(folder / "given")
    failed = []
    for name, (change, must, may) in CASES.items():
        final = folder / name.replace(" ", "_") / "final"
        shutil.copytree(folder / "given", final)
        if change is not None:
            root = write_layer.load(final / check.BOARD)
            change(root)
            write_layer.save(root, final / check.BOARD)
        got = {reason.split(":")[0] for reason in check.check(folder / "given", final)["broken"]}
        if not (must <= got <= must | may):
            failed.append(f"{name}: expected {sorted(must)}, got {sorted(got)}")
    saved = folder / "saved" / "final"
    shutil.copytree(folder / "given", saved)
    subprocess.run(["kicad-cli", "pcb", "upgrade", "--force", str(saved / check.BOARD)], check=True, capture_output=True)
    if check.check(folder / "given", saved)["broken"]:
        failed.append("a KiCad save broke a condition")
    (saved / check.BOARD).unlink()
    if not check.check(folder / "given", saved)["broken"]:
        failed.append("a missing board held every condition")
    print("\n".join(failed) or f"all {len(CASES) + 2} expectations hold")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve()))
