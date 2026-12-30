#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The capture gallery: find the picture again, and put its view back.

A picture with no record of what it shows is a liability in a design review --
nobody can tell whether it is of the mesh currently in the case. Each thumbnail
here carries its sidecar, so *Restore view* works and a capture of a superseded
mesh is badged rather than passed off as current.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from pathlib import Path
import threading

from PySide6.QtCore import (
    QBuffer, QCoreApplication, QSize, Qt, QTimer, Signal)
from PySide6.QtGui import QDesktopServices, QImage, QImageReader, QPixmap
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget)

from foammesh.core.capture import CaptureRecord
from foammesh.view.theming.metrics import (
    FORM_MARGIN, GAP_TIGHT, apply_prose_measure)


THUMBNAIL = QSize(240, 150)
COLUMNS = 3


def read_thumbnail(path: Path) -> QImage:
    """The picture at *path*, small; a null image when it cannot be read.

    Off the window's thread. The file is read first and closed, so the
    picture can be deleted while it is still being worked out.
    """
    data = QBuffer()
    try:
        data.setData(Path(path).read_bytes())
    except OSError:
        return QImage()
    reader = QImageReader(data)
    if Path(path).suffix.lower() == '.svg':
        # Asked for its size an SVG is read under the interpreter's lock:
        # MEASURED 0.5 s of the window for one of 11 MB, against 3 ms so.
        image = reader.read()
        return image if image.isNull() else image.scaled(
            THUMBNAIL, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
    size = reader.size()
    if size.isValid():
        reader.setScaledSize(size.scaled(
            THUMBNAIL, Qt.AspectRatioMode.KeepAspectRatio))
    return reader.read()


def _read_thumbnails(wanted: deque, made: deque) -> None:
    while True:
        try:
            number, path = wanted.popleft()
        except IndexError:
            return
        made.append((number, read_thumbnail(path)))


def _signature(path: Path):
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def _taken(created: str) -> str:
    """DP-8414. When a picture was taken, by the clock of the person: it is
    kept in UTC, and was shown so with nothing that said it."""
    try:
        moment = datetime.fromisoformat(created.replace('Z', '+00:00'))
    except ValueError:
        return created[:19].replace('T', ' ')
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime('%Y-%m-%d %H:%M:%S')


class CaptureCard(QFrame):
    restoreRequested = Signal(object)
    deleteRequested = Signal(object)
    revealRequested = Signal(object)

    def __init__(self, record: CaptureRecord, path: Path, stale: bool,
                 parent=None):
        super().__init__(parent)
        self._record = record
        self._path = path
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(FORM_MARGIN, FORM_MARGIN, FORM_MARGIN, FORM_MARGIN)
        layout.setSpacing(GAP_TIGHT)

        # DP-8125. The picture comes later; its place is kept for it.
        self._thumbnail = QLabel()
        self._thumbnail.setMinimumSize(THUMBNAIL)
        self._thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._thumbnail)

        # DP-9100: the picture, its drawing and its PDF share their time.
        caption = QLabel('{0}\n{1}'.format(
            record.label or _taken(record.created), path.name))
        caption.setToolTip(str(path))
        layout.addWidget(caption)

        self._badge = None
        self.setStale(stale)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        restore = QPushButton(self.tr('Restore view'))
        restore.setEnabled(bool(record.camera))
        restore.setToolTip(
            self.tr('Put the camera back where this picture was taken')
            if record.camera
            else self.tr('This picture has no saved view to restore'))
        reveal = QPushButton(self.tr('Reveal'))
        remove = QPushButton(self.tr('Delete'))
        buttons.addWidget(restore)
        buttons.addWidget(reveal)
        buttons.addWidget(remove)
        layout.addLayout(buttons)

        restore.clicked.connect(lambda: self.restoreRequested.emit(record))
        reveal.clicked.connect(lambda: self.revealRequested.emit(path))
        remove.clicked.connect(lambda: self.deleteRequested.emit(record))

    def record(self):
        return self._record

    def isStale(self) -> bool:
        return self._badge is not None

    def setThumbnail(self, image: QImage) -> None:
        if image.isNull():
            kind = self._path.suffix.lstrip('.').upper()
            self._thumbnail.setText(
                self.tr('No preview of {0} files').format(kind)
                if kind in ('PDF', 'EPS', 'PS', 'TEX', 'YUV', 'XPM', 'PPM')
                and self._path.is_file() else self.tr('Image missing'))
        else:
            self._thumbnail.setPixmap(QPixmap.fromImage(image))

    def setStale(self, stale: bool) -> None:
        if stale and self._badge is None:
            badge = QLabel(self.tr('Mesh has changed since this picture'))
            badge.setObjectName('captureStale')
            badge.setProperty('severity', 'warning')
            badge.setWordWrap(True)
            self.layout().insertWidget(2, badge)       # below the caption
            self._badge = badge
        elif not stale and self._badge is not None:
            self._badge.hide()
            self._badge.deleteLater()
            self._badge = None


