"""Plan 44 MF18 (VS5, K1-K3, B10, B14). The lock chip and the read-only look.

The mockup (``final-layout.html`` ``.frow`` / ``.lockt`` / ``.page-body.ro``)
puts the completion lock in the filter row: one 24 px chip beside the filter
box. Locked it is green and reads "Unlock to edit"; pressed, it turns red,
the filter box gives its place to one line saying what the unlock discards,
and a small ✕ keeps it locked. A second press on the red chip is the unlock.

The page used to say the same thing with a paragraph that wrapped to three or
four lines ("Locked: this step is finished, ...") above a full-size button,
and it made the page read-only with ``setEnabled(False)`` on the whole body,
which greyed every label and value until the page was hard to read. A locked
page now keeps its text at full contrast: each editor carries
``foammeshReadOnly`` (a dashed border in ``forms.qss.tmpl``) and
:class:`ReadOnlyGuard` refuses the input and the keyboard focus instead.
"""
from __future__ import annotations

from PySide6.QtCore import (QByteArray, QCoreApplication, QEvent, QObject,
                            QSize, Qt, QTimer, Signal)
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractItemView, QAbstractSlider, QAbstractSpinBox, QApplication,
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QRadioButton, QScrollBar, QSizePolicy, QStatusBar, QTabBar,
    QTextEdit, QToolTip, QWidget)

from foammesh.support.weak_slot import weak_slot
from foammesh.view.theming.metrics import GAP

#: The chip's height (mockup ``.lockt{height:24px}``).
CHIP_HEIGHT = 24

LOCKED = 'locked'
OPEN = 'open'
CONFIRM = 'confirm'

#: The style-sheet property each part of the chip is keyed on.
LOCK_PROPERTY = 'foammeshLock'
#: The property that gives a locked editor its dashed border.
READ_ONLY_PROPERTY = 'foammeshReadOnly'
#: DP-8007. The property that draws a button a locked page refuses as grey.
HELD_PROPERTY = 'foammeshHeld'
#: DP-8007. How long the reason stays in the status bar, in ms.
_REASON_SHOWN = 10000

_LOCK_CLOSED = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
    '<path fill="{c}" d="M4.5 7V5a3.5 3.5 0 0 1 7 0v2h.5A1.5 1.5 0 0 1 13.5 '
    '8.5v5A1.5 1.5 0 0 1 12 15H4a1.5 1.5 0 0 1-1.5-1.5v-5A1.5 1.5 0 0 1 4 7z'
    'm1.5 0h4V5a2 2 0 0 0-4 0z"/></svg>')
_LOCK_OPEN = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
    '<path fill="{c}" d="M10 7V5a2 2 0 0 0-4 0H4.5a3.5 3.5 0 0 1 7 0v2h.5A1.5 '
    '1.5 0 0 1 13.5 8.5v5A1.5 1.5 0 0 1 12 15H4a1.5 1.5 0 0 1-1.5-1.5v-5A1.5 '
    '1.5 0 0 1 4 7z"/></svg>')

#: (chip text token, icon) per state. The colours are the ``lock.*`` tokens.
_INK = {LOCKED: ('lock.ok.fg', '#bfe3cd', _LOCK_CLOSED),
        OPEN: ('lock.open.fg', '#c9ced6', _LOCK_OPEN),
        CONFIRM: ('accent.text', '#ffffff', _LOCK_OPEN)}


def _token(name: str, fallback: str) -> str:
    try:
        from foammesh.view.theming.elevation import token
        value = token(name, fallback) or fallback
    except Exception:                                        # noqa: BLE001
        value = fallback
    return str(value)[:7]


def svg_icon(template: str, colour: str, size: int = 12) -> QIcon:
    """*template* (an SVG with a ``{c}`` fill) drawn in *colour*."""
    from PySide6.QtSvg import QSvgRenderer

    screen = QApplication.primaryScreen() if QApplication.instance() else None
    ratio = screen.devicePixelRatio() if screen is not None else 1.0
    renderer = QSvgRenderer(QByteArray(template.format(c=colour).encode()))
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return QIcon(pixmap)


