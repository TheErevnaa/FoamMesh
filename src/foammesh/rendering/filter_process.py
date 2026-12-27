#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Heavy viewport filters in a process of their own (DP-6690).

VTK 9.6.2 from PyPI (cp314) releases the Python GIL nowhere: none of its
wrapped modules imports ``PyEval_SaveThread``, where the 9.5.2 wheel released
it around ``vtkAlgorithm::Update``. A filter run on a worker thread therefore
held the GUI thread for as long as it ran (MEASURED: a 110 ms filter, a
116 ms gap in the event loop). A volume's clip, slice and quality band and the
interaction copies (``interaction_lod``) are worked out here instead, in a
child process with its own interpreter, so the window's loop keeps ticking.

What crosses, and how:

* A request is a JSON header plus numpy arrays written raw to a loopback
  socket the child connects back on; the answer comes back the same way. Every byte is
  moved by ``send``/``recv_into``, which release the GIL, from a worker
  thread of the window -- the window's own thread does none of it.
* A dataset is sent as its points, cells and numeric point/cell arrays, which
  the child puts back together with the same VTK types, so a filter there sees
  what it would have seen here and makes the same output (tested).
* The volume is sent once per revision (address and modification time); the
  child keeps the last :data:`VOLUMES_KEPT`.
* The child builds the cut with the window's own stage code
  (``ActorInfo._clipStage``/``_sliceStage``, ``MeshActor._clipFilter``,
  ``_cellStage``) and the interaction copy with ``interaction_lod.reduce``.
* A cancel sets a flag in a small shared mapping; the child's filters read it
  at their progress events and abort.
* DP-6692. A large boundary patch's clip and slice go the same way
  (``BoundaryActor``), built with the patch's own stage code and kept in a
  pool of its own (:data:`PATCHES_KEPT`).

When the child cannot be used (it failed to start, died, or the data has an
array that cannot be sent) the callers fall back to their thread, as before:
:func:`cut_volume` and :func:`reduce_copy` answer ``None``.
"""
from __future__ import annotations

import atexit
import itertools
import logging
import mmap
import os
import hmac
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import numpy as np

logger = logging.getLogger(__name__)

#: A volume with fewer cells is cut on the VTK thread as before: its filters
#: run well inside the event loop's 50 ms budget (Plan 39 section 7), and the
#: child's round trip would only add latency.
PROCESS_MIN_CELLS = 150_000
#: Volumes the child keeps (the one shown and the one before a reload).
VOLUMES_KEPT = 2
#: DP-6692. A boundary patch with at least this many faces is cut in the
#: child. MEASURED (plans/evidence/dp6692): on the window's thread a clip of
#: 90,000 faces held the loop 20 ms (median), of 1,000,000 faces 280 ms
#: median and 965 ms at worst; below this a patch is cut on the VTK thread.
PATCH_MIN_CELLS = 100_000
#: Patches the child keeps: one plane moves every large patch's cut, and a
#: patch is a surface, far smaller than the volume.
PATCHES_KEPT = 64
#: The child holds a copy of the volume: only while it fits this share of the
#: memory that is free, else the cut stays on the VTK thread.
MEMORY_SHARE = 0.25
#: After a failed start the child is not tried again for this long.
RETRY_SECONDS = 30.0
#: How long the child has to start and connect.
START_SECONDS = 60.0

_HEADER = struct.Struct('<Q')
_ENV_DISABLE = 'FOAMMESH_FILTER_PROCESS'


class Unsupported(Exception):
    """The data or the cut cannot be sent to the child."""


class Aborted(Exception):
    """The child stopped the request at a cancel."""


# --------------------------------------------------------------- the wire --

def _write_all(stream, view) -> None:
    view = memoryview(view).cast('B')
    while view:
        written = stream.write(view)
        if written is None:                                 # pragma: no cover
            continue
        view = view[written:]


def _read_exact(stream, size: int) -> memoryview:
    buffer = bytearray(size)
    _read_into(stream, memoryview(buffer))
    return memoryview(buffer)


def _recv_exact(sock, size: int) -> bytes:
    found = b''
    while len(found) < size:
        got = sock.recv(size - len(found))
        if not got:
            break
        found += got
    return found


def _read_into(stream, view) -> None:
    view = memoryview(view).cast('B')
    while view:
        got = stream.readinto(view)
        if not got:
            raise EOFError('the filter process closed its pipe')
        view = view[got:]


def _plain(value):
    """A numpy scalar or array in a header, as JSON can hold it."""
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f'a header cannot carry {type(value).__name__}')


def _tuples(value):
    """JSON's lists back as tuples, so a key stays a key on both sides."""
    if isinstance(value, list):
        return tuple(_tuples(item) for item in value)
    if isinstance(value, dict):
        return {key: _tuples(item) for key, item in value.items()}
    return value


