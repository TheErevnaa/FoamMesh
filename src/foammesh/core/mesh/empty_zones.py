"""DP-8965: the empty face zones that only name the cells of a zone.

snappyHexMesh reads the inside point of a cell zone from a surface that has a
face zone (``surfaceZonesInfo``), so a further part of a zone is asked for
with a small sphere outside the mesh and a face zone ``<zone>_part2`` of its
own (``case_builder._name_zone_parts``). It never has a face. Snapping and
layers look it up in the mesh by its name, so it stays in the working case;
an export and the mesh information leave it out.
"""
from __future__ import annotations

import gzip
from pathlib import Path
import re

_PART = re.compile(r'(.+)_part\d+(?:_\d+)?$')


def carriers(face_zones, cell_zones, own=()) -> set[str]:
    """The names among *face_zones* (``(name, faces)`` pairs) that only named
    the cells of one of *cell_zones*. *own*: the project's own names."""
    held = {name for name, faces in face_zones if faces != 0} | set(own)
    return {name for name, _faces in face_zones
            if name not in held and (part := _PART.match(name))
            and part[1] in cell_zones}


def leave_out(meshes, cell_zones=(), own=()) -> tuple[str, ...]:
    """Take them out of ``faceZones`` of the ASCII polyMesh folders *meshes*
    (the regions of one mesh); the names. Nothing else is changed."""
    from foammesh.core.import_export.handoff import read_zones

    meshes = [Path(mesh) for mesh in meshes]
    found = {mesh: read_zones(mesh, 'faceZones') for mesh in meshes}
    names = carriers(
        [(zone['name'], zone['size']) for zones in found.values()
         for zone in zones],
        {*cell_zones, *(zone['name'] for mesh in meshes
                        for zone in read_zones(mesh, 'cellZones'))}, own)
    for mesh, zones in found.items():
        gone = [zone['name'] for zone in zones if zone['name'] in names]
        if gone:
            _rewrite(mesh, gone, len(zones))
    return tuple(sorted(names))


def _rewrite(mesh: Path, gone: list[str], count: int) -> None:
    from foammesh.support.utils import replace_retrying

    path = mesh / 'faceZones'
    if not path.is_file():
        path = mesh / 'faceZones.gz'
    opened = gzip.open if path.suffix == '.gz' else open
    with opened(path, 'rb') as stream:
        data = stream.read()
    for name in gone:
        data, cut = re.subn(
            rb'(?m)^[ \t]*' + re.escape(name.encode())
            + rb'[ \t]*\r?\n[ \t]*\{[^{}]*\}[ \t]*\r?\n', b'', data)
        if cut != 1:
            raise ValueError(f'{path.name} does not hold {name} once')
    data, cut = re.subn(rb'(?m)^([ \t]*)%d([ \t]*\r?\n?[ \t]*\()' % count,
                        rb'\g<1>%d\g<2>' % (count - len(gone)), data, count=1)
    if cut != 1:
        raise ValueError(f'the zones of {path.name} are not counted')
    made = path.with_name('faceZones.made')
    with opened(made, 'wb') as stream:
        stream.write(data)
    replace_retrying(made, path)
