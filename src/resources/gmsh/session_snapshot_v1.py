"""The resident session's mesh snapshot (Plan 50 IP18, GM-4, DP-6323).

A crashed or cancelled session is rebuilt by starting a new Gmsh process and
running the whole op log again (``session.replay``), so every mesh the person
had generated was generated again, which for a large model is most of the
time the session had spent. After each successful generate the session now
writes a snapshot: the position in the op log, a digest of the log up to it,
the entity inventory and every entity's own nodes and elements. A replay that
finds a snapshot for its log, whose digest still matches, runs the log up to
that position without its mesh operations, checks the model against the
inventory, puts the saved mesh back, checks the counts, and runs only the
operations after it. Anything that does not match and the model is emptied
and the whole log runs as before; the reply says which happened and why.

The file is ``<distro temp>/foammesh-gmsh-snapshots/<log digest>.npz``: out
of the case and out of the scratch folder (removed when the process ends),
written to a temporary name and renamed. It is written entity by entity, so
the session never holds a second copy of the whole mesh.

The module must not import ``session_v1`` (it may be ``__main__``); the
session hands it the module it runs in.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import zipfile

import numpy as np

import gmsh_startup_v1
import session_outlives_v1
from mesh_unit_v1 import replace_retrying
from session_geometry_v1 import (FAILED_AGAIN, _differences, _inventory,
                                 _mesh_counts)
from session_mesh_v1 import empty_mesh, put_nodes

SNAPSHOT_SCHEMA = 1

#: Logged operations after which a snapshot is written.
SNAPSHOT_AFTER = ('mesh.generate', 'model.mesh.generate', 'session.regenerate')

#: Logged operations that change only the mesh. A restore leaves them out of
#: the part of the log it runs: the saved mesh is what they left.
MESH_ONLY = frozenset((
    'mesh.generate', 'model.mesh.generate', 'session.regenerate',
    'model.mesh.clear', 'model.mesh.refine', 'model.mesh.optimize',
    'model.mesh.setOrder', 'model.mesh.recombine',
    'model.mesh.renumberNodes', 'model.mesh.renumberElements',
    'model.mesh.removeDuplicateNodes', 'model.mesh.removeDuplicateElements',
    'model.mesh.smooth', 'session.renumber', 'session.regularize',
    'session.remove_elements', 'session.delete_entity_mesh',
    'session.cvt_apply', 'session.mend_poor_cells'))

#: Operations that may follow a mesh operation in the restored part of the
#: log: they read no mesh, so leaving the mesh operations before them out
#: changes nothing they do. Anything else after a mesh operation (a script,
#: a reclassification, a plugin) might read the mesh, and the whole log is
#: run instead.
NEEDS_NO_MESH = ('option.', 'model.occ.', 'model.geo.', 'model.mesh.field.',
                 'model.mesh.set', 'model.mesh.embed', 'model.add',
                 'model.setCurrent', 'model.addPhysicalGroup',
                 'model.removePhysicalGroups', 'model.setPhysicalName',
                 'model.setEntityName', 'session.build', 'session.fields',
                 'session.point_sizes', 'session.table_sizes',
                 'session.size_field',
                 'session.size_field_off', 'session.size_field_hold',
                 'session.domain_growth')

#: Snapshots older than this are removed when a new one is written.
KEEP_SECONDS = 7 * 24 * 3600
#: At most this many snapshots are kept (newest first).
KEEP_FILES = 8


def snapshot_path(log_path, root=None) -> str:
    """Where the snapshot of the session logging to *log_path* is kept."""
    digest = hashlib.sha1(os.path.abspath(str(log_path)).encode(
        'utf-8')).hexdigest()
    return os.path.join(gmsh_startup_v1.snapshot_folder(root),
                        digest + '.npz')


def log_digest(lines) -> str:
    """A digest of op-log lines (stripped, blank lines left out)."""
    digest = hashlib.sha1()
    for line in lines:
        digest.update(line.encode('utf-8'))
        digest.update(b'\n')
    return digest.hexdigest()


def read_log_lines(path) -> list:
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding='utf-8') as handle:
        return [line.strip() for line in handle if line.strip()]


def _put_array(archive, name, array) -> None:
    with archive.open(name + '.npy', 'w', force_zip64=True) as handle:
        np.lib.format.write_array(handle, np.asarray(array),
                                  allow_pickle=False)


def _prune(folder, keep) -> None:
    try:
        names = [os.path.join(folder, n) for n in os.listdir(folder)
                 if n.endswith('.npz')]
    except OSError:
        return
    now = time.time()
    dated = []
    for path in names:
        try:
            dated.append((os.path.getmtime(path), path))
        except OSError:
            continue
    dated.sort(reverse=True)
    for index, (when, path) in enumerate(dated):
        if path == keep:
            continue
        if index >= KEEP_FILES or now - when > KEEP_SECONDS:
            try:
                os.remove(path)
            except OSError:
                pass


def write_snapshot(raw, log_path, calls_path=None, *, rss_kb=0,
                   memory_cap_kb=0, root=None, split=False) -> dict:
    """Write the snapshot after a generate; returns what was done.

    Never raises: a snapshot that cannot be written leaves the next replay
    to run the whole log, as it always did.
    """
    if not log_path:
        return {'written': False, 'reason': 'the session keeps no op log'}
    try:
        if memory_cap_kb and rss_kb > memory_cap_kb * 0.5:
            return {'written': False,
                    'reason': 'the session is using more than half the '
                              'memory it may, so the mesh is not copied'}
        lines = read_log_lines(log_path)
        path = snapshot_path(log_path, root)
        folder = os.path.dirname(path)
        free = shutil.disk_usage(folder).free
        if rss_kb and free < rss_kb * 1024:
            return {'written': False,
                    'reason': f'{free} bytes free in {folder}, less than the '
                              'session holds'}
        calls = ''
        if calls_path and os.path.isfile(calls_path):
            with open(calls_path, encoding='utf-8') as handle:
                calls = handle.read()
        started = time.monotonic()
        entities = []
        temporary = path + '.writing'
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_STORED,
                             allowZip64=True) as archive:
            for index, (dim, tag) in enumerate(raw.model.getEntities()):
                nodes, coord, param = raw.model.mesh.getNodes(
                    dim, tag, includeBoundary=False,
                    returnParametricCoord=True)
                types, elements, element_nodes = raw.model.mesh.getElements(
                    dim, tag)
                _put_array(archive, f'{index}.n',
                           np.asarray(nodes, dtype=np.uint64))
                _put_array(archive, f'{index}.c',
                           np.asarray(coord, dtype=np.float64))
                _put_array(archive, f'{index}.p',
                           np.asarray(param, dtype=np.float64))
                for k, (tags, connectivity) in enumerate(
                        zip(elements, element_nodes)):
                    _put_array(archive, f'{index}.{k}.e',
                               np.asarray(tags, dtype=np.uint64))
                    _put_array(archive, f'{index}.{k}.c',
                               np.asarray(connectivity, dtype=np.uint64))
                entities.append([int(dim), int(tag),
                                 [int(t) for t in types]])
            meta = {'schema': SNAPSHOT_SCHEMA, 'ops': len(lines),
                    'digest': log_digest(lines), 'entities': entities,
                    'inventory': _inventory(raw),
                    'counts': _mesh_counts(raw), 'calls': calls,
                    'split': split}                   # DP-8451
            _put_array(archive, 'meta', np.frombuffer(
                json.dumps(meta).encode('utf-8'), dtype=np.uint8))
        replace_retrying(temporary, path)
        _prune(folder, path)
        return {'written': True, 'path': path, 'ops': len(lines),
                'seconds': round(time.monotonic() - started, 3)}
    except Exception as error:                           # noqa: BLE001
        try:
            os.remove(path + '.writing')
        except (OSError, UnboundLocalError):
            pass
        return {'written': False, 'reason': f'{type(error).__name__}: {error}'}


def _read_meta(archive) -> dict:
    return json.loads(bytes(archive['meta']).decode('utf-8'))


#: Operations that bring a model or a script in. Of a model that was taken
#: away again they are still run: a script or an import also sets options.
BRINGS_A_MODEL = ('clear', 'session.clear_model', 'session.stage_',
                  'session.import', 'session.script', 'session.geo_lines',
                  'session.onelab_run')
SCRIPTS = ('.geo', '.geo_unrolled', '.geo_opt')


def _opens(entry, wanted='open') -> str | None:
    """The file *entry* opens in place of the model, or ``None``; with
    *wanted* ``'merge'`` the one it adds to it."""
    if entry.get('op') not in ('session.open', 'session.read_file'):
        return None
    args, kwargs = entry.get('args') or [], entry.get('kwargs') or {}
    mode = args[1] if len(args) > 1 else kwargs.get('mode', 'open')
    path = args[0] if args else kwargs.get('path', '')
    return str(path) if mode == wanted else None


def takes_away(entry) -> bool:
    """Whether *entry* takes away every model there is."""
    return (entry.get('op') in ('clear', 'session.clear_model')
            or _opens(entry) is not None)


def opens(entry) -> bool:
    """Whether *entry* reads a file in place of the model."""
    return (_opens(entry) is not None
            or entry.get('op') == 'session.onelab_run')


def model_start(entries) -> int:
    """Where the model that stands at the end of the log begins: its last
    operation that took every earlier model away (0: none did)."""
    for index in range(len(entries) - 1, -1, -1):
        if takes_away(entries[index]):
            return index
    return 0


def _of_a_model_gone(entry) -> bool:
    """Whether *entry*, of a model taken away since, is left out."""
    op = str(entry.get('op') or '')
    # DP-8467. A merged script sets options as well as one that is opened.
    opened = _opens(entry) or _opens(entry, 'merge')
    if opened is not None:
        return not opened.lower().endswith(SCRIPTS)
    return op in MESH_ONLY or not op.startswith(NEEDS_NO_MESH
                                                + BRINGS_A_MODEL)


def _named(entry, index, name, default=None):
    args = entry.get('args') or []
    return args[index] if len(args) > index else (
        entry.get('kwargs') or {}).get(name, default)


def _deletes_the_mesh(entry) -> bool:
    return (entry.get('op') == 'model.mesh.clear'
            and not _named(entry, 0, 'dimTags'))


def _may_mesh_a_part(entries) -> bool:
    """Whether a pass may leave the mesh of some entities as it is, or
    grows layers: a 2D after a 3D of those is not the one after a 2D
    (MEASURED: 6 triangles of 16,800)."""
    for entry in entries:
        op = str(entry.get('op') or '')
        if op == 'session.stage_import' and (((_named(
                entry, 0, 'job') or {}).get('intent') or {}).get(
                    'layers') or {}).get('enabled'):
            return True
        if op.startswith(('session.script', 'session.geo_lines',
                          'session.onelab_run')) or (
                _opens(entry) or _opens(entry, 'merge') or '').lower(
                ).endswith(SCRIPTS):
            return True
        rows = [entry.get('args') or []] if op == 'option.setNumber' else (
            (entry.get('kept') or {}).get('options') or [])
        if any(len(row) > 1 and str(row[0]).startswith('Mesh.MeshOnly')
               and row[-1] for row in rows):
            return True
    return False


def _meshes_a_part(session) -> bool:
    """The same, of the options as they are."""
    if getattr(getattr(session, '_stage_run', None), 'layer_columns', None):
        return True
    try:
        return any(session.raw.option.getNumber(name) for name in (
            'Mesh.MeshOnlyEmpty', 'Mesh.MeshOnlyVisible'))
    except Exception:                                    # noqa: BLE001
        return True


def mesh_gone(entries, start=0, partial=False) -> dict:
    """The mesh passes from *start* on whose mesh was thrown away later:
    ``{index: what is played in its place, or None}``.

    DP-8452. MEASURED: a 3D of 473 s, Delete mesh, 2D, Subdivide, and the
    Cancel of the next 3D took 6 minutes to put the model back. Before a
    Delete mesh no pass is needed. A new 2D keeps the lines of the edges, so
    a 3D before it is played as a 2D.
    """
    deleted = surfaces = -1
    partial = partial or _may_mesh_a_part(entries)
    for index in range(len(entries) - 1, start - 1, -1):
        entry, op = entries[index], entries[index].get('op')
        if _deletes_the_mesh(entry):
            deleted = index
            break
        if op == 'mesh.generate' and surfaces < 0 and not partial \
                and int(_named(entry, 0, 'dim', 3)) <= 2:
            surfaces = index
    gone = {}
    for index in range(max(deleted, surfaces) - 1, start - 1, -1):
        entry, op = entries[index], str(entries[index].get('op') or '')
        if op not in MESH_ONLY:
            if not op.startswith(NEEDS_NO_MESH):
                break                           # it may read the mesh
        elif index < deleted:
            gone[index] = None
        elif op == 'model.mesh.optimize' and _named(
                entry, 0, 'method', '') in ('', 'Netgen'):
            gone[index] = None                  # tetrahedra only
        elif op == 'mesh.generate' and int(_named(entry, 0, 'dim', 3)) > 2:
            gone[index] = dict(entry, args=[2], kwargs={
                key: value for key, value in (
                    entry.get('kwargs') or {}).items() if key != 'dim'})
    return gone


def play(session, home, entries, *, mesh=True) -> int:
    """Run logged operations again; the number left out.

    DP-8042. MEASURED: a run's mesh opened for a page was in the log, the
    run's folder was gone, and the log stopped there, so the script opened
    after it never came back. What was done to a model that was taken away
    again needs no mesh and may fail; the model that stands may not. Without
    *mesh* its mesh operations are left out too (:func:`restore`).

    DP-8467. And nothing is run of what came before the last clear, where its
    entry says what outlived it: that is set instead. MEASURED: a Stop at the
    end of a day ran every import, build and script of the day again.
    """
    begin = session_outlives_v1.start(entries)
    if entries and entries[begin].get('kept'):
        session_outlives_v1.put_back(session, entries[begin]['kept'])
    start, left_out = model_start(entries), begin
    needless = mesh_gone(entries, start, _meshes_a_part(session)
                         ) if mesh else {}
    for index, entry in enumerate(entries[begin:], begin):
        gone = index < start
        if _of_a_model_gone(entry) if gone else (
                not mesh and entry.get('op') in MESH_ONLY
                or needless.get(index, entry) is None):
            left_out += 1
            if not gone and entry.get('op') in SNAPSHOT_AFTER \
                    and hasattr(session, '_unmeshed_facets'):
                # DP-8108. The facets of a file are not newly read any more.
                session._unmeshed_facets = False
            continue
        entry = needless.get(index, entry)
        try:
            answer = home.dispatch(session, dict(entry, replay=True))
            if entry.get('failed') and answer is not FAILED_AGAIN \
                    and not gone:
                raise ValueError(
                    'a script or a file that had stopped half way ended this '
                    'time, and the model is not the one that was shown')
        except Exception:                                # noqa: BLE001
            if not gone:
                raise
            left_out += 1
    return left_out


def deleted_later(entries, ops) -> str:
    """Why the mesh there was after *ops* entries is not worth putting back,
    or ``''``: it went with a Delete mesh or a clear after them."""
    if ops and session_outlives_v1.start(entries) >= ops \
            or ops - 1 in {index for index, other in mesh_gone(
                entries, model_start(entries)).items() if other is None}:
        return 'the mesh the snapshot holds was deleted later'
    return ''


def usable_prefix(entries) -> str:
    """Why the log up to the snapshot cannot be run without its mesh
    operations, or ``''`` if it can."""
    meshed = False
    for entry in entries[model_start(entries):]:
        op = str(entry.get('op') or '')
        if op in MESH_ONLY:
            meshed = True
            continue
        if meshed and not op.startswith(NEEDS_NO_MESH):
            return (f'{op} follows a mesh operation in the log and may read '
                    'the mesh')
    return ''


def _put_mesh(raw, archive, entities) -> None:
    empty_mesh(raw)
    for index, (dim, tag, _types) in enumerate(entities):
        put_nodes(raw, dim, tag, archive[f'{index}.n'],
                  archive[f'{index}.c'], archive[f'{index}.p'])
    for index, (dim, tag, types) in enumerate(entities):
        if not types:
            continue
        raw.model.mesh.addElements(
            dim, tag, list(types),
            [archive[f'{index}.{k}.e'] for k in range(len(types))],
            [archive[f'{index}.{k}.c'] for k in range(len(types))])


def restore(session, home, lines, log_path, root=None):
    """Bring the session to the snapshot; ``(ops done, report)``.

    *lines* are the op log's lines; *home* is the module the session runs
    in (``dispatch``, ``_calls_path``, ``_write_calls``, ``_truncate_calls``).
    ``ops done`` is ``0`` when the snapshot was not used, and the model is
    then empty, ready for the whole log.
    """
    path = snapshot_path(log_path, root) if log_path else ''
    if not path or not os.path.isfile(path):
        return 0, {'used': False, 'reason': 'no snapshot for this op log'}
    try:
        archive = np.load(path, allow_pickle=False)
    except Exception as error:                           # noqa: BLE001
        return 0, {'used': False,
                   'reason': f'the snapshot could not be read ({error})'}
    with archive:
        try:
            meta = _read_meta(archive)
        except Exception as error:                       # noqa: BLE001
            return 0, {'used': False,
                       'reason': f'the snapshot could not be read ({error})'}
        ops = int(meta.get('ops') or 0)
        if meta.get('schema') != SNAPSHOT_SCHEMA:
            return 0, {'used': False,
                       'reason': 'the snapshot was written by another build'}
        if ops > len(lines) or log_digest(lines[:ops]) != meta.get('digest'):
            return 0, {'used': False,
                       'reason': 'the op log has changed since the snapshot'}
        entries = [json.loads(line) for line in lines]
        why = deleted_later(entries, ops)               # DP-8452
        entries = entries[:ops]
        why = why or usable_prefix(entries)
        if why:
            return 0, {'used': False, 'reason': why}
        calls = home._calls_path
        problems = []
        try:
            home._calls_path = None
            play(session, home, entries, mesh=False)
            run = getattr(session, '_stage_run', None)
            if run is not None and getattr(run, 'periodic_copies', None):
                problems.append('the model has periodic pairs, whose mesh '
                                'constraints the generate sets')
            if not problems:
                problems = _differences(meta['inventory'],
                                        _inventory(session.raw))
            if not problems:
                _put_mesh(session.raw, archive, meta['entities'])
                counts = _mesh_counts(session.raw)
                if counts != meta['counts']:
                    problems.append('mesh: %s saved, %s restored'
                                    % (meta['counts'], counts))
        except Exception as error:                       # noqa: BLE001
            problems.append(f'{type(error).__name__}: {error}')
        finally:
            home._calls_path = calls
    if problems:
        _empty(session, home)
        return 0, {'used': False,
                   'reason': 'the restored model did not match the snapshot ('
                             + '; '.join(problems) + ')'}
    session._elements_split = meta.get('split') or False
    home._truncate_calls()
    if meta.get('calls') and home._calls_path:
        with home._open_record(home._calls_path, 'a') as handle:
            handle.write(meta['calls'])
    return ops, {'used': True, 'ops': ops,
                 'skipped': sum(1 for e in entries
                                if e.get('op') in MESH_ONLY)}


def _empty(session, home) -> None:
    """The model emptied, as a fresh process has it, for the whole log."""
    raw = session.raw
    try:
        raw.clear()
        raw.model.add('foammesh')
    except Exception:                                    # noqa: BLE001
        pass
    if hasattr(session, '_model_gone'):
        session._model_gone()
    if hasattr(session, 'model_unit'):
        session.model_unit = None
    home._truncate_calls()
