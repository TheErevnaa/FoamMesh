#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""A body or a free surface deleted from a file that holds more (DP-7690).

The stored file stays as long as the surface list names a part of it
(DP-1211). What was deleted used to stay in it too, and everything that reads
the store meshed it: the prepared geometry, both meshers, Combine and Split.
The file now gets a revision without the part. The revision before it is
kept, and a record of both (:data:`RECORDS`) lets a step back or forward
through the settings history put the one or the other in place.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np

from . import moves
from .patches import cad_faces

#: The manifest list of what was taken out of the files that stay:
#: ``{id, geometry_id, before, after, had, has}``. *before* and *after* are
#: the whole entries, *had* and *has* the rows that named the file then.
RECORDS = 'parts_removed'

#: The ``kind`` of the revision that lacks the part.
KIND = 'part_removed'

GEOMETRY = 'geometry'


class PartNotApart(ValueError):
    """The part cannot be taken out of the file it is in."""


def _text(value) -> str:
    return '' if value is None else str(getattr(value, 'value', value))


def references(rows) -> dict[str, list]:
    """``{geometry id: [[patch uuid, volume key], ...]}`` of the tree's rows.

    *rows* is ``{key: row}`` of the ``geometry`` table. A file only volume
    rows name is in it with an empty list.
    """
    found: dict[str, list] = {}
    for row in (rows or {}).values():
        gid = _text(row.get('geometryId'))
        if not gid:
            continue
        held = found.setdefault(gid, [])
        if _text(row.get('gType')) == 'surface':
            held.append([_text(row.get('patchUuid')),
                         _text(row.get('volume'))])
    return {gid: sorted(held) for gid, held in found.items()}


def shown(entry: dict) -> list:
    """Which revision of its file *entry* shows."""
    return [entry.get('revision'), entry.get('fingerprint')]


def files(*entries) -> list[str]:
    """Every file *entries* and their revisions name."""
    return sorted({str(record[key]) for entry in entries
                   for record in (entry, *(entry.get('revisions') or ()))
                   for key in ('artifact', 'cad_artifact') if record.get(key)})


# -- what goes and what stays --------------------------------------------------- #

def _members(patch: dict) -> list[dict]:
    return patch.get('members') or [patch]


def _uuid(record: dict) -> str:
    return str(record.get('patch_uuid'))


def members(entry: dict) -> set[str]:
    """The uuid of every sub-surface *entry* (or a revision of it) holds."""
    return {_uuid(member) for patch in entry.get('patches') or ()
            for member in _members(patch) if not member.get('no_faces')}


def shown_patches(entry: dict) -> set[str]:
    """The uuids the rows of *entry* can name."""
    from .patches.manifest import records
    return {_uuid(record) for record in records(entry)}


def _body(record: dict):
    index = (record.get('source_ref') or {}).get('body_index')
    return index if isinstance(index, int) and not isinstance(index, bool) \
        else None


def _edges(triangles) -> np.ndarray:
    return np.sort(triangles[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2),
                   axis=1)


def _welded(polydata) -> np.ndarray:
    """The corners of every triangle, points at one place being one number."""
    triangles, points = moves._corners(polydata)
    _unique, weld = np.unique(points.astype(np.float32) + np.float32(0),
                              axis=0, return_inverse=True)
    return weld.ravel()[triangles]


def _hanging_together(held: dict, apart=frozenset()) -> list[list]:
    """The keys of ``{key: edges}`` in groups that share an edge.

    An edge of *apart* joins nothing. In the order of *held*.
    """
    cluster = {key: key for key in held}

    def root(key):
        while cluster[key] != key:
            key = cluster[key]
        return key

    seen: dict = {}
    for key, edges in held.items():
        for edge in set(map(tuple, edges)) - apart:
            one, other = root(key), root(seen.setdefault(edge, key))
            cluster[one] = other
    groups: dict = {}
    for key in held:
        groups.setdefault(root(key), []).append(key)
    return list(groups.values())


