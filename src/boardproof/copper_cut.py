"""Total copper width between two groups of pads over all parallel routes: the minimum cut (GitHub issue 703).

Read-only and no KiCad here: the copper is the one ``copper_width`` draws. Each layer's copper, less the two groups of
pads, is triangulated (``sheet_current``'s mesh), and a flow is pushed from one group to the other that is nowhere denser
than 1 per mm of width, has no source in the copper and does not leave it. Every such flow is at most the length of every
cut (max-flow min-cut in the plane, Strang), so the largest one found by the linear program is a LOWER bound of the
minimum cut of the drawn copper, never more. The dual values of the program are the cut itself: they add up to the
figure and say on which layer and where it is.

A via or plated hole takes flow from the rim of its hole and hands it to another layer, at most its circumference. It
takes flow in or gives it out on one layer, never both, so nothing is led across a hole.
"""

from __future__ import annotations

import math
import time
from typing import Any

from boardproof import copper_width as cw

MAX_CUTS = 10
MAX_TRIANGLES = 40_000
_METHOD = "highs-ipm"
SOLVE_TIME_LIMIT_S = 120
_REFINE_TIME_S = 60  # no further round after this long
_DIRECTIONS = 16  # of the polygon drawn inside the unit circle that holds the flow of a triangle
_STEP_MM = 1.0  # outline pieces are no longer than this
_FINEST = 0.6
_ROUNDS = 6  # of splitting the triangles of the cut
_GAIN = 0.005
_SHRINK_MM = 0.002  # copper is drawn smaller by this before its outline is simplified by the same, so it stays inside
_RIM_MM = 1e-4
_APART_MM = 1.0  # parts of the cut closer than this are one place
_SHOWN = 10

NOT_CHECKED = [
    "A width, not a current: the routes of a cut do not carry equal shares (short, wide routes carry more), and it says nothing "
    "about resistance, current density or temperature (report_copper_resistance).",
    "Copper thickness is not weighed: a millimetre on a thin inner layer counts like one on a thick outer layer.",
    "A via or plated hole counts with its circumference where the cut goes through it (barrels_mm, listed), although its plating "
    "is usually thinner than a layer's foil. Its wall leading current round its own hole on one layer is not counted.",
    "The pads of one group are one ideal terminal over their whole copper, on every layer they are on; lead and solder are not seen. "
    "A drilled pad lying on a surface pad of its number is a thermal via, not a terminal. A hole only partly under a terminal pad "
    "is fed by the pad into its barrel over no more than the length of rim the pad touches; copper round the rest of it on that "
    "layer leads into the barrel at the source and out of it at the sink, never the other way.",
    "Only the named net's copper counts. Every drill of any net is cut out; a pad or via ring that is not drawn (unused layers "
    "removed) is not counted.",
    "Copper beyond a board edge or slot is not cut off (DRC reports that). Copper graphics without a net are not drawn.",
    "Not DRC, not a rating, not a verdict on the board and not verify_board.",
]
ACCURACY = (
    "total_width_mm is at most the minimum cut of the drawn copper (rounded down), never over it. It can be under it, by no "
    "stated bound: what the mesh cannot follow, copper at odd angles, and what cuts_not_checked leaves out of the cut."
)


class _Union:
    def __init__(self) -> None:
        self.parent: dict = {}

    def root(self, a: Any) -> Any:
        while self.parent.setdefault(a, a) != a:
            self.parent[a] = self.parent[self.parent[a]]
            a = self.parent[a]
        return a

    def join(self, a: Any, b: Any) -> None:
        self.parent[self.root(a)] = self.root(b)


def _leads(pads: list[dict]) -> list[dict]:
    """The pads of one number that are a terminal: all but the drilled ones lying on a surface pad of it (its thermal vias,
    whose barrels carry no more than their circumference)."""
    flat = [shape for p in pads if p["hole"] is None for shape in p["shapes"].values()]
    return [p for p in pads if p["hole"] is None or not any(shape.intersects(p["hole"]) for shape in flat)]


