"""Dynamic engine task branch beneath the shared Meshing Method step.

An engine's task list is never built as fixed widgets: the selected engine
publishes a workflow descriptor and the shell creates the matching task cards
and pages.  Engine stages are also kept out of the top-level numeric ``Step``
enum, so this branch owns its own navigation and lives beneath the Meshing
Method step rather than inside the legacy step machine.

Switching engines removes the previous branch from view, keeps its state, and
marks its artifacts stale - the widget itself only reflects that decision.
"""
from __future__ import annotations

import asyncio
import logging

import hashlib
import json
import threading
import time
import weakref

from PySide6.QtCore import Qt, QTimer, Signal
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QPushButton, QStackedWidget, QToolButton,
    QVBoxLayout, QWidget,
)

from widgets.progress_dialog import ProgressDialog

from foammesh.core import display_unit
from foammesh.core.engine.contracts import TaskCardinality, TaskState
from foammesh.core.mesh.mesh_stage import step_name
from foammesh.core.quantities import count_text
from foammesh.support.weak_slot import weak_slot
from foammesh.view import closed_case
from foammesh.view.widgets.folded_note import FoldedNote
from foammesh.core.workflow.dynamic import EngineWorkflowGraph
from foammesh.view.gmsh_workflow import GMSH_TASK_PAGES
from foammesh.view.snappy_workflow import SNAPPY_TASK_PAGES
from foammesh.view.facade_client import NoOpenCaseError, query, submit
from foammesh.support.error_words import error_words
from foammesh.view.outside_task import modal
from foammesh.view.workflow_controls.labels import setting_names
from foammesh.view.workflow_controls.lock_chip import (
    unlock_deleted_text, unlock_deletes, unlock_deletes_text,
    unlock_step_titles, unlock_summary_lines)

from .one_command import one_command
from .run_narration import (cell_limit_warnings, describe_result, newest_log,
                            layer_warning_lines, missing_lines,
                            moved_seed_lines,
                            refinement_notes,
                            region_warnings, show_run_verdict, warning_lines)
from widgets import async_message_box as messages


#: DP-8383, DP-8471. What each stage is called in the window, on the cards and
#: in every sentence about a run: never by its inner name.
_step_name = step_name


def _submit(client, operation, parameters, on_result):
    """Run one facade operation on whichever path its handler needs.

    Moved here from the retired Mesh setup page (Plan 54 R5), whose runs
    this branch already started: the async handlers go through ``run``,
    test doubles with only ``run_sync`` stay synchronous, and a facade
    error reaches the callback as a failed result."""
    return submit(client, operation, parameters, then=on_result)


def stage_timeout_parameters() -> dict:
    """``timeout_seconds`` from Preferences > OpenFOAM runtime > Stage time
    limit, for every stage a guided press runs. Plan 37 #7: the presses sent
    none, so the operation's own 3600 s applied whatever the user had set,
    and castellating a 5.9 M-cell far field was killed at the hour. 0 is no
    limit."""
    try:
        from foammesh.app import app

        seconds = int(app.settings.getOpenFoamRuntime()['stage_timeout'])
    except Exception:                                       # noqa: BLE001
        return {}
    return {'timeout_seconds': max(0, seconds)}


def unlock_confirmation_parts(preview: dict, name, size_text) -> tuple:
    """``(lines, later_steps)`` for the unlock confirmation (DP-6593).

    The box listed every later step as a bullet -- 16 names, Geometry among
    them although it is the step being unlocked -- and stood 596 px tall.
    The head is now one sentence ("Every step from Preparation to Export
    (15 steps) goes back to not done."), the names go behind a Show steps
    toggle, and the rest (what is deleted, what is kept) reads as before,
    from the lock chip's own lines (``unlock_summary_lines``).
    """
    from PySide6.QtCore import QCoreApplication
    tr = lambda text: QCoreApplication.translate('EngineBranchView', text)  # noqa: E731
    titles = [str(t) for t in (preview.get('titles') or preview.get('scope')
                               or ()) if t]
    later = [title for title in unlock_step_titles(preview)[1:]
             if title != str(name)]
    if not (preview.get('deletes_mesh', True) or later):
        # DP-7597. Export: it is reopened and nothing goes.
        return [tr('Unlocking "{0}" reopens it. The mesh and the quality '
                   'results stay.').format(name)], later
    goes = unlock_deletes_text(preview)                         # DP-8027
    if preview.get('resets_values'):
        head = (tr('Unlocking "{0}" deletes {1}, and Preparation must be run '
                   'again.') if goes else
                tr('Unlocking "{0}" means that Preparation must be run '
                   'again.')).format(name, goes)
    elif preview.get('keeps_mesh'):                             # DP-7643
        head = (tr('Unlocking "{0}" deletes the quality results. The mesh '
                   'file stays for the later steps.') if goes else
                tr('Unlocking "{0}" opens it for editing. The mesh file '
                   'stays for the later steps.')).format(name)
    else:
        head = (tr('Unlocking "{0}" deletes {1}.') if goes else
                tr('Unlocking "{0}" opens it for editing.')
                ).format(name, goes)
    if len(later) > 1:
        head += ' ' + tr('Every step from {0} to {1} ({2} steps) goes back to '
                         'not done; their values are kept.').format(
                             later[0], later[-1], len(later))
    elif later:
        head += ' ' + tr('"{0}" goes back to not done; its values are '
                         'kept.').format(later[0])
    # The chip's lines: the head, one bullet per title, then the files.
    tail = unlock_summary_lines(preview, name, size_text)[1 + len(titles):]
    return [head, *tail], later


#: DP-6593. The unlock box's buttons and toggle, in their own words.
UNLOCK_YES_LABEL = 'Unlock and discard'
#: DP-8027. The Yes of an unlock that deletes nothing, and its box's title.
UNLOCK_ONLY_LABEL = 'Unlock'
UNLOCK_STEPS_LABELS = ('Show steps', 'Hide steps')


def unlock_dress(later, preview: dict | None = None) -> dict:
    """The unlock box's dress: Yes is "Unlock and discard" ("Unlock" where
    nothing is deleted), Cancel stays the default and the primary button, the
    step names behind Show steps."""
    from PySide6.QtCore import QCoreApplication
    tr = lambda text: QCoreApplication.translate('EngineBranchView', text)  # noqa: E731
    yes = (UNLOCK_YES_LABEL if unlock_deletes_text(preview or {})
           else UNLOCK_ONLY_LABEL)
    dress = {'labels': {QMessageBox.StandardButton.Yes: tr(yes)},
             'primary': QMessageBox.StandardButton.Cancel}
    if later:
        dress['details'] = '\n'.join(later)
        dress['detailsLabels'] = tuple(tr(text) for text in UNLOCK_STEPS_LABELS)
    return dress


#: Engine id -> {task_id: page class}. An engine with no entry renders no
#: branch pages, which is how Snappy keeps its existing legacy step pages.
BRANCH_PAGES: dict[str, dict] = {
    'gmsh': GMSH_TASK_PAGES,
    # Plan 26 WP5. Snappy's mature Designer pages stay where they are; these
    # are the tasks that had no page of their own -- the five qualification
    # gates that never reached the tree, and the two nodes that resolved to
    # another task's widget.
    'snappy': SNAPPY_TASK_PAGES,
}

_STATE_SEPARATOR = ' — '

#: States in which a check has an answer, so an older "could not run" no
#: longer describes it.
_CHECK_ANSWERED = frozenset({
    TaskState.PASSED, TaskState.WARNING, TaskState.COMPLETED,
    TaskState.SKIPPED})

_STATE_SUFFIX = {
    TaskState.LOCKED: 'locked',
    TaskState.READY: '',
    TaskState.EDITING: 'edited',
    TaskState.CONFIGURED: 'configured',
    TaskState.RUNNING: 'running',
    TaskState.PASSED: 'done',
    TaskState.WARNING: 'warning',
    TaskState.FAILED: 'failed',
    TaskState.SKIPPED: 'skipped',
    TaskState.STALE: 'stale',
    # Plan 23 §8.5: neither is a pass. 'done' stays reserved for PASSED.
    TaskState.COMPLETED: 'evidence',
    TaskState.WAIVED: 'waived',
}


logger = logging.getLogger(__name__)


def _stage_writer(view):
    """The generate a stage run on ``view`` has to make first, or None.

    Read off the view with `getattr` rather than as an attribute: both run
    routes are also called unbound on plain stand-ins (the Region B
    harnesses), and a stand-in with no window behind it has no domain to
    write dictionaries over and nothing to write them for.
    """
    writers = getattr(view, 'stage_dictionaries', None) or {}
    return writers.get(getattr(view, '_engine_id', ''))


def _built_pages(view) -> list:
    """The ``(task_id, page)`` pairs that exist, building none.

    Plain-dict stand-ins (the Region B harnesses call these routes unbound)
    have only built pages.
    """
    pages = getattr(view, '_pages', None) or {}
    built = getattr(pages, 'built_items', None)
    return built() if built is not None else list(pages.items())


def _page_of(view, task_id: str):
    """The page ``task_id`` is edited on, or None (stand-ins have none)."""
    pages = getattr(view, '_pages', None) or {}
    # A page not built yet has no edits to save and nothing to re-read, so
    # asking must not build it.
    peek = getattr(pages, 'peek', None)
    return peek(task_id) if peek is not None else pages.get(task_id)


def _feeding_pages(view, task_id: str) -> list:
    """Built pages other than ``task_id``'s own that edit fields its run reads.

    DP-7201. The Gmsh gate's limits belong to `gmsh.compute` and are edited
    on Quality (`GATE_EDITED_ON_QUALITY`). A further limit added there, then
    Back, Unlock and Generate & Proceed, was never written: the run saved
    the Generate page only, meshed without the limit, and the table still
    showed it. A page names the runs it feeds in ``SAVED_BEFORE_RUNS_OF``.
    """
    own = _page_of(view, task_id)
    out = []
    for _key, page in _built_pages(view):
        if page is None or page is own:
            continue
        if task_id in tuple(getattr(page, 'SAVED_BEFORE_RUNS_OF', ()) or ()):
            out.append(page)
    return out


def _has_pending(page) -> bool:
    pending = getattr(page, 'save_pending', None)
    if pending is None:
        pending = getattr(page, 'is_dirty', False)
    return bool(pending)


def _page_needs_save(view, task_id: str) -> bool:
    """Whether a run of ``task_id`` has edits on its page to wait for."""
    page = _page_of(view, task_id)
    if page is not None and _has_pending(page):
        return True
    return any(_has_pending(other)
               for other in _pages_to_save(view, task_id, False))


def holds_locked_edits(page) -> bool:
    """DP-7944. Whether ``page`` shows typed values its locked step refuses:
    an open form, or fields that would change the locked result."""
    locked = getattr(page, 'isResultLocked', None)
    if not callable(locked) or not locked() or not _has_pending(page):
        return False
    panels = getattr(page, '_child_panels', None)
    if callable(panels) and any(panel.formPending() for panel in panels()):
        return True
    patch = page.pending_patch() if getattr(page, 'is_dirty', False) else {}
    return bool(patch) and not page._judging_only(patch)


def _holds_savable_edits(page) -> bool:
    """DP-7251. Whether ``page`` holds an edit that a save would write.

    An edit left on a step that locked afterwards is not one: the case
    refuses it until the step is unlocked, so asking for it on every File >
    Save would leave a case that can no longer be saved.
    """
    if not _has_pending(page):
        return False
    locked = getattr(page, 'isResultLocked', None)
    if not callable(locked) or not locked():
        return True
    judging = getattr(page, '_judging_only', None)
    patch = getattr(page, 'pending_patch', None)
    return bool(callable(judging) and callable(patch) and judging(patch()))


def pages_with_edits(view) -> list:
    """DP-7251. The task pages holding edits to save, the shown one first.

    A row left by its outline row keeps what was typed on it, so the page on
    screen is not the only one. Nothing is built to answer.
    """
    stack = getattr(view, 'stack', None)
    shown = stack.currentWidget() if stack is not None else None
    found = [page for _task, page in _built_pages(view)
             if page is not None and _holds_savable_edits(page)]
    return sorted(found, key=lambda page: page is not shown)


def typed_titles(view) -> list:
    """DP-7980. The steps that show typed values the case does not hold."""
    return list(dict.fromkeys(
        _page_title(page, view) or str(task)
        for task, page in _built_pages(view)
        if page is not None and _has_pending(page)))


def locked_edit_titles(view) -> list:
    """DP-7944. The steps whose typed values wait for an unlock."""
    return [_page_title(page, view) or str(task)
            for task, page in _built_pages(view)
            if page is not None and holds_locked_edits(page)]


def _pages_to_save(view, task_id: str, whole: bool) -> list:
    """DP-7515. The pages to save before something starts: the one it is
    started on, those that feed it (DP-7201), then every other page with an
    edit. ``whole``: the mesh is made again from the stored settings, so an
    edit left on a locked page counts too; it is refused, and named.
    """
    own = _page_of(view, task_id)
    feeding = _feeding_pages(view, task_id)
    others = ([page for _task, page in _built_pages(view)
               if page is not None] if whole else pages_with_edits(view))
    found = []
    for page in ([own] if own is not None else []) + feeding + others:
        if page not in found:
            found.append(page)
    return found


async def _save_page_edits(view, task_id: str, stage: str, *,
                           whole: bool = False) -> str:
    """Save what is typed on the pages; '' when it was saved.

    DP-1220. MEASURED by reading the two run routes through: "Run this
    step" emitted the run straight from the page, and neither route saved
    the page first, so the dictionaries were written from the stored values
    while the editors showed the typed ones -- and the re-read after the run
    put the stored values back over them. A run meshes what is on the page,
    or it does not run and says why.

    DP-7515. MEASURED: Run to end meshed with the stored size while Sizing
    showed the typed one. Every start comes here, and every page with an
    edit is saved, not only the one the start was pressed on. The page whose
    value is refused says so too.
    """
    own = _page_of(view, task_id)
    tr = getattr(view, 'tr', None) or (lambda text: text)
    for page in _pages_to_save(view, task_id, whole):
        reason, pending = '', False
        settle_rows = getattr(page, 'settle_child_writes', None)
        saver = getattr(page, 'save', None)
        try:
            if hasattr(page, 'last_save_refusal'):
                page.last_save_refusal = ''
            saved = settle_rows is None or await settle_rows()
            if not saved:
                reason = str(getattr(page, 'last_save_refusal', '') or '')
            pending = saved and _has_pending(page) and saver is not None
            if pending:
                saved = await saver()
                reason = str(getattr(page, 'last_save_refusal', '') or '')
        except Exception as error:                           # noqa: BLE001
            logger.exception('the %s page could not be saved before a run',
                             getattr(page, 'task_id', task_id))
            saved, reason = False, str(error)
        if saved:
            clear = getattr(page, 'clearFailure', None)
            if pending and callable(clear):
                clear()
            continue
        tell = getattr(page, 'tellFailure', None)
        if reason and callable(tell):
            tell(tr('Not saved'), reason)
        if page is own:
            text = tr('The edits on this page were not saved, so %s did '
                      'not run.') % (stage or tr('the step'))
        else:
            text = tr('The edits on %s were not saved, so %s did not run.'
                      ) % (_page_title(page, view) or tr('another step'),
                           stage or tr('the step'))
        return text + ('\n\n' + reason if reason else '')
    # The steps those saves send back to not done, before a run reads them.
    landed = getattr(view, 'transitions_landed', None)
    if landed is not None:
        await landed()
    return ''


def _page_title(page, view=None) -> str:
    """The step ``page`` edits, by the name the outline of ``view`` shows."""
    title = getattr(page, 'title', None)
    try:
        title = str(title() if callable(title) else title or '')
        if title or view is None:
            return title
        return str(view.visibleTitle(page.task_id) or '')
    except Exception:                                        # noqa: BLE001
        return ''


def _reload_page_keeping_edits(page) -> None:
    """Re-read a page after a run without throwing away what is typed.

    DP-1220. The run's re-read used plain `refresh`, which puts every stored
    value back and clears the unsaved edits; an edit made while the stage ran
    was gone when it finished.
    """
    if page is None:
        return
    reload = getattr(page, 'refresh_keeping_edits', None)
    if not callable(reload):
        reload = page.refresh
    reload()


def _newest_gmsh_section(engine_id: str, case_root):
    """The newest Gmsh run's result when it is a section drawn from its own
    file, else ``None`` (the case root is drawn as before). DP-6482.

    A disk read of the run manifests: called off the GUI thread.
    """
    if engine_id != 'gmsh' or not case_root:
        return None
    from foammesh.core.run_result import GMSH_MSH, case_results

    results = case_results(case_root)
    newest = results[0] if results else None
    if (newest is not None and newest.section
            and newest.artifact_format == GMSH_MSH and newest.drawable):
        return newest
    return None