def _of_unlisted_bodies(entry, polydata, dropped: list, volumes: list) -> dict:
    """Which of *volumes* each piece of *dropped* is a boundary of.

    A boundary merged over whole bodies is listed under one of their volumes
    and leaves the others without a row. The volumes were made in the order
    of the bodies in the file, so they are told apart by it.
    """
    triangles, numbers = _welded(polydata), moves.numbers_by_patch(
        entry, polydata)
    held = {uuid: _edges(triangles[moves.patch_cells(entry, polydata, [uuid])])
            for uuid in sorted(dropped, key=lambda item: min(
                numbers.get(item) or {0}))}
    groups = _hanging_together(held)
    volumes = sorted(volumes, key=int)
    if len(groups) != len(volumes):
        raise PartNotApart(
            f'{entry.get("name")}: a boundary of the body to delete is also '
            'the boundary of another body, and the file does not say which '
            'part is whose')
    return {uuid: volume for volume, uuids in zip(volumes, groups)
            for uuid in uuids}


def _needed_by_the_rest(entry, polydata, dropped: list, staying: dict) -> dict:
    """The pieces among *dropped* that close a volume that stays.

    *dropped* are member uuids, *staying* is ``{patch uuid: volume key}``.
    A boundary merged over two bodies is listed under one of them, and goes
    with it when that body is deleted; the other body's part of it closes a
    hole that body would otherwise have. ``{member uuid: volume key}``.
    """
    triangles = _welded(polydata)

    def edges_of(uuids):
        return _edges(triangles[moves.patch_cells(entry, polydata, uuids)])

    rest = {uuid: edges_of([uuid]) for uuid in staying}
    if not rest or not sum(map(len, rest.values())):
        return {}
    found, uses = np.unique(np.vstack(list(rest.values())), axis=0,
                            return_counts=True)
    rim = set(map(tuple, found[uses % 2 == 1]))
    if not rim:
        return {}
    # The pieces that hang together away from that rim are one cluster.
    held = {uuid: edges_of([uuid]) for uuid in dropped}
    out = {}
    for uuids in _hanging_together(held, rim):
        together = np.vstack([held[uuid] for uuid in uuids])
        if not len(together):
            continue
        found, uses = np.unique(together, axis=0, return_counts=True)
        border = set(map(tuple, found[uses % 2 == 1]))
        if border and border <= rim:
            volume = next(staying[uuid] for uuid, edges in rest.items()
                          if border & set(map(tuple, edges)))
            out.update({uuid: volume for uuid in uuids})
    return out


def what_goes(entry: dict, polydata, had: list, has: list, stay: dict,
              leave: dict) -> tuple[set, dict]:
    """``(member uuids that go, {patch uuid: (its members that stay, volume)})``.

    *had* and *has* are :func:`references` of the file before and after the
    deletion; *stay* and *leave* are ``{volume key: region uuid}`` of its
    volumes, the uuid empty where the file did not tell its bodies apart. The
    second answer has only the patches that lose a part.
    """
    now = {uuid for uuid, _volume in has}
    was = dict(had)
    patches = {_uuid(patch): patch for patch in entry.get('patches') or ()}
    dropped = [uuid for uuid in patches if uuid in was and uuid not in now]
    gone = {_uuid(member) for uuid in dropped
            for member in _members(patches[uuid])}
    # Only what went because its volume went can be of another volume too.
    unsure = [uuid for uuid in dropped if was[uuid]]
    # A merged boundary is listed under one volume and can cover the only
    # surface of another: that one goes, or stays, without a row to say so.
    unlisted = {*stay, *leave} - {volume for _uuid, volume in had}
    shared = unsure if not unlisted & set(leave) else [
        uuid for uuid, patch in patches.items() if uuid in unsure
        or (uuid in now and was.get(uuid) and patch.get('members'))]
    pieces = [_uuid(member) for uuid in shared
              for member in _members(patches[uuid])]

    keeps: dict = {}
    if any({**stay, **leave}.values()):
        volume_of = {_body(region): key
                     for key, uuid in {**stay, **leave}.items()
                     for region in entry.get('regions') or ()
                     if str(region.get('region_uuid')) == uuid}
        for uuid in shared:
            for member in _members(patches[uuid]):
                volume = volume_of.get(_body(member))
                if volume in stay or (volume is None and uuid in now):
                    keeps[_uuid(member)] = volume or was[uuid]
    else:
        if unsure:
            keeps = _needed_by_the_rest(
                entry, polydata, [_uuid(member) for uuid in unsure
                                  for member in _members(patches[uuid])],
                {uuid: volume for uuid, volume in has if uuid and volume})
        if unlisted and shared:
            of = _of_unlisted_bodies(
                entry, polydata, [piece for piece in pieces
                                  if piece not in keeps],
                sorted({*unlisted, *(was[uuid] for uuid in shared)}))
            keeps.update({piece: volume for piece, volume in of.items()
                          if volume in stay})
    gone = (gone | set(pieces)) - set(keeps)
    stays = {}
    for uuid, patch in patches.items():
        members = [_uuid(member) for member in _members(patch)]
        left = [member for member in members if member not in gone]
        if left and (uuid in dropped or len(left) < len(members)):
            stays[uuid] = (left, was.get(uuid) if uuid in now
                           else keeps[left[0]])
    return gone, stays


