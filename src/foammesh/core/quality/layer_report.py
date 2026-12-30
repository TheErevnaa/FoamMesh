#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Parse the snappyHexMesh add-layers log into per-patch coverage.

snappy prints **two** tables. First what was requested::

    patch         faces    layers avg thickness[m]
                                  near-wall overall
    wall          2150     5      0.000675  0.00455

and, after the shrink and mesh-quality loops have removed or reduced
extrusion, what was actually achieved::

    patch         faces    layers   overall thickness
                                    [m]       [%]
    wall          1884     2.41     0.0419    62.2

Only the second table describes the mesh that exists. Reading the first one
reports layers that are not there, so this parser locates the achieved table
and reads it. Achieved layer counts are per-patch *averages* and therefore
fractional -- parsing them as integers silently drops every real row.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from foammesh.core.quantities import agreeing, count_text
from foammesh.support.utils import replace_retrying

#: DP-782. What to change when snappy rolls every layer back. MEASURED on
#: mesh campaign 0925: S8 asked for 3 layers with a 0.6 mm first layer on
#: 10 mm wall cells and grew none on elbow (0 of 1197 faces); S8B, the same
#: case and the same quality limits with a 2 mm first layer, grew 2.66 of 3
#: layers over 81.5% of the wall. The record said the layers were missing
#: and nothing about why or what to change.
NOT_GROWN_REMEDY = (
    'A first layer much thinner than the wall cells is the usual cause: '
    'thicken the first layer, refine the wall so its cells come closer to '
    'the layer, or ask for fewer layers.')

#: DP-9306, DP-9393. The causes the layers log names itself.
QUALITY_REMEDY = (
    'The mesh quality limits removed the layers: loosen them under Relaxed '
    'mesher limits on Layers, or ask for thinner or fewer layers.')
MEDIAL_REMEDY = (
    'The mesher held the layers back because they are thick for the width of '
    'the space: lower Min medial axis angle on Layers, or ask for thinner or '
    'fewer layers.')

#: The layer iterations begin where the mesh mover is chosen.
_MOVER = 'externalDisplacementMeshMover'
_BAD_FACES = re.compile(r'^\s*faces with [^:\n]*:\s*[1-9]\d*\s*$'
                        r'|^\s*non-orthogonality [^:\n]*:\s*[1-9]\d*\s*$', re.M)
_MEDIAL = re.compile(r'Reducing layer thickness at [1-9]\d* nodes where '
                     r'thickness to medial axis distance is large')


def measured_remedy(log: str) -> str:
    """What to change for layers the log says were removed, or ``''``."""
    if _MOVER not in log:
        return ''
    body = log.split(_MOVER, 1)[1]
    if _BAD_FACES.search(body):
        return QUALITY_REMEDY
    return MEDIAL_REMEDY if _MEDIAL.search(body) else ''

#: DP-7678. Why a baffle has none (DP-7571 measured it). No height changes it.
BAFFLE_REMEDY = (
    'snappyHexMesh adds no layers on a baffle, because its two sides share '
    'their points. A thin closed body in its place gets layers on both sides.')

#: DP-7802. Why a wall between two regions or two zones has none: its faces
#: lie inside the mesh, and snappyHexMesh treats them as it does a baffle.
#: DP-7873. So do those of a fan or a porous face, which divide no regions.
SHARED_FACE_REMEDY = (
    'snappyHexMesh adds no layers on faces between two regions or zones, or '
    'on a fan, porous or other face inside the mesh, because both sides '
    'share their points. Refine that surface to get small cells at it. '
    'Between two regions, Gmsh can grow layers on one side.')


#: DP-8160. The layer stage merged the faces of a cell round an edge or a
#: corner of the geometry into one, which cuts the edge or corner off.
MERGED_REMEDY = (
    'Set Merge layer faces on one cell to Off and run the layers again to '
    'keep the edges and corners sharp.')


def merged_line(coverage) -> str:
    """What merged faces did to the geometry, or ``''`` without any.

    *coverage* is the ``mesh.layer_coverage`` payload.
    """
    merged = (coverage or {}).get('merged_cells') or 0
    return (f'edges or corners cut off at {count_text(merged, "cell")} by '
            'merged layer faces' if merged else '')


def not_grown_advice(coverage) -> str:
    """What to change where layers asked for were not grown, or ``''``."""
    return ' '.join(not_grown_advices(coverage))