class _LazyPages(dict):
    """The task pages of one branch, built when first asked for.

    Plan 45. Building all thirteen pages at case open held the GUI thread for
    ~2.7 s. The page on screen is built at once and the rest one per event-loop
    turn; any access by task id (``[]``, ``get``, ``in``, ``values``, ``items``)
    builds what it names first, so a caller always gets a real page. ``peek``
    and ``built_items`` look only at pages that exist, for the branch's own
    loops that have nothing to say to a page not yet built.
    """

    def __init__(self, build) -> None:
        super().__init__()
        self._build = build
        self._pending: set = set()

    def _need(self, key) -> None:
        if key in self._pending:
            self._build(key)

    def mark_pending(self, key) -> None:
        self._pending.add(key)

    def pending(self) -> tuple:
        return tuple(self._pending)

    def forget(self) -> None:
        self._pending.clear()
        super().clear()

    def clear(self) -> None:
        self.forget()

    def peek(self, key):
        return dict.get(self, key)

    def built_items(self) -> list:
        return list(dict.items(self))

    def build_all(self) -> None:
        for key in list(self._pending):
            self._need(key)

    def __getitem__(self, key):
        self._need(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._need(key)
        return super().get(key, default)

    def __contains__(self, key) -> bool:
        return key in self._pending or super().__contains__(key)

    def __len__(self) -> int:
        return super().__len__() + len(self._pending)

    def __bool__(self) -> bool:
        return len(self) > 0

    def __iter__(self):
        self.build_all()
        return super().__iter__()

    def keys(self):
        self.build_all()
        return super().keys()

    def values(self):
        self.build_all()
        return super().values()

    def items(self):
        self.build_all()
        return super().items()


class _ShownPageStack(QStackedWidget):
    """A task stack as wide at least as the task it shows, and no wider.

    DP-572 (0924 rerun2, S6 and G6). A `QStackedWidget` asks for the widest
    minimum of every page it holds, shown or not. DP-534 took that floor off
    the settings column's own stack, but the page that stack shows is this
    branch, and this stack still carried it: every stage page of both
    engines asked 449 px, all of it from the Qualification summary page, so
    the 360 px column scrolled 89 px sideways and cut each page on its
    right -- `Maximum level` read `Maximun`. The width now follows the page
    on screen; the height is left as Qt measures it.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.currentChanged.connect(lambda _index: self.updateGeometry())

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        page = self.currentWidget()
        if page is not None:
            frame = 2 * self.frameWidth()
            hint.setWidth(max(0, page.minimumSizeHint().width()) + frame)
        return hint


class EngineBranchView(QWidget):
    """Region B task-page stack for the selected engine.

    ``tasks`` is retained as a hidden state model for controller compatibility;
    Region A is the one and only visible task selector.
    """

    taskSelected = Signal(str)
    engineChanged = Signal(str)
    #: A task page accepted or reverted an edit; listeners re-sync task labels.
    taskChanged = Signal(str)
    #: DP-6664. The task of the stage a run is in changed ('' when the run
    #: ended); the outline opens and repaints that stage's row.
    runningRowChanged = Signal(str)
    #: Plan 37 UF5 DP-1084. The result-locked task set differs from the one
    #: last applied, so a page shown outside this branch can re-read it.
    resultLocksChanged = Signal()
    #: DP-7867. What is typed on a page and not written yet may have changed.
    editsChanged = Signal()
    #: DP-1221. The stored case changed (a write, an undo, a geometry
    #: import); delivered queued so the bus never repaints a page directly.
    _storedStateChanged = Signal()

    #: DP-1221. Pages whose body has not been re-read since the case last
    #: changed under them; each is re-read, keeping its edits, when it opens.
    _staleBodies: frozenset = frozenset()
    _derivedRefreshQueued = False
    #: DP-6271. Pages whose status line has not been re-read since the graph
    #: last moved; each re-reads it when it opens.
    _staleStatus: frozenset = frozenset()

    #: Plan 32 §7.3. Mirrors `MeshingMethodBranch.lockBypass`, which is the
    #: only thing that ever writes it, so both doors into a task page answer
    #: the same about the lock. Off unless a harness turns it on.
    lockBypass = False

    #: Plan 37 UF5 DP-1043. Tasks whose published result is the mesh on
    #: disk, read with the task states. Their pages are read-only.
    _resultLocked: frozenset = frozenset()
    #: Plan 43 LY9. Every locked step, the setup steps included.
    _lockedSteps: frozenset = frozenset()
    #: Plan 37 F5. The publication record of each task, as last read: its
    #: ``revision`` is the identity a run's result is named by.
    _publications: dict = {}
    #: Plan 37 I2. The steps the last unlock discarded, while the viewport
    #: labels the mesh that unlock kept as the previous result; empty once
    #: the label is down.
    _historicalScope: tuple = ()
    #: Plan 50 IP25 (DP-6381). ``hosted task -> host task``: a task whose
    #: page another task's page carries (Castellation and Snap, on the
    #: Refinement page). The hosted page is still filed under its own id.
    _hostOf: dict = {}

    def __init__(self, facade_client, parent=None):
        super().__init__(parent)
        self._client = facade_client
        self._pages = _LazyPages(self._buildPage)
        self._pageSpecs: dict[str, tuple] = {}
        self._pageGeneration = 0
        self._warmTimer = QTimer(self)
        self._warmTimer.setSingleShot(True)
        self._warmTimer.setInterval(0)
        self._warmTimer.timeout.connect(self._warmTurn)
        self._order: list[str] = []
        self._graph: EngineWorkflowGraph | None = None
        self._engine_id = ''
        #: Engine name, shown when no task is open. E3: the panel used to be
        #: titled with this whatever page was on screen, so every task page
        #: was headed `Snappy Hex Mesh` while its body said `Surface Features
        #: & Refinement`.
        self._engineName = ''
        self._workflow_digest = ''
        self._workflow: dict = {}
        #: Plan 37 UF3 DP-1034: scheduled transitions not yet repainted,
        #: keyed by (task_id, transition), so a caller can wait for them.
        self._landing: dict = {}
        self.setObjectName('engineBranchView')
        self.setAccessibleName(self.tr('Steps of the mesher'))

        layout = QVBoxLayout(self)
        # Plan 44 MF5. The task name is the sheet header's title now; this
        # label stays built and filled (it is where the words are authored and
        # what `_updateHeading` writes) and stays out of the layout, like
        # `engineTaskTitle` on the task page.
        self._heading = QLabel(self)
        self._heading.setObjectName('engineBranchHeading')
        self._heading.setVisible(False)
        self._runAll = QPushButton(self.tr('Run to end'), self)
        self._runAll.setObjectName('branchRunCompleteMesh')
        self._runAll.setAccessibleDescription(self.tr(
            'Run every stage of the mesher in one go.'))
        self._runAll.setVisible(False)
        self._runAll.clicked.connect(
            lambda: self._on_run_requested(self._run_all_task_id()))
        # A whole-pipeline run belongs to the engine, not to whichever task
        # happens to be open. On the task page it sat a button's width from
        # "Run this step", and the two read as variants of one action.
        #
        # Plan 40 UXA4 (#23, #24). It is not drawn in the heading any more:
        # the footer's drop-down offers it (`StepManager.footerMenuActions`)
        # on the pages that have a stage after them, and presses this
        # button, so the in-flight guard and the refusal text still live in
        # one place. The heading carries the ... menu in its place.
        #
        # Plan 44 MF5. The heading is gone; the ... menu is carried by the
        # settings sheet's one header (`releaseMoreMenuButton`). Until a sheet
        # takes it, it stays here in a row of its own, so a branch that has no
        # sheet around it loses no tool.
        self._moreRow = QWidget(self)
        self._moreRow.setObjectName('engineBranchMoreRow')
        heading_row = QHBoxLayout(self._moreRow)
        heading_row.setContentsMargins(0, 0, 0, 0)
        heading_row.addStretch(1)
        self._more = QToolButton(self)
        self._more.setObjectName('taskMoreMenu')
        self._more.setText('⋯')
        self._more.setAccessibleName(self.tr('More actions for this step'))
        self._more.setToolTip(self.tr('More actions for this step'))
        self._more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._moreMenu = QMenu(self._more)
        self._moreMenu.setObjectName('taskMoreMenuList')
        self._moreMenu.setToolTipsVisible(True)
        self._moreMenu.aboutToShow.connect(self._fillMoreMenu)
        self._more.setMenu(self._moreMenu)
        heading_row.addWidget(self._more, 0)
        layout.addWidget(self._moreRow)
        # Plan 40 UXA5 (F8e). What the step left: the cell count large, then
        # faces, points, boundary faces, time and the change since the stage
        # before. Drawn once the step has run; hidden before.
        self._strips: dict = {}
        # Plan 44 FX2. One line until it is opened: three wrapped lines of
        # counts pushed Castellation and Boundary layers past the 300 px
        # sheet at 1280x800 (MF27 live pass, G-FITS-1).
        self._strip = FoldedNote(self)
        self._strip.setObjectName('engineBranchResultStrip')
        self._strip.setTextFormat(Qt.TextFormat.RichText)
        self._strip.setWordWrap(True)
        self._strip.setAccessibleName(self.tr('Result of this step'))
        self._strip.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._strip.setVisible(False)
        layout.addWidget(self._strip)

        # R159. Saved task progress can be discarded behind the user's back --
        # a workflow digest bump, an unreadable file, states inconsistent with
        # the current workflow -- and the store already builds the sentence
        # that says which. Nothing displayed it: MEASURED, Native Mesh
        # Fidelity and Geometry Fidelity both went from the completed tick
        # back to not-run inside one session, with no STALE mark and no
        # message, and the only hint was Qualification Summary refusing to
        # open. This label is where that reason lands.
        self._stateNotice = QLabel(self)
        self._stateNotice.setObjectName('engineBranchStateNotice')
        self._stateNotice.setWordWrap(True)
        self._stateNotice.setVisible(False)
        layout.addWidget(self._stateNotice)

        # Plan 35 CR2. A check now runs in a worker after the mesh is
        # published, and its verdict lands later. While it runs the row reads
        # "checking…" and this line says so with a way to stop it; a check
        # that could not run says why here, and the task stays runnable.
        self._checking: dict = {}
        self._checkFailures: dict = {}
        self._checkSubscription = None
        #: DP-6664. The task of the stage a meshing run is in, '' for none.
        self._runningTask = ''
        check_row = QHBoxLayout()
        self._checkNotice = QLabel(self)
        self._checkNotice.setObjectName('engineBranchCheckNotice')
        self._checkNotice.setWordWrap(True)
        self._checkNotice.setVisible(False)
        self._checkCancel = QPushButton(self.tr('Cancel check'), self)
        self._checkCancel.setObjectName('engineBranchCheckCancel')
        self._checkCancel.setAccessibleDescription(self.tr(
            'Stop the mesh check running in the background. The mesh stays '
            'published and the check can be run again.'))
        self._checkCancel.setVisible(False)
        self._checkCancel.clicked.connect(
            lambda: self._cancel_running_stage())
        check_row.addWidget(self._checkNotice, 1)
        check_row.addWidget(self._checkCancel, 0)
        layout.addLayout(check_row)

        self.tasks = QListWidget(self)
        self.tasks.setObjectName('engineBranchTaskStateModel')
        self.tasks.setAccessibleName(self.tr('Hidden step state model'))
        self.tasks.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tasks.currentRowChanged.connect(self._on_row_changed)
        self.tasks.hide()
        self.stack = _ShownPageStack(self)
        self.stack.setObjectName('engineBranchPages')
        self.stack.setAccessibleName(
            self.tr('Settings page of the selected step'))
        layout.addWidget(self.stack, 1)

        self._empty = QLabel(
            self.tr('Choose a mesher in Mesh settings to see its steps.'),
            self)
        self._empty.setObjectName('engineBranchEmpty')
        self._empty.setWordWrap(True)
        layout.addWidget(self._empty)

        self._subscribeToStoredState()
        self.refresh()

    # -- state ------------------------------------------------------------- #

    @property
    def engine_id(self) -> str:
        return self._engine_id

    @property
    def task_ids(self) -> tuple[str, ...]:
        return tuple(self._order)

    @property
    def graph(self) -> EngineWorkflowGraph | None:
        return self._graph

    @property
    def workflow_tasks(self) -> tuple[dict, ...]:
        return tuple(self._workflow.get('tasks') or ())

    def page(self, task_id: str):
        return self._pages.get(task_id)

    def hasPage(self, task_id: str) -> bool:
        """Whether ``task_id`` has a page, built or not (builds nothing)."""
        return task_id in self._pages

    def pagesBuilt(self) -> tuple:
        """The task ids whose page has been constructed so far."""
        return tuple(t for t, _p in _built_pages(self))

    # -- construction ------------------------------------------------------ #

    def refresh(self) -> None:
        result = query(self._client, 'mesh.engine.workflow')
        payload = result.payload
        engine_id = str(payload.get('engine_id') or '')
        workflow = payload.get('workflow') or {}
        changed = engine_id != self._engine_id
        digest = hashlib.sha256(json.dumps(
            {'engine_id': engine_id, 'workflow': workflow},
            sort_keys=True, separators=(',', ':'), default=str,
        ).encode('utf-8')).hexdigest()
        gone = []                       # named by the steps still shown
        if digest != self._workflow_digest and not getattr(
                self.window(), '_changingMesher', False):
            gone = typed_titles(self)
        self._workflow = dict(workflow)
        self._engine_id = engine_id
        self._engineName = (
            workflow.get('display_name') or engine_id or self.tr('No mesher'))
        self._updateHeading()
        if digest != self._workflow_digest:
            self._workflow_digest = digest
            self._rebuild(engine_id, workflow)
            if gone:
                # DP-7980. Every known change of mesher stores first or is
                # refused (`typed_values.py`); one that did neither says it.
                messages.warning(self, self.tr('Settings not saved'), self.tr(
                    'The mesher was changed. What was typed on {0} was not '
                    'saved and is gone.').format(', '.join(gone)))
        else:
            # State-only refreshes must not destroy an in-progress editor.
            self._graph = self._build_graph(engine_id)
            self._apply_states()
            self._refresh_page_bodies()
        if changed:
            self.engineChanged.emit(engine_id)

    def _rebuild(self, engine_id: str, workflow: dict) -> None:
        while self.stack.count():
            widget = self.stack.widget(0)
            self.stack.removeWidget(widget)
            widget.deleteLater()
        self.tasks.clear()
        self._warmTimer.stop()
        self._heldSince = None
        self._pageReads = {}
        self._forgetMadePages()
        self._pageSpecs.clear()
        self._pages.clear()
        self._staleBodies = frozenset()
        self._staleStatus = frozenset()
        self._order.clear()
        self._hostOf = {}

        page_classes = BRANCH_PAGES.get(engine_id, {})
        self._graph = self._build_graph(engine_id)
        for task in workflow.get('tasks', ()):
            task_id = task.get('task_id')
            page_class = page_classes.get(task_id)
            if page_class is None:
                # Plan 30 WP-09 (F-17): both engine registries now name every
                # task their workflow declares, so nothing should land here.
                # It stays as a guard against a task added to a descriptor
                # without a page, which would otherwise raise while the tree
                # is being rebuilt.
                continue
            self._pageSpecs[task_id] = (page_class, engine_id)
            # Plan 45. A placeholder holds the page's place in the stack; the
            # page itself is built when first needed (see _LazyPages).
            self.stack.addWidget(QWidget())
            self._pages.mark_pending(task_id)
            self._order.append(task_id)
            item = QListWidgetItem(self._label(task, task_id), self.tasks)
            item.setData(Qt.ItemDataRole.UserRole, task_id)
            item.setToolTip(task.get('description') or '')
        # Plan 50 IP25 (DP-6381). A page that carries other tasks' pages
        # says so; those tasks keep their place here and are built with it.
        for task_id in self._order:
            for hosted in getattr(self._pageSpecs[task_id][0],
                                  'hosted_task_ids', ()) or ():
                if hosted in self._pageSpecs:
                    self._hostOf[hosted] = task_id
        self._apply_states()
        empty = not self._order
        self._empty.setVisible(empty)
        # R78. This is the root cause of R34/R58 -- the grey chip reading
        # `Reference Read`, `Describe Geom`, `Surface Feature` painted across
        # every task page's heading. ``self.tasks`` is the hidden state model:
        # it is built with ``self`` as its parent but is deliberately never
        # added to a layout, so the moment something makes it visible Qt draws
        # it at (0, 0) of the branch view at its own sizeHint -- directly over
        # the heading row. It was hidden in the constructor and then shown
        # again right here on every workflow load. It stays hidden.
        self.stack.setVisible(not empty)
        self._update_run_all(engine_id)
        if self._order:
            self.tasks.setCurrentRow(0)
            # The page on screen exists before this returns; the rest follow
            # one per event-loop turn.
            self._pages._need(self._order[0])
            if self._pages.pending():
                self._warmTimer.start(0)

    def _buildPage(self, task_id: str) -> QWidget:
        """Build the page for ``task_id`` now and put it in its place."""
        host = self._hostOf.get(task_id)
        if host is not None:
            # Plan 50 IP25 (DP-6381). Built by the page that carries it; its
            # slot in the stack keeps the placeholder, because the page is on
            # screen inside its host's.
            self._pages._need(host)
            if task_id in self._pages._pending:
                raise RuntimeError(
                    f'the {host} page did not carry the {task_id} page')
            return dict.get(self._pages, task_id)
        page_class, engine_id = self._pageSpecs[task_id]
        self._pages._pending.discard(task_id)
        try:
            page = self._takeMadePage(task_id)
            if page is None:
                page = self._makePage(page_class, engine_id)
            else:
                self._wirePage(page)
        except BaseException:
            self._pages._pending.add(task_id)
            raise
        dict.__setitem__(self._pages, task_id, page)
        row = self._order.index(task_id)
        current = self.stack.currentIndex()
        old = self.stack.widget(row)
        if old is not None:
            self.stack.removeWidget(old)
            old.deleteLater()
        self.stack.insertWidget(row, page)
        if current >= 0:
            self.stack.setCurrentIndex(current)
        # The pages built earlier were told about the locks as they stood;
        # this one is told now, as the eager build did.
        setter = getattr(page, 'setResultLocked', None)
        if callable(setter):
            try:
                self._sayWhyLocked(task_id, page)
                setter(task_id in self._resultLocked)
            except Exception:                                # noqa: BLE001
                logger.exception('the %s page could not show its lock', task_id)
        self._staleBodies = self._staleBodies - {task_id}
        self._adoptHosted(page)
        if task_id == self._run_all_task_id():
            self._gradeRunAll()
        return page

    def _adoptHosted(self, page) -> None:
        """File the pages ``page`` carries under their own task ids.

        Plan 50 IP25 (DP-6381). Each is wired as a page of its own -- its
        updates, runs, unlocks and refusals reach the branch exactly as they
        did when it had a row -- and told its own task's lock.
        """
        hosted = getattr(page, 'hostedPages', None)
        if not callable(hosted):
            return
        for task_id, embedded in hosted().items():
            if task_id not in self._pageSpecs:
                continue
            self._pages._pending.discard(task_id)
            self._wirePage(embedded)
            dict.__setitem__(self._pages, task_id, embedded)
            setter = getattr(embedded, 'setResultLocked', None)
            if callable(setter):
                try:
                    self._sayWhyLocked(task_id, embedded)
                    setter(task_id in self._resultLocked)
                except Exception:                            # noqa: BLE001
                    logger.exception('the %s page could not show its lock',
                                     task_id)
            self._staleBodies = self._staleBodies - {task_id}
        stop_after = getattr(page, 'stopAfterRequested', None)
        if stop_after is not None:
            stop_after.connect(self.stopAfter)
        stage_mesh = getattr(page, 'stageMeshRequested', None)
        if stage_mesh is not None:
            stage_mesh.connect(self.showStageMesh)

    def hostTask(self, task_id: str) -> str:
        """The task whose page shows ``task_id``'s settings (itself if none)."""
        return self._hostOf.get(task_id, task_id)

    #: DP-7380. Asked before each page is built ahead of need: True while
    #: the mesh of the case just opened still needs this thread. A page a
    #: person or a client asks for is built at once whatever this says.
    pageWarmUpHeld = None
    #: How often a held warm-up asks again, and how long it is held at most.
    HELD_POLL_MS = 50
    HELD_LIMIT_SECONDS = 20.0
    #: DP-7663. Event-loop turns left free between two parts, so that what
    #: else waits for this thread is served before the next part.
    FREE_TURNS = 2
    _freeTurnsLeft = 0
    _heldSince = None
    #: DP-7381. task -> the thread reading what its page asks of the mesh.
    _pageReads: dict = {}

    def _warmUpHeld(self) -> bool:
        held = self.pageWarmUpHeld
        try:
            if not callable(held) or not held():
                return False
        except Exception:                                    # noqa: BLE001
            logger.debug('the warm-up hold could not be asked', exc_info=True)
            return False
        now = time.monotonic()
        if self._heldSince is None:
            self._heldSince = now
        return now - self._heldSince < self.HELD_LIMIT_SECONDS

    def _readsUnderWay(self, task_id: str) -> bool:
        """Whether the page of ``task_id`` still waits for its mesh read,
        started here on a thread the first time."""
        page_class = (self._pageSpecs.get(task_id) or (None,))[0]
        reads = getattr(page_class, 'warmReads', None)
        case = getattr(self._client, 'case_root', None)
        if reads is None or not case:
            return False
        thread = self._pageReads.get(task_id)
        if thread is None:

            def read():
                try:
                    reads(case)
                except Exception:                            # noqa: BLE001
                    logger.debug('the read ahead for the %s page failed',
                                 task_id, exc_info=True)
            thread = threading.Thread(
                target=read, name=f'read-ahead:{task_id}', daemon=True)
            self._pageReads[task_id] = thread
            thread.start()
        return thread.is_alive()

    def _warmTurn(self) -> None:
        """The next part, once what waited during the last one was served.

        DP-7663. Laying out a part follows it, and this timer was due before
        anything else that had come to wait: several parts ran in a row.
        """
        if self._freeTurnsLeft:
            self._freeTurnsLeft -= 1
            self._warmTimer.start(0)
            return
        self._freeTurnsLeft = self.FREE_TURNS
        self._buildNextPage()

    def _buildNextPage(self) -> None:
        """Plan 45. One more page per event-loop turn until all exist."""
        pending = self._pages.pending()
        if not pending:
            return
        # DP-6893. The warm-up timer outlived the case: a branch whose case
        # was closed between two turns built its next page against no
        # session and raised NoOpenCaseError in the event loop.
        from foammesh.view.facade_client import NoOpenCaseError
        try:
            getattr(self._client, 'case_id', None)
        except NoOpenCaseError:
            self._warmTimer.stop()
            return
        if self._warmUpHeld():
            self._warmTimer.start(self.HELD_POLL_MS)
            return
        first = self._run_all_task_id()
        reading = False
        for task_id in ([first] if first in pending else []) + list(
                self._order):
            if task_id in pending:
                if self._readsUnderWay(task_id):
                    reading = True
                    continue
                reading = False
                if not self._makeAhead(task_id):
                    self._pages._need(task_id)
                break
        if self._pages.pending():
            self._warmTimer.start(self.HELD_POLL_MS if reading else 0)

    def makePendingPages(self) -> bool:
        """Make now every page still to be made; whether none is left.

        DP-8795. For a reader of all the pages, the search box.
        """
        from foammesh.view.facade_client import NoOpenCaseError
        if self._pages.pending():
            try:
                getattr(self._client, 'case_id', None)
            except NoOpenCaseError:
                return False
            self._pages.build_all()
            self._warmTimer.stop()
        return not self._pages.pending()

    # -- pages made in turns ------------------------------------------------ #

    #: DP-7663. task -> (page, what the case was at) for the pages made ahead
    #: of need and not yet in the stack.
    _madePages: dict = {}

    def _caseStamp(self):
        """What the open case is at; a page made before a change differs."""
        try:
            return self._client.case_id, self._client.revisions()
        except Exception:                                    # noqa: BLE001
            return None

    def _makeAhead(self, task_id: str) -> bool:
        """Make one part of the page of ``task_id``; False when all are made.

        DP-7663. The Refinement step carries the pages of three tasks: made
        in one turn, with their place in the stack and their locks, they held
        the window for up to a second. Each part is made in a turn of its
        own, and the page is put in its place in the turn after the last.
        """
        task_id = self._hostOf.get(task_id, task_id)
        made = self._madePages.get(task_id)
        if made is None:
            page_class, engine_id = self._pageSpecs[task_id]
            page = self._newPage(page_class, engine_id, in_turns=True)
            self._madePages = {**self._madePages,
                               task_id: (page, self._caseStamp())}
            return True
        more = getattr(made[0], 'makeNextPart', None)
        return more is not None and more()

    def _takeMadePage(self, task_id: str):
        """The page made ahead for ``task_id``, as the case is now, or None."""
        page, stamp = self._madePages.get(task_id, (None, None))
        if page is None:
            return None
        self._madePages = {key: value for key, value
                           in self._madePages.items() if key != task_id}
        more = getattr(page, 'makeNextPart', None)
        while more is not None and more():
            pass
        if stamp is None or stamp != self._caseStamp():
            hosted = getattr(page, 'hostedPages', dict)()
            for each in (page, *hosted.values()):
                each.refresh()
        return page

    def _forgetMadePages(self) -> None:
        made, self._madePages = self._madePages, {}
        for page, _stamp in made.values():
            page.deleteLater()

    def _makePage(self, page_class, engine_id: str) -> QWidget:
        page = self._newPage(page_class, engine_id)
        self._wirePage(page)
        return page

    def _newPage(self, page_class, engine_id: str, *,
                 in_turns: bool = False) -> QWidget:
        # Plan 23 WP7B: the `common.*` qualification pages serve both
        # engines, so the branch supplies the engine rather than the page
        # assuming one. Without this they inherit the base default and a
        # Gmsh case would send its transitions to the snappy workflow --
        # which fails as a *missing* task rather than a wrong one, so it
        # would have been read as an unregistered page.
        #
        # DP-7663. The page is born in the stack: moving a finished page to
        # another parent has Qt style every widget of it a second time.
        # Hidden, because the stack shows its children when it is shown.
        turns = ({'in_turns': True} if in_turns
                 and hasattr(page_class, 'makeNextPart') else {})
        try:
            page = page_class(self._client, self.stack, engine_id=engine_id,
                              **turns)
        except TypeError:
            page = page_class(self._client, self.stack)
        page.hide()
        return page

    def _wirePage(self, page) -> None:
        """Connect a task page's requests to the branch."""
        # R155. `updateRequested` no longer maps straight to `accept`:
        # see _on_task_updated. A run-gated task refuses `accept`, and the
        # refusal used to vanish into the bare except below.
        update_signal = getattr(page, 'updateRequested', None)
        if update_signal is not None:
            update_signal.connect(self._on_task_updated)
        dirty_signal = getattr(page, 'dirtyChanged', None)
        if dirty_signal is not None:
            dirty_signal.connect(self._onPageDirty)
        proposal_signal = getattr(page, 'proposalStored', None)
        if proposal_signal is not None:
            proposal_signal.connect(self._on_proposal_stored)
        # R134. A page that records a setting no run has to judge asks
        # for CONFIGURED rather than the tick, so the outline can show
        # the half-filled glyph R94 added for exactly that case.
        configure_signal = getattr(page, 'configureRequested', None)
        if configure_signal is not None:
            configure_signal.connect(
                lambda tid: self._on_task_transition(tid, 'configure'))
        revert_signal = getattr(page, 'revertRequested', None)
        if revert_signal is not None:
            revert_signal.connect(
                lambda tid: self._on_task_transition(tid, 'revert'))
        unlock_signal = getattr(page, 'unlockRequested', None)
        if unlock_signal is not None:
            # Plan 44 MF18 K2: the page's lock chip asked inline (first
            # press) and was confirmed (second press), so no modal follows.
            unlock_signal.connect(
                lambda tid: self.requestUnlock(tid, confirmed=True))
        run_signal = getattr(page, 'runRequested', None)
        if run_signal is not None:
            run_signal.connect(self._on_run_requested)
        stage_signal = getattr(page, 'stageRunRequested', None)
        if stage_signal is not None:
            stage_signal.connect(self._on_stage_run_requested)
        # DP-123. A page that can refuse the whole-pipeline run says so
        # here, because the button that starts it belongs to this row.
        refusal_signal = getattr(page, 'runAllRefusalChanged', None)
        if refusal_signal is not None:
            refusal_signal.connect(lambda _text='': self._gradeRunAll())

    def _onPageDirty(self, _dirty: bool = False) -> None:
        self.editsChanged.emit()

    def _run_all_task_id(self) -> str:
        """The task the whole-pipeline run is recorded against."""
        specs = getattr(self, '_pageSpecs', None)
        if specs is None:                       # a stand-in with built pages
            for task_id, page in self._pages.items():
                if getattr(page, 'run_all_task_id', None) == task_id:
                    return task_id
        else:
            for task_id in self._order:
                spec = specs.get(task_id)
                if (spec and getattr(spec[0], 'run_all_task_id', None)
                        == task_id):
                    return task_id
        return self._order[0] if self._order else ''

    def _update_run_all(self, engine_id: str) -> None:
        """Show the whole-pipeline button for any engine that has one.

        Plan 26 WP5.3 put it here because snappy's equivalent lived on the
        legacy step bar, which ``_showBranchPage`` hides. It used to stand
        down whenever a mounted page carried its own copy; that copy has since
        moved off the task page, so this is now the only one.
        """
        # Plan 40 UXA4: never drawn in the heading; the footer offers it.
        self._runAll.setVisible(False)
        self._runAllEngine = bool(engine_id) and engine_id in self.RUN_OPERATIONS
        self._gradeRunAll()

    #: Rows nothing follows. Running "to the end" from one of them would
    #: re-run what the user has just judged (Plan 40 UXA4, #24).
    NO_RUN_TO_END_TASKS = frozenset({
        'snappy.qa', 'gmsh.qa', 'common.export'})

    def runToEndOffered(self, task_id: str) -> bool:
        """Whether the footer's drop-down may offer *Run to end* here."""
        from .meshing_method_branch import owning_row

        if not getattr(self, '_runAllEngine', False):
            return False
        row = owning_row(self.engine_id, task_id) or task_id
        return task_id not in self.NO_RUN_TO_END_TASKS             and row not in self.NO_RUN_TO_END_TASKS

    def rowFooterActions(self, task_id: str) -> list:
        """The footer drop-down's page acts for the row *task_id* belongs to.

        Plan 43 LY13 (D4). A row is the set of tasks one press settles, so the
        acts of every member page are offered on the row: *Publish again* is
        the act of ``gmsh.publish``, a substep of *Generate mesh*, and no
        other press performs it. The row's own page comes first.
        """
        from .meshing_method_branch import row_tasks

        order = [task_id] + [name for name in (
            row_tasks(self._engine_id, task_id) or ()) if name != task_id]
        actions: list = []
        seen: set = set()
        for name in order:
            ask = getattr(self._pages.get(name), 'footerActions', None)
            if ask is None:
                continue
            for row in ask():
                if row[0] not in seen:
                    seen.add(row[0])
                    actions.append(row)
        return actions

    def runToEndEnabled(self) -> bool:
        return self._runAll.isEnabled()

    def runToEndTooltip(self) -> str:
        return self._runAll.toolTip() or self.tr(self.RUN_ALL_DESCRIPTION)

    def pressRunToEnd(self) -> None:
        self._runAll.click()

    def moreActions(self, task_id: str = '') -> list:
        """The ... menu: ``(object name, label, enabled, tooltip, callback)``.

        Always the same four rows in the same order (Plan 40 UXA4, #25):
        Revert and edit, Details, Restore previous mesh, Reset page to
        defaults. A row that does not apply is shown disabled with its
        reason rather than left out, so the menu never moves.
        """
        task_id = task_id or self.currentTask()
        page = self._pages.get(task_id)
        asked = {}
        if page is not None and hasattr(page, 'headerActions'):
            try:
                asked = {row[0]: row for row in page.headerActions()}
            except Exception:                                # noqa: BLE001
                asked = {}
        none = self.tr('This page has no settings of its own.')

        def row(name, label):
            return asked.get(name) or (name, label, False, none, None)

        undo = {}
        try:
            undo = self.undoAvailable()
        except Exception:                                    # noqa: BLE001
            undo = {}
        restore = (
            'taskRestorePreviousMesh', self.tr('Restore previous mesh'),
            bool(undo),
            '' if undo else self.tr('There is no unlock to undo.'),
            self.requestUndoUnlock if undo else None)
        return [row('taskRevertAndEdit', self.tr('Revert and edit')),
                row('taskDetails', self.tr('Details…')),
                restore,
                row('taskResetDefaults', self.tr('Reset page to defaults'))]

    def _fillMoreMenu(self) -> None:
        self._moreMenu.clear()
        for name, label, enabled, tooltip, callback in self.moreActions():
            action = self._moreMenu.addAction(label)
            action.setObjectName(name)
            action.setEnabled(bool(enabled) and callback is not None)
            action.setToolTip(str(tooltip or ''))
            if callback is not None:
                action.triggered.connect(
                    lambda _checked=False, cb=callback: cb())

    #: What "Run to end" says about itself when nothing refuses it.
    RUN_ALL_DESCRIPTION = 'Run every stage of the mesher in one go.'

    def runAllRefusal(self) -> str:
        """Why the whole-pipeline run cannot start, asked of the page.

        DP-123. The pages had the answer and shut ``_runStage`` with it --
        a button that is hidden on every Gmsh task page, because none of them
        declares a ``run_stage``. MEASURED on the Gmsh leg of
        `two_solid_block`: the Boundary Layers banner said the run would be
        refused, the Compute note said it in the same words, and "Run to end"
        was live; the run booted WSL, imported the geometry and refused 76 s
        later. The page is asked here instead, so the sentence reaches the
        button the user presses.
        """
        from foammesh.core.facade.typed_values import putting_back
        try:                                                    # DP-9000
            busy = putting_back(self._client.session())
        except Exception:                                    # noqa: BLE001
            busy = ''
        if busy:
            return self.tr(busy)
        ask = getattr(self._pages.get(self._run_all_task_id()),
                      'runAllRefusal', None)
        if not callable(ask):
            return ''
        try:
            return str(ask() or '')
        except Exception:                                    # noqa: BLE001
            return ''

    def _gradeRunAll(self) -> None:
        """Shut "Run to end" when the run would refuse, and say why."""
        # Plan 45. The refusal is the run-all page's to give; a page not built
        # yet grades the button itself the moment it is (``_buildPage``), and
        # is built first in the background chain.
        pending = getattr(self._pages, 'pending', None)
        if pending is not None and self._run_all_task_id() in pending():
            return
        refusal = self.runAllRefusal()
        self._runAll.setEnabled(not refusal)
        refusal = display_unit.in_text(refusal)
        self._runAll.setToolTip(refusal)
        self._runAll.setAccessibleDescription(
            refusal or self.tr(self.RUN_ALL_DESCRIPTION))

    def _build_graph(self, engine_id: str):
        if not engine_id:
            return None
        try:
            from foammesh.core.engine.registry import ENGINE_REGISTRY
            descriptor = ENGINE_REGISTRY.get(engine_id).workflow_descriptor()
        except Exception:
            return None
        graph = EngineWorkflowGraph(descriptor)
        # Restore the persisted task states so reopening a project lands on
        # the same visible stage (§4.2) instead of everything reading LOCKED.
        #
        # R159. Every failure here used to be swallowed, and a graph that
        # restored nothing paints the outline as a branch that has never been
        # run -- completed rows silently back to `not run`, everything after
        # them locked, and no reason anywhere. Whatever went wrong is now said
        # out loud, because the outline is the workflow's memory and a memory
        # that loses entries without saying so cannot be read as a record.
        self._setStateNotice('')
        self._subscribeToChecks()
        self._resultLocked = frozenset()
        self._lockedSteps = frozenset()
        self._publications = {}
        self._strips = {}
        try:
            state_payload = query(
                self._client, 'mesh.workflow.task_state',
                {'engine_id': engine_id}).payload or {}
            snapshot = state_payload.get('state') or {}
            self._checking = dict(state_payload.get('checking') or {})
            self._checkFailures = dict(
                state_payload.get('check_failures') or {})
            self._strips = {
                str(task): dict(record) for task, record in
                (state_payload.get('strips') or {}).items()
                if isinstance(record, dict)}
        except Exception:                                    # noqa: BLE001
            self._setStateNotice(self.tr(
                'Saved task progress for this mesher could not be read, so '
                'the tasks below show as not yet run. Nothing on disk has '
                'been changed.'))
            return graph
        self._resultLocked = frozenset(snapshot.get('locked') or ())
        self._lockedSteps = frozenset(snapshot.get('locked_steps') or ())
        self._publications = {
            str(task): dict(record) for task, record in
            (snapshot.get('publications') or {}).items()
            if isinstance(record, dict)}
        notice = snapshot.get('workflow_reset_notice') or {}
        message = str(notice.get('message') or '')
        if message:
            self._setStateNotice(message)
        if snapshot.get('tasks'):
            try:
                graph.load(snapshot)
            except Exception:                                # noqa: BLE001
                self._setStateNotice(self.tr(
                    'Saved task progress for this mesher did not match the '
                    'current workflow, so the tasks below show as not yet '
                    'run. Meshes and reports are untouched.'))
        return graph

    def _setStateNotice(self, message: str) -> None:
        """Say why the task states below are not the ones last recorded (R159)."""
        notice = getattr(self, '_stateNotice', None)
        if notice is None:
            return
        notice.setText(message)
        notice.setVisible(bool(message))

    def _paintStateNotice(self) -> None:
        """Paint the state notice now, not when the loop next goes idle."""
        notice = getattr(self, '_stateNotice', None)
        if notice is not None and notice.isVisible():
            notice.repaint()

    def taskTitles(self) -> dict:
        """Task id to the human title of the task."""
        titles = {}
        for task in self.workflow_tasks:
            task_id = task.get('task_id')
            if task_id:
                titles[task_id] = task.get('title') or task_id
        return titles

    def visibleTitles(self, task_ids) -> list[str]:
        """Names for ``task_ids`` that the outline shows, each once.

        Plan 40 UXB4. A sentence on the status line or a page may only name
        a step that has a row; a task folded into another row is called by
        that row.
        """
        from .meshing_method_branch import visible_titles
        return visible_titles(self.engine_id, task_ids, self.taskTitles())

    def visibleTitle(self, task_id: str) -> str:
        return self.visibleTitles([task_id])[0]

    def _label(self, task: dict, task_id: str) -> str:
        title = task.get('title') or task_id
        if task.get('optional'):
            title = f'{title} ({self.tr("optional")})'
        return title

    def _apply_states(self) -> None:
        """Disable tasks whose prerequisites are not satisfied (§5.17)."""
        self._lostMeshStep = self._find_lost_mesh_step()
        self._exportsUnchecked = self._holds_a_mesh_no_check_reads()
        self._refresh_page_status()
        self._apply_result_locks()
        if self._graph is None:
            return
        for row, task_id in enumerate(self._order):
            item = self.tasks.item(row)
            if item is None:
                continue
            try:
                state = self._graph.state(task_id)
            except Exception:
                continue
            suffix = _STATE_SUFFIX.get(state, '')
            if task_id in self._checking:
                suffix = self.tr('checking…')
            elif (task_id in self._checkFailures
                  and state not in _CHECK_ANSWERED):
                suffix = self.tr('check not run')
            base = item.text().split(_STATE_SEPARATOR)[0]
            item.setText(f'{base}{_STATE_SEPARATOR}{suffix}' if suffix else base)
            flags = item.flags()
            if (state is TaskState.LOCKED and not self.isRunningRow(task_id)
                    and not self.opensUnchecked(task_id)):
                item.setFlags(flags & ~Qt.ItemFlag.ItemIsEnabled)
            else:
                item.setFlags(flags | Qt.ItemFlag.ItemIsEnabled)

        self._showCheckNotice()
        self._settleHistoricalLabel()
        self._paintStrip()

    #: DP-7719. The steps that write constant/polyMesh, the last one first. (A
    #: Gmsh run that publishes nothing keeps its mesh in its own file.)
    MESH_STEPS = {
        'snappy': ('snappy.layers', 'snappy.snap', 'snappy.castellation',
                   'snappy.base_grid'),
        'gmsh': ('gmsh.publish',)}
    _lostMeshStep = ''

    def lostMeshStep(self) -> str:
        """The done step that made the mesh this case no longer has, or ``''``.

        DP-7719. Unlocking Quality deletes the mesh and leaves the step that
        made it done, so Quality offered a check that could only fail and
        that step still showed the cells of the mesh that is gone.
        """
        return self._lostMeshStep

    def _find_lost_mesh_step(self) -> str:
        from foammesh.core.facade.domain_operations import holds_a_mesh

        try:
            path = getattr(self._client, 'case_path', None)
        except NoOpenCaseError:
            return ''
        if self._graph is None or path is None or holds_a_mesh(path):
            return ''
        made_by = next((
            task for task in self.MESH_STEPS.get(self._engine_id, ())
            if self.is_accepted(task)
            and self.task_state(task) != TaskState.SKIPPED.value), '')
        if not made_by or EngineBranchView._keeps_its_mesh(self, path):
            return ''
        return made_by

    def _keeps_its_mesh(self, path) -> bool:
        """Whether a case without ``constant/polyMesh`` has its mesh anyway."""
        # A mesh for SU2 is the file of its run; its check does not read
        # constant/polyMesh. Asked last: it is a question to the project.
        from foammesh.core.engine.base import OPENFOAM_QA_OPERATION
        from foammesh.core.facade.mesh_presence import native_mesh_artifact
        if self._qa_operation_name() != OPENFOAM_QA_OPERATION:
            return True
        # A run of second order keeps its mesh in its own file and publishes
        # no polyMesh, and meshing again would not change that; the check says
        # what would. An unlock takes that file out of the case's mesh.
        return bool(native_mesh_artifact(path))

    def stepToMesh(self) -> str:
        """The step to open for a mesh to check, ``''`` when there is one.

        DP-8279. After an unlock that is the first step it opened, which has
        only to be run; the last step still done is to be unlocked and done
        again only where no step before the check is open.
        """
        from foammesh.core.facade.domain_operations import (
            CHECK_TASK_OPERATIONS, holds_a_mesh)
        from .meshing_method_branch import owning_row

        makers = self.MESH_STEPS.get(self._engine_id, ())
        made_by = self.lostMeshStep()
        if not made_by:
            try:
                path = getattr(self._client, 'case_path', None)
            except NoOpenCaseError:
                return ''
            if (self._graph is None or path is None or not makers
                    or holds_a_mesh(path) or self._keeps_its_mesh(path)):
                return ''
        for item in self.workflow_tasks:
            task = str(item.get('task_id') or '')
            if (self.task_state(task) == TaskState.STALE.value
                    and task not in CHECK_TASK_OPERATIONS
                    and owning_row(self._engine_id, task)
                    and (task != 'snappy.layers' or self._layers_are_set())):
                return task
            if task in makers[:1]:
                break
        return made_by

    def _layers_are_set(self) -> bool:
        """Whether a group asks for layers: without one that step makes no
        mesh."""
        try:
            groups = (self._client.configuration().get('addLayers') or {}).get(
                'layers') or {}
        except Exception:                                    # noqa: BLE001
            return True
        return any(str(group.get('layerPolicy') or 'grow') == 'grow'
                   and int(group.get('nSurfaceLayers') or 0) > 0
                   for group in dict(groups).values())

    _exportsUnchecked = False

    def opensUnchecked(self, task_id: str) -> bool:
        """Whether ``task_id`` is Export of a mesh that no check can read.

        DP-7997. A Gmsh run whose mesh is kept in its own file only (OpenFOAM's
        was refused, or cannot hold it) leaves nothing for checkMesh to read:
        Quality could never be finished, and Export waited for it although
        the file can be written in every format that holds it.
        """
        return self._exportsUnchecked and task_id == 'common.export'

    def _holds_a_mesh_no_check_reads(self) -> bool:
        if self._engine_id != 'gmsh' or self._graph is None:
            return False
        # DP-8117. Stale too: an earlier mesh was exported, and this one is
        # held by the same check.
        if (not self.blocking_prerequisites('common.export')
                or not self.is_accepted('gmsh.publish')):
            return False
        from foammesh.core.engine.base import OPENFOAM_QA_OPERATION
        from foammesh.core.facade.mesh_presence import (
            holds_only_the_native_mesh)
        try:
            path = getattr(self._client, 'case_path', None)
        except NoOpenCaseError:
            return False
        return (path is not None and holds_only_the_native_mesh(path)
                and self._qa_operation_name() == OPENFOAM_QA_OPERATION)

    def resultStrip(self, task_id: str) -> dict | None:
        """What the step on ``task_id``'s row left, or ``None`` before it ran.

        Plan 40 UXA5. ``{headline, detail, change, tooltip, cells}`` from the
        counts recorded when the step wrote its mesh. A row several tasks
        settle answers with the last of them that left counts, and only while
        that task still holds its result: a step that went stale has no
        numbers to show. The change is against the nearest earlier step that
        left counts.
        """
        from foammesh.core.mesh import stage_strip
        from .meshing_method_branch import row_tasks

        if not task_id or not self._strips:
            return None
        members = row_tasks(self._engine_id, task_id) or (task_id,)
        held = [name for name in members
                if name in self._strips and self.is_accepted(name)]
        if not held or getattr(self, '_lostMeshStep', '') in members:
            return None
        task = held[-1]
        entry = self._strips[task]
        order = [str(item.get('task_id') or '')
                 for item in self.workflow_tasks]
        previous, before = None, ''
        if task in order:
            for name in reversed(order[:order.index(task)]):
                if (name in self._strips and name not in members
                        and self.is_accepted(name)):
                    previous, before = self._strips[name], name
                    break
        titles = self.taskTitles()
        before_title = str(titles.get(before, before)) if before else ''
        return {
            'task_id': task,
            'cells': int(entry.get('cells') or 0),
            'headline': stage_strip.headline(entry),
            'detail': stage_strip.detail(entry),
            'change': stage_strip.change(entry, previous, before_title),
            'tooltip': stage_strip.tooltip(entry, previous, before_title),
        }

    def _paintStrip(self) -> None:
        """Draw the strip of the task on screen, or hide the line."""
        import html

        row = self.tasks.currentRow()
        task_id = self._order[row] if 0 <= row < len(self._order) else ''
        strip = self.resultStrip(task_id)
        if strip is None:
            self._strip.clear()
            self._strip.setVisible(False)
            return
        parts = [f'<span style="font-size:15pt;font-weight:700">'
                 f'{html.escape(strip["headline"])}</span>',
                 html.escape(strip['detail'])]
        if strip['change']:
            parts.append(html.escape(strip['change']))
        self._strip.setText('&nbsp;&nbsp;'.join(parts))
        summary = getattr(self._strip, 'setSummary', None)
        if callable(summary):
            # Plan 44 FX2. Folded, the line is the count and the change; the
            # faces, points, boundary faces and time are one click away.
            # DP-9368. The change has a line of its own: beside the count
            # it was cut in a 1280 x 720 window.
            # Where both fit they share one, and the page under it keeps
            # its room.
            self._strip.joinWhenFits = True
            summary('<br>'.join(
                [parts[0]] + [html.escape(strip['change'])]
                if strip['change'] else parts[:1]))
        self._strip.setToolTip(strip['tooltip'])
        self._strip.setAccessibleDescription(strip['tooltip'])
        self._strip.setVisible(True)

    def _writesMesh(self, task_id: str) -> bool:
        """Whether running ``task_id`` changes the mesh on disk (I2).

        A task with an engine stage other than checkMesh meshes or publishes;
        a settings step, a check and the export do not.
        """
        for task in self.workflow_tasks:
            if task.get('task_id') == task_id:
                stage = str(task.get('engine_stage') or '')
                return bool(stage) and stage != 'checkMesh'
        return False

    def _settleHistoricalLabel(self) -> None:
        """Take the "Previous mesh" label down once its scope is re-run (I2).

        MEASURED on the Gmsh UF20 walk: Quality was unlocked and re-run to
        passed, Export read ready, and the viewport still said "Previous mesh
        -- edits to Quality not applied" until a later mesh run replaced it.
        Only a run that reloads the mesh took the label down, and a check
        does not reload: nothing about the mesh changes, so the mesh on
        screen *is* the current one once the check has passed again.

        So on every repaint of the states: while a step in the unlocked
        scope that writes the mesh has not run again, the label is true and
        stays. Otherwise it goes as soon as a step in the scope has
        completed again, or when no step anywhere is stale. With no
        mesh-writing step in the scope the mesh on screen is the one the
        run line named before the unlock, so that line is put back;
        otherwise the line is left for the run that re-meshed to name.
        """
        scope = tuple(self._historicalScope or ())
        if not scope or self._graph is None:
            return
        from foammesh.app import app

        shown = getattr(getattr(app, 'window', None),
                        'historicalResultShown', None)
        if callable(shown) and not shown():
            # A run, an undo or a case switch has already taken it down.
            self._historicalScope = ()
            return
        writers = [task for task in scope if self._writesMesh(task)]
        if any(not self.is_accepted(task) for task in writers):
            return
        rerun = any(self.is_accepted(task) for task in scope)
        stale = any(
            self.task_state(str(task.get('task_id') or ''))
            == TaskState.STALE.value for task in self.workflow_tasks)
        if not rerun and stale:
            return
        self._historicalScope = ()
        self._labelViewport('clearHistoricalResult', not writers)

    def _checkAnswered(self, task_id: str) -> bool:
        try:
            return self._graph.state(task_id) in _CHECK_ANSWERED
        except Exception:                                    # noqa: BLE001
            return False

    def _showCheckNotice(self) -> None:
        """Say which checks are running, or why one could not (Plan 35 CR2)."""
        if self._checking:
            names = ', '.join(self.visibleTitles(sorted(self._checking)))
            text = self.tr('Checking the mesh in the background: {0}. The '
                           'mesh is published and usable meanwhile.').format(
                               names)
        elif self._checkFailures:
            # DP-8425. The message names the check and says what to do; the
            # code word beside it is for programs. A check that has an answer
            # since is not said to have none.
            text = ' '.join(dict.fromkeys(
                str(failure.get('message') or '').strip()
                or self.tr('{0} could not run. Run it again when ready.')
                .format(self.visibleTitle(task))
                for task, failure in sorted(self._checkFailures.items())
                if not self._checkAnswered(task)))
        else:
            text = ''
        self._checkNotice.setText(text)
        self._checkNotice.setVisible(bool(text))
        self._checkCancel.setVisible(bool(self._checking))

    #: DP-6407. (view, its unsubscribe functions) for every check
    #: subscription, so a closed view's is dropped by the next one.
    _checkLeaves: list = []

    def _subscribeToChecks(self) -> None:
        """Repaint when a background check lands (Plan 35 CR2)."""
        subscribe = getattr(self._client, 'subscribe', None)
        if not callable(subscribe):
            return
        try:
            session = self._client.session()
        except Exception:                                    # noqa: BLE001
            return
        if self._checkSubscription is session:
            return
        from foammesh.core.project import Event

        # DP-6407. The session (and its bus) can outlive this view: a strong
        # closure kept every closed project's branch view. Hold the view
        # weakly; the first event after it goes leaves the bus. (A lambda on
        # ``destroyed`` was itself kept by PySide, one a round.)
        view = weakref.ref(self)
        leave = []

        def landed(*_args, **_kwargs):
            # Delivered from the loop; repaint from the Qt queue.
            owner = view()
            if owner is None or not isValid(owner):
                for unsubscribe in leave:
                    unsubscribe()
                leave.clear()
                return
            QTimer.singleShot(0, owner, weak_slot(owner._checksLanded))

        try:
            unsubscribe = subscribe(Event.ARTIFACT_QUALITY_CHANGED, landed)
        except Exception:                                    # noqa: BLE001
            logger.debug('check results will show on the next refresh',
                         exc_info=True)
            return
        if callable(unsubscribe):
            leave.append(unsubscribe)
            # The bus is the application's (``app._events``), shared by every
            # session and view, and no event may come before the next
            # subscribe: closed views leave it now, and a view that lives on
            # into the next project leaves its old subscription (one closure
            # a round in the live soak, trace-20a).
            kept = []
            for held, gone in EngineBranchView._checkLeaves:
                owner = held()
                if owner is None or owner is self or not isValid(owner):
                    for unsub in gone:
                        unsub()
                    gone.clear()
                else:
                    kept.append((held, gone))
            kept.append((view, leave))
            EngineBranchView._checkLeaves = kept
        self._checkSubscription = session

    def _checksLanded(self) -> None:
        # DP-2815. MEASURED live on the casex pipe reopened after a killed
        # Run to end: the resumed Snap fidelity gate ran and the store moved
        # Snap and Layers to done, and the outline went on painting `8. Snap`
        # and `9. Layers` stale. This repainted the branch's own list only;
        # the outline is rebuilt from `taskChanged`, which nothing sent, so a
        # check that lands in the background -- after an in-session Run to
        # end as well as on reopen -- never reached the rows the user reads.
        try:
            self.refresh_states()
            self.taskChanged.emit(self.currentTask() or '')
        except RuntimeError:
            pass                           # the branch was deleted meanwhile

    def _refresh_page_bodies(self) -> None:
        """Re-read the page on screen, keeping its edits; mark the others.

        DP-1221. MEASURED offscreen (audit probe, snappy Base grid): the
        background estimate stayed hidden after a geometry import and went
        on reading the old count after the geometry was replaced. Import,
        replace and remove reach this branch as a refresh with an unchanged
        workflow, which only repainted the task states, so nothing on a page
        that is worked out from the case was worked out again. The page on
        screen is re-read now -- `refresh_keeping_edits`, so nothing typed is
        lost -- and every other page is re-read when it is next opened rather
        than ten re-reads on every write. DP-7648: the pages it carries are
        on screen with it (Castellation and Snapping on Refinement) and are
        re-read too; they showed the values from before an undo.
        """
        shown = self._shownTaskIds() if self._pages else ()
        stale = set(self._staleBodies)
        for task_id, page in _built_pages(self):
            if shown is None or task_id in shown:
                self._reread_body(task_id, page)
                stale.discard(task_id)
            else:
                stale.add(task_id)
        self._staleBodies = frozenset(stale)

    def forgetTypedValues(self) -> None:
        """DP-7649. The case is closed: no page keeps an unsaved edit, and
        each is read again when it next opens."""
        pages = _built_pages(self)
        for _task_id, page in pages:
            forget = getattr(page, 'forgetTypedValues', None)
            if callable(forget):
                forget()
        self._staleBodies = self._staleBodies | {
            task_id for task_id, _page in pages}
        # DP-7907. What was said of its steps is not said of the next case's.
        self.__dict__.pop('_lockedSaid', None)

    def takeStoredValues(self) -> None:
        """DP-8371. The case is put back to an earlier state: every page shows
        what is stored, and nothing typed before stays."""
        self.forgetTypedValues()
        self._refresh_page_bodies()

    def typedSettings(self) -> dict:
        """What is typed on the pages and not stored, by field id."""
        typed: dict = {}
        for _task_id, page in _built_pages(self):
            if getattr(page, 'is_dirty', False):
                typed.update(page.pending_patch())
        return typed

    def _reread_body(self, task_id: str, page) -> None:
        """One page re-read with its edits kept; a page that raises is
        skipped and named, as `_refresh_page_status` does (DP-142)."""
        try:
            _reload_page_keeping_edits(page)
        except NoOpenCaseError:
            return                                           # DP-6521
        except Exception:                                    # noqa: BLE001
            logger.exception('the %s page could not re-read the case; it '
                             'keeps what it showed', task_id)

    def _refresh_derived(self, page) -> None:
        """What ``page`` works out from the case, worked out again."""
        derived = getattr(page, 'refresh_derived', None)
        if not callable(derived):
            return
        try:
            derived()
        except NoOpenCaseError:
            return                                           # DP-6521
        except Exception:                                    # noqa: BLE001
            logger.exception('a page could not recompute its derived values')

    def _open_page(self, task_id: str, page) -> None:
        """DP-1221. A page opens on the case as it is now: re-read if the
        case changed while it was away, its estimate recomputed if not.
        DP-6271: and its status line re-read if the graph moved meanwhile."""
        if task_id in self._staleStatus:
            self._staleStatus = self._staleStatus - {task_id}
            self._reread_status(task_id, page)
        if task_id in self._staleBodies:
            self._staleBodies = self._staleBodies - {task_id}
            self._reread_body(task_id, page)
        else:
            self._refresh_derived(page)

    def _subscribeToStoredState(self) -> None:
        """Hear every change to the stored case (DP-1221).

        The pattern `domain_regions_page` uses: the bus is told to emit a
        queued signal and nothing else, the subscriptions end with the
        widget, and the callback holds the branch weakly so a branch nobody
        keeps is not kept alive by the bus.
        """
        import weakref

        try:
            from foammesh.app import app
            from foammesh.core.project import Event

            subscribe = getattr(getattr(app, 'events', None), 'subscribe',
                                None)
        except Exception:                                    # noqa: BLE001
            return
        if not callable(subscribe):
            return
        this = weakref.ref(self)

        def changed(**_payload):
            branch = this()
            if branch is None:
                return
            try:
                branch._storedStateChanged.emit()
            except RuntimeError:                  # the branch has gone
                pass

        self._storedStateChanged.connect(
            self._queueDerivedRefresh, Qt.ConnectionType.QueuedConnection)
        try:
            unsubscribes = [subscribe(event, changed) for event in (
                Event.TRANSACTION_APPLIED, Event.UNDONE, Event.REDONE,
                Event.ARTIFACT_RESTORED, Event.ARTIFACT_GEOMETRY_CHANGED,
                Event.PROJECT_OPENED)]
        except Exception:                                    # noqa: BLE001
            return
        self.destroyed.connect(
            lambda *_args, gone=unsubscribes: [undo() for undo in gone])

    def builtModelChanged(self) -> None:
        """DP-8942. Build solid writes no stored setting, so nothing told the
        pages that work something out from the model."""
        self._queueDerivedRefresh()

    def _queueDerivedRefresh(self) -> None:
        """Coalesce a burst of stored-state events into one recompute."""
        if self._derivedRefreshQueued:
            return
        self._derivedRefreshQueued = True
        QTimer.singleShot(0, self, weak_slot(self._onStoredStateChanged))

    def _onStoredStateChanged(self) -> None:
        """The case changed: the page on screen recomputes what it derives
        from it, and the others are re-read when they open (DP-1221)."""
        self._derivedRefreshQueued = False
        try:
            self.stack.currentWidget()
        except RuntimeError:
            return                              # the branch was deleted
        # DP-7648. The pages the shown one carries are on screen too.
        shown = (self._shownTaskIds() or ()) if self._pages else ()
        pages = _built_pages(self)
        self._staleBodies = frozenset(
            task_id for task_id, page in pages
            if task_id not in shown) | self._staleBodies
        for task_id, page in pages:
            if task_id in shown:
                self._refresh_derived(page)

    def _refresh_page_status(self) -> None:
        """Tell the visible page that the graph moved under it.

        Its status line is read once, when the page is built. Without this a
        task went on saying "Locked - complete the prerequisite tasks first"
        long after the prerequisite passed -- the text and the buttons on the
        same page disagreeing about whether the task could be run.

        One page must not be able to take the other nine down with it, so a
        page that raises here is skipped rather than propagated. DP-142: it
        used to be skipped *silently*, and the Export page had been raising
        `RecursionError` on every graph move for as long as the page had
        existed. Two fixes were written for the stale sentence it left on
        screen; both were correct, both were swallowed here, and nothing
        anywhere said so. The page is still skipped -- it is still not worth
        a broken branch -- but now it says which page and why.
        """
        # DP-6271. Only the page on screen (and the pages it carries) re-reads
        # now; the others are marked and re-read when they open, as their
        # bodies are (DP-1221). Every field commit moves the graph, and
        # re-reading all built pages, three times a refresh, held the GUI
        # thread ~550 ms with a 2.59 M-cell mesh on screen (MEASURED live,
        # window leg `large`, 2026-11-12): ~13 status reads a pass, each a
        # task-page query of ~15 ms.
        shown = self._shownTaskIds()
        stale = set(self._staleStatus)
        for task_id, page in _built_pages(self):
            if shown is not None and task_id not in shown:
                stale.add(task_id)
                continue
            stale.discard(task_id)
            self._reread_status(task_id, page)
        self._staleStatus = frozenset(stale)
        self._gradeRunAll()

    def _shownTaskIds(self):
        """The tasks whose pages are on screen: the current page and the
        pages it carries (DP-6381). ``None`` when this view has no stack (the
        stand-ins the unit tests build): every page counts as shown."""
        stack = getattr(self, 'stack', None)
        if stack is None:
            return None
        try:
            on_screen = [(task_id, page) for task_id, page in _built_pages(self)
                         if page is stack.currentWidget()]
        except RuntimeError:
            return set()
        shown = set()
        for task_id, page in on_screen:
            shown.add(task_id)
            shown.update(self._hostedOf(page))
        return shown

    def _reread_status(self, task_id: str, page) -> None:
        """One page's status re-read; a page that raises is skipped and
        named (DP-142)."""
        refresh = getattr(page, 'refresh_status', None)
        if not callable(refresh):
            return
        try:
            refresh()
        except NoOpenCaseError:
            # DP-6521. MEASURED in the Step 6 open/close soak: a refresh
            # queued before File > Close ran after it, and every built page
            # logged a traceback. With no case open there is nothing to read.
            return
        except Exception:                                    # noqa: BLE001
            logger.exception(
                'the %s page could not re-read its status; the rest '
                'of the branch was refreshed without it', task_id)

    def _on_task_updated(self, task_id: str) -> None:
        """Record settings that were saved without a run (R134/R155).

        MEASURED on the Gmsh branch's Compute Mesh: Update was pressed, the
        facade accepted the field patch, and the page header stayed on 'Ready
        to configure.' while the outline row stayed at the not-run circle --
        the `partially filled` glyph R94 added for exactly this case had never
        been seen in six runs. The page emits one signal meaning "these
        settings are accepted", and the branch turned it into the `accept`
        transition for every task. A run-gated task refuses `accept` -- only a
        recorded run may accept it -- and the refusal raised out of `run_sync`
        into a bare `except`, so nothing moved and nothing was said. Settings
        entered against a task that a run must accept are precisely
        CONFIGURED, so that is what gets recorded.
        """
        run_gated = bool(self.task_info(task_id).get('run_gated'))
        self._on_task_transition(
            task_id, 'configure' if run_gated else 'accept', after_save=True)

    def _on_proposal_stored(self, task_id: str) -> None:
        """Record a proposal a page stored of its own accord (DP-6118).

        MEASURED live 2026-11-01 on the CHT tubes: Mesh setup -> Gmsh ->
        Proceed, and before any Gmsh page was opened a modal said `Your
        settings were saved. Layers is not marked done yet, because Sizing
        has still to be completed.` Nobody had saved anything: the Layers
        page, built in the background, proposed one volume's walls for the
        three-volume assembly (DP-2875) and stored them. The transition is
        recorded as for a save; a lock on it is the expected state of a step
        nobody has reached, so it is not announced.
        """
        run_gated = bool(self.task_info(task_id).get('run_gated'))
        self._on_task_transition(
            task_id, 'configure' if run_gated else 'accept', after_save=True,
            announce=False)

    def _heldBy(self, task_id: str) -> list[str]:
        """The rows with a task that ``task_id`` still waits for."""
        graph = self._graph
        if graph is None:
            return []
        try:
            return self.visibleTitles(graph.blocking_prerequisites(task_id))
        except Exception:                                    # noqa: BLE001
            return []

    def _only_out_of_date_holds(self, task_id: str) -> bool:
        """Every step holding ``task_id`` is an optional one an unlock left
        out of date (DP-9077)."""
        graph = self._graph
        try:
            held = graph.blocking_prerequisites(task_id)
            return bool(held) and all(
                graph.state(step) is TaskState.STALE
                and graph.descriptor.task(step).cardinality
                is not TaskCardinality.REQUIRED for step in held)
        except Exception:                                    # noqa: BLE001
            return False

    def _locked_sentence(self, task_id: str) -> str:
        """What a user must do before this task can be marked done.

        Plan 31 DP-39. The prerequisite ids come from the graph, which is the
        only thing that knows which of them are still unaccepted; the names
        come from the workflow document, which is what the outline shows.
        """
        title = self.visibleTitle(task_id)
        # DP-7907. Not "Refinement ..., because Refinement has still to be
        # completed": the page holds several tasks, and names the others.
        names = ', '.join(name for name in self._heldBy(task_id)
                          if name != title)
        if not names:
            return self.tr(
                '{0} is not marked done yet: an earlier step is still '
                'incomplete.').format(title)
        return self.tr(
            '{0} is not marked done yet, because {1} has still to be '
            'completed.').format(title, names)

    def _on_task_transition(self, task_id: str, transition: str, *,
                            after_save: bool = False,
                            announce: bool = True) -> None:
        """Record the §5.17 lifecycle transition through the facade.

        C31-12: scheduled, not blocking. The transition rebuilds the graph and
        repaints the outline, and all of that still happens after the facade
        has answered -- `_transition_recorded` is the tail of the old method,
        unchanged.

        The answer is therefore not available to the caller: this returns as
        soon as the write is scheduled. A caller that has to know whether the
        task is settled before it does the next thing awaits
        `record_transition_async` instead (DP-253).

        Plan 37 UF3 DP-1034. A caller that did not send the transition but
        has to act on it -- Proceed, after the save that sent it -- awaits
        `transitions_landed`. Each scheduled write is tracked until its
        repaint has run, and a second request for the same transition on
        the same task while the first is still in flight joins it: the
        transition is one state change, so sending it twice records nothing
        more and only doubles the invalidation it causes.
        """
        key = (task_id, transition)
        landing = self._landings().get(key)
        if landing is not None and not landing.done():
            return landing
        try:
            future = asyncio.get_running_loop().create_future()
        except RuntimeError:
            future = None

        def settle(accepted) -> None:
            if self._landings().get(key) is future:
                self._landings().pop(key, None)
            if future is not None and not future.done():
                future.set_result(bool(accepted))

        def recorded(result) -> None:
            accepted = False
            try:
                accepted = self._transition_recorded(
                    task_id, result, after_save=after_save,
                    announce=announce)
            finally:
                settle(accepted)

        if future is not None:
            self._landings()[key] = future
        task = submit(self._client, 'mesh.workflow.task_transition', {
            'engine_id': self._engine_id, 'task_id': task_id,
            'transition': transition}, then=recorded)
        if task is None:
            # Written synchronously: the repaint has already run.
            settle(self.is_accepted(task_id))
        else:
            # A write cancelled before it answered never reaches `recorded`,
            # and a waiter must not wait for it for ever.
            task.add_done_callback(
                lambda done: settle(False) if done.cancelled() else None)
        return future

    def _landings(self) -> dict:
        """The transitions still on their way, keyed by (task, transition).

        Created on first use so a view assembled without ``__init__`` (the
        row-lock doubles borrow these methods) still coalesces its presses.

        DP-8104. Those of a case closed meanwhile are not of this one: its
        first save waited for a check of the old project to end.
        """
        try:
            of_case = str(self._client.case_path)
        except Exception:                                   # noqa: BLE001
            of_case = None                       # no case open, or a double
        if self.__dict__.get('_landingCase') != of_case:
            self._landingCase, self._landing = of_case, {}
        return self.__dict__.setdefault('_landing', {})

    async def transitions_landed(self) -> bool:
        """Wait until every transition this branch has scheduled has landed.

        Plan 37 UF3 DP-1034. A page save emits `updateRequested`, and the
        branch answers it with a scheduled `configure` (or `accept`) that
        nobody awaited: the settle that followed read the graph from before
        it -- the edited task still PASSED -- and moved on without running.
        MEASURED in the user's report: back to a meshed step, edit, Proceed,
        and the mesh on screen was the one made with the old settings.

        Returns whether every transition that was waited on was accepted.
        """
        accepted = True
        while True:
            pending = [future for future in self._landings().values()
                       if not future.done()]
            if not pending:
                return accepted
            results = await asyncio.gather(*pending, return_exceptions=True)
            accepted = accepted and all(result is True for result in results)

    def _transition_recorded(self, task_id: str, result, *,
                             after_save: bool = False,
                             announce: bool = True) -> bool:
        """Repaint on the facade's answer, and say whether it took it."""
        if closed_case.left():                              # DP-8104
            logger.info('%s: its case was closed: %s', task_id,
                        getattr(result, 'message', '') or 'recorded')
            return False
        accepted = getattr(result, 'status', 'accepted') == 'accepted'
        if not accepted:
            # R180. The facade refuses a transition by raising, so the
            # `except` this used to have was the path every refusal
            # actually took -- and it discarded the sentence saying why.
            # A refusal now arrives as a result carrying that sentence,
            # so both shapes of refusal are said out loud in one place.
            # A row that will not move says what stopped it.
            message = str(getattr(result, 'message', '')
                          or self.tr('The transition was rejected.'))
            # Plan 31 DP-39, MEASURED on every Gmsh run of the `t3` and
            # `t3-redo` legs. `after_save` is reached only from
            # `updateRequested`, which a page emits *after* the facade
            # accepted its field patch -- so the settings are on disk and
            # the only thing refused is the tick. Reporting that as
            # `Task state / task is locked by prerequisites:
            # gmsh.boundary_layers` told the user their save had failed
            # when it had not, named the task they were already looking
            # at rather than the one holding it, and offered no way on.
            if (after_save and not announce
                    and 'locked by prerequisites' in message):
                logger.info('%s: a proposal was stored; the task stays '
                            'locked: %s', task_id, message)
            elif (after_save and 'locked by prerequisites' in message
                    and self._only_out_of_date_holds(task_id)):
                # DP-9077. An unlock left them out of date; the next run
                # takes them along, and there is nothing to complete there.
                logger.info('%s: saved; an out-of-date step is taken by the '
                            'run: %s', task_id, message)
            elif after_save and 'locked by prerequisites' in message:
                # DP-7717. Once for as long as the same steps hold it: every
                # accepted row of a table is a save, and each one opened it.
                # DP-7907. And once for a page: two fields of Refinement are
                # settings of two tasks, and each opened the same box. A task
                # that waits only for another one of its own page is a step
                # that has not run yet, which the page itself says.
                sentence = self._locked_sentence(task_id)
                said = self.__dict__.setdefault('_lockedSaid', {})
                known = sentence in said.values()
                said[task_id] = sentence
                if self._heldBy(task_id) == [self.visibleTitle(task_id)]:
                    logger.info('%s: saved; it waits for its own page: %s',
                                task_id, message)
                elif not known:
                    messages.warning(
                        self, self.tr('Settings saved'),
                        self.tr('Your settings were saved. ') + sentence)
            elif self._is_check_task(task_id):
                # Plan 37 UF4 DP-1025. A check that stopped Check & Proceed
                # is titled as that, not as an internal "Task state"; the
                # facade's sentence already says what failed and what to do.
                messages.warning(
                    self, self.tr('Quality check did not finish'), message)
            elif 'locked by prerequisites' in message:
                # DP-8117. The step that holds it, by its tab; the states
                # here may be older than the refusal.
                self._graph = self._build_graph(self._engine_id)
                messages.warning(self, self.tr('Step not done yet'),
                                 self._locked_sentence(task_id))
            else:
                messages.warning(self, self.tr('Task state'), message)
        self._graph = self._build_graph(self._engine_id)
        self._apply_states()
        self.taskChanged.emit(task_id)
        return accepted

    async def record_transition_async(self, task_id: str, transition: str, *,
                                      after_save: bool = False) -> bool:
        """Record the transition and wait for the facade to answer it.

        DP-253. MEASURED on the guided walk, `pipe` for Gmsh: the press on
        `3. Preparation` accepted the task hosted there, asked one line later
        whether it was accepted, was told no, and stopped without a word --
        and the outline then drew the row it had refused to open as unlocked,
        because the write it had not waited for landed a moment later.

        `_on_task_transition` schedules the write (C31-12) so a Qt slot does
        not freeze on it, which is right for a slot and wrong for a caller
        that has to branch on the outcome: the state it reads is the state
        from before the transition. The wizard is a coroutine and can wait, so
        this is the same write awaited, with the same repaint after it, and
        the answer handed back the way `run_stage_async` hands back its own.

        A client with no `run` is a test double or a window with no loop
        (`submit` says so in as many words); there the scheduled write has
        already run synchronously by the time this returns, so the recorded
        state is the one to report.
        """
        from foammesh.core.facade.errors import FacadeError
        from foammesh.view.facade_client import FailedResult

        runner = getattr(self._client, 'run', None)
        if runner is None:
            self._on_task_transition(task_id, transition,
                                     after_save=after_save)
            return self.is_accepted(task_id)
        # Plan 37 UF3 DP-1034. The same transition already in flight is
        # joined rather than sent again, and anything else scheduled is let
        # land first, so this one is answered against the graph those
        # writes left and not overtaken by them.
        landing = self._landings().get((task_id, transition))
        if landing is not None and not landing.done():
            await landing
            return self.is_accepted(task_id)
        await self.transitions_landed()
        try:
            result = await runner('mesh.workflow.task_transition', {
                'engine_id': self._engine_id, 'task_id': task_id,
                'transition': transition})
        except FacadeError as error:
            result = FailedResult(error)
        # A refusal is said in a box; it is opened with no task current.
        return await modal(self._transition_recorded, task_id, result,
                           after_save=after_save)

    #: Engine id -> the facade operation that runs its whole pipeline. An
    #: engine absent here renders no run button.
    #:
    #: Plan 26 WP5.3. Snappy's whole-pipeline run already existed and worked --
    #: ``StepManager._finishPipeline`` calls ``generate_dictionaries`` then
    #: ``run_pipeline``, fired by "Finish all steps" and the wizard's
    #: "Run & Proceed". The defect was placement: that trigger lives on the
    #: legacy step bar, and ``_showBranchPage`` calls ``hideAll()``, so the
    #: button vanished the moment a user navigated by the snappy tree tokens.
    #: This is additive -- the per-stage buttons and the Finish path both stay.
    #:
    #: Plan 30 WP-03 (F-03). Both entries are the same operation now. Gmsh's
    #: run button used to press ``mesh.gmsh.run``, a second orchestrator that
    #: ran Gmsh whatever the case held; that name survives only as a
    #: deprecated alias, and nothing shipped should still be calling it.
    RUN_OPERATIONS: dict[str, str] = {
        'gmsh': 'workflow.run_pipeline',
        'snappy': 'workflow.run_pipeline',
    }
    #: Extra parameters the whole-pipeline run needs per engine. Snappy's
    #: pipeline operation takes an execution mode; Gmsh's atomic run does not.
    RUN_PARAMETERS: dict[str, dict] = {'snappy': {'mode': 'auto'}}
    #: Engine id -> awaitable that runs that engine's *complete* mesh the way
    #: the window does it (dictionaries, the qualified DAG, verdict, reload).
    #: Installed by the step manager; a branch without one falls back to the
    #: bare facade operation.
    pipeline_runners: dict = {}
    #: Engine id -> awaitable writing the dictionaries that engine's stages
    #: mesh from, over the domain the window reads off the Base grid page.
    #: Installed by the step manager for the engines that need them; a branch
    #: without an entry runs the stage on what is already on disk.
    #:
    #: DP-256. A stage started from a branch row is the same run as a stage
    #: started from the legacy page, and only the legacy page generated
    #: first. One engine needs it, the window is the only surface that knows
    #: the domain, so the window hands the run in rather than this widget
    #: keeping a second opinion about where the block is.
    stage_dictionaries: dict = {}
    #: What the writes of one press have said, or None between two presses.
    told_in_act = None
    ACCEPTED_STATES = frozenset(
        {'passed', 'warning', 'skipped', 'completed', 'waived'})

    async def _write_stage_dictionaries(self, stage: str) -> str:
        """Write the dictionaries ``stage`` meshes from; '' when it worked.

        DP-256. MEASURED by the footer-only walk on `pipe` for snappy: the
        press of `Generate grid & Proceed` on `5. Base grid` committed the
        fields, ran nothing and did not advance, and the case was left with
        no `system/blockMeshDict` and no run log. `workflow.run_stage`
        refuses a stage whose dictionary is not on disk -- "blockMeshDict is
        required; generate dictionaries first" -- and every other route to a
        snappy run writes them first: the legacy Base grid page does it in
        `_generate`, the window's pipeline does it in `_finishPipeline`.
        This route did not, so the guided snappy workflow could not mesh at
        all.

        The dictionaries are rewritten on every run rather than only when
        one is missing: the press that gets here is the press that saved the
        fields it is about to mesh with, and a dictionary from the run
        before is exactly what `_on_run_requested` already refuses to mesh
        against.
        """
        from foammesh.core.facade.errors import FacadeError
        from foammesh.core.jobs.pipeline_cancel import PipelineCancelled

        writer = _stage_writer(self)
        # checkMesh reads a mesh, it does not mesh from a dictionary.
        if writer is None or stage == 'checkMesh':
            return ''
        try:
            await writer()
        except PipelineCancelled:
            raise           # DP-9267: a Cancel is not a file that failed
        except (FacadeError, OSError, TypeError, ValueError) as error:
            # A domain that cannot be read is a sentence about the Base grid
            # page, not a traceback: `_snappyDomainBounds` raises it in those
            # words and this is the one place it can be said out loud.
            return str(error)
        except Exception as error:                           # noqa: BLE001
            # DP-1223. MEASURED by reading the route through: anything else
            # the writer raised (an AttributeError from a window half torn
            # down, say) escaped the run before the guard was released, so
            # the progress modal stayed up over a run that never started and
            # every later press was refused as "already running". It is a
            # failure like the others, said like them, with the trace logged.
            logger.exception('writing the %s dictionaries failed', stage)
            tr = getattr(self, 'tr', None) or (lambda text: text)
            return tr('The dictionaries for %s could not be written: %s'
                      ) % (stage, error_words(error))
        return ''

    def _on_run_requested(self, task_id: str) -> None:
        """Run the selected engine's atomic stage; failures stay actionable."""
        # DP-123. A shut button is the first answer; this is the second, for
        # a state that changed after it was graded. Refusing here costs
        # nothing, and the run it replaces costs a WSL boot and an import.
        refusal = self.runAllRefusal()
        if refusal and task_id == self._run_all_task_id():
            self._gradeRunAll()
            self._report_run(refusal, failed=True)
            return

        runner = self.pipeline_runners.get(self._engine_id)
        if runner is not None:
            # The window's run generates the dictionaries first and shows the
            # verdict after. The tree's button used to call the pipeline
            # directly, so a snappy run from here meshed against stale
            # dictionaries or none at all.
            self._run_task = asyncio.ensure_future(
                self._run_pipeline(runner, task_id))
            return

        operation = self.RUN_OPERATIONS.get(self._engine_id)
        if operation is None:
            return

        def on_result(result):
            payload = getattr(result, 'payload', {}) or {}
            if getattr(result, 'status', '') == 'accepted':
                # F-09. This used to be a modal raised over the viewport that
                # was, at that moment, drawing the mesh the sentence was about.
                # `_reload_mesh` below shows the mesh; the strip says which run
                # made it, in the bottom bar, without taking the window away.
                #
                # Plan 31 CP-07 item 6. It also says whether the run was
                # serial or parallel and on how many workers, and offers the
                # log. Both were in this payload already; the only place the
                # split had ever been visible was the processor* directories.
                # DP-6483. The sentence says "See the Console": put it there.
                console = self._console()
                for line in (warning_lines(payload)          # DP-8077
                             + layer_warning_lines(payload)  # DP-8200
                             + moved_seed_lines(payload)     # DP-9187
                             + missing_lines(payload)        # DP-8181
                             if console is not None else ()):
                    console.append(display_unit.in_text(line))
                self._report_run(
                    ' '.join([describe_result(payload),
                              *missing_lines(payload)]),
                    log=newest_log(payload))
            elif self._was_cancelled(payload):
                self._report_cancelled_stage(
                    self.tr('The run'), kept=(payload.get('kept_stages')
                                              if not payload.get('earlier_mesh')
                                              else None))
            else:
                from .run_follower import refused_before_start
                # DP-6487. A refused run reads "not started", not "failed".
                self._report_run(str(payload.get('reason') or '').strip()
                                 if refused_before_start(payload) else
                                 describe_result(payload, failed=True),
                                 failed=True, log=newest_log(payload))
                self._warn_failure(
                    self.tr('Mesh run'), payload, result,
                    self.tr('The run could not start.'))
            # The gate's verdict rides back on the payload. It was being
            # dropped here, so the only path that ever reached the strip was
            # accepting a refusal -- and a run that passed left the strip
            # on its dormant no-mesh line over the mesh it had just made.
            # Published
            # on refusal too: that is precisely when a user needs the numbers.
            self._publish_verdict(payload)
            if getattr(result, 'status', '') == 'accepted':
                self._reload_mesh()
            self._graph = self._build_graph(self._engine_id)
            self._apply_states()
            self._noticeSkippedSnapshots(baseline, payload)
            self.taskChanged.emit(task_id)

        baseline = self._skipBaseline()
        # DP-506. The Console shows the run while it runs, as the window's
        # own pipeline run does; the subscription ends with the result.
        unsubscribe = self._stream_to_console()
        finish = on_result

        def on_result(result):
            unsubscribe()
            if closed_case.left():                          # DP-8104
                return
            finish(result)

        # The run operations have async facade handlers; run_sync raises.
        task = _submit(self._client, operation,
                       {**(self.RUN_PARAMETERS.get(self._engine_id) or {}),
                        **stage_timeout_parameters()},
                       on_result)
        if task is not None:
            self._run_task = task

    def _on_stage_run_requested(self, task_id: str, stage: str) -> None:
        """Run one engine stage. WP5.2's alternative to implicit execution."""
        if not stage:
            return
        # checkMesh is not a `workflow.run_stage` stage: it is `mesh.check`,
        # which writes the report the QA row and the summary read, and (D23)
        # records the QA task. A `failed` status there is a verdict on the
        # mesh, not a run that did not happen.
        is_check = stage == 'checkMesh'
        operation = (self._qa_operation_name() if is_check
                     else 'workflow.run_stage')
        parameters = {} if is_check else {'stage': stage}
        parameters.update(stage_timeout_parameters())
        # R101. "Run this step" runs exactly what `Run & Proceed` runs and was
        # just as silent about it, so it gets the same modal and the same
        # one-press-one-run guard.
        if self._stage_running:
            return
        self._stage_running = True
        progress = self._open_stage_progress(task_id, stage)
        unsubscribe = self._stream_to_console()

        def released():
            """Give the window back. Idempotent: two callers may reach it."""
            self._stage_running = False
            unsubscribe()
            progress.close()

        def on_result(result):
            released()
            if closed_case.left():                          # DP-8104
                return
            payload = getattr(result, 'payload', {}) or {}
            if getattr(result, 'status', '') == 'accepted':
                self._report_run(self._with_region_warnings(
                    self.tr('%s completed.') % _step_name(stage), payload))
            elif self._was_cancelled(payload):
                self._report_cancelled_stage(stage)
            elif is_check and isinstance(payload.get('parsed'), dict):
                messages.warning(
                    self, self.tr('Mesh check'),
                    self.tr('checkMesh reported problems with this mesh; '
                            'see the Quality tab.'))
            else:
                self._warn_failure(
                    self.tr('Mesh step'), payload, result,
                    self.tr('The step could not run.'), stage=stage)
            self._publish_verdict(payload)
            if getattr(result, 'status', '') == 'accepted' and not is_check:
                self._reload_mesh()
                if self._engine_id == 'snappy':
                    self._labelViewport('nameStageResult', stage)
            # DP-1220: the re-read keeps what was typed while it ran.
            _reload_page_keeping_edits(_page_of(self, task_id))
            self._graph = self._build_graph(self._engine_id)
            self._apply_states()
            self._noticeSkippedSnapshots(baseline, payload)
            self.taskChanged.emit(task_id)

        baseline = self._skipBaseline()

        def start() -> None:
            # Plan 42 SG18. checkMesh goes through the one check action the
            # Quality page and the Mesh menu use; a stage is a stage run.
            if is_check:
                from foammesh.view.mesh_check_action import run_mesh_check

                task = run_mesh_check(self._client, on_result,
                                      operation=operation,
                                      parameters=parameters)
            else:
                task = _submit(self._client, operation, parameters,
                               on_result)
            if task is None:
                # R101. `_submit` returns None only when it already ran the
                # operation synchronously, so the run is over by the time we
                # get here -- give the window back rather than leaving the
                # guard set for the life of the page. Idempotent with
                # `on_result`.
                released()
                return
            self._stage_task = task
            # R101. A run that dies without ever producing a result must not
            # leave a modal with no way out and a button that never re-arms.
            task.add_done_callback(lambda _task: released())

        # DP-256. "Run this step" is the other door onto the same run, and it
        # had the same hole: the stage was submitted against whatever
        # dictionaries happened to be on disk, which on a case that has never
        # been meshed is none at all.
        # DP-1220. And it ran without saving the page it was pressed on, so
        # an edit not yet saved is saved first -- awaited, which is why a
        # page with one takes the asynchronous road even with no writer.
        needs_save = _page_needs_save(self, task_id)
        if not needs_save and (is_check or _stage_writer(self) is None):
            start()
            return

        from foammesh.core.jobs import pipeline_cancel

        async def generate_then_run() -> None:
            started = False
            failure = ''
            try:
                failure = await _save_page_edits(self, task_id, stage)
                if not failure and not is_check:
                    failure = await self._write_stage_dictionaries(stage)
                if not failure:
                    start()
                    started = True
            except pipeline_cancel.PipelineCancelled:           # DP-9267
                self._report_cancelled_stage(stage)
            except Exception as error:                       # noqa: BLE001
                # DP-1223. Whatever goes wrong before the run starts, the
                # guard and the modal are given back and the reason is said.
                logger.exception('the %s run could not start', stage)
                failure = self.tr('The step could not run: %s') % (
                    error_words(error))
            finally:
                if not started:
                    released()
            if failure:
                await modal(lambda: messages.warning(
                    self, self.tr('Mesh step'), failure))

        self._stage_task = asyncio.ensure_future(generate_then_run())

    async def _run_pipeline(self, runner, task_id: str) -> None:
        """Run the window's own pipeline. It draws its own result.

        DP-128. This used to call `_reload_mesh` here as well, and the two
        draws fought: the runner drew the artifact *this* run produced, named
        it, and then this line re-read `constant/polyMesh` over the top of it
        -- twice the read, and the viewport blank for the whole of the second
        one. Worse on a refusal, where the runner deliberately takes the
        failed run's mesh down and offers the previous one *by name*: this
        line put that previous mesh straight back up, silently, underneath
        the new run's verdict. That is the F-37 confusion `loadResult` exists
        to prevent, reintroduced by its own caller.

        `_reload_mesh` still runs for the two paths that genuinely have no
        other draw -- the bare facade run and a single stage run.
        """
        baseline = self._skipBaseline()
        try:
            await runner()
        finally:
            if not closed_case.left():                      # DP-8104
                self.refresh_states()
                self._noticeSkippedSnapshots(baseline)
                self.taskChanged.emit(task_id)

    # -- task state queries for the wizard --------------------------------- #

    def task_info(self, task_id: str) -> dict:
        for task in self.workflow_tasks:
            if task.get('task_id') == task_id:
                return dict(task)
        return {}

    def task_state(self, task_id: str) -> str:
        if self._graph is None:
            return ''
        try:
            return str(self._graph.state(task_id).value)
        except Exception:  # noqa: BLE001 - an unknown task has no state
            return ''

    def is_accepted(self, task_id: str) -> bool:
        return self.task_state(task_id) in self.ACCEPTED_STATES

    @staticmethod
    def _hostedOf(page) -> dict:
        hosted = getattr(page, 'hostedPages', None)
        return hosted() if callable(hosted) else {}

    # -- Plan 50 IP25 (DP-6383): stop after castellation ------------------- #

    def stopAfter(self, task_id: str) -> None:
        """Run the row's stages up to ``task_id`` and stop there."""
        try:
            self._stop_after_task = asyncio.ensure_future(
                self.stop_after_async(task_id))
        except RuntimeError:
            logger.warning('no event loop to run up to %s', task_id)

    async def stop_after_async(self, task_id: str) -> bool:
        """Run each stage of ``task_id``'s row in order, up to and including
        it, and stop: *Stop after castellation* leaves the castellated mesh
        in the case and on screen, before the snap.

        A stage before the target that is already accepted is not run again
        (the feature edges extracted once stay extracted); the target always
        runs. A stage that fails ends the walk, and the answer is False.
        """
        from .meshing_method_branch import owning_row, row_tasks

        row = owning_row(self._engine_id, task_id) or task_id
        members = list(row_tasks(self._engine_id, row) or (row,))
        if task_id not in members:
            members = [task_id]
        self.told_in_act = set()
        try:
            async with one_command(self) as command:            # DP-8696
                for member in members[:members.index(task_id) + 1]:
                    if member != task_id and self.is_accepted(member):
                        continue
                    page = self._pages.get(member)
                    stage = getattr(page, 'run_stage', None) or ''
                    if not stage:
                        continue
                    if not await self.run_stage_async(member, stage):
                        return False
                command.finished = True
            return True
        finally:
            self.told_in_act = None

    def showStageMesh(self, stage: str, root: str) -> None:
        """Draw the kept mesh of ``stage`` (a stage snapshot) from ``root``."""
        from foammesh.app import app

        manager = getattr(getattr(app, 'window', None), 'meshManager', None)
        if manager is None or not root:
            return
        label = self.tr('Castellation') if stage == 'castellation' else stage
        try:
            self._reload_task = asyncio.ensure_future(
                manager.load(0, root=root, stage=label))
        except RuntimeError:
            logger.warning('no event loop to draw the %s mesh', stage)

    def is_runnable(self, task_id: str) -> bool:
        if self._graph is None:
            return False
        try:
            return bool(self._graph.is_runnable(task_id))
        except Exception:  # noqa: BLE001
            return False

    def blocking_prerequisites(self, task_id: str) -> tuple:
        """The tasks holding this one shut, as the graph counts them.

        DP-144. The step manager counted them itself, from `depends_on` and
        `is_accepted`, and so named the optional steps the graph stopped
        counting -- "Compute Mesh is waiting on Periodic Pairs".
        """
        if self._graph is None:
            return ()
        try:
            return tuple(self._graph.blocking_prerequisites(task_id))
        except Exception:  # noqa: BLE001
            return ()

    def awaitedCheck(self) -> str:
        """DP-9456. The check of Quality that Export still waits for once the
        mesh check has passed, said by its name; ``''`` when it waits for
        another step."""
        from foammesh.core.workflow.step_tabs import ROW_TASKS
        head, *checks = next(
            (row for row in (ROW_TASKS.get(self._engine_id) or {}).values()
             if 'common.summary' in row), (None,))
        if head is None or not self.is_accepted(head):
            return ''
        missing = next((task for task in checks
                        if not self.is_accepted(task)), None)
        if missing is None:
            return ''
        name = {'common.fidelity': self.tr('geometry fidelity check'),
                'common.resolution': self.tr('resolution check'),
                'common.summary': self.tr('summary of the checks')}.get(
                    missing, self.visibleTitle(missing))
        if self._checking or self._checksRun():
            return self.tr('Waiting for the {0}.').format(name)
        failed = str((self._checkFailures.get(missing) or {}).get(
            'message') or '').strip()
        return failed or self.tr(
            'The {0} has not run yet: press Check & Proceed on '
            'Quality.').format(name)

    def _checksRun(self) -> bool:
        """Asked now. The checks behind the mesh check are started with its
        answer, and the rows are read again a moment later: Export said in
        between that they had not run and were to be pressed for."""
        try:
            return bool((query(self._client, 'mesh.workflow.task_state', {
                'engine_id': self._engine_id}).payload or {}).get('checking'))
        except Exception:                                    # noqa: BLE001
            return False

    def refresh_states(self) -> None:
        """Re-read the persisted task states and repaint the rows."""
        self._graph = self._build_graph(self._engine_id)
        self._apply_states()

    #: R101. Whether a stage run started here is still in flight. A stage that
    #: shows nothing while it works is pressed again, and the second press
    #: used to start a second run of the same stage on the same case.
    _stage_running = False
    #: DP-8273. Whether the last run of the open step was stopped by the
    #: person: nothing is to fix then.
    run_was_cancelled = False

    def _open_stage_progress(self, task_id: str, stage: str):
        """Put a stage run on screen the way every other long stage does.

        R101. MEASURED on Surface Features & Refinement: `Run & Proceed` ran
        surfaceFeatures for about a minute with no modal, no busy cursor and
        nothing but small status text in the bottom-right corner, while Base
        Grid, Mesh quality, Export and Load Mesh all raise this same dialog.
        A minute of an apparently idle window reads as a dead button.

        Cancelable (F-22). It was not, because `workflow.run_stage` was said
        to have no cancel path -- but the stage reaches the machine through the
        job manager, which owns the process group it launched, so stopping it
        is one facade call for snappy and for Gmsh alike. A modal with no way
        out over a stage that runs for minutes is the worse defect.

        `autoCloseOnCancel` is off: cancelling is a request, and the dialog
        stays up saying so until the run actually ends and `released()` closes
        it, rather than vanishing over a process that is still running.
        """
        # DP-8551. How the run before it ended is not said over this one.
        from foammesh.app import app
        from .notification_centre import drop_outcome
        bar = getattr(getattr(app, 'window', None), 'statusBar', None)
        if callable(bar):
            drop_outcome(bar())
        from foammesh.view.workflow_controls.lock_refusal import tab_name
        title = tab_name(                                       # DP-9400
            self.task_info(task_id).get('title') or stage)
        progress = ProgressDialog(self, self.tr('Running %s') % title,
                                  cancelable=True, autoCloseOnCancel=False, modal=True)
        progress.setLabelText(
            self.tr('%s is running. This can take a few minutes.')
            % tab_name(_step_name(stage)))
        progress.cancelClicked.connect(
            lambda: self._cancel_running_stage(progress))
        progress.open()
        return progress

    def _cancel_running_stage(self, progress=None) -> None:
        """Stop the running stage from the surface that is reporting it.

        Everything this branch runs -- a snappy stage, a Gmsh run, a mesh
        check -- goes to the machine through the job manager, so one cancel
        reaches the WSL process group and the Gmsh runner both.
        """
        if progress is not None:
            progress.setLabelText(self.tr('Stopping the run…'))
        client = self._client
        canceller = getattr(client, 'cancel_active_jobs', None)
        if canceller is None:
            canceller = getattr(client, 'cancel_active_job', None)
        if canceller is None:
            return
        try:
            self._cancel_task = asyncio.ensure_future(canceller())
        except RuntimeError:
            # No running loop (bare construction in tests).
            pass

    @staticmethod
    def _was_cancelled(payload: dict) -> bool:
        """Whether this run ended because the user stopped it (C31-12).

        MEASURED against the facade: a cancelled stage comes back as
        `status='failed'` with `payload['job']['status'] == 'cancelled'` and
        no `reason` -- the same shape a crashed utility produces minus the
        message. The job's own status is the only thing that distinguishes
        them, so it is what is read. One stopped between two of its steps
        (DP-8273) has no job, and says so itself.
        """
        from .run_follower import _cancelled
        return _cancelled(payload)

    @staticmethod
    def _console():
        """The window's Console, or ``None`` when there is no window."""
        from foammesh.app import app

        try:
            return getattr(app, 'consoleView', None)
        except (AttributeError, RuntimeError):
            # `app.consoleView` reads through a window that may not exist.
            return None

    def _stream_to_console(self):
        """Put the running job's output in the Console; returns the undo.

        DP-506 (MA-02). The window's whole-pipeline run subscribes the Console
        to ``JOB_OUTPUT``; the branch's stage runs did not, so a stage the
        guided route ran left the Console empty. MEASURED on S1_box_cavity:
        castellation died with a ``FOAM FATAL ERROR`` in its log and nothing
        at all in the pane beside the failure.
        """
        from foammesh.core.project import Event

        subscribe = getattr(self._client, 'subscribe', None)
        console = self._console()
        if not callable(subscribe) or console is None:
            return lambda: None
        try:
            unsubscribe = subscribe(
                Event.JOB_OUTPUT,
                lambda **event: console.append(str(event.get('line', ''))))
        except Exception:                                   # noqa: BLE001
            # No session to listen to (a client double, a closed case).
            return lambda: None
        return unsubscribe if callable(unsubscribe) else (lambda: None)

    def _warn_failure(self, title: str, payload: dict, result,
                      fallback: str, *, stage: str = '') -> None:
        """Say why a run failed: the stage, its cause, and where its log is.

        DP-506 (MA-02). This was one sentence -- the payload's ``reason`` or
        "The stage could not run." -- and a failed stage carried no reason,
        so the S1 and S4 castellation failures said exactly that over a log
        naming the unknown region and the valid ones. The facade now reads
        the cause out of the log; this puts it in the modal, names the log
        and its job, keeps the long diagnostic behind **Details**, and writes
        the same cause into the Console so it outlives the modal.
        """
        stage = _step_name(stage)                               # DP-8471
        reason = str(payload.get('reason') or getattr(result, 'message', '')
                     or fallback)
        # DP-1081. A disk refusal carries its reason as a code ('free_space'),
        # which this printed as the whole message.
        disk = self.insufficientDiskText(
            payload, (self.tr('The %s run') % stage) if stage
            else self.tr('The run'))
        if disk:
            reason = disk
            payload = {key: value for key, value in payload.items()
                       if key != 'cause'}
        job = payload.get('job') if isinstance(payload.get('job'), dict) else {}
        details = str(payload.get('details') or '').strip()
        log = str(payload.get('log') or job.get('log_path') or '')
        job_id = str(job.get('job_id') or payload.get('job_id') or '')
        cause = str(payload.get('cause') or '').strip()
        text = (self.tr('%s failed.') % stage + '\n\n' + cause
                if stage and cause else reason)
        from .run_follower import refused_before_start
        if refused_before_start(payload):
            # DP-6487. Nothing started: the refusal's sentence, once.
            text = reason
        console = self._console()
        if console is not None:
            # DP-8077. A point in the wrong place may be why it failed.
            for warning in region_warnings(payload):
                console.append(display_unit.in_text(
                    self.tr('Regions: %s') % warning))
            write = getattr(console, 'appendError', None) or console.append
            write('{0}: {1}'.format(title, reason))
            if log:
                write(self.tr('Log: %s') % log)
        if not details and not log:
            messages.warning(self, title, text)
            return
        where = []
        if job_id:
            where.append(self.tr('Job %s') % job_id)
        if log:
            where.append(self.tr('Log: %s') % log)
        # Plan 44 MF26c. An OK-only box is a notice (Plan 40 UXC7): it was
        # built here and ``exec()``-ed, so it took the window and ran a nested
        # loop. The one helper shows it without either, with the same title,
        # sentence, log line and Details.
        messages.showNotice(QMessageBox.Icon.Warning, self, title, text,
                            informativeText='\n'.join(where),
                            detailedText=details)

    def _report_cancelled_stage(self, what: str, kept=None) -> None:
        """Say the run was stopped, in the words of the thing that happened.

        C31-12. Pressing Cancel raised `The stage could not run.` in a
        warning box -- the same sentence, in the same alarming shape, as a
        missing dictionary or a snappyHexMesh core dump, over an outcome the
        user had just asked for.

        It goes to the status strip rather than a modal because a cancel is
        not an error and because F-09 already put run outcomes there: a modal
        would take the window away to report something the user did on
        purpose. The state of the case is said out loud, since the one thing
        a stopped mesher leaves behind is a question about what is on disk.
        """
        self.run_was_cancelled = True                       # DP-8273
        # DP-8383. A stage by its name in the window, not its inner one.
        what = _step_name(what)
        empty = not kept and self._caseHasNoMesh()              # DP-8596
        back = self._undoHint()
        message = (self.tr('%s was cancelled. The steps it finished are '
                           'kept.') if kept else
                   self.tr('%s was cancelled. The case has no mesh, as '
                           'before the run started.') if empty else
                   # DP-8696. An earlier step of the same press made it.
                   self.tr('%s was cancelled. The mesh of the steps before '
                           'it is kept.') if back else
                   self.tr('%s was cancelled. The mesh is as it was before '
                           'the run started.')) % what
        if back:
            message = '{0} {1}'.format(message, back)
        console = self._console()
        if console is not None:
            console.append(message)                         # DP-8278
        self._report_run(message)

    def _undoHint(self) -> str:
        """Where the mesh from before an unlock can be had back, or ''."""
        return self.tr(
            '"Restore previous mesh and settings" (right-click a step) puts '
            'back the one from before the unlock.') if (
                self.undoAvailable()) else ''

    async def run_stage_async(self, task_id: str, stage: str) -> bool:
        """Run one stage and wait for it. The wizard needs the answer."""
        from foammesh.core.facade.errors import FacadeError

        runner = getattr(self._client, 'run', None)
        if not stage or runner is None:
            return False
        # R101. One press, one run: the modal below blocks the button, and
        # this refuses any press that reaches here another way.
        if self._stage_running:
            return False
        self._stage_running = True
        progress = self._open_stage_progress(task_id, stage)
        unsubscribe = self._stream_to_console()
        result = None
        failure = ''
        stopped = False
        not_prepared = False
        baseline = self._skipBaseline()
        published_before = self.publicationRevision(task_id, active_only=False)
        # DP-7519/7520. The run is active, and can be cancelled, from here.
        from foammesh.core.jobs import pipeline_cancel
        run = pipeline_cancel.start(self._caseFolder() or '')
        try:
            # DP-1220. What is typed on the page is what the run meshes: it
            # is saved first, and a refused save is a run that does not start.
            failure = await _save_page_edits(self, task_id, stage)
            # DP-256. The dictionaries this stage meshes from, written the
            # way every other route to a run writes them, before the run.
            if not failure:
                failure = await self._write_stage_dictionaries(stage)
            if not failure:
                result = await runner('workflow.run_stage', {
                    'stage': stage, **stage_timeout_parameters()})
        except pipeline_cancel.PipelineCancelled:               # DP-9267
            stopped, failure = True, ''
        except FacadeError as error:
            # DP-8273. Stopped by the person between two steps of the run.
            stopped = (getattr(error, 'details', None) or {}).get(
                'cancelled') is True
            failure = '' if stopped else (self.insufficientDiskText(
                getattr(error, 'details', None),
                self.tr('The %s run') % _step_name(stage)) or str(error))
            # DP-7084. Geometry that never went through Preparation: the
            # step is refused before anything runs, and OK opens Preparation.
            not_prepared = ((getattr(error, 'details', None) or {}).get(
                'error') == 'prepared_surface_manifest_missing')
            if not_prepared:
                failure = self.tr(
                    'The geometry has not been prepared yet, so this step '
                    'cannot run.\n\nPress OK to open step 2 Preparation, '
                    'then choose Use as-is and proceed (or repair the '
                    'surfaces there) and run this step again.')
        finally:
            pipeline_cancel.finish(run)
            self._stage_running = False
            unsubscribe()
            # The progress surface goes before anything is said about the
            # run, so a warning is never raised behind a modal still claiming
            # the stage is running (the D6 stacked-dialog shape).
            progress.close()
        if closed_case.left():                              # DP-8104
            logger.info('the %s run ended after its case: %s', stage, failure)
            return False
        # Plan 37 UF20 follow-up: every box this coroutine opens is opened
        # with no task current (`outside_task`), so its nested loop does not
        # refuse -- and drop -- the tasks it steps.
        if failure and run.quiet:
            logger.info('the stage run ended with the case: %s', failure)
        elif failure:
            await modal(lambda: messages.warning(
                self, self.tr('Mesh step'), failure))
            if not_prepared:
                self._open_preparation()
        elif stopped and not run.quiet:
            self._report_cancelled_stage(stage)
        payload = getattr(result, 'payload', {}) or {}
        accepted = getattr(result, 'status', '') == 'accepted'
        if result is not None and not accepted:
            if self._was_cancelled(payload):
                self._report_cancelled_stage(stage)
            elif not run.quiet:
                await modal(
                    self._warn_failure,
                    self.tr('Mesh step'), payload, result,
                    self.tr('The step could not run.'), stage=stage)
        self._publish_verdict(payload)
        if accepted:
            # DP-763. `Run & Proceed` on a stage page comes here, and the
            # stage's mesh stayed on disk: the viewport kept the STL through
            # base grid, castellation, snap and layers. The tree row's own
            # run (`_on_stage_run_requested`) has always drawn it.
            self._reload_mesh()
            if self._engine_id == 'snappy':
                self._labelViewport('nameStageResult', stage)
        # DP-1220: the re-read keeps what was typed while it ran.
        _reload_page_keeping_edits(_page_of(self, task_id))
        self.refresh_states()
        if accepted:
            # Plan 37 F5. A re-run after Back, edit, Proceed has to be told
            # apart from the run it replaces, and the cell count alone cannot
            # do that. The publication revision the run was recorded under is
            # read after the states are, so it is this run's.
            #
            # Plan 37 UF20 follow-up. Only when this run published it: the
            # record a run leaves behind when it could not be recorded is the
            # previous one. MEASURED on the SU2 walk: a Layers run that was
            # blocked at the snap fidelity gate read "layers completed.
            # Published as revision 6." -- revision 6 was the old Layers
            # result, deactivated by the unlock -- and the run published
            # nothing.
            revision = self.publicationRevision(task_id)
            if revision == published_before:
                revision = 0
            unpublished = self._unpublishedReason(task_id, payload)
            if unpublished:
                self._report_run(self._with_region_warnings(
                    self.tr('{0} ran, but its result was not published: '
                            '{1}').format(_step_name(stage), unpublished),
                    payload),
                    failed=True)
            elif (revision or payload.get('region_warnings')
                  or refinement_notes(payload) or missing_lines(payload)
                  or payload.get('layer_warnings')
                  or cell_limit_warnings(payload)):
                message = self.tr('%s completed.') % _step_name(stage)
                if revision:
                    message += ' ' + self.revisionText(revision)
                self._report_run(self._with_region_warnings(message, payload))
        self._noticeSkippedSnapshots(baseline, payload)
        self.taskChanged.emit(task_id)
        if accepted and run.stop_asked and not run.quiet:
            # DP-8457. The Cancel came when the new mesh was already the
            # case's: the step is done, and nothing is started after it.
            self.run_was_cancelled = True
            self._report_run(' '.join(filter(None, (self.tr(
                '{0} had already finished when the run was stopped, so its '
                'mesh is kept. Nothing was started after it.').format(
                    _step_name(stage)), self._undoHint()))))    # DP-8696
            return False
        return accepted

    def publicationRevision(self, task_id: str, *,
                            active_only: bool = True) -> int:
        """The revision ``task_id``'s result was published under, or 0.

        Plan 37 F5. The publication manifest (UF5) numbers every publish and
        unlock; the number a task's record carries names the run that made
        its result, which a timestamp or a cell count does not. A record an
        unlock deactivated names no current result, so it reads 0 unless
        ``active_only`` is False.
        """
        record = self._publications.get(str(task_id)) or {}
        if active_only and record and not record.get('active', True):
            return 0
        try:
            return int(record.get('revision') or 0)
        except (TypeError, ValueError):
            return 0

    def _unpublishedReason(self, task_id: str, payload: dict) -> str:
        """Why a stage that ran was not recorded, or '' when it was.

        Plan 37 UF20 follow-up. The facade records a stage only up to the
        first gate it meets, and says so in ``task_state.blocked``; nothing
        read it, so a run that published nothing ended in silence and the
        wizard stayed on the page (the SU1/SU2 "Layers never finishes").
        """
        state = (payload or {}).get('task_state')
        blocked = state.get('blocked') if isinstance(state, dict) else None
        if not isinstance(blocked, dict) or not blocked:
            return ''
        if self.is_accepted(task_id):
            return ''
        waiting = self.visibleTitles(self.blocking_prerequisites(task_id))
        if waiting:
            return self.tr('{0} must be finished again first, then run '
                           'this step again.').format(', '.join(waiting))
        return str(blocked.get('reason') or self.tr(
            'the workflow did not accept it.'))

    def revisionText(self, revision: int) -> str:
        """The sentence that names a published result's revision (F5)."""
        return self.tr('Published as revision {0}.').format(int(revision))

    def _qa_operation_name(self) -> str:
        """Which check this project's QA row runs, per its target solver.

        Read off the facade's own answer rather than re-derived here (F-24):
        this view, the main window and the facade each carried a copy of the
        rule, and three surfaces deciding separately which check judges a mesh
        is three chances to run the wrong one. checkMesh is the answer for
        OpenFOAM and for anything unreadable or unset, because it is what this
        row has always run.
        """
        from foammesh.view.mesh_check_action import check_operation

        return check_operation(self._client)

    @staticmethod
    def _facadeFailureLead(error) -> str:
        """The first line of a refusal: what failed and why (Plan 37 F2).

        §8 check 4: every injected failure names its task and its reason.
        MEASURED on the Gmsh UF20 walk, the Quality refusal led with
        "required utility is unavailable" -- the task was named under it,
        but not checkMesh, and not why. The facade now says both; an error
        whose text still names no utility is rebuilt from the utility and
        the reason in its details.
        """
        from foammesh.core.facade.errors import unavailable_utility_text

        text = str(error).strip()
        details = getattr(error, 'details', None)
        if not isinstance(details, dict):
            return text
        utility = str(details.get('utility') or '').strip()
        if utility and utility not in text:
            text = unavailable_utility_text(
                utility, str(details.get('reason') or ''))
        return text

    async def run_mesh_check_async(self, task_id: str) -> bool:
        """Run checkMesh on the case-root mesh and wait for it.

        The QA row is run-gated, so Proceed has to run something. ``failed``
        here means the mesh has problems, not that the check did not run:
        the report exists either way and the task advances (as a warning
        for a poor mesh), and the verdict strip shows what checkMesh said.
        """
        from foammesh.core.facade.errors import FacadeError

        runner = getattr(self._client, 'run', None)
        if runner is None:
            return False
        result = None
        try:
            result = await runner(self._qa_operation_name())
        except FacadeError as error:
            # Plan 37 UF4 DP-1025: what failed, then what to do about it.
            # Plan 37 UF20 follow-up, MEASURED on SU2: opened here, inside
            # the wizard's task, this box's nested loop had asyncio refuse
            # the tasks it stepped and a MeshManager.reload() was dropped.
            text = self._facadeFailureLead(error) + '\n\n' + self.tr(
                'The mesh check could not run, so Quality was not marked '
                'done. Nothing about the mesh changed. Fix the cause '
                'above, then press Check & Proceed again.')
            await modal(lambda: messages.warning(
                self, self.tr('Mesh check'), text))
        if closed_case.left():                              # DP-8104
            return False
        payload = getattr(result, 'payload', {}) or {}
        self._publish_verdict(payload)
        # DP-1220: the re-read keeps what was typed while the check ran.
        _reload_page_keeping_edits(_page_of(self, task_id))
        self.refresh_states()
        self.taskChanged.emit(task_id)
        accepted = result is not None and self.is_accepted(task_id)
        if result is not None and not accepted:
            # Plan 37 UF4 DP-1026. The check ran but the row did not move --
            # a Gmsh element report missing for this mesh, say. The facade
            # names why in the payload; nothing used to show it, so the
            # wizard stopped on Quality with nothing on screen.
            blocked = (payload.get('task_state') or {}).get('blocked') or {}
            reason = str(blocked.get('reason') or payload.get('message') or '')
            if reason:
                await modal(lambda: messages.warning(
                    self, self.tr('Quality check did not finish'), reason))
        return accepted

    @staticmethod
    def _is_check_task(task_id: str) -> bool:
        """A task Check & Proceed runs as a check (Plan 37 UF4)."""
        from foammesh.core.facade.domain_operations import (
            CHECK_TASK_OPERATIONS,
        )

        return task_id in CHECK_TASK_OPERATIONS

    def _reload_mesh(self) -> None:
        """Draw the mesh a stage has just written (F10).

        Nothing did this for a branch run: Gmsh finished 29,273 cells and the
        toolbar still read `0 cells` over the imported STL, so the only place
        the mesh existed was on disk. The legacy snappy pages have always
        reloaded after their own stage; this is the same call, made from the
        one place every branch run passes through.

        A mesh that cannot be drawn is not a reason to report the run as
        failed -- but it is not nothing either, and it used to be discarded in
        silence (R95/R156). The failure is logged and put on the status bar
        instead, so "the run worked and the viewport is empty" is a statement
        the product makes rather than one the user has to infer.
        """
        from foammesh.app import app

        window = getattr(app, 'window', None)
        # Plan 37 I2. A run has published: what is drawn next is its result,
        # not the output an unlock kept on screen.
        self._labelViewport('clearHistoricalResult', False)
        manager = getattr(window, 'meshManager', None)
        if manager is None:
            return
        try:
            self._reload_task = asyncio.ensure_future(self._load_mesh(manager))
        except RuntimeError:
            # No running loop (bare construction in tests).
            pass

    async def _load_mesh(self, manager) -> None:
        from foammesh.app import app

        try:
            # DP-6482. A Gmsh section that published no polyMesh (a
            # recombined one never does) is drawn from its own file; reading
            # the case root after "Publish again" drew nothing, or an older
            # run's mesh.
            section = await asyncio.to_thread(
                _newest_gmsh_section, getattr(self, '_engine_id', ''),
                getattr(getattr(app, 'facadeClient', None), 'case_root', ''))
            if section is None:
                await manager.load(0)
            else:
                problem = await manager.loadResult(section)
                if problem:
                    raise RuntimeError(problem)
        except Exception as error:                          # noqa: BLE001
            logger.warning('could not draw the mesh that was just written',
                           exc_info=True)
            window = getattr(app, 'window', None)
            statusbar = getattr(getattr(window, '_ui', None), 'statusbar', None)
            if statusbar is not None:
                statusbar.showMessage(
                    self.tr('The mesh was written but could not be drawn: %s')
                    % error, 10000)

    def _with_region_warnings(self, message: str, payload: dict) -> str:
        """``message``, followed by what the launch said about the seeds.

        Plan 36 RP8. Two seeds of one type in one space are let through at
        launch -- snappy meshes the space once -- and the facade says so in
        ``region_warnings``. Nothing read that key, so the run finished with
        the strip saying only "completed". The sentence goes on the strip
        and, whole, into the Console, where it outlives the strip.
        """
        warnings = region_warnings(payload)
        # DP-2403. snappyHexMesh exits successfully even when it rejected
        # layers; the legacy completion box said what the mesh received.
        layers = [str(item) for item in (payload or {}).get(
            'layer_warnings') or () if str(item).strip()]
        # DP-6483. A stage stopped at Max global cells travels the same road.
        limits = cell_limit_warnings(payload)
        console = self._console()
        if console is not None:
            console.append(display_unit.in_text(message))       # DP-8278
            for line in (refinement_notes(payload)              # DP-8118
                         + missing_lines(payload)):             # DP-8181
                console.append(display_unit.in_text(line))
        missing = missing_lines(payload)
        if not warnings and not layers and not limits and not missing:
            return message
        if console is not None:
            for warning in warnings:
                console.append(display_unit.in_text(
                    self.tr('Regions: %s') % warning))
            for warning in layers:
                console.append(display_unit.in_text(
                    self.tr('Layers: %s') % warning))
            for warning in limits:
                console.append(display_unit.in_text(
                    self.tr('Refinement: %s') % warning))
        return ' '.join([message] + warnings + layers + limits + missing)

    def _report_run(self, message: str, *, failed: bool = False,
                    log: str = '') -> None:
        """Say what a run did on the window's status strip, never in a modal.

        Reached through ``app.window`` for the same reason `_publish_verdict`
        is: this view is built by the step manager and holds no window handle,
        and a branch that cannot find a window must still run meshes.
        """
        from foammesh.app import app

        window = getattr(app, 'window', None)
        show = getattr(window, 'showRunStatus', None)
        if not callable(show):
            return
        try:
            show(message, failed=failed, log=log)
        except TypeError:
            # An older window (or a test double) that predates the log.
            show(message, failed=failed)
        # DP-8278. The strip is in Run details, which is closed: said there
        # alone, a cancel or a result that was not published was told nowhere.
        from .notification_centre import say_outcome
        from .run_follower import END_MESSAGE_MS
        bar = getattr(window, 'statusBar', None)
        if callable(bar):
            say_outcome(bar(), display_unit.in_text(message), END_MESSAGE_MS)

    @staticmethod
    def _open_preparation() -> None:
        """DP-7084. Open step 2 Preparation, as its row in the step bar does.

        Through ``app.window`` for the reason `_publish_verdict` gives.
        """
        from foammesh.app import app

        window = getattr(app, 'window', None)
        opener = getattr(window, 'openLikelyStep', None)
        if opener is not None:
            opener('setup.preparation')

    def _publish_verdict(self, payload: dict) -> None:
        """Hand a run's quality verdict to the window's strip and Quality tab.

        Looked up through ``app.window`` rather than held as a reference: this
        view is constructed by the step manager and has no window handle, and a
        branch that cannot find one must still run meshes.
        """
        verdict = payload.get('quality_verdict')
        if not verdict:
            return
        page = _page_of(self, f'{getattr(self, "_engine_id", "")}.qa')
        if hasattr(page, 'sayLimits'):
            page.sayLimits(payload)                          # DP-7716
        from foammesh.app import app

        show_run_verdict(getattr(app, 'window', None), payload)

    # -- navigation -------------------------------------------------------- #

    # -- Plan 37 UF5: locked results, unlock and undo ---------------------- #

    def resultLocked(self, task_id: str) -> bool:
        """Whether ``task_id``'s published result is the mesh on disk.

        Not `taskIsLocked`, which is the other lock -- a task the workflow
        has not reached. This one is a task already done: its settings are
        what the mesh was made from, so they are read-only until the step
        is unlocked (which discards what came after it).
        """
        return task_id in self._resultLocked

    def resultLockedTasks(self) -> tuple:
        return tuple(task for task in self._order if task in self._resultLocked)

    def _sayWhyLocked(self, task_id: str, page) -> None:
        """DP-8007. Tell the page why its step is locked, for the words of a
        refused press: a mesh made from it, or finished with Proceed."""
        page.lockedBecause = ('mesh' if self.publicationRevision(task_id)
                              else 'finished')

    #: The result-locked set last applied to the pages (DP-1084).
    _appliedResultLocks: frozenset = frozenset()

    def _apply_result_locks(self) -> None:
        held = self._resultLocked | self._lockedSteps
        if held != self._appliedResultLocks:
            self._appliedResultLocks = held
            self.resultLocksChanged.emit()
        for task_id, page in _built_pages(self):
            setter = getattr(page, 'setResultLocked', None)
            if not callable(setter):
                continue
            try:
                self._sayWhyLocked(task_id, page)
                setter(task_id in self._resultLocked)
            except Exception:                                # noqa: BLE001
                logger.exception('the %s page could not show its lock', task_id)

    def _confirm(self, title: str, text: str, then) -> None:
        """Ask before discarding work; ``then(True)`` on Yes. Tests replace
        this. Plan 50 IP19: asked without a nested event loop.

        DP-6593. The unlock leaves its dress (button words, folded step
        list) in ``_unlockDress`` just before asking; it is used once. The
        answer is still Yes or Cancel, so tests and callers read it as before.
        """
        dress = getattr(self, '_unlockDress', None)
        if dress is not None:
            self._unlockDress = None
        messages.askQuestion(
            self, title, text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            then=lambda answer: then(answer == QMessageBox.StandardButton.Yes),
            dress=dress)

    def _warn(self, title: str, text: str) -> None:
        """Say why nothing happened. Tests replace this."""
        messages.warning(self, title, text)

    @staticmethod
    def _bytes(count) -> str:
        value = float(count or 0)
        for unit in ('bytes', 'KB', 'MB', 'GB'):
            if value < 1024 or unit == 'GB':
                return (f'{value:.0f} {unit}' if unit == 'bytes'
                        else f'{value:.1f} {unit}')
            value /= 1024
        return f'{value:.1f} GB'

    def unlockConfirmation(self, preview: dict) -> str:
        """What the unlock confirmation says: tasks, artifacts, disk cost."""
        titles = list(preview.get('titles') or preview.get('scope') or ())
        name = titles[0] if titles else preview.get('task_id')
        # Plan 43 LY9, section 2: the words of the decision (DP-6124: the
        # same words as the lock chip's, with the kept files apart).
        # DP-6593: one line for the later steps, the names behind Show steps.
        lines, _later = unlock_confirmation_parts(preview, name, self._bytes)
        lines.append('')
        lines.append(self.tr('A copy is kept so that "Restore previous mesh '
                             'and settings" can put everything back: {0} of '
                             'disk ({1} free).').format(
                                 self._bytes(preview.get('disk_cost_bytes')),
                                 self._bytes(preview.get('free_bytes'))))
        if preview.get('replaces_undo'):
            lines.append(self.tr('This replaces the restore point kept by the '
                                 'previous unlock.'))
        lines += self._replayLines(preview.get('replay'))
        lines += self._skippedLines(self.skippedSnapshots(preview))
        lines += self._exportLines(preview)
        return '\n'.join(lines)

    # -- stage snapshots and exports in the unlock confirmation (UF5) ------ #
    def _caseHasNoMesh(self) -> bool:
        """DP-8596. Whether the open case holds no mesh."""
        from foammesh.core.facade.earlier_mesh import has_mesh

        folder = self._caseFolder()
        return bool(folder) and not has_mesh(folder)

    def _caseFolder(self):
        try:
            return getattr(self._client, 'case_path', None)
        except Exception:                                    # noqa: BLE001
            return None

    def skippedSnapshots(self, preview: dict | None = None) -> list[dict]:
        """Stage snapshots that were skipped and are not kept now.

        The preview's own list when the facade sends one; otherwise the
        case's ``skipped.json``, the newest entry per stage, leaving out a
        stage that a later run did keep.
        """
        if preview and 'skipped_snapshots' in preview:
            return list(preview.get('skipped_snapshots') or ())
        case = self._caseFolder()
        if not case:
            return []
        try:
            from foammesh.core.jobs import stage_snapshots
            entries = stage_snapshots.skipped(case)
            kept = set(stage_snapshots.resolve(case))
        except Exception:                                    # noqa: BLE001
            logger.debug('skipped snapshots unreadable', exc_info=True)
            return []
        newest = {}
        for entry in entries:
            if isinstance(entry, dict) and entry.get('stage'):
                newest[entry['stage']] = entry
        return [entry for stage, entry in newest.items() if stage not in kept]

    def _replayLines(self, replay) -> list[str]:
        if not isinstance(replay, dict) or not replay.get('stage'):
            return []
        # DP-8733. The steps by their names in the window.
        source = replay.get('from') or None
        regenerate = [_step_name(name)
                      for name in (replay.get('regenerate') or ())
                      if name != replay['stage']]
        stage = _step_name(replay['stage'])
        again = self.tr(' and ').join(filter(None, (
            ', '.join(regenerate[:-1]), ''.join(regenerate[-1:]))))
        are = self.tr('is') if len(regenerate) == 1 else self.tr('are')
        lines = ['']
        if source and not regenerate:
            lines.append(self.tr('The next run starts at {0} from the kept '
                                 '{1} mesh.').format(
                                     stage, _step_name(source.get('stage'))))
        elif source:
            lines.append(self.tr('The next run starts at {0}: {1} {3} '
                                 'made again first from the nearest kept '
                                 'step, {2}.').format(
                                     stage, again,
                                     _step_name(source.get('stage')), are))
        elif regenerate:
            lines.append(self.tr('The next run starts at {0}: no earlier '
                                 'step is kept, so {1} {2} made again first '
                                 'from the start.').format(
                                     stage, again, are))
        else:
            lines.append(self.tr('The next run starts at {0}.').format(stage))
        return lines

    def _skippedLines(self, skipped) -> list[str]:
        if not skipped:
            return []
        lines = ['', self.tr('These stage snapshots were not kept:')]
        lines += ['  • ' + self.skipDescription(entry) for entry in skipped]
        return lines

    def skipDescription(self, entry: dict) -> str:
        """One skipped stage snapshot, why, and what it costs later."""
        reason = {
            'free_space': self.tr('the disk was below the free-space reserve'),
            'quota': self.tr('the stage snapshot quota was full'),
            'decomposed': self.tr('the mesh was still in parts'),
        }.get(entry.get('reason'), str(entry.get('reason') or ''))
        text = self.tr('{0} was not kept because {1}').format(
            _step_name(entry.get('stage')), reason)
        if entry.get('consequence'):
            text += '; ' + str(entry['consequence'])
        return text + '.'

    def _exportLines(self, preview: dict) -> list[str]:
        lines = []
        managed = list(preview.get('stale_exports') or ())
        if managed:
            lines += ['', self.tr('These exports made by this case no longer '
                                  'match the mesh and are marked out of date:')]
            lines += [f'  • {item.get("destination")}' for item in managed]
        external = list(preview.get('external_exports') or ())
        if external:
            lines += ['', self.tr('These exports were written outside the '
                                  'case. Their record is marked out of date; the '
                                  'files themselves are not touched:')]
            lines += [f'  • {item.get("destination")}' for item in external]
        return lines

    # -- snapshots skipped for disk, and disk refusals, said plainly (UF5) -- #
    def insufficientDiskText(self, details, action: str, *,
                             copy: str = '') -> str:
        """A refusal for disk space in plain words, or ``''`` for another one.

        *details* are a refusal's details: the unlock's (``reason`` is
        ``insufficient_disk``) or a stage run's (``error`` is
        ``insufficient_disk``, ``reason`` is ``free_space`` or ``quota``).
        Says what was needed, what is free and the reserve, and what to do.
        """
        details = dict(details) if isinstance(details, dict) else {}
        if 'insufficient_disk' not in (details.get('error'),
                                       details.get('reason')):
            return ''
        policy = details.get('policy') if isinstance(
            details.get('policy'), dict) else {}
        required = int(details.get('required_bytes') or 0)
        copy = copy or (self.tr('the mesh the {0} step starts from').format(
            _step_name(details['stage'])) if details.get('stage') else
            self.tr('the copy it needs'))
        if details.get('reason') == 'quota':
            quota = policy.get('quota_bytes')
            if quota is None:
                from foammesh.core.jobs import stage_snapshots
                quota = stage_snapshots.load_policy().quota_bytes
            return self.tr(
                '{0} was refused: keeping {1} would bring what this case '
                'keeps on disk to {2}, over the stage snapshot quota of {3}. '
                'Raise "Stage snapshot quota" in Settings > Preferences, '
                'then try again.').format(
                    action, copy, self._bytes(required), self._bytes(quota))
        reserve = details.get('reserve_bytes', policy.get('reserve_bytes'))
        if reserve is None:
            from foammesh.core.jobs import stage_snapshots
            reserve = stage_snapshots.load_policy().reserve_bytes
        reserve = int(reserve or 0)
        needed = max(0, required - reserve)
        free = details.get('free_bytes')
        free_text = (self._bytes(free) if free is not None
                     else self.tr('an unknown amount'))
        return self.tr(
            '{0} was refused: there is not enough free disk space to keep '
            '{1}. It needs {2}, and {3} more is always left free as the '
            'reserve, but the disk has {4} free. Free some disk space, or '
            'lower "Free space kept on the disk" in Settings > Preferences, '
            'then try again.').format(
                action, copy, self._bytes(needed), self._bytes(reserve),
                free_text)

    def _skipBaseline(self) -> set:
        """The skipped-snapshot entries already recorded before an action."""
        case = self._caseFolder()
        if not case:
            return set()
        try:
            from foammesh.core.jobs import stage_snapshots
            return {self._skipKey(entry)
                    for entry in stage_snapshots.skipped(case)}
        except Exception:                                    # noqa: BLE001
            return set()

    @staticmethod
    def _skipKey(entry) -> tuple:
        entry = entry if isinstance(entry, dict) else {}
        return (entry.get('stage'), entry.get('at'), entry.get('reason'))

    def newlySkippedSnapshots(self, baseline, payload=None) -> list[dict]:
        """Stage snapshots skipped for the quota or the reserve just now.

        From the result's own ``stage_snapshot`` and replay records, and
        from the case's ``skipped.json`` entries not in *baseline* (a
        pipeline run hands no payload back here).
        """
        found = []
        payload = payload if isinstance(payload, dict) else {}
        records = [payload.get('stage_snapshot')]
        replay = payload.get('replay') if isinstance(
            payload.get('replay'), dict) else {}
        records += [item.get('snapshot') for item in
                    (replay.get('regenerated') or ()) if isinstance(item, dict)]
        found += [record for record in records if isinstance(record, dict)
                  and record.get('skipped')]
        case = self._caseFolder()
        if case and baseline is not None:
            try:
                from foammesh.core.jobs import stage_snapshots
                found += [entry for entry in stage_snapshots.skipped(case)
                          if self._skipKey(entry) not in baseline]
            except Exception:                                # noqa: BLE001
                logger.debug('skipped snapshots unreadable', exc_info=True)
        unique, seen = [], set()
        for entry in found:
            key = (entry.get('stage'), entry.get('reason'))
            if entry.get('reason') in ('quota', 'free_space') and key not in seen:
                seen.add(key)
                unique.append(entry)
        return unique

    def _noticeSkippedSnapshots(self, baseline, payload=None, *,
                                append: bool = False) -> str:
        """Say, without a modal, which stage snapshots were not kept."""
        skipped = self.newlySkippedSnapshots(baseline, payload)
        if not skipped:
            return ''
        text = '\n'.join(self.tr('Stage snapshot not kept: {0}').format(
            self.skipDescription(entry)) for entry in skipped)
        notice = getattr(self, '_stateNotice', None)
        current = notice.text() if (append and notice is not None) else ''
        self._setStateNotice((current + '\n' if current else '') + text)
        console = self._console()
        write = getattr(console, 'append', None) if console is not None else None
        if callable(write):
            write(text)
        return text

    def requestUnlock(self, task_id: str, *, confirmed: bool = False,
                      then=None, note: str = '') -> bool:
        """Unlock ``task_id`` after the user has seen what it discards.

        ``confirmed`` is True when the caller already asked: the task page's
        lock chip confirms inline with two presses (Plan 44 MF18 K2), so the
        modal is not shown a second time. The outline row's menu and the
        legacy banner link do not ask, so they get the modal. A step that is
        not locked, or an unlock that does not fit on the disk, is still
        refused with its reason either way. *then* is called once the step is
        unlocked, and not when it stays locked (DP-8421). *note* is said in
        the question, before what is discarded.
        """
        title = self.tr('Unlock and discard later results')
        try:
            preview = query(self._client, 'mesh.workflow.unlock_preview',
                            {'engine_id': self._engine_id,
                             'task_id': task_id}).payload or {}
        except Exception as error:                           # noqa: BLE001
            self._warn(title, str(error))
            return False
        if not preview.get('locked'):
            # DP-7168: a step that waits for another is not a finished one.
            self._warn(title, self.lockRefusal(task_id) or self.tr(
                'This step is not locked: its settings can be changed as '
                'they are.'))
            return False
        reserve = preview.get('reserve_bytes')
        if not preview.get('fits', True):
            cost = int(preview.get('disk_cost_bytes') or 0)
            self._warn(title, self.insufficientDiskText({
                'reason': 'insufficient_disk',
                'required_bytes': cost + int(reserve or 0),
                'free_bytes': preview.get('free_bytes'),
                'reserve_bytes': reserve}, self.tr('Unlocking'),
                copy=self.tr('the copy of the current mesh kept for undo')))
            return False
        if not confirmed:
            # Plan 50 IP19: a Yes asks again with the answer given, so the
            # unlock reads a fresh preview once the box closes.
            result = []
            text = self.unlockConfirmation(preview)
            if note:
                text = f'{note}\n\n{text}'
            titles = list(preview.get('titles') or preview.get('scope') or ())
            _lines, later = unlock_confirmation_parts(
                preview, titles[0] if titles else preview.get('task_id'),
                self._bytes)
            # DP-6593: the box's words, used once by ``_confirm``.
            self._unlockDress = unlock_dress(later, preview)
            self._confirm(title if unlock_deletes_text(preview)
                          else self.tr('Unlock this step'), text,
                          lambda yes: result.append(
                              bool(yes) and self.requestUnlock(
                                  task_id, confirmed=True, then=then)))
            return result[0] if result else True
        baseline = self._skipBaseline()
        # Plan 37 I2. Read before the unlock lands: the label names the
        # latest publication the mesh on screen belongs to -- the newest
        # among the steps this unlock discards -- not the revision the unlock
        # itself writes.
        retained_revision = max(
            [self.publicationRevision(scoped, active_only=False)
             for scoped in (preview.get('scope') or [task_id])] or [0])
        # Plan 37 UF20 follow-up, MEASURED live (BUDGETS.md section 2): after
        # Yes nothing on screen changed for 1.6-2.2 s -- the unlock's task
        # transition holds the owner loop for ~2.1 s and the first visible
        # change waited for `landed`. Say so at once, painted before the
        # write is scheduled, and let `landed` replace it.
        # DP-8116. In the status bar as well: the notice is not on the
        # Geometry and Preparation pages, where the unlock was silent.
        saying = self.tr('Unlocking "{0}"…').format(
            (preview.get('titles') or [task_id])[0])
        self._setStateNotice(saying)
        self._paintStateNotice()
        self._sayInWindow(saying)

        def landed(result) -> None:
            if getattr(result, 'status', '') == 'failed':
                self._setStateNotice('')
                self._sayInWindow('')
                details = dict(getattr(result, 'payload', None) or {})
                details.setdefault('reserve_bytes', reserve)
                self._warn(title, self.insufficientDiskText(
                    details, self.tr('Unlocking'),
                    copy=self.tr('the copy of the current mesh kept for '
                                 'undo'))
                    or str(getattr(result, 'message', '') or ''))
                self.refresh_states()
                return
            payload = getattr(result, 'payload', None) or {}
            self.refresh_states()
            if payload.get('results_kept'):                    # DP-7597
                notice = self.tr('"{0}" is unlocked.').format(
                    (preview.get('titles') or [task_id])[0])
                self._setStateNotice(notice)
                self._sayInWindow(notice, 8000)
                self.taskChanged.emit(task_id)
                if then is not None:
                    then()
                return
            # DP-8027. The steps the question named, each a step of the
            # window, and only the results that were there.
            steps = unlock_step_titles(preview) or [task_id]
            notice = (self.tr('"{0}" is unlocked and {1} reopened.').format(
                          steps[0], count_text(len(steps) - 1, 'step'))
                      if len(steps) > 1 else
                      self.tr('"{0}" is unlocked.').format(steps[0]))
            removed = payload.get('removed')
            gone = unlock_deleted_text(
                *((removed.get('mesh'), removed.get('quality'))
                  if isinstance(removed, dict) else unlock_deletes(preview)),
                done=True)
            if payload.get('held'):
                # DP-7261: a file in use keeps the old mesh in the case.
                notice += ' ' + self.tr(
                    'The old mesh could not be deleted because a file in it '
                    'is in use. Close the program that has it open; the next '
                    'run deletes it.')
            elif gone:
                notice += ' ' + self.tr(
                    '{0}; "Restore previous mesh and settings" (right-click '
                    'a step) puts it all back.').format(gone)
            self._setStateNotice(notice)
            self._sayInWindow(notice, 8000)
            self._noticeSkippedSnapshots(baseline, payload, append=True)
            self._historicalScope = tuple(
                payload.get('scope') or preview.get('scope') or (task_id,))
            # Plan 43 LY9. The mesh is deleted, so the viewport and the
            # quality views are emptied with it: nothing on screen is a mesh
            # the settings no longer describe.
            self._labelViewport('discardResultsOnScreen')
            self.taskChanged.emit(task_id)
            if then is not None:
                then()

        submit(self._client, 'mesh.workflow.unlock', {
            'engine_id': self._engine_id, 'task_id': task_id,
            'expected_revision': preview.get('publication_revision')},
            then=landed)
        return True

    def _sayInWindow(self, text: str, milliseconds: int = 0) -> None:
        """*text* in the window's status bar, seen from every page."""
        from foammesh.app import app

        bar = getattr(getattr(app, 'window', None), 'statusBar', None)
        if callable(bar):
            bar().showMessage(text, milliseconds)

    def _labelViewport(self, method: str, *args) -> None:
        """Tell the window's viewport what the mesh on screen now is (I2).

        Plan 37 I2. After an unlock the mesh on screen is the unlocked step's
        retained output, not the result of the edits about to be made, and
        the page notice alone did not say so where the mesh is. Reached
        through ``app.window`` for the reason `_report_run` gives.
        """
        from foammesh.app import app

        call = getattr(getattr(app, 'window', None), method, None)
        if callable(call):
            try:
                call(*args)
            except Exception:                                # noqa: BLE001
                logger.debug('the viewport label could not be set',
                             exc_info=True)

    def undoAvailable(self) -> dict:
        """The undo preview when an unlock can be undone, else ``{}``."""
        try:
            preview = query(self._client, 'mesh.workflow.undo_unlock_preview',
                            {'engine_id': self._engine_id}).payload or {}
        except Exception:                                    # noqa: BLE001
            return {}
        return preview if preview.get('available') else {}

    def _typedPaths(self) -> list[str]:
        """Where the settings typed and not stored would be stored. They go
        with a restore as well (DP-8371), so its question names them."""
        from foammesh.app import app
        from foammesh.core.facade.fields import REGISTRY

        steps = getattr(getattr(app, 'window', None), '_stepManager', self)
        return [REGISTRY.get(field_id).storage_path
                for field_id in steps.typedSettings() if field_id in REGISTRY]

    def undoConfirmation(self, preview: dict) -> str:
        titles = list(preview.get('titles') or preview.get('scope') or ())
        lines = [self.tr('Restore the mesh, the settings and the step states '
                         'as they were before "{0}" was unlocked.').format(
                             titles[0] if titles else preview.get('task_id'))]
        # DP-7721. In the words of the pages: it listed the names the
        # settings file stores them under ("gmsh/globalSizing/targetSize").
        paths = [str(path)
                 for path in preview.get('discarded_settings') or ()]
        if preview.get('geometry_changed'):                     # DP-8846
            lines.append('')
            lines.append(self.tr('The geometry goes back to what it was '
                                 'before the unlock. Moves, repairs, imports '
                                 'and deletions made since are discarded.'))
            paths = [path for path in paths
                     if not path.startswith('geometry/')]
        named = setting_names(paths)
        if named:
            lines.append('')
            # DP-8842. A position typed for the geometry moves with it, and
            # was listed as a change that nobody had made.
            lines.append(
                self.tr('These settings changed since, by hand or because '
                        'they moved with the geometry. The change is '
                        'discarded:') if preview.get('geometry_changed') else
                self.tr('These settings changed since, and the change is '
                        'discarded:'))
            lines += [f'  • {name}' for name in named[:20]]
            if len(named) > 20:
                lines.append(self.tr('  and {0} more').format(len(named) - 20))
        if preview.get('restores_mesh'):
            lines.append('')
            lines.append(self.tr('The mesh on disk is replaced by the one '
                                 'kept at the unlock.'))
        return '\n'.join(lines)

    def requestUndoUnlock(self, *, confirmed: bool = False) -> bool:
        """Put back what the last unlock discarded, after asking."""
        title = self.tr('Restore previous mesh and settings')
        preview = self.undoAvailable()
        if not preview:
            self._warn(title, self.tr(
                'There is no unlock to undo: a run or a change of mesher '
                'since the last unlock replaced the restore point, or '
                'nothing was unlocked.'))
            return False
        if not confirmed:
            result = []  # Plan 50 IP19, as requestUnlock
            preview = {**preview, 'discarded_settings': list(dict.fromkeys(
                [*(preview.get('discarded_settings') or ()),
                 *self._typedPaths()]))}
            self._confirm(title, self.undoConfirmation(preview),
                          lambda yes: result.append(
                              bool(yes) and self.requestUndoUnlock(
                                  confirmed=True)))
            return result[0] if result else True
        baseline = self._skipBaseline()
        # DP-8116. A mesh with thousands of sets takes most of a minute.
        saying = self.tr('Restoring the previous mesh and settings…')
        self._setStateNotice(saying)
        self._paintStateNotice()
        self._sayInWindow(saying)

        def landed(result) -> None:
            failed = getattr(result, 'status', '') == 'failed'
            self._setStateNotice('')
            self._sayInWindow('')
            if failed:
                self._warn(title, self.insufficientDiskText(
                    getattr(result, 'payload', None), self.tr('Restoring'),
                    copy=self.tr('the restored mesh'))
                    or str(getattr(result, 'message', '') or ''))
            self.refresh_states()
            for task_id, page in _built_pages(self):
                # What is typed goes with a restore that was made
                # (`MainWindow._restoreLanded`) and waits after a failed one.
                self._reread_body(task_id, page)
            if not failed:
                notice = self.tr('The mesh and settings from before the '
                                 'unlock are restored.')
                self._setStateNotice(notice)
                self._sayInWindow(notice, 8000)
                self._noticeSkippedSnapshots(
                    baseline, getattr(result, 'payload', None), append=True)
                self._historicalScope = ()
                self._labelViewport('clearHistoricalResult', True)
                self._labelViewport('restoreResultsOnScreen')
                self.taskChanged.emit(str(preview.get('task_id') or ''))

        submit(self._client, 'mesh.workflow.undo_unlock',
               {'engine_id': self._engine_id}, then=landed)
        return True

    def currentTask(self) -> str:
        """The task whose page is on screen, or ``''`` for none.

        DP-138. The outline has to put its highlight back after it rebuilds
        its rows, and it cannot do that without being able to ask what is on
        screen. Without an answer the highlight stayed where Qt dropped it,
        which is the section header.
        """
        row = self.tasks.currentRow()
        return self._order[row] if 0 <= row < len(self._order) else ''

    def taskIsLocked(self, task_id: str) -> bool:
        """Whether the workflow has not reached ``task_id`` yet.

        Plan 32 §7.1. The lock is the graph's own `LOCKED` and nothing else:
        a second frontier kept beside it would be a second answer to drift
        out of step with the first.

        DP-6664. Except the row of the stage a run is in: the run has
        reached it, though the record says so only when the run ends.
        """
        if self.isRunningRow(task_id) or self.opensUnchecked(task_id):
            return False
        return self.task_state(task_id) == TaskState.LOCKED.value

    # -- DP-6664: the row of the stage a run is in ------------------------- #

    #: The operations a whole Gmsh run executes as one job (its Generate).
    GMSH_RUN_OPERATIONS = frozenset({'workflow.run_pipeline', 'mesh.gmsh.run'})
    #: A snappy pipeline node that names no task's stage, read as the first
    #: of the stages it runs (the all-in-one snappyHexMesh).
    NODE_STAGES = {'snappyHexMesh': 'castellation'}

    def runningTaskFor(self, operation: str) -> str:
        """The task whose stage ``operation`` runs, or '' for none.

        The executor names a snappy pipeline node `workflow.pipeline.<node>`
        (the node is the stage: blockMesh, castellation, snap, layers,
        checkMesh); a Gmsh run is one job, the Generate row's.
        """
        operation = str(operation or '')
        if self._engine_id == 'gmsh' and operation in self.GMSH_RUN_OPERATIONS:
            return 'gmsh.compute'
        prefix = 'workflow.pipeline.'
        if not operation.startswith(prefix):
            return ''
        node = operation[len(prefix):]
        node = self.NODE_STAGES.get(node, node)
        for task in self.workflow_tasks or ():
            if task.get('engine_stage') == node:
                return str(task.get('task_id') or '')
        return ''

    def runningTask(self) -> str:
        return self._runningTask

    def setRunningOperation(self, operation: str) -> None:
        """A run started ``operation`` ('' when the run ended).

        An operation that runs no task's stage (decomposePar, a gather)
        keeps the row of the stage before it open.
        """
        task = self.runningTaskFor(operation) if operation else ''
        if operation and not task:
            return
        if task == self._runningTask:
            return
        self._runningTask = task
        self._apply_states()
        self.runningRowChanged.emit(task)

    def isRunningRow(self, task_id: str) -> bool:
        """Whether ``task_id`` is settled by the row of the running stage."""
        running = getattr(self, '_runningTask', '')
        if not running or not task_id:
            return False
        from .meshing_method_branch import owning_row

        engine = getattr(self, '_engine_id', '')
        return ((owning_row(engine, task_id) or task_id)
                == (owning_row(engine, running) or running))

    def lockRefusal(self, task_id: str) -> str:
        """Why ``task_id`` will not open, or ``''`` if it will.

        By title, never by id. DP-39 already found what an id-shaped refusal
        reads like to the person holding it, and the graph knows which
        prerequisite is actually in the way -- `blocking_prerequisites` steps
        through the optional parents the run would skip, so the name here is
        a step the reader really does have to do.
        """
        if not self.taskIsLocked(task_id):
            return ''
        mine = self.visibleTitle(task_id)
        blocking = self.blocking_prerequisites(task_id)
        if not blocking:
            return self.tr('{0} is not available yet.').format(mine)
        return self.tr('{0} opens once {1} is finished.').format(
            mine, self.visibleTitle(blocking[0]))

    def selectRefusal(self, task_id: str) -> str:
        """Why standing on ``task_id`` is refused, or ``''`` to allow it.

        Plan 32 fills the seam it left here with the frontier lock. Both
        doors into a task page come through `select` -- the outline row, via
        `MeshingMethodBranch.widgetForToken`, and the branch's own task list
        beside the page -- so the refusal has one place to live rather than
        two that can disagree about which step is open. A lock enforced on
        one door and not the other is a lock with a handle beside it.
        """
        if self.lockBypass:
            return ''
        return self.lockRefusal(task_id)

    def select(self, task_id: str) -> bool:
        if task_id not in self._pages:
            return False
        # Plan 50 IP25 (DP-6381). A hosted task is shown on its host's page.
        task_id = self.hostTask(task_id)
        if self.selectRefusal(task_id):
            return False
        self.tasks.setCurrentRow(self._order.index(task_id))
        return True

    def _on_row_changed(self, row: int) -> None:
        if row < 0 or row >= len(self._order):
            return
        task_id = self._order[row]
        host = self._hostOf.get(task_id)
        if host is not None and host in self._order:
            # Plan 50 IP25 (DP-6381). The hosted task's slot holds no page.
            self.tasks.setCurrentRow(self._order.index(host))
            return
        page = self._pages.get(task_id)      # built now if it is not yet
        self.stack.setCurrentIndex(row)
        if page is not None:
            self._open_page(task_id, page)
            for hosted_id, hosted in self._hostedOf(page).items():
                self._open_page(hosted_id, hosted)
        self._updateHeading()
        self._gradeRunAll()
        self.taskSelected.emit(self._order[row])

    @property
    def moreMenuButton(self) -> QToolButton:
        """The ... menu button of the step on screen."""
        return self._more

    def releaseMoreMenuButton(self) -> QToolButton:
        """Hand the ... button to the sheet header; the row that held it goes."""
        self._moreRow.setVisible(False)
        return self._more

    def _updateHeading(self) -> None:
        """Title the panel with the task on screen, not with the engine."""
        row = self.tasks.currentRow()
        task_id = self._order[row] if 0 <= row < len(self._order) else ''
        title = self.taskTitles().get(task_id, '') if task_id else ''
        self._heading.setText(title or self._engineName)
        self._heading.setToolTip(
            self.tr('{0} task of the {1} workflow').format(
                title, self._engineName)
            if title else self._engineName)
        self._paintStrip()
