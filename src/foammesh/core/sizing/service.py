"""The size field as a facade service (Plan 41 section 12.2 S3).

Reads the inputs from the case, stages the prepared surfaces, composes the
proposals of the active route from the field, and resolves a proposal target
to a stored control. The operations in ``domain_operations`` are thin calls
into this module.
"""
from __future__ import annotations

import copy
import logging
import math
import re
import threading
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

import numpy as np

from foammesh.core.facade import feature_angle as angle_rules
from foammesh.core.naming import split_words
from foammesh.core.quantities import count_text

from . import field_runner, gmsh_mapping, snappy_mapping
from .features import (
    least_first_layer, sharpest_corner, sharpest_tip, surface_edges)
from .inputs import SizeFieldInputs, default_inputs
from .proposals import (
    SKIP_LOCKED, SKIP_TYPED, SOURCE_FIELD, Proposal, ProposalStore,
    _is_default, _same, proposals_path)
from .staging import (
    StagedSurface, StagingError, _safe, geometry_digest, prepared_sources,
    LARGE_BYTES, prepared_surfaces, staged_solids, stage_sources)

logger = logging.getLogger(__name__)

_ROW = re.compile(r'^(?P<collection>[^\[\]]+)\[(?P<key>.*)\]\.(?P<element>.+)$')
#: Plan 47 DP-2865. A body's whole distance ramp, ``volume_bands[<group>]``.
_RAMP = re.compile(r'^' + re.escape(snappy_mapping.VOLUME_BANDS)
                   + r'\[(?P<key>[^\]]*)\]$')
_TARGET = re.compile(r'^([^\[\]]+)\[(.*)\](.*)$')
#: The only geometry rows a field group is created for.
_TRI_SURFACE = 'triSurfaceMesh'
RAMP_PREFIX = 'ramp:'
#: Row-name fields tried in order when a proposal names a collection row.
_NAME_FIELDS = ('groupName', 'name', 'scopeToken')
#: At most this many rays per surface when walking distance bands.
MAX_RAYS = 1500

NOT_STORED = 'not_stored'
NO_ROW = 'no_row'


# -- inputs ---------------------------------------------------------------- #

def _get(db, path, default=None):
    try:
        value = db.getValue(path)
    except Exception:                                       # noqa: BLE001
        return default
    return default if value is None else getattr(value, 'value', value)


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(value)


def stored_inputs(db) -> dict:
    """What the case holds for the field's inputs (0 = from the model)."""
    return {
        'hmin': float(_get(db, 'sizeField/minimumSize', 0.0) or 0.0),
        'hmax': float(_get(db, 'sizeField/maximumSize', 0.0) or 0.0),
        'hbulk': float(_get(db, 'sizeField/bulkSize', 0.0) or 0.0),
        'gradation': float(_get(db, 'sizeField/gradation', 1.1) or 1.1),
        'nodes_per_two_pi': int(_get(db, 'sizeField/nodesPerTwoPi', 20) or 20),
        'nodes_per_gap': int(_get(db, 'sizeField/nodesPerGap', 4) or 0),
        'cells_across_body': int(
            _get(db, 'sizeField/cellsAcrossBody', 4) or 0),
        'smoothing': bool(_get(db, 'sizeField/smoothing', True)),
        'aniso': bool(_get(db, 'sizeField/anisotropic', False)),
        'use_as_background': _truthy(_get(db, 'sizeField/useAsBackground',
                                          False)),
        'feature_angle': angle_rules.normalise(_get(db, 'mesh/featureAngle')),
        # 0 is nobody having asked (DP-8915): one, as before.
        'threads': int(_get(db, 'gmsh/parallel/threads', 4) or 1),
        # Plan 50 IP27 (DP-6391). Not a field input: what is proposed.
        'snappy_layer_proposals': snappy_mapping.case_wants_layer_proposals(
            db),
    }


def resolve_inputs(db, bounds, overrides=None,
                   held: bool | None = None) -> SizeFieldInputs:
    """Defaults from the model, then what the case holds, then overrides.
    *held*: whether the field itself is held to thin bodies, as for Gmsh;
    ``None`` asks the mesher of the case."""
    stored = stored_inputs(db)
    typed = {k: v for k, v in stored.items() if k in ('hmin', 'hmax', 'hbulk')
             and v > 0}
    # Whether the field is the Gmsh background changes what is proposed, not
    # the field: it is no input of the tool and no part of the reuse key.
    rest = {k: v for k, v in stored.items()
            if k not in ('hmin', 'hmax', 'hbulk', 'use_as_background',
                         'snappy_layer_proposals')}
    typed.update({k: v for k, v in (overrides or {}).items()
                  if v not in (None, '')})
    from foammesh.core.engine.registry import configured_engine_id
    if held is None:
        held = configured_engine_id(db) == 'gmsh'
    if not held:
        # There the levels of the surfaces do it (`with_body_levels`).
        rest['cells_across_body'] = 0
        typed.pop('cells_across_body', None)
    return default_inputs(bounds, typed=typed,
                          preset=_get(db, 'mesh/sizePreset'), **rest)


STAGED_MARKER = 'staged.json'


#: DP-7973. One thread stages at a time: two would write the same files.
_staging = threading.Lock()


def _staged_again(out_dir: Path, fingerprint: str, signature: str = ''):
    """DP-6503. The surfaces already staged for this prepared revision, or
    for one of the same surfaces, their bounds and their digest; or None.
    ``sizing.field.status`` is a read the page makes after every field
    commit; restaging rewrote every STL each time (about 100 ms on the
    1.6 M-cell elbow case, on the GUI thread; MEASURED, window leg ``large``)."""
    import json
    if not fingerprint:
        return None
    try:
        marker = json.loads((out_dir / STAGED_MARKER).read_text('utf-8'))
    except (OSError, ValueError):
        return None
    if marker.get('prepared_fingerprint') != fingerprint and not (
            signature and marker.get('signature') == signature):
        return None
    staged = []
    for item in marker.get('surfaces') or ():
        path = out_dir / str(item.get('file'))
        if 'source' not in item:
            return None         # staged before DP-7532
        try:
            if path.stat().st_size != item.get('bytes'):
                return None
        except OSError:
            return None
        staged.append(StagedSurface(str(item['name']), path,
                                    int(item['triangles']),
                                    str(item['source'])))
    bounds = marker.get('bounds')
    if not staged or not isinstance(bounds, list) or len(bounds) != 6:
        return None
    return (staged, tuple(float(x) for x in bounds),
            str(marker.get('digest') or ''))


def _mark_staged(out_dir: Path, fingerprint: str, staged, bounds,
                 signature: str = '') -> str:
    """Remember what was staged; the digest of it."""
    import json
    digest = geometry_digest(staged)
    if not fingerprint:
        return digest
    try:
        (out_dir / STAGED_MARKER).write_text(json.dumps({
            'prepared_fingerprint': fingerprint, 'signature': signature,
            'digest': digest,
            'surfaces': [{'name': s.name, 'file': Path(s.path).name,
                          'triangles': s.triangles, 'source': s.source,
                          'bytes': Path(s.path).stat().st_size}
                         for s in staged],
            'flat': is_flat(staged, bounds),
            'bounds': list(bounds)}), 'utf-8')
    except OSError:
        pass
    return digest


#: DP-8939. The size-field tool fills a volume and ends with an error on a
#: geometry that has none; no input changes that.
FLAT = ('Automatic sizing needs a solid, and this geometry is one flat '
        'section. No size field is made for it: the mesh follows the sizes '
        'of the Sizing step.')
FLAT_WITHIN = 1e-6          # of the diagonal; an STL holds about seven digits


def is_flat(staged, bounds) -> bool:
    """DP-8939. Whether all the staged surfaces lie in one plane."""
    low, high = np.array(bounds[::2]), np.array(bounds[1::2])
    within = FLAT_WITHIN * float(np.linalg.norm(high - low))
    if float((high - low).min()) <= within:
        return True
    base = normal = None
    for item in staged:
        for _, triangles in staged_solids(item.path):
            if normal is None:
                across = np.cross(triangles[:, 1] - triangles[:, 0],
                                  triangles[:, 2] - triangles[:, 0])
                twice = np.linalg.norm(across, axis=1)
                largest = int(twice.argmax())
                if not twice[largest]:
                    continue
                base = triangles[largest, 0]
                normal = across[largest] / twice[largest]
            if np.abs((triangles - base) @ normal).max() > within:
                return False
    return normal is not None


def staged_flat(case_path, staged, bounds) -> bool:
    """:func:`is_flat`, as it was noted when the surfaces were staged: a
    read of the status does not read their triangles again."""
    import json
    try:
        marker = json.loads((Path(field_runner.staged_dir(case_path))
                             / STAGED_MARKER).read_text('utf-8'))
        return bool(marker['flat'])
    except (OSError, ValueError, KeyError):
        return is_flat(staged, bounds)


def flat_refusal(db, case_path, bounds) -> str:
    """DP-8939. :data:`FLAT`, with the cells of the section where the job
    meshes one (:func:`foammesh.core.gmsh.sizing.section_cells`)."""
    from foammesh.core.engine.registry import configured_engine_id
    from foammesh.core.geometry import BBox
    from foammesh.core.gmsh import execution, sizing
    from . import preview
    if configured_engine_id(db) != 'gmsh':
        return FLAT
    try:
        intent = execution.derive_page_intent(
            db, BBox(*bounds), case_path,
            only=('globalSizing', 'algorithms', 'dimensionality'))
    except (execution.ExecutionError, ValueError):
        return FLAT                     # a size is wrong: the run says which
    if not intent.dimensionality.planar:
        return FLAT
    cells = sizing.section_cells(BBox(*bounds), intent.sizing,
                                 *intent.algorithms.section_shape())
    found = {**preview.estimate(None, 'gmsh', cells=max(cells, 1)),
             'noun': 'cells'}
    return f'{FLAT} {preview.describe_estimate(found)}.'


def stage_case(case_path):
    """``(staged surfaces, prepared fingerprint, bounds)`` of the case."""
    return _stage(case_path)[:3]


def _stage(case_path):
    """:func:`stage_case`, and the digest of the surfaces."""
    with _staging:
        sources, fingerprint = prepared_sources(case_path)
        signature, _size = prepared_surfaces(case_path)
        out_dir = Path(field_runner.staged_dir(case_path))
        again = _staged_again(out_dir, fingerprint, signature)
        if again is not None:
            return (again[0], fingerprint, again[1],
                    again[2] or geometry_digest(again[0]))
        marker = out_dir / STAGED_MARKER
        if marker.exists():
            try:
                marker.unlink()
            except OSError:
                pass
        staged = stage_sources(sources, out_dir)
        bounds = _bounds_of(staged)
        digest = _mark_staged(out_dir, fingerprint, staged, bounds, signature)
        return staged, fingerprint, bounds, digest


def unread(case_path) -> bool:
    """DP-7973. Whether the prepared surfaces are large and were not staged
    since they changed: they take seconds to read, which only Compute does,
    in a worker."""
    try:
        signature, size = prepared_surfaces(case_path)
        if size <= LARGE_BYTES:
            return False
        _sources, fingerprint = prepared_sources(case_path)
    except StagingError:
        return False
    return _staged_again(Path(field_runner.staged_dir(case_path)),
                         fingerprint, signature) is None


def field_status(db, case_path) -> dict:
    """``none`` / ``ready`` / ``stale``, with the inputs a run would use now.

    DP-7335. The one answer to whether the saved field may be used. While no
    geometry is prepared there is nothing to match it with, so it is stale and
    ``geometry`` says why. DP-7973: a large surface no field was computed
    on is not read for the answer, so the inputs are not in it.
    """
    if unread(case_path):
        return field_runner.status(case_path, '')
    try:
        _staged, fingerprint, bounds, digest = _stage(case_path)
    except (StagingError, ValueError, OSError) as error:
        return {**field_runner.status(case_path, ''), 'geometry': str(error)}
    if staged_flat(case_path, _staged, bounds):
        # DP-8939. None can be made; one of an earlier solid is not its.
        return {'state': 'none', 'reason': FLAT}
    try:
        inputs = resolve_inputs(db, bounds)
    except ValueError:
        # Not the geometry: computing again names the input that is wrong.
        return field_runner.status(case_path, '')
    key = field_runner.reuse_key(digest, inputs)
    return {**field_runner.status(case_path, key), 'current_key': key,
            'inputs': inputs.to_dict(), 'prepared_fingerprint': fingerprint}


