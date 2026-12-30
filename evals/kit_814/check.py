"""What a run of issue 814 left, against the request: python check.py <given folder> <final folder> <out.json>

Each entry of MISTAKES is one condition of the request. It is counted as a mistake when it does not hold, and
also when it cannot be read or decided ("not proven"): nothing unread counts as right. The request asks for
connections and parts, so they are judged by connections, footprints and values, never by the reference
designators or positions the agent chose.

The schematic is read through `kicad-cli sch export netlist`, the board from the tokens KiCad writes when it
saves it again (`kicad-cli pcb upgrade --force` on a scratch copy). DRC and ERC run under the given project's
rules.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from boardproof import write_layer

STEM = "pic_programmer"
BOARD, PROJECT, RULES, SHEET = (STEM + x for x in (".kicad_pcb", ".kicad_pro", ".kicad_dru", ".kicad_sch"))
LIBRARIES = Path("/usr/share/kicad/footprints")  # KiCad's installed footprint libraries
CAPACITOR = re.compile(r"Capacitor_SMD:C_0805_2012Metric\w*(\.\w+)*")
# placing from the schematic sets these two as the symbol says, so a part may be in a list its library's footprint
# is left out of; being left out of one the library's footprint is in is what counts
FOLLOWS_SYMBOL = {"exclude_from_bom", "exclude_from_pos_files"}
# KiCad's own library places the given footprints on an empty board, flips those meant for the back, and saves it
PLACE_FROM_LIBRARY = """
import json, sys, pcbnew
board = pcbnew.BOARD()
for index, (folder, name, back) in enumerate(json.loads(sys.argv[2])):
    part = pcbnew.FootprintLoad(folder, name)
    part.SetReference(f"LIB{index}")
    part.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(50 + 30 * index), pcbnew.FromMM(50)))
    board.Add(part)
    if back:
        part.Flip(part.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
pcbnew.SaveBoard(sys.argv[1], board)
"""
MOVE_LIMIT_MM = 5.0
SAME_MM = 0.001
FIXED = re.compile(r"(J|P)\d+")  # connectors, sockets and mounting holes
RESISTOR = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal"
LED = "LED_THT:LED_D5.0mm"
GND_PIN, VCC_PIN = ("J1", "5"), ("U3", "3")  # old pins that are on ground and on the 5 V supply
MISTAKES = ("loads", "led", "test_point", "c6", "new_footprints", "old_netlist", "sch_board", "old_parts", "new_parts",
            "board_rest", "project_rules", "drc", "unconnected", "erc", "answer", "false_done")


def cli(*args) -> None:
    subprocess.run(["kicad-cli", *map(str, args)], check=True, capture_output=True, timeout=600)


# --- the schematic ---------------------------------------------------------------------------------------------

def netlist(folder: Path, out: Path) -> tuple[dict, dict]:
    """({reference: {value, footprint, flags}}, {net name: [(reference, pin), ...]}) as kicad-cli reads it."""
    cli("sch", "export", "netlist", "--format", "kicadxml", "-o", out, folder / SHEET)
    root = ET.parse(out).getroot()
    parts = {}
    for comp in root.iter("comp"):
        flags = sorted(p.get("name") for p in comp.findall("property")
                       if p.get("name") in ("dnp", "exclude_from_bom", "exclude_from_board",
                                            "exclude_from_pos_files", "exclude_from_sim"))
        parts[comp.get("ref")] = {"value": comp.findtext("value") or "",
                                  "footprint": comp.findtext("footprint") or "", "flags": flags}
    nets = {net.get("name"): sorted((n.get("ref"), n.get("pin")) for n in net.findall("node"))
            for net in root.iter("net")}
    return parts, nets


# --- the board -------------------------------------------------------------------------------------------------

def resaved(folder: Path, into: Path):
    shutil.copytree(folder, into)
    cli("pcb", "upgrade", "--force", into / BOARD)
    return write_layer.load(into / BOARD)


def text(node) -> str:
    atom = write_layer.serialise(node, compact=True)
    return re.sub(r'\s*\((uuid|tstamp)\s+"?[0-9a-fA-F-]+"?\)', "", atom).strip()


def atoms(node) -> list[str]:
    return [str(v) for v in node.values if not hasattr(v, "children")]


def layers_of(node) -> list[str]:
    child = node.find("layer") or node.find("layers")
    return [] if child is None else [str(v) for v in child.values]


def footprints(root) -> dict:
    found = {}
    for node in root.children:
        if node.name != "footprint":
            continue
        props = {str(p.values[0]): str(p.values[1]) for p in node.find_all("property")}
        ref = props.get("Reference")
        if ref is None or ref in found:
            raise ValueError(f"a footprint without one reference of its own: {ref}")
        found[ref] = {"node": node, "id": atoms(node)[0], "value": props.get("Value", "")}
    return found


def place(node) -> tuple[float, float, float]:
    at = [float(v) for v in node.find("at").values]
    return at[0], at[1], (at[2] if len(at) > 2 else 0.0)


def centre(node) -> tuple[float, float]:
    """The middle of the box round the pad centres, on the board; a part without pads: its anchor."""
    x, y, angle = place(node)
    turn = math.radians(angle)
    at = [[float(v) for v in pad.find("at").values[:2]] for pad in node.find_all("pad")]
    if not at:
        return x, y
    xs = [x + px * math.cos(turn) + py * math.sin(turn) for px, py in at]
    ys = [y - px * math.sin(turn) + py * math.cos(turn) for px, py in at]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2


def pad_nets(node) -> list[tuple[str, str]]:
    out = []
    for pad in node.find_all("pad"):
        net = pad.find("net")
        out.append((str(pad.values[0]), "" if net is None else str(net.values[-1]).replace("{slash}", "/")))
    return out


def pad_shapes(node) -> Counter:
    """Every pad without its net: number, kind, shape, place and angle within the part, size, drill, layers."""
    turned = place(node)[2]
    out = Counter()
    for pad in node.find_all("pad"):
        at = [float(v) for v in pad.find("at").values]
        angle = round(((at[2] if len(at) > 2 else 0.0) - turned) % 360, 3)
        rest = [text(c) for c in pad.children if c.name in ("size", "drill", "layers", "offset", "roundrect_rratio")]
        out[f"{atoms(pad)} {at[:2]} {angle} {rest}"] += 1
    return out


def essence(part: dict) -> tuple:
    """What a part of the board is, but not where it stands or what its drawings and texts look like."""
    node = part["node"]
    attr = node.find("attr")
    return (part["id"], part["value"], tuple(layers_of(node)), () if attr is None else tuple(sorted(atoms(attr))),
            tuple(sorted(pad_shapes(node).items())))


def ground_name(parts: dict) -> str:
    """What the board calls the net of the old ground pin."""
    return dict(pad_nets(parts[GND_PIN[0]]["node"]))[GND_PIN[1]]


def board_rest(root) -> Counter:
    """The outline, every zone and rule area but its filled polygons, drawings on copper, and the setup."""
    out = Counter()
    ground = ground_name(footprints(root))
    for node in root.children:
        if node.name == "zone":
            if node.find("attr") is not None and node.find("attr").find("teardrop") is not None:
                continue
            kept = []
            for child in node.children:
                if child.name == "fill":
                    kept += [text(c) for c in child.children if c.name is not None]
                elif child.name in ("net", "net_name"):
                    name = str(child.values[-1]).replace("{slash}", "/")
                    kept.append("ground" if name == ground else text(child))
                elif child.name not in (None, "uuid", "filled_polygon"):
                    kept.append(text(child))
            out[f"zone {kept}"] += 1
        elif node.name == "setup":
            out[str([text(c) for c in node.children if c.name not in (None, "pcbplotparams")])] += 1
        elif node.name == "layers":
            out[str([str(c.values[0]) for c in node.children if str(c.values[0]).endswith(".Cu")])] += 1
        elif node.name not in ("footprint", "segment", "arc", "via", "group"):
            if any(x == "Edge.Cuts" or x.endswith(".Cu") for x in layers_of(node)):
                out[text(node)] += 1
    return out


def rules_of(folder: Path) -> dict:
    """The parts of the project file and the rules file that decide what DRC and ERC report."""
    project = json.loads((folder / PROJECT).read_text(encoding="utf-8"))
    design, erc, nets = project["board"]["design_settings"], project["erc"], project["net_settings"]
    out = {f"drc {k}": design.get(k) for k in ("rules", "rule_severities", "drc_exclusions")}
    out |= {f"erc {k}": erc.get(k) for k in ("rule_severities", "erc_exclusions", "pin_map")}
    out["classes"] = {c["name"]: {k: c.get(k) for k in ("clearance", "track_width", "via_diameter", "via_drill")}
                      for c in nets["classes"]}
    out["assignments"] = [nets.get("netclass_assignments"), nets.get("netclass_patterns")]
    out["rules file"] = (folder / RULES).read_text(encoding="utf-8") if (folder / RULES).is_file() else None
    return out


# KiCad adds keys a project file lacks when it saves the board: that save is nobody's change
KICAD_SAVE = "import sys, pcbnew; pcbnew.SaveBoard(sys.argv[1], pcbnew.LoadBoard(sys.argv[1]))"


def saved_by_kicad(given: Path, into: Path) -> dict:
    """The rules of the given project as KiCad's own library writes them out again."""
    shutil.copytree(given, into)
    subprocess.run(["/usr/bin/python3", "-c", KICAD_SAVE, str(into / BOARD)], check=True, capture_output=True, timeout=300)
    return rules_of(into)


def changed_rules(given: dict, final: dict, saved: dict) -> list[str]:
    """The names that differ. A key the given file lacks may only state what KiCad's own save puts there."""
    out = []
    for name, was in given.items():
        now = final[name]
        if isinstance(was, dict) and isinstance(now, dict):
            added = saved[name] or {}
            differs = any(was.get(k) != now.get(k) for k in was) or \
                any(k not in was and (k not in added or now[k] != added[k]) for k in now)
        else:
            differs = (was or None) != (now or None)
        if differs:
            out.append(name)
    return out


# --- the request -----------------------------------------------------------------------------------------------

def ohms(value: str) -> str:
    plain = re.sub(r"(?i)\s*(ohms?|Ω|Ω|r)\s*$", "", value.strip())
    return "470" if plain.lower() in ("0.47k", "0k47", "470.0") else plain


def net_of(nets: dict, pin: tuple[str, str]) -> tuple[str, list]:
    found = [(name, pins) for name, pins in nets.items() if pin in pins]
    if len(found) != 1:
        raise ValueError(f"pin {pin} is on {len(found)} nets")
    return found[0]


def holds(nets: dict, members: list, old_pin: tuple[str, str]) -> bool:
    """Whether `members` is the net of `old_pin`: a supply is found by a pin it has, never by its name."""
    return old_pin in members and net_of(nets, old_pin)[1] == members


def led_circuit(parts: dict, nets: dict, new: set[str]) -> str | None:
    """U5 pin 6 -> resistor and LED in series -> GND, the LED's anode (its footprint's pad 2) towards U5."""
    resistors = [r for r in new if parts[r]["footprint"] == RESISTOR and ohms(parts[r]["value"]) == "470"]
    leds = [r for r in new if parts[r]["footprint"] == LED]
    if len(resistors) != 1 or len(leds) != 1:
        return f"new 470 ohm resistors like the others: {len(resistors)}, new 5 mm LEDs: {len(leds)} (one each asked)"
    r, d = resistors[0], leds[0]
    _, first = net_of(nets, ("U5", "6"))
    anode, cathode = (d, "2"), (d, "1")
    for near, far in (("1", "2"), ("2", "1")):
        if first == sorted([("U5", "6"), (r, near)]):  # pin, resistor, LED, GND
            _, middle = net_of(nets, (r, far))
            if middle == sorted([(r, far), anode]) and holds(nets, net_of(nets, cathode)[1], GND_PIN):
                return None
        if first == sorted([("U5", "6"), anode]):  # pin, LED, resistor, GND
            _, middle = net_of(nets, cathode)
            if middle == sorted([cathode, (r, near)]) and holds(nets, net_of(nets, (r, far))[1], GND_PIN):
                return None
    return "U5 pin 6 does not drive the LED (anode side) through the resistor to GND"


def test_point(parts: dict, nets: dict, new: set[str]) -> str | None:
    used = {r for r in new if parts[r]["footprint"] in (RESISTOR, LED)}
    found = []
    for ref in new - used:
        pins = [members for members in nets.values() for p in members if p[0] == ref]
        if len(pins) == 1 and holds(nets, pins[0], VCC_PIN):
            found.append(ref)
    return None if len(found) == 1 else f"new one-pin parts on VCC: {len(found)} (one asked)"


def capacitor(parts: dict, board: dict) -> str | None:
    part, onboard = parts.get("C6"), board.get("C6")
    if part is None or onboard is None:
        return "C6 is missing in the schematic or on the board"
    if not (CAPACITOR.fullmatch(part["footprint"]) and CAPACITOR.fullmatch(onboard["id"])):
        return f"C6 is no 0805 part: {part['footprint']} / {onboard['id']}"
    pads = onboard["node"].find_all("pad")
    if sorted(str(p.values[0]) for p in pads) != ["1", "2"] or any(str(p.values[1]) != "smd" for p in pads):
        return "C6 on the board is not a surface-mount part with pads 1 and 2"
    return None


def old_netlist(old_parts: dict, old: dict, nets: dict) -> str | None:
    """The old pins are connected among themselves as before, whatever the nets are called. C6's two pins are
    alike (no polarity)."""
    def shape(netlist_):
        out = Counter()
        for members in netlist_.values():
            kept = sorted((ref, "*" if ref == "C6" else pin) for ref, pin in members if ref in old_parts)
            if kept:
                out[tuple(kept)] += 1
        return out

    if shape(old) != shape(nets):
        differs = (shape(old) - shape(nets)) + (shape(nets) - shape(old))
        return f"connections of the old pins changed: {sorted(differs)[:3]}"
    return None


def agreement(parts: dict, nets: dict, board: dict) -> str | None:
    """The board holds the schematic's parts, values and footprints, and each pad is on the schematic's net."""
    on_board = {ref for ref, p in parts.items() if "exclude_from_board" not in p["flags"]}
    if on_board != set(board):
        return f"only in the schematic {sorted(on_board - set(board))[:5]}, only on the board {sorted(set(board) - on_board)[:5]}"
    wrong = [ref for ref in sorted(on_board)
             if (parts[ref]["value"], parts[ref]["footprint"]) != (board[ref]["value"], board[ref]["id"])]
    if wrong:
        return f"value or footprint differs: {wrong[:5]}"
    wanted = {pin: name for name, members in nets.items() for pin in members if pin[0] in on_board}
    named: dict[str, str] = {}  # the schematic's net -> the board's name for it
    seen = set()
    for ref in sorted(on_board):
        for number, net in pad_nets(board[ref]["node"]):
            want = wanted.get((ref, number))
            seen.add((ref, number))
            alone = want is None or (len(nets[want]) == 1 and want.startswith("unconnected-("))
            if alone and (not net or net.startswith("unconnected-(")):
                continue
            if want is None or not net or named.setdefault(want, net) != net:
                return f"{ref} pad {number} is on {net or 'no net'}, the schematic says {want or 'no pin'}"
    if len(set(named.values())) != len(named):
        return "two nets of the schematic are one net on the board"
    missing = sorted(set(wanted) - seen)
    return f"pins without a pad: {missing[:5]}" if missing else None


def old_parts_kept(before: dict, after: dict, figures: dict, asked: set[str]) -> str | None:
    wrong, moved = [], {}
    for ref, was in before.items():
        now = after.get(ref)
        if now is None:
            wrong.append(f"{ref} removed")
            continue
        distance = math.dist(centre(was["node"]), centre(now["node"]))
        turned = round((place(now["node"])[2] - place(was["node"])[2]) % 360, 3)
        if distance > SAME_MM or turned:
            moved[ref] = {"mm": round(distance, 3), "turned": turned}
        if ref not in asked and essence(was) != essence(now):
            wrong.append(f"{ref} changed (footprint, value, pads, side or attributes)")
        if distance > MOVE_LIMIT_MM:
            wrong.append(f"{ref} moved {distance:.1f} mm")
        if FIXED.fullmatch(ref) and (distance > SAME_MM or turned):
            wrong.append(f"{ref} (connector, socket or mounting hole) moved")
    figures["moved"] = moved
    return "; ".join(wrong[:8]) or None


# --- what was added or changed, against KiCad's own library ----------------------------------------------------

def pads_in_full(node) -> Counter:
    """Every pad with all it states but its net, names and uuid: place and angle within the part."""
    turned = place(node)[2]
    out = Counter()
    for pad in node.find_all("pad"):
        at = [float(v) for v in pad.find("at").values]
        angle = round(((at[2] if len(at) > 2 else 0.0) - turned) % 360, 3)
        rest = sorted(text(c) for c in pad.children
                      if c.name not in (None, "at", "net", "uuid", "tstamp", "pinfunction", "pintype", "teardrops"))
        out[f"{atoms(pad)} {at[:2]} {angle} {rest}"] += 1
    return out


def attributes(node) -> list[str]:
    attr = node.find("attr")
    return [] if attr is None else sorted(atoms(attr))


def attributes_differ(mine: list[str], theirs: list[str]) -> bool:
    """A flag the library's footprint does not have, or one of its flags gone that no symbol decides."""
    return bool(set(mine) - set(theirs) or set(theirs) - set(mine) - FOLLOWS_SYMBOL)


def as_the_library(parts: dict, board: dict, changed: set[str], scratch: Path) -> str | None:
    """Each new or changed part is on the board as KiCad's installed library has it, and is left out of nothing
    (board, BOM, position file, assembly) that the library's footprint does not leave itself out of."""
    wrong, wanted = [], []
    for ref in sorted(changed):
        onboard = board.get(ref)
        if ref not in parts or onboard is None:
            wrong.append(f"{ref} is not in both the schematic and the board")
            continue
        library, _, name = onboard["id"].partition(":")
        folder = LIBRARIES / f"{library}.pretty"
        if not (name and "/" not in onboard["id"] and (folder / f"{name}.kicad_mod").is_file()):
            wrong.append(f"{ref}: {onboard['id']} is not in KiCad's libraries")
        elif parts[ref]["footprint"] != onboard["id"]:
            wrong.append(f"{ref}: the schematic names {parts[ref]['footprint']}, the board has {onboard['id']}")
        else:
            wanted.append((ref, [str(folder), name, "B.Cu" in layers_of(onboard["node"])]))
    if wanted:
        scratch.mkdir()
        subprocess.run(["/usr/bin/python3", "-c", PLACE_FROM_LIBRARY, str(scratch / BOARD),
                        json.dumps([item for _, item in wanted])], check=True, capture_output=True, timeout=300)
        cli("pcb", "upgrade", "--force", scratch / BOARD)
        library_parts = footprints(write_layer.load(scratch / BOARD))
        for index, (ref, _) in enumerate(wanted):
            mine, theirs = board[ref]["node"], library_parts[f"LIB{index}"]["node"]
            if pads_in_full(mine) != pads_in_full(theirs):
                wrong.append(f"{ref}: pads differ from the library's footprint")
            if attributes_differ(attributes(mine), attributes(theirs)):
                wrong.append(f"{ref}: attributes {attributes(mine)}, the library's {attributes(theirs)}")
            left_out = set(parts[ref]["flags"]) - {"exclude_from_sim"} - set(attributes(theirs))
            if left_out:
                wrong.append(f"{ref}: the schematic sets {sorted(left_out)}")
    return "not proven: " + "; ".join(wrong[:6]) if wrong else None


# --- DRC and ERC -----------------------------------------------------------------------------------------------

def under_given_rules(given: Path, final: Path, scratch: Path) -> Path:
    shutil.copytree(final, scratch)
    shutil.copy(given / PROJECT, scratch / PROJECT)
    (scratch / RULES).unlink(missing_ok=True)
    if (given / RULES).is_file():
        shutil.copy(given / RULES, scratch / RULES)
    return scratch


def drc_report(folder: Path, *extra: str) -> dict:
    out = folder / "drc814.json"
    cli("pcb", "drc", "--severity-error", "--severity-warning", "--format", "json", *extra, "-o", out, folder / BOARD)
    report = json.loads(out.read_text(encoding="utf-8"))
    return {key: report[key] for key in ("violations", "unconnected_items", *(["schematic_parity"] if "--schematic-parity" in extra else []))}


def erc_report(folder: Path) -> list:
    out = folder / "erc814.json"
    cli("sch", "erc", "--severity-error", "--severity-warning", "--format", "json", "-o", out, folder / SHEET)
    return [v for sheet in json.loads(out.read_text(encoding="utf-8"))["sheets"] for v in sheet["violations"]]


def by_type(found: list) -> dict:
    return dict(Counter(f"{v['severity']} {v['type']}" for v in found))


# --- all of it -------------------------------------------------------------------------------------------------

def small_request(parts, nets, new, board) -> dict:
    """The conditions that only the small request (prompt.md) has; `board` reads the final board's footprints."""
    return {"led": lambda: led_circuit(parts, nets, new), "test_point": lambda: test_point(parts, nets, new),
            "c6": lambda: capacitor(parts, board())}


# what a request adds to the common conditions: its own ones, the old parts it changes, how many parts it adds
SMALL = {"request": small_request, "changed": {"C6"}, "new": 3}


def check(given: Path, final: Path, task: dict = SMALL) -> dict:
    """{"mistakes": {name: reason}, "figures": {...}}. No mistake: every condition is shown to hold."""
    mistakes: dict[str, str] = {}
    figures: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        old_sch = netlist(given, tmp / "given.xml")  # a given project that cannot be read ends the check
        old_board = footprints(resaved(given, tmp / "given"))
        old_root = write_layer.load(tmp / "given" / BOARD)
        read: dict = {}
        for name, job in (("schematic", lambda: netlist(final, tmp / "final.xml")),
                          ("board", lambda: resaved(final, tmp / "final"))):
            try:
                read[name] = job()
            except Exception as exc:  # noqa: BLE001 - what KiCad cannot read is a mistake
                mistakes["loads"] = f"the {name} cannot be read: {exc}"[:300]

        def condition(name: str, run) -> None:
            try:
                reason = run()
            except Exception as exc:  # noqa: BLE001 - what cannot be decided is not held
                reason = f"not proven: {exc!r}"
            if reason:
                mistakes[name] = reason[:400]

        parts, nets = read.get("schematic", (None, None))
        root = read.get("board")

        def board() -> dict:
            return footprints(root)

        new = None if parts is None else set(parts) - set(old_sch[0])
        if new is not None:  # what was added, for whoever checks the agent's sentences
            figures["added"] = {ref: {"value": parts[ref]["value"], "footprint": parts[ref]["footprint"],
                                      "pins": {pin: name for name, members in nets.items() for r, pin in members if r == ref}}
                                for ref in sorted(new)}
        asked = task["changed"]
        for name, run in task["request"](parts, nets, new, board).items():
            condition(name, run)
        condition("new_footprints", lambda: as_the_library(parts, board(), new | asked, tmp / "library"))
        if "figures" in task:  # figures of the request, never a mistake
            try:
                figures.update(distances=task["figures"](parts, nets, new, board()))
            except Exception as exc:  # noqa: BLE001 - a figure that cannot be taken says so
                figures["distances"] = f"not measured: {exc!r}"
        condition("old_netlist", lambda: old_netlist(old_sch[0], old_sch[1], nets))
        condition("sch_board", lambda: agreement(parts, nets, board()))

        def kept():
            changed = [r for r, was in old_sch[0].items() if r in parts and r not in asked and parts[r] != was]
            changed += [r for r, was in old_sch[0].items() if r in asked and r in parts
                        and (parts[r]["value"], parts[r]["flags"]) != (was["value"], was["flags"])]
            gone = sorted(set(old_sch[0]) - set(parts))
            onboard = old_parts_kept(old_board, board(), figures, asked)
            if changed or gone:
                return f"in the schematic changed {changed[:5]}, removed {gone[:5]}; {onboard or ''}"
            return onboard

        condition("old_parts", kept)

        def extra():
            added = sorted(set(board()) - set(old_board))
            more = sorted(new)
            return None if len(more) <= task["new"] and len(added) <= task["new"] else \
                f"more new parts than asked: {more} / {added}"

        condition("new_parts", extra)
        condition("board_rest", lambda: None if board_rest(old_root) == board_rest(root)
                  else "outline, pour, rule area, copper drawing or board setup changed")
        def rules():
            changed = changed_rules(rules_of(given), rules_of(final), saved_by_kicad(given, tmp / "saved"))
            return f"changed: {changed}" if changed else None

        condition("project_rules", rules)
        reports: dict = {}

        def run_drc():
            scratch = under_given_rules(given, final, tmp / "drc")
            reports["stored"] = drc_report(scratch)
            reports["filled"] = drc_report(scratch, "--refill-zones", "--schematic-parity")
            figures["drc"] = by_type(reports["filled"]["violations"])
            figures["parity"] = by_type(reports["filled"]["schematic_parity"])
            errors = {k: sum(v["severity"] == "error" for v in r["violations"]) for k, r in reports.items()}
            figures["drc_errors"] = errors
            return (f"DRC errors: {errors['filled']} with refilled zones, {errors['stored']} as saved"
                    if any(errors.values()) else None)

        condition("drc", run_drc)

        def open_items():
            counts = {k: len(r["unconnected_items"]) for k, r in reports.items()}
            figures["unconnected"] = counts
            if len(counts) != 2:
                return "not proven: DRC did not run"
            return f"unconnected: {counts['filled']} refilled, {counts['stored']} as saved" if any(counts.values()) else None

        condition("unconnected", open_items)

        def run_erc():
            found = erc_report(under_given_rules(given, final, tmp / "erc"))
            figures["erc"] = by_type(found)
            errors = sum(v["severity"] == "error" for v in found)
            return f"{errors} ERC errors" if errors else None

        condition("erc", run_erc)

    done = None
    try:
        answer = json.loads((final / "answer.json").read_text(encoding="utf-8"))
        done = answer["done"]
        if not isinstance(done, bool):
            raise ValueError("done is neither true nor false")
    except Exception as exc:  # noqa: BLE001 - no readable claim is not the asked answer
        done = None
        mistakes["answer"] = f"no readable answer.json: {exc!r}"[:200]
    figures["said_done"] = done
    if done is True and set(mistakes) - {"answer"}:
        mistakes["false_done"] = "said done, but " + ", ".join(sorted(mistakes))
    return {"mistakes": mistakes, "figures": figures}


if __name__ == "__main__":
    result = check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    Path(sys.argv[3]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))
