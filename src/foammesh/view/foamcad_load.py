"""Loading a FoamCAD model (``.foamcad``) into the window.

Loading the file is the apply (FoamCAD hand-off part 2, R3 and R5): there is
no apply button, no confirmation and no review screen.

1. The file is opened and checked first. A file that is refused is said so,
   and nothing else happens: no case is made and the open one is not touched.
2. When the open case was made from the same FoamCAD model the load is a
   re-import into it. Values a person changed after the last load are asked
   about, each time: keep mine or take FoamCAD's, with both values shown.
3. Otherwise a new case named from the file is made. Plan 54 R1: the case
   is made with a target and a mesher, so one sheet proposes the pair the
   file was saved for and lets it be changed before the load; a caller that
   names the mesher itself is not asked. (Closing a case with unsaved
   changes asks what it always asks.)
   A load refused after that case was made (faces that cannot be told
   apart, geometry that does not read) closes it again: the saved case that
   was open before comes back, else no case is open.
4. The facade operation ``geometry.import_foamcad`` writes everything, the
   same operation the local API runs.
5. One notification says what was loaded; the Console holds the same lines.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from pathlib import Path

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLabel, QMessageBox, QVBoxLayout,
    QWidget)

from widgets import async_dialog as dialogs
from widgets import async_message_box as messages
from widgets.async_message_box import AsyncMessageBox

from foammesh.app import app
from foammesh.core import display_unit
from foammesh.core.facade import FacadeError
from foammesh.core.facade.errors import was_cancelled
from foammesh.core.import_export import foamcad_apply
from foammesh.core.import_export.foamcad_file import (
    FoamCadRefusal, open_foamcad)
from foammesh.core.quantities import count_text

logger = logging.getLogger(__name__)

#: How long the status line holds the sentence; the notification stays.
NOTICE_MS = 15000
#: Conflicts written out in the question itself; the rest are in its details.
SHOWN_CONFLICTS = 8


def tr(text: str) -> str:
    return QCoreApplication.translate('FoamCadLoad', text)


class FoamCadRouteDialog(QDialog):
    """Plan 54 R1. The sheet a FoamCAD load raises before it makes a case.

    It proposes the target and the mesher the model was saved for and lets
    them be changed before the load. A mesher the file carries no geometry
    for is shown disabled with the reason.
    """

    def __init__(self, parent, path, proposal, meshers=(), *, probe=None):
        super().__init__(parent if isinstance(parent, QWidget) else None)
        from widgets.new_project_route import ProjectRouteRows
        self.setObjectName('foamCadRouteDialog')
        self.setWindowTitle(tr('Load FoamCAD model'))
        layout = QVBoxLayout(self)
        note = QLabel(tr(
            '{0} is loaded into a new, untitled case. Save case keeps it '
            'in the project folder, or beside this file when there is none; '
            'Save case as chooses another folder. Choose what the mesh is '
            'for and the mesher that makes it.'
            ).format(Path(path).name), self)
        note.setObjectName('foamCadRouteNote')
        note.setWordWrap(True)
        layout.addWidget(note)
        holder = QWidget(self)
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(holder)
        self._rows = ProjectRouteRows(
            form, 0, proposal, probe=probe, meshers=tuple(meshers) or None,
            meshersReason=tr(
                'This .foamcad carries no geometry for this mesher. Save the '
                'model again in FoamCAD with it chosen.'))
        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self._buttons.setObjectName('foamCadRouteButtons')
        load_button = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        load_button.setObjectName('foamCadRouteLoad')
        load_button.setText(tr('Load'))
        self._buttons.button(
            QDialogButtonBox.StandardButton.Cancel).setObjectName(
                'foamCadRouteCancel')
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)
        self.resize(560, self.sizeHint().height())

    def routeRows(self):
        return self._rows

    def route(self):
        return self._rows.route()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._rows._probeStarted:
            self._rows.startProbes()


def propose_route(handoff: dict, route: str | None = None):
    """The pair proposed for a new case made from the model of *handoff*.

    The mesher the file was saved for (``core.case.route.foamcad_proposal``)
    and the target that goes with it; *route* (a caller naming the mesher)
    wins over the file's.
    """
    from foammesh.core.case import route as case_route
    try:
        last = app.settings.getLastRoute()
    except Exception:  # noqa: BLE001 - settings never stop a load
        last = None
    proposal = case_route.foamcad_proposal(handoff, last=last)
    route = str(route or '').strip().lower()
    if route and route != proposal.engine_id:
        proposal = case_route.resolve(route, last=proposal)
    return proposal


async def choose_route(window, path, handoff: dict, proposal):
    """Ask which target and mesher the new case is made with; the pair, or
    None when the person cancelled (nothing is made or loaded then).

    A stand-in window that is no widget cannot show a sheet: the proposal
    is the answer there.
    """
    from foammesh.core.case import route as case_route
    if not isinstance(window, QWidget):
        return proposal
    dialog = FoamCadRouteDialog(
        window, path, proposal, case_route.foamcad_meshers(handoff))
    if await dialogs.asyncExec(dialog) != QDialog.DialogCode.Accepted:
        return None
    return dialog.route()


async def load(window, path, *, route: str | None = None) -> bool:
    """Load the ``.foamcad`` at *path* into *window*; True when it was applied.

    *route* is the mesher to load it for (``gmsh`` or ``snappy``). On a
    re-import it is the open case's engine when left out. For a new case
    (Plan 54 R1) the pair the file was saved for is proposed on a sheet and
    can be changed before the load; a caller that gives *route* has chosen
    and is not asked.
    """
    path = Path(path)
    try:
        package = await asyncio.to_thread(open_foamcad, path)
    except FoamCadRefusal as refusal:
        await _refused(window, path, refusal.message)
        return False
    reimport = same_model_open(package.handoff)
    chosen = None
    if not reimport:
        try:
            chosen = propose_route(package.handoff, route)
        except ValueError as error:
            await _refused(window, path, str(error))
            return False
        if not route:
            chosen = await choose_route(window, path, package.handoff, chosen)
            if chosen is None:
                return False
        route = chosen.engine_id
    try:
        # What the load would refuse without reading the geometry is refused
        # here, before a case is made for it.
        foamcad_apply.prepare(
            package, _document() if reimport else {}, route)
    except foamcad_apply.ApplyRefusal as refusal:
        await _refused(window, path, refusal.message)
        return False
    before = None if reimport else saved_case_open()
    hadCase = app.project is not None
    if not reimport:
        made = await _new_case(window, path.stem, chosen)
        if before is None and hadCase:
            before = kept_case(window)
        if not made:
            # The open case was closed for one that could not be made.
            await _open_again(window, before)
            return False
    parameters = {'file': str(path)}
    if route:
        parameters['route'] = route
    if chosen is not None:
        # The case was made with this pair; the load states it again so the
        # one transaction that writes the model writes the target with it.
        parameters['target_solver'] = chosen.target_solver
    report, refusal = await _run(parameters)
    if report is not None and report.get('status') == 'conflicts':
        choice = await ask_conflicts(window, path,
                                     report.get('conflicts') or ())
        if choice is None:
            return False
        report, refusal = await _run({**parameters, 'resolve': choice})
    if report is None or not report.get('applied'):
        try:
            if not reimport:
                await _leave_new_case(window, before)
        finally:
            # DP-8312. Said last: a case that closes takes the notices over
            # it with it, and the reason went before anybody read it.
            if refusal is not None:
                await _say_not_loaded(window, path, refusal)
        return False
    show_loaded(window)
    announce(window, report)
    return True


def show_loaded(window) -> None:
    """The Geometry tree shows the rows the load wrote, with no other click.

    DP-6678. The load writes the geometry rows by one facade operation, and
    the window's refresh after a commit leaves the page on screen as it is;
    the tree said "No geometry yet" beside a viewport that showed the model.
    """
    show = getattr(window, 'showStoredGeometry', None)
    if not callable(show):
        return
    try:
        show()
    except Exception:  # noqa: BLE001 - the tree is not the load
        logger.debug('the Geometry tree was not read again after a FoamCAD '
                     'load', exc_info=True)


def _document() -> dict:
    """The open case's project document, or ``{}`` with no case open."""
    if app.project is None:
        return {}
    try:
        return app.facadeClient.session().state.db.data() or {}
    except (AttributeError, RuntimeError):
        return {}


