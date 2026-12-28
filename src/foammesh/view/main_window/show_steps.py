"""Plan 60: View > Show steps made by a connected program.

When a program drives the window over the local API, each step it takes is
shown and held on screen for a set number of seconds (default 1, 0 = off),
then the program carries on by itself. There is no review gate: nothing
waits for anyone.

- A field change (``configuration.patch``) shows each field in turn: its page
  opens, the field is scrolled into view, outlined, and the new value is
  entered in view (typed into a box, picked in an opened list, ticked), then
  held. The show only paints: it writes with the widget's signals blocked, and
  the operation then saves the value exactly as before.
- A row of a list (``<list>.create`` or ``.patch``) is entered value by value
  in the form a person uses, which then closes: the operation saves the row,
  once (DP-9454).
- A value with no field on screen (its page is shut, or it has none) is said
  on a card over the window, one line at a time.
- After ten values each is still shown on its own, with a shorter hold.
- An action marks its row or names itself before it runs and is held once it
  has landed; one that took long has shown its own progress and is not held.
  A viewport change and a Get started field are held once they have landed.
- A call that asks not to be shown (``X-Show-Steps-Seconds: 0``) never gets
  here (DP-9455).
- Reads are never shown or held, and neither are a person's own steps.
- A window that is minimised, hidden or drawn off screen shows nothing and
  holds nothing: nobody is watching it.

The facade awaits :class:`ShowStepsController` around each command a
connected program sends (``FoamMeshFacade.step_presenters``). Every wait is an
``asyncio.sleep`` on the window's own loop, so the window keeps painting and a
person can still click or close it.
"""
from __future__ import annotations

import asyncio
import logging
import math

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QHBoxLayout, QLabel,
    QLineEdit, QWidget, QWidgetAction)

from foammesh.view.main_window import shown_step

logger = logging.getLogger(__name__)

#: The longest hold a person can choose, and the step of the choice.
MAX_SECONDS = 10.0
STEP_SECONDS = 0.25
#: The typing itself takes at most this long, so the held second shows the
#: finished value (user, 2026-12-20).
TYPING_SECONDS = 0.3
#: After this many values of one change each is held for a shorter time.
FIELDS_ONE_BY_ONE = 10
SHORT_HOLD_SECONDS = 0.3
#: How long an action's mark is on screen before the action begins.
MARK_SECONDS = 0.3
#: An action that took this long has shown its own progress: not held again.
LONG_ACTION_SECONDS = 3.0
#: How often a hold looks whether showing was turned off (DP-7762).
HOLD_STEP_SECONDS = 0.1
#: How long a field's page has to show its row.
REACH_SECONDS = 2.0
#: The show-steps setting itself: never held.
_NOT_HELD = frozenset({'application.window.show_steps',
                       'window.save_as.cancel'})
#: Application operations declared as reads whose parameters change what the
#: person sees (a Get started field, a View menu tick): held when given some.
_HELD_WHEN_GIVEN = frozenset({'application.window.get_started',
                              'application.window.resource_usage'})
#: DP-7763. The window's own controls are held when given something; Save and
#: Save case press their button with nothing given.
_ALWAYS_HELD = frozenset({'window.save', 'window.save_case',
                          'quality.selections.show'})

#: Operations whose ``values`` are values of fields or of a row.
_SETS_VALUES = frozenset({'sizing.controls.set', 'setup.items.add',
                          'setup.items.edit'})


