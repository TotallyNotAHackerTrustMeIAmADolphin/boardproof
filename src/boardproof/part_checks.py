"""The two checks ``propose_adopt_parts`` makes on request (issue 482): a footprint's figures against the
dimensions the caller states, and the 3D model against the board surface and the pads.

Figures come from the raw ``(at)``, ``(size)`` and ``(drill)`` of the footprint's pads (CLAUDE.md hard rule 2).
Counted are the numbered copper pads; non-plated holes and pads with a shield or mounting name are left out.
A layout that does not give a figure without guessing is ``not_checked``, never ``match``.

The model is read by KiCad itself: ``kicad-cli pcb export vrml`` of a scratch board holds the mesh of a STEP or WRL
model with the footprint's offset, scale and rotation applied. The model's mesh is what that export holds beyond the
export of the same board without the model. A small calibration model at a known place gives the origin, the unit and
the height of the board surface, so none of the three is assumed.

Named limits: the model is judged by its lowest point and by the box round it in the board plane. A model turned by
180 degrees, mirrored, or shifted by less than it overhangs its pads is not seen; neither is a wrong part of the
same outline.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp

from boardproof import spec_check, write_layer
from boardproof.raw_geometry import child

DEFAULT_TOLERANCE_MM = 0.05
MODEL_Z_TOLERANCE_MM = 0.1
_SAME_MM = 0.01  # two pad coordinates this close are one line, two gaps this close are one pitch
_FIGURES = ("pitch_mm", "row_spacing_mm", "drill_mm", "pad_size_mm")


def _positive_pair(value: Any) -> str | None:
    ok = isinstance(value, (list, tuple)) and len(value) == 2 and all(spec_check.positive(v) is None for v in value)
    return None if ok else "[x, y], two numbers above 0 in mm"


def _drill(value: Any) -> str | None:
    if spec_check.positive(value) is None or _positive_pair(value) is None:
        return None
    return "a number above 0 (round hole) or [x, y] (slot), in mm"


def _tolerance(value: Any) -> str | None:
    return None if spec_check.number(value) is None and value >= 0 else "a finite number from 0"


_EXPECTED_SHAPE = {
    "pitch_mm": spec_check.may(spec_check.positive),
    "row_spacing_mm": spec_check.may(spec_check.positive),
    "drill_mm": spec_check.may(_drill),
    "pad_size_mm": spec_check.may(_positive_pair),
    "tolerance_mm": spec_check.may(_tolerance),
}


def expected_problem(expected: Any, where: str) -> str | None:
    """Why ``expected`` cannot be used, or None."""
    bad = spec_check.problem(expected, _EXPECTED_SHAPE, where)
    if bad is None and not any(k in expected for k in _FIGURES):
        bad = f"{where} states no figure: give at least one of {', '.join(_FIGURES)}"
    return bad


# ---------------------------------------------------------------------------- dimensions


class _NotChecked(Exception):
    pass


def _numbers(node: SExp | None, what: str, at_least: int) -> list[float]:
    try:
        out = [float(v) for v in node.values] if node is not None else []
    except (TypeError, ValueError):
        out = []
    if len(out) < at_least or not all(map(math.isfinite, out)):
        raise _NotChecked(f"{what} cannot be read")
    return out


def _pads(footprint: SExp) -> tuple[list[dict], bool]:
    """``(counted pads, whether a plated hole was left out)``."""
    from boardproof import part_adoption

    counted: list[dict] = []
    left_out_hole = False
    for node in part_adoption._children(footprint, "pad"):
        number, kind = part_adoption._pad_number_and_type(node)
        if kind == "np_thru_hole" or number == "" or part_adoption._SHIELD_PAD.fullmatch(number):
            left_out_hole |= kind == "thru_hole"
            continue
        counted.append({"number": number, "kind": kind, "node": node})
    if not counted:
        raise _NotChecked("the footprint has no numbered copper pad")
    return counted, left_out_hole


def _angle(node: SExp, number: str) -> float:
    at = _numbers(child(node, "at"), f"(at) of pad {number}", 2)
    return at[2] % 180 if len(at) > 2 else 0.0


def _turned(pair: tuple[float, float], angle: float, number: str) -> tuple[float, float]:
    """A width and height of the pad's own frame in the footprint's frame."""
    if abs(pair[0] - pair[1]) < 1e-9 or min(angle, 180 - angle) < 0.01:
        return pair
    if abs(angle - 90) < 0.01:
        return pair[1], pair[0]
    raise _NotChecked(f"pad {number} is turned by an angle that is not a multiple of 90 degrees")


def _centres(pads: list[dict]) -> dict[tuple[float, float], set[str]]:
    """``{(x, y): pad numbers}``: the pad's (at), which is the hole of a through-hole pad."""
    out: dict[tuple[float, float], set[str]] = {}
    for pad in pads:
        node, number = pad["node"], pad["number"]
        x, y = _numbers(child(node, "at"), f"(at) of pad {number}", 2)[:2]
        drill = child(node, "drill")
        if pad["kind"] != "thru_hole" and drill is not None and child(drill, "offset") is not None:
            raise _NotChecked(f"the copper of pad {number} is offset from its (at)")
        out.setdefault((round(x, 4), round(y, 4)), set()).add(number)
    return out