class CapturesPage(QWidget):
    restoreRequested = Signal(object)
    deleteRequested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('capturesPage')

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._empty = QLabel(self.tr(
            'No captures yet. Use Capture on the viewport toolbar to save a '
            'picture of the mesh into this case.'))
        self._empty.setWordWrap(True)
        # DP-220. Running text is ranged left and held to a measure,
        # so its lines all start at one edge instead of at three.
        self._empty.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        apply_prose_measure(self._empty)
        layout.addWidget(self._empty)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(FORM_MARGIN, FORM_MARGIN, FORM_MARGIN, FORM_MARGIN)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._scroll.setWidget(self._grid_host)
        layout.addWidget(self._scroll, 1)
        self._scroll.setVisible(False)

        #: The cards by picture, each with the file it was made of.
        self._cards: dict = {}
        # DP-8125. A card's number and file, for the thread that reads; its
        # number and picture, for the timer that shows them.
        self._wanted: deque = deque()
        self._made: deque = deque()
        self._reading: dict = {}
        self._number = 0
        self._reader = None
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._showThumbnails)
        application = QCoreApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(self._wanted.clear)

    def _wantThumbnail(self, card: CaptureCard, path: Path) -> None:
        self._number += 1
        self._reading[self._number] = card
        self._wanted.append((self._number, path))
        self._timer.start()

    def _showThumbnails(self) -> None:
        while self._made:
            number, image = self._made.popleft()
            card = self._reading.pop(number, None)
            if card is not None:
                card.setThumbnail(image)
        if self._reader is None or not self._reader.is_alive():
            if self._wanted:
                self._reader = threading.Thread(
                    target=_read_thumbnails, args=(self._wanted, self._made),
                    name='capture-thumbnails', daemon=False)
                self._reader.start()
            elif not self._made:
                self._reader = None
                self._timer.stop()

    def setCaptures(self, records, directory: Path, fingerprint: str = ''):
        """Show *records*. DP-8125: a picture that is here already keeps its
        card, so only a new one is read."""
        while self._grid.count():
            self._grid.takeAt(0)
        kept, self._cards = self._cards, {}

        self._empty.setVisible(not records)
        self._scroll.setVisible(bool(records))

        for position, record in enumerate(records):
            path = Path(directory) / record.image
            of = (record, _signature(path))
            found = kept.get(path)
            if found is not None and found[0] == of:
                card = kept.pop(path)[1]
                card.setStale(record.is_stale(fingerprint))
            else:
                card = CaptureCard(record, path, record.is_stale(fingerprint),
                                   self._grid_host)
                card.restoreRequested.connect(self.restoreRequested)
                card.deleteRequested.connect(self.deleteRequested)
                card.revealRequested.connect(self._reveal)
                self._wantThumbnail(card, path)
            self._cards[path] = (of, card)
            self._grid.addWidget(card, position // COLUMNS, position % COLUMNS)

        gone = [card for _of, card in kept.values()]
        for number, card in list(self._reading.items()):
            if card in gone:
                del self._reading[number]
        for card in gone:
            card.hide()
            card.deleteLater()

    def cardCount(self) -> int:
        return self._grid.count()

    def readCaptures(self) -> list:
        """DP-9560. What the cards show, in their order."""
        read = []
        for path, (_of, card) in self._cards.items():
            record = card.record()
            read.append({
                'image': path.name, 'path': str(path),
                'label': record.label, 'created': record.created,
                'taken': _taken(record.created), 'format': record.format,
                'run_id': record.run_id, 'result': record.result,
                'mesh_changed_since': card.isStale(),
                'has_view': bool(record.camera)})
        return read

    def press(self, action: str, image: str) -> None:
        """DP-9560. *Restore view* or *Delete* of the card of *image*."""
        card = next(card for path, (_of, card) in self._cards.items()
                    if path.name == image)
        (self.restoreRequested if action == 'restore'
         else self.deleteRequested).emit(card.record())

    def _reveal(self, path: Path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
