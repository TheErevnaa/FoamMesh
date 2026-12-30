"""Which patch a cell is at: the one it touches, or the nearest within two
cells of it.

The list of worst cells names it, so the surface that needs a smaller size is
known without going to every cell.
"""
from __future__ import annotations

import numpy as np

#: How many cells away from a patch a cell still counts as being at it.
REACH = 2
#: Patches every cell of a flat or an axisymmetric mesh lies on.
_ON_EVERY_CELL = ('empty', 'wedge')


def patches_of_mesh(mesh) -> tuple[list[str], np.ndarray]:
    """``(names, ids)``: per cell the number of its patch in *names*, or -1.

    A cell on two patches is at the wall of them, else at the first.
    """
    patches = sorted(
        (item for item in mesh.patches
         if item.n_faces and item.patch_type not in _ON_EVERY_CELL),
        key=lambda item: item.patch_type != 'wall')
    none = len(patches)
    ids = np.full(mesh.cell_count, none, dtype=np.int32)
    for number, item in enumerate(patches):
        np.minimum.at(
            ids, mesh.owner[item.start_face:item.start_face + item.n_faces],
            np.int32(number))
    other = mesh.neighbour
    own = mesh.owner[:other.size]
    for _ring in range(REACH):
        # Only a cell with no patch yet takes the one of the cell beside it.
        near = np.full(ids.size, none, dtype=np.int32)
        np.minimum.at(near, own, ids[other])
        np.minimum.at(near, other, ids[own])
        ids = np.where(ids == none, near, ids)
    return [item.name for item in patches], np.where(ids == none, -1, ids)


def patches_of_nodes(offsets, nodes, patch_nodes, node_count: int
                     ) -> np.ndarray:
    """The same for cells given by their nodes: ``nodes[offsets[i]:
    offsets[i + 1]]`` are those of cell *i*, *patch_nodes* those of each
    patch. A cell with three nodes on a patch touches it."""
    offsets = np.asarray(offsets, dtype=np.int64)
    nodes = np.asarray(nodes, dtype=np.int64)
    cells, none = offsets.size - 1, len(patch_nodes)
    ids = np.full(max(cells, 0), none, dtype=np.int32)
    if cells <= 0 or not none:
        return np.full(max(cells, 0), -1, dtype=np.int32)
    cell_of = np.repeat(np.arange(cells), np.diff(offsets))
    on_any = np.zeros(node_count, dtype=bool)
    for held in patch_nodes:
        on_any[held] = True
    entries = np.flatnonzero(on_any[nodes])
    near_cells, near_nodes = cell_of[entries], nodes[entries]
    for number, held in enumerate(patch_nodes):
        mine = np.zeros(node_count, dtype=bool)
        mine[held] = True
        touching = np.bincount(near_cells[mine[near_nodes]],
                               minlength=cells) >= 3
        ids[touching & (ids == none)] = number
    for _ring in range(REACH):
        at_node = np.full(node_count, none, dtype=np.int32)
        np.minimum.at(at_node, nodes, ids[cell_of])
        near = np.full(cells, none, dtype=np.int32)
        np.minimum.at(near, cell_of, at_node[nodes])
        ids = np.where(ids == none, near, ids)
    return np.where(ids == none, -1, ids)


def name_of(names, ids, cell) -> str:
    """The patch of one cell, '' where it is at none."""
    number = int(ids[cell])
    return names[number] if number >= 0 else ''


def cells_at(names, ids, patch: str) -> np.ndarray:
    """The cells at *patch*, ascending; none for a patch the mesh has not."""
    if patch not in names:
        return np.zeros(0, dtype=np.int64)
    return np.flatnonzero(np.asarray(ids) == names.index(patch))
