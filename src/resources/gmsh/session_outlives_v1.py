"""What outlives a Clear of the resident session (DP-8467).

A session is put back by running its op log again. ``gmsh.clear`` removes
every model, so what came before the last one is needless, but for what Gmsh
keeps over it. MEASURED (4.15.2, each of its 836 options that can be set):

* kept: every option, the options of the plugins, the ONELAB parameters;
* gone: the models with their groups, fields and mesh, the views, the
  variables and the geometry kernel of a script, a size callback.

So the entry of the operation that clears carries what was kept (:func:`of`),
and a replay starts there (:func:`start`, :func:`put_back`). The log itself
stays whole: the steps of Build solid are read out of all of it.

``gmsh.write('x.opt')`` lists every option that is not at its default. It
leaves out the ``View.`` options new views start with, and nothing reads the
options of a plugin, so what is set of these is noted as it is set. A script
can set them out of sight: after one, nothing is written down and the whole
log runs, as before.

The module must not import ``session_v1`` (it may be ``__main__``).
"""
from __future__ import annotations

import json
import os
import re
import tempfile

#: ``{(plugin, option): (call, value)}``, ``{ONELAB name: (call, values)}``
#: and ``{View option: storage}``, as this process set them.
_PLUGINS: dict = {}
_ONELAB: dict = {}
_VIEWS: dict = {}
#: Whether a script may have set some of those itself, and the options that
#: were not at their default when the process started.
_STATE = {'hidden': False, 'at_start': {}}

_LINE = re.compile(r'^([A-Z]\w*(?:\.\w+)+) = (["{]?)(?!.*\(read-only\)\s*$)',
                   re.M)
_HIDDEN = re.compile(rb'\bPlugin\b|\bView\s*\.')
_READS = re.compile(rb'\b(?:Merge|Include)\b\s*(?:"([^"\n]*)")?')
#: How Gmsh's calls name the kinds of an option.
_KINDS = {'number': 'Number', 'string': 'String', 'color': 'Color'}
#: Of the process or of a file, not of the session.
_NOT_KEPT = ('General.SessionFileName', 'General.FileName')


def note_start(gmsh) -> None:
    """A new process: nothing was set yet but by the start itself."""
    for table in (_PLUGINS, _ONELAB, _VIEWS):
        table.clear()
    _STATE.update(hidden=False, at_start={})
    try:
        _STATE['at_start'] = _listed(gmsh)
    except Exception:                                    # noqa: BLE001
        _STATE['hidden'] = True


def note_call(path: tuple, args, kwargs) -> None:
    """A recorded call of the Gmsh module, once it succeeded."""
    values = [*args, *kwargs.values()]
    last = path[-1]
    if path[0] == 'plugin' and last in ('setNumber', 'setString'):
        _PLUGINS[tuple(values[:2])] = (last, values[2])
    elif path[0] == 'option' and last.startswith('set'):
        if str(values[0]).startswith('View.'):
            _VIEWS[values[0]] = last[3:].lower()
    elif path[0] == 'onelab':
        if last in ('setNumber', 'setString'):
            _ONELAB[values[0]] = (last, list(values[1]))
        elif last == 'clear' and values and values[0]:
            _ONELAB.pop(values[0], None)
        elif last == 'clear':
            _ONELAB.clear()


def note_text(text) -> None:
    """The text of a Python script that is run."""
    if 'plugin' in text or 'View.' in text:
        _STATE['hidden'] = True


def note_script(path) -> None:
    """A Gmsh script that was read, with the files it reads in turn."""
    if not _STATE['hidden'] and _sets_hidden(os.path.realpath(path), set()):
        _STATE['hidden'] = True


def _sets_hidden(path, seen) -> bool:
    if path in seen:
        return False
    seen.add(path)
    try:
        with open(path, 'rb') as handle:
            text = handle.read()
    except OSError:
        return False
    if text[:1] == b'$':
        return False
    if _HIDDEN.search(text):
        return True
    folder = os.path.dirname(path)
    return any(name is None or _sets_hidden(os.path.realpath(
        os.path.join(folder, os.fsdecode(name))), seen)
        for name in (found[1] for found in _READS.finditer(text)))


def _listed(raw) -> dict:
    """``{option: storage}`` of every option that is not at its default."""
    # Writing the file sets Print.Format, and says so on the console.
    held = {name: raw.option.getNumber(name)
            for name in ('General.Verbosity', 'Print.Format')}
    handle, path = tempfile.mkstemp(suffix='.opt')
    os.close(handle)
    try:
        raw.option.setNumber('General.Verbosity', 0)
        raw.write(path)
        with open(path, encoding='utf-8', errors='replace') as stream:
            text = stream.read()
    finally:
        os.remove(path)
        for name, value in held.items():
            raw.option.setNumber(name, value)
    rows = {name: {'"': 'string', '{': 'color'}.get(opens, 'number')
            for name, opens in _LINE.findall(text) if name not in _NOT_KEPT}
    return rows | dict.fromkeys(held, 'number')


def _read(option, name, storage):
    value = getattr(option, 'get' + _KINDS[storage])(name)
    return [int(part) for part in value] if storage == 'color' else value


def of(session) -> dict | None:
    """What a clear now would leave, or ``None`` where it cannot be told."""
    if _STATE['hidden']:
        return None
    raw = session.raw
    try:
        # One the start set and that is back at its default is not listed.
        names = {**_STATE['at_start'], **_listed(raw), **_VIEWS}
        tree = json.loads(raw.onelab.get() or '{}')
        auto = getattr(session, '_auto', None)
        kept = {
            'options': [[name, storage, _read(raw.option, name, storage)]
                        for name, storage in names.items()],
            'onelab': [
                item for item in
                (tree.get('onelab') or {}).get('parameters', [])
                if not str(item.get('name', '')).startswith(
                    ('Gmsh/', '0Modules/', 'ONELAB/'))],
            'onelab_set': [[name, *row] for name, row in _ONELAB.items()],
            'plugins': [[*key, *row] for key, row in _PLUGINS.items()],
            'unit': session.model_unit,
            'held': dict(auto['held']) if auto else None}
        json.dumps(kept)
        return kept
    except Exception:                                    # noqa: BLE001
        return None


def start(entries) -> int:
    """Where a replay of *entries* begins: at the last operation that took
    every earlier model away and says what outlived it (0: at the first)."""
    return max((index for index, entry in enumerate(entries)
                if entry.get('kept')), default=0)


def put_back(session, kept) -> None:
    """Bring a new process to where the operation with *kept* found it."""
    option = session.gmsh.option
    for name, storage, value in kept['options']:
        if _read(option, name, storage) == value:
            continue
        if name == 'Geometry.OCCTargetUnit':
            # The reader an earlier import had made, for an IGES file.
            session._importer().prime_unit(session.raw)
        getattr(option, 'set' + _KINDS[storage])(
            name, *(value if storage == 'color' else [value]))
    for plugin, name, call, value in kept['plugins']:
        getattr(session.gmsh.plugin, call)(plugin, name, value)
    for name, call, values in kept['onelab_set']:
        getattr(session.gmsh.onelab, call)(name, values)
    if kept['onelab']:
        session.raw.onelab.set(json.dumps(kept['onelab']))
    session.model_unit = kept['unit']
    if kept['held'] is not None:
        session._auto = {'field': None, 'held': dict(kept['held'])}
