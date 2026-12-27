#!/usr/bin/env python
# -*- coding: utf-8 -*-
import os
import threading
from pathlib import Path

import weakref

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QGuiApplication, QPainter, QValidator
from PySide6.QtWidgets import (QFileDialog, QLabel, QLineEdit, QSizePolicy,
                               QStyle, QStyleOptionFrame, QWidget)

from foammesh.support import shares

from .fit_to_text import keep_paths_narrow
from .new_project_widget_ui import Ui_NewProjectWidget


#: DP-6622. The characters Windows refuses in a folder or file name, plus the
#: control characters. The name box refuses them as they are typed and says so.
FORBIDDEN_NAME_CHARACTERS = '\\/:*?"<>|'


def elide_path(text: str, metrics: QFontMetrics, width: int) -> str:
    """``text`` shortened in the middle to fit ``width`` pixels (DP-6595/6622).

    A path keeps its drive (or root) and its last folder -- the two ends a
    reader recognises -- and as many folders beside them as fit, with ``…``
    for the folders left out: ``C:\\Meshes\\…\\ops-cov-gmsh``. Text that
    fits is returned unchanged, and a name too long for even ``drive…last``
    falls back to Qt's own middle elision.
    """
    text = str(text or '')
    if width <= 0 or metrics.horizontalAdvance(text) <= width:
        return text
    sep = '\\' if '\\' in text else '/'
    parts = text.split(sep)

    def build(head, tail):
        return sep.join(parts[:head] + ['…'] + parts[-tail:])

    def fits(candidate):
        return metrics.horizontalAdvance(candidate) <= width

    if len(parts) >= 3 and fits(build(1, 1)):
        head, tail = 1, 1
        # At least one folder stays left out, or there is nothing to elide.
        while head + tail + 1 <= len(parts) - 1:
            # The tail grows first: the folders next to the case say more
            # than the folders next to the drive.
            if fits(build(head, tail + 1)):
                tail += 1
            elif fits(build(head + 1, tail)):
                head += 1
            else:
                break
        return build(head, tail)
    return metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, width)


class _ElidedPathEdit(QLineEdit):
    """A path box that shows ``drive\\…\\folder`` while it is not being edited.

    DP-6622. The location box showed the tail of the path from a character
    somewhere in the middle (``4b0aa7-…``), with nothing to say it was cut.
    The text itself is never changed -- ``text()`` is the whole path, which
    is what the export, the save and the local API read -- only the drawing
    of a box that does not have the focus. With the focus, it is an ordinary
    line edit again.
    """

    def _elided(self):
        if self.hasFocus():
            return None
        option = QStyleOptionFrame()
        self.initStyleOption(option)
        rect = self.style().subElementRect(
            QStyle.SubElement.SE_LineEditContents, option, self)
        margins = self.textMargins()
        width = rect.width() - margins.left() - margins.right() - 4
        text = self.text()
        shown = elide_path(text, self.fontMetrics(), width)
        return None if shown == text else (shown, rect)

    def shownText(self):  # noqa: N802
        """What the box draws now: the elided path, or the text itself."""
        elided = self._elided()
        return elided[0] if elided else self.displayText()

    def paintEvent(self, event):
        elided = self._elided()
        if elided is None:
            super().paintEvent(event)
            return
        shown, rect = elided
        with QPainter(self) as painter:
            option = QStyleOptionFrame()
            self.initStyleOption(option)
            self.style().drawPrimitive(
                QStyle.PrimitiveElement.PE_PanelLineEdit, option, painter, self)
            margins = self.textMargins()
            rect = rect.adjusted(margins.left() + 2, margins.top(),
                                 -margins.right() - 2, -margins.bottom())
            painter.setPen(self.palette().color(
                self.palette().ColorGroup.Normal if self.isEnabled()
                else self.palette().ColorGroup.Disabled,
                self.palette().ColorRole.Text))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignLeft
                                       | Qt.AlignmentFlag.AlignVCenter), shown)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()


class _FolderNameValidator(QValidator):
    """Refuses the characters Windows forbids in a folder name (DP-6622).

    The old regular expression refused them too, silently: a key that did
    nothing. This one also tells the widget which character it refused, so
    the form can say why.
    """

    def __init__(self, parent, refused):
        super().__init__(parent)
        self._refused = refused

    def validate(self, text, pos):
        bad = [c for c in text
               if c in FORBIDDEN_NAME_CHARACTERS or ord(c) < 32]
        if text[:1].isspace():
            bad.append(text[0])
        if bad:
            self._refused(bad[0])
            return QValidator.State.Invalid, text, pos
        return QValidator.State.Acceptable, text, pos


