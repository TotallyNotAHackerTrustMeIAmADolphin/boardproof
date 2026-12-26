"""DC resistance, loss and current crowding between pads of a net (GitHub issue 561).

Read-only. The copper is the one ``copper_width`` draws (tracks, pads, via rings, the stored zone fill confirmed by a
refill of a scratch copy, less every drill), so what that tool cannot draw gives no figure here either. ``sheet_current``
solves it as thin sheets, one per layer, joined by the barrels of vias and plated pads, and returns a proven range for
the drawn model. What the model leaves out is in ``NOT_CHECKED``.

P9: a copper thickness or barrel length the board does not state, unsupported or unconfirmed copper, or a range that does
not close makes the path ``incomplete`` with no figure. Nothing here is a verdict on the board.

With a time limit the whole calculation runs in a child process (``_resistance_worker``) that hands over each finished path and is
ended at the limit with everything it started, so no single long step can overrun it. A path that was not finished is
``not_calculated``: no figure, no picture and not a word on how far it had come.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import copper_width as cw
from boardproof import raw_geometry, spec_check, write_layer

MAX_PATHS = 20
MAX_PADS = 200
WINDOW_MM = 0.5
SPOTS = 3
SPOT_APART_MM = 2.0
_SPOT_SHARE = 0.1  # a place with under a tenth of the highest sheet current is not a tight spot
VIAS_SHOWN = 5
RESISTIVITY_20C = 1.724e-5  # ohm mm, annealed copper (IACS)
PER_KELVIN = 0.00393
TIME_LIMIT_S = (5, 3600)
_SIMPLIFY_MM = 0.002
_GROW_MM = 0.003  # contacts are drawn this much larger, so no sliver of simplified outline is left beside them

NOT_CHECKED = [
    "Terminals are ideal: a surface pad is one potential over its whole area, a drilled pad is one potential at its hole wall on "
    "every layer; drilled pads that share their number with a surface pad are its thermal vias, not terminals. Solder, lead, "
    "contact and component resistance are not included.",
    "Copper thickness is the board's nominal stackup value (or copper_um), via plating is via_plating_um around the drill size "
    "taken as the finished hole. Etching, plating spread, surface finish and solder on open copper are not included.",
    "Drills between the terminals carry current only in their plating (no filling, solder or lead). Overlapping drills "
    "are one barrel with their common outline.",
    "A ring of a pad or via with unused layers removed, which KiCad keeps only where a track connects, is not drawn (the file does "
    "not say whether it is there; rings_not_drawn counts them on the net). A track that reaches the hole still joins its barrel.",
    "One copper temperature everywhere: self-heating, temperature rise and fusing are not calculated. DC only, no skin effect "
    "or inductance.",
    "One net per path: a path through a shunt, fuse, switch or connector is asked for net by net. The whole current enters at "
    "source and leaves at sink; other loads on the net are not seen.",
    "Copper beyond a board edge or slot is not cut off (DRC reports that). Copper graphics without a net are not drawn.",
    f"Outlines are simplified by up to {_SIMPLIFY_MM} mm and terminals and barrels drawn {_GROW_MM} mm larger, so gaps and necks under "
    "about 0.01 mm are not told apart.",
    "tightest_spots are sought on a 0.04 mm grid and at the mesh triangles with the highest current; a neck narrower than that grid "
    "can be missing from them (never from the resistance).",
    "Not DRC, not a rating, not a verdict on the board and not verify_board.",
]


class _BadStackup(ValueError):
    pass


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _number(value: Any, low: float, high: float) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and low <= value <= high


def _bad_path(path: Any) -> str | None:
    if not isinstance(path, dict) or set(path) != {"net", "source", "sink", "current_a"}:
        return 'needs exactly the keys net, source, sink and current_a' + spec_check.hint(path, ("net", "source", "sink", "current_a"))
    if not isinstance(path["net"], str) or not path["net"]:
        return "net must be a net name"
    for side in ("source", "sink"):
        pads = path[side]
        if not isinstance(pads, list) or not pads or len(pads) > MAX_PADS or not all(isinstance(p, str) and p for p in pads):
            return f'{side} must be a list of 1 to {MAX_PADS} "REF.number" strings'
    if set(path["source"]) & set(path["sink"]):
        return "a pad is both source and sink"
    if not _number(path["current_a"], 1e-9, 1e5):
        return "current_a must be a number in (0, 100000]"
    return None


def _stackup(root: Any, layers: list[str], given: Any) -> tuple[dict[str, float], list[float | None], str]:
    """(copper mm per layer, mm between the middles of neighbouring copper layers or None when unknown, where the
    copper thickness comes from)."""
    setup = root.find("setup")
    stack = setup.find("stackup") if setup is not None else None
    copper: dict[str, float] = {}
    between: list[float | None] = [None] * (len(layers) - 1)
    if stack is not None:
        order: list[str] = []
        gap: float | None = 0.0
        for node in stack.find_all("layer"):
            name = str(node.values[0]) if node.values else ""
            thick = [raw_geometry.num(t.values[0] if t.values else None, "thickness") for t in node.find_all("thickness")]
            if any(not math.isfinite(t) or t < 0 for t in thick):
                raise _BadStackup(f"the stackup thickness of {name!r} is not usable")
            kind = node.find("type")
            if (kind is not None and [str(v) for v in kind.values] == ["copper"]) != (name in layers):
                raise _BadStackup(f"the stackup layer {name!r} does not fit the board's copper layers")
            if name in layers:
                if len(thick) == 1 and thick[0] > 0:
                    copper[name] = thick[0]
                if order:
                    between[len(order) - 1] = gap
                order.append(name)
                gap = 0.0
            elif order and order[-1] != layers[-1]:
                gap = None if gap is None or not thick or not sum(thick) else gap + sum(thick)
        if order != layers:
            raise _BadStackup("the stackup's copper layers are not the board's copper layers")
    else:
        general = root.find("general")
        node = general.find("thickness") if general is not None else None
        if len(layers) == 2 and node is not None and node.values:
            total = raw_geometry.num(node.values[0], "thickness")
            between = [total if math.isfinite(total) and total > 0 else None]
    source = "stackup"
    if given is not None:
        copper = {n: (given[n] if isinstance(given, dict) else given) / 1000 for n in layers
                  if not isinstance(given, dict) or n in given} | {n: t for n, t in copper.items() if isinstance(given, dict) and n not in given}
        source = "copper_um"
    if stack is not None:  # from middle to middle of the copper
        between = [None if g is None or a not in copper or b not in copper else g + (copper[a] + copper[b]) / 2
                   for g, a, b in zip(between, layers, layers[1:], strict=False)]
    return copper, between, source


class _Path:
    """One source and sink pair as sheets, contacts and barrel resistors."""

    def __init__(self, net: cw._Net, source: list[str], sink: list[str], plating: float) -> None:
        self.net = net
        self.plating = plating
        self.parent = [0, 1]  # node 0 is the source, node 1 the sink; joined nodes point to one another
        self.shapes: dict[str, list[tuple[Any, int]]] = {layer: [] for layer in net.layers}
        self.barrels: list[dict[str, int]] = []
        for node, pads in ((0, source), (1, sink)):
            for name in pads:
                for pad in self._leads(name):
                    for layer, shape in pad["shapes"].items():
                        if pad["hole"] is None:
                            self._contact(layer, shape.buffer(_GROW_MM, join_style="mitre"), node)
                        else:
                            self._contact(layer, self._wall(pad["hole"]), node)
        for junction in net.junctions:
            nodes = {}
            for layer in net.layers:
                if layer in junction["layers"]:
                    nodes[layer] = len(self.parent)
                    self.parent.append(len(self.parent))
                    self._contact(layer, self._wall(junction["hole"]), nodes[layer])
            for node, pads in ((0, source), (1, sink)):
                if any(p["hole"] is not None and p["hole"].intersects(junction["hole"]) for n in pads for p in self._leads(n)):
                    for own in nodes.values():  # the lead fills this hole on every layer
                        self._join(own, node)
            self.barrels.append(nodes)
        if self.find(0) == self.find(1):
            raise cw._Unsettled("a source pad and a sink pad touch each other")

    def _leads(self, name: str) -> list[dict]:
        """The pads of one number the part is soldered to: drilled ones beside a surface pad are its thermal vias, not leads."""
        pads = self.net.terminals[name]
        return [p for p in pads if p["hole"] is None] or pads

    def _wall(self, hole: Any) -> Any:
        return hole.buffer(self.plating + _GROW_MM).simplify(_SIMPLIFY_MM)

    def _contact(self, layer: str, shape: Any, node: int) -> None:
        for other, its in self.shapes[layer]:
            if other.intersects(shape):
                self._join(node, its)
        self.shapes[layer].append((shape, node))

    def find(self, node: int) -> int:
        while self.parent[node] != node:
            node = self.parent[node]
        return node

    def _join(self, a: int, b: int) -> None:
        a, b = sorted((self.find(a), self.find(b)))
        self.parent[b] = a

    def barrel_area(self, junction: dict) -> float:
        """Plating outside the finished hole, as KiCad's calculator has it: pi (d + t) t for a round one."""
        return self.plating * (junction["hole"].length + math.pi * self.plating)

    def network(self, copper: dict[str, float], between: list[float | None], resistivity: float) -> tuple[list, list, list[dict]]:
        """(sheets, resistors, what each resistor is) of the copper that joins source and sink; no sheets when none does."""
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components
        from shapely.ops import unary_union

        from boardproof.sheet_current import Contact, Sheet

        sheets, links = [], []
        for layer in self.net.layers:
            shapes = [(shape, self.find(node)) for shape, node in self.shapes[layer]]
            bare = self.net.copper[layer].simplify(_SIMPLIFY_MM).difference(unary_union([s for s, _n in shapes]))
            for poly in cw._polygons(bare):
                touching = [Contact(s, n) for s, n in shapes if s.intersects(poly)]
                nodes = {c.node for c in touching}
                if len(nodes) > 1:
                    sheets.append((poly, touching, layer))
                    links.extend((min(nodes), n) for n in nodes)
        resistors, about = [], []
        for junction, nodes in zip(self.net.junctions, self.barrels, strict=True):
            on = list(nodes)
            for one, two in zip(on, on[1:], strict=False):
                a, b = self.find(nodes[one]), self.find(nodes[two])
                if a != b:
                    resistors.append((a, b, junction, one, two))
                    links.append((a, b))
        size = len(self.parent)
        a, b = ([p[i] for p in links] for i in (0, 1))
        group = connected_components(coo_matrix(([1] * len(links), (a, b)), shape=(size, size)), directed=False)[1]
        if group[self.find(0)] != group[self.find(1)]:
            return [], [], []
        ours = group[self.find(0)]
        out = []
        for poly, touching, layer in sheets:
            if group[touching[0].node] == ours:
                if layer not in copper:
                    raise cw._Unsettled(f"the copper thickness of {layer} is not in the board's stackup: give copper_um")
                out.append(Sheet(poly, copper[layer] / resistivity, touching, layer))
        rows = []
        for one, two, junction, upper, lower in resistors:
            if group[one] != ours:
                continue
            gaps = between[self.net.layers.index(upper):self.net.layers.index(lower)]  # a pad may skip inner layers
            if None in gaps:
                raise cw._Unsettled(f"the distance from {upper} to {lower} is not in the board's stackup, so a barrel has no length")
            rows.append((one, two, resistivity * sum(gaps) / self.barrel_area(junction)))
            about.append(junction)
        return out, rows, about

    def spots(self, solution: Any, copper: dict[str, float], current: float) -> list[dict]:
        from shapely.geometry import Point

        from boardproof import sheet_current as sc

        # the highest value is at least that of the hottest triangles, and nothing under its _SPOT_SHARE is ever listed
        peak = max((k for m in solution.meshes for k in sc.means_at_hottest(m, WINDOW_MM, 50)), default=0.0)
        found = sorted(((k, x, y, m.sheet.tag) for m in solution.meshes for k, x, y in sc.crowding(m, WINDOW_MM, least=peak * _SPOT_SHARE)),
                       reverse=True)
        out: list[dict] = []
        for k, x, y, layer in found:
            if len(out) == SPOTS or k < found[0][0] * _SPOT_SHARE:
                break
            if any(s["layer"] == layer and math.hypot(s["x_mm"] - x, s["y_mm"] - y) < SPOT_APART_MM for s in out):
                continue
            here = Point(x, y)
            on = sorted({label for label, g in self.net.parts[layer] if g.distance(here) <= 0.01})
            near = sorted({label for label, g in self.net.parts[layer]
                           if label.startswith(("pad", "via")) and g.distance(here) <= WINDOW_MM} - set(on))
            out.append({"layer": layer, "x_mm": round(x, 3), "y_mm": round(y, 3), "equivalent_width_mm": round(1 / k, 3),
                        "current_a_per_mm": _digits(k * current), "current_density_a_per_mm2": _digits(k * current / copper[layer]),
                        "on": on[:8], "near": near[:8]})
        return out


