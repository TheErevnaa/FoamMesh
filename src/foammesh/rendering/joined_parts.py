"""Many small parts drawn as a few (DP-8505).

MEASURED with a part of 906 faces (906 surfaces and their 906 outlines, all
see-through): 0.65 to 0.9 s a picture, nearly all of it the 1,812 draw calls
of each layer of the depth peeling. The triangles are few.

The parts that look alike but for their colour and opacity are drawn by one
actor that carries both per cell (MEASURED: 1.1 s a picture became 0.045 s).
The parts themselves are hidden for the length of a frame only: picks, colours,
the eye buttons and the names go on working on them, and nobody outside a
frame meets the joined picture. It is kept from frame to frame as long as no
part has changed. A hidden part is not drawn, so nothing else brings its data
up to date: every frame does that here first, as drawing would (DP-8541).

No Qt here; ``RenderingWidget`` says when a frame begins and ends.
"""
from __future__ import annotations

import logging

from vtkmodules.vtkCommonCore import reference

logger = logging.getLogger(__name__)

#: Fewer parts than this are drawn as they are: joining saves nothing.
MIN_PARTS = 100
#: A part of more cells than this is left to ``interaction_lod``, and a scene
#: of more in all is not copied in one go on the window's thread.
MAX_PART_CELLS = 50_000
MAX_CELLS = 1_000_000
#: Parts changed at which joining anew takes longer than drawing them.
MANY_CHANGED = 100
JOINED_NAME = 'joined-parts'
#: vtkProperty's physically based shading, and vtkProp3D's world coordinates.
_PBR = 3
_WORLD = 0
_IDENTITY = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0,
             0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0)


def _place(actor) -> tuple:
    """The part's 4x4 matrix by rows.

    DP-8540. Not ``GetIsIdentity``: that stays 0 once a part has been moved,
    back at 0, 0, 0 too.
    """
    return _IDENTITY if actor.GetIsIdentity() else actor.GetMatrix().GetData()


def _state(actor, mapper, data) -> tuple:
    """All that decides how a part is drawn; another one, another picture."""
    backface = actor.GetBackfaceProperty()
    return (actor.__this__, actor.GetProperty().GetMTime(), _place(actor),
            mapper.GetMTime(), data.__this__, data.GetMTime(),
            actor.GetTexture() is None, backface is None,
            actor.GetForceOpaque(), actor.GetForceTranslucent(),
            actor.GetCoordinateSystem(), actor.GetProperty().__this__)


def _paint(p):
    """What the property has of a part's look, or None."""
    if (p.GetAmbientColor() != p.GetDiffuseColor() or p.GetNumberOfTextures()
            or p.GetInterpolation() == _PBR):
        return None
    return (
        p.GetRepresentation(), p.GetLighting(), p.GetInterpolation(),
        p.GetAmbient(), p.GetDiffuse(), p.GetSpecular(),
        p.GetSpecularPower(), p.GetSpecular() and p.GetSpecularColor(),
        p.GetLineWidth(), p.GetPointSize(), p.GetRenderLinesAsTubes(),
        p.GetRenderPointsAsSpheres(), p.GetEdgeVisibility(),
        p.GetEdgeColor(), p.GetEdgeOpacity(), p.GetEdgeWidth(),
        p.GetUseLineWidthForEdgeThickness(),
        p.GetLineStipplePattern(), p.GetLineStippleRepeatFactor(),
        p.GetVertexVisibility(), p.GetVertexColor(),
        p.GetBackfaceCulling(), p.GetFrontfaceCulling(),
        p.GetOpacity() >= 1.0)


def _look(actor, mapper, data, paint):
    """What two parts must have in common to be drawn as one, or None."""
    if (paint is None or actor.GetTexture() is not None
            or actor.GetBackfaceProperty() is not None
            or actor.GetForceTranslucent()
            or actor.GetCoordinateSystem() != _WORLD
            or not _only_moved(_place(actor))
            or data.HasAnyGhostCells() or data.HasAnyGhostPoints()
            or _coloured(mapper, data)):
        return None
    planes = mapper.GetClippingPlanes()
    return (
        paint, actor.GetForceOpaque(), _offsets(mapper),
        mapper.GetResolveCoincidentTopology(),
        tuple(planes.GetItemAsObject(at).__this__
              for at in range(planes.GetNumberOfItems())) if planes else (),
        paint[1] and _normals(actor, data))