# -- the file without it --------------------------------------------------------- #

def _filtered(polydata, cells, number: dict):
    """The triangles *cells* of *polydata*, tagged with the new *number*\\ s."""
    from vtkmodules.util.numpy_support import numpy_to_vtkIdTypeArray

    from .cad.surface_split import FACE_ID_ARRAY
    from .store import GeometryArtifactStore

    tags = GeometryArtifactStore._face_id_array(polydata)
    out = moves._picked(polydata, cells)
    array = numpy_to_vtkIdTypeArray(np.array(
        [number.get(int(tag), int(tag)) for tag in tags[cells]], np.int64),
        deep=True)
    array.SetName(FACE_ID_ARRAY)
    out.GetCellData().AddArray(array)
    return out


def _without(patches, gone: set, factor: float = 1.0) -> list[dict]:
    """*patches* less the members *gone*, and less every mention of them.

    *factor* takes a length of theirs to the unit the file is written in now.
    """
    def told(record):
        out = dict(record)
        if out.get('area') is not None:
            out['area'] = float(out['area']) * factor ** 2
        if out.get('centroid') is not None:
            out['centroid'] = [float(v) * factor for v in out['centroid']]
        for key in ('interface_patch_uuid', 'interface_apart_uuid'):
            if str(out.get(key) or '') in gone:
                out.pop(key)
        if out.get('adjacent_patch_uuids'):
            out['adjacent_patch_uuids'] = [
                uuid for uuid in out['adjacent_patch_uuids']
                if str(uuid) not in gone]
        return out

    left = []
    for patch in patches or ():
        members = [told(member) for member in _members(patch)
                   if _uuid(member) not in gone]
        if not members:
            continue
        if not patch.get('members'):
            left.append(members[0])
            continue
        refs = [ref for member in members
                for ref in cad_faces.references(member)]
        out = {**told(patch), 'members': members, 'source_refs': refs}
        if refs:
            out['source_ref'] = dict(refs[0])
        left.append(out)
    return left


def _regions(entry: dict, patches: list) -> list[dict]:
    """The regions of *entry* that still have a boundary among *patches*."""
    held = {_uuid(patch) for patch in patches}
    real = [patch for patch in patches if not patch.get('no_faces')]
    bodies = {_body(member) for patch in real for member in _members(patch)}
    every = list(entry.get('regions') or ())
    several = len(every) > 1 and None not in bodies
    left = []
    for region in every:
        bounds = [uuid for uuid in region.get('boundary_patch_uuids') or ()
                  if str(uuid) in held]
        if set(map(str, bounds)) & {_uuid(patch) for patch in real} \
                and (not several or _body(region) in bodies):
            left.append({**region, 'boundary_patch_uuids': bounds})
    return left