def not_grown_advices(coverage) -> list[str]:
    """What to change where layers asked for were not grown, once each.

    *coverage* is the ``mesh.layer_coverage`` payload.
    """
    missing = [row for row in (coverage or {}).get('patches') or ()
               if isinstance(row, dict) and row.get('requested_layers')
               and coverage_verdict(row) in ('not grown', NOT_POSSIBLE)]
    said = []
    if any(not (row.get('baffle') or row.get('shared') or row.get('remedy'))
           for row in missing):
        said.append(NOT_GROWN_REMEDY)
    if any(row.get('baffle') for row in missing):
        said.append(BAFFLE_REMEDY)
    if any(row.get('shared') for row in missing):
        said.append(SHARED_FACE_REMEDY)
    for row in missing:                                         # DP-7888
        if row.get('remedy') and row['remedy'] not in said:
            said.append(str(row['remedy']))
    return said


#: Header of the achieved-layer table.
ACHIEVED_HEADER = 'layers   overall thickness'

#: DP-112. What ``addLayers`` prints when the ``layers`` dictionary selects no
#: patch at all. It is not an error and the run exits 0, so this sentence is
#: the only difference between a layered mesh and an untouched one.
NO_LAYERS_MARKER = 'No layers to generate'

#: A patch counts as under-covered below this share of what was requested.
DEFAULT_COVERAGE_FLOOR = 50.0

#: DP-461. A layer count and a layer thickness are separate columns of the
#: achieved table, and snappy will print a fractional count beside a thickness
#: of zero. MEASURED on the six multiregion snappy legs of 21 September 2026:
#: `coaxial_ducts_core` came back `3888 faces, 2.82 layers, 0 m, 0%` and
#: `shell_and_tube_tube` `764 faces, 2.53 layers, 0 m, 0%`, and both were
#: graded `ok` with `failed_patches: []`, because the pass test reads the count
#: against the request and never looks at the thickness. A prism layer of zero
#: total thickness is a degenerate cell, not a boundary layer -- nothing
#: resolves a gradient across a length of zero -- so the count alone cannot
#: settle it. Compared with `<=` rather than against a tolerance: snappy prints
#: the column as `0`, and a thickness that is merely small is a thin layer
#: (which the share already grades) rather than an absent one.
ZERO_THICKNESS = 0.0

#: DP-8175. After this line OpenFOAM 13 prints the thickness columns wrongly:
#: the faces were numbered anew and the thicknesses of the walls are lost.
#: MEASURED on one duct wall in three meshes, 3 layers of 3.9 mm asked for
#: and about 3,000 cells within 1 mm of it in each: 3.94 mm (83.3%) with no
#: cell zone, 0.91 mm (13.7%) round a rotating ring, 0 m (0%) round a porous
#: plate, whose mesh was called poor for it. The count is right in all three.
ZONES_MERGED_BACK = 'baffles back into zoned faces'


@dataclass
class PatchLayerCoverage:
    patch: str
    faces: int
    layers: float
    #: ``None``: not measured (``ZONES_MERGED_BACK``).
    thickness: float | None
    coverage_pct: float | None
    requested_layers: int | None = None
    #: The dictionary asked for ``nSurfaceLayers 0`` on this patch.
    frozen: bool = False
    #: One side of a baffle, where snappyHexMesh adds none (DP-7571).
    baffle: bool = False
    #: Faces inside the mesh between two regions or zones, where it adds none
    #: either (DP-7802).
    shared: bool = False
    #: DP-7888. Why a run that says so left it bare, and what to change;
    #: '' where only the general advice is known.
    remedy: str = ''
    #: DP-8307. The wall has no face in the mesh. The check of the mesh says
    #: so; no layer was tried on it, and none of the layer advice helps.
    absent: bool = False
    #: DP-8370. Its volume can have no layers beside the layered ones it
    #: touches, and nobody chose this wall by hand.
    left_out: bool = False
    #: The cell on the wall, in metres: the height the run asked for, and in
    #: the mesh the middle one (by area), the smallest and the largest.
    #: ``None``: not measured.
    first_requested: float | None = None
    first_height: float | None = None
    first_smallest: float | None = None
    first_largest: float | None = None

    @property
    def layer_fraction(self) -> float | None:
        """Achieved layers as a share of the request, when the request is known."""
        if not self.requested_layers:
            return None
        return self.layers / float(self.requested_layers)

    @property
    def ok(self) -> bool:
        # A frozen patch was asked to gain nothing and to move nowhere, so no
        # layers on it is the requested outcome, not a failed extrusion.
        if self.frozen or self.absent:
            return True
        if self.layers <= 0:
            return False
        # DP-461. The count says how many layers were counted and the
        # thickness says whether they occupy any space. A patch with 2.53
        # layers over zero metres has no boundary layer on it, and grading it
        # on the count alone is this module's own defect one column across.
        if self.thickness is not None \
                and float(self.thickness) <= ZERO_THICKNESS:
            return False
        share = self.layer_fraction
        if share is not None:
            return share * 100.0 >= DEFAULT_COVERAGE_FLOOR
        return self.coverage_pct is None \
            or self.coverage_pct >= DEFAULT_COVERAGE_FLOOR