class _Model:
    """Meshes of the copper between two pad groups. Nodes: ``("end", 0)`` source, ``("end", 1)`` sink,
    ``("via", junction, layer)``."""

    def __init__(self, net: cw._Net, source: list[str], sink: list[str]) -> None:
        from shapely.ops import unary_union

        from boardproof.sheet_current import Contact, Sheet, _Mesh

        self.net = net
        self.junctions = net.junctions
        pads = [[p for name in names for p in _leads(net.terminals[name])] for names in (source, sink)]
        ends: list[dict[str, Any]] = [{}, {}]
        for side in (0, 1):
            for layer in net.layers:
                shapes = [p["shapes"][layer] for p in pads[side] if layer in p["shapes"]]
                if shapes:
                    ends[side][layer] = unary_union(shapes)
        if any(layer in ends[1] and ends[0][layer].intersects(ends[1][layer]) for layer in ends[0]):
            raise cw._Unsettled("a source pad and a sink pad touch each other")
        led = [[p["hole"] for p in pads[side] if p["hole"] is not None] for side in (0, 1)]
        self.node: dict[tuple[int, str], tuple] = {}
        self.partly: dict[tuple, tuple[int, float, Any]] = {}  # via node of a hole partly under a terminal -> (side, rim length, rim)
        for j, junction in enumerate(self.junctions):
            hole = junction["hole"]
            for layer in net.layers:
                if layer not in junction["layers"]:
                    continue
                under = [[*led[side], *([ends[side][layer]] if layer in ends[side] else [])] for side in (0, 1)]
                sides = [side for side in (0, 1) if any(shape.intersects(hole) for shape in under[side])]
                if len(sides) > 1:
                    raise cw._Unsettled("a source pad and a sink pad share a via or hole")
                covered = sides and any(shape.buffer(_RIM_MM + _SHRINK_MM).covers(hole) for shape in under[sides[0]])
                self.node[j, layer] = ("end", sides[0]) if covered else ("via", j, layer)
                if sides and not covered:  # the pad touches the barrel, the copper round the rest of the hole does not reach the pad by it
                    rim = hole.boundary.intersection(unary_union(under[sides[0]]))
                    self.partly["via", j, layer] = (sides[0], rim.length, rim)
        self.meshes: list[tuple[str, Any]] = []
        for layer in net.layers:
            copper = net.copper[layer].buffer(-_SHRINK_MM, join_style="mitre").simplify(_SHRINK_MM)
            for side in (0, 1):
                if layer in ends[side]:
                    copper = copper.difference(ends[side][layer])
            for poly in cw._polygons(copper):
                contacts = [Contact(junction["hole"].buffer(_RIM_MM + 2 * _SHRINK_MM), j)
                            for j, junction in enumerate(self.junctions)
                            if (j, layer) in self.node and junction["hole"].distance(poly) <= 2 * _SHRINK_MM + _RIM_MM]
                # an outline piece on a pad group: its nodes are -1 (source) and -2 (sink)
                contacts += [Contact(ends[side][layer].buffer(_RIM_MM), -1 - side) for side in (0, 1)
                             if layer in ends[side] and ends[side][layer].distance(poly) <= _RIM_MM]
                if not contacts:
                    continue
                mesh = _Mesh(Sheet(poly, 1.0, contacts, layer), build=False)
                _shorten(mesh)
                mesh._seed(_FINEST)
                mesh.triangulate()
                self.meshes.append((layer, mesh))

    def of_contact(self, number: int, layer: str) -> tuple:
        return ("end", -1 - number) if number < 0 else self.node[number, layer]

    def size(self) -> int:
        return sum(len(mesh.tri) for _layer, mesh in self.meshes)


def _shorten(mesh: Any) -> None:
    import numpy as np

    while True:
        a, b = mesh.segs.T
        long = np.flatnonzero(np.hypot(*(mesh.pts[b] - mesh.pts[a]).T) > _STEP_MM)
        if not len(long):
            return
        mesh._split(long)