def _levels(values: list[float]) -> list[float]:
    """The distinct values, those within ``_SAME_MM`` of the one before taken as one."""
    ordered = sorted(values)
    groups = [[ordered[0]]]
    for value in ordered[1:]:
        if value - groups[-1][-1] <= _SAME_MM:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(g) / len(g) for g in groups]


def _even(positions: list[float]) -> list[float]:
    ordered = sorted(positions)
    gaps = [b - a for a, b in zip(ordered, ordered[1:], strict=False)]
    if max(gaps) - min(gaps) > _SAME_MM:
        raise _NotChecked(f"the pads are unevenly spaced (gaps {[round(g, 3) for g in gaps]} mm)")
    return gaps


def _one_line(points: list[tuple[float, float]]) -> list[float] | None:
    """The positions along the line all points lie on, if that line runs along x or y; else None. A slanted line
    proves no row: any two staggered pads lie on one."""
    for axis in (0, 1):
        if max(p[axis] for p in points) - min(p[axis] for p in points) <= _SAME_MM:
            return [p[1 - axis] for p in points]
    return None


def _alike(pads: list[dict]) -> None:
    """Pads of one row or of two equal rows are one kind, on the same copper and of one size. Where they are not,
    what is pitch is not known (front and back fingers, a thermal pad, a tab)."""
    seen = set()
    for pad in pads:
        node, number = pad["node"], pad["number"]
        layers = child(node, "layers")
        copper = sorted(str(v) for v in layers.values if str(v).endswith(".Cu")) if layers is not None else []
        size = tuple(round(v, 3) for v in _numbers(child(node, "size"), f"(size) of pad {number}", 2)[:2])
        angle = _angle(node, number)
        if abs(angle - 90) < 0.01:
            size = size[::-1]
        elif min(angle, 180 - angle) >= 0.01 and size[0] != size[1]:
            size = (*size, round(angle, 2))
        seen.add((pad["kind"], tuple(copper), size))
    if len(seen) > 1:
        raise _NotChecked("the pads differ in type, copper layers or size")


def _two_rows(points: list[tuple[float, float]], axis: int) -> tuple[list[float], float] | None:
    """``(gaps along a row, row spacing)`` if the points are two equal, evenly spaced rows whose rows differ in
    coordinate ``axis``."""
    levels = _levels([p[axis] for p in points])
    if len(levels) != 2:
        return None
    rows = [sorted(p[1 - axis] for p in points if abs(p[axis] - level) <= _SAME_MM * 2) for level in levels]
    if len(rows[0]) != len(rows[1]) or len(rows[0]) < 2 or any(abs(a - b) > _SAME_MM for a, b in zip(*rows, strict=True)):
        return None
    try:
        return _even(rows[0]), levels[1] - levels[0]
    except _NotChecked:
        return None


