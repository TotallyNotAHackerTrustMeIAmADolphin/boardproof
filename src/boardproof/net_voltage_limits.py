"""check_net_voltage_limits: every pin of the named nets against the voltage limits the caller gives (issue 625). Read-only.

The pins come from kicad-cli's netlist of the whole project, read and proven as for ``compare_spice_netlist``
(``spice_compare.project_netlist``). The voltages and the limits are the caller's; no datasheet and no symbol field is read
and no number is assumed. So the answer compares numbers and never says that a circuit is safe.

A pin's voltage against its reference is known as four numbers, because two nets need not peak at the same time:

* ``worst``: the highest the difference can be (highest of the one minus lowest of the other). Within the limit: ``ok``.
* ``sure``: the highest it reaches at the least (when the one net is at its highest, the other is at its highest at most).
  Above the limit: ``exceeded``.
* Between the two the timing decides: ``unknown``, until the caller gives the difference itself.

The low side is the same with the signs turned. What is missing is ``unknown``, never ``ok``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from boardproof import spec_check
from boardproof.spec_check import may, need

GROUND = "ground"
MAX_PINS = 500
_RANK = {"ok": 0, "unknown": 1, "exceeded": 2}
_ZERO = Decimal(0)

NOTE = (
    "This compares the voltages and limits the caller gave and says nothing about whether the circuit is safe. ok means only: within "
    "every limit given for that pin. A limit that was not given for a pin that has another one is not noticed. Not compared: pulse "
    "length, current, power, temperature, derating, any margin (a voltage equal to the limit is within it), and whether the "
    "numbers are right. A pin that a damaged library symbol in the sheet has lost is not noticed in every case."
)

_NET = {"net": need(spec_check.text), "max_v": need(spec_check.number), "min_v": may(spec_check.number), "voltage_only": may(spec_check.flag)}
_DIFFERENCE = {"net": need(spec_check.text), "against_net": need(spec_check.text), "max_v": need(spec_check.number), "min_v": may(spec_check.number)}
_LIMIT = {
    "reference": may(spec_check.text), "order_number": may(spec_check.text), "pins": need(spec_check.texts), "max_v": may(spec_check.number),
    "min_v": may(spec_check.number), "against": need(spec_check.text), "kind": need(spec_check.one_of("continuous", "pulse")),
    "source": need(spec_check.text),
}


class LimitsError(Exception):
    """A refusal; ``code`` is machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- the caller's numbers


def _volts(value: Any) -> Decimal | None:
    """The number as written, so that 3.6 - 3.3 is 0.3."""
    return None if value is None else Decimal(str(value))


def _low_above_high(spec: Mapping) -> list[str]:
    low, high = spec.get("min_v"), spec.get("max_v")
    if spec_check.number(low) is None and spec_check.number(high) is None and low > high:
        return [f" has min_v {low} above max_v {high}"]
    return []


def _limit_faults(spec: Mapping) -> list[str]:
    out = _low_above_high(spec)
    if ("reference" in spec) == ("order_number" in spec):
        out.append(" needs either reference or order_number")
    if "max_v" not in spec and "min_v" not in spec:
        out.append(" needs max_v, min_v or both")
    if isinstance(spec.get("source"), str) and spec["source"] and not spec["source"].strip():
        out.append(".source is blank: name the document and the page")
    return out


def _check_specs(nets: Any, limits: Any, differences: Any) -> None:
    found = [spec_check.problems(nets, _NET, "nets", extra=_low_above_high)]
    if limits is not None:
        found.append(spec_check.problems(limits, _LIMIT, "limits", empty=True, extra=_limit_faults))
    if differences is not None:
        found.append(spec_check.problems(differences, _DIFFERENCE, "differences", empty=True, extra=_low_above_high))
    if bad := "; ".join(f for f in found if f):
        raise LimitsError("invalid_spec", bad)
    if twice := [n for n, count in Counter(s["net"] for s in nets).items() if count > 1]:
        raise LimitsError("invalid_spec", f"nets names {', '.join(map(repr, twice))} more than once")
    if all(s.get("voltage_only") for s in nets):
        raise LimitsError("invalid_spec", "every net is voltage_only, so no net is asked about")


# --------------------------------------------------------------------------- the netlist


