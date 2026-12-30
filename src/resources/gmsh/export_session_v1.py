"""Save the session mesh in any Gmsh format (Plan 41 GN15).

Runs inside ``session_v1.py``.  ``facts`` describes the mesh in hand so the
host can refuse a format before anything is written; ``export`` sets the
options the user chose, writes, and puts the options back.  Reading the file
back is ``readback_v1.py``, in a process of its own: a reader may merge into
a model of the resident session (MED does, by the name stored in the file).
"""
import os
import time

import import_v1
import mesh_extent_v1
import mesh_unit_v1

_FAMILY = {
    'point': 'point', 'line': 'line', 'triangle': 'triangle',
    'quadrangle': 'quadrangle', 'quadrilateral': 'quadrangle',
    'tetrahedron': 'tetrahedron',
    'hexahedron': 'hexahedron', 'prism': 'prism', 'pyramid': 'pyramid',
}


def _family(name):
    return _FAMILY.get(str(name).split()[0].lower(), str(name).lower())


def _types_by_entity(gmsh):
    """``{(dim, tag): [(element type, [tags], [node tags]), ...]}``.

    DP-7817. Without the ghost copies a partition can hold.
    """
    out = {}
    kind = getattr(gmsh.model, 'getType', None)
    for dim, tag in gmsh.model.getEntities():
        types, tags, nodes = gmsh.model.mesh.getElements(dim, tag)
        if len(types) and not (kind and str(kind(dim, tag)).startswith(
                'Ghost')):
            out[(dim, tag)] = list(zip(types, tags, nodes))
    return out


def facts(gmsh):
    families = {}
    order = 1
    dimension = 0
    for (dim, _tag), blocks in _types_by_entity(gmsh).items():
        for element_type, tags, _nodes in blocks:
            name, element_dim, element_order, _n, _c, _p = (
                gmsh.model.mesh.getElementProperties(int(element_type)))
            families[_family(name)] = families.get(_family(name), 0) + len(tags)
            order = max(order, int(element_order))
            dimension = max(dimension, int(element_dim))
    try:
        partitions = int(gmsh.model.getNumberOfPartitions())
    except Exception:
        partitions = 0
    try:
        cad = len(gmsh.model.occ.getEntities())
    except Exception:
        cad = None
    return {
        'cad': cad,
        'bounds': _bounds(gmsh),
        'periodic': periodic_entities(gmsh),
        'periodic_pairs': periodic_pairs(gmsh, dimension) if dimension >= 2
        else [],
        'nodes': len(gmsh.model.mesh.getNodes()[0]),
        'order': order, 'families': sorted(families),
        'family_counts': families, 'dimension': dimension,
        'partitions': partitions,
        'physical_groups': len(gmsh.model.getPhysicalGroups()),
        'group_names': [
            [int(dim), int(tag), name] for dim, tag, name in (
                (dim, tag, gmsh.model.getPhysicalName(dim, tag))
                for dim, tag in gmsh.model.getPhysicalGroups()) if name],
        'interior_groups': interior_groups(gmsh, dimension),
        'entities': len(gmsh.model.getEntities()),
    }


#: The faces of a cell by its family, as places among its corner nodes.
_CELL_FACES = {
    'tetrahedron': (4, ((0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3))),
    'hexahedron': (8, ((0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4),
                       (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7))),
    'prism': (6, ((0, 1, 2), (3, 4, 5), (0, 1, 4, 3), (1, 2, 5, 4),
                  (2, 0, 3, 5))),
    'pyramid': (5, ((0, 1, 2, 3), (0, 1, 4), (1, 2, 4), (2, 3, 4),
                    (3, 0, 4)))}


def open_faces(gmsh) -> int:
    """DP-8925. How many faces only one cell has and no surface element lies
    on: the ones a quadrangle meets two triangles at, for example."""
    import numpy as np

    mesh, count = gmsh.model.mesh, 0
    cells, skins = {3: [], 4: []}, {3: [], 4: []}
    for dim in (2, 3):
        for kind in mesh.getElementTypes(dim):
            name, _d, _o, per, _c, _p = mesh.getElementProperties(int(kind))
            family = _family(name)
            rows = np.asarray(mesh.getElementsByType(int(kind))[1],
                              dtype=np.int64).reshape(-1, int(per))
            if dim == 2:
                corners = {'triangle': 3, 'quadrangle': 4}.get(family)
                if corners:
                    skins[corners].append(rows[:, :corners])
            elif family in _CELL_FACES:
                for face in _CELL_FACES[family][1]:
                    cells[len(face)].append(rows[:, list(face)])
    for size, parts in cells.items():
        if not parts:
            continue
        inside = np.sort(np.concatenate(parts), axis=1)
        # a surface element twice over: a face with one is never alone
        both = np.concatenate([inside] + 2 * [
            np.sort(rows, axis=1) for rows in skins[size]])
        both = both[np.lexsort(both.T)]
        new = np.append(True, (both[1:] != both[:-1]).any(axis=1))
        count += int((np.diff(np.append(np.flatnonzero(new),
                                        len(both))) == 1).sum())
    return count


