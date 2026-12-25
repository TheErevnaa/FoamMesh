"""Dialog review 2026-12-04, geometry: local-API routes for what the review
added to the geometry dialogs and no route could reach.

A plain remote control for controls a person has in the window.

``geometry.shape.check``
    The rule the Add/Edit Volume dialog says under the shape's fields
    (``VolumeDialog`` shape pages, ``OpenSurfacePage._problem``), for numbers
    not yet saved. ``geometry.items.create`` / ``.patch`` refuse the same
    shapes with the same sentence.
``geometry.transform.draft``
    The Edit surface / volume dialog's list of applied transform steps
    (``TransformWidget._applied``) and Undo last. Needs the dialog open.
``geometry.construct.read`` / ``.apply`` / ``.add`` / ``.start_over``
    Geometry > Construct (``ConstructPanel``): the table, the operation
    form, Apply, Add to the case and Start over; the reply carries the
    Result list and the status line the window shows. Needs the window.
``geometry.import.split_angle``
    The split angle the Import geometry dialog starts its Feature angle box
    at, from the project feature angle, and the note it shows under the box
    when that angle had to be moved into 1-179 (``ImportDialog._angleNote``).

The window routes reach the window the case session holds (``pa5_window``)
and answer ``precondition_failed`` when there is none or the dialog is not
open. They are declared READ: Construct's Add to the case runs the window's
own import, which submits ``geometry.import`` through the facade, and a
mutation waiting on a mutation would sit behind itself in the queue.
"""
from __future__ import annotations

import asyncio
import time

from foammesh.core.facade.errors import (
    PreconditionFailedError, ValidationFailedError,
)
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult

WINDOW_ATTRIBUTE = 'pa5_window'

_VECTOR = {'type': 'array', 'items': {'type': 'number'},
           'minItems': 3, 'maxItems': 3}
_NAMES = {'type': 'array', 'items': {'type': 'string'}}
_BOOL = {'type': 'boolean'}


def _schema(required=(), **properties) -> dict:
    schema = {'type': 'object', 'additionalProperties': False,
              'properties': properties}
    if required:
        schema['required'] = list(required)
    return schema


OPERATIONS = (
    OperationDescriptor(
        'geometry.shape.check', 'Check a volume shape\'s numbers', 'case',
        ImpactClass.READ,
        summary='The rule the Add/Edit volume dialog says under the fields '
                'for these numbers (and greys OK on), or an empty problem. '
                'point1/point2 are the stored vectors: box minimum/maximum, '
                'sphere centre, cylinder axis points, plane point/normal, '
                'disk origin/normal, plate origin/span. geometry.items.create '
                'and .patch refuse a row that breaks it with the same '
                'sentence.',
        parameters_schema=_schema(
            ['shape'],
            shape={'type': 'string', 'enum': [
                'hex', 'hex6', 'sphere', 'cylinder', 'plane', 'disk',
                'plate']},
            point1=_VECTOR, point2=_VECTOR, radius={'type': 'number'},
            inner_radius={'type': 'number'})),
    OperationDescriptor(
        'geometry.transform.draft', 'Transform steps of the open dialog',
        'case', ImpactClass.READ,
        summary='The transform steps the open Edit surface / volume dialog '
                'lists under its tabs (the Applied line, each step\'s text '
                'and the store operations OK saves); action undo_last '
                'presses Undo last. Needs the dialog open in the window.',
        parameters_schema=_schema(
            action={'type': 'string', 'enum': ['read', 'undo_last']})),
    OperationDescriptor(
        'geometry.construct.read', 'Build solid window', 'case',
        ImpactClass.READ,
        summary='The Build solid window (Build solid… on the Geometry page) '
                'as shown: the shapes with their Object and Tool ticks, '
                'the operation and its form, the Keep and Remove choices, '
                'the Result list and the status line. Lengths in values '
                'are in metres, whatever unit the window shows. '
                'open=true opens the window, as that button does.',
        parameters_schema=_schema(open=_BOOL)),
    OperationDescriptor(
        'geometry.construct.apply', 'Apply a Build solid operation', 'case',
        ImpactClass.READ,
        summary='Choose the operation (a Boolean, Primitive or Transform id '
                'of geometry.construct.read operations), tick objects and '
                'tools (only those named), fill values (lengths in metres) '
                'and Keep, then press '
                'Apply and wait for it. Returns the new Result line '
                '(result) as the window lists it; a refusal is the status '
                'line the window shows.',
        parameters_schema=_schema(
            ['operation'], operation={'type': 'string'}, objects=_NAMES,
            tools=_NAMES, values={'type': 'object'}, keep=_BOOL,
            timeout={'type': 'number'})),
    OperationDescriptor(
        'geometry.construct.add', 'Add the constructed part to the case',
        'case', ImpactClass.READ,
        summary='Add to the case: write what is left as a STEP file and '
                'import it (the window\'s own import); remove_sources sets '
                'the "Remove the imported geometries it was made from" '
                'tick first. Waits for the STEP file; the status line then '
                'says the import is under way.',
        parameters_schema=_schema(remove_sources=_BOOL,
                                  timeout={'type': 'number'})),
    OperationDescriptor(
        'geometry.construct.start_over', 'Start the construction over',
        'case', ImpactClass.READ,
        summary='Start over: close the construction and clear the Result '
                'list, as the button does.',
        parameters_schema=_schema()),
    OperationDescriptor(
        'geometry.import.split_angle', 'Starting split angle of an import',
        'case', ImpactClass.READ,
        summary='The Feature angle the Import geometry dialog starts at '
                '(twice the project feature angle, in whole degrees from 1 '
                'to 179), the value it was derived as, and the note the '
                'dialog shows when the value had to be moved into that '
                'range. geometry.import returns the same as split_angle.',
        parameters_schema=_schema()),
)


