"""Footprints with every token the flip of issue 563 handles, for ``tests/test_footprint_flip.py``.

``FOOTPRINTS`` are built through the write layer (``board``); KiCad then loads and saves the board, and only its
own file is the input of a comparison (docs/TESTING.md layer 3)."""

from __future__ import annotations

import uuid
from pathlib import Path

from boardproof import write_layer
from tests._project import give_project

FONT = "(font (size 1 1) (thickness 0.15))"
STROKE = "(stroke (width 0.1) (type solid))"
_NS = uuid.UUID("5630fa1e-0000-4000-8000-000000000563")


def ident(name: str) -> str:
    return str(uuid.uuid5(_NS, name))


def text(kind: str, name: str, value: str, x: float, y: float, angle: float, layer: str, justify: str = "",
         unlocked: bool = False, hide: bool = False) -> str:
    head = f'property "{name}" "{value}"' if kind == "property" else f'fp_text user "{value}"'
    return (f'({head} (at {x} {y} {angle}) {"(unlocked yes) " if unlocked else ""}(layer "{layer}") {"(hide yes) " if hide else ""}'
            f'(uuid "%s") (effects {FONT}{f" (justify {justify})" if justify else ""}))')


def fp(ref: str, x: float, y: float, angle: float, *items: str, side: str = "F", attr: str = "smd", extra: str = "") -> str:
    """One footprint in the stored frame; every item without a uuid gets a stable one from its place."""
    body = [
        f'(property "Reference" "{ref}" (at 0 -2 {angle}) (layer "{side}.SilkS") (uuid "%s") (effects {FONT}{" (justify mirror)" if side == "B" else ""}))',
        f'(property "Value" "v" (at 0.5 2 {angle}) (layer "{side}.Fab") (uuid "%s") (effects {FONT}{" (justify mirror)" if side == "B" else ""}))',
        *items,
    ]
    filled = [item.replace("%s", ident(f"{ref}/{i}")) for i, item in enumerate(body)]
    return (f'(footprint "Test:{ref}" (layer "{side}.Cu") (uuid "{ident(ref)}") (at {x} {y} {angle}) {extra} (attr {attr}) {" ".join(filled)})')


def pad(number: str, kind: str, shape: str, at: str, size: str, layers: str, *more: str) -> str:
    return f'(pad "{number}" {kind} {shape} (at {at}) (size {size}) (layers {layers}) {" ".join(more)} (uuid "%s"))'


def layer_table(copper: int, user: tuple[str, ...] = ()) -> str:
    inner = " ".join(f'({4 + 2 * i} "In{i + 1}.Cu" signal)' for i in range(copper - 2))
    tech = ('(9 "F.Adhes" user "F.Adhesive") (11 "B.Adhes" user "B.Adhesive") (13 "F.Paste" user) (15 "B.Paste" user) '
            '(5 "F.SilkS" user "F.Silkscreen") (7 "B.SilkS" user "B.Silkscreen") (1 "F.Mask" user) (3 "B.Mask" user) '
            '(17 "Dwgs.User" user "User.Drawings") (19 "Cmts.User" user "User.Comments") (21 "Eco1.User" user "User.Eco1") '
            '(23 "Eco2.User" user "User.Eco2") (25 "Edge.Cuts" user) (27 "Margin" user) (31 "F.CrtYd" user "F.Courtyard") '
            '(29 "B.CrtYd" user "B.Courtyard") (35 "F.Fab" user) (33 "B.Fab" user)')
    return f'(layers (0 "F.Cu" signal) {inner} (2 "B.Cu" signal) {tech} {" ".join(user)})'


def board(path: Path, *footprints: str, copper: int = 4, user: tuple[str, ...] = (), version: int = 20260206) -> Path:
    from kicad_tools.schema import PCB

    write_layer.save_pcb(PCB.create(width=200.0, height=200.0), path)
    root = write_layer.load(path)
    # no outline: these tests are about the flip, and footprints without courtyard or pad cannot be proven on a board (issue 862)
    root.children = [c for c in root.children if c.is_atom or c.name != "gr_line"]
    index = next(i for i, c in enumerate(root.children) if not c.is_atom and c.name == "layers")
    root.children[index] = write_layer.parse_string(layer_table(copper, user))
    write_layer.set_number(next(c for c in root.children if not c.is_atom and c.name == "version"), 0, version)
    if version < 20260206:
        root.children += [write_layer.parse_string(t) for t in ('(net 0 "")', '(net 1 "A")', '(net 2 "B")')]
    for node in footprints:
        root.children.append(write_layer.parse_string(node))
    write_layer.save(root, path)
    give_project(path)
    return path