def thinned(patch) -> bool:
    """Whether the layers of a patch are all there, or most of them, and
    under half as thick as asked for (DP-8884). Five of five layers at 30 % of
    the thickness were called complete. A share that was not measured is not
    a thin one."""
    try:
        share = float(patch.get('coverage_pct'))
    except (TypeError, ValueError):
        return False
    return 0.0 < share < DEFAULT_COVERAGE_FLOOR


@dataclass
class LayerReport:
    patches: list[PatchLayerCoverage] = field(default_factory=list)
    #: DP-8160. Cells whose faces on one patch were merged into one.
    merged_cells: int = 0

    @property
    def failed_patches(self) -> list[str]:
        return [p.patch for p in self.patches if not p.ok]

    @property
    def frozen_patches(self) -> list[str]:
        """Patches the case deliberately froze (``nSurfaceLayers 0``).

        Reported rather than merely excluded from the failures: a reader
        looking at a patch with no layers has to be able to tell a decision
        from an accident.
        """
        return [p.patch for p in self.patches if p.frozen]

    @property
    def notes(self) -> list[str]:
        """Statements of fact that are not complaints."""
        return [f'{name}: frozen by request (nSurfaceLayers 0); no layers were '
                'added and the patch did not slide.'
                for name in self.frozen_patches]

    @property
    def warnings(self) -> list[str]:
        """Human-readable notes for patches that did not get their layers.

        Staying silent here would reproduce the defect this module exists to
        prevent: a layer run that added nothing reported as a success.
        """
        messages = []
        for item in self.patches:
            if item.frozen or item.absent:
                continue
            if item.layers <= 0 and (item.baffle or item.shared):
                messages.append(
                    f'{item.patch}: no prism layers were added. '
                    + (BAFFLE_REMEDY if item.baffle else SHARED_FACE_REMEDY))
            elif item.layers <= 0 and item.remedy:
                messages.append(
                    f'{item.patch}: no prism layers were added. '
                    + item.remedy)
            elif item.layers <= 0:
                messages.append(
                    f'{item.patch}: no prism layers were added across '
                    f'{item.faces} faces; the requested layer specification '
                    'could not be extruded. ' + NOT_GROWN_REMEDY)
            elif item.thickness is not None \
                    and float(item.thickness) <= ZERO_THICKNESS:
                # DP-461, and it is said in its own words rather than folded
                # into the share below: "2.53 of 3 requested layers" describes
                # a mesh that has layers, and this one has none.
                messages.append(
                    f'{item.patch}: {item.layers:g} '
                    f'{agreeing(item.layers, "layer")} were counted across '
                    f'{count_text(item.faces, "face")} at zero total '
                    'thickness, so no prism layer exists on that patch.')
            elif not item.ok:
                if item.requested_layers:
                    messages.append(
                        f'{item.patch}: {item.layers:g} of '
                        f'{item.requested_layers} requested layers on average '
                        f'({item.layer_fraction:.0%} of the request).')
                else:
                    messages.append(
                        f'{item.patch}: layers reached {item.coverage_pct:g}% '
                        'of the requested thickness.')
            elif thinned(vars(item)):
                messages.append(
                    f'{item.patch}: the layers are {item.coverage_pct:g}% as '
                    'thick as requested.')
        return messages

    def to_dict(self) -> dict:
        return {
            'patches': [vars(p) for p in self.patches],
            'failed_patches': self.failed_patches,
            'frozen_patches': self.frozen_patches,
            'merged_cells': self.merged_cells,
            'notes': self.notes,
            'warnings': self.warnings,
        }



