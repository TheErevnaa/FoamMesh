"""The resident Gmsh session (Plan 41 GN1).

One process per open project, started as ``python3 -u session_v1.py`` and
spoken to in JSON lines.  Standard input carries requests, standard output
carries responses and events; Gmsh's own console output is captured from the
file descriptors and forwarded as ``log`` events while an operation runs.

Request   ``{"id": 7, "op": "model.occ.addBox", "args": [0,0,0,1,1,1],
              "kwargs": {}, "timeout": 600}``
Response  ``{"id": 7, "ok": true, "result": 1, "seconds": 0.002}``
          ``{"id": 7, "ok": false, "error": "...", "log": [...]}``
Event     ``{"event": "ready", ...}``, ``{"event": "log", "lines": [...]}``

An ``op`` is either a session operation (``session.*``, ``mesh.generate``) or
a dotted path under the ``gmsh`` module (``model.occ.addBox``,
``option.setNumber``, ``model.mesh.setOrder``).  Every operation that changes
the model is appended to the op log once it succeeds; replaying the log on a
fresh session rebuilds the model after a crash or a reopen.  A request marked
``"replay": true`` is not logged again.

Out of band: ``{"op": "session.abort"}`` is acted on at once by the reader
thread (the process exits 75) because the main thread may be inside a long
``generate``; the client then replays the log.  ``timeout`` and ``--memory-mb``
are per-operation caps enforced the same way.

The hand-over writes ``mesh.vtu`` and ``geometry.vtp`` (VTK XML, appended raw
data) with cell arrays ``gmshElementTag``, ``gmshElementType``,
``gmshEntityDim``, ``gmshEntityTag``, ``gmshPhysical``, ``gmshPartition`` and,
on request, the quality arrays of ``QUALITY_ARRAYS`` (every measure
``getElementQualities`` accepts on 4.15.2: ``gmshSICN``, ``gmshSIGE``,
``gmshGamma``, ``gmshMinIsotropy``, ``gmshMinEdge``, ``gmshMaxEdge``,
``gmshVolume``, ``gmshInnerRadius``, ``gmshOuterRadius``, ``gmshMinDetJac``,
``gmshMaxDetJac``).  ``surfaces`` adds the boundary triangles and quadrangles
to a volume hand-over and ``mesh.names.json`` beside ``mesh.vtu`` names the
physical groups, so a viewport draws patches without any other file.
"""
from __future__ import annotations

import collections
import contextlib
import glob
import hashlib
import json
import math
import os
import queue
import re
import struct
import sys
import threading
import time
import traceback

import numpy as np

# Plan 48 seam: one mixin per area, each in its own file next to this one.
# Running this file as a script already puts its directory on the path;
# loading it as a module by file does not.
try:
    import session_options_v1  # noqa: F401
except ImportError:  # pragma: no cover - exercised only by the module loader
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from session_options_v1 import SessionOptionsMixin
from session_readers_v1 import SessionReadersMixin
from session_geometry_v1 import SessionGeometryMixin
import unmeshed_bodies_v1 as unmeshed_bodies
from session_mesh_v1 import (SessionMeshMixin, _on_facets, clear_mesh, empty_mesh,
                             is_ghost, keeping_groups, node_count,
                             optimize_in_order, refuse_endless_elastic)
from session_plugins_v1 import SessionPluginsMixin
from session_export_v1 import SessionExportMixin
from session_fields_v1 import SessionFieldsMixin
from session_cvt_v1 import SessionCvtMixin
import gmsh_startup_v1
import script_guard_v1
import session_outlives_v1 as outlives
import session_snapshot_v1
from mesh_unit_v1 import replace_retrying, write_named
# Plan 48 RR (DP-4009): the stage functions the batch runner also plays.
from round_patches import keep_borders, poor_triangles, remeshed_facets
from stages.common import MeshFailure
from stages.thin_faces import failure_words
from stages import (after_failure, bent_cells, empty_faces, orders, reference,
                    split_faces, untangle)
from stages.left_out import hidden, idle_nodes, left_out, loose
from stages.common import invalid_surface_counts
from stages.roles import embedded_in_volumes
from stages.session import _MESH_OPS, SessionStageOperations
from stages.tagging import curve_place
from stages.threads import (
    draw, forget_compounds, forget_errors, guided, keeping_faces,
    mend_subdivided, mesh, note_algorithm, note_compound, note_recombine,
    ready_guide, ready_stretched_faces,
    QUADS, cut_quadrangles, ready_size_views, refuse_bent_compound,
    stands_on_read_quads, surface_threads, told_if_unchanged)

PROTOCOL = 1
EXIT_ABORTED = 75
EXIT_TIMEOUT = 76
EXIT_MEMORY = 77

#: Plan 41 GN13. Hand-over array -> the name ``getElementQualities`` takes.
QUALITY_ARRAYS = (
    ('gmshSICN', 'minSICN'), ('gmshSIGE', 'minSIGE'), ('gmshGamma', 'gamma'),
    ('gmshMinIsotropy', 'minIsotropy'), ('gmshMinEdge', 'minEdge'),
    ('gmshMaxEdge', 'maxEdge'), ('gmshVolume', 'volume'),
    ('gmshInnerRadius', 'innerRadius'), ('gmshOuterRadius', 'outerRadius'),
    ('gmshMinDetJac', 'minDetJac'), ('gmshMaxDetJac', 'maxDetJac'))

# Gmsh element type -> (VTK cell type, node count, node order Gmsh -> VTK).
# The order may list fewer nodes than the element has: the corners of a
# high-order solid, drawn straight (Plan 41 GN17, O-08).
_VTK_CELLS = {
    1: (3, 2, None),
    2: (5, 3, None),
    3: (9, 4, None),
    4: (10, 4, None),
    5: (12, 8, None),
    6: (13, 6, None),
    7: (14, 5, None),
    15: (1, 1, None),
    140: (10, 4, None),          # trihedron (MSH_TRIH_4), a 4-node carrier
    # High-order curves and surfaces keep every node, in VTK's Lagrange (and
    # quadratic quad) cells, whose node order is Gmsh's: corners, edge nodes
    # along each edge, interior. The viewer cuts each edge into
    # ``Mesh.NumSubEdges`` pieces (O-08).
    8: (68, 3, None),            # 3-node line
    26: (68, 4, None),           # 4-node line
    27: (68, 5, None),           # 5-node line
    9: (69, 6, None),            # 6-node triangle
    21: (69, 10, None),          # 10-node triangle
    10: (28, 9, None),           # 9-node quadrangle (VTK biquadratic quad)
    16: (23, 8, None),           # 8-node quadrangle (VTK quadratic quad)
    # High-order solids: the corner nodes only.
    11: (10, 10, [0, 1, 2, 3]),                        # tetrahedron 10
    12: (12, 27, [0, 1, 2, 3, 4, 5, 6, 7]),            # hexahedron 27
    17: (12, 20, [0, 1, 2, 3, 4, 5, 6, 7]),            # hexahedron 20
    13: (13, 18, [0, 1, 2, 3, 4, 5]),                  # prism 18
    18: (13, 15, [0, 1, 2, 3, 4, 5]),                  # prism 15
    14: (14, 14, [0, 1, 2, 3, 4]),                     # pyramid 14
    19: (14, 13, [0, 1, 2, 3, 4]),                     # pyramid 13
    # DP-8290. The higher orders in the same way; they were not drawn.
    **{code: (vtk, None, list(range(corners))) for vtk, corners, codes in (
        (3, 2, (28, *range(62, 67))),
        (5, 3, (20, *range(22, 26), *range(42, 47), *range(52, 57))),
        (9, 4, (*range(36, 42), *range(47, 52), *range(57, 62))),
        (10, 4, (*range(29, 34), *range(71, 76), *range(79, 84), 137)),
        (12, 8, range(92, 106)),
        (13, 6, orders.PRISMS),
        (14, 5, range(118, 132))) for code in codes},
}

_READ_PREFIXES = ('get', 'is', 'has', 'list', 'count', 'find', 'probe',
                  'compute', 'check', 'measure')
#: ``session.*`` operations that change the model (everything else under
#: ``session.`` only reads).
_MUTATING_SESSION = ('session.import', 'session.script',
                     'session.geo_lines', 'session.onelab_run',
                     'session.regenerate', 'session.renumber',
                     'session.coherence', 'session.build',
                     'session.fields', 'session.point_sizes',
                     'session.table_sizes',
                     'session.size_field', 'session.size_field_off',
                     'session.size_field_hold', 'session.domain_growth',
                     'session.open', 'session.read_file',
                     'session.clear_model', 'session.reclassify',
                     'session.create_topology', 'session.create_geometry',
                     'session.remesh_surfaces', 'session.plugin_edit',
                     # Plan 48 GM7: the mesh edits, logged and replayed.
                     # (reclassify_edges, list_mesh_elements and
                     # get_mesh_order are reads.)
                     'session.regularize', 'session.remove_elements',
                     'session.delete_entity_mesh',
                     'session.reclassify_subset', 'session.quad_layout',
                     'session.mend_poor_cells',              # DP-9210
                     # Plan 48 GM16b: the CVT apply, logged and replayed
                     # (cvt_run only writes files and stays out).
                     'session.cvt_apply',
                     # Plan 48 RR (DP-4009): the shared stages, logged and
                     # replayed (stage_report only reads).
                     'session.stage_import', 'session.stage_apply',
                     'session.stage_adopt',
                     'session.stage_entity_controls',
                     'session.stage_structure',
                     'session.stage_window_names')
_ROOTS = ('model', 'option', 'merge', 'write', 'clear', 'logger', 'plugin',
          'onelab', 'view')

_proto = None
_proto_lock = threading.Lock()
_log_lines: list[str] = []
_log_cond = threading.Condition()
_op_deadline = {'when': None, 'op': None}
_memory_cap_kb = 0
_log_path = None
_calls_path = None
#: Plan 50 IP6 (DP-6251). The folder the session was started in; the
#: session itself works in a private scratch folder (see ``main``).
_origin = os.getcwd()
#: The scratch folder the session works in, removed on every way out.
_scratch_path = ''


def _exit_now(code: int) -> None:
    """``os._exit`` after removing the scratch folder (Plan 50 IP6).

    The watchdog, an abort and the end of stdin leave by ``os._exit``, which
    runs no ``finally``; the host closes stdin right after ``session.quit``,
    so that is the usual way out, and the folder would otherwise be left for
    the next start to sweep.
    """
    if _scratch_path:
        import shutil
        try:
            os.chdir(_origin)
        except OSError:
            pass
        shutil.rmtree(_scratch_path, ignore_errors=True)
    os._exit(code)


def emit(message: dict) -> None:
    text = json.dumps(message, separators=(',', ':'), default=_json_default)
    with _proto_lock:
        _proto.write(text + '\n')
        _proto.flush()


def _json_default(value):
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    return str(value)


# -- console capture ------------------------------------------------------- #

def _capture_console() -> None:
    """Send fd 1 and fd 2 (Gmsh's console) into a pipe a thread forwards."""
    read_fd, write_fd = os.pipe()
    _keep_last_words(os.dup(2))
    os.dup2(write_fd, 1)
    os.dup2(write_fd, 2)
    os.close(write_fd)
    # DP-8151. What a script prints waited in a buffer nobody emptied, and a
    # letter outside the code page of the machine was an error of the script.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace',
                               line_buffering=True)

    def pump():
        buffer = b''
        with os.fdopen(read_fd, 'rb', buffering=0) as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                buffer += chunk
                *lines, buffer = buffer.split(b'\n')
                if not lines:
                    continue
                text = [line.decode('utf-8', 'replace').rstrip('\r')
                        for line in lines]
                with _log_cond:
                    _log_lines.extend(text)
                    _log_cond.notify_all()
                text = [line for line in text if 'FM_SYNC ' not in line]
                if text:
                    emit({'event': 'log', 'lines': text})

    threading.Thread(target=pump, name='console', daemon=True).start()


#: Kept for as long as the process lives: C++ calls it.
_last_words = None


_ERROR_LINE = re.compile(r'\s*Error\s*:\s*(\S.*)')


def _last_error(wait: float = 0.5) -> str:
    """DP-8956. The error Gmsh wrote last, or ``''``.

    The Gmsh of the application writes the error of an expression to its
    console and ends "without an active exception": C++ has nothing to say
    then. The lines are read without the lock, which a thread may hold.
    """
    end = time.monotonic() + wait
    while True:
        for line in reversed(_log_lines[-50:]):
            found = _ERROR_LINE.match(line)
            if found:
                return found.group(1).strip()
        if time.monotonic() >= end:
            return ''
        time.sleep(0.02)                 # the console thread reads on


def _keep_last_words(real_stderr: int) -> None:
    """DP-8262. Let the application hear what Gmsh ends the process on.

    An error C++ cannot hand on (a size expression that divides by zero, in
    one of the mesher's threads) ends the process at once. Its text went into
    the pipe this same process reads, so nobody was told.
    """
    global _last_words
    import ctypes

    kind = ctypes.CFUNCTYPE(None)
    before = [None]

    def say():
        try:
            os.dup2(real_stderr, 2)
            error = _last_error()
            if error:
                os.write(real_stderr, ('  what():  %s\n' % error).encode(
                    'utf-8', 'replace'))
        finally:
            before[0]()                  # prints the error and aborts

    try:
        put = ctypes.CDLL('libstdc++.so.6')._ZSt13set_terminatePFvvE
        put.restype, put.argtypes = kind, [kind]
        _last_words = kind(say)
        before[0] = put(_last_words)
    except (OSError, AttributeError):
        pass                             # another system: as it was


def _console_lines(gmsh) -> list[str]:
    """What the console has shown, everything written so far included."""
    marker = 'FM_SYNC %d' % time.monotonic_ns()
    try:
        gmsh.logger.write(marker, 'info')
    except Exception:
        return []
    deadline = time.monotonic() + 1.0
    with _log_cond:
        while time.monotonic() < deadline:
            if any(marker in line for line in _log_lines[-50:]):
                break
            _log_cond.wait(0.05)
        # In place: a reader counts the lines (DP-8002).
        _log_lines[:] = [line for line in _log_lines if marker not in line]
        return list(_log_lines)


#: The operations that run a person's script (DP-8151).
SCRIPT_OPS = ('session.script', 'session.geo_lines', 'session.onelab_run',
              'session.open')
#: A message of Gmsh itself in its console: ``Info    : Reading ...``.
_GMSH_SAYS = re.compile(
    r'\s*(Info|Warning|Error|Fatal|Debug|Progress|Verbose)\s*:')
#: As many lines of a script as are handed over.
PRINTED_LINES = 1000


def printed_lines(console) -> list[str]:
    """What a script wrote with ``print`` or ``Printf`` of the *console*."""
    lines = [line for line in console if not _GMSH_SAYS.match(line)]
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) > PRINTED_LINES:
        left_out = len(lines) - PRINTED_LINES
        lines = ['(%d lines before these are left out)' % left_out,
                 *lines[-PRINTED_LINES:]]
    return lines


def _drain_console(gmsh) -> list[str]:
    lines = _console_lines(gmsh)
    with _log_cond:
        _log_lines.clear()
    return lines


# -- watchers --------------------------------------------------------------- #

