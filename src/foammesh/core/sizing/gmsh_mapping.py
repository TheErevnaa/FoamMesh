"""What the size field proposes for the Gmsh route (Plan 41 section 4.8.4).

One function per row of the table. Targets are registry field ids (a row in a
collection is ``<collection id>[<key>].<element field>``). The route is
independent of OpenFOAM: nothing here reads a snappy key.
"""
from __future__ import annotations

import math

import numpy as np

from foammesh.core.facade import feature_angle as angle_rules
from foammesh.core.quantities import count_text

from .proposals import Proposal
from .snappy_mapping import (
    DEFAULT_EXPANSION, _mm, layer_thicknesses, row_target)

GLOBAL_TARGET = 'gmsh.global_sizing.target_size'
GLOBAL_MINIMUM = 'gmsh.global_sizing.minimum_size'
SIZE_FACTOR = 'gmsh.global_sizing.size_factor'
FROM_CURVATURE = 'gmsh.global_sizing.from_curvature'
FROM_POINTS = 'gmsh.global_sizing.from_points'
EXTEND_FROM_BOUNDARY = 'gmsh.global_sizing.extend_from_boundary'
COMBINER = 'gmsh.global_sizing.field_combiner'
THREADS = 'gmsh.global_sizing.threads'
CURVES = 'gmsh.curve_controls.controls'
VOLUMES = 'gmsh.volume_controls.controls'
BOUNDARY_LAYERS = 'gmsh.boundary_layers'
LAYER_ON = 'gmsh.boundary_layers.enabled'
LAYER_FIRST = 'gmsh.boundary_layers.first_height'
LAYER_RATIO = 'gmsh.boundary_layers.ratio'
LAYER_COUNT = 'gmsh.boundary_layers.layer_count'
LAYER_TOTAL = 'gmsh.boundary_layers.total_thickness'
#: The range ``gmsh/globalSizing/fromCurvature`` stores (points per 2 pi).
CURVATURE_RANGE = (0, 50)
CLASSIFICATION = angle_rules.CLASSIFICATION_FIELD

#: The three native size sources held at zero while the automatic field is on.
HELD_OPTIONS = {
    'Mesh.MeshSizeExtendFromBoundary': EXTEND_FROM_BOUNDARY,
    'Mesh.MeshSizeFromPoints': FROM_POINTS,
    'Mesh.MeshSizeFromCurvature': FROM_CURVATURE,
}
#: Gmsh's Algorithm3D value for MMG3D, the only one that takes the metric.
ALGORITHM3D_MMG3D = 7
#: An estimate, not a measurement: bytes per tetrahedron Gmsh holds.
BYTES_PER_TET = 1500.0
#: DP-2860. The enum spells it in lower case; ``Min`` was refused.
DEFAULT_COMBINER = 'min'


# -- Sizing > Automatic ------------------------------------------------------ #

def automatic_hold(active: bool, saved: dict | None = None) -> dict:
    """Option values while the automatic tier is on, or the restore on off.

    On: the three native sources are held at 0. Off: the saved values come
    back (``saved`` is what the session read before it held them).
    """
    if active:
        return {name: 0 for name in HELD_OPTIONS}
    return dict(saved or {})


def held_labels(active: bool) -> dict:
    """The Options dock shows the held options as "held by the automatic field"."""
    return {name: 'held by the automatic field' for name in HELD_OPTIONS
            } if active else {}


# -- Sizing > Global / Curvature / Fields ------------------------------------ #

def global_sizing(field, background: bool = False) -> list[Proposal]:
    """Target = hbulk (hmax while the field is the background); minimum = hmin.

    DP-2859. The target size is ``Mesh.MeshSizeMax`` (the runner writes it
    there), so it is the one maximum: the ``option:Mesh.MeshSizeMax`` row
    beside it was a second copy nothing stored. The surface and volume
    algorithm enums took a size and were dropped.

    DP-2867. While the field is the background, ``MeshSizeMax`` below the
    field's own maximum clamps it: the far field the field coarsened came out
    at hbulk. The target is then the field's maximum, so nothing clamps.
    """
    hbulk, hmin = field.hbulk, field.hmin
    target, rule = hbulk, 'hbulk'
    if background:
        hmax = float(field.settings.get('hmax') or hbulk)
        target, rule = max(hbulk, hmax), 'hmax: the field is the background'
    return [Proposal(GLOBAL_TARGET, target, rule, f'field: {_mm(target)}'),
            Proposal(GLOBAL_MINIMUM, hmin, 'hmin', f'field: {_mm(hmin)}')]


def native_curvature(nodes_per_two_pi: int, automatic_active: bool) -> Proposal:
    """The native alternative: same number, never active beside the field.

    DP-2862. ``automatic_active`` is whether the field is the background
    (``sizing.field.use_as_background``); it was always passed as true.
    """
    low, high = CURVATURE_RANGE
    value = 0 if automatic_active else min(high, max(low, int(
        nodes_per_two_pi)))
    rule = ('off while the automatic field is on' if automatic_active
            else 'nodes per 2 pi of the field')
    return Proposal(FROM_CURVATURE, value, rule,
                    f'field: {int(nodes_per_two_pi)} points per circle')


