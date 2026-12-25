"""The smallest copper-to-copper clearance KiCad's own DRC measures per net-class pair (GitHub issue 360,
research 358), independent of the project's rules file.

Method: a scratch copy of the project whose rules file is replaced by ONE clearance rule ``min T`` for the
pair plus the load sentinels of ``dru.PROBE_RULES``; ``kicad-cli pcb drc`` (no zone refill: the saved fill is
measured) reports every pair of items closer than T, with the actual distance in the description. KiCad
caps clearance violations at 499 per run (``EXTENDED_ERROR_LIMIT``, pcbnew/drc/drc_engine.cpp), and the 499
it returns are not the closest, so a capped run is repeated just above its smallest value; a minimum is
exact only from a run under the cap. Everything not proven is ``incomplete`` (P9): the cap, a failed or
timed-out run, a probe description that does not parse, sentinels that did not fire (the rules file was not
loaded), a short on the board (distance 0 is reported as a short, not as clearance) or a clearance
exclusion in the project. No probe violation means "at least T", never a minimum.

The description is localised (measured: German on this machine; neither LANG nor LC_ALL changes it, and
kicad-cli 10.0.7 has no language option), so the parser reads the English and the German format.

Cost per pair run on kicad-cli 10.0.7: about 3 s (pic_programmer), 10 s (video demo), 59 s (jetson
baseboard, 88 MB). Creepage is out of scope (it ran past 300 s on pic_programmer at 50 mm).
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, drc_limits, dru, raw_geometry, spec_check, write_layer
from boardproof.drc_compare import _as_one

RULE_NAME = "boardproof_measure"
CLEARANCE_CAP = drc_limits.list_limit("clearance")
MAX_PAIRS = 50
MAX_RUNS = 4  # per pair: the first run plus at most three re-runs below a capped run's smallest value
DETAIL_ROWS = 50
_SHARED = {"kind": None}  # the index entry of a uuid that several items have
# measured on pic_programmer: a re-run at smallest + 0.0001 mm returned nothing (KiCad keeps a DRC epsilon)
RERUN_MARGIN_MM = 0.01
_NAME = re.compile(r"^[^'\"\\\s]+$")
_ACTUAL = re.compile(
    r"\(\s*(?:rule|Regel)\s+['\"](?P<rule>[^'\"]+)['\"]\s+(?:clearance|Freiraum)\s+[0-9.,]+\s*mm;\s*"
    r"(?:actual|tats\S*chlich)\s+(?P<actual>[0-9]+(?:[.,][0-9]+)?)\s*mm\s*\)"
)


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def parse_actual(description: str, rule: str) -> float | None:
    """The actual distance (mm) of a clearance violation of ``rule``, English or German; None if not parsed."""
    match = _ACTUAL.search(description or "")
    if match is None or match["rule"] != rule:
        return None
    return float(match["actual"].replace(",", "."))


def _read_project(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _class_chains(pcb: Path, nets: list[str]) -> dict[str, tuple[str, ...]]:
    """net -> its constituent net classes in KiCad's order. The key "" is copper without a net, which KiCad matches as Default (measured)."""
    from boardproof import board_rules

    data = board_rules._read_project(pcb.with_suffix(".kicad_pro"))
    return {net: tuple(board_rules._netclass_chain(data, net)) for net in ("", *nets)}


def _covered(name: str, chains: dict[str, tuple[str, ...]]) -> tuple[list[dict], str | None]:
    """The effective classes whose nets have the class ``name``, or whose whole name it is, and why ``name`` cannot be
    measured (None when it can). KiCad's condition matches exactly these nets, whatever else the effective class holds
    (measured, issue 706), but it ignores case and reads * and ? as wildcards: a name that reaches further is refused."""
    from boardproof import board_rules

    exact = {net for net, chain in chains.items() if name in (*chain, ",".join(chain))}
    if not exact - {""}:
        known = sorted({n for net, chain in chains.items() if net for n in (*chain, ",".join(chain))})
        return [], f"net class {name!r} is not on the board; classes: {known}"
    reached = {
        net for net, chain in chains.items()
        if any(board_rules._wildcard_matches(name.lower(), n.lower()) for n in (*chain, ",".join(chain)))
    }
    if reached - exact:
        others = sorted({",".join(chains[net]) for net in reached - exact})
        return [], (f"net class {name!r} cannot be measured on its own: KiCad compares class names in a rule without case and "
                    f"reads * and ? as wildcards, so it would also match {others}")
    groups: dict[str, list[str]] = {}
    for net in sorted(exact):
        groups.setdefault(",".join(chains[net]), []).append(net)
    return [{"name": n, "nets": [x for x in nets if x], "copper_without_net": "" in nets} for n, nets in sorted(groups.items())], None


