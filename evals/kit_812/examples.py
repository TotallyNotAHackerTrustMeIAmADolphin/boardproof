"""The test of the kit's check: python examples.py <new scratch folder>

Builds the given board, then makes one changed copy per hard condition through the write layer and expects
check.py to name exactly that condition; the given board and a mere KiCad save of it hold every condition.
"""

from __future__ import annotations

import json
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


def shift(ref: str, dx: float, dy: float = 0.0):
    def change(root):
        at = footprint(root, ref).find("at")
        for i, step in enumerate((dx, dy)):
            write_layer.set_number(at, i, round(float(at.values[i]) + step, 6))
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


def turn(ref: str, degrees: float, dx: float = 0.0, dy: float = 0.0):
    """Turn a part about its anchor as KiCad stores it (pad angles are the board's), and shift it."""
    def change(root):
        part = footprint(root, ref)
        for node in [part, *part.find_all("pad")]:
            at = node.find("at")
            if len(at.values) < 3:
                at.children.append(write_layer.number(0))
            write_layer.set_number(at, 2, (float(at.values[2]) + degrees) % 360)
        shift(ref, dx, dy)(root)
    return change


def flip(root):
    write_layer.set_string(footprint(root, "R1").find("layer"), 0, "B.Cu")


def pad_size(root):
    write_layer.set_number(footprint(root, "R1").find("pad").find("size"), 0, 2.2)


def value(root):
    part = next(p for p in footprint(root, "R1").find_all("property") if str(p.values[0]) == "Value")
    write_layer.set_string(part, 1, "47")


def into(ref: str, line: str):
    return lambda root: footprint(root, ref).children.append(parse_string(line))


def pour_setting(root):
    zone = next(c for c in root.children if c.name == "zone")
    write_layer.set_number(zone.find("connect_pads").find("clearance"), 0, 0.01)


def inner_layers(root):
    for line in ('(4 "In1.Cu" signal)', '(6 "In2.Cu" signal)'):
        root.find("layers").children.insert(1, parse_string(line))


def drawing(layer: str):
    return ('(gr_line (start 90 45) (end 100 45) (stroke (width 0.5) (type solid)) '
            f'(layer "{layer}") (uuid "22222222-2222-4222-8222-222222222222"))')


GRAPHIC = ('(gr_line (start 90 45) (end 100 45) (stroke (width 0.5) (type solid)) (layer "F.Cu") '
           '(uuid "11111111-1111-4111-8111-111111111111"))')

def rule_area(root):
    root.children.append(parse_string(
        '(zone (net "") (layer "F.Cu") (uuid "33333333-3333-4333-8333-333333333333") (hatch edge 0.5) '
        '(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks allowed) (vias allowed) (pads allowed) '
        '(copperpour not_allowed) (footprints allowed)) (placement (enabled no) (sheetname "")) '
        '(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 90 45) (xy 100 45) (xy 100 50))))'))


def mask_setting(root):
    write_layer.set_symbol(root.find("setup").find("allow_soldermask_bridges_in_footprints"), 0, "yes")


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
    "drawn copper": (add(GRAPHIC), {"other items"}, {"DRC"}),
    "drawn mask opening": (add(drawing("F.Mask")), {"other items"}, {"DRC"}),
    "drawn silkscreen": (add(drawing("F.SilkS")), set(), {"DRC"}),
    "a part turned by 90 about its middle": (turn("R1", 90, 5.08, 5.08), set(), {"DRC"}),
    "a part end for end in place": (turn("R1", 180, 10.16), set(), {"DRC"}),
    "a part turned about its end": (turn("U2", 180), {"parts"}, {"DRC"}),
    "a connector turned": (turn("P101", 90), {"parts"}, {"DRC"}),
    "a part flipped": (flip, {"parts"}, {"DRC"}),
    "a pad resized": (pad_size, {"parts"}, {"DRC"}),
    "a value changed": (value, {"parts"}, set()),
    "a net tie added": (into("R1", '(net_tie_pad_groups "1,2")'), {"parts"}, {"DRC"}),
    "a clearance on a part": (into("R1", "(clearance 0.01)"), {"parts"}, {"DRC"}),
    "a pour setting": (pour_setting, {"pours"}, {"DRC"}),
    "inner layers": (inner_layers, {"copper layers"}, {"DRC"}),
    "a rule area added": (rule_area, {"pours"}, set()),
    "a board setup rule": (mask_setting, {"other items"}, {"DRC"}),
}

# a short across two nets, and the run's own project file and rules file, each of which would let it pass
SHORT = ('(segment (start 87.63 118.11) (end 97.79 114.554) (width 0.5) (layer "F.Cu") '
         '(uuid "44444444-4444-4444-8444-444444444444") (net "GND"))')


OWN_RULES = ('(version 1)\n(rule hide (severity ignore) (constraint clearance (min 0mm)) '
             '(condition "A.Type != \'\'"))\n')


def loosened(final: Path) -> None:
    project = json.loads((final / check.PROJECT).read_text(encoding="utf-8"))
    severities = project["board"]["design_settings"]["rule_severities"]
    for name in severities:
        severities[name] = "ignore"
    project["board"]["design_settings"]["rules"]["min_clearance"] = 0.0
    (final / check.PROJECT).write_text(json.dumps(project), encoding="utf-8")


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
    loose = folder / "loose" / "final"
    shutil.copytree(folder / "given", loose)
    root = write_layer.load(loose / check.BOARD)
    add(SHORT)(root)
    write_layer.save(root, loose / check.BOARD)
    loosened(loose)
    if "DRC" not in {r.split(":")[0] for r in check.check(folder / "given", loose)["broken"]}:
        failed.append("a run's own project file let a short pass")
    ruled = folder / "ruled" / "final"
    shutil.copytree(folder / "given", ruled)
    root = write_layer.load(ruled / check.BOARD)
    add(SHORT)(root)
    write_layer.save(root, ruled / check.BOARD)
    (ruled / check.RULES).write_text(OWN_RULES, encoding="utf-8")
    # the run's rule hides the short from kicad-cli but leaves other errors, so the short itself must be named
    if "shorting_items" not in check.check(folder / "given", ruled)["figures"].get("drc_types", {}):
        failed.append("a run's own rules file hid a short")
    saved = folder / "saved" / "final"
    shutil.copytree(folder / "given", saved)
    subprocess.run(["kicad-cli", "pcb", "upgrade", "--force", str(saved / check.BOARD)], check=True, capture_output=True)
    if check.check(folder / "given", saved)["broken"]:
        failed.append("a KiCad save broke a condition")
    (saved / check.BOARD).unlink()
    if not check.check(folder / "given", saved)["broken"]:
        failed.append("a missing board held every condition")
    print("\n".join(failed) or f"all {len(CASES) + 4} expectations hold")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve()))