def _result(session, command, payload) -> OperationResult:
    return OperationResult('accepted', command.operation, session.revisions,
                           payload=payload)


def _window(session):
    api = getattr(session, WINDOW_ATTRIBUTE, None)
    window = getattr(api, 'window', None)
    if window is None:
        raise PreconditionFailedError(
            'no window is showing this case, and this dialog lives in it: '
            'open the case in the FoamMesh window',
            details={'needs': WINDOW_ATTRIBUTE})
    return window


def _gui(function, *args, **kwargs):
    """*function* on the GUI thread; the dialog's refusals as API errors."""
    from foammesh.view.gmsh_tools.window_actions import on_gui_thread

    try:
        return on_gui_thread(lambda: function(*args, **kwargs))
    except LookupError as error:
        raise PreconditionFailedError(str(error)) from error
    except ValueError as error:
        raise ValidationFailedError(str(error)) from error


def _api():
    from foammesh.view.geometry import dialog_review_api
    return dialog_review_api


async def _settle(window, done, timeout: float) -> dict:
    """Wait (without holding the loop) until *done(state)* is true."""
    api = _api()
    end = time.monotonic() + max(1.0, float(timeout))
    while True:
        state = _gui(api.construct_read, window)
        if done(state):
            return state
        if time.monotonic() > end:
            raise PreconditionFailedError(
                'the Build solid window did not finish in time',
                details={'status': state.get('status')})
        await asyncio.sleep(0.05)


def handlers() -> dict:
    async def shape_check(session, command):
        from foammesh.core.geometry import shape_rules

        p = dict(command.parameters or {})
        shape = p.get('shape')
        if shape not in shape_rules.JUDGED_SHAPES:
            raise ValidationFailedError(
                'shape is one of ' + ', '.join(shape_rules.JUDGED_SHAPES))
        try:
            problem = shape_rules.shape_problem(
                shape, p.get('point1') or (0.0, 0.0, 0.0),
                p.get('point2') or (1.0, 1.0, 1.0),
                radius=p.get('radius'), inner_radius=p.get('inner_radius'))
        except (TypeError, ValueError) as error:
            raise ValidationFailedError(
                'point1 and point2 are three numbers; radius and '
                'inner_radius are numbers') from error
        return _result(session, command,
                       {'shape': shape, 'problem': problem,
                        'valid': not problem})

    async def transform_draft(session, command):
        p = dict(command.parameters or {})
        window = _window(session)
        payload = _gui(_api().transform_draft, window,
                       p.get('action') or 'read')
        return _result(session, command, payload)

    async def construct_read(session, command):
        p = dict(command.parameters or {})
        window = _window(session)
        return _result(session, command, _gui(
            _api().construct_read, window, bool(p.get('open', False))))

    async def construct_apply(session, command):
        p = dict(command.parameters or {})
        window = _window(session)
        started = _gui(
            _api().construct_set, window, p['operation'],
            objects=list(p.get('objects') or ()),
            tools=list(p.get('tools') or ()), values=p.get('values') or {},
            keep=p.get('keep'))
        state = await _settle(
            window, lambda s: not s['busy'] and s['status'] != 'Working…',
            p.get('timeout') or 600.0)
        if len(state['steps']) <= started['before']:
            raise ValidationFailedError(state['status'] or 'not applied',
                                        details={'construct': state})
        return _result(session, command, state)

    async def construct_add(session, command):
        p = dict(command.parameters or {})
        window = _window(session)
        state = _gui(_api().construct_add, window, p.get('remove_sources'))
        if not state['busy'] and state['status'] != 'Writing the STEP file…':
            # Refused at once ("Nothing has been constructed yet.").
            raise ValidationFailedError(state['status'],
                                        details={'construct': state})
        state = await _settle(
            window,
            lambda s: not s['busy'] and s['status'] != 'Writing the STEP file…',
            p.get('timeout') or 600.0)
        return _result(session, command, state)

    async def construct_start_over(session, command):
        window = _window(session)
        return _result(session, command,
                       _gui(_api().construct_start_over, window))

    async def import_split_angle(session, command):
        from foammesh.core.facade.domain_operations import DomainOperations
        return _result(session, command,
                       DomainOperations._import_split_reading(session))

    return {
        'geometry.shape.check': shape_check,
        'geometry.transform.draft': transform_draft,
        'geometry.construct.read': construct_read,
        'geometry.construct.apply': construct_apply,
        'geometry.construct.add': construct_add,
        'geometry.construct.start_over': construct_start_over,
        'geometry.import.split_angle': import_split_angle,
    }