def repolish(widget: QWidget) -> None:
    """Make the style sheet read a property that just changed."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


class ElidedLabel(QLabel):
    """One line that ends in an ellipsis instead of wrapping or widening.

    Mockup ``.frow .ask{white-space:nowrap;text-overflow:ellipsis}``. The
    whole sentence is the tooltip; :meth:`fullText` returns it.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._full = ''
        self.setSizePolicy(QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Fixed)
        self.setWordWrap(False)

    def setFullText(self, text: str, tooltip: str = '') -> None:
        self._full = str(text or '')
        self.setToolTip(str(tooltip or self._full))
        self.setAccessibleName(str(tooltip or self._full))
        self._elide()

    def fullText(self) -> str:
        return self._full

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide()

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def _elide(self) -> None:
        width = max(0, self.width())
        shown = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, width) if width else ''
        if shown != self.text():
            QLabel.setText(self, shown)


class AskLabel(QLabel):
    """The unlock question, whole: one line when it fits, more when not.

    DP-9225, the user's decision of 2026-12-27: an exception to the mockup's
    one-line ``.frow .ask``.
    """

    #: The height the question needs at its width changed.
    heightChanged = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Fixed)
        self.setWordWrap(True)
        self.setFixedHeight(CHIP_HEIGHT)

    def setFullText(self, text: str, tooltip: str = '') -> None:
        self.setText(str(text or ''))
        self.setToolTip(str(tooltip or text or ''))
        self.setAccessibleName(str(tooltip or text or ''))
        self.fit()

    def fullText(self) -> str:
        return self.text()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.fit()

    def fit(self) -> None:
        width = self.width()
        one_line = self.fontMetrics().horizontalAdvance(self.text()) <= width
        height = CHIP_HEIGHT if one_line or width <= 0 else max(
            CHIP_HEIGHT, self.heightForWidth(width))
        if height != self.maximumHeight():
            self.setFixedHeight(height)
        self.heightChanged.emit(height)


