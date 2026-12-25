#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""View > Copy view and View > Save view as... (Plan 39 VI15, I3).

``CaptureManager`` already writes a numbered PNG with a sidecar into the case.
That is a record, not what a user pastes into a report. These two are:

* *Copy view* puts the picture on the clipboard at 2x;
* *Save view as...* writes a PNG at 1x, 2x or 4x, optionally with a
  transparent background, and optionally with or without the legends and the
  overlay on top of the picture.

The legends are drawn by the viewport itself; the overlay (the card, the tool
rail, the progress strip and what is read off the view) is Qt, so it is painted
over the image from the live widgets. What only works the window is left out:
the handles of folded bars, the bars of buttons, the open panels, the notices.
"""
from __future__ import annotations

import contextlib
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLineEdit, QPushButton, QSizePolicy, QVBoxLayout,
    QWidget)
from foammesh.support.being_drawn import when_drawn
from widgets.async_dialog import getSaveFileName, openDialog

COPY_SCALE = 2
SCALES = (1, 2, 4)
#: DP-6602. The Save view as card is sized to its content: about 420 px wide
#: with a 16 px margin on every side, so no row reaches the card edge.
SAVE_VIEW_WIDTH = 420
SAVE_VIEW_MARGIN = 16
#: DP-8744. What *Include the overlay* paints, by object name: the card, the
#: tool rail, the progress strip, and the figures read off the view. Named one
#: by one: a control put over the view later is in no picture unasked.
_OVERLAY = ('viewportOverlay', 'viewportRail', 'viewportProgressStrip',
            'viewportLegend', 'deviationPanel', 'inspectorCard')


def overlayWidgets(view: QWidget) -> list:
    """The visible Qt widgets that belong in a picture, back to front."""
    found = []
    for child in view.children():
        if not isinstance(child, QWidget) or child.isWindow():
            continue
        # The progress strip stands among the notices.
        inside = (child.children() if child.objectName() == 'noticeStrip'
                  else (child,))
        found += [one for one in inside if isinstance(one, QWidget)
                  and one.objectName() in _OVERLAY and one.isVisible()]
    return found


def _placeOf(widget: QWidget, view: QWidget) -> QRect:
    return QRect(widget.mapTo(view, QPoint()), widget.size())


def composeView(view, *, scale: int = COPY_SCALE, transparent: bool = False,
                legends: bool = True, overlay: bool = True,
                includes=None) -> QImage | None:
    """The picture, with the Qt overlay painted over it when asked.

    *includes* (Plan 43 LY15) is the snapshot's Include boxes: ``legend``,
    ``worst``, ``caption``."""
    # Plan 43 LY11. The legend is a Qt widget now, so "without the legends"
    # has to leave it out of the overlay as well.
    widgets = [widget for widget in overlayWidgets(view)
               if legends or widget.objectName() != 'viewportLegend'
               ] if overlay else []
    kept = getattr(view, 'withOverlay', None) if overlay else None
    with (kept([_placeOf(widget, view) for widget in widgets]) if callable(kept)
          else contextlib.nullcontext()):
        image = view.grabImage(scale, transparent=transparent,
                               legends=legends, includes=includes)
    if image is None or not overlay:
        return image
    factor = image.width() / max(view.width(), 1)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        for widget in widgets:
            painter.save()
            place = _placeOf(widget, view)
            painter.translate(place.x() * factor, place.y() * factor)
            painter.scale(factor, factor)
            widget.render(painter, QPoint())
            painter.restore()
    finally:
        painter.end()
    return image


def copyView(view, *, scale: int = COPY_SCALE, transparent: bool = False,
             overlay: bool = True, includes=None) -> QImage | None:
    """Put the picture on the clipboard. Returns the image, None if it could not draw."""
    image = composeView(view, scale=scale, transparent=transparent,
                        overlay=overlay, includes=includes)
    if image is not None:
        QGuiApplication.clipboard().setImage(image)
    return image


def saveView(view, path, *, scale: int = COPY_SCALE, transparent: bool = False,
             legends: bool = True, overlay: bool = True) -> bool:
    """Write the picture as a PNG at *path*."""
    image = composeView(view, scale=scale, transparent=transparent,
                        legends=legends, overlay=overlay)
    if image is None:
        return False
    target = Path(path)
    if target.suffix.lower() != '.png':
        target = target.with_suffix('.png')
    from foammesh.support.whole_files import whole
    with whole(target) as part:                              # DP-7971
        saved = bool(image.save(str(part.path), 'PNG'))
        if not saved:
            part.discard()
    return saved


class SaveViewDialog(QDialog):
    """The options of *Save view as...* and where to put the file."""

    def __init__(self, parent=None, *, directory: str = ''):
        super().__init__(parent)
        self.setObjectName('saveViewDialog')
        self.setWindowTitle(self.tr('Save view as'))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*(SAVE_VIEW_MARGIN,) * 4)
        form = QFormLayout()
        form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
        outer.addLayout(form)
        row = QHBoxLayout()
        self._path = QLineEdit(str(Path(directory) / 'view.png') if directory
                               else 'view.png')
        self._path.setObjectName('saveViewPath')
        self._path.setSizePolicy(QSizePolicy.Policy.Ignored,
                                 QSizePolicy.Policy.Fixed)
        self._path.setToolTip(self._path.text())
        self._path.textChanged.connect(self._path.setToolTip)
        browse = QPushButton(self.tr('Browse…'))
        browse.clicked.connect(self._browse)
        row.addWidget(self._path, 1)
        row.addWidget(browse)
        form.addRow(self.tr('File'), row)
        self._scale = QComboBox()
        self._scale.setObjectName('saveViewScale')
        for value in SCALES:
            self._scale.addItem('{0}×'.format(value), value)
        self._scale.setCurrentIndex(SCALES.index(COPY_SCALE))
        form.addRow(self.tr('Size'), self._scale)
        self._transparent = QCheckBox(self.tr('Transparent background'))
        self._transparent.setObjectName('saveViewTransparent')
        self._legends = QCheckBox(self.tr('Include the legend'))
        self._legends.setObjectName('saveViewLegend')
        self._legends.setChecked(True)
        self._overlay = QCheckBox(self.tr('Include the overlay'))
        self._overlay.setObjectName('saveViewOverlay')
        self._overlay.setChecked(True)
        for box in (self._transparent, self._legends, self._overlay):
            form.addRow(box)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)
        self.setFixedWidth(SAVE_VIEW_WIDTH)
        self.adjustSize()

    def _browse(self):
        # Plan 50 IP19: no nested event loop.
        getSaveFileName(
            self, self.tr('Save view as'), self._path.text(),
            self.tr('PNG image (*.png)'),
            then=lambda path, _filter: path and self._path.setText(path))

    def setPath(self, path: str) -> None:
        self._path.setText(str(path))

    def options(self) -> dict:
        return {'path': self._path.text().strip(),
                'scale': int(self._scale.currentData()),
                'transparent': self._transparent.isChecked(),
                'legends': self._legends.isChecked(),
                'overlay': self._overlay.isChecked()}


def saveViewAs(view, parent=None, *, directory: str = '') -> str | None:
    """Ask, then write. Returns the path written, or None (also while the
    dialog is open: Plan 50 IP19 opens it without a nested event loop, and
    the write follows the answer).

    Plan 43 LY15. *Save view as…* is the snapshot popover now, with the
    options of this dialog and the other five formats; the dialog below is
    what answers when the window has no popover to show.
    """
    window = view.window() if hasattr(view, 'window') else None
    show = getattr(window, 'showSnapshot', None)
    if callable(show):
        show()
        return None
    dialog = SaveViewDialog(parent, directory=directory)
    written = []

    def answered(result):
        if result != QDialog.DialogCode.Accepted:
            return
        options = dialog.options()
        path = options.pop('path')
        if path:
            when_drawn(lambda: saveView(view, path, **options)
                       and written.append(path))

    openDialog(dialog, answered)
    return written[0] if written else None
