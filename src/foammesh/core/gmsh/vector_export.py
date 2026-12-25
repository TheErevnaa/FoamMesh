"""The viewport as a vector drawing: SVG, PDF, EPS and PostScript.

Plan 41 GN17 (F-17).  Gmsh's *File > Export* writes the model view as SVG, PDF,
EPS or PS through GL2PS.  VTK's own GL2PS exporter cannot do that for a 3D
scene: on this build it writes the whole picture as one embedded bitmap.  So
the picture is built here from the geometry on screen: every polygon, line,
point and label of the renderer's actors is projected through the camera,
sorted far to near (the painter's algorithm GL2PS also uses for its simple
sort) and written as paths, so the file stays sharp at any size.

Only numpy and VTK's data objects are used; no Qt, no render pass. One
exception: EPS and PostScript know no opacity, so what is see-through is
painted into a bitmap for them (``rendering.scene_painter``, DP-8194).
"""
from __future__ import annotations

import base64
import struct
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from foammesh.core.gmsh import letter_widths
from foammesh.core.gmsh.face_order import met, put_in_order
from foammesh.rendering import label_sight, label_style
from foammesh.rendering.axis_ticks import (
    AXIS_NUMBERS, axesOnScreen, crossingNumbers, depthsOnScreen)


@dataclass
class Scene:
    """What is drawn, in screen coordinates (origin top-left, y down).

    A colour is (r, g, b); a fourth number is its opacity, where it is seen
    through (DP-8137). Such a colour may be more than full (:func:`_beyond`).
    """

    width: int
    height: int
    background: tuple = (1.0, 1.0, 1.0)
    polygons: list = field(default_factory=list)   # (depth, pts(n,2), fill, edge, edge_w)
    lines: list = field(default_factory=list)      # (depth, pts(2,2), rgb, width)
    points: list = field(default_factory=list)     # (depth, xy, rgb, size)
    #: The depths at the two ends of a line of the model, by its index, until
    #: the lines are put in order.
    line_depths: dict = field(default_factory=dict)
    #: (depth, xy, text, rgb, anchor, size_px); anchor is 'middle', 'start' or
    #: 'end'. A seventh item is the text's turn, in degrees clockwise.
    labels: list = field(default_factory=list)
    #: The box behind a text, by the index of its first line in *labels*:
    #: (pts(4,2), fill or None, frame or None, frame_w).
    boxes: dict = field(default_factory=dict)
    #: How a text is written, by its index in *labels* (DP-8713): (its width
    #: on the screen or 0, the colour of its shadow or None, bold, italic).
    looks: dict = field(default_factory=dict)
    #: Dots per inch of the window: how large a letter of a size is.
    dpi: int = 72
    #: (depth, xy, (w, h), rgba uint8 rows from the top, opacity): a bitmap,
    #: drawn over the shapes and under the labels.
    images: list = field(default_factory=list)
    #: The label font key of ``foammesh.rendering.label_style`` (Plan 43 LY15).
    font: str = 'pretendard'
    #: SVG only: leave the background clear.
    transparent: bool = False
    #: The model has something see-through in it.
    see_through: bool = False
    #: The texts, by their index in *labels*, that the screen has under its
    #: 2-D overlays: the numbers and titles of the axes box (DP-8719).
    beneath: set = field(default_factory=set)
    #: DP-8767. The labels of each text, and the area of each filled overlay
    #: with how many texts were laid down before it: [(first, end)] and
    #: [(texts, low corner, high corner)].
    texts: list = field(default_factory=list)
    plates: list = field(default_factory=list)
    #: What a face of the model is made of when it has more than one colour,
    #: by its index, until the faces are in order: [(corners, fill)] (DP-8664).
    inlaid: dict = field(default_factory=dict)
    #: How many 2-D overlays are laid over the model so far.
    overlays: int = 0

    def counts(self) -> dict:
        return {'polygons': len(self.polygons), 'lines': len(self.lines),
                'points': len(self.points), 'labels': len(self.labels)}


def _screen(matrix: np.ndarray, points: np.ndarray, width: int, height: int):
    homogeneous = np.concatenate([points, np.ones((len(points), 1))], axis=1)
    clip = homogeneous @ matrix.T
    w = np.where(np.abs(clip[:, 3]) > 1e-300, clip[:, 3], 1e-300)
    ndc = clip[:, :3] / w[:, None]
    x = (ndc[:, 0] + 1.0) * 0.5 * width
    y = (1.0 - (ndc[:, 1] + 1.0) * 0.5) * height
    # DP-8710. A point beside the eye is as far off as can be; no reader of a
    # drawing takes a number of 300 digits.
    return np.clip(np.stack([x, y], axis=1), -1e6, 1e6), ndc[:, 2]


def _rgb(value) -> tuple:
    return tuple(float(c) for c in value)


#: How far in front of the layer under it a layer is drawn: more than any
#: depth used within one.
_LAYER_STEP = 8.0
#: What is nearer than this lies on the picture, not in the model.
_FRONT = -1.9


def window_scene(render_window, width: int, height: int, **options) -> Scene:
    """:func:`read_window` and what is built from it, at once."""
    return read_window(render_window, width, height, **options)[1]()


def read_window(render_window, width: int, height: int, **options) -> tuple:
    """DP-8128. Every layer of the window, as the screen shows them:
    ``(scene, build)``.

    The triads, the seed's handle and a measured line are drawn in renderers
    of their own over the model's; only the model's was read.

    DP-8740. The answer comes as soon as the window is read, with copies of
    all that is needed: *scene* has its texts and boxes, and ``build()``, on
    any thread and whatever becomes of the window, puts the faces in it, in
    their order, and returns it.
    """
    renderers = render_window.GetRenderers()
    found = [renderers.GetItemAsObject(index)
             for index in range(renderers.GetNumberOfItems())]
    scene, build_first = _read(found[0], width, height, **options)
    over = sorted((renderer for renderer in found[1:] if renderer.GetDraw()),
                  key=lambda renderer: renderer.GetLayer())
    layers = []
    for number, renderer in enumerate(over, start=1):
        x0, y0, x1, y1 = renderer.GetViewport()
        across, up = (x1 - x0) * width, (y1 - y0) * height
        if across < 1 or up < 1:
            continue
        layer, build = _read(renderer, across, up, **options)
        shift = np.array([x0 * width, (1.0 - y1) * height])
        nearer = number * _LAYER_STEP
        for index, (corners, *look) in layer.boxes.items():
            scene.boxes[len(scene.labels) + index] = (corners + shift, *look)
        for index, look in layer.looks.items():
            scene.looks[len(scene.labels) + index] = look
        scene.beneath.update(len(scene.labels) + at for at in layer.beneath)
        layers.append((build, shift, nearer))
        _lay_over(scene, layer, shift, nearer, ('labels', 'images'))

    def build() -> Scene:
        build_first()
        for build_layer, shift, nearer in layers:
            _lay_over(scene, build_layer(), shift, nearer,
                      ('polygons', 'lines', 'points'))
        return scene
    return scene, build


def _lay_over(scene: Scene, layer: Scene, shift, nearer, names) -> None:
    for name in names:
        getattr(scene, name).extend(
            (item[0] - nearer, item[1] + shift, *item[2:])
            for item in getattr(layer, name))


def _shown(renderer, hide):
    """The visible props of *renderer*.

    DP-8128. A prop made of others (the domain box, a triad) has no mapper
    and was left out; its parts are given instead of it. DP-8194: an assembly
    without bounds is culled by the renderer, so the screen does not show it,
    and it is left out here too.
    """
    from vtkmodules.vtkRenderingCore import vtkPropCollection

    culled = bool(renderer.GetCullers().GetNumberOfItems())

    def leaves(props):
        for index in range(props.GetNumberOfItems()):
            prop = props.GetItemAsObject(index)
            if not prop.GetVisibility() or any(prop is o for o in hide):
                continue
            if culled and prop.IsA('vtkAssembly'):
                bounds = prop.GetBounds()
                if bounds is None or bounds[0] > bounds[1]:
                    continue
            if prop.IsA('vtkCaptionActor2D'):
                yield prop.GetTextActor()
                continue
            if hasattr(prop, 'GetMapper') or prop.IsA('vtkCubeAxesActor') \
                    or prop.IsA('vtkDistanceRepresentation2D') \
                    or prop.IsA('vtkBillboardTextActor3D') \
                    or prop.IsA('vtkLogoRepresentation'):
                yield prop
                continue
            inside = vtkPropCollection()
            if prop.IsA('vtkAssembly') or prop.IsA('vtkPropAssembly'):
                inside = prop.GetParts()
            else:
                prop.GetActors(inside)
            if prop.IsA('vtkAxesActor') and prop.GetAxisLabels():
                for axis in 'XYZ':
                    inside.AddItem(getattr(
                        prop, f'Get{axis}AxisCaptionActor2D')())
            if prop.IsA('vtkAnnotatedCubeActor'):
                yield from map(_cube_part, leaves(inside))
            elif inside.GetNumberOfItems():
                yield from leaves(inside)
            else:
                yield prop

    yield from leaves(renderer.GetViewProps())


def _cube_part(part):
    """DP-8439. A part of the corner cube as the screen has it.

    VTK draws the see-through parts of its annotated cube in plain white,
    without light or edges, whatever their property says (MEASURED, 9.6.2).
    """
    from vtkmodules.vtkRenderingCore import vtkActor

    opacity = part.GetProperty().GetOpacity()
    if opacity >= 1.0:
        return part
    shown = vtkActor()
    shown.ShallowCopy(part)
    shown.SetProperty(shown.MakeProperty())
    shown.GetProperty().SetOpacity(opacity)
    shown.GetProperty().LightingOff()
    return shown


def _beyond(colour):
    """DP-8440. What a see-through *colour* adds beyond full colour, or None.

    The screen lights a face, multiplies that by its opacity and only then
    cuts it at full: a blue lit twice over gives twice the blue. A file holds
    no colour above full, so the rest is laid over it as light that only adds.
    """
    if _opacity(colour) >= 1.0:
        return None
    more = tuple(colour[3] * max(0.0, c - 1.0) for c in colour[:3])
    return more if max(more) >= 0.02 else None


def _opacity(colour) -> float:
    return colour[3] if colour and len(colour) > 3 else 1.0


def scene_of(renderer, width: int, height: int, *, font: str | None = None,
             hide=(), transparent: bool = False) -> Scene:
    """Project every visible actor of *renderer* into a :class:`Scene`.

    *font* is the label font key (default: the user's); *hide* are props left
    out of the drawing (an Include box that is off).
    """
    return _read(renderer, width, height, font=font, hide=hide,
                 transparent=transparent)[1]()


