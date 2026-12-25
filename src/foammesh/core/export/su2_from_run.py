"""The SU2 file of a Gmsh mesh whose cells were merged for OpenFOAM.

DP-7355. Publishing a Gmsh mesh as ``constant/polyMesh`` merges the cells
with fewer than three inner faces into a neighbour (DP-6131), which makes
polyhedra, and SU2 has no such cell. Every Gmsh box meshed for OpenFOAM was
refused for that. The merge changes the written polyMesh only: the mesh of
the run has the same points, boundary faces and volume with every cell whole,
so the SU2 file is written from that one, the way the polyMesh was made from
it.

It is written only while it *is* the mesh of the case. The caller compares
the files with what the run recorded; here the two meshes themselves are
held against each other.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from foammesh.core.export.source_mesh import cell_volumes
from foammesh.core.export.su2_export import (
    Su2ExportError, Su2ExportReport, _marker_name, _su2_geometry,
    read_su2_faces, validate_against, write_su2)
from foammesh.core.mesh.connectivity import signed_cell_volumes
from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMeshReadError, read_poly_mesh)
from foammesh.core.quantities import agreeing, count_text, names_text

#: The share of the size of the mesh a coordinate may have lost: OpenFOAM's
#: own ASCII conversion of the case writes six digits.
_ROUNDED = 1e-5


def write_su2_from_run(case: str | Path, msh: str | Path,
                       destination: str | Path) -> Su2ExportReport:
    """Write the mesh of the run in *msh* (in metres) as SU2.

    Refused when it is not the mesh ``constant/polyMesh`` of *case* holds,
    apart from the merged cells. The file is read back and checked.
    """
    from foammesh.core.gmsh.publish import (
        PublishError, build_canonical, read_msh)

    try:
        mesh, _report = build_canonical(read_msh(msh))
    except (PublishError, OSError) as error:
        raise Su2ExportError(
            f'the mesh of the run could not be read: {error}') from error
    problems = _not_the_case(case, mesh)
    if problems:
        raise Su2ExportError('the mesh of the run is not the one in the '
                             'case: ' + '; '.join(problems))
    report = write_su2(mesh, destination)
    problems = _not_the_run(report, mesh)
    if problems:
        Path(destination).unlink(missing_ok=True)
        raise Su2ExportError('SU2 validation failed: ' + '; '.join(problems))
    return report


def _not_the_case(case, mesh) -> list[str]:
    """Why *mesh* is not the polyMesh of *case* before cells were merged.

    A merge keeps every point and combines boundary triangles of one patch,
    so the points, the nodes and the area of each patch and the volume of the
    whole stay as they were. A divided cell adds a point after the others.
    """
    try:
        held = read_poly_mesh(case)
    except (PolyMeshReadError, OSError) as error:
        return [f'the mesh in the case could not be read: {error}']
    points, count = mesh.points, len(mesh.points)
    if len(held.points) < count:
        return [f'the case has {len(held.points)} points and the run {count}']
    size = float(np.ptp(points, axis=0).max())
    loss = _ROUNDED * max(size, float(np.abs(points).max()))
    if (np.abs(held.points[:count] - points) > loss).any():
        return ['their points are in other places']

    faces: dict = {}
    for block in mesh.boundary_blocks:
        for patch_id in np.unique(block.patch_ids):
            faces.setdefault(_marker_name(mesh, patch_id), []).append(
                block.connectivity[block.patch_ids == patch_id])
    patches = {patch.name.replace(' ', '_'): patch
               for patch in held.patches if patch.n_faces}
    if set(patches) != set(faces):
        other = sorted(set(patches) ^ set(faces))
        return [f'{agreeing(len(other), "the boundary", "the boundaries")} '
                f'{names_text(other)} {agreeing(len(other), "is", "are")} in '
                'one of them only']
    areas, volume = _boundary(held)
    for name, patch in sorted(patches.items()):
        ids = held.patch_face_ids(patch)
        nodes = np.unique(held.face_vertices[
            held.face_offsets[patch.start_face]:
            held.face_offsets[patch.end_face]])
        if not np.array_equal(nodes, np.unique(np.concatenate(
                [rows.ravel() for rows in faces[name]]))):
            return [f'the boundary {name} has other points']
        mine = sum(_areas(points, rows).sum() for rows in faces[name])
        theirs = areas[ids - held.internal_face_count].sum()
        if abs(theirs - mine) > 10 * loss * size + 1e-4 * mine:
            return [f'the boundary {name} has another area']
    if abs(volume - sum(float(signed_cell_volumes(points, block).sum())
                        for block in mesh.cell_blocks)
           ) > 10 * loss * size * size:
        return ['they do not have the same volume']
    return []


def _areas(points, rows) -> np.ndarray:
    corners = points[rows]
    return 0.5 * np.linalg.norm(np.cross(
        corners, np.roll(corners, -1, axis=1)).sum(axis=1), axis=1)


def _boundary(held) -> tuple[np.ndarray, float]:
    """The area of each boundary face of the polyMesh, and the volume they
    close in."""
    offsets = held.face_offsets[held.internal_face_count:]
    sizes, starts = np.diff(offsets), offsets[:-1] - offsets[0]
    nodes = (held.points[held.face_vertices[offsets[0]:]]
             - held.points.mean(axis=0))
    following = np.arange(1, len(nodes) + 1)
    following[starts + sizes - 1] = starts
    vectors = 0.5 * np.add.reduceat(
        np.cross(nodes, nodes[following]), starts, axis=0)
    centres = np.add.reduceat(nodes, starts, axis=0) / sizes[:, None]
    return (np.linalg.norm(vectors, axis=1),
            float(np.einsum('ij,ij->', centres, vectors)) / 3.0)


def _not_the_run(report: Su2ExportReport, mesh) -> list[str]:
    """Why the written file is not *mesh*, read back from the disk."""
    path = report.destination
    ok, problems = validate_against(
        path, points=mesh.point_count, cells=mesh.cell_count,
        boundary_faces=mesh.boundary_face_count)
    if not ok:
        return list(problems)
    points, _types = _su2_geometry(path)
    if not np.array_equal(points, mesh.points):
        return ['its points are not where the mesh has them']
    cells, _markers = read_su2_faces(path)
    volumes = np.concatenate([cell_volumes(points, kind, rows)
                              for kind, rows in cells.items()])
    empty = int((volumes <= 0.0).sum())
    if empty:
        return [f'{count_text(empty, "cell")} '
                f'{agreeing(empty, "has", "have")} no volume or '
                f'{agreeing(empty, "is", "are")} inside out']
    total = sum(float(signed_cell_volumes(mesh.points, block).sum())
                for block in mesh.cell_blocks)
    if abs(float(volumes.sum()) - total) > 1e-9 * total:
        return ['its cells do not have the volume of the mesh']
    return []


__all__ = ('write_su2_from_run',)
