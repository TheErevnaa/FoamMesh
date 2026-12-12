"""The window with no case open (Plan 57).

The cases to open and the fields of a new case are in the Get started box
(``widgets.get_started_dialog``), which opens at the start. With no case open
the settings column, the console and the viewport's tools are off the screen
(user, 2026-12-11), so this page of the column is not seen; its one button,
which opens the box again, stands in the middle of the empty viewport, and only
while the box is not there.
"""
from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtWidgets import QPushButton, QWidget

from foammesh.view.theming import smooth_corners


class EmptyCasePage(QWidget):
    getStartedRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._view = None
        self._button = QPushButton(self.tr('Get started…'), self)
        self._button.setObjectName('getStartedButton')
        self._button.setToolTip(self.tr('Open a case or make a new one'))
        self._button.setProperty('foammeshRole', 'primary')
        self._button.clicked.connect(
            lambda _checked=False: self.getStartedRequested.emit())
        self._button.hide()

    def standIn(self, view: QWidget) -> None:
        """The button's place is the middle of *view*, the viewport. The view
        is a native window, so what lies over it is one too."""
        self._view = view
        self._button.setParent(view)
        self._button.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        # A native window cannot be see-through: the shared corner routine.
        smooth_corners.smooth(self._button, fill='accent.fill', view=view)
        view.installEventFilter(self)

    def offer(self, on: bool) -> None:
        """Show the button, or take it away."""
        if on:
            self._place()
            self._button.raise_()
        self._button.setVisible(bool(on))

    def _place(self) -> None:
        if self._view is None:
            return
        self._button.adjustSize()
        middle, half = self._view.rect().center(), self._button.rect().center()
        self._button.move(QPoint(middle.x() - half.x(), middle.y() - half.y()))

    def eventFilter(self, watched, event) -> bool:
        if watched is self._view and event.type() == QEvent.Type.Resize:
            self._place()
        return False