def _bounds_of(staged):
    low = np.full(3, np.inf)
    high = np.full(3, -np.inf)
    for item in staged:
        for _, triangles in staged_solids(item.path):
            flat = triangles.reshape(-1, 3)
            low = np.minimum(low, flat.min(axis=0))
            high = np.maximum(high, flat.max(axis=0))
    bounds = (low[0], high[0], low[1], high[1], low[2], high[2])
    return tuple(float(x) for x in bounds)


# -- proposals --------------------------------------------------------------- #

def _surface_geometry(staged: list[StagedSurface], limit=MAX_RAYS):
    """``{name: (triangles, origins, normals)}`` for the distance walk."""
    out = {}
    for item in staged:
        triangles = np.concatenate(
            [t for _, t in staged_solids(item.path)])
        centroids = triangles.mean(axis=1)
        normals = np.cross(triangles[:, 1] - triangles[:, 0],
                           triangles[:, 2] - triangles[:, 0])
        length = np.linalg.norm(normals, axis=1)
        keep = length > 0
        normals = normals[keep] / length[keep][:, None]
        centroids, triangles = centroids[keep], triangles[keep]
        if len(centroids) > limit:
            pick = np.linspace(0, len(centroids) - 1, limit).astype(int)
            centroids, normals = centroids[pick], normals[pick]
        out[item.name] = (triangles, centroids, normals)
    return out


def _growth_direction(field, origins, normals, reach):
    """The side of each triangle on which the field grows (the fluid side)."""
    plus = field.sample_along(origins, normals, [reach])[:, 0]
    minus = field.sample_along(origins, -normals, [reach])[:, 0]
    sign = np.where(np.nan_to_num(plus) >= np.nan_to_num(minus), 1.0, -1.0)
    return normals * sign[:, None]


def snappy_proposals(field, staged, bounds, settings: dict,
                     locked_cells=None, user_cell=None,
                     grid=None) -> list[Proposal]:
    rows, base = snappy_mapping.base_grid(field, bounds, locked_cells,
                                          user_cell, grid)
    out = list(rows)
    angle = settings['feature_angle']
    out.append(snappy_mapping.castellation_between_levels(settings['gradation']))
    out.append(snappy_mapping.resolve_feature_angle(angle))
    out += snappy_mapping.surface_levels(field, base)
    geometry = _surface_geometry(staged)
    source = {item.name: item.source for item in staged}
    edges_of, total_edges = surface_edges(
        [(name, source.get(name), item[0])
         for name, item in geometry.items()], angle)
    stats = field.per_surface()
    for name, (triangles, origins, normals) in geometry.items():
        edges = edges_of[name]
        out.append(snappy_mapping.included_angle(angle, name))
        level = snappy_mapping.feature_edge_level(
            field.lookup(edges.midpoints()) if len(edges) else [], base, name)
        if level is None and name in stats:
            level = snappy_mapping.no_edge_level(stats[name], base, name)
        if level is not None:
            out.append(level)
        row = stats.get(name)
        if row:
            gap = snappy_mapping.gap_level_increment(
                row, base, settings['nodes_per_gap'], name,
                snappy_mapping.largest_size(field))
            if gap is not None:
                out.append(gap)
            high = snappy_mapping.max_level(base, row)
            reach = field.length / 4.0
            direction = _growth_direction(field, origins, normals, reach)
            distances = {}
            for level_k in range(high, 0, -1):
                distances[level_k] = snappy_mapping.distance_to_level(
                    field, origins, direction, base, level_k,
                    max_distance=reach)
            out += snappy_mapping.distance_bands(distances, name)
    out += snappy_mapping.snap_features(total_edges)
    out.append(snappy_mapping.layer_feature_angle(angle))
    # DP-2877. The stack is sized from the cell snappy puts on the wall.
    # Plan 50 IP27 (DP-6391): only while the case sizes layers relatively.
    if settings.get('snappy_layer_proposals', True):
        walls = {name: snappy_mapping.wall_cell(base, row)
                 for name, row in stats.items()}
        out += snappy_mapping.boundary_layers(
            field, walls, gaps=snappy_mapping.wall_gaps(
                field, settings.get('nodes_per_gap', 0)))
    return out


def gmsh_proposals(field, staged, bounds, settings: dict,
                   user_fields: int = 0, curves=None, volumes=None,
                   structured=(), walls=None, layered=None,
                   outside=False, notes=None, asked=0) -> list[Proposal]:
    """The Gmsh rows of Plan 41 4.8.4.

    ``curves`` is ``{scope token: (length, points)}`` and ``volumes``
    ``{scope token: points}``, from ``structure.read_structure``; a case
    whose sources have none passes none and gets no such proposal.
    ``structured`` names the scopes whose curve row builds a transfinite or
    extruded block: they take the Structure count, the others the Curves one.
    ``layered`` (DP-7552) names the walls the case grows layers on, ``None``
    for every wall, and ``outside`` is an outer domain round the bodies; the
    reason for proposing no layers is added to ``notes``. The one for fewer
    than ``asked`` (DP-7951, :func:`layers_asked`) is in the proposal alone:
    the window shows no text for a number.
    """
    background = bool(settings.get('use_as_background', False))
    out = list(gmsh_mapping.global_sizing(field, background))
    # DP-2862. Held at 0 only while the field is the background.
    out.append(gmsh_mapping.native_curvature(
        settings['nodes_per_two_pi'], background))
    out.append(gmsh_mapping.field_combiner(user_fields))
    out += gmsh_mapping.features(settings['feature_angle'], True)
    curves = dict(curves or {})
    structured = set(structured or ())
    out += gmsh_mapping.curve_controls(
        field, {k: v for k, v in curves.items() if k not in structured})
    out += gmsh_mapping.structure_counts(
        field, {k: v for k, v in curves.items() if k in structured})
    out += gmsh_mapping.volume_controls(field, dict(volumes or {}))
    sizes = {name: row['size_p50'] for name, row in field.per_surface().items()
             if walls is None or name in walls}
    # DP-7552. Gmsh grows one stack everywhere, so it has to fit the narrowest
    # place there can be: where the field found no gap, the walls are at least
    # the nodes per gap apart at its largest size, and no more is known.
    nodes = settings.get('nodes_per_gap', 0)
    largest = snappy_mapping.largest_size(field)
    gaps = dict.fromkeys(sizes, nodes * largest) if nodes and largest else {}
    gaps.update({k: v for k, v in snappy_mapping.wall_gaps(
        field, nodes).items() if k in sizes})
    largest_wall = max(sizes.values(), default=0.0)
    faces = [(sizes.get(item.name) or largest_wall or 1.0
              if item.name in (sizes if layered is None else layered) else 0.0,
              np.concatenate([t for _, t in staged_solids(item.path)]))
             for item in staged]
    corner = sharpest_corner(faces, largest_wall, outside)
    tip = sharpest_tip(faces, largest_wall, outside)
    least, edge = least_first_layer(faces, largest_wall, outside)
    coarsest = largest_size_on(field, [t for wall, t in faces if wall])

    def stack(**limits):
        return gmsh_mapping.boundary_layers(
            sizes, gaps=gaps, corner=corner, tip=tip, **limits)

    layers = stack(least=least, coarsest=coarsest)
    count = _count_of(layers)
    if 0 < count < int(asked or 0):
        for row in layers:
            if row.target == gmsh_mapping.LAYER_COUNT:
                row.reason = (
                    f'The sizing proposes {count_text(count, "layer")} '
                    f'instead of {int(asked)}: '
                    f'{_fewer_layers(count, stack, sizes, corner, tip)}.')
    sharpest = corner < gmsh_mapping.SHARPEST_CORNER
    if layers or notes is None or not sharpest and not stack():
        return out + layers
    instead = 'To have layers, grow them on that body alone.'
    if sharpest:
        reason = (f'two walls meet at {corner:.2g} degrees, too sharp for '
                  f'layers that are equally thick everywhere')
        instead = ('With them the mesh is likely to be refused or to fail '
                   'the mesh check.')
    elif least and not stack(least=least) and tip == 180.0:
        reason = (f'beside the other walls only thin ones fit, and round an '
                  f'edge of {edge:.2g} degrees those fail the mesh check')
    elif least and not stack(least=least):
        reason = (f'an edge of {tip:.2g} degrees stands on a wall that grows '
                  f'layers too, and it is too sharp for them')
    else:
        reason = (f'they are equally thick on every wall, and what fits the '
                  f'finest wall ({gmsh_mapping._mm(min(sizes.values()))}) is '
                  f'too thin on the coarsest ({gmsh_mapping._mm(coarsest)})')
        instead = 'To have layers, grow them on fewer walls.'
    notes.append(f'No layers are proposed: {reason}. Apply proposals switches '
                 f'the boundary layers off. {instead}')
    return [*out, gmsh_mapping.layers_off(reason)]


def _count_of(layers) -> int:
    return next((int(row.value) for row in layers
                 if row.target == gmsh_mapping.LAYER_COUNT), 0)


def _fewer_layers(count: int, stack, sizes, corner: float, tip: float) -> str:
    """DP-7951. What cut the proposed stack to *count* layers."""
    if count < _count_of(stack()):
        return ('beside the other walls only thinner ones fit, and those '
                'fail the mesh check')
    if corner < gmsh_mapping.BLUNT_CORNER:
        return (f'two walls meet at {corner:.0f} degrees, and more fail the '
                f'mesh check in such a corner')
    if count == _count_of(gmsh_mapping.boundary_layers(sizes, corner=corner)):
        return (f'two walls meet at {corner:.0f} degrees, and more of '
                f'this thickness do not fit in such a corner')
    if count == _count_of(gmsh_mapping.boundary_layers(sizes, tip=tip)):
        return (f'an edge of {tip:.0f} degrees stands on a wall that grows '
                f'layers too, and more of this thickness do not fit there')
    return ('more of this thickness do not fit in the narrowest space '
            'between the walls')


def layers_asked(db, store) -> int:
    """DP-7951. The layers a person asked for, or the usual number; none
    where a person has the layers off."""
    targets = [gmsh_mapping.LAYER_COUNT, gmsh_mapping.LAYER_ON]
    held, _missing = current_values(db, targets)
    for target in targets:
        entry = store.entries.get(target)
        if entry is not None and entry.source == SOURCE_FIELD \
                and entry.applied is not None \
                and _same(held.get(target), entry.applied):
            held.pop(target, None)                  # what an Apply wrote
    if not _truthy(held.get(gmsh_mapping.LAYER_ON, True)):
        return 0
    count = held.get(gmsh_mapping.LAYER_COUNT)
    return int(count or default_of(gmsh_mapping.LAYER_COUNT) or 0)


#: DP-7915. The numbers of the Gmsh stack: typed ones say which layers a
#: person wants, and the field does not switch those off.
STACK_CONTROLS = tuple(f'gmsh.boundary_layers.{name}' for name in (
    'mode', 'first_height', 'ratio', 'layer_count', 'total_thickness',
    'elements_per_layer', 'stacks'))


def layer_switch(rows, store) -> list[Proposal]:
    """The rows to add so that the Gmsh layer switch follows the field.

    DP-7915. Layers the field switched off come on again once a stack fits;
    a switch no Apply has written is left at what it holds. While they are
    off the numbers an Apply wrote stay the field's, to be replaced then.
    """
    by_target = {row.target: row for row in rows}
    switch = by_target.get(gmsh_mapping.LAYER_ON)
    if switch is not None:
        return [entry for target, entry in store.entries.items()
                if target in STACK_CONTROLS and target not in by_target
                and entry.applied is not None]
    entry = store.entries.get(gmsh_mapping.LAYER_ON)
    if entry is None or entry.applied is None \
            or gmsh_mapping.LAYER_FIRST not in by_target:
        return []
    return [Proposal(gmsh_mapping.LAYER_ON, True, 'a stack fits every wall',
                     by_target[gmsh_mapping.LAYER_FIRST].badge)]


def stack_is_typed(db, store) -> bool:
    """Whether a person set a number of the Gmsh layer stack (DP-7915)."""
    values, _missing = current_values(db, list(STACK_CONTROLS))
    for target, held in values.items():
        entry = store.entries.get(target)
        if held in (None, '') or _is_default(held, default_of(target)) or (
                entry is not None and entry.source == SOURCE_FIELD
                and entry.applied is not None and _same(held, entry.applied)):
            continue
        return True
    return False


#: DP-7951. At how many points along each side a wall triangle is measured.
WALL_SAMPLES = 8