def _refine(model: _Model, parts: list, width: float, step: float) -> None:
    """A finer mesh round the cut just found. In the middle of every inner side there that runs from outline to outline a
    point is added: without one the flow function of such a triangle is fixed by the outline alone, and an obtuse one lets
    less through than the copper does. The triangles of the cut are split too."""
    import numpy as np
    from scipy.spatial import cKDTree

    hot = [part > 1e-6 * width for part in parts]
    spots = [mesh.pts[mesh.tri[mine]].mean(axis=1) + mesh.origin for (_layer, mesh), mine in zip(model.meshes, hot, strict=True)]
    for number, (layer, mesh) in enumerate(model.meshes):
        here = [s for (on, _m), s in zip(model.meshes, spots, strict=True) if on == layer and len(s)]
        if not here:
            continue
        near = cKDTree(np.concatenate(here)).query(mesh.pts[mesh.tri].mean(axis=1) + mesh.origin)[0] <= _APART_MM
        marked = np.flatnonzero(hot[number] & (np.sqrt(mesh.area) > 0.05))
        n = len(mesh.pts)
        rim = np.zeros(n, dtype=bool)
        rim[mesh.segs] = True
        inner = np.bincount(mesh.side.ravel(), minlength=len(mesh.side_keys)) == 2
        keys = mesh.side_keys[np.unique(mesh.side[near])[inner[np.unique(mesh.side[near])]]]
        a, b = keys // n, keys % n
        length = np.hypot(*(mesh.pts[a] - mesh.pts[b]).T)
        both = (rim[a] & rim[b] & (length > 0.05)) | (length > step)
        points = (mesh.pts[a[both]] + mesh.pts[b[both]]) / 2
        if len(marked):
            mesh.refine(marked)
        if len(points):
            mesh._add(points)
        a, b = mesh.segs.T
        long = np.hypot(*(mesh.pts[b] - mesh.pts[a]).T) > step
        long &= cKDTree(np.concatenate(here)).query((mesh.pts[a] + mesh.pts[b]) / 2 + mesh.origin)[0] <= _APART_MM
        if long.any():
            mesh._split(np.flatnonzero(long))
        mesh.triangulate()


