"""DP-7561: does the finished mesh hold the regions and boundaries asked for?

MEASURED (a duct and a plate touching on one face, 2026-12-23): the plate's
region had lost five of its six walls, so it filled the background box around
the model -- 2,084 of its 2,822 cells outside the plate -- and the run, the
check and the export all said they had succeeded. checkMesh judges cells; it
does not know which regions and boundaries a person asked for.

Judged against the project, for a snappy mesh:

* a region whose seed lies inside a closed body stays inside that body;
* two region seeds are two regions, not one piece holding both;
* a boundary asked for has faces. An inlet, an outlet or any other boundary
  that is not a wall always; a wall when its body holds a seeded region, or
  when no asked boundary is in the mesh at all. A wall of a body that holds
  no region (the unmeshed part of an assembly) is only mentioned;
  A boundary that bounds only a space left out on purpose is not missing
  (DP-7984, `left_out`);
* a blocking baffle or a drawn wall that got no face is only mentioned
  (DP-8181): the export notes it too, and the mesh runs without it;
* a cell zone written for the mesher holds cells (DP-7803): one without any
  gives a rotating, porous or solid set-up nothing to act on;
* a boundary other than a wall that a Gmsh mesh has no face of (DP-8190),
  as the run recorded it;
* a narrow part of the geometry, a fin or a gap, has cells (DP-8245, `narrow`):
  the mesher takes a place out where fewer than two fit;
* no region holds faces of another region's boundary that the export cannot
  give to its own (DP-8948, `core/mesh/stray_faces`);
* a mesh asked for round the model has the far-field patch (DP-8364): one
  without it is the inside of the model;
* a body typed cell zone has its zone in the mesh, with cells (DP-8034,
  `asked_zones`): asked of the project, not of the dictionary.

The findings are the app's own, among the blocking ones like
`thin_regions`; a missing boundary may be accepted, a wrong region may not.
"""
from __future__ import annotations

from pathlib import Path

from foammesh.core.mesh import spaces_left_out
from foammesh.core.mesh.stray_faces import kept_text
from foammesh.core.quality import asked_zones
from foammesh.core.quality.thin_regions import FINDING_PREFIX
from foammesh.core.quantities import count_text, names_text, place_text

REGION_PREFIX = 'region not as asked for: '
BOUNDARY_PREFIX = 'boundary missing from the mesh: '
ZONE_PREFIX = 'cell zone without cells: '
SHAPE_PREFIX = 'cell zone is not its body: '
NARROW_PREFIX = 'narrow part missing from the mesh: '
STRAY_PREFIX = 'boundary of another region: '
NONE_PREFIX = f'{REGION_PREFIX}none of the imported boundaries is in the mesh'

#: A region has left its body when more than this share of its cells have
#: their centres outside the body's bounding box. A castellated mesh that is
#: not snapped yet stands over it by part of a cell.
BEYOND_SHARE = 0.05

#: DP-8173, DP-8181. Why a baffle or a drawn shape has no face in the mesh,
#: for one and for several. The check and the export say it alike.
NOT_MET = ('it lies outside the meshed space, or is smaller than the cells '
           'there',
           'they lie outside the meshed space, or are smaller than the '
           'cells there')

#: DP-8209. Why a wall has none: a small body in the region is not bordered
#: by it only because no cell of it is small enough.
UNUSED = ('no meshed region borders it, or it is smaller than the cells there',
          'no meshed region borders them, or they are smaller than the cells '
          'there')

#: DP-8954. What brings a body between the cells into the mesh. Its surface
#: refinement does not: MEASURED, a ball of 0.5 m in cells of 0.6 m was
#: missed at level 3, as only cells its surface is found in are refined.
FINER = ('use a smaller base cell size or a volume refinement round it',
         'use a smaller base cell size or a volume refinement round them')


def not_met(names, patches) -> list:
    """Those of the patches *names* (blocking baffles, drawn shapes) with no
    face on either side in *patches*."""
    return [name for name in names
            if name not in patches and f'{name}_slave' not in patches]


def absent(boundaries, patches, left_out=None) -> tuple:
    """The *boundaries* that are missing from *patches*, those of them that
    are only mentioned, the patch names of a space left out on purpose, and
    whether none asked for is there. The check and the exports
    judge by it (DP-8035). Rows marked ``apart`` (a baffle, a drawn wall) are
    judged by `not_met`; here one that is there only says that the mesh is
    not without any."""
    apart = [row['patch'] for row in boundaries if row.get('apart')]
    boundaries = [row for row in boundaries if not row.get('apart')]
    missing = [dict(row) for row in boundaries if row['patch'] not in patches]
    meant = set(left_out() if missing and left_out is not None else ())
    missing = [row for row in missing if row['patch'] not in meant]
    nothing = bool(missing) and len(missing) == sum(
        row['patch'] not in meant for row in boundaries) and \
        len(not_met(apart, patches)) == len(apart)
    unused = [] if nothing else [
        row for row in missing
        if row.get('wall') and not row.get('holds_region')]
    return missing, unused, meant, nothing