def clamp_seconds(value) -> float:
    """``value`` as a hold the setting takes: 0 (off) or 0.25-10 s, 0.25 apart.
    DP-7446. Only 0 is off: 0.1 is the shortest hold, not none."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError('seconds is a number from 0 (off) to 10') from None
    if seconds != seconds or seconds < 0 or seconds > MAX_SECONDS:
        raise ValueError('seconds is a number from 0 (off) to 10')
    if not seconds:
        return 0.0
    return max(round(seconds / STEP_SECONDS), 1) * STEP_SECONDS


class ShowStepsController:
    """Shows and holds each step a connected program takes (Plan 60)."""

    def __init__(self, window, settings, facade=None):
        self._window = window
        self._settings = settings
        self._facade = facade
        self._shown: dict[int, list] = {}
        self._opened_sheet: dict[int, object] = {}
        self._sheet = None
        self._unreached: set[str] = set()
        self._gaps: set[str] = set()
        self._began: dict[int, float] = {}
        self._card = None

    # ------------------------------------------------------------ the setting
    def seconds(self) -> float:
        read = getattr(self._settings, 'getShowSteps', None)
        return float(read()) if callable(read) else 0.0

    def watched(self) -> bool:
        """Whether a person can see the window at all."""
        if QGuiApplication.platformName() in ('offscreen', 'minimal'):
            return False
        window = self._window
        return bool(window.isVisible() and not window.isMinimized())

    def _active(self) -> float:
        seconds = self.seconds()
        return seconds if seconds > 0 and self.watched() else 0.0

    # ------------------------------------------------------- facade presenter
    async def before(self, command) -> None:
        if not self._active():
            return
        parameters = command.parameters or {}
        collection, verb = shown_step.list_of(command.operation)
        values = _values_of(command)
        if values and self._all_locked(command, collection, values):
            return                       # refused: there is nothing to enter
        if values and not parameters.get('dry_run'):
            self._sheet = None
            self._unreached = set()
            self._entered = 0
            shown: list = []
            if collection:
                await self._show_row(
                    collection, values,
                    parameters.get('entity_id') if verb == 'patch' else None,
                    new=verb == 'create')
            else:
                shown = await self._show_fields(values)
            self._shown[id(command)] = shown
            if self._sheet is not None:
                self._opened_sheet[id(command)] = self._sheet
        elif self._is_action(command):
            await self._mark(command, collection)
        self._began[id(command)] = asyncio.get_running_loop().time()

    def _all_locked(self, command, collection: str, values: dict) -> bool:
        """Whether every value belongs to a step that is locked. The change
        is refused then: twelve values were typed for eleven seconds first."""
        from foammesh.core.facade.facade import locked_paths
        from foammesh.core.facade.fields import REGISTRY
        try:
            locked_by = locked_paths(self._facade.case(command.case_id))
            paths = ([REGISTRY.collections[collection].storage_path]
                     if collection else
                     [REGISTRY.get(name).storage_path for name in values])
            return all(locked_by(path) for path in paths)
        except Exception:                                    # noqa: BLE001
            return False                 # the operation says what is wrong

    async def after(self, command, result, error) -> None:
        shown = self._shown.pop(id(command), None)
        sheet = self._opened_sheet.pop(id(command), None)
        began = self._began.pop(id(command), None)
        if sheet is not None:
            # A sheet the show opened is closed again before the answer.
            close = getattr(self._window, 'closeMeshSettings', None)
            if callable(close):
                close()
        # DP-7445. A command sent again with its key is answered from before
        # and changes nothing, as a refused one does.
        refused = (error is not None
                   or getattr(result, 'status', 'accepted') != 'accepted'
                   or bool(getattr(result, 'idempotent_replay', False)))
        if shown is not None:
            # Each value was held as it was entered. A refused change puts
            # back what the field showed before, as the store still holds it.
            if refused:
                for editor, old in shown:
                    _set_quietly(editor, old)
            return
        if refused or not self._held(command):
            return
        if (began is not None and self._is_action(command)
                and asyncio.get_running_loop().time() - began
                >= LONG_ACTION_SECONDS):
            return                       # it has shown its own progress
        if self._active():
            await asyncio.sleep(0)       # the window draws what the step changed
            await self._hold()

    async def _hold(self, longest: float = MAX_SECONDS) -> None:
        """Hold for the seconds set, read as they pass (DP-7762): a person
        who turns showing off, or lowers it, is not kept waiting."""
        clock = asyncio.get_running_loop().time
        start, longest = clock(), min(longest, self._active())
        while True:
            left = min(longest, self._active()) - (clock() - start)
            if left <= 0:
                return
            await asyncio.sleep(min(left, HOLD_STEP_SECONDS))

    def _held(self, command) -> bool:
        """A change is held; a read is not. Case reads never reach here
        (the facade passes none); an application or viewport operation is a
        read when it is declared one, unless its parameters change what the
        person sees."""
        operation = command.operation
        if operation in _NOT_HELD:
            return False
        parameters = command.parameters or {}
        given = any(value is not None for value in parameters.values())
        if operation in _ALWAYS_HELD:
            return True
        if operation == 'window.body_visibility':
            return parameters.get('visible') is not None
        if operation.startswith('window.'):
            return given
        if not operation.startswith(('application.', 'presentation.')):
            return True
        if operation in _HELD_WHEN_GIVEN:
            return given
        descriptor = None
        operations = getattr(self._facade, 'operations', None)
        if operations is not None:
            try:
                descriptor = operations.get(operation)
            except Exception:                              # noqa: BLE001
                descriptor = None
        impact = getattr(getattr(descriptor, 'impact', None), 'name', '')
        return impact != 'READ'

    # --------------------------------------------------------- showing fields
    def _holds(self) -> float:
        """How long the next value is held: the first ten as set, the others
        for a shorter time."""
        seconds = self._active()
        return (seconds if self._entered <= FIELDS_ONE_BY_ONE
                else min(seconds, SHORT_HOLD_SECONDS))

    def _stepCard(self):
        """The one card of the window, made when it is first needed."""
        if self._card is None:
            self._card = shown_step.StepCard(self._window)
        return self._card

    async def _say(self, line: str) -> None:
        """One value that has no field on screen, on the card."""
        self._entered += 1
        self._stepCard().say(line, self._holds())
        await self._hold(self._holds())
        if not self._active():
            self._card.hide()            # DP-7762: turned off meanwhile

    async def _show_in(self, editor, value, sent: str, widget=None,
                       follow=None) -> None:
        """Enter one value in its field and hold it. *follow* brings the rest
        of the form up to it first. A field that cannot hold the value (-1
        for a size) shows another one: *sent*, the line that says what was
        sent, is on the card then."""
        self._entered += 1
        await _enter(editor, value)
        if follow is not None:
            follow()
        if not _shows(editor, value):
            self._stepCard().say(sent, self._holds())
        frame = _outline(widget or editor.editor, self._holds())
        await self._hold(self._holds())
        if frame is not None and not self._active():
            _take_away(frame)

    async def _show_fields(self, patch: dict) -> list:
        """Enter each field visibly and hold it; a value with no field on
        screen goes on the card. Returns the rows entered, each with what it
        showed before."""
        from foammesh.core.facade.fields import REGISTRY
        shown: list = []
        for field_id, value in patch.items():
            if not self._active():
                break                       # DP-7762: turned off meanwhile
            field_id = str(field_id)
            editor = await self._reach(field_id, watched=True)
            if not self._active():
                break
            descriptor = (REGISTRY.get(field_id) if field_id in REGISTRY
                          else None)
            if editor is not None:
                shown.append((editor, editor.value()))
                await self._show_in(editor, value, shown_step.line_for(
                    field_id, value, descriptor))
                continue
            await self._say(shown_step.line_for(
                field_id, value, descriptor, self._stored(field_id)
                if descriptor else shown_step.NOTHING_BEFORE))
        return shown

    @staticmethod
    def _stored(field_id: str):
        """What the case holds for the field now."""
        try:
            from foammesh.app import app
            return app.facadeClient.field_values((field_id,))[field_id]
        except Exception:                                  # noqa: BLE001
            return shown_step.NOTHING_BEFORE

    # ------------------------------------------------------------ list rows
    async def _show_row(self, collection: str, values: dict, key,
                        *, new: bool) -> None:
        """Enter each value of a list's row in the form a person uses. The
        form never stores: it is closed, as Cancel closes it, before the
        operation runs (DP-9454)."""
        panel = await self._reach_panel(collection)
        rows, waiting = [], dict(values)
        dialog = None
        if panel is not None:
            rows = panel.rows()
            try:
                dialog = panel.showRowForm(None if new else key)
            except Exception:                              # noqa: BLE001
                logger.debug('show steps: the form of %s did not open',
                             collection, exc_info=True)
        if dialog is not None:
            try:
                await asyncio.sleep(0)           # the page grows by the form
                await self._fill_form(panel, dialog, waiting, collection)
            finally:
                panel.closeShownForm()
        old = {} if new else next(
            (row for row in rows if str(row.get('__key__')) == str(key)), None)
        await self._say_row(collection, waiting, old, new=new)

    async def _fill_form(self, panel, dialog, waiting: dict,
                         collection: str) -> None:
        """Enter the values the form has a field for and take them out of
        *waiting*. A choice brings its own fields up, so the form is gone
        through again until it takes no more."""
        from foammesh.view.workflow_controls.child_controls import (
            element_descriptors)
        descriptors = element_descriptors(collection)
        drawn = panel.editor_field_widgets()
        order = [key for key in panel._editors if key in waiting]
        taken = True
        while taken:
            taken = False
            for key in order:
                if key not in waiting:
                    continue
                editor = panel.editor(key)
                widget = drawn.get(key) or editor.editor
                if panel._shownForm is not dialog or not self._active():
                    return              # the person closed it, or turned it off
                if not widget.isVisibleTo(dialog):
                    continue
                shown_step.reveal(widget)
                value = waiting.pop(key)
                await self._show_in(
                    editor, value, shown_step.line_for(
                        str(key), value, descriptors.get(key)),
                    widget, panel.followShownValues)
                taken = True

    async def _say_row(self, collection: str, values: dict, old,
                       *, new: bool) -> None:
        """The values of a row that no form showed, each on the card."""
        from foammesh.view.workflow_controls.child_controls import (
            element_descriptors)
        descriptors = element_descriptors(collection) if values else {}
        for key, value in values.items():
            if not self._active():
                return
            before = (shown_step.NOTHING_BEFORE if new or old is None
                      or key not in old else old[key])
            await self._say(shown_step.line_for(
                str(key), value, descriptors.get(key), before))

    async def _reach_panel(self, collection: str):
        """The list's table, its page opened as :meth:`_reach` opens one."""
        window = self._window
        root = getattr(getattr(window, '_ui', None), 'content', None) or window
        panel = shown_step.panel_of(root, collection)
        token = shown_step.PAGE_OF_LIST.get(collection)
        navigation = getattr(window, '_navigationView', None)
        if panel is not None or token is None or navigation is None:
            return panel
        from foammesh.view.main_window.meshing_method_branch import (
            LEGACY_TOKEN_ALIASES)
        tokens = navigation.routeTokens()
        target = next((one for one in (token, LEGACY_TOKEN_ALIASES.get(token))
                       if one in tokens), None)
        if target is None or _row_is_shut(window, target):
            self._gap(collection, f'its page ({token}) is not showing')
            return None
        navigation.requestBranch(target)
        deadline = asyncio.get_running_loop().time() + REACH_SECONDS
        while panel is None and self._active() and (
                asyncio.get_running_loop().time() < deadline):
            await asyncio.sleep(0.1)
            panel = shown_step.panel_of(root, collection)
        return panel

    # -------------------------------------------------------------- actions
    def _is_action(self, command) -> bool:
        """An operation of the case that is no value and no viewport change."""
        return (self._held(command) and not command.operation.startswith(
            ('application.', 'presentation.'))
            and command.scope not in ('application', 'presentation'))

    async def _mark(self, command, collection: str) -> None:
        """Say which action begins, and mark what it works on."""
        operation, parameters = command.operation, command.parameters or {}
        seconds = self._active()
        title = operation
        try:
            title = self._facade.operations.get(operation).title or operation
        except Exception:                                  # noqa: BLE001
            pass
        frame = None
        navigation = getattr(self._window, '_navigationView', None)
        if collection:
            root = getattr(getattr(self._window, '_ui', None), 'content',
                           None) or self._window
            panel = shown_step.panel_of(root, collection)
            if panel is not None:
                frame = shown_step.mark_table_row(
                    panel, parameters.get('entity_id'), seconds)
        elif navigation is not None:
            frame = shown_step.mark_row(navigation, shown_step.row_of_action(
                navigation, operation, parameters), seconds)
        self._stepCard().say(title, seconds)
        await self._hold(MARK_SECONDS)
        if not self._active():
            self._card.hide()
            if frame is not None:
                _take_away(frame)

    async def _reach(self, field_id: str, *, wait: bool = True,
                     watched: bool = False):
        """The field's editor, its page opened, its folds opened and the row
        scrolled into view; None (logged once) when it has no row the person
        can be shown: the field has none, or its page will not open (a step
        still locked). A page that did not open is not waited for again in
        the same change. *watched*: give up when showing is turned off."""
        from foammesh.core.facade.fields import REGISTRY
        from foammesh.view.main_window import command_palette as palette
        try:
            descriptor = REGISTRY.get(field_id)
        except Exception:                                  # noqa: BLE001
            descriptor = None
        if descriptor is None:
            return self._gap(field_id, 'not a field')
        window = self._window
        root = getattr(getattr(window, '_ui', None), 'content', None) or window
        editor = _shown_editor(root, field_id)
        location = descriptor.ui_location
        if editor is None and wait and location not in self._unreached:
            opened, page = self._open_page(descriptor)
            root = page or root
            deadline = asyncio.get_running_loop().time() + (
                REACH_SECONDS if opened else 0.0)
            while editor is None and asyncio.get_running_loop().time() < deadline:
                if watched and not self._active():
                    return None
                await asyncio.sleep(0.1)
                editor = _shown_editor(root, field_id)
        if editor is None:
            self._unreached.add(location)
            return self._gap(field_id, f'its page ({location}) is not showing')
        area = palette._scroll_area_of(editor)
        if area is not None:
            area.ensureWidgetVisible(editor)
        return editor

    def _open_page(self, descriptor):
        """Open the page that holds ``descriptor``: ``(opened, place to look
        in)``. A step still shut, or a page this window has not, is not
        opened, and nothing is waited for."""
        from foammesh.view.main_window.command_palette import route_for_location
        window = self._window
        navigation = getattr(window, '_navigationView', None)
        if navigation is None:
            return False, None
        route = route_for_location(descriptor.ui_location, navigation.routeTokens(),
                                   descriptor.id)
        if route is None:
            return False, None
        kind, target = route
        if kind == 'sheet':
            already = getattr(window, '_meshSettingsSheet', None)
            was_open = already is not None and already.isVisible()
            show = getattr(window, 'showMeshSettings', None)
            sheet = show() if callable(show) else None
            if sheet is not None and not was_open:
                self._sheet = sheet
            return sheet is not None, sheet
        if kind == 'token':
            if _row_is_shut(window, target):
                # A person cannot open a row the workflow has not reached.
                return False, None
            navigation.requestBranch(target)
            return True, None
        from foammesh.db.configurations_schema import Step
        step = Step.GEOMETRY if target == 'geometry' else Step.GEOMETRY_REPAIR
        return bool(navigation.openStep(step)), None

    def _gap(self, field_id: str, why: str):
        if field_id not in self._gaps:
            self._gaps.add(field_id)
            logger.info('show steps: %s is not shown (%s)', field_id, why)
        return None


