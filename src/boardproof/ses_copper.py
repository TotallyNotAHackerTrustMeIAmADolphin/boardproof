"""The new copper of an imported router session, compared item by item (issue 943).

Two readers say what KiCad's import added to the routed copy: the raw S-expression diff
(``routing.raw_copper_delta``, which counts every occurrence) and KRT's ``route_delta`` (the
specs the apply writes; a track or via the board already holds is no item of it). Only what is
proven to change no copper is left out of both: a copy of a track or via on the board, a copy
of another new one (same net, layer and width; ends in either order), and a track of length 0
where another track of the net and layer, at least as wide, ends. Every other item that only one
reader has is named, and the caller refuses.

Coordinates: the raw keys are page coordinates; ``origin`` is the board's ``route_delta`` origin,
so the specs and the named items are board-local.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

ON_BOARD = "already on the board"
NEW_TWICE = "a copy of another new item"
DOT = "length 0 at the end of a track of the same net and layer that is at least as wide"

# raw key: ("segment", (x1, y1, x2, y2), width, layer, net)
#          ("via", x, y, size, drill, layers, type, net)


def _same(key: tuple) -> tuple:
    """A raw key with the ends of a segment in one order."""
    if key[0] != "segment":
        return key
    p = key[1]
    return (key[0], tuple(sorted((p[:2], p[2:]))), *key[2:])


def _compared(key: tuple) -> tuple:
    """What both readers know of an item: ``route_delta``'s specs carry no via type."""
    if key[0] == "via":
        return ("via", key[1], key[2], key[3], key[4], tuple(sorted(key[5])), key[7])
    return _same(key)


def _spec_key(spec: dict, origin: tuple[float, float]) -> tuple:
    ox, oy = origin

    def at(x: float, y: float) -> tuple[float, float]:
        return (round(x + ox, 6), round(y + oy, 6))

    net = spec.get("net") or ""
    if "start" in spec:
        ends = at(*spec["start"]) + at(*spec["end"])
        return ("segment", ends, round(float(spec["width_mm"]), 6), spec["layer"], net)
    return ("via", *at(spec["x"], spec["y"]), round(float(spec["size_mm"]), 6), round(float(spec["drill_mm"]), 6),
            tuple(spec["layers"]), "", net)


def _is_dot(key: tuple) -> bool:
    return key[0] == "segment" and key[1][:2] == key[1][2:]


def _covered(dot: tuple, tracks: list[tuple]) -> bool:
    """Whether another track holds all of the dot's copper: same net and layer, no narrower,
    one end exactly there (its round cap is then the larger disc)."""
    point = dot[1][:2]
    return any(not _is_dot(t) and t[0] == "segment" and t[3:] == dot[3:] and t[2] >= dot[2]
               and point in (t[1][:2], t[1][2:]) for t in tracks)


def _named(key: tuple, origin: tuple[float, float], why: str) -> dict:
    ox, oy = origin

    def local(x: float, y: float) -> list[float]:
        return [round(x - ox, 6), round(y - oy, 6)]

    if key[0] == "via":
        return {"kind": "via", "net": key[-1], "at": local(key[1], key[2]), "size_mm": key[3], "drill_mm": key[4],
                "layers": list(key[5]), "why": why}
    return {"kind": key[0], "net": key[4], "layer": key[3], "start": local(*key[1][:2]), "end": local(*key[1][2:4]),
            "width_mm": key[2], "why": why}


def _why_one_reader(key: tuple, reader: str, board: list[tuple]) -> str:
    if reader == "raw diff":
        if key[0] == "via" and any(b[0] == "via" and (b[1], b[2], b[-1]) == (key[1], key[2], key[-1]) for b in board):
            return ("the board holds a via of this net at this place that is not the same; route_delta compares "
                    "place and net of a via only")
        if key[0] == "segment" and any(b[0] == "segment" and _same(b)[1] == key[1] and b[3:] == key[3:]
                                       for b in board):
            return "the board holds a track with these ends, layer and net and another width"
    return "unknown"


