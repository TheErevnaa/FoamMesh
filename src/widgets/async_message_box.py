#!/usr/bin/env python
# -*- coding: utf-8 -*-

import asyncio
import os

from widgets.async_dialog import openLater

import shiboken6

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import (
    QBoxLayout, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QLabel, QMessageBox,
    QSizePolicy, QWidget,
)
from widgets.layout_widgets import form_widgets


# --------------------------------------------------------------------------- #
# Plan 44 MF26 -- the dialog language (mockup `.snap`, M:333-345)
#
# A sheet dialog is a ``QDialog[foammeshRole="sheetDialog"]``: the raised
# surface, radius 6, padding 10 12 12 with an 8 px gap, a caps section title,
# a 78 px label column and its buttons on the right, secondary then primary.
# The colours, the radius and the button order are the stylesheet's
# (``qss/dialogs.qss.tmpl``); what Qt only takes from code -- the layout
# margins, the caps face and the label column -- is set here, once, for every
# box this module builds and for the dialogs that ask for the look.
# --------------------------------------------------------------------------- #

SHEET_ROLE = 'sheetDialog'
#: The caps title of a box (its window title, restated inside the sheet).
SHEET_TITLE = 'sheetDialogTitle'
#: A caps section title inside a dialog's body.
SHEET_SECTION = 'sheetSectionTitle'
#: The label column of the mockup's `.row` grid.
SHEET_LABEL_WIDTH = 78
#: `.snap` padding 10 12 12, as (left, top, right, bottom).
SHEET_MARGINS = (12, 10, 12, 12)
#: `.snap` gap.
SHEET_GAP = 8


def captionFont():
    """The caps face of a section title (``fonts.caps_font``)."""
    from foammesh.view.theming import fonts, metrics
    return fonts.caps_font(metrics.TYPE_CAPS)


def sectionTitle(text: str, parent=None, objectName: str = SHEET_SECTION) -> QLabel:
    """A caps section title (mockup `.snap .st`)."""
    label = QLabel(text, parent)
    label.setObjectName(objectName)
    label.setFont(captionFont())
    label.setAccessibleName(text)
    return label


def orderButtons(dialog) -> None:
    """Lay every button box of *dialog* out again, secondary then primary.

    ``QDialogButtonBox`` reads its order (the stylesheet's ``button-layout``)
    once, when it is built, and caches the rule it read. A box built before
    its dialog became a sheet -- every ``QMessageBox``, and every ``.ui`` form
    -- would keep the platform order, OK before Cancel, so its rule is read
    again and the buttons laid out again.
    """
    for buttons in dialog.findChildren(QDialogButtonBox):
        style = buttons.style()
        style.unpolish(buttons)
        style.polish(buttons)
        orientation = buttons.orientation()
        # The layout is only rebuilt when the orientation changes.
        buttons.setOrientation(Qt.Orientation.Vertical
                               if orientation == Qt.Orientation.Horizontal
                               else Qt.Orientation.Horizontal)
        buttons.setOrientation(orientation)


def labelGrid(form: QFormLayout) -> None:
    """The 78 px label column of the mockup's `.row`, labels to the left."""
    form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    form.setHorizontalSpacing(SHEET_GAP)
    form.setVerticalSpacing(SHEET_GAP)
    for label in form_widgets(form, QFormLayout.ItemRole.LabelRole):
        if isinstance(label, QLabel):
            # At least the column; never less than the words, or an explicit
            # minimum would let the form squeeze a long label below its text.
            label.setMinimumWidth(max(SHEET_LABEL_WIDTH, label.sizeHint().width()))
            label.setProperty('foammeshSheetLabel', True)


def makeSheet(dialog: QDialog, title: str | None = None) -> QLabel | None:
    """Give *dialog* the sheet look; with *title*, put a caps title on top.

    Returns the title label, or None. A ``QMessageBox`` keeps the grid Qt
    builds for it; :class:`SheetMessageBox` places its own title.
    """
    dialog.setProperty('foammeshRole', SHEET_ROLE)
    layout = dialog.layout()
    label = None
    if layout is not None and not isinstance(dialog, QMessageBox):
        layout.setContentsMargins(*SHEET_MARGINS)
        layout.setSpacing(SHEET_GAP)
        if title is not None and isinstance(layout, QBoxLayout):
            label = sectionTitle(title, dialog, SHEET_TITLE)
            layout.insertWidget(0, label)
    style = dialog.style()
    style.unpolish(dialog)
    style.polish(dialog)
    orderButtons(dialog)
    return label