def field_combiner(user_field_count: int) -> Proposal:
    """``Min(automatic, user fields)`` by default; Max / Mean stay selectable."""
    return Proposal(COMBINER, DEFAULT_COMBINER, 'Min(automatic, user fields)',
                    f'field: Min of automatic and {user_field_count} user')


def threads(gmsh_threads: int) -> int:
    """The tool's ``--threads`` follows ``gmsh.global_sizing.threads``."""
    return max(1, int(gmsh_threads or 1))


# -- Sizing > Curves / Volumes / Structure ----------------------------------- #

def curve_segments(length: float, sizes) -> int:
    """``N = ceil(L / h_p50)`` over the field sampled along the curve."""
    h = float(np.nanmedian(np.asarray(sizes, dtype=float)))
    return max(1, int(math.ceil(length / h - 1e-9)))


def curve_controls(field, curves) -> list[Proposal]:
    """``curves``: ``{key: (length, sample points)}``, marked "from field" only."""
    rows = []
    for key, (length, points) in curves.items():
        n = curve_segments(length, field.lookup(points))
        rows.append(Proposal(row_target(CURVES, key, 'segments'), n,
                             'ceil(L / h_p50)',
                             f'field: {count_text(n, "segment")}'))
    return rows


def volume_target_size(field, points) -> float:
    """Median field size inside a volume (sample points inside it)."""
    return float(np.nanmedian(field.lookup(points)))


def volume_controls(field, volumes) -> list[Proposal]:
    rows = []
    for key, points in volumes.items():
        size = volume_target_size(field, points)
        rows.append(Proposal(row_target(VOLUMES, key, 'targetSize'), size,
                             'median of the field inside the volume',
                             f'field: {_mm(size)}'))
    return rows


def structure_counts(field, curves) -> list[Proposal]:
    """Transfinite curve counts and extrusion layer counts: the same N."""
    return [Proposal(row_target(CURVES, row.target.split('[')[1].split(']')[0],
                                'segments'), row.value,
                     'ceil(L / h_p50) on a transfinite or extruded block',
                     row.badge)
            for row in curve_controls(field, curves)]


# -- Sizing > Features ------------------------------------------------------- #

def features(feature_angle: float, input_is_stl: bool) -> list[Proposal]:
    """On STL input the field's angle drives ``classifySurfaces``; on CAD the
    CAD edges are the features and O5 is preview-only (no proposal)."""
    if not input_is_stl:
        return []
    value = angle_rules.classification_angle_for(feature_angle)
    return [Proposal(CLASSIFICATION, value, 'feature angle + 10 deg',
                     f'field: {value:g} deg')]


# -- Layers ------------------------------------------------------------------- #

#: DP-7552. A stack leaves a square corner at 45 degrees, so its nodes on the
#: edge move along each wall as far as the stack is high, towards the first
#: row of nodes beside the edge. Up to this share of the wall size they stay
#: clear of it. MEASURED on boxes, an L-shaped duct and wedges, the boxes at
#: two or three mesh sizes: all mesh at 0.2 at the first attempt; at 0.24 one
#: box and at a third two are refused for inverted layer cells.
CORNER_SHARE = 0.2

#: DP-7552. Layers a corner leaves; past this the layers get thinner instead.
CORNER_LAYERS = 2

#: DP-7552, DP-7951. Gmsh has one stack height for the whole part, and between
#: walls closer than SHARPEST_CORNER (degrees) no layers are proposed: the
#: faces on the plane that halves the corner fail checkMesh, whose limit for
#: the skewness is 4. MEASURED with two layers 11.1 at 30 degrees, 5.0 at 60
#: and 4.1 at 70, and with one layer 4.2 at 63; from 68 on one layer reads 3.9
#: at most whether it is thick or thin, and from 73 on two do. Each limit is
#: just under a whole number, which a drawn angle rounds to.
SHARPEST_CORNER = 67.9
BLUNT_CORNER = 72.9


#: DP-7847. The share of the wall size for a body's edge that ends on a wall
#: with layers, times sin^2(angle/2): the stack goes round the edge, and the
#: sharper it is the further the nodes at its foot move along the wall.
#: MEASURED on a wedge between two walls, at two mesh sizes for all but 45
#: degrees: the wall carried 0.0055 of its size at 10 degrees, 0.023 at 20,
#: 0.052 at 30 and 0.17 at 45, which is 0.72 to 1.2 times that.
TIP_SHARE = 0.5


#: DP-7951. The last layer against the size of the coarsest wall it is on. The
#: tetrahedron on it is as large as that wall says, and a cell far thinner
#: beside it leaves the face between them under checkMesh's interpolation
#: weight of 0.05. MEASURED on eleven shapes: 0.026, 0.033 and 0.038 failed
#: and so did 0.045 on one of two; 0.047 and more passed.
LAST_SHARE = 0.046