def read_netlist(netlist_file: Path) -> dict[str, Any]:
    """``parts`` (reference -> value, fields, dnp) and ``nodes`` (net, reference, pin, name, type) of a kicadsexpr netlist."""
    from boardproof import write_layer
    from boardproof.sheet_editing import _components_of

    root = write_layer.load(netlist_file)

    def text(node: Any, tag: str) -> str:
        found = node.find_children(tag)
        return (found[0].get_string(0) or "") if found else ""

    parts = {c["ref"]: {"value": c["value"], "fields": c["fields"], "dnp": "dnp" in c["properties"]} for c in _components_of(root)}
    # kicad-cli 10 writes a pin's name with its number behind it: VBUS_A4
    nodes = [{"net": text(net, "name"), "reference": text(n, "ref"), "pin": text(n, "pin"),
              "name": text(n, "pinfunction").removesuffix("_" + text(n, "pin")), "type": text(n, "pintype")}
             for block in root.find_children("nets") for net in block.find_children("net") for n in net.find_children("node")]
    return {"parts": parts, "nodes": nodes}


def _dropped_pins(sheet: Any, symbol: Any, unit: str, listed: set[str]) -> list[str]:
    """The pins of a placed unit that cannot be matched with the netlist (``listed``: the part's pin numbers in it). kicad-cli drops
    the pins of a unit whose body is missing from the sheet's library symbol and still exits 0. Named are:

    * every pin the unit has in any body style, and every number the placed symbol lists (KiCad lists those of all units) that belongs
      to no other unit, when the netlist lacks it;
    * a pin the unit has only in the body style that is not placed, also when the netlist has its number: another unit can carry it;
    * the unit, when it has no body for its style.

    Not seen: a lost pin that is left only in the placed symbol's list while another pin has its number too, a pin without a
    number (empty or ~), and one that neither the library symbol nor the placed symbol mentions while the unit has a body
    or, for unit 1, no unit has one of its own."""
    from boardproof.pin_pad_check import _pins
    from boardproof.sheet_editing import _kids, _lib_symbol, netlist_numbers

    def numbers(written: set[str]) -> set[str]:  # kicad-cli writes a space as _ and expands a stack after that (measured, 10.0.9)
        return {pin for number in written - {"", "~"} for pin in netlist_numbers(number.replace(" ", "_"))}

    style = next((n.get_string(0) or "1" for tag in ("body_style", "convert") for n in _kids(symbol, tag)), "1")
    placed, other_style, other_units, bodies = set(), set(), set(), set()
    for body in _kids(_lib_symbol(sheet, symbol), "symbol"):
        _base, body_unit, body_style = ["", "", *(body.get_string(0) or "").rsplit("_", 2)][-3:]
        bodies.add((body_unit, body_style))
        kind = other_units if body_unit not in ("0", unit) else placed if body_style in ("0", style) else other_style
        kind.update(_pins(body))
    own = {p.get_string(0) or "" for p in _kids(symbol, "pin")}
    lost = numbers(placed | (own - other_units)) - listed | numbers(other_style) - numbers(placed)
    has_body = bool({(unit, style), (unit, "0")} & bodies)
    only_common = unit == "1" and all(u == "0" for u, _style in bodies)  # every pin in unit 0
    return sorted(lost) or ([] if has_body or only_common else [f"all of unit {unit}"])


