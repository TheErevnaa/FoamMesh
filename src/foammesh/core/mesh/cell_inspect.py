"""Read one element of a Gmsh session mesh: tag, type, nodes, entity, quality.

Plan 41 GN13 (A-13, I-02). Gmsh's "Inspect element" lists an element's tag,
type, nodes and measures. The hand-over carries all of it as cell arrays
(``gmsh*``) and point data (``gmshNodeTag``), so the answer comes from the
dataset the element was drawn from -- no second trip to the session. The
cells read from a ``.msh`` carry the same (DP-8029), but for the partition.

No Qt: numpy and the VTK data model.
"""
from __future__ import annotations

import numpy as np

from foammesh.core import display_unit

from .handover_scene import ELEMENT_TYPE_NAMES, GMSH_NAMES

TAG_ARRAY = 'gmshElementTag'


def has_identity(dataSet) -> bool:
    """Whether *dataSet* is a piece of a mesh of Gmsh: its cells carry their
    tag and what they are."""
    return bool(dataSet is not None
                and dataSet.GetCellData().GetArray(TAG_ARRAY) is not None
                and dataSet.GetCellData().GetArray('gmshElementType')
                is not None)


def _value(array, cell):
    if array is None:
        return None
    return array.GetTuple1(int(cell))


def describe_cell(dataSet, cell: int) -> dict:
    """Everything the hand-over knows about cell *cell* of *dataSet*.

    Empty when the dataset carries no element tags (a polyMesh).
    """
    from foammesh.core.gmsh.element_quality import element_type_name
    from foammesh.core.gmsh.msh4 import DIM_PER_TYPE, NODES_PER_TYPE

    if not has_identity(dataSet) or not (
            0 <= int(cell) < dataSet.GetNumberOfCells()):
        return {}
    data = dataSet.GetCellData()
    type_code = int(_value(data.GetArray('gmshElementType'), cell) or 0)
    measures = {}
    for array_name, gmsh_name in GMSH_NAMES.items():
        value = _value(data.GetArray(array_name), cell)
        if value is not None and value == value:
            measures[gmsh_name] = float(value)
    ids = _point_ids(dataSet, cell)
    node_array = dataSet.GetPointData().GetArray('gmshNodeTag')
    nodes = ([int(node_array.GetTuple1(i)) for i in ids]
             if node_array is not None else [])
    coordinates = (np.array([dataSet.GetPoint(i) for i in ids])
                   if ids else np.zeros((0, 3)))
    centroid = coordinates.mean(axis=0) if len(coordinates) else np.zeros(3)
    dimension = _value(data.GetArray('gmshEntityDim'), cell)
    partition = _value(data.GetArray('gmshPartition'), cell)
    found = {
        'tag': int(_value(data.GetArray(TAG_ARRAY), cell)),
        'cell': int(cell),
        'type': (ELEMENT_TYPE_NAMES.get(type_code)
                 or element_type_name(type_code).lower()),
        'typeCode': type_code,
        'dimension': int(DIM_PER_TYPE.get(type_code, 0) if dimension is None
                         else dimension),
        'entity': int(_value(data.GetArray('gmshEntityTag'), cell) or 0),
        'physical': int(_value(data.GetArray('gmshPhysical'), cell) or 0),
        'nodes': nodes,
        # A second-order element of a .msh is drawn by its corners.
        'cornersOnly': 0 < len(nodes) < NODES_PER_TYPE.get(type_code, 0),
        'centroid': [float(x) for x in centroid],
        'size': (float(np.ptp(coordinates, axis=0).max())
                 if len(coordinates) else 0.0),
        'measures': measures,
    }
    if partition is not None:
        found['partition'] = int(partition)
    return found


def element_dimension(dataSet, cell: int) -> int:
    """The dimension of the element that cell *cell* draws, a part or all."""
    from foammesh.core.gmsh.msh4 import DIM_PER_TYPE

    return int(DIM_PER_TYPE.get(int(_value(dataSet.GetCellData().GetArray(
        'gmshElementType'), cell) or 0), 0))


