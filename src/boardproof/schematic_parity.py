"""What KiCad's schematic parity findings do to the gate's verdict (issue 592).

KiCad grades every parity finding as ``warning`` by default, so a board without a part of its schematic, or
with its LED the wrong way round, had no error. The gate therefore judges a parity finding by its kind, as
long as the netlist guard and the annotation check found nothing wrong with the schematic:

- ``missing_footprint``, ``extra_footprint``, ``duplicate_footprints`` and ``net_conflict`` make the verdict
  FAIL, at whatever severity. One of them set to ``ignore`` is not reported at all: INCOMPLETE.
- A ``net_conflict`` is a warning only when the net is proven to be renamed: its pads are exactly the pads of
  the schematic's net, and its name is not the name of another net of the schematic. KiCad judges copper by the
  name of its net (net classes, custom rules, differential pairs, free pads and more), so KiCad grades the same
  copper once more under the schematic's names: what only that run finds makes the verdict INCOMPLETE. So does a
  net class or a custom rule that can tell the two names apart.
- The pads are compared with the schematic in every run, because KiCad does not list every difference: it skips a
  ``no_connect`` pad whose net only begins with the schematic's name. A difference KiCad does not list is INCOMPLETE.
- The other kinds (value, footprint name, flags, fields, footprint filters) say nothing about a connection.
  They stay warnings and are named in a note.
- A parity finding the project raises to ``error`` is an error like any other: FAIL.

Extra parts marked ``board_only`` (mounting holes, logos) are not compared, as in KiCad
(``drc_test_provider_schematic_parity.cpp``). The nets come from ``kicad-cli sch export netlist``, the export
the DRC itself compares against, and the pads from the board's raw tokens.
"""

from __future__ import annotations

import re
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import kicad_cli, raw_geometry, write_layer

DECIDING = ("missing_footprint", "extra_footprint", "duplicate_footprints", "net_conflict")
OTHER = ("footprint_symbol_mismatch", "footprint_symbol_field_mismatch", "footprint_filters_mismatch")
KINDS = (*DECIDING, *OTHER)

_UPDATE = "Update the board from the schematic in KiCad, then grade again"

Key = tuple[str, str]  # (reference, pad number)


# --- the two sides of the comparison ---------------------------------------------------------


@dataclass(frozen=True)
class Pad:
    uuid: str
    key: Key
    net: str  # "" on no net
    compared: bool = True  # False: a board_only part KiCad does not compare


def _copper(pad: Any) -> bool:
    """False for the pads KiCad gives no number and does not compare: an NPTH and an aperture without copper."""
    atoms = [str(c.value) for c in pad.children if c.is_atom]
    layers = pad.find("layers")
    return atoms[1:2] != ["np_thru_hole"] and layers is not None and any(str(v).endswith(".Cu") for v in layers.values)


def board_pads(root: Any, parts: set[str]) -> list[Pad]:
    """The numbered copper pads of a parsed ``kicad_pcb``, from its raw tokens. KiCad compares the first footprint
    of each reference the schematic has (``parts``); any other one marked ``board_only`` is not compared."""
    table = raw_geometry.net_table(root)
    found = []
    seen: set[str] = set()
    for footprint in root.find_children("footprint"):
        attr = footprint.find("attr")
        reference = raw_geometry.reference_of(footprint)
        board_only = attr is not None and "board_only" in map(str, attr.values)
        compared = not board_only or (reference in parts and reference not in seen)
        seen.add(reference)
        for pad in footprint.find_children("pad"):
            if not _copper(pad):
                continue
            uuid = pad.find("uuid")
            number = next((str(c.value) for c in pad.children if c.is_atom), "")
            found.append(Pad(
                str(uuid.values[0]).lower() if uuid is not None and uuid.values else "",
                (reference, number), raw_geometry.net_name(pad, table), compared,
            ))
    return found


def rename_nets(root: Any, names: dict[str, str]) -> None:
    """Give the nets of a parsed ``kicad_pcb`` other names, on every pad, track, via, shape and zone."""

    def walk(node: Any) -> None:
        for child in node.children:
            if child.is_atom:
                continue
            if child.name in ("net", "net_name") and child.values and child.values[-1] in names:
                write_layer.set_string(child, len(child.values) - 1, names[child.values[-1]])
            walk(child)

    walk(root)


