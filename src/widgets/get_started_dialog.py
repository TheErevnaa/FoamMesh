#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Plan 57: the Get started box.

One box to begin in: the cases to open on the left, a new case on the right.
The right side is the New case sheet itself (``NewProjectDialog`` in create
mode), with its fields and keys. The left side lists the version files of the
project folder chosen on the right and, under them, the cases opened lately,
none twice. The folder is read on a worker thread, so a slow or network folder
never holds the window.

It asks and the window does: every way on is a signal.
"""
from datetime import date, datetime
import logging
import threading
import weakref

from PySide6.QtCore import QLocale, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QPushButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from foammesh.core.case import project as projects
from foammesh.view.theming.metrics import GAP_SECTION

from .new_project_dialog import NewProjectDialog

logger = logging.getLogger(__name__)

PATH_ROLE = Qt.ItemDataRole.UserRole
#: The folder is read this long after the last key typed in its box.
FOLDER_DELAY_MS = 250
LIST_WIDTH = 300


def said_when(when, today=None, locale=None) -> str:
    """*when* (a timestamp) as the list says it: today, yesterday, a date."""
    if when is None:
        return ''
    try:
        day = datetime.fromtimestamp(when).date()
    except (OSError, OverflowError, ValueError):
        return ''
    ago = ((today or date.today()) - day).days
    if ago == 0:
        return GetStartedDialog.tr('today')
    if ago == 1:
        return GetStartedDialog.tr('yesterday')
    return (locale or QLocale()).toString(
        day, QLocale.FormatType.ShortFormat)


class _FolderRelay(QObject):
    """Brings a worker's answer to the GUI thread. One, never destroyed: a
    folder that answers late may find its box gone (Plan 45 W3)."""
    answered = Signal(object)

    def __init__(self):
        super().__init__()
        self.answered.connect(self._deliver)

    @staticmethod
    def _deliver(answer):
        from shiboken6 import isValid
        ref, token, rows = answer
        box = ref()
        if box is not None and isValid(box):
            box._folderAnswered(token, rows)


_relays = []


class GetStartedDialog(NewProjectDialog):
    #: A case chosen in the list.
    openRequested = Signal(str)
    #: Open file...: the window's own file picker.
    fileRequested = Signal()
    exampleRequested = Signal(str)

    def __init__(self, parent, path=None, recents=(), route=None,
                 routeOptions=None, examples=()):
        self._recents = list(recents)
        self._inFolder = []
        self._folder = None
        self._token = 0
        self._reading = False
        super().__init__(parent, self.tr('Get started'), path,
                         projectVersion='', mode='create', route=route,
                         routeOptions=routeOptions)
        self.setObjectName('getStartedBox')
        create = self._buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        create.setText(self.tr('Create'))
        create.setObjectName('getStartedCreate')
        close = self._buttonBox.button(QDialogButtonBox.StandardButton.Cancel)
        close.setText(self.tr('Close'))
        close.setObjectName('getStartedClose')
        # The folder first: the list beside it follows it.
        form = self._widget._ui.formLayout
        row = form.takeRow(self._widget._ui.horizontalLayout)
        form.insertRow(0, row.labelItem.widget(), row.fieldItem.layout())
        self._examples = list(examples)
        self._fillExamples(self._examples)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(FOLDER_DELAY_MS)
        self._timer.timeout.connect(self.readFolder)
        self._widget.pathChanged.connect(lambda _path: self._folderChanged())
        self._showCases()
        self.readFolder()
        self.resize(self.sizeHint().width(), max(self.sizeHint().height(), 400))

    # -- the two sides -------------------------------------------------------

    def _contentLayout(self):
        sides = QHBoxLayout(self)
        sides.setSpacing(GAP_SECTION * 2)
        left = QVBoxLayout()
        title = QLabel(self.tr('Open a case'), self)
        title.setObjectName('getStartedOpenTitle')
        left.addWidget(title)

        self._cases = QTreeWidget(self)
        self._cases.setObjectName('getStartedCases')
        self._cases.setAccessibleName(self.tr('Cases to open'))
        self._cases.setColumnCount(2)
        self._cases.setHeaderHidden(True)
        self._cases.setRootIsDecorated(False)
        self._cases.setItemsExpandable(False)
        self._cases.setIndentation(12)
        self._cases.setUniformRowHeights(True)
        self._cases.setMinimumWidth(LIST_WIDTH)
        self._cases.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._cases.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self._cases.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._cases.itemActivated.connect(self._activated)
        left.addWidget(self._cases, 1)

        ways = QHBoxLayout()
        self._fileButton = QPushButton(self.tr('Open file…'), self)
        self._fileButton.setObjectName('getStartedOpenFile')
        self._fileButton.setToolTip(
            self.tr('Open a FoamMesh project (.foammesh) from anywhere'))
        self._fileButton.clicked.connect(
            lambda _checked=False: self.fileRequested.emit())
        self._exampleButton = QPushButton(self.tr('Open example'), self)
        self._exampleButton.setObjectName('getStartedOpenExample')
        self._exampleButton.setToolTip(
            self.tr('Start from a model that ships with FoamMesh'))
        for button in (self._fileButton, self._exampleButton):
            button.setAutoDefault(False)
            ways.addWidget(button)
        ways.addStretch(1)
        left.addLayout(ways)

        right = QVBoxLayout()
        title = QLabel(self.tr('New case'), self)
        title.setObjectName('getStartedNewTitle')
        right.addWidget(title)
        sides.addLayout(left, 2)
        sides.addLayout(right, 3)
        return right

    def _fillExamples(self, examples):
        menu = QMenu(self._exampleButton)
        menu.setToolTipsVisible(True)
        for example in examples:
            action = menu.addAction(example.title)
            action.setToolTip(example.summary)
            action.triggered.connect(
                lambda _checked=False, name=example.name:
                self.exampleRequested.emit(name))
        self._exampleButton.setMenu(menu)
        self._exampleButton.setVisible(bool(examples))

    def accept_choice(self):
        """Close the box on a case or an example chosen: ``accept()`` is
        Create's, and wants a usable folder."""
        self.done(self.DialogCode.Accepted)

    # -- the list ------------------------------------------------------------

    def cases(self) -> list[dict]:
        """The rows as listed: ``{group, name, path, when}``; *group* is
        ``in_this_folder`` or ``recent``."""
        recent = projects.recent_cases(self._recents, self._inFolder)
        return ([{'group': 'in_this_folder', **row} for row in self._inFolder]
                + [{'group': 'recent', **row} for row in recent])

    def _showCases(self):
        self._cases.clear()
        titles = {'in_this_folder': self.tr('In this folder'),
                  'recent': self.tr('Recent')}
        groups = {}
        for row in self.cases():
            group = groups.get(row['group'])
            if group is None:
                group = QTreeWidgetItem([titles[row['group']], ''])
                group.setFlags(Qt.ItemFlag.ItemIsEnabled)
                font = group.font(0)
                font.setBold(True)
                group.setFont(0, font)
                self._cases.addTopLevelItem(group)
                group.setExpanded(True)
                groups[row['group']] = group
            item = QTreeWidgetItem([row['name'], said_when(row['when'])])
            item.setData(0, PATH_ROLE, row['path'])
            for column in (0, 1):
                item.setToolTip(column, row['path'])
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight
                                  | Qt.AlignmentFlag.AlignVCenter)
            group.addChild(item)
        if not groups:
            empty = QTreeWidgetItem([self.tr('No cases yet'), ''])
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self._cases.addTopLevelItem(empty)

    def _activated(self, item, _column=0):
        path = item.data(0, PATH_ROLE)
        if path:
            self.openRequested.emit(str(path))

    def examples(self) -> list[dict]:
        return [{'name': one.name, 'title': one.title}
                for one in self._examples]

    def refusal(self) -> str:
        """Why Create cannot be pressed, as the form says it; '' if it can."""
        return '' if self.projectPath() is not None \
            else self._widget._ui.validationMessage.text()

    # -- the project folder --------------------------------------------------

    def folder(self) -> str:
        """The project folder typed or chosen on the right."""
        return self._widget.projectLocation()

    def setFolder(self, path) -> None:
        self._widget.setProjectLocation(str(path))

    def reading(self) -> bool:
        """Whether the list still waits for the folder on the right."""
        return self._reading or self.folder() != self._folder

    def _folderChanged(self):
        if self.folder() != self._folder:
            self._timer.start()

    def readFolder(self):
        """Ask a worker for the version files of the folder on the right."""
        self._folder = folder = self.folder()
        self._token += 1
        self._reading = True
        if not _relays:
            _relays.append(_FolderRelay())
        answer = (weakref.ref(self), self._token)

        def work():
            try:
                rows = projects.cases_in(folder) if folder else []
            except Exception:  # noqa: BLE001 - a list, never a reason to stop
                logger.debug('the folder was not read', exc_info=True)
                rows = []
            _relays[0].answered.emit((*answer, rows))

        threading.Thread(target=work, name='foammesh-cases-in-folder',
                         daemon=True).start()

    def _folderAnswered(self, token, rows):
        if token != self._token:
            return
        self._reading = False
        if rows != self._inFolder:
            self._inFolder = rows
            self._showCases()
