"""Plan 60 local-API route: View > Show steps made by a connected program.

``application.window.show_steps`` reads and sets the seconds each step a
connected program takes is held on screen (0 off, 0.25-10, default 1). An
application operation: the setting stands with no case open.
"""
from __future__ import annotations

from foammesh.core.facade.errors import ValidationFailedError
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.plan48.drw_routes import (
    _application_window, _schema)
from foammesh.core.facade.plan48.pa5_routes import _guard, _p
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult, RevisionSnapshot

OPERATIONS = (
    OperationDescriptor(
        'application.window.show_steps', 'Show steps made by a connected program',
        'application', ImpactClass.READ,
        summary='How long each step a connected program takes stays on screen '
                'before it carries on, as Show steps made by a connected '
                'program in the View menu sets it: seconds 0 (off) or 0.25 to 10, in steps of '
                '0.25 (default 1). A field change shows each field in turn, '
                'its value entered in view, and holds it; any other change is '
                'held once it has landed; reads are never held. watched is '
                'false while the window is minimised or hidden, when nothing '
                'is shown or held.',
        parameters_schema=_schema(seconds={'type': 'number', 'minimum': 0,
                                           'maximum': 10})),
)


def handlers():
    def show_steps(application, command):
        parameters = _p(command)
        if set(parameters) - {'seconds'}:
            raise ValidationFailedError('unknown parameter', details={
                'parameters': sorted(set(parameters) - {'seconds'})})
        api = _application_window(application)
        return OperationResult(
            'accepted', command.operation, RevisionSnapshot(0, 0, 0, 0),
            payload=_guard(lambda: api.show_steps(**parameters)))

    return {'application.window.show_steps': show_steps}
