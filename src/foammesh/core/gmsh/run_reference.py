"""DP-8559. The CAD a run's mesh is measured against when the model was built
here (Build solid).

No file of the person's holds that shape, and the Gmsh session that does is
gone once the case is closed. So the run writes it beside its mesh
(``reference.brep``, before the layers take the model apart), in metres, and
the surface deviation reads it from there. No Qt in here.
"""
from __future__ import annotations

from pathlib import Path

NAME = 'reference.brep'

NOT_KEPT = (
    'There is no CAD surface to measure this mesh against. The model was made '
    'with Build solid, and its surface is kept with each new mesh: mesh again '
    'to colour deviation here.')
CHANGED = (
    'The mesh was changed or replaced after the Gmsh run that made it, so the '
    'model of that run may not be its surface, and the deviation was not '
    'measured. Mesh again to measure it.')
NOT_MADE = ('The surface of the model could not be made, so the deviation was '
            'not measured.')

#: The fine surface made last, and the file it is of.
_made: tuple = (None, None)

#: Runs in the Gmsh runtime, with the function the session uses.
_WORKER = r'''
import json, os, sys
job = json.load(open(sys.argv[1], encoding='utf-8'))
sys.path.insert(0, job['home'])
import gmsh, session_v1
gmsh.initialize([], readConfigFiles=False, run=False)
gmsh.option.setNumber('General.Terminal', 0)
out = {'error': None}
try:
    session = object.__new__(session_v1.Session)
    session.raw = gmsh
    made = session._fine_surface(job['brep'], job['per_circle'])
    if made is None:
        raise ValueError('the CAD has no surface')
    session_v1.np.savez(os.path.join(job['out'], 'surface.npz'),
                        points=made[0], corners=made[1])
except Exception as error:
    out['error'] = '%s: %s' % (type(error).__name__, error)
gmsh.finalize()
print('RESULT ' + json.dumps(out), flush=True)
'''


class ReferenceRefused(Exception):
    """The mesh cannot be measured against its run's model; the sentence."""


def beside(mesh) -> Path | None:
    """The CAD kept beside the run's mesh file *mesh*, or ``None``."""
    if mesh is None:
        return None
    path = Path(mesh).with_name(NAME)
    return path if path.is_file() else None


def of_case(case_path) -> Path | None:
    """The CAD kept with the newest kept Gmsh run of the case, or ``None``.

    Asked after every change of the scene: no mesh file is read. Whether the
    case still holds that run's mesh, :func:`surface_of_case` finds out."""
    from .manifest import accepted_artifact

    if case_path is None or not any(
            (Path(case_path) / 'foammesh' / 'runs').glob(f'*/{NAME}')):
        return None
    row = accepted_artifact(case_path, 'msh')
    return beside(row['path']) if row else None


def surface_of_case(case_path, path):
    """The fine surface of the CAD *path* that :func:`of_case` gave. Refused
    where the case holds another mesh than that run's; one that was only
    moved or scaled is still its own."""
    from foammesh.core.case.model import WorkflowMode, load_case_metadata
    from foammesh.core.import_export.case_mesh import changed_run
    from foammesh.core.mesh import transform_record

    if changed_run(case_path) is not None:
        try:
            imported = (load_case_metadata(case_path).workflow
                        is WorkflowMode.MESH_EXTERNAL)
        except Exception:                                    # noqa: BLE001
            imported = False
        if imported or transform_record.is_identity(
                transform_record.load(case_path)):
            raise ReferenceRefused(CHANGED)
    return surface(path)


def surface(path, *, per_circle=120., profile=None):
    """The CAD file *path* as fine triangles (vtkPolyData), made once for a
    file. It takes seconds: not for the window's thread."""
    global _made
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    from foammesh.support import temp_folders

    from .element_quality import QualityFileError, _profile, run_worker
    from .session import session_script_path

    path = Path(path).resolve()
    stat = path.stat()
    key = str(path), stat.st_size, stat.st_mtime_ns, per_circle
    known, made = _made
    if known == key:
        return made
    folder = temp_folders.make('deviation')
    try:
        profile = _profile(profile)
        report = run_worker(_WORKER, {
            'home': profile.translate_host_path(session_script_path().parent),
            'brep': profile.translate_host_path(path),
            'out': profile.translate_host_path(folder),
            'per_circle': per_circle}, folder, profile=profile)
        if report.get('error'):
            raise QualityFileError(report['error'])
        with np.load(Path(folder) / 'surface.npz') as table:
            points = np.array(table['points'], dtype=float)
            corners = np.array(table['corners'], dtype=np.int64)
    finally:
        temp_folders.remove(folder)
    places, cells = vtkPoints(), vtkCellArray()
    places.SetData(numpy_to_vtk(points.reshape(-1, 3), deep=1))
    cells.SetData(numpy_to_vtkIdTypeArray(
        np.arange(0, len(corners) + 1, 3, dtype=np.int64), deep=1),
        numpy_to_vtkIdTypeArray(corners, deep=1))
    made = vtkPolyData()
    made.SetPoints(places)
    made.SetPolys(cells)
    _made = key, made
    return made
