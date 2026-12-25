#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""A move, turn, scale or mirror of the geometry: what it takes with it.

``geometry.transform`` moves files of the artifact store, or single bodies of
one. Three things have to go together, and each was a fault when it did not:

* the CAD solid with its triangles (DP-7006): Gmsh meshes the solid;
* the places the case names *in* the geometry (DP-6997): a region's seed, the
  point inside a zone, an excluded point, the shift and the axis of a pair;
* only the body that is moved, where a file holds several (DP-6998).

The part that needs OCCT, :func:`move_solid`, runs in a worker
(``cad.move_solid``); :func:`solid_moved` is the window's side.
"""
from __future__ import annotations

import math
import re
import shutil
from pathlib import Path

import numpy as np

from foammesh.support.utils import own_file

SAME = 1e-9
_VERTEX = re.compile(rb'vertex\s+(\S+)\s+(\S+)\s+(\S+)')


class BodyNotApart(ValueError):
    """The surfaces to move are joined to surfaces that stay."""

    def __init__(self, joined):
        self.joined = sorted({str(name) for name in joined if name})
        super().__init__('the surfaces to move are joined to: '
                         + ', '.join(self.joined))


def ratio(matrix) -> float:
    """By how much *matrix* grows a length: the largest of its three scales."""
    grown = float(np.linalg.norm(np.asarray(matrix, float)[:3, :3], 2))
    return 1.0 if abs(grown - 1.0) < SAME else grown


def keeps_shape(matrix) -> bool:
    """Whether *matrix* turns, moves, mirrors or scales evenly, and no more."""
    linear = np.asarray(matrix, float)[:3, :3]
    product = linear.T @ linear
    size = product[0, 0]
    return size > 0 and np.allclose(product, size * np.eye(3), rtol=0,
                                    atol=SAME * size)


def mirrors(matrix) -> bool:
    return np.linalg.det(np.asarray(matrix, float)[:3, :3]) < 0


# -- triangles ----------------------------------------------------------------- #

def _corners(polydata):
    """``(triangle count, 3)`` point ids and ``(points, 3)`` coordinates."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    if not polydata.GetNumberOfCells():
        return np.empty((0, 3), int), np.empty((0, 3))
    points = vtk_to_numpy(polydata.GetPoints().GetData()).astype(float)
    return (vtk_to_numpy(polydata.GetPolys().GetConnectivityArray())
            .reshape(-1, 3), points)


def _records(entry):
    """Every patch record of *entry* with the members of a merged one."""
    for patch in entry.get('patches') or ():
        yield patch, (patch.get('members') or [patch])


def patch_ids(entry) -> list[str]:
    """The patches of *entry* (a merged boundary is one), or its own id."""
    found = [str(patch.get('patch_uuid')) for patch, _m in _records(entry)]
    return found or [str(entry.get('patch_uuid') or entry.get('geometry_id'))]


def numbers_by_patch(entry, polydata) -> dict[str, set[int]]:
    """``{patch uuid: the cadFaceId values its triangles carry}``.

    A merged boundary and each of its members are all in it.
    """
    from .patches import cad_faces
    from .store import GeometryArtifactStore, is_cad_entry

    faces = cad_faces.patch_faces(entry) if is_cad_entry(entry) else None
    by_name = {} if faces is not None else {
        name: number for number, name in
        GeometryArtifactStore._artifact_solid_names(entry, polydata).items()}
    out: dict[str, set[int]] = {}
    for patch, members in _records(entry):
        whole = out.setdefault(str(patch.get('patch_uuid')), set())
        for member in members:
            uuid = str(member.get('patch_uuid'))
            if faces is not None:
                held = set(faces.get(uuid) or ())
            else:
                number = by_name.get(str((member.get('source_ref') or {})
                                         .get('original_name') or ''))
                if number is None:
                    number = GeometryArtifactStore._face_number(member)
                held = set() if number is None else {int(number)}
            out.setdefault(uuid, set()).update(held)
            whole.update(held)
    return out