def _digits(value: float) -> float:
    return float(f"{value:.4g}")


def _measure(net: cw._Net, path: dict, copper: dict, between: list, resistivity: float, plating: float, tolerance: float,
             store: Any) -> tuple[dict, Any]:
    """(the path's figures, a call that gives what its pictures need; None without a path)."""
    from boardproof import sheet_current

    model = _Path(net, path["source"], path["sink"], plating)
    sheets, resistors, about = model.network(copper, between, resistivity)
    current = path["current_a"]
    rings = sum(1 for j in net.junctions for layer in j["layers"] if not any(
        label == j["label"] or (label.startswith(("pad", "via")) and g.intersects(j["hole"])) for label, g in net.parts[layer]))
    if not sheets and not resistors:
        if rings:
            raise cw._Unsettled(f"no drawn copper joins them, but {rings} rings of pads or vias with unused layers removed are not drawn")
        return {"status": "no_path"}, None
    try:
        result = sheet_current.solve(sheets, resistors, len(model.parent), model.find(0), model.find(1), tolerance, store)
    except sheet_current.Unsettled as exc:
        raise cw._Unsettled(str(exc)) from exc
    layers: dict[str, float] = {}
    for mesh in result.meshes:
        watts = float(((mesh.flow ** 2).sum(axis=1) * mesh.area).sum()) / mesh.sheet.siemens * current ** 2
        layers[mesh.sheet.tag] = layers.get(mesh.sheet.tag, 0.0) + watts
    vias: dict[int, dict] = {}
    for (a, b, ohm), junction in zip(resistors, about, strict=True):
        amps = abs(result.potential[a] - result.potential[b]) / ohm * current
        row = vias.setdefault(id(junction), {"item": junction["label"], "current_a": 0.0, "loss_w": 0.0, "area": model.barrel_area(junction)})
        row["current_a"] = max(row["current_a"], amps)
        row["loss_w"] += amps ** 2 * ohm
    ranked = sorted(vias.values(), key=lambda v: -v["current_a"])
    middle = (result.low_ohm + result.high_ohm) / 2
    row = {
        "status": "measured",
        "resistance_mohm": _digits(middle * 1e3),
        "resistance_range_mohm": [_floor(result.low_ohm * 1e3), -_floor(-result.high_ohm * 1e3)],
        "voltage_drop_mv": _digits(middle * current * 1e3),
        "loss_w": _digits(middle * current ** 2),
        "tightest_spots": model.spots(result, copper, current),
        "loss_by_layer_w": {layer: _digits(w) for layer, w in layers.items()},
        "loss_in_barrels_w": _digits(sum(v["loss_w"] for v in ranked)),
        "barrels_count": len(ranked),
        "busiest_barrels": [{"item": v["item"], "current_a": _digits(v["current_a"]), "loss_w": _digits(v["loss_w"]),
                             "current_density_a_per_mm2": _digits(v["current_a"] / v["area"])} for v in ranked[:VIAS_SHOWN]],
        "rings_not_drawn": rings,
        "triangles": result.triangles,
    }
    return row, lambda: _subject(net, path, model, result, copper, row, tolerance)


