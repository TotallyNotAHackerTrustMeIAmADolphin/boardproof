"""What the owner of a board has to be told before it is ordered (issue 803).

``verify_board`` and ``run_pre_order_check`` carry one section ``tell_the_owner``: one complete sentence per kind of finding,
with number, first places and consequence. It is made after the verdict is decided and is never an input of it. Silk and text
findings and other cosmetic ones are left out. A part that cannot be made is a sentence saying so, never nothing. The number
of sentences is bounded by the kinds, so the size limit of an answer never cuts the list (``output_detail.NEVER_CUT``).
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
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
    # KiCad reports one kind for the footprint, the value and a setting; _SYMBOL_MISMATCH tells them apart (issue 897)
    "footprint_symbol_mismatch": ("a footprint, a value or a part setting differs between board and schematic",
                                  "the wrong part may be bought or assembled"),
    "footprint_symbol_field_mismatch": ("a part field, such as the part number, differs between board and schematic",
                                        "the wrong part may be bought"),
    "missing_footprint": ("a part of the schematic is not on the board", "it will be missing from the assembled board"),
    "extra_footprint": ("a footprint on the board is not in the schematic", "the board is not the circuit that was drawn"),
    "net_conflict": ("a pad is on another net than in the schematic", "the circuit on the board differs from the drawing"),
    "duplicate_footprints": ("two footprints have the same reference", "parts list and placement file are ambiguous"),
}

# The English texts of kicad-cli 10 for footprint_symbol_mismatch; a text that is none of them keeps the sentence above.
_SYMBOL_MISMATCH = (
    (re.compile(r"^Value \(.*\) doesn't match symbol value \("),
     ("the value of a part differs between board and schematic", "the wrong part may be bought or fitted")),
    (re.compile(r" doesn't match footprint given by symbol \("),
     ("a footprint on the board is not the one the schematic names", "the wrong package may be assembled")),
    (re.compile(r"^Footprint attributes don't match symbol: '.*' settings differ$"),
     ("a part setting, such as do not populate or exclude from the parts list, differs between board and schematic",
      "a part may be bought or fitted against the schematic")),
)


def _parity_words(finding: dict) -> tuple[str, str]:
    kind = str(finding.get("type"))
    if kind == "footprint_symbol_mismatch":
        text = str(finding.get("description", ""))
        for pattern, words in _SYMBOL_MISMATCH:
            if pattern.search(text):
                return words
    return _PARITY[kind]


# Issue 810: the report of the order shows each sentence also in full. While ``_FULL`` holds, nothing is shortened.
_FULL: ContextVar[bool] = ContextVar("boardproof_owner_full", default=False)
# The sink of the report writer: a list that takes the sentences of ``run_pre_order_check`` in full.
FULL_SINK: ContextVar[list | None] = ContextVar("boardproof_owner_sink", default=None)

class Said(str):
    """A sentence or a reason as it is written, with what is known where it is made (issue 810): ``owner``, the plain words
    for the person who orders the board where the text names a tool or a field, and ``kind``, what the report sorts it by.
    Of a reason of ``run_pre_order_check`` also ``level``, the state it was made with, and ``where``, the places (issue 847).
    No finished sentence is ever rewritten: it holds names and numbers of the project that no pattern can tell from ours."""

    owner: str | None
    kind: str | None

    level: str | None
    where: str | None

    def __new__(cls, text: str, *, owner: str | None = None, kind: str | None = None, level: str | None = None,
                where: str | None = None) -> "Said":
        made = super().__new__(cls, text)
        made.owner, made.kind, made.level, made.where = owner, kind, level, where
        return made


# --------------------------------------------------------------------------- what stands against an order (issue 847)

STANDS, SMALL, UNKNOWN_SIDE, ASSEMBLY_SIDE = "stands", "small", "unknown", "assembly"
# The kinds of a reason of run_pre_order_check. A reason without one is placed by its state and item.
OPEN, CHANGE, ASSEMBLY, JUDGE, NOT_GIVEN = "open", "change", "assembly", "judge", "not_given"
MINOR, NOT_KNOWN, UNPINNED, HEADER, RAISED = "minor", "not_known", "unpinned", "header", "raised"
# Items whose worst possible point is cosmetic or a person's to judge: what they could not read is no "not yet".
_UNREAD_IS_NOT_STANDING = ("silkscreen_minimums", "decoupling_distance", "revision_marking", "polarity")
_FINDINGS_ARE_SMALL = ("silkscreen_minimums",)


def side(item: str, reason: str, state: str) -> str | None:
    """Where a reason of an item goes: it stands against an order, against an assembly order, is small or for a person to
    judge, or is not known. None: it is no point. Whatever is not recognised or not marked stands: a warning is small or not
    known only where its site says so."""
    level = getattr(reason, "level", None) or state
    kind = getattr(reason, "kind", None)
    if kind in (OPEN, CHANGE):
        return STANDS
    if level in ("no_findings", "not_applicable"):
        return None
    if level not in ("warnings", "incomplete", "findings"):
        return STANDS
    if level != "findings":
        if kind == ASSEMBLY:
            return ASSEMBLY_SIDE
        if kind in (NOT_KNOWN, UNPINNED, NOT_GIVEN) or (kind == JUDGE and level == "incomplete"):
            return UNKNOWN_SIDE
    if kind in (MINOR, JUDGE):
        return SMALL
    if kind == RAISED:  # a check that did not run: its revision part could have stood (a root sheet of another revision)
        return UNKNOWN_SIDE if item in ("silkscreen_minimums", "decoupling_distance", "polarity") else STANDS
    if level == "warnings":
        return STANDS
    if level == "incomplete":
        return UNKNOWN_SIDE if item in _UNREAD_IS_NOT_STANDING else STANDS
    return SMALL if item in _FINDINGS_ARE_SMALL else STANDS


# The sentences of tell_the_owner that stand against no order; every other kind, and a sentence without one, stands.
_SMALL_SENTENCES = frozenset({"net_names", "warnings", "switched_off", "turned_down", "rules_lower", "narrow", "looser", "edge_within",
                             "fab_web"})
_UNKNOWN_SENTENCES = frozenset({"guarded", "not_certified_unpinned", "parity_not_compared", "lowered_unread", "width_unchecked",
                                "loosening_unknown", "own_missing", "own_unread", "own_gaps", "fab_unchecked",
                                "fab_unproven", "edge_unmeasured", "no_part_check",
                                "fab_not_measured", "fab_unpublished"})


def gate_standing(item: dict, verdict: Any) -> tuple[bool, list]:
    """``(stands, reasons)``: whether the main board check stands against an order, and the reasons it does so with. The line
    on the order and ``tell_the_owner`` both ask here, so that neither has a standing point the other lacks."""
    state, reasons = item["state"], item["reasons"]
    if not reasons and state not in ("no_findings", "not_applicable"):
        reasons = [Said("it gave no reason", level=state)]
    standing = [r for r in reasons if getattr(r, "kind", None) != HEADER and side("board_gate", r, state) == STANDS]
    unpinned = any(getattr(r, "kind", None) == UNPINNED for r in reasons)
    return bool(standing) or (verdict != "PASS" and not (verdict == "INCOMPLETE" and unpinned)), standing


def sentence_side(kind: str | None) -> str:
    """Which of the three lists a sentence of ``tell_the_owner`` belongs to. An item's kind ends with it."""
    text = str(kind)
    if text.startswith(("minor:", "stands:")):  # moved by _pre_order_entries to where the line on the order has it
        return SMALL if text.startswith("minor:") else STANDS
    if text.startswith("item:"):
        end = text.rsplit(":", 1)[-1]
        return end if end in (SMALL, UNKNOWN_SIDE) else STANDS
    if text in _SMALL_SENTENCES or text.startswith("own:"):
        return SMALL
    return UNKNOWN_SIDE if text in _UNKNOWN_SENTENCES else STANDS


