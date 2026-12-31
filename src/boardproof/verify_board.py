"""The acceptance gate: the only thing allowed to call a board routed or done.

Contract: pivot-ladder ticket 3 and
docs/ARCHITECTURE.md decision 14. Every figure comes from ``kicad-cli`` output,
never from ``kicad_tools`` properties or a router's own score. The rule
settings DRC grades against are read from the project files only to detect
tampering (a downgrade leaves no trace in the report itself).
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
import shutil
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Literal, get_args

from boardproof import (
    copy_measure, drc_labels, kicad_cli, kicad_lock, muted_checks, net_propagation, output_detail, owner_report, own_warnings, raw_geometry, rule_files, rule_loosening,
    schematic_parity, whole_sheets, write_layer,
)
from boardproof.drc_limits import truncated_codes as _truncated_codes

Parity = Literal["required", "not_applicable"]
PARITY_MODES: tuple[str, ...] = get_args(Parity)

# The gate always runs kicad-cli this many times (decision 14); a caller cannot lower it.
GATE_RUNS = 3

_MAX_COPY_BYTES = 300 * 1024 * 1024
_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules"}

_DRU_SEVERITY = re.compile(r"\(\s*severity\s+\w+\s*\)")

_Drc = Callable[..., dict]


# --- the graded copy ---------------------------------------------------------


def _left_out(directory: str, names: list[str]) -> list[str]:
    """What no copy of a project takes."""
    return [n for n in names if n in _SKIP_DIRS or n.endswith("-backups") or kicad_lock.is_lock_name(n)]


def _directory_size(root: Path, ignore: copy_measure.Ignore = _left_out, max_bytes: int | None = None, purpose: str = "",
                    named: str | None = None) -> int:
    """``copy_measure.measure`` of a project folder: the bytes a copy of it reads, or ``CopyRefused``."""
    return copy_measure.measure(root, ignore, max_bytes, purpose=purpose, named=named)


def _copy_project(pcb_path: Path, dest: Path) -> Path:
    """Copy the board's whole project directory (sheets, libraries, rules, lib
    tables) so ``kicad-cli`` sees what it would see in place, and the original is
    never touched. Other boards in the same directory are left out."""
    source = pcb_path.parent

    def _ignore(directory: str, names: list[str]) -> list[str]:
        skipped = _left_out(directory, names)
        if Path(directory) == source:
            skipped += [n for n in names if n.endswith(".kicad_pcb") and n != pcb_path.name]
        return skipped

    _directory_size(source, _ignore, _MAX_COPY_BYTES, " for grading", named=pcb_path.name)
    shutil.copytree(source, dest, ignore=_ignore, dirs_exist_ok=True)
    return dest / pcb_path.name


@contextmanager
def _graded_copy(pcb_path: Path) -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield _copy_project(pcb_path, Path(tmp))


# --- reading a report --------------------------------------------------------


def _board_nets(load: Callable[[], Any], reassigned: set[str] | None, notes: list[str]) -> Any:
    """``report_nets.BoardNets`` of the graded file, or None (with a note) when its nets cannot be read. ``reassigned``: the uuids of
    copper that KiCad puts on another net than the file does (issue 332); they tell no net, the report's text does. None when that was
    not compared: then no uuid is used."""
    from boardproof import dangling_copper, report_nets  # they import checkpoint, which imports this module

    try:
        root = load()
        known = {} if reassigned is None else dangling_copper.net_of_uuids(root, raw_geometry.net_table(root))
        return report_nets.BoardNets.of_board(root, {u: n for u, n in known.items() if u not in (reassigned or ())})
    except Exception as exc:  # noqa: BLE001 - fail closed: no net is named, never the printed text as if it were the name
        notes.append(f"the nets of the board file could not be read, so no unconnected item names its net ({type(exc).__name__}: {exc})")
        return None


def _positions(entry: dict) -> tuple:
    """Rounded, sorted item positions of an entry.

    Item uuids are NOT usable as identity: pads without a ``(uuid)`` in the file
    get a fresh runtime uuid on every kicad-cli run (observed on the golden
    board), so the same violation would look new each time.
    """
    return tuple(
        sorted(
            (round(i.get("pos", {}).get("x", 0.0), 3), round(i.get("pos", {}).get("y", 0.0), 3))
            for i in entry.get("items", [])
        )
    )


def _signature(violation: dict) -> tuple:
    """Identity of a violation across runs: type + item descriptions and positions."""
    items = sorted(
        (
            item.get("description", ""),
            round(item.get("pos", {}).get("x", 0.0), 3),
            round(item.get("pos", {}).get("y", 0.0), 3),
        )
        for item in violation.get("items", [])
    )
    return (violation.get("type"), tuple(items))


def _severity_class(violation: dict) -> str:
    """``"error"`` or ``"warning"``.

    A marker KiCad reports as excluded keeps its underlying severity when it has
    one; if only the string ``exclusion`` is present the underlying severity is
    unknown and counts as an error (the gate has no waivers). Anything else
    unrecognised also counts as an error and is surfaced separately. A finding of a
    copper check counts as an error whatever its severity (issue 591).
    """
    return "warning" if violation.get("severity") == "warning" and not muted_checks.is_copper_finding(violation) else "error"


def _classify(report: dict) -> tuple[dict[tuple, dict], dict[tuple, dict], set[str]]:
    """Errors and warnings of one report (violations and schematic parity),
    de-duplicated by signature, plus any severity string we do not recognise."""
    errors: dict[tuple, dict] = {}
    warnings: dict[tuple, dict] = {}
    unknown: set[str] = set()
    seen: dict[tuple, int] = {}
    for violation in [*report.get("violations", []), *report.get("schematic_parity", [])]:
        severity = violation.get("severity")
        if severity not in ("error", "warning", "exclusion"):
            unknown.add(str(severity))
        target = errors if _severity_class(violation) == "error" else warnings
        # Distinct markers can share type, descriptions and positions (repeated silk
        # overlaps); an ordinal keeps each, and the same ordinal in another run still merges.
        signature = _signature(violation)
        ordinal = seen[signature] = seen.get(signature, 0) + 1
        target[(*signature, ordinal)] = violation
    return errors, warnings, unknown


def _unconnected(report: dict, nets: Any = None) -> dict[tuple, dict]:
    """Unconnected entries keyed by (net, texts, positions, ordinal). The net is the name in the board file (``nets``, a
    ``report_nets.BoardNets``; issue 605), or None when it is not exactly one net of the board: then the items' texts
    are part of the key, so entries of two such nets never collapse into one."""
    found: dict[tuple, dict] = {}
    seen: dict[tuple, int] = {}
    for entry in report.get("unconnected_items", []):
        net = nets.of_entry(entry) if nets is not None else None
        texts = () if net is not None else tuple(sorted(str(i.get("description", "")) for i in entry.get("items", [])))
        key = (net, texts, _positions(entry))
        ordinal = seen[key] = seen.get(key, 0) + 1  # repeats stay distinct, and merge across runs
        found[(*key, ordinal)] = entry
    return found


def _unclear_uuids(root: Any) -> set[str]:
    """The uuids (``drc_compare._as_one``) that board items share which are not all on one net; an item without a net, such as a
    text or a footprint, is on none. KiCad may print any of them."""
    from boardproof import changed_copper  # they import checkpoint, which imports this module

    table = raw_geometry.net_table(root)
    nets: dict[str, set[str | None]] = {}
    for node in root.iter_all():
        if node.is_atom:
            continue
        net = next((c for c in node.children if not c.is_atom and c.name == "net" and c.values), None)
        for uid in changed_copper._ids(node):
            nets.setdefault(uid, set()).add(raw_geometry.net_node_name(net, table) if net is not None else None)
    return {uid for uid, names in nets.items() if len(names) > 1}


def _uncertain_nets(load: Callable[[], Any], entries: list[dict], notes: list[str]) -> list[bool]:
    """Per unconnected entry, whether the net KiCad prints for it may be another item's: KiCad looks an item up by its uuid, and
    items of different nets, or one without a net, can share one (issue 575). It is a label: no entry is dropped, and the verdict does not read it."""
    if not entries:
        return []
    from boardproof import drc_compare

    try:
        unclear = _unclear_uuids(load())
    except Exception as exc:  # noqa: BLE001 - not checked is not certain
        notes.append(f"which unconnected items name a certain net could not be checked ({type(exc).__name__}: {exc})")
        return [True] * len(entries)
    found = [any(drc_compare._as_one(str(i.get("uuid"))) in unclear for i in e.get("items", [])) for e in entries]
    if any(found):
        notes.append(f"{sum(found)} unconnected item(s) name an item whose uuid the board also gives to an item of another net or of none: "
                     "KiCad prints the net and the place of one of them for all, so net and position are not certain there (net_uncertain); the count is right")
    return found


def _union(per_run: list[dict[tuple, dict]]) -> dict[tuple, dict]:
    merged: dict[tuple, dict] = {}
    for found in per_run:
        merged.update(found)
    return merged


# --- the rules the board is graded against ------------------------------------


def _strip_colors(value: Any) -> Any:
    """Drop cosmetic colour keys so a recolour is not read as a rules change."""
    if isinstance(value, dict):
        # netclass_assignments is keyed by net name, and a net may be called /led_color (issue 481)
        return {
            k: v if k == "netclass_assignments" else _strip_colors(v)
            for k, v in value.items()
            if not k.endswith("_color")
        }
    if isinstance(value, list):
        return [_strip_colors(v) for v in value]
    return value


def _project_json(project: Path) -> dict:
    """The .kicad_pro, or ValueError where Python's json would hide what KiCad reads: what only Python accepts
    (``NaN``, ``Infinity``, a lone surrogate: kicad-cli 10.0.9 then loads no project settings and says nothing; a
    number beyond a double: it aborts), a NUL (KiCad reads the name ``CLR``, NUL, ``x`` as ``CLR``), a repeated key
    (Python drops the earlier value unseen) and a file that is not one object (issue 550)."""

    def refuse(what: str) -> Any:
        raise ValueError(f"{project.name}: KiCad may read this .kicad_pro differently or not at all ({what})")

    def number(text: str, kind: Callable[[str], Any]) -> Any:
        return kind(text) if math.isfinite(float(text)) else refuse("a number beyond a double")

    def unique(pairs: list[tuple[str, Any]]) -> dict:
        found = dict(pairs)
        return found if len(found) == len(pairs) else refuse("a key is repeated in one object")

    data = json.loads(project.read_text(encoding="utf-8"), object_pairs_hook=unique,
                      parse_float=lambda text: number(text, float), parse_int=lambda text: number(text, int),
                      parse_constant=lambda token: refuse(f"{token} is not JSON"))
    if not isinstance(data, dict):
        refuse("it is not an object")
    text = "".join(_strings(data))
    if any("\ud800" <= c <= "\udfff" for c in text):
        refuse("a lone surrogate")
    if "\0" in text:
        refuse("a NUL character")
    return data


def _strings(value: Any) -> Iterator[str]:
    """Every string and key of a parsed json value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _current_rules(pcb_path: Path, ignored_checks: list[str]) -> dict[str, Any]:
    """The rule settings the gate pins and compares: everything that can change
    what DRC reports without leaving a trace in the report itself."""
    rules: dict[str, Any] = {
        "rule_severities": {},
        "drc_exclusions": [],
        "constraints": {},
        "net_settings": {},
        **rule_loosening.project_sections({}),
        "dru_severity_clauses": [],
        "dru_sha256": None,
        "ignored_checks": sorted(ignored_checks),
    }
    project = pcb_path.with_suffix(".kicad_pro")
    if project.is_file():
        data = _project_json(project)
        try:
            design = data.get("board", {}).get("design_settings", {})
            rules["rule_severities"] = dict(sorted(design.get("rule_severities", {}).items()))
            rules["drc_exclusions"] = sorted(map(str, design.get("drc_exclusions", [])))
            rules["constraints"] = design.get("rules", {})
            rules["net_settings"] = _strip_colors(data.get("net_settings", {}))
            rules |= rule_loosening.project_sections(data)  # each can switch a rule off alone (issue 588)
        except (AttributeError, TypeError) as exc:  # a wrong type a reader here cannot pass over: name it (issue 576)
            raise ValueError(f"{project.name}: {rule_files.wrong_types(data) or exc}") from exc
    raw = _dru_raw(pcb_path)
    if raw is not None:
        rules["dru_sha256"] = rule_loosening._dru_sha(raw)  # the bytes: a line break can decide what is a comment (issue 550)
        rules["dru_severity_clauses"] = sorted(
            re.sub(r"\s+", " ", match.group(0)) for match in _DRU_SEVERITY.finditer(raw)
        )
    return rules


def _ignored_keys(report: dict) -> list[str]:
    return [c.get("key", "?") for c in report.get("ignored_checks", [])]


def snapshot_rules(pcb_path: str | Path, *, drc: _Drc | None = None) -> dict:
    """Pin the rule settings a board is graded against (one DRC run for ``ignored_checks``)."""
    pcb_path = Path(pcb_path)
    # all_track_errors off: only ignored_checks is read, and the flag costs run time (issue 330).
    run_drc = drc or functools.partial(kicad_cli.run_drc, all_track_errors=False)
    with _graded_copy(pcb_path) as board:
        # No refill: ignored_checks is a rule setting a zone fill cannot change (issue 323).
        report = run_drc(board, refill_zones=False, schematic_parity=False)
    return _snapshot(pcb_path, report)


def _snapshot(pcb_path: Path, report: dict) -> dict:
    # dru_text is kept beside the pinned keys, never compared: it only lets a mismatch list the rule changes (issue 357).
    # dru_raw: the same file without newline translation, for the loosening comparison (issue 481).
    snapshot = {**_current_rules(pcb_path, _ignored_keys(report)), "dru_text": _dru_text(pcb_path),
                "dru_raw": _dru_raw(pcb_path), "text_variables": _text_variables(pcb_path)}
    return {**snapshot, "raw_digest": rule_loosening.raw_digest(snapshot)}


BASELINE_DIR = ".boardproof"  # next to the board, owned by boardproof, never read by KiCad (issue 363)


def rules_digest(rules: dict) -> str:
    """sha256 of the pinned keys (``dru_text`` and the digest itself left out), canonical JSON."""
    beside = ("dru_text", "rules_digest", "baseline_path", "raw_digest", "known_warnings", *rule_loosening.STORED_RAW)
    pinned = {k: v for k, v in rules.items() if k not in beside}
    return hashlib.sha256(json.dumps(pinned, sort_keys=True).encode("utf-8")).hexdigest()


def pin_baseline_file(pcb_path: str | Path, *, drc: _Drc | None = None) -> dict:
    """Pin the rules and write them, with the .kicad_dru text, to ``.boardproof/<board>.rule_baseline.json``
    beside the board. Returns the path and the digests, never the rules text (issue 363). The file also holds the board's
    warnings (``known_warnings``, issue 642), of which the answer gives the number."""
    from boardproof import known_warnings  # drc_compare imports checkpoint, which imports this module

    pcb_path = Path(pcb_path)
    snapshot = _snapshot_with_warnings(pcb_path, drc)
    snapshot["rules_digest"] = rules_digest(snapshot)
    path = pcb_path.parent / BASELINE_DIR / f"{pcb_path.stem}.rule_baseline.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(snapshot, indent=1), encoding="utf-8")
    warned = rule_files.warning(pcb_path, every_value=True)  # issue 480: the pinned rules may be KiCad's defaults
    hidden = ("dru_text", *rule_loosening.STORED_RAW)
    out = {k: v for k, v in snapshot.items() if k not in hidden} | {"baseline_path": str(path)}
    out[known_warnings.KEY] = known_warnings.without_entries(snapshot[known_warnings.KEY])
    return out | ({"rules_warning": warned} if warned else {})


def _snapshot_with_warnings(pcb_path: Path, drc: _Drc | None) -> dict:
    """``snapshot_rules`` from one run with the flags of the gate's runs, so that its warnings are those the gate would list. When
    that run or its warnings cannot be read, the rules are pinned all the same and the file says why it holds no warnings."""
    from boardproof import known_warnings

    problems: list[str] = []
    try:
        with _graded_copy(pcb_path) as board:
            sheet = board.with_suffix(".kicad_sch")
            report = (drc or kicad_cli.run_drc)(board, refill_zones=True, schematic_parity=sheet.is_file())
            if sheet.is_file():
                problems = _parity_doubts(sheet)
    except (kicad_cli.KicadCliError, OSError, ValueError) as exc:
        return {**snapshot_rules(pcb_path, drc=drc), known_warnings.KEY: known_warnings.not_read(f"{type(exc).__name__}: {exc}")}
    snapshot = _snapshot(pcb_path, report)
    try:
        state = known_warnings.pinned(list(_classify(report)[1].values()), _cut_warnings(_truncated_codes(report)),
                                      lambda: write_layer.load(pcb_path), _run_of(pcb_path, report, problems))
    except Exception as exc:  # noqa: BLE001 - the pin of the rules does not depend on the warnings
        state = known_warnings.not_read(f"{type(exc).__name__}: {exc}")
    return {**snapshot, known_warnings.KEY: state}


