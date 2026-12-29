"""What the owner of a board has to be told before it is ordered (issue 803).

``verify_board`` and ``run_pre_order_check`` carry one section ``tell_the_owner``: one complete sentence per kind of finding,
with number, first places and consequence. It is made after the verdict is decided and is never an input of it. Silk and text
findings and other cosmetic ones are left out. A part that cannot be made is a sentence saying so, never nothing. The number
of sentences is bounded by the kinds, so the size limit of an answer never cuts the list (``output_detail.NEVER_CUT``).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Iterable

from boardproof import own_warnings, raw_geometry, write_layer

KEY = "tell_the_owner"
NOTE = ("Pass on every entry to the owner before the board is ordered. Nothing here changes the verdict, and an empty "
        "or short list is no go-ahead for an order.")
PLACES = 3
MAX_TYPES = 8  # sentences of their own for KiCad error types; the further types share one
MAX_NAMES = 15
MAX_SENTENCE = 600
MAX_ITEM = 160  # characters of one place or name in a sentence
FAB = "jlcpcb"  # what verify_board, which takes no fab, compares with

# KiCad checks and rule rows that are only about how the print looks.
_COSMETIC = re.compile(r"^(silk_|text_(height|thickness)|mirrored_text|nonmirrored_text|lib_footprint_issues)")
_PARITY = {
    "footprint_symbol_mismatch": ("a footprint on the board is not the one the schematic names", "the wrong package may be assembled"),
    "footprint_symbol_field_mismatch": ("a part field, such as the part number, differs between board and schematic",
                                        "the wrong part may be bought"),
    "missing_footprint": ("a part of the schematic is not on the board", "it will be missing from the assembled board"),
    "extra_footprint": ("a footprint on the board is not in the schematic", "the board is not the circuit that was drawn"),
    "net_conflict": ("a pad is on another net than in the schematic", "the circuit on the board differs from the drawing"),
    "duplicate_footprints": ("two footprints have the same reference", "parts list and placement file are ambiguous"),
}


def _cut(text: str, where: str) -> str:
    if len(text) <= MAX_SENTENCE:
        return text
    return f"{text[:MAX_SENTENCE - len(where) - 40].rstrip()} [cut here; the full text is in {where}]."


def _short(text: str, limit: int) -> str:
    """``text`` cut at a word, and said to be cut."""
    return text if len(text) <= limit else f"{text[:limit].rsplit(' ', 1)[0]} [cut]"


def _listed(items: Iterable[str], limit: int, where: str, size: int | None = None) -> str:
    items = [_short(str(i), size or MAX_ITEM) for i in items]
    more = f" and {len(items) - limit} more (in {where})" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


def _finding_place(finding: dict) -> str:
    parts = []
    for item in finding.get("items") or []:
        pos = item.get("pos") or {}
        at = f" at ({pos['x']:g}, {pos['y']:g})" if "x" in pos and "y" in pos else ""
        parts.append(f"{item.get('description', '?')}{at}")
    return " / ".join(parts) or str(finding.get("description", "?"))


def _guarded(out: list[str], what: str, make: Callable[[], Iterable[str]]) -> None:
    try:
        out.extend(list(make()))
    except Exception as exc:  # noqa: BLE001 - said, never silently left out, and never at the cost of the verdict
        out.append(_cut(f"Could not be checked: {what} ({type(exc).__name__}: {exc}), so it may hold faults.", "the answer"))


def _unconnected(result: dict) -> list[str]:
    found = result.get("unconnected") or []
    if not found:
        return []
    nets = dict.fromkeys(str(u.get("net") or "a net that could not be named") for u in found)
    return [f"{len(found)} connection(s) are missing, on {_listed(nets, PLACES, 'unconnected')}: the board would not work as "
            "drawn."]


def _by_type(findings: Iterable[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for finding in findings:
        groups.setdefault(str(finding.get("type")), []).append(finding)
    return sorted(groups.items(), key=lambda g: (-len(g[1]), g[0]))


def _violations(result: dict) -> list[str]:
    groups = _by_type(v for v in result.get("violations") or []
                      if v.get("type") not in _PARITY and not _COSMETIC.match(str(v.get("type"))))
    count = "at least " if result.get("list_complete") is False else ""  # KiCad stops a kind at its cap
    out = [f"KiCad reports {count}{len(found)} error(s) of kind {kind}, for example {str(found[0].get('description', '?'))[:MAX_ITEM]}: "
           f"{_listed(map(_finding_place, found), PLACES, 'violations')}; the board breaks its own design rules there."
           for kind, found in groups[:MAX_TYPES]]
    if rest := groups[MAX_TYPES:]:
        out.append(f"KiCad reports errors of {len(rest)} further kind(s): "
                   f"{_listed((f'{k} ({len(v)})' for k, v in rest), MAX_NAMES, 'violations')}.")
    return out


def _file_state(result: dict) -> list[str]:
    out = []
    if differences := result.get("net_differences"):
        places = _listed((f"{d.get('kind', 'item')} {d.get('uuid', '?')}" for d in differences), PLACES, "net_differences")
        out.append(f"{len(differences)} item(s) carry a net in the board file that KiCad does not give that copper ({places}): "
                   "the file's own statement of the circuit is wrong there.")
    if stale := (result.get("stored_fill") or {}).get("findings"):
        out.append(f"The copper pour stored in the board file is missing or out of date in {len(stale)} case(s), for example "
                   f"{str(stale[0])[:2 * MAX_ITEM]}: order files made from it would carry the wrong copper.")
    return out


def _parity(result: dict) -> list[str]:
    out = []
    parity = result.get("parity") or {}
    renamed = parity.get("renamed_nets") or []
    warned = result.get("warnings") or []
    if renamed:  # verify_board proved these have the same pads: KiCad's net_conflict warnings on them are no other wiring
        warned = [w for w in warned if w.get("type") != "net_conflict"]
        names = _listed((f"{n.get('board_net')} (schematic {n.get('schematic_net')})" for n in renamed), PLACES,
                        "parity.renamed_nets")
        out.append(f"Schematic and board differ in the name of {len(renamed)} net(s), which connect the same pads ({names}): "
                   "the wiring is the same, the board is not up to date.")
    findings = [*(result.get("violations") or []), *warned]
    for kind, found in _by_type(f for f in findings if f.get("type") in _PARITY):
        what, consequence = _PARITY[kind]
        out.append(f"Schematic and board differ ({len(found)} case(s)): {what}: "
                   f"{_listed(map(_finding_place, found), PLACES, 'warnings and violations')}; {consequence}.")
    if parity.get("status") != "required":
        out.append(f"Schematic and board were not compared (parity {parity.get('status')}: {parity.get('reason')}), so a "
                   "difference between them would not show.")
    return out


def _other_warnings(result: dict) -> list[str]:
    groups = _by_type(w for w in result.get("warnings") or []
                      if w.get("type") not in _PARITY and not _COSMETIC.match(str(w.get("type"))))
    if not groups:
        return []
    total = sum(len(v) for _, v in groups)
    return [f"KiCad also warns about {total} item(s) on the board, by kind: "
            f"{_listed((f'{k} ({len(v)})' for k, v in groups), MAX_NAMES, 'warnings')}; each may be a real fault and has its "
            "place in the warnings of the answer."]


def _lowered(result: dict) -> list[str]:
    lowered = result.get("lowered_checks")
    if lowered is None:
        return ["Which KiCad checks the project switched off could not be read, so faults may be hidden."]
    real = [e for e in lowered if not _COSMETIC.match(str(e.get("check")))]
    by_rule = [e for e in real if e.get("set_by") != "project"]
    real = [e for e in real if e.get("set_by") == "project"]
    out = []
    for names, sentence in (
        ([e["check"] for e in real if e.get("severity") == "ignore"],
         "are switched off in the project settings, so KiCad does not report such faults at all"),
        ([e["check"] for e in real if e.get("severity") != "ignore"],
         "are turned down in the project settings, so such faults do not count as errors"),
    ):
        if names:
            out.append(f"{len(names)} KiCad board check(s) {sentence}: {_listed(names, MAX_NAMES, 'lowered_checks')}.")
    if by_rule:
        rules = (f"{e.get('set_by')} sets {e.get('check')} to {e.get('severity')}" for e in by_rule)
        out.append(f"{len(by_rule)} severity setting(s) of custom rules lower a check for whatever their conditions match, which "
                   f"was not looked at: {_listed(rules, PLACES, 'lowered_checks')}; faults there may go unreported or count less.")
    return out


def _under_width(result: dict) -> list[str]:
    section = result.get("under_width") or {}
    items = section.get("items")
    if section.get("status") != "checked" or items is None:
        return [_cut(f"Track widths were not checked against the net classes ({section.get('reason')}), so a track may be too "
                     "thin for its current.", "under_width")]
    if not items:
        return []
    def place(i: dict) -> str:
        at = i.get("start") or i.get("at")
        where = f" at ({at[0]:g}, {at[1]:g})" if at else ""
        return f"net {i.get('net')} on {i.get('layer')}{where}, {i['delivered_mm']} mm instead of {i['required_mm']} mm"

    places = map(place, sorted(items, key=lambda i: i["delivered_mm"] - i["required_mm"]))
    return [f"{len(items)} track or via item(s) are narrower than their net class asks: {_listed(places, PLACES, 'under_width')}; "
            "they carry less current than designed, or are harder to make."]


def _loosened(result: dict) -> list[str]:
    section = result.get("rule_loosening") or {}
    status = section.get("status")
    if status in ("loosened", "unproven"):
        rows = (f"{c.get('area')} {c.get('subject')} {c.get('before')} -> {c.get('after')}" for c in section.get("changes") or [])
        total = sum((section.get("summary") or {}).values())
        return [f"{total} rule setting(s) were loosened, or may have been, since the rules were pinned: "
                f"{_listed(rows, PLACES, 'rule_loosening')}; the board is judged by weaker rules than at the start."]
    if status != "none_found":
        return [_cut(f"Whether the rules were loosened during the work was not compared ({section.get('reason')}).",
                     "rule_loosening")]
    return []


def _not_certified(result: dict) -> list[str]:
    # the lowered checks have their own sentences
    reasons = [r for r in result.get("incomplete_reasons") or [] if not str(r).startswith("the copper check ")]
    if not reasons:
        return []
    reasons = sorted(reasons, key=lambda r: not re.search("schematic|parity", str(r)))  # an unrun comparison is never "more"
    return [_cut(f"verify_board could not certify the board for {len(reasons)} reason(s): "
                 f"{_listed(reasons, PLACES, 'incomplete_reasons', 2 * MAX_ITEM)}.", "incomplete_reasons")]


def _own(result: dict) -> list[str]:
    from boardproof import own_checks  # lazy: only for the names and consequences of its kinds

    section = result.get(own_warnings.KEY)
    if section is None:
        return ["Boardproof's own checks of the board did not run."]
    first = {k.name: k.consequence for k in own_warnings.KINDS}
    consequences = {**first, **{k.name: k.consequence for k in own_checks.FURTHER}, **own_checks.IGNORED_CHECKS}
    out, gaps = [], []
    for row in section["kinds"]:
        kind, consequence = row["kind"], consequences.get(row["kind"])
        if row["status"] in ("partly_read", "not_read"):
            if kind in first:
                out.append(_cut(f"The check for {kind} did not run or read only part of the board ({row.get('reason')}).",
                                own_warnings.KEY))
            elif consequence and not row.get("nothing_recognised") or row["status"] == "not_read":
                gaps.append(f"{kind} ({'did not run' if row['status'] == 'not_read' else 'read only in part'})")
        told = [p for p in row.get("places", []) if p.get("drains_solder", True)]
        if consequence and told:
            places = (p.get("where") or (f"net {p.get('net')} on {p.get('layer')} at {p.get('at')}" if p.get("net") else str(p))
                      for p in told)
            lists = row["tool"] if row["tool"].endswith(")") else f"{row['tool']} with detail=true"
            out.append(_cut(f"{len(told)} finding(s) of kind {kind}: {_listed(places, PLACES, own_warnings.KEY)}; "
                            f"{consequence} ({lists} lists all).", own_warnings.KEY))
    if gaps:
        out.append(_cut(f"{len(gaps)} further check(s) of Boardproof did not run or read only part of the board, so faults may "
                        f"not show: {_listed(gaps, MAX_NAMES, own_warnings.KEY)}.", own_warnings.KEY))
    return out


def gate_entries(result: dict) -> list[str]:
    """The sentences of a ``verify_board`` library result, without what needs the fab's figures."""
    out: list[str] = []
    if not result.get("runs"):
        out.append(_cut("verify_board could not grade the board, so nothing is known about missing connections or broken "
                        f"rules: {'; '.join(map(str, result.get('incomplete_reasons') or []))}.", "incomplete_reasons"))
        return out
    for what, make in (("missing connections", _unconnected), ("rule violations", _violations), ("the board file's nets and "
                       "stored pour", _file_state), ("differences between schematic and board", _parity),
                       ("switched-off checks", _lowered), ("track widths", _under_width), ("loosened rules", _loosened),
                       ("warnings", _other_warnings), ("Boardproof's own checks", _own), ("the verdict's reasons", _not_certified)):
        _guarded(out, what, lambda make=make: make(result))
    return out