def _corner_stack(wall: float, layer: dict, corner: float,
                  tip: float = 180.0, least: float = 0.0,
                  last: float = 0.0) -> dict:
    """*layer*, cut to what a corner of *corner* degrees and an edge of *tip*
    degrees that ends on a wall carry; no layers where the first one would
    then be thinner than *least* (DP-7915, ``features.least_first_layer``) or
    the last one thinner than *last* (DP-7951)."""
    room = wall * min(
        CORNER_SHARE * math.tan(math.radians(min(corner, 179.9)) / 2),
        TIP_SHARE * math.sin(math.radians(tip) / 2) ** 2
        if tip < 180.0 else math.inf)
    first, ratio, count = layer['first'], layer['expansion'], layer['layers']

    def stack(layers):
        return sum(first * ratio ** i for i in range(layers))

    def thick_enough(layers):
        lowest = first * min(1.0, room / stack(layers))
        return lowest >= least and lowest * ratio ** (layers - 1) >= last

    if corner < BLUNT_CORNER:
        count = 1
    while count > CORNER_LAYERS and stack(count) > room:
        count -= 1
    # DP-7915, DP-7951. Fewer and thicker before layers that are too thin.
    while count > 1 and not thick_enough(count):
        count -= 1
    if not thick_enough(count):
        return {**layer, 'layers': 0}
    share = min(1.0, room / stack(count))
    return {**layer, 'first': first * share, 'layers': count,
            'total': stack(count) * share}


def layers_off(reason: str) -> Proposal:
    """DP-7915. No stack fits: the switch goes off, or the run would grow the
    layers it has by default. *reason* is what the pages say."""
    return Proposal(LAYER_ON, False, reason, 'field: no layers')


def boundary_layers(patch_sizes: dict, expansion=DEFAULT_EXPANSION,
                    gaps=None, corner: float = 180.0,
                    tip: float = 180.0, least: float = 0.0,
                    coarsest: float = 0.0) -> list[Proposal]:
    """First = 0.3 h_wall, count from total thickness and ratio (as snappy).

    ``corner`` (DP-7552) is the sharpest angle two walls enclose, in degrees;
    under ``SHARPEST_CORNER`` there is no proposal, and under ``BLUNT_CORNER``
    (DP-7951) one layer. ``tip`` (DP-7847) is the sharpest edge of a body that
    ends on such a wall. ``least`` (DP-7915) is the first layer the sharp
    edges of the layered walls need, and ``coarsest`` (DP-7951) the largest
    size anywhere on those walls, which the last layer has to suit; where the
    rest leaves less there is no proposal.

    DP-2861. ``gmsh/boundaryLayers`` is one block of scalars, not a row per
    patch, so the proposal is one stack sized for the finest wall: the layer
    that fits there fits on every coarser one, down to ``LAST_SHARE`` of it.
    """
    walls = [float(size) for size in patch_sizes.values()
             if size is not None and math.isfinite(size) and size > 0]
    if not walls or corner < SHARPEST_CORNER:
        return []
    wall = min(walls)
    # Plan 47 S16 (DP-2869): the one stack also fits the thinnest gap.
    narrow = [float(g) for g in (gaps or {}).values()
              if g is not None and math.isfinite(g) and g > 0]
    layer = _corner_stack(wall, layer_thicknesses(
        wall, expansion, min(narrow) if narrow else None), corner, tip, least,
        LAST_SHARE * coarsest)
    first, ratio = layer['first'], layer['expansion']
    count, total = layer['layers'], layer['total']
    if not count:
        return []
    badge = f'field: wall {_mm(wall)} -> {count_text(count, "layer")}'
    return [Proposal(LAYER_FIRST, first, '0.3 x h_wall of the finest wall',
                     badge),
            Proposal(LAYER_RATIO, ratio, 'the expansion ratio', badge),
            Proposal(LAYER_COUNT, count,
                     'ceil(log(h_wall / first) / log(ratio))', badge),
            Proposal(LAYER_TOTAL, total, 'sum of the layers', badge)]


# -- Generate / Quality / Reuse ---------------------------------------------- #

def element_estimate(field) -> dict:
    """"~N tetrahedra at this field" beside Generate, with the RAM."""
    tets = field.estimated_tets()
    ram = tets * BYTES_PER_TET
    return {'tetrahedra': tets, 'ram_bytes': ram,
            'text': f'~{tets:,} tetrahedra at this field, about '
                    f'{ram / 2 ** 30:.1f} GiB'}


def anisotropic_offered(algorithm_3d: int) -> bool:
    """The metric is offered only while MMG3D is selected (Plan 41 Q3)."""
    return int(algorithm_3d) == ALGORITHM3D_MMG3D


def reuse_key(scope_token: str, inputs: dict) -> str:
    """"Reuse last field" is keyed on ``geometry.prepared.current``."""
    from .field_runner import reuse_key as key
    return key(scope_token, inputs)
