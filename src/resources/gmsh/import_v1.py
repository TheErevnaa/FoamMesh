"""Open, merge and reclassify on the resident Gmsh model (Plan 41 GN5).

Gmsh's ``File > Open`` and ``File > Merge``, and ``Mesh > Reclassify 2D``,
``Create topology`` and ``Create geometry``, as functions on the session's
model.  Runs inside the session process, next to ``session_v1``.

Everything here was measured on Gmsh 4.15.2 (2026-10-10):

* ``gmsh.merge`` picks the reader from the extension.  ``.inp`` has no reader
  in this build: the file falls into the ``.geo`` parser, which fails with a
  syntax error.  The extension is therefore refused here, before the parser
  sees it.
* ``Geometry.OCCTargetUnit`` exists (a string option, empty by default) and
  works on STEP and IGES: they carry their unit and the importer converts to
  the target (empty is millimetre; ``M`` makes a 10 mm edge 0.01).  Setting it
  back to the empty string does NOT undo an earlier unit -- the Open CASCADE
  parameter sticks -- so ``MM`` is set explicitly.  BREP
  carries no unit, so the option does nothing there and ``Geometry.OCCScaling``
  is the only handle.
* A mesh file imports as discrete entities with elements; the surface mesh of
  a closed shell is turned back into something meshable by dropping the
  volumes, ``classifySurfaces`` + ``createGeometry``, and a surface loop.
"""
from __future__ import annotations

import math
import os
import re

import mesh_unit_v1
from geometry_build_v1 import numbers_of_their_own
from round_patches import keep_borders

#: extension -> kind.  ``cad`` reads through Open CASCADE, ``geo`` through the
#: script parser, ``tessellation`` is a triangulated surface, ``mesh`` a mesh
#: with elements (and often physical groups).
KINDS = {
    '.step': 'cad', '.stp': 'cad', '.iges': 'cad', '.igs': 'cad',
    '.brep': 'cad', '.xao': 'cad',
    # DP-6550: Gmsh's other BREP extensions (read with format 'brep')
    '.brp': 'cad', '.rle': 'cad',
    '.geo': 'geo', '.geo_unrolled': 'geo',
    '.stl': 'tessellation', '.obj': 'tessellation', '.ply': 'tessellation',
    '.ply2': 'tessellation', '.off': 'tessellation',
    '.msh': 'mesh', '.med': 'mesh', '.cgns': 'mesh', '.unv': 'mesh',
    '.bdf': 'mesh', '.mesh': 'mesh', '.vtk': 'mesh', '.nii': 'mesh',
}
REFUSED = {
    '.inp': 'this Gmsh build (4.15.2) writes Abaqus INP but has no reader for '
            'it, so the file would be handed to the .geo parser and fail',
}
#: DP-6550. BREP under each extension Gmsh gives it; it carries no unit.
BREP_ALIASES = ('.brp', '.rle')
BREP_EXTENSIONS = ('.brep',) + BREP_ALIASES
DEFAULT_UNIT = 'MM'    # Open CASCADE's own default; '' means this
UNITS = ('', 'UM', 'MM', 'CM', 'M', 'KM', 'FT')


class ImportError_(ValueError):
    """A refusal that says why."""


def extension(path: str) -> str:
    name = os.path.basename(path).lower()
    if name.endswith('.nii.gz'):
        return '.nii'
    return os.path.splitext(name)[1]


def kind_of(path: str) -> str:
    ext = extension(path)
    if ext in REFUSED:
        raise ImportError_(f'{ext} cannot be opened: {REFUSED[ext]}')
    if ext not in KINDS:
        raise ImportError_(
            f'{ext or "this file"} is not a format Gmsh reads: '
            + ', '.join(sorted(KINDS)))
    return KINDS[ext]


def counts(gmsh) -> dict:
    return {str(d): len(gmsh.model.getEntities(d)) for d in range(4)}