def _named(pads: list[str]) -> str:
    return ", ".join(pads[:4]) + (f" and {len(pads) - 4} more" if len(pads) > 4 else "")


def _subject(net: cw._Net, path: dict, model: _Path, result: Any, copper: dict[str, float], row: dict, tolerance: float) -> Any:
    from boardproof import sheet_current
    from boardproof.current_density_view import Subject

    ends = {layer: tuple([shape for shape, node in model.shapes[layer] if model.find(node) == model.find(end)] for end in (0, 1))
            for layer in net.layers}
    peak = max(max(sheet_current.means_at_hottest(m, WINDOW_MM, 50)) / copper[m.sheet.tag] for m in result.meshes) * path["current_a"] if result.meshes else 0.0
    low, high = row["resistance_range_mohm"]
    reached = (result.high_ohm - result.low_ohm) / (result.high_ohm + result.low_ohm) * 200
    return Subject(result, net.copper, copper, path["current_a"], peak, ends, row["tightest_spots"], [
        f"Net {path['net']}: {path['current_a']:g} A from {_named(path['source'])} to {_named(path['sink'])}",
        f"{low:g} to {high:g} mOhm: {reached:.2g} percent apart (tolerance {tolerance * 100:g} percent)"])


def _floor(value: float) -> float:
    """Rounded down at the fifth digit, so a printed range still holds the computed one."""
    if not value:
        return 0.0
    step = 10.0 ** (math.floor(math.log10(abs(value))) - 4)
    return float(f"{math.floor(value / step) * step:.5g}")