class _ActivationWatch(QObject):
    """Asks a NewProjectWidget to look at the disk again (R42) when its
    window comes to the front.

    DP-1447. Told by the application's `focusWindowChanged` signal, not by
    an event filter on the window: a Python filter on a window was called
    while the window was being torn down, with an event Qt had already freed
    (rc 139 at the end of the Gmsh walks, the DP-1430/DP-1438 family).
    """

    def __init__(self, window, widget):
        super().__init__(window)
        self._widget = weakref.ref(widget)
        app = QGuiApplication.instance()
        if app is not None:
            app.focusWindowChanged.connect(self._focusWindowChanged)

    def _focusWindowChanged(self, focused):
        widget = self._widget()
        if widget is None or focused is None:
            return
        try:
            if focused is widget.window().windowHandle():
                # Plan 45 W3. Not `revalidate()`: that asks the disk on the
                # GUI thread, and a location on a share or in a stopped WSL
                # distro held the window for seconds on a focus change.
                widget.revalidateLater()
        except RuntimeError:
            pass


def _isTaken(path, emptyIsFree):
    """Whether *path* is on disk; with *emptyIsFree* an empty folder is not
    counted (DP-8755). May block, as `_diskFacts` may."""
    path = Path(path)
    if not path.exists():
        return False
    return not (emptyIsFree and path.is_dir() and not any(path.iterdir()))


def _canBeMade(folder) -> bool:
    """Whether *folder* is not there and can be: it is a full path, and the
    nearest part of it that exists is a folder."""
    if not folder.is_absolute() or folder.exists():
        return False
    return next((part.is_dir() for part in folder.parents if part.exists()),
                False)


def _diskFacts(location, written, creatable=None, emptyIsFree=False):
    """What the disk says about a destination, as `_applyValidation` reads it.

    Plan 45 W3. May block -- a share that does not answer, a WSL distro that
    has to start -- so a focus change runs it on a worker thread. The checks
    are made in the order the messages need them and no further: nothing past
    "the location is not a folder" is asked.
    """
    def ask(check):
        try:
            return bool(check())
        except (OSError, ValueError):
            return False

    isFolder = ask(Path(location).is_dir)
    if (not isFolder and creatable is not None
            and Path(location) == Path(creatable)
            and ask(lambda: _canBeMade(Path(location)))):
        # DP-7069. The folder the host offers and makes when it writes
        # (Export's <project>/FoamMesh/exports/<model>-vN) is not there
        # until the first export; it is a place to write, not a refusal.
        return {'locationIsFolder': True, 'exists': False,
                'isFile': False, 'isFolder': False}
    exists = isFolder and ask(lambda: _isTaken(written, emptyIsFree))
    return {
        'locationIsFolder': isFolder,
        'exists': exists,
        'isFile': exists and ask(written.is_file),
        'isFolder': exists and ask(written.is_dir),
    }


def _projectFacts(location, model):
    """What a project folder on a share holds (DP-7472): the project it
    stands for, its next version file relative to it, and the disk's answer
    about that file. Asked on a worker thread."""
    from foammesh.core.case import project as projects
    root = projects.project_root(location)
    version = projects.next_version(
        root, model or projects.model_name(root.name))
    return {'root': str(root), 'version': str(version.relative_to(root)),
            'disk': _diskFacts(str(root), version)}


def _freeName(location, name, suffix='', emptyIsFree=False):
    """*name*, or *name* numbered, whichever is not on disk yet (DP-562).

    An offered name that is already there is offered only to be refused in
    red beneath it -- which is what the Export page did right after its own
    export wrote the folder it had offered. May block, as `_diskFacts` may.
    DP-7933: a name typed with its suffix is asked for as it stands, and the
    number goes before the suffix.
    """
    if suffix and name.endswith(suffix) and name != suffix:
        return _freeName(location, name[:-len(suffix)], suffix,
                         emptyIsFree) + suffix
    candidate, number = name, 1
    try:
        while _isTaken(Path(location) / f'{candidate}{suffix}', emptyIsFree):
            number += 1
            candidate = f'{name}_{number}'
    except (OSError, ValueError):
        return name
    return candidate


def _shareFacts(wanted):
    """What a share says about *wanted*, a `_shareWanted` value. Asked on a
    worker thread (DP-7472, DP-7477)."""
    if wanted[0] == 'project':
        return _projectFacts(*wanted[1:])
    _kind, location, written, creatable, offered, suffix, empty = wanted
    return {'disk': _diskFacts(location, Path(written), creatable, empty),
            'free': (_freeName(location, offered, suffix, empty)
                     if offered else '')}


#: DP-7472. A share is asked this long after the last key typed in the box.
SHARE_DELAY_MS = 250


class _DiskCheckRelay(QObject):
    """Carries a worker thread's disk answer back to the GUI thread (W3).

    One for the application and never destroyed: a worker stuck on a slow
    path may answer long after the widget that asked is gone, so the answer
    goes to an object that is certainly alive and is matched to its widget
    there, through a weak reference.
    """
    answered = Signal(object)

    def __init__(self):
        super().__init__()
        self.answered.connect(self._deliver)

    def _deliver(self, answer):
        ref, token, inputs, facts = answer
        widget = ref()
        if widget is None:
            return
        try:
            from shiboken6 import isValid
            if isValid(widget):
                if token is None:
                    widget._shareAnswered(inputs, facts)
                else:
                    widget._diskCheckAnswered(token, inputs, facts)
        except RuntimeError:
            pass


