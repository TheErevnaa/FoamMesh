"""A Gmsh plugin's result drawn in the viewport (Plan 41 GN20).

The runner writes every view a plugin made as ``plugin_view_<tag>.vtu`` with one
array, ``value``, on the points or on the cells.  :class:`GmshPluginView` reads
one, colours it by ``value`` between its own minimum and maximum, and puts it in
the scene through the viewport widget only (``addActor``, ``removeActor``,
``refresh``), like :class:`GmshEntityView` and :class:`GmshMeshView`.

DP-8742. Each view has a colour scale of its own beside it, over the table that
colours it, and the window reads from :func:`shown_in` what is on the screen
for its caption and value labels.
"""
from __future__ import annotations

import itertools
import math
import weakref
from dataclasses import dataclass, replace

from foammesh.core.mesh.bent_faces import turn
from foammesh.support import colour_standard

LEGEND_KEY = 'gmshView'
#: ``View.IntervalsType`` of Gmsh whose colours are filled bands.
FILLED = 3


@dataclass(frozen=True)
class ShownView:
    """What the caption and the value labels say of one view."""

    name: str
    count: int
    kind: str                      # 'cells' or 'nodes'
    mean: float
    lowest: tuple                  # (value, (x, y, z))
    highest: tuple


def _owners(view) -> list:
    held = getattr(view, 'gmshResultViews', None)
    return list(held) if isinstance(held, weakref.WeakSet) else []


def shown_in(view) -> list:
    """The :class:`ShownView` of every Gmsh view drawn in *view*, the one put
    there last first."""
    found = []
    for owner in _owners(view):
        found += owner.shown()
    return [one for _order, one in sorted(found, key=lambda item: -item[0])]


def clear_in(view) -> bool:
    """Take every Gmsh view out of *view*; whether there was one."""
    owners = [owner for owner in _owners(view) if owner.keys()]
    for owner in owners:
        owner.clear()
    return bool(owners)