def send(stream, header: dict, arrays=()) -> None:
    arrays = [np.ascontiguousarray(a) for a in arrays]
    meta = dict(header)
    meta['_arrays'] = [(a.dtype.str, a.shape) for a in arrays]
    # JSON, never pickle: what arrives on a socket is read as data only.
    blob = json.dumps(meta, default=_plain).encode('utf-8')
    _write_all(stream, _HEADER.pack(len(blob)))
    _write_all(stream, blob)
    for array in arrays:
        if array.nbytes:
            _write_all(stream, array)
    stream.flush()


def receive(stream):
    (size,) = _HEADER.unpack(_read_exact(stream, _HEADER.size))
    meta = _tuples(json.loads(
        bytes(_read_exact(stream, size)).decode('utf-8')))
    arrays = []
    for dtype, shape in meta.pop('_arrays'):
        array = np.empty(shape, dtype=np.dtype(dtype))
        if array.nbytes:
            _read_into(stream, array.reshape(-1).view(np.uint8))
        arrays.append(array)
    return meta, arrays


# ---------------------------------------------------------- the datasets --

def _array_record(array, arrays) -> dict:
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if array is None:
        return None
    if not array.IsA('vtkDataArray'):
        raise Unsupported(f'array {array.GetName()!r} is not numeric')
    arrays.append(vtk_to_numpy(array))
    return {'name': array.GetName(), 'type': array.GetDataType(),
            'components': array.GetNumberOfComponents(),
            'tuples': array.GetNumberOfTuples(), 'index': len(arrays) - 1}


def _vtk_array(record, arrays):
    from vtkmodules.util.numpy_support import numpy_to_vtk

    values = arrays[record['index']]
    if record['components'] > 1:
        values = values.reshape(record['tuples'], record['components'])
    array = numpy_to_vtk(values, deep=False, array_type=record['type'])
    if record['name'] is not None:
        array.SetName(record['name'])
    return array


def _attributes_record(attributes, arrays) -> dict:
    entries = []
    for i in range(attributes.GetNumberOfArrays()):
        abstract = attributes.GetAbstractArray(i)
        entries.append(_array_record(abstract, arrays))
    active = {}
    for kind in ('Scalars', 'Vectors', 'Normals', 'TCoords', 'GlobalIds',
                 'PedigreeIds'):
        current = getattr(attributes, 'Get' + kind)()
        if current is not None and current.GetName():
            active[kind] = current.GetName()
    return {'arrays': entries, 'active': active}


def _restore_attributes(attributes, record, arrays) -> None:
    for entry in record['arrays']:
        attributes.AddArray(_vtk_array(entry, arrays))
    for kind, name in record['active'].items():
        getattr(attributes, 'SetActive' + kind)(name)


def _cells_record(cells, arrays):
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if cells is None or cells.GetNumberOfCells() == 0:
        return None
    offsets = cells.GetOffsetsArray()
    connectivity = cells.GetConnectivityArray()
    arrays.append(vtk_to_numpy(offsets))
    arrays.append(vtk_to_numpy(connectivity))
    return {'type': offsets.GetDataType(), 'index': len(arrays) - 2}


def _vtk_cells(record, arrays):
    from vtkmodules.util.numpy_support import numpy_to_vtk
    from vtkmodules.vtkCommonDataModel import vtkCellArray

    cells = vtkCellArray()
    if record is None:
        return cells
    offsets = numpy_to_vtk(arrays[record['index']], deep=False,
                           array_type=record['type'])
    connectivity = numpy_to_vtk(arrays[record['index'] + 1], deep=False,
                                array_type=record['type'])
    if not cells.SetData(offsets, connectivity):
        raise Unsupported('cell arrays not accepted')
    return cells


