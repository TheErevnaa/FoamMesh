#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Labels drawn at the picture's size (Plan 43 LY15, section 5).

MEASURED (VTK 9.5.2, offscreen): ``vtkWindowToImageFilter.SetScale(4)`` tiles
the window and magnifies the geometry, but a ``vtkTextActor`` is drawn once at
its screen size -- a 4x PNG carried the legend text at 1x height, in one tile.
So the legend, the numbers on the model, the selected-cell tag and the caption
are not left to the tiling.  For a magnified picture they are lifted out of
the viewport's renderer, drawn by a second offscreen window that is exactly
the picture's size (same camera, fonts and offsets multiplied by the scale),
and composited over the tiled geometry.  The text is therefore rasterised at
its final size, in the same font engine the screen uses, and needs no Qt.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path

import numpy as np

from foammesh.rendering import label_style
from foammesh.support import whole_files

logger = logging.getLogger(__name__)

# DP-8611. Every view and every picture loads this module before it draws.
label_style.text_writer()

_LABEL_CLASSES = ('vtkScalarBarActor', 'vtkTextActor', 'vtkBillboardTextActor3D',
                  'vtkCaptionActor2D', 'vtkCubeAxesActor')


def is_label_prop(prop) -> bool:
    """Whether *prop* draws text that tiling would leave at screen size."""
    if any(prop.IsA(name) for name in _LABEL_CLASSES):
        return True
    mapper = prop.GetMapper() if hasattr(prop, 'GetMapper') else None
    return bool(mapper is not None and mapper.IsA('vtkLabeledDataMapper'))


def label_props(renderer, *, visible_only: bool = True) -> list:
    """Every label prop of *renderer*."""
    found = []
    props = renderer.GetViewProps()
    props.InitTraversal()
    for index in range(props.GetNumberOfItems()):
        prop = props.GetItemAsObject(index)
        if visible_only and not prop.GetVisibility():
            continue
        if is_label_prop(prop):
            found.append(prop)
    return found


def text_properties(prop) -> list:
    """Every ``vtkTextProperty`` of one label prop."""
    found = []

    def add(item):
        if item is not None and all(item is not other for other in found):
            found.append(item)

    for name in ('GetTextProperty', 'GetLabelTextProperty',
                 'GetTitleTextProperty', 'GetAnnotationTextProperty',
                 'GetCaptionTextProperty'):
        getter = getattr(prop, name, None)
        if getter is None:
            continue
        try:
            add(getter())
        except TypeError:
            continue
    mapper = prop.GetMapper() if hasattr(prop, 'GetMapper') else None
    if mapper is not None and mapper.IsA('vtkLabeledDataMapper'):
        add(mapper.GetLabelTextProperty())
    if prop.IsA('vtkCubeAxesActor'):
        for axis in range(3):
            add(prop.GetLabelTextProperty(axis))
            add(prop.GetTitleTextProperty(axis))
    return found


#: Captures under way. While one is, a label layout that follows the camera
#: (``worst_labels.WorstLabelLayer.relayout``) keeps the places it had on the
#: screen: the tiles of a magnified capture move the camera tile by tile.
_capturing = 0


def capturing() -> bool:
    """Whether a magnified capture is drawing now (layouts must hold still)."""
    return _capturing > 0


def is_overlay_shape(prop) -> bool:
    """DP-2740. A plain 2-D polydata in display pixels: a label's box, frame,
    leader or anchor dot (``worst_labels._Shapes``).

    Tiling magnifies the 3-D scene but not these, so a 2x snapshot drew the
    worst-value boxes at screen size in the wrong tile -- blank black bars in
    the middle of the model -- with their text elsewhere. They are drawn with
    the labels, at the picture's size.
    """
    try:
        if prop.GetClassName() != 'vtkActor2D':
            return False
        mapper = prop.GetMapper()
        return bool(mapper is not None and mapper.IsA('vtkPolyDataMapper2D')
                    and mapper.GetTransformCoordinate() is None
                    and prop.GetPositionCoordinate().GetCoordinateSystem()
                    in (0, 2))
    except Exception:                                         # noqa: BLE001
        return False


def _scaled_copy(data, factor: float):
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkCommonCore import vtkPoints
    copy = vtkPolyData()
    copy.ShallowCopy(data)
    points = data.GetPoints()
    if points is not None:
        moved = vtkPoints()
        moved.SetDataTypeToDouble()
        moved.SetNumberOfPoints(points.GetNumberOfPoints())
        for index in range(points.GetNumberOfPoints()):
            x, y, z = points.GetPoint(index)
            moved.SetPoint(index, x * factor, y * factor, z)
        copy.SetPoints(moved)
    return copy