def _counted_again(records: list[dict], regions: list[dict],
                   entry: dict) -> tuple[list[dict], list[dict]]:
    """Body and solid numbers as the file without the others counts them."""
    left = {str(region.get('region_uuid')) for region in regions}
    out_of = [region.get('source_ref') or {}
              for region in entry.get('regions') or ()
              if str(region.get('region_uuid')) not in left]

    def told(ref):
        ref = dict(ref or {})
        for key in ('body_index', 'solid_index'):
            if isinstance(ref.get(key), int):
                ref[key] -= sum(isinstance(item.get(key), int)
                                and item[key] < ref[key] for item in out_of)
        return ref

    def moved(record):
        out = {**record, 'source_ref': told(record.get('source_ref'))}
        if record.get('source_refs'):
            out['source_refs'] = [told(ref) for ref in record['source_refs']]
        if record.get('members'):
            out['members'] = [moved(member) for member in record['members']]
        return out
    return ([moved(record) for record in records],
            [{**region, 'source_ref': told(region.get('source_ref'))}
             for region in regions])


def surface_without(entry: dict, polydata, gone: set) -> tuple:
    """``(polydata, metadata)`` of a triangulated file without *gone*."""
    from .importers.stl_importer import face_ids_for
    from .store import GeometryArtifactStore

    tags = GeometryArtifactStore._face_id_array(polydata)
    if tags is None:
        raise PartNotApart(
            f'{entry.get("name")}: its surfaces are one surface in the stored '
            'file, so none of them can be deleted alone')
    cells = ~np.isin(tags, sorted(moves.patch_numbers(entry, polydata, gone)))
    names = GeometryArtifactStore._artifact_solid_names(entry, polydata)
    present = {int(tag) for tag in np.unique(tags[cells])}
    kept = {tag: str(name) for tag, name in names.items() if tag in present}
    number = dict(zip(kept, face_ids_for(list(kept.values()))))
    records, _names, dropped = _without(entry.get('patches'), gone), {}, []
    if kept:
        _names, records, dropped = GeometryArtifactStore._kept_solid_records(
            {**entry, 'patches': records},
            [{'name': name, 'triangles': int(tag in present)}
             for tag, name in names.items()])
    regions = _regions(entry, records)
    return _filtered(polydata, cells, number), {
        'patches': records, 'regions': regions,
        'solid_names': {number[tag]: name for tag, name in kept.items()}}


def solid_faces(entry: dict, gone: set) -> set[int]:
    """The numbers of the CAD faces the members *gone* cover."""
    table = cad_faces.patch_faces(entry)
    if table is None:
        raise PartNotApart(
            f'{entry.get("name")}: its surfaces do not say which face of the '
            'solid they are, so none of them can be deleted alone')
    return {face for uuid in gone for face in table.get(uuid) or ()}


def cad_without(entry: dict, polydata, gone: set, answer: dict,
                factor: float = 1.0) -> tuple:
    """``(polydata, metadata, fields)`` of a CAD file without *gone*.

    *answer* is :func:`solid_without`: the faces the new solid has, by the
    number they had. *factor* is what took the solid to metres.
    """
    from .store import GeometryArtifactStore

    number = {int(old): new for new, old in enumerate(answer['faces'])}
    tags = GeometryArtifactStore._face_id_array(polydata)
    if tags is None:
        raise PartNotApart(
            f'{entry.get("name")}: its triangles do not say which face they '
            'are of')
    kept = _filtered(polydata, np.isin(tags, sorted(number)), number)
    table = {uuid: [number[face] for face in faces if face in number]
             for uuid, faces in (cad_faces.patch_faces(entry) or {}).items()}
    gmsh = answer.get('gmsh_faces') or {}
    records = _without(entry.get('patches'), gone, factor)
    regions = _regions(entry, records)
    # A boundary a repair emptied goes with the body it was of.
    held = {_body(region) for region in regions}
    records = [record for record in records if not record.get('no_faces')
               or _body(record) is None or _body(record) in held]
    records, regions = _counted_again(records, regions, entry)
    fields = {'gmsh_faces': gmsh or None}
    error = entry.get('facet_error')
    if isinstance(error, dict):
        left = {_uuid(member) for patch in records
                for member in [patch, *_members(patch)]}
        error = {**error, **{
            key: {uuid: value for uuid, value in (error.get(key) or {}).items()
                  if uuid in left}
            for key in ('by_patch', 'triangles_by_patch') if key in error}}
        if error.get('by_patch'):
            error['max_m'] = max(error['by_patch'].values())
        fields['facet_error'] = error
    return kept, {'patches': cad_faces.bind(records, table, gmsh),
                  'regions': regions}, fields


