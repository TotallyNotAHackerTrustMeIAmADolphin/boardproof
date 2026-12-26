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

What costs time is not done twice (issue 704). ``MeshStore`` keeps the first mesh of a piece of copper for the next path; it holds
geometry only, and a path puts its own nodes and conductance on a copy. ``_Mesh.condensed`` reduces a mesh to its contacts, so a
round of refinement solves only the sheets anew whose mesh changed. ``mesh_sheets`` gives the meshes without solving anything.
"""

from __future__ import annotations

import copy
import math
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

MAX_TRIANGLES = 600_000
MAX_ROUNDS = 25
_MAX_CONFORM = 60  # rounds of splitting outline pieces that are not yet triangle sides
_ON_MM = 1e-6  # an outline piece this close to a contact's shape lies on it
_FINEST_MM = 0.15  # spacing of the first inner points; refinement goes on from there
_MARK = 0.6  # share of the difference between the two solutions that one round splits
_SMALL = 50_000  # triangles of a net that is solved whole in well under a second
_MAX_CONDENSED = 800  # contacts on one sheet; above, their dense matrix costs more than solving the whole net at once
_KEPT_TRIANGLES = MAX_TRIANGLES  # in a MeshStore, so that it holds no more than one large net
_THREADS = 4
_SPLU = {"diag_pivot_thresh": 0.0, "options": {"SymmetricMode": True}}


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


def _each(work: Callable[[Any], Any], items: list) -> list:
    """``work`` on every item, on several threads (Qhull, shapely and SuperLU release the interpreter lock). No two items may
    change the same object."""
    if len(items) < 2:
        return [work(item) for item in items]
    with ThreadPoolExecutor(min(_THREADS, os.cpu_count() or 1, len(items))) as pool:
        return list(pool.map(work, items))


class _Mesh:
    """One polygon's triangles. ``segs`` are the outline pieces (point pairs), ``touch`` the contact each lies on (its place in
    ``sheet.contacts``) or -1, ``ties`` the network node of that contact or -1. Only ``sheet`` (its nodes, conductance and tag)
    and ``flow`` belong to one path; the rest is geometry, and ``MeshStore`` shares it."""

    def __init__(self, sheet: Sheet, build: bool = True) -> None:
        import shapely

        self.sheet = sheet
        self.refined = False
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
        self.touch = np.full(len(segs), -1, dtype=np.int64)
        ends = self.pts[self.segs] + self.origin
        mid = shapely.points(ends.mean(axis=1))
        one, two = shapely.points(ends[:, 0]), shapely.points(ends[:, 1])
        for number, contact in enumerate(sheet.contacts):
            shapely.prepare(contact.shape)
            on = np.ones(len(segs), dtype=bool)
            for p in (mid, one, two):
                on &= shapely.dwithin(contact.shape, p, _ON_MM)
            self.touch[on] = number
        if build:
            self.build()

    def build(self) -> None:
        self._seed()
        self.triangulate()

    def on(self, sheet: Sheet) -> _Mesh:
        """This mesh for another path: ``sheet`` has the same outline and contact shapes, in the same order. A refinement of the
        copy leaves this one as it is (every step makes new arrays)."""
        other = copy.copy(self)
        other.sheet = sheet
        return other

    def _node_of(self, touch: np.ndarray) -> np.ndarray:
        return np.array([*(c.node for c in self.sheet.contacts), -1], dtype=np.int64)[touch]  # -1 takes the last entry

    @property
    def ties(self) -> np.ndarray:
        return self._node_of(self.touch)

    def nodes(self) -> set[int]:
        return {int(t) for t in self.ties if t >= 0}

    def _seed(self, finest: float = _FINEST_MM) -> None:
        """Inner points on a quadtree: far apart in the middle of a wide sheet, close together near its outline."""
        import shapely

        poly = self.sheet.copper
        outline = shapely.STRtree(shapely.linestrings(self.pts[self.segs] + self.origin))
        size = max(self.pts.max(axis=0))
        x, y = np.array([size / 2]), np.array([size / 2])
        kept = []
        while len(x) and size > finest / 2:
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
        self.touch = np.concatenate([self.touch[keep], self.touch[which], self.touch[which]])

    def triangulate(self) -> None:
        """Delaunay, with outline pieces split until each is a triangle side; then only the triangles in the copper."""
        import shapely
        from scipy.spatial import Delaunay

        for _ in range(_MAX_CONFORM):
            mesh = Delaunay(self.pts)
            tri = mesh.simplices.astype(np.int64)
            n = len(self.pts)
            rim = np.zeros(n, dtype=bool)
            rim[self.segs] = True
            between = [(tri[:, i], tri[:, (i + 1) % 3]) for i in range(3)]  # only a side from outline point to outline point counts
            sides = np.concatenate([_keys(a[both], b[both], n) for a, b in between for both in (rim[a] & rim[b],)])
            missing = np.flatnonzero(~np.isin(_keys(*self.segs.T, n), sides))
            if not len(missing):
                break
            self._split(missing)
        else:
            raise Unsettled("the outline could not be meshed (it did not settle)")
        middle = self.pts[tri].mean(axis=1) + self.origin
        self.inside = shapely.contains_xy(self.sheet.copper, middle[:, 0], middle[:, 1])
        u, v = (self.pts[tri[:, i]] - self.pts[tri[:, 0]] for i in (1, 2))
        self.inside &= np.abs(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]) > 1e-12  # three points in a row: no triangle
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
        """Local unknowns of both element kinds, and which of them lie on a contact."""
        self._condensed: dict[bool, _Condensed] = {}  # of this mesh; a new mesh starts an empty one
        n = len(self.pts)
        self.point_touch = np.full(n, -1, dtype=np.int64)
        tied = self.touch >= 0
        for end in (0, 1):
            self.point_touch[self.segs[tied, end]] = self.touch[tied]
        # side i lies opposite corner i
        keys = np.stack([_keys(self.tri[:, (i + 1) % 3], self.tri[:, (i + 2) % 3], n) for i in range(3)], axis=1)
        self.side_keys, inverse = np.unique(keys, return_inverse=True)
        self.side = inverse.reshape(keys.shape)
        self.side_touch = np.full(len(self.side_keys), -1, dtype=np.int64)
        if not np.isin(_keys(*self.segs[tied].T, n), self.side_keys).all():  # searchsorted would put it on another side
            raise Unsettled("the mesh does not cover the copper")
        self.side_touch[np.searchsorted(self.side_keys, _keys(*self.segs[tied].T, n))] = self.touch[tied]

    def elements(self, continuous: bool, siemens: float = 1.0) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """(contact of each unknown or -1, unknowns of each triangle, gradient of each, their matrices)."""
        touch, dof = (self.point_touch, self.tri) if continuous else (self.side_touch, self.side)
        grad = self.grad if continuous else -2 * self.grad
        return touch, dof, grad, np.einsum("tid,tjd->tij", grad, grad) * (self.area * siemens)[:, None, None]

    def condensed(self, continuous: bool) -> _Condensed:
        if continuous not in self._condensed:
            self._condensed[continuous] = _Condensed(self, continuous)
        return self._condensed[continuous]

    def _encroached(self, added: np.ndarray) -> np.ndarray:
        """Outline segments whose diametral circle strictly contains a point of ``added`` (issue 742).

        Without splitting them, bisecting interior diagonals of a thin angled strip drives points arbitrarily close to an
        unsplit outer edge and creates needle triangles that wreck the stiffness matrix conditioning.
        """
        import shapely

        mask = np.zeros(len(self.segs), dtype=bool)
        if not len(added) or not len(self.segs):
            return mask
        a, b = self.pts[self.segs[:, 0]], self.pts[self.segs[:, 1]]
        mid = (a + b) / 2
        r = np.hypot(b[:, 0] - a[:, 0], b[:, 1] - a[:, 1]) / 2
        tree = shapely.STRtree(shapely.box(mid[:, 0] - r, mid[:, 1] - r, mid[:, 0] + r, mid[:, 1] + r))
        mi, si = tree.query(shapely.points(added), predicate="intersects")
        if len(mi):
            m, sa, sb = added[mi], a[si], b[si]
            dot = (m[:, 0] - sa[:, 0]) * (m[:, 0] - sb[:, 0]) + (m[:, 1] - sa[:, 1]) * (m[:, 1] - sb[:, 1])
            mask[si[dot < -1e-12 * (r[si] ** 2)]] = True
        return mask

    def refine(self, marked: np.ndarray) -> None:
        """Split the longest side of every marked triangle, plus any outline segment encroached by an added interior point."""
        self.refined = True
        n = len(self.pts)
        p = self.pts[self.tri[marked]]
        lengths = np.stack([np.hypot(*(p[:, (i + 1) % 3] - p[:, (i + 2) % 3]).T) for i in range(3)], axis=1)
        keys = np.unique(self.side_keys[self.side[marked, lengths.argmax(axis=1)]])
        seg_keys = _keys(*self.segs.T, n)
        on_outline = np.isin(keys, seg_keys)
        inner = keys[~on_outline]
        middle = (self.pts[inner // n] + self.pts[inner % n]) / 2
        split = np.isin(seg_keys, keys[on_outline]) | self._encroached(middle)
        if split.any():
            self._split(np.flatnonzero(split))
        if len(middle):
            self._add(middle)
        self.triangulate()


class _Condensed:
    """One mesh as a matrix between its contacts, for 1 siemens: its inner unknowns are eliminated exactly, so the net solved with
    it is the same system as the net solved whole. No node, conductance or current is in it."""

    def __init__(self, mesh: _Mesh, continuous: bool) -> None:
        from scipy.sparse import coo_matrix, diags
        from scipy.sparse.linalg import splu

        touch, dof, self.grad, local = mesh.elements(continuous)
        inner = touch < 0
        self.contacts = np.unique(touch[~inner])
        n, size = int(inner.sum()), int(inner.sum()) + len(self.contacts)
        place = np.where(inner, np.cumsum(inner) - 1, n + np.searchsorted(self.contacts, touch))
        self.dof = place[dof]
        matrix = coo_matrix((local.ravel(), (np.repeat(self.dof, 3, axis=1).ravel(), np.tile(self.dof, (1, 3)).ravel())),
                            shape=(size, size)).tocsc()
        self.rim = matrix[n:][:, n:].toarray()
        self.lu = None
        if not n:
            return
        self.inner, self.cross = matrix[:n][:, :n], matrix[:n][:, n:]
        self.lu = splu(self.inner, permc_spec="MMD_AT_PLUS_A", **_SPLU)
        # The same elimination with the contacts last leaves the wanted matrix in the last corner of L U. The contacts float,
        # so their diagonal is raised for it and lowered again.
        order = np.concatenate([np.argsort(self.lu.perm_c), np.arange(n, size)])
        raised = np.concatenate([np.zeros(n), matrix.diagonal()[n:]])
        whole = splu((matrix + diags(raised)).tocsc()[order][:, order], permc_spec="NATURAL", **_SPLU)
        same = np.arange(size)
        if np.array_equal(whole.perm_r, same) and np.array_equal(whole.perm_c, same):
            self.rim = (whole.L[n:][:, n:] @ whole.U[n:][:, n:]).toarray() - np.diag(raised[n:])
        else:  # it changed the order after all: one solution per contact, slower
            self.rim = self.rim - self.cross.T @ self.lu.solve(self.cross.toarray())
        self.rim = (self.rim + self.rim.T) / 2

    def potentials(self, at_contacts: np.ndarray) -> np.ndarray:
        """Every unknown of the mesh, from the potentials of ``contacts``."""
        if self.lu is None:
            return at_contacts
        right = -(self.cross @ at_contacts)
        x = self.lu.solve(right)
        x += self.lu.solve(right - self.inner @ x)
        return np.concatenate([x, at_contacts])


def _network_solution(parts: list[tuple[np.ndarray, np.ndarray]], network: list[tuple[int, int, float]], count: int, source: int,
                      sink: int) -> tuple[float, np.ndarray]:
    """(siemens, potentials with the source at 1 V and the sink at 0 V) of matrices given as (unknowns, one matrix per row of them)."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.sparse.linalg import splu

    rows = [np.repeat(dof, dof.shape[1], axis=1).ravel() for dof, _m in parts]
    cols = [np.tile(dof, (1, dof.shape[1])).ravel() for dof, _m in parts]
    vals = [m.ravel() for _d, m in parts]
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
        lu = splu(reduced, permc_spec="MMD_AT_PLUS_A", **_SPLU)
        right = -matrix[free][:, [source]].toarray().ravel()
        x = lu.solve(right)
        x += lu.solve(right - reduced @ x)
        u[free] = x
    siemens = float(u @ (matrix @ u))
    if not (math.isfinite(siemens) and siemens > 0):
        raise Unsettled("the equations have no usable solution")
    return siemens, u


