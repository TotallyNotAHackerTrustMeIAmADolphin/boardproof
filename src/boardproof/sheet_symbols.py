"""move_sheet_symbols and rename_sheet: change a sheet symbol that already exists (build ticket 524).

``add_sheet_symbols`` places a sheet symbol and ``move_sheet_pins`` moves its pins, but nothing moved, resized or
renamed the symbol itself, so an imported root sheet with blocks off the page had to be edited by script. Two batch
tools on the parent sheet:

- ``move_sheet_symbols``: position, size and the positions of the name and file texts. The pins keep their side and
  their distance along the edge; a pin on the right or bottom edge follows that edge when the size changes. Wiring that
  ends only on pins moved by one and the same step (a stub with its label) moves whole; of any other wiring only the
  ends on the moved pins follow (``wire_mode``).
- ``rename_sheet``: the Sheetname, with the nets whose name changes as kicad-cli lists them before and after, and the
  sheet's name in the list of the project file (``sheet_list``, issue 701).

Both run on ``sheet_editing.run`` (scratch copy, kicad-cli netlist before and after, staged check of every node the
call did not select, verified write). Of the sheets only the parent is written and locked, so a call never waits for a sheet
above its own parent (the rule in ``sheet_pins._run``). On top of the netlist comparison, which sees only nets with
symbol pins:

- ``_groups``: what is joined on the parent sheet by geometry (coincident points; a label, junction or directive label on
  the body of a wire or bus, a bus entry on the body of a bus), before and after. Any difference is a connectivity change;
- ``_crossings``: anything else on the body of a wire or bus looks connected and is not, unless a junction sits there; a
  new one is refused;
- the ERC census: more violations of a type than the project had are refused (it counts per type and severity). Only the
  types for loose ends are let through, and only with a connectivity change the caller allowed.

The name of a net is KiCad's choice among its drivers, so a rename can also change which sheet names a net that joins
two sheets. KiCad also spells a sheet name its own way (escape words, text variables, expressions). ``rename_sheet`` therefore
reads the net names and the sheet paths from kicad-cli's netlist, before and after, and never predicts them; its proof is
that the groups of pins are the same and that kicad-cli lists every sheet as before but the renamed ones under their new name.
"""

from __future__ import annotations

import copy
import json
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import kicad_cli, pin_wiring, sheet_authoring, sheet_editing as se, sheet_list, sheet_pins, sheet_rename, sheet_tree, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

GRID = sheet_authoring.GRID
WIRE_MODES = ("drag", "elbow", "leave")
MAX_LISTED = se.MAX_LISTED
_MOVE_KEYS = {"sheet", "uuid", "to", "offset", "width", "height", "name_at", "file_at"}
_POINT_TAGS = (*se.LABEL_TAGS, "netclass_flag", "junction", "no_connect")
_TEXT_KEYS = {"name_at": sheet_tree.SHEET_NAME_KEYS, "file_at": sheet_tree.SHEET_FILE_KEYS}

Point = tuple[float, float]


# --------------------------------------------------------------------------- what is joined on the sheet


def _lines(root: SExp) -> dict[tuple, SExp]:
    """Every wire and bus by identity. Counted per kind, so a wire the call appends leaves every other identity as it was."""
    return {(tag, se._uuid(node), i): node for tag in ("wire", "bus") for i, node in enumerate(se._kids(root, tag))}


def _joins_body(item: str, line: str) -> bool:
    """Whether KiCad joins an item to the middle of a wire or bus: a bus entry only to a bus (measured, kicad-cli 10.0.9)."""
    return item in (*se.LABEL_TAGS, "netclass_flag", "junction") or (item == "bus_entry" and line == "bus")


def _items(root: SExp) -> dict[tuple, tuple[SExp, list[Point]]]:
    """Every connectable item of the sheet but the wires: identity -> (node, its points)."""
    out: dict[tuple, tuple[SExp, list[Point]]] = {}
    for symbol in se._kids(root, "symbol"):
        for i, pin in enumerate(se.pin_positions(root, symbol)):
            out[("symbol_pin", se._uuid(symbol), pin["number"], i)] = (symbol, [(pin["x"], pin["y"])])
    for sheet in se._kids(root, "sheet"):
        for i, pin in enumerate(se._kids(sheet, "pin")):
            out[("sheet_pin", se._uuid(sheet), se._uuid(pin), i)] = (pin, [se._at(pin)[:2]])
    for tag in _POINT_TAGS:
        for i, node in enumerate(se._kids(root, tag)):
            out[(tag, se._uuid(node), i)] = (node, [se._at(node)[:2]])
    for i, node in enumerate(se._kids(root, "bus_entry")):
        x, y, _a = se._at(node)
        size = node.find_children("size")[0]
        out[("bus_entry", se._uuid(node), i)] = (node, [(x, y), (x + size.get_float(0), y + size.get_float(1))])
    return out


