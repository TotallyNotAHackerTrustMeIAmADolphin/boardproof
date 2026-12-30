"""Widen the track segments of chosen nets as far as their neighbours allow (propose/confirm; issue 295).

Per segment the width runs from ``target_width_mm`` down in ``step_mm`` steps to the segment's current width; the
widest step at which the segment clears every foreign copper item and hole is kept. A segment is never narrowed.
The clearance check is ``changed_copper.check_changed_copper`` (issue 382: raw-token shapes, KiCad's resolution
order of local pad clearance overrides, custom rules in file order, then the net class), run on a scratch copy
with the candidate widths until it is clean for every widened segment. A neighbour of the same net class gets the
net-class clearance, which is stricter than KiCad (KiCad checks a same-class pair only through a custom rule).

Fail closed (P9): a segment that already violates, a pair a custom clearance rule may change (``rule_dependent``),
and a ``.kicad_dru`` rule that may limit the track's width or measure other distances (``track_width`` that may
match the net, any of ``dru.PHYSICAL_KINDS`` (``physical_clearance``, ``mechanical_clearance`` and their hole forms), ``edge_clearance`` or ``diff_pair_gap``
rule) leave the segment at its width, reported as ``not_checked`` with the reason. A locked segment or a group
member stays as it is. Stored zone fills count as copper (no refill), so a track next to a fill is widened only as
far as the stored fill allows.

Self-check before the move into place (confirm): the copy is reloaded and compared with the source node by node
(``track_edit``'s reload comparison: only the planned width tokens changed, each to its planned value);
``check_changed_copper`` on the widened uuids is clean; and ``kicad-cli pcb drc`` on the copy shows no
error-level violation (type and items) the source's DRC did not have. Otherwise ``write_not_verified``.

Test seam ``drc`` is a keyword of the Python functions only; the tool layer must not expose it.
"""

from __future__ import annotations

import fnmatch
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import board_rules, changed_copper, checkpoint, drc_compare, dru, kicad_cli, rule_files, testpoint_rule, track_edit, write_layer
from boardproof.placement_anchor import is_locked
from boardproof.raw_geometry import RawGeometryError, net_name, net_table

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_track_widening"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_tracks_widened"
_MAX_ROUNDS = 60
_NM = 1_000_000
# rule types whose limit the clearance check does not measure: a segment such a rule may reach is not widened
# (clearance and hole_clearance rules are resolved by check_changed_copper itself; a pair a rule may change comes
# back as rule_dependent)
_TWO_ITEM_UNSURE = (*dru.PHYSICAL_KINDS, "edge_clearance", "diff_pair_gap", "creepage",
                    "silk_clearance")

NOTE = ("This is not a routing or done claim: only a verify_board PASS on the new revision may be reported as "
        "routed or done.")


def _nm(value: float) -> int:
    return round(float(value) * _NM)


def _width(node: Any) -> int:
    child = node.find("width")
    if child is None or not child.values:
        raise RawGeometryError(f"segment {track_edit.uuid(node)} has no (width ...)")
    return _nm(child.values[0])


def _set_widths(pcb: Path, widths: dict[str, int]) -> None:
    root = write_layer.load(pcb)
    for node in root.children:
        if not node.is_atom and node.name == "segment" and track_edit.uuid(node) in widths:
            write_layer.set_number(node.find("width"), 0, widths[track_edit.uuid(node)] / _NM)
    write_layer.save(root, pcb)


def _rule_blocks(src: Path) -> tuple[list[Any], dict]:
    """The custom rules that may limit a widening, and the project data; raises _Refused when unreadable."""
    data, why = rule_files.load_clearances(src.with_suffix(".kicad_pro"))
    if data is None:
        raise _Refused(why)
    text, problem = board_rules._rules_text(src)
    if problem:
        raise _Refused(f"the .kicad_dru cannot be read: {problem}")
    if text is None:
        return [], data
    rules, _version, problems = dru.parse(text)
    if problems:
        raise _Refused(f"the .kicad_dru is not readable as KiCad loads it: {problems}")
    return [r for r in rules if any(c.kind in ("track_width", *_TWO_ITEM_UNSURE) for c in r.constraints) and not testpoint_rule.is_own(r)], data  # that one holds pads only


def _unsure_rules(rules: list[Any], data: dict, net: str) -> list[str]:
    ctx = dru.NetCtx(net, tuple(board_rules._netclass_chain(data, net)))
    found = []
    for rule in rules:
        kinds = {c.kind for c in rule.constraints}
        if kinds & set(_TWO_ITEM_UNSURE) or rule.layer or dru.matches(rule.condition, ctx, ctx) is not False:
            found.append(rule.name)
    return found


class _Refused(Exception):
    pass


def _check(pcb: Path, uuids: list[str]) -> dict:
    found = changed_copper.check_changed_copper(pcb, uuids=uuids)
    if found.get("status") != "complete" or found.get("truncated"):
        raise _Refused(f"the copper check is not complete: {found.get('reason') or found.get('incomplete_reasons') or 'truncated'}")
    return found