def _worth_condensing(meshes: list[_Mesh], continuous: bool) -> bool:
    """Condensing costs about two solutions of a sheet and is then there for every later round, for a first mesh for every later
    path too. So it pays unless the net is small or most of the triangles are in sheets that were refined just now. Both ways solve
    the same system, but round differently in the last bits, which picks another one of places that are equally tight."""
    size = sum(len(m.tri) for m in meshes)
    again = sum(len(m.tri) for m in meshes if m.refined and continuous not in m._condensed)
    return size > _SMALL and again < size / 2 and all(len(m.sheet.contacts) <= _MAX_CONDENSED for m in meshes)


def _solve(meshes: list[_Mesh], network: list[tuple[int, int, float]], nodes: int, source: int, sink: int,
           continuous: bool) -> tuple[float, np.ndarray, list[np.ndarray]]:
    """(ohm, potential of each network node, A/mm per triangle and mesh), for 1 A."""
    count = nodes
    parts, own = [], []  # what the network sees of each mesh; how to get the mesh's own unknowns back
    if _worth_condensing(meshes, continuous):
        for mesh in meshes:
            small = mesh.condensed(continuous)
            at = mesh._node_of(small.contacts)
            parts.append((at[None, :], small.rim[None, :, :] * mesh.sheet.siemens))
            own.append((small.dof, small.grad, lambda u, small=small, at=at: small.potentials(u[at])))
    else:
        for mesh in meshes:
            touch, dof, grad, local = mesh.elements(continuous, mesh.sheet.siemens)
            place = np.where(touch >= 0, mesh._node_of(touch), count + np.cumsum(touch < 0) - 1)
            count += int((touch < 0).sum())
            parts.append((place[dof], local))
            own.append((dof, grad, lambda u, place=place: u[place]))
    siemens, u = _network_solution(parts, network, count, source, sink)
    flows = [-np.einsum("ti,tid->td", inside(u)[dof], grad) * (mesh.sheet.siemens / siemens)
             for mesh, (dof, grad, inside) in zip(meshes, own, strict=True)]
    # the loss of these very flows has to be the resistance: spots, losses and pictures are taken from them
    watts = sum(float(((flow ** 2).sum(axis=1) * m.area).sum()) / m.sheet.siemens for flow, m in zip(flows, meshes, strict=True))
    watts += sum((u[a] - u[b]) ** 2 / ohm for a, b, ohm in network) / siemens ** 2
    if not math.isclose(watts, 1 / siemens, rel_tol=1e-6):
        raise Unsettled("the equations have no usable solution (the currents do not fit the resistance)")
    return 1 / siemens, u[:nodes] / siemens, flows