def patch_numbers(entry, polydata, uuids) -> set[int]:
    """The ``cadFaceId`` values the patches *uuids* of *entry* carry."""
    wanted = {str(value) for value in uuids}
    return {number for uuid, held in numbers_by_patch(entry, polydata).items()
            if uuid in wanted for number in held}


def patch_cells(entry, polydata, uuids=None):
    """Which triangles of *entry* belong to the patches *uuids* (a mask)."""
    from .store import GeometryArtifactStore

    count = int(polydata.GetNumberOfCells())
    if uuids is None or set(patch_ids(entry)) <= {str(v) for v in uuids}:
        return np.ones(count, bool)
    tags = GeometryArtifactStore._face_id_array(polydata)
    if tags is None:
        return np.zeros(count, bool)
    return np.isin(tags, sorted(patch_numbers(entry, polydata, uuids)))


def with_stored_points(polydata, artifact):
    """*polydata*, read from *artifact*, with the points the file writes.

    DP-7022. The surface readers hold a point in single precision. A model of
    several files is moved body by body, so a file read twice was rounded
    twice and the file it shares a face with once: MEASURED, 0.600000024 m
    against 0.600000001 m for one corner, and the shell did not close. The
    points of a text STL are read again here as they are written, so a file
    moves by the same amount however many times it is read. A binary STL holds
    single precision itself. Anything that does not match is left as read.
    """
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    artifact = Path(artifact)
    if artifact.suffix.lower() != '.stl' or polydata.GetPoints() is None:
        return polydata
    written = _VERTEX.findall(artifact.read_bytes())
    if not written:
        return polydata
    try:
        exact = np.array(written).astype(float)
    except ValueError:
        return polydata

    def keys(points):
        # + 0.0: the two zeros are one number and two bit patterns.
        single = np.ascontiguousarray(points, dtype=np.float32) + np.float32(0)
        return single.view([('', np.float32)] * 3).ravel()

    read = keys(vtk_to_numpy(polydata.GetPoints().GetData()))
    exact = exact[np.lexsort(exact.T)]
    known, first = np.unique(keys(exact), return_index=True)
    at = np.minimum(np.searchsorted(known, read), len(known) - 1)
    if not (known[at] == read).all():
        return polydata
    held = vtkPoints()
    held.SetDataTypeToDouble()
    held.SetData(numpy_to_vtk(exact[first[at]], deep=True))
    out = vtkPolyData()
    out.ShallowCopy(polydata)
    out.SetPoints(held)
    return out


def moved_triangles(polydata, matrix, cells=None):
    """*polydata* with its triangles, or the ones *cells* picks, moved.

    The triangles keep their order and their tags. A mirror turns a triangle
    over, so its corners are written the other way round and the surface goes
    on facing out. A point shared with a triangle that stays is copied.
    """
    from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    matrix = np.asarray(matrix, float)
    triangles, points = _corners(polydata)
    cells = np.ones(len(triangles), bool) if cells is None else cells
    used = np.unique(triangles[cells])
    number = np.full(len(points), -1)
    number[used] = np.arange(len(used)) + len(points)
    triangles = triangles.copy()
    chosen = number[triangles[cells]]
    if mirrors(matrix):
        chosen = chosen[:, ::-1]
    triangles[cells] = chosen
    every = np.vstack([points, points[used] @ matrix[:3, :3].T + matrix[:3, 3]])
    kept, triangles = np.unique(triangles, return_inverse=True)

    out, held, polys = vtkPolyData(), vtkPoints(), vtkCellArray()
    held.SetDataTypeToDouble()
    held.SetData(numpy_to_vtk(every[kept], deep=True))
    flat = np.hstack([np.full((len(cells), 1), 3),
                      triangles.reshape(-1, 3)]).ravel().astype(np.int64)
    polys.ImportLegacyFormat(numpy_to_vtkIdTypeArray(flat, deep=True))
    out.SetPoints(held)
    out.SetPolys(polys)
    for index in range(polydata.GetCellData().GetNumberOfArrays()):
        array = polydata.GetCellData().GetAbstractArray(index)
        if array.GetName() and 'normal' not in array.GetName().lower():
            out.GetCellData().AddArray(array)
    return out


