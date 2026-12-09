"""Plan 54 Addendum A (AA0a / AA3): import a ``.foammesh`` hand-off back.

A hand-off written by Export → FoamMesh file (``foammesh_export``) holds an
authored OpenFOAM mesh (or an SU2 mesh) and its manifest. It comes back into
a case as an exported OpenFOAM folder does through Import native mesh: the
hand-off is unpacked into a staging folder inside the case (every file
checked against the manifest's checksum by ``unpack_openfoam``), and that
folder's ``constant/polyMesh`` is imported by ``NativeMeshImportService``,
with its restore point. The staging folder is removed afterwards.

An SU2 hand-off is refused with the reason: FoamMesh has no SU2 to polyMesh
converter, so its mesh cannot become the case's mesh.

A ``.foammesh`` *project file* is not a hand-off; it is opened (File → Open),
not imported, and is refused here with that said.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from uuid import uuid4

from . import foammesh_export
from .foammesh_export import FoamMeshExportError


#: Inside the case: where a hand-off is unpacked before its mesh is taken.
STAGING_PREFIX = '.foammesh-handoff-'


def describe_handoff(path) -> dict:
    """What the hand-off at *path* holds, read from its manifest only:
    ``{target, route, manifest}``. Refusals are ``FoamMeshExportError``."""
    path = Path(path)
    from foammesh.core.case import project_file
    if project_file.is_project_file(path):
        raise FoamMeshExportError(
            'project_file',
            f'{path.name} is a FoamMesh project file, not a mesh hand-off. '
            f'Open it with File → Open.')
    document = foammesh_export.read_manifest(path)
    return {'target': document.get('target'),
            'route': document.get('route'), 'manifest': document}


def import_handoff(path, case_path, *, service=None) -> tuple[dict, object]:
    """Import the mesh of the hand-off *path* into the case *case_path*.

    Returns ``(manifest, NativeMeshImportResult)``. Nothing in the case
    changes when the hand-off is refused (not a hand-off, an SU2 mesh, a
    file whose mesh is not what its manifest says).
    """
    path = Path(path)
    case_path = Path(case_path)
    described = describe_handoff(path)
    if described['target'] != 'openfoam':
        raise FoamMeshExportError(
            'not_an_openfoam_mesh',
            f'{path.name} holds an SU2 mesh. FoamMesh has no converter from '
            f'SU2 to an OpenFOAM mesh, so it cannot become this case\'s '
            f'mesh; open the .su2 in SU2 or SU2Flow.')
    if service is None:
        from .native_mesh import NativeMeshImportService
        service = NativeMeshImportService()
    staging = case_path / f'{STAGING_PREFIX}{uuid4().hex}'
    staging.mkdir(parents=True)
    try:
        manifest = foammesh_export.unpack_openfoam(path, staging)
        result = service.import_from_case(staging, case_path)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return manifest, result


__all__ = ['STAGING_PREFIX', 'describe_handoff', 'import_handoff']
