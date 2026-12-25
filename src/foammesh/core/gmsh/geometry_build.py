"""Geometry build on the Gmsh session: the catalogue and the client (Plan 41 GN3).

Gmsh's ``Geometry > Elementary entities > Add`` and ``Transform`` menus, as data:

* :class:`Parameters` is ``Add > Parameter`` -- named values; any number field
  of any operation may hold an expression (``2*R + 1``) that names them.
* :data:`OPERATIONS` is the list of operations with every field, its kind
  (number, integer, boolean, choice, or a list of picked entities of one
  dimension) and its default.  The panel renders the form from it, and
  :func:`plan` turns the typed form into the ``session.build`` call.
* :class:`GeometryBuilder` runs an operation on the project's session and
  keeps the order of what was built, so the picking panel can refresh.

Nothing here imports Qt.  A typed value is never overwritten by a derived one:
expressions are kept as typed and only evaluated into the call.
"""
from __future__ import annotations

import ast
import contextlib
import copy
import json
import logging
import math
import operator
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from foammesh.core.quantities import names_text
from foammesh.support.utils import replace_retrying

#: Field kinds.
NUMBER, INTEGER, BOOLEAN, CHOICE, ENTITIES, TEXT = (
    'number', 'integer', 'boolean', 'choice', 'entities', 'text')
_DIM = {'Points': 0, 'Curves': 1, 'Surfaces': 2, 'Volumes': 3}


class BuildRefusal(ValueError):
    """The form cannot be built; the message says what to fix."""


# --------------------------------------------------------------------------- #
# Parameters and expressions
# --------------------------------------------------------------------------- #

_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub,
           ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.Pow: operator.pow, ast.Mod: operator.mod,
           ast.FloorDiv: operator.floordiv}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCTIONS = {name: getattr(math, name) for name in (
    'sin', 'cos', 'tan', 'asin', 'acos', 'atan', 'atan2', 'sqrt', 'exp',
    'log', 'log10', 'floor', 'ceil', 'hypot', 'radians', 'degrees')}
_FUNCTIONS.update(abs=abs, min=min, max=max)
_CONSTANTS = {'pi': math.pi, 'Pi': math.pi, 'e': math.e}


def evaluate(expression, names: dict | None = None) -> float:
    """A number or an arithmetic expression over *names*, safely."""
    if isinstance(expression, bool):
        raise BuildRefusal('a yes/no value is not a number')
    if isinstance(expression, (int, float)):
        return float(expression)
    text = str(expression).strip()
    if not text:
        raise BuildRefusal('the value is empty')
    scope = dict(_CONSTANTS)
    scope.update(names or {})
    try:
        tree = ast.parse(text, mode='eval')
    except SyntaxError as error:
        raise BuildRefusal('%r is not a number or an expression' % text
                           ) from error

    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(
                node.value, (int, float)) and not isinstance(node.value,
                                                             bool):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in scope:
                raise BuildRefusal('%r is not a defined parameter' % node.id)
            return float(scope[node.id])
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            return _BINARY[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _UNARY[type(node.op)](walk(node.operand))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _FUNCTIONS and not node.keywords):
            return float(_FUNCTIONS[node.func.id](
                *[walk(a) for a in node.args]))
        raise BuildRefusal('%r is not a number or an expression' % text)

    try:
        value = walk(tree)
    except BuildRefusal:
        raise
    except (ZeroDivisionError, OverflowError, ValueError, TypeError) as error:
        raise BuildRefusal('%r cannot be evaluated: %s' % (text, error)
                           ) from error
    if not math.isfinite(value):
        raise BuildRefusal('%r is not a finite number' % text)
    return value


class Parameters:
    """``Add > Parameter``: named values, each an expression of the earlier."""

    def __init__(self):
        self._rows: dict = {}

    def set(self, name: str, expression) -> float:
        name = str(name).strip()
        if not name.isidentifier() or name in _CONSTANTS \
                or name in _FUNCTIONS:
            raise BuildRefusal('%r is not a usable parameter name' % name)
        value = evaluate(expression, self.values())
        self._rows[name] = (str(expression), value)
        return value

    def remove(self, name: str) -> None:
        self._rows.pop(name, None)

    def values(self) -> dict:
        return {name: value for name, (_text, value) in self._rows.items()}

    def rows(self) -> list:
        return [(name, text, value)
                for name, (text, value) in self._rows.items()]

    def __contains__(self, name) -> bool:
        return name in self._rows


# --------------------------------------------------------------------------- #
# The catalogue
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Field:
    name: str
    title: str
    kind: str = NUMBER
    default: object = 0.0
    dim: int | None = None          # for ENTITIES: 0..3; None = any
    choices: tuple = ()
    optional: bool = False
    help: str = ''
    #: UXB3c. A length in model units: the panel shows and takes the project
    #: display unit and hands the expression over scaled to model units.
    #: DP-6549: on a TEXT field it is a list of lengths separated by commas
    #: (fillet radii, chamfer distances), each converted the same way.
    length: bool = False


@dataclass(frozen=True)
class Operation:
    id: str
    title: str
    group: str
    fields: tuple = ()
    row: str = ''                   # catalogue row it serves
    build_kind: str = ''            # session.build kind; '' = same as id
    fixed: tuple = ()               # ((name, value), ...) always sent

    @property
    def kind(self) -> str:
        return self.build_kind or self.id

    @property
    def kernels(self) -> tuple:
        """The geometry kernels this operation exists on."""
        return KERNELS_OF.get(self.kind, ('occ',))


def _f(name, title, kind=NUMBER, default=0.0, **kw):
    return Field(name, title, kind, default, **kw)


_XYZ = (_f('x', 'X', length=True), _f('y', 'Y', length=True),
        _f('z', 'Z', length=True))
_VEC = (_f('dx', 'dX', length=True), _f('dy', 'dY', length=True),
        _f('dz', 'dZ', length=True))
_AXIS = (_f('ax', 'Axis X', default=0.0), _f('ay', 'Axis Y', default=0.0),
         _f('az', 'Axis Z', default=1.0))
_ANGLE = _f('angle', 'Sweep angle (degrees)', default=360.0, optional=True,
            help='A full turn when left at 360.')
_ENTITIES = lambda dim=None, name='entities', title='Entities': _f(   # noqa
    name, title, ENTITIES, (), dim=dim)

# Plan 48 GM6: the layer table, a picked direction or axis, QuadTri / ScaleLast.
#: The layer table (count@cumulative height rows, "2@0.4, 3@1") is edited in
#: its own widget (``layer_preview``), not as a form field; ``plan`` takes it
#: from ``values['layer_table']`` for these operations.
LAYER_TABLE_OPS = ('extrude_translate', 'extrude_rotate', 'twist',
                   'extrude_normal', 'extrude_boundary_layer')
_PICK_DIRECTION = (
    _f('direction_curve', 'Direction from a curve (start to end)', ENTITIES,
       (), dim=1, optional=True,
       help='Pick an open curve: the vector above is taken from its start '
            'to its end point.'),
    _f('direction_scale', 'Scale of the picked direction', default=1.0,
       optional=True),
    _f('direction_reverse', 'Reverse the picked direction', BOOLEAN, False))
_PICK_AXIS = (
    _f('axis_curve', 'Axis from a curve (start to end)', ENTITIES, (),
       dim=1, optional=True,
       help='Pick an open curve: the axis passes through its start point '
            'along it; the point and axis above are replaced.'),)
_QUADTRI = (
    _f('quadtri', 'QuadTri transition (built-in kernel)', CHOICE, '',
       choices=('', 'add_verts', 'no_new_verts'),
       help='Join a recombined layer to an unstructured neighbour with '
            'pyramids and tetrahedra, with points added for them '
            '(QuadTriAddVerts) or without (QuadTriNoNewVerts). Built-in '
            'kernel only.'),
    _f('scale_last', 'Scale the last layer (built-in kernel)', BOOLEAN,
       False, help='ScaleLastLayer: the last layer follows the size of the '
                   'surface mesh. Built-in kernel only.'))

#: DP-8964. What a person reads for a choice; its own name goes to Gmsh.
CHOICE_WORDS = {
    'add_verts': 'Add points', 'no_new_verts': 'Add no points',
    'one_group': 'Both faces in one patch', 'pair': 'A patch for each face',
    'box': 'Box', 'sphere': 'Sphere', 'cylinder': 'Cylinder',
    'PolarSphere': 'Polar sphere',
    'ParametricSurface': 'Parametric surface',
    'DiscreteTrihedron': 'Discrete trihedron',
    'CorrectedFrenet': 'Corrected Frenet',
    'ConstantNormal': 'Constant normal', 'GuideAC': 'Guide AC',
    'GuidePlan': 'Guide plan', 'GuideACWithContact': 'Guide AC with contact',
    'GuidePlanWithContact': 'Guide plan with contact',
    'ChordLength': 'Chord length', 'IsoParametric': 'Isoparametric'}
#: What a blank choice stands for, by the field; else 'Gmsh default'.
BLANK_WORDS = {'quadtri': 'None', 'type': 'Gmsh default (Curved)',
               'trihedron': 'Gmsh default (Discrete trihedron)'}


def choice_words(spec, value) -> str:
    """The words the form shows for *value*, one of ``spec.choices``."""
    if not value:
        return BLANK_WORDS.get(spec.name, 'Gmsh default')
    return CHOICE_WORDS.get(value, value)


#: The Gmsh filling styles (``addBSplineFilling`` / ``addBezierFilling``).
FILLING_TYPES = ('', 'Stretch', 'Curved', 'Coons')
#: geo.addGeometry: the parametric geometries a point can be placed on.
PARAMETRIC_GEOMETRIES = ('Sphere', 'PolarSphere', 'ParametricSurface')
#: Integer fields that hold a list of loop numbers, and whether the list may
#: be left blank.
TAG_LISTS = ('loops', 'shells', 'trim_wires')

GROUPS = ('Parameter', 'Points', 'Curves', 'Surfaces and volumes',
          'Primitives', 'Shapes', 'Transform', 'Extrude', 'Boolean',
          'Delete', 'Presets')

# Plan 48 GM5: the geometry kernels. OpenCASCADE is the default; the
# built-in kernel has no solids, Booleans or shape operations, and OpenCASCADE
# has no Split curve or Twist. ``tests/plan48/gm5`` checks this table against
# the one in the session (``geometry_build_v1.KERNELS_OF``).
KERNELS = ('occ', 'geo')
KERNEL_TITLES = {'occ': 'OpenCASCADE', 'geo': 'Built-in'}
DEFAULT_KERNEL = 'occ'
_BOTH = ('occ', 'geo')
KERNELS_OF = {
    'parameter': _BOTH, 'point': _BOTH, 'line': _BOTH, 'circle_arc': _BOTH,
    'ellipse_arc': _BOTH, 'spline': _BOTH, 'bspline': _BOTH,
    'bezier': _BOTH, 'curve_loop': _BOTH, 'plane_surface': _BOTH,
    'surface_filling': _BOTH, 'surface_loop': _BOTH, 'volume': _BOTH,
    'translate': _BOTH, 'rotate': _BOTH, 'scale': _BOTH, 'mirror': _BOTH,
    'extrude': _BOTH, 'delete': _BOTH, 'surface_from_curves': _BOTH,
    'volume_from_surfaces': _BOTH,
    'split_curve': ('geo',), 'twist': ('geo',),
    'extrude_boundary_layer': ('geo',), 'case_2d': _BOTH,
    'axisymmetric_wedge': _BOTH,
    # Plan 48 GB (the OpenCASCADE-only ones are absent, as everywhere here)
    'copy': _BOTH, 'polyline': ('geo',), 'compound_spline': ('geo',),
    'compound_bspline': ('geo',), 'point_on_geometry': ('geo',),
    'parametric_geometry': ('geo',),
}
_OCC_PRIMITIVES = ('rectangle', 'disk', 'box', 'sphere', 'cylinder', 'cone',
                   'torus', 'wedge')
_OCC_BOOLEANS = ('boolean', 'farfield')
_WHY_NOT_BUILTIN = {
    'primitive': 'the built-in kernel has no primitive solids or surfaces '
                 '(rectangle, disk, box, sphere, cylinder, cone, torus, '
                 'wedge); build them from points, lines and extrusions',
    'boolean': 'the built-in kernel has no Boolean operations (union, '
               'intersection, difference, fragments); they are '
               'OpenCASCADE operations',
    'shape': 'this is an OpenCASCADE shape operation; the built-in kernel '
             'has no equivalent',
}
_WHY_NOT_OCC = {
    'split_curve': 'Split curve is a built-in kernel operation; '
                   'OpenCASCADE has no equivalent',
    'twist': 'Twist is a built-in kernel operation; Gmsh refuses a '
             'twisting extrusion with OpenCASCADE geometry',
    'extrude_boundary_layer': 'Extrude along normals is a built-in kernel '
                              'operation (geo.extrudeBoundaryLayer); '
                              'OpenCASCADE has no equivalent',
    'polyline': 'Polyline is a built-in kernel operation; OpenCASCADE has '
                'no equivalent (use a Spline, or a Wire of lines)',
    'compound_spline': 'Compound spline is a built-in kernel operation; '
                       'OpenCASCADE has no equivalent',
    'compound_bspline': 'Compound B-spline is a built-in kernel operation; '
                        'OpenCASCADE has no equivalent',
    'point_on_geometry': 'Point on a geometry is a built-in kernel '
                         'operation; OpenCASCADE has no equivalent',
    'parametric_geometry': 'A parametric geometry is a built-in kernel '
                           'operation; OpenCASCADE has no equivalent',
}

