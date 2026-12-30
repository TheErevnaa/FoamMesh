"""The Gmsh tool dock: what the tools do, with no window of its own.

Plan 48 GM11b (section 4.10.3).  The dock is the rail group "Gmsh tools"
(Gmsh route only).  This module holds the tools' state and actions;
:mod:`foammesh.view.gmsh_tools.tools_panel` is the form, and
:mod:`foammesh.view.gmsh_tools.mount` hangs both on the window.

Every provider is a callable so the dock follows the model on screen instead
of keeping a copy: ``view()`` the rendering widget, ``controller()`` the
resident Gmsh session's controller (or ``None``), ``source()`` the entity
panel the Pick tool is registered with, ``display()`` the Gmsh display panel
and ``client()`` the project's field client.
"""
from __future__ import annotations

import weakref

from foammesh.core import display_unit
from foammesh.rendering.pick_alone import MODEL_SURFACES
from foammesh.support.weak_slot import weak_slot
from foammesh.view.gmsh_tools import bounding_boxes
from foammesh.view.gmsh_tools import overlays
from foammesh.view.gmsh_tools import point_placement

#: The colour modes of ``Mesh.ColorCarousel`` (Gmsh): partition is the fourth.
PARTITION_COLOUR = 3
GHOST_OPTION = 'Mesh.PartitionCreateGhostCells'

#: What the dock offers, in the order of plan section 4.10.3.  ``area`` says
#: where it is, so a test can check nothing in the table is unreachable.
TOOLS = (
    ('entities', 'Entities', 'mounted'),
    ('visibility', 'Visibility and display', 'mounted'),
    ('element_pick', 'Element picking', 'linked'),
    ('bounding_boxes', 'Bounding boxes', 'dock'),
    ('sweep_preview', 'Sweep and layer preview', 'dock'),
    ('transfinite_preview', 'Transfinite preview', 'dock'),
    ('partition_colour', 'Partition colouring', 'dock'),
    ('ghost_cells', 'Ghost cells', 'dock'),
    ('plugin_views', 'Plugin views', 'mounted'),
    ('point_placement', 'Point placement', 'dock'),
)


NOT_PARTITIONED = ('This mesh has not been partitioned by the Partition step '
                   '(a plugin view does not count).')


