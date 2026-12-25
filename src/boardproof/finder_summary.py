"""The default answer of the route-finishing finders (GitHub issue 538): counts, the worst few rows of every kind and a hard
cap on bytes; ``detail=true`` is the finder's full answer, unchanged.

Only the MCP tools go through here. Code that takes a finder's rows as input calls the finder itself and gets all of them.
Nothing is cut without a count: every shortened list ``x`` gets ``x_left_out``.
"""

from __future__ import annotations

import json
from typing import Any, Callable

CAP_BYTES = 12_000  # of the answer as indented JSON
NOTE = ("Entries are left out of this summary (see the *_left_out counts). detail=true returns every entry, "
        "which is large on a big board")
_WHOLE = {"status", "status_note", "counts_by_kind", "summary", "parameters", "not_checked", "note"}  # bounded, never cut
# (rows of the main list, entries of another list, lines of a not_measured group, longest text); tried in order
_TIERS = ((10, 10, 60, 300), (7, 6, 40, 240), (5, 4, 25, 200), (3, 3, 12, 160), (2, 2, 6, 120), (1, 1, 3, 100), (0, 1, 1, 80))


def _num(row: dict, *names: str) -> float:
    return next((float(row[n]) for n in names if row.get(n) is not None), 0.0)


# tool -> (name of its list, key of a row's kind or None, sort key: the smallest comes first, i.e. is the worst)
_TOOLS: dict[str, tuple[str, str | None, Callable[[dict], Any]]] = {
    "find_track_jogs": ("findings", "kind", lambda r: -_num(r, "offset_mm", "off_grid_deg")),
    "find_track_width_changes": ("findings", None, lambda r: -abs(r["widths_mm"][0] - r["widths_mm"][1])),
    "find_alignment_offsets": ("findings", "kind", lambda r: -_num(r, "offset_mm")),
    "find_zone_fill_pieces": ("pieces", "island", lambda r: (r["island"] is None, -_num(r, "area_mm2"))),
    "find_track_detours": ("detours", None, lambda r: -_num(r, "excess_mm")),
    "find_redundant_copper": ("findings", "kind", lambda r: -_num(r, "overlap_mm", "length_mm", "piece_mm")),
    "find_track_end_misses": ("findings", "kind", lambda r: -_num(r, "distance_mm", "off_grid_deg")),
    "find_copper_shorts": ("findings", "kind", lambda r: _num(r, "gap_mm")),
    "report_track_bundles": ("bundles", "uneven_pitch", lambda r: (not r["uneven_pitch"], -_num(r, "pitch_spread_mm"))),
}


def _worst(rows: list, kind_key: str | None, key: Callable[[dict], Any]) -> list:
    """Every row, the worst of each kind first, then the second worst of each kind, and so on."""
    seen: dict[str, int] = {}
    ranked = []
    for row in sorted(rows, key=lambda r: (key(r), str(r.get("line", "")))):
        kind = str(row.get(kind_key)) if kind_key else ""
        ranked.append((seen.get(kind, 0), len(ranked), row))
        seen[kind] = seen.get(kind, 0) + 1
    return [row for _turn, _place, row in sorted(ranked, key=lambda t: t[:2])]


def _cut(value: Any, other: int, lines: int, width: int, *, in_row: bool = False) -> Any:
    """``value`` with long lists and texts shortened. In a row, lists of up to 3 entries and lists of numbers stay."""
    if isinstance(value, str):
        return value if len(value) <= width else value[: width - 3] + "..."
    if isinstance(value, list):
        return [_cut(v, other, lines, width, in_row=in_row) for v in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    cut: dict[str, int] = {}
    for name, item in value.items():
        if name in _WHOLE:
            out[name] = item
            continue
        limit = lines if name == "lines" else max(other, 3) if in_row else other
        numbers = isinstance(item, list) and len(item) <= 8 and all(isinstance(v, (int, float)) for v in item)
        flat = isinstance(item, dict) and (name == "by_net" or (len(item) > 30 and not any(
            isinstance(v, (dict, list)) for v in item.values())))
        if flat and len(item) > limit:
            cut[name] = len(item) - limit
            item = dict(list(item.items())[:limit])
        elif isinstance(item, list) and len(item) > limit and not numbers:
            cut[name] = len(item) - limit
            item = item[:limit]
        out[name] = item if flat else _cut(item, other, lines, width, in_row=in_row)
    for name, count in cut.items():
        out[f"{name}_left_out"] = count
        if f"{name}_truncated" in out:
            out[f"{name}_truncated"] = True
    return out


def size(answer: dict) -> int:
    return len(json.dumps(answer, indent=2).encode())


def _has_left_out(value: Any) -> bool:
    if isinstance(value, dict):
        return any((k.endswith("_left_out") and bool(v)) or _has_left_out(v) for k, v in value.items())
    return isinstance(value, list) and any(_has_left_out(v) for v in value)


def view(tool: str, result: dict, detail: bool, *, takes_nets: bool = True) -> dict:
    """``result``: the finder's full answer. ``detail``: returned as it is. A refusal (no list) is returned as it is."""
    name, kind_key, key = _TOOLS[tool]
    if detail or name not in result:
        return result
    rows = result[name]
    ranked = _worst(rows, kind_key, key)
    head: dict[str, Any] = {"status": result["status"]}
    if kind_key:
        counts: dict[str, int] = {}
        for row in rows:
            kind = str(row.get(kind_key))
            counts[kind] = counts.get(kind, 0) + 1
        head["counts_by_kind"] = dict(sorted(counts.items()))
    head[f"{name}_count"] = len(rows)
    rest = {k: v for k, v in result.items() if k not in head and k not in (name, f"{name}_truncated", "lines")}
    if "not_measured" in rest:  # the groups name every net, so the per-net reason lines are not repeated
        rest["incomplete_reasons"] = [r for r in rest["incomplete_reasons"] if not r.startswith("net not measured")]
        rest["incomplete_reasons"] += [f"{g['net_count']} net(s) not measured or only in part: {g['reason']} (see not_measured)"
                                       for g in rest["not_measured"]]
    if "lines" in result:  # report_track_bundles: the same content as text
        rest["lines_left_out"] = len(result["lines"])
    for tier_rows, other, lines, width in _TIERS:
        shown = [_cut(r, other, lines, width, in_row=True) for r in ranked[:tier_rows]]
        answer = {**head, f"{name}_left_out": len(rows) - len(shown), f"{name}_truncated": len(rows) > len(shown),
                  name: shown, **_cut(rest, other, lines, width)}
        if _has_left_out(answer):
            answer["left_out_note"] = NOTE + ("; nets=[...] narrows the answer." if takes_nets else ".")
        if size(answer) <= CAP_BYTES:
            break
    return answer