def _outside_the_netlist(tree: Any, nodes: list[Mapping[str, str]]) -> tuple[dict[str, list[str]], list[dict[str, str]], set[str]]:
    """What the sheets hold and the netlist (``nodes``) does not: power symbols (Value -> references) and parts with pins that KiCad
    leaves out (excluded from the board, a ``#`` reference on a symbol without the power mark, a unit without a body). Third: the not-fitted references."""
    from boardproof import sheet_tree
    from boardproof.pin_pad_check import _pins
    from boardproof.sheet_editing import _lib_symbol

    symbols = {(tree.rel(file), sheet_tree._uuid(node)): (sheet_tree.parsed_sheet(tree, file), node)
               for file in tree.files for node in sheet_tree.parsed_sheet(tree, file).find_children("symbol")}
    power: dict[str, set[str]] = {}
    left_out: dict[str, dict[str, str]] = {}
    unfitted = set()
    pins: dict[str, set[str]] = {}
    for node in nodes:
        pins.setdefault(node["reference"], set()).add(node["pin"])
    for record in sheet_tree.placed_instances(tree):
        ref = record["ref"]
        if record["dnp"] == "yes":
            unfitted.add(ref)
        placed = symbols[(record["sheet"], record["uuid"])]
        lib = _lib_symbol(*placed)
        if not ref.startswith("#") and record["on_board"] == "yes":
            if lib is None:
                why = "its library symbol is missing from the sheet"
            elif lost := _dropped_pins(*placed, record["unit"], pins.get(ref, set())):
                why = (f"not every pin of it could be matched with the netlist ({', '.join(lost)}); "
                       "the library symbol in the sheet may not be whole, or its two body styles have different pins")
            else:
                continue
            left_out[ref] = {"reference": ref, "value": record["value"], "sheet": record["sheet"], "reason": why}
        elif lib is not None and lib.find_children("power"):
            power.setdefault(record["value"], set()).add(ref)
        elif lib is None or _pins(lib):  # an unreadable library symbol may have pins
            why = "a reference that starts with #, on a symbol not marked as a power symbol (an old power symbol can lack the mark)" if ref.startswith("#") else "excluded from the board"
            left_out[ref] = {"reference": ref, "value": record["value"], "sheet": record["sheet"], "reason": why}
    return {v: sorted(refs) for v, refs in power.items()}, [left_out[r] for r in sorted(left_out)], unfitted


def _order_numbers(fields: Mapping[str, str]) -> dict[str, str]:
    from boardproof.bom_lcsc import LCSC_FIELDS, MPN_FIELDS

    known = {n.lower() for n in (*LCSC_FIELDS, *MPN_FIELDS)}
    return {name: value.strip() for name, value in fields.items() if name.lower() in known and value.strip() not in ("", "~")}


# --------------------------------------------------------------------------- limits to pins


@dataclass(frozen=True)
class Bound:
    """One side of one limit: ``volts`` is the highest allowed value, on the low side with its sign turned."""

    volts: Decimal
    index: int  # in the caller's list


# (reference, pin) -> against -> (side, kind) -> Bound; side is "max_v" or "min_v"
Bounds = dict[tuple[str, str], dict[str, dict[tuple[str, str], Bound]]]


def _parts_of(spec: Mapping, where: str, parts: Mapping[str, dict]) -> list[str]:
    from boardproof.bom_lcsc import _lcsc_state

    if "reference" in spec:
        if spec["reference"] not in parts:
            raise LimitsError("not_found", f"{where}: kicad-cli's netlist has no part {spec['reference']!r}{spec_check.did_you_mean(spec['reference'], parts)}")
        return [spec["reference"]]
    wanted = spec["order_number"].strip().casefold()
    refs = [r for r, part in parts.items() if wanted in {v.casefold() for v in _order_numbers(part["fields"]).values()}]
    if not refs:
        known = {v for part in parts.values() for v in _order_numbers(part["fields"]).values()}
        raise LimitsError("not_found", f"{where}: no part has the order number {spec['order_number']!r}{spec_check.did_you_mean(spec['order_number'], known)}")
    for ref in refs:
        _number, state, fields = _lcsc_state(parts[ref]["fields"])
        if state == "conflict":
            raise LimitsError("order_number_conflict", f"{where}: {ref} has two different order numbers ({', '.join(fields or [])}), so it is not "
                                                       "known which part it is; name it by reference, or correct its fields")
    return refs


