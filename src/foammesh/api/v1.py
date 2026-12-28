"""AF5 versioned transport: the complete ``/api/v1`` surface over the facade.

Every route drives the shared :class:`FoamMeshFacade` (§8). The same app backs
the desktop loopback transport (attached to the foreground session) and the
headless ``foammesh serve`` host, so REST/CLI clients and the GUI all execute the
identical facade commands against one persistent case session — a REST mutation
updates the open desktop case without reopening it.

There is no raw ``path/value`` endpoint, no in-memory project session, and no
generic utility runner; public clients use semantic field IDs and the typed
operation registry only (§4.3, §4.4, §11).
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import secrets
import sys
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from foammesh.core.facade import (
    Actor, ActorKind, CaseNotFoundError, Command, CommandSource, FacadeError, FoamMeshFacade,
    SecurityPolicyError, ValidationFailedError)
from foammesh.support.client_trust import same_secret

from .brief import DETAIL_HELP, brief

logger = logging.getLogger(__name__)

_CONFLICT_CODES = {
    'revision_conflict', 'case_locked', 'interaction_busy',
    'idempotency_conflict', 'event_replay_gap'}
_AUTH_CODES = {'authorization_required'}
#: DP-7447. The parameters that name what an operation writes, and the ones of
#: the operations whose ``path`` is not it.
_WRITTEN = ('destination', 'copy_destination', 'subset_destination')
_WRITTEN_BY = {'gmsh.provenance.record': ('root',)}
#: DP-7444. What an ``OSError`` says when the name itself cannot be used.
_BAD_NAME_ERRNO = (errno.EINVAL, errno.ENAMETOOLONG)
_BAD_NAME_WINERROR = (123, 161, 206)


#: DP-9458. Whether the request being answered asked for the whole answer.
_DETAIL: ContextVar[bool] = ContextVar('foammesh_detail', default=False)
#: DP-9455. Whether the request being answered asked not to be shown.
_UNSHOWN: ContextVar[bool] = ContextVar('foammesh_unshown', default=False)


def _asks_not_to_be_shown(header: str | None) -> bool:
    """``X-Show-Steps-Seconds: 0``: this call opens no page, enters nothing
    in view and holds nothing. How long the others are held stays the
    person's setting, so any other number changes nothing."""
    try:
        return header is not None and float(header) == 0
    except ValueError:
        return False


