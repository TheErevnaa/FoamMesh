"""AF5 CLI as a thin facade client.

These subcommands open a persistent :class:`CaseSession` through the shared
:class:`FoamMeshFacade` and execute the identical facade commands that REST and
the GUI use, so ``foammesh field-set`` / ``op`` / ``snapshot`` / ``history`` are
contract-equivalent to the REST and in-process Python paths (§8 parity). No
command touches ``ProjectState`` or an OpenFOAM utility directly.
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import json
import sys
from contextvars import ContextVar
from pathlib import Path

from foammesh.core.facade import (
    Actor, ActorKind, CasePathNotFoundError, CaseSession, Command,
    CommandSource, FacadeError,
    FoamMeshFacade, ValidationFailedError)
from foammesh.core.facade import left_work
from foammesh.core.facade.operations import OperationKind
from foammesh.core.facade.refusals import refusal_of


def _coerce(raw: str):
    """Interpret a CLI value: JSON if it parses, else the literal string."""
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


#: DP-7450. The operations a new case can begin with. For any other one a
#: folder that is not there is a mistyped name, not a case to make.
_BEGINS_A_CASE = frozenset({
    'configuration.patch', 'geometry.import', 'geometry.import_foamcad',
    'gmsh.model.open', 'mesh.engine.select', 'mesh.import.converter',
    'mesh.import.foammesh', 'mesh.import.native', 'mesh.target_solver.set'})


def require_folder(path) -> None:
    """Refuse a case folder that does not exist, by its name."""
    if not Path(path).exists():
        raise CasePathNotFoundError(f'There is no folder {path}', details={
            'path': str(path)})


#: DP-9500. How the command being run opens its case: ``--read-only`` and
#: ``--take-over``, set by :func:`refusing` for whatever opens it.
_HOW: ContextVar[dict] = ContextVar('foammesh_cli_opens', default={})


def _asked(args) -> dict:
    return {name: True for name in ('read_only', 'take_over')
            if getattr(args, name, False)}


def _open(path, operation: str = '', leftover: str | None = None):
    """Open the case at ``path`` as the command line asked for it.

    DP-9500. With ``--read-only`` the session is read-only as a case somebody
    else has open is, so every operation that would write is refused by the
    same rule (:mod:`foammesh.core.facade.read_only`).
    """
    from foammesh.core.case.project_files import is_project_file_path
    how = _HOW.get()
    read_only = bool(how.get('read_only'))
    if read_only and leftover == left_work.RECOVER:
        raise ValidationFailedError(
            '--leftover recover saves the recovered work, so it cannot be '
            'used with --read-only')
    if how.get('take_over') and not is_project_file_path(path):
        raise ValidationFailedError(
            '--take-over is for a project file (.foammesh); '
            f'{path} is a case folder')
    facade, session = _open_as(path, operation, leftover, **how)
    if read_only and not session.read_only:
        session.read_only = True
        session.read_only_reason = _READ_ONLY
    return facade, session


_READ_ONLY = 'it was opened with --read-only'


def _close(facade, session, *, save: bool) -> None:
    facade.detach(session.case_id, save=save and not session.read_only)


def _open_as(path, operation: str = '', leftover: str | None = None,
             **how):
    """Open the case at ``path``, creating a configuration if it has none.

    A folder that is not there is made only for an ``operation`` a case can
    begin with.

    The question asked here has to be the one :meth:`CaseSession.open` asks,
    which is whether the configuration *file* is there. It used to ask whether
    the `foammesh` *directory* was there, and a case that carries the sidecar
    directory without a configuration in it -- a case whose history was
    written before its first save, which is what the shipped `single_hex`
    fixture is -- answered "yes, it exists" here and "no, it does not" one
    call later, so every CLI verb on such a case died with a FileNotFoundError
    naming a file the CLI had just decided not to create.

    DP-7759. *leftover* answers for unsaved work a stopped session left
    (``recover`` or ``discard``). What is recovered is saved: this command is
    the whole session.
    """
    facade = FoamMeshFacade()
    if leftover is not None:
        session = _open_leftover(facade, path, left_work.checked(leftover),
                                 **how)
        return facade, session
    case_path = Path(path)
    from foammesh.core.case.project_files import is_project_file_path
    if is_project_file_path(case_path):
        session = facade.open_case(case_path, **how)
        for warning in session.warnings():                      # DP-7797
            print(f'warning: {warning}', file=sys.stderr)
        return facade, session
    read_only = bool(how.get('read_only'))
    if (read_only or operation not in _BEGINS_A_CASE
            and not operation.endswith('.create')):
        require_folder(case_path)
    from foammesh.db.configurations import FILE_NAME
    configured = ((case_path / 'foammesh' / FILE_NAME).is_file()
                  or (case_path / FILE_NAME).is_file())
    from foammesh.core.facade.session import case_path_errors
    create = not configured and not read_only
    with case_path_errors(case_path, create=create):
        session = CaseSession.open(
            case_path, create=create,
            read_only=_READ_ONLY if read_only else None)
    facade.attach(session)
    if not session.read_only:
        facade.settle_ended_run(session)                        # DP-8947
    return facade, session


def _open_leftover(facade, path, leftover: str, **how):
    from foammesh.core.case import project_files
    if not project_files.is_project_file_path(path):
        require_folder(path)
    session = facade.open_case(path, leftover=leftover, **how)
    note = session.left_work or {}
    try:
        if note.get('state') == 'recovered' and (
                not project_files.is_project_file_path(path)
                or note.pop('not_saved', None)):
            # The command ends with its case closed: the work is kept now.
            session.save_state()
            held = project_files.session_for(session.case_path)
            if held is not None:
                held.save(include_mesh=True)
    except BaseException:
        facade.detach(session.case_id, save=False, close_file=False,
                      keep_unsaved=True)
        project_files.close_file(session.case_path, save=False, remove=False)
        raise
    print(json.dumps({'left_work': note or None}, sort_keys=True),
          file=sys.stderr)
    return session


def _cli_command(session, operation, parameters, *, scope='case'):
    return Command(operation, session.case_id if scope != 'application' else '',
                   parameters, Actor('cli-user', ActorKind.CLI), CommandSource.CLI, scope=scope)


def _emit(payload) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _answer(result) -> int:
    """Print an operation's result; the exit code says whether it was done."""
    _emit(result.to_dict())
    return 0 if result.status == 'accepted' else 1