def schematic_nets(root_sheet: Path, timeout: float | None = None) -> tuple[dict[str, set[Key]], set[str]]:
    """``({net name: its (reference, pin) pairs}, every reference)`` of kicad-cli's netlist of the root sheet."""
    with tempfile.TemporaryDirectory(prefix="boardproof-parity-") as tmp:
        parsed = write_layer.load(kicad_cli.export_netlist(root_sheet, Path(tmp) / "netlist.net", timeout))

    def text(node: Any, tag: str) -> str:
        child = node.find(tag)
        if child is None or not child.values:
            raise ValueError(f"the netlist has a {node.name} without a {tag}")
        return str(child.values[0])

    nets: dict[str, set[Key]] = {}
    for net in (n for block in parsed.find_children("nets") for n in block.find_children("net")):
        nets.setdefault(text(net, "name"), set()).update(
            (text(node, "ref"), text(node, "pin")) for node in net.find_children("node")
        )
    parts = {text(c, "ref") for block in parsed.find_children("components") for c in block.find_children("comp")}
    return nets, parts


# --- a renamed net, told from a wrong connection by the pads ------------------------------------


@dataclass(frozen=True)
class Renamed:
    schematic_net: str
    as_in_schematic: str  # the name KiCad would give this board net after an update from the schematic


def _unconnected(name: str) -> bool:
    """KiCad's name for the net of one pin, or of stacked pins, that the schematic leaves open."""
    return name.startswith("unconnected-(")


def renamed_nets(pads: Iterable[Pad], nets: dict[str, set[Key]]) -> dict[str, Renamed]:
    """The board nets that differ from a net of the schematic in nothing but the name.

    Both have the same set of pads, no pad of that set is on any other net or on none (a part can have two pads
    of one number), and the board's name is not a net of the schematic. The pads of an open pin, or of stacked open
    pins, are not joined: KiCad gives each its own net (``..._1``), so there each net may hold only pads of them."""
    on_net: dict[str, set[Key]] = {}
    nets_of: dict[Key, set[str]] = {}
    for pad in pads:
        if pad.compared:
            on_net.setdefault(pad.net, set()).add(pad.key)
            nets_of.setdefault(pad.key, set()).add(pad.net)
    found = {}
    for other, keys in nets.items():
        names = {name for key in keys for name in nets_of.get(key, ())}
        if not names or "" in names or names & nets.keys() or (len(names) > 1 and not _unconnected(other)):
            continue
        if set().union(*(on_net[name] for name in names)) == keys:
            for i, name in enumerate(sorted(names)):
                found[name] = Renamed(other, f"{other}_{i}" if i else other)
    return found


def _wired_differently(pads: Iterable[Pad], nets: dict[str, set[Key]], parts: set[str], renamed: dict[str, Renamed]) -> list[Pad]:
    """The pads that are not on their schematic net under any name."""
    net_of = {key: name for name, keys in nets.items() for key in keys}
    on_net: dict[str, set[Key]] = {}
    for pad in pads:
        on_net.setdefault(pad.net, set()).add(pad.key)
    found = []
    for pad in pads:
        if not pad.compared or pad.key[0] not in parts:
            continue
        other = net_of.get(pad.key, "")
        if pad.net == other or (pad.net in renamed and renamed[pad.net].schematic_net == other):
            continue
        # A further pad of an open pin, or of stacked open pins (jetson U8 10, 11 and 28), as KiCad names it.
        if (_unconnected(other) or nets.get(other) == {pad.key}) and on_net[pad.net] <= nets[other] and re.fullmatch(re.escape(other) + r"_\d+", pad.net):
            continue
        found.append(pad)
    return found


# --- can the project's rules tell the two names apart? ------------------------------------------

# This names the cause for the user; the proof is KiCad's own run under the schematic's names (``Regrade``).
# What a custom rule's expression may read without seeing a net's name. The classes of the two names are compared
# on their own. Everything not listed (NetName, Net, inDiffPair, fromTo, a text variable, a new function) counts as
# reading the name.
_NAME_BLIND = frozenset(
    """type layer netclass net_class hasnetclass hasexactnetclass hascomponentclass reference existsonlayer isplated
    ismicrovia isblindvia isburiedvia isblindburiedvia via_type pad_type pad_number fabrication_property width
    memberof memberofgroup memberoffootprint memberofsheet memberofsheetorchildren
    insidecourtyard insidefrontcourtyard insidebackcourtyard insidearea
    intersectscourtyard intersectsfrontcourtyard intersectsbackcourtyard intersectsarea intersectskeepout
    enclosedbyarea getfield""".split()
)
_PAIR_CONSTRAINT = re.compile(r"\(\s*constraint\s+\"?(diff_pair|skew)")


