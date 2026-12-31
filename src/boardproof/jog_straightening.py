"""Straighten small track jogs (propose/confirm; GitHub issue 487, after the reference routing scripts' jog step, owner
decision 2026-12-16 in that issue).

Finding is ``find_track_jogs`` (its ``jog`` rows: tracks S1, S2, S3, where S1 and S3 are parallel and S2 is the step).
One of the two parallel tracks stays and the other goes with the step. When S3 stays: with V the one track that meets S1's
outer end, that corner moves along V's own line to V's crossing with S3's line; S1 and S2 are removed, V and S3 end at the
new corner (rounded to 1 nm). When S1 stays it is the same, mirrored. The line ``find_track_jogs`` measured as the better one
(``straight_piece.on_line_of``) is tried first, the other one when that is not possible. The two changed tracks keep their
uuid and direction; nothing else changes. Every figure is read from the raw ``(start)``, ``(end)`` and ``(width)`` tokens (hard rule 2).

Left alone, one row each in ``not_straightened``: a jog with a locked track or a group member (tuning patterns are
groups), in a bundle of ``report_track_bundles`` before or after the change (read again on the written copy, for the line
laid; a foreign arc within the bundle pitch of an old track or the new line leaves that unknown, which counts as a bundle; a
track that report cannot read stops the whole proposal), on a protected net (``_NetHold``), with
other than exactly two track ends at a joint, with a track a copper drawing or footprint zone
touches or may touch (``copper_edge.DrawingContacts``), with unequal widths, whose straight piece is ``blocked``, or where other
copper of the net touches the copper that would go. That last rule is what keeps connectivity: nothing but the chain itself
was attached there, and the chain stays joined at the new corner. A straight piece that needs a refill of another net's
fill (``refill_nets``) is left alone. Any other ``unknown`` straight piece is tried, because
``check_changed_copper`` resolves the custom rules ``find_track_jogs`` does not.

Proof (``_check``), at propose on a scratch copy and again in the confirm self-check on the written copy before it is
moved into place: ``check_changed_copper`` on the changed tracks is complete with no violation and no ``rule_dependent``
row, and a kicad-cli DRC on the stored zone fill (never a refill) shows no finding of any severity that the source did
not list in the same words and place (``drc_compare``, finding by finding; a free end of a changed track is worded with
the track's length, so it counts as new), the same number of unconnected pairs on every net and none that opened (``net_groups``). At propose a jog
such a problem names is taken out and listed; at confirm any problem means nothing is written. A DRC
check that the project ignores and that is not one of ``UNAFFECTED_CHECKS``, or a list KiCad cut at its limit, is no proof.

Test seam ``drc`` is a keyword of the Python functions only. Not a routing or done claim: only ``verify_board`` gives one.
"""

from __future__ import annotations

import math
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import (
    board_rules,
    checkpoint,
    copper_edge,
    drc_compare,
    dru,
    net_groups,
    raw_geometry,
    rule_files,
    track_bundles,
    write_layer,
)
from boardproof import track_edit as te
from boardproof.net_groups import counts, open_links
from boardproof.changed_copper import _read_items, check_changed_copper, required_words
from boardproof.dangling_copper import _drc
from boardproof.placement_anchor import is_locked
from boardproof.track_jogs import DEFAULT_JOG_MAX_MM, ZERO_LENGTH_MM, find_track_jogs

MAX_CORNER_SHIFT = 2.0  # times the offset: the neighbour meets the straight line at 30 degrees or more
MAX_DRC_ROUNDS = 5  # each round takes at least one jog out of the batch
TOUCH_MM = 1e-3  # copper of the net this close to the removed copper counts as touching it
# The DRC checks this change cannot affect: it moves or removes ends of unlocked tracks and touches no pad, via, hole,
# footprint, text, silkscreen, outline or sheet. A check the project ignores is not in the report, so its absence proves nothing:
# any ignored check that is not on this list, an unknown one included, means the DRC gives no proof.
UNAFFECTED_CHECKS = frozenset((
    "annular_width", "courtyards_overlap", "drill_out_of_range", "duplicate_footprints", "extra_footprint", "footprint",
    "footprint_filters_mismatch", "footprint_symbol_field_mismatch", "footprint_symbol_mismatch", "footprint_type_mismatch",
    "hole_to_hole", "holes_co_located", "invalid_outline", "lib_footprint_issues", "lib_footprint_mismatch",
    "malformed_courtyard", "microvia_drill_out_of_range", "mirrored_text_on_front_layer", "missing_courtyard",
    "missing_footprint", "nonmirrored_text_on_back_layer", "npth_inside_courtyard", "padstack", "padstack_invalid",
    "pth_inside_courtyard", "silk_edge_clearance", "silk_overlap", "text_height", "text_on_edge_cuts", "text_thickness",
    "through_hole_pad_without_hole", "unresolved_variable", "via_diameter",
    # measured as ignored by default in kicad-cli 10.0.9; a net with a tuning profile is never changed, and a jog whose
    # removed copper or new corner touches a via of its net is left alone
    "track_not_centered_on_via", "tuning_profile_track_geometries",
))

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_jog_straightening"