def _facts(grid, array, name):
    """The :class:`ShownView` of *grid*, or None without a number in it."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if array is None:
        return None
    values = np.asarray(vtk_to_numpy(array), dtype=np.float64).ravel()
    real = np.flatnonzero(np.isfinite(values))
    if not real.size:
        return None
    of_points = grid.GetPointData().GetArray('value') is array

    def at(index):
        if of_points:
            place = grid.GetPoint(index)
        else:
            box = grid.GetCell(index).GetBounds()
            place = tuple((box[i] + box[i + 1]) / 2.0 for i in (0, 2, 4))
        return float(values[index]), tuple(place)

    kept = values[real]
    return ShownView(str(name or ''), int(kept.size),
                     'nodes' if of_points else 'cells', float(kept.mean()),
                     at(int(real[int(kept.argmin())])),
                     at(int(real[int(kept.argmax())])))


class GmshPluginView:
    """The plugin results on show, by view tag (or ``dim:tag`` for entities)."""

    _numbers = itertools.count(1)
    _orders = itertools.count(1)

    def __init__(self, view, changed=None):
        self._view = view
        self._changed = changed         # called when the window took them away
        self._actors: dict = {}
        self._facts: dict = {}
        self._tables: dict = {}
        self._number = next(GmshPluginView._numbers)
        self.ranges: dict = {}
        self._register()
        colour_standard.subscribe(self._standard_changed)

    def _register(self) -> None:
        held = getattr(self._view, 'gmshResultViews', None)
        if not isinstance(held, weakref.WeakSet):
            held = weakref.WeakSet()
            try:
                self._view.gmshResultViews = held
            except AttributeError:
                return
        held.add(self)

    def _legend_key(self, key) -> str:
        return f'{LEGEND_KEY}:{self._number}:{key}'

    def _tell(self, on: bool) -> None:
        signal = getattr(self._view, 'gmshResultsChanged', None)
        if signal is not None:
            try:
                signal.emit(on)
            except RuntimeError:                # the widget is gone
                pass

    def shown(self) -> list:
        """``[(order, ShownView)]`` of what is drawn now."""
        return list(self._facts.values())

    def keys(self) -> list:
        return sorted(self._actors, key=str)

    def actor(self, key):
        return self._actors.get(key)

    def show(self, key, vtu_path, name: str = '', scale=None) -> dict:
        """Draw *vtu_path* under *key*; replaces what *key* showed before.

        *scale* is what the view's own options say of its colours
        (``plugin_session_v1.drawn_as``): the range, the number of filled
        bands, a logarithmic axis, and whether it has a scale at all."""
        from vtkmodules.vtkFiltersGeometry import vtkDataSetSurfaceFilter
        from vtkmodules.vtkIOXML import vtkXMLUnstructuredGridReader
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

        self.hide(key, refresh=False)
        reader = vtkXMLUnstructuredGridReader()
        reader.SetFileName(str(vtu_path))
        reader.Update()
        grid = reader.GetOutput()
        surface = vtkDataSetSurfaceFilter()
        surface.SetInputData(grid)
        surface.Update()
        data = surface.GetOutput()
        turn(data)                                              # DP-8665
        point_values = grid.GetPointData().GetArray('value')
        cell_values = grid.GetCellData().GetArray('value')
        array = point_values if point_values is not None else cell_values
        name = str(name or (f'View {key}'))
        said = dict(scale or {})
        facts = _facts(grid, array, name)
        low, high = ((facts.lowest[0], facts.highest[0])
                     if facts is not None else (0.0, 1.0))
        if (said.get('low') is not None and said.get('high') is not None
                and said['high'] > said['low']):
            low, high = float(said['low']), float(said['high'])
        one_value = high <= low
        if one_value:
            # The value in the middle, so that the one number is the value.
            half = 0.5 * (abs(low) or 1.0)
            low, high = low - half, low + half
        log = bool(said.get('log')) and low > 0.0
        bands = (int(said.get('count') or 0)
                 if said.get('intervals') == FILLED else 0)
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(data)
        if array is not None:
            mapper.SetScalarModeToUsePointFieldData() \
                if point_values is not None else \
                mapper.SetScalarModeToUseCellFieldData()
            mapper.SelectColorArray('value')
            table = self._table(low, high, bands, log)
            self._tables[key] = (table, low, high, bands, log)
            mapper.SetLookupTable(table)
            mapper.SetScalarRange(low, high)
            mapper.ScalarVisibilityOn()
            if point_values is not None:
                # The value between two nodes, not a mix of their colours.
                mapper.InterpolateScalarsBeforeMappingOn()
        actor = vtkActor()
        actor.SetMapper(mapper)
        actor.SetObjectName('gmshPluginResult_%s' % key)
        actor.GetProperty().SetLineWidth(2.0)
        actor.GetProperty().SetPointSize(8.0)
        actor.GetProperty().SetRenderPointsAsSpheres(True)
        self._view.addActor(actor)
        self._actors[key] = actor
        self.ranges[key] = (float(low), float(high))
        if facts is not None:
            self._facts[key] = (next(GmshPluginView._orders), facts)
        if array is not None and said.get('show', True):
            self._add_legend(key, table, name, 1 if one_value else 5)
        self._tell(True)
        self._view.refresh()
        return {'key': key, 'name': name, 'cells': data.GetNumberOfCells(),
                'range': self.ranges[key]}

    def hide(self, key, *, refresh: bool = True) -> bool:
        actor = self._actors.pop(key, None)
        self.ranges.pop(key, None)
        self._facts.pop(key, None)
        self._tables.pop(key, None)
        if actor is None:
            return False
        self._view.removeActor(actor)
        drop = getattr(self._view, 'removeLegend', None)
        if drop is not None:
            drop(self._legend_key(key))
        if refresh:
            self._tell(False)
            self._view.refresh()
        return True

    def clear(self) -> None:
        had = bool(self._actors)
        for key in list(self._actors):
            self.hide(key, refresh=False)
        if had:
            self._tell(False)
            if self._changed is not None:
                self._changed()
        self._view.refresh()

    # -- the colours and their scale (DP-8742) ----------------------------- #

    @staticmethod
    def _table(low, high, bands, log):
        """The colour standard on the view's range, in the view's own bands."""
        standard = None
        if bands > 0:
            standard = replace(colour_standard.current(), bands=max(
                colour_standard.MIN_BANDS,
                min(bands, colour_standard.MAX_BANDS)))
        return colour_standard.lookup_table('plugin', low, high, log=log,
                                            standard=standard)

    def _standard_changed(self, _standard=None) -> None:
        """A table with bands of its own is not among those the standard
        refills."""
        for table, low, high, bands, log in self._tables.values():
            if bands <= 0:
                continue
            fresh = self._table(low, high, bands, log)
            table.SetNumberOfTableValues(fresh.GetNumberOfTableValues())
            for i in range(fresh.GetNumberOfTableValues()):
                table.SetTableValue(i, *fresh.GetTableValue(i))
            table.Modified()

    def _add_legend(self, key, table, name, labels) -> None:
        put = getattr(self._view, 'addLegend', None)
        if put is None:
            return
        from vtkmodules.vtkRenderingAnnotation import vtkScalarBarActor

        bar = vtkScalarBarActor()
        bar.SetObjectName('gmshViewLegend_%s' % key)
        bar.SetLookupTable(table)
        bar.SetTitle(name)
        bar.SetNumberOfLabels(labels)
        bar.SetLabelFormat('%.3g')
        bar.UnconstrainedFontSizeOn()
        bar.SetTitleRatio(0.5)
        bar.SetBarRatio(0.25)
        bar.SetWidth(0.2)
        bar.SetHeight(0.45)
        from foammesh.app import app
        tokens = getattr(getattr(app, 'themeManager', None), 'tokens', None)
        if tokens is not None:
            from foammesh.view.theming.vtk_theme import apply_scalar_bar_theme
            apply_scalar_bar_theme(bar, tokens)
        put(self._legend_key(key), bar)
