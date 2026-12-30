"""Set the width of named tracks, wider or narrower (propose; ``track_edit.confirm_track_edit`` applies; issue 668).

One dry run on a list of edits. An edit names its tracks and track arcs by uuid, or by a net, a layer and a window with the
expected count (``track_edit.window_hits``). The whole list is refused on one bad edit. Unlike ``track_widening``, which looks for
the widest width that fits, this sets the width it is told or refuses.

No track goes below the board's ``min_track_width`` or any ``track_width`` rule of the ``.kicad_dru`` that holds for it (KiCad lets a
later rule lower an earlier minimum; this does not). A rule that only may hold and that the new width would break leaves the minimum
unresolved: ``incomplete`` (P9). The net's class ``track_width`` is KiCad's preferred width, which its DRC does not check: a width below it is refused too, unless
the edit says ``below_class_width``, which lifts nothing else.

KiCad proves the rest on two scratch copies, without and with the edit: it refills the zones of both, so a pour of another net
gives way to a wider track, and its DRC runs on both. A new error refuses the call. A filled area that falls into pieces or goes is named
(``cut_fills``): KiCad drops a piece without a connection and no DRC finding says so, so the pieces are read from one more fill of the edited copy
with island removal off. ``cut_off`` lists the open links the edit makes, ``necks`` the paths that got narrower.

Test seam ``fill`` is a keyword of the Python function only; the tool layer must not expose it.
"""

from __future__ import annotations

import fnmatch
import re
import tempfile
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from boardproof import board_rules, checkpoint, copper_width, copper_width_compare, drc_compare, dru, kicad_cli, net_groups, raw_geometry, rule_files, spec_check
from boardproof import track_edit as te, write_layer
from boardproof.placement_anchor import is_locked
from boardproof.zone_refill import _copper_zones
from boardproof.verify_board import _is_teardrop

_LIMIT_MM = 2147.0  # KiCad holds a length as 32-bit nanometres
_WINDOW = tuple(te._WINDOW_SHAPE)
_SHAPE = {
    "width_mm": spec_check.need(spec_check.positive), "uuids": spec_check.may(spec_check.texts), "below_class_width": spec_check.may(spec_check.flag),
    "net": spec_check.may(spec_check.string), "layer": spec_check.may(spec_check.text), "expected": spec_check.may(spec_check.whole),
    **{k: spec_check.may(spec_check.number) for k in ("x_min", "y_min", "x_max", "y_max")},
}
# what a track's width decides: judged at any severity, and never proven where the project ignores one of them
_COPPER_KINDS = ("clearance", "copper_edge_clearance", "hole_clearance", "shorting_items", "track_width", "tracks_crossing")
# rule constraints that a track's width and the fill round it cannot break: a rule that hides findings of any other kind may hide a new one
_NOT_WIDTH = frozenset({"silk_clearance", "text_height", "text_thickness", "courtyard_clearance", "hole_size", "hole_to_hole", "via_diameter",
                        "annular_width", "length", "skew", "via_count", "solder_mask_expansion", "solder_paste_abs_margin", "solder_paste_rel_margin"})
_NECK_MM = copper_width.DEFAULT_RESOLUTION_MM  # a smaller loss is not told from the error of the measurement
_PIECE_MM2 = 0.001  # an overlap below this is the rounding of two fills, not copper
_LISTED = 50


class _Unresolved(Exception):
    """Something the answer depends on is not known: ``incomplete``."""


def _spec_faults(edit: Mapping) -> list[str]:
    found = []
    named = edit.keys() & {"uuids", *_WINDOW}
    if named != {"uuids"} and named != set(_WINDOW):
        found.append(f" must name its tracks by either uuids, or all of {sorted(_WINDOW)}")
    if spec_check.whole(edit.get("expected")) is None and edit["expected"] == 0:
        found.append(".expected 0 names no track")
    width = edit.get("width_mm")
    if spec_check.positive(width) is None and not 0 < te._r(width) <= _LIMIT_MM:
        found.append(f".width_mm {width!r} is not between 1 nm and the {_LIMIT_MM:g} mm KiCad can hold")
    return found


