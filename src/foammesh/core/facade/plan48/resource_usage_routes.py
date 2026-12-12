"""Plan 57 local-API route: the CPU and RAM meters in the title bar.

``application.window.resource_usage`` reads what the meters show and ticks
View > Show resource usage. An application operation: the meters also show
with no case open.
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
        'application.window.resource_usage', 'CPU and RAM meters',
        'application', ImpactClass.READ,
        summary='The CPU and RAM meters in the title bar: whether they are '
                'shown, their text, level (normal, amber when the free RAM '
                'is below what the next load needs, red at 95 % RAM), the '
                'tooltip and the reading behind them. reading.source is wsl, '
                'wsl_off or computer, the place the meshers run in; inside '
                'says WSL was read from inside, as it is while a mesher '
                'runs. shown ticks Show resource usage in the View '
                'menu.',
        parameters_schema=_schema(shown={'type': 'boolean'})),
)


def handlers():
    def resource_usage(application, command):
        parameters = _p(command)
        if set(parameters) - {'shown'}:
            raise ValidationFailedError('unknown parameter', details={
                'parameters': sorted(set(parameters) - {'shown'})})
        api = _application_window(application)
        return OperationResult(
            'accepted', command.operation, RevisionSnapshot(0, 0, 0, 0),
            payload=_guard(lambda: api.resource_usage(**parameters)))

    return {'application.window.resource_usage': resource_usage}
