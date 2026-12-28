#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DP-9454: what Show steps draws besides the fields of an open page.

- :class:`StepCard`: one line over the window for a value that has no field on
  screen ("Target size: 8 m (was 12 m)") and for the name of an action.
- :func:`panel_of`: the table a row belongs to, whose own form shows the row.
- :func:`mark_row`: the outline's row an action works on, marked before it runs.
"""
from __future__ import annotations

import json
import logging

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import QFrame, QWidget

from foammesh.view.widgets.notice_card import NoticeCard

logger = logging.getLogger(__name__)

#: The outline's row whose page holds each list. A list with no row of its own
#: is shown in its table when that is on screen, else on the card.
_GMSH, _SNAPPY = 'engine_task:gmsh.', 'engine_task:snappy.'
PAGE_OF_LIST = {
    'gmsh.size_fields.controls': _GMSH + 'size_fields',
    'gmsh.surface_sizes.controls': _GMSH + 'size_fields',
    'gmsh.curve_controls.controls': _GMSH + 'curve_controls',
    'gmsh.volume_controls.controls': _GMSH + 'volume_controls',
    'gmsh.periodic_pairs.controls': _GMSH + 'periodic',
    'regions.items': _SNAPPY + 'domain_regions',
    'base_grid.vertices': _SNAPPY + 'base_grid',
    'base_grid.blocks': _SNAPPY + 'base_grid',
    'base_grid.edges': _SNAPPY + 'base_grid',
    'base_grid.patches': _SNAPPY + 'base_grid',
    'base_grid.merge_pairs': _SNAPPY + 'base_grid',
    'meshing.castellation.surface_refinements': _SNAPPY + 'castellation',
    'meshing.castellation.volume_refinements': _SNAPPY + 'castellation',
    'meshing.castellation.feature_bands': _SNAPPY + 'castellation',
    'meshing.castellation.volume_bands': _SNAPPY + 'castellation',
    'meshing.castellation.exclude_points': _SNAPPY + 'domain_regions',
    'meshing.layers.groups': _SNAPPY + 'layers',
}

#: The outline's row an action works on, by how its name begins (the first
#: that fits). A step is named by its page, a task by the end of its token.
GEOMETRY, PREPARATION = 'geometry', 'preparation'
_ROWS_OF_ACTIONS = (
    ('geometry.prepar', (PREPARATION,)), ('geometry.repair', (PREPARATION,)),
    ('geometry.wrap', (PREPARATION,)), ('geometry.', (GEOMETRY,)),
    ('mesh.check', ('.qa',)), ('quality.', ('.qa',)),
    ('case.export.', ('common.export',)),
    ('case.open_in_flow', ('common.export',)),
    ('mesh.gmsh.run', ('gmsh.compute',)),
)

#: The longest value a line writes out.
_LONGEST_VALUE = 80


def list_of(operation: str) -> tuple[str, str]:
    """``(collection, verb)`` when the operation creates, changes or removes
    a row of a list, else ``('', '')``."""
    from foammesh.core.facade.fields import REGISTRY
    collection, _, verb = str(operation).rpartition('.')
    if verb in ('create', 'patch', 'remove') and (
            collection in REGISTRY.collections):
        return collection, verb
    return '', ''


# ------------------------------------------------------------------- the words
def said(value, descriptor=None) -> str:
    """A value as the window writes it: On, 8 m, Wake box."""
    from foammesh.core import display_unit
    from foammesh.core.naming import humanise_option
    value = getattr(value, 'value', value)
    if value is None or value == '':
        return 'not set'
    if isinstance(value, bool):
        return 'On' if value else 'Off'
    unit = getattr(descriptor, 'unit', None)
    if getattr(descriptor, 'enum', None):
        return humanise_option(value)
    if isinstance(value, (int, float)) or (
            unit and isinstance(value, str) and _number(value) is not None):
        number = _number(value)
        if unit == 'm':
            return display_unit.format_length(number)
        return ' '.join(filter(None, (display_unit.significant(number)
                                      if isinstance(number, float)
                                      else str(number), unit)))
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= _LONGEST_VALUE else (
        text[:_LONGEST_VALUE - 1] + '…')


def _number(value):
    try:
        return value if isinstance(value, int) else float(value)
    except (TypeError, ValueError):
        return None


def named(key: str, descriptor=None) -> str:
    """What a value is called: its title, with the quantity of a component."""
    from foammesh.core.naming import humanise_option
    title = str(getattr(descriptor, 'title', '') or '').strip()
    if '.' in key and len(title) == 1:
        return f'{humanise_option(key.rsplit(".", 1)[0].split(".")[-1])} {title}'
    return title or humanise_option(key.rsplit('.', 1)[-1])


#: "No value before" is not "the value was not set".
NOTHING_BEFORE = object()


def line_for(key: str, value, descriptor=None, old=NOTHING_BEFORE) -> str:
    text = f'{named(key, descriptor)}: {said(value, descriptor)}'
    if old is NOTHING_BEFORE:
        return text
    return f'{text} (was {said(old, descriptor)})'


# -------------------------------------------------------------------- the card
class StepCard(NoticeCard):
    """One line near the foot of the window; it takes no clicks and goes by
    itself."""

    WIDEST = 720
    ABOVE_THE_FOOT = 48

    def __init__(self, window: QWidget):
        super().__init__(window, name='shownStepCard')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._goes = QTimer(self)
        self._goes.setSingleShot(True)
        self._goes.timeout.connect(self.hide)
        window.installEventFilter(self)
        self.hide()

    def say(self, text: str, seconds: float) -> None:
        self.setText(text)
        self._place()
        self.show()
        from foammesh.view.main_window.native_siblings import lift
        lift(self)
        self._goes.start(int(seconds * 1000) + 200)

    def _follow(self) -> None:
        """The whole line, always. "More…" is for a card that can be
        clicked; here it only took the room the end of the line needs."""
        self.line.setVisible(True)
        self.full.setVisible(False)
        self.more.setVisible(False)

    def _place(self) -> None:
        window = self.parentWidget()
        # The line's own width, its glyph and margins; never past the window.
        wanted = self.line.fontMetrics().horizontalAdvance(self.text()) + 64
        width = max(120, min(wanted, self.WIDEST, window.width() - 32))
        height = self.sizeHint().height()
        self.setGeometry((window.width() - width) // 2,
                         max(0, window.height() - height - self.ABOVE_THE_FOOT),
                         width, height)

    def eventFilter(self, watched, event) -> bool:          # noqa: N802
        if (event.type() == QEvent.Type.Resize and self.isVisible()
                and watched is self.parentWidget()):
            self._place()
        return False


# ------------------------------------------------------------------- the lists
def panel_of(root: QWidget, collection: str):
    """The table of *collection* on the page now showing, the fold it is
    behind opened; None while its page is not showing."""
    from foammesh.view.workflow_controls.child_controls import (
        ChildControlPanel)
    for panel in root.findChildren(ChildControlPanel):
        if panel.collection_id != collection or not panel._pageOnScreen():
            continue
        if not panel.isVisibleTo(root):
            _open_folds_over(panel, root)
        return panel
    return None


def _open_folds_over(panel, root) -> None:
    from foammesh.view.main_window.command_palette import (
        _HandMade, reveal_editor)
    reveal_editor(_HandMade('', panel), root)


def reveal(widget: QWidget) -> None:
    """Scroll every area round *widget* until it is in view."""
    from PySide6.QtWidgets import QScrollArea
    inner, area = widget, widget.parentWidget()
    while area is not None:
        if isinstance(area, QScrollArea) and area.widget() is not None:
            area.ensureWidgetVisible(inner)
        area = area.parentWidget()


# ----------------------------------------------------------------- the outline
def _items_of(navigation):
    for parent in getattr(navigation, '_branchNodes', {}).values():
        yield parent
        for row in range(parent.rowCount()):
            yield parent.child(row)


def row_of_action(navigation, operation: str, parameters: dict):
    """The outline's item that *operation* works on, or None."""
    from foammesh.db.configurations_schema import Step
    from foammesh.view.main_window.meshing_method_branch import (
        LEGACY_TOKEN_ALIASES)
    from foammesh.view.main_window.navigation_view import TOKEN_ROLE
    task = parameters.get('task_id') or parameters.get('stage')
    wanted = next((rows for begins, rows in _ROWS_OF_ACTIONS
                   if operation.startswith(begins)), ())
    if task and not wanted:
        wanted = (str(task),)
    for name in wanted:
        if name in (GEOMETRY, PREPARATION):
            step = Step.GEOMETRY if name == GEOMETRY else Step.GEOMETRY_REPAIR
            return navigation._items.get(step)
        for item in _items_of(navigation):
            token = str(item.data(TOKEN_ROLE) or '')
            if token.endswith(name):
                return item
        for prefix in (_SNAPPY, _GMSH):
            alias = LEGACY_TOKEN_ALIASES.get(
                prefix + name.rsplit('.', 1)[-1])
            for item in _items_of(navigation) if alias else ():
                if str(item.data(TOKEN_ROLE) or '') == alias:
                    return item
    return None