def _plan(root: Any, edits: list[dict]) -> list[dict]:
    """One row per named track, with its width before and after."""
    if (reason := spec_check.problems(edits, _SHAPE, "edits", extra=_spec_faults)) is not None:
        raise te._Refused(reason)
    nodes, table = te._copper(root)
    tracks = {te.uuid(n): n for n in nodes if n.name in ("segment", "arc")}
    members, shared = te._members(root), drc_compare._uuids(root)[1]
    rows: dict[str, dict] = {}
    for index, edit in enumerate(edits):
        what = f"edits[{index}]"
        if "uuids" in edit:
            if missing := [u for u in edit["uuids"] if u not in tracks]:
                raise te._Refused(f"{what}: no track has the uuid {missing[0]!r}" + (f" (and {len(missing) - 1} more)" if missing[1:] else ""))
            chosen = [tracks[u] for u in edit["uuids"]]
        else:
            chosen = te.window_hits(nodes, table, edit, what, ("segment", "arc"))
        for node in chosen:
            uid = te.uuid(node)
            if uid in rows:
                raise te._Refused(f"{what}: track {uid} is named twice (also in edits[{rows[uid]['edit']}])")
            if is_locked(node) or uid in members:
                raise te._Refused(f"{what}: track {uid} is {'locked' if is_locked(node) else 'a group member'}")
            if drc_compare._as_one(uid) in shared:
                raise te._Refused(f"{what}: track {uid} shares its uuid with another item, so KiCad's findings on it cannot be told apart")
            width = node.find("width")
            if width is None or not width.values:
                raise raw_geometry.RawGeometryError(f"track {uid} has no (width ...)")
            rows[uid] = {"uuid": uid, "kind": node.name, "net": raw_geometry.net_name(node, table), "layer": te.layer(node),
                         "start": list(te.xy(node, "start")), "end": list(te.xy(node, "end")),
                         "from_width_mm": te._r(width.values[0]), "to_width_mm": te._r(edit["width_mm"]), "edit": index, "waived": edit.get("below_class_width", False)}
    return list(rows.values())


# --- the minimum ---------------------------------------------------------------------------------


def _load_rules(src: Path, drc: Any) -> tuple[dict, list[dru.Rule]]:
    """The project's settings and the rules of its ``.kicad_dru``."""
    data, why = rule_files.load_applied(src.with_suffix(".kicad_pro"))
    if data is None:
        raise _Unresolved(f"the board minimum and the net classes are not known: {why}")
    text, problem = board_rules._rules_text(src)
    if problem:
        raise _Unresolved(f"the custom rules are not known: {problem}")
    if text is None:
        return data, []
    rules, _version, problems = dru.parse(text)
    if problems:
        raise _Unresolved(f"the .kicad_dru is not readable as KiCad loads it: {'; '.join(map(str, problems))}"[:500])
    loading = dru.load_probe(src, text, drc, max_bytes=te._MAX_COPY_BYTES)
    if loading.get("loaded") is not True:
        raise _Unresolved(f"the .kicad_dru is not known to load in KiCad: {loading.get('reason')}")
    return data, rules


def _check_nothing_hidden(rules: list[dru.Rule]) -> None:
    """Raise when a rule is ignored or excluded: KiCad then lists no finding of its kind where it holds, and ``ignored_checks`` does not
    say so. Its nets do not matter: a wider track changes the fill round it too, so a finding can lie between two items of the pour's net."""
    for rule in rules:
        if rule.severity in ("ignore", "exclusion") and any(c.kind not in _NOT_WIDTH for c in rule.constraints):
            raise _Unresolved(f"the custom rule {rule.name!r} hides findings (severity {rule.severity}) that new widths may cause, so KiCad's DRC cannot prove them")


def _on_layer(rule: dru.Rule, layer: str, stack: list[str]) -> bool:
    if rule.layer in ("outer", "inner"):
        return (layer in (stack[0], stack[-1])) == (rule.layer == "outer")
    return rule.layer is None or fnmatch.fnmatchcase(layer, rule.layer)


def _holds(rule: dru.Rule, ctx: dru.NetCtx) -> bool | None:
    """KiCad evaluates a track's width with no second item, which a NetCtx cannot stand for: a condition that names B is not told."""
    if re.search(r"\bB\s*\.", rule.condition or "", re.IGNORECASE):
        return None
    return dru.evaluate(rule.condition, ctx, dru.NetCtx("", ()))


