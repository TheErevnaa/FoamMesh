"""Plan 55 S6 local-API routes: Geometry → Set-up data….

A plain remote control for the sheet's own controls (DP-6668). The set-up
data is what a FoamCAD model said about its rotating parts, domain, surfaces,
regions, symmetry planes and datums, or what a person added by hand, and what
a ``.foammesh`` hands on to the solver application:

* ``setup.items.list``: every item with its values, and what can be added;
* ``setup.items.edit``: set values of one item;
* ``setup.items.add``: a rotating part, a point, a plane, the domain or the
  up axis by hand, with or without a FoamCAD model;
* ``setup.items.remove`` and ``setup.items.reset``: take one out, and put
  back what FoamCAD sent;
* ``setup.items.measure``: the centre and axis of round surfaces.

Values are metres and unit vectors. No speed, direction of rotation, motion
or gravity is held. The mesh does not depend on any of it, so no edit makes a
mesh stale. ``core/import_export/setup_data.py`` does the work.
"""
from __future__ import annotations

from foammesh.core.facade.errors import ValidationFailedError
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult
from foammesh.core.import_export import setup_data as sd

#: The label of each kind that can be added, in the order the menu has them.
ADD_LABELS = {'rotatingPart': 'Rotating part', 'point': 'Point',
              'plane': 'Plane', 'domain': 'Domain', 'frame': 'Up axis'}

_ID = {'type': 'string', 'minLength': 1}


def _schema(properties: dict, *required) -> dict:
    return {'type': 'object', 'additionalProperties': False,
            'properties': properties, 'required': list(required)}


def _edit(operation: str, title: str, summary: str, schema: dict):
    return OperationDescriptor(
        operation, title, 'case', ImpactClass.REVERSIBLE_EDIT,
        reversible=True, recovery='undo', summary=summary,
        parameters_schema=schema)


OPERATIONS = (
    OperationDescriptor(
        'setup.items.list', 'Set-up data', 'case', ImpactClass.READ,
        summary='What Set-up data… on the Geometry page shows. items: '
                'each rotating part, the domain, the up axis, each surface, jump surface, '
                'region, symmetry plane and datum, with id, section, '
                'section_title, name, source (foamcad or foammesh), edited, '
                'removed, unresolved (what it names that is no longer in the '
                'case), links and fields (key, label, kind, unit, choices, '
                'read_only, value, edited, sent). Lengths are metres and '
                'directions unit vectors. can_add: the kinds '
                'setup.items.add takes now, with the fields each needs. '
                'bodies: the solids a rotating part can turn.',
        parameters_schema=_schema({})),
    _edit('setup.items.edit', 'Edit set-up data',
          'Set values of one set-up item in one undoable edit. values is '
          '{field key: value} with the keys setup.items.list gives; metres, '
          'and a direction of any length is stored with length 1. null '
          'clears a value. All of them are set or none. An item FoamCAD sent '
          'keeps the sent value for setup.items.reset. Returns the item and '
          'changed (the keys).',
          _schema({'item_id': _ID,
                   'values': {'type': 'object', 'minProperties': 1}},
                  'item_id', 'values')),
    _edit('setup.items.add', 'Add set-up data',
          'Add a set-up item by hand in one undoable edit. kind is '
          'rotatingPart (values name, origin, axis; geometry_id: the solid '
          'it turns), point (name, position), plane (name, point, normal), '
          'domain (flowAxis) or frame (up). Metres. The case needs no '
          'FoamCAD model. No speed or direction of rotation is held. '
          'Returns item_id and the item.',
          _schema({'kind': {'type': 'string', 'enum': list(ADD_LABELS)},
                   'values': {'type': 'object'},
                   'geometry_id': {'type': ['string', 'integer']}},
                  'kind', 'values')),
    _edit('setup.items.remove', 'Remove set-up data',
          'Take one set-up item out in one undoable edit. An item FoamCAD '
          'sent stays listed with removed true, and setup.items.reset puts '
          'it back.', _schema({'item_id': _ID}, 'item_id')),
    _edit('setup.items.reset', 'Reset set-up data',
          'Put back what FoamCAD sent in one undoable edit: the values named '
          'in fields, every edited value when fields is left out, or the '
          'item itself when it was removed. Returns the item and changed.',
          _schema({'item_id': _ID,
                   'fields': {'type': 'array', 'minItems': 1,
                              'items': {'type': 'string'}}}, 'item_id')),
    OperationDescriptor(
        'setup.items.measure', 'Measure an axis', 'case', ImpactClass.READ,
        summary='The common axis of round surfaces (a hub, a shroud, an '
                'interface): surfaces is a list of surface geometry ids. '
                'Returns origin (on the axis, half way along the surfaces), '
                'axis (unit vector) and radius, in metres. A flat surface '
                'gives its normal through its centre. Nothing is changed.',
        parameters_schema=_schema(
            {'surfaces': {'type': 'array', 'minItems': 1,
                          'items': {'type': ['string', 'integer']}}},
            'surfaces')),
)


def _refuse(code: str, message: str, **details) -> ValidationFailedError:
    return ValidationFailedError(message, details={
        'error': 'setup_refused', 'code': code, **details})


