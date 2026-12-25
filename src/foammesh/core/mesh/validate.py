"""Canonical mesh topology and geometry validation."""
from __future__ import annotations

from dataclasses import dataclass
import numpy as np

from .connectivity import (
    boundary_keys, build_face_topology, flat_volume_limits,
    signed_cell_volumes, unique_rows,
)
from .model import CanonicalMesh


@dataclass(frozen=True)
class MeshIssue:
    code: str
    severity: str
    count: int
    message: str
    entity_ids: tuple[int, ...] = ()

    def to_dict(self):
        return {
            'code': self.code, 'severity': self.severity, 'count': self.count,
            'message': self.message, 'entity_ids': list(self.entity_ids),
        }


@dataclass(frozen=True)
class MeshValidationReport:
    valid: bool
    point_count: int
    cell_count: int
    boundary_face_count: int
    minimum_signed_volume: float | None
    issues: tuple[MeshIssue, ...]

    def to_dict(self):
        return {
            'schema_version': 1, 'valid': self.valid,
            'point_count': self.point_count, 'cell_count': self.cell_count,
            'boundary_face_count': self.boundary_face_count,
            'minimum_signed_volume': self.minimum_signed_volume,
            'issues': [issue.to_dict() for issue in self.issues],
        }


def validate_mesh(mesh: CanonicalMesh, *,
                  volume_tolerance: float | None = None,
                  require_complete_boundary: bool = True) -> MeshValidationReport:
    """``volume_tolerance`` is a volume in m3; without one each cell is judged
    by its own size (DP-7681)."""
    issues = []
    all_connectivity = [block.connectivity for block in mesh.cell_blocks]
    all_connectivity.extend(block.connectivity for block in mesh.boundary_blocks)
    for index, connectivity in enumerate(all_connectivity):
        invalid = np.logical_or(connectivity < 0, connectivity >= mesh.point_count)
        if invalid.any():
            issues.append(MeshIssue(
                'node_index_out_of_range', 'error', int(invalid.sum()),
                f'connectivity block {index} references invalid point indices'))
    if any(issue.code == 'node_index_out_of_range' for issue in issues):
        return _report(mesh, issues, None)

    # Plan 50 IP14: a mark per point, rather than a sort of every corner of
    # every cell; the indices were checked in range just above.
    referenced = np.zeros(mesh.point_count, dtype=bool)
    for value in all_connectivity:
        referenced[value.ravel()] = True
    unreferenced = np.flatnonzero(~referenced)
    if unreferenced.size:
        issues.append(MeshIssue(
            'unreferenced_nodes', 'error', int(unreferenced.size),
            'points are not referenced by any cell or boundary face',
            tuple(map(int, unreferenced[:100]))))
    duplicate_count, intentional_duplicates = _duplicate_point_counts(mesh)
    if duplicate_count:
        issues.append(MeshIssue(
            'duplicate_nodes', 'error', duplicate_count,
            'exact duplicate point coordinates are present'))
    if intentional_duplicates:
        issues.append(MeshIssue(
            'intentional_non_conformal_nodes', 'info',
            intentional_duplicates,
            'coincident coordinates retain separate point identities on '
            'declared non-conformal interface patches'))

    volumes = [signed_cell_volumes(mesh.points, block) for block in mesh.cell_blocks]
    all_volumes = np.concatenate(volumes)
    flat = (flat_volume_limits(mesh.points, mesh.cell_blocks, all_volumes)
            if volume_tolerance is None else volume_tolerance)
    zero = np.flatnonzero(np.abs(all_volumes) <= flat)
    negative = np.flatnonzero(all_volumes < -flat)
    if zero.size:
        issues.append(MeshIssue('zero_volume_cells', 'error', int(zero.size),
                                'cells are flat, with no volume for the '
                                'length of their sides, the first near '
                                + _where(mesh, int(zero[0])),
                                tuple(map(int, zero[:100]))))
    if negative.size:
        issues.append(MeshIssue('negative_volume_cells', 'error', int(negative.size),
                                'cells are inside out, the first near '
                                + _where(mesh, int(negative[0])),
                                tuple(map(int, negative[:100]))))

    topology = build_face_topology(mesh)
    if topology.non_manifold_keys.size:
        issues.append(MeshIssue(
            'non_manifold_faces', 'error', topology.non_manifold_keys.shape[0],
            'volume faces are owned by more than two cells'))
    supplied = boundary_keys(mesh)
    if supplied.size:
        supplied_unique, supplied_counts = unique_rows(supplied, return_counts=True)
    else:
        supplied_unique = np.empty((0, 4), np.int64)
        supplied_counts = np.empty(0, np.int64)
    duplicates = int(np.count_nonzero(supplied_counts > 1))
    if duplicates:
        issues.append(MeshIssue('duplicate_boundary_faces', 'error', duplicates,
                                'boundary faces have more than one patch owner'))
    expected = topology.boundary_keys
    missing = _row_difference(expected, supplied_unique)
    extra = _row_difference(supplied_unique, expected)
    if require_complete_boundary and missing:
        issues.append(MeshIssue('missing_boundary_faces', 'error', missing,
                                'external volume faces have no boundary patch'))
    if extra:
        issues.append(MeshIssue('interior_or_unknown_boundary_faces', 'error', extra,
                                'supplied boundary faces are not external volume faces'))
    return _report(mesh, issues, float(all_volumes.min()) if all_volumes.size else None)