def create_facade_app(facade: FoamMeshFacade, *, token: str | None = None,
                      allowed_case_roots=(), actor_id: str | None = None,
                      lifecycle: bool = True, title: str = 'FoamMesh API v1',
                      client_trust=None, starting=None):
    """Build the FastAPI app exposing the full ``/api/v1`` facade surface.

    ``lifecycle`` enables case create/open/close (headless serve). The desktop
    loopback disables it so a client cannot displace the foreground case.

    With ``client_trust`` (``foammesh.support.client_trust.ClientTrust``) the
    bearer ``token`` buys the signed handshake and nothing else; every other
    route needs the session token a trusted key's signature wins.

    ``starting`` (``foammesh.support.local_api.Starting``): the window is
    still being set up. ``/health`` says so and what it is doing, the
    handshake is answered, and every other call waits until it is done.
    """
    from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query
    from fastapi.responses import JSONResponse, Response
    from starlette.websockets import WebSocketDisconnect

    actor_id = actor_id or f'api-{secrets.token_hex(6)}'
    bearer_token = token  # server bearer; kept distinct from any query param
    allowed_roots = tuple(Path(root).resolve() for root in allowed_case_roots)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        if lifecycle:
            # DP-7759. The cases are this program's own: they do not outlive it.
            from foammesh.core.facade import case_closing
            await case_closing.close_all(facade)

    app = FastAPI(title=title, docs_url=None, redoc_url=None,
                  # DP-7768: only the guarded route below answers it.
                  openapi_url=None, lifespan=lifespan)
    app.state.facade = facade

    def path_allowed(path) -> bool:
        if not allowed_roots:
            return True     # DP-6467: nothing to compare with, nothing read
        candidate = Path(path).resolve()
        return any(
            candidate == root or root in candidate.parents for root in allowed_roots)

    #: DP-6467. ``Path.resolve`` reads the disk, and this app is served on the
    #: thread that runs the window: resolving the open case's folder on every
    #: request held the GUI for up to 12.5 s on a busy disk (measured live).
    #: A session's folder does not move while it is open, so it is judged
    #: once. A path a client *sends* (create, open) is judged every time.
    session_verdicts: dict = {}

    def session_allowed(session) -> bool:
        if not allowed_roots:
            return True
        key = (getattr(session, 'session_id', None), str(session.case_path))
        verdict = session_verdicts.get(key)
        if verdict is None:
            if len(session_verdicts) >= 256:
                session_verdicts.clear()
            # DP-7755. A project file is worked on in a folder of the program's
            # own, outside every root: the case is where its file is. Only a
            # file this process opened has such a folder, and what a client
            # sends is still judged by ``path_allowed``.
            from foammesh.core.case import project_files
            verdict = path_allowed(session.case_path)
            if not verdict:
                file = project_files.file_of(session.case_path)
                verdict = file is not None and path_allowed(file)
            session_verdicts[key] = verdict
        return verdict

    def _bearer(authorization):
        if authorization is None or not authorization.startswith('Bearer '):
            return None
        return authorization[len('Bearer '):]

    def _is_token(value):
        return value is not None and same_secret(value, bearer_token)

    def _granted(value) -> bool:
        if client_trust is not None:
            return client_trust.session_valid(value)
        return bearer_token is None or _is_token(value)

    def _still_granted(value) -> bool:
        """``_granted`` asked again by a stream, which is no use of the
        session token: listening never keeps a session alive (DP-7290)."""
        if client_trust is not None:
            return client_trust.session_held(value)
        return _granted(value)

    async def authenticate(
            authorization: str | None = Header(default=None),
            x_show_steps_seconds: str | None = Header(default=None)) -> None:
        value = _bearer(authorization)
        _DETAIL.set(False)
        _UNSHOWN.set(_asks_not_to_be_shown(x_show_steps_seconds))
        if _granted(value):
            if starting is not None:
                await starting.over()
            # DP-6480. A case the desktop is opening is waited for, so a call
            # sent right after start-up finds the case the window opens.
            settled = getattr(facade, 'opening_settled', None)
            if settled is not None:
                await settled()
            return
        if client_trust is not None and bearer_token is not None and _is_token(value):
            raise HTTPException(status_code=403, detail={
                'code': 'client_not_trusted',
                'message': 'this FoamMesh answers only signed clients: '
                           'GET /api/v1/handshake, sign the challenge, '
                           'POST it back and use the session token'})
        raise HTTPException(status_code=401, detail={'code': 'unauthorized'})

    async def authenticate_pairing(authorization: str | None = Header(default=None)) -> None:
        if bearer_token is not None and not _is_token(_bearer(authorization)):
            raise HTTPException(status_code=401, detail={'code': 'unauthorized'})

    def guard(case_id: str):
        session = facade.case(case_id)
        if not session_allowed(session):
            raise SecurityPolicyError('case is outside the configured roots')
        return session

    def _object_parameters(parameters, where='parameters'):
        """DP-6560. ``parameters`` is a JSON object or left out.

        A string or an array reached the handler as it was, and the first
        ``.get`` on it raised ``AttributeError``: HTTP 500 with no code
        (MEASURED: ``case.save`` with ``"oops"``, ``configuration.patch``
        with ``["x"]``). It is the caller's input, so it is refused here,
        before any operation runs, as every other bad input is.
        """
        if parameters is None:
            return {}
        if not isinstance(parameters, dict):
            raise ValidationFailedError(
                f'{where} must be a JSON object', details={
                    'error': 'parameters_not_an_object',
                    'received': type(parameters).__name__})
        return parameters

    def _written_inside_the_roots(operation, parameters):
        """DP-7447. What an operation writes stays in the allowed folders, as
        the cases do. A file that is only read may be anywhere."""
        descriptor = facade.operations.get(operation) if allowed_roots else None
        impact = getattr(getattr(descriptor, 'impact', None), 'value', 'read')
        if impact == 'read':
            return
        names = _WRITTEN_BY.get(operation, _WRITTEN + (
            ('path',) if impact == 'file_producing' else ()))
        for name in names:
            path = parameters.get(name)
            if not isinstance(path, str) or not path:
                continue        # the operation says what it needs
            if not Path(path).is_absolute():
                raise SecurityPolicyError(
                    f'{name} must be a full path inside an allowed folder',
                    details={'field': name, 'path': path})
            if not path_allowed(path):
                raise SecurityPolicyError(
                    f'{name} is outside the allowed folders: {path}',
                    details={'field': name, 'path': path})

    def _envelope(body, parameters):
        """DP-7448. A revision sent as text never equals the case's number, so
        it was answered as a change nobody had made."""
        for name, value in (
                ('expected_revision', body.get('expected_revision')),
                ('expected_settings_revision',
                 parameters.get('expected_settings_revision'))):
            whole = (isinstance(value, int) and not isinstance(value, bool)
                     or isinstance(value, float) and value.is_integer())
            if value is not None and not whole:
                raise ValidationFailedError(
                    f'{name} must be a whole number or left out',
                    details={'field': name, 'received': type(value).__name__})
        key = body.get('idempotency_key')
        if key is not None and not isinstance(key, str):
            raise ValidationFailedError(
                'idempotency_key must be text or left out', details={
                    'field': 'idempotency_key', 'received': type(key).__name__})

    def _said(result):
        """DP-9458. The answer, its long lists in short unless asked for."""
        answer = result.to_dict()
        return answer if _DETAIL.get() else brief(answer)

    def rest_command(operation, case_id, parameters, *, scope='case', body=None):
        body = body or {}
        parameters = dict(_object_parameters(parameters))
        # No operation has a parameter of this name: it is about the answer.
        detail = parameters.pop('detail', body.get('detail'))
        if detail is not None and not isinstance(detail, bool):
            raise ValidationFailedError(
                'detail must be true, false or left out', details={
                    'field': 'detail', 'received': type(detail).__name__})
        _DETAIL.set(bool(detail))
        _envelope(body, parameters)
        _written_inside_the_roots(operation, parameters)
        return Command(
            operation=operation, case_id=case_id, parameters=parameters or {}, scope=scope,
            actor=Actor(actor_id, ActorKind.API_CLIENT), source=CommandSource.REST,
            expected_revision=body.get('expected_revision'),
            idempotency_key=body.get('idempotency_key'),
            command_id=body.get('command_id') or str(uuid4()),
            correlation_id=body.get('correlation_id'),
            authorization=body.get('authorization'),
            unshown=_UNSHOWN.get())

    @app.exception_handler(FacadeError)
    async def facade_error(_request, error: FacadeError):
        status = 409 if error.code in _CONFLICT_CODES else (
            403 if error.code in _AUTH_CODES else 400)
        said = error.to_dict()
        return JSONResponse(status_code=status, content={
            'error': said if _DETAIL.get() else brief(said)})

    # DP-6080. An operation handed a parameter it cannot read (a missing key, a
    # value of the wrong type) answered a bare 500 with no code. It is the
    # caller's input, so it is a coded 400 that names what was wrong; the
    # traceback stays in the log for the cases that are a defect after all.
    def _bad_parameters(_request, error: Exception):
        logger.warning('operation refused its parameters', exc_info=error)
        what = (f'missing parameter {error.args[0]!r}' if isinstance(error, KeyError) and error.args
                else (str(error) or type(error).__name__))
        return JSONResponse(status_code=400, content={'error': {
            'code': 'validation_failed', 'message': what,
            'details': {'exception': type(error).__name__}}})

    for _kind in (KeyError, TypeError, ValueError):
        app.add_exception_handler(_kind, _bad_parameters)

    # DP-7289. A path that is not there, or may not be read, is the caller's
    # input too, and so is one that is taken or whose name cannot be used
    # (DP-7444). Any other OSError (a full disk) stays a 500, with its text.
    def _bad_path(code, status=400):
        def answer(_request, error: OSError):
            logger.warning('operation could not use a path', exc_info=error)
            path = error.filename
            what = error.strerror or str(error) or type(error).__name__
            return JSONResponse(status_code=status, content={'error': {
                'code': code, 'message': f'{what}: {path}' if path else what,
                'details': {'path': None if path is None else str(path),
                            'exception': type(error).__name__}}})
        return answer

    app.add_exception_handler(FileNotFoundError, _bad_path('path_not_found'))
    for _kind in (PermissionError, NotADirectoryError, IsADirectoryError):
        app.add_exception_handler(_kind, _bad_path('path_not_accessible'))
    app.add_exception_handler(FileExistsError, _bad_path('already_exists'))
    _bad_name = _bad_path('path_not_accessible')
    _other_io = _bad_path('io_error', 500)

    @app.exception_handler(OSError)
    def _any_os_error(request, error: OSError):
        named = (error.errno in _BAD_NAME_ERRNO
                 or getattr(error, 'winerror', None) in _BAD_NAME_WINERROR)
        return (_bad_name if named else _other_io)(request, error)

    # DP-7444. What nothing above knows is a defect: a 500, but one that says
    # what went wrong. The server still logs its traceback.
    @app.exception_handler(Exception)
    def _internal_error(_request, error: Exception):
        return JSONResponse(status_code=500, content={'error': {
            'code': 'internal_error',
            'message': str(error) or type(error).__name__,
            'details': {'exception': type(error).__name__}}})

    # ---- events WebSocket (registered first so nothing shadows it) -------- #

    async def _client_left(websocket) -> None:
        """DP-7315. Ends when the client has: by a close frame, by hanging up,
        or by not answering the server's ping. What it says is not read."""
        while (await websocket.receive())['type'] != 'websocket.disconnect':
            pass

    async def _event_stream(websocket):
        case_id = websocket.path_params['case_id']
        params = websocket.query_params
        try:
            cursor = int(params.get('after_sequence', 0))
        except (TypeError, ValueError):
            cursor = 0
        value = _bearer(websocket.headers.get('authorization'))
        if client_trust is not None or bearer_token is not None:
            # DP-6565. Only the ``Authorization: Bearer`` header opens the
            # stream. A token in the ``?token=`` query is not read: URLs are
            # logged (proxies, access logs, crash reports), headers are not.
            # No client of this API used the query (checked 2026-11-30).
            if not _granted(value):
                await websocket.close(code=4401)
                return
        await websocket.accept()
        left = None
        try:
            session = guard(case_id)
            left = asyncio.ensure_future(_client_left(websocket))
            # DP-7290. Who listens, and to what, is asked again before every
            # event: the session token may have expired or been revoked, and
            # the case may have closed (another one under its id is not it).
            seen = None
            while True:
                items, latest = [], session.event_sequence
                if latest != seen:      # an idle case is not read at all
                    items = await session.read_events_after(cursor, limit=1000)
                closed = facade._cases.get(case_id) is not session
                if closed:
                    items += session.closing_events(
                        items[-1]['sequence'] if items else cursor)
                for item in items or (None,):
                    if left.done():
                        return
                    if not _still_granted(value):
                        await websocket.close(code=4401)
                        return
                    if item is not None:
                        cursor = item['sequence']
                        await websocket.send_json(item)
                if closed:
                    raise CaseNotFoundError('the case was closed', details={
                        'case_id': case_id})
                if len(items) < 1000:
                    seen = latest
                await asyncio.wait((left,), timeout=0.05)
        except WebSocketDisconnect:
            return
        except FacadeError as error:
            try:
                if left is None or not left.done():
                    await websocket.send_json({'error': error.to_dict()})
                if left is None or not left.done():
                    await websocket.close(code=4409)
            except WebSocketDisconnect:
                return
        finally:
            if left is not None:
                left.cancel()
                await asyncio.gather(left, return_exceptions=True)

    app.add_websocket_route('/api/v1/cases/{case_id}/events/stream', _event_stream)

    # ---- discovery ------------------------------------------------------- #

    @app.get('/health')
    async def health():
        return {'status': 'ok', 'signed_clients_only': client_trust is not None,
                'ready': starting is None or starting.ready,
                'doing': '' if starting is None else starting.doing}

    # ---- the signed handshake ---------------------------------------------- #

    @app.get('/api/v1/handshake')
    async def handshake_challenge(_auth=Depends(authenticate_pairing)):
        if client_trust is None:
            return {'required': False}
        from foammesh.support.client_trust import TooManyChallenges
        try:
            return {'required': True, **client_trust.challenge()}
        except TooManyChallenges as busy:
            # DP-6565: outstanding challenges are capped.
            raise HTTPException(status_code=429, detail={
                'code': 'too_many_challenges', 'message': str(busy)}) from None

    @app.post('/api/v1/handshake')
    async def handshake_answer(body: dict, _auth=Depends(authenticate_pairing)):
        if client_trust is None:
            return {'required': False, 'session_token': bearer_token}
        session = client_trust.answer(body.get('challenge'), body.get('key_id'),
                                      body.get('signature'))
        if session is None:
            raise HTTPException(status_code=403, detail={
                'code': 'client_not_trusted',
                'message': "the signature is not a trusted key's, or the challenge "
                           'expired or was spent; ask for a new one'})
        return {'required': True, 'session_token': session}

    @app.get('/api/v1/system/capabilities')
    async def capabilities(_auth=Depends(authenticate)):
        return {'api_version': 'v1', 'lifecycle': lifecycle,
                'operations': [d['operation'] for d in facade.describe_operations()['operations']],
                'field_count': len(facade.fields)}

    @app.get('/api/v1/fields')
    async def fields(_auth=Depends(authenticate)):
        return facade.describe_fields()

    @app.get('/api/v1/operations')
    async def operations(_auth=Depends(authenticate)):
        return {**facade.describe_operations(),
                'every_operation_takes': {'detail': DETAIL_HELP}}

    @app.get('/api/v1/openapi.json')
    async def openapi(_auth=Depends(authenticate)):
        return facade.openapi()

    @app.get('/api/v1/sessions/current')
    async def current_sessions(_auth=Depends(authenticate)):
        return {'sessions': [
            {'case_id': cid, 'session_id': s.session_id, 'case_path': str(s.case_path),
             'read_only': s.read_only, 'revisions': s.revisions.to_dict()}
            for cid, s in facade._cases.items() if session_allowed(s)]}

    # ---- application scope ----------------------------------------------- #

    @app.get('/api/v1/application/snapshot')
    async def application_snapshot(_auth=Depends(authenticate)):
        return facade.application.snapshot()

    @app.post('/api/v1/application/operations/{operation_id}:execute')
    async def application_execute(operation_id: str, body: dict, _auth=Depends(authenticate)):
        return (await facade.execute(rest_command(
            operation_id, '', body.get('parameters'), scope='application', body=body))).to_dict()

    # ---- case lifecycle -------------------------------------------------- #

    def _require_lifecycle():
        if not lifecycle:
            raise SecurityPolicyError('case lifecycle is disabled on this transport')

    @app.post('/api/v1/cases:create')
    async def create_case(body: dict, _auth=Depends(authenticate)):
        _require_lifecycle()
        path = body.get('path')
        if not path or not path_allowed(path):
            raise SecurityPolicyError('path is missing or outside the configured roots')
        # Plan 54 R1. A case is made with its mesher and target. Both are
        # optional: left out, the pair is OpenFOAM + snappyHexMesh, and one
        # given alone decides the other (SU2 gives Gmsh).
        from foammesh.core.case import route as case_route
        try:
            route = case_route.resolve(body.get('engine_id'),
                                       body.get('target_solver'))
        except ValueError as error:
            raise ValidationFailedError(str(error), details={
                'engine_id': body.get('engine_id'),
                'target_solver': body.get('target_solver')}) from error
        # DP-7645. The preset of a new project, as on the Get started box.
        from foammesh.core.presets import PRESETS
        preset = body.get('physics_preset') or 'none'
        if str(preset) not in ('none', *PRESETS):
            raise ValidationFailedError(
                f'physics_preset is one of: none, {", ".join(PRESETS)}',
                details={'physics_preset': preset})
        # A case already open here is answered as it is (DP-7279).
        held = facade._open_session(path)                    # noqa: SLF001
        session = facade.create_case(
            path, engine_id=route.engine_id,
            target_solver=route.target_solver)
        if preset == 'none' or session is held:
            return facade.snapshot(session.case_id)
        filled = await _fill_preset(session, preset)
        return {**facade.snapshot(session.case_id), 'physics_preset': filled}

    async def _fill_preset(session, preset) -> dict:
        """Store *preset* and fill its settings in, as Apply preset does."""
        from foammesh.core.facade.field_adapters import read_value
        from foammesh.core.mesh.fluid_domain import own_fluid
        from foammesh.core.presets import (plan_for_case, read_filled,
                                          remember_filled)

        def patch(values):
            return facade.execute(rest_command(
                'configuration.patch', session.case_id, {'patch': values}))

        def read(ids):
            configuration = session.configuration()
            return {field_id: read_value(
                configuration, facade.fields.get(field_id).storage_path)
                for field_id in ids}
        answer = {'preset': preset, 'filled': {}, 'refusal': ''}
        try:
            await patch({'mesh.physics_preset': preset})
            plan = plan_for_case(
                preset, read,
                lambda field_id: facade.fields.get(field_id).default,
                read_filled(session.case_path),
                own_fluid(session.configuration()))
            if plan.fill:
                await patch(dict(plan.fill))
                remember_filled(session.case_path, plan.fill)
            answer['filled'] = dict(plan.fill)
        except FacadeError as error:
            # The case is made all the same, and the answer says why.
            answer['refusal'] = str(error)
        return answer

    @app.post('/api/v1/cases:open')
    async def open_case(body: dict, _auth=Depends(authenticate)):
        _require_lifecycle()
        path = body.get('path')
        if not path or not path_allowed(path):
            raise SecurityPolicyError('path is missing or outside the configured roots')
        # DP-7759. What the window asks a person about work a stopped session
        # left: ``leftover`` is recover or discard.
        # DP-9139. The answers to a file somebody else has open.
        how = {name: body.get(name, False)
               for name in ('read_only', 'take_over')}
        for name, value in how.items():
            if not isinstance(value, bool):
                raise ValidationFailedError(f'{name} is true or false',
                                            details={name: value})
        session = facade.open_case(path, leftover=body.get('leftover'), **how)
        answer = facade.snapshot(session.case_id)
        if session.left_work is not None:
            answer = {**answer, 'left_work': session.left_work}
        return answer

    @app.post('/api/v1/cases/{case_id}:save')
    async def save_case(case_id: str, _auth=Depends(authenticate)):
        guard(case_id)
        return (await facade.execute(rest_command('case.save', case_id, {}))).to_dict()

    @app.post('/api/v1/cases/{case_id}:close')
    async def close_case(case_id: str, body: dict | None = Body(default=None),
                         _auth=Depends(authenticate)):
        session = guard(case_id)
        # DP-7281: read and checked for both hosts; the headless one saved
        # the case whatever it was sent.
        save = (body or {}).get('save')
        if save is not None and not isinstance(save, bool):
            raise ValidationFailedError('save is true, false or left out',
                                        details={'save': save})
        # DP-7756. What the window asks of a person during a run: without an
        # answer the case stays open, and the refusal says what runs.
        cancel_run = (body or {}).get('cancel_run', False)
        if not isinstance(cancel_run, bool):
            raise ValidationFailedError('cancel_run is true, false or left out',
                                        details={'cancel_run': cancel_run})
        if lifecycle:
            from foammesh.core.facade import case_closing
            await case_closing.close_case(
                facade, case_id, save=save is not False, cancel_run=cancel_run)
            return {'closed': case_id}
        # DP-2764 (user, 2026-10-20). On the window's API a signed client may
        # close the case the window has open, as the window's own close does:
        # unsaved changes ask the person (*Save changed*), unless ``save``
        # answers it as the dialog's Ok (true) or Discard (false). Nothing
        # here opens a case or reaches any case but the window's.
        closer = getattr(session.presentation_renderer, 'close_case', None)
        if client_trust is None or session.presentation is None or not callable(closer):
            _require_lifecycle()
        return await closer(save=save, **(
            {'cancel_run': True} if cancel_run else {}))

    # ---- case queries + commands ----------------------------------------- #

    @app.get('/api/v1/cases/{case_id}/snapshot')
    async def snapshot(case_id: str, _auth=Depends(authenticate)):
        session = guard(case_id)
        return Response(content=await session.snapshot_json(), media_type='application/json')

    @app.get('/api/v1/cases/{case_id}/fields/{field_id}')
    async def field(case_id: str, field_id: str, _auth=Depends(authenticate)):
        guard(case_id)
        return facade.field(case_id, field_id)

    @app.post('/api/v1/cases/{case_id}/operations/{operation_id}:execute')
    async def execute_operation(case_id: str, operation_id: str, body: dict,
                                _auth=Depends(authenticate)):
        guard(case_id)
        return _said(await facade.execute(rest_command(
            operation_id, case_id, body.get('parameters'), body=body)))

    @app.post('/api/v1/cases/{case_id}/commands')
    async def command(case_id: str, body: dict, _auth=Depends(authenticate)):
        guard(case_id)
        operation = body.get('operation')
        if not isinstance(operation, str):
            raise ValidationFailedError('operation must be a string')
        return _said(await facade.execute(rest_command(
            operation, case_id, body.get('parameters'), body=body)))

    @app.get('/api/v1/cases/{case_id}/history')
    async def history(case_id: str, limit: int = Query(200, ge=1, le=5000),
                      _auth=Depends(authenticate)):
        guard(case_id)
        return await facade.history(case_id, limit=limit)

    @app.get('/api/v1/cases/{case_id}/artifacts')
    async def artifacts(case_id: str, limit: int = Query(200, ge=1, le=5000),
                        _auth=Depends(authenticate)):
        guard(case_id)
        # DP-6467: up to 10,000 journal rows, read off the serving thread.
        return await asyncio.to_thread(facade.artifacts, case_id, limit=limit)

    # ---- events (replayable + WS) ---------------------------------------- #

    @app.get('/api/v1/cases/{case_id}/events')
    async def events(case_id: str, after_sequence: int = Query(0, ge=0),
                     limit: int = Query(1000, ge=1, le=1000), _auth=Depends(authenticate)):
        session = guard(case_id)
        # DP-6467: the journal is read off the serving thread.
        return {'events': await session.read_events_after(after_sequence, limit=limit)}

    # ---- optional extensions (DP-6579) -------------------------------- #
    # Routes an optional package adds to the facade it extends. A FoamMesh
    # build ships none (``foammesh.core.facade.facade.OPTIONAL_EXTENSIONS``).

    route_mounts = tuple(getattr(facade, 'route_mounts', ()))
    if route_mounts:
        from types import SimpleNamespace
        routes = SimpleNamespace(guard=guard, authenticate=authenticate,
                                 actor_id=actor_id, object_parameters=_object_parameters)
        for mount in route_mounts:
            mount(app, routes)

    # ---- jobs ------------------------------------------------------------ #

    @app.get('/api/v1/cases/{case_id}/jobs/{job_id}')
    async def job(case_id: str, job_id: str, _auth=Depends(authenticate)):
        session = guard(case_id)
        found = facade.slice_operations.job(job_id)
        if found.get('status') != 'not_found':
            return found
        # DP-2855/2856. A job the case's job manager ran, or a mesh run by
        # its run id (the id a snappy run answers as its job id).
        from foammesh.core.facade import window_text
        record = await asyncio.to_thread(window_text.job_record, session, job_id)
        return record if record is not None else found

    @app.post('/api/v1/cases/{case_id}/jobs/{job_id}:cancel')
    async def cancel_job(case_id: str, job_id: str, _auth=Depends(authenticate)):
        guard(case_id)
        return (await facade.execute(rest_command(
            'job.cancel', case_id, {'job_id': job_id}))).to_dict()

    @app.get('/api/v1/cases/{case_id}/jobs/{job_id}/log')
    async def job_log(case_id: str, job_id: str, tail_lines: int = 200,
                      offset: int | None = None, _auth=Depends(authenticate)):
        """DP-2763. A job's log: its last lines, or the bytes after ``offset``."""
        from foammesh.core.facade import window_text
        return window_text.job_log(guard(case_id), job_id,
                                   tail_lines=tail_lines, offset=offset)

    # ---- what the window said -------------------------------------------- #

    @app.get('/api/v1/cases/{case_id}/console')
    async def console(case_id: str, after_line: int = 0, limit: int = 500,
                      min_level: str = 'info', _auth=Depends(authenticate)):
        """DP-2762. The Console panel's lines after ``after_line``."""
        from foammesh.core.facade import window_text
        return window_text.console(guard(case_id), after_line=after_line,
                                   limit=limit, min_level=min_level)

    @app.get('/api/v1/cases/{case_id}/status')
    async def status_text(case_id: str, after: int = 0, _auth=Depends(authenticate)):
        """DP-2762. The status line, its recent messages, the viewport's
        notices and the run status strip."""
        from foammesh.core.facade import window_text
        return window_text.status(guard(case_id), after=after)

    # ---- presentation ---------------------------------------------------- #

    @app.get('/api/v1/cases/{case_id}/presentation/snapshot')
    async def presentation_snapshot(case_id: str, _auth=Depends(authenticate)):
        return guard(case_id).presentation_snapshot()

    @app.post('/api/v1/cases/{case_id}/presentation/operations/{operation_id}:execute')
    async def presentation_execute(case_id: str, operation_id: str, body: dict,
                                   _auth=Depends(authenticate)):
        guard(case_id)
        return _said(await facade.execute(rest_command(
            operation_id, case_id, body.get('parameters'), scope='presentation', body=body)))

    @app.get('/api/v1/cases/{case_id}/metrics')
    async def metrics(case_id: str, _auth=Depends(authenticate)):
        return guard(case_id).monitor.snapshot()

    return app


