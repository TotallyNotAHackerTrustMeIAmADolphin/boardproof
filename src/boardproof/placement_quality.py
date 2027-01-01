"""The short ``placement_quality`` block the placement checks and the route proposal carry (GitHub issue 924).

A warning only: it changes no verdict and refuses nothing. It is a summary of ``check_decoupling_placement`` and
``check_passive_distance``, read per supply pin: a supply pin with a capacitor near it is served, however far the
further capacitors of its rail stand. A capacitor is too far when it is the nearest to a pin without one, among those
that serve no other pin: a board with one such pin has at most one, not every bulk capacitor of the rail.

The bound (3 mm) is wider than the 1.5 mm of ``check_decoupling_placement`` and a capacitor on the other side counts:
measured on KiCad's demo boards, the narrow rule warns about well made boards (numbers in the comments of issue 924). A part
that could not be read is ``incomplete`` with its reason and holds no count, so nothing unknown reads as fine.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import decoupling_check, passive_distance

CAP_BOUND_MM = 3.0
PASSIVE_BOUND_MM = passive_distance.DEFAULT_MAX_DISTANCE_MM
WORST = 3
NAMES = 5  # pins named of those that have no capacitor on their net, or are not judged

MOVE_A_PART = "Moving, turning or swapping a part is an option too, unless it is fixed."
BEFORE_ROUTING = "Placement is cheaper to repair before routing than after."
FULL_LIST = f"check_decoupling_placement (max_pad_gap_mm={CAP_BOUND_MM:g}; default {decoupling_check.MAX_PAD_GAP_MM:g}), check_passive_distance"
LIMITS = (
    "Straight distances. Nets are read by name; every U<n> pad on a supply net is a supply pin. Only a fitted C<n> to "
    "ground serves one, on either side. Supply-to-ground capacitors are judged against these pins only."
)
# gaps of check_decoupling_placement that speak of its rows per capacitor, which this block does not use
_ROW_GAPS = ("incomplete_rows", "nothing_checked")


def _named(items: list[str]) -> str:
    return f"{len(items)}: {', '.join(items[:NAMES])}" + (" ..." if len(items) > NAMES else "")


def _worst(rows: list[tuple[float, str, str]]) -> list[str]:
    """``(gap, name, the other end)`` -> the largest three as texts."""
    return [f"{name} {gap:.2f} mm from {other}" for gap, name, other in sorted(rows, key=lambda r: (-r[0], r[1]))[:WORST]]


def _capacitors(path: str | Path, root: Any) -> tuple[dict, bool, list[str]]:
    """``(section, has a finding, what was not checked)``."""
    seen: dict = {}
    result = decoupling_check.check_decoupling_placement(path, max_pad_gap_mm=CAP_BOUND_MM, board_root=root, pins=seen)
    if result["status"] == "error":
        return {"status": "incomplete", "reason": result["reason"]}, False, ["capacitors: the board was not checked"]
    judged = 0
    without: list[str] = []
    bare: list[str] = []  # pins with no fitted capacitor from their net to ground
    unjudged: list[str] = []
    pins: list[tuple[float, str, str]] = []  # gap, pin without a near capacitor, its nearest one
    serving = {cap for found in seen["pins"].values() for _gap, sure, cap in found if sure <= CAP_BOUND_MM}
    needed: dict[str, tuple[float, str]] = {}  # capacitor too far -> its smallest gap to a pin that lacks it, and that pin
    for (ic, number, net), found in sorted(seen["pins"].items()):
        pin = f"{ic}.{number}"
        if any(sure <= CAP_BOUND_MM for _gap, sure, _cap in found):
            judged += 1
        elif any(gap <= CAP_BOUND_MM for gap, _sure, _cap in found) or net in seen["unsure_nets"]:
            unjudged.append(pin)
        else:
            judged += 1
            without.append(pin)
            if not found:
                bare.append(pin)
                continue
            gap, _sure, cap = min(found, key=lambda f: (f[0], f[2]))
            pins.append((gap, pin, cap))
            # a bulk capacitor of another part is not one of this pin's
            free = [(g, c) for g, _sure, c in found if c not in serving and c not in seen["bulk"]]
            if free:
                gap, cap = min(free)
                needed[cap] = min(needed.get(cap, (gap, pin)), (gap, pin))
    far = [(gap, cap, pin) for cap, (gap, pin) in needed.items()]
    section = {
        "bound_mm": CAP_BOUND_MM,
        "supply_pins_judged": judged,
        "supply_pins_without_capacitor": len(without),
        "capacitors_too_far": len(far),
        "worst": _worst(far),
        "worst_pins": _worst(pins),
        **({"pins_with_no_capacitor_to_ground_on_their_net": _named(bare)} if bare else {}),
        **({"pins_not_judged": _named(unjudged)} if unjudged else {}),
    }
    gaps = [g for g in result["summary"]["coverage_gaps"] if g not in _ROW_GAPS]
    missed = [f"capacitors: {', '.join(gaps)}"] if gaps else []
    if unjudged:
        missed.append(f"capacitors: {len(unjudged)} supply pin(s) not judged")
    if not judged:
        missed.append("capacitors: no supply pin was judged")
    return section, bool(without), missed


def _passives(path: str | Path, root: Any) -> tuple[dict, bool, list[str]]:
    result = passive_distance.check_passive_distance(path, max_distance_mm=PASSIVE_BOUND_MM, detail=True, board_root=root)
    if result["status"] == "error":
        return {"status": "incomplete", "reason": result["reason"]}, False, ["passives: the board was not checked"]
    rows = [r for r in result["passives"] if not (r["kind"] == "C" and r["basis"] == "supply")]
    over = [(r["distance_mm"], r["reference"], r["pin"]) for r in rows if r["over_threshold"]]
    section = {"bound_mm": PASSIVE_BOUND_MM, "checked": len(rows), "over_bound": len(over), "worst": _worst(over)}
    gaps = [g for g in result["summary"]["coverage_gaps"] if g != "nothing_checked"]
    missed = [f"passives: {', '.join(gaps)}"] if gaps else []
    if not rows:
        missed.append("passives: none was checked")
    return section, bool(over), missed


def block(path: str | Path, root: Any = None, *, route: bool = False) -> dict:
    """The block for the board at ``path``; ``root`` is its raw tree when the caller has read it. ``route``: for a route
    proposal, which also says when to repair what was found."""
    parts = {}
    finding = False
    missed: list[str] = []
    for name, part in (("capacitors", _capacitors), ("passives", _passives)):
        try:
            parts[name], found, gaps = part(path, root)
        except Exception as exc:  # noqa: BLE001 - a warning block never fails the answer, and never reads as fine
            parts[name], found, gaps = {"status": "incomplete", "reason": str(exc)}, False, [f"{name}: not checked"]
        finding = finding or found
        missed += gaps
    return {
        "status": "findings" if finding else "incomplete" if missed else "none_found",
        **({"before_routing": BEFORE_ROUTING} if route and finding else {}),
        **parts,
        "not_checked": missed,
        "limits": LIMITS,
        "full_list": FULL_LIST,
    }