def _fab_name(manufacturer: str, assumed: bool) -> str:
    return f"{manufacturer.upper()} (assumed, with 1 oz copper; another fab may differ)" if assumed else manufacturer.upper()


def _fab_rules(pcb: Path, manufacturer: str, layers: int | None, copper: float | None, config: str | None,
               root: Any, fab: str) -> tuple[list[str], float | None]:
    """The sentences on the board's rules against the fab's limits, and the fab's copper to edge figure."""
    from boardproof.manufacturing_profiles import compare_to_profile

    compared = compare_to_profile(pcb, manufacturer, layers, copper, config_id=config, root=root)
    if compared.get("status") == "incomplete":
        raise ValueError(str(compared.get("reason")))
    looser, unknown, edge = [], [], None
    for row in compared["findings"]:
        rule = row["rule"]
        if rule == "edge_clearance_mm":
            edge = row["fab_floor_mm"]
        if rule.startswith(("text_", "silk_")):
            continue
        if row["verdict"] in ("below_fab_floor", "board_rule_zero"):
            value = 0 if row["verdict"] == "board_rule_zero" else row["board_value_mm"]
            looser.append(f"{rule} {value} mm (fab {row['fab_floor_mm']} mm)")
        elif row["verdict"] in ("board_rule_unspecified", "board_rule_ambiguous"):
            unknown.append(rule)
    out = []
    if looser:
        out.append(_cut(f"{len(looser)} design rule(s) of the project are looser than the limits of {fab}: "
                        f"{_listed(looser, MAX_NAMES, 'pcb_check_manufacturability')}; KiCad accepts copper that the fab cannot "
                        "make or does not guarantee.", "pcb_check_manufacturability"))
    if unknown:
        out.append(f"Not proven to be within the limits of {fab}, because the board states no readable rule: "
                   f"{_listed(unknown, MAX_NAMES, 'pcb_check_manufacturability')} (pcb_check_manufacturability).")
    if compared.get("board_rules_status") != "complete":
        why = "; ".join(map(str, compared.get("board_rules_warnings") or [])) or "no reason given"
        out.append(_cut(f"Not all of the board's own rules are known ({why}), so the comparison with {fab} may miss a looser "
                        "one (pcb_check_manufacturability).", "pcb_check_manufacturability"))
    return out, edge