class MeshStore:
    """First meshes for the next path of the same call. The key is the outline and every contact outline, byte for byte, so
    nothing that belongs to a path (nodes, conductance, layer, current) can get from one to the other."""

    def __init__(self) -> None:
        self._kept: dict[tuple, _Mesh] = {}
        self.taken = 0  # meshes that were not made again

    def meshes(self, sheets: list[Sheet]) -> list[_Mesh]:
        keys, own = [], []
        for sheet in sheets:
            contacts = _once(sheet.contacts)
            own.append(replace(sheet, contacts=contacts))
            keys.append((sheet.copper.wkb, *(c.shape.wkb for c in contacts)))
        missing = {k: s for k, s in zip(keys, own, strict=True) if k not in self._kept}
        self.taken += len(sheets) - len(missing)
        new = {key: _Mesh(sheet, build=False) for key, sheet in missing.items()}
        _each(_Mesh.build, sorted(new.values(), key=lambda m: -len(m.segs)))
        self._kept.update(new)
        out = [self._kept[key].on(sheet) for key, sheet in zip(keys, own, strict=True)]
        for key in keys:  # the newest last
            self._kept[key] = self._kept.pop(key)
        while len(self._kept) > 1 and sum(len(m.tri) for m in self._kept.values()) > _KEPT_TRIANGLES:
            del self._kept[next(iter(self._kept))]
        return out