# --------------------------------------------------------------------------- the tokens to prove


def _line(layer: str, y: float = 5.0) -> str:
    return f'(fp_line (start 1 0) (end 3 {y}) {STROKE} (layer "{layer}") (uuid "%s"))'


def text_items(unlocked: bool) -> list[str]:
    """A text at every angle and justification, on a layer with a side and on layers without one."""
    matrix = [text("fp_text", "", "t", 1.5, 2.5, angle, "F.SilkS", justify, unlocked)
              for angle in (0, 45, 90, 135, 180, 225, 270, 315) for justify in ("", "left", "right top", "bottom", "left mirror")]
    layers = ("Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Margin", "User.1", "In1.Cu", "F.Mask", "F.Paste",
              "F.Adhes", "F.CrtYd", "F.Fab", "F.Cu", "B.SilkS")
    fields = [text("property", "MPN", "x", 1, 2, 90, "F.Fab", "left", unlocked, hide=True), '(property "ki_note" "only text")']
    return matrix + [text("fp_text", "", "t", 1, 2, 30, layer, "left", unlocked) for layer in layers] + fields


STACK_7 = ('(padstack (mode front_inner_back) (layer "Inner" (shape roundrect) (size 1.5 1.2) (roundrect_rratio 0.2) (chamfer_ratio 0.2) '
           '(chamfer top_left)) (layer "B.Cu" (shape oval) (size 2.5 1.8) (offset 0.1 0.2)))')
STACK_8 = ('(padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 1.5 1.2)) '
           '(layer "B.Cu" (shape roundrect) (size 2.5 2) (roundrect_rratio 0.1) (chamfer_ratio 0.2) (chamfer top_left bottom_left)))')
PRIMITIVES = ('(options (clearance outline) (anchor rect)) (primitives '
              '(gr_poly (pts (xy 0 0) (xy 1 0) (arc (start 1 0) (mid 1.5 0.5) (end 1 1)) (xy 0 1)) (width 0.1) (fill yes)) '
              '(gr_curve (pts (xy 0 0) (xy 1 2) (xy 2 1) (xy 3 0)) (width 0.1)) (gr_arc (start 0 0) (mid 1 0.4) (end 2 0) (width 0.1)) '
              '(gr_circle (center 1 1) (end 2 1) (width 0.1) (fill yes)) (gr_rect (start 0 0) (end 1 2) (width 0.1) (fill yes)) '
              '(gr_line (start 0 0.1) (end 1 2) (width 0.1)))')
TEARDROPS = ('(teardrops (best_length_ratio 0.5) (max_length 1) (best_width_ratio 1) (max_width 2) (curved_edges no) '
             '(filter_ratio 0.9) (enabled yes) (allow_two_segments yes) (prefer_zone_connections yes))')


def custom_stack(copper: int) -> str:
    shapes = ["(shape rect) (size 1.5 1.2)", "(shape oval) (size 1.7 1.2)", "(shape circle) (size 1.9 1.9)",
              "(shape roundrect) (size 1.4 1.3) (roundrect_rratio 0.2)"]
    inner = " ".join(f'(layer "In{i + 1}.Cu" {shapes[i]})' for i in range(copper - 2))
    return f'(padstack (mode custom) {inner} (layer "B.Cu" (shape rect) (size 2.5 2.4)))'


