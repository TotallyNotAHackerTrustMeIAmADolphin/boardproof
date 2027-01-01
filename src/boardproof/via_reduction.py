"""Via reduction on a named set of nets with KRT (propose/confirm; issue 414, research 410).

Per net, in the order given, on a scratch copy of the board as improved so far:

1. Skip a net that is not on the board, owns a zone (KRT's ``--force-reroute`` skips plane nets),
   has no via, has locked copper or has copper that is a group member.
2. Lock every other net's unlocked top-level track, arc and via through the write layer
   (``(locked yes)``, the form KRT's parser reads), then run KRT with ``--nets <net> --force-reroute
   --via-cost <n>`` and ``KICAD_RIP_PREEXISTING=0``, ``KICAD_FINALIZE_RIP=0`` pinned
   (``kicad_routing_tools.run_via_reduction``).
3. Every other net's copper in the router output must equal the locked input token for token
   (compact serialisation of each node, as a sorted list): any change refuses the whole proposal.
4. The candidate is the board so far with only this net's copper replaced by the router's (the
   locks never reach it). It is kept only if this net's via count dropped, ``find_copper_shorts``
   on the candidate is ``none_found`` and ``verify_board`` on it is complete and no worse than on
   the board so far (no new unconnected item, ``net_groups``, no violation absent before by type, items and
   positions, no new net difference).
   A router run that reports a size below the requested one is rejected.

Confirm replaces the kept nets' copper on a fresh copy of the source with the proposed nodes,
reloads it and checks that exactly those nets' copper changed (self-check, ``write_not_verified``).
Test seams ``router`` and ``drc`` are keywords of the Python functions only; the tool layer must not
expose them. Nothing here claims routed or done: only a verify_board PASS does.
"""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, copper_edge, copper_shorts, drc_compare, net_groups, rule_files, write_layer
from boardproof import verify_board as gate
from boardproof.placement_anchor import is_locked
from boardproof.raw_geometry import RawGeometryError, net_name, net_table
from boardproof.routers import kicad_routing_tools as krt

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_via_reduction"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_COPPER = ("segment", "arc", "via")
DEFAULT_VIA_COST = 300  # 4x KRT's default 75 (a via costs 30 mm of track); coordinator decision 2026-12-08
MAX_NETS = 50
DEFAULT_TIMEOUT_S = 300

VIA_REDUCTION_SENTENCE = (
    "Per net, in the order given, KRT force-reroutes only that net with a raised via cost on a scratch copy where every "
    "other net's tracks and vias are locked, with KICAD_RIP_PREEXISTING and KICAD_FINALIZE_RIP pinned off. Every other "
    "net's copper in the router output must be unchanged token for token, or the whole proposal is refused. A net's "
    "new copper is kept only if its via count dropped, find_copper_shorts on the result is none_found, and verify_board "
    "on it is complete with no new unconnected item (one that closes does not make up for it), no violation that was not there before (same type, items "
    "and positions; a violation that only moved counts as new) and no new net difference; a run delivering a "
    "size below the requested one is rejected. Kept nets accumulate, so later nets see the improved board. Skipped: "
    "nets not on the board, zone-owning nets, nets without a via, nets with locked or grouped copper, and nets whose "
    "copper a copper drawing, text or footprint zone touches or may touch."
)


class _Blocked(Exception):
    pass


def _uuid(node: Any) -> str:
    child = node.find("uuid")
    return str(child.values[0]) if child is not None and child.values else ""


def _copper(root: Any) -> list[Any]:
    return [n for n in root.children if not n.is_atom and n.name in _COPPER]


def _texts(nodes: list[Any]) -> list[str]:
    return sorted(write_layer.serialise(n, compact=True) for n in nodes)


def _others(root: Any, table: dict, net: str | set[str]) -> list[str]:
    nets = {net} if isinstance(net, str) else net
    return _texts([n for n in _copper(root) if net_name(n, table) not in nets])


def _members(root: Any) -> set[str]:
    found: set[str] = set()
    stack = list(root.children)
    while stack:
        node = stack.pop()
        if not node.is_atom:
            if node.name == "members":
                found.update(str(v) for v in node.values)
            stack.extend(node.children)
    return found