def _once(contacts: list[Contact]) -> list[Contact]:
    """Without a contact that is there again later with the same outline and node (a drilled end pad is a terminal and a barrel):
    the later one decides the ties anyway, and the sheet is then the same for every path."""
    out: dict[bytes, Contact] = {}
    for contact in contacts:
        old = out.pop(contact.shape.wkb, None)
        if old is not None and old.node != contact.node:
            return contacts
        out[contact.shape.wkb] = contact
    return list(out.values())


def mesh_sheets(sheets: list[Sheet], store: MeshStore | None = None) -> list[_Mesh]:
    """The first mesh of every sheet, in order and unsolved: ``pts`` and ``origin`` (mm), ``tri``, ``area``, ``segs`` with ``ties``."""
    return (store or MeshStore()).meshes(sheets)


def solve(sheets: list[Sheet], network: list[tuple[int, int, float]], nodes: int, source: int, sink: int,
          tolerance: float, store: MeshStore | None = None) -> Solution:
    """The resistance between two network nodes; the range is at most ``tolerance`` of its middle."""
    meshes = [m for m in mesh_sheets(sheets, store) if len(m.nodes()) > 1]  # copper with one contact carries no current
    if not meshes and not network:
        raise Unsettled("no copper joins the two terminals along more than a point")
    seen = ""
    for _ in range(MAX_ROUNDS):
        size = sum(len(m.tri) for m in meshes)
        if size > MAX_TRIANGLES:
            raise Unsettled(f"over {MAX_TRIANGLES} triangles are needed{seen}: allow a larger tolerance_percent")
        (low, _u, smooth), (high, potential, flows) = _each(
            lambda continuous: _solve(meshes, network, nodes, source, sink, continuous), [True, False])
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
        marked = [(mesh, np.flatnonzero(gap >= limit)) for mesh, gap in zip(meshes, gaps, strict=True) if (gap >= limit).any()]
        _each(lambda job: job[0].refine(job[1]), marked)
    raise Unsettled(f"the range did not close in {MAX_ROUNDS} rounds{seen}: allow a larger tolerance_percent")


