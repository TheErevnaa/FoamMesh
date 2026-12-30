"""What the cell or face under the cursor is, as a few lines (Plan 39 VI15, I2).

The viewport's 180 ms hover pick used to highlight a part and name it. The
readout says what is under the cursor: for a cell of a volume its id, zone,
refinement level, the four quality values and its size; for a face of a
boundary patch the patch's name and type, and the deviation when the patch is
painted by one. It reads the arrays already on the picked dataset, so a value
shown is the value the colouring and the worst-cell list use; nothing is
measured again.

Pure: it takes a ``vtkDataSet``, a cell id and a few optional facts, and
returns text and a dictionary. The view decides when to ask.
"""
from __future__ import annotations

import math

import numpy as np
from vtkmodules.util.numpy_support import vtk_to_numpy

from foammesh.core import display_unit
from foammesh.core.mesh import cell_inspect
from foammesh.rendering.measure import (
    area_text, cell_points, length_text, volume_text)

#: Cell-data arrays the readout knows, in the order it prints them.
LEVEL_ARRAY = 'cellLevel'
ZONE_ARRAY = 'cellZone'
ZONE_NAMES = 'cellZoneNames'
ORIGINAL_ID_ARRAYS = ('vtkOriginalCellIds', 'cellId', 'cellIds')
#: (array, label, format); a volume is written in the project's unit.
QUALITY_ROWS = (
    ('nonOrthoAngle', 'Non-orthogonality', '{:.1f}°'),
    ('skewness', 'Skewness', '{:.3g}'),
    ('cellAspectRatio', 'Aspect ratio', '{:.3g}'),
    ('cellVolume', 'Volume', ''),
    ('gmshSICN', 'SICN', '{:.3g}'),
    ('gmshSIGE', 'SIGE', '{:.3g}'),
    ('gmshGamma', 'Gamma', '{:.3g}'),
    ('gmshMinIsotropy', 'Isotropy', '{:.3g}'),
    ('gmshMinDetJac', 'Min Jacobian', '{:.3g}'),
    ('gmshVolume', 'Volume', ''),
)
_VOLUME_ARRAYS = ('cellVolume', 'gmshVolume')


def _value(array, index):
    if array is None or index < 0 or index >= array.GetNumberOfTuples():
        return None
    value = array.GetTuple1(index) if array.GetNumberOfComponents() == 1 else None
    return value


def cell_fields(data, cell: int) -> dict:
    """The raw values of one cell: ``{array name: value}`` for what is there."""
    out: dict = {}
    if data is None or cell < 0 or cell >= data.GetNumberOfCells():
        return out
    cells = data.GetCellData()
    for name in (LEVEL_ARRAY, ZONE_ARRAY) + tuple(
            row[0] for row in QUALITY_ROWS):
        array = cells.GetArray(name)
        value = _value(array, cell)
        if value is not None:
            out[name] = value
    return out


def original_id(data, cell: int) -> int:
    """The cell's id in the mesh: its stored original id, else its index."""
    cells = data.GetCellData()
    for name in ORIGINAL_ID_ARRAYS:
        value = _value(cells.GetArray(name), cell)
        if value is not None:
            return int(value)
    return int(cell)


def face_number(data, cell: int) -> int:
    """The face's number in its patch, from 0.

    DP-8747. The outside of a volume holds the faces of every patch, one
    patch after the other: a face there is counted from the start of its own.
    """
    ids = data.GetCellData().GetArray('patchId')
    patch = _value(ids, cell)
    if patch is None or patch < 0:
        return original_id(data, cell)
    return int(np.count_nonzero(vtk_to_numpy(ids)[:cell] == int(patch)))


def zone_name(data, value) -> str:
    """The name of a cell-zone code, or the code when there is no name."""
    labels = data.GetFieldData().GetAbstractArray(ZONE_NAMES)
    code = int(value)
    if labels is not None and 0 <= code < labels.GetNumberOfValues():
        return str(labels.GetValue(code))
    return str(code) if code >= 0 else ''