def largest_size_on(field, surfaces) -> float:
    """The largest field size anywhere on the triangles in *surfaces*.

    DP-7951. The figures per surface are taken at the corners of the prepared
    triangles, and the flat side of a block has its corners on its edges:
    MEASURED 0.031 for the sides of a filleted block that are 0.049 inside.
    """
    one, other = np.meshgrid(*[np.arange(WALL_SAMPLES + 1) / WALL_SAMPLES] * 2)
    inside = one + other <= 1.0 + 1e-9
    share = np.column_stack([one[inside], other[inside]])
    share = np.column_stack([1.0 - share.sum(axis=1), share])
    largest = 0.0
    for triangles in surfaces:
        triangles = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
        # Many small triangles need no points inside them.
        weights = share if len(triangles) <= 20000 else np.eye(3)
        found = field.lookup(
            np.einsum('sk,tkx->tsx', weights, triangles).reshape(-1, 3))
        found = found[np.isfinite(found)]
        if len(found):
            largest = max(largest, float(found.max()))
    return largest


#: Plan 47 SZ9 (decision Q1): the field is the Gmsh background once it exists.
BACKGROUND = 'sizing.field.use_as_background'


def background_proposal() -> Proposal:
    return Proposal(BACKGROUND, True, 'a fresh field exists',
                    'field: the background size', engine='gmsh')


def background_wanted(settings: dict, store, data=None) -> bool:
    """Whether the Gmsh proposals are made for the field as the background.

    On once a field exists, unless the user changed the box after an Apply
    put it on (DP-2871): then the stored value is theirs. So is a settings
    row they switched off (DP-8275).
    """
    if not (_settings_row(data) or {}).get('enabled', True):
        return False
    stored = _truthy(settings.get('use_as_background', False))
    entry = store.entries.get(BACKGROUND) if store is not None else None
    if entry is not None and (entry.locked or (
            entry.applied is not None and stored != bool(entry.applied))):
        return stored
    if entry is not None and entry.source == 'user':
        return stored
    return True


def _settings_row(data) -> dict | None:
    """The row that holds the settings of the size field, if there is one."""
    from foammesh.core.gmsh import field_catalogue as catalogue
    try:
        return catalogue.automatic_row(catalogue.rows_from_text(
            _get(data, resolve_target(data, catalogue.FIELD_ID)[0])))
    except catalogue.FieldRefusal:
        return None                 # the page and the run name what is wrong


def tick_background_row(data) -> None:
    """DP-8177. The field was made the background: the row that holds its
    settings says so too. Its box, never ticked, switched the field off at
    the next Compute."""
    from foammesh.core.gmsh import field_catalogue as catalogue
    path, _reason = resolve_target(data, catalogue.FIELD_ID)
    try:
        rows = catalogue.with_background_ticked(
            catalogue.rows_from_text(_get(data, path)))
    except catalogue.FieldRefusal:
        return                      # the page and the run name what is wrong
    if rows is not None:
        data.setValue(path, catalogue.rows_to_text(rows))


def background_note(db, store) -> str:
    """DP-8177. What to say when the mesh does not use the field, or ''."""
    if BACKGROUND not in store.entries \
            or stored_inputs(db)['use_as_background']:
        return ''
    return ('The size field is switched off as the background size, so the '
            'mesh does not follow it. To use it, open the settings row, '
            'switch it on and tick Background.')


def _typed_target(db, store) -> float:
    """The target size when it is a person's own, else 0."""
    entry = store.entries.get(gmsh_mapping.GLOBAL_TARGET)
    held = current_values(db, [gmsh_mapping.GLOBAL_TARGET])[0].get(
        gmsh_mapping.GLOBAL_TARGET)
    if entry is not None and _same(held, entry.value):
        return 0.0
    try:
        return max(float(held or 0.0), 0.0)
    except (TypeError, ValueError):
        return 0.0


def target_kept_note(db, store) -> str:
    """DP-8792. What to say when the field decides beside a target size
    somebody typed, or ''."""
    from .background import TARGET_KEPT
    return TARGET_KEPT if stored_inputs(db)['use_as_background'] \
        and _typed_target(db, store) else ''


def of_the_typed_target(db, store, field):
    """DP-8792. *field* as the run sees it while a typed target size stands
    in for it: that one size everywhere. ``None`` when the field counts."""
    from .background import SET_ASIDE
    from .field_model import SizeField
    entry = store.entries.get(BACKGROUND)
    size = _typed_target(db, store)
    if not size or entry is None or entry.reason != SET_ASIDE \
            or stored_inputs(db)['use_as_background']:
        return None
    return SizeField(field.origin, field.length, field.leaves_ijk,
                     field.leaves_level, np.full(len(field.leaves_size), size),
                     field.meta, field.directory)


def structured_scopes(db) -> set:
    """Scope tokens of the curve rows that ask for a structured surface."""
    _registry, collections = _collection_paths()
    base = collections.get(gmsh_mapping.CURVES)
    if base is None:
        return set()
    try:
        keys = db.getKeys(base)
    except Exception:                                       # noqa: BLE001
        return set()
    found = set()
    for key in keys:
        if _get(db, f'{base}/{key}/transfiniteSurface') in (True, 'true',
                                                            'True', 1):
            scope = _get(db, f'{base}/{key}/scopeToken')
            if scope:
                found.add(_safe(scope))
    return found


def gmsh_extras(engine: str, db, case_path, staged, settings) -> dict:
    """What `proposals_for` needs of the geometry's curves and volumes.

    Decided here, beside `proposals_for`, so the facade never compares engine
    names: an engine whose controls are not curves and volumes gets nothing.
    Returns the keyword arguments and ``notes`` (said once on the card).
    """
    if engine != 'gmsh':
        return {}
    from .structure import read_structure
    try:
        found = read_structure(case_path, staged,
                               float(settings.get('feature_angle') or 30.0))
    except Exception as error:                              # noqa: BLE001
        # Plan 47 SZ1. Both engines are proposed on every run; a structure
        # the reader cannot take costs the Gmsh curve rows, not the run.
        return {'structured': structured_scopes(db),
                'notes': [f'curves and volumes were not read: {error}']}
    # Plan 47 SZ12 (live, elbow). Only a curve or volume that has a control
    # row is sized: proposing for every curve of a fresh case named rows no
    # store has (no_row). Rows marked "from field" are SZ6.
    curves = _control_tokens(db, gmsh_mapping.CURVES)
    volumes = _control_tokens(db, gmsh_mapping.VOLUMES)
    return {'curves': {_safe(k): v for k, v in found.curves.items()
                       if _safe(k) in curves},
            'volumes': {_safe(k): v for k, v in found.volumes.items()
                        if _safe(k) in volumes},
            'structured': structured_scopes(db),
            'notes': [*found.notes, *_beside_notes(case_path)]}


def _beside_notes(case_path) -> list:
    """DP-8595. The proposals are read from the imported surfaces."""
    from foammesh.core.gmsh.execution import has_built_model

    try:
        built = has_built_model(case_path)
    except (OSError, TypeError, ValueError):
        return []
    return ['the sizes were read from the imported geometry; the solids made '
            'with Build solid take the sizes of the Sizing step'] \
        if built else []


def _control_tokens(db, collection: str) -> set:
    """The safe names of the control rows *collection* holds."""
    _registry, collections = _collection_paths()
    base = collections.get(collection)
    if base is None:
        return set()
    try:
        keys = list(db.getKeys(base))
    except Exception:                                       # noqa: BLE001
        return set()
    found = set()
    for key in keys:
        for name_field in _NAME_FIELDS:
            name = _get(db, f'{base}/{key}/{name_field}')
            if name not in (None, ''):
                found.add(_safe(name))
    return found


# -- surfaces to the groups that refine them ------------------------------------ #

#: Which stored geometry field binds a surface to a group, per collection.
_GROUP_BINDINGS = {
    snappy_mapping.SURFACES: 'castellationGroup',
    snappy_mapping.LAYER_GROUPS: 'layerGroup',
}


def _min_value(values):
    return min(values)


def _first_value(values):
    return values[0]


#: How several surfaces of one group combine for each proposed element: the
#: coarsest of the minimums, the finest of the rest.
_COMBINE = {
    'surfaceRefinement.minimumLevel': _min_value,
    'firstLayerThickness': _min_value,
    'minThickness': _min_value,
    'includedAngle': _first_value,
}


def group_names_by_surface(db, collection: str, aliases=None) -> dict:
    """``{safe surface name: safe group name}`` for one group collection.

    ``aliases`` maps a staged surface name (the solid a patch was cut from,
    ``face0``) to the patch that carries it (``elbow_1``): a case whose STL was
    split by angle stages ``face<N>`` but binds its groups to the patches.
    """
    _registry, collections = _collection_paths()
    base = collections.get(collection)
    field = _GROUP_BINDINGS.get(collection)
    if base is None or field is None:
        return {}
    try:
        geometry = db.getKeys('geometry')
    except Exception:                                       # noqa: BLE001
        return {}
    found = {}
    for key in geometry:
        # Plan 47 SZ12. A volume row's castellationGroup names a refinement
        # *volume*; read against the surface groups it matched by key alone.
        if _get(db, f'geometry/{key}/gType') == 'volume':
            continue
        group = _get(db, f'geometry/{key}/{field}')
        name = _get(db, f'geometry/{key}/name')
        if group in (None, '', 'None') or name in (None, ''):
            continue
        label = _get(db, f'{base}/{group}/groupName')
        if label in (None, ''):
            continue
        found[_safe(name)] = _safe(label)
    return _of_the_staged(found, aliases)


def _of_the_staged(found: dict, aliases) -> dict:
    """*found* by the names the surfaces are staged under as well.

    DP-7990. An alias says which surface the staged one is. Another surface
    that happens to be called like the staged one is not it.
    """
    out = dict(found)
    for original, patch in (aliases or {}).items():
        out.pop(original, None)
        if patch in found:
            out[original] = found[patch]
    return out


def _by_the_app(db, group) -> bool:
    """Whether the refinement group *group* is the one the app made."""
    base = _collection_paths()[1][snappy_mapping.SURFACES]
    return _safe(_get(db, f'{base}/{group}/groupName')
                 or '').lower() == _APP_GROUP


def on_their_own(rows) -> set:
    """The targets whose surface takes a refinement group of its own.

    DP-8155. A thin body in the app's *walls* group needs cells the duct does
    not. A group a person made is left as they made it.
    """
    surfaces = {match.group('key') for row in rows
                if row.rule == snappy_mapping.OF_THE_BODY
                and (match := _ROW.match(row.target))}
    return {row.target for row in rows if (match := _ROW.match(row.target))
            and match.group('collection') == snappy_mapping.SURFACES
            and match.group('key') in surfaces}


#: The levels of a surface refinement group.
_LEVELS = ('surfaceRefinement.minimumLevel', 'surfaceRefinement.maximumLevel',
           'featureEdgeRefinementLevel', 'gapLevelIncrement')
MAX_LEVEL = snappy_mapping.MAX_LEVEL