def _rules(box) -> list:
    """The looks of the lines of an axes box."""
    return [getattr(box, f'Get{axis}Axes{what}Property')() for axis in 'XYZ'
            for what in ('Lines', 'Gridlines', 'InnerGridlines')]


class _Scaled:
    """Multiply the screen-size quantities of some label props, then put them back."""

    def __init__(self, props, factor: float):
        self._saved = []
        self._shapes = []
        # DP-8138: how far an axes box holds its numbers from the axis. Left
        # as it was, they lay on the axis and over another axis's numbers.
        self._offsets = [(prop, prop.GetLabelOffset(), prop.GetTitleOffset())
                         for prop in props if prop.IsA('vtkCubeAxesActor')]
        self._rules = [(rule, rule.GetLineWidth()) for prop, *_o in
                       self._offsets for rule in _rules(prop)]    # DP-8366
        self._factor = float(factor)
        for prop in props:
            if is_overlay_shape(prop):
                mapper = prop.GetMapper()
                self._shapes.append(
                    (prop, mapper, mapper.GetInput(),
                     tuple(prop.GetPositionCoordinate().GetValue()),
                     prop.GetProperty().GetLineWidth(),
                     prop.GetProperty().GetPointSize()))
                continue
            fonts = [(item, item.GetFontSize(), item.GetFrameWidth())
                     for item in text_properties(prop)]
            anchor = None
            if prop.IsA('vtkTextActor') and \
                    prop.GetPositionCoordinate().GetCoordinateSystem() in (0, 2):
                anchor = tuple(prop.GetPositionCoordinate().GetValue())
            self._saved.append((prop, fonts, anchor))

    def __enter__(self):
        for prop, numbers, title in self._offsets:
            prop.SetLabelOffset(numbers * self._factor)
            prop.SetTitleOffset([value * self._factor for value in title])
        for rule, width in self._rules:
            rule.SetLineWidth(width * self._factor)
        for prop, fonts, anchor in self._saved:
            for item, size, frame in fonts:
                item.SetFontSize(max(1, int(round(size * self._factor))))
                item.SetFrameWidth(int(round(frame * self._factor)))
            if anchor is not None:
                prop.GetPositionCoordinate().SetValue(
                    anchor[0] * self._factor, anchor[1] * self._factor)
        for prop, mapper, data, anchor, width, point in self._shapes:
            if data is not None:
                mapper.SetInputData(_scaled_copy(data, self._factor))
            prop.GetPositionCoordinate().SetValue(
                anchor[0] * self._factor, anchor[1] * self._factor)
            prop.GetProperty().SetLineWidth(width * self._factor)
            prop.GetProperty().SetPointSize(point * self._factor)
        return self

    def __exit__(self, *_exc):
        for prop, numbers, title in self._offsets:
            prop.SetLabelOffset(numbers)
            prop.SetTitleOffset(title)
        for rule, width in self._rules:
            rule.SetLineWidth(width)
        for prop, fonts, anchor in self._saved:
            for item, size, frame in fonts:
                item.SetFontSize(size)
                item.SetFrameWidth(frame)
            if anchor is not None:
                prop.GetPositionCoordinate().SetValue(*anchor)
        for prop, mapper, data, anchor, width, point in self._shapes:
            if data is not None:
                mapper.SetInputData(data)
            prop.GetPositionCoordinate().SetValue(*anchor)
            prop.GetProperty().SetLineWidth(width)
            prop.GetProperty().SetPointSize(point)


class _Thickened:
    """DP-8366. Lines, points and handles as wide in a magnified picture.

    The tiles magnify the scene but draw a line, a point and the handle of a
    widget at so many dots of the picture, so with two dots for one of the
    screen they came out at half their size. They are put back afterwards.
    """

    def __init__(self, window, factor: float):
        looks, self._handles = {}, []
        renderers = window.GetRenderers()
        for index in range(renderers.GetNumberOfItems()):
            for prop in _parts(renderers.GetItemAsObject(index).GetViewProps(),
                               self._handles):
                look = prop.GetProperty()
                looks[look.GetAddressAsString('')] = look
        self._looks = [(look, look.GetLineWidth(), look.GetPointSize())
                       for look in looks.values()]
        self._sizes = [prop.GetHandleSize() for prop in self._handles]
        self._factor = float(factor)

    def __enter__(self):
        for look, width, point in self._looks:
            look.SetLineWidth(width * self._factor)
            look.SetPointSize(point * self._factor)
        for prop, size in zip(self._handles, self._sizes):
            # Twice: by the narrower camera and by the dots of the picture.
            prop.SetHandleSize(size * self._factor ** 2)
        return self

    def __exit__(self, *_exc):
        for look, width, point in self._looks:
            look.SetLineWidth(width)
            look.SetPointSize(point)
        for prop, size in zip(self._handles, self._sizes):
            prop.SetHandleSize(size)