def encloses(soups, points):
    """Which *points* the triangles of *soups* go round.

    *soups* is ``[(polydata, mask or None)]``. The winding number, so a body
    that misses a surface (the snappy route keeps an interface in a file of
    its own) still holds what is inside it.
    """
    points = np.asarray(points, float).reshape(-1, 3)
    total = np.zeros(len(points))
    for polydata, cells in soups:
        triangles, coordinates = _corners(polydata)
        if cells is not None:
            triangles = triangles[cells]
        for index, point in enumerate(points):
            for start in range(0, len(triangles), 200_000):
                a, b, c = np.moveaxis(
                    coordinates[triangles[start:start + 200_000]] - point, 1, 0)
                la, lb, lc = (np.linalg.norm(v, axis=1) for v in (a, b, c))
                above = np.einsum('ij,ij->i', a, np.cross(b, c))
                below = (la * lb * lc + np.einsum('ij,ij->i', a, b) * lc
                         + np.einsum('ij,ij->i', b, c) * la
                         + np.einsum('ij,ij->i', c, a) * lb)
                total[index] += 2.0 * np.arctan2(above, below).sum()
    return np.abs(total) > 2.0 * math.pi


def bounds(soups):
    """``(low, high)`` of the triangles of *soups*, or ``None``."""
    found = []
    for polydata, cells in soups:
        triangles, coordinates = _corners(polydata)
        held = coordinates[triangles if cells is None else triangles[cells]]
        if held.size:
            found += [held.min(axis=(0, 1)), held.max(axis=(0, 1))]
    if not found:
        return None
    return np.min(found, axis=0), np.max(found, axis=0)


def torn(pieces):
    """The triangles a move would tear from the surface it moves.

    *pieces* is ``[(polydata, mask, body or None, moves)]``: the triangles of
    the whole case by the body they close. Two bodies that only touch have a
    surface each and come apart. Where one surface closes both, moving one of
    them opens an edge, and that edge is what is looked for: one the moved
    triangles leave open while others stay on it, or one a body that stays
    is open at and a moved triangle closed. A sheet of no body (a baffle) may
    end on what moves. Answers a mask per piece.
    """
    from vtkmodules.util.numpy_support import numpy_to_vtk
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import (vtkPolyData,
                                               vtkStaticPointLocator)

    masks = [np.zeros(len(cells), bool) for _p, cells, _b, _m in pieces]
    read, start = [], 0
    for polydata, cells, _body, _moves in pieces:
        triangles, points = _corners(polydata)
        read.append((triangles[cells] + start, points))
        start += len(points)
    if not start:
        return masks
    stacked = np.vstack([points for _t, points in read])
    # One id for the points of one place, whichever file they are in.
    held, cloud = vtkPoints(), vtkPolyData()
    held.SetDataTypeToDouble()
    held.SetData(numpy_to_vtk(stacked, deep=True))
    cloud.SetPoints(held)
    locator = vtkStaticPointLocator()
    locator.SetDataSet(cloud)
    locator.BuildLocator()
    ids = np.empty(len(stacked), np.int64)
    locator.MergePoints(
        1e-6 * float(np.linalg.norm(np.ptp(stacked, axis=0))), ids)

    edges, piece, cell = [], [], []
    for number, (triangles, _points) in enumerate(read):
        corners = ids[triangles]
        places = np.flatnonzero(pieces[number][1])
        for first, second in ((0, 1), (1, 2), (2, 0)):
            edges.append(np.sort(corners[:, [first, second]], axis=1))
            piece.append(np.full(len(corners), number))
            cell.append(places)
    edges, piece, cell = map(np.concatenate, (edges, piece, cell))
    real = edges[:, 0] != edges[:, 1]
    edges, piece, cell = edges[real], piece[real], cell[real]
    found, where = np.unique(edges, axis=0, return_inverse=True)
    where = where.ravel()

    def uses(chosen):
        return np.bincount(where[chosen], minlength=len(found))

    moving = np.array([item[3] for item in pieces], bool)[piece]
    inside, beside = uses(moving), uses(~moving)
    hit = ((inside % 2 == 1) & (beside > 0))[where] & ~moving
    bodies = [item[2] for item in pieces]
    for body in {bodies[number] for number in np.unique(piece[~moving])} - {None}:
        own = np.array([name == body for name in bodies], bool)[piece] & ~moving
        hit |= ((uses(own) % 2 == 1) & (inside > 0))[where] & own
    for number in np.unique(piece[hit]):
        masks[number][cell[hit & (piece == number)]] = True
    return masks