# -- the solid ------------------------------------------------------------------- #

def shape_without(shape, faces) -> tuple:
    """``(shape without them, the numbers of the faces it keeps)``.

    *faces* are numbers of the walk over the whole shape. A solid goes whole
    or stays whole; the numbers kept are in the order of the new walk.
    """
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCC.Core.TopoDS import TopoDS_Compound, TopoDS_Iterator

    gone, kept, counter = {int(face) for face in faces}, [], [0]

    def pruned(item):
        first, count = counter[0], moves._face_count(item)
        own = set(range(first, first + count))
        if not own & gone:
            counter[0] += count
            kept.extend(sorted(own))
            return item
        if own <= gone:
            counter[0] += count
            return None
        if item.ShapeType() in (TopAbs_SOLID, TopAbs_FACE):
            raise PartNotApart(
                'the surfaces to delete are part of a solid that stays')
        builder, out = BRep_Builder(), TopoDS_Compound()
        builder.MakeCompound(out)
        walk = TopoDS_Iterator(item)
        while walk.More():
            left = pruned(walk.Value())
            if left is not None:
                builder.Add(out, left)
            walk.Next()
        return out

    left = pruned(shape)
    if left is None:
        raise PartNotApart('nothing would be left of the file')
    if moves._face_count(left) != len(kept):
        raise ValueError('the solid does not have the faces it should have')
    return left, kept


def write_solid_without(source, faces, destination, *,
                        unit_factor: float = 1.0) -> dict:
    """Write *source*'s shape without *faces* as a BREP in metres (OCCT)."""
    from .cad import read_cad
    from .cad.cad_importer import gmsh_numbers
    from .store import GeometryArtifactStore

    shape, _model = read_cad(source)
    left, kept = shape_without(shape, faces)
    if float(unit_factor) != 1.0:
        left = moves.moved_shape(left, np.eye(4), None, float(unit_factor))
    GeometryArtifactStore._write_brep(left, Path(destination))
    return {'faces': kept, 'gmsh_faces': {
        str(face): [place, read]
        for face, (place, read) in gmsh_numbers(left).items()}}


def solid_without(source, faces, destination, *,
                  unit_factor: float = 1.0) -> dict:
    """:func:`write_solid_without` from the window: OCCT runs in a worker."""
    from .cad import worker_client

    if worker_client.in_worker():
        return write_solid_without(source, faces, destination,
                                   unit_factor=unit_factor)
    with worker_client.call(
            'cad.leave_out',
            {'cad_artifact': str(source), 'faces': sorted(map(int, faces)),
             'unit_factor': float(unit_factor)},
            label='Deleting a part of the CAD file', source=source) as answer:
        if answer.get('refused'):
            raise PartNotApart(answer['refused'])
        brep = answer['brep']
        if worker_client.file_digest(brep['path']) != brep['sha256']:
            raise worker_client.CadWorkerError(
                'the CAD worker wrote a solid that changed before it was '
                'read', reason='digest_mismatch')
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(brep['path'], destination)
        return {key: answer[key] for key in ('faces', 'gmsh_faces')}


# -- the rows --------------------------------------------------------------------- #

def _write_row(data, key, row: dict) -> str:
    element = data.newElement(GEOMETRY)

    def write(values, prefix=''):
        for field, value in values.items():
            if isinstance(value, dict):
                write(value, f'{prefix}{field}/')
            elif value is not None:
                element.setValue(f'{prefix}{field}', value)
    write(row)
    return str(data.addElement(GEOMETRY, element, key))