def _mesh_summary(gmsh) -> dict:
    nodes = len(gmsh.model.mesh.getNodes()[0])
    elements = 0
    for dim in range(4):
        for d, t in gmsh.model.getEntities(dim):
            for tags in gmsh.model.mesh.getElements(d, t)[1]:
                elements += len(tags)
    return {'nodes': nodes, 'elements': elements}


def _views(gmsh) -> int:
    try:
        return len(getattr(gmsh, '_t', gmsh).view.getTags())
    except Exception:                                     # noqa: BLE001
        return 0


def refuse_unread(gmsh, path: str, mode: str, before: tuple,
                  after: tuple) -> None:
    """Refuse a file Gmsh passed over without a word (DP-8145).

    MEASURED (4.15.2): ``merge`` of a .ply holding one line of text returns
    as for a surface, with nothing read. *before* and *after* are what the
    model held round the read.
    """
    if after != before:
        return
    name = os.path.basename(path)
    if mode == 'merge':
        raise ImportError_(f'Nothing was read from {name}: it holds no '
                           'geometry and no mesh that is not in the model '
                           'already. The model is as it was.')
    raw = getattr(gmsh, '_t', gmsh)
    raw.clear()
    raw.model.add(os.path.splitext(name)[0] or 'foammesh')
    raise ImportError_(f'Nothing was read from {name}: it holds no geometry '
                       'and no mesh in the format its name stands for. The '
                       'Gmsh model is empty now.')


def _bbox(gmsh):
    try:
        return [float(v) for v in gmsh.model.getBoundingBox(-1, -1)]
    except Exception:                                     # noqa: BLE001
        return []


def _groups(gmsh) -> list:
    return [{'dim': int(d), 'tag': int(t),
             'name': gmsh.model.getPhysicalName(d, t).strip()}
            for d, t in gmsh.model.getPhysicalGroups()]


def classify_arguments(angle=40.0, boundary=True, reparametrize=True,
                       curve_angle=180.0, export_discrete=True) -> tuple:
    """Degrees to radians; ``curve_angle`` of 180 or more means "no split"."""
    angle = float(angle)
    curve_angle = float(curve_angle)
    if not 0.0 < angle <= 180.0:
        raise ImportError_('the classification angle must be between 0 and '
                           '180 degrees')
    if not 0.0 < curve_angle <= 180.0:
        raise ImportError_('the curve angle must be between 0 and 180 degrees')
    return (angle * math.pi / 180.0, bool(boundary), bool(reparametrize),
            curve_angle * math.pi / 180.0, bool(export_discrete))


def prime_unit(gmsh) -> None:
    """Construct the Open CASCADE IGES reader without reading anything.

    MEASURED (DP-60 in the runner, repeated here on a fresh process): with
    ``Geometry.OCCTargetUnit`` set, an IGES import raises "Could not set
    OpenCASCADE target unit" unless a STEP or IGES reader was constructed
    first -- Gmsh's STEP path builds its reader before applying the unit, its
    IGES path does not.  Reading one empty ``.iges`` builds the reader and
    nothing else.
    """
    import tempfile
    current = gmsh.model.getCurrent()
    gmsh.model.add('__foammesh_occ_unit_prime__')
    try:
        with tempfile.TemporaryDirectory() as directory:
            empty = os.path.join(directory, 'prime.iges')
            open(empty, 'wb').close()
            try:
                gmsh.model.occ.importShapes(empty)
            except Exception:                             # noqa: BLE001
                pass
    finally:
        gmsh.model.remove()
        gmsh.model.setCurrent(current)


def set_target_unit(gmsh, unit: str) -> None:
    """``Geometry.OCCTargetUnit``, priming the reader first when it refuses."""
    try:
        gmsh.option.setString('Geometry.OCCTargetUnit', unit)
        return
    except Exception:                                     # noqa: BLE001
        prime_unit(gmsh)
    gmsh.option.setString('Geometry.OCCTargetUnit', unit)


