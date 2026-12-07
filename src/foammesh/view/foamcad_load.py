"""Loading a FoamCAD model (``.foamcad``) into the window.

Loading the file is the apply (FoamCAD hand-off part 2, R3 and R5): there is
no apply button, no confirmation and no review screen.

1. The file is opened and checked first. A file that is refused is said so,
   and nothing else happens: no case is made and the open one is not touched.
2. When the open case was made from the same FoamCAD model the load is a
   re-import into it. Values a person changed after the last load are asked
   about, each time: keep mine or take FoamCAD's, with both values shown.
3. Otherwise a new case named from the file is made, with no question about
   the load. (Closing a case with unsaved changes asks what it always asks.)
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
from PySide6.QtWidgets import QMessageBox

from widgets import async_dialog as dialogs
from widgets import async_message_box as messages
from widgets.async_message_box import AsyncMessageBox

from foammesh.app import app
from foammesh.core.facade import FacadeError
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


async def load(window, path, *, route: str | None = None) -> bool:
    """Load the ``.foamcad`` at *path* into *window*; True when it was applied.

    *route* is the mesher to load it for (``gmsh`` or ``snappy``); left out,
    it is the open case's engine on a re-import, else the route the file has
    geometry for.
    """
    path = Path(path)
    try:
        package = await asyncio.to_thread(open_foamcad, path)
    except FoamCadRefusal as refusal:
        await _refused(window, path, refusal.message)
        return False
    reimport = same_model_open(package.handoff)
    try:
        # What the load would refuse without reading the geometry is refused
        # here, before a case is made for it.
        foamcad_apply.prepare(
            package, _document() if reimport else {}, route)
    except foamcad_apply.ApplyRefusal as refusal:
        await _refused(window, path, refusal.message)
        return False
    before = None if reimport else saved_case_open()
    if not reimport and not await _new_case(window, path.stem):
        return False
    parameters = {'file': str(path)}
    if route:
        parameters['route'] = route
    report = await _run(window, path, parameters)
    if report is not None and report.get('status') == 'conflicts':
        choice = await ask_conflicts(window, path,
                                     report.get('conflicts') or ())
        if choice is None:
            return False
        report = await _run(window, path, {**parameters, 'resolve': choice})
    if report is None or not report.get('applied'):
        if not reimport:
            await _leave_new_case(window, before)
        return False
    announce(window, report)
    return True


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
    """Whether the open case is an untitled one that holds no geometry.

    File → Import makes an untitled case before its dialog opens, so a model
    chosen there arrives with that case open. Nothing was put in it, so it is
    replaced without asking whether to keep it.
    """
    if app.project is None or not app.isScratchCase():
        return False
    document = _document()
    if document.get('geometry'):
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
    """The folder of the open case when it is a saved one, else None.

    An untitled case is left out: closing it either discards it or moves it
    to where the person keeps it, so its folder is not a way back.
    """
    if app.project is None or app.isScratchCase():
        return None
    return Path(app.project.path)


async def _leave_new_case(window, before: Path | None) -> None:
    """Close the case made for a model whose load was then refused.

    The case holds nothing (the load is all or nothing), so it is discarded
    without a question. *before* is the saved case that was open when the
    load began; it is opened again when its folder is still there, and
    otherwise no case is open.
    """
    if app.project is not None:
        if not await window._closeProject(saveChanges=False):
            return
    if before is None or not before.is_dir():
        return
    opening = getattr(window, '_openProject', None)
    if not callable(opening):
        return
    answer = opening(str(before))
    if inspect.isawaitable(answer):
        await answer


async def _new_case(window, name: str) -> bool:
    """Make the case the model is loaded into, named from the file."""
    if open_case_is_empty():
        # Discard is the answer to "keep this untitled case?": it is empty.
        if not await window._closeProject(saveChanges=False):
            return False
    return bool(await window._startScratchCase(name))


async def _run(window, path: Path, parameters: dict) -> dict | None:
    """Run the load; its report, or None when it was refused (and said)."""
    try:
        result = await app.facadeClient.run(foamcad_apply.OPERATION,
                                            parameters)
    except FacadeError as error:
        await _refused(window, path, str(error))
        return None
    return dict(result.payload or {})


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
        lines.append(tr('{0} ({1}): mine {2}; FoamCAD {3}').format(
            item.get('name') or item.get('surface') or item.get('pair'),
            {'type': tr('type'), 'name': tr('name'),
             'pair': tr('pair')}.get(item.get('field'), item.get('field')),
            _worded(item.get('mine')), _worded(item.get('theirs'))))
    return lines


def _worded(value) -> str:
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
                append(window, line)
            except Exception:  # noqa: BLE001 - the Console is not the load
                logger.debug('the Console did not take a FoamCAD load line',
                             exc_info=True)
                break
    bar = window.statusBar() if hasattr(window, 'statusBar') else None
    if bar is not None:
        bar.showMessage(' '.join(lines), NOTICE_MS)
