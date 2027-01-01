"""Passive-to-pin distance: how far each passive sits from the pin it serves (GitHub issue 536).

Read-only and batch: one call looks at every passive of the board. For each it measures, on the board plane, from
the passive's pad centre to the centre of the nearest pad of a non-passive part on the same net. Both centres come
from the raw ``(at)`` and drill offset tokens (``raw_geometry``), never from a convenience property.

Which ends are measured decides whether the figure can be trusted. Ground reaches everywhere and a rail has pins all
over the board, so their nearest pin is nearly always close and would hide a far resistor:
  * pads on nets named like ground are never measured;
  * the row's distance comes from the signal pads, even if none of them finds a part pin; only a passive with no
    signal pad (a decoupling or bulk capacitor, a ferrite in a rail) takes it from its supply pads.
Whatever cannot be judged this way is listed in ``not_measured`` with its reason, and blocks a clean status.

Names cannot be trusted to find every rail (``+BATT``, ``VEE``, ``Earth``), and the tool cannot know which end of a
passive is the one that matters. So every connected end not on a net named like ground is compared, supply ends
included: a passive whose row distance is within the bound while another of these ends is over it (``ends_disagree``),
or with such an end on a net that has no part pin (``partly_measured``), also blocks a clean status.
Passives are never paired with each other: that distance says nothing about a served pin.
"""

from __future__ import annotations

import math
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from boardproof import raw_geometry, write_layer
from boardproof.decoupling_check import classify_net
from boardproof.output_detail import capped

DEFAULT_MAX_DISTANCE_MM = 10.0  # a screening figure, not a design rule
MANY_PINS = 5  # a "signal" net with this many part pins may be a rail with an unrecognised name

_PASSIVE_REF = re.compile(r"^(R|RN|RV|RT|C|L|FB)\d+\w*$")
_PASSIVE_LIKE_REF = re.compile(r"^(R|C|L|FB)(\?|[A-Z]\d)")  # R?, RS1, CP1: counted as parts, so named in the output
_NOT_A_PART_REF = re.compile(r"^((TP|FID|FD|MH|H|LOGO|NT|G)\d+\w*|REF\*\*)$")

NOT_CHECKED = [
    "Not a verdict on layout quality and not verify_board.",
    "The straight line between two pad centres on the board plane: no route, via, board side or obstacle is counted.",
    "The pairing is by net: the nearest pin, which need not be the pin the part was meant for. Where one net has several "
    "parts, or a passive joins two of them, a passive close to any of them reads as close.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _kind(reference: str) -> str:
    return re.match(r"^[A-Za-z]*", reference).group(0) or "?"


def _centre(pad: raw_geometry.PadGeometry) -> tuple[float, float]:
    return raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)


def _strings(value: Any) -> bool:
    return value is None or (isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value))


