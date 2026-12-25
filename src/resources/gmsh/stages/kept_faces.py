"""Which face of a shaped body is a face it had before (DP-8324).

OpenCASCADE makes every face anew that a fillet, a chamfer, a defeature or a
Boolean cuts back, so neither the number nor the box and the area say that it
is the same face. Gmsh hands out no history for the first three. The faces
are asked for instead: a face lies where it lay, so points taken on it before
the step are on it after the step. A rounding is tangent to its neighbours
along one line, which is why the points found must not lie on one line.
"""
from __future__ import annotations

#: Points for all the faces of a step together, and along one side of a face.
BUDGET, FEWEST, MOST = 60000, 8, 24


def sample(gmsh, faces) -> dict:
    """``{face: [((i, j), (x, y, z)), ...]}``, taken inside each face."""
    faces = sorted({int(tag) for tag in faces})
    if not faces:
        return {}
    side = max(FEWEST, min(MOST, int((BUDGET / len(faces)) ** 0.5)))
    out = {}
    for tag in faces:
        try:
            low, high = gmsh.model.getParametrizationBounds(2, tag)
            grid = [((i, j),
                     (low[0] + (i + 0.5) / side * (high[0] - low[0]),
                      low[1] + (j + 0.5) / side * (high[1] - low[1])))
                    for i in range(side) for j in range(side)]
            grid = [(at, uv) for at, uv in grid
                    if gmsh.model.isInside(2, tag, list(uv), True)]
            if not grid:
                continue
            places = gmsh.model.getValue(
                2, tag, [v for _at, uv in grid for v in uv])
        except Exception:                                # noqa: BLE001
            continue            # a face with no surface under it (discrete)
        out[tag] = [(at, tuple(float(v) for v in places[3 * k:3 * k + 3]))
                    for k, (at, _uv) in enumerate(grid)]
    return out


def claims(gmsh, before: dict, faces) -> dict:
    """``{face now: {face before: points of it found on it}}``."""
    out = {}
    if not before:
        return out
    low = [min(p[a] for rows in before.values() for _i, p in rows)
           for a in range(3)]
    high = [max(p[a] for rows in before.values() for _i, p in rows)
            for a in range(3)]
    near = 1e-9 + 1e-6 * max(b - a for a, b in zip(low, high))
    for tag in faces:
        box = gmsh.model.getBoundingBox(2, tag)
        for old, rows in before.items():
            rows = [(at, p) for at, p in rows if all(
                box[a] - near <= p[a] <= box[a + 3] + near
                for a in range(3))]
            if not rows:
                continue
            try:
                closest, uv = gmsh.model.getClosestPoint(
                    2, tag, [v for _at, p in rows for v in p])
            except Exception:                            # noqa: BLE001
                continue
            found = [at for k, (at, p) in enumerate(rows)
                     if max(abs(closest[3 * k + a] - p[a])
                            for a in range(3)) <= near
                     and gmsh.model.isInside(
                         2, tag, [uv[2 * k], uv[2 * k + 1]], True)]
            if not _on_a_line(found):
                out.setdefault(int(tag), {})[old] = len(found)
    return out


def _on_a_line(found) -> bool:
    if len(found) < 3:
        return True
    (a, b), (c, d) = found[0], found[-1]
    return all((i - a) * (d - b) == (j - b) * (c - a) for i, j in found)
