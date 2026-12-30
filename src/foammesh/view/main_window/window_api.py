"""What the main window lets the local API do (Plan 48 PA5).

A plain remote control for controls a person has in the window: opening a
panel, the viewport rail, the run panel's read-outs, the sheet header, the
recovery and runtime bars, the export page's read-outs, File > Save and Save
as, and a few panels of the snappy and geometry pages. The window registers
one :class:`WindowApi` on the case session (``pa5_window``); the routes in
``core/facade/plan48/pa5_routes.py`` call it, and answer ``precondition_failed``
when there is no window. Every method runs the code the widget runs, so the
route and the control cannot differ.
"""
from __future__ import annotations

from foammesh.view.main_window.window_controls_api import (
    WindowControlsMixin)
from foammesh.view.main_window.window_review_api import WindowReviewMixin

ATTRIBUTE = 'pa5_window'

#: Link buttons of the Gmsh tools tab that ``window.navigate`` may press.
BUTTON_PREFIX = 'gmshTools_'
#: Plan 54 W5 (rule 2). The links from a value shown read-only to the place
#: it is set (``view/widgets/home_link.py``); navigation only.
HOME_LINK_PREFIX = 'homeLink_'
BUTTON_PREFIXES = (BUTTON_PREFIX, HOME_LINK_PREFIX)


def _visible_first(widgets):
    widgets = list(widgets)
    for widget in widgets:
        if widget.isVisible():
            return widget
    return widgets[0] if widgets else None