def _parity_doubts(sheet: Path) -> list[str]:
    """The gate's own checks of the sheet tree, for the pin. ``sheet`` is on a scratch copy: the load check rewrites sub-sheets."""
    try:
        memo: dict[Path, Any] = {}
        return [*_annotation_problems_in(sheet, memo), *_netlist_count_problems(sheet, None, None, memo)]
    except Exception as exc:  # noqa: BLE001 - not checked is not proven, and the pin of the rules goes on
        return [f"{type(exc).__name__}: {exc}"]


def _run_of(pcb_path: Path, report: dict, schematic_problems: list[str]) -> dict:
    """What decides which warnings a run can show, for ``known_warnings``. Parity is ``proven`` only when the checks of the sheet
    tree found nothing: kicad-cli reports no parity finding, with exit code 0, for a schematic it cannot read."""
    if not pcb_path.with_suffix(".kicad_sch").is_file():
        parity = "no_schematic"
    else:
        parity = "proven" if not schematic_problems and isinstance(report.get("schematic_parity"), list) else "unproven"
    return {"parity": parity, "kicad_version": report.get("kicad_version")}


def _cut_warnings(truncated: list[str]) -> list[str]:
    """The cut kinds a warning can be of; a finding of a copper check is always an error (``_severity_class``)."""
    return [code for code in truncated if code != "unconnected_items" and code not in muted_checks.COPPER_CHECKS]


def load_baseline_file(path: str | Path) -> tuple[dict | None, str | None]:
    """The baseline a file holds, or why it cannot be used (missing, unreadable, malformed, edited)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, f"baseline file unusable ({type(exc).__name__}: {exc}); pin again"
    if not isinstance(data, dict) or not isinstance(data.get("rules_digest"), str):
        return None, "baseline file malformed: no rules_digest; pin again with pin_rule_baseline"
    text = data.get("dru_text")
    if text is not None and not isinstance(text, str):
        return None, "baseline file malformed: dru_text is not text; pin again"
    # An older file (no raw_digest, or the collapsed dru_sha256) still loads, so its rule changes can be listed;
    # rule_loosening.grade_rules_text refuses it as a match (issue 550).
    raw_edited = "raw_digest" in data and data["raw_digest"] != rule_loosening.raw_digest(data)
    if rules_digest(data) != data["rules_digest"] or not rule_loosening.pinned_sha_fits(data) or raw_edited:
        return None, "baseline file edited: its contents no longer match the digests it records; pin again"
    return data, None


def _dru_raw(pcb_path: Path) -> str | None:
    dru = pcb_path.with_suffix(".kicad_dru")
    return dru.read_bytes().decode("utf-8") if dru.is_file() else None


def _dru_raw_or_none(pcb_path: Path) -> str | None:
    """None also for a file that cannot be read: ``_current_rules`` reports that one."""
    try:
        return _dru_raw(pcb_path)
    except (OSError, ValueError):
        return None


def _short_run_needed(pcb_path: Path, raw: str | None) -> bool:
    """Issue 591: False only when none of the settings known to hide a short is there."""
    try:
        return not muted_checks.clearances_are_plain(_current_rules(pcb_path, []), raw, _board_text(pcb_path)())
    except Exception:  # noqa: BLE001 - fail closed
        return True


def _missing_lists(report: Any, schematic_parity: bool) -> str | None:
    """Issue 859: the lists a DRC report was asked for and does not hold, or None. KiCad writes each of them, also empty; a
    report without one is not the report that was asked for, and a list that is not there is never an empty one."""
    keys = ("violations", "unconnected_items", *(("schematic_parity",) if schematic_parity else ()))
    missing = [key for key in keys if not isinstance(report, dict) or not isinstance(report.get(key), list)]
    return f"the DRC report has no list of {', '.join(missing)} (not read as clean)" if missing else None


def _require_lists(report: Any, schematic_parity: bool) -> dict:
    if why := _missing_lists(report, schematic_parity):
        raise ValueError(why)
    return report


def _scratch_run(pcb_path: Path, edit: Callable[[Path], None], drc: _Drc, **flags: bool) -> dict:
    """The DRC report of a scratch copy of the project after ``edit(copied board)``: the gate's extra runs (issues 591 and
    592). Raises when the run fails or its report cannot be read, so that a caller never takes that as clean."""
    with _graded_copy(pcb_path) as copy:
        edit(copy)
        report = drc(copy, **{"refill_zones": False, "schematic_parity": False, **flags})
    return _require_lists(report, False)  # its callers ask for no parity


def _short_run(pcb_path: Path, raw: str | None, progress: _Progress, drc: _Drc) -> dict:
    """One more DRC on a scratch copy whose rules end in ``muted_checks.SHORT_RULE``: whether KiCad reads the .kicad_dru,
    and the shorts that net classes, rules and local clearances can hide (``report``). A failure means that nothing was shown: the run only ever
    makes a verdict stricter."""
    from boardproof import dru

    text = raw if raw is not None and raw.strip() else "(version 1)\n"

    def prepare(copy: Path) -> None:
        muted_checks.drop_local_clearances(copy)
        dru.save_probed(copy, text, (muted_checks.SHORT_RULE,))

    try:
        run = progress.timed("DRC for shorts at any clearance and for a .kicad_dru that KiCad ignores", drc)
        report = _scratch_run(pcb_path, prepare, run)
        return {**dru.probe_result(report, pcb_path), "report": report}
    except Exception as exc:  # noqa: BLE001 - fail closed
        return {"loaded": None, "reason": f"the run failed: {type(exc).__name__}: {exc}"}


def _board_text(pcb_path: Path) -> Callable[[], str]:
    return functools.partial(pcb_path.read_text, encoding="utf-8")


def _text_variables(pcb_path: Path) -> dict:
    project = pcb_path.with_suffix(".kicad_pro")
    if not project.is_file():
        return {}
    return _project_json(project).get("text_variables") or {}


def _dru_text(pcb_path: Path) -> str | None:
    dru = pcb_path.with_suffix(".kicad_dru")
    return dru.read_text(encoding="utf-8") if dru.is_file() else None


_LAYER_READ = re.compile(r"\b[AB]\.Layer\b")
# The measured replacement B.existsOnLayer(A.Layer) reads A's Layer only as a layer argument (issue 440).
_EXISTS_ON_LAYER_ARG = re.compile(r"existsOnLayer\(\s*[AB]\.Layer\s*\)")


def _zone_layer_rules(pcb_path: Path, kicad_version: str, notes: list[str]) -> dict:
    """Issue 440: rules whose condition reads ``A.Layer``/``B.Layer``. Either item can be a zone, and
    KiCad master (commits 7c357727, 57cee3a9) gives an ordinary zone's Layer no value, so such a rule
    silently stops matching zones there. A finding beside the DRC result; never a verdict input."""
    from boardproof import dru

    text = _dru_text(pcb_path)
    rules, _version, problems = dru.parse(text) if text is not None else ([], None, [])
    hits = [{"rule": r.name, "condition": r.condition} for r in rules if r.condition and _LAYER_READ.search(_EXISTS_ON_LAYER_ARG.sub("", r.condition))]
    for hit in hits:
        notes.append(
            f"rule {hit['rule']} reads a zone's Layer in its condition; DRC ran on KiCad {kicad_version}: "
            "on KiCad master (11) an ordinary zone's Layer has no value and the rule silently stops matching zones; "
            "B.existsOnLayer(A.Layer) in place of A.Layer == B.Layer gave the same result on 10.0.7 and the "
            "nightly 10.99.0-7296 (issue 440, one board measured)"
        )
    if problems:
        notes.append(f"zone Layer check incomplete: the rules file was not fully read ({'; '.join(problems)})")
    return {"kicad_version": kicad_version, "rules": hits, "problems": problems}


def _rule_changes(baseline: dict, pcb_path: Path, notes: list[str]) -> dict | None:
    """The .kicad_dru diff behind a dru_sha256 mismatch; notes only, never a reason or a verdict input."""
    if "dru_text" not in baseline:
        notes.append("rules file change list unavailable: the baseline has no dru_text (an inline pin result or one pinned before issue 357); pass baseline_path instead")
        return None
    old_text = baseline["dru_text"]
    if old_text is not None and not isinstance(old_text, str):
        notes.append("rules file change list unavailable: the baseline's dru_text is not text; pin again")
        return None
    from boardproof import dru_diff

    # The raw texts, for the old one where the baseline has it: a translated line end can show a rule that is part of a comment (issue 571).
    if isinstance(baseline.get("dru_raw"), str):
        old_text = baseline["dru_raw"]
    changes = dru_diff.diff_rules(old_text, _dru_raw(pcb_path))  # capped at dru_diff.LISTED, counts complete
    if changes.get("changes_truncated"):
        notes.append(
            f"rules file change list cut to the first {dru_diff.LISTED} of {changes['summary']['changes']} changes "
            f"({changes['summary']['loosened']} loosened, {changes['summary']['direction_unknown']} of unknown direction); compare_custom_rules with detail=true lists all"
        )
    for c in changes["changes"]:
        values = ""
        if c["change"] == "value_changed":
            values = " " + ", ".join(
                f"{k} {c['old'][k]} -> {c['new'][k]}" for k in ("min_mm", "opt_mm", "max_mm") if c["old"][k] != c["new"][k]
            )
        what = f"{c['constraint']} " if c["constraint"] else ""
        notes.append(
            f"rules file change since pinning: rule {c['rule']}: {what}{c['change']}{values}"
            + {True: " (loosened)", None: " (direction unknown: it can loosen)", False: ""}[c["loosened"]]
        )
    if changes["incomplete_reasons"]:
        notes.append("rules file change list incomplete: " + "; ".join(changes["incomplete_reasons"]))
    return changes


def _require_board(pcb_path: Path) -> None:
    """A comparison of a board that is not there or not a board would read as nothing changed."""
    with pcb_path.open("rb") as handle:
        if not handle.read(64).lstrip().startswith(b"(kicad_pcb"):
            raise ValueError(f"not a KiCad board: {pcb_path.name}")


def _rules_text(baseline: dict, current: dict, pcb_path: Path) -> tuple[list[str], bool]:
    """``rule_loosening.grade_rules_text`` on the files as they are now, and what a baseline from before issue 588
    leaves open about the project sections pinned since; unreadable is a reason."""
    try:
        raw = _dru_raw(pcb_path)
        reasons, neutral = rule_loosening.grade_rules_text(baseline, current, raw, _text_variables(pcb_path))
        gaps = rule_loosening.unpinned_sections(baseline, current, raw, _board_text(pcb_path))
        return [*reasons, *gaps.values()], neutral
    except Exception as exc:  # noqa: BLE001 - fail closed
        return [f"the rules file could not be compared with the baseline ({type(exc).__name__}: {exc})"], False


def _rule_loosening(baseline: dict, current: dict | None, pcb_path: Path) -> dict:
    """Issue 481: the loosened or possibly loosened settings behind a mismatch. A finding, never a
    verdict input. ``current`` None (no DRC report): read from the files, ignored checks not compared."""
    try:
        _require_board(pcb_path)
        now = current if current is not None else _current_rules(pcb_path, [])
        return rule_loosening.diff(
            baseline, now, _dru_raw(pcb_path), board_text=_board_text(pcb_path), current_variables=_text_variables(pcb_path),
            compare_ignored=current is not None,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed: unreadable is not compared, never none_found
        return rule_loosening.not_compared(f"the current rules could not be read ({type(exc).__name__}: {exc})")


# --- schematic parity preconditions -------------------------------------------


_SHEET_FILE_KEYS = ("Sheetfile", "Sheet file")  # KiCad 7+ / KiCad 6 spelling
_SHEET_NAME_KEYS = ("Sheetname", "Sheet name")
_NO_REFERENCE = "<no reference>"


def _node_atom(node: Any, index: int = 0) -> str:
    return node.get_string(index) or ""


def _property_value(node: Any, keys: tuple[str, ...]) -> str | None:
    for prop in node.find_children("property"):
        if _node_atom(prop, 0) in keys:
            return _node_atom(prop, 1)
    return None


def _read_sheet(root: Any, project: str) -> dict:
    """What one parsed sheet says about annotation and hierarchy.

    Only direct children of the root are read: ``lib_symbols`` keeps ``?`` references
    by design and is never looked at. Symbols marked ``(on_board no)`` are deliberately
    still counted (conservative: an unannotated one is still a defect to the schematic).

    Returns ``references`` (resolved placed references), ``deferred`` (symbols with no
    instance data of THIS project: ``(uuid, property references)``, resolved later
    against KiCad-6 ``symbol_instances``), ``legacy`` (uuid -> references from
    ``symbol_instances``), ``sub_sheets`` (relative file names) and ``problems``.
    """
    references: list[str] = []
    deferred: list[tuple[str, list[str]]] = []
    for symbol in root.find_children("symbol"):
        property_refs = [
            _node_atom(prop, 1)
            for prop in symbol.find_children("property")
            if _node_atom(prop, 0) == "Reference"
        ]
        own: list[str] = []
        for instances in symbol.find_children("instances"):
            for proj in instances.find_children("project"):
                if _node_atom(proj, 0) != project:
                    continue  # another project's data says nothing about this board
                found = [
                    _node_atom(ref, 0)
                    for path in proj.find_children("path")
                    for ref in path.find_children("reference")
                ]
                own.extend(found or [""])
        if own:
            references.extend(own)  # KiCad uses the instance reference over the property
        else:
            uuid_nodes = symbol.find_children("uuid")
            uuid = _node_atom(uuid_nodes[0], 0) if uuid_nodes else ""
            deferred.append((uuid, property_refs))
    legacy: dict[str, list[str]] = {}
    for table in root.find_children("symbol_instances"):
        for path in table.find_children("path"):
            tail = _node_atom(path, 0).rsplit("/", 1)[-1]
            for ref in path.find_children("reference"):
                legacy.setdefault(tail, []).append(_node_atom(ref, 0))
    sub_sheets: list[str] = []
    problems: list[str] = []
    for sheet in root.find_children("sheet"):
        filename = _property_value(sheet, _SHEET_FILE_KEYS)
        if filename:
            sub_sheets.append(filename)
            continue
        name = _property_value(sheet, _SHEET_NAME_KEYS) or "<unnamed>"
        at = sheet.find_children("at")
        where = f" at ({at[0].get_float(0)}, {at[0].get_float(1)})" if at else ""
        problems.append(
            f"sheet '{name}'{where} has no sheet file property: its sub-hierarchy "
            "cannot be verified"
        )
    return {
        "references": references,
        "deferred": deferred,
        "legacy": legacy,
        "sub_sheets": sub_sheets,
        "problems": problems,
    }


def _inside(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _annotation_problems(root_sheet: Path) -> list[str]:
    """The public contract (pinned by tests): the call owns a fresh memo of parsed sheets.
    ``_annotation_problems_in`` takes the memo of a tool call that makes several checks."""
    return _annotation_problems_in(root_sheet, None)


def _annotation_problems_in(root_sheet: Path, parsed: dict[Path, Any] | None) -> list[str]:
    """Reasons the schematic hierarchy is not provably fully annotated (fail closed).

    Reads placed symbol instances from the parsed root sheet and every sub-sheet
    reached through ``(sheet ... (property "Sheetfile" ...))``, each resolved relative
    to the sheet that contains it. A ``?`` anywhere in a placed reference is
    unannotated; ``#``-prefixed references (power symbols and flags) do not count.
    A missing, unparseable, outside-the-project or cyclic sheet is a reason, never a
    pass. Measured on kicad-cli (2026-10-11): parity still runs for numberless, ``R0`` and
    ``#PWR?`` references, so only ``?`` is treated as unannotated. A symbol whose instance
    entries miss its sheet use is a reason too (``_stale_instance_problems``, build ticket 86).

    ``parsed`` is the tool call's memo of parsed sheets (resolved path -> ``kicad_sch``; see
    ``sheet_tree.walk``): every sheet is parsed at most once per call, here and in the stale
    check, and one dict passed to several checks of one call shares the parses. Omitted, the
    check owns a fresh dict. Nothing is kept after the call (issue 71).
    """

    memo: dict[Path, Any] = {} if parsed is None else parsed
    project = root_sheet.stem
    project_dir = root_sheet.parent.resolve()
    problems: list[str] = []
    unannotated: list[str] = []
    legacy: dict[str, list[str]] = {}
    deferred: list[tuple[str, str, list[str]]] = []
    done: set[Path] = set()

    def display(sheet: Path) -> str:
        try:
            return sheet.resolve().relative_to(project_dir).as_posix()
        except ValueError:
            return sheet.as_posix()

    def visit(sheet: Path, ancestors: tuple[Path, ...]) -> None:
        key = sheet.resolve()
        label = display(sheet)
        if key in ancestors:
            problems.append(f"sheet hierarchy cycle through {label}: hierarchy cannot be verified")
            return
        if key in done:
            return
        done.add(key)
        if not sheet.is_file():
            problems.append(f"sub-sheet file missing: {label}: annotation cannot be verified")
            return
        try:
            root = memo.get(key)
            if root is None:
                root = write_layer.load(sheet)
                if getattr(root, "tag", None) != "kicad_sch":
                    raise ValueError("root node is not kicad_sch")
                memo[key] = root
            info = _read_sheet(root, project)
        except Exception as exc:  # noqa: BLE001 - any parse failure must fail closed
            problems.append(
                f"schematic {label} could not be parsed as a kicad_sch "
                f"({type(exc).__name__}: {exc}): annotation cannot be verified"
            )
            return
        problems.extend(f"{label}: {p}" for p in info["problems"])
        for ref in info["references"]:
            _record(label, ref)
        for uuid, refs in info["deferred"]:
            deferred.append((label, uuid, refs))
        for tail, refs in info["legacy"].items():
            legacy.setdefault(tail, []).extend(refs)
        for name in info["sub_sheets"]:
            normalized = name.replace("\\", "/")
            if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
                problems.append(f"sheet file outside the project: {name} (in {label})")
                continue
            target = sheet.parent / normalized
            if not _inside(target.resolve(), project_dir):
                problems.append(f"sheet file outside the project: {name} (in {label})")
                continue
            visit(target, (*ancestors, key))

    def _record(label: str, ref: str) -> None:
        if ref.startswith("#"):
            return  # power symbols and flags
        if ref == "" or "?" in ref:
            unannotated.append(f"{label}:{ref or _NO_REFERENCE}")

    visit(root_sheet, ())
    for label, uuid, property_refs in deferred:
        # No instance data for this project: a KiCad-6 symbol_instances entry (keyed
        # by the symbol uuid) wins, otherwise the Reference property is all there is.
        for ref in (legacy.get(uuid) if uuid else None) or property_refs or [""]:
            _record(label, ref)
    if unannotated:
        problems.append(
            "schematic not fully annotated: kicad-cli would skip parity silently "
            f"({', '.join(sorted(set(unannotated)))})"
        )
    problems.extend(_stale_instance_problems(root_sheet, memo))
    return problems


_STALE = "stale instance path"


def _stale_instance_problems(root_sheet: Path, parsed: dict[Path, Any] | None = None) -> list[str]:
    """Placed symbols whose instance data does not match the sheet hierarchy (build ticket 86).

    KiCad 7 and later key a symbol's reference on its sheet use: the ``(instances (project P
    (path ...)))`` entry whose path is the use's instance path (``sheet_tree.walk``: the root's
    ``/<root uuid>``, then the sheet uuids). A symbol that has entries, of any project, but none
    at a use's path is reported for that use: kicad-cli 10.0.7 then takes its reference from a
    stale or foreign entry, not from this hierarchy (build ticket 68, docs/ARCHITECTURE.md known
    facts), and its netlist can still agree in count. The rule of
    ``schematic_import._stale_only_entries`` (0 of 11166 measured sheet uses in 83 roots); a
    stale entry beside a live one is not reported. Symbols without entries (KiCad 6 sheets) are
    not affected. Sheets the walk cannot reach are ``_annotation_problems``' own reasons; this
    check never raises: a failure is a reason. ``parsed`` is the call's memo, as in
    ``_annotation_problems``."""
    from boardproof import sheet_tree

    try:
        tree = sheet_tree.walk(root_sheet, parsed)
        found: list[str] = []
        for sheet, use_path in tree.uses:
            for symbol in sheet_tree.parsed_sheet(tree, sheet).find_children("symbol"):
                entries = [
                    (_node_atom(proj, 0), _node_atom(path, 0), _reference_of(path))
                    for instances in symbol.find_children("instances")
                    for proj in instances.find_children("project")
                    for path in proj.find_children("path")
                ]
                if not entries or any(path == use_path for _, path, _ in entries):
                    continue
                reference = _property_value(symbol, ("Reference",)) or _NO_REFERENCE
                listed = ", ".join(
                    f"{path} {ref}" + ("" if proj == root_sheet.stem else f" (project {proj})")
                    for proj, path, ref in entries
                )
                uuids = symbol.find_children("uuid")
                uuid = _node_atom(uuids[0], 0) if uuids else ""
                found.append(
                    f"{reference} uuid {uuid} in {tree.rel(sheet)} (sheet use {use_path or '/'}; "
                    f"instance paths {listed})"
                )
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise
        return [f"{_STALE} check could not run ({type(exc).__name__}: {exc}): annotation cannot be verified"]
    if not found:
        return []
    rootless = "; the root sheet has no uuid, so no instance path can name it" if not tree.uses[0][1] else ""
    return [
        f"{_STALE} (kicad-cli then takes the reference from a stale or foreign entry, not from this "
        f"hierarchy, so parity may compare against the wrong part{rootless}): "
        # the wording of schematic_import._STALE_ONLY: the import reuses this check
        "instance data does not match the sheet hierarchy; annotate in KiCad: " + "; ".join(dict.fromkeys(found))
    ]


def _reference_of(path_node: Any) -> str:
    refs = path_node.find_children("reference")
    return _node_atom(refs[0], 0) if refs else ""


def _sheet_links(pcb_path: Path) -> tuple[int, list[str]]:
    """``(footprints that carry a sheet path or file, the sheet file names they state)`` of the board, from the raw
    tokens. Raises when the board cannot be read."""
    linked, stated = 0, set()
    for footprint in write_layer.load(pcb_path).children:
        if footprint.name not in ("footprint", "module"):
            continue
        node = raw_geometry.child(footprint, "sheetfile")
        name = (node.get_string(0) if node is not None else None) or _property_value(footprint, _SHEET_FILE_KEYS)
        if raw_geometry.child(footprint, "path") is not None or node is not None or name is not None:
            linked += 1
            stated.update([name] if name else [])
    return linked, sorted(stated)


def _some(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _not_compared(pcb_path: Path) -> str | None:
    """Issue 859: what the answer says beside an accepted 'not_applicable' about a board that came from a schematic,
    or None. It changes no verdict: a schematic can lie anywhere, and the gate looks in the board's folder."""
    try:
        linked, stated = _sheet_links(pcb_path)
    except Exception as exc:  # noqa: BLE001 - said, never silent
        return f"whether the board came from a schematic could not be read ({type(exc).__name__}: {exc})"
    if not linked:
        return None
    named = f"and state the sheet file {_some(stated)}" if stated else "but state no sheet file"
    return f"{linked} footprint(s) of the board carry a sheet path or file {named}: the board was not compared with that schematic"