Point = tuple[float, float]


class _Left(Exception):
    """This jog is left alone; the message is the reason."""


def pair_partner(net: str, nets: set[str]) -> str | None:
    """The other half of a differential pair when ``net`` is named as one and the partner is on the board. KiCad's naming
    rule (``DRC_ENGINE::MatchDpSuffix``): read from the end over digits and underscores, the first other character is
    +, -, P or N. Lower-case p and n are taken too, which KiCad does not do: that can only protect more."""
    for i in range(len(net) - 1, -1, -1):
        if net[i].isdigit() or net[i] == "_":
            continue
        other = {"+": "-", "-": "+", "P": "N", "N": "P", "p": "n", "n": "p"}.get(net[i])
        partner = net[:i] + other + net[i + 1:] if other else None
        return partner if partner in nets else None
    return None


class _NetHold:
    """Why a net's length must not change, or None."""

    def __init__(self, src: Path, nets: set[str], protect: list[str]) -> None:
        self.nets, self.protect = nets, set(protect)
        data, why = rule_files.load_clearances(src.with_suffix(".kicad_pro"))
        if data is None:
            raise ValueError(why)  # not a RawGeometryError: the project is at fault, not the board
        self.data = data
        text, problem = board_rules._rules_text(src)
        rules, _version, problems = dru.parse(text) if text is not None else ([], None, [])
        if problem or problems:
            raise raw_geometry.RawGeometryError(f"the .kicad_dru is not readable as KiCad loads it: {problem or problems}")
        # diff_pair_* rules act on nets KiCad pairs by name only, and pair_partner holds those
        self.rules = [r for r in rules if any(c.kind in ("length", "skew") for c in r.constraints)]

    def __call__(self, net: str) -> str | None:
        if net in self.protect:
            return "the net is listed in protect_nets"
        partner = pair_partner(net, self.nets)
        if partner:
            return f"the net is named as one half of a differential pair with {partner}"
        chain = board_rules._netclass_chain(self.data, net)
        ctx = dru.NetCtx(net, tuple(chain))
        held = [r.name for r in self.rules if dru.matches(r.condition, ctx, ctx) is not False]
        if held:
            return f"a length or skew rule holds or may hold for the net: {held}"
        tuned = [c for c in chain if (board_rules._class_by_name(self.data, c) or {}).get("tuning_profile") not in (None, "")]
        return f"net class {tuned[0]} names a tuning profile" if tuned else None


def _other_end(node: Any, point: Point) -> Point:
    a, b = te.xy(node, "start"), te.xy(node, "end")
    return b if a == point else a


def _partner(ours: list, me: Any, point: Point, on: str) -> Any:
    """The one other track of the net that ends at ``point``: the hit count there must be exactly two."""
    here = [(n, t) for n, t in te._ends_at(ours, point) if n.name == "via" or te.layer(n) == on]
    for kind in ("via", "arc"):
        if any(n.name == kind for n, _t in here):
            raise _Left(f"{'a via' if kind == 'via' else 'an arc'} of the net lies at {list(point)}, and it is not moved")
    others = [n for n, _t in here if n is not me]
    if len(here) != 2 or len(others) != 1:
        raise _Left(f"{len(here)} end(s) of the net's tracks lie exactly at {list(point)}, 2 are needed (a free end, a pad, a "
                    "branch, or ends that miss each other: propose_track_end_snaps)")
    return others[0]