class LockChip(QWidget):
    """The completion lock as one chip in the filter row.

    Three states, as in the mockup's ``renderPage``:

    * ``locked`` -- green "Unlock to edit". Pressing it asks (``confirm``).
    * ``confirm`` -- a red "Unlock" with the ask line before it and a ✕
      after it. Pressing the red chip emits :attr:`unlockConfirmed`; the ✕
      or Escape goes back to ``locked``.
    * ``open`` -- grey "Lock", for a host that can lock again
      (:attr:`lockRequested`).

    ``chip`` is the one push button the three states share, so the object
    name a test or the facade presses (``engineTaskUnlock`` on a task page)
    stays on it.
    """

    unlockConfirmed = Signal()
    lockRequested = Signal()
    #: True when the ask line is up (the host hides its filter box).
    confirmingChanged = Signal(bool)

    def __init__(self, parent=None, *, chip_name: str = 'lockChip',
                 ask_provider=None) -> None:
        super().__init__(parent)
        self._state = LOCKED
        #: ``() -> (short sentence, whole sentence)`` read when the chip asks.
        self._ask_provider = ask_provider
        self.setFixedHeight(CHIP_HEIGHT)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(GAP)
        self.ask = AskLabel(self)
        self.ask.setObjectName(chip_name + 'Ask')
        self.ask.setProperty(LOCK_PROPERTY, 'ask')
        self.ask.heightChanged.connect(self._fit_height)
        self.ask.setVisible(False)
        self.chip = QPushButton(self)
        self.chip.setObjectName(chip_name)
        self.chip.setFixedHeight(CHIP_HEIGHT)
        self.chip.setIconSize(QSize(12, 12))
        self.chip.setSizePolicy(QSizePolicy.Policy.Fixed,
                                QSizePolicy.Policy.Fixed)
        self.chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chip.clicked.connect(self._on_chip)
        self.cancel = QPushButton('✕', self)
        self.cancel.setObjectName(chip_name + 'Cancel')
        self.cancel.setProperty(LOCK_PROPERTY, 'cancel')
        self.cancel.setFixedHeight(CHIP_HEIGHT)
        self.cancel.setSizePolicy(QSizePolicy.Policy.Fixed,
                                  QSizePolicy.Policy.Fixed)
        self.cancel.setToolTip(self.tr('Keep it locked'))
        self.cancel.setAccessibleName(self.tr('Keep it locked'))
        self.cancel.setVisible(False)
        self.cancel.clicked.connect(self.cancelConfirm)
        row.addWidget(self.ask, 1)
        row.addWidget(self.chip, 0)
        row.addWidget(self.cancel, 0)
        self._descriptions = {LOCKED: '', OPEN: ''}
        #: What the chip was last drawn for: every state change of the
        #: outline sets every page's chip again, mostly to what it shows
        #: (DP-7663: styling and drawing it anew each time held the window).
        self._shown = None
        self._paint_state()

    # -- state ------------------------------------------------------------ #

    def state(self) -> str:
        return self._state

    def setState(self, state: str) -> None:
        if state not in (LOCKED, OPEN, CONFIRM):
            raise ValueError(f'unknown lock chip state: {state}')
        was_confirming = self._state == CONFIRM
        self._state = state
        self._paint_state()
        self._fit_height()
        if was_confirming != (state == CONFIRM):
            self.confirmingChanged.emit(state == CONFIRM)

    def isConfirming(self) -> bool:
        return self._state == CONFIRM

    def setDescription(self, state: str, text: str) -> None:
        """The tooltip and accessible description the chip carries in *state*."""
        self._descriptions[state] = str(text or '')
        if self._state == state:
            self._paint_state()

    def _fit_height(self, *_args) -> None:
        """As tall as the question while it is asked, else one chip."""
        height = (self.ask.maximumHeight() if self._state == CONFIRM
                  else CHIP_HEIGHT)
        if height != self.maximumHeight():
            self.setFixedHeight(height)

    def setAskProvider(self, provider) -> None:
        self._ask_provider = provider

    def askChip(self) -> None:
        """Turn red and say what the unlock would discard."""
        short, whole = self.tr('Deletes the mesh and the quality results'), ''
        if callable(self._ask_provider):
            try:
                answer = self._ask_provider()
            except Exception:                                # noqa: BLE001
                answer = None
            if answer:
                short, whole = answer
        short = str(short or '').rstrip('.?')
        self.ask.setFullText(short + '?', whole or short + '?')
        self.setState(CONFIRM)
        self.chip.setFocus(Qt.FocusReason.OtherFocusReason)

    def cancelConfirm(self) -> None:
        if self._state == CONFIRM:
            self.setState(LOCKED)
            self.chip.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_chip(self) -> None:
        if self._state == LOCKED:
            self.askChip()
        elif self._state == CONFIRM:
            self.setState(LOCKED)
            self.unlockConfirmed.emit()
        else:
            self.lockRequested.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self._state == CONFIRM:
            self.cancelConfirm()
            event.accept()
            return
        super().keyPressEvent(event)

    def event(self, event) -> bool:
        if event.type() in (QEvent.Type.StyleChange,
                            QEvent.Type.PaletteChange):
            self._paint_icon()
        return super().event(event)

    def _paint_state(self) -> None:
        state = self._state
        texts = {LOCKED: self.tr('Unlock to edit'), OPEN: self.tr('Lock'),
                 CONFIRM: self.tr('Unlock')}
        self.chip.setText(texts[state])
        self.chip.setProperty(LOCK_PROPERTY, state)
        tips = {
            LOCKED: self._descriptions.get(LOCKED) or self.tr(
                'Locked: finished, view only. Unlock to edit.'),
            OPEN: self._descriptions.get(OPEN) or self.tr(
                'Editing. Lock it again when you are done.'),
            CONFIRM: self.tr('Unlock now. Press ✕ or Escape to keep it '
                             'locked.'),
        }
        if self._shown == (state, tips[state]):
            return
        self._shown = (state, tips[state])
        self.chip.setToolTip(tips[state])
        self.chip.setAccessibleDescription(tips[state])
        self.ask.setVisible(state == CONFIRM)
        self.cancel.setVisible(state == CONFIRM)
        repolish(self.chip)
        self._paint_icon()

    def _paint_icon(self) -> None:
        name, fallback, template = _INK[self._state]
        self.chip.setIcon(svg_icon(template, _token(name, fallback)))