def check_passive_distance(
    pcb_path: str | Path,
    *,
    passives: list[str] | None = None,
    parts: list[str] | None = None,
    max_distance_mm: float = DEFAULT_MAX_DISTANCE_MM,
    power_nets: list[str] | None = None,
    use_name_patterns: bool = True,
    detail: bool = False,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if (isinstance(max_distance_mm, bool) or not isinstance(max_distance_mm, (int, float))
            or not math.isfinite(max_distance_mm) or max_distance_mm < 0):
        return _error("max_distance_mm must be a finite number of at least 0")
    for name, value in (("passives", passives), ("parts", parts), ("power_nets", power_nets)):
        if not _strings(value):
            return _error(f"{name} must be a non-empty list of strings, or omitted")
    if not isinstance(detail, bool):
        return _error("detail must be true or false")
    try:
        root = write_layer.load(src) if board_root is None else board_root
        footprints = raw_geometry.read_footprints(root)
        table = raw_geometry.net_table(root)
        nodes = [c for c in root.children if c.name == "footprint"]
        nets_by_footprint = [
            [raw_geometry.net_name(n, table) for n in node.children if n.name == "pad"] for node in nodes
        ]
        # (footprint, its pads that can carry copper to a net, each with the net; "" for none)
        board = [
            (fp, [(p, "" if net.startswith("unconnected-(") else net)
                  for p, net in zip(fp.pads, nets, strict=True) if p.kind != "np_thru_hole"])
            for fp, nets in zip(footprints, nets_by_footprint, strict=True)
        ]
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")

    references = [fp.reference for fp, _pads in board if fp.reference]

    def matches(ref: str, patterns: list[str]) -> bool:
        return any(fnmatchcase(ref, p) for p in patterns)

    def is_selected(ref: str) -> bool:
        return matches(ref, passives) if passives is not None else bool(_PASSIVE_REF.match(ref))

    unknown = sorted({p for p in (passives or []) + (parts or []) if not any(fnmatchcase(r, p) for r in references)})

    rails: dict[str, tuple[str, str]] = {}
    for _fp, pads in board:
        for _p, net in pads:
            if net and net not in rails:
                rails[net] = classify_net(net, set(power_nets or []), use_name_patterns)

    unknown_rails = sorted(set(power_nets or []) - set(rails))

    pins: dict[str, list[tuple[Any, Any]]] = {}  # net -> (footprint, pad) of the parts a passive can serve
    not_parts: set[str] = set()
    for fp, pads in board:
        ref = fp.reference
        if not ref or is_selected(ref) or _PASSIVE_REF.match(ref):
            continue
        if not (matches(ref, parts) if parts is not None else not _NOT_A_PART_REF.match(ref)):
            if any(net for _p, net in pads):
                not_parts.add(ref)
            continue
        for p, net in pads:
            if net:
                pins.setdefault(net, []).append((fp, p))

    not_measured: dict[str, list[str]] = {}

    def skip(reason: str, name: str) -> None:
        not_measured.setdefault(reason, []).append(name)

    rows: list[dict] = []
    seen_duplicates: set[str] = set()
    unreferenced: list[str] = []
    judged_signal_nets: set[str] = set()
    found = 0
    for fp, pads in board:
        ref = fp.reference
        if not ref:
            # one pad number (a mounting hole and its vias) cannot be a passive; two or more on a net might be one
            if len({p.number for p, _net in pads}) > 1 and any(net for _p, net in pads):
                unreferenced.append(fp.uuid or fp.lib_id or "?")
            continue
        if not is_selected(ref):
            continue
        if references.count(ref) > 1:
            if ref not in seen_duplicates:
                seen_duplicates.add(ref)
                found += 1
                skip("duplicate_reference", ref)
            continue
        found += 1
        netted = [(p, net) for p, net in pads if net]
        if not netted:
            skip("no_net", ref)
            continue
        signal = [(p, net) for p, net in netted if rails[net][0] == "other"]
        compared = [(p, net) for p, net in netted if rails[net][0] != "ground"]
        judged, basis = (signal, "signal") if signal else (compared, "supply")  # where the row's distance comes from
        if not judged:
            skip("only_ground_nets", ref)
            continue
        judged_signal_nets.update(net for _p, net in signal)
        pairs: list[tuple[float, str, str, str, str, bool]] = []  # distance, ref, pin, pad, net, same side
        unmatched: set[str] = set()
        for pad, net in compared:
            here = _centre(pad)
            candidates = []
            for part, pin in pins.get(net, []):
                there = _centre(pin)
                same = "thru_hole" in (pad.kind, pin.kind) or part.side == fp.side
                candidates.append((math.hypot(here[0] - there[0], here[1] - there[1]), part.reference,
                                   pin.number or "(unnumbered)", pad.number, net, same))
            if candidates:
                pairs.append(min(candidates, key=lambda c: c[:3]))
            else:
                unmatched.add(net)
        judged_nets = {net for _p, net in judged}
        headline = [c for c in pairs if c[4] in judged_nets]
        if not headline:
            skip(f"no_part_pin_on_{basis}_net", ref)
            continue
        distance, part_ref, pin, pad_number, net, same = min(headline, key=lambda c: c[:4])
        distance = round(distance, 4)  # the figure shown is the figure compared with the bound
        far = max(pairs, key=lambda c: c[:4])
        row = {
            "reference": ref,
            "kind": _kind(ref),
            "distance_mm": distance,
            "over_threshold": distance > max_distance_mm,
            "pad": pad_number,
            "net": net,
            "pin": f"{part_ref}.{pin}",
            "basis": basis,
            "same_side": same,
        }
        if unmatched:
            row["nets_without_part_pin"] = sorted(unmatched)
        if distance <= max_distance_mm < round(far[0], 4):
            row["farther"] = {"pad": far[3], "net": far[4], "pin": f"{far[1]}.{far[2]}", "distance_mm": round(far[0], 4)}
        if detail:
            row["pads"] = [{"pad": c[3], "net": c[4], "pin": f"{c[1]}.{c[2]}", "distance_mm": round(c[0], 4)}
                           for c in pairs]
        rows.append(row)

    # over the bound first, then the rows that block a clean status, so the cap never hides them behind near ones
    rows.sort(key=lambda r: (not r["over_threshold"], not ("farther" in r or "nets_without_part_pin" in r),
                             -r["distance_mm"], r["reference"]))

    def by_kind(items: list[dict]) -> dict[str, int]:
        out: dict[str, int] = {}
        for item in items:
            out[item["kind"]] = out.get(item["kind"], 0) + 1
        return dict(sorted(out.items()))

    over = [r for r in rows if r["over_threshold"]]
    skipped = sum(len(v) for v in not_measured.values())
    disagree = sorted(r["reference"] for r in rows if "farther" in r)
    partly = sorted(r["reference"] for r in rows if "nets_without_part_pin" in r)
    gaps = [name for name, hit in (
        ("nothing_checked", not rows), ("not_measured", skipped), ("partly_measured", partly),
        ("ends_disagree", disagree), ("unreferenced_footprints", unreferenced), ("unknown_patterns", unknown),
        ("unknown_power_nets", unknown_rails),
    ) if hit]
    listed = capped("passives", rows, detail)
    del listed["counts_by_kind"]  # summary.checked_by_kind says it
    return {
        "status": "findings" if over else "incomplete" if gaps else "none_found",
        "summary": {
            "passives_found": found,
            "checked": len(rows),
            "over_threshold": len(over),
            "checked_by_kind": by_kind(rows),
            "over_threshold_by_kind": by_kind(over),
            "not_measured": skipped,
            "partly_measured": len(partly),
            "ends_disagree": len(disagree),
            "coverage_complete": not gaps,
            "coverage_gaps": gaps,
        },
        "threshold_mm": max_distance_mm,
        "measure": "straight line between copper pad centres (raw (at), plus the drill offset where a pad has one), passive pad to pin",
        # complete, never cut
        "ends_disagree": {"count": len(disagree), "references": disagree},
        "partly_measured": {"count": len(partly), "references": partly},
        "unreferenced_footprints": {"count": len(unreferenced), "uuids": sorted(unreferenced)},
        **listed,
        # complete, never cut: references grouped by reason
        "not_measured": {"count": skipped, "by_reason": {k: sorted(v) for k, v in sorted(not_measured.items())}},
        "classification": {
            "power_nets": sorted(n for n, (k, _b) in rails.items() if k == "power"),
            "ground_nets": sorted(n for n, (k, _b) in rails.items() if k == "ground"),
            "signal_nets_with_many_part_pins": [
                {"net": n, "part_pins": len(pins[n])}
                for n in sorted(judged_signal_nets) if len(pins.get(n, [])) >= MANY_PINS
            ],
            "footprints_not_counted_as_parts": sorted(not_parts),
            "unknown_patterns": unknown,
            "unknown_power_nets": unknown_rails,
            "parts_with_passive_like_references": sorted(
                {part.reference for items in pins.values() for part, _pin in items
                 if _PASSIVE_LIKE_REF.match(part.reference)}),
        },
        "not_checked": NOT_CHECKED,
    }