def _values_of(command) -> dict:
    """The values a command sets, by name; empty for an action."""
    parameters = command.parameters or {}
    if command.scope in ('application', 'presentation'):
        return {}
    operation = command.operation
    name = ('patch' if operation == 'configuration.patch'
            else 'values' if operation in _SETS_VALUES else 'fields')
    values = parameters.get(name)
    return values if isinstance(values, dict) else {}


def _row_is_shut(window, token: str) -> bool:
    """Whether the row of ``token`` is locked or shut, as window.navigate
    asks it."""
    branch = getattr(getattr(window, '_stepManager', None), '_methodBranch', None)
    if branch is None or getattr(branch, 'lockBypass', False):
        return False
    try:
        resolved = branch.resolveToken(token)
        if resolved is None:
            return False
        return bool(branch.isLocked(resolved) or branch._rowIsShut(resolved))
    except Exception:                                      # noqa: BLE001
        return False


def _shown_editor(root, field_id):
    """The row of ``field_id`` on the page now showing under ``root``, with
    any fold that hides it (a filter, Expert, Advanced) opened: as the
    command palette reveals a field. None while its page is not showing."""
    from foammesh.view.main_window.command_palette import (field_editors,
                                                           reveal_editor)
    if not root.isVisible():
        return None
    for editor in field_editors(root):
        if editor.field_id != field_id:
            continue
        if not editor.editor.isVisibleTo(root):
            if not _on_shown_page(editor, root):
                continue
            reveal_editor(editor, root)
        if editor.editor.isVisibleTo(root):
            return editor
    return None