def _normals(actor, data) -> tuple:
    """Whether the points and the cells of a part have normals.

    DP-8632. Asking each new cut took 0.2 s for 1,811 parts, nearly all of it
    Python's view of the attributes. A cut has the normals of what is cut: its
    owner notes that (`whole`), and it is asked once.
    """
    whole = actor.__dict__.get('whole')
    source = whole() if whole is not None else None
    if source is None or not source.IsA('vtkPolyData'):
        source = data
    key = source.__this__, source.GetMTime()
    held = actor.__dict__.get('_normals')
    if held is None or held[0] != key:
        held = actor.__dict__['_normals'] = (key, (
            _has_normals(source.GetPointData()),
            _has_normals(source.GetCellData())))
    return held[1]


def _has_normals(attributes) -> bool:
    at = [-1] * attributes.NUM_ATTRIBUTES
    attributes.GetAttributeIndices(at)
    return at[attributes.NORMALS] >= 0


def _only_moved(place) -> bool:
    """Whether the part is at most shifted: not turned, scaled or mirrored."""
    return all(place[at] == _IDENTITY[at]
               for at in range(16) if at not in (3, 7, 11))


def _shifted(points, place):
    """*points* where the part stands (Explode)."""
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints
    shift = (place[3], place[7], place[11])
    if not any(shift):
        return points
    moved = vtkPoints()
    moved.SetData(numpy_to_vtk(
        vtk_to_numpy(points.GetData()).astype(float) + shift, deep=1))
    return moved


def _coloured(mapper, data) -> bool:
    """Whether the part shows values, not one colour."""
    return bool(mapper.GetScalarVisibility()) and mapper.GetAbstractScalars(
        data, mapper.GetScalarMode(), mapper.GetArrayAccessMode(),
        mapper.GetArrayId(), mapper.GetArrayName(), reference(0)) is not None


def _offsets(mapper) -> tuple:
    found = []
    for name in ('Polygon', 'Line'):
        factor, units = reference(0.0), reference(0.0)
        getattr(mapper, f'GetRelativeCoincidentTopology{name}'
                        'OffsetParameters')(factor, units)
        found.append((factor.get(), units.get()))
    units = reference(0.0)
    mapper.GetRelativeCoincidentTopologyPointOffsetParameter(units)
    return (*found, (units.get(),))


def _view(actor, data):
    """The part's faces where it stands."""
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    points = _shifted(data.GetPoints(), _place(actor))
    if points is data.GetPoints():
        return data
    view = vtkPolyData()
    view.CopyStructure(data)
    view.SetPoints(points)
    normals = data.GetPointData().GetNormals()
    if normals is not None:
        view.GetPointData().SetNormals(normals)
    normals = data.GetCellData().GetNormals()
    if normals is not None:
        view.GetCellData().SetNormals(normals)
    return view


def _colours(parts):
    """The colour and opacity of each part on its cells, in the order
    vtkAppendPolyData puts them: the points of all the parts, then the
    lines, the faces and the strips."""
    import numpy as np
    from vtkmodules.util.numpy_support import numpy_to_vtk

    properties = [actor.GetProperty() for actor, _mapper, _view_of in parts]
    rows = np.array([[round(255 * value) for value in (
        *p.GetDiffuseColor(), p.GetOpacity())] for p in properties], np.uint8)
    counts = np.array([(
        view.GetNumberOfVerts(), view.GetNumberOfLines(),
        view.GetNumberOfPolys(), view.GetNumberOfStrips())
        for _actor, _mapper, view in parts])
    colours = numpy_to_vtk(np.concatenate(
        [np.repeat(rows, count, axis=0) for count in counts.T]), deep=1)
    colours.SetName('foammesh-colour')
    return colours


def _join(parts):
    """One actor that shows *parts*, ``[(actor, mapper, view)]`` alike."""
    from vtkmodules.vtkFiltersCore import vtkAppendPolyData
    from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

    append = vtkAppendPolyData()
    for _actor, _mapper, view in parts:
        append.AddInputData(view)
    append.Update()
    append.GetOutput().GetCellData().SetScalars(_colours(parts))

    first, source, _view_of = parts[0]
    mapper = vtkPolyDataMapper()
    mapper.SetInputData(append.GetOutput())
    mapper.SetStatic(True)
    mapper.ScalarVisibilityOn()
    mapper.SetScalarModeToUseCellData()
    mapper.SetColorModeToDirectScalars()
    planes = source.GetClippingPlanes()
    for at in range(planes.GetNumberOfItems() if planes else 0):
        mapper.AddClippingPlane(planes.GetItemAsObject(at))
    for name, offsets in zip(('Polygon', 'Line'), _offsets(source)):
        getattr(mapper, f'SetRelativeCoincidentTopology{name}'
                        'OffsetParameters')(*offsets)
    mapper.SetRelativeCoincidentTopologyPointOffsetParameter(
        *_offsets(source)[2])
    joined = vtkActor()
    joined.SetMapper(mapper)
    joined.GetProperty().DeepCopy(first.GetProperty())
    joined.GetProperty().SetOpacity(1.0)        # it is in the cells' colours
    joined.SetForceOpaque(first.GetForceOpaque())
    joined.PickableOff()
    joined.VisibilityOff()
    joined.SetObjectName(JOINED_NAME)
    return joined


