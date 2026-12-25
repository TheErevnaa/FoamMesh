#!/usr/bin/env python3
"""Apply the per-entity meshing controls in any Gmsh runtime (Plan 41 GN9).

Shared by the batch runner and the resident session.  Input is the list the
host derives from the stored rows (``core/gmsh/entity_controls``)::

    {"name": "baffle", "kind": "embed", "dim": 2, "tags": [7], "enabled": true,
     "params": [["in_dim", 3.0], ["in_tag", 1.0]]}

Every call reaches Gmsh as written; where Gmsh has a getter the value is read
back (``getEmbedded``, the two compound options), and where it has none the
ledger says so.  The geometry-side measurement after meshing (triangles and
quadrangles on a surface) is ``families``.
"""
from __future__ import annotations

try:
    from quantities import names_text
except ImportError:         # this file is also loaded alone, by its path
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from quantities import names_text

#: Gmsh element type numbers.
TRIANGLE, QUADRANGLE = 2, 3


class BuildError(ValueError):
    """Gmsh rejected a control, or an entity it names is not in the model."""


def _dimtag_words(dim: int) -> str:
    return ('point', 'curve', 'surface', 'volume')[dim]


def _params(op) -> dict:
    return {n: v for n, v in op.get('params') or ()}


def _check_entities(gmsh, ops) -> None:
    present = {(int(d), int(t)) for d, t in gmsh.model.getEntities()}
    for op in ops:
        if not op.get('enabled', True):
            continue
        dim, params = int(op['dim']), _params(op)
        wanted = [(dim, int(t)) for t in op['tags']]
        if op['kind'] == 'embed':
            wanted.append((int(params['in_dim']), int(params['in_tag'])))
        missing = [d for d in wanted if d not in present]
        if missing:
            raise BuildError(
                f'entity control {op["name"]!r}: the model has no '
                + names_text(f'{_dimtag_words(d)} {t}' for d, t in missing)
                + ' (the entities come from the geometry as it was imported '
                'or built)')


def apply(gmsh, ops) -> dict:
    """Set every enabled control.  Returns ``applied``: one entry per call,
    ``(name, option, requested, effective)``."""
    ops = [dict(op) for op in ops or ()]
    _check_entities(gmsh, ops)
    mesh = gmsh.model.mesh
    applied: list = []
    for op in ops:
        if not op.get('enabled', True):
            continue
        name, kind, dim = op['name'], op['kind'], int(op['dim'])
        tags = [int(t) for t in op['tags']]
        params = _params(op)
        try:
            if kind == 'embed':
                in_dim, in_tag = int(params['in_dim']), int(params['in_tag'])
                mesh.embed(dim, tags, in_dim, in_tag)
                have = {(int(d), int(t))
                        for d, t in mesh.getEmbedded(in_dim, in_tag)}
                got = [t for t in tags if (dim, t) in have]
                if len(got) != len(tags):
                    raise BuildError(
                        f'entity control {name!r}: Gmsh did not keep '
                        f'{_dimtag_words(dim)} '
                        + names_text(str(t) for t in tags if t not in got)
                        + f' embedded in {_dimtag_words(in_dim)} {in_tag}')
                applied.append((name, 'embed', f'{tags} in {in_dim}:{in_tag}',
                                f'embedded {sorted(got)}'))
            elif kind == 'recombine':
                for tag in tags:
                    mesh.setRecombine(2, tag, float(params['angle']))
                applied.append((name, 'recombine',
                                f'{tags} angle {params["angle"]:g}',
                                'set (Gmsh has no getter)'))
            elif kind == 'algorithm':
                for tag in tags:
                    mesh.setAlgorithm(2, tag, int(params['value']))
                # DP-8500. Also on a face rebuilt beside the layers.
                try:
                    from stages import empty_faces
                except ImportError:     # DP-8487. The window: its session
                    pass                # notes what it is asked to set.
                else:
                    empty_faces.own(gmsh, tags, params['value'])
                applied.append((name, 'algorithm',
                                f'{tags} = {int(params["value"])}',
                                'set (Gmsh has no getter)'))
            elif kind == 'smoothing':
                for tag in tags:
                    mesh.setSmoothing(2, tag, int(params['steps']))
                applied.append((name, 'smoothing',
                                f'{tags} = {int(params["steps"])}',
                                'set (Gmsh has no getter)'))
            elif kind == 'sizeFromBoundary':
                for tag in tags:
                    mesh.setSizeFromBoundary(2, tag, int(params['on']))
                applied.append((name, 'sizeFromBoundary',
                                f'{tags} = {int(params["on"])}',
                                'set (Gmsh has no getter)'))
            elif kind == 'reverse':
                for tag in tags:
                    mesh.setReverse(dim, tag, True)
                applied.append((name, 'reverse', f'{_dimtag_words(dim)} {tags}',
                                'set (Gmsh has no getter)'))
            elif kind == 'outwardOrientation':
                for tag in tags:
                    mesh.setOutwardOrientation(tag)
                applied.append((name, 'outwardOrientation', f'volume {tags}',
                                'set (Gmsh has no getter)'))
            elif kind == 'compound':
                for option, key in (('Mesh.CompoundClassify', 'classify'),
                                    ('Mesh.CompoundMeshSizeFactor',
                                     'size_factor')):
                    wanted = float(params[key])
                    gmsh.option.setNumber(option, wanted)
                    applied.append((name, option, wanted,
                                    gmsh.option.getNumber(option)))
                mesh.setCompound(dim, tags)
                applied.append((name, 'compound',
                                f'{_dimtag_words(dim)} {tags}',
                                'set (Gmsh has no getter)'))
            else:
                raise BuildError(f'entity control {name!r}: unknown kind '
                                 f'{kind!r}')
        except BuildError:
            raise
        except Exception as error:                      # noqa: BLE001
            raise BuildError(
                f'entity control {name!r} ({kind}): Gmsh refused: {error}'
            ) from error
    return {'applied': applied, 'count': len([o for o in ops
                                              if o.get('enabled', True)])}


