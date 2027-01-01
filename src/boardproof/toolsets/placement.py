"""PCB footprint placement toolset (archived backlog Phase 3, P3-01/P3-02/P3-03).

Batch tools on top of `kicad_tools.schema.PCB`'s real placement API
(`add_footprint`, `update_footprint_position`, `place_footprint_safe`) and
its courtyard-collision engine (`verification.py`'s `pcb_check_collisions`,
reused here rather than re-derived). See docs/ARCHITECTURE.md "Tool design
conventions" for the batch/annotation/evidence-gated house style this
follows.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import logging
import math
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import shapely
from mcp.server.mcpserver import MCPServer

from boardproof import _self_check, alignment_offsets, checkpoint, connector_pin_labels, copper_width_compare, decoupling_copper, edge_loops, footprint_flip, footprint_page_form, kicad_cli, net_propagation, outline_shape, output_detail, placement_anchor, raw_geometry, reference_text_placement, rule_files, spec_check, write_layer
from boardproof.testpoint_placement import CHECK_SENTENCE as TESTPOINT_CHECK_SENTENCE
from boardproof.krt_decoupling_placement import SENTENCE as DECOUPLING_PLACEMENT_SENTENCE
from boardproof.passive_distance import DEFAULT_MAX_DISTANCE_MM as PASSIVE_DEFAULT_MAX_DISTANCE_MM
from boardproof.passive_placement import DEFAULT_CLEARANCE_MM as PASSIVE_DEFAULT_CLEARANCE_MM
from boardproof.passive_placement import SENTENCE as PASSIVE_PLACEMENT_SENTENCE
from boardproof.part_rotation_score import SENTENCE as ROTATION_SCORE_SENTENCE


_footprint_dir_checked = False


def _named_revision(result: dict, source: str) -> dict:
    """The gate field marks the source and the new revision."""
    output = result.get("output_pcb")
    return {**result, "pcb_path": output, "source_pcb": source} if isinstance(output, str) else result


def _ensure_kicad_footprint_dir_set() -> None:
    """Point kicad_tools at KiCad's standard footprint libraries via the
    KICAD_FOOTPRINT_DIR env var it already honors.

    Fourth occurrence tonight (2026-09-02) of the same underlying gap
    already fixed for schematic symbol search (schematic.py), ERC
    (verification.py), and gerber generation (manufacturing.py) --
    kicad_tools has no Windows default for *any* of its KiCad-asset search
    paths. Found integrating the golden-path board: `place_footprints`
    with a stock lib-id footprint (e.g. "Resistor_SMD:R_0603_1608Metric")
    failed with "KiCad footprint library path not found" until this was
    set. Same fix shape as the other three -- derive it from
    find_kicad_cli()'s already-working resolution. See docs/ARCHITECTURE.md's
    upstream-PR note: this is strong enough, recurring enough signal to
    contribute find_kicad_cli() upstream wholesale rather than patch a
    fifth call site later.
    """
    global _footprint_dir_checked
    if _footprint_dir_checked or os.environ.get("KICAD_FOOTPRINT_DIR"):
        return
    _footprint_dir_checked = True
    try:
        from boardproof.kicad_cli import stock_dir

        footprint_dir = stock_dir("footprints")
    except Exception:  # noqa: BLE001 - best-effort; let the real error surface downstream if this fails
        return
    if footprint_dir is not None and footprint_dir.is_dir():
        os.environ["KICAD_FOOTPRINT_DIR"] = str(footprint_dir)


def _raw_or_none(path: Path) -> Any:
    """The board's raw tokens as they are now (read after a write), or None when they cannot be read."""
    try:
        return write_layer.load_file(path)
    except Exception:  # noqa: BLE001 - the collision report then says not_measured
        return None


def _tree(board: Any) -> Any:
    """The raw tokens of ``board``: a path is read from the disk now, a tree already read is taken as it is. A tool
    hands its checks the one tree it read of the file it has not written yet (issue 680): they only read it. After a
    write that tree is stale: then give the path, or a tree read after the write."""
    return board if isinstance(board, write_layer.SExp) else write_layer.load_file(Path(board))


def _collision_fields(before_root: Any, after_root: Any, path: Path, moved: set[str], detail: bool) -> dict:
    """The collisions in which a footprint of ``moved`` takes part on the written board (issue 264): ``after_root`` is
    ``_raw_or_none(path)`` read after the write, never the tree from before it."""
    report = placement_anchor.collision_report(before_root, after_root, moved, path)
    return placement_anchor.collision_fields(report, detail)


def _split_test_points(root: Any, refs: list[str]) -> tuple[list[str], dict]:
    """(``refs`` without the test points, the answer field naming those left out) for a tool that computes where a
    footprint goes (issue 573). A reference counts only when every footprint that carries it is a test point, so no
    other part is left out. A test point with an empty reference is named by its uuid (or library id)."""
    marks: dict[str, bool] = {}
    unnamed: list[str] = []
    for node in root.children:
        if not node.is_atom and node.name == "footprint":
            ref, point = raw_geometry.reference_of(node), alignment_offsets.is_test_point(node)
            marks[ref] = marks.get(ref, True) and point
            if point and not ref:
                unnamed.append(raw_geometry.direct_uuid(node) or str(node.children[0].value))
    left = [r for r in dict.fromkeys(refs) if marks.get(r)]
    names = [n for r in left for n in ([r] if r else unnamed)]
    if "" in refs and "" not in left:  # beside another footprint without a reference: not moved all the same, so named
        names += unnamed
    field = {"test_points_left_out": {"references": names, "reason": _TEST_POINT_REASON}} if names else {}
    return [r for r in refs if r not in left], field


def _too_few(left: dict, needed: str) -> dict:
    """The refusal of a call whose references are test points, all or too many of them."""
    return {"status": "error", "code": "test_points_left_out", **left,
            "reason": f"{needed} besides the test points {left['test_points_left_out']['references']}, which are left out "
                      f"({_TEST_POINT_REASON}): nothing was moved or proposed"}


_TEST_POINT_REASON = (
    "a test point (reference TP<digit> or a library id naming TestPoint) is not given a place by this tool: route its net "
    "first, then use propose_testpoint_placement, or give the position yourself with place_footprints"
)
_TEST_POINT_RULE = (
    "A test point (reference TP<digit> or a library id naming TestPoint) is not moved: it is left out, stays where it is "
    "and is named in test_points_left_out."
)


# Module-level pending-state for autoplacement proposals, bounded and TTL'd
# (archived backlog P1-19) -- the
# first tool in this codebase to actually implement the dry-run +
# revision-token pattern for a real mutating operation, not just describe
# it (docs/ARCHITECTURE.md's "Status honesty" note on this).
_MAX_REPORTED_ILLEGAL = 50  # the placer's own 'illegal' list is passed on only up to this many entries, with the full count beside it
# token -> (pcb_path, proposed poses, expiry, project state from before the propose read: checkpoint.bind_project)
_PENDING_PLACEMENTS: dict[str, tuple[str, dict[str, tuple[float, float, float]], float, dict[str, str]]] = {}
_PENDING_PLACEMENT_TTL_SECONDS = 60 * 60
_PENDING_PLACEMENT_MAX_ENTRIES = 1000


def _evict_stale_pending_placements() -> None:
    now = time.time()
    expired = [t for t, (_, _, exp, _) in _PENDING_PLACEMENTS.items() if exp <= now]
    for t in expired:
        del _PENDING_PLACEMENTS[t]
    if len(_PENDING_PLACEMENTS) > _PENDING_PLACEMENT_MAX_ENTRIES:
        oldest_first = sorted(_PENDING_PLACEMENTS.items(), key=lambda kv: kv[1][2])
        overflow = len(_PENDING_PLACEMENTS) - _PENDING_PLACEMENT_MAX_ENTRIES
        for t, _ in oldest_first[:overflow]:
            del _PENDING_PLACEMENTS[t]


_RULE_BBOX = "min corner of the Edge.Cuts bounding box (arc bulges and circles included)"
_RULE_NONE = "none: page origin (0,0)"
_REFUSAL = (
    "the Edge.Cuts outline cannot be read exactly: use propose_board_outline to "
    "normalise the outline"
)
# A footprint's Edge.Cuts cannot be normalised away by propose_board_outline, so it gets its
# own hint (build ticket 42 fix round 2). Measuring it is a follow-up ticket.
_FOOTPRINT_REFUSAL = (
    "the board-local frame cannot be stated exactly: Edge.Cuts graphics inside footprints "
    "are not measured yet"
)
_NOT_MEASURED_RULE = (
    "A footprint on the board with neither courtyard nor pad (a logo) is listed under not_measured and left out of the "
    "collision check; that check says nothing about it."
)
_FRAME_RULE = (
    "Coordinates are BOARD-LOCAL millimetres: local (0,0) is the top-left corner of the "
    "bounding box of the Edge.Cuts outline (arc bulges and circles included); the tool "
    "refuses an outline it cannot read exactly (a curve, an arc inside a polygon, a legacy "
    "arc without a mid point, Edge.Cuts graphics inside a footprint, a malformed or "
    "unsupported Edge.Cuts item); without any outline coordinates are page coordinates. "
    "Results carry "
    "origin_mm (the page point local (0,0) maps to), origin_rule and frame."
)
_RELATIVE_RULE = (
    "Takes references and works on relative offsets (no coordinates are passed in); it "
    "reports local positions, relative to the page point origin_mm (see frame in the result)."
)


def _xy(node: Any, tag: str) -> tuple[float, float]:
    values = node.find(tag).values
    return float(values[0]), float(values[1])


def _arc_extent(start: tuple, mid: tuple, end: tuple) -> list[tuple[float, float]] | None:
    """Points whose bounding box is the start/mid/end arc's: the three points plus every
    axis extreme of its circle that the swept angle reaches. None for a collinear arc."""
    import math

    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return None
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    radius = math.dist((cx, cy), start)
    tau = 2 * math.pi
    a_start, a_mid, a_end = (math.atan2(y - cy, x - cx) for x, y in (start, mid, end))
    span = (a_end - a_start) % tau
    if (a_mid - a_start) % tau <= span:
        low = a_start  # counter-clockwise from start through mid to end
    else:
        low, span = a_end, (a_start - a_end) % tau
    points = [start, mid, end]
    for k in range(4):
        angle = k * math.pi / 2
        if (angle - low) % tau <= span:
            points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return points


def _mm(value: float) -> float:
    """A coordinate rounded to 1e-9 mm (1e-3 nm, far below KiCad's 1 nm), so float noise
    from the arc arithmetic (80.29999999999998) is not reported; never ``-0.0``."""
    return round(float(value), 9) + 0.0


def _nm(value: float) -> float:
    """A page coordinate rounded to 1 nm, KiCad's internal unit: ``local + origin`` as a raw
    float sum writes ``121.38499999999999`` for 0.1 + 121.285 (issue 341)."""
    return round(value, 6)


def _move_footprint(board: Any, ref: str, x: float, y: float, rotation: float | None) -> None:
    """kicad_tools' update_footprint_position, then its raw (at x y) rounded to 1 nm through the
    write layer: the setter writes ``local + board_origin`` as a raw float sum (issue 341). Only
    this footprint's (at) is touched; pad (at) tokens are footprint-local and not summed."""
    board.update_footprint_position(ref, x, y, rotation)
    _round_at_to_nm(board, ref)


def _round_at_to_nm(board: Any, ref: str) -> None:
    """Round the raw (at x y) of footprint ``ref`` and the board-absolute points of its embedded
    zones (which the setter re-places as raw float sums too, issue 349) to 1 nm through the
    write layer."""
    node = board.get_footprint(ref)._sexp_node
    points = [node.find("at")]
    for zone in (c for c in node.children if not c.is_atom and c.name == "zone"):
        for pts in (p.find("pts") for p in zone.children if not p.is_atom and p.name in ("polygon", "filled_polygon")):
            for point in pts.children if pts is not None else ():
                if point.is_atom:
                    continue
                points += [point] if point.name == "xy" else [n for n in point.children if not n.is_atom and n.name in ("start", "mid", "end")]
    for at in points:
        for i in (0, 1):
            write_layer.set_number(at, i, _nm(float(str(at.children[i].value))))


def _on_edge_cuts(node: Any) -> bool:
    if node.is_atom:
        return False
    layer = node.find("layer")
    return layer is not None and bool(layer.values) and layer.values[0] == "Edge.Cuts"


def _footprint_reference(footprint: Any) -> str:
    for child in footprint.children:
        if child.is_atom:
            continue
        if child.name == "property" and len(child.children) >= 2 and child.children[0].value == "Reference":
            return str(child.children[1].value)
        if child.name == "fp_text" and len(child.children) >= 2 and child.children[0].value == "reference":
            return str(child.children[1].value)
    lib_id = footprint.children[0].value if footprint.children and footprint.children[0].is_atom else "?"
    return f"(no reference, {lib_id})"


def _outline_frame(board: Any) -> tuple[dict, str | None]:
    """``(fields, problem)`` of ``_read_outline``."""
    fields, problem, _outline, _footprints = _read_outline(board)
    return fields, problem