def interior_groups(gmsh, dimension):
    """DP-7898. The named groups of faces (curves in 2D) of which every one
    lies between cells: with cells on both sides, or inside one volume.
    ``None`` when the model does not say what bounds what (a file of the 2.2
    format opened)."""
    if dimension not in (2, 3):
        return []
    meshed = {tag for dim, tag in gmsh.model.getEntities(dimension)
              if len(gmsh.model.mesh.getElementTypes(dim, tag))}
    inside, known = set(), False
    for tag in meshed:
        try:
            known = known or bool(
                len(gmsh.model.getAdjacencies(dimension, tag)[1]))
            inside |= {int(t) for d, t in gmsh.model.mesh.getEmbedded(
                dimension, tag) if d == dimension - 1}
        except Exception:
            continue
    if not known:
        return None
    names = set()
    for dim, group in gmsh.model.getPhysicalGroups(dimension - 1):
        name = gmsh.model.getPhysicalName(dim, group)
        faces = gmsh.model.getEntitiesForPhysicalGroup(dim, group)
        if name and len(faces) and all(
                int(tag) in inside or len({int(t) for t in
                gmsh.model.getAdjacencies(dim, int(tag))[0]} & meshed) > 1
                for tag in faces):
            names.add(name)
    return sorted(names)


def _periodic_info(gmsh, dim, tag):
    """``(master tag, affine)`` when the entity is the slave of a periodic pair."""
    try:
        master, _nodes, _masters, affine = gmsh.model.mesh.getPeriodicNodes(
            dim, tag)
    except Exception:
        return None
    if int(master) > 0 and int(master) != tag:
        return int(master), list(affine)
    return None


def _bounds(gmsh):
    coords = gmsh.model.mesh.getNodes()[1]
    if not len(coords):
        return []
    return [min(coords[i::3]) for i in range(3)] + [
        max(coords[i::3]) for i in range(3)]


def periodic_pairs(gmsh, dimension):
    """The periodic pairs a publisher can name: ``{slave, master, translation}``.

    One entry per pair of physical groups holding the slave and the master
    faces (curves in 2D); a pair whose entities are in no named group, or
    whose transform is not a translation, is left out (it stays a plain
    ``$Periodic`` entry of the native file).
    """
    pairs = {}
    for tag in [t for d, t in gmsh.model.getEntities(dimension - 1)]:
        info = _periodic_info(gmsh, dimension - 1, tag)
        if not info or len(info[1]) != 16:
            continue
        master, affine = info
        names = []
        for entity in (tag, master):
            group = [gmsh.model.getPhysicalName(dimension - 1, g)
                     for g in gmsh.model.getPhysicalGroupsForEntity(
                         dimension - 1, entity)]
            group = [name for name in group if name]
            names.append(group[0] if group else '')
        diagonal = (affine[0], affine[5], affine[10], affine[15])
        if not all(names) or any(abs(v - 1.0) > 1e-9 for v in diagonal):
            continue
        key = (names[0], names[1])
        if key not in pairs:
            pairs[key] = {'slave': names[0], 'master': names[1],
                          'translation': [affine[3], affine[7], affine[11]]}
    return list(pairs.values())


def periodic_entities(gmsh):
    """How many surfaces, curves and volumes are the slave of a periodic pair."""
    return sum(1 for dim, tag in gmsh.model.getEntities()
               if dim and _periodic_info(gmsh, dim, tag))


def _included(gmsh, dim, tag, save_all, has_groups):
    if save_all or not has_groups:
        return True
    # DP-7404. An array: of two groups it has no truth value, so a mesh
    # merged into entities that had a group could not be written.
    return len(gmsh.model.getPhysicalGroupsForEntity(dim, tag)) > 0


