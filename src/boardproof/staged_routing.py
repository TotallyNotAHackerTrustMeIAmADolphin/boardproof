"""The parts of ``propose_staged_freerouting`` that need no router: the DSN class split, the judgement of a
stage by ``kicad-cli`` DRC, the open counts and the pads a rule area shuts off (issue 766).

Freerouting 2.5.0 skips whole net classes (``--router.autorouter.ignore_net_classes``), never single nets, so
every net stays in the DSN and the nets not asked for move into copies of their class with tool-made names.
Measured on issue 766: the skipped copper keeps its clearance only when the ``class_class`` rules are copied
too, and the SMD fanout stage ignores the filter, so a split run switches it off.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import courtyard_area, drc_compare, muted_checks, raw_geometry, report_nets

SKIP_PREFIX = "boardproof_skip_"
# A violation of these types that the starting board did not have refuses the proposal, whatever its severity.
CLEARANCE_TYPES = ("clearance", "shorting_items", "tracks_crossing", "hole_clearance", "copper_edge_clearance",
                   "zones_intersect")
UNNAMED_NET = "(no single net)"


class SplitRefused(ValueError):
    """The DSN holds a form the class split does not read, or lacks a net that was asked for."""


@dataclass
class _Node:
    first: int
    after: int = 0
    items: list[Any] = field(default_factory=list)  # _Node, or an atom as (start, end)


def _tree(text: str) -> _Node:
    top = _Node(0, len(text))
    stack = [top]
    # ``(string_quote ")`` names the quote character: that one quote opens no string
    for m in re.finditer(r'(?<=string_quote )"|"[^"]*"|\(|\)|[^\s()"]+|"', text):
        token = m.group(0)
        if token == "(":
            node = _Node(m.start())
            stack[-1].items.append(node)
            stack.append(node)
        elif token == ")":
            if len(stack) == 1:
                raise SplitRefused("the DSN has a ')' too many")
            stack.pop().after = m.end()
        else:
            if token == '"' and not text[: m.start()].endswith("string_quote "):
                raise SplitRefused("the DSN has a string that does not end")
            stack[-1].items.append((m.start(), m.end()))
    if len(stack) != 1:
        raise SplitRefused("the DSN ends inside a list")
    return top


def _atoms(text: str, node: _Node) -> list[str]:
    """The atoms of ``node`` in front of its first list, as written."""
    out = []
    for item in node.items:
        if isinstance(item, _Node):
            break
        out.append(text[item[0]:item[1]])
    return out


def _lists(text: str, node: _Node, head: str | None = None) -> list[_Node]:
    return [n for n in node.items if isinstance(n, _Node) and (head is None or _atoms(text, n)[:1] == [head])]


def _name(atom: str) -> str:
    return atom[1:-1] if len(atom) > 1 and atom.startswith('"') else atom


def _class_class(text: str, node: _Node) -> tuple[str, str, str]:
    """``(class A, class B, clearance)`` of one ``class_class`` in the only form the split copies."""
    lists = _lists(text, node)
    if len(node.items) == 3 and [_atoms(text, n)[:1] for n in lists] == [["classes"], ["rule"]]:
        names, rule = _atoms(text, lists[0])[1:], _lists(text, lists[1])
        if len(names) == 2 and len(lists[1].items) == 2 and len(rule) == 1:
            clearance = _atoms(text, rule[0])
            if len(clearance) == 2 and clearance[0] == "clearance" and len(rule[0].items) == 2:
                return names[0], names[1], clearance[1]
    raise SplitRefused(f"the DSN has a class_class rule in a form that is not read: {text[node.first:node.after]!r}")


def split_classes(text: str, targets: set[str]) -> tuple[str, list[str]]:
    """``(dsn, ignored class names)``: every class member not in ``targets`` moved into a copy of its class
    (same circuit and rule) named ``boardproof_skip_<n>``, and each ``class_class`` rule repeated for the copies.
    Only class member lists and added rules differ from ``text``. Raises ``SplitRefused`` for anything not read."""
    pcbs = _lists(text, _tree(text), "pcb")
    networks = _lists(text, pcbs[0], "network") if len(pcbs) == 1 else []
    if len(networks) != 1:
        raise SplitRefused("the DSN does not hold exactly one network")
    network = networks[0]
    nets: list[str] = []
    classes: list[_Node] = []
    pairs: list[tuple[str, str, str]] = []
    for child in _lists(text, network):
        atoms = _atoms(text, child)
        kind = atoms[0] if atoms else ""
        if kind == "net" and len(atoms) == 2:
            nets.append(_name(atoms[1]))
        elif kind == "class" and len(atoms) >= 2 and _lists(text, child):
            classes.append(child)
        elif kind == "class_class":
            pairs.append(_class_class(text, child))
        else:
            raise SplitRefused(f"the DSN's network holds a form that is not read: {text[child.first:child.first + 80]!r}")
    if missing := sorted(targets - set(nets)):
        raise SplitRefused(f"net(s) not in the DSN's network: {missing}")
    members = Counter(_name(a) for c in classes for a in _atoms(text, c)[2:])
    if wrong := sorted(n for n in nets if members[n] != 1):
        raise SplitRefused(f"net(s) not in exactly one DSN class, so they cannot be skipped: {wrong}")
    names = [_name(_atoms(text, c)[1]).lower() for c in classes]
    if len(set(names)) != len(names) or any(n.startswith(SKIP_PREFIX) for n in names):
        raise SplitRefused(f"the DSN's class names are not distinct, or one starts with {SKIP_PREFIX!r}: {names}")

    edits: list[tuple[int, int, str]] = []
    copies: dict[str, str] = {}
    for index, node in enumerate(classes):
        atoms = _atoms(text, node)
        name, listed = atoms[1], atoms[2:]
        skipped = [a for a in listed if _name(a) not in targets]
        if not skipped:
            continue
        copy = f"{SKIP_PREFIX}{index}"
        copies[name] = copy
        kept = [a for a in listed if _name(a) in targets]
        body = text[_lists(text, node)[0].first:node.after]
        edits.append((node.first, node.after,
                      f"{' '.join([f'(class {name}', *kept])}\n      {body}\n"
                      f"    {' '.join([f'(class {copy}', *skipped])}\n      {body}"))
    rules = []
    for a, b, clearance in pairs:
        for x in dict.fromkeys((a, copies.get(a, a))):
            for y in dict.fromkeys((b, copies.get(b, b))):
                if (x, y) != (a, b):
                    rules.append(f"\n    (class_class (classes {x} {y}) (rule (clearance {clearance})))")
    if rules:
        last = _lists(text, network)[-1].after
        edits.append((last, last, "".join(rules)))
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text, sorted(copies.values())


# --- the judgement of a stage, from kicad-cli's report -------------------------------------------


def require_whole_lists(report: dict, pcb: Path, kinds: tuple[str, ...] | None = None) -> None:
    """Raise ``checkpoint.Failed`` when a list the judgement or the open counts read is at KiCad's limit
    (``drc_compare.refuse_cut_lists``): the error kinds, or the clearance findings and ``kinds``."""
    if kinds is None:
        drc_compare.refuse_cut_lists(report, pcb)
    drc_compare.refuse_cut_lists(report, pcb, kinds=kinds or (*CLEARANCE_TYPES, "unconnected_items"))


def drc_blind_spots(pcb: Path, report: dict, drc: Any) -> tuple[list[str], dict | None]:
    """``(reasons, short_report)``: why ``kicad-cli`` DRC of ``pcb`` may stay silent about copper, as
    ``verify_board`` judges it (issue 591), and the report of its extra run for shorts at any clearance (None when
    the project needs none). ``report`` is the plain DRC report of ``pcb``. No second judgement: these are the
    gate's own functions. The extra run refills the zones here, because a stage's board has stale fills."""
    from boardproof import verify_board  # it imports checkpoint and much else

    current = verify_board._current_rules(pcb, verify_board._ignored_keys(report))
    raw = verify_board._dru_raw(pcb)
    loading = None
    if verify_board._short_run_needed(pcb, raw):
        def refilled(path: Any, **flags: Any) -> dict:
            return drc(path, **{**flags, "refill_zones": True})

        loading = verify_board._short_run(pcb, raw, verify_board._Progress(None), refilled)
    reasons = muted_checks.judge(current, [report], raw, verify_board._text_variables(pcb), loading)[1]
    short_report = (loading or {}).get("report")
    if loading is not None and short_report is None:
        reasons = [*reasons, f"the run for shorts at any clearance gave no report ({loading.get('reason')})"]
    return reasons, short_report


def shorts_of(short_report: dict | None) -> dict:
    """The shorts of the extra run, in the form ``new_problems`` compares."""
    return {"violations": [{**v, "severity": "error"} for v in (short_report or {}).get("violations", [])
                           if muted_checks.is_short(v)]}


def _violation_key(violation: dict) -> tuple:
    """Type and items by text and position: a pad without a uuid in the file gets a new one per run."""
    return (str(violation.get("type")), tuple(sorted(
        (str(item.get("description")), str((item.get("pos") or {}).get("x")), str((item.get("pos") or {}).get("y")))
        for item in violation.get("items", []))))


def new_problems(before: dict, after: dict) -> list[dict]:
    """The violations of ``after`` that ``before`` lacks and that are errors or clearance findings."""
    old = Counter(_violation_key(v) for v in before["violations"])
    found = []
    for violation in after["violations"]:
        key = _violation_key(violation)
        if old[key]:
            old[key] -= 1
        elif violation.get("severity") == "error" or violation.get("type") in CLEARANCE_TYPES:
            found.append({"type": violation.get("type"), "severity": violation.get("severity"),
                          "description": violation.get("description"),
                          "items": [i.get("description") for i in violation.get("items", [])]})
    return found


def open_counts(report: dict, root: Any) -> dict:
    """``{"open_total", "open_by_net"}``: ``kicad-cli``'s unconnected items, by the net the report names."""
    names = report_nets.BoardNets.of_board(root)
    by_net = Counter(names.of_entry(entry) or UNNAMED_NET for entry in report["unconnected_items"])
    return {"open_total": len(report["unconnected_items"]), "open_by_net": dict(sorted(by_net.items()))}