def _groups(root: SExp) -> dict[tuple, frozenset]:
    """Identity -> the identities joined with it on this sheet by geometry, itself included."""
    items = {key: points for key, (_n, points) in _items(root).items()}
    lines = {key: se._wire_ends(node) for key, node in _lines(root).items()}
    parent: dict[tuple, tuple] = {k: k for k in (*items, *lines)}

    def find(key: tuple) -> tuple:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    points = [(p, k) for k, pts in items.items() for p in pts] + [(p, k) for k, ends in lines.items() for p in (ends[0], ends[-1])]
    points.sort(key=lambda e: e[0])
    for i, (p, key) in enumerate(points):
        for q, other in points[i + 1:]:
            if q[0] - p[0] > se.TOL:
                break
            if se._same(p, q):
                parent[find(key)] = find(other)
    for key, pts in items.items():
        for line, ends in lines.items():
            if _joins_body(key[0], line[0]) and any(se._segment_contains(ends[0], ends[-1], p) for p in pts):
                parent[find(key)] = find(line)
    members: dict[tuple, set] = {}
    for key in parent:
        members.setdefault(find(key), set()).add(key)
    return {key: frozenset(group) for group in members.values() for key in group}


def _crossings(root: SExp) -> dict[tuple, Point]:
    """``(line, item) -> point`` for every item on the body of a wire or bus that KiCad does not join there (measured for pins
    and wire ends, issue 529). A junction on the point joins them (measured for a pin and for a bus entry), so ``_groups`` judges
    that case. By identity, so a crossing that moves whole is not new."""
    lines = {key: (se._wire_ends(node)[0], se._wire_ends(node)[-1]) for key, node in _lines(root).items()}
    items = _items(root)
    junctions = [pts[0] for key, (_n, pts) in items.items() if key[0] == "junction"]
    others = [(("end", *key, i), p) for key, ends in lines.items() for i, p in enumerate(ends)] + [(key, p) for key, (_n, pts) in items.items() for p in pts]
    found = {}
    for line, (a, b) in lines.items():
        for key, p in others:
            if key[1:4] == line or _joins_body(key[0], line[0]) or se._same(p, a) or se._same(p, b) or not se._segment_contains(a, b, p):
                continue
            if not any(se._same(p, q) for q in junctions):
                found[(line, key)] = p
    return found


def _named(items: dict[tuple, tuple[SExp, list[Point]]], key: tuple) -> dict[str, Any]:
    """An identity of ``_groups`` in words."""
    if key[0] in ("wire", "bus"):
        return {"kind": key[0], "uuid": key[1]}
    node, points = items[key]
    entry: dict[str, Any] = {"kind": key[0], "at": se._round_pt(*points[0])}
    if key[0] == "symbol_pin":
        return {**entry, "reference": se._ref(node), "pin": key[2]}
    if key[0] in ("sheet_pin", *se.LABEL_TAGS):
        entry["text"] = node.get_string(0)
    return {**entry, "uuid": se._uuid(node)}


def _group_changes(old: SExp, new: SExp, added: set[str]) -> list[dict[str, Any]]:
    """The groups of the sheet that came apart or were joined; the wires the call added do not count as members."""
    def groups(root: SExp) -> set[frozenset]:
        return {g for g in (frozenset(k for k in group if k[1] not in added) for group in _groups(root).values()) if g}

    before, after = groups(old), groups(new)
    changes = []
    for kind, mine, theirs, items in (("wiring_split", before - after, after, _items(old)), ("wiring_joined", after - before, before, _items(new))):
        for group in sorted(mine, key=sorted):
            parts = [sorted(group & other) for other in theirs if group & other]
            if len(parts) > 1:
                changes.append({"type": kind, "parts": [[_named(items, k) for k in part[:5]] for part in sorted(parts)[:5]]})
    if before != after and not changes:  # an item lost or gained: never silent
        changes.append({"type": "wiring_changed", "parts": []})
    return changes


# --------------------------------------------------------------------------- move_sheet_symbols: the plan


def _snapped(value: float) -> float:
    return se._r(round(value / GRID) * GRID)


def _step(old: float, want: float, pins: list[float]) -> float:
    """The new corner coordinate: where it is when that is what was asked; a whole number of grid steps away when a pin is on
    the grid (so it stays on it, also under a corner that is not); else on the grid itself."""
    if abs(want - old) <= se.TOL:
        return old
    if any(abs(p - _snapped(p)) <= se.TOL for p in pins):
        return se._r(old + _snapped(want - old))
    return _snapped(want)


def _pair(value: Any, where: str) -> Point | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 2 or not all(se.is_mm(v) for v in value):
        raise SheetAuthoringError("invalid_spec", f"{where} must be [x, y] in mm (finite, within {se.MAX_MM:g}), got {value!r}")
    return float(value[0]), float(value[1])


def _length(value: Any, where: str) -> float | None:
    if value is None:
        return None
    if not se.is_mm(value) or value < GRID:
        raise SheetAuthoringError("invalid_spec", f"{where} must be a number of mm, at least {GRID}, got {value!r}")
    return float(value)


def _text(sheet: SExp, key: str, where: str) -> SExp:
    found = [p for p in se._kids(sheet, "property") if sheet_tree.property_parts(p)[0] in _TEXT_KEYS[key]]
    if len(found) != 1:
        raise SheetAuthoringError("invalid_spec", f"{where}: the sheet symbol has {len(found)} {_TEXT_KEYS[key][0]} fields, not one; nothing was written")
    return found[0]