def _lock_others(pcb: Path, net: str) -> int:
    """Add ``(locked yes)`` to every unlocked top-level track, arc and via not on ``net`` (write layer)."""
    root = write_layer.load(pcb)
    table = net_table(root)
    count = 0
    for node in _copper(root):
        if net_name(node, table) == net or is_locked(node):
            continue
        anchor = node.find("net" if node.name == "via" else "layer")
        index = node.children.index(anchor) if anchor is not None else len(node.children)
        node.children.insert(index, SExp.list("locked", write_layer.symbol("yes")))
        count += 1
    write_layer.save(root, pcb)
    return count


def _replace_net_copper(pcb: Path, nodes_by_net: dict[str, list[Any]]) -> None:
    """On ``pcb``: drop every top-level track, arc and via of the given nets and append copies of the given nodes."""
    root = write_layer.load(pcb)
    table = net_table(root)
    root.children[:] = [c for c in root.children if c.is_atom or c.name not in _COPPER or net_name(c, table) not in nodes_by_net]
    for nodes in nodes_by_net.values():
        for node in nodes:
            root.append(copy.deepcopy(node))
    write_layer.save(root, pcb)


def _vias(root: Any, table: dict, net: str) -> int:
    return sum(1 for n in _copper(root) if n.name == "via" and net_name(n, table) == net)


def _worse(before: dict, after: dict) -> list[str]:
    """Why ``after`` is worse than ``before`` (verify_board results), empty when it is not."""
    if after.get("incomplete_reasons"):
        return ["verify_board is incomplete: " + "; ".join(after["incomplete_reasons"])]
    old_net = Counter(e.get("net") for e in before.get("unconnected", []))
    new_net = Counter(e.get("net") for e in after.get("unconnected", []))
    reasons = [f"unconnected items on net {k}: {old_net[k]} -> {v}" for k, v in sorted(new_net.items(), key=str) if v > old_net[k]]
    # A violation is identified by type, items and positions (verify_board's own signature), not counted per type:
    # one that moved or is new is worse even when another of its type vanished.
    old_v = Counter(gate._signature(v) for v in before.get("violations", []))
    for sig, n in sorted(Counter(gate._signature(v) for v in after.get("violations", [])).items(), key=str):
        if n > old_v[sig]:
            reasons.append(f"new violation {sig[0]} at {[item for item in sig[1]]}")
    old_d = Counter(json.dumps(d, sort_keys=True) for d in before.get("net_differences", []))
    for key, n in sorted(Counter(json.dumps(d, sort_keys=True) for d in after.get("net_differences", [])).items()):
        if n > old_d[key]:
            reasons.append(f"new net difference {key}")
    return reasons


def _opened(before: tuple[dict, Path, Any], after: tuple[dict, Path, Any]) -> list[str]:
    """The open links that are new although no net has more of them (issue 610); each side is ``(verify_board result, path, parsed board)``."""
    try:
        return [f"net {o['net']}: {o['text']}" for o in net_groups.opened(*(net_groups.graded_links(*side) for side in (before, after)))]
    except (checkpoint.NotVerified, RawGeometryError) as exc:
        return [f"the open links cannot be compared: {exc}"]


def _grade(pcb: Path, grade_args: dict) -> dict:
    return gate.verify_board(pcb, **grade_args)


def _check_nets(nets: Any) -> str | None:
    if not isinstance(nets, list) or not nets or not all(isinstance(n, str) and n.strip() for n in nets):
        return "nets must be a non-empty list of exact net names"
    if len(nets) > MAX_NETS:
        return f"at most {MAX_NETS} nets per call, got {len(nets)}"
    if len(set(nets)) != len(nets):
        return "nets lists a name twice"
    bad = [n for n in nets if n.startswith("-") or any(c in n for c in "*?[]")]
    if bad:
        return f"net names must be exact (no pattern character, no leading '-'): {bad}"
    return None


