"""compare_drc_results: mark each finding of a pcb_run_drc result as existing or new against a baseline run (issue 311).

Pure and read-only: it compares two results that pcb_run_drc returned, touches no file and runs no DRC. A finding
matches a baseline finding when its section (violations or unconnected_items), type, severity, description and the
sorted list of its items' (description, x, y) agree; uuids are left out because a copy or a re-save may renumber them.
Matching is one to one. A finding whose key cannot be read counts as new, never as existing (P9).

The two runs are comparable only when both carry the same ``rules_digest`` (see ``rules_digest``, which pcb_run_drc
puts into its design_rules), the same severity_all and the same DRC mode ``all_track_errors`` (issue 369). A result that
records no mode (one stored before #330) counts as unknown, never as first-error mode.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

SECTIONS = ("violations", "unconnected_items")


def rules_digest(pcb_path: Path, report: dict) -> str | None:
    """sha256 over the rule settings verify_board pins (the .kicad_pro severities, exclusions, constraints and net
    settings with netclasses and assignments, the normalised .kicad_dru text and the DRC's ignored checks), or None
    when they cannot be read. File paths are not in it, so a copy in another folder gives the same digest."""
    from boardproof import verify_board

    if not Path(pcb_path).with_suffix(".kicad_pro").is_file():
        return None
    try:
        ignored = [c.get("key", "?") for c in report.get("ignored_checks", [])]
        rules = verify_board._current_rules(Path(pcb_path), ignored)
    except Exception:  # noqa: BLE001 - unreadable rules give no digest, which makes a comparison incomplete
        return None
    return hashlib.sha256(json.dumps(rules, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _key(section: str, entry: Any) -> tuple | None:
    if not isinstance(entry, dict) or not all(isinstance(entry.get(f), str) for f in ("type", "severity", "description")):
        return None
    items = entry.get("items")
    if not isinstance(items, list) or not items:
        return None
    keyed = []
    for it in items:
        pos = it.get("pos") if isinstance(it, dict) else None
        if not isinstance(pos, dict) or not isinstance(it.get("description"), str):
            return None
        x, y = pos.get("x"), pos.get("y")
        if not all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in (x, y)):
            return None
        keyed.append((it["description"], round(float(x), 4), round(float(y), 4)))
    return (section, entry["type"], entry["severity"], entry["description"], tuple(sorted(keyed)))


def _line(state: str, key: tuple | None, section: str, entry: Any) -> str:
    if key is None:
        return f"{state}\t{section}\tunreadable\t{entry!r}"
    items = "\t".join(f"{d} @ ({x:.4f}, {y:.4f})" for d, x, y in key[4])
    return f"{state}\t{section}\t{key[1]}\t{key[2]}\t{key[3]}\t{items}"


def _entries(name: str, run: dict, reasons: list[str]) -> list[tuple[str, Any]]:
    out = []
    for section in SECTIONS:
        entries = run.get(section)
        if not isinstance(entries, list):
            reasons.append(f"{name} {section} is missing or not a list: its findings are unknown")
            continue
        out += [(section, e) for e in entries]
    return out


def compare_drc_results(baseline: dict, current: dict) -> dict:
    if not isinstance(baseline, dict) or not isinstance(current, dict):
        return {"status": "error", "reason": "baseline and current must be DRC results (objects)"}
    reasons: list[str] = []
    base, cur = _entries("baseline", baseline, reasons), _entries("current", current, reasons)

    digests = []
    for name, run in (("baseline", baseline), ("current", current)):
        if run.get("status") != "complete":
            reasons.append(f"{name} DRC run is not complete (status {run.get('status')!r})")
        if not isinstance(run.get("severity_all"), bool):
            reasons.append(f"{name} DRC run does not state its severity_all")
        if not isinstance(run.get("all_track_errors"), bool):
            reasons.append(f"{name} DRC run does not state its DRC mode (all_track_errors): unknown, not first-error")
        rules = run.get("design_rules")
        rules = rules if isinstance(rules, dict) else {}
        if not rules.get("project_file"):
            reasons.append(f"{name} DRC run names no project file: it may have run with default rules, not the board's")
        if rules.get("status") != "complete":
            reasons.append(f"{name} design rules were read only partly (status {rules.get('status')!r})")
        if not isinstance(rules.get("rules_digest"), str):
            reasons.append(f"{name} DRC run has no rules_digest: its rules cannot be compared")
        digests.append(rules.get("rules_digest"))
    if digests[0] != digests[1]:
        reasons.append("the two DRC runs used other design rules (rules_digest differs)")
    if baseline.get("severity_all") != current.get("severity_all"):
        reasons.append("the two DRC runs differ in severity_all")
    if baseline.get("all_track_errors") != current.get("all_track_errors"):
        reasons.append("the two DRC runs used other DRC modes (all_track_errors differs)")

    pool: Counter = Counter()
    for section, entry in base:
        key = _key(section, entry)
        if key is None:
            reasons.append(f"baseline {section} entry unreadable, cannot be matched: {entry!r}")
        else:
            pool[key] += 1
    unmatched_base = Counter(pool)

    new, existing, lines = [], [], []
    for section, entry in cur:
        key = _key(section, entry)
        if unmatched_base[key] > 0:  # an unreadable key (None) is never in the pool
            unmatched_base[key] -= 1
            existing.append((key, section, entry))
        else:
            if key is None:
                reasons.append(f"current {section} entry unreadable, counted as new: {entry!r}")
            new.append((key, section, entry))
    resolved = []
    for section, entry in base:
        key = _key(section, entry)
        if unmatched_base[key] > 0:
            unmatched_base[key] -= 1
            resolved.append((key, section, entry))

    def finish(state: str, group: list) -> list:
        group.sort(key=lambda g: _line(state, g[0], g[1], g[2]))
        lines.extend(_line(state, *g) for g in group)
        return [dict(g[2], section=g[1]) if isinstance(g[2], dict) else {"section": g[1], "entry": g[2]} for g in group]

    out_new, out_existing, out_resolved = finish("new", new), finish("existing", existing), finish("resolved", resolved)
    reasons = sorted(set(reasons))
    # A section of unknown findings makes every new/existing mark unreliable, so it never reads as findings.
    section_unknown = any("is missing or not a list" in s for s in reasons)
    status = "findings" if out_new and not section_unknown else ("incomplete" if reasons else "none_found")
    return {
        "status": status,
        "new": out_new,
        "existing": out_existing,
        "resolved": out_resolved,
        "lines": sorted(lines),
        "incomplete_reasons": reasons,
        "summary": {
            "new": len(out_new),
            "existing": len(out_existing),
            "resolved": len(out_resolved),
            "coverage_complete": not reasons,
        },
        "match_key": (
            "section, type, severity, description and the sorted items' (description, x, y) rounded to 0.0001 mm; "
            "uuid ignored"
        ),
        "not_the_gate": "A comparison of two DRC runs, not a verdict on the board and not verify_board.",
    }