def cell_size(data, cell: int, fields: dict) -> float:
    """A length for the cell: the cube root of its volume.

    DP-9502. The volume of this one cell is worked out where the volumes of
    the mesh are not loaded: the diagonal of its box stood in for it, and one
    cell had two sizes. A flat element has the square root of its area."""
    for name in _VOLUME_ARRAYS:
        if name in fields:
            return float(abs(fields[name])) ** (1.0 / 3.0)
    one = data.GetCell(cell)
    if one.GetCellDimension() == 3:
        return _volume_of(one) ** (1.0 / 3.0)
    return math.sqrt(_simplex_content(one))


def _corners(cell) -> np.ndarray:
    points = cell.GetPoints()
    return np.array([points.GetPoint(index)
                     for index in range(points.GetNumberOfPoints())], float)


def _volume_of(cell) -> float:
    """The volume of a solid ``vtkCell`` from its faces, as OpenFOAM has it:
    a pyramid on each face, with its tip inside the cell."""
    if not cell.IsLinear():
        return _simplex_content(cell)
    tip = _corners(cell).mean(axis=0)
    parts, areas = [], []
    for index in range(cell.GetNumberOfFaces()):
        face = _corners(cell.GetFace(index)) - tip
        # The face as a fan about the mean of its points: it may be warped.
        middle, following = face.mean(axis=0), np.roll(face, -1, axis=0)
        fan = np.cross(face - middle, following - middle) / 2.0
        areas.append(fan.sum(axis=0))
        parts.append(float(np.sum(fan * (face + following + middle)) / 9.0))
    areas = np.array(areas)
    span = float(np.abs(areas).sum()) or 1.0
    if float(np.abs(areas.sum(axis=0)).max()) < 1e-6 * span:
        return abs(sum(parts))
    return sum(abs(part) for part in parts)     # faces listed either way round


