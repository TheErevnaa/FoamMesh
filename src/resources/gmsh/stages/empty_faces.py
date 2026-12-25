"""DP-8345. Faces that Packing of parallelograms leaves nearly empty.

MEASURED (bare Gmsh 4.15.2, a 0.1 m box, 3 mm at one face growing to 100 mm,
largest size 15 mm, Gmsh's own size options): that face got 116 triangles, no
more than its edges make, for the 2,112 of Frontal-Delaunay, and Gmsh said
nothing. The same box at 7.5 mm, or ten times as large, was filled. So the
guiding field, which holds the size at every place, is asked at the largest
triangles of each face, and a face with too few of them is meshed again with
Frontal-Delaunay, on the sizes of the same field. The quasi-structured
quadrangles were never seen to do it; there it is only said.
"""
from __future__ import annotations

import numpy as np

from . import stretched_faces

PACKING, FRONTAL = 9, 6
#: The largest triangles of a face that are looked at.
LOOKED = 40
#: MEASURED: a triangle of a filled face takes the place of up to 5 of the
#: size asked for there, of an empty one of hundreds.
LARGE = 8.
#: A face is empty when it lacks this share of the triangles it has.
SHARE = .1
FEWEST = 10

#: The middles of the 16 equal parts of a triangle.
_PARTS = np.array(
    [(i + 1 / 3, j + 1 / 3, 10 / 3 - i - j)
     for i in range(4) for j in range(4 - i)]
    + [(i + 2 / 3, j + 2 / 3, 8 / 3 - i - j)
       for i in range(3) for j in range(3 - i)]) / 4

#: Model -> {surface: the algorithm it had (0: that of the model)}.
_FILLED: dict = {}
#: Model -> {surface: the algorithm a person or a control gave it}. Gmsh has
#: no call that reads one back.
_OWN: dict = {}
#: Model -> :func:`told`.
_TOLD: dict = {}


def own(gmsh, tags, value) -> None:
    """The surfaces *tags* were given an algorithm of their own."""
    model = str(gmsh.model.getCurrent())
    for tag in tags:
        _OWN.setdefault(model, {})[int(tag)] = int(value)
        _FILLED.get(model, {}).pop(int(tag), None)


def given(gmsh) -> dict:
    """``{surface: algorithm}`` of those with one of their own."""
    return dict(_OWN.get(str(gmsh.model.getCurrent()), {})) if _OWN else {}


def tell(gmsh, text) -> None:
    """Have :func:`told` say *text* too, until the next pass."""
    model = str(gmsh.model.getCurrent())
    before = _TOLD.get(model) or ''
    if text not in before:
        _TOLD[model] = '; '.join(filter(None, (before, text)))


def forget() -> None:
    _FILLED.clear()
    _OWN.clear()
    _TOLD.clear()
    stretched_faces.forget()


def give_back(gmsh) -> None:
    """The surfaces are made afresh: each with the algorithm it had."""
    if not _FILLED:
        return
    filled = _FILLED.pop(str(gmsh.model.getCurrent()), {})
    there = {int(tag) for _dim, tag in gmsh.model.getEntities(2)} \
        if filled else ()
    for tag, before in filled.items():
        if tag in there:
            gmsh.model.mesh.setAlgorithm(2, tag, before)


def lacking(gmsh, view) -> list:
    """The surfaces with far fewer triangles than *view* asks for."""
    found = []
    for _dim, tag in gmsh.model.getEntities(2):
        corners, count = _triangles(gmsh, tag)
        if not count:
            continue
        sides = np.linalg.norm(corners - corners[:, [1, 2, 0]], axis=2)
        areas = np.linalg.norm(np.cross(
            corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]),
            axis=1) / 2
        missing = 0.
        for at in np.argsort(-areas)[:LOOKED]:
            # A triangle across a curved face is off the field's own.
            sizes = [_size(gmsh, view, place, float(sides[at].max()))
                     for place in _PARTS @ corners[at]]
            sizes = [size for size in sizes if size > 0]
            if not sizes:
                continue
            wanted = areas[at] * np.mean(np.square(sizes, dtype=float)
                                         ** -1.) / (3 ** .5 / 4)
            if wanted <= 2.:
                continue
            missing += (wanted - 1) * (wanted > LARGE)
        if missing > max(FEWEST, SHARE * count):
            found.append(int(tag))
    return found


