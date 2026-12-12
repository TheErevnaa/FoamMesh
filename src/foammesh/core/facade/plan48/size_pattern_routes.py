"""Plan 58 local-API routes: Fit to geometry, and a size pattern's formula.

The row itself is written with ``gmsh.size_fields.controls.create`` /
``.patch`` like any other size field; these two answer what the form's *Fit*
button and *Formula* line show.
"""
from __future__ import annotations

from foammesh.core.facade.errors import (
    PreconditionFailedError, ValidationFailedError)
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult
from foammesh.core.geometry import fit_extent
from foammesh.core.gmsh import size_patterns

OPERATIONS = (
    OperationDescriptor(
        'geometry.fit_extent', 'Extents to fit to', 'case', ImpactClass.READ,
        summary='What Fit offers on a size pattern and on the base grid fine '
                'zone: scopes lists the whole geometry (token model), its '
                'solids and its boundaries. With scope, bounds is the extent '
                'of that one in metres: xmin, xmax, ymin, ymax, zmin, zmax. '
                'The geometry must be prepared.',
        parameters_schema={'type': 'object', 'additionalProperties': False,
                           'properties': {'scope': {'type': 'string'}}}),
    OperationDescriptor(
        'gmsh.size_pattern', 'A size pattern as a formula', 'case',
        ImpactClass.READ,
        summary='The formula a size pattern writes (the Formula line of its '
                'form) for the values of a row, or problem, the reason there '
                'is none. field_type is one of around_body, body_wake, '
                'axis_band, near_plane, around_point, around_line and '
                'axis_ramp. values are the row fields by the ids of '
                'gmsh.size_fields.controls, such as box_min.x or '
                'growth_after; a missing one takes the default of a new row. '
                'fit_to (a token of geometry.fit_extent) answers fitted, the '
                'values Fit would set, and the formula with them. Store the '
                'row with gmsh.size_fields.controls.create; to keep the text '
                'as an own formula, store it with field_type math_eval.',
        parameters_schema={
            'type': 'object', 'additionalProperties': False,
            'required': ['field_type'],
            'properties': {
                'field_type': {'type': 'string', 'enum': list(
                    size_patterns.PATTERN_PARAMETERS)},
                'values': {'type': 'object'},
                'fit_to': {'type': 'string'}}}),
)


def handlers() -> dict:
    from foammesh.core.facade.domain_operations import DomainOperations

    def answer(session, command, payload):
        return OperationResult('accepted', command.operation,
                               session.revisions, payload=payload)

    def bounds_of(session, token):
        prepared = DomainOperations._current_prepared(session)
        if prepared is None:
            raise PreconditionFailedError(
                'the geometry is not prepared, so there is nothing to fit to')
        tokens = {item['token'] for item in fit_extent.scopes(prepared)}
        if token not in tokens:
            raise ValidationFailedError(
                'unknown scope', details={'scope': token})
        return fit_extent.extent(prepared, token)

    def extent(session, command):
        token = command.parameters.get('scope')
        prepared = DomainOperations._current_prepared(session)
        payload = {'scopes': [] if prepared is None
                   else fit_extent.scopes(prepared)}
        if token not in (None, ''):
            found = bounds_of(session, str(token))
            payload.update(scope=str(token),
                           bounds=None if found is None else list(found))
        return answer(session, command, payload)

    def pattern(session, command):
        parameters = command.parameters
        kind = str(parameters.get('field_type') or '')
        if kind not in size_patterns.PATTERN_KINDS:
            raise ValidationFailedError(
                'unknown size pattern', details={'field_type': kind})
        defaults = new_row()
        values = dict(parameters.get('values') or {})
        unknown = sorted(set(values) - set(defaults))
        if unknown:
            raise ValidationFailedError(
                'unknown field', details={'values': unknown})
        row = size_patterns.stored_row({**defaults, **values})
        payload = {'field_type': kind, 'expression': '', 'problem': ''}
        if parameters.get('fit_to'):
            found = bounds_of(session, str(parameters['fit_to']))
            if found is None:
                raise PreconditionFailedError(
                    'the size of this part could not be read')
            fitted = size_patterns.fitted(kind, found, row)
            row.update(fitted)
            payload['fitted'] = size_patterns.editor_row(fitted)
        try:
            payload['expression'] = size_patterns.compile_pattern(
                kind, row).expression
        except size_patterns.SizePatternError as error:
            payload['problem'] = str(error)
        return answer(session, command, payload)

    return {'geometry.fit_extent': extent, 'gmsh.size_pattern': pattern}


def new_row() -> dict:
    """The values a new size-field row starts from, by field id."""
    from foammesh.core.facade.field_adapters import EntityAdapter
    from foammesh.core.facade.fields import REGISTRY

    adapter = EntityAdapter(REGISTRY.collections['gmsh.size_fields.controls'])
    return {key: field.descriptor.default
            for key, field in adapter.fields.items()}