def _expressions(rule: Any) -> list[str]:
    """The condition of a rule, the expressions of its ``assertion`` constraints and the values of the others."""
    from boardproof import dru

    found = [] if rule.condition is None else [rule.condition]
    for node in dru.tokenize(rule.text):
        for part in node[2:]:
            if isinstance(part, list) and [dru.atom(x) for x in part[:2]] == ["constraint", "assertion"]:
                found += [str(x) for x in part[2:]]
            elif isinstance(part, list) and dru.atom(part[0]) == "constraint":
                found += [str(x) if isinstance(x, str) else dru.render(x) for item in part[2:] if isinstance(item, list) for x in item[1:]]
    return found


def _reads_net_names(rule: Any) -> bool:
    if _PAIR_CONSTRAINT.search(rule.text):  # KiCad finds the two nets of a pair by the end of their names
        return True
    return any(_may_read_a_name(expression) for expression in _expressions(rule))


def _may_read_a_name(expression: str) -> bool:
    if "${" in expression or "\\" in expression:  # an escape can hide a name
        return True
    bare = re.sub(r"'(?:[^'\\]|\\.)*'", " ", expression)
    bare = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mm|mil|in|deg)?\b", " ", bare)
    for word in re.findall(r"[A-Za-z_][\w.]*", bare):
        side, _, name = word.lower().partition(".")
        if word != "L" and (side not in ("a", "b") or name not in _NAME_BLIND):
            return True
    return False


def rules_tell_apart(renamed: dict[str, Renamed], project: dict, dru_text: str | None) -> list[str]:
    """The net class or custom rule that can judge a renamed net differently, one reason per net."""
    from boardproof import board_rules, dru

    readers: list[str] = []
    if renamed and dru_text is not None:
        rules, _version, problems = dru.parse(dru_text)
        problems = [p for p in problems if type(p) is not dru.Unread]  # its text is searched for names below
        readers = [f"custom rule {r.name!r}" for r in rules if _reads_net_names(r)]
        if problems:
            readers.append(f"the rules file could not be fully read ({'; '.join(problems)})")
    reasons = []
    for name, target in sorted(renamed.items()):
        other = target.as_in_schematic
        why = []
        try:
            before, now = (board_rules._netclass_chain(project, n) for n in (other, name))  # noqa: SLF001
            if before != now:
                why.append(f"the net class is {','.join(now)} for the board's name and {','.join(before)} for the schematic's")
        except Exception as exc:  # noqa: BLE001 - a class that cannot be read is not the same class
            why.append(f"the net classes of the two names could not be compared ({type(exc).__name__}: {exc})")
        if readers:
            why.append(f"a rule may read the net's name: {', '.join(readers)}")
        if why:
            reasons.append(
                f"schematic parity: net {name!r} is {other!r} in the schematic (same pads), and the project's rules can "
                f"judge the two names differently: {'; '.join(why)}. {_UPDATE}"
            )
    return reasons


# --- the grade ----------------------------------------------------------------------------------

# Grades the same copper with the given nets renamed (board name -> schematic's name) and returns why the verdict
# under the board's own names does not hold there, or [].
Regrade = Callable[[dict[str, str]], list[str]]


@dataclass
class Grade:
    """``decides`` tells the findings that make the verdict FAIL; the rest is for the answer."""

    decides: Callable[[dict], bool] = lambda _finding: False
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    renamed: list[dict[str, Any]] = field(default_factory=list)


def _item_ids(finding: dict) -> set[str]:
    return {str(item.get("uuid", "")).lower() for item in finding.get("items", [])}