def narrow(case_path, boundaries, patches, seeds, box=None) -> list:
    """The narrow parts of the *boundaries* that the mesh has no cells in, as
    `thin_spaces.lost` lists them.

    DP-8245. Of a boundary with some faces in the mesh (*patches*): one with
    none is missing altogether. *box* is the background grid.
    """
    import numpy as np

    from foammesh.core.geometry import thin_spaces
    from foammesh.core.mesh import transform_record
    from foammesh.core.mesh.poly_mesh_boundary import read_poly_mesh_boundary
    from foammesh.core.quality.thin_regions import memory_needed
    from foammesh.support.resource_budget import memory_refusal

    names = {row['patch_uuid']: row['name'] for row in boundaries
             if row.get('patch_uuid') and not row.get('apart')
             and row['patch'] in patches}
    surfaces = {uuid: uuid for uuid in names}
    mesh = Path(case_path) / 'constant' / 'polyMesh'
    if not surfaces or not seeds or memory_refusal(
            'looking for narrow parts without cells',
            memory_needed(mesh)) is not None:
        return []
    shells = thin_spaces.of_the_case(case_path, surfaces)
    if shells is None:
        return []
    faces = read_poly_mesh_boundary(mesh, layout_expectation='any')
    counts = np.diff(faces.face_offsets)
    owner = np.repeat(np.arange(len(counts)), counts)
    centres = np.stack([np.bincount(
        owner, weights=faces.points[faces.face_vertices, axis],
        minlength=len(counts)) for axis in range(3)], axis=1) / counts[:, None]
    sizes = np.sqrt(np.linalg.norm(_areas(faces, centres, owner), axis=1))
    # DP-7740. The geometry is where it was when the mesh was made.
    back = np.linalg.inv(np.asarray(
        transform_record.load(case_path), dtype=float))
    centres = centres @ back[:3, :3].T + back[:3, 3]
    sizes = sizes * abs(float(np.linalg.det(back[:3, :3]))) ** (1 / 3)
    return [dict(row, name=names[row['name']]) for row in thin_spaces.lost(
        shells, surfaces, seeds, centres, sizes, box)]


def _areas(faces, centres, owner):
    """The area vector of each face, from the triangles round its middle."""
    import numpy as np

    after = np.arange(1, len(owner) + 1)
    after[faces.face_offsets[1:] - 1] = faces.face_offsets[:-1]
    corner = faces.points[faces.face_vertices] - centres[owner]
    cross = np.cross(corner, corner[after]) / 2
    return np.stack([np.bincount(
        owner, weights=cross[:, axis], minlength=len(centres))
        for axis in range(3)], axis=1)


def _narrow_text(row) -> tuple:
    """The finding and the sentence of one row of :func:`narrow`."""
    import math

    from foammesh.core.display_unit import short_length

    # Rounded down: cells of the size said do fit.
    fits = short_length(.99 * row['width'] / 2)
    wide = short_length(row['width'])
    places = max(0, 1 - math.floor(math.log10(row['width'])))
    place = place_text(round(value, places) for value in row['place'])
    return (f'{NARROW_PREFIX}{row["name"]} is {wide} across at {place} and '
            f'needs cells of {fits} or smaller',
            f'The mesh leaves out a narrow part of {row["name"]}: it is '
            f'{wide} across at {place}, and the cells there are '
            f'{short_length(row["cell"])}. Two have to fit across it. Refine '
            f'{row["name"]} to cells of {fits} or smaller and mesh again; '
            'Accept anyway keeps the mesh without that part.')