def pack(data):
    """``(record, arrays)`` describing the dataset *data*."""
    arrays = []
    kind = data.GetClassName()
    record = {'class': kind}
    points = data.GetPoints()
    if points is not None:
        record['points'] = _array_record(points.GetData(), arrays)
    if kind == 'vtkUnstructuredGrid':
        record['cells'] = _cells_record(data.GetCells(), arrays)
        types = data.GetCellTypesArray()
        record['types'] = (_array_record(types, arrays)
                           if types is not None else None)
        faces = data.GetPolyhedronFaces()
        locations = data.GetPolyhedronFaceLocations()
        if (faces is not None and locations is not None
                and faces.GetNumberOfCells()):
            record['faces'] = _cells_record(faces, arrays)
            record['locations'] = _cells_record(locations, arrays)
    elif kind == 'vtkPolyData':
        for part in ('Verts', 'Lines', 'Polys', 'Strips'):
            record[part] = _cells_record(getattr(data, 'Get' + part)(), arrays)
    else:
        raise Unsupported(f'{kind} is not sent to the filter process')
    record['point_data'] = _attributes_record(data.GetPointData(), arrays)
    record['cell_data'] = _attributes_record(data.GetCellData(), arrays)
    return record, arrays


def unpack(record, arrays):
    """The dataset :func:`pack` described, over *arrays* (no copy)."""
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkPolyData, vtkUnstructuredGrid

    kind = record['class']
    data = vtkUnstructuredGrid() if kind == 'vtkUnstructuredGrid' \
        else vtkPolyData()
    if record.get('points') is not None:
        points = vtkPoints()
        points.SetData(_vtk_array(record['points'], arrays))
        data.SetPoints(points)
    if kind == 'vtkUnstructuredGrid':
        if record.get('cells') is not None:
            cells = _vtk_cells(record['cells'], arrays)
            types = _vtk_array(record['types'], arrays)
            if record.get('faces') is not None:
                data.SetPolyhedralCells(
                    types, cells, _vtk_cells(record['locations'], arrays),
                    _vtk_cells(record['faces'], arrays))
            else:
                data.SetCells(types, cells)
    else:
        for part in ('Verts', 'Lines', 'Polys', 'Strips'):
            if record.get(part) is not None:
                getattr(data, 'Set' + part)(_vtk_cells(record[part], arrays))
    _restore_attributes(data.GetPointData(), record['point_data'], arrays)
    _restore_attributes(data.GetCellData(), record['cell_data'], arrays)
    return data


def _nbytes(arrays) -> int:
    return int(sum(a.nbytes for a in arrays))


# ------------------------------------------------------------- the cut spec --

def _planes_record(planes):
    from vtkmodules.vtkCommonDataModel import vtkPlane

    if planes is None:
        return None
    single = isinstance(planes, vtkPlane)
    listed = [planes] if single else list(planes)
    found = []
    for plane in listed:
        if plane is None or plane.GetClassName() != 'vtkPlane':
            raise Unsupported('only plain planes are sent')
        found.append((tuple(plane.GetOrigin()), tuple(plane.GetNormal())))
    return {'single': single, 'planes': found}


def _planes(record):
    from vtkmodules.vtkCommonDataModel import vtkPlane

    if record is None:
        return None
    made = []
    for origin, normal in record['planes']:
        plane = vtkPlane()
        plane.SetOrigin(*origin)
        plane.SetNormal(*normal)
        made.append(plane)
    return made[0] if record['single'] else made


def cut_request(actor, cut_spec, cell_spec) -> dict:
    """The header that describes *actor*'s cut and band to the child."""
    from foammesh.rendering import combine_clip

    chosen = combine_clip.options()
    request = {
        # DP-6692. Whose filters build the stages: a patch's or a volume's.
        'actor': getattr(actor, 'FILTER_KIND', 'mesh'),
        'cut_mode': actor._cutMode.name,
        'cut_enabled': bool(actor._properties.cutEnabled),
        'combine': chosen.combine.value, 'rule': chosen.rule.value,
        'cell': None, 'cut': None,
    }
    if cell_spec is not None:
        low, high, index = cell_spec
        request['cell'] = (float(low), float(high), index.value)
    if cut_spec is not None:
        kind, planes = cut_spec
        request['cut'] = (kind, _planes_record(planes))
    return request