def _stale_zones(stored_fill: dict | None) -> set[str]:
    """The uuids of the zones whose stored pour a refill would change."""
    return {str(z.get("uuid")) for z in (stored_fill or {}).get("zones", []) if z.get("comparison") == "stale"}


def _edge(pcb: Path, limit: float, root: Any, fab: str, stored_fill: dict | None) -> list[str]:
    from boardproof import copper_edge  # lazy: it imports checkpoint, which imports verify_board

    found = copper_edge.find_copper_near_edge(pcb, limit, root=root)
    if found["status"] != "complete":
        raise ValueError(found["reason"])
    stale = _stale_zones(stored_fill)
    out = []
    sure, unsure = copper_edge.split_items(found["findings"])  # one per item, not one per layer
    for rows, head, tail in (
        ([f for f in sure if not f["distance_mm"]],
         "copper item(s) lie ON or PAST the board outline", "cutting the board will cut this copper, even where the "
         "project's own rules let it pass"),
        ([f for f in sure if f["distance_mm"]],
         f"copper item(s) lie closer to the board edge than the {limit} mm of {fab}", "cutting the outline may expose or "
         "damage this copper"),
        (unsure,
         f"pad(s) or via(s) MAY be closer to the board edge than the {limit} mm of {fab}", "their exact outline is not "
         "measured, so look at them in KiCad"),
    ):
        if not rows:
            continue
        places = []
        for f in rows:
            what = f"pad of {f['footprint']}" if f["footprint"] else f"{f['kind']} of net {f['net'] or '(none)'}"
            apart = f", {f['distance_mm']:g} mm" if f["exact"] else ""
            places.append(f"{what} on {f['layer']} at ({f['position_mm'][0]:g}, {f['position_mm'][1]:g}){apart}")
        text = f"{len(rows)} {head}: {_listed(dict.fromkeys(places), PLACES, 'the board file')}; {tail}"
        if any(f["kind"] == "zone_fill" for f in rows):
            text += ". Measured on the pour stored in the file, which is what the Gerbers get"
            if any(f["item"] in stale for f in rows):
                text += "; a refill would change it, so a check after a refill may show nothing"
        if any(f["footprint"] for f in rows):
            text += ". Pads of an edge connector belong there"
        out.append(_cut(text + ".", "the board file"))
    if found["not_measured"]:
        out.append(f"{found['not_measured']} copper drawing(s) or text(s) were not measured against the board edge.")
    return out


