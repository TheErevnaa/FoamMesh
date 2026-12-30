"""Whether what is filed about a mesh still speaks of the mesh in the case.

DP-9493, DP-9496, DP-9537. A check, the element measure of a Gmsh run and an
acceptance are each filed about one mesh. Scale, Move, Rotate, the repairs,
Load mesh and Restore put another mesh in the case and leave the files, so
every report reads them through here.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

#: The files that say which cells there are; ``points`` says where.
_TOPOLOGY = ('faces', 'owner', 'neighbour')


def _run_of(case_path, gate) -> dict | None:
    """The record of the Gmsh run whose elements *gate* measured."""
    from foammesh.core.gmsh.manifest import run_documents
    from foammesh.core.quality.binding import RUN_REPORT_KEY

    wanted = str((gate or {}).get('report_fingerprint') or '').strip()
    if not wanted:
        return None
    return next((document for _root, document in run_documents(case_path)
                 if str(dict(document.get(RUN_REPORT_KEY) or {}).get(
                     'report_fingerprint') or '') == wanted), None)


def mesh_changed_since(case_path, gate) -> bool:
    """Whether the case holds another mesh than the one of *gate*'s run."""
    from foammesh.core.import_export.case_mesh import mesh_changed_after

    run = _run_of(case_path, gate)
    return run is not None and mesh_changed_after(case_path, run)


def _only_moved(case_path, run: dict) -> bool:
    """Whether the mesh is that of *run*, scaled evenly, moved or turned:
    none of these changes the shape of a cell."""
    from foammesh.core.gmsh.manifest import poly_mesh_file
    from foammesh.core.import_export.case_mesh import file_digest
    from foammesh.core.mesh import transform_record

    sums = dict(dict(dict(run.get('publication') or {}).get(
        'export') or {}).get('checksums') or {})
    mesh = Path(case_path) / 'constant' / 'polyMesh'
    try:
        if any(not sums.get(name)
               or (path := poly_mesh_file(mesh, name)) is None
               or file_digest(path) != str(sums[name]) for name in _TOPOLOGY):
            return False
    except OSError:
        return False
    matrix = transform_record.load(case_path)
    return (not transform_record.is_identity(matrix)
            and transform_record.is_even(matrix))


def gate_of_mesh(case_path, gate) -> dict | None:
    """*gate*, or ``None`` when its elements are not those of the mesh."""
    if not gate:
        return None
    run = _run_of(case_path, gate)
    if run is None:
        return dict(gate)
    from foammesh.core.import_export.case_mesh import mesh_changed_after

    if mesh_changed_after(case_path, run) and not _only_moved(case_path, run):
        return None
    return dict(gate)


def acceptances(case_path, gate, *reports) -> list:
    """The acceptances that were given to the mesh now in the case.

    One is bound to the report it answered: the element report of a Gmsh run,
    or the check (*reports*, as ``QualityReport`` or as its projection). It
    ends when another mesh is in the case, and is back with the mesh.
    """
    from foammesh.core.quality import waiver

    current = set()
    if gate and not mesh_changed_since(case_path, gate):
        current.add(str(gate.get('report_fingerprint') or '').strip())
    for report in reports:
        if isinstance(report, dict):
            if not report.get('stale'):
                current.add(str(report.get('report_fingerprint') or '').strip())
        elif report is not None and not report.stale:
            current.add(str(report.mesh_fingerprint or '').strip())
    current.discard('')
    return [item for item in waiver.load_all(case_path)
            if str(item.report_fingerprint or '').strip() in current]


def read_ahead(case_path) -> None:
    """Read the files the answers above compare, away from the window: the
    digests are kept until a file is written again."""
    import json

    from foammesh.core.gmsh.quality import REPORT_PATH

    try:
        gate = json.loads((Path(case_path) / REPORT_PATH).read_text(
            encoding='utf-8'))
        mesh_changed_since(case_path, gate)
    except (OSError, ValueError, AttributeError):
        pass