# --------------------------------------------------------------- the child --

class _Builder:
    """What ``ActorInfo._clipStage``/``_sliceStage`` read off a volume."""

    def __init__(self, request, data):
        from types import SimpleNamespace

        from foammesh.rendering.actor_info import (
            ActorInfo, BoundaryActor, CutMode, MeshActor)

        # DP-6692. A patch is cut by the patch's own filters.
        owner = (BoundaryActor if request.get('actor') == 'boundary'
                 else MeshActor)
        self._cutMode = CutMode[request['cut_mode']]
        self._properties = SimpleNamespace(cutEnabled=request['cut_enabled'])
        self._surfaceFilter = None
        # DP-9440: what the cut stages size their point locator by.
        self._dataSet = data
        self._clipStageOf = ActorInfo._clipStage
        self._sliceStageOf = ActorInfo._sliceStage
        self._clipFilterOf = owner._clipFilter
        self._cutCellsFilterOf = owner._cutCellsFilter

    def _clipStage(self, planes, inputFilter):
        return self._clipStageOf(self, planes, inputFilter)

    def _sliceStage(self, planes, inputFilter):
        return self._sliceStageOf(self, planes, inputFilter)

    def _clipFilter(self, cutter):
        return self._clipFilterOf(self, cutter)

    def _cutCellsFilter(self, planes):
        return self._cutCellsFilterOf(self, planes)


class _Server:
    def __init__(self, abort_name):
        self.volumes = {}
        #: DP-6692. Boundary patches, kept apart from the volumes.
        self.patches = {}
        self.request = 0
        self.flag = _open_flag(abort_name)

    def aborted(self) -> bool:
        return self.flag is not None and _read_flag(self.flag) == self.request

    def watch(self, filters):
        def progress(caller, _event):
            if self.aborted():
                caller.SetAbortExecute(1)

        for f in filters:
            try:
                f.AddObserver('ProgressEvent', progress)
            except Exception:                               # noqa: BLE001
                pass

    def handle(self, header, arrays):
        op = header['op']
        self.request = header.get('request', 0)
        if op == 'ping':
            return {'ok': True}, []
        if op == 'cut':
            return self.cut(header, arrays)
        if op == 'reduce':
            return self.reduce(header, arrays)
        if op == 'drop':
            self.volumes.clear()
            self.patches.clear()
            return {'ok': True}, []
        raise ValueError(f'unknown op {op!r}')

    def _volume(self, header, arrays):
        key = header['key']
        patch = header['spec'].get('actor') == 'boundary'
        pool, kept = ((self.patches, PATCHES_KEPT) if patch
                      else (self.volumes, VOLUMES_KEPT))
        if header.get('volume') is not None:
            data = unpack(header['volume'], arrays)
            if not patch:
                from vtkmodules.util.numpy_support import numpy_to_vtk

                ids = numpy_to_vtk(np.arange(data.GetNumberOfCells(),
                                             dtype=np.int32), deep=True)
                ids.SetName('vtkOriginalCellIds')
                data.GetCellData().AddArray(ids)
            pool.pop(key, None)
            pool[key] = data
            while len(pool) > kept:
                pool.pop(next(iter(pool)))
        return pool.get(key)

    def cut(self, header, arrays):
        from vtkmodules.vtkCommonExecutionModel import vtkTrivialProducer
        from vtkmodules.vtkFiltersCore import vtkPassThrough
        from vtkmodules.vtkFiltersGeometry import vtkGeometryFilter

        from foammesh.rendering import combine_clip
        from foammesh.rendering.actor_info import ActorInfo, cellStage

        data = self._volume(header, arrays)
        if data is None:
            return {'need_volume': True}, []
        request = header['spec']
        combine_clip.set_options(request['combine'], request['rule'])
        try:
            builder = _Builder(request, data)
            source = vtkTrivialProducer()
            source.SetOutput(data)
            if request.get('actor') == 'boundary':
                return self._cut_patch(builder, source, request)
            cell = cellStage(request['cell'])
            cell.SetInputConnection(source.GetOutputPort())
            base = vtkPassThrough()
            base.SetInputConnection(cell.GetOutputPort())
            stages, last = [base], base
            if request['cut'] is not None:
                kind, planes = request['cut']
                build = (builder._clipStage if kind == 'clip'
                         else builder._sliceStage)
                built, last = build(_planes(planes), base)
                stages.extend(built)
            surface = vtkGeometryFilter()
            surface.SetInputConnection(last.GetOutputPort())
            if request['cut'] is not None:
                outline = ActorInfo._outlineOfCut(surface)
            else:
                outline = ActorInfo._newSilhouetteFilter()
                outline.SetInputConnection(surface.GetOutputPort())
            self.watch([cell, *stages, surface, outline])
            surface.Update()
            outline.Update()
            if self.aborted():
                return {'aborted': True}, []
            count = int(last.GetOutputDataObject(0).GetNumberOfCells())
            from foammesh.core.mesh.bent_faces import turn

            turn(surface.GetOutput())                           # DP-8665
            surface_record, out = pack(surface.GetOutput())
            outline_record, edges = pack(outline.GetOutput())
            for record in (outline_record,):
                _shift(record, len(out))
            return ({'surface': surface_record, 'outline': outline_record,
                     'count': count}, out + edges)
        finally:
            combine_clip.set_options()

    def _cut_patch(self, builder, source, request):
        """DP-6692. ``BoundaryActor._runBoundaryCuts``'s pipeline: the
        patch through its cut stages, and the outline over the last one."""
        from vtkmodules.vtkFiltersCore import vtkPassThrough

        from foammesh.rendering.actor_info import ActorInfo

        base = vtkPassThrough()
        base.SetInputConnection(source.GetOutputPort())
        kind, planes = request['cut']
        build = builder._clipStage if kind == 'clip' else builder._sliceStage
        built, last = build(_planes(planes), base)
        outline = ActorInfo._newSilhouetteFilter()
        outline.SetInputConnection(last.GetOutputPort())
        self.watch([base, *built, outline])
        last.Update()
        outline.Update()
        if self.aborted():
            return {'aborted': True}, []
        shown = last.GetOutputDataObject(0)
        count = int(shown.GetNumberOfCells())
        from foammesh.core.mesh.bent_faces import turn

        turn(shown)                                             # DP-8665
        surface_record, out = pack(shown)
        outline_record, edges = pack(outline.GetOutput())
        _shift(outline_record, len(out))
        return ({'surface': surface_record, 'outline': outline_record,
                 'count': count}, out + edges)

    def reduce(self, header, arrays):
        from foammesh.rendering import interaction_lod

        view = unpack(header['data'], arrays)
        reduced = interaction_lod.reduce(view, header['target'])
        record, out = pack(reduced)
        return {'data': record}, out