def _simplex_content(cell) -> float:
    """The volume (or the area, or the length) of a cell in simplices."""
    from vtkmodules.vtkCommonCore import vtkIdList, vtkPoints

    points, step = vtkPoints(), cell.GetCellDimension() + 1
    if step < 2 or not cell.Triangulate(0, vtkIdList(), points):
        return 0.0
    corners = np.array([points.GetPoint(index)
                        for index in range(points.GetNumberOfPoints())], float)
    corners = corners[:len(corners) // step * step].reshape(-1, step, 3)
    edges = corners[:, 1:] - corners[:, :1]
    if step == 4:
        return float(np.abs(np.linalg.det(edges)).sum() / 6.0)
    if step == 3:
        return float(np.linalg.norm(
            np.cross(edges[:, 0], edges[:, 1]), axis=1).sum() / 2.0)
    return float(np.linalg.norm(edges[:, 0], axis=1).sum())


def is_volume_cell(fields: dict) -> bool:
    """Whether the picked cell carries volume-mesh arrays."""
    return any(name in fields for name in (
        LEVEL_ARRAY, ZONE_ARRAY, 'nonOrthoAngle', 'skewness',
        'cellAspectRatio', 'cellVolume', 'gmshSICN', 'gmshVolume'))


def centre(data, cell: int):
    """The mean of a cell's points, or ``None``."""
    if data is None or cell < 0 or cell >= data.GetNumberOfCells():
        return None
    points = data.GetCell(cell).GetPoints()
    count = points.GetNumberOfPoints() if points is not None else 0
    if count <= 0:
        return None
    total = [0.0, 0.0, 0.0]
    for index in range(count):
        point = points.GetPoint(index)
        for axis in range(3):
            total[axis] += point[axis]
    return tuple(value / count for value in total)


# DP-7644. The lengths of the card are in the project's unit and say so, as
# the Measure tool's are; they were raw metres without a unit.
def _centre_line(point) -> str:
    return 'Centre: ({0:.4g}, {1:.4g}, {2:.4g}) {3}'.format(
        *(display_unit.to_display(value) for value in point),
        display_unit.current())


def _size_line(data, cell: int, fields: dict) -> str:
    return 'Size: ' + length_text(cell_size(data, cell, fields))


#: What Gmsh calls the volume of an element, by the element's dimension.
_CONTENT = {1: ('Length', length_text), 2: ('Area', area_text)}


def _quality_lines(fields: dict, only: str = '', dimension=3) -> list[str]:
    """The rows of ``QUALITY_ROWS`` the cell has; *only* names a prefix."""
    lines = []
    for array, label, pattern in QUALITY_ROWS:
        if array not in fields or not array.startswith(only):
            continue
        write = pattern.format
        if array in _VOLUME_ARRAYS:
            label, write = _CONTENT.get(dimension, (label, volume_text))
        elif array == 'gmshMinDetJac':
            # DP-8158. A size of the element, as its volume is.
            write = _CONTENT.get(dimension, ('', volume_text))[1]
        lines.append('{0}: {1}'.format(label, write(fields[array])))
    return lines


def volume_cell(picked, cell: int, volume):
    """The volume cell a picked cell of a cut stands for.

    VI14 (hover). A cut or clipped volume is drawn as the surface of what
    survived the cut, and that surface carries only the arrays the volume had
    when it was cut -- often none. When the volume is at hand and the picked
    cell remembers the volume cell it came from (``vtkOriginalCellIds``), the
    answer is ``(cell id in the volume, volume)``; otherwise ``None``.
    """
    if volume is None or picked is None:
        return None
    array = picked.GetCellData().GetArray(ORIGINAL_ID_ARRAYS[0])
    value = _value(array, cell)
    if value is None:
        return None
    index = int(value)
    if index < 0 or index >= volume.GetNumberOfCells():
        return None
    return index


def _whole_element(data, cell: int, volume, tag: int):
    """``(dataset, cell)`` holding element *tag* whole, or ``(None, None)``.

    DP-8158. A cut is drawn by new points between the nodes and a prism by one
    of its faces: neither has the element's nodes. *volume* is what the drawn
    surface was made from; a cut knows the row, else the tag finds it.
    """
    if volume is None:
        # Nothing to look it up in: *data* has it, unless it draws a solid
        # by its faces.
        whole = (data.GetCell(cell).GetCellDimension()
                 == cell_inspect.element_dimension(data, cell))
        return (data, cell) if whole else (None, None)
    if volume is data:
        return data, cell
    row = volume_cell(data, cell, volume)
    if row is not None and _value(volume.GetCellData().GetArray(
            cell_inspect.TAG_ARRAY), row) == tag:
        return volume, row
    return cell_inspect.find_cell([volume], tag)


#: What the categories in an actor's id (``region:category:name``) are called.
_ZONES = {'cellZones': 'Cell zone', 'faceZones': 'Face zone',
          'regions': 'Region'}


def part_words(name: str) -> tuple:
    """DP-9662. ``(kind, name)`` of the part an actor's id stands for: a zone
    was called a patch, by its id. ``('', '')`` for a volume, which is no part
    with a name of its own."""
    pieces = str(name).replace('/', ':').split(':')
    if pieces[-1] == 'internalMesh' or not name:
        return '', ''
    for at, piece in enumerate(pieces[:-1]):
        if piece in _ZONES and at < 2:
            own = ':'.join(pieces[at + 1:])
            return _ZONES[piece], '/'.join([*pieces[:at], own])
    return 'Patch', name


def _element_lines(data, cell: int, name: str, fields: dict,
                   volume=None) -> list[str]:
    """A cell of the Gmsh session's mesh (Plan 41 GN17, A-13).

    Gmsh's Inspect element lists tag, type, nodes and quality; the hover says
    the same from the arrays the hand-over carries, with the patch's name when
    the cell is drawn as one.
    """
    found = cell_inspect.describe_cell(data, cell)
    whole, row = _whole_element(data, cell, volume, found['tag'])
    if whole is not None and whole is not data:
        found = cell_inspect.describe_cell(whole, row)
        fields = {**fields, **cell_fields(whole, row)}
    lines = []
    kind, own = part_words(name)
    if kind:
        lines.append('{0} {1}'.format(kind, own))
    lines.append('Element {0:,} ({1})'.format(found['tag'], found['type']))
    lines.append('Entity: dimension {0}, tag {1}'.format(
        found['dimension'], found['entity']))
    if found['physical']:
        lines.append('Physical group: {0}'.format(found['physical']))
    if found.get('partition'):
        lines.append('Partition: {0}'.format(found['partition']))
    if found['nodes'] and whole is not None:
        lines.append(('Corner nodes: {0}' if found['cornersOnly']
                      else 'Nodes: {0}').format(', '.join(
            str(node) for node in found['nodes'])))
    point = centre(whole, row)
    if point is not None:
        lines.append(_centre_line(point))
    lines += _quality_lines(fields, 'gmsh', found['dimension'])
    return lines


def volume_lines(data, cell: int, fields: dict, number: int,
                 zone: tuple = ()) -> list[str]:
    """Cell *cell* of a polyMesh, whose number in the mesh is *number*;
    *zone* is the kind and the name of the zone it is drawn as."""
    lines = ['Cell {0:,}'.format(number)]
    point = centre(data, cell)
    if point is not None:
        lines.append(_centre_line(point))
    if any(zone):
        lines.append('{0}: {1}'.format(*zone))
    elif ZONE_ARRAY in fields:
        zone = zone_name(data, fields[ZONE_ARRAY])
        if zone:
            lines.append('Zone: {0}'.format(zone))
    if LEVEL_ARRAY in fields:
        lines.append('Level: {0:d}'.format(int(fields[LEVEL_ARRAY])))
    lines += _quality_lines(fields)
    if (data.GetCell(cell).GetCellDimension() == 3
            or any(name in fields for name in _VOLUME_ARRAYS)):
        # A face the volume cell is drawn by does not have the cell's size.
        lines.append(_size_line(data, cell, fields))
    return lines


def describe(data, cell: int, name: str = '', *, patch_type: str = '',
             deviation_array: str | None = None,
             deviation_unit: str = '', volume=None,
             mesh=None) -> list[str]:
    """The readout's lines for one picked cell or face. Empty if nothing.

    ``volume`` is the complete volume the picked surface was cut from; with
    it, a cell picked on a cut says its volume id, centre and every cell
    array the volume carries even when the cut surface dropped them.
    ``mesh`` is the whole mesh the cells of a part of it are numbered in.
    """
    if data is None or cell < 0 or cell >= data.GetNumberOfCells():
        return []
    fields = cell_fields(data, cell)
    lines: list[str] = []
    if cell_inspect.has_identity(data):
        lines = _element_lines(data, cell, name, fields, volume)
        if lines[0].startswith('Patch '):
            lines += _patch_lines(data, cell, patch_type, deviation_array,
                                  deviation_unit)
        return lines
    kind, own = part_words(name)
    if volume is not None and kind == 'Patch':
        kind = own = ''                 # cells picked out of the volume
    source = volume_cell(data, cell, volume)
    if source is None and volume is not None:
        # DP-9662. The outside of a volume nobody cut has no cell numbers:
        # the cell is the one with this face.
        source = (cell if volume is data else cell_inspect.cell_of_face(
            volume, cell_points(data, cell)))
    if source is not None:
        # The volume's own values win: they are the cell's, not a copy of
        # whatever the cut kept.
        fields = {**fields, **cell_fields(volume, source)}
        number = source
        if mesh is not None and mesh is not volume:
            # A zone, or the failed cells, holds its cells alone, numbered from 0.
            number = cell_inspect.cell_of_face(
                mesh, cell_points(volume, source))
            if number is None:
                return ['{0} {1}'.format(kind, own)] if kind else []
            fields.update(cell_fields(mesh, number))
        return volume_lines(volume, source, fields, number, (kind, own))
    if is_volume_cell(fields):
        return volume_lines(data, cell, fields, original_id(data, cell))
    if not kind:
        # The surface of a cut volume that remembers nothing about the volume
        # is not a patch; naming it one is a wrong answer.
        return []
    lines.append('{0} {1}'.format(kind, own))
    if kind in ('Patch', 'Face zone'):
        lines.append('Face {0:,} of the {1}'.format(
            face_number(data, cell), kind.lower()))
    point = centre(data, cell)
    if point is not None:
        lines.append(_centre_line(point))
    return lines + _patch_lines(data, cell, patch_type, deviation_array,
                                deviation_unit)


def _patch_lines(data, cell: int, patch_type: str,
                 deviation_array: str | None, deviation_unit: str) -> list:
    """What a face says of its patch, and how far it is off the surface."""
    lines = []
    if patch_type:
        lines.append('Type: {0}'.format(patch_type))
    if deviation_array:
        value = _value(data.GetCellData().GetArray(deviation_array), cell)
        if value is not None:
            lines.append('Deviation: ' + (
                'not measured' if value != value
                else '{0:+.4g}{1}'.format(value, ' ' + deviation_unit
                                          if deviation_unit else '')))
    return lines