def pad_items(copper: int) -> list[str]:
    all_cu = '"*.Cu" "*.Mask"'
    return [
        pad("1", "smd", "trapezoid", "1 2 30", "2 1.5", '"F.Cu" "F.Mask" "F.Paste"', "(rect_delta 0.3 0)",
            "(solder_mask_margin 0.1)", "(solder_paste_margin -0.1)", "(solder_paste_margin_ratio -0.05)", "(clearance 0.3)",
            '(net "A") (pinfunction "K") (pintype "passive")'),
        pad("2", "smd", "trapezoid", "3 2", "2 1.5", '"F.Cu" "F.Mask"', "(rect_delta 0 0.4)", "(zone_connect 1)",
            "(thermal_bridge_width 0.3)", "(thermal_gap 0.4)", "(property pad_prop_heatsink)"),
        pad("3", "smd", "roundrect", "5 2 45", "2 1.5", '"F.Cu" "F.Paste" "F.Adhes"',
            "(roundrect_rratio 0.2) (chamfer_ratio 0.3) (chamfer top_left bottom_right)"),
        pad("4", "smd", "roundrect", "7 2 270", "2 1.5", '"F.Cu"', "(roundrect_rratio 0) (chamfer_ratio 0.3) (chamfer top_left)", TEARDROPS),
        pad("5", "thru_hole", "oval", "9 3 15", "3 2", all_cu,
            "(drill oval 1.2 0.8 (offset 0.3 0.2)) (remove_unused_layers yes) (keep_end_layers yes) (zone_layer_connections)"),
        pad("6", "thru_hole", "rect", "12 3", "2 2", '"*.Cu" "*.Mask" "F.Paste"', "(drill 0.8) (thermal_bridge_angle 30) (tenting (front yes) (back no))",
            "(die_length 1) (die_delay 2)"),
        pad("6b", "thru_hole", "rect", "12 6", "2 2", all_cu, "(drill 0.8) (tenting (front yes))", '(net "B")'),
        pad("7", "thru_hole", "circle", "15 3", "2 2", all_cu, f"(drill 0.8) {STACK_7}"),
        pad("8", "thru_hole", "rect", "18 3", "2 2", all_cu, f"(drill 0.8 (offset 0.2 0.3)) {STACK_8}"),
        pad("8b", "thru_hole", "circle", "18 6", "2 2", all_cu, f"(drill 0.8) {custom_stack(copper)}"),
        pad("9", "thru_hole", "circle", "21 3", "2 2", all_cu, '(drill 0.8) (backdrill (size 1.1) (layers "B.Cu" "In2.Cu"))'),
        pad("10", "thru_hole", "circle", "24 3", "2 2", all_cu, '(drill 0.8) (tertiary_drill (size 1.2) (layers "F.Cu" "In1.Cu"))'),
        pad("11", "thru_hole", "circle", "27 3", "2 2", all_cu, "(drill 0.8) (front_post_machining countersink (size 1.5) (angle 90))"),
        pad("11b", "thru_hole", "circle", "27 6", "2 2", all_cu,
            "(drill 0.8) (front_post_machining counterbore (size 1.5) (depth 0.3)) (back_post_machining countersink (size 1.6) (angle 82))"),
        pad("12", "smd", "custom", "30 3 20", "1 1", '"F.Cu" "F.Mask"', PRIMITIVES),
        pad("13", "connect", "rect", "33 3", "2 2", '"In1.Cu"'),
        pad("14", "smd", "rect", "36 3 10", "2 1", '"F.Cu" "B.Mask" "User.1" "In2.Cu"'),
        pad("15", "thru_hole", "rect", "39 3 10", "2 1", '"F&B.Cu" "*.Mask"', "(drill 0.5)"),
        pad("16", "smd", "rect", "42 3 10", "2 1", '"F.Cu" "F.Paste" "B.Paste"'),
        pad("", "np_thru_hole", "circle", "45 3", "1 1", all_cu, "(drill 1)"),
    ]


def graphic_items(ref: str) -> list[str]:
    pts = "(pts (xy 0 0) (xy 1 0) (xy 0 1))"
    layers = ("F.Cu", "F.Adhes", "F.Paste", "F.SilkS", "F.Fab", "In1.Cu", "Margin", "Dwgs.User", "User.1", "User.2", "B.SilkS")
    return [
        *(_line(layer, 4 + i / 7) for i, layer in enumerate(layers)),
        f'(fp_line (start 1 0) (end 3 5) {STROKE} (layers "F.Cu" "F.Mask") (solder_mask_margin 0.1) (uuid "%s"))',
        f'(fp_arc (start 1 0) (mid 2 0.5) (end 3 0) {STROKE} (layer "F.Mask") (uuid "%s"))',
        f'(fp_arc (start 1 0) (mid 2 -1.2) (end 3 0) {STROKE} (layer "F.SilkS") (uuid "%s"))',
        f'(fp_circle (center 1 2) (end 2 3) {STROKE} (fill no) (layer "F.Fab") (uuid "%s"))',
        f'(fp_rect (start -5 -3) (end 2 1) {STROKE} (fill no) (layer "F.CrtYd") (uuid "%s"))',
        f'(fp_poly (pts (xy 0 0) (xy 1 0) (arc (start 1 0) (mid 1.5 0.5) (end 1 1)) (xy 0 1)) {STROKE} (fill yes) (layer "F.SilkS") (uuid "%s"))',
        f'(fp_curve (pts (xy 0 0) (xy 1 2) (xy 2 1) (xy 3 0)) {STROKE} (layer "F.Fab") (uuid "%s"))',
        f'(fp_poly {pts} {STROKE} (fill hatch) (layer "F.SilkS") (uuid "%s"))',
        f'(fp_poly {pts} {STROKE} (fill reverse_hatch) (layer "F.SilkS") (uuid "%s"))',
        f'(fp_text user "ko" (at 1 2 0) (layer "F.SilkS" knockout) (uuid "%s") (effects {FONT}))',
        '(fp_text user "f" (at 1 4 0) (layer "F.SilkS") (uuid "%s") (effects (font (size 1 1) (thickness 0.15) (bold yes) '
        '(italic yes) (line_spacing 1.2))))',
        f'(group "g" (uuid "{ident(ref + "/group")}") (members "{ident(ref + "/2")}" "{ident(ref + "/3")}"))',
        '(model "x.step" (hide yes) (opacity 0.5) (offset (xyz 1 2 3)) (scale (xyz 1 2 1)) (rotate (xyz 10 20 30)))',
    ]