def _parts(props, handles: list):
    """The visible 3-D actors of *props*, those inside others too; a widget's
    representation goes into *handles*."""
    from vtkmodules.vtkRenderingCore import vtkPropCollection

    for index in range(props.GetNumberOfItems()):
        prop = props.GetItemAsObject(index)
        if not prop.GetVisibility():
            continue
        if prop.IsA('vtkActor'):
            yield prop
            continue
        if prop.IsA('vtkWidgetRepresentation'):
            handles.append(prop)
        inside = vtkPropCollection()
        if prop.IsA('vtkAssembly') or prop.IsA('vtkPropAssembly'):
            inside = prop.GetParts()
        else:
            prop.GetActors(inside)
        yield from _parts(inside, handles)


def _in_one(window, scale: int) -> np.ndarray:
    """DP-8662. The window at *scale* x, drawn at that size and not in tiles.

    Cavity shading looks at what is round a point, and at the border of a tile
    half of that is missing: dark bands ran through the picture. Drawn off
    the screen, so the window keeps its size.
    """
    from vtkmodules.vtkRenderingOpenGL2 import vtkTextureObject

    size, off = tuple(window.GetSize()), window.GetUseOffScreenBuffers()
    if max(size) * scale > vtkTextureObject.GetMaximumTextureSize(window):
        return _read(window, scale)     # more than the graphics card draws
    dpi = window.GetDPI()
    try:
        window.SetUseOffScreenBuffers(True)
        window.SetSize(*(one * scale for one in size))
        window.SetDPI(dpi * scale)
        return _read(window)
    finally:
        window.SetDPI(dpi)
        window.SetSize(*size)
        window.SetUseOffScreenBuffers(off)


def _read(window, scale: int = 1, *, rgba: bool = False) -> np.ndarray:
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter

    grab = vtkWindowToImageFilter()
    grab.SetInput(window)
    grab.SetScale(int(scale))
    grab.ReadFrontBufferOff()
    if rgba:
        grab.SetInputBufferTypeToRGBA()
    grab.Update()
    data = grab.GetOutput()
    width, height, _depth = data.GetDimensions()
    array = vtk_to_numpy(data.GetPointData().GetScalars())
    channels = 4 if rgba else 3
    return array.reshape(height, width, -1)[::-1, :, :channels].copy()


def _label_layer(renderer, props, width: int, height: int, scale: int):
    """``(rgb, alpha, box)`` of *props* drawn at ``scale`` x, over nothing.

    DP-2741. One render over a transparent ground, read as RGBA: the alpha
    (uint8) is the labels' coverage and the colour, drawn over black, is
    already premultiplied by it, so laying it over a picture is
    ``under * (1 - alpha) + rgb``. It used to be two renders and two reads
    (over black, over white) and float arithmetic on every pixel of the
    picture -- 0.6 s of a 1.3 s hold for a 2x snapshot of a 1920 x 872 view.
    The pixels returned are *box* only, ``(y0, y1, x0, x1)``, the rows and
    columns the labels cover; ``None`` when they cover nothing.
    """
    import vtkmodules.vtkRenderingOpenGL2      # noqa: F401
    from vtkmodules.vtkRenderingCore import vtkRenderer, vtkRenderWindow

    window = vtkRenderWindow()
    window.SetOffScreenRendering(1)
    window.SetMultiSamples(0)
    window.SetAlphaBitPlanes(1)
    window.SetSize(width * scale, height * scale)
    layer = vtkRenderer()
    layer.SetActiveCamera(renderer.GetActiveCamera())
    layer.SetBackground(0.0, 0.0, 0.0)
    layer.SetBackgroundAlpha(0.0)
    window.AddRenderer(layer)
    moved = []
    try:
        with _Scaled(props, scale):
            for prop in props:
                renderer.RemoveViewProp(prop)
                layer.AddViewProp(prop)
                moved.append(prop)
            window.Render()
            image = _read(window, rgba=True)
    finally:
        for prop in moved:
            layer.RemoveViewProp(prop)
            renderer.AddViewProp(prop)
        window.RemoveRenderer(layer)
        window.Finalize()
    alpha = image[:, :, 3]
    rows = np.flatnonzero(alpha.any(axis=1))
    if rows.size == 0:
        return None, None, None
    cols = np.flatnonzero(alpha.any(axis=0))
    box = (int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1)
    y0, y1, x0, x1 = box
    return (image[y0:y1, x0:x1, :3], image[y0:y1, x0:x1, 3],
            (box, image.shape[:2]))


