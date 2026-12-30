"""The quality views of the window (Plan 43 LY10).

Owns, for one main window:

* the Mesh quality tab's layout (A, B or C), remembered per user (in the View menu's record);
* the worst values written on the model and the statistics caption, both on
  by default, switched from View > Labels and snapshots;
* the link to the View > Mesh quality entries (LY8 builds them).

The numbers are worked out by ``core.quality.worst_values`` (no Qt); the
actors are ``rendering.worst_labels``. This class only reads what the window
already holds (the quality colouring, the deviation colouring, the cell the
reader selected) and keeps the two in step.
"""
from __future__ import annotations

import logging
from datetime import date

import numpy as np
from PySide6.QtCore import QObject
from vtkmodules.util.numpy_support import vtk_to_numpy

from foammesh.core.case.project_files import case_name
from foammesh.core.quality import worst_values as wv
from foammesh.core.quality.verdict import verdict_source
from foammesh.rendering.gmsh_plugin_view import shown_in
from foammesh.rendering.highlight_cut import MarkedCell
from foammesh.rendering.worst_labels import WorstLabelLayer
from foammesh.view.display_control import view_modes
from foammesh.view.main_window.mesh_quality_tab import (
    LAYOUT_MODES, LAYOUT_NAMES)

logger = logging.getLogger(__name__)



def current_scale_name() -> str:
    """The scale the colouring uses now: the colour standard's (LY12)."""
    from foammesh.support import colour_standard
    return colour_standard.current().scale_label


def _version() -> str:
    try:
        from app_properties import APP_VERSION
        return str(APP_VERSION)
    except Exception:                                         # noqa: BLE001
        return ''