OPERATIONS = (
    Operation('parameter', 'Parameter', 'Parameter',
              (_f('name', 'Name', TEXT, 'R'), _f('value', 'Value', NUMBER,
                                                 1.0),
               _f('label', 'Label (shown in the Gmsh parameter panel)', TEXT,
                  '', optional=True,
                  help='Name, label and path become the ONELAB name '
                       'path/label, as in the Gmsh Parameter dialog.'),
               _f('path', 'Path (group in the parameter panel)', TEXT, '',
                  optional=True)), 'G-01'),
    Operation('point', 'Point', 'Points',
              _XYZ + (_f('size', 'Size at point (0 = none)', default=0.0,
                         optional=True, length=True),), 'G-02'),
    # DP-5558: geo.addPointOnGeometry places a point on a parametric
    # geometry made by geo.addGeometry (a Sphere, a PolarSphere or a
    # ParametricSurface), not on a model surface; (u, v) are that geometry's
    # parameters, not lengths.
    Operation('parametric_geometry', 'Parametric geometry (built-in kernel)',
              'Points',
              (_f('shape', 'Geometry', CHOICE, 'Sphere',
                  choices=PARAMETRIC_GEOMETRIES,
                  help='Sphere and Polar sphere take the centre and the '
                       'radius; Parametric surface takes x(u, v), y(u, v) '
                       'and z(u, v). Points are then placed on it by '
                       '"Point on a geometry" with its number.'),
               _f('x', 'Centre X', default=0.0, optional=True, length=True),
               _f('y', 'Centre Y', default=0.0, optional=True, length=True),
               _f('z', 'Centre Z', default=0.0, optional=True, length=True),
               _f('r', 'Radius', default=1.0, optional=True, length=True),
               _f('fx', 'x(u, v)', TEXT, '', optional=True),
               _f('fy', 'y(u, v)', TEXT, '', optional=True),
               _f('fz', 'z(u, v)', TEXT, '', optional=True)), 'G-02'),
    Operation('point_on_geometry', 'Point on a geometry (built-in kernel)',
              'Points',
              (_f('geometry', 'Parametric geometry number', INTEGER, 1,
                  help='The number "Parametric geometry" gave.'),
               _f('u', 'U (parameter on the geometry)'),
               _f('v', 'V (parameter on the geometry)'),
               _f('size', 'Size at point (0 = none)', default=0.0,
                  optional=True, length=True)), 'G-02'),
    Operation('line', 'Line', 'Curves',
              (_f('start', 'Start point', ENTITIES, (), dim=0),
               _f('end', 'End point', ENTITIES, (), dim=0)), 'G-03'),
    Operation('circle_arc', 'Circle arc', 'Curves',
              (_f('start', 'Start point', ENTITIES, (), dim=0),
               _f('center', 'Centre point', ENTITIES, (), dim=0),
               _f('end', 'End point', ENTITIES, (), dim=0)), 'G-03'),
    Operation('ellipse_arc', 'Ellipse arc', 'Curves',
              (_f('start', 'Start point', ENTITIES, (), dim=0),
               _f('center', 'Centre point', ENTITIES, (), dim=0),
               _f('major', 'Point on the major axis', ENTITIES, (), dim=0),
               _f('end', 'End point', ENTITIES, (), dim=0)), 'G-03'),
    Operation('circle', 'Circle (or arc by angles)', 'Curves',
              _XYZ + (_f('r', 'Radius', length=True),
                      _f('angle1', 'Start angle (degrees)', default=0.0,
                         optional=True),
                      _f('angle2', 'End angle (degrees)', default=360.0,
                         optional=True),
                      _f('zx', 'Normal X', default=0.0, optional=True),
                      _f('zy', 'Normal Y', default=0.0, optional=True),
                      _f('zz', 'Normal Z', default=0.0, optional=True,
                         help='All three zero: the Z axis.')), 'G-03'),
    Operation('ellipse', 'Ellipse (or arc by angles)', 'Curves',
              _XYZ + (_f('r1', 'Major radius', length=True),
                      _f('r2', 'Minor radius', length=True),
                      _f('angle1', 'Start angle (degrees)', default=0.0,
                         optional=True),
                      _f('angle2', 'End angle (degrees)', default=360.0,
                         optional=True),
                      _f('zx', 'Normal X', default=0.0, optional=True),
                      _f('zy', 'Normal Y', default=0.0, optional=True),
                      _f('zz', 'Normal Z', default=0.0, optional=True),
                      _f('xx', 'Major axis X', default=0.0, optional=True),
                      _f('xy', 'Major axis Y', default=0.0, optional=True),
                      _f('xz', 'Major axis Z', default=0.0, optional=True,
                         help='All three zero: the X axis.')), 'G-03'),
    Operation('wire', 'Wire (curves joined in order)', 'Curves',
              (_f('curves', 'Curves, in order', ENTITIES, (), dim=1),
               _f('check_closed', 'Check that the wire is closed', BOOLEAN,
                  False)), 'G-03'),
    Operation('split_curve', 'Split curve (built-in kernel)', 'Curves',
              (_f('curve', 'Curve', ENTITIES, (), dim=1),
               _f('points', 'Points on the curve, where it is cut', ENTITIES,
                  (), dim=0)), 'G-03'),
    Operation('fillet_2d', 'Fillet two curves (2D)', 'Curves',
              (_f('curves', 'The two curves', ENTITIES, (), dim=1),
               _f('radius', 'Radius', default=0.1, length=True),
               _f('reverse', 'Round the other corner', BOOLEAN, False)),
              'G-03'),
    Operation('chamfer_2d', 'Chamfer two curves (2D)', 'Curves',
              (_f('curves', 'The two curves', ENTITIES, (), dim=1),
               _f('distance1', 'Distance on the first curve', default=0.1,
                  length=True),
               _f('distance2', 'Distance on the second (blank = same)',
                  default=0.0, optional=True, length=True)), 'G-03'),
    Operation('spline', 'Spline', 'Curves',
              (_f('points', 'Points, in order', ENTITIES, (), dim=0),),
              'G-03'),
    Operation('bspline', 'B-spline', 'Curves',
              (_f('points', 'Control points, in order', ENTITIES, (),
                  dim=0),), 'G-03'),
    Operation('bezier', 'Bezier', 'Curves',
              (_f('points', 'Control points, in order', ENTITIES, (),
                  dim=0),), 'G-03'),
    Operation('polyline', 'Polyline (built-in kernel)', 'Curves',
              (_f('points', 'Points, in order', ENTITIES, (), dim=0),),
              'G-03'),
    Operation('compound_spline', 'Compound spline (built-in kernel)',
              'Curves',
              (_f('curves', 'Curves to sample, in order', ENTITIES, (),
                  dim=1),
               _f('intervals', 'Sampling intervals on each curve', INTEGER,
                  5)), 'G-03'),
    Operation('compound_bspline', 'Compound B-spline (built-in kernel)',
              'Curves',
              (_f('curves', 'Curves to sample, in order', ENTITIES, (),
                  dim=1),
               _f('intervals', 'Sampling intervals on each curve', INTEGER,
                  20)), 'G-03'),
    Operation('curve_loop', 'Curve loop', 'Surfaces and volumes',
              (_f('curves', 'Curves, in order', ENTITIES, (), dim=1),),
              'G-04'),
    Operation('plane_surface', 'Plane surface', 'Surfaces and volumes',
              (_f('loops', 'Curve loops (outer first, then holes)', INTEGER,
                  '', help='Loop numbers from "Curve loop", separated '
                           'by commas.'),), 'G-04'),
    Operation('surface_filling', 'Surface filling', 'Surfaces and volumes',
              (_f('loops', 'Curve loop', INTEGER, ''),), 'G-04'),
    Operation('bspline_filling', 'B-spline filling', 'Surfaces and volumes',
              (_f('loops', 'Curve loop (2 to 4 B-spline curves)', INTEGER, ''),
               _f('type', 'Filling type', CHOICE, '',
                  choices=FILLING_TYPES,
                  help='Curved: the most rounded patch; Stretch: '
                       'the flattest; Coons: a rounded patch with less '
                       'depth (every curve needs at least 4 control '
                       'points).')),
              'G-04'),
    Operation('bezier_filling', 'Bezier filling', 'Surfaces and volumes',
              (_f('loops', 'Curve loop (2 to 4 Bezier curves)', INTEGER, ''),
               _f('type', 'Filling type', CHOICE, '',
                  choices=FILLING_TYPES,
                  help='Curved: the most rounded patch; Stretch: '
                       'the flattest; Coons: a rounded patch with less '
                       'depth.')), 'G-04'),
    Operation('bspline_surface', 'B-spline surface from control points',
              'Surfaces and volumes',
              (_f('points', 'Control points, row by row', ENTITIES, (),
                  dim=0),
               _f('num_points_u', 'Control points along U (one row)',
                  INTEGER, 3),
               _f('degree_u', 'Degree along U', INTEGER, 3),
               _f('degree_v', 'Degree along V', INTEGER, 3),
               _f('weights', 'Weights (one per control point, blank = 1)',
                  TEXT, '', optional=True),
               _f('knots_u', 'Knots along U (blank = Gmsh computes them)',
                  TEXT, '', optional=True),
               _f('knots_v', 'Knots along V (blank = Gmsh computes them)',
                  TEXT, '', optional=True),
               _f('multiplicities_u', 'Knot multiplicities along U', TEXT,
                  '', optional=True),
               _f('multiplicities_v', 'Knot multiplicities along V', TEXT,
                  '', optional=True),
               _f('trim_wires', 'Trim with curve loops (outer first, then '
                                'holes)', INTEGER, '', optional=True,
                  help='Loop numbers from "Curve loop", separated by '
                       'commas. Blank: the whole patch.'),
               _f('wire_3d', 'The trimming curves are 3D curves projected '
                              'on the surface', BOOLEAN, False)), 'G-04'),
    Operation('bezier_surface', 'Bezier surface from control points',
              'Surfaces and volumes',
              (_f('points', 'Control points, row by row', ENTITIES, (),
                  dim=0),
               _f('num_points_u', 'Control points along U (one row)',
                  INTEGER, 3),
               _f('trim_wires', 'Trim with curve loops (outer first, then '
                                'holes)', INTEGER, '', optional=True,
                  help='Loop numbers from "Curve loop", separated by '
                       'commas. Blank: the whole patch.'),
               _f('wire_3d', 'The trimming curves are 3D curves projected '
                              'on the surface', BOOLEAN, False)), 'G-04'),
    Operation('trimmed_surface', 'Trim a surface', 'Surfaces and volumes',
              (_f('surface', 'Surface', ENTITIES, (), dim=2),
               _f('trim_wires', 'Trim with curve loops (outer first, then '
                                'holes)', INTEGER, ''),
               _f('wire_3d', 'The trimming curves are 3D curves projected '
                              'on the surface', BOOLEAN, False)), 'G-04'),
    Operation('surface_loop', 'Surface loop', 'Surfaces and volumes',
              (_f('surfaces', 'Surfaces', ENTITIES, (), dim=2),), 'G-04'),
    Operation('volume', 'Volume', 'Surfaces and volumes',
              (_f('shells', 'Surface loops', INTEGER, '',
                  help='Loop numbers from "Surface loop", separated by '
                       'commas.'),), 'G-04'),
    Operation('surface_from_curves', 'Surface from curves', 'Surfaces and '
                                                              'volumes',
              (_f('curves', 'Curves around the surface, in order', ENTITIES,
                  (), dim=1),), 'G-04'),
    Operation('volume_from_surfaces', 'Volume from surfaces',
              'Surfaces and volumes',
              (_f('surfaces', 'Surfaces around the volume', ENTITIES, (),
                  dim=2),), 'G-04'),
    Operation('rectangle', 'Rectangle', 'Primitives',
              _XYZ + (_f('dx', 'Width', length=True),
                      _f('dy', 'Height', length=True),
                      _f('rounded', 'Corner radius', default=0.0,
                         optional=True, length=True)), 'G-05'),
    Operation('disk', 'Disk', 'Primitives',
              _XYZ + (_f('rx', 'Radius X', length=True),
                      _f('ry', 'Radius Y (blank = circle)', default=0.0,
                         optional=True, length=True)), 'G-05'),
    Operation('box', 'Box', 'Primitives',
              _XYZ + (_f('dx', 'Length X', length=True),
                      _f('dy', 'Length Y', length=True),
                      _f('dz', 'Length Z', length=True)), 'G-05'),
    Operation('sphere', 'Sphere', 'Primitives',
              _XYZ + (_f('r', 'Radius', length=True),
                      _f('lat1', 'South latitude cut (degrees)',
                         default=-90.0, optional=True),
                      _f('lat2', 'North latitude cut (degrees)',
                         default=90.0, optional=True), _ANGLE), 'G-05'),
    Operation('cylinder', 'Cylinder', 'Primitives',
              _XYZ + _VEC + (_f('r', 'Radius', length=True), _ANGLE), 'G-05'),
    Operation('cone', 'Cone', 'Primitives',
              _XYZ + _VEC + (_f('r1', 'Start radius', length=True),
                             _f('r2', 'End radius', length=True), _ANGLE), 'G-05'),
    Operation('torus', 'Torus', 'Primitives',
              _XYZ + (_f('r1', 'Major radius', length=True),
                      _f('r2', 'Minor radius', length=True), _ANGLE), 'G-05'),
    Operation('wedge', 'Wedge', 'Primitives',
              _XYZ + _VEC + (_f('ltx', 'Top length X', default=0.0,
                                optional=True, length=True),), 'G-05'),
    Operation('pipe', 'Pipe (sweep a profile along a path)', 'Shapes',
              (_ENTITIES(name='profile', title='Profile (curve or surface)'),
               _f('path', 'Path curves, in order', ENTITIES, (), dim=1),
               _f('trihedron', 'Trihedron', CHOICE, '',
                  choices=('', 'DiscreteTrihedron', 'CorrectedFrenet',
                           'Fixed', 'Frenet', 'ConstantNormal', 'Darboux',
                           'GuideAC', 'GuidePlan', 'GuideACWithContact',
                           'GuidePlanWithContact'),
                  help='How the profile is turned along the path.')),
              'G-07'),
    Operation('thrusections', 'Loft through sections', 'Shapes',
              (_f('section1', 'Section 1 curves', ENTITIES, (), dim=1),
               _f('section2', 'Section 2 curves', ENTITIES, (), dim=1),
               _f('section3', 'Section 3 curves', ENTITIES, (), dim=1,
                  optional=True),
               _f('section4', 'Section 4 curves', ENTITIES, (), dim=1,
                  optional=True),
               _f('make_solid', 'Make a solid', BOOLEAN, True),
               _f('make_ruled', 'Ruled surfaces', BOOLEAN, False),
               _f('max_degree', 'Maximum degree (-1 = Gmsh default)',
                  INTEGER, -1),
               _f('continuity', 'Continuity', CHOICE, '',
                  choices=('', 'C0', 'G1', 'C1', 'G2', 'C2', 'C3', 'CN')),
               _f('parametrization', 'Parametrization', CHOICE, '',
                  choices=('', 'ChordLength', 'Centripetal',
                           'IsoParametric')),
               _f('smoothing', 'Smoothing', BOOLEAN, False)), 'G-07'),
    Operation('thick_solid', 'Thick solid (shell a volume)', 'Shapes',
              (_f('volume', 'Volume', ENTITIES, (), dim=3),
               _f('exclude', 'Surfaces to leave open', ENTITIES, (), dim=2,
                  optional=True),
               _f('offset', 'Thickness (negative = inwards)', default=-0.1,
                  length=True)), 'G-05'),
    Operation('offset_curve', 'Offset a curve loop', 'Shapes',
              (_f('curves', 'Curves of the loop, in order', ENTITIES, (),
                  dim=1),
               _f('offset', 'Offset', default=0.1, length=True)), 'G-03'),
    Operation('fillet', 'Fillet edges of a volume', 'Shapes',
              (_f('volumes', 'Volumes', ENTITIES, (), dim=3),
               _f('curves', 'Edges to round', ENTITIES, (), dim=1),
               # DP-6549: lengths, typed in the display unit like the rest
               _f('radii', 'Radius (one, or one per edge, with commas)',
                  TEXT, '0.1', length=True),
               _f('remove_volume', 'Remove the original volume', BOOLEAN,
                  True)), 'G-05'),
    Operation('chamfer', 'Chamfer edges of a volume', 'Shapes',
              (_f('volumes', 'Volumes', ENTITIES, (), dim=3),
               _f('curves', 'Edges to cut', ENTITIES, (), dim=1),
               _f('surfaces', 'A face next to each edge (same count)',
                  ENTITIES, (), dim=2),
               _f('distances', 'Distance (one, or one per edge, with commas)',
                  TEXT, '0.1', length=True),
               _f('remove_volume', 'Remove the original volume', BOOLEAN,
                  True)), 'G-05'),
    Operation('defeature', 'Defeature (remove faces)', 'Shapes',
              (_f('volumes', 'Volumes', ENTITIES, (), dim=3),
               _f('surfaces', 'Faces to remove', ENTITIES, (), dim=2),
               _f('remove_volume', 'Remove the original volume', BOOLEAN,
                  True)), 'G-05'),
    Operation('to_nurbs', 'Convert to NURBS', 'Shapes',
              (_ENTITIES(),), 'G-05'),
    Operation('heal', 'Heal the picked shapes', 'Shapes',
              (_ENTITIES(),
               _f('tolerance', 'Tolerance', default=1e-8, length=True),
               _f('fix_degenerated', 'Fix degenerated edges and faces',
                  BOOLEAN, True),
               _f('fix_small_edges', 'Fix small edges', BOOLEAN, True),
               _f('fix_small_faces', 'Fix small faces', BOOLEAN, True),
               _f('sew_faces', 'Sew faces', BOOLEAN, True),
               _f('make_solids', 'Make solids', BOOLEAN, True)), 'G-05'),
    Operation('translate', 'Translate', 'Transform',
              (_ENTITIES(),) + _VEC + (
                  _f('copy', 'Copy (keep the original)', BOOLEAN, False),),
              'G-06'),
    Operation('rotate', 'Rotate', 'Transform',
              (_ENTITIES(),) + _XYZ + _AXIS + (
                  _f('angle', 'Angle (degrees)', default=90.0),
                  _f('copy', 'Copy (keep the original)', BOOLEAN, False)),
              'G-06'),
    Operation('scale', 'Scale', 'Transform',
              (_ENTITIES(),) + _XYZ + (
                  _f('a', 'Factor X', default=1.0),
                  _f('b', 'Factor Y', default=1.0),
                  _f('c', 'Factor Z', default=1.0),
                  _f('copy', 'Copy (keep the original)', BOOLEAN, False)),
              'G-06'),
    Operation('mirror', 'Symmetry (mirror)', 'Transform',
              (_ENTITIES(),
               _f('a', 'Plane A (a x + b y + c z + d = 0)', default=1.0),
               _f('b', 'Plane B', default=0.0),
               _f('c', 'Plane C', default=0.0),
               _f('d', 'Plane D', default=0.0, length=True),
               _f('copy', 'Copy (keep the original)', BOOLEAN, True)),
              'G-06'),
    Operation('copy', 'Copy', 'Transform', (_ENTITIES(),), 'G-06'),
    Operation('affine_transform', 'Affine transformation (matrix)',
              'Transform',
              (_ENTITIES(),
               _f('matrix', '12 or 16 numbers of the 4 × 4 matrix, row by row',
                  TEXT, '1,0,0,0, 0,1,0,0, 0,0,1,0'),
               _f('copy', 'Copy (keep the original)', BOOLEAN, False)),
              'G-06'),
    Operation('extrude_translate', 'Extrude along a vector', 'Extrude',
              (_ENTITIES(),) + _VEC + _PICK_DIRECTION + (
                  _f('layers', 'Layers (0 = one, unstructured)', INTEGER, 0),
                  _f('recombine', 'Recombine (hexes / quads)', BOOLEAN,
                     False)) + _QUADTRI, 'G-07', 'extrude',
              (('mode', 'translate'),)),
    Operation('extrude_rotate', 'Extrude by rotation (revolve)', 'Extrude',
              (_ENTITIES(),) + _XYZ + _AXIS + _PICK_AXIS + (
                  _f('angle', 'Angle (degrees)', default=360.0),
                  _f('layers', 'Layers (0 = one, unstructured)', INTEGER, 0),
                  _f('recombine', 'Recombine (hexes / quads)', BOOLEAN,
                     False)) + _QUADTRI, 'G-07', 'extrude',
              (('mode', 'rotate'),)),
    Operation('twist', 'Twisting extrusion (built-in kernel)', 'Extrude',
              (_ENTITIES(),) + _XYZ + _VEC + _AXIS + _PICK_DIRECTION
              + _PICK_AXIS + (
                  _f('angle', 'Twist angle (degrees)', default=30.0),
                  _f('layers', 'Layers (0 = one, unstructured)', INTEGER, 0),
                  _f('recombine', 'Recombine (hexes / quads)', BOOLEAN,
                     False)), 'G-07'),
    Operation('extrude_normal', 'Extrude along the normal', 'Extrude',
              (_ENTITIES(2, title='Surfaces'),
               _f('distance', 'Distance', default=1.0, length=True),
               _f('layers', 'Layers (0 = one, unstructured)', INTEGER, 0),
               _f('recombine', 'Recombine (hexes / quads)', BOOLEAN,
                  False)) + _QUADTRI, 'G-07', 'extrude',
              (('mode', 'normal'),)),
    Operation('extrude_boundary_layer',
              'Extrude along the normals (boundary layer, built-in kernel)',
              'Extrude',
              (_ENTITIES(title='Curves or surfaces'),
               _f('thickness', 'Total thickness (0 = from a view)',
                  default=0.1, length=True),
               _f('layers', 'Layers (0 = one)', INTEGER, 0),
               _f('recombine', 'Recombine (hexes / quads)', BOOLEAN, True),
               _f('second', 'Second order layers', BOOLEAN, False),
               _f('view_index', 'View carrying the thickness (-1 = none)',
                  INTEGER, -1)), 'G-07'),
    Operation('fuse', 'Union (fuse)', 'Boolean',
              (_ENTITIES(name='objects', title='Objects'),
               _ENTITIES(name='tools', title='Tools'),
               _f('remove_object', 'Remove the objects', BOOLEAN, True),
               _f('remove_tool', 'Remove the tools', BOOLEAN, True)),
              'G-08', 'boolean', (('operation', 'fuse'),)),
    Operation('intersect', 'Intersection', 'Boolean',
              (_ENTITIES(name='objects', title='Objects'),
               _ENTITIES(name='tools', title='Tools'),
               _f('remove_object', 'Remove the objects', BOOLEAN, True),
               _f('remove_tool', 'Remove the tools', BOOLEAN, True)),
              'G-08', 'boolean', (('operation', 'intersect'),)),
    Operation('cut', 'Difference (cut)', 'Boolean',
              (_ENTITIES(name='objects', title='Objects'),
               _ENTITIES(name='tools', title='Tools'),
               _f('remove_object', 'Remove the objects', BOOLEAN, True),
               _f('remove_tool', 'Remove the tools', BOOLEAN, True)),
              'G-08', 'boolean', (('operation', 'cut'),)),
    Operation('fragment', 'Fragments', 'Boolean',
              (_ENTITIES(name='objects', title='Objects'),
               _f('tools', 'Tools (blank = the objects fragment each '
                            'other)', ENTITIES, (), optional=True),
               _f('remove_object', 'Remove the objects', BOOLEAN, True),
               _f('remove_tool', 'Remove the tools', BOOLEAN, True)),
              'G-08', 'boolean', (('operation', 'fragment'),)),
    Operation('delete', 'Delete', 'Delete',
              (_ENTITIES(), _f('recursive', 'Recursive (also the entities '
                                            'it is made of)', BOOLEAN,
                               False)), 'G-09'),
    Operation('case_2d', '2D case: extrude one cell', 'Presets',
              (_ENTITIES(2, title='Surfaces'),
               _f('thickness', 'Thickness', default=0.1, length=True),
               _f('nx', 'Direction X', default=0.0),
               _f('ny', 'Direction Y', default=0.0),
               _f('nz', 'Direction Z', default=1.0),
               _f('naming', 'Front and back patches', CHOICE, 'one_group',
                  choices=('one_group', 'pair'),
                  help='One patch for both faces is the empty patch '
                       'OpenFOAM takes; or front and back apart.'),
               _f('front_back_name', 'Patch name (both faces)', TEXT,
                  'frontAndBack', optional=True),
               _f('front_name', 'Front patch name (pair)', TEXT, 'front',
                  optional=True),
               _f('back_name', 'Back patch name (pair)', TEXT, 'back',
                  optional=True),
               _f('sides_name', 'Side patch name (blank: leave unnamed)',
                  TEXT, '', optional=True),
               _f('fluid_name', 'Volume name (blank: leave unnamed)', TEXT,
                  '', optional=True)), 'G-07'),
    Operation('axisymmetric_wedge', 'Axisymmetric wedge', 'Presets',
              (_ENTITIES(2, title='Surfaces'),
               _f('angle', 'Wedge angle (degrees)', default=5.0),
               _f('symmetric', 'Symmetric about the picked plane', BOOLEAN,
                  True,
                  help='Half the angle on each side of the picked plane, '
                       'which is what an OpenFOAM wedge expects. Off: the '
                       'wedge is revolved from the picked plane on one '
                       'side only.')) + _XYZ + (
                  _f('ax', 'Axis X', default=1.0),
                  _f('ay', 'Axis Y', default=0.0),
                  _f('az', 'Axis Z', default=0.0)) + _PICK_AXIS + (
                  _f('front_name', 'Front patch name', TEXT, 'wedgeFront',
                     optional=True),
                  _f('back_name', 'Back patch name', TEXT, 'wedgeBack',
                     optional=True),
                  _f('sides_name', 'Side patch name (blank: leave unnamed)',
                     TEXT, '', optional=True),
                  _f('fluid_name', 'Volume name (blank: leave unnamed)',
                     TEXT, '', optional=True)), 'G-07'),
    Operation('farfield', 'Farfield (primitive and cut)', 'Presets',
              (_f('shape', 'Shape', CHOICE, 'box',
                  choices=('box', 'sphere', 'cylinder')),
               _f('padding', 'Padding (box: model diagonals)', default=2.0),
               _f('radius', 'Radius (sphere, cylinder)', default=0.0,
                  optional=True, length=True),
               _f('length', 'Length (cylinder)', default=0.0,
                  optional=True, length=True)), 'G-05, G-08'),
)