def _shift(record, by: int) -> None:
    """Renumber a packed record's array indices by *by* (two in one answer)."""
    if isinstance(record, dict):
        for key, value in record.items():
            if key == 'index' and isinstance(value, int):
                record[key] = value + by
            else:
                _shift(value, by)
    elif isinstance(record, (list, tuple)):
        for value in record:
            _shift(value, by)


def serve(argv=()) -> int:
    """The child's loop: answer the window on its socket until it closes.

    ``argv`` is ``[port, token, abort flag name]``. Not stdin/stdout: the
    packaged build's runtime hook sends fds 1 and 2 of every process to the
    native log (``native_capture``) before this runs.
    """
    port, token, abort_name = int(argv[0]), argv[1], argv[2]
    sock = socket.create_connection(('127.0.0.1', port), timeout=30.0)
    sock.settimeout(None)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.sendall(token.encode('ascii'))
    reader = writer = sock.makefile('rwb', buffering=0)
    server = _Server(abort_name)
    send(writer, {'ready': True})
    while True:
        try:
            header, arrays = receive(reader)
        except EOFError:
            return 0
        try:
            answer, out = server.handle(header, arrays)
        except Exception as error:                          # noqa: BLE001
            import traceback

            from foammesh.support.error_words import error_words
            traceback.print_exc()
            answer, out = {'error': error_words(error)}, []
        del arrays
        send(writer, answer, out)


# --------------------------------------------------------- the abort flag --