def _size(gmsh, view, place, near) -> float:
    values, _away = gmsh.view.probe(view, *place, -1, -1, False, near)
    return float(np.linalg.norm(values[:3])) if len(values) else 0.


def _triangles(gmsh, tag) -> tuple:
    """The corners of the triangles, two for a quadrangle, and their count."""
    mesh = gmsh.model.mesh
    kinds, _tags, held = mesh.getElements(2, tag)
    cells = [np.zeros((0, 3), dtype=np.int64)]
    for kind, nodes in zip(kinds, held):
        corners = {2: 3, 3: 4}.get(int(kind))
        if corners is None:
            continue
        rows = np.asarray(nodes, dtype=np.int64).reshape(-1, corners)
        cells += [rows] if corners == 3 else [
            rows[:, [0, 1, 2]], rows[:, [0, 2, 3]]]
    cells = np.concatenate(cells)
    if not len(cells):
        return np.zeros((0, 3, 3)), 0
    nodes, places, _ = mesh.getNodes(2, tag, True, False)
    nodes = np.asarray(nodes, dtype=np.int64)
    order = np.argsort(nodes)
    places = np.asarray(places, dtype=float).reshape(-1, 3)[order]
    return places[np.searchsorted(nodes[order], cells)], len(cells)


def fill(gmsh, views, again) -> None:
    """Look at the surfaces just made and make them once more where one is
    empty; *again* empties the mesh and makes the surfaces."""
    raw = getattr(gmsh, '_t', gmsh)          # only reads: no line of a script
    if not views or int(raw.option.getNumber('Mesh.Algorithm')) != PACKING:
        return
    model = str(raw.model.getCurrent())
    filled = _FILLED.setdefault(model, {})
    own = _OWN.get(model, {})
    for _try in range(3):                    # another face can be left then
        empty = [tag for tag in lacking(raw, views[0]) if tag not in filled
                 and own.get(tag, PACKING) == PACKING]
        if not empty:
            return
        for tag in empty:
            gmsh.model.mesh.setAlgorithm(2, tag, FRONTAL)
            filled[tag] = own.get(tag, 0)
        again()


def told(gmsh) -> str | None:
    """What a person has to know of the surfaces of the last pass."""
    return '; '.join(filter(None, (
        _TOLD and _TOLD.get(str(gmsh.model.getCurrent())),
        stretched_faces.told(gmsh)))) or None


def note(gmsh, views) -> None:
    """Keep that, after a pass."""
    text = _words(gmsh, views) if views else None
    if text:
        _TOLD[str(gmsh.model.getCurrent())] = text
    elif _TOLD:
        _TOLD.pop(str(gmsh.model.getCurrent()), None)


def _words(gmsh, views) -> str | None:
    from .threads import GUIDED
    raw = getattr(gmsh, '_t', gmsh)
    model = str(raw.model.getCurrent())
    chosen = GUIDED.get(int(raw.option.getNumber('Mesh.Algorithm') or 0))
    filled = sorted(_FILLED.get(model, {}))
    left = lacking(raw, views[0])
    told = []
    if filled:
        told.append(f'{chosen} left {_names(raw, filled)} nearly empty, so '
                    'Frontal-Delaunay meshed it' if len(filled) == 1 else
                    f'{chosen} left {_names(raw, filled)} nearly empty, so '
                    'Frontal-Delaunay meshed them')
    if left:
        told.append(f'{_names(raw, left)} got far fewer cells from '
                    f'{chosen or "Gmsh"} than the size asks for: choose '
                    'another surface algorithm')
    return '; '.join(told) or None


def _names(gmsh, tags) -> str:
    model, words = gmsh.model, []
    for tag in tags[:5]:
        names = [name for name in (
            model.getPhysicalName(2, group) for group in
            model.getPhysicalGroupsForEntity(2, tag)) if name]
        words.append(' '.join([str(tag), *(f'"{name}"' for name in names)]))
    more = f' and {len(tags) - 5} more' if len(tags) > 5 else ''
    return f'surface{"s" * (len(tags) > 1)} {", ".join(words)}{more}'