#: The two figures a layer table carries are not the same kind of number, and
#: Plan 32 section 4.5 says so explicitly: ``thickness`` is a length in
#: metres, ``coverage_pct`` is a share of the thickness that was asked for.
#: Printed side by side without their units they read as one measurement
#: taken twice, and 0.00393 beside 83.9 invites the reader to believe the
#: layers are two orders of magnitude thinner than requested.
THICKNESS_UNIT = 'm'
COVERAGE_UNIT = '%'

#: What a row is allowed to say about a patch. `frozen` is a decision, not a
#: failure, and is kept distinct from `not grown` for that reason.
#: DP-8246. `not possible` is no failure of the run either: the mesher adds
#: no layers on that kind of face, whatever is asked for.
NOT_POSSIBLE = 'not possible'
#: DP-8307. No failure of the layers: the wall itself is missing.
NOT_IN_MESH = 'not in the mesh'
VERDICTS = ('complete', 'partial', 'not grown', 'frozen', NOT_POSSIBLE,
            NOT_IN_MESH)


def _figure(value) -> str:
    """A number as a reader would write it, or an em-free dash for absence."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return '-'
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    return f'{number:g}'


#: The share of the layers asked for that counts as all of them (DP-9314).
COMPLETE_SHARE = 99.0


def coverage_verdict(patch) -> str:
    """One word for what happened to this patch's layers.

    The thresholds are the ones :class:`PatchLayerCoverage` already uses, so
    the word on the page and the pass/fail the report recorded cannot
    disagree about the same patch.
    """
    if patch.get('frozen'):
        return 'frozen'
    if patch.get('absent'):
        return NOT_IN_MESH
    try:
        achieved = float(patch.get('layers') or 0.0)
    except (TypeError, ValueError):
        achieved = 0.0
    if achieved <= 0:
        return NOT_POSSIBLE if any(
            patch.get(key) for key in ('shared', 'baffle', 'left_out')) \
            else 'not grown'
    # DP-461. Counted is not grown: snappy prints a fractional count beside a
    # thickness of zero, and the word on the page must match the pass/fail the
    # report recorded for the same patch.
    # A thickness that is absent was never measured, and unmeasured is not
    # zero: snappy always prints the column, so a row that carries no
    # thickness at all came from a producer that never recorded one. Grading
    # that as an absent layer would be this fault inverted. Only a recorded
    # zero is a zero.
    if patch.get('thickness') is not None:
        try:
            if float(patch['thickness']) <= ZERO_THICKNESS:
                return 'not grown'
        except (TypeError, ValueError):
            pass
    requested = patch.get('requested_layers')
    try:
        share = 100.0 * achieved / float(requested) if requested else None
    except (TypeError, ValueError, ZeroDivisionError):
        share = None
    if share is None:
        # Nothing recorded a request, so the achieved count cannot be
        # measured against one; the thickness share is what is left, and
        # where that was lost (DP-8175) the layers counted are.
        if patch.get('coverage_pct', 0) is None:
            return 'complete'
        share = float(patch.get('coverage_pct') or 0.0)
    # DP-9314. 2.99 of 3 layers is all of them to a person.
    if share >= COMPLETE_SHARE:
        return 'partial' if thinned(patch) else 'complete'
    if share >= DEFAULT_COVERAGE_FLOOR:
        return 'partial'
    return 'not grown'


def coverage_rows(document) -> list:
    """Requested against achieved, per patch, ready to be read.

    Plan 32 check 5. The numbers have been parsed since Plan 26 and persisted
    to ``foammesh/quality/layer-coverage.json`` ever since; the only thing
    that read them back was a viewport colouring mode. This is the projection
    the Quality page and the HTML report share, so the page and the document
    cannot describe the same run differently.

    *document* is a ``LayerReport.to_dict()`` or the ``mesh.layer_coverage``
    payload -- the same mapping either way. Keys may be missing: the artifact
    written by a run that recorded no request has no ``requested_layers`` and
    the one written before freezing was tracked has no ``frozen``.
    """
    rows = []
    for patch in (document or {}).get('patches') or ():
        if not isinstance(patch, dict):
            continue
        requested = patch.get('requested_layers')
        rows.append({
            'patch': str(patch.get('patch') or '(unnamed)'),
            'faces': int(patch.get('faces') or 0),
            'requested': requested,
            'achieved': patch.get('layers'),
            'verdict': coverage_verdict(patch),
            'thinned': thinned(patch),
            # Zero is an answer. `nSurfaceLayers 0` is how a case freezes a
            # patch, so `requested_layer_counts` records nought for it, and a
            # row reading `not recorded` in its request beside `frozen` in its
            # verdict told the reader nobody had asked for the nought that was
            # asked for. Only a missing key is unrecorded.
            'requested_text': ('not recorded' if requested is None
                               else f'{_figure(requested)} layers'),
            'achieved_text': f'{_figure(patch.get("layers"))} layers',
            # A length.
            'thickness_text': (f'{_figure(patch.get("thickness"))} '
                               f'{THICKNESS_UNIT}'
                               if patch.get('thickness') is not None else '-'),
            'thickness_unit': THICKNESS_UNIT,
            # A share of a request. Not the same kind of number as above.
            'coverage_text': (f'{_figure(patch.get("coverage_pct"))}'
                              f'{COVERAGE_UNIT} of requested thickness'
                              if patch.get('coverage_pct') is not None
                              or 'coverage_pct' not in patch else '-'),
            'coverage_unit': COVERAGE_UNIT,
            # Lengths too: the height that sets y+.
            'first_requested_text': _length(patch.get('first_requested')),
            'first_text': _length(patch.get('first_height')),
            'first_range_text': (
                '{0} to {1}'.format(_length(patch.get('first_smallest')),
                                    _length(patch.get('first_largest')))
                if patch.get('first_smallest') is not None
                and patch.get('first_largest') is not None else ''),
        })
    return rows


def _length(value) -> str:
    return '-' if value is None else f'{_figure(value)} {THICKNESS_UNIT}'


# patch faces layers overallThickness coverage%   (layers may be fractional)
_ROW = re.compile(
    r'^\s*([A-Za-z0-9_.\-]+)\s+([0-9]+)\s+([0-9.eE+\-]+)\s+'
    r'([0-9.eE+\-]+)\s+([0-9.eE+\-]+)\s*$')


_MERGING = re.compile(r'^\s*Merging (\d+) sets of faces', re.M)
_RESTORED = re.compile(r'^\s*Masters that need to be restored:\s*(\d+)', re.M)


def _merged_cells(log: str) -> int:
    """DP-8160: how many cells the layer stage left with merged faces.

    Each stage prints its own count; the layers stage is the last one. The
    flat faces were merged by the snap before it, so these are faces round an
    edge or a corner. What broke the quality limits was put back.
    """
    found = list(_MERGING.finditer(log))
    if not found:
        return 0
    restored = sum(int(item) for item in _RESTORED.findall(
        log, found[-1].end()))
    return max(0, int(found[-1].group(1)) - restored)


def parse_layer_log(log: str,
                    requested: dict[str, int] | None = None,
                    frozen: set[str] | None = None,
                    baffles: set[str] | None = None,
                    shared: set[str] | None = None) -> LayerReport:
    """Read achieved per-patch layer coverage from a snappyHexMesh log."""
    report = LayerReport()
    requested = requested or {}
    frozen = {str(name) for name in (frozen or ())}
    baffles = {str(name) for name in (baffles or ())}
    shared = {str(name) for name in (shared or ())}
    # Restrict to the final achieved table when snappy emitted one; a bare
    # table (tests, trimmed logs) is still read as-is.
    body = log.rsplit(ACHIEVED_HEADER, 1)[-1] if ACHIEVED_HEADER in log else log
    if ACHIEVED_HEADER in log:
        report.merged_cells = _merged_cells(log)
    lost = ZONES_MERGED_BACK in log
    first = _requested_first(log)
    cause = measured_remedy(log)
    for line in body.splitlines():
        m = _ROW.match(line)
        if not m:
            continue
        name = m.group(1)
        if name.lower() in ('patch', 'faces', 'layers'):   # header tokens
            continue
        try:
            layers = float(m.group(3))
            unread = lost and layers > 0
            report.patches.append(PatchLayerCoverage(
                patch=name,
                faces=int(m.group(2)),
                layers=layers,
                thickness=None if unread else float(m.group(4)),
                coverage_pct=None if unread else float(m.group(5)),
                requested_layers=requested.get(name),
                frozen=name in frozen,
                baffle=name in baffles,
                shared=name in shared,
                first_requested=(first.get(name) or None),
                # The faces of a zone are inside the mesh again after the
                # run, and on no patch; those of a baffle stay on theirs.
                absent=int(m.group(2)) == 0 and name not in shared,
                remedy=(cause if layers <= 0 and requested.get(name)
                        and name not in baffles and name not in shared
                        else ''),
            ))
        except ValueError:
            continue
    return report


def _requested_first(log: str) -> dict[str, float]:
    """The first layer height asked for on each patch: the near-wall column
    of the table snappyHexMesh prints before it grows them."""
    head, table = log.rsplit(ACHIEVED_HEADER, 1)[0], ''
    if ACHIEVED_HEADER in log and 'near-wall' in head:
        table = head.rsplit('near-wall', 1)[1]
    found = {}
    for line in table.splitlines():
        row = _ROW.match(line)
        if row:
            try:
                found[row.group(1)] = float(row.group(4))
            except ValueError:
                pass
        elif found:                                    # the table has ended
            break
    return found


def rows_to_measure(document) -> list:
    """The walls with layers whose first cell nobody measured yet."""
    return [row for row in (document or {}).get('patches') or ()
            if isinstance(row, dict) and float(row.get('layers') or 0) > 0
            and 'first_height' in row and row['first_height'] is None]


def put_heights(document: dict, found: dict) -> dict:
    """*document* with what :mod:`layer_heights` measured in its rows."""
    return dict(document, patches=[
        dict(row, **found.get(str(row.get('patch')), {}))
        for row in document['patches']])


#: Where the layers of the mesh on disk are kept between runs.
LAYER_RECORD = 'foammesh/quality/layer-coverage.json'


#: What a row of the record holds in metres.
_LENGTHS = ('thickness', 'first_height', 'first_smallest', 'first_largest',
            'first_requested')


def _change_layer_record(case_path, change) -> None:
    """Write the layer record as *change* leaves it; ``None`` removes it."""
    import json

    text = layer_record_text(case_path)
    try:
        document = json.loads(text) if text else None
    except ValueError:
        return
    if isinstance(document, dict) and document.get('patches'):
        document = change(document)
        put_layer_record(case_path, json.dumps(
            document, indent=2, sort_keys=True) + '\n' if document else None)


def scale_layer_record(case_path, factor: float | None) -> None:
    """The lengths of the layers follow a scale of the mesh by *factor*;
    ``None``: scaled unevenly, which leaves no one thickness of a wall."""
    def change(document):
        for row in document['patches']:
            for key in _LENGTHS:
                if row.get(key) is not None:
                    row[key] = None if factor is None else row[key] * factor
        # Of every scale since the run: what else speaks of its lengths.
        document['scaled'] = (None if factor is None or document.get(
            'scaled', 1.0) is None else document.get('scaled', 1.0) * factor)
        return document
    _change_layer_record(case_path, change)


def keep_layers_of(case_path, faces: dict[str, int]) -> None:
    """After a part of the mesh was taken: keep what still holds, the rows
    of the walls that kept every face. *faces*: how many each had before."""
    from foammesh.core.mesh.moved_pairs import patch_faces

    now = patch_faces(Path(case_path) / 'constant' / 'polyMesh')
    gone = {name for name, count in faces.items() if now.get(name) != count}

    def change(document):
        document['patches'] = [row for row in document['patches']
                               if row.get('patch') not in gone]
        for key in ('failed_patches', 'frozen_patches'):
            document[key] = [name for name in document.get(key) or ()
                             if name not in gone]
        for key in ('warnings', 'notes'):
            document[key] = [line for line in document.get(key) or ()
                             if str(line).split(':', 1)[0] not in gone]
        document['merged_cells'] = 0
        return document if document['patches'] else None
    _change_layer_record(case_path, change)


def layer_record_text(case_path) -> str | None:
    """The layer record of the case's mesh as stored; ``None`` without one.

    DP-7832. Kept with a mesh that can come back (a kept stage, a recovery
    point), because the record itself is replaced by the next run.
    """
    try:
        return (Path(case_path) / LAYER_RECORD).read_text(encoding='utf-8')
    except (OSError, ValueError):
        return None


def put_layer_record(case_path, text: str | None) -> None:
    """Make *text* the layer record of the case's mesh; ``None`` removes it."""
    path = Path(case_path) / LAYER_RECORD
    if not text:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(text, encoding='utf-8')
    replace_retrying(temporary, path)
