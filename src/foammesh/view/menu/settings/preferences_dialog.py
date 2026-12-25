"""Settings > Preferences: the application-wide choices in one dialog.

DP-759 (gui review 0925, top-bar-and-settings P1 item 12). The Settings menu
used to offer only the theme, while the OpenFOAM runtime, the diagnostic
budget and the geometry qualification mode had setters nothing called. Each
page here reads its current value from ``AppSettings`` and writes it back
through the same setter the rest of the application reads from, so nothing
new is stored and nothing is read from a second place.

Appearance (Plan 40 UXE3): UI scale and the HiDPI rounding policy are read
before the application is built, so they apply at the next start; density and
font apply at once.

Dialog review 2026-12-04: the drop-downs are capped at 240 px (DP-6607), the
graphics status is one labelled line each, the colour scale has one *Set as my
standard* button and a *Reset* menu, the WSL distribution is an editable list
of the installed distributions (DP-6608), and Diagnostics, Geometry
qualification and Connections share one tab, *Checks and connections*
(DP-6609).  Every preference still reads and writes the same setting.

Plan 56: the OpenFOAM runtime page is the solver environment
(``core/solver_environment.py``): the WSL machine FoamMesh uses or finds
itself, its user, the bashrc, the Python that imports Gmsh and the most cores
Auto may take. *Validate* looks at what the fields say and stores nothing. A
field that a start-up variable or a host program fixed is shown, greyed, with
who set it, and is never written to the stored settings.
"""
from __future__ import annotations

import threading

import posixpath

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel,
    QLineEdit, QMenu, QPushButton, QTabWidget, QToolButton, QVBoxLayout,
    QWidget,
)

from foammesh.view.widget_factory import make
from widgets import async_message_box as messages
from foammesh.core.geometry.diagnostics.budget import BudgetPolicy
from foammesh.core import solver_environment
from foammesh.core.jobs import stage_snapshots
from foammesh.core.naming import humanise_option
from foammesh.core.quality.qualification import QualificationMode
from foammesh.view.theming import appearance
from foammesh.view.theming.metrics import (
    CompactDoubleSpinBox, CompactSpinBox, unit_cell,
)
from foammesh.view.theming.theme_manager import ThemeMode
from foammesh.view.main_window import settings_follower
from foammesh.view.widgets.enable_in_place import enable_in_place
from foammesh.view.widgets.info_hint import InfoHint, with_hint

_BUDGET_LABELS = {
    BudgetPolicy.ABORT: 'Stop the check',
    BudgetPolicy.WARN_ONLY: 'Warn and let it finish',
    BudgetPolicy.NEVER_LIMIT: 'No time limit',
}
_BUDGET_NOTES = {
    BudgetPolicy.ABORT: 'A surface check that runs past the limit stops and is reported as not evaluated.',
    BudgetPolicy.WARN_ONLY: 'A surface check that runs past the limit is reported, then allowed to finish.',
    BudgetPolicy.NEVER_LIMIT: 'Surface checks run for as long as they take.',
}
_HIDPI_LABELS = {
    'pass_through': 'Exact (default)',
    'round': 'Round to the nearest whole number',
    'round_prefer_floor': 'Round, halves down',
    'ceil': 'Always round up',
    'floor': 'Always round down',
}
_MODE_NOTES = {
    QualificationMode.REPORT_ONLY: 'Geometry checks are run and reported, and block nothing.',
    QualificationMode.ENFORCING: 'A failing geometry check can stop a meshing run or an export.',
}


#: DP-6607. A drop-down is as wide as its choices need, at most this.
COMBO_MAX_WIDTH = 240
#: DP-6607. The graphics status lines, by the label each is shown under.
_GPU_LABELS = (
    ('Graphics in use: ', 'In use'),
    ('Graphics adapters: ', 'Adapters'),
    ('Use the dedicated GPU when available: ', 'Preference'),
)
#: DP-6607. The dialog is no taller than this unless a tab needs it.
PREFERRED_HEIGHT = 560


def gpu_status_text(lines) -> str:
    """DP-6607. The graphics diagnostics as labelled lines (In use,
    Adapters, Preference); any other line is kept as it is."""
    out = []
    for line in lines:
        line = str(line)
        for prefix, label in _GPU_LABELS:
            if line.startswith(prefix):
                line = '{0}: {1}'.format(label, line[len(prefix):])
                break
        out.append(line)
    return '\n'.join(out)


def bashrc_problem(path: str) -> str:
    """DP-6608. What is wrong with a bashrc path, without asking WSL: it
    must be an absolute Linux path to a file."""
    text = str(path or '').strip()
    if not text:
        return 'Enter the path of the OpenFOAM 13 bashrc.'
    if '\\' in text or (len(text) > 1 and text[1] == ':'):
        return 'This is a path inside WSL, such as /opt/openfoam13/etc/bashrc, not a Windows path.'
    if not text.startswith('/'):
        return 'Start the path with /, for example /opt/openfoam13/etc/bashrc.'
    if text.endswith('/') or not posixpath.basename(text):
        return 'The path names a folder; name the bashrc file in it.'
    return ''