def open_items(report: dict, root: Any, nets: set[str]) -> list[dict]:
    """Each unconnected item of ``kicad-cli`` on one of ``nets`` (or on no single net), with the pads and other
    items the report names at its ends."""
    names = report_nets.BoardNets.of_board(root)
    found = []
    for entry in report["unconnected_items"]:
        net = names.of_entry(entry)
        if net is None or net in nets:
            found.append({"net": net or UNNAMED_NET, "items": [i.get("description") for i in entry.get("items", [])]})
    return found


def pads_in_keepouts(root: Any, nets: set[str]) -> list[dict]:
    """The SMD pads of ``nets`` whose whole copper lies inside a rule area that forbids tracks on their layer."""
    import shapely

    copper = raw_geometry.copper_stack(root)
    zones = [z for z in root.children if not z.is_atom and z.name == "zone"]
    footprints = [f for f in root.children if not f.is_atom and f.name == "footprint"]
    zones += [z for fp in footprints for z in fp.children if not z.is_atom and z.name == "zone"]
    areas = []
    for node, geo in zip(zones, raw_geometry.read_zones(root), strict=True):
        keep = node.find("keepout")
        rule = keep.find("tracks") if keep is not None else None
        if rule is None or not rule.values or str(rule.values[0]) != "not_allowed":
            continue
        area = courtyard_area.polygon(courtyard_area.ring(geo.outline))
        if area is None:
            raise raw_geometry.RawGeometryError("the outline of a rule area that forbids tracks cannot be read")
        areas.append((set(raw_geometry.zone_copper_layers(geo.layers, copper)), area))
    table = raw_geometry.net_table(root)
    found = []
    for node, footprint in zip(footprints, raw_geometry.read_footprints(root), strict=True):
        pads = [p for p in node.children if not p.is_atom and p.name == "pad"]
        for pad_node, pad in zip(pads, footprint.pads, strict=True):
            if pad.kind != "smd" or raw_geometry.child(pad_node, "net") is None:
                continue
            net = raw_geometry.net_name(pad_node, table)
            if net not in nets:
                continue
            owner = f"{footprint.reference}.{pad.number}"
            outline = shapely.Polygon(raw_geometry.pad_ring(pad, owner))
            for layer in sorted(raw_geometry.node_copper_layers(pad_node, copper)):
                if any(layer in on and area.covers(outline) for on, area in areas):
                    found.append({"pad": owner, "net": net, "layer": layer,
                                  "reason": f"the pad lies wholly inside a rule area that forbids tracks on {layer}, "
                                            "so no track may reach it on that layer"})
    return found