def _check_minimum(row: dict, data: dict, rules: list[dru.Rule], stack: list[str]) -> None:
    """Raise when the new width lies outside what the board, a rule or (unless waived) the class allows, or when that is not known;
    else note the limits in ``row``."""
    net, width, name = row["net"], row["to_width_mm"], f"track {row['uuid']} ({row['net']})"
    try:
        by_class, supplier = board_rules._net_value(data, net, "track_width")
        ctx = dru.NetCtx(net, tuple(board_rules._netclass_chain(data, net)))
    except board_rules.UnsupportedNetclassPattern as exc:
        raise _Unresolved(f"the net class of {net} is not known: {exc}") from exc
    board = board_rules._constraint_before(data, "min_track_width")[0]
    if board is None:
        raise _Unresolved("the board minimum (min_track_width) is not known")
    if by_class is None:
        raise _Unresolved(f"no net class states a track_width for {net}, so its class width is not known")
    limits = [(float(board), "the board minimum (min_track_width)")]
    for rule in (r for r in rules if any(c.kind == "track_width" for c in r.constraints)):
        holds = _holds(rule, ctx) if _on_layer(rule, row["layer"], stack) else False
        if holds is False:
            continue
        for c in (c for c in rule.constraints if c.kind == "track_width"):
            if c.unread:
                raise _Unresolved(f"{name}: a value of the custom rule {rule.name!r} is not read")
            low, high = c.min_mm is not None and width < c.min_mm, c.max_mm is not None and width > c.max_mm
            if not holds and (low or high):
                raise _Unresolved(f"{name}: the custom rule {rule.name!r} asks for {'at least' if low else 'at most'} "
                                  f"{c.min_mm if low else c.max_mm:g} mm and whether it holds for this track is not told: {rule.condition}")
            if high:
                raise te._Refused(f"{name}: {width:g} mm is above the {c.max_mm:g} mm of the custom rule {rule.name!r}")
            if holds and c.min_mm is not None:
                limits.append((c.min_mm, f"the custom rule {rule.name!r}"))
    minimum, source = max(limits, key=lambda limit: limit[0])
    if width < te._r(minimum):
        raise te._Refused(f"{name}: {width:g} mm is below the {minimum:g} mm of {source}")
    row |= {"minimum_mm": minimum, "minimum_from": source, "class_width_mm": by_class}
    if width < te._r(by_class):
        if not row["waived"]:
            raise te._Refused(f"{name}: {width:g} mm is narrower than the class width, which DRC does not report ({by_class:g} mm, net class {supplier}): "
                              "for a neck on purpose set below_class_width to true in this edit")
        row["below_class_width"] = True


# --- KiCad's proof on scratch copies ----------------------------------------------------------------


def _zones(root: Any) -> dict[str, Any]:
    """The copper zones by uuid; teardrops are left out, KiCad draws them anew and gives them no uuid."""
    found = [z for z in _copper_zones(root) if not _is_teardrop(z)]
    uuids = Counter(te.uuid(z) for z in found)
    if uuids[""] or any(n > 1 for n in uuids.values()):
        raise _Unresolved("a copper zone has no uuid or shares it with another, so its fill cannot be compared: save the board in KiCad first")
    return {te.uuid(z): z for z in found}


def _fills(root: Any) -> dict[tuple[str, str], list[Any]]:
    """(zone uuid, layer) -> one shape per stored filled_polygon."""
    from shapely import make_valid
    from shapely.geometry import Polygon

    out: dict[tuple[str, str], list[Any]] = {}
    for uid, zone in _zones(root).items():
        for poly in zone.find_all("filled_polygon"):
            points = poly.find("pts")
            if points is None or any(c.is_atom or c.name != "xy" for c in points.children):
                raise _Unresolved(f"the fill of zone {uid} holds a point that is not (xy x y)")
            ring = [tuple(raw_geometry.num(v, "xy") for v in p.values[:2]) for p in points.children]
            out.setdefault((uid, te.layer(poly)), []).append(make_valid(Polygon(ring)))
    return out


def _keep_islands(pcb: Path) -> None:
    root = write_layer.load(pcb)
    for zone in _zones(root).values():
        if (fill := zone.find("fill")) is not None:
            fill.children[:] = [c for c in fill.children if c.is_atom or c.name not in ("island_removal_mode", "island_area_min")]
            fill.append(write_layer.SExp.list("island_removal_mode", write_layer.number(1)))  # 1: never
    write_layer.save(root, pcb)