def cell_of_face(volume, corners):
    """The cell of *volume* that has a face with these *corners*, or None.

    DP-8159. What is drawn of a polyMesh is its patches, or its outside, and
    neither says which cell a face is of: the cell has the face's points. Of
    the two cells of a face inside, the one its normal points out of.
    """
    from vtkmodules.util.numpy_support import vtk_to_numpy

    corners = np.asarray(corners, dtype=float)
    if (volume is None or volume.GetPoints() is None or len(corners) < 3
            or not hasattr(volume, 'GetCells')):
        return None
    points = vtk_to_numpy(volume.GetPoints().GetData())
    edges = np.linalg.norm(np.roll(corners, -1, axis=0) - corners, axis=1)
    # Points may be held in single precision on one side only.
    near = max(1e-3 * float(edges.min()), 1e-6 * float(np.abs(corners).max()))
    corner_of, first = {}, []
    # One pass over the points and one over the cells: the pointer asks this.
    beside = np.flatnonzero((points[:, 0] >= corners[:, 0].min() - near)
                            & (points[:, 0] <= corners[:, 0].max() + near))
    beside = beside[((points[beside] >= corners.min(axis=0) - near)
                     & (points[beside] <= corners.max(axis=0) + near)
                     ).all(axis=1)]
    for index, corner in enumerate(corners):
        close = beside[(np.abs(points[beside] - corner) <= near).all(axis=1)]
        if not len(close):
            return None
        corner_of.update(dict.fromkeys(close.tolist(), index))
        first = first or close.tolist()
    cells = volume.GetCells()
    nodes = vtk_to_numpy(cells.GetConnectivityArray())
    meets = nodes == first[0]
    for node in first[1:]:
        meets |= nodes == node
    offsets = vtk_to_numpy(cells.GetOffsetsArray())
    owners = np.searchsorted(offsets, np.flatnonzero(meets), side='right') - 1
    met = {}
    for owner in set(owners.tolist()):
        for node in nodes[offsets[owner]:offsets[owner + 1]].tolist():
            if node in corner_of:
                met.setdefault(owner, set()).add(corner_of[node])
    middle = corners.mean(axis=0)
    normal = np.cross(corners - middle,
                      np.roll(corners, -1, axis=0) - middle).sum(axis=0)
    found = [(float(np.dot(points[_point_ids(volume, owner)].mean(axis=0)
                           - middle, normal)), owner)
             for owner, seen in met.items() if len(seen) == len(corners)]
    return min(found)[1] if found else None


def _point_ids(dataSet, cell) -> list:
    from vtkmodules.vtkCommonCore import vtkIdList

    points = vtkIdList()
    dataSet.GetCellPoints(int(cell), points)
    return [points.GetId(i) for i in range(points.GetNumberOfIds())]


def find_cell(dataSets, tag: int):
    """``(dataset, cell)`` holding element *tag* in the first of *dataSets*
    that has it, or ``(None, None)``. Gmsh element tags are unique over the
    whole mesh, so the first hit is the element."""
    from vtkmodules.util.numpy_support import vtk_to_numpy

    for dataSet in dataSets:
        if not has_identity(dataSet):
            continue
        tags = vtk_to_numpy(dataSet.GetCellData().GetArray(TAG_ARRAY))
        # Gmsh numbers the elements in a row: no search, a hover asks this.
        row = int(tag) - int(tags[0]) if len(tags) else -1
        if 0 <= row < len(tags) and tags[row] == int(tag):
            return dataSet, row
        found = np.flatnonzero(tags == int(tag))
        if len(found):
            return dataSet, int(found[0])
    return None, None


def lines(description: dict) -> list:
    """The read-out, as ``(label, text)`` rows."""
    if not description:
        return []
    rows = [
        ('Element', f'{description["tag"]} ({description["type"]})'),
        ('Entity', f'dimension {description["dimension"]}, '
                   f'tag {description["entity"]}'),
        # DP-8233. As the hover box has it for a cell of an OpenFOAM mesh.
        *((('Centre', '({0:.4g}, {1:.4g}, {2:.4g}) {3}'.format(
            *(display_unit.to_display(value)
              for value in description['centroid']),
            display_unit.current())),)
          if description.get('centroid') is not None else ()),
        ('Physical group', str(description['physical'] or 'none')),
        *((('Partition', str(description['partition'] or 'none')),)
          if 'partition' in description else ()),
        ('Corner nodes' if description.get('cornersOnly') else 'Nodes',
         ', '.join(str(n) for n in description['nodes']) or '-'),
    ]
    from foammesh.core.gmsh.element_quality import length_power

    for name, value in description['measures'].items():
        # DP-7718. A size of the element in the project's unit, with it.
        factor, unit = display_unit.power_unit(
            length_power(name, description['dimension']))
        rows.append((name, f'{value * factor:.6g} {unit}'.rstrip()))
    return rows
