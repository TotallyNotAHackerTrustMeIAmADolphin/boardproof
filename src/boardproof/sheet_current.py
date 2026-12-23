"""Direct current in thin copper sheets joined by resistors: the numeric part of ``copper_resistance`` (issue 561).

No KiCad here. A sheet is one shapely polygon with a sheet conductance (thickness / resistivity, in siemens). A contact
is an outline piece held at one potential (a terminal pad, a via or plated hole) and is a node of a resistor network.

The mesh is a Delaunay triangulation that follows every outline exactly. It is solved twice:

- continuous linear elements: the potential is admissible, so the resistance comes out too LOW, never too high (Dirichlet);
- Crouzeix-Raviart elements (one value per triangle side): the current has no source and does not leave the copper
  (its normal part is equal on both sides of every inner side and zero on the outline), so the resistance comes out too
  HIGH, never too low (Thomson).

The true resistance of the drawn model lies between the two. Triangles where the two currents differ most are split until the
range is within the tolerance; when that is not reached, ``Unsettled`` is raised and there is no figure.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

MAX_TRIANGLES = 600_000
MAX_ROUNDS = 25
_MAX_CONFORM = 60  # rounds of splitting outline pieces that are not yet triangle sides
_ON_MM = 1e-6  # an outline piece this close to a contact's shape lies on it
_FINEST_MM = 0.15  # spacing of the first inner points; refinement goes on from there
_MARK = 0.6  # share of the difference between the two solutions that one round splits


class Unsettled(Exception):
    """No resistance can be stated; the message says why."""


@dataclass
class Contact:
    """``shape`` is already cut out of the sheet; ``node`` is its network node."""

    shape: Any
    node: int


@dataclass
class Sheet:
    copper: Any
    siemens: float
    contacts: list[Contact]
    tag: Any = None  # the caller's (a layer name)


@dataclass
class Solution:
    low_ohm: float
    high_ohm: float
    triangles: int
    potential: np.ndarray  # per network node, with 1 A flowing from source to sink
    meshes: list[_Mesh] = field(default_factory=list)  # each with .flow: A/mm per triangle, for 1 A


def _keys(a: np.ndarray, b: np.ndarray, n: int) -> np.ndarray:
    return np.minimum(a, b).astype(np.int64) * n + np.maximum(a, b)


class _Mesh:
    """One polygon's triangles. ``segs`` are the outline pieces (point pairs), ``ties`` the network node of each or -1."""

    def __init__(self, sheet: Sheet) -> None:
        import shapely

        self.sheet = sheet
        poly = sheet.copper
        shapely.prepare(poly)
        self.origin = np.array(poly.bounds[:2])
        index: dict[tuple[float, float], int] = {}
        segs: list[tuple[int, int]] = []
        for ring in (poly.exterior, *poly.interiors):
            ids = [index.setdefault((x, y), len(index)) for x, y in ring.coords]
            segs.extend((i, j) for i, j in zip(ids, ids[1:], strict=False) if i != j)
        self.pts = np.array(list(index), dtype=float) - self.origin
        self.segs = np.array(segs, dtype=np.int64)
        self.ties = np.full(len(segs), -1, dtype=np.int64)
        ends = self.pts[self.segs] + self.origin
        mid = shapely.points(ends.mean(axis=1))
        one, two = shapely.points(ends[:, 0]), shapely.points(ends[:, 1])
        for contact in sheet.contacts:
            shapely.prepare(contact.shape)
            on = np.ones(len(segs), dtype=bool)
            for p in (mid, one, two):
                on &= shapely.dwithin(contact.shape, p, _ON_MM)
            self.ties[on] = contact.node
        self._seed()
        self.triangulate()

    def nodes(self) -> set[int]:
        return {int(t) for t in self.ties if t >= 0}

    def _seed(self) -> None:
        """Inner points on a quadtree: far apart in the middle of a wide sheet, close together near its outline."""
        import shapely

        poly = self.sheet.copper
        outline = shapely.STRtree(shapely.linestrings(self.pts[self.segs] + self.origin))
        size = max(self.pts.max(axis=0))
        x, y = np.array([size / 2]), np.array([size / 2])
        kept = []
        while len(x) and size > _FINEST_MM / 2:
            p = shapely.points(x + self.origin[0], y + self.origin[1])
            gap = outline.query_nearest(p, all_matches=False, return_distance=True)[1]
            inside = shapely.contains(poly, p)
            keep = inside & (gap > 1.2 * size)
            kept.append(np.column_stack([x[keep], y[keep]]))
            split = ~keep & (inside | (gap < size))
            x, y, size = x[split], y[split], size / 2
            x, y = (np.concatenate([x + dx * size / 2 for dx in (-1, 1, -1, 1)]),
                    np.concatenate([y + dy * size / 2 for dy in (-1, -1, 1, 1)]))
        if kept:
            self._add(np.concatenate(kept))

    def _add(self, points: np.ndarray) -> np.ndarray:
        first = len(self.pts)
        self.pts = np.concatenate([self.pts, points])
        return np.arange(first, first + len(points))

    def _split(self, which: np.ndarray) -> None:
        a, b = self.segs[which].T
        step = self.pts[b] - self.pts[a]
        new = self._add(self.pts[a] + step / 2)
        keep = np.ones(len(self.segs), dtype=bool)
        keep[which] = False
        self.segs = np.concatenate([self.segs[keep], np.column_stack([a, new]), np.column_stack([new, b])])
        self.ties = np.concatenate([self.ties[keep], self.ties[which], self.ties[which]])

    def triangulate(self) -> None:
        """Delaunay, with outline pieces split until each is a triangle side; then only the triangles in the copper."""
        import shapely
        from scipy.spatial import Delaunay

        for _ in range(_MAX_CONFORM):
            mesh = Delaunay(self.pts)
            tri = mesh.simplices.astype(np.int64)
            n = len(self.pts)
            sides = np.unique(np.concatenate([_keys(tri[:, i], tri[:, (i + 1) % 3], n) for i in range(3)]))
            missing = np.flatnonzero(~np.isin(_keys(*self.segs.T, n), sides))
            if not len(missing):
                break
            self._split(missing)
        else:
            raise Unsettled("the outline could not be meshed (it did not settle)")
        middle = self.pts[tri].mean(axis=1) + self.origin
        self.inside = shapely.contains_xy(self.sheet.copper, middle[:, 0], middle[:, 1])
        self.delaunay = mesh
        self.row = np.cumsum(self.inside) - 1  # simplex index -> row in tri
        self.tri = tri[self.inside]
        p = self.pts[self.tri]
        # opposite[i] is the side opposite corner i, turned by 90 degrees: twice the area times the gradient of corner i
        side = p[:, [2, 0, 1]] - p[:, [1, 2, 0]]
        twice = side[:, 0, 0] * side[:, 1, 1] - side[:, 0, 1] * side[:, 1, 0]
        self.area = np.abs(twice) / 2
        if not np.isclose(self.area.sum(), self.sheet.copper.area, rtol=1e-6, atol=1e-9) or self.area.min() <= 0:
            raise Unsettled("the mesh does not cover the copper")
        self.grad = np.stack([-side[:, :, 1], side[:, :, 0]], axis=2) / twice[:, None, None]
        self._number()

    def _number(self) -> None:
        """Local unknowns of both element kinds, and which of them are tied to a network node."""
        n = len(self.pts)
        self.point_tie = np.full(n, -1, dtype=np.int64)
        tied = self.ties >= 0
        for end in (0, 1):
            self.point_tie[self.segs[tied, end]] = self.ties[tied]
        # side i lies opposite corner i
        keys = np.stack([_keys(self.tri[:, (i + 1) % 3], self.tri[:, (i + 2) % 3], n) for i in range(3)], axis=1)
        self.side_keys, inverse = np.unique(keys, return_inverse=True)
        self.side = inverse.reshape(keys.shape)
        self.side_tie = np.full(len(self.side_keys), -1, dtype=np.int64)
        self.side_tie[np.searchsorted(self.side_keys, _keys(*self.segs[tied].T, n))] = self.ties[tied]

    def refine(self, marked: np.ndarray) -> None:
        """Split the longest side of every marked triangle."""
        n = len(self.pts)
        p = self.pts[self.tri[marked]]
        lengths = np.stack([np.hypot(*(p[:, (i + 1) % 3] - p[:, (i + 2) % 3]).T) for i in range(3)], axis=1)
        keys = np.unique(self.side_keys[self.side[marked, lengths.argmax(axis=1)]])
        seg_keys = _keys(*self.segs.T, n)
        on_outline = np.isin(keys, seg_keys)
        inner = keys[~on_outline]
        middle = (self.pts[inner // n] + self.pts[inner % n]) / 2
        if on_outline.any():
            self._split(np.flatnonzero(np.isin(seg_keys, keys[on_outline])))
        if len(middle):
            self._add(middle)
        self.triangulate()


def _solve(meshes: list[_Mesh], network: list[tuple[int, int, float]], nodes: int, source: int, sink: int,
           continuous: bool) -> tuple[float, np.ndarray, list[np.ndarray]]:
    """(ohm, potential of each network node, A/mm per triangle and mesh), for 1 A."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.sparse.linalg import splu

    rows, cols, vals, places = [], [], [], []
    count = nodes
    for mesh in meshes:
        ties = mesh.point_tie if continuous else mesh.side_tie
        place = np.where(ties >= 0, ties, count + np.cumsum(ties < 0) - 1)
        count += int((ties < 0).sum())
        dof = place[mesh.tri if continuous else mesh.side]
        grad = mesh.grad if continuous else -2 * mesh.grad
        local = np.einsum("tid,tjd->tij", grad, grad) * (mesh.area * mesh.sheet.siemens)[:, None, None]
        rows.append(np.repeat(dof, 3, axis=1).ravel())
        cols.append(np.tile(dof, (1, 3)).ravel())
        vals.append(local.ravel())
        places.append((dof, grad))
    for a, b, ohm in network:
        rows.append(np.array([a, b, a, b]))
        cols.append(np.array([a, b, b, a]))
        vals.append(np.array([1, 1, -1, -1]) / ohm)
    matrix = coo_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(count, count)).tocsc()
    group = connected_components(matrix, directed=False)[1]
    if group[source] != group[sink]:
        raise Unsettled("the mesh does not join the two terminals")
    known = np.zeros(count, dtype=bool)
    known[[source, sink]] = True
    free = np.flatnonzero((group == group[source]) & ~known)
    u = np.zeros(count)
    u[source] = 1.0
    if len(free):
        reduced = matrix[free][:, free]
        lu = splu(reduced, permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0.0, options={"SymmetricMode": True})
        right = -matrix[free][:, [source]].toarray().ravel()
        x = lu.solve(right)
        x += lu.solve(right - reduced @ x)
        u[free] = x
    siemens = float(u @ (matrix @ u))
    if not (math.isfinite(siemens) and siemens > 0):
        raise Unsettled("the equations have no usable solution")
    flows = [-np.einsum("ti,tid->td", u[dof], grad) * (mesh.sheet.siemens / siemens)
             for mesh, (dof, grad) in zip(meshes, places, strict=True)]
    return 1 / siemens, u[:nodes] / siemens, flows


def solve(sheets: list[Sheet], network: list[tuple[int, int, float]], nodes: int, source: int, sink: int,
          tolerance: float) -> Solution:
    """The resistance between two network nodes; the range is at most ``tolerance`` of its middle."""
    meshes = [_Mesh(s) for s in sheets]
    meshes = [m for m in meshes if len(m.nodes()) > 1]  # copper with one contact carries no current
    if not meshes and not network:
        raise Unsettled("no copper joins the two terminals along more than a point")
    seen = ""
    for _ in range(MAX_ROUNDS):
        size = sum(len(m.tri) for m in meshes)
        if size > MAX_TRIANGLES:
            raise Unsettled(f"over {MAX_TRIANGLES} triangles are needed{seen}: allow a larger tolerance_percent")
        low, _u, smooth = _solve(meshes, network, nodes, source, sink, True)
        high, potential, flows = _solve(meshes, network, nodes, source, sink, False)
        if high < low * (1 - 1e-6):
            raise Unsettled("the two solutions contradict each other")
        if high - low <= tolerance * (high + low) / 2:
            for mesh, flow in zip(meshes, flows, strict=True):
                mesh.flow = flow
            return Solution(min(low, high), high, size, potential, meshes)
        seen = f" (so far between {low * 1e3:.4g} and {high * 1e3:.4g} mOhm)"
        gaps = [((a - b) ** 2).sum(axis=1) * m.area / m.sheet.siemens for a, b, m in zip(smooth, flows, meshes, strict=True)]
        every = np.sort(np.concatenate(gaps))[::-1]
        limit = every[min(np.searchsorted(np.cumsum(every), _MARK * every.sum()), len(every) - 1)]
        for mesh, gap in zip(meshes, gaps, strict=True):
            if (gap >= limit).any():
                mesh.refine(np.flatnonzero(gap >= limit))
    raise Unsettled(f"the range did not close in {MAX_ROUNDS} rounds{seen}: allow a larger tolerance_percent")


def crowding(mesh: _Mesh, window_mm: float, centres: int = 3000) -> list[tuple[float, float, float]]:
    """(A/mm for 1 A, x, y), highest first: the current-weighted mean of the sheet current over the sheet's copper within a
    disc of diameter ``window_mm``. A point value would have no limit at an inner corner; copper without current does not
    water the mean down. The discs are centred on every point of a grid over the whole sheet (the highest of each half
    window is kept) and on the ``centres`` triangles with the highest current, for copper narrower than the grid."""
    size = np.hypot(*mesh.flow.T)

    def at(points: np.ndarray) -> np.ndarray:
        hit = mesh.delaunay.find_simplex(points)
        return np.where((hit >= 0) & mesh.inside[hit], size[mesh.row[hit]], 0.0)

    k = np.arange(-6, 7) / 6.5
    gx, gy = np.meshgrid(k, k, indexing="ij")
    round_ = np.hypot(gx, gy) <= 1
    top = np.argsort(size)[::-1][:centres]
    middles = mesh.pts[mesh.tri[top]].mean(axis=1)
    disc = np.column_stack([gx[round_], gy[round_]]) * window_mm / 2
    value = at((middles[:, None, :] + disc[None, :, :]).reshape(-1, 2)).reshape(len(top), -1)
    found = [(_weighted(value.sum(axis=1), (value ** 2).sum(axis=1)), middles)]
    found.extend(_grid_means(mesh, at, round_, window_mm / 13))
    mean = np.concatenate([m for m, _p in found])
    where = np.concatenate([p for _m, p in found]) + mesh.origin
    order = np.argsort(mean)[::-1]
    return [(float(mean[i]), float(where[i, 0]), float(where[i, 1])) for i in order]


def _weighted(total: np.ndarray, squares: np.ndarray) -> np.ndarray:
    return np.divide(squares, total, out=np.zeros(total.shape), where=total > 0)  # none flows: 0, not 0/0


def _grid_means(mesh: _Mesh, at: Any, round_: np.ndarray, pitch: float, strip: int = 520) -> list[tuple[np.ndarray, np.ndarray]]:
    """The disc mean at every grid point in the copper, strip by strip; of each block of 6 x 6 points only the highest."""
    reach, block = 6, 6
    nx, ny = (int(math.ceil(v / pitch)) + 1 for v in mesh.pts.max(axis=0))
    ys = np.arange(-reach, ny + reach) * pitch
    out = []
    strip -= strip % block
    for first in range(0, nx, strip):
        xs = np.arange(first - reach, min(first + strip, nx) + reach) * pitch
        gx, gy = np.meshgrid(xs, ys, indexing="ij")
        value = at(np.column_stack([gx.ravel(), gy.ravel()])).reshape(gx.shape)
        inner = value[reach:-reach, reach:-reach]
        total, squares = np.zeros(inner.shape), np.zeros(inner.shape)
        for i, j in np.argwhere(round_):
            part = value[i: i + inner.shape[0], j: j + inner.shape[1]]
            total += part
            squares += part * part
        mean = np.where(inner > 0, _weighted(total, squares), 0.0)
        grown = np.zeros([-(-n // block) * block for n in mean.shape])
        grown[: mean.shape[0], : mean.shape[1]] = mean
        blocks = grown.reshape(grown.shape[0] // block, block, -1, block).swapaxes(1, 2).reshape(-1, block * block)
        best = blocks.argmax(axis=1)
        high = blocks[np.arange(len(blocks)), best]
        keep = np.flatnonzero(high > 0)
        row, col = np.divmod(keep, grown.shape[1] // block)
        x = (first + row * block + best[keep] // block) * pitch
        y = (col * block + best[keep] % block) * pitch
        out.append((high[keep], np.column_stack([x, y])))
    return out
