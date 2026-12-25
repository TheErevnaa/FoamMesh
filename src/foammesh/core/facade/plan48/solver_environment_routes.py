"""Plan 56: the solver environment over the local API and the command line.

Where FoamMesh finds OpenFOAM and Gmsh, and how many cores Auto may take: the
same setting as Settings > Preferences > OpenFOAM runtime. It belongs to the
application, not to a case, so the three are application operations
(``POST /api/v1/application/operations/{id}:execute``) and need no case open.

``application.solver_environment.get``
    The values, the revision ``set`` checks, and which of them are fixed for
    this session and by whom.
``application.solver_environment.set``
    The given keys change; the others keep their value. What was probed is
    forgotten and asked again, so the menus follow without a restart.
``application.solver_environment.validate``
    What the values (or the given ones, put over them) would find, tool by
    tool. It starts the WSL machine and stores nothing.
"""
from __future__ import annotations

import asyncio
import inspect
import logging

from foammesh.core import solver_environment
from foammesh.core.facade.errors import ValidationFailedError
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult, RevisionSnapshot

logger = logging.getLogger(__name__)

GET = 'application.solver_environment.get'
SET = 'application.solver_environment.set'
VALIDATE = 'application.solver_environment.validate'

_TEXT = {'type': ['string', 'null']}
_VALUES = {
    'type': 'object', 'additionalProperties': False,
    'properties': {
        'exec_mode': {
            'type': ['string', 'null'],
            'description': 'wsl (Windows) or native (Linux).'},
        'wsl_mode': {
            'type': ['string', 'null'],
            'description': 'auto: FoamMesh finds the WSL machine. existing: '
                           'the machine wsl_distro names.'},
        'wsl_distro': {**_TEXT, 'description': 'The WSL machine.'},
        'wsl_user': {**_TEXT, 'description': 'The Linux user in it.'},
        'bashrc': {**_TEXT, 'description':
                   "The full Linux path of OpenFOAM's etc/bashrc. Empty: "
                   '/opt/openfoam13/etc/bashrc in WSL; on Linux, the '
                   'OpenFOAM already on PATH.'},
        'gmsh': {**_TEXT, 'description':
                 'The Python that imports Gmsh. Empty: python3.'},
        'max_cores': {'type': ['integer', 'null'], 'description':
                      'The most cores Auto may take. Empty: no limit of its '
                      'own.'},
    },
}


OPERATIONS = (
    OperationDescriptor(
        GET, 'Solver environment', 'application', ImpactClass.READ,
        summary='Where FoamMesh finds OpenFOAM and Gmsh, and the most cores '
                'Auto may take: the values as they count now, the stored '
                'ones, the environment in use, the keys fixed for this '
                'session and by whom, and settings_revision for set.',
        parameters_schema={'type': 'object', 'additionalProperties': False,
                           'properties': {}}),
    OperationDescriptor(
        SET, 'Set the solver environment', 'application',
        ImpactClass.REVERSIBLE_EDIT,
        summary='Change the given keys; the others keep their value, and an '
                'empty value clears one. OpenFOAM and Gmsh are probed again '
                'and the menus follow. A key fixed for this session changes '
                'for the session only and is not stored.',
        parameters_schema={
            'type': 'object', 'additionalProperties': False,
            'required': ['values'],
            'properties': {
                'values': _VALUES,
                'expected_revision': {
                    'type': ['integer', 'null'],
                    'description': 'settings_revision from get. Refused with '
                                   'revision_conflict when it has moved.'},
            }}),
    OperationDescriptor(
        VALIDATE, 'Validate the solver environment', 'application',
        ImpactClass.READ,
        summary='Look for the OpenFOAM utilities and Gmsh where the values '
                'point, and say what is missing and why. values are put over '
                'the current ones for this question only. Nothing is stored. '
                'It can take a minute when the WSL machine was stopped.',
        parameters_schema={
            'type': 'object', 'additionalProperties': False,
            'properties': {'values': _VALUES}}),
)


def _app_settings():
    from foammesh.settings.app_settings import appSettings
    return appSettings


