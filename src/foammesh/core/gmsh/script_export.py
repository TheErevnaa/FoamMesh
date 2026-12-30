"""The Python and ``.geo`` script of the model in the session (Plan 41 GN19).

The resident session writes every Gmsh API call that changes the model to
``script.calls.jsonl`` (``session_v1._Recorder``): the literal call, its
arguments and what it returned.  This module turns that list into

* a Python script that rebuilds the same model in bare Gmsh, call for call
  (:func:`to_python`), and
* a Gmsh ``.geo`` script (:func:`to_geo`) for the calls that have a ``.geo``
  statement.  A call with none is kept as a comment and the script says it is
  not complete (``Script.rebuildable`` is ``False``); the Python script is
  always complete unless a call carried more data than the file keeps.

Nothing here depends on the target solver or on Gmsh being installed.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from foammesh.core.quantities import agreeing, count_text
from foammesh.core.wsl_paths import MOUNT_ROOT, lasting_runtime_path
from foammesh.support.whole_files import write_text

CALLS_NAME = 'script.calls.jsonl'


@dataclass
class Script:
    text: str
    #: True when the script rebuilds the whole model.
    rebuildable: bool = True
    #: One sentence for each call the script could not carry.
    gaps: list = field(default_factory=list)
    #: DP-8791. The calls in *text*, with those it could not carry; not what
    #: was taken out of the model before it.
    calls: int = 0


#: DP-8530. The row the session writes before a volume pass on what read
#: surfaces hold.
ON_READ_SURFACES = '#read_surfaces'
READ_SURFACES_GAP = (
    'the 3D pass below keeps the surface mesh of the read body in FoamMesh; '
    'Gmsh alone makes that surface again in it, as other elements')

#: DP-9482. The row of the automatic size field: the field, the search tree
#: over it, and the folder of its arrays ('' when it is taken off the model).
SIZE_FIELD = '#size_field'
SIZE_FIELD_GAP = (
    'the automatic size field is not in this script: a .geo script cannot '
    'read it, so its sizes are missing. Save the Python script for the same '
    'mesh')

#: DP-8800. The row of ``.geo`` lines or a merged file that failed half way.
FAILED = '#failed'
FAILED_GAP = ('lines or a file that stopped at an error; what they had made '
              'before it is on the model and not in this script')


def calls_path(case_path: str | Path) -> Path:
    return Path(case_path) / 'foammesh' / 'gmsh' / CALLS_NAME


def read_calls(case_path: str | Path) -> list[dict]:
    path = calls_path(case_path)
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding='utf-8').splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and 'f' in value:
            rows.append(value)
    return rows


#: The view that says how thick the layers are where (``stages/layers.py``).
_LAYER_VIEW = 'foammesh-layer-scale'


def _layer_views(calls: list) -> dict:
    """The extrusions with layers that read a view: ``{position: the row
    that filled the view}``, ``None`` for a view with no values here.

    The view is made just before its extrusion; walls with stacks of their own
    get its values later, before the mesh reads them.
    """
    found = {}
    made = None
    for position, row in enumerate(calls):
        if row['f'] == 'view.add' and _arg(row, 0, 'name') == _LAYER_VIEW:
            made = position
        elif row['f'].endswith('.extrudeBoundaryLayer') \
                and _arg(row, 5, 'viewIndex', -1) >= 0:
            filled = [later for later in calls[made:]
                      if later['f'] == 'view.addListData'
                      and _arg(later, 0, 'tag') == calls[made].get('r')
                      ] if made is not None else []
            found[position] = filled[-1] if filled else None
    return found


def _view_text(row: dict) -> str:
    """``View "name" { SH(x, y, z, ...){v, ...}; };`` of list data."""
    if row.get('file'):
        return 'Merge %s;' % _quote(row['file'])
    code, count, data = row['a'][1], int(row['a'][2]), row['a'][3]
    size = len(data) // count
    corners = {'P': 1, 'L': 2, 'T': 3, 'Q': 4, 'S': 4, 'H': 8, 'I': 6,
               'Y': 5}[code[1]]
    lines = ['View "%s" {' % _LAYER_VIEW]
    for start in range(0, count * size, size):
        one = data[start:start + size]
        places = [_num(one[axis * corners + corner])
                  for corner in range(corners) for axis in range(3)]
        lines.append('%s(%s){%s};' % (
            code, ', '.join(places),
            ', '.join(_num(value) for value in one[3 * corners:])))
    return '\n'.join([*lines, '};'])


def _living(calls: list) -> list:
    """*calls* without what the last ``gmsh.clear`` took out of the model.

    DP-7726. An earlier try is not in the model, and one with layers has no
    ``.geo`` statement for some of its volumes, so the script stopped in it.
    What Gmsh keeps over a clear stays: the options, each as it was set last,
    and the parameters.
    """
    last = max((position for position, row in enumerate(calls)
                if row['f'] == 'clear'), default=None)
    if last is None:
        return calls
    options, rest = {}, []
    for row in calls[:last]:
        f, a = row['f'], row.get('a') or []
        if f.startswith('option.set') and a:
            options.pop(a[0], None)
            options[a[0]] = row
        elif f == '#geo' and a:
            for line in a[0].splitlines():
                found = _OPTION_LINE.match(line)
                if found:
                    options.pop(found[1], None)
                    options[found[1]] = {'f': '#geo', 'a': [line.strip()]}
        elif f.startswith(('onelab.', 'parser.')):
            rest.append(row)
    return [*options.values(), *rest, *calls[last + 1:]]


def _count(calls: list) -> int:
    """How many of *calls* the session made; the other row is a remark."""
    return sum(row['f'] != ON_READ_SURFACES for row in calls)


# -- Python ------------------------------------------------------------------ #

_PRELUDE = '''\
"""Rebuilds the FoamMesh Gmsh session in bare Gmsh (Gmsh 4.15.2 Python API).

