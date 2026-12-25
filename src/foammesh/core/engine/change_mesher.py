"""Plan 54 R4. Change mesher…: where the change lands and what it says.

``mesh.engine.select`` is the change itself (``core/engine/selection.py``:
previewed, reversible, the shared state kept). This module adds what
section 5 of the plan asks of it:

* **where it lands** (:func:`resolve`): in a project (Plan 53) the change is
  made in the next version, ``<project>/FoamMesh/<model>-vN+1``, so the
  version left behind keeps its mesh; "Change here" changes the open version.
  An untitled case, and a case outside a project, has no version, so there
  the change is always made here;
* **the version** (:func:`make_version`): the open case copied to the next
  version folder and its project recorded, the same copy Save case as makes
  (``case.copy`` and ``core.case.project.record_project``);
* **the FoamCAD model** (:func:`foamcad_file`): the ``.foamcad`` a case was
  made from, looked for where the case recorded it, then in the project
  folder and its ``FoamCAD`` sibling, so the geometry for the other mesher
  is loaded from the same file and the person is asked for it only when it
  has moved (Q4);
* **the preview text** (:func:`preview_lines`): what carries over, what is
  made again, and where the change lands, in the words the window shows;
* **the window's sequence** (:func:`change`): preview, question, change,
  ask for a moved file, open the version made. The window gives it its own
  ``run``, question and file chooser, so nothing here imports Qt.

Nothing here writes outside the next version folder, and no view writes a
file (AF8): the copy is made by the operation, in this module.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from foammesh.core.naming import humanise_option

#: The meshers a case can have. Their names are the one rule's (DP-226).
MESHERS = ('snappy', 'gmsh')

#: Refusal codes of ``mesh.engine.select`` that this module names.
NO_VERSION = 'no_version'
PROJECT_UNUSABLE = 'project_unusable'
FILE_MISSING = 'file_missing'

_FOAMCAD_SUBFOLDER = 'FoamCAD'


def target_name(target_solver) -> str:
    from foammesh.core.engine.registry import solver_display_name
    token = str(target_solver or '').strip().lower()
    return (solver_display_name(token) if token and token != 'unselected'
            else 'no target')


def mesher_name(engine_id) -> str:
    token = str(engine_id or '').strip().lower()
    return humanise_option(token) if token in MESHERS else token or 'no mesher'


class ChangeRefused(ValueError):
    """The change cannot land where it was asked to; nothing was written."""

    def __init__(self, message: str, *, code: str, details=None):
        super().__init__(message)
        self.code = code
        self.details = {'error': code, 'code': code, **dict(details or {})}


@dataclass(frozen=True)
class Landing:
    """Where a mesher change lands."""
    #: Whether it is made in a new version (else in the open case).
    new_version: bool
    #: The project folder of the open case, when it is a saved version.
    project: Path | None = None
    #: The open case's own version name, when it is one.
    current: str = ''
    #: The folder of the version the change makes (``new_version`` only).
    path: Path | None = None
    #: Why "Change in a new version" is not offered ('' when it is).
    here_only_reason: str = ''

    @property
    def version(self) -> dict | None:
        """The version the change makes, as ``window.project`` lists one."""
        if self.path is None:
            return None
        return version_row(self.path, self.project)

    def to_dict(self) -> dict:
        return {'new_version': self.new_version,
                'project': str(self.project) if self.project else None,
                'current_version': self.current or None,
                'version': self.version,
                'new_version_available': not self.here_only_reason,
                'here_only_reason': self.here_only_reason}


def version_row(path, project=None) -> dict:
    """``{name, path, model, number, project}`` of the version at *path*."""
    from foammesh.core.case import project as projects
    path = Path(path)
    # Plan 54 Addendum A: a version is a .foammesh file; the working folder
    # the change was made in stands for its file.
    path = projects.version_file(path) or path
    name = path.stem if path.suffix.lower() == projects.VERSION_SUFFIX         else path.name
    parsed = projects.parse_version(name)
    model, number = parsed if parsed is not None else (name, None)
    if project is None:
        project = projects.project_of_version(path)
    return {'name': name, 'path': str(path), 'model': model,
            'number': number,
            'project': str(project) if project is not None else None}


def resolve(case_path, requested=None, *, changed: bool = True,
            current_engine: str = '', dry_run: bool = False) -> Landing:
    """Where a change of the case at *case_path* lands.

    *requested* is the operation's ``new_version``: ``None`` (the default:
    a new version in a project, here otherwise), True or False. A change
    that changes nothing, and the first choice of a case that had no mesher
    (a case made before Plan 54), is made here: there is no mesh of another
    mesher to keep. Raises :class:`ChangeRefused` when a new version is
    asked for (or is the default) and cannot be made; a *dry_run* that left
    the choice open answers "here" with the reason instead, so the preview
    can say why only "Change here" is offered.
    """
    from foammesh.core.case import is_scratch_case
    from foammesh.core.case import project as projects

    case_path = Path(case_path)
    untitled = is_scratch_case(case_path)
    project = None if untitled else projects.project_of_version(case_path)
    own = projects.version_file(case_path) if project is not None else None
    current = own.stem if own is not None else ''
    if untitled:
        reason = ('This case is untitled: it has no version yet, so the '
                  'mesher is changed here.')
    elif project is None:
        reason = ('This case is not a version in a project folder, so the '
                  'mesher is changed here.')
    else:
        reason = ''
    first_choice = str(current_engine or '') not in MESHERS
    if not changed or first_choice or requested is False:
        return Landing(False, project, current, None, reason)
    if project is None:
        if requested is None:
            return Landing(False, None, '', None, reason)
        raise ChangeRefused(
            reason + ' Run the change with new_version false, or save the '
            'case into a project first.', code=NO_VERSION,
            details={'case': str(case_path), 'untitled': untitled})
    unusable = projects.unusable_reason(project)
    if unusable is not None:
        if dry_run and requested is None:
            return Landing(False, project, current, None,
                           f'{unusable} A new version cannot be made there, '
                           'so the mesher is changed here.')
        raise ChangeRefused(
            f'{unusable} The next version cannot be made there, and nothing '
            'was changed. Change the mesher here (new_version false) to '
            'change the open version instead.', code=PROJECT_UNUSABLE,
            details={'project': str(project), 'reason': unusable})
    model = projects.model_of_case(case_path, case_path.name)
    return Landing(True, project, current,
                   projects.next_version(project, model), '')


def make_version(case_path, landing: Landing, *, work_root=None,
                 check=None) -> Path:
    """Copy the case at *case_path* to the version ``landing.path`` and
    record its project; the case folder written. The caller has saved the
    case first.

    Plan 54 Addendum A: ``landing.path`` is the version's ``.foammesh``
    file. The copy is made in that file's working folder, packed into the
    file, and the file is left open here on that folder (the window opens
    it next), so the change is made in an ordinary case folder. *check* is
    asked all along, and raises to stop it (DP-7970)."""
    from foammesh.core.case import copy_case_directory
    from foammesh.core.case import project as projects
    from foammesh.core.case import project_files
    target = Path(landing.path)
    if target.suffix.lower() != projects.VERSION_SUFFIX:
        result = copy_case_directory(case_path, target, check=check)
        written = Path(result.destination)
        projects.record_project(written, landing.project)
        return written
    if work_root is None:
        work_root = _work_root_setting()
    folder = project_files.staging_folder(target, work_root=work_root)
    try:
        result = copy_case_directory(case_path, folder, check=check)
        written = Path(result.destination)
        projects.record_project(written, landing.project)
        session = project_files.create_file(
            target, written, work_root=work_root,
            stop=check, committing=check)
    except BaseException:
        project_files.discard_staging(target, work_root=work_root)
        raise
    return session.working


def _work_root_setting():
    try:
        from foammesh.settings.app_settings import appSettings
        return project_files_root(appSettings.getWorkFolder())
    except Exception:  # noqa: BLE001 - the default root
        return None


def project_files_root(setting):
    from foammesh.core.case import project_files
    return project_files.work_root(setting)


def discard_version(path) -> None:
    """Remove the version a change made and then could not finish, so a
    refused change leaves no version behind and uses up no number: its
    folder, and (Plan 54 Addendum A) its file and working folder."""
    from foammesh.core.case import project_files
    session = project_files.session_for(path)
    if session is not None:
        version = session.path
        try:
            session.close(save=False, remove=True)
        finally:
            try:
                Path(version).unlink()
            except OSError:
                pass
        return
    shutil.rmtree(Path(path), ignore_errors=True)


# --------------------------------------------------------------------------- #
# The FoamCAD model of a case
# --------------------------------------------------------------------------- #

def foamcad_file(case_path, stored: str = '', given=None) -> Path | None:
    """The ``.foamcad`` the case at *case_path* was made from, if it is
    still to be found.

    *given* is a file the caller names (it wins when it is there). Then,
    in this order: where the case recorded it (relative to its project
    folder first, so a project moved whole still finds it, then the
    absolute path: ``core.case.project.foamcad_of_case``); *stored*, the
    path the load wrote into the case's set-up data; and a file of the same
    name in the project folder or its ``FoamCAD`` sibling (Plan 53 C2a).
    ``None`` when it is nowhere: the person is asked for it.
    """
    from foammesh.core.case import project as projects

    if isinstance(given, (str, Path)) and str(given):
        chosen = Path(given)
        return chosen if chosen.is_file() else None
    case_path = Path(case_path)
    try:
        recorded = projects.foamcad_of_case(case_path)
    except Exception:  # noqa: BLE001 - a case with no record names none
        recorded = None
    candidates = [recorded, Path(stored) if stored else None]
    names = [candidate.name for candidate in candidates
             if candidate is not None and candidate.name]
    try:
        project = projects.project_of_case(case_path)
    except Exception:  # noqa: BLE001
        project = None
    if project is not None:
        for name in dict.fromkeys(names):
            candidates.append(Path(project) / name)
            candidates.append(Path(project) / _FOAMCAD_SUBFOLDER / name)
    for candidate in candidates:
        try:
            if candidate is not None and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def foamcad_state(case_path, made: dict | None, given=None) -> dict | None:
    """What the change does with the FoamCAD model, or ``None`` for a case
    that was not made from one. *made* is the ``model`` block of the case's
    set-up data (``foamcad_apply.stored_setup``)."""
    made = made if isinstance(made, dict) else {}
    if not made.get('document'):
        return None
    stored = str(made.get('file') or '')
    found = foamcad_file(case_path, stored, given)
    return {'reload': True, 'model': str(made.get('document') or ''),
            'stored_file': stored,
            'file': str(found) if found is not None else None,
            'found': found is not None}


# --------------------------------------------------------------------------- #
# The preview text
# --------------------------------------------------------------------------- #

#: What a change carries over, in the window's words (section 5, item 1).
KEPT = 'names, roles, pairs, sizes and regions'
#: What it makes again.
REDONE = "the other mesher's steps, the mesh and the quality report"


def preview_lines(preview: dict, change: dict | None = None, *,
                  target_solver: str = '') -> list[str]:
    """The lines the Change mesher… question shows, one fact each.

    *preview* is ``mesh.engine.select``'s ``preview``; *change* its
    ``change`` block (where it lands and the FoamCAD model). With
    *target_solver* ``su2`` it says that the target makes the mesher Gmsh.
    A preview whose target changes says so (DP-7795).
    """
    preview = preview if isinstance(preview, dict) else {}
    change = change if isinstance(change, dict) else {}
    old = mesher_name(preview.get('current_engine'))
    new = mesher_name(preview.get('requested_engine'))
    lines = []
    changed = bool(preview.get('changed', True))
    engine_changed = bool(preview.get('engine_changed', changed))
    target_changed = bool(preview.get('target_changed', False))
    if (engine_changed
            and str(target_solver or '').strip().lower() == 'su2'):
        lines.append('The target becomes SU2, which Gmsh meshes: the mesher '
                     'becomes Gmsh.')
    elif target_changed:
        lines.append(f'Target: {target_name(preview.get("current_target"))} '
                     f'becomes {target_name(preview.get("requested_target"))}'
                     '.')
    if not changed:
        lines.append(f'The mesher is already {new}. Nothing changes.')
        return lines
    if engine_changed:
        lines.append(f'Mesher: {old} becomes {new}.')
        lines.append(f'Kept: {KEPT}.')
        lines.append(f'Made again with {new}: {REDONE}.')
    else:
        lines.append(f'The mesher stays {new}.')
        lines.append('Kept: every setting, and the mesh.')
        lines.append('Made again for '
                     f'{target_name(preview.get("requested_target"))}: the '
                     'mesh check and the export.')
    foamcad = change.get('foamcad')
    if isinstance(foamcad, dict) and foamcad.get('reload'):
        form = ('solids (BREP/STEP)' if preview.get('requested_engine')
                == 'gmsh' else 'surfaces (STL)')
        if foamcad.get('found'):
            lines.append(
                f'The geometry is loaded again for {new} as {form} from '
                f'{Path(str(foamcad.get("file"))).name}; each body keeps '
                'its row.')
        else:
            name = (Path(str(foamcad.get('stored_file') or '')).name
                    or 'The FoamCAD model')
            lines.append(
                f'The geometry is loaded again for {new} as {form}. {name} '
                'is not where it was: you are asked for it.')
    version = change.get('version') if change.get('new_version') else None
    what = 'mesher' if engine_changed else 'target'
    if isinstance(version, dict):
        left = change.get('current_version') or 'the open version'
        lines.append(
            f'In a new version: {version.get("name")} is made and opened, '
            f'and the {what} is changed there. {left} keeps its '
            f'{"mesh" if engine_changed else "target"}.')
    else:
        artifacts = [str(item) for item in
                     preview.get('retained_artifacts') or ()]
        if artifacts and engine_changed:
            lines.append(
                'Here: this case is changed. What it made with '
                f'{old} is set aside and comes back when you change back '
                f'to {old}: ' + ', '.join(artifacts) + '.')
        else:
            lines.append('Here: this case is changed.')
        reason = str(change.get('here_only_reason') or '')
        if reason:
            lines.append(reason)
    return lines


def preview_text(preview: dict, change: dict | None = None, *,
                 target_solver: str = '') -> str:
    return '\n'.join(preview_lines(preview, change,
                                   target_solver=target_solver))


# --------------------------------------------------------------------------- #
# The window's sequence
# --------------------------------------------------------------------------- #

#: What the question answers.
NEW_VERSION, HERE, CANCEL = 'new_version', 'here', 'cancel'
OPERATION = 'mesh.engine.select'


def _payload(result) -> dict:
    payload = getattr(result, 'payload', None)
    return payload if isinstance(payload, dict) else {}


def _details(error) -> dict:
    details = getattr(error, 'details', None)
    return details if isinstance(details, dict) else {}


async def change(run, engine_id: str, *, question, choose_file=None,
                 open_version=None, new_version=None,
                 target_solver: str = '') -> dict:
    """Change mesher…, as the window runs it; says what became of it.

    * ``run(operation, parameters)`` awaits a facade operation and raises
      its refusal (``app.facadeClient.run``);
    * ``question(text, choices)`` awaits the person's answer to the preview
      *text*: one of *choices*, a tuple of :data:`NEW_VERSION` and
      :data:`HERE` (the first is the default action; Cancel,
      :data:`CANCEL`, is the default button). With *new_version* True or
      False the question is answered and ``question`` may be ``None``;
    * ``choose_file(stored)`` awaits the path of a FoamCAD model that has
      moved, or '' when the person cancels;
    * *target_solver* is the target the mesher is for, written in the same
      step (DP-7795); '' keeps the case's own;
    * ``open_version(path)`` awaits the window opening the version made.

    Returns ``{changed, cancelled, engine_id, new_version, version, text,
    result}``: ``text`` is the preview shown, ``result`` the operation's
    payload (``None`` when nothing was run).
    """
    answer = {'changed': False, 'cancelled': False, 'engine_id': engine_id,
              'new_version': False, 'version': None, 'text': '',
              'result': None}
    route = {'engine_id': engine_id}
    if target_solver:
        route['target_solver'] = target_solver
    asked = {**route, 'dry_run': True}
    if new_version is not None:
        asked['new_version'] = bool(new_version)
    payload = _payload(await run(OPERATION, asked))
    preview = payload.get('preview') or {}
    landing = payload.get('change') or {}
    answer['text'] = preview_text(preview, landing,
                                  target_solver=target_solver)
    if not preview.get('changed', True):
        return answer
    if preview.get('incompatible_reason'):
        # Nothing to ask: the pair cannot work, and nothing was written.
        raise ValueError(f'{preview["incompatible_reason"]}. The mesher was '
                         'not changed.')
    wanted = new_version
    if wanted is None:
        choices = ((NEW_VERSION, HERE) if landing.get('new_version')
                   else (HERE,))
        chosen = await question(answer['text'], choices)
        if chosen not in choices:
            answer['cancelled'] = True
            return answer
        wanted = chosen == NEW_VERSION
        if not wanted and landing.get('new_version'):
            # The question showed the new version; "Change here" is asked
            # again so its own preview (what becomes invalid) is the one
            # that was confirmed by the operation's own rules.
            payload = _payload(await run(OPERATION, {
                **route, 'dry_run': True, 'new_version': False}))
            preview = payload.get('preview') or preview
    parameters = {
        **route, 'new_version': bool(wanted),
        'confirmed': bool(preview.get('confirmation_required')),
        'retained_artifacts': list(preview.get('retained_artifacts') or ()),
    }
    while True:
        try:
            result = await run(OPERATION, parameters)
            break
        except Exception as error:  # noqa: BLE001 - only one refusal is met
            details = _details(error)
            if details.get('error') != FILE_MISSING or choose_file is None:
                raise
            chosen = await choose_file(str(details.get('file') or ''))
            if not chosen:
                answer['cancelled'] = True
                return answer
            parameters = {**parameters, 'file': str(chosen)}
    payload = _payload(result)
    version = payload.get('version')
    answer.update(changed=True, result=payload, version=version,
                  new_version=bool(version))
    if version and open_version is not None:
        await open_version(str(version.get('path')))
    return answer