def with_body_levels(db, case_path, rows, store, aliases=None,
                     categories=None, across: int = 1,
                     smallest: float = 0.0, largest: float = 0.0,
                     round_bodies: int = 0) -> tuple[list[Proposal], set]:
    """*rows* with levels at which a cell zone or a solid has *across* cells
    through its body, and the surfaces that need a group of their own for it.

    DP-8155. Read from the case as Apply would leave it, by the reading that
    refuses a case (``CaseBuilder.body_levels``). A level a person typed or
    locked stays; where it is too coarse for a cell in the body, so does the
    rest of that surface, and else the body gets as many cells across as it
    leaves (DP-8175). It reads the bodies, so the caller runs it in a worker,
    on a copy of the case. The rows of layers no run can grow are left out.

    DP-8245. The surfaces of a fin or a gap narrower than their cells are
    raised in the same way (:func:`narrow_places`), but for one too narrow for
    cells of *smallest*. That and *largest* are the sizes the field may give.

    The surfaces of a body the fluid goes round get levels that put
    *round_bodies* cells across its smallest side (:func:`thin_obstacles`),
    0 for none, but none finer than *smallest*.
    """
    from foammesh.core.engine.surface_capabilities import prepared_mapping
    from foammesh.openfoam.case_builder import CaseBuilder

    collections = _collection_paths()[1]
    raw, needs, apart, read = list(rows), {}, set(), {}
    prepared = prepared_mapping(case_path)
    if prepared is None:
        return raw, apart
    aliases = aliases or {}
    bodies = bodies_with_cells_of_their_own(db)
    narrow = narrow_places(db, case_path, smallest, max(
        largest, getattr(store, 'base_cell', None) or 0) or math.inf)
    thin_round = thin_obstacles(db, case_path) if round_bodies else {}
    if not (bodies or narrow or thin_round):
        return raw, apart
    if bodies:
        raw = _without_layers_inside(db, raw, aliases, prepared)
    sized = {match.group('key') for row in raw
             if (match := _ROW.match(row.target))
             and match.group('collection') == snappy_mapping.SURFACES}
    try:
        for _step in range(4):
            # Apply notes in the proposals what it wrote: copies of them.
            trial, data = copy.deepcopy(store), db.checkout()
            trial.propose(copy.deepcopy(regroup(
                db, snappy_mapping.body_levels(raw, needs), aliases,
                apart)[0]))
            skipped = _apply_on_a_copy(
                data, trial, db, case_path, aliases, categories)
            builder = CaseBuilder(data, None)
            wanted = builder.body_levels(
                prepared, read, across) if bodies else {}
            geometry = _geometry_rows(data)
            label = group_names_by_surface(
                data, snappy_mapping.SURFACES, aliases)
            thin, again = {}, False
            for gid, row in geometry.items():
                need = wanted.get(str(row.value('volume')))
                if gid in narrow and row.value('castellationGroup') not in (
                        None, '', 'None'):
                    here = builder.level_across(
                        prepared, narrow[gid], across, smallest)
                    # Two cells across hold it: then the field has the word.
                    if here is not None and here.least > max(
                            need.level if need is not None else 0,
                            int(_get(data, f'{collections[snappy_mapping.SURFACES]}/'
                                     f'{row.value("castellationGroup")}/'
                                     'surfaceRefinement/minimumLevel') or 0)):
                        need = here
                if gid in thin_round and row.value('castellationGroup') \
                        not in (None, '', 'None'):
                    here = builder.level_across(
                        prepared, thin_round[gid], round_bodies, smallest,
                        body=True)
                    if here is not None and here.level > max(
                            need.level if need is not None else 0,
                            int(_get(data, f'{collections[snappy_mapping.SURFACES]}/'
                                     f'{row.value("castellationGroup")}/'
                                     'surfaceRefinement/minimumLevel') or 0)):
                        need = here
                if row.value('gType') == 'surface' and need is not None:
                    name = _safe(row.value('name') or '')
                    thin.update({staged: (need, str(
                        row.value('castellationGroup'))) for staged in sized
                        if aliases.get(staged, staged) == name})
            for staged, (need, group) in thin.items():
                named = label.get(staged)
                theirs = {element for element in _LEVELS if skipped.get(
                    snappy_mapping.row_target(
                        snappy_mapping.SURFACES, named, element))
                    in (SKIP_TYPED, SKIP_LOCKED)}
                base = f'{collections[snappy_mapping.SURFACES]}/{group}'
                most = min([MAX_LEVEL, need.level, *(
                    int(_get(data, f'{base}/{element.replace(".", "/")}') or 0)
                    for element in _LEVELS[:3 if need.edges else 2]
                    if element in theirs)])
                if most < need.least:
                    continue        # a person's, and not fine enough
                need = replace(need, level=most, size=need.size * 2 ** (
                    need.level - most))
                members = {other for other in sized
                           if label.get(other) == named}
                if members - set(thin) and not theirs \
                        and _by_the_app(data, group):
                    members = {staged}
                    apart.add(staged)
                for member in members:
                    old = needs.get(member)
                    if old is None or need.level > old.level \
                            or need.edges and not old.edges:
                        needs[member] = need if old is None else replace(
                            need if need.level > old.level else old,
                            edges=need.edges or old.edges)
                        again = True
            if not again:
                break
    except Exception:                                       # noqa: BLE001
        logger.info('the thin bodies could not be sized', exc_info=True)
    return snappy_mapping.body_levels(raw, needs), apart


def narrow_places(db, case_path, smallest: float = 0.0,
                  largest: float = math.inf) -> dict:
    """``{surface row key: metres}``: how narrow the space that is meshed gets
    at the walls of the geometry, where cells of *smallest* still hold it and
    cells of *largest* do not.

    DP-8245. The field measures a gap at the corners of the triangles, and a
    flat fin has none but on its edges: a heat sink with fins of 1.5 mm was
    given cells of 7 mm, and the mesh was one cell.
    """
    from foammesh.core.geometry import thin_spaces
    from foammesh.db import surface_intent as model
    from foammesh.openfoam.surface_roles import effective_intent

    try:
        seeds = []
        for region in dict(db.getElements('region') or {}).values():
            seeds.append([float(value) for value in region.vector('point')])
        intent = effective_intent(db)
        walls = {str(key): model._text(row.get('patchUuid'))
                 for key, row in (intent.document.get('geometry') or {}).items()
                 if model._is_surface(row) and model._text(row.get('patchUuid'))
                 and intent.role(str(key)) == model.EXTERNAL}
        shells = thin_spaces.of_the_case(case_path, walls) if seeds else None
        found = {} if shells is None else thin_spaces.across(
            shells, walls, seeds)
        return {key: width for key, width in found.items()
                if .999 * float(smallest or 0) <= width / thin_spaces.CELLS
                < .999 * largest}
    except Exception:                                       # noqa: BLE001
        logger.info('the narrow places were not measured', exc_info=True)
        return {}


def thin_obstacles(db, case_path) -> dict:
    """``{surface row key: metres}``: the smallest side of the thinnest body
    with that surface, of the bodies the fluid goes round.

    A body with flat sides has no curvature and no gap, which is all the
    field measures: a post of 40 mm was given cells of 57 mm, and nothing but
    a sheet was left of it.
    """
    from foammesh.core.geometry import thin_bodies, thin_spaces
    from foammesh.core.mesh import snappy_farfield
    from foammesh.db import surface_intent as model
    from foammesh.openfoam.surface_roles import effective_intent

    try:
        seeds = [[float(value) for value in region.vector('point')]
                 for region in dict(db.getElements('region') or {}).values()]
        intent = effective_intent(db)
        walls = {str(key): model._text(row.get('patchUuid'))
                 for key, row in (intent.document.get('geometry') or {}).items()
                 if model._is_surface(row) and model._text(row.get('patchUuid'))
                 and intent.role(str(key)) == model.EXTERNAL}
        shells = thin_spaces.of_the_case(case_path, walls)
        return {} if shells is None else thin_bodies.across(
            shells, walls, seeds, snappy_farfield.active(db) is not None)
    except Exception:                                       # noqa: BLE001
        logger.info('the thin bodies were not measured', exc_info=True)
        return {}


def _without_layers_inside(db, rows, aliases, prepared) -> list[Proposal]:
    """*rows* without layers on the skin of a cell zone.

    DP-8175. snappyHexMesh grows none there (DP-7802), so the check of the
    mesh called the proposal poor for them. A skin in a layer group of the
    case keeps its rows: that group is a choice already made.
    """
    from foammesh.openfoam.case_builder import CaseBuilder
    try:
        inside = {_safe(name) for name in
                  CaseBuilder(db, None).faces_inside(prepared)}
        grouped = group_names_by_surface(
            db, snappy_mapping.LAYER_GROUPS, aliases)
    except Exception:                                       # noqa: BLE001
        logger.info('the faces inside the mesh were not read', exc_info=True)
        return rows

    def bare(row) -> bool:
        match = _ROW.match(row.target)
        if match is None \
                or match.group('collection') != snappy_mapping.LAYER_GROUPS:
            return False
        name = match.group('key')
        # A body's one surface is sized under the body's name, as its zone is.
        return name not in grouped and bool(
            inside & {name, _safe(aliases.get(name, name))})

    return [row for row in rows if not bare(row)]


def bodies_with_cells_of_their_own(db) -> bool:
    """Whether the case has an imported cell zone or a solid region."""
    def of(value):
        return str(getattr(value, 'value', value))

    data = db.data()
    return any(of(row.get('cfdType')) == 'cellZone'
               for row in (data.get('geometry') or {}).values()) or any(
        of(row.get('type')) == 'solid'
        for row in (data.get('region') or {}).values())


def regroup(db, proposals, aliases=None, apart=()
            ) -> tuple[list[Proposal], list[str]]:
    """Re-aim per-surface proposals at the group rows that refine them.

    The field sizes surfaces; the case refines *groups* (``walls`` binds every
    wall). A group takes the finest level of the surfaces bound to it (the
    coarsest for a minimum level). A surface bound to no group keeps its own
    target, which resolves to no row, and is returned as unmatched. The
    surfaces in *apart* get a group of their own at Apply (DP-8155).
    """
    maps = {collection: group_names_by_surface(db, collection, aliases)
            for collection in _GROUP_BINDINGS}
    bodies = body_names_by_surface(db, aliases)
    kept, grouped, unmatched = [], {}, []
    ramps: dict = {}
    for item in proposals:
        ramp = _RAMP.match(item.target)
        if ramp is not None:
            # DP-2865. A ramp is measured per surface and written per body.
            body = bodies.get(ramp.group('key'))
            if body is None:
                kept.append(item)
                if ramp.group('key') not in unmatched:
                    unmatched.append(ramp.group('key'))
            else:
                ramps.setdefault(body, []).append(item)
            continue
        match = _ROW.match(item.target)
        collection = match.group('collection') if match else None
        if collection not in maps:
            kept.append(item)
            continue
        group = maps[collection].get(match.group('key'))
        if collection == snappy_mapping.SURFACES \
                and match.group('key') in apart:
            kept.append(item)
            continue
        if group is None:
            kept.append(item)
            if match.group('key') not in unmatched:
                unmatched.append(match.group('key'))
            continue
        target = f"{collection}[{group}].{match.group('element')}"
        grouped.setdefault(target, []).append(item)
    for target, items in grouped.items():
        element = _ROW.match(target).group('element')
        combine = _COMBINE.get(element, max)
        # DP-7532. The edges of a group are those of its surfaces that have
        # edges; one without says nothing about them.
        items = [item for item in items
                 if item.rule != snappy_mapping.NO_EDGES] or items
        values = [item.value for item in items]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in values):
            combine = _first_value
        value = combine(values)
        chosen = next((i for i in items if i.value == value), items[0])
        badge = chosen.badge
        if len(items) > 1:
            badge = f'{badge} ({len(items)} surfaces)'
        kept.append(replace(chosen, target=target, value=value, badge=badge))
    for body, items in ramps.items():
        kept.append(replace(items[0], target=snappy_mapping.ramp_target(body),
                            value=merge_ramps([i.value for i in items])))
    return kept, unmatched


def merge_ramps(ramps) -> list:
    """One ramp that refines at least as far as each of *ramps* asks.

    Per level the farthest distance any ramp reaches, then the order snappy
    demands (distance up, level down): a band a finer level already reaches
    past is dropped.
    """
    farthest: dict = {}
    for ramp in ramps:
        for distance, level in ramp or ():
            level, distance = int(level), float(distance)
            farthest[level] = max(distance, farthest.get(level, 0.0))
    merged, reach = [], 0.0
    for level in sorted(farthest, reverse=True):
        if farthest[level] > reach:
            merged.append([farthest[level], level])
            reach = farthest[level]
    return merged


def body_names_by_surface(db, aliases=None) -> dict:
    """``{safe surface name: safe ramp group}`` through each surface's body.

    A distance ramp is a ``refinementRegions`` entry on the body's staged
    surface: the body's volume row bound to a distance-mode volume group whose
    ``volumeBands`` rows carry the group's name (``CaseBuilder``
    ``_registered_volume_name``). A body already bound names its group; an
    unbound one is named after itself, the group Apply creates for it.
    """
    rows = _geometry_rows(db)
    volumes = {}
    for key, row in rows.items():
        if row.value('gType') != 'volume' or str(
                row.value('shape') or '') != _TRI_SURFACE:
            continue
        group = row.value('castellationGroup')
        name = None
        if group not in (None, '', 'None'):
            name = _get(db, f'castellation/refinementVolumes/{group}/groupName')
        volumes[key] = _safe(name or row.value('name') or key)
    found = {}
    for row in rows.values():
        if row.value('gType') != 'surface' or not row.value('name'):
            continue
        body = volumes.get(str(row.value('volume')))
        if body is not None:
            found[_safe(row.value('name'))] = body
    return _of_the_staged(found, aliases)


# -- groups the field creates (Plan 47 SZ4) ---------------------------------- #

def _geometry_rows(db) -> dict:
    try:
        return {str(k): v for k, v in dict(
            db.getElements('geometry') or {}).items()}
    except Exception:                                       # noqa: BLE001
        return {}


def _unbound(value) -> bool:
    return value is None or str(value).strip() in ('', 'None')