def _parameters(command, *known) -> dict:
    parameters = dict(command.parameters or {})
    unknown = sorted(set(parameters) - set(known))
    if unknown:
        raise ValidationFailedError(
            f'{command.operation} does not take {", ".join(unknown)}',
            details={'unknown': unknown, 'known': list(known)})
    return parameters


def _refused(error: solver_environment.Refused) -> ValidationFailedError:
    return ValidationFailedError(str(error), details={
        'error': 'solver_environment_refused',
        'refusals': [item.to_dict() for item in error.refusals]})


def _given(parameters, *, required: bool) -> dict:
    values = parameters.get('values')
    if values is None and not required:
        return {}
    if not isinstance(values, dict) or (required and not values):
        raise ValidationFailedError(
            'values is an object of the keys to change, such as '
            '{"wsl_mode": "existing", "wsl_distro": "Ubuntu"}',
            details={'known': list(solver_environment.KEYS)})
    return values


def document(application) -> dict:
    """The answer of ``get``."""
    settings = _app_settings()
    values = solver_environment.values(settings)
    stored = solver_environment.stored(settings)
    limit, who = solver_environment.core_limit(settings)
    in_use = solver_environment.resolve(values)
    return {
        'settings_revision': application.solver_environment_revision(
            {'values': values, 'stored': stored}),
        'values': values,
        'stored': stored,
        'fixed': solver_environment.fixed_keys(),
        'managed_by': solver_environment.managed_by(),
        'in_use': in_use.to_dict(),
        'looked_after_by': solver_environment.keeper(in_use.distribution),
        'core_limit': {'cores': limit, 'set_by': who},
        'problems': [item.to_dict()
                     for item in solver_environment.problems()],
    }


def _result(command, payload, changed=()) -> OperationResult:
    return OperationResult(
        'accepted', command.operation, RevisionSnapshot(0, 0, 0, 0),
        tuple(changed), payload=payload)


async def tell_host(application, *, search: bool) -> None:
    tell_the_host(application, search=search)


def tell_the_host(application, *, search: bool) -> None:
    """Let what runs FoamMesh forget its probes and follow the new values.

    The window registers its own (``App``); a process without one gets the
    facade's. The re-probe is WSL work and goes on after the answer.
    """
    host = getattr(application, 'solver_environment_host', None)
    if host is None:
        return
    try:
        answer = host(search)
        if inspect.isawaitable(answer):
            task = asyncio.ensure_future(answer)
            application.solver_environment_task = task   # keeps it alive
            task.add_done_callback(_log_failure)
    except Exception:                                       # noqa: BLE001
        logger.warning('the solver environment changed, but asking it again '
                       'failed', exc_info=True)


def _log_failure(task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning('probing the new solver environment failed',
                       exc_info=task.exception())


def handlers():
    async def get(application, command):
        _parameters(command)
        return _result(command, document(application))

    async def change(application, command):
        parameters = _parameters(command, 'values', 'expected_revision')
        given = _given(parameters, required=True)
        before = document(application)
        expected = parameters.get('expected_revision')
        if expected is not None:
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise ValidationFailedError(
                    'expected_revision is the settings_revision get answered')
            application.assert_settings_revision(expected)
        try:
            outcome = solver_environment.change(given, _app_settings())
        except solver_environment.Refused as error:
            raise _refused(error) from error
        after = document(application)
        changed = sorted(key for key, value in after['values'].items()
                         if value != before['values'].get(key))
        # Asked again even when nothing changed: that is how a person (or a
        # host that has just repaired the machine) has it looked at again.
        await tell_host(application, search=outcome['search'])
        return _result(command, {
            **after, 'changed': changed, 'saved': outcome['stored'],
            'session_only': outcome['session_only'],
            'searching': outcome['search'], 'probing': True}, changed)

    async def validate(application, command):
        parameters = _parameters(command, 'values')
        given = _given(parameters, required=False)
        from foammesh.core import solver_environment_check
        from foammesh.support import wsl_executor
        try:
            found = await wsl_executor.run_wsl(
                solver_environment_check.validate, given, _app_settings())
        except solver_environment.Refused as error:
            raise _refused(error) from error
        return _result(command, found)

    return {GET: get, SET: change, VALIDATE: validate}