def _read_outline(board: Any) -> tuple[dict, str | None, str | None, list[str]]:
    """The origin the library applies (kicad_tools 0.23.0: the min corner of the bounding box
    of every top-level Edge.Cuts ``gr_*`` item, arc bulges and circles included; (0, 0) when
    there is none or one it cannot read), computed independently from the RAW nodes.
    Returns ``({origin_mm, origin_rule, frame}, problem)``; ``problem`` is None only when the
    outline was read exactly (or there is no outline at all). ``board`` as in ``_tree``.

    Read exactly means this reader's box is KiCad's own Edge.Cuts box. It is not, and
    ``problem`` names the item, for: a ``gr_curve`` (the library samples it); a ``gr_poly``
    whose points hold an ``(arc ...)`` (neither reader includes its bulge); a legacy
    ``gr_arc`` without ``(mid ...)`` (the library reads it, this reader does not); and any
    footprint carrying ``fp_*`` items on Edge.Cuts (KiCad's outline includes them, neither
    reader does; build ticket 42 fix round 1, the RoyalBlue54L NFC-antenna demo). An item
    the library cannot read at all makes it use the page origin, and the origin here is
    (0, 0) to match.

    Also returns, for the refusal's hint, the problem without the footprint entries (None
    if there is none) and one ``"<reference> (<tags>)"`` per footprint carrying Edge.Cuts."""

    root = _tree(board)
    points: list[tuple[float, float]] = []
    unreadable: list[str] = []  # the library falls back to the page origin
    inexact: list[str] = []  # read, but the box here is not KiCad's exact one
    footprint_problems: list[str] = []
    footprints: list[str] = []
    curves = 0
    for node in root.children:
        if node.name == "footprint":
            on_edge = sorted({c.name for c in node.children if _on_edge_cuts(c)})
            if on_edge:
                reference = _footprint_reference(node)
                footprints.append(f"{reference} ({', '.join(on_edge)})")
                footprint_problems.append(
                    f"footprint {reference} with {', '.join(on_edge)} on Edge.Cuts, "
                    "which KiCad's outline includes and this reader does not"
                )
            continue
        if not (node.name or "").startswith("gr_") or not _on_edge_cuts(node):
            continue
        try:
            if node.name in ("gr_rect", "gr_line"):
                points += [_xy(node, "start"), _xy(node, "end")]
            elif node.name == "gr_arc":
                if node.find("mid") is None:
                    inexact.append(
                        "a gr_arc without (mid ...) (the legacy centre/angle form), whose extent "
                        "this reader does not compute"
                    )
                    continue
                arc = _arc_extent(_xy(node, "start"), _xy(node, "mid"), _xy(node, "end"))
                if arc is None:
                    unreadable.append("collinear gr_arc")
                    continue
                points += arc
            elif node.name == "gr_circle":
                import math

                center, rim = _xy(node, "center"), _xy(node, "end")
                r = math.dist(center, rim)
                points += [(center[0] - r, center[1] - r), (center[0] + r, center[1] + r)]
            elif node.name == "gr_poly":
                pts = node.find("pts")
                items = [c for c in (pts.children if pts else []) if not c.is_atom]
                chain = [(float(xy.values[0]), float(xy.values[1])) for xy in items if xy.name == "xy"]
                others = sorted({c.name for c in items if c.name != "xy"})
                if others:
                    inexact.append(
                        "a gr_poly with " + ", ".join(f"({o} ...)" for o in others)
                        + " among its points, whose extent this reader does not compute"
                    )
                elif len(chain) < 3:
                    unreadable.append("gr_poly with fewer than 3 points")
                    continue
                points += chain
            elif node.name == "gr_curve":
                curves += 1  # the library samples it; its extent is not exact here
                pts = node.find("pts")
                points += [(float(xy.values[0]), float(xy.values[1])) for xy in (pts.find_all("xy") if pts else [])]
            else:
                unreadable.append(node.name)
        except (AttributeError, IndexError, TypeError, ValueError):
            unreadable.append(f"malformed {node.name}")
    if curves:
        inexact.insert(0, f"{curves} gr_curve, whose extent the library only samples")

    problems = []
    if unreadable:
        origin, rule = (0.0, 0.0), _RULE_NONE
        problems.append(
            f"{', '.join(sorted(set(unreadable)))}, which the library cannot read as outline, "
            "so it uses the page origin"
        )
    elif points:
        origin, rule = (min(p[0] for p in points), min(p[1] for p in points)), _RULE_BBOX
    else:
        origin, rule = (0.0, 0.0), _RULE_NONE
    problems += inexact
    outline_problem = f"Edge.Cuts holds {'; '.join(problems)}" if problems else None
    problems = footprint_problems + problems
    problem = f"Edge.Cuts holds {'; '.join(problems)}" if problems else None
    x, y = _mm(origin[0]), _mm(origin[1])
    if problem is not None:
        frame = (
            f"NOT board-local: positions are relative to page point ({x:g}, {y:g}), which is "
            f"not an exactly known outline corner ({problem})"
        )
    elif rule == _RULE_NONE:
        frame = "page coordinates (no outline yet): local = page, origin (0, 0)"
    else:
        frame = (
            f"board-local (origin = Edge.Cuts bounding-box top-left = ({x:g}, {y:g}) in page mm; "
            f"rule: {rule})"
        )
    fields = {"origin_mm": [x, y], "origin_rule": rule, "frame": frame}
    return fields, problem, outline_problem, footprints


def _frame_fields(pcb_path: Any) -> dict:
    try:
        if isinstance(pcb_path, (str, Path)) and Path(pcb_path).is_file():
            return _outline_frame(pcb_path)[0]
    except Exception:  # noqa: BLE001  (an unreadable board is reported by the tool itself)
        pass
    return {}


def _written_frame(after_root: Any) -> dict:
    """The frame fields of the board read after the write; empty when they cannot be read from it (``_with_frame``
    then reads the file itself)."""
    try:
        return {} if after_root is None else _outline_frame(after_root)[0]
    except Exception:  # noqa: BLE001 - the file is written: the answer must still come
        return {}


def _frame_gate(raw: Any, board: Any, *, strict: bool) -> dict | None:
    """``raw`` as in ``_tree``, ``board`` the loaded model. Cross-check the raw origin against the one the loaded library applies (any
    disagreement is an error) and, when ``strict``, refuse an outline the raw reader could not
    read exactly. A layer table that cannot be read by name is refused too (issue 663): the side of a
    footprint is read by name. Returns an error result, or None to proceed."""
    try:
        raw_geometry.board_copper_layers(board._sexp)
    except raw_geometry.RawGeometryError as exc:
        return {"status": "error", "reason": f"{exc}; nothing was moved"}
    fields, problem, outline_problem, footprints = _read_outline(raw)
    library = tuple(_mm(v) for v in getattr(board, "_board_origin", (0.0, 0.0)))
    raw = tuple(_mm(v) for v in fields["origin_mm"])
    if any(abs(a - b) > 1e-6 for a, b in zip(raw, library)):
        return {
            "status": "error",
            "reason": (
                f"the raw Edge.Cuts origin {list(raw)} and the origin kicad_tools applies "
                f"{list(library)} disagree: nothing was moved"
                + (f" ({problem})" if problem is not None else "")
            ),
            **fields,
        }
    if strict and problem is not None:
        # Each kind of problem gets the hint that can fix it: an outline item can be
        # normalised by propose_board_outline, a footprint's Edge.Cuts cannot.
        parts = []
        if outline_problem is not None:
            parts.append(f"{_REFUSAL} ({outline_problem})")
        if footprints:
            parts.append(f"{_FOOTPRINT_REFUSAL} (footprint {', footprint '.join(footprints)})")
        return {"status": "error", "reason": "; ".join(parts) + "; nothing was moved", **fields}
    return None


def _with_frame(fn):
    """Add origin_mm / origin_rule / frame to every dict a tool returns (errors too)."""
    import functools
    import inspect

    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        result = fn(*args, **kwargs)
        if isinstance(result, dict) and "frame" not in result:
            try:
                path = signature.bind_partial(*args, **kwargs).arguments.get("pcb_path")
            except TypeError:
                path = None
            result = {**result, **_frame_fields(path)}
        return result

    return wrapper


class _LockUnreadable(Exception):
    """The raw tokens could not be read, so no footprint can be said to be unlocked. ``code`` is
    ``lock_state_unreadable``, or the write layer's own code when it refused the file (for
    example ``unsupported_file_version``, GitHub issue 213)."""

    def __init__(self, message: str, code: str = "lock_state_unreadable") -> None:
        super().__init__(message)
        self.code = code


def _locked_references(path: Path, root: Any = None) -> set[str]:
    """References of the locked footprints (of namesakes the first), read from the RAW tokens of ``root``, or of the
    file when none is given. Fails closed: when they cannot be read the lock state is unknown and the tool refuses
    (``_fail_closed``)."""
    return _lock_readable(path, lambda: placement_anchor.locked_references(write_layer.load(path) if root is None else root))


def _unchanged_tree(path: Path) -> Any:
    """The raw tree of the file as it is before the call writes, read once for all checks of the call (issue 680), which
    only read it; ``board`` (the model) is a tree of its own, because the call changes it. A file that cannot be read
    refuses like an unreadable lock state."""
    return _lock_readable(path, lambda: write_layer.load(path))


def _lock_readable(path: Path, read: Any) -> Any:
    try:
        return read()
    except write_layer.WriteLayerError as exc:
        raise _LockUnreadable(f"the lock state of {path.name} cannot be read ({exc})", exc.code) from exc
    except Exception as exc:  # noqa: BLE001
        raise _LockUnreadable(f"the lock state of {path.name} cannot be read ({exc})") from exc


def _fail_closed(fn):
    """A tool that reads locks answers ``lock_state_unreadable`` (nothing written) when it cannot."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except _LockUnreadable as exc:
            return {"status": "error", "code": exc.code,
                    "reason": f"{exc}: nothing was moved"}

    return wrapper


_LOG = logging.getLogger("boardproof.placement")


def _error_on_failure(fn):
    """A long tool never ends in silence: any unexpected exception becomes an error result (issue 240)."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed; _LockUnreadable passes through
            if isinstance(exc, _LockUnreadable):
                raise
            _LOG.exception("%s failed", fn.__name__)
            return {"status": "error", "reason": f"{fn.__name__} failed: {type(exc).__name__}: {exc}; nothing was moved"}

    return wrapper


def _drc_counts(path: Path, root: Any = None) -> dict:
    """One kicad-cli DRC run as counts, a measurement and not a verdict; a run that cannot happen says so."""
    from boardproof import drc_limits, kicad_cli, net_propagation

    try:
        kicad_cli.ensure_kicad_cli_on_path()
        report = kicad_cli.run_drc(path)
        violations = report.get("violations", [])
        cut = sorted(drc_limits.truncated_codes(report))
        return {
            **net_propagation.warning_fields(net_propagation.board_check(path, root=root), "0 errors"),
            "violation_count": len(violations),
            "error_count": sum(1 for v in violations if str(v.get("severity", "")).lower() == "error"),
            "unconnected_count": len(report.get("unconnected_items", [])),
            **({"at_least": f"KiCad stops listing {', '.join(cut)} at its limit, so the counts are lower bounds"} if cut else {}),
        }
    except Exception as exc:  # noqa: BLE001 - a missing measurement is reported, never replaced by zero
        return {"status": "incomplete", "reason": f"DRC could not run: {exc}"}


def _edge_cuts_area(root: Any) -> tuple[Any, str | None]:
    """``(area, problem)`` of ``edge_loops.proven_area``: ``(None, None)`` for a board without Edge.Cuts."""
    try:
        return edge_loops.proven_area(root), None
    except edge_loops.Unproven as exc:
        return None, str(exc)


def _not_a_rectangle(root: Any, problem: str) -> str:
    """The reason of the autoplacement tools' refusal; it names ``place_footprints`` only for an outline it takes."""
    _area, unproven = _edge_cuts_area(root)
    way = (f"place_footprints refuses this outline too ({unproven})" if unproven is not None else
           "place_footprints places parts on this outline, by coordinates you give it")
    return f"{problem}. {way}"


def _still_on(area: Any, before: tuple[Any, list], after: tuple[Any, list]) -> bool:
    """Whether a part that hangs over the edge is still on the board: it shares area with the outer loop, and so
    does every pad that did before the move (a castellated or edge-mounted pad does; a pad pushed wholly off does
    not). ``before`` and ``after`` are ``outline_shape.footprint``'s answers."""
    return area.reaches(after[0]) and all(area.reaches(new) or not area.reaches(old) for old, new in zip(before[1], after[1], strict=True))


def _off_board(area: Any, source: Any, result: Any, specs: list[dict], touched: list[str]) -> tuple[list[dict], list[str], list[str]]:
    """``(problems, over_edge, not_checked)`` for the footprints ``touched`` (moved, flipped or added), measured on
    ``result``, the tree as it would be written, against ``area``: the shape of ``outline_shape`` must lie inside the
    outer loop and clear of every slot. One that already hangs over the outer edge in ``source`` (a connector) may
    still hang over, as long as it stays partly on the board and pushes no further pad wholly off (``_still_on``);
    those are ``over_edge``. ``not_checked`` draw nothing at all. A part with something that cannot be measured is
    refused."""
    problems, over_edge, not_checked = [], [], []
    rect = placement_anchor.outline_rect(source)[0]
    corners = rect.cutouts if rect is not None else ()  # rounded corners and slots of a rectangle take no part at all
    for ref in touched:
        spec = next(s for s in specs if s.get("reference") == ref)

        def bad(code: str, reason: str, spec: dict = spec, ref: str = ref) -> None:
            problems.append({"spec": spec, "reference": ref, "code": code, "reason": reason})

        try:
            after = outline_shape.footprint(result, ref)
            shape = after[0]
            if shape is None:
                not_checked.append(ref)
                continue
            if area.covers(shape):
                continue
            where = f"it, within {[round(v, 6) for v in shape.bounds]} (page mm),"
            if area.meets_slot(shape):
                bad("in_cutout", f"{where} would overlap a slot of the outline")
            elif area.covers_outer(shape):
                bad("in_cutout", f"{where} is not proven clear of a slot of the outline")
            else:
                # added by this call: no pass
                before = outline_shape.footprint(source, ref) if placement_anchor.reference_count(source, ref) else (None, [])
                if (before[0] is not None and area.hangs_over(before[0]) and _still_on(area, before, after)
                        and not any(shape.intersects(shapely.box(*c).buffer(-1e-6)) for c in corners)):
                    over_edge.append(ref)
                elif placement_anchor.inside(shape.bounds, area.box):
                    bad("in_cutout", f"{where} would reach where the outline has cut the board away (a corner or a notch)")
                else:
                    bad("outside_outline", f"{where} would not lie inside the board outline")
        except Exception as exc:  # noqa: BLE001 - what cannot be measured is not known to be on the board
            bad("footprint_unmeasurable", f"{ref} cannot be measured against the outline ({exc})")
    return problems, over_edge, not_checked


_COPPER_RULE = (
    "Keep check_copper on: when a moved pad lands on a via of another net, KiCad's DRC can report no error, so the short can stay unseen. "
    "The answer leads with copper_shorts when there are any (reference, pad, net, item, item_net, and item_id where the item has a uuid; the first 50 without detail=true), "
    "then copper_summary, copper_counts (each pair once), lost_connections_count, zone_refill_count and copper_check; what the board had "
    "before is not counted. detail=true adds copper_hits (per part, one record per pair of items, each with finding (short, clearance_fault "
    "or not_judged), layers, distance_mm, touches (copper on copper) and touches_hole), lost_connections, zone_refill and every reason; "
    "without it they are in the file copper_full_lists.path names (in the answer when no file can be written). "
    "status is incomplete when anything is found or the copper was not fully checked (a connection through a zone fill is not judged). "
    "Not checked: board edge clearance, keepouts, hole-to-hole, net ties, copper graphics. The check takes seconds on a small board and "
    "can take about a minute on a very large one; check_copper=false skips it (status incomplete): copper_summary says first that copper "
    "was not checked and, when above zero, how many tracks and vias lie under the pads of the moved parts.")


def _posed_or_none(path: Path, root: Any, targets: dict[str, tuple[float, float, float]]) -> Any:
    """The board with the proposed poses, in memory; None when it cannot be built (the copper report then says so)."""
    try:
        return placement_anchor.posed_tree(path, targets, root)
    except Exception:  # noqa: BLE001
        return None


_EDGE_RULE = ("Every footprint the call moves, flips or adds must lie on the board, else the whole call is refused and nothing is written: its courtyard and pads by their real shapes, turned with it (a courtyard outline that is open, crossing or a curve counts as the box along the page axes), inside the outer Edge.Cuts loop and clear of every slot. Copper a footprint draws (shapes, zones, texts) counts too. A footprint with neither courtyard nor pad counts as the box of the shapes, zones and copper texts it draws; one with no shape and no copper zone counts a generous box of every visible text; one that draws nothing is moved unchecked and named in not_checked_against_outline. A footprint with something that cannot be measured (a text box, an image, a text in an outline font, a pad form or courtyard item that cannot be read) is refused. Any outline of gr_line, gr_arc, gr_rect, gr_circle and gr_poly that is proven closed and simple works (notches, slanted sides, arcs, slots); within 0.006 mm of a curve counts as outside. Refusals: outside_outline (past the outline's bounding box), in_cutout (a slot, or a corner or notch the outline cuts away), footprint_unmeasurable (something of it cannot be measured; the reason names it) and outline_unproven (an open chain, a second outer loop, loops or a loop that cross or touch, an arc of more than 2000 mm radius). An outline whose coordinates cannot be stated exactly (gr_curve, an arc inside a gr_poly, Edge.Cuts graphics in a footprint on the board, text on Edge.Cuts) is refused with a reason and no code; a footprint the call adds with Edge.Cuts graphics is outline_unproven. A footprint that already hangs over the outer edge (a connector) may still hang over, though never into a rounded corner of a rectangle, clear of slots and with the part still partly on the board and no further pad wholly off it; over_edge names it. A board without any Edge.Cuts is not checked, and the answer says so in edge_check.")
_PLACE_KEYS = ("reference", "library_id", "x", "y", "rotation", "layer", "side", "value")
_SIDE_LAYER = {side: layer for layer, side in placement_anchor.SIDES.items()}