def _probe_text(a: str, b: str, t: float) -> str:
    rule = (
        f'(rule "{RULE_NAME}" (severity error) (constraint clearance (min {t:.4f}mm)) '
        f"(condition \"A.NetClass == '{a}' && B.NetClass == '{b}'\"))"
    )
    return "\n".join(("(version 1)", rule, *dru.PROBE_RULES)) + "\n"


def _item_index(pcb: Path) -> dict[str, Any]:
    """uuid (in the form of ``drc_compare._as_one``) -> layer and position from the raw tokens (hard rule 2): pads, tracks, arcs,
    vias, zones. A uuid that items share gives ``_SHARED``: KiCad's report does not say which one it means (issue 575)."""
    root = write_layer.load(pcb)
    index: dict[str, Any] = {}
    for fp in raw_geometry.read_footprints(root):
        for pad in fp.pads:
            # KiCad has a plated pad on every copper layer, whatever its layers say (raw_geometry.pad_on_layer)
            layers = ["*.Cu"] if pad.kind == "thru_hole" else list(pad.layers)
            entry = {"kind": "pad", "owner": fp.reference, "layers": layers, "position_mm": list(pad.at_mm)}
            if pad.uuid:
                index[_as_one(pad.uuid)] = entry
            # a pad stored without a uuid gets a fresh one from KiCad on load: match it by its raw centre
            index.setdefault(_at_key(pad.at_mm), []).append(entry)
    for node in root.children:
        if node.is_atom or node.name not in {"segment", "arc", "via", "zone"}:
            continue
        uuid = raw_geometry.direct_uuid(node)
        layer = raw_geometry.child(node, "layer")
        layers = raw_geometry.child(node, "layers")
        names = [str(v) for v in (layer.values if layer is not None else layers.values if layers is not None else [])]
        point = None if node.name == "zone" else node.find("start")
        if point is None and node.name == "via":
            point = node.find("at")
        position = [raw_geometry.num(point.values[0], "x"), raw_geometry.num(point.values[1], "y")] if point is not None else None
        index[_as_one(uuid)] = {"kind": node.name, "layers": names, "position_mm": position}
    return index | dict.fromkeys(drc_compare._uuids(root)[1], _SHARED)


def _item_classes(pcb: Path) -> dict[str, frozenset[str]]:
    """uuid -> every constituent net class of the item's net (board_rules._netclass_chain), from the raw
    tokens of pads, tracks, arcs, vias and zones. A pad stored without a uuid is absent: unresolved."""
    from boardproof import board_rules

    root = write_layer.load(pcb)
    data = board_rules._read_project(pcb.with_suffix(".kicad_pro"))
    table = raw_geometry.net_table(root)
    out: dict[str, frozenset[str]] = {}
    seen: set[str] = set()
    dup: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        for child in node.children:
            if child.is_atom:
                continue
            if child.name in {"pad", "segment", "arc", "via", "zone"}:
                uuid = raw_geometry.direct_uuid(child)
                if uuid:
                    (dup if uuid in seen else seen).add(uuid)
                    chain = board_rules._netclass_chain(data, raw_geometry.net_name(child, table))
                    out[uuid] = frozenset((*chain, ",".join(chain)))  # constituents plus KiCad's effective name
            else:
                stack.append(child)
    return {u: c for u, c in out.items() if u not in dup}  # a shared uuid: which item KiCad meant is unknown


def _may_be_pair(v: dict, a: str, b: str, classes: dict[str, frozenset[str]]) -> bool:
    """False only when both items resolve and they cannot be one item of class a and one of class b."""
    items = v.get("items") or []
    found = [classes.get(str(i.get("uuid", ""))) for i in items]
    if len(found) != 2 or None in found:
        return True  # unresolved: it may hide this pair's distance (P9)
    c1, c2 = found
    return (a in c1 and b in c2) or (b in c1 and a in c2)


def _at_key(point: Any) -> str:
    return f"at {float(point[0]):.4f} {float(point[1]):.4f}"


def _item(raw: dict, index: dict[str, Any]) -> dict:
    found = index.get(_as_one(str(raw.get("uuid", ""))))
    shared = found is _SHARED
    pos = raw.get("pos") or {}
    if shared:
        found = None  # KiCad's position and words are those of the last item with the uuid, so they prove nothing either
    elif found is None and "x" in pos and "y" in pos:
        at = index.get(_at_key((pos["x"], pos["y"])), [])
        found = at[0] if len(at) == 1 else None  # two raw pads at one point: nothing claimed
    layers = [n for n in found["layers"] if n.endswith(".Cu")] if found else []  # copper only: "*.Cu" stays as stored
    return {
        "uuid": raw.get("uuid"),
        "kind": found["kind"] if found else None,
        "owner": found.get("owner") if found else None,
        "layer": layers[0] if len(layers) == 1 else None,
        "layers": layers,
        "position_mm": found["position_mm"] if found else None,  # None: no raw token found, nothing claimed
        "kicad_pos": raw.get("pos"),
        "kicad_description": raw.get("description"),
        **({"uuid_shared": True} if shared else {}),
    }


