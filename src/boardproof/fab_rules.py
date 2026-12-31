"""A manufacturer's fabrication limits as rules in a board's ``.kicad_dru`` (GitHub issue 73).

``propose_fab_rules`` / ``confirm_fab_rules`` write a managed block of custom rules built from a
local manufacturer profile (``manufacturing_profiles``), one ``#`` comment per rule naming the
profile field, the source page and its fetch date. ``check_fab_rules`` compares an existing
``.kicad_dru`` with the same profile and lists every rule that differs.

What it never does:

* **Loosen the board.** A custom rule REPLACES the board setup minimum (and, for clearance, the
  net class clearance) for the items it matches (measured, ``dru`` module docstring). A fab rule
  whose value is below what the board's ``.kicad_pro`` already demands for that kind would lower
  the board's floor, so it is left out (``not_written``, reason ``board_stricter``).
* **Write an unverified value.** A profile field that is ``None`` (the fab does not publish it)
  or whose ``field_notes`` call it DERIVED or NOT STATED is left out (reason ``unverified``).
  Only verbatim published numbers become rules.
* **Creepage.** No profile carries a creepage value; mains creepage is a separate ticket.

The block sits right after the ``(version N)`` line, so a hand-written rule after it overrides it
for the items that rule matches (KiCad: the LAST matching rule wins). ``check_fab_rules`` reports
every rule whose minimum lies below the fab floor that applies under its condition, and a profile rule
overridden by a later, lower rule as ``differs`` (same condition or none) or ``unknown`` (another
condition, whose overlap it cannot judge), never as ``matches``.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, dru, kicad_cli, rule_files, write_layer
from boardproof import verify_board as gate
from boardproof.manufacturing_profiles import BoardRulesError, find_rule_files, get_profile, read_project_rules
from boardproof.manufacturing_profiles.compare import copper_weight

FAB_BEGIN = "# >>> boardproof fab rules (managed by propose_fab_rules and confirm_fab_rules; change them there) >>>"
FAB_END = "# <<< boardproof fab rules <<<"
PREFIX = "boardproof_fab_"

# (rule name, constraint, condition, profile field, .kicad_pro rule keys it would replace)
RULES: tuple[tuple[str, str, str | None, str, tuple[str, ...]], ...] = (
    ("clearance", "clearance", None, "min_trace_spacing_mm", ("min_clearance",)),
    ("track_width", "track_width", None, "min_trace_width_mm", ("min_track_width",)),
    ("via_diameter", "via_diameter", "A.Type == 'Via'", "min_via_diameter_mm", ("min_via_diameter",)),
    ("via_hole", "hole_size", "A.Type == 'Via'", "min_via_drill_mm", ("min_via_hole", "min_through_hole_diameter")),
    ("pth_hole", "hole_size", "A.Type == 'Pad' && A.isPlated()", "min_pth_drill_mm", ("min_through_hole_diameter",)),
    # min_via_annular_width is checked on PTH pads too (measured, issue 331), so a pad rule below it loosens pads
    ("pth_annular", "annular_width", "A.Type == 'Pad'", "min_annular_ring_mm", ("min_via_annular_width",)),
    ("hole_to_hole", "hole_to_hole", None, "min_pad_hole_to_hole_mm", ("min_hole_to_hole",)),
    ("via_hole_to_hole", "hole_to_hole", "A.Type == 'Via' && B.Type == 'Via'", "min_via_hole_to_hole_mm", ("min_hole_to_hole",)),
    ("edge_clearance", "edge_clearance", None, "min_copper_to_edge_mm", ("min_copper_edge_clearance",)),
)
_UNVERIFIED_MARKS = ("DERIVED", "NOT STATED", "ASSUMED")

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board, its project or its rules changed since the proposal was made: re-run propose_fab_rules"


def _profile_rules(manufacturer: str, layer_count: int | None, copper_weight_oz: float | None, config_id: str | None):
    """``(profile, rules)`` or raises ``LookupError`` with a usable message."""
    profile = get_profile(manufacturer)
    return profile, profile.get_rules(layer_count, copper_weight_oz, config_id)


def _weight(pcb: Path, manufacturer: str, layer_count: int | None, copper_weight_oz: float | None, config_id: str | None):
    """``(weight, basis)`` as the manufacturability check reads it: the board's stated copper weight, and never a lighter one
    than that (issue 864)."""
    if not pcb.is_file():
        return copper_weight_oz, None
    return copper_weight(write_layer.load(pcb), manufacturer, layer_count, copper_weight_oz, config_id)


def fab_targets(profile: Any, rules: Any) -> tuple[list[dict], list[dict]]:
    """``(targets, unverified)``: every rule the profile backs with a published number, and every
    rule it does not (value missing, or its note says DERIVED / NOT STATED / ASSUMED)."""
    targets, unverified = [], []
    for name, kind, condition, field, _keys in RULES:
        value = getattr(rules, field)
        note = " ".join(str(rules.field_notes.get(field, "")).split())
        row = {"rule": PREFIX + name, "constraint": kind, "condition": condition, "field": field, "min_mm": value}
        if value is None or any(mark in note.upper() for mark in _UNVERIFIED_MARKS) or not dru.representable(value):
            unverified.append({**row, "reason": "unverified", "note": note or "no value published"})
        else:
            targets.append({**row, "source": profile.source_url, "fetched": profile.source_fetched_date, "note": note})
    return targets, unverified


def _board_floors(pcb: Path) -> dict[str, float]:
    """What the ``.kicad_pro`` already demands per rule key, in mm (clearance includes every
    net class clearance: a custom clearance rule replaces those too). Raises ``BoardRulesError`` when they are not known."""
    pro, _ = find_rule_files(pcb)
    if pro is None:
        return {}
    raw, classes, _ = read_project_rules(pro)
    floors = {k: float(v) for k, v in raw.items() if isinstance(v, int | float) and not isinstance(v, bool)}
    class_clearances = [float(c["clearance"]) for c in classes if isinstance(c.get("clearance"), int | float)]
    if class_clearances:
        floors["min_clearance"] = max([floors.get("min_clearance", 0.0), *class_clearances])
    return floors


def _split(targets: list[dict], floors: dict[str, float]) -> tuple[list[dict], list[dict]]:
    keys = {PREFIX + name: k for name, *_rest, k in RULES}
    written, kept = [], []
    for t in targets:
        stricter = {k: floors[k] for k in keys[t["rule"]] if floors.get(k, 0.0) > t["min_mm"] + 1e-9}
        if stricter:
            kept.append({**t, "reason": "board_stricter", "board_setup": stricter})
        else:
            written.append(t)
    return written, kept


def render_block(rules: list[dict], header: str, newline: str = "\n") -> str:
    lines = [FAB_BEGIN, f"# {header}"]
    for r in rules:
        lines.append(
            f"# {r['field']} = {dru.format_mm(r['min_mm'])}; source {r['source']}, fetched {r['fetched']}"
            + (f"; {r['note']}" if r["note"] else "")
        )
        lines.append(f'(rule "{r["rule"]}"')
        if r["condition"]:
            lines.append(f'\t(condition "{r["condition"]}")')
        lines += [f"\t(constraint {r['constraint']} (min {dru.format_mm(r['min_mm'])}))", ")"]
    lines.append(FAB_END)
    return newline.join(lines) + newline


def _block_span(text: str) -> tuple[int, int] | None:
    """Character span of the managed block (whole lines), None when absent; ValueError when broken."""
    begin, end = text.count(FAB_BEGIN), text.count(FAB_END)
    if begin == end == 0:
        return None
    start, stop = text.find(FAB_BEGIN), text.find(FAB_END)
    if begin != 1 or end != 1 or stop < start:
        raise ValueError("the managed fab rules block is broken (its begin and end lines do not pair up)")
    stop = text.find("\n", stop)
    return start, len(text) if stop < 0 else stop + 1


def with_block(text: str | None, block: str) -> str:
    """``text`` with the managed block replaced by ``block`` (inserted after the version line when
    absent). Everything else stays byte for byte. Raises ValueError on a broken block or a file
    without a ``(version N)`` line."""
    if text is None:
        return "(version 1)\n" + block
    span = _block_span(text)
    if span is not None:
        return text[: span[0]] + block + text[span[1] :]
    found = re.search(r"(?m)^[ \t]*\(version", text)  # a "(version" inside a # comment is not the line
    at = found.start() if found else -1
    if at < 0:
        raise ValueError("the rules file has no (version N) line: KiCad ignores it whole")
    eol = text.find("\n", at)
    if eol < 0:
        return text + dru.newline_of(text) + block
    return text[: eol + 1] + block + text[eol + 1 :]


def outside_block(text: str) -> str:
    span = _block_span(text)
    return text if span is None else text[: span[0]] + text[span[1] :]


def _managed_rows(text: str) -> list[dict]:
    span = _block_span(text)
    if span is None:
        return []
    rules, _v, _p = dru.parse("(version 1)\n" + text[span[0] : span[1]])
    return [
        {"rule": r.name, "constraint": c.kind, "condition": r.condition, "min_mm": c.min_mm}
        for r in rules
        for c in r.constraints
    ]


def _expected_rows(written: list[dict]) -> list[dict]:
    return [{k: r[k] for k in ("rule", "constraint", "condition", "min_mm")} for r in written]


def _header(profile: Any, rules: Any) -> str:
    return f"{profile.display_name} {rules.config_id}: {rules.description} (profile source {profile.source_url}, fetched {profile.source_fetched_date})"


def _plan(pcb: Path, manufacturer: str, layer_count: Any, copper_weight_oz: Any, config_id: Any) -> dict:
    try:
        weight, basis = _weight(pcb, manufacturer, layer_count, copper_weight_oz, config_id)
        profile, rules = _profile_rules(manufacturer, layer_count, weight, config_id)
    except Exception as exc:  # noqa: BLE001 - whatever stops the reading, no rule is proposed
        return {"status": "error", "reason": str(exc)}
    targets, unverified = fab_targets(profile, rules)
    try:
        written, kept = _split(targets, _board_floors(pcb))
    except BoardRulesError as exc:
        return {"status": "incomplete", "reason": f"what the board already demands is not known, so a fab rule could lower it: {exc}"}
    _pro, dru_path = find_rule_files(pcb)
    before = dru_path.read_bytes().decode("utf-8") if dru_path else None
    try:
        after = with_block(before, render_block(written, _header(profile, rules), dru.newline_of(before)) if written else "")
    except ValueError as exc:
        return {"status": "refused", "reason": str(exc)}
    return {
        "manufacturer": profile.display_name,
        "config_id": rules.config_id,
        **({"copper_weight_basis": basis} if basis else {}),
        "rules_file": str(pcb.with_suffix(dru.DRU_SUFFIX)),
        "rules_file_exists": before is not None,
        "rules": written,
        "not_written": kept + unverified,
        "before": before,
        "after": after,
    }


@checkpoint.reads_before_issue
def propose_fab_rules(
    pcb_path: str | Path,
    manufacturer: str,
    *,
    layer_count: int | None = None,
    copper_weight_oz: float | None = None,
    config_id: str | None = None,
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: the fab rules that would be written and every one left out with its reason."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "error", "reason": f"no board at {src}"}
    # Issue 480: without the project file the floor the board already demands is unknown, so a rule could lower it.
    if refused := rule_files.refusal(src, "writing fab rules"):
        return refused
    plan = _plan(src, manufacturer, layer_count, copper_weight_oz, config_id)
    if "status" in plan:
        return plan
    common = {k: plan[k] for k in ("manufacturer", "config_id", "copper_weight_basis", "rules_file", "rules_file_exists", "rules",
                                  "not_written") if k in plan}
    if plan["after"] == (plan["before"] if plan["before"] is not None else "(version 1)\n"):
        return {"status": "nothing_to_do", **common, "revision_token": None}
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(src, "_fab_rules")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the result")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "after": plan["after"], "expected": _expected_rows(plan["rules"])})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        **common,
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Call confirm_fab_rules with this revision_token to apply.",
    }


def _verify(src: Path, state: dict, expected: list[dict], drc: Any) -> dict:
    pcb = state["pcb"]
    name = pcb.with_suffix(dru.DRU_SUFFIX).name
    try:
        written = pcb.with_suffix(dru.DRU_SUFFIX).read_bytes().decode("utf-8")
        found = _managed_rows(written)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise checkpoint.NotVerified(
            f"CRITICAL: the written {name} cannot be read back: {exc}",
            [checkpoint.mismatch(name, "rules file", "readable, one managed block", str(exc))],
        ) from exc
    if found != expected:
        raise checkpoint.NotVerified(
            f"CRITICAL: the reloaded {name} does not carry the requested fab rules",
            [checkpoint.mismatch(name, "managed fab rules", expected, found)],
        )
    original = state["before"] if state["before"] is not None else "(version 1)\n"
    if outside_block(written) != outside_block(original):
        raise checkpoint.NotVerified(
            f"CRITICAL: the text of {name} outside the managed block changed",
            [checkpoint.mismatch(name, "hand-written rules", "unchanged", "differs after reload")],
        )
    _rules, _version, problems = dru.parse(written)
    probe = dru.load_probe(pcb, written, drc or kicad_cli.run_drc, max_bytes=gate._MAX_COPY_BYTES)
    if probe["loaded"] is False or (probe["loaded"] is None and problems):
        raise checkpoint.NotVerified(
            f"CRITICAL: KiCad would not load the written {name}: {probe['reason']}",
            [checkpoint.mismatch(name, "KiCad loads the rules file", True, probe["reason"])]
            + [checkpoint.mismatch(name, "rules file", "loadable by KiCad", p) for p in problems],
        )
    return {"rules_file_loaded_by_kicad": probe["loaded"], "rules_file_probe": probe["reason"], "readback": found}


def _no_check(_temporary: Path) -> None:
    """The write layer requires a ``verify``; the real self-check (``_verify``: reload, compare,
    then KiCad itself) runs in the checkpoint's verify step before anything is replaced."""


