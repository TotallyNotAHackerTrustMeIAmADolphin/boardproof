"""find_floating_connections: a short structured list of floating connections in a schematic (issue 460 item 10).
Read-only.

Reads the ``(nets ...)`` of ``kicad-cli sch export netlist --format kicadsexpr`` (every pin of a placed part is a
node, one node per pad number; a pin on no wire is an ``unconnected-(...)`` net, with several nodes of one
part when the pin has stacked pads). Power symbols and PWR_FLAG are not netlist nodes,
so they never count as a pin or as a driver. Unknown data (no nets, a node without pintype, an unannotated
reference, an export failure) is incomplete, never none_found.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from boardproof import write_layer

PASSIVE_PREFIXES = ("R", "C", "L", "D", "F", "FB")
DRIVERS = ("power_out", "output", "bidirectional", "passive", "tri_state")
RULES = {
    "single_node_nets": "a net whose pins all belong to one part only (stacked pads of one pin give several nodes); a net whose "
    "pintypes all carry no_connect (an NC flag or NC pin) is not listed",
    "floating_two_pin_parts": "a part with exactly two pins (only stacked pins sharing a pinfunction name on one net "
    "are grouped; a multi-pad pin, whose pads KiCad names <name>_<pad>, counts per pad), or a reference prefix of " + ", ".join(PASSIVE_PREFIXES)
    + ", with a pin on a single-node net (no_connect pins included)",
    "unfed_power_inputs": "a power_in pin whose net has no pin of type " + ", ".join(DRIVERS)
    + " on another part; a passive pin (a decoupling cap) counts as a driver (power symbols and PWR_FLAG are not in the netlist and do not drive)",
}


def _atom(node: Any, tag: str) -> str:
    found = node.find(tag)
    return str(found.children[0].value) if found is not None and found.children else ""


def _prefix(ref: str) -> str:
    return ref.rstrip("0123456789")


def analyse(netlist: Any) -> dict:
    """``netlist``: a parsed kicadsexpr netlist root."""
    nets: list[tuple[str, list[dict]]] = []
    incomplete: list[dict] = []
    for block in netlist.find_children("nets"):
        for net in block.find_children("net"):
            name, nodes = _atom(net, "name"), []
            for n in net.find_children("node"):
                node = {"ref": _atom(n, "ref"), "pin": _atom(n, "pin"), "pintype": _atom(n, "pintype"),
                        "function": _atom(n, "pinfunction")}
                if not node["ref"] or node["ref"].endswith("?"):
                    incomplete.append({"net": name, **node, "reason": "unannotated_reference"})
                elif not node["pintype"]:
                    incomplete.append({"net": name, **node, "reason": "pintype_missing"})
                nodes.append(node)
            nets.append((name, nodes))
    if not nets:
        incomplete.append({"reason": "no_nets_in_netlist"})
    pins_of: dict[str, dict[tuple[str, str], str]] = {}  # ref -> (net, pinfunction or pad) -> first pad: stacked pins sharing a function name are one pin
    for name, nodes in nets:
        for n in nodes:
            pins_of.setdefault(n["ref"], {}).setdefault((name, n["function"] or n["pin"]), n["pin"])
    single = {name: nodes for name, nodes in nets if nodes and len({n["ref"] for n in nodes}) == 1}
    single_node_nets = [{"net": name, "ref": nodes[0]["ref"], "pins": [n["pin"] for n in nodes],
                         "pintypes": sorted({n["pintype"] for n in nodes})}
                        for name, nodes in single.items() if not all("no_connect" in n["pintype"] for n in nodes)]
    floating = []
    for ref, pins in sorted(pins_of.items()):
        if len(pins) == 2 or _prefix(ref) in PASSIVE_PREFIXES:
            loose = [{"pin": pad, "net": name} for (name, _f), pad in pins.items() if name in single]
            if loose:
                floating.append({"ref": ref, "floating_pins": loose})
    unfed = []
    for name, nodes in nets:
        for n in nodes:
            if n["pintype"].split("+")[0] == "power_in" and not any(
                    o["ref"] != n["ref"] and o["pintype"].split("+")[0] in DRIVERS for o in nodes):
                unfed.append({"net": name, "ref": n["ref"], "pin": n["pin"]})
    found = single_node_nets or floating or unfed
    return {"status": "incomplete" if incomplete else "findings" if found else "none_found", "rules": RULES,
            "single_node_nets": single_node_nets, "floating_two_pin_parts": floating, "unfed_power_inputs": unfed,
            "incomplete": incomplete,
            "summary": {"nets": len(nets), "parts": len(pins_of), "single_node_nets": len(single_node_nets),
                        "floating_two_pin_parts": len(floating), "unfed_power_inputs": len(unfed)}}


def check(sch_path: str) -> dict:
    """The whole project from its root sheet ``sch_path`` (kicad-cli walks the sub-sheets). Writes nothing."""
    from boardproof import kicad_cli

    if not Path(sch_path).is_file():
        return {"status": "incomplete", "reason": f"schematic not found: {sch_path}", "rules": RULES}
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof-floating-") as tmp:
            parsed = write_layer.load(kicad_cli.export_netlist(sch_path, Path(tmp) / "netlist.net"))
    except Exception as exc:  # an unreadable schematic is incomplete, never clean
        return {"status": "incomplete", "reason": f"{type(exc).__name__}: {exc}", "rules": RULES}
    out = analyse(parsed)
    try:
        left = _parts_left_out(sch_path, parsed)
    except Exception as exc:  # what was left out is then unknown: never a clean answer
        out["status"] = "incomplete"
        out["incomplete"].append({"reason": f"parts_left_out_unknown: {type(exc).__name__}: {exc}"})
    else:
        if left:
            out["parts_not_in_netlist"] = left
    return out


def _parts_left_out(sch_path: str, netlist: Any) -> list[dict]:
    """The parts the sheets hold and KiCad's netlist does not (kept off the board, among others), so that no count here is
    taken for the whole schematic (issue 836). The further top-level sheets the netlist covers are read too."""
    from boardproof import net_voltage_limits, sheet_tree, whole_sheets

    nodes = [{"reference": _atom(n, "ref"), "pin": _atom(n, "pin")}
             for block in netlist.find_children("nets") for net in block.find_children("net") for n in net.find_children("node")]
    tree = sheet_tree.walk(Path(sch_path))
    if tree.problems:
        raise ValueError("; ".join(tree.problems))
    project = whole_sheets.read_project(tree)  # the one question, its check of the list included (issue 843)
    if project.not_read:
        raise ValueError(project.unread_reason)
    return net_voltage_limits.outside_the_netlist(project.tree, nodes)[1]
