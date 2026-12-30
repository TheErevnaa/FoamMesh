"""The cell zones of a mesh in the Fluent file ``foamMeshToFluent`` wrote.

DP-7845. The converter writes every cell into one fluid zone, ``fluid-1``,
whatever ``cellZones`` holds (MEASURED, OpenFOAM 13, and its source reads no
zone), so a fluid and a solid, or two solids, arrive as one volume. In a
Fluent file a cell zone is a range of cells, and the faces between two zones
are a zone of their own. The file is written again with that:

* the cells in the order of their zones, each zone under its name, and the
  cells of no zone, when there are some, as ``fluid-1``;
* the inner faces apart for each zone and each pair of zones. Between a fluid
  and a solid they are a two-sided wall, as a solver makes them; between two
  zones of one kind they are interior;
* a boundary that touches more than one zone, once for each, as a face zone
  has one cell zone on a side.

The points and the faces are the converter's. A mesh whose cells are all in
one zone, or in none, is left as it is.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

import numpy as np

from foammesh.core.quantities import names_text
from foammesh.support.utils import replace_retrying

_FLUID, _SOLID = 1, 17
_INTERIOR, _WALL = 2, 3
_FACES = re.compile(rb'\(13 \((\w+) (\w+) (\w+) (\w+) 0\)\s*$')
_NAMED = re.compile(rb'\(39 \((\d+) (\S+) (.+)\)\(\)\)\s*$')


class FluentZonesError(RuntimeError):
    """The file could not be given the zones of the mesh."""


def region_kinds(db) -> dict[str, str]:
    """``{region name: 'fluid' or 'solid'}`` of the project."""
    from foammesh.core.import_export.handoff import _region_records

    return {name: str(row.get('type') or '')
            for name, row in _region_records(db).items()}


#: DP-9078, DP-9219. The zone type and Fluent's number for it, by the purpose
#: the surface has on Geometry.
_BOUNDARY_TYPES = {
    'wall': (b'wall', 3), 'inlet': (b'velocity-inlet', 10),
    'outlet': (b'pressure-outlet', 5), 'symmetry': (b'symmetry', 7),
    'far_field': (b'pressure-far-field', 9)}


def boundary_purposes(db) -> dict[str, str]:
    """``{patch name: purpose}`` of the project's surfaces."""
    from foammesh.core.import_export.handoff import (
        _foam_word, project_document)
    from foammesh.db.surface_intent import surface_intent

    document = project_document(db)
    found: dict[str, set] = {}
    for key, row in (document.get('geometry') or {}).items():
        intent = surface_intent(document, key)
        if not intent or not intent.get('boundary_category'):
            continue
        name = str(row.get('name') or '')
        for word in {name, _foam_word(name)}:
            found.setdefault(word, set()).add(intent['boundary_category'])
    return {name: next(iter(said)) for name, said in found.items()
            if name and len(said) == 1}


def pair_notes(poly_mesh) -> list[str]:
    """DP-9530. What a Fluent file does not say of the coupled patches of the
    mesh: the converter writes each side as a wall of its own."""
    from foammesh.core.mesh.poly_mesh_boundary import _read_boundary

    def numbers(patch, key):
        return ' '.join(f'{float(one):g}' for one in str(
            patch.entries.get(key) or '').strip('() ').split())

    notes, done = [], set()
    for patch in _read_boundary(Path(poly_mesh)):
        other = patch.neighbour_patch
        if patch.patch_type != 'cyclic' or not other \
                or not patch.n_faces or patch.name in done:
            continue
        done |= {patch.name, other}
        kind = patch.entries.get('transformType')
        between = ''
        if kind == 'rotational':
            angle = str(patch.entries.get('rotationAngle') or '')
            turn = f'{abs(float(angle)):g} degrees' if angle else 'an angle'
            between = (f', turned by {turn} about the axis '
                       f'({numbers(patch, "rotationAxis")}) through '
                       f'({numbers(patch, "rotationCentre")})')
        elif kind == 'translational':
            between = f', ({numbers(patch, "separation")}) m apart'
        notes.append(
            f'{"Coupled" if kind == "none" else "Periodic"} pair {patch.name} '
            f'and {other}{between}: the file holds the two faces as separate '
            'boundaries, not their coupling. '
            + ('Couple' if kind == 'none' else 'Make')
            + ' the two zones '
            + ('' if kind == 'none' else 'periodic ') + 'in Fluent.')
    return notes