def _on_shown_page(editor, root) -> bool:
    """Whether ``editor`` is on the page a stack is showing (not on a page
    behind it), folds aside."""
    from PySide6.QtWidgets import QStackedWidget
    from foammesh.view.main_window.command_palette import _ancestors
    chain = [editor, *_ancestors(editor)]
    for inner, outer in zip(chain, chain[1:]):
        if isinstance(outer, QStackedWidget) and outer.currentWidget() is not inner:
            return False
        if outer is root:
            break
    return True


def _alive(editor) -> bool:
    from shiboken6 import isValid
    return editor is not None and isValid(editor) and isValid(editor.editor)


def _set_quietly(editor, value) -> None:
    """Show ``value`` in the field without it reaching the store."""
    if not _alive(editor):
        return
    try:
        editor.set_value(value)
    except Exception:                                      # noqa: BLE001
        logger.debug('show steps: %s did not take %r', editor.field_id, value)


def _text_widget(widget):
    if isinstance(widget, QLineEdit):
        return widget
    if isinstance(widget, QAbstractSpinBox):
        return widget.lineEdit()
    return None


async def _enter(editor, value) -> None:
    """Enter ``value`` into the field in view: typed, picked or ticked."""
    if not _alive(editor):
        return
    widget = editor.editor
    if isinstance(widget, QComboBox):
        widget.showPopup()
        await asyncio.sleep(TYPING_SECONDS / 2)
        _set_quietly(editor, value)
        await asyncio.sleep(TYPING_SECONDS / 2)
        if _alive(editor):
            widget.hidePopup()
        return
    line = _text_widget(widget)
    if line is None:
        # A check box or another kind: it changes at once.
        _set_quietly(editor, value)
        return
    old = line.text()
    _set_quietly(editor, value)
    final = line.text()
    if not final or final == old:
        return
    blocked = line.blockSignals(True)
    try:
        line.selectAll()
        await asyncio.sleep(0.03)
        pause = min(0.03, TYPING_SECONDS / max(len(final), 1))
        for count in range(1, len(final) + 1):
            if not _alive(editor):
                return
            line.setText(final[:count])
            await asyncio.sleep(pause)
    finally:
        if _alive(editor):
            line.blockSignals(blocked)
    _set_quietly(editor, value)


