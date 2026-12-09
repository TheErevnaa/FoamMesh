"""DP-6733. The line a read-only geometry editor shows above its fields.

Right-click > View/edit on a locked Geometry page opened the editor greyed
out, OK hidden, Cancel reading Close, and nothing said why; a double-click on
the same row explained itself. The editor now says why and offers the unlock
the page's banner offers.
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from foammesh.view.theming.metrics import GAP_TIGHT


def show_locked_note(dialog, layout, text: str, unlock=None) -> QWidget:
    """Put (or refresh) the note at the top of ``layout`` and return it."""
    note = dialog.findChild(QWidget, 'geometryEditorLockedNote')
    if note is None:
        note = QWidget(dialog)
        note.setObjectName('geometryEditorLockedNote')
        row = QHBoxLayout(note)
        row.setContentsMargins(0, 0, 0, GAP_TIGHT)
        label = QLabel(note)
        label.setObjectName('geometryEditorLockedText')
        label.setWordWrap(True)
        button = QPushButton(QCoreApplication.translate(
            'GeometryPage', 'Unlock…'), note)
        button.setObjectName('geometryEditorUnlock')
        row.addWidget(label, 1)
        row.addWidget(button)
        layout.insertWidget(0, note)
    label = note.findChild(QLabel, 'geometryEditorLockedText')
    button = note.findChild(QPushButton, 'geometryEditorUnlock')
    label.setText(text)
    try:
        button.clicked.disconnect()
    except (RuntimeError, TypeError):
        pass
    if unlock is not None:
        button.clicked.connect(lambda _checked=False: unlock())
    button.setVisible(unlock is not None)
    note.setVisible(True)
    return note
