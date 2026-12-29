"""The DRC gate of ``passive_placement`` (issue 761): nothing is placed that KiCad's DRC does not accept.

The box search knows part boxes and the outline only, not rule areas, edge, hole or courtyard rules. So the move is
made on a scratch copy and ``kicad-cli pcb drc`` (zones refilled in memory) judges it against the unmoved board:

- an error-level finding, or a finding of a ``HARD_CHECKS`` kind at any severity, that names a moved part at its new
  place blocks that part, whether or not a like one stood at its old place;
- such a finding that names no moved part and was not there before refuses the whole call;
- warnings naming a moved part are listed, and unconnected items are compared by their number per net.

A project that hides findings of this kind from KiCad's report is refused by name, and a run that fails, or a list that
is cut off, places nothing. The user's project is only read.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import (
    checkpoint,
    drc_compare,
    drc_limits,
    kicad_cli,
    muted_checks,
    net_groups,
    placement_anchor,
    raw_geometry,
    write_layer,
)
from boardproof.dangling_copper import net_of_uuids

# Copper, courtyard, board edge, hole and rule-area checks: judged at any severity.
HARD_CHECKS = frozenset({
    "clearance", "shorting_items", "tracks_crossing", "zones_intersect", "solder_mask_bridge", "copper_edge_clearance",
    "hole_clearance", "hole_to_hole", "holes_co_located", "courtyards_overlap", "pth_inside_courtyard",
    "npth_inside_courtyard", "malformed_courtyard", "items_not_allowed", "invalid_outline", "creepage",
})
# .kicad_dru constraints whose severity says nothing about where a part may stand.
_TEXT_RULES = frozenset({"silk_clearance", "text_height", "text_thickness", "assertion"})
_MAX_COPY_BYTES = 512 * 1024 * 1024


class Refused(Exception):
    """Nothing can be proven about the move: the reason says why."""


def _settings_problems(src: Path) -> list[str]:
    """What makes KiCad leave such a finding out of its report."""
    pro, dru_path = src.with_suffix(".kicad_pro"), src.with_suffix(".kicad_dru")
    data = json.loads(pro.read_text(encoding="utf-8")) if pro.is_file() else {}
    design = data.get("board", {}).get("design_settings", {})
    severities = design.get("rule_severities", {})
    problems = [f"the project sets the check {c} to ignore" for c in sorted(HARD_CHECKS) if severities.get(c) == "ignore"]
    raw = dru_path.read_bytes().decode("utf-8") if dru_path.is_file() else None
    lowered, reasons, zero = muted_checks.rules_file(raw, data.get("text_variables") or {})
    problems += reasons
    problems += [f"{row['set_by']} of the .kicad_dru has severity ignore on {row['check']}" for row in lowered or []
                 if row["severity"] == "ignore" and row["check"] not in _TEXT_RULES]
    problems += muted_checks.zero_note(data.get("net_settings") or {}, zero)
    text = src.read_bytes().decode("utf-8")
    if any(muted_checks.odd_local_clearance(t) for t in muted_checks._LOCAL_CLEARANCE.findall(text)):
        problems.append("a pad, footprint or zone has a local clearance of about zero, with which KiCad reports no short")
    return problems


def _uuids_of(node: Any) -> set[str]:
    return {str(n.values[0]) for n in node.iter_all() if not n.is_atom and n.name in ("uuid", "tstamp") and n.values}


def _named(finding: dict) -> set[str]:
    return {str(i.get("uuid")) for i in finding.get("items", [])}


def _measure(pcb: Path) -> dict:
    """One DRC run of ``pcb``: the judged findings, the warnings and the unconnected count per net (None: cut off)."""
    report = kicad_cli.run_drc(pcb, refill_zones=True)
    root = write_layer.load(pcb)
    ignored = {str(e.get("key")) for e in report["ignored_checks"]} & HARD_CHECKS
    if ignored:
        raise Refused(f"KiCad's DRC ignored {', '.join(sorted(ignored))}")
    found = report["violations"]
    kinds = HARD_CHECKS | {v.get("type") for v in found if v.get("severity") != "warning"}
    judged = drc_compare.judged_run(report, pcb, root, kinds=kinds, by_uuid=True)
    warnings = [v for v in found if v.get("type") not in kinds]
    cut = sorted(k for k, n in Counter(v.get("type") for v in warnings).items() if n >= drc_limits.list_limit(k))
    try:
        open_items = net_groups.pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
        unconnected, why = {net: len(p) for net, p in open_items.items()}, ""
    except (checkpoint.Failed, checkpoint.NotVerified) as exc:
        unconnected, why = None, str(exc)
    copper = any(not c.is_atom and c.name in ("segment", "arc", "via", "zone") for c in root.children)
    if unconnected is None and copper:
        raise Refused(f"the unconnected items cannot be compared: {why}")
    return {"judged": judged, "warnings": warnings, "warnings_cut_off": cut, "unconnected": unconnected}


class Gate:
    """The unmoved board measured once; ``check`` judges one set of new places. ``src`` is only read."""

    def __init__(self, src: Path, outputs: tuple[str, ...] = ()) -> None:
        self.src = src
        self._tmp = tempfile.TemporaryDirectory()
        try:
            if problems := _settings_problems(src):
                raise Refused("KiCad's DRC cannot be relied on for this project: " + "; ".join(problems))
            self.pcb = checkpoint.copy_project(
                src, Path(self._tmp.name) / "project", outputs=outputs, skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
            self.before = self._run(self.pcb)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._tmp.cleanup()

    def __enter__(self) -> Gate:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def _run(pcb: Path) -> dict:
        try:
            return _measure(pcb)
        except Refused:
            raise
        except Exception as exc:  # noqa: BLE001 - a DRC that did not run or cannot be read proves nothing
            raise Refused(f"KiCad's DRC could not judge the board: {exc}") from exc

    def check(self, positions: dict[str, tuple[float, float]]) -> dict:
        """``blocked`` {reference: finding types}, ``warnings`` {reference: rows}, ``unconnected_new`` {net: [before,
        after]} and ``warnings_cut_off``. Raises ``Refused`` for a new finding that names no moved part."""
        shutil.copyfile(self.src, self.pcb)
        placement_anchor.write_positions(self.pcb, positions)
        after = self._run(self.pcb)
        owners: dict[str, str] = {}
        for node in write_layer.load(self.pcb).children:
            if not node.is_atom and node.name == "footprint" and (ref := raw_geometry.reference_of(node)) in positions:
                owners |= dict.fromkeys(_uuids_of(node), ref)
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
        try:
            new = drc_compare.new_findings({**self.before["judged"], "violations": rest["before"]},
                                           {**after["judged"], "violations": rest["after"]}, self.pcb.name)
        except checkpoint.NotVerified as exc:
            raise Refused(str(exc)) from exc
        if new:
            raise Refused(f"the move brings {drc_compare.new_finding_reason(new)} that name no moved part")
        warnings: dict[str, list[dict]] = {}
        for found in after["warnings"]:
            for ref in sorted({owners[u] for u in _named(found) if u in owners}):
                warnings.setdefault(ref, []).append({"type": found["type"], "description": found["description"]})
        was, now = self.before["unconnected"], after["unconnected"]
        opened = None if was is None or now is None else {
            net: [was.get(net, 0), n] for net, n in sorted(now.items()) if n > was.get(net, 0)}
        return {
            "blocked": {ref: sorted(v) for ref, v in sorted(blocked.items())},
            "warnings": warnings,
            "warnings_cut_off": sorted({*self.before["warnings_cut_off"], *after["warnings_cut_off"]}),
            "unconnected_new": opened,
        }