def _server(app, **options):
    """A server that closes the cases of *app* when it is told to stop.

    DP-7759. uvicorn waits for the open requests before it ends the app, and
    a request that waits for a mesh run may take hours: the cases are closed,
    and their runs stopped, first. A second Ctrl+C waits for nothing.
    """
    import uvicorn

    from foammesh.core.facade import case_closing

    class Server(uvicorn.Server):
        async def shutdown(self, sockets=None):
            await case_closing.close_all(app.state.facade,
                                         hurry=lambda: self.force_exit)
            await super().shutdown(sockets=sockets)

    return Server(uvicorn.Config(app, **options))


def run_server(app, **options) -> None:
    """Serve *app* until Ctrl+C or a stop signal."""
    server = _server(app, **options)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(3)


async def serve(facade: FoamMeshFacade, *, host: str = '127.0.0.1', port: int = 8000,
                token: str | None = None, allowed_case_roots=()):  # pragma: no cover
    """Host the versioned facade app headlessly (``foammesh serve``)."""
    from foammesh.support.client_trust import ClientTrust
    app = create_facade_app(facade, token=token, allowed_case_roots=allowed_case_roots,
                            lifecycle=True, title='FoamMesh headless API v1',
                            client_trust=ClientTrust.erevnaa())
    # DP-6495: no log_config, so uvicorn leaves the process's log handlers open.
    server = _server(app, host=host, port=port, log_level='warning', log_config=None)
    await server.serve()
