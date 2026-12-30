"""Connector pin labels on the silkscreen, taken from the schematic (issue 521).

``propose_connector_pin_labels`` (dry run) plans one board-level silk text per pin of the named connectors;
``confirm_connector_pin_labels`` writes them onto a new board revision. A wrong label is worse than none:

* **What a label says.** The only source is kicad-cli's netlist of the schematic, matched to the pads by pad
  number, never by order or position. The text is the schematic pin name; a generic one (``Pin_1``, ``P1``,
  ``1``, none) is replaced by the net name without its sheet path. A net KiCad named itself (``Net-(...)``,
  ``unconnected-(...)``) names nothing, so that pin gets no label and is listed.
* **Or the caller's map.** With ``pin_map`` (issue 769) the text is the caller's, and a pin gets it only when its net is
  the expected one; ``through`` names one series resistor to that net (``_through``). Every other pin of a mapped
  connector, and every mapped pin that fails, is listed in ``refused`` and its earlier label stays, unchecked.
* **Disagreement refuses the connector.** Reference, symbol link, library footprint, the net of every pad and
  the pin name stored on a copper pad must be there and be what the netlist says; one difference refuses the whole
  connector, and none of its labels is touched. A numbered pad without a net and without a pin is only listed.
* **Where it goes.** On the footprint's own side (mirrored on the back), next to its pad: clear of every pad
  and via with its mask opening, silk item, courtyard and other mask opening of that side and of the board edge, and
  nearer to its own pad than to any other. A pin without such a place is listed. A board text whose size does not follow
  from its characters counts as KiCad plots it (``drawn_text``). Where the length of such a text is not certain, its line
  across the board is not free, a label that stands there stays, unchecked, and so does one whose pin would have room but for such a line or the other labels. Other silk that cannot be measured blocks
  its side: nothing is placed, moved or removed for want of room there, because unknown is never free. A label that no
  pin uses any more goes there too.
* **Its own labels only.** A label's uuid is derived from the footprint's symbol link and the pad number (``_uid``), so
  a later run finds, updates or removes exactly the labels this tool made, also after the footprint was placed again.
  Labels under a link no footprint has are removed, unless they still stand right at the pads of a footprint outside the run.
  Existing labels are settled first, for every connector, before a new one is placed. A locked or grouped one is
  never changed, only judged. Every other text is an obstacle.

The confirm reloads the revision, compares every node, plans again on the reloaded board (nothing may be left to
change) and compares kicad-cli's DRC before and after: one new finding of any severity refuses the write.

Positions come from raw tokens (hard rule 2). Test seams ``netlist_exporter`` and ``drc`` are keywords of the
Python functions only; the tool layer does not expose them.
"""

from __future__ import annotations

import fnmatch
import hashlib
import math
import re
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon, box

from boardproof import checkpoint, copper_edge, drawn_text, drc_compare, footprint_silk, kicad_cli, raw_geometry, silk_minimums, silk_overlap, spec_check, write_layer
from boardproof import schematic_import as si
from boardproof import verify_board as gate
from boardproof.manufacturing_profiles.board_rules import read_board_project_rules

DEFAULT_CLEARANCE_MM = 0.15
_MAX_GAP_MM = 8.0  # a label farther than this from its pad no longer reads as that pad's label
_STEP_MM = 0.25
_EPS = 1e-6
_TAG = "521ab015"  # first uuid block of every label this tool makes; the rest is derived (``_uid``)
_LAYERS = {"front": ("F.SilkS", "F.Cu", "F.Mask", "F.CrtYd"), "back": ("B.SilkS", "B.Cu", "B.Mask", "B.CrtYd")}
_SHAPES = {"line", "rect", "circle", "arc", "poly", "curve"}
_CURVE_TOL = 0.05  # a bezier is sampled at 32 points

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board or schematic changed since the proposal was made: re-run propose_connector_pin_labels"
_KEPT = "nothing was written and the revision_token is still valid"


class _Refused(Exception):
    """The whole call cannot be answered; the message is the reason."""


# --- what a label says ---------------------------------------------------------------------------

_GENERIC = re.compile(r"(pin|pad)?[ _]?\d*|p_?\d+|~", re.IGNORECASE)
_AUTO_NET = ("Net-(", "unconnected-(")
# KiCad's UnescapeString (common/string_utils.cpp): how a net name stores these characters
_ESCAPES = {
    "dblquote": '"', "quote": "'", "lt": "<", "gt": ">", "backslash": "\\", "slash": "/", "bar": "|",
    "comma": ",", "colon": ":", "space": " ", "dollar": "$", "tab": "\t", "return": "\n", "brace": "{",
}  # fmt: skip


def _unescape(name: str) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: _ESCAPES.get(m.group(1), m.group(0)), name)


def label_text(number: str, pin_name: str, net: str) -> tuple[str, str]:
    """``(text, source)`` with source ``pin_name`` or ``net_name``, or ``("", reason)``."""
    if pin_name.lower() == "mountpin":
        return "", "a mounting pin, not a signal"
    if not _GENERIC.fullmatch(pin_name) and pin_name.lower() not in (number.lower(), f"pin_{number}".lower()):
        text, source = _unescape(pin_name), "pin_name"
    elif not net or net.startswith(_AUTO_NET):
        return "", f"no useful name: the pin name {pin_name!r} is generic and the net {net!r} is not named by the designer"
    else:
        text, source = _unescape(net.rsplit("/", 1)[-1]), "net_name"
    if not text.strip() or text != text.strip() or not text.isprintable():
        return "", f"the {source} {text!r} is empty or holds blanks at its ends, a line break or a control character"
    if "${" in text or "@{" in text:
        return "", f"the {source} {text!r} holds a text variable, which KiCad would replace"
    return text, source


def _read_schematic(sch: Path, exporter: Any) -> dict:
    """kicad-cli's netlist: ``components`` by reference and ``pins`` {reference: {number: [(net, pin name)]}}."""
    netlist, raw, nodes = si._load_netlist(sch, exporter)
    si._check_schematic(sch, netlist, raw, nodes)
    records = {r["reference"]: r for r in raw}
    components = {
        c.reference: {
            "footprint": c.footprint,
            "paths": {(records[c.reference]["sheet_tstamps"] or "/").rstrip("/") + "/" + u for u in records[c.reference]["uuids"]},
            **{key: records[c.reference][key] for key in ("part", "value", "dnp", "variants")},
        }
        for c in netlist.components
    }
    pins: dict[str, dict[str, list[tuple[str, str]]]] = {}
    for net in netlist.nets:
        for node in net.nodes:
            name, suffix = node.pin_function or "", f"_{node.pin}"
            if name and not name.endswith(suffix):
                # KiCad 10 writes every pinfunction as <name>_<number> (measured, 10.0.9); another form is never guessed
                raise _Refused(f"the netlist names pin {node.reference}.{node.pin} {name!r}, not in KiCad 10's <name>_<number> form")
            pins.setdefault(node.reference, {}).setdefault(str(node.pin), []).append((net.name, name.removesuffix(suffix)))
    return {"components": components, "pins": pins}


# --- the caller's map ----------------------------------------------------------------------------

_MAP_ITEM = {
    "reference": spec_check.need(spec_check.text), "pin": spec_check.need(spec_check.text), "label": spec_check.need(spec_check.text),
    "net": spec_check.need(spec_check.string), "through": spec_check.may(spec_check.text),
}  # fmt: skip
_RESISTOR_PARTS = {"R", "R_US", "R_Small", "R_Small_US"}
_RESISTANCE = re.compile(r"(?!0\d)(\d+([.,]\d+)?\s*[RrkKMG]?|\d+[RrkKM]\d+)\s*(\u03a9|\u2126|[Oo]hm)?")