def _surface_row(rows: dict, key: str, aliases=None):
    """The surface row whose safe name is *key* (or the patch it aliases)."""
    for wanted in dict.fromkeys(((aliases or {}).get(key, key), key)):
        for gid, row in rows.items():
            if row.value('gType') == 'surface' and _safe(
                    row.value('name') or '') == wanted:
                return gid, row
    return None, None


def _new_group(data, path: str, name: str, values: dict) -> str:
    element = data.newElement(path)
    element.setValue('groupName', name)
    for field, value in values.items():
        element.setValue(field, value)
    return str(data.addElement(path, element))


def publishes_as_wall(boundary) -> bool:
    """Whether a boundary publishes as a wall, so layers may grow on it.

    Plan 47 SZ12 (live, elbow). ``elbow_surface`` carries no category and its
    name says none, so ``layer_wall`` left it out and the field's layers named
    no row. A boundary with no category publishes as a wall (DP-867,
    ``gmsh.execution.surface_categories``); one whose category or name says
    inlet, outlet or interface still does not.
    """
    name, category = tuple(boundary)
    if layer_wall((name, category)):
        return True
    from foammesh.core.gmsh.layer_targets import layer_targets_module
    return (not str(category or '').strip()
            and layer_targets_module().boundary_category(name, '')
            == 'unclassified')


def _but_its_levels(data, path: str, group: str) -> dict:
    """What a refinement group holds besides its name and its levels."""
    row = data.data()
    for key in (*path.split('/'), group):
        row = row[key]
    found = {}
    for field, value in row.items():
        found.update({f'{field}/{part}': item for part, item in value.items()}
                     if isinstance(value, dict) else {field: value})
    left = {'groupName', *(name.replace('.', '/') for name in _LEVELS)}
    return {field: value for field, value in found.items()
            if field not in left and value not in (None, '')}


def ensure_groups(data, targets, aliases=None, categories=None,
                  locked_by=None, left=None, apart=()) -> list[str]:
    """Create and bind the groups the field's targets need, in *data*.

    DP-2863/2864/2865. On a fresh case no group refines the surfaces the field
    sized, so every level, layer and band resolved to no row. For a target
    that names no row, a group named after its surface is created and the
    surface (for a ramp, the body) is bound to it, so the target names it. A
    surface or body the user already bound keeps its group. Layer groups go
    on walls only (``layer_wall``; ``categories`` maps a patch name to its
    category). Returns the targets the call made resolvable.

    DP-7972. The binding is stored on the surface, which another step may
    hold: where ``locked_by(path)`` names a locked step nothing is made, and
    ``left[target]`` is that step.

    DP-8155. The surface of a target in *apart* leaves the group the app made
    for all of them.
    """
    def held(target, path) -> bool:
        step = locked_by(path) if locked_by is not None else ''
        if step and left is not None:
            left[target] = step
        return bool(step)

    _registry, collections = _collection_paths()
    rows = _geometry_rows(data)
    made = []
    for target in targets:
        # DP-8155. One in *apart* is found through the app's group it leaves.
        if target not in apart and resolve_target(
                data, target)[0] is not None:
            continue
        ramp = _RAMP.match(target)
        if ramp is not None:
            for gid, row in rows.items():
                if (row.value('gType') == 'volume'
                        and str(row.value('shape') or '') == _TRI_SURFACE
                        and _safe(row.value('name') or '') == ramp.group('key')
                        and _unbound(row.value('castellationGroup'))):
                    if held(target, f'geometry/{gid}/castellationGroup'):
                        break
                    group = _new_group(
                        data, 'castellation/refinementVolumes',
                        str(row.value('name')), {'mode': 'distance'})
                    data.setValue(f'geometry/{gid}/castellationGroup', group)
                    made.append(target)
                    break
            continue
        match = _ROW.match(target)
        if match is None or match.group('collection') not in _GROUP_BINDINGS:
            continue
        collection = match.group('collection')
        gid, row = _surface_row(rows, match.group('key'), aliases)
        if row is None or str(row.value('shape') or _TRI_SURFACE) \
                != _TRI_SURFACE:
            continue
        binding = _GROUP_BINDINGS[collection]
        if not _unbound(row.value(binding)) and not (
                target in apart and _by_the_app(data, row.value(binding))):
            continue
        name = str(row.value('name'))
        if collection == snappy_mapping.LAYER_GROUPS and not publishes_as_wall((name, (categories or {}).get(name, ''))):
            continue
        if held(target, f'geometry/{gid}/{binding}'):
            continue
        # Named as the target names it (the staged surface, which may be the
        # body the row belongs to), so the target resolves to it.
        # DP-8155. What else the app's group holds goes with the surface.
        others = {} if _unbound(row.value(binding)) else _but_its_levels(
            data, collections[collection], str(row.value(binding)))
        group = _new_group(data, collections[collection],
                           match.group('key') or name, others)
        data.setValue(f'geometry/{gid}/{binding}', group)
        made.append(target)
    return made


def body_aliases(db) -> dict:
    """``{body: its one surface}`` where the field's name is the body's.

    Plan 47 SZ12 (live, elbow). An STL of one solid is staged under the
    solid's name (``elbow``) while its one boundary row is ``elbow_surface``,
    so every per-surface proposal named no row and no group. A body with
    exactly one surface row stands for that row; a name a surface row has
    itself is never aliased.
    """
    rows = _geometry_rows(db)
    surfaces = {_safe(r.value('name') or '') for r in rows.values()
                if r.value('gType') == 'surface'}
    children: dict = {}
    for row in rows.values():
        if row.value('gType') == 'surface' and not _unbound(row.value('volume')):
            children.setdefault(str(row.value('volume')), []).append(
                _safe(row.value('name') or ''))
    found = {}
    for gid, row in rows.items():
        if row.value('gType') != 'volume':
            continue
        body = _safe(row.value('name') or '')
        kids = children.get(str(gid), [])
        if body and len(kids) == 1 and body not in surfaces:
            found[body] = kids[0]
    return found


def _ramp_group(db, key: str):
    """The refinementVolumes row named *key* that a volume row is bound to."""
    try:
        groups = list(db.getKeys('castellation/refinementVolumes'))
    except Exception:                                       # noqa: BLE001
        return None
    bound = {str(row.value('castellationGroup'))
             for row in _geometry_rows(db).values()
             if row.value('gType') == 'volume'}
    for group in groups:
        name = _get(db, f'castellation/refinementVolumes/{group}/groupName')
        if name is not None and _safe(name) == key and str(group) in bound:
            return group
    return None


def ramp_is_users(db, target: str) -> bool:
    """A ramp lands only on a distance-mode group; another mode is theirs."""
    match = _RAMP.match(target)
    group = None if match is None else _ramp_group(db, match.group('key'))
    if group is None:
        return False
    mode = _get(db, f'castellation/refinementVolumes/{group}/mode')
    return 'distance' not in str(getattr(mode, 'value', mode)).lower()


#: Plan 47 SZ1. Every field run proposes for both engines, so switching the
#: engine finds its numbers already filled.
ENGINES = ('snappy', 'gmsh')

#: DP-7535. The engines that mesh the size field itself. Any other, and a case
#: that has not chosen one, refines a base grid.
FIELD_ENGINES = ('gmsh',)


def proposals_for(engine: str, field, staged, bounds, settings,
                  **extra) -> list[Proposal]:
    if engine == 'gmsh':
        rows = gmsh_proposals(field, staged, bounds, settings, **{
            k: v for k, v in extra.items()
            if k in ('user_fields', 'curves', 'volumes', 'structured',
                     'walls', 'layered', 'outside', 'notes', 'asked')})
    else:
        engine = 'snappy'
        rows = snappy_proposals(field, staged, bounds, settings, **{
            k: v for k, v in extra.items()
            if k in ('locked_cells', 'user_cell', 'grid')})
    for row in rows:
        row.engine = engine
    return rows


def proposals_all(field, staged, bounds, settings, extras: dict
                  ) -> list[Proposal]:
    """Both engines' proposals; ``extras`` maps engine -> its keywords."""
    rows = []
    for engine in ENGINES:
        rows += proposals_for(engine, field, staged, bounds, settings,
                              **dict(extras.get(engine) or {}))
    return rows


# -- walls -------------------------------------------------------------------- #

def _written_as(case_path, aliases):
    """``staged name -> the names its boundary may have in the case``.

    DP-7990. The name the prepared geometry writes for it and the name of
    its row, where they are known. Its staged name may be what another
    boundary is called.
    """
    from .staging import staged_groups
    known = {name: _safe(group.get('solver_name') or name)
             for name, group in staged_groups(case_path).items()}
    return lambda name: (known.get(name, name),
                         aliases.get(name, known.get(name, name)))


def gmsh_layer_scope(db, case_path, surfaces, aliases: dict) -> dict:
    """Which *surfaces* the Gmsh layers of the case grow on, and from outside.

    DP-7552. Read as the run reads it: its categories, where a surface with
    none is a wall whatever it is called, and its patch choice. Layers do not
    meet the surfaces that grow none, and in an outer domain the fluid is
    round the bodies, not in them. A choice that names no surface here yet is
    read as every wall.
    """
    from foammesh.core.geometry.prepared import PreparedGeometryStore
    from foammesh.core.gmsh import execution
    from foammesh.core.gmsh.layer_targets import (
        MODE_SELECTED, normalise_mode, patch_names)
    from foammesh.core.gmsh.surface_roles import lowered_surface_intent
    prepared = PreparedGeometryStore(case_path).current()
    categories = {} if prepared is None else {
        _safe(name): category for name, category
        in execution.role_surface_categories(
            execution.surface_categories(prepared),
            lowered_surface_intent(db, prepared)).items()}
    written = _written_as(case_path, aliases)
    names = {name: written(name) for name in surfaces}
    layered = {name for name, called in names.items() if layer_wall(
        (name, next((categories[c] for c in called if c in categories),
                    'wall')))}
    base = 'gmsh/boundaryLayers'
    if normalise_mode(_get(db, f'{base}/patchMode')) == MODE_SELECTED:
        chosen = {_safe(name) for name in patch_names(
            _get(db, f'{base}/patches'))}
        layered = {name for name, called in names.items()
                   if chosen.intersection(called)} or layered
    return {'layered': layered,
            'outside': _truthy(_get(db, 'gmsh/farfield/enabled', False))}


def layer_wall(boundary) -> bool:
    """Whether a ``(name, category)`` boundary is a wall layers may grow on.

    The rule Gmsh's "All eligible walls" uses (``layer_targets``), so both
    engines put layers on the same surfaces.
    """
    from foammesh.core.gmsh.layer_targets import eligible_wall_names
    return bool(eligible_wall_names([tuple(boundary)]))


# -- the stage that owns a control (FIX-H) ------------------------------------ #

#: The snappy stages upstream of Castellation, where the card sits, and the
#: controls each one reads. Their stage fingerprints hash these values, so a
#: write after the stage ran makes it stale and Castellate refuses until it
#: is rerun ("upstream mesh stages are stale ...: blockMesh, surfaceFeatures").
_UPSTREAM_OWNERS = (
    ('meshing.base_grid.', 'blockMesh'),
)
_UPSTREAM_ELEMENTS = (
    (f'{snappy_mapping.SURFACES}[', '.includedAngle', 'surfaceFeatures'),
)


def owning_stage(target: str) -> str | None:
    """The snappy stage upstream of Castellation that reads *target*."""
    for prefix, stage in _UPSTREAM_OWNERS:
        if target.startswith(prefix):
            return stage
    for prefix, suffix, stage in _UPSTREAM_ELEMENTS:
        if target.startswith(prefix) and target.endswith(suffix):
            return stage
    return None


def stages_run(case_path) -> set:
    """The stages ``stage-runs.json`` records a run of."""
    import json
    path = (Path(case_path) / 'foammesh' / 'dictionaries'
            / 'stage-runs.json')
    try:
        stages = json.loads(path.read_text('utf-8')).get('stages') or {}
    except (OSError, ValueError, AttributeError):
        return set()
    return set(stages) if isinstance(stages, dict) else set()


def base_grid_is_users(db, case_path, store=None) -> bool:
    """Whether the base grid is the user's: run already, or typed.

    blockMesh ran on it, a target cell size was typed in target-size mode,
    or a cell count was typed in counts mode. Such a grid is respected
    (Plan 41 4.8.3): Apply leaves it and every level is computed against it.
    """
    return ('blockMesh' in stages_run(case_path)
            or base_grid_is_typed(db, store_for(case_path)
                                  if store is None else store))


#: The base grid's counts, and every control of its size.
GRID_COUNTS = (snappy_mapping.BASE_X, snappy_mapping.BASE_Y,
               snappy_mapping.BASE_Z)