def _shows(editor, value) -> bool:
    """Whether a field given a number shows that number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return True
    if not _alive(editor):
        return True
    shown, box = editor.value(), editor.editor
    if getattr(box, 'exact', None) is not None:
        # A length box answers what it was given, whatever it shows of it.
        shown = box.value() * box.per
    return (isinstance(shown, bool) or not isinstance(shown, (int, float))
            or math.isclose(shown, value, rel_tol=1e-4, abs_tol=1e-12))


def _outline(widget, seconds: float):
    """Mark the field being changed for as long as it is held."""
    from foammesh.view.main_window.command_palette import flash
    try:
        return flash(widget, int(seconds * 1000) + 200)
    except Exception:                                      # noqa: BLE001
        return None


def _take_away(frame) -> None:
    from shiboken6 import isValid
    if isValid(frame):
        frame.hide()


# ------------------------------------------------------------------ the menu
def install(window, settings, facade) -> ShowStepsController:
    """Add the View menu's control and register the controller."""
    from foammesh.view.theming.metrics import (
        FORM_MARGIN, MARGIN_WIDE, CompactDoubleSpinBox, UnitLabel)
    controller = ShowStepsController(window, settings, facade)
    menu = window._ui.menuView
    holder = QWidget(menu)
    holder.setObjectName('showStepsRow')
    row = QHBoxLayout(holder)
    row.setContentsMargins(MARGIN_WIDE + FORM_MARGIN, 0, FORM_MARGIN, 0)
    label = QLabel(window.tr('Show steps made by a connected program'), holder)
    box = CompactDoubleSpinBox(holder)          # DP-7370: the app's own box
    box.setObjectName('showStepsSeconds')
    box.setRange(0.0, MAX_SECONDS)
    box.setSingleStep(STEP_SECONDS)
    box.setDecimals(2)
    box.setSpecialValueText(window.tr('Off'))
    box.setKeyboardTracking(False)
    box.setToolTip(window.tr(
        'How long each step a connected program takes stays on screen '
        'before it carries on. Off shows nothing and holds nothing.'))
    box.setValue(controller.seconds())
    label.setBuddy(box)
    unit = UnitLabel(window.tr('s'), holder)
    row.addWidget(label)
    row.addStretch(1)
    row.addWidget(box)
    row.addWidget(unit)
    action = QWidgetAction(menu)
    action.setObjectName('actionShowSteps')
    action.setDefaultWidget(holder)
    menu.addAction(action)

    def showUnit(value):
        # "Off" has no unit; its place is kept, so the box does not move.
        unit.setText(window.tr('s') if value else '')
    unit.setMinimumWidth(unit.sizeHint().width())
    showUnit(box.value())
    box.valueChanged.connect(showUnit)

    def changed(value):
        if abs(value - controller.seconds()) < 0.005:
            return                  # what is stored already, as the box writes it
        update = getattr(settings, 'updateShowSteps', None)
        held = clamp_seconds(value)
        if callable(update):
            update(held)
        if held != value:           # DP-7446: the box shows what is held
            box.setValue(held)
    box.valueChanged.connect(changed)
    window._showStepsAction = action
    window._showStepsBox = box
    window._showStepsController = controller
    if facade is not None:
        # One window, one presenter: a window built again (a test, a
        # restart of the window) replaces the one before, which would
        # otherwise keep that window alive.
        facade.step_presenters[:] = [
            one for one in facade.step_presenters
            if not isinstance(one, ShowStepsController)] + [controller]
    return controller


class ShowStepsMixin:
    """``application.window.show_steps`` (``core/facade/plan48/
    show_steps_routes.py``); ``self.window`` is the main window."""

    def show_steps(self, seconds=None) -> dict:
        box = getattr(self.window, '_showStepsBox', None)
        controller = getattr(self.window, '_showStepsController', None)
        if box is None or controller is None:
            raise LookupError('this window does not show connected-program steps')
        if seconds is not None:
            box.setValue(clamp_seconds(seconds))
        return {'seconds': controller.seconds(), 'watched': controller.watched(),
                'max_seconds': MAX_SECONDS, 'step_seconds': STEP_SECONDS}


__all__ = ['ShowStepsController', 'ShowStepsMixin', 'clamp_seconds', 'install',
           'MAX_SECONDS', 'STEP_SECONDS', 'TYPING_SECONDS', 'FIELDS_ONE_BY_ONE']