def _specs(root: SExp, value: Any, what: str, allowed: set[str]) -> list[tuple[str, dict, SExp]]:
    """(where, spec, sheet symbol) per item; a symbol named twice is refused."""
    if not isinstance(value, list) or not value or not all(isinstance(v, dict) for v in value):
        raise SheetAuthoringError("invalid_spec", f"{what} must be a non-empty list of objects with the keys {sorted(allowed)}")
    out: list[tuple[str, dict, SExp]] = []
    for i, spec in enumerate(value):
        where = f"{what}[{i}]"
        sheet_pins._only_keys(spec, allowed, where)
        node = sheet_pins._find_sheet(root, spec, where)
        if not se._uuid(node) or sum(se._uuid(s).lower() == se._uuid(node).lower() for s in se._kids(root, "sheet")) > 1:
            raise SheetAuthoringError("invalid_spec", f"{where}: the sheet symbol has no uuid of its own, so the change cannot be checked; nothing was written")
        if any(node is other for _w, _s, other in out):
            raise SheetAuthoringError("invalid_spec", f"{where}: sheet symbol {sheet_tree.sheet_name_property(node)!r} is named twice in this call")
        out.append((where, spec, node))
    return out


def _move_one(where: str, spec: dict, node: SExp) -> tuple[dict[str, Any], dict[tuple[str, str], Point]]:
    """Move and resize one sheet symbol in place. Returns its report and the step of every pin, by the uuids of the symbol and the pin."""
    to, offset = _pair(spec.get("to"), f"{where}.to"), _pair(spec.get("offset"), f"{where}.offset")
    width, height = _length(spec.get("width"), f"{where}.width"), _length(spec.get("height"), f"{where}.height")
    texts = {key: _pair(spec.get(key), f"{where}.{key}") for key in _TEXT_KEYS}
    if to is not None and offset is not None:
        raise SheetAuthoringError("invalid_spec", f"{where} takes 'to' (absolute [x, y]) or 'offset' (relative [dx, dy]), not both")
    if to is offset is width is height is None and not any(texts.values()):
        raise SheetAuthoringError("invalid_spec", f"{where} needs at least one of to, offset, width, height, name_at and file_at")
    geo = sheet_pins._geometry(node)
    pins = sheet_pins._pin_state(node, geo)
    want = to or ((geo.x + offset[0], geo.y + offset[1]) if offset else (geo.x, geo.y))
    x = _step(geo.x, want[0], [p["x"] for p in pins]) if to or offset else geo.x
    y = _step(geo.y, want[1], [p["y"] for p in pins]) if to or offset else geo.y
    dx, dy = x - geo.x, y - geo.y
    # the right and bottom edges carry pins too: a new size puts them on the grid of the page
    right = _snapped(x + width) if width is not None else geo.x + geo.w + dx
    bottom = _snapped(y + height) if height is not None else geo.y + geo.h + dy
    if right - x < GRID / 2 or bottom - y < GRID / 2:
        raise SheetAuthoringError("invalid_spec", f"{where}: on the {GRID} mm grid the size {width} x {height} leaves no sheet symbol; nothing was written")
    dright, dbottom = right - geo.x - geo.w, bottom - geo.y - geo.h
    resized = abs(dright - dx) > se.TOL or abs(dbottom - dy) > se.TOL
    name = sheet_tree.sheet_name_property(node)
    steps: dict[tuple[str, str], Point] = {}
    listed = []
    for pin in pins:
        step = {"right": (dright, dy), "bottom": (dx, dbottom)}.get(pin["side"], (dx, dy))
        if resized:
            if pin["side"] is None:
                raise SheetAuthoringError("invalid_spec", f"{where}: pin {pin['name']!r} of {name!r} has an angle that names no edge, so a new size cannot place it; nothing was written")
            length = bottom - y if pin["side"] in ("left", "right") else right - x
            if not 0 < pin["offset"] < length - se.TOL:
                raise SheetAuthoringError(
                    "pin_off_edge", f"{where}: pin {pin['name']!r} sits {se._r(pin['offset'])} mm along the {pin['side']} edge of {name!r}, which would be {se._r(length)} mm long; "
                    "choose a larger size or move the pin first (move_sheet_pins). Nothing was written")
        key = (se._uuid(node), pin["uuid"])
        if not pin["uuid"] or key in steps:
            raise SheetAuthoringError("invalid_spec", f"{where}: pin {pin['name']!r} of {name!r} has no uuid of its own, so the change cannot be checked; nothing was written")
        steps[key] = step
        if step != (0, 0):
            se._set_at(pin["node"], pin["x"] + step[0], pin["y"] + step[1])
        listed.append({"name": pin["name"], "side": pin["side"], "at": se._round_pt(*se._at(pin["node"])[:2])})
    for prop in se._kids(node, "property"):
        px, py, _a = se._at(prop)
        # a text at or beyond the right or bottom edge belongs to that edge
        step = (dright if px >= geo.x + geo.w - se.TOL else dx, dbottom if py >= geo.y + geo.h - se.TOL else dy)
        if step != (0, 0):
            se._set_at(prop, px + step[0], py + step[1])
    for text_key, point in texts.items():
        if point is not None:
            se._set_at(_text(node, text_key, where), *point)
            se._remove(node, se._kids(node, "fields_autoplaced"))  # or KiCad puts the texts back at its next resize
    if (dx, dy) != (0, 0):
        se._set_at(node, x, y)
    if resized:
        size = node.find_children("size")[0]
        write_layer.set_number(size, 0, se._r(right - x))
        write_layer.set_number(size, 1, se._r(bottom - y))
    after = sheet_pins._geometry(node)
    report = {"sheet": name, "uuid": se._uuid(node),
              "from": {"at": se._round_pt(geo.x, geo.y), "size": se._round_pt(geo.w, geo.h)},
              "at": se._round_pt(after.x, after.y), "size": se._round_pt(after.w, after.h), "pins": listed}
    asked = {"at": want, "size": (width if width is not None else geo.w, height if height is not None else geo.h)}
    snapped = {key: se._round_pt(*value) for key, value in asked.items() if not se._same(value, tuple(report[key]))}
    if snapped:
        report["snapped_from"] = snapped
    for key in _TEXT_KEYS:
        report[key] = se._round_pt(*se._at(_text(node, key, where))[:2])
    return report, steps


