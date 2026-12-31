"""compare_drc_results: mark each finding of a pcb_run_drc result as existing or new against a baseline run (issue 311).

Pure and read-only: it compares two results that pcb_run_drc returned, touches no file and runs no DRC. A finding
matches a baseline finding when its section (violations or unconnected_items), type, severity, description and the
sorted list of its items' (description, x, y) agree; uuids are left out because a copy or a re-save may renumber them.
Matching is one to one. A finding whose key cannot be read counts as new, never as existing (P9).

The two runs are comparable only when both carry the same ``rules_digest`` (see ``rules_digest``, which pcb_run_drc
puts into its design_rules), the same severity_all and the same DRC mode ``all_track_errors`` (issue 369). A result that
records no mode (one stored before #330) counts as unknown, never as first-error mode.

A tool that judges its own write by a DRC before and after it takes the same comparison (issues 604 and 574): ``judged_run``
turns each raw kicad-cli report into such a result and refuses a list KiCad cut at its limit, ``new_findings`` compares the two.
The limits of KiCad's lists are in ``drc_limits``.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import re
import secrets
from collections import Counter
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from boardproof import checkpoint
from boardproof.drc_limits import counts_of, list_limit

SECTIONS = ("violations", "unconnected_items")

# The measured distance in KiCad's words, English and German; with other words a changed figure makes the error new.
_ACTUAL = re.compile(r"(\b(?:actual|tats\S*chlich)\s+)(-?\d+(?:[.,]\d+)?)(?=\s*mm\b)")
# Errors that name a distance which is too small: more of it is better. Any other figure that changes makes the error new.
_DISTANCES = frozenset({"clearance", "copper_edge_clearance", "hole_clearance", "hole_to_hole"})
_RULE_GIVES_ERROR = re.compile(r"\(\s*severity\s+\"?(?:error|exclusion)\b", re.IGNORECASE)


def refuse_cut_lists(report: dict, pcb: Path, *, kinds: Collection[str] | None = None, warnings: bool = False,
                     exempt: Collection[str] = ()) -> None:
    """Raise ``checkpoint.Failed`` (``incomplete``) when a list a before/after comparison relies on is at KiCad's limit: a new
    finding could stay unlisted, and an old one could look new. ``kinds`` names the lists; None means every kind with an error-level
    finding (any severity but ``warning``), and with ``warnings`` every kind. A kind of which only warnings are listed counts too,
    unless the project proves that it has no errors (``_only_warnings``): the errors may be the ones left out. ``exempt`` kinds are proven by the caller in another way."""
    found = [v for v in [*(report.get("violations") or []), *(report.get("schematic_parity") or [])] if isinstance(v, dict)]
    counts = counts_of({"violations": found, "unconnected_items": report.get("unconnected_items") or []})
    cut = {kind for kind, count in counts.items() if count >= list_limit(kind)} - set(exempt)
    if kinds is not None:
        cut &= set(kinds)
    else:
        cut -= {"unconnected_items"}
        if not warnings:
            listed = {v.get("type", "?") for v in found if v.get("severity") != "warning"}
            cut = {kind for kind in cut if kind in listed or not _only_warnings(pcb, kind)}
    if cut:
        raise checkpoint.Failed(
            "incomplete", f"KiCad's DRC stops listing {', '.join(f'{k} at {counts[k]}' for k in sorted(cut))}, so a new finding of that kind "
            "could stay unseen and nothing can be proven: fix these findings first; nothing was written")


def _only_warnings(pcb: Path, kind: str) -> bool:
    """Whether no finding of ``kind`` can be an error on this project: its own severity (KiCad's default where the project states none)
    is below error, and no rule gives error. A rule with a lower severity makes warnings of a kind whose other findings are errors."""
    from boardproof import muted_checks  # imports the write layer and the rules parser

    project, severity = Path(pcb).with_suffix(".kicad_pro"), None
    if project.is_file():
        try:
            severity = json.loads(project.read_text(encoding="utf-8")).get("board", {}).get("design_settings", {}).get("rule_severities", {}).get(kind)
        except (OSError, ValueError, AttributeError):
            return False
    return (severity or muted_checks.KICAD_DEFAULTS.get(kind)) in ("warning", "ignore") and not _a_rule_gives_error(pcb)


def _a_rule_gives_error(pcb: Path) -> bool:
    rules = Path(pcb).with_suffix(".kicad_dru")
    try:
        return rules.is_file() and bool(_RULE_GIVES_ERROR.search(rules.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        return True  # not readable: it may


def checks_off(pcb: str | Path, kinds: Collection[str] | None = None, *, warnings: bool = False, links: bool = False,
               judged: Collection[str] = (), unaffected: Collection[str] = (), rules: Collection[str] | None = None,
               shorts: bool = True, lowered: bool = False) -> list[str]:
    """The DRC checks of the kind a tool judges that the project of ``pcb`` has switched off, one short text each (issue 784):
    a tool that compares a DRC before and after says nothing about them. Read from the .kicad_pro and the .kicad_dru
    (``muted_checks.drc_settings``), so it holds without a DRC run.

    ``kinds`` names the only checks the tool judges, ``rules`` then the .kicad_dru constraints that can hide one (None: every).
    Without ``kinds`` the tool judges errors, or with ``warnings`` every finding: an error check lowered to warning is off for a
    tool that judges errors only, except the ``judged`` ones, which it judges at any severity. ``unaffected`` are checks its change
    cannot break. ``lowered``: with ``kinds``, a lowered check counts like an ignored one. ``links``: the unconnected items are judged. ``shorts``: False for a tool that looks for shorts in its own run.
    Settings that cannot be judged give a ``not known: ...`` entry."""
    from boardproof import muted_checks  # imports the write layer and the rules parser

    try:
        board = Path(pcb)
        if not board.is_file():
            return []  # the tool refuses it
        settings = muted_checks.drc_settings(board, {"ignored_checks": []}, board.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:  # noqa: BLE001 - never silent about what cannot be read
        return [f"not known: the project's rule settings could not be judged ({type(exc).__name__}: {exc})"]
    errors_only = kinds is None and not warnings
    out = []
    for entry in settings["lowered_checks"]:
        check, severity, default = entry["check"], entry["severity"], entry["kicad_default"]
        if entry["set_by"] != "project":
            if rules is None:  # ``check`` is the rule's constraint; one whose checks are not known is named
                hidden = _FAB_CHECKS.get(check)
                wanted = (severity == "ignore" or errors_only) if not hidden else any(
                    c not in unaffected and (severity == "ignore" or (errors_only and c not in judged))
                    and (warnings or c in judged or not _only_warnings(board, c)) for c in hidden)
            else:
                wanted = check in rules and (severity == "ignore" or errors_only or lowered)
            if wanted:
                out.append(f"{check} ({severity}, {entry['set_by']} of the .kicad_dru)")
            continue
        if check in unaffected:
            continue
        if check == "unconnected_items":
            wanted = links and severity == "ignore"
        elif kinds is not None:
            wanted = check in kinds and (severity == "ignore" or lowered)
        elif check in judged or warnings:
            wanted = severity == "ignore"
        else:
            wanted = default == "error"
        if wanted:
            out.append(check if severity == "ignore" else f"{check} ({severity})")
    if shorts and kinds is None and settings.get("shorts_not_ruled_out"):
        out.append(f"shorts: {'; '.join(settings['shorts_not_ruled_out'])}")
    return out + [f"not known: {reason}" for reason in settings.get("incomplete_reasons", [])]


# The DRC check and the .kicad_dru constraint behind each value a fab comparison names (issue 784): by the constraint of a fab
# rule, and by the canonical value name of the capability floor. KiCad has no project severity for a via diameter.
_FAB_CHECKS = {
    "clearance": ("clearance",), "track_width": ("track_width",), "via_diameter": (), "hole_size": ("drill_out_of_range",),
    "annular_width": ("annular_width",), "hole_to_hole": ("hole_to_hole",), "edge_clearance": ("copper_edge_clearance",),
    "silk_clearance": ("silk_overlap", "silk_over_copper"), "text_height": ("text_height",), "text_thickness": ("text_thickness",),
}
_CANONICAL = {"via_drill_mm": "hole_size", "pth_drill_mm": "hole_size", "annular_ring_mm": "annular_width",
              "via_annular_ring_mm": "annular_width"}


def fab_checks_off(pcb: str | Path, values: Collection[str]) -> list[str]:
    """``checks_off`` for a comparison of ``values`` (fab rule constraints or canonical value names) with a fab's limits: the
    DRC checks of those values that the project ignores or lowers. A value without a known check gives a ``not known`` entry."""
    constraints = {_CANONICAL.get(v, v.removesuffix("_mm")) for v in values}
    unknown = sorted(constraints - _FAB_CHECKS.keys())
    known = constraints - set(unknown)
    off = checks_off(pcb, {check for c in known for check in _FAB_CHECKS[c]}, rules=known, shorts=False, lowered=True)
    return off + [f"not known: which DRC check judges {name}" for name in unknown]


def names_checks_off(board: Callable[[Any], Any] = lambda path: path, **judges: Any) -> Callable:
    """Decorator of a propose or confirm function: its answer gets ``checks_off`` (``checks_off`` with ``judges``) when there is
    one. ``board`` gives the board file for the first argument; it is read before the call, which may rename the files."""

    def wrap(function: Callable) -> Callable:
        first = next(iter(inspect.signature(function).parameters))

        @functools.wraps(function)
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                pcb = board(args[0] if args else kwargs[first])
            except Exception:  # noqa: BLE001 - an argument that names no board: the tool refuses it
                pcb = None
            off = checks_off(pcb, **judges) if pcb is not None else []
            result = function(*args, **kwargs)
            return {**result, "checks_off": off} if off and isinstance(result, dict) else result

        run.judges = judges  # what the tests pin per function
        return run

    return wrap


def judged_run(report: dict, pcb: Path, root: Any, *, kinds: Collection[str] | None = None, warnings: bool = False, links: bool = False,
               by_uuid: bool = False, moved: Collection[str] = (), exempt: Collection[str] = ()) -> dict:
    """One raw kicad-cli report of ``pcb`` (parsed: ``root``; run with ``run_drc``'s defaults for severities and track errors) as a result
    ``compare_drc_results`` takes, holding only the findings the caller judges; ``new_findings`` compares two of them.

    Judged are the findings of ``kinds`` at any severity, or, when None, every finding that is not a warning, and with
    ``warnings`` those too; with ``links`` the unconnected items too, one by one. A list among them that is missing or unreadable raises ``checkpoint.NotVerified``, one at KiCad's limit
    ``checkpoint.Failed`` (``refuse_cut_lists``).

    A finding is known by its words and places. With ``by_uuid`` an item whose uuid the board file stores is known by it
    instead, and the finding's own description is left out: an edited item reports another position, and KiCad names the two
    nets of one short in either order from run to run. The description stays for a finding that names an item of
    ``moved``: its figures say how bad it is, and only one whose measured distance alone grew is still the old one (``_eased``). A finding without items
    (``missing_footprint``) is known by its description.
    A finding that names a uuid two items share is never an old one, in either form: the report looks an item up by its uuid,
    so it gives the words and the place of the last item with it for all of them (measured, kicad-cli 10.0.9)."""
    wanted = ("violations", *(("unconnected_items",) if links else ()))
    for section in wanted:
        if not isinstance(report.get(section), list):
            raise checkpoint.NotVerified(f"CRITICAL: the {section} list of the DRC report is unreadable; refused",
                                         [checkpoint.mismatch(Path(pcb).name, section, "a list", type(report.get(section)).__name__)])
    refuse_cut_lists(report, pcb, kinds=kinds, warnings=warnings, exempt=exempt)
    if links:
        refuse_cut_lists(report, pcb, kinds=("unconnected_items",))

    def judged(v: Any) -> bool:
        if not isinstance(v, dict) or not isinstance(v.get("type"), str):
            return True  # unreadable: the comparison says so
        return v["type"] not in exempt and (warnings or v.get("severity") != "warning" if kinds is None else v["type"] in kinds)

    stored, shared = _uuids(root)
    known = [stored if by_uuid else None, shared, moved]
    project = Path(pcb).with_suffix(".kicad_pro").is_file()
    return {
        "status": "complete", "severity_all": True, "all_track_errors": True,
        "violations": [_known(v, *known) for v in report["violations"] if judged(v)],
        "unconnected_items": [_known(v, *known) for v in report["unconnected_items"]] if links else [],
        "design_rules": {"status": "complete", "project_file": Path(pcb).with_suffix(".kicad_pro").name if project else "none: KiCad's defaults",
                         "rules_digest": rules_digest(pcb, report) if project else _digest_without_project(pcb, report)},
    }


def told_apart(findings: list[dict], root: Any) -> list[dict]:
    """Findings of the board ``root`` as ``compare_drc_results`` tells them apart, by words and places (issue 642): one on a uuid
    that two items share matches nothing, one without items is known by its words. ``reported`` holds KiCad's own entry."""
    shared = _uuids(root)[1]
    return [_known(v, None, shared, ()) for v in findings]


def compare_graded(before: list[dict], after: list[dict], *, same_rules: bool) -> dict:
    """``compare_drc_results`` for two lists of ``told_apart`` from the gate's own kind of run (all severities, all track errors,
    zones refilled). Whether the rules are the same is the gate's finding, not read again here."""
    def run(entries: list[dict], rules: str) -> dict:
        return {"status": "complete", "severity_all": True, "all_track_errors": True, "violations": entries, "unconnected_items": [],
                "design_rules": {"status": "complete", "project_file": "the graded board's", "rules_digest": rules}}

    return compare_drc_results(run(before, "pinned"), run(after, "pinned" if same_rules else "changed"))


def _uuids(root: Any) -> tuple[set[str], set[str]]:
    """The uuids of a parsed board file that name one item each, and (in the form of ``_as_one``) those that two items share.
    KiCad makes up a new one per run for an item without."""
    found = [n.children[0].to_string().strip('"') for n in root.iter_all() if not n.is_atom and n.name in ("uuid", "tstamp") and n.values]
    items = Counter(_as_one(u) for u in found)
    shared = {u for u, n in items.items() if n > 1}
    return {u for u in found if _as_one(u) not in shared}, shared


def shared_uuid(root: Any, uid: str) -> bool:
    return _as_one(uid) in _uuids(root)[1]


def _as_one(uid: str) -> str:
    """One form for the spellings KiCad reads as the same uuid: capitals, braces, no dashes, up to eight digits for the end of an
    otherwise zero one."""
    return uid.strip("{}").replace("-", "").lower().rjust(32, "0")


def _digest_without_project(pcb: Path, report: dict) -> str:
    rules = Path(pcb).with_suffix(".kicad_dru")
    return hashlib.sha256((rules.read_bytes() if rules.is_file() else b"") + repr(report.get("ignored_checks")).encode()).hexdigest()


def _known(entry: Any, stored: Collection[str] | None, shared: Collection[str], moved: Collection[str]) -> Any:
    items = entry.get("items") if isinstance(entry, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return entry
    if any(_as_one(str(i.get("uuid"))) in shared for i in items):
        told = {**entry, "description": f"{entry.get('description')} (two items of the board share a uuid it names, so it counts as new)", "shared_uuid": True}
        return {**entry, "description": secrets.token_hex(8), "reported": told}  # matches nothing
    if not items:  # the comparison needs one: the words stand in for it
        return {**entry, "reported": entry, "items": [{"description": "no item", "pos": {"x": 0.0, "y": 0.0}}]}
    if stored is None:
        return {**entry, "reported": entry}
    touched = any(i.get("uuid") in moved for i in items)
    return {**entry, "description": entry.get("description") if touched else "", "touched": touched, "reported": entry,
            "items": [{"description": i["uuid"], "pos": {"x": 0.0, "y": 0.0}} if i.get("uuid") in stored else i for i in items]}


def new_findings(before: dict, after: dict, name: str) -> list[dict]:
    """The findings of ``after`` that ``before`` (two results of ``judged_run``) does not have, as kicad-cli reported them.
    Raises ``checkpoint.NotVerified`` when the two runs cannot be compared, so an empty list is a proof."""
    compared = compare_drc_results(before, after)
    if compared["incomplete_reasons"]:
        raise checkpoint.NotVerified(f"CRITICAL: the DRC before and after cannot be compared: {'; '.join(compared['incomplete_reasons'])}; refused",
                                     [checkpoint.mismatch(name, "DRC comparison", "complete", r) for r in compared["incomplete_reasons"]])
    gone, new = list(compared["resolved"]), []
    for v in compared["new"]:
        old = next((g for g in gone if _eased(g, v)), None)
        if old is None:
            new.append(v["reported"])
        else:
            gone.remove(old)
    return new


def _eased(old: dict, new: dict) -> bool:
    """Whether ``new`` is ``old`` on a moved item, the same items and the same words, the required distance included, and only the
    measured distance is larger."""
    if not (old.get("touched") and new.get("touched") and new["type"] in _DISTANCES) or any(old[k] != new[k] for k in ("section", "type", "severity", "items")):
        return False
    before, after = _measured(old["description"]), _measured(new["description"])
    return before is not None and after is not None and before[0] == after[0] and after[1] > before[1]


def _measured(description: str) -> tuple[str, float] | None:
    """The words without the measured distance, and that distance; None unless they name exactly one."""
    found = _ACTUAL.findall(description)
    return (_ACTUAL.sub(r"\1#", description), float(found[0][1].replace(",", "."))) if len(found) == 1 else None


def new_finding_reason(new: list[dict], what: str = "new error-level DRC finding(s)") -> str:
    """``new_findings`` in words, for a refusal. A finding on a uuid that two items share counts as new because it cannot be told from an
    old one, so it is not said that the change made it."""
    shared = sum(1 for v in new if v.get("shared_uuid"))
    said = [f"{len(new) - shared} {what}"] if len(new) > shared else []
    if shared:
        said.append(f"{shared} DRC finding(s) on a uuid that two items of the board share, so it cannot be told whether they were there before: fix these first")
    return " and ".join(said)


def new_finding_mismatches(new: list[dict], name: str) -> list[dict]:
    """One ``checkpoint.mismatch`` per finding of ``new_findings``, with the words KiCad gave it."""
    return [checkpoint.mismatch(name, f"DRC {v['type']}", "absent before", {"description": v["description"], "items": [
        {k: i.get(k) for k in ("uuid", "description", "pos")} for i in v["items"]]}) for v in new]


def rules_digest(pcb_path: Path, report: dict) -> str | None:
    """sha256 over the rule settings verify_board pins (the .kicad_pro severities, exclusions, constraints and net
    settings with netclasses and assignments, the .kicad_dru bytes and the DRC's ignored checks), or None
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


def _lowered(*runs: dict) -> list[dict] | None:
    """The ``lowered_checks`` of the runs, each once; None when a run does not state them."""
    if any(not isinstance(run.get("lowered_checks"), list) for run in runs):
        return None
    every = [e for run in runs for e in run["lowered_checks"]]
    return [e for i, e in enumerate(every) if e not in every[:i]]


def compare_drc_results(baseline: dict, current: dict) -> dict:
    if not isinstance(baseline, dict) or not isinstance(current, dict):
        return {"status": "error", "reason": "baseline and current must be DRC results (objects)"}
    reasons: list[str] = []
    from boardproof import drc_summary  # imports the output rules, which this module does without

    baseline, lost = drc_summary.complete_of(baseline)
    if lost:
        reasons.append(f"baseline: {lost}")
    current, lost = drc_summary.complete_of(current)
    if lost:
        reasons.append(f"current: {lost}")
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
        # checks switched off or lowered in either run (pcb_run_drc names them): "none_found" says nothing about an ignored one
        "lowered_checks": _lowered(baseline, current),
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