def _overlay_props(renderer, hidden) -> list:
    """Visible labels and label shapes, in the renderer's drawing order."""
    from foammesh.rendering.label_sight import behind_camera

    found, hidden = [], [*hidden, *behind_camera(renderer)]
    props = renderer.GetViewProps()
    for index in range(props.GetNumberOfItems()):
        prop = props.GetItemAsObject(index)
        if not prop.GetVisibility() or any(prop is other for other in hidden):
            continue
        if is_label_prop(prop) or is_overlay_shape(prop):
            found.append(prop)
    return found


def capture(window, renderer, scale: int = 1, *, hide=()) -> np.ndarray:
    """The window as an ``(h, w, 3)`` uint8 array at ``scale`` x, labels sharp.

    *hide* are props left out of the picture altogether (an Include box that
    is off).  Everything is put back, visible and in place, before returning.
    """
    global _capturing
    scale = int(scale)
    hidden = [prop for prop in hide if prop.GetVisibility()]
    for prop in hidden:
        prop.SetVisibility(False)
    try:
        if scale > 1:
            # DP-2740: lay the labels out once for the camera on the screen;
            # from here until the capture ends they hold still (the tiles
            # move the camera).
            window.Render()
        if scale <= 1:
            window.Render()
            return _read(window, scale)
        labels = _overlay_props(renderer, hidden)
        # The labels leave the renderer for the length of the capture; the
        # tiled geometry is drawn without them and they are laid over it.
        _capturing += 1
        for prop in labels:
            prop.SetVisibility(False)
        try:
            # The tiling draws every tile itself: no render first.
            with _Thickened(window, scale):
                base = (_in_one if renderer.GetUseSSAO()
                        else _read)(window, scale)
        finally:
            for prop in labels:
                prop.SetVisibility(True)
            _capturing -= 1
        if not labels:
            return base
        width, height = (int(v) for v in window.GetSize())
        rgb, coverage, where = _label_layer(renderer, labels, width, height,
                                            scale)
        if rgb is None:
            return base
        (y0, y1, x0, x1), shape = where
        if tuple(shape) != tuple(base.shape[:2]):
            logger.warning('label layer %s does not match the picture %s',
                           shape, base.shape[:2])
            return base
        # Premultiplied "over", in integers.
        keep = (255 - coverage.astype(np.uint16))[:, :, None]
        under = base[y0:y1, x0:x1].astype(np.uint16)
        blend = (under * keep + 127) // 255 + rgb
        base[y0:y1, x0:x1] = np.minimum(blend, 255).astype(np.uint8)
        return base
    finally:
        for prop in hidden:
            prop.SetVisibility(True)
        try:
            window.Render()
        except Exception:                                     # noqa: BLE001
            logger.debug('re-render after a capture failed', exc_info=True)


#: The writes held back by :func:`deferred_writes`, or None.
_deferred: list | None = None
#: The threads that still write a picture, the oldest first: a dict, for its
#: order, of each with the files it writes.
_writers: dict = {}


async def all_written() -> None:
    """DP-8740. Wait until no picture is being written any more.

    A large drawing takes seconds. The case it is written in is neither
    closed nor copied before it is there.
    """
    while _writers:
        for thread in list(_writers):
            await asyncio.to_thread(thread.join)


def write_later(path, write) -> bool:
    """Queue ``write(path)`` and return True inside :class:`deferred_writes`;
    else False, and the caller writes. *write* gets no VTK and no Qt widget."""
    if _deferred is None:
        return False
    path = Path(path)
    part = whole_files.part_of(path) or whole_files.Part(path)
    inside = part.folder / path.name
    inside.write_bytes(b'')                         # the name is taken
    part.written_later()
    _deferred.append((write, inside, part))
    return True


