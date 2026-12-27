"""The always-visible mesh verdict line at the foot of Region C.

Plan 26 WP3.1. Three properties are the reason this is its own widget rather
than a label the main window sets text on.

**It has three states and the third is mandatory.** ``dormant`` (no mesh),
``current`` (the mesh matches the configuration) and ``stale`` (the
configuration changed after meshing). A permanently visible "PASS" for a
superseded mesh is the same defect as a gate certifying layers that are not
there, and better placement does not excuse it -- so the stale state is not an
optional refinement, it is what makes the strip honest.

**It never signals with colour alone.** Good, Fair, Poor and Cannot be used
map to green, yellow, orange and red, which fails colour-blind users and the
project's own a11y sweep. Every state carries a text verdict and an icon glyph; colour is
reinforcement, and the accessible description repeats the whole line.

**One verdict, not a row of indicators.** Six live metrics is a dashboard, and
dashboards get ignored. The strip names the governing metric and its count, and
clicking it raises the Mesh quality tab where the rest lives.
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy)

from foammesh.core import display_unit
from foammesh.core.quality.attribution import attribute
from foammesh.core.quality.level import (
    GOOD, LEVEL_MARKS, LEVEL_STATUS, LEVEL_WORDS, UNCHECKED, level_word,
    with_level)
from foammesh.core.quality.phrasing import NO_MESH_YET, NOT_CHECKED_YET
from foammesh.core.quality.verdict import verdict_source
from foammesh.view.theming.metrics import GAP

#: Level -> (glyph, word, ``foammeshStatus`` role). The glyph and the word
#: carry the meaning; the role only picks a themed colour to reinforce it.
#: DP-7375. The level is judged once, in :mod:`core.quality.level`; R166's
#: rule stands, a mark means the same here as in the outline.
#: Roles rather than hex, so the strip follows the light/dark tokens and stays
#: inside the project's rule that theme_manager owns every colour.
_APPEARANCE = {
    level: (LEVEL_MARKS[level], word, LEVEL_STATUS[level])
    for level, word in LEVEL_WORDS.items()}
_DORMANT = ('○', 'no mesh yet', '')
#: DP-7218. The no-mesh line when the last run said why it made none.
_NOTE = ('✗', 'no mesh for this run', 'error')
#: R119. A verdict a human had to override to reach. The glyph is the one the
#: outline already uses for :class:`WorkflowRowState.WAIVED`, so the same
#: decision reads the same way in both places. R166 moved both off the
#: flag U+2691, which the application font does not carry, onto the
#: reference mark: an engineer wrote a note against this result. Measured symptom: after
#: **Accept anyway** on a failing sicn gate the strip painted
#: ``Quality limits: pass · quality: good`` and nothing said a gate had been
#: overridden. Its colour is the level's, which is never Good for a mesh
#: kept over a limit it missed.
_WAIVED = ('※', 'accepted', 'warning')
#: A superseded verdict is muted rather than coloured: it is no longer making
#: a claim about the mesh in front of the user.
_STALE_ROLE = ''


class _ElidedLabel(QLabel):
    """A label that gives up width before it gives up the row.

    Plan 44 MF6. The verdict now shares the console's one 28 px header row with
    the tabs and the filters, so a long line (``Quality limits: pass · quality:
    good · 0 / 120 000``) must be able to shrink. ``text()`` is always the full
    line (the accessible description and the tooltip repeat it); only the
    painting is cut, with an ellipsis, and only when it does not fit.
    """

    #: DP-9119. What stands in where the line would be cut to a few letters.
    short = ''
    #: The fewest characters of the line worth drawing.
    FEWEST = 12

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Preferred)

    def sizeHint(self) -> QSize:
        return QSize(self.fontMetrics().horizontalAdvance(self.text()) + 2,
                     super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return QSize(24, super().minimumSizeHint().height())

    def painted(self, room: int) -> str:
        """What is drawn in *room* px: the line, its start, or a short word."""
        text = self.text()
        if self.fontMetrics().horizontalAdvance(text) <= room:
            return text
        cut = self.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, room)
        if len(cut.rstrip(chr(0x2026))) >= self.FEWEST:
            return cut
        fits = self.fontMetrics().horizontalAdvance(self.short) <= room
        return self.short if fits else ''

    def paintEvent(self, event) -> None:
        room = self.contentsRect().width()
        shown = self.painted(room)
        if shown == self.text():
            super().paintEvent(event)
            return
        with QPainter(self) as painter:
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.setFont(self.font())
            painter.drawText(
                self.contentsRect(),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                shown)


class VerdictStrip(QFrame):
    """One line: verdict, governing metric, count. Always visible."""

    #: Emitted when the user clicks the strip. The window raises Mesh quality.
    activated = Signal()
    #: Plan 43 LY9. A failed check named the step to look at; carries its task
    #: id (``setup.preparation`` for the Preparation step).
    stepRequested = Signal(str)

    #: Tells the strip which engine the mesh belongs to. Set by the window.
    engineProvider = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('meshVerdictStrip')
        # Plan 44 MF6. A dot and one line, no frame: it sits in the console's
        # header row (and in the folded chip), not on a row of its own.
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAccessibleName('Mesh quality verdict')
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Preferred)
        self._state = 'dormant'
        self._verdict: dict = {}

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        self._glyph = QLabel(self)
        self._glyph.setObjectName('meshVerdictGlyph')
        self._text = _ElidedLabel(self)
        self._text.setObjectName('meshVerdictText')
        self._text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._details = QPushButton(self.tr('Details'), self)
        self._details.setObjectName('meshVerdictDetails')
        self._details.setFlat(True)
        # DP-186. The button paints `Details`; the name said nothing of
        # the sort, so `click Details` reached no control.
        self._details.setAccessibleDescription(
            self.tr('Open the Mesh quality tab.'))
        self._details.clicked.connect(self.activated.emit)
        self._openStep = QPushButton(self)
        self._openStep.setObjectName('meshVerdictOpenStep')
        self._openStep.setFlat(True)
        self._openStep.setVisible(False)
        self._openStep.clicked.connect(self._requestStep)
        self._hint: dict | None = None
        layout.addWidget(self._glyph)
        layout.addWidget(self._text, 1)
        layout.addWidget(self._openStep)
        layout.addWidget(self._details)
        self.clear()

    # -- state ------------------------------------------------------------- #

    @property
    def state(self) -> str:
        return self._state

    @property
    def verdict(self) -> dict:
        return dict(self._verdict)

    def clear(self, *, keep_note: bool = False) -> None:
        """No mesh has been produced in this session.

        DP-7218. *keep_note* keeps the line a run that made no mesh left
        (:meth:`show_run_note`): the redraw after the run clears the strip
        to say there is no mesh, which is the moment the reason matters.
        """
        if not keep_note:
            self._runNote = ''
        self._state = 'dormant'
        self._verdict = {}
        self._setHint(None)
        glyph, word, role = _DORMANT
        note = getattr(self, '_runNote', '')
        if note:
            self._render(_NOTE[0], note, _NOTE[2], note)
            self._details.setEnabled(False)
            return
        if self._meshShown:
            glyph, word, role = _APPEARANCE[UNCHECKED]
            self._render(glyph, self.tr(NOT_CHECKED_YET), role,
                         self.tr('Mesh quality: %s') % word)
            self._details.setEnabled(True)
            return
        # DP-107. The same sentence the Mesh quality tab a centimetre
        # below uses, because it is the same fact.
        self._render(glyph, self.tr(NO_MESH_YET), role,
                     self.tr('Mesh quality: %s') % word)
        self._details.setEnabled(False)

    #: DP-8697. Whether a mesh is loaded. The tab under this line goes by the
    #: same fact, so the two cannot say a different thing of one mesh.
    _meshShown = False

    def set_mesh_shown(self, shown: bool) -> None:
        """A mesh was loaded, or is gone."""
        changed, self._meshShown = self._meshShown != bool(shown), bool(shown)
        if changed and self._state == 'dormant':
            self.clear(keep_note=True)

    def show_run_note(self, text: str, *, over_verdict: bool = False) -> None:
        """DP-7218. Why the last run left no mesh, on the no-mesh line.

        MEASURED live on 1.1.16 (2018eeed, lanes FA and FC): a run refused
        with a box ("Gmsh did not run: ... a Param field needs FY", and the
        duct's folded periodic pair) left this line reading "No mesh has been
        produced in this case yet" once the box was closed. The status bar's
        messages go to the notification list and the run strip shows only
        in Run details, so this line beside the Console was the one place the
        user looked, and it did not say why. Shown only while there is no
        mesh: over a mesh, this line is that mesh's verdict.

        DP-7221. *over_verdict*: the verdict on the line is a candidate's
        the publisher refused (the duct's folded periodic pair), so the case
        has no mesh and the line says why, in that verdict's place.
        """
        self._runNote = ' '.join(str(text or '').split())
        if self._state == 'dormant' or over_verdict:
            self.clear(keep_note=True)

    def forget_run_note(self) -> None:
        """DP-7218. A new run, or another case: the old reason goes."""
        had = bool(getattr(self, '_runNote', ''))
        self._runNote = ''
        if had and self._state == 'dormant':
            self.clear()

    def run_note(self) -> str:
        return str(getattr(self, '_runNote', ''))

    def show_verdict(self, verdict: dict) -> None:
        """Display a fresh verdict for the mesh that was just produced."""
        self._runNote = ''
        verdict = dict(verdict or {})
        self._verdict = verdict if verdict.get('level') else with_level(verdict)
        self._state = 'current'
        self._details.setEnabled(True)
        # D9/F14. The strip showed the bare word `pass` and the Mesh quality
        # tab immediately beneath it showed the same verdict as a sentence, so
        # one judgement was stated twice -- and neither said *what* had been
        # judged, while the outline row for the same mesh carried checkMesh's
        # warning. This line is the whole verdict, and it names its scope.
        glyph, _word, role = self._appearance()
        self._render(glyph, self.scopedSummary(), role, self.scopedSummary())
        engine = ''
        provider = self.engineProvider
        if callable(provider):
            try:
                engine = str(provider() or '')
            except Exception:                                # noqa: BLE001
                engine = ''
        self._setHint(attribute(self._verdict, engine))

    @property
    def hint(self) -> dict | None:
        """The step a failed verdict points at, or ``None`` (Plan 43 LY9)."""
        return dict(self._hint) if self._hint else None

    def _setHint(self, hint) -> None:
        self._hint = hint
        if not hint:
            self._openStep.setVisible(False)
            return
        first = hint['steps'][0]
        self._openStep.setText(str(self.tr('Open {0}')).format(first['label']))
        self._openStep.setToolTip(hint['sentence'])
        self._openStep.setAccessibleDescription(hint['sentence'])
        self._openStep.setVisible(True)
        self._sayWhole(hint['sentence'])

    def _sayWhole(self, more: str) -> None:
        """DP-8199. The line is cut where it has no room, so its tooltip has
        all of it, then *more* (the reason, or the step to look at): these
        stood there in its place, and the end of the line was nowhere."""
        line, more = self._text.text(), display_unit.in_text(more)
        self._text.setToolTip(
            line if not more or more in line else line + '\n' + more)

    def _requestStep(self) -> None:
        if self._hint and self._hint.get('steps'):
            self.stepRequested.emit(self._hint['steps'][0]['task_id'])

    def scopedSummary(self) -> str:
        """The verdict line, prefixed with who produced it.

        DP-761. ``Quality limits:`` stood for the Gmsh element gate, checkMesh
        and the SU2 readiness check alike; the line now names which one.
        """
        if not self._verdict:
            return self.summary()
        return '{0}: {1}'.format(verdict_source(self._verdict), self.summary())

    def mark_stale(self, reason: str = '') -> None:
        """This verdict describes a superseded mesh.

        Greying without saying why would be worse than leaving the figures
        alone, so the line states that it is superseded rather than only
        looking dim. ``reason`` is parameterised because there are two ways to
        get here and they are not the same fact: the settings moved on after
        the mesh was made, or a stored check was run against a *different*
        mesh than the one now loaded. Reporting the first when the second is
        true would send a user to re-check settings that are fine.
        """
        if self._state == 'dormant':
            return
        self._state = 'stale'
        self._setHint(None)
        glyph, _word, _role = self._appearance()
        text = (reason or self.tr('Superseded — settings changed since this '
                                  'mesh')) + ': ' + self.summary()
        self._render(glyph, text, _STALE_ROLE, text)

    # -- rendering --------------------------------------------------------- #

    def summary(self) -> str:
        """The level and the one thing that matters most, as one line.

        DP-7375. checkMesh's own tally (DP-542) no longer stands here when it
        lowers nothing: it is in the tab's details and in the report.
        """
        if not self._verdict:
            return str(self.tr(
                NOT_CHECKED_YET if self._meshShown else NO_MESH_YET))
        level = str(self._verdict.get('level') or '')
        word = str(self.tr(level_word(level)))
        if self._verdict.get('waived'):
            # R119. The word says the decision *and* what was overridden. A
            # line reading only "accepted" would have moved the failure out of
            # sight again rather than into view.
            word = str(self.tr('{0}, accepted by {1}')).format(
                word, str(self._verdict.get('waiver_actor')
                          or self.tr('an engineer')))
        parts = [word]
        short = str(self._verdict.get('levelShort') or '')
        missed = self._verdict.get('notChecked')
        if missed:                                              # DP-8424
            parts.append(str(self.tr('not all checked, too little memory')))
        if short:
            parts.append(short)
        elif missed:
            pass
        elif level == GOOD:
            parts.append(str(self.tr('ready to use')))
        # DP-2635 and DP-664. A region meshed too thin and layers that were
        # not grown are what checkMesh cannot see, so they are always said.
        for key in ('thinLine', 'layerLine'):
            line = str(self._verdict.get(key) or '')
            if line and line not in parts:
                parts.append(line)
        return ' · '.join(parts)

    def _appearance(self):
        level = str(self._verdict.get('level') or '')
        glyph, word, role = _APPEARANCE.get(level, _DORMANT)
        if self._verdict.get('waived'):
            return _WAIVED[0], word, role
        return glyph, word, role

    def _render(self, glyph: str, text: str, role: str,
                accessible: str) -> None:
        text = display_unit.in_text(text)
        accessible = display_unit.in_text(accessible)
        self._glyph.setText(glyph)
        level = str(self._verdict.get('level') or '')
        self._text.short = (str(self.tr(level_word(level)))
                            if level and self._state != 'dormant' else '')
        self._text.setText(text)
        # Colour is reinforcement only: the glyph and the word above already
        # carry the verdict, and the accessible description repeats the line in
        # full for a reader that renders neither. The colour itself comes from
        # the theme's status tokens, through the same `foammeshStatus` property
        # every other status label uses -- so it follows light and dark, and no
        # hex lives outside theme_manager.
        for label in (self._glyph, self._text):
            label.setProperty('foammeshStatus', role or None)
            label.setProperty('foammeshTone', None if role else 'muted')
            style = label.style()
            style.unpolish(label)
            style.polish(label)
        self.setAccessibleDescription(accessible)
        self._sayWhole(self._verdict.get('reason') or accessible)
