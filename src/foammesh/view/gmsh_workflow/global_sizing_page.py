"""Gmsh workflow page: gmsh.global_sizing."""
from __future__ import annotations

from PySide6.QtCore import QPoint, QTimer
from PySide6.QtWidgets import QScrollArea

from foammesh.core.facade.plan48 import pa3_routes
from foammesh.view.widgets.folded_note import FoldedNote

from .base import GmshTaskPage


class GmshGlobalSizingPage(GmshTaskPage):
    #: Plan 54 W1. The Sizing step asks the mesh size and the physics
    #: preset too (``mount_mesh_size``, first on the page).
    MESH_SIZE_HOST = True

    """Sizing, algorithms and threads -- and the link between two of them.

    Plan 26 WP6.6. The volume algorithm and the thread count sit on this page
    with nothing linking them, and two of the three algorithms ignore threads
    entirely: only HXT is the parallel tetrahedraliser, so ``delaunay`` and
    ``frontal`` mesh the volume on one thread whatever the control says.

    The derivation has always computed ``effectiveVolumeThreads`` and no view
    read it. Measured: with ``delaunay`` selected, sixteen threads produced
    **identical** cell counts to one thread across annulus (187,891), duct
    (78,305), elbow (91,220) and sphere (253,612) -- more threads changed no
    mesh.

    The control is annotated rather than disabled: 2D meshing still threads,
    so the value is not inert, it just does not reach the pass a user is most
    likely to be waiting for.
    """

    task_id_default = 'gmsh.global_sizing'

    def build_sections(self, layout) -> None:
        # Plan 44 FX2. One line until opened: three wrapped lines took Gmsh
        # Sizing past the 300 px sheet on a meshed case (G-FITG-1).
        self._threadNote = FoldedNote(self)
        self._threadNote.setObjectName('gmshThreadEffectNote')
        self._threadNote.setWordWrap(True)
        self._threadNote.setProperty('foammeshStatus', 'warning')
        self._threadNote.setVisible(False)
        layout.addWidget(self._threadNote)
        # Plan 31 FC-B. Two more controls on this page can be set to something
        # that reaches nothing, and both were measured rather than reasoned
        # about: a quad surface algorithm on a target that reads tetrahedra,
        # and a per-turn element floor with size-from-curvature switched off.
        self._surfaceNote = FoldedNote(self)
        self._surfaceNote.setObjectName('gmshQuadSurfaceNote')
        self._surfaceNote.setWordWrap(True)
        self._surfaceNote.setProperty('foammeshStatus', 'warning')
        self._surfaceNote.setVisible(False)
        layout.addWidget(self._surfaceNote)
        # Plan 41 GN25c. The Automatic tier of the Sizing row: the shared
        # card, first on the page.
        from foammesh.view.sizing.automatic_sizing_card import (
            AutomaticSizingCard)
        self.sizing_card = AutomaticSizingCard(self._client, 'gmsh', self)
        self.sizing_card.applied.connect(self.refresh_keeping_edits)
        self.adoptPanel(self.sizing_card)   # DP-7245: its edits are the page's
        self.sizing_card.rowOpenRequested.connect(self.showAutomaticRow)
        layout.insertWidget(0, self.sizing_card)
        # Plan 54 W1: Mesh size and the physics preset, first on the step.
        from foammesh.view.sizing.automatic_sizing_card import mount_mesh_size
        self.mesh_size = mount_mesh_size(self, layout, 0)
        # Plan 48 PA3: the local API reads the notes of this page.
        self._api = GlobalSizingApi(self)
        session = pa3_routes.announce(self._client, 'global_sizing', self._api)
        if session is not None:
            self.destroyed.connect(
                lambda *_a, s=session, a=self._api: pa3_routes.unregister_panel(
                    s, 'global_sizing', a))

    def aligned_forms(self):
        """Plan 54 W1: the Mesh size panel reads in the page's one column."""
        forms = list(super().aligned_forms())
        panel = getattr(self, 'mesh_size', None)
        if panel is not None:
            forms.append(panel.form_layout())
        return tuple(forms)

    def showAutomaticRow(self, name: str) -> None:
        """M-20. Open the Gmsh size fields fold on the row the card made."""
        panel = getattr(self, 'native_panel', None)
        fold = getattr(self, '_foldNativeFields', None)
        if fold is not None:
            fold.setChecked(True)
        if panel is not None:
            # DP-7941. A row typed there and not stored yet stays.
            panel.reload(discard_pending=not panel.is_dirty)
            panel.select_row(name)
            # DP-9294. The row is far below the button that made it.
            QTimer.singleShot(0, lambda: self._scrollTo(panel))

    def _scrollTo(self, widget) -> None:
        area = widget.parentWidget()
        while area is not None and not isinstance(area, QScrollArea):
            area = area.parentWidget()
        if area is None or area.widget() is None:
            return
        area.widget().layout().activate()
        area.verticalScrollBar().setValue(
            widget.mapTo(area.widget(), QPoint(0, 0)).y())

    def refresh(self) -> None:
        super().refresh()
        card = getattr(self, 'sizing_card', None)
        if card is not None:
            card.refresh()
        self._showMeshSetupThreads()
        self._showStageThreadsAuto()
        self._watchReproducible()
        if hasattr(self, '_threadNote'):
            self._updateThreadNote()
        if hasattr(self, '_surfaceNote'):
            self._updateSurfaceNote()

    #: Plan 48 ST (DP-4605). The box beside Threads.
    REPRODUCIBLE = 'gmsh.global_sizing.reproducible'

    def reproducibleEditor(self):
        return self._editors.get(self.REPRODUCIBLE)

    def reproducibleOn(self) -> bool:
        """Whether "Reproducible (single-thread)" is ticked on the page."""
        editor = self.reproducibleEditor()
        return bool(editor is not None and editor.value())

    def _watchReproducible(self) -> None:
        """Ticking the box re-reads the thread note, as an edit to Threads
        does; connected once per editor (a reload rebuilds the editors)."""
        editor = self.reproducibleEditor()
        if editor is None or getattr(editor, '_stWatched', False):
            return
        editor._stWatched = True                          # noqa: SLF001
        editor.valueChanged.connect(
            lambda *_a: self._updateThreadNote()
            if hasattr(self, '_threadNote') else None)
        tip = self.tr(
            'Gmsh 4.15.2 with more than one thread can mesh the same model '
            'into a different number of elements each run. Ticked, the run '
            'uses one thread for every stage, so two runs of one case '
            'agree. Unticked keeps the thread count above, which is faster.')
        editor.editor.setToolTip(tip)
        editor.label.setToolTip(tip)

    def meshSetupThreads(self, requested: int = 0) -> int:
        """The thread count the header's cores give a Gmsh run (Plan 40
        UXB8, #29; Plan 54 W1).

        Asked of ``resolve_parallel_threads`` with this machine's mode and
        cores (the header's, written into the case when a run starts, which
        is what the job then asks). *requested*
        is a count typed in the Threads box; it is clamped by the same
        ceiling the job clamps it by (DP-6469).
        """
        from foammesh.core.gmsh.plan_derivation import resolve_parallel_threads

        values = self._client.field_values((
            'mesh.execution.mode', 'mesh.execution.max_cpu_cores',
            'mesh.execution.max_memory_bytes'))

        def plain(name):
            value = values.get(name)
            return getattr(value, 'value', value)

        def number(name):
            try:
                return max(int(plain(name) or 0), 0)
            except (TypeError, ValueError):
                return 0

        from foammesh.view.meshing_method import resources as machine
        held = machine.current(client=self._client)
        policy = {
            'mode': held.mode,
            'max_cpu_cores': int(held.cores) or None,
            'max_memory_bytes':
                number('mesh.execution.max_memory_bytes') or None}
        return resolve_parallel_threads(
            policy, requested=max(0, int(requested or 0)))

    def _showMeshSetupThreads(self) -> None:
        """Threads reads the header's cores until someone overrides it.

        Plan 40 UXB8 (#29). The stored count is 0 until it is overridden, and
        the job then takes the header's count, so the box says at 0 where the
        number comes from. A count above it is the override, and the tooltip
        says so. DP-8915: 1 is one thread, and stays 1 on the box.
        """
        editor = self._editors.get('gmsh.global_sizing.threads')
        if editor is None:
            return
        try:
            count = self.meshSetupThreads()
        except Exception:                                    # noqa: BLE001
            return
        words = (self.tr('{0} thread').format(count) if count == 1
                 else self.tr('{0} threads').format(count))
        widget = editor.editor
        special = getattr(widget, 'setSpecialValueText', None)
        if special is not None:
            special(self.tr('From the header: {0}').format(words))
            # DP-2873 (live, 2026-10-21). Set here, past the editor's own
            # fit, so it had no elider: the 150 px box showed "sh setup (15
            # threads)", cut on the left.
            from foammesh.view.workflow_controls.field_widgets import (
                fit_special_text)
            fit_special_text(widget)
        tip = self.tr(
            'Taken from the cores setting ({0}). A count typed above the '
            'minimum overrides it for Gmsh only.').format(words)
        widget.setToolTip(tip)
        editor.label.setToolTip(tip)

    #: Plan 48 DP-2952. One count per stage; 0 is automatic.
    STAGE_THREADS = ('gmsh.global_sizing.curve_threads',
                     'gmsh.global_sizing.surface_threads',
                     'gmsh.global_sizing.volume_threads')

    def stageThreadsInEffect(self) -> int | None:
        """The count a stage at Auto runs with: one when Reproducible is
        ticked, else the Threads box's override, else the header's cores."""
        if self.reproducibleOn():
            return 1
        editor = self._editors.get('gmsh.global_sizing.threads')
        try:
            typed = int(editor.editor.value()) if editor is not None else 0
        except (AttributeError, TypeError, ValueError):
            typed = 0
        try:
            # DP-6469. A typed count is clamped by the Mesh setup ceiling,
            # as the job clamps it, so the page never says more than runs.
            return int(self.meshSetupThreads(typed))
        except Exception:                                    # noqa: BLE001
            return None

    def _showStageThreadsAuto(self) -> None:
        """Each stage's thread box reads "Auto (N)" at 0, its floor: Gmsh's
        own 0, as many threads as the Threads box gives. The number is said
        with it (Plan 40 U3: an Auto carries its value; DP-6458)."""
        from foammesh.view.workflow_controls.field_widgets import (
            fit_special_text)

        count = self.stageThreadsInEffect()
        text = (self.tr('Auto ({0})').format(count) if count
                else self.tr('Auto (same as threads)'))
        for field_id in self.STAGE_THREADS:
            editor = self._editors.get(field_id)
            widget = getattr(editor, 'editor', None)
            special = getattr(widget, 'setSpecialValueText', None)
            if special is None or widget.minimum() != 0:
                continue
            if widget.specialValueText() != text:
                special(text)
                fit_special_text(widget)
            tip = self.tr('Auto (0) uses the Threads count.')
            widget.setToolTip(tip)

    def _updateSurfaceNote(self) -> None:
        """Say what a quadrilateral surface algorithm costs at export.

        Plan 41 GN2 (G2). The algorithm is no longer swapped for another one
        when the target cannot read quadrilaterals. DP-7675: the mesh is made
        as asked and published where it is good for OpenFOAM.
        """
        from foammesh.core.gmsh.plan_derivation import QUAD_SURFACE_ALGORITHMS

        values = self._client.field_values(('gmsh.global_sizing.surface',))
        algorithm = str(
            getattr(values.get('gmsh.global_sizing.surface'), 'value',
                    values.get('gmsh.global_sizing.surface') or '')
        ).split('.')[-1].lower()
        if algorithm not in QUAD_SURFACE_ALGORITHMS:
            self._surfaceNote.setVisible(False)
            return
        self._surfaceNote.setText(self.tr(
            'The %s algorithm meshes the surfaces in quadrilaterals, and '
            'pyramids join them to the volume. OpenFOAM takes such a mesh '
            'where its cells are sound; on curved surfaces they often are '
            'not, and then the run says why and keeps the Gmsh mesh.')
            % algorithm)
        self._surfaceNote.setVisible(True)

    def default_threads(self) -> int:
        """The shipped thread count, read from the registry rather than typed.

        Plan 29 WP8. This page used to fall back to a 1 of its own while the
        derivation fell back to 4, so a project that had never touched the
        control was described one way and meshed another. There is one default
        and it lives in the schema.
        """
        try:
            default = self._client.descriptor('gmsh.global_sizing.threads').default
        except Exception:                       # noqa: BLE001 - advisory note
            return 1
        try:
            return int(default)
        except (TypeError, ValueError):
            return 1

    def _updateThreadNote(self) -> None:
        """State the thread count that will actually reach the volume pass."""
        from foammesh.core.gmsh.plan_derivation import (
            THREADED_VOLUME_ALGORITHMS,
        )

        if self.reproducibleOn():
            # One thread everywhere: nothing is left to say about the volume
            # algorithm ignoring a count that is not used.
            self._threadNote.setVisible(False)
            return
        values = self._client.field_values(
            ('gmsh.global_sizing.volume', 'gmsh.global_sizing.threads',
             'gmsh.global_sizing.volume_threads'))
        algorithm = str(
            getattr(values.get('gmsh.global_sizing.volume'), 'value',
                    values.get('gmsh.global_sizing.volume') or '')
        ).split('.')[-1].lower()
        default = self.default_threads()
        try:
            threads = int(values.get('gmsh.global_sizing.threads') or default)
        except (TypeError, ValueError):
            threads = default
        # Plan 48 DP-2952: a volume count of its own is what the volume pass
        # was asked for; Auto (0) is the Threads count.
        try:
            threads = int(values.get('gmsh.global_sizing.volume_threads')
                          or 0) or threads
        except (TypeError, ValueError):
            pass

        if algorithm in THREADED_VOLUME_ALGORITHMS or threads <= 1:
            self._threadNote.setVisible(False)
            return
        self._threadNote.setText(self.tr(
            'The %s volume algorithm is single-threaded, so the volume pass '
            'will use 1 thread, not %d. The requested threads still apply to '
            'surface meshing. Choose hxt for a threaded volume pass.')
            % (algorithm, threads))
        self._threadNote.setVisible(True)