def unlock_deletes(preview: dict) -> tuple:
    """``(mesh, quality)``: what of the case's results an unlock deletes.

    DP-8027. A step can be locked before there is a mesh (it was confirmed),
    and its unlock then deletes nothing. A preview that does not say is read
    by the files it lists, and one that lists none as deleting both.
    """
    if 'deletes_mesh' in preview or 'deletes_quality' in preview:
        mesh = bool(preview.get('deletes_mesh'))
        return mesh, bool(preview.get('deletes_quality', mesh))
    listed = preview.get('artifacts')
    return ((True, True) if listed is None else
            (bool(listed), bool(listed)))


def unlock_deletes_text(preview: dict) -> str:
    """``the mesh and the quality results``, or what there is of the two."""
    tr = lambda text: QCoreApplication.translate('LockChip', text)  # noqa: E731
    mesh, quality = unlock_deletes(preview)
    if mesh:
        return (tr('the mesh and the quality results') if quality
                else tr('the mesh'))
    return tr('the quality results') if quality else ''


def unlock_deleted_text(mesh, quality, *, done: bool = False) -> str:
    """The sentence that names what goes, or with *done* what has gone.

    DP-8027. It names only what the case has; '' when nothing goes.
    """
    tr = lambda text: QCoreApplication.translate('LockChip', text)  # noqa: E731
    if mesh and quality:
        return (tr('The mesh and the quality results were deleted') if done
                else tr('The mesh and the quality results are deleted'))
    if mesh:
        return tr('The mesh was deleted') if done else tr(
            'The mesh is deleted')
    if quality:
        return tr('The quality results were deleted') if done else tr(
            'The quality results are deleted')
    return ''


def unlock_summary_lines(preview: dict, name: str, size_text) -> list:
    """The head of an unlock confirmation: what goes, what reopens, what stays.

    DP-6124. MEASURED live 2026-11-01 on the CHT tubes: a Geometry unlock
    said "every later step starts over, as for new geometry" and listed
    `foammesh/geometry` as deleted, while the page above it said later steps
    keep their values -- and after Yes the import, the split, the patch names
    and every later step's values were all still there. The unlock rebuilds
    the task states, which hold no value, and discards the prepared geometry;
    the preview marks the geometry folder "kept as it is". Both confirmations
    read these lines, so they say the same as the chip and the page.
    *size_text* turns a byte count into words.
    """
    tr = lambda text: QCoreApplication.translate('LockChip', text)  # noqa: E731
    titles = [str(t) for t in (preview.get('titles') or preview.get('scope')
                               or ()) if t]
    goes = unlock_deletes_text(preview)
    if preview.get('resets_values') and goes:
        lines = [tr('Unlocking "{0}" deletes {1}, and Preparation must be '
                    'run again. Every later step keeps its values but goes '
                    'back to not done:').format(name, goes)]
    elif preview.get('resets_values'):
        lines = [tr('Unlocking "{0}" means that Preparation must be run '
                    'again. Every later step keeps its values but goes back '
                    'to not done:').format(name)]
    elif preview.get('keeps_mesh'):                             # DP-7643
        lines = [(tr('Unlocking "{0}" deletes the quality results. The mesh '
                     'file stays for the later steps, which keep their values '
                     'but go back to not done:') if goes else
                  tr('Unlocking "{0}" opens it for editing. The mesh file '
                     'stays for the later steps, which keep their values but '
                     'go back to not done:')).format(name)]
    elif goes:
        lines = [tr('Unlocking "{0}" deletes {1}. Later steps keep their '
                    'values but go back to not done:').format(name, goes)]
    else:
        lines = [tr('Unlocking "{0}" opens it for editing. Later steps keep '
                    'their values but go back to not done:').format(name)]
    lines += [f'  • {title}' for title in titles]
    artifacts = [item for item in preview.get('artifacts') or ()
                 if isinstance(item, dict)]
    kept = [item for item in artifacts
            if str(item.get('becomes') or '').startswith('kept')]
    deleted = [item for item in artifacts if item not in kept]
    if deleted:
        lines.append('')
        lines.append(tr('Deleted from the case, and gone from the viewport:'))
        lines += [f'  • {item.get("path")} ({size_text(item.get("bytes"))})'
                  for item in deleted]
        lines.append(tr('Nothing is re-meshed until you run a step again.'))
    if kept:
        lines.append('')
        lines.append(tr('Kept as it is (copied too, for the restore):'))
        lines += [f'  • {item.get("path")} ({size_text(item.get("bytes"))})'
                  for item in kept]
    return lines