def _from_schematic(pcb_path: Path) -> str | None:
    """Issue 859: why the board's folder does not bear out "this board has no schematic", or None. A board whose
    footprints carry a sheet path or file came from a schematic; with any ``.kicad_sch`` in its folder, that one may be
    it under another name (a copy of the board saved as a new revision). Read from the raw tokens; a board that cannot
    be read is a reason. A board that is not there is left to the runs' own reasons."""
    folder = pcb_path.parent
    if not pcb_path.is_file():
        return None
    try:
        sheets = sorted(name for name, path, _ in _judged_files(folder) if path.suffix.lower() == ".kicad_sch")
    except (OSError, ValueError) as exc:
        return f"it could not be told whether the board's folder holds a schematic ({type(exc).__name__}: {exc})"
    if not sheets:
        return None
    try:
        linked, _ = _sheet_links(pcb_path)
    except Exception as exc:  # noqa: BLE001 - fail closed
        return f"the board could not be read to tell whether it came from a schematic ({type(exc).__name__}: {exc})"
    if not linked:
        return None
    return (f"{linked} footprint(s) of the board came from a schematic and its folder holds {_some(sheets)}: give the "
            "schematic of this board, if it has one, the board's own name and grade with parity 'required', or else move "
            "the board, with its .kicad_pro and .kicad_dru, into a folder without a schematic")


def _check_parity(pcb_path: Path, parity: str, reason: str | None) -> tuple[bool, list[str]]:
    """``(run_parity, problems)``: whether kicad-cli should run schematic parity, plus
    reasons the parity claim is not evidence. Parity is run unless the caller
    legitimately declared it not applicable."""
    problems: list[str] = []
    schematic = pcb_path.with_suffix(".kicad_sch")
    if parity not in PARITY_MODES:
        return True, [f"parity must be one of {PARITY_MODES}, got {parity!r}"]
    if parity == "required":
        if not schematic.is_file():
            problems.append("schematic missing: kicad-cli would skip parity silently and exit 0")
        else:
            problems.extend(_annotation_problems(schematic))
        return True, problems
    if not (reason or "").strip():
        return True, ["parity 'not_applicable' needs a parity_reason"]
    if schematic.is_file():
        return True, ["schematic exists: the 'not_applicable' parity claim is rejected"]
    if why := _from_schematic(pcb_path):
        return True, [f"the 'not_applicable' parity claim is rejected: {why}"]
    return False, problems


def _grade_parity(
    reports: list[dict], stored_report: dict | None, pcb_path: Path, root_sheet: Path, netlist_proven: bool,
    drc: _Drc, timeout: float,
) -> schematic_parity.Grade:
    """Issue 592: what the parity findings do to the verdict (``schematic_parity.grade``)."""
    project = pcb_path.with_suffix(".kicad_pro")
    # The run under the schematic's names sees the stored fill: its errors under the board's own names are no news.
    own = [*reports, *([stored_report] if stored_report is not None else [])]
    return schematic_parity.grade(
        reports, pcb_path, root_sheet, lambda: _project_json(project), lambda: _dru_text(pcb_path),
        lambda names: _under_schematic_names(names, own, pcb_path, drc), timeout, netlist_proven=netlist_proven,
    )


def _places(report: dict) -> set[tuple]:
    """Where a report has errors and open items, without the descriptions: those hold the net names."""
    errors, _, _ = _classify(report)
    return {(v.get("type"), _positions(v)) for v in [*errors.values(), *report["unconnected_items"]]}


def _under_schematic_names(names: dict[str, str], own: list[dict], pcb_path: Path, drc: _Drc) -> list[str]:
    """What KiCad finds on the same copper once the renamed nets carry the schematic's names, and not under the
    board's names. The fill is not renewed: it is the copper of the file, and other rules would refill it."""
    listed = ", ".join(f"{name!r} ({other!r} in the schematic)" for name, other in sorted(names.items()))

    def rename(copy: Path) -> None:
        root = write_layer.load(copy)
        schematic_parity.rename_nets(root, names)
        write_layer.save(root, copy)

    try:
        report = _scratch_run(pcb_path, rename, drc)
        found = _places(report)
        if cut := _truncated_codes(report):
            raise ValueError(f"KiCad cut its list of {', '.join(cut)}")
    except Exception as exc:  # noqa: BLE001 - fail closed
        return [f"schematic parity: the board could not be graded with the schematic's net names for {listed} "
                f"({type(exc).__name__}: {exc})"]
    more = Counter(str(kind) for kind, _ in found - set().union(*map(_places, own)))
    if not more:
        return []
    return [
        f"schematic parity: with the schematic's names for {listed} KiCad finds more errors on the same copper "
        f"({', '.join(f'{count} {kind}' for kind, count in sorted(more.items()))}), so the board is not graded by the "
        "rules its schematic asks for. Update the board from the schematic in KiCad, then grade again"
    ]


def _deciding(
    errors: dict[tuple, dict], warnings: dict[tuple, dict], parity: schematic_parity.Grade
) -> tuple[dict[tuple, dict], dict[tuple, dict]]:
    """``(errors, warnings)`` of one run with the warnings that decide counted among the errors."""
    moved = {key: finding for key, finding in warnings.items() if parity.decides(finding)}
    return {**errors, **moved}, {key: finding for key, finding in warnings.items() if key not in moved}


# --- the netlist count guard (build ticket 50) ---------------------------------


_GUARD = "netlist count guard"


def _counted(ref: str, dnp: bool) -> bool:
    """Power symbols and flags (``#``) and DNP parts are not counted."""
    return not ref.startswith("#") and not dnp


def _units(units: set[str]) -> str:
    ordered = sorted(units, key=lambda u: (not u.isdigit(), int(u) if u.isdigit() else 0, u))
    return ("unit " if len(ordered) == 1 else "units ") + ", ".join(ordered)


def _netlist_count_problems(
    root_sheet: Path,
    notes: list[str] | None = None,
    timeout: float | None = None,
    parsed: dict[Path, Any] | None = None,
) -> list[str]:
    """Why kicad-cli's netlist of ``root_sheet`` cannot stand for the sheet tree, or ``[]``.

    KiCad leaves a sub-sheet it cannot read out of the design with exit 0 (a raw line break
    in a quoted string: ``complex_hierarchy`` 68 to 10 components), so schematic parity would
    compare the board with a truncated netlist. The count from the files: the sheet tree
    walked from the root (``sheet_tree.walk``, never a glob), one component per reference
    over every sheet use (a sheet used N times counts N times; the units of a multi-unit
    part count once), power symbols, DNP symbols and symbols excluded from the board
    (``on_board no``, which kicad-cli's netlist leaves out) not counted. The count from
    kicad-cli: the netlist's components without ``#`` references and without the ``dnp``
    property. Then the per-instance comparison of ``sheet_tree.netlist_disagreement``
    (duplicates, both set directions). Anything that stops the count is a reason too.
    """
    from boardproof import sheet_tree

    try:
        tree = sheet_tree.walk(root_sheet, parsed)
        if tree.problems:
            return [
                f"{_GUARD}: the sheet tree cannot be counted ({'; '.join(tree.problems)}): "
                "the netlist parity compares against cannot be verified"
            ]
        all_records = sheet_tree.placed_instances(tree)
        records = [r for r in all_records if r["on_board"] == "yes"]
        unwhole = whole_sheets.problem(root_sheet, parsed=tree.parsed)  # issue 821: reported below, beside what the count shows
        with kicad_cli.sheets_asked_by_the_caller():
            components = sheet_tree.netlist_components(root_sheet, timeout)
        disagreement = sheet_tree.netlist_disagreement(tree, [c["ref"] for c in components], records=all_records)
    except Exception as exc:  # noqa: BLE001 - the guard fails closed, never raises
        return [
            f"{_GUARD} could not run ({type(exc).__name__}: {exc}): "
            "the netlist parity compares against cannot be verified"
        ]

    # Every on-board, non-power reference with the sheet uses that place it; the DNP ones
    # apart. DNP parts are not counted, but kicad-cli lists them (with a ``dnp`` property),
    # so a DNP part the netlist lost is compared on its own. A multi-unit part whose units
    # disagree on DNP takes whichever state the netlist gives it: KiCad 10.0.7's netlist takes
    # one unit's flag, and which one is not determined (the lowest unit's when all units share
    # one sheet; across sheets neither the lowest nor a fixed one: vme-wren IC14, jetson U30).
    # Its presence is still checked; the disagreement is a note, not a reason.
    where: dict[str, set[tuple[str, str]]] = {}
    unit_dnp: dict[str, dict[bool, set[str]]] = {}
    for record in records:
        ref = record["ref"]
        if ref.startswith("#"):
            continue
        where.setdefault(ref, set()).add((record["sheet"], record["path"]))
        unit_dnp.setdefault(ref, {True: set(), False: set()})[record["dnp"] == "yes"].add(record["unit"])
    listed = [c["ref"] for c in components if _counted(c["ref"], "dnp" in c["properties"])]
    listed_dnp = {c["ref"] for c in components if not c["ref"].startswith("#") and "dnp" in c["properties"]}
    mixed = sorted(ref for ref, units in unit_dnp.items() if units[True] and units[False])
    placed_dnp = {ref for ref, units in unit_dnp.items() if units[True] and not units[False]}
    placed_dnp |= set(mixed) & listed_dnp
    placed = {ref for ref in where if _counted(ref, ref in placed_dnp)}
    listed_refs = {c["ref"] for c in components}
    for ref in mixed:
        state = "DNP" if ref in listed_dnp else "not DNP" if ref in listed_refs else "not listed"
        if notes is not None:
            notes.append(
                f"{_GUARD}: the units of {ref} disagree on DNP (DNP: {_units(unit_dnp[ref][True])}; "
                f"not DNP: {_units(unit_dnp[ref][False])}); KiCad's netlist takes one unit's flag "
                f"(here: {state}), so the units should agree"
            )

    problems: list[str] = []
    listed_set = set(listed)
    if len(placed) != len(listed) or placed != listed_set or placed_dnp != listed_dnp:
        in_netlist = listed_set | listed_dnp
        uses: dict[tuple[str, str], list[str]] = {}
        for ref, sheet_uses in where.items():
            for use in sheet_uses:
                uses.setdefault(use, []).append(ref)
        missing = []
        for (sheet, path), refs in sorted(uses.items()):
            gone = sorted(ref for ref in refs if ref not in in_netlist)
            if gone:
                missing.append(
                    f"{sheet} at {path or '/'}: {len(gone)} of {len(refs)} missing ({', '.join(gone)})"
                )
        extra = sorted(in_netlist - set(where))
        detail = [f"missing from the netlist: {'; '.join(missing)}"] if missing else []
        if extra:
            detail.append(f"in the netlist but placed in no sheet: {', '.join(extra)}")
        problems.append(
            f"{_GUARD}: kicad-cli's netlist has {len(listed)} component(s), the sheet tree "
            f"places {len(placed)} (power, DNP and off-board symbols not counted); DNP parts: "
            f"the netlist has {len(listed_dnp)}, the sheet tree places {len(placed_dnp)}; KiCad "
            "leaves a sub-sheet it cannot read out with exit 0, so parity may have compared "
            "against a truncated netlist" + (": " + "; ".join(detail) if detail else "")
        )
    problems.extend(f"{_GUARD}: {p}" for p in disagreement)
    problems.extend(_sheet_load_problems(tree, timeout))
    if unwhole:
        problems.append(f"{_GUARD}: {unwhole}")
    return problems