class GlobalSizingApi:
    """What the local API reads on the open Gmsh Global sizing page (Plan 48
    PA3); registered on the case session, called by ``pa3_routes``."""

    def __init__(self, page: GmshGlobalSizingPage):
        self._page = page

    def notes(self) -> dict:
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread

        def read():
            page = self._page
            # DP-6469. The Threads box text was set when the page last
            # refreshed; a Mesh setup ceiling changed since left it saying
            # "Mesh setup (15 threads)" beside a count of 4.
            page._showMeshSetupThreads()                # noqa: SLF001
            page._showStageThreadsAuto()                # noqa: SLF001
            page._updateThreadNote()                    # noqa: SLF001
            page._updateSurfaceNote()                   # noqa: SLF001

            def note(label):
                return {'text': label.text(), 'shown': not label.isHidden()}
            editor = page._editors.get('gmsh.global_sizing.threads')  # noqa: SLF001
            special = getattr(getattr(editor, 'editor', None),
                              'specialValueText', None)
            return {'thread_note': note(page._threadNote),  # noqa: SLF001
                    'quad_note': note(page._surfaceNote),   # noqa: SLF001
                    'threads_text': special() if callable(special) else '',
                    'mesh_setup_threads': page.meshSetupThreads()}
        return on_gui_thread(read)

    def reproducible(self, enabled=None, timeout: float = 20.0) -> dict:
        """Plan 48 ST (DP-4605). Read, or tick / untick and apply, the
        "Reproducible (single-thread)" box -- as a click on the box and on
        Apply do. Answers the box and the stored value after."""
        import time

        from foammesh.view.gmsh_tools.window_actions import on_gui_thread

        page = self._page

        def state():
            editor = page.reproducibleEditor()
            if editor is None:
                raise ValueError(
                    'this page has no Reproducible (single-thread) box')
            stored = page._client.field_values(            # noqa: SLF001
                (page.REPRODUCIBLE,)).get(page.REPRODUCIBLE)
            return {'reproducible': bool(editor.value()),
                    'stored': bool(getattr(stored, 'value', stored)),
                    'pending': page.REPRODUCIBLE in page._pending,
                    'thread_note_shown': not page._threadNote.isHidden()}

        def click():
            editor = page.reproducibleEditor()
            if editor is None:
                raise ValueError(
                    'this page has no Reproducible (single-thread) box')
            if bool(editor.value()) != bool(enabled):
                editor.editor.setChecked(bool(enabled))
            page.apply()
            return state()

        if enabled is None:
            return on_gui_thread(state)
        done = on_gui_thread(click)
        deadline = time.time() + timeout
        while done['stored'] != bool(enabled) and time.time() < deadline:
            time.sleep(0.05)
            done = on_gui_thread(state)
        return done

    def sizing_view(self, layer: str = '', shown=None) -> dict:
        """The two viewport toggles of the Automatic sizing card.

        ``field`` is the card's Preview button (the proposed size field) and
        ``conformity`` its "Show on the mesh" box (the cells whose size is off
        the field). With *layer* and *shown* the toggle is set as a click sets
        it, so the card draws or clears the same overlay; the answer is the
        state of both.
        """
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread

        def act():
            card = self._page.sizing_card
            toggles = {'field': card.preview_button,
                       'conformity': card.conformity_view}
            if layer:
                if layer not in toggles:
                    raise ValueError(
                        f'{layer!r} is not a sizing view; they are '
                        + ', '.join(toggles))
                toggle = toggles[layer]
                if card.after_mesh.isHidden() and layer == 'conformity':
                    raise ValueError(
                        'size conformity is shown only on the snappy route')
                if shown is not None:
                    if not toggle.isEnabled():
                        raise ValueError(
                            'compute the automatic sizing field first')
                    toggle.setChecked(bool(shown))
            return {name: {'shown': toggle.isChecked(),
                           'enabled': toggle.isEnabled(),
                           'available': not (name == 'conformity'
                                             and card.after_mesh.isHidden())}
                    for name, toggle in toggles.items()}
        return on_gui_thread(act)