def fab_entries(pcb: Path, manufacturer: str, choice: Callable[[Any], tuple], *, assumed: bool = False,
                stored_fill: dict | None = None, board: Any = None) -> list[str]:
    """Rules looser than the fab's limits and copper near the edge; ``choice``: the board's tree to (layers, copper, config).
    ``assumed``: the caller named no fab. ``board``: the board's raw tree when the caller has read it; it is only read."""
    fab = _fab_name(manufacturer, assumed)
    out: list[str] = []
    try:
        root = write_layer.load(pcb) if board is None else board
        layers, copper, config = choice(root)
    except Exception as exc:  # noqa: BLE001 - said, never silently left out
        return [_cut(f"Neither the rules against the limits of {fab} nor the copper near the board edge could be "
                     f"checked ({type(exc).__name__}: {exc}).", "the answer")]
    edge: list[float | None] = []

    def rules() -> list[str]:
        sentences, limit = _fab_rules(pcb, manufacturer, layers, copper, config, root, fab)
        edge.append(limit)
        return sentences

    _guarded(out, f"the design rules against the limits of {fab}", rules)
    if edge and edge[0] is not None:
        _guarded(out, "copper near the board edge", lambda: _edge(pcb, edge[0], root, fab, stored_fill))
    else:
        out.append(f"Copper near the board edge was not measured: the edge figure of {fab} was not read.")
    return out