def compare(raw_added: list[tuple], board: list[tuple], trace_specs: list[dict], via_specs: list[dict],
            origin: tuple[float, float]) -> dict:
    """``raw_added``: raw keys of the new segments and vias; ``board``: raw keys of the copper
    before the route. Returns ``trace_specs`` and ``via_specs`` to write, ``expected_copper`` (the
    raw keys of exactly those), ``left_out`` and ``one_reader`` (named items; not empty means the
    result must not be taken)."""
    on_board = {_same(k) for k in board}
    tracks = board + raw_added
    left_out: list[dict] = []
    kept: dict[tuple, list[tuple]] = defaultdict(list)  # compared key -> raw keys that stay
    orientations: dict[tuple, list[tuple]] = defaultdict(list)
    seen: set[tuple] = set()
    for key in raw_added:
        orientations[_compared(key)].append(key)
        why = None
        if _same(key) in on_board:
            why = ON_BOARD
        elif _same(key) in seen:
            why = NEW_TWICE
        elif _is_dot(key) and _covered(key, tracks):
            why = DOT
        seen.add(_same(key))
        if why:
            left_out.append(_named(key, origin, why))
        else:
            kept[_compared(key)].append(key)

    # The same three rules on the specs, so that what both readers have is written once.
    specs: list[tuple[tuple, dict]] = []
    seen = set()
    on_board_compared = {_compared(k) for k in board}
    for spec in [*trace_specs, *via_specs]:
        key = _spec_key(spec, origin)
        compared = _compared(key)
        drop = compared in seen or (key[0] == "segment" and compared in on_board_compared) or (
            _is_dot(key) and _covered(key, tracks))
        seen.add(compared)
        if not drop:
            specs.append((compared, spec))

    raw_count = Counter({k: len(v) for k, v in kept.items()})
    spec_count = Counter(compared for compared, _ in specs)
    one_reader = []
    for compared, n in (raw_count - spec_count).items():
        one_reader += [{"only": "raw diff", **_named(k, origin, _why_one_reader(k, "raw diff", board))}
                       for k in kept[compared][-n:]]
    for compared, n in (spec_count - raw_count).items():
        key = next(_spec_key(s, origin) for c, s in specs if c == compared)
        one_reader += [{"only": "route_delta", **_named(key, origin, "unknown")} for _ in range(n)]

    expected: list[tuple] = []
    if not one_reader:
        for compared, spec in specs:
            wanted = _spec_key(spec, origin)
            choices = orientations[compared]  # the copy of the session that runs the way the spec does
            expected.append(next((k for k in choices if k[:2] == wanted[:2]), choices[0]))
    return {
        "trace_specs": [s for _, s in specs if "start" in s],
        "via_specs": [s for _, s in specs if "start" not in s],
        "expected_copper": sorted(expected),
        "left_out": left_out,
        "one_reader": one_reader,
    }


def said(items: list[dict], limit: int = 10) -> str:
    """The first ``limit`` named items as one line each, and how many more there are."""

    def one(item: dict) -> str:
        where = (f"at {tuple(item['at'])} size {item['size_mm']} drill {item['drill_mm']} "
                 f"layers {'/'.join(item['layers'])}" if item["kind"] == "via"
                 else f"{item['layer']} {tuple(item['start'])} to {tuple(item['end'])} width {item['width_mm']}")
        return f"{item['kind']} of net {item['net'] or '(none)'} {where}, only in the {item['only']} ({item['why']})"

    more = f"; and {len(items) - limit} more" if len(items) > limit else ""
    return "; ".join(one(i) for i in items[:limit]) + more


def left_out_report(items: list[dict]) -> dict[str, Any]:
    """``ses_import.copper_left_out``: the count, by reason, and every item."""
    return {"count": len(items), "by_reason": dict(Counter(i["why"] for i in items)), "items": items}