def _new_flag():
    if sys.platform == 'win32':
        name = f'foammesh-filter-abort-{os.getpid()}-{uuid.uuid4().hex}'
        return name, mmap.mmap(-1, 8, tagname=name)
    handle = tempfile.NamedTemporaryFile(prefix='foammesh-filter-abort-',
                                         delete=False)
    handle.write(b'\0' * 8)
    handle.flush()
    flag = mmap.mmap(handle.fileno(), 8)
    flag._foammesh_file = handle                            # keep it open
    return handle.name, flag


def _open_flag(name):
    if not name:
        return None
    try:
        if sys.platform == 'win32':
            return mmap.mmap(-1, 8, tagname=name)
        with open(name, 'r+b') as handle:
            return mmap.mmap(handle.fileno(), 8)
    except Exception:                                       # noqa: BLE001
        return None


def _read_flag(flag) -> int:
    return struct.unpack_from('<q', flag, 0)[0]


def _write_flag(flag, value: int) -> None:
    struct.pack_into('<q', flag, 0, value)


# ---------------------------------------------------------- the window side --

def _command() -> list[str]:
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--filter-process']
    return [sys.executable, '-m', 'foammesh.rendering.filter_process']


def _environment() -> dict:
    from foammesh.core.jobs.local_worker import worker_environment

    env = worker_environment()
    # Qt is imported by the stage code but no window is ever made.
    env['QT_QPA_PLATFORM'] = 'offscreen'
    return env


class _Client:
    """One child process, one request at a time (any thread may ask)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self._sock = self._stream = None
        self._failedAt = None
        self._held = []                 # volume keys the child keeps
        self._heldPatches = []          # DP-6692: patch keys it keeps
        self._requests = itertools.count(1)
        self._flagName, self._flag = None, None
        self._current = 0

    # -- life --------------------------------------------------------------- #

    def available(self) -> bool:
        if os.environ.get(_ENV_DISABLE, '1') == '0':
            return False
        failed = self._failedAt
        return failed is None or time.monotonic() - failed > RETRY_SECONDS

    def _start(self):
        if self._process is not None and self._process.poll() is None:
            return self._process
        self._process = None
        self._held = []
        self._heldPatches = []
        if self._flag is None:
            self._flagName, self._flag = _new_flag()
        kwargs = {}
        if sys.platform == 'win32':
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        token = uuid.uuid4().hex
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        process = None
        try:
            listener.bind(('127.0.0.1', 0))
            listener.listen(4)
            listener.settimeout(START_SECONDS)
            port = listener.getsockname()[1]
            process = subprocess.Popen(
                [*_command(), str(port), token, self._flagName],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=_environment(), **kwargs)
            deadline = time.monotonic() + START_SECONDS
            while True:
                listener.settimeout(max(0.1, deadline - time.monotonic()))
                sock, _ = listener.accept()
                sock.settimeout(START_SECONDS)
                try:
                    said = _recv_exact(sock, len(token))
                except Exception:                           # noqa: BLE001
                    said = b''
                if hmac.compare_digest(said, token.encode('ascii')):
                    break
                sock.close()                    # not our child: keep waiting
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            stream = sock.makefile('rwb', buffering=0)
            header, _ = receive(stream)
            if not header.get('ready'):
                raise RuntimeError('the filter process did not start')
        except Exception:
            _kill(process)
            raise
        finally:
            listener.close()
        self._process, self._sock, self._stream = process, sock, stream
        return process

    def _drop(self):
        for item in (self._stream, self._sock):
            try:
                if item is not None:
                    item.close()
            except Exception:                               # noqa: BLE001
                pass
        self._stream = self._sock = None

    def close(self):
        process, self._process = self._process, None
        self._drop()
        if process is not None:
            try:
                process.wait(timeout=2.0)
            except Exception:                               # noqa: BLE001
                _kill(process)

    def _failed(self):
        logger.warning('the filter process failed; filters run in the window',
                       exc_info=True)
        self._drop()
        _kill(self._process)
        self._process = None
        self._held = []
        self._heldPatches = []
        self._failedAt = time.monotonic()

    # -- requests ----------------------------------------------------------- #

    def _ask(self, header, arrays=()):
        self._start()
        header = dict(header, request=self._current)
        send(self._stream, header, arrays)
        answer, out = receive(self._stream)
        if 'error' in answer:
            raise RuntimeError(answer['error'])
        return answer, out

    def abort(self, request: int) -> None:
        if self._flag is not None and request:
            _write_flag(self._flag, request)

    def cut(self, key, volume, spec, ticket=None):
        """``(surface, outline, count)`` or ``None`` (fall back)."""
        if not self.available():
            return None
        patch = spec.get('actor') == 'boundary'
        kept = PATCHES_KEPT if patch else VOLUMES_KEPT
        with self._lock:
            held = self._heldPatches if patch else self._held
            self._current = next(self._requests)
            if ticket is not None:
                ticket.request = self._current
                if ticket.aborted:
                    raise Aborted()
            try:
                header = {'op': 'cut', 'key': key, 'spec': spec}
                answer, out = (None, None)
                if key in held:
                    answer, out = self._ask(header)
                if answer is None or answer.get('need_volume'):
                    record, arrays = volume()
                    answer, out = self._ask(dict(header, volume=record),
                                            arrays)
                    del arrays
                    if key in held:
                        held.remove(key)
                    held.append(key)
                    del held[:-kept]
            except (Unsupported, Aborted):
                raise
            except Exception:                               # noqa: BLE001
                self._failed()
                return None
        if answer.get('aborted'):
            raise Aborted()
        return (unpack(answer['surface'], out),
                unpack(answer['outline'], out), answer['count'])

    def reduce(self, data, target):
        if not self.available():
            return None
        record, arrays = pack(data)
        with self._lock:
            self._current = next(self._requests)
            try:
                answer, out = self._ask(
                    {'op': 'reduce', 'data': record, 'target': int(target)},
                    arrays)
            except Exception:                               # noqa: BLE001
                self._failed()
                return None
        return unpack(answer['data'], out)


def _kill(process) -> None:
    if process is None:
        return
    try:
        process.kill()
        process.wait(timeout=2.0)
    except Exception:                                       # noqa: BLE001
        pass


_client = None
_clientLock = threading.Lock()


def client() -> _Client:
    global _client
    with _clientLock:
        if _client is None:
            _client = _Client()
            atexit.register(_client.close)
        return _client


class Ticket:
    """A cut in the child that can be cancelled from the window's thread."""

    def __init__(self):
        self.request = 0
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True
        if _client is not None:
            _client.abort(self.request)