def zone_items(x: float, y: float) -> list[str]:
    ko = "(keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))"
    thermal = "(thermal_gap 0.5) (thermal_bridge_width 0.5)"
    head = '(uuid "%s") (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25)'
    return [
        f'(zone (net "") (layer "F.Cu") {head} (priority 3) (fill yes (mode hatch) {thermal} (smoothing fillet) (radius 0.2) (hatch_thickness 1) '
        f'(hatch_gap 1.5) (hatch_orientation 30) (hatch_border_algorithm hatch_thickness) (hatch_min_hole_area 0.15)) (polygon (pts (xy {x + 1} {y + 1}) '
        f'(xy {x + 4} {y + 1}) (xy {x + 4.123457} {y + 3}))) (filled_polygon (layer "F.Cu") (island) (pts (xy {x + 1.1} {y + 1.1}) '
        f'(xy {x + 3.8} {y + 1.1}) (xy {x + 3.9} {y + 2.8}))))',
        f'(zone (net "") (layer "B.Cu") {head} (fill {thermal} (island_removal_mode 2) (island_area_min 5)) '
        f'(polygon (pts (xy {x + 1} {y - 1}) (xy {x + 4} {y - 1}) (xy {x + 4} {y - 3}))))',
        f'(zone (net "") (layers "F.Cu" "In1.Cu") {head} (name "ko") {ko} (fill {thermal}) (polygon (pts (xy {x - 1} {y + 1}) (xy {x - 4} {y + 1}) '
        f'(arc (start {x - 4} {y + 1}) (mid {x - 5} {y + 2}) (end {x - 4} {y + 3})) (xy {x - 4} {y + 3}))))',
        f'(zone (net "") (layers "F&B.Cu") {head} {ko} (placement (enabled no) (sheetname "")) (fill {thermal}) '
        f'(polygon (pts (xy {x - 1} {y - 1}) (xy {x - 4} {y - 1}) (xy {x - 4} {y - 3}))))',
        f'(point (at {x + 1} {y + 2}) (size 1) (layer "F.Fab") (uuid "%s"))',
    ]


EXTRA = ('(version 20260206) (generator "pcbnew") (generator_version "10.0") (placed yes) (descr "d") (tags "t") (path "/a") (sheetname "s") (sheetfile "f.kicad_sch") (clearance 0.3) (solder_mask_margin 0.1) '
         '(solder_paste_margin -0.1) (solder_paste_margin_ratio -0.1) (zone_connect 1) (net_tie_pad_groups "1, 2") (duplicate_pad_numbers_are_jumpers no) '
         '(jumper_pad_groups ("1" "2")) (units (unit (name "A") (pins "1" "2"))) (component_classes (class "HV")) (embedded_fonts no)')


