"""The groups ``net_groups`` reads against the number KiCad counts, on random copper with a fixed seed (issue 610). Reading alone did not
find what this found: an arc KiCad keeps apart from a rectangular pad. Every net is a few items near one point; one join too many can
hide an open link, one too few only refuses."""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, net_groups, raw_geometry, write_layer
from boardproof.dangling_copper import net_of_uuids
from tests.test_orphan_footprints import _cli

needs_kicad = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")
_HEAD = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0") (general (thickness 1.6)) (paper "A4") (layers (0 "F.Cu" signal) '
         '(4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (1 "F.Mask" user) (3 "B.Mask" user) (13 "F.Paste" user)) '
         "(setup (pad_to_mask_clearance 0)) %s)")
_RINGS = "(remove_unused_layers yes)"


class _Copper:
    """Random items of a net near a point."""

    def __init__(self, seed: int) -> None:
        self.r = random.Random(seed)
        self.count = 0

    def uuid(self) -> str:
        self.count += 1
        return f'(uuid "00000000-0000-4000-8000-{self.count:012d}")'

    def pad(self, x: float, y: float, net: str, shape: str = "") -> str:
        r = self.r
        shape = shape or r.choice(["rect", "oval", "circle", "roundrect", "trapezoid", "chamfer", "custom circle", "custom rect"])
        w, h = r.uniform(0.3, 3), r.uniform(0.3, 3)
        through = r.random() < 0.4
        offset = f"(offset {r.uniform(-0.5, 0.5):.3f} {r.uniform(-0.5, 0.5):.3f})" if r.random() < 0.3 else ""
        drill = f'(drill {r.choice(["0.25", "oval 0.3 0.2"])} {offset})' if through else f"(drill {offset})" if offset else ""
        layers = '"*.Cu"' if through else r.choice(['"F.Cu"', '"B.Cu"', '"F.Cu" "B.Cu"'])
        ring = r.choice(["", "", f"{_RINGS} (keep_end_layers yes)", f"{_RINGS} (keep_end_layers no)",
                         f'{_RINGS} (keep_end_layers no) (zone_layer_connections "F.Cu")']) if through else ""
        form, more = shape, ""
        if shape == "roundrect":
            more = f"(roundrect_rratio {r.choice([0, 0.1, 0.25, 0.5])})"
        elif shape == "trapezoid":
            more = f'(rect_delta {r.choice(["0 0.25", "0.2 0", "0 -0.25"])})'
        elif shape == "chamfer":
            form, more = "roundrect", f"(roundrect_rratio {r.choice([0, 0.2])}) (chamfer_ratio {r.choice([0.1, 0.3, 0.5])}) (chamfer top_left bottom_right)"
        elif shape.startswith("custom"):
            points = " ".join(f"(xy {r.uniform(-2, 2):.3f} {r.uniform(-2, 2):.3f})" for _ in range(r.choice([3, 4, 5])))
            form, more = "custom", (f"(options (clearance outline) (anchor {shape.split()[1]})) (primitives (gr_poly (pts {points}) "
                                    f"(width {r.choice([0, 0.1, 0.3])}) (fill {r.choice(['yes', 'no'])})))")
        at, turn = (r.uniform(-1, 1), r.uniform(-1, 1)), r.choice([0, 90, 180, 33])
        c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
        return (f'(footprint "x" (layer "{r.choice(["F.Cu", "B.Cu"])}") {self.uuid()} (at {x - at[0] * c - at[1] * s:.4f} {y + at[0] * s - at[1] * c:.4f} {turn}) '
                f'(property "Reference" "R{self.count}" (at 0 0) (layer "F.SilkS") {self.uuid()}) (pad "1" {"thru_hole" if through else "smd"} {form} '
                f'(at {at[0]:.3f} {at[1]:.3f} {r.choice([0, 90, 180, 270, 30, 45, 17.5])}) (size {w:.3f} {h:.3f}) {drill} (layers {layers}) {ring} {more} (net "{net}") {self.uuid()}))')

    def track(self, x: float, y: float, net: str, arc: bool = False, reach: float = 2.2) -> str:
        r = self.r
        way, far = r.uniform(0, 2 * math.pi), r.uniform(0, reach)
        a, b = x + far * math.cos(way), y + far * math.sin(way)
        to = way + r.uniform(-1, 1)
        c, d = a + 1.5 * math.cos(to), b + 1.5 * math.sin(to)
        bulge = r.uniform(0.1, 1.2) * r.choice([1, -1])
        mid = f"(mid {(a + c) / 2 - bulge * math.sin(to):.4f} {(b + d) / 2 + bulge * math.cos(to):.4f})" if arc else ""
        return (f'({"arc" if arc else "segment"} (start {a:.4f} {b:.4f}) {mid} (end {c:.4f} {d:.4f}) (width {r.choice([0.1, 0.2, 0.5])}) '
                f'(layer "{r.choice(["F.Cu", "B.Cu", "In1.Cu"])}") (net "{net}") {self.uuid()})')

    def arc(self, x: float, y: float, net: str) -> str:
        return self.track(x, y, net, arc=True)

    def via(self, x: float, y: float, net: str) -> str:
        r = self.r
        way, far = r.uniform(0, 2 * math.pi), r.uniform(0, 1.5)
        kind, span = r.choice([("", '"F.Cu" "B.Cu"'), ("", '"F.Cu" "B.Cu"'), ("blind", '"F.Cu" "In1.Cu"'), ("micro", '"In2.Cu" "B.Cu"')])
        ring = r.choice(["", _RINGS, f"{_RINGS} (keep_end_layers yes)", f'{_RINGS} (keep_end_layers yes) (zone_layer_connections "In1.Cu")', "(start_end_only yes)"])
        return (f"(via {kind} (at {x + far * math.cos(way):.4f} {y + far * math.sin(way):.4f}) (size {r.choice([0.6, 1, 1.6])}) (drill 0.3) (layers {span}) "
                f'{ring} (net "{net}") {self.uuid()})')

    def zone(self, x: float, y: float, net: str) -> str:
        """A fill with a short track of its own: KiCad counts no fill that is joined to nothing, so a wrong join with it alone would not show."""
        r = self.r
        corners, first, dx, dy = r.choice([3, 4, 6]), r.uniform(0, 6), r.uniform(-1.5, 1.5), r.uniform(-1.5, 1.5)
        ring = []
        for i in range(corners):
            way, far = first + 2 * math.pi * i / corners, r.uniform(0.4, 2)
            ring.append((x + dx + far * math.cos(way), y + dy + far * math.sin(way)))
        (left, right), (top, bottom) = ((min(p[k] for p in ring), max(p[k] for p in ring)) for k in (0, 1))

        def pts(points: list[tuple[float, float]]) -> str:
            return "(pts " + " ".join(f"(xy {a:.4f} {b:.4f})" for a, b in points) + ")"
        layer = r.choice(["F.Cu", "B.Cu", "In1.Cu"])
        anchor = f'(segment (start {x + dx:.4f} {y + dy:.4f}) (end {x + dx + 0.001:.4f} {y + dy:.4f}) (width 0.01) (layer "{layer}") (net "{net}") {self.uuid()})'
        return (f'{anchor} (zone (net "{net}") (layer "{layer}") {self.uuid()} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2) '
                f"(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) (polygon {pts([(left, top), (right, top), (right, bottom), (left, bottom)])}) "
                f'(filled_polygon (layer "{layer}") {pts(ring)}))')

    def mixed(self, x: float, y: float, net: str) -> list[str]:
        r = self.r
        first = r.choice([self.pad, self.pad, self.via, self.zone, self.track])
        items = [first, r.choice([self.track, self.track, self.via, self.zone, self.pad, self.arc])]
        if r.random() < 0.3:
            items.append(r.choice([self.track, self.zone, self.via]))
        return [item(x, y, net) for item in items]

    def any_arc(self, x: float, y: float, net: str, reach: float = 1.0) -> str:
        """An arc of any size and bend, up to nearly a full circle; it starts within ``reach``."""
        r = self.r
        way, far, to = r.uniform(0, 2 * math.pi), r.uniform(0, reach), r.uniform(0, 2 * math.pi)
        a, b, length = x + far * math.cos(way), y + far * math.sin(way), r.choice([0.05, 0.3, 0.5, 1, 2, 3])
        bulge = length * r.choice([0.05, 0.1, 0.2, 0.3, 0.5, 1, 3]) * r.choice([1, -1])
        c, d = a + length * math.cos(to), b + length * math.sin(to)
        return (f"(arc (start {a:.4f} {b:.4f}) (mid {(a + c) / 2 - bulge * math.sin(to):.4f} {(b + d) / 2 + bulge * math.cos(to):.4f}) (end {c:.4f} {d:.4f}) "
                f'(width {r.choice([0.1, 0.25, 0.5])}) (layer "F.Cu") (net "{net}") {self.uuid()})')

    def arc_at(self, other: str) -> Callable:
        def make(x: float, y: float, net: str) -> list[str]:
            beside = {"pad": lambda: self.pad(x, y, net, "rect"), "via": lambda: self.via(x, y, net), "arc": lambda: self.any_arc(x, y, net),
                      "track": lambda: self.track(x, y, net), "fill": lambda: self.zone(x, y, net)}[other]()
            return [beside, self.any_arc(x, y, net)]
        return make

    def tight(self, x: float, y: float, net: str) -> list[str]:
        """An arc of more than half a circle with a wide short track over it, or with an arc so flat that KiCad takes it for a track."""
        r = self.r
        size, gap, first, to = r.uniform(0.03, 0.6), r.uniform(0.2, 2.8), r.uniform(0, 6.28), r.uniform(0, 6.28)
        wide, length = r.choice([0.25, 0.5, 1, 2]), r.choice([0.05, 0.3, 1])
        start, mid, end = ((x + size * math.cos(w), y + size * math.sin(w)) for w in (first, first + math.pi - gap / 2, first - gap))
        flat = r.random() < 0.5
        a, b = start if flat else (x + r.uniform(-0.2, 0.2), y + r.uniform(-0.2, 0.2))
        c, d = a + length * math.cos(to), b + length * math.sin(to)
        middle = f"(mid {(a + c) / 2:.6f} {(b + d) / 2:.6f})" if flat else ""
        return [f"(arc (start {start[0]:.6f} {start[1]:.6f}) (mid {mid[0]:.6f} {mid[1]:.6f}) (end {end[0]:.6f} {end[1]:.6f}) (width 0.1) "
                f'(layer "F.Cu") (net "{net}") {self.uuid()})',
                f'({"arc" if flat else "segment"} (start {a:.6f} {b:.6f}) {middle} (end {c:.6f} {d:.6f}) (width {wide}) (layer "F.Cu") (net "{net}") {self.uuid()})']

    def routed(self, x: float, y: float, net: str) -> list[str]:
        """An arc as a router draws it: from the end of a track or the end of another arc. At a via it is read as apart: ``arc_at``."""
        r = self.r
        way, turn = r.uniform(0, 2 * math.pi), r.uniform(-0.8, 0.8)
        c, d = x + 2 * math.cos(way), y + 2 * math.sin(way)

        def bent(e: float, f: float, bow: float) -> str:
            return (f"(arc (start {x:.4f} {y:.4f}) (mid {(x + e) / 2 - bow * (f - y) / 2:.4f} {(y + f) / 2 + bow * (e - x) / 2:.4f}) (end {e:.4f} {f:.4f}) "
                    f'(width 0.25) (layer "F.Cu") (net "{net}") {self.uuid()})')
        other = r.choice([f'(segment (start {x:.4f} {y:.4f}) (end {2 * x - c:.4f} {2 * y - d:.4f}) (width 0.25) (layer "F.Cu") (net "{net}") {self.uuid()})',
                          bent(2 * x - c, 2 * y - d, r.uniform(0.1, 0.8))])
        return [other, bent(c, d, turn)]