def _rss_kb() -> int:
    try:
        with open('/proc/self/status', encoding='ascii') as handle:
            for line in handle:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def _watchdog() -> None:
    while True:
        time.sleep(0.5)
        when = _op_deadline['when']
        if when is not None and time.monotonic() > when:
            emit({'event': 'fatal', 'reason': 'timeout',
                  'op': _op_deadline['op']})
            _exit_now(EXIT_TIMEOUT)
        if _memory_cap_kb and _rss_kb() > _memory_cap_kb:
            emit({'event': 'fatal', 'reason': 'memory',
                  'op': _op_deadline['op'], 'rss_kb': _rss_kb()})
            _exit_now(EXIT_MEMORY)


def _stdin_reader(requests: 'queue.Queue') -> None:
    """Read requests; act on abort at once; EOF means the client is gone."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            requests.put({'id': None, 'op': 'session.bad', 'raw': line[:200]})
            continue
        if request.get('op') == 'session.abort':
            emit({'event': 'fatal', 'reason': 'abort'})
            _exit_now(EXIT_ABORTED)
        requests.put(request)
    _exit_now(0)


# -- script recorder (Plan 41 GN19) ----------------------------------------- #
#
# Every call that changes the model goes through ``_Recorder`` and is written
# to ``script.calls.jsonl`` beside the op log, as the literal Gmsh API call.
# The op log says what the user asked (``session.build``, ``session.fields``);
# this file says what Gmsh was told, which is what a script in bare Gmsh needs.
# ``core.gmsh.script_export`` turns it into Python and ``.geo``.

import types as _types

_RAW_SKIP_ROOTS = ('view', 'plugin', 'write', 'logger')
#: DP-7726. The views that give a wall its own layer thickness are part of the
#: model: the extrusion in the script reads them.
_RAW_KEPT = (('view', 'add'), ('view', 'addListData'), ('view', 'remove'))
#: The views the script makes; it can take away no other.
_script_views: set = set()
#: A single call whose arguments are larger than this is written as a marker:
#: the script it belongs to cannot be rebuilt from the file alone.
_RAW_LIMIT = 2_000_000


#: Seconds a record that another program holds is waited for.
_RECORD_WAIT_S = 2.0


def _open_record(path, mode):
    """A record of the session, opened to write in it.

    DP-8823. FoamMesh copies the records of the case, on Windows, and one that
    is being copied cannot be opened to write: the command was refused with
    "Permission denied" (a renamed surface kept its old name in the groups).
    """
    until = time.monotonic() + _RECORD_WAIT_S
    while True:
        try:
            return open(path, mode, encoding='utf-8')
        except PermissionError:
            if time.monotonic() > until:
                raise
            time.sleep(0.02)


def _calls_for(path):
    if not path:
        return None
    return os.path.join(os.path.dirname(path) or '.', 'script.calls.jsonl')


def _view_file(tag) -> str:
    return os.path.join(os.path.dirname(_calls_path) or '.',
                        'script.view-%d.pos' % tag)


def _keep_view(tag, code, count, data) -> str:
    """DP-7726. The values of a view that are too many for the call file, in
    a file of their own beside it: a stack thinned in the corners has a few
    million, and the script stopped in the volume without them."""
    size = len(data) // count
    corners = {'P': 1, 'L': 2, 'T': 3, 'Q': 4, 'S': 4, 'H': 8, 'I': 6,
               'Y': 5}[code[1]]
    order = [axis * corners + corner for corner in range(corners)
             for axis in range(3)]
    path = _view_file(tag)
    with open(path, 'w', encoding='ascii') as handle:
        handle.write('View "foammesh-layer-scale" {\n')
        for start in range(0, count * size, size):
            one = data[start:start + size]
            handle.write('%s(%s){%s};\n' % (
                code, ','.join(repr(float(one[at])) for at in order),
                ','.join(repr(float(v)) for v in one[3 * corners:])))
        handle.write('};\n')
    return path


def _truncate_calls() -> None:
    _script_views.clear()
    if _calls_path:
        for name in glob.glob(os.path.join(
                glob.escape(os.path.dirname(_calls_path) or '.'),
                'script.view-*.pos')):
            os.remove(name)
        os.makedirs(os.path.dirname(_calls_path) or '.', exist_ok=True)
        with _open_record(_calls_path, 'w'):
            pass


def _raw_is_recorded(path: tuple) -> bool:
    if path in _RAW_KEPT:
        return True
    if path[0] in _RAW_SKIP_ROOTS or path[0] in ('initialize', 'finalize'):
        return False
    last = path[-1]
    if path[0] == 'onelab':
        return last.startswith('set') or last == 'clear'
    return not last.startswith(_READ_PREFIXES)


#: The file "Reload model from this script" writes, beside the call file
#: (``script_export.model_geo_path``).
OWN_SCRIPT = 'model.geo'


def _own_script(path) -> bool:
    return (bool(_calls_path) and os.path.basename(str(path)) == OWN_SCRIPT
            and os.path.realpath(os.path.dirname(str(path)))
            == os.path.realpath(os.path.dirname(_calls_path)))


def _read_recorded(gmsh, how, path):
    """``gmsh.merge`` / ``gmsh.open`` of a file, written down.

    DP-7822. FoamMesh's own script is written down as its text: as a
    ``Merge`` of its file, the script reloaded next into that same file
    merged itself without end.
    """
    result = gmsh_startup_v1.read_file(gmsh, path, how)
    if how == 'merge' and _own_script(path):
        with open(path, encoding='utf-8') as handle:
            _write_calls(json.dumps({'f': '#geo', 'a': [handle.read()],
                                     'k': {'whole': True}}))
    else:
        _record_raw((how,), (path,), {}, result)
    return result


#: DP-9483. The booleans a script can write.
_BOOLEANS = ('cut', 'fuse', 'intersect', 'fragment')


def _bounding_inputs(gmsh, path: tuple, args) -> list:
    """DP-9483. The inputs of a boolean that only bound another input.

    The stages give the faces of a body beside the body, to be told what
    became of each. The API takes them as the faces they are; a ``.geo``
    statement with the same list takes them as separate surfaces and joins
    nothing, so the script leaves them out.
    """
    if (path[:2] != ('model', 'occ') or path[-1] not in _BOOLEANS
            or not _calls_path or len(args) < 2):
        return []
    given = {(int(dim), int(tag)) for part in args[:2] for dim, tag in part}
    found = set()
    try:
        for top in (3, 2, 1):
            shapes = [pair for pair in given if pair[0] == top]
            while shapes and min(given)[0] < shapes[0][0]:
                shapes = [(int(dim), abs(int(tag))) for dim, tag in
                          gmsh.model.getBoundary(
                              shapes, combined=False, oriented=False)]
                found.update(given.intersection(shapes))
    except Exception:                                      # noqa: BLE001
        return []
    return sorted(found)


def _record_raw(path: tuple, args, kwargs, result=None, bounds=()) -> None:
    outlives.note_call(path, args, kwargs)                       # DP-8467
    if not _calls_path or not _raw_is_recorded(path):
        return
    if path == ('view', 'add'):
        _script_views.add(result)
    elif path == ('view', 'remove') and args[0] not in _script_views:
        return
    entry = {'f': '.'.join(path), 'a': list(args), 'k': dict(kwargs)}
    if (isinstance(result, (int, float, str, list, tuple))
            and len(str(result)) < _RAW_LIMIT):
        entry['r'] = result
    if bounds:
        entry['bounds'] = list(bounds)
    text = json.dumps(entry, separators=(',', ':'), default=_json_default)
    if len(text) > _RAW_LIMIT:
        kept = {'f': '.'.join(path), 'omitted': len(text)}
        if path == ('view', 'addListData') and args[0] in _script_views \
                and len(args) > 3:
            kept = {'f': kept['f'], 'a': list(args[:3]), 'k': {},
                    'file': _keep_view(*args[:4])}
        text = json.dumps(kept)
    _write_calls(text)


def _write_calls(text: str) -> None:
    if not _calls_path:
        return
    with _open_record(_calls_path, 'a') as handle:
        handle.write(text + '\n')



def _gmsh_last_error(gmsh) -> str:
    """The last error Gmsh logged, '' when it keeps none."""
    try:
        return str(gmsh.logger.getLastError() or '')
    except Exception:                                    # noqa: BLE001
        return ''

class _Recorder:
    """The Gmsh module, with every model-changing call written down."""

    def __init__(self, target, path=(), cleared=None, root=None):
        object.__setattr__(self, '_t', target)
        object.__setattr__(self, '_root', root or target)
        object.__setattr__(self, '_p', path)
        object.__setattr__(self, '_cleared', cleared)

    def __getattr__(self, name):
        attr = getattr(self._t, name)
        if name.startswith('_'):
            return attr
        path = self._p + (name,)
        if path in (('merge',), ('open',)):
            return lambda fileName: _read_recorded(
                self._t, name, fileName)
        if isinstance(attr, (type, _types.ModuleType)):
            return _Recorder(attr, path, root=self._root)
        if callable(attr):
            if not isinstance(attr, (_types.FunctionType,
                                     _types.BuiltinFunctionType,
                                     _types.MethodType)):
                # A callable object that also carries attributes (a
                # namespace stood in by a test double): keep both halves.
                return _Recorder(attr, path, root=self._root)
            def recorded(*args, **kwargs):
                bounds = _bounding_inputs(self._root, path, args)
                result = attr(*args, **kwargs)
                if path == ('clear',):
                    forget_compounds()
                    if self._cleared is not None:
                        self._cleared()
                _record_raw(path, args, kwargs, result, bounds)
                return result
            recorded.__name__ = name
            return recorded
        return attr

    def __call__(self, *args, **kwargs):
        result = self._t(*args, **kwargs)
        _record_raw(self._p, args, kwargs, result)
        return result

    def __setattr__(self, name, value):
        setattr(self._t, name, value)


# -- op log ----------------------------------------------------------------- #

def _is_read(op: str) -> bool:
    if op.startswith('session.'):
        return op not in _MUTATING_SESSION
    last = op.rsplit('.', 1)[-1]
    if op.split('.')[0] in ('write', 'logger', 'onelab'):
        return True
    return last.startswith(_READ_PREFIXES) or last in (
        'getEntities',) or op in ('mesh.generate_dry',)


#: DP-8922. Logged operations that set something the next mesh is made by, or
#: that a file of the mesh does not hold.
_SETTINGS = ('session.fields', 'session.point_sizes', 'session.table_sizes',
             'session.size_field', 'session.size_field_off',
             'session.size_field_hold', 'session.domain_growth', 'session.stage_entity_controls',
             'session.stage_structure', 'session.stage_window_names')
_SET_THE_MESH = ('setOrder', 'setNode')
_SET_A_VIEW = ('setVisibility', 'setVisibilityPerWindow', 'setColor',
               'setCurrent', 'setFileName', 'setAttribute')


def changes_the_mesh(request: dict) -> bool:
    """Whether *request* leaves another mesh or model than there was."""
    op = request.get('op', '')
    if op in ('session.checkpoint_restore', 'session.restart_model',
              'session.stage_unapply'):
        return True
    if (_is_read(op) or op in _SETTINGS
            or (request.get('kwargs') or {}).get('reads_only')):
        return False
    if op.split('.')[0] in ('option', 'view', 'plugin'):
        return False
    last = op.rsplit('.', 1)[-1]
    if op.startswith('model.mesh.'):
        return not op.startswith('model.mesh.field.') and (
            not last.startswith('set') or last in _SET_THE_MESH)
    return last not in _SET_A_VIEW


def _box_without_free_points(gmsh):
    """DP-9321. The box of the model, a point that bounds no curve left out:
    a point placed by hand does not change the size of the model."""
    curves = gmsh.model.getEntities(1)
    used = {tag for _dim, tag in gmsh.model.getBoundary(
        curves, combined=False, oriented=False)} if curves else set()
    if all(tag in used for _dim, tag in gmsh.model.getEntities(0)):
        return gmsh.model.getBoundingBox(-1, -1)
    boxes = [gmsh.model.getBoundingBox(dim, tag)
             for dim, tag in gmsh.model.getEntities() if dim > 0]
    if not boxes:
        return ()
    return ([min(box[at] for box in boxes) for at in range(3)]
            + [max(box[at] for box in boxes) for at in range(3, 6)])


def _model_bounds(gmsh):
    """``[xmin, xmax, ymin, ymax, zmin, zmax]`` of the model, or ``None``."""
    try:
        box = [float(v) for v in _box_without_free_points(gmsh)]
    except Exception:                                      # noqa: BLE001
        return None
    if len(box) != 6 or not all(abs(v) < 1e30 for v in box):
        return None
    return [box[0], box[3], box[1], box[4], box[2], box[5]]


def _append_log(request: dict) -> None:
    if not _log_path:
        return
    entry = {'op': request['op'], 'args': request.get('args') or [],
             'kwargs': request.get('kwargs') or {}}
    if request.get('again') is not None:
        # DP-5738: a step the controller made again after a re-import; a
        # rebuild from the log runs it, the build list skips it
        entry['again'] = request['again']
    if request.get('failed'):
        entry['failed'] = True                                   # DP-8800
    if request.get('kept'):
        entry['kept'] = request['kept']                          # DP-8467
    if request.get('bounds') is not None:
        entry['bounds'] = request['bounds']
    if request.get('own') is not None:
        entry['own'] = request['own']                            # DP-9505
    os.makedirs(os.path.dirname(_log_path) or '.', exist_ok=True)
    with _open_record(_log_path, 'a') as handle:
        handle.write(json.dumps(entry, separators=(',', ':'),
                                default=_json_default) + '\n')
        handle.flush()
        os.fsync(handle.fileno())


# -- VTK XML writer -------------------------------------------------------- #

def _vtk_type(array: np.ndarray) -> str:
    return {'int32': 'Int32', 'int64': 'Int64', 'uint8': 'UInt8',
            'float64': 'Float64', 'float32': 'Float32'}[array.dtype.name]


def _write_vtk(path: str, kind: str, *, points: np.ndarray, point_data=None,
               cell_data=None, cells=None, lines=None, polys=None) -> None:
    """Write VTK XML (``vtu`` or ``vtp``) with raw appended data."""
    blobs: list[bytes] = []
    cursor = [0]

    def add(array: np.ndarray, name: str, components: int = 1) -> str:
        array = np.ascontiguousarray(array)
        payload = array.tobytes()
        offset = cursor[0]
        blobs.append(struct.pack('<Q', len(payload)) + payload)
        cursor[0] += 8 + len(payload)
        comp = f' NumberOfComponents="{components}"' if components != 1 else ''
        return (f'<DataArray type="{_vtk_type(array)}" Name="{name}"{comp} '
                f'format="appended" offset="{offset}"/>')

    point_xml = ''.join(add(a, n) for n, a in (point_data or {}).items())
    cell_xml = ''.join(add(a, n) for n, a in (cell_data or {}).items())
    pts = add(np.asarray(points, dtype=np.float64).reshape(-1), 'Points', 3)
    if kind == 'vtu':
        conn, offs, types = cells
        n_cells, n_points = len(types), len(points)
        body = (f'<Piece NumberOfPoints="{n_points}" '
                f'NumberOfCells="{n_cells}">'
                f'<PointData>{point_xml}</PointData>'
                f'<CellData>{cell_xml}</CellData>'
                f'<Points>{pts}</Points><Cells>'
                f'{add(conn.astype(np.int64), "connectivity")}'
                f'{add(offs.astype(np.int64), "offsets")}'
                f'{add(types.astype(np.uint8), "types")}'
                f'</Cells></Piece>')
        root = 'UnstructuredGrid'
    else:
        l_conn, l_offs = lines
        p_conn, p_offs = polys
        n_cells = len(l_offs) + len(p_offs)
        body = (f'<Piece NumberOfPoints="{len(points)}" NumberOfVerts="0" '
                f'NumberOfLines="{len(l_offs)}" NumberOfStrips="0" '
                f'NumberOfPolys="{len(p_offs)}">'
                f'<PointData>{point_xml}</PointData>'
                f'<CellData>{cell_xml}</CellData>'
                f'<Points>{pts}</Points>'
                f'<Lines>{add(l_conn.astype(np.int64), "connectivity")}'
                f'{add(l_offs.astype(np.int64), "offsets")}</Lines>'
                f'<Polys>{add(p_conn.astype(np.int64), "connectivity")}'
                f'{add(p_offs.astype(np.int64), "offsets")}</Polys></Piece>')
        root = 'PolyData'
    head = ('<?xml version="1.0"?>\n<VTKFile type="%s" version="1.0" '
            'byte_order="LittleEndian" header_type="UInt64">'
            '<%s>%s</%s><AppendedData encoding="raw">_' % (
                root, root, body, root))
    temporary = path + '.tmp'
    with open(temporary, 'wb') as handle:
        handle.write(head.encode('ascii'))
        for blob in blobs:
            handle.write(blob)
        handle.write(b'</AppendedData></VTKFile>\n')
    replace_retrying(temporary, path)


# -- mesh read-back ---------------------------------------------------------- #

def _physical_by_entity(gmsh) -> dict:
    table = {}
    for dim, tag in gmsh.model.getPhysicalGroups():
        for entity in gmsh.model.getEntitiesForPhysicalGroup(dim, tag):
            table.setdefault((dim, int(entity)), int(tag))
    return table


def _partitions(gmsh, dim: int, entity: int) -> int:
    try:
        found = gmsh.model.getPartitions(dim, entity)
        return int(found[0]) if len(found) else 0
    except Exception:
        return 0


def _node_owners(gmsh, node_tags) -> dict:
    """The entity each node lies on, its group and its partition: what Gmsh
    writes at a node for the label types other than its number."""
    found = {name: np.full(len(node_tags), value, dtype=np.int32)
             for name, value in (
                 ('gmshNodeEntityDim', -1), ('gmshNodeEntityTag', 0),
                 ('gmshNodePhysical', 0), ('gmshNodePartition', 0))}
    if not len(node_tags):
        return found
    place = np.full(int(node_tags.max()) + 1, -1, dtype=np.int64)
    place[node_tags] = np.arange(len(node_tags))
    physical = _physical_by_entity(gmsh)
    for dim in range(4):
        for _, entity in gmsh.model.getEntities(dim):
            if is_ghost(gmsh, dim, entity):
                continue
            tags = np.asarray(gmsh.model.mesh.getNodes(dim, entity)[0],
                              dtype=np.int64)
            at = place[tags[tags < len(place)]]
            at = at[at >= 0]
            for name, value in (
                    ('gmshNodeEntityDim', dim), ('gmshNodeEntityTag', entity),
                    ('gmshNodePhysical', physical.get((dim, int(entity)), 0)),
                    ('gmshNodePartition', _partitions(gmsh, dim, entity))):
                found[name][at] = value
    return found


def _mesh_dims(gmsh) -> list[int]:
    present = []
    for dim in (3, 2, 1):
        if gmsh.model.getEntities(dim) and any(
                len(gmsh.model.mesh.getElements(d, t)[1])
                for d, t in gmsh.model.getEntities(dim)):
            present.append(dim)
    return present


_UNIT_METRES = {'': 1e-3, 'UM': 1e-6, 'MM': 1e-3, 'CM': 1e-2, 'M': 1.0,
                'KM': 1e3, 'FT': 0.3048}


def _metres_per_unit(unit):
    """Metres in one coordinate unit of the model (Plan 42 SG2), from the
    ``Geometry.OCCTargetUnit`` its CAD was read with (Gmsh's own default,
    millimetre, when that was left empty); ``None`` when the model came from
    a file that carries no unit."""
    if unit is None:
        return None
    return _UNIT_METRES.get(str(unit).strip().upper(), 1e-3)


def _occ_unit(gmsh):
    try:
        return str(gmsh.option.getString('Geometry.OCCTargetUnit'))
    except Exception:                                      # noqa: BLE001
        return ''


def _drawn_dims(meshed) -> list:
    """The dimensions the viewport's hand-over draws (``handover`` with
    ``surfaces=True``): a volume mesh with its surfaces, else the top one."""
    if not meshed:
        return []
    if meshed[0] == 3 and 2 in meshed:
        return [3, 2]
    return [meshed[0]]


def _drawn_counts(gmsh, meshed) -> dict:
    """DP-7222. Nodes and elements as the Mesh statistics line counts them.

    MEASURED live (1.1.16, ERE-1, lane GA, duct, Generate step by step):
    the stage table read All 1,494 nodes / 5,519 elements, Partition 1,493 /
    5,633, Unpartition 1,493 / 5,516, while the Mesh statistics line under
    the viewport read 1,493 / 5,252 after All, 5,320 after Partition and
    5,252 after Unpartition. The table summed the point and line elements
    of every dimension and every node in the model; the line counts the
    surface and volume elements it draws and their nodes. Both count the
    drawn mesh now: each element once, the nodes those elements use.
    """
    dims = _drawn_dims(meshed)
    tags: set = set()
    nodes: set = set()
    for dim in dims:
        for _d, entity in gmsh.model.getEntities(dim):
            _types, etags, enodes = gmsh.model.mesh.getElements(dim, entity)
            for element_tags, element_nodes in zip(etags, enodes):
                tags.update(int(t) for t in element_tags)
                nodes.update(int(n) for n in element_nodes)
    return {'dims': dims, 'nodes': len(nodes), 'elements': len(tags)}


def _collect(gmsh, dims, *, quality: bool):
    node_tags, coords, _ = gmsh.model.mesh.getNodes()
    node_tags = np.asarray(node_tags, dtype=np.int64)
    coords = np.asarray(coords, dtype=np.float64).reshape(-1, 3)
    if len(node_tags):
        lookup = np.full(int(node_tags.max()) + 1, -1, dtype=np.int64)
        lookup[node_tags] = np.arange(len(node_tags))
    else:
        lookup = np.zeros(1, dtype=np.int64)
    physical = _physical_by_entity(gmsh)
    conn, offsets, types = [], [], []
    used = np.zeros(len(node_tags), dtype=bool)
    columns = {name: [] for name in (
        'gmshElementTag', 'gmshElementType', 'gmshEntityDim',
        'gmshEntityTag', 'gmshPhysical', 'gmshPartition')}
    if quality:
        for name, _key in QUALITY_ARRAYS:
            columns[name] = []
    running = 0
    for dim in dims:
        for _, entity in gmsh.model.getEntities(dim):
            if is_ghost(gmsh, dim, entity):
                continue                # DP-7817: drawn as cells already
            etypes, etags, enodes = gmsh.model.mesh.getElements(dim, entity)
            part = _partitions(gmsh, dim, entity)
            for etype, tags, nodes in zip(etypes, etags, enodes):
                if int(etype) not in _VTK_CELLS:
                    continue
                vtk_type, size, order = _VTK_CELLS[int(etype)]
                tags = np.asarray(tags, dtype=np.int64)
                nodes = np.asarray(nodes, dtype=np.int64).reshape(
                    len(tags), size or -1)
                indices = lookup[nodes]
                used[indices] = True
                if order is not None:
                    indices = indices[:, order]
                    size = len(order)
                count = len(tags)
                conn.append(indices.reshape(-1))
                offsets.append(running + size * np.arange(1, count + 1))
                running += size * count
                types.append(np.full(count, vtk_type, dtype=np.uint8))
                columns['gmshElementTag'].append(tags.astype(np.int64))
                columns['gmshElementType'].append(
                    np.full(count, int(etype), dtype=np.int32))
                columns['gmshEntityDim'].append(
                    np.full(count, dim, dtype=np.int32))
                columns['gmshEntityTag'].append(
                    np.full(count, entity, dtype=np.int32))
                columns['gmshPhysical'].append(np.full(
                    count, physical.get((dim, entity), 0), dtype=np.int32))
                columns['gmshPartition'].append(
                    np.full(count, part, dtype=np.int32))
                if quality:
                    for name, key in QUALITY_ARRAYS:
                        if key.endswith('DetJac') and int(
                                etype) in orders.SLOW_JACOBIAN:
                            values = [float('nan')] * count     # DP-8290
                        elif dim >= 2:
                            try:
                                values = gmsh.model.mesh.getElementQualities(
                                    tags.tolist(), key)
                            except Exception:
                                values = [float('nan')] * count
                        else:
                            values = [1.0] * count
                        columns[name].append(
                            np.asarray(values, dtype=np.float64))
    if not types:
        return coords, None, {}
    arrays = {name: np.concatenate(parts) for name, parts in columns.items()}
    # DP-8052. Only the nodes these elements use, as `_drawn_counts` counts
    # them: with layers Gmsh keeps a node of its own at each corner point of
    # the body that no element uses, and Mesh statistics counted those too.
    # The middle nodes of an order 2 solid, drawn by its corners, are used.
    conn = np.concatenate(conn)
    if not used.all():
        conn = (np.cumsum(used) - 1)[conn]
        node_tags, coords = node_tags[used], coords[used]
    arrays['__nodeTags'] = node_tags
    return coords, (conn, np.concatenate(offsets),
                    np.concatenate(types)), arrays


# -- operations -------------------------------------------------------------- #

UNSPLIT_NOTE = ('the surfaces made again hold triangles: the edges round them '
                'are no halves of longer ones, so they could not be split '
                'into quadrangles as the others were; generate 2D for a mesh '
                'of quadrangles')
TRIANGLES_NOTE = ('the surfaces hold triangles, though quadrangles are chosen '
                  'as the cell shape: they are made and split by a 2D pass, '
                  'and this volume is meshed on what was there before. Delete '
                  'the mesh and generate 2D, then 3D, for quadrangles')
WHOLE_NOTE = ('the whole mesh was made again: every hexahedral cell is part of '
              'a split one, and a part made alone does not fit the rest')
#: DP-8456. The elements were split by the pass that made them.
BY_THE_PASS = 'pass'
ALL_AGAIN_NOTE = ('all edges and surfaces were made again: an edge among those '
                  'chosen changes the quadrangles on both sides of it')


@contextlib.contextmanager
def unsplit_surfaces(gmsh):
    """DP-8451. A pass that keeps the surface mesh there is does not split it
    once more: Gmsh splits every surface at the end of a surface pass, those
    it left alone too, when "all quads" is on."""
    name = 'Mesh.SubdivisionAlgorithm'
    value = gmsh.option.getNumber(name)
    if value != 1:
        yield
        return
    gmsh.option.setNumber(name, 0)
    try:
        yield
    finally:
        gmsh.option.setNumber(name, value)


def _has_elements(gmsh, dim: int) -> bool:
    """Whether any entity of dimension *dim* holds an element."""
    return any(len(t) for _d, e in gmsh.model.getEntities(dim)
               for t in gmsh.model.mesh.getElements(dim, e)[1])


def _note_read_surfaces(gmsh, dim, run) -> None:
    """DP-8530. What a script of the calls cannot do as this pass does."""
    if int(dim) > 2 and stands_on_read_quads(gmsh, run):
        _write_calls(json.dumps({'f': '#read_surfaces', 'a': []}))


def _has_quads(gmsh) -> bool:
    return bool(QUADS & {int(kind) for kind in
                         gmsh.model.mesh.getElementTypes(2)})


def meshed_facets(session) -> list:
    """The surfaces of imported triangles that Gmsh meshes itself; none
    on a CAD model, nor where the triangles are kept as they were read."""
    run = getattr(session, '_stage_run', None)
    if run is None:
        return remeshed_facets(session.gmsh)
    if not getattr(run, 'tessellated', False) \
            or getattr(run, 'kept_tessellation', False):
        return []
    out = loose(session.gmsh, run)
    return [int(tag) for tag in run.surface_origin
            if (2, int(tag)) not in out]


def facet_faults(session, surfaces, mark) -> dict:
    """What is wrong with the mesh of *surfaces*; empty when nothing is.

    DP-8002. ``invalid`` ``{surface: elements Gmsh left inverted}``, from
    its log since line *mark*, ``poor`` ``{surface: long thin
    triangles}`` and ``patches``, their names.
    """
    run = getattr(session, '_stage_run', None)
    invalid = {tag: count for tag, count in invalid_surface_counts(
        _console_lines(session.gmsh)[mark:]).items() if tag in surfaces}
    poor = poor_triangles(session.gmsh, surfaces)
    if not (invalid or poor):
        return {}
    names = []
    for tag in sorted({*invalid, *poor}, key=lambda tag: (
            -invalid.get(tag, 0), -poor.get(tag, 0))):
        name = f'surface {tag}' if run is None \
            else run.surface_patch_name(tag)[0]
        if name not in names:
            names.append(name)
    return {'invalid': {str(tag): count for tag, count in invalid.items()},
            'poor': {str(tag): count for tag, count in poor.items()},
            'patches': names}


class Session(SessionOptionsMixin, SessionReadersMixin, SessionGeometryMixin,
              SessionMeshMixin, SessionPluginsMixin, SessionExportMixin,
              SessionFieldsMixin, SessionCvtMixin, SessionStageOperations):
    def __init__(self, gmsh):
        #: the Gmsh module itself, for the few calls that must not be recorded
        self.raw = gmsh
        self.gmsh = _Recorder(gmsh, cleared=self._model_gone)
        self.started = time.time()
        #: Plan 42 SG2. The ``Geometry.OCCTargetUnit`` the CAD in the model
        #: was read with; ``None`` when no unit was ever stated.
        self.model_unit = None
        #: DP-7822. The text of the own script opened last, for the op log.
        self.opened_text = None

    # session ops ---------------------------------------------------------- #
    def hello(self, **_):
        gmsh = self.gmsh
        build = gmsh.option.getString('General.BuildInfo') if hasattr(
            gmsh.option, 'getString') else ''
        try:    # Plan 56: who looks after this machine, if anybody
            with open('/etc/erevnaa-runtime.json') as handle:
                marker = handle.read(4096)
        except (OSError, ValueError):
            marker = ''
        return {
            'protocol': PROTOCOL, 'pid': os.getpid(), 'marker': marker,
            'python': sys.version.split()[0],
            'version': gmsh.option.getString('General.Version'),
            'threads': gmsh.option.getNumber('General.NumThreads'),
            'has_occ': hasattr(gmsh.model, 'occ'),
            'has_boundary_layer': hasattr(gmsh.model.geo,
                                          'extrudeBoundaryLayer'),
            'has_periodic': hasattr(gmsh.model.mesh, 'setPeriodic'),
            'build': build,
            # Plan 48 GM16a: the file the imported gmsh module came from, so
            # the build kind (FoamMesh's own or the wheel) is read from the
            # resident process, not only from the identity probe.
            'gmsh_file': str(getattr(gmsh, '__file__', '') or ''),
        }

    def set_log(self, path, **_):
        """Point the op log at *path* (an idle probe session joins a project)."""
        global _log_path, _calls_path
        _log_path = gmsh_startup_v1.absolute(path, _origin) if path else None
        _calls_path = _calls_for(_log_path)
        _truncate_calls()
        return {'log': _log_path}

    def ping(self, **_):
        return {'pid': os.getpid(), 'uptime': time.time() - self.started}

    def state(self, **_):
        gmsh = self.gmsh
        entities = {str(d): len(gmsh.model.getEntities(d))
                    for d in range(4)}
        nodes = node_count(gmsh) - idle_nodes(
            gmsh, getattr(self, '_stage_run', None))
        elements = {}
        ghosts = 0
        for dim in range(4):
            count = 0
            for d, t in gmsh.model.getEntities(dim):
                held = sum(len(tags) for tags
                           in gmsh.model.mesh.getElements(d, t)[1])
                if held and is_ghost(gmsh, d, t):
                    ghosts += held      # DP-7817: copies of counted cells
                else:
                    count += held
            elements[str(dim)] = count
        meshed = _mesh_dims(gmsh)
        return {'entities': entities, 'nodes': nodes, 'elements': elements,
                'dims_meshed': meshed, 'ghost_cells': ghosts,
                'partitions': _partition_count(gmsh),
                'embedded_in_volumes': embedded_in_volumes(gmsh),
                'volumes_without_geometry': sum(                # DP-8924
                    gmsh.model.getType(d, t) == 'Discrete volume'
                    for d, t in gmsh.model.getEntities(3)),
                'drawn': _drawn_counts(gmsh, meshed),
                'name': gmsh.model.getCurrent()}

    def import_(self, path, healing=False, **_):
        gmsh = self.gmsh
        extension = os.path.splitext(path)[1].lower()
        if extension in ('.step', '.stp', '.iges', '.igs', '.brep'):
            self.model_unit = _occ_unit(gmsh)
            created = gmsh.model.occ.importShapes(path)
            gmsh.model.occ.synchronize()
            return {'entities': [list(item) for item in created]}
        gmsh.merge(path)
        return {'entities': [list(item) for item in
                             gmsh.model.getEntities()]}

    def stage_import(self, job, paths=None, **_):
        """Plan 48 RR (DP-4009). Import the job's CAD as the batch run does
        (``stages.GeometryStage``): the healing pass, the duplicate-face
        fusion, the farfield and the scope resolution."""
        self.model_unit = _occ_unit(self.gmsh)
        return self._stages_import(job, paths)

    def generate(self, dim=3, again=False, accept=None, halve=False, **_):
        """Mesh up to *dim*. With *again* the edges are meshed again too.

        DP-7727. Gmsh keeps the edges it has whatever sizes were set since;
        only a 1D pass makes them new, and takes what stood on them away.

        DP-8002. The answer's ``surface`` says what the surface pass left on
        the imported triangles (:func:`facet_faults`). With *accept* the
        volume is not meshed on an invalid surface, nor on one with more long
        thin triangles than that (-1: any number).

        DP-8455. With *halve* ("Split quadrangles") the quadrangles are cut
        into triangles after the surface pass, as the batch run does.
        """
        self._layer_failure = None
        try:
            with left_out(self.gmsh, getattr(self, '_stage_run', None)):
                with self._surface_algorithm_of_retry():
                    answer = self._generate(dim, again, accept, halve)
            answer['state'] = self.state()
            return answer
        except Exception as error:
            self._layer_failure = error              # -> layer_refit
            run = getattr(self, '_stage_run', None)
            if run is not None:
                run.meshing = True
            said = failure_words(run, error, str(error))
            if isinstance(error, orders.OrderRefusal):          # DP-4115
                said += (' The mesh was left at order 1; Set order can raise '
                         f'it, to {orders.HIGHEST} at most.')
            if said == str(error):
                raise
            raise MeshFailure(said) from error        # DP-8167

    def _generate(self, dim, again, accept, halve=False):
        started = time.monotonic()
        gmsh = self.gmsh
        self._unsplit()
        run = getattr(self, '_stage_run', None)
        if int(dim) > 2:                                     # DP-8501
            if getattr(run, 'without_volumes', ''):          # DP-8906
                run.require_volumes()
            built = run or getattr(self, '_build_run', None)
            if getattr(built, 'geometry_built', False):
                built.refuse_shared_space()
        faults = {}

        def meshed_surface() -> bool:
            """Whether the volume may be meshed on the surface now made."""
            nonlocal mark
            if not facets:
                return True
            faults.update(facet_faults(self, facets, mark))
            mark = len(_console_lines(gmsh))
            poor = sum((faults.get('poor') or {}).values())
            if accept is None or not (
                    faults.get('invalid') or poor > int(accept) >= 0):
                return True
            faults['stopped'] = True
            return False

        def answer():
            return {'dim': int(dim), 'seconds': time.monotonic() - started,
                    'remade': remade, 'threads': held,
                    'guided': guided(gmsh), 'surface': faults or None,
                    'note': '; '.join(filter(None, (
                        empty_faces.told(gmsh),                 # DP-8345
                        whole is False and UNSPLIT_NOTE,
                        whole == 'all' and ALL_AGAIN_NOTE,
                        whole is not False and int(dim) > 2
                        and self._triangles_left() and TRIANGLES_NOTE)))}

        def mesh_pass(step):
            if step < 2:                    # makes every curve again
                self._elements_split = False
                return mesh(gmsh, step, run)
            _note_read_surfaces(gmsh, step, run)
            with hidden(gmsh, run):                          # DP-8331
                reason = mesh(gmsh, step, run)
            self._note_split(step)
            if step == 2 and halve:
                cut_quadrangles(gmsh)
            return reason

        facets = meshed_facets(self) if int(dim) > 1 else []
        mark = len(_console_lines(gmsh)) if facets else 0
        if int(dim) > 1 and hasattr(run, 'refuse_split_compounds'):
            run.refuse_split_compounds()
        round_algorithm = getattr(run, 'apply_round_patch_algorithm', None)
        if int(dim) > 1 and round_algorithm is not None:
            round_algorithm({'surfaceCode': gmsh.option.getNumber(
                'Mesh.Algorithm')})
        # DP-8108. The facets of a file just read are no mesh made before: the
        # run meshes them in one go. MEASURED: an edges pass first gave 2,174
        # triangles for its 2,162, and MeshOnlyEmpty never ended on them.
        unmeshed, self._unmeshed_facets = self._unmeshed_facets, False
        as_made, self._surface_as_made = self._surface_as_made, None
        if facets and unmeshed and int(dim) == 2:
            self._surface_as_made = mark
        meshed = int(dim) > 1 and not unmeshed and _has_elements(gmsh, 1)
        holed, self._holed = self._holed, frozenset()
        gap = any(d == 1 for d, _tag in holed) and not again
        if gap:
            # DP-8326. MEASURED: "The 1D mesh seems not to be forming a closed
            # loop", or a mesh with no line on that edge.
            again = True
        # DP-8451. The edges were split with the rest. MEASURED: a 2D on them
        # made 11,822 triangles for 2,994.
        if not meshed:
            self._elements_split = False
        split = self._elements_split and not again
        told = self._elements_split != BY_THE_PASS      # it splits as before
        remade = held = whole = None
        layered = bool(getattr(run, 'layer_columns', None)) and meshed
        if layered:
            # DP-7736. The layers are extruded with the surfaces and the
            # volume in one go: what an earlier pass extruded is not a mesh to
            # start from. MEASURED (4.15.2): its curves are kept and get their
            # lines a second time, and a 3D after a 2D never ends or misses an
            # extruded vertex.
            run.clear_layer_mesh()
            remade = 'surfaces' if _has_elements(gmsh, 2) else None
        if split and meshed and not (
                int(dim) > 2 and not layered and not _has_elements(gmsh, 3)
                and _has_elements(gmsh, 2)):    # a volume in what was split
            again = not _on_facets(gmsh)    # those have no edge of their own
        if again and meshed:
            held = mesh_pass(1)
            remade = 'deleted' if gap else ('split' if told else None) \
                if split else 'edges'
        if holed and not (again or layered or unmeshed) and int(dim) > 2 \
                and not _has_elements(gmsh, 3):
            # A volume pass on a surface with a hole made no cell and said so
            # nowhere: that surface is meshed again.
            clear_mesh(gmsh, [pair for pair in holed if pair[0] == 2])
            remade = 'deleted'
            with hidden(gmsh, run):                          # DP-8530
                whole = self._split_anew(holed, run)
        if not layered and not unmeshed and int(dim) > 2 \
                and _has_elements(gmsh, 2) and not _has_elements(gmsh, 3):
            # DP-5742: the surface mesh already there (a CVT replace, the 2D
            # the person made) is what the volumes are meshed from. A surface
            # cleared and filled again (as the CVT replace does) stays marked
            # unmeshed in Gmsh, so a plain generate meshed it once more; only
            # the empty entities are meshed now, one dimension in turn
            # (MEASURED in ``regenerate``: one generate(3) with MeshOnlyEmpty
            # meshes nothing). MEASURED (4.15.2): generate(1) deletes every
            # surface mesh, so the curves, meshed already, are not redone.
            if halve:
                cut_quadrangles(gmsh)   # a surface pass was made without it
            first, only = 2 if _has_elements(gmsh, 1) else 1, 1
            if facets and as_made is not None:
                # DP-8263. Gmsh meshes facets again in every pass, with
                # MeshOnlyEmpty as well, and each time a little differently:
                # one plain volume pass does it as the run's (MEASURED: 1,734
                # triangles; 1,744 after one more surface pass or with that
                # option).
                first, only = 3, 0
                mark = as_made          # what that pass said counts
            elif stands_on_read_quads(gmsh, run):
                first = 3               # DP-8530: 2D would make them again
            previous = gmsh.option.getNumber('Mesh.MeshOnlyEmpty')
            gmsh.option.setNumber('Mesh.MeshOnlyEmpty', only)
            try:
                for step in range(first, int(dim) + 1):
                    if step > 2 and not meshed_surface():
                        break
                    if step > 2:
                        held = mesh_pass(step) or held
                        continue
                    with unsplit_surfaces(gmsh):
                        held = mesh_pass(step) or held
            finally:
                gmsh.option.setNumber('Mesh.MeshOnlyEmpty', previous)
        else:
            if int(dim) > 2 and getattr(self, '_stage_run', None) is not None:
                # Plan 48 RR (DP-4009). The batch run always meshes the
                # surfaces in a pass of their own before the volume pass
                # (``GmshRun.generate``); MEASURED on the sphere farfield
                # case, one generate(3) holds 164,569 cells and the two passes
                # 164,661, the batch run's count.
                self._refuse_crossed_rims()
                held = mesh_pass(2)
                if not meshed_surface():
                    return answer()
                fitting = self._fitting_run()
                copy = getattr(self._stage_run, 'copy_periodic_surfaces',
                               None)
                if copy is not None and getattr(self._stage_run,
                                                'periodic_copies', None):
                    # DP-6054. A periodic side the layer stage rebuilt takes
                    # its partner's surface mesh before the volume pass, as
                    # in the batch run.
                    copy()
                if fitting is not None:
                    fitting.measure_layer_fit()
                held = mesh_pass(dim) or held
                strips = getattr(self._stage_run, 'declare_periodic_strips',
                                 None)
                if copy is not None and strips is not None and getattr(
                        self._stage_run, 'periodic_copies', None):
                    # DP-6066. The pairs' layer strips are declared once the
                    # stacks beside them are extruded, as in the batch run.
                    strips()
            else:
                if int(dim) == 2:
                    self._refuse_crossed_rims()
                elif int(dim) > 2 and (halve or facets and (
                        accept is not None or unmeshed and gmsh.option
                        .getNumber(split_faces.SPLIT) == 1)):    # DP-8530
                    held = mesh_pass(2)
                    if not meshed_surface():
                        return answer()
                held = mesh_pass(dim) or held
        if faults.get('stopped'):
            return answer()
        measured = getattr(getattr(self, '_stage_run', None),
                           'refuse_moved_faces', None)
        if measured is not None:
            measured()                                       # DP-8910
        self._split(dim)
        if facets:
            # The volume pass meshes these surfaces again.
            faults.clear()
            faults.update(facet_faults(self, facets, mark))
        return answer()

    def _note_split(self, dim) -> None:
        """DP-8456. A pass that splits what it made halves the edges too, as
        the step "Subdivide" does: the next one starts from the edges again.
        MEASURED: 2D pressed again and again on a cylinder with all quads on
        the page made 2,688, 10,116, 40,560 and 161,358 quadrangles."""
        kind = int(self.gmsh.option.getNumber(split_faces.SPLIT))
        if kind == 1 and _has_quads(self.gmsh) or kind == 2 and int(dim) > 2:
            # "Subdivide" has a word of its own when its split is taken back.
            self._elements_split = self._elements_split or BY_THE_PASS

    def _refuse_crossed_rims(self) -> None:
        """DP-7621. Refuse layers a surface pass would never finish."""
        check = getattr(self._fitting_run()
                        or getattr(self, '_stage_run', None),
                        'refuse_crossed_rims', None)
        if check is not None:
            check()

    def _split(self, dim) -> None:
        crack = getattr(getattr(self, '_stage_run', None),
                        'crack_baffles', None)
        if int(dim) > 2 and crack is not None:
            # Plan 49 SR5. A blocking baffle is split into its two sides
            # after the volume mesh, as the batch run does.
            crack()

    def _unsplit(self) -> dict:
        """DP-7357. The split belongs to the volume mesh being replaced."""
        unsplit = getattr(getattr(self, '_stage_run', None),
                          'unsplit_surfaces', None)
        return unsplit() if unsplit is not None else {}

    # Plan 41 GN12: generate actions that need more than one Gmsh call ------ #
    def regenerate(self, entities, dim=3, halve=False, **_):
        """Redo *entities* and what depends on them, leaving the rest alone.

        Gmsh refuses to clear an entity that lies on the boundary of one that
        still has a mesh, so the entities above the ones named (their
        surfaces, then their volumes) are cleared with them; the rest of the
        mesh is kept and ``Mesh.MeshOnlyEmpty`` makes the generate skip it.
        """
        gmsh = self.gmsh
        if self._elements_split \
                and gmsh.option.getNumber(split_faces.SPLIT) == 2:
            # DP-8456. MEASURED: 59,552 cells for 3,980, and 96 inverted.
            answer = self.generate(dim, again=True, halve=halve)
            answer['cleared'] = [list(item) for item in entities]
            answer['remade'] = None
            answer['note'] = '; '.join(filter(None, (
                answer.get('note'), WHOLE_NOTE)))
            return answer
        chosen = {(int(d), int(t)) for d, t in entities}
        if int(dim) > 1 and getattr(getattr(
                self, '_stage_run', None), 'layer_columns', None):
            # DP-8787. A layer is extruded with the surfaces and the volume
            # in one go, so no part of it can be made alone. MEASURED: with
            # MeshOnlyEmpty its curves got their lines a second time (904 for
            # 864) and two thirds of the surfaces were made, or the volume
            # pass missed an extruded vertex. The passes of 2D and 3D do it.
            for pair in sorted(chosen):
                gmsh.model.getAdjacencies(*pair)    # refuses one not there
            answer = self.generate(dim, again=any(d < 2 for d, _ in chosen),
                                   halve=halve)
            answer.update(cleared=[list(item) for item in sorted(chosen)],
                          remade='surfaces', whole=True)
            return answer
        chosen.update(pair for pair in self._holed if pair[0] == 1)
        self._holed -= chosen
        for side, whole in self._unsplit().items():
            if (2, side) in chosen:
                # The second side of a split surface is meshed from the whole.
                chosen.discard((2, side))
                chosen.update((2, tag) for tag in whole)
        frontier = list(chosen)
        while frontier:
            d, t = frontier.pop()
            upward, _down = gmsh.model.getAdjacencies(d, t)
            for above in upward:
                key = (d + 1, int(above))
                if key not in chosen:
                    chosen.add(key)
                    frontier.append(key)
        ordered = sorted(chosen, key=lambda item: -item[0])
        clear_mesh(gmsh, ordered)
        previous = gmsh.option.getNumber('Mesh.MeshOnlyEmpty')
        gmsh.option.setNumber('Mesh.MeshOnlyEmpty', 1)
        started, whole = time.monotonic(), None
        try:
            # MEASURED (Gmsh 4.15.2, elbow): one generate(3) with
            # MeshOnlyEmpty after clearing a surface meshes nothing; each
            # dimension in turn does.
            run = getattr(self, '_stage_run', None)
            with left_out(gmsh, run):
                if int(dim) > 1:
                    whole = self._split_anew(chosen, run)       # DP-8453
                for step in range(3 if whole else max(
                        1, min(d for d, _ in chosen)), int(dim) + 1):
                    if step > 2 and halve:
                        cut_quadrangles(gmsh)                   # DP-8455
                    _note_read_surfaces(gmsh, step, run)
                    with hidden(gmsh, run), (
                            unsplit_surfaces(gmsh) if step < 3 else
                            contextlib.nullcontext()):
                        mesh(gmsh, step, run)
                    self._note_split(step)
                    if step == 2 and halve:
                        cut_quadrangles(gmsh)
        finally:
            gmsh.option.setNumber('Mesh.MeshOnlyEmpty', previous)
        self._split(dim)
        return {'cleared': [list(item) for item in ordered],
                'seconds': time.monotonic() - started,
                'note': '; '.join(filter(None, (
                    empty_faces.told(gmsh),                     # DP-8345
                    whole is False and UNSPLIT_NOTE,
                    whole == 'all' and ALL_AGAIN_NOTE))),
                'state': self.state()}

    def _triangles_left(self) -> bool:
        """DP-8530. Whether "all quads" is on and no surface was split."""
        gmsh = self.gmsh
        return gmsh.option.getNumber(split_faces.SPLIT) == 1 and {
            int(kind) for kind in gmsh.model.mesh.getElementTypes(2)} \
            in ({2}, {9})

    def _split_anew(self, chosen, run) -> bool | str | None:
        """DP-8453. The cleared surfaces made and split as the others were;
        None where nothing is split, False where that is not possible and
        'all' where a cleared curve took one pass over all of them. Such a
        pass was made before too: Gmsh empties every surface after it has
        made a curve, and then left them all as triangles."""
        gmsh = self.gmsh
        if gmsh.option.getNumber(split_faces.SPLIT) != 1:
            return None
        out = {pair[1] for pair in loose(gmsh, run) if pair[0] == 2}
        surfaces = [tag for d, tag in sorted(chosen) if d == 2
                    and tag not in out
                    and not len(gmsh.model.mesh.getElementTypes(2, tag))]
        if not surfaces:
            return None
        if any(not len(gmsh.model.mesh.getElementTypes(1, abs(int(tag))))
               for surface in surfaces for _dim, tag in gmsh.model.getBoundary(
                   [(2, surface)], combined=False, oriented=False)):
            again = set(meshed_facets(self))
            if any(gmsh.model.getType(2, tag) == 'Discrete surface'
                   and tag not in again
                   for _dim, tag in gmsh.model.getEntities(2)):
                return False        # read triangles, which are not made here
            # Gmsh makes no curve in a surface pass while others have nodes.
            split_faces.clear_all_but_points(gmsh)
            with hidden(gmsh, run):
                mesh(gmsh, 2, run)
            return 'all'
        return split_faces.remake(
            gmsh, surfaces, lambda step: mesh(gmsh, step, run))

    def renumber(self, method='RCMK', elements=True, **_):
        """Renumber the nodes with *method* (RCMK, Hilbert, Metis)."""
        gmsh = self.gmsh
        old, new = gmsh.model.mesh.computeRenumbering(method)
        if len(old):
            gmsh.model.mesh.renumberNodes(old, new)
        if elements:
            gmsh.model.mesh.renumberElements()
        return {'method': method, 'nodes': len(old)}

    def measure(self, dims=(2, 3), **_):
        """Element counts by type and min/avg/max of SICN, SIGE and gamma.

        DP-7216. MEASURED live (1.1.16 2018eeed, ERE-1, lane FA, duct,
        Generate step by step: All, then Partition into 2): the stage's
        Result read "session.measure: Exception: Unknown element 20294"
        (20326 on another run). Partitioning moves the elements into new
        partition entities and keeps the parent entities, and Gmsh's
        element-by-tag cache, which ``getElementQualities`` looks tags up
        in, still describes the mesh before the partition. The cache is
        rebuilt first, and an element listed under two entities (a parent
        and its partition) is counted and graded once.
        """
        gmsh = self.gmsh
        # A cache rebuild changes no model: it is not in the script export.
        rebuild = getattr(self.raw.model.mesh, 'rebuildElementCache', None)
        if callable(rebuild):
            rebuild(False)
        counts: dict = {}
        quality: dict = {}
        seen_types: dict = {}
        for dim in range(4):
            for d, entity in gmsh.model.getEntities(dim):
                types, tags, _nodes = gmsh.model.mesh.getElements(d, entity)
                for etype, element_tags in zip(types, tags):
                    seen = seen_types.setdefault(int(etype), set())
                    fresh = [int(t) for t in element_tags
                             if int(t) not in seen]
                    seen.update(fresh)
                    name = gmsh.model.mesh.getElementProperties(
                        int(etype))[0]
                    counts[name] = counts.get(name, 0) + len(fresh)
        why, turned = orders.unmeasured(seen_types), 0          # DP-4115
        between = 0
        for dim in dims:
            if why and int(dim) == 3:
                continue
            pools = {'minSICN': [], 'minSIGE': [], 'gamma': []}
            total = 0
            graded: set = set()
            folded = 0
            for d, entity in gmsh.model.getEntities(int(dim)):
                for element_tags in gmsh.model.mesh.getElements(d, entity)[1]:
                    fresh = [int(t) for t in element_tags
                             if int(t) not in graded]
                    if not fresh:
                        continue
                    graded.update(fresh)
                    chunk = np.asarray(fresh, dtype=np.uint64)
                    total += len(chunk)
                    for key, pool in pools.items():
                        pool.append(np.asarray(
                            gmsh.model.mesh.getElementQualities(
                                chunk.tolist(), key), dtype=np.float64))
                    if int(dim) == 2 and (pools['minSICN'][-1] <= 0).any() \
                            and gmsh.model.getType(d, entity) \
                            == 'Boundary layer surface' \
                            and len(gmsh.model.getAdjacencies(2, entity)[0]):
                        folded += int((pools['minSICN'][-1] <= 0).sum())
            if not total:
                continue
            quality[str(dim)] = {'elements': total}
            for key, pool in pools.items():
                values = np.concatenate(pool)
                quality[str(dim)][key] = {
                    'min': float(values.min()), 'avg': float(values.mean()),
                    'max': float(values.max())}
                if key == 'minSICN' and not why:
                    # DP-8350: of the cells, or of a mesh of surfaces alone
                    turned, between = int((values <= 0).sum()), folded
        return {'counts': counts, 'quality': quality,
                **({'inverted': turned} if turned else {}),
                **({'inverted_in_layers': between} if between else {}),
                **({'unmeasured': why} if why else {})}

    def analyse(self, dim=3, hiding=None, **_):
        """Run Gmsh's ``AnalyseMeshQuality`` plugin; min / avg / max per output.

        Plan 41 GN14 (P-02). The plugin computes three measures that
        ``getElementQualities`` does not name together: the Jacobian ratio
        (``minJ/maxJ``, Gmsh's distortion), the inverse gradient error (IGE) and
        the inverse condition number (ICN).  It writes them as element-data
        views; those are read back and removed again so the model carries no
        trace.  ``hiding`` sets the plugin's ``HidingThreshold`` (views then
        keep only the elements below it).
        """
        gmsh = self.gmsh
        name = 'AnalyseMeshQuality'
        for key, value in (('JacobianDeterminant', 1), ('IGEMeasure', 1),
                           ('ICNMeasure', 1), ('CreateView', 1),
                           ('Recompute', 1), ('DimensionOfElements', int(dim))):
            gmsh.plugin.setNumber(name, key, value)
        if hiding is not None:
            gmsh.plugin.setNumber(name, 'HidingThreshold', float(hiding))
            gmsh.plugin.setNumber(name, 'ThresholdGreater', 0)
        before = set(gmsh.view.getTags())
        gmsh.plugin.run(name)
        measures = {}
        for tag in [t for t in gmsh.view.getTags() if t not in before]:
            label = gmsh.view.option.getString(tag, 'Name')
            for suffix in (' 3D', ' 2D'):
                if label.endswith(suffix):
                    label = label[:-len(suffix)]
            _kind, element_tags, data, _time, _comp = gmsh.view.getModelData(
                tag, 0)
            values = (np.concatenate([np.asarray(x, dtype=np.float64).ravel()
                                      for x in data]) if len(data) else
                      np.zeros(0))
            if len(values):
                measures[label] = {
                    'min': float(values.min()), 'avg': float(values.mean()),
                    'max': float(values.max()), 'elements': int(len(values))}
            gmsh.view.remove(tag)
        return {'dim': int(dim), 'measures': measures}

    # Plan 41 GN20: Gmsh's plugins on the session ------------------------- #
    def plugin_run(self, name, numbers=None, strings=None, directory=None,
                   view=None, other_view=None, keep=True, **_):
        """Run a plugin; every view it made is written as ``.vtu`` and kept."""
        import plugin_session_v1 as plugins
        return plugins.run(self.gmsh, name, numbers or {}, strings or {},
                           directory, _write_vtk, view=view,
                           other_view=other_view, keep=keep)

    #: The same run, for plugins that change the mesh: the name is in
    #: ``_MUTATING_SESSION`` so the run is logged and replays after a crash.
    plugin_edit = plugin_run

    def plugin_views(self, **_):
        import plugin_session_v1 as plugins
        return plugins.listing(self.gmsh)

    def plugin_remove(self, tag=None, **_):
        import plugin_session_v1 as plugins
        return plugins.remove(self.gmsh, tag)

    def write(self, path, **_):
        write_named(self.gmsh, path)
        return {'path': path, 'bytes': os.path.getsize(path)}

    def write_surface(self, path, **_):
        """Write the mesh in hand, every element, as ASCII MSH 2.2 (Plan 48
        GM12, DP-4355): after Mesh 2D the file holds the surface mesh alone,
        which ``surface_deviation`` measures straight away. The session's own
        options are put back; the model and the op log are untouched."""
        option = self.gmsh.option
        names = ('Mesh.SaveAll', 'Mesh.MshFileVersion', 'Mesh.Binary')
        before = {name: option.getNumber(name) for name in names}
        try:
            option.setNumber('Mesh.SaveAll', 1)
            option.setNumber('Mesh.MshFileVersion', 2.2)
            option.setNumber('Mesh.Binary', 0)
            self.gmsh.write(path)
        finally:
            for name, value in before.items():
                option.setNumber(name, value)
        return {'path': path, 'bytes': os.path.getsize(path)}

    # Plan 41 GN15: save the session mesh in any format, read it back ------- #
    def export_facts(self, **_):
        """Order, element families, partitions and counts of the mesh in hand."""
        import export_session_v1 as exporter
        return exporter.facts(self.gmsh)

    def open_faces(self, **_):
        """DP-8925. The faces inside the volume that fit no other face."""
        import export_session_v1 as exporter
        return exporter.open_faces(self.gmsh)

    def export(self, path, **kwargs):
        """Write the model to *path* with the given Gmsh options; verify it."""
        import export_session_v1 as exporter
        return exporter.export(self.gmsh, path, **kwargs)

    def replay(self, path=None, **_):
        """Run the op log on this session; the ops are not logged again.

        Plan 50 IP18 (DP-6323). A snapshot written after the last generate
        that still matches the log is restored first (the log up to it run
        without its mesh operations, the saved mesh put back), and only the
        operations after it are run; ``snapshot`` says whether it was used
        and, if not, why. ``replayed`` counts every operation of the log.
        """
        path = path or _log_path
        _truncate_calls()
        lines = session_snapshot_v1.read_log_lines(path)
        start, snapshot = session_snapshot_v1.restore(
            self, sys.modules[__name__], lines,
            gmsh_startup_v1.absolute(path, _origin) if path else None)
        session_snapshot_v1.play(
            self, sys.modules[__name__],
            [json.loads(line) for line in lines[start:]])
        return {'replayed': len(lines), 'snapshot': snapshot}

    def _entity_extent(self, dim, tag):
        """The bounding box of an entity, also of one with no CAD extent.

        The built-in kernel's boundary-layer curves and surfaces
        (``geo.extrudeBoundaryLayer``) have no geometry of their own, and
        ``getBoundingBox`` raises "Empty bounding box" for them; their mesh
        nodes stand in, else their boundary points, so a model with layers
        does not take the whole entity table down (DP-5709).
        """
        gmsh = self.raw
        try:
            return gmsh.model.getBoundingBox(dim, tag)
        except Exception:                                # noqa: BLE001
            pass
        xyz = []
        try:
            _nodes, coords, _p = gmsh.model.mesh.getNodes(
                dim, tag, includeBoundary=True)
            xyz = [coords[i:i + 3] for i in range(0, len(coords), 3)]
        except Exception:                                # noqa: BLE001
            pass
        if not xyz:
            try:
                points = [(0, tag)] if dim == 0 else [
                    e for e in gmsh.model.getBoundary(
                        [(dim, tag)], combined=False, oriented=False,
                        recursive=True) if e[0] == 0]
            except Exception:                            # noqa: BLE001
                points = []
            for _d, t in points:
                try:
                    xyz.append(gmsh.model.getValue(0, abs(int(t)), []))
                except Exception:                        # noqa: BLE001
                    pass
        if not xyz:
            return [0.0] * 6
        return ([min(p[i] for p in xyz) for i in range(3)]
                + [max(p[i] for p in xyz) for i in range(3)])

    def _shown_name(self, dim, tag) -> str:
        """DP-8534. The name of an entity as a person knows it.

        Gmsh keeps the whole path of a STEP label, and what the writer calls
        itself where nobody gave a name: a label over the body read "V1
        Shapes/Open CASCADE STEP translator 7.9 1". An imported body the file
        gives no name has the one the messages of the run use.
        """
        name = str(self.gmsh.model.getEntityName(dim, tag) or '')
        if name.startswith('Shapes/'):
            name = name.rpartition('/')[2]
        if name.casefold().startswith('open cascade'):
            name = ''
        run = getattr(self, '_stage_run', None)
        if dim == 3 and not name and run is not None:
            identity = next(
                (known for known, record in run.entity_tags.items()
                 if record.get('kind') == 'volume'
                 and int(tag) in record['tags']), None)
            name = run._body_label(identity) if identity else ''
        return name

    def entities(self, **_):
        """Every entity of the model for picking (Plan 41 GN4).

        Per entity: dimension, tag, name, physical group tags, the centre of
        its bounding box, and for a point its coordinates; ``up`` lists the
        entities of the next dimension it bounds (a surface lists the volumes
        around it, which is how a click on a face picks the volume).
        """
        gmsh = self.gmsh
        groups = {}
        for dim, ptag in gmsh.model.getPhysicalGroups():
            for entity in gmsh.model.getEntitiesForPhysicalGroup(dim, ptag):
                groups.setdefault((dim, int(entity)), []).append(int(ptag))
        rows = []
        for dim, tag in gmsh.model.getEntities():
            extent = self._entity_extent(dim, tag)
            row = {'dim': int(dim), 'tag': int(tag),
                   'name': self._shown_name(dim, tag),
                   'physical': groups.get((dim, int(tag)), []),
                   'centre': [(extent[i] + extent[i + 3]) / 2.0
                              for i in range(3)],
                   'bbox': [float(v) for v in extent]}
            if dim == 0:
                row['xyz'] = [float(v) for v in
                              gmsh.model.getValue(0, tag, [])]
            if dim < 3:
                try:
                    up, _down = gmsh.model.getAdjacencies(dim, tag)
                except Exception:
                    up = []
                row['up'] = [int(v) for v in up]
                if dim == 1 and len(up) == 1:
                    # DP-9114: a boundary curve of a 2D section is told by
                    # where it is and how long it is.
                    row.update(curve_place(gmsh, tag))
            rows.append(row)
        return {'entities': rows}

    def physical_groups(self, **_):
        """Every physical group: dimension, tag, name, member entity tags.

        Those are the numbers from before the boundary layers, which a person
        picks and a run names its patches by (DP-8133)."""
        gmsh, run = self.gmsh, getattr(self, '_stage_run', None)
        groups = []
        for dim, tag in gmsh.model.getPhysicalGroups():
            held = [int(e) for e in
                    gmsh.model.getEntitiesForPhysicalGroup(dim, tag)]
            groups.append({
                'dim': int(dim), 'tag': int(tag),
                'name': gmsh.model.getPhysicalName(dim, tag),
                'entities': held if run is None else
                run.entities_drawn(int(dim), held)})
        return {'groups': groups}

    def coherence(self, **_):
        """Geometry > Coherence: remove duplicate entities (Gmsh's button).

        Parts that go into each other are cut there as well, and then there
        are more entities after it: none were removed (DP-8376)."""
        gmsh = self.gmsh
        before = {str(d): len(gmsh.model.getEntities(d)) for d in range(4)}
        with self._runtime('geometry_build_v1').numbers_of_their_own(gmsh):
            gmsh.model.occ.synchronize()                   # DP-8476
            gmsh.model.occ.removeAllDuplicates()
            gmsh.model.occ.synchronize()
        after = {str(d): len(gmsh.model.getEntities(d)) for d in range(4)}
        return {'before': before, 'after': after,
                'removed': {k: max(0, before[k] - after[k])
                            for k in before}}

    # Plan 41 GN19: scripts, the macro console, ONELAB parameters ----------- #
    def script(self, code, reads_only=False, keep_shapes=False, **_):
        """Run a Python script on the live model (T-08, Q5).

        The script sees ``gmsh`` (the recorded module).  What it does is in
        the op log (it replays) and, call by call, in the script export.
        *reads_only* (DP-8329): one that changes the model is refused at its
        first change, and one that reads is kept nowhere. *keep_shapes*: one
        that changes the shapes is, at its first change of them.
        """
        namespace = {'gmsh': self.raw if reads_only else self.gmsh,
                     '__name__': '__foammesh_script__'}
        current = self.gmsh.model.getCurrent()
        library = getattr(getattr(self, 'raw', None), 'lib', None)
        watched = script_guard_v1.Watched(library, reads_only, keep_shapes)
        if library is not None:
            self.raw.lib = watched
        else:
            watched.changed = watched.shaped = True      # it cannot be told: as a change
            watched.check()
        outlives.note_text(str(code))
        ended = False
        try:
            exec(compile(str(code), '<script>', 'exec'), namespace)
            watched.check()
            ended = True
        finally:
            self.left_half = watched.changed and not (ended or reads_only)
            self.left_shaped = watched.shaped
            if library is not None:
                self.raw.lib = library
            print(flush=True)     # a last line printed without its end
            # DP-7900. The script can have a gmsh of its own.
            if 'setCompound' in str(code):
                note_compound(self.gmsh, 2)
            if 'setAlgorithm' in str(code):
                note_algorithm(self.gmsh, 2, 7)             # DP-8362
            if 'setRecombine' in str(code):
                note_recombine(self.gmsh, 2)                # DP-8338
            if self.gmsh.model.getCurrent() != current:
                self._model_gone()
        return {'changed': watched.changed, 'shaped': watched.shaped,
                'entities': [len(self.gmsh.model.getEntities(d))
                             for d in range(4)]}

    def geo_lines(self, text, reads_only=False, keep_shapes=False, **_):
        """Run Gmsh script (``.geo``) lines on the live model (T-08)."""
        changed = script_guard_v1.geo_changes(text)
        if changed and reads_only:
            raise script_guard_v1.ScriptChangesModel()
        if keep_shapes and script_guard_v1.geo_changes(text, shapes=True):
            raise script_guard_v1.ScriptChangesShapes()
        base = os.path.dirname(_log_path) if _log_path else None
        if not base:
            import tempfile
            base = tempfile.gettempdir()
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, 'geo_lines.geo')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(str(text))
        current = self.gmsh.model.getCurrent()
        try:
            gmsh_startup_v1.read_file(self.raw, path)
        except RuntimeError as error:
            self.left_half = changed
            self.left_shaped = script_guard_v1.geo_changes(text, shapes=True)
            raise ValueError(f'{error}. The lines Gmsh could read were run.'
                             ) from error
        finally:
            if self.gmsh.model.getCurrent() != current:
                self._model_gone()
        if not reads_only:
            _write_calls(json.dumps({'f': '#geo', 'a': [str(text)], 'k': {}}))
        return {'changed': changed,
                'shaped': script_guard_v1.geo_changes(text, shapes=True),
                'entities': [len(self.gmsh.model.getEntities(d))
                             for d in range(4)]}

    def onelab_parameters(self, **_):
        """The ONELAB parameters of the script last opened (S-01)."""
        raw = self.raw.onelab.get()
        try:
            tree = json.loads(raw) if raw else {}
        except ValueError:
            tree = {}
        rows = []
        for item in (tree.get('onelab', {}) or {}).get('parameters', []):
            if item.get('type') not in ('number', 'string'):
                continue
            name = item.get('name', '')
            # ONELAB/ is the client's own: its Button names the next command.
            if name.startswith(('Gmsh/', '0Modules/', 'ONELAB/')):
                continue
            rows.append({
                'name': name, 'type': item['type'],
                'values': item.get('values', item.get('value', [])),
                'min': item.get('min'), 'max': item.get('max'),
                'step': item.get('step'),
                'choices': item.get('choices', []),
                'labels': item.get('valueLabels', {}),
                'label': item.get('label', ''),
                'readOnly': bool(item.get('readOnly', False))})
        return {'parameters': rows}

    def onelab_run(self, path, values=None, text=None, **_):
        """Set ONELAB parameters, then run the script again (S-01).

        Gmsh's own GUI does the same: the values go into the ONELAB database,
        the model is cleared and the script is read again, so
        ``DefineConstant`` takes them.
        """
        for name, value in dict(values or {}).items():
            if isinstance(value, str):
                self.gmsh.onelab.setString(name, [value])
            else:
                self.gmsh.onelab.setNumber(name, [float(value)])
        result = self.open(path, 'open', text=text, keep_values=True)
        result['parameters'] = self.onelab_parameters()['parameters']
        return result

    # Plan 41 GN5: File > Open / Merge, Reclassify, Create topology/geometry -- #
    def _importer(self):
        try:
            import import_v1 as importer
        except ImportError:                              # pragma: no cover
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import import_v1 as importer
        return importer

    def _imported_call(self, name, *args, **kwargs):
        importer = self._importer()
        try:
            return getattr(importer, name)(self.gmsh, *args, **kwargs)
        except importer.ImportError_ as error:
            raise ValueError(str(error)) from error

    def open(self, path, mode='open', text=None, keep_values=False,
             **options):
        """File > Open (replace the model) or File > Merge (add to it).

        Plan 48 DP-4050 / DP-4051. A reader ``open_file`` does not list (.nas,
        .neu, .p3d, .diff, .wrl, .vrml, .iv, .geom, .mmed, .rmed, .vis, and
        .dat, which is not refused) and a ``.gz`` of any format go to
        ``read_file`` (``OpenRequest.operation``).

        DP-7822. *text* is what FoamMesh's own script held when it was
        opened: the op log keeps it, because the next reload writes other
        text into the same file. *keep_values*: the ONELAB values set before
        stay in force; without it the values are those of the script.
        """
        self.opened_text = None
        if mode == 'open' and _own_script(path):
            if text is None:
                with open(path, encoding='utf-8') as handle:
                    text = handle.read()
            else:
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write(text)
            self.opened_text = text
            if not keep_values:
                for row in self.onelab_parameters()['parameters']:
                    self.gmsh.onelab.clear(row['name'])
        lowered = str(path).lower()
        if lowered.endswith('.gz') and not lowered.endswith('.nii.gz'):
            return self.read_file(path, mode)
        extension = os.path.splitext(lowered)[1]
        if extension in self._reader_only_extensions():
            return self.read_file(path, mode)
        result = self._imported_call('open_file', path, mode, **options)
        applied = (result.get('applied') or {}).get('unit')
        if applied is not None and (mode == 'open'
                                    or self.model_unit is None):
            self.model_unit = applied
        elif mode == 'open':
            self.model_unit = None
        return result

    def _reader_only_extensions(self):
        """Extensions ``read_file`` takes that ``open_file`` does not list."""
        try:
            import session_readers_v1 as readers
        except ImportError:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import session_readers_v1 as readers
        return set(readers.READERS) - set(self._importer().KINDS)

    def prime_unit(self, **_):
        """Plan 48 DP-4001. Prime the OCC reader so ``Geometry.OCCTargetUnit``
        can be set before an IGES is read (no empty-file trick)."""
        return self._imported_call('prime_unit')

    def reclassify(self, **options):
        """Mesh > Reclassify 2D (every ``classifySurfaces`` argument)."""
        return self._imported_call('reclassify', **options)

    def create_topology(self, **options):
        return self._imported_call('create_topology', **options)

    def create_geometry(self, **options):
        return self._imported_call('create_geometry', **options)

    def remesh_surfaces(self, **options):
        return self._imported_call('remesh_surfaces', **options)

    def build(self, kind, **params):
        """Plan 41 GN3: one Geometry-module operation (see geometry_build_v1).

        The result lists the entities it created; ``state`` is the entity
        count after the operation, so the caller can show what changed.
        """
        try:
            import geometry_build_v1 as builder
        except ImportError:                              # pragma: no cover
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import geometry_build_v1 as builder
        # DP-5602: synchronize re-reads every OpenCASCADE face, and one of an
        # imported model (the kept pipe's surface 5) logs "Could not fix wire";
        # the native window prints it and adds the box, the API (AbortOnError
        # 2) threw it and lost the step. Run the step as the window does; an
        # operation that really fails still throws, and Gmsh's error is shown.
        gmsh = self.gmsh
        # DP-5716. The stage run's names and scopes follow the build, as the
        # batch run's do at its ``geometry`` hook (runner_parts.geometry).
        run = self._build_follower()
        snapshot = (run.build_snapshot(builder.shaped_faces(
                        gmsh, kind, params))                # DP-8324
                    if run is not None and getattr(run, 'gmsh', None) is gmsh
                    and hasattr(run, 'build_snapshot') else None)
        abort = gmsh.option.getNumber('General.AbortOnError')
        last = _gmsh_last_error(gmsh)
        gmsh.option.setNumber('General.AbortOnError', 0)
        # DP-7139: the entities the step names, by their boxes, measured
        # before it runs; the request loop logs them with the step.
        operands = (params.get('operands')
                    or builder.operand_boxes(gmsh, params))
        own = builder.is_own(gmsh, kind, params)                  # DP-9505
        try:
            result = builder.apply(gmsh, kind, params)
        except builder.BuildError as error:
            if getattr(error, 'emptied', False):
                self._put_back()                               # DP-9445
            raise ValueError(str(error)) from error
        finally:
            gmsh.option.setNumber('General.AbortOnError', abort)
        if snapshot is not None:
            followed = run.follow_geometry_build(snapshot, kinds=[kind])
            if followed:
                result['followed'] = followed
            if run is self._build_run:
                self._build_run_on = self._shapes()
        error = _gmsh_last_error(gmsh)
        if error and error != last:
            result['gmsh_error'] = error
        result['entities'] = {str(d): len(gmsh.model.getEntities(d))
                              for d in range(4)}
        if operands:
            result['operands'] = operands
        result['own'] = own
        return result

    # Plan 41 GN6: the size fields the user made -------------------------- #
    def _native(self):
        try:
            import native_fields_v1 as native
        except ImportError:                              # pragma: no cover
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import native_fields_v1 as native
        return native

    def fields(self, nodes, combiner='min', **_):
        """Replace the fields built earlier with *nodes* and make them the
        background (``native_fields_v1.build``).  An empty list only removes.

        While the automatic size field is active (``size_field``) it is one
        more input of the combiner (Plan 41 GN25).
        """
        native = self._native()
        previous = getattr(self, '_native_tags', [])
        native.remove(self.gmsh, previous)
        self._native_tags = []
        self._user_background = []
        self._user_aniso = False
        self._user_combiner = combiner
        if not nodes:
            chosen = self._compose_background()
            return {'tags': {}, 'background': chosen, 'applied': []}
        try:
            built = native.build(self.gmsh, nodes)
        except native.BuildError as error:
            raise ValueError(str(error)) from error
        self._native_tags = list(built['tags'].values())
        carried = self._carry_new_fields(self._native_tags, built)
        for tag in built['layer']:
            self.gmsh.model.mesh.field.setAsBoundaryLayer(tag)
        self._user_background = list(built['background'])
        self._user_aniso = bool(built['anisotropic'])
        chosen = self._compose_background()
        return {**carried, 'tags': built['tags'], 'background': chosen,
                'applied': [[a, b, str(c), str(d)] for a, b, c, d
                            in built['applied']]}

    def _compose_background(self):
        """The one background: the user's fields and the automatic field,
        combined as the user chose (``Min`` by default)."""
        native = self._native()
        old = getattr(self, '_combiner_tag', None)
        if old is not None:
            native.remove(self.gmsh, [old])
            self._combiner_tag = None
        native.remove(self.gmsh, getattr(self, '_growth_tags', []))
        self._growth_tags = []
        self._sizes_as_fields()
        tags = list(getattr(self, '_user_background', []))
        # Plan 48 RR: the per-volume sizes of the volume controls, which the
        # batch run assembles into the same background.
        tags.extend(getattr(self, '_stage_background', []))
        tags.extend(row[0] for row in self._held_sizes)
        auto = getattr(self, '_auto', None)
        own = auto['field'] if auto is not None else None
        aniso, limit = getattr(self, '_user_aniso', False), None
        if getattr(self, '_growth', None):
            # DP-7715: cells grow from the bodies to the outer domain.
            made = native.outer_domain(self.gmsh, self._growth, own)
            self._growth_tags = made['made']
            own, limit = made['automatic'], made['limit']
        if own is not None:
            tags.append(own)
        if limit is not None and (aniso or not tags):
            tags.append(limit)
            limit = None
        combiner = getattr(self, '_user_combiner', 'min')
        if str(combiner).lower() == 'max' and len(tags) > 1 and not aniso:
            # DP-9484, as the batch run combines them.
            sizes = dict(getattr(self._stage_run, 'field_sizes', {}))
            sizes.update({row[0]: row[1:3] for row in self._held_sizes})
            chosen, made = native.largest_that_speaks(
                self.gmsh, [(tag, *sizes.get(tag, (None, None)))
                            for tag in tags], self._target_size())
            self._growth_tags.extend(tag for tag in made if tag != chosen)
            native.set_background(self.gmsh, [chosen])
        else:
            chosen = native.set_background(
                self.gmsh, tags, combiner=combiner, anisotropic=aniso)
        if limit is not None:
            # Whichever way the fields combine, none is larger than this.
            if chosen not in tags:
                self._growth_tags.append(chosen)
            chosen = native.set_background(self.gmsh, [chosen, limit])
        if chosen is not None and chosen not in tags:
            self._combiner_tag = chosen
        return chosen

    #: DP-9481. ``(field, size, size outside, distance field)`` of the sizes
    #: on curves and at points, and what they were made from.
    _held_sizes: list = []
    _held_key = None

    def _target_size(self) -> float:
        growth = getattr(self, '_growth', None) or {}
        return float(growth.get('near')
                     or self.raw.option.getNumber('Mesh.MeshSizeMax'))

    def _sizes_as_fields(self) -> None:
        """DP-9481. While the automatic size field holds off the sizes at
        points, those set on curves and at points are fields beside it, as in
        the batch run (``GmshRun.apply_held_sizes``)."""
        auto, key = getattr(self, '_auto', None), None
        if auto is not None and auto.get('field') is not None:
            largest = self.raw.option.getNumber('Mesh.MeshSizeMax')
            if not 0 < largest < 1e21:
                largest = auto['sizeMax']
            key = (largest, *(
                {int(tag): float(size) for tag, size in sizes.items()
                 if size < largest} for sizes in (
                     getattr(self._stage_run, 'sized_curves', {}),
                     getattr(self, '_point_asked', {}))))
            if not (key[1] or key[2]):
                key = None
        if key == self._held_key:
            return
        native = self._native()
        native.remove(self.gmsh, [
            tag for row in self._held_sizes for tag in (row[0], row[3])])
        self._held_sizes, self._held_key = [], key
        if key is None:
            return
        self._held_sizes = native.sizes_as_fields(
            self.gmsh, key[1], key[2], key[0])
        self._carry_new_fields(
            [tag for row in self._held_sizes for tag in (row[0], row[3])])

    def table_sizes(self, plan=None, **_):
        """DP-8083. The job's ``sizeFields`` (the size rows and the sizes on
        surfaces) on the model, in place of the ones set before.

        The batch runner's own ``apply_size_fields`` makes them, on the run
        the stages play on, so a row means here what it means there.
        """
        field = self.gmsh.model.mesh.field
        old = set(getattr(self, '_size_tags', ()))
        self._native().remove(self.gmsh, sorted(old))
        self._size_tags = []
        self._stage_background = [
            tag for tag in self._stage_background if tag not in old]
        run = self._stage_run or self._stage_new({'intent': {}})
        run.background_fields = [
            tag for tag in run.background_fields if tag not in old]
        run.intent = dict(run.intent, sizeFields=dict(plan or {}))
        before = {int(tag) for tag in field.list()}
        try:
            self._runner().GmshRun.apply_size_fields(run)
        finally:
            self._size_tags = sorted(
                {int(tag) for tag in field.list()} - before)
            self._carry_new_fields(self._size_tags)
            self._stage_background = [
                *self._stage_background,
                *(tag for tag in run.background_fields
                  if tag not in self._stage_background)]
            self._compose_background()
        return self._stage_report(run)

    def domain_growth(self, growth=None, **_):
        """DP-7715. Let cells grow to the outer domain, or stop that."""
        self._growth = dict(growth or {})
        return {'background': self._compose_background(),
                'growth': dict(self._growth)}

    def _sizefield(self):
        try:
            import sizefield_consumer_v1 as consumer
        except ImportError:                              # pragma: no cover
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import sizefield_consumer_v1 as consumer
        return consumer

    def size_field(self, directory, octree=False, **_):
        """Plan 41 GN25 (S5): make the field in *directory* (the arrays of
        ``foammesh-sizefield``) a background size field, replacing any made
        before.  ``Mesh.MeshSizeExtendFromBoundary``, ``MeshSizeFromPoints``
        and ``MeshSizeFromCurvature`` are held at 0 until ``size_field_off``.
        """
        consumer = self._sizefield()
        previous = getattr(self, '_auto', None)
        held = None
        if previous and not previous.get('lifted'):
            held = previous['held']
        if previous:
            self._note_automatic(previous, False)
            consumer.remove(self.raw, previous)
            self._auto = None
        try:
            built = consumer.build(self.raw, directory, octree=bool(octree))
        except consumer.FieldError as error:
            if previous:
                consumer.release(self.raw, held or {})
                self._note_options(held or {})
                self._compose_background()
            raise ValueError(str(error)) from error
        built['held'] = consumer.hold(self.raw, held)
        self._auto = built
        self._note_automatic(built, True, directory)
        self._note_options(built['held'])
        chosen = self._compose_background()
        return {k: v for k, v in built.items() if k != 'held'} | {
            'background': chosen,
            'held': {name: 0.0 for name in built['held']},
            'was': dict(built['held'])}

    def size_field_hold(self, on=True, **_):
        """DP-9480. Give the three options back for a moment (``on=False``),
        so that a change on a page writes what they come back to, and hold
        them at 0 again. Nothing happens without an automatic field."""
        auto = getattr(self, '_auto', None)
        if auto is None:
            return {'active': False}
        consumer = self._sizefield()
        auto['lifted'] = not on
        if on:
            auto['held'] = consumer.hold(self.raw)
        else:
            consumer.release(self.raw, auto['held'])
        self._note_options(auto['held'])
        return {'active': bool(on), 'was': dict(auto['held'])}

    def _note_options(self, names) -> None:
        """DP-9482. The options held at 0, or given back, for the script:
        they are set past the calls it is made of."""
        for name in names:
            _write_calls(json.dumps({
                'f': 'option.setNumber', 'k': {},
                'a': [name, self.raw.option.getNumber(name)]}))

    def _note_automatic(self, built, on, directory='') -> None:
        """DP-9482. The automatic size field for the script: the field, the
        search tree over it, and the folder of its arrays."""
        fields = [built.get(key) for key in ('postView', 'octree')]
        if fields[0] is not None:
            _write_calls(json.dumps({
                'f': '#size_field', 'k': {}, 'a': [
                    *fields, str(directory).rstrip('/') if on else '']}))

    def size_field_off(self, **_):
        """Remove the automatic field and give the three options back."""
        consumer = self._sizefield()
        auto = getattr(self, '_auto', None)
        if auto is None:
            return {'active': False, 'restored': {}}
        self._note_automatic(auto, False)
        consumer.remove(self.raw, auto)
        restored = consumer.release(
            self.raw, {} if auto.get('lifted') else auto['held'])
        self._note_options(restored)
        self._auto = None
        chosen = self._compose_background()
        return {'active': False, 'restored': restored, 'background': chosen}

    def point_sizes(self, rows, **_):
        """Plan 41 GN7 (M-01). Replace the sizes at points with *rows*.

        The points sized before are reset, the rows are set with
        ``mesh.setSize`` and read back with ``mesh.getSizes``, and
        ``Mesh.MeshSizeFromPoints`` is switched on (Gmsh ignores point sizes
        otherwise). ``was`` says what it was.
        """
        try:
            import point_sizes_v1 as points
        except ImportError:                              # pragma: no cover
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import point_sizes_v1 as points
        result = points.apply(self.gmsh, rows,
                              previous=getattr(self, '_point_tags', []))
        self._point_tags = list(result['tags'])
        result['fromPoints'] = None
        if result['applied']:
            was, now = points.switch_on_point_sizes(self.gmsh)
            auto = getattr(self, '_auto', None)
            if auto is not None:
                # held by the automatic field: remember the user's 1, keep 0
                auto['held']['Mesh.MeshSizeFromPoints'] = now
                self.raw.option.setNumber('Mesh.MeshSizeFromPoints', 0.0)
                self._note_options(['Mesh.MeshSizeFromPoints'])
                now = 0.0
            result['fromPoints'] = {'was': was, 'now': now}
        self._point_asked = {int(item['tag']): float(item['requested'])
                             for item in result['applied']}
        if getattr(self, '_auto', None) is not None:
            self._compose_background()
        return result

    def field_preview(self, dim=2, limit=20000, seed=1, **_):
        """Sizes the background field gives, sampled where Gmsh asks for one.

        The preview meshes the curves (and surfaces) with the field alone and
        clears them again. A model with a mesh keeps it: the field is read at
        its nodes (DP-8341), but for one with directions, which is refused.
        """
        native = self._native()
        if native.mesh_exists(self.gmsh):
            result = native.on_mesh(self.raw, self._compose_background(),
                                    dim=int(dim), limit=int(limit),
                                    seed=int(seed))
            if result is None:
                raise ValueError('mesh_exists: delete the mesh first; the '
                                 'preview meshes the model with the field '
                                 'alone')
            return result
        # DP-7726: what only shows the model is not in its script.
        return native.preview(self.raw, dim=int(dim), limit=int(limit),
                              seed=int(seed))

    def handover(self, directory, mesh=True, geometry=True, dims=None,
                 quality=False, surfaces=False, **_):
        gmsh = self.gmsh
        os.makedirs(directory, exist_ok=True)
        written = {}
        meshed = _mesh_dims(gmsh)
        if mesh and meshed:
            use = [int(d) for d in dims] if dims else [meshed[0]]
            if surfaces and not dims and meshed[0] == 3 and 2 in meshed:
                use = [3, 2]
            coords, cells, arrays = _collect(gmsh, use, quality=bool(quality))
            if cells is not None:
                path = os.path.join(directory, 'mesh.vtu')
                node_tags = arrays.pop('__nodeTags')
                _write_vtk(path, 'vtu', points=coords, cells=cells,
                           cell_data=arrays,
                           point_data={'gmshNodeTag': node_tags,
                                       **_node_owners(gmsh, node_tags)})
                names = {f'{dim}:{tag}': gmsh.model.getPhysicalName(dim, tag)
                         for dim, tag in gmsh.model.getPhysicalGroups()}
                with open(os.path.join(directory, 'mesh.names.json'), 'w',
                          encoding='utf-8') as handle:
                    note = {'physical': names, 'dims': use,
                            'inner': self._inner_faces()}
                    scale = _metres_per_unit(self.model_unit)
                    if scale is not None:
                        note['metres_per_unit'] = scale
                    json.dump(note, handle)
                written['mesh'] = {'path': path, 'cells': len(cells[2]),
                                   'dims': use, 'arrays': sorted(arrays)}
        if geometry:
            written['geometry'] = self._geometry(directory)
        return written

    def _inner_faces(self) -> list:
        """DP-8549. The surfaces inside the model that are no patch: those of
        the layer stack, and one between two bodies that has no name. A run
        writes only what has a group. MEASURED on a cone with layers: 9
        surfaces were drawn and measured as walls, and it has 3."""
        if 'groups' not in (getattr(self, '_stage_applied', None) or ()):
            return []                       # no groups were made: all is shown
        model = self.gmsh.model
        grouped, inner = _physical_by_entity(self.gmsh), []
        # by the volumes: one names the layer face at the seam of a round
        # wall twice, and the face names that volume once
        sides = collections.Counter(
            int(face) for _dim, tag in model.getEntities(3)
            for face in model.getAdjacencies(3, tag)[1])
        for _dim, tag in model.getEntities(2):
            tag = int(tag)
            if (2, tag) in grouped:
                continue
            dim, whole = model.getParent(2, tag)        # of a partition
            whole = int(whole) if dim == 2 else tag
            if (2, whole) not in grouped and (
                    dim == 3 or sides[whole] > 1):
                inner.append(tag)
        return inner

    def reference_surface(self, directory, per_circle=120.0, **_):
        """The model's CAD surface, tessellated finely, for the deviation tool.

        Plan 42 SG2 (D13). The mesh in the session is left as it is: the
        geometry is written to a BREP, read into a second model, meshed there
        with the chordal error of ``per_circle`` elements around a circle and
        removed again. ``reference.vtp`` holds the triangles only.

        DP-8548. Made once for a geometry: the BREP says whether it is still
        the same one. DP-8549. With layers grown, that of the walls they were
        grown on.
        """
        gmsh = self.raw
        os.makedirs(directory, exist_ok=True)
        brep = os.path.join(directory, 'reference.brep')
        path = os.path.join(directory, 'reference.vtp')
        if not self._cad_now(brep):
            raise ValueError('a part of the model has no CAD surface that '
                             'could be written')
        with open(brep, 'rb') as handle:
            key = (hashlib.sha256(handle.read()).hexdigest(),
                   float(per_circle), gmsh.option.getNumber(reference.LEAST))
        if getattr(self, '_reference', (None,))[0] != key:
            self._reference = key, self._fine_surface(brep, float(per_circle))
        made = self._reference[1]
        if made is None:
            return {'path': None, 'cells': 0}
        coords, conn, offs = made
        _write_vtk(path, 'vtp', points=coords, cell_data={},
                   lines=(np.zeros(0, np.int64), np.zeros(0, np.int64)),
                   polys=(conn, offs))
        return {'path': path, 'cells': int(len(offs)),
                'metres_per_unit': _metres_per_unit(self.model_unit)}

    def _fine_surface(self, brep, per_circle):
        """``(points, corners, offsets)`` of the surface in *brep*."""
        gmsh = self.raw
        current = gmsh.model.getCurrent()
        try:
            gmsh.model.add('foammesh_reference')
            gmsh.model.occ.importShapes(brep)
            gmsh.model.occ.synchronize()
            with reference.fine(gmsh, per_circle):
                draw(gmsh)
            coords, cells, _arrays = _collect(gmsh, [2], quality=False)
        finally:
            gmsh.model.remove()
            gmsh.model.setCurrent(current)
        return None if cells is None else (coords, *cells[:2])

    @staticmethod
    @contextlib.contextmanager
    def _drawing_sizes(gmsh):
        """The sizes the CAD is drawn with, and those of the person after."""
        saved = {}
        low, high = gmsh.model.getBoundingBox(-1, -1)[:3], \
            gmsh.model.getBoundingBox(-1, -1)[3:]
        diagonal = float(np.linalg.norm(np.subtract(high, low))) or 1.0
        try:
            # DP-5732: no curvature sizing here. On a Built-in model a
            # degenerate spline (a straight edge kept as a NURBS) gives Gmsh's
            # curvature sizing no end, and every hand-over waited minutes.
            # Circles and curves get their points from Gmsh's minimums.
            for name, value in (('Mesh.MeshSizeMax', diagonal / 20.0),
                                ('Mesh.MeshSizeFromCurvature', 0.0),
                                ('Mesh.MinimumCirclePoints', 24.0),
                                ('Mesh.MinimumCurvePoints', 8.0)):
                saved[name] = gmsh.option.getNumber(name)
                gmsh.option.setNumber(name, value)
            yield
        finally:
            for name, value in saved.items():
                gmsh.option.setNumber(name, value)

    def _geometry(self, directory):
        """CAD display polydata with the entity dimension and tag per cell.

        DP-7726. The surface pass that draws the CAD is not in the script of
        the model: the ``.geo`` kept that mesh, at another size.
        """
        gmsh = self.raw
        temporary = not _mesh_dims(gmsh)
        with self._drawing_sizes(gmsh):
            try:                # DP-8506: nothing stays of one that failed
                if temporary:
                    draw(gmsh)
                coords, cells, arrays = _collect(gmsh, [1, 2], quality=False)
            finally:
                if temporary:
                    empty_mesh(gmsh)
            if not temporary:
                # DP-8476: a body without a mesh beside one that has it
                more = unmeshed_bodies.picture(gmsh, draw, lambda copy: (
                    _collect(copy, [1, 2], quality=False)))
                if more:
                    groups = _physical_by_entity(gmsh)
                    for _points, _cells, found in more:
                        found['gmshPhysical'] = np.array(
                            [groups.get((int(dim), int(tag)), 0)
                             for dim, tag in zip(found['gmshEntityDim'],
                                                 found['gmshEntityTag'])],
                            dtype=np.int32)
                    coords, cells, arrays = unmeshed_bodies.joined(
                        ([] if cells is None else [(coords, cells, arrays)])
                        + more)
        if cells is None:
            return {'path': None, 'cells': 0}
        conn, offs, types = cells
        starts = np.concatenate(([0], offs[:-1]))
        is_line = types == 3
        l_idx, p_idx = np.nonzero(is_line)[0], np.nonzero(~is_line)[0]

        def gather(idx):
            if not len(idx):
                return np.zeros(0, np.int64), np.zeros(0, np.int64)
            sizes = (offs - starts)[idx]
            parts = [conn[starts[i]:offs[i]] for i in idx]
            return np.concatenate(parts), np.cumsum(sizes)

        lines, polys = gather(l_idx), gather(p_idx)
        order = np.concatenate((l_idx, p_idx))
        data = {name: arrays[name][order] for name in (
            'gmshEntityDim', 'gmshEntityTag', 'gmshPhysical')}
        path = os.path.join(directory, 'geometry.vtp')
        _write_vtk(path, 'vtp', points=coords, cell_data=data,
                   lines=lines, polys=polys)
        return {'path': path, 'cells': len(order)}


_MEDIT_RETIRED = ("Medit (.mesh) export was retired in 1.1.4: Gmsh 4.15.2's "
                  'writer crashes; export .msh, .su2, VTK or polyMesh instead.')


def _partition_count(gmsh) -> int:
    count = getattr(gmsh.model, 'getNumberOfPartitions', None)
    return int(count()) if count is not None else 0


def _note_holes(session, entities) -> None:
    """DP-8326. Elements of *entities* were deleted by hand."""
    session._holed = getattr(session, '_holed', frozenset()) | {
        (int(d), int(t)) for d, t in entities if int(d) in (1, 2)}


def _log_failed(session, request) -> None:
    """DP-8800. What failed half way stays on the model, so it is in the log:
    a rebuild makes the same model, and what reads the log knows of it."""
    op, args = request['op'], request.get('args') or []
    kwargs = dict(request.get('kwargs') or {})
    if op in ('session.script', 'session.geo_lines') \
            and not session.left_shaped:
        kwargs['shaped'] = False
    _append_log(dict(request, kwargs=kwargs, failed=True))
    _write_failed(op, args, kwargs)


def _write_failed(op, args, kwargs) -> None:
    """A row for the script export, where the calls that did run are not
    written down one by one."""
    if op in ('session.geo_lines', 'session.open', 'session.read_file'):
        what = str(args[0] if args else kwargs.get(
            'text' if op == 'session.geo_lines' else 'path', ''))
        _write_calls(json.dumps({'f': '#failed', 'a': [what[:400]], 'k': {}}))


def _fail_again(session, request):
    """Play an operation that had failed half way; ``FAILED_AGAIN`` when it
    leaves off as it did, else its answer."""
    try:
        return dispatch(session, dict(request, failed=False))
    except (Exception, SystemExit):                      # noqa: BLE001
        _write_failed(request['op'], request.get('args') or [],
                      request.get('kwargs') or {})
        return session_snapshot_v1.FAILED_AGAIN
    finally:
        session.left_half = False       # not of the operation that plays it


def dispatch(session: Session, request: dict):
    if request.get('replay') and request.get('failed'):
        return _fail_again(session, request)
    op = request['op']
    args = request.get('args') or []
    kwargs = request.get('kwargs') or {}
    if op in ('write', 'session.write', 'session.export'):
        # DP-1437: Gmsh 4.15.2's Medit writer segfaults this process on
        # tet+prism meshes; the Medit export is retired from FoamMesh.
        target = args[0] if args else kwargs.get('path', kwargs.get('fileName'))
        if str(target or '').lower().endswith(('.mesh', '.meshb')):
            raise ValueError(_MEDIT_RETIRED)
    if op == 'session.import':
        return session.import_(*args, **kwargs)
    if op in _MESH_OPS and op != 'mesh.generate':
        session._unmeshed_facets = False                    # DP-8108
        session._surface_as_made = None
    if op == 'mesh.generate':
        if _partition_count(session.gmsh):
            # DP-7811. MEASURED (4.15.2): the entities of the partition stay
            # when the mesh is made again, and the file then has no element;
            # with ghost cells the process ends.
            keeping_groups(session.gmsh, session.gmsh.model.mesh.unpartition)
        return session.generate(*args, **kwargs)
    if op.startswith('session.'):
        name = op.split('.', 1)[1]
        method = getattr(session, name, None)
        if name.startswith('_') or not callable(method):
            raise ValueError('unknown session operation %s' % op)
        answer = method(*args, **kwargs)
        if op == 'session.delete_entity_mesh':
            _note_holes(session, args[0] if args else kwargs['entities'])
        elif op == 'session.remove_elements':
            _note_holes(session, answer['entities'])
        return answer
    parts = op.split('.')
    if parts[0] not in _ROOTS or any(p.startswith('_') for p in parts):
        raise ValueError('operation %s is not allowed' % op)
    if op == 'model.mesh.optimize':
        refuse_endless_elastic(session.gmsh, args[0] if args
                               else kwargs.get('method', ''))
    if op == 'model.mesh.setOrder':
        order = args[0] if args else kwargs.get('order', 1)
        refuse_bent_compound(session.gmsh, order)
        orders.refuse(session.gmsh, order)                      # DP-4115
    if op == 'model.mesh.generate':
        # DP-7837. Also what a restarted session replays of such a call.
        ready_size_views(session.gmsh)
    if op in ('model.mesh.optimize', 'model.mesh.setOrder',
              'model.mesh.recombine'):
        forget_errors(session.gmsh)                             # DP-8336
    target = session.gmsh
    for part in parts:
        target = getattr(target, part)
    if not callable(target):
        raise ValueError('%s is not callable' % op)
    if op in ('model.mesh.partition', 'model.mesh.unpartition'):
        return keeping_groups(session.gmsh, lambda: target(*args, **kwargs))
    if op == 'model.mesh.generate':
        with surface_threads(
                session.gmsh, args[0] if args else kwargs.get('dim', 3),
                getattr(session, '_stage_run', None)) as reason:
            if reason:
                # DP-8042. The line of the log ``Session.generate`` answers.
                session.gmsh.logger.write(
                    reason[:1].upper() + reason[1:], 'info')
            answer = target(*args, **kwargs)
        mend_subdivided(session.gmsh)                       # DP-8225
        if len(session.gmsh.model.mesh.getElementTypes(3)):
            said = bent_cells.unfold(session.gmsh)          # DP-8555
            if said:
                session.gmsh.logger.write(said, 'info')
        return answer
    if op == 'model.mesh.optimize':
        method = str(args[0] if args else kwargs.get('method', ''))

        def act():
            return keeping_faces(                           # DP-8225
                session.gmsh, lambda: target(*args, **kwargs))

        def optimise():
            if method.startswith('HighOrder'):
                return target(*args, **kwargs)
            return optimize_in_order(session.gmsh, act if (
                method != untangle.METHOD) else lambda: untangle.optimize(
                    session.gmsh, act))                     # DP-8106

        return told_if_unchanged(session.gmsh, optimise)    # DP-8336
    if op == 'model.mesh.clear':
        session._surface_as_made = None
        entities = args[0] if args else kwargs.get('dimTags')
        if not entities:
            session._holed, session._elements_split = frozenset(), False
            return empty_mesh(session.gmsh)                 # DP-8326
        clear_mesh(session.gmsh, entities)
        return _note_holes(session, entities)
    if op == 'model.mesh.classifySurfaces':                     # DP-8968
        keep_borders(session.gmsh, math.degrees(
            args[0] if args else kwargs['angle']))
    if op == 'model.mesh.refine':
        answer = mend_subdivided(                           # DP-8225
            session.gmsh, lambda: target(*args, **kwargs))
        session._elements_split = True                      # DP-8451
        return answer
    if op == 'model.mesh.generate':                              # DP-8416
        ready_guide(session.gmsh, (args or [kwargs.get('dim', 3)])[0])
        ready_stretched_faces(                               # DP-8474
            session.gmsh, (args or [kwargs.get('dim', 3)])[0])
    answer = target(*args, **kwargs)
    if op == 'model.mesh.setOrder':
        said = bent_cells.unfold(session.gmsh)              # DP-8555
        return {'note': said} if said else answer
    if op == 'model.mesh.setCompound':
        note_compound(session.gmsh, args[0] if args else kwargs['dim'])
    if op == 'model.mesh.setRecombine':                      # DP-8338
        note_recombine(session.gmsh, args[0] if args else kwargs['dim'])
    if op == 'model.mesh.setAlgorithm':
        note_algorithm(session.gmsh,                        # DP-8362
                       args[0] if args else kwargs['dim'],
                       args[2] if len(args) > 2 else kwargs['val'],
                       [args[1] if len(args) > 1 else kwargs['tag']])
    return answer


def main(argv) -> int:
    global _proto, _log_path, _calls_path, _memory_cap_kb, _origin
    global _scratch_path
    options = {'--log': None, '--memory-mb': None}
    for flag in options:
        if flag in argv:
            options[flag] = argv[argv.index(flag) + 1]
    # Plan 50 IP6 (DP-6251). Gmsh writes debug files (`*.pos`, `_Cut.msh`,
    # plugin side files) into the working folder, which was wherever FoamMesh
    # had been started. The session works in a private folder instead,
    # removed when it ends; paths it is given are fixed against the start.
    scratch = gmsh_startup_v1.ScratchDirectory()
    _origin = scratch.origin
    _log_path = (gmsh_startup_v1.absolute(options['--log'], _origin)
                 if options['--log'] else None)
    _calls_path = _calls_for(_log_path)
    _truncate_calls()
    if options['--memory-mb']:
        _memory_cap_kb = int(float(options['--memory-mb']) * 1024)
    _proto = os.fdopen(os.dup(1), 'w', buffering=1, encoding='utf-8')
    _capture_console()
    scratch.enter()
    _scratch_path = scratch.path
    try:
        return _serve()
    finally:
        _scratch_path = ''
        scratch.leave()


#: DP-8589. Operations that can fail with the model already another one.
_CHANGES_THE_MODEL = (
    'session.open', 'session.read_file', 'session.onelab_run',
    'session.coherence', 'session.reclassify', 'session.create_topology',
    'session.create_geometry', 'session.remesh_surfaces')


def _there_is(gmsh, op):
    """What the model holds before *op*, to tell what a failure left."""
    if op not in _CHANGES_THE_MODEL:
        return None
    return gmsh.model.getCurrent(), gmsh.model.getEntities()


def _serve() -> int:
    """The request loop of :func:`main`, run inside the scratch folder."""
    import gmsh
    # Plan 50 IP6 (DP-6250): one start for every Gmsh process FoamMesh runs.
    gmsh_startup_v1.initialize(gmsh)
    gmsh.option.setNumber('General.Terminal', 1)
    gmsh.option.setNumber('General.Verbosity', 5)
    gmsh.model.add('foammesh')
    orders.prepare(gmsh)
    after_failure.prepare(gmsh)                             # DP-8553
    outlives.note_start(gmsh)
    session = Session(gmsh)
    requests: queue.Queue = queue.Queue()
    threading.Thread(target=_stdin_reader, args=(requests,),
                     daemon=True).start()
    threading.Thread(target=_watchdog, daemon=True).start()
    emit(dict(session.hello(), event='ready'))
    while True:
        request = requests.get()
        identifier = request.get('id')
        op = request.get('op', '')
        if op == 'session.quit':
            emit({'id': identifier, 'ok': True, 'result': None})
            break
        started = time.monotonic()
        timeout = request.get('timeout')
        _op_deadline['op'] = op
        _op_deadline['when'] = (started + float(timeout)) if timeout else None
        session.left_half = session.left_shaped = False
        there = _there_is(gmsh, op)
        try:
            if (not request.get('replay')
                    and session_snapshot_v1.takes_away(request)):
                # DP-8467: all a later replay needs of what came before
                request['kept'] = outlives.of(session)
            result = dispatch(session, request)
            if (op == 'session.build' and isinstance(result, dict)
                    and result.get('operands')):
                # DP-7139: the step is logged with the boxes of what it named
                request.setdefault('kwargs', {})['operands'] = \
                    result['operands']
            if op == 'session.build':
                # DP-9505: whether it named anything of the import
                request['own'] = bool(isinstance(result, dict)
                                      and result.get('own'))
                # DP-8044: and with the bounds of the model it left
                request['bounds'] = _model_bounds(gmsh)
            if (op in ('session.open', 'session.onelab_run')
                    and session.opened_text is not None):
                request.setdefault('kwargs', {})['text'] = \
                    session.opened_text
            if (op in ('session.script', 'session.geo_lines')
                    and isinstance(result, dict)
                    and not result.get('shaped', True)):
                # DP-8428, DP-8503: it made no body a run could leave out,
                # also when it made, smoothed or set up the mesh
                request.setdefault('kwargs', {})['shaped'] = False
            if not request.get('replay') and not _is_read(op) and not (
                    request.get('kwargs') or {}).get('reads_only'):
                _append_log(request)
            response = {'id': identifier, 'ok': True, 'result': result}
        except BaseException as error:  # noqa: BLE001 - reported to client
            response = {'id': identifier, 'ok': False,
                        'error': '%s: %s' % (type(error).__name__, error),
                        'trace': traceback.format_exc(limit=6)}
            if session.left_half or there != _there_is(gmsh, op):
                # DP-8589. It failed half way: the model is another now.
                response['left'] = [len(gmsh.model.getEntities(d))
                                    for d in range(4)]
                if not (request.get('replay')
                        or session_snapshot_v1.opens(request)):
                    _log_failed(session, request)
        _op_deadline['when'] = None
        if response['ok'] and not request.get('replay')                 and op in session_snapshot_v1.SNAPSHOT_AFTER:
            # Plan 50 IP18 (DP-6323). The mesh just made, for a rebuild after
            # a crash to put back instead of generating it again.
            response['snapshot'] = session_snapshot_v1.write_snapshot(
                gmsh, _log_path, _calls_path, rss_kb=_rss_kb(),
                memory_cap_kb=_memory_cap_kb,
                split=session._elements_split)
        if changes_the_mesh(request):     # failed too: it may be half done
            response['changed'] = True                          # DP-8922
        response['seconds'] = round(time.monotonic() - started, 4)
        console = _drain_console(gmsh)
        response['log'] = console[-200:]
        if op in SCRIPT_OPS and not request.get('replay'):
            printed = printed_lines(console)
            if printed:
                response['printed'] = printed
        emit(response)
    gmsh.finalize()
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