def _disc(window_mm: float) -> tuple[np.ndarray, np.ndarray]:
    """(which of 13 x 13 points lie in the disc, their offsets in mm)."""
    k = np.arange(-6, 7) / 6.5
    gx, gy = np.meshgrid(k, k, indexing="ij")
    round_ = np.hypot(gx, gy) <= 1
    return round_, np.column_stack([gx[round_], gy[round_]]) * window_mm / 2


def flow_at(mesh: _Mesh, points: np.ndarray) -> np.ndarray:
    """The sheet current (A/mm for 1 A) at points counted from ``mesh.origin``; 0 beside the mesh."""
    size = np.hypot(*mesh.flow.T)
    hit = mesh.delaunay.find_simplex(points)
    return np.where((hit >= 0) & mesh.inside[hit], size[mesh.row[hit]], 0.0)


def _at_hottest(mesh: _Mesh, window_mm: float, centres: int) -> tuple[np.ndarray, np.ndarray]:
    top = np.argsort(np.hypot(*mesh.flow.T))[::-1][:centres]
    middles = mesh.pts[mesh.tri[top]].mean(axis=1)
    disc = _disc(window_mm)[1]
    value = flow_at(mesh, (middles[:, None, :] + disc[None, :, :]).reshape(-1, 2)).reshape(len(top), -1)
    return _weighted(value.sum(axis=1), (value ** 2).sum(axis=1)), middles