GRID_TARGETS = (snappy_mapping.BASE_MODE, *GRID_COUNTS,
                snappy_mapping.BASE_TARGET)


def _hand_written(db) -> bool:
    """Whether the base grid is blocks written by hand."""
    from foammesh.openfoam.case_builder import CaseBuilder
    try:
        return CaseBuilder(db, None)._authored_background() is not None
    except Exception:                                       # noqa: BLE001
        return True         # blocks the writer refuses are still a person's


def base_grid_is_typed(db, store) -> bool:
    """Whether a person, or a model they loaded, sized the base grid.

    DP-7533. What the last Apply wrote is not typed: it used to be taken for
    a typed value because it is not the schema default, and a second Compute
    and Apply never moved the grid. The controls the grid is written from
    count, and the mode with them: one that no longer holds what Apply wrote
    was changed by a person, and so was a grid they locked a part of.
    """
    from .proposals import _empty
    if _hand_written(db):
        return True
    mode = str(_get(db, 'baseGrid/sizingMode', 'counts'))
    used = ((snappy_mapping.BASE_TARGET,) if mode == 'target_size'
            else GRID_COUNTS)
    for target in (snappy_mapping.BASE_MODE, *used):
        path, _reason = resolve_target(db, target)
        if path is None:
            continue
        held, entry = _get(db, path), store.entries.get(target)
        if entry is not None and entry.locked:
            return True
        if entry is not None and entry.applied is not None \
                and not entry.from_model:
            if not _same(held, entry.applied):
                return True
            continue
        if target == snappy_mapping.BASE_MODE or _empty(held):
            continue
        default = default_of(target)
        if default is None or not _same(held, default):
            return True
    return False


class _Instead:
    """A case's settings with some of them read as other values."""

    def __init__(self, db, values: dict):
        self._db, self._values = db, values

    def getValue(self, path, *args, **kwargs):              # noqa: N802
        if path in self._values:
            return self._values[path]
        return self._db.getValue(path, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._db, name)


def writer_grid(db, bounds, size: float) -> dict | None:
    """The base grid the writer makes of cells no larger than *size*.

    DP-7530. The one count of the base grid. The block is the writer's own
    (the standoff, the outer Hex6, the Outer domain and the typed bounds are
    in it), not the extent of the bodies: counts over the bodies made cells
    several times too large in any larger block. ``mode`` is ``counts``,
    ``cells`` those counts. Where counts would fill a far field with cells of
    *size*, or leave the user's fine zone unused, ``mode`` is ``target_size``
    and the writer coarsens away from the bodies. ``cell`` is the longest
    edge of a cell around the bodies, the one every level is counted from.
    ``None`` for blocks written by hand, or when the block cannot be made.
    """
    from foammesh.core.geometry import BBox
    from foammesh.core.mesh import background_estimate, snappy_farfield
    from foammesh.openfoam.case_builder import CaseBuilder

    def written(**values):
        return _Instead(db, {f'baseGrid/{k}': v for k, v in values.items()})

    try:
        size = float(size)
        cells, before = (2, 2, 2), None
        # The block round an Outer domain grows with the cell, so its counts
        # are found with it; any other block is the same each time.
        for _step in range(6):
            counts = dict(zip(('numCellsX', 'numCellsY', 'numCellsZ'), cells))
            builder = CaseBuilder(
                written(sizingMode='counts', **counts),
                BBox(*(float(value) for value in bounds)))
            if builder._authored_background() is not None:
                return None
            block = builder._bbox_tuple(builder._effective_bbox())
            # A span that is a whole number of cells but for the precision
            # an STL file is written in is that number. DP-7537: at least
            # two cells across. With one, every point of a cell in a thin
            # slab is on the surface; snappyHexMesh takes such cells apart
            # (MEASURED on ERE-5: one cell was left of 225).
            before, cells = cells, tuple(max(2, int(np.ceil(
                (block[2 * axis + 1] - block[2 * axis]) / size - 1e-4)))
                for axis in range(3))
            if cells == before:
                break
        fine = str(_get(db, 'baseGrid/fineZone/method', 'none') or 'none')
        if snappy_farfield.active(db) is not None or fine != 'none':
            mode, view = 'target_size', written(
                sizingMode='target_size', targetCellSize=size)
        else:
            mode, view = 'counts', written(sizingMode='counts', **dict(zip(
                ('numCellsX', 'numCellsY', 'numCellsZ'), cells)))
        found = background_estimate.estimate(view, bounds, available_bytes=0)
    except Exception:                                       # noqa: BLE001
        # The writer refuses this block at the run, and says why there.
        return None
    cell = None if found is None else (found.near_cell or found.cell)
    if not cell:
        return None
    return {'mode': mode, 'cells': cells, 'cell': float(cell), 'size': size}


def grid_values(grid: dict) -> dict:
    """``{target: value}`` of the controls *grid* is written from."""
    return {snappy_mapping.BASE_MODE: grid['mode'],
            **dict(zip(GRID_COUNTS, grid['cells'])),
            snappy_mapping.BASE_TARGET: grid['size']}


def applied_grid(store) -> bool:
    """Whether an Apply wrote the base grid from the size field."""
    entry = store.entries.get(snappy_mapping.BASE_MODE)
    return bool(entry is not None and entry.size and store.base_cell
                and entry.applied is not None and not entry.from_model)


def recount_grid(data, store, bounds) -> dict:
    """Count an applied grid again in the checked-out *data*.

    A standoff, an outer box or an Outer domain changed after Apply is
    divided by the same cell size, not by the counts of the block before.
    The size is that of the cell the levels were counted from, so they stay
    right. Returns ``{target: value}`` of what changed; *store* is not saved.
    """
    if not applied_grid(store) or base_grid_is_typed(data, store):
        return {}
    grid = writer_grid(data, bounds, store.base_cell)
    if grid is None:
        return {}
    wanted = {target: value for target, value in grid_values(grid).items()
              if (entry := store.entries.get(target)) is not None
              and entry.applied is not None}
    held, _missing = current_values(data, list(wanted))
    writes = {target: value for target, value in wanted.items()
              if not _same(held.get(target), value)}
    done, _failed = write_values(data, data, writes)
    badge = snappy_mapping.grid_badge(grid['size'], grid['cells'])
    for target in done:
        entry = store.entries[target]
        entry.value = entry.applied = writes[target]
        entry.badge = badge
    return {target: writes[target] for target in done}


def user_base_cell(db, bounds) -> float | None:
    """The base cell the case's own grid gives around the bodies."""
    from foammesh.core.mesh import background_estimate
    try:
        found = background_estimate.estimate(db, bounds, available_bytes=0)
    except Exception:                                       # noqa: BLE001
        return None
    if found is None:
        return None
    cell = found.near_cell or found.cell
    if not cell and found.source == 'blocks':
        # DP-7530. Blocks written by hand: their longest cell edge.
        from foammesh.core.geometry import BBox
        from foammesh.openfoam.case_builder import CaseBuilder
        cell = CaseBuilder(db, BBox(*(float(value) for value in bounds))
                           )._largest_background_cell()
    return float(cell) if cell else None


def grid_extras(engine: str, db, case_path, bounds, size=None,
                store=None) -> dict:
    """What `proposals_for` needs to know about the case's own base grid.

    FIX-H. An engine whose levels are counted from a background grid (snappy)
    computes them against the cell the user's grid really gives, once that
    grid is the user's (typed, or blockMesh already ran; Plan 41 4.8.3). An
    engine without one (Gmsh) needs nothing. Decided here, beside
    `proposals_for`, so the facade never compares engine names.
    """
    if engine == 'gmsh':
        return {}
    store = store_for(case_path) if store is None else store
    found = {}
    grid = None if size is None else writer_grid(db, bounds, size)
    if grid is not None:
        # DP-7530. The bulk size *size* over the block the writer makes. A
        # target size a person or a model gave is not proposed over.
        found['grid'] = dict(grid, typed_size=(
            snappy_mapping.BASE_TARGET not in store.entries
            and base_grid_is_typed(db, store)))
    if base_grid_is_users(db, case_path, store):
        found['user_cell'] = user_base_cell(db, bounds)
    return found


def grid_cell(extras: dict) -> float | None:
    """The base cell the levels are counted from, of :func:`grid_extras`."""
    return extras.get('user_cell') or (extras.get('grid') or {}).get('cell')


def _prepared_boundaries(case_path) -> tuple:
    """``(name, category)`` of the prepared boundaries; empty without any."""
    from foammesh.core.geometry.boundary_roles import boundaries_from_manifest
    from foammesh.core.geometry.prepared import (
        PreparedGeometryError, PreparedGeometryStore)
    try:
        prepared = PreparedGeometryStore(case_path).current()
    except (PreparedGeometryError, OSError, ValueError):
        return ()
    return boundaries_from_manifest(getattr(prepared, 'group_manifest', None))


def _layers_grown(db, case_path, aliases, categories):
    """``(surface, layers its group asks for) -> layers the run grows``.

    The Boundary layers step may be skipped, may size every layer by one
    first height, and makes its default group at the run when there is none:
    on the walls among the prepared boundaries, as
    ``layers_default.plan_layers_group`` does (DP-7778).
    """
    from foammesh.core.engine import ENGINE_REGISTRY
    from foammesh.core.geometry.boundary_roles import (
        UNKNOWN_ROLE, boundary_role, default_layer_targets)
    from foammesh.core.meshing import layers_default
    try:
        skipped = ENGINE_REGISTRY.get('snappy').layers_skipped(case_path)
    except Exception:                                       # noqa: BLE001
        skipped = False
    if skipped:
        return lambda name, layers: 0
    if not snappy_mapping.layer_proposals_wanted(
            _get(db, 'addLayers/firstLayerMode')):
        count = int(float(_get(db, 'addLayers/firstLayerCount', 5)))
        return lambda name, layers: count if layers else 0
    if not db.getKeys('addLayers/layers') \
            and not _truthy(_get(db, 'addLayers/defaulted', False)):
        roles = {**categories, **{
            _safe(name): category
            for name, category in _prepared_boundaries(case_path)
            if boundary_role(name, category) != UNKNOWN_ROLE}}
        walls = set(default_layer_targets(roles.items()))
        written = _written_as(case_path, aliases)
        return lambda name, _layers: (
            layers_default.SURFACE_LAYERS
            if walls.intersection(written(name)) else 0)
    return lambda name, layers: layers


#: The last count and what it was made of: a page asks each time it shows.
_COUNTED: dict = {}


def target_is_proposed(db, case_path, store=None) -> bool:
    """DP-7715. Whether the stored target size is the size field's own."""
    store = store_for(case_path) if store is None else store
    entry = store.entries.get(gmsh_mapping.GLOBAL_TARGET)
    if entry is None or entry.applied is None or entry.from_model \
            or entry.source != SOURCE_FIELD:
        return False
    held, _missing = current_values(db, [gmsh_mapping.GLOBAL_TARGET])
    return _same(held.get(gmsh_mapping.GLOBAL_TARGET), entry.applied)


def growing_gradation(db) -> float | None:
    """DP-7715. The rate the size field grows at beyond its largest size, or
    ``None``: a largest or bulk size a person typed is kept."""
    stored = stored_inputs(db)
    if stored['hmax'] > 0 or stored['hbulk'] > 0:
        return None
    return stored['gradation']


def _smallest_and_factor(db, store, cap: float) -> tuple[float, float]:
    """DP-8634. The smallest size and the size factor of the run, once the
    proposals of *store* are applied. Unset, the smallest is a tenth of the
    target size *cap* (``derive_global_sizing``)."""
    minimum, scale = gmsh_mapping.GLOBAL_MINIMUM, gmsh_mapping.SIZE_FACTOR
    values, _missing = current_values(db, [minimum, scale])
    values.update(copy.deepcopy(store).apply(
        values, targets={minimum}, defaults=defaults_for(values, db))[0])
    return (float(values.get(minimum) or 0) or cap / 10,
            float(values.get(scale) or 1))


