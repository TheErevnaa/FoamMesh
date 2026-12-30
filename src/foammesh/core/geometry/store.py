"""Persistent, headless geometry artifacts and diagnostics."""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import os
import re
import shutil
import threading
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from foammesh.core.format_registry import geometry_suffix_formats
from foammesh.core.quantities import agreeing, count_text
from foammesh.support.utils import own_file, replace_retrying

from .cad.formats import detect_format
from .diagnostics import assess
from .diagnostics import is_watertight
from .diagnostics.readiness import (
    RULES_VERSION, explain_conjugate, explain_touching_bodies)
from .diagnostics.report import score_for
from . import large_import, moves, removal
from .importers import SUPPORTED_SUFFIXES, import_surface
from .patches import cad_faces
from .transform import TransformOp, TransformStack

#: What a solid may be called inside a snappy `regions` dictionary or a
#: Gmsh physical group: a plain word. Anything else is rewritten.
_SOLID_WORD = re.compile(r'[^A-Za-z0-9_]+')
#: The ``solid`` line of a writer that was given no name.
_WRITERS_LINE = re.compile(r'(?i)visualization toolkit generated|ascii$')


CAD_SUFFIXES = frozenset(geometry_suffix_formats())

#: The finest grid the wrap's acceptance preview is meshed on (DP-640).
PREVIEW_RESOLUTION = 128


def ordered_entries(entries) -> list[dict]:
    """The geometry entries in a stable order, for every consumer of the set.

    DP-379. This used to be ``sorted(entries, key=... ['geometry_id'])``, and
    `geometry_id` is a fresh ``uuid4().hex`` minted by the store on every
    import. So the same two files, imported the same way twice, were handed to
    the mesher in whichever order the coin came down: the prepared `sources`
    list, the `index` each source is addressed by, and therefore the order the
    runner calls ``gmsh.merge`` in, all followed a random number.

    That was not cosmetic. Growing a boundary layer on `cube_a` of
    `two_cubes_two_files` refused with a node collision in every one of the
    nine runs where `cube_a` was merged first, and meshed in every one of the
    three where `cube_b` was, at one commit, one settings digest and one
    resolved layer patch. Which is to say the product answered the same
    question two different ways depending on a uuid.

    It is public, and it lives here beside ``uuid4()``, because two
    readers need the same answer: the prepared set the mesher is built
    from, and the boundary list the user reads. If they use different
    keys the panel says one thing and the mesher does another -- which
    is what DP-380 was, once DP-379 re-keyed only the first of them.

    The key is what a reader would name the sources by -- the display name --
    with the content fingerprint and then the id behind it, so two sources
    sharing a name still order stably and identically on every run. Import
    order does not enter it: importing the same pair the other way round now
    prepares the same set.
    """
    def key(entry):
        return (str(entry.get('name') or ''),
                str(entry.get('fingerprint') or ''),
                str(entry.get('geometry_id') or ''))

    return sorted(entries or (), key=key)


def is_cad_entry(entry) -> bool:
    """True while the solid model is still the geometry this entry means.

    An entry keeps its ``cad_artifact`` for provenance after a wrap or a
    feature-angle split, but from then on the surface beside it is what gets
    meshed, so the question 'is this CAD?' and the question 'was this CAD?'
    stopped having the same answer.
    """
    return bool(entry.get('cad_artifact')) and not entry.get('cad_superseded_by')


def flat_section_axis(entries) -> str | None:
    """The axis (``x``, ``y`` or ``z``) every import is flat along, or ``None``.

    CAD faces in one plane square to an axis are a section, which Gmsh meshes
    in 2D. Such a model encloses no volume, so it has no 3D mesh.
    """
    boxes = []
    for entry in entries or ():
        box = entry.get('bbox') or ()
        if not is_cad_entry(entry) or len(box) != 6:
            return None
        boxes.append([float(value) for value in box])
    if not boxes:
        return None
    low = [min(box[2 * at] for box in boxes) for at in range(3)]
    high = [max(box[2 * at + 1] for box in boxes) for at in range(3)]
    extents = [b - a for a, b in zip(low, high)]
    # A flat face is as thick as the rounding of its corners.
    flat = [at for at in range(3) if extents[at] <= 1e-6 * max(extents)]
    return 'xyz'[flat[0]] if len(flat) == 1 else None


#: The operation (and the ``cad_superseded_by`` mark) of the explicit
#: 'Convert CAD to surface' button on the Geometry step (Plan 42 SG22 Q1).
CONVERT_OPERATION = 'geometry.cad.convert_to_surface'

#: DP-7692. The mark of a solid whose shared walls were cut into interfaces.
SPLIT_OPERATION = 'geometry.split_interfaces'

#: DP-7010. The mark of a repair of a solid's triangles. The solid does not
#: have the repair, so the repaired surface is what both meshers read.
REPAIR_OPERATION = 'geometry.repair.apply'


#: DP-9346. What a repair that ran out of its time says.
REPAIR_STOPPED = ('The repair took too long and was stopped before it finished. '
                  'Nothing was changed. Close other programs and try again, or '
                  'choose fewer repairs.')


def _repair_time_spent(budget) -> bool:
    """DP-9346. Whether the whole repair has used up its time.

    Only the longest wait stops it. `budget.check_in` judged the time of all
    the checks before it against what one of them should cost, so a small
    surface was stopped before its first repair on a busy PC.
    """
    from .diagnostics.budget import BudgetPolicy

    return bool(budget.policy is BudgetPolicy.ABORT
                and budget.maximum_seconds > 0
                and budget.elapsed > budget.maximum_seconds)


def gmsh_mixed_sources_refusal(entries=(), new_sources=()) -> str | None:
    """Why Gmsh cannot mesh these sources together, or ``None``.

    DP-638 (field audit 0924 D-SH-04). The Gmsh job imports either solid
    models or triangulated surfaces, never both (``runner_v1.py``: "CAD and
    tessellated geometry cannot be mixed in one job"), and that was the first
    place a STEP beside an STL was refused -- after the whole case had been
    authored. ``entries`` are the store's records (a split or wrapped CAD
    entry counts as the surface it is meshed as, see :func:`is_cad_entry`);
    ``new_sources`` are files about to be imported.
    """
    cad, surfaces = [], []
    for entry in entries or ():
        name = str(entry.get('name') or entry.get('geometry_id') or '?')
        (cad if is_cad_entry(entry) else surfaces).append(name)
    for source in new_sources or ():
        path = Path(source)
        (cad if path.suffix.lower() in CAD_SUFFIXES else surfaces).append(
            path.name)
    if not cad or not surfaces:
        return None
    return ('Gmsh cannot mesh solid models (STEP/IGES/BREP) and surface '
            'meshes (STL/OBJ) in one case: {} {} CAD and {} {}. '
            'Import one kind only, press "Convert CAD to surface" on the '
            'Geometry step so the CAD is meshed as a surface, or use '
            'snappyHexMesh, which meshes both.').format(
                ', '.join(cad), 'is' if len(cad) == 1 else 'are',
                ', '.join(surfaces),
                'is a surface' if len(surfaces) == 1 else 'are surfaces')


def read_back_unit(entry) -> str:
    """The unit a re-read of this entry's stored CAD artifact comes back in.

    DP-08. This used to be the whole of ``entry['unit']``, whose comment
    claimed it was what the artifact is written in -- two different facts
    under one name, and the wrong one for a metre-declaring STEP whose
    artifact is a byte-for-byte copy of the metre-declaring file. They are
    recorded apart now: ``unit`` is the artifact's own unit and
    ``reader_unit`` is this one. Entries written before the split carry only
    ``unit``, and it held *this* value, so that is what they fall back to.
    """
    return str(entry.get('reader_unit') or entry.get('unit') or '')


def tessellation_params(values=None):
    """The deflection a CAD source is faceted at, from a mapping or params.

    F-10. One place turns what the user set into
    :class:`~foammesh.core.geometry.cad.TessellationParams`, so the panel,
    the facade operation and the store cannot disagree about what a missing
    field means: the dataclass default, which is what the fixed constant
    used to be.
    """
    from .cad import TessellationParams

    if values is None:
        return TessellationParams()
    if isinstance(values, TessellationParams):
        params = values
    else:
        fields = {field.name for field in dataclasses.fields(TessellationParams)}
        unknown = set(values) - fields
        if unknown:
            raise ValueError(
                f'unknown tessellation setting: {", ".join(sorted(unknown))}')
        params = TessellationParams(**{key: values[key] for key in values})
    params.validate()
    return params


def import_tessellation(values=None):
    """What an *import* facets a CAD source at: typed fields win.

    Plan 54 T1. A linear deflection nobody gave -- no ``tessellation`` at
    all, a mapping without ``linear_deflection``, or one that says ``None``
    -- is left ``None``, which the tessellator resolves from the part's own
    bounding-box diagonal (``SIZE_DEFLECTION_FRACTION``). Every other field
    keeps the dataclass default, as before. A ready
    :class:`~foammesh.core.geometry.cad.TessellationParams` is taken as
    typed, whole.
    """
    from .cad import TessellationParams

    if isinstance(values, TessellationParams):
        values.validate()
        return values
    values = dict(values or {})
    if values.get('linear_deflection') is None:
        values['linear_deflection'] = None
    return tessellation_params(values)


def facet_error_record(model, deviations_m, polydata=None, *,
                       revision: int = 1) -> dict:
    """Plan 54 T2. The facet error and triangle count of one tessellation.

    *deviations_m* is the largest chordal error of each CAD face in metres,
    in the order the tessellator numbered them (``face_order``); *model*
    names each face's patch. Per patch where the face is known, with the
    whole entry's largest beside it. *revision* says which revision of the
    entry these numbers describe, so a reader can tell a stale record.
    """
    deviations = [float(value) for value in deviations_m or ()]
    triangles: dict[int, int] = {}
    array = (polydata.GetCellData().GetArray('cadFaceId')
             if polydata is not None else None)
    if array is not None:
        for cell in range(polydata.GetNumberOfCells()):
            order = int(array.GetTuple1(cell))
            triangles[order] = triangles.get(order, 0) + 1
    by_patch, triangles_by_patch = {}, {}
    for body in getattr(model, 'bodies', ()) or ():
        for face in body.faces:
            order = int(getattr(face, 'face_order', -1))
            uuid = str(face.patch_uuid)
            if 0 <= order < len(deviations):
                by_patch[uuid] = deviations[order]
            if order in triangles:
                triangles_by_patch[uuid] = triangles[order]
    return {'revision': int(revision),
            'max_m': max(deviations) if deviations else None,
            'by_patch': by_patch,
            'triangles_by_patch': triangles_by_patch,
            'source': 'occt_measured' if deviations else 'unmeasured'}


def _mapped_faces(patch_map: dict):
    """``(patch uuid, healed face, counted)`` for every pair of a patch map.

    Patches merged onto one healed face all lie on it; *counted* is true only
    for the one that was kept, so a face's triangles are summed once.
    """
    for key in ('preserved', 'split'):
        for item in patch_map.get(key) or ():
            for face in item.get('new_face_ids') or ():
                yield str(item['patch_uuid']), int(face), True
    for item in patch_map.get('merged') or ():
        for uuid in item.get('patch_uuids') or ():
            yield (str(uuid), int(item['new_face_id']),
                   uuid == item.get('kept'))


def repaired_facet_error(report: dict, revision: int) -> dict:
    """DP-6854. :func:`facet_error_record` for a healed, re-faceted solid.

    The per-face numbers are in the healed solid's face order and the patch
    map names each patch's faces in that same order. A patch on several faces
    has the largest of their errors and the sum of their triangles; a patch
    the repair lost has no row, and reads the whole solid's error.
    """
    facets = report.get('retessellation') or {}
    errors = facets.get('per_face_error_m') or []
    triangles = facets.get('per_face_triangles') or {}
    by_patch, triangles_by_patch = {}, {}
    for uuid, face, counted in _mapped_faces(report.get('patch_map') or {}):
        if face < len(errors):
            by_patch[uuid] = max(by_patch.get(uuid, 0.0), float(errors[face]))
        if counted and str(face) in triangles:
            triangles_by_patch[uuid] = (triangles_by_patch.get(uuid, 0)
                                        + int(triangles[str(face)]))
    largest = facets.get('max_facet_error_m')
    return {'revision': int(revision), 'max_m': largest,
            'by_patch': by_patch, 'triangles_by_patch': triangles_by_patch,
            'source': 'unmeasured' if largest is None else 'occt_measured'}


#: DP-8060. A name FoamMesh gave a face that had none.
_NUMBERED_FACE = re.compile(r'^(?:face|repair_fill_)\d+(?:_\d+)?$')


def wanted_boundaries(entry: dict, wanted=()) -> dict:
    """``{name: face numbers}`` of the boundaries a repair may not take away.

    DP-8060. One that has a name, and one whose id is in *wanted*, because the
    project says what it is for.
    """
    table, wanted = cad_faces.patch_faces(entry) or {}, set(wanted)
    found = {}
    for patch in entry.get('patches') or ():
        members = patch.get('members') or [patch]
        ids = {str(item.get('patch_uuid')) for item in (patch, *members)}
        name = str(patch.get('name') or '')
        faces = [face for uuid in ids for face in table.get(uuid) or ()]
        if faces and (ids & wanted or not _NUMBERED_FACE.match(name)):
            found[name] = faces
    return found


def small_faces_report(entry: dict, healing: list, patch_map: dict) -> dict:
    """What *Remove faces too small to mesh* did, or ``{}`` if it did not run.

    DP-8060. ``text`` says it in a sentence, with its lengths in metres:
    the faces that go, or that none is small enough, and what is kept.
    """
    ran = [item for item in healing
           if item['action'] == 'cad.remove_small_faces'
           and item['status'] != 'failed']
    if not ran:
        return {}
    tolerance = float(ran[0]['metrics']['tolerance'])
    names = {str(member.get('patch_uuid')): str(
        member.get('name') or patch.get('name') or '')
        for patch in entry.get('patches') or ()
        for member in patch.get('members') or [patch]}
    removed = [{'patch_uuid': str(item['patch_uuid']),
                'name': names.get(str(item['patch_uuid']), '')}
               for item in patch_map.get('lost') or ()
               ] if any(item['status'] == 'applied' for item in ran) else []
    kept = sorted({name for item in ran
                   for name in item['metrics'].get('wanted') or ()})
    whole = sum(bool(item['metrics'].get('not_whole')) for item in ran)

    def named(items) -> str:
        shown = ', '.join(items[:6])
        return shown if len(items) <= 6 else f'{shown} and {len(items) - 6} more'

    size = f'the tolerance of {tolerance:.4g} m'
    said = []
    if removed:
        said.append(f"Takes away {count_text(len(removed), 'face')} narrower "
                    f"than {size}: {named([item['name'] for item in removed])}.")
    if kept:
        said.append(
            f"Keeps {named(kept)}, which {agreeing(len(kept), 'is', 'are')} "
            f'narrower than {size}, because a boundary with a name or a type '
            'of its own is never removed.')
        # DP-8115. Said only where that part has other small faces, and the
        # smaller tolerance only where one takes them away.
        others, fewer = (sum(int(item['metrics'].get(key) or 0)
                             for item in ran) for key in ('others', 'smaller'))
        if others:
            said.append(
                f"{count_text(others, 'other small face')} of the same part "
                f"{agreeing(others, 'stays', 'stay')} too"
                + ('.' if not fewer else '; a smaller tolerance can remove '
                   + (agreeing(others, 'it', 'them') if fewer == others
                      else f'{fewer} of them') + '.'))
    if whole:
        said.append(
            f"{count_text(whole, 'part')} {agreeing(whole, 'keeps', 'keep')} "
            f'every face, because without those narrower than {size} it would '
            'not stay whole.')
    if not said:
        said.append(f'No face is narrower than {size}, so none is removed. '
                    'A larger tolerance removes larger faces.')
    return {'tolerance': tolerance, 'removed': removed, 'kept': kept,
            'parts_kept': whole, 'text': ' '.join(said)}


def patches_by_face(entry: dict) -> list[dict]:
    """The patch on each face of the entry's stored solid, by face number.

    The patch records stand in body order, which is not the face order when a
    file holds loose faces beside its solids. Patches merged by hand answer
    with their members.
    """
    table = cad_faces.patch_faces(entry)
    if table is None:
        return [member for patch in entry.get('patches') or ()
                for member in patch.get('members') or [patch]]
    owner = {face: uuid for uuid, faces in table.items() for face in faces}
    return [{'patch_uuid': owner.get(face)}
            for face in range(max(owner, default=-1) + 1)]


def bound_to_repair(entry: dict, patch_map: dict) -> dict:
    """DP-6993. The entry's patches and regions once a CAD repair renumbered
    its faces.

    Each patch names the healed face the patch map gives it. One the repair
    took away names none, and a face the repair added gets a patch of its
    own, so every face of the healed solid belongs to a patch.
    """
    table: dict[str, list] = {}
    for uuid, face, counted in _mapped_faces(patch_map):
        faces = table.setdefault(uuid, [])
        if counted and face not in faces:
            faces.append(face)
    for item in patch_map.get('lost') or ():
        table.setdefault(str(item['patch_uuid']), [])
    numbers = patch_map.get('gmsh_faces') or {}
    patches = cad_faces.bind(entry.get('patches'), table, numbers)
    added = cad_faces.created(patch_map.get('created'), patches, uuid4, numbers)
    regions = [dict(item) for item in entry.get('regions') or ()]
    if added and len(regions) == 1:
        regions[0]['boundary_patch_uuids'] = [
            *(regions[0].get('boundary_patch_uuids') or ()),
            *(record['patch_uuid'] for record in added)]
    return {'patches': [*patches, *added], 'regions': regions}


def stored_tessellation(entry) -> dict:
    """The deflection *entry* was faceted at, with the linear one in metres.

    DP-520. ``TessellationParams.linear_deflection`` is in metres now. An
    entry written before that carries no ``tessellation_unit``, and its
    number was applied raw to the shape the reader handed back -- which for
    a STEP or IGES is millimetres -- so it is converted from
    :func:`read_back_unit` here, once, for every reader of the record.
    """
    values = dict((entry or {}).get('tessellation') or {})
    if (not values or (entry or {}).get('tessellation_unit') == 'm'
            or values.get('relative') or 'linear_deflection' not in values):
        return values
    factor = GeometryArtifactStore._unit_factor(read_back_unit(entry))
    values['linear_deflection'] = float(values['linear_deflection']) * factor
    return values


#: Plan 54 T4. Where a CAD entry's deflection came from when the body carries
#: its own (``tessellation_override``); beside T1's ``size`` and ``typed``.
DEFLECTION_OVERRIDE = 'override'


def tessellation_override(entry) -> dict | None:
    """Plan 54 T4. The body's own deflection, or ``None`` if it has none.

    ``{'linear_deflection_m': float, 'angular_deflection_deg': float}``,
    absolute and in metres. It wins over the size-aware first deflection
    (T1) and over the deflection on the CAD tessellation panel: anything that
    re-facets every body at once leaves a body that carries one alone.
    """
    record = (entry or {}).get('tessellation_override')
    if not isinstance(record, dict):
        return None
    try:
        linear = float(record.get('linear_deflection_m'))
    except (TypeError, ValueError):
        return None
    if not linear > 0:
        return None
    angular = record.get('angular_deflection_deg')
    try:
        angular = None if angular is None else float(angular)
    except (TypeError, ValueError):
        angular = None
    return {'linear_deflection_m': linear, 'angular_deflection_deg': angular}


#: DP-6930. What a CAD entry says about the solid and the facets it holds now.
#: Every revision records its own, and :meth:`GeometryArtifactStore.rollback`
#: puts them back beside the files they describe.
CAD_REVISION_KEYS = (
    'unit', 'reader_unit', 'cad_unit_factor', 'tessellation',
    'tessellation_unit', 'tessellation_source', 'tessellation_override',
    'facet_error',
    # DP-6991. Whether the solid or the surface made from it is meshed.
    'cad_superseded_by', 'converted_from_cad', 'cad_face_map',
    # DP-6994. Where Gmsh counts the solid's faces, as `cad_faces` reads it.
    'gmsh_faces',
    # DP-7733, DP-7734. How many entities Gmsh reads from the solid, and
    # the repair that last numbered each dimension anew
    # (`gmsh.picked_bodies`).
    'entity_counts', 'numbered_by')


def _same_source(left, right) -> bool:
    try:
        return (os.path.normcase(os.path.abspath(str(left)))
                == os.path.normcase(os.path.abspath(str(right))))
    except (TypeError, ValueError):
        return False


def override_after_repair(entry: dict, plan: dict, params) -> tuple:
    """Plan 54 T4. The override and deflection source after a CAD repair.

    *params* is what the healed solid was faceted at. A ``cad.retessellate``
    action may say ``override``: true makes the deflection used the body's
    own, false clears it. Without the flag, a body that carries an override
    keeps one -- re-faceting that body alone at a stated deflection moves
    it there (T3's "re-tessellate to match" on an overridden body), and a
    linear deflection stated as ``None`` (from the part's size) clears it.
    Returns ``(override or None, tessellation_source)``.
    """
    retessellate = [dict(item.get('params') or {})
                    for item in plan.get('actions', ())
                    if item.get('action') == 'cad.retessellate']
    flag = next((bool(item['override']) for item in retessellate
                 if item.get('override') is not None), None)
    stated = any(item.get('linear_deflection') is not None
                 for item in retessellate)
    from_size = any('linear_deflection' in item
                    and item['linear_deflection'] is None
                    for item in retessellate)
    current = tessellation_override(entry)
    used = None
    if params is not None and not getattr(params, 'relative', False):
        used = {'linear_deflection_m': float(params.linear_deflection),
                'angular_deflection_deg': float(params.angular_deflection_deg)}
    if flag is True and used is not None:
        return used, DEFLECTION_OVERRIDE
    keep = flag is None and current is not None and not from_size
    if keep:
        return (used or current), DEFLECTION_OVERRIDE
    if stated:
        return None, 'typed'
    if from_size:
        return None, 'size'
    previous = entry.get('tessellation_source', 'typed')
    return None, ('typed' if previous == DEFLECTION_OVERRIDE else previous)


def _scaled_shape(shape, factor: float):
    """*shape* scaled about the origin by *factor*. Requires OCCT."""
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCC.Core.gp import gp_Trsf

    transform = gp_Trsf()
    transform.SetScaleFactor(float(factor))
    return BRepBuilderAPI_Transform(shape, transform, True).Shape()


def _facets_in_metres(shape, params, unit_factor: float) -> tuple:
    """``(facets, params, facet errors)`` of *shape*, all in metres.

    DP-8122. OCCT takes two points closer than 1e-7 of the shape's unit for
    one. In metres that is a step a part may well have, and its facets came
    out open there. So a solid is faceted in millimetres, as an import does,
    and the facets are put in metres. *params* comes back with the deflection
    that was used.
    """
    from .cad.tessellate import deviations_of, resolve_params, tessellate
    from .units import scale_polydata

    if unit_factor == 1.0:
        unit_factor = 1e-3
        shape = _scaled_shape(shape, 1.0 / unit_factor)
    params = resolve_params(shape, params, unit_factor)
    facets = tessellate(shape, params, unit_factor=unit_factor)
    return (scale_polydata(facets, unit_factor), params,
            [value * unit_factor for value in deviations_of(facets)])


def _opened_part(before_shape, before, after_shape, after) -> int | None:
    """The first solid whose triangles closed before and are open after.

    DP-8122. *before* and *after* are the facets of the two shapes, with the
    ``cadFaceId`` of every triangle. A repair may close a part, never open it.
    ``None`` when every part is as closed as it was.
    """
    from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer

    from .cad.surface_split import FACE_ID_ARRAY
    from .diagnostics.checks import _edge_use_census

    def closed(shape, surface) -> list[bool]:
        ids = surface.GetCellData().GetArray(FACE_ID_ARRAY)
        if ids is None:
            return []
        solids, first = [], 0
        explorer = TopExp_Explorer(shape, TopAbs_SOLID)
        while explorer.More():
            faces, end = TopExp_Explorer(explorer.Current(), TopAbs_FACE), first
            while faces.More():
                end += 1
                faces.Next()
            solids.append(range(first, end))
            first = end
            explorer.Next()
        owner = {face: index for index, faces in enumerate(solids)
                 for face in faces}
        cells = [[] for _ in solids]
        for cell_id in range(surface.GetNumberOfCells()):
            part = owner.get(int(ids.GetTuple1(cell_id)))
            if part is not None:
                cells[part].append(cell_id)
        return [bool(own) and all(used == 2 for used in _edge_use_census(
            surface, own).values()) for own in cells]

    was, now = closed(before_shape, before), closed(after_shape, after)
    if len(was) != len(now):
        return None
    return next((index for index, (one, other) in enumerate(zip(was, now))
                 if one and not other), None)




NO_EFFECT = ('repair_no_effect: no selected repair changed the surface, '
             'so no revision was written')


def _surface_changed(before, after) -> bool:
    """Whether two surfaces differ in points or triangles (DP-487)."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if (before.GetNumberOfPoints() != after.GetNumberOfPoints() or
            before.GetNumberOfCells() != after.GetNumberOfCells()):
        return True
    if before.GetNumberOfPoints():
        if not np.array_equal(vtk_to_numpy(before.GetPoints().GetData()),
                              vtk_to_numpy(after.GetPoints().GetData())):
            return True
    return not np.array_equal(
        vtk_to_numpy(before.GetPolys().GetConnectivityArray()),
        vtk_to_numpy(after.GetPolys().GetConnectivityArray()))


def _triangle_normal(a, b, c) -> tuple[float, float, float]:
    """Unit normal of a triangle, or a zero normal for a degenerate one."""
    ab = tuple(b[index] - a[index] for index in range(3))
    ac = tuple(c[index] - a[index] for index in range(3))
    normal = (ab[1] * ac[2] - ab[2] * ac[1],
              ab[2] * ac[0] - ab[0] * ac[2],
              ab[0] * ac[1] - ab[1] * ac[0])
    length = math.sqrt(sum(value * value for value in normal))
    if length == 0.0:
        return (0.0, 0.0, 0.0)
    return tuple(value / length for value in normal)


def _split_patch_names(regions, region_solids: dict, base: str) -> list:
    """Names for the pieces a feature-angle split produced.

    A source solid that yielded exactly one region keeps its own name; one
    that yielded several numbers them `<solid>_1`, `<solid>_2`; a region with
    no source solid falls back to `<base>_<n>`, which is what every split
    produced before R108.
    """
    proposed = [region_solids.get(int(region.face_id)) for region in regions]
    seen = {}
    for name in proposed:
        if name:
            seen[name] = seen.get(name, 0) + 1
    used = {}
    out = []
    for position, name in enumerate(proposed):
        if not name:
            out.append(f'{base}_{position + 1}')
        elif seen[name] == 1:
            out.append(name)
        else:
            used[name] = used.get(name, 0) + 1
            # DP-7410. `inlet` cut in two beside a boundary called `inlet_1`.
            while f'{name}_{used[name]}' in seen or f'{name}_{used[name]}' in out:
                used[name] += 1
            out.append(f'{name}_{used[name]}')
    return out


#: A solid block the artifact writer named after a CAD face. The number is
#: the ``cadFaceId`` its triangles carry (DP-396).
_FACE_BLOCK = re.compile(r'face(\d+)$')


def region_cell_ids(entry: dict, polydata) -> dict:
    """Region name -> the ids of the surface cells that bound it.

    DP-396. The store already knows a CAD assembly's structure -- one region
    record per solid, each naming the patches that bound it, each patch naming
    the ``face<N>`` solid block its triangles were written as -- and the
    surface carries the matching ``cadFaceId`` on every cell. Following that
    chain is all it takes to ask each region separately whether it closes,
    which is the question a mesher is actually asking.

    Cell *ids into the parent surface* are what is returned, not extracted
    sub-surfaces: the triangles of one region have to keep the merged
    surface's point numbering or the seams between its own faces read as
    holes.

    An empty dict when anything in the chain does not line up -- fewer than
    two regions, a patch with no solid name, a name no block has, a region
    with no cells, no ``cadFaceId`` at all. Nothing downstream may soften a
    verdict on a mapping that was guessed, so a mapping that cannot be made
    is reported as no mapping rather than as a partial one.
    """
    from collections import defaultdict

    from .cad.surface_split import FACE_ID_ARRAY

    regions = list(entry.get('regions') or ())
    if len(regions) < 2:
        return {}
    array = polydata.GetCellData().GetArray(FACE_ID_ARRAY)
    if array is None:
        return {}

    solids_of_patch: dict[str, list[str]] = {}
    # DP-6719. A merged patch may hold faces of several solids (FoamCAD's
    # one `walls` surface over both solids of a duct): each region takes
    # only the members of its own solid, or its shell is the other solid's
    # walls too and never closes.
    body_of_solid: dict[str, int] = {}
    for patch in entry.get('patches') or ():
        uuid = patch.get('patch_uuid')
        # DP-8122. A surface a repair took away bounds nothing. Its record
        # still says the name the import gave its face, which is the name of
        # another face now, and the triangles of that one were taken twice.
        if not uuid or patch.get('no_faces'):
            continue
        refs = patch.get('source_refs') or (
            [patch['source_ref']] if patch.get('source_ref') else [])
        names = [str(ref.get('original_name') or ref.get('xde_name') or '')
                 for ref in refs]
        if not names or not all(names):
            return {}
        solids_of_patch[str(uuid)] = names
        for name, ref in zip(names, refs):
            if isinstance(ref.get('body_index'), int):
                body_of_solid[name] = ref['body_index']

    names_in_file = sorted(
        {name for names in solids_of_patch.values() for name in names})
    numbered = [_FACE_BLOCK.match(name) for name in names_in_file]
    if not names_in_file or not all(numbered):
        # The blocks were not written as ``face<N>``, so nothing ties a patch
        # to a ``cadFaceId``; their order in the file would only be a guess.
        return {}
    id_of_solid = {name: int(match.group(1))
                   for name, match in zip(names_in_file, numbered)}

    cells_of_face: dict[int, list[int]] = defaultdict(list)
    for cell_id in range(polydata.GetNumberOfCells()):
        cells_of_face[int(array.GetTuple1(cell_id))].append(cell_id)

    out: dict[str, list[int]] = {}
    for region in regions:
        cells: list[int] = []
        own = (region.get('source_ref') or {}).get('body_index')
        for uuid in region.get('boundary_patch_uuids') or ():
            solids = solids_of_patch.get(str(uuid), ())
            if isinstance(own, int) and len(solids) > 1:
                mine = [solid for solid in solids
                        if body_of_solid.get(solid) == own]
                solids = mine or solids
            for solid in solids:
                face_id = id_of_solid.get(solid)
                if face_id is None or face_id not in cells_of_face:
                    return {}
                cells.extend(cells_of_face[face_id])
        if not cells:
            return {}
        name = str(region.get('name') or region.get('region_uuid'))
        # DP-7990. Two parts of an older case may have one name.
        out[f"{name} {region.get('region_uuid')}" if name in out
            else name] = cells
    return out


def _encloses(outer, inner) -> bool:
    """True when box ``outer`` strictly contains box ``inner`` (xmin,xmax,...)."""
    try:
        return all(float(outer[2 * i]) < float(inner[2 * i])
                   and float(inner[2 * i + 1]) < float(outer[2 * i + 1])
                   for i in range(3))
    except (TypeError, ValueError, IndexError):
        return False


def _closed_geometry_round(reports, entries, carried):
    """What gives the closed geometry that encloses a report, or ``None``."""
    known = {item['geometry_id']: item for item in list(carried) + list(reports)}
    closed = {}
    for entry in entries:
        seen = known.get(entry['geometry_id']) or entry
        diagnostics = seen.get('diagnostics') or {}
        if diagnostics.get('watertight') and entry.get('bbox'):
            closed[entry['geometry_id']] = entry

    def round_it(report):
        box = report.get('bbox')
        return next((entry for key, entry in closed.items()
                     if key != report['geometry_id'] and box
                     and _encloses(entry['bbox'], box)), None)
    return round_it


def _wraps_in_an_outer_domain(reports, entries, carried, engine,
                              outer_domain) -> list[dict]:
    """DP-8966. In an outer domain a wrap that went inside only warns.

    There the fluid on both sides of an open sheet can be meant: a car shell
    with an open underside, a hood, a duct in the open air. The domain is the
    case's own (*outer_domain*) or a closed geometry round this one. Graded
    after the cache, which cannot see either.
    """
    from .diagnostics.checks import Severity
    from .wrap_leak import KIND, sentence

    round_it = _closed_geometry_round(reports, entries, carried)
    result = []
    for report in reports:
        findings = (report.get('diagnostics') or {}).get('findings') or []
        if (any(item.get('kind') == KIND for item in findings)
                and (outer_domain or round_it(report) is not None)):
            report = _regraded(report, [
                dict(item, severity=Severity.WARNING.value,
                     message=sentence(item['details'], outer_domain=True))
                if item.get('kind') == KIND else item
                for item in findings], engine)
        result.append(report)
    return result


def _excuse_enclosed_seeds(reports, entries, carried, engine) -> list[dict]:
    """DP-660. A closed body inside another closed geometry needs no seed.

    The fluid of an external case lies between the body and the farfield
    around it; the body's own inside is solid and is never meshed, so
    finding no probe point inside thin fins is not a fault of the geometry.
    The body is excused only while an enclosing *closed* geometry exists: a
    body standing alone is its own domain and is still asked.
    """
    from .diagnostics.checks import Finding, Severity
    from .diagnostics.readiness import classify

    round_it = _closed_geometry_round(reports, entries, carried)
    result = []
    for report in reports:
        diagnostics = report.get('diagnostics') or {}
        findings = diagnostics.get('findings') or []
        seed = next((item for item in findings
                     if item.get('kind') == 'fluid_seed'
                     # DP-8958: or one that only the search came to.
                     and (item.get('severity') == Severity.ERROR.value
                          and item.get('count')
                          or (item.get('details') or {}).get('searched'))),
                    None)
        outer = round_it(report)
        if seed is None or outer is None:
            result.append(report)
            continue
        name = outer.get('name') or Path(str(outer.get('artifact', ''))).stem
        excused = dict(seed, count=0, severity=Severity.INFO.value,
                       evaluated=False, locations=[],
                       message=('Interior seed not needed: this body sits '
                                f'inside {name}, so the fluid is around it, '
                                'not in it.'),
                       details=dict(seed.get('details') or {},
                                    working_seed=None,
                                    enclosed_by=outer['geometry_id']))
        graded = [excused if item is seed else item for item in findings]
        objects = [Finding(
            item['kind'], int(item.get('count') or 0),
            Severity(item['severity']), item.get('message', ''),
            tuple(tuple(point) for point in item.get('locations') or ()),
            item.get('characteristic_size'), item.get('characteristic_unit'),
            tuple(item.get('repairable_by') or ()),
            item.get('engine_impact'), item.get('evaluated', True),
            item.get('details')) for item in graded]
        readiness = classify(objects, cell_count=int(report.get('cells') or 1),
                             engine=engine)
        result.append({**report, 'diagnostics': {
            **diagnostics, 'findings': graded,
            'readiness': readiness.to_dict(),
            'score': score_for(objects,
                               watertight=bool(diagnostics.get('watertight')))}})
    return result


#: DP-6109: content fingerprint -> that artifact's open edges.
_OPEN_EDGE_CACHE: dict = {}


def _open_edges(entry) -> frozenset:
    """The edges *entry*'s surface uses once, each as its two end points."""
    try:
        fingerprint = GeometryArtifactStore.entry_fingerprint(entry)
    except (OSError, KeyError, TypeError):
        return frozenset()
    cached = _OPEN_EDGE_CACHE.get(fingerprint)
    if cached is not None:
        return cached
    from vtkmodules.vtkFiltersCore import vtkFeatureEdges

    polydata = import_surface(entry['artifact']).surfaces[0].polydata
    edges = vtkFeatureEdges()
    edges.SetInputData(polydata)
    edges.BoundaryEdgesOn()
    edges.FeatureEdgesOff()
    edges.NonManifoldEdgesOff()
    edges.ManifoldEdgesOff()
    edges.Update()
    output = edges.GetOutput()
    points = output.GetPoints()
    found = set()
    for cell in range(output.GetNumberOfCells()):
        ids = output.GetCell(cell).GetPointIds()
        if ids.GetNumberOfIds() != 2:
            continue
        ends = (tuple(round(value, 7) for value in points.GetPoint(ids.GetId(0))),
                tuple(round(value, 7) for value in points.GetPoint(ids.GetId(1))))
        found.add(frozenset(ends))
    value = frozenset(found)
    if len(_OPEN_EDGE_CACHE) >= _FINGERPRINT_CACHE_LIMIT:
        _OPEN_EDGE_CACHE.clear()
    _OPEN_EDGE_CACHE[fingerprint] = value
    return value