def say_refusal(refusal) -> None:
    """``error: code: reason`` on stderr, then the details."""
    said = refusal.message
    for name, option in (('read_only', '--read-only'),
                         ('take_over', '--take-over')):
        said = said.replace(f'{name} set to true', option)
    details = refusal.details
    print(f'error: {details.get("error") or refusal.code}: {said}',
          file=sys.stderr)
    if details:
        print(json.dumps(details, sort_keys=True, default=str),
              file=sys.stderr)


def refusing(command):
    """DP-7287. A refusal says what it is -- ``error: code: reason`` -- then
    its details, and exits with 2, so a script can tell it from a failure.
    DP-9552: so is a wrong value or path, as the local API answers it."""
    @functools.wraps(command)
    def run(args) -> int:
        asked = _HOW.set(_asked(args))
        try:
            return command(args)
        except Exception as error:                          # noqa: BLE001
            refusal = refusal_of(error)
            if refusal is None:
                raise                       # a defect: with its traceback
            say_refusal(refusal)
            return 2 if refusal.callers else 1
        finally:
            _HOW.reset(asked)
    return run


async def _with_its_checks(facade, session, command):
    """DP-8969. A whole run ends when the checks it started have ended: they
    end with this program, and Export stayed locked over a good mesh."""
    from foammesh.core.facade.typed_values import WHOLE_RUNS

    result = await facade.execute(command)
    task_state = (getattr(result, 'payload', None) or {}).get('task_state')
    if command.operation in WHOLE_RUNS or (
            isinstance(task_state, dict) and task_state.get('checking')):
        tasks = facade.domain.check_tasks_in_flight(session)
        if tasks:
            await asyncio.wait(tasks)
    return result


def execute_case_operation(case, operation: str, parameters: dict | None = None,
                           leftover: str | None = None):
    """Execute one semantic operation through a short-lived CLI session."""
    facade, session = _open(case, operation, leftover)
    try:
        return asyncio.run(_with_its_checks(
            facade, session, _cli_command(session, operation,
                                          parameters or {})))
    finally:
        # DP-7231. A command that only reads leaves the case file alone.
        _close(facade, session, save=facade.operation_kind(operation)
               is not OperationKind.QUERY)


@refusing
def cmd_field_get(args) -> int:
    facade, session = _open(args.case, leftover=getattr(args, 'leftover', None))
    try:
        _emit(facade.field(session.case_id, args.field))
    finally:
        _close(facade, session, save=False)     # DP-7231: only read
    return 0


@refusing
def cmd_field_set(args) -> int:
    facade, session = _open(args.case, 'configuration.patch', getattr(args, 'leftover', None))
    try:
        patch = {args.field: _coerce(args.value)}
        result = asyncio.run(facade.execute(
            _cli_command(session, 'configuration.patch', {'patch': patch})))
        code = _answer(result)
    finally:
        _close(facade, session, save=True)
    return code


@refusing
def cmd_op(args) -> int:
    parameters = _coerce(args.parameters) if args.parameters else {}
    if not isinstance(parameters, dict):
        raise ValidationFailedError(
            '--parameters must be a JSON object, e.g. \'{"count": 2}\'')
    return _answer(execute_case_operation(
        args.case, args.operation, parameters, getattr(args, 'leftover', None)))