def _read_map(pin_map: Any) -> dict[str, dict[str, dict]]:
    """``{reference: {pin: item}}`` of the caller's list; raises ``ValueError`` on anything but the documented form."""
    if bad := spec_check.problems(pin_map, _MAP_ITEM, "pin_map"):
        raise ValueError(bad)
    out: dict[str, dict[str, dict]] = {}
    for i, item in enumerate(pin_map):
        text = item["label"]
        # printable ASCII only: the character widths of _text_extent are measured for it
        if not (text.isascii() and text.isprintable() and text == text.strip()) or "${" in text or "@{" in text:
            raise ValueError(f"pin_map[{i}]: the label must be printable ASCII without blanks at its ends and without a text variable: {text!r}")
        pins = out.setdefault(item["reference"], {})
        if item["pin"] in pins:
            raise ValueError(f"pin_map names pin {item['pin']} of {item['reference']} twice")
        pins[item["pin"]] = dict(item)
    return out


def _copper_pads(fps: list[Any], table: dict[int, str]) -> list[tuple[int, str, str]]:
    """``(footprint index, pad number, net)`` of every pad on copper."""
    return [
        (i, str(pad.values[0]) if pad.values else "", raw_geometry.net_name(pad, table) or "")
        for i, fp in enumerate(fps) for pad in _kids(fp, "pad") if raw_geometry.is_on_copper(pad)
    ]  # fmt: skip


def _through(ref: str, pin: str, item: dict, net: str, sch: dict, fps: list[Any], by_ref: dict, table: dict[int, str]) -> tuple[dict | None, str]:
    """Whether the resistor ``item["through"]`` alone leads from pin ``ref``.``pin`` on ``net`` to the expected net:
    ``(what was traced, "")`` or ``(None, why it is not proven)``."""
    res, want = item["through"], item["net"]
    comp, pins = sch["components"].get(res), sch["pins"].get(res, {})
    if comp is None:
        return None, f"the schematic has no part {res}"
    if comp.get("part") not in _RESISTOR_PARTS or set(pins) != {"1", "2"} or any(len(v) != 1 for v in pins.values()):
        return None, f"{res} is not a resistor symbol with the two pins 1 and 2 (one of {', '.join(sorted(_RESISTOR_PARTS))})"
    if not _RESISTANCE.fullmatch(comp.get("value", "")):
        return None, f"the value {comp.get('value', '')!r} of {res} is not a plain resistance"
    if comp.get("dnp") is not False or comp.get("variants") is not False:
        return None, f"{res} is marked do-not-populate or has design variants"
    why = _disagreements(res, [fps[i] for i in by_ref.get(res, [])], sch, table)
    if why:
        return None, f"{res} differs between board and schematic: {'; '.join(why)}"
    fp = fps[by_ref[res][0]]
    if any("dnp" in [str(v) for v in c.values] for c in _kids(fp, "attr")):
        return None, f"the footprint of {res} is marked do-not-populate"
    near = [p for p in ("1", "2") if pins[p][0][0] == net]
    if not net or net.startswith("unconnected-(") or len(near) != 1:
        return None, f"{res} does not have exactly one pin on the pin's net {net!r}"
    far = pins["2" if near[0] == "1" else "1"][0][0]
    if far != want:
        return None, f"{res} leads to {far!r}, not to {want!r}"
    members = {(r, p) for r, entries in sch["pins"].items() for p, nets in entries.items() if any(n == net for n, _ in nets)}
    here = {(by_ref[ref][0], pin), (by_ref[res][0], near[0])}
    on_board = {(i, number) for i, number, n in _copper_pads(fps, table) if n == net}
    if members != {(ref, pin), (res, near[0])} or on_board != here:
        return None, f"{res} is not proven in series: the net {net!r} holds more than pin {pin} of {ref} and pin {near[0]} of {res}"
    return {"reference": res, "value": comp["value"], "pin_net": net}, ""


def _check_map(ref: str, wanted: dict[str, dict], sch: dict, fps: list[Any], by_ref: dict, table: dict[int, str]) -> tuple[dict, dict]:
    """The mapped connector ``ref`` pin by pin: ``({pin: (label, expected net, traced or None)}, {pin: why not})``. Every pin of
    the map, of the schematic and of the footprint's copper pads is in one of the two."""
    pads = _copper_pads(fps, table)
    nets: dict[str, set[str]] = {}
    for i, number, net in pads:
        if number and i in by_ref.get(ref, []):
            nets.setdefault(number, set()).add(net)
    pins = sch["pins"].get(ref, {})
    good: dict[str, tuple] = {}
    bad: dict[str, str] = {}
    for n in sorted({*nets, *pins, *wanted}, key=si._natural_key):
        item = wanted.get(n)
        if item is None:
            bad[n] = "the map does not name this pin"
        elif n not in nets:
            bad[n] = "the board has no copper pad with this number on the part"
        elif n not in pins:
            bad[n] = "the schematic has no pin with this number"
        elif len(pins[n]) != 1:
            bad[n] = f"the netlist lists this pin {len(pins[n])} times"
        else:
            net, want, traced = pins[n][0][0], item["net"], None
            unused = net.startswith("unconnected-(") and all(not b or b.startswith("unconnected-(") for b in nets[n])
            same = nets[n] == {net}
            if "through" in item:
                traced, why = _through(ref, n, item, net, sch, fps, by_ref, table) if same and len(by_ref[ref]) == 1 else (None, "board and schematic do not agree on the pin's net")
                if traced is None:
                    bad[n] = f"not traced through {item['through']}: {why}"
                    continue
            elif not (unused if not want else same and net == want):
                bad[n] = f"the map expects {f'net {want!r}' if want else 'an open pin'}; the board has {sorted(nets[n])}, the schematic {net!r}"
                continue
            good[n] = (item["label"], want, traced)
    return good, bad


# --- the board --------------------------------------------------------------------------------------