def _flag_overlapping_bodies(reports, entries, carried, engine,
                             joined=()) -> list[dict]:
    """DP-6133. Two closed bodies that share volume are a fault of the pair.

    Each geometry is graded alone, so a cylinder standing in a channel with
    its caps flush to the floor and roof came out as two clean geometries and
    only the volume mesher found out ("the surface mesh crosses itself").
    The pair is named on both, with the repair, before anything is generated.
    Touching bodies and a body strictly inside another are not reported.

    *joined* is the pairs of geometries the case states are the two sides of
    one region interface, measured to lie on each other
    (``surface_intent.interface_geometry_pairs``): the
    cavity of one body and the skin of the body that fills it are the same
    closed surface, given once for each, and are not two bodies. Every other
    pair -- the same file imported twice with no relation among them -- is
    reported as before.
    """
    from .body_overlap import entry_label
    from .diagnostics.checks import Finding, Severity
    from .diagnostics.readiness import classify

    known = {item['geometry_id']: item for item in list(carried) + list(reports)}
    bodies, labels = {}, {}
    for entry in entries:
        seen = known.get(entry['geometry_id']) or entry
        if not (seen.get('diagnostics') or {}).get('watertight'):
            continue
        if len(entry.get('regions') or ()) > 1 or entry.get('cad_artifact'):
            continue
        try:
            bodies[entry['geometry_id']] = (
                GeometryArtifactStore.entry_fingerprint(entry),
                entry['artifact'])
        except (OSError, KeyError, TypeError, ValueError):
            continue
        labels[entry['geometry_id']] = entry_label(entry)
    # DP-7973. The surfaces are read only for a comparison that is new: one
    # body has nothing to share volume with, and a pair compared before has
    # its answer. Reading them took 11.5 s for two million triangles.
    if len(bodies) < 2:
        return reports

    def key_of(prints):
        return tuple(sorted((identity, prints[identity][0])
                            for identity in prints))

    compared = _OVERLAP_CACHE.get(key_of(bodies))
    if compared is None:
        from .large_import import overlapping

        read, *compared = overlapping(
            {identity: artifact
             for identity, (_print, artifact) in bodies.items()})
        if len(read) < 2:
            return reports
        if len(_OVERLAP_CACHE) > 16:
            _OVERLAP_CACHE.clear()
        _OVERLAP_CACHE[key_of({identity: bodies[identity]
                               for identity in read})] = compared
    joined = {frozenset(pair) for pair in joined or ()}
    pairs, unchecked = ([pair for pair in found if frozenset(pair) not in joined]
                        for found in compared)
    if not pairs and not unchecked:
        return reports

    def partners(found, identity):
        return sorted(({*pair} - {identity}).pop()
                      for pair in found if identity in pair)

    result = []
    for report in reports:
        mine = partners(pairs, report['geometry_id'])
        unsure = [] if mine else partners(unchecked, report['geometry_id'])
        if not mine and not unsure:
            result.append(report)
            continue
        names = ', '.join(sorted(labels[item] for item in mine or unsure))
        # DP-8386. A pair that could not be compared is not called clean.
        finding = Finding(
            'overlapping_bodies', 0, Severity.WARNING,
            f'Not evaluated: whether {labels[report["geometry_id"]]} occupies '
            f'the same space as {names} took too long to find out. Please '
            'check in the view that the bodies only touch, or that one lies '
            'wholly inside the other.',
            evaluated=False,
            details={'not_compared_with': unsure}) if unsure else Finding(
            'overlapping_bodies', len(mine), Severity.ERROR,
            f'{labels[report["geometry_id"]]} occupies the same space as '
            f'{names}; the mesher cannot join shells that pass through each '
            'other. Cut the one body out of the other, or shorten it so the '
            'two only touch or one lies wholly inside.',
            engine_impact={
                'gmsh': 'The surface mesh crosses itself and the volume mesh is refused.',
                'snappy': 'The overlapping part is meshed twice or left out.'},
            details={'with': mine})
        diagnostics = report.get('diagnostics') or {}
        findings = list(diagnostics.get('findings') or [])
        findings.append(dataclasses.asdict(finding)
                        | {'severity': finding.severity.value})
        objects = [Finding(
            item['kind'], int(item.get('count') or 0), Severity(item['severity']),
            item.get('message', ''),
            tuple(tuple(point) for point in item.get('locations') or ()),
            item.get('characteristic_size'), item.get('characteristic_unit'),
            tuple(item.get('repairable_by') or ()), item.get('engine_impact'),
            item.get('evaluated', True), item.get('details')) for item in findings]
        readiness = classify(objects, cell_count=int(report.get('cells') or 1),
                             engine=engine)
        result.append({**report, 'diagnostics': {
            **diagnostics, 'findings': findings,
            'readiness': readiness.to_dict(),
            'score': score_for(objects,
                               watertight=bool(diagnostics.get('watertight')))}})
    return result


#: DP-6133: the fingerprints of the bodies compared -> the pairs that overlap,
#: and those that could not be compared (DP-8386).
_OVERLAP_CACHE: dict = {}


#: DP-8389. The one repair that could take an interface away, and its refusal.
DROP_FRAGMENTS = 'tess.drop_fragments'
INTERFACE_STAYS = ('this surface is the interface between two bodies; no part '
                   'of it is a stray fragment')


def _seam_edge(one, other) -> frozenset:
    return frozenset(tuple(round(float(value), 7) for value in point)
                     for point in (one, other))


#: DP-8268: (fingerprint, the regions as recorded) -> `_region_rims`.
_RIM_CACHE: dict = {}


def _region_rims(entry) -> dict:
    """``{region name: its open edges}`` of an entry of several bodies.

    ``None`` for a region with an edge of more than two triangles, which no
    interface closes. Empty where nothing ties a region to its triangles.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if len(entry.get('regions') or ()) < 2:
        return {}
    key = (GeometryArtifactStore.entry_fingerprint(entry), json.dumps(
        [entry.get('regions'), entry.get('patches')], sort_keys=True,
        default=str))
    if key in _RIM_CACHE:
        return _RIM_CACHE[key]
    polydata = import_surface(entry['artifact']).surfaces[0].polydata
    points = vtk_to_numpy(polydata.GetPoints().GetData())
    corners = vtk_to_numpy(
        polydata.GetPolys().GetConnectivityArray()).reshape(-1, 3)
    rims = {}
    for name, cells in region_cell_ids(entry, polydata).items():
        own = corners[np.asarray(cells, dtype=np.int64)]
        edges, uses = np.unique(np.sort(np.concatenate(
            [own[:, [0, 1]], own[:, [1, 2]], own[:, [2, 0]]]), axis=1),
            axis=0, return_counts=True)
        rims[name] = None if (uses > 2).any() else frozenset(
            _seam_edge(points[one], points[other])
            for one, other in edges[uses == 1])
    if len(_RIM_CACHE) >= _FINGERPRINT_CACHE_LIMIT:
        _RIM_CACHE.clear()
    _RIM_CACHE[key] = rims
    return rims


def _closed_by(rim, sheets) -> bool:
    """Whether some of the open *sheets* together have exactly the edge *rim*.

    Two sheets of one body can meet in an edge, which is then an edge of both
    and no edge of what is left of the body: the edges are summed, each one
    twice there being gone.
    """
    if not rim:
        return rim is not None
    numbers: dict = {}

    def bits(edges) -> int:
        return sum(1 << numbers.setdefault(edge, len(numbers))
                   for edge in edges)

    basis: dict = {}

    def left(value) -> int:
        while value:
            lead = basis.get(value.bit_length())
            if lead is None:
                break
            value ^= lead
        return value

    for sheet in sheets:
        value = left(bits(sheet))
        if value:
            basis[value.bit_length()] = value
    return not left(bits(rim))


def _regions_closed_by_interfaces(finding: dict, rims: dict,
                                  sheets: list) -> dict:
    """DP-8268. ``open_region_shells`` with the interfaces taken in.

    The pairing takes the wall two bodies share out of both and keeps it as a
    geometry of its own, so each body lacks that wall in its own file.
    """
    still = sorted(name for name, rim in rims.items()
                   if not _closed_by(rim, sheets))
    details = dict(finding.get('details') or {})
    details['closed_by_interfaces'] = sorted(set(rims) - set(still))
    if still:
        return dict(finding, count=len(still), details=details, message=(
            f'{count_text(len(still), "region")} does not bound a volume: '
            f'{", ".join(still)}.'))
    return dict(
        finding, count=0, severity='ok', repairable_by=[], details=details,
        message=f'Each of the {len(rims)} regions bounds a volume together '
                'with the interfaces cut out of it.')


def _edges_of_bodies(entry, wanted, bodies) -> set:
    """The edges of *wanted* that some triangle of *bodies* has.

    DP-8389. The bodies of one STL are one surface. With the wall two of them
    share cut out, its rim is used once by each of the two, so it is no open
    edge of that surface, and the wall was called open: "Repairable", with a
    repair ticked that took the wall away.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if not wanted:
        return set()
    ends = np.array(sorted({point for edge in wanted for point in edge}))
    found = set()
    for body in bodies:
        polydata = import_surface(body['artifact']).surfaces[0].polydata
        points = np.round(vtk_to_numpy(
            polydata.GetPoints().GetData()).astype(float), 7)
        near = np.isin(points[:, 0], ends[:, 0])
        near &= np.isin(points[:, 1], ends[:, 1])
        near &= np.isin(points[:, 2], ends[:, 2])
        corners = vtk_to_numpy(
            polydata.GetPolys().GetConnectivityArray()).reshape(-1, 3)
        pairs = np.concatenate([corners[:, [0, 1]], corners[:, [1, 2]],
                                corners[:, [2, 0]]])
        for one, other in pairs[near[pairs].all(axis=1)]:
            edge = _seam_edge(points[one], points[other])
            if edge in wanted:
                found.add(edge)
    return found


def surface_of(entry):
    """The surface of *entry*. One whose file named no piece is marked so for
    as long as nobody has given a piece another name (DP-9466)."""
    polydata = import_surface(entry['artifact']).surfaces[0].polydata
    mark_unnamed_pieces(polydata, entry)
    return polydata


def mark_unnamed_pieces(polydata, entry) -> None:
    from .diagnostics.checks import UNNAMED_PIECES

    marks = getattr(polydata, 'GetFieldData', lambda: None)()
    if marks is None:
        return
    marks.RemoveArray(UNNAMED_PIECES)
    given = set(entry.get('unnamed_pieces') or ())
    if given and given.issuperset(
            str(patch.get('name')) for patch in entry.get('patches') or ()):
        from vtkmodules.vtkCommonCore import vtkIntArray
        mark = vtkIntArray()
        mark.SetName(UNNAMED_PIECES)
        marks.AddArray(mark)


def _stray_fragments(entry, seams) -> int:
    """How many small shells of *entry* have no edge on *seams*: the pieces a
    body is left in by its interfaces are no stray ones (DP-8268)."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkPolyDataConnectivityFilter

    from .diagnostics.checks import shells_and_fragments

    source = surface_of(entry)
    connectivity = vtkPolyDataConnectivityFilter()
    connectivity.SetInputData(source)
    connectivity.SetExtractionModeToAllRegions()
    connectivity.ColorRegionsOn()
    connectivity.Update()
    surface = connectivity.GetOutput()
    if not surface.GetNumberOfCells():
        return 0
    shell = vtk_to_numpy(surface.GetPointData().GetArray('RegionId'))
    small = set(shells_and_fragments(source).details['stray'])
    on_seam = {point for edge in seams for point in edge}
    for index, point in enumerate(vtk_to_numpy(
            surface.GetPoints().GetData())):
        if shell[index] in small and tuple(
                round(float(value), 7) for value in point) in on_seam:
            small.discard(int(shell[index]))
    return len(small)


def _excuse_cut_seams(reports, entries, engine) -> list[dict]:
    """DP-6109. An edge another geometry of the case closes is a seam, not a hole.

    MEASURED live on the CHT tubes: after Automatic conformal pairing each
    body keeps only the faces it shares with nobody -- the hot fluid its two
    end caps -- and its walls become ``hot_fluid_to_pipe_solid``, a geometry
    of its own. Graded alone, every one of the five was "open" and the
    Preparation page offered to fill the holes, which would have capped the
    hot fluid's inlet and outlet a second time. The surfaces close together:
    every open edge of one is an open edge of another. An entry whose open
    edges are all closed that way has its ``open_edges`` and
    ``surface_not_closed`` findings excused; any edge left over still counts.

    DP-8268. The bodies of one CAD file are one geometry, and what a body
    lacks there is not an open edge of the file where its neighbour goes on
    from the same edge. Each region is asked with the interfaces cut out of
    that file; when all of them close, what the merged surface says of the
    seams is explained as for any assembly.
    """
    from .diagnostics.checks import Severity

    kinds = {'open_edges', 'surface_not_closed'}

    def is_open(report):
        return any(item.get('kind') in {*kinds, 'open_region_shells'} and item.get('count')
                   and item.get('severity') != Severity.INFO.value
                   for item in (report.get('diagnostics') or {}).get(
                       'findings') or ())

    if len(entries) < 2 or not any(is_open(report) for report in reports):
        return reports
    try:
        # A solid whose walls were cut is read from its surface from then on.
        read = [entry for entry in entries if not is_cad_entry(entry)
                and not GeometryArtifactStore.missing_artifacts(
                    entry, keys=('artifact',))]
        edges = {entry['geometry_id']: _open_edges(entry) for entry in read}
        rims = {entry['geometry_id']: _region_rims(entry) for entry in read}
        sheets = {entry['geometry_id']: [
            edges[other['geometry_id']] for other in read
            if entry['geometry_id'] in ((other.get('interface_of') or {}).get(
                'between') or ())] for entry in read}
    except Exception:  # an unreadable artifact grades as it was
        return reports
    result = []
    for report in reports:
        identity = report['geometry_id']
        own, bodies = edges.get(identity), rims.get(identity)
        findings = [
            _regions_closed_by_interfaces(item, bodies, sheets[identity])
            if (item.get('kind') == 'open_region_shells' and item.get('count')
                and bodies and sheets[identity]) else item
            for item in (report.get('diagnostics') or {}).get('findings') or ()]
        shells = next((item for item in findings
                       if item.get('kind') == 'open_region_shells'), None)
        others = set()
        for key, value in edges.items():
            if key != identity:
                others |= value
                for rim in rims[key].values():
                    others |= rim or frozenset()
        between = (report.get('interface_of') or {}).get('between') or ()
        if between and own and not own <= others:
            try:
                others |= _edges_of_bodies(report, own - others, [
                    entry for entry in read
                    if entry['geometry_id'] in between
                    and entry['geometry_id'] != identity])
            except Exception:  # an unreadable body closes nothing
                pass
        if bodies and shells is not None:
            closed = bool(sheets[identity] and not shells.get('count')
                          and shells.get('evaluated', True))
        else:
            closed = bool(own) and own <= others
        if not is_open(report) or not closed:
            result.append(report if shells is None or shells in (
                report['diagnostics']['findings']) else
                _regraded(report, findings, engine))
            continue
        graded = []
        for item in findings:
            if item.get('kind') in kinds and item.get('count') and (
                    item['kind'] == 'open_edges' or not bodies):
                item = dict(item, count=0, severity=Severity.INFO.value,
                            repairable_by=[], evaluated=False,
                            message=('Open only where another surface of the '
                                     'case continues it (an interface cut): '
                                     'closed together.'))
            elif (item.get('kind') == 'small_fragments' and item.get('count')
                  and (report.get('interface_of') or sheets[identity])):
                stray = _stray_fragments(report, others)
                if not stray:
                    item = dict(item, count=0, severity=Severity.INFO.value,
                                repairable_by=[], message=(
                                    'What an interface cut leaves of a body, '
                                    'or the interface itself: no stray '
                                    'fragment.'))
            graded.append(item)
        result.append(_regraded(report, graded, engine, watertight=True))
    return result


def _a_lone_flat_surface_is_warned(reports, entries):
    """DP-9143. A flat surface that is all the case has can be meshed only as
    a section, so it is a warning and not a note. Beside other files a flat
    surface is a side of a region or a baffle, and nothing is wrong with it."""
    if len(entries) != 1:
        return reports
    out = []
    for report in reports:
        diagnostics = report.get('diagnostics') or {}
        findings = [
            {**finding, 'severity': 'warning'}
            if finding.get('kind') == 'planar_section' and finding.get('count')
            else finding for finding in diagnostics.get('findings') or ()]
        out.append({**report, 'diagnostics': {**diagnostics,
                                              'findings': findings}})
    return out


def _interfaces_are_no_fragments(reports, engine) -> list[dict]:
    """DP-8389. The wall two bodies share may be small, or of several pieces;
    none of it is stray, and no repair is offered that takes it away."""
    result = []
    for report in reports:
        findings = (report.get('diagnostics') or {}).get('findings') or ()
        if report.get('interface_of') and any(
                item.get('kind') == 'small_fragments' and item.get('count')
                for item in findings):
            report = _regraded(report, [
                dict(item, count=0, severity='info', repairable_by=[],
                     message='The interface between two bodies: no stray '
                             'fragment.')
                if item.get('kind') == 'small_fragments' else item
                for item in findings], engine)
        result.append(report)
    return result


def _regraded(report, findings, engine, *, watertight=None) -> dict:
    """*report* with *findings* in place of its own, judged again."""
    from .diagnostics.readiness import classify

    diagnostics = report.get('diagnostics') or {}
    objects = explain_conjugate([_finding_object(item) for item in findings])
    readiness = classify(objects, cell_count=int(report.get('cells') or 1),
                         engine=engine)
    if watertight is None:
        watertight = bool(diagnostics.get('watertight'))
    return {**report, 'diagnostics': {
        **diagnostics, 'findings': [_finding_dict(item) for item in objects],
        'readiness': readiness.to_dict(),
        'score': score_for(objects, watertight=watertight)}}


#: DP-6678: (fingerprint, the sheet regions, engine) -> the findings graded
#: without them, as the report holds findings.
_SHEET_CACHE: dict = {}

#: DP-6678. What a sheet's rim reads as when it is graded as a closed surface.
_SHEET_KINDS = ('open_edges', 'surface_not_closed')


def _finding_object(item):
    from .diagnostics.checks import Finding, Severity

    return Finding(
        item['kind'], int(item.get('count') or 0), Severity(item['severity']),
        item.get('message', ''),
        tuple(tuple(point) for point in item.get('locations') or ()),
        item.get('characteristic_size'), item.get('characteristic_unit'),
        tuple(item.get('repairable_by') or ()), item.get('engine_impact'),
        item.get('evaluated', True), item.get('details'))


def _finding_dict(finding) -> dict:
    return {'kind': finding.kind, 'count': finding.count,
            'severity': finding.severity.value, 'message': finding.message,
            'locations': [list(point) for point in finding.locations],
            'characteristic_size': finding.characteristic_size,
            'characteristic_unit': finding.characteristic_unit,
            'repairable_by': list(finding.repairable_by),
            'engine_impact': dict(finding.engine_impact or {}),
            'evaluated': finding.evaluated,
            'details': dict(finding.details or {})}


def _beside_the_solids(patch) -> bool:
    """Whether every face of *patch* lies beside the solids of its file."""
    refs = patch.get('source_refs') or [patch.get('source_ref') or {}]
    return all(ref.get('gmsh_reads') is False for ref in refs)


def _with_loose_faces_apart(entry: dict) -> dict:
    """*entry* with each face that bounds no solid in a region of its own.

    DP-7722. A CAD file that holds a duct and a free face in one part is one
    region with one solid, so the free face was counted as a wall of that
    solid: a surface inside a region was then never seen as one, and its rim
    was called a hole to fill. The import marks such a face
    (``gmsh_reads: false``, a face Gmsh finds in none of the solids it
    keeps). *entry* itself when it has no such face.
    """
    free = {str(patch.get('patch_uuid')): str(patch.get('name') or '')
            for patch in entry.get('patches') or ()
            if isinstance(patch, dict) and patch.get('patch_uuid')
            and _beside_the_solids(patch)}
    regions, apart = [], []
    for region in entry.get('regions') or ():
        faces = [str(item) for item in
                 (region.get('boundary_patch_uuids') or ()
                  if isinstance(region, dict) else ())]
        mine = [face for face in faces if face in free]
        if not mine or region.get('solid') is not True:
            regions.append(region)
            continue
        regions.append({**region, 'boundary_patch_uuids': [
            face for face in faces if face not in free]})
        apart += [{'name': f'{region.get("name") or ""} / {free[face]}',
                   'region_uuid': face, 'solid': False,
                   'boundary_patch_uuids': [face]} for face in mine]
    return {**entry, 'regions': regions + apart} if apart else entry


def _role_sheets_of(entry, sheets) -> tuple[bool, list[str]]:
    """How much of *entry* the case holds as sheets inside a region.

    ``(whole, regions)``: whether every surface of the geometry is such a
    sheet, and otherwise the names of its bodies with no solid whose every
    face is one -- named only while the geometry also holds a solid.
    """
    # DP-7568. A file of one solid has no patch records: its one surface is
    # identified on the entry itself (`patches.manifest.records`).
    patches = [str(patch.get('patch_uuid') or '')
               for patch in entry.get('patches') or [entry]
               if isinstance(patch, dict)]
    if patches and all(patch in sheets for patch in patches):
        return True, []
    regions = [region for region in entry.get('regions') or ()
               if isinstance(region, dict)]
    if not any(region.get('solid') is True for region in regions):
        return False, []
    names = []
    for region in regions:
        faces = [str(item) for item in region.get('boundary_patch_uuids') or ()]
        if (region.get('solid') is False and faces
                and all(face in sheets for face in faces)):
            names.append(str(region.get('name') or region.get('region_uuid')))
    return False, names


def _without_cells(polydata, drop):
    """*polydata* without the cells *drop*, on the same points, and the new
    id of each cell kept. The points keep their numbers, so a seam between
    two faces that stay is still one edge used twice."""
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    rest, cells, renumbered = vtkPolyData(), vtkCellArray(), {}
    rest.SetPoints(polydata.GetPoints())
    for cell_id in range(polydata.GetNumberOfCells()):
        if cell_id in drop:
            continue
        renumbered[cell_id] = len(renumbered)
        cells.InsertNextCell(polydata.GetCell(cell_id).GetPointIds())
    rest.SetPolys(cells)
    return rest, renumbered


def _graded_without_sheets(entry, names, engine) -> dict | None:
    """``{kind: finding or None}`` for *entry* read without its sheet
    regions *names*; ``None`` where nothing ties a face to its triangles.
    A kind given as ``None`` is a finding that no longer applies."""
    from .diagnostics.checks import (open_edges, region_shells,
                                     shells_and_fragments, surface_not_closed)

    fingerprint = GeometryArtifactStore.entry_fingerprint(entry)
    key = (fingerprint, tuple(sorted(names)), engine)
    if key in _SHEET_CACHE:
        return _SHEET_CACHE[key]
    polydata = import_surface(entry['artifact']).surfaces[0].polydata
    region_cells = region_cell_ids(entry, polydata)
    graded = None
    if region_cells and all(name in region_cells for name in names):
        drop = {cell for name in names for cell in region_cells[name]}
        rest, renumbered = _without_cells(polydata, drop)
        solids = {name: [renumbered[cell] for cell in cells]
                  for name, cells in region_cells.items() if name not in names}
        graded = {
            'open_edges': _finding_dict(open_edges(rest)),
            'surface_not_closed': _finding_dict(surface_not_closed(rest)),
            'small_fragments': _finding_dict(shells_and_fragments(rest)),
            # One solid is asked by the two findings above. Two or more are
            # asked one at a time, as a conjugate assembly is (DP-396).
            'open_region_shells': (
                _finding_dict(region_shells(rest, solids))
                if len(solids) > 1 else None),
            'watertight': is_watertight(rest)}
    if len(_SHEET_CACHE) >= _FINGERPRINT_CACHE_LIMIT:
        _SHEET_CACHE.clear()
    _SHEET_CACHE[key] = graded
    return graded


#: DP-6678. What a person does about a sheet that shares a file with its
#: solid where a Gmsh run cannot take it; the finding's ``remedy``.
SHEET_FILE_REMEDY = ('Import each surface inside a region as a file of its '
                     'own.')
OUTSIDE_SHEET_REMEDY = ('Move the surface into the region it belongs to, or '
                        'remove it.')
#: DP-7940. How far, as a share of a solid's diagonal, a sheet may reach out
#: of the solid's box and still be taken for one inside it: both are measured
#: on facets here and on the CAD by the run, which has the last word.
_INSIDE_SHARE = 0.02
_BOX_CACHE: dict = {}


def _region_boxes(entry) -> dict:
    """``{region name: bounds}`` of *entry*, from its facets. A geometry of
    one region answers under ``''``."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    key = (GeometryArtifactStore.entry_fingerprint(entry), tuple(
        str(region.get('name')) for region in entry.get('regions') or ()))
    if key in _BOX_CACHE:
        return _BOX_CACHE[key]
    polydata = import_surface(entry['artifact']).surfaces[0].polydata
    points = vtk_to_numpy(polydata.GetPoints().GetData())
    corners = vtk_to_numpy(
        polydata.GetPolys().GetConnectivityArray()).reshape(-1, 3)
    parts = region_cell_ids(entry, polydata) or {'': range(len(corners))}
    boxes = {}
    for name, cells in parts.items():
        used = points[corners[np.fromiter(cells, dtype=np.int64)].ravel()]
        if len(used):
            boxes[name] = (used.min(axis=0).tolist(), used.max(axis=0).tolist())
    if len(_BOX_CACHE) >= _FINGERPRINT_CACHE_LIMIT:
        _BOX_CACHE.clear()
    _BOX_CACHE[key] = boxes
    return boxes