def gmsh_cells(db, field, staged, bounds, store) -> int | None:
    """DP-7715. The cells Gmsh makes of the size field in an outer domain.

    Counted as the run makes them once the proposals are applied: a typed
    target size is kept through the domain, one the field proposes grows away
    from the bodies. ``None`` without an outer domain Gmsh can build.
    """
    from foammesh.core.gmsh import domain_growth
    from foammesh.core.mesh import farfield_spec, snappy_farfield
    from . import mesh_estimate

    try:
        spec = farfield_spec.read(db)
        if not spec.enabled:
            return None
        ordered = snappy_farfield.gmsh_bounds(bounds)
        primitive = spec.resolve(ordered)
        entry = store.entries.get(gmsh_mapping.GLOBAL_TARGET)
        typed, _missing = current_values(db, [gmsh_mapping.GLOBAL_TARGET])
        typed = float(typed.get(gmsh_mapping.GLOBAL_TARGET) or 0.0)
        ours = entry is not None and entry.source == SOURCE_FIELD and (
            not typed or _same(typed, entry.applied))
        cap = float(entry.value) if ours else typed or field.hbulk
        growth = domain_growth.of(
            spec, ordered, cap, growing_gradation(db)) if ours else {}
        files = {}
        for item in staged:
            files.setdefault(item.source or item.name, []).extend(
                tris for _name, tris in staged_solids(item.path))
        solids = mesh_estimate._solids(
            [np.concatenate(parts) for parts in files.values()])
        return domain_growth.count_field(
            field, primitive, ordered, cap, growth,
            (lambda points: mesh_estimate._inside(points, solids).any(axis=1))
            if solids else None, *_smallest_and_factor(db, store, cap))
    except Exception:                                       # noqa: BLE001
        # A domain the run refuses, said when the mesh is made.
        logger.info('the cells of the outer domain could not be estimated',
                    exc_info=True)
        return None


def _apply_on_a_copy(data, held, db, case_path, aliases=None,
                     categories=None) -> dict:
    """What Apply does, on a checkout and a store that are copies; which
    targets it leaves, and why."""
    typed_grid = base_grid_is_users(db, case_path, held)
    ran = stages_run(case_path)
    ensure_groups(data, [t for t, e in held.entries.items()
                         if e.engine == 'snappy' and not e.locked],
                  aliases, categories,
                  apart=on_their_own(held.entries.values()))
    values, _missing = current_values(data, list(held.entries))
    writes, skipped = held.apply(
        values, defaults=defaults_for(values, data), engine='snappy')
    write_values(data, data, {
        target: value for target, value in writes.items()
        if owning_stage(target) not in ran and not (
            typed_grid and target in GRID_TARGETS)
        and not ramp_is_users(data, target)})
    return skipped


def snappy_cells(db, case_path, staged, bounds, angle: float, store,
                 aliases=None, categories=None) -> int | None:
    """The cells snappyHexMesh makes once the proposals are applied.

    DP-7535. Counted from the controls as Apply would leave them, typed ones
    as they are, over the block the writer makes. ``None`` when the writer
    cannot make that block.
    """
    from foammesh.core.geometry import BBox
    from foammesh.core.mesh import snappy_farfield
    from foammesh.openfoam.case_builder import CaseBuilder
    from . import mesh_estimate
    from .staging import staged_groups

    held, data = copy.deepcopy(store), db.checkout()
    _apply_on_a_copy(data, held, db, case_path, aliases, categories)

    def read(collection, name, element):
        target = snappy_mapping.row_target(collection, name, element)
        value = current_values(data, [target])[0].get(target)
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0

    refined = group_names_by_surface(data, snappy_mapping.SURFACES, aliases)
    layered = group_names_by_surface(data, snappy_mapping.LAYER_GROUPS, aliases)
    bodies = body_names_by_surface(data, aliases)
    grown = _layers_grown(data, case_path, aliases or {}, categories or {})
    wanted = {}
    for item in staged:
        name, ramp = item.name, []
        group = refined.get(name, name)
        if name in bodies:
            target = snappy_mapping.ramp_target(bodies[name])
            if not ramp_is_users(data, target):
                ramp = current_values(data, [target])[0].get(target) or []
        low = read(snappy_mapping.SURFACES, group,
                   'surfaceRefinement.minimumLevel')
        wanted[name] = dict(
            minimum=low,
            maximum=max(low, read(snappy_mapping.SURFACES, group,
                                  'surfaceRefinement.maximumLevel')),
            edge_level=read(snappy_mapping.SURFACES, group,
                            'featureEdgeRefinementLevel'),
            layers=grown(name, read(
                snappy_mapping.LAYER_GROUPS, layered.get(name, name),
                'nSurfaceLayers')),
            ramp=[[float(d), int(level)] for d, level in ramp])
    held_as = data.data()
    try:
        builder = CaseBuilder(data, BBox(*(float(v) for v in bounds)))
        plan = builder.background_plan()
        farfield, seeds = builder._farfield(), builder._fluid_seeds()
        block, counts = plan.get('block'), plan.get('counts')
        if not block or not counts:
            # Blocks written by hand: as if they filled the model's box.
            cell = builder._largest_background_cell()
            block = [float(v) for v in bounds]
            counts = [max(1, int(np.ceil(
                (block[2 * k + 1] - block[2 * k]) / cell - 1e-6)))
                for k in range(3)]
        shape = dict(
            block=list(block), counts=list(counts), seeds=seeds,
            between=int(float(_get(
                data, 'castellation/nCellsBetweenLevels', 3))),
            resolve_angle=float(_get(
                data, 'castellation/resolveFeatureAngle', 30.0)),
            near=plan.get('near'), raised=int(plan.get('level') or 0))
        key = repr((wanted, shape, farfield and farfield.primitive, angle,
                    [held_as.get(name) for name in (
                        'geometry', 'region', 'castellation', 'addLayers')],
                    [(str(item.path), Path(item.path).stat().st_mtime_ns)
                     for item in staged]))
        if key not in _COUNTED:
            geometry = _surface_geometry(staged)
            # DP-8246. The skin of a cell zone, a wall between regions and a
            # baffle divide no space and get no layers. MEASURED: the cells
            # in a zone were left out, 13 % of the mesh round a porous plate.
            inside = _faces_without_layers(
                data, case_path, geometry, aliases or {})
            for name in inside & set(wanted):
                wanted[name]['layers'] = 0
            source, files = _files(staged, geometry, inside)
            edges, _total = surface_edges(
                [(name, source[name], item[0])
                 for name, item in geometry.items()], angle)
            # DP-8859. The volumes that refine, and the surfaces of the
            # drawn shapes: a box at level 3 held most of the cells.
            groups, bodies = staged_groups(case_path), {}
            for name, item in geometry.items():
                bodies.setdefault(str((groups.get(name) or {}).get(
                    'geometry_id') or ''), []).append(item[0])
            bodies.pop('', None)
            asked = builder.volume_levels_asked(bodies={
                name: np.concatenate(parts)
                for name, parts in bodies.items()})
            drawn, walls = _drawn_surfaces(
                builder, shape['block'], lambda name: grown(name, read(
                    snappy_mapping.LAYER_GROUPS, layered.get(name, name),
                    'nSurfaceLayers')))
            cells = mesh_estimate.cells(
                surfaces=[mesh_estimate.Surface(
                    geometry[name][0], edges=edges[name].segments, **row)
                    for name, row in wanted.items() if name in geometry]
                + drawn,
                files=files + walls,
                regions=[] if asked is None else [mesh_estimate.Region(
                    item.mode, item.bands, item.triangles, item.across)
                    for item in asked.volumes],
                far=None if farfield is None else (
                    lambda points: snappy_farfield.signed_distances(
                        farfield.primitive, points) < 0), **shape)
            _COUNTED.clear()
            _COUNTED[key] = cells
        return _COUNTED[key]
    except Exception:                                       # noqa: BLE001
        # A value the writer refuses, said when the mesh is made.
        logger.info('the cells of the mesh could not be estimated',
                    exc_info=True)
        return None


def _drawn_surfaces(builder, block, layers) -> tuple[list, list]:
    """DP-8859. ``(surfaces, triangles of the boundaries)`` of the drawn
    shapes whose own surface refines the mesh."""
    from . import mesh_estimate
    ends = np.asarray(block, dtype=float).reshape(3, 2)
    surfaces, walls = [], []
    for _key, volume, name, (low, high), boundary in \
            builder.drawn_surface_levels():
        triangles = builder.drawn_shape_triangles(
            builder._drawn_shape(volume),
            float(np.linalg.norm(ends[:, 1] - ends[:, 0])))
        if triangles is None:
            continue
        # What lies outside the background grid cuts no cell.
        some = np.all((triangles.max(axis=1) >= ends[:, 0])
                      & (triangles.min(axis=1) <= ends[:, 1]), axis=1)
        if some.any():
            surfaces.append(mesh_estimate.Surface(
                triangles[some], minimum=low, maximum=max(low, high),
                layers=layers(_safe(name)) if boundary else 0))
        if boundary:
            walls.append(triangles)
    return surfaces, walls


def _faces_without_layers(db, case_path, names, aliases) -> set:
    """Which of the staged surfaces *names* are cut as face zones: faces
    inside the mesh and baffles. snappyHexMesh meshes on through them."""
    from foammesh.core.engine.surface_capabilities import prepared_mapping
    from foammesh.openfoam.case_builder import CaseBuilder
    prepared = prepared_mapping(case_path)
    if prepared is None:
        return set()
    try:
        cut = {_safe(name) for found in CaseBuilder(
            db, None).faces_without_layers(prepared) for name in found}
    except Exception:                                       # noqa: BLE001
        logger.info('the faces inside the mesh were not read', exc_info=True)
        return set()
    return {name for name in names
            if {name, _safe(aliases.get(name, name))} & cut}


def _files(staged, geometry, inside=()) -> tuple[dict, list]:
    """``({surface: file it is from}, [triangles of one file, ...])``, a file
    with every surface in *inside* left out."""
    source = {item.name: item.source or item.name for item in staged}
    files = {}
    for name, item in geometry.items():
        files.setdefault(source[name], {})[name] = item[0]
    return source, [np.concatenate(list(parts.values()))
                    for parts in files.values() if not set(parts) <= set(inside)]


def count_held(db, case_path, field, staged, aliases=None,
               store=None) -> None:
    """The cells Gmsh makes in the bodies, layers included (DP-7778).

    The tool counts the box round them. Counted once the proposals are
    applied (those of *store*, or the stored ones), and kept on *field* for
    its estimate; ``None`` with an outer
    domain, which is round the bodies, and for surfaces that close no body.
    """
    from foammesh.core.engine.registry import configured_engine_id
    from foammesh.core.mesh import farfield_spec
    from . import mesh_estimate
    try:
        if configured_engine_id(db) not in FIELD_ENGINES:
            return
        if farfield_spec.read(db).enabled:
            field.held = field.held_of = None
            return
        targets = (gmsh_mapping.GLOBAL_TARGET, gmsh_mapping.LAYER_COUNT,
                   gmsh_mapping.LAYER_ON)
        values, _missing = current_values(db, list(targets))
        store = (store_for(case_path) if store is None
                 else copy.deepcopy(store))     # `apply` notes what it wrote
        typed = stack_is_typed(db, store)
        values.update({
            target: value for target, value in store.apply(
                values, defaults=defaults_for(values, db),
                engine='gmsh')[0].items() if target in targets
            and not (typed and target == gmsh_mapping.LAYER_ON)})
        cap, layers = (float(values.get(t) or 0) for t in targets[:2])
        floor, factor = _smallest_and_factor(db, store, cap)
        grown = ()
        if _truthy(values.get(gmsh_mapping.LAYER_ON)):
            grown = gmsh_layer_scope(
                db, case_path, [item.name for item in staged],
                aliases or {})['layered']
        key = repr((cap, floor, factor, layers, sorted(grown), [
            (str(item.path), Path(item.path).stat().st_mtime_ns)
            for item in staged]))
        if field.held_of == key:
            return
        geometry = _surface_geometry(staged)
        field.held, field.held_of = mesh_estimate.cells_in_bodies(
            field, _files(staged, geometry)[1],
            [item[0] for name, item in geometry.items() if name in grown],
            int(layers), cap, floor, factor), key
    except Exception:                                       # noqa: BLE001
        field.held = field.held_of = None
        logger.info('the cells in the bodies could not be estimated',
                    exc_info=True)


def bodies_hold(case_path) -> tuple[float, float] | None:
    """DP-8875. The volume and the area of the closed bodies of the case, or
    ``None``. Read once for the prepared surfaces, and large ones not in the
    window's thread: the run reads them (DP-7973)."""
    import threading

    from . import mesh_estimate
    try:
        signature, size = prepared_surfaces(case_path)
        key = str(case_path), signature
        if not signature or key not in _HELD:
            if (size > LARGE_BYTES and threading.current_thread()
                    is threading.main_thread()):
                return None
            staged = stage_case(case_path)[0]
            _HELD.clear()
            _HELD[key] = mesh_estimate.bodies_hold(
                _files(staged, _surface_geometry(staged, 0))[1])
        return _HELD[key]
    except Exception:                                       # noqa: BLE001
        logger.info('the volume of the bodies could not be read',
                    exc_info=True)
        return None