def _letGo(items) -> None:
    """Forget the cells read from a grid that Qt takes apart by itself.

    DP-7775. Qt makes a message box's grid anew whenever a text, the icon or
    the style changes, and deletes the old cells without PySide hearing of
    it. PySide went on taking their addresses for them, so a widget made at
    one of those addresses reached Python as a ``QSpacerItem``: the house
    style refused it, and the program ended in an access violation.
    """
    for item in items:
        if item is not None and shiboken6.isValid(item):
            shiboken6.invalidate(item)


#: D1 (DP-2662). The narrowest a sheet message box is drawn.
SHEET_BOX_MINIMUM = 460
#: DP-9057. The widest a message box wraps its text.
SHEET_TEXT_WIDTH = 640


class SheetMessageBox(QMessageBox):
    """A ``QMessageBox`` in the sheet look, with its title restated in caps.

    Qt rebuilds a message box's grid whenever its texts change, so the caps
    title is put in the grid when the box is shown, after every text is set.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sheetTitle = None
        self.setText(self.text())
        # D1 (DP-2662). A box as wide as its sentence put "Show Details..." and OK
        # in the left half of a 218 px sheet; the sheet is never narrower than
        # this, so its buttons stand on the right.
        makeSheet(self)

    def setText(self, text: str) -> None:                  # noqa: N802
        """The sentence, its lengths in the project's unit (DP-7926)."""
        from foammesh.core import display_unit
        super().setText(display_unit.in_text(text))

    def setInformativeText(self, text: str) -> None:       # noqa: N802
        from foammesh.core import display_unit
        super().setInformativeText(display_unit.in_text(text))

    def sheetTitle(self) -> QLabel:
        if self._sheetTitle is None:
            self._sheetTitle = sectionTitle('', self, SHEET_TITLE)
        return self._sheetTitle

    def _messageGrid(self):
        """The grid Qt builds for the box, or None.

        DP-6988. ``fit_screen`` sees a box shown before the box does. One too
        large for the screen has its grid moved into a scroll area by then,
        and ``layout()`` is the column that holds the area.
        """
        layout = self.layout()
        if isinstance(layout, QGridLayout):
            return layout
        from foammesh.view.theming.fit_screen import BODY_NAME
        body = self.findChild(QWidget, BODY_NAME)
        inner = None if body is None else body.layout()
        return inner if isinstance(inner, QGridLayout) else None

    def placeSheetTitle(self) -> None:
        grid = self._messageGrid()
        title = self.sheetTitle()
        title.setText(self.windowTitle())
        title.setAccessibleName(self.windowTitle())
        title.setVisible(bool(self.windowTitle()))
        if grid is None or grid.indexOf(title) >= 0:
            return
        if grid is self.layout():
            grid.setContentsMargins(*SHEET_MARGINS)
        # Every cell moves one row down, and the title takes the top row.
        cells = []
        while grid.count():
            index = grid.count() - 1
            cells.append((grid.getItemPosition(index), grid.takeAt(index)))
        for (row, column, rows, columns), item in cells:
            grid.addItem(item, row + 1, column, rows, columns, item.alignment())
        _letGo(item for _place, item in cells)
        grid.addWidget(title, 0, 0, 1, max(1, grid.columnCount()))
        orderButtons(self)
        # D1 (DP-2662). The button row is not centred in the sheet: it hangs
        # from the right edge.
        for row in self.findChildren(QDialogButtonBox):
            grid.setAlignment(row, Qt.AlignmentFlag.AlignRight)
            for button in row.buttons():
                button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            inner = row.layout()
            if inner is not None and not getattr(row, '_sheetStretch', False):
                inner.insertStretch(0, 1)
                row._sheetStretch = True
        self._markPrimary()

    def _markPrimary(self) -> None:
        """The accept (or Yes) button is the primary one.

        DP-6593 / DP-6630. A box that names its own primary button (a
        destructive choice whose safe answer, Cancel, is the default) marks
        that one alone, so the blue button is never the one that discards.
        """
        held = getattr(self, '_primaryButton', None)
        for button in self.buttons():
            role = self.buttonRole(button)
            if held is not None:
                primary = button is held
            else:
                primary = role in (QMessageBox.ButtonRole.AcceptRole,
                                   QMessageBox.ButtonRole.YesRole)
            if primary:
                button.setProperty('foammeshRole', 'primary')
            elif held is not None and button.property('foammeshRole') == 'primary':
                button.setProperty('foammeshRole', None)
            else:
                continue
            button.style().unpolish(button)
            button.style().polish(button)

    # -- DP-6592 / DP-6593 / DP-6630: a box dressed in its own words -------- #
    def dress(self, *, labels=None, primary=None, details='', detailsLabels=None,
              informative='', mutedInformative=False) -> None:
        """Name the buttons for what they do, and keep the long part folded.

        *labels* maps a ``StandardButton`` to its words ("Restore",
        "Unlock and discard"); the button keeps its role and the answer it
        returns, so every caller and the local API read the same answer.
        *primary* is the ``StandardButton`` drawn as the primary one.
        *details* goes behind the details toggle, worded *detailsLabels*
        (``('Show steps', 'Hide steps')``). *informative* is set beneath the
        sentence; *mutedInformative* draws it (a temporary path) smaller and
        muted.
        """
        for standard, text in dict(labels or {}).items():
            button = self.button(standard)
            if button is not None:
                button.setText(text)
                button.setAccessibleName(text.rstrip('…'))
        if primary is not None:
            self._primaryButton = self.button(primary)
        if informative:
            self.setInformativeText(informative)
        if details:
            self.setDetailedText(details)
        self._detailsLabels = tuple(detailsLabels) if detailsLabels else None
        if self._detailsLabels:
            toggle = self.detailsToggle()
            self._detailsOpen = False
            if toggle is not None and not getattr(toggle, '_sheetRelabel', False):
                toggle.clicked.connect(self._flipDetails)
                toggle._sheetRelabel = True
            self._relabelDetails()
        if mutedInformative:
            from PySide6.QtWidgets import QLabel as _Label
            from foammesh.view.theming import metrics
            label = self.findChild(_Label, 'qt_msgbox_informativelabel')
            if label is not None:
                label.setProperty('foammeshTone', 'muted')
                font = label.font()
                font.setPixelSize(max(1, int(round(metrics.TYPE_SMALL))))
                label.setFont(font)
                label.setTextInteractionFlags(
                    Qt.TextInteractionFlag.TextSelectableByMouse)
                label.style().unpolish(label)
                label.style().polish(label)
        self._markPrimary()

    def detailsToggle(self):
        """Qt's own "Show Details..." button, or None."""
        for button in self.buttons():
            if (self.buttonRole(button) == QMessageBox.ButtonRole.ActionRole
                    and self.standardButton(button) == QMessageBox.StandardButton.NoButton
                    and button not in getattr(self, '_ownActionButtons', ())):
                return button
        return None

    def _flipDetails(self, *_args) -> None:
        # Qt's own handler (connected first) has shown or hidden the text
        # and put its "Show Details..." words back; ours follow it.
        self._detailsOpen = not getattr(self, '_detailsOpen', False)
        self._relabelDetails()

    def _relabelDetails(self, *_args) -> None:
        labels = getattr(self, '_detailsLabels', None)
        toggle = self.detailsToggle()
        if not labels or toggle is None:
            return
        text = labels[1] if getattr(self, '_detailsOpen', False) else labels[0]
        toggle.setText(text)
        toggle.setAccessibleName(text)

    def showEvent(self, event):
        self.placeSheetTitle()
        self._relabelDetails()
        super().showEvent(event)
        # QMessageBox fixes its own size in its showEvent, ignoring
        # setMinimumWidth, so a narrow sheet is widened after it.
        self._holdMinimumWidth()

    def setVisible(self, visible):
        # Before the show: the box is fitted to the screen as it is shown.
        if visible:
            self._wrapWithinWindow()
        super().setVisible(visible)

    def _wrapWithinWindow(self) -> bool:
        """DP-9057, DP-9228. A long sentence made the box as wide as the
        screen. The text wraps at a width that can be read, narrower still
        in a narrow window; a word that cannot be broken keeps its width."""
        limit = SHEET_TEXT_WIDTH
        owner = self.parent()
        if owner is not None:
            limit = max(SHEET_BOX_MINIMUM, owner.window().width()) - 120
            limit = min(limit, SHEET_TEXT_WIDTH)
        changed = False
        for label in self.findChildren(QLabel):
            if label.objectName() in ('qt_msgbox_label',
                                      'qt_msgbox_informativelabel'):
                changed = changed or not label.wordWrap()
                metrics = label.fontMetrics()
                word = max((metrics.horizontalAdvance(word)
                            for word in label.text().split()), default=0)
                label.setWordWrap(True)
                label.setMaximumWidth(max(limit, word))
        return changed

    def _closeIconGap(self) -> bool:
        """DP-6590. The text starts right after the icon and takes the width.

        Qt puts a spacer column between the icon and the text. With no
        stretch on any column, every widening (the 460 px minimum above, a
        longer button row) was shared out equally, so the spacer grew to
        about 190 px and the sentence was squeezed into the right-hand third
        of the box. The spacer is held at the sheet gap and the text column
        takes every extra pixel. Returns whether anything changed.
        """
        grid = self._messageGrid()
        if grid is None:
            return False
        changed = False
        textColumn = None
        items = [grid.itemAt(index) for index in range(grid.count())]
        for index, item in enumerate(items):
            row, column, _rows, columns = grid.getItemPosition(index)
            spacer = item.spacerItem()
            if spacer is not None and columns == 1:
                hint = spacer.sizeHint()
                if hint.width() != SHEET_GAP or not getattr(self, '_gapClosed', False):
                    spacer.changeSize(SHEET_GAP, 0, QSizePolicy.Policy.Fixed,
                                      QSizePolicy.Policy.Fixed)
                    changed = True
                continue
            widget = item.widget()
            if widget is not None and widget.objectName() in (
                    'qt_msgbox_label', 'qt_msgbox_informativelabel'):
                textColumn = column
                widget.setAlignment(Qt.AlignmentFlag.AlignLeft
                                    | Qt.AlignmentFlag.AlignTop)
        _letGo(items)
        if textColumn is not None:
            for column in range(grid.columnCount()):
                stretch = 1 if column == textColumn else 0
                if grid.columnStretch(column) != stretch:
                    grid.setColumnStretch(column, stretch)
                    changed = True
        if changed:
            self._gapClosed = True
            grid.invalidate()
        return changed

    def _holdFittedSize(self, grid) -> None:
        """DP-6988. The size of a box whose grid scrolls: the message's own,
        as far as the screen has room. Qt fixes the box to the smallest size
        the scroll area takes, which shows two lines of the message."""
        from foammesh.view.theming import fit_screen
        area = fit_screen.available_geometry(self)
        extra = fit_screen.frame_extra(self)
        margins = self.layout().contentsMargins()
        across = margins.left() + margins.right()
        bar = self.style().pixelMetric(self.style().PixelMetric.PM_ScrollBarExtent)
        width = min(max(SHEET_BOX_MINIMUM, grid.totalSizeHint().width() + across + bar),
                    area.width() - extra.width())
        inner = max(1, width - across - bar)
        height = (grid.totalHeightForWidth(inner) if grid.hasHeightForWidth()
                  else grid.totalSizeHint().height())
        height = min(height + margins.top() + margins.bottom(),
                     fit_screen.open_height(area) - extra.height())
        if (width, height) != (self.width(), self.height()):
            self.setFixedSize(width, height)

    def _holdMinimumWidth(self) -> None:
        gapChanged = self._closeIconGap()
        # Qt's own sizing, at the show, turns the wrapping off again.
        gapChanged = self._wrapWithinWindow() or gapChanged
        fitted = self._messageGrid()
        if fitted is not None and fitted is not self.layout():
            self._holdFittedSize(fitted)
            return
        width = max(self.width(), SHEET_BOX_MINIMUM)
        if width == self.width() and not gapChanged:
            return
        # The text column is wider now, so the sentence wraps onto fewer
        # lines: the height follows it rather than keeping the narrow one.
        grid = self.layout()
        height = self.height()
        if grid is not None:
            if grid.hasHeightForWidth():
                height = grid.totalHeightForWidth(width)
            else:
                height = grid.totalSizeHint().height()
        self.setFixedSize(width, max(height, grid.totalMinimumSize().height()
                                     if grid is not None else height))

    def event(self, event):
        result = super().event(event)
        # CHL (DP-2662). The widening above did not hold live: Qt's own
        # ``QMessageBox::event`` re-fixes the size to the sentence on the next
        # LayoutRequest (the stylesheet and the real face arrive after show),
        # back to ~200 px with the buttons in the left half. Win it back after
        # every layout pass.
        if event.type() == QEvent.Type.LayoutRequest and self.isVisible():
            self._holdMinimumWidth()
        return result