def own_layers(root: Any) -> tuple:
    return len(raw_geometry.board_copper_layers(root)), 1.0, None


def section(entries: list[str]) -> dict[str, Any]:
    entries = [_cut(e, "the lists of the answer") for e in entries]
    return {"note": NOTE, "count": len(entries), "entries": entries}


def for_gate(result: dict, pcb_path: str | Path) -> dict[str, Any]:
    """The section of ``verify_board``."""
    entries = gate_entries(result)
    if Path(pcb_path).is_file():
        entries += fab_entries(Path(pcb_path), FAB, own_layers, assumed=True, stored_fill=result.get("stored_fill"))
    entries.append("verify_board did not run the schematic check (ERC) or compare any part number with the supplier's "
                   "catalogue: a wrong schematic or a wrong part number would not show (run_pre_order_check, "
                   "check_bom_against_lcsc).")
    return section(entries)


# run_pre_order_check's items: (name for the owner, what a finding means). No meaning: only cosmetic, said only when the item
# did not run.
_ITEMS: dict[str, tuple[str, str | None]] = {
    "schematic_check": ("Schematic check (ERC and connections)", "a fault there is a fault in the circuit"),
    "vias_in_pads": ("Holes in solder pads", "solder can run into a hole and the joint fails"),
    "bom_fields": ("Parts list", "a wrong or missing part number means a wrong part or none is fitted"),
    "silkscreen_minimums": ("Silkscreen texts", None),
    "decoupling_distance": ("Decoupling capacitors", "a capacitor far from its part filters badly"),
    "copper_to_edge": ("Copper to board edge", "copper at the edge may be exposed or damaged"),
    "revision_marking": ("Revision marking", None),
    "order_files": ("Order files", "they are what the fab would build"),
    "order_files_match": ("Order files compared with the board", "other files would give another board"),
}