def _width(node: Any) -> int:
    child = node.find("width")
    if child is None or not child.values:
        raise raw_geometry.RawGeometryError(f"segment {te.uuid(node)} has no (width ...)")
    return round(raw_geometry.num(child.values[0], "width") * 1e6)


def _crossing(v0: Point, joint: Point, far: Point, near: Point, offset: float) -> Point:
    """Where the line v0-joint meets the line far-near, rounded to 1 nm, checked to keep both tracks' directions."""
    v, k = (joint[0] - v0[0], joint[1] - v0[1]), (near[0] - far[0], near[1] - far[1])
    lv, lk = math.hypot(*v), math.hypot(*k)
    if min(lv, lk) < ZERO_LENGTH_MM:
        raise _Left("a track beside the jog has no length")
    cross = v[0] * k[1] - v[1] * k[0]
    if abs(cross) < 1e-9 * lv * lk:
        raise _Left(f"the track that ends at {list(joint)} runs parallel to the straight line, so they never meet")
    t = ((far[0] - v0[0]) * k[1] - (far[1] - v0[1]) * k[0]) / cross
    x = (v0[0] + t * v[0], v0[1] + t * v[1])
    if math.dist(x, joint) > MAX_CORNER_SHIFT * offset + 1e-6:
        raise _Left(f"the track that ends at {list(joint)} meets the straight line too flat (under 30 degrees)")
    if t * lv < ZERO_LENGTH_MM or ((x[0] - far[0]) * k[0] + (x[1] - far[1]) * k[1]) / lk < ZERO_LENGTH_MM:
        raise _Left(f"the corner at {list(joint)} would move to or past the other end of a track beside it")
    return te._r(x[0]), te._r(x[1])