def _placed(items: dict[tuple, tuple[SExp, list[Point]]], key: tuple, step: Point) -> dict[str, Any]:
    entry = _named(items, key)
    return {**entry, "at": se._round_pt(entry["at"][0] + step[0], entry["at"][1] + step[1])} if "at" in entry else entry


def _shift(node: SExp, step: Point) -> None:
    if node.name in ("wire", "bus"):
        for i, end in enumerate(se._wire_ends(node)):
            se._set_wire_end(node, i, end[0] + step[0], end[1] + step[1])
    else:
        x, y, _a = se._at(node)
        se._set_at(node, x + step[0], y + step[1])


def _follow(old: SExp, root: SExp, steps: dict[tuple[str, str], Point], wire_mode: str, outcome: se.Outcome) -> dict[str, Any]:
    """Move the wiring of the moved pins in ``root``; ``old`` is the sheet before, ``steps`` the step of each pin."""
    report: dict[str, Any] = {"moved_whole": [], "ends_dragged": [], "slanted": [], "elbows": []}
    if wire_mode == "leave":
        return report
    nodes = _lines(root)
    now = _items(root)  # the pins stand at their new place already, the wiring still at the old one
    nodes |= {key: node for key, (node, _p) in now.items()}
    old_items = _items(old)
    pins = {key: steps[key[1:3]] for key in old_items if key[0] == "sheet_pin" and key[1:3] in steps}
    for group in set(_groups(old).values()):
        moving = {k: pins[k] for k in group if k in pins and pins[k] != (0, 0)}
        rest = [k for k in group if k[0] not in ("symbol_pin", "sheet_pin")]
        if not moving or not rest:
            continue
        fixed = [k for k in group if k[0] in ("symbol_pin", "sheet_pin") and k not in moving]
        step = next(iter(moving.values()))
        if not fixed and all(se._same(step, s) for s in moving.values()):
            for key in rest:
                _shift(nodes[key], step)
                outcome.changed.add(key[1])
                report["moved_whole"].append(_placed(now, key, step))
            continue
        at = [(old_items[k][1][0], s) for k, s in moving.items()]
        for key in rest:
            node = nodes[key]
            if key[0] not in ("wire", "bus"):
                hit = next((s for p, s in at if key[0] != "bus_entry" and se._same(p, se._at(node)[:2])), None)
                if hit:
                    _shift(node, hit)
                    outcome.changed.add(key[1])
                    report["ends_dragged"].append(_placed(now, key, hit))
                continue
            ends = se._wire_ends(node)
            new = [next(((e[0] + s[0], e[1] + s[1]) for p, s in at if se._same(p, e)), e) for e in ends]
            moved = [i for i in range(len(ends)) if new[i] != ends[i]]
            if not moved:
                continue
            if wire_mode == "elbow" and len(ends) == 2 and len(moved) == 1 and se._diagonal(new) and not se._diagonal(ends):
                m = moved[0]
                keep = ends[1 - m]
                corner = (keep[0], new[m][1]) if abs(ends[0][0] - ends[1][0]) <= se.TOL else (new[m][0], keep[1])
                jog = pin_wiring.wire_node(corner, new[m])
                jog.name = node.name  # a bus gets a bus
                root.children.append(jog)
                outcome.added.add(se._uuid(jog))
                report["elbows"].append({"wire": key[1], "corner": se._round_pt(*corner), "added": se._uuid(jog)})
                new[m] = corner
            if se._same(new[0], new[-1]):
                raise SheetAuthoringError("wire_collapses", f"{node.name} {key[1]} would shrink to a point at {se._round_pt(*new[0])}, because the moved pin lands on its other end; "
                                          "move the sheet symbol to another place, or delete that wire first. Nothing was written")
            for i in moved:
                se._set_wire_end(node, i, *new[i])
            outcome.changed.add(key[1])
            report["ends_dragged"].append({**_named(now, key), "points": [se._round_pt(*e) for e in new]})
            if se._diagonal(new):
                report["slanted"].append(key[1])
    return report


# --------------------------------------------------------------------------- self-checks


def _without_positions(node: SExp) -> str:
    """The node with every position and size blanked: what a move may not change."""
    bare = copy.deepcopy(node)
    bare.children[:] = [c for c in bare.children if c.is_atom or c.name not in ("fields_autoplaced", "size", "pts")]
    for part in (bare, *se._kids(bare, "property"), *se._kids(bare, "pin")):
        for at in se._kids(part, "at"):
            at.children[:2] = []
    return write_layer.serialise(bare, compact=True)