class _WindowCloseWatch(QObject):
    """Closes a notice when the window it was shown over closes (DP-7081).

    A notice is answered as soon as it is shown, so nothing holds the window
    open behind it any more. A window that closes (a refused close-event
    leaves it visible, so that is read after the event) or is destroyed
    takes its notices with it: one left over would sit on screen over the
    next window, which never showed it.

    DP-7856: with its notice closed the watch lets go of the window. It used
    to stay on it, and when Python freed a closed window later, the window's
    ``destroyed`` reached a watch already half taken away ("Slot
    '_WindowCloseWatch::' not found", raised in whatever ran just then).
    """

    def __init__(self, box: QMessageBox, window: QWidget):
        super().__init__(box)
        self._box = box
        self._window = window
        window.installEventFilter(self)
        window.destroyed.connect(self._closeBox)
        box.finished.connect(self._letGo)

    def _letGo(self, *_):
        window, self._window = self._window, None
        if window is None:
            return
        try:
            window.removeEventFilter(self)
            window.destroyed.disconnect(self._closeBox)
        except RuntimeError:                 # the window's C++ side is gone
            pass

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Close, QEvent.Type.Hide):
            QTimer.singleShot(0, self._closeIfGone)
        return False

    def _closeIfGone(self):
        if self._window is None:
            return
        try:
            gone = not self._window.isVisible() and not self._window.isMinimized()
        except RuntimeError:                 # the window's C++ side is gone
            gone = True
        if gone:
            self._closeBox()

    def _closeBox(self, *_):
        try:
            if self._box.isVisible():
                self._box.close()
        except RuntimeError:
            pass