_BY_ID = {op.id: op for op in OPERATIONS}


def operation(op_id: str) -> Operation:
    try:
        return _BY_ID[op_id]
    except KeyError:
        raise BuildRefusal('there is no geometry operation %r' % op_id
                           ) from None


def operations_in(group: str) -> tuple:
    return tuple(op for op in OPERATIONS if op.group == group)


def unavailable(op_id: str, kernel: str) -> str:
    """Why *op_id* cannot be used on *kernel* (the panel greys it with this),
    or ``''`` when it can."""
    if kernel not in KERNELS:
        raise BuildRefusal('the geometry kernel must be one of %s'
                           % ', '.join(KERNELS))
    op = operation(op_id)
    if kernel in op.kernels:
        return ''
    if kernel == 'geo':
        if op.kind in _OCC_PRIMITIVES:
            return _WHY_NOT_BUILTIN['primitive']
        if op.kind in _OCC_BOOLEANS:
            return _WHY_NOT_BUILTIN['boolean']
        return _WHY_NOT_BUILTIN['shape']
    return _WHY_NOT_OCC.get(op.kind, 'this operation exists only on the '
                                     'built-in kernel')


def available(kernel: str) -> tuple:
    """The operations that exist on *kernel*."""
    return tuple(op for op in OPERATIONS if not unavailable(op.id, kernel))