def _cut_fills(before: Path, after: Path, every_piece: Path) -> list[dict]:
    """The filled areas of ``before`` that are two or more pieces, or that KiCad drops, in the edited board. ``every_piece``: that
    board filled without island removal."""
    old_root = write_layer.load(before)
    old, kept, pieces = _fills(old_root), _fills(write_layer.load(after)), _fills(write_layer.load(every_piece))
    zones, table, out = _zones(old_root), raw_geometry.net_table(old_root), []
    for (uid, layer), areas in old.items():
        for area in areas:
            parts = [p for piece in pieces.get((uid, layer), []) if (p := piece.intersection(area)).area > _PIECE_MM2]
            rows = []
            for part in sorted(parts, key=lambda p: -p.area):
                spot = part.representative_point()
                stays = any(k.intersection(part).area > part.area / 2 for k in kept.get((uid, layer), []))
                rows.append({"area_mm2": round(part.area, 3), "at": [round(spot.x, 3), round(spot.y, 3)], "kept": stays})
            if len(rows) == 1 and rows[0]["kept"]:
                continue
            name = zones[uid].find("name")
            out.append({"zone": uid, "name": str(name.values[0]) if name is not None and name.values else "", "net": raw_geometry.net_name(zones[uid], table),
                        "layer": layer, "area_before_mm2": round(area.area, 3), "pieces": rows})
    return out


def _new_errors(reports: list[dict], paths: list[Path], roots: list[Any], changed: set[str]) -> list[dict]:
    """What KiCad finds with the edit and not without it: every error, and the copper checks at any severity."""
    ignored = {(c.get("key") if isinstance(c, dict) else c) for r in reports for c in r.get("ignored_checks") or []}
    if muted := sorted(ignored & set(_COPPER_KINDS)):
        raise _Unresolved(f"the project ignores {', '.join(muted)}, so KiCad's DRC cannot prove the new widths: set it to error or warning first")
    found: dict[str, dict] = {}
    for kinds in (None, _COPPER_KINDS):
        runs = [drc_compare.judged_run(r, p, root, kinds=kinds, by_uuid=True, moved=changed) for r, p, root in zip(reports, paths, roots, strict=True)]
        found |= {repr(v): v for v in drc_compare.new_findings(*runs, paths[1].name)}
    return list(found.values())


def _necks(before: Path, after: Path, nets: list[str]) -> dict:
    """The paths between two pads of ``nets`` whose narrowest place got narrower by more than ``_NECK_MM``."""
    paths, reasons = [], []
    for net in nets:
        if not net:
            reasons.append("a narrowed track has no net, so it has no path between pads to measure")
            continue
        found = copper_width_compare.compare_copper_width(before, after, [net], tolerance_mm=_NECK_MM, detail=True)
        if found["status"] == "error":
            reasons.append(f"{net}: {found['reason']}")
            continue
        reasons += found["incomplete_reasons"]
        paths += [{k: p.get(k) for k in ("net", "pads", "change", "before_mm", "after_mm", "place")} for p in found["paths"] if p["change"] in ("narrower", "lost")]
    paths.sort(key=lambda p: (p["after_mm"] or 0.0, p["net"], p["pads"]))
    return {"status": "incomplete" if reasons else "measured" if nets else "nothing_checked", "tolerance_mm": _NECK_MM, "paths_count": len(paths), "paths": paths[:_LISTED], "incomplete_reasons": reasons}