def closeWithWindow(box: QMessageBox, parent) -> None:
    """Close *box* when the top-level window of *parent* closes."""
    if not isinstance(parent, QWidget):
        return
    window = parent.window()
    if window is None or window is box:
        return
    _WindowCloseWatch(box, window)


def closeNotices(window, titles=None) -> None:
    """Close the notices standing over *window* (DP-7604).

    A question is left alone: somebody waits for its answer. *titles*: only
    the notices of those names (DP-9007).
    """
    if not isinstance(window, QWidget):
        return
    try:
        boxes = window.findChildren(SheetMessageBox)
    except RuntimeError:        # a window Qt has already taken away
        return
    for box in boxes:
        if (box.isVisible()
                and box.windowModality() == Qt.WindowModality.NonModal
                and (titles is None or box.windowTitle() in titles)):
            box.close()


class AsyncMessageBox:
    _messageBoxes = set()  # To keep "AsyncQMessageBox" objects created at the same line with "await"

    def __init__(self):
        self._future = None
        self._mbox = None

    def critical(self, parent, title, text, buttons=QMessageBox.StandardButton.Ok,
                 defaultButton=QMessageBox.StandardButton.NoButton):
        return self._showMessageBox(parent, QMessageBox.Icon.Critical, title, text,
                                    buttons=buttons, defaultButton=defaultButton)

    def information(self, parent, title, text, buttons=QMessageBox.StandardButton.Ok,
                    defaultButton=QMessageBox.StandardButton.NoButton):
        return self._showMessageBox(parent, QMessageBox.Icon.Information, title, text,
                                    buttons=buttons, defaultButton=defaultButton)

    def question(self, parent, title, text, buttons=QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                 defaultButton=QMessageBox.StandardButton.NoButton):
        return self._showMessageBox(parent, QMessageBox.Icon.Question, title, text,
                                    buttons=buttons, defaultButton=defaultButton)

    def warning(self, parent, title, text, buttons=QMessageBox.StandardButton.Ok,
                defaultButton=QMessageBox.StandardButton.NoButton, *,
                informativeText='', detailedText=''):
        # DP-506. A failure names its log beneath the sentence and keeps the
        # long diagnostic behind Details, rather than in the sentence.
        return self._showMessageBox(parent, QMessageBox.Icon.Warning, title, text,
                                    buttons=buttons, defaultButton=defaultButton,
                                    informativeText=informativeText,
                                    detailedText=detailedText)

    async def confirm(self, parent, title, text, defaultButton=QMessageBox.StandardButton.NoButton):
        return await self.question(parent, title, text, defaultButton=defaultButton) == QMessageBox.StandardButton.Yes

    def answer(self, button) -> None:
        """Press *button* (a ``StandardButton``) of the box on screen."""
        self._mbox.button(button).click()

    def _showMessageBox(self, parent, icon, title, text, buttons, defaultButton,
                        informativeText='', detailedText=''):
        loop = asyncio.get_running_loop()
        self._future = loop.create_future()
        if _ofClosedCase(title, text):
            self._future.set_result(_notAsked(buttons))
            return self._future
        self._messageBoxes.add(self)

        self._mbox = SheetMessageBox(icon, title, text, buttons=buttons, parent=parent)
        # Plan 40 UXC7: only a decision takes the window; a notice (OK only,
        # not a question) does not.
        decision = icon == QMessageBox.Icon.Question or not isNotice(buttons)
        self._mbox.setWindowModality(Qt.WindowModality.ApplicationModal if decision
                                     else Qt.WindowModality.NonModal)
        self._mbox.finished.connect(self._finished)
        if informativeText:
            self._mbox.setInformativeText(informativeText)
        if detailedText:
            self._mbox.setDetailedText(detailedText)

        if defaultButton != QMessageBox.StandardButton.NoButton:
            self._mbox.setDefaultButton(defaultButton)

        self._mbox.show()

        if not decision:
            # DP-7081 / DP-7076. A notice is shown without taking the window,
            # so the caller must not wait for it either. The future used to
            # resolve only when the box closed, and every `await` on a notice
            # held its caller until someone pressed OK: Generate & Proceed
            # awaited "Process completed" (and, on a refused mesh, "Gmsh mesh
            # was not accepted"), so the press never finished, its button
            # stayed grey, Quality never opened and a Proceed or a navigate
            # over the local API waited without end. The box stays on screen
            # (kept alive in `_messageBoxes` until it closes); the caller
            # carries on at once with the only answer a notice has.
            self._future.set_result(QMessageBox.StandardButton.Ok)
            # A notice answered at once outlives its press, but never its
            # window: it closes with the window that showed it.
            closeWithWindow(self._mbox, parent)

        return self._future

    def _finished(self, result: int):
        if not self._future.done():
            self._future.set_result(result)

        self._messageBoxes.discard(self)


