"""Remesh surface (CVT): the panel (Plan 48 GM16b, section 4.11.1).

Cleans the picked surfaces of the session mesh into an even, well-shaped
triangle surface with Plugin(CVTRemesh). It is the form of the plugin in the
Plugins panel and sits on the Geometry row under Import and healing. Every
control is a plain number field with Gmsh's own default:

* **Points on the surface** (Sites) and **Target edge length** are two views of
  one number: sites are sample points, ``area / (sqrt(3)/2 h^2)``, and editing
  one updates the other once the surfaces are known.
* **Normal computation radius** is a fraction of Revoropt's scale radius, not a
  length; the length it equals is shown beside it, and either can be typed.
* **Surfaces** are chips, filled by Pick in the viewport; a tag typed in the
  line beside them is added on Enter only when the model has it (DP-6604).
  The run is isolated, so hiding is not what restricts it; only the chipped
  surfaces are remeshed, and Remesh waits until every tag is valid.
* **Replace originals** swaps the picked surfaces for the result face by face
  and is refused, with the failed check named, unless the replacement contract
  holds. **Keep both** then keeps the result beside the originals.

The panel is built by the registry with a parent only; the window gives it the
session with :meth:`set_context`.
"""
from __future__ import annotations

import threading
from functools import partial
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout,
    QWidget,
)

from foammesh.core import display_unit
from foammesh.core.facade.errors import FacadeError
from foammesh.core.facade.plan48 import pa3_routes
from foammesh.core.gmsh import cvt_remesh
from foammesh.core.gmsh.session_entities import typed_as_stored
from foammesh.core.quantities import count_text
from foammesh.support.weak_slot import weak_slot
from foammesh.view.case_change import AsBuilt
from foammesh.view.main_window.flow_layout import FlowLayout
from foammesh.view.theming.metrics import (
    GAP_TIGHT, CompactDoubleSpinBox, CompactSpinBox)
from foammesh.view.workflow_controls.length_box import (
    ModelLengthBox, length_cell)
from foammesh.view.widgets.answer_label import AnswerLabel
from foammesh.view.widgets.enable_in_place import enable_in_place
from widgets import async_dialog
from widgets.layout_widgets import widgets_in

COLUMNS = ('', 'Before', 'After')


class _Bridge(QObject):
    #: The number of the case, the report, and why there is none.
    ended = Signal(int, object, str)


def _fit_chip_holder(holder) -> None:
    """Give *holder* (the chip row, or the sentence under it) the height its
    contents take at the width it really has.

    DP-6652 (live captures 2026-12-04). Left to the form's
    height-for-width, two chips on one 24 px line got a 52 px row (the
    height of the chips stacked one per line), and the two-line sentence
    under them a 63 px box: a band of blank either way. The height is set
    from the contents at the real width, on every change of width, of chips
    and of words.
    """
    if not holder.isVisibleTo(holder.parentWidget()) or holder.width() <= 0:
        return
    height = max(holder.heightForWidth(holder.width()), 0)
    if height != holder.minimumHeight() or height != holder.maximumHeight():
        holder.setFixedHeight(height)


class _ChipHolderWidth(QObject):
    """Refits the chip row and the sentence when shown or when their width
    changes (DP-6652)."""

    def eventFilter(self, watched, event):  # noqa: N802 (Qt name)
        kind = event.type()
        if kind == QEvent.Type.Show or (
                kind == QEvent.Type.Resize
                and event.size().width() != event.oldSize().width()):
            _fit_chip_holder(watched)
        return False


