"""What checkMesh flagged, drawn over the mesh it flagged.

Plan 37 UF18. A check's point sets (``unusedPoints``, ``shortEdges``,
``nearPoints``, ...) are drawn as points and its face and cell sets as the
surfaces checkMesh wrote for them -- never one as the other -- and each
carries a label with its check's name, anchored in the world like the region
labels (``rendering/region_labels.py``) so it follows the camera and reads on
every theme.

The geometry comes from the mesh worker (``quality.check_highlights``), which
has already held it to the budgets of ``core.quality.check_artifacts``. The
layer holds it to them again: a highlight is drawn in the window's process,
and a payload that was not built by that worker must not be able to put an
unbounded actor into the viewport. The layer is keyed by the check revision
it was built from: a highlight from another revision clears what was shown,
so two runs' sets are never on screen together.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from foammesh.core.mesh.bent_faces import turn
from foammesh.rendering.render_style import paintInFront

FONT_SIZE = 12
POINT_SIZE = 9.0
SURFACE_OPACITY = 0.85

_FALLBACK_TEXT = '#e8ebef'
_FALLBACK_BACKGROUND = '#1f2328'
_FALLBACK_POINTS = '#f0b400'
_FALLBACK_SURFACE = '#e5534b'
_BACKGROUND_OPACITY = 0.75


def label_text(highlight: dict) -> str:
    """``nonOrthoFaces · 760 faces`` / ``unusedPoints · 1 point``."""
    name = str(highlight.get('check') or highlight.get('name') or 'check')
    if highlight.get('kind') == 'surface':
        count = int(highlight.get('polygon_count') or 0)
        noun = 'face' if count == 1 else 'faces'
    else:
        count = int(highlight.get('point_count') or 0)
        noun = 'point' if count == 1 else 'points'
    return f'{name} · {count:,} {noun}'


def _token(name: str, fallback: str) -> str:
    try:
        from foammesh.app import app

        tokens = app.themeManager.tokens if app.themeManager else None
        value = tokens.values.get(name) if tokens is not None else None
        if value:
            return str(value)
    except Exception:                                         # noqa: BLE001
        pass
    return fallback


def _rgb(name: str, fallback: str):
    try:
        from foammesh.view.theming.vtk_theme import rgb

        return rgb(_token(name, fallback))
    except Exception:                                         # noqa: BLE001
        value = fallback.lstrip('#')
        return tuple(int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


class HighlightOverBudget(ValueError):
    """A highlight larger than the viewport budget was handed to the layer."""

    def __init__(self, name: str, message: str):
        super().__init__(message)
        self.name = name
        self.reason = 'over_budget_geometry'


def _budget_check(highlight: dict, points, polygons) -> None:
    from foammesh.core.quality.check_artifacts import (
        MAX_HIGHLIGHT_POINTS, MAX_HIGHLIGHT_POLYGONS,
    )

    name = str(highlight.get('name'))
    if len(points) > MAX_HIGHLIGHT_POINTS:
        raise HighlightOverBudget(
            name, f'{name}: {len(points):,} points is over the '
                  f'{MAX_HIGHLIGHT_POINTS:,}-point highlight budget')
    count = int(highlight.get('polygon_count') or 0)
    if count > MAX_HIGHLIGHT_POLYGONS:
        raise HighlightOverBudget(
            name, f'{name}: {count:,} faces is over the '
                  f'{MAX_HIGHLIGHT_POLYGONS:,}-face highlight budget')


def highlight_actors(highlight: dict, values: dict) -> list:
    """``[geometry actor, label actor]`` for one worker highlight."""
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray,
    )
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
    from vtkmodules.vtkRenderingCore import (
        vtkActor, vtkCoordinate, vtkPolyDataMapper, vtkTextActor,
    )

    points = np.ascontiguousarray(
        np.asarray(values[highlight['points_key']], dtype=np.float64)
        .reshape(-1, 3))
    polygons = None
    if highlight.get('kind') == 'surface':
        polygons = np.asarray(values[highlight['polygons_key']],
                              dtype=np.int64)
    _budget_check(highlight, points, polygons)

    vtk_points = vtkPoints()
    vtk_points.SetData(numpy_to_vtk(points, deep=True))
    data = vtkPolyData()
    data.SetPoints(vtk_points)
    cells = vtkCellArray()
    if polygons is not None:
        cells.SetCells(int(highlight.get('polygon_count') or 0),
                       numpy_to_vtkIdTypeArray(
                           np.ascontiguousarray(polygons), deep=True))
        data.SetPolys(cells)
        turn(data)                                              # DP-8665
    else:
        count = len(points)
        legacy = np.empty(2 * count, dtype=np.int64)
        legacy[0::2] = 1
        legacy[1::2] = np.arange(count)
        cells.SetCells(count, numpy_to_vtkIdTypeArray(legacy, deep=True))
        data.SetVerts(cells)

    mapper = vtkPolyDataMapper()
    mapper.SetInputData(data)
    mapper.ScalarVisibilityOff()
    # Drawn on the mesh's own faces: pull it forward so it is not z-fought.
    paintInFront(mapper)
    actor = vtkActor()
    actor.SetMapper(mapper)
    prop = actor.GetProperty()
    if polygons is not None:
        prop.SetColor(*_rgb('status.error', _FALLBACK_SURFACE))
        prop.SetOpacity(SURFACE_OPACITY)
        prop.EdgeVisibilityOn()
        prop.SetEdgeColor(*_rgb('status.error', _FALLBACK_SURFACE))
        actor.SetObjectName('checkHighlightSurface')
    else:
        prop.SetColor(*_rgb('status.warning', _FALLBACK_POINTS))
        prop.SetPointSize(POINT_SIZE)
        prop.SetRenderPointsAsSpheres(True)
        actor.SetObjectName('checkHighlightPoints')
    actor.PickableOff()

    label = vtkTextActor()
    label.SetInput(label_text(highlight))
    middle = vtkCoordinate()
    middle.SetCoordinateSystemToWorld()
    middle.SetValue(*(points.mean(axis=0) if len(points)
                      else (0.0, 0.0, 0.0)))
    # So many pixels from the middle of the set: `keep_apart` moves it.
    anchor = label.GetPositionCoordinate()
    anchor.SetCoordinateSystemToViewport()
    anchor.SetReferenceCoordinate(middle)
    anchor.SetValue(0.0, 0.0)
    label.SetObjectName('checkHighlightLabel')
    text = _rgb('tooltip.foreground', _FALLBACK_TEXT)
    style = label.GetTextProperty()
    style.SetFontSize(FONT_SIZE)
    style.SetColor(*text)
    style.SetBackgroundColor(*_rgb('tooltip.background',
                                   _FALLBACK_BACKGROUND))
    style.SetBackgroundOpacity(_BACKGROUND_OPACITY)
    style.SetFrame(True)
    style.SetFrameColor(*text)
    style.SetJustificationToCentered()
    style.SetVerticalJustificationToBottom()
    label.PickableOff()
    return [actor, label]


#: Pixels of a label's plate beyond its text, and between two plates.
_PLATE, _APART = 4.0, 4.0


def keep_apart(labels, renderer, taken=()) -> list:
    """Move *labels*, each as little as it can, so that none lies on another
    (DP-8714) or on one of the boxes *taken*, what stands over the view
    (DP-8832); their boxes in pixels, y up.

    The middles of two sets are often the same place of the model, or close
    to it when all of it is in view.
    """
    from foammesh.rendering.label_style import step_aside
    from foammesh.rendering.worst_labels import _measure

    placed, size = [], renderer.GetSize()
    for label in labels:
        anchor = label.GetPositionCoordinate()
        x, y = anchor.GetReferenceCoordinate().GetComputedDoubleViewportValue(
            renderer)[:2]
        wide, high = _measure(label, renderer)
        x0, x1 = x - wide / 2 - _PLATE, x + wide / 2 + _PLATE
        low, high = y - _PLATE, y + high + _PLATE
        dx, dy = step_aside((x0, low, x1, high), [*taken, *placed], size,
                            _APART)
        if tuple(anchor.GetValue()[:2]) != (dx, dy):
            anchor.SetValue(dx, dy)
        placed.append((x0 + dx, low + dy, x1 + dx, high + dy))
    return placed


@dataclass(eq=False)
class CheckHighlightLayer:
    """The check highlights one viewport shows, for one check revision.

    *add* and *remove* put an actor into and take it out of the viewport --
    ``DisplayControl.addOverlay`` / ``removeOverlay`` in the window, which
    keeps them out of the Display Control list.
    """

    add: object
    remove: object
    revision: str = ''
    #: What draws them: with it no label lies on another (DP-8714).
    renderer: object = None
    #: ``keep_out()`` -> the boxes that stand over the view (DP-8832).
    keep_out: object = None
    _observer: object = None
    _shown: dict = field(default_factory=dict)
    #: DP-8724. Each highlight without a section and where its label stands
    #: then; and the section in force (`model_cut.ModelCut`,
    #: `highlight_cut.WholeCellCut`) or None.
    _whole: dict = field(default_factory=dict)
    _cut: object = None
    #: The sets of which the section leaves nothing.
    _gone: set = field(default_factory=set)

    def shown(self) -> tuple[str, ...]:
        return tuple(self._shown)

    def cutBy(self, cut) -> None:
        """DP-8724. Leave of the highlights, now and from now on, what the
        section leaves of the mesh; None shows them whole again."""
        self._cut = cut
        for name in self._shown:
            self._cutOne(name)

    def _cutOne(self, name) -> None:
        """The label stands at the middle of what is left of its set, and
        goes with the last of it."""
        from foammesh.rendering.highlight_cut import middle

        (drawn, label), (data, at) = self._shown[name], self._whole[name]
        if self._cut is not None:
            data = self._cut.apply(data)
            at = middle(data)
        drawn.GetMapper().SetInputData(data)
        self._keepLabel(name, label, at is not None)
        if at is not None:
            label.GetPositionCoordinate().GetReferenceCoordinate().SetValue(
                *at)

    def _keepLabel(self, name, label, kept) -> None:
        (self._gone.discard if kept else self._gone.add)(name)
        label.SetVisibility(kept)

    def previewCut(self, planes) -> None:
        """A dragged plane clips what `cutProps` gives in the renderer: the
        label of a set that is all in the half taken away goes too."""
        for name, (_drawn, label) in self._shown.items():
            x0, x1, y0, y1, z0, z1 = self._whole[name][0].GetBounds()
            corners = [(x, y, z) for x in (x0, x1) for y in (y0, y1)
                       for z in (z0, z1)]
            self._keepLabel(name, label, all(
                any(plane.EvaluateFunction(at) >= 0.0 for at in corners)
                for plane in planes))

    def cutProps(self) -> list:
        return [drawn for drawn, _label in self._shown.values()]

    def faces(self) -> int:
        return sum(data.GetNumberOfCells()
                   for data, _at in self._whole.values())

    def show(self, result: dict) -> list[dict]:
        """Draw the worker's highlights; return what could not be drawn.

        A result of another revision replaces everything shown: the sets of
        two checks are never drawn over one another.
        """
        revision = str(result.get('revision') or '')
        if revision != self.revision:
            self.clear()
            self.revision = revision
        refused = [dict(item) for item in result.get('refused') or ()]
        values = result.get('values') or {}
        for highlight in result.get('highlights') or ():
            name = str(highlight.get('name'))
            try:
                actors = highlight_actors(highlight, values)
            except HighlightOverBudget as refusal:
                refused.append({'name': name, 'reason': refusal.reason,
                                'message': str(refusal)})
                continue
            except (KeyError, ValueError, TypeError) as error:
                refused.append({'name': name, 'reason': 'unreadable',
                                'message': str(error)})
                continue
            self.hide(name)
            self._shown[name] = actors
            self._whole[name] = (
                actors[0].GetMapper().GetInput(),
                actors[1].GetPositionCoordinate().GetReferenceCoordinate()
                .GetValue()[:3])
            if self._cut is not None:
                self._cutOne(name)
            self._follow()
            for actor in actors:
                self.add(actor)
        return refused

    def hide(self, name: str) -> None:
        self._whole.pop(str(name), None)
        self._gone.discard(str(name))
        for actor in self._shown.pop(str(name), ()):
            self.remove(actor)
        self._follow()

    def _follow(self) -> None:
        """Lay the labels out before each picture while there are any."""
        if self.renderer is None or bool(self._shown) == (
                self._observer is not None):
            return
        if self._shown:
            self._observer = self.renderer.AddObserver(
                'StartEvent', lambda _o, _e: self.relayout())
        else:
            self.renderer.RemoveObserver(self._observer)
            self._observer = None

    def relayout(self) -> list:
        """Keep the labels apart for the camera as it is now."""
        from foammesh.rendering import label_pass

        if label_pass.capturing():
            return []       # the tiles of a picture move the camera
        return keep_apart([label for name, (_set, label)
                           in self._shown.items() if name not in self._gone],
                          self.renderer,
                          self.keep_out() if callable(self.keep_out) else ())

    def clear(self) -> None:
        for name in list(self._shown):
            self.hide(name)


# -- Plan 48 GM12: failed cells on a mesh from outside (plan 4.14) -------------- #

#: Below this SICN a cell is listed as poor when the caller gives no limit.
DEFAULT_SICN_LIMIT = 0.1


def gmsh_failed_cells(arrays: dict, lookup=None, *,
                      sicn_limit: float = DEFAULT_SICN_LIMIT) -> dict:
    """The cells that fail the checks that can be run now, and what cannot.

    *arrays* are a file's quality arrays
    (:func:`foammesh.core.gmsh.element_quality.measure_file`).  What is run on
    the numbers is **measured**: cells with a non-positive Jacobian
    (``minDetJac`` <= 0, inverted) and cells below *sicn_limit* (SICN).  What
    the *run* flagged -- Gmsh's own failure tags, checkMesh's sets -- is in the
    project's record only; with no record it is **unavailable**, with the
    reason, and no list is made up.  The 3D elements are judged on a volume
    mesh and the surface elements on a surface one.
    """
    import numpy as np

    from foammesh.core import provenance
    from foammesh.core.gmsh import quality

    dims = np.asarray(arrays.get('gmshEntityDim', ()))
    judged = int(dims.max()) if len(dims) else 0
    mask = dims == judged
    tags = np.asarray(arrays.get('gmshElementTag', ()))[mask]
    centroids = (np.asarray(arrays['__centroids'])[mask]
                 if '__centroids' in arrays else None)
    measured = {'dimension': judged, 'cells': int(mask.sum())}
    sicn = arrays.get('gmshSICN')
    jac = arrays.get('gmshMinDetJac')
    if sicn is not None:
        block = quality.block_from_arrays(
            'sicn', np.asarray(sicn)[mask], tags, sicn_limit,
            centroids=centroids)
        measured['sicn'] = {'limit': float(sicn_limit),
                            'below': block['below_threshold'],
                            'minimum': block['minimum'],
                            'worst': block['offending'][:50]}
    if jac is not None:
        values = np.asarray(jac, dtype=np.float64)[mask]
        bad = np.nonzero(np.isfinite(values) & (values <= 0.0))[0]
        measured['inverted'] = {
            'count': int(len(bad)),
            'tags': [int(t) for t in tags[bad][:1000]],
            'centroids': ([] if centroids is None else
                          [list(map(float, c)) for c in centroids[bad][:1000]]),
        }
    unavailable = {}
    if lookup is not None:
        unavailable['gmsh'] = provenance.failed_elements(
            lookup, 'gmsh').to_dict()
        unavailable['checkMesh'] = provenance.failed_elements(
            lookup, 'checkMesh').to_dict()
    else:
        for source in ('gmsh', 'checkMesh'):
            unavailable[source] = provenance.unavailable(
                provenance.NO_FAILURE_TAGS).to_dict()
    return {'measured': measured, 'run_failure_tags': unavailable}