def _where(mesh, cell: int) -> str:
    """The middle of one cell, for a sentence."""
    from foammesh.core.quantities import format_group

    for block in mesh.cell_blocks:
        if cell < len(block.connectivity):
            middle = mesh.points[block.connectivity[cell]].mean(axis=0)
            return f'({format_group(middle, ", ")})'
        cell -= len(block.connectivity)
    return 'an unknown place'


def _duplicate_point_counts(mesh):
    """Return invalid and intentional duplicate-coordinate counts.

    Duplicate coordinates are normally an error. They are valid only when
    every point in that coordinate group belongs to a boundary patch whose
    immutable metadata declares the pair ``non_conformal``. This narrow
    exception preserves separate topology without weakening validation for
    accidental MED duplicates elsewhere.
    """
    points = mesh.points
    if not len(points):
        return 0, 0
    _unique, inverse, counts = np.unique(
        points, axis=0, return_inverse=True, return_counts=True)
    duplicate_groups = np.flatnonzero(counts > 1)
    if not len(duplicate_groups):
        return 0, 0
    protected = np.zeros(len(points), dtype=bool)
    for block in mesh.boundary_blocks:
        patch_ids = getattr(block, 'patch_ids', None)
        if patch_ids is None:
            continue
        for patch_id in np.unique(patch_ids):
            metadata = mesh.patches.get(int(patch_id), {})
            # Plan 49 SR5. The two sides of a cracked blocking baffle hold
            # the same coordinates by construction, as a non-conformal pair's
            # copies do.
            if metadata.get('interface', {}).get('coupling') not in (
                    'non_conformal', 'baffle'):
                continue
            rows = block.connectivity[patch_ids == patch_id]
            protected[rows.ravel()] = True
    # Plan 50 IP14: a group is intentional when none of its points is
    # unprotected -- counted for every group at once, rather than a scan of
    # all the points for each group.
    inverse = np.asarray(inverse).reshape(-1)
    unprotected = np.bincount(inverse[~protected], minlength=len(counts))
    surplus = counts[duplicate_groups] - 1
    intentional = int(surplus[unprotected[duplicate_groups] == 0].sum())
    invalid = int(surplus[unprotected[duplicate_groups] > 0].sum())
    return invalid, intentional


def _row_difference(left, right):
    if not len(left):
        return 0
    if not len(right):
        return len(left)
    joined = np.concatenate((left, right))
    _, inverse, counts = unique_rows(joined, return_inverse=True, return_counts=True)
    return int(np.count_nonzero(counts[inverse[:len(left)]] == 1))


def _report(mesh, issues, minimum):
    return MeshValidationReport(
        not any(issue.severity == 'error' for issue in issues),
        mesh.point_count, mesh.cell_count, mesh.boundary_face_count,
        minimum, tuple(issues))