# --------------------------------------------------------------------------- #
# Plan 40 UXC7 -- the one message helper (F6b)
#
# Every message box of the application is made here.  A *notice* (information,
# warning, critical, with only an OK button) is shown without taking the window:
# it is not application-modal, it does not run a nested event loop, and the
# caller carries on.  A *decision* (a question, or any box offering more than OK)
# blocks, because the answer is read straight away.  Call sites use these
# functions through ``from widgets import async_message_box as messages`` and
# never construct or call ``QMessageBox`` themselves (the census gate in
# ``test_plan40_ux0_gui_first_class_gates_open.py`` fails on a direct call).
# Plan 50 IP19: a decision no longer blocks either. It still takes the window
# (application-modal), but it is shown with ``show()`` and answered through a
# callback (``ask``/``askQuestion``) or awaited (``askAsync``/``questionAsync``),
# so no nested event loop runs.
# --------------------------------------------------------------------------- #

_OK = QMessageBox.StandardButton.Ok
_NO_BUTTON = QMessageBox.StandardButton.NoButton
_noticeBoxes = set()    # a shown notice is kept alive until the user closes it


def _ofClosedCase(title, text) -> bool:
    """DP-8104. A box about a case closed meanwhile is logged, not shown."""
    from foammesh.view import closed_case
    return closed_case.silenced(title, text)