def _plan(src: Path, nets: list[str], via_cost: int, grade_args: dict, router: Any, timeout: int, work: Path) -> dict:
    current = checkpoint.copy_project(src, work / "base", skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    floors = krt.board_floor_overrides(current)["floors"]
    overrides = krt.write_fab_overrides(floors, work / "board_floor_overrides.txt") if floors else None
    class_flags = krt.net_clearance_flags(current, work / "net_clearances.json")
    baseline = _grade(current, grade_args)
    if baseline.get("incomplete_reasons"):
        raise _Blocked("verify_board on the board is incomplete, so no result can be compared with it: "
                       + "; ".join(baseline["incomplete_reasons"]))
    results: list[dict] = []
    kept: dict[str, list[Any]] = {}
    for index, net in enumerate(nets):
        root = write_layer.load(current)
        table = net_table(root)
        names = set(table.values())
        zone_nets = {net_name(z, table) for z in root.children if not z.is_atom and z.name == "zone" and z.find("net") is not None}
        mine = [n for n in _copper(root) if net_name(n, table) == net]
        before = _vias(root, table, net)
        entry: dict[str, Any] = {"net": net, "vias_before": before}
        skip = None
        contacts = copper_edge.DrawingContacts(root)
        if net not in names:
            skip = "the net is not on the board"
        elif net in zone_nets:
            skip = "the net owns a zone (KRT's --force-reroute skips plane nets)"
        elif before == 0:
            skip = "the net has no via"
        elif any(is_locked(n) for n in mine):
            skip = "the net has locked copper"
        elif {_uuid(n) for n in mine} & _members(root):
            skip = "the net has copper that is a group member"
        elif why := next((w for n in mine if (w := contacts.node(n))), None):
            skip = f"the net's copper may not be replaced: {why}"
        if skip:
            results.append({**entry, "status": "skipped", "reason": skip})
            continue
        trial = checkpoint.copy_project(current, work / f"n{index}" / "in", max_bytes=_MAX_COPY_BYTES)
        _lock_others(trial, net)
        locked_root = write_layer.load(trial)
        expected = _others(locked_root, net_table(locked_root), net)
        routed = work / f"n{index}" / "out" / src.name
        try:
            run = (router or krt.run_via_reduction)(trial, routed, net=net, via_cost=via_cost, fab_overrides=overrides,
                                                     clearance_mm=floors.get("clearance"), timeout=timeout,
                                                     advanced_flags=class_flags)
        except (krt.KicadRoutingToolsError, OSError, ValueError) as exc:
            results.append({**entry, "status": "rejected", "reason": f"the router run failed: {exc}"})
            continue
        if not routed.is_file():
            results.append({**entry, "status": "rejected", "reason": "the router wrote no board"})
            continue
        out_root = write_layer.load(routed)
        out_table = net_table(out_root)
        if _others(out_root, out_table, net) != expected:
            raise _Blocked(f"the router changed copper of other nets while rerouting {net}: refused, nothing is proposed")
        if run.get("strict_sizes_violated"):
            results.append({**entry, "status": "rejected", "reason": "the router delivered a size below the requested one"})
            continue
        if out_table != table:
            results.append({**entry, "status": "rejected", "reason": "the router output has another net table"})
            continue
        new = [n for n in _copper(out_root) if net_name(n, out_table) == net]
        candidate = checkpoint.copy_project(current, work / f"n{index}" / "cand", max_bytes=_MAX_COPY_BYTES)
        _replace_net_copper(candidate, {net: new})
        cand_root = write_layer.load(candidate)
        after = _vias(cand_root, net_table(cand_root), net)
        entry["vias_after"] = after
        try:
            entry["narrower_than_required"] = krt.narrower_than_required(current, candidate)
        except krt.KicadRoutingToolsError as exc:
            results.append({**entry, "status": "rejected", "reason": str(exc)})
            continue
        reason = None
        if after >= before:
            reason = f"the via count did not drop ({before} -> {after})"
        else:
            shorts = copper_shorts.find_copper_shorts(candidate)
            if shorts["status"] != "none_found":
                reason = f"find_copper_shorts on the result is {shorts['status']}, not none_found"
            else:
                graded = _grade(candidate, grade_args)
                worse = _worse(baseline, graded) or _opened((baseline, current, root), (graded, candidate, cand_root))
                if worse:
                    reason = "verify_board got worse: " + "; ".join(worse)
                else:
                    baseline = graded
        if reason:
            results.append({**entry, "status": "rejected", "reason": reason})
            continue
        kept[net] = new
        current = candidate
        results.append({**entry, "status": "kept"})
    return {"results": results, "kept": kept, "baseline_verdict": baseline.get("verdict")}


@drc_compare.names_checks_off(links=True, shorts=False)
@checkpoint.reads_before_issue
def propose_via_reduction(
    pcb_path: str | Path,
    nets: list[str],
    *,
    parity: str,
    parity_reason: str | None = None,
    baseline: dict | None = None,
    via_cost: int = DEFAULT_VIA_COST,
    output_dir: str | Path | None = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    router: Any = None,
    drc: Any = None,
) -> dict:
    """Dry run: per net, vias before and after and kept, rejected or skipped with the reason. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if refused := rule_files.refusal(src, "the via reduction (the router takes the net classes from the project file)"):
        return refused
    problem = _check_nets(nets)
    if problem is None and (isinstance(via_cost, bool) or not isinstance(via_cost, int) or not 1 <= via_cost <= 100000):
        problem = f"via_cost must be an integer in [1, 100000], got {via_cost!r}"
    if problem:
        return {"status": "error", "reason": problem}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_vias_reduced")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the via reduction")
    if problem:
        return {"status": "error", "reason": problem}
    if router is None:
        availability = krt.check_availability()
        if availability.get("status") != "complete":
            return {"status": "incomplete", "reason": f"KiCadRoutingTools is not usable: {availability.get('reason')}"}
    grade_args = {"parity": parity, "parity_reason": parity_reason, "baseline": baseline, "drc": drc}
    work = Path(tempfile.mkdtemp(prefix=".via-reduction-", dir=out_dir.parent if out_dir.parent.is_dir() else None))
    try:
        plan = _plan(src, nets, via_cost, grade_args, router, timeout_s, work)
    except (_Blocked, RawGeometryError) as exc:
        return {"status": "blocked", "revision_token": None, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the via reduction: {exc}"}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    results = plan["results"]
    kept = [r for r in results if r["status"] == "kept"]
    base = {
        "nets": results,
        "vias_removed": sum(r["vias_before"] - r["vias_after"] for r in kept),
        "via_cost": via_cost,
        "board_verdict_before": plan["baseline_verdict"],
    }
    if not kept:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no net got fewer vias under every check", **base}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "kept": plan["kept"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new board revision; the original is untouched. Call confirm_via_reduction to apply. "
                "This is not a routing or done claim: only a verify_board PASS is.",
        **base,
    }


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    out_name = Path(entry["out_dir"]).name
    pcb = checkpoint.copy_project(src, tmp, outputs=(out_name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    root = write_layer.load(pcb)
    expected_others = _others(root, net_table(root), set(entry["kept"]))
    rest = [write_layer.serialise(n, compact=True) for n in root.children if n.is_atom or n.name not in _COPPER]
    _replace_net_copper(pcb, entry["kept"])
    return {"pcb": pcb, "others": expected_others, "rest": rest, "kept": entry["kept"]}


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    try:
        fresh = write_layer.load(pcb)
        table = net_table(fresh)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}",
                                     [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))]) from exc
    mismatches = []
    if _others(fresh, table, set(state["kept"])) != state["others"]:
        mismatches.append(checkpoint.mismatch(pcb.name, "copper of other nets", "unchanged", "changed"))
    if [write_layer.serialise(n, compact=True) for n in fresh.children if n.is_atom or n.name not in _COPPER] != state["rest"]:
        mismatches.append(checkpoint.mismatch(pcb.name, "non-copper nodes", "unchanged", "changed"))
    for net, nodes in state["kept"].items():
        if _texts([n for n in _copper(fresh) if net_name(n, table) == net]) != _texts(nodes):
            mismatches.append(checkpoint.mismatch(pcb.name, f"copper of {net}", "the proposed copper", "other copper"))
    if mismatches:
        raise checkpoint.NotVerified("CRITICAL: the reloaded revision is not the proposed change", mismatches)
    return {"nets_changed": sorted(state["kept"])}


@drc_compare.names_checks_off(links=True, shorts=False)
def confirm_via_reduction(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new revision, reload it and verify before it is moved into place."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "the via reduction"):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the via reduction")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=_verify, success="reduced",
        before_verified="via reduction failed before a revision was verified", note=_KEPT,
    )
    if built["status"] == "reduced":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk: only the listed nets' tracks and vias changed, as proposed"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