def _numbered_round(centres: dict) -> int | None:
    """Of a 2 by 2 layout: the coordinate that pads 1 and 2 share, when the numbers go round the rectangle
    (1 and 2 on one side, 3 and 4 on the other, as on a DIP or SOP)."""
    at = {n: p for p, numbers in centres.items() for n in numbers}
    if sorted(at) != ["1", "2", "3", "4"]:
        return None
    for axis in (0, 1):
        def same(a: str, b: str, i: int) -> bool:
            return abs(at[a][i] - at[b][i]) <= _SAME_MM

        if same("1", "2", axis) and same("3", "4", axis) and same("2", "3", 1 - axis) and same("4", "1", 1 - axis):
            return axis
    return None


def _layout(pads: list[dict]) -> tuple[list[float], float | None]:
    """``(gaps along a row, row spacing or None for one row)``."""
    centres = _centres(pads)
    if len({p["number"] for p in pads}) < 2:
        raise _NotChecked("the counted pads are all one pin")
    _alike(pads)
    points = list(centres)
    if len(points) < 2:
        raise _NotChecked("all counted pads are at one place")
    line = _one_line(points)
    if line is not None:
        return _even(line), None
    found = {axis: rows for axis in (0, 1) if (rows := _two_rows(points, axis)) is not None}
    if len(found) == 2:
        axis = _numbered_round(centres)
        if axis is None:
            raise _NotChecked("four pads in a rectangle whose pad numbers do not say which two sides are the rows")
        return found[axis]
    if not found:
        raise _NotChecked("the pads are not one even row or two equal, even rows along x or y")
    return next(iter(found.values()))


def _close(measured: float, expected: float, tolerance: float) -> bool:
    return abs(measured - expected) <= tolerance + 1e-9


def _one_size(values: dict[str, tuple[float, float]], what: str) -> tuple[float, float]:
    distinct = sorted({(round(a, 4), round(b, 4)) for a, b in values.values()})
    first = distinct[0]
    if any(abs(a - first[0]) > 1e-3 or abs(b - first[1]) > 1e-3 for a, b in distinct):
        raise _NotChecked(f"the pads have different {what}: {[list(d) for d in distinct]} mm")
    return first


def _pad_size(pads: list[dict]) -> tuple[tuple[float, float], list[str]]:
    sizes: dict[str, tuple[float, float]] = {}
    for i, pad in enumerate(pads):
        node, number = pad["node"], pad["number"]
        shape = str(node.get_string(2))
        if shape not in ("circle", "rect", "oval", "roundrect"):
            raise _NotChecked(f"pad {number} has the shape {shape!r}, whose (size) is not its copper")
        if child(node, "padstack") is not None:
            raise _NotChecked(f"pad {number} has a padstack: its size differs by layer")
        width, height = _numbers(child(node, "size"), f"(size) of pad {number}", 2)[:2]
        if shape == "circle":
            height = width  # KiCad draws the circle with the diameter (size x)
        sizes[f"{number}#{i}"] = _turned((width, height), _angle(node, number), number)
    return _one_size(sizes, "sizes"), sorted({p["number"] for p in pads})


def _drill_size(pads: list[dict], left_out_hole: bool) -> tuple[tuple[float, float] | None, list[str]]:
    holes: dict[str, tuple[float, float]] = {}
    for i, pad in enumerate(pads):
        if pad["kind"] != "thru_hole":
            continue
        node, number = pad["node"], pad["number"]
        drill = child(node, "drill")
        atoms = [c.value for c in drill.children if c.is_atom] if drill is not None else []
        oval = bool(atoms) and str(atoms[0]) == "oval"
        try:
            values = [float(v) for v in atoms[1 if oval else 0 :]]
        except (TypeError, ValueError):
            values = []
        if not values or not all(math.isfinite(v) and v > 0 for v in values):
            raise _NotChecked(f"(drill) of pad {number} cannot be read")
        pair = (values[0], values[1] if oval and len(values) > 1 else values[0])
        holes[f"{number}#{i}"] = _turned(pair, _angle(node, number), number)
    if not holes:
        if left_out_hole:
            raise _NotChecked("the only plated holes are in shield, mounting or unnumbered pads, which are not compared")
        return None, []
    return _one_size(holes, "drills"), sorted({k.partition("#")[0] for k in holes})