def assign(limits: list[Mapping], parts: Mapping[str, dict], pins: Mapping[str, Mapping[str, str]]) -> Bounds:
    """The limits per pin. ``pins``: reference -> pin number -> pin name. Refuses what does not exist and what is said twice."""
    out: Bounds = {}
    for i, spec in enumerate(limits):
        where = f"limits[{i}]"
        for ref in _parts_of(spec, where, parts):
            own = pins.get(ref, {})
            if spec["against"] == GROUND and GROUND in own:
                raise LimitsError("invalid_spec", f"{where}: {ref} has a pin numbered {GROUND!r}, so it is not known whether that pin or 0 V is meant")
            for pin in [*spec["pins"], *([] if spec["against"] == GROUND else [spec["against"]])]:
                if pin not in own:
                    named = [number for number, name in own.items() if name == pin]
                    hint = f" ({pin!r} is the name of pin {', '.join(named)}; give the number)" if named else spec_check.did_you_mean(pin, own)
                    raise LimitsError("pin_not_found", f"{where}: kicad-cli's netlist has no pin {pin!r} of {ref}{hint}")
            for pin in dict.fromkeys(spec["pins"]):
                if pin == spec["against"]:
                    raise LimitsError("invalid_spec", f"{where} gives pin {pin!r} of {ref} a limit against itself")
                held = out.setdefault((ref, pin), {}).setdefault(spec["against"], {})
                for side in ("max_v", "min_v"):
                    if side not in spec:
                        continue
                    key = (side, spec["kind"])
                    if key in held:
                        raise LimitsError("invalid_spec", f"limits[{held[key].index}] and {where} both give {side} ({spec['kind']}) of {ref} pin {pin} "
                                                          f"against {spec['against']}")
                    volts = _volts(spec[side])
                    held[key] = Bound(volts if side == "max_v" else -volts, i)
    for (ref, pin), groups in out.items():
        for held in groups.values():
            for side in ("max_v", "min_v"):
                lasting, pulse = held.get((side, "continuous")), held.get((side, "pulse"))
                if lasting and pulse and pulse.volts < lasting.volts:
                    raise LimitsError("invalid_spec", f"limits[{pulse.index}]: the pulse limit ({side}) of {ref} pin {pin} is tighter than the "
                                                      f"continuous one in limits[{lasting.index}]")
    return out


# --------------------------------------------------------------------------- voltages


Range = tuple["Decimal | None", "Decimal | None"]  # lowest, highest; None: not known


@dataclass(frozen=True)
class Reach:
    """How far a voltage goes to one side: ``sure`` at the least, ``worst`` at the most; None: not known."""

    sure: Decimal | None
    worst: Decimal | None