def _sheet_load_problems(tree: Any, timeout: float | None = None) -> list[str]:
    """Sub-sheets ``kicad-cli sch upgrade`` cannot load on their own.

    A truncated sub-sheet can keep its parts (the fault after the last symbol) and so the
    count, while wires, labels or sheets after the fault are gone. KiCad reports the fault
    only when the sheet itself is the file loaded (``sch upgrade`` of the root says "saved"
    with exit 0; paradigm-review-2 ticket 03), so each sub-sheet is loaded on its own.
    ``sch upgrade`` rewrites only the file it is given, in place: this runs on the graded
    copy, after the DRC runs and the netlist export. The root is not loaded here: a root
    that does not load already fails the netlist export (exit 3)."""
    root = tree.root.resolve()
    problems: list[str] = []
    for sheet in tree.files:
        if sheet == root:
            continue
        label = tree.rel(sheet)
        try:
            proc = kicad_cli.upgrade_schematic(sheet, timeout)
        except Exception as exc:  # noqa: BLE001 - fail closed
            problems.append(
                f"{_GUARD}: sheet {label} could not be load-checked ({type(exc).__name__}: {exc})"
            )
            continue
        if proc.returncode != 0:
            output = " ".join(f"{proc.stdout} {proc.stderr}".split())
            problems.append(
                f"{_GUARD}: sheet {label} does not load on its own (kicad-cli sch upgrade exited "
                f"{proc.returncode}: {output}); KiCad keeps only what it parsed before the fault, "
                "with exit 0, so parity may have compared against a truncated sheet"
            )
    return problems


# --- the stored fill of the original file ------------------------------------------
#
# The gate refills every zone in a scratch copy and grades the board as KiCad fills it
# (property A). The fill stored in the original file (property B) is graded too (issue 56): a
# tool that reads the file without refilling (a viewer, an export from the stored fill) sees
# only the stored copper. This block reads it from the raw S-expression; a missing or stale
# stored fill is a finding (FAIL), a fill that could not be compared an incomplete reason.

STORED_FILL_SCOPE = (
    "The verdict grades the board after kicad-cli refilled every zone in a scratch copy, and the "
    "fill stored in the file itself. stored_fill reports whether the file itself carries fill copper on each intended "
    "layer (status, zones) and, in stored_fill.comparison, whether that stored fill still matches "
    "the freshly calculated one (matches or stale per zone, within a stated tolerance). Since "
    "issue 56 both decide the verdict too: a zone with a missing or stale stored fill is a "
    "finding in stored_fill.findings and makes the verdict FAIL; a stored fill that could not be "
    "compared is an incomplete reason, never a PASS. Since issue 480 a board with a stored fill "
    "also gets one DRC run WITHOUT refill: an error or open item only that run shows is listed "
    "with stored_fill_only and makes the verdict FAIL. A zone's comparison can also be none (no "
    "fill stored), partial (fill stored on some intended layers only) or not_compared (refill "
    "failed, zone lost or fill unreadable): matches or stale holds only where the comparison ran. Since issue "
    "600 a stored fill that KiCad reads larger than the file stores it is stale too (read_wider_mm)."
)
VERDICT_SCOPE = (
    "the board after kicad-cli refilled every zone in a scratch copy (DRC, unconnected items, "
    "rules) and the stored fill in the file itself (present on every intended layer and equal "
    "to a fresh refill within the stated tolerance, per copper zone)"
)
_MIN_FILL_POINTS = 3


def _zone_layer_names(zone: Any) -> list[str]:
    """The names in a zone's raw ``layers`` or ``layer``, as they stand in the file."""
    node = raw_geometry.child(zone, "layers") if raw_geometry.child(zone, "layers") is not None else zone.find("layer")
    return list(dict.fromkeys(str(v) for v in node.values)) if node is not None else []


def _unknown_layer_names(names: list[str]) -> list[str]:
    """The copper names of ``names`` that KiCad was not measured to know: a reason against PASS, whatever the refill fills."""
    return [n for n in names if n.endswith(".Cu") and n not in raw_geometry._COPPER_NAMES and not raw_geometry._is_inner(n)]


def _zone_copper_layers(zone: Any, board_copper: list[str]) -> list[str]:
    """The copper layers a zone's names stand for (``raw_geometry.zone_copper_layers``): what the report expects until the
    refill shows it (``_layers_from_refill``). Empty when that is not known."""
    names = _zone_layer_names(zone)
    if _unknown_layer_names(names):
        return []
    inner = [n for n in board_copper if raw_geometry._is_inner(n)]
    return raw_geometry.zone_copper_layers(names, ["F.Cu", *inner, "B.Cu"])  # every board has the two outer ones


def _layers_from_refill(zone: dict[str, Any]) -> None:
    """Give a compared zone of the report the layers and the status that the stored fill and the refill show, in place of
    what its names stand for. A zone that is not compared keeps them, and one with an unknown name stays undetermined."""
    refilled = zone.get("refilled_layers")
    if refilled is None or zone.get("unread"):
        return
    stored = zone["filled_layers"]
    zone["intended_layers"] = sorted({*stored, *refilled}, key=_stack_order)
    zone["missing_layers"] = [n for n in zone["intended_layers"] if n not in stored]
    if not _unknown_layer_names(zone["layer_names"]):
        zone["status"] = "present" if not zone["missing_layers"] else "partial" if stored else "none"


def _stack_order(layer: str) -> tuple[int, int, str]:
    inner = int(layer[2:-3]) if raw_geometry._is_inner(layer) else 0
    return (0 if layer == "F.Cu" else 1 if inner else 2, inner, layer)


def stored_fill_report(pcb_path: str | Path) -> dict[str, Any]:
    """What the file itself stores as zone fill, per copper zone and intended layer.

    Read from the raw S-expression (``write_layer.load``), never refilled; zones nested in
    footprints are read too. Keepout rule
    areas are skipped. ``status`` per zone: ``present`` (fill copper on every intended
    layer), ``none`` (on no layer), ``partial`` (on some; ``missing_layers`` names the rest)
    or ``undetermined`` (the intended layers or a fill's layer could not be read). ``layer_names`` are the names in the file. The intended
    layers are what these stand for, until ``stored_fill_comparison`` replaces them by those the refill and the file fill. A zone whose fill
    KiCad reads larger than stored (issue 600) also has ``read_wider_mm``; one that may hold copper this report
    does not read (another token than the known ones, or a zone outside the board and its footprints) is
    ``undetermined`` and has ``unread`` (why) and ``stray``. A board
    that cannot be read is ``unreadable``. Only ``present`` and ``no_copper_zones`` are fine;
    nothing unknown is ever reported as fine."""
    try:
        return _read_stored_fill(pcb_path)
    except Exception as exc:  # noqa: BLE001 - fail closed: an unexpected shape is never fine
        return _unreadable_stored_fill(exc)


def _unreadable_stored_fill(exc: Exception) -> dict[str, Any]:
    return {
        "scope": STORED_FILL_SCOPE,
        "status": "unreadable",
        "zones": [],
        "problems": [f"the stored fill could not be read ({type(exc).__name__}: {exc})"],
    }


# Every token KiCad 10.0.9's parseZONE accepts, but for fill_segments: a legacy fill it turns into copper itself, in a
# file of any version. The comparison reads filled_polygon only, so a zone with any other token is never confirmed.
_READ_ZONE_TOKENS = frozenset({
    "net", "net_name", "layer", "layers", "property", "tstamp", "uuid", "hatch", "priority", "connect_pads",
    "min_thickness", "filled_areas_thickness", "fill", "placement", "keepout", "polygon", "filled_polygon", "name",
    "attr", "locked",
})


def _stray_zones(root: Any, known: list[Any]) -> list[tuple[Any, str]]:
    """``(zone, parent's name)`` of every zone node of the file that is not in ``known``: KiCad 10 still loads the
    legacy ``(module ...)``, and no reader here looks into it (issue 600)."""
    seen = {id(z) for z in known}
    out, stack = [], [root]
    while stack:
        node = stack.pop()
        for child in node.children:
            if child.is_atom or child.name == "pts":
                continue
            if child.name == "zone" and id(child) not in seen:
                out.append((child, node.name))
            stack.append(child)
    return out


def _read_stored_fill(pcb_path: str | Path) -> dict[str, Any]:
    root = write_layer.load(pcb_path)
    board_copper: list[str] = []
    table = raw_geometry.child(root, "layers")
    if table is not None:
        for entry in table.children:
            name = entry.values[0] if entry.values else None  # (0 "F.Cu" signal): number is the node name
            if isinstance(name, str) and name.endswith(".Cu"):
                board_copper.append(name)
    try:
        net_names: dict[int, str] | None = raw_geometry.net_table(root)
    except raw_geometry.RawGeometryError:
        net_names = None  # the net is only the zone's label here; the fill is matched by uuid
    zones: list[dict[str, Any]] = []
    misnamed = raw_geometry.misnamed_copper_rows(root)
    legacy = _legacy_teardrops(root)
    # Board-level zones and zones nested in footprints: both are copper the file may hold.
    candidates = [c for c in root.children if c.name == "zone"]
    for footprint in root.children:
        if footprint.name == "footprint":
            candidates.extend(c for c in footprint.children if c.name == "zone")
    outside = [(z, f"it lies in a ({parent} ...) node") for z, parent in _stray_zones(root, candidates)]
    for zone, stray in [*((z, "") for z in candidates), *outside]:
        if zone.find("keepout") is not None:
            continue
        unknown = sorted({c.name for c in zone.children if not c.is_atom} - _READ_ZONE_TOKENS)
        unread = stray or (f"it holds ({unknown[0]} ...)" if unknown else "")
        intended = _zone_copper_layers(zone, board_copper)
        filled: list[str] = []
        unreadable_fill = False
        for fp in zone.find_all("filled_polygon"):
            fp_layer = fp.find("layer")
            pts = fp.find("pts")
            if fp_layer is None or not fp_layer.values:
                unreadable_fill = True
            elif pts is not None and len(pts.find_all("xy")) >= _MIN_FILL_POINTS:
                filled.append(str(fp_layer.values[0]))
        missing = [layer for layer in intended if layer not in filled]
        if not intended or unreadable_fill or unread:
            status = "undetermined"
        elif not missing:
            status = "present"
        elif len(missing) == len(intended):
            status = "none"
        else:
            status = "partial"
        name = zone.find("name")
        zones.append(
            {
                "uuid": _zone_uuid(zone),
                "name": str(name.values[0]) if name is not None and name.values else "",
                "net": _zone_net_label(zone, net_names),
                "layer_names": _zone_layer_names(zone),
                "intended_layers": intended,
                "filled_layers": sorted(set(filled)),
                "missing_layers": missing,
                "status": status,
                # KiCad 10 saves teardrop zones without name or uuid; (attr (teardrop ...)) marks them (issue 320)
                "teardrop": _is_teardrop(zone),
            }
        )
        if zones[-1]["teardrop"] and legacy:
            zones[-1]["legacy_teardrop"] = True
        if misnamed:
            zones[-1]["misnamed_layers"] = misnamed
        # Issue 600: decided here, on the node itself, so a zone without a uuid or with a shared one counts too.
        wider = raw_geometry.fill_read_wider_mm(root, zone) if zone.find("filled_polygon") is not None else 0.0
        if wider:
            zones[-1]["read_wider_mm"] = wider
        if unread:
            zones[-1]["unread"] = unread
            zones[-1]["stray"] = bool(stray)
    problems = [_stored_fill_problem(z) for z in zones if z["status"] != "present"]
    status = "no_copper_zones" if not zones else ("present" if not problems else "problems")
    return {"scope": STORED_FILL_SCOPE, "status": status, "zones": zones, "problems": problems}


def _zone_net_label(zone: Any, table: dict[int, str] | None) -> str:
    """The zone's net name for the stored-fill report, "?" when the raw net cannot be resolved: the
    label never decides the fill check (zones are matched by uuid), and the gate's net checks read
    the nets on their own (issue 56: an unresolvable label made every such fill "unreadable")."""
    try:
        return raw_geometry.net_name(zone, table)
    except raw_geometry.RawGeometryError:
        return "?"


def _stored_fill_problem(zone: dict[str, Any]) -> str:
    return _stored_fill_text(zone) + _table_note(zone)


def _table_note(zone: dict[str, Any]) -> str:
    """What to add where a fill is stored under the name of a row of the layer table that KiCad takes for another layer
    (issue 663) and the refill has none of that name: the fill may be there. Not for F.Cu and B.Cu: what KiCad does with
    these names on another row depends on the row. Text only, the verdict stays the refill's (issue 605)."""
    left_over = set(zone["filled_layers"]) - {*(zone.get("refilled_layers") or ()), "F.Cu", "B.Cu"}
    taken = [f"{name!r} for {meant}" for name, meant in zone.get("misnamed_layers", {}).items() if name in left_over]
    if not taken:
        return ""
    return f"; in the layer table KiCad takes {', '.join(taken)}, so the fill stored under that name may be there: {raw_geometry._TABLE_WAY_OUT}"


def _stored_fill_text(zone: dict[str, Any]) -> str:
    label = f"zone {zone['name'] or zone['uuid'] or '?'} (net {zone['net'] or '?'})"
    if zone.get("only_in_refill"):
        return f"{label}: {'; '.join(zone['differences'])}"
    layers = ", ".join(zone["intended_layers"]) or "unknown"
    if zone["status"] == "none" and zone["filled_layers"]:
        only = ", ".join(zone["filled_layers"])
        return f"{label}: no stored fill on {layers} (the file holds fill on {only} only)"
    if zone["status"] == "none":
        return (
            f"{label}: no stored fill on {layers}; the file holds the zone outline only, so a "
            "reader that does not refill sees no copper here"
        )
    if zone["status"] == "partial":
        missing = ", ".join(zone["missing_layers"])
        return f"{label}: no stored fill on {missing} (stored on the other intended layers)"
    if zone.get("unread"):
        return f"{label}: {_unread_text(zone)}"
    named = ", ".join(zone.get("layer_names", [])) or "none"
    return f"{label}: the stored fill could not be determined (layers named in the file: {named}); not read as fine"