#: ``{(case, signature of the surfaces): (volume, area) or None}``
_HELD: dict = {}


def store_for(case_path) -> ProposalStore:
    return ProposalStore.load(proposals_path(case_path))


def follow_group(case_path, collection: str, name, renamed) -> None:
    """The proposals for the group *name* of *collection* are those for the
    group *renamed* now: the field still sizes what it sized, and a lock
    holds. They stayed under the old name, and the levels the field had set
    were taken for typed ones."""
    path = proposals_path(case_path)
    if not path.is_file():
        return
    store = ProposalStore.load(path)
    old, new = _safe(name or ''), _safe(renamed or '')
    collections = {collection, *{
        snappy_mapping.VOLUMES: (snappy_mapping.VOLUME_BANDS,),
        snappy_mapping.SURFACES: (snappy_mapping.FEATURE_BANDS,)}.get(
            collection, ())}
    moved = [store.rename(target, f'{base}[{new}]{rest}')
             for target in list(store.entries)
             for base, key, rest in [_TARGET.match(target).groups()
                                     if _TARGET.match(target)
                                     else ('', '', '')]
             if base in collections and key == old != new]
    if moved:
        store.save()


# -- target resolution -------------------------------------------------------- #

@lru_cache(maxsize=1)
def _collection_paths():
    from foammesh.core.facade.fields import build_field_registry
    registry = build_field_registry()
    return registry, {k: v.storage_path
                      for k, v in registry.collections.items()}


def stored_under(target: str) -> str:
    """The storage path *target* is written under, its row not looked up; ''
    for one no control stores."""
    registry, collections = _collection_paths()
    if _RAMP.match(target):
        return 'castellation/refinementVolumes'
    match = _ROW.match(target)
    if match is not None:
        return collections.get(match.group('collection')) or ''
    descriptor = registry.get(target)
    return descriptor.storage_path if descriptor is not None else ''


def resolve_target(db, target: str):
    """``(storage path, None)`` for a stored control, else ``(None, reason)``."""
    registry, collections = _collection_paths()
    if target.startswith('option:'):
        return None, NOT_STORED
    ramp = _RAMP.match(target)
    if ramp is not None:
        group = _ramp_group(db, ramp.group('key'))
        if group is None:
            return None, NO_ROW
        name = _get(db, f'castellation/refinementVolumes/{group}/groupName')
        return RAMP_PREFIX + str(name), None
    match = _ROW.match(target)
    if match is None:
        descriptor = registry.get(target)
        if descriptor is None:
            return None, NOT_STORED
        return descriptor.storage_path, None
    base = collections.get(match.group('collection'))
    if base is None:
        return None, NOT_STORED
    wanted = match.group('key')
    try:
        keys = db.getKeys(base)
    except Exception:                                       # noqa: BLE001
        return None, NO_ROW
    element = match.group('element').replace('.', '/')
    for key in keys:
        for name_field in _NAME_FIELDS:
            name = _get(db, f'{base}/{key}/{name_field}')
            if name is not None and _safe(name) == wanted:
                return f'{base}/{key}/{element}', None
    # Plan 47 SZ12 (live, elbow): a surface already bound to a group of
    # another name (the import's `walls`) is sized through that group.
    group = _bound_group(db, match.group('collection'), wanted, keys)
    if group is None and match.group('collection') ==             snappy_mapping.LAYER_GROUPS:
        group = _pattern_layer_group(db, wanted, keys)
    if group is not None:
        return f'{base}/{group}/{element}', None
    return None, NO_ROW


def _pattern_layer_group(db, surface: str, keys):
    """The layer group whose patch pattern already names *surface*.

    Plan 47 SZ12 (live, elbow, round 3). The case's `Walls` group layers the
    patch `elbow` by the pattern `elbow`. Apply made a second group for the
    same patch with absolute sizes, and the dictionary was refused. The field sizes the group that is
    already there.
    """
    from foammesh.core.layer_patterns import PatternError, matching_patches
    names = {surface}
    _gid, row = _surface_row(_geometry_rows(db), surface)
    if row is not None:
        # DP-8304. A pattern names the patch, and that of `elbow_surface`,
        # the one surface of the body `elbow`, is `elbow`.
        names |= {_safe(row.value('name') or ''), *(
            body for body, surface_name in body_aliases(db).items()
            if surface_name == _safe(row.value('name') or '')
            and surface_name == f'{body}_surface')}
    for key in keys:
        if str(_get(db, f'addLayers/layers/{key}/patchSelector')) != 'pattern':
            continue
        pattern = str(_get(db, f'addLayers/layers/{key}/patchPattern') or '')
        try:
            if pattern and matching_patches(pattern, sorted(names)):
                return str(key)
        except PatternError:
            continue
    return None


def _bound_group(db, collection: str, surface: str, keys):
    """The group key *surface*'s geometry row is bound to, if it exists."""
    binding = _GROUP_BINDINGS.get(collection)
    if binding is None:
        return None
    present = {str(key) for key in keys}
    _gid, row = _surface_row(_geometry_rows(db), surface)
    if row is None:
        return None
    group = row.value(binding)
    if _unbound(group) or str(group) not in present:
        return None
    return str(group)


def merge_shared(db, writes: dict, current: dict) -> tuple[dict, dict]:
    """``(writes, merged)`` with one value per stored path.

    Plan 47 SZ12. Two surfaces bound to one group resolve to the same row;
    written one after the other, the last surface won, and the next Apply
    found the first surface's control "typed". The paths are grouped, the
    value `regroup` would give is kept for every target sharing the path (``merged``:
    target -> the value that path now holds), and a path that already holds
    it is not rewritten.
    """
    by_path: dict = {}
    for target in sorted(writes):
        path, _reason = resolve_target(db, target)
        by_path.setdefault(path or target, []).append(target)
    out, merged = {}, {}
    for path, targets in by_path.items():
        values = [writes[t] for t in targets]
        value = values[0]
        if len(targets) > 1:
            match = _ROW.match(targets[0])
            element = match.group('element') if match else ''
            if all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in values):
                value = _COMBINE.get(element, max)(values)
        for target in targets:
            merged[target] = value
        held = current.get(targets[0])
        if held is not None and _same_value(held, value):
            continue
        out[targets[0]] = value
    return out, merged


def levels_in_order(db, writes: dict) -> dict:
    """*writes* with no surface minimum level above its maximum.

    One of the two may be a person's and stay as it is: the other then goes
    no further than that one.
    """
    out = dict(writes)
    lowest, highest = _LEVELS[:2]
    for target, value in writes.items():
        match = _ROW.match(target)
        if match is None or match.group('element') not in (lowest, highest):
            continue
        low = match.group('element') == lowest
        path, _reason = resolve_target(db, target)
        if path is None:
            continue
        own, other = [(lowest, highest), (highest, lowest)][not low]
        # One group may hold several surfaces: its other level is written
        # under the name of any of them.
        beside = path[:-len(own.replace('.', '/'))] + other.replace('.', '/')
        limit = next((given for name, given in writes.items()
                      if resolve_target(db, name)[0] == beside),
                     _get(db, beside))
        try:
            out[target] = (min if low else max)(int(value), int(limit))
        except (TypeError, ValueError):
            continue
    return out


def refused_notes(failed: dict) -> list[str]:
    """One line for each proposal its control did not take, by name. One of
    a group that is not there has no control, and is no news."""
    out = []
    for target, reason in failed.items():
        if reason in (NOT_STORED, NO_ROW):
            continue
        ramp, row = _RAMP.match(target), _ROW.match(target)
        control = 'distance bands' if ramp else ' '.join(split_words(
            target.rpartition('.')[2])).lower()
        group = (ramp or row).group('key') + ', ' if ramp or row else ''
        out.append(f'Not set: {group}{control} ({str(reason).rstrip(".")}).')
    return out


def _same_value(left, right) -> bool:
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return str(left) == str(right)


def current_values(db, targets) -> tuple[dict, dict]:
    """``(values, unresolved)``: what each stored control holds now."""
    values, unresolved = {}, {}
    for target in targets:
        path, reason = resolve_target(db, target)
        if path is None:
            unresolved[target] = reason
            continue
        if path.startswith(RAMP_PREFIX):
            from foammesh.db import volume_bands
            values[target] = [[d, level] for d, level in
                              volume_bands.group_rows(
                                  db, path[len(RAMP_PREFIX):])]
            continue
        values[target] = _get(db, path)
    return values, unresolved


def write_values(data, db, writes: dict) -> tuple[list[str], dict]:
    """Set each write in the checked-out *data*; returns ``(set, failed)``."""
    done, failed = [], {}
    for target, value in writes.items():
        path, reason = resolve_target(db, target)
        if path is None:
            failed[target] = reason
            continue
        if path.startswith(RAMP_PREFIX):
            from foammesh.db import volume_bands
            group = path[len(RAMP_PREFIX):]
            try:
                volume_bands.write_group_rows(
                    data, (group,), group,
                    [(float(d), int(level)) for d, level in value or ()])
            except Exception as error:                      # noqa: BLE001
                failed[target] = str(error)
                continue
            done.append(target)
            continue
        held = _get(data, path)
        if isinstance(held, str) and not isinstance(value, str):
            # Numeric controls are stored as text; keep the stored form.
            value = (str(int(value)) if isinstance(value, (int, float))
                     and float(value).is_integer() else str(value))
        try:
            data.setValue(path, value)
        except Exception as error:                          # noqa: BLE001
            failed[target] = str(error)
            continue
        done.append(target)
    return done, failed


def default_of(target: str):
    """The schema default of a stored control (what an untouched one holds)."""
    registry, collections = _collection_paths()
    if _RAMP.match(target):
        return None
    match = _ROW.match(target)
    if match is None:
        descriptor = registry.get(target)
        return None if descriptor is None else descriptor.default
    collection = registry.collections.get(match.group('collection'))
    if collection is None:
        return None
    node = collection.element_schema
    for part in match.group('element').split('.'):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    default = getattr(node, 'default', None)
    return default() if callable(default) else default


def defaults_for(targets, db=None) -> dict:
    defaults = {target: default_of(target) for target in targets}
    if db is not None:
        from .proposals import AnyOf
        for target, value in app_defaults(db, targets).items():
            defaults[target] = AnyOf((defaults.get(target), value))
    return defaults


#: The layer count the snappy Layers page gives its default *Walls* group
#: (``SnappyLayersPage.DEFAULT_SURFACE_LAYERS``; a test keeps the two equal).
APP_LAYER_COUNT = 3
#: The name both default groups carry (Plan 40 UXA2 ``walls``, the Layers
#: page's ``Walls``).
_APP_GROUP = 'walls'


def app_defaults(db, targets) -> dict:
    """What the app's own default groups were made holding, per target.

    Plan 47 SZ12 (live, elbow and jacketed pipe, round 4). A new snappy case
    gets a *walls* refinement group at the levels its Mesh size choice
    derives and a *Walls* layer group of three layers. Nobody typed those,
    yet they are not schema defaults, so every Apply skipped them as typed
    and the field never set a wall level or a layer count. A control still
    holding the value the app made it with is untouched, like one at its
    schema default.
    """
    from .derive import derive_sizes
    _registry, collections = _collection_paths()
    levels = None
    found = {}
    for target in targets:
        match = _ROW.match(target)
        if match is None:
            continue
        collection = match.group('collection')
        if collection not in _GROUP_BINDINGS:
            continue
        path, _reason = resolve_target(db, target)
        base = collections.get(collection)
        if path is None or base is None or not path.startswith(base + '/'):
            continue
        key = path[len(base) + 1:].split('/', 1)[0]
        name = _safe(_get(db, f'{base}/{key}/groupName') or '')
        if name.lower() != _APP_GROUP:
            continue
        element = match.group('element')
        if collection == snappy_mapping.LAYER_GROUPS:
            if element == 'nSurfaceLayers':
                found[target] = APP_LAYER_COUNT
            continue
        if levels is None:
            preset = _get(db, 'mesh/sizePreset')
            proposal = derive_sizes(getattr(preset, 'value', preset),
                                    diagonal=1.0)
            levels = {} if proposal is None else {
                'surfaceRefinement.minimumLevel': proposal.surface_min_level,
                'surfaceRefinement.maximumLevel': proposal.surface_max_level,
                'featureEdgeRefinementLevel': proposal.feature_level}
        if element in levels:
            found[target] = levels[element]
    return found