# --------------------------------------------------------------------------- #
# From a typed form to the session call
# --------------------------------------------------------------------------- #

#: DP-8454. The lists in which a minus means something: the curve is walked
#: from its end to its start, the surface looks the other way.
_DIRECTED = {('curve_loop', 'curves'), ('surface_from_curves', 'curves'),
             ('surface_loop', 'surfaces'),
             ('volume_from_surfaces', 'surfaces')}


def takes_direction(op_id: str, name: str) -> bool:
    return (op_id, name) in _DIRECTED


def number_refusal(tag: int, directed: bool) -> str:
    """Why *tag* is no number of an entity here, or ``''`` (DP-8454)."""
    if tag > 0 or tag and directed:
        return ''
    if not tag:
        return 'the numbers of the entities start at 1, and 0 was given'
    return ('%d has a minus, which stands for a direction and has a meaning '
            'only for the curves and the surfaces of a loop; give %d'
            % (tag, -tag))


def _entity_list(op, spec, raw) -> list:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw = [raw]
    items = []
    for entity in (raw or ()):
        if isinstance(entity, (int, float)) and not isinstance(entity, bool):
            # DP-6147. A bare tag is taken for a field of one dimension; a
            # field of any dimension needs the pair, and says so.
            if spec.dim is None:
                raise BuildRefusal(
                    '%s takes [dimension, tag] pairs, for example [[2, 1]] '
                    'for surface 1; %r is a bare number'
                    % (spec.title, entity))
            entity = (spec.dim, entity)
        try:
            items.append(tuple(entity))
        except TypeError:
            raise BuildRefusal('%s takes [dimension, tag] pairs, for '
                               'example [[2, 1]]; got %r'
                               % (spec.title, entity)) from None
    if not items:
        raise BuildRefusal('%s: pick at least one entity in the viewport'
                           % spec.title)
    out = []
    for dim, tag in items:
        if spec.dim is not None and dim != spec.dim:
            raise BuildRefusal('%s takes %s, but a %s was picked'
                               % (spec.title, _dim_word(spec.dim, True),
                                  _dim_word(dim)))
        reason = number_refusal(int(tag), takes_direction(op.id, spec.name))
        if reason:
            raise BuildRefusal('%s: %s' % (spec.title, reason))
        out.append((int(dim), int(tag)))
    return out


def _dim_word(dim, plural=False):
    word = ('point', 'curve', 'surface', 'volume')[dim]
    return word + 's' if plural else word


def _tag_list(spec, raw) -> list:
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = [p for p in str(raw).replace(';', ',').split(',')
                 if p.strip()]
    try:
        tags = [int(float(p)) for p in parts]
    except (TypeError, ValueError):
        raise BuildRefusal('%s: give whole numbers separated by commas'
                           % spec.title) from None
    if not tags:
        raise BuildRefusal('%s: give at least one number' % spec.title)
    return tags


def plan(op_id: str, values: dict, parameters: Parameters | None = None
         ) -> tuple:
    """``(kind, kwargs)`` for ``session.build``, or a :class:`BuildRefusal`.

    *values* holds what the form holds: numbers or expressions for number
    fields, ``(dim, tag)`` pairs for entity fields.  Entities that are
    points, curves or surfaces *as tags* (a line from two points) are sent as
    plain tag lists; transforms, extrusions, booleans and delete are sent as
    dimension-tag pairs.
    """
    op = operation(op_id)
    names = parameters.values() if parameters else {}
    sent: dict = {}
    for spec in op.fields:
        raw = values.get(spec.name, spec.default)
        if spec.kind == ENTITIES and spec.optional and not raw:
            continue
        if spec.kind == ENTITIES:
            picked = _entity_list(op, spec, raw)
            if spec.dim is not None and spec.name != 'entities':
                sent[spec.name] = [tag for _dim, tag in picked]
                if spec.name in ('start', 'end', 'center', 'major'):
                    if len(picked) != 1:
                        raise BuildRefusal('%s: pick exactly one point'
                                           % spec.title)
                    sent[spec.name] = picked[0][1]
            else:
                sent[spec.name] = [list(e) for e in picked]
        elif spec.kind == BOOLEAN:
            sent[spec.name] = bool(raw)
        elif spec.kind == CHOICE:
            if raw not in spec.choices and not (raw is None
                                                and '' in spec.choices):
                raise BuildRefusal('%s must be one of %s'
                                   % (spec.title, ', '.join(
                                       choice_words(spec, choice)
                                       for choice in spec.choices)))
            sent[spec.name] = raw if raw is not None else ''
        elif spec.kind == TEXT:
            text = str(raw if raw is not None else '').strip()
            if not text and spec.optional:
                continue
            if not text:
                raise BuildRefusal('%s is empty' % spec.title)
            sent[spec.name] = text
        elif spec.kind == INTEGER and spec.name in TAG_LISTS:
            if spec.optional and (raw is None or str(raw).strip() == ''):
                continue
            sent[spec.name] = _tag_list(spec, raw)
        elif spec.kind == INTEGER:
            number = evaluate(raw if str(raw).strip() != '' else 0, names)
            if number != int(number):
                raise BuildRefusal('%s must be a whole number' % spec.title)
            sent[spec.name] = int(number)
        else:
            if spec.optional and (raw is None or str(raw).strip() == ''):
                continue
            try:
                sent[spec.name] = evaluate(raw, names)
            except BuildRefusal as error:
                raise BuildRefusal('%s: %s' % (spec.title, error)) from None
    for name, value in op.fixed:
        sent[name] = value
    if op.id in LAYER_TABLE_OPS and str(
            values.get('layer_table') or '').strip():
        sent['layer_table'] = str(values['layer_table'])
    if op.id == 'parameter':
        # Evaluated against the table: the table keeps the expression.
        pass
    _check(op, sent)
    return op.kind, sent


#: DP-8363. ``primitive: (sizes, is it stood on an axis, what it needs)``.
_SIZES = {
    'rectangle': (('dx', 'dy'), False,
                  'a rectangle needs a width and a height above zero'),
    'disk': (('rx',), False, 'a disk needs a radius above zero'),
    'box': (('dx', 'dy', 'dz'), False,
            'a box needs a length above zero in X, Y and Z'),
    'wedge': (('dx', 'dy', 'dz'), False,
              'a wedge needs a length above zero in X, Y and Z'),
    'sphere': (('r',), False, 'a sphere needs a radius above zero'),
    'cylinder': (('r',), True, 'a cylinder needs a radius above zero, and '
                               'an axis (dX, dY, dZ) that is not zero'),
    'cone': ((), True, 'a cone needs one radius above zero and none below '
                       'it, and an axis (dX, dY, dZ) that is not zero'),
    'torus': (('r1', 'r2'), False, 'a torus needs two radii above zero'),
}


def size_refusal(op_id: str, sent: dict, *, backwards: bool = True) -> str:
    """Why a primitive of these sizes is no shape, or ``''`` (DP-8363).

    MEASURED: OpenCASCADE makes a box of 2 x 0 x 0 m without a word, and the
    file written of it holds nothing. *backwards*: a length may be drawn
    against its axis, as the kernel allows.
    """
    row = _SIZES.get(op_id)
    if row is None:
        return ''
    sizes, stands, said = row

    def bad(name):
        value = sent.get(name) or 0.0
        return value == 0 or (value < 0 and not (
            backwards and name in ('dx', 'dy', 'dz')))

    radii = [sent.get(name) or 0.0 for name in ('r1', 'r2')]
    if any(bad(name) for name in sizes) \
            or (stands and not any(sent.get(k) for k in ('dx', 'dy', 'dz'))) \
            or (op_id == 'cone' and (min(radii) < 0 or max(radii) <= 0)):
        return said
    if op_id == 'wedge' and (sent.get('ltx') or 0.0) < 0 and not backwards:
        return 'the top length of a wedge must not be below zero'
    if 'angle' in sent and not sent['angle'] > 0:
        return 'the sweep angle must be above zero'
    return ''