def write_boundary_types(path, purposes) -> None:
    """Give each boundary zone of the Fluent file the type of its purpose.

    ``foamMeshToFluent`` knows only the mesh type of a patch, so an inlet was
    written as a wall or as a pressure outlet. A patch whose purpose is not
    one of :data:`_BOUNDARY_TYPES` stays as the converter wrote it.
    """
    path = Path(path)
    if not purposes:
        return
    with open(path, 'rb') as source:
        source.seek(0, os.SEEK_END)
        source.seek(max(0, source.tell() - (1 << 20)))
        wanted = {}
        for line in source:
            found = _NAMED.match(line)
            if not found or int(found.group(1)) < 10:
                continue
            name = found.group(3).decode('utf-8', 'replace')
            kind = _BOUNDARY_TYPES.get(str(purposes.get(name) or ''))
            if kind and found.group(2) != kind[0]:
                wanted[int(found.group(1))] = kind
        if not wanted:
            return
        source.seek(0)
        part = path.with_name(path.name + '.part')
        try:
            with open(part, 'wb') as target:
                for line in source:
                    faces = _FACES.match(line) if line.startswith(b'(13 ') \
                        else None
                    named = _NAMED.match(line) if line.startswith(b'(39 ') \
                        else None
                    if faces and int(faces.group(1), 16) in wanted:
                        zone, first, last = faces.group(1, 2, 3)
                        line = b'(13 (%s %s %s %x 0)\n' % (
                            zone, first, last,
                            wanted[int(zone, 16)][1])
                    elif named and int(named.group(1)) in wanted:
                        line = b'(39 (%s %s %s)())\n' % (
                            named.group(1), wanted[int(named.group(1))][0],
                            named.group(3))
                    target.write(line)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    replace_retrying(part, path)


def cell_groups(poly_mesh, cells: int) -> tuple[list[str], np.ndarray, list]:
    """``(names, the group of each cell, notes)``; the last group can be the
    cells of no zone, named ``fluid-1``.

    A cell in two zones, one of them inside the other, goes to the smaller
    one, as Fluent puts a cell in one zone.
    """
    from foammesh.core.mesh.poly_mesh_boundary import _read_zones

    zones = [zone for zone in _read_zones(Path(poly_mesh), 'cellZones')
             if zone.labels.size]
    group = np.full(cells, -1, dtype=np.int32)
    names, notes = [], []
    for zone in sorted(zones, key=lambda item: -item.labels.size):
        if int(zone.labels.max()) >= cells or int(zone.labels.min()) < 0:
            raise FluentZonesError(
                f'the cell zone {zone.name} names a cell the mesh has not')
        group[zone.labels] = len(names)
        names.append(zone.name)
    held = np.bincount(group[group >= 0], minlength=len(names))
    for index, zone in enumerate(
            sorted(zones, key=lambda item: -item.labels.size)):
        if held[index] < zone.labels.size:
            notes.append(
                f'{zone.labels.size - int(held[index])} cells of the cell '
                f'zone "{zone.name}" are also in a smaller zone. A Fluent '
                'file has each cell in one zone, so they are in the smaller '
                'one.')
    # The zones in the order the mesh has them, without those left empty.
    order = [names.index(zone.name) for zone in zones]
    kept = [index for index in order if held[index]]
    place = np.full(len(names) + 1, len(kept), dtype=np.int32)
    place[kept] = np.arange(len(kept), dtype=np.int32)
    group = place[group]
    names = [names[index] for index in kept]
    if bool((group == len(kept)).any()):
        names.append(_free('fluid-1', names))
    return names, group, notes


def _free(name: str, taken) -> str:
    found, count = name, 1
    while found in taken:
        count += 1
        found = f'{name}-{count}'
    return found