def _listed_reasons(reasons: list, where: str) -> str:
    more = f"; and {len(reasons) - PLACES} more (in {where})" if len(reasons) > PLACES else ""
    return "; ".join(str(r).rstrip(".") for r in reasons[:PLACES]) + more


def for_pre_order(graded: dict, items: dict[str, dict], pcb_path: Path, manufacturer: str,
                  choice: Callable[[Any], tuple], board: Any = None) -> dict[str, Any]:
    """The section of ``run_pre_order_check``: what ``verify_board`` found, against the chosen fab, and every further item."""
    entries: list[str] = []
    if graded:
        entries += gate_entries(graded)
    else:
        entries.append(_cut("The board check (verify_board) did not run: "
                            f"{'; '.join(items['board_gate']['reasons'])}.", "items.board_gate"))
    entries += fab_entries(pcb_path, manufacturer, choice, stored_fill=graded.get("stored_fill"), board=board)
    # what only the pre-order check knows about its gate run: a schematic it did not compare
    entries += [_cut(f"{r}.", "items.board_gate") for r in items["board_gate"]["reasons"]
                if r.startswith("verify_board did not compare")]
    for name, item in items.items():
        if name == "board_gate":
            continue
        state, (title, meaning) = item["state"], _ITEMS.get(name, (f"Item {name}", "see its reasons"))
        did_not_run = state == "incomplete"
        if state == "not_applicable":
            entries.append(_cut(f"{title} did not run: {_listed_reasons(item['reasons'], f'items.{name}.reasons')}.",
                                f"items.{name}.reasons"))
            continue
        # copper_to_edge's findings are the two sentences of fab_entries
        if not did_not_run and (state not in ("findings", "warnings") or meaning is None or name == "copper_to_edge"):
            continue
        where = f"items.{name}.reasons"
        said = _listed_reasons(item["reasons"], where)
        if did_not_run:
            text = f"{title} could not be completed, so it may hide faults: {said}."
        else:
            text = f"{title}, {meaning}: {said}."
        if name == "vias_in_pads" and item.get("findings"):
            pads = dict.fromkeys(f"{f['pad']} ({f['side']})" for f in item["findings"])
            text = f"{title}, {meaning}: at pads {_listed(pads, PLACES, 'items.vias_in_pads.findings')}; {said}."
        entries.append(_cut(text, where))
    entries.append("This call did not compare any part number with the supplier's catalogue (check_bom_against_lcsc); what "
                   "else it does not check is in not_checked.")
    return section(entries)