def _notAsked(buttons):
    """The answer that changes nothing, for a box that was not shown."""
    for button in (QMessageBox.StandardButton.Cancel,
                   QMessageBox.StandardButton.No,
                   QMessageBox.StandardButton.Close,
                   QMessageBox.StandardButton.Ok):
        if buttons & button:
            return button
    return QMessageBox.StandardButton.NoButton


def isNotice(buttons) -> bool:
    """True for a box that only says something: just an OK button."""
    return buttons == _OK


def box(*args, **kwargs) -> QMessageBox:
    """A ``QMessageBox`` for the few boxes that build their own buttons.

    Plan 44 MF26: it is a :class:`SheetMessageBox`, in the sheet look.
    """
    return SheetMessageBox(*args, **kwargs)


_KIND = {QMessageBox.Icon.Information: 'information', QMessageBox.Icon.Warning: 'warning',
         QMessageBox.Icon.Critical: 'critical', QMessageBox.Icon.Question: 'question'}
#: The class's own static calls, as Qt ships them.
_STATIC = {kind: getattr(QMessageBox, kind) for kind in _KIND.values()}


def _decisionBox(icon, parent, title, text, buttons, defaultButton):
    """The sheet box a decision is asked in: the same buttons as Qt's static,
    the given default (else the first accept button), application-modal
    (UXC7: a decision takes the window)."""
    mbox = SheetMessageBox(icon, title, text, _NO_BUTTON, parent)
    mbox.setWindowModality(Qt.WindowModality.ApplicationModal)
    wanted = QMessageBox.StandardButton(buttons).value
    default = QMessageBox.StandardButton(defaultButton)
    mask = QMessageBox.StandardButton.FirstButton.value
    while mask <= QMessageBox.StandardButton.LastButton.value:
        standard = wanted & mask
        mask <<= 1
        if not standard:
            continue
        standard = QMessageBox.StandardButton(standard)
        button = mbox.addButton(standard)
        if mbox.defaultButton() is not None:
            continue
        if ((default == _NO_BUTTON
             and mbox.buttonRole(button) == QMessageBox.ButtonRole.AcceptRole)
                or (default != _NO_BUTTON and standard == default)):
            mbox.setDefaultButton(button)
    return mbox


