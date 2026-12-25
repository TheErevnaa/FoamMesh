"""Cells that fold when the mesh gets curved sides (DP-8555).

Raising the order puts the nodes between the corners on the CAD and leaves the
sides inside the volume straight. A flat cell at a wall bulging towards it is
then inside out. MEASURED (Gmsh 4.15.2, a box with a hole on quadrangles, order
2): 5 to 14 pyramids and up to 7 tetrahedra of 17,000 to 45,000 cells.

Gmsh's own ways out are none: its elastic smoother knows no pyramids, its fast
curving changed nothing, and its optimiser mended all in most meshes and ended
the process (signal 6) in one it could not. So the bend of the wall is handed
on to the nodes round such a cell, less with every ring. Where that does not
do, the sides of the cell are made straight, and that is said.
"""
from __future__ import annotations

import numpy as np

#: ``minSICN`` below which a bent cell is seen to.
LEAST = .01
#: Order -> how many rings round a cell are moved, one after the other. None
#: above: MEASURED for order 4: a minute, and no cell was better.
RINGS = {2: (2, 3, 5), 3: (2,)}
SWEEPS = 150
#: Of the size of a cell: nodes nearer to the straight side are on it.
STRAIGHT = 1e-9

STRAIGHTENED = (
    'the order of the cells was raised, and {cells} beside a curved surface '
    'would have been inside out or nearly so. Nodes of the surface put on '
    'the straight line between their neighbours: {nodes}. Smaller cells there follow the '
    'shape better')
LEFT = ('cells that are inside out at this element order: {left}. Smaller '
        'cells beside curved surfaces, or element order 1, help')
UNSEEN = ('nobody looked for cells that are inside out: Gmsh takes minutes '
          'to measure hexahedra and pyramids of order {order}. Element order '
          '4 or lower is checked')


class _Cells:
    """The volume cells of one element type."""

    def __init__(self, gmsh, kind, names):
        mesh = gmsh.model.mesh
        _name, _dim, _order, count, local, corners = \
            mesh.getElementProperties(kind)
        tags, nodes = mesh.getElementsByType(kind)
        self.tags = np.asarray(tags)
        self.nodes = np.searchsorted(names, np.asarray(
            nodes, dtype=np.int64)).reshape(-1, count)
        self.corners = corners
        self.shape = np.asarray(mesh.getBasisFunctions(
            kind, local, 'Lagrange1')[1], dtype=float).reshape(count, corners)

    def straight(self, points, which=slice(None)):
        """Where the nodes were, were all sides straight."""
        return np.einsum('nc,ecx->enx', self.shape,
                         points[self.nodes[which, :self.corners]])


def _bad(gmsh, tags, least=LEAST):
    # MEASURED: minDetJac names no pyramid minSJ does not, and takes 3.5 s for
    # the 2,600 minSJ measures in .02.
    good = np.ones(len(tags), dtype=bool)
    for name, least in (('minSICN', least), ('minSJ', 0)):
        good &= np.asarray(gmsh.model.mesh.getElementQualities(
            tags, name)) > least
    return ~good