def assess(regions, *, boundaries=(), patches=None, empty_zones=(),
           bodies=(), left_out=None, lost=(), narrow=(),
           inside=False, narrow_space='', too_large='', without=()) -> dict:
    """*regions* are `thin_regions.measure`'s rows (or ``None``), each with
    ``seeds`` and, for a seed inside a body, ``body`` and ``beyond`` (cells
    centred outside it). *boundaries* are ``{'name', 'patch', 'wall',
    'holds_region'}``, with ``apart`` for a blocking baffle or a drawn wall;
    *patches* the names of the mesh's patches with faces,
    or ``None`` when they could not be read. *left_out* answers which of
    those patch names bound only a space the person left out; it is asked
    when a boundary is missing. *empty_zones* are the cell zones
    asked for that hold no cell; *bodies* the rows of
    `asked_zones.missing`: the bodies typed cell zone whose zone the mesh
    lacks, whatever the mesher was asked for (DP-8034). *lost* are the
    boundaries a Gmsh run says got no face (DP-8190).
    *narrow* are the rows of :func:`narrow`. *narrow_space* says which region
    the cells are too large for (`core/mesh/region_room`). *inside*: an outer domain was
    asked for, and the mesh has no far-field patch. *too_large* is what to set
    where a Gmsh size is too large for the model (DP-9015); it is filed as
    snappy's is, in `thin_regions`.
    *without* are the spaces the run was started without a region point in
    (`core/mesh/spaces_left_out`).
    """
    empty = spaces_left_out.sentence(list(without))             # DP-9186
    found = []
    if too_large:
        found.append((FINDING_PREFIX + too_large,
                      too_large + ' Accept anyway keeps the mesh as it is.'))
    if inside:
        found.append((
            f'{REGION_PREFIX}the mesh is not the outer domain round the model',
            'An outer domain was asked for, and the mesh has no far-field '
            'boundary: it is not the space round the model. Check Outer '
            'domain on the Geometry step and mesh again, or turn it off to '
            'mesh the inside of the model.'))
    for row in regions or ():
        held = list(row.get('seeds') or ())
        if len(held) > 1:
            found.append((
                f'{REGION_PREFIX}{" and ".join(held)} came out as one region',
                f'Regions {" and ".join(held)} are one piece in the mesh: '
                'nothing keeps them apart. Check that the surfaces between '
                'them are closed and carry a role that separates regions, '
                'then mesh again.'))
        for patch, owner, faces in row.get('strays') or ():
            found.append((
                f'{STRAY_PREFIX}{count_text(faces, "face")} of {patch} in '
                f'{row["name"]}',
                kept_text(row['name'], patch, owner, faces)
                + '. Refine the surfaces where the two regions meet and mesh '
                'again; Accept anyway keeps the mesh as it is.'))
        beyond = row.get('beyond') or 0
        cells = row.get('reached') or row.get('cells') or 0
        if row.get('body') and cells and beyond > BEYOND_SHARE * cells:
            why = ('A wall of that body is open, or was left out of the '
                   'mesh. Check the roles of its surfaces and that it is '
                   'closed, then mesh again.')
            if f'region {row["name"]} ' in narrow_space:    # DP-8967
                why = 'The cells are too large for it.'
            found.append((
                f'{REGION_PREFIX}{row["name"]} reaches outside {row["body"]}, '
                f'with {count_text(beyond, "cell")} of {cells:,}',
                f'Region {row["name"]} was to fill {row["body"]}, but '
                f'{count_text(beyond, "cell")} of its {cells:,} lie outside '
                f'it. {why}'))
    for body in bodies:
        other = body.get('why') == asked_zones.OTHER
        found.append((f'{SHAPE_PREFIX if other else ZONE_PREFIX}'
                      f'{body["name"]}',
                      asked_zones.message(body)))
    named = {body['zone'] for body in bodies}
    for name in empty_zones:
        if name in named:
            continue
        found.append((
            f'{ZONE_PREFIX}{name}',
            f'Cell zone {name} holds no cells. Another zone or surface took '
            'its place, or it is smaller than the cells there. Move or '
            'refine it, or give it an inside point in its own space, and '
            'mesh again; Accept anyway keeps the mesh without it.'))
    missing, unused, meant, nothing = (
        ([], [], (), False) if patches is None
        else absent(boundaries, patches, left_out))
    apart = [row for row in boundaries if row.get('apart')]
    gone = () if patches is None else not_met(
        [row['patch'] for row in apart], patches)
    apart = [row['name'] for row in apart if row['patch'] in gone]
    if nothing:
        names = names_text(row['name'] for row in missing)
        many = len(missing) > 1
        found.append((
            f'{NONE_PREFIX}: {names}',
            'None of the boundaries of the imported geometry is in the mesh '
            f'({names}), so the mesh does not follow the geometry. If '
            f'{"they are" if many else "it is"} smaller than the cells '
            f'there, {FINER[many]}. Check also that the base '
            'grid covers the geometry at the same size, and that the region '
            'points lie in the space to mesh. Then mesh again.'))
    else:
        # DP-9394. The faces of a space left without a region are out too;
        # one missing face was named and the others were not.
        beside = names_text(
            row['name'] for row in boundaries
            if row['patch'] in meant and row['patch'] not in (patches or ()))
        for row in missing:
            if row in unused:
                continue
            also = (f' (also not meshed: {beside}, of a space without a '
                    'region)' if beside else '')
            beside = ''
            found.append((
                f'{BOUNDARY_PREFIX}{row["name"]}{also}',
                f'Boundary {row["name"]} was asked for and has no faces in '
                'the mesh. It is smaller than the cells there, it does not '
                'border a meshed region, or another surface lies on the same '
                'faces. Refine it or correct the geometry and mesh again; '
                'Accept anyway keeps the mesh without it.'))
    for name in lost:
        found.append((
            f'{BOUNDARY_PREFIX}{name}',
            f'Boundary {name} was asked for and has no faces in the mesh. '
            'It lies inside the meshed bodies, belongs to no body, or lies '
            'on the same faces as another surface. Correct the geometry, its '
            'role or its purpose and mesh again; Accept anyway keeps the mesh without it.'))
    found += map(_narrow_text, narrow)
    return {'findings': [finding for finding, _text in found],
            'messages': [text for _finding, text in found],
            'missing': [*(row['name'] for row in missing), *lost] + apart,
            'unused': [row['name'] for row in unused] + apart,
            'not_met': apart,
            **({'without_cells': said} if (
                said := empty if missing and not nothing
                else spaces_left_out.sentence([
                    row for row in without if row.get('beside')])) else {})}