def _kids(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _footprints(root: Any) -> list[Any]:
    return _kids(root, "footprint")


def _link(fp: Any) -> str:
    """The footprint's symbol link ``(path "/sheet/symbol")``; "" without one."""
    path = _kids(fp, "path")
    return str(path[0].values[0]) if path and path[0].values else ""


def _uid(link: str, number: str) -> str:
    """The label's uuid: tag, 40 bits of the footprint's symbol link, 48 bits of the pad number (version 8, RFC 9562)."""
    f = hashlib.sha256(link.lower().encode()).hexdigest()
    p = hashlib.sha256(number.encode()).hexdigest()
    return f"{_TAG}-{f[:4]}-8{f[4:7]}-8{f[7:10]}-{p[:12]}"


def _label_text(node: Any) -> str:
    values = _content(node).values
    return str(values[0]) if values else ""


def _owned(root: Any) -> dict[str, Any]:
    return {u: n for n in _kids(root, "gr_text") if (u := raw_geometry.direct_uuid(n)).startswith(_TAG + "-")}


def _disagreements(ref: str, fps: list[Any], sch: dict, table: dict[int, str]) -> list[str]:
    """Every way the board's connector ``ref`` differs from the schematic's; empty means they agree."""
    comp = sch["components"].get(ref)
    if comp is None:
        return ["the schematic's netlist has no such part"]
    if len(fps) != 1:
        return [f"{len(fps)} footprints on the board have this reference"]
    fp, why = fps[0], []
    lib = str(fp.values[0]) if fp.values else ""
    if lib != comp["footprint"]:
        why.append(f"the board has footprint {lib!r}, the schematic {comp['footprint']!r}")
    if not _link(fp):
        why.append("the footprint has no link to a symbol of the schematic")
    elif _link(fp) not in comp["paths"]:
        why.append("the footprint is linked to another symbol of the schematic")
    pins, seen = sch["pins"].get(ref, {}), set()
    for pad in _kids(fp, "pad"):
        number = str(pad.values[0]) if pad.values else ""
        net = raw_geometry.net_name(pad, table)
        if not raw_geometry.is_on_copper(pad):  # a paste or mask opening is no pad of its pin
            if net and net not in {want for want, _ in pins.get(number, [])}:
                why.append(f"pad {number!r} without copper is on net {net!r}, which its pin is not")
            continue
        if number not in pins:
            if net:
                why.append(f"pad {number!r} is on net {net!r} but the schematic has no such pin")
            continue
        seen.add(number)
        if len(pins[number]) != 1:
            why.append(f"the netlist lists pin {number} {len(pins[number])} times")
            continue
        want, name = pins[number][0]
        open_pin = want.startswith("unconnected-(") and (not net or net.startswith("unconnected-("))
        if net != want and not open_pin:
            why.append(f"pad {number} is on net {net!r}, the schematic says {want!r}")
        stored = [str(c.values[0]) for c in _kids(pad, "pinfunction") if c.values]
        if name and not stored:
            why.append(f"pad {number} stores no pin name, the schematic says {name!r}")
        if stored and stored[0] not in (name, f"{name}_{number}"):  # older boards store the name without the number
            why.append(f"pad {number} stores the pin name {stored[0]!r}, the schematic says {name!r}")
    why += [f"pin {number} has no pad" for number in pins if number not in seen]
    return list(dict.fromkeys(why))


def _item_layers(node: Any) -> set[str]:
    return {str(v) for tag in ("layer", "layers") for c in _kids(node, tag) for v in c.values}


def _old_lock(node: Any) -> int | None:
    """Where the bare ``locked`` of KiCad's old text form stands among the children: before the content, ``(gr_text locked
    "TEXT" ...)`` or ``(fp_text user locked "TEXT" ...)``, the only place KiCad 10 loads it from. None without it."""
    i = 1 if node.name == "fp_text" else 0
    lead = node.children[i : i + 2]
    return i if node.name in _TEXTS - {"property"} and len(lead) == 2 and all(c.is_atom for c in lead) and str(lead[0].value) == "locked" else None


def _content(node: Any) -> Any:
    """``node`` without an old bare lock, so that its values start with its content."""
    i = _old_lock(node)
    if i is None:
        return node
    return SimpleNamespace(name=node.name, values=[*node.values[:i], *node.values[i + 1 :]], find=node.find,
                           children=[*node.children[:i], *node.children[i + 1 :]])  # fmt: skip


def _text_extent(text: str, height: float) -> tuple[float, float]:
    """Half width and half height of a centred one-line stroke-font text, without its stroke. Measured with KiCad
    10.0.9's pcbnew over every printable ASCII character: advance up to 1.333 em for the wide ones, 1.048 em for
    the rest; +-0.668 em for characters without a descender or a bracket's reach, +-0.906 em for all."""
    width = sum(2.0 if ord(c) > 126 else 1.37 if c in "mMW%&+-<=>@" else 1.06 for c in text)
    deep = any(ord(c) > 126 or c in "gjpqy#$()/;@[]\\{}|" for c in text)
    return width * height / 2, (0.955 if deep else 0.69) * height


def _text_polygon(text: str, at: tuple[float, float, float], height: float, thickness: float) -> Polygon:
    hx, hy = _text_extent(text, height)
    hx, hy = hx + thickness / 2, hy + thickness / 2
    return Polygon([raw_geometry.place(at[:2], at[2], p) for p in ((-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy))])


def _cached_outline(node: Any) -> Any:
    """The box of a board text in a TrueType face from KiCad's own ``(render_cache "text" angle (polygon ...))``,
    whose points are page coordinates (measured on the royalblue54L_feather demo). None without a cache; a cache of
    another text, angle or place is stale and raises."""
    cache = _kids(node, "render_cache")
    font = node.find("effects").find("font") if node.find("effects") is not None else None
    if not cache or font is None or font.find("face") is None:
        return None
    x, y, angle = raw_geometry.at_of(node, "text")
    size = max(raw_geometry.num(v, "text size") for v in font.find("size").values)
    points = [(raw_geometry.num(p.values[0], "x"), raw_geometry.num(p.values[1], "y")) for p in silk_minimums._descendants(cache[0]) if p.name == "xy"]
    if not points or str(cache[0].values[0]) != str(node.values[0]) or raw_geometry.num(cache[0].values[1], "angle") != angle:
        raise ValueError("the stored outline of this TrueType text is stale")
    outline = box(min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
    if outline.distance(Point(x, y)) > size:
        raise ValueError("the stored outline of this TrueType text is not at its place")
    return outline.buffer(_CURVE_TOL)


def _shape_geometry(node: Any, origin: tuple, angle: float, ref: str) -> Any:
    """The area of one graphic or text on the page; raises where it cannot be measured."""
    node = _content(node)
    kind = node.name.removeprefix("gr_").removeprefix("fp_")
    if kind in _SHAPES:
        alias = SimpleNamespace(name=f"fp_{kind}", find=node.find, children=node.children, values=node.values)
        local, closed, _ = footprint_silk._points(alias)
        half = footprint_silk._width(alias) / 2 + (_CURVE_TOL if kind == "curve" else footprint_silk._CHORD_TOL)
        pts = [raw_geometry.place(origin, angle, p) for p in local]
        if len(pts) == 1:
            return Point(pts[0]).buffer(half)
        if closed and footprint_silk._filled(alias) and len(pts) > 2:
            return Polygon(pts).buffer(half)
        return LineString(pts + pts[:1] if closed else pts).buffer(half)
    if "knockout" in {str(v) for c in _kids(node, "layer") for v in c.values[1:]}:
        raise ValueError("a knockout text's filled box is not measured")
    if node.name == "gr_text" and (cached := _cached_outline(node)) is not None:
        return cached
    if node.name == "gr_text":  # same outline reader; its content is the first value, not the second
        node = SimpleNamespace(name="fp_text", values=["user", *node.values], find=node.find, children=node.children)
    elif kind == "text_box":
        node = SimpleNamespace(name="fp_text_box", values=node.values, find=node.find, children=node.children)
    local, text_angle, half = silk_overlap._text_outline(node, ref)
    if kind == "text_box":
        return Polygon([raw_geometry.place(origin, angle, p) for p in local]).buffer(half)
    x, y, _ = raw_geometry.at_of(node, "text")
    anchor = raw_geometry.place(origin, angle, (x, y))
    return Polygon([raw_geometry.place(anchor, text_angle, p) for p in local]).buffer(half)


def _hidden(node: Any) -> bool:
    """Unlike ``silk_overlap._hidden``, a visible text that reads "hide" is not hidden."""
    node = _content(node)
    return silk_minimums._is_hidden(node, node.find("effects"), 2 if node.name in ("property", "fp_text") else 1)


_TEXTS = {"gr_text", "gr_text_box", "fp_text", "fp_text_box", "property"}


def _mask_margin(*nodes: Any) -> float:
    """The largest solder mask margin that one of ``nodes`` sets, never below 0: a pad, its footprint and the board setup, or
    a graphic and the board setup. KiCad takes the innermost one; the largest can only keep a label further away."""
    return max([0.0, *_mask_margins(nodes)])


def _mask_margins(nodes: tuple) -> list[float]:
    found = [c for n in nodes if n is not None for tag in ("solder_mask_margin", "pad_to_mask_clearance") for c in _kids(n, tag)]
    return [raw_geometry.num(c.values[0], c.name) for c in found]


def effective_mask_margin(*nodes: Any) -> float:
    """The margin KiCad plots: the first of ``nodes`` (innermost first: pad, footprint, board setup) that sets one that is
    not 0; a margin of 0 counts as not set (kicad-cli 10.0.9, GitHub issue 740)."""
    return next((value for value in _mask_margins(nodes) if value), 0.0)


def _side_view(root: Any, side: str, skip: set[str], pcb: Path | None = None) -> dict:
    """What a label on ``side`` must keep clear of. ``skip``: uuids of this tool's labels that are planned anew. ``pcb``, the
    file of ``root``, lets KiCad plot the board texts the readers here cannot size; without it they are unmeasured."""
    silk, copper, mask, courtyard = _LAYERS[side]
    masks = {mask, "*.Mask", "F&B.Mask"}
    watched = {silk, "*.SilkS", "F&B.SilkS", *masks}
    items: list[Any] = []
    pads: list[tuple[tuple[int, str], Any]] = []
    unmeasured: list[str] = []
    plotted: list[Any] = []  # board texts measured by KiCad's plot
    other_side: list[tuple[int, str]] = []  # numbered pads with nothing on this side
    setup = next(iter(_kids(root, "setup")), None)
    for index, (fp, node) in enumerate(zip(raw_geometry.read_footprints(root), _footprints(root), strict=True)):
        for pad, pad_node in zip(fp.pads, _kids(node, "pad"), strict=True):
            on = set(pad.layers)
            on_copper = pad.may_be_on(copper)
            if on_copper or on & masks or pad.kind in ("thru_hole", "np_thru_hole"):
                pads.append(((index, pad.number if on_copper else ""), Polygon(raw_geometry.pad_ring(pad, f"footprint {fp.reference or '?'}"))))
                items.append(pads[-1][1].buffer(_mask_margin(pad_node, node, setup), join_style="mitre"))
            else:
                other_side.append((index, pad.number))
    for index, owner in enumerate([None, *_footprints(root)]):
        ref = raw_geometry.reference_of(owner) if owner is not None else ""
        x, y, angle = raw_geometry.at_of(owner, f"footprint {ref or index}") if owner is not None else (0.0, 0.0, 0.0)
        for node in (owner or root).children:
            if node.is_atom or node.name in ("pad", "footprint") or raw_geometry.direct_uuid(node) in skip:
                continue
            if node.name == "via" and _item_layers(node) & {copper, "*.Cu", "F&B.Cu"}:
                vx, vy, _ = raw_geometry.at_of(node, "via")
                sizes = [raw_geometry.num(v, "via size") for c in silk_minimums._descendants(node) if c.name == "size" for v in c.values]
                if not sizes:
                    raise _Refused("a via has no readable size")
                items.append(Point(vx, vy).buffer(max(sizes) / 2 + _mask_margin(setup)))
            if not _item_layers(node) & watched or node.name in ("via", "layers", "setup"):
                continue
            if node.name in _TEXTS and _hidden(node):
                continue
            if owner is None and pcb is not None and drawn_text.needs_plot(node):
                plotted.append(node)
                continue
            try:
                if node.name not in _TEXTS and node.name.removeprefix("gr_").removeprefix("fp_") not in _SHAPES:
                    raise ValueError("this kind of item is not measured")
                shape = _shape_geometry(node, (x, y), angle, ref)
                # KiCad's gerber grows a shape or track on copper and mask by its own margin, else the board's (measured, 10.0.9);
                # one on the mask alone and a text are not grown there but are here, which only keeps a label further away
                items.append(shape.buffer(_mask_margin(node, setup)) if _item_layers(node) & masks else shape)
            except (ValueError, TypeError, IndexError) as exc:
                unmeasured.append(f"{node.name} {f'of {ref}' if ref else raw_geometry.direct_uuid(node)}: {exc}")
        if owner is not None:
            corners = raw_geometry.courtyard_extent(owner, courtyard)
            if corners:
                b = box(min(p[0] for p in corners), min(p[1] for p in corners), max(p[0] for p in corners), max(p[1] for p in corners))
                items.append(Polygon([raw_geometry.place((x, y), angle, p) for p in b.exterior.coords[:-1]]))
    drawn = drawn_text.measure(root, pcb, plotted) if plotted else drawn_text.Drawn()
    items += [area.buffer(_mask_margin(setup)) if layer in masks else area for layer, area in drawn.areas.items() if not area.is_empty]
    unmeasured += [f"{u['node'].name} {raw_geometry.direct_uuid(u['node'])}: {u['reason']}" for u in drawn.unmeasured]
    return {"silk": silk, "items": items, "pads": pads, "unmeasured": unmeasured, "other_side": other_side,
            "unsure": [(u["geom"], u["reason"]) for u in drawn.unsure]}


# --- where a label goes ------------------------------------------------------------------------------


class _Space:
    """The free space of one side; ``labels`` takes the placed ones. ``lines``: whether the lines of texts of uncertain length are taken."""

    def __init__(self, view: dict, board: Any, clearance: float, lines: bool = True) -> None:
        self.view, self.board, self.clearance = view, board, clearance
        self.other_side = view["other_side"]
        self.keys = [k for k, _ in view["pads"]]
        self.pads = [g for _, g in view["pads"]]
        self.pad_tree = STRtree(self.pads)
        self.lines = view["unsure"] if lines else []
        self.tree = STRtree([*view["items"], *(line for line, _ in self.lines)])  # each pad is in it with its mask opening
        self.labels: dict[str, Any] = {}  # by uuid
        self.olds: dict[str, Any] = {}  # earlier labels that may have to stay where they stand, until they get another place
        self.own: dict[tuple[int, str], list[Any]] = {}
        for k, g in view["pads"]:
            self.own.setdefault(k, []).append(g)

    def fits(self, label: Any, key: tuple[int, str], extra: list[Any] = (), uuid: str = "", olds: bool = True) -> bool:
        """Clear of everything but the label ``uuid`` itself (and of ``self.olds`` unless ``olds`` is false), inside the board, and
        nearer to a pad of ``key`` than to any other pad."""
        need = self.clearance + _EPS
        if not self.board.contains(label) or len(self.tree.query(label, predicate="dwithin", distance=need)):
            return False
        if any(label.distance(other) < need for other in (*(g for u, g in self.labels.items() if u != uuid), *extra)):
            return False
        if olds and any(label.distance(other) < need for u, other in self.olds.items() if u != uuid):
            return False
        own = min(label.distance(g) for g in self.own[key])
        near = self.pad_tree.query(label, predicate="dwithin", distance=own + _EPS)
        return own <= _MAX_GAP_MM + _EPS and all(self.keys[i] == key for i in near)


def _doubt(space: _Space, shapes: list[Any], reach: float) -> str:
    """The board texts of uncertain length whose line comes within ``reach`` of one of ``shapes``, the nearest first; "" without one."""
    near = [(min(line.distance(g) for g in shapes), why) for line, why in space.lines]
    found = [why for gap, why in sorted(near) if gap < reach + _EPS]
    return found[0] + (f"; and {len(found) - 1} more" if found[1:] else "") if found else ""


def _upright(angle: float, side: str) -> float:
    """``angle`` or its half turn, whichever reads from below or from the right as seen from ``side`` (a mirrored
    text turns the same way on the page, so from the back 90 degrees reads as -90)."""
    a = round((angle + 90.0) % 180.0 - 90.0, 6)  # in [-90, 90)
    return 90.0 if side == "front" and a == -90.0 else a + 0.0


def _support(geom: Any, d: tuple[float, float], c: tuple[float, float]) -> float:
    return max((x - c[0]) * d[0] + (y - c[1]) * d[1] for x, y in geom.exterior.coords)


def _spot(space: _Space, pin: dict, direction: float, turn: float, style: dict, taken: list[Any]) -> tuple[list[float], float, Any] | None:
    """The nearest free place of ``pin``'s label from one of its pads towards ``direction`` (degrees), its text
    turned by ``turn`` against that direction: ``([x, y, angle], gap, polygon)``."""
    angle = _upright(direction + turn, style["side"])
    d = raw_geometry.place((0.0, 0.0), direction, (1.0, 0.0))
    reach = _support(_text_polygon(pin["text"], (0.0, 0.0, angle), style["height"], style["thickness"]), d, (0.0, 0.0))
    for pad in pin["pads"]:
        c = (pad.centroid.x, pad.centroid.y)
        start = _support(pad, d, c) + reach + space.clearance + 0.01
        for k in range(int(_MAX_GAP_MM / _STEP_MM) + 1):
            way = start + k * _STEP_MM
            at = [round(c[0] + d[0] * way, 4) + 0.0, round(c[1] + d[1] * way, 4) + 0.0, angle]
            polygon = _text_polygon(pin["text"], tuple(at), style["height"], style["thickness"])
            if space.fits(polygon, pin["key"], taken, pin["uuid"]):
                return at, k * _STEP_MM, polygon
    return None


def _room(space: _Space, pin: dict, fp_angle: float, style: dict) -> Any | None:
    """A free place for ``pin``'s label when it is the only one to place, the one where it stands first; None without one."""
    at = pin["old"]["at"] if pin["old"] is not None else None
    if at is not None and not (at[2] - _upright(at[2], style["side"])) % 360.0:
        polygon = _text_polygon(pin["text"], tuple(at), style["height"], style["thickness"])
        if space.fits(polygon, pin["key"], uuid=pin["uuid"]):
            return polygon
    for quarter in range(4):
        for turn in (0.0, 90.0):
            if (spot := _spot(space, pin, fp_angle + 90.0 * quarter, turn, style, [])) is not None:
                return spot[2]
    return None


def _arrange(space: _Space, pins: list[dict], fp_angle: float, style: dict) -> None:
    """Give each pin its ``at``: the direction and text turn that place most of the connector's labels come first,
    so the labels of one row line up; the pins left over try the next best one."""
    left = list(pins)
    while left:
        best: tuple | None = None
        for quarter in range(4):
            for turn in (0.0, 90.0):
                taken: list[Any] = []
                found: list[tuple[dict, list[float]]] = []
                gaps = 0.0
                for pin in left:
                    spot = _spot(space, pin, fp_angle + 90.0 * quarter, turn, style, taken)
                    if spot is not None:
                        found.append((pin, spot[0]))
                        gaps += spot[1]
                        taken.append(spot[2])
                flat = bool(found) and found[0][1][2] == 0.0
                score = (len(found), -round(gaps / max(len(found), 1), 3), flat)
                if found and (best is None or score > best[0]):
                    best = (score, found, taken)
        if best is None:
            return
        for pin, at in best[1]:
            pin["at"] = at
        space.labels.update((pin["uuid"], polygon) for (pin, _), polygon in zip(best[1], best[2], strict=True))
        left = [p for p in left if "at" not in p]


# --- the plan ----------------------------------------------------------------------------------------


def _label_state(node: Any) -> dict:
    """A label node as this module compares it, from raw tokens (``None`` for a token that is not there)."""
    node = _content(node)
    effects = node.find("effects")
    font = effects.find("font") if effects is not None else None
    size = [float(v) for v in font.find("size").values] if font is not None and font.find("size") is not None else []
    thickness = font.find("thickness") if font is not None else None
    justify = effects.find("justify") if effects is not None else None
    return {
        "text": str(node.values[0]) if node.values else None,
        "at": [v + 0.0 for v in raw_geometry.at_of(node, "a pin label")],
        "layer": [str(v) for c in _kids(node, "layer") for v in c.values],
        "size": size,
        "thickness": float(thickness.values[0]) if thickness is not None else None,
        "justify": [str(v) for v in justify.values] if justify is not None else [],
        "plain": not _hidden(node) and (font is None or font.find("face") is None),
    }


def _wanted(text: str, at: list[float], style: dict) -> dict:
    return {
        "text": text, "at": [float(v) for v in at], "layer": [_LAYERS[style["side"]][0]], "size": [style["height"]] * 2,
        "thickness": style["thickness"], "justify": ["mirror"] if style["side"] == "back" else [], "plain": True,
    }  # fmt: skip


def _locked(node: Any) -> bool:
    """A board text's lock, new or old form; the text itself may read "locked"."""
    flag = _kids(node, "locked")
    return _old_lock(node) is not None or bool(flag and (not flag[0].values or str(flag[0].values[0]) == "yes"))


def _pin_texts(fp: Any, pins: dict, table: dict[int, str]) -> set[tuple[str, str]]:
    """``(pad number as in a label's uuid, text)`` of every label the footprint's pads could have, by the board or the schematic."""
    found = {(number, name, net) for number, entries in pins.items() for net, name in entries}
    for pad in _kids(fp, "pad"):
        number = str(pad.values[0]) if pad.values else ""
        stored = [str(c.values[0]) for c in _kids(pad, "pinfunction") if c.values]
        found.add((number, stored[0].removesuffix(f"_{number}") if stored else "", raw_geometry.net_name(pad, table) or ""))
    return {(_uid("", number)[24:], label_text(number, name, net)[0]) for number, name, net in found}


def _owners(root: Any, fps: list[Any], orphans: dict[str, Any], covered: set[int], sch: dict, table: dict[int, str]) -> dict[str, str]:
    """``{uuid prefix: reference}`` of the earlier labels without a link that still are the labels of a footprint outside the
    run, whose symbol got a new link. Proven by place and content, for one label of the set at least: its nearest pad on its
    side, at most 8 mm away, has its number and could have its text; and the footprint has a pad for every label of the set.
    A set that is in this way a covered connector's own is that one's, so the run replaces it."""
    found: dict[str, set[int]] = {}
    for side in _LAYERS if orphans else ():
        pads = _side_view(root, side, set())["pads"]
        for uid, node in orphans.items():
            if _LAYERS[side][0] not in _label_state(node)["layer"]:
                continue
            try:
                shape = _own_polygon(node)
            except (ValueError, TypeError, IndexError):
                shape = Point(raw_geometry.at_of(node, "a pin label")[:2])
            gap, index, number = min(((shape.distance(g), *key) for key, g in pads), default=(math.inf, 0, ""))
            pins = sch["pins"].get(raw_geometry.reference_of(fps[index]), {})
            if gap > _MAX_GAP_MM + _EPS or uid[24:] != _uid("", number)[24:] or (uid[24:], _label_text(node)) not in _pin_texts(fps[index], pins, table):
                continue
            numbers = {_uid("", str(p.values[0]))[24:] for p in _kids(fps[index], "pad") if p.values}
            if {u[24:] for u in orphans if u[:24] == uid[:24]} <= numbers:
                found.setdefault(uid[:24], set()).add(index)
    return {prefix: raw_geometry.reference_of(fps[min(at)]) for prefix, at in found.items() if not at & covered}


def _select(root: Any, refs: list[str]) -> tuple[list[str], list[str]]:
    """The board's references that match ``refs`` (exact names or ``*`` patterns), and the entries that match none."""
    names = sorted({raw_geometry.reference_of(fp) for fp in _footprints(root)} - {""}, key=si._natural_key)
    hits = {r: [r] if r in names else [n for n in names if fnmatch.fnmatchcase(n, r)] for r in refs}
    chosen = {n for found in hits.values() for n in found}
    return [n for n in names if n in chosen], [r for r, found in hits.items() if not found]


def _plan(root: Any, sch: dict, refs: list[str] | None, clearance: float, height: float, thickness: float, pcb: Path | None = None,
          wanted: dict | None = None) -> dict:
    """Every label of the chosen connectors: ``labels`` (action new, updated or kept), ``removed``, ``not_labelled``
    and ``refused``. The board is only read; ``pcb`` is its file (``_side_view``). ``wanted``, the caller's map
    (``_read_map``), takes the place of ``refs``."""
    try:
        board = copper_edge._board_area(root).buffer(-clearance - copper_edge._SLACK)
    except ValueError as exc:
        raise _Refused(f"the board edge is not understood: {exc}") from exc
    # KiCad fills the mask where no disc as wide as this fits between openings (measured, 10.0.9). One that fits beside every
    # edge and corner of a label with its clearance around it is at most 2 * 1.414 / 0.414 = 6.8 clearances wide
    web = max([0.0, *(raw_geometry.num(c.values[0], c.name) for s in _kids(root, "setup") for c in _kids(s, "solder_mask_min_width"))])
    if web > min(6 * clearance, height) + _EPS:
        raise _Refused(f"solder_mask_min_width is {web:g} mm: KiCad may join mask openings across a label; lower it or raise clearance_mm")
    table = raw_geometry.net_table(root)
    fps = _footprints(root)
    by_ref: dict[str, list[int]] = {}
    for i, fp in enumerate(fps):
        by_ref.setdefault(raw_geometry.reference_of(fp), []).append(i)
    links = Counter(_link(fp) for fp in fps)
    owned = _owned(root)
    members = {str(v) for g in _kids(root, "group") for m in _kids(g, "members") for v in m.values}
    frozen = {u: "locked" if _locked(n) else "in a group" for u, n in owned.items() if _locked(n) or u in members}
    if wanted is None:
        chosen, unknown = _select(root, refs)
    else:
        chosen, unknown = sorted(set(wanted) & set(by_ref), key=si._natural_key), sorted(set(wanted) - set(by_ref), key=si._natural_key)
    out: dict[str, list] = {"labels": [], "removed": [], "not_labelled": [], "refused": []}
    for ref in unknown:
        named = {"pads": sorted(wanted[ref], key=si._natural_key)} if wanted else {}
        out["refused"].append({"reference": ref, "reasons": ["no footprint on the board matches"], **named})

    accepted: list[dict] = []
    pin_refusals: list[dict] = []
    for ref in chosen:
        index = by_ref[ref][0]
        why, link = _disagreements(ref, [fps[i] for i in by_ref[ref]], sch, table), _link(fps[index])
        if not why and links[link] > 1:
            why = [f"{links[link]} footprints have this symbol link, so their labels could not be told apart"]
        good, bad = _check_map(ref, wanted[ref], sch, fps, by_ref, table) if wanted else ({}, {})
        if why:
            why += [f"pin {n}: {reason}" for n, reason in bad.items()]
            stale = [u for u in owned if link and u[:24] == _uid(link, "")[:24]]
            entry = {"reference": ref, "reasons": why}
            out["refused"].append({**entry, "existing_labels_not_checked": len(stale)} if stale else entry)
            continue
        accepted.append({"ref": ref, "index": index, "link": link, "prefix": _uid(link, "")[:24], "side": raw_geometry._side(fps[index]),
                         "angle": raw_geometry.at_of(fps[index], ref)[2], "map": good if wanted else None, "held": set()})  # fmt: skip
        for number, reason in bad.items():
            uid = _uid(link, number)
            if uid in owned:  # nothing about this pin is proven, so its earlier label is neither changed nor removed
                accepted[-1]["held"].add(uid)
                reason += f"; its earlier label {_label_text(owned[uid])!r} stays, unchecked"
            pin_refusals.append({"reference": ref, "pad": number, "reasons": [reason]})

    alive = {_uid(link, "")[:24] for link in links if link}
    orphans = {u for u in owned if u[:24] not in alive}
    # a connector that was refused or lost its link may be the one an orphan belongs to: then the orphan stays and is listed
    unsure = bool(out["refused"]) or any(not _link(fp) and raw_geometry.reference_of(fp) in sch["components"] for fp in fps)
    owners = _owners(root, fps, {u: owned[u] for u in orphans}, {c["index"] for c in accepted}, sch, table)
    out["refused"] += pin_refusals  # after ``unsure``: a refused pin holds only the orphans that may be its own
    held_numbers = {_uid("", r["pad"])[24:] for r in pin_refusals}  # its earlier label under an old link has its pad number
    leaving = set() if unsure else {u for u in orphans if u[:24] not in owners and u[24:] not in held_numbers}
    kept = {u for c in accepted for u in c["held"]}  # these stay as they are, so the new labels keep clear of them
    planned = {u for u in owned if u[:24] in {c["prefix"] for c in accepted} and u not in kept} | leaving
    views: dict[str, dict] = {}
    held: dict[str, dict[str, Any]] = {}  # side -> the locked or grouped labels; they stay whatever the plan says, so everything else keeps clear
    for side in {c["side"] for c in accepted}:
        view, held[side] = views.setdefault(side, _side_view(root, side, planned, pcb)), {}
        for uid in planned & set(frozen):
            if view["silk"] in _label_state(owned[uid])["layer"]:
                try:
                    held[side][uid] = _own_polygon(owned[uid])
                except (ValueError, TypeError, IndexError) as exc:
                    drawn = drawn_text.measure(root, pcb, [owned[uid]]) if pcb is not None else None
                    if drawn is None or drawn.unmeasured or drawn.unsure:
                        view["unmeasured"].append(f"pin label {uid}: {exc}")
                    else:
                        held[side][uid] = drawn.areas[view["silk"]]

    # The place a pin's label could have if the texts of uncertain length were as short as KiCad draws them here and no other label
    # were planned. It depends on nothing this tool writes, so the plan of the written board finds the same (``_verify``).
    bare = {side: _Space(view, board, clearance, lines=False) for side, view in views.items() if view["unsure"]}
    for side, space in bare.items():
        space.labels.update(held[side])
    rooms: dict[str, Any] = {}

    def room(conn: dict, row: dict) -> Any | None:
        if conn["side"] in bare and row["uuid"] not in rooms:
            rooms[row["uuid"]] = _room(bare[conn["side"]], row, conn["angle"], conn["style"])
        return rooms.get(row["uuid"])

    # An earlier label that such a text may leave without a place stays, so the others keep clear of it until it has another one
    olds: dict[str, dict[str, Any]] = {side: {} for side in views}
    while True:
        conns, listed = [dict(c) for c in accepted], {"not_labelled": []}
        spaces = {side: _Space(view, board, clearance) for side, view in views.items()}
        more = False
        for side, space in spaces.items():
            space.labels.update(held[side])
            space.olds.update(olds[side])
        for conn in conns:
            _settle(conn, sch["pins"].get(conn["ref"], {}), spaces[conn["side"]], owned, frozen, (height, thickness), listed)
            stands = {r["uuid"]: r["stands"] for r in conn["rows"] if "at" not in r and r["old"] is not None and room(conn, r) is not None}
            for uid, polygon in {**conn["standing"], **stands}.items():
                if uid not in olds[conn["side"]]:
                    olds[conn["side"]][uid], more = polygon, True
        if not more:  # each round adds one at least
            break
    out["not_labelled"] += listed["not_labelled"]
    for conn in conns:
        for row in conn["rows"]:
            if "at" in row:
                spaces[conn["side"]].olds.pop(row["uuid"], None)
    more = True
    while more:  # a label that got another place leaves its old one to the pins still without
        more = False
        for conn in conns:
            left = [r for r in conn["rows"] if "at" not in r]
            _arrange(spaces[conn["side"]], left, conn["angle"], conn["style"])
            for row in left:
                if "at" in row and spaces[conn["side"]].olds.pop(row["uuid"], None) is not None:
                    more = True
    for conn in conns:
        _report(conn, spaces[conn["side"]], owned, frozen, {r["uuid"]: g for r in conn["rows"] if "at" not in r and (g := room(conn, r)) is not None}, out)
    for uid in sorted(orphans):
        entry = {"reference": None, "text": _label_text(owned[uid]), "uuid": uid}
        if uid in frozen or uid not in planned:
            if uid[:24] in owners:
                entry["may_belong_to"] = owners[uid[:24]]
            add = "name it in refs too" if wanted is None else "name its pins in pin_map too"
            why = (
                f"it is {frozen[uid]}" if uid in frozen
                else f"it may belong to {owners[uid[:24]] or 'a footprint without a reference'}, which this run does not cover: {add}" if uid[:24] in owners
                else "it may belong to a connector that was refused or has no symbol link" if unsure
                else "it may be the earlier label of a refused pin with its pad number"
            )  # fmt: skip
            out["not_labelled"].append({**entry, "reason": f"no footprint has this earlier label's symbol link any more; it stays because {why}"})
        else:
            out["removed"].append(entry)
    return out


def _own_polygon(node: Any) -> Any:
    state = _label_state(node)
    if state["plain"] and state["text"] and state["text"].isprintable() and len(state["size"]) == 2 and state["justify"] in ([], ["mirror"]):
        return _text_polygon(state["text"], tuple(state["at"]), max(state["size"]), state["thickness"])
    return _shape_geometry(node, (0.0, 0.0), 0.0, "")


def _settle(conn: dict, pins: dict, space: _Space, owned: dict, frozen: dict, size: tuple[float, float], out: dict) -> None:
    """Decide the text of each pin of ``conn`` and keep every existing label whose place is right for it, also where a
    person moved it. ``rows`` are the pins that get a label (``at`` once it has a place, ``stands`` where the earlier one is),
    ``used`` the labels that stay, ``standing`` those of them in the line of a text of uncertain length."""
    side, view = conn["side"], space.view
    style = conn["style"] = {"side": side, "height": size[0], "thickness": size[1]}
    rows, used = conn["rows"], conn["used"] = [], set(conn["held"])
    standing = conn["standing"] = {}  # earlier labels in the line of a text of uncertain length: they stay
    source_name = "the schematic" if conn["map"] is None else "the map"

    def skip(number: str, reason: str) -> None:
        out["not_labelled"].append({"reference": conn["ref"], "pad": number, "reason": reason})

    mapped = conn["map"]
    numbers = [n for i, n in dict.fromkeys(space.keys + space.other_side) if i == conn["index"] and n and n not in pins and mapped is None]
    for number in sorted(numbers, key=si._natural_key):
        skip(number, "the schematic has no pin for this pad, and it is on no net")
    chosen = [kv for kv in pins.items() if mapped is None or kv[0] in mapped]
    for number, ((net, pin_name),) in sorted(chosen, key=lambda kv: si._natural_key(kv[0])):
        if mapped is None:
            (text, source), extra = label_text(number, pin_name, net), {}
        else:
            text, want, traced = mapped[number]
            source, extra = "pin_map", {"expected_net": want, **({"through": traced} if traced else {})}
        uid, key = _uid(conn["link"], number), (conn["index"], number)
        old = _label_state(owned[uid]) if uid in owned else None
        if not text:
            skip(number, source)
            continue
        if key not in space.own:
            skip(number, "the pad is not on the footprint's own side")
            continue
        if view["unmeasured"]:
            odd, note = view["unmeasured"], ""
            if old is not None:  # nothing is known about its place, so it is neither moved nor removed
                used.add(uid)
                note = "; its label stays, unchecked" + ("" if old["text"] == text else f": it says {old['text']!r}, {source_name} {text!r}")
            skip(number, f"{view['silk']} is not fully measured ({odd[0]}{f'; and {len(odd) - 1} more' if odd[1:] else ''}){note}")
            continue
        row = {"key": key, "number": number, "text": text, "source": source, "net": net, "pin_name": pin_name, "uuid": uid, "extra": extra,
               "pads": space.own[key], "old": old}  # fmt: skip
        if old is not None:
            try:
                stands = _own_polygon(owned[uid])
            except (ValueError, TypeError, IndexError):
                stands = _text_polygon(old["text"] or text, tuple(old["at"]), *size)
            row["stands"] = stands
            if doubt := _doubt(space, [stands], space.clearance):
                used.add(uid)
                standing[uid] = stands  # an obstacle through ``olds``, from the next round of ``_plan`` on
                says = "" if old["text"] == text else f": it says {old['text']!r}, {source_name} {text!r}"
                skip(number, f"its label stays, unchecked{says}; it stands in the line of a text on {view['silk']} that may be longer than here ({doubt})")
                continue
        if old is not None and not (old["at"][2] - _upright(old["at"][2], side)) % 360.0:
            polygon = _text_polygon(text, tuple(old["at"]), *size)
            if space.fits(polygon, key, uuid=uid, olds=old != _wanted(text, old["at"], style)):  # one that is right as it is stays right
                row["at"] = old["at"]
                if uid not in frozen:
                    space.labels[uid] = polygon
        if uid in frozen:
            used.add(uid)
            if old["text"] != text:
                skip(number, f"its label is {frozen[uid]} and stays as it is; it says {old['text']!r}, {source_name} {text!r}")
                continue
            if "at" not in row or old != _wanted(text, old["at"], style):
                skip(number, f"its label is {frozen[uid]} and stays as it is, but its place, size, layer or style is not right")
                continue
        rows.append(row)


def _report(conn: dict, space: _Space, owned: dict, frozen: dict, rooms: dict[str, Any], out: dict) -> None:
    """The rows of ``conn`` as result entries, and its earlier labels that no pin uses any more. ``rooms``: the place
    of each pin without ``at`` that would have one but for the texts of uncertain length and the other labels."""
    silk = _LAYERS[conn["side"]][0]
    for row in conn["rows"]:
        if "at" not in row:
            note = ""
            if row["uuid"] in rooms:
                place = [rooms[row["uuid"]]]
                if doubt := _doubt(space, place, space.clearance):
                    note = f"; not free: the line of a text that may be longer than here ({doubt})"
                else:
                    note = f"; other labels take it, and a text that may be longer than here may limit where they can go ({_doubt(space, place, math.inf)})"
                if row["old"] is not None:
                    conn["used"].add(row["uuid"])
                    note += f"; its label stays, unchecked: it says {row['old']['text']!r}"
            out["not_labelled"].append({"reference": conn["ref"], "pad": row["number"],
                                        "reason": f"no room for {row['text']!r} next to the pad on {silk}{note}"})  # fmt: skip
            continue
        conn["used"].add(row["uuid"])
        old, new = row["old"], _wanted(row["text"], row["at"], conn["style"])
        entry = {"reference": conn["ref"], "pad": row["number"], "text": row["text"], "source": row["source"], "pin_name": row["pin_name"],
                 "net": row["net"], "layer": silk, "at": row["at"], "uuid": row["uuid"],
                 "action": "new" if old is None else "kept" if old == new else "updated", **row["extra"]}  # fmt: skip
        if entry["action"] == "updated":
            entry["before"] = {"text": old["text"], "at": old["at"]}
        out["labels"].append(entry)
    for uid, node in owned.items():
        if uid[:24] != conn["prefix"] or uid in conn["used"]:
            continue
        entry = {"reference": conn["ref"], "text": _label_text(node), "uuid": uid}
        if uid in frozen:
            out["not_labelled"].append({**entry, "reason": f"this earlier label no longer applies but is {frozen[uid]}: remove it in KiCad"})
        else:
            out["removed"].append(entry)


# --- propose and confirm ---------------------------------------------------------------------------


def _number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _style(pcb: Path, clearance: Any, height: Any, thickness: Any) -> tuple[float, float, float]:
    """The clearance, text height and stroke to use: never below the project's silkscreen minimums."""
    for name, value in (("clearance_mm", clearance), ("text_height_mm", height), ("text_thickness_mm", thickness)):
        if value is not None and not _number(value):
            raise ValueError(f"{name} must be a positive number, got {value!r}")
    rules = read_board_project_rules(pcb)
    raw = rules.get("project_rules_raw") or {}
    if rules["status"] == "incomplete":
        raise _Refused(f"the board's text minimums cannot be read: {rules['reason']}")
    rule_file = pcb.with_suffix(".kicad_dru")
    if rule_file.is_file() and "solder_mask_expansion" in rule_file.read_text(encoding="utf-8", errors="replace"):
        raise _Refused(f"{rule_file.name} sets a solder_mask_expansion rule, so the size of the mask openings is not known")
    least_h = max(silk_minimums.DEFAULT_MIN_HEIGHT_MM, float(raw.get("min_text_height") or 0))
    least_t = max(silk_minimums.DEFAULT_MIN_THICKNESS_MM, float(raw.get("min_text_thickness") or 0))
    t = least_t if thickness is None else float(thickness)
    h = max(least_h, 4 * t) if height is None else float(height)
    if h < least_h - _EPS or t < least_t - _EPS:
        raise ValueError(f"text {h} mm high with a {t} mm stroke is below the silkscreen minimums ({least_h} mm and {least_t} mm)")
    if t > h / 4 + _EPS:
        raise ValueError(f"a {t} mm stroke needs a text at least {4 * t:g} mm high: KiCad draws at most a quarter of the height")
    return max(float(clearance), float(raw.get("min_silk_clearance") or 0)), h, t


def _changes(plan: dict) -> bool:
    return bool(plan["removed"]) or any(row["action"] != "kept" for row in plan["labels"])


@drc_compare.names_checks_off(warnings=True, links=True)
@checkpoint.reads_before_issue
def propose_connector_pin_labels(
    pcb_path: str | Path,
    refs: list[str] | None = None,
    schematic_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    clearance_mm: float = DEFAULT_CLEARANCE_MM,
    text_height_mm: float | None = None,
    text_thickness_mm: float | None = None,
    pin_map: list[dict] | None = None,
    *,
    netlist_exporter: Any = None,
) -> dict:
    """Dry run: every label the named connectors would get, and every pin or connector that gets none. Writes nothing."""
    if (refs is None) == (pin_map is None):
        return {"status": "error", "reason": "give either refs or pin_map, not both and not neither"}
    wanted = None
    if pin_map is not None:
        try:
            wanted = _read_map(pin_map)
        except ValueError as exc:
            return {"status": "error", "reason": str(exc)}
    elif not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r for r in refs):
        return {"status": "error", "reason": "refs must be a non-empty list of reference strings"}
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    sch = Path(schematic_path) if schematic_path else src.with_suffix(".kicad_sch")
    checkpoint.mark_file(sch)
    if not sch.is_file():
        return {"status": "incomplete", "reason": f"schematic not found: {sch}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_pin_labels")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the new board revision")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        clearance, height, thickness = _style(src, clearance_mm, text_height_mm, text_thickness_mm)
    except ValueError as exc:
        return {"status": "error", "reason": str(exc)}
    except _Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    try:
        plan = _plan(write_layer.load(src), _read_schematic(sch, netlist_exporter), refs, clearance, height, thickness, src, wanted)
    except (si._Blocked, _Refused) as exc:
        return {"status": "blocked", "revision_token": None, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never a guessed label
        return {"status": "incomplete", "reason": f"could not plan the labels: {exc}"}
    base = {
        **plan, "text_height_mm": height, "text_thickness_mm": thickness, "clearance_mm": clearance,
        "summary": {**Counter(row["action"] for row in plan["labels"]), **{k: len(plan[k]) for k in ("removed", "not_labelled", "refused")}},
    }  # fmt: skip
    if not _changes(plan):
        status = "refused" if plan["refused"] and not plan["labels"] else "nothing_to_do"
        return {"status": status, "revision_token": None, "reason": "no label to add, change or remove", **base}
    payload = {"sch": str(sch.resolve()), "out_dir": str(out_dir), "refs": None if refs is None else list(refs), "wanted": wanted, "style": (clearance, height, thickness), "plan": plan}
    try:
        token = _PENDING.issue(src, payload, extra_files=(sch,))
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), **base,
        "note": "creates a new board revision; the original is untouched. Call confirm_connector_pin_labels to apply.",
    }  # fmt: skip