_EMPTY = {"resistance_mohm": None, "resistance_range_mohm": None, "voltage_drop_mv": None, "loss_w": None, "tightest_spots": []}


def report_copper_resistance(
    pcb_path: str | Path,
    paths: list[dict],
    copper_temp_c: float = 20.0,
    via_plating_um: float = 20.0,
    copper_um: float | dict[str, float] | None = None,
    tolerance_percent: float = 2.0,
    time_limit_s: float | None = None,
    image_dir: str | None = None,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """``time_limit_s`` None: calculated in this process, without a limit."""
    began = time.monotonic()
    if time_limit_s is not None and not _number(time_limit_s, *TIME_LIMIT_S):
        return _error(f"time_limit_s must be a number in [{TIME_LIMIT_S[0]}, {TIME_LIMIT_S[1]}]")
    if image_dir is not None and (not isinstance(image_dir, str) or not image_dir or "\0" in image_dir or (Path(image_dir).exists() and not Path(image_dir).is_dir())):
        return _error("image_dir must be the path of a folder (it is made when it is missing)")
    if why := _bad_request(pcb_path, paths, copper_temp_c, via_plating_um, copper_um, tolerance_percent):
        return _error(why)
    request = {"pcb_path": str(pcb_path), "paths": paths, "copper_temp_c": copper_temp_c, "via_plating_um": via_plating_um, "copper_um": copper_um,
               "tolerance_percent": tolerance_percent, "pictures": image_dir is not None}
    with tempfile.TemporaryDirectory(prefix="boardproof_resistance_") as tmp:
        if time_limit_s is None and cancel is None:
            report = calculate(request, Path(tmp), lambda _part: None)
        else:
            report = _limited(request, Path(tmp), time_limit_s, began, cancel=cancel, progress=progress)
        if cancel is not None and cancel.is_set():
            return report
        if "parameters" in report:
            report["parameters"]["time_limit_s"] = time_limit_s
        if image_dir is not None:
            _publish(report, Path(tmp), Path(image_dir))
    return report


def _bad_request(pcb_path: Any, paths: Any, copper_temp_c: Any, via_plating_um: Any, copper_um: Any, tolerance_percent: Any) -> str | None:
    if not Path(pcb_path).is_file():
        return f"file not found: {pcb_path}"
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS:
        return f"paths must be a list of 1 to {MAX_PATHS} objects"
    for i, path in enumerate(paths):
        if why := _bad_path(path):
            return f"paths[{i}]: {why}"
    for name, value, low, high in (("copper_temp_c", copper_temp_c, -60, 250), ("via_plating_um", via_plating_um, 1, 200),
                                   ("tolerance_percent", tolerance_percent, 0.1, 20)):
        if not _number(value, low, high):
            return f"{name} must be a number in [{low}, {high}]"
    thicknesses = list(copper_um.values()) if isinstance(copper_um, dict) else [] if copper_um is None else [copper_um]
    if copper_um == {} or not all(_number(v, 1, 1000) for v in thicknesses):
        return "copper_um must be a number in [1, 1000], or an object of layer name to such a number"
    return None


def calculate(request: dict, stage: Path, done: Callable[[dict], None]) -> dict:
    """The report of a checked request. ``done`` gets each part as soon as it is final: ``{"parameters": ...}`` once the board is
    read, then ``{"path": i, "row": ..., "why": [...]}``, a second time with its pictures, then ``{"board_map": ...}`` with the paths so far. PNGs go to ``stage`` under their names."""
    src, paths, copper_um = Path(request["pcb_path"]), request["paths"], request["copper_um"]
    copper_temp_c, via_plating_um, tolerance_percent = request["copper_temp_c"], request["via_plating_um"], request["tolerance_percent"]
    try:
        for module in ("scipy.sparse.linalg", "scipy.spatial"):
            importlib.import_module(module)
    except ImportError:
        return {"status": "incomplete", "paths": [], "incomplete_reasons": [
            "scipy is not installed, so nothing was calculated (it comes with the krt extra: pip install -e .[krt])"]}

    names = list(dict.fromkeys(p["net"] for p in paths))
    try:
        board_mark = hashlib.sha256(src.read_bytes()).hexdigest()  # now: the board can be saved again while this runs
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        board = raw_geometry.board_copper_layers(root)
        if not board:
            return _error("the board has no (layers ...) table, so its copper layers are unknown")
        layers = [name for name, _user in board]
        if isinstance(copper_um, dict) and set(copper_um) - set(layers):
            return _error(f"copper_um names layers the board lacks: {sorted(set(copper_um) - set(layers))}")
        copper, between, thickness_from = _stackup(root, layers, copper_um)
        setup = root.find("setup")
        stacked = setup is not None and setup.find("stackup") is not None
        fills, unconfirmed = cw._confirmed_fills(src, root, table, set(names))
        read = cw._read_nets(root, table, layers, names, fills)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    for i, path in enumerate(paths):
        net = read[path["net"]]
        unknown = sorted({p for p in path["source"] + path["sink"]} - set(net.terminals))
        if unknown and not net.reasons:
            return _error(f"paths[{i}]: pads not found on net {path['net']!r}: {unknown}")

    from boardproof.sheet_current import MeshStore

    resistivity = RESISTIVITY_20C * (1 + PER_KELVIN * (copper_temp_c - 20))
    parameters = {
        **_asked(request), "copper_um": {n: round(t * 1000, 3) for n, t in copper.items()}, "copper_um_from": thickness_from,
        "barrel_length_from": "stackup" if stacked else "board thickness" if between != [None] * len(between) else "unknown",
        "resistivity_ohm_mm": _digits(resistivity), "window_mm": WINDOW_MM,
    }
    done({"parameters": parameters})
    parts: dict[int, dict] = {}
    store = MeshStore()
    board_map: dict | None = None
    maps = _Maps(root, layers, [n for n in read.values() if not n.reasons], paths, stage, f"{src.stem}-map", _fingerprint(board_mark, request)) if request["pictures"] else None
    for i, path in enumerate(paths):
        net = read[path["net"]]
        why = list(dict.fromkeys([*unconfirmed.get(path["net"], []), *net.reasons]))
        found: dict = {"status": "incomplete"}
        subject = None  # lets go of the meshes of the path before
        if not why:
            try:
                found, subject = _measure(net, path, copper, between, resistivity, via_plating_um / 1000, tolerance_percent / 100, store)
            except cw._Unsettled as exc:
                why = [str(exc)]
            except Exception as exc:  # noqa: BLE001 - a failed calculation is never a figure
                why = [f"the calculation failed: {type(exc).__name__}: {exc}"]
        row = {**path, **({} if found["status"] == "measured" else _EMPTY), **found}
        if request["pictures"]:
            if subject:  # the figures are safe before the drawing starts
                done({"path": i, "row": {**row, "images": []}, "why": [*why, _NO_PICTURES]})
            seen = None
            try:
                seen = subject() if subject else None
                row["images"] = _pictures(seen, stage, f"{src.stem}-path{i}-{path['net']}", _fingerprint(board_mark, request, i)) if seen else []
            except Exception as exc:  # noqa: BLE001 - the figures stand without a picture
                row["images"] = []
                why = [*why, f"the pictures could not be drawn: {type(exc).__name__}: {exc}"]
        parts[i] = {"path": i, "row": row, "why": why}
        done(parts[i])
        if maps and seen:
            board_map = maps.after(i, seen)
            done({"board_map": board_map})
    return _report(paths, parts, parameters, "", board_map, request["pictures"])


class _Maps:
    """The pictures of the whole board (issue 738), drawn anew after each path so that a time limit leaves the last whole ones."""

    def __init__(self, root: Any, layers: list[str], nets: list[cw._Net], paths: list[dict], stage: Path, name: str, mark: str) -> None:
        self.asked, self.stage, self.name, self.mark = (root, layers, nets), stage, name, mark
        self.names = [f"paths[{i}] {p['net']} {p['current_a']:g} A" for i, p in enumerate(paths)]
        self.map: Any = None
        self.shown: list[int] = []
        self.failed = ""

    def after(self, i: int, subject: Any) -> dict:
        if not self.failed:
            try:
                return self._drawn(i, subject)
            except Exception as exc:  # noqa: BLE001 - the figures stand without a map
                self.failed = f"it could not be drawn: {type(exc).__name__}: {exc}"
        return {"paths": [], "images": [], "failed": self.failed}  # half a map would be read as a whole one

    def _drawn(self, i: int, subject: Any) -> dict:
        from boardproof.current_density_map import BoardMap

        if self.map is None:
            root, layers, nets = self.asked
            self.map = BoardMap(layers, raw_geometry.read_board_outline(root), nets)
        self.map.add(subject)
        self.shown.append(i)
        images = []
        for layer, data, about in self.map.draw([self.names[k] for k in self.shown], [n for k, n in enumerate(self.names) if k not in self.shown]):
            file = f"{re.sub(r'[^A-Za-z0-9._+-]', '_', self.name)[:120]}-{layer}-{self.mark}-{len(self.shown)}.png"
            (self.stage / file).write_bytes(data)
            images.append({"png": file, **about})
        return {"paths": list(self.shown), "images": images}


_NO_PICTURES = "its pictures were not finished"


def _fingerprint(board_mark: str, request: dict, i: int | None = None) -> str:
    """In the name of a picture, so that one of another board state or other parameters is never taken for it. None: all paths."""
    asked = json.dumps([request["paths"] if i is None else request["paths"][i], *(request[k] for k in ("copper_temp_c", "via_plating_um", "copper_um", "tolerance_percent"))], sort_keys=True)
    return hashlib.sha256((board_mark + asked).encode()).hexdigest()[:8]


def _pictures(subject: Any, stage: Path, name: str, mark: str) -> list[dict]:
    from boardproof import current_density_view

    out = []
    for layer, data, about in current_density_view.draw(subject):
        file = f"{re.sub(r'[^A-Za-z0-9._+-]', '_', name)[:120]}-{layer}-{mark}.png"
        (stage / file).write_bytes(data)
        out.append({"png": file, **about})
    return out


def _publish(report: dict, stage: Path, folder: Path) -> None:
    """Move the pictures the report names to the caller's folder; one that cannot be moved is taken out of the report and named."""
    from boardproof import current_density_map, current_density_view

    holders = [(f"paths[{i}] {row['net']}: the picture", row, "images_note", current_density_view.NOTE) for i, row in enumerate(report.get("paths", []))]
    if "board_map" in report:
        holders.append(("the map of the whole board: the picture", report["board_map"], "board_map_note", current_density_map.NOTE))
    for what, holder, key, note in holders:
        moved = []
        for image in holder.get("images", []):
            try:
                folder.mkdir(parents=True, exist_ok=True)
                shutil.move(stage / image["png"], folder / image["png"])
            except OSError as exc:
                report["incomplete_reasons"].append(f"{what} of {image['layer']} was not written: {exc}")
                report["status"] = "incomplete"
            else:
                moved.append({**image, "png": str(folder / image["png"])})
        if "images" in holder:
            holder["images"] = moved
            report[key] = note


def _asked(request: dict) -> dict:
    return {k: request[k] for k in ("copper_temp_c", "via_plating_um", "tolerance_percent")}


def _whole_board(rows: list[dict], board_map: dict | None, missing: str) -> tuple[dict, list[str]]:
    """(``board_map`` of the answer, what is incomplete about it): every path that is not in the map is named with its status."""
    found = {"paths": [], "images": [], **(board_map or {})}
    failed = found.pop("failed", "")
    absent = [(i, row) for i, row in enumerate(rows) if i not in found["paths"]]
    found["missing_paths"] = [{"path": i, "net": row["net"], "status": row["status"]} for i, row in absent]
    measured = [f"paths[{i}] {row['net']}" for i, row in absent if row["status"] == "measured"]
    if not any(row["status"] == "measured" for row in rows):
        found["reason"] = "no path was measured, so there is nothing to draw"
    elif measured:
        why = failed or missing or "it was not drawn"
        return found, [f"{', '.join(measured)}: not in the map of the whole board: {why}"]
    return found, []


def _report(paths: list[dict], parts: dict[int, dict], parameters: dict, missing: str, board_map: dict | None = None, pictures: bool = False) -> dict:
    """The answer from the finished parts; a path without one is ``not_calculated`` because of ``missing``."""
    rows, reasons = [], []
    for i, path in enumerate(paths):
        part = parts.get(i, {"row": {**path, **_EMPTY, "status": "not_calculated"}, "why": [f"not calculated: {missing}"]})
        rows.append(part["row"])
        reasons.extend(f"paths[{i}] {path['net']}: {w}" for w in part["why"])
    whole = {}
    if pictures:
        whole["board_map"], lacking = _whole_board(rows, board_map, missing)
        reasons.extend(lacking)
    return {
        "status": "incomplete" if reasons else "measured",
        "paths": rows,
        **whole,
        "incomplete_reasons": reasons,
        "parameters": parameters,
        "accuracy": ("resistance_range_mohm holds the resistance of the drawn model (a lower and an upper bound were calculated); "
                     "it says nothing about how far the model is from the made board, see not_checked. The spots and the split by layer "
                     "and barrel have no such bound."),
        "not_checked": NOT_CHECKED,
        "note": "Read-only; a calculation, not a measurement on hardware, not a verdict on the board and not verify_board.",
    }


def _worker_command() -> list[str]:
    """The one place the child process is named (tests replace it)."""
    return [sys.executable, "-P", "-X", "utf8", "-m", "boardproof._resistance_worker"]


def _limited(
    request: dict,
    tmp: Path,
    limit: float | None,
    began: float,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """``calculate`` in a child process ended at ``limit`` seconds after ``began`` or on ``cancel``. Its scratch files lie in ``tmp``."""
    from boardproof import _cancellable_child

    parts_file, errors_file = tmp / "parts.jsonl", tmp / "errors.txt"
    source = str(Path(__file__).resolve().parents[1])  # the same code as here
    env = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp)),
           "PYTHONPATH": os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")]))}
    (tmp / "request.json").write_text(json.dumps({**request, "pcb_path": str(Path(request["pcb_path"]).absolute())}), encoding="utf-8")
    if progress is not None:
        progress(f"report_copper_resistance: starting {len(request['paths'])} path(s)")
    late = False
    cancelled = False
    timeout = None if limit is None else max(0.0, limit - (time.monotonic() - began))
    with errors_file.open("wb") as errors, subprocess.Popen(
            [*_worker_command(), str(tmp)], stdin=subprocess.PIPE, stdout=errors, stderr=errors, env=env, start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0) as child:
        late, cancelled = _cancellable_child.wait_child(
            child,
            timeout=timeout,
            cancel=cancel,
            on_poll=_cancellable_child.parts_progress(parts_file, "report_copper_resistance", progress),
        )
    if cancelled:
        return _error("cancelled")
    parts: dict[int, dict] = {}
    board_map = None
    parameters = _asked(request)
    for line in (parts_file.read_text(encoding="utf-8") if parts_file.is_file() else "").splitlines(keepends=True):
        if not line.endswith("\n"):
            break  # the child was ended while it wrote this one
        part = json.loads(line)
        if "report" in part:
            return part["report"]
        if "parameters" in part:
            parameters = part["parameters"]
        elif "board_map" in part:
            board_map = part["board_map"]
        else:
            parts[part["path"]] = part
    if late and limit is not None:
        missing = f"the time limit of {limit:g} s was reached first. Ask for fewer paths, or allow a larger time_limit_s or tolerance_percent"
    else:
        tail = errors_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
        missing = f"the calculation ended early (exit code {child.returncode}{': ' + tail[0] if tail else ''})"
    for part in parts.values():
        part["why"] = [f"{w}: {missing}" if w == _NO_PICTURES else w for w in part["why"]]
    return _report(request["paths"], parts, parameters, missing, board_map, request.get("pictures", False))