def mark_row(navigation, item, seconds: float) -> QFrame | None:
    """Frame the outline's row of *item* for *seconds*."""
    from foammesh.view.main_window.command_palette import flash
    tree = navigation._tree
    if item is None or not tree.isVisible():
        return None
    tree.scrollTo(item.index())
    return _framed(tree, tree.visualRect(item.index()), seconds, flash)


def mark_table_row(panel, key, seconds: float) -> QFrame | None:
    """Frame the row *key* of a list's table for *seconds*."""
    from foammesh.view.main_window.command_palette import flash
    keys = [str(one) for one in panel._rowKeys()]
    if str(key) not in keys or not panel.table.isVisible():
        return None
    item = panel.table.item(keys.index(str(key)), 0)
    if item is None:
        return None
    panel.table.scrollToItem(item)
    reveal(panel.table)
    rect = panel.table.visualItemRect(item)
    rect.setLeft(0)
    rect.setRight(panel.table.viewport().width() - 1)
    return _framed(panel.table, rect, seconds, flash)


def _framed(view, rect, seconds, flash):
    if rect.isEmpty():
        return None
    frame = flash(view.viewport(), int(seconds * 1000) + 200)
    if frame is not None:
        frame.setGeometry(rect)
    return frame


__all__ = ['NOTHING_BEFORE', 'PAGE_OF_LIST', 'StepCard', 'line_for',
           'list_of', 'mark_row', 'mark_table_row', 'named', 'panel_of',
           'reveal', 'row_of_action', 'said']