def mesh_to_metres(gmsh, scale: float) -> None:
    """DP-7373. Bring the mesh just read to metres, *scale* metres per unit.

    MEASURED (4.15.2): a file written with ``Mesh.ScalingFactor`` keeps the
    transform of a periodic pair in metres. Reading MSH 4 moves the slave's
    nodes to ``transform * master``, which is then off by the unit, so each
    slave is moved back onto its master's image, master first.
    """
    mesh = gmsh.model.mesh
    mesh.affineTransform([scale, 0, 0, 0, 0, scale, 0, 0, 0, 0, scale, 0])
    settled = set()

    def settle(dim, tag):
        if (dim, tag) in settled:
            return
        settled.add((dim, tag))
        master, nodes, masters, affine = mesh.getPeriodicNodes(
            dim, tag, True)
        if int(master) == tag or len(affine) != 16:
            return
        settle(dim, int(master))
        own = mesh.getNodes(dim, tag)[0]
        pairs = dict(zip(map(int, nodes), map(int, masters)))
        node = next((int(n) for n in own if int(n) in pairs), None)
        if node is None:
            return
        here = mesh.getNode(node)[0]
        there = [*mesh.getNode(pairs[node])[0], 1.0]
        off = [sum(affine[4 * row + col] * there[col] for col in range(4))
               - here[row] for row in range(3)]
        mesh.affineTransform([1, 0, 0, off[0], 0, 1, 0, off[1],
                              0, 0, 1, off[2]], [(dim, tag)])

    for dim, tag in gmsh.model.getEntities():
        settle(int(dim), int(tag))


def declare_pair(gmsh, dim: int, tag: int, master: int, affine) -> bool:
    """Make entity *tag* the periodic copy of *master*; whether it is one.

    DP-9464. MEASURED (Gmsh 4.15.2): on a mesh that was read from a file,
    Gmsh matches the edges of the two sides anew. Of a turned pair it takes
    the wrong edges and moves nodes onto them: cells inside out, and a side
    of 0.5756 m2 for 0.6 m2. Reading a file with that pair does the same
    again. Such a pair is left out, and every node stays where it was.
    """
    import numpy as np
    mesh = gmsh.model.mesh

    def places():
        found = {}
        for kind in mesh.getElementTypes(dim, tag):
            nodes, spots, _uv = mesh.getNodesByElementType(kind, tag, False)
            found.update(zip(nodes.tolist(), spots.reshape(-1, 3)))
        return found

    was = places() if dim else {}
    mesh.setPeriodic(dim, [tag], [master], affine)
    now = places() if dim else {}
    reach = 1e-9 * max((float(np.abs(spot).max()) for spot in was.values()),
                       default=0.0)
    moved = [node for node, spot in was.items()
             if np.abs(now[node] - spot).max() > reach]
    if not moved:
        return True
    mesh.setPeriodic(dim, [tag], [tag], [1., 0, 0, 0, 0, 1, 0, 0,
                                         0, 0, 1, 0, 0, 0, 0, 1])
    for node in moved:
        mesh.setNode(node, was[node], [])
    gmsh.logger.write(
        f'the periodic pair of entity {tag} and {master} of dimension {dim} '
        f'is not kept: it would have moved {len(moved)} nodes', 'warning')
    return False