def _sheets_outside(entry, names, others) -> list[str]:
    """DP-7940. The sheet regions *names* of *entry* that no solid holds. The
    run embeds a sheet in the volume whose box holds it, and stops without
    one. Any part that is not one of the sheets counts as a solid."""
    mine = _region_boxes(entry)
    solids = [box for name, box in mine.items() if name not in names]
    for other in others:
        try:
            solids += _region_boxes(other).values()
        except Exception:  # one that cannot be read holds no sheet
            continue

    def held(low, high) -> bool:
        for bottom, top in solids:
            slack = _INSIDE_SHARE * sum(
                (above - below) ** 2 for below, above in zip(bottom, top)
            ) ** 0.5
            if all(below - slack <= value for below, value in zip(bottom, low)
                   ) and all(value <= above + slack
                             for value, above in zip(high, top)):
                return True
        return False

    return [name for name in names if name in mine and not held(*mine[name])]


def _gmsh_refuses(entry, names, others) -> tuple[list[str], str, str]:
    """DP-7940. ``(regions, why, remedy)``: the sheet regions of *names* a
    Gmsh run cannot put in the mesh; no region when it takes them all."""
    inside = {str(face) for region in entry.get('regions') or ()
              if str(region.get('name') or region.get('region_uuid')) in names
              for face in region.get('boundary_patch_uuids') or ()}
    if not is_cad_entry(entry) or not all(
            _beside_the_solids(patch) for patch in entry.get('patches') or ()
            if str(patch.get('patch_uuid')) in inside):
        return list(names), (
            ', inside a region and in the same file as its solid. Gmsh '
            'cannot tell the two apart in such a file: import each surface '
            'inside a region as a file of its own.'), SHEET_FILE_REMEDY
    return _sheets_outside(entry, names, others), (
        ', which lies inside none of the solids, so there is no region to '
        'put it in. Move it into the region it belongs to, or remove it.'
    ), OUTSIDE_SHEET_REMEDY


def _rims_not_free_wires(item: dict, closed: bool) -> dict:
    """DP-6678. ``cad_validity`` of a geometry whose sheets have a role.

    A valid B-Rep whose solids all close (*closed*) has its free wires on
    the rims of its sheets: nothing to sew or fix.
    """
    from .diagnostics.checks import Severity

    census = (item.get('details') or {}).get('census') or {}
    if (item.get('kind') != 'cad_validity' or not item.get('count')
            or not closed or census.get('valid') is not True):
        return item
    return dict(item, count=0, severity=Severity.INFO.value,
                repairable_by=[],
                message='CAD B-Rep is valid; its free wires are the rims of '
                        'the sheets inside the region.')


def _with_kept_small_faces(reports, wanted, engine) -> list[dict]:
    """DP-8065. The advice on small CAD faces, by the boundaries as they are.

    A repair takes no boundary away that has a name or a purpose, and those
    are the case's: they are asked after the cache, whose fingerprint cannot
    see them.
    """
    from .diagnostics.cad_checks import small_features_advice
    from .diagnostics.readiness import classify

    result = []
    for report in reports:
        diagnostics = report.get('diagnostics') or {}
        findings = list(diagnostics.get('findings') or ())
        found = next((index for index, item in enumerate(findings)
                      if item.get('kind') == 'cad_small_features'
                      and ((item.get('details') or {}).get('small_features')
                           or {}).get('parts')), None)
        if found is not None:
            item = findings[found]
            told = item['details']['small_features']
            repairs, advice = small_features_advice(
                told, wanted_boundaries(report, wanted))
            # DP-8087. The sentence can change while the repairs do not: one
            # small face goes and another one stays.
            message = f"{told['message']}. {advice}"
            if (list(repairs) != list(item.get('repairable_by') or ())
                    or message != item.get('message')):
                findings[found] = dict(
                    item, repairable_by=list(repairs), message=message)
                readiness = classify(
                    [_finding_object(one) for one in findings],
                    cell_count=int(report.get('cells') or 1), engine=engine)
                report = {**report, 'diagnostics': {
                    **diagnostics, 'findings': findings,
                    'readiness': readiness.to_dict()}}
        result.append(report)
    return result


def _excuse_role_sheets(reports, sheets, engine) -> list[dict]:
    """DP-6678. A sheet inside a region has a rim and bounds no volume.

    An internal face, a blocking baffle or a jump surface (a fan, a porous
    sheet) is a face of no solid. Graded as a closed surface, its rim is
    "open boundary edges" and the geometry "does not bound a volume": fatal
    to Gmsh, with "fill the holes" offered as the cure, which would turn the
    sheet into something else. MEASURED on a duct holding a fan disk and a
    porous sheet in one CAD file: 177 open edges in 2 loops, every one of
    them on the two rims, and the Preparation step refused the case.

    *sheets* is the patch uuids of the surfaces the case holds in one of
    those roles (``surface_intent.sheet_patch_uuids``). Two shapes are
    graded again:

    * a geometry that is nothing but such sheets: its open edges are its rim;
    * a CAD geometry that holds solids and, beside them, bodies with no solid
      whose every face is such a sheet: the closure is asked of the faces
      that are left, so a hole in a solid is still a hole. A Gmsh run brings
      such a sheet in after the solids of its CAD file (DP-7582), so it is
      let through as for snappy (DP-7940). Still refused, each with its
      reason: a sheet that no solid holds, and one in a geometry that is
      meshed from its facets and no longer from its CAD.

    A face of no solid that has no such role excuses nothing, and a geometry
    with no solid at all is still asked as before unless all of it is sheets.
    Graded after the cache, as the other excuses are: the roles are the
    case's, and the per-geometry fingerprint cannot see them.
    """
    from foammesh.core.quantities import count_text

    from .diagnostics.checks import Severity
    from .diagnostics.readiness import classify

    sheets = {str(item) for item in sheets or () if item}
    if not sheets:
        return reports
    result = []
    for report in reports:
        diagnostics = report.get('diagnostics') or {}
        findings = list(diagnostics.get('findings') or ())
        told_apart = _with_loose_faces_apart(report)
        whole, names = _role_sheets_of(told_apart, sheets)
        watertight = bool(diagnostics.get('watertight'))
        if whole:
            said = {kind: 'A sheet inside a region: its rim is where it '
                          'ends, not a hole.' for kind in _SHEET_KINDS}
            # A sheet of a few triangles is the sheet, not a stray piece to
            # drop.
            said['small_fragments'] = ('A sheet inside a region, not a '
                                       'stray fragment.')
            graded = [dict(item, count=0, severity=Severity.INFO.value,
                           repairable_by=[], evaluated=False,
                           message=said[item['kind']])
                      if item.get('kind') in said and item.get('count')
                      else _rims_not_free_wires(item, True)
                      for item in findings]
            # Not docked for being open, which is what a sheet is.
            watertight = True
        elif names:
            try:
                apart = _graded_without_sheets(told_apart, names, engine)
            except Exception:  # an unreadable artifact grades as it was
                apart = None
            if apart is None:
                result.append(report)
                continue
            told = {}
            refused, why, remedy = _gmsh_refuses(
                told_apart, names, [other for other in reports
                                    if other is not report]) \
                if engine == 'gmsh' else ((), '', '')
            if refused:
                # The geometry is refused, and told what gets it through
                # instead of being offered a hole to fill.
                if (apart['open_edges']['count']
                        or apart['surface_not_closed']['count']):
                    result.append(report)
                    continue
                inside = {str(face) for region in told_apart['regions']
                          if str(region.get('name')
                                 or region.get('region_uuid')) in refused
                          for face in region.get('boundary_patch_uuids')
                          or ()}
                called = ', '.join(sorted(
                    str(patch.get('name')) for patch in
                    report.get('patches') or ()
                    if str(patch.get('patch_uuid')) in inside))
                said = '{0} on the rim of ' + called + why
                told = {item['kind']: dict(
                    item, repairable_by=[],
                    # What gets the geometry through, for the page to say
                    # in place of "repair or wrap it": nothing here is
                    # repaired.
                    remedy=remedy,
                    message=said.format(count_text(int(item['count']),
                                                   'open edge')),
                    engine_impact={**(item.get('engine_impact') or {}),
                                   'gmsh': ''})
                    for item in findings
                    if item.get('kind') in _SHEET_KINDS and item.get('count')}
            closed = bool(apart['watertight'])
            # Still open for Gmsh, which is told so above.
            watertight = closed and not told
            graded = []
            for item in findings:
                kind = item.get('kind')
                if kind in told:
                    graded.append(told[kind])
                    continue
                if kind in apart and kind != 'watertight':
                    if apart[kind] is not None:
                        graded.append(apart[kind])
                    continue
                graded.append(_rims_not_free_wires(item, closed))
        else:
            result.append(report)
            continue
        objects = [_finding_object(item) for item in graded]
        readiness = classify(objects, cell_count=int(report.get('cells') or 1),
                             engine=engine)
        result.append({**report, 'diagnostics': {
            # `watertight` stays the measurement of the whole surface.
            **diagnostics, 'findings': graded,
            'readiness': readiness.to_dict(),
            'score': score_for(objects, watertight=watertight)}})
    return result


#: DP-2717: manifest path -> ((path, identity, size, mtime), parsed document).
_DOCUMENT_CACHE: dict = {}
#: DP-2717: ((path, identity, size, mtime), ...) -> content fingerprint.
_FINGERPRINT_CACHE: dict = {}
_FINGERPRINT_CACHE_LIMIT = 256


def _content_key(paths) -> tuple | None:
    """What a file set's content is kept against, or ``None`` if unreadable."""
    key = []
    try:
        for path in paths:
            stat = os.stat(path)
            key.append((os.path.normcase(os.path.abspath(path)), stat.st_ino,
                        stat.st_size, stat.st_mtime_ns))
    except (OSError, TypeError, ValueError):
        return None
    return tuple(key)


def name_surfaces(case_path) -> None:
    """Hash the stored surfaces of a case and keep the answers.

    DP-8217. For a worker: the first page to ask which geometry this is
    hashed them on the window's thread, 0.4 s for a million triangles.
    """
    try:
        GeometryArtifactStore(case_path).geometry_fingerprint()
    except (OSError, ValueError, KeyError, TypeError):
        pass                            # whoever asks next is told why


def _remember_fingerprint(key: tuple, value: str) -> None:
    if len(_FINGERPRINT_CACHE) >= _FINGERPRINT_CACHE_LIMIT:
        _FINGERPRINT_CACHE.clear()
    _FINGERPRINT_CACHE[key] = value


#: Marks the entry that stands for a model made only with Build solid.
STAND_IN = 'stands_for_build'
#: A solid Build solid wrote to bring it into the case.
_CONSTRUCTED = re.compile(r'(^|[\\/])construct[\\/]constructed_\d+\.step$')


def _names_a_unit(entry) -> bool:
    """Whether the unit in the file of *entry* is one somebody chose.

    DP-8489. A STEP file FoamMesh wrote itself names mm: a box of 2000 m
    turned the project to mm when it was added to the case.
    """
    return not entry.get(STAND_IN) and not _CONSTRUCTED.search(
        str(entry.get('source') or ''))