def means_at_hottest(mesh: _Mesh, window_mm: float, centres: int) -> list[float]:
    """The means of ``crowding`` at the ``centres`` triangles with the highest current only."""
    return [float(v) for v in _at_hottest(mesh, window_mm, centres)[0]]


def crowding(mesh: _Mesh, window_mm: float, centres: int = 3000, least: float = 0.0) -> list[tuple[float, float, float]]:
    """(A/mm for 1 A, x, y), highest first: the current-weighted mean of the sheet current over the sheet's copper within a
    disc of diameter ``window_mm``. A point value would have no limit at an inner corner; copper without current does not
    water the mean down. The discs are centred on every point of a grid over the whole sheet (the highest of each half
    window is kept) and on the ``centres`` triangles with the highest current, for copper narrower than the grid. A place whose
    mean is under ``least`` may be missing: the grid is not laid where no current in reach is that high."""
    size = np.hypot(*mesh.flow.T)
    if size.max() < least:
        return []
    found = [_at_hottest(mesh, window_mm, centres)]
    found.extend(_grid_means(mesh, _disc(window_mm)[0], window_mm / 13, size >= least))
    mean = np.concatenate([m for m, _p in found])
    where = np.concatenate([p for _m, p in found]) + mesh.origin
    order = np.argsort(mean)[::-1]
    return [(float(mean[i]), float(where[i, 0]), float(where[i, 1])) for i in order]


def _weighted(total: np.ndarray, squares: np.ndarray) -> np.ndarray:
    return np.divide(squares, total, out=np.zeros(total.shape), where=total > 0)  # none flows: 0, not 0/0


def _grid_means(mesh: _Mesh, round_: np.ndarray, pitch: float, hot: np.ndarray,
                tile: int = 240) -> list[tuple[np.ndarray, np.ndarray]]:
    """The disc mean at every grid point in the copper, tile by tile; of each block of 6 x 6 points only the highest. A tile whose
    discs meet no ``hot`` triangle is left out: a weighted mean is never above the highest value in it."""
    reach, block = 6, 6
    nx, ny = (int(math.ceil(v / pitch)) + 1 for v in mesh.pts.max(axis=0))
    corners = mesh.pts[mesh.tri[hot]]
    start = np.floor((corners.min(axis=1) / pitch - reach - 1) / tile).astype(int)
    stop = np.floor((corners.max(axis=1) / pitch + reach + 1) / tile).astype(int)
    wanted = np.zeros((nx // tile + 3, ny // tile + 3), dtype=int)  # corners of boxes of tiles, then summed up; -1 is place 0
    for x, y, sign in ((start[:, 0], start[:, 1], 1), (stop[:, 0] + 1, start[:, 1], -1), (start[:, 0], stop[:, 1] + 1, -1),
                       (stop[:, 0] + 1, stop[:, 1] + 1, 1)):
        np.add.at(wanted, (np.clip(x + 1, 0, wanted.shape[0] - 1), np.clip(y + 1, 0, wanted.shape[1] - 1)), sign)
    wanted = wanted.cumsum(axis=0).cumsum(axis=1)
    out = []
    for across, down in np.argwhere(wanted[1:, 1:] > 0):
        first, second = int(across) * tile, int(down) * tile
        if first >= nx or second >= ny:
            continue
        xs = np.arange(first - reach, min(first + tile, nx) + reach) * pitch
        ys = np.arange(second - reach, min(second + tile, ny) + reach) * pitch
        gx, gy = np.meshgrid(xs, ys, indexing="ij")
        value = flow_at(mesh, np.column_stack([gx.ravel(), gy.ravel()])).reshape(gx.shape)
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
        y = (second + col * block + best[keep] % block) * pitch
        out.append((high[keep], np.column_stack([x, y])))
    return out