class _Mesh:
    def __init__(self, gmsh, kinds):
        self.gmsh, mesh = gmsh, gmsh.model.mesh
        nodes, places, _p = mesh.getNodes(-1, -1, returnParametricCoord=False)
        nodes = np.asarray(nodes, dtype=np.int64)
        order = np.argsort(nodes)
        self.names = nodes[order]
        self.points = np.asarray(places, dtype=float).reshape(-1, 3)[order]
        self.groups = [_Cells(gmsh, kind, self.names) for kind in kinds]
        self.first = np.cumsum([0, *(len(one.tags) for one in self.groups)])
        self.free = np.zeros(len(self.names), dtype=bool)
        for dim, tag in gmsh.model.getEntities(3):
            self.free[np.searchsorted(self.names, np.asarray(mesh.getNodes(
                dim, tag, returnParametricCoord=False)[0],
                dtype=np.int64))] = True

    def each(self, cells):
        """``(group, its cells of the numbered ones)``."""
        for at, group in enumerate(self.groups):
            low, high = self.first[at:at + 2]
            own = cells[(cells >= low) & (cells < high)] - low
            if len(own):
                yield at, group, own

    def look(self, cells, least=LEAST):
        """Which of the numbered cells are folded."""
        found = [self.first[at] + own[_bad(self.gmsh, group.tags[own], least)]
                 for at, group, own in self.each(np.sort(cells))]
        return np.concatenate(found) if found else np.zeros(0, dtype=int)

    def bent(self):
        found = []
        for at, group in enumerate(self.groups):
            places = self.points[group.nodes]
            off = np.linalg.norm(places - group.straight(self.points), axis=2)
            size = np.ptp(places, axis=1).max(axis=1)
            found.append(self.first[at] + np.flatnonzero(
                off.max(axis=1) > STRAIGHT * size))
        return np.concatenate(found)

    def round(self, cells, rings):
        """The numbered cells and as many rings of their neighbours."""
        for _ring in range(rings):
            near = np.zeros(len(self.names), dtype=bool)
            for _at, group, own in self.each(cells):
                near[group.nodes[own]] = True
            cells = self.at(near)
        return cells

    def at(self, near):
        """The numbered cells that have one of the marked nodes."""
        return np.concatenate([self.first[at] + np.flatnonzero(
            near[group.nodes].any(axis=1))
            for at, group in enumerate(self.groups)])

    def put(self, nodes):
        for node in nodes.tolist():
            self.gmsh.model.mesh.setNode(
                int(self.names[node]), self.points[node].tolist(), [])

    def apart(self, cells):
        """A number for each node of the cells: the same for those that hang
        together."""
        part = np.full(len(self.names), len(self.names))
        rows = [group.nodes[own] for _at, group, own in self.each(cells)]
        for row in rows:
            part[row] = row
        while True:
            before = part.copy()
            for row in rows:
                np.minimum.at(part, row, part[row].min(axis=1)[:, None])
            if (part == before).all():
                return part

    def hand_on(self, bad, rings):
        """The bend of the walls round the *bad* cells, handed on to the nodes
        near them; what makes no part better is taken back. The cells that
        are folded then."""
        cells = self.round(bad, rings)
        part = self.apart(cells)
        inside = np.zeros(self.first[-1], dtype=bool)
        inside[cells] = True
        moving = self.free.copy()
        for at, group in enumerate(self.groups):
            moving[group.nodes[~inside[self.first[at]:self.first[at + 1]]]] \
                = False
        near = np.zeros(len(self.names), dtype=bool)
        base, left, right, weight = self.points.copy(), [], [], []
        for _at, group, own in self.each(cells):
            nodes, straight = group.nodes[own], group.straight(
                self.points, own)
            near[nodes] = True
            base[nodes] = straight
            one, two = np.triu_indices(nodes.shape[1], 1)
            far = ((straight[:, one] - straight[:, two]) ** 2).sum(axis=2)
            left.append(nodes[:, one].ravel())
            right.append(nodes[:, two].ravel())
            weight.append(1 / np.maximum(far, 1e-300).ravel())
        moving &= near
        if not moving.any():
            return bad
        used = np.flatnonzero(near)
        place = np.zeros(len(self.names), dtype=int)
        place[used] = np.arange(len(used))
        a, b, w = (np.concatenate(one) for one in (left, right, weight))
        a, b = np.concatenate([place[a], place[b]]), np.concatenate(
            [place[b], place[a]])
        w = np.concatenate([w, w])
        total = np.bincount(a, w, len(used))[:, None]
        bend = (self.points - base)[used]
        free = moving[used]
        for _sweep in range(SWEEPS):
            new = np.stack([np.bincount(a, w * bend[b, axis], len(used))
                            for axis in range(3)], axis=1) / total
            bend[free] = new[free]
        moved, old = np.flatnonzero(moving), self.points.copy()
        self.points[moved] = (base[used] + bend)[free]
        self.put(moved)
        now = self.look(cells)

        def count(which):
            found = np.zeros(len(self.names) + 1, dtype=int)
            for _at, group, own in self.each(which):
                np.add.at(found, part[group.nodes[own, 0]], 1)
            return found
        worse = (count(now) >= count(bad))[part[moved]]
        self.points[moved[worse]] = old[moved[worse]]
        self.put(moved[worse])
        return self.look(cells) if worse.any() else now

    def pairs(self):
        """The nodes of periodic curves and surfaces: ``(own, other, how the
        other gets there)``."""
        model, found = self.gmsh.model, []
        for dim in (1, 2):
            for _dim, tag in model.getEntities(dim):
                if model.mesh.getPeriodic(dim, [tag])[0] == tag:
                    continue
                _master, own, other, affine = model.mesh.getPeriodicNodes(
                    dim, tag, True)
                if len(own) and len(affine) == 16:
                    found.append((
                        *(np.searchsorted(self.names, np.asarray(
                            one, dtype=np.int64)) for one in (own, other)),
                        np.asarray(affine, dtype=float).reshape(4, 4)))
        return found

    def straighten(self, bad):
        """The sides of the *bad* cells straight, and of those that fold with
        it. ``(cells left, nodes of the surface that were moved)``."""
        pairs = self.pairs() if len(bad) else ()
        moved = np.zeros(len(self.names), dtype=bool)
        for _round in range(30):
            if not len(bad):
                break
            before = self.points.copy()
            for _at, group, own in self.each(bad):
                self.points[group.nodes[own, group.corners:]] = \
                    group.straight(self.points, own)[:, group.corners:]
            for own, other, how in pairs:       # both sides stay one shape
                for one, two, way in ((other, own, how),
                                      (own, other, np.linalg.inv(how))):
                    new = (self.points[one] != before[one]).any(axis=1) \
                        & ~(self.points[two] != before[two]).any(axis=1)
                    self.points[two[new]] = \
                        self.points[one[new]] @ way[:3, :3].T + way[:3, 3]
            now = np.flatnonzero((self.points != before).any(axis=1))
            if not len(now):
                break
            self.put(now)
            moved[now] = True
            near = np.zeros(len(self.names), dtype=bool)
            near[now] = True
            bad = self.look(self.at(near))
        # One that is thin on straight sides too is not inside out.
        return self.look(bad, 0), int((moved & ~self.free).sum())