def _label_node(row: dict, style: tuple[float, float, float]) -> Any:
    from kicad_tools.sexp import SExp

    _, height, thickness = style
    effects = SExp.list("effects", SExp.list("font", SExp.list("size", height, height), SExp.list("thickness", thickness)))
    if row["layer"].startswith("B."):
        effects.append(SExp.list("justify", write_layer.symbol("mirror")))
    return SExp.list(
        "gr_text", write_layer.string(row["text"]), SExp.list("at", *row["at"]),
        SExp.list("layer", write_layer.string(row["layer"])), SExp.list("uuid", write_layer.string(row["uuid"])), effects,
    )  # fmt: skip


def _apply(root: Any, plan: dict, style: tuple[float, float, float]) -> None:
    gone = {row["uuid"] for row in plan["removed"]}
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "gr_text" or raw_geometry.direct_uuid(c) not in gone]
    owned = _owned(root)
    for row in plan["labels"]:
        if row["action"] == "updated":
            owned[row["uuid"]].children[:] = _label_node(row, style).children
        elif row["action"] == "new":
            last = max(i for i, c in enumerate(root.children) if not c.is_atom and c.name in ("footprint", "gr_text"))
            root.children.insert(last + 1, _label_node(row, style))


def _others(root: Any, touched: set[str]) -> list[str]:
    """Every top-level node but the touched labels, as text and in file order."""
    return [
        write_layer.serialise(c, compact=True) for c in root.children
        if not write_layer.is_net_declaration(c) and not (c.name == "gr_text" and raw_geometry.direct_uuid(c) in touched)
    ]  # fmt: skip