class _Program:
    """The linear program: one flow per triangle side that may carry one, one per barrel between two layers."""

    def __init__(self, model: _Model) -> None:
        import numpy as np

        groups = _Union()
        self.rims: dict[tuple, list[tuple[int, float]]] = {}  # via node -> [(variable, sign of flow into the node)]
        self.sources: list[tuple[int, float]] = []  # flow out of the source into the copper
        fields, limits, self.triangles = [], [], []  # per mesh: the flow of each triangle and its bound, scaled; (layer, mesh)
        sides_of: list[tuple] = []  # per mesh: (side variable, side sign)
        count, first = 0, 0
        for number, (layer, mesh) in enumerate(model.meshes):
            used = np.bincount(mesh.side.ravel(), minlength=len(mesh.side_keys))
            touch = mesh.side_touch
            open_ = (used == 2) | (touch >= 0)
            variable = np.where(open_, count + np.cumsum(open_) - 1, -1)
            count += int(open_.sum())
            flat = mesh.side.ravel()
            # +1 for the triangle that meets a side first, -1 for the other: the side's flow is out of the first
            sign = np.full(len(flat), -1.0)
            sign[np.unique(flat, return_index=True)[1]] = 1.0
            sign = sign.reshape(mesh.side.shape)
            sides_of.append((variable[mesh.side], sign))
            p = mesh.pts[mesh.tri]
            arm = p.mean(axis=1)[:, None, :] - p  # side i lies opposite corner i: flow = sum of side flow * arm / (2 area)
            length = np.hypot(arm[:, :, 0], arm[:, :, 1]).max(axis=1)
            fields.append(arm * (sign / length[:, None])[:, :, None])  # each triangle's rows divided by 2 area / length
            limits.append(2 * mesh.area / length)
            self.triangles.append((number, layer, mesh, first))
            first += len(mesh.tri)
            order = np.argsort(flat, kind="stable")
            twice = order[:-1][flat[order][:-1] == flat[order][1:]]
            after = order[1:][flat[order][:-1] == flat[order][1:]]
            for one, two in zip(twice // 3, after // 3, strict=True):
                groups.join((number, int(one)), (number, int(two)))
            for tri, i in zip(*np.nonzero((used[mesh.side] == 1) & (touch[mesh.side] >= 0)), strict=True):
                contact = mesh.sheet.contacts[touch[mesh.side[tri, i]]].node
                node = model.of_contact(contact, layer)
                groups.join((number, int(tri)), node)
                entry = (int(variable[mesh.side[tri, i]]), 1.0)  # out of its only triangle
                if node == ("end", 0):
                    self.sources.append((entry[0], -1.0))
                elif node[0] == "via":
                    self.rims.setdefault(node, []).append(entry)
        self.barrels: list[tuple[int, int, str, str, float]] = []  # variable, junction, upper layer, lower layer, cap
        for j, junction in enumerate(model.junctions):
            on = [layer for layer in model.net.layers if (j, layer) in model.node]
            for upper, lower in zip(on, on[1:], strict=False):
                one, two = model.node[j, upper], model.node[j, lower]
                if one == two:
                    continue
                groups.join(one, two)
                for end, sign in ((one, 1.0), (two, -1.0)):  # a positive barrel flow runs from upper to lower
                    if end == ("end", 0):
                        self.sources.append((count, sign))
                cap = math.pi * junction["drill"] * math.cos(math.pi / _DIRECTIONS)  # as tight as the flow's polygon
                self.barrels.append((count, j, upper, lower, cap))
                count += 1
        self.links: list[tuple[int, tuple, int, float]] = []  # variable, via node, side, cap: from the source, or to the sink
        for node, (side, arc, _rim) in model.partly.items():
            groups.join(("end", side), node)
            if side == 0:
                self.sources.append((count, 1.0))
            self.links.append((count, node, side, arc))
            count += 1
        self.joined = groups.root(("end", 0)) == groups.root(("end", 1))
        self.count, self.sides_of, self.fields, self.model = count, sides_of, fields, model
        self.limit = np.repeat(np.concatenate(limits), _DIRECTIONS) * math.cos(math.pi / _DIRECTIONS)

    def solve(self) -> tuple[float, list, list]:
        """(width, per mesh the part of the cut in each triangle, per barrel variable its part)."""
        import numpy as np
        from scipy.sparse import coo_matrix

        low = np.full(self.count, -np.inf)
        high = np.full(self.count, np.inf)
        for var, _j, _u, _l, cap in self.barrels:
            low[var], high[var] = -cap, cap
        rows, cols, vals = [], [], []  # equalities: no source in a triangle, nothing kept in a via
        line = 0
        for variable, sign in self.sides_of:
            on = variable >= 0
            rows.append(line + np.nonzero(on)[0])
            cols.append(variable[on])
            vals.append(sign[on])
            line += len(variable)
        nodes: dict[tuple, dict[int, float]] = {}
        for node, rim in self.rims.items():
            for var, sign in rim:
                nodes.setdefault(node, {})[var] = sign
        for var, node, side, cap in self.links:
            low[var], high[var] = 0.0, cap
            nodes.setdefault(node, {})[var] = 1.0 if side == 0 else -1.0
        for node, rim in self.rims.items():  # a partly covered hole: copper into the barrel at the source, out of it at the sink
            if node in self.model.partly:
                into = 1 if self.model.partly[node][0] == 0 else -1
                for var, sign in rim:
                    low[var], high[var] = (0.0, np.inf) if sign * into > 0 else (-np.inf, 0.0)
        for var, j, upper, lower, _cap in self.barrels:
            for layer, sign in ((upper, -1.0), (lower, 1.0)):
                node = self.model.node[j, layer]
                if node[0] == "via":
                    nodes.setdefault(node, {})[var] = sign
        for entries in nodes.values():
            rows.append(np.full(len(entries), line))
            cols.append(np.array(list(entries)))
            vals.append(np.array(list(entries.values())))
            line += 1
        equal = coo_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(line, self.count)).tocsr()
        angle = (np.arange(_DIRECTIONS) + 0.5) * 2 * math.pi / _DIRECTIONS
        normals = np.column_stack([np.cos(angle), np.sin(angle)])
        rows, cols, vals, line = [], [], [], 0
        for (variable, _sign), field in zip(self.sides_of, self.fields, strict=True):
            n = len(variable)
            value = np.einsum("tid,kd->tki", field, normals)  # triangle, direction, side
            var = np.broadcast_to(variable[:, None, :], value.shape)
            row = np.broadcast_to((line + np.arange(n * _DIRECTIONS)).reshape(n, _DIRECTIONS, 1), value.shape)
            on = var >= 0
            rows.append(row[on])
            cols.append(var[on])
            vals.append(value[on])
            line += n * _DIRECTIONS
        most = coo_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(line, self.count)).tocsr()
        cost = np.zeros(self.count)
        for var, sign in self.sources:
            cost[var] -= sign

        result = self._run(cost, most, equal, low, high)
        # flow that enters a via on one side of its hole and leaves on the other was led across the hole: hold every
        # rim to the direction of what it hands over (none: closed), and solve again
        again = False
        for rim in self.rims.values():
            into = np.array([result.x[var] * sign for var, sign in rim])
            if into.max() > 1e-7 and into.min() < -1e-7:
                again = True
        if again:
            for node, rim in self.rims.items():
                if node in self.model.partly:
                    continue
                total = sum(result.x[var] * sign for var, sign in rim)
                for var, sign in rim:
                    toward = sign * (1 if total > 1e-7 else -1 if total < -1e-7 else 0)
                    low[var], high[var] = (0.0, np.inf) if toward > 0 else (-np.inf, 0.0) if toward < 0 else (0.0, 0.0)
            result = self._run(cost, most, equal, low, high)
        width = float(-result.fun)
        per = -(result.ineqlin.marginals * self.limit).reshape(-1, _DIRECTIONS).sum(axis=1)
        parts, at = [], 0
        for variable, _sign in self.sides_of:
            parts.append(per[at: at + len(variable)])
            at += len(variable)
        barrels = [float((result.lower.marginals[var] - result.upper.marginals[var]) * cap) for var, _j, _u, _l, cap in self.barrels]
        fed = [(node, float(-result.upper.marginals[var] * cap)) for var, node, _side, cap in self.links]  # the cut through a touched rim
        return width, parts, barrels, fed

    def _run(self, cost: Any, most: Any, equal: Any, low: Any, high: Any) -> Any:
        import numpy as np
        from scipy.optimize import linprog

        result = linprog(cost, A_ub=most, b_ub=self.limit, A_eq=equal, b_eq=np.zeros(equal.shape[0]),
                         bounds=np.column_stack([low, high]), method=_METHOD, options={"time_limit": SOLVE_TIME_LIMIT_S})
        if result.status != 0:
            raise cw._Unsettled(f"the flow could not be solved within {SOLVE_TIME_LIMIT_S} s ({result.message})")
        return result


