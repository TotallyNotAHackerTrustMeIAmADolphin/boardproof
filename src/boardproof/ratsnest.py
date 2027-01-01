"""The connections of a board as straight lines: the shortest tree per net between pads, and where the trees cross.

Pure geometry over points the caller read (GitHub issue 926); nothing here reads a board or draws. Tracks, vias and pours are
not looked at, so a connection that is already routed has its line too. Lengths are straight-line distances on the board plane.
A crossing is two lines of different nets that cut through each other; lines that only touch, or run along each other, are
not counted.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass

Point = tuple[float, float]
_EPS = 1e-9


@dataclass(frozen=True)
class Line:
    net: str
    a: int  # the caller's index of the pad at each end
    b: int
    at_a: Point
    at_b: Point

    @property
    def length(self) -> float:
        return math.dist(self.at_a, self.at_b)


def tree(net: str, pads: list[tuple[int, Point]]) -> list[Line]:
    """The shortest tree over the pads of one net (Prim). Equal distances are decided by the positions, so the same
    arrangement gives the same tree, wherever it stands and in whatever order the pads come."""
    ordered = sorted(pads, key=lambda p: (round(p[1][0], 6), round(p[1][1], 6), p[0]))
    if len(ordered) < 2:
        return []
    first = ordered[0]
    best = [(round(math.dist(first[1], point), 6), 0) for _, point in ordered]
    left = set(range(1, len(ordered)))
    lines = []
    while left:
        i = min(left, key=lambda k: (best[k][0], k))
        left.remove(i)
        here, there = ordered[i], ordered[best[i][1]]
        lines.append(Line(net, there[0], here[0], there[1], here[1]))
        for k in left:
            distance = round(math.dist(here[1], ordered[k][1]), 6)
            if distance < best[k][0]:
                best[k] = (distance, i)
    return lines


def _turn(a: Point, b: Point, c: Point) -> int:
    value = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return 0 if abs(value) <= _EPS else 1 if value > 0 else -1


def cross(a: Line, b: Line) -> bool:
    one, two = _turn(a.at_a, a.at_b, b.at_a), _turn(a.at_a, a.at_b, b.at_b)
    three, four = _turn(b.at_a, b.at_b, a.at_a), _turn(b.at_a, b.at_b, a.at_b)
    return one * two < 0 and three * four < 0


def crossings(lines: list[Line]) -> tuple[int, Counter]:
    """``(how many pairs of lines of different nets cross, crossings per net)``."""
    ordered = sorted(lines, key=lambda line: min(line.at_a[0], line.at_b[0]))
    per_net: Counter = Counter()
    count = 0
    for i, line in enumerate(ordered):
        reach = max(line.at_a[0], line.at_b[0])
        for other in ordered[i + 1:]:
            if min(other.at_a[0], other.at_b[0]) > reach:
                break
            if other.net != line.net and cross(line, other):
                count += 1
                per_net[line.net] += 1
                per_net[other.net] += 1
    return count, per_net


def figures(lines: list[Line], worst: int = 10) -> dict:
    """The numbers two placements are compared by."""
    count, per_net = crossings(lines)
    lengths: dict[str, float] = {}
    for line in lines:
        lengths[line.net] = lengths.get(line.net, 0.0) + line.length
    return {
        "crossings": count,
        "length_mm": round(sum(lengths.values()), 3),
        "nets": len(lengths),
        "lines": len(lines),
        "worst_by_length": [{"net": net, "length_mm": round(value, 3)}
                            for net, value in sorted(lengths.items(), key=lambda kv: (-kv[1], kv[0]))[:worst]],
        "worst_by_crossings": [{"net": net, "crossings": value}
                               for net, value in sorted(per_net.items(), key=lambda kv: (-kv[1], kv[0]))[:worst]],
    }
