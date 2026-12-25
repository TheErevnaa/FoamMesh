#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""DP-8492. The interface snappyHexMesh cut between two bodies of one file.

For snappyHexMesh the touching walls of two bodies are cut out of their file
and become one surface, also when both are in the same file. Gmsh cannot
mesh such a file, and joins the bodies of the whole one by itself. So on
Gmsh the preparation says what the run would refuse, and choosing External
boundary for the surface takes the pair back: the file as it was before the
cut is current again and the surface goes. The revisions stay, and nothing
is touched while the surface keeps its role, so going back to snappyHexMesh
finds the pair as it was.
"""
from __future__ import annotations

import dataclasses
import functools

from foammesh.core.engine.interface_intent import meshes_the_solids
from foammesh.core.facade.errors import PreconditionFailedError
from foammesh.core.geometry.store import is_cad_entry
from foammesh.db import surface_intent as model

#: The finding of an interface cut out between bodies of one file.
IN_ONE_FILE = 'interface_in_one_file'

#: What the form, the preparation and the run all say of such a file.
JOINED_BY_GMSH = 'they are in one file, whose bodies Gmsh joins by itself'

EDIT = 'geometry.surface_intent.edit'
STEP = 'geometry.surface_intent.take_back'


def _value(item) -> str:
    return str(getattr(item, 'value', item) or '')


def _rows(document) -> dict:
    return {str(key): row for key, row in (
        (document or {}).get('geometry') or {}).items()
        if isinstance(row, dict)}


def _volumes_by_file(rows: dict) -> dict[str, list[str]]:
    files: dict[str, list[str]] = {}
    for key, row in rows.items():
        if _value(row.get('gType')) == 'volume' and row.get('geometryId'):
            files.setdefault(str(row['geometryId']), []).append(key)
    return files


def cut_in_one_file(document, entries) -> dict[str, dict]:
    """``{geometry id of the interface: {'name', 'file', 'bodies'}}`` of the
    cut interfaces with a side in a surface file that holds several bodies.
    """
    marked = [entry for entry in entries if entry.get('interface_of')]
    if not marked:
        return {}
    rows = _rows(document)
    files = _volumes_by_file(rows)
    known = {str(entry['geometry_id']): entry for entry in entries}
    found = {}
    for entry in marked:
        between = [str(item) for item in
                   entry['interface_of'].get('between') or ()]
        shared = [item for item in between if len(files.get(item, ())) > 1
                  and item in known and not is_cad_entry(known[item])]
        if not shared:
            continue
        identity = str(entry['geometry_id'])
        surfaces = [key for key, row in rows.items()
                    if str(row.get('geometryId') or '') == identity]
        volumes = _sides(document, surfaces) or files[shared[0]]
        found[identity] = {
            'name': str((rows.get(surfaces[0]) if surfaces else entry)
                        .get('name') or entry['interface_of'].get('name')),
            'file': str(known[shared[0]].get('name') or shared[0]),
            'bodies': [str(rows[key].get('name')) for key in volumes
                       if key in rows]}
    return found


def _relations(document, surfaces) -> list[tuple[str, dict]]:
    wanted = set(map(str, surfaces))
    return [(str(key), relation) for key, relation in (
        (document or {}).get('surfaceRelations') or {}).items()
        if isinstance(relation, dict)
        and {str(relation.get('ownerSurface') or ''),
             str(relation.get('neighbourSurface') or '')} & wanted]


def _sides(document, surfaces) -> list[str]:
    """The volumes on the two sides of these surfaces, by their relation."""
    volumes = []
    for _key, relation in _relations(document, surfaces):
        for side in ('ownerRegion', 'neighbourRegion'):
            volume = model.region_key(str(relation.get(side) or ''))
            if volume is not None and str(volume) not in volumes:
                volumes.append(str(volume))
    return volumes


def told(report: dict, document, store, engine) -> dict:
    """The readiness *report*, with what Gmsh would refuse said in it."""
    if not meshes_the_solids(engine) or not _rows(document):
        return report
    found = cut_in_one_file(document, store.entries())
    if not found:
        return report
    return {**report, 'geometries': [
        _refused(item, found[str(item['geometry_id'])])
        if str(item['geometry_id']) in found else item
        for item in report['geometries']]}


def _refused(item: dict, cut: dict) -> dict:
    remedy = (f'Take the pair back: edit {cut["name"]} on the Geometry page '
              'and choose External boundary. Or import each body as a file '
              'of its own.')
    message = (f'{" and ".join(cut["bodies"])} are paired by {cut["name"]}, '
               f'but {JOINED_BY_GMSH}. {remedy}')
    diagnostics = item.get('diagnostics') or {}
    readiness = diagnostics.get('readiness') or {}
    return {**item, 'diagnostics': {
        **diagnostics,
        'findings': [{
            'kind': IN_ONE_FILE, 'count': 1, 'severity': 'error',
            'message': message, 'remedy': remedy, 'locations': [],
            'characteristic_size': None, 'characteristic_unit': None,
            'repairable_by': [], 'engine_impact': {'gmsh': message},
            'evaluated': True, 'details': {'bodies': cut['bodies'],
                                           'file': cut['file']}},
            *(diagnostics.get('findings') or ())],
        'readiness': {
            **readiness, 'state': 'blocked', 'engine': 'gmsh',
            'reasons': [message, *(readiness.get('reasons') or ())],
            'engine_fatal': sorted({IN_ONE_FILE,
                                    *(readiness.get('engine_fatal') or ())}),
        }}}


def only_told(report: dict, fatal) -> bool:
    """Whether every reason in *fatal* says itself what to do."""
    return bool(fatal) and set(fatal) <= {
        finding.get('kind') for item in report['geometries']
        for finding in item['diagnostics'].get('findings') or ()
        if finding.get('count') and finding.get('remedy')}


def takes_back(document, entries, engine, keys) -> list[str]:
    """Which of the surfaces *keys* are such an interface, on Gmsh."""
    if not meshes_the_solids(engine):
        return []
    found = cut_in_one_file(document, entries)
    rows = _rows(document)
    return [str(key) for key in keys if str(
        (rows.get(str(key)) or {}).get('geometryId') or '') in found]


def _hosts(entry: dict) -> bool:
    """DP-7692. A body that shares every face is itself the interface."""
    return entry.get('kind') == 'interface_split' and bool(
        (entry.get('interface_split') or {}).get('interface'))


def _whole_cut(document, entries, interfaces) -> tuple[list, list]:
    """``(interface ids, file ids)`` that go back together: a file goes back
    whole, so every pair cut out of it goes with it."""
    marks = {str(entry['geometry_id']): {
        str(item) for item in entry['interface_of'].get('between') or ()}
        for entry in entries if entry.get('interface_of')}
    rows = _rows(document)
    hosted = {str(entry['geometry_id']) for entry in entries
              if _hosts(entry) and not entry.get('interface_of')}
    for identity in hosted:
        volumes = _sides(document, [
            key for key, row in rows.items()
            if _value(row.get('gType')) == 'surface'
            and str(row.get('geometryId') or '') == identity])
        marks[identity] = {str(rows[key].get('geometryId'))
                           for key in volumes if key in rows} | {identity}
    pairs, files = set(map(str, interfaces)), set()
    while True:
        reached = files.union(*(marks[pair] for pair in pairs))
        more = {pair for pair, between in marks.items() if between & reached}
        if reached == files and more <= pairs:
            break
        files, pairs = reached, pairs | more
    order = [str(entry['geometry_id']) for entry in entries]
    return ([item for item in order if item in pairs and item not in hosted],
            [item for item in order if item in files])


def _before_the_cut(entry: dict) -> int | None:
    """The revision of *entry* before its walls were cut out; ``None`` when
    the current one is not a cut."""
    revisions = {int(item['revision']): item
                 for item in entry.get('revisions') or ()}
    number, seen = int(entry.get('revision') or 0), set()
    while number in revisions and number not in seen:
        seen.add(number)
        item = revisions[number]
        if item.get('kind') != 'interface_split':
            return number if len(seen) > 1 else None
        number = int(item.get('parent_revision') or number - 1)
    return None


def _was_cut(entry: dict) -> bool:
    """Whether the current revision was made from one that is a cut."""
    revisions = {int(item['revision']): item
                 for item in entry.get('revisions') or ()}
    number, seen = int(entry.get('revision') or 0), set()
    while number in revisions and number not in seen:
        seen.add(number)
        if revisions[number].get('kind') == 'interface_split':
            return True
        number = int(revisions[number].get('parent_revision') or 0)
    return False


def take_back(operations, session, command, keys) -> list[str]:
    """Undo the cut behind the surfaces *keys*; the names of the pairs."""
    from foammesh.core.project import Event
    from foammesh.core.geometry import GeometryArtifactStore
    from .facade import _source

    store = GeometryArtifactStore(session.case_path)
    entries = store.entries()
    data = session.state.checkout()
    document = data.data()
    rows = _rows(document)
    interfaces, files = _whole_cut(document, entries, {
        str(rows[key]['geometryId']) for key in keys})
    known = {str(entry['geometry_id']): entry for entry in entries}
    targets = {}
    for identity in files:
        entry = known.get(identity)
        if entry is None:
            continue
        target = _before_the_cut(entry)
        if target is not None:
            targets[identity] = target
        elif _was_cut(entry):
            raise PreconditionFailedError(
                f'the pair cannot be taken back: {entry.get("name")} was '
                'changed after its walls were cut. Restore the revision from '
                'before the cut on the Preparation page first, or import '
                'each body as a file of its own', details={
                    'error': 'changed_after_the_cut',
                    'geometry_id': identity})

    going = [key for key, row in rows.items()
             if _value(row.get('gType')) == 'surface'
             and str(row.get('geometryId') or '') in interfaces]
    kept = [key for key, row in rows.items()
            if str(row.get('geometryId') or '') in files
            and _value(row.get('gType')) == 'surface'
            and str(row['geometryId']) in targets
            and _hosts(known[str(row['geometryId'])])]
    names = [str(rows[key].get('name')) for key in (*going, *kept)]
    relations = _relations(document, (*going, *kept))
    for key, _relation in relations:
        data.removeElement('surfaceRelations', key)
    for key in going:
        path = rows[key].get('path')
        if path:
            data.removeGeometryPolyData(path)
        data.removeElement('geometry', key)
    _volumes_as_before(data, document, [
        key for item in files for key in
        _volumes_by_file(rows).get(item, ())],
        [known[item]['interface_of'] for item in interfaces])
    session.state.commit(
        data, action='take back interface', source=_source(command.source),
        target='geometry', reason='; '.join(names))
    store.remove(interfaces)
    for identity, target in targets.items():
        operations._geometry_repair_rollback(session, dataclasses.replace(
            command, parameters={'geometry_id': identity,
                                 'target_revision': target}))
    operations._invalidate_geometry_preparation(session)
    session.state.bus.publish(
        Event.ARTIFACT_GEOMETRY_CHANGED, operation=command.operation,
        count=len(files))
    return names


def volumes_now(data, volumes) -> dict:
    """What the cut is about to write over, kept with the interface."""
    kept = {}
    for key in volumes:
        row = data.getElement('geometry', str(key))
        kept[str(key)] = {
            'cfdType': _value(row.value('cfdType')),
            'zoneInsidePointSet': bool(row.value('zoneInsidePointSet')),
            'zoneInsidePoint': {axis: str(data.getValue(
                f'geometry/{key}/zoneInsidePoint/{axis}'))
                for axis in ('x', 'y', 'z')}}
    return kept


def _volumes_as_before(data, document, volumes, marks) -> None:
    """Give the bodies back the type and point they had before the cut."""
    from foammesh.core.geometry.zone_bodies import body_purposes
    from foammesh.db.configurations_schema import CFDType

    kept: dict = {}
    for mark in marks:                          # the oldest cut knows best
        for key, was in (mark.get('volumes_before') or {}).items():
            kept.setdefault(str(key), was)
    purposes = body_purposes(document)
    for key in volumes:
        was = kept.get(str(key))
        if was is None:
            # Cut by an older build, which kept no record.
            if str(key) not in purposes:
                data.setValue(f'geometry/{key}/cfdType', CFDType.NONE.value)
            continue
        data.setValue(f'geometry/{key}/cfdType', was['cfdType'])
        if not was['zoneInsidePointSet']:
            for axis, value in was['zoneInsidePoint'].items():
                data.setValue(f'geometry/{key}/zoneInsidePoint/{axis}', value)
            data.setValue(f'geometry/{key}/zoneInsidePointSet', False)


def taking_back(operations, handler):
    """*handler* of a surface edit; External boundary chosen on Gmsh for an
    interface that was cut out of one file takes the pair back."""
    @functools.wraps(handler)
    def edited(session, command, *args, **kwargs):
        from foammesh.core.geometry import GeometryArtifactStore
        from . import stage_history, surface_intent_api as api
        from .facade import refuse_locked_items
        from .results import OperationResult

        parameters = dict(command.parameters or {})
        if parameters.get('surface_role') != model.EXTERNAL:
            return handler(session, command, *args, **kwargs)
        session.require_writable()
        wanted, _edit = api.edit_from_parameters(parameters)
        keys = takes_back(
            session.state.db.data(),
            GeometryArtifactStore(session.case_path).entries(),
            operations._readiness_engine(session), wanted)
        if not keys:
            return handler(session, command, *args, **kwargs)
        refuse_locked_items(session, 'geometry', operation=command.operation)
        mark = session.state.history_mark()
        before = stage_history.manifest_text(session.case_path)
        try:
            names = take_back(operations, session, command, keys)
            rows = session.state.db.data().get('geometry') or {}
            left = [key for key in wanted if key in rows]
            if left:
                handler(session, dataclasses.replace(command, parameters={
                    **parameters, 'geometry_ids': left}), *args, **kwargs)
        except BaseException:
            stage_history.put_back(session, before, mark)
            raise
        stage_history.record_geometry_step(
            session, STEP, before,
            stage_history.manifest_text(session.case_path), mark)
        return OperationResult(
            'accepted', command.operation, session.revisions,
            invalidated_outputs=('mesh', 'quality'),
            payload={'geometry_ids': wanted, 'affected': left,
                     'taken_back': names})
    return edited