def _places(model: _Model, parts: list, total: float) -> list[dict]:
    """The parts of the cut in the copper, triangles close to one another taken together; widest first."""
    import numpy as np
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree

    out: list[dict] = []
    for layer in model.net.layers:
        chosen = [(mesh, part, part > 1e-6 * total) for (on, mesh), part in zip(model.meshes, parts, strict=True) if on == layer]
        if not any(hot.any() for _m, _p, hot in chosen):
            continue
        middle = np.concatenate([mesh.pts[mesh.tri[hot]].mean(axis=1) + mesh.origin for mesh, _p, hot in chosen])
        width = np.concatenate([part[hot] for _m, part, hot in chosen])
        pairs = cKDTree(middle).query_pairs(_APART_MM, output_type="ndarray")
        from scipy.sparse import coo_matrix

        graph = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(middle), len(middle)))
        groups = connected_components(graph, directed=False)[1]
        for group in np.unique(groups):
            mine = groups == group
            centre = (middle[mine] * width[mine, None]).sum(axis=0) / width[mine].sum()
            x, y = middle[mine][np.argmin(((middle[mine] - centre) ** 2).sum(axis=1))]
            out.append({"layer": layer, "x_mm": round(float(x), 3), "y_mm": round(float(y), 3), "width_mm": round(float(width[mine].sum()), 3)})
    return sorted(out, key=lambda p: -p["width_mm"])