def owner_form(text: str) -> str:
    """The words of ``text`` for the owner: its own plain form where it has one, else the text as it is."""
    return getattr(text, "owner", None) or str(text)


def pack(value: Any) -> Any:
    """``value`` for JSON, keeping what a ``Said`` knows (the export's checks run in another process)."""
    if isinstance(value, Said):
        return {"__said__": [str(value), value.owner, value.kind, value.level, value.where]}
    if isinstance(value, dict):
        return {k: pack(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [pack(v) for v in value]
    return value


def unpack(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"__said__"}:
            text, owner, kind, level, where = value["__said__"]
            return Said(text, owner=owner, kind=kind, level=level, where=where)
        return {k: unpack(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unpack(v) for v in value]
    return value


@contextmanager
def _full():
    token = _FULL.set(True)
    try:
        yield
    finally:
        _FULL.reset(token)


def _short(text: str, limit: int) -> str:
    """``text`` cut at a word, and said to be cut."""
    return text if _FULL.get() or len(text) <= limit else f"{text[:limit].rsplit(' ', 1)[0]} [cut]"


def _listed(items: Iterable[str], limit: int, size: int | None = None) -> str:
    items = [_short(str(i), size or MAX_ITEM) for i in items]
    if _FULL.get():
        limit = len(items)
    more = f" and {len(items) - limit} more" if len(items) > limit else ""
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
        out.append(Said(f"Could not be checked: {what} ({type(exc).__name__}), so it may hold faults.", kind="guarded"))


def _unconnected(result: dict) -> list[str]:
    found = result.get("unconnected") or []
    if not found:
        return []
    nets = dict.fromkeys(str(u.get("net") or "a net that could not be named") for u in found)
    return [Said(f"{len(found)} connection(s) are missing, on {_listed(nets, PLACES)}: the board would not work as "
                 "drawn.", kind="unconnected")]


def _by_type(findings: Iterable[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for finding in findings:
        groups.setdefault(str(finding.get("type")), []).append(finding)
    return sorted(groups.items(), key=lambda g: (-len(g[1]), g[0]))


def _violations(result: dict) -> list[str]:
    groups = _by_type(v for v in result.get("violations") or []
                      if v.get("type") not in _PARITY and not _COSMETIC.match(str(v.get("type"))))
    count = "at least " if result.get("list_complete") is False else ""  # KiCad stops a kind at its cap
    out = [Said(f"KiCad reports {count}{len(found)} error(s) of kind {kind}, for example "
                f"{_short(str(found[0].get('description', '?')), MAX_ITEM)}: "
                f"{_listed(map(_finding_place, found), PLACES)}; the board breaks its own design rules there.", kind="violations")
           for kind, found in groups[:MAX_TYPES]]
    if rest := groups[MAX_TYPES:]:
        out.append(Said(f"KiCad reports errors of {len(rest)} further kind(s): "
                        f"{_listed((f'{k} ({len(v)})' for k, v in rest), MAX_NAMES)}.", kind="violations"))
    return out


def _file_state(result: dict) -> list[str]:
    out = []
    if differences := result.get("net_differences"):
        places = _listed((f"{d.get('kind', 'item')} {d.get('uuid', '?')}" for d in differences), PLACES)
        out.append(Said(f"{len(differences)} item(s) carry a net in the board file that KiCad does not give that copper "
                        f"({places}): the file's own statement of the circuit is wrong there.", kind="file_nets"))
    if stale := (result.get("stored_fill") or {}).get("findings"):
        out.append(Said(f"The copper pour stored in the board file is missing or out of date in {len(stale)} case(s), for "
                        f"example {_short(str(stale[0]), 2 * MAX_ITEM)}: order files made from it would carry the wrong copper.",
                        kind="stale_fill"))
    return out


def _parity(result: dict) -> list[str]:
    out = []
    parity = result.get("parity") or {}
    renamed = parity.get("renamed_nets") or []
    warned = result.get("warnings") or []
    if renamed:  # verify_board proved these have the same pads: KiCad's net_conflict warnings on them are no other wiring
        warned = [w for w in warned if w.get("type") != "net_conflict"]
        names = _listed((f"{n.get('board_net')} (schematic {n.get('schematic_net')})" for n in renamed), PLACES)
        out.append(Said(f"Schematic and board differ in the name of {len(renamed)} net(s), which connect the same pads "
                        f"({names}): the wiring is the same, the board is not up to date.", kind="net_names"))
    findings = [*(result.get("violations") or []), *warned]
    for _kind, of_kind in _by_type(f for f in findings if f.get("type") in _PARITY):
        said: dict[tuple[str, str], list[dict]] = {}
        for finding in of_kind:
            said.setdefault(_parity_words(finding), []).append(finding)
        for (what, consequence), found in said.items():
            out.append(Said(f"Schematic and board differ ({len(found)} case(s)): {what}: "
                        f"{_listed(map(_finding_place, found), PLACES)}; {consequence}.", kind="parity"))
    if parity.get("status") != "required":
        out.append(Said(f"Schematic and board were not compared (comparison {parity.get('status')}: {parity.get('reason')}), "
                        "so a difference between them would not show.", kind="parity_not_compared"))
    return out


def _other_warnings(result: dict) -> list[str]:
    groups = _by_type(w for w in result.get("warnings") or []
                      if w.get("type") not in _PARITY and not _COSMETIC.match(str(w.get("type"))))
    if not groups:
        return []
    total = sum(len(v) for _, v in groups)
    return [Said(f"KiCad also warns about {total} item(s) on the board, by kind: "
                 f"{_listed((f'{k} ({len(v)})' for k, v in groups), MAX_NAMES)}; each may be a real fault.", kind="warnings")]


def _lowered(result: dict) -> list[str]:
    lowered = result.get("lowered_checks")
    if lowered is None:
        return [Said("Which KiCad checks the project switched off could not be read, so faults may be hidden.",
                     kind="lowered_unread")]
    real = [e for e in lowered if not _COSMETIC.match(str(e.get("check")))]
    by_rule = [e for e in real if e.get("set_by") != "project"]
    real = [e for e in real if e.get("set_by") == "project"]
    out = []
    for kind, names, sentence in (
        ("switched_off", [e["check"] for e in real if e.get("severity") == "ignore"],
         "are switched off in the project settings, so KiCad does not report such faults at all"),
        ("turned_down", [e["check"] for e in real if e.get("severity") != "ignore"],
         "are turned down in the project settings, so such faults do not count as errors"),
    ):
        if names:
            out.append(Said(f"{len(names)} KiCad board check(s) {sentence}: {_listed(names, MAX_NAMES)}.", kind=kind))
    if by_rule:
        rules = (f"{e.get('set_by')} sets {e.get('check')} to {e.get('severity')}" for e in by_rule)
        out.append(Said(f"{len(by_rule)} severity setting(s) of custom rules lower a check for whatever their conditions "
                        f"match, which was not looked at: {_listed(rules, PLACES)}; faults there may go unreported or count less.",
                        kind="rules_lower"))
    return out


def _under_width(result: dict) -> list[str]:
    section = result.get("under_width") or {}
    items = section.get("items")
    if section.get("status") != "checked" or items is None:
        return [Said(f"Track widths were not checked against the net classes ({section.get('reason')}), so a track may be "
                     "too thin for its current.", kind="width_unchecked")]
    if not items:
        return []
    def place(i: dict) -> str:
        at = i.get("start") or i.get("at")
        where = f" at ({at[0]:g}, {at[1]:g})" if at else ""
        return f"net {i.get('net')} on {i.get('layer')}{where}, {i['delivered_mm']} mm instead of {i['required_mm']} mm"

    places = map(place, sorted(items, key=lambda i: i["delivered_mm"] - i["required_mm"]))
    return [Said(f"{len(items)} track or via item(s) are narrower than their net class asks: {_listed(places, PLACES)}; "
                 "they carry less current than designed, or are harder to make.", kind="narrow")]


def _loosened(result: dict) -> list[str]:
    section = result.get("rule_loosening") or {}
    status = section.get("status")
    if status in ("loosened", "unproven"):
        rows = (f"{c.get('area')} {c.get('subject')} {c.get('before')} -> {c.get('after')}" for c in section.get("changes") or [])
        total = sum((section.get("summary") or {}).values())
        return [Said(f"{total} rule setting(s) were loosened, or may have been, since the rules were recorded: "
                     f"{_listed(rows, PLACES)}; the board is judged by weaker rules than at the start.", kind="loosened")]
    if status != "none_found":
        return [Said(f"Whether the rules were loosened during the work was not compared ({section.get('reason')}).",
                     kind="loosening_unknown")]
    return []


def _not_certified(result: dict) -> list[str]:
    # the lowered checks have their own sentences
    reasons = [r for r in result.get("incomplete_reasons") or [] if not str(r).startswith("the copper check ")]
    if not reasons:
        return []
    reasons = sorted(reasons, key=lambda r: not re.search("schematic|parity", str(r)))  # an unrun comparison is never "more"
    return [Said(f"The main board check could not certify the board for {len(reasons)} reason(s): "
                 f"{_listed(map(owner_form, reasons), PLACES, 2 * MAX_ITEM)}.", kind="not_certified")]


def _own(result: dict) -> list[str]:
    from boardproof import own_checks  # lazy: only for the names and consequences of its kinds

    section = result.get(own_warnings.KEY)
    if section is None:
        return [Said("Boardproof's own checks of the board did not run.", kind="own_missing")]
    first = {k.name: k.consequence for k in own_warnings.KINDS}
    consequences = {**first, **{k.name: k.consequence for k in own_checks.FURTHER}, **own_checks.IGNORED_CHECKS}
    out, gaps = [], []
    for row in section["kinds"]:
        kind, consequence = row["kind"], consequences.get(row["kind"])
        if row["status"] in ("partly_read", "not_read"):
            if kind in first:
                out.append(Said(f"The check for {kind.replace('_', ' ')} did not run or read only part of the board "
                                f"({row.get('reason')}).", kind="own_unread"))
            elif consequence and not row.get("nothing_recognised") or row["status"] == "not_read":
                gaps.append(f"{kind.replace('_', ' ')} ({'did not run' if row['status'] == 'not_read' else 'read only in part'})")
        told = [p for p in row.get("places", []) if p.get("drains_solder", True)]
        if consequence and told:
            places = (p.get("where") or (f"net {p.get('net')} on {p.get('layer')} at {p.get('at')}" if p.get("net") else str(p))
                      for p in told)
            out.append(Said(f"{len(told)} finding(s) of kind {kind.replace('_', ' ')}: {_listed(places, PLACES)}; "
                            f"{consequence}.", kind=f"own:{kind}"))
    if gaps:
        out.append(Said(f"{len(gaps)} further check(s) of Boardproof did not run or read only part of the board, so faults "
                        f"may not show: {_listed(gaps, MAX_NAMES)}.", kind="own_gaps"))
    return out


def gate_entries(result: dict) -> list[str]:
    """The sentences of a ``verify_board`` library result, without what needs the fab's figures."""
    out: list[str] = []
    if not result.get("runs"):
        out.append(Said("The main board check could not grade the board, so nothing is known about missing connections or "
                        f"broken rules: {'; '.join(map(owner_form, result.get('incomplete_reasons') or []))}.", kind="not_graded"))
        return out
    for what, make in (("missing connections", _unconnected), ("rule violations", _violations), ("the board file's nets and "
                       "stored pour", _file_state), ("differences between schematic and board", _parity),
                       ("switched-off checks", _lowered), ("track widths", _under_width), ("loosened rules", _loosened),
                       ("warnings", _other_warnings), ("Boardproof's own checks", _own), ("the verdict's reasons", _not_certified)):
        _guarded(out, what, lambda make=make: make(result))
    return out


def _fab_name(manufacturer: str, assumed: bool, copper: float | None = None) -> str:
    weight = "" if copper is None else f", with {copper:g} oz copper"
    return f"{manufacturer.upper()} (assumed{weight}; another fab may differ)" if assumed else manufacturer.upper()


def _rule_name(key: str) -> str:
    """A profile rule's key as words: "annular_ring_mm" is the annular ring."""
    return key.removesuffix("_mm").replace("_", " ")


CHECK_WORDS = {"board_size": "the board size", "npth_drill": "the holes without copper", "pth_drill_max": "the largest holes",
                "via_hole_to_hole": "the distance between via holes", "via_types": "the via kinds",
                "mask_dam": "the strips of solder mask between openings"}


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
            looser.append(f"{_rule_name(rule)} {value} mm (fab {row['fab_floor_mm']} mm)")
        elif row["verdict"] in ("board_rule_unspecified", "board_rule_ambiguous"):
            unknown.append(_rule_name(rule))
    out = []
    for found in compared.get("measured_findings") or []:
        what = CHECK_WORDS.get(found["check"], found["check"])
        if found["verdict"] == "outside_fab_limits" and found["check"] == "mask_dam":
            out.append(Said(f"Thinner than {fab} states, {what}: {found['detail']}. A fab usually leaves such a strip out, so "
                            "solder may run between the two openings.", kind="fab_web"))
        elif found["verdict"] == "outside_fab_limits":
            out.append(Said(f"Beyond the limits of {fab}, {what}: {found['detail']}.", kind="fab_outside"))
        else:
            out.append(Said(f"Not proven to be within the limits of {fab}, {what}: {found['detail']}.", kind="fab_not_measured"))
    unpublished = [CHECK_WORDS.get(c, c) for c, v in (compared.get("measured_limits") or {}).items() if v == "not_published_by_fab"]
    if unpublished:
        out.append(Said(f"Not checked, as {fab} publishes no figure in this profile: {_listed(unpublished, MAX_NAMES)}.",
                        kind="fab_unpublished"))
    if looser:
        out.append(Said(f"{len(looser)} design rule(s) of the project are looser than the limits of {fab}: "
                        f"{_listed(looser, MAX_NAMES)}; KiCad accepts copper that the fab cannot make or does not guarantee.",
                        kind="looser"))
    if unknown:
        out.append(Said(f"Not proven to be within the limits of {fab}, because the board states no readable rule: "
                        f"{_listed(unknown, MAX_NAMES)}.", kind="fab_unproven"))
    if compared.get("board_rules_status") != "complete":
        why = "; ".join(map(str, compared.get("board_rules_warnings") or [])) or "no reason given"
        out.append(Said(f"Not all of the board's own rules are known ({why}), so the comparison with {fab} may miss a looser "
                        "one.", kind="fab_unproven"))
    return out, edge


def _stale_zones(stored_fill: dict | None) -> set[str]:
    """The uuids of the zones whose stored pour a refill would change."""
    return {str(z.get("uuid")) for z in (stored_fill or {}).get("zones", []) if z.get("comparison") == "stale"}


def _edge(pcb: Path, limit: float, root: Any, fab: str, stored_fill: dict | None) -> list[str]:
    from boardproof import copper_edge  # lazy: it imports checkpoint, which imports verify_board

    found = copper_edge.find_copper_near_edge(pcb, limit, root=root)
    if found["status"] != "complete" and not (found["findings"] or found.get("not_decided") or found.get("not_measured")):
        raise ValueError(found["reason"])
    stale = _stale_zones(stored_fill)
    out = []
    if found["status"] != "complete":
        out.append(Said(f"Not all copper was judged against the board edge: {found['reason']}", kind="fab_unchecked"))
    sure, unsure = copper_edge.split_items(found["findings"])  # one per item, not one per layer
    error = copper_edge.curve_error(pcb)
    barely = [f for f in sure if copper_edge.within_curve_error(f["distance_mm"], limit, error)]
    sure = [f for f in sure if f not in barely]
    for kind, rows, head, tail in (
        ("edge_within", barely, f"copper item(s) lie closer to the board edge than the {limit} mm of {fab} by no more than "
         f"KiCad's error for curves ({error:g} mm)", "a small shortfall, for you to judge"),
        ("edge_on", [f for f in sure if not f["distance_mm"]],
         "copper item(s) lie ON or PAST the board outline", "cutting the board will cut this copper, even where the "
         "project's own rules let it pass"),
        ("edge_close", [f for f in sure if f["distance_mm"]],
         f"copper item(s) lie closer to the board edge than the {limit} mm of {fab}", "cutting the outline may expose or "
         "damage this copper"),
        ("edge_maybe", unsure,
         f"pad(s) or via(s) MAY be closer to the board edge than the {limit} mm of {fab}", "their exact outline is not "
         "measured, so look at them in KiCad"),
    ):
        if not rows:
            continue
        places = []
        for f in rows:
            item = "copper pour" if f["kind"] == "zone_fill" else f["kind"]
            what = f"pad of {f['footprint']}" if f["footprint"] else f"{item} of net {f['net'] or '(none)'}"
            apart = f", {f['distance_mm']:g} mm" if f["exact"] else ""
            places.append(f"{what} on {f['layer']} at ({f['position_mm'][0]:g}, {f['position_mm'][1]:g}){apart}")
        text = f"{len(rows)} {head}: {_listed(dict.fromkeys(places), PLACES)}; {tail}"
        if any(f["kind"] == "zone_fill" for f in rows):
            text += ". Measured on the pour stored in the file, which is what the Gerbers get"
            if any(f["item"] in stale for f in rows):
                text += "; a refill would change it, so a check after a refill may show nothing"
        if any(f["footprint"] for f in rows):
            text += ". Pads of an edge connector belong there"
        out.append(Said(text + ".", kind=kind))
    if found["not_measured"]:
        out.append(Said(f"{found['not_measured']} copper drawing(s) or text(s) were not measured against the board edge.",
                        kind="edge_unmeasured"))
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
        fab = _fab_name(manufacturer, assumed, copper)
    except Exception as exc:  # noqa: BLE001 - said, never silently left out
        return [Said(f"Neither the rules against the limits of {fab} nor the copper near the board edge could be "
                     f"checked ({type(exc).__name__}).", kind="fab_unchecked")]
    edge: list[float | None] = []

    def rules() -> list[str]:
        sentences, limit = _fab_rules(pcb, manufacturer, layers, copper, config, root, fab)
        edge.append(limit)
        return sentences

    _guarded(out, f"the design rules against the limits of {fab}", rules)
    if edge and edge[0] is not None:
        _guarded(out, "copper near the board edge", lambda: _edge(pcb, edge[0], root, fab, stored_fill))
    else:
        out.append(Said(f"Copper near the board edge was not measured: the edge figure of {fab} was not read.",
                        kind="fab_unchecked"))
    return out


def own_layers(root: Any) -> tuple:
    """The board's own layer count and stated copper weight, for the assumed fab."""
    from boardproof.manufacturing_profiles.compare import copper_weight

    layers = len(raw_geometry.board_copper_layers(root))
    return layers, copper_weight(root, FAB, layers, None, None)[0], None


def _bounded(text: str) -> str:
    if len(text) <= MAX_SENTENCE:
        return text
    return f"{text[:MAX_SENTENCE - 40].rstrip()} [cut here; see the lists of the answer]."


def section(entries: list[str]) -> dict[str, Any]:
    entries = [_bounded(owner_form(e)) for e in entries]
    return {"note": NOTE, "count": len(entries), "entries": entries}


PRE_ORDER_NOTE = "Pass on all three lists to the owner before an order; empty lists are no go-ahead."
SIDE_KEYS = (("entries", STANDS), ("small_or_to_judge", SMALL), ("not_known", UNKNOWN_SIDE))


def pre_order_section(entries: list[str]) -> dict[str, Any]:
    """The section of ``run_pre_order_check``: the same sentences in three lists (issue 847)."""
    lists = {key: [_bounded(owner_form(e)) for e in entries if sentence_side(getattr(e, "kind", None)) == where]
             for key, where in SIDE_KEYS}
    return {"note": PRE_ORDER_NOTE, "count": len(entries), **lists}


def every_entry(said: dict[str, Any]) -> list[str]:
    """Every sentence of a section, the standing ones first."""
    return [e for key, _ in SIDE_KEYS for e in said.get(key, [])]


def for_gate(result: dict, pcb_path: str | Path) -> dict[str, Any]:
    """The section of ``verify_board``."""
    entries = gate_entries(result)
    if Path(pcb_path).is_file():
        entries += fab_entries(Path(pcb_path), FAB, own_layers, assumed=True, stored_fill=result.get("stored_fill"))
    entries.append(Said("The main board check did not run the schematic check (ERC) or compare any part number with the "
                        "supplier's catalogue: a wrong schematic or a wrong part number would not show.", kind="no_part_check"))
    return section(entries)


# run_pre_order_check's items: (name for the owner, what a finding means).
_ITEMS: dict[str, tuple[str, str]] = {
    "schematic_check": ("Schematic check (ERC and connections)", "a fault there is a fault in the circuit"),
    "vias_in_pads": ("Holes in solder pads", "solder can run into a hole and the joint fails"),
    "bom_fields": ("Parts list", "a wrong or missing part number means a wrong part or none is fitted"),
    "silkscreen_minimums": ("Silkscreen texts", "such a print may not be readable"),
    "decoupling_distance": ("Decoupling capacitors", "a capacitor far from its part, or not measured, may filter badly"),
    "fab_limits": ("Manufacturer limits", "the fab may not be able to make the board as drawn"),
    "copper_to_edge": ("Copper to board edge", "copper at the edge may be exposed or damaged"),
    "revision_marking": ("Revision marking", "one revision of the board may be taken for another"),
    "order_files": ("Order files", "they are what the fab would build"),
    "order_files_match": ("Order files compared with the board", "other files would give another board"),
    "part_review": ("Parts to look at", "a part may be missing from the assembled board or have the wrong value"),
    "polarity": ("Polarised parts", "a part soldered the wrong way round does not work or is destroyed"),
}


def _listed_reasons(reasons: list) -> str:
    limit = len(reasons) if _FULL.get() else PLACES
    more = f"; and {len(reasons) - limit} more" if len(reasons) > limit else ""
    return "; ".join(owner_form(r).rstrip(".") for r in reasons[:limit]) + more


def for_pre_order(graded: dict, items: dict[str, dict], pcb_path: Path, manufacturer: str,
                  choice: Callable[[Any], tuple], board: Any = None, fab: bool = True) -> dict[str, Any]:
    """The section of ``run_pre_order_check``: what ``verify_board`` found, against the chosen fab, and every further item.
    With ``FULL_SINK`` set, it also takes ``[kind, sentence, sentence in full]`` for the report (issue 810). ``fab`` False:
    the fab's limits and the board edge are not looked at here, and a sentence says so."""

    def made() -> list[str]:
        entries = _pre_order_entries(graded, items, pcb_path, manufacturer, choice, board, fab)
        order = [where for _, where in SIDE_KEYS]
        return sorted(entries, key=lambda e: order.index(sentence_side(getattr(e, "kind", None))))

    short = made()
    result = pre_order_section(short)
    if (sink := FULL_SINK.get()) is not None:
        try:
            with _full():
                full = made()
            sink[:] = [[getattr(a, "kind", None), owner_form(a), owner_form(b)] for a, b in zip(short, full, strict=True)]
        except Exception:  # noqa: BLE001 - the list itself stands; only its long form is missing from the report
            sink[:] = [[getattr(a, "kind", None), owner_form(a), owner_form(a)] for a in short]
    return result


def _pre_order_entries(graded: dict, items: dict[str, dict], pcb_path: Path, manufacturer: str,
                       choice: Callable[[Any], tuple], board: Any, fab: bool) -> list[str]:
    verdict = graded.get("verdict")
    stands, standing = gate_standing(items["board_gate"], verdict)
    entries: list[str] = []
    if graded:
        # the verdict's reasons are said here, each on its side: gate_entries leaves some to other sentences
        entries += [e if stands else _demoted(e) for e in gate_entries(graded) if getattr(e, "kind", None) != "not_certified"]
        entries += _uncertified(graded)
    else:
        entries.append(Said("The main board check did not run: "
                            f"{'; '.join(map(owner_form, items['board_gate']['reasons']))}.", kind="gate_not_run"))
    if stands and graded:
        entries += _gate_sentences(standing, items["board_gate"]["state"], verdict)
    if fab:
        entries += fab_entries(pcb_path, manufacturer, choice, stored_fill=graded.get("stored_fill"), board=board)
    else:
        # the board edge has its own item above: here only what no item says
        entries.append(Said("The design rules against the fab's limits were not checked.", kind="fab_unchecked"))
    vias = items.get("vias_in_pads")
    if vias and any(side("vias_in_pads", r, vias["state"]) == STANDS for r in vias["reasons"]):
        entries = [Said(str(e), owner=e.owner, kind=f"stands:{e.kind}") if getattr(e, "kind", None) == "own:via_in_pad" else e
                   for e in entries]
    for name, item in items.items():
        if name != "board_gate":
            entries += _item_sentences(name, item, fab, entries)
    entries.append(Said("No part number was compared with the supplier's catalogue; what else was not checked is listed "
                        "separately.", kind="no_part_check"))
    return entries


def _demoted(entry: str) -> str:
    """A sentence on the main board check while nothing of it stands against the order: small, or as not known as it was."""
    kind = getattr(entry, "kind", None)
    if sentence_side(kind) != STANDS or str(kind).startswith(("edge_", "not_graded")):
        return entry
    return Said(str(entry), owner=getattr(entry, "owner", None), kind=f"minor:{kind}")


def _gate_sentences(standing: list, state: str, verdict: Any) -> list[str]:
    """What the line on the order says of the main board check, as sentences."""
    def level(reason: str) -> str:
        return getattr(reason, "level", None) or state

    out = [Said(f"{(text := owner_form(r).rstrip('.'))[:1].upper()}{text[1:]}.", kind="gate_stands")
           for r in standing if level(r) == "findings"]
    if causes := [r for r in standing if level(r) != "findings"]:
        causes = sorted(causes, key=lambda r: not re.search("schematic|parity", str(r)))
        out.append(Said(f"The main board check could not certify the board for {len(causes)} reason(s): "
                        f"{_listed(map(owner_form, causes), PLACES, 2 * MAX_ITEM)}.", kind="not_certified"))
    return out or [Said(f"The main board check gave no PASS ({verdict}).", kind="gate_stands")]


def _uncertified(graded: dict) -> list[str]:
    """What of a missing PASS only is not known."""
    found = [r for r in graded.get("incomplete_reasons") or [] if getattr(r, "kind", None) == UNPINNED]
    if not found:
        return []
    return [Said(f"The main board check could not certify the board for {len(found)} reason(s): "
                 f"{_listed(map(owner_form, found), PLACES, 2 * MAX_ITEM)}.", kind="not_certified_unpinned")]


def _item_sentences(name: str, item: dict, fab: bool, entries: list) -> list[str]:
    """One sentence per side of an item's reasons."""
    state, (title, meaning) = item["state"], _ITEMS.get(name, (f"Item {name}", "see its reasons"))
    if state == "not_applicable":
        return [Said(f"{title} did not run: {_listed_reasons(item['reasons'])}.", kind=f"item:{name}:unrun:{UNKNOWN_SIDE}")]
    sides: dict[str, list] = {}
    reasons = item["reasons"]
    if not reasons and state != "no_findings":  # as the line on the order has it
        reasons = [Said("it gave no reason", level=state)]
    for reason in reasons:
        if where := side(name, reason, state):
            sides.setdefault(STANDS if where == ASSEMBLY_SIDE else where, []).append(reason)
    out = []
    for where, reasons in sides.items():
        unrun = [r for r in reasons if (r.level if isinstance(r, Said) and r.level else state) == "incomplete"]
        # the copper near the edge and the loose rule have sentences of their own, where they were made
        if fab and name == "copper_to_edge" and where == SMALL and any(getattr(e, "kind", None) == "edge_within" for e in entries):
            reasons = [r for r in reasons if "error for curves" not in r]  # said with the copper near the edge
        covered = fab and name == "copper_to_edge" and (
            (where == STANDS and any(getattr(e, "kind", None) in ("edge_on", "edge_close") for e in entries))
            or (where == SMALL and any(getattr(e, "kind", None) == "looser" and "edge clearance" in e for e in entries)))
        # each measured limit has its own sentence with the fab's limits
        measured = fab and name == "fab_limits" and any(
            getattr(e, "kind", None) in {STANDS: ("fab_outside",), SMALL: ("fab_web",)}.get(where, ("fab_not_measured", "fab_unpublished"))
            for e in entries)
        for found, did_not_run in (([r for r in reasons if r not in unrun], False), (unrun, True)):
            if not found or measured or (covered and not did_not_run):
                continue
            said = _listed_reasons(found)
            # what a finding means is said once, with what stands against the order
            head = f"{title}, {meaning}" if where == STANDS else title
            hides = ", so it may hide faults" if where == STANDS else ""
            text = f"{title} could not be completed{hides}: {said}." if did_not_run else f"{head}: {said}."
            if name == "vias_in_pads" and item.get("findings") and not did_not_run and where == STANDS:
                pads = dict.fromkeys(f"{f['pad']} ({f['side']})" for f in item["findings"])
                text = f"{title}, {meaning}: at pads {_listed(pads, PLACES)}; {said}."
            out.append(Said(text, kind=f"item:{name}:{'unrun' if did_not_run else 'found'}:{where}"))
    return out
