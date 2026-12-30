"""What a ``.foammesh`` records about how its mesh was made and checked.

``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R13 and R16. The packer
(:mod:`foammesh_export`) writes the mesh and its manifest; this module
gathers the records that go beside them, each read from what the case
already holds:

* the checkMesh summary of the **exported** mesh: the case's stored report
  when the exported mesh is the mesh it checked (same fingerprint), and a
  fresh run otherwise (Q-M10). The decision is made here; the run itself is
  the export service's (it owns the OpenFOAM runtime);
* boundary-layer coverage per wall patch, from the meshing run's record
  (``foammesh/quality/layer-coverage.json``);
* the case id, the run's settings fingerprint and the sizing summary, for
  ``provenance.json``;
* the source unit and scale of each geometry.

Nothing here imports Qt, PyFoam or Gmsh, and nothing here raises into an
export: a record that cannot be read is written as not recorded, with why.
"""
from __future__ import annotations

import json
from pathlib import Path

#: The keys of a checkMesh result the manifest carries.
CHECK_MESH_FIGURES = (
    'cells', 'faces', 'points', 'max_non_ortho', 'avg_non_ortho',
    'max_skewness', 'max_aspect_ratio', 'min_determinant', 'min_face_weight',
    'min_volume_ratio', 'min_cell_volume', 'failed_checks', 'mesh_ok',
    'runnable', 'severity')

#: Where the case keeps the layers the meshing run grew.
LAYER_COVERAGE_PATH = ('foammesh', 'quality', 'layer-coverage.json')

#: Metres per unit of the unit words the geometry manifest uses.
UNIT_METRES = {'m': 1.0, 'mm': 1e-3, 'cm': 1e-2, 'um': 1e-6, 'µm': 1e-6,
               'in': 0.0254, 'inch': 0.0254, 'ft': 0.3048, 'km': 1e3}

REUSED = 'reused'
MEASURED = 'measured'
NOT_RUN = 'notRun'