def _plan(src: Path, nets: list[str], target: int, step: int, work_parent: Path, drc: Any = None) -> dict:
    run = drc or kicad_cli.run_drc
    base = _planning(lambda: _errors(run, src))
    flagged = _planning(lambda: _named([v["reported"] for v in base["violations"]]))
    root = write_layer.load(src)
    table = net_table(root)
    members = track_edit._members(root)
    shared = drc_compare._uuids(root)[1]
    rules, data = _rule_blocks(src)
    chosen: dict[str, dict] = {}
    kept: list[dict] = []
    for node in root.children:
        if node.is_atom or node.name != "segment":
            continue
        net = net_name(node, table)
        if not any(fnmatch.fnmatchcase(net, p) for p in nets):
            continue
        uid = track_edit.uuid(node)
        row = {"uuid": uid, "net": net, "layer": track_edit.layer(node), "start": list(track_edit.xy(node, "start")),
               "end": list(track_edit.xy(node, "end")), "width_mm": _width(node) / _NM}
        if is_locked(node) or uid in members:
            kept.append({**row, "reason": "locked" if is_locked(node) else "group member"})
        elif shared.intersection(changed_copper._ids(node)):  # widths are set and proven by uuid (issue 575)
            kept.append({**row, "reason": "shares its uuid with another item"})
        elif _width(node) >= target:
            kept.append({**row, "reason": "already at least the target width"})
        elif uid in flagged:  # an existing error can grow under the same key: never widened
            kept.append({**row, "reason": "existing_drc_violation"})
        elif unsure := _unsure_rules(rules, data, net):
            kept.append({**row, "reason": "not_checked", "rules": unsure})
        else:
            chosen[uid] = {**row, "current": _width(node)}
    if not chosen and not kept:
        raise _Refused(f"no track segment belongs to a net matching {nets}")
    if not chosen:
        return {"widen": [], "kept": kept}
    work = Path(tempfile.mkdtemp(prefix=".widen-", dir=work_parent if work_parent.is_dir() else None))
    try:
        copy = checkpoint.copy_project(src, work / "p", skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
        before = _check(copy, list(chosen))
        for row in before["violations"] + before["rule_dependent"]:
            uid = row["changed"]["uuid"]
            if uid in chosen:
                kept.append({**_public(chosen.pop(uid)), "reason": "already violates a clearance at its width"
                             if row in before["violations"] else "not_checked",
                             **({} if row in before["violations"] else {"rules": _rule_names(row)})})
        width = {u: target for u in chosen}
        for _ in range(_MAX_ROUNDS):
            active = [u for u in chosen if width[u] > chosen[u]["current"]]
            if not active:
                break
            _set_widths(copy, width)
            found = _check(copy, active)
            if not found["violations"] and not found["rule_dependent"]:
                break
            for row in found["rule_dependent"]:
                uid = row["changed"]["uuid"]
                if uid in chosen and width[uid] > chosen[uid]["current"]:
                    width[uid] = chosen[uid]["current"]
                    chosen[uid]["not_checked"] = _rule_names(row)
            tried = dict(width)  # every row of this round was measured at these widths
            for row in found["violations"]:
                uid = row["changed"]["uuid"]
                if uid not in chosen or width[uid] <= chosen[uid]["current"]:
                    continue
                # rows round distances to 0.1 um: the cap is a little optimistic and the recheck steps down further
                cap = tried[uid] - 2 * _nm(row["required_mm"] - row["distance_mm"]) + 200
                limit = min(cap, tried[uid] - step)  # at least one step down; the recheck decides
                width[uid] = min(width[uid], max(target - step * -(-(target - limit) // step), chosen[uid]["current"]))
        else:
            raise _Refused(f"the widths did not settle in {_MAX_ROUNDS} rounds")
        for _ in range(_MAX_ROUNDS):  # KiCad's own DRC on the copy: a widened segment in a new error steps down
            widened = {u for u in chosen if width[u] > chosen[u]["current"]}
            if not widened:
                break
            _set_widths(copy, width)
            new = _planning(lambda: drc_compare.new_findings(base, _errors(run, copy), copy.name))
            if not new:
                break
            hit = _named(new) & widened
            if not hit:
                raise _Refused(f"the widening adds DRC errors that name no widened segment: {[(v['type'], sorted(map(str, _named([v])))) for v in new[:5]]}")
            for uid in hit:
                width[uid] = max(width[uid] - step, chosen[uid]["current"])
        else:
            raise _Refused(f"the widths did not settle under kicad-cli DRC in {_MAX_ROUNDS} rounds")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    widen = []
    for uid, row in chosen.items():
        if width[uid] > row["current"]:
            widen.append({**_public(row), "to_width_mm": width[uid] / _NM})
        elif "not_checked" in row:
            kept.append({**_public(row), "reason": "not_checked", "rules": row["not_checked"]})
        else:
            kept.append({**_public(row), "reason": "no room: the first step above the current width does not clear"})
    return {"widen": widen, "kept": sorted(kept, key=lambda r: (r["net"], r["uuid"]))}


def _public(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in ("current", "not_checked")}


def _rule_names(row: dict) -> list[str]:
    return sorted({c["source"] for c in row.get("candidates") or [] if c["source"].startswith("custom rule")}) or [row.get("reason") or "unknown"]


@drc_compare.names_checks_off()
@checkpoint.reads_before_issue
def propose_track_widening(pcb_path: str | Path, nets: list[str], target_width_mm: float, step_mm: float = 0.05,
                           output_dir: str | Path | None = None, *, drc: Any = None) -> dict:
    """Dry run: the width each track segment of ``nets`` (names or fnmatch patterns) would get. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if not isinstance(nets, list) or not nets or not all(isinstance(n, str) and n for n in nets):
        return {"status": "refused", "revision_token": None, "reason": "give a non-empty list of net names or patterns"}
    try:
        target, step = _nm(target_width_mm), _nm(step_mm)
    except (TypeError, ValueError):
        return {"status": "refused", "revision_token": None, "reason": "target_width_mm and step_mm must be numbers"}
    if target <= 0 or step <= 0:
        return {"status": "refused", "revision_token": None, "reason": "target_width_mm and step_mm must be above 0"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track widening")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, nets, target, step, out_dir.parent, drc)
    except _Refused as exc:
        return {"status": "refused", "revision_token": None, "reason": f"{exc}; no design file was written"}
    except RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    shown = {"widened": plan["widen"], "kept": plan["kept"], "gate": "not_a_gate", "note": NOTE}
    if not plan["widen"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no segment can be widened", **shown}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "widen": {r["uuid"]: r["to_width_mm"] for r in plan["widen"]}})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), **shown,
            "note": "creates a new board revision; the original is untouched. Call confirm_track_widening to apply. " + NOTE}


def _errors(run: Any, pcb: Path) -> dict:
    """The error-level findings by their items' uuids, for ``drc_compare.new_findings``: the words hold a figure a widening changes."""
    return drc_compare.judged_run(run(pcb), pcb, write_layer.load(pcb), by_uuid=True)


def _planning(check: Callable[[], Any]) -> Any:
    try:
        return check()
    except Exception as exc:  # noqa: BLE001 - no DRC is no proof
        raise _Refused(f"kicad-cli DRC could not be read: {exc}") from exc


def _named(findings: list[dict]) -> set[str]:
    return {i.get("uuid") for v in findings for i in v["items"]}


def _write(src: Path, widen: dict[str, float], tmp: Path) -> dict:
    tmp_pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    source = [(n.name if not n.is_atom else None, track_edit.uuid(n) if not n.is_atom else "", n) for n in write_layer.load(tmp_pcb).children]
    _set_widths(tmp_pcb, {u: _nm(w) for u, w in widen.items()})
    return {"pcb": tmp_pcb, "source": source, "plan": {"remove": [], "moves": [[u, "width", [w]] for u, w in widen.items()]}}


def _verify(src: Path, drc: Any, tmp: Path, state: dict) -> dict:
    track_edit._verify(tmp, state)  # only the planned width tokens changed, each to its value
    pcb: Path = state["pcb"]
    uuids = [u for u, _t, _w in state["plan"]["moves"]]
    found = changed_copper.check_changed_copper(pcb, uuids=uuids)
    if found.get("status") != "complete" or found.get("violations") or found.get("rule_dependent") or found.get("truncated"):
        raise checkpoint.NotVerified("the copper check of the widened segments is not clean",
                                     [checkpoint.mismatch(pcb.name, "check_changed_copper", "clean", found.get("summary") or found.get("reason"))])
    try:
        run = drc or kicad_cli.run_drc
        before = _errors(run, src)
        new = drc_compare.new_findings(before, _errors(run, pcb), pcb.name)
        flagged = _named([v["reported"] for v in before["violations"]])
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001 - no DRC is no proof
        raise checkpoint.NotVerified(f"kicad-cli DRC could not run: {exc}", [checkpoint.mismatch(pcb.name, "kicad-cli DRC", "a report", str(exc))]) from exc
    stale = set(uuids) & flagged
    if stale:  # an existing error can grow under the same key: such a segment is never widened
        raise checkpoint.NotVerified("a planned segment is named in an error of the source DRC",
                                     [checkpoint.mismatch(pcb.name, u, "in no source DRC error", "named") for u in sorted(stale)])
    if new:
        raise checkpoint.NotVerified(f"the widened revision has {drc_compare.new_finding_reason(new, 'error-level DRC violations the source has not')}",
                                     drc_compare.new_finding_mismatches(new, pcb.name))
    return {"segments_widened": len(uuids), "gate": "not_a_gate"}


@drc_compare.names_checks_off()
def confirm_track_widening(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict:
    """Apply a propose_track_widening proposal onto a new revision, verified before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track widening")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry["widen"], tmp),
        verify=lambda tmp, state: _verify(src, drc, tmp, state), success="widened",
        before_verified="track widening failed before a revision was verified", note=_KEPT)
    if built["status"] == "widened":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = NOTE
    built["gate"] = "not_a_gate"
    return built