class GmshToolDock:
    """The state and actions of the Gmsh tool dock."""

    def __init__(self, *, view, controller=lambda: None,
                 source=lambda: None, display=lambda: None,
                 client=lambda: None, elements=lambda: None):
        self.view = view
        self.elements = elements
        self.controller = controller
        self.source = source
        self.display = display
        self.client = client
        #: Told after something the form shows changed.
        self.listeners: list = []
        self.bounding = bounding_boxes.BoundingBoxLayer(
            view, self.polydata, self.hidden, self.mesh_arrays)
        self.placement = point_placement.PlacementTool(
            view, self._place_point, self._model_actors)
        # DP-8732. Escape or another tool ends it: the tick follows.
        self.placement.changed.append(self._placement_said)
        self.sweep = overlays.SegmentLayer(
            view, overlays.SWEEP_NAME, overlays.SWEEP_COLOUR, 3.0)
        self.reclassify = overlays.SegmentLayer(
            view, overlays.RECLASSIFY_NAME, overlays.RECLASSIFY_COLOUR, 3.0)
        self.qualify = overlays.QualificationLayer(
            view, self.polydata, self.entity_map)
        self._connected: list = []
        #: DP-8699. Colours that came before the model was drawn, and the
        #: panel asked to draw it.
        self._unpainted: dict = {}
        self._asked = None
        self.status = ''

    # -- what is on screen ------------------------------------------------ #

    def _picker(self):
        source = self.source()
        if source is None:
            return None
        try:
            return source.picker()
        except Exception:                             # noqa: BLE001
            return None

    def entity_map(self):
        picker = self._picker()
        return picker.map if picker is not None else None

    def mesh_arrays(self):
        """DP-7171. The arrays of the Gmsh mesh drawn now, or ``None``."""
        try:
            panel = self.elements()
            view = panel.meshView() if panel is not None else None
        except Exception:                             # noqa: BLE001
            return None
        return getattr(view, 'arrays', None)

    def polydata(self):
        """The ``geometry.vtp`` data of the model on screen, or ``None``."""
        source = self.source()
        entity_view = getattr(source, '_view', None)
        data = getattr(entity_view, '_polydata', None)
        if data is None:
            # DP-9201. The model on screen may belong to another page's
            # picker: the view holds it while it is drawn.
            data = getattr(self.view(), 'gmshModelSurface', None)
        return data

    def hidden(self) -> set:
        panel = self.display()
        if panel is None:
            return set()
        try:
            return set(panel.visibilityModel().hidden)
        except Exception:                             # noqa: BLE001
            return set()

    def _model_actors(self) -> list:
        entity_view = getattr(self.source(), '_view', None)
        body = getattr(entity_view, '_body', None)
        # DP-8671. The body is hidden while the drawing options draw it.
        drawn = getattr(entity_view, 'geoActor', lambda _name: None)(
            MODEL_SURFACES)
        return [actor for actor in (drawn, body) if actor is not None]

    def _say(self, text: str) -> None:
        text = display_unit.in_text(text)
        self.status = text
        self.changed()

    def _placement_said(self) -> None:
        # DP-9319. An earlier line of another tool hid a refused point.
        if self.placement.status():
            self.status = ''
        self.changed()

    def changed(self) -> None:
        for listener in list(self.listeners):
            listener()

    # -- bounding boxes (Alt+B, Alt+Shift+1) ------------------------------ #

    def toggle_bounding_boxes(self) -> bool:
        return self.set_bounding_boxes(not self.bounding.shown())

    def set_bounding_boxes(self, shown: bool) -> bool:
        shown = self.bounding.setShown(shown)
        if shown and not self.bounding.boxes():
            # DP-9201. No entities to read: show the model, and box it then.
            show = getattr(self.source(), 'showModel', None)
            if callable(show):
                show()
            self._say('Bounding boxes: show the model for picking '
                      '(Entities) to draw them.')
        else:
            self._say('Bounding boxes: %s (%d entities).' % (
                'shown' if shown else 'hidden', len(self.bounding.boxes())))
        return shown

    def model_drawn(self, drawn=True) -> None:
        """DP-9201. The model came or went: the boxes follow it."""
        if not self.bounding.shown():
            return
        self.bounding.refresh()
        if self.bounding.boxes():
            self._say('Bounding boxes: shown (%d entities).'
                      % len(self.bounding.boxes()))

    def reset_to_visible(self) -> tuple | None:
        bounds = self.bounding.resetToVisible()
        self._say('The view fits the visible entities.' if bounds else
                  'There are no visible entities to fit.')
        return bounds

    # -- point placement --------------------------------------------------- #

    def _place_point(self, values: dict) -> dict:
        controller = self.controller()
        if controller is None:
            raise ValueError('open a project first')
        result = controller.build('point', dict(values))
        refresh = getattr(self, 'after_build', None)
        if callable(refresh):
            refresh()
        return result if isinstance(result, dict) else {'result': result}

    def start_placement(self) -> bool:
        started = self.placement.start()
        self.changed()
        return started

    def stop_placement(self) -> None:
        self.placement.stop()
        self.changed()

    # -- the placed points (DP-9321) --------------------------------------- #

    def _builder(self):
        controller = self.controller()
        if controller is None:
            raise ValueError('open a project first')
        return controller.builder()

    def point_count(self) -> int:
        """How many points Build solid and Place points have made."""
        return sum(step.op_id == 'point' for step in self._steps())

    def _steps(self) -> list:
        """DP-9569. The steps of the build. Every message of the panel asks,
        so nothing here may wait for the Gmsh session."""
        controller = self.controller()
        try:
            return [] if controller is None else controller.build_steps()
        except Exception:                                  # noqa: BLE001
            return []

    def can_undo_point(self) -> bool:
        """Whether the last command run on the model made a point."""
        from foammesh.core.gmsh.geometry_build import SCRIPT_TITLES
        from foammesh.core.gmsh.session import read_op_log
        try:
            steps = self._steps()
            if not steps or steps[-1].op_id != 'point':
                return False
            case = self.controller().case_path
            for entry in reversed(read_op_log(case) if case else []):
                if entry.get('op') == 'session.build':
                    return True
                if entry.get('op') in SCRIPT_TITLES:
                    return False
            return True
        except Exception:                                  # noqa: BLE001
            return False

    def undo_last_point(self) -> dict:
        """Take the last placed point back off the model."""
        if not self.can_undo_point():
            raise ValueError('The last thing built is not a point. Use '
                             'Remove last command under Build solid.')
        result = self._builder().remove_last(1)
        refresh = getattr(self, 'after_build', None)
        if callable(refresh):
            refresh()
        self._say('The last point was removed.')
        return result

    # -- partition colouring and ghost cells ------------------------------- #

    def _colour_combo(self):
        """The Colour by control of the Elements panel (the one control)."""
        panel = self.elements()
        return getattr(panel, '_colour', None)

    def set_partition_colour(self, on: bool) -> bool:
        """Colour the mesh by partition through the Elements panel's Colour
        by control (``Mesh.ColorCarousel`` 3); that control offers a colouring
        only when the mesh has more than one value of it."""
        combo = self._colour_combo()
        if combo is None:
            self._say('The Elements panel is not open on this case.')
            return False
        want = PARTITION_COLOUR if on else 1
        panel = self.elements()
        if on and panel is not None and hasattr(panel, 'showColoured') \
                and panel.source() is None:
            # DP-9309. Nothing is drawn to colour yet: draw it first.
            refusals = []

            def refused(reason=''):
                # DP-9579. Now, or once the mesh is read beside the window.
                refusals.append(reason)
                self._say(reason or NOT_PARTITIONED)

            panel.showColoured(want, refused)
            if refusals:
                return False
            self._say('Mesh colour: by partition.')
            return True
        index = combo.findData(want)
        if index < 0:
            self._say(NOT_PARTITIONED if on else
                      'Colour by entity is not offered for this mesh.')
            return False
        combo.setCurrentIndex(index)
        self._say('Mesh colour: %s.' % ('by partition' if on else
                                        'by elementary entity'))
        return True

    def partition_colour(self) -> bool:
        combo = self._colour_combo()
        if getattr(self.elements(), '_wantColour', None) == PARTITION_COLOUR:
            return True
        return combo is not None and combo.currentData() == PARTITION_COLOUR

    def set_ghost_cells(self, on: bool) -> bool:
        """Create ghost cells when partitioning (``Mesh.PartitionCreateGhostCells``)."""
        client = self.client()
        if client is None:
            self._say('Open a project first.')
            return False
        from foammesh.core.gmsh.option_catalogue import (
            OVERRIDES_FIELD, overrides_from_text, overrides_to_text)
        from foammesh.view import facade_client

        values = client.field_values((OVERRIDES_FIELD,))
        raw = values.get(OVERRIDES_FIELD)
        stored = overrides_from_text(getattr(raw, 'value', raw))
        if on:
            stored[GHOST_OPTION] = 1
        else:
            stored.pop(GHOST_OPTION, None)
        patch = {OVERRIDES_FIELD: overrides_to_text(stored)}
        refused = facade_client.patch_refusal(client, patch)    # DP-7925
        if refused:
            self._say('Ghost cells not changed: %s' % refused)
            return False
        facade_client.submit(client, 'configuration.patch', {'patch': patch})
        self._say('Ghost cells: %s.' % ('on' if on else 'off'))
        return True

    def ghost_cells(self) -> bool:
        client = self.client()
        if client is None:
            return False
        try:
            from foammesh.core.gmsh.option_catalogue import (
                OVERRIDES_FIELD, overrides_from_text)
            raw = client.field_values((OVERRIDES_FIELD,)).get(OVERRIDES_FIELD)
            stored = overrides_from_text(getattr(raw, 'value', raw))
            return bool(int(float(stored.get(GHOST_OPTION, 0))))
        except Exception:                             # noqa: BLE001
            return False

    # -- the previews other panels compute --------------------------------- #

    def connect_previews(self, *panels) -> int:
        """Connect the panels that preview something to the viewport layers.

        Each panel is connected once; the number newly connected is returned.
        """
        count = 0
        # DP-6407. Held weakly: the dock lives with the window, so a strong
        # list kept every closed case's structure and geometry-build panels,
        # and through them their Gmsh pages, alive after File > Close.
        self._connected = [ref for ref in self._connected if ref() is not None]
        for panel in panels:
            if panel is None or any(ref() is panel for ref in self._connected):
                continue
            if hasattr(panel, 'sweepPreview'):
                # DP-6407. A plain function: PySide keeps a reference for
                # good for each signal connected to a non-QObject's method.
                panel.sweepPreview.connect(weak_slot(self.show_sweep))
                count += 1
            if hasattr(panel, 'qualificationChanged'):
                panel.qualificationChanged.connect(weak_slot(self.show_qualification))
                count += 1
            self._connected.append(weakref.ref(panel))
        return count

    def show_sweep(self, segments) -> int:
        shown = self.sweep.show(segments)
        self._say('Sweep preview: %d segments.' % shown)
        return shown

    def show_qualification(self, colours) -> dict:
        self._unpainted = {}
        painted = self.qualify.show(colours)
        self._say('Transfinite preview: %d entities painted.' % len(painted))
        if colours and self.entity_map() is None:
            self._draw_to_paint(dict(colours))
        return painted

    def _draw_to_paint(self, colours) -> None:
        """DP-8699. The answer names the volumes of a model that is not drawn
        yet: have it drawn, and paint it then."""
        source = self.source()
        drawn = getattr(source, 'modelDrawn', None)
        if drawn is None:
            return
        if self._asked is None or self._asked() is not source:
            self._asked = weakref.ref(source)
            drawn.connect(weak_slot(self._paint_now))
        self._unpainted = colours
        source.showModel()

    def _paint_now(self) -> None:
        if self._unpainted:
            self.show_qualification(self._unpainted)

    def show_reclassify_edges(self, result) -> int:
        """Draw the edges ``session.reclassify_edges`` returned."""
        edges = (result or {}).get('edges') or []
        shown = self.reclassify.show(edges)
        self._say('Reclassify 2D would cut along %d edges%s.' % (
            (result or {}).get('count', shown),
            ' (the first %d are drawn)' % shown
            if (result or {}).get('truncated') else ''))
        return shown

    def clear_previews(self) -> None:
        self._unpainted = {}
        self.sweep.clear()
        self.qualify.clear()
        self.reclassify.clear()
        self._say('Previews cleared.')

    def state(self) -> dict:
        """What the form and the API show of the dock."""
        return {
            'bounding_boxes': {'shown': self.bounding.shown(),
                               'count': len(self.bounding.boxes())},
            'placement': {'active': self.placement.active(),
                          **self.placement.placement.state(),
                          'placed': len(self.placement.placed()),
                          'points': self.point_count(),           # DP-9321
                          'can_undo': self.can_undo_point()},
            'partition_colour': self.partition_colour(),
            'ghost_cells': self.ghost_cells(),
            'sweep_segments': self.sweep.count,
            'transfinite_painted': len(self.qualify.painted),
            'reclassify_edges': self.reclassify.count,
            'status': self.status or self.placement.status(),
        }