def _down(value: float) -> float:
    return math.floor(value * 1000 + 1e-6) / 1000


def measure_cut(net: cw._Net, source: list[str], sink: list[str]) -> dict:
    """The figures of one cut, or ``{"status": "no_path"}``. Raises ``cw._Unsettled`` when no figure can be given."""
    model = _Model(net, source, sink)
    began = time.monotonic()
    if not model.meshes and any(net.route(a, b, 0.0, net.layers, True) for a in source for b in sink):
        raise cw._Unsettled("only vias or holes join them, with no copper between the pads: no width is calculated")
    if not model.meshes:
        return {"status": "no_path"}
    best: tuple | None = None
    stalled = 0
    for _round in range(_ROUNDS):
        if model.size() > MAX_TRIANGLES:
            if best is None:
                raise cw._Unsettled(f"over {MAX_TRIANGLES} triangles are needed: the copper of this net is too large for the cut")
            break
        program = _Program(model)
        if not program.joined:
            if any(net.route(a, b, 0.0, net.layers, True) for a in source for b in sink):
                raise cw._Unsettled("they are joined only by copper narrower than about 0.01 mm")
            return {"status": "no_path"}
        try:
            width, parts, barrels, fed = program.solve()
        except cw._Unsettled:
            if best is None:
                raise
            break  # the finer mesh took too long: the bound of the coarser one stands
        stalled = stalled + 1 if best and width - best[0] <= _GAIN * width else 0
        if best is None or width > best[0]:
            best = (width, parts, barrels, fed, program, _places(model, parts, width))  # read off before the meshes change
        if stalled == 2 or time.monotonic() - began > _REFINE_TIME_S:
            break
        _refine(model, parts, width, max(0.5 ** (_round + 1), 0.2))
    width, parts, barrels, fed, program, places = best  # type: ignore[misc]
    if width < 1e-3:
        raise cw._Unsettled("the drawn copper joins them along less than 0.001 mm of width")
    per_layer = {layer: 0.0 for layer in net.layers}
    at: dict[int, float] = {}
    for (_var, j, _u, _l, _cap), part in zip(program.barrels, barrels, strict=True):
        at[j] = at.get(j, 0.0) + part
    for (layer, _mesh), part in zip(model.meshes, parts, strict=True):
        per_layer[layer] += float(part.sum())
    for node, part in fed:  # copper of the layer: where the pad meets the rim of the hole
        if part > 1e-6 * width:
            layer, spot = node[2], model.partly[node][2].representative_point()
            per_layer[layer] += part
            places.append({"layer": layer, "x_mm": round(spot.x, 3), "y_mm": round(spot.y, 3), "width_mm": round(part, 3)})
    places.sort(key=lambda p: -p["width_mm"])
    through = [{"item": net.junctions[j]["label"], "width_mm": round(part, 3)} for j, part in at.items() if part > 1e-6 * width]
    through.sort(key=lambda b: -b["width_mm"])
    return {
        "status": "measured",
        "total_width_mm": _down(width),
        "per_layer_mm": {layer: round(value, 3) for layer, value in per_layer.items() if value > 1e-6 * width},
        "barrels_mm": round(sum(at.values()), 3),
        "neck": places[:_SHOWN],
        "neck_places": len(places),
        "barrels_in_cut": through[:_SHOWN],
        "barrels_in_cut_count": len(through),
        "barrels_of_net": len(net.junctions),
    }