def _read_json(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# checkMesh
# --------------------------------------------------------------------------- #

def exported_fingerprints(case_root) -> dict[str, str]:
    """``{region: polyMesh fingerprint}`` of the exported case at *case_root*.

    A region whose mesh cannot be fingerprinted is left out, so it can never
    match a stored report.
    """
    from foammesh.core.case.model import fingerprint_poly_mesh
    from foammesh.core.import_export.handoff import mesh_regions

    found = {}
    for name, poly_mesh, _kind in mesh_regions(Path(case_root)):
        try:
            found[name] = fingerprint_poly_mesh(poly_mesh).digest
        except (OSError, ValueError):
            continue
    return found


def _figures(result: dict) -> dict:
    return {key: result.get(key) for key in CHECK_MESH_FIGURES}


def check_summary(results: dict, *, source: str,
                  fingerprints: dict | None = None,
                  checked_at: str = '', reason: str = '') -> dict:
    """The ``quality/checkMesh.json`` record and the manifest's summary.

    *results* is ``{region: CheckMeshResult.to_dict()}``. *source* is
    :data:`REUSED` (the case's own report, whose mesh is the exported one),
    :data:`MEASURED` (run on the exported mesh by this export) or
    :data:`NOT_RUN` (with *reason*).

    The mesh-wide figures are the worst over the regions: the largest
    non-orthogonality, skewness and aspect ratio, the sum of failed checks,
    and ``meshOk`` only when every region is.

    DP-6678. ``meshOk`` and ``failedChecks`` are about the checks plain
    ``checkMesh`` runs, which is what OpenFOAM itself calls ``Mesh OK``. The
    check is run with the project's options, by default ``-allTopology
    -allGeometry``, whose extra checks (concave cells and the like) fail on
    every cut-cell mesh that runs: MEASURED on the eight snappy samples,
    each ``Failed 1 mesh checks`` on concave cells alone while plain
    ``checkMesh`` of the same mesh read ``Mesh OK``. A failure only an extra
    check raises is listed in ``extraChecksFailed`` by name, option, region
    and the line checkMesh printed, and counts in neither figure.
    """
    from foammesh.core.quality.checkmesh_parser import plain_checks
    from foammesh.core.quality.level import level_of_result, rank

    regions, extra, details, stopped = {}, [], [], []
    worst_level = {'level': 'unchecked', 'levelLine': ''}
    for name, result in (results or {}).items():
        result = result or {}
        figures = _figures(result)
        plain = plain_checks(result.get('failed_checks'),
                             result.get('mesh_ok'),
                             result.get('failed_check_details'))
        figures['mesh_ok'] = plain['mesh_ok']
        figures['failed_checks'] = plain['failed_checks']
        figures['extra_checks_failed'] = [item['check']
                                          for item in plain['extra']]
        # DP-7375. How good the mesh is, beside the figures. It never decides
        # ``validation.status``, which is about the hand-off itself.
        said = level_of_result(result)
        figures['level'] = said['level']
        if rank(said['level']) > rank(worst_level['level']):
            worst_level = said
        if result.get('stopped'):                               # DP-8911
            stopped.append(said['levelLine'])
        regions[name] = figures
        details.extend(plain['details'])
        extra.extend({**item, 'region': name} for item in plain['extra'])

    def worst(key, pick=max):
        values = [item[key] for item in regions.values()
                  if isinstance(item.get(key), (int, float))
                  and not isinstance(item.get(key), bool)]
        return pick(values) if values else None

    failed = [item.get('failed_checks') for item in regions.values()]
    ok = [item.get('mesh_ok') for item in regions.values()]
    return {
        'source': source,
        'reason': reason,
        'checkedAt': checked_at,
        'fingerprints': dict(fingerprints or {}),
        'maxNonOrthogonality': worst('max_non_ortho'),
        'maxSkewness': worst('max_skewness'),
        'maxAspectRatio': worst('max_aspect_ratio'),
        'minCellVolume': worst('min_cell_volume', min),
        'failedChecks': (sum(value for value in failed
                             if isinstance(value, int))
                         if any(isinstance(value, int) for value in failed)
                         else None),
        'failedCheckDetails': list(dict.fromkeys(details)),
        'extraChecksFailed': extra,
        'meshOk': (all(value is True for value in ok)
                   if ok and all(value is not None for value in ok)
                   else None),
        'level': worst_level['level'],
        'levelLine': worst_level['levelLine'] or (stopped or [''])[0],
        'stopped': list(dict.fromkeys(stopped)),
        'regions': regions,
    }


def case_level(summary: dict, source_case) -> dict:
    """*summary* of a reused report, with the level the case itself shows.

    The window also reads the layers, the Gmsh element limits and an Accept
    decision; one mesh gets one word (DP-137).
    """
    from foammesh.core.quality.verdict import stored_case_verdict

    said = stored_case_verdict(source_case)
    if said.get('level') in (None, 'unchecked') or said.get('stale'):
        return summary
    return {**summary, 'level': said['level'], 'levelLine': said['levelLine']}


def stored_extra_check_warnings(source_case) -> list[str]:
    """The extra-check failures of the case's stored checkMesh report.

    DP-6678. The folder export writes the version 1 sidecar and runs no
    checkMesh of its own, so the sidecar has no ``meshOk``. What the Quality
    step's check found is still worth a line there: a failure only an extra
    check raised (``-allGeometry``, ``-allTopology``: concave cells and the
    like), one sentence each, for the sidecar's validation warnings. Nothing
    when the case has no stored report, or the report is about an earlier
    mesh than the case holds.
    """
    from foammesh.core.quality.checkmesh_parser import plain_checks
    from foammesh.core.quality.checkmesh_service import MeshCheckService

    if source_case is None:
        return []
    try:
        report = MeshCheckService.load_report(source_case)
    except (OSError, ValueError):
        return []
    if report is None or report.stale:
        return []
    result = report.result.to_dict()
    plain = plain_checks(result.get('failed_checks'), result.get('mesh_ok'),
                         result.get('failed_check_details'))
    return [
        "The Quality step's checkMesh failed an extra check: "
        f'{item["check"]} ({item["option"]}): '
        f'{str(item["detail"]).strip().rstrip(".")}. '
        'Plain checkMesh does not run this check.'
        for item in plain['extra']] + [
        # DP-7561. The mesh is not the one asked for: that travels with it.
        f'The Quality step found: {finding}.'
        for finding in (result.get('asked_for') or {}).get('findings') or ()] + (
        # DP-8911. The check did not end well.
        [f"The Quality step's checkMesh: {result['level_line']}"]
        if result.get('stopped') else [])


#: DP-7225. The slot of the check an export ran on a mesh it kept unchanged
#: in shape, beside the Quality step's own (``checkmesh_service.report_path``).
EXPORT_CHECK = 'foammesh-export'


def reusable_check(source_case, exported: dict[str, str], *,
                   kept_from: str = ''):
    """The case's stored checkMesh report, when it checked the exported mesh.

    Q-M10: the summary must describe the exported mesh. The stored report
    is reused only for a one-region export whose polyMesh fingerprint equals
    the one the report was made against and the case's own mesh still has
    (the report is not stale). Returns ``(summary or None, why not)``.

    DP-7225. *kept_from* is the fingerprint of the case mesh a one-region
    export copied and changed only in form (``_WrittenCase.kept_from``):
    rewritten as text, its cell zones written, its empty patches dropped.
    checkMesh measures the same figures on both, so a report made against
    that mesh is reused too: the Quality step's, else the one an earlier
    export of the same mesh ran (:func:`keep_export_check`). MEASURED on a
    1.6 million cell snappy case: the export's own checkMesh took 33 s, and
    the Quality step had checked that very mesh seconds after it was made.
    """
    from foammesh.core.quality.checkmesh_service import MeshCheckService

    if source_case is None:
        return None, 'the case has no stored checkMesh report'
    if len(exported) != 1:
        return None, ('the export splits the mesh into regions, which the '
                      'stored report did not check one by one')
    (name, digest), = exported.items()
    why = 'the case has no stored checkMesh report'
    for check in ((None, EXPORT_CHECK) if kept_from else (None,)):
        try:
            report = (MeshCheckService.load_report(source_case)
                      if check is None else
                      MeshCheckService.load_report(source_case, check))
        except (OSError, ValueError) as error:
            why = f'the stored checkMesh report could not be read: {error}'
            continue
        if report is None:
            continue
        if report.stale:
            why = ('the stored checkMesh report is about an earlier mesh '
                   'than the case holds')
            continue
        if digest and digest == report.mesh_fingerprint:
            pass
        elif kept_from and kept_from == report.mesh_fingerprint:
            pass
        else:
            why = ('the exported mesh is not byte for byte the mesh the '
                   'stored report checked')
            continue
        if report.result.stopped and report.result.incomplete:
            why = 'the stored checkMesh did not finish'         # DP-8911
            continue
        summary = check_summary({name: report.result.to_dict()},
                                source=REUSED, fingerprints=exported,
                                checked_at=report.checked_at)
        return case_level(summary, source_case), ''
    return None, why


def keep_export_check(source_case, result, *, kept_from: str, command=(),
                      log_path=None) -> None:
    """DP-7225. Keep the checkMesh *result* an export measured on a mesh it
    kept unchanged in shape, against the case mesh it came from, so the
    next export of that mesh reuses it. Never stops an export."""
    import logging
    from foammesh.core.quality.checkmesh_service import MeshCheckService

    try:
        target, report = MeshCheckService.persist_result(
            source_case, result, command=tuple(command or ()),
            log_path=Path(log_path) if log_path else Path(source_case),
            check=EXPORT_CHECK)
        if report.mesh_fingerprint != kept_from:
            # The case's mesh moved while the export ran: not about it.
            Path(target).unlink(missing_ok=True)
    except Exception:                                    # noqa: BLE001
        logging.getLogger(__name__).debug(
            'the export check was not kept', exc_info=True)


# --------------------------------------------------------------------------- #
# Boundary layers
# --------------------------------------------------------------------------- #

def first_layer_thickness(total, layers, expansion) -> float | None:
    """The first layer of *layers* layers growing by *expansion* to *total*.

    ``total = t1 (r^n - 1) / (r - 1)``, or ``n t1`` when ``r`` is 1. ``None``
    when any input is missing or not positive.
    """
    try:
        total, layers, expansion = float(total), float(layers), \
            float(expansion)
    except (TypeError, ValueError):
        return None
    if total <= 0.0 or layers <= 0.0 or expansion <= 0.0:
        return None
    if abs(expansion - 1.0) < 1e-12:
        return total / layers
    return total * (expansion - 1.0) / (expansion ** layers - 1.0)


#: DP-6669. Where a Gmsh run's layer settings come from.
GMSH_FIRST_LAYER_SOURCE = (
    "the Gmsh run's layer settings (job.json intent.layers)")


def gmsh_first_layers(source_case) -> dict | None:
    """``{patch: wall cell height}`` of the layer the kept Gmsh run grew.

    DP-6669. A Gmsh run grows its layer from a first height and a ratio, not
    from a total and an expansion as snappy reports it, so its first layer
    is the one the run was given: the job's ``intent.layers`` after the
    sizing derived it (``derive_boundary_layers``), the very number the
    runner extruded. Each layer is split into ``elementsPerLayer`` equal
    elements, so the cell on the wall is the first height over that count.
    A patch with a stack of its own has the stack's; ``'*'`` is every other
    patch. ``None`` when the kept run is not a Gmsh run, its job cannot be
    read, or it grew no layer.
    """
    if source_case is None:
        return None
    root, document = _kept_run(source_case)
    if root is None or str(document.get('engine_id') or 'gmsh') != 'gmsh':
        return None
    job = _read_json(root / 'job.json')
    layers = ((job or {}).get('intent') or {}).get('layers')         if isinstance(job, dict) else None
    if not isinstance(layers, dict) or not layers.get('enabled'):
        return None

    def wall_cell(first, elements):
        first, elements = _number(first), _number(elements)
        if first is None or first <= 0.0:
            return None
        if elements is None or elements < 1.0:
            elements = 1.0
        return first / elements

    elements = layers.get('elementsPerLayer', 1)
    firsts = {'*': wall_cell(layers.get('firstHeight'), elements)}
    for stack in layers.get('stacks') or ():
        if isinstance(stack, dict) and stack.get('patch'):
            firsts[str(stack['patch'])] = wall_cell(
                stack.get('firstHeight'),
                stack.get('elementsPerLayer', elements))
    return firsts


def layer_records(source_case, patches, *, expansion=None) -> tuple:
    """``({region: {patch: layers}}, the quality/layers.json document)``.

    The meshing run's coverage (``foammesh/quality/layer-coverage.json``)
    names patches as the mesher did. Each manifest patch of a wall type with
    the same name gets ``{requested, achieved, firstLayerThickness,
    coverage}``; *coverage* is the share of the requested layers achieved
    (0 to 1), the measure the Quality page grades by. *expansion* is the
    layer expansion ratio, used to derive the first layer from the achieved
    total thickness. DP-6669: with no ratio (a Gmsh run), the first layer
    is the one the Gmsh run was given (:func:`gmsh_first_layers`), on a
    patch that grew one; otherwise it is unrecorded.

    ``({}, None)`` when the case holds no record (a mesh with no layers).
    """
    if source_case is None:
        return {}, None
    document = _read_json(Path(source_case).joinpath(*LAYER_COVERAGE_PATH))
    if not isinstance(document, dict) or not document.get('patches'):
        return {}, None
    rows = {str(row.get('patch')): row for row in document['patches']
            if isinstance(row, dict) and row.get('patch')}
    gmsh = gmsh_first_layers(source_case) if expansion is None else None
    by_region: dict[str, dict] = {}
    matched = []
    for patch in patches or ():
        if patch.get('type') not in ('wall', 'mappedWall'):
            continue
        row = rows.get(patch['name']) or rows.get(
            str(patch.get('basedOn') or ''))
        if row is None:
            continue
        requested = row.get('requested_layers')
        achieved = row.get('layers')
        coverage = None
        try:
            if requested:
                coverage = max(0.0, min(1.0, float(achieved or 0.0)
                                        / float(requested)))
        except (TypeError, ValueError, ZeroDivisionError):
            coverage = None
        if coverage is None and row.get('coverage_pct') is not None:
            try:
                coverage = max(0.0, min(1.0,
                                        float(row['coverage_pct']) / 100.0))
            except (TypeError, ValueError):
                coverage = None
        thickness = row.get('thickness')
        first = first_layer_thickness(thickness, achieved, expansion)
        if first is None and gmsh and _number(achieved)                 and _number(achieved) > 0.0:
            first = gmsh.get(str(row.get('patch')), gmsh.get('*'))
            scaled = document.get('scaled', 1.0)               # DP-9537
            first = first * scaled if first and scaled else None
        by_region.setdefault(patch['region'], {})[patch['name']] = {
            'requested': (int(requested) if isinstance(requested, (int, float))
                          and not isinstance(requested, bool) else None),
            'achieved': (float(achieved) if isinstance(achieved, (int, float))
                         else None),
            'firstLayerThickness': first,
            'coverage': coverage}
        matched.append(patch['name'])
    record = {
        'source': 'the meshing run (foammesh/quality/layer-coverage.json)',
        'expansionRatio': expansion,
        'firstLayerFrom': (GMSH_FIRST_LAYER_SOURCE if gmsh else
                           'the achieved thickness and the expansion ratio'
                           if expansion is not None else None),
        'patches': [dict(row) for row in document['patches']
                    if isinstance(row, dict)],
        'matched': matched,
        'unmatched': sorted(set(rows) - set(matched)
                            - {str(p.get('basedOn') or '') for p in
                               patches or () if p.get('name') in matched}),
        'warnings': list(document.get('warnings') or ()),
        'notes': list(document.get('notes') or ()),
    }
    return by_region, record


# --------------------------------------------------------------------------- #
# Provenance
# --------------------------------------------------------------------------- #

def case_id(source_case) -> str | None:
    """The case's own id (``foammesh/project.json`` ``case_id``).

    DP-7393. A case made without the window has no ``project.json``. Its id
    is the one its last hand-off was written with, which travels in the
    project file, and before the first hand-off the id its session keeps.
    With none, SU2Flow refused the hand-off as damaged.
    """
    if source_case is None:
        return None
    case = Path(source_case)
    for path, key in (('foammesh/project.json', 'case_id'),
                      ('foammesh/handoff/provenance.json', 'caseId'),
                      ('foammesh/handoff_previous/provenance.json', 'caseId'),
                      ('foammesh/facade.session.json', 'case_id'),
                      ('facade.session.json', 'case_id')):
        document = _read_json(case / path)
        value = document.get(key) if isinstance(document, dict) else None
        if value:
            return str(value)
    return None


def _kept_run(source_case) -> tuple[Path | None, dict]:
    try:
        from foammesh.core.gmsh.manifest import (
            EXPORTABLE, run_disposition, run_documents)
    except Exception:  # noqa: BLE001
        return None, {}
    try:
        for root, document in run_documents(source_case):
            if run_disposition(document) in EXPORTABLE:
                return root, document
    except OSError:
        pass
    return None, {}


def run_record(source_case) -> dict:
    """Engine, run id and settings fingerprint of the kept run.

    The settings fingerprint is the SHA-256 of the job the run was given
    (``job_sha256`` in its manifest): every setting the mesher read is in
    that job, so equal fingerprints mean equal settings.
    """
    if source_case is None:
        return {}
    root, document = _kept_run(source_case)
    if root is None:
        return _snappy_run(source_case)
    return {'engine': str(document.get('engine_id') or 'gmsh'),
            'runId': str(document.get('run_id') or root.name),
            'settingsFingerprint': (str(document.get('job_sha256') or '')
                                    or None)}


#: What the snappy route keeps of the dictionaries its last stage ran with.
SNAPPY_LAST_RUN = Path('foammesh') / 'dictionaries' / 'last-run.json'


def _snappy_run(source_case) -> dict:
    """The snappy route keeps no run folder: its stages run from the case's
    own dictionaries, and ``last-run.json`` records the SHA-256 of the
    configuration they were written from (``configuration_sha256``). Equal
    fingerprints mean the mesher read equal settings."""
    document = _read_json(Path(source_case) / SNAPPY_LAST_RUN)
    digest = str((document or {}).get('configuration_sha256') or '')
    if not digest:
        return {}
    return {'engine': 'snappy', 'runId': None,
            'settingsFingerprint': digest}


def engine_of(db, source_case) -> str:
    """The engine that made the mesh: the kept run's, else the configured
    one. Read on the thread that owns *db*."""
    engine = (run_record(source_case) or {}).get('engine') if source_case         else None
    if engine:
        return str(engine)
    if db is None:
        return ''
    try:
        from foammesh.core.engine.registry import configured_engine_id
        return str(configured_engine_id(db) or '')
    except Exception:  # noqa: BLE001 - an unreadable project names none
        return ''


def _number(value):
    try:
        value = float(getattr(value, 'value', value))
    except (TypeError, ValueError):
        return None
    return value


def _value(db, path):
    try:
        return db.getValue(path)
    except Exception:  # noqa: BLE001 - an absent leaf is not recorded
        return None


def sizing_summary(db, source_case, engine: str) -> dict:
    """Base size, feature angle and whether a size field drove the mesh.

    Read on the thread that owns *db*. On Gmsh the run's own job is read
    (the sizes it was given); on snappy the base grid of the project.
    """
    summary = {'engine': engine or None, 'baseSize': None,
               'minimumSize': None, 'baseSizeSource': None,
               'featureAngleDegrees': _number(_value(db, 'mesh/featureAngle'))
               if db is not None else None,
               'sizeField': None}
    root, _document = _kept_run(source_case) if source_case else (None, {})
    if engine == 'gmsh':
        job = _read_json(root / 'job.json') if root is not None else None
        intent = (job or {}).get('intent') or {}
        sizing = intent.get('sizing') or {}
        summary['baseSize'] = _number(sizing.get('targetSize'))
        summary['minimumSize'] = _number(sizing.get('minimumSize'))
        summary['baseSizeSource'] = ((sizing.get('sources') or {})
                                     .get('targetSize'))
        fields = (intent.get('sizeFields') or {}).get('fields') or ()
        background = _value(db, 'sizeField/useAsBackground') \
            if db is not None else None
        summary['sizeField'] = bool(fields) or bool(background)
    elif engine == 'snappy' and db is not None:
        target = _number(_value(db, 'baseGrid/targetCellSize'))
        mode = _value(db, 'baseGrid/sizingMode')
        mode = str(getattr(mode, 'value', mode) or '')
        # DP-8303. The cell the base grid really has: a size typed before the
        # grid was divided by counts is not in use, and Auto has one too.
        from foammesh.core.sizing.foamcad_fill import base_cell
        try:
            cell = base_cell(db, source_case) if source_case else None
        except Exception:                                   # noqa: BLE001
            cell = None
        typed = target if mode == 'target_size' else None
        summary['baseSize'] = typed or _number(cell)
        summary['baseSizeSource'] = 'typed' if typed else mode or None
        summary['resolveFeatureAngleDegrees'] = _number(
            _value(db, 'castellation/resolveFeatureAngle'))
        summary['sizeField'] = (Path(source_case) / 'foammesh' / 'sizing'
                                / 'proposals.json').is_file() \
            if source_case else None
    return summary


def layer_expansion(db, engine: str):
    """The layer expansion ratio the project asked for, or ``None``."""
    if db is None or engine != 'snappy':
        return None
    mode = _value(db, 'addLayers/firstLayerMode')
    if str(getattr(mode, 'value', mode) or 'relative') != 'relative':
        return _number(_value(db, 'addLayers/firstLayerExpansionRatio'))
    # Each layer group carries its own ratio; one ratio for the mesh only
    # when every group agrees.
    try:
        groups = db.getElements('addLayers/layers') or {}
        ratios = {_number(group.value('expansionRatio'))
                  for group in groups.values()}
    except Exception:  # noqa: BLE001
        return None
    ratios.discard(None)
    return ratios.pop() if len(ratios) == 1 else None


def source_geometry(source_case) -> list[dict]:
    """``[{name, file, format, sourceUnit, scaleToMetres}]`` per geometry.

    From the case's geometry manifest. Only a file's name, never a path on
    this machine.
    """
    import re

    if source_case is None:
        return []
    document = _read_json(Path(source_case) / 'foammesh' / 'geometry'
                          / 'manifest.json')
    rows = []
    for entry in (document or {}).get('geometries') or ():
        if not isinstance(entry, dict):
            continue
        unit = str(entry.get('source_unit') or entry.get('declared_unit')
                   or entry.get('unit') or '').strip() or None
        scale = UNIT_METRES.get(unit.lower()) if unit else None
        rows.append({
            'name': str(entry.get('name') or ''),
            'file': re.split(r'[\\/]', str(entry.get('source') or ''))[-1]
            or None,
            'format': str(entry.get('format') or '') or None,
            'sourceUnit': unit,
            'scaleToMetres': scale})
    return rows


def _content_sha256(path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def su2_check(source_case, su2_path) -> dict:
    """The check record of an exported SU2 file.

    checkMesh reads OpenFOAM meshes. The SU2 mesh's own check is the SU2
    readiness check (``quality.su2_readiness``); its stored verdict is
    reused when it is current and it read a file with the same content as
    the exported one. Otherwise the record says the check was not run, and
    why: the export is not stopped for it (R14).
    """
    from foammesh.core.quality.checkmesh_service import (
        SU2_READINESS_CHECK, MeshCheckService)

    try:
        report = MeshCheckService.load_report(source_case,
                                              SU2_READINESS_CHECK)
    except (OSError, ValueError) as error:
        return check_summary({}, source=NOT_RUN, reason=(
            f'the stored SU2 readiness verdict could not be read: {error}'))
    if report is None:
        return check_summary({}, source=NOT_RUN, reason=(
            'the SU2 readiness check has not been run on this mesh'))
    if report.stale or not report.mesh_source:
        return check_summary({}, source=NOT_RUN, reason=(
            'the stored SU2 readiness verdict is about an earlier mesh'))
    try:
        same = _content_sha256(report.mesh_source) == _content_sha256(su2_path)
    except OSError:
        same = False
    if not same:
        return check_summary({}, source=NOT_RUN, reason=(
            'the exported SU2 file is not the file the stored SU2 readiness '
            'verdict read'))
    summary = check_summary({'region0': report.result.to_dict()},
                            source=REUSED, checked_at=report.checked_at)
    summary['check'] = SU2_READINESS_CHECK
    return case_level(summary, source_case)
