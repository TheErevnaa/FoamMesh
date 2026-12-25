"""The regions an OpenFOAM export splits the mesh into.

DP-6058. On snappy a region is a row of the ``region`` table: a name, a type
and the point that seeds it. On Gmsh a region is a solid (Plan 36 RP11):
applying one types the solid's volume control (``volumeType``) under the name
the user gave it, and writes no ``region`` row. The export, the
``regionProperties`` writer, the region-zone removal and the hand-off read
only the table, so a Gmsh case with two typed solids -- MEASURED in Plan 49
SR9, run sr9d: two touching cubes, one fluid and one solid -- exported as one
region, and the interface between them was refused as not coupled.

A Gmsh case's regions are its typed, included solids, named as their cell
zones publish (``core.gmsh.execution.typed_region_names``). Every other case
reads the table, as before.

DP-7743. ``value('name')`` is the word the region is written under: its cell
zone, its folder and its entry of every dictionary. The name a person gave it
is ``display_name``, and :func:`region_words` goes from that to the word. The
two differ only where the name is no OpenFOAM word or another region has it.
"""
from __future__ import annotations

from foammesh.core.mesh.zone_names import table_words, zone_words


class SolidRegion:
    """A typed Gmsh solid, read as the export reads a ``region`` row."""

    #: Its cell zone is the mesher's, published under its name; there is no
    #: point to make one from.
    solid = True

    def __init__(self, name: str, type_: str, display_name: str = ''):
        self.name, self.type = name, type_
        self.display_name = display_name or name

    def value(self, field):
        if field == 'name':
            return self.name
        if field == 'type':
            return self.type
        raise KeyError(field)

    def __repr__(self):
        return f'SolidRegion({self.name!r}, {self.type!r})'


class TableRegion:
    """A row of the ``region`` table whose name is written as another word."""

    def __init__(self, row, name: str):
        self._row, self.name = row, name
        self.display_name = str(row.value('name'))

    def value(self, field):
        return self.name if field == 'name' else self._row.value(field)

    def __getattr__(self, field):
        return getattr(self.__dict__['_row'], field)

    def __repr__(self):
        return f'TableRegion({self.display_name!r} as {self.name!r})'


def display_name(region) -> str:
    """The name a person gave *region*."""
    return str(getattr(region, 'display_name', None) or region.value('name'))


def region_words(regions) -> dict:
    """``{the name a person gave: the word it is written under}``."""
    return {display_name(region): str(region.value('name'))
            for region in (regions or {}).values()}


def are_solids(regions) -> bool:
    """Whether *regions* are typed solids, whose zones the mesher made."""
    return any(getattr(region, 'solid', False)
               for region in (regions or {}).values())


def solid_regions(db) -> dict | None:
    """``{control key: SolidRegion}`` for a Gmsh case, else ``None``.

    ``None`` when the configured engine meshes seeded regions, or when no
    solid is typed (a Gmsh case that never answered "how many regions?" is
    one region, and any stale table is read as before).
    """
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id)

    try:
        engine = ENGINE_REGISTRY.get(configured_engine_id(db))
    except Exception:  # noqa: BLE001 - no engine chosen, or an unknown one
        return None
    if not getattr(engine, 'regions_are_solids', False):
        return None
    try:
        rows = dict(db.getElements('gmsh/volumeControls') or {})
    except Exception:  # noqa: BLE001 - a case without the list
        return None
    from foammesh.core.gmsh.execution import (
        region_display_names, typed_region_names)
    from foammesh.core.mesh.cad_solids import typing_of

    names = typed_region_names(db)
    # As the job names the zones: by every body the tree has a name for.
    words = zone_words({**region_display_names(db), **names})
    regions = {}
    for token, item in typing_of(rows).items():
        if not item.get('type') or not item.get('included') \
                or token not in names:
            continue
        regions[item['control']] = SolidRegion(
            words[token], item['type'], names[token])
    return regions or None


def export_regions(db) -> dict:
    """The regions the export splits by: Gmsh's typed solids, or the table."""
    found = solid_regions(db)
    if found is not None:
        return found
    rows = db.getElements('region')
    if not rows:
        return rows
    names = [str(row.value('name')) for row in rows.values()]
    words = table_words(names)
    if words == names:
        return rows
    return {key: row if word == name else TableRegion(row, word)
            for (key, row), name, word in zip(rows.items(), names, words)}


def section_sides(db, case_path) -> dict | None:
    """DP-7875. The boundaries of the mesh of a Gmsh 2D or axisymmetric
    section: ``{'names': [...], 'front': name, 'back': name}``.

    A section is published one cell thick between two boundaries of its own,
    called as its settings say. The surfaces of the geometry are no boundary
    of that mesh: they are its cell zones, and its edges are its walls.
    ``None`` for any other case, and for a section with no mesh.
    """
    from pathlib import Path

    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id)
    from foammesh.core.import_export.couplings import boundary_names

    if not case_path:
        return None
    try:
        asks = getattr(ENGINE_REGISTRY.get(configured_engine_id(db)),
                       'meshes_a_section', None)
        if not callable(asks) or not asks(db):
            return None
        names = boundary_names(
            Path(case_path) / 'constant' / 'polyMesh' / 'boundary')
        if not names:
            return None
        front, back = (
            str(db.getValue(f'gmsh/dimensionality/{side}Patch') or side)
            for side in ('front', 'back'))
    except Exception:  # noqa: BLE001 - no engine, or a file not to be read
        return None
    return {'names': names, 'front': front if front in names else '',
            'back': back if back in names else ''}