class _Planner:
    def __init__(self, src: Path, root: Any, protect: list[str]) -> None:
        self.nodes, self.table = te._copper(root)
        self.by_uuid = {te.uuid(n): n for n in self.nodes}
        self.members = te._members(root)
        self.contacts = copper_edge.DrawingContacts(root)
        declared = board_rules._board_net_names(src, root)  # pads and zones too: a KiCad 10 file has no net table
        unknown = sorted(set(protect) - declared)
        if unknown:  # a misspelt name must not leave a net unprotected
            raise checkpoint.Failed("error", f"protect_nets names net(s) that are not on the board: {unknown}")
        self.hold = _NetHold(src, declared, protect)
        self.copper: dict[str, list] = {}
        items = list(_read_items(root, [])[0].values())
        for item in items:
            self.copper.setdefault(item.net, []).append(item)
        self.arcs = [(item, *shape) for item in items if item.arc for shape in item.shapes]
        self.bundled = _bundled(src, root)

    def plan(self, row: dict) -> dict:
        net, on = row["net"], row["layer"]
        why = self.hold(net)
        if why:
            raise _Left(why)
        piece = row["straight_piece"]
        if piece["status"] == "blocked":
            need = (f"required {piece['required_mm']} mm" if piece["required_mm"] is not None
                    else "; ".join(piece["reasons"]) or "the required distance is not known")
            raise _Left(f"the straight piece is blocked by {piece['nearest']} at {piece['distance_mm']} mm ({need})")
        if "refill_nets" in piece:
            raise _Left(f"the straight piece would need a refill of the stored zone fill of net(s) {', '.join(piece['refill_nets'])}, "
                        "which this tool does not do, so it is not checked: " + "; ".join(piece["reasons"]))
        ours = [n for n in self.nodes if raw_geometry.net_name(n, self.table) == net]
        step = self.by_uuid[row["uuids"][0]]
        a, b = te.xy(step, "start"), te.xy(step, "end")
        sides = [(_partner(ours, step, a, on), a), (_partner(ours, step, b, on), b)]
        # start with the line find_track_jogs measured as the better one: its piece ends at the far end of the track kept
        # (rounded there to 0.1 um, so the nearer side is taken)
        sides.sort(key=lambda side: -min(math.dist(_other_end(*side), piece[k]) for k in ("from", "to")))
        reasons = []
        for (gone, _at), (kept, near) in (sides, sides[::-1]):
            try:
                return self._straighten(row, ours, gone, step, kept, near, on)
            except _Left as exc:
                reasons.append(str(exc))
        raise _Left("; ".join(dict.fromkeys(reasons)))

    def _straighten(self, row: dict, ours: list, gone: Any, step: Any, kept: Any, near: Point, on: str) -> dict:
        net = row["net"]
        joint = _other_end(gone, _other_end(step, near))
        far = _other_end(kept, near)
        mover = _partner(ours, gone, joint, on)
        four = [mover, gone, step, kept]
        uuids = [te.uuid(n) for n in four]
        for node, uid in zip(four, uuids, strict=True):
            if is_locked(node):
                raise _Left(f"track {uid} is locked")
            if uid in self.members:
                raise _Left(f"track {uid} is a group member")
            if why := self.contacts.node(node):
                raise _Left(f"track {uid}: {why}")
            if (on, net, *sorted((te.xy(node, "start"), te.xy(node, "end")))) in self.bundled:
                raise _Left(f"track {uid} is a member of a bundle (report_track_bundles)")
        if len({_width(n) for n in four}) != 1:
            raise _Left("the tracks of the jog and the one before it differ in width")
        start = _other_end(mover, joint)
        corner = _crossing(start, joint, far, near, row["offset_mm"])
        self._no_arc(net, on, [(te.xy(n, "start"), te.xy(n, "end")) for n in four] + [(start, corner), (corner, far)])
        self._no_contact(net, on, {id(n) for n in four}, [(joint, _other_end(step, near)), (_other_end(step, near), near), (joint, corner), (near, corner)],
                         _width(step) / 2e6)
        moves = [[te.uuid(n), "start" if te.xy(n, "start") == at else "end", list(corner)] for n, at in ((mover, joint), (kept, near))]
        return {"net": net, "layer": on, "uuid": te.uuid(step), "offset_mm": row["offset_mm"], "corner": list(corner),
                "removed": [te.uuid(gone), te.uuid(step)],
                "moved": [{"uuid": u, "end": t, "from": list(at), "to": p} for (u, t, p), at in zip(moves, (joint, near), strict=True)]}

    def _no_arc(self, net: str, on: str, lines: list) -> None:
        """Bundles are not read from arcs, so a foreign arc within the bundle pitch leaves the bundle state unknown."""
        from shapely.geometry import MultiLineString

        near = MultiLineString(lines)
        if any(item.net != net and layer == on and core.distance(near) <= track_bundles.DEFAULT_MAX_PITCH_MM for item, layer, core, _r in self.arcs):
            raise _Left("it is not known whether the jog or its new line runs in a bundle: an arc of another net lies within the bundle pitch")

    def _no_contact(self, net: str, on: str, mine: set[int], removed: list, half: float) -> None:
        """No other copper of the net may touch the copper that goes: it could be what holds a connection. The pieces from
        the old joints to the new corner are looked at even where a track grows there, which can only refuse more."""
        from shapely.geometry import LineString, MultiLineString

        gone = MultiLineString([LineString(p) for p in removed if p[0] != p[1]])
        for item in self.copper.get(net, []):
            if id(item.node) in mine:  # by node: a pad may share the uuid of a track (issue 575)
                continue
            if any(layer == on and core.distance(gone) <= half + r + TOUCH_MM for layer, core, r in item.shapes):
                raise _Left(f"other copper of the net touches the piece that would go: {item.kind} {item.owner or item.uuid}")


def _bundled(pcb: Path, root: Any) -> dict[tuple, list[str]]:
    """(layer, net, end, end) of every member of a bundle of ``report_track_bundles`` -> the nets of its bundle. ``root``: the raw tree
    of ``pcb``, None: read here."""
    found = track_bundles.report_track_bundles(pcb, board_root=root)
    if found["status"] == "error":
        raise checkpoint.Failed("incomplete", f"the bundles could not be read: {found['reason']}")
    if found["unreadable"]:
        raise checkpoint.Failed("incomplete", f"the bundles could not be read in full: {found['unreadable'][:5]}")
    return {(b["layer"], m["net"], *sorted((tuple(map(te._r, m["from"])), tuple(map(te._r, m["to"]))))): b["nets"]
            for b in found["bundles"] for m in b["members"]}