def write_cell_zones(path, poly_mesh, kinds=None) -> list[str]:
    """Give the Fluent file at *path* the cell zones of *poly_mesh*.

    *kinds* is ``{zone name: 'fluid' or 'solid'}``; a zone it does not name
    is fluid. Answers what to tell the person; the file is replaced whole.
    """
    path = Path(path)
    if not (Path(poly_mesh) / 'cellZones').is_file() and not (
            Path(poly_mesh) / 'cellZones.gz').is_file():
        return []
    solid = {name for name, kind in (kinds or {}).items() if kind == 'solid'}
    with open(path, 'rb') as source:
        cells = _cell_count(source)
        names, group, notes = cell_groups(poly_mesh, cells)
        if len(names) < 2:
            return []
        source.seek(0)
        part = path.with_name(path.name + '.part')
        try:
            with tempfile.TemporaryDirectory(
                    prefix='.fluent-', dir=path.parent) as folder, \
                    open(part, 'wb') as target:
                notes += _Rewrite(source, target, Path(folder), names, group,
                                  [name in solid for name in names]).run()
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    try:
        replace_retrying(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return notes


def _cell_count(source) -> int:
    for line in source:
        if line.startswith(b'(12 (0 '):
            return int(line.split()[3], 16)
        if line.startswith((b'(13 (2', b'(12 (1')):
            break
    raise FluentZonesError('the Fluent file does not say how many cells '
                           'it has')


class _Rewrite:
    def __init__(self, source, target, folder, names, group, solid):
        self.source, self.target, self.folder = source, target, folder
        self.names, self.group, self.solid = names, group, solid
        order = np.argsort(group, kind='stable')
        self.order = order
        number = np.empty(len(order), dtype=np.int64)
        number[order] = np.arange(1, len(order) + 1)
        self.number = [b'%x' % value for value in number.tolist()]
        self.zone = group.tolist()
        self.face = 1                       # the number of the next face
        self.next_id = 0
        self.taken = set(names)
        self.boundaries = {}                # id: [(new id, the zone of it)]
        self.said, self.notes = [], []

    def run(self) -> list[str]:
        self.next_id = 10 + self._patches()
        self.source.seek(0)
        for line in self.source:
            faces = _FACES.match(line)
            if faces and faces.group(1) != b'0':
                self._faces(int(faces.group(1), 16), int(faces.group(4), 16))
            elif line.startswith(b'(12 (1 '):
                self._cells()
            elif line.startswith(b'(39 ('):
                self._named(line)
            else:
                self.target.write(line)
        for number, kind, name in self.said:
            self.target.write(b'(39 (%d %s %s)())\n' % (number, kind, name))
        return self.notes

    def _patches(self) -> int:
        """How many boundaries the file has; their names are taken."""
        self.source.seek(0, os.SEEK_END)
        size = self.source.tell()
        self.source.seek(max(0, size - (1 << 20)))
        count = 0
        for line in self.source:
            found = _NAMED.match(line)
            if found and int(found.group(1)) >= 10:
                count = max(count, int(found.group(1)) - 9)
                self.taken.add(found.group(3).decode('utf-8', 'replace'))
        return count

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def _faces(self, zone_id: int, kind: int) -> None:
        """One section of faces, written as one for each cell zone or pair."""
        inner, number, zone = zone_id == 2, self.number, self.zone
        files, counts = {}, {}
        try:
            for line in self.source:
                if line.startswith(b'(') and not line[1:].strip():
                    continue
                if line.startswith(b')'):
                    break
                nodes, first, second = line.rsplit(None, 2)
                first = int(first, 16) - 1
                if inner:
                    second = int(second, 16) - 1
                    one, other = zone[first], zone[second]
                    key = (one, other) if one <= other else (other, one)
                    tail = number[second]
                else:
                    key, tail = (zone[first],), b'0'
                if key not in files:
                    files[key] = open(self.folder / '-'.join(
                        map(str, key)), 'w+b')
                    counts[key] = 0
                counts[key] += 1
                files[key].write(b'%s %s %s\n' % (
                    nodes, number[first], tail))
            for place, key in enumerate(sorted(
                    files, key=lambda item: (item[0] != item[-1], item))):
                self._section(zone_id, kind, inner, place, key, counts[key],
                              files[key], len(files))
        finally:
            for stream in files.values():
                stream.close()

    def _section(self, zone_id, kind, inner, place, key, count, stream,
                 several) -> None:
        own = zone_id if place == 0 else self._id()
        if inner:
            one, other = key[0], key[-1]
            coupled = self.solid[one] != self.solid[other]
            kind = _WALL if coupled else _INTERIOR
            name = 'interior-' + self.names[one]
            if one != other:
                name = f'{self.names[one]}-{self.names[other]}'
                if not coupled:
                    name = 'interior-' + name
            name = _free(name, self.taken)
            self.taken.add(name)
            self.said.append((own, b'wall' if coupled else b'interior',
                              name.encode()))
        else:
            self.boundaries.setdefault(zone_id, []).append(
                (own, key[0] if several > 1 else None))
        self.target.write(b'(13 (%x %x %x %x 0)\n(\n' % (
            own, self.face, self.face + count - 1, kind))
        self.face += count
        stream.seek(0)
        shutil.copyfileobj(stream, self.target, 1 << 20)
        self.target.write(b'))\n')

    def _cells(self) -> None:
        shapes = np.array(self.source.readline().split(b')')[0].split(),
                          dtype='S1')
        if len(shapes) != len(self.order):
            raise FluentZonesError('the Fluent file does not hold the shape '
                                   'of every cell')
        shapes, first = shapes[self.order], 1
        for index, count in enumerate(np.bincount(
                self.group, minlength=len(self.names)).tolist()):
            number = 1 if index == 0 else self._id()
            solid = self.solid[index]
            self.target.write(b'(12 (%x %x %x %x 0)(\n ' % (
                number, first, first + count - 1, _SOLID if solid else _FLUID))
            self.target.write(b' '.join(
                shapes[first - 1:first - 1 + count].tolist()))
            self.target.write(b')())\n')
            self.said.append((number, b'solid' if solid else b'fluid',
                              self.names[index].encode()))
            first += count

    def _named(self, line) -> None:
        found = _NAMED.match(line)
        number = int(found.group(1)) if found else 0
        if number in (1, 2):
            return                          # said again with the zones' names
        parts = self.boundaries.get(number, ())
        if len(parts) < 2:
            self.target.write(line)
            return
        kind, name = found.group(2), found.group(3).decode('utf-8', 'replace')
        made = []
        for own, zone in parts:
            made.append(_free(f'{name}-{self.names[zone]}', self.taken))
            self.taken.add(made[-1])
            self.said.append((own, kind, made[-1].encode()))
        self.notes.append(
            f'The boundary "{name}" touches more than one volume, so the '
            'Fluent file has it as '
            + names_text(f'"{item}"' for item in made) + '.')