class MeshQualityViews(QObject):
    """See the module docstring."""

    def __init__(self, window, tab, settings=None) -> None:
        super().__init__(window)
        self._window = window
        self._tab = tab
        self._settings = settings
        record = self._read()
        self._worst_on = bool(record['worst_values'])
        self._caption_on = bool(record['caption'])
        self._layer = None
        self._beyond = None
        self._scale_name = None           # None: follow the colour standard
        from foammesh.support import colour_standard
        colour_standard.subscribe(self._standard_changed)
        self._state = None
        self._show_report = None
        self._observers: list = []
        tab.set_layout_mode(record['layout'])
        tab.layoutModeChanged.connect(self._layout_changed)
        self._tab_signals = False
        self.attach_tab_signals()

    def attach_tab_signals(self) -> None:
        """Follow the tab's verdict and cell list (DP-1948): the labels on a
        mesh shown plainly come from what the checkMesh report filed, so they
        change when the tab shows a verdict, a ranked list, or is cleared.
        Safe to call twice."""
        if not self._tab_signals:
            self._tab_signals = True
            self._tab.verdictChanged.connect(self.refresh)

    # -- settings ---------------------------------------------------------- #

    def _read(self) -> dict:
        """The record kept before LY8 (read once, by :meth:`bind`)."""
        reader = getattr(self._settings, 'getMeshQualityViews', None)
        try:
            return reader() if reader is not None else {
                'layout': 'B', 'worst_values': True, 'caption': True}
        except Exception:                                     # noqa: BLE001
            return {'layout': 'B', 'worst_values': True, 'caption': True}

    # -- state ------------------------------------------------------------- #

    def _beyond_on(self) -> bool:
        state = getattr(self, '_state', None)
        if state is not None:
            return bool(state.get('quality.beyond_limit'))
        return bool(self._tab._beyond_button.isChecked())

    def _set_beyond(self, data, ids) -> None:
        """Remember the cells beyond the limit; outline them while the
        Show-cells-beyond-limit choice is on."""
        self._beyond = None if data is None or ids is None else (data, ids)
        self._sync_outline()

    def _sync_outline(self) -> None:
        beyond = getattr(self, '_beyond', None)
        if beyond is None or not self._beyond_on():
            if self._layer is not None:
                self._layer.set_beyond_cells(None, None)
            return
        self.layer().set_beyond_cells(*beyond)

    def worst_values_on(self) -> bool:
        return self._worst_on

    def caption_on(self) -> bool:
        return self._caption_on

    def layer(self) -> WorstLabelLayer:
        if self._layer is None:
            self._layer = WorstLabelLayer(self._window._ui.renderingView)
            self._layer.set_enabled(self._worst_on, self._caption_on)
            # Plan 44 MF16: the labels keep inside the clear rectangle.
            feed = getattr(self._window, 'feedClearRect', None)
            if callable(feed):
                feed(self._layer)
            tool = getattr(getattr(self._window, '_displayControl', None),
                           'cutTool', None)
            follow = getattr(tool() if callable(tool) else None,
                             'followSection', None)
            if callable(follow):                                # DP-8773
                follow(self._layer)
            try:
                from foammesh.app import app
                if app.themeManager is not None:
                    app.themeManager.themeChanged.connect(
                        lambda _name: self._layer.refresh_theme())
            except Exception:                                 # noqa: BLE001
                logger.debug('theme change not followed', exc_info=True)
        return self._layer

    def subscribe(self, callback):
        """*callback(key, value)* after the worst values or the caption are
        switched (key 'worst' or 'caption'); the View menu state follows."""
        self._observers.append(callback)
        return lambda: self._observers.remove(callback)

    def _notify(self, key, value) -> None:
        for callback in list(self._observers):
            try:
                callback(key, value)
            except Exception:                                 # noqa: BLE001
                logger.debug('quality observer failed', exc_info=True)

    def set_worst_values(self, on: bool) -> None:
        self._worst_on = bool(on)
        if self._worst_on:
            self._hushed = None
        self._push('labels.worst', self._worst_on)
        self.layer().set_enabled(self._worst_on, self._caption_on)
        self.refresh()                      # the caption names the labels
        self._notify('worst', self._worst_on)

    def set_caption(self, on: bool) -> None:
        self._caption_on = bool(on)
        self._push('labels.caption', self._caption_on)
        self.layer().set_enabled(self._worst_on, self._caption_on)
        self._notify('caption', self._caption_on)

    def set_size_factor(self, factor: float) -> None:
        self.layer().set_size_factor(factor)

    def set_scale_name(self, name: str) -> None:
        self._scale_name = str(name)
        self.refresh()

    def _standard_changed(self, _standard=None) -> None:
        """The caption names the scale in use, so it follows the standard."""
        if self._scale_name is None:
            try:
                self.refresh()
            except Exception:                                 # noqa: BLE001
                logger.debug('caption refresh after a scale change failed',
                             exc_info=True)

    def scale_name(self) -> str:
        return (self._scale_name if self._scale_name is not None
                else current_scale_name())

    def _layout_changed(self, mode: str) -> None:
        self._push('quality.layout', mode)

    # -- what is on the model --------------------------------------------- #

    def select(self, element) -> None:
        """The cell selected in the Mesh quality tab gets its own tag."""
        if element:
            self._hushed = None
        layer = self.layer()
        try:
            centroid = tuple(float(c) for c in element.get('centroid'))
            value = element.get('value')
            text = ('#{0}'.format(element.get('tag'))
                    + ('' if value is None
                       else '  ' + wv.element_text(element)))
        except (TypeError, ValueError):
            layer.set_selected(None)
            return
        layer.set_selected((centroid, text,
                            self._marked(centroid, element.get('tag'))))

    def _marked(self, centre, tag) -> MarkedCell:
        """DP-8773. The cell a list names by *tag*, or its middle alone when
        the mesh on screen has no such cell there."""
        try:
            volume = self._window._meshManager.actorInfo('internalMesh')
            data = volume.dataSet()
            tags = data.GetCellData().GetArray('gmshElementTag')
            number = int(tag)
            if tags is not None:
                number = int(np.flatnonzero(vtk_to_numpy(tags) == number)[0])
            if 0 <= number < data.GetNumberOfCells():
                box = data.GetCell(number).GetBounds()
                if all(box[2 * n] <= centre[n] <= box[2 * n + 1]
                       for n in range(3)):
                    return MarkedCell(data, number)
        except (AttributeError, IndexError, TypeError, ValueError):
            pass
        return MarkedCell(at=centre)

    #: DP-9097. The check whose worst cells Reset inspection unlabelled.
    _hushed = None

    def hasMarks(self) -> bool:
        """Whether a cell is named or a pick of one is waited for."""
        return bool(self._tab._pick_element.isChecked()
                    or self.layer().selected() is not None)

    def reset(self) -> None:
        """DP-9097. Reset inspection: no label and no mark stays."""
        self._hushed = self._tab.verdict()
        self.layer().set_selected(None)
        self._tab._pick_element.setChecked(False)
        self.refresh()

    def clear(self) -> None:
        self._beyond = None
        if self._layer is not None:
            self._layer.clear()

    def refresh(self) -> None:
        """Read the colouring on screen and write its worst values."""
        try:
            self._refresh()
        except Exception:                                     # noqa: BLE001
            logger.debug('worst values not drawn', exc_info=True)
            self.clear()

    #: The parts drawn when the cells of a quality colouring were marked.
    _parts = None

    def follow_parts(self) -> None:
        """DP-8850. A part was hidden or shown: the outlines and the labels
        of its cells go and come with it."""
        if self._parts is not None and self._parts != _parts_drawn(
                self._window._meshManager):
            self.refresh()

    def _case_name(self) -> str:
        try:
            root = self._window._captureManager.caseRoot()
            # DP-8172. The working folder has the first letters only.
            return case_name(root) if root is not None else ''
        except Exception:                                     # noqa: BLE001
            return ''

    def _refresh(self) -> None:
        self._parts = None
        manager = getattr(self._window, '_meshManager', None)
        stamp = '{0} {1} {2}'.format(
            date.today().day, date.today().strftime('%b'), date.today().year)
        views = shown_in(self._window._ui.renderingView)
        away = getattr(manager, 'showsNoMesh', None)
        if callable(away) and away():
            # DP-8380. The geometry is shown alone; DP-8782: or with a view
            # of Gmsh or a size field on it, which the caption names.
            if views:
                self._show_views(views, stamp)
            else:
                self._show_colours(stamp)
            return
        readout = getattr(manager, 'deviationReadout', None)
        readout = readout() if readout is not None else None
        if readout is not None and readout.fields:
            self._show_deviation(manager, readout, stamp)
            return
        info = self._window._displayControl.meshQualityInfo()
        if info.isHighlighting():
            self._show_quality(manager, info, stamp)
            return
        if views:
            self._show_views(views, stamp)
            return
        if getattr(self._window, '_viewMode', '') == view_modes.GEOMETRY:
            self._show_colours(stamp)   # DP-8690. No cell is on the screen.
            return
        self._show_verdict(stamp)

    def _show_views(self, views, stamp) -> None:
        """DP-8742. The views of Gmsh on the model: the caption names them,
        and the lowest and the highest value of the one in front are marked."""
        self._set_beyond(None, None)
        front = views[0]
        ends = ([(front.lowest, 'value')] if front.lowest[0] == front.highest[0]
                else [(front.lowest, 'lowest'), (front.highest, 'highest')])
        layer = self.layer()
        layer.set_targets([(place, wv.format_value(value), word)
                           for (value, place), word in ends])
        layer.set_caption(wv.view_caption(
            views, case=self._case_name(), scale_name=self.scale_name(),
            version=_version(), stamp=stamp))

    def _show_colours(self, stamp) -> None:
        """DP-8782. No mesh in the picture: the caption names what colours
        the model, and there is none when nothing does."""
        colours = self._colours()
        self.clear()
        if colours:
            self.layer().set_caption(wv.plain_caption(
                case=self._case_name(), shown=' · '.join(colours),
                scale_name=self.scale_name(), version=_version(),
                stamp=stamp))

    def _colours(self) -> list:
        titles = getattr(self._window._ui.renderingView, 'legendTitles', None)
        return list(titles() or ()) if callable(titles) else []

    def _view_shown(self) -> str:
        """What the picture shows, in the words of the View mode box."""
        tool = getattr(self._window, '_renderingTool', None)
        shown = (tool.currentViewMode() if hasattr(tool, 'currentViewMode')
                 else getattr(self._window, '_viewMode', ''))
        words = ([view_modes.mode(shown).label]
                 if shown in view_modes.MODE_IDS else [])
        # DP-8677. What colours the model.
        return ' · '.join(words + self._colours())

    def _show_verdict(self, stamp) -> None:
        """A mesh shown plainly (no quality colouring): the three worst cells
        the tab lists, on every tab (section 3), and a caption of the view.

        DP-9069. The caption names what is in the picture: a measure of the
        check only while its values stand on the cells. The figures of the
        check are in the Mesh quality tab."""
        tab = self._tab
        verdict = tab.verdict()
        if verdict.get('stale'):
            self.clear()                # DP-8140. Of another mesh than this.
            return
        targets = []
        hushed = self._hushed is not None and self._hushed == verdict
        for element in () if hushed else tab.listed_elements():
            try:
                centre = tuple(float(c) for c in element['centroid'])
                value = float(element['value'])
            except (KeyError, TypeError, ValueError):
                continue
            if len(centre) != 3 or value != value:
                continue
            tag = element.get('tag')
            targets.append((centre, wv.element_text(element),
                            _suffix('cell', tag, not targets),
                            self._marked(centre, tag)))
            if len(targets) >= wv.LABEL_COUNT:
                break
        self._set_beyond(None, None)
        if not targets and not verdict.get('metrics'):
            self.clear()
            return
        layer = self.layer()
        layer.set_targets(targets)
        shown, source = [self._view_shown()], ''
        if targets and self._worst_on:
            shown.append(tab.listed_title())
            source = verdict_source(verdict)
        layer.set_caption(wv.plain_caption(
            case=self._case_name() or 'mesh',
            shown=' · '.join(filter(None, shown)), source=source,
            version=_version(), stamp=stamp))

    def _show_quality(self, manager, info, stamp) -> None:
        from foammesh.rendering.actor_info import (
            MeshQualityIndex, QUALITY_WORST_IS_LOW)

        index = info.activeIndex()
        values = info.metricValues(index)
        volume = manager.actorInfo('internalMesh')
        if values is None or volume is None or volume.dataSet() is None:
            self.clear()
            return
        high = index not in QUALITY_WORST_IS_LOW
        data = volume.dataSet()
        picks = wv.pick_worst(values, worst_is_high=high)
        drawn = getattr(manager, 'cellsDrawn', None)
        drawn = drawn() if callable(drawn) else None
        self._parts = _parts_drawn(manager)
        # DP-7718. A cell volume in the project's unit.
        factor, unit = info.shownAs(index)
        size = '' if unit == '°' else unit
        # DP-8153. A cell of a Gmsh mesh goes by its number in the mesh, as
        # in the list of the worst cells.
        tags = data.GetCellData().GetArray('gmshElementTag')
        targets = []
        for place, pick in enumerate(picks):
            if drawn is not None and not drawn[pick.index]:
                continue
            bounds = data.GetCell(pick.index).GetBounds()
            centre = ((bounds[0] + bounds[1]) / 2, (bounds[2] + bounds[3]) / 2,
                      (bounds[4] + bounds[5]) / 2)
            targets.append((centre, f'{wv.format_value(pick.value * factor)} '
                                    f'{size}'.rstrip(),
                            _suffix('cell', pick.index if tags is None else
                                    int(tags.GetTuple1(pick.index)),
                                    not place),
                            MarkedCell(data, pick.index)))
        limit = info.limitFor(index)
        beyond = None if limit is None else (
            (np.asarray(values) > float(limit)) if high
            else (np.asarray(values) < float(limit)))
        if beyond is not None and drawn is not None:
            beyond = beyond & drawn
        self._set_beyond(data, None if beyond is None
                         else np.nonzero(beyond)[0])
        label = info.METRIC_LABELS.get(index, index.value)
        layer = self.layer()
        layer.set_targets(targets)
        # DP-8729. Gmsh measures its own; the others FoamMesh works out from
        # the mesh, checked or not, and no report holds them for each cell.
        gmsh, version = index in MeshQualityIndex.gmsh(), _version()
        layer.set_caption(wv.quality_caption(
            case=self._case_name(), metric_label=str(label),
            values=np.asarray(values) * factor, unit=size,
            worst_is_high=high,
            limit=None if limit is None else float(limit) * factor,
            source='Gmsh' if gmsh else f'FoamMesh {version}'.strip(),
            scale_name=self.scale_name(), version=version if gmsh else '',
            stamp=stamp))

    def _show_deviation(self, manager, readout, stamp) -> None:
        names, arrays = [], []
        for name, field in readout.fields.items():
            names.append(name)
            arrays.append(np.asarray(field, dtype=np.float64).ravel())
        joined = np.concatenate(arrays) if arrays else np.zeros(0)
        offsets = np.cumsum([0] + [a.size for a in arrays])
        picks = wv.pick_worst(joined, by_magnitude=True)
        targets = []
        for pick in picks:
            which = int(np.searchsorted(offsets, pick.index, side='right')) - 1
            info = manager.actorInfo(names[which])
            data = info.dataSet() if info is not None else None
            if data is None:
                continue
            face = pick.index - int(offsets[which])
            tags = data.GetCellData().GetArray('gmshElementTag')
            bounds = data.GetCell(face).GetBounds()
            centre = ((bounds[0] + bounds[1]) / 2,
                      (bounds[2] + bounds[3]) / 2,
                      (bounds[4] + bounds[5]) / 2)
            targets.append((centre, wv.label_for(pick, deviation=True),
                            # DP-8770: a face of Gmsh is an element with a
                            # tag, which the hover card says.
                            _suffix(*(('face', face) if tags is None else
                                      ('element', int(tags.GetTuple1(face)))),
                                    not targets),
                            MarkedCell(data, face)))
        self._set_beyond(None, None)
        layer = self.layer()
        layer.set_targets(targets)
        # Plan 45 P2: no centred statistics caption in Deviation mode. The
        # legend's figures already say max, mean, RMS and the share within
        # tolerance; a second copy in the middle of the view was the third.
        layer.set_caption(())

    # -- the View menu's state --------------------------------------------- #

    def bind(self, state, show_report=None) -> None:
        """Follow the View menu's state (``window._viewState``), which is the
        one record of the layout, the worst values and the caption.

        The menu entries are LY8's (View > Mesh quality, View > Labels and
        snapshots); a change of one of the keys drives the tab and the layer,
        and a change made on the tab or by :meth:`set_worst_values` and
        :meth:`set_caption` is written back, so the two never disagree. A
        record this class kept before LY8 is carried over once for the keys
        the View menu has not saved.
        """
        self._state = state
        self._show_report = show_report
        legacy = self._read()
        for key, value in (('quality.layout', legacy['layout']),
                           ('labels.worst', bool(legacy['worst_values'])),
                           ('labels.caption', bool(legacy['caption']))):
            if state.get(key) == state.default(key) and value != state.get(key):
                state.set(key, value)
        if legacy != {'layout': 'B', 'worst_values': True, 'caption': True}:
            # Carried over: the old record is put back to its defaults so it
            # cannot override a later choice made in the View menu.
            writer = getattr(self._settings, 'updateMeshQualityViews', None)
            if writer is not None:
                try:
                    writer(layout='B', worst_values=True, caption=True)
                except Exception:                             # noqa: BLE001
                    logger.debug('old quality record kept', exc_info=True)
        self._worst_on = bool(state.get('labels.worst'))
        self._caption_on = bool(state.get('labels.caption'))
        self._apply('quality.layout')
        self._apply('quality.beyond_limit')
        self._apply('quality.inspect')
        tab = self._tab
        tab._beyond_button.toggled.connect(
            lambda on: self._push('quality.beyond_limit', bool(on)))
        tab.beyondFollowed.connect(
            lambda on: self._push('quality.beyond_limit', bool(on)))
        tab._pick_element.toggled.connect(
            lambda on: self._push('quality.inspect', bool(on)))
        state.subscribe(self._state_changed)
        if self._layer is not None:
            self._layer.set_enabled(self._worst_on, self._caption_on)

    def _push(self, key: str, value) -> None:
        state = getattr(self, '_state', None)
        if state is None or getattr(self, '_applying', False):
            return           # the tab answering a change the menu just made
        state.set(key, value)

    def _state_changed(self, key: str) -> None:
        if key in ('quality.layout', 'quality.taller', 'quality.beyond_limit',
                   'quality.inspect', 'labels.worst', 'labels.caption'):
            self._apply(key)

    def _apply(self, key: str) -> None:
        # While the menu's choice is being put on the tab, what the tab says
        # back is not a new choice: with nothing to show it puts its button
        # up again, and pushing that made the two flip each other until the
        # stack ran out (MF11). The choice stays in the state.
        if getattr(self, '_applying', False):
            return
        self._applying = True
        try:
            self._apply_now(key)
        finally:
            self._applying = False

    def _apply_now(self, key: str) -> None:
        state, tab = self._state, self._tab
        value = state.get(key)
        if key == 'quality.layout':
            if tab.layout_mode() != value:
                tab.set_layout_mode(value)
        elif key == 'quality.taller':
            if value and self._show_report is not None:
                self._show_report()
        elif key == 'quality.beyond_limit':
            if tab._beyond_button.isChecked() != value:
                tab._beyond_button.setChecked(value)
            self._sync_outline()
        elif key == 'quality.inspect':
            if tab._pick_element.isChecked() != value:
                tab._pick_element.setChecked(value)
        elif key == 'labels.worst':
            if self._worst_on != value:
                self.set_worst_values(value)
        elif key == 'labels.caption':
            if self._caption_on != value:
                self.set_caption(value)


def _parts_drawn(manager):
    drawn = getattr(manager, 'partsDrawn', None)
    return drawn() if callable(drawn) else None


def _suffix(kind: str, ident, first: bool) -> str:
    """The mockup's suffix: ``cell 123`` and, on the worst, ``cell 123 · worst``."""
    text = f'{kind} {ident}' if ident is not None else ''
    if first:
        text = f'{text} · worst' if text else 'worst'
    return text


def install_quality_views(window, tab, settings=None) -> MeshQualityViews:
    """The window's quality views (see :class:`MeshQualityViews`)."""
    return MeshQualityViews(window, tab, settings)