def confirm_fab_rules(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict:
    """Apply a proposal onto a NEW project revision, verified (reload + KiCad load probe) before
    it is moved into place. ``drc`` replaces the kicad-cli boundary (tests only)."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "writing fab rules"):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the result")
    if problem:
        return {"status": "error", "reason": problem}
    _pro, dru_path = find_rule_files(src)
    before = dru_path.read_bytes().decode("utf-8") if dru_path else None

    def write(tmp: Path) -> dict:
        pcb = checkpoint.copy_project(src, tmp, max_bytes=gate._MAX_COPY_BYTES)
        write_layer.save_bytes(entry["after"].encode("utf-8"), pcb.with_suffix(dru.DRU_SUFFIX), verify=_no_check)
        return {"pcb": pcb, "before": before}

    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=write,
        verify=lambda _tmp, state: _verify(src, state, entry["expected"], drc),
        success="applied",
        before_verified="writing the fab rules failed before a revision was verified",
    )
    if built["status"] != "applied":
        return built
    _PENDING.spend(revision_token)
    return {
        **built,
        "output_pcb": str(out_dir / src.name),
        "note": "the rules changed, so every earlier verdict is void: run verify_board on this revision before relying on it",
    }


def _floor(targets: list[dict], kind: str, condition: str | None) -> float | None:
    """The fab floor a rule of ``kind`` under ``condition`` must meet: the profile rule with the same
    condition, else the unconditioned one, else the smallest floor of that kind (a condition this
    module cannot relate to the profile's is held only to the lowest floor, never to a stricter one)."""
    same = [t["min_mm"] for t in targets if t["constraint"] == kind and t["condition"] == condition]
    plain = [t["min_mm"] for t in targets if t["constraint"] == kind and t["condition"] is None]
    every = [t["min_mm"] for t in targets if t["constraint"] == kind]
    return (same or plain or [min(every)] if every else [None])[0]


def _enforces(r, c) -> bool:
    """The rule sets a min at error severity (a rule's own severity replaces error)."""
    return c.min_mm is not None and r.severity in (None, "error")


def _finding(t: dict, rows: list, ours: frozenset = frozenset()) -> dict:
    """matches / differs / missing / unknown for one profile rule. KiCad uses the LAST matching rule for a
    min, so a later rule of the same constraint that is not one of ``ours`` (the managed block's rules, by
    position) can override it: a lower min with the same condition or none ``differs``; a lower min under
    another condition, or any later rule of that kind at a severity other than error, is ``unknown``. A later
    rule with no min keeps the earlier min (KiCad merges min, opt and max over rules; measured, see
    test_kicad_keeps_or_drops_the_floor) unless its severity is not error."""
    kind, cond, want = t["constraint"], t["condition"], t["min_mm"]
    out = {"rule": t["rule"], "field": t["field"], "profile_mm": want}
    own = [(r, c) for r, c in rows if c.kind == kind and r.condition == cond and c.min_mm is not None]
    after = own[-1][0].order if own else -1
    if own:
        r, c = own[-1]
        status = "matches" if abs(c.min_mm - want) < 1e-9 else "differs"
        out.update(file_rule=r.name, file_mm=c.min_mm, status=status if _enforces(r, c) else "unknown")
    else:
        out["status"] = "missing"
    for r, c in rows:
        if c.kind != kind or r.order <= after or r.order in ours or out["status"] == "differs":
            continue
        if r.severity not in (None, "error"):
            out.update(status="unknown", overridden_by=r.name)
        elif c.min_mm is not None and c.min_mm < want - 1e-9:
            out.update(status="differs" if r.condition in (None, cond) else "unknown", overridden_by=r.name, file_mm=c.min_mm)
    return out


def _ours(text: str) -> frozenset:
    """Orders (positions) of the rules inside the managed block."""
    span = _block_span(text)
    if span is None:
        return frozenset()
    first = len(dru.parse(text[: span[0]])[0])
    return frozenset(range(first, first + len(dru.parse(text[span[0]: span[1]])[0])))


def check_fab_rules(
    pcb_path: str | Path,
    manufacturer: str,
    *,
    layer_count: int | None = None,
    copper_weight_oz: float | None = None,
    config_id: str | None = None,
) -> dict:
    """Compare a board's ``.kicad_dru`` with the manufacturer profile; read-only."""
    src = Path(pcb_path)
    try:
        weight, basis = _weight(src, manufacturer, layer_count, copper_weight_oz, config_id)
        profile, rules = _profile_rules(manufacturer, layer_count, weight, config_id)
    except Exception as exc:  # noqa: BLE001 - whatever stops the reading, nothing is compared
        return {"status": "error", "reason": str(exc)}
    targets, unverified = fab_targets(profile, rules)
    said = {"copper_weight_basis": basis} if basis else {}
    _pro, dru_path = find_rule_files(src)
    if dru_path is None:
        return {"status": "incomplete", "reason": f"no rules file {src.with_suffix(dru.DRU_SUFFIX).name} beside the board",
                "not_checked": unverified, **said}
    text = dru_path.read_bytes().decode("utf-8")
    file_rules, _version, problems = dru.parse(text)
    try:
        ours = _ours(text)  # a later managed rule narrows by its own condition: its floor is checked below
    except ValueError as exc:
        ours = frozenset()
        problems = [*problems, str(exc)]
    rows = [(r, c) for r in file_rules for c in r.constraints]
    findings = [_finding(t, rows, ours) for t in targets]
    below = []
    for r, c in rows:
        floor = _floor(targets, c.kind, r.condition)
        if floor is not None and c.min_mm is not None and c.min_mm < floor - 1e-9:
            below.append({"file_rule": r.name, "constraint": c.kind, "condition": r.condition, "file_mm": c.min_mm,
                          "fab_floor_mm": floor})
    ok = not problems and not below and all(f["status"] == "matches" for f in findings)
    off = drc_compare.fab_checks_off(src, [t["constraint"] for t in targets])
    return {
        **({"checks_off": off} if off else {}),
        "status": "complete" if not problems else "incomplete",
        "matches_profile": ok,
        "manufacturer": profile.display_name,
        "config_id": rules.config_id,
        **said,
        "rules_file": str(dru_path),
        "rules": findings,
        "below_fab_floor": below,
        "file_problems": problems,
        "not_checked": unverified,
        "note": "compares the rules file only; board setup and net classes: pcb_check_manufacturability. "
        "Whether KiCad loads the file: report_clearance_coverage (check_loading).",
    }