def _answered(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except sd.SetupDataError as error:
        raise _refuse(error.code, error.message, **error.details) from error


def bodies(document) -> list[dict]:
    """The solids a rotating part can turn."""
    from foammesh.core.facade.plan48.zone_routes import solids

    return [{key: row[key] for key in ('geometry_id', 'name', 'cell_zone')}
            for row in solids(document)]


def can_add(stored) -> list[dict]:
    """The kinds that can be added now, with the fields each needs."""
    held = stored.get('setup') or {}
    return [{'kind': kind, 'label': label, 'fields': [
        {'key': entry.key, 'label': entry.label, 'kind': entry.kind,
         'unit': entry.unit} for entry in sd.needed(kind)]}
        for kind, label in ADD_LABELS.items()
        if sd.ADD_KINDS[kind] not in sd.SINGLE
        or not isinstance(held.get(sd.ADD_KINDS[kind]), dict)]


def _body(document, geometry_id) -> dict:
    """What a part made by hand keeps of the solid *geometry_id*."""
    key = str(geometry_id)
    row = (document.get('geometry') or {}).get(key)
    if not isinstance(row, dict) or sd._text(row.get('gType')) != 'volume':
        raise _refuse('no_such_solid',
                      f'The case holds no solid {key} for the part to turn.',
                      geometry_id=key)
    return {'bodyRow': key, 'regionUuid': sd._text(row.get('regionUuid')),
            'cellZone': (sd._text(row.get('name'))
                         if sd._text(row.get('cfdType')) == 'cellZone'
                         else None)}


def _row(stored, document, item_id) -> dict:
    return next(row for row in sd.describe(stored, document)
                if row['id'] == str(item_id))


def _triangles(data, key: str):
    """The triangles of one surface of the case, in metres."""
    from foammesh.core.geometry.axis_fit import triangles_of

    document = data.data()
    row = (document.get('geometry') or {}).get(key)
    if not isinstance(row, dict) or sd._text(row.get('gType')) != 'surface':
        raise _refuse('no_such_surface', f'The case holds no surface {key}.',
                      geometry_id=key)
    path = sd._text(row.get('path'))
    if not path:
        raise _refuse(
            'drawn_shape', f'{sd._text(row.get("name"))} is a shape drawn in '
            'the case. Pick surfaces of the model.', geometry_id=key)
    try:
        return triangles_of(data.geometryPolyData(path))
    except KeyError as error:
        raise _refuse('no_triangles', f'{sd._text(row.get("name"))} has no '
                      'triangles in the case.', geometry_id=key) from error


def handlers():
    def listed(session, command):
        document = session.state.checkout().data()
        stored = sd.read(document)
        return OperationResult(
            'accepted', command.operation, session.revisions, payload={
                'items': sd.describe(stored, document),
                'can_add': can_add(stored), 'bodies': bodies(document)})

    def measure(session, command):
        import numpy as np

        from foammesh.core.geometry.axis_fit import AxisFitError, fit

        wanted = (command.parameters or {}).get('surfaces') or ()
        if not wanted:
            raise _refuse('no_surfaces', 'Pick at least one surface.')
        data = session.state.checkout()
        try:
            found = fit(np.concatenate(
                [_triangles(data, str(key)) for key in wanted]))
        except AxisFitError as error:
            raise _refuse(error.code, str(error)) from error
        return OperationResult('accepted', command.operation,
                               session.revisions, payload=found)

    def changing(action: str, change):
        """One undoable edit: *change(stored, document, parameters)* returns
        ``(item id, payload)``; with no ``changed`` nothing is written."""
        def handler(session, command):
            from foammesh.core.facade.facade import (_source,
                                                     refuse_locked_edit)

            session.require_writable()
            data = session.state.checkout()
            document = data.data()
            stored = sd.read(document)
            item_id, payload = _answered(
                change, stored, document, dict(command.parameters or {}))
            if payload.get('changed') == []:
                return OperationResult(
                    'accepted', command.operation, session.revisions,
                    payload={'item_id': item_id, **payload,
                             'item': _row(stored, document, item_id)})
            sd.write(data, stored)
            refuse_locked_edit(session, data)
            transaction = session.state.commit(
                data, action=action, source=_source(command.source),
                target=f'setup.items/{item_id}',
                reason=f'actor={command.actor.id}')
            latest = session.latest_change_set()
            now = session.state.checkout().data()
            item = next((row for row in sd.describe(sd.read(now), now)
                         if row['id'] == item_id), None)
            return OperationResult(
                'accepted', command.operation, session.revisions,
                payload={'item_id': item_id, **payload, 'item': item,
                         'transaction_id': transaction.tx_id,
                         'change_set_id': (latest['change_set_id'] if latest
                                           else None)},
                changed_fields=(f'setup.items/{item_id}',))
        return handler

    def edit(stored, _document, parameters):
        item_id = str(parameters.get('item_id') or '')
        return item_id, {'changed': sd.edit(stored, item_id,
                                            parameters.get('values'))}

    def add(stored, document, parameters):
        kind = str(parameters.get('kind') or '')
        body = None
        if parameters.get('geometry_id') not in (None, ''):
            if sd.ADD_KINDS.get(kind) != sd.PARTS:
                raise _refuse('names_no_solid',
                              'geometry_id is for a rotating part only.')
            body = _body(document, parameters['geometry_id'])
        return sd.add(stored, kind, parameters.get('values') or {},
                      body=body), {}

    def remove(stored, _document, parameters):
        item_id = str(parameters.get('item_id') or '')
        sd.remove(stored, item_id)
        return item_id, {}

    def reset(stored, _document, parameters):
        item_id = str(parameters.get('item_id') or '')
        return item_id, {'changed': sd.reset(stored, item_id,
                                             parameters.get('fields'))}

    return {'setup.items.list': listed,
            'setup.items.measure': measure,
            'setup.items.edit': changing('edit set-up data', edit),
            'setup.items.add': changing('add set-up data', add),
            'setup.items.remove': changing('remove set-up data', remove),
            'setup.items.reset': changing('reset set-up data', reset)}


__all__ = ('OPERATIONS', 'handlers', 'ADD_LABELS', 'bodies', 'can_add')
