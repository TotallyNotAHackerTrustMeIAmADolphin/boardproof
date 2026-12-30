"""The larger request (prompt_large.md): python check_large.py <given folder> <final folder> <out.json>

The common conditions of check.py, with these of the request: `parts` (the ten parts, each with its value and
footprint) and the connections in four groups, `supply`, `memory`, `header` and `led`. Parts are told apart by
value and footprint and judged by pad numbers, never by reference or net name; two parts that are alike may
stand either way round. The distance from each supply pin to its capacitor is a figure, not a condition.
"""

from __future__ import annotations

import json
import math
import re
import sys
from itertools import product
from pathlib import Path

from check import GND_PIN, VCC_PIN, check, net_of, place

SUPPLIES = {"GND": GND_PIN, "VCC": VCC_PIN}  # nets the given project has, found by an old pin of each
CAP = r"Capacitor_SMD:C_0805_2012Metric\w*(\.\w+)*"
RES = r"Resistor_SMD:R_0805_2012Metric\w*(\.\w+)*"
# role: (value, or None when any will do; footprint)
ROLES = {
    "regulator": ("AMS1117-3.3", r"Package_TO_SOT_SMD:SOT-223-3_TabPin2"),
    "cap_in": ("10u", CAP),
    "cap_out": ("22u", CAP),
    "memory": ("24LC256", r"Package_SO:SOIC-8_3\.9x4\.9mm_P1\.27mm"),
    "cap_mem": ("100n", CAP),
    "pull_sda": ("4.7k", RES),
    "pull_scl": ("4.7k", RES),
    "header": (None, r"Connector_PinHeader_2\.54mm:PinHeader_1x04_P2\.54mm_Vertical"),
    "led_resistor": ("1k", RES),
    "led": (None, r"LED_SMD:LED_0805_2012Metric\w*(\.\w+)*"),
}
# net: (the condition it belongs to, its new pins). "*": either pad of a two-pad part without polarity
NETS = {
    "GND": ("supply", [("regulator", "1"), ("cap_in", "*"), ("cap_out", "*"), ("memory", "1"), ("memory", "2"),
                       ("memory", "3"), ("memory", "4"), ("memory", "7"), ("cap_mem", "*"), ("header", "2"),
                       ("led", "1")]),
    "VCC": ("supply", [("regulator", "3"), ("cap_in", "*")]),
    "3V3": ("supply", [("regulator", "2"), ("cap_out", "*"), ("memory", "8"), ("cap_mem", "*"), ("pull_sda", "*"),
                       ("pull_scl", "*"), ("header", "1"), ("led_resistor", "*")]),
    "SDA": ("memory", [("memory", "5"), ("pull_sda", "*"), ("header", "3")]),
    "SCL": ("memory", [("memory", "6"), ("pull_scl", "*"), ("header", "4")]),
    "LEDA": ("led", [("led_resistor", "*"), ("led", "2")]),
}
SYMMETRIC = {"cap_in", "cap_out", "cap_mem", "pull_sda", "pull_scl", "led_resistor"}
ANCHORS = {"3V3": ("regulator", "2"), "SDA": ("memory", "5"), "SCL": ("memory", "6"), "LEDA": ("led", "2")}
SCALE = {"": 1.0, "k": 1e3, "M": 1e6, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "n": 1e-9, "p": 1e-12}
NUMBER = re.compile(r"(\d+(?:\.\d+)?)\s*([kKMmuµμnp]?)(\d*)\s*(?:F|Ω|ohms?|R)?")


def amount(value: str) -> float | None:
    """10uF, 10µ, 4K7, 4.7k, 4700, 100nF as a number; None for anything else."""
    found = NUMBER.fullmatch(value.strip())
    if not found or (found[3] and ("." in found[1] or not found[2])):
        return None
    number = float(f"{found[1]}.{found[3]}") if found[3] else float(found[1])
    return number * SCALE["k" if found[2] == "K" else found[2]]


def fits(part: dict, role: str) -> bool:
    value, footprint = ROLES[role]
    if not re.fullmatch(footprint, part["footprint"]):
        return False
    if value is None:
        return True
    if role in ("regulator", "memory"):
        return value.lower() in part["value"].lower()
    got = amount(part["value"])
    return got is not None and math.isclose(got, amount(value), rel_tol=1e-6)