# --- stored fill against the refilled fill (property B, stale detection) -----------
#
# kicad-cli refills the zones of a scratch copy and saves it. The stored ``filled_polygon``
# entries of the original are then compared per zone and layer with the refilled ones, read from
# the raw S-expression (never ``Zone.polygon``). The refill is not bit-identical across runs and
# versions, so the comparison is on summary geometry with a stated tolerance, not on points.
# Since issue 56 a stale or missing stored fill fails the verdict; not compared is incomplete.

FILL_AREA_REL_TOL = 0.01  # |stored - refilled| area, as a fraction of the refilled area ...
FILL_AREA_MAX_TOL_MM2 = 1.0  # ... but never more than this, so a few mm2 on a large pour is stale
FILL_AREA_ABS_TOL_MM2 = 0.01  # ... or this absolute floor, whichever is larger
FILL_SHIFT_TOL_MM = 0.05  # bounding box edges and the area-weighted centroid, each axis
FILL_COMPARISON_TOLERANCE = (
    f"area within {FILL_AREA_REL_TOL:.0%} of the refilled area, capped at {FILL_AREA_MAX_TOL_MM2} mm2 "
    f"(and at least {FILL_AREA_ABS_TOL_MM2} mm2), "
    f"bounding box edges and area-weighted centroid within {FILL_SHIFT_TOL_MM} mm, and the same "
    "number of fill polygons, per zone and copper layer"
)
FILL_COMPARISON_VERDICT_EFFECT = (
    "a stale or missing stored fill is a finding per zone and makes the verdict FAIL; a stored "
    "fill that could not be compared makes a PASS INCOMPLETE (issue 56)"
)
FILL_COMPARISON_NOT_CHECKED = (
    "the stored fill's electrical correctness beyond what KiCad's DRC without refill reports "
    "(see stored_fill_only findings)",
    "differences below the tolerance, and any difference that leaves polygon count, area, bounding "
    "box and centroid unchanged (the comparison is on those four summaries, not on every point)",
    "zone settings (fill mode, clearance, thermal gap) other than through their effect on the fill",
    "keepout rule areas (they carry no fill)",
    "whether KiCad itself would refill the zone on its next open",
)
_Refill = Callable[[Path], Any]


def kicad_refill_in_place(
    pcb_path: Path, timeout: float | None = None, schematic_parity: bool = False, *, compare_only: bool = False
) -> dict:
    """Refill every zone of the SCRATCH copy ``pcb_path`` and save it there (kicad-cli); returns
    the DRC report of that run, which verify_board counts as gate run 1 (issue 403)."""
    return kicad_cli.refill_and_save(pcb_path, timeout, schematic_parity=schematic_parity, compare_only=compare_only)


def _fill_geometry(zone: Any) -> dict[str, dict[str, Any]]:
    """Per copper layer: polygon count, area, bounding box and area-weighted centroid of the raw
    ``filled_polygon`` rings of ``zone`` (a ring with holes is one bridged ring, so the shoelace
    area is the copper area). Raises ``ValueError`` for a shape it cannot read (an arc, a ring with
    fewer than 3 points, no layer): unreadable is never equal."""
    by_layer: dict[str, dict[str, Any]] = {}
    for fp in zone.find_all("filled_polygon"):
        layer_node = fp.find("layer")
        pts = fp.find("pts")
        if layer_node is None or not layer_node.values or pts is None:
            raise ValueError("a filled_polygon without a layer or points")
        if any(child.name != "xy" for child in pts.children):
            raise ValueError("a filled_polygon with a point that is not (xy x y)")
        ring = [(float(c.values[0]), float(c.values[1])) for c in pts.find_all("xy")]
        if len(ring) < _MIN_FILL_POINTS:
            raise ValueError("a filled_polygon with fewer than 3 points")
        twice_area = cx = cy = 0.0
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1], strict=True):
            cross = x1 * y2 - x2 * y1
            twice_area += cross
            cx += (x1 + x2) * cross
            cy += (y1 + y2) * cross
        entry = by_layer.setdefault(
            str(layer_node.values[0]),
            {"polygons": 0, "area": 0.0, "mx": 0.0, "my": 0.0, "bbox": None},
        )
        entry["polygons"] += 1
        entry["area"] += abs(twice_area) / 2
        if twice_area:  # first moment of the ring, signed so that its weight is the unsigned area
            sign = 1.0 if twice_area > 0 else -1.0
            entry["mx"] += sign * cx / 6
            entry["my"] += sign * cy / 6
        xs = [x for x, _ in ring]
        ys = [y for _, y in ring]
        box = (min(xs), min(ys), max(xs), max(ys))
        old = entry["bbox"]
        entry["bbox"] = box if old is None else (
            min(old[0], box[0]), min(old[1], box[1]), max(old[2], box[2]), max(old[3], box[3])
        )
    for entry in by_layer.values():
        area = entry["area"]
        entry["centroid"] = (entry.pop("mx") / area, entry.pop("my") / area) if area else (0.0, 0.0)
    return by_layer


def _layer_difference(stored: dict[str, Any], fresh: dict[str, Any]) -> list[str]:
    """What differs beyond the tolerance between one layer's stored and refilled fill."""
    out: list[str] = []
    if stored["polygons"] != fresh["polygons"]:
        out.append(f"{stored['polygons']} fill polygons stored, {fresh['polygons']} after the refill")
    allowed = max(FILL_AREA_ABS_TOL_MM2, min(FILL_AREA_MAX_TOL_MM2, FILL_AREA_REL_TOL * fresh["area"]))
    if abs(stored["area"] - fresh["area"]) > allowed:
        out.append(f"area {stored['area']:.3f} mm2 stored, {fresh['area']:.3f} mm2 after the refill")
    shift = max(
        *(abs(a - b) for a, b in zip(stored["bbox"], fresh["bbox"], strict=True)),
        *(abs(a - b) for a, b in zip(stored["centroid"], fresh["centroid"], strict=True)),
    )
    if shift > FILL_SHIFT_TOL_MM:
        out.append(f"outline or centroid moved by up to {shift:.3f} mm")
    return out


def compare_zone_fill(
    stored_zone: Any, refilled_zone: Any | None, *, refill_saved: bool = False
) -> dict[str, Any]:
    """``comparison`` of one zone: ``matches`` (every layer the refill fills is stored and equal within the
    tolerance; what the zone's layer names say is not asked, issue 605), ``stale`` (a stored layer differs), ``none`` (no stored fill to compare),
    ``partial`` (the stored layers match, others are missing) or ``not_compared`` (anything
    unreadable, or the refilled copy has no such zone: never read as fine). Issue 435: a zone empty
    in the file and after the refill ``matches`` only when ``refill_saved`` proves the refill saved
    the copy (issue 332: ``--save-board`` can exit 0 and save nothing); else ``not_compared``."""
    try:
        stored = _fill_geometry(stored_zone)
        if not stored and refilled_zone is None:
            return {"comparison": "none", "differences": []}
        if refilled_zone is None:
            return {"comparison": "not_compared", "differences": ["the refilled copy has no such zone"]}
        fresh = _fill_geometry(refilled_zone)
        shown = {"refilled_layers": sorted(fresh, key=_stack_order)}
        if not stored:
            if fresh:
                return {**shown, "comparison": "none", "differences": [f"no fill stored; the refill fills {', '.join(sorted(fresh))}"]}
            if not refill_saved:
                return {"comparison": "not_compared", "differences": [
                    "no fill stored and none after the refill, but the refill saved nothing (no proof it ran)"]}
            return {**shown, "comparison": "matches", "differences": []}
    except (ValueError, IndexError, TypeError) as exc:
        return {"comparison": "not_compared", "differences": [f"fill not readable: {exc}"]}
    differences: list[str] = []
    for layer in sorted(stored):
        if layer not in fresh:
            differences.append(f"{layer}: fill stored, none after the refill")
            continue
        differences.extend(f"{layer}: {d}" for d in _layer_difference(stored[layer], fresh[layer]))
    if differences:
        return {**shown, "comparison": "stale", "differences": differences}
    # A layer the refill leaves empty too (e.g. one side of a zone fully blocked) is not missing.
    missing = [layer for layer in shown["refilled_layers"] if layer not in stored]
    if missing:
        return {**shown, "comparison": "partial",
                "differences": [f"no stored fill on {', '.join(missing)}, which the refill fills"]}
    return {**shown, "comparison": "matches", "differences": []}


def _zone_uuid(zone: Any) -> str:
    """The zone's one ``(uuid ...)``, or "" when it has none, or more than one id token: KiCad then takes the last (issue 606)."""
    ids = [c for c in zone.children if not c.is_atom and c.name in ("uuid", "tstamp")]
    return str(ids[0].values[0]) if len(ids) == 1 and ids[0].name == "uuid" and ids[0].values else ""


def _zones_by_uuid(root: Any) -> dict[str, list[Any]]:
    """Every copper zone with a uuid (board-level and footprint-nested) in file order, keepouts left out. KiCad keeps a
    uuid that several zones share when it saves (issue 606), so each uuid has a list."""
    nodes = [c for c in root.children if c.name == "zone"]
    for footprint in root.children:
        if footprint.name == "footprint":
            nodes.extend(c for c in footprint.children if c.name == "zone")
    out: dict[str, list[Any]] = {}
    for zone in nodes:
        if zone.find("keepout") is None and _zone_uuid(zone):
            out.setdefault(_zone_uuid(zone), []).append(zone)
    return out


def _zone_nodes(root: Any) -> dict[str, Any]:
    """``_zones_by_uuid`` for a caller that needs one zone per uuid: raises ``ValueError`` on a shared one, which would
    hide a zone."""
    zones = _zones_by_uuid(root)
    shared = sorted(u for u, same in zones.items() if len(same) > 1)
    if shared:
        raise ValueError(f"several copper zones share a uuid ({', '.join(shared)})")
    return {u: same[0] for u, same in zones.items()}


def _zone_identity(zone: Any) -> tuple:
    """What tells zones with one uuid apart, as KiCad writes it: name, priority, layers and outline."""
    def values(name: str) -> tuple:
        node = raw_geometry.child(zone, name)
        return tuple(map(str, node.values)) if node is not None else ()

    outline = tuple(write_layer.serialise(p, compact=True) for p in zone.find_all("polygon"))
    return values("name"), values("priority") or ("0",), tuple(sorted(values("layers") or values("layer"))), outline


def _own_refilled(node: Any, stored: list[Any], refilled: list[Any]) -> tuple[list[Any | None], str]:
    """The zones of the refilled copy that ``node`` may be, given every zone of its uuid in the file and in the copy, or
    none and why. A uuid used once on both sides decides alone. KiCad may save zones in another order, so their place in
    the file tells nothing (issue 606)."""
    if len(stored) == 1 and len(refilled) <= 1:
        return [refilled[0] if refilled else None], ""
    if len(stored) != len(refilled):
        return [], f"{len(stored)} zone(s) carry this uuid in the file, {len(refilled)} after the refill"
    mine = _zone_identity(node)
    own = [z for z in refilled if _zone_identity(z) == mine]
    if len(own) != sum(_zone_identity(z) == mine for z in stored):
        return [], "several zones share this uuid, and the refilled copy writes name, priority, layers or outline differently"
    return own, ""


def _compare_with_own(node: Any, stored: list[Any], refilled: list[Any], saved: bool) -> dict[str, Any]:
    """``compare_zone_fill`` of ``node`` with its own zone of the refilled copy, never with another one's data."""
    own, why = _own_refilled(node, stored, refilled)
    results = [compare_zone_fill(node, z, refill_saved=saved) for z in own]
    if results and len({r["comparison"] for r in results}) == 1:
        return results[0]
    if why:
        return {"comparison": "not_compared", "differences": [why]}
    return {"comparison": "not_compared", "indistinct": True, "differences": [
        "several zones share this uuid, name, priority, layers and outline but not the refilled fill, so they cannot be told apart"]}


_TEARDROP_OUTLINE_DIGITS = 4  # mm; KiCad writes 1e-6, the regenerated outline is deterministic


def _is_teardrop(zone: Any) -> bool:
    """As KiCad's parser: only the type makes a zone a teardrop. ``(attr (teardrop))`` alone leaves it an ordinary zone,
    which keeps its uuid (issue 602)."""
    types = [t for a in zone.find_all("attr") for d in a.find_all("teardrop") for t in d.find_all("type")]
    return any(str(v) in ("padvia", "track_end") for t in types for v in t.values)


def _teardrop_key(zone: Any) -> tuple | None:
    """Issue 445: KiCad 10 saves teardrop zones without uuid, and the refill (FillAllZones)
    regenerates them unless the board has legacy teardrops (see _legacy_teardrops), so they are matched by type, layers, net and raw outline instead. None for a
    zone that is not a teardrop or whose key cannot be read (never matched)."""
    attr = next((a.find("teardrop") for a in zone.find_all("attr") if a.find("teardrop") is not None), None)
    polygon = zone.find("polygon")
    pts = polygon.find("pts") if polygon is not None else None
    if attr is None or pts is None or any(c.name != "xy" for c in pts.children):
        return None
    kind = attr.find("type")
    layers = raw_geometry.child(zone, "layers") if raw_geometry.child(zone, "layers") is not None else zone.find("layer")
    net = zone.find("net")
    outline = tuple((round(float(c.values[0]), _TEARDROP_OUTLINE_DIGITS), round(float(c.values[1]), _TEARDROP_OUTLINE_DIGITS))
                    for c in pts.find_all("xy"))
    return (
        tuple(map(str, kind.values)) if kind is not None else (),
        tuple(map(str, layers.values)) if layers is not None else (),
        tuple(map(str, net.values)) if net is not None else (),
        outline,
    )


def _legacy_teardrops(root: Any) -> bool:
    """KiCad's UpdateTeardrops returns early on legacy teardrops ((legacy_teardrops yes) in general,
    or a board older than 20230517), so the refill does not regenerate them. Unreadable counts as legacy."""
    version = root.find("version")
    try:
        if int(str(version.values[0])) < 20230517:  # type: ignore[union-attr]
            return True  # as KiCad's parser: an old board is legacy whatever the flag says
    except (AttributeError, IndexError, ValueError):
        return True
    general = root.find("general")
    flag = general.find("legacy_teardrops") if general is not None else None
    return flag is not None and (not flag.values or str(flag.values[0]) != "no")


def _teardrop_nodes(root: Any) -> list[tuple[tuple | None, Any]]:
    """(key, node) of every uuid-less teardrop zone, in file order (the order of stored_fill_report)."""
    nodes = [c for c in root.children if c.name == "zone"]
    for footprint in root.children:
        if footprint.name == "footprint":
            nodes.extend(c for c in footprint.children if c.name == "zone")
    out = []
    for zone in nodes:
        if zone.find("keepout") is None and not _zone_uuid(zone) and _is_teardrop(zone):
            out.append((_teardrop_key(zone), zone))
    return out


REPAIR_BY_TOOL = "store a fresh fill with propose_zone_refill / confirm_zone_refill (routing toolset)"
REPAIR_IN_KICAD = "refill and save the board in KiCad 10 (confirm_zone_refill cannot store a fill in this board)"
_FILL_BY_HAND = "choose Edit > Fill All Zones and save the board"
_VERIFY_AGAIN = "so the copper changes a little: run verify_board again"
REPAIR_TEARDROPS = f"open the board in KiCad 10, {_FILL_BY_HAND}; this draws the teardrops anew, {_VERIFY_AGAIN}"
REPAIR_LEGACY_TEARDROPS = (
    "open the board in KiCad 10, choose Edit > Edit Teardrops, there \"Add teardrops with default values for shape\" for the pads "
    f"and vias that shall have one, and confirm, which ends the legacy form; then {_FILL_BY_HAND}; this draws the teardrops anew "
    f"from the pad and via settings and removes those of pads and vias without one, {_VERIFY_AGAIN}")
REPAIR_BY_DELETING = ("in KiCad 10 delete all but one of the zones that share uuid, name, priority, layers and outline, then refill "
                      "and save the board")


def fill_repair(zones: list[dict[str, Any]]) -> str:
    """What repairs the stored fill of a board with these ``zones`` (of its report, compared): the tool only where it takes the
    board, so not with a zone without a uuid, a uuid used twice or a zone this report does not read. Zones that cannot be
    told apart (``indistinct``) stay so after a save in KiCad: all but one have to go. Teardrops are for KiCad to redraw (issue 602)."""
    if any(z.get("indistinct") for z in zones):
        return REPAIR_BY_DELETING
    if any(z.get("legacy_teardrop") for z in zones):
        return REPAIR_LEGACY_TEARDROPS
    if any(z.get("teardrop") for z in zones):
        return REPAIR_TEARDROPS
    uuids = [z["uuid"] for z in zones]
    by_tool = all(uuids) and len(set(uuids)) == len(uuids) and not any(z.get("unread") for z in zones)
    return REPAIR_BY_TOOL if by_tool else REPAIR_IN_KICAD