def _minus(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    return None if a is None or b is None else a - b


def reaches(net: Range, against: Range) -> tuple[Reach, Reach]:
    """(up, down) of ``net`` minus ``against``; down with its sign turned, so both are compared the same way."""
    lows, highs = _minus(net[0], against[0]), _minus(net[1], against[1])
    both = [v for v in (lows, highs) if v is not None]
    worst_up, worst_down = _minus(net[1], against[0]), _minus(against[1], net[0])
    return Reach(max(both, default=None), worst_up), Reach(-min(both) if both else None, worst_down)


def _narrowed(a: Reach, b: Reach) -> Reach:
    """What two true statements about one voltage say together."""
    sure, worst = ([v for v in pair if v is not None] for pair in ((a.sure, b.sure), (a.worst, b.worst)))
    return Reach(max(sure, default=None), min(worst, default=None))


def _against(volts: Decimal, reach: Reach) -> str:
    if reach.sure is not None and reach.sure > volts:
        return "exceeded"
    return "ok" if reach.worst is not None and reach.worst <= volts else "unknown"


def judge_side(side: str, reach: Reach, lasting: Bound | None, pulse: Bound | None) -> tuple[str, str]:
    """(result, reason) of one side of the limits against one reference; the reason is "" for ``ok``."""
    way = "above" if side == "max_v" else "below"
    not_known = ("the voltage on this side is not known (min_v missing, or no voltage for the reference)" if reach.worst is None
                 else "it depends on whether both nets peak at the same time; give the difference of the two nets in differences")
    if lasting is None:
        if pulse is not None and _against(pulse.volts, reach) == "exceeded":
            return "exceeded", f"{side}: beyond the pulse limit"
        if pulse is not None and pulse.volts < 0:  # it holds on the other side of the reference too
            return "unknown", f"{side}: only a pulse limit is given"
        if _against(_ZERO, reach) == "ok":  # it never goes to this side of the reference
            return "ok", ""
        if reach.worst is None:
            return "unknown", f"{side}: {not_known}"
        given = "only a pulse limit is given" if pulse else f"no {side} is given"
        return "unknown", f"{side}: the voltage goes or may go {way} the reference and {given}"
    result = _against(lasting.volts, reach)
    if result == "ok":
        return "ok", ""
    if result == "unknown":
        return "unknown", f"{side}: {not_known}"  # a pulse limit is never tighter (assign), so it cannot be exceeded here
    if pulse is None or _against(pulse.volts, reach) == "exceeded":
        return "exceeded", f"{side}: beyond the {'continuous' if pulse is None else 'pulse'} limit"
    return "unknown", f"{side}: beyond the continuous limit; a pulse limit is given, but the pulse length is not compared"


def _differences(specs: list[Mapping], volts: Mapping[str, Range]) -> dict[tuple[str, str], Range]:
    """(net, other net) -> the range of the difference, in both directions."""
    out: dict[tuple[str, str], Range] = {}
    for i, spec in enumerate(specs):
        a, b = spec["net"], spec["against_net"]
        if a == b or (a, b) in out:
            raise LimitsError("invalid_spec", f"differences[{i}] names {'one net twice' if a == b else f'the pair {a!r} and {b!r} again'}")
        low, high = _volts(spec.get("min_v")), _volts(spec["max_v"])
        up, down = reaches(volts.get(a, (None, None)), volts.get(b, (None, None)))
        for given, reach, key in ((high, up, "max_v"), (_minus(_ZERO, low), down, "min_v")):
            if given is None:
                continue
            if (reach.sure is not None and given < reach.sure) or (reach.worst is not None and given > reach.worst):
                raise LimitsError("invalid_spec", f"differences[{i}].{key} {spec[key]} does not fit the voltages given in nets for {a!r} and {b!r}")
        out[a, b] = (low, high)
        out[b, a] = (_minus(_ZERO, high), _minus(_ZERO, low))
    return out


# --------------------------------------------------------------------------- the answer


def _plain(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _judge_pin(node: Mapping, groups: Mapping[str, dict], limits: list[Mapping], volts: Mapping[str, Range],
               differences: Mapping[tuple[str, str], Range], nets_of: Mapping[tuple[str, str], set[str]]) -> dict[str, Any]:
    if not groups:
        return {"result": "unknown", "reasons": ["no limit is given for this pin"], "limits": []}
    result, reasons, shown = "ok", [], []
    for against, held in groups.items():
        named = GROUND if against == GROUND else f"pin {against}"
        entry: dict[str, Any] = {"against": against}
        nothing: Range = (None, None)
        if against == GROUND:
            up, down = reaches(volts[node["net"]], (_ZERO, _ZERO))
        else:
            others = nets_of[node["reference"], against]
            other = next(iter(others)) if len(others) == 1 else None
            entry["against_net"] = other
            if other is None:
                up, down = reaches(nothing, nothing)
                reasons.append(f"against {named}: the netlist has this pin number on several nets ({', '.join(sorted(others))})")
            elif other == node["net"]:
                up, down = reaches((_ZERO, _ZERO), (_ZERO, _ZERO))
            else:
                up, down = reaches(volts[node["net"]], volts.get(other, nothing))
                if (node["net"], other) in differences:
                    given = reaches(differences[node["net"], other], (_ZERO, _ZERO))
                    up, down = _narrowed(up, given[0]), _narrowed(down, given[1])
                elif other not in volts:
                    reasons.append(f"against {named}: no voltage is given for its net {other!r}; add it to nets (voltage_only) or to differences")
        for index in sorted({b.index for b in held.values()}):
            spec = limits[index]
            entry.setdefault("given", []).append({k: spec[k] for k in ("kind", "max_v", "min_v", "source") if k in spec})
        entry["highest_v"], entry["lowest_v"] = _plain(up.worst), _plain(_minus(_ZERO, down.worst))
        shown.append(entry)
        for side, reach in (("max_v", up), ("min_v", down)):
            one, reason = judge_side(side, reach, held.get((side, "continuous")), held.get((side, "pulse")))
            if reason:
                reasons.append(f"against {named}: {reason}")
            result = max(result, one, key=_RANK.__getitem__)
    return {"result": result, "reasons": reasons, "limits": shown}


def analyse(netlist: Mapping[str, Any], nets: list[Mapping], limits: list[Mapping], differences: list[Mapping],
            power: Mapping[str, list[str]], left_out: list[dict[str, str]], unfitted: set[str]) -> dict[str, Any]:
    """The answer without paging: ``nets`` and every pin row in ``rows``."""
    parts, nodes = netlist["parts"], netlist["nodes"]
    known = {n["net"] for n in nodes}
    for where, name in [*((f"nets[{i}]", s["net"]) for i, s in enumerate(nets)),
                        *((f"differences[{i}]", s[k]) for i, s in enumerate(differences) for k in ("net", "against_net"))]:
        if name not in known:
            raise LimitsError("not_found", f"{where}: kicad-cli's netlist has no net {name!r} with a pin on it{spec_check.did_you_mean(name, known)}; "
                                           "names carry the sheet path, a label SW on the root sheet is '/SW'")
    pins: dict[str, dict[str, str]] = {}
    nets_of: dict[tuple[str, str], set[str]] = {}
    for n in nodes:
        pins.setdefault(n["reference"], {})[n["pin"]] = n["name"]
        nets_of.setdefault((n["reference"], n["pin"]), set()).add(n["net"])
    bounds = assign(limits, parts, pins)
    volts: dict[str, Range] = {s["net"]: (_volts(s.get("min_v")), _volts(s["max_v"])) for s in nets}
    between = _differences(differences, volts)
    rows, summary, used = [], [], set()
    for spec in nets:
        if spec.get("voltage_only"):
            continue
        own = []
        for node in nodes:
            if node["net"] != spec["net"]:
                continue
            part = parts[node["reference"]]
            groups = bounds.get((node["reference"], node["pin"]), {})
            used |= {b.index for held in groups.values() for b in held.values()}
            row = {"net": spec["net"], "reference": node["reference"], "value": part["value"], "order_numbers": _order_numbers(part["fields"]),
                   "pin": node["pin"], "name": node["name"], "type": node["type"], **_judge_pin(node, groups, limits, volts, between, nets_of)}
            if "min_v" not in spec and row["result"] == "ok":
                row["result"], row["reasons"] = "unknown", ["no min_v is given for the net"]
            if part["dnp"] or node["reference"] in unfitted:
                row["not_fitted"] = True
            own.append(row)
        counts = Counter(r["result"] for r in own)
        result = max((r["result"] for r in own), key=_RANK.__getitem__)
        reasons = []
        if "min_v" not in spec:
            reasons.append("no min_v is given for this net, so its low side is not known and no pin on it can be ok, whatever limits are given")
        if left_out:
            reasons.append("a part with pins is not in the netlist (parts_not_in_netlist), and it may be on this net")
            result = max(result, "unknown", key=_RANK.__getitem__)
        summary.append({"net": spec["net"], "result": result, "pins": len(own), **{k: counts[k] for k in ("exceeded", "unknown", "ok")},
                        "power_symbols": power.get(spec["net"], []), **({"reasons": reasons} if reasons else {})})
        rows += own
    rows.sort(key=lambda r: -_RANK[r["result"]])  # stable: the netlist's order inside a result
    results = {n["result"] for n in summary}
    asked = {n["net"] for n in summary}
    return {
        "status": "findings" if "exceeded" in results else "incomplete" if "unknown" in results else "none_found",
        "note": NOTE,
        "nets": summary,
        "parts_not_in_netlist": left_out,
        "other_power_symbols": sorted(set(power) - asked),
        "order_number_parts": [
            {"limit": i, "order_number": spec["order_number"], "parts": [
                {"reference": ref, "value": parts[ref]["value"], "footprint": parts[ref]["fields"].get("Footprint", ""),
                 "order_numbers": _order_numbers(parts[ref]["fields"])}
                for ref in _parts_of(spec, f"limits[{i}]", parts)]}
            for i, spec in enumerate(limits) if "order_number" in spec],
        "limits_not_used": [i for i in range(len(limits)) if i not in used],
        "rows": rows,
    }


def check(sch_path: str, nets: Any, limits: Any = None, differences: Any = None, root_sch: str | None = None,
          offset: int = 0, max_pins: int = 100) -> dict[str, Any]:
    from boardproof import sheet_authoring, spice_compare
    from boardproof.sheet_authoring import SheetAuthoringError

    try:
        _check_specs(nets, limits, differences)
        if offset < 0 or not 1 <= max_pins <= MAX_PINS:
            raise LimitsError("invalid_spec", f"offset must be 0 or more and max_pins from 1 to {MAX_PINS}")
        file = Path(sch_path)
        if not file.is_file():
            raise SheetAuthoringError("file_not_found", f"sheet not found: {file}")
        tree, netlist = spice_compare.project_netlist(file, root_sch, read_netlist)
        out = analyse(netlist, list(nets), list(limits or []), list(differences or []), *_outside_the_netlist(tree, netlist["nodes"]))
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)
    except (LimitsError, spice_compare.SpiceCompareError) as exc:
        return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc)}
    rows = out.pop("rows")
    items = rows[offset:offset + max_pins]
    return {**out, "pins": {"count": len(rows), "offset": offset, "listed": len(items), "items": items}}