def keep_rows(data, rows: dict, entry: dict, stays: dict) -> None:
    """Let the rows of the boundaries that stay in part show that part.

    *rows* is the ``geometry`` table before the deletion, *entry* the file
    after it. A row that went with its volume comes back into *data* with its
    key and its settings, under the volume it still bounds.
    """
    from .patches.manifest import rows as listed
    from .patches.pieces import patch_pieces

    if not stays:
        return
    records = listed([entry])
    pieces = patch_pieces(entry['artifact'], records)
    for key, row in rows.items():
        uuid = _text(row.get('patchUuid'))
        if uuid not in stays:
            continue
        if data.hasElement(GEOMETRY, key):
            data.removeGeometryPolyData(row.get('path'))
            data.setValue(f'{GEOMETRY}/{key}/path',
                          data.addGeometryPolyData(pieces[uuid]))
            continue
        _write_row(data, key, {
            **{field: value for field, value in row.items()
               if field not in ('path', 'volume')},
            'volume': int(stays[uuid][1]),
            'path': data.addGeometryPolyData(pieces[uuid])})


def rows_removed(before: dict, after: dict, geometry_id: str) -> dict:
    """The rows of *geometry_id* in *before* that *after* does not have."""
    return {str(key): {field: value for field, value in row.items()
                       if field != 'path'}
            for key, row in before.items()
            if _text(row.get('geometryId')) == geometry_id
            and key not in after}


def follow_revision(data, was: dict, now: dict) -> list[dict]:
    """Rows for what an earlier revision still holds, none for what it lacks.

    *was* is the entry that was shown and *now* the revision put in its
    place. A body deleted between the two comes back with the names and
    settings it had, or goes again. Returns the patch records of what came
    back, which the caller lists as rows that stand.
    """
    from .patches.manifest import rows as listed
    from .rows import remove_geometry

    gid = str(now.get('geometry_id'))
    held = {str(record['patch_uuid']): record for record in listed([now])}
    told: dict = {}
    for revision in sorted(now.get('revisions') or (),
                           key=lambda item: int(item['revision'])):
        told.update(revision.get('rows_removed') or {})
    if not told:
        return []
    table = {str(key): row for key, row in data.data()[GEOMETRY].items()
             if _text(row.get('geometryId')) == gid}
    surfaces = {_text(row.get('patchUuid')): _text(row.get('volume'))
                for row in table.values()
                if _text(row.get('gType')) == 'surface'}
    regions = {_text(row.get('regionUuid')) for row in table.values()} - {''}

    volumes, back = {}, []

    def volume_back(key):
        if key in told and key not in volumes:
            volumes[key] = _back(data, key, told[key])
        return volumes.get(key, key)

    for key, row in told.items():
        uuid = _text(row.get('patchUuid'))
        if _text(row.get('gType')) != 'surface' or uuid in surfaces \
                or uuid not in held:
            continue
        volume = volume_back(_text(row.get('volume')))
        made = {field: value for field, value in row.items()
                if field != 'volume'}
        if volume and data.hasElement(GEOMETRY, volume):
            made['volume'] = int(volume)
        _back(data, key, made)
        back.append(held[uuid])
    wanted = {str(region.get('region_uuid')) for region in
              now.get('regions') or ()} - regions
    for key, row in told.items():
        if _text(row.get('regionUuid')) in wanted:
            volume_back(key)

    # A body the revision shown does not have goes with its surfaces.
    covers = {_uuid(record): {_uuid(member) for member in _members(record)}
              | {_uuid(record)} for record in was.get('patches') or ()}
    stays = members(now) | set(held)
    children: dict = {}
    for uuid, volume in surfaces.items():
        if volume in table:
            children.setdefault(volume, set()).update(covers.get(uuid, {uuid}))
    leaving = [key for key, uuids in children.items() if not uuids & stays]
    if leaving:
        remove_geometry(data, leaving)
    return back


def _back(data, key: str, row: dict) -> str:
    """Write *row* under *key*, or a new key when that one is taken."""
    taken = {_text(item.get('name')) for item in data.data()[GEOMETRY].values()}
    name, number = _text(row.get('name')), 1
    while name in taken:
        name, number = f'{_text(row.get("name"))}{number}', number + 1
    return _write_row(data, None if data.hasElement(GEOMETRY, key) else key,
                      {**row, 'name': name})