Written by FoamMesh from the Gmsh calls the session made.  Run it with
``python this_file.py``; files it reads keep the paths the session used.
"""
import gmsh

gmsh.initialize(['', '-noenv'], readConfigFiles=False)
gmsh.option.setNumber('General.Terminal', 1)
gmsh.model.add('foammesh')


def _geo_text(text):
    import os, tempfile
    handle, path = tempfile.mkstemp(suffix='.geo')
    with os.fdopen(handle, 'w', encoding='utf-8') as out:
        out.write(text)
    try:
        gmsh.merge(path)
    finally:
        os.remove(path)

'''


def _literal(value) -> str:
    return repr(value)


_VIEW_DATA = '''\
def _view_data(tag, path):
    gmsh.merge(path)
    read = gmsh.view.getTags()[-1]
    kinds, counts, values = gmsh.view.getListData(read)
    gmsh.view.remove(read)
    gmsh.view.addListData(tag, kinds[0], counts[0], values[0])

'''


_SIZE_FIELD = '''\
def _size_field(field, tree, nodes, sizes, hexes):
    """The automatic size field: a view on a model of its own, as a field."""
    import numpy as np
    nodes, sizes, hexes = np.load(nodes), np.load(sizes), np.load(hexes)
    main = gmsh.model.getCurrent()
    gmsh.model.add('foammesh_sizefield')
    gmsh.model.addDiscreteEntity(3, 1)
    tags = np.arange(1, len(nodes) + 1, dtype=np.uint64)
    gmsh.model.mesh.addNodes(3, 1, tags, nodes.astype(np.float64).ravel())
    gmsh.model.mesh.addElementsByType(
        1, 5, np.arange(1, len(hexes) + 1, dtype=np.uint64),
        (hexes.astype(np.uint64) + 1).ravel())
    view = gmsh.view.add('foammesh size field')
    gmsh.view.addHomogeneousModelData(
        view, 0, 'foammesh_sizefield', 'NodeData', tags,
        sizes.astype(np.float64))
    gmsh.model.setCurrent(main)
    gmsh.model.mesh.field.add('PostView', field)
    gmsh.model.mesh.field.setNumber(field, 'ViewTag', view)
    if tree is not None:
        gmsh.model.mesh.field.add('Octree', tree)
        gmsh.model.mesh.field.setNumber(tree, 'InField', field)


def _no_size_field(field, tree):
    for tag in (tree, field):
        if tag is not None:
            gmsh.model.mesh.field.remove(tag)
    main = gmsh.model.getCurrent()
    gmsh.model.setCurrent('foammesh_sizefield')
    gmsh.model.remove()
    gmsh.model.setCurrent(main)

'''


def _size_field_text(row: dict) -> str:
    field, tree, folder = row['a']
    if not folder:
        return '_no_size_field(%r, %r)' % (field, tree)
    return '_size_field(%r, %r, %s)' % (field, tree, ', '.join(
        _literal('%s/%s.npy' % (folder, name))
        for name in ('nodes_xyz', 'nodes_size', 'hexes')))


def _call_text(row: dict) -> str:
    if row.get('file'):
        return '_view_data(%d, %s)' % (row['a'][0], _literal(row['file']))
    given = list(row.get('a', []))
    if row['f'] == 'view.add' and len(given) == 1 and not row.get('k') \
            and isinstance(row.get('r'), int):
        # DP-8532. MEASURED (4.15.2): views count from 1, and from 0 after a
        # clear, which the script leaves out: "Unknown view with tag 0".
        given.append(row['r'])
    args = [_literal(a) for a in given]
    args += ['%s=%s' % (k, _literal(v)) for k, v in
             (row.get('k') or {}).items()]
    return 'gmsh.%s(%s)' % (row['f'], ', '.join(args))


def to_python(calls: list, *, write: str = '') -> Script:
    """The calls as a Python script; *write* adds a final ``gmsh.write``."""
    lines = [_PRELUDE]
    gaps = []
    living = _living(calls)
    if any(row.get('file') for row in living):
        lines.append(_VIEW_DATA)
    if any(row['f'] == SIZE_FIELD for row in living):
        lines.append(_SIZE_FIELD)
    for row in living:
        if row.get('omitted'):
            gaps.append('%s carried %d bytes of data, more than the call '
                        'file keeps' % (row['f'], row['omitted']))
            lines.append('# NOT REBUILT: %s (its arguments were too large '
                         'to keep)' % row['f'])
        elif row['f'] == ON_READ_SURFACES:
            gaps.append(READ_SURFACES_GAP)
            lines.append('# NOT THE SAME: ' + READ_SURFACES_GAP)
        elif row['f'] == FAILED:
            gaps.append(FAILED_GAP)
            lines += ['# NOT IN THIS SCRIPT (%s):' % FAILED_GAP,
                      *('#   ' + text for text in row['a'][0].splitlines())]
        elif row['f'] == SIZE_FIELD:
            lines.append(_size_field_text(row))
        elif row['f'] == '#geo':
            lines.append('_geo_text(%s)' % _literal(row['a'][0]))
        else:
            lines.append(_call_text(row))
    if write:
        lines.append('')
        lines.append('gmsh.write(%s)' % _literal(write))
    lines.append('')
    lines.append('if __name__ == "__main__":')
    lines.append('    pass  # add gmsh.fltk.run() here to open the Gmsh window')
    lines.append('gmsh.finalize()')
    return Script('\n'.join(lines) + '\n', not gaps, gaps, _count(living))


# -- .geo -------------------------------------------------------------------- #

_KIND = {0: 'Point', 1: 'Curve', 2: 'Surface', 3: 'Volume'}


def _num(value) -> str:
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, int):
        return str(value)
    return repr(float(value))


def _list(values) -> str:
    return '{' + ', '.join(_num(v) for v in values) + '}'


def _dimtags(pairs) -> str:
    """``Volume{1, 2}; Surface{5};`` for ``[(3,1),(3,2),(2,5)]``."""
    by_dim: dict = {}
    for pair in pairs or []:
        by_dim.setdefault(int(pair[0]), []).append(int(pair[1]))
    return ' '.join('%s{%s};' % (_KIND[d], ', '.join(str(t) for t in tags))
                    for d, tags in sorted(by_dim.items()))


def _arg(row: dict, index: int, name: str, default=None):
    args = row.get('a', [])
    if len(args) > index:
        return args[index]
    return (row.get('k') or {}).get(name, default)


def _tag(row: dict, index: int) -> int:
    """The tag a creation call used: the argument, else what Gmsh returned."""
    given = _arg(row, index, 'tag', -1)
    if isinstance(given, int) and given > 0:
        return given
    result = row.get('r')
    return result if isinstance(result, int) else 0


def _quote(text) -> str:
    return '"%s"' % str(text).replace('\\', '\\\\').replace('"', '\\"')


def _point(row):
    return 'Point(%d) = {%s, %s, %s, %s};' % (
        _tag(row, 4), _num(_arg(row, 0, 'x', 0)), _num(_arg(row, 1, 'y', 0)),
        _num(_arg(row, 2, 'z', 0)), _num(_arg(row, 3, 'meshSize', 0.0)))


def _line(row):
    return 'Line(%d) = {%d, %d};' % (
        _tag(row, 2), _arg(row, 0, 'startTag'), _arg(row, 1, 'endTag'))


def _arc(row):
    return 'Circle(%d) = {%d, %d, %d};' % (
        _tag(row, 3), _arg(row, 0, 'startTag'), _arg(row, 1, 'centerTag'),
        _arg(row, 2, 'endTag'))


def _listed(word):
    def build(row):
        return '%s(%d) = %s;' % (word, _tag(row, 1), _list(_arg(row, 0, 'x', [])))
    return build


#: name -> (.geo word, ((index, kwarg) of each value), (tag index, kwarg))
_SOLIDS = {
    'addBox': ('Box', tuple(enumerate(('x', 'y', 'z', 'dx', 'dy', 'dz'))), 6),
    'addSphere': ('Sphere', ((0, 'xc'), (1, 'yc'), (2, 'zc'), (3, 'radius'),
                             (5, 'angle1'), (6, 'angle2'), (7, 'angle3')), 4),
    'addCylinder': ('Cylinder', tuple(enumerate((
        'x', 'y', 'z', 'dx', 'dy', 'dz', 'r'))) + ((8, 'angle'),), 7),
    'addCone': ('Cone', tuple(enumerate((
        'x', 'y', 'z', 'dx', 'dy', 'dz', 'r1', 'r2'))) + ((9, 'angle'),), 8),
    'addTorus': ('Torus', tuple(enumerate((
        'x', 'y', 'z', 'r1', 'r2'))) + ((6, 'angle'),), 5),
    'addWedge': ('Wedge', tuple(enumerate((
        'x', 'y', 'z', 'dx', 'dy', 'dz'))) + ((7, 'ltx'),), 6),
    'addRectangle': ('Rectangle', tuple(enumerate((
        'x', 'y', 'z', 'dx', 'dy'))) + ((6, 'roundedRadius'),), 5),
    'addDisk': ('Disk', tuple(enumerate((
        'xc', 'yc', 'zc', 'rx', 'ry'))), 5),
}
_SIMPLE = {'addPoint': _point, 'addLine': _line, 'addCircleArc': _arc,
           'addSpline': _listed('Spline'), 'addBSpline': _listed('BSpline'),
           'addBezier': _listed('Bezier'),
           'addCurveLoop': _listed('Curve Loop'),
           'addWire': _listed('Wire'),
           'addPlaneSurface': _listed('Plane Surface'),
           'addSurfaceLoop': _listed('Surface Loop'),
           'addVolume': _listed('Volume')}
_BOOLEANS = {'cut': 'BooleanDifference', 'fuse': 'BooleanUnion',
             'intersect': 'BooleanIntersection',
             'fragment': 'BooleanFragments'}


def _layers(row, count_index, heights_index, recombine_index) -> str:
    """The ``Layers{...}; Recombine;`` clauses of an extrusion call."""
    counts = _arg(row, count_index, 'numElements', []) or []
    heights = _arg(row, heights_index, 'heights', []) or []
    recombine = _arg(row, recombine_index, 'recombine', False)
    parts = []
    if counts:
        if heights:
            parts.append('Layers{ %s, %s };' % (_list(counts),
                                                _list(heights)))
        elif len(counts) == 1:
            parts.append('Layers{ %d };' % int(counts[0]))
        else:
            parts.append('Layers{ %s, %s };' % (
                _list(counts), _list([1.0] * len(counts))))
    if recombine:
        parts.append('Recombine;')
    return ' '.join(parts)


def _extrusion(last, row):
    """``Extrude {...} { Surface{1}; Layers{3}; }`` for extrude, revolve and
    twist (a translation plus a rotation), or ``None``."""
    a = row.get('a', [])
    if last == 'extrude':
        head = '{%s, %s, %s}' % (_num(a[1]), _num(a[2]), _num(a[3]))
        layers = _layers(row, 4, 5, 6)
    elif last == 'revolve':
        head = '{ {%s, %s, %s}, {%s, %s, %s}, %s }' % (
            _num(a[4]), _num(a[5]), _num(a[6]), _num(a[1]), _num(a[2]),
            _num(a[3]), _num(a[7]))
        layers = _layers(row, 8, 9, 10)
    elif last == 'twist':
        head = '{ {%s, %s, %s}, {%s, %s, %s}, {%s, %s, %s}, %s }' % (
            _num(a[4]), _num(a[5]), _num(a[6]), _num(a[7]), _num(a[8]),
            _num(a[9]), _num(a[1]), _num(a[2]), _num(a[3]), _num(a[10]))
        layers = _layers(row, 11, 12, 13)
    else:
        return None
    return 'Extrude %s { %s%s }' % (head, _dimtags(a[0]),
                                    (' ' + layers) if layers else '')


def _creation(name: str, row: dict) -> str:
    if name in _SIMPLE:
        return _SIMPLE[name](row)
    word, values, tag_index = _SOLIDS[name]
    given = []
    for index, kwarg in values:
        value = _arg(row, index, kwarg, None)
        if value is not None:
            given.append(value)
    return '%s(%d) = %s;' % (word, _tag(row, tag_index), _list(given))


_HEAD = ('// Written by FoamMesh from the Gmsh calls the session made.',
         '// Open it in Gmsh, or in FoamMesh with Reload script.')
_NOT_COMPLETE = '// This script is NOT complete: '
_OPTION_LINE = re.compile(r'\s*([A-Z]\w*(?:\.\w+)+)\s*=\s*[^;]+;\s*$')
_ONELAB_LINE = re.compile(
    r'foammesh_onelab_\d+ = Define(?:Number|String)\[ .*'
    r', Name ("(?:[^"\\]|\\.)*") \];$')


def _onelab_lines(calls: list) -> dict:
    """``{quoted name: statement}`` of the ONELAB values set by hand.

    DP-7827. ``DefineNumber[...]`` is an expression and needs a variable.
    Gmsh keeps the first value a parameter gets, so these lines come before
    anything that defines it, each with the value set last.
    """
    values = {}
    for position, row in enumerate(calls):
        f, a = row['f'], row.get('a', [])
        if f == 'onelab.clear':
            for name in [a[0]] if a and a[0] else list(values):
                values.pop(name, None)
        elif f in ('onelab.setNumber', 'onelab.setString') and len(a) > 1 \
                and a[1] and not (position and calls[position - 1]['f']
                                  == 'parser.setNumber') \
                and not a[0].startswith('ONELAB/'):
            values.pop(a[0], None)
            values[a[0]] = (f == 'onelab.setString', a[1][0])
    return {
        _quote(name): 'foammesh_onelab_%d = Define%s[ %s, Name %s ];' % (
            count, 'String' if text else 'Number',
            _quote(value) if text else _num(value), _quote(name))
        for count, (name, (text, value)) in enumerate(values.items(), 1)}


def _reloaded(calls: list) -> tuple:
    """``(lines, how many calls they are, the calls after them)`` when the
    model came from a reload.

    DP-7822. The person's own script replaced the model, so it stands for
    every call before it. What lives on in Gmsh across a reload comes first:
    the options set and the ONELAB values.
    """
    last = max((position for position, row in enumerate(calls)
                if row['f'] == '#geo' and (row.get('k') or {}).get('whole')),
               default=None)
    onelab = _onelab_lines(calls if last is None else calls[:last])
    if last is None:
        return list(onelab.values()), 0, calls      # they are in *calls*
    options = {}
    for row in calls[:last]:
        f, a = row['f'], row.get('a', [])
        if f in ('option.setNumber', 'option.setString') and a:
            options[a[0]] = '%s = %s;' % (
                a[0], _num(a[1]) if f.endswith('Number') else _quote(a[1]))
        elif f == '#geo':
            for line in a[0].splitlines():
                found = _OPTION_LINE.match(line)
                if found:
                    options[found[1]] = line.strip()
    text = []
    for line in calls[last]['a'][0].strip('\n').splitlines():
        found = _ONELAB_LINE.match(line)
        if line in _HEAD or line.startswith(_NOT_COMPLETE) or (
                found and found[1] in onelab):
            continue
        text.append(line)
    while text and not text[0].strip():
        del text[0]
    present = {line.strip() for line in text}
    kept = [line for line in options.values() if line not in present] \
        + list(onelab.values())
    return kept + text, len(kept) + 1, calls[last + 1:]


def to_geo(calls: list) -> Script:
    """The calls as a ``.geo`` script; calls without a statement are comments."""
    before, total, calls = _reloaded(_living(calls))
    total += _count(calls)
    out = [*_HEAD, '', *before]
    gaps = []
    names = {}                          # (dim, tag) -> name set later
    layer_views, views = _layer_views(calls), 0
    told = any(row is not None for row in layer_views.values())
    layer_tags = {row.get('r') for row in calls if row['f'] == 'view.add'
                  and _arg(row, 0, 'name') == _LAYER_VIEW}
    for row in calls:
        if row['f'] == 'model.setPhysicalName' and len(row.get('a', [])) >= 3:
            names[(int(row['a'][0]), int(row['a'][1]))] = row['a'][2]
    factory = ''

    def use(kernel):
        nonlocal factory
        if kernel != factory:
            out.append('SetFactory(%s);' % _quote(
                'OpenCASCADE' if kernel == 'occ' else 'Built-in'))
            factory = kernel

    def gap(row, why='no .geo statement'):
        gaps.append('%s: %s' % (row['f'], why))
        text = _call_text(row)
        out.append('// NOT IN THIS SCRIPT (%s): %s' % (
            why, text if len(text) <= 400 else text[:400] + ' ...'))

    skip, missing = -1, set()
    for position, row in enumerate(calls):
        if position == skip:
            continue
        f = row['f']
        a = row.get('a', [])
        if f == SIZE_FIELD:
            fields = {tag for tag in a[:2] if tag is not None}
            if a[2]:
                missing |= fields
                gaps.append(SIZE_FIELD_GAP)
                out.append('// NOT IN THIS SCRIPT: ' + SIZE_FIELD_GAP)
            else:
                missing -= fields
            continue
        if f.startswith('model.mesh.field.') and missing:
            row, a = _without_fields(row, missing)
            if row is None:
                continue
        if f == ON_READ_SURFACES:
            gaps.append(READ_SURFACES_GAP)
            out.append('// NOT THE SAME: ' + READ_SURFACES_GAP)
            continue
        if f == FAILED:
            gaps.append(FAILED_GAP)
            out += ['// NOT IN THIS SCRIPT (%s):' % FAILED_GAP,
                    *('//   ' + text for text in a[0].splitlines())]
            continue
        if row.get('omitted'):
            gap(row, 'its arguments were too large to keep')
            continue
        if f == 'parser.setNumber':
            # Parameter: Gmsh's own statement is  name = DefineNumber[ v,
            # Name "path/label" ];  (the session sets the parser value, then
            # the ONELAB value)
            following = calls[position + 1] if position + 1 < len(calls) \
                else None
            if following and following['f'] == 'onelab.setNumber':
                out.append('%s = DefineNumber[ %s, Name %s ];' % (
                    a[0], _num(a[1][0]), _quote(following['a'][0])))
                skip = position + 1
            else:
                out.append('%s = %s;' % (a[0], _num(a[1][0])))
            continue
        if f in ('onelab.setNumber', 'onelab.setString'):
            continue                    # at the top (_onelab_lines)
        if f == '#geo':
            out.append(a[0].rstrip())
            continue
        parts = f.split('.')
        last = parts[-1]
        kernel = parts[1] if len(parts) > 2 and parts[0] == 'model' and \
            parts[1] in ('occ', 'geo') else ''
        if f in ('option.setNumber', 'option.setColor'):
            if f == 'option.setNumber':
                out.append('%s = %s;' % (a[0], _num(a[1])))
            else:
                gap(row)
        elif f == 'option.setString':
            out.append('%s = %s;' % (a[0], _quote(a[1])))
        elif f == 'model.add':
            out.append('// model %s' % a[0] if a else '// model')
        elif f == 'clear':
            out.append('Delete All;')
            factory = ''
        elif f == 'merge':
            out.append('Merge %s;' % _quote(a[0]))
        elif kernel and last in ('synchronize',):
            continue
        elif kernel and last == 'setMaxTag' and int(a[0]) in _KIND:
            use(kernel)                 # DP-8476
            out.append('SetMaxTag %s(%d);' % (_KIND[int(a[0])], int(a[1])))
        elif kernel and last == 'removeAllDuplicates':
            use(kernel)
            out.append('Coherence;')
        elif f == 'model.removeEntities':
            out.append('%sDelete { %s }' % (
                'Recursive ' if _arg(row, 1, 'recursive', False) else '',
                _dimtags(a[0])))
        elif kernel == 'geo' and last == 'extrudeBoundaryLayer':
            # DP-7726. As a comment, the volume closed around its surfaces
            # named surfaces that were not there, and the script stopped.
            use('geo')
            using = ''
            if position in layer_views:
                filled = layer_views[position]
                if filled is None:
                    gap(row, 'the thickness of each place was not kept')
                else:
                    out.append(_view_text(filled))
                    using, views = ' Using View[%d];' % views, views + 1
            if _arg(row, 4, 'second', False):
                # DP-8067. Without it Gmsh joins these layers to the first
                # ones on the same surfaces and stops.
                using = ' Using Index[1];' + using
            made = [int(tag) for dim, tag in row.get('r') or [] if dim == 3]
            if made:
                # Gmsh numbers the volumes of a script after every one there
                # was, the session after those of this kernel.
                out.append('SetMaxTag Volume(%d);' % (min(made) - 1))
            out.append('Extrude { %s Layers{ %s, %s };%s%s }' % (
                _dimtags(a[0]), _list(a[1]), _list(a[2]),
                ' Recombine;' if _arg(row, 3, 'recombine', False) else '',
                using))
        elif f.startswith('view.') and told and (
                _arg(row, 0, 'name') == _LAYER_VIEW if f == 'view.add'
                else _arg(row, 0, 'tag') in layer_tags):
            continue                    # beside its extrusion
        elif kernel and last == 'importShapes':
            use('occ')
            out.append('Merge %s;' % _quote(a[0]))
        elif kernel and (last in _SIMPLE or last in _SOLIDS):
            use(kernel)
            out.append(_creation(last, row))
        elif kernel == 'occ' and last in _BOOLEANS:
            use('occ')
            # DP-9483. In a statement the faces of a body beside the body are
            # surfaces of their own, and the bodies are then not joined.
            bounds = {tuple(pair) for pair in row.get('bounds') or ()}
            objects, tools = ([pair for pair in part
                               if tuple(pair) not in bounds] for part in a[:2])
            remove_object = _arg(row, 3, 'removeObject', True)
            remove_tool = _arg(row, 4, 'removeTool', True)
            out.append('%s{ %s%s }{ %s%s }' % (
                _BOOLEANS[last], _dimtags(objects),
                ' Delete;' if remove_object else '',
                _dimtags(tools), ' Delete;' if remove_tool else ''))
        elif kernel and last in ('extrude', 'revolve', 'twist'):
            use(kernel)
            out.append(_extrusion(last, row))
        elif kernel == 'occ' and last in ('addCircle', 'addEllipse'):
            use('occ')
            if last == 'addCircle':
                axes = [v for v in (_arg(row, 7, 'zAxis', []),
                                    _arg(row, 8, 'xAxis', [])) if v]
                if axes:
                    gap(row, 'a circle with its own axes has no .geo '
                             'statement')
                else:
                    out.append('Circle(%d) = {%s, %s, %s, %s, %s, %s};' % (
                        _tag(row, 4), _num(a[0]), _num(a[1]), _num(a[2]),
                        _num(a[3]), _num(_arg(row, 5, 'angle1', 0.0)),
                        _num(_arg(row, 6, 'angle2', 6.283185307179586))))
            else:
                axes = [v for v in (_arg(row, 8, 'zAxis', []),
                                    _arg(row, 9, 'xAxis', [])) if v]
                if axes:
                    gap(row, 'an ellipse with its own axes has no .geo '
                             'statement')
                else:
                    out.append('Ellipse(%d) = {%s, %s, %s, %s, %s, %s, %s};'
                               % (_tag(row, 5), _num(a[0]), _num(a[1]),
                                  _num(a[2]), _num(a[3]), _num(a[4]),
                                  _num(_arg(row, 6, 'angle1', 0.0)),
                                  _num(_arg(row, 7, 'angle2',
                                            6.283185307179586))))
        elif kernel == 'occ' and last == 'addPipe':
            use('occ')
            if _arg(row, 2, 'trihedron', ''):
                gap(row, 'a pipe with a chosen trihedron has no .geo '
                         'statement')
            else:
                out.append('Extrude { %s } Using Wire {%d}' % (
                    _dimtags(a[0]), int(_arg(row, 1, 'wireTag'))))
        elif kernel == 'occ' and last == 'addThruSections':
            use('occ')
            plain = (_arg(row, 2, 'makeSolid', True)
                     and int(_arg(row, 4, 'maxDegree', -1)) == -1
                     and not _arg(row, 5, 'continuity', '')
                     and not _arg(row, 6, 'parametrization', '')
                     and not _arg(row, 7, 'smoothing', False))
            if plain:
                out.append('%sThruSections(%d) = %s;' % (
                    'Ruled ' if _arg(row, 3, 'makeRuled', False) else '',
                    _tag(row, 1), _list(a[0])))
            else:
                gap(row, 'a loft with these options has no .geo statement')
        elif kernel == 'occ' and last == 'addThickSolid':
            use('occ')
            out.append('ThickSolid(%d) = %s;' % (
                _tag(row, 3), _list([a[0]] + list(a[1]) + [a[2]])))
        elif kernel == 'occ' and last in ('fillet', 'chamfer'):
            use('occ')
            if last == 'fillet':
                if _arg(row, 3, 'removeVolume', True):
                    out.append('Fillet %s %s %s' % (
                        _list(a[0]), _list(a[1]), _list(a[2])))
                else:
                    gap(row, 'keeping the original volume has no .geo '
                             'statement')
            elif _arg(row, 4, 'removeVolume', True):
                out.append('Chamfer %s %s %s %s' % (
                    _list(a[0]), _list(a[1]), _list(a[2]), _list(a[3])))
            else:
                gap(row, 'keeping the original volume has no .geo '
                         'statement')
        elif kernel == 'geo' and last == 'splitCurve':
            gap(row, 'Split curve has no .geo statement')
        elif kernel == 'occ' and last in ('addBSplineFilling',
                                          'addBezierFilling'):
            # Plan 48 GB. BSpline Surface(n) = {loop}; is Gmsh's statement
            # for the default filling; it has no word for the type.
            use('occ')
            if _arg(row, 2, 'type', ''):
                gap(row, 'a filling with a chosen type (%s) has no .geo '
                         'statement' % _arg(row, 2, 'type', ''))
            else:
                out.append('%s Surface(%d) = {%d};' % (
                    'BSpline' if last == 'addBSplineFilling' else 'Bezier',
                    _tag(row, 1), int(a[0])))
        elif kernel == 'occ' and last in ('addBSplineSurface',
                                          'addBezierSurface',
                                          'addTrimmedSurface'):
            gap(row, 'a surface from control points, or a trimmed surface, '
                     'has no .geo statement')
        elif kernel == 'occ' and last == 'affineTransform':
            use('occ')
            out.append('Affine {%s} { %s }' % (
                ', '.join(_num(v) for v in a[1]), _dimtags(a[0])))
        elif kernel and last == 'copy':
            use(kernel)
            out.append('Duplicata { %s }' % _dimtags(a[0]))
        elif kernel == 'geo' and last in ('addCompoundSpline',
                                          'addCompoundBSpline'):
            use('geo')
            out.append('Compound %s(%d) = %s Using %d;' % (
                'Spline' if last == 'addCompoundSpline' else 'BSpline',
                _tag(row, 2), _list(a[0]),
                int(_arg(row, 1, 'numIntervals',
                         5 if last == 'addCompoundSpline' else 20))))
        elif kernel == 'geo' and last == 'addPolyline':
            gap(row, 'a polyline has no .geo statement')
        elif kernel == 'geo' and last == 'addPointOnGeometry':
            gap(row, 'a point on a geometry has no .geo statement')
        elif kernel == 'geo' and last == 'addGeometry':
            gap(row, 'a parametric geometry has no .geo statement')
        elif kernel and last == 'translate':
            use(kernel)
            out.append('Translate {%s, %s, %s} { %s }' % (
                _num(a[1]), _num(a[2]), _num(a[3]), _dimtags(a[0])))
        elif kernel and last == 'rotate':
            use(kernel)
            out.append('Rotate {{%s, %s, %s}, {%s, %s, %s}, %s} { %s }' % (
                _num(a[4]), _num(a[5]), _num(a[6]), _num(a[1]), _num(a[2]),
                _num(a[3]), _num(a[7]), _dimtags(a[0])))
        elif kernel and last == 'dilate':
            use(kernel)
            out.append('Dilate {{%s, %s, %s}, {%s, %s, %s}} { %s }' % (
                _num(a[1]), _num(a[2]), _num(a[3]), _num(a[4]), _num(a[5]),
                _num(a[6]), _dimtags(a[0])))
        elif kernel and last == 'remove':
            use(kernel)
            recursive = _arg(row, 1, 'recursive', False)
            out.append('%sDelete { %s }' % (
                'Recursive ' if recursive else '', _dimtags(a[0])))
        elif f == 'model.addPhysicalGroup':
            dim, tags = int(a[0]), a[1]
            tag = _arg(row, 2, 'tag', -1)
            tag = tag if isinstance(tag, int) and tag > 0 else (
                row.get('r') or 0)
            name = _arg(row, 3, 'name', '') or names.get((dim, tag), '')
            out.append('Physical %s(%s) = %s;' % (
                _KIND[dim], (_quote(name) + ', ' + str(tag)) if name else tag,
                _list(tags)))
        elif f == 'model.setPhysicalName':
            continue                    # folded into addPhysicalGroup
        elif f == 'model.mesh.setSize':
            points = [t for d, t in a[0] if d == 0]
            if points and len(points) == len(a[0]):
                out.append('MeshSize {%s} = %s;' % (
                    ', '.join(str(t) for t in points), _num(a[1])))
            else:
                gap(row, 'sizes only at points')
        elif f == 'model.mesh.setTransfiniteCurve':
            kind = _arg(row, 2, 'meshType', 'Progression') or 'Progression'
            coef = _arg(row, 3, 'coef', 1.0)
            out.append('Transfinite Curve {%s} = %d Using %s %s;' % (
                a[0], a[1], kind, _num(coef)))
        elif f == 'model.mesh.setTransfiniteSurface':
            corners = _arg(row, 2, 'cornerTags', [])
            arrangement = _arg(row, 1, 'arrangement', 'Left') or 'Left'
            out.append('Transfinite Surface {%s} = %s %s;' % (
                a[0], _list(corners), arrangement))
        elif f == 'model.mesh.setTransfiniteVolume':
            corners = _arg(row, 1, 'cornerTags', [])
            out.append('Transfinite Volume {%s} = %s;' % (
                a[0], _list(corners)))
        elif f == 'model.mesh.setRecombine' and int(a[0]) == 2:
            angle = _arg(row, 2, 'angle', 45.0)
            out.append('Recombine Surface {%s} = %s;' % (a[1], _num(angle)))
        elif f == 'model.mesh.setAlgorithm' and int(a[0]) == 2:
            out.append('MeshAlgorithm Surface {%s} = %s;' % (a[1], _num(a[2])))
        elif f == 'model.mesh.setSmoothing' and int(a[0]) == 2:
            out.append('Smoothing Surface {%s} = %s;' % (a[1], _num(a[2])))
        elif f == 'model.mesh.field.add':
            out.append('Field[%d] = %s;' % (_arg(row, 1, 'tag', 0) if
                                           _arg(row, 1, 'tag', 0) > 0 else
                                           row.get('r', 0), a[0]))
        elif f == 'model.mesh.field.setNumber':
            out.append('Field[%d].%s = %s;' % (a[0], a[1], _num(a[2])))
        elif f == 'model.mesh.field.setString':
            out.append('Field[%d].%s = %s;' % (a[0], a[1], _quote(a[2])))
        elif f == 'model.mesh.field.setNumbers':
            out.append('Field[%d].%s = %s;' % (a[0], a[1], _list(a[2])))
        elif f == 'model.mesh.field.setAsBackgroundMesh':
            out.append('Background Field = %d;' % a[0])
        elif f == 'model.mesh.field.remove':
            out.append('Delete Field[%d];' % a[0])
        elif f == 'model.mesh.field.setAsBoundaryLayer':
            out.append('BoundaryLayer Field = %d;' % a[0])
        elif f == 'model.mesh.generate':
            out.append('Mesh %d;' % int(_arg(row, 0, 'dim', 3)))
        elif f == 'model.mesh.clear' and not _arg(row, 0, 'dimTags', []):
            # DP-7726. As a comment, the mesh before it stayed in place and
            # the volumes were filled from its surfaces.
            out.append('Delete Meshes;')
        elif f == 'model.mesh.refine':
            out.append('RefineMesh;')
        elif f == 'model.mesh.recombine':
            out.append('RecombineMesh;')
        elif f == 'model.mesh.setOrder':
            out.append('SetOrder %d;' % int(a[0]))
        elif f == 'model.mesh.optimize':
            out.append('OptimizeMesh %s;' % _quote(a[0]))
        elif f == 'model.mesh.partition':
            out.append('PartitionMesh %d;' % int(a[0]))
        else:
            gap(row)
    out.append('')
    if gaps:
        count = len(gaps)
        out.insert(2, f'{_NOT_COMPLETE}'
                      f'{count_text(count, "call")} '
                      f'{agreeing(count, "has", "have")} no .geo '
                      f'statement and {agreeing(count, "is", "are")} '
                      f'{agreeing(count, "a comment", "comments")} below.')
    return Script('\n'.join(out) + '\n', not gaps, gaps, total)


def _without_fields(row: dict, missing: set) -> tuple:
    """``(row, its arguments)`` without the fields *missing* in the script;
    ``(None, [])`` for a call that has nothing left to say. A field that reads
    only such fields is missing too, and *missing* then holds it."""
    last, a = row['f'].rsplit('.', 1)[-1], list(row.get('a', []))
    if last == 'add':
        missing.discard(_tag(row, 1))
        return row, a
    if last == 'remove' and a[0] in missing:
        missing.discard(a[0])
        return row, a                       # its own statement is there
    if last == 'setNumber' and str(a[1]).startswith('InField') \
            and int(a[2]) in missing:
        missing.add(a[0])
    elif last == 'setNumbers' and a[1] == 'FieldsList':
        left = [tag for tag in a[2] if int(tag) not in missing]
        if not left:
            missing.add(a[0])
        a[2] = left
    if a and a[0] in missing:
        return None, []
    return dict(row, a=a), a


# -- files ------------------------------------------------------------------- #

def save_text(path: str | Path, text: str) -> str:
    """Write *text* to *path*, making the folder; the path as a string."""
    return str(write_text(path, text))                       # DP-7971


_PATH = re.compile(r'''(["'])((?:/|[A-Za-z]:[\\/])[^"'\n]+)\1''')
_LITERAL = re.compile(r"""'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*\"""")
_BESIDE = '''

def _beside(name):
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, name).replace(os.sep, '/')
'''


