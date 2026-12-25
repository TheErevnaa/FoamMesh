"""How wide the bodies to be meshed are, off what their import measured.

DP-8967. An automatic base cell followed the box round the bodies. MEASURED on
a bent pipe with a 20 mm bore: Coarse made 18 mm cells and a mesh of twice the
volume of the pipe, partly outside it. Four volumes over the area of a closed
body is its hydraulic diameter (the bore of a pipe, twice the gap of a plate),
and both are two sums over its triangles.
"""
from __future__ import annotations

import math
import os

#: The cells an automatic size puts across it.
CELLS_ACROSS = 4

#: The base-grid cells an automatic size asks for at most to get them across.
#: A gap of 0.1 mm over 1 m would come to billions by itself. No limit on a
#: mesh: a size that is typed is used as it is.
MOST_CELLS = 2_000_000

#: The file of a body larger than this is not read for whether a point is in
#: it: the window waits for the answer.
LARGE_BYTES = 8 << 20

#: ``{(file, size, time, points): whether it is round one of the points}``.
_HELD: dict = {}


def stored(entry) -> float | None:
    """The width of the body of *entry*; ``None`` when its surface does not
    close, or was measured by an older version or at another size."""
    for finding in (entry.get('diagnostics') or {}).get('findings') or ():
        found = (finding.get('details') or {}).get('enclosed')
        if found:
            break
    else:
        return None
    try:
        box = [float(value) for value in entry['bbox']]
        if not math.isclose(math.dist(box[0::2], box[1::2]),
                            float(found['diagonal']), rel_tol=1e-3):
            return None
        width = 4 * float(found['volume']) / float(found['area'])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return width if math.isfinite(width) and width > 0 else None


def _holds(entry, points) -> bool:
    """Is a point of *points* in the body? Its file is read once; of a large
    one the box round it is the answer."""
    box = [float(value) for value in entry['bbox']]
    points = tuple(point for point in points if all(
        low < value < high
        for low, value, high in zip(box[0::2], point, box[1::2])))
    if not points:
        return False
    state = os.stat(entry['artifact'])
    if state.st_size > LARGE_BYTES:
        return True
    key = (str(entry['artifact']), state.st_size, state.st_mtime_ns, points)
    if key not in _HELD:
        from foammesh.core.geometry import GeometryArtifactStore
        from foammesh.core.geometry.moves import encloses

        if len(_HELD) > 200:
            _HELD.clear()
        _HELD[key] = bool(encloses(
            [(GeometryArtifactStore._polydata(entry), None)], points).any())
    return _HELD[key]


def _count(box, size: float) -> int:
    return math.prod(max(1, math.ceil((high - low) / size - 1e-6))
                     for low, high in zip(box[0::2], box[1::2]))


def _affordable(box, fits: float, size: float) -> float:
    """*fits*, or the smallest cell up to *size* that divides *box* into no
    more than `MOST_CELLS`."""
    if _count(box, fits) <= MOST_CELLS:
        return fits
    if _count(box, size) > MOST_CELLS:
        return size
    for _step in range(60):
        middle = math.sqrt(fits * size)
        if _count(box, middle) > MOST_CELLS:
            fits = middle
        else:
            size = middle
    return size


def largest_cell(db, box, size: float, inside: bool) -> float | None:
    """The cell that fits the bodies meshed inside, where *size* is too large
    for them; ``None`` where it is not, or where that is not known. *box* is
    the background block it divides.

    The widest of the bodies that hold a region decides. A thin plate beside
    a large space would otherwise fill the space with its own cells; it is
    refined on its surfaces, and is named when it is too thin. Before a
    region has a point every body counts when the mesh is of the *inside* of
    the bodies: a run then puts the point into one.
    """
    folder = getattr(db, 'caseFolder', None)
    if folder is None:
        return None
    try:
        from foammesh.core.geometry import GeometryArtifactStore

        entries = GeometryArtifactStore(folder).entries()
        widths = [(stored(entry), entry) for entry in entries]
        if not any(width and width / CELLS_ACROSS < size
                   for width, _entry in widths):
            return None
        points = [tuple(float(value) for value in region.vector('point'))
                  for region in dict(db.getElements('region') or {}).values()]
        # A surface that does not close may be round the point too.
        if any(width is None for width, _entry in widths):
            return None
        held = max((width for width, entry in widths if (
            _holds(entry, points) if points else inside)), default=None)
    except Exception:                                       # noqa: BLE001
        return None                     # not measured: as if it had room
    if held is None or held / CELLS_ACROSS >= size:
        return None
    found = _affordable(box, held / CELLS_ACROSS, size)
    return found if found < size else None
