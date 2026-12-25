"""What the geometry dialogs let the local API do (dialog review 2026-12-04).

A plain remote control for controls a person has in the window, reached
through the window the case session already holds (``pa5_window``):

* the Edit surface / volume dialog's list of applied transform steps
  (``TransformWidget._applied``) and its Undo last button;
* Geometry > Construct (``ConstructPanel``): the table, the operation form,
  Apply, Add to the case, Start over, and the Result list and status line.

Every function runs the widget's own methods, on the GUI thread, so a route
and the control cannot differ. A refusal is ``ValueError(sentence)``; a
dialog that is not open is ``LookupError(sentence)``. The routes are in
``core/facade/plan48/drg_routes.py``.
"""
from __future__ import annotations

NO_TRANSFORM = ('the Edit surface or Edit volume dialog is not open: its '
                'transform steps live in it')
NO_CONSTRUCT = ('the Build solid window is not open: open it with Build solid… on '
                'the Geometry page (or geometry.construct.read with open true)')
NOTHING_TO_UNDO = 'Nothing applied yet, so there is no step to undo.'
CONSTRUCT_BUSY = 'The Build solid window is still working; wait for it.'


def _candidates(window, kind):
    """The *kind* widgets the window holds (its dialogs are its children:
    the geometry page parents them to its own widget)."""
    return list(window.findChildren(kind)) if window is not None else []


def _visible(widgets):
    for widget in widgets:
        if widget.isVisible():
            return widget
    return widgets[0] if widgets else None


# -- the transform steps ------------------------------------------------------ #

def _transform_widget(window):
    from foammesh.view.geometry.transform_widget import TransformWidget

    widget = _visible(_candidates(window, TransformWidget))
    if widget is None:
        raise LookupError(NO_TRANSFORM)
    return widget


def transform_state(widget) -> dict:
    return {'steps': widget.steps(), 'operations': widget.operations(),
            'applied': widget._applied.text(),
            'can_undo': widget._undo.isEnabled()}


def transform_draft(window, action: str = 'read') -> dict:
    """The Applied line, and Undo last when *action* is ``undo_last``."""
    widget = _transform_widget(window)
    if action == 'undo_last':
        if not widget.steps():
            raise ValueError(NOTHING_TO_UNDO)
        undone = widget.steps()[-1]
        widget.undoLast()
        state = transform_state(widget)
        state['undone'] = undone
        return state
    if action != 'read':
        raise ValueError('action is read or undo_last')
    return transform_state(widget)


# -- Construct ------------------------------------------------------------------ #

def _construct_panel(window, open_it: bool = False):
    from foammesh.view.geometry.construct_panel import ConstructPanel

    panel = _visible(_candidates(window, ConstructPanel))
    if panel is None and open_it:
        page = _geometry_page(window)
        if page is not None:
            panel = page.openConstruct().panel
    elif panel is not None and open_it:
        dialog = panel.window()
        if dialog is not None and dialog is not panel:
            panel.refresh()
            dialog.show()
            dialog.raise_()
    if panel is None:
        raise LookupError(NO_CONSTRUCT)
    return panel


def _geometry_page(window):
    try:
        from foammesh.db.configurations_schema import Step
        return window._stepManager._pages[Step.GEOMETRY]
    except Exception:                                   # noqa: BLE001
        return None


def construct_state(panel) -> dict:
    from PySide6.QtCore import Qt
    from foammesh.core.geometry import construct as core

    table = panel._table
    shapes = []
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        usable = bool(item.data(Qt.ItemDataRole.UserRole + 1))
        ticks = [table.item(row, c).checkState() == Qt.CheckState.Checked
                 for c in (1, 2)]
        shapes.append({'name': item.data(Qt.ItemDataRole.UserRole),
                       'shown': item.text(), 'usable': usable,
                       'object': usable and ticks[0],
                       'tool': usable and ticks[1]})
    keep = panel._fields.get('_keep')
    steps = panel.steps()
    return {
        'shapes': shapes, 'kind': panel.kind(),
        'operation': panel.operationId(),
        'operations': {phase: list(ids) for phase, ids in core.PHASES.items()},
        'values': panel.values(),
        'keep': None if keep is None else keep.isChecked(),
        'keep_text': None if keep is None else keep.text(),
        'remove_sources': panel._remove.isChecked(),
        'steps': steps, 'result': steps[-1] if steps else '',
        'result_shown': not panel._resultLabel.isHidden(),
        'status': panel.status(), 'warning': panel._warning.text(),
        'busy': panel.busy()}


def construct_read(window, open_it: bool = False) -> dict:
    return construct_state(_construct_panel(window, open_it))


def construct_set(window, operation, objects=(), tools=(), values=None,
                  keep=None) -> dict:
    """Choose the operation, tick the Object and Tool columns (only the
    shapes named), fill the form, then press Apply."""
    from foammesh.core.geometry import construct as core

    panel = _construct_panel(window)
    if panel.busy():
        raise ValueError(CONSTRUCT_BUSY)
    known = [op for ids in core.PHASES.values() for op in ids]
    if operation not in known:
        raise ValueError('%s is not a Build solid operation; choose one of %s'
                         % (operation, ', '.join(known)))
    panel.selectOperation(operation)
    state = construct_state(panel)
    usable = {s['name']: s['usable'] for s in state['shapes']}
    for name in list(objects) + list(tools):
        if name not in usable:
            raise ValueError('%s is not a shape in the Build solid table'
                             % name)
        if not usable[name]:
            raise ValueError('%s is a mesh: cannot be combined' % name)
    for shape in usable:
        if usable[shape]:
            panel.tick(shape, 'object', shape in objects)
            panel.tick(shape, 'tool', shape in tools)
    for name, value in (values or {}).items():
        if name not in panel._fields or name == '_keep':
            raise ValueError('%s has no field %s; its fields are %s' % (
                operation, name, ', '.join(panel.values())))
        panel.setValue(name, value)
    if keep is not None:
        if '_keep' not in panel._fields:
            raise ValueError('%s has no Keep choice' % operation)
        panel.setKeep(bool(keep))
    before = len(panel.steps())
    panel.apply()
    return {'before': before}


def construct_add(window, remove_sources=None) -> dict:
    panel = _construct_panel(window)
    if panel.busy():
        raise ValueError(CONSTRUCT_BUSY)
    if remove_sources is not None:
        panel._remove.setChecked(bool(remove_sources))
    panel.addToCase()
    return construct_state(panel)


def construct_start_over(window) -> dict:
    panel = _construct_panel(window)
    if panel.busy():
        raise ValueError(CONSTRUCT_BUSY)
    panel.startOver()
    return construct_state(panel)