def save_script(path: str | Path, text: str, case_path, host_of) -> list:
    """Write the script *text* so that it can be opened anywhere (DP-7726).

    The geometry a script reads lies in the folder the case is worked on in,
    which is gone once the case is closed. Each such file is copied beside the
    script, which then reads the copy. *host_of*: the name on this computer of
    a path as Gmsh is given it. Returns the copies.
    """
    path, case = Path(path), Path(case_path or path.parent).resolve()
    copies, lasting = {}, {}
    for _quote_mark, written in _PATH.findall(text):
        if written in copies:
            continue
        host = host_of(written.replace('\\\\', '\\'))
        source = Path(host)
        if case_path and source.is_file() \
                and source.resolve().is_relative_to(case):
            copies[written] = _copy_beside(source, path)
        elif written.startswith(MOUNT_ROOT + '/') and host != written:
            lasting[written] = lasting_runtime_path(host)
    names = {written: copy.name for written, copy in copies.items()}
    # DP-8899. FoamMesh's own name of a folder with a space ends with WSL.
    # A quote is written so that it ends no string of either language.
    for written in sorted(lasting, key=len, reverse=True):
        text = text.replace(written, lasting[written].replace("'", "\\'")
                            if path.suffix.lower() == '.py'
                            else lasting[written])
    if path.suffix.lower() == '.py':
        text = _reading_beside(text, names)
    else:
        text = '\n'.join(_geo_beside(line, names)
                         for line in text.split('\n'))
    save_text(path, text)
    return list(copies.values())