class CvtRemeshPanel(QWidget):
    """The controls of Remesh surface (CVT) and its before/after summary."""

    #: A remesh (or its undo) changed the model.
    meshEdited = Signal()
    #: A run finished; the report.
    ran = Signal(dict)

    def __init__(self, controller=lambda: None, viewport=lambda: None,
                 parent=None):
        super().__init__(parent)
        self._controller = controller
        self._viewport = viewport
        self._picker = None
        self._plugin_view = None
        self._area = None
        self._scale = None
        self._last = None
        self._busy = False
        self._case_no = 0
        self._running = None            # the controller of the run
        self._measureOwed = False
        #: DP-9006. The line that counts the chosen surfaces, and its mesh.
        self._counted = ('', None)
        self._updating = False
        self._bridge = _Bridge(self)
        self._bridge.ended.connect(self._onEnded)
        self.setObjectName('gmshCvtPanel')
        w = cvt_remesh.worker()
        defaults = w.CVT_DEFAULTS
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        intro = QLabel(self.tr(
            'Remesh the picked surfaces into even, well-shaped triangles. '
            'Only the picked surfaces are remeshed.'), self)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(form)

        # DP-6604 (live pass). The surfaces are chips, filled by Pick; the
        # line only adds a typed tag, and a tag the model does not have is
        # refused there, never added.
        self._tags = []
        row = QHBoxLayout()
        self._faces = QLineEdit(self)
        self._faces.setObjectName('gmshCvtSurfaces')
        self._faces.setAccessibleName(self.tr('Add a surface by its tag'))
        self._faces.setPlaceholderText(self.tr('Type a tag, Enter adds it'))
        self._faces.returnPressed.connect(self.addTyped)
        self._faces.textChanged.connect(lambda _t: self._showChips())
        row.addWidget(self._faces, 1)
        self._pick = QPushButton(self.tr('Pick'), self)
        self._pick.setObjectName('gmshCvtPick')
        self._pick.setAccessibleName(self.tr('Pick surfaces in the viewport'))
        self._pick.clicked.connect(lambda _c=False: self.startPick())
        row.addWidget(self._pick)
        form.addRow(self.tr('Surfaces'), row)
        self._chips = QWidget(self)
        self._chips.setObjectName('gmshCvtSurfaceChips')
        self._chipsWidth = _ChipHolderWidth(self)
        self._chips.installEventFilter(self._chipsWidth)
        # The chips wrap, so many picked surfaces never widen the dock.
        chipRow = FlowLayout(self._chips, spacing=GAP_TIGHT)
        chipRow.setContentsMargins(0, 0, 0, 0)
        self._chips.setVisible(False)
        form.addRow('', self._chips)
        self._chipRule = QLabel(self)
        self._chipRule.setObjectName('gmshCvtSurfaceRule')
        self._chipRule.setWordWrap(True)
        self._chipRule.setProperty('foammeshTone', 'danger')
        self._chipRule.setVisible(False)
        self._chipRule.installEventFilter(self._chipsWidth)
        form.addRow('', self._chipRule)

        self._sites = CompactSpinBox(self)
        self._sites.setObjectName('gmshCvtSites')
        self._sites.setRange(4, 2_000_000_000)
        self._sites.setValue(int(defaults['Sites']))
        self._sites.setToolTip(cvt_remesh.options()[0].help)
        # DP-9327: until a number is given, it starts from the present mesh.
        self._sitesGiven = False
        self._sites.valueChanged.connect(self._sitesByHand)
        self._sites.valueChanged.connect(self._sitesEdited)
        form.addRow(self.tr('Points on the surface'), self._sites)

        self._edge = ModelLengthBox(self)
        self._edge.setObjectName('gmshCvtEdge')
        self._edge.setEnabled(False)
        self._edge.setToolTip(self.tr(
            'Mean edge length of the new triangles. Needs '
            'the surfaces: points = area / (sqrt(3)/2 * h^2).'))
        self._edge.editingFinished.connect(self._edgeEdited)
        form.addRow(self.tr('Target edge length'), length_cell(self._edge, self))

        self._iterations = CompactSpinBox(self)
        self._iterations.setObjectName('gmshCvtIterations')
        self._iterations.setRange(0, 100000)
        self._iterations.setValue(int(defaults['Iterations']))
        form.addRow(self.tr('Iterations'), self._iterations)

        self._aniso = self._number('gmshCvtAnisotropy', defaults['Anisotropy'])
        form.addRow(self.tr('Anisotropy'), self._aniso)
        self._density = self._number('gmshCvtDensity',
                                     defaults['Variable density'])
        form.addRow(self.tr('Variable density'), self._density)
        self._feature = self._number('gmshCvtFeature',
                                     defaults['Feature sensitivity'])
        form.addRow(self.tr('Feature sensitivity'), self._feature)

        self._radius = self._number('gmshCvtNormalRadius',
                                    defaults['Normal computation radius'])
        self._radius.editingFinished.connect(self._radiusEdited)
        form.addRow(self.tr('Normal computation radius'), self._radius)
        self._radius_length = ModelLengthBox(self)
        self._radius_length.setObjectName('gmshCvtNormalRadiusLength')
        self._radius_length.setEnabled(False)
        self._radius_length.setToolTip(self.tr(
            'The same radius as a length: the radius times '
            'the scale radius Revoropt divides the mesh by'))
        self._radius_length.editingFinished.connect(self._radiusLengthEdited)
        form.addRow(self.tr('  = length'),
                    length_cell(self._radius_length, self))

        self._tolerance = ModelLengthBox(self)
        self._tolerance.setObjectName('gmshCvtTolerance')
        self._tolerance.setToolTip(self.tr(
            'Largest distance the new surface may move from the old one. 0 '
            'means half a mean edge length.'))
        form.addRow(self.tr('Deviation limit'),
                    length_cell(self._tolerance, self))

        self._replace = QCheckBox(self.tr('Replace originals'), self)
        self._replace.setObjectName('gmshCvtReplace')
        self._replace.setToolTip(self.tr(
            'Swap the picked surfaces for the result, one new face per '
            'original face. Refused, with the failed check named, unless '
            'interfaces still conform and volumes stay closed.'))
        layout.addWidget(self._replace)

        buttons = QHBoxLayout()
        self._run = QPushButton(self.tr('Remesh'), self)
        self._run.setObjectName('gmshCvtRun')
        self._run.clicked.connect(lambda _c=False: self.runAsync())
        buttons.addWidget(self._run)
        self._updateRun(False)
        self._keep = QPushButton(self.tr('Keep both'), self)
        self._keep.setObjectName('gmshCvtKeep')
        self._keep.setToolTip(self.tr(
            'Keep the last result beside the originals'))
        self._keep.setEnabled(False)
        self._keep.clicked.connect(lambda _c=False: self.keepBoth())
        buttons.addWidget(self._keep)
        self._undo = QPushButton(self.tr('Undo'), self)
        self._undo.setObjectName('gmshCvtUndo')
        self._undo.setToolTip(self.tr(
            'Go back to the model before the last remesh'))
        self._undo.setEnabled(False)
        self._undo.clicked.connect(lambda _c=False: self.undo())
        buttons.addWidget(self._undo)
        self._defaults = QPushButton(self.tr('Gmsh defaults'), self)
        self._defaults.setObjectName('gmshCvtDefaults')
        self._defaults.clicked.connect(lambda _c=False: self.resetDefaults())
        buttons.addWidget(self._defaults)
        self._export = QPushButton(self.tr('Export result…'), self)
        self._export.setObjectName('gmshCvtExport')
        self._export.setEnabled(False)
        self._export.clicked.connect(lambda _c=False: self.exportResult())
        buttons.addWidget(self._export)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self._note = AnswerLabel(self)
        self._note.setObjectName('gmshCvtNote')
        self._note.setVisible(False)
        layout.addWidget(self._note)

        self._table = QTableWidget(0, len(COLUMNS), self)
        self._table.setObjectName('gmshCvtSummary')
        self._table.setAccessibleName(self.tr('Before and after'))
        self._table.setHorizontalHeaderLabels([self.tr(c) for c in COLUMNS])
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setTabKeyNavigation(False)
        self._table.setMinimumHeight(150)
        self._table.setVisible(False)
        layout.addWidget(self._table)

        self._preview = QCheckBox(self.tr('Show before and after'), self)
        self._preview.setObjectName('gmshCvtPreview')
        self._preview.setEnabled(False)
        self._preview.toggled.connect(self._showPreview)
        layout.addWidget(self._preview)
        self._asBuilt = AsBuilt(self)
        # Plan 48 PA3: the local API drives this panel as a person does.
        self._api = CvtApi(self)
        session = pa3_routes.announce_from_app('cvt', self._api)
        if session is not None:
            self.destroyed.connect(
                lambda *_a, s=session, a=self._api: pa3_routes.unregister_panel(
                    s, 'cvt', a))
        # Plan 50 IP4: the tool dock connects this panel now, not by a poll.
        from foammesh.view.gmsh_tools import panel_events
        panel_events.announce(self)

    # -- small helpers ------------------------------------------------------ #

    def _number(self, name, value):
        box = CompactDoubleSpinBox(self)
        box.setObjectName(name)
        box.setDecimals(9)
        box.setRange(0.0, 1e12)
        box.setValue(float(value))
        return box

    def set_context(self, controller=None, viewport=None, picker=None) -> None:
        """Give the panel the window's session, viewport and Pick tool."""
        if controller is not None:
            self._controller = controller
        if viewport is not None:
            self._viewport = viewport
        if picker is not None:
            self.set_picker(picker)

    def set_picker(self, picker) -> None:
        if self._picker is not None:
            try:
                self._picker.pickAccepted.disconnect(self._onPicked)
            except (RuntimeError, TypeError):
                pass
        self._picker = picker
        picker.pickAccepted.connect(self._onPicked)

    def _say(self, text: str) -> None:
        text = display_unit.in_text(text)
        self._note.setText(text)
        self._note.setVisible(bool(text))

    def note(self) -> str:
        return self._note.text()

    def forgetCase(self) -> None:
        """DP-7933. The surfaces and the last remesh are of the case that
        closed."""
        self._case_no += 1                      # DP-8983: a run under way
        running = self._running
        if running is not None and not getattr(running, 'goes_on', False):
            # DP-8996. It is for nothing now. Ending it takes a moment.
            threading.Thread(target=running.cancel, name='gmsh-cvt-stop',
                             daemon=True).start()
        self._area = self._scale = None
        self._forgetResult()
        self._tags = []
        self._asBuilt.putBack()                              # DP-8168
        self._faces.clear()
        self._say('')
        self._showChips()

    # -- the surfaces -------------------------------------------------------- #

    def faces(self) -> list:
        """The surfaces to remesh: the chips, in order."""
        return list(self._tags)

    def setFaces(self, faces) -> None:
        """Set the chips to *faces* (Pick, the routes and the chip's press).

        A tag the model does not have still shows, as a flagged chip, so the
        refusal can be read and the chip removed; Remesh waits until it is.
        """
        tags = set()
        for face in faces or ():
            try:
                tags.add(int(face))
            except (TypeError, ValueError):
                continue
        self._tags = sorted(tags)
        self._faces.clear()
        self._showChips()
        self.refreshMeasure()

    @staticmethod
    def _parse(text: str):
        """``(tags, bad words)`` of a typed line such as ``surface:4; 7 7``."""
        tags, bad = [], []
        for word in typed_as_stored(text or '', 2).split(','):     # DP-8813
            word = word.strip()
            if not word:
                continue
            try:
                tags.append(int(word.split(':')[-1]))
            except ValueError:
                bad.append(word)
        return tags, bad

    def typed(self) -> list:
        """The tags typed in the line and not yet added."""
        return sorted(set(self._parse(self._faces.text())[0]))

    def addTyped(self) -> bool:
        """Enter in the line: add the typed tags as chips.

        Refused, with the tags left in the line, when one is not a number or
        not a surface of the model; nothing is added then.
        """
        tags, bad = self._parse(self._faces.text())
        if bad or not tags:
            self._showChips()
            return False
        known = self.modelSurfaces()
        if known is not None and any(t not in known for t in tags):
            self._showChips()
            return False
        self.setFaces(self._tags + tags)
        return True

    # -- the chips (DP-6604) ------------------------------------------------- #

    def modelSurfaces(self):
        """The surface tags of the model on screen, or ``None`` while the
        model is not known (nothing is refused then; the run checks).

        The viewport's pick map answers first; without one the session is
        asked, unless a run holds it (nothing is refused then).
        """
        try:
            from .shared_pick import selection_service
            source = selection_service().pick_source
            picker = source.picker() if source is not None else None
            found = picker.map.entities(2) if picker is not None else None
        except Exception:                             # noqa: BLE001
            found = None
        if found:
            return {int(tag) for _dim, tag in found}
        return self._sessionSurfaces()

    def _sessionSurfaces(self):
        controller = self._controller()
        session = getattr(controller, 'session', None)
        if session is None or not getattr(session, 'alive', False):
            return None
        lock = getattr(controller, '_lock', None)
        if lock is not None and not lock.acquire(False):
            return None
        try:
            found = session.call('model.getEntities', 2) or ()
            known = {int(tag) for _dim, tag in found}
        except Exception:                             # noqa: BLE001
            return None
        finally:
            if lock is not None:
                lock.release()
        return known or None

    def unknownFaces(self) -> list:
        """Tags, chipped or typed, that are not surfaces of the model."""
        known = self.modelSurfaces()
        if known is None:
            return []
        return sorted({tag for tag in self._tags + self.typed()
                       if tag not in known})

    def chips(self) -> list:
        """The chips shown: ``(tag, known)`` in order."""
        layout = self._chips.layout()
        out = []
        for _index, chip in widgets_in(layout):
            if not chip.property('removed'):
                out.append((int(chip.property('surfaceTag')),
                            not bool(chip.property('unknownTag'))))
        return out

    @staticmethod
    def _flag(widget, on: bool) -> None:
        if bool(widget.property('foammeshInvalid')) == bool(on):
            return
        widget.setProperty('foammeshInvalid', bool(on))
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _showChips(self) -> None:
        layout = self._chips.layout()
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().setProperty('removed', True)
                item.widget().hide()
                item.widget().deleteLater()
        known = self.modelSurfaces()
        unknown = ({t for t in self._tags if t not in known}
                   if known is not None else set())
        for tag in self._tags:
            chip = QToolButton(self._chips)
            chip.setObjectName('gmshCvtSurfaceChip')
            # The row is labelled Surfaces, so a chip is its number.
            chip.setText(self.tr('%d  ✕') % tag)
            chip.setAccessibleName(self.tr('Surface %d') % tag)
            chip.setProperty('surfaceTag', tag)
            chip.setProperty('unknownTag', tag in unknown)
            chip.setProperty('foammeshInvalid', tag in unknown)
            chip.setAutoRaise(False)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            if tag in unknown:
                # DP-6652, DP-6660. Red by the theme's rule for an unknown
                # tag (dialogs.qss.tmpl); the fold's own style sheet that
                # outranked it is in the theme now too.
                chip.setToolTip(self.tr(
                    'The model has no surface %d. Press to remove it.') % tag)
            else:
                chip.setToolTip(self.tr('Press to remove surface %d.') % tag)
            chip.clicked.connect(
                lambda _c=False, t=tag: self.removeFace(t))
            layout.addWidget(chip)
            # Third live capture: a chip added to a shown row is only shown
            # by a queued call, so the row was measured without it (0 px)
            # and chip 1 stayed out of sight. It is shown now.
            chip.show()
        self._chips.setVisible(bool(self._tags))
        _fit_chip_holder(self._chips)
        # The typed line: a word that is no tag, or a tag the model lacks.
        typed, bad = self._parse(self._faces.text())
        wrong_typed = ({t for t in typed if t not in known}
                       if known is not None else set())
        self._flag(self._faces, bool(bad or wrong_typed))
        rule = ''
        if unknown or wrong_typed:
            # Dialog review API parity: gmsh.cvt.run / .measure refuse
            # unknown tags with this same sentence.
            rule = cvt_remesh.unknown_surface_rule(unknown | wrong_typed)
        elif bad:
            rule = self.tr('A surface is named by its number, such as 4; '
                           '%s is not one.') % ', '.join(bad)
        self._chipRule.setText(rule)
        self._chipRule.setVisible(bool(rule))
        _fit_chip_holder(self._chipRule)
        self._updateRun(bool(unknown or wrong_typed or bad))

    def _updateRun(self, invalid=None) -> None:
        """Remesh waits for a surface and for every tag to be valid."""
        if invalid is None:
            invalid = self._chipRule.isVisibleTo(self)
        enable_in_place(
            self._run, not self._busy and bool(self._tags) and not invalid)

    def removeFace(self, tag: int) -> None:
        """The chip's press: take *tag* out of the surfaces."""
        self.setFaces([f for f in self._tags if f != int(tag)])

    def startPick(self) -> bool:
        if self._picker is None:
            from .shared_pick import SharedPick
            self.set_picker(SharedPick('gmsh.cvt', parent=self))
        if not self._picker.pickFor('Surfaces'):
            self._say(self._picker.status()
                      or self.tr('Nothing can be picked yet.'))
            return False
        self._say(self.tr('Pick surfaces in the viewport; Enter accepts.'))
        return True

    def _onPicked(self, chosen) -> None:
        surfaces = [int(e[1]) for e in chosen if int(e[0]) == 2]
        if not surfaces:
            self._say(self.tr('No surface was picked.'))
            return
        self.setFaces(surfaces)
        self._say(count_text(len(surfaces), 'surface') + self.tr(' picked.'))

    def refreshMeasure(self) -> dict:
        """Measure the surfaces so the paired fields can follow each other."""
        faces = self.faces()
        controller = self._controller()
        self._area = self._scale = None
        self._edge.setEnabled(False)
        self._radius_length.setEnabled(False)
        if not faces or controller is None:
            return {}
        if self._busy:          # DP-8983: it would hold the window till then
            self._measureOwed = True
            return {}
        try:
            found = cvt_remesh.measure(controller, faces)
        except cvt_remesh.CvtRefusal as error:
            self._say(str(error))
            return {}
        self._area, self._scale = found['area'], found['scale']
        self._edge.setEnabled(True)
        self._radius_length.setEnabled(True)
        if not self._sitesGiven and found.get('points'):
            self._updating = True
            try:
                self._sites.setValue(int(found['points']))
            finally:
                self._updating = False
        self._sitesEdited()
        self._radiusEdited()
        # DP-8980. In the project's unit, which is named.
        area, length = (display_unit.power_unit(p) for p in (2, 1))
        self._say(' '.join(filter(None, (
            self.tr('%s, area %s %s, mean edge %s %s.') % (
                count_text(found['triangles'], 'triangle'),
                display_unit.significant(found['area'] * area[0]), area[1],
                display_unit.significant(
                    (found['mean_edge'] or 0.0) * length[0]), length[1]),
            found.get('note')))))
        self._counted = (self.note(), self._meshKey())
        return found

    def _meshKey(self) -> tuple:
        """The mesh a count is of: the session's and the accepted run's."""
        from foammesh.core.gmsh import run_mesh

        controller = self._controller()
        try:
            run = run_mesh.accepted_mesh(
                getattr(controller, 'case_path', None), changed_too=True).key
        except run_mesh.RunMeshRefused:
            run = None
        return (getattr(getattr(controller, 'session', None), 'meshed_at',
                        None), run)

    def meshShown(self, shown: bool = True) -> None:
        """DP-9006. Another mesh is on screen. A count of the one before is
        taken back; it is not read anew here, for that loads the new mesh and
        would hold the window."""
        text, mesh = self._counted
        if (shown and text and self.note() == text
                and self._meshKey() != mesh):
            self._counted = ('', None)
            self._say(self.tr('The mesh is a new one. Choose the surfaces '
                              'again to see their count.'))

    # -- the paired fields --------------------------------------------------- #

    def _sitesEdited(self, *_args) -> None:
        if self._updating or not self._area:
            return
        self._updating = True
        try:
            self._edge.setModelValue(cvt_remesh.edge_length_for_sites(
                self._area, self._sites.value()))
        finally:
            self._updating = False

    def _sitesByHand(self, *_args) -> None:
        if not self._updating:
            self._sitesGiven = True

    def _edgeEdited(self) -> None:
        if self._updating or not self._area or not self._edge.modelValue() > 0:
            return
        self._sitesGiven = True
        self._updating = True
        try:
            self._sites.setValue(min(2_000_000_000,
                                     cvt_remesh.sites_for_edge_length(
                                         self._area, self._edge.modelValue())))
        finally:
            self._updating = False

    def _radiusEdited(self) -> None:
        if self._updating or not self._scale:
            return
        self._updating = True
        try:
            self._radius_length.setModelValue(cvt_remesh.radius_to_length(
                self._radius.value(), self._scale))
        finally:
            self._updating = False

    def _radiusLengthEdited(self) -> None:
        if self._updating or not self._scale or not self._radius_length.modelValue():
            return
        self._updating = True
        try:
            self._radius.setValue(cvt_remesh.length_to_radius(
                self._radius_length.modelValue(), self._scale))
        finally:
            self._updating = False

    def setTargetEdgeLength(self, edge: float) -> None:
        self._edge.setModelValue(float(edge))
        self._edgeEdited()

    def setNormalRadiusLength(self, length: float) -> None:
        self._radius_length.setModelValue(float(length))
        self._radiusLengthEdited()

    # -- values -------------------------------------------------------------- #

    def values(self) -> dict:
        return {
            'Sites': float(self._sites.value()),
            'Iterations': float(self._iterations.value()),
            'Anisotropy': float(self._aniso.value()),
            'Variable density': float(self._density.value()),
            'Feature sensitivity': float(self._feature.value()),
            'Normal computation radius': float(self._radius.value()),
        }

    def setValue(self, name: str, value) -> None:
        box = {'Sites': self._sites, 'Iterations': self._iterations,
               'Anisotropy': self._aniso, 'Variable density': self._density,
               'Feature sensitivity': self._feature,
               'Normal computation radius': self._radius}[name]
        if name == 'Sites':
            self._sitesGiven = True
        box.setValue(int(value) if box in (self._sites, self._iterations)
                     else float(value))
        if name == 'Sites':
            self._sitesEdited()
        elif name == 'Normal computation radius':
            self._radiusEdited()

    def resetDefaults(self) -> None:
        for name, value in cvt_remesh.worker().CVT_DEFAULTS.items():
            self.setValue(name, value)
        self._tolerance.setModelValue(0.0)
        self._replace.setChecked(False)

    def replaceOriginals(self) -> bool:
        return self._replace.isChecked()

    def setReplaceOriginals(self, on: bool) -> None:
        self._replace.setChecked(bool(on))

    # -- running ------------------------------------------------------------- #

    def busy(self) -> bool:
        return self._busy

    def _wanted(self):
        """What the controls ask for, as the call that remeshes, or ``None``
        with the reason said. DP-8983: read on the window's thread; the call
        touches no widget."""
        controller = self._controller()
        if controller is None:
            self._say(self.tr('There is no mesh yet; generate one first.'))
            return None
        faces = self.faces()
        if not faces:
            self._say(self.tr('Pick at least one surface.'))
            return None
        unknown = self.unknownFaces()
        if unknown:
            self._say(self.tr('The model has no surface %s.') % ', '.join(
                str(t) for t in unknown))
            return None
        self._forgetResult()
        return partial(cvt_remesh.run, controller, faces, self.values(),
                       target_edge_length=None,
                       replace=self.replaceOriginals(),
                       tolerance=self._tolerance.modelValue() or None)

    def run(self) -> dict:
        """Remesh the picked surfaces; returns the report (``{}`` on refusal)."""
        remesh = None if self._busy else self._wanted()
        if remesh is None:
            return {}
        try:
            report = remesh()
        except cvt_remesh.CvtRefusal as error:
            self._say(str(error))
            return {}
        self._adopt(report)
        return report

    def runAsync(self) -> bool:
        """The button: the same run, off the window's thread.

        DP-8983. All of :meth:`run` was there, with the table, the buttons and
        the surfaces in the viewport it fills, which can end the program.
        """
        remesh = None if self._busy else self._wanted()
        if remesh is None:
            return False
        self._busy = True
        self._running = self._controller()
        enable_in_place(self._run, False)
        self._undo.setEnabled(False)            # it would wait for the run
        self._say(self.tr('Remeshing…'))
        bridge, number = self._bridge, self._case_no

        def work():
            report, reason = {}, ''
            try:
                report = remesh()
            except Exception as error:                   # noqa: BLE001
                reason = str(error) or type(error).__name__
            try:
                bridge.ended.emit(number, report, reason)
            except RuntimeError:                         # the window is gone
                pass
        threading.Thread(target=work, name='gmsh-cvt', daemon=True).start()
        return True

    def _onEnded(self, number: int, report: dict, reason: str) -> None:
        self._busy = False
        self._running = None
        self._updateRun()
        controller = self._controller()
        self._undo.setEnabled(controller is not None and bool(
            cvt_remesh.status(controller)['can_undo']))
        owed, self._measureOwed = self._measureOwed, False
        if number == self._case_no:                 # else it was closed
            if reason:
                self._say(reason)
            else:
                self._adopt(report)
        said = self.note()
        if owed and self.refreshMeasure():      # others were chosen meanwhile
            self._say(' '.join(filter(None, (said, self.note()))))

    def _adopt(self, report: dict) -> None:
        self._last = report
        applied = report.get('applied') or {}
        replace = report.get('replace') or {}
        refused = bool(replace.get('requested') and not replace.get('ok'))
        held = report.get('held', '')
        self._keep.setEnabled(bool(refused or held) and not applied)
        self._export.setEnabled(True)
        self._undo.setEnabled(bool(applied))
        self._fillSummary(report.get('summary') or {})
        self._preview.setEnabled(True)
        text = (report.get('summary') or {}).get('text', '')
        if refused:
            text = (replace.get('refusal', '') + ' ' + text).strip()
            if applied.get('note'):
                text = applied['note'] + ' ' + (report.get('summary') or {}
                                                ).get('text', '')
        if held:
            text = (held + ' ' + (report.get('summary') or {}
                                  ).get('text', '')).strip()
        self._say(text)
        if self._preview.isChecked():
            self._showPreview(True)
        self.ran.emit(report)
        if applied:
            self.meshEdited.emit()

    def _fillSummary(self, summary: dict) -> None:
        rows = summary.get('rows') or []
        self._table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            # DP-7718. Lengths and areas in the project's unit, which is named.
            factor, unit = display_unit.power_unit(row.get('power', 0))
            name = f"{row['name']} ({unit})" if unit else row['name']
            for j, value in enumerate((name, row['before'], row['after'])):
                text = ('-' if value is None else
                        (f'{value:,}' if isinstance(value, int)
                         else display_unit.significant(value * factor))
                        if j else str(value))
                self._table.setItem(i, j, QTableWidgetItem(text))
        # DP-8980. The first column was cut before the unit it ends in.
        self._table.resizeColumnToContents(0)
        self._table.setVisible(bool(rows))

    def _forgetResult(self) -> None:
        """DP-8979. Another remesh starts: the table and what can be done with
        the result are not of the one before."""
        if self._preview.isChecked():
            self._preview.setChecked(False)
        self._last = None
        for button in (self._keep, self._export, self._preview):
            button.setEnabled(False)
        self._fillSummary({})

    def summaryRows(self) -> list:
        return [[self._table.item(i, j).text() for j in range(3)]
                for i in range(self._table.rowCount())]

    def lastReport(self) -> dict:
        return dict(self._last or {})

    # -- after the run ------------------------------------------------------- #

    def keepBoth(self) -> dict:
        controller = self._controller()
        if controller is None or not self._last:
            return {}
        try:
            done = cvt_remesh.apply_run(controller, self._last['run_id'],
                                        'keep')
        except cvt_remesh.CvtRefusal as error:
            self._say(str(error))
            return {}
        self.adoptKept(done)
        return done

    def adoptKept(self, done: dict) -> None:
        """The panel after the result was kept beside the originals."""
        self._keep.setEnabled(False)
        self._undo.setEnabled(True)
        self._say(self.tr('The result is kept beside the originals as '
                          'surface %d.') % done['entity'][1])
        self.meshEdited.emit()

    def undo(self) -> dict:
        controller = self._controller()
        if controller is None:
            return {}
        try:
            done = cvt_remesh.undo(controller)
        except (cvt_remesh.CvtRefusal, FacadeError) as error:
            self._undo.setEnabled(cvt_remesh.status(controller)['can_undo'])
            self._say(str(error))
            return {}
        self.adoptUndone(done, cvt_remesh.status(controller)['can_undo'])
        return done

    def adoptUndone(self, done: dict, can_undo: bool) -> None:
        """The panel after the last remesh was undone."""
        self._undo.setEnabled(bool(can_undo))
        # DP-9326. The colours and the table were of the mesh taken back.
        self._showPreview(False)
        self._previewGone()
        self._preview.setEnabled(False)
        self._fillSummary({})
        self._say(self.tr('Back to the model before %s.') % done['undone']
                  if done['verified'] else
                  self.tr('Restored, but the model differs: %s') % '; '.join(
                      done['differences']))
        self.meshEdited.emit()

    def exportResult(self, path=None) -> dict:
        controller = self._controller()
        if controller is None or not self._last:
            return {}
        if path is None:
            # Plan 50 IP19: no nested event loop; exports once answered.
            result = []
            async_dialog.getSaveFileName(
                self, self.tr('Export remeshed surface'), '', 'STL (*.stl)',
                then=lambda chosen, _filter: chosen and result.append(
                    self.exportResult(with_stl_ending(chosen))))
            return result[0] if result else {}
        if not path:
            return {}
        try:
            done = cvt_remesh.export_surface(controller,
                                             self._last['run_id'], path)
        except Exception as error:                       # noqa: BLE001
            self._say(str(error))
            return {}
        self._say(self.tr('Written: %s') % done['path'])     # DP-9357
        return done

    # -- the viewport -------------------------------------------------------- #

    def _view(self):
        if self._plugin_view is None:
            widget = self._viewport()
            if widget is None:
                return None
            from foammesh.rendering.gmsh_plugin_view import GmshPluginView
            self._plugin_view = GmshPluginView(
                widget, changed=weak_slot(self._previewGone))
        return self._plugin_view

    def _previewGone(self) -> None:
        """The window took the surfaces off: the tick says so."""
        blocked = self._preview.blockSignals(True)
        self._preview.setChecked(False)
        self._preview.blockSignals(blocked)

    def _showPreview(self, on: bool) -> dict:
        view = self._view()
        controller = self._controller()
        if view is None or controller is None or not self._last:
            return {}
        if not on:
            for key in ('cvt:before', 'cvt:after'):
                view.hide(key)
            return {}
        try:
            shown = cvt_remesh.preview(controller, self._last['run_id'])
        except cvt_remesh.CvtRefusal as error:
            self._say(str(error))
            return {}
        out = {}
        for key, row in shown['rows'].items():
            path = row.get('host_path') or row['path']
            if Path(path).is_file():
                out[key] = view.show('cvt:' + key, path, row['name'],
                                     row.get('scale'))
        beside_each_other(view, 'cvt:before', 'cvt:after')   # DP-9325
        return out