def _check(op, sent) -> None:
    refusal = size_refusal(op.id, sent)
    if refusal:
        raise BuildRefusal(refusal)
    if 'layer_table' in sent:
        from foammesh.core.gmsh import layer_preview
        try:
            rows = layer_preview.parse_table(sent.pop('layer_table'))
        except layer_preview.LayerTableRefusal as error:
            raise BuildRefusal('Layer table: %s' % error) from None
        if rows:
            sent['layer_counts'], sent['layer_heights'] = (
                layer_preview.counts_heights(rows))
    for name in ('direction_curve', 'axis_curve'):
        if name in sent:
            if len(sent[name]) != 1:
                raise BuildRefusal('pick exactly one curve for %s'
                                   % name.replace('_', ' '))
            sent[name] = sent[name][0]
    if op.id == 'case_2d' and not (sent.get('thickness', 0) > 0):
        raise BuildRefusal('the thickness must be greater than zero')
    if op.id == 'axisymmetric_wedge':
        if not 0 < sent.get('angle', 0) < 180:
            raise BuildRefusal('the wedge angle must be between 0 and 180 '
                               'degrees')
        if 'axis_curve' not in sent and not any(
                sent.get(k) for k in ('ax', 'ay', 'az')):
            raise BuildRefusal('the wedge axis is the zero vector')
    if op.id == 'extrude_boundary_layer' and not (
            sent.get('thickness', 0) > 0 or sent.get('view_index', -1) >= 0):
        raise BuildRefusal('give a thickness greater than zero, or the '
                           'index of a view that carries it')
    if op.id == 'thrusections':
        sections = [sent.pop(n) for n in ('section1', 'section2', 'section3',
                                          'section4') if n in sent]
        if len(sections) < 2:
            raise BuildRefusal('a loft needs at least two sections')
        sent['sections'] = sections
    if op.id == 'split_curve' and len(sent['curve']) != 1:
        raise BuildRefusal('split one curve at a time')
    if op.id == 'trimmed_surface' and len(sent['surface']) != 1:
        raise BuildRefusal('trim one surface at a time')
    if op.id in ('compound_spline', 'compound_bspline') \
            and sent['intervals'] < 1:
        raise BuildRefusal('sample each curve at least once')
    if op.id == 'parametric_geometry':
        if sent['shape'] == 'ParametricSurface':
            if not all(sent.get(k) for k in ('fx', 'fy', 'fz')):
                raise BuildRefusal('a parametric surface needs x(u, v), '
                                   'y(u, v) and z(u, v)')
            for k in ('x', 'y', 'z', 'r'):
                sent.pop(k, None)
        else:
            if not sent.get('r', 0) > 0:
                raise BuildRefusal('the radius must be greater than zero')
            for k in ('fx', 'fy', 'fz'):
                sent.pop(k, None)
    if op.id == 'fragment' and not sent.get('tools'):
        sent.pop('tools', None)
    if op.id == 'circle' and not (sent.get('r', 0) > 0):
        raise BuildRefusal('the radius must be greater than zero')
    if op.id == 'extrude_translate' and 'direction_curve' not in sent \
            and not any(sent.get(k) for k in ('dx', 'dy', 'dz')):
        raise BuildRefusal('the extrusion vector is zero')
    if op.id == 'extrude_rotate' and 'axis_curve' not in sent \
            and not any(sent.get(k) for k in ('ax', 'ay', 'az')):
        raise BuildRefusal('the rotation axis is the zero vector')
    if op.id == 'rotate' and not any(sent.get(k) for k in ('ax', 'ay',
                                                           'az')):
        raise BuildRefusal('the rotation axis is the zero vector')
    if op.id in ('fuse', 'intersect', 'cut'):
        if not sent['objects'] or not sent['tools']:
            raise BuildRefusal('pick objects and tools')
    if op.id == 'fragment' and not sent['objects']:
        raise BuildRefusal('pick the objects to fragment')
    if op.id == 'farfield' and sent.get('shape') != 'box':
        if not sent.get('radius') and not sent.get('length'):
            # the shared specification derives them from the model
            sent.pop('radius', None)
            sent.pop('length', None)
    if op.id in ('farfield',):
        for key in ('radius', 'length'):
            if sent.get(key) == 0.0:
                sent.pop(key, None)
    if op.id == 'disk' and not sent.get('ry'):
        sent.pop('ry', None)


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Boundary roles of the 2D-case and wedge presets (Plan 48 WG, DP-4215)
# --------------------------------------------------------------------------- #
#
# The presets make physical groups and say which of them are the front and
# back faces of a one-cell-thick mesh. That fact belongs to the project, not
# to the Gmsh session: the export, the batch run and the publisher all need
# it, and none of them can read it off the group's name (a model called
# ``wedge`` is not an axisymmetric case). The rows live in
# ``<case>/foammesh/gmsh/boundary_roles.json`` keyed by the group's tag, so a
# rename in the physical-group table keeps the role.

#: The categories a role may be given, by the category the preset chose.
ROLE_CATEGORIES = {
    'empty': ('empty', 'symmetry', 'wall'),
    'wedge': ('wedge', 'symmetry', 'wall'),
    'wall': ('wall', 'inlet', 'outlet', 'symmetry', 'far_field', 'patch'),
}
#: Categories that describe a mesh, not a surface (see
#: ``layer_targets.MESH_CONSTRAINED_CATEGORIES``).
CONSTRAINED = ('empty', 'wedge')
ROLES_FILE = 'boundary_roles.json'