def _unread_text(zone: dict[str, Any]) -> str:
    return f"the zone may hold copper this check does not read ({zone['unread']}): {REPAIR_IN_KICAD}"


def _read_wider_text(zone: dict[str, Any], repair: str) -> str:
    """Issue 600: why the stored points say nothing about the copper, and what repairs the file."""
    return (
        f"KiCad reads this fill {zone['read_wider_mm']:g} mm larger on every side than the file stores it (a file older "
        f"than version {raw_geometry.PLAIN_FILL_VERSION}, zone without ({raw_geometry.FILL_FORM} no)): {repair}"
    )


def _comparison_summary(status: str, reason: str | None = None) -> dict[str, Any]:
    # No zone list here: each zone of stored_fill["zones"] carries its own comparison (issue 391).
    return {
        "status": status,
        "reason": reason,
        "tolerance": FILL_COMPARISON_TOLERANCE,
        "verdict_effect": FILL_COMPARISON_VERDICT_EFFECT,
        "not_checked": list(FILL_COMPARISON_NOT_CHECKED),
    }


def _fill_stored(stored_fill: dict[str, Any]) -> bool:
    """A readable stored fill with some copper zone: the case a refill is compared with (shared by
    stored_fill_comparison and the run plan, issue 323). Since issue 435 a zone that stores nothing
    is compared too: KiCad's refill may leave it empty as well."""
    return stored_fill.get("status") != "unreadable" and bool(stored_fill.get("zones"))


def stored_fill_comparison(
    pcb_path: Path, stored_fill: dict[str, Any], refill: _Refill | None
) -> dict[str, Any]:
    """Compare the stored fill of ``pcb_path`` with a fresh refill of a scratch copy, per zone.

    Sets ``comparison`` (and ``differences``) on each zone of ``stored_fill`` and returns the
    summary kept as ``stored_fill["comparison"]``. ``status``: ``stale`` (some zone is),
    ``matches`` (every copper zone stored and equal), ``partly_compared`` (no stale zone, but
    some zone has no or a partial stored fill, or was not compared), ``no_copper_zones`` or
    ``not_compared`` (no refill available or it failed; ``reason`` says why). A zone whose fill KiCad reads
    larger than stored (``read_wider_mm``, issue 600) is ``stale`` even when its points equal the refill:
    KiCad plots and checks more copper than the points show; an ``unread`` zone is never more than
    ``not_compared``. Zones that share a uuid are each compared with their own refilled zone (``_own_refilled``, issue 606)
    or not at all. Never raises."""
    zones = stored_fill.get("zones", [])
    if stored_fill.get("status") == "unreadable":
        return _comparison_summary("not_compared", "the stored fill could not be read")
    if not zones:
        return _comparison_summary("no_copper_zones", "the board has no copper zone")
    for zone in zones:
        zone["comparison"] = "none" if not zone["filled_layers"] else "not_compared"
        zone["differences"] = []
    if refill is None:
        return _comparison_summary("not_compared", "no refill was run (none supplied)")
    try:
        with _graded_copy(pcb_path) as scratch:
            before = (scratch.read_bytes(), scratch.stat().st_mtime_ns)
            refill(scratch)
            saved = (scratch.read_bytes(), scratch.stat().st_mtime_ns) != before  # issue 435: proof of a save
            refilled_root = write_layer.load(scratch)  # one parse for both: they only read it (issue 693)
        fresh = _zones_by_uuid(refilled_root)
        fresh_tears = _teardrop_nodes(refilled_root)
        stored_root = write_layer.load(pcb_path)
        stored_nodes = _zones_by_uuid(stored_root)
        seen: Counter[str] = Counter()  # zones of a uuid so far: this list and the report are both in file order
        stored_tears = iter(_teardrop_nodes(stored_root))
        fresh_by_key: dict[tuple, list[Any]] = {}
        for key, node in fresh_tears:
            fresh_by_key.setdefault(key, []).append(node)  # type: ignore[arg-type]
        stored_keys = [key for key, _ in _teardrop_nodes(stored_root)]
        paired: dict[tuple, int] = {}
        legacy = _legacy_teardrops(stored_root)
        for zone in zones:
            if zone.get("stray"):  # no node of its own among those compared here
                continue
            same = stored_nodes.get(zone["uuid"], [])
            node = same[seen[zone["uuid"]]] if same else None
            seen[zone["uuid"]] += 1
            if node is None and zone.get("teardrop") and not zone["uuid"]:
                key, node = next(stored_tears)
                if legacy:
                    zone["differences"] = ["legacy teardrops: the refill does not regenerate them; not compared"]
                    continue
                if key is None:
                    zone["differences"] = ["teardrop zone whose outline could not be read; not compared"]
                    continue
                # Identical teardrops (same key) are paired in file order; a count that differs is stale.
                if stored_keys.count(key) != len(fresh_by_key.get(key, [])):
                    zone["comparison"] = "stale"
                    zone["differences"] = [
                        f"{stored_keys.count(key)} teardrops with this outline stored, "
                        f"{len(fresh_by_key.get(key, []))} regenerated by the refill (it moved or went)"]
                    continue
                pair = fresh_by_key[key][paired.setdefault(key, 0)]
                paired[key] += 1
                if zone["filled_layers"] and not saved:
                    zone["differences"] = ["the refill saved nothing (no proof it ran)"]
                    continue
                zone.update(compare_zone_fill(node, pair, refill_saved=saved))
                continue
            if node is None:
                zone["differences"] = ["the zone has no uuid in the original, or more than one"]
                continue
            if zone["filled_layers"] and not saved:  # issue 436: an unsaved copy equals the stored fill
                zone["differences"] = ["the refill saved nothing (no proof it ran)"]
                continue
            zone.update(_compare_with_own(node, same, fresh.get(zone["uuid"], []), saved))
        extra = [] if legacy else [key for key in fresh_by_key if key is not None and key not in stored_keys]
        for key in extra:  # a teardrop the refill regenerates and the file lacks: its copper is missing
            zones.append({
                "uuid": "", "name": "", "net": str(key[2][-1]) if key[2] else "?",
                "intended_layers": list(key[1]), "filled_layers": [], "missing_layers": list(key[1]),
                "status": "none", "teardrop": True, "only_in_refill": True, "comparison": "stale",
                "differences": ["the refill regenerates a teardrop the file does not hold"],
            })
        if None in fresh_by_key and not legacy:  # an unreadable regenerated teardrop is never fine
            zones.append({
                "uuid": "", "name": "", "net": "?", "intended_layers": [], "filled_layers": [],
                "missing_layers": [], "status": "undetermined", "teardrop": True, "only_in_refill": True, "comparison": "not_compared",
                "differences": ["a teardrop in the refilled copy could not be read"],
            })
        for zone in zones:
            _layers_from_refill(zone)
        if stored_fill.get("status") in ("present", "problems"):
            stored_fill["problems"] = [_stored_fill_problem(z) for z in zones if z["status"] != "present"]
            stored_fill["status"] = "problems" if stored_fill["problems"] else "present"
        repair = fill_repair(zones)
        for zone in zones:
            if zone.get("read_wider_mm"):
                zone["comparison"] = "stale"
                zone["differences"] = [_read_wider_text(zone, repair), *zone["differences"]]
            elif zone.get("unread"):
                zone["comparison"] = "not_compared"
                zone["differences"] = [_unread_text(zone)]
    except Exception as exc:  # noqa: BLE001 - fail closed: a failed refill is never "matches"
        for zone in zones:
            zone["comparison"] = "none" if not zone["filled_layers"] else "not_compared"
            zone["differences"] = []
        reason = f"the refill or the comparison failed ({type(exc).__name__}: {exc})"
        return _comparison_summary("not_compared", reason)
    return _summarise(zones)


def _summarise(zones: list[dict[str, Any]]) -> dict[str, Any]:
    states = {z["comparison"] for z in zones}
    if "stale" in states:
        status = "stale"
    elif states == {"matches"}:
        status = "matches"
    else:
        status = "partly_compared"
    return _comparison_summary(status)


def _stale_finding(zone: dict[str, Any]) -> str:
    label = f"zone {zone['name'] or zone['uuid'] or '?'} (net {zone['net'] or '?'})"
    if zone.get("read_wider_mm"):  # the points alone may equal the refill
        return f"stored fill: {label} is stale: {'; '.join(zone['differences'])}{_table_note(zone)}"
    return (
        f"stored fill: {label} is stale: the stored fill differs from a fresh refill beyond "
        f"the tolerance ({'; '.join(zone['differences'])}); a reader that does not refill sees "
        "the old copper" + _table_note(zone)
    )