def _measure(copy: Path, a: str, b: str, t: float, drc: Any, classes: dict[str, frozenset[str]]) -> dict:
    """Probe runs for one pair; the per-pair verdict without the rule and expectation fields."""
    upper: float | None = None
    for _ in range(MAX_RUNS):
        write_layer.save_bytes(_probe_text(a, b, t).encode("utf-8"), copy.with_suffix(dru.DRU_SUFFIX), verify=lambda _p: None)
        try:
            report = drc(copy, refill_zones=False, schematic_parity=False, all_track_errors=True)
        except Exception as exc:  # noqa: BLE001 - a timeout or crash is incomplete, never a pass
            return {"status": "incomplete", "reason": f"the DRC run failed: {exc}", "probe_mm": t}
        violations = report.get("violations", [])
        if not any("boardproof_probe" in json.dumps(v, ensure_ascii=False) for v in violations):
            return {"status": "incomplete", "reason": "KiCad did not load the probe rules file (its sentinel rules did not fire)", "probe_mm": t}
        if any(v.get("type") == "shorting_items" for v in violations):
            return {"status": "incomplete", "reason": "the board has a short (distance 0), which KiCad reports as a short, not as clearance", "probe_mm": t}
        rows = []
        unrelated = 0
        for v in violations:
            if v.get("type") != "clearance":
                continue
            if RULE_NAME not in str(v.get("description", "")) and not _may_be_pair(v, a, b, classes):
                unrelated += 1  # between other classes: it cannot hide a distance of this pair
                continue
            if RULE_NAME not in str(v.get("description", "")):  # only the probe rule may hold this pair apart
                return {"status": "incomplete", "reason": f"a clearance violation not of the probe rule: {v.get('description')!r}", "probe_mm": t}
            actual = parse_actual(str(v.get("description", "")), RULE_NAME)
            if actual is None:
                return {"status": "incomplete", "reason": f"could not parse the probe violation: {v.get('description')!r}", "probe_mm": t}
            rows.append((actual, v))
        rows.sort(key=lambda r: r[0])
        capped = sum(1 for v in violations if v.get("type") == "clearance") >= CLEARANCE_CAP
        if not capped:
            if not rows and upper is not None:  # a capped run saw a closer item: "at least" would be false
                return {"status": "incomplete", "reason": f"a re-run below a capped run's smallest value ({upper} mm) found nothing", "probe_mm": t, "min_mm_upper_bound": upper}
            if not rows:
                return {"status": "at_least", "at_least_mm": t, "probe_mm": t, "rows": [], "min_mm_upper_bound": upper, "unrelated_clearance_violations": unrelated}
            return {"status": "measured", "probe_mm": t, "rows": rows, "unrelated_clearance_violations": unrelated}
        if not rows or (upper is not None and rows[0][0] >= upper):
            break
        upper = rows[0][0]
        t = round(upper + RERUN_MARGIN_MM, 4)  # above KiCad's DRC epsilon, so the smallest value seen fires again
    return {
        "status": "incomplete",
        "reason": f"every run hit KiCad's cap of {CLEARANCE_CAP} clearance violations: the minimum is not known",
        "probe_mm": t,
        "min_mm_upper_bound": upper,
    }