def unlock_step_titles(preview: dict) -> list:
    """The steps an unlock resets, each by the name of its tab, once.

    DP-7890. The preview names every task ("Resolution adequacy,
    Qualification summary"); a sentence names what the person can go to.
    """
    scope = [str(task) for task in preview.get('scope') or ()]
    titles = [str(title) for title in preview.get('titles') or scope if title]
    engine_id = str(preview.get('engine_id') or '')
    if not engine_id or len(scope) != len(titles):
        return titles
    from foammesh.view.main_window.meshing_method_branch import visible_titles

    return visible_titles(engine_id, scope, dict(zip(scope, titles)))


def unlock_ask_text(preview: dict, task_id: str = '') -> tuple:
    """``(short, whole)`` for the ask line, from ``mesh.workflow.unlock_preview``.

    The short line names what goes and the later steps that reopen (mockup
    ``.ask``: "Deletes the mesh" / "Reopens 6. Snap, 7. Layers"); the whole
    sentence is its tooltip.
    """
    preview = dict(preview or {})
    titles = unlock_step_titles(preview)
    name = titles[0] if titles else str(task_id or '')
    later = titles[1:]
    # DP-8027. The kept geometry folder is listed too, and is no mesh.
    meshed, checked = (unlock_deletes(preview) if preview.get('artifacts')
                       else (False, False))
    listed = ', '.join(later)
    tr = lambda text: QCoreApplication.translate('LockChip', text)  # noqa: E731
    if preview.get('resets_values'):
        # DP-6124: the task states restart, the values do not.
        short = (
            tr('Deletes the mesh; all later steps go back to not done')
            if meshed else
            tr('Deletes the quality results; all later steps go back to not '
               'done') if checked else
            tr('All later steps go back to not done'))
        whole = tr('Unlock "{0}"? Every later step keeps its values but goes '
                   'back to not done, and Preparation must be run '
                   'again.').format(name)
        if meshed or checked:
            whole += f' {unlock_deleted_text(meshed, checked)}.'
        return short, whole
    if checked and not meshed:                                  # DP-7643
        short = tr('Deletes the quality results; reopens {0}').format(
            listed) if later else tr('Deletes the quality results')
        whole = (tr('Unlock "{0}"? The quality results are deleted; the '
                    'mesh file stays.') if preview.get('keeps_mesh') else
                 tr('Unlock "{0}"? The quality results are deleted.')
                 ).format(name)
    elif meshed:
        short = tr('Deletes the mesh; reopens {0}').format(listed) if later \
            else tr('Deletes {0}').format(unlock_deletes_text(preview))
        whole = (tr('Unlock "{0}"?').format(name)
                 + f' {unlock_deleted_text(meshed, checked)}.')
    elif later:
        short = tr('Reopens {0}').format(listed)
        whole = tr('Unlock "{0}"?').format(name)
    elif preview:
        short = tr('Reopens this step')
        whole = tr('Unlock "{0}"?').format(name)
    else:
        short = tr('Deletes the mesh and the quality results')
        whole = tr('Unlock this step? The mesh and the quality results are '
                   'deleted; later steps keep their values but go back to '
                   'not done.')
        return short, whole
    if later:
        whole += ' ' + tr('{0} keep their values but must be confirmed '
                          'again.').format(listed)
    return short, whole