class WindowApi(WindowControlsMixin, WindowReviewMixin):
    """The window, as the local API drives it."""

    def __init__(self, window):
        self.window = window
        #: DP-8931. The menu action pressed last by :meth:`navigate`, and the
        #: dialogs it opened.
        self._pressed, self._dialogs = '', []

    # -- finding what the window holds ----------------------------------- #

    def _find(self, kind, what: str):
        found = list(self.window.findChildren(kind))
        if isinstance(self.window, kind):
            found.insert(0, self.window)
        widget = _visible_first(found)
        if widget is None:
            raise LookupError(f'{what} is not open in the window')
        return widget

    def _rail(self):
        rail = getattr(self.window, '_viewportRail', None)
        if rail is None:
            raise LookupError('the window has no tool rail')
        return rail

    # -- navigation ------------------------------------------------------- #

    def navigate(self, kind: str, target) -> dict:
        """:meth:`_navigate`, with the dialog a menu action opened (DP-8931):
        the same action brings it forward, and going anywhere else closes it,
        as Cancel does."""
        if str(kind) == 'action':
            return self._navigate(kind, target)
        answer = self._navigate(kind, target)
        self._close_dialogs()
        return answer

    def _open_dialogs(self) -> list:
        from shiboken6 import isValid
        return [dialog for dialog in self._dialogs
                if isValid(dialog) and dialog.isVisible()]

    def _close_dialogs(self) -> None:
        for dialog in reversed(self._open_dialogs()):
            dialog.reject()
        self._dialogs = self._open_dialogs()

    def _press(self, action) -> None:
        """Press a menu action and note the dialogs it opens."""
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import (
            QApplication, QDialog, QProgressDialog)

        def shown():
            return [widget for widget in QApplication.topLevelWidgets()
                    if isinstance(widget, QDialog) and widget.isVisible()
                    and widget.isModal()
                    and not isinstance(widget, QProgressDialog)]

        name = action.objectName()
        if name == self._pressed and self._open_dialogs():
            dialog = self._open_dialogs()[-1]
            dialog.raise_()
            dialog.activateWindow()
            return
        self._close_dialogs()
        if self._dialogs:
            raise ValueError(f'{self._dialogs[-1].windowTitle()} is open in '
                             'the window and has to be closed there first')
        self._pressed, before = name, shown()

        def note():
            if self._pressed == name:
                self._dialogs += [dialog for dialog in shown()
                                  if dialog not in before
                                  and dialog not in self._dialogs]
        action.trigger()
        note()
        if not self._dialogs:       # opened by a slot that is a coroutine
            QTimer.singleShot(0, note)

    def _navigate(self, kind: str, target) -> dict:
        """Open a step, a branch, a task, a rail tool, an output tab, a
        menu action or a Gmsh tools link, as pressing it does."""
        from foammesh.db.configurations_schema import Step
        window = self.window
        kind = str(kind)
        if kind == 'step':
            step = target
            if isinstance(target, str) and not target.isdigit():
                try:
                    step = Step[target.upper()]
                except KeyError:
                    raise ValueError(f'{target} is not a step') from None
            else:
                try:
                    step = Step(int(target))
                except ValueError:
                    raise ValueError(f'{target} is not a step') from None
            if step is Step.EXPORT:
                # DP-7965. Export is a row of the mesher, not a numbered
                # step: it was said not to be open yet when it was.
                return self.navigate('task', 'common.export')
            if not window._navigationView.openStep(step):
                raise ValueError(f'the step {step.name} is not open yet')
        elif kind == 'branch':
            tokens = window._navigationView.routeTokens()
            # Plan 50 IP25 (DP-6380). A row that was folded into another
            # (Castellation and Snap into Refinement) still opens: its old
            # token names the row that holds its settings now.
            from .meshing_method_branch import (
                HOSTED_STEPS, LEGACY_TOKEN_ALIASES)
            asked = str(target)
            target = LEGACY_TOKEN_ALIASES.get(asked, target)
            if target is None and asked in HOSTED_STEPS:
                # Plan 54 W2. A row merged into a numbered step opens it.
                if not window._navigationView.openStep(HOSTED_STEPS[asked]):
                    raise ValueError(f'{asked} is not open yet')
                return self.where()
            if str(target) not in tokens:
                raise ValueError(f'{target} is not a route; routes are: '
                                 + ', '.join(sorted(tokens)))
            window._navigationView.requestBranch(str(target))
            self._refuse_shut_route(str(target))
        elif kind == 'task':
            # DP-6489. A task id opens as its branch form does, or is
            # refused: it used to be routed unchecked, and a task the tree
            # does not have, or holds locked, answered accepted in silence.
            from .meshing_method_branch import (
                LEGACY_TOKEN_ALIASES, TASK_TOKEN_PREFIX)
            task = str(target)
            token = LEGACY_TOKEN_ALIASES.get(TASK_TOKEN_PREFIX + task,
                                             TASK_TOKEN_PREFIX + task)
            tokens = window._navigationView.routeTokens()
            from .meshing_method_branch import HOSTED_STEPS
            if token is None and TASK_TOKEN_PREFIX + task in HOSTED_STEPS:
                # Plan 54 W2. A task hosted on a numbered step opens it.
                if not window._navigationView.openStep(
                        HOSTED_STEPS[TASK_TOKEN_PREFIX + task]):
                    raise ValueError(f'{task} is not open yet')
                return self.where()
            if task not in ('setup.geometry', 'setup.preparation') and \
                    token not in tokens:
                tasks = sorted(t[len(TASK_TOKEN_PREFIX):] for t in tokens
                               if t.startswith(TASK_TOKEN_PREFIX))
                raise ValueError(
                    f'{task} is not a task of the step tree; tasks are: '
                    + ', '.join(['setup.geometry', 'setup.preparation']
                                + tasks)
                    + '. Use kind branch with a route, or kind step with a '
                    'step name.')
            window.openLikelyStep(task)
            if token in tokens:
                self._refuse_shut_route(token)
        elif kind == 'rail':
            self._open_tool(str(target))
        elif kind == 'output_tab':
            tabs = window._outputTabs
            if not tabs.contains(str(target)):
                raise ValueError(f'{target} is not an open output tab')
            tabs.show(str(target))
        elif kind == 'action':
            from PySide6.QtGui import QAction
            if not str(target or '').strip():
                raise ValueError('name the menu action to press')
            action = next((a for a in window.findChildren(QAction)
                           if a.objectName() == str(target)), None)
            if action is None:
                raise ValueError(f'{target} is not a menu action')
            if not action.isEnabled():
                raise ValueError(f'{action.text() or target} is not '
                                 'available now')
            self._press(action)
        elif kind == 'button':
            from PySide6.QtWidgets import QAbstractButton
            name = str(target)
            if not name.startswith(BUTTON_PREFIXES):
                raise ValueError(
                    'only the ' + ' and '.join(
                        f'{prefix}*' for prefix in BUTTON_PREFIXES)
                    + ' link buttons are pressed')
            button = next((b for b in window.findChildren(QAbstractButton)
                           if b.objectName() == name), None)
            if button is None:
                raise ValueError(f'{name} is not a button of the window')
            if not button.isEnabled():
                raise ValueError(f'{name} is not available now')
            button.click()
        else:
            raise ValueError(
                'kind is step, branch, task, rail, output_tab, action or '
                'button')
        return self.where()

    def _refuse_shut_route(self, token: str) -> None:
        """DP-6489. Raise the tree's own reason when it refused ``token``.

        The tree refuses a locked or shut row on the status bar
        (`MeshingMethodBranch.route`), which an API answer never showed: a
        refused press answered accepted. The same two questions are asked
        here, after the press, so the answer carries the same sentence.
        """
        branch = getattr(getattr(self.window, '_stepManager', None),
                         '_methodBranch', None)
        if branch is None or getattr(branch, 'lockBypass', False):
            return
        resolved = branch.resolveToken(token)
        if resolved is None:
            return
        if branch.isLocked(resolved):
            raise ValueError(branch.lockRefusal(resolved)
                             or f'{token} is not open yet')
        if branch._rowIsShut(resolved):
            raise ValueError(
                branch.lockRefusal(resolved)
                or f'{token} cannot be opened yet: complete the steps '
                   'before it first.')

    def where(self) -> dict:
        window = self.window
        step = window._navigationView.currentStep()
        tabs = window._outputTabs
        host = window._ui.regionCTabHost
        current = host.currentIndex() if hasattr(host, 'currentIndex') else -1
        return {'step': getattr(step, 'name', None),
                'step_number': int(step) if step is not None else None,
                'routes': list(window._navigationView.routeTokens()),
                'output_tab': (host.tabText(current) if current >= 0
                               else None),
                'output_tabs': [host.tabText(i)
                                for i in range(host.count())],
                'rail_tools': self._rail().reachable()
                if getattr(window, '_viewportRail', None) else []}

    # -- the viewport rail ----------------------------------------------- #

    def _open_tool(self, key: str) -> None:
        """Open a tool's popover as its button does, or say why it will not."""
        rail = self._rail()
        tools = {t['key']: t for t in rail.railState()['tools']}
        tool = tools.get(key)
        if tool is None or not tool['visible']:
            raise ValueError(f'{key} is not a tool of the rail')
        if not tool['enabled']:
            raise ValueError(f"{tool['title']} is not available now"
                             + (f": {tool['reason']}" if tool['reason']
                                else ''))
        if not tool['popover']:
            raise ValueError(f"{tool['title']} has no popover; it is a "
                             'switch of the rail')
        rail.open(key)

    def rail(self, **values) -> dict:
        """Read the rail; apply open/close/pin/size/customise first."""
        rail = self._rail()
        key = values.get('tool')
        if 'preferences' in values and values['preferences'] is not None:
            merged = rail.preferences()
            merged.update(values['preferences'])
            rail.setPreferences(merged, emit=True)
        if 'rail_pinned' in values and values['rail_pinned'] is not None:
            rail.setRailPinned(values['rail_pinned'])
        if values.get('overflow'):
            rail.pressOverflow(values['overflow'])
        if key is not None:
            if key not in {t['key'] for t in rail.railState()['tools']}:
                raise ValueError(f'{key} is not a tool of the rail')
            if values.get('open') is True:
                self._open_tool(key)
            elif values.get('open') is False:
                rail.close(key)
            if values.get('pinned') is not None:
                rail.setPopoverPinned(key, values['pinned'])
            if values.get('width') is not None or values.get(
                    'reset_size'):
                rail.setPopoverSize(
                    key, values.get('width'), values.get('height'))
        return rail.railState()

    # -- the run panel ----------------------------------------------------- #

    def run_panel(self) -> dict:
        panel = getattr(self.window, '_runPanel', None)
        if panel is None:
            raise LookupError('the window has no run panel')
        return panel.readout()

    # -- the sheet --------------------------------------------------------- #

    def sheet(self, **values) -> dict:
        sheet = self.window._settingsSheet
        if values.get('mode') is not None:
            sheet.set_mode(values['mode'])
        if values.get('side') is not None:
            sheet.set_side(values['side'])
        if values.get('minimised') is not None:
            sheet.set_minimised(values['minimised'])
        if values.get('reset'):
            sheet.reset()
        state = sheet.header.readout()
        state.update(mode=sheet.mode, side=sheet.side,
                     minimised=sheet.is_minimised)
        return state

    # -- the bars ---------------------------------------------------------- #

    def _bars(self):
        return getattr(self.window, '_autosaveBars', None)

    def recovery(self, action: str | None = None) -> dict:
        bars = self._bars()
        offer = bars.offer if bars is not None else None
        result = {}
        if action in ('restore', 'discard'):
            if offer is None or offer.isHidden():
                raise ValueError('there are no unsaved changes on offer')
            (offer._restore if action == 'restore' else offer._discard)()
            result['done'] = action
        elif action not in (None, 'show'):
            raise ValueError('action is restore, discard or show')
        if action == 'show':
            if offer is None:
                raise ValueError('there are no unsaved changes on offer')
            offer.showChanges()
        result['offer'] = offer.readout() if offer is not None and \
            not offer.isHidden() else {'offered': False}
        result['protection'] = (bars.protection.readout()
                                if bars is not None else {'shown': False})
        return result

    def _wsl_bar(self):
        bar = getattr(self.window, '_wslHealthBar', None)
        if bar is None:
            raise LookupError('the window has no WSL health bar (no WSL '
                              'runtime is configured)')
        return bar

    def runtime(self) -> dict:
        bar = self._wsl_bar()
        return bar.readout()

    async def runtime_act(self, action: str, confirmed: bool) -> dict:
        bar = self._wsl_bar()
        if action in ('retry', 'restart') and bar.isHidden():
            raise ValueError('the runtime is answering; there is nothing '
                             'to retry or restart')
        if action == 'retry':
            outcome = await bar.retryConnection()
        elif action == 'restart':
            if not confirmed:
                raise ValueError(bar.restartQuestion())
            outcome = await bar.restartRuntime(True)
        elif action == 'shutdown':
            from foammesh.view.main_window.wsl_health_bar import (
                shutdown_question)
            if not confirmed:
                raise ValueError(shutdown_question())
            monitor = bar._monitor()
            if monitor is None:
                raise LookupError('no WSL runtime is watched')
            outcome = await monitor.shutdown_all()
        else:
            raise ValueError('action is retry, restart or shutdown')
        return {'action': action, 'outcome': outcome, 'bar': bar.readout()}

    # -- the export page --------------------------------------------------- #

    def _export_page(self):
        from foammesh.view.export_task_page import ExportTaskPage
        return self._find(ExportTaskPage, 'the Export page')

    def export(self, action: str | None = None, **values) -> dict:
        page = self._export_page()
        if action == 'change_target':
            page.changeTarget()
        elif action == 'script':
            page.setScriptShown(bool(values.get('shown')))
        elif action is not None:
            raise ValueError('action is change_target, script, '
                             'open_in_flow or save_foammesh')
        # DP-6271. A page off screen re-reads its status when it opens; this
        # read answers as the page would show now. DP-9456: all of it, the
        # formats and "Open in" too, which were those of before the mesh.
        page.refresh()
        result = page.readouts()
        result['script_panel'] = page.scriptState()
        return result

    async def open_in_flow(self, program: str = '') -> dict:
        """DP-7039. Press Open in FoamFlow / SU2Flow on the Export page."""
        page = self._export_page()
        page.refresh()
        outcome = await page.openInFlow(program, ask=False)
        result = page.readouts()
        result['script_panel'] = page.scriptState()
        result['opened'] = outcome
        return result

    async def save_foammesh(self, project: str = '') -> dict:
        """DP-7330. Press Save on the Export page."""
        page = self._export_page()
        page.refresh()
        outcome = await page.saveFoamMesh(project, ask=False)
        # An untitled case was opened again from its file: its page is new.
        page = self._export_page()
        result = page.readouts()
        result['script_panel'] = page.scriptState()
        result['saved'] = outcome
        return result

    # -- File > Save, Save as ---------------------------------------------- #

    async def save(self) -> dict:
        from foammesh.app import app
        from foammesh.core.case import CaseConflictError
        from foammesh.view.main_window import case_coming
        # DP-8566. The answer is of the case that is saved. Another one may
        # have taken its place when the save ends: the file written was
        # answered as no path, or as that of the other case.
        if app.project is None:
            coming = case_coming.refusal(self.window)
            if coming is not None:
                raise coming
            facts = self._file_facts
        else:
            facts = self._facts_of(app.project.path)
        try:
            outcome = await self.window.saveCase(ask=False)
        except CaseConflictError as error:
            raise ValueError(
                f'{error} (reload the case, or save a copy)') from error
        # Plan 54 Addendum A (11.6). The project file's path, the working
        # folder (read-only to a caller) and whether the mesh is packed yet.
        answer = {'result': outcome}
        # DP-7251. Which typed value was refused, when one was.
        steps = getattr(self.window, '_stepManager', None)
        reason = str(getattr(steps, 'saveRefusal', '') or '')
        # DP-7944. Or what was left out of the save, on a locked step.
        left = getattr(steps, 'lockedEdits', None)
        if outcome == 'saved' and callable(left):
            reason = str(left() or '')
        if outcome in ('saved', 'not saved') and reason:
            answer['reason'] = reason
        answer.update(facts())
        return answer

    @classmethod
    def _file_facts(cls) -> dict:
        """``{path, working_folder, mesh_packed}`` of the open case's
        project file; each None for an untitled case or none open."""
        from foammesh.app import app
        return cls._facts_of(
            None if app.project is None else app.project.path)()

    @staticmethod
    def _facts_of(case_path):
        """What reads the facts above of the case at *case_path*, also when
        that case is closed by then."""
        from foammesh.core.case import project_files
        session = (None if case_path is None
                   else project_files.session_for(case_path))
        if session is None:
            return lambda: {'path': None, 'working_folder': None,
                            'mesh_packed': None}
        return session.answer

    async def save_as(self, path: str, open_copy: bool) -> dict:
        answer = dict(await self.window.saveStateAs(path, open_copy=open_copy))
        answer.setdefault('working_folder', None)
        answer.setdefault('mesh_packed', None)
        return answer

    def save_as_cancel(self) -> dict:
        return {'cancelled': self.window.cancelSaveAs()}

    async def save_case(self, project: str | None,
                        location: str | None) -> dict:
        """Plan 53. Save case (an untitled case) or Save case as (a saved
        one, to its project's next version), with no sheet."""
        answer = dict(await self.window.saveCaseToProject(
            project=project, location=location, ask=False))
        # Plan 54 R1. The mesher and the target of the case now open (the
        # saved version): they were chosen when the case was made.
        answer.update(self._route())
        return answer

    @staticmethod
    def _route() -> dict:
        """``{engine_id, target_solver}`` of the open case."""
        from foammesh.app import app
        from foammesh.core.case import route as case_route
        if app.project is None:
            return {'engine_id': None, 'target_solver': None}
        return case_route.of_configuration(app.db)

    def project(self) -> dict:
        """Plan 53. The open case's project folder and versions. Plan 54
        R1: with the mesher and target of the open case and of each
        version."""
        from foammesh.app import app
        from foammesh.core.case.project import describe
        if app.project is None:
            raise ValueError('no case is open')
        answer = dict(describe(app.project.path))
        answer.update(self._route())
        # Plan 54 Addendum A: the open version file and its working folder.
        answer.update(self._file_facts())
        return answer

    # -- panels of the pages ---------------------------------------------- #

    def interface_pair_check(self, values: dict) -> dict:
        from foammesh.view.geometry.interface_pair_panel import (
            InterfacePairPanel)
        panel = self._find(InterfacePairPanel, 'the interface-pair table')
        return panel.contactCheck(dict(values))

    def periodic_pair_check(self, values: dict) -> dict:
        """Plan 49 SR8. The transform check the Gmsh Periodic page's pair
        editor makes on OK (``GmshPeriodicPairPanel.mapCheck``)."""
        from foammesh.view.gmsh_workflow.periodic_pair_panel import (
            GmshPeriodicPairPanel)
        panel = self._find(GmshPeriodicPairPanel,
                           'the Gmsh periodic pair table')
        return panel.mapCheck(dict(values))

    def exclude_findings(self) -> dict:
        from foammesh.view.snappy_workflow.domain_regions_page import (
            ExcludePointPanel)
        return self._find(ExcludePointPanel,
                          'the exclusion points table').findingsReadout()

    def seed(self, action: str | None = None, **values) -> dict:
        from foammesh.view.snappy_workflow.domain_regions_page import (
            RegionSeedPanel)
        # DP-7163. The panel whose editor is open, before any other: a
        # window can hold more than one region table (a rebuilt step page
        # waits for its deleteLater), and the first shown one is not always
        # the one Add was pressed on. The manual round (lane L3b) pressed
        # Add, saw the editor open, and was told "open a region editor
        # first" until `open` started a second editor on the other table.
        editing = [panel for panel in self.window.findChildren(RegionSeedPanel)
                   if panel.isEditing()]
        panel = _visible_first(editing) if editing else self._find(
            RegionSeedPanel, 'the region seed table')
        done = None
        if action == 'open':
            # Dialog review 2026-12-04 (DP-6653): the editor the other
            # actions need, opened as Add or, with region, as Edit does.
            done = panel.openEditorFor(values.get('region'))
        elif action == 'close':
            done = panel.isEditing()
            panel.cancelEditor()
        elif action == 'move':
            panel.movePlacement(values['point'])
        elif action == 'nudge':
            panel.nudgeSeed(int(values['axis']), int(values['steps']))
        elif action == 'undo':
            done = panel.undoPlacement()
        elif action == 'redo':
            done = panel.redoPlacement()
        elif action == 'merge':
            done = panel.mergeSelected()
        elif action == 'section':
            # Dialog review 2026-12-04: Section through the seed.
            done = panel.pressSection(values.get('on'))
        elif action is not None:
            raise ValueError(
                'action is open, close, move, nudge, undo, redo, merge or '
                'section')
        state = panel.placementState()
        if done is not None:
            state['done'] = bool(done)
        return state

    def first_layer(self, **values) -> dict:
        from foammesh.view.snappy_workflow.layers_page import LayerGroupPanel
        panel = self._find(LayerGroupPanel, 'the layer group table')
        return panel.estimateFirstLayer(
            values['target_yplus'], values['velocity'], values['density'],
            values['viscosity'], values['length'],
            apply=bool(values.get('apply')))

    # -- the footer --------------------------------------------------------- #

    def footer(self, press: str | None = None) -> dict:
        """The footer's Back and primary buttons and the entries of the
        primary button's drop-down, as shown; *press* chooses one entry by
        its object name, as choosing it in the menu does."""
        window = self.window
        manager = getattr(window, '_stepManager', None)
        ui = getattr(window, '_ui', None)
        if manager is None or not hasattr(ui, 'wizardProceedButton'):
            raise LookupError('the window has no footer')

        def button(widget):
            return {'text': widget.text().replace('&&', '&'),
                    'enabled': widget.isEnabled(),
                    'visible': not widget.isHidden(),
                    'tooltip': widget.toolTip()}

        def entries():
            return list(manager.footerMenuActions())

        pressed = None
        if press is not None:
            offered = entries()
            match = next((row for row in offered if row[0] == press), None)
            if match is None:
                names = ', '.join(row[0] for row in offered) or 'none'
                raise ValueError(
                    f'{press!r} is not in the drop-down now; it offers: '
                    f'{names}')
            match[3]()
            pressed = press
        state = {'back': button(ui.wizardBackButton),
                 'proceed': button(ui.wizardProceedButton),
                 'entries': [{'name': name, 'label': label,
                              'tooltip': str(tooltip or '')}
                             for name, label, tooltip, _run in entries()]}
        more = getattr(ui, 'wizardProceedMore', None)
        if more is not None:
            state['more'] = {'enabled': more.isEnabled(),
                             'visible': not more.isHidden()}
        if pressed is not None:
            state['pressed'] = pressed
        return state

    # -- the pointer over the 3-D view -------------------------------------- #

    async def viewport_pointer(self, x, y, action: str = 'hover',
                               extend: bool = False,
                               whole: bool = False) -> dict:
        """Rest the pointer on a point of the 3-D view, or click there.

        The view gets the mouse events a hand gives it, so the hover
        read-out and the pick are the window's own. ``x``, ``y`` are
        fractions of the view from its top-left corner; *extend* holds Ctrl
        and *whole* holds Shift during a click. Answers what the view names
        under the pointer after the dwell, and for a click the part it
        picked; the selection itself is read where the window shows it."""
        import asyncio

        from widgets.rendering.rendering_widget import HOVER_DWELL_TIME
        if action not in ('hover', 'click'):
            raise ValueError('action is hover or click')
        # DP-6523. Missing or non-numeric coordinates were answered with
        # Python's own float() text; name the parameter instead.
        for name, value in (('x', x), ('y', y)):
            if value is None:
                raise ValueError(f"missing parameter '{name}'")
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(f'{name} must be a number from 0 to 1') from None
            if not 0.0 <= number <= 1.0:
                raise ValueError(f'{name} must be a number from 0 to 1')
        view = getattr(self.window, 'renderingView', None)
        if view is None or not hasattr(view, 'pointerAt'):
            raise LookupError('the window has no 3-D view')
        if not view.isVisible():
            raise LookupError('the 3-D view is not shown')
        picked = []

        def note(actor, *_keys):
            picked.append(actor.GetObjectName() if actor is not None else '')

        skipped = view.hoverPicksSkipped
        view.actorPicked.connect(note)
        try:
            where = view.pointerAt(float(x), float(y),
                                   click=action == 'click',
                                   ctrl=bool(extend), shift=bool(whole))
            await asyncio.sleep((HOVER_DWELL_TIME + 120) / 1000)
        finally:
            view.actorPicked.disconnect(note)
        state = dict(where, action=action,
                     hovered=view.hoveredName(),
                     readout=view.hoverReadoutText(),
                     hover_skipped=view.hoverPicksSkipped > skipped)
        if action == 'click':
            state['picked'] = picked[-1] if picked else None
        return state

    async def block_grading(self, entity_id, axis, fine=None, ratio=None,
                            text=None, vertices=None, apply=True) -> dict:
        """One direction's grading on a background-mesh block.

        The widget's rule (``BlockPanel.gradingFields``): a side with its
        ratio regenerates the text; Custom profile keeps the typed text. The
        fields are written through ``base_grid.blocks.patch``, as the panel's
        OK writes them. ``vertices`` also returns the Start/End sentences.
        """
        from foammesh.app import app
        from foammesh.view.snappy_workflow.base_grid_page import BlockPanel
        fields = BlockPanel.gradingFields(axis, fine, ratio, text)
        result = {'entity_id': str(entity_id), 'fields': fields,
                  'applied': False}
        if vertices is not None:
            result['directions'] = BlockPanel.directionDescriptions(vertices)
        if apply:
            await app.facadeClient.run(
                'base_grid.blocks.patch',
                {'entity_id': str(entity_id), 'fields': fields})
            result['applied'] = True
        return result


# -- registering on the case session --------------------------------------- #

def register_on(session, window) -> WindowApi:
    api = WindowApi(window)
    setattr(session, ATTRIBUTE, api)
    return api


def unregister_from(session) -> None:
    if getattr(session, ATTRIBUTE, None) is not None:
        setattr(session, ATTRIBUTE, None)


def _case_session():
    from foammesh.app import app
    client = getattr(app, 'facadeClient', None)
    try:
        return client.session()
    except Exception:                                   # noqa: BLE001
        return None


def project_opened(window) -> None:
    session = _case_session()
    if session is not None:
        register_on(session, window)


def project_closed(window) -> None:
    session = _case_session()
    if session is not None:
        api = getattr(session, ATTRIBUTE, None)
        if api is not None and api.window is window:
            unregister_from(session)