@needs_kicad
@pytest.mark.parametrize(("what", "same"), [("mixed", 0.85), ("routed", 1.0), ("tight", 0.2), *((f"arcs at {k}", 0.0) for k in ("pad", "via", "track", "arc", "fill"))])
def test_no_join_kicad_does_not_make(tmp_path: Path, what: str, same: float) -> None:
    """600 nets. ``same``: the least part of them read exactly as KiCad has them, so that a blind reader does not pass."""
    copper, size = _Copper(610), 600
    make = copper.arc_at(what.removeprefix("arcs at ")) if what.startswith("arcs") else getattr(copper, what)
    nodes = [node for k in range(size) for node in make(20 + k % 30 * 24, 20 + k // 30 * 24, f"N{k}")]
    pcb = tmp_path / "random.kicad_pcb"
    write_layer.save(parse_string(_HEAD % " ".join(nodes)), pcb)
    root = write_layer.load(pcb)
    links = net_groups.links_per_net(kicad_cli.run_drc(pcb), root, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    found = net_groups.groups_of(root, {f"N{k}": links.get(f"N{k}", 0) for k in range(size)})
    assert what == "routed" or len(links) > size / 10
    drawn_as_track = "KiCad does not keep it as it is" if what == "tight" else None  # an arc without a bend is a track in KiCad's copy: refused
    assert {net: g.foreign for net, g in found.items() if g.foreign and not (drawn_as_track and drawn_as_track in g.foreign)} == {}
    kicad = {net: g.links + 1 if g.count or g.links else 0 for net, g in found.items()}  # a net of lone fills only counts as none
    assert {net: (g.count, kicad[net]) for net, g in found.items() if g.count < kicad[net]} == {}
    assert Counter(g.count == kicad[net] for net, g in found.items())[True] >= same * size