def _picture_call(pcb_path: str, **more: str) -> dict:
    """The call that draws ``pcb_path`` for a look at its placement. The folder is outside the project: a file written into the
    project would make a pending proposal stale."""
    which = hashlib.sha256(str(Path(pcb_path).resolve()).encode()).hexdigest()[:8]  # boards of one name stay apart
    folder = Path(tempfile.gettempdir()) / f"boardproof-placement-{Path(pcb_path).stem}-{which}"
    return {"picture_call": {"tool": "render_board_placement", "arguments": {"pcb_path": pcb_path, "output_dir": str(folder), **more}}}


def _footprint_file_name(library_id: str) -> str:
    """The library id an add from ``library_id`` writes: a ``.kicad_mod`` file's own name, else the id as given."""
    path = Path(library_id)
    if not path.is_file():
        return library_id
    return str(write_layer.load_file(path).children[0].value)


def _place_spec_problems(specs: Any, root: Any) -> list[dict]:
    """Every place_footprints spec that asks for something the tool would not do (issue 559): judged against
    the raw board ``root`` before anything changes, so a request is refused by name and never dropped. A spec
    without a reference, or a new one without a library_id, is reported per spec by the tool itself."""
    if not isinstance(specs, list):
        return [{"spec": specs, "code": "invalid_spec", "reason": "specs must be a list of objects"}]
    on_board: dict[str, Any] = {}
    for node in root.children:
        if not node.is_atom and node.name == "footprint":
            on_board.setdefault(raw_geometry.reference_of(node), node)  # the first one, as the move picks it
    problems: list[dict] = []
    seen: set[str] = set()
    for i, spec in enumerate(specs):
        def bad(code: str, reason: str, spec: Any = spec, i: int = i) -> None:
            problems.append({"spec": spec, "code": code, "reason": f"specs[{i}] {reason}"})

        if not isinstance(spec, dict):
            bad("invalid_spec", f"must be an object, got {spec!r}")
            continue
        if unknown := spec_check.unknown(spec, _PLACE_KEYS):
            bad("invalid_spec", f"has {unknown}")
            continue
        if no_number := [k for k in ("x", "y", "rotation") if spec.get(k) is not None and spec_check.number(spec[k])]:
            bad("invalid_spec", f"({spec.get('reference')}) has " + " and ".join(f"{k} {spec[k]!r}" for k in no_number)
                + "; x and y (mm) and rotation (degrees) must be finite numbers" + spec_check.sent_as_text(*(spec[k] for k in no_number)))
            continue
        ref, layer, library_id, value = (spec.get(k) for k in ("reference", "layer", "library_id", "value"))
        if layer is not None and (not isinstance(layer, str) or layer not in placement_anchor.SIDES):
            bad("invalid_spec", f"has layer {layer!r}; a footprint is on 'F.Cu' or 'B.Cu'")
            continue
        side = spec.get("side")
        if side is not None and (not isinstance(side, str) or side not in _SIDE_LAYER):
            bad("invalid_spec", f"has side {side!r}; a footprint goes to the 'front' or the 'back'")
            continue
        if side is not None and layer is not None and layer != _SIDE_LAYER[side]:
            bad("invalid_spec", f"has side {side!r} and layer {layer!r}, which is the other side")
            continue
        if no_text := [k for k in ("library_id", "value") if spec.get(k) is not None and not isinstance(spec[k], str)]:
            bad("invalid_spec", "; ".join(f"has {k} {spec[k]!r}, which is no text (write it in quotes)" for k in no_text))
            continue
        if ref is not None and not isinstance(ref, str):
            bad("invalid_spec", f"has reference {ref!r}, which is no text (write it in quotes)")
            continue
        if not ref:
            continue
        if ref in seen:
            bad("duplicate_reference", f"names {ref} a second time")
            continue
        seen.add(ref)
        node = on_board.get(ref)
        if node is None:
            if layer == "B.Cu" or side == "back":
                bad("back_side_add_unsupported", f"adds {ref} on B.Cu: this tool adds a footprint on the front only; add it there, "
                    "then flip it with a second call that gives side 'back'")
            continue
        own = node.find("layer")
        own_layer = own.values[0] if own is not None and own.values else None
        if side is None and layer is not None and layer != own_layer:
            bad("footprint_on_other_side", f"asks for layer {layer!r}, but {ref} is on {own_layer!r}: a layer alone does not move a "
                "footprint to the other side; give side 'front' or 'back' to flip it")
        if side is not None and own_layer not in placement_anchor.SIDES:
            bad("footprint_side_unknown", f"asks for side {side!r}, but {ref} is on {own_layer!r}, which is no board side")
        own_id = str(node.children[0].value) if node.children and node.children[0].is_atom else ""
        if library_id:
            try:
                wanted = _footprint_file_name(library_id)
            except Exception as exc:  # noqa: BLE001 - a file that cannot be read proves nothing about the footprint
                bad("library_id_differs", f"gives library_id {library_id!r} for the existing {ref}, and it cannot be read ({exc})")
                continue
            same_name = wanted.split(":")[-1] == own_id.split(":")[-1] and ":" not in (wanted if ":" in own_id else own_id)
            if wanted != own_id and not same_name:
                bad("library_id_differs", f"gives library_id {library_id!r}, but {ref} on the board is {own_id!r}: this tool does not "
                    "swap an existing footprint (propose_schematic_import with replace_footprints does)")
        if value is not None:
            own_value = next((str(c.children[1].value) for c in node.children if not c.is_atom and len(c.children) > 1
                              and (c.name, c.children[0].value) in (("property", "Value"), ("fp_text", "value"))), None)
            if value != own_value:
                bad("value_differs", f"gives value {value!r}, but {ref} on the board has {own_value!r}: this tool does not change the "
                    "value of an existing footprint")
    return problems


@dataclasses.dataclass(frozen=True)
class _Flip:
    """One footprint that a place_footprints call moves to the other side."""

    side: str
    to: tuple[float, float]  # page millimetres
    angle: float | None  # None: what the flip gives
    node: Any  # a flipped copy, for the checks before anything changes


def _plan_flips(specs: list[dict], root: Any, origin: list[float], locked: set[str]) -> tuple[dict[str, _Flip], list[dict]]:
    """``({reference: flip}, problems)`` for the specs whose ``side`` is not the one the footprint is on (issue 563).
    Each flip is made on a copy, so a token whose flip is not proven refuses the call before the first change."""
    nodes: dict[str, list[Any]] = {}
    for node in root.children:
        if not node.is_atom and node.name == "footprint":
            nodes.setdefault(raw_geometry.reference_of(node), []).append(node)
    layers = footprint_flip.Layers.of(root)
    flips: dict[str, _Flip] = {}
    problems: list[dict] = []
    for i, spec in enumerate(specs):
        ref, side = spec.get("reference"), spec.get("side")
        found = nodes.get(ref, []) if ref and side is not None else []
        if not found or ref in locked:  # a locked footprint is refused by name in the call's own loop
            continue

        def bad(code: str, reason: str, spec: Any = spec, i: int = i, ref: str = ref) -> None:
            problems.append({"spec": spec, "reference": ref, "code": code, "reason": f"specs[{i}] {reason}"})

        if len(found) > 1:
            bad("ambiguous_reference", f"asks for a side of {ref}, but {len(found)} footprints carry this reference")
            continue
        if found[0].find("layer").values[0] == _SIDE_LAYER[side]:
            continue
        x, y, rotation = spec.get("x"), spec.get("y"), spec.get("rotation")
        if not _is_number(x) or not _is_number(y) or (rotation is not None and not _is_number(rotation)):
            bad("invalid_spec", f"flips {ref} and needs numbers for x and y (and rotation, when given)")
            continue
        to = (_nm(float(x) + origin[0]), _nm(float(y) + origin[1]))
        angle = None if rotation is None else float(rotation)
        try:
            flips[ref] = _Flip(side, to, angle, footprint_flip.flipped_copy(found[0], layers, to, angle))
        except footprint_flip.FlipRefused as exc:
            bad("flip_unsupported", f"cannot flip {ref}: it holds {exc}, and what KiCad's flip does to that is not proven here")
        except Exception as exc:  # noqa: BLE001 - a footprint that cannot be read is not flipped
            bad("flip_unsupported", f"cannot flip {ref}: it cannot be read ({type(exc).__name__}: {exc})")
    return flips, problems


def _flip_check(board: Any, source: Any, flips: dict[str, _Flip], changed: list[str], added: list[str]) -> Any:
    """The self-check of a call that flips: on the temporary file every footprint the call did not name and every other
    item equals ``source`` (the raw board before the call), the named ones are what was meant to be saved, and the pads
    of each flipped one are where the original ones are seen from the other side."""
    footprints = [c for c in board._sexp.children if not c.is_atom and c.name == "footprint"]
    originals = [c for c in source.children if not c.is_atom and c.name == "footprint"]
    index = {id(node): i for i, node in enumerate(footprints)}
    after = [board.get_footprint(ref)._sexp_node for ref in changed]
    removed = [originals[index[id(node)]] for node in after]
    written = after + [board.get_footprint(ref)._sexp_node for ref in added]

    def verify(temp: Path) -> None:
        reloaded = write_layer.load(temp)
        differences = _self_check.reload_differences(
            source=source, removed=removed, written=written, memory=board._sexp, reloaded=reloaded)
        wrong = differences["missing"] + differences["unexpected"]
        for ref, flip in flips.items():
            wrong += footprint_flip.pad_mismatches(source, reloaded, ref, flip.to, flip.angle)
        if wrong:
            raise placement_anchor.NotVerified("the written board does not hold the intended flip: " + "; ".join(wrong[:5]), wrong)

    return verify


def _zone_check(libraries: dict[str, Any], then: Any) -> Any:
    """The self-check of a call that adds footprints (issue 939): on the temporary file the zones and rule areas of each
    added one lie where its library footprint puts them; ``then`` is the check of the flips, or None."""

    def verify(temp: Path) -> None:
        if then is not None:
            then(temp)
        if not libraries:
            return
        root = write_layer.load(temp)
        wrong = []
        for ref, library in libraries.items():
            found = [n for n in root.children if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == ref]
            problem = footprint_page_form.zone_problem(found[-1], library) if found else "the added footprint is not in the file"
            if problem:
                wrong.append(f"{ref}: {problem}")
        if wrong:
            raise placement_anchor.NotVerified("the written board does not hold the added footprint's zones: " + "; ".join(wrong[:5]), wrong)

    return verify


_TEXT_LAYERS = ("F.SilkS", "B.SilkS", "F.Fab", "B.Fab", "Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User",
                *(f"User.{n}" for n in range(1, 46)))


def _reference_layers(root: Any) -> list[str]:
    """The layers of this board on which a part's reference text belongs: silkscreen, fab and user drawing layers."""
    table = root.find_child("layers")
    names = {str(c.values[0]) for c in table.children if not c.is_atom and c.values} if table is not None else set()
    return [name for name in _TEXT_LAYERS if name in names]


def _reference_texts(root: Any, patterns: list[str]) -> list[tuple[str, Any]]:
    """``(reference, text node)`` of every reference text whose footprint matches one of ``patterns``."""
    import fnmatch

    found = []
    for child in root.children:
        if child.is_atom or child.name != "footprint":
            continue
        ref = raw_geometry.reference_of(child)
        if any(fnmatch.fnmatch(ref, p) for p in patterns):
            found += [(ref, node) for node in child.children if reference_text_placement._is_reference(node)]
    return found


def _mirrored(node: Any) -> bool:
    effects = node.find_child("effects")
    justify = effects.find_child("justify") if effects is not None else None
    return justify is not None and "mirror" in [str(v) for v in justify.values]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _not_verified(exc: placement_anchor.NotVerified) -> dict:
    return {
        "status": "error", "ok": False, "code": "write_not_verified", "reason": exc.reason,
        "mismatches": exc.mismatches[:20], "note": "the board file was left untouched",
    }