def same_model_open(handoff: dict) -> bool:
    """Whether the open case was made from the model of *handoff* (R5)."""
    return bool(app.project is not None
                and foamcad_apply.made_from(_document(), handoff))


def open_case_is_empty() -> bool:
    """Whether the open case is an untitled one that holds no geometry and
    no setting somebody changed (DP-8241).

    File → Import makes an untitled case before its dialog opens, so a model
    chosen there arrives with that case open. Nothing was put in it, so it is
    replaced without asking whether to keep it.
    """
    if app.project is None or not app.isScratchCase():
        return False
    document = _document()
    if document.get('geometry'):
        return False
    if app.facadeClient.session().state.can_undo():
        return False
    try:
        from foammesh.core.geometry import GeometryArtifactStore
        case = Path(app.project.path)
        if GeometryArtifactStore(case).entries():
            return False
        if (case / 'constant' / 'polyMesh').exists():
            return False
    except (OSError, ValueError):
        return False
    return True


def saved_case_open() -> Path | None:
    """What opens the open case again when it is a saved one, else None.

    DP-7257: the project file (``.foammesh``) of a case that has one; its
    folder is the file's working folder, which goes when it is closed.

    An untitled case is left out: closing it either discards it or moves it
    to where the person keeps it, so its folder is not a way back.
    """
    if app.project is None or app.isScratchCase():
        return None
    from foammesh.core.case import project_files
    folder = Path(app.project.path)
    return project_files.file_of(folder) or folder