_decisionBoxes = set()   # an open decision is kept alive until it is answered


def ask(icon, parent, title, text, buttons, defaultButton=_NO_BUTTON, *, then,
        _given=None, dress=None):
    """A decision in the sheet look, asked without a nested event loop.

    Plan 50 IP19 (ST-1, DP-6360). What ``decide`` did with ``exec()``: the box
    is shown application-modal with ``show()`` and this returns at once;
    ``then(button)`` gets the ``StandardButton`` pressed (Cancel when the box
    closes without one). Plan 44 MF26: the box is a sheet.

    The class's static call stays the seam a decision is answered through:
    when ``QMessageBox.question`` (or a sibling) is not the one Qt ships --
    the unit tests answer the box that way -- it is asked instead and
    ``then`` is called at once.
    """
    if _ofClosedCase(title, text):
        then(_notAsked(buttons))
        return None
    kind = _KIND.get(icon)
    # This module's own functions are the seam the app's tests answer
    # decisions through (``monkeypatch.setattr(messages, 'question', ...)``).
    # *_given* is what the caller itself passed, so the stand-in sees the
    # same arguments the blocking call used to.
    mine = globals().get(kind) if kind else None
    if mine is not None and mine is not _SHIPPED.get(kind):
        then(mine(*(_given or (parent, title, text, buttons, defaultButton))))
        return None
    answer = getattr(QMessageBox, kind) if kind else None
    if kind and answer is not _STATIC[kind]:
        then(answer(parent, title, text, buttons, defaultButton))
        return None
    mbox = _decisionBox(icon, parent, title, text, buttons, defaultButton)
    if dress:
        # DP-6592/6593/6630: the buttons in their own words; the answer is
        # still the StandardButton, so the seam above and every caller read
        # the same thing.
        mbox.dress(**dress)
    return openBox(mbox, lambda clicked: then(
        QMessageBox.StandardButton.Cancel if clicked is None
        else mbox.standardButton(clicked)))


def openBox(mbox, then):
    """Show a box that built its own buttons; ``then(clickedButton or None)``.

    Application-modal unless the box says otherwise, with no nested loop.
    A test that answers the box through a patched ``exec`` is asked instead.
    """
    if _ofClosedCase(mbox.windowTitle(), mbox.text()):
        then(None)
        return mbox
    from widgets.async_dialog import _answeredByTest, answerOnce
    if _answeredByTest(mbox):
        mbox.exec()
        then(mbox.clickedButton())
        return mbox
    _decisionBoxes.add(mbox)
    if mbox.windowModality() == Qt.WindowModality.NonModal:
        mbox.setWindowModality(Qt.WindowModality.ApplicationModal)

    def finished(_result):
        _decisionBoxes.discard(mbox)
        then(mbox.clickedButton())

    answerOnce(mbox, finished)                         # DP-7710
    mbox.show()
    return mbox


def askAsync(icon, parent, title, text, buttons, defaultButton=_NO_BUTTON, *,
             dress=None):
    """``await`` form of :func:`ask`: the ``StandardButton`` pressed."""
    future = asyncio.get_running_loop().create_future()

    def answered(button):
        if not future.done():
            future.set_result(button)

    openLater(future, lambda: ask(icon, parent, title, text, buttons,
                                  defaultButton, then=answered, dress=dress))
    return future


def openBoxAsync(mbox):
    """``await`` form of :func:`openBox`: the clicked button, or None."""
    future = asyncio.get_running_loop().create_future()

    def answered(button):
        if not future.done():
            future.set_result(button)

    openLater(future, lambda: openBox(mbox, answered))
    return future


_YES_NO = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No


def askQuestion(parent, title, text, *choice, then, dress=None):
    """A question, answered through ``then(button)``; never a nested loop.

    *choice* is ``[buttons[, defaultButton]]``: Yes | No and no default
    button unless given.
    """
    buttons, defaultButton = (tuple(choice) + (_YES_NO, _NO_BUTTON)[len(choice):])[:2]
    return ask(QMessageBox.Icon.Question, parent, title, text, buttons, defaultButton,
               then=then, _given=(parent, title, text) + tuple(choice),
               dress=dress)


def questionAsync(parent, title, text, *choice, dress=None):
    """``await`` a question: the ``StandardButton`` pressed.

    *dress* is :meth:`SheetMessageBox.dress`'s keywords (button words, the
    primary button, folded details).
    """
    future = asyncio.get_running_loop().create_future()

    def answered(button):
        if not future.done():
            future.set_result(button)

    openLater(future, lambda: askQuestion(parent, title, text, *choice,
                                          then=answered, dress=dress))
    return future