class JoinedParts:
    """The joined picture of one renderer's many small parts, and the swap."""

    def __init__(self, renderer):
        self._renderer = renderer
        self._made_from = None
        self._joined: list = []
        self._hidden: list = []
        #: Python's own wrappers of the parts: MEASURED, 1,812 mappers and
        #: their data wrapped anew in each frame took 40 ms, held 5 ms.
        self._held: list = []
        self._views: dict = {}
        self._seen = None

    def _parts(self) -> list:
        """The visible parts small and plain enough to be joined."""
        held, self._held = self._held, []
        found, cells = [], 0
        # The renderer's own props only: a part inside an assembly has its
        # place from there.
        props = self._renderer.GetViewProps()
        if props.GetNumberOfItems() < MIN_PARTS:
            return []
        for actor in props:
            if (actor.GetClassName() != 'vtkOpenGLActor'
                    or not actor.GetVisibility()
                    or actor.GetProperty().GetOpacity() <= 0.0):
                continue
            mapper = actor.GetMapper()
            if (mapper is None
                    or mapper.GetClassName() != 'vtkOpenGLPolyDataMapper'
                    or not mapper.GetTotalNumberOfInputConnections()):
                continue
            mapper.Update()         # DP-8541; a static mapper stays as it is
            data = mapper.GetInput()
            if data is None or not data.IsA('vtkPolyData'):
                continue
            size = data.GetNumberOfCells()
            if size > MAX_PART_CELLS:
                continue
            self._held.append((actor, mapper, data))
            if not size:
                continue
            cells += size
            found.append((actor, mapper, data))
        del held        # only now, so that its wrappers were used again
        return found if (len(found) >= MIN_PARTS
                         and cells <= MAX_CELLS) else []

    def begin(self) -> int:
        """Draw the joined picture instead; the number of parts it stands for.

        The parts are compared in every frame, those of a drag too: a section
        plane or the Explode slider may be what is dragged.
        """
        if self._hidden:
            return len(self._hidden)
        parts = self._parts()
        if not parts:
            self.clear()
            return 0
        now = [_state(*part) for part in parts]
        dragged = self._seen is not None and now != self._seen
        self._seen = now
        if now != self._made_from:
            # DP-8632. Not those of new data, a cut: drawn one by one they
            # are all sent to the card first, and joined in the next frame.
            changed = sum(
                1 for state in now
                if (held := self._views.get(state[0], (None,))[0]) != state
                and (held is None or held[4:6] == state[4:6]))
            self._drop()
            if dragged and changed >= MANY_CHANGED:
                return 0    # a section or Explode drag: joined once it rests
            self._make(parts, now)
        return self._swap()

    def _make(self, parts, now) -> None:
        views, alike = {}, {}
        for (actor, mapper, data), state in zip(parts, now):
            made = self._views.get(state[0])
            if made is None or made[0] != state:
                paint = (made[3] if made is not None
                         and made[0][1:2] + made[0][-1:]
                         == state[1:2] + state[-1:]
                         else _paint(actor.GetProperty()))
                look = _look(actor, mapper, data, paint)
                made = (state, look, look and _view(actor, data), paint)
            views[state[0]] = made
            if made[1] is not None:
                alike.setdefault(made[1], []).append((actor, mapper, made[2]))
        for same in alike.values():
            if len(same) > 1:
                joined = _join(same)
                self._renderer.AddActor(joined)
                self._joined.append((joined, [part[0] for part in same]))
        self._views, self._made_from = views, now

    def _swap(self) -> int:
        for joined, actors in self._joined:
            joined.VisibilityOn()
            for actor in actors:
                actor.VisibilityOff()
                self._hidden.append(actor)
        return len(self._hidden)

    def end(self) -> None:
        """The parts themselves again."""
        if not self._hidden:
            return
        for joined, _actors in self._joined:
            joined.VisibilityOff()
        for actor in self._hidden:
            actor.VisibilityOn()
        self._hidden = []

    def _drop(self) -> None:
        for joined, _actors in self._joined:
            self._renderer.RemoveActor(joined)
        self._joined, self._made_from = [], None

    def clear(self) -> None:
        self.end()
        self._drop()
        self._held, self._views, self._seen = [], {}, None


__all__ = ['JOINED_NAME', 'JoinedParts', 'MAX_CELLS', 'MAX_PART_CELLS',
           'MIN_PARTS']
