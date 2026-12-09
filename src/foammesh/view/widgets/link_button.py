"""Plan 44 MF20. A secondary action drawn as a one-line text link.

A button that is not the step's main action does not get a row of its own the
width of the sheet. It is a flat, 20 px high text link the width of its words;
a few of them share one row. The widget stays the same ``QPushButton`` with the
same object name and signal, so nothing that clicks it or finds it changes.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QHBoxLayout, QPushButton, QSizePolicy,
                               QWidget)

from foammesh.view.theming.metrics import GAP_SECTION

#: The height of one link row (Plan 44 MF20).
LINK_ROW_HEIGHT = 20
#: The role the style sheet can key on.
LINK_ROLE = 'link'


def as_link(button: QPushButton) -> QPushButton:
    """Make *button* a left-aligned text link; return it."""
    button.setFlat(True)
    button.setProperty('foammeshRole', LINK_ROLE)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(LINK_ROW_HEIGHT)
    button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    return button


#: DP-6737. The role of a secondary action drawn with its icon.
TOOL_ACTION_ROLE = 'toolAction'
#: The height of a tool action: the 20 px link row plus room for a frame.
TOOL_ACTION_HEIGHT = 24


def as_tool_action(button: QPushButton, icon_path: str) -> QPushButton:
    """DP-6737. Make *button* a flat icon-and-words action; return it.

    The Geometry page's Construct, Convert CAD to surface and Farfield were
    blue text links, read as links to somewhere else rather than as tools
    that make something. Same button, object name and signal; the icon is
    the theme's tinted one, so it follows light and dark.
    """
    from PySide6.QtCore import QSize

    from foammesh.view.theming.icons import apply_tinted_icon

    button.setFlat(True)
    button.setProperty('foammeshRole', TOOL_ACTION_ROLE)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(TOOL_ACTION_HEIGHT)
    button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    apply_tinted_icon(button, icon_path, QSize(16, 16))
    return button


def link_row(parent: QWidget, name: str, *buttons: QPushButton) -> QWidget:
    """One row holding *buttons* as links, packed to the left."""
    row = QWidget(parent)
    row.setObjectName(name)
    box = QHBoxLayout(row)
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(GAP_SECTION)
    for button in buttons:
        button.setParent(row)
        box.addWidget(as_link(button), 0)
    box.addStretch(1)
    return row