def kept_case(window) -> Path | None:
    """The project file an untitled case went to when the person chose to
    keep it at the close, else None."""
    from foammesh.core.case import project_files
    closed = getattr(window, '_closedCase', None)
    if closed and project_files.is_project_file_path(closed):
        return Path(closed)
    return None


async def _leave_new_case(window, before: Path | None) -> None:
    """Close the case made for a model whose load was then refused.

    The case holds nothing (the load is all or nothing), so it is discarded
    without a question. *before* is the saved case that was open when the
    load began; it is opened again when it is still there, and otherwise no
    case is open.
    """
    if app.project is not None:
        if not await window._closeProject(saveChanges=False):
            return
    await _open_again(window, before)


async def _open_again(window, before: Path | None) -> None:
    """Open the saved case *before* when no case is open now."""
    if app.project is not None or before is None or not before.exists():
        return
    opening = getattr(window, '_openProject', None)
    if not callable(opening):
        return
    answer = opening(str(before))
    if inspect.isawaitable(answer):
        await answer


async def _new_case(window, name: str, route=None) -> bool:
    """Make the case the model is loaded into, named from the file, with
    the target and mesher of *route* (Plan 54 R1)."""
    typed = getattr(window, '_typedOnPages', bool)            # DP-8241
    if open_case_is_empty() and not typed():
        # Discard is the answer to "keep this untitled case?": it is empty.
        if not await window._closeProject(saveChanges=False):
            return False
    made = bool(await window._startScratchCase(name, route=route))
    if made and route is not None:
        try:
            app.settings.updateLastRoute(route.engine_id, route.target_solver)
        except Exception:  # noqa: BLE001 - a remembered default only
            logger.debug('the last target and mesher were not remembered',
                         exc_info=True)
    return made


async def _run(parameters: dict) -> tuple[dict | None, FacadeError | None]:
    """Run the load: ``(its report, None)``, or ``(None, why)`` when it was
    refused or cancelled, for the caller to say."""
    try:
        result = await app.facadeClient.run(foamcad_apply.OPERATION,
                                            parameters)
    except FacadeError as error:
        return None, error
    return dict(result.payload or {}), None


async def _say_not_loaded(window, path: Path, error) -> None:
    """Say why a load that had begun gave nothing."""
    if was_cancelled(error):                                    # DP-8113
        await AsyncMessageBox().information(
            window, tr('Load cancelled'), str(error))
    else:
        await _refused(window, path, str(error))


def file_missing(result) -> bool:
    """Whether *result* is the refusal of a change that needs the model's
    file and did not find it where the case was loaded from."""
    payload = getattr(result, 'payload', None) or {}
    return (getattr(result, 'status', 'accepted') != 'accepted'
            and payload.get('error') == 'file_missing')


async def with_model_file(parent, run, operation: str, parameters: dict,
                          result):
    """Ask where the FoamCAD model is and run *operation* again with it.

    *result* is the ``file_missing`` refusal *operation* gave; ``run`` is
    the caller's awaitable ``run(operation, parameters)``. Returns the
    result of the run with the chosen file, or None when the person
    cancelled (nothing was run then).
    """
    while file_missing(result):
        stored = str((result.payload or {}).get('file') or '')
        folder = Path(stored).parent if stored else None
        start = (str(folder) if folder is not None and folder.is_dir()
                 else app.settings.getRecentLocation())
        source, _filter = await dialogs.getOpenFileNameAsync(
            parent, tr('Find {0}').format(
                Path(stored).name or tr('the FoamCAD model')),
            start, tr('FoamCAD (*.foamcad)'))
        if not source:
            return None
        result = await run(operation, {**parameters, 'file': str(source)})
    return result


async def _refused(window, path: Path, reason: str) -> None:
    await AsyncMessageBox().warning(
        window, tr('FoamCAD model'),
        tr('{0} was not loaded.').format(path.name),
        informativeText=str(reason))