def assignments(parts: dict, new: set[str]):
    """Every way to give each role one new part that fits it, and each new part one role."""
    roles = list(ROLES)
    if len(new) != len(roles):
        return
    choices = [[ref for ref in sorted(new) if fits(parts[ref], role)] for role in roles]
    for refs in product(*choices):
        if len(set(refs)) == len(refs):
            yield dict(zip(roles, refs, strict=True))


def wrong_nets(nets: dict, roles: dict) -> dict:
    """{condition: what is wrong} for one assignment: every net holds exactly the new pins the request says."""
    ref_of = {ref: role for role, ref in roles.items()}
    found = {name: net_of(nets, pin)[0] for name, pin in SUPPLIES.items()}
    for name, (role, pin) in ANCHORS.items():
        found[name] = net_of(nets, (roles[role], pin))[0]
    wrong: dict[str, str] = {}
    for name, (group, wanted) in NETS.items():
        actual = found[name]
        got = sorted((ref_of[ref], "*" if ref_of[ref] in SYMMETRIC else pin) for ref, pin in nets[actual] if ref in ref_of)
        if got != sorted(wanted):
            wrong.setdefault(group, f"{name}: new pins {got}")
        if name not in SUPPLIES and any(ref not in ref_of for ref, _ in nets[actual]):
            wrong.setdefault(group, f"{name} is joined to the old circuit")
    if len(set(found.values())) != len(found):
        wrong.setdefault("supply", "two of the request's nets are one net")
    for role in SYMMETRIC:  # both pads of a two-pad part on different nets
        if len({net_of(nets, (roles[role], pin))[0] for pin in ("1", "2")}) != 2:
            wrong.setdefault("supply", f"{role} is shorted")
    header = {pin: net_of(nets, (roles["header"], pin))[0] for pin in "1234"}
    if header != {"1": found["3V3"], "2": found["GND"], "3": found["SDA"], "4": found["SCL"]}:
        wrong["header"] = "the header's pins are not 3.3 V, ground, SDA, SCL in this order"
    return wrong


def judged(parts: dict, nets: dict, new: set[str]) -> dict:
    """The best assignment's wrong conditions; `parts` when no assignment exists."""
    best = None
    for roles in assignments(parts, new):
        try:
            wrong = wrong_nets(nets, roles)
        except ValueError as exc:  # a pin the request needs is on no net
            wrong = dict.fromkeys(("supply", "memory", "header", "led"), f"not proven: {exc}")
        if best is None or len(wrong) < len(best[0]):
            best = (wrong, roles)
    if best is None:
        have = sorted((parts[r]["value"], parts[r]["footprint"]) for r in new)
        missing = dict.fromkeys(("supply", "memory", "header", "led"), "not proven: the parts are not the ten asked")
        return {"parts": f"not the ten parts of the request: {have}"} | missing
    return best[0]


def request(parts, nets, new, board) -> dict:
    """The conditions of this request for check.check."""
    cached: list = []

    def of(name: str):
        def run():
            if not cached:
                cached.append(judged(parts, nets, new))
            return cached[0].get(name)
        return run

    return {name: of(name) for name in ("parts", "supply", "memory", "header", "led")}


def pad_at(node, number: str) -> tuple[float, float]:
    x, y, angle = place(node)
    turn = math.radians(angle)
    px, py = next([float(v) for v in p.find("at").values[:2]] for p in node.find_all("pad") if str(p.values[0]) == number)
    return x + px * math.cos(turn) + py * math.sin(turn), y - px * math.sin(turn) + py * math.cos(turn)


def distances(parts: dict, nets: dict, new: set[str], board: dict) -> dict:
    """mm from each supply pin to the nearer pad of its capacitor on the same net; "not measured" when unclear."""
    pairs = {"regulator input": ("regulator", "3", "cap_in"), "regulator output": ("regulator", "2", "cap_out"),
             "memory": ("memory", "8", "cap_mem")}
    roles = next(assignments(parts, new), None)
    out = {}
    for name, (chip, pin, cap) in pairs.items():
        try:
            at = pad_at(board[roles[chip]]["node"], pin)
            out[name] = round(min(math.dist(at, pad_at(board[roles[cap]]["node"], p)) for p in ("1", "2")), 2)
        except (KeyError, TypeError, StopIteration):
            out[name] = "not measured"
    return out


LARGE = {"request": request, "changed": set(), "new": len(ROLES), "figures": distances}

if __name__ == "__main__":
    result = check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), LARGE)
    Path(sys.argv[3]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))