def _bundle_problems(pcb: Path, uuids: set[str]) -> list[dict]:
    """The changed tracks that run in a bundle on the written copy: the line laid, not the one ``find_track_jogs`` measured."""
    root = raw_geometry.tree_or_none(pcb)
    bundled = _bundled(pcb, root)
    nodes, table = te._copper(write_layer.load(pcb) if root is None else root)
    keys = {te.uuid(n): (te.layer(n), raw_geometry.net_name(n, table), *sorted((te.xy(n, "start"), te.xy(n, "end"))))
            for n in nodes if te.uuid(n) in uuids}
    return [{"uuids": {u}, "nets": set(), "text": f"track {u} runs in a bundle of {bundled[k]}"} for u, k in keys.items() if k in bundled]


def _edit(picks: list[dict]) -> dict:
    """The picks in the plan form of ``track_edit``."""
    return {"remove": [u for p in picks for u in p["removed"]],
            "moves": [[m["uuid"], m["end"], m["to"]] for p in picks for m in p["moved"]]}


def _measure(pcb: Path, drc: Any) -> dict:
    """One DRC run on the stored fill, in the form ``compare_drc_results`` takes, plus the joined copper of the nets with unconnected pairs."""
    report = _drc(drc, pcb, False)
    ignored = report.get("ignored_checks")
    if not isinstance(ignored, list) or not isinstance(report.get("violations"), list):
        raise checkpoint.NotVerified("CRITICAL: the DRC report lacks its violations or its ignored_checks; refused",
                                     [checkpoint.mismatch(pcb.name, "DRC report", "two lists", sorted(report))])
    off = sorted({str(c.get("key") if isinstance(c, dict) else c) for c in ignored} - UNAFFECTED_CHECKS)
    if off:
        raise checkpoint.NotVerified(f"the project ignores DRC checks this change could break, so they did not run: {off}",
                                     [checkpoint.mismatch(pcb.name, "ignored checks", "none of these", off)])
    # A new finding of any severity counts, so a cut list of any kind refuses. The unconnected pairs are compared by the copper they
    # leave apart (``net_groups``): KiCad may name other ends of the same open pair.
    root = write_layer.load(pcb)
    return {"run": drc_compare.judged_run(report, pcb, root, warnings=True), "unconnected": open_links(report, pcb, root)}


def _copper_problems(pcb: Path, uuids: list[str]) -> tuple[list[dict], dict]:
    copper = check_changed_copper(pcb, uuids=uuids)
    if copper.get("status") != "complete" or copper.get("truncated"):
        why = copper.get("reason") or copper.get("incomplete_reasons") or "the list is truncated"
        raise checkpoint.NotVerified(f"the clearance of the changed tracks could not be checked: {why}",
                                     [checkpoint.mismatch(pcb.name, "check_changed_copper", "complete", copper.get("status"))])
    rows = copper["violations"] + copper["rule_dependent"]
    problems = [{"uuids": {r["changed"]["uuid"]}, "nets": set(), "text": _copper_text(r)} for r in rows]
    if not rows and (copper["summary"]["violations"] or copper["summary"]["rule_dependent"]):
        problems.append({"uuids": set(), "nets": set(), "text": f"check_changed_copper: {copper['summary']}"})
    return problems, copper["summary"]


def _copper_text(row: dict) -> str:
    other = row["other"]
    if other["kind"] == "zone":  # its stored fill was drawn for the old line
        return (f"the stored zone fill of net {other['net'] or '(no net)'} would have to refill around the changed track "
                f"({row['distance_mm']} mm from it now, {required_words(row)}); this tool does not refill, so it is not checked")
    return f"{row['kind']} to {other['kind']} {other['owner'] or ''} {other['net'] or '(no net)'}: {row['distance_mm']} mm, {required_words(row)}"


def _drc_problems(before: dict, after: dict) -> list[dict]:
    problems = [{"uuids": {str(i.get("uuid")) for i in v["items"]}, "nets": set(),
                 "text": f"DRC finding the source does not list in this form: {v['type']} ({v['severity']}): {v['description']}"} for v in drc_compare.new_findings(before["run"], after["run"], "DRC")]
    a, b = counts(before["unconnected"]), counts(after["unconnected"])
    problems += [{"uuids": set(), "nets": {o["net"]}, "text": f"unconnected pairs on {o['net']}: {o['text']}"}
                 for o in net_groups.opened(before["unconnected"], after["unconnected"]) if o["before"] == o["after"]]
    return problems + [{"uuids": set(), "nets": {n}, "text": f"unconnected pairs on {n}: {a.get(n, 0)} before, {b.get(n, 0)} after"}
                       for n in sorted(set(a) | set(b)) if a.get(n, 0) != b.get(n, 0)]