#: The one relay, made on first use -- which is on the GUI thread.
_relays = []


def _diskCheckRelay():
    if not _relays:
        _relays.append(_DiskCheckRelay())
    return _relays[0]


class NewProjectWidget(QWidget):
    pathChanged = Signal(Path)

    #: `setupUi` resizes this widget before it has built the labels, and Qt
    #: delivers that resize synchronously, so `resizeEvent` can run before
    #: `__init__` has set anything up. Empty here means "nothing to draw yet".
    _destinationText = ''
    #: See `setDestinationShown`. A class attribute for the same reason.
    _destinationShown = True
    #: Plan 53. The model whose next version the sheet saves, or '' for
    #: the ordinary name box (see `setProjectVersion`).
    _versionModel = ''
    _projectMode = False

    def __init__(self, parent, path: Path = None, suffix=None, name: str = ''):
        super().__init__(parent)

        self._ui = Ui_NewProjectWidget()
        self._ui.setupUi(self)
        self._replaceLocationBox()

        self._suffix = ''
        #: DP-6622. `hideValidationMessage()` and a fixed path keep the
        #: refusal off the form for good; otherwise it shows when it has
        #: something to say and takes no row when it has not.
        self._validationSuppressed = False
        #: DP-8202. What the host has just written, until another is named.
        self._writtenHere = ''

        self._validatedPath = None

        # Plan 45 W3. The disk check a focus change asked for off the GUI
        # thread: its number, whether one is out, whether another was asked
        # for meanwhile, and whether one was skipped while hidden.
        self._diskCheckToken = 0
        self._diskCheckPending = False
        self._diskCheckAgain = False
        self._diskCheckedWhileHidden = False

        #: DP-7477. The name `offerName` put in the box; the person's own
        #: name is refused when it is taken, an offered one is numbered.
        self._offeredName = ''
        self._offeringName = False

        # DP-7472. A folder on a share is only ever asked about on a
        # worker thread: what was last asked for, and the answer.
        self._shareAsked = None
        self._shareFacts = None
        self._shareTimer = QTimer(self)
        self._shareTimer.setSingleShot(True)
        self._shareTimer.setInterval(SHARE_DELAY_MS)
        self._shareTimer.timeout.connect(self._askShareNow)

        self._dialog = None

        # R125. Whether the destination is a folder to create or a single
        # file to write, and the extension that file carries. The widget
        # cannot know; whoever put it in a dialog does. See setDestination().
        self._destinationIsFile = False
        self._destinationSuffix = ''
        self._destinationText = ''

        # G7. These labels carry whatever the user is typing plus the whole
        # destination path, and an un-wrapped QLabel asks its layout for the
        # width of its text. So the Export dialog grew a little with every
        # keystroke in Project Name and the OK/Cancel buttons walked sideways
        # under the cursor. An ignored width hint means the labels take the
        # width they are given instead of demanding their own.
        for label in (self._ui.locationDescription,
                      self._ui.validationMessage):
            label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                QSizePolicy.Policy.Minimum)
        self._ui.validationMessage.setWordWrap(True)
        keep_paths_narrow(self._ui.validationMessage)         # DP-9452
        self._ui.validationMessage.setVisible(False)
        # R43/R105/R125. The destination used to be told in two labels sitting
        # side by side in one row: "Will be created in <location>/" wrapped to
        # four lines inside the group box, and the folder-name label beside it
        # was drawn outside the box entirely, over the dialog background. Both
        # halves now go into one label, on one line, elided in the middle so
        # the tail of the path -- the part being checked -- stays readable and
        # the dialog does not grow a line every time the path gets longer.
        #
        # DP-6599/DP-6622 (dialog review 2026-12-04). The elision measured a
        # label that had not been laid out yet and cut the sentence down to
        # `Will be…d\home\`, which says nothing. The line now carries the
        # whole resulting path and wraps; its width is still the width it is
        # given (the Ignored policy above), so typing does not widen the
        # dialog -- it can only add a line.
        self._ui.locationDescription.setWordWrap(True)

        # W-O1. The two row labels were built by Designer without a buddy, so
        # nothing told Qt -- or a screen reader, or a census of the settings
        # column -- which control each one names. They are names, and now say
        # so.
        self._ui.label.setBuddy(self._ui.projectName)
        self._ui.label_2.setBuddy(self._ui.projectLocation)

        #: W-O1. Whether the derived destination sentence is drawn on the
        #: form. It is a readout of the two fields above it rather than a
        #: setting, so the export *step* -- which lives in the settings
        #: column, where Plan 33 section 1 allows settings and nothing else --
        #: turns it off and reads the same sentence off the location field's
        #: tooltip and off the step's Details route. The dialogs keep it:
        #: a dialog is not the settings column.
        self._destinationShown = True

        #: DP-680. Whether a destination that is already on disk is accepted,
        #: to be replaced. Off unless a host with an overwrite control turns
        #: it on; the host confirms and the export checks what it replaces.
        self._overwriteAllowed = False
        self._creatableLocation = None
        self._emptyFolderFree = False

        # DP-202. R43 folded the folder name into the line above, and
        # left the label it came out of on the form, hidden. Every
        # keystroke in Project Name then wrote the folder name twice:
        # once into the line the reader reads and once into a label
        # nobody could see. The hidden half is gone from the form.

        # DP-6407 refused these characters silently; DP-6622 says why.
        self._nameNote = QLabel(self)
        self._nameNote.setObjectName('nameNote')
        self._nameNote.setProperty('foammeshTone', 'muted')
        self._nameNote.setWordWrap(True)
        self._nameNote.setSizePolicy(QSizePolicy.Policy.Ignored,
                                     QSizePolicy.Policy.Minimum)
        self._nameNote.setVisible(False)
        self._ui.verticalLayout.insertWidget(
            self._ui.verticalLayout.indexOf(self._ui.validationMessage),
            self._nameNote)
        self._ui.projectName.setValidator(
            _FolderNameValidator(self._ui.projectName, self._nameRefused))

        # R17. The field that names the folder the case lands in was too
        # narrow to show it: the form gave it whatever was left after the
        # `Project Location` label and the `Browse...` button, which on the
        # Save case dialog was a few characters. A real case path is what has
        # to fit, so the field asks for a width measured in the font it draws
        # with rather than accepting the remainder.
        self._ui.projectLocation.setMinimumWidth(
            QFontMetrics(self._ui.projectLocation.font()).averageCharWidth()
            * 48)

        if path and shares.on_share(path):
            location = shares.full_path(path)
        else:
            location = str(path.resolve() if path and path.exists()
                           else Path.home())
        self._ui.projectLocation.setText(location)
        self._showLocationTail()
        if name:
            self._ui.projectName.setText(name)
        self._updateProjectPath()

        self._connectSignalsSlots()

        # R42. The folder a user types into Project Location is usually made
        # in a file manager, i.e. while this window is in the background, so
        # the moment to look at the disk again is when it comes back to the
        # front.
        window = self.window()
        if window is not None:
            # DP-1447. Not `self`: the window outlives this widget, and an
            # event it received while this widget was being destroyed was
            # handed to a Python override whose C++ object was half gone
            # (rc 139 at the end of a Gmsh walk).  A helper that belongs to
            # the window, and looks this widget up when the event comes,
            # cannot be called into a dead one.
            watch = _ActivationWatch(window, self)
            self.destroyed.connect(watch.deleteLater)

        if suffix is None:
            self._ui.formLayout.removeRow(self._ui.suffixField)
        else:
            self._ui.suffix.addItem(suffix, suffix)
            self._ui.suffix.addItem(self.tr('<no suffix>'), '')

    def formLayout(self):
        """The form the location and name rows sit in, for a host that
        aligns its label column with the forms around it (DP-154)."""
        return self._ui.formLayout

    #: Plan 54 R1. The Target and Mesher rows, or None (see `addRouteRows`).
    _routeRows = None

    def addRouteRows(self, route=None, **options):
        """Plan 54 R1. Put the Target and Mesher rows above the location.

        For a sheet that makes a case (create mode). *route* is the pair
        shown first; *options* are those of ``ProjectRouteRows`` (``probe``,
        ``meshers``, ``meshersReason``, ``fixed``, ``fixedReason``). Returns
        the rows; a second call returns the ones already there.
        """
        if self._routeRows is None:
            from .new_project_route import ProjectRouteRows
            self._routeRows = ProjectRouteRows(
                self._ui.formLayout, 0, route, **options)
        return self._routeRows

    def routeRows(self):
        """The Target and Mesher rows, or None on a sheet without them."""
        return self._routeRows

    def showEvent(self, event):
        super().showEvent(event)
        if self._routeRows is not None and not self._routeRows._probeStarted:
            # The status lines are asked for when the sheet is first seen,
            # off the GUI thread; a sheet built and never shown asks nothing.
            self._routeRows.startProbes()
        if self._diskCheckedWhileHidden:
            self._diskCheckedWhileHidden = False
            self.revalidateLater()

    def projectPath(self):
        return self._validatedPath

    def validationMessage(self):
        return self._ui.validationMessage.text()

    def setFixedProjectPath(self, path):
        self._ui.projectName.setText(path.name)
        self._ui.projectLocation.setText(shares.full_path(path.parent))
        self._validationSuppressed = True
        self._ui.validationMessage.hide()
        self.setEnabled(False)

    def hideValidationMessage(self):
        self._validationSuppressed = True
        self._ui.validationMessage.hide()

    def nameNote(self) -> str:
        """The note under the name box, or ``''`` while it is hidden."""
        return self._nameNote.text() if not self._nameNote.isHidden() else ''

    def _nameRefused(self, character):
        """A key the name box refused: say which rule it broke (DP-6622)."""
        if ord(character) < 32:
            text = self.tr('A folder name cannot contain tabs or other '
                           'control characters.')
        elif character.isspace():
            text = self.tr('A folder name cannot start with a space.')
        else:
            text = self.tr('A folder name cannot contain “{0}”. Not allowed: '
                           '\\ / : * ? " < > |').format(character)
        self._nameNote.setText(text)
        self._nameNote.setVisible(True)

    def _hideNameNote(self, *_):
        self._nameNote.setVisible(False)

    def _replaceLocationBox(self):
        """Put the eliding path box where Designer put a plain one (DP-6622).

        Same class family (a QLineEdit), same objectName, tooltip and place,
        so `findChild(QLineEdit, 'projectLocation')`, the export form and the
        local API find it exactly as before.
        """
        old = self._ui.projectLocation
        new = _ElidedPathEdit(self._ui.project)
        new.setObjectName('projectLocation')
        new.setToolTip(old.toolTip())
        new.setEnabled(old.isEnabled())
        self._ui.horizontalLayout.replaceWidget(old, new)
        old.setObjectName('')
        old.setParent(None)
        old.deleteLater()
        self._ui.projectLocation = new
        new.show()

    def setDestinationShown(self, shown: bool) -> None:
        """Draw the derived destination sentence, or keep it off the form.

        W-O1. The sentence restates the two fields above it and stands on the
        form before the reader has touched anything, which is what Plan 33
        section 1 takes out of the settings column. Nothing is lost by turning
        it off: `_renderDestination` puts the whole sentence on the location
        field as its tooltip either way, and the export step already carries
        the destination as a row of its Details view.
        """
        self._destinationShown = bool(shown)
        self._ui.locationDescription.setVisible(self._destinationShown)
        self._renderDestination()

    def setDestination(self, kind: str, suffix: str = ''):
        """Say whether this destination is a folder or a single file (R125).

        The SU2 export dialog's preview read "Will be created in
        ...\\run6\\exports\\" with `venturi_gmsh_su2` beside it as a folder
        segment; what appeared on disk was one file,
        `exports/venturi_gmsh_su2.su2`. The preview described a directory
        that is never made, because this widget was only ever told about the
        new-case route, where a folder really is what gets created.
        """
        self._destinationIsFile = (kind == 'file')
        self._destinationSuffix = suffix or ''
        self._updateDestinationText()
        # DP-639. The format does decide whether the typed name is free: an
        # SU2 export of `duct` writes `duct.su2`, so that is the name to look
        # for on disk. Re-checked here without re-emitting `pathChanged`
        # behind the dialog that is asking; it reads `projectPath()` itself.
        self._validate()

    def setCreatableLocation(self, location) -> None:
        """*location* may not exist yet: the host makes it when it writes
        (DP-7069). ``None`` takes the permission back."""
        self._creatableLocation = (str(Path(location)) if location
                                   else None)
        self._updateProjectPath()

    def setFoldersAreMade(self) -> None:
        """DP-9174. Whatever folder is typed is made when the host writes."""
        self._foldersAreMade = True
        self._updateProjectPath()

    def setEmptyFolderFree(self, free: bool) -> None:
        """DP-8755. An export writes into an empty folder of the name, so
        that is no destination that already exists."""
        self._emptyFolderFree = bool(free)

    def _emptyIsFree(self) -> bool:
        return (getattr(self, '_emptyFolderFree', False)
                and not self._destinationIsFile)

    def setOverwriteAllowed(self, allowed: bool) -> None:
        """Accept an existing destination of the right kind (DP-680).

        Only the kind this export writes is accepted -- a folder for a case,
        a file for a file format -- and the row says it will be replaced.
        """
        self._overwriteAllowed = bool(allowed)
        self._updateProjectPath()

    def revalidate(self):
        """Re-check the typed location against the disk (R42).

        Validation only ever ran on `textChanged`, so a Project Location that
        did not exist at the moment it was typed stayed invalid after the
        folder was created: OK was disabled, still looked enabled, and two
        clicks on it did nothing at all -- no message, nothing written,
        nothing logged. Typing one character into Project Name and deleting
        it again was the only way to make the next identical click export.
        """
        self._shareFacts = None
        self._updateProjectPath()

    def revalidateLater(self):
        """Re-check the typed location against the disk without waiting (W3).

        What a focus change asks for. `revalidate()` asks the disk on the GUI
        thread, and a location on a share that does not answer, or in a WSL
        distro that has to start, held the whole window for seconds every
        time FoamMesh came back to the front -- even with this widget on a
        page nobody was looking at. A hidden widget is only marked, and
        checked when it is shown; a shown one is checked on a worker thread
        and the answer is applied when it comes back, if the fields still say
        what was checked. Typing still validates at once, as before.
        """
        try:
            visible = self.isVisible()
        except RuntimeError:
            return
        if not visible:
            self._diskCheckedWhileHidden = True
            return
        if self._onShare():
            self._askShare()
            return
        inputs = self._validationInputs()
        if not inputs['name']:
            # Nothing on disk decides an empty name; typing already said so.
            return
        self._diskCheckToken += 1
        if self._diskCheckPending:
            # One check at a time per widget: a share that hangs must not
            # collect a thread for every focus change while it does.
            self._diskCheckAgain = True
            return
        self._startDiskCheck(self._diskCheckToken, inputs)

    def _startDiskCheck(self, token, inputs):
        relay = _diskCheckRelay()
        ref = weakref.ref(self)
        self._diskCheckPending = True
        self._diskCheckAgain = False

        def work():
            facts = _diskFacts(inputs['location'], inputs['written'],
                               inputs.get('creatable'),
                               inputs.get('emptyIsFree', False))
            try:
                relay.answered.emit((ref, token, inputs, facts))
            except RuntimeError:
                pass

        threading.Thread(target=work, name='NewProjectWidget disk check',
                         daemon=True).start()

    def _diskCheckAnswered(self, token, inputs, facts):
        self._diskCheckPending = False
        if self._diskCheckAgain:
            self.revalidateLater()
            return
        if (token != self._diskCheckToken
                or inputs != self._validationInputs()):
            # The fields changed while the disk was asked; typing validated
            # them already, and this answer is about something else.
            return
        before = (self._validatedPath, self._ui.validationMessage.text())
        self._applyValidation(inputs, facts)
        if before != (self._validatedPath, self._ui.validationMessage.text()):
            self.pathChanged.emit(self._validatedPath)

    def _connectSignalsSlots(self):
        self._ui.projectName.textChanged.connect(self._updateProjectPath)
        self._ui.projectName.textChanged.connect(self._hideNameNote)
        # E13. The location read-only but framed exactly like the name beside
        # it, so typing into it went nowhere visible -- the keystrokes landed
        # in Project Name and produced `pipe_gmsh_exportDFoamMeshDemo`. It is
        # a path field; let it take a path.
        self._ui.projectLocation.textChanged.connect(self._updateProjectPath)
        self._ui.suffix.currentIndexChanged.connect(self._suffixChanged)
        self._ui.select.clicked.connect(self._selectLocation)

    def _suffixChanged(self):
        self._suffix = self._ui.suffix.currentData()
        self._updateProjectPath()

    def _selectLocation(self):
        self._dialog = QFileDialog(self, self.tr('Select location'), self._ui.projectLocation.text())
        self._dialog.setFileMode(QFileDialog.FileMode.Directory)
        self._dialog.fileSelected.connect(self._locationSelected)
        self._dialog.open()

    def _typedLocation(self):
        """The typed location as an absolute path, or `''` if none is typed.

        Plan 33 W-P. This is the one place where two typed strings become a
        path, and it serves the Save case dialog as well as every export, so
        it is the seam where the destination is made absolute. A location
        typed as `exports` used to travel as `exports`: the record named it,
        the sentence under these rows named it, and the runtime was handed
        it -- three different directories the moment anything ran from
        somewhere else, and nothing the WSL profile could translate at all.
        `abspath` rather than `resolve`, because the reader is owed the path
        they typed anchored to a root, not a symlink chased to its target.
        """
        location = self._ui.projectLocation.text()
        if self._projectMode and self._onShare():
            known = self._shareKnown()
            return known['root'] if known else os.path.abspath(location)
        if location and self._projectMode:
            # DP-7019. A project's own FoamMesh folder stands for the project.
            from foammesh.core.case.project import project_root
            return str(project_root(os.path.abspath(location)))
        return os.path.abspath(location) if location else ''

    def _onShare(self) -> bool:
        """Whether the folder in the box lies on a share."""
        location = self._ui.projectLocation.text()
        return bool(location and shares.on_share(location))

    def _shareWanted(self) -> tuple:
        """The question for the share, read off the fields alone."""
        if self._projectMode:
            return ('project',
                    os.path.abspath(self._ui.projectLocation.text()),
                    self._versionModel)
        inputs = self._validationInputs()
        name = self._ui.projectName.text()
        return ('path', inputs['location'], str(inputs['written']),
                inputs['creatable'],
                name if name and name == self._offeredName else '',
                self._nameSuffix(), inputs['emptyIsFree'])

    def _nameSuffix(self) -> str:
        return self._destinationSuffix if self._destinationIsFile else ''

    def offerName(self, name: str) -> None:
        """Put *name* in the box, numbered when it is taken (DP-562).

        DP-7477. On a share the number is found on a worker thread: the name
        stands in the box while the share is asked, and is numbered when it
        answers, unless another name was typed meanwhile.
        """
        self._offeredName = name if self._onShare() else ''
        if not self._offeredName:
            name = _freeName(self._ui.projectLocation.text(), name,
                             self._nameSuffix(), self._emptyIsFree())
        if self._ui.projectName.text() != name:
            self._writeOfferedName(name)

    def _writeOfferedName(self, name: str) -> None:
        self._offeringName = True
        try:
            self._ui.projectName.setText(name)
        finally:
            self._offeringName = False

    def offeringName(self) -> bool:
        """Whether the name in the box is changing by an offer, not by the
        person."""
        return self._offeringName

    def _shareKnown(self):
        """What was found on the share for the folder in the box, or None."""
        held = self._shareFacts
        return held[1] if held and held[0] == self._shareWanted() else None

    def askingShare(self) -> bool:
        """Whether the folder in the box lies on a share that has not
        answered yet."""
        return self._onShare() and self._shareKnown() is None

    def _askShare(self):
        """Ask the share about the folder in the box, unless that is under
        way. The answer held stands until the new one replaces it."""
        if self._shareAsked != self._shareWanted():
            self._shareAsked = self._shareWanted()
            self._shareTimer.start()

    def _askShareNow(self):
        wanted = self._shareWanted()
        if self._shareAsked is None or not self._onShare():
            return
        if wanted != self._shareAsked:
            return
        relay = _diskCheckRelay()
        ref = weakref.ref(self)

        def work():
            try:
                relay.answered.emit((ref, None, wanted, _shareFacts(wanted)))
            except RuntimeError:
                pass

        threading.Thread(target=work, name='NewProjectWidget share check',
                         daemon=True).start()

    def _shareAnswered(self, wanted, facts):
        if wanted == self._shareWanted():
            self._shareAsked = None
            self._shareFacts = (wanted, facts)
            free = facts.get('free')
            if free and free != self._offeredName:
                # Its own answer: the share is asked about the new name.
                self._offeredName = free
                self._writeOfferedName(free)
                return
            self._updateProjectPath()

    def _updateProjectPath(self):
        if self.askingShare():
            self._askShare()
        self._updateDestinationText()
        self._validate()
        self.pathChanged.emit(self._validatedPath)

    def setProjectVersion(self, model: str | None = None) -> None:
        """Plan 53 (DP-6725). Ask for a project folder only.

        The name box goes: the case lands in the next version folder of
        *model* inside the chosen location, ``<location>/FoamMesh/<model>-vN``
        (user, 2026-12-09: "I just want to choose a location"). The location
        box is the one control left, and stays bound to the local API as
        before; ``projectPath()`` is the version folder. With no *model*
        (File → New) the model is the chosen folder's own name.
        """
        from foammesh.core.case.project import model_name
        self._projectMode = True
        self._versionModel = model_name(model) if model else ''
        self._ui.formLayout.setRowVisible(self._ui.projectName, False)
        self._ui.label_2.setText(self.tr('Project folder'))
        self._updateProjectPath()

    def isProjectVersion(self) -> bool:
        return self._projectMode

    def _folderName(self) -> str:
        """The folder written under the location, relative to it."""
        if self._projectMode:
            from foammesh.core.case.project import model_name, next_version
            if self._onShare():
                known = self._shareKnown()
                return known['version'] if known else ''
            location = self._typedLocation()
            if not location:
                return ''
            model = self._versionModel or model_name(Path(location).name)
            version = next_version(location, model)
            return str(version.relative_to(location))
        return (f'{self._ui.projectName.text()}{self._suffix}'
                if self._ui.projectName.text() else '')

    def _validationInputs(self):
        """Everything validation reads off the fields, as one value (W3)."""
        location = self._typedLocation()
        folderName = self._folderName()
        path = Path(location) / folderName
        # DP-639 (field audit 0924 D-SH-07). A file destination writes the
        # name with its suffix, appended exactly as the destination sentence
        # appends it; checking the bare name let an existing `duct.su2`
        # through (and refused `duct` for a folder the export never touches).
        written = path
        if (self._destinationIsFile and self._destinationSuffix
                and not folderName.endswith(self._destinationSuffix)):
            written = path.with_name(path.name + self._destinationSuffix)
        return {'name': bool(folderName),
                'location': location, 'path': path, 'written': written,
                'overwriteAllowed': self._overwriteAllowed,
                'isFile': self._destinationIsFile,
                'creatable': (location if getattr(self, '_foldersAreMade', False)
                              else getattr(self, '_creatableLocation', None)),
                'emptyIsFree': self._emptyIsFree()}

    def _validate(self):
        inputs = self._validationInputs()
        if self._onShare():
            known = self._shareKnown()
            self._applyValidation(inputs, known and known['disk'])
            return
        facts = (_diskFacts(inputs['location'], inputs['written'],
                            inputs.get('creatable'),
                            inputs.get('emptyIsFree', False))
                 if inputs['name'] else None)
        self._applyValidation(inputs, facts)

    def _applyValidation(self, inputs, facts):
        location, path, written = (
            inputs['location'], inputs['path'], inputs['written'])

        self._validatedPath = None

        try:
            self._judge(inputs, facts, location, path, written)
        finally:
            self._ui.validationMessage.setVisible(
                bool(self._ui.validationMessage.text())
                and not self._validationSuppressed)

    def noteWritten(self) -> None:
        """DP-8202. What this row names has just been written: it is there
        because of that, so the row does not say that it will be replaced."""
        self._writtenHere = str(self._validationInputs()['written'])
        self.revalidate()

    def _judge(self, inputs, facts, location, path, written):
        if str(written) != self._writtenHere:
            self._writtenHere = ''
        if self.askingShare():
            self._ui.validationMessage.setText(
                self.tr('Looking for {0}…').format(location))
        elif not inputs['name']:
            self._ui.validationMessage.clear()
        elif not self._projectMode and written.name.endswith((' ', '.')):
            # DP-8882. Windows keeps neither, and the export then failed.
            self._ui.validationMessage.setText(self.tr(
                'A name cannot end with a space or a dot.'))
        elif not facts['locationIsFolder']:
            self._ui.validationMessage.setText(
                self.tr('{0} is not a folder.').format(location))
        elif (facts['exists'] and inputs['overwriteAllowed']
              and (facts['isFile'] if inputs['isFile']
                   else facts['isFolder'])):
            # DP-680. The host's "Overwrite existing" is on: the destination
            # is accepted and the row says what will happen to it.
            # DP-7503. In a case folder only the mesh is.
            self._ui.validationMessage.setText('' if self._writtenHere else (
                self.tr('{0} exists and will be replaced.')
                if inputs['isFile'] else
                self.tr('{0} exists. Its mesh will be replaced, and your '
                        'other files are kept.')).format(written))
            self._validatedPath = path
        elif facts['exists']:
            # Without the overwrite control an existing destination is
            # refused here, and the export form offers the next free name
            # (DP-562).
            self._ui.validationMessage.setText(
                self.tr('{0} already exists.').format(written))
        else:
            self._ui.validationMessage.clear()
            self._validatedPath = path

    def _updateDestinationText(self):
        # Plan 33 W-P. The same absolute location the path is built from, so
        # the sentence and the emitted path cannot name different places.
        location = self._typedLocation()
        folderName = self._folderName()
        # E14. This line read `Project will be created in <Project Location>`
        # and went on reading it after a location had been chosen, so the one
        # sentence that says where the case lands never said where.
        #
        # R125. And it named a folder whatever the format was writing, so an
        # SU2 export announced a directory and produced a file. The whole
        # destination is spelled out once, here, including the extension the
        # file will carry. The path goes last in every one of these sentences
        # so that the middle elision in `_renderDestination` eats the sentence
        # and the middle of the path, never the tail being checked.
        if not location:
            self._destinationText = self.tr('Choose a location.')
        elif not folderName:
            self._destinationText = self.tr(
                'Will be created in {0}{1}').format(location, os.sep)
        elif self._destinationIsFile:
            # The suffix is only appended when the typed name does not carry
            # it already, exactly as the export dialog appends it to the path
            # it hands to the writer; otherwise the preview promises
            # `duct.su2.su2`.
            fileName = folderName
            if (self._destinationSuffix
                    and not fileName.endswith(self._destinationSuffix)):
                fileName += self._destinationSuffix
            self._destinationText = self.tr('Will write the file {0}') \
                .format(f'{location}{os.sep}{fileName}')
        elif self._projectMode:
            # Plan 57. A version is a file: what Create makes, then where.
            target = Path(location, folderName)
            self._destinationText = self.tr('Creates {0} in {1}').format(
                target.stem, target.parent)
        else:
            self._destinationText = self.tr('Will create the folder {0}') \
                .format(f'{location}{os.sep}{folderName}')
        self._renderDestination()

    def _renderDestination(self):
        """Put the whole destination sentence on the form (DP-6622).

        R43/R105/R125 put it on one line, elided in the middle; measured in
        the 2026-12-04 dialog review it was elided before the label had a
        width and read `Will be…h\\gmsh\\`. It now says the whole path and
        wraps (see `__init__`), and the tooltip carries it as before.
        """
        label = self._ui.locationDescription
        text = self._destinationText
        label.setToolTip(text)
        # W-O1. The same sentence, on the control it is derived from, so a
        # host that keeps the line off the form keeps the fact.
        self._ui.projectLocation.setToolTip(text)
        if not self._destinationShown:
            label.setVisible(False)
            return
        if label.text() != text:
            label.setText(text)

    def _showLocationTail(self):
        """Scroll the location field to its end (R17).

        A QLineEdit shows the head of a path that does not fit, and the head
        of `D:/OneDrive/Documents/FoamMesh/cases` is the half the user
        already knows. The last segment is the folder the case is created
        inside, so that is the end that must be on screen after the path is
        set for them.
        """
        self._ui.projectLocation.setCursorPosition(
            len(self._ui.projectLocation.text()))

    def projectLocation(self) -> str:
        """The folder typed or chosen, as an absolute path; '' for none."""
        return self._typedLocation()

    def setProjectLocation(self, path: str) -> None:
        """Choose *path* as the Browse button does."""
        self._locationSelected(path)

    def _locationSelected(self, dir):
        self._ui.projectLocation.setText(shares.full_path(dir))
        self._showLocationTail()
        self._updateProjectPath()