def expected(gmsh, save_all):
    """What a writer is given: the nodes and the cells of the entities that are saved."""
    import numpy as np

    has_groups = bool(gmsh.model.getPhysicalGroups())
    top = meshed = 0
    blocks = []
    left_out = {}
    for (dim, tag), items in _types_by_entity(gmsh).items():
        meshed = max(meshed, dim)
        if _included(gmsh, dim, tag, save_all, has_groups):
            blocks.append((dim, tag, items))
            top = max(top, dim)
        else:
            left_out[dim] = left_out.get(dim, 0) + sum(
                len(tags) for _type, tags, _nodes in items)
    volume = {}
    surface = 0
    triangles = 0
    nodes = []
    for _dim, _tag, items in blocks:
        for element_type, tags, node_tags in items:
            name, element_dim, _o, _n, _c, _p = (
                gmsh.model.mesh.getElementProperties(int(element_type)))
            if element_dim == top:
                volume[int(element_type)] = (
                    volume.get(int(element_type), 0) + len(tags))
                nodes.append(np.asarray(node_tags))
            if element_dim == 2:
                surface += len(tags)
                triangles += len(tags) * (
                    2 if _family(name) == 'quadrangle' else 1)
    unique = int(len(np.unique(np.concatenate(nodes)))) if nodes else 0
    return {'nodes': unique, 'volume': volume, 'cells': sum(volume.values()),
            'surface_elements': surface, 'surface_triangles': triangles,
            'dimension': top, 
            'measured': mesh_extent_v1.measured(gmsh, blocks),
            # DP-7811. Cells of the mesh that are in no physical group, which
            # Gmsh leaves out of the file.
            'ungrouped': left_out.get(meshed, 0)}


#: The corner-only element of each family (Gmsh element type).
_LINEAR_TYPE = {'point': 15, 'line': 1, 'triangle': 2, 'quadrangle': 3,
                'tetrahedron': 4, 'hexahedron': 5, 'prism': 6, 'pyramid': 7}

FIRST_ORDER_COPY = 'first_order_copy'


def first_order_copy(gmsh, name=None):
    """Add a model that is the corner-node mesh of the current one; leave it current.

    Only the corner nodes of every element are kept, each entity keeps its
    boundary, its elements (as the linear element of the same family) and its
    physical groups, and the periodic pairs of the original are declared
    again.  The original model is not touched.  Returns ``(original, copy)``
    model names; the caller writes the copy and then calls :func:`drop_copy`.
    """
    import numpy as np

    original = gmsh.model.getCurrent()
    copy = name or (original + '__first_order')
    kind = getattr(gmsh.model, 'getType', None)
    entities = [(dim, tag) for dim, tag in gmsh.model.getEntities()
                if not (kind and str(kind(dim, tag)).startswith('Ghost'))]
    boundary = {}
    elements = {}
    corners = set()
    for dim, tag in entities:
        boundary[(dim, tag)] = [abs(t) for _d, t in gmsh.model.getBoundary(
            [(dim, tag)], combined=False, oriented=False)] if dim else []
        types, _tags, node_blocks = gmsh.model.mesh.getElements(dim, tag)
        rows = []
        for element_type, nodes in zip(types, node_blocks):
            props = gmsh.model.mesh.getElementProperties(int(element_type))
            family = _family(props[0])
            linear = _LINEAR_TYPE.get(family)
            if linear is None:
                raise ValueError(
                    f'a {props[0]} element has no first order form to copy')
            width = int(props[3])
            primary = int(props[5])
            block = np.asarray(nodes, dtype=np.int64).reshape(-1, width)
            kept = block[:, :primary].reshape(-1)
            corners.update(int(n) for n in np.unique(kept))
            rows.append((linear, kept))
        elements[(dim, tag)] = rows
    entity_nodes = {}
    for dim, tag in entities:
        ids, coords, _p = gmsh.model.mesh.getNodes(dim, tag, False, False)
        ids = np.asarray(ids, dtype=np.int64)
        use = np.isin(ids, np.fromiter(corners, dtype=np.int64,
                                       count=len(corners)))
        entity_nodes[(dim, tag)] = (
            ids[use], np.asarray(coords, dtype=float).reshape(-1, 3)[use])
    groups = []
    for dim, group in gmsh.model.getPhysicalGroups():
        groups.append((dim, group, gmsh.model.getPhysicalName(dim, group),
                       list(gmsh.model.getEntitiesForPhysicalGroup(dim, group))))
    periodic = []
    for dim, tag in entities:
        info = _periodic_info(gmsh, dim, tag) if dim else None
        if info:
            periodic.append((dim, tag, info[0], info[1]))
    gmsh.model.add(copy)
    try:
        for dim in range(4):
            for edim, tag in entities:
                if edim != dim:
                    continue
                gmsh.model.addDiscreteEntity(dim, tag, boundary[(dim, tag)])
        for (dim, tag), (ids, coords) in entity_nodes.items():
            if len(ids):
                gmsh.model.mesh.addNodes(dim, tag, ids.tolist(),
                                         coords.reshape(-1).tolist())
        for (dim, tag), rows in elements.items():
            for linear, kept in rows:
                gmsh.model.mesh.addElementsByType(tag, linear, [],
                                                  kept.tolist())
        for dim, group, label, tags in groups:
            gmsh.model.addPhysicalGroup(dim, tags, group, label)
        for dim, tag, master, affine in periodic:
            import_v1.declare_pair(gmsh, dim, tag, master, affine)
    except Exception:
        drop_copy(gmsh, original, copy)
        raise
    return original, copy