def grade(
    reports: list[dict],
    pcb_path: Path,
    root_sheet: Path,
    project: Callable[[], dict],
    dru_text: Callable[[], str | None],
    regrade: Regrade,
    timeout: float | None = None,
    *,
    netlist_proven: bool = True,
) -> Grade:
    """The effect of the parity findings of ``reports`` (runs with ``--schematic-parity``) on the verdict.

    ``pcb_path`` is the board, ``root_sheet`` its schematic. ``netlist_proven`` False: the gate already found that
    KiCad may not have read the whole schematic, so a finding shows nothing about the board; it does not decide, and
    the verdict is INCOMPLETE. Never raises: a comparison that cannot be made is a reason."""
    out = Grade()
    ignored = {str(c.get("key")) for report in reports for c in report.get("ignored_checks", [])}
    muted = [kind for kind in DECIDING if kind in ignored]
    if muted:
        out.reasons.append(
            f"schematic parity: the project sets {', '.join(muted)} to ignore, so KiCad does not report whether the "
            "board matches its schematic there; set it to warning or error"
        )
    findings = [f for report in reports for f in report.get("schematic_parity", [])]
    others = Counter(
        f.get("type") for f in reports[0].get("schematic_parity", [])
        if f.get("type") not in DECIDING and f.get("severity") == "warning"
    )
    if others:
        listed = ", ".join(f"{count} {kind}" for kind, count in sorted(others.items(), key=str))
        out.notes.append(f"schematic parity: {listed}: part data that differs from the schematic; warnings that do not decide the verdict")

    if not netlist_proven:
        unproven = sorted({str(f.get("type")) for f in findings if f.get("type") in DECIDING})
        if unproven:
            out.reasons.append(
                f"schematic parity: KiCad reports {', '.join(unproven)}, but the schematic it compared with is not "
                "verified (see the other reasons), so this does not show whether the board is wrong"
            )
        return out

    conflicts = [[f for f in r.get("schematic_parity", []) if f.get("type") == "net_conflict"] for r in reports]
    harmless: set[str] = set()  # uuids of the pads on a renamed net
    known: set[str] = set()  # uuids that name exactly one pad or part of the file
    try:
        _compare(conflicts, out, harmless, known, pcb_path, root_sheet, project, dru_text, regrade, timeout)
    except Exception as exc:  # noqa: BLE001 - fail closed: not compared is never a pass
        out.reasons.append(
            "schematic parity: the board's pads (and KiCad's net_conflict findings, if any) could not be fully compared "
            f"with the schematic's nets ({type(exc).__name__}: {exc})"
        )

    def decides(finding: dict) -> bool:
        if finding.get("type") != "net_conflict":
            return finding.get("type") in DECIDING
        ids = _item_ids(finding)
        return ids <= known and not ids <= harmless

    out.decides = decides
    return out


def _compare(
    conflicts: list[list[dict]], out: Grade, harmless: set[str], known: set[str], pcb_path: Path, root_sheet: Path,
    project: Callable[[], dict], dru_text: Callable[[], str | None], regrade: Regrade, timeout: float | None,
) -> None:
    root = write_layer.load(pcb_path)
    nets, parts = schematic_nets(root_sheet, timeout)
    pads = board_pads(root, parts)
    renamed = renamed_nets(pads, nets)

    part_ids = [str(u.values[0]).lower() for f in root.find_children("footprint") if (u := f.find("uuid")) is not None and u.values]
    uses = Counter([p.uuid for p in pads] + part_ids)
    known |= {uuid for uuid, count in uses.items() if uuid and count == 1}
    harmless |= {p.uuid for p in pads if p.net in renamed} & known
    unnamed = max(sum(not ids or not ids <= known for ids in map(_item_ids, run)) for run in conflicts)
    if unnamed:
        out.reasons.append(
            f"schematic parity: {unnamed} net_conflict finding(s) of KiCad name no single pad of the board file (a pad "
            "without a uuid, or a uuid used twice), so a renamed net cannot be told from a wrong connection; save the "
            "board in KiCad, then grade again"
        )
    listed = {uuid for run in conflicts for finding in run for uuid in _item_ids(finding)}
    net_of = {key: name for name, keys in nets.items() for key in keys}
    wrong = [p for p in _wired_differently(pads, nets, parts, renamed) if p.uuid not in known or p.uuid not in listed]
    for found, why in (
        ([p for p in wrong if p.uuid in known], "KiCad does not list them"),
        ([p for p in wrong if p.uuid not in known], "without a uuid of their own they cannot be matched with KiCad's findings"),
    ):
        if found:
            out.reasons.append(
                f"schematic parity: these pads are not on the net the schematic gives them, and {why}: "
                + "; ".join(sorted(
                    f"{p.key[0]}.{p.key[1]} is on {p.net or 'no net'}, in the schematic on {net_of.get(p.key) or 'no net'}"
                    for p in found
                )) + f". {_UPDATE}"
            )
    raised = any(f.get("severity") != "warning" for run in conflicts for f in run)
    for name, target in sorted(renamed.items()):
        other = target.schematic_net
        out.renamed.append({
            "board_net": name, "schematic_net": other, "pads": sorted(f"{ref}.{pin}" for ref, pin in nets[other]),
        })
        out.notes.append(
            f"schematic parity: net {name!r} is {other!r} in the schematic, with the same pads: renamed, not wired differently"
            + (". It is an error here because the project raises net_conflict above warning" if raised else "")
        )
    if renamed:
        out.reasons.extend(rules_tell_apart(renamed, project(), dru_text()))
        out.reasons.extend(regrade({name: target.as_in_schematic for name, target in renamed.items()}))