def _figure(name: str, expected: Any, footprint: SExp, tolerance: float) -> dict:
    out: dict = {"figure": name, "expected": expected, "measured": None}
    try:
        pads, left_out_hole = _pads(footprint)
        if name in ("pitch_mm", "row_spacing_mm"):
            gaps, spacing = _layout(pads)
            if name == "row_spacing_mm" and spacing is None:
                raise _NotChecked("the pads are one row")
            values = gaps if name == "pitch_mm" else [spacing]
            out["measured"] = round(sum(values) / len(values), 4)
            out["pads"] = sorted({p["number"] for p in pads})
            matches = all(_close(v, expected, tolerance) for v in values)
        elif name == "pad_size_mm":
            size, out["pads"] = _pad_size(pads)
            out["measured"] = list(size)
            matches = all(_close(m, e, tolerance) for m, e in zip(size, expected, strict=True))
        else:
            hole, out["pads"] = _drill_size(pads, left_out_hole)
            if hole is None:
                return {**out, "result": "mismatch", "reason": "the footprint has no plated through-hole pad"}
            round_hole = abs(hole[0] - hole[1]) < 1e-9
            out["measured"] = hole[0] if round_hole else list(hole)
            wanted = expected if isinstance(expected, (list, tuple)) else (expected, expected)
            matches = all(_close(m, e, tolerance) for m, e in zip(hole, wanted, strict=True))
    except _NotChecked as exc:
        return {**out, "result": "not_checked", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a figure that cannot be measured is never a match
        return {**out, "result": "not_checked", "reason": f"the pads cannot be measured ({type(exc).__name__}: {exc})"}
    return {**out, "result": "match" if matches else "mismatch"}


def _worst(results: list[str], good: str, bad: str) -> str:
    return bad if bad in results else "not_checked" if "not_checked" in results else good


def check_dimensions(footprint: SExp, expected: dict) -> dict:
    """Each stated figure against the footprint. ``result``: ``mismatch`` if one differs, else ``not_checked`` if
    one could not be measured, else ``match``."""
    tolerance = expected.get("tolerance_mm", DEFAULT_TOLERANCE_MM)
    figures = [_figure(name, expected[name], footprint, tolerance) for name in _FIGURES if name in expected]
    return {
        "result": _worst([f["result"] for f in figures], "match", "mismatch"),
        "tolerance_mm": tolerance,
        "definitions": "pitch_mm: between neighbouring pad centres of a row; row_spacing_mm: between the centre lines of the "
        "two rows (of two pads in all, their distance is the pitch); pad_size_mm and a slot's drill_mm: [x, y] in the footprint's axes",
        "figures": figures,
    }


def dimension_mismatches(check: dict) -> str:
    return "; ".join(
        f"{f['figure']} expected {f['expected']}, the footprint has {f['measured']}"
        + (f" ({f['reason']})" if f.get("reason") else "")
        for f in check["figures"] if f["result"] == "mismatch"
    )  # fmt: skip


# ---------------------------------------------------------------------------- VRML


_TOKEN = re.compile(r'#[^\n]*|"(?:\\.|[^"\\])*"|[\[\]{}]|[^\s,\[\]{}"#]+')
# What KiCad was seen to draw of a WRL source. It leaves other geometry, and a shape without a material, out.
_WRL_NODES = frozenset(
    "Transform Group Shape Appearance Material IndexedFaceSet Box Coordinate Normal Color "
    "WorldInfo Viewpoint NavigationInfo".split()
)


class _Vrml:
    def __init__(self, text: str) -> None:
        self.tokens = [t for t in _TOKEN.findall(text) if not t.startswith("#")]
        self.pos = 0
        self.named: dict[str, dict] = {}
        self.types: set[str] = set()
        self.shapes: list[dict] = []

    def peek(self, ahead: int = 0) -> str:
        i = self.pos + ahead
        return self.tokens[i] if i < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        if not token:
            raise ValueError("the file ends inside a node")
        self.pos += 1
        return token

    def nodes(self) -> list[dict]:
        out = []
        while self.peek():
            out.append(self.node())
        return out

    def node(self) -> dict:
        token = self.take()
        if token == "USE":
            return self.named[self.take()]
        name = None
        if token == "DEF":
            name, token = self.take(), self.take()
        if self.take() != "{":
            raise ValueError(f"expected a node, got {token!r}")
        node: dict = {"type": token}
        self.types.add(token)
        if token == "Shape":
            self.shapes.append(node)
        while self.peek() != "}":
            field = self.take()
            node[field] = self.value()
        self.take()
        if name:
            self.named[name] = node
        return node

    def is_node(self) -> bool:
        return self.peek() in ("DEF", "USE") or self.peek(1) == "{"

    def value(self) -> list:
        out: list = []
        if self.peek() == "[":
            self.take()
            while self.peek() != "]":
                out.append(self.node() if self.is_node() else self.take())
            self.take()
        elif self.is_node():
            out.append(self.node())
        else:
            while self.peek() and re.match(r'[-+.\d"]|TRUE$|FALSE$|NULL$', self.peek()):
                out.append(self.take())
        return out


def _matrix(node: dict) -> list[list[float]]:
    """The 3 by 4 matrix of a VRML Transform: T C R S -C."""

    def vector(key: str, default: list[float]) -> list[float]:
        return [float(v) for v in node[key]] if key in node else default

    if vector("scaleOrientation", [0, 0, 1, 0])[3] != 0:
        raise ValueError("a turned scale axis is not read")
    t, c, s = vector("translation", [0, 0, 0]), vector("center", [0, 0, 0]), vector("scale", [1, 1, 1])
    x, y, z, angle = vector("rotation", [0, 0, 1, 0])
    norm = math.hypot(x, y, z) or 1.0
    x, y, z = x / norm, y / norm, z / norm
    cos, sin, v = math.cos(angle), math.sin(angle), 1 - math.cos(angle)
    rot = [
        [x * x * v + cos, x * y * v - z * sin, x * z * v + y * sin],
        [y * x * v + z * sin, y * y * v + cos, y * z * v - x * sin],
        [z * x * v - y * sin, z * y * v + x * sin, z * z * v + cos],
    ]
    linear = [[rot[i][j] * s[j] for j in range(3)] for i in range(3)]
    return [[*linear[i], t[i] + c[i] - sum(linear[i][j] * c[j] for j in range(3))] for i in range(3)]


def _apply(matrix: list[list[float]], p: tuple[float, ...]) -> tuple[float, ...]:
    return tuple(sum(matrix[i][j] * p[j] for j in range(3)) + matrix[i][3] for i in range(3))


def _faces(geometry: dict) -> list[list[int]]:
    """The faces of a face set as point indices."""
    faces: list[list[int]] = [[]]
    for value in geometry.get("coordIndex", []):
        if int(value) == -1:
            faces.append([])
        else:
            faces[-1].append(int(value))
    return [f for f in faces if f]


def _meshes(text: str) -> list[tuple[int, tuple[tuple[float, float, float], ...]]]:
    """``(triangles, world points)`` of every face set of a VRML file that ``kicad-cli pcb export vrml`` wrote."""
    out: list = []

    def walk(node: dict, chain: list) -> None:
        if node["type"] == "Transform":
            chain = [_matrix(node), *chain]
        for inner in node.get("children", []):
            walk(inner, chain)
        if node["type"] != "Shape":
            return
        for geometry in node.get("geometry", []):
            if geometry["type"] != "IndexedFaceSet":
                continue
            flat = [float(v) for v in geometry["coord"][0]["point"]]
            points = set()
            faces = _faces(geometry)
            for index in {i for face in faces for i in face}:
                point = tuple(flat[3 * index : 3 * index + 3])
                for matrix in chain:
                    point = _apply(matrix, point)
                points.add(tuple(round(v, 3) for v in point))
            if points:
                out.append((sum(len(face) - 2 for face in faces), tuple(sorted(points))))

    for node in _Vrml(text).nodes():
        walk(node, [])
    return out


def _wrl_contents(text: str) -> tuple[int, int]:
    """``(face sets, triangles)`` that KiCad has to draw of a WRL file, each use of a shape counted. ``_NotChecked``
    for a file of which KiCad may draw only a part."""
    if not text.startswith("#VRML V2.0"):
        raise _NotChecked("the WRL file is not VRML 2.0")
    try:
        parsed = _Vrml(text)
        roots = parsed.nodes()
        if other := sorted(parsed.types - _WRL_NODES):
            raise _NotChecked(f"the WRL file holds {', '.join(other)}, which KiCad may leave out")
        for shape in parsed.shapes:
            appearance = shape.get("appearance")
            if not appearance or not isinstance(appearance[0], dict) or not appearance[0].get("material"):
                raise _NotChecked("a shape of the WRL file has no material, and KiCad leaves such a shape out")
        total = [0, 0]

        def walk(node: dict) -> None:
            for inner in node.get("children", []):
                walk(inner)
            for geometry in node.get("geometry", []) if node["type"] == "Shape" else []:
                if geometry["type"] == "Box":
                    total[0] += 1
                    total[1] += 12
                    continue
                numbers = [float(v) for v in geometry["coord"][0]["point"]]
                faces = _faces(geometry)
                if len(numbers) % 3 or not all(map(math.isfinite, numbers)) or not faces or any(
                    len(face) < 3 or not all(0 <= i < len(numbers) // 3 for i in face) for face in faces
                ):
                    raise _NotChecked("a face set of the WRL file has a face or a point that cannot be read")
                total[0] += 1
                total[1] += sum(len(face) - 2 for face in faces)

        for root in roots:
            walk(root)
    except _NotChecked:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _NotChecked(f"the WRL file cannot be read ({type(exc).__name__}: {exc})") from exc
    return total[0], total[1]


# ---------------------------------------------------------------------------- the model


_CAL = (1.3, 1.7, 2.3)  # model units along x, y and z of the calibration tetrahedron
_CAL_AT, _PART_AT = (10.0, 10.0), (60.0, 60.0)
_CAL_WRL = (
    "#VRML V2.0 utf8\nShape { appearance Appearance { material Material { diffuseColor 1 0 1 } } geometry "
    "IndexedFaceSet { coord Coordinate { point [ 0 0 0, %s 0 0, 0 %s 0, 0 0 %s ] } "
    "coordIndex [ 0 1 2 -1 0 1 3 -1 0 2 3 -1 1 2 3 -1 ] } }\n" % _CAL
)
_UNIT_MM = 2.54  # one unit of a WRL model in KiCad


def _model_node(uri: str) -> SExp:
    model = SExp.list("model")
    model.append(write_layer.string(uri))
    for name, value in (("offset", 0), ("scale", 1), ("rotate", 0)):
        model.append(SExp.list(name, SExp.list("xyz", value, value, value)))
    return model


def _placed(footprint: SExp, at: tuple[float, float]) -> SExp:
    node = SExp.list("at")
    for value in at:
        node.append(write_layer.number(value))
    footprint.insert_after("layer", node)
    return footprint


def _scratch(folder: Path, footprint: SExp, name: str) -> Path:
    cal = SExp.list("footprint", write_layer.string("CAL"), SExp.list("layer", write_layer.string("F.Cu")))
    cal.append(_model_node("${KIPRJMOD}/cal.wrl"))
    board = PCB.create(width=120.0, height=120.0, center=False)
    board._sexp.append(_placed(cal, _CAL_AT))
    board._sexp.append(_placed(footprint, _PART_AT))
    target = folder / name
    write_layer.save_pcb(board, target)
    return target


def _export(board: Path) -> tuple[str, str]:
    """``(VRML text, what kicad-cli reported)``."""
    from boardproof import part_adoption
    from boardproof.kicad_cli import find_kicad_cli

    out = board.with_suffix(".vrml.wrl")
    done = subprocess.run(
        [str(find_kicad_cli()), "pcb", "export", "vrml", "--units", "mm", "--force", "-o", str(out), str(board)],
        capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=part_adoption.RENDER_TIMEOUT_S,
    )  # fmt: skip
    if done.returncode != 0 or not out.is_file():
        raise _NotChecked(f"kicad-cli pcb export vrml exited {done.returncode} with no file")
    return out.read_text(encoding="utf-8", errors="replace"), done.stdout + done.stderr


def _calibration(meshes: list) -> tuple[float, float, float]:
    """The world point of the calibration model's origin: its board place and the board surface."""
    spans = [v * _UNIT_MM for v in _CAL]
    for _, mesh in meshes:
        if len(mesh) != 4:
            continue
        origin = tuple(min(p[i] for p in mesh) for i in range(3))
        wanted = [origin] + [tuple(origin[j] + (spans[i] if j == i else 0) for j in range(3)) for i in range(3)]
        if all(any(math.dist(w, p) < 0.01 for p in mesh) for w in wanted):
            return origin
    raise _NotChecked("the calibration model is not where the export should hold it")


def _model_points(footprint: SExp, model: Path) -> tuple[list[tuple[float, float, float]], list[str]]:
    """The model's points in the footprint's frame (x right, y down as in the file, z above the board surface), and
    what the reader reported."""
    from boardproof import part_adoption

    wrl = _wrl_contents(model.read_text(encoding="utf-8", errors="replace")) if model.suffix.lower() == ".wrl" else None
    layer = child(footprint, "layer")
    if layer is None or layer.get_string(0) != "F.Cu":
        raise _NotChecked("the footprint is not on F.Cu")
    if len(part_adoption._model_nodes(footprint)) > 1:
        raise _NotChecked("the footprint carries more than one (model ...)")
    with tempfile.TemporaryDirectory(prefix="boardproof_model_") as tmp:
        folder = Path(tmp)
        name = "model" + model.suffix.lower()
        shutil.copyfile(model, folder / name)
        (folder / "cal.wrl").write_text(_CAL_WRL, encoding="utf-8")
        nodes = part_adoption._model_nodes(footprint)
        if nodes:
            write_layer.set_string(nodes[0], 0, "${KIPRJMOD}/" + name)
        else:
            footprint.append(_model_node("${KIPRJMOD}/" + name))
        with_text, report = _export(_scratch(folder, footprint, "with.kicad_pcb"))
        for node in part_adoption._model_nodes(footprint):
            footprint.remove(node)
        footprint.remove(child(footprint, "at"))
        bare_text, _ = _export(_scratch(folder, footprint, "bare.kicad_pcb"))
    bare, full = Counter(_meshes(bare_text)), Counter(_meshes(with_text))
    if bare - full:
        raise _NotChecked("the two exports differ in more than the model")
    drawn = list((full - bare).elements())
    added = [p for _, mesh in drawn for p in mesh]
    if wrl is not None and (len(drawn), sum(t for t, _ in drawn)) != wrl:
        raise _NotChecked(f"kicad-cli drew {len(drawn)} of the {wrl[0]} face sets of the WRL file, or not all their faces")
    if not added:
        raise _NotChecked("kicad-cli drew no geometry of the model (not loaded, hidden or empty)")
    ox, oy, oz = _calibration(list(bare))
    dx, dy = _CAL_AT[0] - _PART_AT[0], _CAL_AT[1] - _PART_AT[1]
    messages = [line.strip() for line in re.sub(r"\x1b\[[\d;]*m", "", report).splitlines() if "ERR" in line]
    return [(x - ox + dx, -(y - oy) + dy, z - oz) for x, y, z in added], messages


def check_model(footprint_file: Path, model: Path) -> dict:
    """Whether the model, as the footprint places it, sits on the board and reaches over every counted pad.
    ``result``: ``fail``, ``not_checked`` or ``ok``."""
    from boardproof import part_adoption

    try:
        footprint = write_layer.load(footprint_file)
        if footprint.name == "module" or any(child(a, "mid") is None for a in part_adoption._children(footprint, "fp_arc")):
            footprint = part_adoption._upgraded_footprint(footprint_file)
        points, messages = _model_points(footprint, model)
    except _NotChecked as exc:
        return {"result": "not_checked", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a model that was not read is never fine
        return {"result": "not_checked", "reason": f"the model could not be read ({type(exc).__name__}: {exc})"}
    xs, ys, zs = ([p[i] for p in points] for i in range(3))
    low, high = min(zs), max(zs)
    tolerance = MODEL_Z_TOLERANCE_MM
    # What may reach below the surface of a correct part: pins and pegs in holes, a body in a cut-out.
    holes = any(part_adoption._pad_number_and_type(p)[1] in ("thru_hole", "np_thru_hole")
                for p in part_adoption._children(footprint, "pad"))
    cut_out = any(
        str(v) == "Edge.Cuts" for c in footprint.children if not c.is_atom and c.name.startswith("fp_")
        for layer in [child(c, "layer")] if layer is not None for v in layer.values)  # fmt: skip
    seated: dict = {"lowest_point_mm": round(low, 3), "highest_point_mm": round(high, 3), "tolerance_mm": tolerance}
    if low > tolerance:
        seated.update(result="fail", reason=f"the model's lowest point is {low:.3f} mm above the board")
    elif high <= tolerance and not cut_out:  # pins and pegs reach below; a body does not go with them
        seated.update(result="fail", reason="the whole model is at or below the board surface")
    elif (holes or cut_out) and low < -tolerance:
        seated.update(result="not_checked", reason=f"the model reaches {-low:.3f} mm below the surface and the footprint "
                      "has holes or a cut-out for that; whether its body sits on the board is not measured")
    elif low >= -tolerance and high > tolerance:
        seated["result"] = "ok"
    elif low >= -tolerance:
        seated.update(result="not_checked", reason="the model is flat at the surface of a footprint with a cut-out")
    else:
        seated.update(result="fail", reason=f"the model reaches {-low:.3f} mm below the board surface")
    box = [min(xs), min(ys), max(xs), max(ys)]
    covers: dict = {"model_box_mm": [round(v, 3) for v in box]}
    try:
        covers.update(_covers(_pads(footprint)[0], box))
    except _NotChecked as exc:
        covers.update(result="not_checked", reason=str(exc))
    out = {"result": _worst([seated["result"], covers["result"]], "ok", "fail"), "seated": seated, "covers_pads": covers,
           "limits": "lowest point and outline box only: a turned, mirrored or slightly shifted model is not seen"}  # fmt: skip
    if messages:
        out["reader_messages"] = messages
        if out["result"] == "ok":
            out.update(result="not_checked", reason="kicad-cli reported errors while reading the model: it may be read in part")
    return out


def _covers(pads: list[dict], box: list[float]) -> dict:
    """``fail``: the model's box misses the centre of a through-hole pad, or all of an SMD pad's copper.
    ``not_checked``: it reaches the copper of each SMD pad but not every centre, as a chip ending short of them does."""
    x0, y0, x1, y1 = box[0] - _SAME_MM, box[1] - _SAME_MM, box[2] + _SAME_MM, box[3] + _SAME_MM
    outside: set[str] = set()
    short: set[str] = set()
    unmeasured: set[str] = set()
    for pad in pads:
        node, number = pad["node"], pad["number"]
        x, y = _numbers(child(node, "at"), f"(at) of pad {number}", 2)[:2]
        inside = x0 <= x <= x1 and y0 <= y <= y1
        if pad["kind"] == "thru_hole":  # the pin stands in the hole: the model has to reach it
            if not inside:
                outside.add(number)
            continue
        drill = child(node, "drill")
        offset = child(node, "padstack") is not None or (drill is not None and child(drill, "offset") is not None)
        if inside and not offset:
            continue
        if offset or str(node.get_string(2)) not in ("circle", "rect", "oval", "roundrect"):
            unmeasured.add(number)
            continue
        width, height = _numbers(child(node, "size"), f"(size) of pad {number}", 2)[:2]
        if str(node.get_string(2)) == "circle":
            height = width
        turn = math.radians(_angle(node, number))
        half_x = (abs(width * math.cos(turn)) + abs(height * math.sin(turn))) / 2
        half_y = (abs(width * math.sin(turn)) + abs(height * math.cos(turn))) / 2
        reached = x - half_x < x1 and x + half_x > x0 and y - half_y < y1 and y + half_y > y0
        (short if reached else outside).add(number)
    if outside:
        return {"result": "fail", "pads_outside": sorted(outside),
                "reason": f"the model does not reach pad {', '.join(sorted(outside))}"}  # fmt: skip
    if unmeasured:
        return {"result": "not_checked",
                "reason": f"the copper of pad {', '.join(sorted(unmeasured))} is not measured (offset, padstack or shape)"}
    if short:
        return {"result": "not_checked", "pads_short_of_centre": sorted(short),
                "reason": f"the model reaches the copper but not the centre of pad {', '.join(sorted(short))}"}  # fmt: skip
    return {"result": "ok"}


def model_failures(check: dict) -> str:
    return "; ".join(check[k]["reason"] for k in ("seated", "covers_pads") if check[k]["result"] == "fail")