def _stored_fill_verdict(stored_fill: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Issue 56: (findings, incomplete reasons) of the stored fill. A missing or stale fill is a
    finding (FAIL); anything not compared or undetermined is a reason (never a PASS)."""
    if stored_fill is None:
        return [], ["stored fill: could not be compared (not read)"]
    if stored_fill.get("status") == "unreadable":
        return [], [f"stored fill: could not be compared ({p})" for p in stored_fill.get("problems", [])]
    findings: list[str] = []
    reasons: list[str] = []
    for zone in stored_fill.get("zones", []):
        if zone.get("comparison") == "stale":
            findings.append(_stale_finding(zone))
        elif zone.get("status") in ("none", "partial") and zone.get("comparison") != "matches":
            findings.append(f"stored fill: {_stored_fill_problem(zone)}")
        elif zone.get("comparison") in ("none", "partial") and zone.get("differences"):  # KiCad fills more than the file stores
            label = f"zone {zone.get('name') or zone.get('uuid') or '?'} (net {zone.get('net') or '?'})"
            findings.append(f"stored fill: {label}: {'; '.join(zone['differences'])}")
        elif zone.get("status") == "undetermined":
            reasons.append(f"stored fill: {_stored_fill_problem(zone)}")
        elif zone.get("comparison") != "matches":
            label = f"zone {zone.get('name') or zone.get('uuid') or '?'} (net {zone.get('net') or '?'})"
            why = (stored_fill.get("comparison") or {}).get("reason") or "; ".join(zone.get("differences", []))
            reasons.append(f"stored fill: {label} could not be compared ({why or zone.get('status')})")
    return findings, reasons


# --- the gate ----------------------------------------------------------------


def _under_width_not_checked(reason: str) -> dict[str, Any]:
    return {"status": "not_checked", "reason": reason, "checked": None, "items": None}


def _under_width(pcb_path: str | Path) -> dict[str, Any]:
    """List every track, arc and via narrower than its net class (issue 743).

    Reuses ``rung_backends._project_rules`` and ``under_width_items``. Reporting only: listed
    beside the verdict and never changes ``PASS``. It does not judge whether a narrow place could
    have been avoided: a "forced" mark was taken out because nothing here proves that no full-width
    route fits (issue 755). An unreadable project, net class or copper node returns
    ``status: "not_checked"`` with ``items: None`` (never an empty list).
    """
    from collections import Counter

    from boardproof import rung_backends

    board = Path(pcb_path)
    try:
        root = write_layer.load(board)  # one parse for both: a large board takes half a minute
        project = rung_backends._project_rules(board, root)
        items, checked = rung_backends.under_width_items(board, Counter(), project, root)
    except Exception as exc:  # noqa: BLE001 - report not_checked, never fail open
        return _under_width_not_checked(f"{type(exc).__name__}: {exc}"[:500])
    return {"status": "checked", "reason": None, "checked": checked, "items": items}


def _incomplete_result(
    parity: str,
    parity_reason: str | None,
    reasons: list[str],
    notes: list[str] | None = None,
    stored_fill: dict | None = None,
) -> dict:
    from boardproof import known_warnings

    return {
        "verdict": "INCOMPLETE",
        "unconnected": [],
        "violations": [],
        "net_differences": [],
        "net_propagation_checked": False,
        "nets_assigned_by_kicad": [],
        "warnings": [],
        "warnings_since_pin": known_warnings.not_compared("the board was not graded"),
        "under_width": _under_width_not_checked("the board was not graded"),
        "unstable": False,
        "warnings_unstable": False,
        "runs": 0,
        "list_complete": False,
        "incomplete_reasons": reasons,
        "notes": notes or [],
        "parity": {"status": parity, "reason": parity_reason},
        "baseline_snapshot": None,
        "lowered_checks": None,  # not read: never "none lowered"
        "stored_fill": stored_fill,
    }


EXAMPLES_PER_GROUP = 3
MAX_WORDS_PER_GROUP = 5  # distinct new_because words counted per group
MAX_GROUPS = 20
MAX_NEW_LISTED = 20  # new warnings listed one by one in the short answer; more are grouped as the others are


def _grouped(warnings: list[dict]) -> tuple[list[dict], int, bool]:
    """``(groups shown, groups left out, anything cut)`` of the warnings by type and description, largest first."""
    groups: dict[tuple, dict] = {}
    for warning in warnings:
        key = (warning.get("type"), warning.get("description"))
        group = groups.setdefault(key, {"type": key[0], "description": key[1], "count": 0, "examples": []})
        group["count"] += 1
        if len(group["examples"]) < EXAMPLES_PER_GROUP:
            group["examples"].append(warning)
        if why := warning.get("new_because"):  # an example need not be one that has these words (issue 791)
            words = group.setdefault("new_because", {})
            words[why] = words.get(why, 0) + 1
    ordered = sorted(groups.values(), key=lambda g: -g["count"])  # stable: ties keep first-seen order
    shown, left_out = ordered[:MAX_GROUPS], max(0, len(ordered) - MAX_GROUPS)
    cut = left_out > 0 or any(g["count"] > len(g["examples"]) for g in shown)
    for group in shown:
        if words := group.get("new_because"):
            group["new_because"] = [{"words": w, "count": n} for w, n in list(words.items())[:MAX_WORDS_PER_GROUP]]
            if len(words) > MAX_WORDS_PER_GROUP:
                group["new_because_left_out"] = len(words) - MAX_WORDS_PER_GROUP
    return shown, left_out, cut


def _group_under_width(section: dict[str, Any]) -> dict[str, Any]:
    """The under-width list in groups by net class, kind, dimension and required value (issue 792), largest first, each
    with its count, the narrowest value and the narrowest ``EXAMPLES_PER_GROUP`` items (they carry their place). A
    section that was not checked stays as it is."""
    items = section.get("items")
    if items is None:
        return section
    groups: dict[tuple, list[dict]] = {}
    for item in items:
        groups.setdefault((item["netclass"], item["kind"], item["dimension"], item["required_mm"]), []).append(item)
    shown = []
    for (netclass, kind, dimension, required), members in sorted(groups.items(), key=lambda g: -len(g[1])):
        members = sorted(members, key=lambda i: i["delivered_mm"])
        shown.append({"netclass": netclass, "kind": kind, "dimension": dimension, "required_mm": required, "count": len(members),
                      "narrowest_mm": members[0]["delivered_mm"], "examples": members[:EXAMPLES_PER_GROUP]})
    return {**{k: v for k, v in section.items() if k != "items"}, "count": len(items), "groups": shown}


def shape_for_display(result: dict[str, Any], *, detail: bool) -> dict[str, Any]:
    """The answer a client reads (issue 276): verdict, reasons and notes first; then what is said about new warnings and the
    new ones apart (issue 642); the others grouped by type and description unless ``detail``. Only the display of warnings is
    cut: the verdict was decided on the complete lists. Without ``detail`` the under-width items are grouped too
    (``_group_under_width``). Errors and unconnected are not shortened here; the size limit of the whole answer is
    ``tool_answer``'s."""
    head = {k: result[k] for k in ("verdict", "looks", "incomplete_reasons", "notes", "lowered_checks", owner_report.KEY, "warnings_since_pin", own_warnings.KEY) if k in result}
    if not detail and own_warnings.KEY in head:
        head[own_warnings.KEY] = own_warnings.shorten(head[own_warnings.KEY])
    rest = {k: v for k, v in result.items() if k not in head and k != "warnings"}
    warnings = result.get("warnings", [])
    if detail:
        return {**head, "warnings": warnings, "warnings_total": len(warnings), "warnings_cut": False, **rest}
    if "under_width" in rest:
        rest["under_width"] = _group_under_width(rest["under_width"])
    new = [w for w in warnings if w.get("new_since_pin")]
    shown, left_out, cut = _grouped([w for w in warnings if not w.get("new_since_pin")])
    out = dict(head)
    new_left_out = 0
    if len(new) > MAX_NEW_LISTED:
        out["warnings_new_grouped"], new_left_out, new_cut = _grouped(new)
        cut = cut or new_cut
    elif new:
        out["warnings_new"] = new
    out |= {"warnings_grouped": shown, "warnings_total": len(warnings), "warnings_cut": cut}
    if cut:
        more = f"{new_left_out} more group(s) of new warnings left out; " if new_left_out else ""
        more += f"{left_out} more group(s) left out; " if left_out else ""
        out["warnings_note"] = (
            f"warnings are grouped by type and description (largest first, at most {MAX_GROUPS} groups, "
            f"{EXAMPLES_PER_GROUP} examples each); {more}call again with detail=true for every warning. "
            "The verdict was decided on the complete lists."
        )
    return {**out, **rest}


def answer_counts(result: dict[str, Any]) -> dict[str, Any]:
    """The number of items of each list of the answer; None where nothing was read, which is never "none"."""
    graded = result.get("runs", 0) > 0
    under_width = (result.get("under_width") or {}).get("items")
    counts = {key: len(result[key]) if graded and key in result else None
              for key in ("unconnected", "violations", "warnings", "net_differences", "nets_assigned_by_kicad")}
    if not result.get("net_propagation_checked"):
        counts["net_differences"] = counts["nets_assigned_by_kicad"] = None
    stored = result.get("stored_fill") or {}
    zones = None if stored.get("status") == "unreadable" else stored.get("zones")
    return {**counts, "under_width": None if under_width is None else len(under_width),
            "stored_fill_zones": None if zones is None else len(zones)}


def short_of(complete: dict[str, Any]) -> dict[str, Any]:
    """The default display of an answer that ``shape_for_display`` made with ``detail=True``."""
    return shape_for_display({k: v for k, v in complete.items() if k not in ("warnings_total", "warnings_cut")}, detail=False)


def tool_answer(result: dict[str, Any], beside: dict[str, Any], *, detail: bool, project: Path, reserve: int = 0) -> dict[str, Any]:
    """The answer of the MCP tool ``verify_board``: ``shape_for_display`` plus ``counts`` and the keys ``beside`` the
    library result, within the size limit (``output_detail.limited``, issue 792). The library result is unchanged."""
    complete = {**shape_for_display(result, detail=True), "counts": answer_counts(result), **beside}
    # "kinds" of boardproof_warnings: one row per kind, each keeps its line (issue 854)
    view = short_of(complete)
    if detail and own_warnings.KEY in view:  # over the limit, detail=true still shows places of every kind
        view[own_warnings.KEY] = own_warnings.shorten(complete[own_warnings.KEY], lines=False)
    return output_detail.limited(complete, view, detail=detail, project=project, reserve=reserve, rows=("kinds",))


# --- the files stay as they are while they are graded ---------------------------


def _judged_files(folder: Path) -> list[tuple[str, Path, Any]]:
    """``(relative name, path, stat)`` of the files of a board's folder that a verdict can depend on (``gate_state._scan``:
    sheets, project, rules, libraries, library tables). Left out: ``.kicad_prl`` (KiCad's view settings, which the gate
    never reads) and, by the scan itself, backup folders and lock files. No file is left out for its name otherwise: a
    board or sheet may bear any. Raises ``ValueError`` when the files cannot be told."""
    from boardproof import gate_state  # it imports this module

    scan = gate_state._scan(folder)  # noqa: SLF001 - the one walk that mirrors _copy_project
    if scan.error:
        limit = (f": the gate looks at no more than {gate_state._MAX_FILES} project files of {_MAX_COPY_BYTES // 2**20} MiB in "  # noqa: SLF001
                 f"all in the folder {folder} and below; move the board with its project into a folder of its own"
                 ) if scan.error.startswith(gate_state._TOO_LARGE) else ""  # noqa: SLF001
        raise ValueError(scan.error + limit)
    return [(name, path, info) for name, path, info in scan.inputs if not path.name.lower().endswith(".kicad_prl")]


def _input_state(pcb_path: Path) -> dict[str, tuple[str | None, int]]:
    """``{file: (sha256, mtime_ns)}`` of the board and its ``_judged_files``, without the project and rules files of
    another board in the board's folder, which KiCad does not read for this one. Raises ``OSError`` or ``ValueError``
    when the files cannot be told."""
    from boardproof import gate_state  # it imports this module

    files = [(pcb_path.name, pcb_path, pcb_path.stat()),
             *((name, path, info) for name, path, info in _judged_files(pcb_path.parent)
               if "/" in name or path.suffix.lower() not in (".kicad_pro", ".kicad_dru") or path.stem == pcb_path.stem)]
    return {name: (gate_state._hash_file(path), info.st_mtime_ns) for name, path, info in files}  # noqa: SLF001


def _state_or_why(pcb_path: Path) -> tuple[dict, str | None]:
    try:
        return _input_state(pcb_path), None
    except (OSError, ValueError) as exc:
        return {}, f"{type(exc).__name__}: {exc}"


def _written_while_graded(pcb_path: Path, before: tuple[dict, str | None]) -> str | None:
    """Issue 859: why the verdict may not be about the files as they are now, or None. The runs, the rules and the
    comparisons read the files at different moments, so a file written meanwhile, also with the same content (a change
    and its undo), leaves no verdict that holds. A board that was never there is left to the runs' own reasons."""
    if not pcb_path.is_file() and pcb_path.name not in before[0]:
        return None
    after = _state_or_why(pcb_path)
    if why := before[1] or after[1]:
        return f"it could not be shown that the project's files stayed as they were while they were graded ({why})"
    unread = sorted(name for state in (before[0], after[0]) for name, (sha, _) in state.items() if sha is None)
    if unread:
        return f"file(s) of the project could not be read ({', '.join(dict.fromkeys(unread))}), so they are not shown unchanged"
    names = sorted(name for name in before[0].keys() | after[0].keys() if before[0].get(name) != after[0].get(name))
    if not names:
        return None
    listed = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    return (f"file(s) of the project were written while the board was graded ({listed}), so the verdict may not be about "
            "the files as they are now: save, leave the project alone and run verify_board again")


def verify_board(
    pcb_path: str | Path,
    *,
    parity: str,
    parity_reason: str | None = None,
    baseline: dict | None = None,
    drc: _Drc | None = None,
    refill: _Refill | None = None,
    progress: Callable[[str], None] | None = None,
    time_limit_s: float | None = None,
    baseline_path: str | Path | None = None,
) -> dict[str, Any]:
    """Grade a board against the acceptance gate.

    ``baseline_path`` (issue 363) is the file ``pin_baseline_file`` wrote, an alternative to
    ``baseline``: exactly one of the two; both are refused before any run. A missing, unreadable,
    malformed or edited file is INCOMPLETE, never a pass.

    ``parity`` is mandatory: ``"required"`` or ``"not_applicable"`` (the latter needs
    ``parity_reason`` and is rejected when a schematic exists). ``drc`` and ``refill`` replace the
    ``kicad-cli`` subprocess boundary (tests only; with ``drc`` injected and no ``refill`` the
    stored fill is not compared with a refill). Anything that stops a check from
    running yields ``INCOMPLETE``, never an exception and never a pass; evidence
    already collected still counts (``FAIL`` takes precedence over ``INCOMPLETE``).
    ``notes`` are informational (for example, the units of one part disagree on DNP): never
    a reason, they never change the verdict. ``stored_fill`` reports what the original file
    itself stores as zone fill (property B) and ``stored_fill["comparison"]`` compares it with a
    fresh refill per zone (``matches`` or ``stale`` within a stated tolerance, issue 101). Since
    issue 56 the verdict covers both properties (``scope``): a missing or stale stored fill is a
    finding in ``stored_fill["findings"]`` and the verdict is FAIL; a stored fill that could not be
    compared is an incomplete reason, never a PASS. ``progress`` receives the plan before the first ``kicad-cli`` run
    and one line per run (issue 323); the same lines are in ``result["progress"]``, whose ``callback_error`` holds the first
    exception the callback raised (later lines are then not sent). Reporting only.
    ``time_limit_s`` is the limit of each kicad-cli run, the refill included (issue 362): default
    and minimum ``kicad_cli._TIMEOUT_SECONDS``, maximum ``kicad_cli.MAX_TIMEOUT_SECONDS``; a value
    outside is clamped with a note. ``progress["time_limit_s"]`` echoes the limit used. A run that
    hits it is INCOMPLETE as before: the limit never changes what the verdict checks.
    A file of the project written during the call (``_written_while_graded``) is an incomplete reason.
    """
    # Read beside the kicad-cli runs and attached after the verdict is decided: never an input of it (issue 780).
    with ThreadPoolExecutor(max_workers=1) as side:
        own = side.submit(own_warnings.read, pcb_path)
        before = _state_or_why(Path(pcb_path))  # before anything is read for the verdict
        result = _graded(pcb_path, parity, parity_reason, baseline, drc, refill, progress, time_limit_s, baseline_path)
    if why := _written_while_graded(Path(pcb_path), before):
        result["incomplete_reasons"] = [*result["incomplete_reasons"], why]
        if result["verdict"] == "PASS":
            result["verdict"] = "INCOMPLETE"
    return result | {own_warnings.KEY: own.result()}


# Said with a PASS by the tool, never an input of a verdict (issue 808).
LOOKS_NOT_JUDGED = ("PASS does not judge looks: before you call the layout tidy, look at the whole board, starting with "
                    "report_board_tidiness(overview=true) (load_toolset verification).")


def owner_section(result: dict[str, Any], pcb_path: str | Path) -> dict[str, Any]:
    """``tell_the_owner`` of a ``verify_board`` result (``owner_report.for_gate``): for the tool's answer, not part of the
    library result, so that the internal calls of other tools do not pay for it. Never an input of the verdict (issue 803)."""
    try:
        return owner_report.for_gate(result, pcb_path)
    except Exception as exc:  # noqa: BLE001 - said, never at the cost of the verdict
        return owner_report.section([f"The list of what the owner has to be told could not be made ({type(exc).__name__}): "
                                     "read the whole answer before the board is ordered."])


def _graded(
    pcb_path: str | Path, parity: str, parity_reason: str | None, baseline: dict | None, drc: _Drc | None,
    refill: _Refill | None, progress: Callable[[str], None] | None, time_limit_s: float | None,
    baseline_path: str | Path | None,
) -> dict[str, Any]:
    """``verify_board`` without the section of Boardproof's own warnings."""
    limit, note = time_limit(time_limit_s)
    record = _Progress(progress)
    record.record["time_limit_s"] = limit
    if why := kicad_cli.unsupported_in_use():  # issue 875: nothing it would say is measured, so it is the one reason
        return _incomplete_result(parity, parity_reason, [why]) | {
            "progress": record.record, "rule_loosening": rule_loosening.not_compared(why), "scope": VERDICT_SCOPE}
    if refill is kicad_refill_in_place or (refill is None and drc is None):
        refill = functools.partial(kicad_refill_in_place, timeout=limit, compare_only=True)
    if drc is None:
        drc = functools.partial(kicad_cli.run_drc, timeout=limit)
    baseline_problem = None
    if baseline is not None and baseline_path is not None:
        return _incomplete_result(parity, parity_reason, [
            "baseline and baseline_path both given: pass exactly one of the two"
        ]) | {"progress": record.record}
    if baseline_path is not None:
        baseline, baseline_problem = load_baseline_file(baseline_path)
    elif baseline is not None and "truncated" in baseline:  # a cut answer of pin_rule_baseline (issue 792)
        baseline, baseline_problem = None, ("the baseline is a shortened answer of pin_rule_baseline, not the pinned rules: "
                                            "pass its baseline_path")
    result = _verify_board(pcb_path, parity, parity_reason, baseline, drc, refill, record, baseline_problem)
    if result.get("rule_loosening") is None:
        if baseline is None:
            result["rule_loosening"] = rule_loosening.not_compared(baseline_problem or "no rule baseline was passed")
        else:  # the runs failed: the files can still be compared
            result["rule_loosening"] = _rule_loosening(baseline, None, Path(pcb_path))
            result["notes"].extend(rule_loosening.note_lines(result["rule_loosening"], rules_file=True))
    findings, reasons = _stored_fill_verdict(result.get("stored_fill"))
    if result.get("stored_fill") is not None:
        result["stored_fill"]["findings"] = findings
    result["incomplete_reasons"] = [*result["incomplete_reasons"], *reasons]
    if findings:
        result["verdict"] = "FAIL"
    elif reasons and result["verdict"] == "PASS":
        result["verdict"] = "INCOMPLETE"
    result["scope"] = VERDICT_SCOPE
    if note:
        result["notes"] = [note, *result.get("notes", [])]
    return result


def time_limit(requested: float | None) -> tuple[float, str | None]:
    """The per-run limit in seconds within the bounds, and a note when ``requested`` was clamped."""
    low, high = kicad_cli._TIMEOUT_SECONDS, kicad_cli.MAX_TIMEOUT_SECONDS  # noqa: SLF001 - the default is the floor
    if requested is None:
        return low, None
    if not math.isfinite(requested):
        return low, f"time_limit_s {requested} is not a number of seconds: the default {low} s is used"
    used = min(max(float(requested), low), high)
    if used == requested:
        return used, None
    return used, f"time_limit_s {requested} is outside {low} to {high} s: clamped to {used:g} s"


class _Progress:
    """Run n of m, finished or failed, with seconds: told to a callback and kept for the result."""

    def __init__(self, tell: Callable[[str], None] | None) -> None:
        self._callback = tell
        self._lock = threading.Lock()
        self.record: dict[str, Any] = {"planned_runs": 0, "plan": None, "runs": [], "callback_error": None}

    def _tell(self, message: str) -> None:
        # The callback only reports: its failure is recorded once and never reaches the gate.
        if self._callback is None or self.record["callback_error"] is not None:
            return
        try:
            self._callback(message)
        except Exception as exc:  # noqa: BLE001 - isolate the reporter from the verdict
            self.record["callback_error"] = f"{type(exc).__name__}: {exc}"

    def plan(self, runs: int, board: Path) -> None:
        size = board.stat().st_size / 1e6 if board.is_file() else 0.0
        self.record["planned_runs"] = runs
        self.record["plan"] = (
            f"plan: {runs} kicad-cli run(s) on a {size:.1f} MB board; expected duration: each run is a full "
            "DRC with zone refill (the runs on a stored fill, for shorts and under the schematic's net names: without), seconds on a small board and several minutes on a large one; "
            "an estimate for the rest follows run 1; the schematic parity check adds short kicad-cli "
            "calls (a netlist export, a schematic upgrade per sheet) that are not counted"
        )
        self._tell(self.record["plan"])

    def timed(self, kind: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def run(*args: Any, **kwargs: Any) -> Any:
            start = time.monotonic()
            try:
                out = call(*args, **kwargs)
            except BaseException:
                self._done(kind, "failed", time.monotonic() - start)
                raise
            self._done(kind, "finished", time.monotonic() - start, out.get("library_tables") if isinstance(out, dict) else None)
            return out

        return run

    def _done(self, kind: str, status: str, seconds: float, tables: dict | None = None) -> None:
        with self._lock:  # the gate runs report from parallel threads (issue 402)
            self._done_locked(kind, status, seconds, tables)

    def _done_locked(self, kind: str, status: str, seconds: float, tables: dict | None) -> None:
        runs, planned = self.record["runs"], self.record["planned_runs"]
        runs.append({"run": len(runs) + 1, "kind": kind, "status": status, "seconds": round(seconds, 1),
                     **({"library_tables": tables} if tables else {})})  # issue 651: the tables KiCad was given
        line = f"run {len(runs)} of {planned} {status}: {kind}, {seconds:.1f} s"
        if len(runs) == 1 and planned > 1:
            line += f"; about {seconds * (planned - 1):.0f} s remaining if the others take as long"
        self._tell(line)


def _warnings_since_pin(
    baseline: dict | None, problem: str | None, warnings: list[dict], labelled: list[dict], truncated: list[str],
    load: Callable[[], Any], changed: list[str], unproven: bool, run: dict,
) -> tuple[list[dict], dict]:
    """Issue 642: ``labelled`` (one per entry of ``warnings``) with those that are new since the pin first and marked, and what was
    compared. Order and marks only: no warning is left out, whatever fails here."""
    from boardproof import known_warnings

    if baseline is None:
        return labelled, known_warnings.not_compared(problem or "no baseline was passed")
    try:
        new, summary = known_warnings.compare(baseline, warnings, _cut_warnings(truncated), load, changed=changed, unproven=unproven, run=run)
    except Exception as exc:  # noqa: BLE001 - said as not compared, never as none new
        return labelled, known_warnings.not_compared(f"the comparison failed: {type(exc).__name__}: {exc}")
    marked = [{**labelled[n], "new_since_pin": True, **({"new_because": why} if why else {})} for n, why in sorted(new.items())]
    return [*marked, *(w for n, w in enumerate(labelled) if n not in new)], summary


def _load_or_error(path: Path) -> Any:
    try:
        return write_layer.load(path)
    except Exception as exc:  # noqa: BLE001 - reported as a reason by the caller
        return exc


def _refill_runs(stored_fill: dict[str, Any], refill: _Refill | None) -> bool:
    """Whether stored_fill_comparison will call ``refill``."""
    return refill is not None and _fill_stored(stored_fill)


def _verify_board(
    pcb_path: str | Path,
    parity: str,
    parity_reason: str | None,
    baseline: dict | None,
    drc: _Drc | None,
    refill: _Refill | None,
    progress: _Progress,
    baseline_problem: str | None = None,
) -> dict[str, Any]:
    pcb_path = Path(pcb_path)
    run_drc = progress.timed("DRC with zone refill", drc)
    check_parity, schematic_problems = _check_parity(pcb_path, parity, parity_reason)
    known_problems = len(schematic_problems)
    incomplete_reasons = list(schematic_problems)
    notes: list[str] = []  # informational: never a reason, never changes the verdict
    # Issue 480: without a usable project file KiCad may grade against its defaults, so no PASS. KiCad says as little
    # about a value of the wrong type, and a baseline pinned from the same file agrees with it (issue 576).
    if pcb_path.is_file() and (why := rule_files.problem(pcb_path, every_value=True)):
        incomplete_reasons.append(f"{rule_files.CODE}: {why}")
    stored_fill = stored_fill_report(pcb_path)
    # Issue 480: KiCad's own readers (and the plotter) see the STORED fill, so it gets a DRC run too.
    grade_stored = any(z.get("filled_layers") for z in stored_fill.get("zones", []))
    # Issue 403: the default refill runs the gate's DRC flags, so its report is gate run 1
    # (measured equal to a plain refill DRC on verify_pass_base); only with the real DRC too,
    # never mixed with an injected one, and a stub's None is never a run.
    reused: list[dict] = []
    saved: list[Any] = []  # issue 332: KiCad's saved scratch copy (its propagated nets), parsed
    real_drc = isinstance(drc, functools.partial) and drc.func is kicad_cli.run_drc
    reuse = all(isinstance(f, functools.partial) for f in (refill, drc)) and (
        refill.func is kicad_refill_in_place and drc.func is kicad_cli.run_drc  # type: ignore[union-attr]
    )
    if reuse:
        refill = functools.partial(refill, schematic_parity=check_parity)
    dru_raw = _dru_raw_or_none(pcb_path)
    short_run = real_drc and _short_run_needed(pcb_path, dru_raw)
    extra_runs = grade_stored + short_run
    progress.plan(GATE_RUNS + (_refill_runs(stored_fill, refill) and not reuse) + extra_runs, pcb_path)
    if refill is not None:
        timed_refill = progress.timed("refill to compare the stored fill", refill)

        def refill(path: Path) -> Any:
            report = timed_refill(path)
            if reuse:
                saved.append(_load_or_error(path))  # the refill saved this scratch copy
                if not _missing_lists(report, check_parity):
                    reused.append(report)
            return report
    stored_fill["comparison"] = stored_fill_comparison(pcb_path, stored_fill, refill)
    if reuse and _refill_runs(stored_fill, refill) and not reused:
        progress.plan(GATE_RUNS + 1 + extra_runs, pcb_path)  # the refill ran but is not a gate run: re-plan

    reports: list[dict] = []
    stored_report: dict | None = None
    loading: dict | None = None
    parity_grade = schematic_parity.Grade()
    try:
        with ExitStack() as copies:
            # Issue 402: the runs run at once, each on its own copy (no shared file or lock).
            boards = [copies.enter_context(_graded_copy(pcb_path)) for _ in range(GATE_RUNS - len(reused))]
            board = boards[0]

            # Issue 332: with the real DRC, gate run 1 also saves its scratch copy (same flags,
            # issue 403), so KiCad's propagated nets come at no extra run.
            save_run = progress.timed("DRC with zone refill", functools.partial(
                kicad_cli.refill_and_save, timeout=drc.keywords.get("timeout") if real_drc else None, compare_only=True))

            def gate_run(copy: Path) -> dict:
                if real_drc and not saved and copy is board:
                    report = save_run(copy, schematic_parity=check_parity)
                    saved.append(_load_or_error(copy))
                else:
                    report = run_drc(copy, refill_zones=True, schematic_parity=check_parity)
                return _require_lists(report, check_parity)

            def stored_run(copy: Path) -> dict:
                run = progress.timed("DRC on the stored fill, no refill", drc)
                return _require_lists(run(copy, refill_zones=False, schematic_parity=False), False)

            def named_run(copy: Path, **flags: bool) -> dict:
                progress.plan(progress.record["planned_runs"] + 1, pcb_path)  # only with a renamed net: re-plan
                return progress.timed("DRC under the schematic's net names, no refill", drc)(copy, **flags)

            stored_copy = copies.enter_context(_graded_copy(pcb_path)) if grade_stored else None
            # Beside the kicad-cli runs, so that most of its time falls inside theirs (issue 755); the gate waits for it.
            under_width = copies.enter_context(ThreadPoolExecutor(max_workers=1)).submit(_under_width, pcb_path)
            with ThreadPoolExecutor(max_workers=GATE_RUNS) as pool:
                futures = [pool.submit(gate_run, copy) for copy in boards]
                stored_future = pool.submit(stored_run, stored_copy) if stored_copy is not None else None
                short_future = pool.submit(_short_run, pcb_path, dru_raw, progress, drc) if short_run else None
            loading = short_future.result() if short_future is not None else None
            if stored_future is not None:
                try:
                    stored_report = stored_future.result()
                except (kicad_cli.KicadCliError, OSError, ValueError) as exc:
                    incomplete_reasons.append(f"stored fill: the DRC on the stored fill could not complete: {exc}")
            reports.extend(reused)
            for future in futures:
                try:
                    reports.append(future.result())
                except (kicad_cli.KicadCliError, OSError, ValueError) as exc:
                    incomplete_reasons.append(f"kicad-cli could not complete a run: {exc}")
            if reports and parity == "required" and pcb_path.with_suffix(".kicad_sch").is_file():
                # On the graded copy: the files the parity runs read. A failure is a reason,
                # never an exception that would discard the evidence of the runs.
                try:
                    schematic_problems.extend(_netlist_count_problems(
                        board.with_suffix(".kicad_sch"), notes, progress.record["time_limit_s"]
                    ))
                except Exception as exc:  # noqa: BLE001 - fail closed
                    schematic_problems.append(f"{_GUARD} could not run ({type(exc).__name__}: {exc})")
                incomplete_reasons.extend(schematic_problems[known_problems:])
                # Not on ``board``: the guard's load check has rewritten its sub-sheets.
                parity_grade = _grade_parity(
                    reports, stored_report, pcb_path, boards[-1].with_suffix(".kicad_sch"), not schematic_problems,
                    named_run, progress.record["time_limit_s"])
        if not reports:
            return {**_incomplete_result(parity, parity_reason, incomplete_reasons, notes, stored_fill),
                    "progress": progress.record}
        try:
            current = _current_rules(pcb_path, _ignored_keys(reports[0]))
        except Exception as exc:  # noqa: BLE001 - fail closed: rules that cannot be read are never as pinned
            return _incomplete_result(
                parity,
                parity_reason,
                [*incomplete_reasons, f"the project or rules file could not be read ({type(exc).__name__}: {exc})"],
                notes,
                stored_fill,
            ) | {"progress": progress.record}
    except (kicad_cli.KicadCliError, OSError, ValueError, RecursionError) as exc:
        return _incomplete_result(
            parity,
            parity_reason,
            [*incomplete_reasons, f"kicad-cli could not complete: {exc}"],
            notes,
            stored_fill,
        ) | {"progress": progress.record}

    net_differences: list[dict] = []
    nets_assigned_by_kicad: list[dict] = []
    propagation_checked = False
    if saved:
        try:
            if isinstance(saved[0], Exception):
                raise saved[0]
            net_differences, nets_assigned_by_kicad = net_propagation.compare(write_layer.load(pcb_path), saved[0])
            propagation_checked = True
        except Exception as exc:  # noqa: BLE001 - fail closed: unchecked is never clean
            incomplete_reasons.append(
                f"KiCad's propagated nets could not be compared ({type(exc).__name__}: {exc})")
    elif real_drc:
        incomplete_reasons.append("KiCad's propagated nets were not compared: no saved copy of the board")

    incomplete_reasons.extend(parity_grade.reasons)
    notes.extend(parity_grade.notes)
    classified = [(*_deciding(errors, warnings, parity_grade), unknown)
                  for errors, warnings, unknown in map(_classify, reports)]
    errors_by_run = [errors for errors, _, _ in classified]
    load = functools.cache(lambda: write_layer.load(pcb_path))
    nets = None
    if any(report.get("unconnected_items") for report in [*reports, *([stored_report] if stored_report is not None else [])]):
        reassigned = {d["uuid"] for d in [*net_differences, *nets_assigned_by_kicad]} if propagation_checked else None
        nets = _board_nets(load, reassigned, notes)
    unconnected_by_run = [_unconnected(report, nets) for report in reports]
    errors = _union(errors_by_run)
    warnings_by_run = [warnings for _, warnings, _ in classified]
    warnings = _union(warnings_by_run)
    unconnected_entries = _union(unconnected_by_run)

    key_sets = [set(e) | set(u) for e, u in zip(errors_by_run, unconnected_by_run)]
    unstable = any(keys != key_sets[0] for keys in key_sets)
    # Warnings never decide the verdict nor `unstable` (which refuses a PASS downstream): reported apart.
    warnings_unstable = any(set(w) != set(warnings_by_run[0]) for w in warnings_by_run)

    # Issue 480: what only the stored fill shows is as real as a finding of the refilled runs.
    truncation_reports = list(reports)
    if stored_report is not None:
        stored_errors, _, stored_unknown = _classify(stored_report)
        errors |= {k: {**v, "stored_fill_only": True} for k, v in stored_errors.items() if k not in errors}
        unconnected_entries |= {
            k: {**v, "stored_fill_only": True}
            for k, v in _unconnected(stored_report, nets).items() if k not in unconnected_entries
        }
        classified.append(({}, {}, stored_unknown))
        truncation_reports.append(stored_report)

    if loading is not None:  # issue 591: a short that only the run with a clearance above zero shows
        hidden = {"violations": [v for v in (loading.get("report") or {}).get("violations", []) if muted_checks.is_short(v)]}
        errors |= {k: {**v, "short_run_only": True} for k, v in _classify(hidden)[0].items() if k not in errors}

    unknown = sorted({s for _, _, unknown_set in classified for s in unknown_set})
    if unknown:
        incomplete_reasons.append(f"unrecognised severity string(s) counted as errors: {unknown}")
    unparsed = sum(1 for net, *_ in unconnected_entries if net is None)
    if unparsed:
        incomplete_reasons.append(
            f"net could not be determined for {unparsed} unconnected item(s): "
            "the report does not name exactly one net of the board file (net is null there); resolve by position against the raw board"
        )
    truncated = sorted({code for report in truncation_reports for code in _truncated_codes(report)})
    for code in truncated:
        incomplete_reasons.append(f"report truncated at the KiCad cap for '{code}'")
    # Issue 591: a muted check leaves no finding, so this is judged with and without a baseline.
    lowered, muted_reasons, muted_notes = muted_checks.judge(
        current, truncation_reports, dru_raw, _text_variables(pcb_path), loading)
    incomplete_reasons.extend(muted_reasons)
    notes.extend(muted_notes)
    rule_changes = None
    loosening = None
    changed: list[str] = []
    unproven = False  # whether the rules are not proven to be the pinned ones
    if baseline_problem is not None:
        incomplete_reasons.append(baseline_problem)
    elif baseline is None:
        incomplete_reasons.append(owner_report.Said(
            "rules not pinned: a PASS cannot be certified against unpinned rules; "
            "call pin_rule_baseline before the work and pass its result as baseline "
            "(or its baseline_path)", owner="the design rules were not recorded before the work, so no PASS can be given",
            kind=owner_report.UNPINNED))
    else:
        try:
            # A baseline without one of the PROJECT_SECTIONS is older than that key: _rules_text judges it.
            changed = sorted(key for key in current if not rule_loosening.same(baseline.get(key), current[key])
                             and (key in baseline or key not in rule_loosening.PROJECT_SECTIONS))
        except RecursionError:  # fail closed: a project nested too deep to compare
            changed = []
            unproven = True
            incomplete_reasons.append("the pinned rules could not be compared: the project settings are nested too deep")
        text_reasons, neutral = _rules_text(baseline, current, pcb_path)
        unproven = unproven or bool(text_reasons)
        incomplete_reasons.extend(text_reasons)
        if neutral:  # issue 556: comments and blanks only, proven on the raw texts
            changed = [key for key in changed if key not in ("dru_sha256", "dru_severity_clauses")]
            notes.append("rules file text changed, no rule changed: only comment lines, blanks or line ends differ "
                         "from the pinned .kicad_dru")
        if changed:
            incomplete_reasons.append(f"rules changed since pinning: {', '.join(changed)}")
        if "dru_sha256" in changed:
            rule_changes = _rule_changes(baseline, pcb_path, notes)
        loosening = _rule_loosening(baseline, current, pcb_path)
        notes.extend(rule_loosening.note_lines(loosening, rules_file=rule_changes is None))

    # Labels annotate the findings after the verdict's inputs are fixed: they never filter or count (issue 327).
    # One parse of the raw board for both lists (none when there are no findings).
    labelled, labels_error = drc_labels.label_findings(pcb_path, [*errors.values(), *warnings.values()])
    labelled_errors, labelled_warnings = labelled[: len(errors)], labelled[len(errors):]

    uncertain = _uncertain_nets(load, list(unconnected_entries.values()), notes)

    # FAIL (demonstrably bad board) takes precedence over INCOMPLETE (missing evidence).
    if unconnected_entries or errors or net_differences:
        verdict = "FAIL"
    elif incomplete_reasons:
        verdict = "INCOMPLETE"
    else:
        verdict = "PASS"
    # After the verdict, and never an input of it (issue 642).
    labelled_warnings, since_pin = _warnings_since_pin(
        baseline, baseline_problem, list(warnings.values()), labelled_warnings, truncated, load, changed, unproven,
        _run_of(pcb_path, reports[0], schematic_problems))
    return {
        "verdict": verdict,
        "unconnected": [
            {"net": net, "items": entry.get("items", []),
             **({"stored_fill_only": True} if entry.get("stored_fill_only") else {}),
             **({"net_uncertain": True} if unsure or net is None else {})}
            for ((net, *_), entry), unsure in zip(unconnected_entries.items(), uncertain, strict=True)
        ],
        "violations": labelled_errors,
        # FAIL reasons: the file states a net KiCad does not give this copper (issue 332).
        "net_differences": net_differences,
        "net_propagation_checked": propagation_checked,  # True only after compare returned (an injected DRC never compares)
        # Informational: copper the file puts on no net and KiCad on one (no claim, never a reason).
        "nets_assigned_by_kicad": nets_assigned_by_kicad,
        "warnings": labelled_warnings,
        "warnings_since_pin": since_pin,
        "under_width": under_width.result(),
        "labels_error": labels_error,
        "unstable": unstable,
        "warnings_unstable": warnings_unstable,
        "runs": len(reports),
        "list_complete": not truncated,
        "incomplete_reasons": incomplete_reasons,
        "notes": notes,
        "parity": {"status": parity, "reason": parity_reason,
                   **({"renamed_nets": parity_grade.renamed} if parity == "required" else {}),
                   **({"not_compared": why} if not check_parity and (why := _not_compared(pcb_path)) else {})},
        # Digests only (issues 363, 391): the pinned file holds the keys and the text.
        "baseline_snapshot": {"dru_sha256": current["dru_sha256"], "rules_digest": rules_digest(current)},
        "lowered_checks": lowered,
        "rule_changes": rule_changes,
        "rule_loosening": loosening,
        "zone_layer_rules": _zone_layer_rules(pcb_path, str(reports[0].get("kicad_version") or "unknown"), notes),
        "stored_fill": stored_fill,
        "progress": progress.record,
    }