def _shown(summary: dict, before: dict, after: dict) -> dict:
    def kinds(m: dict) -> dict:
        return dict(sorted(Counter(f"{v['severity']} {v['type']}" for v in m["run"]["violations"]).items()))

    return {"clearance": summary, "drc_before": {"findings": kinds(before), "unconnected": counts(before["unconnected"])},
            "drc_after": {"findings": kinds(after), "unconnected": counts(after["unconnected"])},
            "note": "kicad-cli DRC on the stored zone fill before and after; not a verdict on the board and not verify_board."}


def _split(picks: list[dict], problems: list[dict]) -> tuple[list[dict], list[dict]]:
    """``(picks no problem names, rows for the others)``; raises Failed when a problem names no pick."""
    named: dict[str, str] = {}
    for problem in problems:
        hit = [p for p in picks if p["net"] in problem["nets"] or problem["uuids"] & {m["uuid"] for m in p["moved"]}]
        if not hit:
            raise checkpoint.Failed("refused", f"with the jogs straightened: {problem['text']}; it names none of the changed tracks; nothing was written")
        for p in hit:
            named.setdefault(p["uuid"], problem["text"])
    return [p for p in picks if p["uuid"] not in named], [_row(p, f"after straightening: {named[p['uuid']]}") for p in picks if p["uuid"] in named]


def _row(jog: dict, reason: str) -> dict:
    return {k: jog[k] for k in ("net", "layer", "uuid", "offset_mm", "from", "to")} | {"reason": reason}


def _undecided(picks: list[dict]) -> list[dict]:
    return [_row(p, "not decided: the call gave no result for the whole batch, see reason") for p in picks]