class FilterRow(QWidget):
    """The filter box and the lock chip on one row (mockup ``.frow``, gap 6).

    The row is on screen while either of the two is, so a page with no
    settings and no lock spends no line on it.
    """

    def __init__(self, filter_box: QWidget, chip: QWidget, parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(GAP)
        self._parts = (filter_box, chip)
        filter_box.setParent(self)
        chip.setParent(self)
        row.addWidget(filter_box, 1)
        row.addWidget(chip, 0)
        for part in self._parts:
            part.installEventFilter(self)
        self._follow()

    def eventFilter(self, watched, event) -> bool:
        if event.type() in (QEvent.Type.ShowToParent,
                            QEvent.Type.HideToParent, QEvent.Type.Show,
                            QEvent.Type.Hide):
            self._follow()
        return False

    def _follow(self) -> None:
        wanted = any(part.isVisibleTo(self) for part in self._parts)
        parent = self.parentWidget()
        shown = self.isVisibleTo(parent) if parent is not None else (
            not self.isHidden())
        if wanted != shown:
            self.setVisible(wanted)


# --------------------------------------------------------------------------- #
# the read-only look: input refused, focus refused, text at full contrast
# --------------------------------------------------------------------------- #

#: Widgets that hold a value and get the dashed border.
_EDITOR_TYPES = (QLineEdit, QAbstractSpinBox, QComboBox, QPlainTextEdit,
                 QTextEdit, QCheckBox, QRadioButton)

_INPUT_EVENTS = frozenset({
    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick, QEvent.Type.KeyPress,
    QEvent.Type.KeyRelease, QEvent.Type.ContextMenu, QEvent.Type.Drop,
    QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.InputMethod,
    QEvent.Type.TabletPress, QEvent.Type.TouchBegin})

_FOCUS_KEY = '_foammeshLockedFocusPolicy'


def _is_a(widget: QWidget, types) -> bool:
    """``isinstance`` that also reads the C++ type.

    DP-6639. A widget's ``ChildAdded`` is sent from inside its constructor,
    before PySide has bound its Python wrapper, so PySide makes a plain
    ``QWidget`` wrapper for it there and hands that same wrapper back in the
    later ``ChildPolished`` and to the event filter. ``isinstance`` on it says
    a ``QLineEdit`` added to a locked page is not an editor, and it never got
    the read-only look. The meta-object knows the real class.
    """
    if isinstance(widget, types):
        return True
    # DP-9453. By the name of the class: PySide can delete the C++ object
    # behind ``staticMetaObject`` while the window runs, and from then on no
    # page could show its lock.
    return any(widget.inherits(kind.__name__) for kind in types)


def is_editor(widget: QWidget) -> bool:
    """Whether *widget* holds a value the read-only look dashes."""
    if _is_a(widget, _EDITOR_TYPES):
        return True
    return widget.property('foammeshRole') == 'segmentGroup'


def is_held_button(widget: QWidget) -> bool:
    """DP-8007. Whether *widget* is a button that acts, not one that holds a
    value: a tick box, a round button and one segment of a group are editors."""
    return (_is_a(widget, (QAbstractButton,))
            and not _is_a(widget, (QCheckBox, QRadioButton))
            and widget.property('foammeshRole') != 'segment')


def _asks_for_a_change(widget: QWidget, position) -> bool:
    """DP-8007. Whether a press on *widget* at *position* wants to change
    something: a button, an editor, or a row that can be ticked or typed in.
    A press on a label, an empty part of the page or a read-out does not."""
    if is_editor(widget) or _is_a(widget, (QAbstractButton,)):
        return True
    view = widget.parentWidget()
    if not isinstance(view, QAbstractItemView) or view.viewport() is not widget:
        return False
    index = view.indexAt(position)
    if not index.isValid():
        return False
    flags = index.flags()
    return bool(flags & Qt.ItemFlag.ItemIsUserCheckable) or (
        bool(flags & Qt.ItemFlag.ItemIsEditable) and view.editTriggers()
        != QAbstractItemView.EditTrigger.NoEditTriggers)


def _changes_value_on_wheel(widget: QWidget, stop: QWidget) -> bool:
    node = widget
    while node is not None and node is not stop:
        if _is_a(node, (QAbstractSpinBox, QComboBox, QTabBar)):
            return True
        if _is_a(node, (QAbstractSlider,)) and not _is_a(
                node, (QScrollBar,)):
            return True
        node = node.parentWidget()
    return False


class ReadOnlyGuard(QObject):
    """Hold a widget tree read-only without disabling it.

    Mockup ``.page-body.ro``: ``pointer-events:none`` and dashed editors whose
    text stays readable. ``setEnabled(False)`` would grey every label and
    value (B10, DP-148), so the tree stays enabled and this filter refuses
    what would change it: presses, keys, drops, a context menu, and a wheel
    over a spin box or a combo (that wheel scrolls the page instead). Keyboard
    focus never lands inside: every widget's focus policy is ``NoFocus``
    while locked, and focus given to one some other way (a programmatic
    ``setFocus``) is handed to ``focus_target``.

    Widgets added to the tree while it is locked are taken in as they arrive.
    ``exempt(widget)`` names the ones that stay live (a disclosure header, the
    Details link): they only show or hide what is already there.

    DP-8007. A refused press used to be swallowed without a word, on buttons
    that looked ready. A held button is drawn grey (``foammeshHeld``), and
    ``reason()`` is shown where the mouse is, and in the status bar, when a
    button or an editor is pressed, and when the mouse rests on a button.
    """

    def __init__(self, root: QWidget, *, exempt=None, focus_target=None,
                 wheel_target=None, reason=None) -> None:
        super().__init__(root)
        self._root = root
        self._exempt = exempt or (lambda _widget: False)
        self._focus_target = focus_target or (lambda: None)
        self._wheel_target = wheel_target or (lambda: None)
        self._reason = reason or (lambda: '')
        self._locked = False
        self._held: list = []
        self._rescan_queued = False

    def isLocked(self) -> bool:
        return self._locked

    def setLocked(self, locked: bool) -> None:
        locked = bool(locked)
        if locked == self._locked:
            if locked:
                self._take_in(self._root)
            return
        self._locked = locked
        if locked:
            self._take_in(self._root)
        else:
            self._release()

    def heldWidgets(self) -> list:
        return [widget for widget in self._held if _alive(widget)]

    # -- taking widgets in and letting them go ---------------------------- #

    def _exempt_tree(self, widget: QWidget, answered: dict) -> bool:
        """Whether *widget* or anything around it stays live.

        DP-7663. *answered* holds the answers of this walk. Every widget of a
        page used to ask again for each widget around it, up to the page: a
        locked page of some 1,000 widgets asked several thousand times and
        held the window for up to 0.5 s.
        """
        if widget is None or widget is self._root:
            return False
        if widget not in answered:
            answered[widget] = (self._exempt(widget) or self._exempt_tree(
                widget.parentWidget(), answered))
        return answered[widget]

    def _take_in(self, top: QWidget) -> None:
        widgets = [top] + top.findChildren(QWidget)
        answered: dict = {}
        for widget in widgets:
            if widget.property(_FOCUS_KEY) is not None:
                continue
            if self._exempt_tree(widget, answered):
                continue
            widget.setProperty(_FOCUS_KEY, int(widget.focusPolicy().value))
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            widget.installEventFilter(self)
            if widget.hasFocus():
                self._hand_focus_on()
            if is_editor(widget):
                widget.setProperty(READ_ONLY_PROPERTY, True)
                repolish(widget)
            elif is_held_button(widget):
                widget.setProperty(HELD_PROPERTY, True)
                repolish(widget)
            self._held.append(widget)

    def _release(self) -> None:
        held, self._held = self._held, []
        for widget in held:
            if not _alive(widget):
                continue
            widget.removeEventFilter(self)
            policy = widget.property(_FOCUS_KEY)
            widget.setProperty(_FOCUS_KEY, None)
            if policy is not None:
                widget.setFocusPolicy(Qt.FocusPolicy(int(policy)))
            for look in (READ_ONLY_PROPERTY, HELD_PROPERTY):
                if widget.property(look):
                    widget.setProperty(look, None)
                    repolish(widget)

    def _late(self) -> None:
        self._rescan_queued = False
        if self._locked and _alive(self._root):
            self._take_in(self._root)

    def _hand_focus_on(self) -> None:
        target = self._focus_target()
        if target is not None and target.isVisible():
            target.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            focused = QApplication.focusWidget()
            if focused is not None:
                focused.clearFocus()

    # -- the reason (DP-8007) --------------------------------------------- #

    def reason(self) -> str:
        try:
            return str(self._reason() or '')
        except Exception:                                    # noqa: BLE001
            return ''

    def sayReason(self, widget: QWidget) -> bool:
        """Say it at *widget*, for a refusal no press on it asked for."""
        return self._say(widget, widget.mapToGlobal(widget.rect().center()),
                         pressed=True)

    def _say(self, widget: QWidget, position, *, pressed: bool) -> bool:
        from foammesh.view.widgets.info_hint import tooltip_html

        reason = self.reason()
        if not reason:
            return False
        QToolTip.showText(position, tooltip_html(reason), widget)
        if pressed:
            # The tip goes when the mouse leaves the button; this stays.
            bar = widget.window().findChild(QStatusBar)
            if bar is not None:
                bar.showMessage(reason, _REASON_SHOWN)
        return True

    def _explain(self, widget: QWidget, event) -> bool:
        """Say the reason for *event*; True when the event is then done."""
        kind = event.type()
        if kind == QEvent.Type.ToolTip:
            # A button that is off for a reason of its own says that one.
            return (is_held_button(widget)
                    and (widget.isEnabled() or not widget.toolTip())
                    and self._say(widget, event.globalPos(), pressed=False))
        # On the release: Qt takes a tip away on the press and the release.
        if (kind == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton):
            position = event.position().toPoint()
            if widget.rect().contains(position):
                # DP-8989. What it sets can be read all the same.
                pane = widget.window().findChild(QFrame, 'helpPane')
                if pane is not None:
                    pane.explain(widget, position)
                if _asks_for_a_change(widget, position):
                    self._say(widget, event.globalPosition().toPoint(),
                              pressed=True)
        return False

    # -- the filter ------------------------------------------------------- #

    def eventFilter(self, watched, event) -> bool:
        if not self._locked:
            return False
        kind = event.type()
        if kind == QEvent.Type.ChildPolished:
            child = event.child()
            if isinstance(child, QWidget):
                self._take_in(child)
            return False
        if kind == QEvent.Type.ChildAdded:
            # A child announces itself from inside its constructor, before
            # its own type is complete: take it in once the constructor has
            # returned. DP-6639: ``event.child()`` is not read here. Read
            # this early it makes PySide bind a second, plain ``QWidget``
            # wrapper to the half-built child; that wrapper was then held
            # in place of the real one (no read-only look on a late editor)
            # and deleting the page left it pointing at freed memory (an
            # access violation). The tree is walked again instead.
            if not self._rescan_queued:
                self._rescan_queued = True
                QTimer.singleShot(0, self, weak_slot(self._late))
            return False
        if kind == QEvent.Type.FocusIn:
            self._hand_focus_on()
            return True
        if kind == QEvent.Type.Wheel:
            if _changes_value_on_wheel(watched, self._root):
                target = self._wheel_target()
                if target is not None:
                    QApplication.sendEvent(target, event)
                return True
            return False
        if kind == QEvent.Type.ToolTip:
            return self._explain(watched, event)
        if kind in _INPUT_EVENTS:
            self._explain(watched, event)
            return True
        return False


def _alive(widget) -> bool:
    try:
        widget.objectName()
    except RuntimeError:
        return False
    return True


__all__ = ['CHIP_HEIGHT', 'CONFIRM', 'ElidedLabel', 'FilterRow',
           'HELD_PROPERTY', 'LOCKED',
           'LockChip', 'OPEN', 'READ_ONLY_PROPERTY', 'ReadOnlyGuard',
           'is_editor', 'repolish', 'svg_icon', 'unlock_ask_text']