def unfold(gmsh) -> str:
    """After the order was raised: no cell is folded by it, or what is left
    is said. The words for the person, empty where the shape was kept."""
    gmsh = getattr(gmsh, '_t', gmsh)            # no line of the script
    mesh = gmsh.model.mesh
    from .orders import SLOW_JACOBIAN, TRIHEDRON, unmeasured
    kinds = [int(kind) for kind in mesh.getElementTypes(3)
             if int(kind) != TRIHEDRON]         # flat by itself (DP-8584)
    if not kinds:
        return ''
    if unmeasured(kinds):
        return ''                               # said where it is measured
    order = max(int(mesh.getElementProperties(kind)[2]) for kind in kinds)
    if order < 2:
        return ''
    if SLOW_JACOBIAN.intersection(kinds):
        said = UNSEEN.format(order=order)
        return said[:1].upper() + said[1:]
    whole = _Mesh(gmsh, kinds)
    bad = whole.look(whole.bent())
    if not len(bad):
        return ''
    count, nodes = len(bad), 0
    for rings in RINGS.get(order, ()):
        bad = whole.hand_on(bad, rings)
        if not len(bad):
            break
    cells = len(bad)
    if cells:
        bad, nodes = whole.straighten(bad)
    gmsh.logger.write(
        f'cells folded by the order: {count}; still folded: {len(bad)}; '
        f'nodes of the surface put on straight sides: {nodes}', 'info')
    said = []
    if nodes:
        said.append(STRAIGHTENED.format(
            cells='1 cell' if cells == 1 else f'{cells} cells', nodes=nodes))
    if len(bad):
        said.append(LEFT.format(left=len(bad)))
    said = '. '.join(said)
    return said[:1].upper() + said[1:]