class _DistroCombo(QComboBox):
    """DP-6608. The WSL distribution: an editable list of the installed
    distributions.  ``text`` / ``setText`` are the line edit's, so every
    caller that read or wrote the old text box still does."""

    def __init__(self, text: str = '', parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setText(text)

    def text(self) -> str:
        return self.currentText()

    def setText(self, text: str) -> None:
        text = str(text)
        index = self.findText(text, Qt.MatchFlag.MatchFixedString
                              | Qt.MatchFlag.MatchCaseSensitive)
        if index >= 0:
            self.setCurrentIndex(index)
        self.setEditText(text)

    def setChoices(self, names) -> None:
        """Offer *names*; what is typed stays."""
        kept = self.currentText()
        self.blockSignals(True)
        try:
            self.clear()
            for name in names:
                if self.findText(str(name)) < 0:
                    self.addItem(str(name))
        finally:
            self.blockSignals(False)
        self.setText(kept)

    def choices(self) -> list:
        return [self.itemText(i) for i in range(self.count())]


#: What the GiB boxes accept (UF5): a quota below 1 GiB keeps next to
#: nothing, and a reserve above 1 TiB would refuse every copy on most disks.
QUOTA_RANGE_GIB = (1.0, 100000.0)
RESERVE_RANGE_GIB = (0.0, 1024.0)


def _note(text: str = '') -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setProperty('foammeshTone', 'muted')
    return label


class _PreferenceButtons(QWidget):
    """The dialog's button row: Cancel, Apply, OK, flush to the right."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('preferencesButtons')
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        self.cancel = QPushButton(self.tr('Cancel'), self)
        self.apply = QPushButton(self.tr('Apply'), self)
        self.ok = QPushButton(self.tr('OK'), self)
        self.ok.setDefault(True)
        self.ok.setProperty('foammeshRole', 'primary')
        for button in (self.cancel, self.apply, self.ok):
            row.addWidget(button)

    def buttons(self):
        return [self.cancel, self.apply, self.ok]

    def button(self, which):
        """The button a ``QDialogButtonBox.StandardButton`` names."""
        names = {QDialogButtonBox.StandardButton.Ok: self.ok,
                 QDialogButtonBox.StandardButton.Cancel: self.cancel,
                 QDialogButtonBox.StandardButton.Apply: self.apply}
        return names.get(which)


class PreferencesDialog(QDialog):
    """One page per preference; OK and Apply write, Cancel leaves them."""

    #: A search for the WSL runtime finished (a DetectedRuntime, or None).
    runtimeFound = Signal(object)
    #: DP-6608. The installed WSL distributions were listed.
    distributionsListed = Signal(list)
    #: Plan 56. Validate answered: the document, or the text of a failure.
    validated = Signal(object)

    def __init__(self, parent=None, *, settings, themeManager,
                 applyRuntime=None, findRuntime=None, privacy=None,
                 listDistributions=None, searchRuntime=None,
                 validateRuntime=None):
        super().__init__(parent)
        self.setObjectName('preferencesDialog')
        self.setWindowTitle(self.tr('Preferences'))
        self._settings = settings
        self._themes = themeManager
        self._applyRuntime = applyRuntime
        self._findRuntime = findRuntime
        #: Plan 56. Called instead of *applyRuntime* when the machine is to be
        #: found again; and what Validate asks (off the GUI thread).
        self._searchRuntime = searchRuntime or applyRuntime
        self._validateRuntime = validateRuntime
        self.validated.connect(self._showValidated)
        self.runtimeFound.connect(self._showFoundRuntime)
        self.distributionsListed.connect(self._showDistributions)
        # DP-6608. The distributions are listed with the app's own WSL
        # discovery (``wsl --list --quiet``: it starts nothing).
        if listDistributions is None and findRuntime is not None:
            from foammesh.core.openfoam_runtime import detect
            listDistributions = detect.list_distributions
        self._listDistributions = listDistributions
        # DP-7791. What is shown is what is stored now: another window may
        # have written the settings since this one read them.
        self._reread()
        self._runtime = self._readRuntime()
        #: Plan 44 MF26. The page forms, laid on the 78 px label column.
        self._forms: list[QFormLayout] = []

        self.pages = QTabWidget(self)
        self.pages.setObjectName('preferencesPages')
        self.pages.addTab(self._appearancePage(), self.tr('Appearance'))
        self.colourScale = None
        if hasattr(self._settings, 'getColourStandard'):
            self.pages.addTab(self._colourScalePage(), self.tr('Colour scale'))
        self._runtimeIndex = self.pages.addTab(
            self._runtimePage(), self.tr('OpenFOAM runtime'))
        # DP-6609. Three short pages in one tab, a titled group each.
        self.pages.addTab(self._checksPage(), self.tr('Checks and connections'))
        if privacy is not None:
            self.pages.addTab(self._privacyPage(privacy), self.tr('Privacy'))

        self.problem = QLabel(self)
        self.problem.setObjectName('preferencesProblem')
        self.problem.setWordWrap(True)
        self.problem.setProperty('foammeshStatus', 'error')
        self.problem.hide()

        # D1 (DP-2662). Secondary then primary, on the right: Cancel, Apply,
        # OK. A button box lays Apply out ahead of Cancel in the sheet's order,
        # so the row is built here, in the order it is read.
        self.buttons = _PreferenceButtons(self)
        self.buttons.cancel.clicked.connect(self.reject)
        self.buttons.apply.clicked.connect(self.apply)
        self.buttons.ok.clicked.connect(self.accept)
        self._checkBashrc()

        # Every page's tab stays in sight; none hides behind scroll arrows.
        self.setMinimumWidth(self.pages.tabBar().sizeHint().width() + 48)
        layout = QVBoxLayout(self)
        layout.addWidget(self.pages)
        layout.addWidget(self.problem)
        layout.addWidget(self.buttons)
        # Plan 44 MF26. The sheet look: a caps title, the 78 px label column
        # on every page and the buttons on the right, secondary then OK.
        self.sheetTitle = messages.makeSheet(self, self.windowTitle())
        for form in self._forms:
            messages.labelGrid(form)
        # DP-6607. A drop-down is as wide as its choices, no wider than 240 px.
        for combo in self.findChildren(QComboBox):
            if combo is not self.distroEdit:
                combo.setMaximumWidth(COMBO_MAX_WIDTH)
        self.distroEdit.setMaximumWidth(COMBO_MAX_WIDTH + 80)
        # DP-6607. The height follows the tallest tab, about 560 px.
        hint = self.sizeHint()
        self.resize(hint.width(), max(min(hint.height(), PREFERRED_HEIGHT),
                                      self.minimumSizeHint().height()))
        #: DP-7791. What the pages show before anything is picked; OK writes
        #: what differs from it and nothing else.
        self._shown = self._choices()
        self._startListing()

    def _form(self, page) -> QFormLayout:
        form = QFormLayout(page)
        self._forms.append(form)
        return form

    def _reread(self) -> None:
        """DP-7791. Take in what another window has stored since."""
        reread = getattr(self._settings, 'storedValues', None)
        if callable(reread):
            reread()

    def _choices(self) -> dict:
        """DP-7791. What the pages say now, by preference."""
        return {
            'theme': self.themeCombo.currentData(),
            'scale': float(self.scaleCombo.currentData()),
            'hidpi': self.hidpiCombo.currentData(),
            'density': self.densityCombo.currentData(),
            'font': self.fontCombo.currentData(),
            'label_font': self.labelFontCombo.currentData(),
            'label_size': self.labelSizeCombo.currentData(),
            'gpu': self.useDedicatedGpu.isChecked(),
            'colour': (None if self.colourScale is None
                       else self.colourScale.value()),
            'budget': self.budgetPolicy.currentData(),
            'budget_seconds': float(self.budgetSeconds.value()),
            'qualification': self.qualificationMode.currentData(),
            'local_api': self.localApi.isChecked(),
        }

    def _picked(self, name: str) -> bool:
        """Whether *name* differs from what this dialog showed (DP-7791)."""
        return self._choices()[name] != self._shown[name]

    def _onThemePicked(self, _index) -> None:
        self._themePicked = True

    # Pages ----------------------------------------------------------------
    def _appearancePage(self) -> QWidget:
        page = QWidget()
        form = self._form(page)
        self.themeCombo = QComboBox(page)
        self.themeCombo.setObjectName('preferencesTheme')
        for mode in (ThemeMode.SYSTEM, ThemeMode.LIGHT, ThemeMode.DARK):
            self.themeCombo.addItem(humanise_option(mode.value), mode.value)
        self.themeCombo.setCurrentIndex(
            self.themeCombo.findData(ThemeMode(self._themes.mode).value))
        # 2026-12-15 GUI audit: what System means is an explanation; it is
        # the (i) beside the choice, not a line under it.
        self._themeHint = InfoHint(self.tr(
            'System follows the light or dark setting of the desktop.'), page)
        self._themeHint.setObjectName('preferencesThemeHint')
        form.addRow(self.tr('Theme'), with_hint(
            self.themeCombo, self._themeHint, page, stretch=False))
        # DP-6971. Started from Erevnaa_AI, FoamMesh shows its theme for this
        # run; the combo keeps the user's own saved choice, and picking one
        # in it ends the following.
        self._themePicked = False
        self.themeCombo.activated.connect(self._onThemePicked)
        self.hostThemeNote = QLabel(self.tr("Following Erevnaa_AI's theme"), page)
        self.hostThemeNote.setObjectName('preferencesHostThemeNote')
        self.hostThemeNote.setWordWrap(True)
        self.hostThemeNote.setProperty('foammeshTone', 'muted')
        if getattr(self._themes, 'host', None) is not None:
            form.addRow(self.hostThemeNote)
        else:
            self.hostThemeNote.hide()

        stored = appearance.Appearance.from_settings(self._settings)
        self.scaleCombo = QComboBox(page)
        self.scaleCombo.setObjectName('preferencesScale')
        steps = list(appearance.SCALE_STEPS)
        if stored.scale not in steps:
            steps = sorted(steps + [stored.scale])
        for step in steps:
            self.scaleCombo.addItem(f'{appearance.scale_percent(step)} %', step)
        self.scaleCombo.setCurrentIndex(self.scaleCombo.findData(stored.scale))
        form.addRow(self.tr('Interface scale'), self.scaleCombo)

        self.hidpiCombo = QComboBox(page)
        self.hidpiCombo.setObjectName('preferencesHiDpiPolicy')
        for policy in appearance.HIDPI_POLICIES:
            self.hidpiCombo.addItem(self.tr(_HIDPI_LABELS[policy]), policy)
        self.hidpiCombo.setCurrentIndex(self.hidpiCombo.findData(stored.hidpi))
        self.hidpiCombo.setToolTip(self.tr(
            'How a display scale such as 125 % or 150 % is turned into whole '
            'pixels. Leave it unless text looks blurred or uneven.'))
        self._restartNote = InfoHint(self.tr(
            'The scale and display scaling apply the next time FoamMesh starts.'),
            page)
        self._restartNote.setObjectName('preferencesRestartHint')
        form.addRow(self.tr('Display scaling'), with_hint(
            self.hidpiCombo, self._restartNote, page, stretch=False))

        self.densityCombo = QComboBox(page)
        self.densityCombo.setObjectName('preferencesDensity')
        self.densityCombo.addItem(self.tr('Comfortable'), appearance.DENSITY_COMFORTABLE)
        self.densityCombo.addItem(self.tr('Compact'), appearance.DENSITY_COMPACT)
        self.densityCombo.setCurrentIndex(self.densityCombo.findData(stored.density))
        form.addRow(self.tr('Density'), self.densityCombo)

        self.fontCombo = QComboBox(page)
        self.fontCombo.setObjectName('preferencesFont')
        self.fontCombo.addItem(self.tr('Pretendard'), appearance.FONT_PRETENDARD)
        self.fontCombo.addItem(self.tr('System font'), appearance.FONT_SYSTEM)
        self.fontCombo.setCurrentIndex(self.fontCombo.findData(stored.font))
        form.addRow(self.tr('Font'), self.fontCombo)

        # Plan 43 LY15. The font and size of the labels on the model (legend,
        # worst values, cell tag, caption); part of the colour standard and
        # separate from the UI font above.
        from foammesh.rendering import label_style
        labels = label_style.load()
        self.labelFontCombo = make(QComboBox, page)
        self.labelFontCombo.setObjectName('preferencesLabelFont')
        for key, text in label_style.FONTS.items():
            self.labelFontCombo.addItem(text, key)
        self.labelFontCombo.setCurrentIndex(self.labelFontCombo.findData(labels.font))
        self.labelFontCombo.setToolTip(self.tr(
            'The font of the legend, the numbers on the model, the cell tag '
            'and the caption, and of the pictures saved from them'))
        form.addRow(self.tr('Labels font'), self.labelFontCombo)
        self.labelSizeCombo = make(QComboBox, page)
        self.labelSizeCombo.setObjectName('preferencesLabelSize')
        for key, (text, _factor) in label_style.SIZES.items():
            self.labelSizeCombo.addItem(self.tr(text), key)
        self.labelSizeCombo.setCurrentIndex(self.labelSizeCombo.findData(labels.size))
        form.addRow(self.tr('Labels size'), self.labelSizeCombo)

        # GPUPREF. The viewport's graphics card; applied at the next start.
        from foammesh.rendering import gpu_preference
        self.useDedicatedGpu = QCheckBox(
            self.tr('Use the dedicated (high-performance) GPU when available'),
            page)
        self.useDedicatedGpu.setObjectName('preferencesUseDedicatedGpu')
        self.useDedicatedGpu.setChecked(bool(self._settings.getUseDedicatedGpu()))
        self.useDedicatedGpu.setToolTip(self.tr(
            'On a PC with a dedicated graphics card (NVIDIA, AMD, Intel Arc) '
            'and integrated graphics, the viewport is drawn by the dedicated '
            'card. If that does not work FoamMesh uses the integrated '
            'graphics. A per-app choice you made in Windows is never '
            'overwritten.'))
        # 2026-12-15 GUI audit: the line under the switch says what draws the
        # viewport now; the adapters and the reason for the choice are the
        # (i) beside the switch.
        self.gpuDetail = InfoHint('', page)
        self.gpuDetail.setObjectName('preferencesGpuDetail')
        form.addRow(with_hint(self.useDedicatedGpu, self.gpuDetail, page,
                              stretch=False))
        self.gpuNote = _note()
        self.gpuNote.setObjectName('preferencesGpuNote')
        try:
            # DP-6607. One labelled line each: In use, Adapters, Preference.
            full = gpu_status_text(
                gpu_preference.diagnostic_lines(self._settings))
            self.gpuDetail.setText(full)
            self.gpuNote.setText(full.split('\n', 1)[0])
        except Exception:                               # noqa: BLE001
            pass
        form.addRow(self.gpuNote)
        self.useDedicatedGpu.toggled.connect(self._gpuChanged)

        return page

    def _colourScalePage(self) -> QWidget:
        """Plan 43 LY12. The colour standard every continuous field is painted
        with. A draft here; saved with OK/Apply.

        DP-6589 (user decision 2026-12-04): a page of its own. Under the
        Appearance rows it made that page 924 px tall and the dialog taller
        than a 1,080 px screen has free.
        """
        from foammesh.view.display_control.colour_scale_panel import (
            ColourScalePanel)
        page = QWidget()
        form = self._form(page)
        # Plan 44 MF26: a caps section title, not a grey note.
        self.colourScaleTitle = messages.sectionTitle(self.tr('Colour scale'), page)
        form.addRow(self.colourScaleTitle)
        self.colourScale = ColourScalePanel(
            page, settings=self._settings, live=False)
        form.addRow(self.colourScale)
        # DP-6607. One button and a Reset menu in place of the three stacked
        # buttons; each runs what the button it replaces ran.
        self.colourScale.actionsBox.hide()
        row = QHBoxLayout()
        self.colourSetStandard = QPushButton(self.tr('Set as my standard'), page)
        self.colourSetStandard.setObjectName('preferencesColourSetStandard')
        self.colourSetStandard.setToolTip(self.tr(
            'Keep this scale as the one every view opens with (saved with OK)'))
        self.colourSetStandard.clicked.connect(
            lambda _c=False: self.colourScale.makeStandard.click())
        self.colourReset = QToolButton(page)
        self.colourReset.setObjectName('preferencesColourReset')
        self.colourReset.setText(self.tr('Reset'))
        self.colourReset.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.colourReset)
        self.colourResetMine = menu.addAction(self.tr('Back to my standard'))
        self.colourResetMine.setObjectName('preferencesColourResetMine')
        self.colourResetMine.triggered.connect(self.resetColourToMine)
        self.colourResetApp = menu.addAction(
            self.tr('The app standard, the rainbow scale'))
        self.colourResetApp.setObjectName('preferencesColourResetApp')
        self.colourResetApp.triggered.connect(self.resetColourToApp)
        self.colourReset.setMenu(menu)
        row.addWidget(self.colourSetStandard)
        row.addWidget(self.colourReset)
        row.addStretch(1)
        form.addRow(row)
        return page

    def resetColourToMine(self, *_args) -> None:
        """Reset > Back to my standard: what *Go back to the standard* does,
        on the draft (Preferences saves with OK): show the stored standard."""
        panel = self.colourScale
        if panel is None:
            return
        if panel.goBack.isEnabled():
            panel.goBack.click()
            return
        from foammesh.support import colour_standard
        standard = colour_standard.saved(self._settings)
        panel._show(standard)
        panel.changed.emit(standard)

    def resetColourToApp(self, *_args) -> None:
        """Reset > The app standard: the rainbow scale, on the draft.

        The panel here is not live, so its own *App standard* button writes
        nothing; the draft shows the app standard and OK saves it (it clears
        the stored standard, as the button does in the live panel)."""
        panel = self.colourScale
        if panel is None:
            return
        from foammesh.support import colour_standard
        panel._show(colour_standard.APP_STANDARD)
        panel.changed.emit(colour_standard.APP_STANDARD)

    def _gpuChanged(self, checked) -> None:
        if bool(checked) != bool(self._settings.getUseDedicatedGpu()):
            self.gpuNote.setText(self.tr(
                'The graphics choice takes effect after restart.'))

    def _readRuntime(self) -> dict:
        """What the runtime page shows: the stored runtime, with the solver
        environment as it counts in this session put over it."""
        runtime = dict(self._settings.getOpenFoamRuntime())
        #: Plan 56. False on an embedder's settings, which have none of it.
        self._hasEnvironment = hasattr(self._settings, 'updateSolverEnvironment')
        now = solver_environment.values(self._settings)
        self._native = self._hasEnvironment and now['exec_mode'] == 'native'
        self._fixed = (solver_environment.fixed_keys()
                       if self._hasEnvironment else {})
        if self._native:
            runtime['bashrc'] = now['bashrc']       # empty: OpenFOAM on PATH
        elif self._hasEnvironment:
            in_use = solver_environment.resolve(now)
            runtime.update(wsl_distro=in_use.distribution,
                           wsl_user=in_use.user, bashrc=in_use.bashrc)
        self._environment = {key: now[key]
                             for key in ('wsl_mode', 'gmsh', 'max_cores')}
        return runtime

    def _fixedText(self) -> str:
        """Who fixed which field, or ''."""
        names = {
            'wsl_mode': self.tr('WSL machine'),
            'wsl_distro': self.tr('WSL distribution'),
            'wsl_user': self.tr('WSL user'),
            'bashrc': self.tr('OpenFOAM 13 bashrc'),
            'gmsh': self.tr('Gmsh Python'),
            'max_cores': self.tr('Most cores for Auto'),
        }
        if self._native:
            for key in ('wsl_mode', 'wsl_distro', 'wsl_user'):
                names.pop(key)
        by: dict = {}
        for key, who in self._fixed.items():
            if key in names:
                by.setdefault(who, []).append(names[key])
        return '\n'.join(
            self.tr('Set by {0}: {1}. Used until FoamMesh closes; the stored '
                    'settings stay as they are.').format(who, ', '.join(keys))
            for who, keys in by.items())

    def _runtimePage(self) -> QWidget:
        page = QWidget()
        form = self._form(page)
        runtime = self._runtime
        self.fixedNote = _note(self._fixedText())
        self.fixedNote.setObjectName('preferencesRuntimeSetBy')
        self.fixedNote.setVisible(bool(self.fixedNote.text()))
        form.addRow(self.fixedNote)
        self.machineMode = QComboBox(page)
        self.machineMode.setObjectName('preferencesWslMode')
        self.machineMode.addItem(self.tr('Found by FoamMesh'), 'auto')
        self.machineMode.addItem(self.tr('The one named here'), 'existing')
        self.machineMode.setCurrentIndex(
            max(self.machineMode.findData(self._environment['wsl_mode']), 0))
        self.machineMode.setToolTip(self.tr(
            'Found by FoamMesh: it looks through WSL for OpenFOAM 13 and Gmsh '
            'and keeps what it finds. The one named here: it uses that '
            'distribution and looks at no other.'))
        self.distroEdit = _DistroCombo(str(runtime['wsl_distro']), page)
        self.distroEdit.setObjectName('preferencesWslDistro')
        self.distroEdit.setToolTip(self.tr(
            'The WSL distribution that holds OpenFOAM 13. Pick one that is '
            'installed, or type its name.'))
        self.userEdit = QLineEdit(str(runtime['wsl_user']), page)
        self.userEdit.setObjectName('preferencesWslUser')
        self.bashrcEdit = QLineEdit(str(runtime['bashrc']), page)
        self.bashrcEdit.setObjectName('preferencesBashrc')
        # DP-6608. The path is checked as it is typed (no WSL call).
        self.bashrcNote = _note()
        self.bashrcNote.setObjectName('preferencesBashrcNote')
        self.bashrcNote.setProperty('foammeshTone', 'danger')
        self.bashrcEdit.textChanged.connect(self._checkBashrc)
        self.gmshEdit = QLineEdit(str(self._environment['gmsh']), page)
        self.gmshEdit.setObjectName('preferencesGmshPython')
        self.gmshEdit.setPlaceholderText(solver_environment.DEFAULT_PYTHON)
        self.gmshEdit.setToolTip(self.tr(
            'The Python that imports Gmsh, in the same place as OpenFOAM: a '
            'command such as python3, or a full Linux path. Empty: python3.'))
        self.maxCores = CompactSpinBox(page)
        self.maxCores.setObjectName('preferencesMaxCores')
        self.maxCores.setRange(0, 4096)
        self.maxCores.setSpecialValueText(self.tr('No limit'))
        self.maxCores.setToolTip(self.tr(
            'Auto takes the physical cores less one, and no more than this, '
            'for snappyHexMesh and Gmsh alike. A count typed on the Meshing '
            'resources page is not limited.'))
        self.maxCores.setValue(int(self._environment['max_cores'] or 0))
        self.stageTimeout = CompactSpinBox(page)
        self.stageTimeout.setObjectName('preferencesStageTimeout')
        # Plan 37 #7. 0 is no limit at all; every guided stage press reads
        # this value, and so does the whole-pipeline run.
        self.stageTimeout.setRange(0, 7 * 24 * 3600)
        self.stageTimeout.setSpecialValueText(self.tr('No limit'))
        self.stageTimeout.setToolTip(self.tr(
            'How long one meshing stage may run before it is stopped. '
            '0 means no limit.'))
        self.stageTimeout.setValue(int(runtime['stage_timeout']))
        if self._hasEnvironment and not self._native:
            form.addRow(self.tr('WSL machine'), self.machineMode)
        else:
            self.machineMode.hide()
        if self._native:
            # Linux: no WSL here. Nothing to pick, so nothing is shown.
            self.distroEdit.hide()
            self.userEdit.hide()
            self.bashrcEdit.setPlaceholderText(self.tr('OpenFOAM on PATH'))
        else:
            form.addRow(self.tr('WSL distribution'), self.distroEdit)
            form.addRow(self.tr('WSL user'), self.userEdit)
        form.addRow(self.tr('OpenFOAM 13 bashrc'), self.bashrcEdit)
        form.addRow('', self.bashrcNote)
        self._checkBashrc()
        if self._hasEnvironment:
            form.addRow(self.tr('Gmsh Python'), self.gmshEdit)
            form.addRow(self.tr('Most cores for Auto'), self.maxCores)
        else:
            self.gmshEdit.hide()
            self.maxCores.hide()
        for key, widget in self._environmentFields().items():
            if key in self._fixed:
                widget.setEnabled(False)
                widget.setToolTip(self.tr('Set by {0}.').format(
                    self._fixed[key]))
        # Naming another machine, or another user, means that one.
        self.distroEdit.editTextChanged.connect(self._namedAMachine)
        self.userEdit.textChanged.connect(self._namedAMachine)
        self.machineMode.activated.connect(self._pickedMode)
        form.addRow(self.tr('Stage time limit'), unit_cell(self.stageTimeout, 's', page))
        self._diskRows(page, form)
        self.validateButton = QPushButton(self.tr('Validate'), page)
        self.validateButton.setObjectName('preferencesValidateRuntime')
        self.validateButton.setToolTip(self.tr(
            'Look for the OpenFOAM 13 utilities and Gmsh where these fields '
            'point. Nothing is stored.'))
        self.validateButton.clicked.connect(self.validateRuntime)
        self.validateNote = _note()
        self.validateNote.setObjectName('preferencesValidateRuntimeNote')
        if self._validateRuntime is not None:
            form.addRow(self.validateButton, self.validateNote)
        else:
            self.validateButton.hide()
            self.validateNote.hide()
        # Plan 56. A host that looks after the environment says which machine
        # it is, and Linux has no WSL to look through.
        if self._findRuntime is not None and not self._native \
                and not solver_environment.managed_by():
            self.findRuntimeButton = QPushButton(self.tr('Find automatically'), page)
            self.findRuntimeButton.setObjectName('preferencesFindRuntime')
            self.findRuntimeButton.setToolTip(self.tr(
                'Look through the WSL distributions for OpenFOAM 13 and Gmsh, '
                'trying the user foamuser first'))
            self.findRuntimeButton.clicked.connect(self.findRuntime)
            self._findNote = _note()
            self._findNote.setObjectName('preferencesFindRuntimeNote')
            form.addRow(self.findRuntimeButton, self._findNote)
        form.addRow(_note(self.tr(
            'The OpenFOAM 13 environment is checked again as soon as these are applied.')))
        return page

    def _diskRows(self, page, form) -> None:
        """The stage snapshot quota and the free-space reserve, in GiB (UF5)."""
        self._policy = self._readPolicy()
        gib = float(stage_snapshots.GIB)
        self.snapshotQuota = CompactDoubleSpinBox(page)
        self.snapshotQuota.setObjectName('preferencesSnapshotQuota')
        self.snapshotQuota.setDecimals(1)
        self.snapshotQuota.setRange(QUOTA_RANGE_GIB[0], QUOTA_RANGE_GIB[1])
        self.snapshotQuota.setValue(self._policy.quota_bytes / gib)
        self.snapshotQuota.setToolTip(self.tr(
            'The most disk space one case may use for its kept stage '
            'snapshots, the current mesh, the restore point and the stage '
            'inputs together. A stage snapshot that would go past it is not '
            'kept; re-running a later stage then regenerates that stage '
            'first.'))
        self.diskReserve = CompactDoubleSpinBox(page)
        self.diskReserve.setObjectName('preferencesDiskReserve')
        self.diskReserve.setDecimals(1)
        self.diskReserve.setRange(RESERVE_RANGE_GIB[0], RESERVE_RANGE_GIB[1])
        self.diskReserve.setValue(self._policy.reserve_bytes / gib)
        self.diskReserve.setToolTip(self.tr(
            'Free space always left on the disk that holds the case, so '
            'meshing never fills it. A stage snapshot is not kept, and an '
            'unlock or a run that must keep a copy is refused, when writing '
            'it would leave less than this free.'))
        # DP-7791. As the boxes show it: OK writes what was changed in them.
        self._policy = self._diskValues()
        form.addRow(self.tr('Stage snapshot quota'),
                    unit_cell(self.snapshotQuota, 'GiB', page))
        form.addRow(self.tr('Free space kept on the disk'),
                    unit_cell(self.diskReserve, 'GiB', page))
        # Plan 54 Addendum A (A3). Where a .foammesh file is unpacked while
        # it is open: a large mesh may not fit on C:. Empty is the default.
        from foammesh.core.case import project_file
        reader = getattr(self._settings, 'getWorkFolder', None)
        self._workFolder = reader() if callable(reader) else ''
        self.workFolder = QLineEdit(self._workFolder, page)
        self.workFolder.setObjectName('preferencesWorkFolder')
        self.workFolder.setPlaceholderText(
            str(project_file.default_work_root()))
        self.workFolder.setToolTip(self.tr(
            'The folder an open FoamMesh project file is unpacked into while '
            'it is worked on. Leave it empty for the default shown. Choose '
            'a disk with room for the mesh; it applies to the next file '
            'opened.'))
        form.addRow(self.tr('Working folder'), self.workFolder)

    def _readPolicy(self):
        reader = getattr(self._settings, '_get', None)
        if not callable(reader):
            return stage_snapshots.load_policy()
        try:
            quota = reader(stage_snapshots._SettingKey(stage_snapshots.QUOTA_SETTING),
                           stage_snapshots.DEFAULT_QUOTA_BYTES)
            reserve = reader(stage_snapshots._SettingKey(stage_snapshots.RESERVE_SETTING),
                             stage_snapshots.DEFAULT_RESERVE_BYTES)
            return stage_snapshots.AdmissionPolicy(max(0, int(quota)),
                                                   max(0, int(reserve)))
        except (TypeError, ValueError):
            return stage_snapshots.AdmissionPolicy()

    def _diskValues(self):
        gib = stage_snapshots.GIB
        return stage_snapshots.AdmissionPolicy(
            int(round(self.snapshotQuota.value() * gib)),
            int(round(self.diskReserve.value() * gib)))

    def _diskRefusal(self, policy) -> str:
        low, high = QUOTA_RANGE_GIB
        if not low <= policy.quota_bytes / stage_snapshots.GIB <= high:
            return self.tr('Enter a stage snapshot quota between {0} and {1} '
                           'GiB.').format(low, high)
        low, high = RESERVE_RANGE_GIB
        if not low <= policy.reserve_bytes / stage_snapshots.GIB <= high:
            return self.tr('Enter a free-space reserve between {0} and {1} '
                           'GiB.').format(low, high)
        return self._workFolderRefusal()

    def _workFolderValue(self) -> str:
        field = getattr(self, 'workFolder', None)
        return field.text().strip() if field is not None else ''

    def _workFolderRefusal(self) -> str:
        from pathlib import Path
        value = self._workFolderValue()
        if value and not Path(value).expanduser().is_absolute():
            return self.tr('Enter the working folder as a full path, such as '
                           'D:\\FoamMeshWork, or leave it empty.')
        if value and value != self._workFolder:
            # DP-7792. A folder that cannot be made was taken, and after that
            # no case opened. One that is stored already is not asked about.
            from foammesh.core.case import project_files
            return project_files.work_folder_problem(value)
        return ''

    def _writePolicy(self, policy) -> None:
        if policy == self._policy:
            return
        writer = getattr(self._settings, '_set', None)
        if callable(writer):
            # DP-7791. Only the one that was changed here.
            for name, value, shown in (
                    (stage_snapshots.QUOTA_SETTING, policy.quota_bytes,
                     self._policy.quota_bytes),
                    (stage_snapshots.RESERVE_SETTING, policy.reserve_bytes,
                     self._policy.reserve_bytes)):
                if value != shown:
                    writer(stage_snapshots._SettingKey(name), int(value))
        else:
            stage_snapshots.save_policy(policy)
        self._policy = policy

    def _checkBashrc(self, *_args) -> str:
        problem = ('' if self._native and not self.bashrcEdit.text().strip()
                   else bashrc_problem(self.bashrcEdit.text()))
        self.bashrcNote.setText(self.tr(problem) if problem else '')
        self.bashrcNote.setVisible(bool(problem))
        buttons = getattr(self, 'buttons', None)
        if buttons is not None:
            # A value that cannot be right keeps OK and Apply grey.
            buttons.ok.setEnabled(not problem)
            buttons.apply.setEnabled(not problem)
        return problem

    def _startListing(self) -> None:
        """List the installed WSL distributions off the GUI thread."""
        lister = self._listDistributions
        if lister is None:
            return

        def listing():
            try:
                names = list(lister() or [])
            except Exception:                           # noqa: BLE001
                names = []
            try:
                self.distributionsListed.emit(names)
            except RuntimeError:
                pass                                    # the dialog has gone

        threading.Thread(target=listing, name='list-wsl-distributions',
                         daemon=True).start()

    def _showDistributions(self, names) -> None:
        self.distroEdit.setChoices(names)

    def _checksPage(self) -> QWidget:
        """DP-6609. Diagnostics, Geometry qualification and Connections, one
        titled group each on one tab."""
        tab = QWidget()
        column = QVBoxLayout(tab)
        for title, name, build in (
                (self.tr('Diagnostics'), 'preferencesDiagnosticsGroup',
                 self._diagnosticsPage),
                (self.tr('Geometry qualification'),
                 'preferencesQualificationGroup', self._qualificationPage),
                (self.tr('Connections'), 'preferencesConnectionsGroup',
                 self._connectionsPage)):
            group = QGroupBox(title, tab)
            group.setObjectName(name)
            inside = QVBoxLayout(group)
            inside.addWidget(build())
            column.addWidget(group)
        column.addStretch(1)
        return tab

    def _diagnosticsPage(self) -> QWidget:
        page = QWidget()
        form = self._form(page)
        policy, seconds = self._settings.getDiagnosticBudget()
        self.budgetPolicy = QComboBox(page)
        self.budgetPolicy.setObjectName('preferencesBudgetPolicy')
        for option in BudgetPolicy:
            self.budgetPolicy.addItem(self.tr(_BUDGET_LABELS[option]), option.value)
        self.budgetPolicy.setCurrentIndex(self.budgetPolicy.findData(BudgetPolicy(policy).value))
        self.budgetSeconds = CompactDoubleSpinBox(page)
        self.budgetSeconds.setObjectName('preferencesBudgetSeconds')
        self.budgetSeconds.setRange(1.0, 24 * 3600.0)
        self.budgetSeconds.setDecimals(0)
        self.budgetSeconds.setValue(float(seconds))
        self._budgetNote = _note()
        form.addRow(self.tr('When a surface check runs long'), self.budgetPolicy)
        form.addRow(self.tr('Time limit per check'), unit_cell(self.budgetSeconds, 's', page))
        form.addRow(self._budgetNote)
        self.budgetPolicy.currentIndexChanged.connect(self._showBudget)
        self._showBudget()
        return page

    def _qualificationPage(self) -> QWidget:
        page = QWidget()
        form = self._form(page)
        self.qualificationMode = QComboBox(page)
        self.qualificationMode.setObjectName('preferencesQualificationMode')
        for mode in QualificationMode:
            self.qualificationMode.addItem(humanise_option(mode.value), mode.value)
        self.qualificationMode.setCurrentIndex(self.qualificationMode.findData(
            QualificationMode(self._settings.getQualificationMode()).value))
        self._modeNote = _note()
        form.addRow(self.tr('Geometry checks'), self.qualificationMode)
        form.addRow(self._modeNote)
        self.qualificationMode.currentIndexChanged.connect(self._showMode)
        self._showMode()
        return page

    def _connectionsPage(self) -> QWidget:
        """Plan 46. Whether programs on this PC may work on the open case."""
        page = QWidget()
        form = self._form(page)
        self.localApi = QCheckBox(
            self.tr('Allow programs on this PC to connect to the open case'), page)
        self.localApi.setObjectName('preferencesLocalApi')
        getter = getattr(self._settings, 'getLocalApiEnabled', None)
        self.localApi.setChecked(bool(getter()) if callable(getter) else False)
        self.localApi.setToolTip(self.tr(
            'Serves the FoamMesh API on 127.0.0.1 only, with a new access key '
            'every start that only your Windows account can read. The status '
            'bar shows while it is on.'))
        form.addRow(self.localApi)
        form.addRow(_note(self.tr(
            'Off by default. A program that starts FoamMesh with --api-attach '
            'turns it on for that run only.')))
        return page

    def _applyLocalApi(self) -> None:
        setter = getattr(self._settings, 'setLocalApiEnabled', None)
        if not callable(setter):
            return
        wanted = self.localApi.isChecked()
        if setter(wanted):
            settings_follower.switch_local_api(wanted)

    def _privacyPage(self, privacy) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(_note(self.tr(
            'Choose whether FoamMesh may send anonymous usage statistics.')))
        self.privacyButton = QPushButton(self.tr('Usage statistics…'), page)
        self.privacyButton.setObjectName('preferencesPrivacy')
        self.privacyButton.clicked.connect(lambda: privacy())
        layout.addWidget(self.privacyButton, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
        return page

    def _showBudget(self):
        policy = BudgetPolicy(self.budgetPolicy.currentData())
        self.budgetSeconds.setEnabled(policy is not BudgetPolicy.NEVER_LIMIT)
        self._budgetNote.setText(self.tr(_BUDGET_NOTES[policy]))

    def _showMode(self):
        self._modeNote.setText(self.tr(
            _MODE_NOTES[QualificationMode(self.qualificationMode.currentData())]))

    # Finding the runtime ---------------------------------------------------
    def findRuntime(self):
        """Search WSL off the GUI thread; the fields are filled when it answers."""
        enable_in_place(self.findRuntimeButton, False)
        self._findNote.setText(self.tr(
            'Looking through WSL; a stopped distribution can take 20 s to start…'))

        def search():
            try:
                found = self._findRuntime()
            except Exception:                           # noqa: BLE001
                found = None
            self.runtimeFound.emit(found)

        threading.Thread(target=search, name='find-openfoam-runtime',
                         daemon=True).start()

    def _showFoundRuntime(self, found):
        enable_in_place(self.findRuntimeButton, True)
        if found is None:
            self._findNote.setText(self.tr(
                'No WSL distribution with OpenFOAM 13 (/opt/openfoam13) was found.'))
            return
        self.distroEdit.setText(found.distribution)
        self.userEdit.setText(found.user)
        self.bashrcEdit.setText(found.bashrc)
        self.machineMode.setCurrentIndex(
            self.machineMode.findData('existing'))
        self._findNote.setText(self.tr('Found {0}. Apply or OK to use it.').format(
            found.describe()))

    # The solver environment (Plan 56) --------------------------------------
    def _environmentFields(self) -> dict:
        return {'wsl_mode': self.machineMode, 'wsl_distro': self.distroEdit,
                'wsl_user': self.userEdit, 'bashrc': self.bashrcEdit,
                'gmsh': self.gmshEdit, 'max_cores': self.maxCores}

    def _namedAMachine(self, *_args) -> None:
        if (self.distroEdit.text().strip() != str(self._runtime['wsl_distro'])
                or self.userEdit.text().strip()
                != str(self._runtime['wsl_user'])):
            self.machineMode.setCurrentIndex(
                self.machineMode.findData('existing'))

    def _pickedMode(self, _index) -> None:
        if self.machineMode.currentData() == 'auto':
            # FoamMesh finds the machine: a name typed here counts no more.
            self.distroEdit.setText(str(self._runtime['wsl_distro']))
            self.userEdit.setText(str(self._runtime['wsl_user']))
            self.bashrcEdit.setText(str(self._runtime['bashrc']))

    def _environmentValues(self) -> dict:
        return {'wsl_mode': self.machineMode.currentData(),
                'gmsh': self.gmshEdit.text().strip(),
                'max_cores': self.maxCores.value() or None}

    def _changedEnvironment(self) -> dict:
        """The solver environment keys the person changed on this page."""
        if not self._hasEnvironment:
            return {}
        runtime = self._runtimeValues()
        given = {key: runtime[key]
                 for key in ('wsl_distro', 'wsl_user', 'bashrc')
                 if runtime[key] != self._runtime[key]}
        given.update({key: value
                      for key, value in self._environmentValues().items()
                      if value != self._environment[key]})
        if self._native:
            for key in ('wsl_mode', 'wsl_distro', 'wsl_user'):
                given.pop(key, None)
        if given.get('wsl_distro') or given.get('wsl_mode') == 'existing':
            # The machine named here is the one shown, with the user and
            # bashrc beside it, also when they read as they did.
            given.setdefault('wsl_distro', runtime['wsl_distro'])
            given.setdefault('wsl_user', runtime['wsl_user'])
            given.setdefault('bashrc', runtime['bashrc'])
        return {key: value for key, value in given.items()
                if key not in self._fixed}

    def _environmentRefusal(self) -> str:
        if not self._hasEnvironment:
            return ''
        refusals = solver_environment.check_change(
            self._changedEnvironment(), self._settings)[2]
        return self.tr(refusals[0].text) if refusals else ''

    def validateRuntime(self) -> None:
        """Look at what the fields say, off the GUI thread."""
        refusal = self._environmentRefusal()
        if refusal:
            self.validateNote.setText(refusal)
            return
        given = self._changedEnvironment()
        enable_in_place(self.validateButton, False)
        self.validateNote.setText(self.tr(
            'Looking; a stopped WSL machine can take a minute to start…'))

        def look():
            try:
                found = self._validateRuntime(given)
            except Exception as error:                  # noqa: BLE001
                found = str(error) or type(error).__name__
            try:
                self.validated.emit(found)
            except RuntimeError:
                pass                                    # the dialog has gone

        threading.Thread(target=look, name='validate-solver-environment',
                         daemon=True).start()

    def _showValidated(self, found) -> None:
        from foammesh.core import solver_environment_check
        enable_in_place(self.validateButton, True)
        self.validateNote.setText(
            found if isinstance(found, str)
            else solver_environment_check.describe(found))

    def _writeRuntime(self, runtime: dict) -> None:
        """Store what changed on the runtime page and have it used.

        A fixed key is the session's: it is never stored, and neither is the
        default of one nobody set.
        """
        current = {key: self._runtime.get(key) for key in runtime}
        current['stage_timeout'] = int(current['stage_timeout'])
        given = self._changedEnvironment()
        if runtime == current and not given:
            return
        search = False
        if runtime != current:
            if self._fixed or self._native:
                self._settings.setOpenFoamStageTimeout(
                    runtime['stage_timeout'])
            else:
                # DP-7791. Over what is stored now, so a value that was not
                # changed here is not put back.
                self._reread()
                now = self._settings.getOpenFoamRuntime()
                self._settings.updateOpenFoamRuntime(**{
                    key: value if value != current[key]
                    else now.get(key, value)
                    for key, value in runtime.items()})
        if given:
            search = solver_environment.change(given, self._settings)['search']
        self._runtime = dict(runtime)
        self._environment = self._environmentValues()
        apply = self._searchRuntime if search else self._applyRuntime
        if apply is not None:
            apply()

    # Writing --------------------------------------------------------------
    def _runtimeValues(self) -> dict:
        return {
            'profile_id': self._runtime['profile_id'],
            'wsl_distro': self.distroEdit.text().strip(),
            'wsl_user': self.userEdit.text().strip(),
            'bashrc': self.bashrcEdit.text().strip(),
            'stage_timeout': int(self.stageTimeout.value()),
        }

    def _refusal(self, runtime: dict) -> str:
        for key, name in (('wsl_distro', self.tr('WSL distribution')),
                          ('wsl_user', self.tr('WSL user')),
                          ('bashrc', self.tr('OpenFOAM 13 bashrc'))):
            if not runtime[key] and not self._native:
                return self.tr('Enter the {0}.').format(name)
        return ''

    def apply(self) -> bool:
        """Write every page; return False, and say why, if one is refused."""
        runtime = self._runtimeValues()
        policy = self._diskValues()
        refusal = (self._refusal(runtime) or self._diskRefusal(policy)
                   or self.tr(self._checkBashrc())
                   or self._environmentRefusal())
        self.problem.setText(refusal)
        self.problem.setVisible(bool(refusal))
        if refusal:
            self.pages.setCurrentIndex(self._runtimeIndex)
            return False

        self._applyAppearance()
        theme = self.themeCombo.currentData()
        # DP-6971. While hosted, a theme picked in the combo is the user's
        # own choice even when it is the saved one: it ends the following.
        hosted_pick = (self._themePicked
                       and getattr(self._themes, 'host', None) is not None)
        if self._picked('theme') or hosted_pick:
            self._themes.set_mode(theme)
            self._themePicked = False
            if getattr(self._themes, 'host', None) is None:
                self.hostThemeNote.hide()

        self._writeRuntime(runtime)
        self._writePolicy(policy)
        work = self._workFolderValue()
        if work != getattr(self, '_workFolder', '') and hasattr(
                self._settings, 'setWorkFolder'):
            self._settings.setWorkFolder(work)
            self._workFolder = work

        # DP-7791. These three were written with every OK, as they were when
        # the dialog opened, over what another window had stored since.
        chosen = self._choices()
        if self._picked('budget') or self._picked('budget_seconds'):
            self._reread()
            limit, seconds = self._settings.getDiagnosticBudget()
            self._settings.updateDiagnosticBudget(
                BudgetPolicy(chosen['budget']) if self._picked('budget')
                else limit,
                chosen['budget_seconds'] if self._picked('budget_seconds')
                else seconds)
        if self._picked('qualification'):
            self._settings.setQualificationMode(
                QualificationMode(self.qualificationMode.currentData()))
        if self._picked('local_api'):
            self._applyLocalApi()
        self._shown = self._choices()
        return True

    def _applyAppearance(self) -> None:
        """Store the four choices; density and font take effect at once."""
        chosen = self._choices()
        # Only a choice changed here is written, so a plain OK rewrites
        # nothing (DP-7791: nor what another window stored meanwhile).
        if self._picked('scale'):
            self._settings.setScale(chosen['scale'])
        if self._picked('hidpi'):
            self._settings.setHiDpiPolicy(chosen['hidpi'])
        if self._picked('density'):
            self._settings.setDensity(chosen['density'])
        if self._picked('font'):
            self._settings.setUiFont(chosen['font'])
        if self._picked('label_font') or self._picked('label_size'):
            self._applyLabelStyle()
        if self._picked('gpu'):
            from foammesh.rendering import gpu_preference
            gpu_preference.set_enabled(self._settings, chosen['gpu'])
        if self._picked('colour'):
            self._applyColourScale()
        settings_follower.show_density_and_font(
            self._themes, self.densityCombo.currentData(),
            self.fontCombo.currentData())

    def _applyLabelStyle(self) -> None:
        """Store the labels font and size, and put them on the open viewport."""
        from foammesh.rendering import label_style
        self._reread()
        stored = label_style.load()
        chosen = label_style.normalise(
            self.labelFontCombo.currentData() if self._picked('label_font')
            else stored.font,
            self.labelSizeCombo.currentData() if self._picked('label_size')
            else stored.size)
        if chosen == stored:
            return
        label_style.save(chosen)
        settings_follower.show_label_style(chosen)

    def _applyColourScale(self) -> None:
        """Save the colour standard if the draft differs from the stored one."""
        if self.colourScale is None:
            return
        from foammesh.support import colour_standard
        draft = self.colourScale.value()
        if draft == colour_standard.saved(self._settings):
            return
        if draft == colour_standard.APP_STANDARD:
            self._settings.clearColourStandard()
        else:
            self._settings.updateColourStandard(draft.to_record())
        # Every view opens with the standard that is now stored.
        colour_standard.go_back_to_standard(self._settings)

    def accept(self):
        if self.apply():
            super().accept()