def wanted_for(data, min_cells=None) -> bool:
    """Whether *data*'s cuts go to the child.

    *min_cells* defaults to :data:`PROCESS_MIN_CELLS` (a volume); a boundary
    patch passes :data:`PATCH_MIN_CELLS` (DP-6692).
    """
    if data is None or not client().available():
        return False
    try:
        cells = int(data.GetNumberOfCells())
    except Exception:                                       # noqa: BLE001
        return False
    if cells < (PROCESS_MIN_CELLS if min_cells is None else min_cells):
        return False
    if data.GetClassName() not in ('vtkUnstructuredGrid', 'vtkPolyData'):
        return False
    try:
        from foammesh.support.resource_budget import physical_memory

        _total, free = physical_memory()
        size = int(data.GetActualMemorySize()) * 1024
        if free and size > MEMORY_SHARE * free:
            return False
    except Exception:                                       # noqa: BLE001
        pass
    return True


def volume_key(data) -> tuple:
    try:
        address = data.__this__
    except Exception:                                       # noqa: BLE001
        address = id(data)
    return (str(address), int(data.GetMTime()))


def cut_volume(data, spec, ticket=None):
    """Cut the volume *data* in the child (call it on a worker thread).

    ``(surface, outline, count)``; ``None`` when the child cannot do it.
    Raises :class:`Unsupported` for data it cannot be sent, :class:`Aborted`
    when cancelled.
    """
    return client().cut(volume_key(data), lambda: pack(data), spec, ticket)


def cut_patch(data, spec, ticket=None):
    """DP-6692. Cut the boundary patch *data* in the child (call it on a
    worker thread); as :func:`cut_volume`, with *spec* from
    :func:`cut_request` on a ``BoundaryActor``."""
    return client().cut(volume_key(data), lambda: pack(data), spec, ticket)


def reduce_copy(data, target):
    """``interaction_lod.reduce`` in the child, or ``None`` (fall back)."""
    try:
        return client().reduce(data, target)
    except Unsupported:
        return None


if __name__ == '__main__':
    raise SystemExit(serve(sys.argv[1:]))