def _without_name(node: SExp) -> str:
    bare = copy.deepcopy(node)
    for prop in se._kids(bare, "property"):
        if sheet_tree.property_parts(prop)[0] in sheet_tree.SHEET_NAME_KEYS:
            write_layer.set_string(prop, 1, "")
    return write_layer.serialise(bare, compact=True)


def _check_kept(old: SExp, new: SExp, uuids: set[str], bare: Any, what: str) -> None:
    """Every changed node is the node it was but for ``what``. Raises ``write_not_verified`` (nothing is written yet)."""
    def table(root: SExp) -> dict[str, str]:
        return {se._uuid(c): bare(c) for c in root.children if not c.is_atom and se._uuid(c) in uuids}

    before, after = table(old), table(new)
    wrong = sorted(u for u in uuids if u not in before or before[u] != after.get(u))
    if wrong:
        raise SheetAuthoringError("write_not_verified", f"check only_{what}_changed: {len(wrong)} item(s) changed beyond their {what}: {wrong[:5]}; nothing was written",
                                  check=f"only_{what}_changed", problems=wrong[:MAX_LISTED])


def _new_violations(sheet: se.Sheet, root: SExp) -> dict[str, int]:
    before, after = sheet.erc_for(None), sheet.erc_for(root)
    return {f"{t}/{s}": n - before[(t, s)] for (t, s), n in after.items() if n > before[(t, s)]}


def _refuse_violations(new: dict[str, int], tolerated: frozenset = frozenset()) -> None:
    excess = {k: n for k, n in new.items() if k.split("/")[0] not in tolerated}
    if excess:
        raise SheetAuthoringError("write_not_verified", f"check erc_unchanged: kicad-cli ERC of the result shows violations the project did not have: {excess}; nothing was written",
                                  check="erc_unchanged", erc_new_violations=new)


def _need_project(sheet: se.Sheet) -> None:
    if sheet.standalone:
        raise SheetAuthoringError("root_not_found", f"the sheet cannot be checked in its project ({sheet.standalone}); pass root_sch. Nothing was written")


# --------------------------------------------------------------------------- the tools