def drop_copy(gmsh, original, copy):
    """Remove the model *copy* and make *original* current again."""
    try:
        gmsh.model.setCurrent(copy)
        gmsh.model.remove()
    finally:
        gmsh.model.setCurrent(original)


def _set(gmsh, name, value):
    if isinstance(value, str):
        gmsh.option.setString(name, value)
    else:
        gmsh.option.setNumber(name, float(value))


def _get(gmsh, name):
    try:
        return gmsh.option.getNumber(name)
    except Exception:
        return gmsh.option.getString(name)


def _card(value, width):
    """*value* in at most *width* characters, with every digit they hold."""
    plain = value == 0 or 1e-4 <= abs(value) < 1e9
    form, digits = ('f', width - 2) if plain else ('E', width - 6)
    while len(text := f'{value:.{digits}{form}}') > width:
        digits -= len(text) - width
    return text


def _nastran_node(lines, at):
    """``(typed x y z, writer of the exact ones)`` of a long GRID card."""
    if not lines[at].startswith('GRID*') or at + 1 >= len(lines):
        return None
    first, second = lines[at], lines[at + 1]

    def put(xyz):
        x, y, z = (f'{_card(value, 16):<16}' for value in xyz)
        lines[at] = first[:40] + x + y + first[72:]
        lines[at + 1] = second[:8] + z + second[24:]
    return (first[40:56], first[56:72], second[8:24]), put


def _radioss_node(lines, at):
    """The same for a node row of the ``/NODE`` block: a number and three
    fields of 20."""
    row = lines[at]
    if len(row) < 70 or row[:1] == '/':
        return None

    def put(xyz):
        lines[at] = row[:10] + ''.join(f'{_card(value, 19):>20}'
                                       for value in xyz)
    return (row[10:30], row[30:50], row[50:70]), put


def _off_node(lines, at):
    """The same for a vertex row of an OFF file: three numbers."""
    words = lines[at].split()
    if len(words) != 3:
        return None

    def put(xyz):
        lines[at] = ' '.join(f'{value:.16g}' for value in xyz)
    return tuple(words), put


#: DP-7492. Gmsh writes these files with 6 to 9 digits a coordinate:
#: ``suffix: (row reader, digits)``.
_SHORT_NUMBERS = {'.bdf': (_nastran_node, 9), '.nas': (_nastran_node, 9),
                  '.rad': (_radioss_node, 6), '.off': (_off_node, 6)}


def _surface_corners(gmsh):
    """``(corner coordinates, corners of each face)`` as Gmsh saves faces.

    One row per corner of every face that is saved, surface by surface and in
    the order of the elements: the order the celum and X3D writers keep.
    """
    import numpy as np

    tags, xyz = gmsh.model.mesh.getNodes()[:2]
    tags = np.asarray(tags, dtype=np.int64)
    xyz = (np.asarray(xyz, dtype=float).reshape(-1, 3)
           * gmsh.option.getNumber('Mesh.ScalingFactor'))
    order = np.argsort(tags)
    save_all = bool(gmsh.option.getNumber('Mesh.SaveAll'))
    has_groups = bool(gmsh.model.getPhysicalGroups())
    corners, faces = [np.zeros(0, dtype=np.int64)], []
    for dim, tag in gmsh.model.getEntities(2):
        if not _included(gmsh, dim, tag, save_all, has_groups):
            continue
        for kind, elements, nodes in zip(
                *gmsh.model.mesh.getElements(dim, tag)):
            name, _d, _o, count, _c, _p = (
                gmsh.model.mesh.getElementProperties(int(kind)))
            own = 4 if _family(name) == 'quadrangle' else 3
            corners.append(np.asarray(nodes, dtype=np.int64)
                           .reshape(-1, count)[:, :own].ravel())
            faces += [own] * len(elements)
    wanted = np.concatenate(corners)
    at = order[np.searchsorted(tags, wanted, sorter=order)] if len(
        wanted) else wanted
    return xyz[at], faces