def _settle(src: Path, picks: list[dict], drc: Any) -> tuple[list[dict], list[dict], dict, dict]:
    """Take out what the checks name until the rest passes them together: ``(picks, left rows, before, shown)``."""
    left: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="jog_straightening_") as tmp:
        base = checkpoint.copy_project(src, Path(tmp) / "before", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
        before = _measure(base, drc)
        rounds = 0
        while picks:
            work = Path(tmp) / "after"
            shutil.rmtree(work, ignore_errors=True)
            pcb = te._write(src, _edit(picks), work)["pcb"]
            changed = {m["uuid"] for p in picks for m in p["moved"]}
            problems, summary = _copper_problems(pcb, sorted(changed))
            problems = problems or _bundle_problems(pcb, changed)
            if not problems:
                rounds += 1
                if rounds > MAX_DRC_ROUNDS:
                    raise checkpoint.Failed("refused", f"the DRC still names new findings after {MAX_DRC_ROUNDS} rounds; limit the call with nets; nothing was written")
                after = _measure(pcb, drc)
                problems = _drc_problems(before, after)
                if not problems:
                    return picks, left, before, _shown(summary, before, after)
            picks, out = _split(picks, problems)
            left += out
    return [], left, before, {}


@drc_compare.names_checks_off(warnings=True, links=True, unaffected=UNAFFECTED_CHECKS)
@checkpoint.reads_before_issue
def propose_jog_straightening(pcb_path: str | Path, nets: list[str] | None = None, jog_max_mm: float = DEFAULT_JOG_MAX_MM,
                              protect_nets: list[str] | None = None, output_dir: str | Path | None = None, *, drc: Any = None) -> dict:
    """Dry run: every jog that can be straightened, proven together on a scratch copy, and every one left alone. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "error", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    shown: dict = {}
    try:
        result = _propose(src, nets, jog_max_mm, protect_nets, output_dir, drc, shown)
    except checkpoint.Failed as exc:
        result = {"status": exc.status, "revision_token": None, "reason": exc.reason}
    except raw_geometry.RawGeometryError as exc:
        result = {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    except checkpoint.NotVerified as exc:
        result = {"status": "incomplete", "revision_token": None, "reason": f"{exc}", "mismatches": exc.mismatches}
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        result = {"status": "incomplete", "revision_token": None, "reason": f"a check could not run: {exc}"}
    return {**result, **shown, **te.frame(src)}


def _propose(src: Path, nets: Any, jog_max: Any, protect: Any, output_dir: Any, drc: Any, shown: dict) -> dict:
    if protect is not None and (not isinstance(protect, list) or not all(isinstance(n, str) for n in protect)):
        raise checkpoint.Failed("error", "protect_nets must be a list of net names")
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_track_edit")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the jog straightening")
    if problem:
        raise checkpoint.Failed("error", problem)
    root = raw_geometry.tree_or_none(src)  # one tree of the unchanged board for finding and planning, only read
    found = find_track_jogs(src, nets, jog_max, detail=True, board_root=root)
    if found["status"] == "error":
        raise checkpoint.Failed("error", found["reason"])
    jogs = [{**f, "uuid": f["uuids"][0]} for f in found["findings"] if f["kind"] == "jog"]
    shown.update(straightened=[], not_straightened=_undecided(jogs))  # what stays when the board cannot be read
    if root is None:
        root = write_layer.load(src)
    planner = _Planner(src, root, protect or [])
    picks: list[dict] = []
    left: list[dict] = []
    used: set[str] = set()
    for jog in jogs:
        try:
            pick = {**planner.plan(jog), "from": jog["from"], "to": jog["to"]}
            tracks = {*pick["removed"], *(m["uuid"] for m in pick["moved"])}
            if tracks & used:
                raise _Left("it shares a track with another jog of this batch: run the tool again on the new revision")
        except _Left as exc:
            left.append(_row(jog, str(exc)))
            continue
        used |= tracks
        picks.append(pick)
    shown.update(straightened=[], not_straightened=left, incomplete_reasons=found["incomplete_reasons"],
                 coverage_complete=not found["incomplete_reasons"])
    if picks:
        try:
            picks, more, before, proof = _settle(src, picks, drc)
        except Exception:
            left += _undecided(picks)
            raise
        left += more
    if not picks:
        reason = "no jog can be straightened (see not_straightened)" if jogs else "find_track_jogs lists no jog"
        return {"status": "nothing_to_do", "revision_token": None, "reason": reason}
    joints = te.joints_left(src, _edit(picks), root)
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "plan": _edit(picks), "before": before, "joints": joints})
    except checkpoint.Refused as exc:
        left += _undecided(picks)
        raise checkpoint.Failed("incomplete", str(exc)) from exc
    shown.update(straightened=picks, collinear_joints=joints)
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), **proof,
            "note": "creates a new board revision; the original is untouched. Call confirm_jog_straightening to apply."}


@drc_compare.names_checks_off(warnings=True, links=True, unaffected=UNAFFECTED_CHECKS)
def confirm_jog_straightening(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict:
    """Apply a propose_jog_straightening proposal onto a new revision, read back and checked before it is kept."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return {**refused, **te.frame(src)}
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the jog straightening")
    if problem:
        return {"status": "error", "reason": problem}

    def verify(tmp: Path, state: dict) -> dict:
        fields = te._verify(tmp, state)
        pcb = state["pcb"]
        try:
            problems, summary = _copper_problems(pcb, sorted({u for u, _t, _p in entry["plan"]["moves"]}))
            after = _measure(pcb, drc)
            problems += _drc_problems(entry["before"], after)
        except (checkpoint.NotVerified, checkpoint.Failed):
            raise
        except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
            raise checkpoint.NotVerified(f"CRITICAL: the clearance or DRC check could not run: {exc}",
                                         [checkpoint.mismatch(pcb.name, "proof", "a run", str(exc))]) from exc
        if problems:
            raise checkpoint.NotVerified("CRITICAL: the stored board is worse than the source after the straightening",
                                         [checkpoint.mismatch(pcb.name, "clearance and DRC", "not worse than the source", p["text"]) for p in problems])
        return {**fields, **_shown(summary, entry["before"], after)}

    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: te._write(src, entry["plan"], tmp), verify=verify,
                                      success="straightened", before_verified="jog straightening failed before a revision was verified",
                                      note=te._KEPT)
    if built["status"] == "straightened":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["moved_uuids"] = sorted({u for u, _t, _p in entry["plan"]["moves"]})
        built["removed_uuids"] = sorted(entry["plan"]["remove"])
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
        built["collinear_joints"] = entry["joints"]
    return {**built, **te.frame(src)}