def with_stl_ending(name: str) -> str:
    """DP-9357. A name typed without an ending gets ``.stl``."""
    return name if Path(name).suffix else name + '.stl'


def beside_each_other(view, before: str, after: str) -> None:
    """DP-9325. Move the *before* surface aside, so both can be seen: along
    the shortest side of the surface that has any length."""
    old = getattr(view, 'actor', lambda _key: None)(before)
    if old is None or view.actor(after) is None:
        return
    bounds = view.actor(after).GetBounds()
    sides = [bounds[2 * i + 1] - bounds[2 * i] for i in range(3)]
    longest = max(sides)
    if not longest > 0:
        return
    axis = min((i for i in range(3) if sides[i] > 1e-3 * longest),
               key=lambda i: sides[i])
    position = [0.0, 0.0, 0.0]
    position[axis] = -1.2 * sides[axis]
    old.SetPosition(*position)
    getattr(getattr(view, '_view', None), 'refresh', lambda: None)()


class CvtApi:
    """What the local API does on the open Remesh surface (CVT) panel (Plan
    48 PA3); registered on the case session, called by ``pa3_routes`` and by
    the ``gmsh.cvt.*`` routes so the panel shows a run made through the API as
    it shows one made with its own buttons."""

    def __init__(self, panel: CvtRemeshPanel):
        self._panel = panel

    @staticmethod
    def _gui(function, *args):
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread
        return on_gui_thread(function, *args)

    def adopt(self, report: dict) -> dict:
        """A run finished: the summary, the buttons and the note."""
        def run():
            self._panel._adopt(report)                    # noqa: SLF001
            return {'note': self._panel.note(),
                    'summary': self._panel.summaryRows()}
        return self._gui(run)

    def kept(self, done: dict) -> None:
        self._gui(self._panel.adoptKept, done)

    def undone(self, done: dict, can_undo: bool) -> None:
        self._gui(self._panel.adoptUndone, done, can_undo)

    def show(self, on: bool, run_id: str = '') -> dict:
        """Show or hide the before and after surfaces of a run."""
        def run():
            panel = self._panel
            if run_id and (panel._last or {}).get('run_id') != run_id:  # noqa: SLF001
                panel._last = {'run_id': run_id}          # noqa: SLF001
            if not panel._last:                           # noqa: SLF001
                raise ValueError('run a remesh first')
            panel._preview.setEnabled(True)               # noqa: SLF001
            blocked = panel._preview.blockSignals(True)   # noqa: SLF001
            try:
                panel._preview.setChecked(bool(on))       # noqa: SLF001
            finally:
                panel._preview.blockSignals(blocked)      # noqa: SLF001
            layers = panel._showPreview(bool(on))         # noqa: SLF001
            if on and not layers:
                raise ValueError(panel.note() or 'there is no viewport to '
                                 'show the surfaces in')
            return {'shown': bool(on), 'run_id': panel._last['run_id'],  # noqa: SLF001
                    'layers': sorted(layers)}
        return self._gui(run)