def settle_sections(gmsh, scale: float = 1.0) -> None:
    """Take in the sections of an ``.msh`` Gmsh only carries along.

    MEASURED (Gmsh 4.15.2): the remarks of a file, and the periodic pairs of
    one older than version 3, are kept as text and written again as they
    were. The remark of the old unit is then wrong, and the pairs, in their
    old form, make an MSH 4 file no program can read, Gmsh included.
    *scale* brings the distances of the pairs to metres.
    """
    model = gmsh.model
    for name in list(model.getAttributeNames()):
        if name == 'Comments':
            lines = list(model.getAttribute(name))
            kept = mesh_unit_v1.without_unit(lines)
            if len(kept) != len(lines):
                model.removeAttribute(name)
                if kept:
                    model.setAttribute(name, kept)
        elif name == 'Periodic':
            lines = [line.split() for line in model.getAttribute(name)]
            model.removeAttribute(name)
            at = 1
            for _link in range(int(lines[0][0])):
                dim, tag, master = (int(word) for word in lines[at])
                affine = [1., 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
                at += 1
                if lines[at][0] == 'Affine':
                    if len(lines[at]) == 17:
                        affine = [float(word) for word in lines[at][1:]]
                    at += 1
                at += 1 + int(lines[at][0])
                for place in (3, 7, 11):
                    affine[place] *= scale
                try:
                    declare_pair(gmsh, dim, tag, master, affine)
                except Exception as error:                   # noqa: BLE001
                    gmsh.logger.write(
                        f'the periodic pair of entity {tag} and {master} of '
                        f'dimension {dim} is not kept: {error}', 'warning')


def _periodic(gmsh) -> dict:
    """``{slave entity: (its master, the transform)}`` of the model."""
    found = {}
    for dim, tag in gmsh.model.getEntities():
        master, _nodes, _masters, affine = gmsh.model.mesh.getPeriodicNodes(
            dim, tag)
        if int(master) != int(tag) and len(affine) == 16:
            found[int(dim), int(tag)] = (int(master), [float(v)
                                                       for v in affine])
    return found


def merge_in_metres(gmsh, path: str, scale: float) -> None:
    """DP-7401, DP-7404. Read a mesh of *scale* metres per unit into a model
    in metres.

    The new nodes can land in entities the model has already, so what is
    there is brought to the unit of the file for the read, and all of it back
    to metres after. The transforms of a file that says its unit are in that
    unit; the model's are set in metres again.
    """
    def bring(factor):
        gmsh.model.mesh.affineTransform(
            [factor, 0, 0, 0, 0, factor, 0, 0, 0, 0, factor, 0])

    held = bool(len(gmsh.model.mesh.getNodes()[0]))
    said = mesh_unit_v1.metres_per_unit(path) != 1.0
    before = _periodic(gmsh) if held else {}
    if held:
        bring(1.0 / scale)
    try:
        gmsh.merge(path)
    except Exception:
        if held:
            bring(scale)
        raise
    if not said:
        mesh_to_metres(gmsh, scale)
        settle_sections(gmsh)
        return
    bring(scale)
    if mesh_unit_v1.metre_transforms(path):
        settle_sections(gmsh)
        return
    for (dim, tag), (master, affine) in _periodic(gmsh).items():
        if before.get((dim, tag)) != (master, affine):
            for place in (3, 7, 11):
                affine[place] *= scale
            declare_pair(gmsh, dim, tag, master, affine)
    settle_sections(gmsh, scale)


def refuse_endless_merge(path: str) -> None:
    """DP-7822. A script that reads itself, which Gmsh does without end.

    One that asks an ``If`` first may stop by itself, and is left to Gmsh.
    """
    with open(path, encoding='utf-8', errors='replace') as handle:
        text = re.sub(r'/\*.*?\*/|//[^\n]*', '', handle.read(), flags=re.S)
    text = re.split(r'\bIf\s*\(', text)[0]
    for name in re.findall(r'\b(?:Merge|Include)\s*"([^"]+)"', text):
        if (os.path.realpath(os.path.join(os.path.dirname(path), name))
                == os.path.realpath(path)):
            raise ImportError_(
                f'the script reads itself (Merge "{name}"), which would '
                'never end; take that line out')


#: What :func:`_held` says of an empty model.
_NOTHING = ((0, 0, 0, 0), 0, 0, 0, 0)


def _held(gmsh, mesh: dict | None = None) -> tuple:
    mesh = mesh or _mesh_summary(gmsh)
    return (tuple(counts(gmsh).values()), mesh['nodes'], mesh['elements'],
            len(_groups(gmsh)), _views(gmsh))


def open_file(gmsh, path: str, mode: str = 'open', *, unit: str = '',
              scaling: float = 1.0, classify=None,
              metres_per_unit: float = 1.0) -> dict:
    """File > Open (replace the model) or File > Merge (add to it).

    *classify*: for a tessellation, an optional dict of ``reclassify``
    arguments run straight after the read (the STL classification of
    ``Mesh > Reclassify 2D`` at import time).

    *metres_per_unit* (DP-7373): the unit of a mesh file FoamMesh wrote
    itself; the mesh is brought to metres.
    """
    if mode not in ('open', 'merge'):
        raise ImportError_('mode must be open or merge')
    kind = kind_of(path)
    if unit not in UNITS:
        raise ImportError_(
            'unit %r is not accepted by Open CASCADE here; use one of %s'
            % (unit, ', '.join(repr(u) for u in UNITS)))
    if not os.path.isfile(path):
        raise ImportError_(f'{path} does not exist')
    scaling = float(scaling)
    if scaling <= 0.0:
        raise ImportError_('the scale factor must be positive')
    if kind == 'geo':
        refuse_endless_merge(path)
    if mode == 'open':
        gmsh.clear()
        stem = os.path.splitext(os.path.basename(path))[0] or 'foammesh'
        gmsh.model.add(stem)
    before, held = counts(gmsh), _held(gmsh)
    applied = {'unit': None, 'scaling': None}
    if kind == 'cad' and extension(path) != '.xao':
        # MEASURED: an empty string does not restore the default once a unit
        # was set -- the Open CASCADE parameter sticks.  Say MM explicitly,
        # and put it back after the read so a later import is not surprised.
        # BREP carries no unit, so the option is left alone for it.
        if extension(path) in ('.iges', '.igs'):
            prime_unit(gmsh)
        if extension(path) not in BREP_EXTENSIONS:
            set_target_unit(gmsh, unit or DEFAULT_UNIT)
        gmsh.option.setNumber('Geometry.OCCScaling', scaling)
        # DP-7582. The faces beside a file's solids come in too, as with
        # Gmsh's own File > Open (MEASURED: 7 surfaces, and 6 without).
        applied = {'unit': gmsh.option.getString('Geometry.OCCTargetUnit'),
                   'scaling': gmsh.option.getNumber('Geometry.OCCScaling')}
        try:
            with numbers_of_their_own(gmsh):              # DP-8476
                if extension(path) in BREP_ALIASES:
                    # DP-6550: the Gmsh API's ``format`` argument names the
                    # reader when the extension is not one importShapes knows
                    created = gmsh.model.occ.importShapes(
                        path, highestDimOnly=False, format='brep')
                else:
                    created = gmsh.model.occ.importShapes(
                        path, highestDimOnly=False)
        finally:
            gmsh.option.setNumber('Geometry.OCCScaling', 1.0)
            if extension(path) not in BREP_EXTENSIONS:
                set_target_unit(gmsh, DEFAULT_UNIT)
        gmsh.model.occ.synchronize()
    else:
        try:
            if float(metres_per_unit) != 1.0:
                merge_in_metres(gmsh, path, float(metres_per_unit))
            else:
                gmsh.merge(path)
                if extension(path) == '.msh':
                    settle_sections(gmsh)
        except Exception:
            if kind == 'geo' and mode == 'open':
                # DP-7821. Half a script is no model: leave the empty one
                # that is written down.
                raw = getattr(gmsh, '_t', gmsh)
                raw.clear()
                raw.model.add(stem)
            raise
        if kind in ('geo', 'cad'):
            # the script / XAO builds in the geometry kernels; both need the
            # model synchronised (geo first: occ.synchronize would drop a
            # built-in kernel model that has not been)
            gmsh.model.geo.synchronize()
            gmsh.model.occ.synchronize()
    mesh = _mesh_summary(gmsh)
    if kind != 'geo':                # a script may set options alone
        refuse_unread(gmsh, path, mode, held if mode == 'merge'
                      else _NOTHING, _held(gmsh, mesh))
    result = {'kind': kind, 'mode': mode, 'path': path,
              'entities': counts(gmsh), 'added': {
                  d: counts(gmsh)[d] - before[d] for d in before},
              'groups': _groups(gmsh), 'bbox': _bbox(gmsh),
              'applied': applied}
    result.update(mesh)
    result['has_mesh'] = result['elements'] > 0
    if kind == 'tessellation' and classify:
        result['reclassified'] = reclassify(gmsh, **classify)
    return result


def reclassify(gmsh, angle=40.0, boundary=True, reparametrize=True,
               curve_angle=180.0, export_discrete=True,
               create_geometry=True, dim_tags=None) -> dict:
    """Mesh > Reclassify 2D with every argument of ``classifySurfaces``."""
    args = classify_arguments(angle, boundary, reparametrize, curve_angle,
                              export_discrete)
    if not gmsh.model.getEntities(2):
        raise ImportError_('there are no surfaces to reclassify; open a '
                           'surface mesh first')
    before = counts(gmsh)
    keep_borders(gmsh, float(angle))                        # DP-8968
    gmsh.model.mesh.classifySurfaces(*args)
    if create_geometry:
        gmsh.model.mesh.createGeometry(
            [tuple(item) for item in dim_tags] if dim_tags else [])
    return {'before': before, 'after': counts(gmsh),
            'args': {'angle': float(angle), 'boundary': bool(boundary),
                     'reparametrize': bool(reparametrize),
                     'curve_angle': float(curve_angle),
                     'export_discrete': bool(export_discrete),
                     'create_geometry': bool(create_geometry)}}


def create_topology(gmsh, make_simply_connected=True,
                    export_discrete=True) -> dict:
    """Mesh > Create topology."""
    before = counts(gmsh)
    gmsh.model.mesh.createTopology(bool(make_simply_connected),
                                   bool(export_discrete))
    return {'before': before, 'after': counts(gmsh),
            'args': {'make_simply_connected': bool(make_simply_connected),
                     'export_discrete': bool(export_discrete)}}


def create_geometry(gmsh, dim_tags=None) -> dict:
    """Mesh > Create geometry (a parametrisation for discrete entities)."""
    before = counts(gmsh)
    gmsh.model.mesh.createGeometry(
        [tuple(item) for item in dim_tags] if dim_tags else [])
    return {'before': before, 'after': counts(gmsh),
            'args': {'dim_tags': [list(i) for i in dim_tags or []]}}


def remesh_surfaces(gmsh, angle=40.0, curve_angle=180.0,
                    size: float = 0.0) -> dict:
    """Turn the closed surface mesh of the model into a meshable volume.

    The recipe the native GUI user follows by hand: drop the volume entities
    (their elements go with them), classify the surfaces and parametrise them,
    close them with one surface loop and one volume.  The caller then
    generates the 3D mesh.
    """
    volumes = [tag for _d, tag in gmsh.model.getEntities(3)]
    for tag in volumes:
        gmsh.model.mesh.clear([(3, tag)])
    if volumes:
        gmsh.model.removeEntities([(3, tag) for tag in volumes])
    reclassify(gmsh, angle=angle, curve_angle=curve_angle)
    surfaces = [tag for _d, tag in gmsh.model.getEntities(2)]
    if not surfaces:
        raise ImportError_('there are no surfaces to close into a volume')
    loop = gmsh.model.geo.addSurfaceLoop(surfaces)
    volume = gmsh.model.geo.addVolume([loop])
    gmsh.model.geo.synchronize()
    if size and float(size) > 0.0:
        gmsh.option.setNumber('Mesh.MeshSizeMax', float(size))
    return {'surfaces': len(surfaces), 'volume': int(volume),
            'entities': counts(gmsh)}