class GeometryArtifactStore:
    def __init__(self, case_path: str | Path):
        self.case_path = Path(case_path)
        #: DP-7284. Set for a case that is open read-only: a diagnosis is
        #: answered and not kept.
        self.read_only = False
        #: DP-8327. Set while the solid that stands for a built model is
        #: written: its unit is not the project's.
        self.standing_in = False
        self.root = self.case_path / 'foammesh' / 'geometry'
        self.manifest_path = self.root / 'manifest.json'
        self.readiness_path = self.root / 'readiness.json'

    def entries(self) -> list[dict]:
        return list(self._document().get('geometries', ()))

    def project_unit(self) -> str | None:
        """The unit of the first geometry the case ever had, or ``None``.

        DP-8327. The solid that stands for a model made with Build solid has
        a unit of its own (mm), which nobody chose: such a project was in m
        and came back in mm. And a project keeps the unit of its geometry
        when that is removed.
        """
        from foammesh.core.display_unit import unit_of

        return self._document().get('unit') or unit_of(
            entry for entry in (*self.entries(), *self.removed_entries())
            if _names_a_unit(entry))

    def _document(self) -> dict:
        # DP-2717. MEASURED on the two-engine walk: every task page read this
        # file (through the boundary-coverage warning, the prepared store and
        # the derivation warnings) on the GUI thread, several times a read.
        # A file whose identity, size and write time are unchanged has not
        # changed, so its parse is kept against exactly those -- a replace,
        # which is how this store writes it, always gives a new identity.
        try:
            stat = self.manifest_path.stat()
        except FileNotFoundError:
            return {}
        key = (os.path.normcase(os.path.abspath(self.manifest_path)),
               stat.st_ino, stat.st_size, stat.st_mtime_ns)
        # Plan 50 (DP-6341). The text is kept and parsed again for each
        # reader, which gives each its own copy as ``deepcopy`` did, at well
        # under half the cost (500 surfaces: 3 ms against 8 ms a read).
        cached = _DOCUMENT_CACHE.get(key[0])
        if cached is not None and cached[0] == key:
            return json.loads(cached[1])
        text = self.manifest_path.read_text(encoding='utf-8')
        _DOCUMENT_CACHE[key[0]] = (key, text)
        return json.loads(text)

    def removed_entries(self) -> list[dict]:
        """Entries the user removed and an undo may still bring back (DP-1211)."""
        return list(self._document().get('removed', ()))

    def remove(self, geometry_ids) -> list[str]:
        """Take these geometries out of the active set; return the ids taken.

        DP-1211. Removing a geometry on the Geometry page edited the project
        tree and nothing else, and this store had no way to forget an entry.
        MEASURED with two STLs imported and one removed: ``entries()``, the
        readiness report the Preparation page draws, ``geometry_fingerprint``
        and the next prepared revision's ``sources`` all still held the
        removed one, so it was meshed; deleting its ``rev1.stl`` then made
        every one of them raise ``FileNotFoundError``.

        The entry moves to a ``removed`` list in the same manifest rather than
        being dropped, and its folder stays on disk, because an undo of the
        removal has to be able to put it back exactly (:meth:`restore`).
        Its cached readiness record goes, so nothing reports it.
        """
        wanted = {str(item) for item in geometry_ids or () if item}
        document = self._document()
        entries = list(document.get('geometries', ()))
        removed = list(document.get('removed', ()))
        kept, taken = [], []
        for entry in entries:
            (taken if entry['geometry_id'] in wanted else kept).append(entry)
        if not taken:
            return []
        gone = {entry['geometry_id'] for entry in taken}
        removed = [entry for entry in removed
                   if entry['geometry_id'] not in gone] + taken
        self._save(kept, removed=removed)
        self._forget_readiness(gone)
        return [entry['geometry_id'] for entry in taken]

    def restore(self, geometry_ids) -> list[str]:
        """Put removed geometries back in the active set (DP-1211 undo)."""
        wanted = {str(item) for item in geometry_ids or () if item}
        document = self._document()
        entries = list(document.get('geometries', ()))
        removed = list(document.get('removed', ()))
        active = {entry['geometry_id'] for entry in entries}
        back = [entry for entry in removed
                if entry['geometry_id'] in wanted
                and entry['geometry_id'] not in active]
        if not back:
            return []
        returned = {entry['geometry_id'] for entry in back}
        self._save(entries + back, removed=[
            entry for entry in removed if entry['geometry_id'] not in returned])
        return [entry['geometry_id'] for entry in back]

    # -- a part of a file that stays (DP-7690) ------------------------------- #

    def parts_removed(self) -> list[dict]:
        """What was deleted from files that stay, oldest first."""
        return list(self._document().get(removal.RECORDS, ()))

    def part_removed(self, geometry_id: str, had: list, has: list,
                     stay: dict, leave: dict,
                     rows: dict | None = None) -> dict | None:
        """Write the revision of *geometry_id* without what was deleted.

        *had* and *has* are the file's rows before and after the deletion
        (:func:`removal.references`), *stay* and *leave* its volumes
        (:func:`removal.what_goes`), and *rows* the rows that go, which going
        back to an earlier revision restores. Only files are
        written: :meth:`record_parts` makes it the current one, once the
        surface list has changed too. ``None`` when nothing leaves the file.
        """
        entries = self.entries()
        try:
            index, entry = self._entry(entries, geometry_id)
        except KeyError:
            return None
        if not entry.get('patches'):
            return None
        before = copy.deepcopy(entry)
        polydata = moves.with_stored_points(
            self._polydata(entry), entry['artifact'])
        gone, stays = removal.what_goes(entry, polydata, had, has,
                                        stay, leave)
        if not gone or gone >= removal.members(entry):
            return None
        solid, fields = None, {}
        if is_cad_entry(entry):
            factor = self._unit_factor(read_back_unit(entry))
            left_solid = (self.root / entry['geometry_id']
                          / f'without-{uuid4().hex}.brep')
            left_solid.parent.mkdir(parents=True, exist_ok=True)
            try:
                answer = removal.solid_without(
                    entry['cad_artifact'], removal.solid_faces(entry, gone),
                    left_solid, unit_factor=factor)
                polydata, metadata, fields = removal.cad_without(
                    entry, polydata, gone, answer, factor)
            except BaseException:
                left_solid.unlink(missing_ok=True)
                raise
            facets = stored_tessellation(entry)

            def solid(revision: int, folder: Path) -> dict:
                destination = folder / f'rev{revision}.brep'
                replace_retrying(left_solid, destination)
                if isinstance(fields.get('facet_error'), dict):
                    fields['facet_error']['revision'] = revision
                return {
                    'cad_artifact': str(destination), 'unit': 'm',
                    'reader_unit': 'm', 'cad_unit_factor':
                        float(entry.get('cad_unit_factor', 1.0)) * factor,
                    **({'tessellation': facets, 'tessellation_unit': 'm'}
                       if facets else {}),
                    **fields,
                }
            entry['revisions'] = list(
                entry.get('revisions') or self._legacy_revision(entry))
            self._own_patches(entry['revisions'], entry)
        else:
            polydata, metadata = removal.surface_without(entry, polydata, gone)
        after = self._replace_artifact_revision(
            entries, index, entry, polydata,
            {**metadata, 'kind': removal.KIND}, solid=solid, save=False)
        if rows:
            after['revisions'][-1]['rows_removed'] = rows
        if after.get('gmsh_faces') is None:
            after.pop('gmsh_faces', None)
        after.pop('solid_names', None)
        return {'before': before, 'after': after, 'stays': stays}

    def record_parts(self, changes: list[dict]) -> None:
        """Make the revisions of :meth:`part_removed` the current ones.

        Each of *changes* also says which rows named the file before (*had*)
        and after (*has*); both states are kept for :meth:`follow_parts`.
        """
        entries, parts = self.entries(), self.parts_removed()
        for change in changes:
            before, after = change['before'], change['after']
            gid = str(after['geometry_id'])
            # What followed the same state before is out of the history now.
            parts = [item for item in parts if not (
                item['geometry_id'] == gid
                and item['before'] == removal.shown(before))]
            identity = uuid4().hex
            sidecar = self.root / gid / f'{removal.RECORDS}-{identity}.json'
            sidecar.write_text(json.dumps(
                {'before': before, 'after': after}, sort_keys=True) + '\n',
                encoding='utf-8')
            parts.append({
                'id': identity, 'geometry_id': gid, 'entries': str(sidecar),
                'before': removal.shown(before), 'after': removal.shown(after),
                'files': removal.files(before, after),
                'had': change['had'], 'has': change['has']})
            entries = [after if str(entry.get('geometry_id')) == gid else entry
                       for entry in entries]
        self._save(entries, parts=parts)
        self._forget_readiness({str(change['after']['geometry_id'])
                                for change in changes})

    def follow_parts(self, references: dict) -> list[str]:
        """After a step through the history, hold what the rows name again.

        A deletion that was undone puts the revision before it back, one that
        was done again the one after it. Returns the geometry ids changed.
        """
        entries, parts, changed = self.entries(), self.parts_removed(), []
        for position, entry in enumerate(entries):
            gid = str(entry.get('geometry_id'))
            rows = references.get(gid)
            for item in reversed(parts):
                if item['geometry_id'] != gid or rows is None:
                    continue
                now = removal.shown(entry)
                side = ('before' if rows == item['had'] and now == item['after']
                        else 'after' if rows == item['has']
                        and now == item['before'] else None)
                if side is not None:
                    entries[position] = self._kept_entry(item, side)
                    changed.append(gid)
                    break
        if changed:
            self._save(entries)
            self._forget_readiness(set(changed))
        return changed

    @staticmethod
    def _kept_entry(item: dict, side: str) -> dict:
        return json.loads(Path(item['entries']).read_text(
            encoding='utf-8'))[side]

    def settle_parts(self, references: dict) -> list[str]:
        """At open, settle what no undo can reach (:meth:`settle_removed`).

        A deletion that was never saved left rows that name a part the file
        no longer has: that file goes back to what it was before. The rest
        of the records go; the earlier revisions stay (DP-1211).
        """
        parts = self.parts_removed()
        if not parts:
            return []
        entries, back = self.entries(), []
        for position, entry in enumerate(entries):
            gid = str(entry.get('geometry_id'))
            rows = references.get(gid) or []
            named = {uuid for uuid, _volume in rows if uuid}
            if named <= removal.shown_patches(entry):
                continue
            item = next((item for item in parts if item['geometry_id'] == gid
                         and item['had'] == rows), None)
            if item is not None:
                entries[position] = self._kept_entry(item, 'before')
                back.append(gid)
        self._save(entries, parts=[])
        self._forget_readiness(set(back))
        root = self.root.resolve()
        for item in parts:
            path = Path(item['entries']).resolve()
            if path.is_relative_to(root):
                path.unlink(missing_ok=True)
        return back

    def settle_removed(self, referenced) -> dict:
        """Settle the removed list once no undo can reach it (DP-1268).

        :meth:`remove` keeps the entry and its folder because an undo in the
        same session may want them back. Undo history lives in memory, so at
        the next open nothing can: the folders were kept for ever, a full
        copy of every geometry the user had ever removed. The store's removal
        is also on disk the moment it happens while the tree's waits for a
        save, so a case closed without saving reopens with rows naming an
        entry this store has put aside; that one comes back instead.

        ``referenced`` is the set of geometry ids the opened tree names. A
        removed entry it names is restored; every other one is dropped from
        the manifest and its files under this store's root are deleted,
        except any file an active entry still points at.
        """
        referenced = {str(item) for item in referenced or () if item}
        removed = self.removed_entries()
        if not removed:
            return {'restored': [], 'purged': [], 'deleted_files': []}
        restored = self.restore(
            [entry['geometry_id'] for entry in removed
             if entry['geometry_id'] in referenced])
        document = self._document()
        entries = list(document.get('geometries', ()))
        purged = [entry['geometry_id'] for entry in document.get('removed', ())]
        if not purged:
            return {'restored': restored, 'purged': [], 'deleted_files': []}
        # The manifest stops naming them before any file goes.
        self._save(entries, removed=[])
        root = self.root.resolve()
        keep = set()
        for entry in entries:
            for record in [entry, *entry.get('revisions', ())]:
                for key in ('artifact', 'cad_artifact'):
                    if record.get(key):
                        keep.add(Path(record[key]).resolve())
        deleted = []
        for geometry_id in purged:
            folder = (self.root / geometry_id).resolve()
            if folder == root or not folder.is_relative_to(root) \
                    or not folder.is_dir():
                continue
            for path in sorted(folder.rglob('*'), reverse=True):
                if path.is_file() and path.resolve() not in keep:
                    path.unlink()
                    deleted.append(str(path))
                elif path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            if not any(folder.iterdir()):
                folder.rmdir()
        return {'restored': restored, 'purged': purged, 'deleted_files': deleted}

    def _forget_readiness(self, geometry_ids: set[str]) -> None:
        """Drop cached diagnostics of these ids, keeping the rest (DP-1211)."""
        try:
            document = json.loads(self.readiness_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(document, dict) or not isinstance(
                document.get('geometries'), list):
            return
        document['geometries'] = [
            item for item in document['geometries']
            if not (isinstance(item, dict)
                    and item.get('geometry_id') in geometry_ids)]
        document['geometry_fingerprint'] = self.geometry_fingerprint()
        temporary = self.readiness_path.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        replace_retrying(temporary, self.readiness_path)

    def garbage_collect_revisions(self, keep_recent: int = 3,
                                  protect=()) -> dict:
        """After an explicit case save, retain r1, current, and newest revisions.

        Manifest references are removed before files are unlinked.  Only files
        below this store's geometry root are eligible, so legacy/external paths
        can never be deleted by revision retention.

        ``protect`` names files the undo history can still bring back (UXD7);
        they stay on disk even when their revision leaves the manifest.
        """
        keep_recent = int(keep_recent)
        if keep_recent < 1:
            raise ValueError('revision retention count must be at least 1')
        entries = self.entries()
        removed_records, candidate_paths = [], set()
        retained_paths = set()
        for entry in entries:
            revisions = list(entry.get('revisions', self._legacy_revision(entry)))
            newest = sorted(revisions, key=lambda item: int(item['revision']), reverse=True)
            keep_ids = {1, int(entry.get('revision', 1))}
            keep_ids.update(int(item['revision']) for item in newest[:keep_recent])
            kept, removed = [], []
            for item in revisions:
                target = kept if int(item['revision']) in keep_ids else removed
                target.append(item)
            entry['revisions'] = kept
            for item in kept:
                retained_paths.update(str(item.get(key)) for key in ('artifact', 'cad_artifact')
                                      if item.get(key))
            for item in removed:
                removed_records.append({'geometry_id': entry['geometry_id'],
                                        'revision': int(item['revision'])})
                candidate_paths.update(str(item.get(key)) for key in ('artifact', 'cad_artifact')
                                       if item.get(key))
        if removed_records:
            self._save(entries)
        root = self.root.resolve()
        deleted = []
        retained_paths.update(str(item) for item in protect or ())
        for record in self.parts_removed():
            retained_paths.update(record.get('files') or ())
        for value in sorted(candidate_paths - retained_paths):
            path = Path(value).resolve()
            if path.is_file() and path.is_relative_to(root):
                path.unlink()
                deleted.append(str(path))
        return {'keep_recent': keep_recent, 'removed': removed_records,
                'deleted_artifacts': deleted}

    def import_file(self, source: str | Path, *, budget=None,
                    unit: str | None = None, tessellation=None) -> dict:
        """Persist a geometry file and assess it.

        ``budget`` bounds the surface diagnostics and carries the
        cancellation flag, so an import that turns out to be pathological
        returns instead of wedging the caller.

        ``unit`` is the length unit the *file* is written in. STL and OBJ
        declare none, and FoamMesh works in SI metres, so importing a
        millimetre part as written puts the whole case a thousand times out of
        scale -- every refinement level and layer thickness computed from it.
        CAD declares its own and is left to it.

        ``tessellation`` is the deflection a CAD source is faceted at, as a
        mapping of :class:`TessellationParams` fields. Ignored by STL and
        OBJ, which arrive already faceted. Plan 54 T1: without a
        ``linear_deflection`` the part is faceted at one derived from its
        own bounding-box diagonal; a typed one wins.
        """
        source = Path(source).resolve()
        suffix = source.suffix.lower()
        if suffix not in set(SUPPORTED_SUFFIXES) | CAD_SUFFIXES:
            raise ValueError(
                f'unsupported persistent geometry format: {suffix}')
        # Checked for every format, not only the one that uses it: a misspelt
        # field would otherwise be dropped in silence, and the part would be
        # faceted at the default while the caller believed it had asked for
        # something else.
        # Plan 54 T1: a linear deflection nobody typed is left to the part's
        # own size (`import_tessellation`).
        tessellation = import_tessellation(tessellation)
        self._require_known_unit(unit)
        if suffix in CAD_SUFFIXES:
            # Plan 54 T4. A body faceted at its own deflection keeps it when
            # the same file comes in again: the override wins over the
            # deflection the import was asked for.
            remembered = self.remembered_override(source)
            if remembered is not None:
                tessellation = dataclasses.replace(
                    tessellation, relative=False,
                    linear_deflection=remembered['linear_deflection_m'],
                    angular_deflection_deg=(
                        remembered['angular_deflection_deg']
                        or tessellation.angular_deflection_deg))
                tessellation.validate()
            entry = self._import_cad(source, budget=budget, unit=unit,
                                     tessellation=tessellation)
            if remembered is not None:
                entry = self._mark_override(entry['geometry_id'], {
                    'linear_deflection_m': float(
                        tessellation.linear_deflection),
                    'angular_deflection_deg': float(
                        tessellation.angular_deflection_deg)})
            return entry
        result = import_surface(source)
        notes = [note for item in result.surfaces
                 for note in getattr(item, 'notes', None) or ()]
        if not result.surfaces or sum(item.n_cells for item in result.surfaces) <= 0:
            raise ValueError('. '.join([
                'geometry contains no readable surface cells', *notes]))
        # DP-09. The format the *user handed over*, held before anything can
        # be re-read. MEASURED on `test_cases/_geometry/formats/pipe.obj`:
        # the entry said `format: 'stl'`, because an OBJ with groups is
        # rewritten as a named-solid STL and the re-read below then reported
        # the artifact's family instead of the source's. The geometry was
        # right (0.1 x 0.1 x 0.6 m); the provenance said the user had
        # imported a file they never chose.
        source_format = result.source_format
        geometry_id = uuid4().hex
        self.root.mkdir(parents=True, exist_ok=True)
        artifact_root = self.root / geometry_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        # A binary STL's shells and an OBJ's groups exist only in memory: the
        # format they came in cannot name them, so the artifact is written as
        # named solids or the next read loses the boundaries again.
        #
        # DP-7430. The mesher finds a surface by the name of its solid in this
        # file, so the file must hold the names the records will use. It is
        # copied as it is only when it does: a plain ASCII STL whose solids
        # each have a triangle and a name of their own in English letters.
        surface = result.surfaces[0]
        solids, shown, empty = self._solid_names(surface)
        if empty:
            from .importers.base import empty_note
            notes.append(empty_note(empty))
        names = list(getattr(surface, 'written_names', None) or ())
        as_written = (
            suffix == '.stl' and bool(names) and not notes
            and not getattr(surface, 'derived_names', False)
            and all(name and name.isascii() for name in names)
            and (len(names) == 1 or list(solids.values()) == names))
        destination = artifact_root / 'rev1.stl'
        scale = self._unit_factor(unit)
        # DP-64. One `solid` block is one boundary, and its name is the key
        # snappy writes its `regions` entry under -- resolved by OpenFOAM
        # against the blocks in the staged triSurface, not against anything
        # FoamMesh remembers. The name the file gives is carried through to
        # the conversion below rather than being rebuilt from the file name.
        if len(solids) == 1:
            only = next(iter(solids))
            written = names[only] if only < len(names) else ''
            if not written:
                # CHT1. A binary STL whose 80-byte header is blank -- all
                # three of the issue's conjugate-pipe files -- reads with no
                # solid name at all, so the converted artifact went out under
                # vtkSTLWriter's own header, MEASURED: `solid Visualization
                # Toolkit generated SLA File`, the name DP-64 says the user
                # never chose. A solid the file does not name takes the
                # file's, as a solver word.
                solids = {only: self._solver_word(source.stem)}
            elif written.isascii():
                solids = {only: written}
        if scale == 1.0 and as_written:
            # No conversion, so the artifact stays a byte-for-byte copy of what
            # the user handed over -- the strongest provenance there is.
            temporary = destination.with_suffix(destination.suffix + '.tmp')
            shutil.copy2(source, temporary)
            replace_retrying(temporary, destination)
        else:
            # The artifact is what gets meshed, so it is the thing that has to
            # be in metres. The declared unit is recorded below, so the
            # conversion is traceable rather than a silently different file.
            # DP-7564. In metres already and rewritten for its names alone: the
            # points stay as the file wrote them, or it no longer meets one
            # that needed no new name.
            self._write_converted(result, destination, unit,
                                  names=self._names_by_face(surface, solids),
                                  points_of=source if scale == 1.0 else None)
            # Re-read what was actually written. The bounding box, cell counts
            # and diagnostics all go into the entry, and reporting the ones
            # measured before the conversion would describe a geometry that no
            # longer exists -- a bbox in millimetres beside an artifact in
            # metres is the kind of disagreement nothing downstream can detect.
            result = import_surface(destination)
        # DP-44. Against `destination`, not the polydata alone: in the copy
        # branch above the artifact is the user's bytes and the polydata is
        # what the reader kept, and the difference between them is what the
        # mesher will be handed and nothing had ever counted.
        fingerprint = self.entry_fingerprint({'artifact': str(destination)})
        patch_uuid = str(uuid4())
        patches, regions = self._solid_records(
            result.surfaces[0], shown, source=source, name=source.stem)
        from .diagnostics.checks import UNNAMED_PIECES
        # DP-9466. Names made up here for the pieces of a file without names
        # do not say that somebody meant each piece as a surface.
        unnamed = ([str(item['name']) for item in patches or ()]
                   if surface.polydata.GetFieldData().HasArray(
                       UNNAMED_PIECES) else [])
        mark_unnamed_pieces(result.surfaces[0].polydata, {
            'unnamed_pieces': unnamed, 'patches': patches})
        health = assess(result.surfaces[0].polydata, budget=budget,
                        source_file=destination)
        # DP-64. Off the artifact that was written, not off the file that was
        # picked. `result` is the re-read of `destination` wherever anything
        # was rewritten, so this is the file's own answer rather than a second
        # guess at it -- and a record that cannot drift from the block it
        # names is the whole point. Two or more solids keep the stem: there
        # the names live on the patch records, one each.
        written = [str(name) for name in
                   (getattr(result.surfaces[0], 'solid_names', None) or ())]
        written_name = written[0] if len(written) == 1 else source.stem
        # DP-7416. The surface list shows the one solid under its own name,
        # so its patch has that name too. A solid without a name (the reader
        # calls it solid_1), or with the line a writer puts there by itself,
        # is shown under the file's.
        stem = self._solver_word(source.stem)
        patch_name = self._solver_word(written_name)
        in_own_letters = shown.get(written_name, written_name)
        if in_own_letters != written_name:
            # DP-7431. As the file writes it, the way each of several is.
            patch_name = in_own_letters
        elif (patches or written_name == 'solid_1'
              or _WRITERS_LINE.match(written_name)):
            patch_name = stem
        revision_record = {
            'revision': 1, 'kind': 'imported', 'parent_revision': None,
            'artifact': str(destination), 'fingerprint': fingerprint,
            'provenance': {'operation': 'geometry.import', 'source': str(source),
                           'source_unit': unit or 'm',
                           'unit_factor': scale},
            **({'patches': patches, 'regions': regions} if patches else {}),
        }
        entry = {
            'geometry_id': geometry_id, 'name': source.stem,
            'format': source_format, 'source': str(source),
            # What was written beside it, which is not always the same thing:
            # a grouped OBJ and a binary STL are both stored as a named-solid
            # ASCII STL so the next read still knows the boundaries.
            'artifact_format': result.source_format,
            'source_unit': unit or 'm',
            'artifact': str(destination), 'cells': sum(s.n_cells for s in result.surfaces),
            'points': sum(s.n_points for s in result.surfaces),
            'bbox': list(result.bbox.to_tuple()) if result.bbox else None,
            'diagnostics': health.to_dict(), 'revision': 1, 'kind': 'imported',
            'fingerprint': fingerprint, 'revisions': [revision_record],
            'patch_uuid': patch_uuid,
            'source_ref': {'file': str(source), 'body_index': 0,
                           'face_index': None,
                           'original_name': written_name},
            **({'patch_name': patch_name}
               if not patches and (written_name not in (source.stem, stem)
                                   or patch_name not in (source.stem, stem))
               else {}),
        }
        if patches:
            entry['patches'] = patches
            entry['regions'] = regions
        elif in_own_letters != written_name:
            entry['source_ref']['shown_name'] = in_own_letters
        if unnamed:
            entry['unnamed_pieces'] = unnamed
        if notes:
            entry['import_notes'] = notes
        entries = self.entries()
        entries.append(entry)
        self._save(entries)
        return entry

    def already_there(self, entry) -> list[str]:
        """The names of the geometries that hold what *entry*, just imported,
        holds, in the same place: its file is in the case a second time. One
        that was moved since is another part made from the same file."""
        def first(item) -> str:
            made = item.get('revisions') or [item]
            return str(made[0].get('fingerprint') or '')

        box = entry.get('bbox')
        if not first(entry) or not box:
            return []
        reach = 1e-6 * max(high - low for low, high in zip(box[::2], box[1::2]))
        return [str(item.get('name')) for item in self.entries()
                if item.get('geometry_id') != entry.get('geometry_id')
                and first(item) == first(entry)
                and len(item.get('bbox') or ()) == len(box)
                and all(abs(one - other) <= reach
                        for one, other in zip(item['bbox'], box))]

    def remembered_override(self, source) -> dict | None:
        """Plan 54 T4. The deflection the last import of *source* carried.

        The newest CAD entry read from the same file -- in the case, else
        among the removed ones an undo could bring back -- decides: its
        ``tessellation_override``, or ``None`` if it had none.
        """
        for entry in [*reversed(self.entries()),
                      *reversed(self.removed_entries())]:
            if not entry.get('cad_artifact'):
                continue
            if _same_source(entry.get('source'), source):
                return tessellation_override(entry)
        return None

    def rename_body(self, geometry_id: str, previous: str, name: str,
                    region_uuid: str = '', only_body: bool = False) -> bool:
        """DP-9239. Give the region of one body the body's new name, which is
        what the meshers call its volume. *only_body*: the tree shows one body
        for this file, so the file's one region is that body."""
        entries = self.entries()
        try:
            index, entry = self._entry(entries, geometry_id)
        except (KeyError, ValueError):
            return False
        regions = [dict(item) for item in entry.get('regions') or ()]
        meant = [item for item in regions
                 if (region_uuid and item.get('region_uuid') == region_uuid)
                 or (not region_uuid and item.get('name') == previous)]
        if not meant and only_body and len(regions) == 1:
            meant = regions
        entry = dict(entry)
        for item in meant:
            item['name'] = name
        if meant:
            entry['regions'] = regions
        # A file with no regions of its own is meshed under its own name.
        whole = not regions and (only_body or entry.get('name') == previous)
        if whole or (meant and entry.get('name') == previous):
            entry['name'] = name
        elif not meant:
            return False
        entries[index] = entry
        self._save(entries)
        return True

    def _mark_override(self, geometry_id: str, override: dict) -> dict:
        """Record *override* as the body's own deflection (T4)."""
        entries = self.entries()
        index, entry = self._entry(entries, geometry_id)
        entry = {**entry, 'tessellation_override': dict(override),
                 'tessellation_source': DEFLECTION_OVERRIDE}
        for record in entry.get('revisions') or ():
            if record.get('revision') == entry.get('revision'):
                self._snapshot_cad(record, entry)
        entries[index] = entry
        self._save(entries)
        return entry

    def _import_cad(self, source: Path, *, budget=None, unit=None,
                    tessellation=None) -> dict:
        """Import a STEP, IGES or BREP. The OCCT half runs in a worker.

        Plan 35 CR7. Reading, scaling and faceting the B-Rep is
        :func:`foammesh.workers.cad_ops.import_stage`, and outside a worker
        it runs in one: a reader that crashes takes that process down and
        this import fails with a message that says so, while the window
        stays. What comes back -- the model under ``cad_import/v1``, the
        facets, the shape -- is what the same statements produced here.
        """
        from .cad import worker_client

        if worker_client.in_worker():
            from foammesh.workers.cad_ops import import_stage

            return self._store_cad_import(
                source, import_stage(source, unit, tessellation),
                budget=budget)
        params = dataclasses.asdict(tessellation_params(tessellation))
        cancelled = (None if budget is None else
                     (lambda: bool(getattr(budget, 'cancelled', False))))
        try:
            with worker_client.call(
                    'cad.import', {'source': str(source), 'unit': unit,
                                   'tessellation': params},
                    label=f'import of {source.name}', source=source,
                    cancelled=cancelled) as answer:
                return self._store_cad_import(
                    source, self._cad_import_answer(answer), budget=budget)
        except worker_client.CadWorkerCancelled as error:
            from .diagnostics.budget import Cancelled

            raise Cancelled(
                f'import of {source.name} cancelled by request') from error

    @staticmethod
    def _cad_findings(cad_artifact, unit_factor: float, bounds=None) -> list:
        """The B-Rep checks of one artifact. OCCT runs in a worker (CR7).

        A worker that crashed or could not start leaves the tessellation's
        findings standing, as an absent OCCT always did: raised as
        ``RuntimeError``, which the caller already treats that way.
        """
        from .cad import worker_client

        if worker_client.in_worker():
            from .cad import read_cad
            from .diagnostics.cad_checks import check_cad

            shape, _model = read_cad(cad_artifact)
            return check_cad(shape, unit_factor=unit_factor, bounds=bounds)
        from foammesh.workers.cad_ops import finding_from_json

        try:
            with worker_client.call(
                    'cad.check', {'cad_artifact': str(cad_artifact),
                                  'unit_factor': float(unit_factor),
                                  'bounds': bounds},
                    label='CAD check', source=cad_artifact) as answer:
                return [finding_from_json(item)
                        for item in answer['findings']]
        except worker_client.CadWorkerError as error:
            raise RuntimeError(str(error)) from error

    @staticmethod
    def _cad_import_answer(answer: dict) -> dict:
        """What :func:`import_stage` returned, rebuilt from a worker answer."""
        from foammesh.workers.cad_ops import unlabelled

        from .cad import worker_client
        from .cad.model import (
            CAD_IMPORT_MAJOR, CadModel, CadSchemaError, schema_major,
        )

        if schema_major(answer.get('schema')) != CAD_IMPORT_MAJOR:
            raise CadSchemaError(
                f'CAD import answer {answer.get("schema")!r} is a version '
                f'this build cannot read (it reads v{CAD_IMPORT_MAJOR})')
        model = CadModel.from_json(answer['model'])
        surface = answer['tessellation']
        polydata = unlabelled(worker_client.read_polydata(
            surface['path'], surface.get('sha256')))
        brep = answer.get('brep') or {}
        if brep and worker_client.file_digest(brep['path']) != brep['sha256']:
            raise worker_client.CadWorkerError(
                'the CAD worker wrote a shape that changed before it was '
                'read', reason='digest_mismatch')
        return {'model': model, 'polydata': polydata,
                'cad_scale': float(answer.get('cad_scale', 1.0)),
                'shape_unit': str(answer.get('shape_unit') or model.unit),
                'params': tessellation_params(answer.get('params')),
                'deflection_source': answer.get('deflection_source'),
                'face_deviations_m': list(
                    answer.get('face_deviations_m') or ()),
                'brep_path': brep.get('path')}

    def _store_cad_import(self, source: Path, stage: dict, *,
                          budget=None) -> dict:
        model, polydata = stage['model'], stage['polydata']
        params, cad_scale = stage['params'], stage['cad_scale']
        shape_unit = stage['shape_unit']
        if polydata.GetNumberOfCells() <= 0:
            raise ValueError('CAD geometry tessellation contains no surface cells')
        # The coordinates arrive in whatever unit the reader emits, which for
        # STEP and IGES is the pinned OCCT cascade unit and not the file's
        # declaration (R193). Recording those raw numbers as metres would put
        # the project a thousand times out of scale, and Gmsh -- which pins
        # metres when it imports the same file -- would then disagree with
        # every size the rest of the application computes.
        polydata = self._to_metres(polydata, shape_unit)
        geometry_id = uuid4().hex
        artifact_root = self.root / geometry_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        cad_artifact = artifact_root / f'rev1{source.suffix.lower()}'
        if cad_scale != 1.0:
            # What is stored is the scaled solid, not the file that was
            # picked, so it is written rather than copied -- by the worker
            # that holds the solid, since this process never does (CR7).
            if stage.get('brep_path'):
                temporary_cad = cad_artifact.with_suffix('.tmp.brep')
                shutil.copy2(stage['brep_path'], temporary_cad)
                replace_retrying(temporary_cad, cad_artifact)
            else:
                self._write_brep(stage['shape'], cad_artifact)
        else:
            temporary_cad = cad_artifact.with_suffix(cad_artifact.suffix + '.tmp')
            shutil.copy2(source, temporary_cad)
            replace_retrying(temporary_cad, cad_artifact)
        artifact = artifact_root / 'rev1.stl'
        temporary_surface = artifact.with_suffix('.new.stl')
        self._write_polydata(polydata, temporary_surface)
        replace_retrying(temporary_surface, artifact)
        fingerprint = self._combined_fingerprint((cad_artifact, artifact))
        health = assess(polydata, budget=budget)
        solid_names = self._cad_solid_names(polydata, model)
        gmsh_faces = {
            str(face.face_order): [
                face.gmsh_index if face.gmsh_index >= 0 else face.face_order,
                face.gmsh_reads]
            for body in model.bodies for face in body.faces
            if face.gmsh_index >= 0 or not face.gmsh_reads}
        patches = []
        regions = []
        solid_position = 0
        # DP-92. The CAD ids are per-body and the patch uuids are what every
        # reader downstream has, so the face-level answers have to change
        # address here, once, while both are in the same hand.
        uuid_of = {face.id: face.patch_uuid
                   for body in model.bodies for face in body.faces}
        for body_index, body in enumerate(model.bodies):
            body_patch_uuids = []
            for face_index, face in enumerate(body.faces):
                body_patch_uuids.append(face.patch_uuid)
                source_ref = {
                    **face.source_ref, 'file': str(source),
                    'body_index': body_index, 'face_index': face_index}
                if solid_names is not None:
                    number = (face.face_order if face.face_order >= 0
                              else solid_position)
                    source_ref = cad_faces.numbered(source_ref, number,
                                                    gmsh_faces)
                solid_position += 1
                patches.append({
                    'patch_uuid': face.patch_uuid, 'name': face.patch,
                    'source_ref': source_ref,
                    # DP-92. Advisory: absent where OCCT was not asked, and
                    # every reader treats absence as "nobody measured".
                    **({'planar': bool(face.planar)}
                       if face.planar is not None else {}),
                    **({'area': float(face.area)}
                       if face.area is not None else {}),
                    **({'face_order': int(face.face_order)}
                       if face.face_order >= 0 else {}),
                    # In the reader's unit, like `area`.
                    **({'centroid': [float(value) for value in face.centroid]}
                       if face.centroid is not None else {}),
                    **({'map_index': int(face.map_index)}
                       if face.map_index else {}),
                    **({'adjacent_patch_uuids': [
                        uuid_of[other] for other in face.adjacent_ids
                        if other in uuid_of]}
                       if face.adjacent_ids else {}),
                    **({'interface_patch_uuid': uuid_of[face.interface_id]}
                       if face.interface_id in uuid_of else {}),
                })
            regions.append({
                'region_uuid': str(uuid4()),
                'name': body.name or f'Body {body_index + 1}',
                'region_type': 'fluid',
                'source_ref': {
                    'file': str(source), 'body_index': body_index,
                    'solid_index': body_index,
                },
                'boundary_patch_uuids': body_patch_uuids,
                # DP-900. Whether OCCT found a closed solid here: a STEP
                # holding one planar face still becomes a body, and counting
                # it as a volume let a 3D run through on a plate.
                **({'solid': bool(body.solid)}
                   if body.solid is not None else {}),
            })
        notes = self._names_shared(model)
        revision_record = {
            'revision': 1, 'kind': 'imported', 'parent_revision': None,
            'artifact': str(artifact), 'cad_artifact': str(cad_artifact),
            'fingerprint': fingerprint,
            'provenance': {'operation': 'geometry.import', 'source': str(source),
                           'format': model.source_format,
                           'tessellation': dataclasses.asdict(params),
                           'cad_unit_factor': float(cad_scale)},
        }
        entry = {
            'geometry_id': geometry_id, 'name': source.stem,
            'format': model.source_format, 'source': str(source),
            # What the file said, and what its numbers were actually in.
            # The report has had a blank 'Unit as declared' row since it was
            # written because nothing ever recorded either of them.
            'declared_unit': model.declared_unit or model.unit,
            # DP-08. What the stored CAD artifact is actually written in.
            # A STEP or IGES artifact is a byte-for-byte copy of the file the
            # user picked, so it is in whatever that file declares; a BREP
            # scaled on the way in is in metres. This field used to hold
            # `model.unit`, which for STEP and IGES is the pinned OCCT
            # cascade unit and not a property of the artifact at all.
            # MEASURED on `test_cases/gmsh/duct_step`: `declared_unit: 'm'`,
            # `unit: 'mm'`, and a `rev1.step` declaring `SI_UNIT(*,.METRE.)`
            # -- so every reader that believed the comment was out by a
            # thousand.
            'unit': 'm' if cad_scale != 1.0 else (
                model.declared_unit or model.unit),
            # DP-08. The cascade setting, under its own name: the unit a
            # *re-read* of the stored artifact comes back in. The XSTEP
            # readers convert every length into `xstep.cascade.unit`, which
            # the importer pins to MM, so a STEP or IGES artifact reads back
            # in millimetres however its header is written; a BREP carries
            # raw coordinates and so reads back in the unit it was stored in.
            # This is the number anything re-tessellating the artifact needs,
            # and it is not the same fact as `unit` above.
            'reader_unit': 'm' if cad_scale != 1.0 else model.unit,
            'cad_unit_factor': float(cad_scale),
            'tessellation': dataclasses.asdict(params),
            # DP-520. Says the deflection above is in metres. An entry
            # without it was written when the number was applied raw to the
            # reader's shape, so it is in `reader_unit` (see
            # `stored_tessellation`).
            'tessellation_unit': 'm',
            # Plan 54 T1. Whether the linear deflection above was typed or
            # derived from the file's own size.
            **({'tessellation_source': str(stage['deflection_source'])}
               if stage.get('deflection_source') else {}),
            # Plan 54 T2. The facet error OCCT measured, per patch.
            'facet_error': facet_error_record(
                model, stage.get('face_deviations_m'), polydata),
            'artifact': str(artifact), 'cad_artifact': str(cad_artifact),
            'cells': int(polydata.GetNumberOfCells()),
            'points': int(polydata.GetNumberOfPoints()),
            'bbox': list(polydata.GetBounds()), 'diagnostics': health.to_dict(),
            'revision': 1, 'kind': 'imported', 'fingerprint': fingerprint,
            'revisions': [revision_record], 'patches': patches,
            'regions': regions,
            **({'gmsh_faces': gmsh_faces} if gmsh_faces else {}),
            **({'import_notes': notes} if notes else {}),
            **({'entity_counts': list(model.entity_counts)}
               if getattr(model, 'entity_counts', None) else {}),
        }
        self._snapshot_cad(revision_record, entry)
        entries = self.entries()
        entries.append(entry)
        self._save(entries)
        return entry

    @staticmethod
    def _names_shared(model) -> list[str]:
        """What is said about faces to which the file gives one name.

        DP-7990. Each of them is a boundary, listed under a name of its own.
        """
        called: dict[str, list[str]] = {}
        for body in model.bodies:
            for face in body.faces:
                if face.name:
                    called.setdefault(face.name, []).append(face.patch)
        shared = {name: listed for name, listed in called.items()
                  if len(listed) > 1}
        notes = [f'The file calls {len(listed)} faces "{name}". They are '
                 f'listed as {", ".join(listed[:4])}'
                 + (' and so on.' if len(listed) > 4 else '.')
                 for name, listed in list(shared.items())[:3]]
        if len(shared) > 3:
            notes.append(f'{len(shared) - 3} more names are on several faces '
                         f'of the file. Those faces are numbered as well.')
        return notes

    @staticmethod
    def _cad_solid_names(polydata, model) -> list[str] | None:
        """The solid names of a CAD artifact, in face order.

        The tessellation numbers faces by one walk over the whole shape, so
        the ``cadFaceId`` a face's triangles carry -- and the ``face<id>``
        solid the artifact writer names after it -- is the face's position
        across all bodies, not its ``face_index`` within its body. Recording
        that name on the patch record is what lets the snappy ``regions``
        dictionary key the staged solid instead of the display name; for a
        CAD import the key never matched before. The faces stand in body
        order in *model*, which is another order where loose faces lie
        between its solids (DP-6994), so a face is looked up by its
        ``face_order`` and not by its place there. ``None`` when the walk
        and the model disagree about how many faces there are (a face with
        no triangulation), so nothing is claimed that cannot be checked.
        """
        from .cad.surface_split import face_id_range

        ids = face_id_range(polydata)
        if ids is None:
            return None
        lo, hi = ids
        if lo != 0 or hi - lo + 1 != int(model.n_faces):
            return None
        return [f'face{index}' for index in range(lo, hi + 1)]

    @staticmethod
    def _combined_fingerprint(paths) -> str:
        key = _content_key(paths)
        cached = _FINGERPRINT_CACHE.get(key) if key is not None else None
        if cached is not None:
            return cached
        digest = hashlib.sha256()
        for path in paths:
            with Path(path).open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            digest.update(b'\0')
        value = f'sha256:{digest.hexdigest()}'
        if key is not None:
            _remember_fingerprint(key, value)
        return value

    def diagnostics_of(self, item, target_cell_size, engine) -> dict:
        """The diagnostics of one entry, read and graded here and now."""
        polydata = surface_of(item)
        health = assess(polydata, target_cell_size=target_cell_size,
                        source_file=item['artifact'], engine=engine)
        # DP-396. A conjugate assembly's merged surface cannot close where
        # its bodies touch, so grading it as one surface refuses exactly
        # the geometry a conjugate mesh is made of. Grade the regions.
        region_cells = region_cell_ids(item, polydata)
        if region_cells:
            from .diagnostics.checks import (
                region_shells, self_intersections_of_bodies)
            from .diagnostics.readiness import classify
            health.findings = self_intersections_of_bodies(
                health.findings, polydata, region_cells)
            health.findings.append(region_shells(polydata, region_cells))
            health.readiness = classify(
                health.findings,
                cell_count=int(polydata.GetNumberOfCells()), engine=engine)
        elif not item.get('cad_artifact'):
            # DP-8448. So do the bodies of one STL that share an edge.
            from .diagnostics.checks import with_bodies_told_apart
            from .diagnostics.readiness import classify
            told = with_bodies_told_apart(health.findings, polydata)
            if told != health.findings:
                health.findings = told
                health.readiness = classify(
                    told, cell_count=int(polydata.GetNumberOfCells()),
                    engine=engine)
        if item.get('cad_artifact'):
            try:
                from .diagnostics.readiness import classify
                # DP-530. The shape comes back in `reader_unit` --
                # millimetres for STEP and IGES -- and the census the
                # Repair plan suggests a tolerance from is in metres.
                health.findings.extend(self._cad_findings(
                    item['cad_artifact'], self._unit_factor(
                        read_back_unit(item)),
                    list(item.get('bbox') or ()) or None))
                health.findings = explain_touching_bodies(health.findings)
                health.readiness = classify(
                    health.findings,
                    cell_count=int(polydata.GetNumberOfCells()),
                    engine=engine)
            except RuntimeError:
                # The tessellation remains diagnosable when CAD support is
                # absent; capability status is exposed separately.
                pass
        # DP-8966. What the wrap it is made of knew, and its skin cannot say.
        from . import wrap_leak
        health = wrap_leak.with_finding(
            health, wrap_leak.of_entry(item), polydata, engine)
        # DP-434. Every finding is in hand here and not before, so this is
        # where the conjugate proof can reach the three findings it
        # accounts for. Until now it reached only the verdict: six STEP
        # models came out of this method carrying `surface_not_closed`,
        # `non_manifold_edges` and `duplicate_triangles` at severity
        # `error` with `tess.fix_nonmanifold` and `tess.dedupe` offered as
        # the cure -- repairs that would delete one copy of the shared
        # surface -- beside a readiness badge that said `ready`. The score
        # is taken once, afterwards, for the same reason.
        health.findings = explain_conjugate(health.findings)
        health.score = score_for(health.findings,
                                 watertight=health.watertight)
        return health.to_dict()

    def diagnose(self, geometry_id: str | None = None, *,
                 target_cell_size: float | None = None,
                 engine: str | None = None, joined=(),
                 sheets=(), wanted=(),
                 outer_domain: bool = False) -> list[dict]:
        # *joined*: the geometry pairs that are the two sides of one region
        # interface of the case; see `_flag_overlapping_bodies`.
        # *sheets*: the patch uuids of the surfaces the case holds as an
        # internal face, a baffle or a jump surface; see
        # `_excuse_role_sheets`.
        # *wanted*: the patch uuids of the surfaces the case says something
        # of; see `_with_kept_small_faces`.
        # *outer_domain*: the case meshes the space round its bodies; see
        # `_wraps_in_an_outer_domain`.
        selected = self.entries()
        if geometry_id:
            selected = [item for item in selected if item['geometry_id'] == geometry_id]
            if not selected:
                raise KeyError(geometry_id)
        # DP-409. Every one of these entries is re-imported from disk and
        # re-assessed on the caller's thread, and on the owner loop that is
        # the whole of the blocking this fault measured. The result was
        # already being cached after every call and never read back: see
        # `_persist_readiness`, which has written a fingerprinted document
        # since the beginning. So read it. The key is the artifact's own
        # content hash, so a geometry that has not changed is not diagnosed
        # twice, and a geometry that has changed is not served from a stale
        # answer.
        cached = self._cached_readiness(target_cell_size, engine)
        reports = []
        for item in selected:
            fingerprint = self.entry_fingerprint(item)
            remembered = cached.get(item['geometry_id'])
            if (remembered is not None
                    and remembered.get('fingerprint') == fingerprint
                    and isinstance(remembered.get('diagnostics'), dict)):
                reports.append({**item, 'fingerprint': fingerprint,
                                'diagnostics': remembered['diagnostics']})
                continue
            # The tessellation is what is graded; a CAD file that is gone
            # fails its B-Rep checks below as an absent CAD runtime does,
            # and the prepared store refuses the entry by name.
            missing = self.missing_artifacts(item, keys=('artifact',))
            if missing:
                reports.append({**item, 'fingerprint': fingerprint,
                                'diagnostics': self._missing_diagnostics(
                                    item, missing, engine)})
                continue
            # DP-7973. A large one is graded in a process of its own.
            graded = large_import.diagnosed(
                self.case_path, item, target_cell_size, engine)
            if graded is None:
                graded = self.diagnostics_of(item, target_cell_size, engine)
            reports.append({
                **item,
                'fingerprint': fingerprint,
                'diagnostics': graded,
            })
        # DP-1211. Only what is still in the active set is carried: a removed
        # geometry's record otherwise rode along in the cache for ever.
        active = {item['geometry_id'] for item in self.entries()}
        carried = [entry for key, entry in cached.items()
                   if key not in {item['geometry_id'] for item in selected}
                   and key in active]
        self._persist_readiness(reports, carried, target_cell_size, engine)
        # DP-660. Graded after the cache, not stored in it: whether a body is
        # enclosed depends on the other geometries, which the per-entry
        # fingerprint cannot see.
        active_entries = self.entries()
        reports = _interfaces_are_no_fragments(reports, engine)
        reports = _a_lone_flat_surface_is_warned(reports, active_entries)
        reports = _wraps_in_an_outer_domain(
            reports, active_entries, list(carried), engine, outer_domain)
        return _flag_overlapping_bodies(_excuse_cut_seams(
            _excuse_enclosed_seeds(
                _excuse_role_sheets(
                    _with_kept_small_faces(reports, wanted, engine),
                    sheets, engine),
                active_entries, list(carried), engine),
            active_entries, engine), active_entries, list(carried), engine,
            joined)

    def _cached_readiness(self, target_cell_size: float | None,
                          engine: str | None) -> dict[str, dict]:
        """The last diagnostics written for these same inputs, by id (DP-409).

        The inputs are compared as a whole rather than ignored, because
        `assess` is given the target cell size and the engine and grades
        differently for each. A document written before this method existed
        carries no record of what it was diagnosed with, so it reads as a
        miss, which is the right answer for a document that cannot say.
        """
        try:
            document = json.loads(self.readiness_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        if not isinstance(document, dict) or document.get('schema_version') != 1:
            return {}
        if document.get('diagnosed_with') != self._diagnose_inputs(
                target_cell_size, engine):
            return {}
        entries = document.get('geometries')
        if not isinstance(entries, list):
            return {}
        return {entry['geometry_id']: entry for entry in entries
                if isinstance(entry, dict) and entry.get('geometry_id')
                and entry.get('fingerprint')}

    @staticmethod
    def _diagnose_inputs(target_cell_size: float | None,
                         engine: str | None) -> dict:
        """What `diagnose` was asked, in the form the cache compares (DP-409).

        DP-530. ``cad_census_unit`` says the CAD census is in metres. A
        document written before carries a census in whatever unit the reader
        handed back -- millimetres for STEP -- and the Repair plan would
        suggest a tolerance from it, so it is not trusted.
        """
        return {
            'target_cell_size': (None if target_cell_size is None
                                 else float(target_cell_size)),
            'engine': None if engine is None else str(engine),
            'cad_census_unit': 'm',
            # DP-684. A verdict graded under older rules is graded again.
            'rules_version': RULES_VERSION,
        }

    def geometry_fingerprint(self) -> str:
        """Fingerprint the ordered active geometry set, independent of paths."""
        digest = hashlib.sha256()
        for entry in sorted(self.entries(), key=lambda item: item['geometry_id']):
            digest.update(entry['geometry_id'].encode('utf-8'))
            digest.update(b'\0')
            digest.update(self.entry_fingerprint(entry).encode('ascii'))
            digest.update(b'\0')
        return f'sha256:{digest.hexdigest()}'

    @staticmethod
    def missing_artifacts(entry: dict,
                          keys=('artifact', 'cad_artifact')) -> list[str]:
        """The stored files this entry names that are not on disk (DP-1212)."""
        return [str(entry[key]) for key in keys
                if entry.get(key) and not Path(str(entry[key])).is_file()]

    @staticmethod
    def _missing_diagnostics(entry: dict, missing: list[str],
                             engine: str | None) -> dict:
        """A readiness verdict for an entry whose stored file is gone (DP-1212).

        MEASURED: with a geometry's ``rev1.stl`` deleted, `readiness_report`,
        `geometry_fingerprint` and the prepared store's `current()` and
        `materialize()` all raised ``FileNotFoundError`` -- the Preparation
        page could not draw and nothing could be meshed, for every geometry
        in the case and not only the one that had lost its file. It is one
        blocking finding on that one geometry now, named like any other.
        """
        from .diagnostics.checks import Finding, Severity
        from .diagnostics.readiness import classify
        from .diagnostics.report import GeometryHealth

        name = entry.get('name') or entry.get('geometry_id')
        finding = Finding(
            'artifact_missing', len(missing), Severity.ERROR,
            f'The stored copy of {name} is missing ({", ".join(missing)}). '
            'Remove it and import the file again.',
            details={'paths': list(missing)})
        health = GeometryHealth(findings=[finding], watertight=False)
        health.readiness = classify([finding], cell_count=1, engine=engine)
        health.score = score_for(health.findings, watertight=False)
        return health.to_dict()

    @staticmethod
    def entry_fingerprint(entry: dict) -> str:
        missing = GeometryArtifactStore.missing_artifacts(entry)
        if missing:
            # DP-1212. A name for the absence, so the set can still be
            # fingerprinted and compared; it never equals a content hash.
            digest = hashlib.sha256('\0'.join(missing).encode('utf-8'))
            return f'missing:{digest.hexdigest()}'
        if entry.get('cad_artifact'):
            return GeometryArtifactStore._combined_fingerprint(
                (entry['cad_artifact'], entry['artifact']))
        # DP-2717: the whole surface was hashed again on every read of the
        # prepared revision, on the GUI thread; kept like `_document`.
        key = _content_key((entry['artifact'],))
        cached = _FINGERPRINT_CACHE.get(key) if key is not None else None
        if cached is not None:
            return cached
        digest = hashlib.sha256()
        with Path(entry['artifact']).open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        value = f'sha256:{digest.hexdigest()}'
        if key is not None:
            _remember_fingerprint(key, value)
        return value

    def readiness_report(self, geometry_id: str | None = None, *,
                         target_cell_size: float | None = None,
                         engine: str | None = None, joined=(),
                         sheets=(), wanted=(),
                         outer_domain: bool = False) -> dict:
        geometries = self.diagnose(geometry_id, target_cell_size=target_cell_size,
                                   engine=engine, joined=joined, sheets=sheets,
                                   wanted=wanted, outer_domain=outer_domain)
        return {
            'schema_version': 1,
            'geometry_fingerprint': self.geometry_fingerprint(),
            'geometry_count': len(geometries),
            'geometries': geometries,
        }

    def _persist_readiness(self, reports: list[dict],
                          carried: list[dict] | None = None,
                          target_cell_size: float | None = None,
                          engine: str | None = None) -> None:
        """Atomically cache diagnostics; consumers detect stale data by fingerprint.

        DP-409 made this document readable as well as written, so it carries
        two more things. `diagnosed_with` says what the diagnostics were taken
        with, because the same geometry grades differently under a different
        target cell size or engine. `carried` holds the entries a single-id
        call did not look at, so diagnosing one geometry no longer erases the
        cache for every other one.
        """
        if self.read_only:
            return
        if reports and not self.entries():
            # DP-8581. The case was closed and deleted while its geometry was
            # looked at. The folder came back with this file alone, and a new
            # project of that name was refused: "not empty".
            return
        self.root.mkdir(parents=True, exist_ok=True)
        document = {
            'schema_version': 1,
            'geometry_fingerprint': self.geometry_fingerprint(),
            'diagnosed_with': self._diagnose_inputs(target_cell_size, engine),
            'geometries': list(reports) + list(carried or []),
        }
        temporary = self.readiness_path.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        replace_retrying(temporary, self.readiness_path)

    def classify(self, geometry_id: str | None = None) -> list[dict]:
        """Classify durable surfaces without relying on GUI-owned VTK actors."""
        selected = self._selected(geometry_id)
        from vtkmodules.vtkFiltersCore import vtkPolyDataConnectivityFilter
        from .diagnostics.checks import (
            bodies_that_share_edges, surface_not_closed)
        classifications = []
        for item in selected:
            polydata = self._polydata(item)
            connectivity = vtkPolyDataConnectivityFilter()
            connectivity.SetInputData(polydata)
            connectivity.SetExtractionModeToAllRegions()
            connectivity.Update()
            components = int(connectivity.GetNumberOfExtractedRegions())
            closed = is_watertight(polydata) or bool(
                bodies_that_share_edges(polydata, surface_not_closed(polydata)))
            classifications.append({
                'geometry_id': item['geometry_id'],
                'classification': 'closed_volume' if closed else 'open_surface',
                'watertight': closed,
                'connected_components': components,
                'cells': int(polydata.GetNumberOfCells()),
                'points': int(polydata.GetNumberOfPoints()),
                'bbox': list(polydata.GetBounds()) if polydata.GetNumberOfPoints() else None,
            })
        return classifications

    @staticmethod
    def transform_stack(operations) -> TransformStack:
        """The validated steps of a transform; ``ValueError`` in words."""
        if not isinstance(operations, list) or not operations:
            raise ValueError('at least one geometry transform operation is required')
        stack = TransformStack()
        for item in operations:
            if not isinstance(item, dict):
                raise ValueError('geometry transform operations must be objects')
            op = TransformOp.from_dict(item)
            if not all(math.isfinite(value) for value in op.values):
                raise ValueError('geometry transform values must be finite')
            if op.kind == 'scale' and any(value == 0 for value in op.values):
                raise ValueError('geometry scale components must be non-zero')
            stack.push(op)
        return stack

    def transform(self, geometry_id: str, operations: list[dict]) -> dict:
        """Bake a validated transform into a recoverable artifact revision."""
        return self.move({geometry_id: None}, operations)[0]

    def move(self, what: dict, operations: list[dict],
             places: dict | None = None, save: bool = True,
             read: dict | None = None) -> list[dict]:
        """Move files of the store, or single bodies of them, as one.

        *what* is ``{geometry id: patch uuids, or None for the whole file}``.
        The solid of a CAD file goes with its triangles (DP-7006), and only
        the bodies whose patches are named go (DP-6998); a body joined to
        surfaces that are not named raises :class:`moves.BodyNotApart`.
        *places* is ``{geometry id: names}`` of what the case keeps in the
        geometry and moves with it, recorded on the revision. All of *what*
        moves, or nothing does. Without *save* the files are written and the
        manifest is left to the caller. *read* is ``{geometry id: its
        surface}`` of the files that were read already.
        """
        stack = self.transform_stack(operations)
        matrix = stack.matrix()
        entries = self.entries()
        before = list(entries)
        found = []
        for geometry_id, uuids in what.items():
            index, entry = self._entry(entries, geometry_id)
            polydata = moves.with_stored_points(
                (read or {}).get(geometry_id) or self._polydata(entry),
                entry['artifact'])
            if uuids is not None and set(moves.patch_ids(entry)) <= set(uuids):
                uuids = None
            cells = None if uuids is None else moves.patch_cells(
                entry, polydata, uuids)
            if cells is not None and not cells.any():
                raise ValueError('the file does not hold the surfaces to move')
            found.append((index, entry, polydata, uuids, cells))
        move = {'id': str(uuid4()), 'matrix': matrix.ravel().tolist()}
        done = []
        try:
            for index, entry, polydata, uuids, cells in found:
                done.append(self._replace_artifact_revision(
                    entries, index, entry,
                    moves.moved_triangles(polydata, matrix, cells),
                    {'last_transform': stack.to_list()},
                    solid=self._moving_solid(entry, polydata, matrix, uuids),
                    move={**move,
                          'patches': None if uuids is None else sorted(uuids),
                          'places': list((places or {}).get(
                              entry['geometry_id']) or ())}, save=save))
        except BaseException:
            if done and save:
                self._save(before)
            raise
        return done

    def write_back(self, entries: list[dict]) -> None:
        """Make *entries*, as :meth:`entries` answered them, current again."""
        self._save(list(entries))

    def keep_surfaces_left(self, left: dict) -> None:
        """DP-7894. ``{geometry id: what its surfaces that left had}``."""
        entries = self.entries()
        changed = False
        for entry in entries:
            told = left.get(str(entry.get('geometry_id'))) or {}
            if told != (entry.get('surfaces_left') or {}):
                entry['surfaces_left'] = told
                changed = True
        if changed:
            self._save(entries)

    @staticmethod
    def _moving_solid(entry: dict, polydata, matrix, uuids):
        """What writes the moved solid of *entry*, or ``None`` without one.

        DP-7006. A surface made from a solid (``cad_superseded_by``) is what
        is meshed, and the solid beside it is only where it came from.
        """
        if not is_cad_entry(entry):
            return None
        faces = None if uuids is None else moves.patch_numbers(
            entry, polydata, uuids)

        def write(revision: int, folder: Path) -> dict:
            destination = folder / f'rev{revision}.brep'
            factor = GeometryArtifactStore._unit_factor(read_back_unit(entry))
            answer = moves.solid_moved(
                entry['cad_artifact'], matrix, destination,
                unit_factor=factor, faces=faces)
            if answer.get('joined'):
                table = cad_faces.patch_faces(entry) or {}
                joined = set(answer['joined'])
                raise moves.BodyNotApart(
                    patch.get('name') for patch in entry.get('patches') or ()
                    if joined & {face for member in patch.get('members') or [patch]
                                 for face in table.get(
                                     str(member.get('patch_uuid'))) or ()})
            grown = moves.ratio(matrix)
            facets = stored_tessellation(entry)
            if not facets.get('relative') and facets.get('linear_deflection'):
                facets['linear_deflection'] = \
                    float(facets['linear_deflection']) * grown
            own = tessellation_override(entry)
            if own and own.get('linear_deflection_m'):
                own = {**own, 'linear_deflection_m':
                       float(own['linear_deflection_m']) * grown}
            return {
                # The moved solid is a BREP written in metres.
                'cad_artifact': str(destination), 'unit': 'm',
                'reader_unit': 'm',
                'cad_unit_factor':
                    float(entry.get('cad_unit_factor', 1.0)) * factor,
                **({'tessellation': facets, 'tessellation_unit': 'm'}
                   if facets else {}),
                **({'tessellation_override': own} if own else {}),
                **moves.moved_records(entry, answer['faces'], revision, matrix,
                                      uuids),
            }
        return write

    def split(self, geometry_id: str, *, replace_source: bool = False,
              names: dict | None = None) -> list[dict]:
        """Split an imported artifact into connected-component artifacts.

        DP-7418. Each part holds the boundaries of *entry* it has triangles
        of. *names* is the surface list's name for a patch uuid.
        """
        from .patches.carried import Carrier
        from .patches.manifest import records
        entries = self.entries()
        index, entry = self._entry(entries, geometry_id)
        polydata = self._polydata(entry)
        from vtkmodules.vtkFiltersCore import vtkPolyDataConnectivityFilter
        all_regions = vtkPolyDataConnectivityFilter()
        all_regions.SetInputData(polydata)
        all_regions.SetExtractionModeToAllRegions()
        all_regions.Update()
        count = int(all_regions.GetNumberOfExtractedRegions())
        if count < 2:
            raise ValueError('geometry has fewer than two connected components')
        created = []
        solids = {**self._artifact_solid_names(entry, polydata),
                  **self._patch_solid_names(entry)}
        used, taken = set(), {
            str(record.get('name')) for item in entries for record
            in records(item) if not (replace_source and item is entry)}
        for region in range(count):
            selected = vtkPolyDataConnectivityFilter()
            selected.SetInputData(polydata)
            selected.SetExtractionModeToSpecifiedRegions()
            selected.AddSpecifiedRegion(region)
            selected.Update()
            carrier = Carrier(keep=replace_source, taken=taken, used=used,
                              names=names)
            output = carrier.add(entry, selected.GetOutput(), solids)
            taken = carrier.taken
            created.append(self._new_derived_entry(
                output, name=f'{entry["name"]}_part_{region + 1}',
                suffix='.stl', derived_from=[geometry_id], operation='split',
                carrier=carrier))
        if replace_source:
            entries.pop(index)
        entries.extend(created)
        self._save(entries)
        return created

    def split_by_angle(self, geometry_id: str, *, angle_deg=None,
                       min_area_fraction=None,
                       preview: bool = False) -> dict:
        """Cut a tessellated surface into boundaries along its feature edges.

        Plan 28 WP7. The pass is :func:`split_by_feature_angle`; this method
        is what makes its result *the geometry*: a new revision of kind
        ``split`` whose STL is one named solid per region, and a patch record
        per region so both engines receive the pieces through the seams
        they already read. ``preview`` returns the count and areas and
        writes nothing.

        F-27. A CAD entry may be cut too. Its tessellation is what gets
        cut, never the solid model, and the cut is constrained to stay
        inside one CAD face, so every piece still knows which face it came
        from -- recorded as ``cad_face_index`` on each patch and as
        ``cad_face_map`` on the entry. The cut surface then becomes the
        geometry both engines mesh (``cad_superseded_by``): a user who asks
        for boundaries along feature edges means them for the mesh, and
        leaving Gmsh to mesh the uncut solid would have honoured the request
        in one engine and ignored it in the other.
        """
        from .features.manifest import DEFAULT_FEATURE_ANGLE_DEG
        from .patches.feature_split import split_by_feature_angle

        entries = self.entries()
        index, entry = self._entry(entries, geometry_id)
        angle = DEFAULT_FEATURE_ANGLE_DEG if angle_deg is None else angle_deg
        if min_area_fraction is None:
            # DP-6094. A re-split that names no smallest piece keeps the one
            # the last split (the import's) was made with, so the two cuts
            # of one file agree.
            min_area_fraction = float(
                (entry.get('last_split') or {}).get('min_area_fraction') or 0.0)
        polydata = self._polydata(entry)
        # R107/R108. A multi-solid STL already says where its boundaries are.
        # Splitting across those solids merged `wall_converging` and
        # `wall_diverging` into one 480-facet face and threw all four names
        # away; the source solids constrain the cut and supply the names.
        solids = self._source_solid_names(entry)
        groups = (self._face_id_array(polydata)
                  if len(solids) > 1 or entry.get('cad_artifact') else None)
        result = split_by_feature_angle(
            polydata, angle_deg=angle,
            min_area_fraction=min_area_fraction, groups=groups)
        summary = result.summary()
        if preview:
            return {'geometry_id': geometry_id, 'revision': int(entry['revision']),
                    'preview': True, **summary}
        if result.count < 2:
            raise ValueError(
                f'no feature edge sharper than {float(angle):g} degrees: the '
                'surface stays one boundary')
        owners = self._region_owners(result, groups)
        named = {region: solids[owner] for region, owner in owners.items()
                 if owner in solids}
        # DP-7410. Which boundary each piece was cut from, so that what a
        # person set on it, and the name they gave it, go to its pieces.
        sources = self._region_sources(entry, polydata, result)
        base = str(entry.get('name') or entry['geometry_id'])
        for region, found in sources.items():
            if region not in named and len(found) == 1 and not re.fullmatch(
                    rf'{re.escape(base)}(_\d+)?|face\d+', found[0][1]):
                named[region] = found[0][1]
        patches, regions = self._split_records(
            entry, result, region_solids=named)
        for record in patches:
            found = sources.get(int(record['source_ref']['face_index']))
            if found:
                record['source_ref']['split_from'] = [
                    patch_uuid for patch_uuid, _name in found]
        metadata = {
            'kind': 'split', 'patches': patches, 'regions': regions,
            'split_report': summary,
            'last_split': {'angle_deg': float(result.angle_deg),
                           'min_area_fraction': float(result.min_area_fraction),
                           'count': result.count},
        }
        if entry.get('cad_artifact'):
            for record in patches:
                face = int(record['source_ref']['face_index'])
                if face in owners:
                    record['source_ref']['cad_face_index'] = int(owners[face])
            metadata['cad_face_map'] = {str(region): int(owner)
                                        for region, owner in owners.items()}
            metadata['cad_superseded_by'] = 'geometry.patches.split_by_angle'
        return self._replace_artifact_revision(
            entries, index, entry, result.polydata, metadata)

    def convert_cad_to_surface(self, geometry_ids=None, *, tessellation=None,
                               preview: bool = False) -> dict:
        """Turn solid-model sources into surface files, on request.

        Plan 42 SG22 Q1 (user, 2026-10-11). A case that mixes STEP/IGES/BREP
        with STL/OBJ cannot go to Gmsh, which imports one kind per job. This
        is the explicit way out: each chosen CAD source is faceted at a stated
        chord tolerance and angle and written as a surface revision, after
        which the entry counts as a surface (``cad_superseded_by``) and the
        case is surface-only for both engines. Nothing is converted unless
        this is called; the solid model stays in the entry as provenance and
        ``converted_from_cad`` records what the surface was made from.

        ``tessellation`` overrides the deflection the source was faceted at
        (metres and degrees); without it the stored facets are kept. With
        ``preview`` the numbers are measured and nothing is written.
        """
        entries = self.entries()
        wanted = [str(item) for item in geometry_ids or ()]
        for geometry_id in wanted:
            self._entry(entries, geometry_id)
        chosen = [entry['geometry_id'] for entry in entries
                  if is_cad_entry(entry)
                  and (not wanted or entry['geometry_id'] in wanted)]
        if not chosen:
            raise ValueError(
                'there is no solid model (STEP, IGES or BREP) to convert: '
                'every source in this case is already a surface')
        converted = []
        for geometry_id in chosen:
            entries = self.entries()
            index, entry = self._entry(entries, geometry_id)
            stored = stored_tessellation(entry)
            params = tessellation_params({**stored, **(tessellation or {})})
            wanted_values = dataclasses.asdict(params)
            refacet = bool(tessellation) and any(
                key not in stored or stored[key] != value
                for key, value in wanted_values.items()
                if key in (tessellation or {}))
            if refacet:
                from .cad import read_cad

                shape, _model = read_cad(entry['cad_artifact'])
                # Plan 54 T1: a deflection left to the size is resolved
                # first, so the record holds the number used.
                polydata, params, _errors = _facets_in_metres(
                    shape, params, self._unit_factor(read_back_unit(entry)))
                wanted_values = dataclasses.asdict(params)
            else:
                polydata = self._polydata(entry)
            origin = {
                'cad_artifact': str(entry['cad_artifact']),
                'linear_deflection_m': float(wanted_values['linear_deflection']),
                'angular_deflection_deg': float(
                    wanted_values['angular_deflection_deg']),
                'relative': bool(wanted_values['relative']),
                'refaceted': refacet,
                'triangles': int(polydata.GetNumberOfCells())}
            record = {'geometry_id': geometry_id,
                      'name': str(entry.get('name') or geometry_id),
                      'revision': int(entry['revision']),
                      'file': None, **origin}
            if not preview:
                updated = self._replace_artifact_revision(
                    entries, index, entry, polydata, {
                        'cad_superseded_by': CONVERT_OPERATION,
                        'converted_from_cad': origin,
                        'tessellation': wanted_values,
                        'tessellation_unit': 'm'})
                record['revision'] = int(updated['revision'])
                record['file'] = str(updated['artifact'])
            converted.append(record)
        return {'preview': preview, 'converted': converted,
                'files_written': [] if preview else [
                    item['file'] for item in converted]}

    def split_interfaces(self, geometry_ids=None, *, preview: bool = False,
                         names: dict | None = None,
                         bodies: dict | None = None,
                         within: str = '') -> dict:
        """Cut an assembly's shared walls away from the walls it shares with nobody.

        DP-421. OpenFOAM 13 writes a conjugate assembly as one surface per
        interface plus one for the outer skin (``multiRegion/CHT/heatedDuct``),
        and FoamMesh had no way to produce that shape: an imported body is one
        closed surface, and one closed surface can be typed one thing. This is
        the cut that makes the shape authorable.

        The cut is exact and needs no tolerance. A conformal interface is drawn
        twice, once by each body, from the *same* welded nodes -- the copies
        differ only in winding -- so a node triple carried by two shells is a
        shared face and nothing else is.

        Each body keeps a new revision holding only the faces it shares with
        nobody; each interface becomes a geometry of its own, named
        ``<a>_to_<b>``, and names both bodies as its sides, each with the
        point inside it that ``mode insidePoint`` needs. A body that shares nothing is left
        untouched, which is the answer for the single-region models that are
        most of the catalogue. ``preview`` measures and writes nothing.

        *names* maps a geometry id to the name the project tree gives its
        body (DP-6106): a person who named the bodies ``hot_fluid`` and
        ``pipe_solid`` gets ``hot_fluid_to_pipe_solid``, not names made from
        the files they were imported from.

        *bodies* maps a geometry id to the bodies its file holds, each
        ``{'volume', 'name', 'patches'}`` (DP-7693): two solids of one file
        that touch are two bodies. A file it says nothing of is one body.
        *within* says why two bodies of one file stay as they are, if they do.
        """
        from .interface_split import split_assembly

        entries = self.entries()
        if geometry_ids:
            chosen = [self._entry(entries, str(item)) for item in geometry_ids]
        else:
            chosen = list(enumerate(entries))
        held = [self._bodies_in(entry, (bodies or {}).get(
            str(entry['geometry_id']))) for _index, entry in chosen]
        if sum(map(len, held)) < 2:
            raise ValueError(
                'an interface is a wall two bodies share, so the cut needs at '
                'least two bodies; this case has '
                f'{sum(map(len, held))}')
        labels = self._interface_labels(
            [{'geometry_id': (entry['geometry_id'] if len(found) == 1
                              else None),
              'name': body['name'] or entry.get('name')}
             for (_index, entry), found in zip(chosen, held)
             for body in found], names)
        staging = None
        if not preview:
            staging = self.root / '_interface_split'
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)
        paths = [entry['artifact'] for _index, entry in chosen]
        words = iter(labels)
        named = {path: [(next(words), body['solids']) for body in found]
                 for path, found in zip(paths, held)}
        # DP-7692. Every piece finds its file and its body here, before the
        # first of them is written.
        of_label = {label: (entry, body)
                    for (_index, entry), path, found in zip(
                        chosen, paths, held)
                    for (label, _solids), body in zip(named[path], found)}
        of_path = dict(zip(paths, chosen))
        record = split_assembly(
            paths, labels={path: found[0][0]
                           for path, found in named.items()},
            directory=staging, bodies=named, within=within)
        result = {
            'is_assembly': bool(record['is_assembly']),
            'warnings': list(record['warnings']),
            'not_cut': [
                {'between': [of_label[label][0]['geometry_id']
                             for label in item['between']],
                 'volumes': [of_label[label][1]['volume']
                             for label in item['between']],
                 'reason': item['reason']} for item in record['not_cut']],
            'bodies': [], 'interfaces': [],
        }
        hosted = {item['host']: item for item in record['interfaces']
                  if item.get('host')}
        for item in record['externals']:
            index, entry = of_path[item['source']]
            body = {'geometry_id': entry['geometry_id'], 'name': item['name'],
                    'faces': int(item['triangles']),
                    'removed': int(item['removed']),
                    'revision': int(entry['revision'])}
            if not preview and item['source'] in hosted:
                body.update(self._become_the_interface(
                    entries, index, entry, hosted[item['source']]))
            elif not preview and item['removed'] and item.get('path'):
                # Only a body that lost faces gets a revision. Re-writing one
                # that shares nothing would change its fingerprint, and every
                # downstream record keyed on that fingerprint, to say the same
                # thing it already said.
                # DP-7567. With the points as the cut wrote them, so that the
                # skin still meets the interface, which is a copy of its file.
                cut = moves.with_stored_points(
                    self._polydata({'artifact': item['path']}), item['path'])
                # CHT1. The kept skin stays under the solid name the manifest
                # already keys it by. The cut's label is a word made from the
                # entry's NAME, which is not the solid's: MEASURED live on
                # `01_hot_fluid_r10mm_L500mm`, whose digit-led name became
                # `body1` while the manifest went on calling its solid
                # `solid_01_hot_fluid_r10mm_L500mm`, and castellation died on
                # `Unknown region name ... Valid region names are 1(body1)`.
                # The label stays the fallback for a body whose file names
                # nothing the cut could keep.
                kept = (self._artifact_solid_names(entry, cut)
                        or {0: item['name']})
                metadata = {'kind': 'interface_split',
                            'interface_split': {'removed': int(item['removed']),
                                                'kept': int(item['triangles'])}}
                if item.get('solids'):
                    # DP-6060. A body imported as several named solids keeps
                    # them: the cut is written one block per surviving solid,
                    # and the surfaces whose every face became the interface
                    # leave the entry instead of naming nothing.
                    kept, patches, dropped = self._kept_solid_records(
                        entry, item['solids'])
                    metadata['patches'] = patches
                    metadata['interface_split']['emptied'] = [
                        solid['name'] for solid in item['solids']
                        if not solid['triangles']]
                    body['dropped_patch_uuids'] = dropped
                    if entry.get('regions') and dropped:
                        gone = set(dropped)
                        metadata['regions'] = [
                            {**region, 'boundary_patch_uuids': [
                                value for value in
                                region.get('boundary_patch_uuids') or ()
                                if str(value) not in gone]}
                            for region in entry['regions']]
                metadata['solid_names'] = kept
                if is_cad_entry(entry):
                    # The solid still has the walls that were cut away, so
                    # the surface is what both meshers read from here on.
                    metadata['cad_superseded_by'] = SPLIT_OPERATION
                written = self._replace_artifact_revision(
                    entries, index, entry, cut, metadata)
                body['revision'] = int(written['revision'])
            result['bodies'].append(body)
        for item in record['interfaces']:
            joined = {'name': item['name'], 'between': list(item['between']),
                      'faces': int(item['triangles']),
                      'inside_shell': item['insideShell'],
                      'inside_point': item['inside'],
                      'geometry_id': None}
            # Both bodies are the interface's sides, each with the point
            # inside it; the first is the one whose zone the interface carves.
            joined['sides'] = [
                {'shell': side['shell'], 'inside_point': side['inside'],
                 'geometry_id': of_label[side['shell']][0]['geometry_id'],
                 'volume': of_label[side['shell']][1]['volume']}
                for side in item.get('sides') or ()]
            if not preview and item.get('path'):
                if item.get('host'):
                    imported = entries[of_path[item['host']][0]]
                    joined['hosted'] = True
                else:
                    imported = self.import_file(item['path'])
                joined['geometry_id'] = imported['geometry_id']
                joined['artifact'] = imported['artifact']
                joined['inside_geometry_id'] = of_label[
                    item['insideShell']][0]['geometry_id']
            result['interfaces'].append(joined)
        if not preview:
            self._mark_interfaces(result['interfaces'])
        return result

    def shared_walls_between(self, points, bodies: dict | None = None) -> list:
        """The bodies with a point of *points* in each that share a wall.

        ``[((volume, name), (volume, name), faces)]``; *bodies* is as
        :meth:`split_interfaces` takes it. Nothing is written.
        """
        from .interface_split import faces_drawn_twice, walls_between

        entries = [entry for entry in self.entries()
                   if not entry.get('interface_of')]
        paths = [str(entry['artifact']) for entry in entries]
        held = [self._bodies_in(entry, (bodies or {}).get(
            str(entry['geometry_id']))) for entry in entries]
        if sum(map(len, held)) < 2 or not faces_drawn_twice(paths):
            return []
        named, who = {}, {}
        for path, entry, found in zip(paths, entries, held):
            listed = (bodies or {}).get(str(entry['geometry_id'])) or [{}]
            named[path] = []
            for body in found:
                label = f'body {len(who)}'
                who[label] = (body['volume'], body['name']
                              or listed[0].get('name') or entry.get('name'))
                named[path].append((label, body['solids']))
        return [(who[first], who[second], faces) for first, second, faces
                in walls_between(paths, named, points)]

    @staticmethod
    def _bodies_in(entry: dict, listed) -> list[dict]:
        """The bodies of *entry*'s file: ``{'volume', 'name', 'solids'}``.

        Several only when each has solids of the file to itself; ``solids`` is
        ``None`` for a file that is one body.
        """
        from .interface_split import source_solids
        from .patches.manifest import rows
        from .patches.pieces import member_solid_names

        listed = list(listed or ())
        whole = [{'volume': listed[0]['volume'] if len(listed) == 1 else None,
                  'name': '', 'solids': None}]
        if len(listed) < 2:
            return whole
        solids = {str(row.get('patch_uuid')): set(member_solid_names(row))
                  for row in rows([entry])}
        found, taken = [], set()
        for body in listed:
            own = set().union(*(solids.get(str(uuid), set())
                                for uuid in body['patches']))
            if not own or own & taken:
                return whole
            taken |= own
            found.append({'volume': body['volume'], 'name': body['name'],
                          'solids': own})
        if not taken <= {name for name, _triples
                         in source_solids(entry['artifact'])}:
            return whole
        return found

    def _become_the_interface(self, entries: list[dict], index: int,
                              entry: dict, item: dict) -> dict:
        """*entry* as the one surface it shares with another body.

        DP-7692. A solid that fills a cavity shares every face it has, so no
        skin of it is left; the shared surface takes its place, and the solid
        keeps its file, its region and its body in the project tree.
        """
        old = [str(record['patch_uuid'])
               for record in entry.get('patches') or [entry]
               if record.get('patch_uuid')]
        fresh = str(uuid4())
        cut = moves.with_stored_points(
            self._polydata({'artifact': item['path']}), item['path'])
        metadata = {
            'kind': 'interface_split',
            'interface_split': {'removed': int(item['triangles']), 'kept': 0,
                                'interface': item['name']},
            'solid_names': {0: item['name']},
            'patches': [{'patch_uuid': fresh, 'name': item['name'],
                         'source_ref': {'original_name': item['name'],
                                        'face_index': 0},
                         'mapping_confidence': 1.0,
                         'confirmation_required': False}]}
        if entry.get('regions'):
            metadata['regions'] = [
                {**region, 'boundary_patch_uuids': [fresh]}
                for region in entry['regions']]
        if is_cad_entry(entry):
            metadata['cad_superseded_by'] = SPLIT_OPERATION
        written = self._replace_artifact_revision(
            entries, index, entry, cut, metadata)
        return {'revision': int(written['revision']),
                'dropped_patch_uuids': old}

    def _mark_interfaces(self, interfaces: list) -> None:
        """Say on each interface's entry which bodies it lies between.

        DP-6121. MEASURED live 2026-11-01 on the CHT tubes: an interface is
        imported like any file, and the preparation gave every entry without
        regions a fluid region of its own, so the three-body assembly
        prepared five regions -- `hot_fluid_to_pipe_solid` and
        `cold_fluid_to_pipe_solid` among them, each a sheet that bounds no
        volume. The mark is what the preparation leaves them out by.
        """
        marks = {str(item['geometry_id']): {
                     'name': item['name'],
                     'between': [side['geometry_id']
                                 for side in item.get('sides') or ()]}
                 for item in interfaces
                 if item.get('geometry_id') and not item.get('hosted')}
        if not marks:
            return
        entries = self.entries()
        for entry in entries:
            mark = marks.get(str(entry.get('geometry_id')))
            if mark is not None:
                entry['interface_of'] = mark
        self._save(entries)

    def keep_volumes_before(self, volumes: dict) -> None:
        """DP-8492. ``{interface: {volume row: type and point}}`` as the case
        had them before the cut wrote its own."""
        entries = self.entries()
        for entry in entries:
            was = volumes.get(str(entry.get('geometry_id')))
            if was and entry.get('interface_of'):
                entry['interface_of'] = {**entry['interface_of'],
                                         'volumes_before': was}
        self._save(entries)

    @staticmethod
    def _kept_solid_records(entry: dict, solids: list) -> tuple:
        """``(solid names, patch records, dropped patch uuids)`` after a cut.

        DP-6060. *solids* is the cut's count per source solid, in file order.
        The kept file holds the non-empty ones in that order, so the reader
        numbers them by position among the kept (or by their own ``face<N>``);
        each surviving patch record moves to its solid's new number, and a
        record whose solid was emptied is dropped with its patch identity
        returned, for the project tree to drop the row that showed it.
        """
        from .importers.stl_importer import face_ids_for

        kept_names = [str(solid['name']) for solid in solids
                      if int(solid.get('triangles') or 0)]
        emptied = {str(solid['name']) for solid in solids
                   if not int(solid.get('triangles') or 0)}
        numbers = dict(zip(kept_names, face_ids_for(kept_names)))

        def moved(record):
            # None when the record's solid was emptied; else the record with
            # its face number moved to where the kept file puts the solid.
            ref = dict(record.get('source_ref') or {})
            name = str(ref.get('original_name') or record.get('name') or '')
            if name in emptied:
                return None
            if name in numbers:
                ref['face_index'] = numbers[name]
                return {**record, 'source_ref': ref}
            return record

        records, dropped = [], []
        for record in entry.get('patches') or ():
            if record.get('members'):
                # A merged boundary keeps the members that still have faces.
                members = [moved(member) for member in record['members']]
                members = [member for member in members if member is not None]
                if members:
                    records.append({**record, 'members': members})
                    continue
                result = None
            else:
                result = moved(record)
            if result is None:
                if record.get('patch_uuid'):
                    dropped.append(str(record['patch_uuid']))
                continue
            records.append(result)
        names = {number: name for name, number in numbers.items()}
        return names, records, dropped

    @staticmethod
    def _interface_labels(entries: list[dict],
                          names: dict | None = None) -> list[str]:
        """One word per geometry, distinct, for the pieces to be named after.

        The names end up in ``<a>_to_<b>``, in a solid block, in a face zone
        and in a cell zone, so they have to be words OpenFOAM can read and
        they have to tell two bodies apart. A name that is neither is
        replaced rather than refused: the cut is worth more than the label,
        and the entry keeps its own name whatever this says.

        DP-6106. A name that starts with a digit loses only its leading
        digits: ``01_hot_fluid_r10mm_L500mm`` was thrown away whole for
        ``body1``, numbered in geometry-id order, so the interfaces of the
        CHT tubes read ``body1_to_body2`` with ``body1`` the COLD fluid,
        MEASURED live 2026-10-31.
        """
        labels: list[str] = []
        for position, entry in enumerate(entries, 1):
            name = str((names or {}).get(str(entry.get('geometry_id')))
                       or entry.get('name') or '').strip()
            cleaned = ''.join(
                character if character.isascii() and character.isalnum()
                else '_'
                for character in name).strip('_')
            cleaned = cleaned.lstrip('0123456789_')
            if not cleaned or not cleaned[0].isalpha():
                cleaned = f'body{position}'
            if cleaned in labels:
                cleaned = f'{cleaned}{position}'
            labels.append(cleaned)
        return labels

    @staticmethod
    def _source_solid_names(entry: dict) -> dict:
        """Face id -> solid name, for the solids the FILE carried.

        Only import-time records count. A record written by an earlier
        feature-angle split carries ``feature_angle_deg``; treating those as
        source solids would stop a re-split at a coarser angle from ever
        rejoining what a finer one cut.
        """
        names = {}
        for record in entry.get('patches') or ():
            for member in record.get('members') or [record]:
                ref = member.get('source_ref') or {}
                if 'feature_angle_deg' in ref:
                    continue
                face = GeometryArtifactStore._face_number(member)
                # DP-7410. The name the boundary has now, not the one the
                # file came with: a person may have given it another.
                name = record.get('name') or ref.get('original_name')
                if face is not None and name:
                    names[face] = str(name)
        return names

    @classmethod
    def _region_sources(cls, entry: dict, polydata, result) -> dict:
        """New region id -> ``[(patch uuid, name), ...]`` it was cut out of.

        The boundary with the most triangles in the region first.
        """
        import numpy as np

        from .patches.manifest import records

        current = records(entry)
        before = cls._face_id_array(polydata)
        after = cls._face_id_array(result.polydata)
        whole = [(str(item['patch_uuid']), str(item.get('name') or ''))
                 for item in current]
        if after is None:
            return {}
        if len(current) == 1:
            return {int(region): whole for region in np.unique(after)}
        if before is None or before.size != after.size:
            return {}
        owner = {}
        for item, found in zip(current, whole):
            for member in item.get('members') or [item]:
                face = cls._face_number(member)
                if face is not None:
                    owner[face] = found
        out = {}
        for region in np.unique(after):
            faces, counts = np.unique(before[after == region],
                                      return_counts=True)
            tally = {}
            for face, count in zip(faces, counts):
                if int(face) in owner:
                    tally[owner[int(face)]] = \
                        tally.get(owner[int(face)], 0) + int(count)
            if tally:
                out[int(region)] = sorted(tally, key=lambda key: -tally[key])
        return out

    @staticmethod
    def _face_number(record: dict) -> int | None:
        """The ``cadFaceId`` the triangles of *record* carry.

        DP-6994. A CAD face says so itself (``face_order``): its
        ``face_index`` counts within its body, so two bodies repeat it. A
        solid of a tessellated file has only the ``face_index``.
        """
        for number in (record.get('face_order'),
                       (record.get('source_ref') or {}).get('face_index')):
            if isinstance(number, int) and not isinstance(number, bool):
                return int(number)
        return None

    @classmethod
    def _faces_of(cls, record: dict, position: int) -> list[int]:
        """The face numbers *record* covers; its place where it says none."""
        faces = [cls._face_number(member)
                 for member in record.get('members') or [record]]
        faces = [face for face in faces if face is not None]
        return faces or [position]

    def face_names(self, geometry_id: str, shown: dict) -> dict:
        """``{face number: name}`` of one geometry, the number as text.

        DP-8051. *shown* is ``{patch_uuid: name}`` as the Geometry page has
        them; a surface it does not hold has the name of its own record.
        """
        _, entry = self._entry(self.entries(), geometry_id)
        names = {}
        for position, patch in enumerate(entry.get('patches', ())):
            name = shown.get(patch.get('patch_uuid')) or patch.get('name')
            for face in self._faces_of(patch, position):
                if name:
                    names[str(face)] = str(name)
        return names

    def _bound_to_faces(self, entry: dict, polydata, *, stem: str) -> dict:
        """The patch records of *entry* after a repair or a wrap wrote it.

        DP-7413. The triangles an operation added (a filled hole, the skin
        over an opening) went into the file as a solid no record named: the
        mesher made a boundary of it that the surface list never showed.
        They get a record here, a surface that has no triangle left loses
        its own, and *polydata* is numbered as the written file is read
        back. Empty where the surface has no numbered faces or no records.
        """
        import numpy as np
        from vtkmodules.util.numpy_support import vtk_to_numpy

        from .cad.surface_split import FACE_ID_ARRAY
        from .importers.stl_importer import face_ids_for

        ids = self._face_id_array(polydata)
        if ids is None or not entry.get('patches') \
                or Path(entry['artifact']).suffix.lower() != '.stl':
            return {}
        ids = np.array(ids, dtype=int)
        present = [int(face) for face in np.unique(ids)]
        names = {**self._artifact_solid_names(entry, polydata),
                 **self._patch_solid_names(entry)}
        held = [face for face in present if face >= 0]
        solids = {face: names.get(face, f'face{face}') for face in held}
        numbered = [re.fullmatch(r'face(\d+)', name) for name in solids.values()]
        plain = all(numbered)
        top = max([-1, *held, *(int(match.group(1)) for match in numbered
                                if match)])
        taken = {str(patch.get('name')) for patch in entry['patches']}
        made = {}
        for face in sorted((face for face in present if face < 0),
                           reverse=True):
            number = 1
            while f'{stem}_{number}' in taken or \
                    f'{stem}_{number}' in solids.values():
                number += 1
            name = f'{stem}_{number}'
            taken.add(name)
            top += 1
            # A file of face<N> solids is read by those numbers, and one
            # other name in it would renumber them all.
            solids[top] = f'face{top}' if plain and held else name
            made[face] = (top, name)
        for face, (number, _name) in made.items():
            ids[ids == face] = number
        order = sorted(solids)
        final = dict(zip(order, face_ids_for([solids[key] for key in order])))

        cells = vtk_to_numpy(polydata.GetPolys().GetConnectivityArray())
        corners = (cells.reshape(-1, 3)
                   if cells.size == 3 * ids.size else None)

        def beside(number):
            """The surfaces that share a point with the added triangles."""
            if corners is None:
                return []
            edge = np.unique(corners[ids == number])
            near = np.isin(corners, edge).any(axis=1) & (ids != number)
            return [int(face) for face in np.unique(ids[near])]

        by_solid = {solids[face]: face for face in held}

        def faces_of(record):
            """Its faces in the file; ``None`` where it names none at all."""
            said = [str(ref['original_name']) for ref in
                    record.get('source_refs') or [record.get('source_ref') or {}]
                    if ref.get('original_name')]
            found = [by_solid[name] for name in said if name in by_solid]
            face = self._face_number(record)
            if not found and face in final and face in held:
                return [face]
            return found if said or face is not None else None

        def moved(record):
            faces = faces_of(record)
            if faces is None:
                return record
            if not faces:
                return None
            number = final[faces[0]]
            if len(faces) > 1 or number == faces[0]:
                return record
            out = {**record, 'source_ref': {
                **(record.get('source_ref') or {}), 'face_index': number}}
            if record.get('face_order') is not None:
                out['face_order'] = number
            return out

        patches, owner = [], {}
        for record in entry['patches']:
            parts = record.get('members') or [record]
            kept = [part for part in map(moved, parts) if part is not None]
            if not kept:
                continue
            if record.get('members'):
                kept = [{**record, 'members': kept, 'source_refs': [
                    dict(ref) for part in kept for ref in
                    part.get('source_refs') or [part.get('source_ref') or {}]]}]
            patches += kept
            for part in parts:
                for face in faces_of(part) or ():
                    owner[face] = str(record.get('patch_uuid'))
        # A solid of an earlier operation that no record names gets one too.
        for face in held:
            if face not in owner:
                name = solids[face]
                while name in taken:
                    name += '_1'
                taken.add(name)
                made[face] = (face, name)
        if not made and len(patches) == len(entry['patches']) and all(
                final[face] == face for face in held):
            return {}
        created, added = [], []
        for number, name in made.values():
            record = {
                'patch_uuid': str(uuid4()), 'name': name,
                'source_ref': {
                    'file': None, 'body_index': 0,
                    'face_index': final[number],
                    'original_name': solids[number],
                    'beside': sorted({owner[face] for face in beside(number)
                                      if face in owner})}}
            added.append(record)
            created.append({'new_face_id': final[number],
                            'assigned_patch': name,
                            'patch_uuid': record['patch_uuid']})
        patches += added
        shown = self._face_id_array(polydata)
        for face, number in final.items():
            shown[ids == face] = number
        polydata.GetCellData().GetArray(FACE_ID_ARRAY).Modified()
        standing = {str(record.get('patch_uuid')) for record in patches}
        regions = [{**dict(region), 'boundary_patch_uuids': [
            item for item in region.get('boundary_patch_uuids') or ()
            if str(item) in standing]} for region in entry.get('regions') or ()]
        for record in added:
            near = set(record['source_ref']['beside'])
            for region in regions:
                if len(regions) == 1 or near & set(
                        map(str, region['boundary_patch_uuids'])):
                    region['boundary_patch_uuids'].append(
                        record['patch_uuid'])
        return {'patches': patches, 'regions': regions, 'created': created}

    @staticmethod
    def _face_id_array(polydata):
        """The per-cell ``cadFaceId`` values as numpy, or None if untagged."""
        from vtkmodules.util.numpy_support import vtk_to_numpy

        from .cad.surface_split import FACE_ID_ARRAY
        array = polydata.GetCellData().GetArray(FACE_ID_ARRAY)
        if array is None:
            return None
        return vtk_to_numpy(array).reshape(-1)

    @classmethod
    def _region_owners(cls, result, groups) -> dict:
        """New region id -> the source face id it was cut out of.

        Empty unless the cut was constrained by source faces, in which case
        every region lies wholly inside one of them. This is the face map a
        CAD split keeps, and the route by which a piece of a named STL solid
        gets its name back.
        """
        if groups is None:
            return {}
        import numpy as np

        owners = np.asarray(groups).reshape(-1)
        regions = cls._face_id_array(result.polydata)
        if regions is None or regions.size != owners.size:
            return {}
        found = {}
        for region in np.unique(regions):
            inside = np.unique(owners[regions == region])
            if inside.size == 1:
                found[int(region)] = int(inside[0])
        return found

    @classmethod
    def _region_solids(cls, result, groups, solids: dict) -> dict:
        """New region id -> the name of the source solid it came from."""
        return {region: solids[owner]
                for region, owner in cls._region_owners(result, groups).items()
                if owner in solids}

    @staticmethod
    def _split_records(entry: dict, result,
                       region_solids: dict = None) -> tuple[list[dict], list[dict]]:
        """Patch and region records for a feature-angle split.

        ``original_name`` is the solid name the artifact is written with. A
        region cut out of a named source solid keeps that solid's name (R108:
        `venturi.stl` used to come back as `venturi_1..3`, having discarded
        `inlet`, `outlet`, `wall_converging` and `wall_diverging`); a solid cut
        into several pieces numbers them, and anything unattributed keeps the
        old ``face<id>`` convention the CAD path uses.
        """
        base = str(entry.get('name') or entry['geometry_id'])
        owned = region_solids or {}
        names = _split_patch_names(result.regions, owned, base)
        # DP-7431. The pieces are shown under the name the file gives.
        shown = {}
        for record in entry.get('patches') or ():
            ref = record.get('source_ref') or {}
            if ref.get('shown_name') and 'feature_angle_deg' not in ref:
                shown[ref.get('original_name')] = ref['shown_name']
        shown_names = _split_patch_names(result.regions, {
            region: shown.get(solid, solid)
            for region, solid in owned.items()}, base)
        patches = []
        for position, region in enumerate(result.regions):
            name = names[position]
            patches.append({
                'patch_uuid': str(uuid4()),
                'name': shown_names[position],
                'source_ref': {
                    'file': entry.get('source'), 'body_index': 0,
                    'face_index': int(region.face_id),
                    'original_name': (
                        name if owned.get(int(region.face_id))
                        and not _SOLID_WORD.search(name)
                        else f'face{int(region.face_id)}'),
                    'feature_angle_deg': float(result.angle_deg),
                    'area': float(region.area),
                },
            })
        regions = [{
            'region_uuid': str(uuid4()), 'name': base, 'region_type': 'fluid',
            'source_ref': {'file': entry.get('source'), 'body_index': 0,
                           'solid_index': 0},
            'boundary_patch_uuids': [item['patch_uuid'] for item in patches],
        }]
        return patches, regions

    @staticmethod
    def _solver_word(text: str) -> str:
        """*text* reduced to a word a solver dictionary can key on."""
        word = _SOLID_WORD.sub('_', str(text or '')).strip('_')
        if not word:
            return 'solid_1'
        return word if word[0].isalpha() else f'solid_{word}'

    @staticmethod
    def _shown_word(text: str) -> str:
        """*text* with its own letters, whatever the language, as one word."""
        text = unicodedata.normalize('NFC', text)
        return re.sub('_+', '_', ''.join(
            letter if letter == '_'
            or unicodedata.category(letter)[0] in 'LMN' else '_'
            for letter in text)).strip('_')

    @classmethod
    def _solid_names(cls, surface) -> tuple[dict, dict, list]:
        """``({position: solid name}, {solid name: name shown}, left out)``.

        The solid name is a word a snappy ``regions`` dictionary or a Gmsh
        physical group can carry as it is; no two are the same. DP-7431. The
        person is shown the name the file gives, in its own letters. DP-7429.
        Only a piece with a triangle has a place here; *left out* names the
        others.
        """
        from .importers.stl_importer import face_ids_for

        names = list(getattr(surface, 'solid_names', None) or ())
        array = cls._face_id_array(surface.polydata) if len(names) > 1 else None
        if array is None:
            held = {0}
        else:
            present = set(array.tolist())
            held = {position for position, face
                    in enumerate(face_ids_for(names)) if face in present}
        written = list(getattr(surface, 'written_names', None) or names)
        solids, shown, left_out = {}, {}, []
        for position, raw in enumerate(names or ['']):
            if position not in held:
                left_out.append(written[position])
                continue
            word = _SOLID_WORD.sub('_', str(raw)).strip('_') or f'solid_{position + 1}'
            if not word[0].isalpha():
                word = f'solid_{word}'
            candidate = word
            suffix = 2
            while candidate in solids.values():
                candidate = f'{word}_{suffix}'
                suffix += 1
            solids[position] = candidate
        # The names in English letters are shown as they are written for the
        # mesher, so they are settled before the others look for a free one.
        shown = {solid: solid for position, solid in solids.items()
                 if str((names or [''])[position]).isascii()}
        for position, solid in solids.items():
            if solid in shown:
                continue
            candidate = word = cls._shown_word(written[position]) or solid
            suffix = 2
            while candidate in shown.values():
                candidate = f'{word}_{suffix}'
                suffix += 1
            shown[solid] = candidate
        return solids, shown, left_out

    @classmethod
    def _names_by_face(cls, surface, solids: dict) -> dict:
        """*solids* by the ``cadFaceId`` its triangles carry."""
        from .importers.stl_importer import face_ids_for

        if cls._face_id_array(surface.polydata) is None:
            return dict(enumerate(solids.values()))
        ids = face_ids_for(list(getattr(surface, 'solid_names', None) or ()))
        return {ids[position] if position < len(ids) else position: name
                for position, name in solids.items()}

    @staticmethod
    def _solid_records(surface, shown: dict, *, source,
                       name: str) -> tuple[list[dict], list[dict]]:
        """Patch and region records for a multi-solid tessellated import.

        *surface* is the artifact as it was written; *shown* maps its solids
        to the names the person sees.
        """
        from .cad.surface_split import FACE_ID_ARRAY
        from .importers.stl_importer import face_ids_for

        polydata = surface.polydata
        solids = list(getattr(surface, 'solid_names', None) or ())
        if len(solids) < 2 or polydata.GetCellData().GetArray(
                FACE_ID_ARRAY) is None:
            return [], []

        def source_ref(solid, face_id):
            ref = {'file': str(source), 'body_index': 0,
                   'face_index': int(face_id), 'original_name': solid}
            if shown.get(solid, solid) != solid:
                ref['shown_name'] = shown[solid]
            return ref

        patches = [{
            'patch_uuid': str(uuid4()), 'name': shown.get(solid, solid),
            'source_ref': source_ref(solid, face_id),
        } for solid, face_id in zip(solids, face_ids_for(solids))]
        regions = [{
            'region_uuid': str(uuid4()), 'name': name, 'region_type': 'fluid',
            'source_ref': {'file': str(source), 'body_index': 0,
                           'solid_index': 0},
            'boundary_patch_uuids': [item['patch_uuid'] for item in patches],
        }]
        return patches, regions

    @staticmethod
    def _artifact_solid_names(entry: dict, polydata) -> dict[int, str]:
        """Face id -> solid name, for the solids the entry's artifact carries.

        DP-486. The fallback when the entry's patch records name nothing:
        the names are read off the revision being replaced, keyed the way
        the reader keyed them, so the revision written next carries the same
        ``solid`` blocks. A single-solid surface is named by the entry's
        ``source_ref`` -- the record the snappy ``regions`` key is generated
        from -- and by its file's header only when that record is silent.
        """
        artifact = Path(str(entry.get('artifact') or ''))
        if artifact.suffix.lower() != '.stl' or not artifact.is_file():
            return {}
        from .cad.surface_split import face_id_range
        from .importers.stl_importer import face_ids_for, solid_names
        names = solid_names(artifact)
        if len(names) >= 2:
            if face_id_range(polydata) is None:
                # The solids were not kept apart, and no one of their names
                # is the name of all of them.
                return {}
            return dict(zip(face_ids_for(names), names))
        recorded = (entry.get('source_ref') or {}).get('original_name')
        name = str(recorded) if recorded else (names[0] if names else None)
        return {0: name} if name else {}

    @staticmethod
    def _patch_solid_names(entry: dict) -> dict[int, str]:
        """Face id -> solid name, from the entry's patch records.

        The names the artifact's solids must carry for the snappy ``regions``
        dictionary generated from the same records to resolve. A record
        without an ``original_name`` (a CAD face) keeps the ``face<id>``
        default.
        """
        names: dict[int, str] = {}
        for record in entry.get('patches') or ():
            for member in (record.get('members') or [record]):
                original = (member.get('source_ref')
                            or {}).get('original_name')
                face = GeometryArtifactStore._face_number(member)
                if face is not None and original:
                    names.setdefault(face, str(original))
        return names

    def combine(self, geometry_ids: list[str], *, name: str | None = None,
                replace_sources: bool = False,
                names: dict | None = None) -> dict:
        """Combine two or more durable artifacts into one cleaned surface.

        DP-7415. Every boundary of every part is a boundary of the result.
        *names* is the surface list's name for a patch uuid.
        """
        from .patches.carried import Carrier
        from .patches.manifest import records
        ids = [str(item) for item in geometry_ids]
        if len(ids) < 2 or len(ids) != len(set(ids)):
            raise ValueError('combine requires at least two distinct geometry ids')
        entries = self.entries()
        selected = []
        for geometry_id in ids:
            _, entry = self._entry(entries, geometry_id)
            selected.append(entry)
        from vtkmodules.vtkFiltersCore import vtkAppendPolyData, vtkCleanPolyData
        append = vtkAppendPolyData()
        carrier = Carrier(keep=replace_sources, names=names, taken=(
            record.get('name') for item in entries for record in records(item)
            if not (replace_sources and item['geometry_id'] in ids)))
        for entry in selected:
            polydata = self._polydata(entry)
            append.AddInputData(carrier.add(entry, polydata, {
                **self._artifact_solid_names(entry, polydata),
                **self._patch_solid_names(entry)}))
        append.Update()
        clean = vtkCleanPolyData()
        clean.SetInputData(append.GetOutput())
        clean.Update()
        from .facets import facets_only
        combined = self._new_derived_entry(
            facets_only(clean.GetOutput()),
            name=name or 'combined_geometry', suffix='.stl',
            derived_from=ids, operation='combine', carrier=carrier)
        if replace_sources:
            entries = [item for item in entries if item['geometry_id'] not in set(ids)]
        entries.append(combined)
        self._save(entries)
        return combined

    def repair(self, geometry_id: str, operation: str, *, hole_size: float = 1e6,
               flip_normals: bool = False) -> dict:
        # Plan 26 WP7.1. Was `core/mesh/surface_repair.py`, the second of two
        # implementations of one job: three operations against this
        # catalogue's eight, dispatching to these same functions. The legacy
        # names still resolve, so this operation's public contract is
        # unchanged and the other five actions become reachable through it.
        from foammesh.core.geometry.diagnostics.repair import (
            apply_action, write_surface)
        entries = self.entries()
        index = next((i for i, item in enumerate(entries)
                      if item['geometry_id'] == geometry_id), None)
        if index is None:
            raise KeyError(geometry_id)
        entry = entries[index]
        if entry.get('interface_of') and operation == DROP_FRAGMENTS:
            raise ValueError(INTERFACE_STAYS)
        imported = import_surface(entry['artifact'])
        result = apply_action(
            imported.surfaces[0].polydata, operation,
            hole_size=hole_size, flip_normals=flip_normals)
        if is_cad_entry(entry):
            if not (_surface_changed(self._polydata(entry), result.polydata)
                    or result.changes.get('cells_flipped')):
                raise ValueError(NO_EFFECT)
            report = result.to_dict()
            return self._replace_artifact_revision(
                entries, index, entry, result.polydata, {
                    'kind': 'repaired', 'last_repair': report,
                    'repair_report': report,
                    'params': {'repair': operation, 'hole_size': hole_size,
                               'flip_normals': flip_normals},
                    'cad_superseded_by': REPAIR_OPERATION})
        artifact = Path(entry['artifact'])
        revision = self._free_revision(entry)
        destination = self.root / geometry_id / f'rev{revision}{artifact.suffix}'
        temporary = destination.with_suffix(f'.repair{artifact.suffix}')
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Plan 28 WP7. A split or multi-solid surface is written back as
        # named solids, so the patch records still describe the file. A
        # repair that discarded the ids leaves an artifact the records no
        # longer describe, and those records go rather than lie.
        from .cad.surface_split import face_id_range
        keeps_ids = face_id_range(result.polydata) is not None
        bound = {}
        if keeps_ids and artifact.suffix.lower() == '.stl':
            bound = self._bound_to_faces(
                entry, result.polydata, stem='repair_fill')
            self._write_polydata(result.polydata, temporary,
                                 names=self._patch_solid_names(bound or entry))
        else:
            # DP-362. A single-solid STL carries its patch identity in the
            # one name the file already has, and `_patch_solid_names` cannot
            # supply it -- that reads face indices, and a plain STL import
            # has none. Read it off the surface that was repaired.
            solid_names = [name for name in imported.surfaces[0].solid_names
                           if name]
            write_surface(
                result.polydata, temporary,
                solid_name=(solid_names[0] if len(solid_names) == 1
                            and not imported.surfaces[0].derived_names
                            else None))
        replace_retrying(temporary, destination)
        fingerprint = self.entry_fingerprint({'artifact': str(destination)})
        revision_record = {
            'revision': revision, 'kind': 'repaired',
            'parent_revision': int(entry['revision']), 'artifact': str(destination),
            'fingerprint': fingerprint,
            'provenance': {
                'operation': 'geometry.repair.apply',
                'params': {'repair': operation, 'hole_size': hole_size,
                           'flip_normals': flip_normals},
            },
            'report': result.to_dict(),
        }
        updated = {
            **self._numbered_anew(entry, fingerprint),
            'revision': revision, 'kind': 'repaired',
            'artifact': str(destination), 'fingerprint': fingerprint,
            'cells': int(result.polydata.GetNumberOfCells()),
            'points': int(result.polydata.GetNumberOfPoints()),
            'bbox': (list(result.polydata.GetBounds())
                     if result.polydata.GetNumberOfPoints() else None),
            'diagnostics': result.after.to_dict(),
            'last_repair': result.to_dict(),
            'revisions': [*entry.get('revisions', self._legacy_revision(entry)),
                          revision_record],
        }
        if bound:
            updated.update(patches=bound['patches'], regions=bound['regions'])
        if not entry.get('cad_artifact') and not keeps_ids \
                and len(entry.get('patches') or ()) > 1:
            updated.pop('patches', None)
            updated.pop('regions', None)
            revision_record['patches_dropped'] = True
        self._snapshot_cad(revision_record, updated)
        self._snapshot_patches(revision_record, updated)
        entries[index] = updated
        self._save(entries)
        return updated

    def preview_repair(self, geometry_id: str, operation: str, *,
                       hole_size: float = 1e6, flip_normals: bool = False) -> dict:
        from foammesh.core.geometry.diagnostics.repair import apply_action
        _, entry = self._entry(self.entries(), geometry_id)
        result = apply_action(
            self._polydata(entry), operation,
            hole_size=hole_size, flip_normals=flip_normals)
        return {
            **result.to_dict(), 'geometry_id': geometry_id,
            'base_revision': int(entry['revision']),
            'base_fingerprint': self.entry_fingerprint(entry),
        }

    def _tolerance_must_fit(self, plan: dict) -> None:
        """DP-9048. A tolerance larger than a tenth of the model is refused:
        1e9 m on a 0.43 m elbow welded it into a revision with no boundary."""
        stated = [float(value) for value in (
            (action.get('params') or {}).get('tolerance')
            for action in plan.get('actions', ())
            if action.get('enabled', True))
            if isinstance(value, (int, float))]
        if not stated:
            return
        _, entry = self._entry(self.entries(),
                               str(plan.get('geometry_id') or ''))
        box = entry.get('bbox') or ()
        if len(box) != 6:
            return
        diagonal = sum((box[i * 2 + 1] - box[i * 2]) ** 2
                       for i in range(3)) ** .5
        if diagonal <= 0:
            return
        limit = diagonal / 10
        if not all(0 <= value <= limit for value in stated):
            raise ValueError(
                'The repair tolerance does not fit this model. It must be '
                f'between 0 and {limit:.3g} m, a tenth of the model size.')

    def preview_repair_plan(self, plan: dict, *, progress=None, cancelled=None,
                            wanted=()) -> dict:
        self._tolerance_must_fit(plan)
        if plan.get('route') == 'cad':
            return self._preview_cad_repair_plan(
                plan, progress=progress, cancelled=cancelled, wanted=wanted)
        import time
        from .diagnostics.repair import TESSELLATED_ACTIONS, execute_action
        geometry_id = str(plan.get('geometry_id') or '')
        _, entry = self._entry(self.entries(), geometry_id)
        if plan.get('base_revision') is not None and \
                int(plan['base_revision']) != int(entry['revision']):
            raise ValueError('preview_stale')
        polydata = self._polydata(entry)
        # MEASURED: repairing a 37,240-triangle propeller with four
        # interpenetrating shells ran 57 minutes at a pegged core and 5.1 GB
        # before it was killed. `assess` runs before and after *every* action,
        # and each assessment re-runs the pairwise shell-intersection check, so
        # eight actions cost sixteen assessments of the most expensive check in
        # the product. One budget is shared across the whole repair, so that
        # cost is bounded once instead of per call.
        from .diagnostics.budget import (
            BudgetExceeded, budget_from_settings,
        )

        # The repair progress callback is ``progress(stage, fraction)``; the
        # budget reports ``(check, fraction, message)``. Adapted here, with the
        # message carried as the stage so a long check says what it is doing.
        budget = budget_from_settings('geometry.repair', on_progress=(
            (lambda check, fraction, message: progress(
                message or check, 0.0 if fraction is None else fraction))
            if callable(progress) else None))
        # Repair is work the user asked for and waits on, unlike an import that
        # happens on opening a file, so it gets a longer allowance than the
        # diagnostics default. Still bounded: the point is that it ends.
        if budget.maximum_seconds:
            budget.maximum_seconds *= 5
        before = assess(polydata, budget=budget)
        reports = []
        highlights = {}
        stopped = False
        enabled_actions = [item for item in plan.get('actions', ())
                           if item.get('enabled', True)]
        for action_index, action in enumerate(enabled_actions):
            if cancelled and cancelled():
                raise ValueError('operation_cancelled')
            action_id = action.get('action')
            if action_id not in TESSELLATED_ACTIONS:
                reports.append({'action': action.get('action'), 'status': 'skipped',
                                'detail': 'action is not available for tessellated geometry'})
                continue
            if entry.get('interface_of') and action_id == DROP_FRAGMENTS:
                reports.append({'action': action_id, 'status': 'skipped',
                                'detail': INTERFACE_STAYS})
                continue
            params = action.get('params') or {}
            diagnostics_before = assess(polydata, budget=budget).to_dict()
            started = time.perf_counter()
            if budget.cancelled:
                raise ValueError('operation_cancelled')
            if _repair_time_spent(budget):
                # Report it as stopped rather than run on. The alternative is
                # what this replaced: a repair with no upper bound and nothing
                # on screen.
                reports.append({'action': action_id, 'status': 'skipped',
                                'detail': REPAIR_STOPPED})
                stopped = True
                break
            output, changes = execute_action(polydata, action_id, params)
            for piece in changes.get('regions_dropped') or ():
                named = self._patch_solid_names(entry)
                shown = {self._face_number(member): str(record.get('name'))
                         for record in entry.get('patches') or ()
                         for member in record.get('members') or [record]}
                piece['surfaces'] = sorted({
                    shown.get(face) or named.get(face) or str(entry['name'])
                    for face in piece.get('faces') or [None]})
            elapsed = time.perf_counter() - started
            timeout = float(params.get('timeout_per_action_s', 600))
            if timeout < 30:
                raise ValueError('timeout_per_action_s must be at least 30 seconds')
            if elapsed > timeout:
                # Checked after the fact, so this reports an overrun rather
                # than preventing one; the budget above is the real bound.
                raise ValueError(
                    f'action_timeout: {action_id} exceeded {timeout:g} seconds')
            diagnostics_after = assess(output, budget=budget).to_dict()
            duration_ms = int((time.perf_counter() - started) * 1000)
            cell_ids = list(changes.get('cell_ids', ()))[:50_000]
            if cell_ids:
                highlights[action_id] = cell_ids
            reports.append({
                'action': action_id, 'params': dict(params),
                # DP-487. Judged on the surface, not the cell count: a weld
                # that merges points keeps every triangle and still changed
                # the surface, and one that merges nothing did not.
                'status': 'applied' if _surface_changed(polydata, output)
                or changes.get('cells_flipped') else 'no_effect',
                'metrics_before': {
                    'points': polydata.GetNumberOfPoints(),
                    'cells': polydata.GetNumberOfCells(),
                    'finding_count': sum(f['count'] for f in diagnostics_before['findings'])},
                'metrics_after': {
                    'points': output.GetNumberOfPoints(),
                    'cells': output.GetNumberOfCells(),
                    'finding_count': sum(f['count'] for f in diagnostics_after['findings'])},
                'entities_touched': max(
                    abs(output.GetNumberOfCells() - polydata.GetNumberOfCells()),
                    len(cell_ids), int(changes.get('cells_flipped', 0))),
                'duration_ms': duration_ms, 'detail': changes,
                'diagnostics_before': diagnostics_before,
                'diagnostics_after': diagnostics_after,
            })
            polydata = output
            if progress:
                progress(action_id, (action_index + 1) / max(1, len(enabled_actions)))
        from .wrap import _deviation
        final_diagnostics = assess(polydata).to_dict()
        result = {
            'plan_digest': plan.get('digest'), 'route': 'tessellated',
            'geometry_id': geometry_id, 'base_revision': int(entry['revision']),
            'base_fingerprint': self.entry_fingerprint(entry), 'entries': reports,
            'diagnostics_before': before.to_dict(),
            'diagnostics_after': final_diagnostics,
            'deviation': _deviation(self._polydata(entry), polydata),
            'remaining_findings': [
                f"{finding['kind']}: {finding['count']}"
                for finding in final_diagnostics['findings'] if finding['count']],
            'tolerances': {'working': next((
                float(item.get('params', {}).get('tolerance'))
                for item in plan.get('actions', ())
                if item.get('params', {}).get('tolerance') is not None), None),
                'model_census': {}},
            'highlights': highlights,
            '_polydata': polydata,
        }
        result['effect'] = self._repair_effect(entry, reports)
        if stopped:
            # DP-9346. A stopped repair is not offered as one that did little.
            result['effect']['outcome'] = 'stopped'
        # DP-7010. Said before it happens: the part stops being a solid.
        result['becomes_surface'] = is_cad_entry(entry)
        result['preview_digest'] = self._preview_digest(result, polydata)
        return result

    def _repair_effect(self, entry: dict, reports: list[dict]) -> dict:
        """What a tessellated repair plan would actually change, in one place.

        DP-487. Audit 0923 MA-03, case S1: the only selected action, a weld,
        merged 0 points, yet a new revision was written and shown as a
        repair. Two separate things can make a revision differ from its
        parent, and they are reported apart: what the actions did to the
        surface, and ``normalization`` -- the file being re-written from the
        surface as it was read, which drops facets the reader already
        discarded (``dropped_facets``) whatever the actions did.

        ``outcome`` is ``changed`` when an action changed the surface,
        ``normalized`` when none did but the re-write still resolves a
        finding, and ``none`` when a revision would be a copy of its parent.
        """
        applied = [item['action'] for item in reports if item['status'] == 'applied']
        idle = [item['action'] for item in reports if item['status'] == 'no_effect']
        normalization = None
        artifact = Path(str(entry.get('artifact') or ''))
        if artifact.suffix.lower() == '.stl' and artifact.is_file():
            from .importers.stl_importer import facet_count
            declared = facet_count(artifact)
            kept = int(self._polydata(entry).GetNumberOfCells())
            if declared is not None and declared > kept:
                normalization = {'dropped_facets': declared - kept,
                                 'declared': declared, 'read': kept}
        return {
            'outcome': ('changed' if applied else
                        'normalized' if normalization else 'none'),
            'applied': applied, 'no_effect': idle,
            'normalization': normalization,
        }

    def apply_repair_plan(self, plan: dict, *, progress=None, cancelled=None,
                          wanted=()) -> dict:
        self._tolerance_must_fit(plan)
        if plan.get('route') == 'cad':
            return self._apply_cad_repair_plan(
                plan, progress=progress, cancelled=cancelled, wanted=wanted)
        preview = self.preview_repair_plan(
            plan, progress=progress, cancelled=cancelled)
        expected_preview = plan.get('expected_preview_digest')
        if expected_preview and expected_preview != preview.get('preview_digest'):
            raise ValueError('preview_stale')
        entries = self.entries()
        index, entry = self._entry(entries, preview['geometry_id'])
        solid = is_cad_entry(entry)
        if (preview.get('effect') or {}).get('outcome') == 'stopped':
            raise ValueError(REPAIR_STOPPED)
        if (preview.get('effect') or {}).get('outcome') in (
                ('none', 'normalized') if solid else ('none',)):
            # DP-487. Every selected action left the surface as it was and
            # the file needs no re-write, so a new revision would be a copy
            # of its parent presented as a repair.
            raise ValueError(NO_EFFECT)
        public_report = {key: value for key, value in preview.items()
                         if key != '_polydata'}
        output = preview['_polydata']
        face_ids = output.GetCellData().GetArray('cadFaceId')
        present = ({int(face_ids.GetTuple1(i)) for i in range(output.GetNumberOfCells())}
                   if face_ids is not None else set())
        patches = list(entry.get('patches', ()))
        if patches:
            preserved, lost = [], []
            for position, patch in enumerate(patches):
                faces = [face for face in self._faces_of(patch, position)
                         if face in present]
                if faces:
                    preserved.append({'patch_uuid': patch['patch_uuid'],
                                      'new_face_ids': faces})
                else:
                    lost.append({
                        'patch_uuid': patch['patch_uuid'],
                        'reason': 'no cells remain after tessellated repair'})
        else:
            preserved = ([{'patch_uuid': entry.get('patch_uuid'), 'new_face_ids': []}]
                         if entry.get('patch_uuid') else [])
            lost = []
        unmapped = sum(1 for i in range(output.GetNumberOfCells())
                       if face_ids is not None and int(face_ids.GetTuple1(i)) < 0)
        public_report['patch_map'] = {
            'preserved': preserved, 'split': [], 'merged': [], 'lost': lost,
            'created': ([{'new_face_id': -1, 'assigned_patch': 'repair_fill_1'}]
                        if unmapped else []),
            'unmapped_triangles': unmapped,
            'method': 'topology_preserved' if not unmapped else 'geometric_match',
        }
        return self._replace_artifact_revision(
            entries, index, entry, preview['_polydata'], {
                'kind': 'repaired', 'last_repair': public_report,
                'repair_report': public_report,
                'plan_digest': plan.get('digest'),
                **({'cad_superseded_by': REPAIR_OPERATION} if solid else {}),
            })

    def _preview_cad_repair_plan(self, plan: dict, *, progress=None,
                                 cancelled=None, brep_to=None,
                                 wanted=()) -> dict:
        """The CAD repair preview. OCCT heals in a worker (Plan 35 CR7).

        What can be refused without the B-Rep -- no CAD source, a stale base
        revision -- is refused here, before a worker starts. ``brep_to``
        keeps the healed solid the worker wrote at that path and names it
        ``_brep_path`` in the preview, for an apply to move into place.
        """
        from .cad import worker_client

        if worker_client.in_worker():
            return self._preview_cad_repair_plan_here(
                plan, progress=progress, cancelled=cancelled, wanted=wanted)
        self._cad_repair_entry(plan)
        with self._cad_repair_in_worker(plan, progress, cancelled,
                                        wanted) as preview:
            healed = preview.pop('_brep_path', None)
            if brep_to is not None and healed:
                Path(brep_to).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(healed, brep_to)
                preview['_brep_path'] = str(brep_to)
            return preview

    def _cad_repair_entry(self, plan: dict) -> dict:
        """The entry a CAD repair plan heals, or the refusal it gets first."""
        _, entry = self._entry(self.entries(), str(plan.get('geometry_id') or ''))
        if not is_cad_entry(entry):
            raise ValueError('CAD repair requires a B-Rep source revision')
        if plan.get('base_revision') is not None and \
                int(plan['base_revision']) != int(entry['revision']):
            raise ValueError('preview_stale')
        return entry

    @contextmanager
    def _cad_repair_in_worker(self, plan: dict, progress, cancelled,
                              wanted=()):
        """Heal and re-facet in a worker; yields the preview it computed.

        The preview is the one :meth:`_preview_cad_repair_plan_here` returns,
        with the healed facets read back and ``_brep_path`` naming the healed
        solid, which exists only inside the ``with`` block. The worker cannot
        stream the healing stages, so progress is reported as a start and an
        end; cancelling stops the worker.
        """
        from .cad import worker_client

        if progress is not None:
            progress('cad.worker', 0.0)
        try:
            with worker_client.call(
                    'cad.repair_preview',
                    {'case_path': str(self.case_path.resolve()),
                     'plan': dict(plan), 'wanted': sorted(wanted)},
                    label='CAD repair', cancelled=cancelled) as answer:
                surface = answer['tessellation']
                brep = answer['brep']
                if worker_client.file_digest(brep['path']) != brep['sha256']:
                    raise worker_client.CadWorkerError(
                        'the CAD worker wrote a healed shape that changed '
                        'before it was read', reason='digest_mismatch')
                preview = {
                    **answer['preview'],
                    '_polydata': worker_client.read_polydata(
                        surface['path'], surface['sha256']),
                    '_params': tessellation_params(answer['params']),
                    '_unit_factor': float(answer['unit_factor']),
                    '_patch_map': answer['patch_map'],
                    '_brep_path': brep['path'],
                }
                if progress is not None:
                    progress('cad.worker', 1.0)
                yield preview
        except worker_client.CadWorkerCancelled as error:
            raise ValueError('operation_cancelled') from error

    def _preview_cad_repair_plan_here(self, plan: dict, *, progress=None,
                                      cancelled=None, wanted=()) -> dict:
        from .cad import read_cad
        from .cad.healing_pipeline import (
            CadRepairAction, OcctHealingBackend, execute)
        from .wrap import _deviation
        geometry_id = str(plan.get('geometry_id') or '')
        entry = self._cad_repair_entry(plan)
        shape, _model = read_cad(entry['cad_artifact'])
        actions = [CadRepairAction(
            str(item.get('action')), dict(item.get('params') or {}),
            bool(item.get('enabled', True))) for item in plan.get('actions', ())]
        # F-11. The healed solid comes back in the unit the artifact reads
        # back in, while everything it is about to be compared and meshed
        # against is in metres. DP-08: that is `reader_unit`, not `unit` --
        # a metre-declaring STEP still hands OCCT millimetres.
        stored_factor = unit_factor = self._unit_factor(read_back_unit(entry))
        # DP-8122. A solid stored in metres is healed in millimetres, as it
        # was the first time (`_facets_in_metres`).
        if unit_factor == 1.0:
            unit_factor = 1e-3
            shape = _scaled_shape(shape, 1.0 / unit_factor)
        # DP-530. The plan's tolerances are in metres, as the Repair page
        # labels them; the shape is in `reader_unit`. They were handed to
        # OCCT raw, so the audit's G3 sew "at 0.0001 m" sewed its millimetre
        # STEP at 0.0001 mm -- and the same number on the repaired revision,
        # a BREP written in metres, would have meant metres.
        backend = OcctHealingBackend(
            unit_factor, wanted_boundaries(entry, wanted))
        self._state_small_face_size(actions, shape, entry, unit_factor)
        healed, healing = execute(
            shape, actions, backend=backend,
            progress=progress, cancelled=cancelled)
        if healing.cancelled:
            raise ValueError('operation_cancelled')
        timeout_failure = next((entry for entry in healing.entries
                                if entry['status'] == 'failed'
                                and 'wall-clock guard' in entry.get('detail', '')), None)
        if timeout_failure:
            raise ValueError(
                f"action_timeout: {timeout_failure['action']} {timeout_failure['detail']}")
        retessellate = next((item.get('params', {}) for item in plan.get('actions', ())
                             if item.get('action') == 'cad.retessellate'), {})
        # F-10. A repair re-facets the solid, and it does so at the deflection
        # the part was imported and judged at unless the plan asks for
        # another one; the fixed constants that used to stand here silently
        # coarsened or refined every repaired part.
        requested = {key: value for key, value in retessellate.items()
                     if key in {'linear_deflection', 'angular_deflection_deg',
                                'relative', 'parallel'}}
        params = tessellation_params({**stored_tessellation(entry), **requested})
        # Plan 54 T1. A deflection left to the part's size is resolved
        # before it is recorded, so the entry keeps the number used. T2: the
        # facet error is the one OCCT measured.
        after_surface, params, face_errors = _facets_in_metres(
            healed, params, unit_factor)
        healed_metres = _scaled_shape(healed, unit_factor)
        face_ids = after_surface.GetCellData().GetArray('cadFaceId')
        histogram = {}
        if face_ids is not None:
            for cell_id in range(after_surface.GetNumberOfCells()):
                face_id = str(int(face_ids.GetTuple1(cell_id)))
                histogram[face_id] = histogram.get(face_id, 0) + 1
        before_surface = self._polydata(entry)
        opened = _opened_part(shape, before_surface, healed, after_surface)
        if opened is not None:
            # DP-8122. A repair never leaves a part worse than it was.
            raise ValueError(
                f'This repair is not made: the part '
                f'{self._part_name(entry, opened)!r} is closed now and would '
                'be left open. Use a smaller tolerance, or select fewer '
                'repair actions.')
        diagnostics_after = assess(after_surface).to_dict()
        deviation = _deviation(before_surface, after_surface)
        max_deviation = plan.get('max_deviation')
        if max_deviation is not None and deviation['max'] > float(max_deviation):
            raise ValueError(
                f"deviation_exceeded: measured {deviation['max']}, "
                f"permitted {float(max_deviation)}")
        analysis_entry = next((item for item in healing.entries
                               if item['action'] == 'cad.analyze'), {})
        tolerance_census = analysis_entry.get('metrics_after', {}).get(
            'tolerance_census', {})
        result = {
            'plan_digest': plan.get('digest'), 'route': 'cad',
            'geometry_id': geometry_id, 'base_revision': int(entry['revision']),
            'base_fingerprint': self.entry_fingerprint(entry),
            'entries': healing.entries,
            'diagnostics_before': assess(before_surface).to_dict(),
            'diagnostics_after': diagnostics_after,
            'deviation': deviation,
            'remaining_findings': [
                f"{finding['kind']}: {finding['count']}"
                for finding in diagnostics_after['findings'] if finding['count']],
            'tolerances': {
                'working': next((float(item.get('params', {}).get('tolerance'))
                                 for item in plan.get('actions', ())
                                 if item.get('params', {}).get('tolerance') is not None),
                                1e-6),
                'model_census': tolerance_census},
            'measurement_boundary': healing.measurement_boundary,
            'retessellation': {
                **dataclasses.asdict(params),
                'unit_factor': float(stored_factor),
                'triangle_count': int(after_surface.GetNumberOfCells()),
                'per_face_triangles': histogram,
                'per_face_error_m': face_errors,
                'max_facet_error_m': (max(face_errors)
                                      if face_errors else None)},
            '_base_shape': shape, '_shape': healed_metres,
            '_polydata': after_surface, '_params': params,
            '_unit_factor': float(stored_factor),
        }
        result['_patch_map'] = backend.patch_map(
            shape, healed, patches_by_face(entry),
            result['tolerances']['working'])
        bare = self._left_bare(entry, result['_patch_map'], histogram)
        if bare:
            # DP-8123. Nor does it leave a face that no triangle draws: the
            # mesher is told of a boundary that is not in its file.
            raise ValueError(
                f'This repair is not made: {", ".join(bare)} would be left '
                'without triangles. Use a smaller tolerance or a smaller '
                'linear deflection, or remove the faces too small to mesh.')
        small = small_faces_report(entry, healing.entries,
                                   result['_patch_map'])
        if small:
            result['small_faces'] = small
        result['preview_digest'] = self._preview_digest(result, after_surface)
        return result

    def _left_bare(self, entry: dict, patch_map: dict, triangles: dict) -> list:
        """The boundaries drawn now that the healed facets draw no more.

        *triangles* counts them by the number of the healed face. A boundary
        the repair took away is not one of them: that is said by itself.
        """
        ids = self._face_id_array(self._polydata(entry))
        drawn = set() if ids is None else {int(face) for face in ids}
        table = cad_faces.patch_faces(entry) or {}
        now: dict[str, bool] = {}
        for uuid, face, _counted in _mapped_faces(patch_map):
            now[uuid] = now.get(uuid, False) or bool(triangles.get(str(face)))
        names = {str(member.get('patch_uuid')): str(
            member.get('name') or patch.get('name') or 'a face')
            for patch in entry.get('patches') or ()
            for member in patch.get('members') or [patch]}
        return sorted(names[uuid] for uuid, seen in now.items()
                      if not seen and uuid in names
                      and drawn & set(table.get(uuid) or ()))

    @staticmethod
    def _part_name(entry: dict, body: int) -> str:
        """The name of the solid at place *body* of the entry's CAD file."""
        return str(next(
            (region.get('name') for region in entry.get('regions') or ()
             if (region.get('source_ref') or {}).get('body_index') == body
             and region.get('name')), entry.get('name') or 'part'))

    @staticmethod
    def _state_small_face_size(actions, shape, entry, unit_factor) -> None:
        """DP-8060. A plan that gives the small faces no size of their own
        has them judged at the plan's tolerance, or at the one a suggested
        plan would carry."""
        from .cad.healing_pipeline import _NATIVE_TOLERANCE, _analyze
        from .repair_plan import working_tolerance
        missing = [item for item in actions if item.enabled
                   and item.action == 'cad.remove_small_faces'
                   and item.params.get('tolerance') is None]
        if not missing:
            return
        tolerance = next((float(item.params['tolerance']) for item in actions
                          if item.params.get('tolerance') is not None), None)
        if tolerance is None:
            tolerance = working_tolerance(
                _analyze(shape, _NATIVE_TOLERANCE,
                         unit_factor)['tolerance_census'], entry.get('bbox'))
        for item in missing:
            item.params['tolerance'] = tolerance

    def _apply_cad_repair_plan(self, plan: dict, *, progress=None,
                               cancelled=None, wanted=()) -> dict:
        staged = (self.root / str(plan.get('geometry_id') or 'cad')
                  / '.healed.staging.brep')
        try:
            preview = self._preview_cad_repair_plan(
                plan, progress=progress, cancelled=cancelled, brep_to=staged,
                wanted=wanted)
            return self._apply_cad_repair_preview(plan, preview)
        finally:
            staged.unlink(missing_ok=True)

    def _apply_cad_repair_preview(self, plan: dict, preview: dict) -> dict:
        expected_preview = plan.get('expected_preview_digest')
        if expected_preview and expected_preview != preview.get('preview_digest'):
            raise ValueError('preview_stale')
        entries = self.entries()
        index, entry = self._entry(entries, preview['geometry_id'])
        revision = self._free_revision(entry)
        root = self.root / entry['geometry_id']
        cad_artifact = root / f'rev{revision}.brep'
        surface_artifact = root / f'rev{revision}.stl'
        if preview.get('_brep_path'):
            # The worker wrote the healed solid; this process never held it.
            replace_retrying(preview['_brep_path'], cad_artifact)
        else:
            self._write_brep(preview['_shape'], cad_artifact)
        self._write_polydata(preview['_polydata'], surface_artifact)
        fingerprint = self._combined_fingerprint((cad_artifact, surface_artifact))
        report = {key: value for key, value in preview.items()
                  if not key.startswith('_')}
        report['patch_map'] = dict(preview['_patch_map'])
        entities = report['patch_map'].pop('entities', None) or {}
        if report['patch_map']['lost']:
            report['patch_map']['unmapped_triangles'] = int(
                preview['_polydata'].GetNumberOfCells())
        revision_record = {
            'revision': revision, 'kind': 'repaired',
            'parent_revision': int(entry['revision']),
            'artifact': str(surface_artifact), 'cad_artifact': str(cad_artifact),
            'fingerprint': fingerprint,
            'provenance': {'operation': 'geometry.repair.apply',
                           'plan_digest': plan.get('digest'),
                           'params': {'actions': plan.get('actions', ())}},
            'report': report,
        }
        polydata = preview['_polydata']
        # F-11. What was written is the healed solid in metres, so the entry
        # says metres; leaving the source unit there would scale it a second
        # time on every later read. DP-08: the repaired artifact is a BREP,
        # which reads back in the unit it was written in, so both facts move
        # together here -- unlike the copied STEP or IGES they came from.
        unit_factor = float(preview.get('_unit_factor', 1.0))
        repaired_unit = ('m' if unit_factor != 1.0
                         else read_back_unit(entry) or entry.get('unit'))
        override_after, source_after = override_after_repair(
            entry, plan, preview.get('_params'))
        updated = {
            **entry, 'revision': revision, 'kind': 'repaired',
            'unit': repaired_unit, 'reader_unit': repaired_unit,
            'cad_unit_factor': float(entry.get('cad_unit_factor', 1.0)) * unit_factor,
            'tessellation': dataclasses.asdict(
                tessellation_params(preview.get('_params')
                                    or stored_tessellation(entry))),
            'tessellation_unit': 'm',
            # Plan 54 T1/T2. A re-facet at a stated deflection is typed; the
            # facet error is the healed solid's. T4: a body with its own
            # deflection says so (`override_after_repair`).
            'tessellation_source': source_after,
            'facet_error': repaired_facet_error(report, revision),
            'artifact': str(surface_artifact), 'cad_artifact': str(cad_artifact),
            'fingerprint': fingerprint, 'cells': int(polydata.GetNumberOfCells()),
            'points': int(polydata.GetNumberOfPoints()),
            'bbox': list(polydata.GetBounds()),
            'diagnostics': assess(polydata).to_dict(), 'healing_report': report,
            'last_repair': report,
            'revisions': [*entry.get('revisions', self._legacy_revision(entry)),
                          revision_record],
        }
        patch_map = report['patch_map']
        if entry.get('patches'):
            updated.update(bound_to_repair(entry, patch_map))
        if patch_map.get('gmsh_faces'):
            updated['gmsh_faces'] = patch_map['gmsh_faces']
        else:
            updated.pop('gmsh_faces', None)
        # DP-7733. A repair keeps the body and may number its faces, curves
        # and points anew; a repair that left them all in place does not.
        numbered = {**(entry.get('numbered_by') or {}), **{
            str(dim): str(fingerprint) for dim, kept
            in enumerate(entities.get('kept') or [False] * 4) if not kept}}
        if numbered:
            updated['numbered_by'] = numbered
        if entities.get('counts'):
            updated['entity_counts'] = list(entities['counts'])
        else:
            updated.pop('entity_counts', None)
        if override_after is not None:
            updated['tessellation_override'] = override_after
        else:
            updated.pop('tessellation_override', None)
        self._snapshot_cad(revision_record, updated)
        entries[index] = updated
        self._save(entries)
        return updated

    @staticmethod
    def _write_brep(shape, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix('.tmp.brep')
        try:
            try:
                from OCC.Core.BRepTools import breptools
                written = breptools.Write(shape, str(temporary))
            except ImportError:
                from OCC.Core.BRepTools import BRepTools
                written = BRepTools.Write(shape, str(temporary))
            if written is False or not temporary.is_file():
                raise OSError('OCCT could not serialize repaired B-Rep')
            replace_retrying(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _preview_digest(report: dict, polydata) -> str:
        """Digest deterministic geometry + report fields, excluding timings."""
        import struct
        digest = hashlib.sha256()
        digest.update(str(report.get('plan_digest')).encode())
        for point_id in range(polydata.GetNumberOfPoints()):
            digest.update(struct.pack('<3d', *map(float, polydata.GetPoint(point_id))))
        for cell_id in range(polydata.GetNumberOfCells()):
            cell = polydata.GetCell(cell_id)
            ids = [cell.GetPointId(i) for i in range(cell.GetNumberOfPoints())]
            digest.update(struct.pack('<I', len(ids)))
            digest.update(struct.pack(f'<{len(ids)}q', *ids))
        return f'sha256:{digest.hexdigest()}'

    def rollback(self, geometry_id: str, target_revision: int) -> dict:
        entries = self.entries()
        index, entry = self._entry(entries, geometry_id)
        revisions = entry.get('revisions', self._legacy_revision(entry))
        target = next((item for item in revisions
                       if int(item['revision']) == int(target_revision)), None)
        if target is None:
            raise ValueError(f'geometry revision does not exist: {target_revision}')
        polydata = self._polydata({'artifact': target['artifact']})
        health = assess(polydata)
        updated = {
            **entry, 'revision': int(target['revision']),
            'kind': target.get('kind', 'imported'), 'artifact': target['artifact'],
            'fingerprint': target.get('fingerprint') or self.entry_fingerprint(target),
            'cells': int(polydata.GetNumberOfCells()),
            'points': int(polydata.GetNumberOfPoints()),
            'bbox': list(polydata.GetBounds()) if polydata.GetNumberOfPoints() else None,
            'diagnostics': health.to_dict(), 'revisions': revisions,
            'last_rollback': {'from_revision': entry['revision'],
                              'to_revision': int(target_revision)},
        }
        if target.get('cad_artifact'):
            updated['cad_artifact'] = target['cad_artifact']
        else:
            updated.pop('cad_artifact', None)
        if target.get('cad_settings'):
            # DP-6930. The unit, the deflection and the facet error describe
            # the files of one revision, so they go back with them.
            for key in CAD_REVISION_KEYS:
                updated.pop(key, None)
            updated.update(target['cad_settings'])
        elif not target.get('cad_artifact'):
            updated.pop('numbered_by', None)
            if target.get('numbered_by'):
                updated['numbered_by'] = dict(target['numbered_by'])
        was_cad = is_cad_entry(entry)
        if was_cad and not is_cad_entry(updated):
            self._snapshot_solid_patches(revisions, entry)
        for item in revisions:
            # DP-7414. What was merged since is there again on coming back.
            if int(item['revision']) == int(entry['revision']):
                self._snapshot_patches(item, entry)
        # Plan 28 WP7. A tessellated entry's patches belong to a
        # revision: a split made them and the revision before it had
        # none (or a different set). Returning to that revision returns
        # to its patches, or the records would name six solids in a
        # file that holds one.
        # DP-7690. A solid's revisions from before a body was deleted hold
        # more patches than the ones after it, so there each has its own.
        other_parts = (was_cad and is_cad_entry(updated)
                       and target.get('own_patches')
                       and removal.members(target) != removal.members(entry))
        if other_parts:
            self._own_patches(revisions, entry)
        if target.get('patches') and (other_parts or not (
                was_cad and is_cad_entry(updated))):
            updated['patches'] = [dict(item) for item in target['patches']]
            updated['regions'] = [dict(item) for item in target.get('regions') or ()]
        elif not target.get('cad_artifact'):
            updated.pop('patches', None)
            updated.pop('regions', None)
        self._keep_names(entry, updated)
        if is_cad_entry(updated) and target.get('patch_faces'):
            # DP-6993. The patches are the solid's, whichever revision of it
            # is shown; the numbers of their faces are the revision's. A
            # patch that revision did not have covers none of its faces.
            faces = {str(member.get('patch_uuid')): []
                     for patch in updated.get('patches') or ()
                     for member in patch.get('members') or [patch]}
            updated['patches'] = cad_faces.bind(
                updated.get('patches'), {**faces, **target['patch_faces']},
                updated.get('gmsh_faces'))
        if is_cad_entry(updated) and target.get('patch_places'):
            updated['patches'] = moves.put_back(
                updated.get('patches'), target['patch_places'])
        entries[index] = updated
        self._save(entries)
        return updated

    @staticmethod
    def _keep_names(entry: dict, restored: dict) -> None:
        """Give the boundaries of *restored* the names they have now.

        DP-7414. A name is a person's, not a revision's: a rename writes no
        revision, so going back must not undo it. A boundary that only the
        restored revision has comes back under the name it had last, numbered
        where that name is another's by now.
        """
        from .patches.manifest import records

        held = {str(item.get('patch_uuid')): item.get('name')
                for item in records(entry)}
        left = entry.get('surfaces_left') or {}
        back = records(restored)
        taken = {held[str(item.get('patch_uuid'))] for item in back
                 if str(item.get('patch_uuid')) in held}
        for item in back:
            name = held.get(str(item.get('patch_uuid')))
            if name is None:
                # DP-7894. The revision may be from before it was renamed.
                stem = (left.get(str(item.get('patch_uuid'))) or {}).get(
                    'name') or item.get('name')
                number = 1
                name = stem
                while name in taken:
                    name, number = f'{stem}_{number}', number + 1
                taken.add(name)
            item['name'] = name
        if restored.get('patches'):
            restored['patches'] = back
        elif back[0]['name'] != records(restored)[0]['name']:
            restored['patch_name'] = back[0]['name']

    def preview_wrap(self, geometry_id: str, *, cancelled=None, **parameters) -> dict:
        from .wrap import estimate
        from .wrap_process import wrap_apart
        _, entry = self._entry(self.entries(), geometry_id)
        source = self._polydata(entry)
        resolution = int(parameters.get('resolution', 64))
        sizing = estimate(
            source, resolution=resolution,
            smallest_feature=parameters.get('smallest_feature'))
        coarse_parameters = dict(parameters)
        coarse_parameters.pop('expected_revision', None)
        coarse_parameters.pop('smallest_feature', None)
        # The acceptance preview is meshed on a grid of at most
        # PREVIEW_RESOLUTION cells so that it stays quick; the smallest
        # feature has already been turned into `sizing.resolution`. DP-640
        # (field audit 0924 D-SH-10): the payload says which grid apply will
        # use, so nobody reads a coarse triangle count as the applied one.
        coarse_parameters['resolution'] = min(PREVIEW_RESOLUTION, sizing.resolution)
        # DP-7065. In a child process: VTK keeps the GIL through a filter,
        # and on a worker thread a long wrap froze the window for minutes.
        coarse, report = wrap_apart(source, cancelled=cancelled,
                                    **coarse_parameters)
        return {
            'geometry_id': geometry_id, 'base_revision': int(entry['revision']),
            'base_fingerprint': self.entry_fingerprint(entry),
            'experimental': True, **sizing.to_dict(),
            'coarse_preview': {
                'resolution': coarse_parameters['resolution'],
                'applied_resolution': int(sizing.resolution),
                'same_as_apply': (int(coarse_parameters['resolution'])
                                  == int(sizing.resolution)),
                'points': int(coarse.GetNumberOfPoints()),
                'cells': int(coarse.GetNumberOfCells()),
                'watertight': bool(report['diagnostics_after']['watertight']),
                'deviation': report['deviation'],
                'deviation_budget': report['smoothing_deviation_budget'],
                'patch_transfer': report['patch_transfer'],
                'new_skin_fraction': report['new_skin_fraction'],
                'volume': report.get('volume'),
                'warnings': list(report.get('warnings', ())),
                'triangle_count': int(coarse.GetNumberOfCells())},
        }

    def estimate_wrap(self, geometry_id: str, resolution: int = 64,
                      smallest_feature: float | None = None) -> dict:
        from .wrap import estimate
        _, entry = self._entry(self.entries(), geometry_id)
        return {'geometry_id': geometry_id, **estimate(
            self._polydata(entry), resolution=int(resolution),
            smallest_feature=smallest_feature).to_dict()}

    def apply_wrap(self, geometry_id: str, *, cancelled=None, **parameters) -> dict:
        from .wrap_process import wrap_apart
        entries = self.entries()
        index, entry = self._entry(entries, geometry_id)
        expected = parameters.pop('expected_revision', None)
        if expected is not None and int(expected) != int(entry['revision']):
            raise ValueError('preview_stale')
        output, report = wrap_apart(self._polydata(entry), cancelled=cancelled,
                                    **parameters)
        counts = report.get('patch_transfer', {}).get('per_patch_cells', {})
        preserved, lost = [], []
        for position, patch in enumerate(entry.get('patches', ())):
            faces = [face for face in self._faces_of(patch, position)
                     if counts.get(str(face), 0)]
            if faces:
                preserved.append({'patch_uuid': patch['patch_uuid'],
                                  'new_face_ids': faces})
            else:
                lost.append({'patch_uuid': patch['patch_uuid'],
                             'reason': 'no wrap triangles accepted nearest projection'})
        unassigned = int(report.get('patch_transfer', {}).get('unassigned', 0))
        new_skin = int(report.get('patch_transfer', {}).get(
            'new_skin', unassigned))
        report['patch_map'] = {
            'preserved': preserved, 'split': [], 'merged': [], 'lost': lost,
            'created': ([{'new_face_id': -1, 'assigned_patch': 'wrap_skin_1'}]
                        if new_skin else []),
            'unmapped_triangles': unassigned, 'method': 'nearest_projection',
        }
        return self._replace_artifact_revision(entries, index, entry, output, {
            'kind': 'wrapped', 'wrap_report': report,
        })

    @staticmethod
    def _legacy_revision(entry: dict) -> list[dict]:
        record = {
            'revision': int(entry.get('revision', 1)),
            'kind': entry.get('kind', 'imported'), 'parent_revision': None,
            'artifact': entry['artifact'], 'fingerprint': entry.get('fingerprint'),
            'provenance': {'operation': 'legacy.import'},
        }
        GeometryArtifactStore._snapshot_cad(record, entry)
        return [record]

    @classmethod
    def _allocate_revision(cls, entry: dict) -> int:
        """Return a fresh revision number above every recorded revision.

        Using ``max(existing) + 1`` rather than ``current + 1`` prevents a new
        apply from overwriting an intermediate revision's artifact after a
        rollback re-pointed ``current`` to an earlier revision (Appendix A §1.1).
        """
        numbers = [int(entry.get('revision', 0))]
        for record in entry.get('revisions') or ():
            try:
                numbers.append(int(record.get('revision', 0)))
            except (TypeError, ValueError):
                continue
        return max(numbers) + 1

    def _free_revision(self, entry: dict) -> int:
        """DP-8847. As :meth:`_allocate_revision`, past the files that Undo
        can go back to and that no record names now."""
        revision = self._allocate_revision(entry)
        folder = self.root / str(entry['geometry_id'])
        while any(folder.glob(f'rev{revision}.*')):
            revision += 1
        return revision

    def _selected(self, geometry_id: str | None) -> list[dict]:
        entries = self.entries()
        if geometry_id is None:
            return entries
        selected = [item for item in entries if item['geometry_id'] == geometry_id]
        if not selected:
            raise KeyError(geometry_id)
        return selected

    @staticmethod
    def _entry(entries: list[dict], geometry_id: str) -> tuple[int, dict]:
        index = next((i for i, item in enumerate(entries)
                      if item['geometry_id'] == geometry_id), None)
        if index is None:
            raise KeyError(geometry_id)
        return index, entries[index]

    @staticmethod
    def _polydata(entry: dict):
        imported = import_surface(entry['artifact'])
        if not imported.surfaces:
            raise ValueError('geometry artifact contains no readable surfaces')
        polydata = imported.surfaces[0].polydata
        mark_unnamed_pieces(polydata, entry)
        return polydata

    @staticmethod
    def _require_known_unit(unit: str | None) -> None:
        """DP-7432. A unit nobody knows is refused, not read as metres."""
        from .units import UNIT_TO_M
        if unit and str(unit).lower() not in UNIT_TO_M:
            raise ValueError(
                f'unknown length unit {str(unit)!r}: use one of '
                f'{", ".join(UNIT_TO_M)}')

    @staticmethod
    def _unit_factor(unit: str | None) -> float:
        """Metres per *unit*, or 1.0 when there is nothing to convert.

        An unrecognised unit converts nothing rather than guessing: a wrong
        factor is silent and total, and every length in the case inherits it.
        """
        from .units import si_factor
        try:
            return si_factor(unit) if unit else 1.0
        except (KeyError, ValueError):
            return 1.0

    def _write_converted(self, result, destination: Path,
                         unit: str | None, names: dict | None = None,
                         points_of=None) -> None:
        """Write the imported surfaces to *destination*, scaled into metres.

        *points_of* is the file whose points are written unchanged.
        """
        from vtkmodules.vtkFiltersCore import vtkAppendPolyData

        from .units import to_metres

        surfaces = [item.polydata for item in result.surfaces]
        if len(surfaces) == 1:
            merged = surfaces[0]
        else:
            append = vtkAppendPolyData()
            for polydata in surfaces:
                append.AddInputData(polydata)
            append.Update()
            merged = append.GetOutput()
        if points_of is not None:
            merged = moves.with_stored_points(merged, points_of)
        # The temporary keeps the real suffix: `_write_polydata` chooses its
        # writer from it, so a `.tmp` extension silently produces an OBJ in a
        # file everything downstream then reads as STL -- which parses as an
        # empty surface rather than failing.
        temporary = destination.with_name(
            f'{destination.stem}.new{destination.suffix}')
        self._write_polydata(to_metres(merged, unit), temporary, names=names)
        replace_retrying(temporary, destination)

    @staticmethod
    def _to_metres(polydata, unit: str | None):
        """Scale a surface from its declared unit into metres.

        Delegates so the viewport's copy of the same surface is scaled by the
        identical code -- see ``units.to_metres``.
        """
        from .units import to_metres

        return to_metres(polydata, unit)

    @staticmethod
    def _write_polydata(polydata, destination: Path,
                        names: dict | None = None) -> None:
        from vtkmodules.vtkIOGeometry import vtkOBJWriter, vtkSTLWriter
        if destination.suffix.lower() == '.stl':
            from foammesh.core.geometry.cad.surface_split import face_id_range
            from .exact_points import far_and_exact
            if face_id_range(polydata) is None and far_and_exact(polydata):
                # DP-9467. The other writer keeps six digits of a point.
                GeometryArtifactStore._write_named_solid_stl(
                    polydata, destination, names={
                        0: next(iter((names or {}).values()),
                                destination.stem)})
                return
            if face_id_range(polydata) is not None:
                # A CAD import keeps one patch per face, and snappy resolves
                # those patches by solid name inside the STL. vtkSTLWriter emits
                # a single unnamed solid, so every generated ``regions`` entry
                # would fail with "Unknown region name".
                GeometryArtifactStore._write_named_solid_stl(
                    polydata, destination, names=names)
                return
        own_file(destination)                                   # DP-8156
        writer = vtkSTLWriter() if destination.suffix.lower() == '.stl' else vtkOBJWriter()
        writer.SetFileName(str(destination))
        writer.SetInputData(polydata)
        if names and len(names) == 1 and destination.suffix.lower() == '.stl':
            # DP-64. One surface, one name and no face tags to group by: a
            # single-solid STL being rewritten for its units. In an ASCII STL
            # the header *is* the solid name, and left alone vtkSTLWriter puts
            # its own there -- MEASURED, `solid Visualization Toolkit
            # generated SLA File`, four words OpenFOAM cannot key a `regions`
            # entry on and the user never chose. A unit conversion changes the
            # coordinates and nothing else, so the block keeps the name it
            # arrived with.
            writer.SetHeader(str(next(iter(names.values()))))
        if writer.Write() != 1:
            raise OSError(f'could not write geometry artifact: {destination}')

    @staticmethod
    def _write_named_solid_stl(polydata, destination: Path,
                               names: dict | None = None) -> None:
        """Write one ``solid <patch>`` block per tagged face.

        ``names`` maps a face id to the solid name it must carry; a face
        without one is ``face<id>``. Solids are written in face-id order,
        which is also the order the reader numbers them in when the names
        do not carry the id themselves.
        """
        from foammesh.core.geometry.cad.surface_split import FACE_ID_ARRAY
        face_ids = polydata.GetCellData().GetArray(FACE_ID_ARRAY)
        points = polydata.GetPoints()
        grouped: dict[int, list[int]] = {}
        for cell_id in range(polydata.GetNumberOfCells()):
            grouped.setdefault(
                0 if face_ids is None else int(face_ids.GetTuple1(cell_id)),
                []).append(cell_id)
        temporary = destination.with_suffix(destination.suffix + '.solids')
        with temporary.open('w', encoding='utf-8') as stream:
            # DP-486. A negative id marks cells a repair created (a filled
            # hole) and that no source solid owns. They are written last, so
            # the solids the file already had keep their positions on the
            # next read -- which is how a record without a ``face<N>`` name
            # finds its solid again -- and they carry the patch name the
            # repair report gives them rather than ``face-1``.
            for face_id in sorted(grouped, key=lambda value: (value < 0, abs(value))):
                name = ((names or {}).get(face_id) or
                        (f'repair_fill_{-face_id}' if face_id < 0
                         else f'face{face_id}'))
                stream.write(f'solid {name}\n')
                for cell_id in grouped[face_id]:
                    cell = polydata.GetCell(cell_id)
                    ids = cell.GetPointIds()
                    if ids.GetNumberOfIds() != 3:
                        continue
                    vertices = [points.GetPoint(ids.GetId(index)) for index in range(3)]
                    normal = _triangle_normal(*vertices)
                    stream.write('  facet normal '
                                 f'{normal[0]:.16g} {normal[1]:.16g} {normal[2]:.16g}\n')
                    stream.write('    outer loop\n')
                    for vertex in vertices:
                        stream.write('      vertex '
                                     f'{vertex[0]:.16g} {vertex[1]:.16g} {vertex[2]:.16g}\n')
                    stream.write('    endloop\n  endfacet\n')
                stream.write(f'endsolid {name}\n')
        replace_retrying(temporary, destination)

    def _replace_artifact_revision(self, entries: list[dict], index: int, entry: dict,
                                   polydata, metadata: dict, *, solid=None,
                                   move: dict | None = None,
                                   save: bool = True) -> dict:
        """Write *polydata* as the next revision of *entry*.

        *solid* writes the revision's own CAD solid and answers what the
        entry then says about it; without it the entry keeps the solid it
        has. *move* is recorded on the revision (``moves.chain``). Without
        *save* the files are written and the manifest is left to the caller.
        """
        if metadata.get('kind') in ('repaired', 'wrapped') and solid is None:
            report = metadata.get('repair_report') or metadata.get(
                'wrap_report') or {}
            bound = self._bound_to_faces(
                entry, polydata, stem='repair_fill'
                if metadata['kind'] == 'repaired' else 'wrap_skin')
            if bound:
                metadata = {**metadata, 'patches': bound['patches'],
                            'regions': bound['regions']}
                if bound['created'] and report.get('patch_map'):
                    report['patch_map']['created'] = bound['created']
        artifact = Path(entry['artifact'])
        revision = self._free_revision(entry)
        destination = self.root / entry['geometry_id'] / f'rev{revision}{artifact.suffix}'
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(f'.transform{artifact.suffix}')
        # The solids are named after the records that will describe them:
        # the new records when this revision brings its own (a split), the
        # entry's otherwise.
        names = self._patch_solid_names(
            {'patches': metadata['patches']} if metadata.get('patches') else entry)
        if metadata.get('solid_names'):
            # DP-421. An STL import's patch record carries no `face_index` --
            # only a CAD face has one -- so `_patch_solid_names` answers with
            # nothing for it and the block below writes vtkSTLWriter's own
            # header instead: MEASURED, `solid Visualization Toolkit generated
            # SLA File`, on the body revisions the interface cut produced.
            # The manifest went on calling the same solid `left`, so nothing
            # downstream could find the block the row named. An operation that
            # knows the name says it here rather than inferring it.
            names = dict(metadata['solid_names'])
        if not names:
            # DP-486. A plain STL's identity is not in a patch record with a
            # face index -- a single-solid import has no patch records at
            # all -- so the lookups above answer nothing for it and the
            # revision went out under vtkSTLWriter's own header, MEASURED on
            # the audit's repaired `box_with_cavity` and `open_box`:
            # `Unknown region name box_with_cavity`, valid region
            # `VisualizationToolkitgeneratedSLAFile`. A new revision is the
            # same surface under the same names.
            names = self._artifact_solid_names(entry, polydata)
        elif not metadata.get('patches') and not metadata.get('solid_names'):
            # The records describe the solids the file already has, so any
            # solid they do not name -- a hole an earlier repair filled --
            # keeps the name the file gave it rather than becoming face<N>.
            names = {**self._artifact_solid_names(entry, polydata), **names}
        about_solid = solid(revision, destination.parent) if solid else {}
        try:
            self._write_polydata(polydata, temporary, names=names)
            replace_retrying(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()
        health = assess(polydata)
        fingerprint = self.entry_fingerprint({
            'artifact': str(destination),
            **({'cad_artifact': about_solid['cad_artifact']}
               if about_solid else {})})
        revision_kind = metadata.get('kind', 'tessellated')
        revision_record = {
            'revision': revision, 'kind': revision_kind,
            'parent_revision': int(entry['revision']), 'artifact': str(destination),
            'fingerprint': fingerprint,
            'provenance': {
                'operation': ('geometry.repair.apply' if revision_kind == 'repaired'
                              else 'geometry.wrap.apply' if revision_kind == 'wrapped'
                              else 'geometry.cad.convert_to_surface'
                              if metadata.get('cad_superseded_by')
                              == CONVERT_OPERATION
                              else 'geometry.patches.split_by_angle'
                              if revision_kind == 'split'
                              else 'geometry.split_interfaces'
                              if revision_kind == 'interface_split'
                              else 'geometry.delete'
                              if revision_kind == removal.KIND
                              else 'geometry.transform'),
                **{key: value for key, value in metadata.items()
                   if key not in {'last_repair', 'repair_report', 'patches',
                                  'regions', 'split_report', 'solid_names'}},
                **({'last_move': move} if move else {}),
            },
            **({'report': metadata['repair_report']}
               if 'repair_report' in metadata else {}),
            **({'report': metadata['wrap_report']}
               if 'wrap_report' in metadata else {}),
            **({'report': metadata['split_report']}
               if 'split_report' in metadata else {}),
        }
        moved = revision_record['provenance']['operation'] == \
            'geometry.transform'
        updated = {
            **(entry if moved else self._numbered_anew(entry, fingerprint)),
            'revision': revision, 'kind': 'tessellated',
            'artifact': str(destination), 'fingerprint': fingerprint,
            'cells': int(polydata.GetNumberOfCells()),
            'points': int(polydata.GetNumberOfPoints()),
            'bbox': list(polydata.GetBounds()) if polydata.GetNumberOfPoints() else None,
            'diagnostics': health.to_dict(), **metadata, **about_solid,
            'revisions': [*entry.get('revisions', self._legacy_revision(entry)),
                          revision_record],
        }
        if revision_kind == 'wrapped':
            # F-27. The wrap is the geometry from here on, but the CAD file
            # it was wrapped from is still the provenance of everything in
            # this entry -- its faces, its declared unit, its report. It used
            # to be deleted from the record, so a wrapped CAD import could no
            # longer say what it had been.
            updated['cad_superseded_by'] = 'geometry.wrap.apply'
        self._snapshot_cad(revision_record, updated)
        self._snapshot_patches(revision_record, updated)
        if is_cad_entry(entry) and not is_cad_entry(updated):
            self._snapshot_solid_patches(updated['revisions'], entry)
        entries[index] = updated
        if save:
            self._save(entries)
        return updated

    @staticmethod
    def _snapshot_solid_patches(revisions: list[dict], entry: dict) -> None:
        """Keep the solid's patches while a surface made from it is shown.

        DP-6991. All the solid's revisions share one patch set, so each of
        them gets the one the entry has as it stops being a solid. DP-7690:
        except the ones from before a body was deleted, which have their own.
        """
        for record in revisions:
            if record.get('own_patches'):
                continue
            if record.get('cad_artifact') and not (
                    record.get('cad_settings') or {}).get('cad_superseded_by'):
                record['patches'] = [dict(item) for item
                                     in entry.get('patches') or ()]
                record['regions'] = [dict(item) for item
                                     in entry.get('regions') or ()]

    @classmethod
    def _own_patches(cls, revisions: list[dict], entry: dict) -> None:
        """Give every solid revision that shares *entry*'s patches its own."""
        cls._snapshot_solid_patches(revisions, entry)
        for record in revisions:
            if record.get('cad_artifact') and record.get('patches'):
                record['own_patches'] = True

    @staticmethod
    def _numbered_anew(entry: dict, fingerprint) -> dict:
        """*entry* as Gmsh numbers it after its triangles were made anew by
        a repair, a wrap or a split (DP-7836, `gmsh.picked_bodies`)."""
        if str(fingerprint) == str(entry.get('fingerprint')):
            return entry
        return {**{key: value for key, value in entry.items()
                   if key != 'entity_counts'},
                'numbered_by': {
                    str(dim): str(fingerprint) for dim in range(4)}}

    @staticmethod
    def _snapshot_cad(revision_record: dict, entry: dict) -> None:
        """Record a CAD entry's solid, units and facet settings on its revision.

        DP-6930. Rollback reads them back. DP-6993: the face each patch is on
        goes with them, because a repair can number the faces anew.
        """
        if not entry.get('cad_artifact'):
            if entry.get('numbered_by'):
                revision_record['numbered_by'] = dict(entry['numbered_by'])
            return
        revision_record['cad_artifact'] = entry['cad_artifact']
        if is_cad_entry(entry) and entry.get('patches'):
            faces = cad_faces.patch_faces(entry)
            if faces is not None:
                revision_record['patch_faces'] = faces
            # DP-7006. Where each face is, which a move of the solid changes.
            revision_record['patch_places'] = moves.placed(entry['patches'])
        revision_record['cad_settings'] = {
            key: entry[key] for key in CAD_REVISION_KEYS if key in entry}

    @staticmethod
    def _snapshot_patches(revision_record: dict, entry: dict) -> None:
        """Record a tessellated entry's patch set on its revision.

        Plan 28 WP7. Rollback reads it back. A CAD entry's patches are the
        model's faces and do not move with the surface revision, so they
        are not snapshotted.
        """
        if is_cad_entry(entry) or not entry.get('patches'):
            return
        revision_record['patches'] = [dict(item) for item in entry['patches']]
        revision_record['regions'] = [dict(item) for item in entry.get('regions') or ()]

    def _new_derived_entry(self, polydata, *, name: str, suffix: str,
                           derived_from: list[str], operation: str,
                           carrier=None) -> dict:
        geometry_id = uuid4().hex
        artifact_root = self.root / geometry_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        artifact = artifact_root / f'rev1{suffix}'
        temporary = artifact.with_suffix(f'.new{suffix}')
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            # DP-486. The new entry is recorded under *name*, and a
            # single-solid STL's header is the only place the file can say
            # it; left out, vtkSTLWriter writes its own. A tagged surface
            # keeps its per-face solids, under the names of *carrier*.
            from .cad.surface_split import face_id_range
            solids = carrier.solids if carrier is not None else None
            self._write_polydata(
                polydata, temporary,
                names=(solids if face_id_range(polydata) is not None
                       else {0: name}))
            replace_retrying(temporary, artifact)
        finally:
            if temporary.exists():
                temporary.unlink()
        health = assess(polydata)
        fingerprint = self.entry_fingerprint({'artifact': str(artifact)})
        patch_uuid = str(uuid4())
        revision_record = {
            'revision': 1, 'kind': 'tessellated', 'parent_revision': None,
            'artifact': str(artifact), 'fingerprint': fingerprint,
            'provenance': {'operation': f'geometry.{operation}',
                           'derived_from': list(derived_from)},
        }
        about = {}
        if carrier is not None:
            about = {'patches': carrier.patches,
                     'regions': carrier.bodies(name)}
            self._snapshot_patches(revision_record, about)
        return {
            'geometry_id': geometry_id, 'name': name,
            'format': suffix.removeprefix('.'), 'source': None,
            'artifact': str(artifact), 'cells': int(polydata.GetNumberOfCells()),
            'points': int(polydata.GetNumberOfPoints()),
            'bbox': list(polydata.GetBounds()) if polydata.GetNumberOfPoints() else None,
            'diagnostics': health.to_dict(), 'revision': 1, 'kind': 'tessellated',
            'fingerprint': fingerprint, 'revisions': [revision_record],
            'patch_uuid': patch_uuid,
            'source_ref': {'file': None, 'body_index': 0, 'face_index': None,
                           'original_name': name},
            'derived_from': list(derived_from), 'derivation': operation,
            **about,
        }

    def name_from_model(self, geometry_id: str, *, name: str, surfaces,
                        bodies, provenance: dict | None = None) -> dict:
        """Regroup one imported geometry by the model file it came from.

        A FoamCAD model names its surfaces and bodies itself: a surface is
        one or more of the faces (or solids) this store holds, and a body is
        the surfaces that bound it. *surfaces* is ``[{'foamcad_id', 'name',
        'patch_uuids'}]`` and *bodies* is ``[{'foamcad_id', 'name',
        'region_type', 'surfaces', 'region_uuid'}]`` (``region_uuid`` names
        the held region the body is, where the import found one).

        Each surface becomes one patch record carrying
        ``source_ref.foamcad_id``, the handle a surface keeps across both
        mesh routes and across a later load of the same model. A surface of
        several faces is a merged record whose members keep everything the
        import measured. A face no surface claims stays as it was. Each body
        becomes one region with the type the file states (fluid when it
        states none). *provenance* is added to the current revision's.
        Written in one save; returns the entry.
        """
        from .patches.manifest import merged_uuid, records

        entries = self.entries()
        index = next((position for position, item in enumerate(entries)
                      if item.get('geometry_id') == geometry_id), None)
        if index is None:
            raise KeyError(geometry_id)
        entry = dict(entries[index])
        current = records(entry)
        by_uuid = {str(item.get('patch_uuid')): item for item in current}
        grouped: dict[str, dict] = {}
        placed: dict[str, str] = {}
        remap: dict[str, str] = {}
        for surface in surfaces:
            identity = str(surface['foamcad_id'])
            wanted = [str(value) for value in surface['patch_uuids']]
            missing = [value for value in wanted if value not in by_uuid]
            if not wanted or missing or any(value in remap
                                            for value in wanted):
                raise ValueError(
                    f'surface {surface.get("name")!r} names faces this '
                    'geometry does not hold, or holds for another surface')
            members = [dict(by_uuid[value]) for value in wanted]
            if len(members) == 1:
                record = members[0]
                record['name'] = str(surface['name'])
                record['source_ref'] = {
                    **(record.get('source_ref') or {}),
                    'foamcad_id': identity}
            else:
                record = {
                    'patch_uuid': merged_uuid(wanted),
                    'name': str(surface['name']),
                    'members': members,
                    'source_ref': {**(members[0].get('source_ref') or {}),
                                   'foamcad_id': identity},
                    'source_refs': [dict(item.get('source_ref') or {})
                                    for item in members],
                }
                if all(isinstance(item.get('area'), (int, float))
                       for item in members):
                    record['area'] = float(sum(item['area']
                                               for item in members))
            grouped[identity] = record
            placed[wanted[0]] = identity
            for value in wanted:
                remap[value] = str(record['patch_uuid'])
        patches = []
        for item in current:
            token = str(item.get('patch_uuid'))
            if token in placed:
                patches.append(grouped[placed[token]])
            elif token not in remap:
                patches.append(item)

        def boundary(values):
            return list(dict.fromkeys(remap.get(str(value), str(value))
                                      for value in values or ()))

        held = [dict(item) for item in entry.get('regions') or ()]
        regions, used = [], set()
        for position, body in enumerate(bodies):
            base = next((item for item in held
                         if body.get('region_uuid')
                         and item.get('region_uuid') == body['region_uuid']),
                        None)
            if base is not None:
                used.add(base['region_uuid'])
            base = dict(base or {})
            own = [str(grouped[str(identity)]['patch_uuid'])
                   for identity in body.get('surfaces') or ()
                   if str(identity) in grouped]
            regions.append({
                **base,
                'region_uuid': base.get('region_uuid') or str(uuid4()),
                'name': str(body['name']),
                'region_type': str(body.get('region_type') or 'fluid'),
                'source_ref': {
                    **(base.get('source_ref')
                       or {'file': entry.get('source'),
                           'body_index': position, 'solid_index': position}),
                    'foamcad_id': str(body['foamcad_id'])},
                'boundary_patch_uuids': list(dict.fromkeys(
                    own + boundary(base.get('boundary_patch_uuids')))),
            })
        if bodies:
            regions.extend(
                {**item, 'boundary_patch_uuids': boundary(
                    item.get('boundary_patch_uuids'))}
                for item in held if item.get('region_uuid') not in used
                and len(held) > 1)
            entry['regions'] = regions
        entry['patches'] = patches
        entry['name'] = str(name or entry.get('name') or '')
        if provenance:
            revisions = [dict(item) for item in entry.get('revisions') or ()]
            if revisions:
                revisions[-1]['provenance'] = {
                    **(revisions[-1].get('provenance') or {}), **provenance}
                entry['revisions'] = revisions
            entry['provenance'] = dict(provenance)
        entries[index] = entry
        self._save(entries)
        return entry

    def save_entries(self, entries: list[dict]) -> None:
        """Persist an edited manifest.

        Plan 28 WP5. Boundary-patch editing lives in
        :mod:`foammesh.core.geometry.patches.manifest` -- it is a set of rules
        about names and membership, not about artifacts, and the store has no
        opinion on either. It still needs somewhere to put the result, and
        reaching into ``_save`` from outside would make a private method part
        of the contract without saying so.
        """
        self._save(entries)

    def _save(self, entries: list[dict], *, removed=None, parts=None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        # DP-1211. Every writer of the active list goes through here, and
        # most of them know nothing of removed entries, so those are carried
        # over unless the caller says what they are now.
        if removed is None:
            removed = self.removed_entries()
        # DP-8044. The solid that stands for a model made with Build solid
        # stands alone: with a geometry of the case beside it, it would be
        # meshed as one.
        real = [entry for entry in entries if not entry.get(STAND_IN)]
        entries = real or entries
        active = {entry.get('geometry_id') for entry in entries}
        removed = [entry for entry in removed
                   if entry.get('geometry_id') not in active]
        document = {'schema_version': 1, 'geometries': entries}
        from foammesh.core.display_unit import unit_of
        unit = (self._document().get('unit') if self.standing_in
                else self.project_unit() or unit_of(             # DP-8327
                    filter(_names_a_unit, real)))
        if unit:
            document['unit'] = unit
        if removed:
            document['removed'] = removed
        # DP-7690. The same for what was taken out of files that stay.
        parts = self.parts_removed() if parts is None else parts
        if parts:
            document[removal.RECORDS] = parts
        temporary = self.manifest_path.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        replace_retrying(temporary, self.manifest_path)
        if threading.current_thread() is not threading.main_thread():
            name_surfaces(self.case_path)