def _prove(src: Path, plan: dict, rows: list[dict], fill: Any) -> dict:
    changed = {r["uuid"] for r in rows}
    with tempfile.TemporaryDirectory(prefix="track_width_") as tmp:
        base = checkpoint.copy_project(src, Path(tmp) / "before", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
        paths = [base, te._write(src, plan, Path(tmp) / "after")["pcb"]]
        roots = [write_layer.load(p) for p in paths]
        has_zones = bool(_copper_zones(roots[0]))
        reports = [fill(p, compare_only=True) for p in paths]  # each copy now holds its fresh fill
        if new := _new_errors(reports, paths, roots, changed):
            said = [f"{v['type']}: {v['description']} [{'; '.join(str(i.get('description')) for i in v['items'])}]" for v in new[:5]]
            raise te._Refused(f"KiCad's DRC after a refill has {drc_compare.new_finding_reason(new, 'finding(s) the board without the edit does not have')}: {' | '.join(said)}")
        links = [net_groups.open_links(r, p, root, has_zones) for r, p, root in zip(reports, paths, roots, strict=True)]
        cut = []
        if has_zones:
            pieces = te._write(src, plan, Path(tmp) / "pieces")["pcb"]
            _keep_islands(pieces)
            fill(pieces, compare_only=True)
            cut = _cut_fills(*paths, pieces)
        narrowed = sorted({r["net"] for r in rows if r["to_width_mm"] < r["from_width_mm"]})
        return {"cut_fills": cut, "cut_off": net_groups.opened(*links), "necks": _necks(*paths, narrowed), "refill_needed": has_zones}


@drc_compare.names_checks_off(judged=_COPPER_KINDS)
@checkpoint.reads_before_issue
def propose_track_width_edits(pcb_path: str | Path, edits: list[dict], output_dir: str | Path | None = None, *, fill: Any = None) -> dict:
    """Dry run: each edit ``{width_mm, uuids}`` or ``{width_mm, net, layer, x_min, y_min, x_max, y_max, expected}`` sets a width. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    return {**_propose(src, edits, output_dir, fill or kicad_cli.refill_and_save), **te.frame(src)}


def _propose(src: Path, edits: Any, output_dir: str | Path | None, fill: Any) -> dict:
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_track_edit")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the track edit"):
        return {"status": "error", "reason": problem}
    no_token = {"revision_token": None}
    read = checkpoint.composite_hash(src)[0]
    try:
        root = write_layer.load(src)
        stack = raw_geometry.copper_stack(root)
        rows = _plan(root, edits)
        todo = [r for r in rows if r["to_width_mm"] != r["from_width_mm"]]
        if not todo:
            return {"status": "nothing_to_do", **no_token, "reason": "every track already has its width", "changed": []}
        data, rules = _load_rules(src, kicad_cli.run_drc)
        for row in todo:
            _check_minimum(row, data, rules, stack)
        _check_nothing_hidden(rules)
        plan = {"remove": [], "moves": [[r["uuid"], "width", [r["to_width_mm"]]] for r in todo], "widths": True}
        proof = _prove(src, plan, todo, fill)
    except te._Refused as exc:
        return {"status": "refused", **no_token, "reason": f"{exc}; nothing was written"}
    except raw_geometry.RawGeometryError as exc:
        return {"status": "blocked", **no_token, "reason": f"the board cannot be read safely: {exc}"}
    except _Unresolved as exc:
        return {"status": "incomplete", **no_token, "reason": f"{exc}; nothing was written"}
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        return {"status": "incomplete", **no_token, "reason": f"the new widths could not be proven: {exc}; nothing was written"}
    try:
        token = te._PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan | {"refill_needed": proof["refill_needed"]}})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", **no_token, "reason": str(exc)}
    if checkpoint.composite_hash(src)[0] != read:  # changed while it was proven: no token to hand out
        te._PENDING.spend(token)
        return {"status": "incomplete", **no_token, "reason": "the project changed while it was checked: run it again; nothing was written"}
    warnings = []
    if proof["cut_fills"]:
        warnings.append(f"It cuts the zone fill of {', '.join(sorted({c['net'] or c['zone'] for c in proof['cut_fills']}))} into pieces or drops some of it (see cut_fills).")
    if proof["cut_off"]:
        warnings.append(f"It opens a link, or may open one, on {', '.join(sorted({c['net'] for c in proof['cut_off']}))} (see cut_off).")
    if proof["necks"]["paths"]:
        warnings.append("A path is narrower than before (see necks).")
    if below := sum("below_class_width" in r for r in todo):
        warnings.append(f"{below} track(s) are set below the width of their net class, which DRC does not report (below_class_width in changed).")
    if proof["necks"]["status"] == "incomplete":
        warnings.append("Not every path of the narrowed nets could be measured (see necks).")
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "changed": [{k: v for k, v in r.items() if k not in ("edit", "waived")} for r in todo], "unchanged_count": len(rows) - len(todo), **proof,
            "note": " ".join([*warnings, "Creates a new board revision; the original is untouched. Call confirm_track_edit to apply.",
                              *([te.REFILL_NOTE] if proof["refill_needed"] else [])])}