def _findings(report: dict, pcb: Path, root: Any) -> dict:
    """Every DRC finding of any severity, open links included, by its items' uuids, which this module's copy keeps, for
    ``drc_compare.new_findings``. A list of any kind at KiCad's limit refuses, because a new warning counts here too."""
    return drc_compare.judged_run(report, pcb, root, warnings=True, links=True, by_uuid=True)


def _write(src: Path, entry: dict, tmp: Path, netlist_exporter: Any, drc: Any) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), max_bytes=gate._MAX_COPY_BYTES)
    root = write_layer.load(pcb)
    sch = _read_schematic(Path(entry["sch"]), netlist_exporter)
    plan = _plan(root, sch, entry["refs"], *entry["style"], pcb, entry["wanted"])
    if plan != entry["plan"]:
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    before = _findings((drc or kicad_cli.run_drc)(pcb), pcb, root)
    touched = {row["uuid"] for row in (*plan["labels"], *plan["removed"])}
    others = _others(root, touched)
    _apply(root, plan, entry["style"])
    write_layer.save(root, pcb)
    return {"pcb": pcb, "sch": sch, "plan": plan, "others": others, "touched": touched, "before": before, "drc": drc}


def _verify(state: dict, entry: dict) -> dict:
    """From a fresh parse: every other node unchanged, each label exactly as planned, nothing left to plan, and no
    DRC finding that the source does not have."""
    pcb, plan, (clearance, height, thickness) = state["pcb"], state["plan"], entry["style"]

    def fail(reason: str, item: str, expected: Any, actual: Any) -> None:
        raise checkpoint.NotVerified(f"CRITICAL: {reason}", [checkpoint.mismatch(pcb.name, item, expected, actual)])

    fresh = write_layer.load(pcb)
    others = _others(fresh, state["touched"])
    if others != state["others"]:
        fail("something other than the pin labels changed", "nodes that are no planned label", len(state["others"]), len(others))
    labels = [n for n in _kids(fresh, "gr_text") if raw_geometry.direct_uuid(n) in state["touched"]]
    got = sorted((raw_geometry.direct_uuid(n), _label_state(n)) for n in labels) if len(labels) == len(plan["labels"]) else labels
    want = sorted(
        (r["uuid"], _wanted(r["text"], r["at"], {"side": "back" if r["layer"].startswith("B.") else "front", "height": height, "thickness": thickness}))
        for r in plan["labels"]
    )
    if got != want:
        fail("a pin label is not as planned after the reload", "pin labels", [w[1] for w in want], [_label_state(n) for n in labels])
    again = _plan(fresh, state["sch"], entry["refs"], clearance, height, thickness, pcb, entry["wanted"])
    if _changes(again):
        moved = [r for r in again["labels"] if r["action"] != "kept"] + again["removed"]
        fail("a written pin label is not free or not right in the saved revision", "labels that would change again", [], moved)
    new = drc_compare.new_findings(state["before"], _findings((state["drc"] or kicad_cli.run_drc)(pcb), pcb, fresh), pcb.name)
    if new:
        raise checkpoint.NotVerified(
            f"KiCad's DRC reports {drc_compare.new_finding_reason(new, 'finding(s) that the source board does not have')} (first: {new[0].get('description')})",
            [checkpoint.mismatch(pcb.name, f"DRC {f.get('type')}", "absent", {"severity": f.get("severity"), "items": f.get("items")}) for f in new],
        )
    return {**plan, "drc_new_findings": 0, "drc_findings_before": sum(len(state["before"][s]) for s in drc_compare.SECTIONS)}


@drc_compare.names_checks_off(warnings=True, links=True)
def confirm_connector_pin_labels(pcb_path: str | Path, revision_token: str, *, netlist_exporter: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new board revision, verified from a fresh reload and by DRC before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the new board revision")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp, netlist_exporter, drc),
        verify=lambda tmp, state: _verify(state, entry),
        success="applied",
        before_verified="the pin labels failed before a revision was verified",
        note=_KEPT,
    )
    if built.get("stale") or built["status"] == "applied":
        _PENDING.spend(revision_token)
    if built["status"] == "applied":
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = (
            "only this tool's own labels were added, changed or removed, and KiCad's DRC reports nothing the source board "
            "does not have. This is no verdict on the board: only a verify_board PASS is one."
        )
    return built