def _same_to_six(typed, xyz):
    """Whether every row of *typed* is the row of *xyz* in 6 digits."""
    import numpy as np

    return typed.shape == xyz.shape and bool(
        (np.abs(typed - xyz) <= 0.51e-5 * np.abs(typed)).all())


def _replace_text(path, text):
    with open(path + '.part', 'w', encoding='latin-1', newline='') as stream:
        stream.write(text)
    mesh_unit_v1.replace_retrying(path + '.part', path)


def _full_celum(gmsh, path):
    """DP-7495. The nodes are in ``_s``, numbered as the triangles of ``_f``
    first use them."""
    import numpy as np

    with open(path + '_f', encoding='latin-1', newline='') as stream:
        rows = [line.rsplit('"', 1)[1].split() for line in stream
                if '"' in line]
    with open(path + '_s', encoding='latin-1', newline='') as stream:
        lines = stream.read().split('\n')
    xyz, faces = _surface_corners(gmsh)
    if (not rows or len(rows) != len(faces) or set(faces) != {3}
            or any(len(row) != 3 for row in rows)):
        return False
    numbers = np.array(rows, dtype=np.int64).ravel()
    exact = np.full((int(numbers.max()) + 1, 3), np.nan)
    exact[numbers] = xyz
    # A number met twice stands for one node.
    if not np.array_equal(exact[numbers], xyz):
        return False
    nodes, typed = [], []
    for at in range(1, len(lines)):             # the first line counts them
        words = lines[at].split()
        if words:
            nodes.append((at, int(words[0]), words))
            typed.append([float(word) for word in words[1:4]])
    held = np.array([number for _at, number, _words in nodes])
    if not len(held) or held.min() < 0 or held.max() >= len(exact) \
            or not _same_to_six(np.array(typed), exact[held]):
        return False
    for at, number, words in nodes:
        words[1:4] = [f'{value:.16g}' for value in exact[number].tolist()]
        lines[at] = ' '.join(words)
    _replace_text(path + '_s', '\n'.join(lines))
    return True


def _full_x3d(gmsh, path):
    """DP-7495. One row per corner of each triangle; a quadrangle is two."""
    import numpy as np

    with open(path, encoding='latin-1', newline='') as stream:
        lines = stream.read().split('\n')
    inside, rows, typed = False, [], []
    for at, line in enumerate(lines):
        if '"' in line:
            inside = line.rstrip().endswith('<Coordinate point="')
        elif inside and line.strip():
            rows.append(at)
            typed.append([float(word) for word in line.split()])
    xyz, faces = _surface_corners(gmsh)
    picks, first = [], 0
    for own in faces:
        picks += [first + corner for corner in
                  ((0, 1, 2) if own == 3 else (0, 1, 2, 0, 2, 3))]
        first += own
    exact = xyz[np.array(picks, dtype=np.int64)]
    if not rows or len(rows) != len(exact) or not _same_to_six(
            np.array(typed), exact):
        return False
    for at, row in zip(rows, exact.tolist()):
        lines[at] = ' '.join(f'{value:.16g}' for value in row)
    _replace_text(path, '\n'.join(lines))
    return True