#: DP-7105. Controls on a surface's own mesh: they follow a patch onto the
#: face the boundary-layer step rebuilds in its place.
FOLLOW_REBUILT = frozenset({'recombine', 'algorithm', 'smoothing',
                            'sizeFromBoundary', 'reverse', 'compound'})


def _refuse_on_layer_bases(op, bases) -> None:
    """A Reverse or a Compound on a surface the boundary layer grows from.

    The layer is extruded along the normal of its base's own mesh, so a
    reversed base grows its layer out of the domain, and a compound
    re-parametrises the bases into one discrete surface the extrusion does
    not stand on. Both ended a run on the duct with no mesh and only the
    3D mesher's complaint to read.
    """
    kind, dim = op['kind'], int(op['dim'])
    if dim != 2 or kind not in ('reverse', 'compound'):
        return
    on_base = sorted(int(t) for t in op['tags'] if int(t) in bases)
    if not on_base:
        return
    words = names_text(str(t) for t in on_base)
    if kind == 'reverse':
        raise BuildError(
            f'entity control {op["name"]!r} (Reverse) is on surface {words}, '
            'which grows a boundary layer: the layer is grown along the '
            'normal of that surface\'s mesh, so reversing it grows the layer '
            'out of the domain. Remove the row or grow no layer on that '
            'surface.')
    raise BuildError(
        f'entity control {op["name"]!r} (Compound) includes surface {words}, '
        'which grows a boundary layer: a compound is meshed as one '
        're-parametrised surface, and the layer cannot be grown from it. '
        'Remove the row, or leave the layered surfaces out of the compound.')


def carry_over_layers(gmsh, ops, replaced, rebuilt, bases, edges=()) -> dict:
    """DP-7105. Set the surface controls again on the faces the boundary-layer
    step rebuilt in place of the patches they named.

    *replaced* maps each removed patch to what stands in for it (laterals
    and rebuilt face), *rebuilt* is the set of rebuilt faces, *bases* the
    surfaces the layer grows from, *edges* ``{edge: its new edge}`` between
    two rebuilt patches (DP-8133). A control set on a patch the layer step
    deleted was lost with it: Surface smoothing, Surface algorithm and
    Recombine surface on such a patch left the mesh unchanged.

    Returns ``carried`` (name, the old
    entities, the new ones) and ``dropped`` (name,
    tags with no rebuilt face).  Raises :class:`BuildError` for a control
    the layer cannot be grown with.
    """
    replaced = {int(k): [int(t) for t in v] for k, v in (replaced or {}).items()}
    rebuilt = {int(t) for t in rebuilt or ()}
    bases = {int(t) for t in bases or ()}
    edges = {int(k): [int(v)] for k, v in dict(edges).items()}
    stands = {1: (edges, {v for new in edges.values() for v in new}),
              2: (replaced, rebuilt)}
    carried, dropped, again = [], [], []
    for op in ops or ():
        if not op.get('enabled', True):
            continue
        _refuse_on_layer_bases(op, bases)
        if int(op['dim']) not in stands or op['kind'] not in FOLLOW_REBUILT:
            continue
        replaced, rebuilt = stands[int(op['dim'])]
        tags = [int(t) for t in op['tags']]
        moved = [t for t in tags if t in replaced]
        if not moved:
            continue
        if op['kind'] == 'compound' and int(op['dim']) == 2:
            # DP-8902. MEASURED (4.15.2) on an inlet of two faces, layers on
            # the walls or on one of them: "The 1D mesh seems not to be
            # forming a closed loop", at any size factor.
            words = names_text(str(t) for t in sorted(moved))
            raise BuildError(
                f'entity control {op["name"]!r} (Compound) includes surface '
                f'{words}, which the boundary layer of the walls beside it '
                'cuts back: Gmsh cannot mesh what is left of such surfaces '
                'as one. Remove the row, or turn boundary layers off.')
        new_tags, lost = [], []
        for tag in tags:
            if tag not in replaced:
                new_tags.append(tag)
                continue
            faces = [t for t in replaced[tag] if t in rebuilt]
            if faces:
                new_tags.extend(t for t in faces if t not in new_tags)
            else:
                lost.append(tag)
        if lost:
            dropped.append((op['name'], lost))
        if new_tags and new_tags != tags:
            again.append(dict(op, tags=new_tags))
            word = _dimtag_words(int(op['dim']))
            carried.append((
                op['name'], f'{word} {moved}',
                f'{word} {[t for t in new_tags if t not in tags]}'))
    if again:
        apply(gmsh, again)
    return {'carried': carried, 'dropped': dropped}


def families(gmsh, dim: int, tag: int) -> dict:
    """Elements on one entity by family, read from the mesh."""
    types, _tags, _nodes = gmsh.model.mesh.getElements(dim, tag)
    counts = {int(t): len(x) for t, x in zip(types, _tags)}
    return {'triangles': counts.get(TRIANGLE, 0),
            'quadrangles': counts.get(QUADRANGLE, 0),
            'other': sum(n for t, n in counts.items()
                         if t not in (TRIANGLE, QUADRANGLE))}


def physical_cells(gmsh, dim: int, physical_tag: int) -> int:
    """Elements of a physical group, summed over its entities."""
    total = 0
    for tag in gmsh.model.getEntitiesForPhysicalGroup(dim, physical_tag):
        _t, elements, _n = gmsh.model.mesh.getElements(dim, int(tag))
        total += sum(len(x) for x in elements)
    return total