def coincident(left, right) -> bool:
    """Whether two surfaces, ``(polydata, mask)`` each, lie on one another."""
    from .facets import distance_to

    def half(one, other):
        triangles, points = _corners(one[0])
        held = np.unique(triangles[one[1]])
        if not len(held):
            return False
        distance = distance_to(_picked(*other))
        # The store's STL keeps seven digits of a coordinate.
        limit = 1e-6 * max(float(np.abs(points[held]).max()),
                           float(np.linalg.norm(np.ptp(points[held], axis=0))))
        return all(abs(distance.EvaluateFunction(tuple(point))) <= limit
                   for point in points[held])
    return half(left, right) and half(right, left)


def _picked(polydata, cells):
    """The triangles *cells* picks of *polydata*, on their own."""
    from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    triangles, points = _corners(polydata)
    kept, triangles = np.unique(triangles[cells], return_inverse=True)
    triangles = triangles.reshape(-1, 3)
    out, held, polys = vtkPolyData(), vtkPoints(), vtkCellArray()
    held.SetDataTypeToDouble()
    held.SetData(numpy_to_vtk(points[kept], deep=True))
    polys.ImportLegacyFormat(numpy_to_vtkIdTypeArray(
        np.hstack([np.full((len(triangles), 1), 3), triangles])
        .ravel().astype(np.int64), deep=True))
    out.SetPoints(held)
    out.SetPolys(polys)
    return out


# -- the solid ------------------------------------------------------------------ #

def _inside_out(shape) -> bool:
    """Whether a solid in *shape* encloses a negative volume."""
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopAbs import TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer

    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        facts = GProp_GProps()
        brepgprop.VolumeProperties(explorer.Current(), facts)
        if facts.Mass() < 0:
            return True
        explorer.Next()
    return False


def _transformed(shape, matrix):
    """*shape* moved by the 4x4 *matrix*, its faces in the same order."""
    from OCC.Core.BRepBuilderAPI import (BRepBuilderAPI_GTransform,
                                         BRepBuilderAPI_Transform)
    from OCC.Core.gp import gp_GTrsf, gp_Trsf

    rows = [[float(value) for value in row] for row in matrix[:3]]
    if keeps_shape(matrix):
        move = gp_Trsf()
        move.SetValues(*[value for row in rows for value in row])
        maker = BRepBuilderAPI_Transform(shape, move, True)
    else:
        # A scale that differs by axis makes an ellipse of a circle, which a
        # plain transform cannot say.
        move = gp_GTrsf()
        for row in range(3):
            for column in range(4):
                move.SetValue(row + 1, column + 1, rows[row][column])
        maker = BRepBuilderAPI_GTransform(shape, move, True)
    if not maker.IsDone():
        raise ValueError('OCCT could not move the solid')
    return maker.Shape()