def _read(renderer, width: int, height: int, *, font: str | None = None,
          hide=(), transparent: bool = False) -> tuple:
    """:func:`read_window` of one *renderer*."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    camera = renderer.GetActiveCamera()
    matrix = np.array([[camera.GetCompositeProjectionTransformMatrix(
        width / float(height), -1, 1).GetElement(row, column)
        for column in range(4)] for row in range(4)])
    if font is None:
        font = label_style.load().font
    scene = Scene(width, height, _rgb(renderer.GetBackground()), font=font,
                  transparent=bool(transparent))
    window = renderer.GetRenderWindow()
    scene.dpi = int(window.GetDPI()) if window is not None else 72
    (shade, bright), parts = _lights(renderer), []
    hide = (*hide, *label_sight.behind_camera(renderer))         # DP-8748
    for prop in _shown(renderer, hide):
        if prop.IsA('vtkScalarBarActor'):
            _scalar_bar(scene, renderer, prop)
            continue
        if prop.IsA('vtkTextActor'):
            _text_actor(scene, renderer, prop)
            continue
        if prop.IsA('vtkBillboardTextActor3D'):
            _billboard(scene, prop, matrix)
            continue
        if prop.IsA('vtkDistanceRepresentation2D'):
            _ruler(scene, prop, matrix)
            continue
        if prop.IsA('vtkCubeAxesActor'):
            if prop.GetObjectName() != AXIS_NUMBERS:     # the box writes those
                _axes_box(scene, prop, matrix, renderer)
            continue
        if prop.IsA('vtkLogoRepresentation'):
            if not transparent:            # as a PNG with a clear background
                _bitmap(scene, prop, vtk_to_numpy)
            continue
        mapper = prop.GetMapper() if hasattr(prop, 'GetMapper') else None
        if mapper is None:
            continue
        if mapper.IsA('vtkLabeledDataMapper'):
            _labels(scene, mapper, matrix)
            continue
        if prop.IsA('vtkActor2D'):
            # DP-2850. A 2-D overlay (the worst-cell markers, a rubber band)
            # is drawn in viewport pixels with a vtkProperty2D, which has no
            # representation or edges: projecting it through the camera
            # raised AttributeError and the SVG snapshot answered HTTP 500.
            if mapper.IsA('vtkPolyDataMapper2D'):
                _overlay(scene, renderer, prop, mapper, vtk_to_numpy)
            continue
        data = mapper.GetInput() if hasattr(mapper, 'GetInput') else None
        offsets = _offsets(prop.GetProperty(), mapper)
        if mapper.IsA('vtkDataSetMapper') and not isinstance(data, vtkPolyData):
            # DP-8743. Cells (the one pointed at, those picked): the screen
            # draws their faces, by a mapper of its own.
            mapper = mapper.GetPolyDataMapper()
            data = mapper.GetInput() if mapper is not None else None
        if not isinstance(data, vtkPolyData) or data.GetNumberOfPoints() == 0:
            continue
        part = _read_part(prop, mapper, data, vtk_to_numpy, offsets)
        if part is not None:
            parts.append(part)
    scene.see_through = any(part.see_through for part in parts)
    _under_later_plates(scene)

    def build() -> Scene:
        drawn = []
        for part in parts:
            _geometry(scene, part, matrix, shade, bright, drawn)
        put_in_order(scene, drawn)
        _outline_in_order(scene, drawn)
        _lay_in(scene)
        return scene
    return scene, build


def _lay_in(scene: Scene) -> None:
    """DP-8664. The pieces of a face of several colours in its place, and
    its own edge over them."""
    if not scene.inlaid:
        return
    whole = []
    for index, shape in enumerate(scene.polygons):
        pieces = scene.inlaid.get(index)
        if pieces is None:
            whole.append(shape)
            continue
        turn, corners, _fill, edge, width = shape
        whole += [(turn, piece, fill, None, 0.0) for piece, fill in pieces]
        if edge:
            whole.append((turn, corners, None, edge, width))
    scene.polygons[:] = whole
    scene.inlaid.clear()


def _cell_blocks(cells, vtk_to_numpy):
    """A vtkCellArray as ``{width: (n, width) ids}`` plus the cell order."""
    if cells.GetNumberOfCells() == 0:
        return {}
    offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64)
    conn = vtk_to_numpy(cells.GetConnectivityArray()).astype(np.int64)
    sizes = np.diff(offsets)
    blocks = {}
    for width in np.unique(sizes):
        ids = np.nonzero(sizes == width)[0]
        gather = offsets[ids][:, None] + np.arange(width)[None, :]
        blocks[int(width)] = (ids, conn[gather])
    return blocks


def _scalar_colours(mapper, data, vtk_to_numpy):
    """The colours *mapper* gives its scalars, whether they are per cell, and
    the :class:`_Scale` instead of colours when it mixes values, not colours.

    DP-8138. Only colours stored as such were read: what a lookup table
    colours (a quality, a size, the cutting plane's outline) came out plain.
    """
    from vtkmodules.vtkCommonCore import reference
    from vtkmodules.vtkRenderingCore import vtkAbstractMapper

    if not mapper.GetScalarVisibility():
        return None, True, None
    by_cell = reference(0)
    scalars = vtkAbstractMapper.GetAbstractScalars(
        data, mapper.GetScalarMode(), mapper.GetArrayAccessMode(),
        mapper.GetArrayId(), mapper.GetArrayName(), by_cell)
    if scalars is None or int(by_cell) > 1:
        return None, True, None
    table = mapper.GetLookupTable()
    if not mapper.GetUseLookupTableScalarRange():
        table.SetRange(mapper.GetScalarRange())
    mapped = table.MapScalars(scalars, mapper.GetColorMode(),
                              mapper.GetArrayComponent())
    if mapped is None or mapped.GetNumberOfComponents() < 3:
        return None, True, None
    if (mapper.GetInterpolateScalarsBeforeMapping() and not int(by_cell)
            and mapper.GetColorMode() != 2 and not table.GetIndexedLookup()
            and not (mapper.GetColorMode() == 0
                     and scalars.IsA('vtkUnsignedCharArray'))):
        return None, False, _scale(mapper, table, scalars, vtk_to_numpy)
    return (vtk_to_numpy(mapped)[:, :4].astype(float) / 255.0,
            bool(int(by_cell)), None)


#: No face is cut in more steps than this over the whole of a scale; a smooth
#: one has 256 colours, and four of them are not told apart.
_STEPS = 64


@dataclass
class _Scale:
    """DP-8664. The values of the points of a part, and what they mean.

    The window mixes the values of the corners and takes the colour then; the
    drawing mixed the colours, and had some that are not on the scale.
    """

    #: Where each point is on the scale: 0 at its start, `count` at its end.
    at: np.ndarray
    #: The colours: below the scale, on it (`count`), above it, no value.
    colours: np.ndarray

    @property
    def count(self) -> int:
        return len(self.colours) - 3

    def colour(self, at) -> np.ndarray:
        row = np.where(np.isfinite(at), np.clip(
            np.floor(np.nan_to_num(at)), -1, self.count) + 1, self.count + 2)
        # The end of the scale is on it.
        row[at == self.count] = self.count
        return self.colours[row.astype(int)]

    def cut(self, xy) -> tuple:
        """The triangles *xy* (n, 3, 4: x, y, where on the scale, how far
        from the eye) cut where the colour changes: ``(whose, pieces, where on
        the scale)``. A piece has five corners, some of them in one place."""
        step = max(self.count / _STEPS, 1.0)
        order = np.argsort(xy[:, :, 2], axis=1, kind='stable')
        xy = np.take_along_axis(xy, order[:, :, None], axis=1)
        last = np.ceil(self.count / step)
        first, end = (np.clip(np.floor(xy[:, corner, 2] / step), -1, last)
                      .astype(int) for corner in (0, 2))
        many = end - first + 1
        whose = np.repeat(np.arange(len(xy)), many)
        level = first[whose] + np.arange(len(whose)) - np.repeat(
            np.cumsum(many) - many, many)
        low, middle, high = np.moveaxis(xy[whose], 1, 0)
        start = np.where(level < 0, low[:, 2],
                         np.maximum(level * step, low[:, 2]))
        stop = np.where(level >= last, high[:, 2],
                        np.minimum((level + 1) * step, high[:, 2]))
        alone = (many == 1)[whose]               # of one colour: as it is
        some = alone | (stop > start)
        whose, low, middle, high, start, stop, alone = (
            item[some] for item in (whose, low, middle, high, start, stop,
                                    alone))

        def between(a, b, value):
            run = b[:, 2] - a[:, 2]
            part = np.where(run > 0, (value - a[:, 2])
                            / np.where(run > 0, run, 1.0), 0.0)
            # Half of the way in the model is less than half on the screen.
            near, far = (1.0 - part) * a[:, 3], part * b[:, 3]
            part = np.clip(far / (near + far), 0.0, 1.0)
            return a[:, :2] + part[:, None] * (b - a)[:, :2]

        def bent(value):                   # by way of the middle corner
            return np.where((value < middle[:, 2])[:, None],
                            between(low, middle, value),
                            between(middle, high, value))
        pieces = np.stack([
            between(low, high, start), between(low, high, stop), bent(stop),
            bent(np.clip(middle[:, 2], start, stop)), bent(start)], axis=1)
        pieces[alone] = np.stack([low, high, middle, middle, middle], axis=1)[
            alone, :, :2]
        return whose, pieces, (start + stop) / 2.0


def _scale(mapper, table, scalars, vtk_to_numpy) -> _Scale:
    from vtkmodules.util.numpy_support import numpy_to_vtk

    values = vtk_to_numpy(scalars).astype(np.float64)
    if values.ndim > 1:
        values = (np.linalg.norm(values, axis=1)
                  if table.GetVectorMode() == 0 else
                  values[:, min(max(table.GetVectorComponent(), 0),
                                values.shape[1] - 1)])
    count = int(table.GetNumberOfAvailableColors())
    count = count if 0 < count <= 4096 else 256
    low, high = table.GetRange()
    log = bool(table.UsingLogScale()) and low > 0
    if log:
        low, high = np.log10(low), np.log10(high)
        with np.errstate(all='ignore'):
            values = np.where(values > 0, np.log10(values), np.where(
                np.isnan(values), np.nan, low - 1.0))
    run = (high - low) or 1.0
    spots = low + run * np.concatenate(
        [[-1.0], (np.arange(count) + 0.5) / count, [2.0]])
    asked = numpy_to_vtk(np.append(10.0 ** spots if log else spots, np.nan),
                         deep=True)
    colours = vtk_to_numpy(table.MapScalars(asked, 0, -1))[:, :4]
    rgba = np.ones((len(colours), 4))
    rgba[:, :colours.shape[1]] = colours / 255.0
    return _Scale((values - low) / run * count, rgba)


def _bitmap(scene: Scene, logo, vtk_to_numpy) -> None:
    """DP-8138. The watermark: a bitmap, where the screen has it."""
    from vtkmodules.vtkRenderingCore import vtkPropCollection

    image = logo.GetImage()
    parts = vtkPropCollection()
    logo.GetActors2D(parts)
    if image is None or not parts.GetNumberOfItems():
        return
    scalars = image.GetPointData().GetScalars()
    left, right, low, high = parts.GetItemAsObject(0).GetMapper() \
        .GetInput().GetBounds()[:4]
    if scalars is None or right - left < 1 or high - low < 1:
        return
    across, up = image.GetDimensions()[:2]
    pixels = vtk_to_numpy(scalars).reshape(up, across, -1)[::-1]
    if pixels.dtype != np.uint8 or pixels.shape[2] < 3:
        return
    if pixels.shape[2] == 3:
        pixels = np.dstack([pixels, np.full((up, across), 255, np.uint8)])
    pixels = _clear_as_beside(pixels)
    scene.images.append((-2.0, np.array([left, scene.height - high]),
                         (right - left, high - low), pixels,
                         float(logo.GetImageProperty().GetOpacity())))


def _clear_as_beside(pixels):
    """DP-8195. The clear pixels at an edge get the colour beside them.

    A viewer that smooths a bitmap mixes the colours of a clear pixel in, and
    drew a faint grey rim round the watermark.
    """
    pixels = pixels.copy()
    known = pixels[:, :, 3] > 0
    for _ring in range(4):
        total, count = np.zeros((*known.shape, 3)), np.zeros(known.shape)
        for step in ((0, 1), (0, -1), (1, 0), (-1, 0)):
            near = np.roll(known, step, (0, 1))
            total += np.roll(pixels[:, :, :3], step, (0, 1)) * near[:, :, None]
            count += near
        ring = ~known & (count > 0)
        pixels[ring, :3] = np.round(total[ring] / count[ring][:, None])
        known |= ring
    return pixels


def _png(pixels) -> bytes:
    """*pixels* (rows from the top, RGBA) as a PNG file."""
    def chunk(kind, body):
        return (struct.pack('>I', len(body)) + kind + body
                + struct.pack('>I', zlib.crc32(kind + body)))

    up, across = pixels.shape[:2]
    rows = b''.join(b'\0' + row.tobytes() for row in pixels)
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', across, up, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows, 9)) + chunk(b'IEND', b''))


def _lights(renderer):
    """DP-8195. The eye and the lamps of *renderer*: ``(shade, bright)``.

    A drawing gave every face the plain colour, so a body with no edges shown
    was one flat patch. In ``shade(corners, part)`` *corners* are
    (n, 3 or more, 3) points in the scene; the answer is, for each face, what
    its colour is multiplied by and the shine added to that (DP-8446), per
    channel: (n, 2, 3).
    """
    lamps, collection, heads = [], renderer.GetLights(), 0
    for index in range(collection.GetNumberOfItems()):
        light = collection.GetItemAsObject(index)
        way = np.subtract(light.GetTransformedPosition(),
                          light.GetTransformedFocalPoint())
        if light.GetSwitch() and np.any(way):
            lamps.append((way / np.linalg.norm(way), light.GetIntensity()
                          * np.array(light.GetDiffuseColor())))
            heads += bool(light.LightTypeIsHeadlight())
    camera = renderer.GetActiveCamera()
    eye = np.array(camera.GetPosition())
    ahead = np.array(camera.GetDirectionOfProjection())
    parallel = bool(camera.GetParallelProjection())

    def plain(count):
        return np.repeat([[[1.0] * 3, [0.0] * 3]], count, axis=0)

    def unlit(count, part):
        """DP-8464. With its lighting off a part still has these two."""
        light = plain(count)
        light[:, 0] = part.ambient + part.diffuse
        return light

    def shade(corners, part):
        if not part.lighting:
            return unlit(len(corners), part)
        if not lamps or not len(corners):
            return plain(len(corners))
        middle = corners.mean(axis=1)
        normal = np.cross(corners - middle[:, None],
                          np.roll(corners, -1, axis=1) - middle[:, None]
                          ).sum(axis=1)
        normal /= np.maximum(np.linalg.norm(normal, axis=1), 1e-300)[:, None]
        seen = -ahead if parallel else eye - middle
        normal[(normal * seen).sum(axis=1) < 0] *= -1.0   # lit on both sides
        return bright(normal, middle, part)

    def bright(normal, middle, part):
        """The same of a place with this *normal*, at *middle*."""
        light = plain(len(normal))
        light[:, 0] = part.ambient
        shine = part.specular
        view = eye - middle
        view /= np.maximum(np.linalg.norm(view, axis=1), 1e-300)[:, None]
        for way, colour in lamps:
            facing = np.maximum(normal @ way, 0.0)[:, None]
            light[:, 0] += part.diffuse * facing * colour
            if shine.any():
                # VTK takes the turn of the face itself for one head light
                # alone, else that of the ray sent back (MEASURED, 9.6.2).
                back = facing[:, 0] if len(lamps) == heads == 1 else \
                    ((2.0 * facing * normal - way) * view).sum(axis=1)
                back = np.where(facing[:, 0] > 0.0, np.maximum(back, 0.0), 0.0)
                light[:, 1] += (back ** part.power)[:, None] \
                    * colour * shine
        return light

    return shade, bright


def _outline_in_order(scene: Scene, drawn: list) -> None:
    """DP-8196. The outline of the plane before a face it is before.

    What is drawn is put in order by the middle of each face, and that of a
    long face may be nearer than a piece of the outline that runs before its
    far end: the piece was lost behind it, and one behind the near end lay
    over it. *drawn* holds the corners of the faces,
    ``(first, xy, depth, forward)``, and the pieces, ``(first, last)``.
    """
    places = [scene.polygons[index][1].mean(axis=0)
              for item in drawn if len(item) == 2 for index in range(*item)]
    if not places:
        return
    spans = []
    for first, xy, depth, _forward in (i for i in drawn if len(i) == 4):
        some = np.flatnonzero(met(xy, np.array(places), scene.width,
                                  scene.height))            # DP-8413
        turns = np.array([scene.polygons[first + row][0] for row in some])
        spans.append((xy[some], depth[some], xy[some].min(axis=1),
                      xy[some].max(axis=1), turns))
    for first, last in (item for item in drawn if len(item) == 2):
        for index in range(first, last):
            own, corners, *look = scene.polygons[index]
            at, behind, before = corners.mean(axis=0), [], []
            for xy, depth, low, high, middle in spans:
                for face in np.flatnonzero(
                        ((low <= at) & (high >= at)).all(axis=1)):
                    local = _depth_at(xy[face], depth[face], at)
                    if local is not None:
                        (behind if local >= own else before).append(
                            middle[face])
            nearest = min(behind, default=np.inf)
            farthest = max(before, default=-np.inf)
            if farthest < nearest and not farthest < own < nearest:
                scene.polygons[index] = (
                    nearest - 1e-9 if own >= nearest else farthest + 1e-9,
                    corners, *look)


def _depth_at(xy, depth, at):
    """The depth of the flat face *xy* at the point *at*; None outside it."""
    for corner in range(1, len(xy) - 1):
        sides = np.array([xy[corner] - xy[0], xy[corner + 1] - xy[0]]).T
        if abs(np.linalg.det(sides)) < 1e-9:
            continue
        a, b = np.linalg.solve(sides, at - xy[0])
        if a >= 0 and b >= 0 and a + b <= 1:
            return depth[0] + a * (depth[corner] - depth[0]) \
                + b * (depth[corner + 1] - depth[0])
    return None


def _pieces(corners, longest: float = 80.0) -> list:
    """The triangle *corners* (x, y, depth) cut until no side is longer."""
    if not np.all(np.isfinite(corners)):
        return []
    waiting, done = [corners], []
    while waiting:
        corners = waiting.pop()
        sides = np.hypot(*(np.roll(corners, -1, axis=0) - corners)[:, :2].T)
        side = int(np.argmax(sides))
        if sides[side] <= longest or len(waiting) + len(done) > 500:
            done.append(corners)
            continue
        a, b, c = corners[side], corners[side - 2], corners[side - 1]
        middle = (a + b) / 2
        waiting += [np.array([a, middle, c]), np.array([middle, b, c])]
    return done


@dataclass
class _Part:
    """What an actor of the scene draws, copied out of it (DP-8740)."""

    points: np.ndarray
    #: ``{how many corners: (cells, their points)}``, see `_cell_blocks`.
    polygons: dict
    strips: dict
    lines: dict
    dots: dict
    #: The number of the first of each in the actor's data.
    first: tuple
    placed: np.ndarray
    normals: np.ndarray | None
    colours: np.ndarray | None
    by_cell: bool
    base: tuple
    opacity: float
    edge: tuple | None
    strength: float
    width: float
    dot: float
    wireframe: bool
    culled: list
    #: How the screen moves its faces, its lines and its dots to the front or
    #: back: (how many times their slope, how far besides), see `_moved`.
    face_offset: tuple
    line_offset: tuple
    dot_offset: tuple
    #: Instead of *colours*, where values are mixed (DP-8664).
    scale: _Scale | None
    lighting: bool
    ambient: float
    diffuse: float
    specular: np.ndarray
    power: float

    def seen(self, colour):                   # DP-8137: as far as it is solid
        alpha = self.opacity * _opacity(colour)
        return tuple(colour[:3]) + ((alpha,) if alpha < 0.99 else ())

    @property
    def see_through(self) -> bool:
        """Whether something of it, dots aside, is seen through."""
        if not (self.polygons or self.strips or self.lines):
            return False
        least = self.opacity
        if self.colours is not None and self.colours.shape[1] > 3 \
                and len(self.colours):
            least *= float(self.colours[:, 3].min())
        if self.scale is not None:
            least *= float(self.scale.colour(self.scale.at)[:, 3].min())
        return least < 0.99

    def fills(self, cells, nodes, light, at=None) -> tuple:
        """The colours of some shapes, lit: ``(rgb, opacity)``, (n, 3) and
        (n,). *nodes* are their points, *light* what `_lights` says of them;
        DP-8440: cut as on the screen. *at* is where they are on the scale,
        when it is not the middle of the points."""
        count = len(light)
        colour = np.empty((count, 3))
        colour[:] = self.base[:3]
        alpha = np.full(count, self.opacity)
        if self.scale is not None:
            own = self.scale.colour(self.scale.at[nodes].mean(axis=1)
                                    if at is None else at)
            colour, alpha = own[:, :3], alpha * own[:, 3]
        elif self.colours is not None:
            known = (cells if self.by_cell else nodes.max(axis=1)
                     ) < len(self.colours)
            own = self.colours[cells[known]] if self.by_cell \
                else self.colours[nodes[known]].mean(axis=1)
            colour[known] = own[:, :3]
            if own.shape[1] > 3:
                alpha[known] *= own[:, 3]
        alpha[alpha >= 0.99] = 1.0
        full = 1.0 / np.maximum(alpha, 1e-6)
        return np.minimum(full[:, None], colour * light[:, 0] + light[:, 1]
                          ), alpha

    def edges(self, fill) -> list:
        """The colour of the lines round the faces of the colour *fill*."""
        if self.edge is None or self.strength >= 1.0:
            return [self.edge] * len(fill)
        mixed = (self.strength * np.array(self.edge[:3])
                 + (1.0 - self.strength) * fill)
        more = self.edge[3:]
        return [(*rgb, *more) for rgb in mixed.tolist()]


def _as_colours(rgb, alpha) -> list:
    """*rgb* as the colours of a :class:`Scene`: a solid one has three
    numbers."""
    if (alpha >= 1.0).all():
        return list(map(tuple, rgb.tolist()))
    return [(*colour, a) if a < 1.0 else tuple(colour)
            for colour, a in zip(rgb.tolist(), alpha.tolist())]


#: How far one unit of a depth offset moves a shape, in the depths of
#: :func:`_screen` (MEASURED, 9.6.2, for faces, lines and dots alike).
_UNIT = 3.08e-5


def _offsets(prop, mapper) -> dict:
    """DP-8743. How the screen moves what *mapper* draws, to tell it from what
    is at the same place.

    The paint of a check lies on the faces it marks. The drawing moved it by a
    thirtieth of its units and left its factor out, so what the corners of a
    set are rounded by hid it under the mesh.
    """
    from vtkmodules.vtkCommonCore import reference

    if not (mapper.GetResolveCoincidentTopology()
            or prop.GetEdgeVisibility() and prop.GetRepresentation() == 2):
        # A line on a face is seen all the same.
        return {'face_offset': (0.0, 0.0), 'line_offset': (0.0, -4e-6),
                'dot_offset': (0.0, 0.0)}
    found, factor, units = {}, reference(0.0), reference(0.0)
    for key, asked in (
            ('face_offset', mapper.GetCoincidentTopologyPolygonOffsetParameters),
            ('line_offset', mapper.GetCoincidentTopologyLineOffsetParameters)):
        asked(factor, units)
        found[key] = float(factor), _UNIT * float(units)
    mapper.GetCoincidentTopologyPointOffsetParameter(units)
    found['dot_offset'] = 0.0, _UNIT * float(units)
    return found


def _moved(xy, depth, offset) -> np.ndarray:
    """The depths *depth* (n, corners) of some shapes with corners at *xy*
    (n, corners, 2), moved by *offset* as the screen does it: by the slope of
    each from one dot to the next, and by a fixed step."""
    factor, step = offset
    if not factor or not len(depth):
        return depth + step
    middle = xy.mean(axis=1, keepdims=True), depth.mean(axis=1, keepdims=True)
    side, deep = xy - middle[0], depth - middle[1]
    extent = np.ptp(depth, axis=1)
    if depth.shape[1] == 2:
        size = np.hypot(*(xy[:, 1] - xy[:, 0]).T)
        slope = extent / np.maximum(size, 1e-9)
    else:
        whole = np.dstack([side, deep])
        x, y, z = np.cross(whole, np.roll(whole, -1, axis=1)).sum(axis=1).T
        slope = np.hypot(x, y) / np.maximum(np.abs(z), 1e-12)
    # One seen from its edge, less than a dot wide, has no slope to speak of.
    return depth + (factor * np.minimum(slope, extent) + step)[:, None]


def _read_part(actor, mapper, data, vtk_to_numpy, offsets: dict) -> _Part | None:
    prop = actor.GetProperty()
    opacity = float(prop.GetOpacity())
    if opacity <= 0.0:
        return None
    placed = actor.GetMatrix()                # DP-8128: a handle is moved by it
    placed = np.array([[placed.GetElement(row, column)
                        for column in range(4)] for row in range(4)])
    colours, by_cell, scale = _scalar_colours(mapper, data, vtk_to_numpy)
    wireframe = prop.GetRepresentation() == 1
    # DP-8366. The screen shades a line by the normals it came with, which are
    # not turned to the viewer; one without them has its full colour.
    normals = data.GetPointData().GetNormals()
    if not prop.GetLighting() or prop.GetInterpolation() == 0:
        normals = None
    # The cell ids go: the dots, the lines, the faces, the strips.
    first = np.cumsum([data.GetNumberOfVerts(), data.GetNumberOfLines(),
                       data.GetNumberOfPolys()]).tolist()
    part = _Part(
        points=vtk_to_numpy(data.GetPoints().GetData()).astype(np.float64),
        polygons=_cell_blocks(data.GetPolys(), vtk_to_numpy),
        strips=_cell_blocks(data.GetStrips(), vtk_to_numpy),
        lines=_cell_blocks(data.GetLines(), vtk_to_numpy),
        dots=_cell_blocks(data.GetVerts(), vtk_to_numpy),
        first=tuple(first), placed=placed,
        normals=None if normals is None else np.array(vtk_to_numpy(normals)),
        colours=colours, by_cell=by_cell, scale=scale, base=(), opacity=opacity, edge=None,
        # DP-8412. The lines as strong as on the screen: they fade as the
        # cells get small there, and at full strength they made a fine mesh
        # black. Each lies on its own face, so it has a colour between the two.
        strength=(float(prop.GetEdgeOpacity())
                  if hasattr(prop, 'GetEdgeOpacity') else 1.0),
        width=float(prop.GetLineWidth()), dot=float(prop.GetPointSize()),
        wireframe=wireframe,
        culled=[] if wireframe else [
            side for side, off in ((-1, prop.GetFrontfaceCulling()),
                                   (1, prop.GetBackfaceCulling())) if off],
        **offsets,
        lighting=bool(prop.GetLighting()), ambient=prop.GetAmbient(),
        diffuse=prop.GetDiffuse(),
        specular=prop.GetSpecular() * np.array(prop.GetSpecularColor()),
        power=prop.GetSpecularPower())
    part.base = part.seen(_rgb(prop.GetColor()))
    if prop.GetEdgeVisibility() and part.strength > 0.004:
        part.edge = part.seen(_rgb(prop.GetEdgeColor()))
    return part


def _inlay(scene: Scene, part: _Part, corners, far_off, block, light) -> None:
    """DP-8664. The faces with the *corners*, next in ``scene.polygons``, cut
    where the colour of the scale changes."""
    scale, count = part.scale, corners.shape[1]
    at = scale.at[block]
    step = max(scale.count / _STEPS, 1.0)
    low, high = at.min(axis=1), at.max(axis=1)
    last = np.ceil(scale.count / step)
    # One that is a dot wide or that has no value is left as it is.
    some = np.flatnonzero(
        np.isfinite(low + high) & (np.ptp(corners, axis=1).max(axis=1) > 2.0)
        & (np.clip(np.floor(np.nan_to_num(low / step)), -1, last)
           != np.clip(np.floor(np.nan_to_num(high / step)), -1, last)))
    whole = np.dstack([corners, at, far_off])
    for start in range(count):
        if not len(some):
            break
        # A fan of triangles from this corner, when it sees all of the face.
        turned = np.roll(whole[some], -start, axis=1)
        fan = np.stack([np.stack([turned[:, 0], turned[:, k], turned[:, k + 1]],
                                 axis=1) for k in range(1, count - 1)], axis=1)
        one, two = fan[:, :, 1] - fan[:, :, 0], fan[:, :, 2] - fan[:, :, 0]
        area = one[:, :, 0] * two[:, :, 1] - one[:, :, 1] * two[:, :, 0]
        sees = (area >= -1e-9).all(axis=1) | (area <= 1e-9).all(axis=1)
        whose, pieces, middle = scale.cut(fan[sees].reshape(-1, 3, 4))
        whose = some[sees][whose // (count - 2)]
        fills = _as_colours(*part.fills((), None, light[whose], middle))
        keep = np.abs(pieces - np.roll(pieces, 1, axis=1)).max(axis=2) > 1e-6
        for face, piece, sound, fill in zip(
                (len(scene.polygons) + whose).tolist(), pieces, keep, fills):
            if sound.sum() > 2:
                scene.inlaid.setdefault(face, []).append((piece[sound], fill))
        some = some[~sees]


def _loose(part: _Part) -> _Part:
    """DP-8664. *part* with the triangles of its strips as faces."""
    threes = [block[:, [at + 1, at, at + 2] if at % 2 else [at, at + 1, at + 2]]
              for size, (_ids, block) in part.strips.items()
              for at in range(size - 2)]
    if not threes:
        return part
    ids, block = part.polygons.get(3, (np.empty(0, np.int64),
                                       np.empty((0, 3), np.int64)))
    # The cell is asked for only by a colour per cell, and these have none.
    return replace(part, strips={}, polygons={**part.polygons, 3: (
        np.append(ids, np.zeros(sum(map(len, threes)), ids.dtype)),
        np.concatenate([block, *threes]))})


def _ahead(part: _Part, matrix) -> _Part:
    """DP-8749. *part* without what is before the near plane of the camera.

    What is behind the eye came out in front of it, turned round, and lay over
    the walls that the window shows from inside a model.
    """
    points = part.points
    off = np.append(points, np.ones((len(points), 1)), axis=1) \
        @ (matrix[2] + matrix[3])
    seen = off >= 0
    if seen.all():
        return part
    made = []                                        # (from, to, how far)

    def cut(a, b):
        made.append((a, b, off[a] / (off[a] - off[b])))
        return len(points) + len(made) - 1

    def cut_face(nodes):
        found = []
        for a, b in zip(nodes, nodes[1:] + nodes[:1]):
            if seen[a]:
                found.append(a)
            if seen[a] != seen[b]:
                found.append(cut(a, b))
        return found

    def cut_line(nodes):
        a, b = nodes
        return [a if seen[a] else cut(a, b), b if seen[b] else cut(a, b)]

    def left(blocks, split, cut_one):
        rows = {}
        for size, (ids, block) in blocks.items():
            inside = seen[block]
            whole = inside.all(axis=1)
            rows.setdefault(size, []).append((ids[whole], block[whole]))
            some = np.flatnonzero(inside.any(axis=1) & ~whole)
            for cell, row in zip(ids[some].tolist(), block[some].tolist()):
                for one in split(row):
                    there = [seen[node] for node in one]
                    if not any(there):
                        continue
                    for new in ([one] if all(there) else cut_one(one)):
                        rows.setdefault(len(new), []).append(
                            ([cell], [new]))
        return {size: (np.concatenate([np.asarray(ids, np.int64)
                                       for ids, _block in found]),
                       np.concatenate([np.asarray(block, np.int64)
                                       for _ids, block in found]))
                for size, found in rows.items()}

    def in_threes(nodes):
        return [[nodes[0], *two] for two in zip(nodes[1:], nodes[2:])]
    polygons = left(part.polygons, lambda row: [row],
                    lambda row: [cut_face(row)])
    strips = left(part.strips, lambda row: [row[at:at + 3]
                                            for at in range(len(row) - 2)],
                  lambda row: in_threes(cut_face(row)))
    lines = left(part.lines, lambda row: [row[at:at + 2]
                                          for at in range(len(row) - 1)],
                 lambda row: [cut_line(row)])
    dots = {}
    for size, (ids, block) in part.dots.items():
        there = seen[block]
        dots.setdefault(1, []).append(
            (np.repeat(ids, size)[there.ravel()], block[there][:, None]))
    dots = {1: tuple(map(np.concatenate, zip(*dots[1])))} if dots else {}
    start, end, far = (np.array(item) for item in zip(*made)) if made \
        else (np.empty(0, int), np.empty(0, int), np.empty(0))

    def more(rows):
        if rows is None or len(rows) != len(points):
            return rows
        share = far.reshape(-1, *[1] * (rows.ndim - 1))
        return np.concatenate([rows, rows[start] * (1.0 - share)
                               + rows[end] * share])
    return replace(
        part, points=more(points), polygons=polygons, strips=strips,
        lines=lines, dots=dots, normals=more(part.normals),
        colours=part.colours if part.by_cell else more(part.colours),
        scale=part.scale and _Scale(more(part.scale.at), part.scale.colours))


def _in_front(matrix, ends) -> np.ndarray | None:
    """DP-8749. The line *ends* (2, 3) from the near plane on, or None."""
    off = np.append(ends, [[1.0], [1.0]], axis=1) @ (matrix[2] + matrix[3])
    if (off < 0).all():
        return None
    if (off < 0).any():
        met_at = ends[0] + off[0] / (off[0] - off[1]) * (ends[1] - ends[0])
        ends = np.where((off < 0)[:, None], met_at, ends)
    return ends


def _geometry(scene: Scene, part: _Part, matrix, shade, bright,
              drawn: list) -> None:
    placed = part.placed
    part = _ahead(part if part.scale is None else _loose(part),
                  matrix @ placed)
    points = part.points
    first_line, first_poly, first_strip = part.first
    wireframe, width = part.wireframe, part.width
    inScene = points @ placed[:3, :3].T + placed[:3, 3]
    xy, depth = _screen(matrix @ placed, points, scene.width, scene.height)
    far_off = points @ (matrix @ placed)[3, :3] + (matrix @ placed)[3, 3]
    # DP-8365. The edge between two see-through faces is drawn by both, one
    # line over the other; on the screen each draws the half on its side.
    edge_width = width / 2 if part.edge is not None and len(part.edge) > 3 \
        else width

    def away(corners):
        """DP-8365. Which faces the screen leaves out for the side they show.

        Their corners run round to the left on the front, as seen on the
        screen; here y runs down.
        """
        x, y = np.moveaxis(corners - corners[:, :1], 2, 0)
        turn = np.sign((x * np.roll(y, -1, 1) - y * np.roll(x, -1, 1)).sum(1))
        return np.isin(turn, part.culled)

    def looks(cells, nodes, light):
        """The fill and the edge of some faces, as a :class:`Scene` has them."""
        rgb, alpha = part.fills(cells, nodes, light)
        fill = _as_colours(rgb, alpha)
        return ([None] * len(fill), fill) if wireframe \
            else (fill, part.edges(rgb))

    for size, (ids, block) in part.polygons.items():
        if size < 3:
            continue
        if part.culled:
            shown = ~away(xy[block])
            ids, block = ids[shown], block[shown]
        if not len(ids):
            continue
        light = shade(inScene[block], part)
        corners = xy[block]
        sound = np.isfinite(corners).all(axis=(1, 2))
        if not sound.all():
            ids, block, corners, light = (
                ids[sound], block[sound], corners[sound], light[sound])
        deep = _moved(corners, depth[block], part.face_offset)
        if sound.all() and not wireframe:
            drawn.append((len(scene.polygons), corners, deep, 0.0))
        fill, edge = looks(first_poly + ids, block, light)
        if part.scale is not None and not wireframe:
            _inlay(scene, part, corners, far_off[block], block, light)
        scene.polygons.extend(zip(deep.mean(axis=1).tolist(), corners, fill,
                                  edge,
                                  [edge_width] * len(fill)))
    # DP-8138. The outline of the cutting plane is a tube, made of strips.
    first_piece = len(scene.polygons)
    for size, (ids, block) in part.strips.items():
        for row, cell in zip(block, ids):
            threes = np.stack([row[:-2], row[1:-1], row[2:]], axis=1)
            fills, edges = looks(np.full(len(threes), first_strip + cell),
                                 threes, shade(inScene[threes], part)
                                 )                                  # DP-8366
            deep = _moved(xy[threes], depth[threes], part.face_offset)
            for nodes, own, fill, edge in zip(threes, deep, fills, edges):
                # In short pieces: one depth for a whole edge of the plane put
                # part of it behind a mesh that the screen has behind it.
                for piece in _pieces(np.column_stack([xy[nodes], own])):
                    scene.polygons.append((float(piece[:, 2].mean()),
                                           piece[:, :2], fill, edge, width))
    if len(scene.polygons) > first_piece:
        drawn.append((first_piece, len(scene.polygons)))
    along = None
    if part.normals is not None:
        along = part.normals @ np.linalg.inv(placed[:3, :3])
        along /= np.maximum(np.linalg.norm(along, axis=1), 1e-300)[:, None]
    plain = 1.0 if part.lighting else part.ambient + part.diffuse  # DP-8464
    for size, (ids, block) in part.lines.items():
        pairs = np.stack([block[:, :-1], block[:, 1:]], axis=2).reshape(-1, 2)
        if not len(pairs):
            continue
        if along is None:
            light = np.zeros((len(pairs), 2, 3))
            light[:, 0] = plain
        else:
            light = bright(along[pairs].mean(axis=1),
                           inScene[pairs].mean(axis=1), part)
        ends = _moved(xy[pairs], depth[pairs], part.line_offset)
        cells, places = np.repeat(first_line + ids, size - 1), xy[pairs]
        if part.scale is None:
            colours = _as_colours(*part.fills(cells, pairs, light))
        else:                                                   # DP-8664
            at = part.scale.at[pairs]
            # A line is a triangle with two corners in one place.
            whole = np.dstack([places, at, far_off[pairs]])[
                :, [0, 1, 1]]
            known = np.flatnonzero(np.isfinite(at).all(axis=1))
            whose, pieces, middle = part.scale.cut(whole[known])
            whose = known[whose]
            flat = np.setdiff1d(np.arange(len(pairs)), whose)
            whose = np.concatenate([whose, flat])
            run = np.concatenate([pieces[:, :2], places[flat]])
            along_it = places[whose, 1] - places[whose, 0]
            long = np.maximum((along_it ** 2).sum(axis=1), 1e-300)
            part_of = np.einsum('ijk,ik->ij', run - places[whose, :1],
                                along_it) / long[:, None]
            ends = ends[whose, :1] + part_of * np.diff(ends[whose], axis=1)
            places = run
            colours = _as_colours(*part.fills(
                cells, None, light[whose],
                np.concatenate([middle, at[flat].mean(axis=1)])))
        scene.line_depths.update(zip(
            range(len(scene.lines), len(scene.lines) + len(places)),
            ends))
        scene.lines.extend(zip(ends.mean(axis=1).tolist(), places, colours,
                               [width] * len(places)))
    for size, (ids, block) in part.dots.items():
        nodes = block.ravel()
        own = [part.base] * len(nodes)
        if part.colours is not None or part.scale is not None:
            light = np.zeros((len(nodes), 2, 3))                # DP-8664
            light[:, 0] = plain
            own = _as_colours(*part.fills(
                np.repeat(ids, size), nodes[:, None], light))
        scene.points.extend(zip(
            (depth[nodes] + part.dot_offset[1]).tolist(), xy[nodes],
            own, [part.dot] * len(nodes)))


def _overlay(scene: Scene, renderer, actor, mapper, vtk_to_numpy) -> None:
    """A 2-D polydata overlay, in front of the 3-D scene.

    Its points are viewport pixels (or pass through the mapper's transform
    coordinate). DP-8713: a translucent fill, the plate of a value, has its
    opacity: as its outline alone, white letters stood on a pale ground.
    """
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    data = mapper.GetInput()
    if not isinstance(data, vtkPolyData) or data.GetNumberOfPoints() == 0:
        return
    points = vtk_to_numpy(data.GetPoints().GetData()).astype(np.float64)
    transform = mapper.GetTransformCoordinate()
    if transform is not None:
        xy = []
        for x, y, z in points:
            transform.SetValue(float(x), float(y), float(z))
            xy.append(transform.GetComputedDoubleViewportValue(renderer)[:2])
        xy = np.array(xy, dtype=np.float64).reshape(-1, 2)
    else:
        offset = actor.GetPositionCoordinate(
        ).GetComputedDoubleViewportValue(renderer)
        xy = points[:, :2] + np.array(offset[:2], dtype=np.float64)
    xy = np.stack([xy[:, 0], scene.height - xy[:, 1]], axis=1)
    prop = actor.GetProperty()
    glass = float(prop.GetOpacity())
    if glass <= 0.0:
        return
    colour = _rgb(prop.GetColor()) + ((glass,) if glass < 0.99 else ())
    width = float(prop.GetLineWidth())
    # In the order they are laid on the screen: a dot over its leader.
    near = -2.0 - 1e-9 * scene.overlays
    scene.overlays += 1
    for _size, (_ids, block) in _cell_blocks(data.GetPolys(),
                                             vtk_to_numpy).items():
        for row in block:
            corners = xy[row]
            if np.all(np.isfinite(corners)):
                scene.polygons.append((near, corners, colour, None, 0.0))
                scene.plates.append((len(scene.texts), corners.min(axis=0),
                                     corners.max(axis=0)))
    for _size, (_ids, block) in _cell_blocks(data.GetLines(),
                                             vtk_to_numpy).items():
        for row in block:
            for a, b in zip(row[:-1], row[1:]):
                pair = xy[[a, b]]
                if np.all(np.isfinite(pair)):
                    scene.lines.append((near, pair, colour, width))
    for _size, (_ids, block) in _cell_blocks(data.GetVerts(),
                                             vtk_to_numpy).items():
        for row in block:
            for node in row:
                scene.points.append((near, xy[node], colour,
                                     float(prop.GetPointSize())))


def _seen(matrix, point) -> bool:
    """DP-8749. Whether *point* is beyond the near plane."""
    return bool((matrix[2] + matrix[3]) @ np.append(point, 1.0) >= 0)


def _labels(scene: Scene, mapper, matrix) -> None:
    from vtkmodules.util.numpy_support import vtk_to_numpy

    data = mapper.GetInput()
    name = mapper.GetFieldDataName()
    array = data.GetPointData().GetAbstractArray(name) if name else None
    if array is None:
        return
    points = vtk_to_numpy(data.GetPoints().GetData()).astype(np.float64)
    xy, depth = _screen(matrix, points, scene.width, scene.height)
    style = mapper.GetLabelTextProperty()
    # The window writes these flat, so also from before the near plane, but
    # not from behind the eye.
    ahead = points @ matrix[3, :3] + matrix[3, 3] > 0 \
        if matrix[3, :3].any() else depth >= -1.0
    for index in range(len(points)):
        if np.all(np.isfinite(xy[index])) and ahead[index]:
            _lines_at(scene, xy[index], str(array.GetValue(index)), style,
                      float(depth[index]))


def _box_behind(scene: Scene, at, text: str, style) -> None:
    """DP-8366. The box and the frame the screen has behind the next text."""
    from foammesh.rendering.label_style import text_writer

    ground = float(style.GetBackgroundOpacity())
    if ground <= 0.0 and not style.GetFrame():
        return
    extent = [0, 0, 0, 0]
    maker = text_writer()
    if maker is None or not maker.GetBoundingBox(
            style, text, extent, scene.dpi):
        return
    left, right, low, high = extent
    corners = np.array(at, dtype=float) + [
        (left, -high), (right + 1, -high), (right + 1, -low), (left, -low)]
    scene.boxes[len(scene.labels)] = (
        corners, _rgb(style.GetBackgroundColor()) + (
            (ground,) if ground < 0.99 else ()) if ground > 0.0 else None,
        _rgb(style.GetFrameColor()) if style.GetFrame() else None,
        float(style.GetFrameWidth()))


def _lines_at(scene: Scene, at, text: str, style, depth=-2.0) -> None:
    """A text of any number of lines at its place *at*, as VTK draws it.

    DP-8713. Its plate was VTK's and its lines were set by a guess, so the
    last one hung out of the plate; a shadow was left out.
    """
    text = str(text)
    if not text.strip():
        return
    first = len(scene.labels)
    _box_behind(scene, at, text, style)
    lines = text.split('\n')
    aside, feet = label_style.line_places(style, len(lines), scene.dpi)
    side = {0: 'start', 1: 'middle', 2: 'end'}.get(
        int(style.GetJustification()), 'start')
    for line, foot in zip(lines, feet):
        _line(scene, (at[0] + aside, at[1] - foot), line, style, side, depth)
    scene.texts.append((first, len(scene.labels)))


def _under_later_plates(scene: Scene) -> None:
    """DP-8767. The screen lays texts and plates down one after another: the
    name of a check lies under the value of the worst cell put there later. A
    text that is on a plate of its own stays over all of them."""
    if not scene.plates:
        return
    after = np.array([plate[0] for plate in scene.plates])
    low = np.array([plate[1] for plate in scene.plates])
    high = np.array([plate[2] for plate in scene.plates])
    for number, (first, end) in enumerate(scene.texts):
        if first in scene.boxes:
            area = scene.boxes[first][0]
        else:
            area = []
            for index in range(first, end):
                _depth, (x, y), _text, _colour, side, size = scene.labels[index]
                wide = scene.looks[index][0]
                x -= {'middle': 0.5, 'end': 1.0}.get(side, 0.0) * wide
                area += [(x, y - size), (x + wide, y)]
            area = np.array(area)
        if not len(area):
            continue
        meets = ((low < area.max(axis=0)) & (high > area.min(axis=0))
                 ).all(axis=1)
        if meets[after > number].any() and not meets[after <= number].any():
            scene.beneath.update(range(first, end))


def _line(scene: Scene, at, text: str, style, side: str, depth=-2.0) -> None:
    """One line, the foot of its letters at *at*."""
    if not text.strip():
        return
    shade = None
    if style.GetShadow():
        shade = [0.0, 0.0, 0.0]
        style.GetShadowColor(shade)
    scene.looks[len(scene.labels)] = (
        label_style.line_width(style, text, scene.dpi),
        tuple(shade) if shade else None, *label_style.slant(style))
    scene.labels.append((depth, np.array(at, dtype=float), text,
                         _rgb(style.GetColor()), side,
                         style.GetFontSize() * scene.dpi / 72.0))


def _text_actor(scene: Scene, renderer, actor) -> None:
    text = actor.GetInput()
    if not text:
        return
    x, y = actor.GetPositionCoordinate().GetComputedDoubleViewportValue(renderer)
    _lines_at(scene, (x, scene.height - y), text, actor.GetTextProperty())


def _billboard(scene: Scene, actor, matrix) -> None:
    text = actor.GetInput()
    if not text:
        return
    xy, _depth = _screen(matrix, np.array([actor.GetPosition()], dtype=float),
                         scene.width, scene.height)
    if np.all(np.isfinite(xy[0])) and _seen(matrix, actor.GetPosition()):
        _lines_at(scene, xy[0], text, actor.GetTextProperty())


def _ruler(scene: Scene, ruler, matrix) -> None:
    """DP-8121. The ruler: its line, its two ends and the length it says.

    It has no mapper, so it was left out of the drawing.
    """
    from vtkmodules.vtkRenderingCore import vtkTextProperty

    ends, _depth = _screen(matrix, np.array(
        [ruler.GetPoint1WorldPosition(), ruler.GetPoint2WorldPosition()],
        dtype=float), scene.width, scene.height)
    if not np.all(np.isfinite(ends)):
        return
    axis = ruler.GetAxis()
    colour = _rgb(ruler.GetAxisProperty().GetColor())
    scene.lines.append((-2.0, ends, colour,
                        float(ruler.GetAxisProperty().GetLineWidth())))
    for end in ends:
        scene.points.append((-2.0, end, colour, 6.0))
    style = axis.GetTitleTextProperty()
    text = str(axis.GetTitle())
    # DP-8713. VTK sizes it by the window, whatever its style says, and sets
    # it under the middle of the line at any slope (MEASURED, 9.6.2).
    own = vtkTextProperty()
    own.ShallowCopy(style)
    high = int(0.015 * axis.GetFontFactor() * (scene.width + scene.height))
    if axis.GetUseFontSizeFromProperty():
        high = label_style.text_size(own, text, scene.dpi)[1]
    else:
        own.SetFontSize(max(high, 4))
        while own.GetFontSize() > 4 and label_style.text_size(
                own, text, scene.dpi)[1] > high + 0.5:
            own.SetFontSize(own.GetFontSize() - 1)
    _line(scene, ends.mean(axis=0) + (0.0, high + 2.5), text, own, 'middle')


def _on_an_axis(scene: Scene, matrix, edge, index: int, out, down, turn):
    """DP-8713. The writer of the numbers and the title of an axis of the box.

    On the screen they are no flat texts: they lie along the axis in space, as
    foreshortened as it is, and stand off across the way the camera sees it
    (MEASURED, 9.6.2, over directions, window sizes and letter sizes).
    """
    from foammesh.rendering import label_style

    half = np.array([scene.width / 2.0, scene.height / 2.0])
    step = edge[1] - edge[0]
    seen = matrix[:2, index] * half * (1.0, -1.0)
    aside = np.array([-seen[1], seen[0]]) / max(np.hypot(*seen), 1e-12)
    if aside @ out < 0:
        aside = -aside

    def written(text, style, part, size, away):
        at = np.append(edge[0] + part * step, 1.0)
        near = np.append(at[:3] + 1e-4 * step, 1.0)
        xy, _depth = _screen(matrix, np.array([at[:3], near[:3]]),
                             scene.width, scene.height)
        full = (np.linalg.norm(matrix[1, :3]) * half[1] / abs(matrix[3] @ at)
                * np.linalg.norm(step) * 1e-4)
        slant = min(float(np.hypot(*(xy[1] - xy[0]))) / max(full, 1e-12), 1.5)
        plain = label_style.line_width(style, text, scene.dpi)
        wide = plain * size / (style.GetFontSize() * scene.dpi / 72.0) * slant
        scene.looks[len(scene.labels)] = (
            wide, _rgb(style.GetShadowColor()) if style.GetShadow() else None,
            *label_style.slant(style))
        scene.beneath.add(len(scene.labels))
        scene.labels.append((-2.0, xy[0] + away * aside + 0.36 * size * down,
                             text, _rgb(style.GetColor()), 'middle', size,
                             turn))
    return written


def _axes_box(scene: Scene, box, matrix, renderer) -> None:
    """DP-8128. The axes box: its axes, ticks, grid, numbers and titles.

    ``vtkCubeAxesActor`` has no mapper and does not say what it drew, so its
    choices are made again: the same three edges of the box (checked against
    the screen from 150 directions), the grid on the three far sides, and an
    axis whose numbers are blanked keeps its line and its title.
    """
    bounds = np.array(box.GetBounds(), dtype=float).reshape(3, 2)

    def project(points):
        return (_screen(matrix, points, scene.width, scene.height)[0],
                depthsOnScreen(renderer, points))

    axes = axesOnScreen(project, box.GetBounds(), [
        getattr(box, f'Get{letter}AxisRange')() for letter in 'XYZ'],
        scene.height)
    bits = np.array([[n & 1, n >> 1 & 1, n >> 2 & 1] for n in range(8)])
    # The window too takes a corner behind the camera for the farthest one.
    far = bits[int(np.argmax(project(bounds[np.arange(3), bits])[1]))]
    size = float(box.GetScreenSize())
    # As the window has them, when it fits this box to its view.
    left_out = box.__dict__.get('left_out') or crossingNumbers({
        index: axis for index, axis in axes.items()
        if box.GetAxisLabels(index) is None
        and getattr(box, f"Get{'XYZ'[index]}AxisLabelVisibility")()}, size)
    for index, (first, ends, out, down, turn, ticks) in axes.items():
        letter = 'XYZ'[index]
        edge = np.repeat(np.where(bits[first], bounds[:, 1], bounds[:, 0])
                         [None], 2, 0)
        edge[1, index] = bounds[index, 1]
        written = _on_an_axis(scene, matrix, edge, index, out, down, turn)
        colour = _rgb(getattr(box, f'Get{letter}AxesLinesProperty')()
                      .GetColor())
        ahead = _in_front(matrix, edge)
        if ahead is not None:
            scene.lines.append((-1.5, ends if ahead is edge
                                else project(ahead)[0], colour, 1.0))
        away = 4.65 * size
        if box.GetAxisLabels(index) is None and ticks:
            style = box.GetLabelTextProperty(index)
            grid = getattr(box, f'GetDraw{letter}Gridlines')()
            pale = _rgb(getattr(box, f'Get{letter}AxesGridlinesProperty')()
                        .GetColor())
            lo, hi = getattr(box, f'Get{letter}AxisRange')()
            low, high = bounds[index]
            for number, (value, text, mark) in enumerate(ticks):
                part = (value - lo) / (hi - lo)
                there = _seen(matrix, edge[0] + part * (edge[1] - edge[0]))
                if there:
                    scene.lines.append((
                        -1.5, np.array([mark, mark - 5.0 * out]), colour, 1.0))
                if there and number not in left_out.get(index, {number}):
                    written(text, style, (value - lo) / (hi - lo),
                            1.867 * size, 2.3 * size)
                if not grid:
                    continue
                at = low + (value - lo) / (hi - lo) * (high - low)
                for side in {0, 1, 2} - {index}:       # one line on each far side
                    line = np.where([far, far], bounds[:, 1], bounds[:, 0])
                    line[:, index] = at
                    line[:, side] = bounds[side]
                    line = _in_front(matrix, line)
                    if line is not None:
                        scene.lines.append((2.0, project(line)[0], pale, 1.0))
            away = 5.72 * size
        title = getattr(box, f'Get{letter}Title')()
        if title.strip() and _seen(matrix, edge.mean(axis=0)) and getattr(
                box, f'Get{letter}AxisLabelVisibility')():
            written(title, box.GetTitleTextProperty(index), 0.5, 2.4 * size,
                    away)


def _table_colour(lut, value) -> tuple:
    """DP-8660. A lookup table has no GetColor of one argument: a drawing with
    a colour scale in it was refused."""
    colour = [0.0, 0.0, 0.0]
    lut.GetColor(value, colour)
    return tuple(colour)


def _apart(places: list, heights: list) -> list:
    """The middles of some texts, from the top, moved apart as VTK does it:
    those too near to each other are spread evenly about their own middle."""
    blocks = []                          # [middle, [offset of each], height]
    for place, high in zip(places, heights):
        blocks.append([place, [0.0], high])
        while len(blocks) > 1 and (
                blocks[-1][0] - blocks[-2][0]
                < (blocks[-1][2] + blocks[-2][2]) / 2.0):
            low, up = blocks.pop(), blocks.pop()
            count, more = len(up[1]), len(low[1])
            middle = (up[0] * count + low[0] * more) / (count + more)
            total = up[2] + low[2]
            blocks.append([middle, [
                *(one - (total - up[2]) / 2.0 for one in up[1]),
                *(one + (total - low[2]) / 2.0 for one in low[1])], total])
    return [middle + one for middle, rest, _high in blocks for one in rest]


def _beside_the_colours(scene: Scene, said: list, style, left, right,
                        after: bool) -> None:
    """The words beside a scale, each with its short line to the colours.
    *said* is ``[(middle, words, colour)]``."""
    from vtkmodules.vtkRenderingCore import vtkTextProperty

    said = sorted((row for row in said if str(row[1] or '').strip()),
                  key=lambda row: row[0])
    own = vtkTextProperty()
    own.ShallowCopy(style)
    own.SetVerticalJustificationToCentered()
    (own.SetJustificationToRight if after else own.SetJustificationToLeft)()
    edge, away = (left, -1.0) if after else (right, 1.0)
    size = style.GetFontSize() * scene.dpi / 72.0
    middles = _apart([row[0] for row in said], [
        1.22 * size * len(str(row[1]).split('\n')) for row in said])
    for (place, words, colour), middle in zip(said, middles):
        scene.lines.append((-2.0, np.array(
            [[edge + 2.0 * away, place], [edge + 10.0 * away, middle]]),
            colour, 1.0))
        _lines_at(scene, (edge + 12.0 * away, middle), words, own)


def _scalar_bar(scene: Scene, renderer, bar) -> None:
    """The colour bar as strips and its title and tick labels as text.

    DP-8713. Its parts stand where ``vtkScalarBarActor`` puts them, which
    does not say so itself (MEASURED, 9.6.2, for its sizes and options).
    """
    from vtkmodules.vtkRenderingCore import vtkTextProperty

    lut = bar.GetLookupTable()
    if lut is None:
        return
    x1, y1 = bar.GetPositionCoordinate().GetComputedDoubleViewportValue(renderer)
    x2, y2 = bar.GetPosition2Coordinate().GetComputedDoubleViewportValue(renderer)
    if x2 < x1 or y2 < y1:                 # Position2 is relative to Position
        x2, y2 = x1 + x2, y1 + y2
    left, right = x1, x2
    top, bottom = scene.height - y2, scene.height - y1
    width, height = right - left, bottom - top
    if width <= 1 or height <= 1:
        return
    title_style, number_style = (bar.GetTitleTextProperty(),
                                 bar.GetLabelTextProperty())
    dots = scene.dpi / 72.0
    title_size, label_size = (title_style.GetFontSize() * dots,
                              number_style.GetFontSize() * dots)
    low, high = lut.GetRange()
    vertical = int(bar.GetOrientation()) == 1
    after = bar.GetTextPosition() == bar.SucceedScalarBar
    ratio = max(min(float(bar.GetBarRatio()), 1.0), 0.05)
    steps = 64
    named = lut.GetNumberOfAnnotatedValues() if lut.GetIndexedLookup() else 0
    numbers = 0 if named else int(bar.GetNumberOfLabels())
    title = bar.GetTitle() or ''
    bar_top = top
    if title.strip():
        bar_top += max(label_style.text_size(
            title_style, title, scene.dpi)[1] - 1.0, 0.0)
        _aside, feet = label_style.line_places(
            title_style, len(title.split('\n')), scene.dpi)
        foot = bar_top - 0.25 * title_size - (
            label_size / 2.0 if not named else -2.0)
        if not vertical:
            foot = top + title_size
        for line, up in zip(title.split('\n'), feet):
            _line(scene, (left + width / 2.0 - 2.0, foot - up + feet[-1]),
                  line, title_style, 'middle')

    def slab_of(corners, colour):
        scene.polygons.append((-2.0, np.array(corners), tuple(colour[:3]),
                               None, 0.0))

    if vertical:
        wide = max(width * ratio - 1.0, 5.0)
        x0 = left + 1.0 if after else right - 2.0 - wide
        x1 = x0 + wide
        bar_bottom = bottom - 4.0

        def slab(y0, y1, colour):
            slab_of([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], colour)

        said = []
        marked = bar.GetDrawAnnotations()
        if named:
            # DP-8267. A legend of names: a swatch and its name for each, the
            # first on top, as on the screen. It came out as a scale 0 to 1.
            step = (bar_bottom - bar_top) / named
            pad = min(4.0, step / 3.0)
            for row in range(named):
                y = bar_top + row * step
                colour = lut.GetTableValue(row)
                slab(y + pad, y + step - pad, colour)
                said.append((y + step / 2.0, lut.GetAnnotation(row),
                             tuple(colour[:3])))
        else:
            # DP-8592. The boxes at the ends and what each is.
            side = min(wide, (bottom - top) / 4.0) - 1.0
            below = marked and bar.GetDrawNanAnnotation()
            if below:
                y = bottom - 1.0 - side
                slab(y, y + side, lut.GetNanColor())
                said.append((y + side / 2.0, bar.GetNanAnnotation(),
                             tuple(lut.GetNanColor()[:3])))
                bar_bottom = y - 4.0
            if marked and bar.GetDrawAboveRangeSwatch():
                bar_top += 1.0 if below else 0.0
                slab(bar_top, bar_top + side, lut.GetAboveRangeColor())
                said.append((bar_top + side / 2.0,
                             bar.GetAboveRangeAnnotation(),
                             tuple(lut.GetAboveRangeColor()[:3])))
                bar_top += side + (4.0 if below else 1.0)
            tall = (bar_bottom - bar_top) / steps
            for step in range(steps):
                y = bar_bottom - (step + 1) * tall
                slab(y, y + tall + (0.3 if step else 0.0), _table_colour(
                    lut, low + (high - low) * (step + 0.5) / steps))
            for index in range(lut.GetNumberOfAnnotatedValues()
                               if marked else 0):
                value = lut.GetAnnotatedValue(index).ToDouble()
                if low <= value <= high and high > low:
                    said.append((
                        bar_bottom - (value - low) / (high - low)
                        * (bar_bottom - bar_top), lut.GetAnnotation(index),
                        _table_colour(lut, value)))
        _beside_the_colours(scene, said, bar.GetAnnotationTextProperty(),
                            x0, x1, after)
    else:
        bar_height = max(height * ratio, 6.0)
        bar_top = top + (title_size * 1.4 if title else 0.0)
        bar_left, bar_right = left + label_size, right - label_size
        long = (bar_right - bar_left) / steps
        for step in range(steps):
            x = bar_left + step * long
            slab_of([[x, bar_top], [x + long + 0.3, bar_top],
                     [x + long + 0.3, bar_top + bar_height],
                     [x, bar_top + bar_height]], _table_colour(
                         lut, low + (high - low) * (step + 0.5) / steps))
    if named or numbers < 1:
        return
    form = bar.GetLabelFormat() or '%g'
    blanks = len(form) - len(form.strip())       # its gap (DP-8711)
    gap = max(4.0, blanks * 0.28 * label_size)
    own = vtkTextProperty()
    own.ShallowCopy(number_style)
    own.SetVerticalJustificationToCentered()
    own.SetJustificationToCentered()
    if vertical:
        (own.SetJustificationToLeft if after else own.SetJustificationToRight)()
    for number in range(numbers):
        fraction = number / max(numbers - 1, 1)
        value = low + (high - low) * fraction
        try:
            text = form.strip() % value
        except (TypeError, ValueError):
            text = '%g' % value
        if vertical:
            at = (x1 + 1.0 + gap if after else x0 + 1.0 - gap,
                  bar_bottom - fraction * (bar_bottom - bar_top) - 1.0)
        else:
            at = (bar_left + fraction * (bar_right - bar_left),
                  bar_top + bar_height + label_size * 0.75)
        _lines_at(scene, at, text, own)


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
# DP-8710. No %g here: PDF has no numbers with an exponent, and a reader stops
# or leaves out what it cannot read after "9.27903e-05".

def _ordered(scene: Scene):
    """Primitives far to near (larger NDC depth is farther)."""
    depths, kinds, places, sound = [], [], [], []
    for kind, rows in enumerate((scene.polygons, scene.lines, scene.points)):
        if not rows:
            continue
        spots = [np.reshape(row[1], (-1, 2)) for row in rows]
        owner = np.repeat(np.arange(len(rows)), [len(spot) for spot in spots])
        bad = ~np.isfinite(np.concatenate(spots)).all(axis=1)
        depth = np.array([row[0] for row in rows], dtype=float)
        depths.append(depth)
        kinds.append(np.full(len(rows), kind))
        places.append(np.arange(len(rows)))
        # DP-8710. What is at no place cannot be written: "nan" is no number
        # there.
        sound.append(np.isfinite(depth) & (np.bincount(
            owner[bad], minlength=len(rows)) == 0))
    if not depths:
        return []
    depth, kind, place, sound = map(np.concatenate,
                                    (depths, kinds, places, sound))
    order = np.lexsort((kind, -depth))
    order = order[sound[order]]
    return list(zip(depth[order].tolist(), kind[order].tolist(),
                    place[order].tolist()))


def _layers(scene: Scene) -> tuple:
    """:func:`_ordered` in two: the model, and what is laid over it."""
    items = _ordered(scene)
    at = next((number for number, item in enumerate(items)
               if item[0] <= _FRONT), len(items))
    return items[:at], items[at:]


def _rgba(colours) -> np.ndarray:
    return np.array([(0.0, 0.0, 0.0, 1.0) if not c else c if len(c) > 3
                     else (*c, 1.0) for c in colours],
                    dtype=float).reshape(-1, 4)


_TWO = ['%02x' % level for level in range(256)]
_FOUR = [('%.4f' % (level / 1e4)).rstrip('0').rstrip('.')
         for level in range(10001)]


def _hexes(colours) -> list:
    """:func:`_hex` of many colours; what is no colour gets black."""
    levels = np.rint(np.clip(_rgba(colours)[:, :3], 0, 1) * 255).astype(int)
    return ['#' + _TWO[r] + _TWO[g] + _TWO[b] for r, g, b in levels.tolist()]


def _inks(colours, ground=None) -> list:
    """:func:`_ink` of many colours; with a *ground*, as they are on it."""
    rgba = _rgba(colours)
    rgb = rgba[:, :3]
    if ground is not None:
        rgb = rgba[:, 3:] * rgb + (1.0 - rgba[:, 3:]) * np.array(ground[:3])
    levels = np.rint(np.clip(rgb, 0, 1) * 1e4).astype(int)
    return [_FOUR[r] + ' ' + _FOUR[g] + ' ' + _FOUR[b]
            for r, g, b in levels.tolist()]


def _corners(polygons, first: str, then: str, end: str, height=None) -> list:
    """The outline of each polygon in the words of a file: *first* for the
    first corner, *then* for each other; y runs up from *height*."""
    if not polygons:
        return []
    corners = [np.reshape(shape[1], (-1, 2)) for shape in polygons]
    counts = list(map(len, corners))
    flat = np.concatenate(corners).astype(float)
    if height is not None:
        flat[:, 1] = height - flat[:, 1]
    flat = flat.ravel().tolist()
    form = {count: ' '.join([first] + [then] * (count - 1)) + end
            for count in set(counts)}
    out, at = [], 0
    for count in counts:
        out.append(form[count] % tuple(flat[at:at + 2 * count]))
        at += 2 * count
    return out


def _label_order(scene: Scene, beneath: bool | None = None):
    """``(box or None, look, label)`` far to near: the nearest text is written
    last. *look*: see :attr:`Scene.looks`. DP-8719: *beneath* the overlays,
    over them, or all."""
    order = sorted((index for index, label in enumerate(scene.labels)
                    if np.isfinite(label[1]).all()
                    and beneath in (None, index in scene.beneath)),
                   key=lambda index: -scene.labels[index][0])
    return [(scene.boxes.get(index), scene.looks.get(index, _PLAIN),
             scene.labels[index]) for index in order]


#: A text of no known width, without a shadow, upright and not bold.
_PLAIN = (0.0, None, False, False)
#: The faces of a file by (bold, italic).
_FACES = {
    'Helvetica': ('Helvetica', 'Helvetica-Oblique', 'Helvetica-Bold',
                  'Helvetica-BoldOblique'),
    'Times-Roman': ('Times-Roman', 'Times-Italic', 'Times-Bold',
                    'Times-BoldItalic'),
    'Courier': ('Courier', 'Courier-Oblique', 'Courier-Bold',
                'Courier-BoldOblique')}


def _face(font: str, bold: bool, italic: bool) -> str:
    plain = label_style.POSTSCRIPT_FONT.get(font, 'Helvetica')
    return _FACES[plain][2 * bool(bold) + bool(italic)]


def _copies(xy, colour, shade) -> list:
    """Where and in which colour a text is written: its shadow first, a dot
    to the right and below as VTK has it (DP-8713)."""
    return [*([(np.asarray(xy) + 1.0, shade)] if shade else []), (xy, colour)]


#: Signs the fonts of PDF and PostScript lack, and what is written for them.
_WRITTEN_AS = str.maketrans({
    '\u2212': '-', '\u2264': '<=', '\u2265': '>=', '\u2248': '~',
    '\u2192': '->', '\u2009': ' ', '\u202f': ' '})


def _ps_escape(text: str) -> str:
    """*text* as the inside of a PostScript or PDF string.

    DP-8137. Its bytes are those of WinAnsiEncoding, which both writers name:
    read by the font's own encoding a superscript 3 was a double dagger.
    """
    said = text.translate(_WRITTEN_AS).encode('cp1252', 'replace')
    return ''.join('\\' + chr(byte) if byte in b'\\()' else
                   chr(byte) if 32 <= byte < 127 else '\\%03o' % byte
                   for byte in said)


def not_held(scene: Scene, fmt: str) -> str:
    """What a file of format *fmt* cannot hold of *scene*; '' for nothing."""
    fmt, said = fmt.upper(), []
    if fmt in ('EPS', 'PS') and scene.see_through:
        said.append(f'{fmt} has no transparency: with something see-through '
                    'on the screen its shapes are written as a picture of '
                    'dots, which blurs when it is enlarged. SVG and PDF stay '
                    'sharp at any size.')
    if fmt != 'SVG':
        text = ''.join(label[2] for label in scene.labels)
        missing = sorted({
            sign for sign in text.translate(_WRITTEN_AS)
            if sign != '?' and sign.encode('cp1252', 'replace') == b'?'})
        if missing:
            said.append(f'The font of {fmt} has no sign for '
                        f'{" ".join(missing[:10])}: a question mark stands '
                        'for it. SVG keeps it.')
    return ' '.join(said)


def _full(colour) -> tuple:
    return tuple(max(0.0, min(1.0, c)) for c in colour[:3])


def _ink(colour) -> str:
    """A colour as three numbers of PDF and PostScript, without exponents."""
    return ' '.join(('%.4f' % c).rstrip('0').rstrip('.') for c in _full(colour))


def _hex(rgb) -> str:
    return '#%02x%02x%02x' % tuple(int(round(max(0, min(1, c)) * 255))
                                   for c in rgb[:3])


def _escape(text: str) -> str:
    return (text.replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;'))


def _faint(alpha: float) -> str:
    return ' opacity="%.3f"' % alpha if alpha < 1.0 else ''


def write_svg(scene: Scene, path) -> Path:
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
           'viewBox="0 0 %d %d">' % (scene.width, scene.height, scene.width,
                                     scene.height)]
    if not scene.transparent:
        out.append('<rect width="100%%" height="100%%" fill="%s"/>'
                   % _hex(scene.background))
    corners_of = _corners(scene.polygons, '%.2f,%.2f', '%.2f,%.2f', '')
    fills = _hexes(shape[2] for shape in scene.polygons)
    edges = _hexes(shape[3] for shape in scene.polygons)

    def shape(kind, index):
        if kind == 0:
            _d, _pts, fill, edge, width = scene.polygons[index]
            text = corners_of[index]
            # A solid face is stroked in its own colour to close the seam to
            # the next one; a see-through one would show that as a line.
            alpha = _opacity(fill or edge)
            seam = fills[index] if fill and alpha == 1.0 else 'none'
            out.append('<polygon points="%s" fill="%s" stroke="%s" '
                       'stroke-width="%.2f" stroke-linejoin="round"%s/>'
                       % (text, fills[index] if fill else 'none',
                          edges[index] if edge else seam,
                          width if edge else 0.4, _faint(alpha)))
            more = _beyond(fill)
            if more:           # a viewer without this mode lays it over
                share = max(more)
                out.append('<polygon points="%s" fill="%s" opacity="%.3f" '
                           'style="mix-blend-mode:plus-lighter"/>' % (
                               text, _hex([m / share for m in more]), share))
        elif kind == 1:
            _d, pts, colour, width = scene.lines[index]
            out.append('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" '
                       'stroke="%s" stroke-width="%.2f"%s/>'
                       % (*pts[0], *pts[1], _hex(colour), width,
                          _faint(_opacity(colour))))
        else:
            _d, xy, colour, size = scene.points[index]
            out.append('<circle cx="%.2f" cy="%.2f" r="%.2f" fill="%s"%s/>'
                       % (*xy, size / 2.0, _hex(colour),
                          _faint(_opacity(colour))))

    family = _escape(label_style.SVG_FAMILY.get(scene.font, 'Helvetica'))

    def texts(beneath):
        for box, look, (_d, xy, text, colour, anchor, size, *turn) in \
                _label_order(scene, beneath):
            if box:
                corners, fill, frame, width = box
                out.append(
                    '<polygon points="%s" fill="%s" fill-opacity="%.3f" '
                    'stroke="%s" stroke-width="%.2f"/>'
                    % (' '.join('%.2f,%.2f' % tuple(p) for p in corners),
                       _hex(fill) if fill else 'none', _opacity(fill),
                       _hex(frame) if frame else 'none', width))
            wide, shade, bold, italic = look
            drawn = (' font-weight="bold"' if bold else '') + (
                ' font-style="italic"' if italic else '') + (
                ' textLength="%.1f" lengthAdjust="spacingAndGlyphs"' % wide
                if wide else '')
            if '  ' in text.strip():                  # SVG makes one blank of two
                drawn += ' xml:space="preserve"'
            for at, ink in _copies(xy, colour, shade):
                turned = (' transform="rotate(%.1f %.2f %.2f)"' % (*turn, *at)
                          if turn else '')
                # A shadow repeats the word: it is not to be read out twice.
                out.append('<text%s x="%.2f" y="%.2f" font-family="%s" '
                           'font-size="%.1f" text-anchor="%s" fill="%s"%s%s>%s'
                           '</text>' % ('' if at is xy else ' aria-hidden="true"',
                                        *at, family, size, anchor, _hex(ink),
                                        drawn, turned, _escape(text)))

    model, over = _layers(scene)
    for _depth, kind, index in model:
        shape(kind, index)
    texts(beneath=True)                                      # DP-8719
    for _depth, kind, index in over:
        shape(kind, index)
    for _d, xy, size, pixels, opacity in scene.images:
        out.append('<image x="%.2f" y="%.2f" width="%.2f" height="%.2f" '
                   'opacity="%.3f" href="data:image/png;base64,%s"/>'
                   % (*xy, *size, opacity,
                      base64.b64encode(_png(pixels)).decode('ascii')))
    texts(beneath=False)
    out.append('</svg>')
    path = Path(path)
    path.write_text('\n'.join(out), encoding='utf-8')
    return path


#: WinAnsiEncoding where PostScript's ISOLatin1Encoding differs from it.
_WIN_ANSI = {
    39: 'quotesingle', 45: 'hyphen', 96: 'grave', **dict(zip(
        (128, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 142, 145,
         146, 147, 148, 149, 150, 151, 152, 153, 154, 155, 156, 158, 159),
        'Euro quotesinglbase florin quotedblbase ellipsis dagger daggerdbl '
        'circumflex perthousand Scaron guilsinglleft OE Zcaron quoteleft '
        'quoteright quotedblleft quotedblright bullet endash emdash tilde '
        'trademark scaron guilsinglright oe zcaron Ydieresis'.split()))}


def _ps_image(rgb, xy, size, height, clear=None) -> list:
    """The bitmap *rgb*, its *clear* colour left out, with its top left at *xy*."""
    up, across = rgb.shape[:2]
    data = zlib.compress(rgb.tobytes(), 9).hex()
    kind = ('/ImageType 1' if clear is None
            else '/ImageType 4 /MaskColor [%d %d %d]' % tuple(clear))
    return ['gsave %.2f %.2f translate %.2f %.2f scale '
            '/DeviceRGB setcolorspace'
            % (xy[0], height - xy[1] - size[1], *size),
            '<< %s /Width %d /Height %d /BitsPerComponent 8 '
            '/Decode [0 1 0 1 0 1]' % (kind, across, up),
            '/ImageMatrix [%d 0 0 -%d 0 %d] /DataSource currentfile '
            '/ASCIIHexDecode filter /FlateDecode filter >> image'
            % (across, up, up),
            *(data[at:at + 200] for at in range(0, len(data), 200)),
            '>', 'grestore']


def _pieces_over_texts(scene: Scene, picture, over, paths) -> list:
    """DP-8719. The bitmap *picture* once more in each overlay that lies on a
    text of `Scene.beneath`: the texts are written after the bitmap."""
    spots = [(xy, max(scene.looks.get(index, _PLAIN)[0] / 2.0, size))
             for index, (_d, xy, _text, _rgb, _side, size, *_turn)
             in enumerate(scene.labels) if index in scene.beneath]
    fine = picture.shape[1] / scene.width, picture.shape[0] / scene.height
    out = []
    for _depth, kind, index in over:
        if kind != 0:
            continue
        corners = np.asarray(scene.polygons[index][1])
        low, high = corners.min(axis=0), corners.max(axis=0)
        if not any((xy + reach > low).all() and (xy - reach < high).all()
                   for xy, reach in spots):
            continue
        x0, y0 = np.maximum(np.floor(low * fine), 0).astype(int).tolist()
        x1, y1 = np.minimum(np.ceil(high * fine),
                            picture.shape[1::-1]).astype(int).tolist()
        if x1 > x0 and y1 > y0:
            out += ['gsave %s clip' % paths[index], *_ps_image(
                np.ascontiguousarray(picture[y0:y1, x0:x1]),
                (x0 / fine[0], y0 / fine[1]),
                ((x1 - x0) / fine[0], (y1 - y0) / fine[1]), scene.height),
                'grestore']
    return out


def _ps_body(scene: Scene) -> list:
    """Page-space PostScript (y up) for the EPS and PS writers."""
    height = scene.height
    out = ['%s setrgbcolor 0 0 %d %d rectfill'
           % (_ink(scene.background), scene.width, scene.height),
           '1 setlinejoin']
    paths = _corners(scene.polygons, 'newpath %.2f %.2f moveto',
                     '%.2f %.2f lineto', ' closepath', height)

    def solid(colour):             # no opacity here: as it is on the ground
        return _inks([colour], scene.background)[0]

    model, over = _layers(scene)
    if scene.see_through:                                       # DP-8194
        from foammesh.rendering.scene_painter import painted

        picture = painted(scene, model + over)
        out += _ps_image(picture, (0, 0), (scene.width, scene.height), height)
        model, over = [], _pieces_over_texts(scene, picture, over, paths)
    else:
        fills = _inks((shape[2] for shape in scene.polygons),
                      scene.background)
        edges = _inks((shape[3] for shape in scene.polygons),
                      scene.background)

    def shape(kind, index):
        if kind == 0:
            _d, _pts, fill, edge, width = scene.polygons[index]
            path = paths[index]
            if fill:
                out.append('%s setrgbcolor %s fill' % (fills[index], path))
            if edge or fill:
                out.append('%s setrgbcolor %.2f setlinewidth %s stroke'
                           % ((edges if edge else fills)[index],
                              width if edge else 0.4, path))
        elif kind == 1:
            _d, pts, colour, width = scene.lines[index]
            out.append('%s setrgbcolor %.2f setlinewidth newpath '
                       '%.2f %.2f moveto %.2f %.2f lineto stroke'
                       % (solid(colour), width, pts[0][0], height - pts[0][1],
                          pts[1][0], height - pts[1][1]))
        else:
            _d, xy, colour, size = scene.points[index]
            out.append('%s setrgbcolor newpath %.2f %.2f %.2f 0 360 '
                       'arc fill' % (solid(colour), xy[0], height - xy[1],
                                     size / 2.0))

    # The face again under a name of ours, with the encoding of _ps_escape:
    # its upper half is Latin-1's, and the rest is named here.
    names = {_face(scene.font, False, False): 'LabelFont'}
    for _box, (_w, _s, bold, italic), _label in _label_order(scene):
        names.setdefault(_face(scene.font, bold, italic),
                         'LabelFont%d' % (len(names) + 1))
    for face, name in names.items():
        out += ['/%s findfont dup length dict begin' % face,
                '{1 index /FID ne {def} {pop pop} ifelse} forall',
                '/Encoding ISOLatin1Encoding 256 array copy',
                *('dup %d /%s put' % item for item in _WIN_ANSI.items()),
                'def currentdict end /%s exch definefont pop' % name]

    def texts(beneath):
        for box, look, (_d, xy, text, colour, anchor, size, *turn) in \
                _label_order(scene, beneath):
            if box:
                corners, fill, frame, width = box
                path = 'newpath %s closepath' % ' '.join(
                    '%.2f %.2f %s' % (x, height - y, step) for (x, y), step in zip(
                        corners, ('moveto', 'lineto', 'lineto', 'lineto')))
                if fill:
                    out.append('%s setrgbcolor %s fill' % (solid(fill), path))
                if frame:
                    out.append('%s setrgbcolor %.2f setlinewidth %s stroke'
                               % (_ink(frame), width, path))
            safe = _ps_escape(text)
            shift = {'middle': '2 div neg', 'end': 'neg', 'start': '0 mul'}[anchor]
            wide, shade, bold, italic = look
            name = names[_face(scene.font, bold, italic)]
            fit = ('dup stringwidth pop dup 0 gt {%.1f exch div 1 scale} {pop} '
                   'ifelse ' % wide if wide else '')
            for at, ink in _copies(xy, colour, shade):
                show = ('%.2f %.2f moveto (%s) dup stringwidth pop %s 0 rmoveto '
                        'show' % (at[0], height - at[1], safe, shift))
                if turn or fit:
                    show = ('gsave %.2f %.2f translate %s(%s) %s0 0 moveto dup '
                            'stringwidth pop %s 0 rmoveto show grestore'
                            % (at[0], height - at[1],
                               '%.1f rotate ' % -turn[0] if turn else '',
                               safe, fit, shift))
                out.append('/%s findfont %.1f scalefont setfont %s '
                           'setrgbcolor %s' % (name, size, _ink(ink), show))

    for _depth, kind, index in model:
        shape(kind, index)
    texts(beneath=True)                                      # DP-8719
    if scene.see_through:
        out += over
    else:
        for _depth, kind, index in over:
            shape(kind, index)
    for _d, xy, size, pixels, opacity in scene.images:
        # PostScript has no opacity: the colours are mixed with the background
        # and the clear pixels are left out, by a colour nothing else has.
        share = pixels[:, :, 3:] / 255.0 * opacity
        mixed = np.round(pixels[:, :, :3] * share + np.array(
            scene.background) * 255.0 * (1.0 - share)).astype(np.uint8)
        used = {tuple(rgb) for rgb in mixed.reshape(-1, 3).tolist()}
        clear = next(rgb for rgb in ((level, 0, 255) for level in range(256))
                     if rgb not in used)
        mixed[pixels[:, :, 3] == 0] = clear
        out += _ps_image(mixed, xy, size, height, clear)
    texts(beneath=False)
    return out


def write_eps(scene: Scene, path) -> Path:
    body = ['%!PS-Adobe-3.0 EPSF-3.0',
            '%%%%BoundingBox: 0 0 %d %d' % (scene.width, scene.height),
            '%%Creator: FoamMesh', '%%EndComments', *_ps_body(scene),
            'showpage', '%%EOF']
    path = Path(path)
    path.write_text('\n'.join(body) + '\n', encoding='latin-1', errors='replace')
    return path


def write_ps(scene: Scene, path) -> Path:
    body = ['%!PS-Adobe-3.0', '%%%%BoundingBox: 0 0 %d %d'
            % (scene.width, scene.height), '%%Creator: FoamMesh',
            '%%Pages: 1', '%%EndComments', '%%Page: 1 1', *_ps_body(scene),
            'showpage', '%%EOF']
    path = Path(path)
    path.write_text('\n'.join(body) + '\n', encoding='latin-1', errors='replace')
    return path


def write_pdf(scene: Scene, path) -> Path:
    """A one-page PDF whose content stream is the same path operators."""
    height = scene.height
    ops = ['%s rg 0 0 %d %d re f' % (
        _ink(scene.background), scene.width, scene.height), '1 j']
    faint = [100]                    # the opacities used, in hundredths

    def through(alpha):              # DP-8137
        level = round(alpha * 100)
        if level != faint[0]:
            faint.append(level)
            faint[0] = level
            ops.append('/A%d gs' % level)

    outlines = _corners(scene.polygons, '%.2f %.2f m', '%.2f %.2f l', ' h',
                        height)
    fills = _inks(shape[2] for shape in scene.polygons)
    edges = _inks(shape[3] for shape in scene.polygons)

    def shape(kind, index):
        if kind == 0:
            _d, _pts, fill, edge, width = scene.polygons[index]
            alpha = _opacity(fill or edge)
            through(alpha)
            path_ops = outlines[index]
            if fill:
                ops.append('%s rg %s f' % (fills[index], path_ops))
            if edge or (fill and alpha == 1.0):
                ops.append('%s RG %.2f w %s S'
                           % ((edges if edge else fills)[index],
                              width if edge else 0.4, path_ops))
            more = _beyond(fill)
            if more:
                # PDF has no mode that adds, but these two one after the other
                # do: 1 - (1-b)(1-s), then over 1-s, is b + s/(1-s).
                ops.append('%s rg /Screen gs %s f /Dodge gs %s f '
                           '/Over gs' % (_ink([m / (1.0 + m) for m in more]),
                                         path_ops, path_ops))
                faint[0] = None
        elif kind == 1:
            _d, pts, colour, width = scene.lines[index]
            through(_opacity(colour))
            ops.append('%s RG %.2f w %.2f %.2f m %.2f %.2f l S'
                       % (_ink(colour), width, pts[0][0], height - pts[0][1],
                          pts[1][0], height - pts[1][1]))
        else:
            _d, xy, colour, size = scene.points[index]
            r = size / 2.0
            through(_opacity(colour))
            ops.append('%s rg %.2f %.2f %.2f %.2f re f'
                       % (_ink(colour), xy[0] - r, height - xy[1] - r, size,
                          size))

    fonts = [_face(scene.font, False, False)]

    def texts(beneath):
        for box, look, (_d, xy, text, colour, anchor, size, *turn) in \
                _label_order(scene, beneath):
            if box:
                corners, fill, frame, width = box
                path_ops = ' '.join(
                    '%.2f %.2f %s' % (x, height - y, step) for (x, y), step in zip(
                        corners, 'mlll')) + ' h'
                if fill:
                    through(_opacity(fill))
                    ops.append('%s rg %s f' % (_ink(fill), path_ops))
                through(1.0)
                if frame:
                    ops.append('%s RG %.2f w %s S'
                               % (_ink(frame), width, path_ops))
            wide, shade, bold, italic = look
            face = _face(scene.font, bold, italic)
            if face not in fonts:
                fonts.append(face)
            run = letter_widths.width(face, text.translate(_WRITTEN_AS)) * size
            fit = 1.0
            if wide and run:                 # as wide as on the screen
                fit, run = wide / run, wide
            back = {'middle': run / 2.0, 'end': run, 'start': 0.0}[anchor]
            for at, ink in _copies(xy, colour, shade):
                place = '%.2f %.2f Td' % (at[0] - back, height - at[1])
                if turn:
                    c, s = (np.cos(np.radians(-turn[0])),
                            np.sin(np.radians(-turn[0])))
                    place = '%.4f %.4f %.4f %.4f %.2f %.2f Tm' % (
                        c, s, -s, c, at[0] - back * c, height - at[1] - back * s)
                ops.append('BT /F%d %.1f Tf %.1f Tz %s rg %s (%s) Tj ET' % (
                    fonts.index(face) + 1, size, 100.0 * fit, _ink(ink), place,
                    _ps_escape(text)))

    model, over = _layers(scene)
    for _depth, kind, index in model:
        shape(kind, index)
    through(1.0)
    texts(beneath=True)                                      # DP-8719
    for _depth, kind, index in over:
        shape(kind, index)
    through(1.0)
    # Each bitmap is two objects after the font: its colours and its opacity.
    names, bitmaps = '', []
    for _d, xy, size, pixels, opacity in scene.images:
        number = 6 + len(bitmaps)
        names += '/Im%d %d 0 R ' % (number, number)
        ops.append('q %.2f 0 0 %.2f %.2f %.2f cm /Im%d Do Q'
                   % (*size, xy[0], height - xy[1] - size[1], number))
        alpha = np.round(pixels[:, :, 3] * opacity).astype(np.uint8)
        for space, extra, body in (
                ('DeviceRGB', '/SMask %d 0 R ' % (number + 1),
                 pixels[:, :, :3]), ('DeviceGray', '', alpha)):
            packed = zlib.compress(body.tobytes(), 9)
            bitmaps.append(
                ('<< /Type /XObject /Subtype /Image /Width %d /Height %d '
                 '/ColorSpace /%s /BitsPerComponent 8 %s/Filter /FlateDecode '
                 '/Length %d >>\nstream\n' % (
                     *pixels.shape[1::-1], space, extra, len(packed))
                 ).encode() + packed + b'\nendstream')
    texts(beneath=False)

    def named(face):
        return ('<< /Type /Font /Subtype /Type1 /BaseFont /%s '
                '/Encoding /WinAnsiEncoding >>' % face).encode()

    stream = '\n'.join(ops).encode('latin-1', 'replace')
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        ('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents 4 0 R '
         '/Group << /S /Transparency /CS /DeviceRGB >> '
         '/Resources << /Font << %s>> /ExtGState << %s>> '
         '/XObject << %s>> >> >>'
         % (scene.width, scene.height, ''.join(
             '/F%d %d 0 R ' % (at + 1, 5 + len(bitmaps) + at if at else 5)
             for at in range(len(fonts))),
            ''.join('/A%d << /ca %.2f /CA %.2f >> ' % (
                level, level / 100, level / 100) for level in sorted(
                    set(faint)))
            + '/Screen << /ca 1 /BM /Screen >> '
              '/Dodge << /ca 1 /BM /ColorDodge >> '
              '/Over << /BM /Normal >> ', names)).encode(),
        b'<< /Length %d >>\nstream\n' % len(stream) + stream
        + b'\nendstream',
        named(fonts[0]),
        *bitmaps, *map(named, fonts[1:]),
    ]
    out = bytearray(b'%PDF-1.4\n')
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b'%d 0 obj\n' % number + body + b'\nendobj\n'
    start = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    for offset in offsets:
        out += b'%010d 00000 n \n' % offset
    out += (b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n'
            % (len(objects) + 1, start))
    path = Path(path)
    path.write_bytes(bytes(out))
    return path


WRITERS = {'SVG': ('.svg', write_svg), 'PDF': ('.pdf', write_pdf),
           'EPS': ('.eps', write_eps), 'PS': ('.ps', write_ps)}