@refusing
def cmd_fluid_regions(args) -> int:
    """Plan 36 RP7: detect the fluid spaces, then write the chosen ones.

    ``fluid-regions detect CASE --count 2 [--external]`` prints what
    ``geometry.fluid_regions.detect`` returns -- the JSON the facade hands the
    GUI, including its ``detection_id`` -- and ``fluid-regions apply CASE
    --ids 2,3 --detection-id ID`` writes those spaces' seeds as regions in one
    undoable change. The id binds the ids to that detection: an apply after
    the geometry or the box changed is refused as ``detection_stale``
    (Plan 36 RP13 #3).
    """
    parameters = {}
    if args.external:
        parameters['external'] = True
    if args.resolution is not None:
        parameters['resolution'] = args.resolution
    if args.action == 'detect':
        parameters['count'] = args.count
        operation = 'geometry.fluid_regions.detect'
    else:
        if not args.ids:
            raise SystemExit('fluid-regions apply needs --ids, e.g. --ids 2,3')
        parameters['ids'] = [int(value) for value in args.ids.split(',')
                             if value.strip()]
        if args.detection_id:
            parameters['detection_id'] = args.detection_id
        if args.type:
            parameters['type'] = args.type
        if args.replace:
            parameters['replace'] = True
        operation = 'geometry.fluid_regions.apply'
    # RP13 #3: a refusal is ``error: detection_stale``, then why.
    return _answer(execute_case_operation(args.case, operation, parameters))


@refusing
def cmd_snapshot(args) -> int:
    facade, session = _open(args.case, leftover=getattr(args, 'leftover', None))
    try:
        _emit(facade.snapshot(session.case_id))
    finally:
        _close(facade, session, save=False)     # DP-7231: only read
    return 0


@refusing
def cmd_history(args) -> int:
    facade, session = _open(args.case, leftover=getattr(args, 'leftover', None))
    try:
        _emit(asyncio.run(facade.history(session.case_id, limit=args.limit)))
    finally:
        _close(facade, session, save=False)     # DP-7231: only read
    return 0


def cmd_operations(args) -> int:
    _emit(FoamMeshFacade().describe_operations())
    return 0


def add_opening_options(parser: argparse.ArgumentParser) -> None:
    """DP-9500. ``--read-only`` and ``--take-over`` for every command under
    *parser* that opens a case."""
    for action in parser._actions:                           # noqa: SLF001
        if isinstance(action, argparse._SubParsersAction):   # noqa: SLF001
            for name, command in action.choices.items():
                if name != 'stages':        # reads the kept snapshots only
                    add_opening_options(command)
            return
    if not any(action.dest == 'case' for action in parser._actions):
        return
    parser.add_argument(                                        # DP-9139
        '--read-only', action='store_true', dest='read_only',
        help='read the case without changing it, also a project file '
             'somebody else has open; a command that would change it is '
             'refused')
    parser.add_argument(
        '--take-over', action='store_true', dest='take_over',
        help='open a project file that another PC left open')


def add_facade_commands(sub: argparse._SubParsersAction) -> None:
    """Register the facade-client subcommands on the CLI parser."""
    fg = sub.add_parser('field-get', help='read a semantic field value from a case')
    fg.add_argument('case'); fg.add_argument('field')
    fg.set_defaults(func=cmd_field_get)

    fs = sub.add_parser('field-set', help='set a semantic field via configuration.patch')
    fs.add_argument('case'); fs.add_argument('field'); fs.add_argument('value')
    fs.set_defaults(func=cmd_field_set)

    op = sub.add_parser('op', help='execute any registered facade operation')
    op.add_argument('case'); op.add_argument('operation')
    op.add_argument('--parameters', help='JSON parameters object', default=None)
    op.set_defaults(func=cmd_op)

    fr = sub.add_parser(
        'fluid-regions',
        help='detect the fluid spaces of a case and create regions in them')
    fr.add_argument('action', choices=('detect', 'apply'))
    fr.add_argument('case')
    fr.add_argument('--count', type=int, default=1,
                    help='how many fluid regions are wanted (detect)')
    fr.add_argument('--external', action='store_true',
                    help='offer the space outside the geometry first')
    fr.add_argument('--resolution', type=float, default=None,
                    help='voxel size in metres (default: half a base cell)')
    fr.add_argument('--ids', default=None,
                    help='comma-separated space ids to create regions in (apply)')
    fr.add_argument('--detection-id', default=None,
                    help='the detection_id detect printed; binds --ids to '
                         'that detection (apply)')
    fr.add_argument('--type', choices=('fluid', 'solid'), default=None,
                    help='region type for apply (default fluid)')
    fr.add_argument('--replace', action='store_true',
                    help='replace the existing regions of the type applied '
                         '(apply; default adds to them)')
    fr.set_defaults(func=cmd_fluid_regions)

    sn = sub.add_parser('snapshot', help='print the facade snapshot for a case')
    sn.add_argument('case'); sn.set_defaults(func=cmd_snapshot)

    hi = sub.add_parser('facade-history', help='transaction history via the facade')
    hi.add_argument('case'); hi.add_argument('--limit', type=int, default=200)
    hi.set_defaults(func=cmd_history)

    for parser in (fg, fs, op, sn, hi):
        parser.add_argument(
            '--leftover', choices=left_work.CHOICES, default=None,
            help='what to do with unsaved work an earlier session left in '
                 'the case: recover and save it, or discard it')

    ops = sub.add_parser('operations', help='list registered facade operations')
    ops.set_defaults(func=cmd_operations)