def _face_count(shape) -> int:
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer

    count, explorer = 0, TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        count += 1
        explorer.Next()
    return count


def moved_shape(shape, matrix, faces=None, scale: float = 1.0):
    """*shape* with the bodies that own *faces* moved, or all of it.

    *scale* takes the shape to metres first, the unit *matrix* is in.
    *faces* are numbers of the walk over the whole shape. A body is moved or
    it stays; one whose faces are picked in part is refused
    (:class:`BodyNotApart` with the numbers of the others). The faces keep
    their numbers.
    """
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopAbs import TopAbs_COMPOUND
    from OCC.Core.TopoDS import TopoDS_Compound, TopoDS_Iterator

    matrix = np.asarray(matrix, float)
    metres = np.diag([scale, scale, scale, 1.0])
    count = _face_count(shape)
    wanted = None if faces is None else {int(face) for face in faces}
    if wanted is None or wanted >= set(range(count)):
        # In one piece, so that a face two solids share goes on being one.
        out = _transformed(shape, matrix @ metres)
        if _inside_out(out):
            raise ValueError('OCCT turned the solid inside out')
        if _face_count(out) != count:
            raise ValueError('the moved solid does not have the faces it had')
        return out
    counter = [0]

    def built(item):
        if item.ShapeType() == TopAbs_COMPOUND:
            builder, out = BRep_Builder(), TopoDS_Compound()
            builder.MakeCompound(out)
            walk = TopoDS_Iterator(item)
            while walk.More():
                builder.Add(out, built(walk.Value()))
                walk.Next()
            return out
        first = counter[0]
        counter[0] += _face_count(item)
        own = set(range(first, counter[0]))
        if own & wanted:
            if not own <= wanted:
                raise BodyNotApart(own - wanted)
            moved = _transformed(item, matrix @ metres)
            if _inside_out(moved):
                raise ValueError('OCCT turned the solid inside out')
            return moved
        return _transformed(item, metres) if scale != 1.0 else item

    out = built(shape)
    if _face_count(out) != count:
        raise ValueError('the moved solid does not have the faces it had')
    return out


def face_facts(shape) -> list[dict]:
    """``{'area', 'centroid'}`` of every face, in the walk's order."""
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer

    out, explorer = [], TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        facts = GProp_GProps()
        brepgprop.SurfaceProperties(explorer.Current(), facts)
        centre = facts.CentreOfMass()
        out.append({'area': float(facts.Mass()),
                    'centroid': [centre.X(), centre.Y(), centre.Z()]})
        explorer.Next()
    return out


def move_solid(source, matrix, destination, *, unit_factor: float = 1.0,
               faces=None) -> dict:
    """Write *source*'s solid, moved, as a BREP in metres. Requires OCCT.

    Answers ``{'faces': face_facts}``, or ``{'joined': [face numbers]}`` when
    the faces to move are joined to others: nothing is written then.
    """
    from .cad import read_cad
    from .store import GeometryArtifactStore

    shape, _model = read_cad(source)
    try:
        shape = moved_shape(shape, np.asarray(matrix, float).reshape(4, 4),
                            faces, float(unit_factor))
    except BodyNotApart as error:
        return {'joined': [int(number) for number in error.joined]}
    GeometryArtifactStore._write_brep(shape, Path(destination))
    return {'faces': face_facts(shape)}


