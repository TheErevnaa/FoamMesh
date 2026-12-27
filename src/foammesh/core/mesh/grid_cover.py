"""What a base grid of a person's own leaves out of the geometry (DP-9345).

MEASURED: two blocks that did not touch, written over one cube. The mesh ended
at the first block, half of the geometry had no cells, the inlet and the
outlet were gone, and the verdict was "Good. The mesh is ready to use."
"""
from __future__ import annotations

from dataclasses import replace

import numpy as np

from foammesh.core.quantities import names_text

#: The geometry leaves the grid when more than this share of its surface does.
SHARE = 0.005
#: How far outside a point still counts as on the grid, of the model's size.
ON_IT = 1e-4


def _groups(topology) -> list:
    """The blocks that hang together, as sets of their numbers from 0: by a
    face they share, or by a merge pair."""
    group = list(range(len(topology.blocks)))

    def join(numbers) -> None:
        held = {group[number] for number in numbers}
        for number, value in enumerate(group):
            if value in held:
                group[number] = min(held)

    owners = topology.face_owners()
    for holders in owners.values():
        join([number - 1 for number, _label in holders])
    of_patch = {patch.name: {
        number - 1 for face in patch.faces
        for number, _label in owners.get(frozenset(face), ())}
        for patch in topology.boundary}
    for first, second in topology.merge_pairs:
        both = of_patch.get(first, set()) | of_patch.get(second, set())
        if both:
            join(both)
    return [{number for number, value in enumerate(group) if value == one}
            for one in sorted(set(group))]


def _middles(surfaces):
    """The middles of the triangles of *surfaces*, and their areas."""
    from foammesh.core.geometry.moves import _corners

    middles, areas = [np.zeros((0, 3))], [np.zeros(0)]
    for surface in surfaces:
        if surface is None or not surface.GetNumberOfCells():
            continue
        triangles, points = _corners(surface)
        corners = np.asarray(points, float)[triangles]
        # Three places of each: a triangle may span the whole model.
        for weights in ((.8, .1, .1), (.1, .8, .1), (.1, .1, .8)):
            middles.append(np.einsum('i,nij->nj', weights, corners))
            areas.append(np.linalg.norm(np.cross(
                corners[:, 1] - corners[:, 0],
                corners[:, 2] - corners[:, 0]), axis=1))
    return np.vstack(middles), np.concatenate(areas)


def left_out(topology, box, surfaces, points, *, inside: bool) -> list:
    """What is said of the grid, as rows ``{'text', 'beside'}``.

    *box* is the `DomainBox` of the grid and *topology* its blocks, ``None``
    for a box. *points* are the region points. *inside*: the space that is
    meshed is one inside the geometry, so all of it is wanted; of a body in
    the flow a part may be cut off on purpose.
    """
    rows, box_of = [], box
    groups = _groups(topology) if topology is not None else []
    if len(groups) > 1 and len(box.blocks) == len(topology.blocks):
        parts = [replace(box, cuboid=False, blocks=tuple(
            box.blocks[number] for number in sorted(group)))
            for group in groups]
        used = [bool(part.mask(points).any()) if len(points) else False
                for part in parts]
        if any(used):
            box_of = replace(box, cuboid=False, blocks=tuple(
                corners for part, held in zip(parts, used) if held
                for corners in part.blocks))
        idle = [sorted(group) for group, held in zip(groups, used)
                if any(used) and not held]
        if idle:
            numbers = [f'{number + 1}' for group in idle for number in group]
            one = len(numbers) == 1
            rows.append({'beside': True, 'text': (
                f'{"Block" if one else "Blocks"} {names_text(numbers)} of the '
                f'base grid {"is" if one else "are"} not joined to the block '
                f'with the region point, so {"it stays" if one else "they stay"} '
                'without cells. Blocks are joined when they use the same '
                'four vertices, or by a merge pair.')})
    if topology is not None and topology.edges:
        return rows             # the sides of the blocks are curved
    middles, areas = _middles(surfaces)
    if not len(middles) or not areas.sum() > 0:
        return rows
    slack = ON_IT * float(np.linalg.norm(np.ptp(middles, axis=0)))
    # Taken towards the middle of the grid, a point on its side is on it.
    centre = np.mean(np.asarray(box.bounds, float).reshape(3, 2), axis=1)
    away = centre - middles
    middles = middles + np.clip(away, -slack, slack)
    out = ~box_of.mask(middles)
    if float(areas[out].sum()) > SHARE * float(areas.sum()):
        share = 100.0 * float(areas[out].sum()) / float(areas.sum())
        rows.append({'beside': bool(inside), 'text': (
            'Part of the geometry lies outside the base grid '
            f'({max(1, round(share))}% of its surface), so it is not in the '
            'mesh. Make the base grid larger than the geometry on Base grid.'
        )})
    return rows
