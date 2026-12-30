"""What a file of each format keeps of a mesh, known before it is written.

D09-S2. That a format loses the names of the boundaries was said only after
the file was there. The formats Gmsh writes are answered from the measured
matrix (``target-matrix.json``), so this and what is said on writing are one;
the others are what their writers here do.
"""
from __future__ import annotations

NAMES, REGIONS, PAIRS, POLYHEDRA = (
    'boundary_names', 'region_names', 'periodic_pairs', 'polyhedral_cells')

_SAID = {NAMES: 'boundary names', REGIONS: 'region names',
         PAIRS: 'periodic pairs', POLYHEDRA: 'polyhedral cells'}


def _keeps(*those) -> dict:
    return {what: what in those for what in _SAID}


#: The entries of the export list that are not written by Gmsh from its mesh.
_OWN = {
    'openfoam': _keeps(*_SAID),
    'openfoam_format': _keeps(*_SAID),      # the case itself, rewritten
    'vtk': _keeps(POLYHEDRA),
    # A pair arrives as two walls (``fluent_zones.pair_notes``).
    'fluent': _keeps(NAMES, REGIONS, POLYHEDRA),
}
#: Read for these: a mesh of tetrahedra with a periodic pair, or, for a
#: format that has none, of hexahedra.
_READ = ('3|tetrahedron|1|0|1', '3|hexahedron|1|0|1')


def by_gmsh(row: str) -> dict:
    """What the writer of matrix row *row* keeps; ``{}`` when not measured."""
    from foammesh.core.gmsh.export_writers import load_matrix

    cells = ((load_matrix().get('rows') or {}).get(row) or {}).get('cells')
    cell = next((cells[key] for key in _READ if cells and key in cells
                 and cells[key].get('state') != 'REFUSED'), None)
    if cell is None:
        return {}
    drops = ' | '.join(cell.get('drops') or ())
    every = 'physical group names are not' in drops
    kept = {
        NAMES: not (every or 'names of the boundaries are not' in drops),
        REGIONS: not (every or 'names of the cells are not' in drops),
        PAIRS: 'periodic pair' not in drops}
    if row == 'fluent':
        kept[PAIRS] = False
    return kept


def _msh_row(path) -> str:
    from foammesh.core.import_export.case_mesh import msh_file_format

    version, binary = (tuple(msh_file_format(path) or ()) + (0, 0))[:2] \
        if path else (0, 0)
    row = f'msh-{version:.1f}' if version else 'msh-4.1'
    return row + ('-binary' if binary and version >= 2.2 else '')


def of_entry(entry_id: str, source: str = 'derived', source_path='') -> dict:
    """What the export *entry_id* of the list keeps of the mesh."""
    if entry_id in _OWN:
        return dict(_OWN[entry_id])
    if entry_id == 'gmsh' and source != 'native':
        return _keeps(NAMES)                # from the OpenFOAM mesh
    row = _msh_row(source_path) if entry_id == 'gmsh' else entry_id
    kept = by_gmsh(row)
    if not kept:
        return {}
    if source != 'native' and entry_id != 'su2':
        kept[PAIRS] = False                 # the case mesh has no node pairs
    return {**kept, POLYHEDRA: False}


def sentence(kept, tr=str) -> str:
    """*kept* in one line: ``Kept: ... Not kept: ...``."""
    if not kept:
        return ''
    parts = []
    for head, wanted in ((tr('Kept: {0}.'), True),
                         (tr('Not kept: {0}.'), False)):
        some = [tr(_SAID[what]) for what in _SAID
                if kept.get(what) is wanted]
        if some:
            parts.append(head.format(', '.join(some)))
    return ' '.join(parts)