def solid_moved(source, matrix, destination, *, unit_factor: float = 1.0,
                faces=None) -> dict:
    """:func:`move_solid` from the window: OCCT runs in a worker (CR7)."""
    from .cad import worker_client

    if worker_client.in_worker():
        return move_solid(source, matrix, destination,
                          unit_factor=unit_factor, faces=faces)
    with worker_client.call(
            'cad.move_solid',
            {'cad_artifact': str(source),
             'matrix': np.asarray(matrix, float).ravel().tolist(),
             'unit_factor': float(unit_factor),
             'faces': None if faces is None else sorted(map(int, faces))},
            label='Transform of the CAD solid', source=source) as answer:
        if not answer.get('joined'):
            brep = answer['brep']
            if worker_client.file_digest(brep['path']) != brep['sha256']:
                raise worker_client.CadWorkerError(
                    'the CAD worker wrote a solid that changed before it was '
                    'read', reason='digest_mismatch')
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            own_file(destination)                               # DP-8156
            shutil.copy2(brep['path'], destination)
        return {key: answer[key] for key in ('faces', 'joined')
                if key in answer}


#: What a CAD patch record says about where its face is and what it touches.
#: Each revision of the solid keeps its own (``GeometryArtifactStore``).
PLACE_KEYS = ('area', 'centroid', 'adjacent_patch_uuids',
              'interface_patch_uuid', 'interface_apart_uuid')


def _every(patches):
    """The records of *patches*, with the members of the merged ones."""
    for record in patches or ():
        yield record
        yield from record.get('members') or ()


def placed(patches) -> dict:
    """``{patch uuid: its PLACE_KEYS}`` of *patches*."""
    return {str(record.get('patch_uuid')):
            {key: record[key] for key in PLACE_KEYS if key in record}
            for record in _every(patches)}


def put_back(patches, facts) -> list[dict]:
    """*patches* saying what :func:`placed` read of them earlier."""
    def told(record):
        out = {key: value for key, value in record.items()
               if key not in PLACE_KEYS}
        known = (facts or {}).get(str(record.get('patch_uuid')))
        out.update({key: record[key] for key in PLACE_KEYS if key in record}
                   if known is None else known)
        if record.get('members'):
            out['members'] = [told(member) for member in record['members']]
        return out
    return [told(record) for record in patches or ()]


def _touching(entry, patches, moved) -> list[dict]:
    """*patches* saying which of them are still two sides of one interface.

    The import marks the faces two solids share (``interface_patch_uuid``),
    and both meshers build such a pair as one surface. A body moved on its
    own leaves its partner behind, so the mark goes with it and comes back
    when the two faces lie on one another again.
    """
    records = {str(item.get('patch_uuid')): item for item in _every(patches)}
    body = {str(uuid): position
            for position, region in enumerate(entry.get('regions') or ())
            for uuid in region.get('boundary_patch_uuids') or ()}

    def rim(uuid):
        return {uuid, *map(str, records[uuid].get('adjacent_patch_uuids') or ())}

    if moved is not None:
        # One face in both solids names itself. Moved apart it is two.
        own = [uuid for uuid, item in records.items()
               if str(item.get('interface_patch_uuid') or '') == uuid]
        rims = {uuid: rim(uuid) for uuid in own}
        for uuid in own:
            other = [item for item in own if item != uuid
                     and rims[item] == rims[uuid]
                     and _alike(records[item].get('area'),
                                records[uuid].get('area'))]
            if len(other) == 1:
                records[uuid]['interface_patch_uuid'] = other[0]
        for uuid, item in records.items():
            if item.get('adjacent_patch_uuids') and uuid in body:
                item['adjacent_patch_uuids'] = [
                    other for other in item['adjacent_patch_uuids']
                    if body.get(str(other), body[uuid]) == body[uuid]]
    for uuid, item in records.items():
        key = next((key for key in ('interface_patch_uuid',
                                    'interface_apart_uuid') if item.get(key)),
                   None)
        other = records.get(str(item.get(key))) if key else None
        if other is None or other is item:
            continue
        mine, its = item.get('centroid'), other.get('centroid')
        size = math.sqrt(max(float(item.get('area') or 0.0), 0.0))
        together = (mine is not None and its is not None
                    and _alike(item.get('area'), other.get('area'))
                    and math.dist(mine, its) <= 1e-6 * size)
        item.pop(key)
        item['interface_patch_uuid' if together
             else 'interface_apart_uuid'] = str(other.get('patch_uuid'))
    return patches


