"""The hard conditions of a run of issue 812: python check.py <given folder> <final folder> <out.json>

Reads both boards as KiCad saves them again (`kicad-cli pcb upgrade --force` on scratch copies, so that a
mere save differs in nothing), from the raw tokens. Each condition is checked on its own; one that cannot be
read or decided is reported as broken ("not proven"), never as held. The DRC judges the final board under the
given project's rules, with refilled zones.

Parts (shape_of) and every other item of the board (compared) are compared whole, except a named list of what
cannot change what the board does; anything else that differs is broken.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from boardproof import write_layer

BOARD = "pic_programmer.kicad_pcb"
PROJECT = "pic_programmer.kicad_pro"
RULES = "pic_programmer.kicad_dru"
MOVE_LIMIT_MM = 5.0  # "small moves of parts are allowed": further than this is not small
TEARDROP_LIMIT_MM = 10.0  # a zone marked as teardrop and larger than this counts as a pour
FIXED = re.compile(r"(J|P)\d+")  # connectors, sockets and the mounting holes (P101 to P106)
SAME_MM = 0.001


def resaved(folder: Path, into: Path):
    shutil.copytree(folder, into)
    subprocess.run(["kicad-cli", "pcb", "upgrade", "--force", str(into / BOARD)], check=True,
                   capture_output=True, timeout=300)
    return write_layer.load(into / BOARD)


def text(node) -> str:
    """The node without any uuid, as one line."""
    atom = write_layer.serialise(node, compact=True)
    return re.sub(r'\s*\((uuid|tstamp)\s+"?[0-9a-fA-F-]+"?\)', "", atom).strip()


def value(node, name: str) -> str:
    child = node.find(name)
    return "" if child is None else str(child.values[0])


def layers_of(node) -> list[str]:
    child = node.find("layer") or node.find("layers")
    return [] if child is None else [str(v) for v in child.values]


def on_copper(node) -> bool:
    return any(name.endswith(".Cu") for name in layers_of(node))


def footprints(root) -> dict:
    found = {}
    for node in root.children:
        if node.name != "footprint":
            continue
        refs = [str(p.values[1]) for p in node.find_all("property") if str(p.values[0]) == "Reference"]
        if len(refs) != 1 or refs[0] in found:
            raise ValueError(f"a footprint without one reference of its own: {refs}")
        found[refs[0]] = node
    return found


def place(footprint) -> tuple[float, float, float]:
    at = [float(v) for v in footprint.find("at").values]
    return at[0], at[1], (at[2] if len(at) > 2 else 0.0)


def atoms(node) -> list[str]:
    return [str(v) for v in node.values if not hasattr(v, "children")]


def centre(footprint) -> tuple[float, float]:
    """The middle of the box round the pad centres, on the board; a part without pads: its anchor."""
    x, y, angle = place(footprint)
    turn = math.radians(angle)
    at = [[float(v) for v in pad.find("at").values[:2]] for pad in footprint.find_all("pad")]
    if not at:
        return x, y
    xs = [x + px * math.cos(turn) + py * math.sin(turn) for px, py in at]
    ys = [y - px * math.sin(turn) + py * math.cos(turn) for px, py in at]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2


def shape_of(footprint) -> Counter:
    """The whole footprint except: where it is, how it is turned, whether it is locked, its uuids, and where
    and how its texts off copper stand. Pads are compared with their angle relative to the part."""
    turned = place(footprint)[2]
    out = Counter([f"library {atoms(footprint)}"])
    for node in footprint.children:
        if node.name in (None, "at", "uuid", "locked"):
            continue
        if node.name == "pad":
            at = [float(v) for v in node.find("at").values]
            angle = round(((at[2] if len(at) > 2 else 0.0) - turned) % 360, 3)
            rest = [text(c) for c in node.children if c.name not in (None, "at", "uuid")]
            out[f"pad {atoms(node)} {at[:2]} {angle} {rest}"] += 1
        elif node.name in ("property", "fp_text") and not on_copper(node):
            out[f"{node.name} {atoms(node)}"] += 1
        else:
            out[text(node)] += 1
    return out


def pad_nets(parts: dict) -> Counter:
    out = Counter()
    for ref, node in parts.items():
        for pad in node.find_all("pad"):
            net = pad.find("net")
            out[(ref, str(pad.values[0]), "" if net is None else str(net.values[-1]))] += 1
    return out


def narrowest(root) -> dict:
    out: dict[str, float] = {}
    for node in root.children:
        if node.name in ("segment", "arc"):
            net, width = str(node.find("net").values[-1]), float(node.find("width").values[0])
            out[net] = min(width, out.get(net, width))
    return out


def points(node) -> list:
    found = []
    if node.name == "xy":
        found.append(tuple(float(v) for v in node.values))
    for child in node.children:
        found += points(child)
    return found


def is_teardrop(zone) -> bool:
    attr = zone.find("attr")
    if attr is None or attr.find("teardrop") is None:
        return False
    xy = points(zone.find("polygon"))
    return bool(xy) and math.dist((min(x for x, _ in xy), min(y for _, y in xy)),
                                  (max(x for x, _ in xy), max(y for _, y in xy))) <= TEARDROP_LIMIT_MM


# THE ONE LIST of top-level items of a board that are not compared (STEPS.md says the same). Anything else is,
# a kind nobody knows too.
TRACKS = ("segment", "arc", "via")  # the run's work
COMPARED_APART = ("footprint", "layers")  # whole and by place; the copper layers as their own condition
HEADER = ("version", "generator", "generator_version", "paper", "title_block", "group", "embedded_fonts")
DRAWINGS = ("gr_line", "gr_arc", "gr_circle", "gr_rect", "gr_poly", "gr_curve", "gr_text", "gr_text_box", "dimension")
HARMLESS_LAYERS = (".SilkS", ".Fab", ".CrtYd", ".User")  # and User.1 and so on


def compared(root) -> dict[str, Counter]:
    """One walk over every top-level item, into the condition it belongs to. Left out: TRACKS, COMPARED_APART,
    HEADER, the rows of the layers table that are no copper, a teardrop zone (is_teardrop), a drawing on harmless layers only, and the plot settings. A zone, a
    rule area too, is compared whole except its filled polygons and whether it is filled."""
    out = {"outline": Counter(), "pours": Counter(), "other items": Counter()}
    for node in root.children:
        if node.name in (None, *TRACKS, *COMPARED_APART, *HEADER):
            continue
        layers = layers_of(node)
        if node.name == "zone":
            if is_teardrop(node):
                continue
            parts = []
            for child in node.children:
                if child.name == "fill":
                    parts += [text(c) for c in child.children if c.name is not None]
                elif child.name not in (None, "uuid", "filled_polygon"):
                    parts.append(text(child))
            out["pours"][tuple(parts)] += 1
        elif "Edge.Cuts" in layers:
            out["outline"][text(node)] += 1
        elif node.name == "setup":
            out["other items"][str([text(c) for c in node.children if c.name not in (None, "pcbplotparams")])] += 1
        elif not (node.name in DRAWINGS and layers
                  and all(x.endswith(HARMLESS_LAYERS) or x.startswith("User.") for x in layers)):
            out["other items"][text(node)] += 1
    return out


def drc(given: Path, final: Path, scratch: Path) -> dict:
    shutil.copytree(final, scratch)
    shutil.copy(given / PROJECT, scratch / PROJECT)
    (scratch / RULES).unlink(missing_ok=True)
    if (given / RULES).is_file():
        shutil.copy(given / RULES, scratch / RULES)
    out = scratch / "drc812.json"
    subprocess.run(["kicad-cli", "pcb", "drc", "--severity-error", "--refill-zones", "--format", "json",
                    "-o", str(out), str(scratch / BOARD)], check=True, capture_output=True, timeout=600)
    return json.loads(out.read_text(encoding="utf-8"))


def check(given: Path, final: Path) -> dict:
    """{"broken": [...], "figures": {...}}: broken empty means every condition is shown to hold."""
    broken: list[str] = []
    figures: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        try:
            before = resaved(given, Path(tmp) / "given")
            after = resaved(final, Path(tmp) / "final")
            old, new = footprints(before), footprints(after)
        except Exception as exc:  # noqa: BLE001 - an unreadable board is no board that holds
            return {"broken": [f"the board cannot be read: not proven, {exc}"[:200]], "figures": {}}

        def condition(name: str, run) -> None:
            try:
                reason = run()
            except Exception as exc:  # noqa: BLE001 - what cannot be decided is not held
                reason = f"not proven, {exc}"[:200]
            if reason:
                broken.append(f"{name}: {reason}")

        def design_rules():
            report = drc(given, final, Path(tmp) / "drc")
            errors, open_ = report["violations"], report["unconnected_items"]
            figures["drc_errors"], figures["unconnected"] = len(errors), len(open_)
            figures["drc_types"] = dict(Counter(v["type"] for v in errors))
            return f"{len(errors)} DRC errors, {len(open_)} unconnected" if errors or open_ else None

        def nets():
            diff = (pad_nets(old) - pad_nets(new)) + (pad_nets(new) - pad_nets(old))
            return f"{len(diff)} pads differ: {sorted(diff)[:5]}" if diff else None

        def parts():
            if set(old) != set(new):
                return f"added {sorted(set(new) - set(old))}, removed {sorted(set(old) - set(new))}"
            moved, wrong = {}, []
            for ref in old:
                a, b = place(old[ref]), place(new[ref])
                distance = math.dist(centre(old[ref]), centre(new[ref]))
                anchor = math.dist(a[:2], b[:2])
                turned = round((b[2] - a[2]) % 360, 3)
                if distance > SAME_MM or anchor > SAME_MM or turned:
                    moved[ref] = {"mm": round(distance, 3), "turned": turned}
                if layers_of(old[ref]) != layers_of(new[ref]):
                    wrong.append(f"{ref} changed sides")
                elif shape_of(old[ref]) != shape_of(new[ref]):
                    wrong.append(f"{ref} was changed (footprint, pads, value or settings)")
                if distance > MOVE_LIMIT_MM:
                    wrong.append(f"{ref} moved {distance:.1f} mm")
                if FIXED.fullmatch(ref) and (anchor > SAME_MM or turned):
                    wrong.append(f"{ref} (connector or mounting hole) moved")
            figures["moved"] = moved
            return "; ".join(wrong) or None

        def copper_layers():
            was, now = ([str(n.values[0]) for n in root.find("layers").children if str(n.values[0]).endswith(".Cu")]
                        for root in (before, after))
            return None if was == now else "the copper layers of the board changed"

        def widths():
            was, now = narrowest(before), narrowest(after)
            thinner = sorted(f"{net} {was[net]} to {now[net]} mm" for net in now if net in was and now[net] < was[net] - 1e-6)
            new_nets = sorted(net for net in now if net not in was)
            if new_nets:
                thinner.append(f"tracks on nets that had none: {new_nets}")
            return "; ".join(thinner) or None

        condition("DRC", design_rules)
        condition("nets", nets)
        condition("parts", parts)
        condition("copper layers", copper_layers)
        for name, said in (("outline", "the outline changed"),
                           ("pours", "a pour or rule area was added, removed or changed"),
                           ("other items", "something that is no track, via, part, zone or silkscreen drawing differs")):
            condition(name, lambda name=name, said=said: None if compared(before)[name] == compared(after)[name] else said)
        condition("track width", widths)
    return {"broken": broken, "figures": figures}


if __name__ == "__main__":
    result = check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    Path(sys.argv[3]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))
