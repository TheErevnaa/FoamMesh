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

Builds up to 1.1.13 wrote the hand-off as a file of its own. Since DP-7036 it
lives in the project file only, so this reads those older files: opened, one
becomes a new case; Load mesh brings its mesh into the open case.

A ``.foammesh`` *project file* is not a hand-off; it is opened (File → Open),
not imported, and is refused here with that said.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from uuid import uuid4

from foammesh.core.quantities import names_text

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
    places = [region.get('meshPath') for region
              in document.get('regions') or () if region.get('meshPath')]
    if places and 'constant/polyMesh' not in places:
        # DP-8896. Else the folder it is unpacked into was named, which is
        # gone by then.
        names = [str(region.get('name')) for region in document['regions']]
        raise FoamMeshExportError(
            'mesh_of_regions',
            f'{path.name} holds a mesh for each of its regions '
            f'({names_text(names)}), and FoamMesh imports the mesh of one '
            f'region only. Load the folder {places[0].rpartition("/")[0]} of '
            f'the OpenFOAM case the file was made from.')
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
        result = service.import_from_case(
            staging, case_path, source_file=str(path))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return manifest, result


def case_from_handoff(path) -> Path:
    """DP-7036. The folder of a new untitled case, written and closed, that
    holds the mesh of the mesh-only file *path*, on the mesher that made it.
    The file is left as it is. When its mesh cannot be read nothing is left
    behind."""
    from foammesh.core.case import (
        create_scratch_dir, discard_scratch_case, route as routes)
    from foammesh.core.facade import FoamMeshFacade
    route = describe_handoff(path)['route']
    made = routes.resolve(route if route in routes.MESHERS else None,
                          'openfoam')
    folder = create_scratch_dir(Path(path).stem)
    facade = FoamMeshFacade()
    session = None
    try:
        # The layout the window makes and opens: its state in ``foammesh/``.
        (folder / 'foammesh').mkdir()
        session = facade.create_case(folder, engine_id=made.engine_id,
                                     target_solver=made.target_solver)
        import_handoff(path, session.case_path)
        facade.close_case(session.case_id)
        session = None
    except BaseException:
        if session is not None:
            facade.close_case(session.case_id, save=False)
        discard_scratch_case(folder)
        raise
    return folder


__all__ = ['STAGING_PREFIX', 'case_from_handoff', 'describe_handoff', 'import_handoff']
