"""The surfaces and volumes the tree shows for one entry of the geometry store.

No widget is needed for them, so the process that imports a large file
(``core.geometry.large_import``) makes them with the same code.
"""
from __future__ import annotations

import re

from .stl_utility import StlSurface

#: What a surface carries beside its triangles.
_STATED = ('fName', 'sName', 'sIndex', 'geometryId', 'patchUuid',
           'regionUuid', 'volumeName')


def _volumesFromBodies(entry, pieces):
    """One volume per CAD body, from the records the import already wrote.

    DP-419. `identifyVolumes` composes a volume out of surfaces that close,
    and for a store-written artifact every patch is its own solid, so a
    multi-body STEP gives it ten open faces and it hands all ten back loose.
    MEASURED on `coaxial_ducts`: ten surface rows, every one `volume: None`,
    against the two volume rows the same model's STL gets. So the Gmsh branch
    has no volume to type a CellZone on and no name to give a cell zone, and
    published `Part_1_solid_1_11ff99c5` where snappy published
    `coaxial_ducts_core` -- two stores, and only one of them reachable from
    the tree.

    Nothing has to be inferred to fix that. The CAD kernel already said which
    faces bound which body and the store wrote it down, one region record per
    body, and this reads it. Only where it reads cleanly: two or more bodies,
    every face claimed by exactly one of them, and every body claiming at
    least one face. Anything else is left to `identifyVolumes`, which is what
    happens for every single-body import and every STL.
    """
    records = [item for item in (entry.get('regions') or ())
               if isinstance(item, dict) and item.get('region_uuid')]
    if len(records) < 2:
        return None
    owner = {}
    for record in records:
        for value in record.get('boundary_patch_uuids') or ():
            token = str(value or '').strip()
            if not token or token in owner:
                # A face two bodies both claim is a shared boundary the tree
                # cannot show under one parent. Leave it alone rather than
                # pick one.
                return None
            owner[token] = record
    grouped = {}
    for piece in pieces:
        record = owner.get(str(getattr(piece, 'patchUuid', '') or ''))
        if record is None:
            return None
        grouped.setdefault(record['region_uuid'], []).append(piece)
    if len(grouped) != len(records):
        return None

    volumes = []
    for record in records:
        members = grouped[record['region_uuid']]
        name = str(record.get('name') or '').strip()
        for piece in members:
            piece.regionUuid = str(record['region_uuid'])
            if name:
                piece.volumeName = name
        volumes.append(members)
    return volumes


def _composeEntry(importer, entry, stem):
    """Read one store entry back as the volumes and surfaces the tree shows.

    Returns ``(volumes, surfaces)`` the way ``StlImporter.identifyVolumes``
    does. Filter work on plain polydata, safe on a worker thread (DP-2709).
    """
    from pathlib import Path

    from foammesh.core.geometry import large_import

    ready = large_import.take(entry)
    if ready is not None:
        # DP-7973. A large file was read back in the process that stored it.
        return _unpacked(*ready)
    names, uuids = _patchIdentities(entry)
    pieces = importer.loadNamedSolids(
        Path(entry['artifact']), names, fileName=stem,
        volumeName=entry.get('name') or stem,
        geometryId=entry.get('geometry_id'), uuids=uuids)
    if len(pieces) == 1 and not entry.get('patches'):
        # DP-7430. The file's one surface is the entry's, whatever its solid
        # is called: the loader shows `outer wall` as `outer_wall`.
        pieces[0].patchUuid = pieces[0].patchUuid or entry.get('patch_uuid')
    # DP-419. The bodies the import recorded, where it recorded more than one;
    # otherwise the composition that has always run.
    bodies = _volumesFromBodies(entry, pieces)
    if bodies is None:
        return importer.identifyVolumes()
    return bodies, []


def _patchIdentities(entry) -> tuple[dict, dict]:
    """``(solid -> patch name, solid -> patch uuid)`` for one import.

    DP-7990. Both by the solid in the stored file, of which no two have one
    name. By the name shown, the faces of two parts that were called the same
    all got the ids of the second part. Only a record that names no solid is
    found by its name.

    DP-636. A multi-solid or CAD import lists its boundaries under
    ``patches``; a single-solid STL does not -- its one boundary is the entry
    itself, with the uuid and the written solid name on the entry. Reading
    only ``patches`` left that surface's tree row without a ``patchUuid``, so
    a rename in the edit dialog could not find the manifest row (the tree
    called it ``pipe_surface``, the manifest ``pipe``) and renamed the tree
    alone: MEASURED on the 15 September guided walk, which renamed pipe.stl's
    surface ``pipe_wall1`` and exported the snappy boundary as ``pipe``.
    """
    from foammesh.core.geometry.patches.manifest import rows as listed

    rows = list(entry.get('patches') or ())
    names, uuids = _solidIdentities(listed([entry]) if rows else ())
    if not rows and entry.get('patch_uuid'):
        reference = entry.get('source_ref') or {}
        written = reference.get('original_name')
        shown = entry.get('patch_name') or reference.get('shown_name')
        for name in {written, entry.get('name'), shown} - {None, ''}:
            read = re.sub(r'\W+', '_', str(name), flags=re.ASCII)
            uuids[read] = uuids[str(name)] = entry['patch_uuid']
            if shown:
                # DP-7416. The row has the name the mesh patch has.
                names[read] = names[str(name)] = shown
    return names, uuids


def _solidIdentities(rows) -> tuple[dict, dict]:
    """The same two maps, off the rows ``geometry.patches.list`` gives."""
    names, uuids = {}, {}
    for row in rows:
        solids = [str(ref['original_name'])
                  for ref in row.get('source_refs') or ()
                  if ref.get('original_name')]
        for solid in solids or [str(row.get('name') or '')]:
            if row.get('name'):
                names[solid] = row['name']
            if row.get('patch_uuid'):
                uuids[solid] = row['patch_uuid']
    return names, uuids


def packed(volumes, surfaces) -> tuple[dict, list]:
    """``(record, arrays)`` of what :func:`_composeEntry` returns, to be sent
    from one process to another (DP-7973)."""
    import numpy as np

    from foammesh.db import file_db
    from foammesh.rendering import filter_process

    arrays: list = []

    def one(surface) -> dict:
        record, its = filter_process.pack(surface.polyData)
        first = len(arrays)
        # Its text for the case file goes with it: VTK takes seconds to
        # write that too.
        arrays.extend([*its, np.frombuffer(
            file_db.shapeText(surface.polyData).encode('latin-1'),
            np.uint8)])
        return {'data': record, 'arrays': [first, len(arrays)],
                'stated': {name: getattr(surface, name) for name in _STATED
                           if hasattr(surface, name)}}

    return {'volumes': [[one(item) for item in volume] for volume in volumes],
            'surfaces': [one(item) for item in surfaces]}, arrays


def _unpacked(record: dict, arrays: list):
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    from foammesh.db import file_db
    from foammesh.rendering import filter_process

    def one(item) -> StlSurface:
        *its, text = arrays[slice(*item['arrays'])]
        data = vtkPolyData()
        # A copy of its own: the arrays read go when this returns.
        data.DeepCopy(filter_process.unpack(item['data'], its))
        file_db.keepShapeText(data, text.tobytes().decode('latin-1'))
        stated = item['stated']
        surface = StlSurface(data, stated['fName'], stated['sName'],
                             stated['sIndex'])
        for name, value in stated.items():
            setattr(surface, name, value)
        return surface

    return ([[one(item) for item in volume] for volume in record['volumes']],
            [one(item) for item in record['surfaces']])
