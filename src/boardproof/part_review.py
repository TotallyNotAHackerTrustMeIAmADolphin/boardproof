"""Things no other check of an order says (issues 912, 934): the item ``part_review`` of ``run_pre_order_check``.

* A capacitor (``C<number>``) whose value is exactly 1000 times below the value that most capacitors on the same two nets
  share, at least two of them and more than share its own: a pF typed for an nF. No other difference is named: bulk capacitors beside bypass capacitors, and a
  small one for high frequencies, are the normal case (measured on KiCad's demo boards, issue 912).
* Parts marked DNP, and parts the board excludes from both the parts list and the position files without DNP: one line each.
  A part in one of the two files only is the export's ``bom_not_in_cpl`` / ``cpl_not_in_bom``, not said again here.
* Footprints that name no 3D model that is drawn (none, only hidden ones, or an empty path), so a 3D picture does not show
  them. Left out only where the board proves the kind: a net tie or mounting hole (``fab_assembly``), a fiducial (unnumbered
  pads that all carry KiCad's fiducial pad property), a test point (a TestPoint footprint with one pad number that is
  excluded from parts list and position files), a footprint without pads excluded from both.

Of the marked parts, listed are footprints with two or more connected nets that declare no net tie; the others are counted and named in
the rows. Everything is read from the raw board and the export's answer. Nothing here is an input of a verdict.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from boardproof import fab_assembly, model_paths, raw_geometry, value_compare
from boardproof.owner_report import JUDGE, Said

_SLIP = 1000.0  # pF for nF, nF for uF
_NAMES = 5  # neighbours named in one line
_CAPACITOR = re.compile(r"C[0-9]")


def _said(state: str, text: str) -> tuple[str, Said]:
    return state, Said(text, kind=JUDGE)


def _part(node: Any, table: dict[int, str]) -> dict[str, Any]:
    nets = {raw_geometry.net_name(pad, table) for pad in node.find_children("pad")}
    return {"reference": raw_geometry.reference_of(node), "value": fab_assembly.value_of(node),
            "attributes": fab_assembly._attributes(node), "net_tie": bool(node.find_children("net_tie_pad_groups")),
            "nets": tuple(sorted(n for n in nets if n and not n.startswith("unconnected-(")))}


def _named(parts: list[dict]) -> str:
    return ", ".join(f"{p['reference']} {p['value']!r}{p.get('where', '')}" for p in parts)


def _marked(parts: list[dict], schematic_dnp: set[str]) -> tuple[list, list[dict], list[dict]]:
    dnp, both, not_listed = [], [], []
    for part in parts:
        on_board = "dnp" in part["attributes"]
        if on_board or part["reference"] in schematic_dnp:
            mark, found = "dnp", dnp
        elif {"exclude_from_bom", "exclude_from_pos_files"} <= part["attributes"]:
            mark, found = "excluded from parts list and position files", both
        else:
            continue
        row = {"reference": part["reference"], "value": part["value"], "mark": mark}
        if mark == "dnp" and not on_board:
            row["where"] = " (schematic)"
        (found if len(part["nets"]) >= 2 and not part["net_tie"] else not_listed).append(row)
    rest = f". {len(not_listed)} further marked footprint(s) with fewer than two connected nets, or net ties, are not listed" if not_listed else ""
    lines = []
    if dnp:
        lines.append(_said("warnings", f"{len(dnp)} part(s) are marked do not populate (DNP), so they are not placed: {_named(dnp)}{rest}"))
    if both:
        lines.append(_said("warnings", f"{len(both)} part(s) are excluded from the parts list and from the position files on the board, "
                                       f"without DNP, so check that someone buys and fits them: {_named(both)}{rest}"))
    if not_listed and not lines:
        lines.append(_said("no_findings", rest.removeprefix(". ")))
    return lines, sorted(dnp + both, key=lambda r: r["reference"]), sorted(not_listed, key=lambda r: r["reference"])


def _values(parts: list[dict], schematic_dnp: set[str]) -> tuple[list, list[dict]]:
    groups: dict[tuple, list[dict]] = {}
    for part in parts:
        fitted = "dnp" not in part["attributes"] and part["reference"] not in schematic_dnp
        if fitted and len(part["nets"]) == 2 and _CAPACITOR.match(part["reference"]):
            groups.setdefault(part["nets"], []).append(part)
    lines, rows, unread = [], [], []
    for nets, group in sorted(groups.items()):
        if len(group) < 3:  # one part and two neighbours at least
            continue
        read = [(value_compare.quantity(p["reference"], p["value"]), p) for p in group]
        unread += [p for value, p in read if value is None]
        count = Counter(value for value, _ in read if value is not None)
        for value, part in sorted(read, key=lambda r: r[1]["reference"]):
            if value is None:
                continue
            most = max(count.values())
            usual = next((other for other, n in count.items()
                          if n == most and math.isclose(other, value * _SLIP, rel_tol=1e-6) and n >= 2 and n > count[value]), None)
            if usual is None:
                continue
            like = sorted((p for v, p in read if v == usual), key=lambda p: p["reference"])
            names = ", ".join(p["reference"] for p in like[:_NAMES]) + (f" and {len(like) - _NAMES} more" if len(like) > _NAMES else "")
            rows.append({"reference": part["reference"], "value": part["value"], "nets": list(nets),
                         "neighbours_value": like[0]["value"], "neighbours": [p["reference"] for p in like]})
            lines.append(_said("warnings", f"{part['reference']} has the value {part['value']!r}, 1000 times below the "
                                           f"{like[0]['value']!r} of {names} on the same nets {nets[0]} and {nets[1]}"))
    if unread:
        lines.append(_said("incomplete", f"{len(unread)} capacitor(s) were not compared with their neighbours, because the value cannot "
                                         f"be read: {_named(sorted(unread, key=lambda p: p['reference']))}"))
    return lines, rows


_FIDUCIAL = {"pad_prop_fiducial_glob", "pad_prop_fiducial_loc"}
_NOT_BOUGHT = {"exclude_from_bom", "exclude_from_pos_files"}


def _needs_no_model(node: Any, lib_id: str) -> bool:
    """Whether the footprint is proven to be a net tie, mounting hole, fiducial, test point or a drawing without pads."""
    if fab_assembly._bare_kind(node, lib_id):
        return True
    pads = node.find_children("pad")
    not_bought = _NOT_BOUGHT <= fab_assembly._attributes(node)
    if not pads:
        return not_bought
    numbers = {str(pad.get_string(0) or "") for pad in pads}
    marks = [{str(a) for prop in pad.find_children("property") for a in fab_assembly._atoms(prop)} for pad in pads]
    if numbers == {""} and all(found & _FIDUCIAL for found in marks):
        return True
    return not_bought and len(numbers) == 1 and "testpoint" in lib_id.lower()


def _without_model(board: Any) -> tuple[list, list[dict]]:
    rows = []
    for node in (*board.find_children("footprint"), *board.find_children("module")):
        if any(model.get_string(0) and not model_paths._hidden(model) for model in node.find_children("model")):
            continue
        lib_id = str(node.get_string(0) or "")
        if not _needs_no_model(node, lib_id):
            rows.append({"reference": raw_geometry.reference_of(node) or "(no reference)", "footprint": lib_id})
    rows.sort(key=lambda r: r["reference"])
    if not rows:
        return [], rows
    names = ", ".join(r["reference"] for r in rows)
    return [_said("warnings", f"{len(rows)} part(s) have a footprint that names no 3D model that is drawn, so a 3D picture "
                              f"does not show them: {names}")], rows


def review(board: Any, export: dict[str, Any]) -> tuple[list[tuple[str, Said]], dict[str, list[dict]]]:
    """``(parts, rows)``: the (state, reason) parts of the item and its lists ``values``, ``marked``,
    ``not_listed`` and ``no_model``.
    ``board``: the parsed ``kicad_pcb``; ``export``: the answer of the export, whose ``not_in_bom`` holds the DNP parts of
    the schematic."""
    table = raw_geometry.net_table(board)
    parts = [_part(node, table) for node in board.find_children("footprint")]
    left_out = export.get("not_in_bom")
    schematic_dnp = {row["reference"] for row in left_out or () if row["reason"] == "dnp"}
    unknown = [] if isinstance(left_out, list) else [_said(
        "incomplete", "which parts the schematic alone marks DNP is not known, because there is no parts list of it (item order_files)")]
    if parts and not any(p["nets"] for p in parts):
        unknown.append(_said("incomplete", "no pad of the board is on a net, so no part was compared or listed"))
    values, value_rows = _values(parts, schematic_dnp)
    marks, marked, not_listed = _marked(parts, schematic_dnp)
    models, no_model = _without_model(board)
    return [*marks, *values, *models, *unknown], {"values": value_rows, "marked": marked, "not_listed": not_listed,
                                                  "no_model": no_model}