def sentences(assessment) -> list:
    """What was asked for and got no face in the mesh, each reason once.

    A mention: the mesh runs. DP-8181: every place that speaks of a mesh
    takes it from here.
    """
    assessment = assessment or {}
    apart = list(assessment.get('not_met') or ())
    unused = [name for name in assessment.get('unused') or ()
              if name not in apart]
    said = [f'Not in the mesh: {", ".join(names)}. '
            f'{why[len(names) > 1][0].upper()}{why[len(names) > 1][1:]}.'
            for names, why in ((unused, UNUSED), (apart, NOT_MET)) if names]
    without = str(assessment.get('without_cells') or '')
    if unused and not without:                                  # DP-8954
        many = len(unused) > 1
        said[0] += (f' If {"they were" if many else "it was"} to be meshed, '
                    f'{FINER[many]} and mesh again.')
    return said + ([without] if without else [])


def _of_run(payload) -> dict:
    """What the check in a run's or a check's answer found of it."""
    payload = payload if isinstance(payload, dict) else {}
    checks = [payload[key].get('result')
              for key in ('quality_report', 'parsed')
              if isinstance(payload.get(key), dict)]
    for check in (*checks, payload.get('check_mesh')):
        if isinstance(check, dict) and not check.get('incomplete'):
            found = check.get('asked_for') or {}
            if found.get('messages') or sentences(found):
                return found
    return {}


def wrong_of_run(payload) -> list:
    """DP-8374. Why the mesh of a run is not the one asked for."""
    return [str(text) for text in _of_run(payload).get('messages') or ()]


def said_of_run(payload) -> list:
    """:func:`wrong_of_run`, and what is only mentioned (:func:`sentences`)."""
    left_out = payload.get('left_out') if isinstance(payload, dict) else ''
    return (wrong_of_run(payload) + sentences(_of_run(payload))
            + ([str(left_out)] if left_out else []))           # DP-8428


def of_gmsh_run(case_path, document) -> dict:
    """DP-8374. What a Gmsh run knows at its end, with no check to say it:
    its manifest names the boundaries without a face and the outer domain
    that is not there. Empty where all is as asked for."""
    from foammesh.core.gmsh.manifest import (
        boundaries_without_faces, lacks_outer_domain, size_too_large)

    found = assess(None, lost=boundaries_without_faces(case_path, document),
                   too_large=size_too_large(case_path, document),
                   inside=lacks_outer_domain(case_path, document))
    return found if found['findings'] else {}


def apply(result, assessment: dict | None) -> None:
    """Attach *assessment* to *result*; a mesh that is not the one asked for
    is not runnable (filed as `thin_regions.apply` files its own)."""
    if not assessment:
        return
    result.asked_for = dict(assessment)
    from .checkmesh_parser import _verdict

    said = [] if result.incomplete else sentences(assessment)
    result.recommendations.extend(said)
    if not assessment['findings']:
        if said:
            result.verdict = _verdict(result)
        return
    for finding in reversed(assessment['findings']):
        if finding not in result.blocking_findings:
            result.blocking_findings.insert(0, finding)
    if result.incomplete:
        return
    result.runnable = False
    result.severity = 'fail'
    for text in reversed(assessment['messages']):
        if text not in result.recommendations:
            result.recommendations.insert(0, text)
    result.verdict = _verdict(result)


def is_finding(text) -> bool:
    return str(text or '').startswith(
        (REGION_PREFIX, BOUNDARY_PREFIX, ZONE_PREFIX, SHAPE_PREFIX,
         NARROW_PREFIX, STRAY_PREFIX))


def may_be_accepted(text) -> bool:
    """A mesh without one boundary, zone or fin runs; a wrong region is another
    case."""
    return str(text or '').startswith(
        (BOUNDARY_PREFIX, ZONE_PREFIX, SHAPE_PREFIX, NARROW_PREFIX,
         STRAY_PREFIX))