def _alike(left, right) -> bool:
    if left is None or right is None:
        return False
    return abs(left - right) <= 1e-6 * max(abs(left), abs(right), 1e-30)


def moved_records(entry, facts, revision: int, matrix, moved=None) -> dict:
    """What a CAD entry says about its solid, after the solid moved.

    *moved* names the patches that moved, ``None`` when all of them did.
    """
    from .patches import cad_faces

    table = cad_faces.patch_faces(entry) or {}

    def told(record):
        out = dict(record)
        if record.get('members'):
            out['members'] = [told(member) for member in record['members']]
            numbers = [face for member in record['members']
                       for face in table.get(str(member.get('patch_uuid'))) or ()]
        else:
            numbers = table.get(str(record.get('patch_uuid'))) or ()
        held = [facts[number] for number in numbers if number < len(facts)]
        area = sum(item['area'] for item in held)
        if 'area' in record and held:
            out['area'] = area
        if 'centroid' in record and area > 0:
            out['centroid'] = [sum(item['centroid'][axis] * item['area']
                                   for item in held) / area
                               for axis in range(3)]
        return out

    grown = ratio(matrix)
    changed = {}
    if entry.get('patches'):
        changed['patches'] = _touching(
            entry, [told(record) for record in entry['patches']], moved)
    if isinstance(entry.get('facet_error'), dict):
        error = dict(entry['facet_error'], revision=int(revision))
        if error.get('max_m') is not None:
            error['max_m'] = float(error['max_m']) * grown
        error['by_patch'] = {uuid: float(value) * grown for uuid, value
                             in (error.get('by_patch') or {}).items()}
        changed['facet_error'] = error
    return changed


# -- the places the case names in the geometry ----------------------------------- #

def chain(entry) -> list[dict]:
    """The moves *entry* has had, oldest first, as its revisions record them."""
    records = {int(item['revision']): item
               for item in entry.get('revisions') or ()}
    out, at, seen = [], entry.get('revision'), set()
    while at is not None and int(at) in records and int(at) not in seen:
        seen.add(int(at))
        record = records[int(at)]
        move = (record.get('provenance') or {}).get('last_move')
        if move:
            out.append(move)
        at = record.get('parent_revision')
    return out[::-1]


def _same(left, right) -> bool:
    return np.allclose(np.asarray(left, float).ravel(),
                       np.asarray(right, float).ravel(), rtol=0, atol=1e-12)


def _near(left, right) -> bool:
    """:func:`_same` for matrices that were multiplied out."""
    return np.allclose(left, right, rtol=1e-9, atol=1e-9)


def net_move(entry, uuid: str) -> np.ndarray:
    """All the moves the patch *uuid* of *entry* has had, as one matrix."""
    out = np.eye(4)
    for move in chain(entry):
        if move.get('patches') is None or uuid in move['patches']:
            out = np.asarray(move['matrix'], float).reshape(4, 4) @ out
    return out


def times(entry, matrix) -> dict[str, int]:
    """How often each patch of *entry* has had the move *matrix*."""
    counts = dict.fromkeys(patch_ids(entry), 0)
    for move in chain(entry):
        if _same(move['matrix'], matrix):
            for uuid in counts:
                if move.get('patches') is None or uuid in move['patches']:
                    counts[uuid] += 1
    return counts


def carried(entries, place: str) -> list[dict]:
    """The moves of *entries* that took the stored *place* with them."""
    found = {}
    for entry in entries:
        for move in chain(entry):
            if place in (move.get('places') or ()):
                found[move['id']] = move
    return list(found.values())


def _vector(values):
    return [float((values or {}).get(axis) or 0.0) for axis in 'xyz']