def full_coordinates(gmsh, path):
    """DP-7492. Put the mesh's own coordinates into a file Gmsh rounded.

    ``True`` when the file holds them, ``None`` for a format that needs none
    of this or whose short fields were asked for, ``False`` when the file was
    left as Gmsh wrote it. Gmsh writes the nodes entity by entity in the
    model's order and leaves out the unused ones, so each row is the next
    node that rounds to what it says.
    """
    import numpy as np

    suffix = os.path.splitext(path)[1].lower()
    if suffix in ('.celum', '.x3d'):
        try:
            return (_full_celum if suffix == '.celum' else _full_x3d)(
                gmsh, path)
        except (OSError, ValueError, IndexError):
            return False                # left as Gmsh wrote it, and said so
    if suffix not in _SHORT_NUMBERS or (
            suffix in ('.bdf', '.nas')
            and gmsh.option.getNumber('Mesh.BdfFieldFormat') != 2):
        return None
    read, digits = _SHORT_NUMBERS[suffix]
    scale = gmsh.option.getNumber('Mesh.ScalingFactor')
    blocks = [gmsh.model.mesh.getNodes(dim, tag)[1]
              for dim, tag in gmsh.model.getEntities()]
    nodes = iter((np.concatenate(blocks).reshape(-1, 3) * scale).tolist()
                 if blocks else ())
    with open(path, encoding='latin-1', newline='') as stream:
        text = stream.read()
    end = '\r\n' if '\r\n' in text else '\n'
    lines = text.split(end)
    done = 0
    for at in range(len(lines)):
        if suffix == '.rad' and done and lines[at][:1] == '/':
            break
        row = read(lines, at)
        if row is None:
            continue
        try:
            typed = tuple(float(word) for word in row[0])
        except ValueError:                               # a heading, no node
            continue
        for xyz in nodes:
            if all(abs(a - b) <= 0.51 * 10.0 ** (1 - digits) * abs(a)
                   for a, b in zip(typed, xyz)):
                row[1](xyz)
                done += 1
                break
        else:
            return False
    if not done:
        return False
    _replace_text(path, end.join(lines))
    return True


def export(gmsh, path, options=None, kind='mesh', outputs=None,
           check_expected=True, convert=None, metres_per_unit=1.0, **_):
    """Write the model to *path*; return what was written and what it holds.

    *metres_per_unit* is the unit ``Mesh.ScalingFactor`` brings the file to;
    a ``.msh`` says it (DP-7401).

    ``convert='first_order_copy'`` (Plan 48 GM4) writes the corner-node copy
    of the mesh instead; the model in the session and the files already
    written are untouched.
    """
    if convert:
        if convert != FIRST_ORDER_COPY:
            raise ValueError(f'there is no export conversion called {convert!r}')
        original, copy = first_order_copy(gmsh)
        try:
            answer = export(gmsh, path, options, kind, outputs,
                            check_expected, metres_per_unit=metres_per_unit)
        finally:
            drop_copy(gmsh, original, copy)
        answer['converted'] = convert
        return answer
    options = dict(options or {})
    saved = {name: _get(gmsh, name) for name in options}
    started = time.time()
    want = None
    directory = os.path.dirname(path) or '.'
    before = set(os.listdir(directory)) if os.path.isdir(directory) else set()
    try:
        for name, value in options.items():
            _set(gmsh, name, value)
        if kind != 'geometry' and check_expected:
            want = expected(gmsh, bool(gmsh.option.getNumber('Mesh.SaveAll')))
        if str(path).lower().endswith('.su2'):
            import su2_rules_v1
            with su2_rules_v1.counter_clockwise(gmsh):
                mesh_unit_v1.write_named(gmsh, path)
        else:
            mesh_unit_v1.write_named(gmsh, path)
        factor = gmsh.option.getNumber('Mesh.ScalingFactor')
        if want:
            want['scale'] = factor
        if kind != 'geometry':
            mesh_unit_v1.scale_surface_file(path, factor)       # DP-7402
        exact = full_coordinates(gmsh, path) if kind != 'geometry' else None
    finally:
        for name, value in saved.items():
            _set(gmsh, name, value)
    names = set(outputs or [path])
    stem, suffix = os.path.splitext(os.path.basename(path))
    files = []
    if os.path.isdir(directory):
        for entry in sorted(os.listdir(directory)):
            full = os.path.join(directory, entry)
            if full in names or (
                    entry not in before and entry.startswith(stem + '_')
                    and entry.endswith(suffix)
                    and os.path.getmtime(full) >= started - 1):
                if kind != 'geometry' and suffix.lower() == '.msh':
                    mesh_unit_v1.finish_msh(full, factor, metres_per_unit)
                files.append({'path': full, 'bytes': os.path.getsize(full)})
    su2 = None
    if want and str(path).lower().endswith('.su2') and os.path.isfile(path):
        # DP-7812, DP-7813. The batch run's check of the file SU2 reads.
        import su2_check_v1
        su2 = su2_check_v1.check(path)
    return {'path': path, 'files': files, 'expected': want, 'su2_check': su2,
            'full_coordinates': exact,
            'seconds': time.time() - started}
