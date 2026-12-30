"""The DRC and open-link proof of ``passive_placement`` (issues 551, 761), on top of its search.

The move is made on a scratch copy and ``kicad-cli pcb drc`` (zones refilled in memory) judges it against the unmoved
board. It is no substitute for the search: KiCad reports nothing where a part has no courtyard.

- an error-level finding, or a finding of a ``HARD_CHECKS`` kind at any severity, that names a moved part at its new
  place blocks that part, whether or not a like one stood at its old place;
- such a finding that names no moved part and was not there before refuses the whole call;
- warnings naming a moved part are listed, and others that became more are counted by type;
- every net with an open link after the move has its joined copper compared item by item (``net_groups.opened_items``), so a
  link that closed does not make up for one that opened.

A project that hides findings of these kinds from KiCad's report is refused by name, and a run that fails, or a list
that is cut off, places nothing. The user's project is only read.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, drc_limits, kicad_cli, muted_checks, net_groups, placement_anchor, raw_geometry, write_layer
from boardproof.dangling_copper import net_of_uuids

# Copper, courtyard, board edge, hole and rule-area checks: judged at any severity.
HARD_CHECKS = frozenset({
    "clearance", "shorting_items", "tracks_crossing", "zones_intersect", "solder_mask_bridge", "copper_edge_clearance",
    "hole_clearance", "hole_to_hole", "holes_co_located", "courtyards_overlap", "pth_inside_courtyard",
    "npth_inside_courtyard", "malformed_courtyard", "items_not_allowed", "invalid_outline", "creepage",
})
# .kicad_dru constraints whose severity says nothing about where a part may stand.
_TEXT_RULES = frozenset({"silk_clearance", "text_height", "text_thickness"})
_MAX_COPY_BYTES = 512 * 1024 * 1024


class Refused(Exception):
    """Nothing can be proven about the move: the reason says why."""


def _settings_problems(src: Path) -> list[str]:
    """What makes KiCad leave such a finding out of its report."""
    pro, dru_path = src.with_suffix(".kicad_pro"), src.with_suffix(".kicad_dru")
    data = json.loads(pro.read_text(encoding="utf-8")) if pro.is_file() else {}
    severities = data.get("board", {}).get("design_settings", {}).get("rule_severities", {})
    problems = [f"the project sets the check {c} to ignore" for c in sorted(HARD_CHECKS | {"unconnected_items"}) if severities.get(c) == "ignore"]
    raw = dru_path.read_bytes().decode("utf-8") if dru_path.is_file() else None
    lowered, reasons, zero = muted_checks.rules_file(raw, data.get("text_variables") or {})
    problems += reasons
    problems += [f"{row['set_by']} of the .kicad_dru has severity ignore on {row['check']}" for row in lowered or []
                 if row["severity"] == "ignore" and row["check"] not in _TEXT_RULES]
    if named := muted_checks._zero_setters(data.get("net_settings") or {}, zero):
        problems.append(f"a clearance below {muted_checks._SMALLEST_MM} mm is set by {', '.join(named)}: KiCad may report no short there")
    text = src.read_bytes().decode("utf-8")
    if any(muted_checks.odd_local_clearance(t) for t in muted_checks._LOCAL_CLEARANCE.findall(text)):
        problems.append("a pad, footprint or zone has a local clearance of about zero, with which KiCad reports no short")
    return problems


def _named(finding: dict) -> set[str]:
    return {str(i.get("uuid")) for i in finding.get("items", [])}


def _measure(pcb: Path) -> dict:
    """One DRC run of ``pcb``: the judged findings, the warnings and the unconnected pairs per net."""
    report = kicad_cli.run_drc(pcb, refill_zones=True)
    root = write_layer.load(pcb)
    if ignored := {str(e.get("key")) for e in report["ignored_checks"]} & (HARD_CHECKS | {"unconnected_items"}):
        raise Refused(f"KiCad's DRC ignored {', '.join(sorted(ignored))}")
    if len(report["unconnected_items"]) >= drc_limits.list_limit("unconnected_items"):
        raise Refused("KiCad's list of unconnected items is cut off at its limit")
    found = report["violations"]
    kinds = HARD_CHECKS | {v.get("type") for v in found if v.get("severity") != "warning"}
    judged = drc_compare.judged_run(report, pcb, root, kinds=kinds, by_uuid=True)
    warnings = [v for v in found if v.get("type") not in kinds]
    cut = sorted(k for k, n in Counter(v.get("type") for v in warnings).items() if n >= drc_limits.list_limit(k))
    pairs = net_groups.pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    return {"root": root, "judged": judged, "warnings": warnings, "warnings_cut_off": cut,
            "links": {net: len(p) for net, p in pairs.items()}}


def _proven(what: str, run: Any) -> Any:
    try:
        return run()
    except Refused:
        raise
    except Exception as exc:  # noqa: BLE001 - a check that did not run or cannot be read proves nothing
        raise Refused(f"{what} could not judge the board: {exc}") from exc


class Gate:
    """The unmoved board measured once; ``check`` judges one set of new places. ``src`` is only read."""

    def __init__(self, src: Path, outputs: tuple[str, ...] = ()) -> None:
        self.src = src
        self._tmp = tempfile.TemporaryDirectory()
        try:
            if problems := _proven("the project's settings", lambda: _settings_problems(src)):
                raise Refused("KiCad's DRC cannot be relied on for this project: " + "; ".join(problems))
            self.outputs = outputs
            self.unmoved = self._copy("unmoved")
            self.before = _proven("KiCad's DRC", lambda: _measure(self.unmoved))
        except BaseException:
            self.close()
            raise

    def _copy(self, name: str) -> Path:
        """A fresh copy of the project in the scratch folder ``name``."""
        dest = Path(self._tmp.name) / name
        shutil.rmtree(dest, ignore_errors=True)
        return _proven("copying the project", lambda: checkpoint.copy_project(
            self.src, dest, outputs=self.outputs, skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES))

    def close(self) -> None:
        self._tmp.cleanup()

    def __enter__(self) -> Gate:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def check(self, positions: dict[str, tuple[float, float]]) -> dict:
        """``judge`` on a scratch copy moved to ``positions``."""
        moved = self._copy("moved")
        _proven("moving a scratch copy", lambda: placement_anchor.write_positions(moved, positions))
        return self.judge(moved, set(positions))

    def judge(self, pcb: Path, moved: set[str]) -> dict:
        """``blocked`` {reference: finding types}, ``warnings`` {reference: rows}, ``other_warnings_rose``,
        ``warnings_cut_off``, ``connections_lost`` [{net, text}] and ``nets_not_compared`` {net: why} of the board ``pcb``
        with the footprints ``moved`` at new places. Raises ``Refused``."""
        after = _proven("KiCad's DRC", lambda: _measure(pcb))
        owners: dict[str, str] = {}
        for node in after["root"].children:
            if not node.is_atom and node.name == "footprint" and (ref := raw_geometry.reference_of(node)) in moved:
                owners |= dict.fromkeys(drc_compare._uuids(node)[0], ref)
        blocked: dict[str, set[str]] = {}
        rest: dict[str, list] = {"before": [], "after": []}
        for label, run in (("before", self.before), ("after", after)):
            for entry in run["judged"]["violations"]:
                refs = {owners[u] for u in _named(entry["reported"]) if u in owners}
                if not refs:
                    rest[label].append(entry)
                elif label == "after":
                    for ref in refs:
                        blocked.setdefault(ref, set()).add(f"{entry['reported']['type']}: {entry['reported']['description']}")
        if new := _proven("the DRC comparison", lambda: drc_compare.new_findings(
                {**self.before["judged"], "violations": rest["before"]}, {**after["judged"], "violations": rest["after"]}, pcb.name)):
            raise Refused(f"the move brings {drc_compare.new_finding_reason(new)} that name no moved part")
        warnings: dict[str, list[dict]] = {}
        others: dict[str, list[int]] = {}
        for label, run in enumerate((self.before, after)):
            for found in run["warnings"]:
                refs = sorted({owners[u] for u in _named(found) if u in owners})
                if not refs:
                    others.setdefault(found["type"], [0, 0])[label] += 1
                elif label:
                    for ref in refs:
                        warnings.setdefault(ref, []).append({"type": found["type"], "description": found["description"]})
        nets = after["links"]
        lost, unknown = _proven("the comparison of the joined copper", lambda: net_groups.opened_items(
            net_groups.groups_of(self.before["root"], {n: self.before["links"].get(n, 0) for n in nets}, refill=self.unmoved),
            net_groups.groups_of(after["root"], nets, refill=pcb)))
        return {
            "blocked": {ref: sorted(v) for ref, v in sorted(blocked.items())},
            "warnings": warnings,
            "other_warnings_rose": {k: v for k, v in sorted(others.items()) if v[1] > v[0]},
            "warnings_cut_off": sorted({*self.before["warnings_cut_off"], *after["warnings_cut_off"]}),
            "connections_lost": lost,
            "nets_not_compared": unknown,
        }