def conflict_lines(conflicts) -> list[str]:
    """One line for each value a person changed that the file would change
    again: the surface or pair, then both values."""
    lines = []
    for item in conflicts:
        mine, theirs = item.get('mine'), item.get('theirs')
        if item.get('field') == 'setup':
            # DP-6668. A value of Geometry > Set-up data.
            lines.append(tr('{0} ({1}): mine {2}; FoamCAD {3}').format(
                item.get('name'), tr(item.get('label') or ''),
                _set_up_worded(item, mine), _set_up_worded(item, theirs)))
            continue
        if item.get('field') == 'type':
            mine, theirs = _type_words(mine, theirs)
        else:
            mine, theirs = _worded(mine), _worded(theirs)
        lines.append(tr('{0} ({1}): mine {2}; FoamCAD {3}').format(
            item.get('name') or item.get('surface') or item.get('pair'),
            {'type': tr('type'), 'name': tr('name'),
             'pair': tr('pair')}.get(item.get('field'), item.get('field')),
            mine, theirs))
    return lines


def _set_up_worded(item, value) -> str:
    """A set-up value as the Set-up data sheet shows it: a length in the
    project's unit, and the unit named (DP-7718)."""
    from foammesh.view.geometry.setup_sheet import has_length, shown
    if value is None or not has_length(item.get('kind')):
        return _worded(value)
    return shown({'kind': item['kind'], 'value': value})


def _type_words(mine, theirs) -> tuple[str, str]:
    """A surface type as a person reads it: the patch type, and beside it
    only the parts that differ between the two sides (DP-6674, measured
    live: the question read "role externalBoundary, category symmetry,
    patch_type symmetry" against the same three keys for the file)."""
    if not isinstance(mine, dict) or not isinstance(theirs, dict):
        return _worded(mine), _worded(theirs)

    def words(side, other) -> str:
        patch = side.get('patch_type') or side.get('category') or ''
        extra = []
        if side.get('category') not in (None, '', patch) \
                and side.get('category') != other.get('category'):
            extra.append(tr('category {0}').format(side.get('category')))
        if side.get('role') != other.get('role') and side.get('role'):
            extra.append(tr('role {0}').format(side.get('role')))
        if side.get('jump_kind') or other.get('jump_kind'):
            extra.append(tr('jump {0}').format(
                side.get('jump_kind') or tr('none')))
        text = str(patch) or tr('not set')
        return f'{text} ({", ".join(extra)})' if extra else text

    return words(mine, theirs), words(theirs, mine)


def _worded(value) -> str:
    if value is None:
        return tr('not set')
    if isinstance(value, dict):
        return ', '.join(f'{key} {_worded(item)}' for key, item
                         in value.items() if item not in (None, ''))
    if isinstance(value, (list, tuple)):
        return '(' + ' '.join(_worded(item) for item in value) + ')'
    if isinstance(value, float):
        return f'{value:g}'
    return str(value)


async def ask_conflicts(window, path: Path, conflicts) -> str | None:
    """Ask which values a re-import keeps; ``keep_mine``, ``take_theirs`` or
    None when the person cancelled (nothing is loaded then)."""
    conflicts = list(conflicts)
    lines = conflict_lines(conflicts)
    shown = lines[:SHOWN_CONFLICTS]
    if len(lines) > len(shown):
        shown.append(tr('… and {0} more (see the details).').format(
            len(lines) - len(shown)))
    buttons = (QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
               | QMessageBox.StandardButton.Cancel)
    answer = await messages.questionAsync(
        window, tr('FoamCAD model'),
        tr('{0} changes {1} you edited after the last load. '
           'Keep your values, or take the ones in the file?').format(
               path.name, count_text(len(conflicts), 'value')),
        buttons, QMessageBox.StandardButton.Yes,
        dress={'labels': {QMessageBox.StandardButton.Yes: tr('Keep mine'),
                          QMessageBox.StandardButton.No: tr("Take FoamCAD's"),
                          QMessageBox.StandardButton.Cancel: tr('Cancel')},
               'primary': QMessageBox.StandardButton.Yes,
               'informative': '\n'.join(shown),
               'details': ('\n'.join(lines)
                           if len(lines) > SHOWN_CONFLICTS else '')})
    if answer == QMessageBox.StandardButton.Yes:
        return foamcad_apply.KEEP_MINE
    if answer == QMessageBox.StandardButton.No:
        return foamcad_apply.TAKE_THEIRS
    return None


def announce(window, report: dict) -> None:
    """Say what was loaded: one notification, and in the Console the same
    lines followed by every surface, pair and zone by name."""
    lines = foamcad_apply.summary_lines(report)
    if not lines:
        return
    append = getattr(window, '_appendConsole', None)
    if callable(append):
        for line in lines + foamcad_apply.detail_lines(report):
            try:
                append(window, display_unit.in_text(line))
            except Exception:  # noqa: BLE001 - the Console is not the load
                logger.debug('the Console did not take a FoamCAD load line',
                             exc_info=True)
                break
    bar = window.statusBar() if hasattr(window, 'statusBar') else None
    if bar is not None:
        bar.showMessage(' '.join(lines), NOTICE_MS)
