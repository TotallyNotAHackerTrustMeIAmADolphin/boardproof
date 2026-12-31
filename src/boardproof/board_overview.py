"""The start of a look at the whole board: the tiles to look at and one short row per net (GitHub issue 808).

Read-only, behind ``report_board_tidiness`` with ``overview=true``. It draws nothing and judges nothing: it lists the tiles that
``render_board_routing`` draws for the given ``tile_mm`` and counts per net what ``track_joints`` and ``find_track_width_changes``
already find. The long lists stay with the finders.

P9: what was not measured is named. An item that cannot be read, an arc or a pad with an unproven outline makes the answer
``incomplete``, and its net gets a row marked ``not fully measured`` with the reason. An unread item without a readable net can
belong to any net, which ``nets_without_row`` then says. When the widths cannot be measured the answer is an error.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import board_routing_view, raw_geometry, track_joints, track_width_changes, write_layer
from boardproof.board_tidiness import _cut, _size
from boardproof.track_jogs import _error

TILE_MM = (40.0, 30.0)
TILES_PREFERRED = 64  # a larger board gets larger tiles
SIZE_CAP_BYTES = 15_000  # of the answer as indented JSON (detail=false)
NAME_MAX = 80  # characters of a net name in a row
REASONS_SHOWN = 5
NO_NET = "(no net)"
COLUMNS = "net\twidths_mm\twidth_change_places\tsideways_steps\tbends_90_or_less"
NOTHING_COUNTED = "at most one width, no change place, sideways step or sharp bend"
NOT_PROVEN = ("at most one width counted; not proven free of change places, steps or sharp bends: an item that could not be read has no readable "
              "net and may belong to any of them")
NOT_MEASURED = [
    "Looks: whether the board is tidy or done is not judged, and this call draws no tile and has looked at none.",
    "Not run here: report_track_bundles, find_redundant_copper, find_track_jogs, find_track_detours, find_alignment_offsets, KiCad's "
    "free ends and the checks mini_diagonals, part_rows and part_pairs (call report_board_tidiness without overview).",
    "short_corners_45 (ordinary 45 degree corners) and short_pieces_other (chords of curves, say) are counted for the board only, in no row.",
    "Zones, pours, copper graphics and silkscreen are in no row and no count.",
    "A net without tracks (not routed, or joined by a zone or pads only) has no row unless an item of it could not be read.",
]


def _short_name(name: str) -> str:
    """At most ``NAME_MAX`` characters, cut in the middle: long hierarchical names differ at their end."""
    tail = NAME_MAX // 2 + 7
    return name if len(name) <= NAME_MAX else f"{name[:NAME_MAX - tail - 3]}...{name[-tail:]}"


def _net_of(node: Any, table: dict) -> str | None:
    try:
        return raw_geometry.net_name(node, table)
    except Exception:  # noqa: BLE001 - None is "not readable", said by the caller
        return None


def _unread_nets(root: Any, tracks: track_joints.Tracks) -> tuple[set[str], int]:
    """The nets of the items that could not be read, and the number of those items whose net cannot be read either."""
    table = raw_geometry.net_table(root)
    nets = [_net_of(node, table) for node in tracks.not_read_nodes]
    return {net for net in nets if net is not None}, nets.count(None)


def _tiles(board: Any) -> dict[str, Any] | str:
    """The tiles as ``render_board_routing`` lays them out, or why there are none."""
    if board.box is None:
        return "the board has no outline, track, via or pad that could be read, so no tiles can be laid out"
    margin = board_routing_view._MARGIN_MM
    cover = (board.box[0] - margin, board.box[1] - margin, board.box[2] + margin, board.box[3] + margin)
    size = TILE_MM
    while True:
        laid = board_routing_view._tiles(cover, size, board_routing_view.DEFAULT_TILE_OVERLAP_MM)
        if not isinstance(laid, int) and len(laid[0]) <= TILES_PREFERRED:
            break
        size = (size[0] * 1.25, size[1] * 1.25)
    return {"tile_mm": list(size), "count": len(laid[0]),
            "list": [f"{name} " + ",".join(f"{v:.1f}" for v in box) for name, box in laid[0]]}


def overview(src: Path, short_step_max_mm: float, detail: bool) -> dict[str, Any]:
    try:
        before = hashlib.sha256(src.read_bytes()).hexdigest()
        root = write_layer.load(src)
        tracks = track_joints.read_tracks(root)
        counts = track_joints.net_counts(root, short_step_max_mm)
        unread, unread_without_net = _unread_nets(root, tracks)
        short = track_joints.short_pieces(tracks, short_step_max_mm)
        near_unproven = track_joints.nets_near_unproven_pads(tracks)
        board = board_routing_view.read_board(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {type(exc).__name__}: {exc}")
    gaps: list[str] = []
    try:
        widths = track_width_changes.find_track_width_changes(src, detail=True, all_joints=True, board_root=root)
        if widths.get("status") not in ("findings", "none_found", "incomplete", "nothing_checked"):
            raise ValueError(widths.get("reason") or f"unexpected status {widths.get('status')!r}")
        joints = widths["all_joints"]
        if joints.get("status") == "not_measured":
            raise ValueError(joints.get("reason"))
        changes = Counter(row["net"] for row in [*widths["findings"], *joints["changes"]])
        per_width = {row["net"]: list(row["length_mm_by_width"]) for row in joints["nets"]}
        # only the all-joints reasons: it lists every change the straight-run findings do not, at arcs and unproven pads too
        gaps += [f"width changes: {reason}" for reason in joints["incomplete_reasons"]]
    except Exception as exc:  # noqa: BLE001 - named; no row then claims a width
        return _error(f"the widths and their changes could not be measured: {type(exc).__name__}: {exc}")
    try:
        after = hashlib.sha256(src.read_bytes()).hexdigest()
    except OSError as exc:
        return _error(f"the board could not be read again after the checks: {exc}")
    if after != before:
        return _error("the board file changed while it was read, so the figures do not belong together: run it again")

    if tracks.not_read:
        gaps.append(f"{len(tracks.not_read)} track(s) or via(s) could not be read and are in no figure; "
                    f"{unread_without_net} of them have no readable net. First: {tracks.not_read[0]}")
    if arcs := sum(p.kind == "arc" for p in tracks.pieces):
        gaps.append(f"{arcs} arc(s): the angle at a joint with an arc is not measured, so no bend or short step is counted there")
    tiles = _tiles(board)
    if isinstance(tiles, str):
        gaps.append(tiles)
    if board.not_read:
        gaps.append(f"{len(board.not_read)} item(s) of the board could not be read, so they are missing in the tiles and may be outside them")

    per = {row["net"]: row for row in counts["nets"]}
    # why a net was measured only in part; a net is left without a row only when none of these holds for it
    partly = {"arc": {piece.net for piece in tracks.pieces if piece.kind == "arc"}, "unproven pad": near_unproven, "unread item": unread}
    steps = Counter(net for net, kind in short if kind == "sideways_step")
    kinds = Counter(kind for _net, kind in short)
    names = sorted({*per, *per_width, *changes, *unread})
    rows: list[tuple[tuple, str]] = []
    omitted: Counter = Counter()
    total: Counter = Counter()
    for net in names:
        count = per.get(net, {})
        have = per_width.get(net, [])
        figures = (changes[net], steps[net], count.get("bends_90_or_less", 0))
        total.update(dict(zip(("width_change_places", "sideways_steps", "bends_90_or_less"), figures, strict=True)))
        why = [reason for reason, nets in partly.items() if net in nets]
        if not why and len(have) <= 1 and not any(figures):
            omitted[have[0] if have else "no track"] += 1
            continue
        label = _short_name(" ".join(net.split()) if net else NO_NET)
        line = "\t".join((label, "/".join(have) or "-", *map(str, figures)))
        if why:
            line += "\tnot fully measured: " + ", ".join(why)
        rows.append(((net not in unread, -figures[0] - figures[1], -figures[2], -len(have), net), line))
    lines = [line for _key, line in sorted(rows)]

    def build(shown: int) -> dict[str, Any]:
        return {
            "status": "incomplete" if gaps else "listed" if names else "nothing_checked",
            "incomplete_reasons": [_cut(g) for g in gaps[: len(gaps) if detail else REASONS_SHOWN]],
            "incomplete_reasons_count": len(gaps),
            "look_at": {
                "call": "load_toolset diagnostics, then render_board_routing with this pcb_path, an output_dir and tile_mm; look at every picture",
                **({} if isinstance(tiles, str) else tiles),
            },
            "total": {"nets": len(names), **{k: total[k] for k in ("width_change_places", "sideways_steps", "bends_90_or_less")},
                      "short_corners_45": kinds["corner_45"], "short_pieces_other": kinds["other"]},
            "columns": COLUMNS,
            "row_order": "nets with an unread item first, then most width-change places and sideways steps together, then most sharp bends",
            "rows": lines[:shown],
            "rows_count": len(lines),
            "rows_truncated": shown < len(lines),
            "nets_without_row": {"meaning": NOT_PROVEN if unread_without_net else NOTHING_COUNTED, "by_width_mm": dict(sorted(omitted.items()))},
            "not_measured": NOT_MEASURED,
            "full_lists": "find_track_width_changes (all_joints=true); report_board_tidiness (checks=[], net_counts=true, detail=true)",
            "parameters": {"short_step_max_mm": short_step_max_mm, "bend_min_deg": track_joints.ANGLE_TOL_DEG},
        }

    shown = len(lines)
    result = build(shown)
    while not detail and shown and _size(result) > SIZE_CAP_BYTES:
        shown -= max(1, min(shown, (_size(result) - SIZE_CAP_BYTES) // 80))
        result = build(shown)
    return result