def report_measured_clearances(
    pcb_path: str | Path,
    pairs: list[dict],
    *,
    probe_mm: float = 10.0,
    detail: bool = False,
    drc: Any = None,
) -> dict:
    from boardproof import clearance_coverage, kicad_cli

    drc = drc or kicad_cli.run_drc
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if isinstance(probe_mm, bool) or not isinstance(probe_mm, (int, float)) or not 0 < probe_mm <= 100:
        return _error("probe_mm must be a number in (0, 100]")
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= MAX_PAIRS:
        return _error(f"pairs must be a list of 1 to {MAX_PAIRS} {{a, b, expect_mm?}}")
    coverage = clearance_coverage.report_clearance_coverage(src, check_loading=True, limit=1, drc=drc)
    if coverage.get("status") == "incomplete":  # the project's own values cannot be taken as written
        return {"status": "incomplete", "reason": f"could not resolve the net classes: {coverage['reason']}"}
    if coverage.get("status") == "error":
        return _error(f"could not resolve the net classes: {coverage.get('reason')}")
    chains = _class_chains(src, [n for c in coverage["classes"] for n in c["nets"]])
    covered: dict[str, list[dict]] = {}
    for p in pairs:
        if not isinstance(p, dict) or set(p) - {"a", "b", "expect_mm"} or not {"a", "b"} <= set(p):
            return _error(f"a pair is {{a, b, expect_mm?}}: {p!r}{spec_check.hint(p, ('a', 'b', 'expect_mm'))}")
        for side in ("a", "b"):
            if not isinstance(p[side], str) or not _NAME.match(p[side]):
                return _error(f"class name {p[side]!r} cannot be used in a rule condition")
            if p[side] not in covered:
                covered[p[side]], problem = _covered(p[side], chains)
                if problem:
                    return _error(problem)
        e = p.get("expect_mm")
        if e is not None and (isinstance(e, bool) or not isinstance(e, (int, float)) or not 0 < e <= 100):
            return _error("expect_mm must be a number in (0, 100]")

    blocker = None
    try:
        design = _read_project(src.with_suffix(".kicad_pro")).get("board", {}).get("design_settings", {})
        exclusions = [x for x in design.get("drc_exclusions", []) if str(x).startswith("clearance")]
        # KiCad zeroes the error limit of an ignored code before any test runs (drc_engine.cpp RunTests),
        # so the probe rule's own (severity error) does not bring its violations back
        ignored = [c for c in ("clearance", "shorting_items") if design.get("rule_severities", {}).get(c) == "ignore"]
        if ignored:
            blocker = f"the project sets rule_severities {ignored} to ignore, so KiCad reports none of them"
        elif exclusions:
            blocker = f"the project excludes clearance markers ({len(exclusions)}), which hide probe violations"
    except Exception as exc:  # noqa: BLE001 - an unreadable project cannot rule out an ignored severity
        blocker = f"could not read the project's DRC severities: {exc}"
    try:
        index = _item_index(src)
        index_note = None
    except Exception as exc:  # noqa: BLE001 - positions are context, the distance comes from KiCad
        index, index_note = {}, f"item positions not read from the raw tokens: {exc}"
    try:
        classes = _item_classes(src)
    except Exception as exc:  # noqa: BLE001 - no class map: every non-probe clearance violation blocks (P9)
        classes, index_note = {}, "; ".join(n for n in (index_note, f"item net classes not resolved: {exc}") if n)

    scratch = Path(tempfile.mkdtemp(prefix="boardproof_measure_"))
    results = []
    try:
        copy = checkpoint.copy_project(src, scratch / "p")
        for p in pairs:
            a, b, expect = p["a"], p["b"], p.get("expect_mm")
            t = float(max(probe_mm, expect or 0))  # T >= expect: no violation then proves "not below expected"
            out = _measure(copy, a, b, t, drc, classes) if blocker is None else {"status": "incomplete", "reason": blocker, "probe_mm": t}
            rows = out.pop("rows", None) or []
            minimum = rows[0][0] if out["status"] == "measured" else None
            a_classes, b_classes = ([c["name"] for c in covered[side]] for side in (a, b))
            wanted = {tuple(sorted((x, y))) for x in a_classes for y in b_classes}
            rule_rows = [r for r in coverage["class_pairs"] if (r["a_class"], r["b_class"]) in wanted]
            below = None
            if expect is not None:
                if minimum is not None:
                    below = minimum < expect
                elif out["status"] == "at_least":
                    below = False if out["at_least_mm"] >= expect else None
            entry = {
                "a": a,
                "b": b,
                "a_classes": a_classes,
                "b_classes": b_classes,
                **out,
                "min_mm": minimum,
                "exact": out["status"] == "measured",
                "items": [_item(i, index) for i in rows[0][1].get("items", [])] if minimum is not None else [],
                "violations_below_probe": len(rows),
                "rule_mm": min((r["clearance_mm"] for r in rule_rows), default=None),
                "rule_sources": [{k: r[k] for k in ("a_class", "b_class", "clearance_mm", "source", "rule", "net_pairs")} for r in rule_rows],
                "expect_mm": expect,
                "below_expected": below,
            }
            if detail:
                entry["closest"] = [{"actual_mm": d, "items": [_item(i, index) for i in v.get("items", [])]} for d, v in rows[:DETAIL_ROWS]]
            results.append(entry)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("measured", "at_least", "incomplete")}
    notes = [n for n in (index_note,) if n]
    if coverage.get("status") != "complete":
        notes.append(f"rule_mm comes from a partial report_clearance_coverage: {coverage.get('partial_reasons')}")
    return {
        "status": "incomplete" if counts["incomplete"] else "complete",
        "summary": {"pairs": len(results), **counts, "below_expected": sum(1 for r in results if r["below_expected"])},
        "classes": covered,
        "pairs": results,
        "notes": notes,
    }