def question(parent, title, text, buttons=_YES_NO, defaultButton=_NO_BUTTON):
    """The seam a test answers a question through; never called by the app.

    Plan 50 IP19. ``question`` used to block in a nested event loop and return
    the button. The app now asks with :func:`askQuestion` or
    :func:`questionAsync`; a test that replaces this function with one
    returning a button has every question answered by it, at once. The
    shipped function refuses, so a forgotten blocking call fails loudly
    instead of hanging a task (the gate in
    ``test_plan50_ip19_no_nested_event_loop_in_the_gui.py`` also forbids it).
    """
    raise TypeError('messages.question would block; use askQuestion(then=) '
                    'or await questionAsync()')


def showNotice(icon, parent, title, text, *, informativeText='', detailedText=''):
    """Show a notice without blocking: not modal, no nested event loop."""
    if _ofClosedCase(title, text):
        return _OK
    mbox = SheetMessageBox(icon, title, text, _OK, parent)
    mbox.setObjectName('noticeBox')
    mbox.setWindowModality(Qt.WindowModality.NonModal)
    mbox.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    if informativeText:
        mbox.setInformativeText(informativeText)
    if detailedText:
        mbox.setDetailedText(detailedText)
    _noticeBoxes.add(mbox)
    mbox.finished.connect(lambda *_: _noticeBoxes.discard(mbox))
    mbox.show()
    closeWithWindow(mbox, parent)
    return _OK


def _noticeOrAsk(icon, parent, title, text, buttons, defaultButton, then):
    if isNotice(buttons):
        result = showNotice(icon, parent, title, text)
        if then is not None:
            then(result)
        return result
    if then is None:
        # Plan 50 IP19: a box with a choice is answered through ``then``;
        # returning the answer here would need a nested event loop.
        raise TypeError('a box offering a choice needs then=; see async_message_box.ask')
    return ask(icon, parent, title, text, buttons, defaultButton, then=then)


def information(parent, title, text, buttons=_OK, defaultButton=_NO_BUTTON, *, then=None):
    return _noticeOrAsk(QMessageBox.Icon.Information, parent, title, text, buttons,
                        defaultButton, then)


def warning(parent, title, text, buttons=_OK, defaultButton=_NO_BUTTON, *, then=None):
    return _noticeOrAsk(QMessageBox.Icon.Warning, parent, title, text, buttons,
                        defaultButton, then)


def critical(parent, title, text, buttons=_OK, defaultButton=_NO_BUTTON, *, then=None):
    return _noticeOrAsk(QMessageBox.Icon.Critical, parent, title, text, buttons,
                        defaultButton, then)


#: This module's own functions as shipped; one a test replaced answers
#: :func:`ask` at once (Plan 50 IP19).
_SHIPPED = {'question': question, 'information': information,
            'warning': warning, 'critical': critical}


def reasonOf(error, what: str):
    """``(sentence, details)`` for a caught *error* (DP-1376).

    An ``OSError`` carries the operating system's own wording ("Access is
    denied" and a path); the box says *what* in a sentence and keeps that
    wording behind Details. Any other error the product raised itself, and its
    message is already a sentence for the reader.
    """
    if isinstance(error, OSError):
        said = getattr(error, 'message', None)
        # DP-8388: one that has its own sentence is not hidden.
        return (f'{what} {said}', '') if said else (what, str(error))
    return str(error), ''


def wordsOf(error) -> str:
    """DP-8388. A caught *error* as a sentence for a box that has nothing else
    to say: its own, or the system's reason with the name of the file, without
    the error number and the long paths of the hidden working folder."""
    said = getattr(error, 'message', None)
    if said:
        return str(said)
    if isinstance(error, OSError) and error.strerror:
        why = str(error.strerror).rstrip('.')
        name = os.path.basename(str(error.filename2 or error.filename or ''))
        return f'{name} could not be written: {why}.' if name else f'{why}.'
    return str(error)


def error(parent, what, *, why='', todo='', exception=None, title=None):
    """Say what happened, why, and what to do; ``str(exception)`` sits behind Details.

    The sentence is ``what``; ``why`` and ``todo`` follow it beneath, and the raw
    text of the exception is only ever offered in the Details expander.
    """
    informative = '\n'.join(part for part in (why, todo) if part)
    return showNotice(QMessageBox.Icon.Warning, parent, title or 'Something went wrong',
                      what, informativeText=informative,
                      detailedText='' if exception is None else str(exception))