def _copy_beside(source: Path, script: Path) -> Path:
    """A copy of *source* beside *script*; a file that is there already and
    holds something else is left alone."""
    count, wanted = 1, source.read_bytes()
    what = {'.pos': 'layers', '.npy': source.stem.replace('_', '-')}.get(
        source.suffix, 'geometry')
    while True:
        target = script.with_name(
            f'{script.stem}-{what}{"" if count == 1 else f"-{count}"}'
            f'{source.suffix}')
        if not target.exists():
            script.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            return target
        if target.read_bytes() == wanted:
            return target
        count += 1


def _geo_beside(line: str, names: dict) -> str:
    """Gmsh looks for a merged file beside the script, for others not."""
    for written, name in names.items():
        line = line.replace(f'"{written}"', _quote(name) if line.lstrip(
            ).startswith('Merge ') else f'StrCat(CurrentDirectory, '
                                        f'{_quote(name)})')
    return line


def _reading_beside(text: str, names: dict) -> str:
    if not names:
        return text

    def replaced(found):
        literal = found[0]
        for written, name in names.items():
            if literal[1:-1] == written:
                return f'_beside({name!r})'
            if written in literal:
                actual = written.replace('\\\\', '\\')
                literal += f'.replace({actual!r}, _beside({name!r}))'
        return literal

    return _LITERAL.sub(replaced, text).replace(
        'import gmsh\n', 'import gmsh\n' + _BESIDE, 1).replace(
        'files it reads keep the paths the session used',
        'the geometry it reads lies beside it', 1)


def model_geo_path(case_path: str | Path) -> Path:
    """Where an edited ``.geo`` of the model is kept for Reload script."""
    return Path(case_path) / 'foammesh' / 'gmsh' / 'model.geo'
