"""Dialog review local-API routes: window controls the review added.

The dialog review of 2026-12-04 added controls a person has in the window
that no route reached. A plain remote control for them:

``window.camera_pose``
    View > Camera > Camera pose...: whether it is open, its fields and status
    line; open it, or press its Close button. Through the window registered
    on the case session (``pa5_window``), so with no window it answers
    ``precondition_failed``, as the PA5 routes do.
``application.window.open_error``
    The question shown when a project fails to open (Open another..., Start
    window, OK). A case that failed to open leaves no case open, so this is
    an application operation (``POST /api/v1/application/operations/
    application.window.open_error:execute``): the window registers its
    application-level API on the facade's application session
    (``view/main_window/window_review_api.py``). With no window it answers
    ``precondition_failed``.

Each presses the widget's own button, so its own handler runs. (The
notification rows' More button is ``window.notifications`` ``more``; the
seed editor's Section is ``snappy.region_seed.placement`` ``section``; the
Mesh transform dialog's refusals are ``mesh.transform.*``'s.)
"""
from __future__ import annotations

from foammesh.core.facade.errors import (
    FacadeError, PreconditionFailedError, ValidationFailedError,
)
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.plan48.pa5_routes import _api, _done, _guard, _p
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult, RevisionSnapshot

#: The application session attribute the window sets
#: (``window_review_api.APPLICATION_ATTRIBUTE``).
APPLICATION_ATTRIBUTE = 'desktop_window'

OPEN_ERROR_ANSWERS = ('another', 'start', 'ok')

NO_WINDOW = ('no FoamMesh window is attached to this API, and this '
             'question lives in it')


def _schema(required=(), **properties) -> dict:
    schema = {'type': 'object', 'additionalProperties': False,
              'properties': properties}
    if required:
        schema['required'] = list(required)
    return schema


OPERATIONS = (
    OperationDescriptor(
        'window.camera_pose', 'Camera pose window', 'case', ImpactClass.READ,
        summary='View > Camera > Camera pose... as shown: whether it is '
                'open, the seven pose fields and its status line. action '
                'open opens it as the menu entry does; close presses its '
                'Close button (refused when it is not open).',
        parameters_schema=_schema(action={'type': 'string',
                                          'enum': ['open', 'close']})),
    OperationDescriptor(
        'application.window.open_error', 'Project-open error question',
        'application', ImpactClass.READ,
        summary='The question the window shows when a project fails to '
                'open: whether it is showing, its title, its sentence and '
                'its buttons. answer presses one as a click does: another '
                '(Open another..., which shows the folder picker), start '
                '(Start window, which shows the start window) or ok (closes '
                'it). The picker and the start window then wait for a '
                'person: the desktop API opens no case itself (case '
                'lifecycle is off on it). An application operation, since '
                'no case is open when it shows.',
        parameters_schema=_schema(answer={'type': 'string',
                                          'enum': list(OPEN_ERROR_ANSWERS)})),
)


def _application_window(application):
    api = getattr(application, APPLICATION_ATTRIBUTE, None)
    if api is None:
        raise PreconditionFailedError(
            NO_WINDOW, details={'needs': APPLICATION_ATTRIBUTE})
    return api


def handlers():
    async def camera_pose(session, command):
        p = _p(command)
        api = _api(session)
        return _done(session, command, _guard(
            lambda: api.camera_pose(p.get('action'))))

    def open_error(application, command):
        p = _p(command)
        unknown = sorted(set(p) - {'answer'})
        if unknown:
            raise ValidationFailedError('unknown parameter',
                                        details={'parameters': unknown})
        answer = p.get('answer')
        if answer is not None and answer not in OPEN_ERROR_ANSWERS:
            raise ValidationFailedError('answer is another, start or ok',
                                        details={'answer': answer})
        api = _application_window(application)
        try:
            payload = _guard(lambda: api.open_error(answer))
        except FacadeError:
            raise
        except RuntimeError as error:               # the window was deleted
            raise PreconditionFailedError(
                NO_WINDOW, details={'needs': APPLICATION_ATTRIBUTE}) from error
        # Application settings' own answer carries no case revision either.
        return OperationResult('accepted', command.operation,
                               RevisionSnapshot(0, 0, 0, 0), payload=payload)

    return {
        'window.camera_pose': camera_pose,
        'application.window.open_error': open_error,
    }