def places(document) -> dict[str, list[float]]:
    """``{path: point}`` of every place the case names in its geometry."""
    out = {}
    for key, row in (document.get('region') or {}).items():
        out[f'region/{key}/point'] = _vector(row.get('point'))
    for key, row in (document.get('geometry') or {}).items():
        point = _vector(row.get('zoneInsidePoint'))
        if row.get('zoneInsidePointSet') or any(point):
            out[f'geometry/{key}/zoneInsidePoint'] = point
    castellation = document.get('castellation') or {}
    for key, row in (castellation.get('excludePoints') or {}).items():
        out[f'castellation/excludePoints/{key}/point'] = _vector(
            row.get('point'))
    for key, row in (castellation.get('refinementSurfaces') or {}).items():
        point = _vector(row.get('zoneInsidePoint'))
        # DP-8088. Three zeros nobody typed carry the mark in some cases;
        # moved, they would become a point somewhere in the model.
        mode = row.get('zoneMode')
        if any(point) or (row.get('zoneInsidePointSet') and str(
                getattr(mode, 'value', mode)) == 'insidePoint'):
            out[f'castellation/refinementSurfaces/{key}/zoneInsidePoint'] = point
    return out


#: Where a pair of surfaces is kept, its two sides, and how it writes the
#: three parts of a vector: ``translationX`` or ``translation/x``.
PAIRS = (
    (('surfaceRelations',), ('ownerPatchUuid', 'neighbourPatchUuid'), '{}{}'),
    (('interfacePairs',), ('masterScopeToken', 'slaveScopeToken'), '{}{}'),
    (('gmsh', 'periodicPairs'), ('masterScopeToken', 'slaveScopeToken'),
     '{}/{}'),
)


def pairs(document):
    """``(path, row, (one side, the other), name of a vector's part)``."""
    for where, sides, form in PAIRS:
        table = document
        for part in where:
            table = (table or {}).get(part) or {}
        for key, row in table.items():
            yield ('/'.join((*where, str(key))), row,
                   tuple(str(row.get(side) or '') for side in sides), form)


def moved_pair(row, matrix, form) -> dict:
    """``{field: value}`` of a pair whose two sides both moved by *matrix*.

    The pair's own transform carries one side onto the other. After the move
    it is the same transform seen from the moved frame. A turn stays a turn
    only where the move keeps shapes; under a scale that differs by axis the
    pair is left as it is, and its check says whether it still holds.
    """
    matrix = np.asarray(matrix, float)
    linear, shift = matrix[:3, :3], matrix[:3, 3]
    kind = str(getattr(row.get('transform'), 'value', row.get('transform')) or '')

    def read(name):
        if form == '{}{}':
            return np.array([float(row.get(f'{name}{axis}') or 0.0)
                             for axis in 'XYZ'])
        return np.array(_vector(row.get(name)))

    def write(name, value):
        return {form.format(name, axis if form == '{}{}' else axis.lower()):
                float(part) for axis, part in zip('XYZ', value)}

    if kind.startswith('translat'):
        return write('translation', linear @ read('translation'))
    if kind.startswith('rotat'):
        if not keeps_shape(matrix):
            return {}
        axis = linear @ read('rotationAxis')
        length = np.linalg.norm(axis)
        out = {**write('rotationAxis', axis / length if length else axis),
               **write('rotationCentre', linear @ read('rotationCentre') + shift)}
        if mirrors(matrix):
            out['rotationAngleDegrees'] = -float(
                row.get('rotationAngleDegrees') or 0.0)
        return out
    if kind == 'affine':
        held = np.array([_vector(row.get(f'affineRow{axis}'))
                         for axis in 'XYZ'])
        turned = linear @ held @ np.linalg.inv(linear)
        out = write('translation', linear @ read('translation')
                    + shift - turned @ shift)
        for axis, values in zip('XYZ', turned):
            out.update(write(f'affineRow{axis}', values))
        return out
    return {}
