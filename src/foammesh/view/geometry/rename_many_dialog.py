#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""New names for several boundaries at once, seen beside the old before OK."""
from __future__ import annotations

from PySide6.QtCore import QSize
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog,
                               QDialogButtonBox, QFormLayout, QHeaderView,
                               QLabel, QLineEdit, QStackedWidget,
                               QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from foammesh.app import app
from foammesh.core.geometry.patches import many_names
from foammesh.view.facade_client import FailedResult, submit
from foammesh.view.theming.metrics import CompactSpinBox


class RenameManyDialog(QDialog):
    """A prefix with a number, find and replace, or the side each lies on."""

    def __init__(self, parent, names, others=()):
        """*names* is ``{row key: name now}``; *others* are the names of the
        rows that are not renamed."""
        super().__init__(parent)
        self.setObjectName('renameManyDialog')
        self.setWindowTitle(self.tr('Rename boundaries'))
        self._before = dict(names)
        self._after = dict(names)
        self._others = list(others)
        self._sides = None          # the names by position, once asked for

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.by = QComboBox(self)
        self.by.setObjectName('renameManyBy')
        for text, way in (
                (self.tr('Prefix and number'), many_names.PREFIX),
                (self.tr('Find and replace'), many_names.REPLACE),
                (self.tr('Position'), many_names.POSITION)):
            self.by.addItem(text, way)
        form.addRow(self.tr('Name by'), self.by)
        layout.addLayout(form)

        self._pages = QStackedWidget(self)
        self.prefix = QLineEdit(self._common(), self)
        self.prefix.setObjectName('renameManyPrefix')
        self.start = CompactSpinBox(self)
        self.start.setObjectName('renameManyStart')
        self.start.setRange(0, 999999)
        self.start.setValue(1)
        self._page((self.tr('Prefix'), self.prefix),
                   (self.tr('First number'), self.start))
        self.find = QLineEdit(self)
        self.find.setObjectName('renameManyFind')
        self.replace = QLineEdit(self)
        self.replace.setObjectName('renameManyReplace')
        self._page((self.tr('Find'), self.find),
                   (self.tr('Replace with'), self.replace))
        page = QWidget(self)
        note = QLabel(self.tr(
            'x_min, x_max, y_min, y_max, bottom and top: the side of its body '
            'each flat boundary lies on. The others keep their names.'), page)
        note.setWordWrap(True)
        QVBoxLayout(page).addWidget(note)
        self._pages.addWidget(page)
        layout.addWidget(self._pages)

        self.table = QTableWidget(len(names), 2, self)
        self.table.setObjectName('renameManyTable')
        self.table.setHorizontalHeaderLabels(
            [self.tr('Name now'), self.tr('New name')])
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.table, 1)

        self.note = QLabel(self)
        self.note.setObjectName('renameManyNote')
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self.by.currentIndexChanged.connect(self._byChanged)
        for box in (self.prefix, self.find, self.replace):
            box.textChanged.connect(self._show)
        self.start.valueChanged.connect(self._show)
        self._show()

    def sizeHint(self):
        return QSize(460, 480)

    def names(self) -> dict:
        """``{row key: new name}`` of every row shown."""
        return dict(self._after)

    def _common(self) -> str:
        """The beginning all the names share, without a number at its end."""
        names = list(self._before.values())
        length = 0
        while all(len(name) > length and name[length] == names[0][length]
                  for name in names):
            length += 1
        return names[0][:length].rstrip('0123456789')

    def _page(self, *rows) -> None:
        page = QWidget(self)
        form = QFormLayout(page)
        form.setContentsMargins(0, 0, 0, 0)
        for text, box in rows:
            form.addRow(text, box)
        self._pages.addWidget(page)

    def _byChanged(self, index) -> None:
        self._pages.setCurrentIndex(index)
        if (self.by.currentData() == many_names.POSITION
                and self._sides is None):
            def told(result):
                if isinstance(result, FailedResult):
                    self.note.setText(result.message)
                    return
                self._sides = {row['geometry_id']: row['after']
                               for row in result.payload['names']}
                self._show()

            submit(app.facadeClient, 'geometry.rename_many', {
                'geometry_ids': list(self._before),
                'by': many_names.POSITION, 'preview': True}, then=told)
        self._show()

    def _show(self, *_changed) -> None:
        way = self.by.currentData()
        if way == many_names.PREFIX:
            after = many_names.with_prefix(
                self._before, self.prefix.text().strip(), self.start.value())
        elif way == many_names.REPLACE:
            after = {key: name.strip() for key, name in many_names.replaced(
                self._before, self.find.text(), self.replace.text()).items()}
        else:
            after = dict(self._sides or self._before)
        self._after = after
        for row, key in enumerate(self._before):
            for column, text in enumerate((self._before[key], after[key])):
                self.table.setItem(row, column, QTableWidgetItem(text))
        why = many_names.refused(self._before, after, self._others)
        if not why and after == self._before:
            why = self.tr('No name changes.')
        self.note.setText(why)
        self.buttons.button(
            QDialogButtonBox.StandardButton.Ok).setEnabled(not why)