def move_sheet_symbols(parent_sch: str, moves: Any, root_sch: str | None = None, *, wire_mode: Any = "drag",
                       allow_connectivity_change: bool = False, dry_run: bool = False) -> dict[str, Any]:
    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        if wire_mode not in WIRE_MODES:
            raise SheetAuthoringError("invalid_spec", f"wire_mode must be one of {list(WIRE_MODES)}, got {wire_mode!r}")
        _need_project(sheet)
        old = copy.deepcopy(root)
        planned = _specs(root, moves, "moves", _MOVE_KEYS)
        outcome = se.Outcome()
        rows, steps = [], {}
        for where, spec, node in planned:
            row, own = _move_one(where, spec, node)
            rows.append(row)
            steps |= own
            outcome.changed.add(se._uuid(node))
        wiring = _follow(old, root, steps, wire_mode, outcome)
        erc: dict[str, int] = {}
        outcome.report = {"dry_run": dry_run, "moved": rows, "count": len(rows), "grid": GRID, "wire_mode": wire_mode, "wiring": wiring,
                          "erc_new_violations": erc}
        if write_layer.serialise(old, compact=True) == write_layer.serialise(root, compact=True):
            outcome.no_change, outcome.check_nets = True, False
            outcome.report["note"] = "every sheet symbol is already as asked; nothing to write"
            return outcome
        _check_kept(old, root, outcome.changed, _without_positions, "position")
        known = _crossings(old)
        fresh = [(wire, p) for (wire, item), p in _crossings(root).items() if (wire, item) not in known]
        if fresh:
            raise SheetAuthoringError(
                "drag_crosses_connection", f"the move would leave {len(fresh)} pin(s), no-connect marker(s), bus entry point(s) or wire end(s) on the body of a wire or bus with no junction there (first: {fresh[0][0][0]} {fresh[0][0][1]} at "
                f"{se._round_pt(*fresh[0][1])}); kicad-cli does not connect them there, so the drawing would look connected where it is not. Move to a free spot or "
                "use another wire_mode. Nothing was written", crossings=[{"kind": w[0], "uuid": w[1], "point": se._round_pt(*p)} for w, p in fresh[:MAX_LISTED]])
        joined = _group_changes(old, root, outcome.added)

        def compare(before: dict, after: dict, _removed: set) -> list[dict]:
            # equal netlists first: compare_nets reads a reference used on two nets (two uses of a sheet) as a split
            changes = joined + (se.compare_nets(before, after) if before != after else [])
            if not changes or allow_connectivity_change:
                erc.update(_new_violations(sheet, root))
                _refuse_violations(erc, sheet_pins._DANGLING_ERC if changes else frozenset())
            return changes

        outcome.compare = compare
        return outcome

    result = se.run(parent_sch, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_move"] = result.pop("moved")
    return result


def _new_name(value: Any, where: str) -> str:
    name = sheet_authoring._name(value, where)
    if "/" in name or "${" in name:
        raise SheetAuthoringError("invalid_spec", f"{where} {name!r} holds a slash or a text variable: kicad-cli lists a slash like a level of the sheet path, "
                                  "and a variable is replaced or reported as unresolved; nothing was written")
    return name


def _listed(sheet: se.Sheet, parent: Path, root: SExp) -> dict[str, str]:
    """Sheet path by uuids -> sheet path by names, as kicad-cli's netlist lists them (uuids in lower case) with
    ``root`` in the place of the parent."""
    with tempfile.TemporaryDirectory(prefix="boardproof-sheet-name-") as tmp:
        project = Path(tmp) / "p"
        copied = sheet_authoring._copy_project(sheet.tree, [], project)
        sheet_authoring._save(root, project / parent.relative_to(sheet.tree.project_dir))
        parsed = write_layer.load(kicad_cli.export_netlist(copied, Path(tmp) / "check.net"))
    return {entry.find_children("tstamps")[0].get_string(0): entry.find_children("name")[0].get_string(0)
            for design in parsed.find_children("design") for entry in design.find_children("sheet")}


def _key(tree: sheet_tree.SheetTree, use: str) -> str:
    """The path of a sheet use as the netlist writes it: below the root sheet, in lower case."""
    return use[len(tree.uses[0][1]):].lower() + "/"


def _own_names(tree: sheet_tree.SheetTree, listed: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """Sheet path by uuids -> the names on it, one per level: what a sheet adds to the path of the sheet above it. So a slash
    inside a name is not read as a level."""
    names: dict[str, tuple[str, ...]] = {}
    for _file, use in tree.uses:
        path = _key(tree, use)
        if path == "/":
            names[path] = ()
            continue
        above = path.rstrip("/").rpartition("/")[0] + "/"
        if above not in names or not listed.get(path, "").startswith(listed[above]) or not listed[path].endswith("/"):
            raise SheetAuthoringError("write_not_verified", f"check sheet_listed: kicad-cli's netlist does not list the sheet {path} below the sheet above it; nothing was written",
                                      check="sheet_listed")
        names[path] = (*names[above], listed[path][len(listed[above]):-1])
    return names


def _check_listed(tree: sheet_tree.SheetTree, before: dict[str, str], after: dict[str, str], renamed: dict[str, str]) -> list[tuple[str, str]]:
    """kicad-cli lists every renamed sheet use (its path -> new name) under its new name and every other sheet as before. Returns the
    old and the new path of every sheet use, spelled as in a net name."""
    was, now = _own_names(tree, before), _own_names(tree, after)
    for path in was:
        if path == "/":
            continue
        want = renamed.get(path, was[path][-1])
        if now[path][-1] != want:
            raise SheetAuthoringError("write_not_verified", f"check sheet_listed: kicad-cli lists a sheet that should be named {want!r} as {now[path][-1]!r} (it reads escape words such "
                                      "as {slash} and expressions in a name); nothing was written", check="sheet_listed")

    def in_net(names: tuple[str, ...]) -> str:
        return "/" + "".join(name.replace("/", "{slash}") + "/" for name in names)  # EscapeString, CTX_NETNAME
    return [(in_net(was[path]), in_net(now[path])) for path in was]


def _net_names(before: dict[str, frozenset], after: dict[str, frozenset], paths: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The nets that have another name now, read from the two netlists by their pins. ``paths``: the old and the new path of
    every sheet use, as it stands in a net name."""
    def mapped(net: str) -> set[str]:
        """The names the change of the sheet paths alone would give; several when two sheets have one name."""
        hit = max((old for old, _new in paths if net.startswith(old)), key=len, default=None)
        return {net} if hit is None else {new + net[len(hit):] for old, new in paths if old == hit}

    def by_pins(nets: dict[str, frozenset]) -> dict[frozenset, set[str]]:
        out: dict[frozenset, set[str]] = {}
        for name, nodes in nets.items():
            out.setdefault(nodes, set()).add(name)
        return out

    rows = []
    now = by_pins(after)
    for nodes, names in by_pins(before).items():
        found = now.get(nodes, set())
        if nodes and len(names) == len(found) == 1:
            pairs = [(*names, *found)]
        else:
            # no annotated pin, or one reference on several nets (two uses of a sheet): the pins name no single net, so
            # only the expected names can prove the pairs
            pairs = [(name, new) for name in names for new in mapped(name)]
            if len(pairs) != len(names) or {new for _old, new in pairs} != found:
                raise SheetAuthoringError(
                    "write_not_verified", f"check nets_found: the nets {sorted(names)[:5]} cannot be told apart in kicad-cli's netlist of the result (they have no annotated pin, "
                    "or share their references); annotate the symbols first. Nothing was written", check="nets_found")
        rows += [{"net": name, "now": new, "pins": sorted(f"{r}.{p}" for r, p in nodes)[:MAX_LISTED], "cause": "path" if new in mapped(name) else "other_driver"}
                 for name, new in pairs if new != name]
    return sorted(rows, key=lambda r: r["net"])


def _assigned(tree: sheet_tree.SheetTree) -> dict[str, set[str]]:
    """Net -> the classes the project file assigns to it by name. A file whose net rules do not have the shape KiCad writes is
    refused: nothing is proven about its rules then. (A list of classes per net since version 4 of the net settings,
    one name before.)"""
    pro = tree.root.resolve().with_suffix(".kicad_pro")
    if not pro.is_file():
        return {}
    try:
        data = json.loads(pro.read_text(encoding="utf-8"))
        settings = data.get("net_settings") or {}
        assigned = settings.get("netclass_assignments") or {}
        patterns = settings.get("netclass_patterns") or []
        if not all(isinstance(e["pattern"], str) and isinstance(e["netclass"], str) for e in patterns):
            raise TypeError("a pattern is not text")
        out = {net: {classes} - {""} if isinstance(classes, str) else set(classes) for net, classes in assigned.items()}
        if not all(isinstance(c, str) for classes in out.values() for c in classes):
            raise TypeError("a class is not text")
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise SheetAuthoringError("project_file_unreadable", f"the net rules of {pro.name} cannot be read as KiCad writes them ({type(exc).__name__}: {exc}), so what the new names do to "
                                  "them cannot be checked; nothing was written") from exc
    return out


def _rule_warnings(tree: sheet_tree.SheetTree, rows: list[dict], names: list[str], allow: bool) -> list[dict[str, Any]]:
    """What the net rules beside the root sheet lose or gain by the new names; refuses an orphaned one unless allowed."""
    assigned = _assigned(tree)  # first: it refuses what the other reader would pass over
    _names, patterns, dru = sheet_rename._project_rules(tree)
    found: dict[str, list] = {"net_rule_orphaned": [], "net_rule_gained": [], "net_rule_uncertain": []}
    for row in rows:
        was_in, now_in = assigned.get(row["net"], set()), assigned.get(row["now"], set())
        for code, classes in (("net_rule_orphaned", was_in - now_in), ("net_rule_gained", now_in - was_in)):
            found[code] += [{"rule": "netclass_assignment", "netclass": klass, "net": row["net"], "now": row["now"]} for klass in sorted(classes)]
        for pattern, klass in patterns:
            was, will = sheet_rename._wildcard(pattern, row["net"]), sheet_rename._wildcard(pattern, row["now"])
            code = "net_rule_uncertain" if None in (was, will) else "net_rule_orphaned" if was and not will else "net_rule_gained" if will and not was else None
            if code:
                found[code].append({"rule": "netclass_pattern", "pattern": pattern, "netclass": klass, "net": row["net"], "now": row["now"]})
    orphaned = found["net_rule_orphaned"]
    if orphaned and not allow:
        raise SheetAuthoringError(
            "net_rule_orphaned", f"the project file has {len(orphaned)} net-class rule(s) that match a net only under its old name: {orphaned[0]}; this tool does not edit the net rules of the "
            "project file. Change the rule first, or repeat with allow_orphaned_net_rules true. Nothing was written", orphaned_rules=orphaned[:MAX_LISTED])
    notes = {"net_rule_orphaned": "these rules no longer match; fix them in KiCad's board setup",
             "net_rule_gained": "these rules match the new net name, so the net joins their class; check that this is meant",
             "net_rule_uncertain": "whether these patterns match the old or new name is unknown; check them in KiCad's board setup"}
    out = [{"code": code, "rules": rules[:MAX_LISTED], "note": notes[code]} for code, rules in found.items() if rules]
    mentioned = [n for n in names if n in dru]
    if mentioned:
        out.append({"code": "rules_file_mentions_sheet", "names": mentioned, "note": "the custom rules file holds the old sheet name; check its conditions after the rename"})
    return out


def _write_list(change: sheet_list.Change, parent: Path, original: bytes | None) -> dict[str, Any] | None:
    """Write the project file after the sheet. When that fails the sheet gets its own bytes back (``original``; None when the call
    did not write the sheet), and the refusal is returned."""
    try:
        sheet_list.save_names(change)
        return None
    except BaseException as failure:
        try:
            # Hard rule 1 holds: these are the bytes this call read from the sheet under its path_lock, put back unchanged.
            if original is not None:
                write_layer.save_bytes(original, parent, verify=lambda temp: write_layer.same_bytes(temp, original))
        except Exception as second:  # noqa: BLE001 - reported, never swallowed
            if not isinstance(failure, Exception):
                raise failure from second
            return sheet_authoring.refusal(SheetAuthoringError(
                "write_not_verified", f"{change.pro.name} could not be written ({failure}) and {parent.name} could NOT be restored ({second}): the sheet has the new names, the "
                "project file the old ones", restore_failed=[parent.name], written=True))
        if not isinstance(failure, Exception):
            raise
        if (locked := write_layer.as_lock_refusal(failure)) is not None:
            return {**locked, "written": False}
        return sheet_authoring.refusal(SheetAuthoringError(
            "write_not_verified", f"{change.pro.name} could not be written ({failure}); {parent.name} is as it was, so nothing changed", written=False))


def rename_sheet(parent_sch: str, renames: Any, root_sch: str | None = None, *, allow_orphaned_net_rules: bool = False,
                 dry_run: bool = False) -> dict[str, Any]:
    parent = Path(parent_sch)
    try:  # the project file is read, changed and written under its lock, taken before anything is written
        tree, _alone = se._tree_for(parent, root_sch)
        locks = [parent.resolve(), tree.root.resolve().with_suffix(".kicad_pro")]
    except Exception:  # noqa: BLE001 - the call below meets the same fault and refuses with its reason
        locks = [parent.resolve()]
    try:
        with write_layer.path_lock(locks):
            return _rename_sheet(parent_sch, renames, root_sch, allow_orphaned_net_rules, dry_run)
    except write_layer.WriteLayerError as exc:
        if (busy := write_layer.as_lock_refusal(exc)) is None:
            raise
        return busy


def _rename_sheet(parent_sch: str, renames: Any, root_sch: str | None, allow_orphaned_net_rules: bool, dry_run: bool) -> dict[str, Any]:
    listed: list[sheet_list.Change] = []
    original: list[bytes] = []

    def plan_list(sheet: se.Sheet, rows: list[dict]) -> None:
        change = sheet_list.plan(sheet.tree, Path(parent_sch).resolve(), {row["uuid"]: row["new"] for row in rows})
        if change.data is not None and not dry_run:  # before anything is written
            write_layer.check_writable(change.pro)
            write_layer.check_not_read_only(change.pro)
        listed.append(change)

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        if not isinstance(allow_orphaned_net_rules, bool):
            raise SheetAuthoringError("invalid_spec", "allow_orphaned_net_rules must be true or false")
        _need_project(sheet)
        old = copy.deepcopy(root)
        planned = [(where, _new_name(spec.get("new"), f"{where}.new"), node) for where, spec, node in _specs(root, renames, "renames", {"sheet", "uuid", "new"})]
        outcome = se.Outcome(pins_stay=True)
        rows = []
        for where, new, node in planned:
            prop = _text(node, "name_at", where)
            was = sheet_tree.sheet_name_property(node)
            if was != new:
                write_layer.set_string(prop, 1, new)
                outcome.changed.add(se._uuid(node))
            rows.append({"uuid": se._uuid(node), "old": was, "new": new, **({} if was != new else {"unchanged": True})})
        taken = Counter((sheet_tree.sheet_name_property(s) or "").lower() for s in se._kids(root, "sheet"))
        for row in rows:
            if taken[row["new"].lower()] > 1 and not row.get("unchanged"):
                raise SheetAuthoringError("sheet_name_taken", f"another sheet symbol on this sheet is named {row['new']!r} (KiCad compares without regard to case); nothing was written")
        nets: list[dict] = []
        warnings: list[dict] = []
        erc: dict[str, int] = {}
        outcome.report = {"dry_run": dry_run, "renamed": rows, "count": len(outcome.changed), "paths": [], "nets_renamed": nets, "nets_renamed_count": 0,
                          "warnings": warnings, "erc_new_violations": erc}
        if not outcome.changed:
            outcome.no_change, outcome.check_nets = True, False
            plan_list(sheet, rows)
            outcome.report["note"] = "every sheet symbol already has the asked name; " + (
                "nothing to write" if listed[0].data is None else "only the list in the project file holds another one")
            return outcome
        _check_kept(old, root, outcome.changed, _without_name, "name")
        parent = Path(parent_sch).resolve()
        paths = outcome.report["paths"]

        def compare(before: dict, after: dict, _removed: set) -> list[dict]:
            # the names may change, the groups of pins may not
            if Counter(before.values()) != Counter(after.values()):
                return [c for c in se.compare_nets(before, after) if c["type"] != "renamed"] or [{"type": "pin_groups_differ"}]
            was_listed, now_listed = _listed(sheet, parent, old), _listed(sheet, parent, root)
            # by the uses of this file: a copied sheet file holds sheet symbols with the same uuids
            renamed = {_key(sheet.tree, f"{use}/{row['uuid']}"): row["new"] for file, use in sheet.tree.uses if file.resolve() == parent
                       for row in rows if not row.get("unchanged")}
            in_nets = _check_listed(sheet.tree, was_listed, now_listed, renamed)
            paths.extend({"path": a, "now": b} for a, b in sorted({(name, now_listed[p]) for p, name in was_listed.items() if now_listed.get(p) != name}))
            nets.extend(_net_names(before, after, in_nets))
            warnings.extend(_rule_warnings(sheet.tree, nets, [r["old"] for r in rows if not r.get("unchanged")], allow_orphaned_net_rules))
            erc.update(_new_violations(sheet, root))
            _refuse_violations(erc)
            plan_list(sheet, rows)
            original.append(parent.read_bytes())
            return []

        outcome.compare = compare
        return outcome

    result = se.run(parent_sch, root_sch, mutate, allow_connectivity_change=False, dry_run=dry_run)
    if result.get("ok") and not dry_run and listed[0].data is not None:
        if (failed := _write_list(listed[0], Path(parent_sch).resolve(), original[0] if result["written"] else None)) is not None:
            return failed
        result["written"] = True
    if result.get("ok"):
        if listed:
            result["project_file"] = dict(listed[0].report)
            if dry_run and listed[0].data is not None:
                result["project_file"]["sheet_list"] = "would_update"
        result["nets_renamed_count"] = len(result["nets_renamed"])
        result["nets_renamed_truncated"] = len(result["nets_renamed"]) > MAX_LISTED
        result["nets_renamed"] = result["nets_renamed"][:MAX_LISTED]
        if dry_run:
            result["would_rename"] = result.pop("renamed")
    elif result.get("code") == "connectivity_changed":
        result["reason"] = "kicad-cli's netlist of the result groups the pins differently, and a rename may not change connectivity; nothing was written"
    return result