def build(mcp: MCPServer) -> list[str]:
    @_with_frame
    @_fail_closed
    def place_footprints(pcb_path: str, specs: list[dict], detail: bool = False, check_copper: bool = True) -> dict:
        """Place or move a batch of footprints on a board in one call.
        Coordinates are BOARD-LOCAL millimetres: local (0,0) is the top-left corner of the
        bounding box of the Edge.Cuts outline (arc bulges and circles included); the
        tool refuses an outline it cannot read exactly (a curve, an arc inside a
        polygon, a legacy arc without a mid point, Edge.Cuts graphics inside a footprint,
        a malformed or unsupported Edge.Cuts item); without any outline coordinates are
        page coordinates.

        Every footprint the call moves, flips or adds must lie on the board, else the whole call is refused and nothing is written: its courtyard and pads by their real shapes, turned with it (a courtyard outline that is open, crossing or a curve counts as the box along the page axes), inside the outer Edge.Cuts loop and clear of every slot. Copper a footprint draws (shapes, zones, texts) counts too. A footprint with neither courtyard nor pad counts as the box of the shapes, zones and copper texts it draws; one with no shape and no copper zone counts a generous box of every visible text; one that draws nothing is moved unchecked and named in not_checked_against_outline. A footprint with something that cannot be measured (a text box, an image, a text in an outline font, a pad form or courtyard item that cannot be read) is refused. Any outline of gr_line, gr_arc, gr_rect, gr_circle and gr_poly that is proven closed and simple works (notches, slanted sides, arcs, slots); within 0.006 mm of a curve counts as outside. Refusals: outside_outline (past the outline's bounding box), in_cutout (a slot, or a corner or notch the outline cuts away), footprint_unmeasurable (something of it cannot be measured; the reason names it) and outline_unproven (an open chain, a second outer loop, loops or a loop that cross or touch, an arc of more than 2000 mm radius). An outline whose coordinates cannot be stated exactly (gr_curve, an arc inside a gr_poly, Edge.Cuts graphics in a footprint on the board, text on Edge.Cuts) is refused with a reason and no code; a footprint the call adds with Edge.Cuts graphics is outline_unproven. A footprint that already hangs over the outer edge (a connector) may still hang over, though never into a rounded corner of a rectangle, clear of slots and with the part still partly on the board and no further pad wholly off it; over_edge names it. A board without any Edge.Cuts is not checked, and the answer says so in edge_check.

        Each spec: {"reference": str, "library_id": str (needed for a NEW
        footprint), "x": float, "y": float, "rotation": float (default 0 for a new
        footprint, an existing one keeps its own), "layer": "F.Cu" | "B.Cu" (optional), "side": "front" | "back"
        (optional), "value": str (optional)}.

        side moves an existing footprint that is on the other side there as KiCad's own flip does (left to right about
        its position, then to x, y): pads, graphics, texts, courtyard, paste, mask and adhesive layers, inner layers,
        zones and rule areas inside it; the 3D model tokens stay as KiCad keeps them. With rotation it ends at that angle;
        without, at 180 minus its old angle, as the flip gives it (the answer's flipped list holds each reference, side
        and rotation). A footprint already on that side is only moved, so a repeated call does not flip back. A footprint
        that holds a token whose flip is not proven (a text box, a dimension, a cached font outline, private layers and
        others) refuses the whole call as flip_unsupported, naming it. A call that flips reads the board back before it replaces
        the file: position, rotation, side and net of every flipped pad, and every other item unchanged; a mismatch is
        write_not_verified and the board stays untouched. Tracks and vias do not move with the footprint.

        What the call does to copper leads the answer: copper_shorts, copper_summary and counts, with copper_check;
        detail=true adds copper_hits, lost_connections and zone_refill. status is incomplete when anything is found
        or the copper was not fully checked. check_copper=false skips the check (status incomplete).

        All specs are checked before the first change, and one of these refuses the whole call with
        nothing written: an unknown key, a layer or side that is neither of the two or that contradict each other, or a
        reference, library_id or value that is no text
        such as the number 10 (invalid_spec), a
        reference named twice (duplicate_reference), and for an existing footprint a layer other than the one it is
        on without a side (footprint_on_other_side: only side flips), a side when its own layer is neither F.Cu nor B.Cu
        (footprint_side_unknown) or when several footprints carry the reference (ambiguous_reference), another library_id
        (library_id_differs) or another value (value_differs); its own layer, library_id and value are accepted, and
        an empty library_id counts as none given. A new
        footprint goes on F.Cu only (back_side_add_unsupported: add it, then flip it with a second call); one whose
        library file holds a dimension, an image or another item whose form on a board is not proven is not added
        (footprint_unsupported, in errors; the other specs are carried out). A
        reference that already exists on the board is moved (via
        update_footprint_position); one that doesn't and has a "library_id"
        is added (via add_footprint). Never call this once per footprint --
        pass the whole batch. Where several footprints share the reference, the first one in the
        file moves; the edge check looks at that one, and collisions name it by copy, uuid and position.

        The answer carries counts (placed_count, moved_count, rotation_kept_count) and every error;
        detail=true adds the lists placed, moved and rotation_kept, which a partial or error answer
        always carries.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """

        _ensure_kicad_footprint_dir_set()
        if not isinstance(check_copper, bool):
            return {"status": "error", "code": "invalid_argument", "reason": f"check_copper must be true or false, got {check_copper!r}"}
        path = Path(pcb_path)
        if not path.exists():
            return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
        try:
            board = write_layer.load_pcb(path)
        except Exception as exc:  # noqa: BLE001
            return {"status": "incomplete", "reason": f"failed to load board: {exc}"}
        source = _unchanged_tree(path)
        refusal = _frame_gate(source, board, strict=True)
        if refusal is not None:
            return refusal
        frame = _outline_frame(source)[0]  # for the answers of a call that has written nothing

        placed: list[str] = []
        moved: list[str] = []
        rotation_kept: list[str] = []
        errors: list[dict] = []
        libraries: dict[str, Any] = {}  # reference -> the added footprint before it took the board's form
        locked = _locked_references(path, source)
        flips: dict[str, _Flip] = {}
        try:
            refused = _place_spec_problems(specs, source)
            if not refused:
                flips, refused = _plan_flips(specs, source, frame["origin_mm"], locked)
        except Exception as exc:  # noqa: BLE001 - specs that cannot be judged against the board are not carried out
            return {"status": "incomplete", "reason": f"the specs cannot be checked against the board: {exc}: nothing was written", **frame}
        if refused:
            return {"status": "error", "code": refused[0]["code"], **output_detail.listing("errors", refused, True),
                    "reason": f"{len(refused)} problem(s), nothing was written: " + "; ".join(p["reason"] for p in refused[:5]), **frame}
        area, unproven = _edge_cuts_area(source)
        if unproven is not None:
            return {"status": "error", "code": "outline_unproven",
                    "reason": f"the outline of {path.name} is not proven closed and simple ({unproven}): nothing was moved", **frame}
        for spec in specs:
            ref = spec.get("reference")
            if not ref:
                errors.append({"spec": spec, "reason": "missing 'reference'"})
                continue
            x, y = spec.get("x"), spec.get("y")
            rotation = spec.get("rotation")  # None: keep an existing footprint's rotation
            layer = spec.get("layer") or "F.Cu"
            existing = board.get_footprint(ref)
            if existing is not None and ref in locked:
                n = placement_anchor.reference_count(source, ref)
                errors.append({"spec": spec, "code": "locked_footprint", "reason": (
                    f"{ref} is locked and was not moved; unlock it with lock_footprints (locked=false) first" if n == 1 else
                    f"the first of {n} footprints with the reference {ref} is locked and was not moved; lock_footprints refuses "
                    "a shared reference: unlock it in KiCad or give the footprints references of their own there")})
                continue
            try:
                if ref in flips:
                    flip = flips[ref]
                    footprint_flip.flip(existing._sexp_node, footprint_flip.Layers.of(source), flip.to, flip.angle)
                    moved.append(ref)
                elif existing is not None:
                    _move_footprint(board, ref, x, y, rotation)
                    moved.append(ref)
                    if rotation is None:
                        rotation_kept.append(ref)
                else:
                    library_id = spec.get("library_id")
                    if not library_id:
                        errors.append({"spec": spec, "reason": "new footprint needs 'library_id'"})
                        continue
                    # A library_id that's a real file path on disk (e.g. the
                    # output of footprint_gen.generate_footprint or
                    # asset_fetch.fetch_part_assets) loads that exact
                    # .kicad_mod directly; otherwise it's treated as a KiCad
                    # lib-id ("Library:Footprint") resolved against KiCad's
                    # own installed footprint libraries.
                    new_rotation = 0.0 if rotation is None else rotation
                    if Path(library_id).exists():
                        board.add_footprint_from_file(library_id, ref, x, y, rotation=new_rotation, layer=layer, value=spec.get("value") or "")
                    else:
                        board.add_footprint(library_id, ref, x, y, rotation=new_rotation, layer=layer, value=spec.get("value") or "")
                    node = board.get_footprint(ref)._sexp_node
                    library = copy.deepcopy(node)  # zones and points still as in the library file
                    try:
                        footprint_page_form.to_page(node)  # issue 939
                    except footprint_page_form.Unproven as exc:
                        board.remove_footprint(ref)
                        errors.append({"spec": spec, "code": "footprint_unsupported", "reason": (
                            f"{ref} was not added: {library_id} holds an item whose form on a board is not proven ({exc})")})
                        continue
                    _round_at_to_nm(board, ref)  # the add writes local + origin as a raw float sum too
                    libraries[ref] = library
                    placed.append(ref)
            except Exception as exc:  # noqa: BLE001
                errors.append({"spec": spec, "reason": str(exc)})

        over_edge: list[str] = []
        not_checked: list[str] = []
        if area is not None and (placed or moved):
            off, over_edge, not_checked = _off_board(area, source, board._sexp, specs, [*placed, *moved])
            # an added footprint can carry Edge.Cuts items of its own, which would change the outline
            if not off and (unproven := _edge_cuts_area(board._sexp)[1]) is not None:
                return {"status": "error", "code": "outline_unproven",
                        "reason": f"after this call the outline would not be proven closed and simple ({unproven}): nothing was written", **frame}
            if off:
                return {"status": "error", "code": off[0]["code"], **output_detail.listing("errors", [*off, *errors], True),
                        "reason": "a footprint would not lie on the board, or cannot be measured: nothing was written; "
                                  + "; ".join(f"{p['reference']}: {p['reason']}" for p in off[:5]), **frame}

        if placed or moved:
            try:
                flip_check = _flip_check(board, source, flips, moved, placed) if flips else None
                write_layer.save_pcb(board, path, verify=_zone_check(libraries, flip_check) if flips or libraries else None)
            except placement_anchor.NotVerified as exc:
                return _not_verified(exc)
            except Exception as exc:  # noqa: BLE001
                if (refusal := write_layer.as_lock_refusal(exc)) is not None:
                    return refusal
                return {"status": "incomplete", "reason": f"placed in-memory but failed to save: {exc}"}

        status = "ok" if not errors else ("partial" if (placed or moved) else "error")
        # which specs succeeded and which failed decides the retry: a partial or error answer
        # lists every item; only the plain success is counted without detail
        full = detail or status != "ok"
        after_root = _raw_or_none(path) if placed or moved else None  # the file as written, never source
        collision = _collision_fields(source, after_root, path, {*placed, *moved}, full) if placed or moved else {}
        copper: dict = {}
        if placed or moved:
            copper = decoupling_copper.of_change(path, source, after_root, {*placed, *moved}, check=check_copper, detail=detail)
            if decoupling_copper.damaged(copper):
                status = decoupling_copper.INCOMPLETE
        return {
            **copper,
            "status": status,
            **collision,
            **output_detail.counted("placed", placed, full),
            **output_detail.counted("moved", moved, full),
            **(output_detail.listing("flipped", [
                {"reference": ref, "side": flip.side, "rotation": raw_geometry.at_of(flip.node, ref)[2]}
                for ref, flip in flips.items()], full) if flips else {}),
            **output_detail.listing("errors", errors, True),
            **(output_detail.listing("over_edge", over_edge, True) if over_edge else {}),
            **(output_detail.listing("not_checked_against_outline", not_checked, True) if not_checked else {}),
            **({"edge_check": "not_checked: the board has no Edge.Cuts outline"} if area is None else {}),
            **output_detail.counted("rotation_kept", rotation_kept, full),
            **(_picture_call(pcb_path) if placed or moved else {}),
            **({} if full else {"detail_note": "placed, moved and rotation_kept are counted only; " + output_detail.DETAIL_NOTE}),
            **(_written_frame(after_root) if placed or moved else frame),
        }

    def render_board_placement(
        pcb_path: str, output_dir: str, sides: list[Literal["front", "back"]] | None = None, nets: list[str] | None = None,
        parts: list[str] | None = None, include_ground: bool = False, power_nets: list[str] | None = None,
        regions: list[list[float]] | None = None, tile_mm: float | list[float] | None = None, tile_overlap_mm: float | None = None,
        dpi: int | Literal["auto"] | None = None, compare_to: str | None = None, proposal: str | None = None, detail: bool = False,
    ) -> dict:
        """Render a picture to judge a placement: parts, lines between the pads, crossings, and what is far from its pin.

        sides: "front", "back"; none: every side that has a part. nets, parts: names or patterns (*, ?) that pick the lines.
        include_ground: also draw the ground lines. power_nets: more supply nets. regions: [x1, y1, x2, y2] in board-local mm.
        tile_mm, tile_overlap_mm: draw the board in tiles. dpi: 50-2400 or "auto". compare_to: a second board.
        proposal: the revision_token of propose_autoplacement or propose_placement_optimization. detail: the lists in full.

        NOT a correctness check -- see verify_board for that.
        """
        from boardproof import placement_view

        proposed_root = None
        if proposal is not None:
            _evict_stale_pending_placements()
            entry = _PENDING_PLACEMENTS.get(proposal)  # only looked at: the token stays for the confirm
            if entry is None:
                return {"status": "incomplete", "ok": False, "code": "unknown_proposal", "reason": (
                    "proposal is not the revision_token of a pending propose_autoplacement or propose_placement_optimization of this "
                    "server (confirmed, expired after an hour, another tool's token, or none)")}
            board_path, poses, _, state = entry
            path = Path(pcb_path)
            if not path.is_file() or not Path(board_path).is_file() or not os.path.samefile(path, board_path):
                return {"status": "incomplete", "ok": False, "code": "wrong_board", "reason": f"the proposal is for {board_path}, not {pcb_path}"}
            if (stale := checkpoint.binding_refusal(path, state)) is not None:
                return stale
            try:
                root = write_layer.load(path)
                origin = _outline_frame(root)[0]["origin_mm"]
                proposed_root = placement_anchor.posed_tree(path, {r: (_nm(x + origin[0]), _nm(y + origin[1]), a) for r, (x, y, a) in poses.items()}, root)
            except Exception as exc:  # noqa: BLE001 - a proposal that cannot be posed is not drawn as the board
                return {"status": "incomplete", "ok": False, "code": "proposal_not_drawn", "reason": f"the proposal cannot be posed: {exc}"}
        return placement_view.render_board_placement(
            pcb_path, output_dir, sides=sides, nets=nets, parts=parts, include_ground=include_ground, power_nets=power_nets,
            regions=regions, tile_mm=tile_mm, tile_overlap_mm=tile_overlap_mm, dpi=dpi, compare_to=compare_to, detail=detail,
            proposed_root=proposed_root)

    def move_reference_designators_to_layer(pcb_path: str, refs: list[str], layer: str, show_hidden: bool = False) -> dict:
        """Move a batch of footprints' reference-designator SILKSCREEN TEXT
        to a different layer in one call (e.g. "F.Fab" so refs don't appear
        on manufactured silkscreen) -- this does NOT flip which side of the
        board a footprint is mounted on, only where its ref-designator text
        renders. Named precisely to avoid the archived backlog P1-14 mistake
        (a tool whose name implied more than it actually did): the only
        underlying kicad_tools method here is PCB.move_references_to_layer,
        which moves reference-text layer assignment only. When show_hidden is
        true, also removes hide flags from those matched reference texts.

        refs are references or glob patterns. A name or pattern that matches no reference text refuses the whole
        call (unknown_reference), and so does a layer that is not a silkscreen, fab or user drawing layer of the
        board (unfit_layer). A text whose mirroring does not fit the side of the new layer is moved, named in
        mirroring_does_not_fit, and the status is incomplete.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        import fnmatch

        if not isinstance(show_hidden, bool):
            return {"status": "error", "reason": f"show_hidden must be a boolean, got {show_hidden!r}"}
        if not isinstance(refs, list) or not all(isinstance(r, str) and r for r in refs):
            return {"status": "error", "code": "invalid_argument", "reason": "refs must be a list of reference strings"}
        path = Path(pcb_path)
        if not path.exists():
            return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
        try:
            board = write_layer.load_pcb(path)
            texts = _reference_texts(board._sexp, refs)
            unknown = [p for p in refs if not any(fnmatch.fnmatch(ref, p) for ref, _node in texts)]
            fitting = _reference_layers(board._sexp)
        except Exception as exc:  # noqa: BLE001
            return {"status": "incomplete", "reason": f"failed to load board: {exc}"}
        if unknown:
            return {"status": "error", "code": "unknown_reference",
                    "reason": f"no reference text matches {unknown}: nothing was written"}
        if layer not in fitting:
            return {"status": "error", "code": "unfit_layer",
                    "reason": f"{layer!r} is no layer of this board for a reference text; those are {fitting}: nothing was written"}
        unfit = sorted({ref for ref, node in texts if layer[:2] in ("F.", "B.") and _mirrored(node) != layer.startswith("B.")})

        moved_count = 0
        shown_count = 0
        try:
            for ref in refs:
                moved_count += board.move_references_to_layer(layer, pattern=ref)
            if show_hidden and refs:
                for child in board._sexp.children:
                    if child.is_atom or child.name != "footprint":
                        continue
                    fp_ref = raw_geometry.reference_of(child)
                    if not any(fnmatch.fnmatch(fp_ref, pat) for pat in refs):
                        continue
                    for node in child.children:
                        if reference_text_placement._is_reference(node) and reference_text_placement._unhide(node):
                            shown_count += 1
            write_layer.save_pcb(board, path)
        except Exception as exc:  # noqa: BLE001
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                return locked
            return {"status": "incomplete", "reason": str(exc)}
        result = {"status": "ok", "requested": len(refs), "moved_count": moved_count, "layer": layer}
        if unfit:
            result |= {"status": decoupling_copper.INCOMPLETE, **output_detail.listing("mirroring_does_not_fit", unfit, True),
                       "note": "these texts are mirrored the wrong way for the side of the new layer; KiCad's DRC warns about them"}
        if show_hidden:
            result["shown_count"] = shown_count
        return result

    @_with_frame
    def lock_footprints(pcb_path: str, refs: list[str], locked: bool = True, detail: bool = False) -> dict:
        """Lock (locked=true, the default) or unlock (locked=false) a batch of footprints in one
        call. A locked footprint carries the raw token (locked yes), the one KiCad's editor shows
        as a lock and refuses to drag; place_footprints, propose_autoplacement and
        propose_placement_optimization never move it, and the two confirm tools refuse a proposal for a
        footprint locked since. Nothing else on the board changes. A reference that is not on the
        board, or carried by two footprints, refuses the whole call and nothing is written.
        Locking an already locked footprint is not an error (it is counted in unchanged_count).
        The answer carries changed_count and unchanged_count; detail=true adds the lists changed and unchanged.

        The reloaded file must hold exactly the requested lock state on those footprints and
        every other node unchanged; otherwise write_not_verified and the board file is untouched.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        if not isinstance(locked, bool):
            return {"status": "error", "code": "invalid_argument", "reason": f"locked must be true or false, got {locked!r}"}
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r for r in refs):
            return {"status": "error", "code": "invalid_argument", "reason": "refs must be a non-empty list of reference strings"}
        path = Path(pcb_path)
        if not path.exists():
            return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
        try:
            root = write_layer.load(path)
            nodes = [c for c in root.children if not c.is_atom and c.name == "footprint"]
        except Exception as exc:  # noqa: BLE001
            return {"status": "incomplete", "reason": f"failed to load board: {exc}"}
        from boardproof import raw_geometry

        by_ref: dict[str, list[Any]] = {}
        for node in nodes:
            by_ref.setdefault(raw_geometry.reference_of(node), []).append(node)
        wanted = list(dict.fromkeys(refs))
        missing = [r for r in wanted if r not in by_ref]
        doubled = [r for r in wanted if len(by_ref.get(r, [])) > 1]
        if missing or doubled:
            return {"status": "error", "code": "unknown_reference" if missing else "ambiguous_reference",
                    "reason": (f"no footprint with the reference(s) {missing}" if missing else
                               f"several footprints carry the reference(s) {doubled}") + ": nothing was written"}
        changing = [r for r in wanted if placement_anchor.is_locked(by_ref[r][0]) != locked]
        unchanged = [r for r in wanted if r not in changing]
        if changing:
            try:
                placement_anchor.write_lock_state(path, {r: locked for r in changing})
            except placement_anchor.NotVerified as exc:
                return _not_verified(exc)
            except Exception as exc:  # noqa: BLE001
                if (refusal := write_layer.as_lock_refusal(exc)) is not None:
                    return refusal
                return {"status": "incomplete", "reason": f"failed to write the lock state: {exc}"}
        return {"status": "ok", "locked": locked, **output_detail.counted("changed", changing, detail),
                **output_detail.counted("unchanged", unchanged, detail)}

    def list_footprint_groups(pcb_path: str) -> dict:
        """List the KiCad groups of a board, read only. Per group: name, uuid, locked, member count,
        the references of its footprints (and which of them are locked), nested group uuids, the
        count of other members by kind, and member uuids that match nothing on the board
        (unresolved). An item that several groups list belongs to the last of them in the file only, as KiCad
        counts it: an earlier group names it under held_by_other_group, with the group that has it, and does
        not count it. shared_member_uuids is there only when several items of the board have a member's
        uuid: it lists them all, and which one belongs to the group is not certain. Placement writes keep groups and members; a plain move of one footprint does
        not move the rest of its group."""
        from boardproof import board_groups

        return board_groups.list_groups(pcb_path)

    def propose_decoupling_placement(pcb_path: str, capacitors: list[str] | None = None, power_nets: list[str] | None = None,
                                     seed: int = 0, timeout_seconds: int = 300, output_dir: str | None = None) -> dict:
        from boardproof import krt_decoupling_placement

        return krt_decoupling_placement.propose_decoupling_placement(pcb_path, capacitors, power_nets, seed, timeout_seconds, output_dir)

    def confirm_decoupling_placement(pcb_path: str, revision_token: str) -> dict:
        from boardproof import krt_decoupling_placement

        result = krt_decoupling_placement.confirm_decoupling_placement(pcb_path, revision_token)
        output = result.get("output_pcb")
        if isinstance(output, str):  # the gate field marks the source and the revision
            return {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    def propose_passive_placement(
        pcb_path: str,
        passives: list[str],
        max_distance_mm: float = PASSIVE_DEFAULT_MAX_DISTANCE_MM,
        clearance_mm: float = PASSIVE_DEFAULT_CLEARANCE_MM,
        power_nets: list[str] | None = None,
        output_dir: str | None = None,
    ) -> dict:
        from boardproof import passive_placement

        return passive_placement.propose_passive_placement(pcb_path, passives, max_distance_mm, clearance_mm, power_nets, output_dir)

    def confirm_passive_placement(pcb_path: str, revision_token: str) -> dict:
        from boardproof import passive_placement

        return _named_revision(passive_placement.confirm_passive_placement(pcb_path, revision_token), pcb_path)

    def propose_reference_text_placement(
        pcb_path: str, refs: list[str] | None = None, output_dir: str | None = None,
        clearance_mm: float = reference_text_placement.DEFAULT_CLEARANCE_MM,
        show_hidden: bool = False, allow_rotate: bool = False,
    ) -> dict:
        from boardproof import reference_text_placement

        return reference_text_placement.propose_reference_text_placement(
            pcb_path, refs, output_dir, clearance_mm, show_hidden=show_hidden, allow_rotate=allow_rotate)

    def confirm_reference_text_placement(pcb_path: str, revision_token: str) -> dict:
        from boardproof import reference_text_placement

        return _named_revision(reference_text_placement.confirm_reference_text_placement(pcb_path, revision_token), pcb_path)

    def propose_connector_pin_labels(
        pcb_path: str, refs: list[str] | None = None, schematic_path: str | None = None, output_dir: str | None = None,
        clearance_mm: float = connector_pin_labels.DEFAULT_CLEARANCE_MM, text_height_mm: float | None = None,
        text_thickness_mm: float | None = None, pin_map: list[dict] | None = None,
    ) -> dict:
        return connector_pin_labels.propose_connector_pin_labels(
            pcb_path, refs, schematic_path, output_dir, clearance_mm, text_height_mm, text_thickness_mm, pin_map)

    def confirm_connector_pin_labels(pcb_path: str, revision_token: str) -> dict:
        return _named_revision(connector_pin_labels.confirm_connector_pin_labels(pcb_path, revision_token), pcb_path)

    def propose_board_texts(pcb_path: str, items: list[dict], output_dir: str | None = None) -> dict:
        from boardproof import board_texts

        return board_texts.propose_board_texts(pcb_path, items, output_dir)

    def confirm_board_texts(pcb_path: str, revision_token: str) -> dict:
        from boardproof import board_texts

        return _named_revision(board_texts.confirm_board_texts(pcb_path, revision_token), pcb_path)

    def propose_board_title_block(
        pcb_path: str, fields: dict | None = None, copy_from_root_sheet: bool = False, schematic_path: str | None = None,
        output_dir: str | None = None,
    ) -> dict:
        from boardproof import board_title_block

        return board_title_block.propose_board_title_block(pcb_path, fields, copy_from_root_sheet, schematic_path, output_dir)

    def confirm_board_title_block(pcb_path: str, revision_token: str) -> dict:
        from boardproof import board_title_block

        return _named_revision(board_title_block.confirm_board_title_block(pcb_path, revision_token), pcb_path)

    def propose_testpoint_placement(pcb_path: str, testpoints: list[str] | None = None, nets: list[str] | None = None, output_dir: str | None = None,
                                    locked: bool = False) -> dict:
        from boardproof import testpoint_placement

        return testpoint_placement.propose_testpoint_placement(pcb_path, testpoints, nets, output_dir, locked=locked)

    def confirm_testpoint_placement(pcb_path: str, revision_token: str, width_paths: dict | None = None) -> dict:
        from boardproof import testpoint_placement

        return _named_revision(testpoint_placement.confirm_testpoint_placement(pcb_path, revision_token, width_paths), pcb_path)

    def score_part_rotations(pcb_path: str, parts: list[str] | None = None, rotations: list[float] | None = None,
                             placements: list[dict] | None = None, plane_nets: list[str] | None = None,
                             detail: bool = False) -> dict:
        from boardproof import part_rotation_score

        frame: dict = {"origin_mm": [0.0, 0.0]}
        if Path(pcb_path).is_file():  # a missing file is reported by the score itself
            try:
                frame, problem = _outline_frame(pcb_path)
            except Exception as exc:  # noqa: BLE001 - the message names the file or token
                return {"status": "error", "reason": f"could not read the board: {exc}"}
            if problem is not None and placements is not None:
                return {"status": "error", "reason": f"{problem}: the positions in placements have no known origin", **frame}
        result = part_rotation_score.score_part_rotations(
            pcb_path, parts, rotations, placements, plane_nets, detail, origin_mm=tuple(frame["origin_mm"]))
        return {**result, **frame}

    @_with_frame
    def propose_autoplacement(
        pcb_path: str, refs: list[str] | None = None, edge_clearance_mm: float = 0.5, spacing_mm: float = 2.0,
        check_copper: bool = True, detail: bool = False,
    ) -> dict:
        """Propose an automated placement for a set of footprints (or all
        footprints on the board if refs is omitted). Returns a proposal +
        revision_token -- does NOT write to the board. Call
        confirm_autoplacement(revision_token) to actually apply it.
        Coordinates are BOARD-LOCAL millimetres: local (0,0) is the top-left corner of the
        bounding box of the Edge.Cuts outline (arc bulges and circles included); the
        tool refuses an outline it cannot read exactly (a curve, an arc inside a
        polygon, a legacy arc without a mid point, Edge.Cuts graphics inside a footprint,
        a malformed or unsupported Edge.Cuts item); without any outline coordinates are
        page coordinates and the proposal packs rows starting at (0, 0), 50 mm wide.

        With an outline, the outline must be one axis-aligned rectangle (one gr_rect or four
        closing gr_line, each corner optionally replaced by a quarter-circle gr_arc; anything
        else is refused as outline_not_rectangular, nothing proposed; rounded corners and slots
        are obstacles):
        every proposed courtyard lies inside it, at least edge_clearance_mm (default 0.5) from
        its edge, and at least spacing_mm (default 2) from every other courtyard. Footprints
        that are not in refs stay where they are and are obstacles; a locked footprint is
        never proposed to move (it is listed in locked_skipped) and is an obstacle too. Parts
        that fit nowhere refuse the whole proposal as does_not_fit, naming them. A proposal
        keeps each footprint's rotation.

        Placement quality is a best-effort heuristic (first-fit row packing by courtyard
        size, lowest then leftmost free position, not a real simulated-annealing solver). Always requires
        the checkpoint per docs/ARCHITECTURE.md's human-in-the-loop policy for
        autoplacement output -- never trust this without review. A footprint on the board with neither courtyard nor pad (a logo) is listed under not_measured and left out of the collision check; that check says nothing about it. Naming such a footprint in refs is
        refused as footprint_unmeasurable.
        """

        for name, value in (("edge_clearance_mm", edge_clearance_mm), ("spacing_mm", spacing_mm)):
            if not placement_anchor._finite(value) or value < 0:
                return {"status": "error", "code": "invalid_argument", "reason": f"{name} must be a finite number >= 0, got {value!r}"}
        path = Path(pcb_path)
        if not path.exists():
            return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
        state, refusal = checkpoint.bind_project(path)  # before anything is read
        if refusal is not None:
            return refusal
        try:
            board = write_layer.load_pcb(path)
        except Exception as exc:  # noqa: BLE001
            return {"status": "incomplete", "reason": f"failed to load board: {exc}"}
        try:
            root = write_layer.load(path)  # the one raw tree of the checks, only read
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "code": "unreadable_geometry", "reason": f"{exc}: nothing was proposed"}
        refusal = _frame_gate(root, board, strict=True)
        if refusal is not None:
            return refusal
        frame = _outline_frame(root)[0]  # nothing is written here, so it holds for every answer below
        try:
            not_measured = []
            parts = placement_anchor.read_parts(root, unmeasured=not_measured)
            outline, problem = placement_anchor.outline_rect(root)
        except Exception as exc:  # noqa: BLE001
            return {**frame, "status": "error", "code": "unreadable_geometry", "reason": f"{exc}: nothing was proposed"}
        if problem is not None:
            return {**frame, "status": "error", "code": "outline_not_rectangular", "reason": f"{_not_a_rectangle(root, problem)}: nothing was proposed"}

        by_ref: dict[str, list[placement_anchor.Part]] = {}
        for part in parts:
            by_ref.setdefault(part.reference, []).append(part)
        target_refs = list(dict.fromkeys(refs)) if refs is not None else [p.reference for p in parts if p.reference]
        # without refs the footprints with no reference go in too, so that a test point among them is named
        target_refs, left = _split_test_points(root, target_refs if refs is not None else [p.reference for p in parts])
        unreferenced: list[placement_anchor.Part] = []  # they cannot be asked for by name, so they are told (issue 836)
        if refs is None:
            unreferenced = by_ref.get("", []) if "" in target_refs else []
            target_refs = [r for r in dict.fromkeys(target_refs) if r]
        if left and not target_refs:
            return {**frame, **_too_few(left, "there is no footprint to place")}
        if not target_refs:
            return {**frame, "status": "error", "reason": "no footprints to place"}
        if named := [r for r in target_refs if r in not_measured]:
            return {**frame, "status": "error", "code": "footprint_unmeasurable", "not_measured": sorted(not_measured),
                    "reason": f"{named} have no courtyard and no pad to measure: nothing was proposed"}
        missing = [r for r in target_refs if r not in by_ref]
        if missing:
            return {**frame, "status": "error", "reason": f"unknown references: {missing}"}
        doubled = [r for r in target_refs if len(by_ref[r]) > 1]
        if doubled:
            return {**frame, "status": "error", "code": "ambiguous_reference",
                    "reason": f"several footprints carry the reference(s) {doubled}: nothing was proposed"}
        locked_skipped = [r for r in target_refs if by_ref[r][0].locked]
        movable = [r for r in target_refs if not by_ref[r][0].locked]
        if not movable:
            return {**frame, "status": "error", "code": "all_locked", "locked_skipped": locked_skipped, **left,
                    "reason": "every requested footprint is locked: nothing to place"}

        origin = outline.origin if outline is not None else (0.0, 0.0)

        def local(box: placement_anchor.Box) -> placement_anchor.Box:
            return placement_anchor.shift(box, -origin[0], -origin[1])

        sizes = [(r, by_ref[r][0].box[2] - by_ref[r][0].box[0], by_ref[r][0].box[3] - by_ref[r][0].box[1]) for r in movable]
        if outline is not None:
            x0, y0, x1, y1 = local(outline.box)
            region = (x0 + edge_clearance_mm, y0 + edge_clearance_mm, x1 - edge_clearance_mm, y1 - edge_clearance_mm)
            if region[2] <= region[0] or region[3] <= region[1]:
                return {**frame, "status": "error", "code": "does_not_fit", "reason": "edge_clearance_mm leaves no room inside the outline"}
        else:
            region = (0.0, 0.0, max(50.0, *(w for _, w, _ in sizes)), float("inf"))
        moving = set(movable)
        blocked = [(local(p.box), p.sides()) for p in parts if p.reference not in moving]
        if outline is not None:  # slots (issue 132) are missing material on both sides of the board
            blocked += [(local(cut), {"front", "back"}) for cut in outline.cutouts]
        centres, unplaced = placement_anchor.pack(
            sizes, region, blocked, {r: by_ref[r][0].sides() for r in movable}, spacing_mm
        )
        if unplaced:
            return {
                **frame, "status": "error", "code": "does_not_fit", "unplaced": unplaced, "locked_skipped": locked_skipped, **left,
                "reason": (f"{unplaced} fit nowhere inside {[round(v, 3) for v in region]} (local mm) with "
                           f"spacing_mm={spacing_mm} around the footprints that stay: nothing was proposed"),
            }

        proposed: dict[str, tuple[float, float, float]] = {}
        new_boxes: dict[str, placement_anchor.Box] = {}
        for ref in movable:
            part = by_ref[ref][0]
            bx, by = (part.box[0] + part.box[2]) / 2 - origin[0], (part.box[1] + part.box[3]) / 2 - origin[1]
            dx, dy = centres[ref][0] - bx, centres[ref][1] - by
            ax, ay = part.at[0] - origin[0] + dx, part.at[1] - origin[1] + dy
            proposed[ref] = (round(ax, 6), round(ay, 6), part.angle)
            new_boxes[ref] = placement_anchor.shift(part.box, round(dx, 6), round(dy, 6))
        # the proposal is measured again on its own boxes before it is offered
        if outline is not None and any(not placement_anchor.inside(local(b), region) for b in new_boxes.values()):
            return {**frame, "status": "error", "code": "internal_check_failed", "reason": "a proposed courtyard lies outside the region: nothing was proposed"}
        if placement_anchor.collisions(new_boxes, parts, path):
            return {**frame, "status": "error", "code": "internal_check_failed", "reason": "proposed courtyards overlap: nothing was proposed"}

        posed = _posed_or_none(path, root, {r: (_nm(x + origin[0]), _nm(y + origin[1]), a) for r, (x, y, a) in proposed.items()})
        copper = decoupling_copper.of_change(path, root, posed, set(proposed), check=check_copper, detail=detail)
        _evict_stale_pending_placements()
        token = checkpoint.register_token(uuid.uuid4().hex, "placement", time.time, _PENDING_PLACEMENT_TTL_SECONDS)
        _PENDING_PLACEMENTS[token] = (pcb_path, proposed, time.time() + _PENDING_PLACEMENT_TTL_SECONDS, state)
        return {
            **copper,
            "status": decoupling_copper.INCOMPLETE if decoupling_copper.damaged(copper) else "pending_confirmation",
            "revision_token": token,
            **_picture_call(pcb_path, proposal=token),
            "proposed_positions": {ref: {"x": x, "y": y, "rotation": r} for ref, (x, y, r) in proposed.items()},
            "locked_skipped": locked_skipped,
            **left,
            **({"without_reference_not_placed": {"count": len(unreferenced), "at_mm": [
                [round(p.at[0] - origin[0], 6), round(p.at[1] - origin[1], 6)] for p in unreferenced[:20]]}} if unreferenced else {}),
            "not_measured": sorted(not_measured),
            "inside_outline": outline is not None,
            "region_mm": [round(v, 6) for v in region] if outline is not None else None,
            "note": "heuristic first-fit packing, not a real autoplacer -- review before confirming, per docs/ARCHITECTURE.md's human-in-the-loop policy for autoplacement output",
            **frame,
        }

    def confirm_autoplacement(revision_token: str, check_copper: bool = True, detail: bool = False) -> dict:
        """Apply a previously proposed autoplacement by its revision_token.
        Consumes the token -- a second confirm with the same token fails.
        Takes references and works on relative offsets (no coordinates are passed in); it
        reports local positions, relative to origin_mm (see frame in the result).

        Before writing it measures the proposal again against the board as it is now: a
        footprint that is locked since, has another rotation, no longer fits inside the
        outline or would overlap another courtyard refuses the call (proposal_stale or
        locked_footprint) and the token stays valid. It also refuses (proposal_stale: propose again) when the
        board or another project file changed since the propose read it, .kicad_prl apart, and for a board that is
        a symbolic link (linked_board). Only each footprint's (at x y) is
        written; the reloaded file must hold exactly those positions and nothing else changed,
        else write_not_verified and the board is untouched.
        A footprint on the board with neither courtyard nor pad (a logo) is listed under not_measured and left out of the collision check; that check says nothing about it.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """

        _evict_stale_pending_placements()
        entry = _PENDING_PLACEMENTS.get(revision_token)  # consumed only once the board is safe
        if entry is None:
            return {"status": "error", "reason": checkpoint.no_proposal_reason(revision_token, "placement")}
        pcb_path, proposed, _, state = entry

        path = Path(pcb_path)
        fields: dict = {}
        if os.path.islink(path):  # before the board behind the link is judged
            return checkpoint.binding_refusal(path, state)
        try:
            board = write_layer.load_pcb(path)
            root = write_layer.load(path)  # the one raw tree of the checks, only read; write_positions reads its own
            refusal = _frame_gate(root, board, strict=True)
            if refusal is not None:
                return refusal
            fields = _outline_frame(root)[0]
            not_measured = []
            parts = placement_anchor.read_parts(root, unmeasured=not_measured)
            outline, problem = placement_anchor.outline_rect(root)
            if problem is not None:
                return {"status": "error", "code": "outline_not_rectangular", "reason": f"{_not_a_rectangle(root, problem)}: nothing was moved", **fields}
            origin = outline.origin if outline is not None else (0.0, 0.0)
            by_ref = {p.reference: p for p in parts}
            problems: list[str] = []
            targets: dict[str, tuple[float, float]] = {}
            boxes: dict[str, placement_anchor.Box] = {}
            locked_now = False
            for ref, (x, y, rotation) in proposed.items():
                part = by_ref.get(ref)
                if part is None:
                    problems.append(f"{ref} is no longer on the board")
                    continue
                if sum(p.reference == ref for p in parts) > 1:
                    problems.append(f"several footprints carry the reference {ref} now")
                    continue
                if part.locked:
                    locked_now = True
                    problems.append(f"{ref} is locked now")
                    continue
                if abs(part.angle - rotation) > 1e-9:
                    problems.append(f"{ref} has another rotation than at the proposal")
                    continue
                target = (_nm(x + origin[0]), _nm(y + origin[1]))
                targets[ref] = target
                boxes[ref] = placement_anchor.shift(part.box, target[0] - part.at[0], target[1] - part.at[1])
                if outline is not None and not placement_anchor.inside(boxes[ref], outline.box):
                    problems.append(f"{ref} would lie outside the outline")
                if outline is not None and any(placement_anchor.overlap(boxes[ref], cut) for cut in outline.cutouts):
                    problems.append(f"{ref} would overlap a slot of the outline")
            if not problems:
                overlaps = placement_anchor.collisions(boxes, parts, path)
                if overlaps:
                    problems.append("courtyards would overlap: " + str(overlaps[:5]))
            if problems:
                return {"status": "error", "code": "locked_footprint" if locked_now else "proposal_stale",
                        "reason": "the board changed since the proposal: " + "; ".join(problems) + "; nothing was moved. Propose again.",
                        **fields}
            if (stale := checkpoint.binding_refusal(path, state)) is not None:  # after the checks that name a footprint
                return {**stale, **fields}
            write_layer.check_writable(path)  # before the token is spent: closing KiCad makes it usable again
            _PENDING_PLACEMENTS.pop(revision_token, None)
            try:
                placement_anchor.write_positions(path, targets)
            except placement_anchor.NotVerified as exc:
                _PENDING_PLACEMENTS[revision_token] = entry
                return {**_not_verified(exc), **fields}
        except Exception as exc:  # noqa: BLE001
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                _PENDING_PLACEMENTS[revision_token] = entry  # nothing was written: the token stays valid
                return locked
            return {"status": "incomplete", "reason": f"failed to apply proposal: {exc}", **(fields or _frame_fields(path))}
        copper = decoupling_copper.of_change(path, root, _raw_or_none(path), set(proposed),
                                             check=check_copper, detail=detail)
        return {**copper, "status": decoupling_copper.INCOMPLETE if decoupling_copper.damaged(copper) else "confirmed",
                "applied": list(proposed.keys()), "not_measured": sorted(not_measured), **_frame_fields(path)}  # the file as written

    @_fail_closed
    @_with_frame
    @_error_on_failure
    def propose_placement_optimization(pcb_path: str, seed: int = 0, timeout_seconds: int = 300, detail: bool = False,
                                       check_copper: bool = True) -> dict:
        """Propose new poses (position and angle) for the unlocked footprints from an external placer, the
        KiCadRoutingTools place_simple script, run as a subprocess on a throw-away copy of the board under a
        timeout with the given seed (the same board and seed give the same poses). Only the poses are read
        back, from the raw (at x y angle) tokens of the copy's output board; that board is never adopted and
        the board file is not changed. Locked footprints are never moved: they are left out and listed in
        locked_skipped. The placer's own claims of legality are not trusted: before offering a proposal the
        tool measures each proposed courtyard against the outline and the other courtyards and refuses the
        proposal, listing the problems, when one is outside the outline or overlaps another (try another seed).
        Returns a proposal with a revision_token (poses are BOARD-LOCAL millimetres, the frame of
        propose_autoplacement). Call confirm_placement_optimization to apply it, then run pcb_check_placement
        and pcb_run_drc on the board. Unavailable (status error, code placer_unavailable) when the script, the
        pinned KiCadRoutingTools version (never older than 0.23.7) or numpy, scipy or shapely are missing;
        the answer's placer block names the KiCadRoutingTools version that ran.
        """
        import tempfile

        from boardproof.routers import kicad_placer_tools
        from boardproof.routers.kicad_routing_tools import KicadRoutingToolsError
        from boardproof.toolsets.routing import _trial_copy

        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**31:
            return {"status": "error", "code": "invalid_argument", "reason": f"seed must be an integer from 0 to 2147483647, got {seed!r}"}
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 10 <= timeout_seconds <= 1800:
            return {"status": "error", "code": "invalid_argument", "reason": f"timeout_seconds must be an integer from 10 to 1800, got {timeout_seconds!r}"}
        path = Path(pcb_path)
        if not path.is_file():
            return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
        state, refusal = checkpoint.bind_project(path)  # before anything is read
        if refusal is not None:
            return refusal
        locked_now = _locked_references(path)  # fail closed before the run if the lock state cannot be read
        if (problem := kicad_placer_tools.placer_problem()) is not None:
            return {"status": "error", "code": "placer_unavailable", "reason": problem}
        try:
            board = write_layer.load_pcb(path)
        except Exception as exc:  # noqa: BLE001
            return {"status": "incomplete", "reason": f"failed to load board: {exc}"}
        root = write_layer.load(path)
        if (refusal := _frame_gate(root, board, strict=True)) is not None:
            return refusal
        parts = placement_anchor.read_parts(root)
        outline, outline_problem = placement_anchor.outline_rect(root)
        if outline_problem is not None:
            return {"status": "error", "code": "outline_not_rectangular", "reason": f"{_not_a_rectangle(root, outline_problem)}: nothing was proposed"}
        refs = [p.reference for p in parts]
        if not refs:
            return {"status": "error", "reason": "no footprints to place"}
        if len(set(refs)) != len(refs):
            return {"status": "error", "code": "ambiguous_reference",
                    "reason": "several footprints carry the same reference: nothing was proposed"}
        origin = outline.origin if outline is not None else (0.0, 0.0)
        by_ref = {p.reference: p for p in parts}

        others, left = _split_test_points(root, refs)
        if left and not others:
            return _too_few(left, "there is no footprint to place")

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            try:
                trial = _trial_copy(path, tmp / "in")
                if left:
                    kicad_placer_tools.hold_test_points(trial)
                run = kicad_placer_tools.run_place_simple(trial, tmp / "run", refs, seed=seed, timeout=timeout_seconds)
                delta = kicad_placer_tools.placement_delta(trial, run["output_pcb"])
            except (KicadRoutingToolsError, ValueError) as exc:
                return {"status": "error", "reason": f"place_simple failed: {exc}; nothing was proposed"}
            report = run.get("report") if isinstance(run.get("report"), dict) else {}
        elapsed = run.get("elapsed_s")
        locked_skipped = sorted(r for r in delta if r in locked_now)
        delta = {r: v for r, v in delta.items() if r not in locked_now and r in others}
        base = {"seed": seed, "locked_skipped": locked_skipped, **left, "placer": {"script": "place_simple", "elapsed_s": elapsed, "router_version": run.get("router_version")}}
        if not delta:
            return {"status": "complete", "changed": False, "proposed_positions": {}, **base,
                    "reason": "the placer left every unlocked footprint where it is"
                              + (" (locked footprints were left out)" if locked_skipped else "")}
        turned = {r: placement_anchor.posed(by_ref[r], (x, y), a) for r, (x, y, a) in delta.items()}
        new_boxes = {r: p.box for r, p in turned.items()}
        problems = [f"{r} would lie outside the outline" for r, b in new_boxes.items()
                    if outline is not None and not placement_anchor.inside(b, outline.box)]
        problems += [f"{r} would overlap a slot of the outline" for r, b in new_boxes.items()
                     if outline is not None and any(placement_anchor.overlap(b, cut) for cut in outline.cutouts)]
        problems += [f"courtyards of {placement_anchor.pair_text(c)} would overlap" for c in placement_anchor.collisions(new_boxes, [turned.get(p.reference, p) for p in parts], path)]
        if problems:
            return {"status": "error", "code": "placer_result_illegal", "problems": problems, **base,
                    "reason": "the placer's poses fail this tool's own measurement (its own legality claim is not trusted): "
                              + "; ".join(problems[:8]) + "; nothing was proposed, another seed may give other poses"}
        proposed = {r: (round(x - origin[0], 6), round(y - origin[1], 6), round(a, 6)) for r, (x, y, a) in delta.items()}
        _evict_stale_pending_placements()
        token = checkpoint.register_token(uuid.uuid4().hex, "placement", time.time, _PENDING_PLACEMENT_TTL_SECONDS)
        _PENDING_PLACEMENTS[token] = (pcb_path, proposed, time.time() + _PENDING_PLACEMENT_TTL_SECONDS, state)
        copper = decoupling_copper.of_change(path, root, _posed_or_none(path, root, {r: delta[r] for r in proposed}),
                                             set(proposed), check=check_copper, detail=detail)
        reported_illegal = report.get("illegal") if isinstance(report.get("illegal"), list) else []
        moved_refs = set(proposed)
        collision = placement_anchor.collision_fields(placement_anchor.collision_report(
            root, lambda blind: [turned.get(p.reference, p)
                                 for p in placement_anchor.read_parts(root, unmeasured=blind)], moved_refs, path), detail)
        return {
            **copper,
            "status": decoupling_copper.INCOMPLETE if decoupling_copper.damaged(copper) else "pending_confirmation",
            **collision,
            "revision_token": token,
            **_picture_call(pcb_path, proposal=token),
            "changed": True,
            "proposed_positions": {r: {"x": x, "y": y, "rotation": a} for r, (x, y, a) in proposed.items()},
            "previous_positions": {r: {"x": round(by_ref[r].at[0] - origin[0], 6), "y": round(by_ref[r].at[1] - origin[1], 6),
                                       "rotation": by_ref[r].angle} for r in proposed},
            "footprints_moved": len(proposed),
            "placer_reported_illegal": reported_illegal[:_MAX_REPORTED_ILLEGAL],
            "placer_reported_illegal_count": len(reported_illegal),
            **base,
            "warning": (
                "A proposal from an external placer (KiCadRoutingTools place_simple); its own legality claim is not "
                "trusted. This tool measured the courtyards against the outline and each other, which is not the "
                "acceptance gate. Call confirm_placement_optimization with this revision_token to apply it, then run "
                "pcb_check_placement and pcb_run_drc. Only a verify_board PASS is a verdict on the board."),
        }

    @_fail_closed
    def confirm_placement_optimization(revision_token: str, detail: bool = False, check_copper: bool = True) -> dict:
        """Apply a previously proposed placement optimization by its revision_token. Consumes the token. Measures
        the proposal again against the board as it is now (a footprint locked since, outside the outline,
        in a slot or overlapping another courtyard refuses the call, the token stays valid; so does a board or
        another project file changed since the propose read it, .kicad_prl apart (proposal_stale: propose again), and
        a board that is a symbolic link is refused as linked_board), writes each
        footprint's position and angle (pad, text and property angles turn with it) and checks the reloaded
        file, then reports kicad-cli DRC counts before and after as measurements (drc_before, drc_after).
        Those two runs are not the acceptance gate.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof.toolsets.routing import GATE_NOTE

        _evict_stale_pending_placements()
        entry = _PENDING_PLACEMENTS.get(revision_token)
        if entry is None:
            return {"status": "error", "reason": checkpoint.no_proposal_reason(revision_token, "placement")}
        pcb_path, proposed, _, state = entry
        path = Path(pcb_path)
        fields = _frame_fields(path)
        if os.path.islink(path):  # before the board behind the link is judged
            return checkpoint.binding_refusal(path, state)
        try:
            board = write_layer.load_pcb(path)
            root = write_layer.load(path)
            if (refusal := _frame_gate(root, board, strict=True)) is not None:
                return refusal
            parts = placement_anchor.read_parts(root)
            outline, problem = placement_anchor.outline_rect(root)
            if problem is not None:
                return {"status": "error", "code": "outline_not_rectangular", "reason": f"{_not_a_rectangle(root, problem)}: nothing was moved", **fields}
            origin = outline.origin if outline is not None else (0.0, 0.0)
            by_ref = {p.reference: p for p in parts}
            problems: list[str] = []
            targets: dict[str, tuple[float, float, float]] = {}
            boxes: dict[str, placement_anchor.Box] = {}
            turned: dict[str, placement_anchor.Part] = {}
            locked_refs = False
            for ref, (x, y, rotation) in proposed.items():
                part = by_ref.get(ref)
                if part is None:
                    problems.append(f"{ref} is no longer on the board")
                elif sum(p.reference == ref for p in parts) > 1:
                    problems.append(f"several footprints carry the reference {ref} now")
                elif part.locked:
                    locked_refs = True
                    problems.append(f"{ref} is locked now")
                else:
                    targets[ref] = (_nm(x + origin[0]), _nm(y + origin[1]), rotation)
                    turned[ref] = placement_anchor.posed(part, targets[ref][:2], rotation)
                    boxes[ref] = turned[ref].box
                    if outline is not None and not placement_anchor.inside(boxes[ref], outline.box):
                        problems.append(f"{ref} would lie outside the outline")
                    if outline is not None and any(placement_anchor.overlap(boxes[ref], cut) for cut in outline.cutouts):
                        problems.append(f"{ref} would overlap a slot of the outline")
            if not problems and (overlaps := placement_anchor.collisions(boxes, [turned.get(p.reference, p) for p in parts], path)):
                problems.append("courtyards would overlap: " + str(overlaps[:5]))
            if problems:
                return {"status": "error", "code": "locked_footprint" if locked_refs else "proposal_stale",
                        "reason": "the board changed since the proposal: " + "; ".join(problems) + "; nothing was moved. Propose again.",
                        **fields}
            write_layer.check_writable(path)  # before the token is spent: closing KiCad makes it usable again
            drc_before = _drc_counts(path, root)
            if (stale := checkpoint.binding_refusal(path, state)) is not None:  # as late as it can be: after that DRC
                return {**stale, **fields}
            _PENDING_PLACEMENTS.pop(revision_token, None)
            try:
                placement_anchor.write_poses(path, targets)
            except placement_anchor.PoseRefused as exc:
                _PENDING_PLACEMENTS[revision_token] = entry
                return {"status": "error", "code": "pose_refused", "problems": exc.problems, "reason": str(exc), **fields}
            except placement_anchor.NotVerified as exc:
                _PENDING_PLACEMENTS[revision_token] = entry
                return {**_not_verified(exc), **fields}
        except Exception as exc:  # noqa: BLE001
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                _PENDING_PLACEMENTS[revision_token] = entry  # nothing was written: the token stays valid
                return locked
            return {"status": "incomplete", "reason": f"failed to apply proposal: {exc}", **fields}
        after_root = _raw_or_none(path)  # one read of the written file for both reports
        collision = placement_anchor.collision_fields(
            placement_anchor.collision_report(root, after_root, set(proposed), path), detail)
        copper = decoupling_copper.of_change(path, root, after_root, set(proposed),
                                             check=check_copper, detail=detail)
        drc_after = _drc_counts(path, after_root)
        damaged = decoupling_copper.damaged(copper) or "net_warning" in drc_after
        why = {"reason": f"drc_after: {drc_after['net_warning']}"} if "net_warning" in drc_after else {}
        return {**copper, "status": decoupling_copper.INCOMPLETE if damaged else "confirmed", **why,
                "applied": list(proposed.keys()), **collision, "drc_before": drc_before,
                "drc_after": drc_after, "note": GATE_NOTE, **fields}

    mcp.add_tool(
        place_footprints,
        name="place_footprints",
        description=("Place or move a batch of footprints on a board in one call (add new ones with a library_id, move existing ones by reference; spec keys: reference, library_id, x, y, rotation, layer, side, value; side front or back flips an existing footprint that is on the other side as KiCad's own flip does, about its position and then to x, y: with rotation it ends at that angle, without at 180 minus its old one (the flipped list gives it), one already on that side is only moved, tracks and vias stay, a footprint with a token whose flip is not proven refuses the whole call as flip_unsupported, and the pads (position, rotation, side, net) are read back before the file is replaced, and a mismatch leaves the board untouched; all specs are checked first, and an unknown key, a reference, library_id or value that is no text, a reference named twice, or a layer (without side), library_id or value that differs from the existing footprint's own refuses the whole call by name, nothing written: this tool does not swap a footprint or change its value, and it adds a new one on F.Cu only (flip it with a second call); a locked footprint is refused per spec; where several footprints share the reference, the first one in the file moves. " + _EDGE_RULE + " The answer carries counts (placed_count, moved_count, rotation_kept_count) and every error; the optional detail=true adds the lists placed, moved and rotation_kept, which a partial or error answer always carries. " + placement_anchor.COLLISION_NOTE + " The first 20 collisions are listed with collisions_count (collisions_truncated when more); detail=true lists every one, and a partial answer always does." + " " + _FRAME_RULE + " " + write_layer.LOCK_SENTENCE + " " + _COPPER_RULE),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        score_part_rotations,
        name="score_part_rotations",
        description=ROTATION_SCORE_SENTENCE,
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        lock_footprints,
        name="lock_footprints",
        description=("Lock or unlock a batch of footprints (the raw (locked yes) token KiCad shows as a lock). The placement tools never move a locked footprint: place_footprints, propose_autoplacement and propose_placement_optimization skip or refuse it, and confirm_autoplacement and confirm_placement_optimization refuse a proposal for one locked since. Nothing else on the board changes. The answer carries changed_count and unchanged_count; the optional detail=true adds the lists changed and unchanged." + " " + write_layer.LOCK_SENTENCE),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        list_footprint_groups,
        name="list_footprint_groups",
        description="List the KiCad groups of a board with their members: footprint references (and the locked ones), nested groups, other members by kind, and member uuids that match nothing. Where several footprints share a reference, which names the member by copy (its number among them in file order), uuid and at_page_mm. Reads the raw file; writes nothing. A plain move of one footprint does not move its group.",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_reference_text_placement,
        name="propose_reference_text_placement",
        description=(
            "Dry run: move footprint silkscreen text (reference designators, values, other fields, free text) to free positions so "
            "that KiCad's silk_overlap, silk_over_copper and silk_edge_clearance findings on it go away. Leave refs out for every "
            "visible footprint text such a finding names; give refs to look at only those footprints' Reference texts and move the "
            "ones closer than clearance_mm (default 0.15) to a mask opening, other silk or the board edge. Fields go to the nearest "
            "free slot around their footprint; free text (a pin label, a polarity mark) is nudged by at most 0.5 mm. After placing "
            "texts sequentially, a bounded relocation pass tries moving a single blocking label to another free slot so an otherwise "
            "unplaced text fits (this reduces order sensitivity but is not a global optimum). A board text whose "
            "length can differ elsewhere (a date, a path, a TrueType face not proven installed here, on Windows every one) keeps its line across the board free of moves, "
            "and a text in that line is in not_placed with that board text named; one that may have any size does so for its whole layer. By default only the position "
            "changes: never the size, angle, layer or visibility, never a footprint, board-level text or copper. With show_hidden=true, hidden Reference texts on a silk "
            "layer are also unhidden and placed (hidden references on other layers stay untouched); with allow_rotate=true, field texts also try the perpendicular "
            "(+90 degree) angle when no spot at the original angle is free and clear of other courtyards. Runs KiCad's DRC "
            "on a scratch copy before and after (about 5 to 20 s a run) and gives up any position it objects to. Returns moved (old "
            "and new footprint-local (at x y), plus angle_before/angle_after when rotated and shown=true when unhidden; over_courtyard_of names a part the text now lies over), already_clear, not_placed with the reason (such a text stays where it is), "
            "references (the hidden, those on another layer, the missing or unannotated), not_measured, and drc: before, after, removed and new "
            "findings; without_footprint_text counts those that moving text cannot clear, cut_off_at_kicads_cap the types KiCad stops "
            "listing at 199 or 499 (removed stays exact), ignored_by_the_project the silk checks that are switched off, so their 0 says nothing. "
            "Writes nothing; returns a revision_token for confirm_reference_text_placement when something moves."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_reference_text_placement,
        name="confirm_reference_text_placement",
        description=(
            "Apply a propose_reference_text_placement proposal onto a new board revision (output_pcb; the source stays "
            "untouched): only each moved text's (at x y) changes, plus its angle or hide flag when the proposal included "
            "angle_after or shown=true. Before the revision is moved into place it is reloaded and compared "
            "with the source token by token, and KiCad's DRC runs before and after: a silk finding on a moved text or a new "
            "finding returns ok false and leaves nothing behind. Returns moved and drc (before, after, removed, new). The "
            "revision_token is single use and is refused if the board changed since the proposal. Only a verify_board PASS is a "
            "verdict on a board. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_testpoint_placement,
        name="propose_testpoint_placement",
        description=(
            "Dry run: move test points onto copper their nets already have: a spot on the net's tracks or stored zone fill, on the "
            "side the test point is on (it is never flipped). locked=true has the confirm write the added vias and tracks locked (the test points stay unlocked). Give testpoints (references), or nets (every test point on them), or neither (every "
            "test point: reference TP<digit> or a library id naming TestPoint). A spot keeps the board's own clearances "
            "(net class, custom rules, board minimums, holes, board edge) from other copper and from vias and pads of its own net, stays out of rule areas and out "
            "of other courtyards; pour of other nets does not block, the refill moves it back. Its present position does not matter. Of the free spots those go first where nothing was seen within the "
            "distances of check_testpoint_distances (0.5 mm to exposed copper and pads of other nets for a probe that slips, 0.2 mm of mask to same-net pads of other parts for solder), then the "
            "one with the most room. Each move says in distances what the search saw: seen near (still placed; under_probe_mm and under_solder_mm name what is near), nothing, or not_known (see not_known). "
            "That is judged on the stored board and is no proof that a distance is kept; the confirm measures it. With no "
            "spot on its side but fill of its net on another layer, it gets a through via beside the pad and a short track. Lists moves (from, to, "
            "via, track), already_on_net_copper (left alone), without_room with the reason, refused (locked, grouped, no net, not exactly one plain pad, own rule area, a footprint or pad uuid that another item shares, a name in testpoints that several footprints carry: ambiguous_reference) and "
            "not_measured. Where several footprints share the reference of a test point, its row says which one it is (copy in file order, uuid, at_page_mm "
            "before a move). Use it after routing and a zone refill: it reads the stored fill. Writes nothing; returns a "
            "revision_token for confirm_testpoint_placement when something moves. " + rule_files.SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_testpoint_placement,
        name="confirm_testpoint_placement",
        description=(
            "Apply a propose_testpoint_placement proposal: writes a NEW board revision (output_pcb) with the test points moved and their vias and "
            "tracks added; the original is untouched. " + TESTPOINT_CHECK_SENTENCE + " The answer lists placed, without_room (with those the confirm left out), distances (measured on the written board as check_testpoint_distances does: kept_count, not_kept, unknown; nothing is refused for them), the change of each zone's "
            "fill area and the unconnected items left per net. " + copper_width_compare.WIDTH_PATHS_SENTENCE + " The revision_token is single use and is refused if the board changed since the "
            "proposal. Only a verify_board PASS is a verdict on a board. " + rule_files.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        move_reference_designators_to_layer,
        name="move_reference_designators_to_layer",
        description=("Move a batch of footprints' reference-designator silkscreen TEXT to a different layer (e.g. F.Fab) in one call -- does not change which side the footprint itself is mounted on. refs are references or glob patterns; a name or pattern that matches no reference text refuses the whole call (unknown_reference), and so does a layer that is not a silkscreen, fab or user drawing layer of the board (unfit_layer). A text whose mirroring does not fit the side of the new layer is moved and named in mirroring_does_not_fit, status incomplete. With show_hidden=true, also removes hide flags from those matched reference texts (returns shown_count)." + " " + write_layer.LOCK_SENTENCE),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_autoplacement,
        name="propose_autoplacement",
        description="Propose an automated placement for a set of footprints. Returns a proposal + revision_token; does not modify the board. Call confirm_autoplacement to apply." + " " + _TEST_POINT_RULE + " It is an obstacle. " + _FRAME_RULE + " With an outline (one axis-aligned rectangle, its corners optionally rounded by quarter arcs, else outline_not_rectangular, and the reason says whether place_footprints takes the outline; slots and rounded corners are obstacles) every proposed footprint box (the hull of its courtyard and pads; a custom pad counts by its anchor and its primitives) lies inside it, edge_clearance_mm (default 0.5) from its edge and spacing_mm (default 2) from other boxes; footprints not in refs and locked ones stay and are obstacles (locked_skipped); parts that fit nowhere refuse the proposal as does_not_fit. Without an outline rows start at local (0,0), 50 mm wide. Rotations are kept." + " " + _NOT_MEASURED_RULE + " Naming such a footprint in refs is refused as footprint_unmeasurable." + " " + _COPPER_RULE,
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_autoplacement,
        name="confirm_autoplacement",
        description=("Apply a previously proposed autoplacement by its revision_token. Consumes the token. Measures the proposal again against the board as it is now (a footprint locked since, rotated, outside the outline or overlapping refuses with the token kept) and writes only each footprint's (at x y), which the reloaded file must hold exactly (else the write is refused and the board file is untouched)." + " " + checkpoint.BINDING_SENTENCE + " " + _NOT_MEASURED_RULE + " " + _RELATIVE_RULE + " " + write_layer.LOCK_SENTENCE + " " + _COPPER_RULE),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_placement_optimization,
        name="propose_placement_optimization",
        description=(_TEST_POINT_RULE + " The placer's copy holds it locked and its pads without a net, so its net does not count. Propose new poses (position and angle, board-local mm) for the unlocked footprints from an external placer, KiCadRoutingTools place_simple, run as a subprocess on a throw-away copy under a timeout with a fixed seed (the same board and seed give the same poses). Only the poses are read back from the copy's output board, which is never adopted; the board file is not changed. A locked footprint is never moved: it is left out and listed in locked_skipped. The placer's own legality claim is not trusted: a proposal whose courtyards fall outside the outline or overlap each other is refused with the problems listed (another seed may differ). Returns a proposal with a revision_token. Call confirm_placement_optimization to apply it, then run pcb_check_placement and pcb_run_drc. Unavailable (code placer_unavailable) when place_simple, the pinned KiCadRoutingTools version, numpy, scipy or shapely are missing. Only a verify_board PASS is a verdict on a board." + " " + placement_anchor.COLLISION_NOTE + " The first 20 collisions are listed with collisions_count, every one with detail=true." + " " + _COPPER_RULE),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_placement_optimization,
        name="confirm_placement_optimization",
        description=("Apply a previously proposed placement optimization by its revision_token. Consumes the token. Measures the proposal again against the board as it is now (a footprint locked since, outside the outline, in a slot or overlapping another courtyard refuses with the token kept), writes each footprint's position and angle (pad, text and property angles turn with it; the reloaded file must hold exactly that, else the write is refused and the board file is untouched), then reports kicad-cli DRC counts before and after (drc_before, drc_after) as measurements; those two runs are not the acceptance gate. " + net_propagation.FIGURES_SENTENCE + " Each comparison is one more kicad-cli run with a zone refill, and a net_warning in drc_after makes the status incomplete. Run pcb_check_placement afterwards. Only a verify_board PASS is a verdict on a board." + " " + write_layer.LOCK_SENTENCE + " " + placement_anchor.COLLISION_NOTE + " The first 20 collisions are listed with collisions_count, every one with detail=true." + " " + checkpoint.BINDING_SENTENCE + " " + _COPPER_RULE),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        render_board_placement,
        name="render_board_placement",
        description=(
            "Render a picture to judge a PLACEMENT, as PNGs, one per board side: outline and cut-outs, keepouts, courtyards, pads, "
            "references, pin 1 (a black dot on the pad numbered 1 or A1), without tracks and pours, on a millimetre grid with "
            "figures at the edge. Positions are BOARD-LOCAL millimetres, the frame of place_footprints, so a place read off the "
            "picture can be used as it is; the back side is seen from the front, not mirrored. The connections of each net are "
            "straight lines, the shortest tree between its pads, whether a track is there or not: supply nets (by name, or power_nets) orange, "
            "signals in other colours by net, dashed where one end is on the other side; ground (by name) is left out unless "
            "include_ground or nets names it, and listed in ground_left_out. Marked in red: the supply pads of chips that have capacitors to judge but none near enough, ringed at the "
            "pad with the nearest judged capacitor and its gap (the gaps of check_decoupling_placement seen from the pin; one the "
            "check leaves out by its reference may be nearer, see not_judged. A not-fitted capacitor serves no pad, and one "
            "not proven to go to ground does not clear it; a pad with no fitted capacitor from its net to ground to measure, or "
            "where a near one is not proven, is not ringed but listed), the resistors, "
            "inductors and ferrites check_passive_distance reports over its bound, as a line with the distance, and courtyard "
            "overlaps as place_footprints measures them. A capacitor never gets a red line, because the board does not say "
            "which pin it is meant for: it has a thin dark line to the nearest pad of its net. Every row either check flags is "
            "in far_capacitors or far_passives (shown_as says how) or in no_line with its reason; "
            "supply_pads_without_near_capacitor lists the ringed pads. summary, the first line of the answer, says whether the "
            "pictures are whole and what is missing. numbers: "
            "crossings (lines of different nets that cut each other, counted on the board plane with both sides together; lines "
            "that only touch or run along each other are not counted), length_mm, worst_by_length, worst_by_crossings; ground "
            "counts in none of them. Fewer crossings and shorter lines tend to route better; they prove nothing. "
            "sides picks front or back. nets and parts (names or * ? patterns) pick the lines, the numbers and the marks. "
            "regions [x1, y1, x2, y2] (board-local mm) or tile_mm (a number or [width, height]) with tile_overlap_mm draw parts "
            "of the board, as render_board_routing does (whose numbers are page mm, these are not); the numbers are those of "
            "the whole choice, not of a region. dpi is 50-2400 or \"auto\" (default). "
            "compare_to (a second board or revision) is drawn alike: compare gives its numbers, the difference (this minus the "
            "other), moved, added and removed parts; moved parts have a green box, with a dashed green line from a cross where they stood in the new picture. proposal (the revision_token of "
            "propose_autoplacement or propose_placement_optimization, with its pcb_path) draws the board as the proposal would "
            "leave it, before it is confirmed, and compares it with the board as it is. "
            "What cannot be read or judged makes the answer incomplete, with the pictures that could be drawn: not_read, "
            "not_judged (why a check did not judge everything; no red mark proves nothing), pin_1_not_marked, not_drawn, "
            "no_room_for_reference (of the parts whose middle lies in the picture) and no_room_for_distance per picture. The board is only read. Always returns "
            "authoritative: false. It is no check and proves nothing about correctness. Only verify_board gives a verdict on the board."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_decoupling_placement,
        name="propose_decoupling_placement",
        description=(
            "Dry run: propose new poses (page (at x y angle)) for a collection of decoupling capacitors so each supply pad "
            "sits next to its IC supply pin. Writes nothing; returns a revision_token for confirm_decoupling_placement, "
            "the targets, moved (from, to), grading_before and grading_after per capacitor and supply pad, "
            "not_within_bound_after, ic_changed, not_calculated, seed and placer (script and KiCadRoutingTools version). " + DECOUPLING_PLACEMENT_SENTENCE
            + " Unavailable (code placer_unavailable) when place_simple, the pinned KiCadRoutingTools version, numpy, "
            "scipy or shapely are missing. Only a verify_board PASS is a verdict on a board."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_decoupling_placement,
        name="confirm_decoupling_placement",
        description=(
            "Apply a propose_decoupling_placement proposal onto a new board revision (output_pcb; the source stays untouched): "
            "only the target capacitors' (at x y angle) change, pad and text angles turn with them. The revision is reloaded and "
            "every footprint pose compared with the proposal; only a match is moved into place, a mismatch returns ok false "
            "and writes nothing. The revision_token is single use; a project changed since the proposal is refused "
            "with drift_detected. The result repeats what the proposal found (copper_hits, lost_connections, zone_refill, "
            "copper_check, summary, not_calculated). Run check_decoupling_placement and pcb_check_placement on output_pcb afterwards. Only a "
            "verify_board PASS is a verdict on a board. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_passive_placement,
        name="propose_passive_placement",
        description=(
            "Dry run: where each named passive that check_passive_distance reports far from its pin would go. Writes nothing; "
            "returns a revision_token for confirm_passive_placement, moves (from, to, pin, distance_before_mm, "
            "distance_after_mm), not_moved (each other named part with why), connections_lost, connections, nets_not_compared, "
            "new_warnings, zones_refilled_on_confirm, coverage_gaps, not_measured, not_checked and summary. "
            + PASSIVE_PLACEMENT_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_passive_placement,
        name="confirm_passive_placement",
        description=(
            "Apply a propose_passive_placement proposal onto a new board revision (output_pcb; the source stays untouched). "
            "The named passives' (at x y) change and, on a board with zones, KiCad refills them; the revision is reloaded and "
            "compared with that, and KiCad's DRC and the link comparison run on it again: a mismatch or a finding the proposal "
            "did not have returns ok false and leaves no output. The revision_token is single use; a project changed since the "
            "proposal is refused with drift_detected. The result repeats what the proposal found. Only a verify_board PASS is "
            "a verdict on a board. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_connector_pin_labels,
        name="propose_connector_pin_labels",
        description=(
            "Dry run: silkscreen labels for the pins of named connectors. Give either refs or pin_map. pin_map: your own "
            "labels, a list of {reference, pin, label, net} with exact references; net is the full net name the pin must have "
            "on the board and in the netlist (\"\" for an open pin), label printable ASCII. through (optional) names one "
            "resistor between the pin and net: its symbol is R, R_US, R_Small or R_Small_US with a plain resistance value, "
            "fitted, without variants, and the pin's net holds nothing but the two pins; anything else is not traced. Every "
            "mapped pin that fails and every pin of a mapped connector that the map does not name is in refused by pin and "
            "gets nothing; its earlier label stays, unchecked. Labels from pin_map are not known again by their text: a later "
            "run with refs sets schematic names, and after a new symbol link a run for other connectors removes them "
            "(listed), unless something is refused that they may belong to. With refs the text comes from the schematic: references or "
            "patterns such as \"J*\". Each pad then gets the pin name kicad-cli's netlist gives its pad number, or, when that name "
            "is generic (Pin_1, P1, 1), the net name without its sheet path; source says which. A connector whose reference, "
            "symbol link, footprint, pad nets or stored pin names are missing or differ from the schematic is listed in refused with the "
            "reasons and gets nothing: update the board from the schematic first. A label goes next to its pad on the "
            "footprint's own side (mirrored on the back), clear of pads, vias, mask openings, silk, courtyards and the board edge by "
            "clearance_mm (default 0.15) and nearer to its own pad than to any other; pins without room or without a useful "
            "name are in not_labelled. Text size defaults to the silkscreen minimums (1.0 mm high, 0.15 mm stroke, or the "
            "project's larger ones); smaller is an error. A later run changes only the labels this tool made: it keeps one whose "
            "place is still right, updates one that is not, and removes one whose pin has no name or no room any more or whose "
            "symbol link no footprint has any more. The last kind stays, listed, when a connector was refused or while it still "
            "stands right at the pads of a footprint outside this run (may_belong_to); a connector that got a new link and was "
            "moved away from its old labels can lose them in a run for others and needs its own run for new ones. A locked or grouped label is never "
            "changed, but listed when it is wrong. A board text with a variable, a TrueType face, a knockout or a box counts as KiCad "
            "plots it; when its length can differ elsewhere (a date, a path, a TrueType face not proven installed here, on Windows every one), nothing is placed in its line "
            "across the board, a label there stays, unchecked, with the text named, and so does one whose pin would have room but for such a line or the other labels. "
            "While other silk on a side cannot be measured, or a text that may have any size, nothing is placed or moved there and "
            "labels stay unchecked; only one that no pin uses any more or whose link is gone is still removed, and the labels of a "
            "connector that was turned to the other side go with it. No other text is touched. Positions are page coordinates in mm. "
            "Writes no design file; returns a revision_token for confirm_connector_pin_labels when something would change. "
            + kicad_cli.PRL_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_connector_pin_labels,
        name="confirm_connector_pin_labels",
        description=(
            "Apply a propose_connector_pin_labels proposal onto a new board revision (output_pcb; the source stays untouched). "
            "The revision is reloaded and checked before it is moved into place: every label as planned, every other item "
            "unchanged, and KiCad's DRC, run before and after, reports no finding the source board does not have; otherwise "
            "the result is ok false and no revision is written. The revision_token is single use and is refused if the board or "
            "the schematic changed since the proposal. " + kicad_cli.PRL_SENTENCE + " "
            "Only a verify_board PASS is a verdict on a board. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_board_texts,
        name="propose_board_texts",
        description=(
            "Dry run: add, change, move or delete free texts of a board (gr_text), all in one call. items: a list of objects with an "
            "action. add: text, x, y and layer, or like (the uuid of a board text whose layer, size, stroke, font, rotation, justification and "
            "mirroring it takes; every key given wins). change: uuid and any of text, x, y and the style keys. move: uuid, x, y [, rotation_deg]. "
            "delete: uuid. Style keys: layer (F.SilkS), height_mm (default 1.0), width_mm (follows height_mm), thickness_mm (default 0.15), "
            "rotation_deg, justify (a list of left or right and top or bottom; [] is centred), mirrored (default: true on a back layer, false on a front "
            "one; change and like keep the text's own while the side stays the same). like also takes a knockout (shown in after). x, y are page coordinates in mm of the text's anchor, not of its corner. A text variable such as ${TITLE} is written as it is. "
            "One impossible item refuses the whole call, listed in problems: a text on a copper layer, one written to Edge.Cuts, a locked text, "
            "deleting a member of a group, footprint texts, text boxes and dimensions. For the silkscreen of footprints use "
            "propose_reference_text_placement. Each entry of texts has before, after, uuid, box (corners of the area KiCad plots) and covers: silkscreen, "
            "mask_opening, pad, courtyard and board_edge under it on its side (on both sides for a layer without one); an object without a name has item "
            "null; not_checked says what could not be told. Read both: KiCad's DRC does not report a text outside the board, over a courtyard or over a "
            "pad without a mask opening. drc holds KiCad's findings of every severity: new, gone and on_these_texts name an edited text, others_new and "
            "others_gone do not (KiCad can name another partner for the same fault after any edit), not_compared names a kind whose list KiCad cuts off, and the unconnected items, which are only counted, "
            "ignored_by_the_project the checks that are switched off. Findings do not stop the proposal. Writes nothing; returns a revision_token for confirm_board_texts."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_board_texts,
        name="confirm_board_texts",
        description=(
            "Apply a propose_board_texts proposal onto a new board revision (output_pcb; the source stays untouched). Writes exactly the proposed "
            "texts. The revision is checked before it is moved into place: every named text as proposed, every other item unchanged, KiCad reads "
            "position, layer, size, rotation, justification, mirroring and words as proposed, and its DRC has no new finding on a named text that the "
            "proposal did not show, nor more findings of a kind on other items than it showed; otherwise the result is ok false and nothing is "
            "written. Kinds listed under not_compared are not judged. The revision_token is single use and is refused if the project changed since "
            "the proposal. Only a verify_board PASS is a verdict on a board. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_board_title_block,
        name="propose_board_title_block",
        description=(
            "Dry run: set the title block of a board (.kicad_pcb); set_title_block does the sheets. fields: any of title, date, rev, company "
            "(strings) and comments ({\"1\": text, ...}, numbers 1 to 9). A field that is left out stays as it is; null or \"\" removes it. "
            "copy_from_root_sheet: also take every field the root sheet states (schematic_path, default the schematic beside the board with its "
            "name); fields wins over the sheet, and a field only the board has is kept, not removed. A text variable is written as it is, and a "
            "board can resolve it differently than a sheet. Each entry of fields in the result has field, old, new and action. drc counts KiCad's "
            "findings before and after (new, gone, not_compared): they can differ when a text variable is involved. A board without a title block "
            "gets one. Writes nothing; returns a revision_token for confirm_board_title_block."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_board_title_block,
        name="confirm_board_title_block",
        description=(
            "Apply a propose_board_title_block proposal onto a new board revision (output_pcb; the source stays untouched). The revision is "
            "checked before it is moved into place: everything but the title block as in the source, every field that was not named unchanged, "
            "the block and KiCad's reading of it as proposed, and no DRC count above what the proposal showed; otherwise the result is ok false "
            "and nothing is written. Kinds listed under not_compared are cut off by KiCad and can hide a new finding. The revision_token is single "
            "use and is refused if the board's project or the copied root sheet changed since the proposal. Only a verify_board PASS is a verdict "
            "on a board. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    return [
        "place_footprints",
        "score_part_rotations",
        "lock_footprints",
        "list_footprint_groups",
        "render_board_placement",
        "propose_reference_text_placement",
        "confirm_reference_text_placement",
        "propose_connector_pin_labels",
        "confirm_connector_pin_labels",
        "propose_board_texts",
        "confirm_board_texts",
        "propose_board_title_block",
        "confirm_board_title_block",
        "propose_testpoint_placement",
        "confirm_testpoint_placement",
        "move_reference_designators_to_layer",
        "propose_autoplacement",
        "confirm_autoplacement",
        "propose_placement_optimization",
        "confirm_placement_optimization",
        "propose_decoupling_placement",
        "confirm_decoupling_placement",
        "propose_passive_placement",
        "confirm_passive_placement",
    ]
