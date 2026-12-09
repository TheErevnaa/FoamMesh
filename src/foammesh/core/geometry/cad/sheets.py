"""DP-6678. The faces of no solid of a CAD model, written apart from its solids.

A CAD model can hold, beside its solids, faces that bound none: a sheet
inside a region (a fan disk, a porous sheet, a baffle). Gmsh's CAD importer
keeps only the entities of the highest dimension of a file, so in a file that
holds a solid such a face is never read -- MEASURED live on a duct with two
sheets: "imported 1 volume, 6 surfaces ... fan, screen are prepared patch
names that no surface in this model carries". A sheet in a file of its own is
read, and the Gmsh route embeds it in the volume that holds it.

:func:`set_apart` writes the two files. It loads OCCT, so it runs in a
worker (``cad.sheets_apart``); :func:`sheets_apart` is the window's side.
"""
from __future__ import annotations

import shutil
from pathlib import Path

REST_FILE = 'solids.brep'
SHEETS_FILE = 'sheets.brep'


def set_apart(source, output_dir) -> dict:
    """Write *source*'s solids and its faces of no solid as two BREP files.

    Returns ``{'faces': n, 'rest': {...}, 'sheets': {...}}``; each part is
    ``{'path', 'faces'}``, ``faces`` being the 1-based ``TopExp::MapShapes``
    index in *source* of each of its faces, in the part's own face order.
    ``rest`` and ``sheets`` are ``None`` when the model has no solid or no
    face outside one: there is nothing to set apart, and nothing is written.
    """
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer, topexp
    from OCC.Core.TopoDS import TopoDS_Compound
    from OCC.Core.TopTools import TopTools_IndexedMapOfShape

    from foammesh.core.geometry.store import GeometryArtifactStore

    from .cad_importer import read_shape

    shape = read_shape(str(source))
    every = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_FACE, every)
    owned = TopTools_IndexedMapOfShape()
    solids = []
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        solid = explorer.Current()
        solids.append(solid)
        topexp.MapShapes(solid, TopAbs_FACE, owned)
        explorer.Next()
    count = int(every.Size())
    free = [index for index in range(1, count + 1)
            if not owned.Contains(every.FindKey(index))]
    if not solids or not free:
        return {'faces': count, 'rest': None, 'sheets': None}

    def compound(shapes):
        builder, made = BRep_Builder(), TopoDS_Compound()
        builder.MakeCompound(made)
        for item in shapes:
            builder.Add(made, item)
        return made

    def face_indices(part):
        faces = TopTools_IndexedMapOfShape()
        topexp.MapShapes(part, TopAbs_FACE, faces)
        return [int(every.FindIndex(faces.FindKey(index)))
                for index in range(1, int(faces.Size()) + 1)]

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    result = {'faces': count}
    for key, name, part in (
            ('rest', REST_FILE, compound(solids)),
            ('sheets', SHEETS_FILE,
             compound(every.FindKey(index) for index in free))):
        path = output / name
        GeometryArtifactStore._write_brep(part, path)
        result[key] = {'path': str(path), 'faces': face_indices(part)}
    return result


def sheets_apart(source, destination) -> dict:
    """:func:`set_apart` from the window: OCCT runs in a worker (CR7).

    The two files are copied into *destination* before the worker's own
    folder goes. A file OCCT cannot read raises what it raised there (a
    ``ValueError``); a worker that could not run raises ``RuntimeError``.
    """
    from . import worker_client

    destination = Path(destination)
    if worker_client.in_worker():
        return set_apart(source, destination)
    try:
        with worker_client.call('cad.sheets_apart', {'source': str(source)},
                                label='CAD sheets', source=source) as answer:
            result = {'faces': int(answer.get('faces') or 0)}
            for key in ('rest', 'sheets'):
                part = answer.get(key)
                if not part:
                    result[key] = None
                    continue
                destination.mkdir(parents=True, exist_ok=True)
                kept = destination / Path(str(part['path'])).name
                shutil.copy2(part['path'], kept)
                result[key] = {'path': str(kept),
                               'faces': [int(item) for item in part['faces']]}
            return result
    except worker_client.CadWorkerError as error:
        raise RuntimeError(str(error)) from error