def roles_path(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'gmsh' / ROLES_FILE


def load_roles(case_path) -> list:
    """The saved role rows; unreadable is none."""
    try:
        document = json.loads(roles_path(case_path).read_text(
            encoding='utf-8'))
    except (OSError, ValueError):
        return []
    rows = document.get('roles') if isinstance(document, dict) else None
    return [dict(r) for r in (rows or ()) if isinstance(r, dict)
            and isinstance(r.get('tag'), int) and r.get('name')]


def save_roles(case_path, rows) -> None:
    target = roles_path(case_path)
    if not rows:
        try:
            target.unlink()
        except OSError:
            pass
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = target.with_suffix('.json.tmp')
    scratch.write_text(json.dumps({'schema_version': 1, 'roles': list(rows)},
                                  indent=2), encoding='utf-8')
    replace_retrying(scratch, target)


def role_categories(rows) -> dict:
    """``{patch name: category}`` for every declared role."""
    return {str(r['name']): str(r.get('category') or r.get('default')
                                or 'wall') for r in rows or ()}


def constrained_roles(rows) -> dict:
    """``{patch name: category}`` for the roles that stand for the front or
    back face of a one-cell-thick mesh (``empty`` or ``wedge``)."""
    return {name: category for name, category in role_categories(rows).items()
            if category in CONSTRAINED}


def _group_rows(groups) -> list:
    """``(dim, tag, name, surfaces)`` for *groups* given as ``(dim, tag,
    name)`` or ``(dim, tag, name, entities)``."""
    out = []
    for group in groups:
        dim, tag, name = int(group[0]), int(group[1]), str(group[2])
        held = (frozenset(int(t) for t in group[3])
                if len(group) > 3 and group[3] is not None else None)
        out.append((dim, tag, name, held))
    return out


def follow_rows(rows, groups) -> tuple:
    """``(rows, changed)`` with each row on the name its group has now.

    *groups* is ``(dim, tag, name[, entities])`` for every group of the
    model. A row follows the group that holds its ``surfaces`` (DP-5725: a
    re-import renumbers the groups, so a tag alone names another group or
    none), else the group of its name, else, for a row without surfaces,
    the group of its tag. A row whose group is gone is dropped."""
    table = _group_rows(groups)
    kept, changed = [], False
    for row in rows:
        dim = int(row.get('dim', 2))
        surfaces = frozenset(int(t) for t in row.get('surfaces') or ())
        found = None
        if surfaces:
            found = next((g for g in table if g[0] == dim and g[3] is not None
                          and g[3] == surfaces), None)
        if found is None:
            found = next((g for g in table if g[0] == dim
                          and g[2] == row['name']), None)
        if found is None and not surfaces:
            found = next((g for g in table if g[0] == dim
                          and g[1] == int(row['tag'])), None)
        if found is None:
            changed = True
            continue
        row = dict(row)
        if found[2] != row['name'] or found[1] != int(row['tag']):
            row['name'], row['tag'] = found[2], found[1]
            changed = True
        kept.append(row)
    return kept, changed


def publish_roles(case_path, session=None) -> dict:
    """What the publisher is told about the declared patches of a project.

    ``{'rows', 'categories', 'declared'}``: *categories* maps every declared
    patch to the category it publishes with, *declared* only the ``empty`` and
    ``wedge`` ones (what ``publish.publish(declared=...)`` takes).  With a
    *session* (anything with ``call``) the rows first follow a rename made in
    the physical-group table, and the file is updated.
    """
    rows = load_roles(case_path)
    if rows and session is not None:
        try:
            reply = session.call('session.physical_groups')
            groups = [(g['dim'], g['tag'], g['name'],
                       g.get('entities'))
                      for g in reply['groups']]
        except Exception:                                  # noqa: BLE001
            groups = None
        if groups is not None:
            rows, changed = follow_rows(rows, groups)
            if changed:
                save_roles(case_path, rows)
    return {'rows': rows, 'categories': role_categories(rows),
            'declared': constrained_roles(rows)}


# -- what a build took off the imported model (DP-5716) -------------------- #
#
# The session follows every build step with the batch run's own stage code
# (``stages.build_follow``): a prepared surface the build took away loses its
# name. The names it replaced are kept in
# ``<case>/foammesh/gmsh/build_replaced.json`` so the pages and the job
# writer can say so without a Gmsh session of their own.
REPLACED_FILE = 'build_replaced.json'


def replaced_path(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'gmsh' / REPLACED_FILE


def _load_build_model(case_path) -> dict:
    try:
        document = json.loads(replaced_path(case_path).read_text(
            encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict):
        return {}
    for row in document.get('surfaces') or ():
        # DP-8377. Saved after an imported surface was renamed, with the name
        # it had before; "face_3" is a number, no name anybody gave.
        if (isinstance(row, dict) and row.get('imported')
                and not row.get('base') and row.get('group') is None
                and row.get('name') != row['imported']
                and not re.fullmatch(r'face_\d+', str(row['imported']))):
            row['was'], row['name'] = [row.get('name')], row['imported']
    return document


def follow_imported_names(case_path, names) -> bool:
    """DP-8377. Imported surfaces were renamed, ``{old name: new name}``: the
    saved surfaces of the built model have the new names at once, for the
    pages, except where a group names the surface. True when it changed."""
    document = _load_build_model(case_path)
    rows = [row for row in document.get('surfaces') or ()
            if isinstance(row, dict)]
    before = json.dumps(document)
    for row in rows:
        old = row.get('imported')
        if old not in names:
            continue
        row['imported'] = names[old]
        base = row.get('base')
        if base and base[0] == old:
            row['base'] = [names[old], base[1]]
        elif not base and row.get('name') == old:
            row['name'] = names[old]
    replaced = [names.get(name, name)
                for name in document.get('replaced') or ()]
    if not rows or json.dumps({**document, 'replaced': replaced}) == before:
        return False
    save_replaced(case_path, replaced, rows, document.get('volumes'))
    return True


def load_replaced(case_path) -> list:
    """The prepared patch names the project's geometry build replaced."""
    names = _load_build_model(case_path).get('replaced')
    return sorted({str(n) for n in names or () if str(n).strip()})


logger = logging.getLogger(__name__)
_build_watchers: list = []


def watch_builds(told):
    """DP-8105. Call *told* with the case folder after every change of a
    built model, on the thread that made it; returns what stops it."""
    _build_watchers.append(told)

    def stop() -> None:
        if told in _build_watchers:
            _build_watchers.remove(told)
    return stop


def load_built_surfaces(case_path) -> list:
    """DP-5717. ``[{'tag', 'name', 'group'}]``: the surfaces of the model
    the geometry build left, named as the run names them
    (``stages.build_follow.built_surface_name``). Empty when the build
    replaced nothing: the prepared patches are then still the model's.

    DP-8105. A model made only with Build solid replaced nothing and has no
    other surfaces: the prepared ones are of the solid that stands for it,
    and layers asked for on those were refused by the run."""
    from .execution import is_only_a_build

    document = _load_build_model(case_path)
    if not document.get('surfaces') or not (
            document.get('replaced') or is_only_a_build(case_path)):
        return []
    rows = []
    for row in document.get('surfaces') or ():
        if not isinstance(row, dict) or not str(row.get('name') or '').strip():
            continue
        try:
            tag = int(row['tag'])
        except (KeyError, TypeError, ValueError):
            continue
        group = row.get('group')
        rows.append({'tag': tag, 'name': str(row['name']).strip(),
                     'group': int(group) if isinstance(group, int) else None})
        if row.get('imported'):
            rows[-1]['imported'] = str(row['imported'])
    return rows


def built_patches(case_path, categories=None) -> list:
    """DP-5717. ``(patch name, category)`` of the built model, one per name,
    in tag order; a name a preset declared publishes with its role's
    category (front/back ``empty``), the rest are walls. Empty when the
    build replaced nothing. *categories* are those of the imported patches.
    """
    return _with_categories(case_path, load_built_surfaces(case_path),
                            categories)


def _with_categories(case_path, rows, categories=None) -> list:
    """``(patch name, category)`` of *rows*, one per name, in tag order.

    DP-8143: a name that says so (``outlet_y``) is no wall, for the page as
    for the run; an imported surface keeps the category it has."""
    from .layer_targets import boundary_category, publishable_category

    stored = {**(categories or {}), **role_categories(load_roles(case_path))}
    out = {}
    for row in sorted(rows, key=lambda r: r['tag']):
        name = str(row['name'])
        if name not in out:
            said = publishable_category(boundary_category(name))
            out[name] = stored.get(name) or (
                said if said != 'unclassified'
                else stored.get(row.get('imported')) or 'wall')
    return list(out.items())


def model_surfaces(case_path, categories=None) -> tuple:
    """DP-8143. The surfaces of a model that was built on, imported ones
    included: ``({imported name: the name its surface has now}, {patch name:
    category}, the names of the surfaces that were built)``; *categories* are
    those of the imported patches."""
    from .execution import geometry_build_steps

    rows = [row for row in _load_build_model(case_path).get('surfaces') or ()
            if isinstance(row, dict) and str(row.get('name') or '').strip()]
    if not rows or not geometry_build_steps(case_path):
        return {}, {}, []
    return ({str(row['imported']): str(row['name']) for row in rows
             if row.get('imported')},
            dict(_with_categories(case_path, rows, categories)),
            list(dict.fromkeys(str(row['name']) for row in rows
                               if not row.get('imported'))))


def built_model(case_path, categories=None) -> dict:
    """DP-5717. What the window lists in place of the prepared patches once
    the project's geometry build replaced them, or where the build is the
    whole model (DP-8105: ``replaced`` is empty then), or ``{}``.

    ``{'replaced': [...], 'patches': [{'name', 'category', 'surfaces'}]}``:
    one row per patch name of the built model, as the run names it, with
    the category it publishes with and how many surfaces it covers. Only
    while the op log still holds build steps: a project whose build was
    taken back is on its prepared patches again.
    """
    try:
        if not replaced_path(case_path).is_file():
            return {}
    except (OSError, TypeError, ValueError):
        return {}
    from .execution import geometry_build_steps

    try:
        if not geometry_build_steps(case_path):
            return {}
    except Exception:                                    # noqa: BLE001
        return {}
    surfaces = load_built_surfaces(case_path)
    if not surfaces:
        return {}
    counts: dict[str, int] = {}
    for row in surfaces:
        counts[row['name']] = counts.get(row['name'], 0) + 1
    return {'replaced': load_replaced(case_path),
            'patches': [{'name': name, 'category': category,
                         'surfaces': counts.get(name, 1)}
                        for name, category
                        in built_patches(case_path, categories)]}


def save_replaced(case_path, names, surfaces=None, volumes=None) -> None:
    """Keep what the build replaced and, with it, the surfaces and the
    volumes it left."""
    target = replaced_path(case_path)
    names = sorted({str(n) for n in names or () if str(n).strip()})
    if not names and not surfaces:
        try:
            target.unlink()
        except OSError:
            pass
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = target.with_suffix('.json.tmp')
    # 3 (DP-7986): each surface carries its box and area, so its name goes
    # to that surface and not to another one with the same number.
    document = {'schema_version': 3, 'replaced': names}
    if surfaces:
        document['surfaces'] = [dict(row) for row in surfaces]
    if volumes:
        document['volumes'] = [dict(row) for row in volumes]
    scratch.write_text(json.dumps(document, indent=2), encoding='utf-8')
    replace_retrying(scratch, target)


def follow_built_names(case_path, groups) -> bool:
    """A rename in the physical-group table renames the built surface the
    group holds. *groups* is ``(dim, tag, name[, entities])``; a surface
    follows the group that holds it (DP-5725), or, when *groups* carry no
    entities, the group of its recorded tag. True when it changed.

    DP-8064. A group a person made comes over the ones of the build
    (:func:`_name_by_own_groups`)."""
    document = _load_build_model(case_path)
    rows = document.get('surfaces') or []
    before = json.dumps(rows)
    own = own_groups(case_path)
    for row in rows:
        if isinstance(row, dict) and row.get('base'):
            row['name'], row['group'] = row.pop('base')
    table = [g for g in _group_rows(groups)
             if g[0] == 2 and (2, g[1]) not in own]
    holders = {}
    for _dim, tag, name, held in table:
        for surface in held or ():
            holders.setdefault(surface, (tag, name))
    by_tag = {tag: name for _d, tag, name, held in table if held is None}
    for row in rows:
        if not isinstance(row, dict):
            continue
        found = holders.get(int(row.get('tag', -1)))
        if found is not None:
            group, name = found
        else:
            group = row.get('group')
            name = by_tag.get(group) if isinstance(group, int) else None
            if name is None:
                continue
        row['name'], row['group'] = name, group
    _name_by_own_groups(rows, own)
    changed = json.dumps(rows) != before
    if changed:
        save_replaced(case_path, document.get('replaced'), rows,
                      document.get('volumes'))
    return changed


def own_groups(case_path) -> dict:
    """DP-8064. ``{(dim, tag): (name, picked)}``: the physical groups a
    person made or changed, as ``session_entities.OwnGroups`` keeps them."""
    from .session_entities import OwnGroups

    return OwnGroups(case_path).held


def _same_box(one, other) -> bool:
    near = 1e-9 + 2e-6 * max(map(abs, (*one, *other)))
    return all(abs(a - b) <= near for a, b in zip(one, other))


def _picked_row(rows, tag, box):
    """The row of *rows* a person picked as surface *tag* with *box*, or
    ``None``. The window's model and the run's number one surface
    differently beside an import (DP-8084), so the box comes first."""
    fit = [row for row in rows
           if row.get('box') and _same_box(row['box'], box)]
    row = next((row for row in fit if row.get('tag') == tag), None)
    if row is None and len(fit) == 1:
        row = fit[0]
    if row is None:
        row = next((row for row in rows if row.get('tag') == tag
                    and not row.get('box')), None)
    return row


def _name_by_own_groups(rows, own, before=()) -> None:
    """DP-8064. Give the built surfaces of *rows* the names of the groups a
    person made on them. A surface is in one patch: the group made last has
    it. ``base`` keeps the name and the group it had, for when that group is
    taken away again; rows read anew from a model that holds the group have
    it from *before*, the rows in their place."""
    based = {row['tag']: row['base'] for row in before
             if isinstance(row, dict) and row.get('base')}
    rows = [row for row in rows if isinstance(row, dict)]
    for (dim, group), (name, picked) in own.items():
        if dim != 2:
            continue
        for tag, box, *_rest in picked:
            row = _picked_row(rows, tag, box)
            if row is None:
                continue
            if 'base' not in row:
                row['base'] = (
                    based.get(row['tag']) or [f"face_{row['tag']}", None]
                    if row.get('name') == name
                    else [row.get('name'), row.get('group')])
                if row['base'][1] is None and row.get('imported'):
                    row['base'][0] = row['imported']            # DP-8377
            row['name'], row['group'] = name, group


def save_read_surfaces(case_path, names, surfaces, volumes=None) -> None:
    """:func:`save_replaced` for surfaces just read from the model, with
    the groups a person made on them (DP-8064)."""
    surfaces = [dict(row) for row in surfaces or ()]
    _name_by_own_groups(surfaces, own_groups(case_path),
                        _load_build_model(case_path).get('surfaces') or ())
    save_replaced(case_path, names, surfaces, volumes)


def built_volumes(case_path) -> list:
    """DP-8105. ``[{'tag', 'name', 'box', 'size'}]`` for every volume of a
    model made only with Build solid, named as its region in a run."""
    own = {row['tag']: row['name'] for row in own_volume_rows(case_path)}
    return [{**row, 'name': own.get(row.get('tag'), row.get('name'))}
            for row in _load_build_model(case_path).get('volumes') or ()
            if isinstance(row, dict)]


def own_volume_rows(case_path) -> list:
    """DP-8064. ``[{'tag', 'name', 'box'}]`` for every volume a person put
    in a group, for the regions of the run of a built model."""
    return [{'tag': int(tag), 'name': name, 'box': list(box)}
            for (dim, _group), (name, picked) in own_groups(case_path).items()
            if dim == 3 for tag, box, *_rest in picked]


def own_groups_note(case_path) -> str:
    """DP-8064. Which groups a person made are not in the mesh of a run, and
    why; ``''`` when all of them are."""
    from .execution import geometry_build_steps

    own = own_groups(case_path)
    if not own:
        return ''
    built = bool(geometry_build_steps(case_path))
    surfaces = built_surface_rows(case_path)
    region = {row['tag']: row['name'] for row in own_volume_rows(case_path)}
    out = {}
    one = 'a %s is in one %s, that of the group made last'
    seen: dict = {}
    last = {(tag, tuple(box)): name
            for (dim, _group), (name, picked) in own.items() if dim == 2
            for tag, box, *_rest in picked}
    for (dim, _group), (name, picked) in own.items():
        if dim < 2:
            reason = ('a mesh has patches of surfaces and regions of volumes; '
                      'the edges of a 2D mesh are named in Edge names')
        elif not built:
            reason = ('the surfaces of an imported geometry are named in the '
                      'surface table on Geometry' if dim == 2 else
                      'the volumes of an imported geometry are named in the '
                      'volume list on Geometry')
        else:
            for tag, box, *_rest in picked:
                if dim == 2:
                    # no row: not read from a model yet; the picks tell
                    row = _picked_row(surfaces, tag, box) or {
                        'name': last[tag, tuple(box)]}
                    seen.setdefault(row.get('tag'), tag)
                    now = row['name']
                else:
                    now = region.get(tag, name)
                if now != name:
                    out.setdefault(
                        one % (('surface', 'patch') if dim == 2
                               else ('volume', 'region')), []).append(
                        '%r (%s %d is in %r)' % (
                            name, 'surface' if dim == 2 else 'volume', tag,
                            now))
            continue
        out.setdefault(reason, []).append(repr(name))
    # DP-8084. A group of the build itself is dropped the same way, and the
    # type a preset gave its patch goes with it.
    types = role_categories(load_roles(case_path)) if built else {}
    lost = []
    for row in _load_build_model(case_path).get('surfaces') or ():
        base = row.get('base') if isinstance(row, dict) else None
        if (not built or not base or row.get('name') == base[0]
                or (2, base[1]) in own):
            continue
        if not isinstance(base[1], int) and (
                # DP-8377. Nor is a name given in the surface table silently
                # left out; the numbers of an import are no such names.
                base[0] != row.get('imported')
                or re.fullmatch(r'(?i)face_?\d+', str(base[0]))):
            continue
        out.setdefault(one % ('surface', 'patch'), []).append(
            '%r (surface %d is in %r)' % (
                base[0], seen.get(row['tag'], row['tag']), row['name']))
        kind = types.get(base[0], 'wall')
        if kind != types.get(row['name'], 'wall'):
            lost.append('The type of %r is %s, not %s as that of %r.' % (
                row['name'], types.get(row['name'], 'wall'), kind, base[0]))
    return ' '.join(['Not in the mesh of a run: %s, because %s.' % (
        names_text(names), reason) for reason, names in out.items()]
        + list(dict.fromkeys(lost)))


def built_surface_rows(case_path) -> list:
    """DP-7986. The saved surfaces of the built model for the run's job:
    tag, name and group, and the box and area a file of 1.1.19 or newer has.
    The run gives a name only to the surface its row fits."""
    names = built_surface_names(case_path)
    own = own_groups(case_path)
    rows = []
    for row in _load_build_model(case_path).get('surfaces') or ():
        if not isinstance(row, dict) or str(row.get('tag')) not in names:
            continue
        kept = {'tag': int(row['tag']), 'name': names[str(row['tag'])],
                'group': row.get('group')}
        if row.get('base'):
            kept['own'] = True          # named by a group a person made
            kept['was'] = [str(row['base'][0])]
        elif row.get('was'):            # unless another surface has it now
            kept['was'] = [name for name in map(str, row['was'])
                           if name not in names.values()]
        if row.get('imported'):
            kept['imported'] = str(row['imported'])
        box = row.get('box')
        if (isinstance(box, list) and len(box) == 6
                and all(isinstance(v, (int, float)) for v in box)):
            size = row.get('size')
            kept.update(box=box, size=size if isinstance(
                size, (int, float)) else None)
        rows.append(kept)
    # DP-8084: every name such a surface had, for a selection made by name
    for (dim, _group), (name, picked) in own.items():
        for tag, box, *_rest in picked if dim == 2 else ():
            row = _picked_row(rows, tag, box)
            if row and row.get('own') and name != row['name'] \
                    and name not in row['was']:
                row['was'].append(name)
    return rows


def followed_selection(case_path, wanted, present) -> list:
    """DP-8391. The walls picked by name as a run reads them now: a wall
    whose surface a person put in another group goes by that group's name.
    The rule of the run's ``replaced_layer_patches``; *present* are the
    names the model has (or a function that gives them, asked if needed)."""
    names = list(dict.fromkeys(wanted or ()))
    if not names:
        return names
    for row in built_surface_rows(case_path):
        name, was = str(row['name']), set(row.get('was') or ()) & set(names)
        if not was:
            continue
        present = set(present() if callable(present) else present)
        if name not in present:
            continue
        gone = was - present
        out = []
        for one in names:
            if one in gone:
                one = name
            if one not in out:
                out.append(one)
        names = out if name in out else out + [name]
    return names


def built_surface_names(case_path) -> dict:
    """DP-5725. ``{surface tag (str): name}`` of the built model as the
    window last named it (a group-table rename included), for the run's
    job; empty without a build."""
    out = {}
    for row in _load_build_model(case_path).get('surfaces') or ():
        if not isinstance(row, dict) or not str(row.get('name') or '').strip():
            continue
        try:
            out[str(int(row['tag']))] = str(row['name']).strip()
        except (KeyError, TypeError, ValueError):
            continue
    return out


def replaced_layer_note(patches, replaced) -> str:
    """What a person is told when ticked layer walls were replaced."""
    from foammesh.core.quantities import names_text

    gone = set(replaced or ())
    lost = [name for name in patches or () if name in gone]
    if not lost:
        return ''
    return ('The geometry build replaced %s, so no boundary layer grows '
            'there: the run drops %s.' % (
                names_text(lost), 'it' if len(lost) == 1 else 'them'))


@dataclass
class BuildStep:
    op_id: str
    title: str
    created: tuple
    entities: dict = field(default_factory=dict)
    loop: int | None = None          # the loop a curve/surface loop made
    kernel: str = DEFAULT_KERNEL
    parameter: str = ''              # the name a Parameter step set
    roles: dict = field(default_factory=dict)   # front / back / sides (WG)
    #: The form as it was typed (picked entities as ``(dim, tag)``), so a
    #: kernel change can build the step again (Plan 48 GB).
    values: dict = field(default_factory=dict)
    #: The number a Parametric geometry step made (DP-5558); a point on a
    #: geometry names it.
    geometry: int | None = None
    #: What was sent to Gmsh, as the op log holds it.
    sent: dict = field(default_factory=dict)
    #: The curves or surfaces of a loop as the step took them, in order and
    #: direction (DP-8454).
    taken: list = field(default_factory=list)


# -- the steps of a project that is opened again (DP-8058) ----------------- #
#
# The op log is the build: a run and a new Gmsh process play its steps. What
# a person typed and what each step made are not in it, so they are kept
# beside it, in ``<case>/foammesh/gmsh/build_steps.json``.
STEPS_FILE = 'build_steps.json'


def _as_logged(sent) -> str:
    return json.dumps({k: v for k, v in dict(sent or {}).items()
                       if k != 'operands'}, sort_keys=True, default=str)


def save_steps(case_path, steps) -> None:
    target = Path(case_path) / 'foammesh' / 'gmsh' / STEPS_FILE
    if not steps:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = target.with_suffix('.json.tmp')
    scratch.write_text(json.dumps(
        {'schema_version': 1, 'steps': [asdict(step) for step in steps]},
        indent=1, default=str), encoding='utf-8')
    replace_retrying(scratch, target)


def load_steps(case_path) -> list:
    """The steps of the op log, each as it was typed when it is the one that
    was kept; else as Gmsh was sent it."""
    from .execution import geometry_build_steps

    logged = geometry_build_steps(case_path)
    if not logged:
        return []
    try:
        kept = json.loads((Path(case_path) / 'foammesh' / 'gmsh' / STEPS_FILE)
                          .read_text(encoding='utf-8'))['steps']
    except (OSError, ValueError, KeyError, TypeError):
        kept = []
    steps = []
    for index, entry in enumerate(logged):
        try:
            step = BuildStep(**kept[index])
            if (operation(step.op_id).kind != entry['kind']
                    or _as_logged(step.sent) != _as_logged(entry['params'])):
                raise ValueError('another step')
            step.created = tuple(tuple(c) for c in step.created)
        except (IndexError, TypeError, ValueError):
            step = _step_of_log(entry)
        if step is not None:
            steps.append(step)
    return steps


def _step_of_log(entry):
    sent = {k: v for k, v in entry['params'].items() if k != 'operands'}
    kernel = sent.get('kernel', DEFAULT_KERNEL)
    op = next((op for op in OPERATIONS if op.kind == entry['kind'] and all(
        sent.get(name) == value for name, value in op.fixed)), None)
    if op is None:
        return None
    values = {k: v for k, v in sent.items() if k != 'kernel'}
    values.update({'section%d' % n: row for n, row in enumerate(
        values.pop('sections', ()), 1)})
    counts = values.pop('layer_counts', None)
    if counts:
        values['layer_table'] = ', '.join('%d@%r' % row for row in zip(
            counts, values.pop('layer_heights')))
    for spec in op.fields:                    # what was picked, as picked
        if spec.kind == ENTITIES and spec.name in values:
            picked = values[spec.name]
            values[spec.name] = [
                (spec.dim, item) if isinstance(item, int) else tuple(item)
                for item in (picked if isinstance(picked, (list, tuple))
                             else [picked])]
    return BuildStep(op.id, op.title, (), kernel=kernel, values=values,
                     parameter=values.get('name', '')
                     if op.id == 'parameter' else '', sent=sent)


def refuse_while_meshed(case_path, changed: str, *,
                        task_id: str = 'gmsh.describe_geometry') -> None:
    """DP-7902. Refuse a change to what the next run plays while the mesh in
    the case was made from it.

    The build steps, the names of the built surfaces, the patch roles and a
    size field's grid file are files of the live model, not settings, so no
    settings edit brings them to the lock of the step. Only a published
    result refuses: with Proceed alone nothing is meshed yet.
    """
    if case_path is None:
        return
    workflow = Path(case_path) / 'foammesh' / 'workflow'
    if not any(workflow.glob('*-publications.json')):
        return
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.facade.facade import _raise_locked
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore

    descriptor = ENGINE_REGISTRY.get('gmsh').workflow_descriptor()
    if task_id in EngineTaskStateStore(
            case_path, descriptor).published_locked_tasks():
        _raise_locked('gmsh', descriptor, {task_id: [changed]}, {task_id},
                      case_path)


def is_meshed(case_path) -> bool:
    """Whether a published mesh was made from the model of the case."""
    try:
        refuse_while_meshed(case_path, 'geometry')
    except Exception as error:                           # noqa: BLE001
        if getattr(error, 'code', '') != 'task_locked':
            raise
        return True
    return False


#: DP-8292. What "Remove last command" calls a script it takes back.
SCRIPT_TITLES = {'session.script': 'the Python script',
                 'session.geo_lines': 'the .geo lines'}


class GeometryBuilder:
    """Runs build operations on a session and remembers what was built."""

    #: The project the steps belong to (its controller sets it).
    case_path = None
    #: DP-8682. The steps are being built again on another kernel: who shows
    #: the model is told once, when the last one is there.
    _remaking = False

    def __init__(self, session_provider, parameters: Parameters | None = None):
        self._session_provider = session_provider
        self.parameters = parameters or Parameters()
        self.steps: list = []
        #: Whether the model's steps were read from the project (DP-8058).
        self.stored = False
        self._kernel = DEFAULT_KERNEL
        #: Scripts set aside when the kernel was changed: (kernel, steps).
        self.archive: list = []
        #: What the last kernel change built again and refused (Plan 48 GB,
        #: DP-5550): ``{'from', 'kernel', 'reimported', 'refused', ...}``.
        self.last_reimport: dict | None = None
        #: The declared boundary roles (see :func:`load_roles`); loaded from
        #: the project on first use.
        self._roles: list | None = None
        #: Called when a kernel change has emptied the model (DP-5730), so
        #: the owner can bring the prepared geometry in again before the
        #: steps are built again, in the batch run's order.
        self.on_restart = None
        #: DP-8178: called when only the shapes of the model were made again.
        self.on_remade = None
        #: Asked for after a step that cuts bodies back (DP-8324).
        self.on_shaped = None
        #: DP-8552. ``as_a_run(name)``: what is done in it can be cancelled.
        self.as_a_run = lambda _name: contextlib.nullcontext()

    @property
    def kernel(self) -> str:
        return self._kernel

    def take_stored_steps(self) -> None:
        """DP-8058. The build of a project that was opened again."""
        self.steps = load_steps(self.case_path)
        self.stored = any(s.op_id != 'parameter' for s in self.steps)
        for step in self.steps:
            if step.op_id != 'parameter':
                self._kernel = step.kernel
            if step.parameter:
                try:
                    self.parameters.set(step.parameter,
                                        step.values.get('value'))
                except BuildRefusal:
                    pass

    def learn(self, index: int, result) -> None:
        """Step *index* was built again: what it made, where that was not
        kept with the project."""
        step = self.steps[index] if index < len(self.steps) else None
        if step is None or not result or step.created or step.entities:
            return
        step.created = tuple(tuple(c) for c in result.get('created') or ())
        step.entities = dict(result.get('entities') or {})
        step.loop, step.geometry = result.get('loop'), result.get('geometry')
        step.taken = list(result.get('taken') or ())
        self.keep_steps()

    def keep_steps(self) -> None:
        """Save the steps with the project; call it when they changed."""
        if self.case_path is not None:
            save_steps(self.case_path, self.steps)

    def drop_steps(self, start: int) -> None:
        """Forget the steps from *start* on: the model has them no more."""
        for step in self.steps[start:]:
            if step.parameter:
                self.parameters.remove(step.parameter)
        del self.steps[start:]
        self.keep_steps()

    def refuse_if_meshed(self, what: str, *, built_only: bool = False
                         ) -> None:
        """DP-7902. :func:`refuse_while_meshed` for a step of this project;
        *built_only*: a project with no build steps has nothing to change."""
        case = self.case_path or self._roles_case()
        if case is None:
            return
        if built_only and not self.steps:
            from .execution import geometry_build_steps
            if not geometry_build_steps(case):
                return
        refuse_while_meshed(case, 'geometry (%s)' % what)

    def reimport_preview(self, kernel: str) -> dict:
        """What a change to *kernel* would do with the built steps.

        ``{'kept': [...], 'refused': [...]}``: every built step is in one of
        the two lists, with its number, operation and (for a refused one) the
        reason the other kernel gives.  Nothing is changed."""
        if kernel not in KERNELS:
            raise BuildRefusal('the geometry kernel must be one of %s'
                               % ', '.join(KERNELS))
        kept, refused = [], []
        for number, step in enumerate(self.steps, 1):
            row = {'step': number, 'operation_id': step.op_id,
                   'title': step.title}
            reason = unavailable(step.op_id, kernel)
            if reason:
                refused.append(dict(row, reason=reason))
            else:
                kept.append(row)
        return {'kernel': kernel, 'kept': kept, 'refused': refused}

    def set_kernel(self, kernel: str, confirm: bool = False,
                   reimport: bool = True) -> dict:
        """Choose the geometry kernel of the project.

        Gmsh cannot mix the two kernels in one model.  With nothing built the
        change is free; with geometry built it is refused until *confirm*.
        Then the model is emptied, the built steps are kept in
        :attr:`archive` (their script stays exportable) and, with *reimport*,
        every step the new kernel has is built again in order, the entities
        it refers to carried over from the first run.  A step the new kernel
        lacks, or one that needs an entity a refused step made, is refused
        by name in ``refused``; nothing is dropped silently.
        """
        if kernel not in KERNELS:
            raise BuildRefusal('the geometry kernel must be one of %s'
                               % ', '.join(KERNELS))
        if kernel == self._kernel:
            return {'kernel': kernel, 'cleared': False}
        self.refuse_if_meshed('geometry kernel', built_only=True)
        built = [s for s in self.steps if s.op_id != 'parameter']
        if built and not confirm:
            preview = self.reimport_preview(kernel)
            raise BuildRefusal(
                'changing the geometry kernel to %s empties the model (%d '
                'steps built with %s cannot be mixed with it); %d of the '
                'steps are built again, %d have no equivalent and are '
                'refused by name; confirm to continue'
                % (KERNEL_TITLES[kernel], len(built),
                   KERNEL_TITLES[self._kernel], len(preview['kept']),
                   len(preview['refused'])))
        if not built:
            self._kernel = kernel
            return {'kernel': kernel, 'cleared': False}
        session = self._session_provider()
        old = list(self.steps)
        before = dict(old[-1].entities) if old else None
        try:
            emptied = session.call('session.restart_model')
        except Exception as error:                       # noqa: BLE001
            raise BuildRefusal(_clean(error)) from error
        if self.on_restart is not None:
            self.on_restart()
        self.archive.append((self._kernel, tuple(old)))
        origin = self._kernel
        self.steps = []
        self.keep_steps()
        self._set_roles([])
        # DP-7986: the surfaces it named went with the model
        self._set_replaced(None)
        self._kernel = kernel
        result = {'kernel': kernel, 'cleared': True}
        if reimport:
            self._remaking = True
            try:
                result.update(self._reimport(old))
            finally:
                self._remaking = False
        else:
            result.update({'reimported': [], 'refused': []})
        result['from'] = origin
        self._model_changed()
        result['entities_before'] = before
        result['entities'] = (
            dict(self.steps[-1].entities) if self.steps else
            dict((emptied or {}).get('entities') or {}))
        self.last_reimport = dict(result)
        return result

    # -- the kernel change builds the steps again (Plan 48 GB) ------------ #

    _SURFACE_LOOPS = ('surface_loop', 'volume_from_surfaces')

    def _reimport(self, old) -> dict:
        maps = {'entity': {}, 'curve_loop': {}, 'surface_loop': {}}
        reimported, refused = [], []
        for number, step in enumerate(old, 1):
            row = {'step': number, 'operation_id': step.op_id,
                   'title': step.title}
            reason = unavailable(step.op_id, self._kernel)
            if reason:
                refused.append(dict(row, reason=reason))
                continue
            try:
                values = self._carried_values(step, maps)
                new = self.run(step.op_id, values)
            except BuildRefusal as error:
                refused.append(dict(row, reason=str(error)))
                continue
            note = self._carry(step, new, maps)
            row['created'] = [list(c) for c in new.created]
            if note:
                row['note'] = note
            reimported.append(row)
        return {'reimported': reimported, 'refused': refused}

    def _carried_values(self, step, maps) -> dict:
        """The form of *step* with every entity it names on the new
        kernel's tags; a reference that cannot be carried over refuses."""
        out = copy.deepcopy(dict(step.values))
        for spec in operation(step.op_id).fields:
            if spec.name not in out:
                continue
            raw = out[spec.name]
            if spec.kind == ENTITIES:
                items = []
                for entity in raw or ():
                    dim, tag = int(entity[0]), abs(int(entity[1]))
                    new = maps['entity'].get((dim, tag))
                    if (new is None and step.op_id == 'delete'
                            and (dim, tag) not in maps.setdefault(
                                'made', set())):
                        # the imported solid: no step made it, so it is
                        # the same entity after the kernel change (DP-6149)
                        new = tag
                    if new is None:
                        raise BuildRefusal(
                            '%s uses %s %d, which no step built again on '
                            'the %s kernel has made'
                            % (spec.title, _dim_word(dim), tag,
                               KERNEL_TITLES[self._kernel]))
                    items.append((dim, -new if int(entity[1]) < 0 else new))
                out[spec.name] = items
            elif spec.kind == INTEGER and spec.name in TAG_LISTS:
                if raw is None or str(raw).strip() == '':
                    continue
                space = ('surface_loop' if spec.name == 'shells'
                         else 'curve_loop')
                tags = []
                for tag in _tag_list(spec, raw):
                    new = maps[space].get(tag)
                    if new is None:
                        raise BuildRefusal(
                            '%s uses loop %d, which no step built again on '
                            'the %s kernel has made'
                            % (spec.title, tag, KERNEL_TITLES[self._kernel]))
                    tags.append(new)
                out[spec.name] = ','.join(str(t) for t in tags)
        return out

    def _carry(self, old, new, maps) -> str:
        """Remember which new entity stands for each one *old* made."""
        notes = []
        for dim in range(4):
            before = [t for d, t in old.created if d == dim]
            after = [t for d, t in new.created if d == dim]
            for was, now in zip(before, after):
                maps['entity'][(dim, int(was))] = int(now)
                maps.setdefault('made', set()).add((dim, int(was)))
            if len(before) != len(after):
                notes.append('%s made %d %s, %s now makes %d; the ones '
                             'beyond %d are not carried over'
                             % (KERNEL_TITLES[old.kernel], len(before),
                                _dim_word(dim, True),
                                KERNEL_TITLES[new.kernel], len(after),
                                min(len(before), len(after))))
        if old.loop is not None and new.loop is not None:
            space = ('surface_loop' if old.op_id in self._SURFACE_LOOPS
                     else 'curve_loop')
            maps[space][int(old.loop)] = int(new.loop)
        return '; '.join(notes)

    def _scripts_run(self) -> int:
        """DP-8292. How many scripts made something on the model there is:
        they are commands to take back beside the steps."""
        case = self.case_path or self._roles_case()
        if case is None:
            return 0
        from .session import read_op_log

        count = 0
        for entry in read_op_log(case):
            if entry.get('op') in ('clear', 'session.clear_model'):
                count = 0
            count += entry.get('op') in SCRIPT_TITLES
        return count

    def remove_last(self, count: int = 1) -> dict:
        """"Remove last command": take back the last *count* commands, build
        steps and scripts, in the order they were run.

        The session empties the model and runs the rest of its log again; the
        result says what it removed and the entity counts after.
        """
        scripts = self._scripts_run()
        self.refuse_if_meshed('remove last command', built_only=not scripts)
        there = len(self.steps) + scripts
        if not there:
            raise BuildRefusal('there is no command to remove')
        if count > there:
            raise BuildRefusal('only %d commands have been built' % there)
        session = self._session_provider()
        try:
            with self.as_a_run('Remove last command'):
                result = session.call('session.script_trim', count=int(count))
        except Exception as error:                       # noqa: BLE001
            raise BuildRefusal(_clean(error)) from error
        # DP-8292. The session says what went: a script is no step of the
        # list, and the last step stayed on the model when one was run last.
        gone = result.get('removed') or [{'op': 'session.build'}] * count
        steps = sum(row.get('op') == 'session.build' for row in gone)
        first = len(self.steps) - steps
        titles = iter([step.title for step in self.steps[first:]])
        removed = [SCRIPT_TITLES.get(row.get('op')) or next(titles, '')
                   for row in gone]
        self.drop_steps(first)
        if result.get('remade') and self.on_remade is not None:
            self.on_remade()
        elif self.on_shaped is not None:
            self.on_shaped()
        self.prune_roles()
        # DP-5716. The session rebuilt the model from the rest of its log and
        # followed those builds again; the trim reply says what they replaced.
        followed = {}
        if self.steps and isinstance(result, dict):
            followed = result.get('followed') or {}
        self._set_replaced(followed.get('replaced'),
                           followed.get('surfaces'), followed.get('volumes'))
        self._model_changed()
        return {'removed': removed, 'steps_removed': steps,
                'entities': dict(result.get('entities') or {}),
                'session': result}

    SWEEPS = ('extrude', 'twist', 'case_2d', 'axisymmetric_wedge',
              'extrude_boundary_layer')

    def preview(self, op_id: str, values: dict) -> dict:
        """Where the layers of a sweep will fall, before it is built (Plan 48
        GM6): the session answers from the picked entities and the numbers on
        the form without changing the model.  ``segments`` are the lines the
        viewport draws."""
        from foammesh.core.gmsh import layer_preview
        kind, kwargs = plan(op_id, values, self.parameters)
        if kind not in self.SWEEPS:
            raise BuildRefusal('%s is not a sweep, so it has no layer '
                               'preview' % operation(op_id).title)
        reason = unavailable(op_id, self._kernel)
        if reason:
            raise BuildRefusal(reason)
        if self._kernel != DEFAULT_KERNEL:
            kwargs['kernel'] = self._kernel
        try:
            result = self._session_provider().call(
                'session.sweep_preview', kind, **kwargs)
        except Exception as error:                       # noqa: BLE001
            raise BuildRefusal(_clean(error)) from error
        result = dict(result)
        result['segments'] = layer_preview.preview_segments(result)
        return result

    def run(self, op_id: str, values: dict) -> BuildStep:
        kind, kwargs = plan(op_id, values, self.parameters)
        op = operation(op_id)
        self.refuse_if_meshed(op.title)
        reason = unavailable(op_id, self._kernel)
        if reason:
            raise BuildRefusal(reason)
        if self._kernel != DEFAULT_KERNEL:
            kwargs['kernel'] = self._kernel
        session = self._session_provider()
        if op_id == 'parameter':
            value = self.parameters.set(kwargs['name'], values.get('value'))
            kwargs['value'] = value
        try:
            result = session.call('session.build', kind, **kwargs)
        except Exception as error:                       # noqa: BLE001
            raise BuildRefusal(_clean(error)) from error
        step = BuildStep(op_id, op.title,
                         tuple(tuple(c) for c in result.get('created', ())),
                         dict(result.get('entities') or {}),
                         result.get('loop'), self._kernel,
                         kwargs['name'] if op_id == 'parameter' else '',
                         values=copy.deepcopy(dict(values)),
                         geometry=result.get('geometry'),
                         sent=dict(kwargs),
                         taken=list(result.get('taken') or ()))
        self.steps.append(step)
        self.keep_steps()
        if kind in ('fillet', 'chamfer', 'defeature', 'boolean') \
                and self.on_shaped is not None:
            self.on_shaped()
        if 'followed' in result:
            followed = result.get('followed') or {}
            self._set_replaced(followed.get('replaced'),
                               followed.get('surfaces'),
                               followed.get('volumes'))
        declared = (result.get('roles') or {}).get('declared')
        if declared:
            step.roles = dict(result['roles'])
            self._add_roles(op_id, len(self.steps), declared)
        self._model_changed()
        return step

    def _model_changed(self) -> None:
        """DP-8105. Tell who shows the case that its built model is another.

        With the last command removed the solid that stands for the model
        goes at once: Preparation is no longer done for it."""
        case = self._roles_case()
        if case is None or self._remaking:
            return
        from .execution import has_built_model, stand_for_build

        try:
            if not has_built_model(case):
                stand_for_build(case)
        except (OSError, ValueError):
            logger.warning('the solid that stands for the built model was '
                           'not removed', exc_info=True)
        for told in list(_build_watchers):
            try:
                told(str(case))
            except Exception:                            # noqa: BLE001
                logger.warning('a listener of the geometry build failed',
                               exc_info=True)

    # -- what the build replaced (DP-5716) ---------------------------------- #

    def take_followed(self, followed) -> None:
        """DP-7986. Keep the surfaces of a model that was made again (a
        re-import, a checkpoint) in place of the ones of the model before;
        *followed* is empty when that model has no build."""
        followed = followed or {}
        self._set_replaced(followed.get('replaced'), followed.get('surfaces'),
                           followed.get('volumes'))
        self._model_changed()

    def _set_replaced(self, names, surfaces=None, volumes=None) -> None:
        self._replaced = sorted({str(n) for n in names or ()})
        case = self._roles_case()
        if case is not None:
            save_read_surfaces(case, self._replaced, surfaces, volumes)

    def replaced_names(self) -> list:
        """The prepared patch names the build has taken off the model."""
        held = getattr(self, '_replaced', None)
        if held is None:
            case = self._roles_case()
            held = load_replaced(case) if case is not None else []
            self._replaced = held
        return list(held)

    # -- declared boundary roles (Plan 48 WG, DP-4215) ------------------- #

    def _roles_case(self):
        # DP-8064: the first is set when the build page or its operations ask
        # for the builder; the group table alone has the second
        return getattr(self, '_kernel_case', None) or self.case_path

    def _set_roles(self, rows) -> None:
        self._roles = [dict(r) for r in rows]
        case = self._roles_case()
        if case is not None:
            save_roles(case, self._roles)

    def roles(self) -> list:
        """The declared role rows, in the order the presets made them."""
        if self._roles is None:
            case = self._roles_case()
            self._roles = load_roles(case) if case is not None else []
        return [dict(r) for r in self._roles]

    def _add_roles(self, op_id: str, step: int, declared) -> None:
        rows = [r for r in self.roles()
                if not any(r['tag'] == d['tag'] for d in declared)]
        for item in declared:
            row = {'step': step, 'source': op_id, 'dim': 2,
                   'tag': int(item['tag']), 'name': str(item['name']),
                   'role': str(item['role']),
                   'default': str(item['category']),
                   'category': str(item['category'])}
            if item.get('surfaces'):              # DP-5725
                row['surfaces'] = sorted(int(t) for t in item['surfaces'])
            rows.append(row)
        self._set_roles(rows)

    def prune_roles(self) -> None:
        """Forget the roles of steps that are no longer built."""
        rows = self.roles()
        kept = [r for r in rows if int(r.get('step', 0)) <= len(self.steps)]
        if len(kept) != len(rows):
            self._set_roles(kept)

    def follow_names(self, groups) -> list:
        """Make the rows follow a rename in the physical-group table.

        *groups* is ``(dim, tag, name[, entities])`` for every group of the
        model. A row whose group is gone is dropped; one whose group has
        another name now takes that name. A row saved before rows carried
        their surfaces takes them from the built surfaces of its name.

        DP-7902. While a mesh is published the names stay those it was made
        with: this is a read, and what it kept went to the next run and to
        the export of the mesh."""
        case = self._roles_case()
        rows = self.roles()
        try:
            self.refuse_if_meshed('patch names')
        except Exception as error:                         # noqa: BLE001
            if getattr(error, 'code', '') != 'task_locked':
                raise
            return rows
        if case is not None and any(not r.get('surfaces') for r in rows):
            built = _load_build_model(case).get('surfaces') or ()
            for row in rows:
                if not row.get('surfaces'):
                    held = sorted(int(b['tag']) for b in built
                                  if isinstance(b, dict)
                                  and b.get('name') == row['name'])
                    if held:
                        row['surfaces'] = held
        rows, changed = follow_rows(rows, groups)
        if changed:
            self._set_roles(rows)
        if case is not None:
            follow_built_names(case, groups)
        return rows

    def set_role_category(self, name: str, category: str) -> dict:
        """Choose the category a declared patch publishes with."""
        rows = self.roles()
        row = next((r for r in rows if r['name'] == name), None)
        if row is None:
            raise BuildRefusal(
                '%r is not a patch the 2D-case or wedge preset declared; '
                'declared: %s' % (name, ', '.join(r['name'] for r in rows)
                                  or 'none'))
        allowed = ROLE_CATEGORIES.get(row['default'], (row['default'],))
        if category not in allowed:
            raise BuildRefusal(
                '%s can publish as %s, not %r' % (
                    name, ', '.join(allowed), category))
        if row.get('category') != category:
            self.refuse_if_meshed('patch roles')
        row['category'] = category
        self._set_roles(rows)
        return row


def _clean(error) -> str:
    text = str(error)
    for marker in ('ValueError: ', 'BuildError: '):
        if marker in text:
            text = text.rsplit(marker, 1)[-1]
    return text.strip().splitlines()[-1] if text.strip() else 'failed'