def legacy() -> list[str]:
    """A footprint as KiCad 7 wrote it: tstamp, tedit, a bare hide and unlocked, widths without a stroke, net numbers."""
    t = "(tstamp %s)"
    effects = f"(effects {FONT})"
    items = [
        f'(fp_text reference "L1" (at 0 -2 -90) (layer "F.SilkS") {effects} {t})',
        f'(fp_text value "v" (at 0 2 -90 unlocked) (layer "F.Fab") hide (effects {FONT} (justify left)) {t})',
        f'(fp_text user "u" (at 1 3 90 unlocked) (layer "F.SilkS") (effects {FONT} (justify left)) {t})',
        f'(fp_line (start 1 1) (end 2 3) (width 0.12) (layer "F.SilkS") {t})',
        f'(fp_circle (center 1 1) (end 2 3) (width 0.12) (fill none) (layer "F.CrtYd") {t})',
        f'(fp_arc (start 1 0) (mid 2 0.5) (end 3 0) (stroke (width 0.1) (type solid)) (layer "F.Fab") {t})',
        f'(pad "1" smd roundrect (at 1 2 -60) (size 2 1) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (net 1 "A") {t})',
        f'(pad "2" thru_hole rect (at -1 2 270) (size 2 1) (drill 0.5 (offset 0.3 0.1)) (layers "*.Cu" "*.Mask") (net 2 "B") {t})',
        f'(zone (net 1) (net_name "A") (layer "F.Cu") {t} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25) (filled_areas_thickness no) '
        '(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 31 31) (xy 34 31) (xy 34 33))))',
    ]
    filled = [item.replace("%s", ident(f"L1/{i}")) for i, item in enumerate(items)]
    return [f'(footprint "Test:L1" (layer "F.Cu") (tedit 5A02FF57) (tstamp {ident("L1")}) (at 30 30 -90) (descr "d") (attr smd) {" ".join(filled)})']


def every_token(copper: int = 4) -> list[str]:
    """Footprints that hold, between them, every token the flip handles, at several angles and on both sides."""
    out = []
    for i, angle in enumerate((0, 90, -135, 180)):
        x = 25 + 45 * i
        out += [
            fp(f"T{i}", x, 20, angle, *text_items(False)),
            fp(f"U{i}", x, 40, angle, *text_items(True)),
            fp(f"P{i}", x, 70, angle, *pad_items(copper), attr="through_hole"),
            fp(f"G{i}", x, 100, angle, *graphic_items(f"G{i}"), extra=EXTRA, attr="smd board_only exclude_from_pos_files exclude_from_bom dnp"),
            fp(f"Z{i}", x, 130, angle, *zone_items(x, 130)),
        ]
    return [*out, fp("B0", 25, 160, 30, '(fp_line (start 1 1) (end 2 3) (stroke (width 0.1) (type solid)) (layer "B.SilkS") (uuid "%s"))',
                     pad("1", "smd", "rect", "2 1 75", "2 1", '"B.Cu" "B.Mask"'), side="B")]


# --------------------------------------------------------------------------- comparing raw tokens


def children(node, name: str) -> list:
    return [c for c in node.children if not c.is_atom and c.name == name]


def uuid_of(node) -> str | None:
    found = children(node, "uuid") or children(node, "tstamp")
    return str(found[0].children[0].value) if found else None


def footprints(root) -> dict[str, object]:
    return {uuid_of(n): n for n in children(root, "footprint")}


def _groups(node) -> dict:
    """The child lists of ``node`` by name and uuid (KiCad sorts a footprint's items when it saves), else by place.
    Items that share a uuid (some demo pads do) stand together."""
    out: dict = {}
    for child in node.children:
        if not child.is_atom:
            own = uuid_of(child)
            key = (child.name, own) if own else (child.name, sum(k[0] == child.name for k in out))
            out.setdefault(key, []).append(child)
    return out


def _same(a: list, b: list, tolerance: float) -> bool:
    return len(a) == len(b) and all(
        abs(x - y) <= tolerance if isinstance(x, (int, float)) and isinstance(y, (int, float)) else x == y
        for x, y in zip(a, b, strict=True))


def differences(ours, kicad, where: str = "", tolerance: float = 1.5e-6) -> list[str]:
    """Every raw token in which two nodes differ. Numbers are equal within ``tolerance`` (1 nm is KiCad's own unit);
    the names in a ``(layers ...)`` are a set."""
    where = f"{where}/{ours.name}"
    out = []
    a, b = ([c.value for c in n.children if c.is_atom] for n in (ours, kicad))
    if ours.name == "layers":
        a, b = sorted(a), sorted(b)
    if not _same(a, b, tolerance):
        out.append(f"{where}: {a} is not KiCad's {b}")
    ours_by, kicad_by = _groups(ours), _groups(kicad)
    for key in ours_by.keys() | kicad_by.keys():
        left, right = list(ours_by.get(key, [])), list(kicad_by.get(key, []))
        while left and right:
            node = left.pop()
            found = [differences(node, other, where, tolerance) for other in right]
            best = min(range(len(right)), key=lambda i: len(found[i]))
            out += found[best]
            right.pop(best)
        out += [f"{where}: only {who}: {write_layer.serialise(n, compact=True)[:160]}"
                for who, rest in (("ours", left), ("KiCad", right)) for n in rest]
    return out