class deferred_writes:
    """Hold back the writes of PNG files and, DP-8740, of drawings made
    inside the block (DP-2741).

    Encoding a 2x snapshot (3840 x 1744) took 0.22 s of the 0.71 s the GUI
    stood still on Save.  Inside the block :func:`write_array` copies the
    pixels and queues the write; :meth:`start` then encodes and writes them
    on a worker thread -- numpy and zlib, no VTK and no Qt.  A drawing of
    200,000 faces took 10 s and more to put in order and to write; it is read
    here and the rest is queued in the same way.  The Save button
    and the API's snapshot use it; the API answers once the file is down
    (``presentation_bridge``'s ``settle``, awaited by the facade).

    DP-8124.  Each file is written in a ``whole_files.Part``, that of the
    ``whole`` block it is in or one of its own, and the worker puts it in
    place: until then no file has the name.  An empty file in the part keeps
    the name from the next snapshot (``snapshot.numbered_name``).  What was
    not written, and why, is in ``failed`` of the thread.
    """

    def __init__(self):
        self.jobs: list = []
        self._outer = None

    def __enter__(self):
        global _deferred
        self._outer, _deferred = _deferred, self.jobs
        return self

    def __exit__(self, *exc):
        global _deferred
        _deferred = self._outer
        if exc and exc[0] is not None:
            self.drop()
        return False

    def drop(self) -> None:
        """Write none of the queued files."""
        jobs, self.jobs = self.jobs, []
        for _write, _path, part in jobs:
            part.discard()

    def start(self):
        """Write the queued files on a worker thread; returns the thread, or
        None when nothing was queued."""
        if not self.jobs:
            return None
        jobs, self.jobs = list(self.jobs), []
        failed: list = []
        files = {part.target.parent / path.name for _w, path, part in jobs}
        # Two pictures of one name: the one asked for last is there at the end.
        before = [thread for thread, its in list(_writers.items())
                  if its & files]
        thread = threading.Thread(
            target=_write_jobs, args=(jobs, failed, before),
            name='picture-writer', daemon=False)
        thread.failed = failed
        _writers[thread] = files
        thread.start()
        return thread


def _write_jobs(jobs, failed: list, before=()) -> None:
    try:
        for thread in before:
            thread.join()
        for write, path, part in jobs:
            target = part.target.parent / path.name
            try:
                write(path)
                part.finish()
            except Exception as error:                        # noqa: BLE001
                logger.exception('writing %s failed', target)
                failed.append((target, error))
                part.discard()
    finally:
        _writers.pop(threading.current_thread(), None)


def encode_png(rgb: np.ndarray, level: int = 6) -> bytes:
    """An ``(h, w, 3)`` uint8 array as PNG bytes (Sub filter, zlib).

    Plain numpy and zlib, so it can run off the GUI thread (zlib lets go of
    the GIL while it compresses).  Read back by VTK's PNG reader it is the
    same array.
    """
    import struct
    import zlib

    rgb = np.ascontiguousarray(rgb[..., :3], dtype=np.uint8)
    height, width = rgb.shape[:2]
    rows = rgb.reshape(height, width * 3)
    raw = np.empty((height, width * 3 + 1), np.uint8)
    raw[:, 0] = 1                                   # filter type 1: Sub
    raw[:, 1:4] = rows[:, :3]
    np.subtract(rows[:, 3:], rows[:, :-3], out=raw[:, 4:], dtype=np.uint8,
                casting='unsafe')

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (struct.pack('>I', len(body)) + kind + body
                + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff))

    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    signature = bytes((137, 80, 78, 71, 13, 10, 26, 10))
    return (signature + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(raw.tobytes(), level))
            + chunk(b'IEND', b''))


def write_array(rgb: np.ndarray, path, fmt: str) -> None:
    """Write an ``(h, w, 3)`` array as PNG or JPEG (a PNG is queued instead
    inside :class:`deferred_writes`)."""
    if _deferred is not None and fmt.upper() == 'PNG':
        kept = np.array(rgb[..., :3], dtype=np.uint8)
        write_later(path, lambda inside: inside.write_bytes(encode_png(kept)))
        return
    from vtkmodules.vtkCommonMisc import vtkErrorCode
    from vtkmodules.util.numpy_support import numpy_to_vtk
    from vtkmodules.vtkCommonDataModel import vtkImageData
    from vtkmodules.vtkIOImage import vtkJPEGWriter, vtkPNGWriter

    height, width = rgb.shape[:2]
    image = vtkImageData()
    image.SetDimensions(width, height, 1)
    flat = np.ascontiguousarray(rgb[::-1])
    scalars = numpy_to_vtk(flat.reshape(-1, 3), deep=True)
    scalars.SetName('RGB')
    image.GetPointData().SetScalars(scalars)
    writer = vtkPNGWriter() if fmt.upper() == 'PNG' else vtkJPEGWriter()
    writer.SetFileName(str(path))
    writer.SetInputData(image)
    writer.Write()
    code = writer.GetErrorCode()                    # it only logs a full disk
    if code:
        raise OSError(f'{path} could not be written: '
                      f'{vtkErrorCode.GetStringFromErrorCode(code)}')
